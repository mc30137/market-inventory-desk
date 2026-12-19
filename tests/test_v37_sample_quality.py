"""Synthetic cohorts, exact membership checks and read-only diagnostics."""
from collections import Counter
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import Mock

from src.feedback_evidence import classify_window, record_plan, submission
from src.feedback_quality import SampleQuality, screen, _signature
from src.pricing_feedback import PricingFeedback, RETENTION
from src.pricing_replay import DAY


START = 30 * DAY


def offer(asset, batch, sold=True, **changes):
    data = dict(asset=asset, batch_key=batch, initial_state="listed", state="sold" if sold else "listed",
                first_live=START, last_live=START if sold else START + DAY, deadline=START + DAY,
                sold_at=START + 30 if sold else None, observed=START + DAY,
                buyer=100, live_buyer=100, method="T1", execution_quote_at=START, retained_quote=START)
    return dict(data, **changes)


def assess(rows, now=START + DAY, plans=(), horizon="T1"):
    quality = SampleQuality(now, horizon)
    for row in rows:
        quality.observe(row, classify_window(row, now, horizon))
    return quality.finish(plans)


def plan(key, assets):
    return dict(batch_key=key, expected=len(assets), members=_signature(assets))


class QualityTests(unittest.TestCase):
    def test_no_early_success_or_future_negative_in_mature_cohort(self):
        rows = [offer(b"a", None), offer(b"b", None, False)]
        for horizon, end in (("T1", START + DAY), ("T14", START + 14 * DAY), ("DEADLINE", START + DAY)):
            rows[1].update(last_live=end, observed=end)
            for delta in (-1, 0, 1):
                q = assess(rows, end + delta, horizon=horizon)
                self.assertEqual(q["mature"], 0 if delta < 0 else 2)
                self.assertEqual(q["immature"], 2 if delta < 0 else 0)
                self.assertEqual(q["coverage_pct"], None if delta < 0 else 100)

    def test_outcomes_and_attribution_have_distinct_denominators(self):
        rows = [offer(b"a", None), offer(b"b", None, False),
                offer(b"c", None, method="manual"), offer(b"d", None, buyer=102),
                offer(b"e", None, live_buyer=None), offer(b"f", None, execution_quote_at=None),
                offer(b"g", None, state="unknown", sold_at=None),
                offer(b"h", None, state="cancelled", sold_at=None),
                offer(b"i", None, first_live=None)]
        q = assess(rows)
        self.assertEqual((q["mature"], q["coverage"], q["usable"]), (8, 6, 2))
        self.assertEqual((q["coverage_pct"], q["priced_pct"], q["usable_pct"]), (75, 75, 25))
        self.assertEqual((q["unknown_pct"], q["cancelled"]), (12.5, 1))
        self.assertIn("unknown", q["unit_gaps"])

    def test_gate_thresholds_and_no_rounding_or_one_class_shortcut(self):
        c = Counter(mature=200, coverage=180, priced=190, unknown=10, usable=100,
                    positive=80, negative=20, multi=40, multi_complete=36,
                    batch_mature=35, batch_known=32, batch_usable=30, all_sold=25, not_all_sold=5)
        self.assertTrue(screen(c)["batch_pass"])
        for field, gap in (("coverage", "coverage"), ("priced", "priced"), ("unknown", "unknown"),
                           ("usable", "units"), ("negative", "unit_class"), ("positive", "unit_class"),
                           ("multi_complete", "complete"), ("batch_known", "batch_coverage"),
                           ("batch_usable", "batches"), ("not_all_sold", "batch_class")):
            changed = c.copy()
            changed[field] = 19 if field == "positive" else c[field] + (1 if field == "unknown" else -1)
            result = screen(changed)
            self.assertIn(gap, result["unit_gaps"] + result["batch_gaps"])
            self.assertFalse(result["batch_pass"])
        self.assertFalse(screen(c, write_failed=True)["unit_pass"])
        c.update(mature=99800, coverage=89819, priced=99810)
        self.assertIn("coverage", screen(c)["unit_gaps"])

    def test_pending_member_and_pruned_quote_cannot_supply_training_labels(self):
        rows = [offer(b"a", b"run", retained_quote=None),
                offer(b"b", b"run", first_live=None, initial_state="pending", state="pending", sold_at=None)]
        q = assess(rows, plans=[plan(b"run", [b"a", b"b"])])
        self.assertEqual((q["multi_complete"], q["batch_mature"], q["batch_known"]), (1, 1, 0))
        self.assertEqual((q["coverage"], q["usable"]), (1, 0))

    def test_sufficient_cohort_and_singleton_not_counted_as_batch(self):
        rows, plans = [], []
        for i in range(50):
            keys = [bytes([2*i]), bytes([2*i+1])]
            batch = bytes([i])
            plans.append(plan(batch, keys))
            rows.extend([offer(keys[0], batch), offer(keys[1], batch, i < 25)])
        rows.append(offer(b"single", b"one"))
        plans.append(plan(b"one", [b"single"]))
        q = assess(rows, plans=plans)
        self.assertEqual((q["usable"], q["batch_usable"], q["all_sold"]), (101, 50, 25))
        self.assertTrue(q["unit_pass"] and q["batch_pass"])

    def test_batch_has_a_shared_endpoint_and_requires_all_member_outcomes(self):
        plans = [plan(b"run", [b"a", b"b"])]
        rows = [offer(b"a", b"run"), offer(b"b", b"run", first_live=START + 5,
                                          sold_at=START + DAY + 1, last_live=START + 5)]
        q = assess(rows, START + DAY + 6, plans)
        self.assertEqual((q["positive"], q["batch_known"]), (2, 0))
        rows[1]["last_live"] = START + DAY
        self.assertEqual(assess(rows, START + DAY + 6, plans)["not_all_sold"], 1)
        rows[1]["deadline"] += 1
        self.assertEqual(assess(rows, START + 2 * DAY, plans, "DEADLINE")["batch_mature"], 0)


class PlanStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.now = START
        self.store = PricingFeedback(Path(tmp.name) / "ledger", clock=lambda: self.now)
        self.owner = "example-owner"
        self.name = "private-item"

    def save(self, run, *assets):
        self.store.observe_plan(self.owner, run, [(730, self.name, aid) for aid in assets])

    def write(self, run, aid):
        self.store.observe_listing(dict(steam_id=self.owner, app_id=730, asset_id=aid, status="listed",
                                        market_hash_name=self.name, buyer_cny=1, listed_at=self.now,
                                        submission=submission(run, "T1")))

    def test_read_only_empty_report_and_opt_in_isolation(self):
        self.save("private-run", "private-member")
        q = self.store.report(self.owner)["quality"]
        self.assertIsNone(q["coverage_pct"])
        self.assertFalse(q["unit_pass"] or self.store.path.exists())
        self.store.configure(self.owner, "enable")
        self.save("private-run", "private-member")
        report = self.store.report(self.owner)
        self.assertTrue(report["has_data"])
        self.assertEqual(report["quality"]["empty"], 1)
        self.assertEqual(self.store.report("other")["quality"]["plans"], 0)
        for value in (self.name, self.owner, "private-run", "private-member"):
            self.assertNotIn(value.encode(), self.store.path.read_bytes() + json.dumps(report).encode())
        self.store.configure(self.owner, "pause")
        self.save("paused", "x")
        self.assertEqual(self.store.report(self.owner)["quality"]["plans"], 1)
        self.store.configure(self.owner, "clear")
        self.assertFalse(self.store.report(self.owner)["has_data"])

    def test_wrong_member_duplicate_interruption_and_orphan_never_complete(self):
        self.store.configure(self.owner, "enable")
        self.save("wrong", "a", "b")
        self.write("wrong", "a")
        self.write("wrong", "c")
        self.save("dup", "d", "d")
        self.write("dup", "d")
        self.save("abort", "e", "f")
        self.write("abort", "e")
        self.write("orphan", "other")
        self.save("empty", "g", "h")
        q = self.store.report(self.owner)["quality"]
        self.assertEqual((q["partial"], q["empty"], q["unplanned"], q["complete"]), (3, 1, 1, 0))
        self.assertEqual(q["complete_pct"], 0)
        self.now += RETENTION + DAY
        self.save("fresh", "new")
        self.assertEqual(self.store.report(self.owner)["quality"]["plans"], 1)

    def test_v2_migrates_only_on_write_and_does_not_reconstruct_members(self):
        self.store.configure(self.owner, "enable")
        self.write("old", "x")
        with sqlite3.connect(str(self.store.path)) as db:
            db.executescript("DROP TABLE batch_plans; PRAGMA user_version=2;")
        db.close()
        self.assertEqual(self.store.report(self.owner)["quality"]["unplanned"], 1)
        with self.store._session(self.owner, readonly=True) as (db, _, _):
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)
        self.save("next", "y")
        q = self.store.report(self.owner)["quality"]
        self.assertEqual((q["unplanned"], q["empty"], q["complete"]), (1, 1, 0))

    def test_callback_failure_and_account_switch_never_retry(self):
        ledger = Mock(active_steam_id=self.owner)
        ledger.on_feedback_plan.side_effect = OSError()
        record_plan(ledger, "other", "run", [])
        record_plan(ledger, self.owner, "run", [])
        ledger.on_feedback_plan.assert_called_once()

    @unittest.skipUnless(shutil.which("node"), "Node required for UI checks")
    def test_summary_view_handles_no_samples(self):
        html = (Path(__file__).resolve().parents[1] / "ui/apple_stocks_ui.html").read_text("utf-8")
        js = html[html.index("function renderSampleQuality"):html.index("function initPricingReview")]
        js += "const q=" + json.dumps(self.store.report(self.owner)["quality"]) + ";"
        js += """
        const out = {}, assert = require('assert');
        renderSampleQuality(q, (id,s) => out[id]=s, n => n==null?'—':n+'%');
        assert.equal(out.qualityCoverage, '—');
        assert(out.qualityUnitGate.includes('未通过') && out.qualityDetails.includes('暂无'));
        assert(!/undefined|NaN/.test(JSON.stringify(out)));
        """
        subprocess.run(["node", "-"], input=js.encode(), timeout=10, check=True)
