"""Read-only v3.8 review gates. No trading decisions or model registration."""
from src.feedback_cohorts import distribution, thin
from src.feedback_quality import LIMITS
from src.forward_review import _score, model_snapshot
from src.offline_calibration import _split, shifted


def improves(metrics):
    if not metrics:
        return False
    baseline = metrics.get("constant", metrics.get("baseline"))
    return all(metrics["calibrated"][key] < min(metrics["raw"][key], baseline[key])
               for key in ("brier", "ece"))


def assess_kind(history, future, cuts, quality, kind, offline, review, scored):
    """Check the same frozen version on new, independent executions, including misses."""
    prior, _ = thin([s for s in history if s.quote is not None and cuts[0] <= s.quote < cuts[-1]])
    train = _split(prior, cuts)[0]["train"]
    eligible, discarded = thin([s for s in future if s.quote is not None and s.quote >= cuts[-1]])
    independent, _ = thin(prior + eligible)
    allowed = {s.batch for s in independent if s.quote >= cuts[-1]}
    matched = []
    for s in eligible:
        observed = scored.get(s.batch)
        if (s.batch in allowed and observed and s.known is not None
                and (s.item, s.assets, s.quote, s.start, s.end, s.outcome) ==
                    (observed.item, observed.assets, observed.quote, observed.start,
                     observed.end, observed.outcome)):
            matched.append(s)
    n, total = len(matched), len(eligible)
    blockers = []
    if offline["blockers"]:
        blockers.append("offline")
    elif not improves(offline["metrics"]):
        blockers.append("holdout_error")
    if not quality[kind + "_pass"]:
        blockers.append("future_quality")
    if not review["issued"]:
        blockers.append("no_matching_predictions")
    if not review["metrics"]:
        blockers.append("forward_sample")
    elif not improves(review["metrics"]):
        blockers.append("forward_error")
    if n != len(scored):
        blockers.append("non_independent_or_unmatched")
    if not total or n * 100 < LIMITS["coverage"] * total:
        blockers.append("forecast_coverage")
    shifts = {}
    for name, group in (("training", train), ("eligible", eligible), ("mature", future)):
        shifts[name] = distribution(group, matched)
        if not group or not matched:
            blockers.append(name + "_unknown")
        elif shifted(shifts[name], len(group), n):
            blockers.append(name + "_shift")
    return dict(ready_for_review=not blockers, blockers=blockers, mature=len(future), eligible=total,
                scored=n, uncovered=total-n, discarded=discarded, shifts=shifts,
                coverage_pct=round(100*n/total, 2) if total else None, forward=review)


def assess(db, owner, now, horizon, cuts, history, future, quality, evaluations, models, failed):
    results = {}
    for kind, offline in evaluations.items():
        rows = ()
        if kind in models and db is not None and db.execute("PRAGMA user_version").fetchone()[0] >= 5:
            version, _ = model_snapshot(cuts, models[kind])
            rows = list(db.execute(
                "SELECT * FROM predictions WHERE owner=? AND horizon=? AND kind=? AND version=? "
                "AND quote_at>=? AND quote_at<=ts AND ts<=?",
                (owner, horizon, kind, version, cuts[-1], now)))
        scored = {}
        review = _score(db, owner, now, kind, rows, failed, scored)
        results[kind] = assess_kind(history.samples[kind], future.samples[kind], cuts, quality,
                                    kind, offline, review, scored)
    return dict(as_of=now, store_present=db is not None, future_quality=quality, kinds=results,
                ready_for_review=all(r["ready_for_review"] for r in results.values()),
                rollout_allowed=False)
