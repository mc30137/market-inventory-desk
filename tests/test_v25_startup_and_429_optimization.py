#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Acceptance unit tests for v2.5 (startup + QueryMyListings 429 optimization).

Covers:
1. Cold startup with 100% cache hit reaches READY fast with 0 `fetching_market`
   progress callbacks (no more fake "正在分析第 23/23 款").
2. HTTP 429 on `QueryMyListings` uses fast_mode (1 attempt / 5.5s / 6s backoff),
   trips the 10-minute breaker and never falls back to the dead
   `/market/mylistings/render/` endpoint.
3. A second call inside the breaker window issues ZERO network requests.
4. `fetch_real_inventory` does not block on the listing sync; listing state is
   exposed separately via `listingSync`.
5. The persisted `active_listings_snapshot` is restored on startup and kept when
   Steam returns 429.
6. Tier-1 / Tier-2 split: a new 7-day-cooldown-only item is deferred to the
   background pricing worker instead of blocking startup.
"""

from __future__ import annotations

import datetime as dt
import os
import tempfile
import time
import unittest
import urllib.error
import http.client
from typing import Any, List
from unittest import mock

from src.apple_server import AppleDesktopBackend
from src.storage import PersistenceManager
from src.listing_patrol_mixin import ActiveListing
from src.models import (
    AppConfig,
    InventoryGroup,
    ItemValuation,
    OrderTier,
    PricePoint,
)
from src.pricing import SmartPricingEngine


def _make_group(
    hash_name: str,
    sellable_assets: List[str],
    cooldown_assets: List[str] | None = None,
    excluded: bool = False,
) -> InventoryGroup:
    return InventoryGroup(
        market_hash_name=hash_name,
        market_name_cn=hash_name,
        app_id=730,
        context_id=2,
        is_commodity=True,
        item_type="武器箱",
        asset_ids=list(sellable_assets),
        cooldown_asset_ids=list(cooldown_assets or []),
        excluded_self_use=excluded,
        unit_buy_cost_cny=3.50,
    )


def _make_valuation(
    cfg: AppConfig, group: InventoryGroup, ask1: float = 7.50
) -> ItemValuation:
    history = [
        PricePoint(dt.datetime(2026, 12, 1, 20, 0), ask1, 100),
        PricePoint(dt.datetime(2026, 12, 2, 20, 0), ask1, 120),
    ]
    return SmartPricingEngine(cfg).evaluate_item(
        group, [OrderTier(ask1, 20, 20)], round(ask1 * 0.92, 2), history, None
    )


class TestV25StartupAnd429Optimization(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.cfg = AppConfig(
            steam_id="76561198000000001",
            session_id="testsession1234567890abcd",
            steam_login_secure="76561198000000001%7C%7Cnon_jwt_valid_cookie",
            config_file=os.path.join(self.tmp_dir.name, "config.json"),
            exclusion_file=os.path.join(self.tmp_dir.name, "excluded_items.json"),
            purchase_ledger_file=os.path.join(self.tmp_dir.name, "purchase_ledger.json"),
            listed_assets_file=os.path.join(self.tmp_dir.name, "listed_assets.json"),
            cache_file=os.path.join(self.tmp_dir.name, "item_nameid_cache.json"),
            inventory_cache_file=os.path.join(self.tmp_dir.name, "inventory_cache.json"),
        )

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_steam_proxy_selection_and_persistence(self):
        backend = AppleDesktopBackend(self.cfg)
        target = "https://steamcommunity.com/market/"
        with mock.patch("urllib.request.getproxies", return_value={"https": "http://127.0.0.1:7897"}), \
                mock.patch("urllib.request.proxy_bypass", return_value=False), \
                mock.patch.object(http.client.HTTPSConnection, "connect", autospec=True,
                                  side_effect=RuntimeError("offline")) as connect:
            for payload, expected in [
                ({}, ("steamcommunity.com", 443)),
                ({"steam_direct": False}, ("127.0.0.1", 7897)),
                ({"steam_direct": True}, ("steamcommunity.com", 443)),
                ({"steam_direct": False, "proxy_url": "http://127.0.0.1:7890"}, ("127.0.0.1", 7890)),
                ({"proxy_url": ""}, ("127.0.0.1", 7897)),
            ]:
                backend.save_config_dict(payload)
                saved = PersistenceManager.load_config(self.cfg.config_file)
                self.assertEqual(saved.steam_direct, self.cfg.steam_direct)
                with self.assertRaisesRegex(RuntimeError, "offline"):
                    backend.client._build_opener().open(target)
                conn = connect.call_args.args[0]
                self.assertEqual((conn.host, conn.port), expected)
        with self.assertRaises(ValueError):
            backend.save_config_dict({"steam_direct": "false"})

    def test_uu_fallback_only_for_community_read_connect_failure(self):
        import ssl
        import urllib.request
        from src.steam_client import SteamClient
        client = SteamClient(self.cfg)
        target = "https://steamcommunity.com/market/"
        with mock.patch("urllib.request.getproxies", return_value={"https": "http://127.0.0.1:7897"}), \
                mock.patch("urllib.request.proxy_bypass", return_value=False), \
                mock.patch.object(http.client.HTTPSConnection, "connect", autospec=True) as conn:
            conn.side_effect = [ConnectionResetError(), RuntimeError("offline"), RuntimeError("offline")]
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError, "offline"):
                    client._build_opener().open(target)
            self.assertEqual([c.args[0].host for c in conn.call_args_list],
                             ["steamcommunity.com", "127.0.0.1", "127.0.0.1"])
            self.assertIn("7897", client.steam_route_label())
            for url, data, error, allow in [
                (target, b"post", ConnectionResetError(), True),
                (target, None, ssl.SSLCertVerificationError(), True),
                (target, None, ConnectionResetError(), False),
                ("https://example.org/", None, ConnectionResetError(), True),
            ]:
                conn.reset_mock()
                conn.side_effect = error
                client._system_read_until = 0
                self.cfg.steam_proxy_fallback = allow
                with self.assertRaises(urllib.error.URLError):
                    client._build_opener().open(urllib.request.Request(url, data=data))
                self.assertEqual(conn.call_count, 1)
                self.assertEqual(client._system_read_until, 0)

    def test_uu_fallback_reuses_proven_proxy_for_post_without_replay(self):
        import urllib.request
        from src.steam_client import SteamClient

        client = SteamClient(self.cfg)
        target = "https://steamcommunity.com/market/removelisting/123"
        with mock.patch("urllib.request.getproxies", return_value={"https": "http://127.0.0.1:7897"}), \
                mock.patch("urllib.request.proxy_bypass", return_value=False), \
                mock.patch.object(http.client.HTTPSConnection, "connect", autospec=True) as conn:
            # 1. GET direct fails -> switches to system proxy; _system_read_until > 0
            conn.side_effect = [ConnectionResetError(), RuntimeError("proxy_hit")]
            with self.assertRaisesRegex(RuntimeError, "proxy_hit"):
                client._build_opener().open("https://steamcommunity.com/market/")
            self.assertGreater(client._system_read_until, 0)
            self.assertEqual([c.args[0].host for c in conn.call_args_list], ["steamcommunity.com", "127.0.0.1"])

            # 2. POST reuses proven proxy in 1 call (zero direct attempt, zero replay)
            conn.reset_mock()
            conn.side_effect = RuntimeError("proxy_post_hit")
            with self.assertRaisesRegex(RuntimeError, "proxy_post_hit"):
                client._build_opener().open(urllib.request.Request(target, data=b"sessionid=1"))
            self.assertEqual([c.args[0].host for c in conn.call_args_list], ["127.0.0.1"])

            # 3. Even after _system_read_until expires, POST still uses proven proxy (> 0)
            client._system_read_until = time.monotonic() - 1.0
            conn.reset_mock()
            conn.side_effect = RuntimeError("proxy_post_hit2")
            with self.assertRaisesRegex(RuntimeError, "proxy_post_hit2"):
                client._build_opener().open(urllib.request.Request(target, data=b"sessionid=1"))
            self.assertEqual([c.args[0].host for c in conn.call_args_list], ["127.0.0.1"])

            # 4. When a subsequent GET succeeds directly, _system_read_until resets to 0.0 and POST returns to direct
            fake_resp = mock.Mock(code=200, status=200, msg="OK")
            with mock.patch.object(urllib.request.HTTPSHandler, "do_open", return_value=fake_resp):
                client._build_opener().open("https://steamcommunity.com/market/")
            self.assertEqual(client._system_read_until, 0.0)
            conn.reset_mock()
            conn.side_effect = RuntimeError("direct_post")
            with self.assertRaisesRegex(RuntimeError, "direct_post"):
                client._build_opener().open(urllib.request.Request(target, data=b"sessionid=1"))
            self.assertEqual([c.args[0].host for c in conn.call_args_list], ["steamcommunity.com"])

    def test_reprice_cancel_failure_surfaces_error_instead_of_green_zero(self):
        backend = AppleDesktopBackend(self.cfg)
        backend.client.wallet_trade_error = lambda: None  # synthetic CNY session
        backend.valuations = [
            backend.engine.evaluate_item(
                InventoryGroup("2020 RMR Contenders", "2020 RMR", 730, 2, True, "胶囊", []),
                [OrderTier(1.81, 10, 10)],
                1.70,
                [],
            )
        ]
        backend.active_market_listings = [
            ActiveListing(
                listing_id="L1",
                asset_id="A1",
                market_hash_name="2020 RMR Contenders",
                buyer_pays_cny=1.99,
                seller_receives_cny=1.74,
                status="listed",
                app_id=730,
            )
        ]
        with mock.patch.object(
            backend.client,
            "cancel_market_listing",
            return_value=(False, "撤单失败 (L1): 网络错误: WinError 10054"),
        ), mock.patch.object(backend, "_ensure_wallet_fee_synced"):
            rep = backend.reprice_or_cancel_my_listings(
                hash_name="2020 RMR Contenders",
                listing_ids=["L1"],
                action="reprice_to_ask1",
                target_buyer_cny=1.81,
            )
        self.assertFalse(rep["ok"])
        self.assertEqual(rep["cancelled"], 0)
        self.assertEqual(rep["repriced"], 0)
        self.assertNotIn("✅", rep["message"])
        self.assertIn("WinError 10054", rep["message"])
        self.assertTrue(rep["errors"])

    def test_errno2_get_retries_once_without_false_429(self):
        backend = AppleDesktopBackend(self.cfg)
        opener = mock.Mock()
        opener.open.side_effect = urllib.error.URLError(FileNotFoundError(2, "No such file or directory"))
        with mock.patch.object(backend.client, "_build_opener", return_value=opener), \
                mock.patch("time.sleep"), mock.patch.object(backend.client, "_throttle"):
            rep = backend.sync_my_active_listings()
        self.assertEqual(opener.open.call_count, 2)
        self.assertFalse(rep["rateLimited"])
        self.assertFalse(rep["ok"])
        self.assertIn("Errno 2", rep["message"])
        self.assertEqual(backend.client.listings_breaker_remaining_sec(), 0)
        self.assertFalse(backend.client.last_listings_fetch_complete)

    def test_network_failure_with_snapshot_is_visible_and_does_not_fetch_metrics(self):
        backend = AppleDesktopBackend(self.cfg)
        backend.active_market_listings = [ActiveListing(
            listing_id="10", asset_id="20", market_hash_name="Case", buyer_pays_cny=3.0
        )]
        for cause in ("网络错误: timed out", "超过最大重试次数", "网络错误: [Errno 429]"):
            with mock.patch.object(backend.client, "request_json", side_effect=RuntimeError(cause)) as req, \
                    mock.patch.object(backend, "_rebuild_my_listing_valuations_from_sources") as rebuild:
                rep = backend.sync_my_active_listings()
            self.assertEqual(req.call_count, 1)
            rebuild.assert_called_once_with(fetch_market_metrics=False)
            self.assertFalse(rep["rateLimited"])
            self.assertEqual(rep["totalListings"], 1)
            self.assertTrue(backend.listing_sync_state["usingCachedSnapshot"])
            self.assertEqual(backend.listing_sync_state["state"], "error")
            self.assertIn(cause, rep["message"])

    def test_refresh_and_proxy_change_preserve_real_429(self):
        backend = AppleDesktopBackend(self.cfg)
        with mock.patch.object(backend.client, "request_json", side_effect=RuntimeError("HTTP 429")) as req, \
                mock.patch.object(backend.client, "request_text", side_effect=RuntimeError("HTTP 429")) as req_txt:
            self.assertTrue(backend.sync_my_active_listings()["rateLimited"])
            backend.save_config_dict({"steam_direct": True})
            self.assertTrue(backend.sync_my_active_listings(force_probe=True)["rateLimited"])
            self.assertEqual(req.call_count, 1)
            self.assertEqual(req_txt.call_count, 1)

    def test_duplicate_sync_uses_existing_work(self):
        backend = AppleDesktopBackend(self.cfg)
        with backend._listing_request_lock, mock.patch.object(backend.client, "request_json") as req:
            self.assertTrue(backend.sync_my_active_listings()["inProgress"])
            req.assert_not_called()

    def test_1_cache_hit_cold_start_fast_and_no_fake_fetching_market(self) -> None:
        """Acceptance #1: 23/23 cached items reach READY fast with no false progress."""
        backend = AppleDesktopBackend(self.cfg)
        groups = [_make_group(f"Case #{i}", [f"a_{i}"]) for i in range(1, 24)]
        vals = [_make_valuation(self.cfg, g) for g in groups]
        backend.snapshot_cache.sync_from_valuations(vals)

        progress_events: list = []

        def record_progress(state: str, idx: int, total: int, name: str) -> None:
            progress_events.append((state, idx, total, name))

        t0 = time.time()
        with mock.patch.object(
            backend.client, "fetch_inventory_groups", return_value=groups
        ), mock.patch.object(
            backend, "_start_background_listing_sync"
        ) as bg_listing_sync:
            ok, msg = backend.fetch_real_inventory(
                progress_cb=record_progress, incremental=True
            )
        elapsed = time.time() - t0

        self.assertTrue(ok, msg)
        self.assertLess(elapsed, 1.5)
        self.assertEqual(progress_events, [])  # no fake "23/23" progress reports
        bg_listing_sync.assert_called_once()

    def test_2_and_3_429_fast_mode_breaker_and_zero_requests_afterwards(self) -> None:
        """Acceptance #2 & #3: 429 -> fast_mode, 10-min breaker, no legacy fallback."""
        backend = AppleDesktopBackend(self.cfg)
        called_urls: List[str] = []
        called_kwargs: List[dict] = []

        def fake_request_json(url: str, **kwargs: Any) -> Any:
            called_urls.append(url)
            called_kwargs.append(kwargs)
            raise RuntimeError("HTTP 429 (QueryMyListings)")

        with mock.patch.object(
            backend.client, "request_json", side_effect=fake_request_json
        ), mock.patch.object(
            backend.client, "request_text", side_effect=RuntimeError("HTTP 429 (activelistings)")
        ) as req_txt:
            with self.assertRaises(RuntimeError) as ctx:
                backend.client.fetch_my_active_listings()
            self.assertIn("429", str(ctx.exception))

            # Exactly one attempt per channel; must not hit /market/mylistings/render/ (404).
            self.assertEqual(len(called_urls), 1)
            self.assertEqual(req_txt.call_count, 1)
            self.assertIn("QueryMyListings", called_urls[0])
            self.assertEqual(called_kwargs[0].get("max_retries_override"), 1)
            self.assertEqual(called_kwargs[0].get("timeout_override"), 5.5)
            self.assertEqual(called_kwargs[0].get("backoff_429_override"), 6.0)
            self.assertFalse(backend.client._listings_channel_open())

            # Second call inside the 10-minute window: zero network requests.
            with self.assertRaises(RuntimeError):
                backend.client.fetch_my_active_listings()
            self.assertEqual(len(called_urls), 1)
            self.assertEqual(req_txt.call_count, 1)

    def test_4_and_scheme_c_cached_listings_survive_429(self) -> None:
        """Acceptance #4 & Scheme C: cached listings restore and survive a 429."""
        backend = AppleDesktopBackend(self.cfg)
        cached_listing = ActiveListing(
            listing_id="L100",
            asset_id="A100",
            market_hash_name="Kilowatt Case",
            buyer_pays_cny=7.80,
            seller_receives_cny=6.79,
            market_name_cn="千瓦武器箱",
            status="listed",
        )
        backend.snapshot_cache.save_active_listings([cached_listing])

        # Cold restart restores the persisted snapshot immediately.
        backend2 = AppleDesktopBackend(self.cfg)
        self.assertEqual(len(backend2.active_market_listings), 1)
        self.assertEqual(backend2.active_market_listings[0].listing_id, "L100")

        with mock.patch.object(
            backend2.client,
            "fetch_my_active_listings",
            side_effect=RuntimeError("HTTP 429 (QueryMyListings)"),
        ):
            rep = backend2.sync_my_active_listings(fetch_market_metrics=False)

        self.assertTrue(rep["rateLimited"])
        self.assertEqual(rep["totalListings"], 1)
        state = backend2.get_state_payload()
        self.assertEqual(state["myListedTotal"], 1)
        self.assertEqual(state["listingSync"]["state"], "rate_limited")
        self.assertTrue(state["listingSync"]["rateLimited"])

    def test_5_listing_sync_does_not_block_inventory_ready(self) -> None:
        """Acceptance #4 (decoupling): fetch_real_inventory returns without waiting."""
        backend = AppleDesktopBackend(self.cfg)
        groups = [_make_group("Kilowatt Case", ["s1"])]
        vals = [_make_valuation(self.cfg, g) for g in groups]
        backend.snapshot_cache.sync_from_valuations(vals)

        with mock.patch.object(
            backend.client, "fetch_inventory_groups", return_value=groups
        ), mock.patch.object(
            backend, "_start_background_listing_sync"
        ) as bg_listing_sync:
            t0 = time.time()
            ok, msg = backend.fetch_real_inventory(incremental=True)
            elapsed = time.time() - t0

        self.assertTrue(ok, msg)
        self.assertLess(elapsed, 1.5)
        bg_listing_sync.assert_called_once()

    def test_6_tier2_cooldown_only_items_deferred(self) -> None:
        """Tier-1 / Tier-2: a new 7-day-cooldown item must not block startup."""
        backend = AppleDesktopBackend(self.cfg)
        sellable_grp = _make_group("Kilowatt Case", ["s1"])
        cooldown_only_grp = _make_group(
            "Revolution Case", sellable_assets=[], cooldown_assets=["cd1"]
        )

        priced_in_foreground: List[str] = []

        def fake_orderbook(hash_name: str, **kwargs: Any):
            priced_in_foreground.append(hash_name)
            return [OrderTier(7.50, 10, 10)], 7.00

        with mock.patch.object(
            backend.client,
            "fetch_inventory_groups",
            return_value=[sellable_grp, cooldown_only_grp],
        ), mock.patch.object(
            backend.client, "fetch_orderbook", side_effect=fake_orderbook
        ), mock.patch.object(
            backend.client, "fetch_history", return_value=[]
        ), mock.patch.object(
            backend, "_ensure_wallet_fee_synced"
        ), mock.patch.object(
            backend, "_start_background_listing_sync"
        ), mock.patch.object(
            backend, "_start_background_tier2_pricing"
        ) as bg_tier2:
            ok, msg = backend.fetch_real_inventory(incremental=True)

        self.assertTrue(ok, msg)
        # Only the immediately sellable item hit the network in the foreground.
        self.assertEqual(priced_in_foreground, ["Kilowatt Case"])
        # The 7-day-cooldown-only item was handed to the background worker.
        bg_tier2.assert_called_once_with([(730, "Revolution Case")])
        self.assertEqual(len(backend.valuations), 2)


if __name__ == "__main__":
    unittest.main()
