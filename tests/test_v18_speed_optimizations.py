#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
v1.8 TurboSync speed-regression tests
=====================================
1. `QueryPriceHistory` gets its own session breaker (first item probes, the
   rest jump straight to the legacy endpoint);
2. an incremental re-price reuses the cached 6h history curve;
3. self-use items skip the slow 30-day history pull;
4. `upsert_valuation()` persists each item immediately without wiping others;
5. the adaptive burst window / external-domain bypass / write spacing;
6. startup auto-pull no longer blocks on the old 0.8s + 1.2s sleeps.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
import threading
import time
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
from src.storage import InventorySnapshotCache


def _group(hash_name: str, assets: List[str], excluded: bool = False) -> InventoryGroup:
    return InventoryGroup(
        market_hash_name=hash_name,
        market_name_cn=hash_name,
        app_id=730,
        context_id=2,
        is_commodity=False,
        item_type="武器皮肤",
        asset_ids=list(assets),
        excluded_self_use=excluded,
    )


def _valuation(group: InventoryGroup, ask1: float = 9.0) -> ItemValuation:
    now_utc = dt.datetime.now(dt.timezone.utc).replace(
        tzinfo=None, minute=0, second=0, microsecond=0
    )
    history = [
        PricePoint(now_utc - dt.timedelta(days=1), ask1, 50),
        PricePoint(now_utc, ask1, 60),
    ]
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
        history=history,
    )
    return SmartPricingEngine(gui_mod.AppConfig()).evaluate_item(
        group, [OrderTier(ask1, 10, 10)], ask1 * 0.9, history, None
    )


class _TempConfigMixin:
    def make_config(self) -> Any:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        # v2.5 background workers write inventory_cache.json after returning;
        # join them before the temp dir cleanup (cleanups run LIFO).
        self.addCleanup(gui_mod.AppleDesktopBackend.join_background_workers, 3.0)
        return gui_mod.AppConfig(
            steam_id="76561198123456789",
            session_id="abcdef0123456789abcdef01",
            steam_login_secure="76561198123456789||fake",
            config_file=os.path.join(self._tmp.name, "config.json"),
            exclusion_file=os.path.join(self._tmp.name, "excluded_items.json"),
            listed_assets_file=os.path.join(self._tmp.name, "listed_assets.json"),
            purchase_ledger_file=os.path.join(self._tmp.name, "purchase_ledger.json"),
            inventory_cache_file=os.path.join(self._tmp.name, "inventory_cache.json"),
        )


class TestHistoryBreaker(unittest.TestCase):
    def test_query_price_history_breaker_skips_new_api_after_first_failure(self) -> None:
        client = gui_mod.SteamClient(gui_mod.AppConfig())
        with mock.patch.object(
            client, "_query_action", side_effect=RuntimeError("timeout")
        ) as query_action, mock.patch.object(
            client, "request_json", return_value={"prices": []}
        ):
            self.assertEqual(client.fetch_history("AK-47 | Redline", fast_mode=True), [])
            self.assertFalse(client._history_channel_open())
            self.assertEqual(client.fetch_history("Kilowatt Case", fast_mode=True), [])

        # The unreachable new API is only probed once for the whole session.
        self.assertEqual(query_action.call_count, 1)


class TestHistoryReuse(_TempConfigMixin, unittest.TestCase):
    def test_incremental_reprice_reuses_cached_history(self) -> None:
        hash_name = "AK-47 | Redline (Field-Tested)"
        cfg = self.make_config()
        backend = gui_mod.AppleDesktopBackend(cfg)
        backend.client.fetch_wallet_fee_info = mock.Mock(return_value=None)
        backend._start_background_listing_sync = mock.Mock(return_value=None)
        # v2.6: curve freshness is tracked by `history_fetched_at`, NOT by
        # `cached_at` (which every evaluate_item() rewrites).
        fetched_at = time.time() - 3600.0
        seed = _valuation(_group(hash_name, ["a1"]))
        seed.history_fetched_at = fetched_at
        backend.snapshot_cache.sync_from_valuations([seed])

        tiers = [OrderTier(9.0, 5, 5)]
        # Simulate a forced re-price while the cache still holds fresh history.
        with mock.patch.object(
            backend.client,
            "fetch_inventory_groups",
            return_value=[_group(hash_name, ["a1"])],
        ), mock.patch.object(
            backend.snapshot_cache,
            "compute_diff",
            return_value={
                "addedCount": 0,
                "removedCount": 0,
                "unfrozenCount": 0,
                "reusedHashCount": 0,
                "totalHashCount": 1,
                "firstRun": False,
                "newItemKeys": [(730, hash_name)],
            },
        ), mock.patch.object(
            backend.client, "fetch_orderbook", return_value=(tiers, 8.5)
        ) as orderbook, mock.patch.object(
            backend.client, "fetch_history"
        ) as history, mock.patch.object(
            backend.client, "fetch_external_cash_price", return_value=None
        ):
            ok, message = backend.fetch_real_inventory(incremental=True)

        self.assertTrue(ok, message)
        self.assertEqual(orderbook.call_count, 1)
        self.assertEqual(history.call_count, 0)
        self.assertTrue(backend.valuations[0].metrics.history)
        # The re-price must NOT drag the curve's fetch time along with cached_at.
        self.assertAlmostEqual(
            backend.valuations[0].history_fetched_at, fetched_at, delta=2.0
        )
        self.assertAlmostEqual(
            backend.snapshot_cache.history_fetched_at(hash_name, app_id=730), fetched_at, delta=2.0
        )

    def test_self_use_items_skip_the_30_day_history_pull(self) -> None:
        cfg = self.make_config()
        backend = gui_mod.AppleDesktopBackend(cfg)
        backend._start_background_listing_sync = mock.Mock(return_value=None)
        group = _group("★ Karambit | Fade (Factory New)", ["k1"], excluded=True)
        tiers = [OrderTier(9000.0, 2, 2)]

        with mock.patch.object(
            backend.client, "fetch_inventory_groups", return_value=[group]
        ), mock.patch.object(
            backend.client, "fetch_orderbook", return_value=(tiers, 8500.0)
        ), mock.patch.object(
            backend.client, "fetch_history", side_effect=AssertionError("no history")
        ) as history, mock.patch.object(
            backend.client, "fetch_external_cash_price", return_value=None
        ):
            ok, message = backend.fetch_real_inventory(incremental=True)

        self.assertTrue(ok, message)
        self.assertEqual(history.call_count, 0)
        self.assertTrue(backend.valuations[0].group.excluded_self_use)
        self.assertGreater(backend.valuations[0].t1_buyer_cny, 0)


class TestPerItemPersistence(_TempConfigMixin, unittest.TestCase):
    def test_empty_or_single_point_cannot_renew_history(self):
        cfg = self.make_config()
        cache = InventorySnapshotCache(cfg.inventory_cache_file, cfg.steam_id)
        group = _group("Incomplete", ["asset"])
        for count in (0, 1):
            with self.subTest(count=count):
                quote = _valuation(group)
                quote.metrics.history = quote.metrics.history[:count]
                quote.history_fetched_at = time.time()
                cache.sync_from_valuations([quote])
                self.assertEqual(cache.history_fetched_at("Incomplete", app_id=730), 0)
                cache.valuations[730, "Incomplete"]["history_fetched_at"] = time.time()
                self.assertFalse(cache.history_is_fresh("Incomplete", 600, app_id=730))

    def test_quote_refresh_cannot_replace_a_newer_history_with_missing_or_old_points(self):
        cfg = self.make_config()
        cache = InventorySnapshotCache(cfg.inventory_cache_file, cfg.steam_id)
        group = _group("History", ["asset"])
        seed = _valuation(group)
        seed.history_fetched_at = 200
        cache.sync_from_valuations([seed])
        expected = cache.get_valuation_copy("History", app_id=730)["metrics"]["history"]
        self.assertGreaterEqual(len(expected), 2)
        quote = _valuation(group, ask1=12)
        quote.metrics.history = []
        cache.upsert_valuation(quote)
        quote.history_fetched_at = 100
        cache.sync_from_valuations([quote])
        row = InventorySnapshotCache(cfg.inventory_cache_file, cfg.steam_id).get_valuation_copy(
            "History", app_id=730)
        self.assertEqual(row["history_fetched_at"], 200)
        self.assertEqual(row["metrics"]["history"], expected)
        self.assertEqual(row["metrics"]["ask1_cny"], 12)

    def test_same_name_in_two_games_keeps_quotes_assets_and_curves_after_restart(self):
        cfg = self.make_config()
        cache = InventorySnapshotCache(cfg.inventory_cache_file, cfg.steam_id)
        c = _group("Same name", ["asset-in-both-games"])
        d = _group("Same name", ["asset-in-both-games", "Dota extra"])
        d.app_id = 570
        first, second = _valuation(c), _valuation(d)
        first.metrics.ask1_cny = 10
        second.metrics.ask1_cny = 100
        cache.sync_from_valuations([first, second])

        # Updating the CS2 row must not drop the same asset ID or name in Dota.
        c.asset_ids = ["new CS2 asset"]
        cache.upsert_valuation(first)
        reloaded = InventorySnapshotCache(cfg.inventory_cache_file, cfg.steam_id)
        self.assertEqual({v.group.app_id: v.metrics.ask1_cny for v in reloaded.snapshot_valuations()},
                         {730: 10, 570: 100})
        self.assertEqual({k for k in reloaded.asset_index},
                         {(730, "new CS2 asset"), (570, "asset-in-both-games"), (570, "Dota extra")})
        self.assertEqual(reloaded.compute_diff([c, d])["addedCount"], 0)

        now = dt.datetime.utcnow()
        curve = [PricePoint(now - dt.timedelta(hours=1), 9, 10), PricePoint(now, 10, 10)]
        self.assertTrue(reloaded.record_history("Same name", curve, app_id=730))
        restart = InventorySnapshotCache(cfg.inventory_cache_file, cfg.steam_id)
        self.assertEqual(restart.history_fetched_at("Same name", app_id=570), 0.0)
        self.assertGreater(restart.history_fetched_at("Same name", app_id=730), 0.0)

    def test_legacy_cache_only_restores_valid_explicit_game(self):
        cfg = self.make_config()
        cache = InventorySnapshotCache(cfg.inventory_cache_file, cfg.steam_id)
        d = _group("Same name", ["dota"])
        d.app_id = 570
        cache.sync_from_valuations([_valuation(d)])
        valid = cache.get_valuation_copy("Same name", app_id=570)
        unknown = dict(valid)
        unknown.pop("app_id")
        invalid = dict(valid, app_id=True)
        legacy = {"schema_version": 1, "steam_id": cfg.steam_id,
                  "valuations_by_hash": {"Same name": valid, "missing app": unknown,
                                         "invalid app": invalid}}
        with open(cfg.inventory_cache_file, "w", encoding="utf-8") as handle:
            json.dump(legacy, handle)
        reloaded = InventorySnapshotCache(cfg.inventory_cache_file, cfg.steam_id)
        c = _group("Same name", ["cs2"])
        self.assertEqual([v.group.app_id for v in reloaded.restore_valuations([c, d])], [570])
        self.assertEqual(reloaded.compute_diff([c, d])["newItemKeys"], [(730, "Same name")])
        self.assertEqual(list(reloaded.valuations), [(570, "Same name")])
        self.assertFalse(InventorySnapshotCache(cfg.inventory_cache_file, "other-fixture").has_snapshot())

    def test_upsert_valuation_keeps_previous_items_and_writes_immediately(self) -> None:
        cfg = self.make_config()
        cache = InventorySnapshotCache(cfg.inventory_cache_file, cfg.steam_id)
        first = _valuation(_group("Gallery Case", ["g1"]))
        cache.sync_from_valuations([first])

        second = _valuation(_group("Kilowatt Case", ["k1", "k2"]))
        cache.upsert_valuation(second)

        reloaded = InventorySnapshotCache(cfg.inventory_cache_file, cfg.steam_id)
        self.assertEqual(
            set(reloaded.valuations), {(730, "Gallery Case"), (730, "Kilowatt Case")}
        )
        self.assertEqual(reloaded.asset_index[730, "k2"]["hash_name"], "Kilowatt Case")
        with open(cfg.inventory_cache_file, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f)["schema_version"], cache.SCHEMA_VERSION)


class TestAdaptiveThrottle(unittest.TestCase):
    def test_burst_sustain_window_and_external_bypass(self) -> None:
        client = gui_mod.SteamClient(gui_mod.AppConfig())
        captured: List[tuple] = []

        def fake_uniform(lo: float, hi: float) -> float:
            captured.append((round(lo, 2), round(hi, 2)))
            return (lo + hi) / 2.0

        with mock.patch("time.sleep"), mock.patch(
            "src.steam_client.random.uniform", side_effect=fake_uniform
        ):
            for _ in range(9):
                client._throttle(url="https://steamcommunity.com/market/priceoverview/")
            client._throttle(write=True, url="https://steamcommunity.com/market/sellitem/")
            before = len(captured)
            client._throttle(url="https://open.steamdt.com/open/cs2/v1/price/single")

        self.assertEqual(captured[0], (0.35, 0.5))
        self.assertEqual(captured[7], (0.35, 0.5))
        self.assertEqual(captured[8], (0.65, 0.95))
        self.assertEqual(captured[9], (1.5, 2.2))
        # External open-platform calls are not routed through the Steam bucket.
        self.assertEqual(len(captured), before)


class TestStartupNoBlockingSleep(_TempConfigMixin, unittest.TestCase):
    def test_startup_uses_saved_session_without_two_second_sleep(self) -> None:
        cfg = self.make_config()
        cfg.buff_session = "buff-cookie"
        backend = gui_mod.AppleDesktopBackend(cfg)
        started = threading.Event()
        sleeps: List[float] = []

        def fake_sleep(sec: float) -> None:
            sleeps.append(float(sec))

        with mock.patch("time.sleep", side_effect=fake_sleep), mock.patch.object(
            backend,
            "start_inventory_sync",
            side_effect=lambda **kwargs: started.set(),
        ) as start_sync:
            backend.start_startup_auto_pull_if_ready()
            self.assertTrue(started.wait(2.0), "startup sync did not start")

        self.assertEqual(start_sync.call_count, 1)
        self.assertEqual(start_sync.call_args.kwargs.get("incremental"), True)
        self.assertTrue(all(s < 0.5 for s in sleeps), sleeps)


if __name__ == "__main__":
    unittest.main(verbosity=2)
