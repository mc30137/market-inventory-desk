"""v3.1 tests: listing duration display and smart stale-listing markdown repricing."""

import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.apple_server import AppleDesktopBackend
from src.listing_patrol_mixin import (
    ActiveListing,
    compute_stale_markdown_plan,
    format_listing_age_cn,
)
from src.models import (
    AppConfig,
    InventoryGroup,
    ItemValuation,
    MarketMetrics,
    OrderTier,
    SellResult,
    SteamFeeCalculator,
)
from src.storage import ListedAssetLedger, PersistenceManager


class TestFormatListingAgeCn(unittest.TestCase):
    def test_valid_and_invalid_durations(self):
        self.assertEqual(format_listing_age_cn(None), "")
        self.assertEqual(format_listing_age_cn(-1.0), "")
        self.assertEqual(format_listing_age_cn("bad"), "")
        self.assertEqual(format_listing_age_cn(0.25), "15分钟")
        self.assertEqual(format_listing_age_cn(0.25, estimated=True), "约15分钟")
        self.assertEqual(format_listing_age_cn(5.0), "5小时")
        self.assertEqual(format_listing_age_cn(24.0), "1天")
        self.assertEqual(format_listing_age_cn(30.0), "1天6小时")
        self.assertEqual(format_listing_age_cn(72.0), "3.0天")
        self.assertEqual(format_listing_age_cn(96.0, estimated=True), "约4.0天")


class TestComputeStaleMarkdownPlan(unittest.TestCase):
    def test_normal_listing_under_threshold(self):
        plan = compute_stale_markdown_plan(
            listed_buyer_cny=120.0,
            age_hours=48.0,
            current_ask1_cny=100.0,
            current_bid1_cny=90.0,
            stale_days=3.0,
        )
        self.assertFalse(plan["is_stale"])
        self.assertEqual(plan["stage"], "normal")
        self.assertFalse(plan["should_reprice"])

    def test_mild_stale_overpriced_converges_to_t1_or_ask1(self):
        plan = compute_stale_markdown_plan(
            listed_buyer_cny=120.0,
            age_hours=80.0,
            current_ask1_cny=100.0,
            current_bid1_cny=90.0,
            t1_buyer_cny=99.0,
            stale_days=3.0,
            unit_buy_cost_cny=70.0,
        )
        self.assertTrue(plan["is_stale"])
        self.assertEqual(plan["stage"], "stale")
        self.assertTrue(plan["should_reprice"])
        expected_99 = SteamFeeCalculator.buyer_yuan_to_seller(99.0)[2]
        self.assertEqual(plan["suggested_buyer_cny"], expected_99)
        self.assertLess(plan["net_delta_cny"], 0.0)
        self.assertGreater(plan["suggested_discount_10"], plan["current_discount_10"])

    def test_mild_stale_at_ask1_steps_gently_and_respects_bid1_floor(self):
        plan = compute_stale_markdown_plan(
            listed_buyer_cny=100.0,
            age_hours=80.0,
            current_ask1_cny=100.0,
            current_bid1_cny=99.98,
            stale_days=3.0,
        )
        self.assertTrue(plan["should_reprice"])
        self.assertGreaterEqual(plan["suggested_buyer_cny"], 99.99)
        self.assertLess(plan["suggested_buyer_cny"], 100.0)

    def test_deep_stale_reaches_deep_stage(self):
        plan = compute_stale_markdown_plan(
            listed_buyer_cny=100.0,
            age_hours=8.0 * 24.0,
            current_ask1_cny=100.0,
            current_bid1_cny=90.0,
            stale_days=3.0,
        )
        self.assertTrue(plan["is_stale"])
        self.assertEqual(plan["stage"], "deep_stale")
        self.assertTrue(plan["should_reprice"])
        self.assertLess(plan["suggested_buyer_cny"], 100.0)
        self.assertGreater(plan["suggested_buyer_cny"], 90.0)

    def test_blocked_by_reservation_floor(self):
        plan = compute_stale_markdown_plan(
            listed_buyer_cny=105.0,
            age_hours=80.0,
            current_ask1_cny=100.0,
            current_bid1_cny=90.0,
            stale_days=3.0,
            reservation_floor_cny=102.0,
        )
        self.assertTrue(plan["is_stale"])
        self.assertFalse(plan["should_reprice"])
        self.assertTrue(plan["blocked_by_floor"])
        self.assertIn("心理底价", plan["blocked_reason"])

    def test_blocked_by_pump_or_placeholder_quote(self):
        pump_plan = compute_stale_markdown_plan(
            listed_buyer_cny=120.0,
            age_hours=96.0,
            current_ask1_cny=100.0,
            is_pump=True,
        )
        self.assertFalse(pump_plan["should_reprice"])
        self.assertIn("熔断", pump_plan["blocked_reason"])

        placeholder_plan = compute_stale_markdown_plan(
            listed_buyer_cny=120.0,
            age_hours=96.0,
            current_ask1_cny=100.0,
            quote_is_placeholder=True,
        )
        self.assertFalse(placeholder_plan["should_reprice"])
        self.assertIn("缺少真实", placeholder_plan["blocked_reason"])


class TestAppleDesktopBackendStaleReprice(unittest.TestCase):
    def _make_backend(self, tmp_dir: str, *, min_acceptable: float = None) -> AppleDesktopBackend:
        cfg = AppConfig(
            steam_id="76561198000000001",
            session_id="sess123",
            steam_login_secure="76561198000000001||jwt",
            stale_reprice_days=3.0,
            min_acceptable_price_cny=min_acceptable,
            config_file=os.path.join(tmp_dir, "config.json"),
            listed_assets_file=os.path.join(tmp_dir, "listed_assets.json"),
            purchase_ledger_file=os.path.join(tmp_dir, "purchases.json"),
            inventory_cache_file=os.path.join(tmp_dir, "inventory_cache.json"),
        )
        PersistenceManager.save_config(cfg)
        return AppleDesktopBackend(cfg)

    def _make_valuation(
        self,
        hash_name: str,
        *,
        ask1: float = 100.0,
        bid1: float = 90.0,
        t1_buyer: float = 98.0,
        unit_cost: float = 70.0,
        is_pump: bool = False,
        placeholder: bool = False,
    ) -> ItemValuation:
        g = InventoryGroup(
            market_hash_name=hash_name,
            market_name_cn=hash_name,
            app_id=730,
            context_id=2,
            is_commodity=False,
            item_type="步枪",
            asset_ids=["a1"],
            unit_buy_cost_cny=unit_cost,
        )
        m = SimpleNamespace(
            ask1_cny=ask1,
            bid1_cny=bid1,
            tiers=[OrderTier(price_cny=ask1, tier_volume=5, cumulative_volume=5)],
            daily_volume_7d=20.0,
            vwap_7d=ask1,
            regime="NORMAL",
        )
        v = SimpleNamespace(
            group=g,
            metrics=m,
            effective_cost_cny=unit_cost,
            t1_buyer_cny=t1_buyer,
            t14_buyer_cny=t1_buyer,
            deadline_date="",
            deadline_buyer_cny=0.0,
            below_reservation_price=False,
            halted_by_circuit_breaker=is_pump,
            quote_is_placeholder=placeholder,
            cached_at=time.time(),
            quote_source="orderbook",
        )
        return v

    def test_collect_my_listings_exact_vs_ledger_fallback_and_tier_summary(self):
        with tempfile.TemporaryDirectory() as td:
            be = self._make_backend(td)
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            h = "AK-47 | Redline (Field-Tested)"
            lid1 = "4920010000000000001"
            lid2 = "4920010000000000002"

            # a2 has no Steam listed_at -> falls back to listed_ledger (1 day ago -> estimated)
            be.listed_ledger.mark_listed(
                asset_id="a2",
                market_hash_name=h,
                seller_cents=8696,
                buyer_cny=100.0,
                listing_id=lid2,
            )
            with be.listed_ledger._lock:
                be.listed_ledger.listed["a2"]["listed_at"] = time.time() - 86400.0
                be.listed_ledger.save()

            be.active_market_listings = [
                ActiveListing(
                    listing_id=lid1,
                    asset_id="a1",
                    market_hash_name=h,
                    buyer_pays_cny=100.0,
                    seller_receives_cny=86.96,
                    listed_at=now_utc - timedelta(days=5),
                    status="listed",
                ),
                ActiveListing(
                    listing_id=lid2,
                    asset_id="a2",
                    market_hash_name=h,
                    buyer_pays_cny=100.0,
                    seller_receives_cny=86.96,
                    listed_at=None,
                    status="listed",
                ),
            ]
            by_hash = be._collect_my_listings_by_hash()
            entries = by_hash[h]
            e1 = [e for e in entries if e["listingId"] == lid1][0]
            e2 = [e for e in entries if e["listingId"] == lid2][0]
            self.assertFalse(e1["listedAtEstimated"])
            self.assertGreater(e1["ageHours"], 115.0)
            self.assertTrue(e2["listedAtEstimated"])
            self.assertAlmostEqual(e2["ageDays"], 1.0, delta=0.2)

            summary = be._build_my_listing_summary(
                h,
                current_ask1_cny=90.0,
                t1_buyer_cny=89.0,
                bid1_cny=80.0,
                unit_buy_cost_cny=60.0,
                by_hash_cache=by_hash,
                quote_is_placeholder=False,
            )
            self.assertEqual(summary["myStaleCount"], 1)
            self.assertEqual(summary["myStaleListingIds"], [lid1])
            self.assertEqual(summary["myStaleStage"], "stale")
            self.assertEqual(len(summary["myListingTiers"]), 1)
            tier = summary["myListingTiers"][0]
            self.assertEqual(tier["staleCount"], 1)
            self.assertEqual(tier["staleListingIds"], [lid1])
            expected_89 = SteamFeeCalculator.buyer_yuan_to_seller(89.0)[2]
            self.assertEqual(tier["staleSuggestedBuyerCny"], expected_89)
            self.assertIn("天", tier["ageText"])

    def test_reprice_stale_action_recomputes_server_price(self):
        with tempfile.TemporaryDirectory() as td:
            be = self._make_backend(td)
            be.client.wallet_trade_error = lambda: None  # synthetic CNY session
            h = "AK-47 | Redline (Field-Tested)"
            lid = "4920010000000000003"
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            be.active_market_listings = [
                ActiveListing(
                    listing_id=lid,
                    asset_id="a_old",
                    market_hash_name=h,
                    buyer_pays_cny=120.0,
                    seller_receives_cny=104.35,
                    listed_at=now_utc - timedelta(days=4),
                    status="listed",
                )
            ]
            be.valuations = [
                self._make_valuation(h, ask1=100.0, bid1=90.0, t1_buyer=98.0, unit_cost=70.0)
            ]
            be._ensure_wallet_fee_synced = MagicMock()
            be.client.cancel_market_listing = MagicMock(return_value=(True, "ok"))
            expected_cents, expected_net, expected_buyer = SteamFeeCalculator.buyer_yuan_to_seller(98.0)
            be.client.sell_item_structured = MagicMock(
                return_value=SellResult(
                    asset_id="a_old",
                    market_hash_name=h,
                    success=True,
                    seller_cents=expected_cents,
                    buyer_cny=expected_buyer,
                    requires_confirmation=False,
                    message="已上架",
                )
            )
            res = be.reprice_or_cancel_my_listings(
                hash_name=h,
                listing_ids=[lid],
                action="reprice_stale",
                target_buyer_cny=1.0,  # Ignored by server recompute
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["repriced"], 1)
            self.assertEqual(res["newBuyerCny"], expected_buyer)
            self.assertIn(f"¥{expected_buyer:.2f}", res["message"])
            self.assertNotIn("¥0.00", res["message"])
            called_kwargs = be.client.sell_item_structured.call_args.kwargs
            self.assertEqual(called_kwargs["seller_cents"], expected_cents)

    def test_patrol_reprices_exact_overdue_and_skips_estimated_or_floor_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            be = self._make_backend(td)
            be.client.wallet_trade_error = lambda: None  # synthetic CNY session
            h = "M4A1-S | Printstream (Field-Tested)"
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            lid_exact = "4920010000000000010"
            lid_est = "4920010000000000011"

            listing_exact = ActiveListing(
                listing_id=lid_exact,
                asset_id="a_exact",
                market_hash_name=h,
                buyer_pays_cny=100.0,
                listed_at=now_utc - timedelta(days=4),
                status="listed",
            )
            listing_est_only = ActiveListing(
                listing_id=lid_est,
                asset_id="a_est",
                market_hash_name=h,
                buyer_pays_cny=100.0,
                listed_at=None,
                status="listed",
            )
            be.valuations = [
                self._make_valuation(h, ask1=100.0, bid1=90.0, t1_buyer=98.0, unit_cost=70.0)
            ]
            be._ensure_wallet_fee_synced = MagicMock()
            be.client.fetch_my_active_listings = MagicMock(
                return_value=[listing_exact, listing_est_only]
            )
            be.client.cancel_market_listing = MagicMock(return_value=(True, "ok"))
            be.client.sell_item_structured = MagicMock(
                return_value=SellResult(
                    asset_id="a_exact",
                    market_hash_name=h,
                    success=True,
                    seller_cents=8522,
                    buyer_cny=98.0,
                    requires_confirmation=False,
                    message="已上架",
                )
            )
            res = be.run_deadline_and_pump_patrol(relist_after_cancel=True)
            self.assertTrue(res["ok"])
            self.assertEqual(res["cancelled"], 1)
            self.assertEqual(res["repriced"], 1)
            be.client.cancel_market_listing.assert_called_once_with(lid_exact)

            # Now test floor-blocked overdue listing: must NOT be cancelled at all
            be_floor = self._make_backend(td, min_acceptable=102.0)
            be_floor.client.wallet_trade_error = lambda: None  # synthetic CNY session
            be_floor._ensure_wallet_fee_synced = MagicMock()
            be_floor.valuations = [
                self._make_valuation(h, ask1=100.0, bid1=90.0, t1_buyer=98.0, unit_cost=70.0)
            ]
            be_floor.client.fetch_my_active_listings = MagicMock(return_value=[listing_exact])
            be_floor.client.cancel_market_listing = MagicMock(return_value=(True, "ok"))
            res_floor = be_floor.run_deadline_and_pump_patrol(relist_after_cancel=True)
            self.assertTrue(res_floor["ok"])
            self.assertEqual(res_floor["cancelled"], 0)
            be_floor.client.cancel_market_listing.assert_not_called()

    def test_stale_reprice_days_config_roundtrip_and_clamp(self):
        with tempfile.TemporaryDirectory() as td:
            be = self._make_backend(td)
            be.save_config_dict({"stale_reprice_days": 5.5})
            self.assertEqual(be.config.stale_reprice_days, 5.5)
            reloaded = PersistenceManager.load_config(be.config.config_file)
            self.assertEqual(reloaded.stale_reprice_days, 5.5)

            be.save_config_dict({"stale_reprice_days": 0.1})
            self.assertEqual(be.config.stale_reprice_days, 0.5)
            be.save_config_dict({"stale_reprice_days": 999})
            self.assertEqual(be.config.stale_reprice_days, 90.0)

    def test_ui_html_contains_stale_controls_and_escaped_age_tag(self):
        ui_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)), "ui", "apple_stocks_ui.html"
        )
        with open(ui_path, encoding="utf-8") as f:
            html = f.read()
        for token in (
            'id="btnSortMyListedByAge"',
            'id="btnRepriceAllStale"',
            'id="cfgStaleRepriceDays"',
            "escapeHtml(ageText)",
            '"reprice_stale"',
            "btn-tier-stale-reprice",
            '"deep_stale"',
            '"stale"',
        ):
            self.assertIn(token, html)


if __name__ == "__main__":
    unittest.main()
