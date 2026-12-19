#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for v2.0 Target Sell-By Deadline Pricing, Proactive Cancel/Reprice Patrol & Symmetric UI Metrics."""

from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from src.apple_server import AppleDesktopBackend, resolve_resource_path
from src.listing_patrol_mixin import ActiveListing, patrol_decision
from src.models import AppConfig, InventoryGroup, OrderTier, SellResult
from src.pricing import SmartPricingEngine


class TestV20DeadlineAndPatrol(unittest.TestCase):
    def test_deadline_pricing_interpolates_by_remaining_days(self) -> None:
        now = dt.datetime(2026, 12, 3, 12, 0, 0)
        cfg = AppConfig(target_sell_by_date="2026-12-04")  # ~1.5 days left -> urgent undercut ask1
        engine = SmartPricingEngine(cfg)
        g = InventoryGroup(
            market_hash_name="Kilowatt Case",
            market_name_cn="千瓦武器箱",
            app_id=730,
            context_id=2,
            is_commodity=True,
            item_type="武器箱",
            asset_ids=["a1", "a2", "a3", "a4", "a5"],
            unit_buy_cost_cny=4.00,
        )
        tiers = [
            OrderTier(price_cny=8.00, tier_volume=2, cumulative_volume=2),
            OrderTier(price_cny=8.40, tier_volume=30, cumulative_volume=32),
        ]
        val_urgent = engine.evaluate_item(g, tiers, 7.60, [], None)
        engine.recompute_deadline_for_valuation(val_urgent, now=now)
        self.assertLessEqual(val_urgent.deadline_buyer_cny, 8.00)
        self.assertEqual(len(val_urgent.batches_deadline), 1)  # urgent -> flat single tier

        # Ample 14-day window -> uses T+14 peak price
        cfg.target_sell_by_date = "2026-12-20"
        engine.recompute_deadline_for_valuation(val_urgent, now=now)
        self.assertGreaterEqual(val_urgent.deadline_buyer_cny, val_urgent.t1_buyer_cny)

    def test_cooldown_item_missed_deadline_flag(self) -> None:
        now = dt.datetime(2026, 12, 3, 12, 0, 0)
        cfg = AppConfig(target_sell_by_date="2026-12-06")
        engine = SmartPricingEngine(cfg)
        g = InventoryGroup(
            market_hash_name="Copenhagen 2024 Contenders Sticker Capsule",
            market_name_cn="2024年哥本哈根锦标赛竞争组印花胶囊",
            app_id=730,
            context_id=2,
            is_commodity=True,
            item_type="武器箱",
            asset_ids=[],
            cooldown_asset_ids=["c1", "c2"],
            cooldown_until="2026-12-10 15:00",
            cooldown_remaining_days=7.1,
            unit_buy_cost_cny=1.31,
        )
        tiers = [OrderTier(price_cny=2.10, tier_volume=20, cumulative_volume=20)]
        val = engine.evaluate_item(g, tiers, 1.95, [], None)
        engine.recompute_deadline_for_valuation(val, now=now)
        self.assertTrue(val.deadline_missed_by_cooldown)
        self.assertLess(val.deadline_effective_days, 0.0)

    def test_patrol_decision_cancels_at_risk_deadline_listings(self) -> None:
        now = dt.datetime(2026, 12, 3, 12, 0, 0)
        deadline_soon = dt.datetime(2026, 12, 4, 10, 0, 0)  # 22h left (< 36h urgent_hours)
        cancel, reason = patrol_decision(
            listed_at=now - dt.timedelta(hours=5),
            is_pump=False,
            now=now,
            deadline_dt=deadline_soon,
            listed_buyer_cny=8.40,
            current_ask1_cny=8.00,
            urgent_hours=36.0,
        )
        self.assertTrue(cancel)
        self.assertIn("临期", reason)

    def test_run_deadline_and_pump_patrol_cancels_and_relists_at_lower_price(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(
                steam_id="76561202255232512",
                steam_login_secure="76561202255232512%7C%7Cabc",
                session_id="a1b2c3d4e5f60718293a4b5c",
                target_sell_by_date="2026-12-04",
                config_file=os.path.join(tmp, "config.json"),
                exclusion_file=os.path.join(tmp, "excluded_items.json"),
                listed_assets_file=os.path.join(tmp, "listed_assets.json"),
                purchase_ledger_file=os.path.join(tmp, "purchase_ledger.json"),
                inventory_cache_file=os.path.join(tmp, "inventory_cache.json"),
            )
            backend = AppleDesktopBackend(cfg)
            backend.client.wallet_trade_error = lambda: None  # synthetic CNY session
            g = InventoryGroup(
                market_hash_name="Kilowatt Case",
                market_name_cn="千瓦武器箱",
                app_id=730,
                context_id=2,
                is_commodity=True,
                item_type="武器箱",
                asset_ids=["asset_99"],
                unit_buy_cost_cny=4.00,
            )
            val = backend.engine.evaluate_item(
                g,
                [OrderTier(price_cny=8.00, tier_volume=10, cumulative_volume=10)],
                7.60,
                [],
                None,
            )
            now = dt.datetime(2026, 12, 3, 18, 0, 0)
            backend.engine.recompute_deadline_for_valuation(val, now=now)
            backend.valuations = [val]

            fake_listing = ActiveListing(
                listing_id="L_1001",
                asset_id="asset_99",
                market_hash_name="Kilowatt Case",
                buyer_pays_cny=8.50,
                listed_at=now - dt.timedelta(hours=4),
            )
            with patch.object(
                backend.client, "fetch_my_active_listings", return_value=[fake_listing]
            ), patch.object(
                backend.client, "cancel_market_listing", return_value=(True, "已撤单")
            ) as mock_cancel, patch.object(
                backend.client,
                "sell_item_structured",
                return_value=SellResult(
                    asset_id="asset_99",
                    market_hash_name="Kilowatt Case",
                    success=True,
                    requires_confirmation=True,
                    message="待手机确认",
                    seller_cents=694,
                    buyer_cny=7.99,
                ),
            ) as mock_sell:
                rep = backend.run_deadline_and_pump_patrol(relist_after_cancel=True, now=now)
                self.assertTrue(rep["ok"])
                self.assertEqual(rep["cancelled"], 1)
                self.assertEqual(rep["repriced"], 1)
                mock_cancel.assert_called_once_with("L_1001")
                mock_sell.assert_called_once()
                self.assertLess(rep["actions"][0]["newBuyerCny"], 8.00)

                # A tighter floor must stop the undercut, never raise its price.
                cfg.min_price_cny = 8.00
                mock_sell.reset_mock()
                rep = backend.run_deadline_and_pump_patrol(relist_after_cancel=True, now=now)
                self.assertEqual(rep["cancelled"], 1)
                self.assertEqual(rep["repriced"], 0)
                mock_sell.assert_not_called()

    def test_state_payload_exposes_deadline_matrix_and_forecast(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(
                strategy="DEADLINE",
                target_sell_by_date="2026-12-08",
                config_file=os.path.join(tmp, "config.json"),
                exclusion_file=os.path.join(tmp, "excluded_items.json"),
                listed_assets_file=os.path.join(tmp, "listed_assets.json"),
                purchase_ledger_file=os.path.join(tmp, "purchase_ledger.json"),
                inventory_cache_file=os.path.join(tmp, "inventory_cache.json"),
            )
            backend = AppleDesktopBackend(cfg)
            g = InventoryGroup(
                market_hash_name="2020 RMR Contenders",
                market_name_cn="2020 RMR 竞争组战队胶囊",
                app_id=730,
                context_id=2,
                is_commodity=True,
                item_type="武器箱",
                asset_ids=[],
                cooldown_asset_ids=["c1", "c2"],
                unit_buy_cost_cny=1.31,
            )
            val = backend.engine.evaluate_item(
                g,
                [OrderTier(price_cny=2.03, tier_volume=10, cumulative_volume=10)],
                1.90,
                [],
                None,
            )
            backend.valuations = [val]
            st = backend.get_state_payload()
            self.assertEqual(st["strategy"], "DEADLINE")
            self.assertEqual(st["targetSellByDate"], "2026-12-08")
            item0 = st["items"][0]
            self.assertIn("DEADLINE_pyramid", item0["batchesMatrix"])
            self.assertGreater(item0["forecastUnitDeadlineNet"], 0.0)
            self.assertGreater(item0["forecastCooldownDeadlineNet"], 0.0)


class TestV20Regressions(unittest.TestCase):
    def _cfg(self, tmp: str, **kw) -> AppConfig:
        return AppConfig(
            config_file=os.path.join(tmp, "config.json"),
            exclusion_file=os.path.join(tmp, "excluded_items.json"),
            listed_assets_file=os.path.join(tmp, "listed_assets.json"),
            purchase_ledger_file=os.path.join(tmp, "purchase_ledger.json"),
            inventory_cache_file=os.path.join(tmp, "inventory_cache.json"),
            **kw,
        )

    def _val(self, backend: AppleDesktopBackend, name: str, cn: str):
        g = InventoryGroup(
            market_hash_name=name,
            market_name_cn=cn,
            app_id=730,
            context_id=2,
            is_commodity=True,
            item_type="武器箱",
            asset_ids=["a1", "a2"],
            unit_buy_cost_cny=1.0,
        )
        return backend.engine.evaluate_item(
            g, [OrderTier(price_cny=3.0, tier_volume=10, cumulative_volume=10)], 2.8, [], None
        )

    def test_batch_toggle_self_use_persists_and_updates_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backend = AppleDesktopBackend(self._cfg(tmp))
            backend.valuations = [self._val(backend, "Case A", "箱A"), self._val(backend, "Case B", "箱B")]
            before = backend.get_state_payload()["sellableTotal"]
            self.assertGreater(before, 0)
            n = backend.batch_toggle_self_use(["Case A", "Case B"], True)
            self.assertEqual(n, 2)
            self.assertEqual(backend.get_state_payload()["sellableTotal"], 0)
            from src.storage import PersistenceManager

            excl, _incl, _c = PersistenceManager.load_tri_state_prefs(backend.config.exclusion_file)
            self.assertIn("Case A", excl)
            self.assertIn("Case B", excl)

    def test_save_config_persists_pyramid_and_patrol_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backend = AppleDesktopBackend(self._cfg(tmp))
            backend.save_config_dict({"enable_pyramid": False, "patrol_enabled": True})
            st = backend.get_state_payload()
            self.assertFalse(st["enablePyramid"])
            self.assertTrue(st["patrolEnabled"])
            with open(backend.config.config_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertFalse(data["enable_pyramid"])

    def test_patrol_fails_fast_without_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backend = AppleDesktopBackend(self._cfg(tmp))
            with patch.object(backend.client, "fetch_my_active_listings") as m:
                rep = backend.run_deadline_and_pump_patrol()
            self.assertFalse(rep["ok"])
            m.assert_not_called()

    def test_resolve_resource_path_independent_of_cwd(self) -> None:
        old = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            try:
                os.chdir(tmp)
                p = resolve_resource_path(os.path.join("ui", "apple_stocks_ui.html"))
                self.assertTrue(os.path.exists(p))
            finally:
                os.chdir(old)

    def test_http_run_patrol_and_subsequent_state_serialize_cleanly(self) -> None:
        import threading
        import urllib.request
        from src.apple_server import create_apple_http_server

        with tempfile.TemporaryDirectory() as tmp:
            backend = AppleDesktopBackend(self._cfg(tmp))
            server, port = create_apple_http_server(backend, host="127.0.0.1", port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/run_patrol",
                    data=b'{"relist_after_cancel": true}',
                    headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf_token},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    patrol_data = json.loads(resp.read().decode("utf-8"))
                self.assertFalse(patrol_data["ok"])
                self.assertIn("state", patrol_data)

                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/state", timeout=5
                ) as resp2:
                    self.assertEqual(resp2.status, 200)
                    state_data = json.loads(resp2.read().decode("utf-8"))
                self.assertTrue(state_data["ok"])
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
