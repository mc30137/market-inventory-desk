#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.4 tests for Dota 2 (appid=570) multi-game support."""

from __future__ import annotations

import datetime as dt
import os
import tempfile
import unittest
from unittest import mock

from src.apple_server import AppleDesktopBackend
from src.batch_sell_flow import BatchSellCoordinator
from src.buff_sync import BuffOrderSyncClient, PurchaseLedger
from src.listing_patrol_mixin import ActiveListing
from src.models import AppConfig, InventoryGroup, OrderTier, PricePoint, SellResult
from src.steam_client import SteamClient
from src.storage import ListedAssetLedger


class TestDota2Support(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.cfg = AppConfig(
            steam_id="76561202255232512",
            session_id="0123456789abcdef01234567",
            steam_login_secure="76561202255232512||fake.jwt.sig",
            config_file=os.path.join(self.tempdir.name, "config.json"),
            exclusion_file=os.path.join(self.tempdir.name, "excluded_items.json"),
            cache_file=os.path.join(self.tempdir.name, "item_nameid_cache.json"),
            inventory_cache_file=os.path.join(self.tempdir.name, "inventory_cache.json"),
            listed_assets_file=os.path.join(self.tempdir.name, "listed_assets.json"),
            purchase_ledger_file=os.path.join(self.tempdir.name, "purchase_ledger.json"),
        )

    def tearDown(self) -> None:
        # v2.5 background workers write inventory_cache.json; join before cleanup.
        AppleDesktopBackend.join_background_workers(3.0)
        self.tempdir.cleanup()

    def test_mixed_cs2_and_dota2_inventory_with_dota2_cooldown(self) -> None:
        client = SteamClient(self.cfg)
        requested_urls = []

        def fake_request_json(url: str, **kwargs):
            requested_urls.append(url)
            if "/730/2?" in url:
                return {
                    "success": 1,
                    "total_inventory_count": 1,
                    "assets": [{"assetid": "cs1", "classid": "c1", "instanceid": "0"}],
                    "descriptions": [
                        {
                            "classid": "c1",
                            "instanceid": "0",
                            "market_hash_name": "Kilowatt Case",
                            "market_name": "千瓦武器箱",
                            "commodity": 1,
                            "marketable": 1,
                            "type": "武器箱",
                        }
                    ],
                }
            if "/730/16?" in url:
                return {"success": 1, "assets": [], "descriptions": []}
            if "/570/2?" in url:
                return {
                    "success": 1,
                    "total_inventory_count": 2,
                    "assets": [
                        {"assetid": "dota_cd1", "classid": "d1", "instanceid": "0"},
                        {"assetid": "dota_ok1", "classid": "d2", "instanceid": "0"},
                    ],
                    "descriptions": [
                        {
                            "classid": "d1",
                            "instanceid": "0",
                            "market_hash_name": "Dark Maw Inhibitor",
                            "market_name": "邪喉之抑",
                            "commodity": 0,
                            "marketable": 0,
                            "market_tradable_restriction": 7,
                            "type": "不朽 饰品",
                            "descriptions": [
                                {"value": "\n开放交易时间：2026年12月7日 (22:00:00)"}
                            ],
                        },
                        {
                            "classid": "d2",
                            "instanceid": "0",
                            "market_hash_name": "Twilight Schism",
                            "market_name": "暮临",
                            "commodity": 0,
                            "marketable": 1,
                            "type": "不朽 饰品",
                        },
                    ],
                }
            raise AssertionError(f"Unexpected URL (570/16 must not be called): {url}")

        with mock.patch.object(client, "request_json", side_effect=fake_request_json):
            groups = client.fetch_inventory_groups(set(), {})

        self.assertFalse(any("/570/16" in u for u in requested_urls))
        by_hash = {g.market_hash_name: g for g in groups}
        self.assertIn("Kilowatt Case", by_hash)
        self.assertEqual(by_hash["Kilowatt Case"].app_id, 730)

        self.assertIn("Dark Maw Inhibitor", by_hash)
        dota_cd = by_hash["Dark Maw Inhibitor"]
        self.assertEqual(dota_cd.app_id, 570)
        self.assertEqual(dota_cd.asset_ids, [])
        self.assertEqual(dota_cd.cooldown_asset_ids, ["dota_cd1"])
        self.assertEqual(dota_cd.cooldown_until, "2026-12-07 22:00")

        self.assertIn("Twilight Schism", by_hash)
        self.assertEqual(by_hash["Twilight Schism"].app_id, 570)
        self.assertEqual(by_hash["Twilight Schism"].asset_ids, ["dota_ok1"])

    def test_fetch_real_inventory_prices_dota2_with_app_id_570_and_exposes_state(self) -> None:
        backend = AppleDesktopBackend(self.cfg)
        backend._start_background_listing_sync = mock.Mock(return_value=None)
        dota_group = InventoryGroup(
            market_hash_name="Dark Maw Inhibitor",
            market_name_cn="邪喉之抑",
            app_id=570,
            context_id=2,
            is_commodity=False,
            item_type="不朽 饰品",
            asset_ids=[],
            cooldown_asset_ids=["dota_cd1"],
            cooldown_until="2026-12-07 22:00",
            cooldown_remaining_days=3.2,
        )
        tiers = [OrderTier(price_cny=2.09, tier_volume=5, cumulative_volume=5)]
        hist = [
            PricePoint(timestamp=dt.datetime.now() - dt.timedelta(days=2), price_cny=2.02, volume=300),
            PricePoint(timestamp=dt.datetime.now() - dt.timedelta(days=1), price_cny=2.05, volume=350),
        ]
        seen_app_ids = {}

        def fake_hist(name, fast_mode=True, app_id=None):
            seen_app_ids["history"] = app_id
            return hist

        def fake_ob(name, fast_mode=True, app_id=None):
            seen_app_ids["orderbook"] = app_id
            return tiers, 1.85

        with mock.patch.object(backend.client, "fetch_inventory_groups", return_value=[dota_group]), \
             mock.patch.object(backend.client, "fetch_history", side_effect=fake_hist), \
             mock.patch.object(backend.client, "fetch_orderbook", side_effect=fake_ob), \
             mock.patch.object(backend.client, "fetch_wallet_fee_info", return_value=None):
            ok, _msg = backend.fetch_real_inventory(_allow_cookie_refresh=False, incremental=False)

        self.assertTrue(ok)
        self.assertEqual(seen_app_ids["history"], 570)
        self.assertEqual(seen_app_ids["orderbook"], 570)
        state = backend.get_state_payload()
        self.assertEqual(len(state["items"]), 1)
        self.assertEqual(state["items"][0]["appId"], 570)
        self.assertEqual(state["items"][0]["gameName"], "Dota 2")
        self.assertEqual(state["enabledAppIds"], [730, 570])

    def test_batch_sell_and_reprice_send_appid_570_for_dota2(self) -> None:
        backend = AppleDesktopBackend(self.cfg)
        backend.client.wallet_trade_error = lambda: None  # synthetic CNY session
        dota_group = InventoryGroup(
            market_hash_name="Twilight Schism",
            market_name_cn="暮临",
            app_id=570,
            context_id=2,
            is_commodity=False,
            item_type="不朽 饰品",
            asset_ids=["dota_ok1"],
        )
        tiers = [OrderTier(price_cny=3.22, tier_volume=5, cumulative_volume=5)]
        hist = [
            PricePoint(timestamp=dt.datetime.now() - dt.timedelta(days=2), price_cny=3.00, volume=200),
            PricePoint(timestamp=dt.datetime.now() - dt.timedelta(days=1), price_cny=3.10, volume=250),
        ]
        val = backend.engine.evaluate_item(dota_group, tiers, 2.90, hist, None)

        sell_calls = []

        def fake_sell(asset_id, seller_cents, market_hash_name="", buyer_cny=0.0, app_id=None, context_id=None):
            sell_calls.append({"asset_id": asset_id, "app_id": app_id, "context_id": context_id})
            return SellResult(
                asset_id=asset_id,
                market_hash_name=market_hash_name,
                success=True,
                seller_cents=seller_cents,
                buyer_cny=buyer_cny,
                message="已上架",
            )

        ledger = ListedAssetLedger(self.cfg.listed_assets_file)
        coord = BatchSellCoordinator(backend.client, ledger, self.cfg)
        with mock.patch.object(backend.client, "sell_item_structured", side_effect=fake_sell), \
             mock.patch.object(backend.client, "validate_session_credentials", return_value=(True, "")):
            res = coord.start([val], strategy="T1", enable_pyramid=False, async_mode=False)

        self.assertEqual(res["summary"]["listed"], 1)
        self.assertEqual(sell_calls[0]["app_id"], 570)

        # Also verify reprice_or_cancel_my_listings sends app_id=570
        backend.valuations = [val]
        backend.active_market_listings = [
            ActiveListing(
                listing_id="L570",
                asset_id="dota_ok2",
                market_hash_name="Twilight Schism",
                buyer_pays_cny=3.50,
                app_id=570,
            )
        ]
        sell_calls.clear()
        with mock.patch.object(backend.client, "cancel_market_listing", return_value=(True, "ok")), \
             mock.patch.object(backend.client, "sell_item_structured", side_effect=fake_sell), \
             mock.patch.object(backend.client, "fetch_wallet_fee_info", return_value=None):
            rep = backend.reprice_or_cancel_my_listings("Twilight Schism", action="reprice_to_ask1")
        self.assertTrue(rep["ok"])
        self.assertEqual(sell_calls[0]["app_id"], 570)

    def test_buff_sync_supports_csgo_and_dota2_games(self) -> None:
        ledger = PurchaseLedger(self.cfg.purchase_ledger_file)
        buff = BuffOrderSyncClient(
            buff_session="fake_buff",
            buff_device_id="fake_dev",
            ledger=ledger,
        )
        seen_games = []

        def fake_fetch_page(page_num: int, game: str = "csgo"):
            seen_games.append((game, page_num))
            if game == "csgo":
                return {
                    "code": "OK",
                    "data": {
                        "items": [
                            {
                                "id": "ord_cs1",
                                "state": "SUCCESS",
                                "price": "5.00",
                                "num": 1,
                                "created_at": 1700000000,
                                "goods_id": "g1",
                            }
                        ],
                        "goods_infos": {
                            "g1": {"market_hash_name": "Kilowatt Case", "name": "千瓦武器箱"}
                        },
                    },
                }
            return {
                "code": "OK",
                "data": {
                    "items": [
                        {
                            "id": "ord_dota1",
                            "state": "SUCCESS",
                            "price": "1.50",
                            "num": 2,
                            "created_at": 1700000100,
                            "goods_id": "g2",
                        }
                    ],
                    "goods_infos": {
                        "g2": {"market_hash_name": "Dark Maw Inhibitor", "name": "邪喉之抑"}
                    },
                },
            }

        with mock.patch.object(buff, "_fetch_history_page_http", side_effect=fake_fetch_page), \
             mock.patch("time.sleep"):
            cnt, _msg = buff.sync_recent_buy_orders(max_pages=1, games=["csgo", "dota2"])

        self.assertEqual(cnt, 2)
        self.assertEqual(seen_games, [("csgo", 1), ("dota2", 1)])
        self.assertTrue(ledger.has_order("ord_cs1"))
        self.assertTrue(ledger.has_order("ord_dota1"))

    def test_orderbook_rejects_usd_currency_and_falls_back_to_cny_overview(self) -> None:
        client = SteamClient(self.cfg)
        usd_orderbook = {
            "data": {
                "success": True,
                "data": {
                    "eCurrency": 1,  # USD!
                    "amtMinSellOrder": 30,  # $0.30
                    "amtMaxBuyOrder": 26,
                    "rgCompactSellOrders": [30, 5, 31, 10],
                    "rgCompactBuyOrders": [26, 4],
                },
            }
        }
        with mock.patch.object(client, "request_json", return_value=usd_orderbook):
            with self.assertRaises(RuntimeError):
                client.fetch_orderbook("Dark Maw Inhibitor", fast_mode=True, app_id=570)
        self.assertTrue(client.last_session_auth_failed)
        self.assertFalse(client._orderbook_channel_open())

    def test_history_converts_usd_to_cny_and_drops_when_fx_unavailable(self) -> None:
        client = SteamClient(self.cfg)
        usd_hist = {
            "ecurrency": 1,
            "prices": [
                {"time": 1796364000, "price_median": 0.30, "purchases": 10},
                {"time": 1796367600, "price_median": 0.30, "purchases": 8},
            ],
        }
        with mock.patch.object(client, "_query_action", return_value=usd_hist), \
             mock.patch.object(client, "fetch_price_overview", return_value=2.10):
            pts = client.fetch_history("Dark Maw Inhibitor", fast_mode=True, app_id=570)
        self.assertEqual(len(pts), 2)
        self.assertAlmostEqual(pts[-1].price_cny, 2.10, places=2)
        self.assertTrue(client.last_session_auth_failed)

        # If FX lookup fails, never return raw $0.30 as ¥0.30
        client2 = SteamClient(self.cfg)
        with mock.patch.object(client2, "_query_action", return_value=usd_hist), \
             mock.patch.object(client2, "fetch_price_overview", side_effect=RuntimeError("offline")), \
             mock.patch.object(client2, "request_json", return_value={"prices": []}):
            pts2 = client2.fetch_history("Dark Maw Inhibitor", fast_mode=True, app_id=570)
        self.assertEqual(pts2, [])

    def test_401_billing_revocation_preserves_730_16_cooldown_and_flags_session_expired(self) -> None:
        import base64, json, time
        hdr = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
        pld = base64.urlsafe_b64encode(
            json.dumps({"exp": int(time.time() + 36000)}).encode()
        ).decode().rstrip("=")
        self.cfg.steam_login_secure = f"76561202255232512||{hdr}.{pld}.sig"
        self.cfg.enabled_app_ids = [730]

        backend = AppleDesktopBackend(self.cfg)
        backend._start_background_listing_sync = mock.Mock(return_value=None)
        cd_group = InventoryGroup(
            market_hash_name="AK-47 | Slate (Field-Tested)",
            market_name_cn="AK-47 | 墨岩 (久经沙场)",
            app_id=730,
            context_id=2,
            is_commodity=False,
            item_type="武器皮肤",
            asset_ids=[],
            cooldown_asset_ids=["cd_730_16"],
            trade_protected_asset_ids=["cd_730_16"],
            cooldown_until="2026-12-10 08:00",
        )
        tiers = [OrderTier(price_cny=26.8, tier_volume=3, cumulative_volume=3)]
        hist = [
            PricePoint(timestamp=dt.datetime.now() - dt.timedelta(days=2), price_cny=26.0, volume=50),
            PricePoint(timestamp=dt.datetime.now() - dt.timedelta(days=1), price_cny=26.5, volume=60),
        ]
        cd_val = backend.engine.evaluate_item(cd_group, tiers, 24.0, hist, None)
        backend.snapshot_cache.steam_id = self.cfg.steam_id
        backend.snapshot_cache.sync_from_valuations([cd_val])

        def fake_req(url: str, **kwargs):
            if "QueryUserBillingInfo" in url:
                raise RuntimeError("HTTP 401 (QueryUserBillingInfo)")
            if "/730/2?" in url:
                return {
                    "success": 1,
                    "total_inventory_count": 1,
                    "assets": [{"assetid": "norm_1", "classid": "c1", "instanceid": "0"}],
                    "descriptions": [
                        {
                            "classid": "c1",
                            "instanceid": "0",
                            "market_hash_name": "Kilowatt Case",
                            "market_name": "千瓦武器箱",
                            "commodity": 1,
                            "marketable": 1,
                            "type": "武器箱",
                        }
                    ],
                }
            if "/730/16?" in url:
                return {"success": 1, "assets": [], "descriptions": []}
            if "priceoverview" in url:
                return {"success": True, "lowest_price": "¥ 2.15"}
            raise RuntimeError("offline")

        with mock.patch.object(backend.client, "request_json", side_effect=fake_req), \
             mock.patch.object(backend, "try_sync_cookies_from_cdp", return_value=False):
            ok, msg = backend.fetch_real_inventory(_allow_cookie_refresh=True, incremental=True)

        self.assertTrue(ok)
        self.assertIn("已过期", msg)
        by_hash = {v.group.market_hash_name: v for v in backend.valuations}
        self.assertIn("AK-47 | Slate (Field-Tested)", by_hash)
        self.assertEqual(by_hash["AK-47 | Slate (Field-Tested)"].group.cooldown_asset_ids, ["cd_730_16"])
        state = backend.get_state_payload()
        self.assertTrue(state["sessionExpired"])

    def test_stale_currency_cache_self_heals_on_incremental_sync(self) -> None:
        self.cfg.enabled_app_ids = [570]
        backend = AppleDesktopBackend(self.cfg)
        backend._start_background_listing_sync = mock.Mock(return_value=None)
        dota_group = InventoryGroup(
            market_hash_name="Dark Maw Inhibitor",
            market_name_cn="邪喉之抑",
            app_id=570,
            context_id=2,
            is_commodity=False,
            item_type="不朽 饰品",
            asset_ids=[],
            cooldown_asset_ids=["dota_cd1"],
            cooldown_until="2026-12-07 22:00",
        )
        usd_corrupted_val = backend.engine.evaluate_item(
            dota_group,
            [OrderTier(price_cny=0.30, tier_volume=2, cumulative_volume=2)],
            0.26,
            [
                PricePoint(timestamp=dt.datetime.now() - dt.timedelta(days=2), price_cny=0.30, volume=10),
                PricePoint(timestamp=dt.datetime.now() - dt.timedelta(days=1), price_cny=0.30, volume=10),
            ],
            None,
        )
        backend.snapshot_cache.steam_id = self.cfg.steam_id
        backend.snapshot_cache.sync_from_valuations([usd_corrupted_val])
        # Simulate pre-fix cache without currency_verified
        backend.snapshot_cache.valuations[570, "Dark Maw Inhibitor"].pop("currency_verified", None)
        backend.snapshot_cache.valuations[570, "Dark Maw Inhibitor"].pop("currency", None)

        cny_tiers = [OrderTier(price_cny=2.09, tier_volume=5, cumulative_volume=5)]
        cny_hist = [
            PricePoint(timestamp=dt.datetime.now() - dt.timedelta(days=2), price_cny=2.02, volume=300),
            PricePoint(timestamp=dt.datetime.now() - dt.timedelta(days=1), price_cny=2.05, volume=350),
        ]
        with mock.patch.object(backend.client, "fetch_inventory_groups", return_value=[dota_group]), \
             mock.patch.object(backend.client, "fetch_history", return_value=cny_hist), \
             mock.patch.object(backend.client, "fetch_orderbook", return_value=(cny_tiers, 1.85)), \
             mock.patch.object(backend.client, "fetch_external_cash_price", return_value=None), \
             mock.patch.object(backend.client, "fetch_wallet_fee_info", return_value=None):
            ok, _ = backend.fetch_real_inventory(_allow_cookie_refresh=False, incremental=True)
            # Cooldown-only pricing runs after READY. Keep the mocks alive until it completes.
            worker = backend._tier2_pricing_thread
            if worker is not None:
                worker.join(timeout=5)
                self.assertFalse(worker.is_alive())

        self.assertTrue(ok)
        self.assertAlmostEqual(backend.valuations[0].metrics.ask1_cny, 2.09, places=2)
        self.assertTrue(backend.snapshot_cache.valuations[570, "Dark Maw Inhibitor"]["currency_verified"])


if __name__ == "__main__":
    unittest.main()
