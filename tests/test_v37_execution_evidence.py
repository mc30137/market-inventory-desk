"""Synthetic observations only. Exercise real ledger callbacks and the opt-in database."""
import datetime as dt
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from src import feedback_orders
from src.batch_sell_flow import BatchSellCoordinator
from src.feedback_evidence import classify_window, submission
from src.models import AppConfig, InventoryGroup, OrderTier, SellResult
from src.pricing import SmartPricingEngine
from src.pricing_feedback import PricingFeedback
from src.pricing_replay import DAY
from src.storage import ListedAssetLedger


class WindowTests(unittest.TestCase):
    def test_sale_and_live_evidence_at_both_sides_of_each_endpoint(self):
        start = 20 * DAY
        deadline = start + 3 * DAY + 37
        for horizon, end in (("T1", start + DAY), ("T14", start + 14 * DAY), ("DEADLINE", deadline)):
            for delta in (-1, 0, 1):
                with self.subTest(horizon=horizon, delta=delta):
                    at = end + delta
                    row = dict(initial_state="pending", first_live=start, deadline=deadline,
                               state="listed", observed=at, last_live=at, sold_at=None)
                    self.assertEqual(classify_window(row, at, horizon),
                                     "observing" if delta < 0 else "unsold")
                    self.assertEqual(classify_window(row, end + DAY, horizon),
                                     "unknown" if delta < 0 else "unsold")
                    row.update(state="sold", sold_at=at, last_live=start)
                    self.assertEqual(classify_window(row, end + 1, horizon),
                                     "sold" if delta <= 0 else "unknown")

    def test_missing_expired_and_unobserved_windows(self):
        start = 20 * DAY
        row = dict(initial_state="pending", state="listed", first_live=start,
                   observed=start, last_live=start, sold_at=None)
        for deadline in (None, start - 1, start):
            self.assertEqual(classify_window(dict(row, deadline=deadline), start, "DEADLINE"), "no_window")
        self.assertEqual(classify_window(dict(row, first_live=None), start, "T14"), "no_live")
        self.assertEqual(classify_window(dict(row, state="cancelled"), start, "T14"), "cancelled")
        self.assertEqual(classify_window(dict(row, state="unknown"), start, "T14"), "unknown")
        self.assertEqual(classify_window(row, start + DAY, "T14"), "unknown")
        self.assertEqual(classify_window(dict(row, sold_at=start - 1, state="sold"), start, "T14"), "unknown")

    @unittest.skipUnless(shutil.which("node"), "Node required for the review display")
    def test_evidence_display_counts_only(self):
        html = (Path(__file__).resolve().parents[1] / "ui/apple_stocks_ui.html").read_text("utf-8")
        code = html[html.index("function formatOfferWindow"):html.index("function initPricingReview")]
        code += """
        const assert = require('assert');
        const e = {mean_buyer:null, priced:0, batches:2, members:3, sold:0, unsold:1, observing:0,
                   cancelled:0, unknown:1, no_live:1, no_window:0, legacy:1};
        for (const [horizon, label] of [['T14','14 天'],['DEADLINE','截止日']]) {
          const s = formatOfferWindow({...e, horizon}, () => '—');
          assert(s.includes(label) && s.includes('未知 1') && s.includes('旧记录 1'));
          assert(!/undefined|NaN|%/.test(s));
        }
        """
        subprocess.run(["node", "-"], input=code.encode(), check=True, timeout=10)


class EvidenceTests(unittest.TestCase):
    sid = "synthetic-owner"
    name = "synthetic-item"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "ledger.json"
        self.now = int(time.time())
        self.store = PricingFeedback(path, clock=lambda: self.now)
        self.store.configure(self.sid, "enable")
        self.ledger = ListedAssetLedger(str(path), self.sid)
        self.ledger._now = lambda: self.now + 0.1
        self.ledger.on_feedback = self.store.observe_listing
        self.ledger.on_feedback_plan = self.store.observe_plan
        self.cfg = AppConfig(steam_id=self.sid, exclusion_file=str(path.with_name("prefs.json")))

    def rows(self, sid=None):
        with self.store._session(sid or self.sid, readonly=True) as (db, owner, _):
            return [dict(r) for r in db.execute("SELECT * FROM offers WHERE owner=? ORDER BY rowid", (owner,))]

    def evidence(self, horizon="T14"):
        return self.store.report(self.sid, horizon)["evidence"]

    def test_real_batch_callbacks_and_frozen_execution(self):
        group = InventoryGroup(self.name, "", 730, 2, True, "case", ["asset-a", "asset-b"])
        val = SmartPricingEngine(self.cfg).evaluate_item(group, [OrderTier(100, 20, 20)], 88, [])
        val.cached_at = self.now
        val.quote_source = "orderbook"
        deadline = dt.datetime.fromtimestamp(self.now) + dt.timedelta(days=5)
        val.deadline_date = deadline.strftime("%Y-%m-%d")
        self.store.observe_quote(self.sid, val, "T14")
        client = Mock()
        client.validate_session_credentials.return_value = True, ""
        client.sell_item_structured.side_effect = [
            SellResult("asset-a", self.name, True, requires_confirmation=True, buyer_cny=90, seller_cents=7827),
            SellResult("asset-b", self.name, True, buyer_cny=91, seller_cents=7914)]
        queue = BatchSellCoordinator(client, self.ledger, self.cfg)
        with patch("src.batch_sell_flow.new_run", return_value="private-run"):
            result = queue.start([val], strategy="T14", enable_pyramid=False, async_mode=False)
        self.assertTrue(result["ok"])
        self.assertEqual(client.sell_item_structured.call_count, 2)
        pending, live = self.rows()
        quality = self.store.report(self.sid, "T14")["quality"]
        self.assertEqual((quality["multi_complete"], quality["expected"]), (1, 2))
        self.assertEqual(quality["batch_mature"], 0)
        self.assertEqual((pending["submitted_seller"], live["submitted_seller"]), (7827, 7914))
        self.assertIsNone(live["net"])
        self.assertEqual((pending["first_live"], pending["live_buyer"]), (None, None))
        self.assertEqual((live["first_live"], live["live_buyer"]), (self.now, 9100))
        self.assertEqual((live["method"], live["execution_quote_at"]), ("T14", self.now))
        self.assertEqual(live["deadline"], int(deadline.replace(hour=23, minute=59, second=59).timestamp()))
        self.assertEqual(pending["batch_key"], live["batch_key"])
        self.assertEqual(len(live["batch_key"]), 16)
        self.assertEqual(self.evidence()["no_live"], 1)
        self.now += DAY
        self.ledger.mark_on_hold("asset-a", self.name, 1, 92, app_id=730)
        self.assertIsNone(self.rows()[0]["first_live"])
        self.now += 1
        first = self.now
        self.ledger.mark_listed("asset-a", self.name, 1, 93, listing_id="new-lid", app_id=730)
        self.now += 14 * DAY
        self.ledger.mark_listed("asset-a", self.name, 1, 94, listing_id="new-lid", app_id=730)
        row = self.rows()[0]
        self.assertEqual((row["first_live"], row["live_buyer"], row["buyer"]), (first, 9300, 9400))
        stats = self.evidence()
        self.assertEqual((stats["batches"], stats["members"], stats["mean_buyer"]), (1, 2, 9200))
        self.assertEqual((stats["unsold"], stats["unknown"]), (1, 1))
        quality = self.store.report(self.sid, "T14")["quality"]
        self.assertEqual((quality["mature"], quality["coverage_pct"], quality["usable"]), (2, 50, 0))
        self.assertEqual(quality["batch_usable"], 0)
        self.assertEqual(self.evidence("DEADLINE")["unsold"], 1)
        self.assertNotIn("private-run", Path(self.ledger.path).read_text("utf-8"))
        raw = self.store.path.read_bytes() + json.dumps(stats).encode()
        for private in ("private-run", self.name, self.sid, "asset-a", "new-lid"):
            self.assertNotIn(private.encode(), raw)
        self.assertNotIn("batch_key", stats)

    def test_missing_live_price_never_inherits_pending_or_later_price(self):
        self.ledger.mark_pending("a", self.name, 100, 2, app_id=730)
        self.now += 1
        self.ledger.mark_listed("a", self.name, 0, 0, app_id=730, source="steam_live")
        self.now += 1
        self.ledger.mark_listed("a", self.name, 100, 3, app_id=730, source="steam_live")
        self.ledger.mark_listed("b", self.name, 100, 1.15, app_id=730, source="steam_live",
                                buyer_price_estimated=True)
        row = self.rows()[0]
        self.assertEqual(row["buyer"], 300)
        self.assertIsNone(row["live_buyer"])
        self.assertIsNone(row["batch_key"])
        self.assertEqual(self.evidence()["priced"], 0)

    def test_history_arrives_late_and_uses_sale_time_inclusive(self):
        end = self.now + 14 * DAY
        date = dt.datetime.fromtimestamp(end).strftime("%Y-%m-%d %H:%M:%S")
        for lid in ("on-time", "late"):
            self.ledger.mark_listed(lid, self.name, 100, 1.15, app_id=730, listing_id=lid,
                                    submission=submission("one", "targeted", deadline=date))
        self.now = end + DAY
        self.assertEqual(self.evidence()["unknown"], 2)
        history = {lid: dict(listing_id=lid, appid=730, market_hash_name=self.name,
                             time_event_sec=end + delta) for delta, lid in enumerate(("on-time", "late"))}
        self.assertEqual(self.store.observe_sales(self.sid, dict(ok=True, meta_by_lid=history)), 2)
        for horizon in ("T14", "DEADLINE"):
            stats = self.evidence(horizon)
            self.assertEqual((stats["sold"], stats["unknown"], stats["unsold"]), (1, 1, 0))
        self.assertEqual(self.store.report(self.sid)["actual"]["sold"], 2)

    def test_manual_override_never_inherits_strategy_or_quote(self):
        val = Mock(override_buyer_cny=10, deadline_date="", cached_at=self.now)
        context = submission("manual-run", "T14", val)
        self.ledger.mark_listed("a", self.name, 100, 1.15, app_id=730, submission=context)
        row = self.rows()[0]
        self.assertEqual(row["method"], "manual")
        self.assertIsNone(row["execution_quote_at"])
        self.assertEqual(self.evidence("DEADLINE")["no_window"], 1)

    def test_batch_scope_relist_and_unknown_attempt(self):
        self.store.configure("other", "enable")
        for sid, app, item, aid in ((self.sid, 730, self.name, "a"), (self.sid, 570, self.name, "b"),
                                    (self.sid, 730, "different", "c"), ("other", 730, self.name, "a")):
            self.store.observe_listing(dict(steam_id=sid, app_id=app, asset_id=aid,
                                            market_hash_name=item, listed_at=self.now, status="unverified",
                                            buyer_cny=99, submission=submission("same", "relist")))
        rows = self.rows() + self.rows("other")
        self.assertEqual(len({r["batch_key"] for r in rows}), 4)
        self.assertTrue(all(r["first_live"] is None and r["live_buyer"] is None for r in rows))
        self.now += 1
        self.ledger.mark_listed("a", self.name, 100, 2, app_id=730, submission=submission("next", "relist"))
        self.assertEqual((self.evidence()["batches"], self.evidence()["members"]), (4, 4))
        self.store.configure(self.sid, "clear")
        self.assertEqual(self.evidence()["members"], 0)
        self.assertEqual(len(self.rows("other")), 1)

    def test_read_only_v1_and_opt_in_upgrade_never_backfill(self):
        with self.store._session(self.sid, readonly=True) as (_, owner, _):
            asset = feedback_orders.token(owner, "asset", "old", 730)
            item = feedback_orders.token(owner, "item", self.name, 730)
        with sqlite3.connect(str(self.store.path)) as db:
            db.executescript("""
                DROP TABLE offers;
                CREATE TABLE offers(owner BLOB, app INTEGER, asset BLOB, item BLOB, lid BLOB, opened REAL,
                    first_seen INTEGER, observed INTEGER, state TEXT, buyer INTEGER, quote_at INTEGER,
                    sold_at INTEGER, net INTEGER, PRIMARY KEY(owner,app,asset,opened), UNIQUE(owner,app,lid));
                PRAGMA user_version=1;
            """)
            db.execute("INSERT INTO offers(owner,app,asset,item,opened,first_seen,observed,state) "
                       "VALUES(?,730,?,?,?,?,?,'pending')",
                       (owner, asset, item, self.now, self.now, self.now))
        db.close()
        self.assertEqual(self.evidence()["legacy"], 1)
        self.assertNotIn("first_live", self.rows()[0])
        self.store.configure(self.sid, "pause")
        self.ledger.mark_listed("paused", self.name, 1, 1, app_id=730)
        self.assertNotIn("first_live", self.rows()[0])
        self.store.configure(self.sid, "enable")
        self.store.observe_listing(dict(steam_id=self.sid, app_id=730, asset_id="old",
                                        market_hash_name=self.name, listed_at=self.now,
                                        status="listed", buyer_cny=10))
        self.ledger.mark_listed("new", self.name, 1, 1, app_id=730)
        old, new = self.rows()
        self.assertIsNone(old["initial_state"])
        self.assertIsNone(old["first_live"])
        self.assertEqual(old["state"], "listed")
        self.assertEqual(new["first_live"], self.now)
        self.assertEqual(self.evidence()["legacy"], 1)
