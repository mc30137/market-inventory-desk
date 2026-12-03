#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression: never hijack DEFAULT_APPLE_PORT when another instance already listens.

On Windows, ``allow_reuse_address = True`` maps to SO_REUSEADDR, which allows a
second socket to bind an already-listening port without error; connections then
keep going to the OLD process. That produced "window opens but 404s / stale UI"
and flaky tests. ``create_apple_http_server(..., port=0)`` must therefore probe
first and fall back to an ephemeral port.
"""

import os
import socket
import sys
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import steam_autolister_gui as gui  # noqa: E402


class TestPortIsolation(unittest.TestCase):
    def test_skips_fixed_port_when_already_in_use(self) -> None:
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            blocker.bind(("127.0.0.1", gui.DEFAULT_APPLE_PORT))
            blocker.listen(1)
        except OSError:
            blocker.close()
            raise unittest.SkipTest("DEFAULT_APPLE_PORT 已被占用，无法构造前置条件")

        backend = gui.AppleDesktopBackend(gui.AppConfig())
        server = None
        try:
            server, port = gui.create_apple_http_server(backend, "127.0.0.1", 0)
            self.assertNotEqual(
                port,
                gui.DEFAULT_APPLE_PORT,
                "fixed port is occupied by another instance; the new server must "
                "not bind it (SO_REUSEADDR hijack) or requests will reach the zombie.",
            )
            self.assertGreater(port, 0)
        finally:
            if server is not None:
                server.server_close()
            blocker.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
