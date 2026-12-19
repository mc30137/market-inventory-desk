"""Prospective validation only. No Steam access and no prices returned to trading code."""
from collections import defaultdict, Counter
import hashlib
import json
import math

from src import feedback_orders as orders
from src.feedback_cohorts import Sample, _profile, _receipt, thin
from src.feedback_evidence import classify_window
from src.feedback_quality import LIMITS, _signature
from src.offline_calibration import _metrics, _stats
from src.pricing import PricingBaselineV34
from src.pricing_replay import DAY, HORIZONS


VERSION = "fixed-v1"
TABLES = (
    "CREATE TABLE IF NOT EXISTS automatic_checks(owner BLOB PRIMARY KEY)",
    """CREATE TABLE IF NOT EXISTS shadow_models(
       owner BLOB, horizon TEXT, kind TEXT, ts INTEGER, version TEXT, payload TEXT,
       PRIMARY KEY(owner,horizon,kind))""",
    """CREATE TABLE IF NOT EXISTS predictions(
       owner BLOB, batch_key BLOB, kind TEXT, horizon TEXT, ts INTEGER, version TEXT,
       app INTEGER, item BLOB, asset BLOB, quote_at INTEGER, buyer INTEGER, deadline INTEGER,
       baseline REAL, raw REAL, calibrated REAL, PRIMARY KEY(owner,batch_key,kind))""",
    "CREATE INDEX IF NOT EXISTS prediction_window ON predictions(owner,horizon,ts)",
    "CREATE INDEX IF NOT EXISTS offer_batch ON offers(owner,batch_key)",
)


def model_snapshot(cuts, model):
    prior, scores, mapping = model
    cells = {"|".join(map(str, key)): [score, mapping[int(score * 5)]]
             for key, score in scores.items() if int(score * 5) in mapping}
    payload = json.dumps(dict(engine=VERSION, cuts=cuts, baseline=prior, cells=cells),
                         sort_keys=True, allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest(), payload


def register(db, owner, now, horizon, cuts, approved):
    for kind, model in approved.items():
        version, payload = model_snapshot(cuts, model)
        db.execute("INSERT OR REPLACE INTO shadow_models VALUES(?,?,?,?,?,?)",
                   (owner, horizon, kind, now, version, payload))
    return sorted(approved)


def predict(db, owner, now, run, members):
    """Run once at plan creation, before the first POST. Never re-score on sync."""
    models = {(r["horizon"], r["kind"]): r for r in db.execute(
        "SELECT * FROM shadow_models WHERE owner=? AND ts<=?", (owner, now))}
    if not models:
        return
    groups = defaultdict(list)
    for member in members:
        app, name, aid = member[:3]
        item = orders.token(owner, "item", name, app)
        groups[app, item].append((orders.token(owner, "asset", aid, app), member[3:]))
    for (app, item), group in groups.items():
        ids = [a for a, _ in group]
        if not _signature(ids) or any(len(extra) != 2 for _, extra in group):
            continue
        context, price = group[0][1]
        if (not context or context.run != run or context.method not in HORIZONS
                or not context.quote_at or context.quote_at > now
                or any(extra != (context, price) for _, extra in group)):
            continue
        horizon = context.method
        quote = db.execute("SELECT payload FROM quotes WHERE owner=? AND app=? AND item=? AND ts=?",
                           (owner, app, item, context.quote_at)).fetchone()
        if not quote:
            continue
        deadline = None
        if horizon == "DEADLINE":
            parsed = PricingBaselineV34.parse_deadline_datetime(context.deadline)
            if not parsed or int(parsed.timestamp()) <= now:
                continue
            deadline = int(parsed.timestamp())
        buyer = round(price * 100)
        labels, premium = _profile(dict(frozen_quote=quote[0], retained_quote=context.quote_at,
                                        app=app, live_buyer=buyer, deadline=deadline), horizon)
        if premium is None:
            continue
        key = orders.batch_key(owner, run, app, item)
        cell = "|".join((str(app), labels[3], str(premium)))
        for kind in ("unit", "batch"):
            model = models.get((horizon, kind))
            if not model or (kind == "batch" and len(ids) < 2):
                continue
            params = json.loads(model["payload"])
            if (params["engine"] != VERSION or params["cuts"][-1] > context.quote_at
                    or cell not in params["cells"]):
                continue
            probabilities = (params["baseline"], *params["cells"][cell])
            if not all(math.isfinite(p) and 0 <= p <= 1 for p in probabilities):
                continue
            db.execute("INSERT OR IGNORE INTO predictions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (owner, key, kind, horizon, now, model["version"], app, item,
                        min(ids) if kind == "unit" else None, context.quote_at, buyer,
                        deadline, *probabilities))


def _match(db, owner, p, now):
    key = p["batch_key"]
    rows = [dict(r) for r in db.execute("SELECT * FROM offers WHERE owner=? AND batch_key=?", (owner, key))]
    horizon = p["horizon"]
    if p["kind"] == "unit":
        rows = [r for r in rows if r["asset"] == p["asset"]]
        complete = len(rows) == 1
    else:
        plan = db.execute("SELECT * FROM batch_plans WHERE owner=? AND batch_key=?", (owner, key)).fetchone()
        complete = (plan and plan["expected"] == len(rows) >= 2 and plan["members"]
                    and plan["members"] == _signature([r["asset"] for r in rows]))
    live = [r["first_live"] for r in rows if r["first_live"] is not None]
    start = min(live, default=p["ts"])
    end = p["deadline"] if horizon == "DEADLINE" else start + (DAY if horizon == "T1" else 14 * DAY)
    if end > now:
        return "waiting", None
    if not complete or len(live) != len(rows):
        return "missing", None
    if any(r["initial_state"] not in ("pending", "listed") or r["method"] != horizon
           or r["first_seen"] < p["ts"] or not p["ts"] <= r["first_live"] < end
           or r["app"] != p["app"] or r["item"] != p["item"]
           or r["execution_quote_at"] != p["quote_at"]
           or r["live_buyer"] != p["buyer"] or r["buyer"] != p["buyer"]
           or (horizon == "DEADLINE" and r["deadline"] != end)
           or (r["sold_at"] and r["sold_at"] <= p["ts"]) for r in rows):
        return "mismatch", None
    results = [classify_window(dict(r, deadline=end), now, "DEADLINE") for r in rows]
    times = [_receipt(r, result, end) for r, result in zip(rows, results)]
    outcome = int(all(result == "sold" for result in results)) if all(times) and max(times) <= now else None
    sample = Sample((p["app"], p["item"]), tuple(sorted(r["asset"] for r in rows)),
                    key, p["quote_at"], start, end, max(times) if outcome is not None else None,
                    (), 0, outcome)
    return "matched", sample


def _score(db, owner, now, kind, rows, failed, scored=None):
    counts = Counter(dict.fromkeys(("waiting", "missing", "mismatch", "matched"), 0))
    selected, by_key = [], {}
    for p in rows:
        status, sample = _match(db, owner, p, now)
        counts[status] += 1
        if sample:
            selected.append(sample)
            by_key[sample.batch] = p
    independent, _ = thin(selected)
    usable = [s for s in independent if s.outcome is not None]
    if scored is not None:
        scored.update((s.batch, s) for s in usable)
    total = len(independent) + counts["mismatch"] + counts["missing"]
    stats = _stats(usable, total, kind)
    if failed:
        stats["gaps"].append("write_failed")
    if (total - len(usable)) * 100 > total * LIMITS["unknown"]:
        stats["gaps"].append("unknown")
    report = dict(counts, kind=kind, issued=len(rows), excluded=len(selected)-len(independent),
                  unknown=len(independent)-len(usable), stats=stats, metrics=None, verdict="insufficient")
    if stats["gaps"]:
        return report
    metrics = {name: _metrics([(by_key[s.batch][name], s.outcome) for s in usable])
               for name in ("baseline", "raw", "calibrated")}
    delta = {k: round(metrics["calibrated"][k]-metrics["raw"][k], 6) for k in ("brier", "ece")}
    verdict = ("lower" if max(delta.values()) < 0 else "higher" if min(delta.values()) > 0 else "mixed")
    return dict(report, metrics=metrics, delta=delta, verdict=verdict)


def report(db, owner, horizon, now, failed):
    """Keep different model versions separate and expose only aggregate outcomes."""
    groups = defaultdict(list)
    for p in db.execute("SELECT * FROM predictions WHERE owner=? AND horizon=? ORDER BY ts DESC",
                        (owner, horizon)):
        groups[p["kind"], p["version"]].append(p)
    models = {(r["kind"], r["version"]): r["ts"] for r in db.execute(
        "SELECT * FROM shadow_models WHERE owner=? AND horizon=?", (owner, horizon))}
    reviews = []
    for (kind, version), rows in groups.items():
        reviews.append(dict(_score(db, owner, now, kind, rows, failed), latest=rows[0]["ts"],
                            active=(kind, version) in models))
    return dict(active=sorted(k for k, _ in models), reviews=reviews)
