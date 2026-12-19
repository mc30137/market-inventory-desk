"""Offline regression for real desktop confirmation and wallet guard paths."""

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.request import Request, urlopen

from src.apple_server import AppleDesktopBackend, create_apple_http_server
from src.models import AppConfig, SellResult, SteamFeeCalculator
from src.steam_client import SteamClient
from test_low_price_and_batch_sell import make_valuation


class TestMarketWriteConfirmation(unittest.TestCase):
    def setUp(self):
        store = tempfile.TemporaryDirectory()
        self.addCleanup(store.cleanup)
        self.addCleanup(SteamFeeCalculator.reset_defaults)
        root = Path(store.name)
        self.cfg = AppConfig(
            steam_id="76561202255233000", steam_login_secure="test-connection",
            session_id="test-session", inventory_cache_file=str(root / "inventory.json"),
            cache_file=str(root / "names.json"), exclusion_file=str(root / "excluded.json"),
            purchase_ledger_file=str(root / "purchases.json"),
            listed_assets_file=str(root / "listed.json"),
        )
        self.backend = AppleDesktopBackend(self.cfg)
        self.client = self.backend.client
        self.client.fetch_wallet_fee_info = Mock(return_value={"wallet_currency": 23})
        self.client.validate_session_credentials = Mock(return_value=(True, ""))
        self.client.fetch_my_active_listings = Mock(side_effect=AssertionError("remote read not allowed"))
        self.client._post_form_with_status = Mock(side_effect=AssertionError("remote sell not allowed"))
        self.client._cancel_market_listing_once = Mock(side_effect=AssertionError("remote cancel not allowed"))
        self.backend._on_batch_sell_complete = Mock()
        self.backend.batch_coordinator.on_batch_complete = None
        self.backend.valuations = [make_valuation(ask1=10, quantity=1)]

    def test_http_preview_confirms_exact_wire_price_once(self):
        sell = self.client.sell_item_structured = Mock(return_value=SellResult(
            asset_id="asset_0", market_hash_name="AK-47 | Test Skin", success=False,
            seller_cents=0, buyer_cny=0, message="测试回执",
        ))
        server, port = create_apple_http_server(self.backend, "127.0.0.1", 0)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)

        def post(path, payload):
            req = Request(
                f"http://127.0.0.1:{port}/api/batch_sell{path}",
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf_token},
                method="POST",
            )
            with urlopen(req, timeout=3) as response:
                return json.load(response)

        self.assertFalse(post("", {"items": [{"hashName": "AK-47 | Test Skin"}]})["ok"])
        sell.assert_not_called()
        plan = post("/preview", {})
        self.assertEqual(plan["total"], 1)
        item = plan["items"][0]
        self.assertEqual(item["sellerCents"], plan["sellerTotalCents"])
        self.assertEqual(item["count"], 1)
        # Unknown request-side fields cannot override the stored plan or price.
        self.assertTrue(post("", {"planId": plan["planId"], "sellerCents": 1, "strategy": "T14"})["ok"])
        sell.assert_called_once_with(
            "asset_0", item["sellerCents"], "AK-47 | Test Skin", item["buyerCents"] / 100,
            app_id=730, context_id=2,
        )
        self.assertFalse(post("", {"planId": plan["planId"]})["ok"])
        self.assertEqual(sell.call_count, 1)

    def test_confirmation_rejects_quantity_id_app_context_price_and_policy_drift(self):
        def switch_asset(val):
            val.group.asset_ids = ["new_asset"]

        for name, next_inventory, edit in [
            ("quantity", (10, 2), lambda v: None),
            ("asset", (10, 1), switch_asset),
            ("app", (10, 1), lambda v: setattr(v.group, "app_id", 570)),
            ("context", (10, 1), lambda v: setattr(v.group, "context_id", 6)),
            ("price", (8, 1), lambda v: None),
            ("policy", (10, 1), lambda v: setattr(self.cfg, "enable_pyramid", False)),
        ]:
            with self.subTest(drift=name):
                self.cfg.enable_pyramid = True
                self.backend.valuations = [make_valuation(10, 1)]
                plan = self.backend.preview_batch_sell()
                self.assertTrue(plan["ok"])
                val = make_valuation(*next_inventory)
                edit(val)
                self.backend.valuations = [val]
                result = self.backend.start_batch_sell({"planId": plan["planId"]})
                self.assertFalse(result["ok"])
                self.assertIn("重新预览", result["message"])
                self.client._post_form_with_status.assert_not_called()

    def test_unsupported_game_or_protected_context_never_reaches_sell(self):
        group = self.backend.valuations[0].group
        for app, context in ((730, 16), (570, 16), (999, 2), (0, 2), (730, 0)):
            with self.subTest(app=app, context=context):
                group.app_id, group.context_id = app, context
                self.assertFalse(self.backend.preview_batch_sell()["ok"])
                self.assertEqual(self.backend.get_state_payload()["items"][0]["sellableQuantity"], 0)
                result = self.client.sell_item_structured("asset_0", 100, app_id=app, context_id=context)
                self.assertFalse(result.success)
                self.client._post_form_with_status.assert_not_called()

    def test_protection_wins_over_a_conflicting_sellable_asset(self):
        val = self.backend.valuations[0]
        batch = val.get_active_batches("T1", self.cfg.enable_pyramid)[0]
        for locked in (val.group.cooldown_asset_ids, val.group.trade_protected_asset_ids):
            locked.append("asset_0")
            self.assertFalse(self.backend.preview_batch_sell()["ok"])
            self.assertIn("交易保护", self.backend._preflight_batch_sell_item(val, batch, "asset_0", "T1"))
            locked.clear()

    def test_cache_reload_cannot_convert_a_protected_asset_or_unknown_context_to_sellable(self):
        cache = self.backend.snapshot_cache
        val = self.backend.valuations[0]
        name = val.group.market_hash_name
        for context, protected in ((2, ["asset_0"]), (0, []), (16, []), (2.5, [])):
            with self.subTest(context=context):
                cache.sync_from_valuations([val])
                cache.valuations[730, name].update(context_id=context, trade_protected_assets=protected)
                cache.save()
                restarted = AppleDesktopBackend(self.cfg)
                restarted.client.fetch_wallet_fee_info = Mock(return_value={"wallet_currency": 23})
                self.assertEqual(restarted.valuations[0].group.quantity, 1)
                if context == 16 or protected:
                    self.assertEqual(restarted.valuations[0].group.trade_protected_asset_ids, ["asset_0"])
                self.assertFalse(restarted.preview_batch_sell()["ok"])
                self.assertEqual(restarted.get_state_payload()["items"][0]["sellableQuantity"], 0)

    def test_startup_keeps_assets_but_cannot_sell_unverified_currency_snapshots(self):
        cache = self.backend.snapshot_cache
        val = self.backend.valuations[0]
        name = val.group.market_hash_name
        cache.sync_from_valuations([val])
        entry = cache.get_valuation_copy(name, app_id=730)
        for currency, verified, allowed in (
            (None, None, False), (1, True, False), (23, 1, False), (23.0, True, False),
            (23, False, False), ("23", True, True), (23, True, True),
        ):
            with self.subTest(currency=currency, verified=verified):
                raw = dict(entry, currency=currency, currency_verified=verified)
                if currency is None:
                    del raw["currency"], raw["currency_verified"]
                cache.valuations[730, name] = raw
                cache.save()
                restarted = AppleDesktopBackend(self.cfg)
                restarted.client.fetch_wallet_fee_info = Mock(return_value={"wallet_currency": 23})
                self.assertEqual(restarted.valuations[0].group.asset_ids, ["asset_0"])
                self.assertEqual(restarted.preview_batch_sell()["ok"], allowed)
                self.assertEqual(restarted.snapshot_cache.price_is_fresh(name, 1800, app_id=730), allowed)
                if not allowed:
                    self.assertEqual(restarted.valuations[0].metrics.ask1_cny, 0)
                    self.assertFalse(restarted._stored_history(name, 730))

    def test_confirmation_cannot_follow_account_or_pass_expiry(self):
        with patch("src.trade_preview.time.monotonic", return_value=100):
            plan = self.backend.preview_batch_sell()
        with patch("src.trade_preview.time.monotonic", return_value=400):
            self.assertFalse(self.backend.start_batch_sell(plan)["ok"])
        plan = self.backend.preview_batch_sell()
        self.cfg.steam_id = "76561202255233001"
        self.assertFalse(self.backend.start_batch_sell(plan)["ok"])
        self.client._post_form_with_status.assert_not_called()

    def test_prices_changing_after_enqueue_are_not_submitted_even_for_t1(self):
        old = self.backend.valuations[0]
        batch = old.get_active_batches("T1", self.cfg.enable_pyramid)[0]
        self.backend.valuations = [make_valuation(8, 1)]
        self.assertIn("报价已变化", self.backend._preflight_batch_sell_item(old, batch, "asset_0", "T1"))
        self.client._post_form_with_status.assert_not_called()

    def test_unknown_and_non_cny_wallets_block_all_desktop_write_paths(self):
        for raw in (None, {}, {"wallet_currency": True}, {"wallet_currency": "1"},
                    {"wallet_currency": 23.0}, {"wallet_currency": "23.0"}):
            with self.subTest(wallet=raw):
                self.client.fetch_wallet_fee_info.return_value = raw
                self.assertFalse(self.backend.preview_batch_sell()["ok"])
                self.assertFalse(self.backend.start_batch_sell({"planId": "absent"})["ok"])
                self.assertFalse(self.backend.start_batch_relist({
                    "mode": "targeted", "hashName": "AK-47 | Test Skin", "action": "cancel_only",
                })["ok"])
                self.assertFalse(self.backend.reprice_or_cancel_my_listings(
                    "AK-47 | Test Skin", action="reprice_to_ask1")["ok"])
                self.assertFalse(self.backend.run_deadline_and_pump_patrol()["ok"])
                self.client.fetch_my_active_listings.assert_not_called()
                self.client._post_form_with_status.assert_not_called()
                self.client._cancel_market_listing_once.assert_not_called()
                self.assertEqual(len(self.backend.get_state_payload()["items"]), 1)

    def test_low_level_worker_writes_recheck_the_same_session_proof(self):
        client = SteamClient(self.cfg)
        client.validate_session_credentials = Mock(return_value=(True, ""))
        client._post_form_with_status = Mock(return_value=(200, '{"success":true}'))
        client.request_text = Mock(return_value='{"success":true}')
        def write_checks(allowed):
            self.assertEqual(client.sell_item_structured("asset_0", 100).success, allowed)
            self.assertEqual(client.cancel_market_listing_structured("listing_1").ok, allowed)
        write_checks(False)
        client.remember_wallet_currency(client.wallet_session_key(), 1)
        write_checks(False)
        client._post_form_with_status.assert_not_called()
        client.request_text.assert_not_called()
        client.remember_wallet_currency(client.wallet_session_key(), "23")
        write_checks(True)
        self.cfg.session_id += "-changed"
        write_checks(False)
        client._post_form_with_status.assert_called_once()
        client.request_text.assert_called_once()
