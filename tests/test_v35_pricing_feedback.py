"""All feedback tests use isolated files and synthetic Steam responses."""
import datetime as dt
import http.client
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from types import MappingProxyType
import unittest
from unittest.mock import Mock, patch

from src import feedback_orders
from src.apple_server import AppleDesktopBackend, create_apple_http_server
from src.models import AppConfig, InventoryGroup, OrderTier, PricePoint, PriceHistory
from src.pricing_feedback import PricingFeedback, RETENTION
from src.pricing_replay import DAY


class OfferClassificationTests(unittest.TestCase):
    def test_report_time_boundaries(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript(feedback_orders.SCHEMA)
        start = 10 * DAY
        db.execute("INSERT INTO offers(owner,app,asset,opened,first_seen) VALUES(?,?,?,?,?)",
                   (b"owner", 730, b"asset", start, start))

        def check(state, seen_for, age, expected):
            # Vary evidence duration separately from time since the last observation.
            with self.subTest(state=state, seen_for=seen_for, age=age):
                observed = start + seen_for
                snapshot = dict(state=state, first_seen=start, observed=observed)
                self.assertEqual(feedback_orders.classify_offer(MappingProxyType(snapshot), observed + age),
                                 expected)
                db.execute("UPDATE offers SET state=?, observed=?", (state, observed))
                changes = db.total_changes
                result = feedback_orders.summarize(db, b"owner", observed + age)
                self.assertEqual(db.total_changes, changes)
                self.assertEqual(result["total"], 1)
                self.assertEqual(result[expected], 1)
                self.assertEqual(result["unknown_pct"], 100 if expected == "unknown" else 0)

        for delta in (-1, 0, 1):
            check("listed", DAY - 2, 2 + delta, "observing" if delta < 0 else "unknown")
            check("listed", DAY + delta, 2, "unknown" if delta < 0 else "unsold_24h")
            for state, fresh in (("listed", "unsold_24h"), ("pending", "pending"), ("hold", "hold")):
                check(state, DAY, DAY + delta, fresh if delta < 0 else "unknown")
            for state in ("sold", "cancelled", "unknown"):
                check(state, DAY, DAY + delta, state)


class FeedbackTests(unittest.TestCase):
    sid = "synthetic-account-alpha"
    other = "synthetic-account-beta"
    name = "synthetic-private-market-hash"
    aid = "synthetic-asset"
    lid = "synthetic-listing"
    book = [OrderTier(100, 20, 20)]

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        cfg = AppConfig(
            steam_id=self.sid, steam_login_secure=self.sid + "||synthetic-only", session_id="test",
            listed_assets_file=str(self.root / "listed.json"),
            inventory_cache_file=str(self.root / "cache.json"),
            purchase_ledger_file=str(self.root / "orders.json"),
            exclusion_file=str(self.root / "prefs.json"),
        )
        self.backend = AppleDesktopBackend(cfg)
        self.client = self.backend.client
        self.client.is_market_rate_limited = Mock(return_value=False)
        self.client.fetch_market_sale_history = Mock(side_effect=AssertionError("unexpected lookup"))
        self.client.fetch_orderbook = Mock(return_value=(self.book, 88))
        self.client.fetch_external_cash_price = Mock(return_value=None)
        self.client.fetch_history = Mock(return_value=[])
        self.ledger = self.backend.listed_ledger
        self.store = self.backend.pricing_feedback
        self.now = int(time.time())
        self.store.clock = lambda: self.now
        self.ledger._now = lambda: self.now + 0.2
        self.group = InventoryGroup(self.name, "", 730, 2, True, "武器箱", [self.aid])

    def enable(self):
        self.store.configure(self.sid, "enable")

    def actual(self):
        return self.store.report(self.sid)["actual"]

    def listed(self, lid=None, app=730, status="listed", aid=None):
        getattr(self.ledger, "mark_" + status)(
            aid or self.aid, self.name, 8696, 99.99, listing_id=lid, app_id=app, steam_id=self.sid)

    def history(self, **overrides):
        meta = dict(listing_id=self.lid, appid=730, market_hash_name=self.name,
                    time_event_sec=self.now, received_currencyid="2023", received_amount="8520")
        meta.update(overrides)
        return dict(ok=True, sold_asset_ids={self.aid}, sold_listing_ids={meta["listing_id"]},
                    meta_by_lid={meta["listing_id"]: meta} if meta["listing_id"] else {},
                    meta_by_aid={self.aid: meta, "alternate-id": meta})

    def quote(self):
        val = self.backend.engine.evaluate_item(self.group, self.book, 88, [])
        val.cached_at = self.now
        val.quote_source = "orderbook"
        return val

    def test_opt_in_no_db_until_enabled_pause_restart_clear_isolation(self):
        self.listed(self.lid)
        self.store.observe_quote(self.sid, self.quote(), "T1")
        self.assertFalse(self.store.report(self.sid)["enabled"])
        self.assertFalse(self.store.path.exists())
        self.enable()
        self.listed(self.lid)
        self.store.configure(self.other, "enable")
        self.assertEqual(self.store.report(self.other)["actual"]["total"], 0)
        self.store.observe_quote(self.other, self.quote(), "T1")
        self.store.configure(self.sid, "pause")
        self.listed("other-id", aid="other-asset")
        self.assertEqual(self.store.observe_sales(self.sid, self.history()), 0)
        reopened = PricingFeedback(self.ledger.path, clock=lambda: self.now)
        self.assertFalse(reopened.report(self.sid)["enabled"])
        self.assertEqual(reopened.report(self.sid)["actual"]["total"], 1)
        self.store.configure(self.sid, "clear")
        self.assertFalse(reopened.report(self.sid)["has_data"])
        self.assertTrue(reopened.report(self.other)["has_data"])
        self.client.fetch_market_sale_history.assert_not_called()

    def test_redacted_storage_no_private_keys_no_credentials_or_order_details(self):
        self.enable()
        self.store.observe_quote(self.sid, self.quote(), "T14")
        self.listed(self.lid)
        self.store.observe_sales(self.sid, self.history())
        result = self.store.report(self.sid)
        self.assertEqual(result["actual"]["linked"], 1)
        self.assertEqual(result["actual"]["mean_buyer"], 9999)
        with sqlite3.connect(str(self.store.path)) as db:
            self.assertEqual(json.loads(db.execute("SELECT payload FROM quotes").fetchone()[0])["category"], "case")
        db.close()
        raw = self.store.path.read_bytes() + json.dumps(result).encode()
        for key in (self.sid, self.lid, self.aid, self.name, "synthetic-only", "alternate-id", "武器箱"):
            self.assertNotIn(key.encode(), raw)

    def test_pending_to_live_disappearance_then_sale_is_not_a_cancellation(self):
        self.enable()
        self.listed(status="pending")
        self.assertEqual(self.actual()["pending"], 1)
        self.now += 2
        self.listed(self.lid)
        self.ledger.reconcile_active_listings(set(), complete=False)
        self.assertEqual(self.actual()["observing"], 1)
        self.ledger.reconcile_active_listings(set(), complete=True)
        self.assertEqual(self.ledger.get_status(self.aid), "cancelled")
        self.assertEqual((self.actual()["unknown"], self.actual()["cancelled"]), (1, 0))
        self.assertEqual(self.actual()["unknown_pct"], 100)
        self.assertEqual(self.store.observe_sales(self.sid, self.history()), 1)
        self.assertEqual(self.store.observe_sales(self.sid, self.history()), 0)
        self.listed(self.lid)
        row = self.actual()
        self.assertEqual((row["total"], row["sold"], row["net_cents"]), (1, 1, 8520))

    def test_returned_inventory_vs_stale_and_explicit_cancellation(self):
        self.enable()
        self.listed(self.lid)
        self.listed("second", aid="two", status="pending")
        self.ledger.reconcile_active_listings(set(), inventory_asset_ids={self.aid, "two"},
                                              inventory_synced_at=self.now - 1)
        self.assertEqual(self.actual()["unknown"], 2)
        self.ledger.reconcile_unverified_with_sold_events(
            [], [], inventory_asset_ids=["two"], inventory_synced_at=self.now + 1)
        self.assertEqual(self.actual()["cancelled"], 1)
        self.now += 3
        self.listed("new-id")
        self.ledger.mark_cancelled(self.aid)
        self.assertEqual(self.actual()["cancelled"], 2)
        self.assertEqual(self.store.observe_sales(self.sid, self.history(listing_id="new-id")), 0)

    def test_uncertain_submit_manual_resolution_and_failed_writes_are_not_sales(self):
        self.enable()
        self.listed(status="unverified")
        self.ledger.resolve_unverified([self.aid], "sold", inventory_asset_ids=set())
        self.assertEqual((self.actual()["unknown"], self.actual()["priced"]), (1, 0))
        self.assertEqual((self.actual()["sold"], self.actual()["net_cents"]), (0, 0))
        with patch.object(self.ledger, "save", side_effect=OSError("local error")):
            with self.assertRaises(OSError):
                self.listed("other", aid="new")
        self.assertEqual(self.actual()["total"], 1)

    def test_conflicting_game_lid_item_time_account_and_rate_limit_are_not_evidence(self):
        self.enable()
        self.listed(self.lid)
        for fields in (dict(appid=570), dict(appid=None), dict(listing_id="conflict"),
                       dict(market_hash_name="wrong"), dict(time_event_sec=self.now - 1),
                       dict(time_event_sec=self.now + 1), dict(time_event_sec=float("nan"))):
            self.assertEqual(self.store.observe_sales(self.sid, self.history(**fields)), 0, fields)
        self.assertEqual(self.store.observe_sales(self.sid, dict(self.history(), rate_limited=True)), 0)
        self.store.configure(self.other, "enable")
        self.assertEqual(self.store.observe_sales(self.other, self.history()), 0)
        self.assertEqual(self.actual()["sold"], 0)
        self.assertFalse(self.store.report(self.sid)["write_failed"])

    def test_review_actions_require_live_generation_cny_and_account(self):
        action = self.backend.pricing_feedback_action
        report = action({})
        self.assertTrue(report["ok"])
        for bad in (None, False, report["generation"] + 1):
            self.assertFalse(action({"action": "enable", "generation": bad})["ok"])
        self.assertFalse(action({"action": "enable", "horizon": "bogus", "generation": 0})["ok"])
        self.assertFalse(self.store.path.exists())
        self.assertTrue(action({"action": "enable", "generation": report["generation"]})["enabled"])
        self.listed(self.lid)
        self.backend._account_generation += 1
        self.assertFalse(action({"action": "clear", "generation": report["generation"]})["ok"])
        self.assertEqual(self.actual()["total"], 1)
        self.backend.config.currency = 1
        self.assertFalse(action({})["ok"])
        self.backend.config.currency = 23
        self.backend.config.steam_id = ""
        self.assertFalse(action({})["ok"])
        self.client.fetch_market_sale_history.assert_not_called()

    def test_explicit_feedback_lookup_is_read_only_and_respects_cooldown(self):
        self.enable()
        self.listed(self.lid)
        self.ledger.reconcile_active_listings(set())
        self.listed("not-sold", aid="another")
        self.client.fetch_market_sale_history = Mock(return_value=self.history())
        action = self.backend.pricing_feedback_action
        params = dict(action="verify", generation=action({})["generation"])
        self.assertEqual(action(params)["actual"]["sold"], 1)
        self.assertEqual(self.ledger.get_status(self.aid), "cancelled")
        self.assertIn("冷却", action(params)["message"])
        self.assertEqual(self.backend._last_auto_history_verify_at, 0)
        self.client.fetch_market_sale_history.assert_called_once()
        self.assertEqual(self.client.fetch_market_sale_history.call_args.kwargs["max_pages"], 5)
        self.client.fetch_orderbook.assert_not_called()

    def test_normal_history_reconciliation_reuses_one_positive_response(self):
        self.enable()
        self.listed(self.lid, status="unverified")
        self.client.fetch_market_sale_history = Mock(return_value=self.history())
        with patch.object(self.backend, "_rebuild_my_listing_valuations_from_sources"):
            result = self.backend.verify_unverified_listings()
        self.client.fetch_market_sale_history.assert_called_once()
        self.assertEqual(result["resolvedSold"], 1)
        self.assertEqual(self.actual()["net_cents"], 8520)

    def test_wrong_session_and_account_switch_discard_sale_evidence(self):
        self.enable()
        self.listed(self.lid)
        action = self.backend.pricing_feedback_action
        params = dict(action="verify", generation=action({})["generation"])
        self.backend.config.steam_login_secure = self.other + "||synthetic"
        self.assertIn("账号", action(params)["message"])
        self.client.fetch_market_sale_history.assert_not_called()
        self.backend.config.steam_login_secure = self.sid + "%7C%7Csynthetic"

        def swap(**kwargs):
            self.backend._account_generation += 1
            return self.history()

        self.client.fetch_market_sale_history = Mock(side_effect=swap)
        self.assertFalse(action(params)["ok"])
        self.assertEqual(self.actual()["sold"], 0)

    def test_manual_quote_and_follow_up_history_pipeline(self):
        self.enable()
        self.backend.valuations = [self.quote()]
        self.store.clock = lambda: int(time.time())
        result = self.backend.refresh_item_quote_if_stale(self.name, app_id=730, force=True)
        self.assertTrue(result["refreshed"])
        self.assertEqual(self.store.report(self.sid)["comparison"]["samples"], 1)
        ts = int(self.backend.valuations[0].cached_at)
        self.store.clock = lambda: ts + DAY + 7200
        self.client.fetch_history.return_value = [
            PricePoint(dt.datetime.utcfromtimestamp(ts + i), 100, 10)
            for i in (-3600, DAY, DAY + 3600)]
        self.backend._resolve_history(self.name, 730, force_refresh=True)
        self.assertEqual(self.store.report(self.sid)["comparison"]["eligible"], 1)
        self.client.fetch_market_sale_history.assert_not_called()

    def test_sale_amount_requires_positive_cny_cents_and_can_be_completed_later(self):
        self.enable()
        self.listed()
        self.assertEqual(self.store.observe_sales(self.sid, self.history(received_currencyid=1)), 1)
        for amount in (0, True, "1.0", None, -10, 10001):
            self.store.observe_sales(self.sid, self.history(received_currencyid=23, received_amount=amount))
        self.assertEqual((self.actual()["sold"], self.actual()["net_known"]), (1, 0))
        self.assertIsNotNone(self.store.oldest_open(self.sid))
        self.store.observe_sales(self.sid, self.history(received_currencyid=23))
        self.assertEqual(self.actual()["net_cents"], 8520)
        self.assertIsNone(self.store.oldest_open(self.sid))

    def test_imported_ledger_age_and_sold_ids_do_not_prove_a_new_sale(self):
        self.listed(self.lid)
        self.now += 3 * DAY
        self.enable()
        self.listed(self.lid)
        self.assertEqual(self.actual()["observing"], 1)
        self.assertEqual(self.store.observe_sales(self.sid, self.history(time_event_sec=self.now - 1)), 0)
        self.assertEqual(self.store.observe_sales(self.sid, dict(self.history(), ok="false")), 0)
        evidence = dict(self.history(), sold_listing_ids=set(), sold_asset_ids=set())
        self.assertEqual(self.store.observe_sales(self.sid, evidence), 0)
        self.now += 60
        self.listed("new-lid")
        self.assertEqual(self.store.observe_sales(self.sid, self.history()), 0)
        self.assertEqual(self.store.observe_sales(self.sid, self.history(listing_id="new-lid")), 1)

    def test_later_complete_inventory_can_settle_an_unknown_return(self):
        self.enable()
        self.listed(self.lid)
        self.now += 1
        self.ledger.reconcile_active_listings(set(), complete=True)
        self.assertEqual(self.actual()["unknown"], 1)
        self.now += 60
        for complete, stamp in ((False, self.now), (True, None)):
            self.ledger.reconcile_active_listings(set(), complete=complete,
                                                  inventory_asset_ids={self.aid}, inventory_synced_at=stamp)
            self.assertEqual(self.actual()["unknown"], 1)
        self.ledger.reconcile_active_listings(set(), complete=True, inventory_asset_ids={self.aid},
                                              inventory_synced_at=self.now)
        self.assertEqual(self.actual()["cancelled"], 1)

    def test_report_snapshot_does_not_block_new_listing_or_merge_keys(self):
        self.enable()
        for name in ("0", self.name):
            for app in (730, 570):
                val = self.quote()
                val.group.market_hash_name = name
                val.group.app_id = app
                self.store.observe_quote(self.sid, val, "T1")
        with self.store._session(self.sid, readonly=True) as (db, owner, _):
            self.listed(self.lid)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM offers WHERE owner=?", (owner,)).fetchone()[0], 0)
        report = self.store.report(self.sid)
        self.assertFalse(report["write_failed"])
        self.assertEqual((report["actual"]["total"], report["comparison"]["samples"]), (1, 4))

    def test_http_review_endpoint_requires_csrf_and_only_returns_aggregates(self):
        server, port = create_apple_http_server(self.backend)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def post(payload, csrf=True):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            try:
                headers = {"Content-Type": "application/json"}
                if csrf:
                    headers["X-CSRF-Token"] = server.csrf_token
                conn.request("POST", "/api/pricing_feedback", json.dumps(payload), headers=headers)
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()

        self.assertEqual(post({"action": "enable", "generation": 0}, csrf=False)[0], 403)
        self.assertFalse(self.store.path.exists())
        status, first = post({})
        self.assertEqual(status, 200)
        params = {"generation": first["generation"], "action": "enable"}
        self.assertTrue(post(params)[1]["enabled"])
        self.listed(self.lid)
        response = post({"horizon": "DEADLINE"})[1]
        self.assertEqual(response["actual"]["total"], 1)
        for value in (self.sid, self.name, self.aid, self.lid):
            self.assertNotIn(value, json.dumps(response))
        params["action"] = "clear"
        self.assertFalse(post(params)[1]["has_data"])
        self.assertEqual(self.ledger.get_status(self.aid), "listed")
        self.client.fetch_market_sale_history.assert_not_called()

    def test_relist_separates_attempts_ambiguous_asset_only_match_stays_unknown(self):
        self.enable()
        self.listed(self.lid)
        self.now += 1
        self.listed("replacement")
        self.assertEqual((self.actual()["unknown"], self.actual()["observing"]), (1, 1))
        self.assertEqual(self.store.observe_sales(self.sid, self.history(listing_id="")), 0)
        self.assertEqual(self.store.observe_sales(self.sid, self.history(listing_id="replacement")), 1)
        self.assertEqual(self.actual()["sold"], 1)

    def test_pending_to_listed_preserves_first_seen_and_relist_resets_it(self):
        self.enable()
        self.listed(self.lid, status="pending")
        self.now += DAY - 1
        self.assertEqual(self.actual()["pending"], 1)
        self.listed(self.lid)
        self.assertEqual(self.actual()["observing"], 1)
        self.now += 1
        self.assertEqual(self.actual()["unknown"], 1)
        self.listed(self.lid)
        self.assertEqual(self.actual()["unsold_24h"], 1)
        self.ledger.mark_cancelled(self.aid)
        self.now += 1
        self.listed("replacement")
        report = self.actual()
        self.assertEqual((report["total"], report["cancelled"], report["observing"]), (2, 1, 1))

    def test_stale_then_confirmed_sale_without_amount_keeps_report_contract(self):
        self.enable()
        self.listed(self.lid)
        self.now += DAY
        self.assertEqual(self.actual()["unknown"], 1)
        self.assertEqual(self.store.observe_sales(self.sid, self.history(received_amount=None)), 1)
        self.now += DAY + 1
        self.assertEqual(self.actual(), dict(
            total=1, sold=1, cancelled=0, pending=0, hold=0, unknown=0, observing=0,
            unsold_24h=0, net_known=0, net_cents=0, priced=1, linked=0,
            mean_buyer=9999, unknown_pct=0))

    def test_missing_confirmation_after_24_hours_does_not_become_unsold_by_age_alone(self):
        self.enable()
        self.listed(self.lid)
        self.now += DAY + 1
        self.assertEqual(self.actual()["unknown"], 1)
        self.listed(self.lid)
        self.assertEqual(self.actual()["unsold_24h"], 1)
        self.assertEqual(self.actual()["unknown"], 0)
        self.now += RETENTION + DAY
        self.listed("another", aid="new")
        self.assertEqual(self.actual()["total"], 1)

    def test_database_or_callback_failure_does_not_change_ledger_state(self):
        self.store.path.write_bytes(b"broken")
        self.listed(self.lid)
        self.assertEqual(self.ledger.get_status(self.aid), "listed")
        self.assertFalse(self.backend.pricing_feedback_action({})["ok"])
        self.ledger.on_feedback = Mock(side_effect=RuntimeError("broken"))
        self.ledger.mark_cancelled(self.aid)
        self.assertEqual(self.ledger.get_status(self.aid), "cancelled")

    def test_no_synthetic_cached_or_locked_price_frames(self):
        self.enable()
        for field in ("watch_is_display_only", "quote_is_placeholder", "restored_from_cache"):
            val = self.quote()
            setattr(val, field, True)
            self.store.observe_quote(self.sid, val, "T1")
        val = self.quote()
        val.group.excluded_self_use = True
        self.store.observe_quote(self.sid, val, "T1")
        val.group.excluded_self_use = False
        val.group.asset_ids = []
        val.group.cooldown_asset_ids = [self.aid]
        self.store.observe_quote(self.sid, val, "T1")
        self.assertFalse(self.store.report(self.sid)["has_data"])

    def test_history_coverage_only_from_fresh_complete_span_and_same_app(self):
        self.enable()
        val = self.quote()
        self.store.observe_quote(self.sid, val, "T1")
        self.store.observe_quote(self.sid, val, "T1")
        self.now += DAY + 3600
        points = [PricePoint(dt.datetime.utcfromtimestamp(self.now - i), 100, 10)
                  for i in (DAY + 7200, 3600, 0)]
        for curve in (points[:1], points[1:], PriceHistory(points, "unavailable")):
            self.store.observe_history(self.sid, 730, self.name, curve)
        self.store.observe_history(self.sid, 570, self.name, points)
        self.assertEqual(self.store.report(self.sid)["comparison"]["unknown"], 1)
        self.store.observe_history(self.sid, 730, self.name, points)
        self.store.observe_history(self.sid, 730, self.name, points)
        result = self.store.report(self.sid)["comparison"]
        self.assertEqual((result["samples"], result["eligible"]), (1, 1))
        self.assertEqual(result["policies"]["ask"]["low_pct"], 0)
        self.assertEqual(result["policies"]["ask"]["high_pct"], 100)
        self.assertFalse(self.store.report(self.sid)["write_failed"])

    def test_feedback_error_is_account_scoped_and_no_raw_baseline_cache(self):
        self.enable()
        val = self.quote()
        self.assertNotIn("unrestricted_t14_cny", val.to_cache_dict())
        with patch("src.pricing_feedback.freeze_quote", side_effect=ValueError("broken data")):
            self.store.observe_quote(self.sid, val, "T1")
        self.assertTrue(self.store.report(self.sid)["write_failed"])
        self.assertFalse(self.store.report(self.other)["write_failed"])
