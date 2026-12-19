#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.5 pricing guard + real batch-sell queue regression tests."""

import datetime as dt
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request

from src.apple_server import AppleDesktopBackend, create_apple_http_server
from src.batch_sell_flow import BatchSellCoordinator
from src.models import (
    AppConfig,
    InventoryGroup,
    OrderTier,
    PricePoint,
    SellResult,
    SteamFeeCalculator,
)
from src.pricing import SmartPricingEngine
from src.storage import ListedAssetLedger, PersistenceManager


def make_valuation(
    ask1: float = 5.0,
    quantity: int = 3,
    unit_cost: float = 2.0,
    excluded: bool = False,
    min_price_cny: float = 0.50,
) -> object:
    now = dt.datetime.utcnow()
    group = InventoryGroup(
        market_hash_name="AK-47 | Test Skin",
        market_name_cn="测试枪皮",
        app_id=730,
        context_id=2,
        is_commodity=True,
        item_type="rifle",
        asset_ids=[f"asset_{i}" for i in range(quantity)],
        excluded_self_use=excluded,
        unit_buy_cost_cny=unit_cost,
    )
    tiers = [
        OrderTier(ask1, 10, 10),
        OrderTier(round(ask1 * 1.05, 2), 30, 40),
        OrderTier(round(ask1 * 1.15, 2), 80, 120),
    ]
    history = [
        PricePoint(
            timestamp=now - dt.timedelta(days=day),
            price_cny=round(ask1 * 0.98, 2),
            volume=20,
        )
        for day in range(0, 14)
    ]
    config = AppConfig(min_price_cny=min_price_cny)
    return SmartPricingEngine(config).evaluate_item(
        group, tiers, bid1=round(ask1 * 0.9, 2), history=history
    )


class FakeSellClient:
    def __init__(self, results, delay: float = 0.0):
        self.results = list(results)
        self.delay = delay
        self.calls = []

    def validate_session_credentials(self):
        return True, ""

    def sell_item_structured(self, asset_id, seller_cents, market_hash_name, buyer_cny):
        self.calls.append((asset_id, seller_cents))
        if self.delay:
            time.sleep(self.delay)
        if not self.results:
            return SellResult(
                asset_id=asset_id,
                market_hash_name=market_hash_name,
                success=True,
                message="已上架",
                seller_cents=seller_cents,
                buyer_cny=buyer_cny,
            )
        return self.results.pop(0)


class TempLedgerMixin:
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.ledger_path = os.path.join(self.tempdir.name, "listed_assets.json")
        self.ledger = ListedAssetLedger(self.ledger_path)
        self.config = AppConfig()

    def tearDown(self):
        self.tempdir.cleanup()


class TestLowPricePricing(unittest.TestCase):
    def test_low_price_never_above_ask1(self):
        val = make_valuation(ask1=0.21, quantity=4, unit_cost=0.40)
        self.assertLessEqual(val.t1_buyer_cny, 0.21)
        self.assertNotAlmostEqual(val.t1_buyer_cny, 0.50, places=2)

    def test_low_price_marks_below_reservation_and_no_active_batches(self):
        val = make_valuation(ask1=0.21, quantity=4, unit_cost=0.40)
        self.assertTrue(val.below_reservation_price)
        self.assertIn("低于设定底价", val.reservation_reason)
        self.assertEqual(val.get_active_batches("T1", True), [])
        self.assertTrue(val.get_reference_batches("T1", True))

    def test_fee_at_21_cents(self):
        # CNY wallet_fee_minimum=7 -> minimum buyer price is 7+7+7 = 21 fen (¥0.21)
        seller_cents = SteamFeeCalculator.buyer_to_seller_cents(21)[0]
        self.assertEqual(seller_cents, 7)
        sc, sy, by = SteamFeeCalculator.buyer_yuan_to_seller(0.21)
        self.assertEqual(sc, 7)
        self.assertAlmostEqual(sy, 0.07, places=2)
        self.assertAlmostEqual(by, 0.21, places=2)
        self.assertEqual(SteamFeeCalculator.seller_to_buyer_cents(7), 21)
        self.assertEqual(SteamFeeCalculator.seller_to_buyer_cents(19), 33)


class TestBatchSellQueue(TempLedgerMixin, unittest.TestCase):
    def _coordinator(self, client):
        return BatchSellCoordinator(client, self.ledger, self.config)

    def test_batch_sell_pending_and_listed_state(self):
        val = make_valuation(ask1=5.0, quantity=2)
        client = FakeSellClient(
            [
                SellResult(
                    asset_id="asset_0",
                    market_hash_name=val.group.market_hash_name,
                    success=True,
                    requires_confirmation=True,
                    needs_mobile_confirmation=True,
                    message="待手机 Steam App 确认",
                    seller_cents=100,
                    buyer_cny=1.15,
                ),
                SellResult(
                    asset_id="asset_1",
                    market_hash_name=val.group.market_hash_name,
                    success=True,
                    message="已上架",
                    seller_cents=100,
                    buyer_cny=1.15,
                ),
            ]
        )
        result = self._coordinator(client).start(
            [val], strategy="T1", enable_pyramid=True, async_mode=False
        )
        self.assertTrue(result["ok"])
        self.assertFalse(result["running"])
        self.assertEqual(result["summary"]["total"], 2)
        self.assertEqual(result["summary"]["pending"], 1)
        self.assertEqual(result["summary"]["listed"], 1)
        self.assertEqual(
            self.ledger.get_status("asset_0"),
            ListedAssetLedger.STATUS_PENDING_CONFIRMATION,
        )
        self.assertEqual(
            self.ledger.get_status("asset_1"),
            ListedAssetLedger.STATUS_LISTED,
        )
        self.assertIn("asset_0", self.ledger.get_blocked_asset_ids())
        self.assertIn("asset_1", self.ledger.get_blocked_asset_ids())

    def test_batch_sell_skips_blocked_assets(self):
        val = make_valuation(ask1=5.0, quantity=2)
        self.ledger.mark_listed("asset_0", val.group.market_hash_name, 100, 1.15)
        client = FakeSellClient([])
        result = self._coordinator(client).start(
            [val], strategy="T1", enable_pyramid=True, async_mode=False
        )
        self.assertEqual(result["summary"]["total"], 1)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.calls[0][0], "asset_1")

    def test_batch_sell_all_excluded_returns_no_plan(self):
        val = make_valuation(ask1=5.0, quantity=3, excluded=True)
        client = FakeSellClient([])
        result = self._coordinator(client).start(
            [val], strategy="T1", enable_pyramid=True, async_mode=False
        )
        self.assertFalse(result["running"])
        self.assertEqual(result["summary"]["total"], 0)
        self.assertIn("没有可上架", result["message"])
        self.assertEqual(client.calls, [])

    def test_batch_sell_session_expired_aborts(self):
        val = make_valuation(ask1=5.0, quantity=3)
        client = FakeSellClient(
            [
                SellResult(
                    asset_id="asset_0",
                    market_hash_name=val.group.market_hash_name,
                    success=False,
                    session_expired=True,
                    message="登录态已过期",
                    seller_cents=100,
                    buyer_cny=1.15,
                )
            ]
        )
        result = self._coordinator(client).start(
            [val], strategy="T1", enable_pyramid=True, async_mode=False
        )
        self.assertTrue(result["aborted"])
        self.assertEqual(result["summary"]["processed"], 1)
        self.assertEqual(result["summary"]["failed"], 1)
        self.assertEqual(len(client.calls), 1)
        self.assertIn("登录态", result["message"])

    def test_batch_sell_async_status(self):
        val = make_valuation(ask1=5.0, quantity=2)
        client = FakeSellClient([], delay=0.08)
        coordinator = self._coordinator(client)
        first = coordinator.start(
            [val], strategy="T1", enable_pyramid=True, async_mode=True
        )
        self.assertTrue(first["running"])
        deadline = time.time() + 3.0
        while time.time() < deadline:
            status = coordinator.status()
            if not status["running"]:
                break
            time.sleep(0.03)
        final = coordinator.status()
        self.assertFalse(final["running"])
        self.assertEqual(final["summary"]["total"], 2)
        self.assertEqual(final["summary"]["listed"] + final["summary"]["pending"], 2)


class TestLedgerStateMachine(TempLedgerMixin, unittest.TestCase):
    def test_ledger_old_format_migrates_to_listed(self):
        with open(self.ledger_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "legacy_asset": {
                        "market_hash_name": "Legacy Skin",
                        "seller_cents": 50,
                        "buyer_cny": 0.57,
                        "listed_at": int(time.time()) - 60,
                    }
                },
                f,
            )
        ledger = ListedAssetLedger(self.ledger_path)
        self.assertEqual(
            ledger.get_status("legacy_asset"), ListedAssetLedger.STATUS_LISTED
        )
        self.assertTrue(ledger.is_listed("legacy_asset"))

    def test_ledger_pending_never_auto_expires_and_is_not_promoted_by_active_only(self):
        self.ledger.mark_pending("pending_asset", "Skin A", 50, 0.57)
        self.assertIn("pending_asset", self.ledger.get_blocked_asset_ids())
        # v2.7: local TTL is a UI reminder only; it must never release the asset.
        self.ledger.listed["pending_asset"]["updated_at"] = time.time() - 3600
        self.assertTrue(self.ledger.is_pending_stale("pending_asset", pending_ttl_sec=60))
        self.assertIn(
            "pending_asset", self.ledger.get_blocked_asset_ids(pending_ttl_sec=60)
        )
        self.assertEqual(
            self.ledger.get_status("pending_asset"),
            ListedAssetLedger.STATUS_PENDING_CONFIRMATION,
        )

        self.ledger.mark_pending("pending_2", "Skin B", 50, 0.57)
        # Legacy call without a classified pending set: never promote.
        self.ledger.reconcile_active_listings({"pending_2"}, pending_expire_sec=1800)
        self.assertEqual(
            self.ledger.get_status("pending_2"),
            ListedAssetLedger.STATUS_PENDING_CONFIRMATION,
        )
        # A classified full response (pending set is empty, active has it)
        # may promote after Steam stops returning it in pendingconfirmation.
        self.ledger.reconcile_active_listings(
            {"pending_2"}, pending_asset_ids=set(), complete=True
        )
        self.assertEqual(
            self.ledger.get_status("pending_2"), ListedAssetLedger.STATUS_LISTED
        )


class TestBackendBatchApi(TempLedgerMixin, unittest.TestCase):
    def test_state_payload_exposes_low_price_and_sellable_fields(self):
        cfg = AppConfig(
            steam_id="",
            session_id="",
            steam_login_secure="",
            listed_assets_file=self.ledger_path,
            purchase_ledger_file=os.path.join(self.tempdir.name, "purchase_ledger.json"),
        )
        backend = AppleDesktopBackend(cfg)
        backend.valuations = [make_valuation(ask1=0.21, quantity=4, unit_cost=0.40)]
        state = backend.get_state_payload()
        item = state["items"][0]
        self.assertTrue(item["belowReservation"])
        self.assertEqual(item["sellableQuantity"], 0)
        self.assertEqual(item["batches"], [])
        self.assertTrue(item["batchesMatrix"]["T1_pyramid"])
        self.assertIn("低于设定底价", item["reservationReason"])

    def test_batch_sell_http_endpoint_rejects_missing_credentials(self):
        cfg = AppConfig(
            steam_id="",
            session_id="",
            steam_login_secure="",
            listed_assets_file=self.ledger_path,
            purchase_ledger_file=os.path.join(self.tempdir.name, "purchase_ledger.json"),
        )
        backend = AppleDesktopBackend(cfg)
        backend.valuations = [make_valuation(ask1=5.0, quantity=2)]
        server, port = create_apple_http_server(backend, "127.0.0.1", 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/batch_sell/preview",
                data=json.dumps({"async_mode": False}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf_token},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            self.assertFalse(payload["ok"])
            self.assertIn("钱包币种", payload["message"])
        finally:
            server.shutdown()
            server.server_close()

    def test_toggle_self_use_persists_and_updates_sellable_state(self):
        cfg = AppConfig(
            listed_assets_file=self.ledger_path,
            purchase_ledger_file=os.path.join(self.tempdir.name, "purchase_ledger.json"),
            exclusion_file=os.path.join(self.tempdir.name, "excluded_items.json"),
        )
        backend = AppleDesktopBackend(cfg)
        backend.valuations = [
            make_valuation(ask1=5.0, quantity=3, unit_cost=2.0, excluded=True)
        ]
        backend.data_source = "real"
        item = backend.get_state_payload()["items"][0]
        self.assertTrue(item["excludedSelfUse"])
        self.assertEqual(item["sellableQuantity"], 0)

        ok = backend.toggle_self_use("AK-47 | Test Skin", False)
        self.assertTrue(ok)
        state = backend.get_state_payload()
        item = state["items"][0]
        self.assertFalse(item["excludedSelfUse"])
        self.assertEqual(item["sellableQuantity"], 3)
        self.assertTrue(item["batches"])
        with open(cfg.exclusion_file, "r", encoding="utf-8") as f:
            prefs = json.load(f)
        # v1.7 schema: only explicit self-use toggles are remembered.
        self.assertEqual(prefs["schema_version"], 3)
        self.assertNotIn("AK-47 | Test Skin", prefs["user_excluded_hashes"])

        backend.toggle_self_use("AK-47 | Test Skin", True)
        with open(cfg.exclusion_file, "r", encoding="utf-8") as f:
            prefs = json.load(f)
        self.assertIn("AK-47 | Test Skin", prefs["user_excluded_hashes"])

    def test_startup_empty_state_and_no_demo_switch(self):
        cfg = AppConfig(
            listed_assets_file=self.ledger_path,
            purchase_ledger_file=os.path.join(self.tempdir.name, "purchase_ledger.json"),
        )
        backend = AppleDesktopBackend(cfg)
        self.assertEqual(backend.data_source, "empty")
        self.assertEqual(backend.get_state_payload()["items"], [])
        self.assertFalse(hasattr(backend, "switch_to_demo_data"))

    def test_login_session_save_and_clear_round_trip(self):
        cfg = AppConfig(
            steam_id="76561198123456789",
            session_id="abcdef0123456789abcdef01",
            steam_login_secure="76561198123456789||eyJ0eXAiOiJKV1QifQ==",
            config_file=os.path.join(self.tempdir.name, "config.json"),
            listed_assets_file=self.ledger_path,
            purchase_ledger_file=os.path.join(self.tempdir.name, "purchase_ledger.json"),
        )
        backend = AppleDesktopBackend(cfg)
        ok, msg = backend.save_login_session()
        self.assertTrue(ok, msg)
        saved = PersistenceManager.load_config(cfg.config_file)
        self.assertTrue(saved.remember_login)
        self.assertTrue(saved.steam_login_secure)
        self.assertTrue(saved.login_session_saved_at)

        ok, msg = backend.clear_login_session()
        self.assertTrue(ok, msg)
        cleared = PersistenceManager.load_config(cfg.config_file)
        self.assertEqual(cleared.steam_login_secure, "")
        self.assertEqual(cleared.session_id, "")
        self.assertEqual(cleared.login_session_saved_at, "")

    def test_remember_login_false_does_not_write_cookie(self):
        cfg = AppConfig(
            steam_id="76561198123456789",
            session_id="abcdef0123456789abcdef01",
            steam_login_secure="76561198123456789||eyJ0eXAiOiJKV1QifQ==",
            config_file=os.path.join(self.tempdir.name, "config.json"),
            listed_assets_file=self.ledger_path,
            purchase_ledger_file=os.path.join(self.tempdir.name, "purchase_ledger.json"),
        )
        backend = AppleDesktopBackend(cfg)
        backend.save_config_dict({"remember_login": False})
        with open(cfg.config_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["steam_login_secure"], "")
        self.assertEqual(data["session_id"], "")
        # In-memory cookie is kept so the current session can still pull.
        self.assertTrue(backend.config.steam_login_secure)


if __name__ == "__main__":
    unittest.main()
