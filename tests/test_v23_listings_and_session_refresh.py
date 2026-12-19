#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for v2.3: Steam 2026 QueryMyListings, CancelSellListing fallback,
JWT expiry detection + CDP silent refresh, and 7-day CD contextid=16 fixes.
"""

from __future__ import annotations

import base64
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from src.apple_server import AppleDesktopBackend
from src.cdp_auto_auth import (
    is_steam_cookie_expired,
    parse_steam_jwt_expiry,
    refresh_steam_session_via_cdp,
)
from src.models import AppConfig, InventoryGroup, ItemValuation, OrderTier, SteamFeeCalculator
from src.steam_client import SteamClient


def _make_steam_jwt_cookie(steam_id: str, exp_ts: float) -> str:
    hdr = base64.urlsafe_b64encode(b'{"typ":"JWT","alg":"EdDSA"}').decode("ascii").rstrip("=")
    body = (
        base64.urlsafe_b64encode(
            json.dumps({"sub": steam_id, "exp": int(exp_ts)}).encode("utf-8")
        )
        .decode("ascii")
        .rstrip("=")
    )
    return f"{steam_id}%7C%7C{hdr}.{body}.sig"


class TestV23ListingsAndSessionRefresh(unittest.TestCase):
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

    def test_query_my_listings_parses_active_pending_onhold_and_paginates(self) -> None:
        client = SteamClient(self.cfg)
        calls = []

        def fake_request_json(url: str, **kwargs):
            calls.append(url)
            if "category%22%3A%22active%22" in url and "%5B0%2C" in url:
                return {
                    "data": {
                        "eResult": 1,
                        "bMore": True,
                        "cTotalListings": 2,
                        "rgListings": [
                            {
                                "listing": {
                                    "listingid": "1001",
                                    "price": 709,
                                    "steam_fee": 35,
                                    "publisher_fee": 70,
                                    "time_created": 1733200000,
                                    "status": 1,
                                    "asset": {"id": "a1", "appid": 730, "contextid": "2", "amount": "1"},
                                },
                                "description": {
                                    "appid": 730,
                                    "market_hash_name": "Kilowatt Case",
                                    "market_name": "千瓦武器箱",
                                    "type": "普通级 武器箱",
                                    "commodity": 1,
                                },
                                "market_low": 790,
                            },
                            {
                                "listing": {
                                    "listingid": "9999",
                                    "price": 500,
                                    "steam_fee": 25,
                                    "publisher_fee": 50,
                                    "asset": {"id": "tf2_1", "appid": 440, "contextid": "2"},
                                },
                                "description": {
                                    "appid": 440,
                                    "market_hash_name": "TF2 Key",
                                    "market_name": "TF2 Key",
                                },
                            },
                            {
                                "listing": {
                                    "listingid": "1004",
                                    "price": 200,
                                    "steam_fee": 10,
                                    "publisher_fee": 20,
                                    "asset": {"id": "dota1", "appid": 570, "contextid": "2"},
                                },
                                "description": {
                                    "appid": 570,
                                    "market_hash_name": "Dark Maw Inhibitor",
                                    "market_name": "邪喉之抑",
                                    "commodity": 0,
                                },
                            },
                        ],
                    }
                }
            if "category%22%3A%22active%22" in url:
                return {
                    "data": {
                        "eResult": 1,
                        "bMore": False,
                        "rgListings": [
                            {
                                "listing": {
                                    "listingid": "1002",
                                    "original_price_per_unit": 1000,
                                    "steam_fee_per_unit": 50,
                                    "publisher_fee_per_unit": 100,
                                    "status": 1,
                                    "asset": {"id": "a2", "appid": 730, "contextid": "2"},
                                },
                                "description": {
                                    "appid": 730,
                                    "market_hash_name": "Revolution Case",
                                    "market_name": "变革武器箱",
                                    "commodity": 1,
                                },
                            }
                        ],
                    }
                }
            if "pendingconfirmation" in url:
                return {
                    "data": {
                        "eResult": 1,
                        "bMore": False,
                        "rgListings": [
                            {
                                "listing": {
                                    "listingid": "1003",
                                    "price": 200,
                                    "steam_fee": 10,
                                    "publisher_fee": 20,
                                    "status": 17,
                                    "asset": {"id": "a3", "appid": 730, "contextid": "2"},
                                },
                                "description": {
                                    "appid": 730,
                                    "market_hash_name": "Fracture Case",
                                    "market_name": "裂空武器箱",
                                    "commodity": 1,
                                },
                            }
                        ],
                    }
                }
            return {"data": {"eResult": 1, "bMore": False, "rgListings": []}}

        with mock.patch.object(client, "request_json", side_effect=fake_request_json):
            items = client.fetch_my_active_listings()

        self.assertEqual(len(items), 4)
        by_id = {x.listing_id: x for x in items}
        self.assertNotIn("9999", by_id)  # non-enabled appid (440) filtered out
        self.assertIn("1004", by_id)  # Dota 2 (570) listing included
        self.assertEqual(by_id["1004"].app_id, 570)
        self.assertAlmostEqual(by_id["1001"].buyer_pays_cny, 8.14, places=2)
        self.assertAlmostEqual(by_id["1001"].seller_receives_cny, 7.09, places=2)
        self.assertAlmostEqual(by_id["1001"].market_low_cny, 7.90, places=2)
        self.assertEqual(by_id["1001"].status, "listed")
        self.assertAlmostEqual(by_id["1002"].buyer_pays_cny, 11.50, places=2)
        self.assertEqual(by_id["1003"].status, "pending_confirmation")
        self.assertGreaterEqual(len(calls), 4)

    def test_cancel_market_listing_falls_back_to_cancel_sell_listing_mutation(self) -> None:
        client = SteamClient(self.cfg)
        client.wallet_trade_error = lambda: None  # synthetic CNY session
        with mock.patch.object(
            client, "request_text", side_effect=RuntimeError("HTTP 404 (removelisting)")
        ), mock.patch.object(
            client, "_mutation_action", return_value=1
        ) as m_mut:
            ok, msg = client.cancel_market_listing("55501")
        self.assertTrue(ok, msg)
        m_mut.assert_called_once_with("/market/actions", "CancelSellListing", "55501")

    def test_jwt_expiry_detection_and_cdp_refresh(self) -> None:
        now = time.time()
        fresh_cookie = _make_steam_jwt_cookie("76561202255232512", now + 3600)
        expired_cookie = _make_steam_jwt_cookie("76561202255232512", now - 3600)

        self.assertIsNotNone(parse_steam_jwt_expiry(fresh_cookie))
        self.assertFalse(is_steam_cookie_expired(fresh_cookie, now=now))
        self.assertTrue(is_steam_cookie_expired(expired_cookie, now=now))
        self.assertFalse(is_steam_cookie_expired("76561202255232512%7C%7Cnon_jwt_test"))

        seq = [
            {
                "steam_id": "76561202255232512",
                "steam_login_secure": expired_cookie,
                "session_id": "old_sess",
                "buff_session": "",
                "buff_device_id": "",
                "has_steam_refresh": "1",
            },
            {
                "steam_id": "76561202255232512",
                "steam_login_secure": fresh_cookie,
                "session_id": "new_sess_1234567890abcd",
                "buff_session": "",
                "buff_device_id": "",
                "has_steam_refresh": "1",
            },
        ]
        with mock.patch(
            "src.cdp_auto_auth.extract_cookies_from_cdp", side_effect=seq
        ), mock.patch(
            "src.cdp_auto_auth.open_cdp_tab", return_value={"id": "tab-refresh"}
        ) as m_open, mock.patch(
            "src.cdp_auto_auth.close_cdp_tab"
        ) as m_close, mock.patch("src.cdp_auto_auth.time.sleep"):
            refreshed = refresh_steam_session_via_cdp(28474, timeout_sec=3.0)

        self.assertEqual(refreshed["steam_login_secure"], fresh_cookie)
        m_open.assert_called_once()
        m_close.assert_called_once_with(28474, "tab-refresh")

    def test_context16_with_marketable_1_extracts_cooldown_and_isolates_descriptions(self) -> None:
        self.cfg.enabled_app_ids = [730]
        client = SteamClient(self.cfg)
        ctx2_payload = {
            "success": 1,
            "total_inventory_count": 2,
            "assets": [{"assetid": "a_norm", "classid": "100", "instanceid": "0"}],
            "descriptions": [
                {
                    "classid": "100",
                    "instanceid": "0",
                    "market_hash_name": "Kilowatt Case",
                    "market_name": "千瓦武器箱",
                    "commodity": 1,
                    "marketable": 1,
                    "type": "武器箱",
                }
            ],
        }
        ctx16_payload = {
            "success": 1,
            "assets": [{"assetid": "a_cd", "classid": "100", "instanceid": "0"}],
            "descriptions": [
                {
                    "classid": "100",
                    "instanceid": "0",
                    "market_hash_name": "Kilowatt Case",
                    "market_name": "千瓦武器箱",
                    "commodity": 1,
                    "marketable": 1,
                    "market_tradable_restriction": 7,
                    "cache_expiration": "2026-12-11T08:00:00Z",
                    "type": "武器箱",
                }
            ],
        }
        with mock.patch.object(
            client,
            "_fetch_context_assets",
            side_effect=[
                (ctx2_payload["assets"], {("100", "0"): ctx2_payload["descriptions"][0]}),
                (ctx16_payload["assets"], {("100", "0"): ctx16_payload["descriptions"][0]}),
            ],
        ):
            groups = client.fetch_inventory_groups(set(), {})

        self.assertEqual(len(groups), 1)
        g = groups[0]
        self.assertEqual(g.asset_ids, ["a_norm"])
        self.assertEqual(g.cooldown_asset_ids, ["a_cd"])
        self.assertEqual(g.trade_protected_asset_ids, ["a_cd"])
        self.assertTrue(bool(g.cooldown_until))

    def test_silent_expired_cookie_triggers_refresh_and_preserves_cd_on_failure(self) -> None:
        now = time.time()
        expired_cookie = _make_steam_jwt_cookie("76561202255232512", now - 600)
        self.cfg.steam_login_secure = expired_cookie
        backend = AppleDesktopBackend(self.cfg)

        cd_group = InventoryGroup(
            market_hash_name="Anubis Collection Package",
            market_name_cn="阿努比斯收藏包",
            app_id=730,
            context_id=2,
            is_commodity=True,
            item_type="纪念包",
            asset_ids=[],
            cooldown_asset_ids=["cd_99"],
            trade_protected_asset_ids=["cd_99"],
            unit_buy_cost_cny=9.84,
            cooldown_until="2026-12-10 08:00",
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

        # Simulate expired cookie: ctx2 hides CD items (total_inventory_count=3 > 1 asset), ctx16 returns empty
        def fake_request_json(url: str, **kwargs):
            if "/730/2" in url:
                return {
                    "success": 1,
                    "total_inventory_count": 3,
                    "assets": [{"assetid": "pub_1", "classid": "c1", "instanceid": "0"}],
                    "descriptions": [
                        {
                            "classid": "c1",
                            "instanceid": "0",
                            "market_hash_name": "Kilowatt Case",
                            "market_name": "千瓦武器箱",
                            "commodity": 1,
                            "marketable": 1,
                        }
                    ],
                }
            if "/730/16" in url:
                return {"success": 1, "rwgrsn": -2}
            raise RuntimeError("unexpected")

        with mock.patch.object(
            backend, "try_sync_cookies_from_cdp", return_value=False
        ) as m_ref, mock.patch.object(
            backend.client, "request_json", side_effect=fake_request_json
        ), mock.patch.object(
            backend.client,
            "fetch_orderbook",
            return_value=([OrderTier(price_cny=7.50, tier_volume=10, cumulative_volume=10)], 7.20),
        ), mock.patch.object(
            backend.client, "fetch_history", return_value=[]
        ), mock.patch.object(
            backend, "_start_background_listing_sync", return_value=None
        ):
            ok, msg = backend.fetch_real_inventory(incremental=True)

        self.assertTrue(ok)
        self.assertGreaterEqual(m_ref.call_count, 1)
        self.assertIn("过期", msg)
        st = backend.get_state_payload()
        self.assertTrue(st["sessionExpired"])
        anubis = next(i for i in st["items"] if i["hashName"] == "Anubis Collection Package")
        self.assertEqual(anubis["cooldownQuantity"], 1)

    def test_from_cache_dict_does_not_wipe_fresh_trade_protected_assets(self) -> None:
        fresh_group = InventoryGroup(
            market_hash_name="Kilowatt Case",
            market_name_cn="千瓦武器箱",
            app_id=730,
            context_id=2,
            is_commodity=True,
            item_type="武器箱",
            asset_ids=[],
            cooldown_asset_ids=["tp_new_1"],
            trade_protected_asset_ids=["tp_new_1"],
        )
        restored = ItemValuation.from_cache_dict(
            {"metrics": {"ask1_cny": 7.5}, "trade_protected_assets": []},
            fresh_group,
        )
        self.assertEqual(restored.group.trade_protected_asset_ids, ["tp_new_1"])

    def test_cny_fee_matches_live_steam_listings_and_heals_cache(self) -> None:
        # Exact values verified against live Steam CNY listings
        expected = [
            (0.95, 80, 0.80, 0.95),
            (0.96, 81, 0.81, 0.96),
            (0.97, 82, 0.82, 0.97),
            (0.98, 83, 0.83, 0.98),
            (0.99, 84, 0.84, 0.99),
            (1.00, 85, 0.85, 1.00),
            (2.27, 199, 1.99, 2.27),
        ]
        for target_y, exp_sc, exp_sy, exp_by in expected:
            sc, sy, by = SteamFeeCalculator.buyer_yuan_to_seller(target_y)
            self.assertEqual(sc, exp_sc, f"target={target_y}")
            self.assertAlmostEqual(sy, exp_sy, places=2)
            self.assertAlmostEqual(by, exp_by, places=2)

        # Configure from wallet_info and restore default afterwards
        orig_min = SteamFeeCalculator.DEFAULT_FEE_MINIMUM_CENTS
        try:
            SteamFeeCalculator.configure_from_wallet_info(
                {
                    "wallet_fee_minimum": "1",
                    "wallet_fee_percent": "0.05",
                    "wallet_publisher_fee_percent_default": "0.10",
                    "wallet_currency_increment": "1",
                }
            )
            self.assertEqual(SteamFeeCalculator.DEFAULT_FEE_MINIMUM_CENTS, 1)
            self.assertEqual(SteamFeeCalculator.buyer_yuan_to_seller(0.95)[0], 83)
        finally:
            SteamFeeCalculator.DEFAULT_FEE_MINIMUM_CENTS = orig_min

        # Stale cached seller_cents=83 for buyer=0.95 must heal to 80 on restore
        grp = InventoryGroup(
            market_hash_name="Budapest 2025 Challengers Sticker Capsule",
            market_name_cn="2025年布达佩斯锦标赛挑战组印花胶囊",
            app_id=730,
            context_id=2,
            is_commodity=True,
            item_type="印花胶囊",
            asset_ids=["a1"],
        )
        healed = ItemValuation.from_cache_dict(
            {
                "metrics": {"ask1_cny": 0.95},
                "t1_buyer_cny": 0.95,
                "t1_seller_cny": 0.83,
                "batches_t1": [
                    {
                        "tier": 1,
                        "count": 1,
                        "buyer": 0.95,
                        "seller": 0.83,
                        "seller_cents": 83,
                        "note": "stale",
                    }
                ],
            },
            grp,
        )
        self.assertAlmostEqual(healed.t1_seller_cny, 0.80, places=2)
        self.assertEqual(healed.batches_t1[0].seller_receives_cents, 80)
        self.assertAlmostEqual(healed.batches_t1[0].seller_receives_cny, 0.80, places=2)


if __name__ == "__main__":
    unittest.main()
