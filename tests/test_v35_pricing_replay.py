"""Golden prices and time/coverage boundaries for the anonymous replay tool."""
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from src.pricing import SmartPricingEngine
from src.pricing_replay import DAY, Fees, category_of, replay


class ReplayTests(unittest.TestCase):
    t = 1797580800
    key = {"app": 730, "item": "private-key-never-echo"}

    def setUp(self):
        self.row = dict(self.key, at=self.t, quantity=25, bid=8800, asks=[[10000, 20]],
                        deadline=self.t + 21600, strategy="DEADLINE")
        self.data = dict(currency=23, as_of=self.t, decisions=[self.row],
                         history=self.history([10000] * 14), coverage=[])

    def history(self, prices, qty=100):
        return [dict(self.key, at=self.t - i * DAY - 3600, cents=price, volume=qty, seen=self.t)
                for i, price in enumerate(reversed(prices))]

    def extend(self, cents=10000, qty=10):
        self.data["as_of"] = self.t + DAY
        self.data["coverage"].append(dict(self.key, start=self.t, through=self.t + DAY,
                                          seen=self.t + DAY))
        self.data["history"].append(dict(self.key, at=self.t + DAY, seen=self.t + DAY,
                                         volume=qty, cents=cents))

    def quotes(self, horizon="DEADLINE"):
        return replay(self.data)["quotes"][0]["plans"][horizon]["quotes"]

    def report(self, horizon="DEADLINE"):
        return replay(self.data)["reports"][horizon]

    def test_music_category_is_the_same_in_quotes_and_liquidity_groups(self):
        categories = ("music", "case", "other")
        self.data["decisions"] = [dict(self.row, item=label, category=label) for label in categories]
        report = replay(self.data)
        self.assertEqual([(q["category"], q["liquidity"]["labels"]["category"]) for q in report["quotes"]],
                         [(label, label) for label in categories])
        groups = report["reports"]["T1"]["liquidity"]["groups"]
        self.assertEqual({g["labels"]["category"]: g["samples"] for g in groups},
                         dict.fromkeys(categories, 1))
        self.assertEqual(category_of("Music Kit"), "music")
        self.assertEqual(category_of("音乐盒"), "music")

    def test_frozen_deadline_and_net_cents(self):
        prices = self.quotes()
        self.assertEqual((prices["legacy"]["buyer"], prices["legacy"]["net"]), (8800, 7653))
        self.assertEqual((prices["fixed"]["buyer"], prices["fixed"]["net"]), (9999, 8696))
        self.assertEqual(prices["ask"]["buyer"], 10000)
        self.row["bid"] -= 1
        self.assertEqual(self.quotes()["legacy"]["buyer"], 9998)
        self.row["bid_qty"] = 25
        self.assertEqual(self.quotes()["fixed"]["buyer"], 9998)

    def test_golden_thin_rally_and_liquid_control(self):
        self.row.update(quantity=1, deadline=self.t + 120 * 3600, bid=9000)
        prices = [9000] * 7 + [9600, 9800, 10000]
        self.data["history"] = self.history(prices, 1)
        q = self.quotes("T14")
        self.assertEqual((q["legacy"]["buyer"], q["fixed"]["buyer"]), (11988, 10198))
        self.assertEqual(self.report("T14")["quote_only"], 1)
        self.data["history"] = self.history(prices)
        self.assertEqual(self.quotes("T14")["fixed"]["buyer"], 11988)

    def test_rolling_no_lookahead_or_mutation(self):
        initial = copy.deepcopy(self.data)
        result = replay(self.data)
        self.assertEqual(self.data, initial)
        self.assertEqual(replay(self.data), result)
        self.extend()
        self.data["history"].extend([
            dict(self.key, at=self.t - 11, seen=self.t + 1, cents=123, volume=10000),
            dict(self.key, at=self.t + 10, seen=self.t, cents=131, volume=10000),
        ])
        self.data["decisions"].insert(0, dict(self.row, at=self.t + DAY, quantity=5, bid=100))
        later = replay(self.data)
        self.assertEqual(result["quotes"], later["quotes"][:1])
        self.assertEqual(later["quotes"][1]["quantity"], 5)
        self.data["as_of"] = self.t
        self.assertEqual(replay(self.data), result)

    def test_coverage_and_interval_do_not_count_touch_as_sale(self):
        self.assertEqual(self.report("T1")["observing"], 1)
        self.extend()
        report = self.report("T1")
        self.assertEqual((report["coverage_pct"], report["eligible_units"]), (100, 25))
        ask = report["policies"]["ask"]
        self.assertEqual((ask["low_pct"], ask["high_pct"]), (0, 40))
        self.data["history"].append(dict(self.data["history"][-1]))
        self.assertEqual(self.report("T1"), report)
        self.data["history"].append(dict(self.key, at=self.t, cents=15000, volume=500, seen=self.t + 1))
        self.assertEqual(self.report("T1")["policies"]["ask"], ask)
        self.data["coverage"][0]["through"] -= 1
        unknown = self.report("T1")
        self.assertEqual((unknown["unknown_pct"], unknown["coverage_pct"]), (100, 0))
        self.assertIsNone(unknown["policies"]["fixed"]["high_pct"])

    def test_queue_conservative_subtracts_other_sellers_and_volume_capped(self):
        self.extend(cents=10001, qty=30)
        ask = self.report("T1")["policies"]["ask"]
        self.assertEqual((ask["low_pct"], ask["high_pct"]), (40, 100))
        self.data["history"][-1]["app"] = 570
        self.assertEqual(self.report("T1")["policies"]["ask"]["high_pct"], 0)
        self.data["coverage"][0]["item"] = "other"
        self.assertEqual(self.report("T1")["unknown"], 1)

    def test_no_book_no_inference_missing_inventory_and_protection(self):
        self.extend()
        self.row.update(asks=[], lowest=10000)
        self.assertEqual(self.report()["quote_only"], 1)
        self.assertIsNone(self.report()["policies"]["ask"]["low_pct"])
        self.row["floor"] = 11000
        self.assertEqual(self.report()["protected"], 1)
        for fields in (dict(quantity=0), dict(inventory_at=self.t + 1),
                       dict(book_at=self.t + 2), dict(lowest=0)):
            self.data["decisions"] = [dict(self.row, **fields)]
            self.assertEqual(replay(self.data)["skipped"], 1)

    def test_legacy_price_under_reservation_is_quoted_but_not_queued(self):
        self.row.update(floor=9500)
        self.extend()
        self.assertEqual(self.quotes()["legacy"]["buyer"], 8800)
        self.assertEqual(self.report()["protected"], 1)
        self.assertIsNone(self.report()["policies"]["legacy"]["high_pct"])

    def test_review_ignores_live_policy_overrides_and_preserves_cached_history_status(self):
        self.row["bid_qty"] = 25
        with patch.object(SmartPricingEngine, "evaluate_item", side_effect=AssertionError("live pricing")):
            self.assertEqual(self.quotes()["fixed"]["buyer"], 9998)
        for status in ("unavailable", "sparse", "no_trades"):
            self.row["history_status"] = status
            self.assertEqual(replay(self.data)["quotes"][0]["quality"], status)
            self.assertEqual(self.quotes()["fixed"]["buyer"], 9999)

    def test_expired_deadlines_do_not_create_observation_windows(self):
        self.row["deadline"] = self.t
        self.assertEqual(self.report()["samples"], 0)
        self.assertIsNone(self.report()["coverage_pct"])
        self.assertEqual(self.report("T14")["samples"], 1)

    def test_currency_fee_and_invalid_fields_fail_closed(self):
        with self.assertRaises(ValueError):
            replay(dict(self.data, currency=1))
        with patch.object(Fees, "DEFAULT_FEE_MINIMUM_CENTS", 1), self.assertRaises(ValueError):
            replay(self.data)
        for fields in (dict(app=1), dict(asks=[[100, True]]), dict(asks=[[101, 1], [100, 2]]),
                       dict(quantity=1.5), dict(category="secret")):
            self.data["decisions"] = [dict(self.row, **fields)]
            with self.assertRaises(ValueError):
                replay(self.data)

    def test_cli_deterministic_no_keys_and_no_local_state(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "example.json")
            with open(path, "w", encoding="utf-8") as stream:
                json.dump(self.data, stream)
            env = dict(os.environ, PYTHONPATH=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            cmd = [sys.executable, "-B", "-m", "src.pricing_replay", path]
            out = subprocess.check_output(cmd, cwd=root, env=env)
            self.assertEqual(out, subprocess.check_output(cmd, cwd=root, env=env))
            self.assertEqual(json.loads(out), replay(self.data))
            self.assertNotIn(self.key["item"].encode(), out)
            self.assertEqual(os.listdir(root), ["example.json"])


if __name__ == "__main__":
    unittest.main()
