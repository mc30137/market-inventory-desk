"""v3.2 tests: BatchRelistCoordinator, live relist progress, succeededItems, safety, HTTP & UI."""

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.apple_server import AppleDesktopBackend, create_apple_http_server
from src.batch_relist_flow import BatchRelistCoordinator
from src.listing_patrol_mixin import ActiveListing
from src.models import (
    AppConfig,
    InventoryGroup,
    MarketMetrics,
    OrderTier,
    SellResult,
    SteamFeeCalculator,
)
from src.storage import PersistenceManager


def _make_cfg(tmp_dir: str, *, min_acceptable=None, steam_id="76561198000000001") -> AppConfig:
    cfg = AppConfig(
        steam_id=steam_id,
        session_id="abcdef0123456789abcdef01",
        steam_login_secure=f"{steam_id}||jwt_token",
        stale_reprice_days=3.0,
        min_acceptable_price_cny=min_acceptable,
        config_file=os.path.join(tmp_dir, "config.json"),
        exclusion_file=os.path.join(tmp_dir, "excluded_items.json"),
        listed_assets_file=os.path.join(tmp_dir, "listed_assets.json"),
        purchase_ledger_file=os.path.join(tmp_dir, "purchases.json"),
        inventory_cache_file=os.path.join(tmp_dir, "inventory_cache.json"),
    )
    PersistenceManager.save_config(cfg)
    return cfg


def _make_val(
    hash_name: str,
    name_cn: str,
    *,
    ask1: float = 100.0,
    bid1: float = 90.0,
    t1_buyer: float = 98.0,
    unit_cost: float = 60.0,
    app_id: int = 730,
    is_pump: bool = False,
    placeholder: bool = False,
    cached_at: float = -1.0,
):
    g = InventoryGroup(
        market_hash_name=hash_name,
        market_name_cn=name_cn,
        app_id=app_id,
        context_id=2,
        is_commodity=False,
        item_type="步枪",
        asset_ids=[],
        unit_buy_cost_cny=unit_cost,
    )
    m = SimpleNamespace(
        ask1_cny=ask1,
        bid1_cny=bid1,
        tiers=[OrderTier(price_cny=ask1, tier_volume=5, cumulative_volume=5)],
        daily_volume_7d=20.0,
        vwap_7d=ask1,
        regime="NORMAL",
    )
    return SimpleNamespace(
        group=g,
        metrics=m,
        effective_cost_cny=unit_cost,
        t1_buyer_cny=t1_buyer,
        t14_buyer_cny=t1_buyer,
        deadline_date="",
        deadline_buyer_cny=0.0,
        below_reservation_price=False,
        halted_by_circuit_breaker=is_pump,
        quote_is_placeholder=placeholder,
        cached_at=(time.time() if cached_at == -1.0 else cached_at),
    )


class TestBatchRelistPreviewAndExecution(unittest.TestCase):
    def test_preview_modes_parity_and_skip_reasons(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(td, min_acceptable=95.0)
            be = AppleDesktopBackend(cfg)
            be.client.wallet_trade_error = lambda: None  # synthetic CNY session
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)

            # 1) Overpriced (not stale): listed 120, ask1=100, age=1 day
            h_over = "AK-47 | Redline"
            # 2) Stale (at ask1): listed 100, ask1=100, age=4 days -> stale markdown ~99
            h_stale = "M4A1-S | Printstream"
            # 3) Mildly above ask1 but not overpriced and not stale: listed 103, ask1=100, age=1 day
            h_mild = "AWP | Asiimov"
            # 4) Pump-halted -> skipped
            h_pump = "Desert Eagle | Blaze"
            # 5) Missing/placeholder quote -> skipped
            h_miss = "USP-S | Kill Confirmed"
            # 6) Below floor: listed 100, ask1=90 (below 95 floor), age=4 days -> belowFloor
            h_floor = "Glock-18 | Fade"

            be.active_market_listings = [
                ActiveListing("1001", "a1", h_over, 120.0, listed_at=now_utc - timedelta(days=1), status="listed"),
                ActiveListing("1002", "a2", h_stale, 100.0, listed_at=now_utc - timedelta(days=4), status="listed"),
                ActiveListing("1003", "a3", h_mild, 103.0, listed_at=now_utc - timedelta(days=1), status="listed"),
                ActiveListing("1004", "a4", h_pump, 150.0, listed_at=now_utc - timedelta(days=5), status="listed"),
                ActiveListing("1005", "a5", h_miss, 140.0, listed_at=now_utc - timedelta(days=5), status="listed"),
                ActiveListing("1006", "a6", h_floor, 100.0, listed_at=now_utc - timedelta(days=4), status="listed"),
            ]
            be.valuations = [
                _make_val(h_over, "AK-47 | 红线", ask1=100.0, bid1=90.0, t1_buyer=99.0),
                _make_val(h_stale, "M4A1-S | 印花集", ask1=100.0, bid1=90.0, t1_buyer=99.0),
                _make_val(h_mild, "AWP | 二西莫夫", ask1=100.0, bid1=90.0, t1_buyer=99.0),
                _make_val(h_pump, "沙鹰 | 烈焰", ask1=100.0, is_pump=True),
                _make_val(h_miss, "USP | 枪响人亡", ask1=0.0, placeholder=True),
                _make_val(h_floor, "格洛克 | 渐变", ask1=90.0, bid1=80.0, t1_buyer=90.0),
            ]

            prev_rec = be.preview_batch_relist({"mode": "recommended"})
            self.assertTrue(prev_rec["ok"])
            self.assertEqual(prev_rec["total"], 2)
            self.assertEqual(set(prev_rec["listingIds"]), {"1001", "1002"})
            self.assertEqual(prev_rec["modeCounts"]["recommended"], 2)
            self.assertEqual(prev_rec["modeCounts"]["overpriced"], 1)
            self.assertEqual(prev_rec["modeCounts"]["stale"], 1)
            self.assertEqual(prev_rec["modeCounts"]["all_to_ask1"], 2)  # 1001 and 1003
            self.assertEqual(prev_rec["skippedReasons"]["pumpHalted"], 1)
            self.assertEqual(prev_rec["skippedReasons"]["missingQuote"], 1)
            self.assertEqual(prev_rec["skippedReasons"]["belowFloor"], 1)
            self.assertEqual(prev_rec["skippedReasons"]["alreadyOptimal"], 1)

            # Execution matches preview listingIds and recomputes prices on server
            be._ensure_wallet_fee_synced = MagicMock()
            be.client.cancel_market_listing = MagicMock(return_value=(True, "ok"))
            called_prices = []

            def fake_sell(asset_id, seller_cents, market_hash_name, buyer_cny, **kwargs):
                called_prices.append((asset_id, buyer_cny, seller_cents))
                return SellResult(
                    asset_id=asset_id,
                    market_hash_name=market_hash_name,
                    success=True,
                    seller_cents=seller_cents,
                    buyer_cny=buyer_cny,
                    message="已上架",
                )

            be.client.sell_item_structured = MagicMock(side_effect=fake_sell)
            res = be.start_batch_relist({
                "mode": "recommended",
                "planId": prev_rec["planId"],
                "listingIds": prev_rec["listingIds"],
                "async_mode": False,
                # Forged client prices must be ignored completely
                "prices": {"1001": 0.03, "1002": 0.03},
            })
            self.assertTrue(res["ok"])
            self.assertEqual(res["summary"]["total"], 2)
            self.assertEqual(res["summary"]["repriced"], 2)
            self.assertEqual([it["hashName"] for it in res["succeededItems"]], [h_over, h_stale])
            self.assertGreaterEqual(called_prices[0][1], 95.0)
            self.assertGreaterEqual(called_prices[1][1], 95.0)

    def test_async_live_progress_phases_and_succeeded_items_stream(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(td)
            be = AppleDesktopBackend(cfg)
            be.client.wallet_trade_error = lambda: None  # synthetic CNY session
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            h1 = "AK-47 | Redline"
            h2 = "AWP | Asiimov"
            be.active_market_listings = [
                ActiveListing("2001", "a1", h1, 130.0, listed_at=now_utc - timedelta(days=1), status="listed"),
                ActiveListing("2002", "a2", h2, 240.0, listed_at=now_utc - timedelta(days=1), status="listed"),
            ]
            be.valuations = [
                _make_val(h1, "AK-47 | 红线", ask1=100.0, t1_buyer=99.0),
                _make_val(h2, "AWP | 二西莫夫", ask1=200.0, t1_buyer=198.0),
            ]
            be._ensure_wallet_fee_synced = MagicMock()

            cancel_entered = threading.Event()
            cancel_release = threading.Event()
            sell_entered = threading.Event()
            sell_release = threading.Event()
            call_n = {"c": 0, "s": 0}

            def slow_cancel(lid):
                call_n["c"] += 1
                if call_n["c"] == 1:
                    cancel_entered.set()
                    cancel_release.wait(timeout=5)
                return True, "ok"

            def slow_sell(asset_id, seller_cents, market_hash_name, buyer_cny, **kwargs):
                call_n["s"] += 1
                if call_n["s"] == 1:
                    sell_entered.set()
                    sell_release.wait(timeout=5)
                return SellResult(
                    asset_id=asset_id,
                    market_hash_name=market_hash_name,
                    success=True,
                    seller_cents=seller_cents,
                    buyer_cny=buyer_cny,
                    requires_confirmation=(call_n["s"] == 2),
                    message="ok",
                )

            be.client.cancel_market_listing = MagicMock(side_effect=slow_cancel)
            be.client.sell_item_structured = MagicMock(side_effect=slow_sell)

            plan_id = be.preview_batch_relist({"mode": "overpriced"})["planId"]
            init_snap = be.start_batch_relist({"mode": "overpriced", "planId": plan_id, "async_mode": True})
            self.assertTrue(init_snap["running"])
            self.assertEqual(init_snap["summary"]["total"], 2)

            self.assertTrue(cancel_entered.wait(timeout=3))
            snap_cancel = be.batch_relist_coordinator.status()
            self.assertTrue(snap_cancel["running"])
            self.assertEqual(snap_cancel["currentPhase"], "cancelling")
            self.assertEqual(snap_cancel["currentIndex"], 1)
            self.assertIn("AK-47 | 红线", snap_cancel["phaseText"])
            cancel_release.set()

            self.assertTrue(sell_entered.wait(timeout=3))
            snap_relist = be.batch_relist_coordinator.status()
            self.assertTrue(snap_relist["running"])
            self.assertEqual(snap_relist["currentPhase"], "relisting")
            self.assertEqual(snap_relist["summary"]["cancelled"], 1)
            self.assertIn("正在重挂", snap_relist["phaseText"])
            sell_release.set()

            deadline = time.time() + 5.0
            final_snap = be.batch_relist_coordinator.status()
            while final_snap["running"] and time.time() < deadline:
                time.sleep(0.02)
                final_snap = be.batch_relist_coordinator.status()

            self.assertFalse(final_snap["running"])
            self.assertEqual(final_snap["currentPhase"], "done")
            self.assertEqual(final_snap["summary"]["cancelled"], 2)
            self.assertEqual(final_snap["summary"]["repriced"], 2)
            self.assertEqual(final_snap["summary"]["listed"], 1)
            self.assertEqual(final_snap["summary"]["pending"], 1)
            self.assertTrue(final_snap["requiresConfirmation"])
            self.assertEqual(len(final_snap["succeededItems"]), 2)
            self.assertEqual(final_snap["succeededItems"][0]["nameCn"], "AK-47 | 红线")
            self.assertFalse(final_snap["succeededItems"][0]["requiresConfirmation"])
            self.assertEqual(final_snap["succeededItems"][1]["nameCn"], "AWP | 二西莫夫")
            self.assertTrue(final_snap["succeededItems"][1]["requiresConfirmation"])

    def test_succeeded_items_excludes_failures_unverified_and_cancel_only(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(td)
            be = AppleDesktopBackend(cfg)
            be.client.wallet_trade_error = lambda: None  # synthetic CNY session
            be.pricing_feedback.configure(cfg.steam_id, "enable")
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            h_ok = "AK-47 | Redline"
            h_fail_sell = "M4A4 | Asiimov"
            h_fail_cancel = "AWP | Redline"
            h_unknown = "Glock-18 | Water Elemental"

            be.active_market_listings = [
                ActiveListing("3001", "a1", h_ok, 130.0, listed_at=now_utc - timedelta(days=1), status="listed"),
                ActiveListing("3002", "a2", h_ok, 135.0, listed_at=now_utc - timedelta(days=1), status="listed"),
                ActiveListing("3003", "a3", h_fail_sell, 130.0, listed_at=now_utc - timedelta(days=1), status="listed"),
                ActiveListing("3004", "a4", h_fail_cancel, 130.0, listed_at=now_utc - timedelta(days=1), status="listed"),
                ActiveListing("3005", "a5", h_unknown, 130.0, listed_at=now_utc - timedelta(days=1), status="listed"),
            ]
            be.valuations = [
                _make_val(h_ok, "AK-47 | 红线", ask1=100.0),
                _make_val(h_fail_sell, "M4A4 | 二西莫夫", ask1=100.0),
                _make_val(h_fail_cancel, "AWP | 红线", ask1=100.0),
                _make_val(h_unknown, "格洛克 | 水灵", ask1=100.0),
            ]
            be._ensure_wallet_fee_synced = MagicMock()

            def fake_cancel(lid):
                if lid == "3004":
                    return False, "撤单被拒绝"
                return True, "ok"

            def fake_sell(asset_id, seller_cents, market_hash_name, buyer_cny, **kwargs):
                if asset_id == "a3":
                    return SellResult(asset_id=asset_id, market_hash_name=market_hash_name, success=False, message="Steam 拒绝")
                if asset_id == "a5":
                    raise RuntimeError("socket timeout")
                return SellResult(
                    asset_id=asset_id,
                    market_hash_name=market_hash_name,
                    success=True,
                    seller_cents=seller_cents,
                    buyer_cny=buyer_cny,
                    requires_confirmation=(asset_id == "a2"),
                    message="ok",
                )

            be.client.cancel_market_listing = MagicMock(side_effect=fake_cancel)
            be.client.sell_item_structured = MagicMock(side_effect=fake_sell)

            plan_id = be.preview_batch_relist({"mode": "overpriced"})["planId"]
            res = be.start_batch_relist({"mode": "overpriced", "planId": plan_id, "async_mode": False})
            self.assertEqual(res["summary"]["cancelled"], 4)
            self.assertIsNone(be.batch_relist_coordinator.bound_preview(
                plan_id, be._current_account_guard(), "overpriced", ""))
            self.assertEqual(res["summary"]["repriced"], 2)
            evidence = be.pricing_feedback.report(cfg.steam_id)["evidence"]
            quality = be.pricing_feedback.report(cfg.steam_id)["quality"]
            self.assertEqual((quality["plans"], quality["expected"]), (4, 5))
            self.assertEqual((quality["complete"], quality["partial"], quality["empty"]), (1, 1, 2))
            self.assertEqual((evidence["members"], evidence["batches"]), (3, 2))
            self.assertEqual((evidence["no_live"], evidence["priced"]), (2, 1))
            self.assertEqual(res["summary"]["failed"], 3)
            self.assertEqual(res["summary"]["unverified"], 1)
            self.assertEqual(len(res["succeededItems"]), 1)
            grp = res["succeededItems"][0]
            self.assertEqual(grp["hashName"], h_ok)
            self.assertEqual(grp["count"], 2)
            self.assertEqual(grp["listedCount"], 1)
            self.assertEqual(grp["pendingCount"], 1)
            self.assertEqual(be.listed_ledger.get_status("a5"), "unverified")
            self.assertEqual(be.listed_ledger.get_status("a3"), "cancelled")
            # Cancelled listings removed from active_market_listings, failed cancel kept
            remaining_lids = [x.listing_id for x in be.active_market_listings]
            self.assertEqual(remaining_lids, ["3004"])

            # Targeted cancel_only must succeed without putting items in succeededItems
            be.active_market_listings = [
                ActiveListing("3004", "a4", h_fail_cancel, 130.0, status="listed"),
            ]
            be.client.cancel_market_listing = MagicMock(return_value=(True, "ok"))
            res_c = be.start_batch_relist({
                "mode": "targeted",
                "hashName": h_fail_cancel,
                "listingIds": ["3004"],
                "action": "cancel_only",
                "async_mode": False,
            })
            self.assertTrue(res_c["ok"])
            self.assertEqual(res_c["summary"]["cancelled"], 1)
            self.assertEqual(res_c["summary"]["repriced"], 0)
            self.assertEqual(res_c["succeededItems"], [])
            self.assertIn("退回你的 Steam 库存", res_c["message"])


class TestBatchRelistSafetyAndHttp(unittest.TestCase):
    def test_abort_account_switch_corrupt_ledger_credentials_mutual_exclusion_and_dota2(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(td, steam_id="76561198000000001")
            be = AppleDesktopBackend(cfg)
            be.client.wallet_trade_error = lambda: None  # synthetic CNY session
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            h_dota = "Twilight Schism"
            be.active_market_listings = [
                ActiveListing("4001", "d1", h_dota, 50.0, listed_at=now_utc - timedelta(days=1), status="listed", app_id=570),
                ActiveListing("4002", "d2", h_dota, 50.0, listed_at=now_utc - timedelta(days=1), status="listed", app_id=570),
            ]
            be.valuations = [_make_val(h_dota, "暮光裂隙", ask1=30.0, t1_buyer=29.0, app_id=570)]
            be._ensure_wallet_fee_synced = MagicMock()

            # 1) Dota 2 app_id=570 + account switch abort after 1st item
            seen_appids = []

            def fake_sell_dota(asset_id, seller_cents, market_hash_name, buyer_cny, **kwargs):
                seen_appids.append(kwargs.get("app_id"))
                be._clear_account_runtime_state(new_steam_id="76561198000000002")
                return SellResult(asset_id=asset_id, market_hash_name=market_hash_name, success=True, seller_cents=seller_cents, buyer_cny=buyer_cny, message="ok")

            be.client.cancel_market_listing = MagicMock(return_value=(True, "ok"))
            be.client.sell_item_structured = MagicMock(side_effect=fake_sell_dota)
            plan_id = be.preview_batch_relist({"mode": "overpriced"})["planId"]
            res_sw = be.start_batch_relist({"mode": "overpriced", "planId": plan_id, "async_mode": False})
            self.assertEqual(seen_appids, [570])
            # New account's snapshot was cleared; old account's real mutation recorded under old steam_id
            self.assertEqual(res_sw["succeededItems"], [])
            self.assertEqual(be.listed_ledger.listed["d1"]["steam_id"], "76561198000000001")
            self.assertNotIn("d2", be.listed_ledger.listed)

            # 2) Corrupted ledger blocks start
            be.listed_ledger.load_corrupted = True
            plan_id = be.preview_batch_relist({"mode": "overpriced"})["planId"]
            res_corrupt = be.start_batch_relist({"mode": "overpriced", "planId": plan_id, "async_mode": False})
            self.assertFalse(res_corrupt["ok"])
            self.assertIn("已损坏", res_corrupt["message"])
            be.listed_ledger.load_corrupted = False

            # 3) Missing credentials blocks start
            be.config.steam_id = ""
            be.config.steam_login_secure = ""
            plan_id = be.preview_batch_relist({"mode": "overpriced"})["planId"]
            res_cred = be.start_batch_relist({"mode": "overpriced", "planId": plan_id, "async_mode": False})
            self.assertFalse(res_cred["ok"])

            # 4) Mutual exclusion with batch_sell
            be.config.steam_id = "76561198000000001"
            be.config.steam_login_secure = "76561198000000001||jwt_token"
            with be.batch_coordinator._lock:
                be.batch_coordinator._snapshot["running"] = True
            plan_id = be.preview_batch_relist({"mode": "overpriced"})["planId"]
            res_mutex1 = be.start_batch_relist({"mode": "overpriced", "planId": plan_id, "async_mode": False})
            self.assertFalse(res_mutex1["ok"])
            self.assertIn("批量上架", res_mutex1["message"])
            with be.batch_coordinator._lock:
                be.batch_coordinator._snapshot["running"] = False

            g = InventoryGroup(h_dota, "暮光裂隙", 570, 2, True, "饰品", ["fresh_dota"])
            be.valuations = [be.engine.evaluate_item(g, [OrderTier(30, 5, 5)], 29, [])]
            sell_preview = be.preview_batch_sell()
            self.assertTrue(sell_preview["ok"])
            with be.batch_relist_coordinator._lock:
                be.batch_relist_coordinator._snapshot["running"] = True
            res_mutex2 = be.start_batch_sell(sell_preview)
            self.assertFalse(res_mutex2["ok"])
            self.assertIn("批量重挂", res_mutex2["message"])
            with be.batch_relist_coordinator._lock:
                be.batch_relist_coordinator._snapshot["running"] = False

    def test_http_endpoints_csrf_preview_start_status_and_abort(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(td)
            be = AppleDesktopBackend(cfg)
            be.client.wallet_trade_error = lambda: None  # synthetic CNY session
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            h = "AK-47 | Redline"
            be.active_market_listings = [
                ActiveListing("5001", "a1", h, 130.0, listed_at=now_utc - timedelta(days=1), status="listed"),
                ActiveListing("5002", "a2", h, 130.0, listed_at=now_utc - timedelta(days=1), status="listed"),
            ]
            be.valuations = [_make_val(h, "AK-47 | 红线", ask1=100.0, t1_buyer=99.0)]
            be._ensure_wallet_fee_synced = MagicMock()

            entered = threading.Event()
            release = threading.Event()

            def slow_cancel(lid):
                if lid == "5001":
                    entered.set()
                    release.wait(timeout=5)
                return True, "ok"

            be.client.cancel_market_listing = MagicMock(side_effect=slow_cancel)
            be.client.sell_item_structured = MagicMock(
                side_effect=lambda asset_id, seller_cents, market_hash_name, buyer_cny, **kw: SellResult(
                    asset_id=asset_id, market_hash_name=market_hash_name, success=True,
                    seller_cents=seller_cents, buyer_cny=buyer_cny, message="ok"
                )
            )

            server, port = create_apple_http_server(be, "127.0.0.1", 0)
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                # Missing CSRF -> 403
                for ep in ("/api/batch_relist/preview", "/api/batch_relist", "/api/batch_relist/abort"):
                    req = urllib.request.Request(
                        base + ep,
                        data=b"{}",
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req, timeout=5)
                    self.assertEqual(ctx.exception.code, 403)

                def post(ep, obj):
                    req = urllib.request.Request(
                        base + ep,
                        data=json.dumps(obj).encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf_token},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                prev = post("/api/batch_relist/preview", {"mode": "recommended"})
                self.assertTrue(prev["ok"])
                self.assertEqual(prev["total"], 2)

                started = post("/api/batch_relist", {"mode": "recommended", "planId": prev["planId"], "listingIds": prev["listingIds"], "async_mode": True})
                self.assertTrue(started["ok"])
                self.assertTrue(started["running"])
                self.assertTrue(entered.wait(timeout=3))

                with urllib.request.urlopen(base + "/api/batch_relist/status", timeout=5) as resp:
                    st = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(st["running"])

                aborted = post("/api/batch_relist/abort", {})
                self.assertTrue(aborted["aborted"])
                release.set()

                deadline = time.time() + 5.0
                while st.get("running") and time.time() < deadline:
                    time.sleep(0.02)
                    with urllib.request.urlopen(base + "/api/batch_relist/status", timeout=5) as resp:
                        st = json.loads(resp.read().decode("utf-8"))
                self.assertFalse(st["running"])
                self.assertTrue(st["aborted"])
                self.assertEqual(st["summary"]["processed"], 1)
                self.assertEqual(len(st["succeededItems"]), 1)
            finally:
                release.set()
                server.shutdown()
                server.server_close()

    def test_ui_html_contains_batch_relist_controls_and_preserves_existing(self):
        ui_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "ui",
            "apple_stocks_ui.html",
        )
        with open(ui_path, encoding="utf-8") as f:
            html = f.read()
        for tok in (
            'id="btnBatchRelist"',
            'id="modalBatchRelist"',
            'id="batchRelistProgressStrip"',
            'id="relistProgressBar"',
            'id="relistSucceededList"',
            "/api/batch_relist/preview",
            "/api/batch_relist/status",
            "/api/batch_relist/abort",
            "window.__safRelistActive",
            "myRepriceNoticeBanner",
            "btnRepriceAllStale",
            "btnSortMyListedByAge",
            "cfgStaleRepriceDays",
            'postJson("/api/batch_relist/abort"',
            "syncTargetedCtxFromStatus",
            "btnRetryRelistPoll",
            "btnRetryRelistStrip",
            "succeededItemCount",
            "relistStatusReqSeq",
            "isStaleRelistJob",
            "previewInit.signal",
        ):
            self.assertIn(tok, html)


class TestCodexV32AuditRegressions(unittest.TestCase):
    def test_p0_targeted_blocks_client_fallback_pump_floor_status_and_nan(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(td, min_acceptable=95.0)
            be = AppleDesktopBackend(cfg)
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            h_miss = "AK-47 | Missing"
            h_pump = "AK-47 | Pump"
            h_floor = "AK-47 | Floor"
            h_pending = "AK-47 | Pending"
            be.active_market_listings = [
                ActiveListing("6001", "a1", h_miss, 130.0, listed_at=now_utc - timedelta(days=1), status="listed"),
                ActiveListing("6002", "a2", h_pump, 130.0, listed_at=now_utc - timedelta(days=1), status="listed"),
                ActiveListing("6003", "a3", h_floor, 130.0, listed_at=now_utc - timedelta(days=1), status="listed"),
                ActiveListing("6004", "a4", h_pending, 130.0, listed_at=now_utc - timedelta(days=1), status="pending_confirmation"),
            ]
            be.valuations = [
                _make_val(h_miss, "缺盘口", ask1=0.0, placeholder=True),
                _make_val(h_pump, "熔断", ask1=100.0, is_pump=True),
                _make_val(h_floor, "底价", ask1=90.0, t1_buyer=90.0),
                _make_val(h_pending, "待确认", ask1=100.0, t1_buyer=99.0),
            ]
            be._ensure_wallet_fee_synced = MagicMock()
            be.client.cancel_market_listing = MagicMock(return_value=(True, "ok"))
            be.client.sell_item_structured = MagicMock()

            for h, act, tgt in (
                (h_miss, "reprice_to_ask1", 10.0),
                (h_miss, "reprice_to_t1", 10.0),
                (h_pump, "reprice_to_ask1", 0.0),
                (h_pump, "reprice_custom", 120.0),
                (h_floor, "reprice_to_ask1", 0.0),
                (h_floor, "reprice_custom", 50.0),
                (h_floor, "reprice_custom", float("nan")),
                (h_pending, "reprice_to_ask1", 0.0),
            ):
                res = be.start_batch_relist({
                    "mode": "targeted",
                    "hashName": h,
                    "action": act,
                    "targetBuyerCny": tgt,
                    "async_mode": False,
                })
                self.assertEqual(res["summary"]["total"], 0, (h, act, tgt))
            be.client.cancel_market_listing.assert_not_called()
            be.client.sell_item_structured.assert_not_called()

            # Missing / blank / None listing status must never default to "listed"
            bad_listings = [
                SimpleNamespace(listing_id="6011", asset_id="a11", market_hash_name=h_pending, buyer_pays_cny=130.0, listed_at=None, status=None, app_id=730),
                SimpleNamespace(listing_id="6012", asset_id="a12", market_hash_name=h_pending, buyer_pays_cny=130.0, listed_at=None, status="", app_id=730),
                SimpleNamespace(listing_id="6013", asset_id="a13", market_hash_name=h_pending, buyer_pays_cny=130.0, listed_at=None, app_id=730),
            ]
            be.active_market_listings = bad_listings
            self.assertEqual(be.preview_batch_relist({"mode": "overpriced"})["total"], 0)
            self.assertEqual(be.start_batch_relist({"mode": "targeted", "hashName": h_pending, "action": "reprice_to_ask1", "async_mode": False})["summary"]["total"], 0)

    def test_p1_01_preflight_refreshes_expired_quote_and_skips_when_unsafe(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(td, min_acceptable=95.0)
            cfg.price_cache_ttl_sec = 60
            be = AppleDesktopBackend(cfg)
            be.client.wallet_trade_error = lambda: None  # synthetic CNY session
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            h1 = "AK-47 | StaleOK"
            h2 = "AK-47 | StaleFail"
            v1 = _make_val(h1, "过期刷新成功", ask1=100.0, t1_buyer=99.0)
            v1.cached_at = time.time() - 3600.0
            v2 = _make_val(h2, "过期刷新失败", ask1=100.0, t1_buyer=99.0)
            v2.cached_at = time.time() - 3600.0
            h3 = "AK-47 | InvalidTs"
            v3 = _make_val(h3, "无效时间戳刷新后仍旧", ask1=100.0, t1_buyer=99.0, cached_at=0.0)
            h4 = "AK-47 | NaNTs"
            v4 = _make_val(h4, "NaN时间戳", ask1=100.0, t1_buyer=99.0, cached_at=float("nan"))
            h5 = "AK-47 | FutureTs"
            v5 = _make_val(h5, "未来时间戳", ask1=100.0, t1_buyer=99.0, cached_at=time.time() + 86400.0)
            be.valuations = [v1, v2, v3, v4, v5]
            be.active_market_listings = [
                ActiveListing("6101", "a1", h1, 130.0, listed_at=now_utc - timedelta(days=1), status="listed"),
                ActiveListing("6102", "a2", h2, 130.0, listed_at=now_utc - timedelta(days=1), status="listed"),
                ActiveListing("6103", "a3", h3, 130.0, listed_at=now_utc - timedelta(days=1), status="listed"),
                ActiveListing("6104", "a4", h4, 130.0, listed_at=now_utc - timedelta(days=1), status="listed"),
                ActiveListing("6105", "a5", h5, 130.0, listed_at=now_utc - timedelta(days=1), status="listed"),
            ]
            be._ensure_wallet_fee_synced = MagicMock()
            be.client.cancel_market_listing = MagicMock(return_value=(True, "ok"))
            be.client.sell_item_structured = MagicMock(
                side_effect=lambda asset_id, seller_cents, market_hash_name, buyer_cny, **kw: SellResult(
                    asset_id=asset_id, market_hash_name=market_hash_name, success=True,
                    seller_cents=seller_cents, buyer_cny=buyer_cny, message="ok"
                )
            )

            def fake_refresh(hash_name, app_id=None, force=False):
                if hash_name == h1:
                    v1.metrics.ask1_cny = 98.0
                    v1.cached_at = time.time()
                    return {"ok": True, "refreshed": True}
                if hash_name == h3:
                    # Claims refreshed=True but cached_at remains stale/invalid -> still skipped!
                    return {"ok": True, "refreshed": True}
                if hash_name == h5:
                    # Still future timestamp -> rejected!
                    return {"ok": True, "refreshed": True}
                return {"ok": False, "refreshed": False}

            with patch.object(be, "refresh_item_quote_if_stale", side_effect=fake_refresh):
                plan_id = be.preview_batch_relist({"mode": "overpriced"})["planId"]
                res = be.start_batch_relist({"mode": "overpriced", "planId": plan_id, "async_mode": False})
            self.assertEqual(res["summary"]["repriced"], 1)
            self.assertEqual(res["summary"]["skipped"], 4)
            be.client.cancel_market_listing.assert_called_once_with("6101")
            self.assertEqual(be.client.sell_item_structured.call_args.kwargs["buyer_cny"], 98.0)

    def test_p1_02_account_switch_mid_request_isolates_ledger_and_clears_status(self):
        with tempfile.TemporaryDirectory() as td:
            old_sid = "76561198000000001"
            new_sid = "76561198000000002"
            cfg = _make_cfg(td, steam_id=old_sid)
            be = AppleDesktopBackend(cfg)
            be.client.wallet_trade_error = lambda: None  # synthetic CNY session
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            h = "AK-47 | Redline"
            be.active_market_listings = [
                ActiveListing("6201", "a1", h, 130.0, listed_at=now_utc - timedelta(days=1), status="listed"),
                ActiveListing("6202", "a2", h, 130.0, listed_at=now_utc - timedelta(days=1), status="listed"),
            ]
            be.valuations = [_make_val(h, "AK-47 | 红线", ask1=100.0)]
            be._ensure_wallet_fee_synced = MagicMock()
            be.client.cancel_market_listing = MagicMock(return_value=(True, "ok"))

            def sell_with_switch(asset_id, seller_cents, market_hash_name, buyer_cny, **kw):
                # Account switches while sell_item_structured is in flight
                be._clear_account_runtime_state(new_steam_id=new_sid)
                be.config.steam_id = new_sid
                return SellResult(
                    asset_id=asset_id, market_hash_name=market_hash_name, success=True,
                    seller_cents=seller_cents, buyer_cny=buyer_cny, message="ok"
                )

            be.client.sell_item_structured = MagicMock(side_effect=sell_with_switch)
            plan_id = be.preview_batch_relist({"mode": "overpriced"})["planId"]
            res = be.start_batch_relist({"mode": "overpriced", "planId": plan_id, "async_mode": False})
            # Status snapshot was cleared for the new account so old items are never exposed
            self.assertEqual(res["succeededItems"], [])
            self.assertEqual(res["results"], [])
            # Disk ledger recorded a1 under OLD steam_id, NOT new_sid
            with open(cfg.listed_assets_file, encoding="utf-8") as f:
                raw = json.load(f)
            entry_a1 = (raw.get("assets") or raw).get("a1")
            self.assertIsNotNone(entry_a1)
            self.assertEqual(entry_a1["steam_id"], old_sid)
            self.assertEqual(entry_a1["status"], "listed")

            # Also verify old job's _stop_with_message does NOT abort a newly started job's event
            old_evt = threading.Event()
            new_evt = threading.Event()
            be.batch_relist_coordinator._abort_event = new_evt
            be.batch_relist_coordinator._stop_with_message(1, old_evt, "old error")
            self.assertFalse(new_evt.is_set())

            # Race between _account_matches returning True and ledger write: active_steam_id changed concurrently
            with patch.object(be.batch_relist_coordinator, "_account_matches", return_value=True):
                be.listed_ledger.active_steam_id = new_sid
                be.batch_relist_coordinator._write_ledger_for_run(old_sid, "mark_listed", "a_race", h, 8696, 100.0, "ok")
            self.assertEqual(be.listed_ledger.listed["a_race"]["steam_id"], old_sid)

            # Empty start_steam_id must be rejected at start()
            with patch.object(be.client, "validate_session_credentials", return_value=(True, "")):
                be.config.steam_id = ""
                plan_id = be.preview_batch_relist({"mode": "overpriced"})["planId"]
                be.batch_relist_coordinator.account_guard = None
                res_no_sid = be.batch_relist_coordinator.start(be.active_market_listings, {}, mode="overpriced", plan_id=plan_id)
            self.assertFalse(res_no_sid["ok"])
            self.assertIn("SteamID", res_no_sid["message"])

    def test_p1_03_concurrent_start_barrier_enforces_mutual_exclusion(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(td)
            be = AppleDesktopBackend(cfg)
            be.client.wallet_trade_error = lambda: None  # synthetic CNY session
            be.inventory_sync.start = MagicMock(return_value=None)
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            h = "AK-47 | Redline"
            g = InventoryGroup(h, "AK-47 | 红线", 730, 2, False, "步枪", ["a_inv_1"], unit_buy_cost_cny=50.0)
            from src.pricing import SmartPricingEngine
            val = SmartPricingEngine(cfg).evaluate_item(
                g, [OrderTier(price_cny=100.0, tier_volume=5, cumulative_volume=5)], 90.0, []
            )
            be.valuations = [val]
            be.active_market_listings = [
                ActiveListing("6301", "a_lst_1", h, 130.0, listed_at=now_utc - timedelta(days=1), status="listed"),
            ]
            be._ensure_wallet_fee_synced = MagicMock()
            gate = threading.Event()
            be.client.cancel_market_listing = MagicMock(side_effect=lambda lid: (gate.wait(2), (True, "ok"))[1])
            be.client.sell_item_structured = MagicMock(
                side_effect=lambda asset_id, seller_cents, market_hash_name, buyer_cny, **kw: (
                    gate.wait(2),
                    SellResult(asset_id=asset_id, market_hash_name=market_hash_name, success=True,
                               seller_cents=seller_cents, buyer_cny=buyer_cny, message="ok"),
                )[1]
            )

            barrier = threading.Barrier(2)
            out = {}

            def run_sell():
                barrier.wait(timeout=3)
                out["sell"] = be.start_batch_sell(dict(be.preview_batch_sell(), async_mode=True))

            def run_relist():
                barrier.wait(timeout=3)
                plan_id = be.preview_batch_relist({"mode": "overpriced"})["planId"]
                out["relist"] = be.start_batch_relist({"mode": "overpriced", "planId": plan_id, "async_mode": True})

            t1 = threading.Thread(target=run_sell)
            t2 = threading.Thread(target=run_relist)
            t1.start(); t2.start()
            t1.join(timeout=5); t2.join(timeout=5)
            gate.set()
            # Wait briefly for whichever async worker started to finish
            deadline = time.time() + 3.0
            while (be.batch_coordinator.status()["running"] or be.batch_relist_coordinator.status()["running"]) and time.time() < deadline:
                time.sleep(0.02)
            started_count = sum(1 for k in ("sell", "relist") if out[k]["ok"] and out[k]["running"])
            rejected_count = sum(1 for k in ("sell", "relist") if not out[k]["ok"])
            self.assertEqual(started_count, 1)
            self.assertEqual(rejected_count, 1)

    def test_p1_04_and_p1_05_ledger_error_excluded_and_worker_exception_cleans_up(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(td)
            be = AppleDesktopBackend(cfg)
            be.client.wallet_trade_error = lambda: None  # synthetic CNY session
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            h = "AK-47 | Redline"
            be.active_market_listings = [
                ActiveListing("6401", "a1", h, 130.0, listed_at=now_utc - timedelta(days=1), status="listed"),
                ActiveListing("6402", "a2", h, 130.0, listed_at=now_utc - timedelta(days=1), status="listed"),
            ]
            be.valuations = [_make_val(h, "AK-47 | 红线", ask1=100.0)]
            be._ensure_wallet_fee_synced = MagicMock()
            be.client.cancel_market_listing = MagicMock(return_value=(True, "ok"))
            be.client.sell_item_structured = MagicMock(
                return_value=SellResult(asset_id="a1", market_hash_name=h, success=True, seller_cents=8696, buyer_cny=100.0, message="ok")
            )
            with patch.object(be.listed_ledger, "mark_listed", side_effect=OSError("disk full")):
                plan_id = be.preview_batch_relist({"mode": "overpriced"})["planId"]
                res = be.start_batch_relist({"mode": "overpriced", "planId": plan_id, "async_mode": False})
            self.assertTrue(res["aborted"])
            self.assertEqual(res["summary"]["repriced"], 0)
            self.assertEqual(res["summary"]["needsReconciliation"], 1)
            self.assertEqual(res["succeededItems"], [])

            # Unexpected worker exception still sets running=False, currentPhase="done"
            be2 = AppleDesktopBackend(_make_cfg(td))
            be2.client.wallet_trade_error = lambda: None  # synthetic CNY session
            be2.active_market_listings = [
                ActiveListing("6403", "a3", h, 130.0, listed_at=now_utc - timedelta(days=1), status="listed"),
            ]
            be2.valuations = [_make_val(h, "AK-47 | 红线", ask1=100.0)]
            be2._ensure_wallet_fee_synced = MagicMock()
            be2.batch_relist_coordinator.preflight_entry_check = MagicMock(side_effect=RuntimeError("boom"))
            plan_id = be2.preview_batch_relist({"mode": "overpriced"})["planId"]
            res2 = be2.start_batch_relist({"mode": "overpriced", "planId": plan_id, "async_mode": False})
            self.assertFalse(res2["running"])
            self.assertEqual(res2["currentPhase"], "done")
            self.assertTrue(res2["aborted"])
            self.assertIn("boom", res2["message"])

            # Account guard raising inside finally stage must STILL publish running=False & done
            be3 = AppleDesktopBackend(_make_cfg(td))
            be3.client.wallet_trade_error = lambda: None  # synthetic CNY session
            be3.active_market_listings = [
                ActiveListing("6404", "a4", h, 130.0, listed_at=now_utc - timedelta(days=1), status="listed"),
            ]
            be3.valuations = [_make_val(h, "AK-47 | 红线", ask1=100.0)]
            be3._ensure_wallet_fee_synced = MagicMock()
            be3.client.cancel_market_listing = MagicMock(return_value=(True, "ok"))
            be3.client.sell_item_structured = MagicMock(
                return_value=SellResult(asset_id="a4", market_hash_name=h, success=True, seller_cents=8696, buyer_cny=100.0, message="ok")
            )
            calls = {"n": 0}

            def flaky_guard():
                calls["n"] += 1
                if calls["n"] >= 5:
                    raise RuntimeError("guard failure in finally")
                return (0, cfg.steam_id)

            be3.batch_relist_coordinator.account_guard = flaky_guard
            plan_id = be3.preview_batch_relist({"mode": "overpriced"})["planId"]
            res3 = be3.start_batch_relist({"mode": "overpriced", "planId": plan_id, "async_mode": False})
            self.assertFalse(res3["running"])
            self.assertEqual(res3["currentPhase"], "done")

    def test_p1_06_and_p1_07_empty_listing_ids_appid_mismatch_and_http_400(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(td)
            be = AppleDesktopBackend(cfg)
            be.client.fetch_wallet_fee_info = MagicMock(return_value=None)
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            h_same = "Shared Skin"
            # Listing is Dota 2 (570), valuation is CS2 (730) -> must NOT cross-price
            be.active_market_listings = [
                ActiveListing("6501", "a1", h_same, 130.0, listed_at=now_utc - timedelta(days=1), status="listed", app_id=570),
                ActiveListing("6502", "a2", "AK-47 | Redline", 130.0, listed_at=now_utc - timedelta(days=1), status="listed", app_id=730),
            ]
            be.valuations = [
                _make_val(h_same, "CS2 同名", ask1=50.0, app_id=730),
                _make_val("AK-47 | Redline", "AK-47 | 红线", ask1=100.0, app_id=730),
            ]
            prev_all = be.preview_batch_relist({"mode": "recommended"})
            self.assertEqual(prev_all["listingIds"], ["6502"])  # 6501 skipped due to app_id mismatch
            # Explicit empty listingIds=[] -> 0 items
            prev_empty = be.preview_batch_relist({"mode": "recommended", "listingIds": []})
            self.assertEqual(prev_empty["total"], 0)
            res_empty = be.start_batch_relist({"mode": "recommended", "listingIds": [], "planId": prev_empty["planId"], "async_mode": False})
            self.assertEqual(res_empty["summary"]["total"], 0)

            # Listing with app_id=0, missing, float, inf, whitespace-padded, or Unicode digit must be skipped
            bad_app_listings = [
                SimpleNamespace(listing_id="6503", asset_id="a3", market_hash_name="AK-47 | Redline", buyer_pays_cny=130.0, listed_at=None, status="listed", app_id=0),
                SimpleNamespace(listing_id="6504", asset_id="a4", market_hash_name="AK-47 | Redline", buyer_pays_cny=130.0, listed_at=None, status="listed"),
                SimpleNamespace(listing_id="6505", asset_id="a5", market_hash_name="AK-47 | Redline", buyer_pays_cny=130.0, listed_at=None, status="listed", app_id=730.9),
                SimpleNamespace(listing_id="6506", asset_id="a6", market_hash_name="AK-47 | Redline", buyer_pays_cny=130.0, listed_at=None, status="listed", app_id=float("inf")),
                SimpleNamespace(listing_id="6507", asset_id="a7", market_hash_name="AK-47 | Redline", buyer_pays_cny=130.0, listed_at=None, status="listed", app_id=" 730 "),
                SimpleNamespace(listing_id="6508", asset_id="a8", market_hash_name="AK-47 | Redline", buyer_pays_cny=130.0, listed_at=None, status="listed", app_id="\u00b2"),
            ]
            bad_prev = be.batch_relist_coordinator.preview(
                bad_app_listings, {(730, "AK-47 | Redline"): _make_val("AK-47 | Redline", "AK-47 | 红线", ask1=100.0, app_id=730)}, mode="recommended"
            )
            self.assertEqual(bad_prev["total"], 0)
            self.assertEqual(bad_prev["skippedReasons"]["unactionable"], 6)

            server, port = create_apple_http_server(be, "127.0.0.1", 0)
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                for ep in ("/api/batch_relist/preview", "/api/batch_relist"):
                    for bad_ids in ("not-a-list", None):
                        req = urllib.request.Request(
                            f"http://127.0.0.1:{port}{ep}",
                            data=json.dumps({"mode": "recommended", "listingIds": bad_ids}).encode("utf-8"),
                            headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf_token},
                            method="POST",
                        )
                        with self.assertRaises(urllib.error.HTTPError) as ctx:
                            urllib.request.urlopen(req, timeout=5)
                        self.assertEqual(ctx.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
