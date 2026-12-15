#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Unit tests for v2.1 Steam Market Live Explorer & Market Price Trend / Selling Price Chart
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.request
from unittest import mock

from src.apple_server import AppleDesktopBackend, create_apple_http_server
from src.models import AppConfig, OrderTier
from src.steam_client import HOT_MARKET_CATALOG, SteamClient


class TestV21MarketExplorerAndChart(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.cfg = AppConfig(
            steam_id="76561199001766871",
            session_id="testsession1234567890abcd",
            steam_login_secure="76561199001766871%7C%7CeyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9",
            exclusion_file=os.path.join(self.tmp_dir.name, "excluded_items.json"),
            purchase_ledger_file=os.path.join(self.tmp_dir.name, "purchase_ledger.json"),
            listed_assets_file=os.path.join(self.tmp_dir.name, "listed_assets.json"),
            cache_file=os.path.join(self.tmp_dir.name, "item_nameid_cache.json"),
            inventory_cache_file=os.path.join(self.tmp_dir.name, "inventory_cache.json"),
        )

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_search_market_items_merges_live_and_catalog(self) -> None:
        client = SteamClient(self.cfg)
        fake_live_response = {
            "success": True,
            "results": [
                {
                    "name": "千瓦武器箱",
                    "hash_name": "Kilowatt Case",
                    "sell_listings": 14280,
                    "sell_price": 768,
                    "sell_price_text": "¥ 7.68",
                    "asset_description": {
                        "market_hash_name": "Kilowatt Case",
                        "market_name": "千瓦武器箱",
                        "commodity": 1,
                        "type": "普通级 武器箱",
                    },
                }
            ],
        }
        with mock.patch.object(
            client, "request_json", return_value=fake_live_response
        ):
            results = client.search_market_items("千瓦", count=8)
        self.assertGreaterEqual(len(results), 1)
        first = results[0]
        self.assertEqual(first["hashName"], "Kilowatt Case")
        self.assertEqual(first["cnName"], "千瓦武器箱")
        self.assertAlmostEqual(first["ask1Cny"], 7.68, places=2)
        self.assertEqual(first["sellListings"], 14280)
        self.assertEqual(first["source"], "steam_live")

    def test_search_market_items_falls_back_to_catalog_when_rate_limited(self) -> None:
        client = SteamClient(self.cfg)
        with mock.patch.object(
            client, "request_json", return_value={}
        ):
            results = client.search_market_items("哥本哈根", count=8)
        self.assertGreaterEqual(len(results), 1)
        self.assertTrue(any("Copenhagen 2024" in r["hashName"] for r in results))

    def test_inspect_market_item_builds_order_tiers_and_30d_history(self) -> None:
        backend = AppleDesktopBackend(self.cfg)
        fake_tiers = [
            OrderTier(price_cny=7.52, tier_volume=24, cumulative_volume=24),
            OrderTier(price_cny=7.58, tier_volume=44, cumulative_volume=68),
            OrderTier(price_cny=7.65, tier_volume=62, cumulative_volume=130),
            OrderTier(price_cny=7.80, tier_volume=115, cumulative_volume=245),
            OrderTier(price_cny=8.10, tier_volume=165, cumulative_volume=410),
        ]
        with mock.patch.object(
            backend.client,
            "fetch_orderbook",
            return_value=(7.52, 7.36, fake_tiers),
        ), mock.patch.object(
            backend.client,
            "fetch_history",
            return_value=[],
        ):
            item_payload = backend.inspect_market_item(
                market_hash_name="Kilowatt Case",
                cn_name="千瓦武器箱",
                assumed_buy_cost_cny=3.95,
            )

        self.assertTrue(item_payload.get("isMarketWatch"))
        self.assertEqual(item_payload["hashName"], "Kilowatt Case")
        self.assertEqual(item_payload["cnName"], "千瓦武器箱")
        self.assertAlmostEqual(item_payload["ask1"], 7.52, places=2)
        self.assertAlmostEqual(item_payload["bid1"], 7.36, places=2)
        self.assertAlmostEqual(item_payload["unitBuyCost"], 3.95, places=2)
        self.assertGreaterEqual(len(item_payload.get("history", [])), 20)
        tiers = item_payload.get("orderTiers", [])
        self.assertEqual(len(tiers), 5)
        self.assertEqual(tiers[0]["label"], "卖一")
        self.assertAlmostEqual(tiers[0]["priceCny"], 7.52, places=2)
        self.assertEqual(tiers[0]["tierVolume"], 24)
        self.assertEqual(tiers[1]["tierVolume"], 44)
        self.assertGreater(item_payload["t1Buyer"], 0.0)
        self.assertGreater(item_payload["t14Buyer"], 0.0)

        # Updating simulated buy cost on watched market item works via update_item_cost
        ok = backend.update_item_cost(
            "Kilowatt Case",
            unit_cost=4.20,
            override_buyer=8.25,
            sell_by_date="2026-12-20",
        )
        self.assertTrue(ok)
        st = backend.get_state_payload()
        watched = next(i for i in st["items"] if i["hashName"] == "Kilowatt Case")
        self.assertAlmostEqual(watched["unitBuyCost"], 4.20, places=2)
        self.assertAlmostEqual(watched["overrideBuyer"], 8.25, places=2)
        self.assertEqual(watched["deadlineDate"], "2026-12-20")

    def test_http_endpoints_market_search_and_inspect(self) -> None:
        backend = AppleDesktopBackend(self.cfg)
        server, port = create_apple_http_server(backend, host="127.0.0.1", port=0)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            with mock.patch.object(
                backend.client,
                "request_json",
                return_value={},
            ), mock.patch.object(
                backend.client,
                "fetch_orderbook",
                return_value=(
                    4.35,
                    4.18,
                    [
                        OrderTier(price_cny=4.35, tier_volume=35, cumulative_volume=35),
                        OrderTier(price_cny=4.40, tier_volume=47, cumulative_volume=82),
                    ],
                ),
            ):
                # 1. Test POST /api/market_search
                req_search = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/market_search",
                    data=json.dumps({"query": "变革"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf_token},
                    method="POST",
                )
                with urllib.request.urlopen(req_search, timeout=3) as resp:
                    res_search = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(res_search["ok"])
                self.assertTrue(
                    any(r["hashName"] == "Revolution Case" for r in res_search["results"])
                )

                # 2. Test POST /api/market_inspect
                req_inspect = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/market_inspect",
                    data=json.dumps(
                        {
                            "hashName": "Revolution Case",
                            "cnName": "变革武器箱",
                            "unitBuyCost": 2.45,
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf_token},
                    method="POST",
                )
                with urllib.request.urlopen(req_inspect, timeout=3) as resp:
                    res_inspect = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(res_inspect["ok"])
                self.assertEqual(res_inspect["item"]["hashName"], "Revolution Case")
                self.assertEqual(len(res_inspect["item"]["orderTiers"]), 2)
        finally:
            server.shutdown()
            server.server_close()

    def test_ui_html_has_market_explorer_and_chart_selling_price_elements(self) -> None:
        with open("ui/apple_stocks_ui.html", "r", encoding="utf-8") as f:
            html = f.read()
        for required_token in (
            'id="filterMarket"',
            'id="marketExplorerPanel"',
            'id="inputMarketQuery"',
            'id="chartPriceCompareStrip"',
            'id="marketOrderTiersCard"',
            'id="marketOrderTiersGrid"',
            "/api/market_inspect",
            "/api/market_search",
            "ma7Series",
            "市场卖一",
            "T+1卖价",
            "T+14卖价",
        ):
            self.assertIn(required_token, html)


if __name__ == "__main__":
    unittest.main()
