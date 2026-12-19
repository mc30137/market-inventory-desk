"""Wave 1 trading safety. Network and wallet responses are local test doubles."""

import datetime as dt
import json
from concurrent.futures import ThreadPoolExecutor
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import Mock, patch

from src.apple_server import AppleDesktopBackend, create_apple_http_server
from src.listing_patrol_mixin import ActiveListing
from src.models import (
    AppConfig, InventoryGroup, ItemValuation, OrderTier, SellResult, SteamFeeCalculator,
)
from src.steam_client import SteamClient
from src.storage import PersistenceManager


class TradingFixture(unittest.TestCase):
    A = "76561198000000001"
    B = "76561198000000002"
    NAME = "Test Case"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(SteamFeeCalculator.reset_defaults)
        SteamFeeCalculator.reset_defaults()
        self.path = Path(tmp.name)
        self.cfg = AppConfig(
            steam_id=self.A, steam_login_secure=self.A + "||test", session_id="test",
            config_file=str(self.path / "cfg.json"),
            exclusion_file=str(self.path / "excluded_items.json"),
            listed_assets_file=str(self.path / "listed.json"),
            inventory_cache_file=str(self.path / "inventory.json"),
            purchase_ledger_file=str(self.path / "purchases.json"),
            cache_file=str(self.path / "names.json"),
        )
        self.be = AppleDesktopBackend(self.cfg)
        self.be._ensure_wallet_fee_synced = Mock()
        self.be.batch_coordinator.on_batch_complete = None
        self.client = self.be.client
        self.client.wallet_trade_error = lambda: None  # synthetic CNY session
        self.client.validate_session_credentials = Mock(return_value=(True, ""))
        self.client.fetch_history = Mock(return_value=[])
        self.client.fetch_orderbook = Mock(return_value=([OrderTier(10, 1, 1)], 9))
        self.client.fetch_price_overview = Mock(side_effect=RuntimeError("offline"))
        self.client.fetch_external_cash_price = Mock(return_value=None)
        self.client.cancel_market_listing = Mock(return_value=(True, "ok"))
        self.client.sell_item_structured = Mock()
        self.ledger = self.be.listed_ledger
        self.val = self.valuation("a")
        self.be.valuations = [self.val]
        self.listing = ActiveListing("123", "a", self.NAME, 15.0, app_id=730)
        self.be.active_market_listings = [self.listing]

    def valuation(self, asset):
        group = InventoryGroup(self.NAME, "测试", 730, 2, True, "箱", [asset])
        return self.be.engine.evaluate_item(group, [OrderTier(10, 3, 3)], 9, [])

    def switch_account(self):
        self.be.save_config_dict({"steam_login_secure": self.B + "%7C%7Ctest"})
        self.assertEqual(self.be._current_account_guard()[1], self.B)


class TradingSafety(TradingFixture):
    def test_explorer_fallback_is_display_only(self):
        self.client.fetch_orderbook.side_effect = RuntimeError("offline")
        before = self.val.to_cache_dict()
        item = self.be.inspect_market_item(self.NAME, assumed_buy_cost_cny=3.95)
        self.assertTrue(item["isMarketWatch"] and item["quoteIsPlaceholder"])
        self.assertGreaterEqual(len(item["history"]), 20)
        self.assertTrue(item["historyIsIllustrative"])
        watch = self.be.market_watch_valuations[self.NAME]
        self.assertEqual(watch.metrics.history, [])
        self.assertEqual(watch.metrics.bid1_cny, 0)
        self.assertEqual(watch.metrics.daily_volume_7d, 0)
        self.assertEqual(watch.quote_source, "catalog_default")
        self.assertTrue(watch.quote_is_placeholder)
        self.assertIs(self.be.valuations[0], self.val)
        self.assertEqual(self.val.to_cache_dict(), before)
        key = (730, self.NAME)
        self.assertIs(self.be._collect_relist_context()[1][key], self.val)
        self.be.valuations = []
        self.assertNotIn(key, self.be._collect_relist_context()[1])

    def test_synthetic_history_or_ladder_cannot_supply_relist_prices(self):
        self.be.valuations.clear()
        self.be.inspect_market_item(self.NAME)
        self.assertTrue(self.be.market_watch_valuations[self.NAME].watch_is_display_only)
        self.assertFalse(self.be._collect_relist_context()[1])
        self.client.fetch_orderbook.side_effect = RuntimeError("offline")
        self.client.fetch_price_overview = Mock(return_value=10)
        self.be.inspect_market_item(self.NAME)
        self.assertFalse(self.be._collect_relist_context()[1])

    def test_real_explorer_price_preserves_inventory_history_and_cost(self):
        self.val.group.unit_buy_cost_cny = 2.0
        self.val.override_buyer_cny = 12.0
        self.client.fetch_orderbook.side_effect = RuntimeError("offline")
        self.client.fetch_price_overview = Mock(return_value=9.8)
        self.be.inspect_market_item(self.NAME, assumed_buy_cost_cny=7.0)
        live = self.be.valuations[0]
        self.assertEqual(live.quote_source, "priceoverview_lowest")
        self.assertFalse(live.quote_is_placeholder)
        self.assertFalse(live.metrics.history)
        self.assertEqual(live.override_buyer_cny, 12)
        self.assertEqual(live.group.unit_buy_cost_cny, 2)

    def test_legacy_validation_before_cancel(self):
        run = self.be.reprice_or_cancel_my_listings
        for action, ids, price in [
            ("bad", None, 0), ("cancel_only", [], 0), ("cancel_only", None, 2),
            ("reprice_custom", None, 0), ("reprice_custom", ["confirm_1"], 10),
        ]:
            result = run(self.NAME, ids, action, price)
            self.assertFalse(result["ok"])
            self.assertTrue(result["errors"])
        self.cfg.min_price_cny = 5
        self.cfg.min_acceptable_price_cny = 1
        for obj, attr, value in [
            (self.val, "halted_by_circuit_breaker", True),
            (self.val, "quote_is_placeholder", True),
            (self.val.group, "excluded_self_use", True),
            (self.listing, "status", "on_hold"),
            (self.listing, "asset_id", ""),
            (self.val, "reservation_floor_cny", 12),
        ]:
            with self.subTest(attr=attr), patch.object(obj, attr, value):
                self.assertFalse(run(self.NAME, None, "reprice_custom", 10)["ok"])
        self.assertFalse(run(self.NAME, None, "reprice_custom", 4)["ok"])
        with patch.object(self.be.batch_coordinator, "status", return_value={"running": True}):
            self.assertFalse(run(self.NAME, action="cancel_only")["ok"])
        self.client.cancel_market_listing.assert_not_called()
        self.client.sell_item_structured.assert_not_called()

    def test_http_unknown_action_rejected(self):
        server, port = create_apple_http_server(self.be, "127.0.0.1", 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/reprice_my_listing",
                data=json.dumps({"hashName": self.NAME, "action": "typo"}).encode(),
                headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf_token},
            )
            with urllib.request.urlopen(req, timeout=5) as response:
                result = json.load(response)
            self.assertFalse(result["ok"])
            self.assertTrue(result["errors"])
            self.client.cancel_market_listing.assert_not_called()
        finally:
            server.shutdown()
            thread.join(3)
            server.server_close()

    def test_legacy_confirm_and_unknown_outcomes_with_real_quote(self):
        for pending in (True, False):
            self.be.active_market_listings = [self.listing]
            self.client.sell_item_structured.side_effect = [
                SellResult("a", self.NAME, True, requires_confirmation=True)
                if pending else TimeoutError("offline")
            ]
            result = self.be.reprice_or_cancel_my_listings(self.NAME, None, "reprice_custom", 10)
            self.assertEqual(result["cancelled"], 1)
            if pending:
                self.assertIn("重挂操作成功", result["message"])
                self.assertIn("待手机 Steam App 确认", result["message"])
                self.assertTrue(result["requiresConfirmation"])
            else:
                self.assertEqual(self.ledger.get_status("a"), "unverified")
                self.assertTrue(result["errors"])
                self.assertNotIn("✅", result["message"])

    def test_overrides_enforced_in_all_sell_layers(self):
        batch = self.val.get_active_batches("T1", True)[0]
        self.cfg.min_price_cny = 5
        for halt, floor, price in [(True, 0, 12), (False, 8, 7), (False, 0, 4)]:
            self.val.halted_by_circuit_breaker = halt
            self.val.reservation_floor_cny = floor
            self.val.override_buyer_cny = price
            self.assertFalse(self.val.override_allowed(5))
            self.assertEqual(self.val.get_active_batches("T1", True, 5), [])
            self.assertEqual(self.be.batch_coordinator.build_plan([self.val], "T1", True)[0], [])
            self.assertTrue(self.be._preflight_batch_sell_item(self.val, batch, "a", "T1"))
            item = self.be.get_state_payload()["items"][0]
            self.assertEqual((item["sellableQuantity"], item["batches"]), (0, []))

    def test_relist_exclusion_guards_and_cancel_only(self):
        coord = self.be.batch_relist_coordinator
        plan_id = self.be.preview_batch_relist({"mode": "all_to_ask1"})["planId"]

        def check(reason):
            plan, _, reasons = coord.build_plan(
                [self.listing], {self.NAME: self.val}, mode="all_to_ask1"
            )
            self.assertEqual(plan, [])
            self.assertEqual((reasons[reason], reasons["unactionable"]), (1, 0))
            cancel, _ = coord.evaluate_listing_action(
                self.listing, None, mode="targeted", action="cancel_only"
            )
            self.assertIsNotNone(cancel)

        self.val.group.excluded_self_use = True
        check("selfUse")
        self.val.group.excluded_self_use = False
        PersistenceManager.set_item_self_use(self.NAME, True, self.cfg.exclusion_file)
        check("selfUse")
        Path(self.cfg.exclusion_file).write_text("{", encoding="utf-8")
        check("exclusionCorrupted")
        preview = self.be.preview_batch_relist({"mode": "all_to_ask1"})
        self.assertFalse(preview["ok"])
        self.assertIn("自用记忆文件已损坏", preview["message"])
        result = self.be.start_batch_relist({"mode": "all_to_ask1", "planId": plan_id, "async_mode": False})
        self.assertFalse(result["ok"])
        self.assertIs(coord.status()["ok"], False)
        self.assertEqual(result["summary"]["total"], 0)
        self.client.cancel_market_listing.assert_not_called()
        self.listing.status = "on_hold"
        self.be.valuations = []
        self.assertTrue(self.be.reprice_or_cancel_my_listings(self.NAME, action="cancel_only")["ok"])

    def test_corrupt_preferences_allow_batch_cancel_only(self):
        Path(self.cfg.exclusion_file).write_text("{", encoding="utf-8")
        payload = dict(mode="targeted", action="cancel_only", hashName=self.NAME)
        preview = self.be.preview_batch_relist(payload)
        self.assertTrue(preview["ok"])
        result = self.be.start_batch_relist(dict(payload, planId=preview["planId"]))
        self.assertTrue(result["ok"])
        self.assertEqual(result["summary"]["cancelled"], 1)
        self.client.sell_item_structured.assert_not_called()

    def test_reject_boolean_and_invalid_batch_targets(self):
        for target in (True, False, None, "oops", float("inf"), float("nan")):
            payload = dict(mode="targeted", action="reprice_custom", hashName=self.NAME,
                           targetBuyerCny=target)
            self.assertFalse(self.be.preview_batch_relist(payload)["ok"])
            self.assertFalse(self.be.start_batch_relist(payload)["ok"])
            entry, reason = self.be.batch_relist_coordinator.evaluate_listing_action(
                self.listing, self.val, mode="targeted", action="reprice_custom",
                target_buyer_cny=target,
            )
            self.assertIsNone(entry)
            self.assertEqual(reason, "unactionable")
        self.client.cancel_market_listing.assert_not_called()

    def test_patrol_exclusion_corruption_and_queue(self):
        self.client.fetch_my_active_listings = Mock(return_value=[self.listing])
        with patch.object(self.be.batch_relist_coordinator, "status", return_value={"running": True}):
            self.assertFalse(self.be.run_deadline_and_pump_patrol()["ok"])
        self.client.fetch_my_active_listings.assert_not_called()
        self.val.group.excluded_self_use = True
        self.be.run_deadline_and_pump_patrol()
        self.client.cancel_market_listing.assert_not_called()
        self.val.group.excluded_self_use = False
        Path(self.cfg.exclusion_file).write_text("{", encoding="utf-8")
        self.val.deadline_date = "2026-12-20"
        report = self.be.run_deadline_and_pump_patrol(now=dt.datetime(2026, 12, 20, 19))
        self.assertEqual(report["cancelled"], 1)
        self.client.sell_item_structured.assert_not_called()

    def test_patrol_stricter_floor_and_account_change_after_cancel(self):
        self.client.fetch_my_active_listings = Mock(return_value=[self.listing])
        self.cfg.min_price_cny, self.cfg.min_acceptable_price_cny = 12, 1
        self.be.run_deadline_and_pump_patrol()
        self.client.sell_item_structured.assert_not_called()
        self.cfg.min_price_cny = 0
        self.client.cancel_market_listing.side_effect = lambda lid: (self.switch_account() or True, "ok")
        self.assertFalse(self.be.run_deadline_and_pump_patrol()["ok"])
        record = self.ledger.listed["a"]
        self.assertEqual((record["steam_id"], record["app_id"]), (self.A, 730))
        self.client.sell_item_structured.assert_not_called()

    def test_toggle_during_cancel_leaves_item_cancelled(self):
        def cancel(lid):
            PersistenceManager.set_item_self_use(self.NAME, True, self.cfg.exclusion_file)
            return True, "ok"

        plan_id = self.be.preview_batch_relist({"mode": "all_to_ask1"})["planId"]
        self.client.cancel_market_listing.side_effect = cancel
        result = self.be.start_batch_relist({"mode": "all_to_ask1", "planId": plan_id, "async_mode": False})
        self.assertEqual(result["summary"]["cancelled"], 1)
        self.assertEqual(self.ledger.get_status("a"), "cancelled")
        self.assertFalse(self.be.active_market_listings)
        self.client.sell_item_structured.assert_not_called()

    def test_logout_and_login_rebind_ledger_cache_and_wallet(self):
        self.ledger.mark_listed("a", self.NAME, 100, 1.15)
        for method in ("config", "cdp", "session"):
            SteamFeeCalculator.configure_from_wallet_info({"wallet_fee_minimum": 20})
            self.be.clear_login_session()
            self.assertEqual(SteamFeeCalculator.get_fee_config()["feeMinCents"], 7)
            self.assertEqual(self.ledger.active_steam_id, "")
            self.assertFalse(self.ledger.is_blocked("a"))
            self.assertTrue(self.ledger._entry_matches_account({}))
            cookie = self.B + "%7C%7Ctest"
            if method == "config":
                self.be.save_config_dict({"steam_login_secure": cookie})
            elif method == "cdp":
                with patch("src.apple_server.extract_cookies_from_cdp",
                           return_value={"steam_login_secure": cookie}):
                    self.assertTrue(self.be.try_sync_cookies_from_cdp(force_extract=True))
            else:
                self.cfg.steam_login_secure = cookie
                self.assertTrue(self.be.save_login_session()[0])
            self.assertEqual(self.ledger.active_steam_id, self.B)
            self.assertEqual(self.be.snapshot_cache.steam_id, self.B)
            self.assertTrue(self.ledger._entry_matches_account({}))
            self.assertFalse(self.ledger.is_blocked("a"))

    def test_batch_writes_keep_original_account(self):
        for status in ("listed", "failed", "pending_confirmation", "unverified"):
            self.ledger.active_steam_id = self.A
            val = self.valuation(status)
            self.be.valuations = [val]

            def sell(aid, cents, name, price, **kwargs):
                self.ledger.active_steam_id = self.B
                if status == "unverified":
                    raise TimeoutError()
                return SellResult(aid, name, status != "failed", seller_cents=cents,
                                  buyer_cny=price, requires_confirmation=status == "pending_confirmation")

            self.client.sell_item_structured.side_effect = sell
            self.be.start_batch_sell(self.be.preview_batch_sell())
            entry = self.ledger.listed[status]
            self.assertEqual((entry["steam_id"], entry["status"]), (self.A, status))

    def test_switch_account_during_inflight_sell(self):
        entered, release = threading.Event(), threading.Event()

        def sell(aid, cents, name, price, **kwargs):
            entered.set()
            if not release.wait(5):
                raise TimeoutError()
            return SellResult(aid, name, True, seller_cents=cents, buyer_cny=price)

        self.client.sell_item_structured.side_effect = sell
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.be.start_batch_sell, self.be.preview_batch_sell())
            try:
                self.assertTrue(entered.wait(5))
                self.switch_account()
            finally:
                release.set()
            future.result(timeout=5)
        self.assertEqual(self.ledger.listed["a"]["steam_id"], self.A)
        self.assertEqual(self.ledger.listed["a"]["status"], "listed")
        self.assertFalse(self.ledger.is_blocked("a"))
        self.assertFalse(self.be.valuations)

    def test_empty_page_requires_completion_evidence(self):
        for key in ("rgItems", "rgListings"):
            self.client.last_listings_fetch_complete = True
            self.client._parse_query_action_listings_response({"eResult": 1, key: []}, "active")
            self.assertFalse(self.client.last_listings_fetch_complete)

    def test_restricted_apps_protect_unknown_ledger_entries(self):
        for aid in ("unknown", "returned"):
            self.ledger.mark_listed(aid, self.NAME, 100, 1.15)
        self.ledger.reconcile_active_listings(set(), queried_app_ids={730},
                                              inventory_asset_ids={"returned"})
        self.assertEqual(self.ledger.get_status("unknown"), "listed")
        self.assertEqual(self.ledger.get_status("returned"), "cancelled")
        self.ledger.reconcile_active_listings(set(), queried_app_ids={730, 570})
        self.assertEqual(self.ledger.get_status("unknown"), "cancelled")

    def test_partial_or_repeated_pages_do_not_release_assets(self):
        self.ledger.mark_listed("a", self.NAME, 100, 1.15)
        row = {"listingid": "45", "price": 100, "asset": {"id": "b", "appid": 730}}
        empty = {"eResult": 1, "rgItems": [], "bMore": False}
        page = {"eResult": 1, "rgItems": [row]}
        for pages in [
            [dict(page, rgItems=[dict(row, asset={})], bMore=False)],
            [page],
            [dict(page, bMore=True), dict(page, bMore=False)],
            [empty, dict(page, bMore=True), dict(page, bMore=False)],
        ]:
            self.client._request_listings_json = Mock(side_effect=pages + [empty, empty])
            items = self.client.fetch_my_active_listings()
            self.assertFalse(self.client.last_listings_fetch_complete)
            self.ledger.reconcile_active_listings(
                {x.asset_id for x in items}, complete=self.client.last_listings_fetch_complete
            )
            self.assertEqual(self.ledger.get_status("a"), "listed")

    def test_reconcile_only_queried_apps(self):
        self.ledger.mark_listed("d", "Other", 100, 1.15, app_id=570)
        self.ledger.mark_listed("a", self.NAME, 100, 1.15, app_id=730)
        self.cfg.enabled_app_ids = [730]
        self.client.fetch_my_active_listings = Mock(return_value=[])
        self.client.last_listings_fetch_complete = True
        self.be._sync_listings_once(False, True, True)
        self.assertEqual(self.ledger.get_status("d"), "listed")
        self.assertEqual(self.ledger.get_status("a"), "cancelled")

    def test_invalid_currency_trips_breaker_and_median_requires_opt_in(self):
        for value in ("USD", 0, "", True, None, 23.5, -1, 1):
            for field in ("eCurrency", "currency"):
                client = SteamClient(self.cfg)
                payload = {"success": True, "data": {"amtMinSellOrder": 100}}
                (payload["data"] if field == "eCurrency" else payload)[field] = value
                client._query_action = Mock(return_value=payload)
                with self.assertRaises(RuntimeError):
                    client.fetch_orderbook(self.NAME)
                self.assertFalse(client._orderbook_channel_open())
        client.request_json = Mock(return_value={"success": True, "median_price": "¥3.50"})
        with self.assertRaisesRegex(RuntimeError, "无有效最低价"):
            client.fetch_price_overview(self.NAME)
        self.assertEqual(client.fetch_price_overview(self.NAME, prefer_median=True), 3.50)
        self.assertEqual(client.fetch_price_overview(self.NAME, allow_median_fallback=True), 3.50)

    def test_placeholder_and_floor_survive_cache(self):
        self.val.quote_is_placeholder = True
        self.val.quote_source = "catalog_default"
        self.val.reservation_floor_cny = 8
        cache = self.be.snapshot_cache
        for save in (lambda: cache.sync_from_valuations([self.val]),
                     lambda: cache.upsert_valuation(self.val)):
            save()
            entry = cache.valuations[730, self.NAME]
            self.assertFalse(entry["currency_verified"])
            restored = ItemValuation.from_cache_dict(entry, self.val.group)
            self.assertTrue(restored.quote_is_placeholder)
            self.assertEqual((restored.quote_source, restored.reservation_floor_cny), ("catalog_default", 8))

    def test_switch_during_refresh_discards_result(self):
        new = self.valuation("b")
        gen = self.be._listing_price_refresh_generation

        def switch(*args, **kwargs):
            self.cfg.steam_id = self.B
            self.be._clear_account_runtime_state(self.B)
            self.be.valuations = [new]
            return [OrderTier(99, 1, 1)], 98

        self.client.fetch_orderbook.side_effect = switch
        result = self.be.refresh_item_quote_if_stale(self.NAME, force=True)
        self.assertEqual(result, {"ok": False, "refreshed": False, "skippedReason": "accountChanged"})
        self.assertIs(self.be.valuations[0], new)
        self.assertFalse(self.be.snapshot_cache.valuations)
        self.assertGreater(self.be._listing_price_refresh_generation, gen)

    def test_refresh_uses_live_group_and_never_resurrects_removed_assets(self):
        def edit(*args, **kwargs):
            self.val.group.asset_ids = ["changed"]
            self.val.group.cooldown_asset_ids = ["locked"]
            self.val.group.excluded_self_use = True
            self.val.group.unit_buy_cost_cny = 4
            self.val.override_buyer_cny = 12
            return [OrderTier(11, 1, 1)], 10

        self.client.fetch_orderbook.side_effect = edit
        self.assertTrue(self.be.refresh_item_quote_if_stale(self.NAME, force=True)["refreshed"])
        live = self.be.valuations[0]
        self.assertIs(live.group, self.val.group)
        self.assertEqual(live.override_buyer_cny, 12)
        self.assertEqual(live.group.cooldown_asset_ids, ["locked"])
        self.assertEqual(self.be.snapshot_cache.valuations[730, self.NAME]["assets"], ["changed"])

        def remove(*args, **kwargs):
            self.be.valuations.clear()
            return [OrderTier(20, 1, 1)], 18

        self.client.fetch_orderbook.side_effect = remove
        with patch.object(self.be.snapshot_cache, "upsert_valuation") as write:
            result = self.be.refresh_item_quote_if_stale(self.NAME, force=True)
            self.assertFalse(result["refreshed"])
            write.assert_not_called()
