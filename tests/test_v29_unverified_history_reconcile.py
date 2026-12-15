"""Offline sale history, ledger transitions and local desktop API."""
import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from src.apple_server import AppleDesktopBackend, create_apple_http_server
from src.listing_patrol_mixin import ActiveListing
from src.models import AppConfig
from src.steam_client import SteamClient
from src.storage import ListedAssetLedger


def sale(aid="101", lid="901", ts=1700000000123):
    return {
        "event_type": 3, "time_event": ts, "time_listing": 1699999999000,
        "listing": {"listingid": lid, "asset": {"id": aid, "appid": 730, "contextid": "2"}},
        "purchase": {"received_amount": 87, "received_currencyid": 23},
        "description": {"market_hash_name": "Test item", "appid": 730},
    }


def page(*items, total=None):
    return {"eResult": 1, "rgItems": list(items), "cTotal": len(items) if total is None else total}


def ssr(payload, account="test-account", route="/market/history"):
    queries = [
        {"queryKey": ["listings"], "state": {"status": "success", "data": page()}},
        {"queryKey": ["history"], "state": {"status": "error", "data": page()}},
        {"queryKey": ["history", 0, 50], "state": {"status": "success", "data": payload}},
    ]
    data = {
        "route": route, "loaderData": [json.dumps({"steamid": account})],
        "renderContext": {"queryData": json.dumps({"queries": queries})},
    }
    return '<script type="application/json" id="valve-ssr-data">' + json.dumps(data) + "</script>"


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.client = SteamClient(AppConfig(steam_id="test-account"))
        self.client.request_json = mock.Mock()
        self.client.request_text = mock.Mock()

    def test_query_and_ssr_schema(self):
        row = sale()
        row["listing"]["asset"].update(unowned_id="102", original_id="103")
        other = dict(sale("104", "902", 1699999900), event_type=2)
        payload = page(row, other, total=80)
        extracted = self.client._extract_ssr_history_payload(ssr(payload))
        self.assertEqual(extracted, payload)
        for data in ({"data": payload}, extracted):
            aids, lids, by_aid, by_lid, oldest, total, more = self.client._parse_history_sale_events(data)
            self.assertEqual(aids, {"101", "102", "103"})
            self.assertEqual(lids, {"901"})
            self.assertEqual(by_aid["102"], by_lid["901"])
            self.assertEqual(by_aid["101"]["listing_id"], "901")
            self.assertEqual(by_lid["901"]["appid"], 730)
            self.assertAlmostEqual(by_aid["103"]["time_event_sec"], 1700000000.123)
            self.assertEqual(by_lid["901"]["received_amount"], 87)
            self.assertEqual(by_lid["901"]["market_hash_name"], "Test item")
            self.assertEqual((oldest, total, more), (1699999900, 80, True))

    def test_cursor_and_limits(self):
        request = self.client.request_json
        request.side_effect = [
            {"data": page(sale(), total=2)}, page(sale("102", "902", 1699999900), total=2),
        ]
        result = self.client.fetch_market_sale_history(page_size=1)
        self.assertTrue(result["complete"])
        self.assertEqual(result["source"], "query_my_history")
        self.assertEqual(result["events_scanned"], 2)
        self.assertEqual(result["sold_asset_ids"], {"101", "102"})
        for cursor, call in enumerate(request.call_args_list):
            url = urlsplit(call.args[0])
            self.assertEqual(url.path, "/market/actions")
            query = parse_qs(url.query)
            self.assertEqual(query["q"], ["QueryMyHistory"])
            self.assertEqual(json.loads(query["qp"][0]), [cursor, 1])
        for options in ({"max_pages": 1}, {"min_event_ts": 1700000001}):
            request.reset_mock()
            request.side_effect = [page(sale(), total=100)]
            partial = self.client.fetch_market_sale_history(**options)
            request.assert_called_once()
            self.assertTrue(partial["ok"])
            self.assertFalse(partial["complete"])
            self.assertEqual(partial["events_scanned"], 1)

    def test_429_fallback_then_independent_cooldowns(self):
        self.client.request_json.side_effect = RuntimeError("HTTP 429")
        self.client.request_text.side_effect = [ssr(page(sale(), total=51)), RuntimeError("HTTP 429")]
        result = self.client.fetch_market_sale_history(max_pages=1)
        self.assertTrue(result["ok"])
        self.assertFalse(result["rate_limited"])
        self.assertFalse(result["complete"])
        self.assertEqual(result["source"], "history_ssr")
        self.assertEqual(result["sold_listing_ids"], {"901"})
        self.assertEqual(self.client.request_text.call_args.args[0],
                         "https://steamcommunity.com/market/history")
        self.assertEqual(self.client.history_breaker_remaining_sec(), 0)
        for _ in range(2):
            limited = self.client.fetch_market_sale_history(force_probe=True)
            self.assertFalse(limited["ok"])
            self.assertTrue(limited["rate_limited"])
            self.assertFalse(limited["complete"])
            self.assertEqual(limited["events_scanned"], 0)
            self.assertEqual(limited["sold_asset_ids"], set())
            self.assertEqual(limited["meta_by_lid"], {})
        self.client.request_json.assert_called_once()
        self.assertEqual(self.client.request_text.call_count, 2)
        self.assertGreater(self.client.history_breaker_remaining_sec(), 0)
        self.assertEqual(self.client.listings_breaker_remaining_sec(), 0)
        self.assertTrue(self.client._listings_channel_open())
        self.assertTrue(self.client._history_channel_open())
        self.assertTrue(self.client._orderbook_channel_open())

    def test_expired_session_and_account_mismatch(self):
        for code in (401, 403):
            self.client.request_json.side_effect = RuntimeError(f"HTTP {code}")
            with self.assertRaisesRegex(RuntimeError, "401"):
                self.client.fetch_market_sale_history()
        self.client.request_text.assert_not_called()
        self.client.request_json.side_effect = RuntimeError("HTTP 429")
        for html in (ssr(page(sale()), account="different"), ssr(page(), account="0"),
                     ssr(page(), route="/login"), '<a href="/login">'):
            self.client.request_text.return_value = html
            with self.assertRaisesRegex(RuntimeError, "401"):
                self.client.fetch_market_sale_history()

    def test_ssr_requires_expected_account_when_id_empty(self):
        cfg = self.client.config
        cfg.steam_id = ""
        payload = page(sale())
        html = ssr(payload, account="12345")
        for sep in ("||", "%7C%7C", "%7c%7c"):
            cfg.steam_login_secure = "12345" + sep + "test"
            self.assertEqual(self.client._extract_ssr_history_payload(html), payload)
        for cookie in ("", "12345", "other||test", "67890%7C%7Ctest"):
            cfg.steam_login_secure = cookie
            with self.assertRaisesRegex(RuntimeError, "账号与当前配置不一致.*401.*已拒绝成交历史对账"):
                self.client._extract_ssr_history_payload(html)

    def test_invalid_payload_and_wrong_app_are_not_evidence(self):
        with self.assertRaisesRegex(RuntimeError, "401"):
            self.client._parse_history_sale_events({"data": {"eResult": 15}})
        with self.assertRaises(RuntimeError):
            self.client._parse_history_sale_events({"eResult": 1})
        mismatched = sale()
        mismatched["listing"]["asset"]["appid"] = 570
        self.client.request_json.return_value = page(mismatched, sale("0", ""))
        result = self.client.fetch_market_sale_history()
        self.assertEqual(result["sold_asset_ids"], set())
        self.assertEqual(result["sold_listing_ids"], set())

    def test_ssr_history_pagination_and_partial_429(self):
        self.client.request_json.side_effect = RuntimeError("HTTP 429")
        p1 = ssr(page(sale("101", "901", 1700000005000), total=120))
        p2 = ssr(page(sale("102", "902", 1700000003000), total=120))
        p3 = ssr(page(sale("103", "903", 1700000001000), total=120))
        self.client.request_text.side_effect = [p1, p2, p3]
        result = self.client.fetch_market_sale_history(max_pages=5, min_event_ts=1700000002)
        self.assertTrue(result["ok"])
        self.assertFalse(result["partial_rate_limited"])
        self.assertEqual(result["source"], "history_ssr")
        self.assertEqual(result["pages_scanned"], 3)
        self.assertEqual(result["events_scanned"], 3)
        self.assertEqual(result["sold_asset_ids"], {"101", "102", "103"})
        urls = [c.args[0] for c in self.client.request_text.call_args_list]
        self.assertEqual(urls, [
            "https://steamcommunity.com/market/history",
            "https://steamcommunity.com/market/history?p=2",
            "https://steamcommunity.com/market/history?p=3",
        ])

        # Duplicate page guard stops cleanly
        self.client._sale_history_breaker_until = 0.0
        self.client._sale_history_ssr_breaker_until = 0.0
        self.client.request_text.reset_mock()
        self.client.request_text.side_effect = [p1, p1]
        dup = self.client.fetch_market_sale_history(max_pages=5)
        self.assertTrue(dup["ok"])
        self.assertFalse(dup["complete"])
        self.assertEqual(dup["pages_scanned"], 1)
        self.assertEqual(self.client.request_text.call_count, 2)

        # Partial 429 on page 2 preserves page 1 events and trips SSR breaker
        self.client._sale_history_breaker_until = 0.0
        self.client._sale_history_ssr_breaker_until = 0.0
        self.client.request_text.reset_mock()
        self.client.request_text.side_effect = [p1, RuntimeError("HTTP 429")]
        partial = self.client.fetch_market_sale_history(max_pages=5)
        self.assertTrue(partial["ok"])
        self.assertFalse(partial["rate_limited"])
        self.assertTrue(partial["partial_rate_limited"])
        self.assertFalse(partial["complete"])
        self.assertEqual(partial["pages_scanned"], 1)
        self.assertEqual(partial["sold_asset_ids"], {"101"})
        self.assertGreater(self.client.history_breaker_remaining_sec(), 0)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ledger = ListedAssetLedger(str(Path(temp.name) / "listed.json"))
        for aid in ("101", "102", "103", "104"):
            self.ledger.mark_unverified(aid, "Test item", 90, 1.03, listing_id="L" + aid)
        self.ledger.mark_listed("201", "Test item", 90, 1.03)
        self.ledger.mark_pending("202", "Test item", 90, 1.03)
        self.ledger.mark_on_hold("203", "Test item", 90, 1.03)
        self.protected = {aid: dict(self.ledger.listed[aid]) for aid in ("201", "202", "203")}

    def test_exact_evidence_inventory_priority_and_persistence(self):
        ledger = self.ledger
        ledger.listed["101"]["listed_at"] = 120
        with mock.patch.object(ledger, "save", wraps=ledger.save) as save:
            stats = ledger.reconcile_unverified_with_sold_events(
                {"101", *self.protected}, {"L102", ""},
                sold_meta_by_aid={"101": {"time_event_sec": 123, "market_hash_name": "Test item"}},
                inventory_asset_ids={"104", "201"},
            )
            self.assertEqual(stats, {"checked": 4, "resolved_sold": 2,
                                     "returned_to_inventory": 1, "remaining_unverified": 1})
            self.assertEqual(ledger.listed["101"]["source"], "steam_history")
            self.assertEqual(ledger.listed["101"]["sold_at"], 123)
            self.assertEqual(ledger.listed["101"]["seller_cents"], 90)
            self.assertGreater(ledger.listed["102"]["last_verified_at"], 0)
            self.assertEqual(ledger.get_status("103"), "unverified")
            self.assertEqual(ledger.get_status("104"), "cancelled")
            ledger.reconcile_unverified_with_sold_events(set(), set())
            self.assertFalse(ledger.is_blocked("101"))
            self.assertEqual(ledger.get_blocked_asset_ids(), {"103", *self.protected})
            save.assert_called_once()
        restored = ListedAssetLedger(ledger.path)
        self.assertEqual(restored.get_status("101"), "sold")
        self.assertEqual(restored.get_status("102"), "sold")
        for aid, before in self.protected.items():
            self.assertEqual(restored.listed[aid], before)

    def test_conflicting_or_stale_sales_stay_blocked(self):
        ledger = self.ledger
        for aid in ("101", "102", "103", "104"):
            ledger.listed[aid]["listed_at"] = 1000
        before = {a: dict(ledger.listed[a]) for a in ("101", "102", "103")}
        stats = ledger.reconcile_unverified_with_sold_events(
            {"103"}, {"L101", "L102", "L104"},
            sold_meta_by_aid={"103": {"market_hash_name": "Other item"}},
            sold_meta_by_lid={"L101": {"listing_id": "other"},
                              "L102": {"time_event_sec": 879},
                              "L104": {"time_event_sec": 880}},
        )
        self.assertEqual(stats["remaining_unverified"], 3)
        for aid, entry in before.items():
            self.assertEqual(ledger.listed[aid], entry)
            self.assertTrue(ledger.is_blocked(aid))
        self.assertEqual(ledger.get_status("104"), "sold")

    def test_manual_requires_ids_even_with_name(self):
        with mock.patch.object(self.ledger, "save") as save:
            for ids in (None, [], set(), "101"):
                with self.assertRaisesRegex(ValueError, "必须指定至少一个待核对资产 ID"):
                    self.ledger.resolve_unverified(ids, market_hash_name="Test item")
            save.assert_not_called()

    def test_manual_selection_skip_and_clear(self):
        ledger = self.ledger
        actual = ledger.resolve_unverified(["101", "102", *self.protected], "Test item",
                                           inventory_asset_ids={"102"})
        self.assertEqual(actual, {"updated": 1, "skipped_in_inventory": 1, "remaining_unverified": 3})
        self.assertEqual(ledger.get_status("101"), "sold")
        self.assertEqual(ledger.listed["101"]["source"], "manual_confirmed")
        self.assertEqual(ledger.get_status("102"), "unverified")
        with mock.patch.object(ledger, "save") as save:
            with self.assertRaises(ValueError):
                ledger.resolve_unverified(["102"], resolution="listed")
            save.assert_not_called()
        stats = ledger.resolve_unverified({"102", "103", "104"}, resolution="cancelled",
                                          inventory_asset_ids={"102"})
        self.assertEqual(stats["updated"], 2)
        self.assertEqual(ledger.get_status("103"), "cancelled")
        self.assertEqual(ledger.listed["103"]["source"], "manual_cleared")
        self.assertEqual(ledger.resolve_unverified(["102"])["updated"], 1)
        for aid, before in self.protected.items():
            self.assertEqual(ledger.listed[aid], before)

    def test_mark_sold_is_terminal_and_unblocked(self):
        self.ledger.mark_sold("101")
        self.assertEqual(self.ledger.get_status("101"), "sold")
        self.assertFalse(self.ledger.is_blocked("101"))
        for aid, before in self.protected.items():
            self.ledger.mark_sold(aid)
            self.assertEqual(self.ledger.listed[aid], before)

    def test_pending_listing_id_change_reconciles_by_asset_id(self):
        ledger = self.ledger
        ledger.listed["101"]["listing_id"] = "L_pending_old"
        ledger.listed["101"]["listed_at"] = 1000
        stats = ledger.reconcile_unverified_with_sold_events(
            {"101"}, {"L_sold_new"},
            sold_meta_by_aid={"101": {
                "listing_id": "L_sold_new",
                "market_hash_name": "Test item",
                "time_event_sec": 1500,
            }},
        )
        self.assertEqual(stats["resolved_sold"], 1)
        self.assertEqual(ledger.get_status("101"), "sold")
        self.assertEqual(ledger.listed["101"]["listing_id"], "L_sold_new")
        self.assertEqual(ledger.listed["101"]["sold_at"], 1500)
        self.assertFalse(ledger.is_blocked("101"))


class DesktopTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        cfg = AppConfig(
            steam_id="test-account", steam_login_secure="test-only", session_id="test-only",
            listed_assets_file=str(root / "listed.json"), inventory_cache_file=str(root / "cache.json"),
            purchase_ledger_file=str(root / "orders.json"), exclusion_file=str(root / "prefs.json"),
        )
        self.backend = AppleDesktopBackend(cfg)
        self.backend.client.request_json = mock.Mock(return_value={"data": page(sale())})
        self.backend.client.request_text = mock.Mock(side_effect=AssertionError("unexpected SSR"))
        self.ledger = self.backend.listed_ledger

    def prepare_refresh(self, *unverified):
        for aid in unverified:
            self.ledger.mark_unverified(aid, "Test item", 90, 1.03)
            self.ledger.listed[aid]["listed_at"] = 1700000000
        client = self.backend.client
        client.fetch_my_active_listings = mock.Mock(return_value=[])
        client.fetch_market_sale_history = mock.Mock(wraps=client.fetch_market_sale_history)
        return client

    def refresh(self):
        return self.backend.sync_my_active_listings(fetch_market_metrics=False, force_probe=True)

    def test_refresh_resolves_recent_sale_with_one_page_and_recounts(self):
        client = self.prepare_refresh("101", "102")
        client.request_json.return_value = page(sale(), total=100)
        rebuild = self.backend._rebuild_my_listing_valuations_from_sources
        with mock.patch.object(self.backend, "_rebuild_my_listing_valuations_from_sources",
                               wraps=rebuild) as calls:
            result = self.refresh()
        self.assertEqual(calls.call_args_list, [mock.call(fetch_market_metrics=False)] * 2)
        client.fetch_market_sale_history.assert_called_once()
        self.assertEqual(client.fetch_market_sale_history.call_args.kwargs["max_pages"], 1)
        client.request_json.assert_called_once()
        client.request_text.assert_not_called()
        self.assertTrue(result["ok"])
        self.assertEqual(result["autoHistoryResolvedSold"], 1)
        self.assertEqual(result["autoHistoryReturned"], 0)
        self.assertEqual(result["unverifiedListings"], 1)
        self.assertEqual(result["totalListings"], 1)
        self.assertIn("已自动核销 1 件已售出", result["message"])
        self.assertEqual(self.backend.listing_sync_state["phaseText"], result["message"])
        self.assertEqual(self.ledger.get_status("101"), "sold")
        self.assertTrue(self.ledger.is_blocked("102"))

    def test_refresh_rechecks_inventory_before_applying_history(self):
        self.prepare_refresh("101", "102")
        self.backend.data_source = "real"
        self.backend._last_real_inventory_synced_at = 1700000100.0
        with mock.patch.object(self.backend, "_current_inventory_asset_ids",
                               side_effect=[set(), {"102"}]):
            result = self.refresh()
        self.assertEqual(result["autoHistoryReturned"], 1)
        self.assertIn("退回背包 1 件", result["message"])
        self.assertEqual((result["totalListings"], result["itemCount"]), (0, 0))
        self.assertEqual(self.ledger.get_status("102"), "cancelled")
        self.assertFalse(self.backend.my_listing_valuations)

    def test_refresh_without_unverified_skips_history(self):
        client = self.prepare_refresh()
        result = self.refresh()
        self.assertEqual((result["autoHistoryResolvedSold"], result["autoHistoryReturned"]), (0, 0))
        client.fetch_market_sale_history.assert_not_called()

    def test_refresh_cooldown_and_manual_verification(self):
        client = self.prepare_refresh("102")
        with mock.patch("src.apple_server.time.time", return_value=1700001000) as now:
            self.refresh()
            now.return_value += 299
            self.refresh()
            client.fetch_market_sale_history.assert_called_once()
            self.assertTrue(self.backend.verify_unverified_listings()["ok"])
            self.assertEqual(client.fetch_market_sale_history.call_args.kwargs["max_pages"], 5)
            now.return_value += 299
            self.refresh()
            self.assertEqual(client.fetch_market_sale_history.call_count, 2)
            now.return_value += 1
            self.refresh()
            self.assertEqual(client.fetch_market_sale_history.call_count, 3)

    def test_refresh_history_errors_preserve_live_snapshot_and_cool_down(self):
        client = self.prepare_refresh("101")
        active = ActiveListing("902", "102", "Active item", 1.03)
        client.fetch_my_active_listings.return_value = [active]
        before = dict(self.ledger.listed["101"])
        for failure in (RuntimeError("timeout"), {"ok": False, "rate_limited": True},
                        {"ok": True, "rate_limited": True, "sold_asset_ids": {"101"},
                         "sold_listing_ids": set()}):
            with self.subTest(failure=failure):
                self.backend._last_auto_history_verify_at = 0
                fetch = client.fetch_market_sale_history
                fetch.reset_mock()
                fetch.side_effect = [failure]
                for _ in range(2):
                    result = self.refresh()
                    self.assertTrue(result["ok"])
                    self.assertFalse(result["rateLimited"])
                    self.assertEqual(result["autoHistoryResolvedSold"], 0)
                    self.assertEqual(self.backend.listing_sync_state["state"], "ready")
                    self.assertEqual(self.backend.active_market_listings, [active])
                    self.assertEqual(self.ledger.listed["101"], before)
                fetch.assert_called_once()

    def test_auto_history_429_no_fallback_then_ssr_only_then_both_closed(self):
        client = self.prepare_refresh("101")
        client.request_json.side_effect = RuntimeError("HTTP 429")
        client.request_text.side_effect = RuntimeError("HTTP 429")
        with mock.patch("src.apple_server.time.time", return_value=1700001000) as now:
            self.backend.config.history_breaker_cooldown_sec = 900
            self.assertTrue(self.refresh()["ok"])
            client.request_json.assert_called_once()
            client.request_text.assert_not_called()
            self.assertFalse(client._sale_history_channel_open())
            self.assertTrue(client._sale_history_channel_open(ssr=True))
            now.return_value += 300
            self.refresh()
            client.request_text.assert_called_once()
            now.return_value += 300
            self.refresh()
            self.assertEqual(client.fetch_market_sale_history.call_count, 2)
            self.assertEqual(self.ledger.get_status("101"), "unverified")

    def test_auto_history_transport_never_retries_or_refreshes_session(self):
        client = self.prepare_refresh("101")
        del client.request_json, client.request_text
        self.backend.config.read_max_retries = 3
        with mock.patch.object(client, "_build_opener") as build, \
                mock.patch.object(self.backend, "try_sync_cookies_from_cdp") as refresh:
            opener = build.return_value
            opener.open.side_effect = RuntimeError("401")
            self.assertTrue(self.refresh()["ok"])
            opener.open.assert_called_once()
            refresh.assert_not_called()
            self.assertTrue(self.ledger.is_blocked("101"))

    def test_listing_failure_or_partial_skips_history(self):
        client = self.prepare_refresh("101")
        for error in (RuntimeError("HTTP 429"), RuntimeError("timeout"), None):
            with self.subTest(error=error):
                client.fetch_my_active_listings.side_effect = error
                client.last_listings_fetch_complete = False
                self.refresh()
                client.fetch_market_sale_history.assert_not_called()
                self.assertEqual(self.backend._last_auto_history_verify_at, 0)
                self.assertTrue(self.ledger.is_blocked("101"))

    def test_listing_429_recovered_by_ssr_skips_history_this_refresh(self):
        client = self.prepare_refresh("101")
        del client.fetch_my_active_listings
        client.request_json.side_effect = RuntimeError("HTTP 429")
        client.request_text.side_effect = None
        payloads = {category: page() for category in ("active", "pendingconfirmation", "onhold")}
        with mock.patch.object(client, "_extract_ssr_listings_payloads", return_value=payloads):
            result = self.refresh()
        self.assertTrue(result["ok"])
        self.assertFalse(result["rateLimited"])
        self.assertTrue(client.last_listings_fetch_complete)
        client.request_text.assert_called_once()
        client.fetch_market_sale_history.assert_not_called()
        self.assertTrue(self.ledger.is_blocked("101"))

    def test_listing_401_recovered_by_cdp_skips_history_this_refresh(self):
        client = self.prepare_refresh("101")
        client.fetch_my_active_listings.side_effect = [RuntimeError("HTTP 401"), []]
        with mock.patch.object(self.backend, "try_sync_cookies_from_cdp", return_value=True) as sync_cdp:
            result = self.refresh()
        self.assertTrue(result["ok"])
        sync_cdp.assert_called_once_with(allow_refresh=True)
        client.fetch_market_sale_history.assert_not_called()
        self.assertTrue(self.ledger.is_blocked("101"))

    def test_inventory_background_sync_verifies_newly_unverified(self):
        client = self.prepare_refresh()
        self.ledger.mark_pending("101", "Test item", 90, 1.03)
        self.ledger.listed["101"]["listed_at"] = 1700000000
        self.backend._start_background_listing_sync()
        self.backend._listing_sync_thread.join(3)
        self.assertEqual(self.backend.listing_sync_state["state"], "ready")
        client.fetch_market_sale_history.assert_called_once()
        self.assertEqual(self.ledger.get_status("101"), "sold")

    def test_raised_verification_still_starts_cooldown(self):
        self.prepare_refresh("101")
        with mock.patch.object(self.backend, "verify_unverified_listings",
                               side_effect=RuntimeError("history unavailable")) as verify:
            self.assertTrue(self.refresh()["ok"])
            self.assertTrue(self.refresh()["ok"])
            verify.assert_called_once_with(max_pages=1, _from_auto_sync=True)
        self.assertTrue(self.ledger.is_blocked("101"))

    def test_no_cookie_no_targets_rate_limit_and_retry(self):
        self.assertEqual(self.backend.verify_unverified_listings()["checked"], 0)
        self.ledger.mark_unverified("101", "Test item", 90, 1.03)
        self.ledger.listed["101"]["listed_at"] = 1700000000
        with mock.patch.object(self.backend.config, "steam_login_secure", ""):
            self.assertFalse(self.backend.verify_unverified_listings()["ok"])
        self.backend.client.request_json.assert_not_called()
        limited = {"ok": False, "rate_limited": True, "error": "HTTP 429"}
        with mock.patch.object(self.backend.client, "fetch_market_sale_history", side_effect=[
            RuntimeError("HTTP 401"), limited,
        ]) as fetch, mock.patch.object(self.backend, "try_sync_cookies_from_cdp", return_value=True) as refresh:
            result = self.backend.verify_unverified_listings()
            refresh.assert_called_once_with(allow_refresh=True)
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(fetch.call_args.kwargs["min_event_ts"], 1700000000 - 86400)
            self.assertTrue(result["rateLimited"])
            self.assertEqual(self.ledger.get_status("101"), "unverified")

    def test_history_errors_redact_urls(self):
        self.ledger.mark_unverified("101", "Test item", 90, 1.03)
        error = "failed (https://example.invalid/path?q=test) http://example.invalid/"
        with mock.patch.object(self.backend.client, "fetch_market_sale_history", side_effect=[
            RuntimeError(error), {"ok": False, "error": error},
        ]):
            for _ in range(2):
                result = self.backend.verify_unverified_listings()
                self.assertFalse(result["ok"])
                self.assertIn("failed ([Steam]) [Steam]", result["message"])
                self.assertNotIn("example.invalid", result["message"])

    def test_http_routes_and_ui(self):
        for aid in ("101", "102", "103", "104"):
            self.ledger.mark_unverified(aid, "Test item", 90, 1.03)
            self.ledger.listed[aid]["listed_at"] = 1700000000
        server, port = create_apple_http_server(self.backend)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)

        def post(route, body, expected=200, csrf=True):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            headers = {"Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json"}
            if csrf:
                headers["X-CSRF-Token"] = server.csrf_token
            try:
                conn.request("POST", "/api/" + route, json.dumps(body), headers)
                response = conn.getresponse()
                self.assertEqual(response.status, expected)
                return json.loads(response.read())
            finally:
                conn.close()

        verify = "verify_unverified_listings"
        resolve = "resolve_unverified_listings"
        post(verify, {"maxPages": True}, 400)
        post(resolve, {"assetIds": ["101"]}, 403, csrf=False)
        error = {"ok": False, "error": "请指定具体的待核对资产 ID"}
        self.assertEqual(self.backend.resolve_unverified_listings([], "Test item"), error)
        for body in ({}, {"assetIds": []}, {"assetIds": "101"}, {"asset_ids": ["101"]},
                     {"hashName": "Test item"}, {"assetIds": [], "hashName": "Test item"}):
            self.assertEqual(post(resolve, body, 400), error)
        post(resolve, {"assetIds": ["101"], "resolution": "listed"}, 400)
        self.backend.data_source = "real"
        self.backend._last_real_inventory_synced_at = 1700000100.0
        with mock.patch.object(self.backend, "_current_inventory_asset_ids", return_value={"104"}):
            result = post(verify, {"maxPages": 2})
        self.assertTrue(result["ok"])
        self.assertEqual(result["checked"], 4)
        self.assertEqual(result["eventsScanned"], 1)
        self.assertEqual(result["resolvedSold"], 1)
        self.assertEqual(result["returnedToInventory"], 1)
        self.assertEqual(result["state"]["myUnverifiedTotal"], 2)
        tier = result["state"]["items"][0]["myListingTiers"][0]
        self.assertEqual(set(tier["assetIds"]), {"102", "103"})
        with mock.patch.object(self.backend, "_current_inventory_asset_ids", return_value={"103"}):
            result = post(resolve, {"assetIds": tier["assetIds"], "resolution": "sold"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["updated"], 1)
        self.assertEqual(result["skippedInInventory"], 1)
        self.assertEqual(result["state"]["myUnverifiedTotal"], 1)
        self.assertEqual(self.ledger.get_status("102"), "sold")
        self.assertEqual(self.ledger.get_status("103"), "unverified")
        html = (Path(__file__).resolve().parents[1] / "ui/apple_stocks_ui.html").read_text(encoding="utf-8")
        for marker in ("btnVerifyUnverifiedHistory", "btn-tier-resolve-sold", "window.confirm(",
                       "🔎 深度核销历史（共 ${unverifiedTotal} 件待核对）", "冷却 5 分钟",
                       "Array.isArray(t.assetIds) && t.assetIds.length > 0",
                       "runUnverifiedAction(t.assetIds, item.hashName)",
                       "/api/" + verify, "/api/" + resolve):
            self.assertIn(marker, html)

    def test_manual_multi_page_ssr_and_partial_429_message(self):
        self.ledger.mark_unverified("101", "Test item", 90, 1.03, listing_id="L_stale")
        self.ledger.listed["101"]["listed_at"] = 1699999000
        self.ledger.mark_unverified("102", "Test item", 90, 1.03, listing_id="L_stale_2")
        self.ledger.listed["102"]["listed_at"] = 1699999000
        self.backend.client.request_json.side_effect = RuntimeError("HTTP 429")
        self.backend.client.request_text.side_effect = [
            ssr(page(sale("101", "L_new_1", 1700000005000), total=100)),
            ssr(page(sale("102", "L_new_2", 1700000003000), total=100)),
        ]
        res = self.backend.verify_unverified_listings(max_pages=2)
        self.assertTrue(res["ok"])
        self.assertEqual(res["resolvedSold"], 2)
        self.assertEqual(res["remainingUnverified"], 0)
        self.assertEqual(res["pagesScanned"], 2)
        self.assertIn("2 页成交历史", res["message"])

        self.backend.client._sale_history_breaker_until = 0.0
        self.backend.client._sale_history_ssr_breaker_until = 0.0
        self.ledger.mark_unverified("103", "Test item", 90, 1.03)
        self.ledger.listed["103"]["listed_at"] = 1699999000
        self.backend.client.request_text.side_effect = [
            ssr(page(sale("103", "L_new_3", 1700000005000), total=100)),
            RuntimeError("HTTP 429"),
        ]
        partial = self.backend.verify_unverified_listings(max_pages=2)
        self.assertTrue(partial["ok"])
        self.assertTrue(partial["partialRateLimited"])
        self.assertEqual(partial["resolvedSold"], 1)
        self.assertIn("已先核销已拉取部分", partial["message"])


if __name__ == "__main__":
    unittest.main()
