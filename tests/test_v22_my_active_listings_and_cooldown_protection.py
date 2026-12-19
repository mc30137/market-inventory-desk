#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Unit tests for v2.2:
1. Checking user's own items listed on the Steam Market (`查我挂到市场上的饰品`),
   displaying exact listed prices (`显示我挂上去的价格`), overpricing diagnosis vs ask1,
   and 1-click cancel / reprice to ask1.
2. Preserving 7-day cooldown (`contextid=16`) items when `contextid=16` hits a
   transient 429/timeout, plus 2-tuple `(tiers, bid1)` orderbook compatibility.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
import threading
import unittest
import urllib.request
from unittest import mock

from src.apple_server import AppleDesktopBackend, create_apple_http_server
from src.listing_patrol_mixin import ActiveListing
from src.models import AppConfig, InventoryGroup, OrderTier, SellResult
from src.steam_client import SteamClient


class TestV22MyActiveListingsAndCooldownProtection(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.cfg = AppConfig(
            steam_id="76561202255232512",
            session_id="testsession1234567890abcd",
            steam_login_secure="76561202255232512%7C%7CeyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9",
            exclusion_file=os.path.join(self.tmp_dir.name, "excluded_items.json"),
            purchase_ledger_file=os.path.join(self.tmp_dir.name, "purchase_ledger.json"),
            listed_assets_file=os.path.join(self.tmp_dir.name, "listed_assets.json"),
            cache_file=os.path.join(self.tmp_dir.name, "item_nameid_cache.json"),
            inventory_cache_file=os.path.join(self.tmp_dir.name, "inventory_cache.json"),
        )

    def tearDown(self) -> None:
        AppleDesktopBackend.join_background_workers(3.0)
        self.tmp_dir.cleanup()

    def test_parses_real_steam_dict_mylistings_with_converted_price_and_fee(self) -> None:
        """Steam's real /market/mylistings/render/?norender=1 often returns
        `listings` as a dict keyed by listingid, `assets` as a nested dict
        keyed by appid->contextid->assetid, and `converted_price` (seller net)
        + `converted_fee` (15% fee). Buyer price must be seller + fee!
        """
        client = SteamClient(self.cfg)
        real_steam_payload = {
            "success": True,
            "num_active_listings": 2,
            "assets": {
                "730": {
                    "2": {
                        "99001": {
                            "id": "99001",
                            "market_hash_name": "Kilowatt Case",
                            "market_name": "千瓦武器箱",
                            "type": "普通级 武器箱",
                            "commodity": 1,
                        },
                        "99002": {
                            "id": "99002",
                            "market_hash_name": "Kilowatt Case",
                            "market_name": "千瓦武器箱",
                            "type": "普通级 武器箱",
                            "commodity": 1,
                        },
                    }
                }
            },
            "listings": {
                "88001": {
                    "listingid": "88001",
                    "converted_price": 709,
                    "converted_fee": 105,
                    "time_created": 1733200000,
                    "asset": {"appid": 730, "contextid": "2", "id": "99001"},
                },
                "88002": {
                    "listingid": "88002",
                    "converted_price": 751,
                    "converted_fee": 112,
                    "time_created": 1733200100,
                    "asset": {"appid": 730, "contextid": "2", "id": "99002"},
                },
            },
        }
        with mock.patch.object(
            client, "request_json", return_value=real_steam_payload
        ):
            listings = client.fetch_my_active_listings()
        self.assertEqual(len(listings), 2)
        by_lid = {x.listing_id: x for x in listings}
        self.assertEqual(by_lid["88001"].market_hash_name, "Kilowatt Case")
        self.assertEqual(by_lid["88001"].market_name_cn, "千瓦武器箱")
        self.assertAlmostEqual(by_lid["88001"].buyer_pays_cny, 8.14, places=2)
        self.assertAlmostEqual(by_lid["88001"].seller_receives_cny, 7.09, places=2)
        self.assertAlmostEqual(by_lid["88002"].buyer_pays_cny, 8.63, places=2)
        self.assertAlmostEqual(by_lid["88002"].seller_receives_cny, 7.51, places=2)

    def test_sync_my_active_listings_shows_items_even_when_backpack_has_zero(self) -> None:
        """When all units of an item are listed on the Steam Market (0 left in
        backpack), sync_my_active_listings must still display that item in state
        with exact listed price tiers and overpricing diagnosis vs current ask1.
        """
        backend = AppleDesktopBackend(self.cfg)
        backend.client.wallet_trade_error = lambda: None  # synthetic CNY session
        backend.client.fetch_wallet_fee_info = mock.Mock(return_value=None)
        real_steam_payload = {
            "success": True,
            "assets": {
                "730": {
                    "2": {
                        "99001": {
                            "id": "99001",
                            "market_hash_name": "Kilowatt Case",
                            "market_name": "千瓦武器箱",
                            "type": "普通级 武器箱",
                            "commodity": 1,
                        },
                        "99002": {
                            "id": "99002",
                            "market_hash_name": "Kilowatt Case",
                            "market_name": "千瓦武器箱",
                            "type": "普通级 武器箱",
                            "commodity": 1,
                        },
                    }
                }
            },
            "listings": {
                "88001": {
                    "listingid": "88001",
                    "converted_price": 709,
                    "converted_fee": 105,  # buyer pays 8.14
                    "asset": {"appid": 730, "contextid": "2", "id": "99001"},
                },
                "88002": {
                    "listingid": "88002",
                    "converted_price": 751,
                    "converted_fee": 112,  # buyer pays 8.63
                    "asset": {"appid": 730, "contextid": "2", "id": "99002"},
                },
            },
        }
        fake_tiers = [
            OrderTier(price_cny=7.50, tier_volume=30, cumulative_volume=30),
            OrderTier(price_cny=7.55, tier_volume=50, cumulative_volume=80),
        ]
        with mock.patch.object(
            backend.client, "request_json", return_value=real_steam_payload
        ), mock.patch.object(
            backend.client, "fetch_orderbook", return_value=(fake_tiers, 7.35)
        ), mock.patch.object(
            backend.client, "fetch_history", return_value=[]
        ):
            rep = backend.sync_my_active_listings(fetch_market_metrics=True)

        self.assertTrue(rep["ok"])
        self.assertEqual(rep["totalListings"], 2)
        st = backend.get_state_payload()
        self.assertEqual(st["myListedTotal"], 2)
        self.assertEqual(st["myOverpricedTotal"], 2)
        item = next(i for i in st["items"] if i["hashName"] == "Kilowatt Case")
        self.assertTrue(item["isMyListedOnly"])
        self.assertEqual(item["myListedCount"], 2)
        self.assertEqual(item["myListedPrices"], [8.14, 8.63])
        self.assertEqual(len(item["myListingTiers"]), 2)
        self.assertTrue(item["myListingTiers"][0]["isOverpriced"])
        self.assertAlmostEqual(item["myListingTiers"][0]["diffVsAsk1Cny"], 0.64, places=2)
        self.assertIn("定价偏高", item["myListingTiers"][0]["diagnosisText"])

        # Reprice overpriced listing 88002 down to current ask1 (7.50)
        with mock.patch.object(
            backend.client, "cancel_market_listing", return_value=(True, "ok")
        ) as m_cancel, mock.patch.object(
            backend.client,
            "sell_item_structured",
            return_value=SellResult(
                asset_id="99002",
                market_hash_name="Kilowatt Case",
                success=True,
                requires_confirmation=False,
                message="已上架",
                seller_cents=653,
                buyer_cny=7.50,
            ),
        ) as m_sell:
            rep_reprice = backend.reprice_or_cancel_my_listings(
                hash_name="Kilowatt Case",
                listing_ids=["88002"],
                action="reprice_to_ask1",
            )
        self.assertTrue(rep_reprice["ok"])
        self.assertEqual(rep_reprice["cancelled"], 1)
        self.assertEqual(rep_reprice["repriced"], 1)
        m_cancel.assert_called_once_with("88002")
        m_sell.assert_called_once()

    def test_transient_context16_failure_preserves_cached_7day_cooldown_items(self) -> None:
        """If contextid=16 (7-day trade-protected bucket) hits a transient 429
        or timeout during fetch_real_inventory, cached 7-day CD items in
        snapshot_cache must NOT be wiped out!
        """
        backend = AppleDesktopBackend(self.cfg)
        backend.client.fetch_wallet_fee_info = mock.Mock(return_value=None)
        cd_group = InventoryGroup(
            market_hash_name="Anubis Collection Package",
            market_name_cn="阿努比斯收藏包",
            app_id=730,
            context_id=2,
            is_commodity=True,
            item_type="纪念包",
            asset_ids=[],
            cooldown_asset_ids=["cd_1", "cd_2", "cd_3"],
            trade_protected_asset_ids=["cd_1", "cd_2", "cd_3"],
            unit_buy_cost_cny=9.84,
            cooldown_until="2026-12-09 11:40",
            cooldown_remaining_days=5.5,
        )
        cd_val = backend.engine.evaluate_item(
            cd_group,
            [OrderTier(price_cny=13.50, tier_volume=20, cumulative_volume=20)],
            12.80,
            backend._synthesize_fallback_history(13.50),
        )
        backend.snapshot_cache.steam_id = self.cfg.steam_id
        backend.snapshot_cache.sync_from_valuations([cd_val])

        # Now simulate fetch_real_inventory where contextid=2 returns 1 skin
        # and contextid=16 fails transiently (setting last_protected_context_error)
        ctx2_group = InventoryGroup(
            market_hash_name="Glock-18 | Winterized (Field-Tested)",
            market_name_cn="格洛克18型 | 冬季战术 (久经沙场)",
            app_id=730,
            context_id=2,
            is_commodity=False,
            item_type="手枪",
            asset_ids=["skin_1"],
            cooldown_asset_ids=[],
            unit_buy_cost_cny=0.73,
        )

        def fake_fetch_groups(*args, **kwargs):
            backend.client.last_protected_context_error = "HTTP 429 (contextid=16)"
            return [ctx2_group]

        with mock.patch.object(
            backend.client, "fetch_inventory_groups", side_effect=fake_fetch_groups
        ), mock.patch.object(
            backend.client,
            "fetch_orderbook",
            return_value=([OrderTier(price_cny=1.10, tier_volume=10, cumulative_volume=10)], 0.95),
        ), mock.patch.object(
            backend.client, "fetch_history", return_value=[]
        ), mock.patch.object(
            backend, "_start_background_listing_sync", return_value=None
        ):
            ok, _msg = backend.fetch_real_inventory(incremental=True)

        self.assertTrue(ok)
        st = backend.get_state_payload()
        hashes = {i["hashName"] for i in st["items"]}
        self.assertIn("Anubis Collection Package", hashes)
        anubis = next(i for i in st["items"] if i["hashName"] == "Anubis Collection Package")
        self.assertEqual(anubis["cooldownQuantity"], 3)
        self.assertEqual(anubis["tradeProtectedQuantity"], 3)

    def test_inspect_market_item_handles_real_2tuple_fetch_orderbook(self) -> None:
        """SteamClient.fetch_orderbook returns a 2-tuple (tiers, bid1);
        inspect_market_item must unpack it cleanly without ValueError.
        """
        backend = AppleDesktopBackend(self.cfg)
        tiers_2tuple = (
            [
                OrderTier(price_cny=7.50, tier_volume=20, cumulative_volume=20),
                OrderTier(price_cny=7.60, tier_volume=35, cumulative_volume=55),
            ],
            7.35,
        )
        with mock.patch.object(
            backend.client, "fetch_orderbook", return_value=tiers_2tuple
        ), mock.patch.object(
            backend.client, "fetch_history", return_value=[]
        ):
            item = backend.inspect_market_item("Kilowatt Case", "千瓦武器箱", 3.95)
        self.assertEqual(item["hashName"], "Kilowatt Case")
        self.assertAlmostEqual(item["ask1"], 7.50, places=2)
        self.assertAlmostEqual(item["bid1"], 7.35, places=2)

    def test_reprice_requires_confirmation_returns_mobile_confirm_prompt(self) -> None:
        backend = AppleDesktopBackend(self.cfg)
        backend.client.wallet_trade_error = lambda: None  # synthetic CNY session
        backend.client.fetch_wallet_fee_info = mock.Mock(return_value=None)
        backend.valuations = [
            backend.engine.evaluate_item(
                InventoryGroup("Kilowatt Case", "千瓦武器箱", 730, 2, True, "普通级 武器箱", []),
                [OrderTier(7.50, 10, 10)],
                7.35,
                [],
            )
        ]
        backend.active_market_listings = [
            ActiveListing(
                listing_id="88002",
                asset_id="99002",
                market_hash_name="Kilowatt Case",
                buyer_pays_cny=8.63,
                listed_at=dt.datetime.utcnow(),
                market_name_cn="千瓦武器箱",
                seller_receives_cny=7.51,
                status="listed",
                app_id=730,
            )
        ]
        with mock.patch.object(
            backend.client, "cancel_market_listing", return_value=(True, "ok")
        ), mock.patch.object(
            backend.client,
            "sell_item_structured",
            return_value=SellResult(
                asset_id="99002",
                market_hash_name="Kilowatt Case",
                success=True,
                requires_confirmation=True,
                message="待手机 Steam App 确认",
                seller_cents=653,
                buyer_cny=7.50,
            ),
        ):
            rep = backend.reprice_or_cancel_my_listings(
                hash_name="Kilowatt Case",
                listing_ids=["88002"],
                action="reprice_custom",
                target_buyer_cny=7.50,
            )
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["cancelled"], 1)
        self.assertEqual(rep["repriced"], 1)
        self.assertEqual(rep["pendingConfirmation"], 1)
        self.assertTrue(rep["requiresConfirmation"])
        self.assertEqual(backend.listed_ledger.get_status("99002"), "pending_confirmation")
        self.assertIn("重挂操作成功", rep["message"])
        self.assertIn("待手机 Steam App 确认", rep["message"])

    def test_reprice_without_confirmation_sets_requires_confirmation_false(self) -> None:
        backend = AppleDesktopBackend(self.cfg)
        backend.client.wallet_trade_error = lambda: None  # synthetic CNY session
        backend.client.fetch_wallet_fee_info = mock.Mock(return_value=None)
        backend.valuations = [
            backend.engine.evaluate_item(
                InventoryGroup("Kilowatt Case", "千瓦武器箱", 730, 2, True, "普通级 武器箱", []),
                [OrderTier(7.50, 10, 10)],
                7.35,
                [],
            )
        ]
        backend.active_market_listings = [
            ActiveListing(
                listing_id="88003",
                asset_id="99003",
                market_hash_name="Kilowatt Case",
                buyer_pays_cny=8.63,
                listed_at=dt.datetime.utcnow(),
                market_name_cn="千瓦武器箱",
                seller_receives_cny=7.51,
                status="listed",
                app_id=730,
            )
        ]
        with mock.patch.object(
            backend.client, "cancel_market_listing", return_value=(True, "ok")
        ), mock.patch.object(
            backend.client,
            "sell_item_structured",
            return_value=SellResult(
                asset_id="99003",
                market_hash_name="Kilowatt Case",
                success=True,
                requires_confirmation=False,
                message="已上架",
                seller_cents=653,
                buyer_cny=7.50,
            ),
        ):
            rep = backend.reprice_or_cancel_my_listings(
                hash_name="Kilowatt Case",
                listing_ids=["88003"],
                action="reprice_custom",
                target_buyer_cny=7.50,
            )
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["pendingConfirmation"], 0)
        self.assertFalse(rep["requiresConfirmation"])
        self.assertNotIn("待手机", rep["message"])

    def test_patrol_relist_requires_confirmation_and_ui_banner_markers(self) -> None:
        backend = AppleDesktopBackend(self.cfg)
        backend.client.wallet_trade_error = lambda: None  # synthetic CNY session
        backend.valuations = [backend.engine.evaluate_item(
            InventoryGroup("Kilowatt Case", "千瓦武器箱", 730, 2, True, "普通级 武器箱", []),
            [OrderTier(7.50, 10, 10)], 7.35, [],
        )]
        backend.valuations[0].quote_source = "orderbook"
        backend.valuations[0].cached_at = dt.datetime.now().timestamp()
        old_listing = ActiveListing(
            listing_id="88004",
            asset_id="99004",
            market_hash_name="Kilowatt Case",
            buyer_pays_cny=9.00,
            listed_at=dt.datetime.utcnow() - dt.timedelta(days=10),
            market_name_cn="千瓦武器箱",
            seller_receives_cny=7.83,
            status="listed",
            market_low_cny=7.50,
            app_id=730,
        )
        with mock.patch.object(
            backend.client, "fetch_my_active_listings", return_value=[old_listing]
        ), mock.patch.object(
            backend.client, "cancel_market_listing", return_value=(True, "ok")
        ), mock.patch.object(
            backend.client,
            "sell_item_structured",
            return_value=SellResult(
                asset_id="99004",
                market_hash_name="Kilowatt Case",
                success=True,
                requires_confirmation=True,
                message="待手机 Steam App 确认",
                seller_cents=652,
                buyer_cny=7.49,
            ),
        ):
            report = backend.run_deadline_and_pump_patrol(relist_after_cancel=True)

        self.assertTrue(report["ok"])
        self.assertEqual(report["cancelled"], 1)
        self.assertEqual(report["repriced"], 1)
        self.assertEqual(report["pendingConfirmation"], 1)
        self.assertTrue(report["requiresConfirmation"])
        self.assertIn("待手机 Steam App 确认", report["message"])
        self.assertTrue(report["actions"][0]["requiresConfirmation"])
        self.assertIn("待手机 Steam App 确认", report["actions"][0]["message"])

        ui_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "ui",
            "apple_stocks_ui.html",
        )
        with open(ui_path, "r", encoding="utf-8") as f:
            ui_html = f.read()
        self.assertIn("myRepriceNoticeBanner", ui_html)
        self.assertIn("requiresConfirmation", ui_html)
        self.assertIn("重挂操作成功，待手机 Steam App 确认", ui_html)


if __name__ == "__main__":
    unittest.main()
