#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline tests for src/listing_patrol_mixin.py (no real Steam traffic)."""

import datetime as dt
import os
import sys
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.listing_patrol_mixin import (  # noqa: E402
    ActiveListing,
    ListingPatrolMixin,
    patrol_decision,
)


class _Cfg:
    session_id = "abc123"


class _FakeClient(ListingPatrolMixin):
    """Records calls instead of hitting the network."""

    def wallet_trade_error(self):
        return None  # synthetic CNY session

    def __init__(self, pages):
        self.config = _Cfg()
        self._pages = list(pages)
        self.text_calls = []
        self.json_calls = []

    def request_json(self, url, **kwargs):
        self.json_calls.append((url, kwargs))
        return self._pages.pop(0) if self._pages else []

    def request_text(self, url, **kwargs):
        self.text_calls.append((url, kwargs))
        return '{"success": true}'


class TestPatrolDecision(unittest.TestCase):
    def test_pump_wins_over_age(self):
        cancel, reason = patrol_decision(dt.datetime.utcnow(), is_pump=True)
        self.assertTrue(cancel)
        self.assertIn("防卖飞", reason)

    def test_fresh_listing_is_kept(self):
        cancel, _ = patrol_decision(dt.datetime.utcnow() - dt.timedelta(days=1))
        self.assertFalse(cancel)

    def test_stale_listing_is_relisted(self):
        cancel, reason = patrol_decision(
            dt.datetime.utcnow() - dt.timedelta(days=8)
        )
        self.assertTrue(cancel)
        self.assertIn("未成交", reason)

    def test_missing_timestamp_is_kept(self):
        cancel, _ = patrol_decision(None)
        self.assertFalse(cancel)


class TestListingPatrolMixin(unittest.TestCase):
    def test_parses_render_payload(self):
        payload = [
            {
                "listingid": "5001",
                "price": 1234,
                "asset": {"id": "9001", "market_hash_name": "Kilowatt Case"},
            },
            {"success": 1, "num_active_listings": 1},
        ]
        client = _FakeClient([payload])
        listings = client.fetch_my_active_listings()
        self.assertEqual(len(listings), 1)
        self.assertEqual(listings[0].listing_id, "5001")
        self.assertEqual(listings[0].asset_id, "9001")
        self.assertEqual(listings[0].market_hash_name, "Kilowatt Case")
        self.assertAlmostEqual(listings[0].buyer_pays_cny, 12.34, places=2)

    def test_paginates_until_short_page(self):
        page1 = [
            {"listingid": str(i), "price": 100, "asset": {"id": str(i)}}
            for i in range(100)
        ]
        page2 = [{"listingid": "999", "price": 100, "asset": {"id": "x"}}]
        client = _FakeClient([page1, page2])
        listings = client.fetch_my_active_listings(count=100)
        self.assertEqual(len(listings), 101)
        self.assertEqual(len(client.json_calls), 2)

    def test_dedupes_repeated_listing_ids(self):
        row = {"listingid": "7", "price": 100, "asset": {"id": "1"}}
        client = _FakeClient([[row, row]])
        self.assertEqual(len(client.fetch_my_active_listings()), 1)

    def test_cancel_sends_sessionid_and_headers(self):
        client = _FakeClient([])
        ok, msg = client.cancel_market_listing("5001")
        self.assertTrue(ok, msg)
        url, kwargs = client.text_calls[0]
        self.assertTrue(url.endswith("/market/removelisting/5001"))
        self.assertEqual(kwargs["method"], "POST")
        self.assertEqual(kwargs["form_data"]["sessionid"], "abc123")
        self.assertEqual(
            kwargs["extra_headers"]["Origin"], "https://steamcommunity.com"
        )

    def test_cancel_without_sessionid_fails_fast(self):
        client = _FakeClient([])
        client.config.session_id = ""
        ok, msg = client.cancel_market_listing("1")
        self.assertFalse(ok)
        self.assertIn("sessionid", msg)
        self.assertEqual(client.text_calls, [])

    def test_patrol_only_cancels_pumped_or_stale(self):
        now = dt.datetime.utcnow()
        payload = [
            {
                "listingid": "a",
                "price": 100,
                "listing_time": int((now - dt.timedelta(days=1)).timestamp()),
                "asset": {"id": "1", "market_hash_name": "Kilowatt Case"},
            },
            {
                "listingid": "b",
                "price": 100,
                "listing_time": int((now - dt.timedelta(days=9)).timestamp()),
                "asset": {"id": "2", "market_hash_name": "Revolution Case"},
            },
            {
                "listingid": "c",
                "price": 100,
                "listing_time": int((now - dt.timedelta(days=1)).timestamp()),
                "asset": {"id": "3", "market_hash_name": "Paris 2023 Legends Sticker Capsule"},
            },
        ]
        client = _FakeClient([payload])
        done = client.cancel_stale_or_pumped(
            pump_hash_names=["Paris 2023 Legends Sticker Capsule"]
        )
        cancelled = {d[0] for d in done}
        self.assertEqual(cancelled, {"b", "c"})
        self.assertEqual(len(client.text_calls), 2)

    def test_age_days_property(self):
        item = ActiveListing("1", "2", "X", 1.0, dt.datetime.utcnow() - dt.timedelta(days=2))
        self.assertAlmostEqual(item.age_days, 2.0, delta=0.01)


if __name__ == "__main__":
    unittest.main(verbosity=2)
