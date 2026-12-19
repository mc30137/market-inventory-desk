"""Synthetic Steam pages and isolated, time-ordered shadow experiments."""
import datetime as dt
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from src import feedback_orders as orders, forward_review
from src.apple_server import AppleDesktopBackend
from src.batch_sell_flow import BatchSellCoordinator
from src.feedback_evidence import submission
from src.feedback_cohorts import Sample
from src.feedback_readiness import assess_kind, improves
from src.feedback_quality import save_plan
from src.models import AppConfig, InventoryGroup, OrderTier, PricePoint, SellResult
from src.pricing_replay import DAY, freeze_quote


class ForwardTests(unittest.TestCase):
    sid = "synthetic-forward"
    name = "private-product"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.cfg = AppConfig(steam_id=self.sid, steam_login_secure=self.sid+"||synthetic", session_id="test",
                             listed_assets_file=str(root/"ledger"), inventory_cache_file=str(root/"cache"),
                             purchase_ledger_file=str(root/"orders"), exclusion_file=str(root/"prefs"))
        self.be = AppleDesktopBackend(self.cfg)
        self.store = self.be.pricing_feedback
        self.ledger = self.be.listed_ledger
        self.now = int(time.time())
        self.store.clock = lambda: self.now
        self.ledger._now = lambda: self.now + .2
        self.cuts = [self.now-i*DAY for i in (60, 40, 20, 0)]
        self.store.configure(self.sid, "enable")
        self.client = self.be.client
        self.client.request_json = Mock(side_effect=AssertionError("unexpected GET"))
        self.client.request_text = Mock(side_effect=AssertionError("unexpected SSR"))
        self.client.is_market_rate_limited = Mock(return_value=False)

    def val(self, name=None, ids=None):
        v = self.be.engine.evaluate_item(
            InventoryGroup(name or self.name, "", 730, 2, True, "case", ids or ["101", "102"]),
            [OrderTier(100, 20, 20)], 99,
            [PricePoint(dt.datetime.utcfromtimestamp(self.now-i*DAY-3600), 100, 20) for i in range(7)],
            now=dt.datetime.utcfromtimestamp(self.now))
        v.cached_at, v.quote_source = self.now, "orderbook"
        return v

    def action(self, name):
        return self.be.pricing_feedback_action(dict(action=name, generation=self.be._account_generation))

    def missing(self):
        self.ledger.mark_listed("101", self.name, 87, 1, listing_id="901", app_id=730)
        self.ledger.reconcile_active_listings(set(), complete=True)
        self.assertEqual(self.store.report(self.sid)["actual"]["unknown"], 1)

    def auto(self, **updates):
        args = dict(live_fetched=True, rate_limited=False, live_error="", unverified_total=0,
                    account=self.be._current_account_guard())
        self.be._maybe_auto_verify_unverified_after_listing_sync(**dict(args, **updates))

    def test_automatic_capture_requires_consent_and_preserves_ledger(self):
        self.missing()
        self.auto()
        self.client.request_json.assert_not_called()
        self.assertTrue(self.action("auto_on")["automatic"])
        self.auto(rate_limited=True)
        self.auto(live_fetched=False)
        self.auto(live_error="partial")
        self.auto(account=(99, self.sid))
        self.client.request_json.assert_not_called()
        before = self.ledger.snapshot_entries()
        self.client.request_json.side_effect = None
        self.client.request_json.return_value = dict(eResult=1, cTotal=100, rgItems=[dict(
            event_type=3, time_event=self.now * 1000, listing=dict(listingid="901",
            asset=dict(id="101", appid=730)), purchase=dict(received_amount=87, received_currencyid=23),
            description=dict(market_hash_name=self.name, appid=730))])
        self.auto()
        self.client.request_json.assert_called_once()
        self.client.request_text.assert_not_called()
        actual = self.store.report(self.sid)["actual"]
        self.assertEqual((actual["sold"], actual["net_cents"]), (1, 87))
        self.assertEqual(before, self.ledger.snapshot_entries())
        self.assertFalse(self.action("pause")["automatic"])
        self.assertFalse(self.action("enable")["automatic"])

    def test_lookup_cooldown_session_and_inflight_opt_out(self):
        self.missing()
        self.action("auto_on")
        self.cfg.steam_login_secure = "other||synthetic"
        self.auto()
        self.client.request_json.assert_not_called()
        self.cfg.steam_login_secure = self.sid+"||synthetic"
        def withdraw(**kwargs):
            self.action("auto_off")
            return dict(ok=True, meta_by_lid={"901": dict(listing_id="901", appid=730, time_event_sec=self.now)})
        self.client.fetch_market_sale_history = Mock(side_effect=withdraw)
        self.auto()
        self.action("auto_on")
        self.auto()
        self.client.fetch_market_sale_history.assert_called_once()
        self.assertEqual(self.client.fetch_market_sale_history.call_args.kwargs["max_pages"], 1)
        self.assertEqual(self.store.report(self.sid)["actual"]["sold"], 0)

    def seed(self, positives=(50, 70, 40), forward=False):
        frame = freeze_quote(self.val(), self.now, 0, "T1")
        with self.store._session(self.sid) as (db, owner, _):
            for fold, positive in enumerate(positives, 3 if forward else 0):
                for i in range(100):
                    ts = self.cuts[fold] + i % 10 * DAY
                    run = "group-{}-{}".format(fold, i)
                    item = orders.token(owner, "item", run, 730)
                    ids = [run+"-a", run+"-b"]
                    save_plan(db, owner, ts, run, [(730, run, aid) for aid in ids])
                    key = orders.batch_key(owner, run, 730, item)
                    db.execute("INSERT INTO quotes VALUES(?,?,?,?,?)",
                               (owner, 730, item, ts, json.dumps(dict(frame, at=ts))))
                    if forward:
                        v = self.val(run, ids)
                        v.cached_at = ts
                        forward_review.predict(db, owner, ts, run, [
                            (730, run, aid, submission(run, "T1", v), 100) for aid in ids])
                    sold = i < positive
                    for aid in ids:
                        db.execute("INSERT INTO offers(owner,app,item,asset,opened,first_seen,observed,"
                                   "initial_state,state,buyer,live_buyer,batch_key,method,execution_quote_at,"
                                   "first_live,last_live,sold_at,sold_seen) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   (owner,730,item,orders.token(owner,"asset",aid,730),ts,ts,ts+DAY,
                                    "listed","sold" if sold else "listed",10000,10000,key,"T1",ts,ts,
                                    ts if sold else ts+DAY,ts+10 if sold else None,ts+11 if sold else None))

    def install(self):
        def save(db, owner, account, now):
            model = (.5, {("730", "35-349", 0): .6}, {3: .7})
            return forward_review.register(db, owner, now, "T1", self.cuts, dict(unit=model, batch=model))
        self.assertEqual(self.store._write(self.sid, save), ["batch", "unit"])

    def plan(self, v, run, price=100):
        self.store.observe_quote(self.sid, v, "T1")
        members = [(730, v.group.market_hash_name, aid, submission(run, "T1", v), price)
                   for aid in v.group.asset_ids]
        self.store.observe_plan(self.sid, run, members)

    def forecasts(self):
        with self.store._session(self.sid, readonly=True) as (db, owner, _):
            return [dict(row) for row in db.execute("SELECT * FROM predictions WHERE owner=?", (owner,))]

    def test_v4_read_only_until_opted_in_write(self):
        with self.store._session(self.sid) as (db, _, _):
            for table in ("predictions", "shadow_models", "automatic_checks"):
                db.execute("DROP TABLE " + table)
            db.execute("PRAGMA user_version=4")
        self.assertFalse(self.store.report(self.sid)["automatic"])
        with self.store._session(self.sid, readonly=True) as (db, _, _):
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 4)
        self.assertTrue(self.action("auto_on")["automatic"])
        with self.store._session(self.sid, readonly=True) as (db, _, _):
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
        self.assertEqual(self.forecasts(), [])

    def test_readiness_requires_independent_future_and_matching_version(self):
        self.seed((50, 70, 70))
        initial = self.store.calibrate(self.sid, "T1", self.cuts, register=True)
        self.assertFalse(initial["readiness"]["ready_for_review"])
        self.seed((70,), forward=True)
        self.now += 11 * DAY
        def audit():
            return self.store.calibrate(self.sid, "T1", self.cuts)["readiness"]
        result = audit()
        for kind in ("unit", "batch"):
            review = result["kinds"][kind]
            self.assertEqual(review["blockers"], [])
            self.assertEqual(review["coverage_pct"], 100)
            self.assertEqual(review["scored"], 100)
        self.assertTrue(result["ready_for_review"])
        self.assertFalse(result["rollout_allowed"])
        with self.store._session(self.sid) as (db, _, _):
            db.execute("UPDATE predictions SET version='different' WHERE kind='batch'")
        result = audit()
        self.assertTrue(result["kinds"]["unit"]["ready_for_review"])
        self.assertFalse(result["ready_for_review"])
        self.assertEqual(result["kinds"]["batch"]["uncovered"], 100)
        self.assertNotIn("group-3-", json.dumps(result))

    def test_registration_is_explicit_gated_and_account_scoped(self):
        empty = self.store.calibrate(self.sid, "T1", self.cuts, register=True)
        self.assertEqual(empty["registered"], [])
        self.seed()
        offline = self.store.calibrate(self.sid, "T1", self.cuts)
        self.assertEqual(offline["registered"], [])
        self.assertEqual(self.store.report(self.sid)["forward"]["active"], [])
        registered = self.store.calibrate(self.sid, "T1", self.cuts, register=True)
        self.assertEqual(registered["registered"], ["batch", "unit"])
        self.assertEqual(self.store.report("other")["forward"]["active"], [])
        self.assertEqual(self.store.report(self.sid, "T14")["forward"]["active"], [])
        self.assertEqual(self.forecasts(), [])
        self.plan(self.val(), "new-run")
        self.assertEqual(len(self.forecasts()), 2)
        self.assertEqual(self.action("stop_shadow")["forward"]["active"], [])
        self.plan(self.val(), "stopped")
        self.assertEqual(len(self.forecasts()), 2)
        self.action("clear")
        self.assertFalse(self.store.report(self.sid)["has_data"])
        self.assertEqual(self.forecasts(), [])

    def test_predictions_precede_sale_and_survive_restart_without_rewrite(self):
        self.install()
        v = self.val()
        self.store.observe_quote(self.sid, v, "T1")
        client = Mock()
        client.validate_session_credentials.return_value = True, ""
        snapshots = []
        def sell(aid, cents, name, buyer, **unused):
            snapshots.append(self.forecasts())
            return SellResult(aid, name, True, seller_cents=cents, buyer_cny=buyer)
        client.sell_item_structured.side_effect = sell
        queue = BatchSellCoordinator(client, self.ledger, self.cfg)
        result = queue.start([v], strategy="T1", enable_pyramid=False, async_mode=False)
        self.assertEqual(result["summary"]["listed"], 2)
        self.assertEqual(len(snapshots[0]), 2)
        self.assertEqual(snapshots[0], snapshots[1])
        self.now += 5
        events = {aid: dict(appid=730, market_hash_name=self.name, time_event_sec=self.now)
                  for aid in v.group.asset_ids}
        self.assertEqual(self.store.observe_sales(self.sid, dict(ok=True, meta_by_aid=events)), 2)
        review = self.store.report(self.sid)["forward"]["reviews"]
        self.assertTrue(all(r["waiting"] == 1 and r["metrics"] is None for r in review))
        self.now += DAY
        self.store = type(self.store)(self.ledger.path, clock=lambda: self.now)
        result = self.store.report(self.sid)
        self.assertEqual(self.forecasts(), snapshots[0])
        for r in result["forward"]["reviews"]:
            self.assertEqual(r["stats"]["positive"], 1)
            self.assertIsNone(r["metrics"])
        for secret in (self.name, self.sid, "private-run", "batch_key"):
            self.assertNotIn(secret, json.dumps(result))

    def test_wrong_price_missing_or_late_outcomes_are_not_losses(self):
        self.install()
        self.plan(self.val(), "wrong", 110)
        self.assertEqual(self.forecasts(), [])
        self.plan(self.val(), "missing")
        self.now += DAY
        reviews = self.store.report(self.sid)["forward"]["reviews"]
        self.assertEqual(len(reviews), 2)
        for r in reviews:
            self.assertEqual((r["missing"], r["stats"]["negative"]), (1, 0))
        self.action("pause")
        self.assertFalse(self.action("enable")["forward"]["active"])

    def test_mature_predictions_compare_the_same_hundred_outcomes(self):
        self.install()
        base = self.now
        sales, active = {}, []
        for i in range(100):
            self.now = base + i // 10 * DAY
            aid, name, run = str(10000+i), "product-"+str(i), "case-"+str(i)
            v = self.val(name, [aid])
            self.plan(v, run)
            entry = dict(steam_id=self.sid, app_id=730, asset_id=aid, status="listed",
                         market_hash_name=name, buyer_cny=100, listed_at=self.now,
                         submission=submission(run, "T1", v))
            self.store.observe_listing(entry)
            if i < 70:
                sales[aid] = dict(appid=730, market_hash_name=name, time_event_sec=self.now+5)
            else:
                active.append(entry)
        self.now += DAY
        self.assertEqual(self.store.observe_sales(self.sid, dict(ok=True, meta_by_aid=sales)), 70)
        for entry in active:
            self.store.observe_listing(entry)
        review, = self.store.report(self.sid)["forward"]["reviews"]
        self.assertEqual(review["stats"]["gaps"], [])
        self.assertEqual(review["verdict"], "lower")
        self.assertEqual(review["delta"], dict(brier=-.01, ece=-.1))
        self.assertEqual(review["metrics"]["calibrated"]["brier"], .21)
        self.assertEqual(review["metrics"]["baseline"]["brier"], .25)

    def test_prediction_failure_preserves_plan_and_never_replays(self):
        self.install()
        with patch("src.forward_review.predict", side_effect=RuntimeError("storage")) as call:
            self.plan(self.val(), "isolated")
        call.assert_called_once()
        result = self.store.report(self.sid)
        self.assertEqual(result["quality"]["plans"], 1)
        self.assertTrue(result["write_failed"])
        self.assertEqual(self.forecasts(), [])

    @unittest.skipUnless(shutil.which("node"), "Node needed for the review renderer")
    def test_render_empty_and_insufficient(self):
        self.install()
        self.plan(self.val(), "incomplete")
        self.now += DAY
        report = self.store.report(self.sid)
        html = (Path(__file__).resolve().parents[1] / "ui/apple_stocks_ui.html").read_text("utf-8")
        js = html[html.index("function renderForwardReview"):html.index("function initPricingReview")]
        js += "const data=" + json.dumps(report) + ";"
        js += """
        const out={}, assert=require("assert"), rows=[];
        const el=k=>out[k] ||= {replaceChildren(){rows.length=0},appendChild(x){rows.push(x.textContent)}};
        const document={createElement(){return {}}}, text=(k,s)=>el(k).textContent=s;
        renderForwardReview(data,el,text);
        assert.equal(rows.length,2);
        assert(rows.every(r=>r.includes('暂不评分') && !/undefined|NaN/.test(r)));
        data.forward={active:[],reviews:[]};
        renderForwardReview(data,el,text);
        assert.equal(rows.length,0);
        assert(el("reviewStopShadow").hidden);
        """
        subprocess.run(["node", "-"], input=js.encode(), timeout=10, check=True)


class DecisionTests(unittest.TestCase):
    good = dict(baseline=dict(ece=.2, brier=.25), raw=dict(ece=.1, brier=.22),
                calibrated=dict(ece=.05, brier=.21))

    def evaluate(self, count=90, shifted=18, repeated=False, worse=False):
        def sample(i, t, high=False):
            return Sample((730, i), (i,), str(i), t, t, t+1, t+1,
                          ("730", "case", "6-7", "350+" if high else "35-349", "tight", "6h"),
                          0, i % 2)
        past = [sample(-i, 1) for i in range(1, 101)]
        future = [sample(i, 40, i <= shifted) for i in range(1, 101)]
        if repeated:
            future[0] = future[0]._replace(assets=(-1,))
        metrics = dict(self.good, calibrated=self.good["raw"]) if worse else self.good
        return assess_kind(past, future, (1, 10, 20, 40), dict(unit_pass=True), "unit",
                           dict(blockers=[], metrics=metrics), dict(issued=count, metrics=metrics),
                           {s.batch: s for s in future[:count]})

    def test_coverage_and_shift_inclusive_boundaries(self):
        self.assertTrue(self.evaluate()["ready_for_review"])
        self.assertIn("forecast_coverage", self.evaluate(89, 0)["blockers"])
        self.assertIn("training_shift", self.evaluate(90, 19)["blockers"])

    def test_reused_asset_across_cut_is_rejected(self):
        self.assertIn("non_independent_or_unmatched", self.evaluate(repeated=True)["blockers"])

    def test_both_metrics_must_beat_both_comparators(self):
        self.assertFalse(improves(None))
        self.assertFalse(improves(dict(self.good, baseline=dict(ece=.04, brier=.3))))
        self.assertEqual(self.evaluate(worse=True)["blockers"], ["holdout_error", "forward_error"])
