#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression tests for Edge --app window launch and heartbeat lifecycle."""

import json
import os
import sys
import threading
import time
import unittest
import urllib.request
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import steam_autolister_gui as gui  # noqa: E402


class _FakeProc:
    def wait(self) -> int:
        # Real Edge with a shared or background-resident profile returns in ~0.1s
        # (hands off to the running browser process).
        return 0


class TestAppleWindowLaunch(unittest.TestCase):
    def test_edge_app_uses_dedicated_profile_and_keeps_server(self) -> None:
        fake_server = mock.MagicMock()
        fake_edge = r"C:\fake\msedge.exe"
        with mock.patch.object(gui, "create_apple_http_server",
                               return_value=(fake_server, 54321)), \
             mock.patch.object(gui.shutil, "which", return_value=fake_edge), \
             mock.patch.object(gui.os.path, "exists",
                               side_effect=lambda p: p == fake_edge), \
             mock.patch.dict(sys.modules, {"webview": None}), \
             mock.patch.object(gui.sys, "platform", "win32"), \
             mock.patch.object(gui.subprocess, "Popen", return_value=_FakeProc()) as popen:
            rc = gui.launch_apple_webview_window(gui.AppConfig())

        self.assertEqual(rc, 0)
        self.assertEqual(popen.call_count, 1)
        cmd = popen.call_args[0][0]
        self.assertTrue(any(a.startswith("--app=http://127.0.0.1:") for a in cmd))
        self.assertTrue(any(a.startswith("--user-data-dir=") for a in cmd))
        self.assertTrue(any(a.startswith("--proxy-bypass-list=") for a in cmd))
        self.assertTrue(any("SteamAutoFlip" in a for a in cmd))
        fake_server.shutdown.assert_called_once_with()

    def test_server_survives_fast_edge_launcher_exit_until_window_closed(self) -> None:
        """
        Simulates Windows 11 where msedge.exe launcher stub exits in 0.05s while
        the Edge window is still opening: the Python HTTP server must remain alive,
        serve GET / (with injected heartbeat JS) and POST /api/heartbeat, and only
        shut down after POST /api/window_closed!
        """
        cfg = gui.AppConfig()
        backend = gui.AppleDesktopBackend(cfg)
        server, port = gui.create_apple_http_server(backend, "127.0.0.1", 0)
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()

        lifecycle_done = threading.Event()

        def run_watchdog() -> None:
            gui.wait_for_window_lifecycle(
                backend,
                startup_grace_sec=3.0,
                heartbeat_timeout_sec=2.0,
                close_grace_sec=0.2,
                poll_interval_sec=0.05,
            )
            server.shutdown()
            lifecycle_done.set()

        wd_thread = threading.Thread(target=run_watchdog, daemon=True)
        wd_thread.start()

        try:
            # Wait 0.15s (simulating Edge window opening after msedge.exe launcher exited)
            time.sleep(0.15)
            self.assertFalse(lifecycle_done.is_set(), "Server must NOT exit before browser connects!")

            # Browser fetches GET /
            base_url = f"http://127.0.0.1:{port}"
            with urllib.request.urlopen(f"{base_url}/", timeout=3) as resp:
                html = resp.read().decode("utf-8")
            self.assertIn("/api/heartbeat", html)
            self.assertTrue(backend.has_connected)

            # Browser sends heartbeat
            req_hb = urllib.request.Request(
                f"{base_url}/api/heartbeat",
                data=b"{}",
                headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf_token},
                method="POST",
            )
            with urllib.request.urlopen(req_hb, timeout=3) as resp_hb:
                hb_data = json.loads(resp_hb.read().decode("utf-8"))
            self.assertTrue(hb_data["ok"])

            # Browser sends window_closed beacon
            req_close = urllib.request.Request(
                f"{base_url}/api/window_closed",
                data=b"{}",
                headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf_token},
                method="POST",
            )
            with urllib.request.urlopen(req_close, timeout=3) as _resp_c:
                pass

            # Watchdog should shut down server within ~0.5s (allow slack for
            # slow CI / concurrent build load on Windows).
            self.assertTrue(lifecycle_done.wait(timeout=4.0))
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
