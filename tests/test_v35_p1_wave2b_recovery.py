"""Offline write safety, account isolation and crash recovery."""
import threading
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from src.listing_patrol_mixin import ActiveListing
from src.models import CancelResult, SellResult
from src.steam_client import SteamClient
from src.storage import ListedAssetLedger

if __package__:
    from .test_v33_p0_safety_fixes import TradingFixture
else:
    from test_v33_p0_safety_fixes import TradingFixture


class RecoveryTests(TradingFixture):
    def reload(self):
        return ListedAssetLedger(self.cfg.listed_assets_file, self.A)

    def relist(self, **kwargs):
        payload = dict(mode="all_to_ask1", **kwargs)
        payload["planId"] = self.be.preview_batch_relist(payload)["planId"]
        return self.be.start_batch_relist(payload)

    def test_restart_journal_blocks_all_listing_writes(self):
        self.client.fetch_my_active_listings = Mock(return_value=[self.listing])
        for phase in self.ledger.RELIST_PHASES:
            self.reload().record_relist_phase("a", "123", self.NAME, phase)
            self.ledger.load()
            original = self.ledger.get_interrupted_relists()
            self.assertIn("未核对", self.be.reprice_or_cancel_my_listings(
                self.NAME, action="reprice_to_ask1")["message"])
            with patch("src.apple_server.patrol_decision", return_value=(True, "阴跌")):
                self.assertIn("未核对", self.be.run_deadline_and_pump_patrol()["message"])
            self.assertIn("未核对", self.relist()["message"])
            self.assertEqual(self.reload().get_interrupted_relists(), original)
            self.ledger.clear_relist_journal("a")
        self.client.cancel_market_listing.assert_not_called()
        self.client.sell_item_structured.assert_not_called()

    def test_malformed_cancel_and_mutation_are_unknown(self):
        client = SteamClient(self.cfg)
        client.wallet_trade_error = lambda: None  # synthetic CNY session
        for body in ('{"unexpected":true}', '{', '[]', '{}', '', 'null', '{"success":null}'):
            client.request_text = Mock(return_value=body)
            self.assertTrue(client.cancel_market_listing_structured("123").outcome_unknown)
        client.request_text = Mock(side_effect=RuntimeError("HTTP 404 (removelisting)"))
        with patch.object(client, "_mutation_action", return_value={"unexpected": True}):
            self.assertTrue(client.cancel_market_listing_structured("123").outcome_unknown)

        class _FakeResp:
            def __init__(self, raw):
                self._raw = raw.encode("utf-8")
            def read(self):
                return self._raw
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        for body in ('{"success":true,"errors":["failed"]}', '{"success":true,"message":"listing not found"}'):
            client.request_text = Mock(return_value=body)
            contradictory_cancel = client.cancel_market_listing_structured("123")
            self.assertFalse(contradictory_cancel.ok)
            self.assertTrue(contradictory_cancel.outcome_unknown)

        client.reset_market_channel_state()
        client.request_text = Mock(side_effect=RuntimeError("HTTP 404 (removelisting)"))
        client._build_opener = Mock(return_value=Mock(open=Mock(side_effect=[
            _FakeResp('{"error":"failed","data":1}'),
            _FakeResp('{"errors":["failed"],"data":1}'),
            _FakeResp('{"data":1,"message":"listing not found"}'),
        ])))
        client._throttle = Mock()
        for _ in range(3):
            contradictory = client.cancel_market_listing_structured("123")
            self.assertFalse(contradictory.ok)
            self.assertTrue(contradictory.outcome_unknown)

        real_client = SteamClient(self.cfg)
        real_client.wallet_trade_error = lambda: None  # synthetic CNY session
        real_client.validate_session_credentials = Mock(return_value=(True, ""))
        real_client.request_text = Mock(side_effect=RuntimeError("HTTP 404 (removelisting)"))
        real_client._throttle = Mock()
        real_client._build_opener = Mock(return_value=Mock(open=Mock(side_effect=[
            _FakeResp('{"data":null,"message":"HTTP 429"}'),
            _FakeResp('{"data":null,"message":"HTTP 429"}'),
        ])))
        mut_429 = real_client.cancel_market_listing_structured("123")
        self.assertFalse(mut_429.ok)
        self.assertTrue(mut_429.rate_limited and mut_429.outcome_unknown)
        real_client.reset_market_channel_state()
        self.be.client = real_client
        self.be.batch_relist_coordinator.client = real_client
        other = self.valuation("b")
        other.group.market_hash_name = "Other"
        self.be.valuations = [self.val, other]
        self.ledger.clear_relist_journal("a")
        self.ledger.mark_cancelled("a")
        self.be.active_market_listings = [self.listing, ActiveListing("456", "b", "Other", 15)]
        rel_mut = self.relist()
        self.assertIn("429", rel_mut["message"])
        self.assertEqual((rel_mut["summary"]["total"], rel_mut["summary"]["processed"]), (2, 1))
        self.assertEqual(self.reload().get_status("a"), "unverified")
        self.assertEqual(self.reload().get_interrupted_relists()[0]["phase"], "cancelling")
        self.ledger.clear_relist_journal("a")
        self.ledger.mark_cancelled("a")
        self.be.valuations = [self.val]
        self.be.client = self.client
        self.be.batch_relist_coordinator.client = self.client

        real_client.reset_market_channel_state()
        real_client.request_text = Mock(side_effect=RuntimeError("HTTP 404 (removelisting)"))
        real_client._build_opener = Mock(return_value=Mock(open=Mock(side_effect=[
            _FakeResp('{"data":1,"failed":true}'),
            _FakeResp('{"data":1,"failed":true}'),
        ])))
        bool_mut = real_client.cancel_market_listing_structured("123")
        self.assertFalse(bool_mut.ok)
        self.assertTrue(bool_mut.outcome_unknown)
        real_client.reset_market_channel_state()
        self.be.client = real_client
        self.be.batch_relist_coordinator.client = real_client
        self.be.active_market_listings = [self.listing]
        with patch.object(self.client, "sell_item_structured") as sell_spy:
            rel_bool = self.relist()
            sell_spy.assert_not_called()
        self.assertEqual(rel_bool["summary"]["unverified"], 1)
        self.assertEqual(self.reload().get_status("a"), "unverified")
        self.assertEqual(self.reload().get_interrupted_relists()[0]["phase"], "cancelling")
        self.ledger.clear_relist_journal("a")
        self.ledger.mark_cancelled("a")

        real_client.reset_market_channel_state()
        real_client.request_text = Mock(return_value='{"success":false,"error":{"code":500},"message":"listing not found"}')
        obj_err = real_client.cancel_market_listing_structured("123")
        self.assertFalse(obj_err.ok)
        self.assertTrue(obj_err.outcome_unknown)
        real_client.reset_market_channel_state()
        rel_obj_err = self.relist()
        self.assertEqual(rel_obj_err["summary"]["unverified"], 1)
        self.assertEqual(self.reload().get_status("a"), "unverified")
        self.assertEqual(self.reload().get_interrupted_relists()[0]["phase"], "cancelling")
        self.ledger.clear_relist_journal("a")
        self.ledger.mark_cancelled("a")
        self.be.client = self.client
        self.be.batch_relist_coordinator.client = self.client

        for weird in (
            '{"unexpected":"listing not found"}',
            '{"success":null,"message":"listing not found"}',
            '{"message":"listing not found","unexpected":true}',
        ):
            client.reset_market_channel_state()
            client.request_text = Mock(return_value=weird)
            wres = client.cancel_market_listing_structured("123")
            self.assertFalse(wres.ok)
            self.assertTrue(wres.outcome_unknown)

        real_client.reset_market_channel_state()
        real_client.request_text = Mock(return_value='{"unexpected":"listing not found"}')
        self.be.client = real_client
        self.be.batch_relist_coordinator.client = real_client
        self.be.active_market_listings = [self.listing]
        rel_weird = self.relist()
        self.assertEqual(rel_weird["summary"]["unverified"], 1)
        self.assertEqual(self.reload().get_status("a"), "unverified")
        self.assertEqual(self.reload().get_interrupted_relists()[0]["phase"], "cancelling")
        self.ledger.clear_relist_journal("a")
        self.ledger.mark_cancelled("a")
        self.be.client = self.client
        self.be.batch_relist_coordinator.client = self.client

        client.reset_market_channel_state()
        client.request_text = Mock(return_value='{"success":false,"message":"listing not found"}')
        clean_rej = client.cancel_market_listing_structured("123")
        self.assertFalse(clean_rej.ok)
        self.assertFalse(clean_rej.outcome_unknown)

        real_client.reset_market_channel_state()
        real_client.request_text = Mock(side_effect=RuntimeError("HTTP 404 (removelisting)"))
        real_client._build_opener = Mock(return_value=Mock(open=Mock(side_effect=[
            _FakeResp('{"success":true,"data":null}'),
            _FakeResp('{"success":true,"data":null}'),
        ])))
        null_mut = real_client.cancel_market_listing_structured("123")
        self.assertFalse(null_mut.ok)
        self.assertTrue(null_mut.outcome_unknown)
        real_client.reset_market_channel_state()
        self.be.client = real_client
        self.be.batch_relist_coordinator.client = real_client
        self.be.active_market_listings = [self.listing]
        self.client.sell_item_structured.reset_mock()
        with patch.object(self.client, "sell_item_structured") as sell_spy:
            rel_null = self.relist()
            sell_spy.assert_not_called()
        self.assertEqual(rel_null["summary"]["unverified"], 1)
        self.assertEqual(self.reload().get_status("a"), "unverified")
        self.assertEqual(self.reload().get_interrupted_relists()[0]["phase"], "cancelling")
        self.ledger.clear_relist_journal("a")
        self.ledger.mark_cancelled("a")

        real_client.reset_market_channel_state()
        real_client._build_opener = Mock(return_value=Mock(open=Mock(side_effect=[
            _FakeResp("HTTP 429 Too Many Requests"),
            _FakeResp("HTTP 429 Too Many Requests"),
        ])))
        txt_429 = real_client.cancel_market_listing_structured("123")
        self.assertFalse(txt_429.ok)
        self.assertTrue(txt_429.outcome_unknown and txt_429.rate_limited)
        self.assertIn("429", txt_429.message)
        real_client.reset_market_channel_state()
        other = self.valuation("b")
        other.group.market_hash_name = "Other"
        self.be.valuations = [self.val, other]
        self.be.active_market_listings = [self.listing, ActiveListing("456", "b", "Other", 15)]
        rel_txt_429 = self.relist()
        self.assertIn("429", rel_txt_429["message"])
        self.assertEqual((rel_txt_429["summary"]["total"], rel_txt_429["summary"]["processed"]), (2, 1))
        self.assertEqual(self.reload().get_status("a"), "unverified")
        self.assertEqual(self.reload().get_interrupted_relists()[0]["phase"], "cancelling")
        self.ledger.clear_relist_journal("a")
        self.ledger.mark_cancelled("a")
        self.be.valuations = [self.val]
        self.be.client = self.client
        self.be.batch_relist_coordinator.client = self.client

        real_client.reset_market_channel_state()
        real_client.request_text = Mock(side_effect=RuntimeError("HTTP 404 (removelisting)"))
        real_client._build_opener = Mock(return_value=Mock(open=Mock(side_effect=[
            _FakeResp('{"data":1,"failed":true}'),
            _FakeResp('{"data":1,"failed":true}'),
        ])))
        bool_mut = real_client.cancel_market_listing_structured("123")
        self.assertFalse(bool_mut.ok)
        self.assertTrue(bool_mut.outcome_unknown)
        real_client.reset_market_channel_state()
        self.be.client = real_client
        self.be.batch_relist_coordinator.client = real_client
        self.be.active_market_listings = [self.listing]
        with patch.object(self.client, "sell_item_structured") as sell_spy:
            rel_bool = self.relist()
            sell_spy.assert_not_called()
        self.assertEqual(rel_bool["summary"]["unverified"], 1)
        self.assertEqual(self.reload().get_status("a"), "unverified")
        self.assertEqual(self.reload().get_interrupted_relists()[0]["phase"], "cancelling")
        self.ledger.clear_relist_journal("a")
        self.ledger.mark_cancelled("a")

        real_client.reset_market_channel_state()
        real_client.request_text = Mock(return_value='{"success":false,"error":{"code":500},"message":"listing not found"}')
        obj_err = real_client.cancel_market_listing_structured("123")
        self.assertFalse(obj_err.ok)
        self.assertTrue(obj_err.outcome_unknown)
        real_client.reset_market_channel_state()
        rel_obj_err = self.relist()
        self.assertEqual(rel_obj_err["summary"]["unverified"], 1)
        self.assertEqual(self.reload().get_status("a"), "unverified")
        self.assertEqual(self.reload().get_interrupted_relists()[0]["phase"], "cancelling")
        self.ledger.clear_relist_journal("a")
        self.ledger.mark_cancelled("a")
        self.be.client = self.client
        self.be.batch_relist_coordinator.client = self.client

        client.reset_market_channel_state()
        client.request_text = Mock(side_effect=TimeoutError("HTTP 429"))
        timeout_429 = client.cancel_market_listing_structured("123")
        self.assertFalse(timeout_429.ok)
        self.assertTrue(timeout_429.rate_limited)
        self.assertTrue(timeout_429.outcome_unknown)

        self.be.active_market_listings = [self.listing, ActiveListing("456", "b", self.NAME, 15)]
        self.client.cancel_market_listing.side_effect = TimeoutError("HTTP 429")
        rel = self.relist()
        self.assertIn("429", rel["message"])
        self.assertEqual((rel["summary"]["total"], rel["summary"]["processed"]), (2, 1))
        self.assertEqual(self.reload().get_status("a"), "unverified")
        self.assertEqual(self.reload().get_interrupted_relists()[0]["phase"], "cancelling")
        self.ledger.clear_relist_journal("a")
        self.ledger.mark_cancelled("a")
        self.client.cancel_market_listing.side_effect = None
        self.client.cancel_market_listing.return_value = (True, "ok")

    def test_secondary_message_429_not_masked_by_error_field(self):
        client = SteamClient(self.cfg)
        client.wallet_trade_error = lambda: None  # synthetic CNY session
        client.validate_session_credentials = Mock(return_value=(True, ""))
        for payload in (
            '{"error":"Temporary failure","message":"HTTP 429"}',
            '{"success": null, "detail": "HTTP 429 Too Many Requests"}',
            '{"eResult":"HTTP 429"}',
            '{"eResult":429}',
        ):
            client.reset_market_channel_state()
            client._post_form_with_status = Mock(return_value=(200, payload))
            response = client.sell_item_structured("a", 100)
            self.assertTrue(response.rate_limited and response.outcome_unknown)
            self.assertIn("429", response.message)

            client.reset_market_channel_state()
            client.request_text = Mock(return_value=payload)
            cancel_res = client.cancel_market_listing_structured("123")
            self.assertFalse(cancel_res.ok)
            self.assertTrue(cancel_res.rate_limited and cancel_res.outcome_unknown)

            other = self.valuation("b")
            other.group.market_hash_name = "Other"
            self.be.valuations = [self.val, other]
            self.client.sell_item_structured.return_value = response
            self.ledger.mark_cancelled("a")
            self.ledger.clear_relist_journal("a")
            sell = self.be.start_batch_sell(self.be.preview_batch_sell())
            self.assertIn("429", sell["message"])
            self.assertEqual((sell["summary"]["total"], sell["summary"]["processed"]), (2, 1))
            self.assertEqual(self.reload().get_status("a"), "unverified")

            self.ledger.mark_cancelled("a")
            self.be.active_market_listings = [self.listing, ActiveListing("456", "b", self.NAME, 15)]
            relist = self.relist()
            self.assertIn("429", relist["message"])
            self.assertEqual((relist["summary"]["total"], relist["summary"]["processed"]), (2, 1))
            self.assertEqual(self.reload().get_status("a"), "unverified")
            self.assertEqual(self.reload().get_interrupted_relists()[0]["phase"], "sell_requested")
            self.ledger.clear_relist_journal("a")

    def test_non_dict_json_cancel_429_brakes_queue_and_keeps_locks(self):
        real_client = SteamClient(self.cfg)
        real_client.wallet_trade_error = lambda: None  # synthetic CNY session
        real_client.validate_session_credentials = Mock(return_value=(True, ""))
        self.be.client = real_client
        self.be.batch_relist_coordinator.client = real_client
        other = self.valuation("b")
        other.group.market_hash_name = "Other"
        self.be.valuations = [self.val, other]
        for body in ('["HTTP 429 Too Many Requests"]', '"HTTP 429"'):
            for via_mutation in (False, True):
                real_client.reset_market_channel_state()
                if via_mutation:
                    import json as _json
                    real_client.request_text = Mock(side_effect=RuntimeError("HTTP 404 (removelisting)"))
                    real_client._mutation_action = Mock(return_value=_json.loads(body))
                else:
                    real_client.request_text = Mock(return_value=body)
                single = real_client.cancel_market_listing_structured("123")
                self.assertFalse(single.ok)
                self.assertTrue(single.outcome_unknown and single.rate_limited)
                self.assertIn("429", single.message)

                real_client.reset_market_channel_state()
                self.ledger.clear_relist_journal("a")
                self.ledger.mark_cancelled("a")
                self.be.active_market_listings = [self.listing, ActiveListing("456", "b", "Other", 15)]
                rel = self.relist()
                self.assertIn("429", rel["message"])
                self.assertEqual((rel["summary"]["total"], rel["summary"]["processed"]), (2, 1))
                self.assertEqual(self.reload().get_status("a"), "unverified")
                self.assertEqual(self.reload().get_interrupted_relists()[0]["phase"], "cancelling")
        self.ledger.clear_relist_journal("a")

    def test_duplicate_json_keys_in_write_responses_stay_unknown(self):
        client = SteamClient(self.cfg)
        client.wallet_trade_error = lambda: None  # synthetic CNY session
        client.validate_session_credentials = Mock(return_value=(True, ""))
        client.request_text = Mock(return_value='{"success":false,"success":true}')
        dup_cancel = client.cancel_market_listing_structured("123")
        self.assertFalse(dup_cancel.ok)
        self.assertTrue(dup_cancel.outcome_unknown)

        class _FakeResp:
            def __init__(self, raw):
                self._raw = raw.encode("utf-8")
            def read(self):
                return self._raw
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        client.reset_market_channel_state()
        client.request_text = Mock(side_effect=RuntimeError("HTTP 404 (removelisting)"))
        client._throttle = Mock()
        client._build_opener = Mock(return_value=Mock(open=Mock(return_value=_FakeResp('{"data":0,"data":1}'))))
        dup_mut = client.cancel_market_listing_structured("123")
        self.assertFalse(dup_mut.ok)
        self.assertTrue(dup_mut.outcome_unknown)

        client.reset_market_channel_state()
        client._post_form_with_status = Mock(return_value=(200, '{"success":false,"success":true}'))
        dup_sell = client.sell_item_structured("a", 100)
        self.assertFalse(dup_sell.success)
        self.assertTrue(dup_sell.outcome_unknown)

        self.be.client = client
        self.be.batch_relist_coordinator.client = client
        for use_mut in (False, True):
            client.reset_market_channel_state()
            if use_mut:
                client.request_text = Mock(side_effect=RuntimeError("HTTP 404 (removelisting)"))
                client._build_opener = Mock(return_value=Mock(open=Mock(return_value=_FakeResp('{"data":0,"data":1}'))))
            else:
                client.request_text = Mock(return_value='{"success":false,"success":true}')
            self.be.active_market_listings = [self.listing]
            with patch.object(client, "sell_item_structured") as sell_spy:
                rel = self.relist()
                sell_spy.assert_not_called()
            self.assertEqual(rel["summary"]["unverified"], 1)
            self.assertEqual(self.reload().get_status("a"), "unverified")
            self.assertEqual(self.reload().get_interrupted_relists()[0]["phase"], "cancelling")
            self.ledger.clear_relist_journal("a")
            self.ledger.mark_cancelled("a")
        self.be.client = self.client
        self.be.batch_relist_coordinator.client = self.client

    def test_cancel_body_429_is_not_http_rejection(self):
        client = SteamClient(self.cfg)
        client.wallet_trade_error = lambda: None  # synthetic CNY session
        client.request_text = Mock(return_value='{"message":"HTTP 429"}')
        result = client.cancel_market_listing_structured("123")
        self.assertTrue(result.outcome_unknown and result.rate_limited)
        self.assertFalse(result.ok)

    def test_ambiguous_429_brakes_and_keeps_locks(self):
        client = SteamClient(self.cfg)
        client.wallet_trade_error = lambda: None  # synthetic CNY session
        client.validate_session_credentials = Mock(return_value=(True, ""))
        other = self.valuation("b")
        other.group.market_hash_name = "Other"
        self.be.valuations.append(other)
        for status, text in ((0, "network exception: 429 bytes received before disconnect"),
                             (200, '{"error":"HTTP 429"}')):
            client.reset_market_channel_state()
            client._post_form_with_status = Mock(return_value=(status, text))
            response = client.sell_item_structured("a", 100)
            self.assertTrue(response.rate_limited and response.outcome_unknown)
            self.client.sell_item_structured.return_value = response
            sell = self.be.start_batch_sell(self.be.preview_batch_sell())
            self.assertIn("429", sell["message"])
            self.assertEqual((sell["summary"]["total"], sell["summary"]["processed"]), (2, 1))
            self.assertEqual(self.reload().get_status("a"), "unverified")
            self.ledger.mark_cancelled("a")
            self.be.active_market_listings = [self.listing, ActiveListing("456", "b", self.NAME, 15)]
            result = self.relist()
            self.assertIn("429", result["message"])
            self.assertEqual((result["summary"]["total"], result["summary"]["processed"]), (2, 1))
            self.assertEqual(self.reload().get_status("a"), "unverified")
            self.assertEqual(self.reload().get_interrupted_relists()[0]["phase"], "sell_requested")
            self.ledger.clear_relist_journal("a")
            self.ledger.mark_cancelled("a")

    def test_reset_keeps_worker_exclusive_and_inflight_hidden(self):
        entered, release = threading.Event(), threading.Event()

        def cancel(lid):
            entered.set()
            release.wait(5)
            return True, "ok"

        self.client.cancel_market_listing.side_effect = cancel
        coord = self.be.batch_relist_coordinator
        self.assertTrue(self.relist(async_mode=True)["ok"])
        try:
            self.assertTrue(entered.wait(4))
            self.assertFalse(self.ledger.get_interrupted_relists())
            self.assertTrue(self.ledger.has_unresolved_relist_journal("a"))
            self.switch_account()
            self.assertFalse(coord.status()["running"])
            self.assertTrue(coord.is_worker_active())
            self.assertFalse(self.be.run_deadline_and_pump_patrol()["ok"])
            self.assertFalse(self.be.start_batch_sell(self.be.preview_batch_sell())["ok"])
        finally:
            release.set()
            self.be.join_background_workers()
        self.assertFalse(coord.is_worker_active())
        with patch.object(self.be, "_run_patrol", return_value={"ok": True}):
            self.assertTrue(self.be.run_deadline_and_pump_patrol()["ok"])

    def test_sell_reset_hides_old_results_until_worker_exits(self):
        entered, release = threading.Event(), threading.Event()

        def sell(*args, **kwargs):
            entered.set()
            release.wait(5)
            return SellResult("a", self.NAME, True)

        self.client.sell_item_structured.side_effect = sell
        coord = self.be.batch_coordinator
        self.assertTrue(self.be.start_batch_sell(dict(self.be.preview_batch_sell(), async_mode=True))["ok"])
        try:
            self.assertTrue(entered.wait(4))
            self.switch_account()
            self.assertFalse(coord.status()["running"])
            self.assertTrue(coord.is_worker_active())
            self.assertFalse(self.be.run_deadline_and_pump_patrol()["ok"])
        finally:
            release.set()
            self.be.join_background_workers()
        self.assertFalse(coord.is_worker_active())
        self.assertFalse(coord.status()["results"])

    def test_worker_start_failure_rolls_back_both_queues(self):
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("startup")), patch.object(
                self.be, "_register_background_worker") as register:
            self.assertFalse(self.be.start_batch_sell(dict(self.be.preview_batch_sell(), async_mode=True))["ok"])
            self.assertFalse(self.relist(async_mode=True)["ok"])
            register.assert_not_called()
        for coord in (self.be.batch_coordinator, self.be.batch_relist_coordinator):
            self.assertFalse(coord.status()["running"])
            self.assertFalse(coord.is_worker_active())

    def test_journal_survives_crash_and_only_matching_fresh_evidence_unlocks(self):
        for aid, phase in zip(("a", "b", "c"), self.ledger.RELIST_PHASES):
            self.ledger.record_relist_phase(aid, "123", self.NAME, phase, app_id=730, target_buyer_cny=10)
        self.assertEqual(self.be.get_state_payload()["interruptedRelistCount"], 3)
        ledger = self.reload()
        self.assertFalse(ledger.listed)
        self.assertEqual(ledger.get_blocked_asset_ids(), {"a", "b", "c"})
        self.assertEqual(ledger.get_interrupted_relists()[0]["target_buyer_cny"], 10)
        ledger.active_steam_id = self.B
        self.assertFalse(ledger.get_interrupted_relists())
        self.assertFalse(ledger.is_blocked("a"))
        ledger.clear_relist_journal("a")
        ledger.reconcile_active_listings(set(), inventory_asset_ids={"a"})
        ledger.active_steam_id = self.A
        ledger.reconcile_active_listings({"a"}, complete=False, inventory_asset_ids={"b"})
        ledger.reconcile_active_listings(set(), inventory_asset_ids={"b"}, inventory_synced_at=1)
        ledger.reconcile_active_listings(set(), inventory_asset_ids={"b"}, queried_app_ids={570})
        self.assertEqual(len(ledger.get_interrupted_relists()), 3)
        ledger.reconcile_active_listings({"a"}, inventory_asset_ids={"b", "c"},
                                         inventory_synced_at=time.time() + 1, pending_asset_ids={"c"})
        ledger = self.reload()
        self.assertEqual([e["asset_id"] for e in ledger.get_interrupted_relists()], ["c"])
        self.assertTrue(ledger.is_blocked("a"))
        self.assertFalse(ledger.is_blocked("b"))
        ledger.clear_relist_journal("c")
        self.assertFalse(self.reload().get_interrupted_relists())

    def test_phase_on_disk_before_each_request_and_cleanup(self):
        seen = []

        def observe():
            ledger = self.reload()
            seen.append((ledger.get_interrupted_relists()[0]["phase"], ledger.is_blocked("a")))

        def cancel(lid):
            observe()
            return True, "ok"

        def sell(**kwargs):
            observe()
            return SellResult("a", self.NAME, True)

        self.client.cancel_market_listing.side_effect = cancel
        self.client.sell_item_structured.side_effect = sell
        self.be.batch_relist_coordinator.on_listing_cancelled = lambda lid: observe()
        self.ledger.mark_listed("a", self.NAME, 100, 1.15, listing_id="123", last_verified_at=99)
        self.assertEqual(self.relist()["summary"]["repriced"], 1)
        self.assertEqual(seen, [(p, True) for p in self.ledger.RELIST_PHASES])
        self.assertFalse(self.reload().get_interrupted_relists())
        self.assertEqual(self.reload().listed["a"]["prev_listing_id"], "123")

    def test_concurrent_inventory_cannot_resolve_inflight_sell(self):
        phases = []

        def sell(**kwargs):
            self.ledger.reconcile_active_listings(
                set(), complete=True, inventory_asset_ids={"a"}, inventory_synced_at=time.time() + 1
            )
            phases.extend(row["phase"] for row in self.reload().get_interrupted_relists())
            return SellResult("a", self.NAME, True)

        self.client.sell_item_structured.side_effect = sell
        self.assertEqual(self.relist()["summary"]["repriced"], 1)
        self.assertEqual(phases, ["sell_requested"])
        self.assertFalse(self.reload().get_interrupted_relists())

    def test_failed_journal_write_stops_before_cancel(self):
        with patch.object(self.ledger, "save", side_effect=OSError("disk full")):
            self.assertTrue(self.relist()["aborted"])
        self.client.cancel_market_listing.assert_not_called()
        self.client.sell_item_structured.assert_not_called()

    def test_interruption_during_sell_keeps_recovery_lock(self):
        class Crash(BaseException):
            pass

        self.client.sell_item_structured.side_effect = Crash()
        with self.assertRaises(Crash):
            self.relist()
        ledger = self.reload()
        self.assertEqual(ledger.get_status("a"), "cancelled")
        self.assertEqual(ledger.get_interrupted_relists()[0]["phase"], "sell_requested")
        self.assertTrue(ledger.is_blocked("a"))

    def test_terminal_skip_and_cancel_only_clear_journal(self):
        self.client.cancel_market_listing.side_effect = lambda lid: (
            setattr(self.val.group, "excluded_self_use", True) or True, "ok"
        )
        self.assertEqual(self.relist()["summary"]["skipped"], 1)
        self.assertFalse(self.reload().get_interrupted_relists())
        self.be.active_market_listings = [self.listing]
        result = self.be.start_batch_relist(dict(mode="targeted", hashName=self.NAME, action="cancel_only"))
        self.assertEqual(result["summary"]["cancelled"], 1)
        self.assertFalse(self.reload().get_interrupted_relists())
        self.client.sell_item_structured.assert_not_called()

    def test_register_both_async_workers(self):
        self.client.sell_item_structured.return_value = SellResult("a", self.NAME, False, message="rejected")
        with patch.object(self.be, "_register_background_worker",
                          wraps=self.be._register_background_worker) as register:
            self.assertTrue(self.be.start_batch_sell(dict(self.be.preview_batch_sell(), async_mode=True))["ok"])
            self.be.join_background_workers()
            self.assertFalse(self.be.batch_coordinator._thread.is_alive())
            self.assertTrue(self.relist(async_mode=True)["ok"])
            self.be.join_background_workers()
            self.assertFalse(self.be.batch_relist_coordinator._thread.is_alive())
            self.assertEqual([c.args[0] for c in register.call_args_list],
                             [self.be.batch_coordinator._thread, self.be.batch_relist_coordinator._thread])

    def test_write_cooldown_prevents_more_requests_until_reset(self):
        client = SteamClient(self.cfg)
        client.wallet_trade_error = lambda: None  # synthetic CNY session
        client.validate_session_credentials = Mock(return_value=(True, ""))
        client._post_form_with_status = Mock(return_value=(429, ""))
        client.request_text = Mock(return_value="")
        with patch("src.steam_client.time.time", return_value=1000):
            self.assertTrue(client.sell_item_structured("a", 100).rate_limited)
            self.assertTrue(client.is_write_rate_limited())
            self.assertEqual(client.write_429_remaining_sec(), 120)
            self.assertTrue(client.sell_item_structured("b", 100).rate_limited)
            self.assertTrue(client.cancel_market_listing_structured("123").rate_limited)
            client.request_text.assert_not_called()
            self.assertEqual(client._post_form_with_status.call_count, 1)
            client.reset_market_channel_state()
            self.assertFalse(client.is_write_rate_limited())
            client._post_form_with_status.side_effect = RuntimeError("HTTP 429")
            self.assertTrue(client.sell_item_structured("c", 100).rate_limited)
            client.reset_market_channel_state()
            client._post_form_with_status.side_effect = None
            client._post_form_with_status.return_value = 200, '{"success":false,"message":"HTTP 429"}'
            self.assertTrue(client.sell_item_structured("d", 100).rate_limited)

    def test_sell_queue_429_stops_after_first_item(self):
        other = self.valuation("b")
        other.group.market_hash_name = "Other"
        self.be.valuations.append(other)
        self.client.sell_item_structured.return_value = SellResult("a", self.NAME, False, rate_limited=True)
        result = self.be.start_batch_sell(self.be.preview_batch_sell())
        self.assertEqual(result["summary"]["total"], 2)
        self.assertEqual(result["summary"]["processed"], 1)
        self.assertIn("429", result["message"])
        self.assertEqual(self.client.sell_item_structured.call_count, 1)

    def test_relist_429_during_cancel_or_sell_stops_queue(self):
        self.be.active_market_listings.append(ActiveListing("456", "b", self.NAME, 15))
        self.client.cancel_market_listing.return_value = False, "HTTP 429"
        result = self.relist()
        self.assertEqual(result["summary"]["total"], 2)
        self.assertIn("429", result["message"])
        self.client.cancel_market_listing.assert_called_once_with("123")
        self.client.sell_item_structured.assert_not_called()
        self.client.cancel_market_listing.reset_mock()
        self.client.cancel_market_listing.return_value = True, "ok"
        self.client.sell_item_structured.return_value = SellResult("a", self.NAME, False, rate_limited=True)
        result = self.relist()
        self.assertIn("429", result["message"])
        self.client.cancel_market_listing.assert_called_once_with("123")
        self.assertEqual(self.client.sell_item_structured.call_count, 1)
        self.assertFalse(self.reload().get_interrupted_relists())

    def test_structured_cancel_classification_and_legacy_tuple(self):
        client = SteamClient(self.cfg)
        client.wallet_trade_error = lambda: None  # synthetic CNY session
        client.request_text = Mock(return_value='{"success":true}')
        self.assertEqual(client.cancel_market_listing_structured("123"), CancelResult(True, "已撤单"))
        self.assertTrue(client.cancel_market_listing("123")[0])
        for code in (401, 403, 422, 500, 503, 429):
            client.request_text.side_effect = urllib.error.HTTPError("url", code, "error", {}, None)
            result = client.cancel_market_listing_structured("123")
            self.assertFalse(result.ok)
            self.assertEqual(result.outcome_unknown, code not in (401, 403, 429))
            self.assertEqual(result.session_expired, code in (401, 403))
            self.assertEqual(result.rate_limited, code == 429)
        client.reset_market_channel_state()
        rejected = RuntimeError("HTTP 422")
        rejected.__cause__ = urllib.error.HTTPError("url", 422, "error", {}, None)
        client.request_text.side_effect = rejected
        self.assertTrue(client.cancel_market_listing_structured("123").outcome_unknown)
        for error in (TimeoutError(), ConnectionResetError(), urllib.error.URLError("offline"),
                      RuntimeError("HTTP 502")):
            client.request_text.side_effect = error
            self.assertTrue(client.cancel_market_listing_structured("123").outcome_unknown)

    def test_cancel_timeout_blocks_asset_for_batch_manual_and_patrol(self):
        self.client.cancel_market_listing.side_effect = TimeoutError("timeout")
        result = self.relist()
        self.assertEqual(result["summary"]["needsReconciliation"], 1)
        self.assertEqual(result["summary"]["unverified"], 1)
        self.assertTrue(result["results"][0]["outcomeUnknown"])
        self.assertTrue(result["results"][0]["needsReconciliation"])
        self.assertEqual(self.reload().get_interrupted_relists()[0]["phase"], "cancelling")
        self.ledger.clear_relist_journal("a")
        self.assertTrue(self.ledger.is_blocked("a"))
        self.ledger.mark_cancelled("a")
        manual = self.be.reprice_or_cancel_my_listings(self.NAME, action="reprice_to_ask1")
        self.assertTrue(manual["needsReconciliation"])
        self.assertEqual(self.ledger.get_status("a"), "unverified")
        self.ledger.mark_cancelled("a")
        self.client.fetch_my_active_listings = Mock(return_value=[self.listing])
        self.val.halted_by_circuit_breaker = True
        result = self.be.run_deadline_and_pump_patrol()
        self.assertTrue(result["actions"][0]["outcomeUnknown"])
        self.assertEqual(self.reload().listed["a"]["source"], "cancel_outcome_unknown")
        self.assertTrue(self.ledger.is_blocked("a"))
        self.client.sell_item_structured.assert_not_called()

    def test_patrol_and_batches_exclude_each_other_until_worker_exits(self):
        barrier = threading.Barrier(2, timeout=4)
        release = threading.Event()

        def patrol(*args):
            barrier.wait()
            release.wait(4)
            return {"ok": True}

        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(self.be, "_run_patrol", patrol):
            task = pool.submit(self.be.run_deadline_and_pump_patrol)
            try:
                barrier.wait()
                self.assertFalse(self.relist()["ok"])
                self.assertFalse(self.be.start_batch_sell(self.be.preview_batch_sell())["ok"])
                self.assertFalse(self.be.run_deadline_and_pump_patrol()["ok"])
            finally:
                release.set()
            self.assertTrue(task.result()["ok"])
        for coord in (self.be.batch_coordinator, self.be.batch_relist_coordinator):
            with patch.object(coord, "status", return_value={"running": True}):
                self.assertFalse(self.be.run_deadline_and_pump_patrol()["ok"])
        self.client.cancel_market_listing.assert_not_called()
        self.client.sell_item_structured.assert_not_called()

    def test_new_lifecycle_clears_old_listing_and_verification_but_active_keeps_both(self):
        for closed in ("cancelled", "failed", "sold"):
            for status in self.ledger.BLOCKED_STATUSES:
                self.ledger._write("a", self.NAME, 100, 1.15, closed, listing_id="123", last_verified_at=7)
                self.ledger._write("a", self.NAME, 100, 1.15, status, listing_id="")
                row = self.reload().listed["a"]
                self.assertEqual((row["prev_listing_id"], row["listing_id"]), ("123", ""))
                self.assertEqual((row["verified_at"], row["last_verified_at"]), (0, 0))
                self.ledger._write("a", self.NAME, 100, 1.15, closed, listing_id="123", last_verified_at=7)
                self.ledger._write("a", self.NAME, 100, 1.15, status, listing_id="789")
                row = self.reload().listed["a"]
                self.assertEqual((row["listing_id"], row["verified_at"], row["last_verified_at"]), ("789", 0, 0))
        self.ledger.mark_pending("a", self.NAME, 100, 1.15, listing_id="456", last_verified_at=10)
        self.ledger.mark_listed("a", self.NAME, 100, 1.15)
        self.ledger.mark_unverified("a", self.NAME, 100, 1.15)
        row = self.reload().listed["a"]
        self.assertEqual((row["listing_id"], row["last_verified_at"]), ("456", 10))
