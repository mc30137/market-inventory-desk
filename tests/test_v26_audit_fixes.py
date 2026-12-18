#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression tests for v2.6 collaborative audit fixes (Batch 1, 2, 3)."""

from __future__ import annotations

import datetime as dt
import json
import os
import struct
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

from src.apple_server import AppleDesktopBackend, create_apple_http_server
from src.batch_sell_flow import BatchSellCoordinator
from src.buff_sync import BuffOrderSyncClient, PurchaseLedger, PurchaseOrderRecord
from src.cdp_auto_auth import CdpWebSocket
from src.listing_patrol_mixin import patrol_decision
from src.models import AppConfig, InventoryGroup, OrderTier, PricePoint
from src.pricing import SmartPricingEngine
from src.steam_client import SteamClient
from src.storage import ListedAssetLedger, PersistenceManager


class TestBatch1SecurityAndStorage(unittest.TestCase):
    def test_buff_openid_never_sends_steam_cookies_to_buff_domain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = PurchaseLedger(os.path.join(tmp, "purchase_ledger.json"))
            client = BuffOrderSyncClient(
                ledger=ledger,
                steam_session_id="abcdef0123456789abcdef01",
                steam_login_secure="76561198123456789||jwt",
            )
            seen_headers = []

            class _Resp:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def read(self):
                    return b"<html>no openid form</html>"

            class _Opener:
                def open(self, req, timeout=20):
                    seen_headers.append((req.full_url, dict(req.headers)))
                    return _Resp()

            with mock.patch.object(client, "_build_opener", return_value=_Opener()):
                ok, _ = client.login_via_steam_openid()
            self.assertFalse(ok)
            self.assertEqual(len(seen_headers), 1)
            url, hdrs = seen_headers[0]
            self.assertIn("buff.163.com", url)
            self.assertNotIn("Cookie", hdrs)
            self.assertNotIn("cookie", hdrs)

    def test_buff_cost_does_not_cross_match_wear_or_stattrak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = PurchaseLedger(os.path.join(tmp, "purchase_ledger.json"))
            ledger.add_order(
                PurchaseOrderRecord(
                    order_id="o1",
                    market_hash_name="AK-47 | Redline (Minimal Wear)",
                    market_name_cn="AK-47 | 红线 (略有磨损)",
                    unit_price_cny=120.0,
                    quantity=1,
                    purchased_at=1700000000,
                )
            )
            cost, _ = ledger.compute_weighted_unit_cost(
                "AK-47 | Redline (Field-Tested)",
                "AK-47 | 红线 (久经沙场)",
                inventory_qty=1,
                fallback_cost=55.0,
            )
            self.assertAlmostEqual(cost, 55.0, places=2)

    def test_save_config_enforces_remember_login_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(
                config_file=os.path.join(tmp, "config.json"),
                remember_login=False,
                steam_login_secure="76561198123456789||secret",
                session_id="abcdef0123456789abcdef01",
                buff_session="buff_secret",
            )
            PersistenceManager.save_config(cfg)
            with open(cfg.config_file, "r", encoding="utf-8") as f:
                raw = json.load(f)
            self.assertEqual(raw["steam_login_secure"], "")
            self.assertEqual(raw["session_id"], "")
            self.assertEqual(raw["buff_session"], "")

    def test_schema_v3_migration_order_independent_and_preserves_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            excl_path = os.path.join(tmp, "excluded_items.json")
            with open(excl_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "schema_version": 2,
                        "user_excluded_hashes": ["AK-47 | Vulcan (Field-Tested)"],
                        "buy_costs": {"Kilowatt Case": 3.5},
                    },
                    f,
                )
            # Calling save_buy_costs BEFORE load_tri_state_prefs must still clear v2 exclusions
            PersistenceManager.save_buy_costs({"Revolution Case": 4.0}, excl_path)
            excl, _, costs = PersistenceManager.load_tri_state_prefs(excl_path)
            self.assertEqual(excl, set())
            self.assertAlmostEqual(costs["Kilowatt Case"], 3.5, places=2)
            self.assertAlmostEqual(costs["Revolution Case"], 4.0, places=2)
            PersistenceManager.set_item_self_use("Kilowatt Case", True, excl_path)
            with open(excl_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertIn("AK-47 | Vulcan (Field-Tested)", data.get("legacy_cleared_hashes", []))

    def test_http_csrf_and_bad_numeric_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(
                config_file=os.path.join(tmp, "config.json"),
                exclusion_file=os.path.join(tmp, "excluded_items.json"),
                listed_assets_file=os.path.join(tmp, "listed_assets.json"),
                purchase_ledger_file=os.path.join(tmp, "purchase_ledger.json"),
                inventory_cache_file=os.path.join(tmp, "inventory_cache.json"),
            )
            backend = AppleDesktopBackend(cfg)
            server, port = create_apple_http_server(backend, "127.0.0.1", 0)
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                # Cross-site browser Origin must be rejected with 403
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/save_config",
                    data=b'{"proxy_url":"http://evil:1234"}',
                    headers={
                        "Content-Type": "text/plain",
                        "Origin": "https://evil.example",
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 403)

                # Invalid numeric field returns 400 instead of dropping socket
                req2 = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/update_cost",
                    data=b'{"hashName":"X","unitCost":"not-a-number"}',
                    headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf_token},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    urllib.request.urlopen(req2, timeout=5)
                self.assertEqual(ctx2.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()


class TestBatch2PricingAndFees(unittest.TestCase):
    def test_steady_rally_is_not_misclassified_as_crash_rebound(self) -> None:
        now = dt.datetime(2026, 12, 7, 12, 0, 0)
        # Steady monotonic climb from 1.00 -> 1.30 over 14 days
        history = [
            PricePoint(
                timestamp=now - dt.timedelta(days=14 - d),
                price_cny=round(1.00 + d * 0.022, 2),
                volume=50,
            )
            for d in range(15)
        ]
        g = InventoryGroup("Rally Case", "上涨箱", 730, 2, True, "武器箱", ["a1"])
        tiers = [OrderTier(1.31, 5, 5), OrderTier(1.35, 20, 25)]
        val = SmartPricingEngine(AppConfig()).evaluate_item(g, tiers, 1.25, history, now=now)
        self.assertEqual(val.metrics.regime, "RALLY")

    def test_missing_orderbook_blocks_listing_without_fake_ask1(self) -> None:
        g = InventoryGroup("Empty Book", "无盘口", 730, 2, True, "武器箱", ["a1"])
        val = SmartPricingEngine(AppConfig()).evaluate_item(g, [], 0.0, [])
        self.assertTrue(val.below_reservation_price)
        self.assertEqual(val.metrics.ask1_cny, 0.0)
        self.assertEqual(val.get_active_batches("T1", True), [])

    def test_override_respects_cap_and_reservation_in_batch_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(max_listings_per_item=3, min_price_cny=5.0)
            g = InventoryGroup(
                "Cheap Skin",
                "低价皮肤",
                730,
                2,
                True,
                "步枪",
                [f"a{i}" for i in range(10)],
            )
            val = SmartPricingEngine(cfg).evaluate_item(
                g, [OrderTier(1.00, 10, 10)], 0.90, []
            )
            self.assertTrue(val.below_reservation_price)
            val.override_buyer_cny = 1.20
            ledger = ListedAssetLedger(os.path.join(tmp, "listed.json"))
            coord = BatchSellCoordinator(mock.MagicMock(), ledger, cfg)
            self.assertEqual(val.get_active_batches("T1", True), [])
            self.assertEqual(coord.build_plan([val], "T1", True)[0], [])

            val.override_buyer_cny = 5.20
            batches = val.get_active_batches("T1", True, cfg.reservation_floor())
            self.assertEqual(sum(len(b.asset_ids) for b in batches), 3)
            plan, _ = coord.build_plan([val], "T1", True)
            self.assertEqual(len(plan), 3)

    def test_pump_halt_blocks_get_active_batches(self) -> None:
        g = InventoryGroup("Pump Case", "异动箱", 730, 2, True, "武器箱", ["a1", "a2"])
        val = SmartPricingEngine(AppConfig()).evaluate_item(
            g, [OrderTier(5.0, 5, 5)], 4.8, [], ext_cash=4.5
        )
        self.assertTrue(val.halted_by_circuit_breaker)
        self.assertEqual(val.get_active_batches("T1", True), [])


class TestBatch3ExecutionPatrolAndCdp(unittest.TestCase):
    def test_session_validation_rejects_mismatched_steamid_prefix(self) -> None:
        cfg = AppConfig(
            steam_id="76561198123456789",
            session_id="abcdef0123456789abcdef01",
            steam_login_secure="76561198999999999||token",
        )
        ok, msg = SteamClient(cfg).validate_session_credentials()
        self.assertFalse(ok)
        self.assertIn("不一致", msg)

    def test_sell_item_structured_rejects_string_false_and_no_post_replay(self) -> None:
        cfg = AppConfig(
            steam_id="76561198123456789",
            session_id="abcdef0123456789abcdef01",
            steam_login_secure="76561198123456789||token",
            max_retries=3,
        )
        client = SteamClient(cfg)
        with mock.patch.object(
            client, "_post_form_with_status", return_value=(200, '{"success":"false"}')
        ):
            res = client.sell_item_structured("a1", 100, "Test", 1.15)
        self.assertFalse(res.success)

        calls = []

        class _ErrOpener:
            def open(self, req, timeout=20):
                calls.append(req.full_url)
                raise TimeoutError("read timed out")

        with mock.patch.object(client, "_build_opener", return_value=_ErrOpener()), mock.patch.object(
            client, "_throttle"
        ):
            status, _ = client._post_form_with_status("https://steamcommunity.com/market/sellitem/", {})
        self.assertEqual(status, 0)
        self.assertEqual(len(calls), 1)

    def test_reconcile_incomplete_snapshot_preserves_listed_and_repairs_failed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = ListedAssetLedger(os.path.join(tmp, "listed.json"))
            ledger.mark_listed("a1", "Skin 1", 100, 1.15)
            ledger.mark_failed("a2", "Skin 2", 100, 1.15, "err")
            ledger.reconcile_active_listings({"a2"}, complete=False)
            self.assertEqual(ledger.get_status("a1"), ListedAssetLedger.STATUS_LISTED)
            self.assertEqual(ledger.get_status("a2"), ListedAssetLedger.STATUS_LISTED)

    def test_patrol_decision_keeps_competitive_ask1_near_deadline(self) -> None:
        now = dt.datetime(2026, 12, 7, 12, 0, 0)
        cancel, _ = patrol_decision(
            listed_at=now - dt.timedelta(hours=2),
            now=now,
            deadline_dt=now + dt.timedelta(hours=6),
            listed_buyer_cny=5.00,
            current_ask1_cny=5.00,
        )
        self.assertFalse(cancel)

    def test_cdp_websocket_reassembles_fragmented_frames(self) -> None:
        part1 = b'{"id": 1, '
        part2 = b'"result": {"ok": true}}'
        # Frame 1: FIN=0, opcode=1 (text); Frame 2: FIN=1, opcode=0 (continuation)
        frame1 = bytes([0x01, len(part1)]) + part1
        frame2 = bytes([0x80, len(part2)]) + part2

        ws = CdpWebSocket.__new__(CdpWebSocket)
        ws._buffer = frame1 + frame2
        ws.sock = mock.MagicMock()
        parsed = ws.recv_json()
        self.assertEqual(parsed, {"id": 1, "result": {"ok": True}})


class TestReacceptanceRegressions(unittest.TestCase):
    def test_empty_items_and_invalid_tier_produce_empty_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig()
            g = InventoryGroup("Case A", "箱A", 730, 2, True, "武器箱", ["a1", "a2"])
            val = SmartPricingEngine(cfg).evaluate_item(
                g, [OrderTier(5.0, 10, 10)], 4.5, []
            )
            ledger = ListedAssetLedger(os.path.join(tmp, "listed.json"))
            coord = BatchSellCoordinator(mock.MagicMock(), ledger, cfg)
            plan_empty, _ = coord.build_plan([val], "T1", True, items=[])
            self.assertEqual(plan_empty, [])
            plan_bad_tier, _ = coord.build_plan(
                [val], "T1", True, items=[{"hashName": "Case A", "tier": "bad"}]
            )
            self.assertEqual(plan_bad_tier, [])
            plan_null_tier, _ = coord.build_plan(
                [val], "T1", True, items=[{"hashName": "Case A", "tier": None}]
            )
            self.assertEqual(plan_null_tier, [])
            plan_bool_tier, _ = coord.build_plan(
                [val], "T1", True, items=[{"hashName": "Case A", "tier": True}]
            )
            self.assertEqual(plan_bool_tier, [])

    def test_clearing_override_restores_pump_halt_and_floor_updates_deadline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(
                strategy="DEADLINE",
                target_sell_by_date="2026-12-08",
                min_price_cny=1.0,
                config_file=os.path.join(tmp, "config.json"),
                exclusion_file=os.path.join(tmp, "excluded_items.json"),
                listed_assets_file=os.path.join(tmp, "listed_assets.json"),
                purchase_ledger_file=os.path.join(tmp, "purchase_ledger.json"),
                inventory_cache_file=os.path.join(tmp, "inventory_cache.json"),
            )
            backend = AppleDesktopBackend(cfg)
            g = InventoryGroup("Pump Case", "异动箱", 730, 2, True, "武器箱", ["a1"])
            val = backend.engine.evaluate_item(
                g, [OrderTier(5.0, 5, 5)], 4.8, [], ext_cash=4.5
            )
            backend.valuations = [val]
            self.assertTrue(val.halted_by_circuit_breaker)

            # Set override -> clear override -> pump halt must still be intact
            backend.update_item_cost("Pump Case", 0.0, override_buyer=5.20)
            self.assertTrue(val.halted_by_circuit_breaker)
            self.assertEqual(val.get_active_batches("T1", True), [])
            backend.update_item_cost("Pump Case", 0.0, override_buyer=None)
            self.assertTrue(val.halted_by_circuit_breaker)
            self.assertEqual(val.get_active_batches("T1", True), [])

            # Raising min_price_cny above ask1/deadline must block deadline batches
            backend.save_config_dict({"min_price_cny": 10.0})
            self.assertTrue(val.below_reservation_price)
            self.assertEqual(val.get_active_batches("DEADLINE", True), [])

            # Explicit clear cost (0.0) deletes persisted buy cost
            backend.update_item_cost("Pump Case", 3.50)
            backend.update_item_cost("Pump Case", 0.0)
            _, costs = PersistenceManager.load_user_item_prefs(cfg.exclusion_file)
            self.assertNotIn("Pump Case", costs)

    def test_get_host_validation_bad_json_and_non_bool_remember_login(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(
                config_file=os.path.join(tmp, "config.json"),
                exclusion_file=os.path.join(tmp, "excluded_items.json"),
                listed_assets_file=os.path.join(tmp, "listed_assets.json"),
                purchase_ledger_file=os.path.join(tmp, "purchase_ledger.json"),
                inventory_cache_file=os.path.join(tmp, "inventory_cache.json"),
            )
            backend = AppleDesktopBackend(cfg)
            server, port = create_apple_http_server(backend, "127.0.0.1", 0)
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                # Foreign Host on GET /api/state -> 403
                req_get = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/state",
                    headers={"Host": "evil.example"},
                    method="GET",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_g:
                    urllib.request.urlopen(req_get, timeout=5)
                self.assertEqual(ctx_g.exception.code, 403)

                # Malformed JSON & whitespace-only POST body -> 400
                for raw_data in (b"{bad json", b"   \n "):
                    req_bad = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/batch_sell",
                        data=raw_data,
                        headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf_token},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx_b:
                        urllib.request.urlopen(req_bad, timeout=5)
                    self.assertEqual(ctx_b.exception.code, 400)

                # String "false" for remember_login -> 400
                req_str = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/save_config",
                    data=b'{"remember_login":"false"}',
                    headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf_token},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_s:
                    urllib.request.urlopen(req_str, timeout=5)
                self.assertEqual(ctx_s.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()

    def test_patrol_legacy_truncation_empty_reconcile_cancel_and_currency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(
                steam_id="76561198123456789",
                session_id="abcdef0123456789abcdef01",
                steam_login_secure="76561198123456789||tok",
                config_file=os.path.join(tmp, "config.json"),
                exclusion_file=os.path.join(tmp, "excluded_items.json"),
                listed_assets_file=os.path.join(tmp, "listed_assets.json"),
                purchase_ledger_file=os.path.join(tmp, "purchase_ledger.json"),
                inventory_cache_file=os.path.join(tmp, "inventory_cache.json"),
            )
            backend = AppleDesktopBackend(cfg)
            # Foreign / malformed currencyid zeroes prices
            parsed, _ = backend.client._parse_query_action_listings_response(
                {
                    "data": {
                        "eResult": 1,
                        "rgListings": [
                            {
                                "listing": {
                                    "listingid": "L1",
                                    "price": 100,
                                    "steam_fee": 10,
                                    "publisher_fee": 5,
                                    "currencyid": 1,
                                },
                                "asset": {"id": "A1", "appid": 730, "market_hash_name": "Case"},
                                "market_low": 200,
                            }
                        ],
                    }
                },
                "active",
            )
            self.assertEqual(parsed[0].buyer_pays_cny, 0.0)
            self.assertEqual(parsed[0].market_low_cny, 0.0)

            # Complete empty live listings reconciles stale listed asset
            backend.listed_ledger.mark_listed("stale_1", "Case", 100, 1.15)
            with mock.patch.object(
                backend.client, "fetch_my_active_listings", return_value=[]
            ):
                backend.client.last_listings_fetch_complete = True
                backend.sync_my_active_listings(fetch_market_metrics=False)
            self.assertEqual(
                backend.listed_ledger.get_status("stale_1"),
                ListedAssetLedger.STATUS_CANCELLED,
            )

            # Cancel rejects malformed JSON and {"success": "0"}
            with mock.patch.object(
                backend.client, "request_text", return_value="not-json"
            ):
                ok1, _ = backend.client.cancel_market_listing("L1")
            self.assertFalse(ok1)
            with mock.patch.object(
                backend.client, "request_text", return_value='{"success":"0"}'
            ):
                ok2, _ = backend.client.cancel_market_listing("L1")
            self.assertFalse(ok2)
            with mock.patch.object(
                backend.client, "request_text", return_value='{"error":"rate limit"}'
            ):
                ok3, _ = backend.client.cancel_market_listing("L1")
            self.assertFalse(ok3)

            # Corrupt exclusion file causes toggle_self_use to fail closed
            with open(cfg.exclusion_file, "w", encoding="utf-8") as f:
                f.write("{corrupt")
            g = InventoryGroup("Case", "箱", 730, 2, True, "武器箱", ["a1"])
            backend.valuations = [
                backend.engine.evaluate_item(g, [OrderTier(5.0, 5, 5)], 4.5, [])
            ]
            self.assertFalse(backend.toggle_self_use("Case", False))
            self.assertTrue(backend.valuations[0].group.excluded_self_use)


if __name__ == "__main__":
    unittest.main(verbosity=2)
