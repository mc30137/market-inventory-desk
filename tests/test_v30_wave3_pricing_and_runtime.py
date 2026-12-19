#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v3.0 Wave 3 offline tests: pricing math, 14d history decimation,
multi-game inventory/breaker safety, BUFF clipboard dedupe, CDP/start-menu
hardening, windowed self-test log, and packaging checks.

All tests are offline and use temporary directories for persistence.
"""

from __future__ import annotations

import datetime as dt
import io
import math
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import build_exe  # noqa: E402
import steam_autolister_gui as gui_mod  # noqa: E402
from src import cdp_auto_auth, start_menu as sm  # noqa: E402
from src.apple_server import AppleDesktopBackend  # noqa: E402
from src.buff_sync import PurchaseLedger, PurchaseOrderRecord  # noqa: E402
from src.inventory_sync_flow import InventorySyncCoordinator  # noqa: E402
from src.models import (  # noqa: E402
    AppConfig,
    InventoryGroup,
    OrderTier,
    PricePoint,
    SteamFeeCalculator,
    decimate_history_for_cache,
    weighted_median_price,
)
from src.pricing import SmartPricingEngine  # noqa: E402
from src.steam_client import SteamClient  # noqa: E402


def _temp_config(tmp: str, **overrides) -> AppConfig:
    cfg = AppConfig(
        steam_id="76561202255232512",
        session_id="0123456789abcdef01234567",
        steam_login_secure="76561202255232512||fake.jwt.sig",
        config_file=os.path.join(tmp, "config.json"),
        exclusion_file=os.path.join(tmp, "excluded_items.json"),
        cache_file=os.path.join(tmp, "item_nameid_cache.json"),
        inventory_cache_file=os.path.join(tmp, "inventory_cache.json"),
        listed_assets_file=os.path.join(tmp, "listed_assets.json"),
        purchase_ledger_file=os.path.join(tmp, "purchase_ledger.json"),
    )
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


def _empty_diff(**overrides):
    diff = {
        "firstRun": False,
        "addedCount": 0,
        "removedCount": 0,
        "reusedHashCount": 0,
        "totalHashCount": 0,
        "newItemKeys": [],
        "staleCurrencyItemKeys": [],
        "stalePriceItemKeys": [],
        "unfrozenCount": 0,
    }
    diff.update(overrides)
    return diff


class TestWave3PricingAndDecimation(unittest.TestCase):
    def test_p1_1_long_window_vwap_fallback_triggers_pump_breaker(self) -> None:
        now = dt.datetime(2026, 12, 15, 12, 0, 0)
        history = [
            PricePoint(
                timestamp=now - dt.timedelta(days=8 + i),
                price_cny=10.0,
                volume=10,
            )
            for i in range(10)
        ]
        group = InventoryGroup("Case A", "箱A", 730, 2, True, "武器箱", ["a1"])
        engine = SmartPricingEngine(AppConfig())
        val = engine.evaluate_item(
            group, [OrderTier(50.0, 10, 10)], 45.0, history, None, now=now
        )
        self.assertEqual(val.metrics.vwap_30d, 10.0)
        self.assertEqual(val.metrics.vwap_7d, 10.0)
        self.assertTrue(val.halted_by_circuit_breaker)

        # Fully empty history falls back smoothly to live ask1.
        empty_val = engine.evaluate_item(
            group, [OrderTier(50.0, 10, 10)], 45.0, [], None, now=now
        )
        self.assertEqual(empty_val.metrics.vwap_7d, 50.0)
        self.assertEqual(empty_val.metrics.vwap_30d, 50.0)

    def test_p1_2_sparse_7d_bad_print_falls_back_to_30d_weighted_median(self) -> None:
        now = dt.datetime(2026, 12, 15, 12, 0, 0)
        history = [
            PricePoint(timestamp=now - dt.timedelta(days=1), price_cny=50.0, volume=1)
        ]
        history.extend(
            PricePoint(
                timestamp=now - dt.timedelta(days=8 + i),
                price_cny=10.0,
                volume=10,
            )
            for i in range(20)
        )
        group = InventoryGroup("Case B", "箱B", 730, 2, True, "武器箱", ["b1"])
        engine = SmartPricingEngine(AppConfig())
        val = engine.evaluate_item(
            group, [OrderTier(10.0, 20, 20)], 9.0, history, None, now=now
        )
        prices = sorted(p.price_cny for p in val.metrics.history)
        self.assertEqual(len(prices), 20)
        self.assertTrue(all(p == 10.0 for p in prices))
        self.assertEqual(val.metrics.vwap_30d, 10.0)
        self.assertEqual(val.metrics.vwap_7d, 10.0)

        # Single-point history must survive outlier filtering (no empty p30).
        single = [
            PricePoint(timestamp=now - dt.timedelta(days=1), price_cny=12.0, volume=2)
        ]
        single_val = engine.evaluate_item(
            group, [OrderTier(12.0, 5, 5)], 10.0, single, None, now=now
        )
        self.assertEqual(len(single_val.metrics.history), 1)
        self.assertEqual(single_val.metrics.history[0].price_cny, 12.0)
        self.assertEqual(single_val.metrics.vwap_30d, 12.0)

        # Equal-weight weighted median matches statistics.median.
        pts = [
            PricePoint(now, 3.0, 1),
            PricePoint(now, 1.0, 1),
            PricePoint(now, 2.0, 1),
            PricePoint(now, 4.0, 1),
        ]
        self.assertEqual(weighted_median_price(pts), 2.5)

    def test_p1_3_decimate_scrubs_future_ts_and_bad_print_before_bucketing(self) -> None:
        now = dt.datetime(2026, 12, 15, 12, 0, 0)
        history = [
            PricePoint(
                timestamp=now - dt.timedelta(hours=h),
                price_cny=2.0,
                volume=5,
            )
            for h in range(30 * 24)
        ]
        future = PricePoint(
            timestamp=now + dt.timedelta(days=10), price_cny=99.0, volume=100
        )
        bad_print = PricePoint(
            timestamp=now - dt.timedelta(days=20), price_cny=250.0, volume=1
        )
        history.extend([future, bad_print])

        rows = decimate_history_for_cache(history, now=now)
        self.assertTrue(rows)
        self.assertTrue(all(p.timestamp <= now for p in rows))
        self.assertTrue(all(p.price_cny <= 10.0 for p in rows))
        self.assertAlmostEqual(
            next(p.price_cny for p in rows if p.volume > 1), 2.0, places=2
        )

        group = InventoryGroup("Case C", "箱C", 730, 2, True, "武器箱", ["c1"])
        val = SmartPricingEngine(AppConfig()).evaluate_item(
            group, [OrderTier(2.0, 10, 10)], 1.8, history, None, now=now
        )
        self.assertTrue(all(p.timestamp <= now for p in val.metrics.history))
        self.assertTrue(all(p.price_cny <= 10.0 for p in val.metrics.history))

    def test_p2_2_14d_full_res_roundtrip_consistency_and_utc8_alignment(self) -> None:
        now = dt.datetime(2026, 12, 15, 12, 0, 0)
        hist = []
        for i in range(720):
            ts = now - dt.timedelta(hours=719 - i)
            price = round(
                10.0 + 1.5 * math.sin(i / 18.0) + (i % 7) * 0.05, 2
            )
            hist.append(PricePoint(timestamp=ts, price_cny=price, volume=10 + (i % 9)))

        rows = decimate_history_for_cache(hist, now=now)
        self.assertLessEqual(len(rows), 400)
        span = (rows[-1].timestamp - rows[0].timestamp).total_seconds()
        self.assertGreaterEqual(span, 29 * 86400)

        full_res_start = now - dt.timedelta(days=14)
        tail = [p for p in rows if p.timestamp < full_res_start]
        self.assertTrue(tail)
        candidates = (4, 6, 8, 12, 24)
        aligned_widths = [
            bh
            for bh in candidates
            if all(
                ((p.timestamp + dt.timedelta(hours=8)).hour % bh == 0)
                and p.timestamp.minute == 0
                and p.timestamp.second == 0
                for p in tail
            )
        ]
        self.assertTrue(aligned_widths, "tail buckets must align to UTC+8 slots")

        group = InventoryGroup("Case D", "箱D", 730, 2, True, "武器箱", ["d1"])
        tiers = [OrderTier(10.0, 20, 20), OrderTier(10.5, 30, 50)]
        engine = SmartPricingEngine(AppConfig())
        raw_val = engine.evaluate_item(group, tiers, 9.5, hist, None, now=now)
        cached_val = engine.evaluate_item(group, tiers, 9.5, rows, None, now=now)
        for attr in (
            "p85_14d",
            "p90_14d",
            "drawdown_14d_pct",
            "vwap_7d",
            "vwap_14d",
        ):
            self.assertLess(
                abs(getattr(raw_val.metrics, attr) - getattr(cached_val.metrics, attr)),
                1e-9,
                attr,
            )

    def test_p2_2_ui_daily_history_calendar_clip_and_true_7d_ma7(self) -> None:
        now = dt.datetime.now().astimezone()
        local_tz = now.tzinfo
        today_local = now.date()

        def ts_at(days_ago: int) -> dt.datetime:
            d = today_local - dt.timedelta(days=days_ago)
            local_dt = dt.datetime(d.year, d.month, d.day, 0, 5, 0, tzinfo=local_tz)
            return local_dt.astimezone(dt.timezone.utc).replace(tzinfo=None)

        spec = [(40, 5.0), (20, 10.0), (10, 14.0), (2, 18.0), (0, 20.0)]
        hist = [
            PricePoint(timestamp=ts_at(days_ago), price_cny=price, volume=10)
            for days_ago, price in spec
        ]
        rows = AppleDesktopBackend._build_ui_daily_history(hist, days=30, now=now)
        self.assertEqual(len(rows), 4)
        self.assertNotIn(
            (today_local - dt.timedelta(days=40)).isoformat(),
            [r["date"] for r in rows],
        )
        for row in rows:
            self.assertIn("date", row)
            self.assertIn("ma7", row)
        today_row = rows[-1]
        self.assertEqual(today_row["date"], today_local.isoformat())
        self.assertAlmostEqual(today_row["ma7"], 19.0, places=4)

    def test_p2_3_non_finite_prices_guarded_without_overflow(self) -> None:
        for bad in (float("inf"), float("-inf"), float("nan"), 0.0, -1.5):
            with self.assertRaises(ValueError):
                SteamFeeCalculator.buyer_yuan_to_seller(bad)

        now = dt.datetime(2026, 12, 15, 12, 0, 0)
        group = InventoryGroup(
            "Case E", "箱E", 730, 2, True, "武器箱", ["e1"],
            unit_buy_cost_cny=float("inf"),
        )
        history = [
            PricePoint(now - dt.timedelta(days=1), float("inf"), 10),
            PricePoint(now - dt.timedelta(hours=2), float("nan"), 5),
            PricePoint(now - dt.timedelta(days=2), 10.0, 10),
        ]
        tiers = [
            OrderTier(float("inf"), 10, 10),
            OrderTier(float("nan"), 5, 5),
            OrderTier(10.0, 5, 15),
        ]
        engine = SmartPricingEngine(AppConfig())
        val = engine.evaluate_item(
            group, tiers, float("inf"), history, float("nan"), now=now
        )
        self.assertAlmostEqual(val.metrics.ask1_cny, 10.0)
        self.assertTrue(math.isfinite(val.metrics.bid1_cny))
        self.assertEqual(val.metrics.vwap_7d, 10.0)
        self.assertIsNone(val.metrics.external_cash_cny)
        self.assertTrue(math.isfinite(val.effective_cost_cny))
        self.assertTrue(math.isfinite(val.t1_buyer_cny))
        self.assertTrue(val.cost_is_estimated)

        empty_bad = engine.evaluate_item(
            group,
            [OrderTier(float("inf"), 1, 1)],
            float("nan"),
            [],
            float("inf"),
            now=now,
        )
        self.assertEqual(empty_bad.metrics.ask1_cny, 0.0)
        self.assertFalse(empty_bad.halted_by_circuit_breaker)


class TestWave3MultiGameBreakerAndBuff(unittest.TestCase):
    def _patch_background(self, backend):
        return mock.patch.multiple(
            backend,
            _start_background_listing_sync=mock.DEFAULT,
            _start_background_stale_listing_pricing=mock.DEFAULT,
            _start_background_tier2_pricing=mock.DEFAULT,
            create=True,
        )

    def test_p1_9_route_switch_preserves_single_channel_429_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _temp_config(
                tmp, steam_direct=False, proxy_url="http://127.0.0.1:7890"
            )
            backend = AppleDesktopBackend(cfg)
            try:
                backend.client._trip_listings_breaker("json 429")
                self.assertEqual(backend.client.listings_breaker_remaining_sec(), 0)
                until_before = backend.client._listings_breaker_until

                backend.save_config_dict({"steam_direct": True})

                self.assertTrue(backend.client.has_active_listings_breaker())
                self.assertEqual(backend.client._listings_breaker_until, until_before)
                self.assertGreater(backend.client._listings_breaker_until, time.time())

                # After the cooldown expires, a later route switch clears the state.
                backend.client._listings_breaker_until = time.time() - 1.0
                backend.save_config_dict({"proxy_url": "http://127.0.0.1:8888"})
                self.assertFalse(backend.client.has_active_listings_breaker())
                self.assertEqual(backend.client._listings_breaker_until, 0.0)
                self.assertIsNone(backend.client._listings_available)
                self.assertFalse(backend.client.last_listings_rate_limited)
            finally:
                AppleDesktopBackend.join_background_workers(3.0)

    def test_p1_10_ctx16_merge_clears_stale_asset_ids_and_filters_disabled_apps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _temp_config(tmp, enabled_app_ids=[730])
            backend = AppleDesktopBackend(cfg)
            try:
                cs_group = InventoryGroup(
                    market_hash_name="CS2 Item",
                    market_name_cn="CS2 物品",
                    app_id=730,
                    context_id=2,
                    is_commodity=True,
                    item_type="武器箱",
                    asset_ids=["old_sold"],
                    cooldown_asset_ids=["cd1"],
                )
                cs_val = backend.engine.evaluate_item(
                    cs_group,
                    [OrderTier(10.0, 5, 5)],
                    9.0,
                    [PricePoint(dt.datetime.utcnow() - dt.timedelta(days=1), 10.0, 20)],
                    None,
                )
                dota_group = InventoryGroup(
                    market_hash_name="Dota Item",
                    market_name_cn="Dota 物品",
                    app_id=570,
                    context_id=2,
                    is_commodity=False,
                    item_type="不朽 饰品",
                    asset_ids=[],
                    cooldown_asset_ids=["dcd1"],
                )
                dota_val = backend.engine.evaluate_item(
                    dota_group,
                    [OrderTier(2.0, 5, 5)],
                    1.8,
                    [PricePoint(dt.datetime.utcnow() - dt.timedelta(days=1), 2.0, 20)],
                    None,
                )
                backend.snapshot_cache.steam_id = cfg.steam_id
                backend.snapshot_cache.sync_from_valuations([cs_val, dota_val])

                def fake_fetch_groups(*args, **kwargs):
                    backend.client.last_failed_app_ids = {}
                    backend.client.last_protected_context_error = (
                        "Steam 登录态已过期，contextid=16 仅返回空结果"
                    )
                    return []

                with mock.patch.object(
                    backend.client, "fetch_inventory_groups", side_effect=fake_fetch_groups
                ), mock.patch.object(
                    backend.snapshot_cache, "compute_diff", return_value=_empty_diff()
                ), mock.patch.object(
                    backend, "_start_background_listing_sync"
                ), mock.patch.object(
                    backend, "_start_background_stale_listing_pricing"
                ), mock.patch.object(
                    backend, "_start_background_tier2_pricing"
                ):
                    ok, _msg = backend.fetch_real_inventory(
                        _allow_cookie_refresh=False, incremental=True
                    )
                self.assertTrue(ok)
                by_hash = {v.group.market_hash_name: v for v in backend.valuations}
                self.assertIn("CS2 Item", by_hash)
                self.assertNotIn("Dota Item", by_hash)
                merged = by_hash["CS2 Item"].group
                self.assertEqual(merged.asset_ids, [])
                self.assertEqual(merged.cooldown_asset_ids, ["cd1"])
            finally:
                AppleDesktopBackend.join_background_workers(3.0)

    def test_p1_11_dota2_only_primary_strict_secondary_preserve_and_seen_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Dota-only primary inventory 429 must raise, never fake empty.
            cfg = _temp_config(tmp, app_id=570, enabled_app_ids=[570])
            client = SteamClient(cfg)
            with mock.patch.object(
                client, "request_json", side_effect=RuntimeError("HTTP 429")
            ):
                with self.assertRaises(RuntimeError):
                    client.fetch_inventory_groups(set(), {})

            # 2. Primary CS2 succeeds; Dota 570 fails -> failure recorded, cache kept.
            cfg2 = _temp_config(tmp, app_id=730, enabled_app_ids=[730, 570])
            backend = AppleDesktopBackend(cfg2)
            try:
                dota_group = InventoryGroup(
                    market_hash_name="Dota Cached",
                    market_name_cn="Dota 缓存",
                    app_id=570,
                    context_id=2,
                    is_commodity=False,
                    item_type="不朽 饰品",
                    asset_ids=["dota1"],
                )
                dota_val = backend.engine.evaluate_item(
                    dota_group,
                    [OrderTier(2.0, 5, 5)],
                    1.8,
                    [PricePoint(dt.datetime.utcnow() - dt.timedelta(days=1), 2.0, 20)],
                    None,
                )
                backend.snapshot_cache.steam_id = cfg2.steam_id
                backend.snapshot_cache.sync_from_valuations([dota_val])

                cs_group = InventoryGroup(
                    market_hash_name="CS2 Fresh",
                    market_name_cn="CS2 新",
                    app_id=730,
                    context_id=2,
                    is_commodity=True,
                    item_type="武器箱",
                    asset_ids=["cs1"],
                )
                seen_live = {}
                hist = [
                    PricePoint(dt.datetime.utcnow() - dt.timedelta(days=1), 10.0, 20)
                ]
                tiers = [OrderTier(10.0, 5, 5)]

                def fake_groups(*args, **kwargs):
                    backend.client.last_failed_app_ids = {570: "timeout"}
                    return [cs_group]

                with mock.patch.object(
                    backend.client, "fetch_inventory_groups", side_effect=fake_groups
                ), mock.patch.object(
                    backend.snapshot_cache,
                    "compute_diff",
                    return_value=_empty_diff(addedCount=1, newItemKeys=[(730, "CS2 Fresh")]),
                ), mock.patch.object(
                    backend.client, "fetch_history", return_value=hist
                ), mock.patch.object(
                    backend.client, "fetch_orderbook", return_value=(tiers, 9.0)
                ), mock.patch.object(
                    backend.client, "fetch_wallet_fee_info", return_value=None
                ), mock.patch.object(
                    backend, "_start_background_listing_sync"
                ), mock.patch.object(
                    backend, "_start_background_stale_listing_pricing"
                ), mock.patch.object(
                    backend, "_start_background_tier2_pricing"
                ):
                    ok, msg = backend.fetch_real_inventory(
                        _allow_cookie_refresh=False, incremental=True
                    )
                    seen_live["failed"] = dict(backend.client.last_failed_app_ids)
                self.assertTrue(ok)
                self.assertIn(570, seen_live["failed"])
                by_hash = {v.group.market_hash_name: v for v in backend.valuations}
                self.assertIn("Dota Cached", by_hash)
                self.assertIn("CS2 Fresh", by_hash)
                self.assertIn("盘口降级", msg)
            finally:
                AppleDesktopBackend.join_background_workers(3.0)

            # 3. Same assetid returned by two apps must both be preserved.
            cfg3 = _temp_config(tmp, app_id=730, enabled_app_ids=[730, 570])
            client3 = SteamClient(cfg3)

            def fake_fetch_ctx(
                context_id, strict=True, app_id=None, *, is_primary_app=None, fast_retry=False
            ):
                if int(app_id) == 730 and int(context_id) == 2:
                    return (
                        [{"assetid": "1001", "classid": "c730", "instanceid": "0"}],
                        {
                            ("c730", "0"): {
                                "classid": "c730",
                                "instanceid": "0",
                                "market_hash_name": "CS2 Shared Asset",
                                "market_name": "CS2 共享",
                                "commodity": 0,
                                "marketable": 1,
                                "type": "武器皮肤",
                            }
                        },
                    )
                if int(app_id) == 730:
                    return [], {}
                if int(app_id) == 570:
                    return (
                        [{"assetid": "1001", "classid": "c570", "instanceid": "0"}],
                        {
                            ("c570", "0"): {
                                "classid": "c570",
                                "instanceid": "0",
                                "market_hash_name": "Dota Shared Asset",
                                "market_name": "Dota 共享",
                                "commodity": 0,
                                "marketable": 1,
                                "type": "饰品",
                            }
                        },
                    )
                return [], {}

            with mock.patch.object(
                client3, "_fetch_context_assets", side_effect=fake_fetch_ctx
            ):
                groups = client3.fetch_inventory_groups(set(), {})
            by_hash = {g.market_hash_name: g for g in groups}
            self.assertEqual(len(groups), 2)
            self.assertEqual(by_hash["CS2 Shared Asset"].asset_ids, ["1001"])
            self.assertEqual(by_hash["Dota Shared Asset"].asset_ids, ["1001"])

            # 4. test_all_connections probes enabled_apps[0] (570 for Dota-only).
            cfg4 = _temp_config(tmp, app_id=570, enabled_app_ids=[570], session_id="")
            backend4 = AppleDesktopBackend(cfg4)
            try:
                urls = []

                def fake_req(url, **kwargs):
                    urls.append(url)
                    return {"success": True, "total_inventory_count": 0, "assets": []}

                with mock.patch.object(
                    backend4.client, "request_json", side_effect=fake_req
                ):
                    backend4.test_all_connections()
                self.assertTrue(any("/570/2?" in u for u in urls), urls)
            finally:
                AppleDesktopBackend.join_background_workers(3.0)

    def test_p1_15_chinese_clipboard_paste_matches_and_deduplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = PurchaseLedger(os.path.join(tmp, "purchase_ledger.json"))
            text = "千瓦武器箱 ¥3.85 × 20 购买成功\n千瓦武器箱 ¥3.85 × 20 购买成功"
            self.assertEqual(ledger.parse_pasted_orders_text(text), 2)
            self.assertEqual(ledger.parse_pasted_orders_text(text), 0)
            orders = ledger.snapshot_orders()
            self.assertEqual(len(orders), 2)
            for rec in orders:
                self.assertEqual(rec.market_hash_name, "")
                self.assertEqual(rec.market_name_cn, "千瓦武器箱")
                self.assertEqual(rec.source, "clipboard_paste")
                self.assertAlmostEqual(rec.unit_price_cny, 3.85)
                self.assertEqual(rec.quantity, 20)

            cost, note = ledger.compute_weighted_unit_cost(
                "Kilowatt Case", "千瓦武器箱", 20
            )
            self.assertAlmostEqual(cost, 3.85)
            self.assertIn("BUFF账单", note)

            # Legacy clipboard_paste rows with Chinese stored in market_hash_name.
            legacy = PurchaseLedger(os.path.join(tmp, "purchase_ledger.json"))
            legacy.orders.clear()
            legacy.add_order(
                PurchaseOrderRecord(
                    order_id="legacy_cn_1",
                    market_hash_name="千瓦武器箱",
                    market_name_cn="千瓦武器箱",
                    unit_price_cny=4.0,
                    quantity=5,
                    purchased_at=int(time.time()),
                    source="clipboard_paste",
                )
            )
            cost2, _ = legacy.compute_weighted_unit_cost(
                "Kilowatt Case", "千瓦武器箱", 5
            )
            self.assertAlmostEqual(cost2, 4.0)

    def test_p2_1_fx_rate_tight_bounds_median_price_and_multisample_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _temp_config(tmp)
            client = SteamClient(cfg)
            with mock.patch.object(
                client, "fetch_price_overview", return_value=4.64
            ):
                self.assertEqual(client._resolve_usd_to_cny_rate("Item", 0.80), 0.0)
            with mock.patch.object(
                client, "fetch_price_overview", return_value=6.80
            ):
                self.assertEqual(client._resolve_usd_to_cny_rate("Item", 0.80), 0.0)
            self.assertEqual(client._usd_to_cny_samples, [])
            self.assertEqual(client._usd_to_cny_rate, 0.0)

            # prefer_median picks median_price over lowest_price while keeping
            # the Wave 1 CNY currency guard.
            payload = {
                "success": True,
                "lowest_price": "¥10.00",
                "median_price": "¥9.00",
            }
            with mock.patch.object(client, "request_json", return_value=payload):
                self.assertEqual(client.fetch_price_overview("Item A"), 10.0)
                self.assertEqual(
                    client.fetch_price_overview("Item A", prefer_median=True), 9.0
                )
            usd_payload = {
                "success": True,
                "lowest_price": "$1.20",
                "median_price": "$1.10",
            }
            with mock.patch.object(client, "request_json", return_value=usd_payload):
                with self.assertRaises(RuntimeError):
                    client.fetch_price_overview("Item A", prefer_median=True)

            # 24h VWAP reference resists a +30% spike on the last print.
            end = dt.datetime(2026, 12, 15, 12, 0, 0)
            pts = [
                PricePoint(
                    timestamp=end - dt.timedelta(hours=9 - i),
                    price_cny=0.50,
                    volume=10,
                )
                for i in range(9)
            ]
            pts.append(PricePoint(timestamp=end, price_cny=0.65, volume=1))
            ref = SteamClient._recent_usd_ref_price(pts)
            self.assertAlmostEqual(ref, 0.50, delta=0.01)

            client2 = SteamClient(cfg)
            mock_overview = mock.MagicMock(return_value=3.75)
            with mock.patch.object(client2, "fetch_price_overview", mock_overview):
                rate = client2._resolve_usd_to_cny_rate("Item B", 0.50, app_id=570)
            self.assertAlmostEqual(rate, 7.5, places=4)
            self.assertTrue(
                mock_overview.call_args.kwargs.get("prefer_median") is True
            )

            # Multi-sample median lock after 3 valid samples.
            client3 = SteamClient(cfg)
            with mock.patch.object(
                client3, "fetch_price_overview", side_effect=[7.60, 7.10, 7.20]
            ) as m_fetch:
                r1 = client3._resolve_usd_to_cny_rate("A", 1.0)
                self.assertAlmostEqual(r1, 7.60, places=4)
                self.assertEqual(client3._usd_to_cny_rate, 0.0)
                r2 = client3._resolve_usd_to_cny_rate("B", 1.0)
                self.assertAlmostEqual(r2, 7.35, places=4)
                self.assertEqual(client3._usd_to_cny_rate, 0.0)
                r3 = client3._resolve_usd_to_cny_rate("C", 1.0)
                self.assertAlmostEqual(r3, 7.20, places=4)
                self.assertAlmostEqual(client3._usd_to_cny_rate, 7.2, places=4)
                self.assertEqual(m_fetch.call_count, 3)
            with mock.patch.object(
                client3,
                "fetch_price_overview",
                side_effect=AssertionError("locked rate must not refetch"),
            ) as locked_fetch:
                r4 = client3._resolve_usd_to_cny_rate("D", 1.0)
            self.assertAlmostEqual(r4, 7.2, places=4)
            locked_fetch.assert_not_called()

    def test_p2_5_preserves_inner_priceoverview_429_and_tightens_keywords(self) -> None:
        self.assertFalse(InventorySyncCoordinator._is_rate_limit_message("crate error"))
        self.assertFalse(InventorySyncCoordinator._is_rate_limit_message("separate issue"))
        self.assertFalse(InventorySyncCoordinator._is_rate_limit_message("Errno 4290"))
        for msg in ("HTTP 429", "Too Many Requests", "rate-limited", "限流"):
            self.assertTrue(InventorySyncCoordinator._is_rate_limit_message(msg), msg)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = _temp_config(tmp, enabled_app_ids=[730])
            backend = AppleDesktopBackend(cfg)
            try:
                group = InventoryGroup(
                    market_hash_name="Case H",
                    market_name_cn="箱H",
                    app_id=730,
                    context_id=2,
                    is_commodity=True,
                    item_type="武器箱",
                    asset_ids=["h1"],
                )
                with mock.patch.object(
                    backend.client, "fetch_inventory_groups", return_value=[group]
                ), mock.patch.object(
                    backend.snapshot_cache,
                    "compute_diff",
                    return_value=_empty_diff(addedCount=1, newItemKeys=[(730, "Case H")]),
                ), mock.patch.object(
                    backend.client, "fetch_history", return_value=[]
                ), mock.patch.object(
                    backend.client,
                    "fetch_orderbook",
                    side_effect=RuntimeError("订单簿 429 熔断中"),
                ), mock.patch.object(
                    backend.client,
                    "fetch_price_overview",
                    side_effect=RuntimeError("HTTP 429"),
                ), mock.patch.object(
                    backend.client, "fetch_wallet_fee_info", return_value=None
                ), mock.patch.object(
                    backend, "_start_background_listing_sync"
                ), mock.patch.object(
                    backend, "_start_background_stale_listing_pricing"
                ), mock.patch.object(
                    backend, "_start_background_tier2_pricing"
                ):
                    ok, msg = backend.fetch_real_inventory(
                        _allow_cookie_refresh=False, incremental=True
                    )
                self.assertFalse(ok)
                self.assertIn("429", msg)
                self.assertIn("价格概览", msg)
            finally:
                AppleDesktopBackend.join_background_workers(3.0)


class TestWave3CdpStartMenuAndPackaging(unittest.TestCase):
    def test_p2_8_cdp_socket_close_and_page_target_priority(self) -> None:
        class FakeSock:
            def __init__(self):
                self.sent = b""
                self.closed = 0

            def sendall(self, data):
                self.sent += data

            def recv(self, n):
                return b"HTTP/1.1 403 Forbidden\r\n\r\n"

            def close(self):
                self.closed += 1

        fake_sock = FakeSock()
        with mock.patch.object(
            cdp_auto_auth.socket, "create_connection", return_value=fake_sock
        ):
            with self.assertRaises(RuntimeError):
                cdp_auto_auth.CdpWebSocket("ws://127.0.0.1:28474/devtools/page/1")
        self.assertEqual(fake_sock.closed, 1)

        targets = [
            {
                "type": "service_worker",
                "webSocketDebuggerUrl": "ws://127.0.0.1:28474/devtools/sw/1",
            },
            {
                "type": "page",
                "webSocketDebuggerUrl": "ws://127.0.0.1:28474/devtools/page/2",
            },
        ]
        seen = {}

        class FakeWs:
            def __init__(self, ws_url, timeout=3.0):
                seen["ws_url"] = ws_url

            def call_method(self, method, params=None, call_id=1):
                if method == "Network.getAllCookies":
                    return {
                        "cookies": [
                            {
                                "name": "sessionid",
                                "value": "a1b2c3d4e5f60718293a4b5c",
                                "domain": "steamcommunity.com",
                            }
                        ]
                    }
                return {}

            def close(self):
                pass

        with mock.patch.object(
            cdp_auto_auth, "list_cdp_targets", return_value=targets
        ), mock.patch.object(cdp_auto_auth, "CdpWebSocket", FakeWs):
            res = cdp_auto_auth.extract_cookies_from_cdp(28474)
        self.assertEqual(
            seen.get("ws_url"), "ws://127.0.0.1:28474/devtools/page/2"
        )
        self.assertEqual(res["session_id"], "a1b2c3d4e5f60718293a4b5c")

    def test_p2_8_start_menu_system32_priority_and_unpin_verify_failure(self) -> None:
        expected = os.path.join(
            r"C:\FakeWin", "System32", "WindowsPowerShell", "v1.0", "powershell.exe"
        )
        with mock.patch.dict(os.environ, {"SystemRoot": r"C:\FakeWin"}), mock.patch.object(
            sm.os.path, "exists", side_effect=lambda p: os.path.normcase(p) == os.path.normcase(expected)
        ), mock.patch.object(
            sm.shutil, "which", side_effect=AssertionError("must prefer System32")
        ):
            self.assertEqual(
                os.path.normcase(sm._powershell_exe() or ""),
                os.path.normcase(expected),
            )

        with tempfile.TemporaryDirectory() as tmp:
            programs = os.path.join(tmp, "Programs")
            os.makedirs(programs, exist_ok=True)
            payload = {
                "ok": True,
                "shortcut_path": os.path.join(programs, sm.SHORTCUT_FILE_NAME),
                "shortcut_exists": True,
                "verbs": ["从\u201c开始\u201d屏幕取消固定"],
                "error": "",
            }
            with mock.patch.object(sm, "is_supported", return_value=True), mock.patch.object(
                sm, "get_start_menu_programs_dir", return_value=programs
            ), mock.patch.object(
                sm, "_prepare", return_value=(True, payload, "")
            ), mock.patch.object(
                sm, "_invoke_verb", return_value=(True, {"ok": True}, "")
            ):
                with mock.patch.object(
                    sm,
                    "get_pin_status",
                    return_value={"ok": False, "message": "powershell failed"},
                ):
                    rep_fail = sm.unpin_launch_icon()
                self.assertFalse(rep_fail["ok"])
                self.assertTrue(rep_fail["pinned"])

                with mock.patch.object(
                    sm,
                    "get_pin_status",
                    return_value={
                        "ok": True,
                        "pinned": True,
                        "verbs": ["从\u201c开始\u201d屏幕取消固定"],
                    },
                ):
                    rep_still = sm.unpin_launch_icon()
                self.assertFalse(rep_still["ok"])
                self.assertTrue(rep_still["pinned"])

    def test_p2_9_windowed_self_test_log_shutdown_cleanup_and_build_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            exe_path = os.path.join(tmp, "SteamAutoLister.exe")
            fake_stdout = io.StringIO()
            with mock.patch.object(gui_mod.sys, "__stdout__", None), mock.patch.object(
                gui_mod.sys, "stdout", fake_stdout
            ), mock.patch.object(
                gui_mod.sys, "frozen", True, create=True
            ), mock.patch.object(
                gui_mod.sys, "executable", exe_path
            ):
                stream, should_close = gui_mod._self_test_stream()
                try:
                    self.assertTrue(should_close)
                    self.assertEqual(
                        os.path.normcase(stream.name),
                        os.path.normcase(os.path.join(tmp, "self_test.log")),
                    )
                finally:
                    stream.close()

        # launch_apple_webview_window must clean up exactly once and close server.
        fake_server = mock.MagicMock()
        with mock.patch.object(
            gui_mod, "create_apple_http_server", return_value=(fake_server, 54321)
        ), mock.patch.object(
            gui_mod, "find_free_cdp_port", return_value=28474
        ), mock.patch.object(
            gui_mod.AppleDesktopBackend, "start_startup_auto_pull_if_ready"
        ), mock.patch.object(
            gui_mod.AppleDesktopBackend, "join_background_workers"
        ) as m_join, mock.patch.dict(
            sys.modules, {"webview": None}
        ), mock.patch.object(
            gui_mod.sys, "platform", "win32"
        ), mock.patch.object(
            gui_mod.shutil, "which", return_value=None
        ), mock.patch.object(
            gui_mod.os.path, "exists", return_value=False
        ), mock.patch.object(
            gui_mod, "TK_AVAILABLE", False
        ), mock.patch.object(
            gui_mod.webbrowser, "open"
        ):
            rc = gui_mod.launch_apple_webview_window(gui_mod.AppConfig())
        self.assertEqual(rc, 0)
        fake_server.shutdown.assert_called_once_with()
        fake_server.server_close.assert_called_once_with()
        m_join.assert_called_once_with(timeout=3.0)

        with open(
            os.path.join(PROJECT_ROOT, "build_exe.py"), "r", encoding="utf-8"
        ) as f:
            source = f.read()
        self.assertNotIn("30603", source)

        with mock.patch.object(
            build_exe, "find_interpreter", return_value=sys.executable
        ), mock.patch.object(
            build_exe, "_has_tkinter", return_value=True
        ), mock.patch.object(
            build_exe, "_version", return_value="3.8.10"
        ), mock.patch.object(
            build_exe.subprocess, "run"
        ) as m_run, mock.patch.object(
            sys, "argv", ["build_exe.py", "--check"]
        ):
            rc = build_exe.main()
        self.assertEqual(rc, 0)
        m_run.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
