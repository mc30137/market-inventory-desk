#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for v1.4 Zero-Manual-Cookie CDP Automated Login & Startup Auto-Pull."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch

from src.apple_server import AppleDesktopBackend
from src.cdp_auto_auth import (
    build_steam_autofill_js,
    extract_cookies_from_cdp,
    find_free_cdp_port,
)
from src.models import AppConfig


class TestCdpAutoAuth(unittest.TestCase):
    def test_find_free_cdp_port(self) -> None:
        port = find_free_cdp_port(28474)
        self.assertGreater(port, 1024)

    def test_build_steam_autofill_js_contains_credentials_and_openid(self) -> None:
        js = build_steam_autofill_js("my_steam_user", "s3cr3t_pass!", "8K9X2")
        self.assertIn("my_steam_user", js)
        self.assertIn("s3cr3t_pass!", js)
        self.assertIn("8K9X2", js)
        self.assertIn("#imageLogin", js)
        self.assertIn("OPENID_CLICKED", js)

    def test_extract_cookies_from_cdp_parses_steam_and_buff(self) -> None:
        fake_targets = [
            {
                "id": "tab-1",
                "type": "page",
                "url": "https://steamcommunity.com/my/inventory/",
                "webSocketDebuggerUrl": "ws://127.0.0.1:28474/devtools/page/tab-1",
            }
        ]
        fake_cookies = {
            "cookies": [
                {
                    "name": "steamLoginSecure",
                    "value": "76561198012345678%7C%7CeyAidG9rZW4iOiAiYWJjIiB9",
                    "domain": "steamcommunity.com",
                },
                {
                    "name": "sessionid",
                    "value": "a1b2c3d4e5f60718293a4b5c",
                    "domain": "steamcommunity.com",
                },
                {
                    "name": "session",
                    "value": "1-buff_auto_captured_session_xyz",
                    "domain": ".buff.163.com",
                },
                {
                    "name": "Device-Id",
                    "value": "dev123456",
                    "domain": ".buff.163.com",
                },
            ]
        }

        class FakeWs:
            def __init__(self, ws_url: str, timeout: float = 3.0) -> None:
                self.ws_url = ws_url

            def call_method(self, method: str, params=None, call_id: int = 1):
                if method == "Network.getAllCookies":
                    return fake_cookies
                return {}

            def close(self) -> None:
                pass

        with patch("src.cdp_auto_auth.list_cdp_targets", return_value=fake_targets), patch(
            "src.cdp_auto_auth.CdpWebSocket", FakeWs
        ):
            res = extract_cookies_from_cdp(28474)
            self.assertEqual(res["steam_id"], "76561198012345678")
            self.assertTrue(res["steam_login_secure"].startswith("76561198012345678"))
            self.assertEqual(res["session_id"], "a1b2c3d4e5f60718293a4b5c")
            self.assertEqual(res["buff_session"], "1-buff_auto_captured_session_xyz")
            self.assertEqual(res["buff_device_id"], "dev123456")

    def test_backend_try_sync_cookies_from_cdp_and_auto_login(self) -> None:
        cfg = AppConfig()
        backend = AppleDesktopBackend(cfg)
        backend.cdp_port = 28474

        with patch(
            "src.apple_server.extract_cookies_from_cdp",
            return_value={
                "steam_login_secure": "76561198099999999%7C%7CeyJ0b2tlbiI6IjEyMyJ9",
                "session_id": "11223344556677889900aabb",
                "steam_id": "76561198099999999",
                "buff_session": "1-buff_live_token",
                "buff_device_id": "dev99",
            },
        ), patch("src.apple_server.PersistenceManager.save_config"):
            flags = backend.try_sync_cookies_from_cdp()
            self.assertTrue(flags)
            self.assertEqual(backend.config.steam_id, "76561198099999999")
            self.assertEqual(backend.config.session_id, "11223344556677889900aabb")
            self.assertEqual(backend.config.buff_session, "1-buff_live_token")

    def test_sync_buff_orders_refreshes_stale_client_snapshot(self) -> None:
        """Auto-login updates config after startup; BUFF client must not keep old cookies/proxy."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(
                config_file=os.path.join(tmp, "config.json"),
                exclusion_file=os.path.join(tmp, "excluded_items.json"),
                listed_assets_file=os.path.join(tmp, "listed_assets.json"),
                purchase_ledger_file=os.path.join(tmp, "purchase_ledger.json"),
            )
            backend = AppleDesktopBackend(cfg)
            backend.buff_client.steam_login_secure = "stale-cookie"
            backend.buff_client.proxy_url = "http://127.0.0.1:7890"

            backend.config.steam_login_secure = "76561198000000000||fresh"
            backend.config.session_id = "fresh-session"
            backend.config.buff_session = "1-fresh-buff"
            backend.config.proxy_url = ""

            with patch.object(
                backend.buff_client, "sync_recent_buy_orders", return_value=(0, "mock")
            ):
                backend.sync_buff_orders("")

            self.assertEqual(backend.buff_client.steam_login_secure, "76561198000000000||fresh")
            self.assertEqual(backend.buff_client.steam_session_id, "fresh-session")
            self.assertEqual(backend.buff_client.buff_session, "1-fresh-buff")
            self.assertEqual(backend.buff_client.proxy_url, "")


if __name__ == "__main__":
    unittest.main()
