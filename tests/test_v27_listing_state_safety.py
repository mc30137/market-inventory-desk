#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.7 listing state safety acceptance tests (offline, no Steam traffic)."""

import datetime as dt
import json
import os
import tempfile
import unittest
from unittest import mock

from src.apple_server import AppleDesktopBackend
from src.listing_patrol_mixin import ActiveListing, ListingPatrolMixin
from src.models import (
    AppConfig,
    InventoryGroup,
    OrderTier,
    PricePoint,
)
from src.pricing import SmartPricingEngine
from src.storage import ListedAssetLedger


class _Cfg:
    session_id = "testsession"
    app_id = 730


class _QueryClient(ListingPatrolMixin):
    """Minimal fake transport for the real QueryMyListings parser."""

    def __init__(self, pages=None, fail_category=""):
        self.config = _Cfg()
        self.pages = list(pages or [])
        self.fail_category = fail_category
        self.json_calls = []

    def request_json(self, url, **kwargs):
        self.json_calls.append((url, kwargs))
        if self.fail_category and self.fail_category in url:
            raise RuntimeError("429 rate limit from Steam")
        if not self.pages:
            raise RuntimeError("no fake page")
        return self.pages.pop(0)


def _query_payload(rows, category="active"):
    return {
        "eResult": 1,
        "rgListings": rows,
        "bMore": False,
        "category": category,
    }


def _active_row(listing_id="L1", asset_id="A1", price=100, currency=23):
    return {
        "listing": {
            "listingid": listing_id,
            "price": price,
            "steam_fee": 10,
            "publisher_fee": 5,
            "currencyid": currency,
        },
        "asset": {
            "id": asset_id,
            "appid": 730,
            "market_hash_name": "Test Skin",
            "market_name": "测试皮肤",
            "type": "Rifle",
            "commodity": 1,
        },
        "market_low": 200,
    }


def _make_valuation(asset_ids, cooldown_ids=(), ask1=5.0):
    now = dt.datetime.utcnow()
    group = InventoryGroup(
        market_hash_name="Test Skin",
        market_name_cn="测试皮肤",
        app_id=730,
        context_id=2,
        is_commodity=True,
        item_type="rifle",
        asset_ids=list(asset_ids),
        cooldown_asset_ids=list(cooldown_ids),
        unit_buy_cost_cny=2.0,
    )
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
        for day in range(14)
    ]
    return SmartPricingEngine(AppConfig(min_price_cny=0.5)).evaluate_item(
        group, tiers, bid1=round(ask1 * 0.9, 2), history=history
    )


class _LedgerTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.ledger_path = os.path.join(self.tempdir.name, "listed_assets.json")
        self.ledger = ListedAssetLedger(self.ledger_path)

    def tearDown(self):
        self.tempdir.cleanup()


class TestV27LedgerSafety(_LedgerTest):
    def test_stale_pending_is_blocked_without_mutating_status(self):
        self.ledger.mark_pending("p1", "Test Skin", 100, 1.15)
        self.ledger.listed["p1"]["updated_at"] = 1.0
        self.assertTrue(self.ledger.is_pending_stale("p1", pending_ttl_sec=60))
        self.assertIn("p1", self.ledger.get_blocked_asset_ids(pending_ttl_sec=60))
        self.assertEqual(
            self.ledger.get_status("p1"),
            ListedAssetLedger.STATUS_PENDING_CONFIRMATION,
        )

    def test_incomplete_reconcile_never_cancels_listed_or_pending(self):
        self.ledger.mark_listed("a1", "Test Skin", 100, 1.15)
        self.ledger.mark_pending("p1", "Test Skin", 100, 1.15)
        self.ledger.reconcile_active_listings(
            set(), pending_asset_ids=set(), complete=False
        )
        self.assertEqual(self.ledger.get_status("a1"), ListedAssetLedger.STATUS_LISTED)
        self.assertEqual(
            self.ledger.get_status("p1"),
            ListedAssetLedger.STATUS_PENDING_CONFIRMATION,
        )

    def test_pending_is_not_promoted_when_active_and_pending_are_mixed(self):
        self.ledger.mark_pending("p1", "Test Skin", 100, 1.15)
        self.ledger.reconcile_active_listings(
            {"p1"}, pending_asset_ids={"p1"}, complete=True
        )
        self.assertEqual(
            self.ledger.get_status("p1"),
            ListedAssetLedger.STATUS_PENDING_CONFIRMATION,
        )

    def test_complete_empty_requires_all_three_sets_and_inventory(self):
        self.ledger.mark_listed("a1", "Test Skin", 100, 1.15)
        self.ledger.mark_pending("p1", "Test Skin", 100, 1.15)
        # Incomplete: zero deletions.
        self.ledger.reconcile_active_listings(
            set(), pending_asset_ids=set(), complete=False, inventory_asset_ids=set()
        )
        self.assertEqual(self.ledger.get_status("a1"), ListedAssetLedger.STATUS_LISTED)
        # Complete, absent from all three, absent from backpack -> listed cancel,
        # pending becomes unverified (never silently released).
        self.ledger.reconcile_active_listings(
            set(), pending_asset_ids=set(), complete=True, inventory_asset_ids=set()
        )
        self.assertEqual(self.ledger.get_status("a1"), ListedAssetLedger.STATUS_CANCELLED)
        self.assertEqual(
            self.ledger.get_status("p1"), ListedAssetLedger.STATUS_UNVERIFIED
        )
        self.assertIn("p1", self.ledger.get_blocked_asset_ids())

    def test_migration_splits_false_timeout_cancellations(self):
        for aid in ("p1", "p2"):
            self.ledger.mark_listed(aid, "Test Skin", 100, 1.15)
            self.ledger.listed[aid]["status"] = ListedAssetLedger.STATUS_CANCELLED
            self.ledger.listed[aid]["message"] = "待手机确认超时，已释放回可售池"
        self.ledger.save()

        migrated = self.ledger.migrate_false_timeout_cancellations({"p1"})
        self.assertEqual(migrated, 2)
        self.assertEqual(self.ledger.get_status("p1"), ListedAssetLedger.STATUS_CANCELLED)
        self.assertNotIn("p1", self.ledger.get_blocked_asset_ids())
        self.assertEqual(
            self.ledger.get_status("p2"), ListedAssetLedger.STATUS_UNVERIFIED
        )
        self.assertIn("p2", self.ledger.get_blocked_asset_ids())


class TestV27SteamParsing(unittest.TestCase):
    def test_currency_2023_is_cny_not_zero(self):
        client = _QueryClient([_query_payload([_active_row(currency=2023)])])
        parsed, more = client._parse_query_action_listings_response(
            _query_payload([_active_row(currency=2023)]), "active"
        )
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].buyer_pays_cny, 1.15)
        self.assertFalse(more)

    def test_query_without_secondary_categories_is_never_complete(self):
        client = _QueryClient([_query_payload([_active_row()])])
        listings = client.fetch_my_active_listings(
            include_secondary_categories=False
        )
        self.assertEqual(len(listings), 1)
        self.assertFalse(client.last_listings_fetch_complete)
        self.assertTrue(client.last_listings_categories_ok["active"])
        self.assertFalse(client.last_listings_categories_ok["pendingconfirmation"])

    def test_pending_429_aborts_secondary_pass_and_keeps_partial(self):
        client = _QueryClient(
            [_query_payload([_active_row()])],
            fail_category="pendingconfirmation",
        )
        listings = client.fetch_my_active_listings(
            include_secondary_categories=True
        )
        self.assertEqual(len(listings), 1)
        self.assertFalse(client.last_listings_fetch_complete)
        urls = " ".join(u for u, _ in client.json_calls)
        self.assertIn("pendingconfirmation", urls)
        self.assertNotIn("onhold", urls)
        self.assertIn("429", client.last_listings_error)


class TestV27BackendState(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.cfg = AppConfig(
            steam_id="",
            session_id="",
            steam_login_secure="",
            listed_assets_file=os.path.join(self.tempdir.name, "listed_assets.json"),
            purchase_ledger_file=os.path.join(
                self.tempdir.name, "purchase_ledger.json"
            ),
            inventory_cache_file=os.path.join(self.tempdir.name, "inventory_cache.json"),
        )
        self.backend = AppleDesktopBackend(self.cfg)

    def tearDown(self):
        self.tempdir.cleanup()

    def test_listed_plus_cooldown_is_not_labelled_cooldown_only(self):
        val = _make_valuation(["a1", "a2", "a3", "a4"], ["c1"])
        self.backend.valuations = [val]
        for aid in ("a1", "a2", "a3", "a4"):
            self.backend.listed_ledger.mark_listed(aid, "Test Skin", 100, 1.15)
        item = self.backend.get_state_payload()["items"][0]
        self.assertEqual(item["quantity"], 0)
        self.assertEqual(item["backpackQuantity"], 0)
        self.assertEqual(item["listedQuantity"], 4)
        self.assertEqual(item["cooldownQuantity"], 1)
        self.assertEqual(item["notSellableReason"], "ledger_blocked")
        self.assertIn("在售 4", item["notSellableText"])
        self.assertIn("冷却 1", item["notSellableText"])

    def test_full_inventory_sync_with_incomplete_empty_keeps_snapshot(self):
        self.backend.config.steam_login_secure = "cookie"
        self.backend.config.session_id = "session"
        self.backend.listed_ledger.mark_pending("p1", "Test Skin", 100, 1.15)
        old = ActiveListing("L1", "p1", "Test Skin", 1.15, dt.datetime.utcnow())
        self.backend.active_market_listings = [old]
        with mock.patch(
            "src.apple_server.is_steam_cookie_expired", return_value=False
        ), mock.patch.object(
            self.backend.client, "fetch_my_active_listings", return_value=[]
        ):
            self.backend.client.last_listings_fetch_complete = False
            result = self.backend.sync_my_active_listings(fetch_market_metrics=False)
        self.assertTrue(result["ok"])
        self.assertTrue(result.get("partial"))
        self.assertEqual(len(self.backend.active_market_listings), 1)
        self.assertEqual(
            self.backend.listed_ledger.get_status("p1"),
            ListedAssetLedger.STATUS_PENDING_CONFIRMATION,
        )

    def test_t1_anchor_premium_is_not_flagged_overpriced(self):
        cache = {
            "Test Skin": [
                {
                    "listingId": "L1",
                    "assetId": "a1",
                    "hashName": "Test Skin",
                    "cnName": "测试皮肤",
                    "buyerCny": 2.13,
                    "sellerNetCny": 1.85,
                    "status": "listed",
                },
                {
                    "listingId": "L2",
                    "assetId": "a2",
                    "hashName": "Test Skin",
                    "cnName": "测试皮肤",
                    "buyerCny": 2.39,
                    "sellerNetCny": 2.03,
                    "status": "listed",
                },
            ]
        }
        summary = self.backend._build_my_listing_summary(
            "Test Skin",
            current_ask1_cny=1.97,
            t1_buyer_cny=2.13,
            by_hash_cache=cache,
        )
        tiers = {t["buyerCny"]: t for t in summary["myListingTiers"]}
        self.assertFalse(tiers[2.13]["isOverpriced"])
        self.assertEqual(tiers[2.13]["diagnosisLevel"], "strategy_premium")
        self.assertTrue(tiers[2.39]["isOverpriced"])
        self.assertEqual(summary["myOverpricedCount"], 1)

    def test_pending_tier_is_not_overpriced_and_has_no_price_hint(self):
        cache = {
            "Test Skin": [
                {
                    "listingId": "L1",
                    "assetId": "p1",
                    "hashName": "Test Skin",
                    "cnName": "测试皮肤",
                    "buyerCny": 2.2,
                    "sellerNetCny": 1.9,
                    "status": "pending_confirmation",
                }
            ]
        }
        summary = self.backend._build_my_listing_summary(
            "Test Skin", current_ask1_cny=1.97, t1_buyer_cny=2.13, by_hash_cache=cache
        )
        self.assertEqual(summary["myPendingCount"], 1)
        self.assertEqual(summary["myOverpricedCount"], 0)
        self.assertEqual(summary["myListingTiers"][0]["diagnosisLevel"], "pending")


class TestV27FrontendWiring(unittest.TestCase):
    def test_ui_does_not_render_generic_no_stock_message(self):
        path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "ui",
            "apple_stocks_ui.html",
        )
        with open(path, "r", encoding="utf-8") as f:
            html = f.read()
        self.assertIn("ledgerOpenCnt === 0", html)
        self.assertIn("item.notSellableText", html)
        self.assertNotIn("暂无可售数量（可能已被台账标记为待确认/已上架", html)
        self.assertIn("myUnverifiedCount", html)


if __name__ == "__main__":
    unittest.main()
