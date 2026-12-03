#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.6 inventory sync state + 7-day cooldown forecast regression tests."""

import datetime as dt
import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from src.apple_server import AppleDesktopBackend
from src.batch_sell_flow import BatchSellCoordinator
from src.inventory_sync_flow import InventorySyncCoordinator
from src.models import AppConfig, InventoryGroup, OrderTier, PricePoint
from src.pricing import SmartPricingEngine
from src.steam_client import SteamClient
from src.storage import ListedAssetLedger, PersistenceManager


def _history(ask1: float = 5.0):
    now = dt.datetime.utcnow()
    return [
        PricePoint(
            timestamp=now - dt.timedelta(days=day),
            price_cny=round(ask1 * 0.98, 2),
            volume=20,
        )
        for day in range(0, 14)
    ]


def _tiers(ask1: float = 5.0):
    return [
        OrderTier(ask1, 10, 10),
        OrderTier(round(ask1 * 1.05, 2), 30, 40),
        OrderTier(round(ask1 * 1.15, 2), 80, 120),
    ]


def _cooldown_group(
    qty: int = 2,
    marketable_qty: int = 0,
    ask1: float = 5.0,
    cost: float = 2.0,
):
    return InventoryGroup(
        market_hash_name="AK-47 | Cooldown Test",
        market_name_cn="冷却测试枪皮",
        app_id=730,
        context_id=2,
        is_commodity=False,
        item_type="Rifle",
        asset_ids=[f"market_{i}" for i in range(marketable_qty)],
        cooldown_asset_ids=[f"cooldown_{i}" for i in range(qty)],
        cooldown_until="2026-12-10 07:00",
        cooldown_remaining_days=7.0,
        cooldown_is_estimated=False,
        excluded_self_use=False,
        unit_buy_cost_cny=cost,
    )


class TestCooldownParsing(unittest.TestCase):
    def test_cache_expiration_iso_is_cooldown(self):
        future = (dt.datetime.utcnow() + dt.timedelta(days=3)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        desc = {
            "market_hash_name": "AK-47 | Test",
            "market_name": "AK-47 | Test",
            "type": "Rifle",
            "marketable": 0,
            "tradable": 0,
            "cache_expiration": future,
        }
        is_cd, until, days, estimated = SteamClient.parse_cooldown_info(desc)
        self.assertTrue(is_cd)
        self.assertTrue(until)
        self.assertGreater(days, 0)
        self.assertFalse(estimated)

    def test_chinese_owner_description_is_cooldown(self):
        future = dt.datetime.now() + dt.timedelta(days=4, hours=2)
        desc = {
            "market_hash_name": "AK-47 | Test",
            "market_name": "AK-47 | Test",
            "type": "Rifle",
            "marketable": 0,
            "tradable": 0,
            "owner_descriptions": [
                {
                    "type": "html",
                    "value": "将在 %s 后可交易" % future.strftime("%Y年%m月%d日 (%H:%M:%S)"),
                }
            ],
        }
        is_cd, until, days, _ = SteamClient.parse_cooldown_info(desc)
        self.assertTrue(is_cd)
        self.assertIn(str(future.year), until)
        self.assertGreater(days, 3.5)

    def test_permanent_service_medal_is_not_cooldown(self):
        desc = {
            "market_hash_name": "Service Medal",
            "market_name": "Service Medal",
            "type": "Collectible",
            "marketable": 0,
            "tradable": 0,
            "market_tradable_restriction": 7,
        }
        is_cd, _, _, _ = SteamClient.parse_cooldown_info(desc)
        self.assertFalse(is_cd)

    def test_permanent_badge_is_not_cooldown(self):
        desc = {
            "market_hash_name": "Global Offensive Badge",
            "market_name": "全球攻势徽章",
            "type": "非凡 收藏品",
            "marketable": 0,
            "tradable": 0,
            "market_tradable_restriction": 7,
        }
        is_cd, _, _, _ = SteamClient.parse_cooldown_info(desc)
        self.assertFalse(is_cd)

    def test_default_music_kit_is_not_cooldown(self):
        desc = {
            "market_hash_name": "Music Kit | Valve, CS:GO",
            "market_name": "音乐盒 | Valve，反恐精英：全球攻势",
            "type": "高级 音乐盒",
            "marketable": 0,
            "tradable": 0,
            "market_tradable_restriction": 7,
            "descriptions": [
                {"type": "html", "value": "默认的《反恐精英：全球攻势》音乐盒"}
            ],
        }
        is_cd, _, _, _ = SteamClient.parse_cooldown_info(desc)
        self.assertFalse(is_cd)

    def test_ledger_timestamp_is_used_when_description_lacks_date(self):
        desc = {
            "market_hash_name": "AK-47 | Test",
            "market_name": "AK-47 | Test",
            "type": "Rifle",
            "marketable": 0,
            "tradable": 0,
        }
        ts = time.time() - 86400
        is_cd, until, days, estimated = SteamClient.parse_cooldown_info(desc, ts)
        self.assertTrue(is_cd)
        self.assertTrue(until)
        self.assertGreater(days, 5.0)
        self.assertTrue(estimated)


class TestInventoryGroupCooldownSplit(unittest.TestCase):
    def test_inventory_splits_marketable_and_cooldown_assets(self):
        future = (dt.datetime.utcnow() + dt.timedelta(days=5)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        inventory = {
            "success": 1,
            "assets": [
                {"assetid": "m1", "classid": "100", "instanceid": "0"},
                {"assetid": "c1", "classid": "100", "instanceid": "0"},
            ],
            "descriptions": [
                {
                    "classid": "100",
                    "instanceid": "0",
                    "market_hash_name": "AK-47 | Test",
                    "market_name": "AK-47 | Test",
                    "type": "Rifle",
                    "commodity": 0,
                    "marketable": 1,
                    "tradable": 1,
                }
            ],
        }
        # The second asset has a distinct description key in real Steam data;
        # here we add a duplicate class/instance only for the first lookup, so
        # use a second class id for the cooldown item.
        inventory["assets"][1]["classid"] = "101"
        inventory["descriptions"].append(
            {
                "classid": "101",
                "instanceid": "0",
                "market_hash_name": "AK-47 | Test",
                "market_name": "AK-47 | Test",
                "type": "Rifle",
                "commodity": 0,
                "marketable": 0,
                "tradable": 0,
                "cache_expiration": future,
            }
        )
        cfg = AppConfig(steam_id="76561198123456789")
        client = SteamClient(cfg)
        with patch.object(client, "request_json", return_value=inventory):
            groups = client.fetch_inventory_groups(set(), {})
        self.assertEqual(len(groups), 1)
        group = groups[0]
        self.assertEqual(group.quantity, 2)
        self.assertEqual(group.marketable_quantity, 1)
        self.assertEqual(group.cooldown_quantity, 1)
        self.assertEqual(group.asset_ids, ["m1"])
        self.assertEqual(group.cooldown_asset_ids, ["c1"])
        self.assertTrue(group.cooldown_until)


class TestCooldownValuationAndState(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.cfg = AppConfig(
            steam_id="76561198123456789",
            steam_login_secure="76561198123456789||fake",
            config_file=os.path.join(self.tempdir.name, "config.json"),
            listed_assets_file=os.path.join(self.tempdir.name, "listed_assets.json"),
            purchase_ledger_file=os.path.join(self.tempdir.name, "purchase_ledger.json"),
            exclusion_file=os.path.join(self.tempdir.name, "excluded_items.json"),
        )

    def tearDown(self):
        self.tempdir.cleanup()

    def test_cooldown_only_group_has_forecast_but_no_active_batches(self):
        group = _cooldown_group(qty=2)
        val = SmartPricingEngine(self.cfg).evaluate_item(
            group, _tiers(), 4.5, _history(), None
        )
        self.assertEqual(val.get_active_batches("T1", True), [])
        forecast = val.get_forecast_summary()
        self.assertGreater(forecast["forecastCooldownT1Net"], 0)
        self.assertGreater(forecast["forecastCooldownT14Net"], 0)
        self.assertAlmostEqual(
            forecast["forecastCooldownT1Net"],
            round(val.t1_seller_cny * 2, 2),
            places=2,
        )

    def test_batch_plan_only_contains_marketable_asset(self):
        group = _cooldown_group(qty=1, marketable_qty=1)
        val = SmartPricingEngine(self.cfg).evaluate_item(
            group, _tiers(), 4.5, _history(), None
        )
        ledger = ListedAssetLedger(
            os.path.join(self.tempdir.name, "batch_listed.json")
        )
        coordinator = BatchSellCoordinator(object(), ledger, self.cfg)
        plan, _ = coordinator.build_plan([val], "T1", True)
        self.assertTrue(plan)
        self.assertTrue(all("cooldown_" not in aid for _, _, aid in plan))
        self.assertTrue(any(aid == "market_0" for _, _, aid in plan))

    def test_state_payload_exposes_cooldown_forecast_not_sellable(self):
        backend = AppleDesktopBackend(self.cfg)
        val = SmartPricingEngine(self.cfg).evaluate_item(
            _cooldown_group(qty=2), _tiers(), 4.5, _history(), None
        )
        backend.valuations = [val]
        backend.data_source = "real"
        item = backend.get_state_payload()["items"][0]
        self.assertEqual(item["cooldownQuantity"], 2)
        self.assertEqual(item["sellableQuantity"], 0)
        self.assertEqual(item["notSellableReason"], "trade_cooldown")
        self.assertTrue(item["tradeLocked"])
        self.assertGreater(item["forecastCooldownT1Net"], 0)
        self.assertEqual(item["batches"], [])

    def test_state_payload_reports_loading_instead_of_empty_during_sync(self):
        backend = AppleDesktopBackend(self.cfg)
        started = threading.Event()
        release = threading.Event()

        def slow_fetch(progress_cb=None, cancel_event=None, incremental=True):
            if progress_cb:
                progress_cb("fetching_market", 1, 3, "AK-47 | Test")
            started.set()
            release.wait(3.0)
            return True, "真实库存已加载"

        backend.fetch_real_inventory = slow_fetch
        try:
            result = backend.start_inventory_sync(async_mode=True)
            self.assertTrue(result.get("started"))
            self.assertTrue(started.wait(2.0))
            state = backend.get_state_payload()
            self.assertTrue(state["inventorySync"]["inProgress"])
            self.assertIn("正在", state["lastSyncMessage"])
            self.assertIn("正在", state["connectionStatus"]["steam"]["message"])
            self.assertTrue(state["autoLoginInProgress"])
        finally:
            release.set()
            deadline = time.time() + 3.0
            while backend.inventory_sync.is_running() and time.time() < deadline:
                time.sleep(0.02)
        self.assertEqual(backend.inventory_sync.snapshot()["state"], "ready")


class TestPreferenceSafety(unittest.TestCase):
    def test_legacy_tri_state_file_is_migrated_to_sellable_by_default(self):
        """v1.7: the program-generated v1.6 exclusion list must be dropped.

        Only `buy_costs` survives; unmarked weapon skins become sellable until
        the user toggles them to self-use again.
        """
        tmp = tempfile.TemporaryDirectory()
        try:
            path = os.path.join(tmp.name, "excluded_items.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "excluded": ["Glock-18 | Winterized (Field-Tested)"],
                        "included": ["AK-47 | Redline (Field-Tested)"],
                        "buy_costs": {"Glock-18 | Winterized (Field-Tested)": 0.73},
                    },
                    f,
                )
            PersistenceManager.save_user_item_prefs([], path)
            excluded, included, costs = PersistenceManager.load_tri_state_prefs(path)
            self.assertEqual(excluded, set())
            self.assertEqual(included, set())
            self.assertAlmostEqual(
                costs["Glock-18 | Winterized (Field-Tested)"], 0.73, places=2
            )
            with open(path, "r", encoding="utf-8") as f:
                migrated = json.load(f)
            self.assertEqual(migrated["schema_version"], 3)
            self.assertEqual(migrated["user_excluded_hashes"], [])
        finally:
            tmp.cleanup()

    def test_explicit_toggle_survives_restart_and_isolation(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            path = os.path.join(tmp.name, "excluded_items.json")
            PersistenceManager.set_item_self_use("M4A1-S | Chantico", True, path)
            PersistenceManager.save_buy_costs({"M4A1-S | Chantico": 12.5}, path)
            excluded, _incl, costs = PersistenceManager.load_tri_state_prefs(path)
            self.assertEqual(excluded, {"M4A1-S | Chantico"})
            self.assertAlmostEqual(costs["M4A1-S | Chantico"], 12.5, places=2)

            # Saving buy costs must never drop the self-use memory.
            PersistenceManager.save_buy_costs({"Gallery Case": 4.2}, path)
            excluded, _incl, costs = PersistenceManager.load_tri_state_prefs(path)
            self.assertEqual(excluded, {"M4A1-S | Chantico"})
            self.assertIn("Gallery Case", costs)
        finally:
            tmp.cleanup()


class TestInventorySyncCoordinator(unittest.TestCase):
    def test_single_flight_and_progress_state(self):
        class FakeBackend:
            def __init__(self):
                self.started = threading.Event()
                self.release = threading.Event()

            def sync_buff_orders(self, _):
                return None

            def fetch_real_inventory(self, progress_cb=None, cancel_event=None, incremental=True):
                if progress_cb:
                    progress_cb("fetching_market", 2, 5, "第二款")
                self.started.set()
                self.release.wait(3.0)
                return True, "完成"

        backend = FakeBackend()
        coordinator = InventorySyncCoordinator(backend)
        first = coordinator.start(async_mode=True)
        self.assertTrue(first.get("started"))
        self.assertTrue(backend.started.wait(2.0))
        snap = coordinator.snapshot()
        self.assertTrue(snap["inProgress"])
        self.assertEqual(snap["state"], "fetching_market")
        self.assertEqual(snap["totalGroups"], 5)
        self.assertEqual(snap["currentIndex"], 2)

        second = coordinator.start(async_mode=True)
        self.assertFalse(second.get("started"))
        self.assertIn("正在进行", second.get("message", ""))
        backend.release.set()
        deadline = time.time() + 3.0
        while coordinator.is_running() and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(coordinator.snapshot()["state"], "ready")


if __name__ == "__main__":
    unittest.main()
