#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Steam AutoFlip v1.6.0 — Application Entrypoint & Backward-Compatible Facade
===========================================================================
This file serves as the thin entrypoint (`python steam_autolister_gui.py`) and
re-exports the modular domain classes from `src.*` so all existing unit tests
and PyInstaller build scripts continue to work with zero breaking changes.

Module Map (for Multi-Agent Development):
- `src/models.py`               : Data models, constants & `SteamFeeCalculator`
- `src/pricing.py`              : `SmartPricingEngine` (T+1/T+14, 4 regimes, pyramid tiers)
- `src/storage.py`              : `PersistenceManager` (Q1 tri-state whitelist) & `ListedAssetLedger`
- `src/steam_client.py`         : `SteamClient` (inventory grouping, histograms, anti-429 queue)
- `src/buff_sync.py`            : `BuffOrderSyncClient` & `PurchaseLedger` (Steam OpenID & LIFO cost)
- `src/listing_patrol_mixin.py` : Active listing patrol & auto-cancel mixin
- `src/apple_server.py`         : Apple Cupertino local HTTP server & Web Worker heartbeat watchdog
- `src/tk_legacy_gui.py`        : Classic Tkinter fallback UI (`--ui tk`)
"""

from __future__ import annotations

import argparse
import ctypes
import http.server
import io
import os
import shutil
import subprocess
import sys
import threading
import webbrowser
from typing import Any, Tuple

from src.apple_server import (
    DEFAULT_APPLE_PORT,
    DESKTOP_BRIDGE_JS,
    AppleDesktopBackend,
    ReusableThreadingHTTPServer,
    _is_steam_autoflip_alive,
    _WaitUntilServerReady,
    create_apple_http_server,
    resolve_resource_path,
    wait_for_window_lifecycle,
)
from src.buff_sync import BuffOrderSyncClient, PurchaseLedger, PurchaseOrderRecord
from src.cdp_auto_auth import DEFAULT_CDP_PORT, extract_cookies_from_cdp, find_free_cdp_port
from src.listing_patrol_mixin import ActiveListing, ListingPatrolMixin, patrol_decision
from src.models import (
    BUILTIN_ITEM_NAMEIDS,
    GAP_THRESHOLDS,
    THEME,
    AppConfig,
    BuyerCents,
    InventoryGroup,
    ItemValuation,
    MarketMetrics,
    OrderTier,
    PricePoint,
    PyramidBatch,
    SellerCents,
    SteamFeeCalculator,
)
from src.pricing import SmartPricingEngine, build_demo_valuations
from src.steam_client import SteamClient
from src.storage import ListedAssetLedger, PersistenceManager
from src.tk_legacy_gui import TK_AVAILABLE, SteamAutoListerApp

def _self_test_stream() -> Tuple[Any, bool]:
    """Return ``(stream, should_close)`` for the self-test report.

    * Console run (``python steam_autolister_gui.py --headless-self-test``):
      use stdout but relax the error handler, so the '•' bullets cannot raise
      ``UnicodeEncodeError`` on a GBK (cp936) Windows console.
    * Windowed ``.exe`` (``console=False`` => ``sys.stdout is None``): write
      ``self_test.log`` next to the executable instead of letting print() raise
      an invisible traceback.
    """
    stream = sys.stdout
    if (
        not getattr(sys, "frozen", False)
        and sys.__stdout__ is not None
        and stream is not None
    ):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass
        return stream, False

    base = (
        os.path.dirname(os.path.abspath(sys.executable))
        if getattr(sys, "frozen", False)
        else os.getcwd()
    )
    return open(os.path.join(base, "self_test.log"), "w", encoding="utf-8"), True


def run_headless_self_test() -> int:
    """
    Verifies all pricing, discount ratio, self-use exclusion, and chart data
    pipelines without requiring an active display server.
    """
    cfg = AppConfig()
    vals = build_demo_valuations(cfg)
    assert len(vals) == 6, f"Expected 6 demo item groups, got {len(vals)}"

    # Check self-use exclusion logic
    excluded_items = [v for v in vals if v.group.excluded_self_use]
    active_items = [v for v in vals if not v.group.excluded_self_use and not v.halted_by_circuit_breaker]
    halted_items = [v for v in vals if v.halted_by_circuit_breaker]

    assert len(excluded_items) == 2, "Crown Foil and AK-47 Vulcan should be excluded as self-use by default"
    assert len(halted_items) == 1, "Paris 2023 Capsule should trigger flash-pump circuit breaker"
    assert len(active_items) == 3, "3 weapon cases should be active for sale"

    # Verify discount ratios and net balance sums
    tot_net_t1 = sum(v.get_total_seller_net("T1", True) for v in active_items)
    tot_net_t14 = sum(v.get_total_seller_net("T14", True) for v in active_items)
    tot_cost = sum(
        v.group.unit_buy_cost_cny * sum(len(b.asset_ids) for b in v.get_active_batches("T1", True))
        for v in active_items
    )
    overall_ratio_t1 = (tot_cost / tot_net_t1) * 10.0
    overall_ratio_t14 = (tot_cost / tot_net_t14) * 10.0

    out, should_close = _self_test_stream()
    try:
        print("=== Headless GUI Data & Valuation Self-Test Passed ===", file=out)
        print(f"• Active sale groups: {len(active_items)} | Self-use excluded: {len(excluded_items)} | Pump-locked: {len(halted_items)}", file=out)
        print(f"• Total purchase cost (excluding self-use): ¥{tot_cost:.2f}", file=out)
        print(f"• Expected Net Balance (T+1  Pyramid): ¥{tot_net_t1:.2f} -> Effective Ratio: {overall_ratio_t1:.2f} 折", file=out)
        print(f"• Expected Net Balance (T+14 Pyramid): ¥{tot_net_t14:.2f} -> Effective Ratio: {overall_ratio_t14:.2f} 折", file=out)
        for v in vals:
            r_t1 = v.get_discount_ratio_10("T1", True)
            print(
                f"  - {v.group.market_name_cn}: qty={v.group.quantity}, excluded={v.group.excluded_self_use}, "
                f"halted={v.halted_by_circuit_breaker}, cost=¥{v.group.unit_buy_cost_cny:.2f}, "
                f"T1_net=¥{v.get_unit_seller_net('T1', True):.2f} ({r_t1:.2f}折)",
                file=out,
            )
        out.flush()
    finally:
        if should_close:
            out.close()
    return 0


def enable_windows_high_dpi() -> None:
    if sys.platform == "win32":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "SteamAutoFlip.Cupertino.v1.2"
            )
        except Exception:
            pass
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass


def _run_start_pin_cli(pin: bool) -> int:
    """CLI entry for ``--pin-to-start`` / ``--unpin-from-start`` (no UI)."""
    from src import start_menu as start_menu_helper

    report = (
        start_menu_helper.pin_launch_icon()
        if pin
        else start_menu_helper.unpin_launch_icon()
    )
    out, should_close = _self_test_stream()
    try:
        print("[start-pin] " + str(report.get("message") or ""), file=out)
        print("[start-pin] shortcut: " + str(report.get("shortcut_path") or ""), file=out)
        print("[start-pin] pinned: " + str(bool(report.get("pinned"))), file=out)
        out.flush()
    finally:
        if should_close:
            out.close()
    return 0 if report.get("ok") else 1




# ---------------------------------------------------------------------------
# Apple Cupertino WebView2 / Local Desktop App Server (v1.1.1 Hotfix)
# ---------------------------------------------------------------------------

def launch_apple_webview_window(config: AppConfig) -> int:
    cdp_port = find_free_cdp_port(DEFAULT_CDP_PORT)
    backend = AppleDesktopBackend(config)
    backend.cdp_port = cdp_port
    backend.start_startup_auto_pull_if_ready()
    server, port = create_apple_http_server(backend, "127.0.0.1", 0)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    closed = False

    def _shutdown_once() -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass
        try:
            AppleDesktopBackend.join_background_workers(timeout=3.0)
        except Exception:
            pass

    try:
        is_real_server = isinstance(server, http.server.HTTPServer)
        if is_real_server:
            _WaitUntilServerReady("127.0.0.1", port, timeout_sec=3.0)

        url = f"http://127.0.0.1:{port}/"

        # 1. Try pywebview if installed
        try:
            import webview  # type: ignore
            webview.create_window(
                "Steam AutoFlip v1.6.0 — Apple Cupertino",
                url,
                width=1420,
                height=880,
                min_size=(1120, 720),
            )
            webview.start()
            return 0
        except Exception:
            pass

        # 2. On Windows 11, launch native Edge WebView2 App Mode (--app=...)
        if sys.platform == "win32":
            edge_candidates = [
                shutil.which("msedge"),
                r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            ]
            for exe in edge_candidates:
                if exe and os.path.exists(exe):
                    try:
                        base_dir = (
                            os.environ.get("LOCALAPPDATA")
                            or os.environ.get("TEMP")
                            or os.getcwd()
                        )
                        profile_dir = os.path.join(
                            base_dir, "SteamAutoFlip", "edge-app-profile"
                        )
                        os.makedirs(profile_dir, exist_ok=True)
                        proc = subprocess.Popen(
                            [
                                exe,
                                f"--app={url}",
                                "--window-size=1420,880",
                                "--disable-extensions",
                                "--no-first-run",
                                "--no-default-browser-check",
                                "--no-service-autorun",
                                "--disable-background-mode",
                                "--disable-background-timer-throttling",
                                "--disable-renderer-backgrounding",
                                "--disable-features=msEdgeStartupBoost",
                                "--proxy-bypass-list=<-loopback>",
                                f"--remote-debugging-port={cdp_port}",
                                f"--remote-allow-origins=http://127.0.0.1:{cdp_port}",
                                f"--user-data-dir={profile_dir}",
                            ]
                        )
                        proc.wait()
                        if is_real_server:
                            wait_for_window_lifecycle(backend)
                        return 0
                    except Exception:
                        pass

        # 3. Fallback to Tkinter or default browser
        if TK_AVAILABLE:
            _shutdown_once()
            import tkinter as tk

            root = tk.Tk()
            _app = SteamAutoListerApp(root, config)
            root.mainloop()
            return 0

        webbrowser.open(url)
        if is_real_server:
            wait_for_window_lifecycle(backend, startup_grace_sec=60.0)
        return 0
    finally:
        _shutdown_once()


def _ensure_safe_stdio_for_windowed_exe() -> None:
    """In PyInstaller --noconsole (console=False), sys.stdout/stderr are None.
    Redirect them to a safe devnull/buffer so no library call crashes on write/flush."""
    import io
    if sys.stdout is None:
        sys.stdout = io.StringIO()
    if sys.stderr is None:
        sys.stderr = io.StringIO()


def main() -> int:
    _ensure_safe_stdio_for_windowed_exe()
    parser = argparse.ArgumentParser(description="Steam 倒余额智能定价与批量上架客户端 v1.1.1")
    parser.add_argument(
        "--headless-self-test",
        action="store_true",
        help="运行无头数据与UI逻辑自检测试",
    )
    parser.add_argument(
        "--cli-dry-run",
        action="store_true",
        help="在命令行终端运行算价预览 (Q2 CLI 同源模式)",
    )
    parser.add_argument(
        "--ui",
        choices=["apple", "tk"],
        default="apple",
        help="界面模式: apple (默认 Apple Cupertino 浅色极简窗口) 或 tk (经典深色 Tkinter)",
    )
    parser.add_argument(
        "--pin-to-start",
        action="store_true",
        help="将启动图标固定到 Windows 开始屏幕后退出（不启动界面）",
    )
    parser.add_argument(
        "--unpin-from-start",
        action="store_true",
        help="取消开始屏幕固定（保留开始菜单快捷方式）后退出",
    )
    args = parser.parse_args()

    if args.pin_to_start or args.unpin_from_start:
        return _run_start_pin_cli(args.pin_to_start)

    if getattr(sys, "frozen", False):
        try:
            os.chdir(os.path.dirname(os.path.abspath(sys.executable)))
        except Exception:
            pass

    if args.headless_self_test or args.cli_dry_run:
        return run_headless_self_test()

    enable_windows_high_dpi()
    cfg = PersistenceManager.load_config("config.json")

    if args.ui == "tk":
        if not TK_AVAILABLE:
            return run_headless_self_test()
        import tkinter as tk

        root = tk.Tk()
        _app = SteamAutoListerApp(root, cfg)
        root.mainloop()
        return 0

    return launch_apple_webview_window(cfg)


if __name__ == "__main__":
    sys.exit(main())