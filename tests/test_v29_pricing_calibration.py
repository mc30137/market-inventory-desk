#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.9 pricing calibration & downside stop-loss patrol tests (offline)."""

from __future__ import annotations

import datetime as dt
import os
import tempfile
import unittest
from unittest.mock import patch

from src.apple_server import AppleDesktopBackend
from src.listing_patrol_mixin import ActiveListing, patrol_decision
from src.models import (
    AppConfig,
    InventoryGroup,
    ItemValuation,
    OrderTier,
    PricePoint,
    SellResult,
)
from src.pricing import SmartPricingEngine, build_demo_valuations


class TestV29PricingCalibration(unittest.TestCase):
    def test_low_volume_14d_outlier_does_not_trigger_crash_rebound(self) -> None:
        now = dt.datetime(2026, 12, 8, 12, 0, 0)
        history = []
        for d in range(14, -1, -1):
            ts = now - dt.timedelta(days=d)
            # Normal steady market ~10.00 with 100/day volume
            history.append(PricePoint(timestamp=ts, price_cny=10.0, volume=100))
        # Inject a 1-unit outlier spike 10 days ago (18.00, vol=1) -> <5% of d_vol
        history.append(
            PricePoint(
                timestamp=now - dt.timedelta(days=10, hours=3),
                price_cny=18.0,
                volume=1,
            )
        )
        g = InventoryGroup(
            "Range Case", "常态箱", 730, 2, True, "武器箱", ["a1", "a2"]
        )
        tiers = [OrderTier(10.0, 20, 20), OrderTier(10.5, 50, 70)]
        val = SmartPricingEngine(AppConfig()).evaluate_item(g, tiers, 9.5, history, now=now)
        self.assertNotEqual(val.metrics.regime, "CRASH_REBOUND")

    def test_demo_valuations_keep_expected_regimes(self) -> None:
        vals = {v.group.market_hash_name: v for v in build_demo_valuations(AppConfig())}
        self.assertEqual(vals["Kilowatt Case"].metrics.regime, "CRASH_REBOUND")
        self.assertEqual(vals["Revolution Case"].metrics.regime, "RALLY")
        self.assertEqual(vals["Dreams & Nightmares Case"].metrics.regime, "BLEED")

    def test_bleed_with_drawdown_classifies_bleed_and_caps_t1_flat(self) -> None:
        now = dt.datetime(2026, 12, 8, 12, 0, 0)
        history = []
        # 14 days steady decline from 3.00 -> 1.90 (both large dd14 and negative slope)
        for d in range(14, -1, -1):
            p = round(1.90 + (d / 14.0) * 1.10, 2)
            history.append(
                PricePoint(timestamp=now - dt.timedelta(days=d), price_cny=p, volume=200)
            )
        g = InventoryGroup(
            "Bleed Capsule",
            "阴跌胶囊",
            730,
            2,
            True,
            "武器箱",
            [f"b{i}" for i in range(10)],
        )
        tiers = [
            OrderTier(1.90, 5, 5),
            OrderTier(1.95, 25, 30),
            OrderTier(2.10, 100, 130),
        ]
        val = SmartPricingEngine(AppConfig()).evaluate_item(g, tiers, 1.75, history, now=now)
        self.assertEqual(val.metrics.regime, "BLEED")
        self.assertLessEqual(val.t1_buyer_cny, 1.91)
        self.assertEqual(len(val.batches_t1), 1)
        self.assertEqual(val.batches_t1[0].buyer_pays_cny, val.t1_buyer_cny)
        self.assertLessEqual(val.t14_buyer_cny, round(1.90 * 1.03, 2))

    def test_slipping_ask1_ignores_stale_yesterday_p65(self) -> None:
        now = dt.datetime(2026, 12, 8, 12, 0, 0)
        history = []
        for d in range(14, 0, -1):
            history.append(
                PricePoint(timestamp=now - dt.timedelta(days=d), price_cny=10.0, volume=100)
            )
        # Yesterday had higher prints (10.80), live ask1 has slipped to 9.50
        history.append(
            PricePoint(timestamp=now - dt.timedelta(hours=12), price_cny=10.80, volume=80)
        )
        history.append(
            PricePoint(timestamp=now - dt.timedelta(hours=1), price_cny=9.60, volume=30)
        )
        g = InventoryGroup("Slip Case", "回落箱", 730, 2, True, "武器箱", ["s1"])
        tiers = [OrderTier(9.50, 20, 20), OrderTier(9.60, 40, 60)]
        val = SmartPricingEngine(AppConfig()).evaluate_item(g, tiers, 9.0, history, now=now)
        self.assertLessEqual(val.t1_buyer_cny, round(9.50 * 1.02, 2))

    def test_t1_and_t14_pyramids_are_differentiated(self) -> None:
        now = dt.datetime(2026, 12, 8, 12, 0, 0)
        history = [
            PricePoint(timestamp=now - dt.timedelta(days=d), price_cny=10.0, volume=120)
            for d in range(14, -1, -1)
        ]
        g = InventoryGroup(
            "Range Multi",
            "常态多件",
            730,
            2,
            True,
            "武器箱",
            [f"r{i}" for i in range(12)],
        )
        tiers = [
            OrderTier(10.00, 10, 10),
            OrderTier(10.15, 25, 35),
            OrderTier(10.80, 60, 95),
            OrderTier(11.40, 120, 215),
        ]
        val = SmartPricingEngine(AppConfig()).evaluate_item(g, tiers, 9.4, history, now=now)
        self.assertEqual(val.metrics.regime, "RANGE")
        max_t1 = max(b.buyer_pays_cny for b in val.batches_t1)
        self.assertLessEqual(max_t1, round(val.t1_buyer_cny * 1.02, 2))
        self.assertGreater(
            val.get_unit_seller_net("T14", True),
            val.get_unit_seller_net("T1", True),
        )


class TestPricingGuards(unittest.TestCase):
    now = dt.datetime(2026, 12, 8, 12)

    def quote(self, ask=10.0, history=(), qty=1, cfg=None):
        group = InventoryGroup("Case", "箱", 730, 2, True, "箱", [str(i) for i in range(qty)])
        return SmartPricingEngine(cfg or AppConfig()).evaluate_item(
            group, [OrderTier(ask, 100, 100)], 9.0, list(history), now=self.now
        )

    def point(self, days, price=10.0):
        return PricePoint(self.now - dt.timedelta(days=days), price, 100)

    def test_extreme_ask_does_not_erase_pump_baseline(self):
        v = self.quote(50, [self.point(i) for i in range(7)])
        self.assertEqual(v.metrics.vwap_7d, 10)
        self.assertTrue(v.halted_by_circuit_breaker)
        self.assertFalse(v.get_active_batches("T1", True))

    def test_stale_and_future_trades_do_not_advance_clock(self):
        v = self.quote(12, [self.point(20), self.point(-1)])
        self.assertEqual(v.metrics.last_3h_volume, 0)
        self.assertEqual(v.metrics.daily_volume_7d, 0)
        self.assertFalse(v.halted_by_circuit_breaker)

    def test_history_permutation_preserves_metrics(self):
        points = [self.point(i, 10 + i / 10) for i in range(7)]
        a = self.quote(history=points)
        b = self.quote(history=reversed(points))
        self.assertEqual(a.metrics.daily_volume_7d, 100)
        self.assertEqual(a.metrics.vwap_7d, b.metrics.vwap_7d)
        self.assertEqual(a.metrics.last_3h_volume, b.metrics.last_3h_volume)
        self.assertEqual(a.metrics.regime, b.metrics.regime)

    def test_cache_resize_matches_new_quote(self):
        cfg = AppConfig(pyramid_min_qty=6, max_listings_per_item=15)
        cache = self.quote(qty=12, cfg=cfg).to_cache_dict()
        for qty in (1, 3, 5, 8, 20):
            fresh = self.quote(qty=qty, cfg=cfg)
            cached = ItemValuation.from_cache_dict(cache, fresh.group)
            for st in ("T1", "T14"):
                for enabled in (True, False):
                    self.assertEqual(cached.get_active_batches(st, enabled),
                                     fresh.get_active_batches(st, enabled))

    def test_steep_bleed_caps_history_floor(self):
        v = self.quote(history=[self.point(i, 10 + 1.5 * i) for i in range(8)])
        self.assertEqual(v.metrics.regime, "BLEED")
        self.assertLessEqual(v.t1_buyer_cny, 10)
        self.assertLessEqual(v.t14_buyer_cny, 10.30)

    def test_deadline_floor_is_strategy_specific_and_reversible(self):
        cfg = AppConfig(min_price_cny=9.50, target_sell_by_date="2026-12-08 13:00")
        engine = SmartPricingEngine(cfg)
        # v3.4 no longer drops from 10 to the unverified 9.00 bid.
        # Place ask at the floor so the one-cent undercut still tests the guard.
        v = self.quote(ask=9.50, cfg=cfg)
        engine.recompute_deadline_for_valuation(v, now=self.now)
        self.assertEqual(v.deadline_buyer_cny, 9.49)
        for item in (v, ItemValuation.from_cache_dict(v.to_cache_dict(), v.group)):
            self.assertFalse(item.get_active_batches("DEADLINE", True))
            self.assertTrue(item.get_reference_batches("DEADLINE", True))
            self.assertTrue(item.get_active_batches("T1", True))
            self.assertTrue(item.get_active_batches("T14", True))
        cfg.target_sell_by_date = ""
        engine.recompute_deadline_for_valuation(v, now=self.now)
        self.assertTrue(v.get_active_batches("DEADLINE", True))


class TestV29DownsidePatrol(unittest.TestCase):
    def test_patrol_decision_downside_stop_loss_rules(self) -> None:
        now = dt.datetime(2026, 12, 10, 3, 0, 0)

        # 1. Healthy T+14 high listing is kept
        cancel_ok, _ = patrol_decision(
            listed_at=now - dt.timedelta(hours=24),
            now=now,
            listed_buyer_cny=11.50,
            current_ask1_cny=10.20,
            regime="RANGE",
            strategy="T14",
            vwap_7d_cny=10.00,
            t14_buyer_cny=11.50,
        )
        self.assertFalse(cancel_ok)

        # 2. T+14 listing when market drops >= 8% below 7d VWAP is cancelled
        cancel_crash, reason_crash = patrol_decision(
            listed_at=now - dt.timedelta(hours=24),
            now=now,
            listed_buyer_cny=11.50,
            current_ask1_cny=9.00,
            regime="RANGE",
            strategy="T14",
            vwap_7d_cny=10.00,
            t14_buyer_cny=10.00,
        )
        self.assertTrue(cancel_crash)
        self.assertIn("大跌防砸手里", reason_crash)

        # 3. BLEED listing >5% above ask1 after 6h is cancelled
        cancel_bleed, reason_bleed = patrol_decision(
            listed_at=now - dt.timedelta(hours=8),
            now=now,
            listed_buyer_cny=2.00,
            current_ask1_cny=1.78,
            regime="BLEED",
            strategy="T1",
            vwap_7d_cny=1.88,
        )
        self.assertTrue(cancel_bleed)
        self.assertIn("阴跌防砸手里", reason_bleed)

        # 4. T1 listing >8% above ask1 after 4h is cancelled
        cancel_t1, reason_t1 = patrol_decision(
            listed_at=now - dt.timedelta(hours=5),
            now=now,
            listed_buyer_cny=2.20,
            current_ask1_cny=2.00,
            regime="RANGE",
            strategy="T1",
            vwap_7d_cny=2.02,
        )
        self.assertTrue(cancel_t1)
        self.assertIn("T+1回落跟调", reason_t1)

    def test_patrol_covers_my_listing_valuations_and_respects_floor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(
                steam_id="76561202255232512",
                steam_login_secure="76561202255232512%7C%7Cabc",
                session_id="a1b2c3d4e5f60718293a4b5c",
                strategy="T1",
                min_price_cny=2.00,
                config_file=os.path.join(tmp, "config.json"),
                exclusion_file=os.path.join(tmp, "excluded_items.json"),
                listed_assets_file=os.path.join(tmp, "listed_assets.json"),
                purchase_ledger_file=os.path.join(tmp, "purchase_ledger.json"),
                inventory_cache_file=os.path.join(tmp, "inventory_cache.json"),
            )
            backend = AppleDesktopBackend(cfg)
            backend.client.wallet_trade_error = lambda: None  # synthetic CNY session
            now = dt.datetime(2026, 12, 10, 3, 0, 0)

            # Item 1: 0 in backpack, only in my_listing_valuations, crashing -> cancel & relist
            g1 = InventoryGroup("Case One", "箱1", 730, 2, True, "武器箱", [])
            v1 = backend.engine.evaluate_item(
                g1, [OrderTier(3.00, 10, 10)], 2.80, [], None
            )
            v1.metrics.regime = "BLEED"
            v1.metrics.vwap_7d = 3.40
            backend.my_listing_valuations["Case One"] = v1

            # Item 2: current ask1 below min_price_cny (2.00) -> cancel, do NOT relist
            g2 = InventoryGroup("Case Floor", "箱底价", 730, 2, True, "武器箱", [])
            v2 = backend.engine.evaluate_item(
                g2, [OrderTier(1.50, 10, 10)], 1.40, [], None
            )
            v2.metrics.regime = "BLEED"
            v2.metrics.vwap_7d = 2.10
            backend.my_listing_valuations["Case Floor"] = v2

            listings = [
                ActiveListing(
                    listing_id="L1",
                    asset_id="A1",
                    market_hash_name="Case One",
                    buyer_pays_cny=3.60,
                    listed_at=now - dt.timedelta(hours=10),
                ),
                ActiveListing(
                    listing_id="L2",
                    asset_id="A2",
                    market_hash_name="Case Floor",
                    buyer_pays_cny=2.20,
                    listed_at=now - dt.timedelta(hours=10),
                ),
            ]
            with patch.object(
                backend.client, "fetch_my_active_listings", return_value=listings
            ), patch.object(
                backend.client, "cancel_market_listing", return_value=(True, "已撤单")
            ), patch.object(
                backend.client,
                "sell_item_structured",
                return_value=SellResult(
                    asset_id="A1",
                    market_hash_name="Case One",
                    success=True,
                    requires_confirmation=False,
                    message="已上架",
                    seller_cents=260,
                    buyer_cny=2.99,
                ),
            ) as mock_sell:
                rep = backend.run_deadline_and_pump_patrol(
                    relist_after_cancel=True, now=now
                )

            self.assertTrue(rep["ok"])
            self.assertEqual(rep["cancelled"], 2)
            self.assertEqual(rep["repriced"], 1)
            mock_sell.assert_called_once()
            self.assertEqual(mock_sell.call_args.kwargs["asset_id"], "A1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
