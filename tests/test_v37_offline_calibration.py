"""Chronological backtests on synthetic observations only."""
import datetime as dt
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from src.feedback_cohorts import Sample, describe, thin
from src.feedback_evidence import submission
from src.offline_calibration import evaluate, validate_cuts, _split
from src.pricing_feedback import PricingFeedback
from src.models import AppConfig, InventoryGroup, OrderTier, PricePoint
from src.pricing import SmartPricingEngine
from src.pricing_replay import DAY


CUTS = tuple(i * DAY for i in (10, 30, 50, 70))
LABELS = ("730", "case", "6-7", "35-349", "tight", "6h")


def sample(i, at, y=1, labels=LABELS):
    key = str(i).encode()
    return Sample((730, key), (key,), key, at, at, at + DAY, at + DAY, labels, 0, y)


def dataset():
    return [sample(fold * 100 + i, start + (i % 10) * DAY, int(i < positives))
            for fold, (start, positives) in enumerate(zip(CUTS, (50, 70, 40))) for i in range(100)]


class CohortTests(unittest.TestCase):
    def test_independence_inclusive_overlap_and_outcome_blind_order(self):
        first = sample(1, CUTS[0], 0)
        rows = [first, sample(2, first.start + 1)._replace(batch=first.batch),
                sample(3, first.end)._replace(item=first.item),
                sample(4, first.end + 1)._replace(item=first.item),
                sample(5, first.end + 2)._replace(assets=first.assets)]
        chosen, gaps = thin(rows)
        self.assertEqual(chosen, [first, rows[3]])
        self.assertEqual(gaps, dict(same_batch=1, repeated_asset=1, overlap=1, excluded=0))
        self.assertEqual(thin(list(reversed(rows))), (chosen, gaps))
        rows[0] = first._replace(outcome=None, known=None)
        self.assertEqual(thin(rows)[0][0], rows[0])
        self.assertEqual(describe(rows)["missing_time_or_label"], 1)

    def test_selection_bias_includes_missing_labels_and_utc_days(self):
        a = sample(1, CUTS[0])
        b = sample(2, CUTS[0] + DAY)._replace(labels=(), premium=None)
        report = describe([a, b])
        self.assertEqual(report["daily"], [dict(utc_day=10, count=1)])
        self.assertEqual(report["unlabeled"], 1)
        self.assertEqual([r["delta_pp"] for r in report["liquidity"]["volume"]], [50, -50])
        self.assertIsNone(describe([b])["liquidity"]["volume"][0]["delta_pp"])

    def test_crossing_window_and_late_proof_never_enter_earlier_fold(self):
        cut = CUTS[1]
        rows = [sample(1, cut-DAY-1), sample(2, cut-DAY),
                sample(3, cut-2*DAY)._replace(known=cut), sample(4, cut),
                sample(5, CUTS[3]), sample(6, cut+DAY)._replace(known=None)]
        folds, _, gaps = _split(rows, CUTS)
        self.assertEqual(folds["train"], [rows[0]])
        self.assertEqual(folds["calibration"], [rows[3]])
        self.assertEqual(gaps, dict(crossing=1, late=1, outside=1, unavailable=1))
        validate_cuts(CUTS, CUTS[-1])
        for bad in (CUTS[:3], CUTS[::-1], (1, 2, 2, 4), (1, 2, 3, CUTS[-1]+1)):
            with self.assertRaises(ValueError):
                validate_cuts(bad, CUTS[-1])

    def test_outside_rows_cannot_displace_in_period_representative(self):
        rows = dataset()
        early = rows[0]._replace(quote=CUTS[0]-DAY, start=CUTS[0]-DAY, end=CUTS[0])
        result = evaluate([early] + rows, CUTS, "unit", True)
        self.assertEqual(result["exclusions"]["outside"], 1)
        self.assertEqual(result["periods"]["train"]["count"], 100)
        self.assertEqual(result["metrics"], evaluate(rows, CUTS, "unit", True)["metrics"])

    def test_train_calibration_and_holdout_roles_are_separate(self):
        rows = dataset()
        for kind in ("unit", "batch"):
            result = evaluate(rows, CUTS, kind, True)
            self.assertEqual(result["blockers"], [])
            metrics = result["metrics"]
            self.assertEqual(metrics["raw"]["brier"], .25)
            self.assertAlmostEqual(metrics["calibrated"]["bins"][0]["predicted"], 75/110, places=6)
            self.assertEqual(metrics["calibrated"]["bins"][0]["observed"], .4)
            self.assertGreater(metrics["calibrated"]["brier"], metrics["raw"]["brier"])
        flipped = rows[:200] + [s._replace(outcome=1-s.outcome) for s in rows[200:]]
        other = evaluate(flipped, CUTS, "unit", True)["metrics"]["calibrated"]["bins"][0]
        self.assertEqual(other["predicted"], metrics["calibrated"]["bins"][0]["predicted"])
        self.assertEqual(other["observed"], .6)

    def test_thresholds_fail_closed_on_shift_concentration_and_unseen_cells(self):
        rows = dataset()
        self.assertIsNone(evaluate(rows, CUTS, "unit", False)["metrics"])
        self.assertIsNone(evaluate(rows[:-1], CUTS, "unit", True)["metrics"])
        for change, reason in ((dict(labels=LABELS[:3]+("350+",)+LABELS[4:]), "holdout_shift"),
                               (dict(start=CUTS[2]+10*DAY), "holdout"),
                               (dict(premium=1), "holdout_support")):
            changed = rows[:200] + [s._replace(**change) for s in rows[200:]]
            result = evaluate(changed, CUTS, "unit", True)
            self.assertIn(reason, result["blockers"])
            self.assertIsNone(result["metrics"])


class StoreTests(unittest.TestCase):
    sid = "secret-test-account"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = CUTS[0]
        self.store = PricingFeedback(self.root / "ledger.json", clock=lambda: self.now)

    def listing(self):
        self.store.configure(self.sid, "enable")
        val = SmartPricingEngine(AppConfig()).evaluate_item(
            InventoryGroup("private-name", "", 730, 2, True, "case", ["private-a"]),
            [OrderTier(100, 20, 20)], 99,
            [PricePoint(dt.datetime.utcfromtimestamp(self.now-i*DAY-3600), 100, 20) for i in range(7)],
            now=dt.datetime.utcfromtimestamp(self.now))
        val.cached_at, val.quote_source = self.now, "orderbook"
        self.store.observe_quote(self.sid, val, "T1")
        self.store.observe_listing(dict(steam_id=self.sid, app_id=730, asset_id="private-a",
                                        market_hash_name="private-name", listing_id="private-lid",
                                        listed_at=self.now, status="listed", buyer_cny=val.t1_buyer_cny,
                                        submission=submission("private-run", "T1", val)))
        return val

    def test_delayed_sale_receipt_is_frozen_and_private(self):
        self.listing()
        event = dict(listing_id="private-lid", appid=730, time_event_sec=self.now+1)
        history = dict(ok=True, meta_by_lid={"private-lid": event})
        self.now = CUTS[1]
        self.assertEqual(self.store.observe_sales(self.sid, history), 1)
        self.now = CUTS[-1]
        self.store.observe_sales(self.sid, history)
        result = self.store.calibrate(self.sid, "T1", CUTS)
        self.assertEqual(result["evaluations"]["unit"]["exclusions"]["late"], 1)
        self.assertEqual(result["diagnostics"]["unit"]["timed"], 1)
        for secret in ("private-", self.sid, "batch_key", "execution_quote_at"):
            self.assertNotIn(secret, json.dumps(result))
        with self.store._session(self.sid, readonly=True) as (db, _, _):
            self.assertEqual(db.execute("SELECT sold_seen FROM offers").fetchone()[0], CUTS[1])
        self.assertIsNone(result["evaluations"]["unit"]["metrics"])

    def test_earliest_live_evidence_survives_later_sync(self):
        self.listing()
        for at in (CUTS[0]+DAY, CUTS[1]+1):
            self.now = at
            self.store.observe_listing(dict(steam_id=self.sid, app_id=730, asset_id="private-a",
                                            market_hash_name="private-name", listing_id="private-lid",
                                            listed_at=CUTS[0], status="listed", buyer_cny=100.0))
        self.now = CUTS[-1]
        result = self.store.calibrate(self.sid, "T1", CUTS)
        self.assertEqual(result["evaluations"]["unit"]["periods"]["train"]["negative"], 1)

    def test_batch_uses_frozen_price_and_excludes_unexecuted_candidates(self):
        self.store.configure(self.sid, "enable")
        self.store.observe_plan(self.sid, "private-run", [(730, "private-name", a)
                                                        for a in ("private-a", "private-b")])
        val = self.listing()
        self.store.observe_listing(dict(steam_id=self.sid, app_id=730, asset_id="private-b",
                                        market_hash_name="private-name", listing_id="private-lid-b",
                                        listed_at=self.now, status="listed", buyer_cny=100,
                                        submission=submission("private-run", "T1", val)))
        self.now += DAY
        history = {k: dict(listing_id=k, appid=730, time_event_sec=self.now-1)
                   for k in ("private-lid", "private-lid-b")}
        self.assertEqual(self.store.observe_sales(self.sid, dict(ok=True, meta_by_lid=history)), 2)
        self.now = CUTS[-1]
        data = self.store.calibrate(self.sid, "T1", CUTS)
        self.assertEqual(data["diagnostics"]["unit"]["discarded"]["same_batch"], 1)
        self.assertEqual(data["evaluations"]["batch"]["periods"]["train"]["positive"], 1)
        self.assertEqual(self.store.report(self.sid, "T14")["diagnostics"]["batch"]["timed"], 0)
        self.assertEqual(self.store.report("other")["diagnostics"]["unit"]["mature"], 0)
        with self.store._session(self.sid) as (db, owner, _):
            db.execute("UPDATE offers SET buyer=10100,live_buyer=10100 WHERE owner=?", (owner,))
        self.assertEqual(self.store.report(self.sid)["diagnostics"]["batch"]["timed"], 0)

    def test_v3_old_sale_missing_receipt_is_not_backfilled(self):
        self.listing()
        with sqlite3.connect(str(self.store.path)) as db:
            db.execute("UPDATE offers SET state='sold',sold_at=?", (self.now+1,))
            cols = [r[1] for r in db.execute("PRAGMA table_info(offers)")
                    if r[1] not in ("sold_seen", "live_day", "live_fortnight", "live_deadline")]
            db.execute("CREATE TABLE previous AS SELECT " + ",".join(cols) + " FROM offers")
            db.executescript("DROP TABLE offers; ALTER TABLE previous RENAME TO offers;")
            db.execute("PRAGMA user_version=3")
        db.close()
        self.now = CUTS[-1]
        result = self.store.calibrate(self.sid, "T1", CUTS)
        self.assertEqual(result["diagnostics"]["unit"]["missing_time_or_label"], 1)
        with self.store._session(self.sid, readonly=True) as (db, _, _):
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
        meta = dict(appid=730, listing_id="private-lid", time_event_sec=CUTS[0]+1)
        self.store.observe_sales(self.sid, dict(ok=True, meta_by_lid={"private-lid": meta}))
        with self.store._session(self.sid, readonly=True) as (db, _, _):
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
            self.assertIsNone(db.execute("SELECT sold_seen FROM offers").fetchone()[0])

    def test_cli_no_database_is_read_only(self):
        path = self.root / "config.json"
        path.write_text(json.dumps(dict(steam_id=self.sid)), "utf-8")
        proc = subprocess.run([sys.executable, "-m", "src.offline_calibration", "--config", str(path),
                               "--horizon", "T14", "--cuts", "2024-01-01", "2024-02-01", "2024-03-01",
                               "2024-04-01"], check=True, capture_output=True, timeout=10)
        self.assertFalse(self.store.path.exists())
        self.assertNotIn(self.sid.encode(), proc.stdout + proc.stderr)
        self.assertIsNone(json.loads(proc.stdout)["evaluations"]["batch"]["metrics"])

    def test_all_windows_no_store_is_unknown_and_cannot_register(self):
        path = self.root / "config.json"
        path.write_text(json.dumps(dict(steam_id=self.sid)), "utf-8")
        args = [sys.executable, "-m", "src.offline_calibration", "--config", str(path),
                "--horizon", "ALL", "--cuts", "2024-01-01", "2024-02-01", "2024-03-01", "2024-04-01"]
        data = json.loads(subprocess.check_output(args, timeout=10))
        self.assertFalse(data["ready_for_review"] or data["rollout_allowed"])
        self.assertEqual(set(data["pending"]), {"T1", "T14", "DEADLINE"})
        for window in data["windows"].values():
            report = window["readiness"]
            self.assertFalse(report["store_present"])
            for row in report["kinds"].values():
                self.assertIsNone(row["coverage_pct"])
                self.assertIsNone(row["forward"]["metrics"])
                self.assertIn("training_unknown", row["blockers"])
        proc = subprocess.run(args + ["--register-shadow"], capture_output=True, timeout=10)
        self.assertEqual(proc.returncode, 2)
        self.assertFalse(self.store.path.exists())

    @unittest.skipUnless(shutil.which("node"), "Node needed for diagnostic rendering")
    def test_render_diagnostics(self):
        html = (Path(__file__).resolve().parents[1] / "ui/apple_stocks_ui.html").read_text("utf8")
        js = html[html.index("function renderCohorts"):html.index("function initPricingReview")]
        js += "const data=" + json.dumps(dict(unit=describe(dataset()), batch=describe([]))) + ";"
        js += """
        const rows=[], out={}, assert=require('assert');
        const body={replaceChildren(){rows.length=0}, insertRow(){const r=[];rows.push(r);
          return {insertCell(){const c={};r.push(c);return c}}}};
        renderCohorts(data,(k,v)=>out[k]=v,n=>n+'%',body);
        assert.equal(rows[0][1].textContent,'300');
        assert(out.cohortBatch.includes('暂无'));
        assert(!/undefined|NaN/.test(JSON.stringify(out)));
        """
        subprocess.run(["node", "-"], input=js.encode(), check=True, timeout=10)
