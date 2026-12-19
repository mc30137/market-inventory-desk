import datetime as dt
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, mock_open, patch

from src.apple_server import AppleDesktopBackend, create_apple_http_server
from src.batch_relist_flow import BatchRelistCoordinator, _aggregate_succeeded_items
from src.inventory_sync_flow import InventorySyncCoordinator
from src.listing_patrol_mixin import ListingPatrolMixin, compute_stale_markdown_plan
from src.models import AppConfig, InventoryGroup, PricePoint, SteamFeeCalculator
from src.storage import InventorySnapshotCache, ListedAssetLedger, PersistenceManager


class Wave3Tests(unittest.TestCase):
    def setUp(self):
        self.be = be = AppleDesktopBackend.__new__(AppleDesktopBackend)
        be.config = AppConfig(steam_id="dummy")
        be.touch_heartbeat = Mock()
        be._sync_account_identity = Mock()
        be._active_listings_lock = threading.RLock()
        be._valuations_lock = threading.RLock()
        be._settings_revision = 0
        be.valuations = []
        be.active_market_listings = []
        be.listed_ledger = Mock()
        be.listed_ledger.snapshot_entries.return_value = {}
        self.job = BatchRelistCoordinator(None, be.listed_ledger, be.config)

    def test_fee_vectors_and_step_search(self):
        fee = SteamFeeCalculator
        for inc, vectors in [
            (5, [(1, 10, 24), (24, 10, 24), (28, 10, 24), (29, 15, 29), (117, 100, 117)]),
            (1, [(1, 7, 21), (21, 7, 21), (22, 8, 22), (117, 100, 117)]),
        ]:
            with patch.object(fee, "DEFAULT_CURRENCY_INCREMENT_CENTS", inc):
                for target, seller, actual in vectors:
                    self.assertEqual(fee.buyer_to_seller_cents(target, 7), (seller, actual))
                for target in range(1, 500):
                    seller, actual = fee.buyer_to_seller_cents(target, 7)
                    self.assertEqual(seller % inc, 0)
                    self.assertEqual(fee.seller_to_buyer_cents(seller, 7), actual)
                    self.assertLessEqual(actual, max(target, fee.min_buyer_cents(7)))
                    self.assertGreater(fee.seller_to_buyer_cents(seller + inc, 7), target)

    def test_timestamp_strings(self):
        parse = ListingPatrolMixin._parse_listing_at
        for raw in ("1700000000", "1700000000.5", " 1700000000 "):
            expected = dt.datetime.fromtimestamp(float(raw), dt.timezone.utc).replace(tzinfo=None)
            self.assertEqual(parse({"time_created": raw}), expected)
        for raw in ("", "1000000000", "1e10", "NaN", "9" * 100, "123a", None):
            self.assertIsNone(parse({"created": raw}))

    def test_lifecycle_fallback_shared_by_summary_and_worker(self):
        item = SimpleNamespace(asset_id="a", market_hash_name="h", buyer_pays_cny=100)
        self.be.active_market_listings = [item]
        now = time.time()
        for remote, current, previous, match in [
            ("2", "1", "", False), ("2", "", "2", False), ("2", " 2 ", "1", True),
            ("2", "", "1", True), ("", "1", "", True),
        ]:
            item.listing_id = remote
            self.be.listed_ledger.get_entry_copy.return_value = dict(
                listing_id=current, prev_listing_id=previous, listed_at=now - 3600)
            row = self.be._collect_my_listings_by_hash()["h"][0]
            self.assertEqual(row["listedAtEstimated"], match)
            self.assertEqual(row["ageHours"], 1 if match else None)
            self.assertEqual(self.job._age_hours(item, now), 1 if match else None)
        item.listed_at = dt.datetime.fromtimestamp(now - 7200, dt.timezone.utc)
        self.assertAlmostEqual(self.job._age_hours(item, now), 2, places=5)
        self.assertFalse(self.be._collect_my_listings_by_hash()["h"][0]["listedAtEstimated"])

    def test_mixed_stale_tier_and_blocked_prices(self):
        entries = [dict(buyerCny=100, sellerNetCny=87, status="listed",
                        listingId=str(day), ageHours=day * 24) for day in (12, 4, 1)]
        with patch("src.apple_server.compute_stale_markdown_plan",
                   wraps=compute_stale_markdown_plan) as plan:
            tier = self.be._build_my_listing_summary(
                "h", 90, 89, by_hash_cache={"h": entries}, bid1_cny=80)["myListingTiers"][0]
            self.assertEqual([c.kwargs["age_hours"] for c in plan.call_args_list], [288, 96])
        self.assertEqual(tier["staleListingIds"], ["12", "4"])
        self.assertEqual(tier["staleStage"], "deep_stale")
        self.assertEqual(tier["stalePlansCount"], 2)
        self.assertTrue(tier["staleMixedPrices"])
        self.assertEqual(tier["staleSuggestedMinBuyerCny"], SteamFeeCalculator.buyer_yuan_to_seller(89)[2])
        self.assertEqual(tier["staleSuggestedMaxBuyerCny"], tier["staleSuggestedBuyerCny"])
        blocked = self.be._build_my_listing_summary(
            "h", 90, 89, by_hash_cache={"h": entries}, is_pump=True)["myListingTiers"][0]
        self.assertEqual(blocked["stalePlansCount"], 0)
        self.assertFalse(blocked["staleMixedPrices"])
        self.assertEqual(blocked["staleSuggestedMinBuyerCny"], 0)
        self.assertEqual(blocked["staleSuggestedMaxBuyerCny"], 0)

    def test_history_tail_evidence(self):
        cache = InventorySnapshotCache.__new__(InventorySnapshotCache)
        cache._lock = threading.RLock()
        metrics = {}
        cache.valuations = {(730, "h"): dict(metrics=metrics, history_fetched_at=time.time())}
        for count, hours, valid in [(23, 167, True), (1, 169, False), (24, 25, False), (30, 23, True)]:
            ts = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
            metrics["history"] = [{"ts": ts.strftime("%Y-%m-%d %H:%M:%S")}] * count
            self.assertEqual(cache.history_is_fresh("h", 600, app_id=730), valid)
            self.assertFalse(cache.history_is_fresh("h", 600, 1, 1, app_id=730))
        for count in (1, 30):
            for tail in (None, {}, {"ts": 1}, {"ts": "broken"}):
                metrics["history"] = [tail] * count
                self.assertFalse(cache.history_is_fresh("h", 600, app_id=730))

    def test_strict_booleans(self):
        for key in ("steam_direct", "steam_proxy_fallback", "remember_login",
                    "enable_pyramid", "patrol_enabled"):
            for raw in ("false", 1, None):
                with self.assertRaises(ValueError):
                    self.be.save_config_dict({key: raw})

    def test_strict_numbers_and_relist_target(self):
        for raw in (True, "abc", float("nan"), "inf", -1, 10 ** 400):
            for key in ("deadline_urgent_hours", "stale_reprice_days", "min_price_cny",
                        "min_acceptable_price_cny", "price_cache_ttl_sec"):
                with self.assertRaises(ValueError):
                    self.be.save_config_dict({"remember_login": False, key: raw})
                self.assertTrue(self.be.config.remember_login)
            with self.assertRaises(ValueError):
                self.be._relist_args({"targetBuyerCny": raw})
        self.assertEqual(self.be._relist_args({"targetBuyerCny": "2.5"})["target_buyer_cny"], 2.5)
        self.assertEqual(self.be._relist_args({})["target_buyer_cny"], 0)

    @patch("src.storage._atomic_write_json")
    def test_app_ids_and_valid_config(self, write):
        for apps in ([], 730, [730, True], [570, "abc"], [730.2], [1]):
            with self.assertRaises(ValueError):
                self.be.save_config_dict({"enabled_app_ids": apps})
        write.assert_not_called()
        self.be.save_config_dict(dict(enabled_app_ids=[570, "730", 570], remember_login=False,
                                     min_price_cny="", min_acceptable_price_cny=None,
                                     stale_reprice_days=999, deadline_urgent_hours=5,
                                     price_cache_ttl_sec=90, enable_pyramid=True))
        data = write.call_args.args[1]
        self.assertEqual(data["enabled_app_ids"], [570, 730])
        self.assertEqual(data["price_cache_ttl_sec"], 90)
        self.assertEqual(data["stale_reprice_days"], 90)
        self.assertEqual(data["min_price_cny"], 0)
        self.assertIsNone(data["min_acceptable_price_cny"])
        self.be.save_config_dict({"enabled_app_ids": [570]})
        self.assertEqual(write.call_args.args[1]["enabled_app_ids"], [570])

    def test_disk_config_recovery(self):
        raw = json.dumps(dict(steam_direct="false", remember_login="0", steam_login_secure="dummy",
                              patrol_enabled="no", enable_pyramid=False, steam_proxy_fallback="yes",
                              enabled_app_ids=[True, 99, "570", 570, "bad"], min_price_cny=-1,
                              deadline_urgent_hours=True, price_cache_ttl_sec="NaN", stale_reprice_days="bad"))
        with patch("os.path.exists", return_value=True), patch("builtins.open", mock_open(read_data=raw)):
            cfg = PersistenceManager.load_config()
        self.assertFalse(cfg.steam_direct or cfg.remember_login or cfg.patrol_enabled or cfg.enable_pyramid)
        self.assertTrue(cfg.steam_proxy_fallback)
        self.assertEqual(cfg.steam_login_secure, "")
        self.assertEqual(cfg.enabled_app_ids, [570])
        for key in ("min_price_cny", "deadline_urgent_hours", "price_cache_ttl_sec", "stale_reprice_days"):
            self.assertEqual(getattr(cfg, key), getattr(AppConfig(), key))

    def test_incremental_groups_match_rebuild(self):
        for i in range(5):
            row = dict(hashName="h", repriced=True, newBuyerCny=2 + i % 2, oldBuyerCny=5 + i,
                       requiresConfirmation=i == 2, needsReconciliation=i == 4)
            self.job._record_row(0, row)
            snap = self.job.status()
            self.assertEqual(snap["succeededItems"], _aggregate_succeeded_items(snap["results"]))
        first = snap["succeededItems"][0]
        self.assertEqual((first["count"], first["pendingCount"], first["oldBuyerCny"]), (2, 1, 6))

    def test_seq_window_and_unchanged_no_deepcopy(self):
        self.assertEqual(self.job.status()["resultSeq"], 0)
        for i in range(105):
            self.job._record_row(0, {"i": i}, skipped=True)
        snap = self.job.status(since_seq=0)
        self.assertTrue(snap["resultsTruncated"])
        self.assertEqual(snap["totalResultsCount"], 105)
        self.assertEqual(len(snap["results"]), 100)
        self.assertEqual(self.job.status(max_results=1)["results"], [{"i": 104}])
        self.assertEqual(self.job.status(max_results=0)["results"], [])
        seq = snap["resultSeq"]
        with patch("src.batch_relist_flow.copy.deepcopy", side_effect=AssertionError):
            light = self.job.status(since_seq=seq)
        self.assertTrue(light["unchanged"])
        self.assertEqual(light["results"] + light["succeededItems"], [])
        light["summary"]["processed"] = -1
        self.assertEqual(self.job.status()["summary"]["processed"], 105)
        aborted = self.job.abort()["resultSeq"]
        self.assertGreater(aborted, seq)
        self.job.reset_for_account_change()
        reset = self.job.status()
        self.assertGreater(reset["resultSeq"], aborted)
        self.assertEqual(reset["results"], [])
        self.assertGreater(self.job.reject_start("invalid")["resultSeq"], reset["resultSeq"])

    def test_finalization_advances_sequence_before_and_after_callback(self):
        self.job._snapshot.update(running=True, skippedReasons={})
        self.job.on_relist_complete = Mock()
        self.job._run_plan([], None, "", 0, threading.Event(), {}, {})
        callback = self.job.on_relist_complete.call_args.args[0]
        self.assertGreater(callback["resultSeq"], 0)
        done = self.job.status(since_seq=callback["resultSeq"])
        self.assertGreater(done["resultSeq"], callback["resultSeq"])
        self.assertFalse(done["running"])
        self.assertEqual(done["currentPhase"], "done")

    def test_http_since_seq(self):
        self.be.batch_relist_coordinator = self.job
        with patch("src.apple_server.ReusableThreadingHTTPServer") as server:
            server.return_value.server_address = ("localhost", 1)
            create_apple_http_server(self.be, port=1)
            handler = server.call_args.args[1]
        request = Mock(path="/api/batch_relist/status?sinceSeq=0")
        request._validate_host_header.return_value = True, 200, ""
        handler.do_GET(request)
        self.assertTrue(request._send_json.call_args.args[0]["unchanged"])
        request.path = "/api/batch_relist/status?sinceSeq=bad"
        handler.do_GET(request)
        self.assertEqual(request._send_json.call_args.kwargs["status"], 400)
        for i in range(2):
            self.job._record_row(0, dict(hashName=str(i), repriced=True, newBuyerCny=1))
        for query in ("maxResults=1", "sinceSeq=0&maxResults=1", "maxResults=0"):
            request.path = "/api/batch_relist/status?" + query
            handler.do_GET(request)
            self.assertEqual(request._send_json.call_args.args[0],
                             self.job.status(max_results=int(query[-1])))
        for limit in ("bad", "-1"):
            request.path = "/api/batch_relist/status?maxResults=" + limit
            handler.do_GET(request)
            self.assertEqual(request._send_json.call_args.kwargs["status"], 400)

    def test_inventory_worker_typeerror_is_reported_once(self):
        self.be.fetch_real_inventory = Mock(side_effect=TypeError("internal"))
        sync = InventorySyncCoordinator(self.be)
        sync._run(False, force_listing_sync=True)
        self.be.fetch_real_inventory.assert_called_once()
        self.assertEqual(sync.snapshot()["error"], "internal")

        def legacy(progress_cb, cancel_event, incremental):
            return True, "ok"

        self.be.fetch_real_inventory = legacy
        sync._run(False, force_listing_sync=True)
        self.assertTrue(sync.snapshot()["ok"])

    def test_buff_warning_does_not_block_inventory(self):
        self.be.sync_buff_orders = Mock(side_effect=OSError)
        self.be.fetch_real_inventory = Mock(return_value=(True, "ok"))
        sync = InventorySyncCoordinator(self.be)
        with self.assertLogs("src.inventory_sync_flow"):
            sync._run(True)
        self.assertTrue(sync.snapshot()["ok"])
        self.assertIn("OSError", sync.snapshot()["warning"])

    def test_start_and_listing_adapters_no_retry(self):
        self.be.config.steam_id = "dummy"
        self.be.config.steam_login_secure = "dummy"
        self.be.inventory_sync = Mock()
        start = self.be.inventory_sync.start
        start.side_effect = TypeError("internal")
        with self.assertRaisesRegex(TypeError, "internal"):
            self.be.start_inventory_sync()
        start.assert_called_once()
        legacy = Mock(side_effect=TypeError("internal"))
        self.be.client = SimpleNamespace(fetch_my_active_listings=legacy)
        with self.assertRaisesRegex(TypeError, "internal"):
            self.be._fetch_listings_locked(fast_mode=True, force_probe=True)
        legacy.assert_called_once_with(fast_mode=True, force_probe=True)

        def partial(fast_mode):
            return fast_mode

        self.be.client.fetch_my_active_listings_result = partial
        self.assertTrue(self.be._fetch_listings_locked(fast_mode=True, force_probe=True))

    def test_transport_typeerror_not_replayed(self):
        client = ListingPatrolMixin()
        client.request_json = Mock(side_effect=TypeError("internal"))
        client.request_text = Mock(side_effect=TypeError("internal"))
        with self.assertRaisesRegex(TypeError, "internal"):
            client._request_listings_json("url", {})
        with self.assertRaisesRegex(TypeError, "internal"):
            client._request_listings_ssr_html()
        client.request_json.assert_called_once()
        client.request_text.assert_called_once()
        client.request_json = lambda url, extra_headers: extra_headers
        self.assertEqual(client._request_listings_json("url", {"a": "b"}), {"a": "b"})

    def test_completion_warnings_and_cache_io(self):
        self.be.snapshot_cache = Mock()
        self.be.snapshot_cache.save_active_listings.side_effect = OSError("private")
        self.be._rebuild_my_listing_valuations_from_sources = Mock(side_effect=ValueError("private"))
        with self.assertLogs("src.apple_server", level="WARNING") as logs:
            self.be._on_batch_relist_complete({"summary": {"cancelled": 1}})
        self.assertEqual(len(logs.output), 2)
        self.assertNotIn("private", str(logs.output))
        self.assertIn("ValueError", self.be._last_local_warning)
        with patch("os.path.exists", return_value=False):
            cache = InventorySnapshotCache()
        with patch("src.storage._atomic_write_json", side_effect=OSError), self.assertLogs("src.storage"):
            cache.save_active_listings([])
        self.assertIn("OSError", cache.last_save_warning)

    def test_actual_ledger_listed_id_replacement_resets_age_and_preserves_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_file = os.path.join(tmp, "ledger.json")
            t_clock = [time.time() - 10 * 86400.0]
            ledger = ListedAssetLedger(ledger_file, steam_id="sid1")
            ledger._now = lambda: t_clock[0]
            ledger.mark_listed("a1", "AK-47 | Redline", 900, 10.35, listing_id="101", steam_id="sid1")
            t_clock[0] += 10 * 86400.0
            # Direct listed -> listed with a different listing_id must reset lifecycle age.
            ledger.mark_listed("a1", "AK-47 | Redline", 900, 10.35, listing_id="202", steam_id="sid1")
            rec = ledger.get_entry_copy("a1")
            self.assertEqual(rec["listing_id"], "202")
            self.assertEqual(rec["prev_listing_id"], "101")
            self.assertAlmostEqual(rec["listed_at"], t_clock[0], delta=1.0)

            self.be.listed_ledger = ledger
            item = SimpleNamespace(asset_id="a1", market_hash_name="AK-47 | Redline",
                                   buyer_pays_cny=10.35, listing_id="202", listed_at=None)
            self.be.active_market_listings = [item]
            row = self.be._collect_my_listings_by_hash()["AK-47 | Redline"][0]
            self.assertLess(row["ageHours"], 0.1)
            worker = BatchRelistCoordinator(None, ledger, self.be.config)
            self.assertLess(worker._age_hours(item, t_clock[0] + 60.0), 0.1)

            # Legitimate pending(no id) -> listed(new id) preserves creation timestamp.
            t_pend = t_clock[0] - 1800.0
            ledger2 = ListedAssetLedger(os.path.join(tmp, "ledger2.json"), steam_id="sid1")
            ledger2._now = lambda: t_pend
            ledger2.mark_pending("a2", "M4A1-S", 800, 9.20, listing_id="", steam_id="sid1")
            ledger2._now = lambda: t_pend + 1800.0
            ledger2.mark_listed("a2", "M4A1-S", 800, 9.20, listing_id="303", steam_id="sid1")
            self.assertAlmostEqual(ledger2.get_entry_copy("a2")["listed_at"], t_pend, delta=1.0)

    def test_blocked_oldest_plan_does_not_hide_actionable_younger_plan(self):
        # Ask=100, Bid=90, T1=100, listed=100, reservation floor=98:
        # 12-day listing hits floor and is blocked; 4-day listing suggests 99.00 and is actionable.
        self.be.config.min_acceptable_price_cny = 98.0
        entries = [
            dict(buyerCny=100.0, sellerNetCny=86.96, status="listed", listingId="old12", ageHours=12 * 24.0),
            dict(buyerCny=100.0, sellerNetCny=86.96, status="listed", listingId="young4", ageHours=4 * 24.0),
        ]
        tier = self.be._build_my_listing_summary(
            "h", 100.0, 100.0, by_hash_cache={"h": entries}, bid1_cny=90.0
        )["myListingTiers"][0]
        self.assertGreater(tier["staleSuggestedBuyerCny"], 0.0)
        self.assertFalse(tier["staleBlockedByFloor"])
        self.assertEqual(tier["stalePlansCount"], 1)
        self.assertEqual(tier["staleBlockedCount"], 1)
        self.assertEqual(tier["staleListingIds"], ["young4"])

    def test_disk_config_rejects_invalid_delays_and_quantities(self):
        raw = json.dumps(dict(
            delay_min_sec=True,
            delay_max_sec="NaN",
            read_delay_min_sec=-2.5,
            read_timeout_sec=0,
            max_listings_per_item=1.5,
            pyramid_min_qty=False,
            read_burst_count=0,
            read_max_retries="bad",
        ))
        with patch("os.path.exists", return_value=True), patch("builtins.open", mock_open(read_data=raw)):
            cfg = PersistenceManager.load_config()
        default_cfg = AppConfig()
        for k in ("delay_min_sec", "delay_max_sec", "read_delay_min_sec", "read_timeout_sec",
                  "max_listings_per_item", "pyramid_min_qty", "read_burst_count", "read_max_retries"):
            self.assertEqual(getattr(cfg, k), getattr(default_cfg, k))

        inverted = json.dumps(dict(delay_min_sec=3.0, delay_max_sec=1.0))
        with patch("os.path.exists", return_value=True), patch("builtins.open", mock_open(read_data=inverted)):
            cfg2 = PersistenceManager.load_config()
        self.assertEqual((cfg2.delay_min_sec, cfg2.delay_max_sec), (3.0, 3.0))

    def test_disk_numeric_fields_reject_invalid_values(self):
        defaults = AppConfig()
        keys = [k for k, v in vars(defaults).items() if type(v) in (float, int)]
        keys.append("min_acceptable_price_cny")
        for raw in ("true", "NaN", "Infinity", "-Infinity", "-1", "2.00000000000000001"):
            fields = [k for k in keys if not raw.startswith("2.") or type(getattr(defaults, k)) is int]
            data = "{" + ",".join(json.dumps(k) + ":" + raw for k in fields) + "}"
            with patch("os.path.exists", return_value=True), patch("builtins.open", mock_open(read_data=data)):
                cfg = PersistenceManager.load_config()
            for k in fields:
                self.assertEqual(getattr(cfg, k), getattr(defaults, k), (k, raw))

    def test_changed_seq_polling_bounds_many_success_groups_and_ui_truncation(self):
        for i in range(125):
            self.job._record_row(0, dict(
                hashName=f"Item_{i}", nameCn=f"饰品_{i}",
                repriced=True, newBuyerCny=round(10.0 + i * 0.1, 2), oldBuyerCny=25.0,
            ))
        polled = self.job.status(since_seq=1)
        self.assertFalse(polled.get("unchanged", False))
        self.assertTrue(polled["resultsTruncated"])
        self.assertEqual(polled["totalResultsCount"], 125)
        self.assertEqual(len(polled["results"]), 100)
        self.assertTrue(polled["succeededTruncated"])
        self.assertEqual(polled["totalSucceededGroupCount"], 125)
        self.assertEqual(len(polled["succeededItems"]), 100)
        self.assertEqual(polled["succeededItemCount"], 125)
        full = self.job.status()
        self.assertEqual(len(full["succeededItems"]), 125)
        self.assertEqual(len(full["results"]), 125)

        html = Path("ui/apple_stocks_ui.html").read_text(encoding="utf-8")
        self.assertIn("status.resultsTruncated", html)
        self.assertIn("status.succeededTruncated", html)
        self.assertIn("if (!status.unchanged) {\n            syncTargetedCtxFromStatus(status);", html.replace("\r\n", "\n"))

    def test_refresh_failures_warn_without_blocking(self):
        self.be.config.steam_login_secure = "sid||tok"
        self.be.config.session_id = "sess"
        self.be.config.buff_session = "buff"
        self.be._rebuild_my_listing_valuations_from_sources = Mock(side_effect=RuntimeError("secret_rebuild"))
        self.be.inventory_sync = Mock()
        self.be.inventory_sync.is_running.return_value = False
        self.be.inventory_sync.start.side_effect = OSError("secret_timer")
        with patch("src.apple_server.threading.Timer") as timer_cls, self.assertLogs("src.apple_server", level="WARNING") as logs1:
            self.be._on_batch_sell_complete({"summary": {"accepted": 1}})
            cb = timer_cls.call_args.args[1]
            cb()
        self.assertIn("RuntimeError", str(logs1.output))
        self.assertIn("OSError", self.be._last_local_warning)
        self.assertNotIn("secret_", str(logs1.output))

        # Incremental BUFF sync warning inside fetch_real_inventory + auto-login BUFF sync warning
        with tempfile.TemporaryDirectory() as tmp:
            self.addCleanup(AppleDesktopBackend.join_background_workers, 3.0)
            cfg = AppConfig(
                steam_id="76561198123456789",
                session_id="sess",
                steam_login_secure="76561198123456789||tok",
                buff_session="buff",
                delay_min_sec=0.0,
                delay_max_sec=0.0,
                config_file=os.path.join(tmp, "cfg.json"),
                exclusion_file=os.path.join(tmp, "excl.json"),
                listed_assets_file=os.path.join(tmp, "listed.json"),
                purchase_ledger_file=os.path.join(tmp, "ledger.json"),
                inventory_cache_file=os.path.join(tmp, "inventory_cache.json"),
            )
            be = AppleDesktopBackend(cfg)
            be.client.fetch_wallet_fee_info = Mock(return_value=None)
            be._start_background_listing_sync = Mock(return_value=None)
            grp = InventoryGroup(
                market_hash_name="AK-47 | Redline (Field-Tested)",
                market_name_cn="红线",
                app_id=730,
                context_id=2,
                is_commodity=False,
                item_type="Rifle",
                asset_ids=["a1"],
            )
            now_utc = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None, minute=0, second=0, microsecond=0)
            hist = [PricePoint(now_utc - dt.timedelta(days=1), 10.0, 5), PricePoint(now_utc, 10.0, 5)]
            with patch.object(be.client, "fetch_inventory_groups", return_value=[grp]), \
                 patch.object(be.client, "fetch_my_active_listings", return_value=[]), \
                 patch.object(be.client, "fetch_orderbook", return_value=([], 10.0)), \
                 patch.object(be.client, "fetch_history", return_value=hist), \
                 patch.object(be.client, "fetch_external_cash_price", return_value=None), \
                 patch.object(be, "sync_buff_orders", side_effect=ValueError("secret_inc_buff")), \
                 self.assertLogs("src.apple_server", level="WARNING") as logs2:
                ok, _ = be.fetch_real_inventory(incremental=True)
            self.assertTrue(ok)
            self.assertIn("ValueError", be._last_local_warning)
            self.assertNotIn("secret_inc_buff", str(logs2.output))

            failure = KeyError("secret_auto_buff")
            with patch.object(be.config, "steam_login_secure", "mock"), \
                 patch("src.apple_server.open_cdp_tab", return_value={"id": "t1", "webSocketDebuggerUrl": ""}), \
                 patch("src.apple_server.close_cdp_tab"), \
                 patch.object(be, "try_sync_cookies_from_cdp", return_value=True), \
                 patch.object(be, "sync_buff_orders", side_effect=failure) as buff, \
                 patch.object(be, "_warn_local_failure", wraps=be._warn_local_failure) as warn, \
                 patch.object(be, "start_inventory_sync", return_value={"state": "ready", "phaseText": "ok"}) as sync, \
                 patch("src.apple_server.threading.Thread") as thread_cls, \
                 self.assertLogs("src.apple_server", level="WARNING") as logs3:
                started, _ = be.start_automated_account_login()
                self.assertTrue(started)
                worker = thread_cls.call_args.kwargs["target"]
                worker()
            buff.assert_called_once_with("")
            warn.assert_called_once_with("自动登录 BUFF 买单同步失败", failure)
            sync.assert_called_once_with(async_mode=False, sync_buff=False)
            self.assertEqual(be._last_local_warning, "自动登录 BUFF 买单同步失败 (KeyError)")
            self.assertIn(be._last_local_warning, str(logs3.output))
            self.assertNotIn("secret_auto_buff", str(logs3.output))

    def test_executable_js_python_fee_parity(self):
        node_exe = shutil.which("node")
        if not node_exe:
            self.skipTest("node not installed")
        html = Path("ui/apple_stocks_ui.html").read_text(encoding="utf-8")
        scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", html)
        js_lines = scripts[-1].splitlines()
        start = next(i for i, l in enumerate(js_lines) if "function sellerToBuyerCents" in l)
        end = next(i for i in range(start + 1, len(js_lines))
                   if js_lines[i].startswith("    function ") and "buyerYuanToSeller" not in js_lines[i])
        snippet = "\n".join(js_lines[start:end])
        script = (
            "let __fmin = 7, __inc = 1;\n"
            "function getFeeParams() { return { feeMin: __fmin, steamRate: 0.05, pubRate: 0.10, inc: __inc }; }\n"
            + snippet
            + "\nconst out = [];\n"
            "for (const [fmin, inc] of [[7, 1], [7, 5]]) {\n"
            "  __fmin = fmin; __inc = inc;\n"
            "  for (const s of [1, 7, 10, 15, 50, 100, 123, 999, 5555]) {\n"
            "    const b = sellerToBuyerCents(s);\n"
            "    out.push([fmin, inc, s, b, buyerYuanToSeller(b / 100)]);\n"
            "  }\n"
            "  for (const b of [1, 20, 24, 28, 29, 117]) {\n"
            "    out.push([fmin, inc, null, b, buyerYuanToSeller(b / 100)]);\n"
            "  }\n"
            "}\nconsole.log(JSON.stringify(out));\n"
        )
        proc = subprocess.run([node_exe, "-e", script], capture_output=True, text=True, check=True)
        rows = json.loads(proc.stdout)
        try:
            for fmin, inc, s, js_b, js_res in rows:
                SteamFeeCalculator.DEFAULT_FEE_MINIMUM_CENTS = fmin
                SteamFeeCalculator.DEFAULT_CURRENCY_INCREMENT_CENTS = inc
                if s is not None:
                    self.assertEqual(SteamFeeCalculator.seller_to_buyer_cents(s, fmin), js_b)
                b_yuan = js_b / 100.0
                sc, sy, by = SteamFeeCalculator.buyer_yuan_to_seller(b_yuan, fmin)
                self.assertEqual(
                    (sc, round(sy, 2), round(by, 2)),
                    (js_res["sellerCents"], round(js_res["sellerYuan"], 2), round(js_res["buyerYuan"], 2)),
                )
        finally:
            SteamFeeCalculator.reset_defaults()
