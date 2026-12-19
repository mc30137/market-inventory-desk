#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
v1.7 `IncrementalDiff & RememberedSelfUse` unit tests
=====================================================
Covers:
  1. unmarked weapons are sellable; only explicit toggles are remembered;
  2. legacy v1 exclusion files are migrated to schema v2 (auto-forced list dropped);
  3. startup mounts `inventory_cache.json` with zero network calls;
  4. a sold asset is removed from the diff without any market request;
  5. newly bought (BUFF) items are the only ones re-priced;
  6. a cooldown asset unfreezes on the incremental diff with zero requests;
  7. `/market/orderbook` trips a session breaker and falls back instantly.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
import unittest
from typing import Any, Dict, List
from unittest import mock

import steam_autolister_gui as gui_mod
from src.models import (
    InventoryGroup,
    ItemValuation,
    MarketMetrics,
    OrderTier,
    PricePoint,
)
from src.pricing import SmartPricingEngine
from src.storage import InventorySnapshotCache, PersistenceManager


def _inventory_payload(hash_name: str, asset_ids: List[str], marketable: int = 1) -> Dict[str, Any]:
    return {
        "success": True,
        "descriptions": [
            {
                "classid": "c1",
                "instanceid": "0",
                "market_hash_name": hash_name,
                "market_name": hash_name,
                "commodity": 0,
                "marketable": marketable,
                "type": "武器皮肤",
            }
        ],
        "assets": [
            {"assetid": aid, "classid": "c1", "instanceid": "0"}
            for aid in asset_ids
        ],
    }


def _group(hash_name: str, assets: List[str], cooldown: List[str] = None) -> InventoryGroup:
    return InventoryGroup(
        market_hash_name=hash_name,
        market_name_cn=hash_name,
        app_id=730,
        context_id=2,
        is_commodity=False,
        item_type="武器皮肤",
        asset_ids=list(assets),
        cooldown_asset_ids=list(cooldown or []),
    )


def _valuation(group: InventoryGroup, ask1: float = 9.0) -> ItemValuation:
    metrics = MarketMetrics(
        ask1_cny=ask1,
        bid1_cny=ask1 * 0.9,
        vwap_24h=ask1,
        vwap_7d=ask1,
        vwap_14d=ask1,
        vwap_30d=ask1,
        p65_24h=ask1,
        p85_14d=ask1 * 1.1,
        p90_14d=ask1 * 1.15,
        daily_volume_7d=100.0,
        evening_peak_volume=40.0,
        last_3h_volume=10.0,
        expected_3h_volume=12.5,
        slope_7d_pct_per_day=0.01,
        r_squared_7d=0.6,
        drawdown_14d_pct=0.0,
        rebound_from_low_pct=0.0,
        regime="RANGE",
        regime_cn="区间震荡",
        is_pump_alert=False,
        pump_reason="",
        history=[
            PricePoint(dt.datetime(2026, 12, 1, 20, 0), ask1, 50),
            PricePoint(dt.datetime(2026, 12, 2, 20, 0), ask1, 60),
        ],
    )
    return SmartPricingEngine(gui_mod.AppConfig()).evaluate_item(
        group, [OrderTier(ask1, 10, 10)], ask1 * 0.9, metrics.history, None
    )


class _TempConfigMixin:
    def make_config(self, steam_id: str = "76561198123456789") -> Any:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        # v2.5 background workers write inventory_cache.json after returning;
        # join them before the temp dir cleanup (cleanups run LIFO).
        self.addCleanup(gui_mod.AppleDesktopBackend.join_background_workers, 3.0)
        cfg = gui_mod.AppConfig(
            steam_id=steam_id,
            session_id="abcdef0123456789abcdef01",
            steam_login_secure=f"{steam_id}||fake",
            config_file=os.path.join(self._tmp.name, "config.json"),
            exclusion_file=os.path.join(self._tmp.name, "excluded_items.json"),
            listed_assets_file=os.path.join(self._tmp.name, "listed_assets.json"),
            purchase_ledger_file=os.path.join(self._tmp.name, "purchase_ledger.json"),
            inventory_cache_file=os.path.join(self._tmp.name, "inventory_cache.json"),
        )
        return cfg


class TestSelfUseMemory(_TempConfigMixin, unittest.TestCase):
    def test_unmarked_weapons_default_to_sellable_and_marked_self_use_persists(self) -> None:
        cfg = self.make_config()
        client = gui_mod.SteamClient(cfg)
        payload = _inventory_payload("AK-47 | Redline (Field-Tested)", ["a1", "a2"])

        with mock.patch.object(client, "request_json", return_value=payload):
            groups = client.fetch_inventory_groups(set(), {})
        self.assertEqual(len(groups), 1)
        self.assertFalse(groups[0].excluded_self_use)

        PersistenceManager.set_item_self_use(
            "AK-47 | Redline (Field-Tested)", True, cfg.exclusion_file
        )
        excluded, _incl, _costs = PersistenceManager.load_tri_state_prefs(
            cfg.exclusion_file
        )
        with mock.patch.object(client, "request_json", return_value=payload):
            groups = client.fetch_inventory_groups(excluded, {})
        self.assertTrue(groups[0].excluded_self_use)

        # The legacy rule is still available for opt-in users.
        cfg.default_unmarked_weapons_to_self_use = True
        client2 = gui_mod.SteamClient(cfg)
        with mock.patch.object(client2, "request_json", return_value=payload):
            groups = client2.fetch_inventory_groups(set(), {})
        self.assertTrue(groups[0].excluded_self_use)

    def test_schema_v1_to_v2_migration_clears_auto_forced_exclusions(self) -> None:
        cfg = self.make_config()
        with open(cfg.exclusion_file, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "excluded": ["AK-47 | Vulcan (Factory New)", "★ Karambit | Fade"],
                    "included": ["Gallery Case"],
                    "buy_costs": {"AK-47 | Vulcan (Factory New)": 123.45},
                },
                f,
            )
        excluded, included, costs = PersistenceManager.load_tri_state_prefs(
            cfg.exclusion_file
        )
        self.assertEqual(excluded, set())
        self.assertEqual(included, set())
        self.assertAlmostEqual(costs["AK-47 | Vulcan (Factory New)"], 123.45, places=2)
        with open(cfg.exclusion_file, "r", encoding="utf-8") as f:
            migrated = json.load(f)
        self.assertEqual(migrated["schema_version"], 3)
        self.assertEqual(migrated["user_excluded_hashes"], [])


class TestIncrementalSync(_TempConfigMixin, unittest.TestCase):
    def _backend_with_snapshot(self, valuations: List[ItemValuation]):
        cfg = self.make_config()
        backend = gui_mod.AppleDesktopBackend(cfg)
        backend.snapshot_cache.sync_from_valuations(valuations)
        # Simulate a fresh process that mounts the snapshot at startup.
        backend = gui_mod.AppleDesktopBackend(cfg)
        backend.client.fetch_wallet_fee_info = mock.Mock(return_value=None)
        backend._start_background_listing_sync = mock.Mock(return_value=None)
        return cfg, backend

    def test_startup_loads_inventory_snapshot_cache_instantly(self) -> None:
        group = _group("AK-47 | Redline (Field-Tested)", ["a1", "a2"])
        cfg, backend = self._backend_with_snapshot([_valuation(group)])

        self.assertEqual(backend.data_source, "cache")
        self.assertEqual(len(backend.valuations), 1)
        stored = backend.get_state_payload()["items"][0]
        self.assertEqual(stored["marketableQuantity"], 2)
        self.assertIn("已加载本地快照", backend.last_sync_message)

        # Mounting must not touch the network.
        with mock.patch.object(
            backend.client, "request_json", side_effect=AssertionError("network!")
        ):
            state = backend.get_state_payload()
        self.assertEqual(len(state["items"]), 1)

    def test_incremental_diff_removes_sold_assets_with_zero_market_requests(self) -> None:
        hash_name = "AK-47 | Redline (Field-Tested)"
        _, backend = self._backend_with_snapshot(
            [_valuation(_group(hash_name, ["a1", "a2"]))]
        )
        remaining = _group(hash_name, ["a2"])

        with mock.patch.object(
            backend.client, "fetch_inventory_groups", return_value=[remaining]
        ), mock.patch.object(
            backend.client,
            "fetch_orderbook",
            side_effect=AssertionError("orderbook must not be called"),
        ), mock.patch.object(
            backend.client,
            "fetch_price_overview",
            side_effect=AssertionError("priceoverview must not be called"),
        ), mock.patch.object(
            backend, "reconcile_listed_assets", return_value={}
        ):
            ok, message = backend.fetch_real_inventory(incremental=True)

        self.assertTrue(ok, message)
        self.assertEqual(backend.valuations[0].group.asset_ids, ["a2"])
        self.assertEqual(backend.last_diff["removedCount"], 1)
        self.assertIn("背包减少 1 件", message)

        reloaded = InventorySnapshotCache(
            backend.config.inventory_cache_file, backend.config.steam_id
        )
        self.assertEqual(list(reloaded.asset_index), [(730, "a2")])

    def test_incremental_diff_only_fetches_market_for_newly_bought_buff_items(self) -> None:
        old_hash = "AK-47 | Redline (Field-Tested)"
        new_hash = "Kilowatt Case"
        _, backend = self._backend_with_snapshot([_valuation(_group(old_hash, ["a1"]))])
        new_group = _group(new_hash, ["n1"])

        tiers = [OrderTier(7.50, 5, 5)]
        hist = [PricePoint(dt.datetime(2026, 12, 2, 20, 0), 7.4, 100)]
        with mock.patch.object(
            backend.client,
            "fetch_inventory_groups",
            return_value=[_group(old_hash, ["a1"]), new_group],
        ), mock.patch.object(
            backend.client, "fetch_orderbook", return_value=(tiers, 7.35)
        ) as orderbook, mock.patch.object(
            backend.client, "fetch_history", return_value=hist
        ) as history, mock.patch.object(
            backend.client, "fetch_external_cash_price", return_value=None
        ), mock.patch.object(
            backend, "reconcile_listed_assets", return_value={}
        ):
            ok, message = backend.fetch_real_inventory(incremental=True)

        self.assertTrue(ok, message)
        self.assertEqual(orderbook.call_count, 1)
        self.assertEqual(orderbook.call_args[0][0], new_hash)
        self.assertEqual(history.call_count, 1)  # never twice for one item
        self.assertEqual(len(backend.valuations), 2)
        self.assertIn("新增 1 件", message)

    def test_cooldown_asset_unfreezes_automatically_on_incremental_diff(self) -> None:
        hash_name = "Glock-18 | Winterized (Field-Tested)"
        frozen = _group(hash_name, [], cooldown=["c1"])
        valuation = _valuation(frozen)
        _, backend = self._backend_with_snapshot([valuation])

        # Steam now reports the same asset as marketable (7-day cooldown ended).
        thawed = _group(hash_name, ["c1"])
        with mock.patch.object(
            backend.client, "fetch_inventory_groups", return_value=[thawed]
        ), mock.patch.object(
            backend.client,
            "fetch_orderbook",
            side_effect=AssertionError("cached price must be reused"),
        ), mock.patch.object(
            backend.client,
            "fetch_price_overview",
            side_effect=AssertionError("cached price must be reused"),
        ), mock.patch.object(
            backend, "reconcile_listed_assets", return_value={}
        ):
            ok, message = backend.fetch_real_inventory(incremental=True)

        self.assertTrue(ok, message)
        self.assertEqual(backend.valuations[0].group.marketable_quantity, 1)
        self.assertEqual(backend.valuations[0].group.cooldown_quantity, 0)
        self.assertEqual(backend.last_diff["unfrozenCount"], 1)
        self.assertIn("冷却解冻", message)


class TestOrderbookBreaker(unittest.TestCase):
    def test_query_action_circuit_breaker_fast_fallback_to_price_overview(self) -> None:
        client = gui_mod.SteamClient(gui_mod.AppConfig())
        with mock.patch.object(
            client, "_query_action", side_effect=RuntimeError("timeout")
        ) as query:
            with self.assertRaises(RuntimeError):
                client.fetch_orderbook("AK-47 | Redline (Field-Tested)", fast_mode=True)
            self.assertFalse(client._query_action_available)
            with self.assertRaises(RuntimeError) as ctx:
                client.fetch_orderbook("Kilowatt Case", fast_mode=True)
        self.assertEqual(query.call_count, 1)
        self.assertIn("熔断", str(ctx.exception))

        client.reset_market_channel_state()
        self.assertTrue(client._orderbook_channel_open())


if __name__ == "__main__":
    unittest.main(verbosity=2)
