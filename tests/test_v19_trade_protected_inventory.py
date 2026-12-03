#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
v1.9 trade-protected inventory tests
====================================
CS2 keeps 7-day trade-hold assets in `contextid=16` instead of `contextid=2`.
This asserts the dual-context merge and the schema-v3 self-use cleanup.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
import unittest
from typing import Any, Dict, List
from unittest import mock

import steam_autolister_gui as gui_mod
from src.storage import PersistenceManager


def _desc(classid: str, hash_name: str, item_type: str, marketable: int) -> Dict[str, Any]:
    return {
        "classid": classid,
        "instanceid": "0",
        "market_hash_name": hash_name,
        "market_name": hash_name,
        "commodity": 1 if ("Case" in hash_name or "Capsule" in hash_name) else 0,
        "marketable": marketable,
        "type": item_type,
        "cache_expiration": "2026-12-09 08:00:00",
    }


class TestTradeProtectedInventory(unittest.TestCase):
    def test_context16_assets_merge_as_protected_cooldown(self) -> None:
        cfg = gui_mod.AppConfig(steam_id="76561198123456789")
        client = gui_mod.SteamClient(cfg)

        normal = {
            "success": True,
            "descriptions": [_desc("c1", "Kilowatt Case", "武器箱", 1)],
            "assets": [{"assetid": "a1", "classid": "c1", "instanceid": "0"}],
        }
        protected = {
            "success": True,
            "descriptions": [
                _desc("c2", "Copenhagen 2024 Contenders Sticker Capsule", "胶囊", 0),
                _desc("c3", "Service Medal", "勋章", 0),
            ],
            "assets": [
                {"assetid": "p1", "classid": "c2", "instanceid": "0"},
                {"assetid": "p2", "classid": "c3", "instanceid": "0"},
                # Duplicated id across contexts must be counted only once.
                {"assetid": "a1", "classid": "c1", "instanceid": "0"},
            ],
        }

        def fake_request_json(url: str, **kwargs: Any) -> Dict[str, Any]:
            if "/730/16" in url:
                self.assertEqual(
                    kwargs.get("extra_headers", {}).get("Referer", ""),
                    "https://steamcommunity.com/profiles/76561198123456789/inventory/",
                )
                return protected
            return normal

        with mock.patch.object(client, "request_json", side_effect=fake_request_json):
            groups = client.fetch_inventory_groups(set(), {})

        by_hash = {g.market_hash_name: g for g in groups}
        self.assertIn("Kilowatt Case", by_hash)
        self.assertEqual(by_hash["Kilowatt Case"].asset_ids, ["a1"])
        self.assertEqual(by_hash["Kilowatt Case"].cooldown_quantity, 0)

        capsule = by_hash["Copenhagen 2024 Contenders Sticker Capsule"]
        self.assertEqual(capsule.asset_ids, [])
        self.assertEqual(capsule.cooldown_asset_ids, ["p1"])
        self.assertEqual(capsule.trade_protected_asset_ids, ["p1"])
        self.assertEqual(capsule.trade_protected_quantity, 1)
        self.assertTrue(capsule.cooldown_until)
        # Permanent non-marketable items must never be pulled in as cooldown.
        self.assertNotIn("Service Medal", by_hash)

        # Same release also bumps the self-use schema to v3: the leftover
        # program-generated list is cleared once, buy costs are preserved.
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "excluded_items.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "schema_version": 2,
                        "user_excluded_hashes": ["AK-47 | Vulcan", "★ Karambit | Fade"],
                        "user_excluded_asset_ids": [],
                        "buy_costs": {"AK-47 | Vulcan": 88.5},
                    },
                    f,
                )
            excluded, _incl, costs = PersistenceManager.load_tri_state_prefs(path)
            self.assertEqual(excluded, set())
            self.assertAlmostEqual(costs["AK-47 | Vulcan"], 88.5, places=2)

            with open(path, "r", encoding="utf-8") as f:
                migrated = json.load(f)
            self.assertEqual(migrated["schema_version"], 3)
            self.assertEqual(migrated["user_excluded_hashes"], [])
            self.assertEqual(
                migrated["legacy_cleared_hashes"],
                ["AK-47 | Vulcan", "★ Karambit | Fade"],
            )

            # A later explicit toggle must survive the next read.
            PersistenceManager.set_item_self_use("Gallery Case", True, path)
            excluded, _incl, _costs = PersistenceManager.load_tri_state_prefs(path)
            self.assertEqual(excluded, {"Gallery Case"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
