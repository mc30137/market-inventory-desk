from __future__ import annotations

import datetime as dt
import json
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from src.apple_server import AppleDesktopBackend, create_apple_http_server
from src.listing_patrol_mixin import ActiveListing
from src.models import AppConfig, InventoryGroup, OrderTier, PricePoint


class TestSeamlessRefresh(unittest.TestCase):
    hash_a = "AK-47 | Redline (Field-Tested)"
    hash_b = "Kilowatt Case"
    hash_listed = "Revolution Case"

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        steam_id = "76561198123456789"
        self.config = AppConfig(
            steam_id=steam_id,
            steam_login_secure=f"{steam_id}||fake",
            session_id="fake-session",
            config_file=str(root / "config.json"),
            exclusion_file=str(root / "excluded_items.json"),
            listed_assets_file=str(root / "listed_assets.json"),
            purchase_ledger_file=str(root / "purchase_ledger.json"),
            inventory_cache_file=str(root / "inventory_cache.json"),
        )
        self.backend = AppleDesktopBackend(self.config)
        self.addCleanup(AppleDesktopBackend.join_background_workers, 3.0)
        client = self.backend.client
        self.request_text = self._patch(
            client, "request_text", side_effect=AssertionError("Unexpected network request")
        )
        self.orderbook = self._patch(
            client, "fetch_orderbook", return_value=([OrderTier(95.0, 10, 10)], 88.0)
        )
        self.overview = self._patch(client, "fetch_price_overview", return_value=95.0)
        self.history = self._patch(client, "fetch_history", return_value=self._curve(95.0))
        self._patch(client, "fetch_external_cash_price", return_value=None)
        self._patch(self.backend, "_ensure_wallet_fee_synced")

    def _patch(self, target, method, **kwargs):
        patcher = mock.patch.object(target, method, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    @staticmethod
    def _curve(price: float):
        now = dt.datetime.utcnow().replace(microsecond=0)
        return [
            PricePoint(now - dt.timedelta(hours=2), price, 40),
            PricePoint(now - dt.timedelta(hours=1), price, 55),
        ]

    @staticmethod
    def _group(hash_name: str, asset_id: str, *, excluded: bool = False) -> InventoryGroup:
        return InventoryGroup(
            market_hash_name=hash_name,
            market_name_cn=hash_name,
            app_id=730,
            context_id=2,
            is_commodity=(hash_name != TestSeamlessRefresh.hash_a),
            item_type="武器皮肤" if hash_name == TestSeamlessRefresh.hash_a else "武器箱",
            asset_ids=[asset_id] if asset_id else [],
            cooldown_asset_ids=[],
            excluded_self_use=excluded,
            unit_buy_cost_cny=50.0,
        )

    def _seed_valuation(
        self,
        hash_name: str,
        asset_id: str,
        ask1: float,
        price_age_sec: float,
        history_age_sec: float = 3600.0,
        *,
        excluded: bool = False,
        override_buyer: float = 0.0,
    ):
        grp = self._group(hash_name, asset_id, excluded=excluded)
        val = self.backend.engine.evaluate_item(
            grp, [OrderTier(ask1, 10, 10)], ask1 * 0.9, self._curve(ask1), None
        )
        now = time.time()
        val.cached_at = now - price_age_sec
        val.history_fetched_at = now - history_age_sec
        val.override_buyer_cny = override_buyer
        val.cost_is_estimated = False
        val.cost_source = "BUFF账单加权"
        return val

    def test_fetch_real_inventory_never_shrinks_existing_valuations_mid_sync(self) -> None:
        val_a = self._seed_valuation(self.hash_a, "a1", 80.0, price_age_sec=3600)
        val_b = self._seed_valuation(self.hash_b, "b1", 7.5, price_age_sec=3600)
        self.backend.snapshot_cache.sync_from_valuations([val_a, val_b])
        self.backend.valuations = [val_a, val_b]
        self.backend.data_source = "cache"

        observed_counts = []
        original_orderbook = self.orderbook

        def recording_orderbook(h: str, **kwargs):
            observed_counts.append(len(self.backend.valuations))
            return ([OrderTier(85.0, 10, 10)], 79.0)

        original_orderbook.side_effect = recording_orderbook
        self._patch(
            self.backend.client,
            "fetch_inventory_groups",
            return_value=[self._group(self.hash_a, "a1"), self._group(self.hash_b, "b1")],
        )
        self._patch(self.backend, "_start_background_listing_sync")

        ok, msg = self.backend.fetch_real_inventory(incremental=True)
        self.assertTrue(ok, msg)
        self.assertTrue(all(c >= 2 for c in observed_counts), observed_counts)
        self.assertEqual(len(self.backend.valuations), 2)

    def test_stale_listing_only_items_refresh_in_background_and_respect_ttl_and_429(self) -> None:
        stale_val = self._seed_valuation(
            self.hash_listed, "", 4.10, price_age_sec=3 * 3600, history_age_sec=600
        )
        self.backend.snapshot_cache.sync_from_valuations([stale_val])
        self.backend.active_market_listings = [
            ActiveListing("L1", "A1", self.hash_listed, 4.50)
        ]
        self.backend._rebuild_my_listing_valuations_from_sources(fetch_market_metrics=False)

        self.orderbook.return_value = ([OrderTier(5.25, 12, 12)], 4.90)
        self.backend._start_background_stale_listing_pricing()
        AppleDesktopBackend.join_background_workers(3.0)

        self.orderbook.assert_called_once_with(self.hash_listed, fast_mode=True)
        self.history.assert_not_called()
        updated = self.backend.my_listing_valuations[self.hash_listed]
        self.assertEqual(updated.metrics.ask1_cny, 5.25)
        with open(self.config.inventory_cache_file, encoding="utf-8") as handle:
            disk = json.load(handle)["valuations_by_app"]["730"][self.hash_listed]
        self.assertEqual(disk["metrics"]["ask1_cny"], 5.25)

        # Fresh cache -> zero requests
        self.orderbook.reset_mock()
        self.backend._start_background_stale_listing_pricing()
        AppleDesktopBackend.join_background_workers(3.0)
        self.orderbook.assert_not_called()

        # Market rate-limited -> zero requests even if stale
        stale_val.cached_at = time.time() - 7200
        self.backend.snapshot_cache.upsert_valuation(stale_val)
        self.backend.client._priceoverview_breaker_until = time.time() + 600
        self.backend._start_background_stale_listing_pricing()
        AppleDesktopBackend.join_background_workers(3.0)
        self.orderbook.assert_not_called()

    def test_refresh_item_quote_if_stale_respects_ttl_preserves_user_edits_and_single_flight(self) -> None:
        fresh_val = self._seed_valuation(self.hash_a, "a1", 80.0, price_age_sec=60)
        self.backend.snapshot_cache.sync_from_valuations([fresh_val])
        self.backend.valuations = [fresh_val]

        res_fresh = self.backend.refresh_item_quote_if_stale(self.hash_a)
        self.assertTrue(res_fresh["ok"])
        self.assertFalse(res_fresh["refreshed"])
        self.assertEqual(res_fresh["skippedReason"], "fresh")
        self.orderbook.assert_not_called()

        # Make price stale (>30m), keep history fresh (<12h) and user edits intact
        stale_val = self._seed_valuation(
            self.hash_a,
            "a1",
            80.0,
            price_age_sec=3600,
            history_age_sec=1200,
            excluded=True,
            override_buyer=102.5,
        )
        self.backend.snapshot_cache.sync_from_valuations([stale_val])
        self.backend.valuations = [stale_val]

        res_refreshed = self.backend.refresh_item_quote_if_stale(self.hash_a)
        self.assertTrue(res_refreshed["ok"])
        self.assertTrue(res_refreshed["refreshed"])
        self.assertEqual(res_refreshed["ask1"], 95.0)
        self.orderbook.assert_called_once_with(self.hash_a, fast_mode=True)
        self.history.assert_not_called()
        cur = self.backend.valuations[0]
        self.assertTrue(cur.group.excluded_self_use)
        self.assertEqual(cur.override_buyer_cny, 102.5)
        self.assertEqual(cur.group.unit_buy_cost_cny, 50.0)
        self.assertIn("dataRevision", res_refreshed["state"])

        # Busy lock -> skips cleanly
        self.orderbook.reset_mock()
        with self.backend._item_quote_lock:
            res_busy = self.backend.refresh_item_quote_if_stale(self.hash_a, force=True)
        self.assertTrue(res_busy["ok"])
        self.assertFalse(res_busy["refreshed"])
        self.assertEqual(res_busy["skippedReason"], "busy")
        self.orderbook.assert_not_called()

    def test_state_payload_exposes_revision_and_http_routes_work(self) -> None:
        val_a = self._seed_valuation(self.hash_a, "a1", 80.0, price_age_sec=3600, history_age_sec=600)
        self.backend.snapshot_cache.sync_from_valuations([val_a])
        self.backend.valuations = [val_a]

        s1 = self.backend.get_state_payload()
        self.assertIn("dataRevision", s1)
        self.assertEqual(s1["priceCacheTtlSec"], int(self.config.price_cache_ttl_sec))
        self.assertFalse(s1["backgroundMarketRefreshing"])

        server, port = create_apple_http_server(self.backend, host="127.0.0.1", port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # 1. /api/refresh_item_quote updates item & changes dataRevision
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/refresh_item_quote",
                data=json.dumps({"hashName": self.hash_a, "appId": 730}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf_token},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(body["ok"])
            self.assertTrue(body["refreshed"])
            self.assertNotEqual(body["state"]["dataRevision"], s1["dataRevision"])

            # 2. /api/fetch_inventory mode="smart" -> incremental=True & force_listing_sync=True
            with mock.patch.object(
                self.backend,
                "start_inventory_sync",
                return_value={"ok": True, "started": True},
            ) as start_sync:
                req2 = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/fetch_inventory",
                    data=json.dumps({"async_mode": True, "mode": "smart"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf_token},
                    method="POST",
                )
                with urllib.request.urlopen(req2, timeout=5) as resp2:
                    body2 = json.loads(resp2.read().decode("utf-8"))
                self.assertTrue(body2["ok"])
                start_sync.assert_called_once()
                self.assertTrue(start_sync.call_args.kwargs["incremental"])
                self.assertTrue(start_sync.call_args.kwargs["force_listing_sync"])
        finally:
            server.shutdown()
            server.server_close()

    def test_ui_html_and_bridge_contracts(self) -> None:
        root = Path(__file__).resolve().parents[1]
        html = (root / "ui" / "apple_stocks_ui.html").read_text(encoding="utf-8")
        for removed_id in (
            'id="btnStripTestConn"',
            'id="btnSyncMyListingsQuick"',
            'id="btnRefreshMyListingsBanner"',
            'id="btnSyncMyListingsDetail"',
        ):
            self.assertNotIn(removed_id, html)
        for required_token in (
            'id="btnPullRealInventory"',
            'id="btnRefreshMenuToggle"',
            'id="refreshActionMenu"',
            'id="btnFullRefreshMarket"',
            'id="detailQuoteFreshness"',
            "showInitialLoading = syncing && !hasData",
            "/api/refresh_item_quote",
        ):
            self.assertIn(required_token, html)

        server_py = (root / "src" / "apple_server.py").read_text(encoding="utf-8")
        self.assertIn("d.dataRevision", server_py)
        self.assertNotIn("Math.floor((d.inventorySync && d.inventorySync.elapsedSec)", server_py)


if __name__ == "__main__":
    unittest.main()
