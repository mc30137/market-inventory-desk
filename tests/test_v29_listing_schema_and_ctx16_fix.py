#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression tests for Steam QueryMyListings rgItems/cTotal schema,
page_size=50 pagination, 730/16 market-listed asset filtering, and
cooldown/listed quantity deduplication.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from typing import Any, Dict, List
from unittest import mock

from src.apple_server import AppleDesktopBackend
from src.listing_patrol_mixin import ListingPatrolMixin
from src.models import AppConfig, InventoryGroup, OrderTier, PricePoint
from src.pricing import SmartPricingEngine
from src.steam_client import SteamClient


class _Cfg:
    session_id = "testsession"
    app_id = 730
    currency = 23

    @staticmethod
    def get_enabled_app_ids() -> List[int]:
        return [730, 570]


class _FakeQueryClient(ListingPatrolMixin):
    def __init__(self, responses: List[Dict[str, Any]]):
        self.config = _Cfg()
        self._responses = list(responses)
        self.calls: List[str] = []

    def request_json(self, url: str, **kwargs: Any) -> Dict[str, Any]:
        self.calls.append(url)
        if not self._responses:
            raise RuntimeError("unexpected extra request")
        return self._responses.pop(0)


def _rg_item(
    lid: str,
    aid: str,
    appid: int,
    hash_name: str,
    price_cents: int = 311,
    fee_cents: int = 46,
    market_low_cents: int = 305,
    currencyid: Any = "2023",
    time_created: int = 1796718218,
) -> Dict[str, Any]:
    return {
        "listing": {
            "listingid": lid,
            "time_created": time_created,
            "asset": {
                "appid": appid,
                "contextid": "2",
                "id": aid,
                "unowned_id": aid,
                "unowned_contextid": "16",
            },
            "price": str(price_cents),
            "original_price_per_unit": str(price_cents),
            "fee": str(fee_cents),
            "fee_per_unit": str(fee_cents),
            "steam_fee_per_unit": str(fee_cents // 3),
            "publisher_fee_per_unit": str(fee_cents - fee_cents // 3),
            "currencyid": currencyid,
            "status": 1,
            "active": True,
        },
        "description": {
            "appid": appid,
            "market_hash_name": hash_name,
            "market_name": hash_name,
            "type": "普通级 武器箱",
            "commodity": True,
        },
        "market_low": market_low_cents,
    }


class TestQueryMyListingsSchemaAndPagination(unittest.TestCase):
    def test_missing_fee_keeps_display_quote_out_of_execution_evidence(self):
        rows = [_rg_item("L1", "A1", 730, "Test", 100, 0, 100),
                _rg_item("L2", "A2", 730, "Test", 100, 15, 100)]
        client = _FakeQueryClient([{"data": {"eResult": 1, "rgItems": rows, "cTotal": 2}}])
        listings = client.fetch_my_active_listings(include_secondary_categories=False)
        self.assertEqual([x.buyer_price_estimated for x in listings], [True, False])
        self.assertGreater(listings[0].buyer_pays_cny, 0)

    def test_parses_rgitems_cs2_and_dota2_with_string_currency_2023(self) -> None:
        payload = {
            "data": {
                "eResult": 1,
                "rgItems": [
                    _rg_item("L1", "A1", 730, "Copenhagen 2024 Capsule", 311, 46, 305),
                    _rg_item("L2", "A2", 570, "Dark Maw Inhibitor", 198, 28, 185),
                ],
                "cTotal": 2,
            }
        }
        empty_cat = {"data": {"eResult": 1, "rgItems": [], "cTotal": 0}}
        client = _FakeQueryClient([payload, empty_cat, empty_cat])
        listings = client.fetch_my_active_listings(include_secondary_categories=True)
        self.assertTrue(client.last_listings_fetch_complete)
        self.assertEqual(client.last_listings_error, "")
        self.assertEqual(len(listings), 2)
        self.assertEqual(listings[0].app_id, 730)
        self.assertAlmostEqual(listings[0].buyer_pays_cny, 3.57, places=2)
        self.assertAlmostEqual(listings[0].seller_receives_cny, 3.11, places=2)
        self.assertAlmostEqual(listings[0].market_low_cny, 3.05, places=2)
        self.assertIsNotNone(listings[0].listed_at)
        self.assertEqual(listings[1].app_id, 570)
        self.assertAlmostEqual(listings[1].buyer_pays_cny, 2.26, places=2)

    def test_ctotal_pagination_uses_page_size_50_never_25(self) -> None:
        page1_items = [
            _rg_item(f"L{i}", f"A{i}", 730, "Kilowatt Case", 100, 15, 100)
            for i in range(50)
        ]
        page2_items = [
            _rg_item("L50", "A50", 730, "Kilowatt Case", 100, 15, 100)
        ]
        empty_cat = {"data": {"eResult": 1, "rgItems": [], "cTotal": 0}}
        client = _FakeQueryClient(
            [
                {"data": {"eResult": 1, "rgItems": page1_items, "cTotal": 51}},
                {"data": {"eResult": 1, "rgItems": page2_items, "cTotal": 51}},
                empty_cat,
                empty_cat,
            ]
        )
        listings = client.fetch_my_active_listings(
            count=100, include_secondary_categories=True
        )
        self.assertEqual(len(listings), 51)
        self.assertTrue(client.last_listings_fetch_complete)
        self.assertTrue(any("%5B0%2C50%2C" in u for u in client.calls))
        self.assertTrue(any("%5B50%2C50%2C" in u for u in client.calls))
        self.assertFalse(any("%2C25%2C" in u for u in client.calls))

    def test_schema_drift_or_ctotal_mismatch_marks_incomplete_and_keeps_error(self) -> None:
        # Case A: eResult=1 without rgItems or rgListings
        empty_cat = {"data": {"eResult": 1, "rgItems": [], "cTotal": 0}}
        client_a = _FakeQueryClient(
            [{"data": {"eResult": 1, "rgUnknown": [1, 2]}}, empty_cat, empty_cat]
        )
        listings_a = client_a.fetch_my_active_listings(include_secondary_categories=True)
        self.assertEqual(listings_a, [])
        self.assertFalse(client_a.last_listings_fetch_complete)
        self.assertFalse(client_a.last_listings_categories_ok["active"])
        self.assertIn("结构变更", client_a.last_listings_error)

        # Case B: cTotal > 0 but page 0 returned empty rgItems
        client_b = _FakeQueryClient(
            [{"data": {"eResult": 1, "rgItems": [], "cTotal": 12}}, empty_cat, empty_cat]
        )
        listings_b = client_b.fetch_my_active_listings(include_secondary_categories=True)
        self.assertEqual(listings_b, [])
        self.assertFalse(client_b.last_listings_fetch_complete)
        self.assertFalse(client_b.last_listings_categories_ok["active"])
        self.assertIn("cTotal=12", client_b.last_listings_error)


class TestContext16MarketListedFilterAndDedupe(unittest.TestCase):
    def test_ctx16_market_listed_items_excluded_while_trade_protected_kept(self) -> None:
        cfg = AppConfig(steam_id="76561198123456789")
        client = SteamClient(cfg)

        normal = {"success": True, "descriptions": [], "assets": []}
        protected = {
            "success": True,
            "descriptions": [
                {
                    "classid": "c_listed_zh",
                    "instanceid": "0",
                    "market_hash_name": "Copenhagen 2024 Capsule",
                    "market_name": "哥本哈根胶囊",
                    "commodity": 1,
                    "marketable": 0,
                    "type": "武器箱",
                    "owner_descriptions": [
                        {
                            "type": "html",
                            "value": "⇆ 该物品已在 Steam 社区市场挂售，挂售期间不可消耗或修改。",
                            "color": "99ccff",
                        }
                    ],
                },
                {
                    "classid": "c_listed_en",
                    "instanceid": "0",
                    "market_hash_name": "Kilowatt Case",
                    "market_name": "Kilowatt Case",
                    "commodity": 1,
                    "marketable": 0,
                    "type": "Container",
                    "owner_descriptions": [
                        {
                            "type": "html",
                            "value": "This item is currently listed on the Steam Community Market.",
                        }
                    ],
                },
                {
                    "classid": "c_tp",
                    "instanceid": "0",
                    "market_hash_name": "USP-S | Silent Shot (Well-Worn)",
                    "market_name": "USP-S | Silent Shot",
                    "commodity": 0,
                    "marketable": 0,
                    "type": "手枪",
                    "owner_descriptions": [
                        {
                            "type": "html",
                            "value": "⇆ 此物品正受交易保护，在12 月 15 日 上午 6:00之前不能被消耗、改造或转让",
                            "color": "e4ae39",
                        }
                    ],
                },
            ],
            "assets": [
                {"assetid": "listed_1", "classid": "c_listed_zh", "instanceid": "0"},
                {"assetid": "listed_2", "classid": "c_listed_en", "instanceid": "0"},
                {"assetid": "tp_1", "classid": "c_tp", "instanceid": "0"},
            ],
        }

        def fake_req(url: str, **kwargs: Any) -> Dict[str, Any]:
            if "/730/16" in url:
                return protected
            return normal

        with mock.patch.object(client, "request_json", side_effect=fake_req):
            groups = client.fetch_inventory_groups(set(), {})

        by_hash = {g.market_hash_name: g for g in groups}
        self.assertNotIn("Copenhagen 2024 Capsule", by_hash)
        self.assertNotIn("Kilowatt Case", by_hash)
        self.assertIn("USP-S | Silent Shot (Well-Worn)", by_hash)
        tp_group = by_hash["USP-S | Silent Shot (Well-Worn)"]
        self.assertEqual(tp_group.cooldown_asset_ids, ["tp_1"])
        self.assertEqual(tp_group.trade_protected_asset_ids, ["tp_1"])

    def test_item_quantities_does_not_double_count_locked_cooldown_asset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(
                steam_id="",
                session_id="",
                steam_login_secure="",
                listed_assets_file=os.path.join(tmp, "listed_assets.json"),
                purchase_ledger_file=os.path.join(tmp, "purchase_ledger.json"),
                inventory_cache_file=os.path.join(tmp, "inventory_cache.json"),
            )
            backend = AppleDesktopBackend(cfg)
            grp = InventoryGroup(
                market_hash_name="Test Capsule",
                market_name_cn="测试胶囊",
                app_id=730,
                context_id=2,
                is_commodity=True,
                item_type="胶囊",
                asset_ids=[],
                cooldown_asset_ids=["a_listed", "a_real_cd"],
                trade_protected_asset_ids=["a_listed", "a_real_cd"],
                unit_buy_cost_cny=1.0,
            )
            backend.listed_ledger.mark_listed("a_listed", "Test Capsule", 100, 1.15)
            q = backend._item_quantities(grp, [])
            self.assertEqual(q["listedQuantity"], 1)
            self.assertEqual(q["cooldownQuantity"], 1)
            self.assertEqual(q["totalQuantity"], 2)


def _build_ssr_html(
    *,
    route: str = "/market/activelistings/",
    steamid: str = "76561198000000001",
    active_items: List[Dict[str, Any]] | None = None,
    active_total: int | None = None,
    pending_items: List[Dict[str, Any]] | None = None,
    pending_total: int | None = None,
    onhold_items: List[Dict[str, Any]] | None = None,
    onhold_total: int | None = None,
) -> str:
    import json

    a_items = list(active_items or [])
    p_items = list(pending_items or [])
    h_items = list(onhold_items or [])
    a_tot = len(a_items) if active_total is None else active_total
    p_tot = len(p_items) if pending_total is None else pending_total
    h_tot = len(h_items) if onhold_total is None else onhold_total

    queries = [
        {
            "queryKey": ["listings", {"category": "active", "bGetAllData": False}, 0, 50],
            "state": {"status": "success", "data": {"eResult": 1, "rgItems": [], "cTotal": a_tot}},
        },
        {
            "queryKey": ["listings", {"category": "active", "bGetAllData": True}, 0, 50],
            "state": {"status": "success", "data": {"eResult": 1, "rgItems": a_items, "cTotal": a_tot}},
        },
        {
            "queryKey": ["listings", {"category": "pendingconfirmation", "bGetAllData": False}, 0, 50],
            "state": {"status": "success", "data": {"eResult": 1, "rgItems": [], "cTotal": p_tot}},
        },
        {
            "queryKey": ["listings", {"category": "pendingconfirmation", "bGetAllData": True}, 0, 50],
            "state": {"status": "success", "data": {"eResult": 1, "rgItems": p_items, "cTotal": p_tot}},
        },
        {
            "queryKey": ["listings", {"category": "onhold", "bGetAllData": False}, 0, 50],
            "state": {"status": "success", "data": {"eResult": 1, "rgItems": [], "cTotal": h_tot}},
        },
        {
            "queryKey": ["listings", {"category": "onhold", "bGetAllData": True}, 0, 50],
            "state": {"status": "success", "data": {"eResult": 1, "rgItems": h_items, "cTotal": h_tot}},
        },
    ]
    payload = {
        "route": route,
        "loaderData": [json.dumps({"steamid": steamid})],
        "renderContext": {"queryData": json.dumps({"queries": queries})},
    }
    return f'<html><body><script id="valve-ssr-data" type="application/json">{json.dumps(payload)}</script></body></html>'


class TestActiveListingsSsrFallback(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = AppConfig(
            steam_id="76561198000000001",
            session_id="testsession",
            steam_login_secure="76561198000000001||cookie",
            config_file=os.path.join(self.tmp.name, "config.json"),
            exclusion_file=os.path.join(self.tmp.name, "excluded_items.json"),
            listed_assets_file=os.path.join(self.tmp.name, "listed_assets.json"),
            purchase_ledger_file=os.path.join(self.tmp.name, "purchase_ledger.json"),
            inventory_cache_file=os.path.join(self.tmp.name, "inventory_cache.json"),
        )
        self.backend = AppleDesktopBackend(self.cfg)
        self.addCleanup(AppleDesktopBackend.join_background_workers, 3.0)

    def test_query_my_listings_429_falls_back_to_ssr_and_reconciles(self) -> None:
        self.backend.listed_ledger.mark_listed("OLD_A", "Old Case", 100, 1.15, listing_id="OLD_L")
        html = _build_ssr_html(
            active_items=[_rg_item("L1", "A1", 730, "Copenhagen 2024 Capsule", 311, 46, 305)],
            pending_items=[_rg_item("L2", "A2", 730, "Kilowatt Case", 500, 75, 490)],
            onhold_items=[_rg_item("L3", "A3", 570, "Dark Maw Inhibitor", 198, 28, 185)],
        )
        with mock.patch.object(
            self.backend.client, "request_json", side_effect=RuntimeError("HTTP 429 (QueryMyListings)")
        ) as req_json, mock.patch.object(
            self.backend.client, "request_text", return_value=html
        ) as req_text:
            res = self.backend.sync_my_active_listings(fetch_market_metrics=False)

        req_json.assert_called_once()
        req_text.assert_called_once()
        self.assertTrue(res["ok"])
        self.assertFalse(res["rateLimited"])
        self.assertEqual(res["totalListings"], 3)
        self.assertTrue(self.backend.client.last_listings_fetch_complete)
        self.assertEqual(self.backend.listed_ledger.get_status("OLD_A"), "cancelled")
        self.assertEqual(self.backend.listed_ledger.get_status("A1"), "listed")
        self.assertEqual(self.backend.listed_ledger.get_status("A2"), "pending_confirmation")
        self.assertEqual(self.backend.listed_ledger.get_status("A3"), "on_hold")
        self.assertEqual(len(self.backend.snapshot_cache.active_listings), 3)

    def test_second_sync_during_query_cooldown_uses_ssr_directly(self) -> None:
        html = _build_ssr_html(
            active_items=[_rg_item("L1", "A1", 730, "Copenhagen 2024 Capsule", 311, 46, 305)],
        )
        with mock.patch.object(
            self.backend.client, "request_json", side_effect=RuntimeError("HTTP 429")
        ) as req_json, mock.patch.object(
            self.backend.client, "request_text", return_value=html
        ) as req_text:
            res1 = self.backend.sync_my_active_listings(fetch_market_metrics=False)
            res2 = self.backend.sync_my_active_listings(fetch_market_metrics=False)

        self.assertTrue(res1["ok"])
        self.assertTrue(res2["ok"])
        self.assertEqual(req_json.call_count, 1)
        self.assertEqual(req_text.call_count, 2)

    def test_secondary_category_429_after_active_uses_ssr_for_remaining_categories(self) -> None:
        active_payload = {
            "data": {
                "eResult": 1,
                "rgItems": [_rg_item("L1", "A1", 730, "Copenhagen 2024 Capsule", 311, 46, 305)],
                "cTotal": 1,
            }
        }
        html = _build_ssr_html(
            active_items=[_rg_item("L1", "A1", 730, "Copenhagen 2024 Capsule", 311, 46, 305)],
            pending_items=[_rg_item("L2", "A2", 730, "Kilowatt Case", 500, 75, 490)],
        )

        def fake_json(url: str, **kwargs: Any) -> Dict[str, Any]:
            if "pendingconfirmation" in url:
                raise RuntimeError("HTTP 429 (pendingconfirmation)")
            return active_payload

        with mock.patch.object(
            self.backend.client, "request_json", side_effect=fake_json
        ), mock.patch.object(
            self.backend.client, "request_text", return_value=html
        ) as req_text:
            listings = self.backend.client.fetch_my_active_listings(include_secondary_categories=True)

        req_text.assert_called_once()
        self.assertTrue(self.backend.client.last_listings_fetch_complete)
        self.assertEqual({x.listing_id for x in listings}, {"L1", "L2"})

    def test_ssr_login_redirect_raises_401_and_preserves_ledger(self) -> None:
        self.backend.listed_ledger.mark_listed("A1", "Kilowatt Case", 100, 1.15, listing_id="L1")
        login_html = _build_ssr_html(route="/login", steamid="0")
        with mock.patch.object(
            self.backend.client, "request_json", side_effect=RuntimeError("HTTP 429")
        ), mock.patch.object(
            self.backend.client, "request_text", return_value=login_html
        ):
            res = self.backend.sync_my_active_listings(fetch_market_metrics=False)

        self.assertFalse(res["ok"])
        self.assertFalse(res["rateLimited"])
        self.assertIn("401", res["message"])
        self.assertEqual(self.backend.listed_ledger.get_status("A1"), "listed")

    def test_ssr_steamid_mismatch_raises_401_and_preserves_ledger(self) -> None:
        self.backend.listed_ledger.mark_listed("A1", "Kilowatt Case", 100, 1.15, listing_id="L1")
        wrong_html = _build_ssr_html(steamid="76561198999999999")
        with mock.patch.object(
            self.backend.client, "request_json", side_effect=RuntimeError("HTTP 429")
        ), mock.patch.object(
            self.backend.client, "request_text", return_value=wrong_html
        ):
            res = self.backend.sync_my_active_listings(fetch_market_metrics=False)

        self.assertFalse(res["ok"])
        self.assertIn("401", res["message"])
        self.assertEqual(self.backend.listed_ledger.get_status("A1"), "listed")

    def test_ssr_truncated_over_50_marks_incomplete_without_deleting_ledger(self) -> None:
        self.backend.listed_ledger.mark_listed("OLD_A", "Old Case", 100, 1.15, listing_id="OLD_L")
        items_50 = [_rg_item(f"L{i}", f"A{i}", 730, "Kilowatt Case", 300, 45, 295) for i in range(50)]
        html = _build_ssr_html(active_items=items_50, active_total=62)
        with mock.patch.object(
            self.backend.client, "request_json", side_effect=RuntimeError("HTTP 429")
        ), mock.patch.object(
            self.backend.client, "request_text", return_value=html
        ):
            res = self.backend.sync_my_active_listings(fetch_market_metrics=False)

        self.assertFalse(self.backend.client.last_listings_fetch_complete)
        self.assertEqual(self.backend.listed_ledger.get_status("OLD_A"), "listed")
        self.assertEqual(len(self.backend.active_market_listings), 50)
        self.assertFalse(res["rateLimited"])

    def test_both_query_and_ssr_429_trips_full_breaker(self) -> None:
        with mock.patch.object(
            self.backend.client, "request_json", side_effect=RuntimeError("HTTP 429")
        ) as req_json, mock.patch.object(
            self.backend.client, "request_text", side_effect=RuntimeError("HTTP 429")
        ) as req_text:
            res1 = self.backend.sync_my_active_listings(fetch_market_metrics=False)
            self.assertTrue(res1["rateLimited"])
            self.assertFalse(self.backend.client._listings_channel_open())
            self.assertGreater(self.backend.client.listings_breaker_remaining_sec(), 0)
            res2 = self.backend.sync_my_active_listings(fetch_market_metrics=False)

        self.assertTrue(res2["rateLimited"])
        self.assertEqual(req_json.call_count, 1)
        self.assertEqual(req_text.call_count, 1)

    def test_ssr_network_error_does_not_trip_ssr_breaker(self) -> None:
        with mock.patch.object(
            self.backend.client, "request_json", side_effect=RuntimeError("HTTP 429")
        ), mock.patch.object(
            self.backend.client, "request_text", side_effect=RuntimeError("网络错误: timed out")
        ):
            res = self.backend.sync_my_active_listings(fetch_market_metrics=False)

        self.assertFalse(res["ok"])
        self.assertFalse(res["rateLimited"])
        self.assertIn("timed out", res["message"])
        self.assertTrue(self.backend.client._listings_ssr_channel_open())
        self.assertEqual(self.backend.client.listings_breaker_remaining_sec(), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
