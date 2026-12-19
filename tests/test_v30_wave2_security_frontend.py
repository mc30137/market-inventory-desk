#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Wave 2 Zero-Tech-Debt Regression Suite (P0-6..P0-10, P1-12..P1-18, P2-6..P2-7)."""

from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

from src import apple_server, cdp_auto_auth
from src.models import AppConfig


def _read_text(rel_path: str) -> str:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, rel_path), "r", encoding="utf-8") as f:
        return f.read()


class _ServerTestMixin:
    def _start_test_server(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        cfg = AppConfig()
        cfg.config_file = os.path.join(self._tmpdir.name, "config.json")
        cfg.exclusion_file = os.path.join(self._tmpdir.name, "excluded.json")
        cfg.inventory_cache_file = os.path.join(self._tmpdir.name, "inv_cache.json")
        cfg.purchase_ledger_file = os.path.join(self._tmpdir.name, "ledger.json")
        cfg.listed_ledger_file = os.path.join(self._tmpdir.name, "listed.json")
        self.backend = apple_server.AppleDesktopBackend(cfg)
        self.server, self.port = apple_server.create_apple_http_server(self.backend, host="127.0.0.1", port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def _stop_test_server(self):
        try:
            self.server.shutdown()
            self.server.server_close()
        finally:
            self._tmpdir.cleanup()


class TestWave2HttpSecurityAndCsp(unittest.TestCase, _ServerTestMixin):
    def setUp(self):
        self._start_test_server()

    def tearDown(self):
        self._stop_test_server()

    def test_p06_index_csp_nonce_and_private_csrf_closure(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=5) as r1:
            csp1 = r1.headers.get("Content-Security-Policy", "")
            html1 = r1.read().decode("utf-8")
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=5) as r2:
            csp2 = r2.headers.get("Content-Security-Policy", "")

        m1 = re.search(r"script-src[^;]*'nonce-([^']+)'", csp1)
        m2 = re.search(r"script-src[^;]*'nonce-([^']+)'", csp2)
        self.assertIsNotNone(m1)
        self.assertIsNotNone(m2)
        self.assertNotEqual(m1.group(1), m2.group(1))
        self.assertIn("connect-src 'self'", csp1)
        self.assertIn("worker-src blob:", csp1)
        self.assertNotIn("'unsafe-inline'", csp1.split("script-src", 1)[1].split(";", 1)[0])
        self.assertNotIn("window.__SAF_CSRF_TOKEN__", html1)

    def test_p010_strict_host_and_unconditional_csrf(self):
        bad_hosts = [
            f"evil@127.0.0.1:{self.port}",
            "127.0.0.1",
            f"127.0.0.1:{self.port + 1}",
            f"evil.example:{self.port}",
            f"127.0.0.1:{self.port} bad",
        ]
        for h in bad_hosts:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
            try:
                conn.putrequest("GET", "/api/state", skip_host=True)
                conn.putheader("Host", h)
                conn.endheaders()
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 403, f"Expected 403 for Host={h!r}")
            finally:
                conn.close()

        # Missing Host header -> 403
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            conn.putrequest("GET", "/api/state", skip_host=True)
            conn.endheaders()
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 403)
        finally:
            conn.close()

        # POST without browser headers and without X-CSRF-Token -> 403
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/save_config",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 403)

        # POST with valid X-CSRF-Token -> 200
        req_ok = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/save_config",
            data=b"{}",
            headers={
                "Content-Type": "application/json",
                "X-CSRF-Token": self.server.csrf_token,
            },
            method="POST",
        )
        with urllib.request.urlopen(req_ok, timeout=5) as resp:
            self.assertEqual(resp.status, 200)

    def test_p112_and_p117_secret_preservation_and_smart_parse(self):
        self.backend.config.buff_session = "buff_secret_1"
        self.backend.config.steamdt_api_key = "dt_key_1"
        self.backend.config.csqaq_api_token = "csqaq_tok_1"
        self.backend.config.proxy_url = "http://127.0.0.1:7890"

        # Empty strings must NOT clear the 3 secrets, but proxy_url may clear
        self.backend.save_config_dict({
            "buff_session": "",
            "steamdt_api_key": "",
            "csqaq_api_token": "",
            "proxy_url": "",
        })
        self.assertEqual(self.backend.config.buff_session, "buff_secret_1")
        self.assertEqual(self.backend.config.steamdt_api_key, "dt_key_1")
        self.assertEqual(self.backend.config.csqaq_api_token, "csqaq_tok_1")
        self.assertEqual(self.backend.config.proxy_url, "")

        # Explicit clear flag clears only the targeted secret
        self.backend.save_config_dict({"clear_buff_session": True})
        self.assertEqual(self.backend.config.buff_session, "")
        self.assertEqual(self.backend.config.steamdt_api_key, "dt_key_1")

        # P1-17: smart_parse_cookie_input result must not be overwritten by raw multi-cookie input
        raw_paste = "steamLoginSecure=76561198000000001%7C%7Cjwt_abc; sessionid=deadbeef1234567890abcdef"
        self.backend.save_config_dict({"steam_login_secure": raw_paste})
        self.assertEqual(self.backend.config.steam_login_secure, "76561198000000001%7C%7Cjwt_abc")
        self.assertEqual(self.backend.config.steam_id, "76561198000000001")

    def test_p26_monotonic_data_revision(self):
        s1 = self.backend.get_state_payload()
        rev1 = s1["dataRevision"]
        self.assertRegex(rev1, r"^\d+:[0-9a-f]{16}$")
        seq1 = int(rev1.split(":", 1)[0])

        self.backend.save_config_dict({"strategy": "T14"})
        s2 = self.backend.get_state_payload()
        rev2 = s2["dataRevision"]
        seq2 = int(rev2.split(":", 1)[0])
        self.assertGreater(seq2, seq1)


class TestWave2CdpAndSessionGuards(unittest.TestCase):
    def test_p09_domain_matches_and_autofill_origin_guard(self):
        self.assertTrue(cdp_auto_auth._domain_matches(".steamcommunity.com", "steamcommunity.com"))
        self.assertTrue(cdp_auto_auth._domain_matches("steamcommunity.com", "steamcommunity.com"))
        self.assertFalse(cdp_auto_auth._domain_matches("steamcommunity.com.evil.tld", "steamcommunity.com"))
        self.assertFalse(cdp_auto_auth._domain_matches("evil-steamcommunity.com", "steamcommunity.com"))
        self.assertFalse(cdp_auto_auth._domain_matches("buff.163.com.evil.tld", "buff.163.com"))

        js = cdp_auto_auth.build_steam_autofill_js("alice", "s3cr3t", "12345")
        self.assertIn('proto !== "https:"', js)
        self.assertIn("UNSAFE_ORIGIN", js)
        guard_only = cdp_auto_auth.build_steam_autofill_js("", "", "12345")
        self.assertNotIn("s3cr3t", guard_only)

    def test_p08_p116_p117_cdp_account_switch_and_force_extract(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = AppConfig()
            cfg.config_file = os.path.join(tmpdir, "config.json")
            cfg.exclusion_file = os.path.join(tmpdir, "excluded.json")
            cfg.inventory_cache_file = os.path.join(tmpdir, "inv_cache.json")
            cfg.purchase_ledger_file = os.path.join(tmpdir, "ledger.json")
            cfg.listed_ledger_file = os.path.join(tmpdir, "listed.json")
            cfg.steam_id = "76561198000000001"
            cfg.steam_login_secure = "76561198000000001||tokA"
            cfg.remember_login = True
            backend = apple_server.AppleDesktopBackend(cfg)
            backend.valuations = [object()]
            backend.data_source = "real"

            foreign_cookies = {
                "steam_id": "76561198000000002",
                "steam_login_secure": "76561198000000002||tokB",
                "session_id": "sessB",
                "buff_session": "",
                "buff_device_id": "",
                "has_steam_refresh": "",
            }
            with mock.patch("src.apple_server.extract_cookies_from_cdp", return_value=foreign_cookies):
                # Default: must block foreign account overwrite
                self.assertFalse(backend.try_sync_cookies_from_cdp(allow_refresh=False))
                self.assertEqual(backend.config.steam_id, "76561198000000001")
                self.assertEqual(len(backend.valuations), 1)

                # Explicit switch: must update account AND clear runtime state
                self.assertTrue(
                    backend.try_sync_cookies_from_cdp(
                        allow_refresh=False,
                        allow_account_switch=True,
                        force_extract=True,
                    )
                )
                self.assertEqual(backend.config.steam_id, "76561198000000002")
                self.assertEqual(backend.valuations, [])
                self.assertEqual(backend.data_source, "empty")

            # P1-16: remember_login=False + force_extract=True extracts to memory without writing secrets to disk
            backend.config.remember_login = False
            same_cookies = dict(foreign_cookies, steam_login_secure="76561198000000002||tokB2")
            with mock.patch("src.apple_server.extract_cookies_from_cdp", return_value=same_cookies):
                self.assertFalse(backend.try_sync_cookies_from_cdp(force_extract=False))
                self.assertTrue(backend.try_sync_cookies_from_cdp(force_extract=True))
                self.assertEqual(backend.config.steam_login_secure, "76561198000000002||tokB2")

    def test_p08_clear_account_runtime_state_resets_dicts_and_valuations(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = AppConfig()
            cfg.config_file = os.path.join(tmpdir, "config.json")
            cfg.exclusion_file = os.path.join(tmpdir, "excluded.json")
            cfg.inventory_cache_file = os.path.join(tmpdir, "inv_cache.json")
            cfg.purchase_ledger_file = os.path.join(tmpdir, "ledger.json")
            cfg.listed_assets_file = os.path.join(tmpdir, "listed_assets.json")
            cfg.listed_ledger_file = os.path.join(tmpdir, "listed.json")
            cfg.steam_id = "76561198000000001"
            cfg.steam_login_secure = "76561198000000001||tokA"
            cfg.remember_login = True
            backend = apple_server.AppleDesktopBackend(cfg)

            def seed_stale_account_state():
                backend.market_watch_valuations = {"stale_watch": object()}
                backend.my_listing_valuations = {"stale_listing": object()}
                backend._last_real_inventory_synced_at = 1700000000.0

            # Explicit logout must reset dict caches and expose an empty payload.
            seed_stale_account_state()
            ok, _msg = backend.clear_login_session()
            self.assertTrue(ok)
            self.assertIsInstance(backend.market_watch_valuations, dict)
            self.assertEqual(backend.market_watch_valuations, {})
            self.assertEqual(backend.my_listing_valuations, {})
            self.assertEqual(backend._last_real_inventory_synced_at, 0.0)
            payload = backend.get_state_payload()
            self.assertEqual(payload["items"], [])

            # Account switch must apply the same reset before the new account loads.
            cfg.steam_id = "76561198000000001"
            cfg.steam_login_secure = "76561198000000001||tokA"
            seed_stale_account_state()
            foreign_cookies = {
                "steam_id": "76561198000000002",
                "steam_login_secure": "76561198000000002||tokB",
                "session_id": "sessB",
                "buff_session": "",
                "buff_device_id": "",
                "has_steam_refresh": "",
            }
            with mock.patch("src.apple_server.extract_cookies_from_cdp", return_value=foreign_cookies):
                self.assertTrue(
                    backend.try_sync_cookies_from_cdp(
                        allow_refresh=False,
                        allow_account_switch=True,
                        force_extract=True,
                    )
                )
            self.assertEqual(backend.config.steam_id, "76561198000000002")
            self.assertIsInstance(backend.market_watch_valuations, dict)
            self.assertEqual(backend.market_watch_valuations, {})
            self.assertEqual(backend.my_listing_valuations, {})
            self.assertEqual(backend._last_real_inventory_synced_at, 0.0)
            payload2 = backend.get_state_payload()
            self.assertEqual(payload2["items"], [])

    def test_p118_watchdog_sleep_resume_grace(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = AppConfig()
            cfg.config_file = os.path.join(tmpdir, "config.json")
            cfg.exclusion_file = os.path.join(tmpdir, "excluded.json")
            cfg.inventory_cache_file = os.path.join(tmpdir, "inv_cache.json")
            cfg.purchase_ledger_file = os.path.join(tmpdir, "ledger.json")
            cfg.listed_ledger_file = os.path.join(tmpdir, "listed.json")
            backend = apple_server.AppleDesktopBackend(cfg)

            # Simulate monotonic clock jumping +120s (OS sleep), then heartbeat resumes, then window closes
            clock_vals = iter([100.0, 100.0, 100.1, 220.1, 220.5, 221.0, 223.5])
            cur = [100.0]

            def fake_monotonic():
                try:
                    cur[0] = next(clock_vals)
                except StopIteration:
                    cur[0] += 1.0
                return cur[0]

            def fake_sleep(_dt):
                if cur[0] >= 220.5 and backend.close_requested_ts is None:
                    backend.touch_heartbeat()
                    backend.mark_window_closed()

            with mock.patch("src.apple_server.time.monotonic", side_effect=fake_monotonic), \
                 mock.patch("src.apple_server.time.sleep", side_effect=fake_sleep):
                backend.touch_heartbeat()
                apple_server.wait_for_window_lifecycle(
                    backend,
                    startup_grace_sec=45.0,
                    heartbeat_timeout_sec=45.0,
                    close_grace_sec=2.0,
                    poll_interval_sec=0.25,
                    sleep_resume_grace_sec=25.0,
                )
            self.assertIsNotNone(backend.close_requested_ts)


class TestWave2FrontendStaticContracts(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node is required for detail rendering")
    def test_detail_strategy_price_without_sellable_batches(self):
        html = _read_text("ui/apple_stocks_ui.html")
        names = ("getFeeParams sellerToBuyerCents buyerYuanToSeller currentBatchKey "
                 "buildPyramidBatches buildPyramidBatchesLocal getCooldownForecast "
                 "getItemValuationSummary renderDetailPanel renderMarketOrderTiersAndLegend").split()
        script = "\n".join(re.search(r"^    function " + name + r"\(.*?^    }", html,
                                     re.M | re.S).group() for name in names)
        script += """
        const assert = require('node:assert/strict');
        const state = {}, elements = {};
        const document = {
          createElement() { return {appendChild(){}, classList:{add(){},remove(){}}}; },
          getElementById(id) {
            if (id === 'marketOrderTiersGrid') return null;
            return elements[id] ||= this.createElement();
          }
        };
        const escapeHtml = String, formatVolume = String, formatBestBid = String,
              formatQuoteFreshness = String, renderMyActiveListingsCard = () => {},
              drawAppleStocksChart = () => {}, getSelectedItem = () => selected;
        let selected;
        function check(strategy, extra, price) {
          state.strategy = strategy;
          selected = {quantity:10, sellableQuantity:0, batches:[], unitBuyCost:9.84,
                      ask1:13.86, t1Buyer:13.99, t14Buyer:14.50, deadlineBuyer:13.77,
                      vwap7d:14, p85_14d:14, slope7dPct:0, r2:0, ...extra};
          renderDetailPanel();
          const v = getItemValuationSummary(selected);
          assert.equal(v.sellableQty, selected.sellableQuantity);
          assert.equal(v.totalNet, selected.sellableQuantity ? 12 : 0);
          assert.equal(elements.detailBuyerPrice.textContent, price);
          if (!extra.excludedSelfUse) assert.ok(elements.legendRecSellPill.textContent.includes(price));
          assert.ok(elements.legendAsk1Text.textContent.includes('¥13.86'));
        }
        for (const key of ['myPendingCount','myActiveListedCount','myOnHoldCount','myUnverifiedCount']) {
          check('T1', {[key]:10}, '¥13.99');
          assert.equal(elements.detailRatioPill.textContent, 'T+1 8.08 折');
          assert.equal(elements.legendRecSellPill.textContent, 'T+1建议卖价 ¥13.99 (税后 ¥12.18 · 8.08折)');
          check('T14', {[key]:10}, '¥14.50');
          check('DEADLINE', {[key]:10}, '¥13.77');
        }
        check('T1', {myPendingCount:10, overrideBuyer:15}, '¥15.00');
        check('T1', {cooldownQuantity:10}, '¥13.99');
        check('T1', {isMarketWatch:true}, '¥13.99');
        check('T1', {excludedSelfUse:true}, '参考 ¥13.99');
        check('T1', {belowReservation:true}, '¥13.99');
        assert.equal(elements.detailRatioPill.textContent, '低于底价');
        const batch = {count:1, buyerYuan:13.80, sellerYuan:12};
        check('T1', {sellableQuantity:1, batches:[batch]}, '¥13.80');
        check('T1', {t1Buyer:0, batchesMatrix:{T1_flat:[batch]}}, '¥13.80');
        check('T1', {t1Buyer:0}, '¥13.86');
        """
        subprocess.run(["node", "-"], input=script.encode(), check=True, timeout=10)

    def test_frontend_xss_tiers_chart_and_batch_contracts(self):
        html = _read_text(os.path.join("ui", "apple_stocks_ui.html"))
        server_py = _read_text(os.path.join("src", "apple_server.py"))

        # P0-6
        self.assertIn("function escapeHtml(", html)
        self.assertIn("escapeHtml(item.cnName)", html)
        self.assertIn("escapeHtml(entry.cnName)", html)
        self.assertIn("escapeHtml(entry.hashName)", html)
        self.assertIn("escapeHtml(item.haltReason)", html)
        self.assertIn("escapeHtml(suffix)", html)
        # P0-6 dlTag: deadlineReason and deadlineDate must both be escaped before entering innerHTML
        self.assertIn('title="${escapeHtml(item.deadlineReason || "")}"', html)
        self.assertIn('escapeHtml(String(item.deadlineDate || "").slice(5))', html)

        # P0-7
        self.assertNotIn("(i + 1) * 12", html)
        self.assertNotIn("item.ask1 * 0.015", html)
        self.assertIn("实时五档深度暂不可用", html)

        # P1-13
        self.assertIn("function postJson(", html)
        self.assertIn("if (window.__safDesktopBridge) return;", html)
        # P1-13 btnPatrolToggle must roll back on persist failure instead of optimistic toast
        patrol_idx = html.index('document.getElementById("btnPatrolToggle")')
        patrol_snippet = html[patrol_idx:patrol_idx + 700]
        self.assertIn("const prevVal = state.patrolEnabled;", patrol_snippet)
        self.assertIn("persistConfigPatch(", patrol_snippet)
        self.assertIn("state.patrolEnabled = prevVal;", patrol_snippet)
        self.assertIn("syncStrategyControlsUI();", patrol_snippet)
        self.assertNotIn("persistConfigPatch({patrol_enabled: state.patrolEnabled});", html)

        # P1-14
        self.assertIn("Number.isFinite(p.price) && p.price > 0", html)
        self.assertIn("Array.isArray(item.history)", html)
        self.assertIn("Math.max(40,", html)

        # P2-6 & P2-7
        self.assertIn("_statePollInFlight", server_py)
        self.assertIn("_workerHeartbeatActive", server_py)
        self.assertNotIn("hbWorker.onmessage = function() { sendHeartbeat(); };", server_py)
        self.assertIn("MAX_BATCH_POLL_FAILURES", html)


if __name__ == "__main__":
    unittest.main()
