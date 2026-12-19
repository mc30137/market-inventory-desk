"""Synthetic snapshots only. No trading client or account configuration."""
import copy
import datetime as dt
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from src.models import AppConfig, InventoryGroup, OrderTier, PricePoint, SteamFeeCalculator
from src.pricing import SmartPricingEngine
from src.pricing_feedback import PricingFeedback
from src.pricing_replay import DAY, compare_items, replay

AT = 1797580800
RALLY = [90] * 7 + [96, 98, 100]
SWING = [100, 95, 105, 95, 105, 95, 100]
SPIKES = [100, 100, 120, 100, 100, 120, 100]


def bundle(prices=RALLY, volume=20, bid=9000):
    key = dict(app=730, item="anon")
    end = AT + 14 * DAY
    decision = dict(key, at=AT, category="case", asks=[[10000, 20], [15000, 30]],
                    bid=bid, quantity=5, deadline=AT + 8 * DAY)
    points = [dict(key, at=AT - i * DAY - 3600, seen=AT, cents=p * 100, volume=volume)
              for i, p in enumerate(reversed(prices))]
    points.append(dict(key, at=AT + DAY, seen=end, cents=11000, volume=23))
    return dict(currency=23, as_of=end, decisions=[decision], history=points,
                coverage=[dict(key, start=AT, through=end, seen=end)])


def group(data, horizon="T14"):
    return replay(data)["reports"][horizon]["liquidity"]["groups"][0]


class LiquidityReviewTests(unittest.TestCase):
    def test_documented_groups_and_determinism(self):
        path = Path(__file__).resolve().parents[1] / "docs/examples/liquidity_v36.json"
        data = json.loads(path.read_text("utf-8"))
        report = replay(data)
        self.assertEqual(report, replay(data))
        groups = report["reports"]["T14"]["liquidity"]["groups"]
        self.assertEqual(len(groups), 4)
        self.assertEqual(sum(g["eligible"] for g in groups), 3)
        self.assertEqual(sum(g["fallback"] for g in groups), 1)
        self.assertEqual([g["policies"]["volatility"]["delta_net"] for g in groups],
                         [0, -1041, 0, -284])

    def test_trend_decay_does_not_filter_sustained_rise(self):
        row = group(bundle())
        self.assertEqual(row["labels"], dict(app="730", category="case", days="6-7",
                                             volume="35-349", spread="wide", freshness="6h"))
        policies = row["policies"]
        self.assertEqual(policies["fixed"]["mean_quote"], 12500)
        self.assertEqual(policies["decay"]["mean_quote"], 11233)
        self.assertEqual(policies["decay"]["delta_net"], -1101)
        for name in ("volatility", "outlier"):
            self.assertEqual(policies[name], policies["fixed"])
        self.assertEqual(group(bundle(volume=100, bid=9900))["policies"]["decay"]["changed"], 0)

    def test_volatility_only_and_independent_spike_filter(self):
        p = group(bundle(SWING))["policies"]
        self.assertEqual(p["volatility"]["mean_quote"], 10173)
        self.assertEqual(p["outlier"], p["fixed"])
        self.assertEqual(p["decay"], p["fixed"])
        p = group(bundle(SPIKES))["policies"]
        self.assertEqual([p[k]["mean_quote"] for k in ("fixed", "volatility", "outlier")],
                         [11500, 10301, 10000])
        self.assertEqual((p["outlier"]["low_pct"], p["outlier"]["high_pct"]), (60, 100))
        self.assertEqual(p["fixed"]["high_pct"], 0)

    def test_no_lookahead_late_revision_and_outcomes(self):
        data = bundle()
        before = replay(dict(data, as_of=AT))
        data["history"].append(dict(data["history"][0], cents=8000, volume=1000, seen=AT + 60))
        after = replay(data)
        self.assertEqual(before["quotes"], after["quotes"])
        self.assertEqual(group(dict(data, as_of=AT))["eligible"], 0)
        self.assertEqual(group(data)["eligible"], 1)
        data["coverage"][0]["through"] -= 1
        self.assertIsNone(group(data)["policies"]["decay"]["low_pct"])

    def test_volume_spread_freshness_boundaries_and_missing_days(self):
        for bid, label in ((9900, "tight"), (9899, "medium"), (9500, "medium"),
                           (9499, "wide"), (0, "unknown"), (10001, "unknown")):
            self.assertEqual(group(bundle(bid=bid))["labels"]["spread"], label)
        for v, label in ((4, "0-34"), (5, "35-349"), (50, "350+")):
            self.assertEqual(group(bundle(volume=v))["labels"]["volume"], label)
        for age, label in ((21600, "6h"), (21601, "24h"), (DAY, "24h"), (DAY+1, "stale")):
            data = bundle()
            data["history"][0]["at"] = AT - age
            self.assertEqual(group(data)["labels"]["freshness"], label)
        data = bundle(SWING)
        data["history"] = data["history"][:7:2]
        row = group(data)
        self.assertEqual(row["labels"]["days"], "3-5")
        self.assertEqual(row["policies"]["volatility"]["changed"], 0)

    def test_sparse_missing_stale_or_protected_never_change(self):
        protected = bundle()
        protected["decisions"][0]["floor"] = 10100
        overview = bundle()
        overview["decisions"][0].update(asks=[], lowest=10000)
        stale = bundle()
        stale["decisions"][0]["history_status"] = "unavailable"
        for data in (bundle(volume=1), bundle([]), bundle(bid=0), overview, stale, protected):
            row = group(data)
            self.assertEqual(row["eligible"], 0)
            self.assertTrue(row["protected"] or row["fallback"])
            self.assertTrue(all(p["changed"] == 0 for p in row["policies"].values()))

    def test_same_item_multiple_groups_and_paired_denominators(self):
        data = bundle()
        for change in (dict(app=570), dict(category="weapon"), dict(bid=9900), dict(quantity=3)):
            data["decisions"].append(dict(data["decisions"][0], **change))
        rows = replay(data)["reports"]["T14"]["liquidity"]["groups"]
        self.assertEqual(len(rows), 4)
        merged = next(row for row in rows if row["samples"] == 2)
        self.assertEqual((merged["eligible"], merged["units"]), (2, 8))
        self.assertEqual(next(r for r in rows if r["labels"]["app"] == "570")["fallback"], 1)

    def test_deadline_preserves_short_window_and_fee_attainability(self):
        data = bundle()
        frame = replay(data)["quotes"][0]
        t1 = frame["plans"]["T1"]
        self.assertNotIn("alternatives", t1)
        plan = frame["plans"]["DEADLINE"]
        alt = plan["alternatives"]["decay"]
        self.assertLess(alt["buyer"], plan["quotes"]["fixed"]["buyer"])
        self.assertGreaterEqual(alt["buyer"], t1["quotes"]["fixed"]["buyer"])
        self.assertEqual(SteamFeeCalculator.seller_to_buyer_cents(alt["net"]), alt["buyer"])
        data["decisions"][0]["deadline"] = AT + 3600
        self.assertEqual(group(data, "DEADLINE")["policies"]["decay"]["changed"], 0)

    def test_old_rows_not_reconstructed_and_no_depth_extrapolation(self):
        data = bundle()
        data["decisions"][0]["asks"] = [[10000, 20]]
        frame = replay(data)["quotes"][0]
        self.assertEqual(group(data)["eligible"], 0)
        frame.pop("liquidity")
        result = compare_items([([frame], [], [])], AT, "T14")
        self.assertEqual(result["liquidity"]["legacy_samples"], 1)
        self.assertEqual(result["liquidity"]["groups"], [])
        self.assertEqual(result["samples"], 1)

    def test_store_roundtrip_and_no_mutation_of_trading_plan(self):
        val = SmartPricingEngine(AppConfig()).evaluate_item(
            InventoryGroup("sample", "", 730, 2, True, "case", ["unit"]),
            [OrderTier(100, 20, 20), OrderTier(150, 30, 50)], 90,
            [PricePoint(dt.datetime.utcfromtimestamp(AT - i * DAY - 3600), p, 20)
             for i, p in enumerate(reversed(RALLY))], now=dt.datetime.utcfromtimestamp(AT))
        val.quote_source, val.cached_at = "orderbook", AT
        original = copy.deepcopy(val)
        with tempfile.TemporaryDirectory() as root:
            store = PricingFeedback(Path(root) / "ledger.json", clock=lambda: AT)
            store.configure("one", "enable")
            store.observe_quote("one", val, "T14")
            after = PricingFeedback(store.path, clock=lambda: AT + DAY)
            row = after.report("one", "T14")["comparison"]["liquidity"]["groups"][0]
            self.assertEqual(row["policies"]["decay"]["changed"], 1)
            self.assertEqual(after.report("two", "T14")["comparison"]["liquidity"]["groups"], [])
            self.assertEqual(original, val)

    @unittest.skipUnless(shutil.which("node"), "requires node for the UI check")
    def test_group_renderer_and_empty_legacy_state(self):
        path = Path(__file__).resolve().parents[1] / "ui" / "apple_stocks_ui.html"
        html = path.read_text("utf-8")
        script = html[html.index("function renderLiquidityReview"):html.index("function initPricingReview")]
        report = replay(bundle())["reports"]["T14"]["liquidity"]
        js = """
const assert = require('assert');
const rows = [], options = [];
const tbody = {replaceChildren(){rows.length=0},insertRow(){
  const row=[]; rows.push(row); return {appendChild(x){row.push(x)},insertCell(){const x={};row.push(x);return x}};
}};
const nodes = {liquidityTable:{tBodies:[tbody]},liquidityGroup:{
  selectedIndex:0,replaceChildren(){options.length=0},add(opt){options.push(opt)}
},liquidityCounts:{},liquidityStatus:{}};
const document = {getElementById:id=>nodes[id],createElement:()=>({})};
function Option(text,value){this.text=text;}
""" + script + "\nconst report=" + json.dumps(report) + """;
renderLiquidityReview(report);
assert.equal(rows.length,4);
assert.equal(rows[1][1].textContent,'1');
assert.ok(options[0].text.includes('CS2'));
nodes.liquidityGroup.selectedIndex=-1;
renderLiquidityReview({legacy_samples:1,groups:[]});
assert.ok(nodes.liquidityTable.hidden);
assert.equal(rows.length,0);
assert.ok(nodes.liquidityStatus.textContent.includes('1'));
"""
        subprocess.run(["node", "-"], input=js.encode(), check=True, timeout=10)
