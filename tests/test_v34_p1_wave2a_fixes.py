"""Offline regression tests for listing snapshots, execution prices and purchase costs."""

import datetime as dt
import time
import urllib.error
from unittest.mock import Mock, patch

from src.apple_server import AppleDesktopBackend
from src.listing_patrol_mixin import ActiveListing, ListingFetchResult, compute_stale_markdown_plan
from src.models import ItemValuation, OrderTier, PricePoint, SellResult, SteamFeeCalculator
from src.storage import PersistenceManager

if __package__:
    from .test_v33_p0_safety_fixes import TradingFixture
else:
    from test_v33_p0_safety_fixes import TradingFixture


class Wave2Safety(TradingFixture):
    @staticmethod
    def row(lid, app_id=730, currency=23):
        return {"listingid": lid, "price": 100, "currencyid": currency,
                "asset": {"id": "a" + lid, "appid": app_id}}

    def test_disabled_page_advances_and_result_owns_diagnostics(self):
        self.cfg.enabled_app_ids = [730]
        empty = {"rgItems": [], "cTotal": 0}
        first = {"rgItems": [self.row("1", 570)], "bMore": True}
        last = {"rgItems": [self.row("2", "730", "2023")], "cTotal": 2}
        self.client._request_listings_json = Mock(side_effect=[first, last, empty, empty])
        result = self.client.fetch_my_active_listings_result()
        self.assertTrue(result.complete, result.error)
        self.assertEqual(result.raw_row_count, 2)
        self.assertEqual([item.listing_id for item in result.listings], ["2"])
        self.assertTrue(all(result.categories_ok.values()))
        self.client.last_listings_categories_ok["active"] = False
        self.assertTrue(result.categories_ok["active"])
        self.client._request_listings_json = Mock(side_effect=[first, dict(first, bMore=False)])
        self.assertEqual(self.client.fetch_my_active_listings(), [])
        self.assertFalse(self.client.last_listings_fetch_complete)

    def test_partial_page_keeps_later_valid_rows_without_proving_completeness(self):
        first = {"rgItems": [self.row("1", 440), self.row("2")], "bMore": True}
        last = {"rgItems": [self.row("3")], "bMore": False}
        empty = {"rgItems": [], "cTotal": 0}
        self.client._request_listings_json = Mock(side_effect=[first, last, empty, empty])
        result = self.client.fetch_my_active_listings_result()
        self.assertFalse(result.complete)
        self.assertFalse(result.categories_ok["active"])
        self.assertEqual([item.listing_id for item in result.listings], ["2", "3"])

    def test_legacy_success_ignores_previous_error(self):
        self.client.last_listings_error = "old"
        self.client.last_listings_fetch_complete = True
        self.client.fetch_my_active_listings = lambda: []
        self.ledger.mark_listed("a", self.NAME, 100, 1.15)
        self.be._sync_listings_once(False, True, True)
        self.assertEqual(self.ledger.get_status("a"), "cancelled")

    def test_malformed_app_or_currency_taints_even_mixed_page(self):
        for app_id, currency in [(True, 23), (730.1, 23), ("bad", 23), (440, 23),
                                 (None, 23), (730, 23.5), (730, True), (730, None)]:
            self.client.last_listings_fetch_complete = True
            page = {"rgListings": [self.row("1"), self.row("2", app_id, currency)], "bMore": False}
            self.client._parse_query_action_listings_response(page, "active")
            self.assertFalse(self.client.last_listings_fetch_complete, (app_id, currency))

    def test_sync_and_patrol_use_call_metadata_under_lock(self):
        self.ledger.mark_listed("a", self.NAME, 100, 1.15, app_id=730)
        self.client.last_listings_fetch_complete = True
        locks = []

        def fetch(**kwargs):
            locks.append(self.be._listing_request_lock.locked())
            return ListingFetchResult((), False, "partial", False, {}, 0)

        self.client.fetch_my_active_listings_result = fetch
        self.be._sync_listings_once(False, True, True)
        self.assertTrue(self.ledger.is_blocked("a"))
        self.assertFalse(self.be.run_deadline_and_pump_patrol()["ok"])
        self.assertEqual(locks, [True, True])
        self.assertEqual(self.be.active_market_listings, [self.listing])

    def test_targeted_fallback_rejects_partial_revision_change_and_switch(self):
        new = ActiveListing("456", "b", self.NAME, 15, app_id=730)
        payload = dict(mode="targeted", hashName=self.NAME, listingIds=["456"], action="cancel_only")
        for cause in ("partial", "revision", "account"):
            def fetch():
                self.assertTrue(self.be._listing_request_lock.locked())
                if cause == "revision":
                    self.be._active_listings_revision += 1
                if cause == "account":
                    self.switch_account()
                return ListingFetchResult((new,), cause != "partial", "", False, {}, 1)

            self.client.fetch_my_active_listings_result = fetch
            self.assertFalse(self.be.start_batch_relist(payload)["ok"])
            self.assertEqual(self.be.active_market_listings, [] if cause == "account" else [self.listing])
        self.client.cancel_market_listing.assert_not_called()

    def test_legacy_refresh_failure_and_listing_removed_during_cancel(self):
        self.val.cached_at = time.time() - 3600
        self.be.refresh_item_quote_if_stale = Mock(return_value={"refreshed": False})
        self.assertFalse(self.be.reprice_or_cancel_my_listings(self.NAME)["ok"])
        self.client.cancel_market_listing.assert_not_called()
        self.be.refresh_item_quote_if_stale.assert_called_once()
        self.val.cached_at = 0

        def cancel(lid):
            self.be.active_market_listings.clear()
            return True, "ok"

        self.client.cancel_market_listing.side_effect = cancel
        self.be.reprice_or_cancel_my_listings(self.NAME)
        self.client.cancel_market_listing.assert_called_once()
        self.client.sell_item_structured.assert_not_called()

    def test_fee_gaps_and_single_cent_drop(self):
        def plan(price, bid, floor=0):
            return compute_stale_markdown_plan(
                listed_buyer_cny=price, current_ask1_cny=price, current_bid1_cny=bid,
                age_hours=96, reservation_floor_cny=floor,
            )

        self.assertFalse(plan(1.84, 1.82)["should_reprice"])
        result = plan(1.00, 0.95)
        self.assertTrue(result["should_reprice"])
        self.assertEqual(result["suggested_buyer_cny"], 0.99)
        self.assertTrue(plan(1.00, 0.95, 1.00)["blocked_by_floor"])

    def test_t1_patrol_waits_full_stale_interval(self):
        self.cfg.stale_reprice_days = 3
        self.cfg.strategy = "T1"
        now = dt.datetime(2026, 12, 15)
        self.listing.listed_at = now - dt.timedelta(days=2)
        self.listing.buyer_pays_cny = 10
        self.client.fetch_my_active_listings = Mock(return_value=[self.listing])
        self.assertTrue(self.be.run_deadline_and_pump_patrol(now=now)["ok"])
        self.client.cancel_market_listing.assert_not_called()

    def test_preview_binding_expiry_and_price_drift(self):
        payload = {"mode": "all_to_ask1"}
        preview = self.be.preview_batch_relist(payload)
        self.assertEqual(preview["listingIds"], ["123"])
        token = preview["planId"]
        preview["expectedPrices"]["123"] = 0  # caller cannot change the saved price
        self.assertFalse(self.be.start_batch_relist(dict(payload, planId="unknown"))["ok"])
        self.assertFalse(self.be.start_batch_relist(dict(mode="stale", planId=token))["ok"])
        with patch("src.trade_preview.time.monotonic", return_value=time.monotonic() + 301):
            self.assertFalse(self.be.start_batch_relist(dict(payload, planId=token))["ok"])
        self.val.metrics.ask1_cny = 9
        result = self.be.start_batch_relist(dict(payload, planId=token))
        self.assertEqual(result["skippedReasons"]["priceDrifted"], 1)
        self.assertEqual(result["summary"]["skipped"], 1)
        self.switch_account()
        self.assertFalse(self.be.start_batch_relist(dict(payload, planId=token))["ok"])
        self.client.cancel_market_listing.assert_not_called()

    def test_preflight_rechecks_drift_after_refresh(self):
        payload = {"mode": "all_to_ask1"}
        payload["planId"] = self.be.preview_batch_relist(payload)["planId"]
        self.val.cached_at = time.time() - 3600
        self.client.fetch_orderbook.return_value = ([OrderTier(8, 1, 1)], 7)
        result = self.be.start_batch_relist(payload)
        self.assertEqual(result["skippedReasons"]["priceDrifted"], 1)
        self.client.cancel_market_listing.assert_not_called()

    def test_exact_five_percent_drop_allowed_but_only_for_previewed_listing(self):
        self.val.metrics.ask1_cny = 1.0
        payload = {"mode": "all_to_ask1"}
        preview = self.be.preview_batch_relist(payload)
        self.assertEqual(preview["expectedPrices"], {"123": 1.0})
        self.val.metrics.ask1_cny = 0.95
        self.be.active_market_listings.append(ActiveListing("456", "b", self.NAME, 3))
        self.client.sell_item_structured.return_value = SellResult("a", self.NAME, True)
        result = self.be.start_batch_relist(dict(payload, planId=preview["planId"]))
        self.assertEqual(result["summary"]["repriced"], 1)
        self.assertEqual(result["skippedReasons"]["priceDrifted"], 0)
        self.client.cancel_market_listing.assert_called_once_with("123")

    def test_watch_requires_real_history_and_real_ladder(self):
        self.be.valuations.clear()
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        self.client.fetch_history.return_value = [
            PricePoint(now - dt.timedelta(hours=i), 10, 5) for i in (3, 2, 1)
        ]
        self.be.inspect_market_item(self.NAME)
        self.assertIn((730, self.NAME), self.be._collect_relist_context()[1])
        self.client.fetch_orderbook.return_value = (10.0, 9.0, [])
        self.be.inspect_market_item(self.NAME)
        self.assertNotIn((730, self.NAME), self.be._collect_relist_context()[1])

    def test_stale_cache_and_fallback_assets_excluded_before_and_during_sell(self):
        data = self.val.to_cache_dict()
        self.assertNotIn("restored_from_cache", data)
        val = ItemValuation.from_cache_dict(data, self.val.group)
        self.assertTrue(val.restored_from_cache)
        self.be.valuations = [val]
        coord = self.be.batch_coordinator
        for stamp in (0, -1, float("nan"), float("inf"), time.time() + 400, time.time() - 3600):
            val.cached_at = stamp
            self.assertFalse(coord.build_plan([val], "T1", True)[0])
            self.assertIn("过期", self.be._preflight_batch_sell_item(val, None, "a", "T1"))
        val.cached_at = time.time()
        self.assertTrue(coord.build_plan([val], "T1", True)[0])
        self.be._stale_fallback_asset_ids = {"a"}
        self.assertFalse(coord.build_plan([val], "T1", True)[0])
        self.assertFalse(coord.build_plan([val], "T1", True, stale_fallback_ids={"a"})[0])
        self.assertIn("兜底", self.be._preflight_batch_sell_item(val, None, "a", "T1"))
        self.assertFalse(self.be.preview_batch_sell()["ok"])
        self.client.sell_item_structured.assert_not_called()

    def test_snapshot_roundtrip_does_not_renew_unknown_cached_timestamp(self):
        cache = self.be.snapshot_cache
        cache.upsert_valuation(self.val)
        cache.valuations[730, self.NAME]["cached_at"] = 0
        val = cache.snapshot_valuations()[0]
        self.assertTrue(val.restored_from_cache)
        cache.upsert_valuation(val)
        self.assertFalse(cache.snapshot_valuations()[0].trade_quote_is_fresh(1800))

    def test_inventory_pagination_rejects_missing_repeated_or_excess_cursors(self):
        def page(cursor):
            return {"success": True, "more_items": True, "last_assetid": cursor}

        for cursors, error in [([None], "缺少"), (["a", "b", "a"], "重复"),
                               (range(1, 51), "最大页数")]:
            self.client.request_json = Mock(side_effect=[page(c) for c in cursors])
            with self.assertRaisesRegex(RuntimeError, error):
                self.client._fetch_context_assets(2)
            self.assertEqual(self.client.request_json.call_count, len(cursors))

    def test_wallet_switch_or_cookie_rotation_does_not_apply_old_fees(self):
        def query(*args, **kwargs):
            self.switch_account()
            return {"wallet_info": {"wallet_fee_minimum": 19, "wallet_currency": 23}}

        self.client.wallet_trade_error = type(self.client).wallet_trade_error.__get__(self.client)
        self.client._query_action = query
        AppleDesktopBackend._ensure_wallet_fee_synced(self.be)
        self.assertFalse(self.be._wallet_fee_synced)
        self.assertEqual(SteamFeeCalculator.get_fee_config()["feeMinCents"], 7)

        def rotate(*args, **kwargs):
            self.cfg.steam_login_secure += "new"
            return {"wallet_info": {"wallet_fee_minimum": 19, "wallet_currency": 23}}

        self.client._query_action = rotate
        AppleDesktopBackend._ensure_wallet_fee_synced(self.be)
        self.assertFalse(self.be._wallet_fee_synced)
        self.assertEqual(SteamFeeCalculator.get_fee_config()["feeMinCents"], 7)
        self.client._query_action = Mock(return_value={"wallet_info": {"wallet_fee_minimum": 19, "wallet_currency": 23}})
        AppleDesktopBackend._ensure_wallet_fee_synced(self.be)
        self.assertEqual(SteamFeeCalculator.get_fee_config()["feeMinCents"], 19)

    def test_failed_listing_refresh_does_not_renew_stale_quote(self):
        self.val.cached_at = time.time() - 3600
        self.be.snapshot_cache.upsert_valuation(self.val)
        self.be.valuations.clear()
        self.client.fetch_orderbook.side_effect = RuntimeError("offline")
        self.be._rebuild_my_listing_valuations_from_sources(True)
        restored = self.be.my_listing_valuations[self.NAME]
        self.assertTrue(restored.restored_from_cache)
        self.assertEqual(restored.cached_at, self.val.cached_at)
        self.assertFalse(restored.trade_quote_is_fresh(1800))

    def test_rebuild_does_not_publish_across_accounts(self):
        self.be.valuations.clear()

        def switch(*args, **kwargs):
            self.switch_account()
            return [OrderTier(10, 1, 1)], 9

        self.client.fetch_orderbook.side_effect = switch
        self.be._rebuild_my_listing_valuations_from_sources(True)
        self.assertEqual(self.cfg.steam_id, self.B)
        self.assertFalse(self.be.my_listing_valuations)
        self.assertFalse(self.be.snapshot_cache.valuations)

    def test_lower_global_floor_and_preserve_item_floor(self):
        self.val.reservation_floor_cny = 2.0
        self.be.save_config_dict({"min_price_cny": 12})
        self.assertTrue(self.val.below_reservation_price)
        self.be.save_config_dict({"min_price_cny": 1})
        self.assertFalse(self.val.below_reservation_price)
        self.assertEqual(self.val.reservation_floor_cny, 2.0)

    def test_manual_cost_survives_buff_inventory_and_listing_restore(self):
        path = self.cfg.exclusion_file
        self.assertTrue(self.be.update_item_cost(self.NAME, 4.25))
        self.be.purchase_ledger.compute_weighted_unit_cost = Mock(return_value=(9, "BUFF账单"))
        self.be.buff_client.sync_recent_buy_orders = Mock(return_value=(1, "ok"))
        self.be.sync_buff_orders("")
        self.assertEqual(self.val.group.unit_buy_cost_cny, 4.25)
        PersistenceManager.save_buy_costs({self.NAME: 9}, path)
        self.assertEqual(PersistenceManager.load_user_item_prefs(path)[1][self.NAME], 4.25)
        self.assertEqual(PersistenceManager.load_manual_buy_costs(path)[self.NAME], 4.25)
        self.client.fetch_inventory_groups = Mock(return_value=[self.valuation("a").group])
        self.be._start_background_listing_sync = Mock()
        self.be._start_background_tier2_pricing = Mock()
        self.be._start_background_stale_listing_pricing = Mock()
        ok, msg = self.be.fetch_real_inventory(incremental=False)
        self.assertTrue(ok, msg)
        current = self.be.valuations[0]
        self.be.valuations.clear()
        self.be._rebuild_my_listing_valuations_from_sources(False)
        for v in (current, self.be.my_listing_valuations[self.NAME]):
            self.assertEqual(v.cost_source, "手动设置成本")
            self.assertFalse(v.cost_is_estimated)
            self.assertEqual(v.effective_cost_cny, 4.25)
        self.assertTrue(self.be.update_item_cost(self.NAME, 0.0))
        self.assertNotIn(self.NAME, PersistenceManager.load_manual_buy_costs(path))
        self.assertNotIn(self.NAME, PersistenceManager.load_user_item_prefs(path)[1])

    def test_global_modes_require_preview_before_any_steam_call(self):
        self.client.fetch_my_active_listings = Mock()
        for mode in ("recommended", "overpriced", "stale", "all_to_ask1"):
            for extra in ({}, {"planId": ""}, {"planId": "  "}):
                result = self.be.start_batch_relist(dict(extra, mode=mode))
                self.assertFalse(result["ok"])
                self.assertIn("预览", result["message"])
                self.assertEqual(result["summary"]["cancelled"], 0)
                direct = self.be.batch_relist_coordinator.start(
                    [self.listing], {self.NAME: self.val}, mode=mode, plan_id=extra.get("planId", "")
                )
                self.assertFalse(direct["ok"])
        for func in (self.client.cancel_market_listing, self.client.sell_item_structured,
                     self.client.fetch_my_active_listings, self.be._ensure_wallet_fee_synced,
                     self.client.validate_session_credentials):
            func.assert_not_called()

    def test_custom_target_bound_at_cent_precision(self):
        payload = dict(mode="targeted", hashName=self.NAME, action="reprice_custom", targetBuyerCny="10.00")
        payload["planId"] = self.be.preview_batch_relist(payload)["planId"]
        self.assertFalse(self.be.start_batch_relist(dict(payload, targetBuyerCny=10.01))["ok"])
        self.client.cancel_market_listing.assert_not_called()
        self.client.sell_item_structured.return_value = SellResult("a", self.NAME, True)
        self.assertEqual(self.be.start_batch_relist(dict(payload, targetBuyerCny=10))["summary"]["repriced"], 1)

    def test_floor_survives_refresh_inspect_and_newer_listing_quote(self):
        self.val.reservation_floor_cny = 11
        self.assertTrue(self.be.refresh_item_quote_if_stale(self.NAME, force=True)["refreshed"])
        self.assertEqual(self.be.valuations[0].reservation_floor_cny, 11)
        self.be.inspect_market_item(self.NAME)
        current = self.be.valuations[0]
        self.assertEqual(current.reservation_floor_cny, 11)
        self.assertTrue(current.below_reservation_price)
        newer = self.valuation("b")
        newer.cached_at = time.time() + 1
        self.be.my_listing_valuations[self.NAME] = newer
        selected = self.be._collect_relist_context()[1][(730, self.NAME)]
        self.assertEqual(selected.cached_at, newer.cached_at)
        self.assertEqual(selected.reservation_floor_cny, 11)
        self.assertEqual(self.be.preview_batch_relist({"mode": "all_to_ask1"})["total"], 0)

    def test_expired_without_any_quote_only_withdraws(self):
        self.be.valuations = []
        self.listing.listed_at = dt.datetime.utcnow() - dt.timedelta(days=30)
        self.client.fetch_my_active_listings = Mock(return_value=[self.listing])
        self.assertEqual(self.be.run_deadline_and_pump_patrol()["cancelled"], 1)
        self.client.sell_item_structured.assert_not_called()

    def test_patrol_market_low_without_valuation_never_reprices(self):
        self.be.valuations = []
        self.listing.market_low_cny = 10
        self.client.fetch_my_active_listings = Mock(return_value=[self.listing])
        for reason in ("阴跌", "已挂单 10 天", "T+1回落跟调", "T+14高位脱节"):
            with patch("src.apple_server.patrol_decision", return_value=(True, reason)):
                self.assertEqual(self.be.run_deadline_and_pump_patrol()["cancelled"], 0)
        self.client.cancel_market_listing.assert_not_called()
        self.client.sell_item_structured.assert_not_called()

    def test_patrol_requires_live_quotes_before_both_writes(self):
        self.client.fetch_my_active_listings = Mock(return_value=[self.listing])
        self.val.cached_at = time.time() - 86400
        with patch("src.apple_server.patrol_decision", return_value=(True, "阴跌")):
            self.be.run_deadline_and_pump_patrol()
            self.client.cancel_market_listing.assert_not_called()
            self.val.cached_at = time.time()

            def cancel(lid):
                stale = self.valuation("a")
                stale.cached_at = time.time() - 86400
                self.be.valuations = [stale]
                return True, "ok"

            self.client.cancel_market_listing.side_effect = cancel
            self.assertEqual(self.be.run_deadline_and_pump_patrol()["cancelled"], 1)
        self.client.sell_item_structured.assert_not_called()

    def test_discretionary_patrol_keeps_listing_if_replacement_below_floor(self):
        self.client.fetch_my_active_listings = Mock(return_value=[self.listing])
        self.val.reservation_floor_cny = self.val.metrics.ask1_cny
        with patch("src.apple_server.patrol_decision", return_value=(True, "阴跌")):
            self.be.run_deadline_and_pump_patrol()
        self.client.cancel_market_listing.assert_not_called()

    def test_protective_patrol_still_cancels_with_expired_quote(self):
        self.client.fetch_my_active_listings = Mock(return_value=[self.listing])
        self.val.cached_at = time.time() - 86400
        self.val.deadline_date = "2026-12-20"
        self.assertEqual(self.be.run_deadline_and_pump_patrol(now=dt.datetime(2026, 12, 20, 19))["cancelled"], 1)
        self.val.halted_by_circuit_breaker = True
        self.assertEqual(self.be.run_deadline_and_pump_patrol()["cancelled"], 1)
        self.client.sell_item_structured.assert_not_called()

    def test_patrol_rejects_undated_valuation_for_discretionary_writes(self):
        self.client.fetch_my_active_listings = Mock(return_value=[self.listing])
        self.val.cached_at = 0.0
        self.val.restored_from_cache = False
        self.val.quote_source = ""
        with patch("src.apple_server.patrol_decision", return_value=(True, "阴跌")):
            self.assertEqual(self.be.run_deadline_and_pump_patrol()["cancelled"], 0)
        self.client.cancel_market_listing.assert_not_called()
        self.client.sell_item_structured.assert_not_called()
        self.val.halted_by_circuit_breaker = True
        self.assertEqual(self.be.run_deadline_and_pump_patrol()["cancelled"], 1)
        self.client.sell_item_structured.assert_not_called()

    def test_pagination_preserves_earlier_diagnostic_across_erroneous_pages(self):
        empty = {"rgItems": [], "cTotal": 0}
        page1 = {"rgItems": [{"listingid": "", "price": "bad"}], "bMore": True, "cTotalListings": 5}
        page2 = {"rgItems": [self.row("2")], "bMore": False, "cTotalListings": 99}
        self.client._request_listings_json = Mock(side_effect=[page1, page2, empty, empty])
        result = self.client.fetch_my_active_listings_result()
        self.assertFalse(result.complete)
        self.assertFalse(result.categories_ok["active"])
        self.assertIn("损坏", result.error)
        self.assertNotIn("跨页总数矛盾", result.error)

        mixed_page1 = {"rgItems": [self.row("1"), {"listingid": "", "price": "bad"}], "bMore": False, "cTotalListings": 2}
        self.client._request_listings_json = Mock(side_effect=[mixed_page1, RuntimeError("secondary boom")])
        exc_result = self.client.fetch_my_active_listings_result()
        self.assertFalse(exc_result.complete)
        self.assertFalse(exc_result.categories_ok["pendingconfirmation"])
        self.assertIn("损坏", exc_result.error)
        self.assertNotIn("secondary boom", exc_result.error)

        with patch.object(self.client, "_can_use_ssr_listings_fallback", return_value=False):
            err_429 = urllib.error.HTTPError("https://steamcommunity.com/market/actions", 429, "Too Many Requests", {}, None)
            self.client._request_listings_json = Mock(side_effect=[mixed_page1, err_429])
            res_429 = self.client.fetch_my_active_listings_result()
        self.assertFalse(res_429.complete)
        self.assertTrue(res_429.rate_limited)
        self.assertIn("损坏", res_429.error)
        self.assertNotIn("429", res_429.error)

        self.client.reset_market_channel_state()
        with patch.object(self.client, "_can_use_ssr_listings_fallback", return_value=True), \
             patch.object(self.client, "_request_listings_ssr_html", side_effect=RuntimeError("ssr boom")):
            err_429_2 = urllib.error.HTTPError("https://steamcommunity.com/market/actions", 429, "Too Many Requests", {}, None)
            self.client._request_listings_json = Mock(side_effect=[mixed_page1, err_429_2])
            with self.assertRaises(RuntimeError):
                self.client.fetch_my_active_listings()
        self.assertFalse(self.client.last_listings_fetch_complete)
        self.assertIn("损坏", self.client.last_listings_error)
        self.assertNotIn("ssr boom", self.client.last_listings_error)

        self.client.reset_market_channel_state()
        mixed_more = {"rgItems": [self.row("1"), {"listingid": "", "price": "bad"}], "bMore": True, "cTotalListings": 5}
        ssr_ok = {"active": {"rgItems": [], "cTotal": 0}, "pendingconfirmation": {"rgItems": [], "cTotal": 0}, "onhold": {"rgItems": [], "cTotal": 0}}
        with patch.object(self.client, "_can_use_ssr_listings_fallback", return_value=True), \
             patch.object(self.client, "_request_listings_ssr_html", return_value="<html/>"), \
             patch.object(self.client, "_extract_ssr_listings_payloads", return_value=ssr_ok):
            err_429_3 = urllib.error.HTTPError("https://steamcommunity.com/market/actions", 429, "Too Many Requests", {}, None)
            self.client._request_listings_json = Mock(side_effect=[mixed_more, err_429_3])
            outer_ssr_res = self.client.fetch_my_active_listings_result()
        self.assertFalse(outer_ssr_res.complete)
        self.assertIn("损坏", outer_ssr_res.error)

    def test_overcount_without_final_total_in_each_category(self):
        empty = {"rgItems": [], "cTotal": 0}
        for index, category in enumerate(("active", "pendingconfirmation", "onhold")):
            first = {"rgItems": [self.row("1")], "bMore": True, "cTotalListings": 2}
            last = {"rgItems": [self.row("2"), self.row("3")], "bMore": False}
            pages = [empty] * index + [first, last] + [empty] * (2 - index)
            self.client._request_listings_json = Mock(side_effect=pages)
            result = self.client.fetch_my_active_listings_result()
            self.assertFalse(result.complete)
            self.assertFalse(result.categories_ok[category])
            self.assertEqual(len(result.listings), 3)

    def test_totals_across_pages_in_each_category(self):
        empty = {"rgItems": [], "cTotal": 0}
        for index, category in enumerate(("active", "pendingconfirmation", "onhold")):
            for extra in ({}, {"cTotal": 2}):
                first = {"rgItems": [self.row("1")], "bMore": True, "cTotalListings": 3}
                last = dict(extra, rgItems=[self.row("2")], bMore=False)
                pages = [empty] * index + [first, last] + [empty] * (2 - index)
                self.client._request_listings_json = Mock(side_effect=pages)
                result = self.client.fetch_my_active_listings_result()
                self.assertFalse(result.complete)
                self.assertFalse(result.categories_ok[category])
                self.assertEqual([x.listing_id for x in result.listings], ["1", "2"])

    def test_fallback_assets_survive_restart_until_app_recovers(self):
        self.cfg.enabled_app_ids = [730, 570]
        dota = self.valuation("old")
        dota.group.app_id = 570
        dota.group.market_hash_name = "Dota"
        self.be.snapshot_cache.sync_from_valuations([dota])
        self.be._start_background_listing_sync = Mock()
        self.be._start_background_tier2_pricing = Mock()
        self.be._start_background_stale_listing_pricing = Mock()
        self.client.fetch_inventory_groups = Mock(return_value=[self.val.group])
        self.client.last_failed_app_ids = {570: "offline"}
        ok, msg = self.be.fetch_real_inventory(incremental=False)
        self.assertTrue(ok, msg)
        restored = AppleDesktopBackend(self.cfg)
        self.assertEqual(restored._stale_fallback_asset_ids, {"old"})
        self.assertEqual(restored.snapshot_cache.stale_fallback_assets, {"570": ["old"]})
        self.client.last_failed_app_ids = {}
        self.client.fetch_inventory_groups.return_value = [self.val.group, dota.group]
        ok, msg = self.be.fetch_real_inventory(incremental=False)
        self.assertTrue(ok, msg)
        self.assertFalse(AppleDesktopBackend(self.cfg)._stale_fallback_asset_ids)

    def test_mixed_success_message_includes_drift_count(self):
        other = self.valuation("b")
        other.group.market_hash_name = "Other"
        self.be.valuations.append(other)
        self.be.active_market_listings.append(ActiveListing("456", "b", "Other", 15))
        payload = {"mode": "all_to_ask1"}
        payload["planId"] = self.be.preview_batch_relist(payload)["planId"]
        self.val.metrics.ask1_cny = 8
        self.client.sell_item_structured.return_value = SellResult("b", "Other", True)
        result = self.be.start_batch_relist(payload)
        self.assertEqual(result["summary"]["repriced"], 1)
        self.assertEqual(result["skippedReasons"]["priceDrifted"], 1)
        self.assertIn("1 件因价格", result["message"])
        self.assertIn("5%", result["message"])
