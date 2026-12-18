#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Unit tests for v1.1 upgrades:
- Q1 Fix: Tri-State Whitelist (`included` / `excluded` / unseen non-commodity forced self-use)
- Q4 Fix: ListedAssetLedger (`listed_assets.json`) duplicate push prevention
- BUFF Order Sync & Weighted Average Cost (`src/buff_sync.py`)
- Apple Cupertino Light Local HTTP Server API (`/`, `/api/state`, `/api/toggle_self_use`, `/api/update_cost`, `/api/sync_buff`)
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.request

import steam_autolister_gui as gui_mod
from src.buff_sync import BuffOrderSyncClient, PurchaseLedger, PurchaseOrderRecord


class TestV11Features(unittest.TestCase):
    def test_q1_tri_state_whitelist_prevents_new_skin_sale(self) -> None:
        """
        Verify Q1 fix: Even when excluded_items.json is non-empty, any newly
        acquired weapon skin / knife (is_box_or_sticker=False) that has never
        been explicitly placed in `included` MUST default to excluded=True!
        """
        excluded_set = {"Sticker | Crown (Foil)"}
        included_set = {"Kilowatt Case"}

        # 1. Existing excluded item -> True
        self.assertTrue(
            gui_mod.SteamClient.resolve_tri_state_exclusion(
                "Sticker | Crown (Foil)", True, excluded_set, included_set
            )
        )
        # 2. Existing included item -> False
        self.assertFalse(
            gui_mod.SteamClient.resolve_tri_state_exclusion(
                "Kilowatt Case", True, excluded_set, included_set
            )
        )
        # 3. Brand new unseen weapon skin / knife -> MUST be True (Self-Use Locked!)
        self.assertTrue(
            gui_mod.SteamClient.resolve_tri_state_exclusion(
                "★ Butterfly Knife | Doppler (Factory New)",
                False,
                excluded_set,
                included_set,
            )
        )
        # 4. Brand new unseen weapon case -> False (Allowed for sale)
        self.assertFalse(
            gui_mod.SteamClient.resolve_tri_state_exclusion(
                "Gallery Case", True, excluded_set, included_set
            )
        )

    def test_q4_listed_asset_ledger_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "listed_assets.json")
            ledger = gui_mod.ListedAssetLedger(path)
            self.assertFalse(ledger.is_listed("asset_9001"))

            ledger.mark_listed("asset_9001", "Kilowatt Case", 709, 8.14)
            ledger.save()

            ledger2 = gui_mod.ListedAssetLedger(path)
            self.assertTrue(ledger2.is_listed("asset_9001"))
            ledger2.unmark_listed("asset_9001")
            self.assertFalse(ledger2.is_listed("asset_9001"))

    def test_buff_ledger_lifo_weighted_cost_and_incremental_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            l_path = os.path.join(tmp, "purchase_ledger.json")
            ledger = PurchaseLedger(l_path)

            # Seed one already-known older order
            ledger.add_order(
                PurchaseOrderRecord(
                    order_id="ord_old_1",
                    market_hash_name="Kilowatt Case",
                    market_name_cn="千瓦武器箱",
                    unit_price_cny=3.80,
                    quantity=20,
                    purchased_at=1700000100,
                )
            )
            ledger.save()

            # Simulate incremental sync from BUFF buy_order/history
            pages_called = []

            def fake_fetch_page(page_num: int):
                pages_called.append(page_num)
                return {
                    "code": "OK",
                    "data": {
                        "items": [
                            {
                                "id": "ord_new_2",
                                "state": "SUCCESS",
                                "price": "4.07",
                                "num": 25,
                                "created_at": 1700000500,
                                "goods_id": "101",
                            },
                            {
                                # Already in ledger -> should stop pagination immediately!
                                "id": "ord_old_1",
                                "state": "SUCCESS",
                                "price": "3.80",
                                "num": 20,
                                "created_at": 1700000100,
                                "goods_id": "101",
                            },
                        ],
                        "goods_infos": {
                            "101": {
                                "market_hash_name": "Kilowatt Case",
                                "name": "千瓦武器箱",
                            }
                        },
                    },
                }

            client = BuffOrderSyncClient(ledger=ledger)
            added, _msg = client.sync_recent_buy_orders(
                max_pages=3, fetch_page_fn=fake_fetch_page
            )
            self.assertEqual(added, 1)
            # Must have stopped on page 1 after hitting ord_old_1!
            self.assertEqual(pages_called, [1])

            # Verify LIFO weighted average cost for 45 cases:
            # 25 * 4.07 + 20 * 3.80 = 101.75 + 76.00 = 177.75 / 45 = 3.95 CNY
            avg_cost, src_note = ledger.compute_weighted_unit_cost(
                "Kilowatt Case", "千瓦武器箱", inventory_qty=45
            )
            self.assertAlmostEqual(avg_cost, 3.95, places=2)
            self.assertIn("2批加权", src_note)

    def test_apple_http_server_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = gui_mod.AppConfig(
                config_file=os.path.join(tmp, "config.json"),
                exclusion_file=os.path.join(tmp, "excluded_items.json"),
                listed_assets_file=os.path.join(tmp, "listed_assets.json"),
                purchase_ledger_file=os.path.join(tmp, "purchase_ledger.json"),
            )
            backend = gui_mod.AppleDesktopBackend(cfg)
            server, port = gui_mod.create_apple_http_server(backend, "127.0.0.1", 0)
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                base_url = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(f"{base_url}/api/state", timeout=5) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(payload["ok"])
                self.assertEqual(len(payload["data"]["items"]), 0)

                # Legacy endpoint test needs a populated backend; use the
                # internal self-test fixture, not a runtime demo mode.
                backend.valuations = gui_mod.build_demo_valuations(cfg)
                backend.data_source = "real"

                # Test toggling self-use via REST endpoint
                req = urllib.request.Request(
                    f"{base_url}/api/toggle_self_use",
                    data=json.dumps({"hashName": "Kilowatt Case", "excluded": True}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf_token},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp2:
                    res2 = json.loads(resp2.read().decode("utf-8"))
                self.assertTrue(res2["ok"])
                self.assertTrue(backend.valuations[0].group.excluded_self_use)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestV12WizardAndIcon(unittest.TestCase):
    def test_smart_parse_cookie_input_single_value_and_full_cookie(self) -> None:
        # Case 1: User only pastes the raw steamLoginSecure value (URL-encoded)
        raw_val = "76561198123456789%7C%7CeyAidHlwIjogIkpXVCJ9.abc"
        res1 = gui_mod.AppleDesktopBackend.smart_parse_cookie_input(raw_val)
        self.assertEqual(res1["steam_id"], "76561198123456789")
        self.assertEqual(res1["steam_login_secure"], raw_val)
        self.assertEqual(len(res1["session_id"]), 24)

        # Case 2: User pastes full document.cookie string
        doc_cookie = "browserid=123; sessionid=abcdef0123456789abcdef01; steamLoginSecure=76561198987654321||eyJ0eXAiOiJKV1QifQ=="
        res2 = gui_mod.AppleDesktopBackend.smart_parse_cookie_input(doc_cookie)
        self.assertEqual(res2["steam_id"], "76561198987654321")
        self.assertEqual(res2["session_id"], "abcdef0123456789abcdef01")
        self.assertIn("76561198987654321", res2["steam_login_secure"])

    def test_favicon_and_app_icon_served(self) -> None:
        cfg = gui_mod.AppConfig()
        backend = gui_mod.AppleDesktopBackend(cfg)
        server, port = gui_mod.create_apple_http_server(backend, "127.0.0.1", 0)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/favicon.ico", timeout=5) as resp:
                ico_data = resp.read()
            self.assertGreater(len(ico_data), 1000)
        finally:
            server.shutdown()
            server.server_close()


class TestV13LiveApiDiagnosticsAndInventorySwitch(unittest.TestCase):
    def test_startup_is_empty_and_test_connections_works(self) -> None:
        cfg = gui_mod.AppConfig()
        # Never let the v1.7 snapshot cache leak between tests / into the repo.
        cfg.inventory_cache_file = os.path.join(
            tempfile.mkdtemp(prefix="saf_cache_"), "inventory_cache.json"
        )
        cfg.listed_assets_file = os.path.join(os.path.dirname(cfg.inventory_cache_file), "listed_assets.json")
        backend = gui_mod.AppleDesktopBackend(cfg)
        self.assertEqual(backend.data_source, "empty")
        self.assertEqual(backend.get_state_payload()["items"], [])
        self.assertEqual(backend.get_state_payload()["dataSource"], "empty")

        status_map = backend.test_all_connections()
        self.assertIn("steam", status_map)
        self.assertFalse(status_map["steam"]["ok"])
        self.assertFalse(status_map["steam"]["configured"])

    def test_fetch_real_inventory_replaces_empty_state(self) -> None:
        from unittest import mock
        from src.models import InventoryGroup, OrderTier, PricePoint
        import datetime as dt

        cfg = gui_mod.AppConfig(
            steam_id="76561198123456789",
            session_id="abcdef0123456789abcdef01",
            steam_login_secure="76561198123456789||eyJ0eXAiOiJKV1QifQ==",
        )
        # `fetch_real_inventory()` persists prefs — never let a unit test write the
        # repo-level excluded_items.json and overwrite the user's real whitelist.
        cfg.exclusion_file = os.path.join(
            tempfile.mkdtemp(prefix="saf_test_"), "excluded_items.json"
        )
        cfg.inventory_cache_file = os.path.join(
            tempfile.mkdtemp(prefix="saf_cache_"), "inventory_cache.json"
        )
        cfg.listed_assets_file = os.path.join(os.path.dirname(cfg.inventory_cache_file), "listed_assets.json")
        backend = gui_mod.AppleDesktopBackend(cfg)
        fake_group = InventoryGroup(
            market_hash_name="Gallery Case",
            market_name_cn="画廊武器箱 (真实库存)",
            app_id=730,
            context_id=2,
            is_commodity=True,
            item_type="武器箱",
            asset_ids=["real_1", "real_2", "real_3", "real_4", "real_5"],
            excluded_self_use=False,
            unit_buy_cost_cny=4.50,
        )
        fake_tiers = [OrderTier(6.80, 10, 10), OrderTier(7.10, 30, 40)]
        fake_hist = [
            PricePoint(dt.datetime(2026, 12, 1, 20, 0), 6.95, 300),
            PricePoint(dt.datetime(2026, 12, 2, 20, 0), 7.05, 320),
        ]

        backend.client.fetch_wallet_fee_info = mock.Mock(return_value=None)
        backend._start_background_listing_sync = mock.Mock(return_value=None)
        with mock.patch.object(backend.client, "fetch_inventory_groups", return_value=[fake_group]), \
             mock.patch.object(backend.client, "fetch_orderbook", return_value=(fake_tiers, 6.50)), \
             mock.patch.object(backend.client, "fetch_history", return_value=fake_hist), \
             mock.patch.object(backend.client, "fetch_external_cash_price", return_value=4.60):
            ok, msg = backend.fetch_real_inventory()

        self.assertTrue(ok, msg)
        self.assertEqual(backend.data_source, "real")
        state_payload = backend.get_state_payload()
        self.assertEqual(state_payload["dataSource"], "real")
        self.assertEqual(len(state_payload["items"]), 1)
        self.assertEqual(state_payload["items"][0]["cnName"], "画廊武器箱 (真实库存)")
        self.assertTrue(state_payload["connectionStatus"]["steam"]["ok"])

    def test_fetch_orderbook_parses_new_query_action_payload(self) -> None:
        from unittest import mock

        client = gui_mod.SteamClient(gui_mod.AppConfig())
        payload = {
            "success": True,
            "data": {
                "amtMaxBuyOrder": 83,
                "amtMinSellOrder": 95,
                "rgCompactBuyOrders": [83, 4, 82, 30],
                "rgCompactSellOrders": [95, 2, 96, 2, 97, 1],
            },
        }
        with mock.patch.object(client, "_query_action", return_value=payload):
            tiers, bid1 = client.fetch_orderbook(
                "Glock-18 | Winterized (Field-Tested)"
            )

        self.assertEqual([t.price_cny for t in tiers], [0.95, 0.96, 0.97])
        self.assertEqual([t.tier_volume for t in tiers], [2, 2, 1])
        self.assertEqual([t.cumulative_volume for t in tiers], [2, 4, 5])
        self.assertEqual(bid1, 0.83)

    def test_estimated_cost_is_display_only_not_persisted(self) -> None:
        from src.models import InventoryGroup, OrderTier

        cfg = gui_mod.AppConfig()
        engine = gui_mod.SmartPricingEngine(cfg)
        group = InventoryGroup(
            market_hash_name="Gallery Case",
            market_name_cn="画廊武器箱",
            app_id=730,
            context_id=2,
            is_commodity=True,
            item_type="武器箱",
            asset_ids=["1"],
            unit_buy_cost_cny=0.0,
        )
        val = engine.evaluate_item(
            group,
            [OrderTier(price_cny=1.00, tier_volume=1, cumulative_volume=1)],
            0.90,
            [],
            None,
        )
        self.assertGreater(val.effective_cost_cny, 0)
        self.assertTrue(val.cost_is_estimated)
        self.assertEqual(group.unit_buy_cost_cny, 0.0)
