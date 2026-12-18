"""Offline pricing examples from the v3.4 roadmap. No account or network."""
import datetime as dt
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from src.apple_server import AppleDesktopBackend
from src.batch_sell_flow import BatchSellCoordinator
from src.models import (
    AppConfig, InventoryGroup, ItemValuation, OrderBookTiers, OrderTier,
    PricePoint, SellResult, SteamFeeCalculator,
)
from src.pricing import SmartPricingEngine
from src.steam_client import SteamClient


class PricingQualityTests(unittest.TestCase):
    local = dt.datetime(2026, 12, 18, 12)
    utc = local.astimezone(dt.timezone.utc).replace(tzinfo=None)

    def setUp(self):
        self.config = AppConfig()
        self.engine = SmartPricingEngine(self.config)
        self.ledger = Mock()
        self.ledger.get_blocked_asset_ids.return_value = set()
        self.coordinator = BatchSellCoordinator(None, self.ledger, self.config)

    def history(self, prices, volume=100):
        return [
            PricePoint(self.utc - dt.timedelta(days=i, hours=1), price, volume)
            for i, price in enumerate(reversed(prices))
        ]

    def quote(self, bid=88, qty=25, hours=6, history=None, ask=100, tiers=None):
        self.config.target_sell_by_date = str(self.local + dt.timedelta(hours=hours))
        group = InventoryGroup("case", "箱", 730, 2, True, "case", [str(i) for i in range(qty)])
        if tiers is None:
            tiers = [OrderTier(ask, 20, 20)]
        if history is None:
            history = self.history([ask] * 14)
        return self.engine.evaluate_item(group, tiers, bid, history, now=self.utc)

    def check_plan(self, val, count, strategy="DEADLINE"):
        batches = val.get_active_batches(strategy, True)
        plan, _ = self.coordinator.build_plan([val], strategy, True)
        self.assertEqual(len(plan), count)
        self.assertEqual(
            [(aid, batch.seller_receives_cents) for _, batch, aid in plan],
            [(aid, batch.seller_receives_cents) for batch in batches for aid in batch.asset_ids],
        )
        for batch in batches:
            self.assertEqual(
                SteamFeeCalculator.seller_to_buyer_cents(batch.seller_receives_cents),
                round(batch.buyer_pays_cny * 100),
            )
            self.assertEqual(batch.seller_receives_cents / 100, batch.seller_receives_cny)

    def test_cent_at_88_percent_does_not_reprice_whole_batch(self):
        left, right = self.quote(87.99), self.quote(88.00)
        self.assertGreaterEqual(right.deadline_buyer_cny, left.deadline_buyer_cny)
        for val in (left, right):
            self.assertGreaterEqual(val.deadline_buyer_cny, 99.98)
            self.assertEqual(val.deadline_buyer_cny, val.batches_deadline[0].buyer_pays_cny)
            self.assertNotIn("必出", val.deadline_reason)
            self.check_plan(val, 25)

    def test_one_trade_cannot_force_bid_pricing(self):
        none = self.quote(90, qty=1, hours=36, history=[])
        one = self.quote(90, qty=1, hours=36, history=self.history([100], 1))
        self.assertEqual(none.deadline_buyer_cny, one.deadline_buyer_cny)
        self.assertGreaterEqual(one.deadline_buyer_cny, 99.98)
        self.assertEqual(none.metrics.history_status, "unavailable")
        self.assertEqual(one.metrics.history_status, "sparse")
        self.assertEqual(none.metrics.daily_volume_7d, 0)
        self.check_plan(one, 1)

    def test_thin_rally_is_not_extrapolated_into_ladder(self):
        prices = [90] * 7 + [96, 98, 100]
        thin = self.quote(90, qty=1, hours=120, history=self.history(prices, 1))
        liquid = self.quote(90, qty=1, hours=120, history=self.history(prices))
        self.assertLess(thin.t14_buyer_cny, liquid.t14_buyer_cny)
        self.assertEqual(thin.metrics.history_status, "sparse")
        self.assertIn("低置信度", thin.t14_reason)
        self.assertEqual(thin.t14_buyer_cny, thin.t1_buyer_cny)
        self.assertEqual(liquid.metrics.history_status, "sufficient")
        self.assertEqual((liquid.t1_buyer_cny, liquid.t14_buyer_cny), (101.98, 119.88))
        multi = self.quote(90, qty=12, hours=24*15, history=self.history(prices, 1))
        for strategy in ("T14", "DEADLINE"):
            self.check_plan(multi, 12, strategy)
            self.assertEqual(len(multi.get_active_batches(strategy, True)), 1)

    def book(self, bid=88, depth=25, ask=100):
        return OrderBookTiers([OrderTier(ask, 20, 20)], bid, depth)

    def test_scan_entire_bid_range_with_and_without_depth(self):
        # Sweep buyer cents across the old cliff, the spread cap and crossed quotes.
        for depth in (0, 24, 25):
            val = self.quote(tiers=self.book(depth=depth))
            last = 0
            for cents in range(1, 10002):
                val.metrics.bid1_cny = cents / 100
                self.engine.recompute_deadline_for_valuation(val, now=self.local)
                actual = round(val.deadline_buyer_cny * 100)
                self.assertGreaterEqual(actual, max(last, 9998, min(10000, cents)))
                self.assertLessEqual(actual, 10000)
                self.assertEqual(val.batches_deadline[0].buyer_pays_cny, val.deadline_buyer_cny)
                last = actual

    def test_time_and_depth_budget_and_cap(self):
        self.assertEqual(self.quote(tiers=self.book(depth=24)).deadline_buyer_cny, 99.99)
        self.assertEqual(self.quote(tiers=self.book()).deadline_buyer_cny, 99.98)
        self.assertEqual(self.quote(90, tiers=self.book(88)).deadline_buyer_cny, 99.99)
        self.assertEqual(self.quote(99.99, tiers=self.book(99.99)).deadline_buyer_cny, 99.99)
        self.assertEqual(self.quote(0).metrics.bid1_cny, 0)
        self.assertEqual(self.quote(history=[], tiers=self.book()).deadline_buyer_cny, 99.99)
        self.config.max_listings_per_item = 5
        limited = self.quote(qty=12, tiers=self.book(depth=5))
        self.assertEqual(limited.deadline_buyer_cny, 99.98)
        self.check_plan(limited, 5)

    def test_deadline_boundaries_do_not_jump_down_with_more_time(self):
        prices = [90] * 7 + [96, 98, 100]
        # qty=1 eliminates the absorption correction for this liquid sample.
        previous = 0
        for hours in (-1, 0, 6, 12, 1.8*24, 3*24, 11*24, 14*24):
            around = []
            for seconds in (-1, 0, 1):
                val = self.quote(90, qty=1, history=self.history(prices),
                                 tiers=self.book(90), hours=hours + seconds/3600)
                self.assertGreaterEqual(val.deadline_buyer_cny, previous)
                self.assertLessEqual(val.deadline_buyer_cny, val.t14_buyer_cny)
                self.check_plan(val, 1)
                previous = val.deadline_buyer_cny
                around.append(previous)
            self.assertLessEqual(round((max(around)-min(around))*100), 1)
        self.assertEqual(previous, val.t14_buyer_cny)

    def test_fee_steps_do_not_cause_extra_markdown(self):
        self.config.min_price_cny = 0.0  # isolate wallet steps from the default ¥0.50 floor
        for step in (1, 5):
            with patch.object(SteamFeeCalculator, "DEFAULT_CURRENCY_INCREMENT_CENTS", step):
                for seller in range(7, 225, step):
                    ask = SteamFeeCalculator.seller_to_buyer_cents(seller) / 100
                    val = self.quote(0, ask=ask)
                    self.assertGreaterEqual(round(val.deadline_buyer_cny*100), round(ask*100)-1)
                    self.assertLessEqual(val.deadline_buyer_cny, ask)
                    self.check_plan(val, 25)

    def test_halts_and_cooldown_do_not_enter_plan(self):
        for v in (self.quote(tiers=[]), self.quote(history=self.history([60]*14))):
            self.assertFalse(v.get_active_batches("DEADLINE", True))
            self.check_plan(v, 0)
        val = self.quote()
        val.group.cooldown_asset_ids = val.group.asset_ids
        val.group.asset_ids = []
        val.group.cooldown_until = "2026-12-20"
        self.engine.recompute_deadline_for_valuation(val, now=self.local)
        self.assertTrue(val.deadline_missed_by_cooldown)
        self.check_plan(val, 0)

    def test_cached_depth_expires_and_floor_rechecked(self):
        self.config.min_price_cny = 99.99
        val = self.quote(tiers=self.book())
        self.assertEqual(val.deadline_buyer_cny, 99.98)
        self.assertTrue(val.deadline_below_reservation)
        self.check_plan(val, 0)
        self.check_plan(val, 25, "T1")
        cache = val.to_cache_dict()
        self.assertNotIn("bid1_volume", cache["metrics"])
        cache["metrics"]["bid1_volume"] = 100
        restored = ItemValuation.from_cache_dict(cache, val.group)
        self.assertEqual(restored.metrics.bid1_volume, 0)
        self.engine.recompute_deadline_for_valuation(restored, now=self.local)
        self.assertEqual(restored.deadline_buyer_cny, 99.99)
        self.assertFalse(restored.deadline_below_reservation)
        self.check_plan(restored, 25)

    def backend(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for attr in ("config_file", "exclusion_file", "listed_assets_file",
                     "purchase_ledger_file", "inventory_cache_file"):
            setattr(self.config, attr, str(Path(directory.name, attr + ".json")))
        return AppleDesktopBackend(self.config)

    def test_buy_quantity_from_same_response_only(self):
        client = SteamClient(self.config)
        for rows, expected in (([8800, 7, 8700, 99], 7), ([], 0), ([8800], 0),
                               ([8700, 30], 0), (["8800", "8"], 8),
                               ([8800, True], 0), ([8800, 2.7], 0), ([8800, -1], 0)):
            data = dict(eCurrency=23, rgCompactSellOrders=[10000, 1000],
                        rgCompactBuyOrders=rows, amtMaxBuyOrder=8800)
            with patch.object(client, "_query_action", return_value=dict(success=True, data=data)):
                tiers, bid = client.fetch_orderbook("case")
            self.assertEqual(bid, 88)
            self.assertEqual(self.quote(bid, tiers=tiers).metrics.bid1_volume, expected)

    def test_history_outcome_and_cache_timestamps(self):
        backend = self.backend()
        with patch.object(backend.client, "_query_action", return_value={"success": True, "prices": []}):
            empty, stamp, fresh = backend._resolve_history("case")
        self.assertEqual((stamp, fresh), (0, False))
        self.assertEqual(self.quote(history=empty).metrics.history_status, "no_trades")
        old = self.history([100]*14)
        with patch.object(backend, "_stored_history", return_value=old), \
             patch.object(backend.client, "fetch_history", side_effect=TimeoutError):
            fallback, stamp, fresh = backend._resolve_history("case")
        self.assertEqual((fallback, stamp, fresh), (old, 0, False))
        self.assertEqual(self.quote(history=fallback).metrics.history_status, "unavailable")
        with patch.object(backend.client, "fetch_history", return_value=old[:1]):
            single, stamp, fresh = backend._resolve_history("case")
        self.assertEqual((stamp, fresh), (0, False))
        self.assertEqual(self.quote(history=single).metrics.history_status, "sparse")

    def test_deadline_ui_plan_and_preflight_agree(self):
        self.config.strategy = "DEADLINE"
        backend = self.backend()
        v = self.quote(tiers=self.book())
        backend.valuations = [v]
        item = backend.get_state_payload()["items"][0]
        self.assertEqual((item["bid1Volume"], item["historyStatus"]), (25, "sufficient"))
        for pyramid in (True, False):
            self.config.enable_pyramid = pyramid
            batch = item["batchesMatrix"]["DEADLINE_" + ("pyramid" if pyramid else "flat")][0]
            plan, _ = backend.batch_coordinator.build_plan([v], "DEADLINE", pyramid)
            self.assertEqual(batch["count"], len(plan))
            self.assertEqual(batch["buyerYuan"], v.deadline_buyer_cny)
            for val, row, aid in plan:
                self.assertEqual(batch["sellerCents"], row.seller_receives_cents)
                self.assertIsNone(backend._preflight_batch_sell_item(val, row, aid, "DEADLINE"))

        # If another refresh changes the proposal while the queue is running,
        # the prior seller amount must be rejected before any POST.
        backend.valuations = [self.quote(99.99, tiers=self.book(99.99))]
        self.assertIn("报价已变化", backend._preflight_batch_sell_item(val, row, aid, "DEADLINE"))

    def test_mocked_submission_uses_net_cents_once_and_locks_unknown_result(self):
        backend = self.backend()
        v = self.quote(88, qty=1)
        backend.valuations = [v]
        worker = backend.batch_coordinator
        plan, _ = worker.build_plan([v], "DEADLINE", True)
        _, batch, aid = plan[0]
        result = SellResult(
            asset_id=aid, market_hash_name="case", success=False, outcome_unknown=True,
            seller_cents=8696, buyer_cny=99.99, message="offline fixture",
        )
        with patch.object(backend.client, "sell_item_structured", return_value=result) as send:
            worker._sell_one(v, batch, aid, "DEADLINE")
            send.assert_called_once_with(aid, 8696, "case", 99.99, app_id=730, context_id=2)
            self.assertEqual(worker.build_plan([v], "DEADLINE", True)[0], [])
            self.assertTrue(backend.listed_ledger.is_blocked(aid))

    def test_legacy_cache_cannot_restore_old_cliff_or_rally_premium(self):
        prices = [90] * 7 + [96, 98, 100]
        v = self.quote(history=self.history(prices))
        cache = v.to_cache_dict()
        del cache["metrics"]["history_status"]
        cache["deadline_buyer_cny"] = 88
        cache["batches_deadline"][0]["buyer"] = 88
        restored = ItemValuation.from_cache_dict(cache, v.group)
        self.assertEqual(restored.metrics.bid1_cny, 0)
        self.assertFalse(restored.get_active_batches("DEADLINE", True))
        self.assertEqual(restored.t14_buyer_cny, restored.t1_buyer_cny)
        self.assertEqual(len(restored.batches_t14), 1)
        self.engine.recompute_deadline_for_valuation(restored, now=self.local)
        self.assertEqual(restored.deadline_buyer_cny, 99.99)
        self.check_plan(restored, 25)

    def test_no_downward_jump_when_ask_is_between_wallet_steps(self):
        self.config.min_price_cny = 0.0
        with patch.object(SteamFeeCalculator, "DEFAULT_CURRENCY_INCREMENT_CENTS", 5):
            for ask in (0.26, 0.33, 5.01, 10.01):
                last = 0
                for hours in (0, 6, 7, 12, 43.2, 44, 48, 72, 264):
                    v = self.quote(bid=0, ask=ask, hours=hours, qty=1)
                    self.assertGreaterEqual(v.deadline_buyer_cny, max(last, ask - 0.01))
                    if v.deadline_buyer_cny > ask:
                        self.assertIn("步长", v.deadline_reason)
                    self.check_plan(v, 1)
                    last = v.deadline_buyer_cny

    def test_concentrated_and_stale_samples_do_not_prove_liquidity(self):
        recent = self.history([98, 99, 100])
        concentrated = [PricePoint(self.utc-dt.timedelta(hours=i), 100, 100) for i in range(5)]
        for points in (concentrated, self.history([100]*7)[2:],
                       recent[:2] + [PricePoint(self.utc+dt.timedelta(days=1), 200, 2000)]):
            v = self.quote(history=points)
            self.assertEqual(v.metrics.history_status, "sparse")
            self.assertEqual(v.deadline_buyer_cny, 99.99)

    def test_app_id_and_locked_assets_survive_batch_filtering(self):
        v = self.quote(qty=4)
        v.group.app_id = 570
        v.group.trade_protected_asset_ids = ["1"]
        v.group.cooldown_asset_ids = ["2"]
        v.group.asset_ids.remove("3")
        self.check_plan(v, 1)
        self.assertEqual(v.get_active_batches("DEADLINE", True)[0].asset_ids, ["0"])
        self.config.min_price_cny = 100.0
        self.assertFalse(self.coordinator.build_plan([v], "DEADLINE", True)[0])

    def test_missing_ask_is_blocked_even_with_manual_override(self):
        val = self.quote(tiers=[])
        val.override_buyer_cny = 101
        val.reservation_floor_cny = 1
        self.assertFalse(val.override_allowed())
        self.check_plan(val, 0)

    def test_dota_and_cs2_use_same_cent_boundaries(self):
        v = self.quote(88, tiers=self.book())
        v.group.app_id = 570
        v.group.target_sell_by_date = str(self.local + dt.timedelta(hours=36))
        self.engine.recompute_deadline_for_valuation(v, self.utc.replace(tzinfo=dt.timezone.utc))
        self.assertEqual(v.deadline_effective_days, 1.5)
        self.assertEqual(v.deadline_buyer_cny, 99.99)
        self.check_plan(v, 25)

    @unittest.skipUnless(shutil.which("node"), "Node is required to exercise the UI helpers")
    def test_frontend_uses_actual_matrix_and_limits_simulated_ladders(self):
        backend = self.backend()
        thin = self.quote(90, 12, 120, self.history([90]*7 + [96, 98, 100], 1))
        backend.valuations = [thin]
        item = backend.get_state_payload()["items"][0]
        html = (Path(__file__).resolve().parents[1] / "ui/apple_stocks_ui.html").read_text(encoding="utf8")
        helpers = html[html.index("function currentBatchKey("):html.index("function getCooldownForecast(")]
        bid = html[html.index("function formatBestBid("):html.index("function renderDetailPanel(")]
        script = helpers + bid + """
        const item = JSON.parse(require("fs").readFileSync(0, "utf8"));
        const state = { strategy: "DEADLINE", enablePyramid: true };
        const assert = require("assert");
        const buyerYuanToSeller = buyerYuan => ({buyerYuan});
        assert.deepStrictEqual(buildPyramidBatches(item), item.batchesMatrix.DEADLINE_pyramid);
        assert.strictEqual(formatBestBid({bid1:0}), "暂无");
        assert.ok(formatBestBid(item).includes("深度未知"));
        assert.ok(formatBestBid({bid1:88, bid1Volume:25}).includes("25 件"));
        assert.strictEqual(buildPyramidBatchesLocal(item).length, 1);
        state.strategy = "T14";
        assert.strictEqual(buildPyramidBatchesLocal(item).length, 1);
        """
        subprocess.run(["node", "-e", script], input=json.dumps(item), text=True, check=True, timeout=10)
