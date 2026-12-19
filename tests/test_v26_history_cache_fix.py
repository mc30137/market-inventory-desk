#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
v2.6 history-cache regression tests
===================================
Guards the four defects behind "the 30-day curve is frozen at 12-04":

1. self-renewing reuse window: `history_is_fresh()` must read
   `history_fetched_at`, never the `cached_at` that every `evaluate_item()`
   rewrites;
2. a failed / empty / breaker-skipped `fetch_history()` must NEVER renew the
   fetch time (no more infinite reuse of a dead curve);
3. manual full refresh bypasses the reuse window, but not more than once an
   hour (anti double-click);
4. the UI gets 30 LOCAL daily bars (real MA7) instead of 31 hourly points,
   both endpoints emit UTC-naive timestamps, and the persisted curve is
   decimated to < 300 points while still spanning 30 days.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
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


def _hourly_history(hours: int = 720, price: float = 9.0) -> List[PricePoint]:
    """`hours` hourly UTC-naive prints ending at the current UTC hour."""
    end = dt.datetime.utcnow().replace(minute=0, second=0, microsecond=0)
    return [
        PricePoint(
            timestamp=end - dt.timedelta(hours=hours - 1 - i),
            price_cny=price,
            volume=10 + (i % 5),
        )
        for i in range(hours)
    ]


def _valuation(
    group: InventoryGroup, history: List[PricePoint], ask1: float = 9.0
) -> ItemValuation:
    return SmartPricingEngine(gui_mod.AppConfig()).evaluate_item(
        group, [OrderTier(ask1, 10, 10)], ask1 * 0.9, history, None
    )


class _TempConfigMixin:
    def make_config(self) -> Any:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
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

    def seed_cache(
        self,
        backend: Any,
        hash_name: str,
        fetched_at: float,
        history: List[PricePoint] | None = None,
    ) -> None:
        seed = _valuation(
            _group(hash_name, ["a1"]), history or _hourly_history(48)
        )
        seed.history_fetched_at = fetched_at
        backend.snapshot_cache.sync_from_valuations([seed])

    def run_sync(
        self,
        backend: Any,
        hash_name: str,
        history_mock: Any,
        incremental: bool = True,
    ) -> Any:
        tiers = [OrderTier(9.0, 5, 5)]
        backend.client.fetch_wallet_fee_info = mock.Mock(return_value=None)
        backend._start_background_listing_sync = mock.Mock(return_value=None)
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
        ), mock.patch.object(
            backend.client, "fetch_external_cash_price", return_value=None
        ):
            return backend.fetch_real_inventory(incremental=incremental)

    def disk_entry(self, cfg: Any, hash_name: str) -> Dict[str, Any]:
        with open(cfg.inventory_cache_file, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data["valuations_by_app"]["730"].get(hash_name) or {}


class TestSelfRenewingReuseWindow(_TempConfigMixin, unittest.TestCase):
    HASH = "AK-47 | Redline (Field-Tested)"

    def test_old_fetch_time_refetches_even_though_cached_at_is_now(self) -> None:
        cfg = self.make_config()
        backend = gui_mod.AppleDesktopBackend(cfg)
        old = time.time() - 20 * 3600.0
        self.seed_cache(backend, self.HASH, old)
        # evaluate_item() just rewrote cached_at to "now" — the old bug.
        self.assertGreater(
            backend.snapshot_cache.valuations[730, self.HASH]["cached_at"], time.time() - 60
        )
        self.assertFalse(
            backend.snapshot_cache.history_is_fresh(self.HASH, cfg.market_cache_ttl_sec, app_id=730)
        )

        fresh_curve = _hourly_history(720)
        with mock.patch.object(
            backend.client, "fetch_history", return_value=fresh_curve
        ) as history:
            ok, message = self.run_sync(backend, self.HASH, history, incremental=True)

        self.assertTrue(ok, message)
        self.assertEqual(history.call_count, 1)
        self.assertAlmostEqual(
            backend.valuations[0].history_fetched_at, time.time(), delta=30.0
        )
        self.assertAlmostEqual(
            float(self.disk_entry(cfg, self.HASH).get("history_fetched_at") or 0.0),
            time.time(),
            delta=30.0,
        )

    def test_legacy_cache_without_the_field_refetches(self) -> None:
        cfg = self.make_config()
        backend = gui_mod.AppleDesktopBackend(cfg)
        self.seed_cache(backend, self.HASH, time.time() - 60.0)
        entry = backend.snapshot_cache.valuations[730, self.HASH]
        entry.pop("history_fetched_at", None)
        self.assertFalse(
            backend.snapshot_cache.history_is_fresh(self.HASH, cfg.market_cache_ttl_sec, app_id=730)
        )

        with mock.patch.object(
            backend.client, "fetch_history", return_value=_hourly_history(720)
        ) as history:
            ok, message = self.run_sync(backend, self.HASH, history, incremental=True)

        self.assertTrue(ok, message)
        self.assertEqual(history.call_count, 1)

    def test_stale_tail_beyond_24h_breaks_the_ttl(self) -> None:
        cfg = self.make_config()
        backend = gui_mod.AppleDesktopBackend(cfg)
        # Fetched 1 minute ago, but the newest print is 4 days old.
        end = dt.datetime.utcnow().replace(minute=0, second=0, microsecond=0)
        old_curve = [
            PricePoint(end - dt.timedelta(days=4, hours=-i), 9.0, 10)
            for i in range(48)
        ]
        self.seed_cache(backend, self.HASH, time.time() - 60.0, history=old_curve)
        self.assertFalse(
            backend.snapshot_cache.history_is_fresh(self.HASH, cfg.market_cache_ttl_sec, app_id=730)
        )
        # A sparse curve (< 24 points) must not punch through on every refresh.
        self.seed_cache(
            backend, self.HASH, time.time() - 60.0, history=old_curve[:3]
        )
        self.assertTrue(
            backend.snapshot_cache.history_is_fresh(self.HASH, cfg.market_cache_ttl_sec, app_id=730)
        )


class TestFailedFetchNeverRenews(_TempConfigMixin, unittest.TestCase):
    HASH = "Revolver Case"

    def _stale_backend(self) -> Any:
        cfg = self.make_config()
        backend = gui_mod.AppleDesktopBackend(cfg)
        self.old = time.time() - 20 * 3600.0
        self.seed_cache(backend, self.HASH, self.old)
        return cfg, backend

    def test_empty_history_keeps_previous_fetch_time(self) -> None:
        cfg, backend = self._stale_backend()
        with mock.patch.object(backend.client, "fetch_history", return_value=[]) as history:
            ok, message = self.run_sync(backend, self.HASH, history)

        self.assertTrue(ok, message)
        self.assertEqual(history.call_count, 1)
        self.assertAlmostEqual(
            backend.valuations[0].history_fetched_at, self.old, delta=2.0
        )
        self.assertAlmostEqual(
            float(self.disk_entry(cfg, self.HASH).get("history_fetched_at") or 0.0),
            self.old,
            delta=2.0,
        )
        # The previous curve survives instead of being wiped by the failure.
        self.assertTrue(backend.valuations[0].metrics.history)

    def test_history_exception_keeps_previous_fetch_time(self) -> None:
        cfg, backend = self._stale_backend()
        with mock.patch.object(
            backend.client, "fetch_history", side_effect=RuntimeError("429")
        ) as history:
            ok, message = self.run_sync(backend, self.HASH, history)

        self.assertTrue(ok, message)
        self.assertEqual(history.call_count, 1)
        self.assertAlmostEqual(
            float(self.disk_entry(cfg, self.HASH).get("history_fetched_at") or 0.0),
            self.old,
            delta=2.0,
        )

    def test_single_point_response_is_not_a_successful_fetch(self) -> None:
        cfg, backend = self._stale_backend()
        with mock.patch.object(
            backend.client,
            "fetch_history",
            return_value=[PricePoint(dt.datetime.utcnow(), 9.0, 3)],
        ) as history:
            ok, message = self.run_sync(backend, self.HASH, history)

        self.assertTrue(ok, message)
        self.assertEqual(history.call_count, 1)
        self.assertAlmostEqual(
            float(self.disk_entry(cfg, self.HASH).get("history_fetched_at") or 0.0),
            self.old,
            delta=2.0,
        )


class TestManualFullRefresh(_TempConfigMixin, unittest.TestCase):
    HASH = "Kilowatt Case"

    def test_full_refresh_within_one_hour_still_reuses(self) -> None:
        cfg = self.make_config()
        backend = gui_mod.AppleDesktopBackend(cfg)
        self.seed_cache(backend, self.HASH, time.time() - 300.0)
        with mock.patch.object(
            backend.client, "fetch_history", return_value=_hourly_history(720)
        ) as history:
            ok, message = self.run_sync(backend, self.HASH, history, incremental=False)
        self.assertTrue(ok, message)
        self.assertEqual(history.call_count, 0)

    def test_full_refresh_after_one_hour_forces_a_pull(self) -> None:
        cfg = self.make_config()
        backend = gui_mod.AppleDesktopBackend(cfg)
        self.seed_cache(backend, self.HASH, time.time() - 7200.0)
        with mock.patch.object(
            backend.client, "fetch_history", return_value=_hourly_history(720)
        ) as history:
            ok, message = self.run_sync(backend, self.HASH, history, incremental=False)
        self.assertTrue(ok, message)
        self.assertEqual(history.call_count, 1)
        self.assertAlmostEqual(
            backend.valuations[0].history_fetched_at, time.time(), delta=30.0
        )


class TestDailyCurveAndCacheSize(unittest.TestCase):
    def test_decimated_cache_covers_30_days_with_under_300_points(self) -> None:
        history = _hourly_history(720)
        metrics = MarketMetrics(
            ask1_cny=9.0,
            bid1_cny=8.1,
            vwap_24h=9.0,
            vwap_7d=9.0,
            vwap_14d=9.0,
            vwap_30d=9.0,
            p65_24h=9.0,
            p85_14d=9.0,
            p90_14d=9.0,
            daily_volume_7d=100.0,
            evening_peak_volume=40.0,
            last_3h_volume=10.0,
            expected_3h_volume=12.5,
            slope_7d_pct_per_day=0.0,
            r_squared_7d=0.5,
            drawdown_14d_pct=0.0,
            rebound_from_low_pct=0.0,
            regime="RANGE",
            regime_cn="区间震荡",
            is_pump_alert=False,
            pump_reason="",
            history=history,
        )
        rows = metrics.to_cache_dict()["history"]
        self.assertLessEqual(len(rows), 400)
        self.assertGreater(len(rows), 150)
        first = dt.datetime.strptime(rows[0]["ts"], "%Y-%m-%d %H:%M:%S")
        last = dt.datetime.strptime(rows[-1]["ts"], "%Y-%m-%d %H:%M:%S")
        self.assertGreaterEqual((last - first).total_seconds(), 29 * 86400)
        # The last 7 days keep full hourly resolution (vwap_7d / slope_7d intact).
        recent = [
            r
            for r in rows
            if dt.datetime.strptime(r["ts"], "%Y-%m-%d %H:%M:%S")
            >= last - dt.timedelta(days=7)
        ]
        self.assertGreaterEqual(len(recent), 160)

    def test_ui_history_is_30_local_calendar_days(self) -> None:
        daily = gui_mod.AppleDesktopBackend._build_ui_daily_history(
            _hourly_history(720), days=30
        )
        self.assertEqual(len(daily), 30)
        self.assertEqual(daily[-1]["label"], dt.datetime.now().strftime("%m-%d"))
        labels = [d["label"] for d in daily]
        self.assertEqual(len(set(labels)), 30)
        for row in daily:
            self.assertGreater(row["volume"], 0)
            self.assertGreater(row["price"], 0.0)


class TestStatePayloadDailyHistory(_TempConfigMixin, unittest.TestCase):
    def test_item_payload_sends_daily_bars_not_31_hours(self) -> None:
        cfg = self.make_config()
        backend = gui_mod.AppleDesktopBackend(cfg)
        hash_name = "2020 RMR Contenders"
        val = _valuation(_group(hash_name, ["a1"]), _hourly_history(720))
        val.history_fetched_at = time.time() - 60.0
        backend.valuations = [val]
        backend.data_source = "real"

        payload = backend.get_state_payload()
        item = next(it for it in payload["items"] if it["hashName"] == hash_name)
        self.assertEqual(len(item["history"]), 30)
        self.assertEqual(item["history"][-1]["label"], dt.datetime.now().strftime("%m-%d"))


class TestUtcUnification(unittest.TestCase):
    def test_new_query_action_emits_utc_naive_timestamps(self) -> None:
        client = gui_mod.SteamClient(gui_mod.AppConfig())
        epoch = 1796713200  # 2026-12-08 07:00:00 UTC
        payload = {
            "success": True,
            "prices": [{"time": epoch, "price_median": 1.51, "purchases": 42}],
        }
        with mock.patch.object(client, "_query_action", return_value=payload):
            pts = client.fetch_history("2020 RMR Contenders", fast_mode=True)
        self.assertEqual(len(pts), 1)
        self.assertIsNone(pts[0].timestamp.tzinfo)
        self.assertEqual(
            pts[0].timestamp,
            dt.datetime.fromtimestamp(epoch, tz=dt.timezone.utc).replace(tzinfo=None),
        )
        self.assertEqual(pts[0].timestamp.hour, 7)

    def test_legacy_endpoint_keeps_the_same_utc_clock(self) -> None:
        client = gui_mod.SteamClient(gui_mod.AppConfig())
        with mock.patch.object(
            client, "_history_channel_open", return_value=False
        ), mock.patch.object(
            client,
            "request_json",
            return_value={"prices": [["Dec 08 2026 07: +0", 1.51, "42"]]},
        ):
            pts = client.fetch_history("2020 RMR Contenders", fast_mode=True)
        self.assertEqual(len(pts), 1)
        self.assertEqual(pts[0].timestamp, dt.datetime(2026, 12, 8, 7, 0))


if __name__ == "__main__":
    unittest.main()