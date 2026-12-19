#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression suite for all 19 findings from the Codex gpt-6.3-astra review."""

import datetime as dt
import http.cookiejar
import json
import os
import pathlib
import tempfile
import threading
import time
import unittest
from unittest import mock

import src.apple_server as apple_server
from src.batch_sell_flow import BatchSellCoordinator
from src.buff_sync import PurchaseLedger, PurchaseOrderRecord
from src.models import AppConfig, InventoryGroup, OrderTier, PricePoint, SellResult
from src.pricing import SmartPricingEngine
from src.steam_client import SteamClient
from src.storage import ListedAssetLedger, PersistenceManager


PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _make_cfg(tmpdir: str, steam_id: str = "76561198000000001") -> AppConfig:
    return AppConfig(
        steam_id=steam_id,
        steam_login_secure=f"{steam_id}||tokA",
        session_id="0123456789abcdef01234567",
        config_file=os.path.join(tmpdir, "config.json"),
        exclusion_file=os.path.join(tmpdir, "excluded_items.json"),
        inventory_cache_file=os.path.join(tmpdir, "inventory_cache.json"),
        listed_assets_file=os.path.join(tmpdir, "listed_assets.json"),
        purchase_ledger_file=os.path.join(tmpdir, "purchase_ledger.json"),
    )


class TestCodexP0Findings(unittest.TestCase):
    def test_p0_01_all_failed_quote_never_publishes_fake_10_or_enters_batch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp)
            backend = apple_server.AppleDesktopBackend(cfg)
            grp = InventoryGroup(
                market_hash_name="AWP | Dragon Lore (Factory New)",
                market_name_cn="AWP | 巨龙传说",
                app_id=730,
                context_id=2,
                is_commodity=False,
                item_type="狙击步枪",
                asset_ids=["asset_dlore_1"],
            )
            with mock.patch.object(backend.client, "fetch_inventory_groups", return_value=[grp]), \
                 mock.patch.object(backend.client, "fetch_history", return_value=[]), \
                 mock.patch.object(backend.client, "fetch_orderbook", side_effect=RuntimeError("timeout")), \
                 mock.patch.object(backend.client, "fetch_price_overview", side_effect=RuntimeError("429")), \
                 mock.patch.object(backend.client, "fetch_wallet_fee_info", return_value=False):
                ok, msg = backend.fetch_real_inventory(incremental=False)

            self.assertFalse(ok)
            self.assertIn("盘口接口全部失败", msg)
            if backend.valuations:
                self.assertEqual(backend.valuations[0].metrics.ask1_cny, 0.0)
                self.assertTrue(backend.valuations[0].quote_is_placeholder)
                self.assertEqual(backend.valuations[0].get_active_batches("T1", True), [])

            # Even if a placeholder valuation is evaluated directly, it cannot sell
            val = SmartPricingEngine(cfg).evaluate_item(grp, [], 0.0, [], None)
            val.quote_is_placeholder = True
            val.override_buyer_cny = 12.0
            self.assertEqual(val.get_active_batches("T1", True), [])
            plan, skipped = backend.batch_coordinator.build_plan([val], "T1", True)
            self.assertEqual(plan, [])
            self.assertEqual(skipped, 1)

    def test_p0_02_account_switch_aborts_inflight_inventory_and_batch_sell(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp, "76561198000000001")
            backend = apple_server.AppleDesktopBackend(cfg)
            backend.client.wallet_trade_error = lambda: None  # synthetic CNY session
            grp_a = InventoryGroup(
                market_hash_name="AK-47 | Redline",
                market_name_cn="AK-47 | 红线",
                app_id=730,
                context_id=2,
                is_commodity=False,
                item_type="步枪",
                asset_ids=["aid_a1", "aid_a2"],
            )
            tiers = [OrderTier(price_cny=100.0, tier_volume=5, cumulative_volume=5)]

            def fake_orderbook(name, **kwargs):
                # Switch account mid-flight while A is pricing items
                backend._clear_account_runtime_state(new_steam_id="76561198000000002")
                backend.config.steam_id = "76561198000000002"
                backend.config.steam_login_secure = "76561198000000002||tokB"
                return tiers, 95.0

            with mock.patch.object(backend.client, "fetch_inventory_groups", return_value=[grp_a]), \
                 mock.patch.object(backend.client, "fetch_history", return_value=[]), \
                 mock.patch.object(backend.client, "fetch_orderbook", side_effect=fake_orderbook), \
                 mock.patch.object(backend.client, "fetch_external_cash_price", return_value=None), \
                 mock.patch.object(backend.client, "fetch_wallet_fee_info", return_value=False):
                ok, msg = backend.fetch_real_inventory(incremental=False)

            self.assertFalse(ok)
            self.assertIn("账号已切换", msg)
            self.assertEqual(backend.valuations, [])
            self.assertEqual(backend.snapshot_cache.valuations, {})

            # Batch sell queue also aborts immediately if account changes before item 2
            val = SmartPricingEngine(cfg).evaluate_item(grp_a, tiers, 95.0, [])
            backend.valuations = [val]
            sent_assets = []

            def fake_sell(aid, cents, *args, **kwargs):
                sent_assets.append(aid)
                backend._clear_account_runtime_state(new_steam_id="76561198000000003")
                return SellResult(asset_id=aid, market_hash_name=grp_a.market_hash_name, success=True, seller_cents=cents, buyer_cny=100.0)

            with mock.patch.object(backend.client, "sell_item_structured", side_effect=fake_sell), \
                 mock.patch.object(backend.client, "validate_session_credentials", return_value=(True, "")):
                res = backend.start_batch_sell(backend.preview_batch_sell())
            self.assertEqual(sent_assets, ["aid_a1"])
            self.assertTrue(res["aborted"])

    def test_p0_03_corrupted_exclusion_file_blocks_batch_sell_and_preserves_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp)
            with open(cfg.exclusion_file, "w", encoding="utf-8") as f:
                f.write("{corrupted_json")
            backend = apple_server.AppleDesktopBackend(cfg)
            backend._start_background_listing_sync = mock.Mock(return_value=None)
            grp = InventoryGroup(
                market_hash_name="M4A4 | Asiimov",
                market_name_cn="M4A4 | 二西莫夫",
                app_id=730,
                context_id=2,
                is_commodity=False,
                item_type="步枪",
                asset_ids=["aid_m4"],
                excluded_self_use=False,
            )
            val = SmartPricingEngine(cfg).evaluate_item(
                grp, [OrderTier(price_cny=500.0, tier_volume=3, cumulative_volume=3)], 480.0, []
            )
            backend.valuations = [val]
            backend.client.wallet_trade_error = lambda: None  # synthetic CNY session
            res = backend.start_batch_sell(backend.preview_batch_sell())
            self.assertFalse(res["ok"])
            self.assertIn("自用记忆文件已损坏", res["message"])

            # In-memory self_use preserved when fetch_real_inventory sees corrupted file
            grp_mem = InventoryGroup(
                market_hash_name="M4A4 | Asiimov",
                market_name_cn="M4A4 | 二西莫夫",
                app_id=730,
                context_id=2,
                is_commodity=False,
                item_type="步枪",
                asset_ids=["aid_m4"],
                excluded_self_use=True,
            )
            backend.valuations = [
                SmartPricingEngine(cfg).evaluate_item(
                    grp_mem, [OrderTier(price_cny=500.0, tier_volume=3, cumulative_volume=3)], 480.0, []
                )
            ]
            with mock.patch.object(
                backend.client,
                "fetch_inventory_groups",
                return_value=[
                    InventoryGroup(
                        market_hash_name="M4A4 | Asiimov",
                        market_name_cn="M4A4 | 二西莫夫",
                        app_id=730,
                        context_id=2,
                        is_commodity=False,
                        item_type="步枪",
                        asset_ids=["aid_m4"],
                        excluded_self_use=False,
                    )
                ],
            ), mock.patch.object(backend.client, "fetch_history", return_value=[]), \
               mock.patch.object(backend.client, "fetch_orderbook", return_value=([OrderTier(500.0, 3, 3)], 480.0)), \
               mock.patch.object(backend.client, "fetch_external_cash_price", return_value=None), \
               mock.patch.object(backend.client, "fetch_wallet_fee_info", return_value=False):
                ok, _ = backend.fetch_real_inventory(incremental=False)
            self.assertTrue(ok)
            self.assertTrue(backend.exclusion_file_corrupted)
            self.assertTrue(backend.valuations[0].group.excluded_self_use)

    def test_p0_04_smart_parse_and_save_config_reject_steam_refresh_cookie(self) -> None:
        refresh_cookie = "steamRefresh_steam=76561198000000099%7C%7CeyJhbGciOiJSUzI1NiJ9.refresh; browserid=1"
        parsed = apple_server.AppleDesktopBackend.smart_parse_cookie_input(refresh_cookie)
        self.assertEqual(parsed["steam_login_secure"], "")
        self.assertEqual(parsed["steam_id"], "")

        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp)
            cfg.steam_login_secure = ""
            cfg.steam_id = ""
            backend = apple_server.AppleDesktopBackend(cfg)
            backend.save_config_dict({
                "smart_cookie_paste": refresh_cookie,
                "steam_login_secure": refresh_cookie,
                "remember_login": True,
            })
            self.assertEqual(backend.config.steam_login_secure, "")

        html = (PROJECT_ROOT / "ui" / "apple_stocks_ui.html").read_text(encoding="utf-8")
        self.assertIn("steamRefresh_steam", html)


class TestCodexP1AndP2Findings(unittest.TestCase):
    def test_p1_01_account_isolation_on_logout_and_reconcile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp, "76561198000000001")
            backend = apple_server.AppleDesktopBackend(cfg)
            backend.listed_ledger.mark_listed("aid_A", "AK-47 | Slate", 1000, 11.5, listing_id="111")
            self.assertIn("AK-47 | Slate", backend._collect_my_listings_by_hash())

            backend.clear_login_session()
            self.assertEqual(backend._collect_my_listings_by_hash(), {})
            self.assertEqual(backend.get_state_payload()["items"], [])

            # Switching to account B must not touch account A's ledger entry during reconcile
            backend.listed_ledger.active_steam_id = "76561198000000002"
            backend.listed_ledger.reconcile_active_listings(set(), complete=True)
            backend.listed_ledger.active_steam_id = "76561198000000001"
            self.assertEqual(backend.listed_ledger.get_status("aid_A"), ListedAssetLedger.STATUS_LISTED)

    def test_p1_02_reconcile_snapshot_ts_protects_present_and_missing_branches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = ListedAssetLedger(os.path.join(tmp, "listed.json"), steam_id="76561198000000001")
            ledger.mark_cancelled("aid_newer", "Case", "user cancelled")
            snapshot_ts = time.time() - 60.0
            ledger.reconcile_active_listings(
                active_asset_ids={"aid_newer"},
                complete=True,
                snapshot_ts=snapshot_ts,
            )
            self.assertEqual(ledger.get_status("aid_newer"), ListedAssetLedger.STATUS_CANCELLED)

            # Stale _sync_listings_once after account switch must not write ledger
            cfg = _make_cfg(tmp, "76561198000000001")
            backend = apple_server.AppleDesktopBackend(cfg)

            def switch_during_fetch(*args, **kwargs):
                backend._clear_account_runtime_state(new_steam_id="76561198000000002")
                backend.config.steam_id = "76561198000000002"
                from src.listing_patrol_mixin import ActiveListing
                return [ActiveListing("999", "aid_old_A", "Case", 5.0)]

            with mock.patch.object(backend.client, "fetch_my_active_listings", side_effect=switch_during_fetch):
                res = backend._sync_listings_once(False, True, False)
            self.assertFalse(res["ok"])
            self.assertEqual(backend.listed_ledger.get_status("aid_old_A"), "")

    def test_p1_03_query_action_listings_flags_ctotal_mismatch_and_bad_rows(self) -> None:
        client = SteamClient(AppConfig())
        payload_ctotal = {
            "data": {
                "cTotal": 80,
                "bMore": False,
                "rgItems": [
                    {
                        "listing": {"listingid": "1001", "price": 100, "fee": 15, "currencyid": 2023, "asset": {"id": "a1", "appid": 730}},
                        "description": {"appid": 730, "market_hash_name": "Case", "market_name": "箱子"},
                    }
                ],
            }
        }
        client.last_listings_fetch_complete = True
        client.last_listings_error = ""
        rows, has_more = client._parse_query_action_listings_response(payload_ctotal, "active", cursor=0)
        self.assertEqual(len(rows), 1)
        self.assertFalse(has_more)
        self.assertFalse(client.last_listings_fetch_complete)

        payload_bad_row = {
            "data": {
                "cTotal": 2,
                "bMore": False,
                "rgItems": [
                    {
                        "listing": {"listingid": "1001", "price": 100, "fee": 15, "currencyid": 2023, "asset": {"id": "a1", "appid": 730}},
                        "description": {"appid": 730, "market_hash_name": "Case", "market_name": "箱子"},
                    },
                    {
                        "listing": {"listingid": "", "price": 100, "fee": 15, "currencyid": 2023, "asset": {"id": "a2", "appid": 730}},
                        "description": {"appid": 730, "market_hash_name": "Case", "market_name": "箱子"},
                    },
                ],
            }
        }
        client.last_listings_fetch_complete = True
        client.last_listings_error = ""
        rows2, _ = client._parse_query_action_listings_response(payload_bad_row, "active", cursor=0)
        self.assertEqual(len(rows2), 1)
        self.assertFalse(client.last_listings_fetch_complete)

    def test_p1_04_2xx_missing_success_is_outcome_unknown(self) -> None:
        cfg = AppConfig(steam_id="76561198000000001", session_id="0123456789abcdef01234567", steam_login_secure="76561198000000001||tok")
        client = SteamClient(cfg)
        client.wallet_trade_error = lambda: None  # synthetic CNY session
        for body in ("{}", '{"message": "ok"}', '{"success": null}'):
            with mock.patch.object(client, "_post_form_with_status", return_value=(200, body)):
                res = client.sell_item_structured("aid_1", 100, "Case", 1.15)
            self.assertFalse(res.success)
            self.assertTrue(res.outcome_unknown, f"Expected outcome_unknown for {body}")

        with mock.patch.object(client, "_post_form_with_status", return_value=(200, '{"success": false, "message": "rejected"}')):
            res_rej = client.sell_item_structured("aid_1", 100, "Case", 1.15)
        self.assertFalse(res_rej.success)
        self.assertFalse(res_rej.outcome_unknown)

    def test_p1_05_corrupted_ledgers_block_sell_and_refuse_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            listed_path = os.path.join(tmp, "listed_assets.json")
            with open(listed_path, "w", encoding="utf-8") as f:
                f.write("{broken")
            ledger = ListedAssetLedger(listed_path)
            self.assertTrue(ledger.load_corrupted)

            cfg = _make_cfg(tmp)
            coord = BatchSellCoordinator(mock.MagicMock(), ledger, cfg)
            grp = InventoryGroup("Case", "箱子", 730, 2, True, "武器箱", ["a1"])
            val = SmartPricingEngine(cfg).evaluate_item(grp, [OrderTier(10.0, 5, 5)], 9.0, [])
            res = coord.start([val], "T1", True, async_mode=False)
            self.assertFalse(res["ok"])
            self.assertIn("已损坏", res["message"])

            purchase_path = os.path.join(tmp, "purchase_ledger.json")
            with open(purchase_path, "w", encoding="utf-8") as f:
                f.write("{broken")
            pl = PurchaseLedger(purchase_path)
            self.assertTrue(pl.load_corrupted)
            pl.add_order(PurchaseOrderRecord("o1", "Case", "箱子", 5.0, 1, 1700000000))
            with self.assertRaises(RuntimeError):
                pl.save()

    def test_p1_06_and_p1_07_override_consistency_and_midbatch_self_use_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp)
            backend = apple_server.AppleDesktopBackend(cfg)
            backend.client.wallet_trade_error = lambda: None  # synthetic CNY session
            backend.inventory_sync.start = mock.Mock(return_value=None)
            grp = InventoryGroup("Pump Case", "异动箱", 730, 2, True, "武器箱", ["a1", "a2"])
            val = backend.engine.evaluate_item(grp, [OrderTier(5.0, 5, 5)], 4.8, [], ext_cash=4.5)
            val.override_buyer_cny = 6.0
            backend.valuations = [val]

            val.halted_by_circuit_breaker = True
            item = backend.get_state_payload()["items"][0]
            self.assertEqual(item["sellableQuantity"], 0)
            self.assertEqual(item["batches"], [])
            self.assertEqual(backend.batch_coordinator.build_plan([val], "T1", True)[0], [])

            val.halted_by_circuit_breaker = False
            state = backend.get_state_payload()
            self.assertEqual(state["items"][0]["sellableQuantity"], 2)
            self.assertTrue(len(state["items"][0]["batches"]) > 0)

            # Mid-batch self_use toggle skips second asset before HTTP POST
            sent = []

            def sell_then_toggle(aid, cents, *args, **kwargs):
                sent.append(aid)
                backend.toggle_self_use("Pump Case", True)
                return SellResult(asset_id=aid, market_hash_name="Pump Case", success=True, seller_cents=cents, buyer_cny=6.0)

            with mock.patch.object(backend.client, "sell_item_structured", side_effect=sell_then_toggle), \
                 mock.patch.object(backend.client, "validate_session_credentials", return_value=(True, "")):
                res = backend.start_batch_sell(backend.preview_batch_sell())

            self.assertEqual(sent, ["a1"])
            self.assertEqual(res["summary"]["skipped"], 1)

    def test_p1_08_stale_secondary_app_cache_cannot_unlock_unverified(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp)
            backend = apple_server.AppleDesktopBackend(cfg)
            backend._start_background_listing_sync = mock.Mock(return_value=None)
            grp_stale = InventoryGroup("Dota Item", "刀塔饰品", 570, 2, True, "饰品", ["aid_dota_stale"])
            val_stale = backend.engine.evaluate_item(grp_stale, [OrderTier(10.0, 5, 5)], 9.0, [])
            backend.snapshot_cache.steam_id = cfg.steam_id
            backend.snapshot_cache.sync_from_valuations([val_stale])

            grp_cs = InventoryGroup("CS Case", "CS箱子", 730, 2, True, "武器箱", ["aid_cs_fresh"])
            with mock.patch.object(backend.client, "fetch_inventory_groups", return_value=[grp_cs]), \
                 mock.patch.object(backend.client, "fetch_history", return_value=[]), \
                 mock.patch.object(backend.client, "fetch_orderbook", return_value=([OrderTier(10.0, 5, 5)], 9.0)), \
                 mock.patch.object(backend.client, "fetch_external_cash_price", return_value=None), \
                 mock.patch.object(backend.client, "fetch_wallet_fee_info", return_value=False):
                backend.client.last_failed_app_ids = {570: "HTTP 502"}
                ok, _ = backend.fetch_real_inventory(incremental=False)
            self.assertTrue(ok)
            inv_ids = backend._current_inventory_asset_ids()
            self.assertIn("aid_cs_fresh", inv_ids)
            self.assertNotIn("aid_dota_stale", inv_ids)

    def test_p1_09_placeholder_listing_valuation_blocked_from_patrol_and_reprice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp)
            backend = apple_server.AppleDesktopBackend(cfg)
            backend.client.wallet_trade_error = lambda: None  # synthetic CNY session
            backend.listed_ledger.mark_listed("aid_1", "Kilowatt Case", 1000, 12.0, listing_id="555123")
            backend._rebuild_my_listing_valuations_from_sources(fetch_market_metrics=False)
            val = backend.my_listing_valuations["Kilowatt Case"]
            self.assertTrue(val.quote_is_placeholder)

            rep = backend.reprice_or_cancel_my_listings("Kilowatt Case", ["555123"], action="reprice_to_ask1")
            self.assertFalse(rep["ok"])
            self.assertIn("缺少真实市场卖一价", rep["message"])

            from src.listing_patrol_mixin import ActiveListing
            act = ActiveListing("555123", "aid_1", "Kilowatt Case", 12.0, listed_at=dt.datetime.utcnow() - dt.timedelta(days=10))
            with mock.patch.object(backend.client, "fetch_my_active_listings", return_value=[act]), \
                 mock.patch.object(backend.client, "cancel_market_listing", return_value=(True, "ok")), \
                 mock.patch.object(backend.client, "sell_item_structured") as mock_sell:
                patrol_rep = backend.run_deadline_and_pump_patrol(relist_after_cancel=True)
            self.assertTrue(patrol_rep["ok"])
            mock_sell.assert_not_called()

    def test_p1_10_and_p2_findings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp)
            cfg.remember_login = True
            cfg.patrol_enabled = True
            PersistenceManager.save_config(cfg, include_secrets=True)
            loaded = PersistenceManager.load_config(cfg.config_file)
            self.assertTrue(loaded.patrol_enabled)

            backend = apple_server.AppleDesktopBackend(cfg)
            backend.client.wallet_trade_error = lambda: None  # synthetic CNY session
            backend.buff_client.cookie_jar.set_cookie(
                http.cookiejar.Cookie(
                    version=0, name="session", value="old_buff", port=None, port_specified=False,
                    domain="buff.163.com", domain_specified=True, domain_initial_dot=False,
                    path="/", path_specified=True, secure=True, expires=None, discard=True,
                    comment=None, comment_url=None, rest={},
                )
            )
            backend._tier2_in_progress = True
            backend.client.last_protected_context_error = "stale ctx err"
            backend.clear_login_session()
            self.assertFalse(backend.config.remember_login)
            self.assertEqual(len(list(backend.buff_client.cookie_jar)), 0)
            self.assertFalse(backend._tier2_in_progress)
            self.assertEqual(backend.client.last_protected_context_error, "")

            # P2-03: update_item_cost must not mutate memory if excluded_items.json is corrupted
            grp = InventoryGroup("AK-47 | Slate", "石板", 730, 2, False, "步枪", ["a1"], unit_buy_cost_cny=10.0)
            val = backend.engine.evaluate_item(grp, [OrderTier(15.0, 5, 5)], 14.0, [])
            backend.valuations = [val]
            with open(cfg.exclusion_file, "w", encoding="utf-8") as f:
                f.write("{corrupt")
            self.assertFalse(backend.update_item_cost("AK-47 | Slate", 25.0, sell_by_date="2026-12-31"))
            self.assertEqual(val.group.unit_buy_cost_cny, 10.0)
            self.assertEqual(val.group.target_sell_by_date, "")

        # P2-04 & P2-05 & P1-06 UI contracts
        html = (PROJECT_ROOT / "ui" / "apple_stocks_ui.html").read_text(encoding="utf-8")
        self.assertIn("let latestMa7 = 0;", html)
        self.assertIn("let targetDate = state.targetSellByDate", html)
        self.assertIn('safPostJson("/api/batch_sell/preview", {})', html)
        self.assertIn("const planId = confirmedBatchPlan;", html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
