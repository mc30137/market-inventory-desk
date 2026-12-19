from __future__ import annotations

import datetime as dt
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from src.apple_server import AppleDesktopBackend
from src.listing_patrol_mixin import ActiveListing
from src.models import AppConfig, InventoryGroup, OrderTier, PricePoint
from src.steam_client import SteamClient


class TestIncrementalPriceRefresh(unittest.TestCase):
    hash_name = "AK-47 | Redline (Field-Tested)"
    old_ask = 88.25
    new_ask = 93.5

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        steam_id = "76561198123456789"
        self.config = AppConfig(
            steam_id=steam_id,
            steam_login_secure=f"{steam_id}||fake",
            session_id="fake-session",
            config_file=str(root / "config.json"),
            exclusion_file=str(root / "excluded_items.json"),
            listed_assets_file=str(root / "listed_assets.json"),
            purchase_ledger_file=str(root / "purchase_ledger.json"),
            inventory_cache_file=str(root / "inventory_cache.json"),
        )
        self.backend = AppleDesktopBackend(self.config)
        client = self.backend.client
        self.request_text = self._patch(
            client, "request_text", side_effect=AssertionError("Unexpected network request")
        )
        self.inventory = self._patch(client, "fetch_inventory_groups")
        self.orderbook = self._patch(
            client, "fetch_orderbook", return_value=([OrderTier(self.new_ask, 10, 10)], 84.0)
        )
        self.overview = self._patch(client, "fetch_price_overview", return_value=self.new_ask)
        self.history = self._patch(client, "fetch_history", return_value=self._curve(self.new_ask))
        self._patch(client, "fetch_external_cash_price", return_value=None)
        self._patch(self.backend, "_ensure_wallet_fee_synced")
        self.listing_sync = self._patch(self.backend, "_start_background_listing_sync")
        self.tier2 = self._patch(self.backend, "_start_background_tier2_pricing")

    def tearDown(self) -> None:
        AppleDesktopBackend.join_background_workers(3.0)
        self.request_text.assert_not_called()

    def _patch(self, target, method, **kwargs):
        patcher = mock.patch.object(target, method, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    @staticmethod
    def _curve(price: float):
        now = dt.datetime.utcnow().replace(microsecond=0)
        return [
            PricePoint(now - dt.timedelta(hours=2), price, 50),
            PricePoint(now - dt.timedelta(hours=1), price, 60),
        ]

    def _seed_cache(
        self,
        price_age: float,
        history_age: float = 3600,
        *,
        cooldown: bool = False,
        self_use: bool = False,
    ):
        group = InventoryGroup(
            market_hash_name=self.hash_name,
            market_name_cn=self.hash_name,
            app_id=730,
            context_id=2,
            is_commodity=False,
            item_type="武器皮肤",
            asset_ids=[] if cooldown else ["101"],
            cooldown_asset_ids=["101"] if cooldown else [],
            excluded_self_use=self_use,
            unit_buy_cost_cny=65.0,
        )
        seed = self.backend.engine.evaluate_item(
            group, [OrderTier(self.old_ask, 10, 10)], 80.0, self._curve(self.old_ask), None
        )
        now = time.time()
        seed.cached_at = now - price_age
        seed.history_fetched_at = now - history_age
        self.backend.snapshot_cache.sync_from_valuations([seed])
        self.inventory.return_value = [group]
        return seed

    def _sync_inventory(self) -> str:
        ok, message = self.backend.fetch_real_inventory(incremental=True)
        self.assertTrue(ok, message)
        self.listing_sync.assert_called_once_with(fetch_market_metrics=False, force_probe=False)
        return message

    def _disk_entry(self):
        with open(self.config.inventory_cache_file, encoding="utf-8") as handle:
            return json.load(handle)["valuations_by_app"]["730"][self.hash_name]

    def _assert_no_market_requests(self) -> None:
        self.orderbook.assert_not_called()
        self.overview.assert_not_called()
        self.history.assert_not_called()

    def _add_listing(self) -> None:
        self.backend.active_market_listings = [
            ActiveListing("301", "201", self.hash_name, 99.0)
        ]

    def test_same_name_refresh_only_prices_missing_game(self):
        cs = self._seed_cache(price_age=5)
        d = InventoryGroup(cs.group.market_hash_name, "Dota fixture", 570, 2, False,
                           "wearable", ["201"])
        self.config.enabled_app_ids = [730, 570]
        self.inventory.return_value = [cs.group, d]

        self._sync_inventory()

        self.orderbook.assert_called_once_with(self.hash_name, fast_mode=True, app_id=570)
        self.assertEqual({v.group.app_id: v.metrics.ask1_cny for v in self.backend.valuations},
                         {730: self.old_ask, 570: self.new_ask})
        with open(self.config.inventory_cache_file, encoding="utf-8") as handle:
            by_app = json.load(handle)["valuations_by_app"]
        self.assertEqual(by_app["730"][self.hash_name]["metrics"]["ask1_cny"], self.old_ask)
        self.assertEqual(by_app["570"][self.hash_name]["metrics"]["ask1_cny"], self.new_ask)

    def test_stale_sellable_price_refreshes_with_cached_history(self) -> None:
        seed = self._seed_cache(price_age=3 * 86400)
        message = self._sync_inventory()

        self.orderbook.assert_called_once_with(self.hash_name, fast_mode=True)
        self.overview.assert_not_called()
        self.history.assert_not_called()
        valuation = self.backend.valuations[0]
        self.assertEqual(valuation.metrics.ask1_cny, self.new_ask)
        self.assertGreater(valuation.cached_at, seed.cached_at)
        self.assertEqual(valuation.history_fetched_at, seed.history_fetched_at)
        self.assertEqual(valuation.metrics.history, seed.metrics.history)
        self.assertEqual(self._disk_entry()["cached_at"], valuation.cached_at)
        item = self.backend.get_state_payload()["items"][0]
        self.assertEqual(item["priceCachedAt"], valuation.cached_at)
        self.assertEqual(self.backend.last_diff["refreshedPriceCount"], 1)
        self.assertIn("刷新行情 1 款", message)

    def test_stale_sellable_price_and_history_both_refresh(self) -> None:
        seed = self._seed_cache(price_age=3 * 86400, history_age=13 * 3600)
        self._sync_inventory()

        self.orderbook.assert_called_once()
        self.history.assert_called_once_with(self.hash_name, fast_mode=True)
        valuation = self.backend.valuations[0]
        self.assertEqual(valuation.metrics.ask1_cny, self.new_ask)
        self.assertGreater(valuation.cached_at, seed.cached_at)
        self.assertEqual(valuation.metrics.history, self.history.return_value)
        self.assertGreater(valuation.history_fetched_at, seed.history_fetched_at)

    def test_fresh_sellable_price_skips_market_requests(self) -> None:
        seed = self._seed_cache(price_age=20 * 60)
        self._sync_inventory()

        self._assert_no_market_requests()
        self.assertEqual(self.backend.valuations[0].cached_at, seed.cached_at)
        self.assertEqual(self.backend.last_diff["reusedHashCount"], 1)

    def test_stale_self_use_price_skips_market_requests(self) -> None:
        seed = self._seed_cache(price_age=4 * 86400, self_use=True)
        self._sync_inventory()

        self._assert_no_market_requests()
        self.tier2.assert_not_called()
        self.assertTrue(self.backend.valuations[0].group.excluded_self_use)
        self.assertEqual(self.backend.valuations[0].cached_at, seed.cached_at)

    def test_stale_cooldown_price_keeps_cache_until_background_refresh(self) -> None:
        seed = self._seed_cache(price_age=7 * 3600, cooldown=True)
        self._sync_inventory()

        self._assert_no_market_requests()
        self.tier2.assert_called_once_with([(730, self.hash_name)])
        self.assertEqual(self.backend.valuations[0].metrics.ask1_cny, self.old_ask)
        self.assertEqual(self._disk_entry()["metrics"]["ask1_cny"], self.old_ask)
        self.assertEqual(self._disk_entry()["cached_at"], seed.cached_at)
        self.assertEqual(self.backend.last_diff["refreshedPriceCount"], 0)

    def test_price_429s_keep_stale_cache_price_and_timestamp(self) -> None:
        seed = self._seed_cache(price_age=3 * 86400)
        self.orderbook.side_effect = RuntimeError("HTTP 429")
        self.overview.side_effect = RuntimeError("HTTP 429")
        message = self._sync_inventory()

        self.orderbook.assert_called_once()
        self.overview.assert_called_once()
        self.history.assert_not_called()
        valuation = self.backend.valuations[0]
        self.assertEqual(valuation.metrics.ask1_cny, self.old_ask)
        self.assertEqual(valuation.cached_at, seed.cached_at)
        entry = self._disk_entry()
        self.assertEqual(entry["metrics"]["ask1_cny"], self.old_ask)
        self.assertEqual(entry["cached_at"], seed.cached_at)
        self.assertEqual(self.backend.last_diff["refreshedPriceCount"], 0)
        self.assertIn("盘口降级", message)

    def test_query_my_listings_429_skips_listing_market_metrics(self) -> None:
        self._add_listing()
        self.backend.client._listings_ssr_available = False
        self.backend.client._listings_ssr_breaker_until = time.time() + 600
        request = self._patch(
            self.backend.client, "request_json", side_effect=RuntimeError("HTTP 429")
        )
        result = self.backend.sync_my_active_listings(fetch_market_metrics=True)

        request.assert_called_once()
        self.assertIn("q=QueryMyListings", request.call_args.args[0])
        self.assertTrue(result["rateLimited"])
        self.assertIn(self.hash_name, self.backend.my_listing_valuations)
        self._assert_no_market_requests()

    def test_fresh_listing_price_uses_snapshot_without_market_requests(self) -> None:
        seed = self._seed_cache(price_age=20 * 60)
        self._add_listing()
        self.backend._rebuild_my_listing_valuations_from_sources(fetch_market_metrics=True)

        self._assert_no_market_requests()
        valuation = self.backend.my_listing_valuations[self.hash_name]
        self.assertEqual(valuation.metrics.ask1_cny, self.old_ask)
        self.assertEqual(valuation.cached_at, seed.cached_at)
        self.assertEqual(valuation.group.asset_ids, [])


class TestMarketFallbackBreakers(unittest.TestCase):
    def test_history_and_overview_breakers_skip_network_during_429_cooldown(self) -> None:
        client = SteamClient(AppConfig())
        error = RuntimeError("HTTP 429")
        with mock.patch.object(client, "_query_action", side_effect=error) as query:
            with mock.patch.object(client, "request_json") as request:
                self.assertEqual(client.fetch_history("Item A", fast_mode=True), [])
                self.assertEqual(client.fetch_history("Item B", fast_mode=True), [])
                query.assert_called_once()
                request.assert_not_called()
                self.assertTrue(client.is_market_rate_limited())

        client.reset_history_channel_state()
        self.assertFalse(client.is_market_rate_limited())
        with mock.patch.object(client, "_query_action", side_effect=RuntimeError("HTTP 404")):
            with mock.patch.object(client, "request_json", side_effect=error) as request:
                with self.assertRaisesRegex(RuntimeError, "HTTP 429"):
                    client.fetch_history("Item A", fast_mode=True)
                self.assertIn("/market/pricehistory/", request.call_args.args[0])
                self.assertEqual(client.fetch_history("Item B", fast_mode=True), [])
                request.assert_called_once()
                self.assertTrue(client.is_market_rate_limited())

        with mock.patch.object(client, "request_json", side_effect=error) as request:
            with self.assertRaisesRegex(RuntimeError, "HTTP 429"):
                client.fetch_price_overview("Item A", fast_mode=True)
            self.assertIn("/market/priceoverview/", request.call_args.args[0])
            request.reset_mock()
            with self.assertRaisesRegex(RuntimeError, "429"):
                client.fetch_price_overview("Item B", fast_mode=True)
            request.assert_not_called()
        client.reset_market_channel_state()
        self.assertFalse(client.is_market_rate_limited())

    def test_item_name_with_429_on_http_404_still_falls_back_to_legacy_history(self) -> None:
        client = SteamClient(AppConfig())
        err_404 = RuntimeError(
            "HTTP 404 (https://steamcommunity.com/market/actions?qp=[730,\"Skin429\"])"
        )
        with mock.patch.object(client, "_query_action", side_effect=err_404):
            with mock.patch.object(
                client,
                "request_json",
                return_value={"prices": [["Dec 10 2026 12: +0", "12.5", "10"]]},
            ) as request:
                pts = client.fetch_history("Skin429", fast_mode=True)
        self.assertEqual(len(pts), 1)
        request.assert_called_once()
        self.assertFalse(client.is_market_rate_limited())

    def test_unverified_currency_cache_is_not_reused_as_cny_on_429(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        steam_id = "76561198123456789"
        cfg = AppConfig(
            steam_id=steam_id,
            steam_login_secure=f"{steam_id}||fake",
            session_id="fake-session",
            config_file=str(root / "config.json"),
            exclusion_file=str(root / "excluded_items.json"),
            listed_assets_file=str(root / "listed_assets.json"),
            purchase_ledger_file=str(root / "purchase_ledger.json"),
            inventory_cache_file=str(root / "inventory_cache.json"),
        )
        backend = AppleDesktopBackend(cfg)
        self.addCleanup(AppleDesktopBackend.join_background_workers, 3.0)
        group = InventoryGroup(
            market_hash_name="USD Case",
            market_name_cn="USD Case",
            app_id=730,
            context_id=2,
            is_commodity=True,
            item_type="武器箱",
            asset_ids=["a1"],
        )
        seed = backend.engine.evaluate_item(
            group, [OrderTier(1.5, 10, 10)], 1.2, [], None
        )
        backend.snapshot_cache.sync_from_valuations([seed])
        backend.snapshot_cache.valuations[730, "USD Case"]["currency"] = 1
        backend.snapshot_cache.valuations[730, "USD Case"]["currency_verified"] = False

        with mock.patch.object(
            backend.client, "fetch_inventory_groups", return_value=[group]
        ), mock.patch.object(
            backend.client, "fetch_orderbook", side_effect=RuntimeError("HTTP 429")
        ), mock.patch.object(
            backend.client, "fetch_price_overview", side_effect=RuntimeError("HTTP 429")
        ), mock.patch.object(
            backend.client, "fetch_history", return_value=[]
        ), mock.patch.object(
            backend, "_ensure_wallet_fee_synced"
        ), mock.patch.object(
            backend, "_start_background_listing_sync"
        ):
            ok, _msg = backend.fetch_real_inventory(incremental=True)

        self.assertFalse(ok)
        self.assertNotEqual(backend.valuations[0].metrics.ask1_cny, 1.5)

    def test_secondary_category_429_skips_market_metrics_for_listings(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        steam_id = "76561198123456789"
        cfg = AppConfig(
            steam_id=steam_id,
            steam_login_secure=f"{steam_id}||fake",
            session_id="fake-session",
            config_file=str(root / "config.json"),
            exclusion_file=str(root / "excluded_items.json"),
            listed_assets_file=str(root / "listed_assets.json"),
            purchase_ledger_file=str(root / "purchase_ledger.json"),
            inventory_cache_file=str(root / "inventory_cache.json"),
        )
        backend = AppleDesktopBackend(cfg)
        self.addCleanup(AppleDesktopBackend.join_background_workers, 3.0)

        def fake_fetch_listings(**kwargs):
            backend.client.last_listings_fetch_complete = False
            backend.client.last_listings_rate_limited = True
            backend.client.last_listings_error = "HTTP 429 (pendingconfirmation)"
            return [ActiveListing("L1", "A1", "Kilowatt Case", 7.8)]

        with mock.patch.object(
            backend.client, "fetch_my_active_listings", side_effect=fake_fetch_listings
        ), mock.patch.object(
            backend.client, "fetch_orderbook", side_effect=AssertionError("must not query")
        ), mock.patch.object(
            backend.client, "fetch_price_overview", side_effect=AssertionError("must not query")
        ), mock.patch.object(
            backend.client, "fetch_history", side_effect=AssertionError("must not query")
        ):
            res = backend.sync_my_active_listings(fetch_market_metrics=True)

        self.assertTrue(res["rateLimited"])
