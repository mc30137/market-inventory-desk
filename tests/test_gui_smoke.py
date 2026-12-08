#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Smoke tests for steam_autolister_gui.py on a real Windows desktop.

Covers:
  * Steam 15% composite fee inversion (integer-cent boundaries + full sweep)
  * discount-ratio (倒余额折数) math contract
  * excluded_items.json / config.json persistence round-trip
  * Tk main window mount, Treeview population, self-use toggle,
    strategy switch, and Canvas trend-chart rendering

Run:
    python tests/test_gui_smoke.py           (from project root)
    python -m unittest discover -s tests -v
"""

import os
import sys
import tempfile
import unittest

# Make `import steam_autolister_gui` work when launched from tests/ or elsewhere.
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import steam_autolister_gui as gui_mod  # noqa: E402


class TestFeeCalculator(unittest.TestCase):
    def test_buyer_yuan_to_seller_boundaries(self) -> None:
        # Sub-minimum CNY targets clamp safely to 7+7+7=21 fen (¥0.21)
        for sub_yuan in (0.03, 0.15):
            s_cents, s_yuan, b_yuan = gui_mod.SteamFeeCalculator.buyer_yuan_to_seller(
                sub_yuan
            )
            self.assertEqual(s_cents, 7)
            self.assertAlmostEqual(s_yuan, 0.07, places=6)
            self.assertAlmostEqual(b_yuan, 0.21, places=6)

        for target_yuan in (0.21, 0.50, 0.95, 0.96, 0.97, 1.00, 2.27, 5.80, 7.50, 11.34, 100.00):
            s_cents, s_yuan, b_yuan = gui_mod.SteamFeeCalculator.buyer_yuan_to_seller(
                target_yuan
            )
            self.assertGreaterEqual(s_cents, 7)
            self.assertLessEqual(b_yuan, target_yuan + 1e-6)
            self.assertAlmostEqual(s_yuan, s_cents / 100.0, places=6)
            self.assertEqual(
                int(round(b_yuan * 100)),
                gui_mod.SteamFeeCalculator.seller_to_buyer_cents(s_cents),
            )

        # Explicit fee_min_cents=1 (USD mode) still works
        s_usd, _, b_usd = gui_mod.SteamFeeCalculator.buyer_yuan_to_seller(
            0.03, fee_min_cents=1
        )
        self.assertEqual(s_usd, 1)
        self.assertAlmostEqual(b_usd, 0.03, places=6)

    def test_inversion_sweep_matches_forward_formula(self) -> None:
        """For every seller price 7..3000 cents the forward formula must agree."""
        for cents in range(7, 3001):
            buyer = gui_mod.SteamFeeCalculator.seller_to_buyer_cents(cents)
            valve = max(7, int(cents * 0.05 // 1))
            cs2 = max(7, int(cents * 0.10 // 1))
            self.assertEqual(buyer, cents + valve + cs2)

    def test_inversion_is_maximal(self) -> None:
        """Inverted seller price must be the largest one still <= target."""
        for target in range(21, 2001, 7):
            seller, buyer = gui_mod.SteamFeeCalculator.buyer_to_seller_cents(target)
            self.assertLessEqual(buyer, target)
            self.assertGreater(
                gui_mod.SteamFeeCalculator.seller_to_buyer_cents(seller + 1), target
            )


class TestPricingAndPersistence(unittest.TestCase):
    def test_discount_ratio_contract(self) -> None:
        cfg = gui_mod.AppConfig()
        vals = gui_mod.build_demo_valuations(cfg)
        kwh = next(v for v in vals if "Kilowatt" in v.group.market_hash_name)
        # 折数 = cost / net * 10, documented demo value is ~5.39
        ratio = kwh.get_discount_ratio_10("T1", True)
        self.assertAlmostEqual(
            ratio, (kwh.group.unit_buy_cost_cny / kwh.get_unit_seller_net("T1", True)) * 10,
            places=6,
        )
        self.assertLess(ratio, 10.0)

    def test_self_use_exclusion_and_cost_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            excl_path = os.path.join(tmpdir, "excluded_items.json")
            cfg = gui_mod.AppConfig(exclusion_file=excl_path)
            vals = gui_mod.build_demo_valuations(cfg)

            vals[0].group.excluded_self_use = True
            vals[0].group.unit_buy_cost_cny = 4.20
            gui_mod.PersistenceManager.save_user_item_prefs(vals, excl_path)

            loaded_excl, loaded_costs = gui_mod.PersistenceManager.load_user_item_prefs(
                excl_path
            )
            self.assertIn(vals[0].group.market_hash_name, loaded_excl)
            self.assertAlmostEqual(
                loaded_costs[vals[0].group.market_hash_name], 4.20, places=2
            )
            # Items never touched must not leak into the exclusion file.
            self.assertNotIn(vals[1].group.market_hash_name, loaded_excl)

    def test_config_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "config.json")
            cfg = gui_mod.AppConfig(config_file=path)
            cfg.proxy_url = "http://127.0.0.1:7890"
            cfg.strategy = "T14"
            cfg.steam_login_secure = "76561198000000000%7C%7Ctoken"
            gui_mod.PersistenceManager.save_config(cfg)

            loaded = gui_mod.PersistenceManager.load_config(path)
            self.assertEqual(loaded.proxy_url, "http://127.0.0.1:7890")
            self.assertEqual(loaded.strategy, "T14")
            # SteamID must be recovered from steamLoginSecure.
            self.assertEqual(loaded.steam_id, "76561198000000000")


class TestGuiRender(unittest.TestCase):
    def setUp(self) -> None:
        try:
            import tkinter as tk
        except Exception as exc:  # pragma: no cover
            raise unittest.SkipTest(f"tkinter 不可用: {exc}")
        try:
            self.root = tk.Tk()
        except Exception as exc:  # pragma: no cover - headless CI
            raise unittest.SkipTest(f"无法创建 Tk 窗口 (无桌面会话?): {exc}")
        self.root.withdraw()
        self.tk = tk

    def tearDown(self) -> None:
        try:
            self.root.destroy()
        except Exception:
            pass

    def test_window_mount_treeview_and_chart(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = gui_mod.AppConfig(
                config_file=os.path.join(tmpdir, "config.json"),
                exclusion_file=os.path.join(tmpdir, "excluded_items.json"),
            )
            app = gui_mod.SteamAutoListerApp(self.root, cfg)
            app.valuations = gui_mod.build_demo_valuations(cfg)
            app._refresh_all_views()
            self.root.update_idletasks()

            # Self-test fixture loads 6 groups into the Treeview; runtime
            # startup is intentionally empty (demo mode removed).
            self.assertEqual(len(app.tree.get_children()), 6)

            # Toggle self-use exclusion on the selected row
            initial = app.valuations[0].group.excluded_self_use
            app._toggle_selected_self_use()
            self.assertEqual(app.valuations[0].group.excluded_self_use, not initial)
            app._toggle_selected_self_use()  # restore
            self.assertEqual(app.valuations[0].group.excluded_self_use, initial)

            # Strategy switch T1 -> T14
            app.var_strategy.set("T14")
            app._on_strategy_change()
            self.assertEqual(app.config.strategy, "T14")

            # Canvas chart renders, with and without hover crosshair
            app._draw_trend_chart()
            base_items = len(app.chart_canvas.find_all())
            self.assertGreater(base_items, 10)
            app._draw_trend_chart(hover_x=180)
            self.assertGreater(len(app.chart_canvas.find_all()), base_items)
            self.assertIn("成交价", app.lbl_chart_hover.cget("text"))

            # KPI cards were populated (no placeholder zeros left)
            self.assertIn("¥", app.kpi_net_balance[0].cget("text"))
            self.assertIn("折", app.kpi_discount_ratio[0].cget("text"))

            # Selecting every row must not raise (chart/tier edge cases)
            for i in range(len(app.valuations)):
                app.selected_idx = i
                app._update_right_inspector()
            self.root.update_idletasks()


if __name__ == "__main__":
    unittest.main(verbosity=2)
