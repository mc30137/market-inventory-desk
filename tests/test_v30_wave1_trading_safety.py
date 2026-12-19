#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v3.0 Wave 1 trading-safety acceptance tests (offline, no Steam traffic)."""

import datetime as dt
import io
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
from unittest import mock

from src.apple_server import AppleDesktopBackend
from src.batch_sell_flow import BatchSellCoordinator
from src.buff_sync import BuffOrderSyncClient, PurchaseLedger, PurchaseOrderRecord
from src.listing_patrol_mixin import ActiveListing, ListingPatrolMixin, patrol_decision
from src.models import (
    AppConfig,
    InventoryGroup,
    OrderTier,
    PricePoint,
    SellResult,
)
from src.pricing import SmartPricingEngine
from src.steam_client import SteamClient
from src.storage import InventorySnapshotCache, ListedAssetLedger


def _make_group(asset_ids, excluded=False, cost=2.0, hash_name="Test Skin"):
    return InventoryGroup(
        market_hash_name=hash_name,
        market_name_cn=hash_name,
        app_id=730,
        context_id=2,
        is_commodity=True,
        item_type="rifle",
        asset_ids=list(asset_ids),
        cooldown_asset_ids=[],
        excluded_self_use=excluded,
        unit_buy_cost_cny=cost,
    )


def _make_valuation(asset_ids, ask1=5.0, cost=2.0, excluded=False, hash_name="Test Skin"):
    now = dt.datetime.utcnow()
    group = _make_group(asset_ids, excluded=excluded, cost=cost, hash_name=hash_name)
    tiers = [
        OrderTier(ask1, 10, 10),
        OrderTier(round(ask1 * 1.05, 2), 30, 40),
        OrderTier(round(ask1 * 1.15, 2), 80, 120),
    ]
    history = [
        PricePoint(
            timestamp=now - dt.timedelta(days=day),
            price_cny=round(ask1 * 0.98, 2),
            volume=20,
        )
        for day in range(1, 15)
    ]
    return SmartPricingEngine(AppConfig(min_price_cny=0.5)).evaluate_item(
        group, tiers, bid1=round(ask1 * 0.9, 2), history=history
    )


def _query_row(listing_id, asset_id, price=100, fee=15, currency=23):
    return {
        "listing": {
            "listingid": listing_id,
            "price": str(price),
            "fee": str(fee),
            "currencyid": str(currency),
        },
        "asset": {
            "id": asset_id,
            "appid": 730,
            "market_hash_name": "Test Skin",
            "market_name": "Test Skin",
            "commodity": 1,
        },
        "description": {
            "appid": 730,
            "market_hash_name": "Test Skin",
            "market_name": "Test Skin",
            "commodity": 1,
        },
        "market_low": 100,
    }


def _page(rows, total=None, more=None):
    data = {
        "eResult": 1,
        "rgItems": list(rows),
        "cTotal": len(rows) if total is None else int(total),
    }
    if more is not None:
        data["bMore"] = bool(more)
    return {"data": data}


class _Q:
    session_id = "testsession"
    app_id = 730
    currency = 23

    @staticmethod
    def get_enabled_app_ids():
        return [730]


class _FakePatrolClient(ListingPatrolMixin):
    def __init__(self, responses, ssr_payloads=None):
        self.config = _Q()
        self._responses = list(responses)
        self.calls = []
        self.ssr_payloads = ssr_payloads or {
            "active": {"eResult": 1, "rgItems": [], "cTotal": 0},
            "pendingconfirmation": {"eResult": 1, "rgItems": [], "cTotal": 0},
            "onhold": {"eResult": 1, "rgItems": [], "cTotal": 0},
        }

    def request_json(self, url, **kwargs):
        self.calls.append(url)
        if not self._responses:
            raise RuntimeError("unexpected extra request")
        nxt = self._responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    def _can_use_ssr_listings_fallback(self):
        return True

    def _request_listings_ssr_html(self, fast_mode=True):
        return "<html>ssr</html>"

    def _extract_ssr_listings_payloads(self, html_text):
        return self.ssr_payloads


def _sale(aid="A1", lid="L1", ts=1700000000000):
    return {
        "event_type": 3,
        "time_event": ts,
        "time_listing": ts - 1000,
        "listing": {
            "listingid": lid,
            "asset": {"id": aid, "appid": 730, "contextid": "2"},
        },
        "purchase": {"received_amount": 87, "received_currencyid": 23},
        "description": {"market_hash_name": "Test item", "appid": 730},
    }


def _history_page(items, total=None):
    return {"eResult": 1, "rgItems": list(items), "cTotal": len(items) if total is None else total}


class _Base(unittest.TestCase):
    def _temp_dir(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return temp.name

    def _make_backend(self):
        root = self._temp_dir()
        steam_id = "76561198123456789"
        cfg = AppConfig(
            steam_id=steam_id,
            steam_login_secure=f"{steam_id}||fake",
            session_id="fake-session",
            config_file=os.path.join(root, "config.json"),
            exclusion_file=os.path.join(root, "excluded_items.json"),
            listed_assets_file=os.path.join(root, "listed_assets.json"),
            purchase_ledger_file=os.path.join(root, "purchase_ledger.json"),
            inventory_cache_file=os.path.join(root, "inventory_cache.json"),
        )
        backend = AppleDesktopBackend(cfg)
        self.addCleanup(AppleDesktopBackend.join_background_workers, 1.0)
        return backend, cfg


class TestWave1TradingSafety(_Base):
    # -- P0-1 -----------------------------------------------------------
    def test_p01_fetch_price_overview_rejects_foreign_currency_and_accepts_cny(self):
        client = SteamClient(AppConfig(currency=23))
        client.request_json = mock.Mock()
        for payload in (
            {"success": True, "lowest_price": "$10.00 USD"},
            {"success": True, "lowest_price": "10,00€"},
            {"success": True, "lowest_price": "10.00"},
        ):
            client.request_json.return_value = payload
            with self.assertRaisesRegex(RuntimeError, "非 CNY"):
                client.fetch_price_overview("Kilowatt Case")

        client.request_json.return_value = {"success": True, "lowest_price": "¥ 12.50"}
        self.assertEqual(client.fetch_price_overview("Kilowatt Case"), 12.5)
        client.request_json.return_value = {"success": True, "lowest_price": "￥1,234.56"}
        self.assertEqual(client.fetch_price_overview("Kilowatt Case"), 1234.56)

    # -- P0-2 -----------------------------------------------------------
    def test_p02_sell_unknown_outcome_locks_unverified_in_all_callers(self):
        for status, text in ((0, "timed out"), (502, "Bad Gateway"), (200, "not-json")):
            client = SteamClient(AppConfig())
            client.wallet_trade_error = lambda: None  # synthetic CNY session
            with mock.patch.object(
                client, "validate_session_credentials", return_value=(True, "")
            ), mock.patch.object(
                client, "_post_form_with_status", return_value=(status, text)
            ):
                res = client.sell_item_structured("asset_x", 100, "Test Skin", 1.15)
            self.assertTrue(res.success is False)
            self.assertTrue(res.outcome_unknown, (status, text))

        root = self._temp_dir()
        ledger = ListedAssetLedger(os.path.join(root, "listed.json"))
        val = _make_valuation(["asset_0"], ask1=5.0)
        client = mock.Mock()
        client.validate_session_credentials.return_value = (True, "")
        client.sell_item_structured.side_effect = TimeoutError("timed out")
        coord = BatchSellCoordinator(client, ledger, AppConfig())
        snap = coord.start([val], "T1", True)
        self.assertEqual(snap["summary"]["unverified"], 1)
        self.assertEqual(ledger.get_status("asset_0"), ListedAssetLedger.STATUS_UNVERIFIED)
        self.assertTrue(ledger.is_blocked("asset_0"))

        backend, _ = self._make_backend()
        backend.client.wallet_trade_error = lambda: None  # synthetic CNY session
        h = "Test Skin"
        backend.valuations = [_make_valuation(["patrol_a1"], ask1=5.0)]
        listing = ActiveListing(
            "77001",
            "patrol_a1",
            h,
            6.0,
            listed_at=dt.datetime.utcnow() - dt.timedelta(days=30),
            market_low_cny=5.0,
        )
        backend.client.fetch_my_active_listings = mock.Mock(return_value=[listing])
        backend.client.cancel_market_listing = mock.Mock(return_value=(True, "已撤单"))
        backend.client.sell_item_structured = mock.Mock(side_effect=TimeoutError("timed out"))
        report = backend.run_deadline_and_pump_patrol(relist_after_cancel=True)
        self.assertTrue(report["ok"])
        self.assertEqual(
            backend.listed_ledger.get_status("patrol_a1"),
            ListedAssetLedger.STATUS_UNVERIFIED,
        )
        self.assertTrue(backend.listed_ledger.is_blocked("patrol_a1"))

        backend2, _ = self._make_backend()
        backend2.client.wallet_trade_error = lambda: None  # synthetic CNY session
        backend2._ensure_wallet_fee_synced = mock.Mock()
        backend2.valuations = [_make_valuation([], ask1=5.0, hash_name=h)]
        backend2.active_market_listings = [
            ActiveListing("88001", "reprice_a1", h, 5.0)
        ]
        backend2.client.cancel_market_listing = mock.Mock(return_value=(True, "已撤单"))
        backend2.client.sell_item_structured = mock.Mock(side_effect=TimeoutError("timed out"))
        res = backend2.reprice_or_cancel_my_listings(
            h, action="reprice_custom", target_buyer_cny=4.0
        )
        self.assertEqual(res["cancelled"], 1)
        self.assertEqual(
            backend2.listed_ledger.get_status("reprice_a1"),
            ListedAssetLedger.STATUS_UNVERIFIED,
        )
        self.assertTrue(backend2.listed_ledger.is_blocked("reprice_a1"))

    # -- P0-3 -----------------------------------------------------------
    def test_p03_write_requests_zero_replay_on_429_and_exact_cancel_status(self):
        cfg = AppConfig(max_retries=3, session_id="sid")
        client = SteamClient(cfg)
        client.wallet_trade_error = lambda: None  # synthetic CNY session
        opener = mock.Mock()
        http_429 = urllib.error.HTTPError(
            "https://steamcommunity.com/market/sellitem/",
            429,
            "Too Many Requests",
            {},
            io.BytesIO(b""),
        )
        opener.open.side_effect = http_429
        with mock.patch.object(client, "_build_opener", return_value=opener), \
                mock.patch.object(client, "_throttle"), \
                mock.patch("src.steam_client.time.sleep") as sleep_mock:
            status, _text = client._post_form_with_status(
                "https://steamcommunity.com/market/sellitem/", {"assetid": "1"}
            )
            self.assertEqual(status, 429)
            self.assertEqual(opener.open.call_count, 1)
            sleep_mock.assert_not_called()

            opener.open.reset_mock()
            with self.assertRaises(RuntimeError):
                client.request_text(
                    "https://steamcommunity.com/market/sellitem/",
                    method="POST",
                    form_data={"assetid": "1"},
                )
            self.assertEqual(opener.open.call_count, 1)
            sleep_mock.assert_not_called()

        cancel_client = SteamClient(AppConfig(session_id="sid"))
        cancel_client.wallet_trade_error = lambda: None  # synthetic CNY session
        listing_id = "123404567890123456"
        cancel_client.request_text = mock.Mock(
            side_effect=RuntimeError(
                f"HTTP 500 (https://steamcommunity.com/market/removelisting/{listing_id})"
            )
        )
        cancel_client._mutation_action = mock.Mock(return_value=1)
        ok, _msg = cancel_client.cancel_market_listing(listing_id)
        self.assertFalse(ok)
        cancel_client._mutation_action.assert_not_called()

        cancel_client.request_text.side_effect = RuntimeError(
            f"HTTP 404 (https://steamcommunity.com/market/removelisting/{listing_id})"
        )
        ok, _msg = cancel_client.cancel_market_listing(listing_id)
        self.assertTrue(ok)
        self.assertEqual(cancel_client._mutation_action.call_count, 1)

    # -- P0-4 -----------------------------------------------------------
    def test_p04_three_set_reconcile_truncation_empty_page_and_short_page_cursor(self):
        # (a) active truncation survives SSR fallback
        active_rows = [_query_row(f"L{i}", f"A{i}") for i in range(50)]
        ssr_active = {
            "eResult": 1,
            "rgItems": active_rows,
            "cTotal": 120,
            "bMore": True,
        }
        fake_a = _FakePatrolClient(
            [_page(active_rows, total=120, more=True), RuntimeError("HTTP 429 (pending)")],
            ssr_payloads={
                "active": ssr_active,
                "pendingconfirmation": {"eResult": 1, "rgItems": [], "cTotal": 0},
                "onhold": {"eResult": 1, "rgItems": [], "cTotal": 0},
            },
        )
        fake_a.fetch_my_active_listings(
            max_pages=1, include_secondary_categories=True
        )
        self.assertIs(fake_a.last_listings_categories_ok["active"], False)
        self.assertIs(fake_a.last_listings_fetch_complete, False)

        # (b) empty page while cursor < cTotal marks incomplete with cursor error
        page1 = [_query_row(f"L{i}", f"A{i}") for i in range(50)]
        fake_b = _FakePatrolClient(
            [_page(page1, total=80), _page([], total=80, more=False)]
        )
        fake_b.fetch_my_active_listings(
            include_secondary_categories=False
        )
        self.assertIs(fake_b.last_listings_fetch_complete, False)
        self.assertIn("游标 50", fake_b.last_listings_error)

        # (c) short page advances cursor by actual row count (30, not 50)
        short_rows = [_query_row(f"S{i}", f"SA{i}") for i in range(30)]
        rest_rows = [_query_row(f"T{i}", f"TA{i}") for i in range(30)]
        fake_c = _FakePatrolClient(
            [
                _page(short_rows, total=60, more=True),
                _page(rest_rows, total=60, more=False),
                _page([], total=0),
                _page([], total=0),
            ]
        )
        out = fake_c.fetch_my_active_listings(include_secondary_categories=True)
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(fake_c.calls[1]).query)
        qp = json.loads(qs["qp"][0])
        self.assertEqual(qp[:2], [30, 50])
        self.assertEqual(len(out), 60)
        self.assertIs(fake_c.last_listings_fetch_complete, True)

    # -- P0-5 -----------------------------------------------------------
    def test_p05_seamless_refresh_preserves_live_user_edits_and_bumps_tier2_gen_early(self):
        backend, cfg = self._make_backend()
        hash_a = "Test Skin"
        backend._ensure_wallet_fee_synced = mock.Mock()
        backend._start_background_listing_sync = mock.Mock()
        backend._start_background_tier2_pricing = mock.Mock()
        backend._start_background_stale_listing_pricing = mock.Mock()

        val_a = _make_valuation(["a1"], ask1=5.0, cost=10.0, excluded=False, hash_name=hash_a)
        val_a.cost_source = "BUFF账单加权"
        val_a.cost_is_estimated = False
        backend.valuations = [val_a]
        backend.data_source = "cache"

        gen_before = backend._tier2_generation
        observed = {}

        def orderbook_cb(h, **kwargs):
            observed["gen"] = backend._tier2_generation
            self.assertTrue(backend.toggle_self_use(hash_a, True))
            self.assertTrue(
                backend.update_item_cost(
                    hash_a, 88.0, override_buyer=120.0, sell_by_date="2026-12-30"
                )
            )
            return ([OrderTier(5.0, 10, 10)], 4.5)

        backend.client.fetch_inventory_groups = mock.Mock(
            return_value=[_make_group(["a1"], cost=10.0, hash_name=hash_a)]
        )
        backend.client.fetch_orderbook = mock.Mock(side_effect=orderbook_cb)
        backend.client.fetch_external_cash_price = mock.Mock(return_value=None)
        backend._resolve_history = mock.Mock(
            return_value=(val_a.metrics.history[:], time.time(), True)
        )

        ok, msg = backend.fetch_real_inventory(incremental=True)
        self.assertTrue(ok, msg)
        self.assertGreater(observed.get("gen", 0), gen_before)
        self.assertEqual(len(backend.valuations), 1)
        final = backend.valuations[0]
        self.assertTrue(final.group.excluded_self_use)
        self.assertEqual(final.group.unit_buy_cost_cny, 88.0)
        self.assertEqual(final.override_buyer_cny, 120.0)
        self.assertEqual(final.group.target_sell_by_date, "2026-12-30")
        with open(cfg.exclusion_file, "r", encoding="utf-8") as fh:
            disk = json.load(fh)
        self.assertEqual(disk["buy_costs"].get(hash_a), 88.0)
        self.assertIn(hash_a, set(disk.get("user_excluded_hashes") or []))

    # -- P1-4 -----------------------------------------------------------
    def test_p14_patrol_utc_local_clock_contract_and_cache_roundtrip(self):
        item = ActiveListing(
            "L1",
            "A1",
            "Test Skin",
            5.0,
            listed_at=dt.datetime(2026, 12, 15, 10, 0, 0),
        )
        for _ in range(3):
            item = ActiveListing.from_cache_dict(item.to_cache_dict())
        self.assertEqual(item.listed_at, dt.datetime(2026, 12, 15, 10, 0, 0))

        should_cancel, _reason = patrol_decision(
            listed_at=dt.datetime(2026, 12, 15, 10, 0, 0),
            now=dt.datetime(2026, 12, 15, 19, 0, 0),
            now_utc=dt.datetime(2026, 12, 15, 11, 0, 0),
            regime="BLEED",
            listed_buyer_cny=11.0,
            current_ask1_cny=10.0,
        )
        self.assertFalse(should_cancel)

    # -- P1-5 -----------------------------------------------------------
    def test_p15_rejects_synthetic_listing_ids_and_patrol_filters_non_listed(self):
        backend, _ = self._make_backend()
        backend.client.wallet_trade_error = lambda: None  # synthetic CNY session
        backend._ensure_wallet_fee_synced = mock.Mock()
        h = "Test Skin"
        backend.active_market_listings = [
            ActiveListing("", "a1", h, 5.0),
            ActiveListing("confirm_1", "a2", h, 5.0),
            ActiveListing("relisted_1", "a3", h, 5.0),
        ]
        backend.client.cancel_market_listing = mock.Mock()
        backend.client.sell_item_structured = mock.Mock()
        res = backend.reprice_or_cancel_my_listings(h, action="cancel_only")
        self.assertFalse(res["ok"])
        self.assertEqual(res["cancelled"], 0)
        backend.client.cancel_market_listing.assert_not_called()
        backend.client.sell_item_structured.assert_not_called()

        backend_b, _ = self._make_backend()
        backend_b.client.wallet_trade_error = lambda: None  # synthetic CNY session
        backend_b._ensure_wallet_fee_synced = mock.Mock()
        backend_b.valuations = [_make_valuation([], ask1=5.0, hash_name=h)]
        backend_b.active_market_listings = [
            ActiveListing("88001", "a4", h, 5.0)
        ]
        backend_b.client.cancel_market_listing = mock.Mock(return_value=(True, "已撤单"))
        backend_b.client.sell_item_structured = mock.Mock(
            return_value=SellResult(
                asset_id="a4",
                market_hash_name=h,
                success=True,
                seller_cents=100,
                buyer_cny=1.15,
                message="已上架",
            )
        )
        res_b = backend_b.reprice_or_cancel_my_listings(
            h, action="reprice_custom", target_buyer_cny=4.0
        )
        self.assertEqual(res_b["cancelled"], 1)
        self.assertEqual(res_b["repriced"], 1)
        self.assertFalse(
            any(
                str(getattr(x, "listing_id", "")).startswith("relisted_")
                for x in backend_b.active_market_listings
            )
        )

        backend_c, _ = self._make_backend()
        backend_c.client.wallet_trade_error = lambda: None  # synthetic CNY session
        now = dt.datetime.utcnow()
        stale = now - dt.timedelta(days=30)
        items = [
            ActiveListing("101", "A1", h, 5.0, listed_at=stale, status="listed"),
            ActiveListing("102", "A2", h, 5.0, listed_at=stale, status="pending_confirmation"),
            ActiveListing("103", "A3", h, 5.0, listed_at=stale, status="on_hold"),
        ]
        backend_c.active_market_listings = list(items)
        backend_c.client.fetch_my_active_listings = mock.Mock(return_value=list(items))
        backend_c.client.cancel_market_listing = mock.Mock(return_value=(True, "已撤单"))
        report = backend_c.run_deadline_and_pump_patrol()
        self.assertEqual(report["inspected"], 1)
        self.assertEqual(report["cancelled"], 1)
        self.assertNotIn(
            "101",
            {str(getattr(x, "listing_id", "")) for x in backend_c.active_market_listings},
        )
        self.assertNotIn(
            "101",
            {str(x.get("listing_id")) for x in backend_c.snapshot_cache.active_listings},
        )

    # -- P1-6 -----------------------------------------------------------
    def test_p16_sold_evidence_precedence_and_inventory_freshness_guard(self):
        root = self._temp_dir()
        ledger = ListedAssetLedger(os.path.join(root, "listed.json"))
        ledger.mark_unverified("A1", "Test item", 90, 1.03, listing_id="L_A1")
        stats = ledger.reconcile_unverified_with_sold_events(
            {"A1"}, set(), inventory_asset_ids={"A1"}
        )
        self.assertEqual(stats["resolved_sold"], 1)
        self.assertEqual(stats["returned_to_inventory"], 0)
        self.assertEqual(ledger.get_status("A1"), ListedAssetLedger.STATUS_SOLD)

        ledger.mark_unverified("A2", "Test item", 90, 1.03, listing_id="L_A2")
        ledger.listed["A2"]["listed_at"] = 2000.0
        for synced_at in (0.0, 1500.0):
            out = ledger.reconcile_unverified_with_sold_events(
                set(),
                set(),
                inventory_asset_ids={"A2"},
                inventory_synced_at=synced_at,
            )
            self.assertEqual(ledger.get_status("A2"), ListedAssetLedger.STATUS_UNVERIFIED)
            self.assertTrue(ledger.is_blocked("A2"))
            self.assertEqual(out["returned_to_inventory"], 0)
        out = ledger.reconcile_unverified_with_sold_events(
            set(),
            set(),
            inventory_asset_ids={"A2"},
            inventory_synced_at=2500.0,
        )
        self.assertEqual(out["returned_to_inventory"], 1)
        self.assertEqual(ledger.get_status("A2"), ListedAssetLedger.STATUS_CANCELLED)

    # -- P1-7 -----------------------------------------------------------
    def test_p17_sync_toctou_guard_and_batch_sell_double_check(self):
        backend, _ = self._make_backend()
        h = "Test Skin"
        sentinel = [{"listing_id": "CACHED"}]
        backend.snapshot_cache.active_listings = list(sentinel)

        def fake_fetch(*args, **kwargs):
            ledger = backend.listed_ledger
            ledger.mark_listed("NEW1", h, 100, 1.15, listing_id="L_NEW")
            with ledger._lock:
                ledger.listed["NEW1"]["updated_at"] = time.time() + 5.0
            with backend._active_listings_lock:
                backend.active_market_listings.append(
                    ActiveListing("L_NEW", "NEW1", h, 1.15)
                )
                backend._active_listings_revision += 1
            return []

        backend.client.fetch_my_active_listings = mock.Mock(side_effect=fake_fetch)
        backend.sync_my_active_listings(fetch_market_metrics=False, force_probe=True)
        self.assertEqual(backend.listed_ledger.get_status("NEW1"), ListedAssetLedger.STATUS_LISTED)
        self.assertIn(
            "L_NEW",
            {str(getattr(x, "listing_id", "")) for x in backend.active_market_listings},
        )
        self.assertEqual(backend.snapshot_cache.active_listings, sentinel)

        root = self._temp_dir()
        ledger = ListedAssetLedger(os.path.join(root, "listed_batch.json"))
        val = _make_valuation(["asset_0"], ask1=5.0)
        client = mock.Mock()
        client.validate_session_credentials.return_value = (True, "")
        client.sell_item_structured = mock.Mock(
            side_effect=AssertionError("must not call sell when blocked")
        )
        coord = BatchSellCoordinator(client, ledger, AppConfig())
        original_build = coord.build_plan

        def build_and_pend(*args, **kwargs):
            plan, skipped = original_build(*args, **kwargs)
            ledger.mark_pending("asset_0", h, 100, 1.15)
            return plan, skipped

        with mock.patch.object(coord, "build_plan", side_effect=build_and_pend):
            snap = coord.start([val], "T1", True)
        client.sell_item_structured.assert_not_called()
        self.assertEqual(snap["summary"]["skipped"], 1)
        self.assertTrue(snap["results"][0]["skipped"])

    # -- P1-8 -----------------------------------------------------------
    def test_p18_ledger_corrupt_backup_no_overwrite_and_purchase_ledger_safety(self):
        root = self._temp_dir()
        corrupt_path = os.path.join(root, "listed_assets.json")
        corrupt_text = "{not valid json"
        with open(corrupt_path, "w", encoding="utf-8") as fh:
            fh.write(corrupt_text)
        ledger = ListedAssetLedger(corrupt_path)
        self.assertTrue(ledger.load_corrupted)
        backup_files = [
            f
            for f in os.listdir(root)
            if f.startswith("listed_assets.json.corrupt.") and f.endswith(".bak")
        ]
        self.assertGreaterEqual(len(backup_files), 1)
        self.assertTrue(os.path.exists(ledger.corrupt_backup_path))
        with self.assertRaises(RuntimeError):
            ledger.save()
        with open(corrupt_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), corrupt_text)

        purchase_path = os.path.join(root, "purchase_ledger.json")
        with open(purchase_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "orders": {
                        "dirty": {
                            "order_id": "dirty",
                            "market_hash_name": "Dirty Skin",
                            "market_name_cn": "脏",
                            "unit_price_cny": "bad",
                            "quantity": 1,
                            "purchased_at": 1700000000,
                        },
                        "good": {
                            "order_id": "good",
                            "market_hash_name": "Good Skin",
                            "market_name_cn": "好",
                            "unit_price_cny": 10.25,
                            "quantity": 2,
                            "purchased_at": 1700000001,
                        },
                    }
                },
                fh,
            )
        purchase = PurchaseLedger(purchase_path)
        self.assertEqual(purchase.order_count(), 1)
        self.assertTrue(purchase.has_order("good"))
        errors = []

        def add_worker(tid):
            try:
                for i in range(25):
                    purchase.add_order(
                        PurchaseOrderRecord(
                            order_id=f"t{tid}-{i}",
                            market_hash_name="Good Skin",
                            market_name_cn="好",
                            unit_price_cny=10.0 + i * 0.01,
                            quantity=1,
                            purchased_at=1700000100 + i,
                        )
                    )
                    purchase.compute_weighted_unit_cost(
                        "Good Skin", "好", 2, fallback_cost=9.0
                    )
                    if i % 5 == 0:
                        purchase.save()
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)

        threads = [threading.Thread(target=add_worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(purchase.order_count(), 1 + 4 * 25)

        sync_path = os.path.join(root, "buff_orders.json")
        sync_ledger = PurchaseLedger(sync_path)
        buff = BuffOrderSyncClient(sync_ledger)
        dirty_row = {
            "id": "d1",
            "state": "SUCCESS",
            "price": "bad",
            "num": 1,
            "created_at": 1700000000,
            "goods_id": "g1",
        }
        good_row = {
            "id": "ok1",
            "state": "SUCCESS",
            "price": 12.5,
            "num": 2,
            "created_at": 1700000001,
            "goods_id": "g2",
        }

        def fetch_page(page_num):
            return {
                "code": "OK",
                "data": {
                    "items": [dirty_row, good_row],
                    "goods_infos": {
                        "g1": {"market_hash_name": "Dirty Skin", "name": "脏"},
                        "g2": {"market_hash_name": "Good Skin", "name": "好"},
                    },
                },
            }

        added, _msg = buff.sync_recent_buy_orders(max_pages=1, fetch_page_fn=fetch_page)
        self.assertEqual(added, 1)
        self.assertEqual(sync_ledger.order_count(), 1)
        self.assertTrue(sync_ledger.has_order("ok1"))
        restored = PurchaseLedger(sync_path)
        self.assertEqual(restored.order_count(), 1)
        self.assertTrue(restored.has_order("ok1"))

    # -- P2-4 -----------------------------------------------------------
    def test_p24_sale_history_keeps_partial_on_ssr_error_and_cache_lock_safety(self):
        client = SteamClient(AppConfig(steam_id="test-account"))
        client.request_json = mock.Mock()
        client.request_text = mock.Mock()
        rows = [_sale("A1", "L1", 1700000000000)] + [
            {"event_type": 2, "time_event": 1700000000000 - i} for i in range(2, 51)
        ]

        client.request_json.side_effect = [
            _history_page(rows, total=100),
            RuntimeError("HTTP 429"),
        ]
        client.request_text.side_effect = [RuntimeError("网络错误: timed out")]
        result = client.fetch_market_sale_history(max_pages=5)
        self.assertTrue(result["ok"])
        self.assertFalse(result["complete"])
        self.assertEqual(result["sold_asset_ids"], {"A1"})
        self.assertEqual(result["events_scanned"], 50)

        client._sale_history_breaker_until = 0.0
        client._sale_history_ssr_breaker_until = 0.0
        client.request_json.reset_mock()
        client.request_text.reset_mock()
        client.request_json.side_effect = [
            _history_page(rows, total=100),
            RuntimeError("HTTP 429"),
        ]
        client.request_text.side_effect = [RuntimeError("HTTP 401 (history)")]
        with self.assertRaises(RuntimeError):
            client.fetch_market_sale_history(max_pages=5)

        root = self._temp_dir()
        ledger = ListedAssetLedger(os.path.join(root, "listed_conc.json"))
        cache = InventorySnapshotCache(os.path.join(root, "cache_conc.json"), "test-account")
        val = _make_valuation(["a1"], ask1=5.0)
        errors = []

        def ledger_worker(idx):
            try:
                for i in range(20):
                    ledger.mark_listed(f"a{idx}-{i}", "Test Skin", 100, 1.15)
                    ledger.snapshot_entries()
                    ledger.get_status(f"a{idx}-{i}")
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)

        def cache_worker():
            try:
                for _ in range(20):
                    cache.compute_diff(
                        [val.group], price_ttl_sec=60, cooldown_price_ttl_sec=60
                    )
                    cache.upsert_valuation(val)
                    cache.snapshot_valuations()
                    cache.get_asset_ids_snapshot()
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)

        threads = [
            threading.Thread(target=ledger_worker, args=(0,)),
            threading.Thread(target=ledger_worker, args=(1,)),
            threading.Thread(target=cache_worker),
            threading.Thread(target=cache_worker),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
