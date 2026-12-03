#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Architecture guard test for multi-agent modular repository structure.
Ensures `steam_autolister_gui.py` remains a lightweight facade (< 400 lines)
and all `src.*` domain modules can be imported independently.
"""

import os
import unittest

import steam_autolister_gui as facade
from src import (
    apple_server,
    buff_sync,
    listing_patrol_mixin,
    models,
    pricing,
    steam_client,
    storage,
    tk_legacy_gui,
)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestModularArchitecture(unittest.TestCase):
    def test_entrypoint_facade_remains_lightweight(self) -> None:
        facade_path = os.path.join(PROJECT_ROOT, "steam_autolister_gui.py")
        with open(facade_path, "r", encoding="utf-8") as f:
            line_count = len(f.readlines())
        self.assertLess(
            line_count,
            400,
            f"steam_autolister_gui.py grew to {line_count} lines! Keep business logic inside src/*.py modules.",
        )

    def test_facade_reexports_match_domain_modules(self) -> None:
        self.assertIs(facade.AppConfig, models.AppConfig)
        self.assertIs(facade.SteamFeeCalculator, models.SteamFeeCalculator)
        self.assertIs(facade.SmartPricingEngine, pricing.SmartPricingEngine)
        self.assertIs(facade.PersistenceManager, storage.PersistenceManager)
        self.assertIs(facade.ListedAssetLedger, storage.ListedAssetLedger)
        self.assertIs(facade.SteamClient, steam_client.SteamClient)
        self.assertIs(facade.BuffOrderSyncClient, buff_sync.BuffOrderSyncClient)
        self.assertIs(facade.ListingPatrolMixin, listing_patrol_mixin.ListingPatrolMixin)
        self.assertIs(facade.AppleDesktopBackend, apple_server.AppleDesktopBackend)
        self.assertIs(facade.SteamAutoListerApp, tk_legacy_gui.SteamAutoListerApp)

    def test_agents_md_and_current_status_exist(self) -> None:
        self.assertTrue(os.path.exists(os.path.join(PROJECT_ROOT, "AGENTS.md")))
        self.assertTrue(os.path.exists(os.path.join(PROJECT_ROOT, "README.md")))
        self.assertTrue(os.path.exists(os.path.join(PROJECT_ROOT, ".gitignore")))
        self.assertTrue(
            os.path.exists(os.path.join(PROJECT_ROOT, "docs", "CURRENT_STATUS.md"))
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
