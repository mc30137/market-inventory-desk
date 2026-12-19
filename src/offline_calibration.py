"""Explicit offline evaluation of executed fixed-price listings. No serving or model files."""
import argparse
from collections import Counter, defaultdict
import datetime as dt
import json
from pathlib import Path
import sqlite3
import sys

from src.feedback_cohorts import concentration, distribution, thin
from src.feedback_quality import LIMITS
from src.pricing_replay import HORIZONS


PERIODS = ("train", "calibration", "holdout")
CHECKS = dict(min_items=5, min_days=3, max_share_pct=40, max_shift_pp=20, min_cell=10)


def validate_cuts(cuts, now):
    if (len(cuts) != 4 or any(type(x) is not int for x in cuts)
            or not 0 < cuts[0] < cuts[1] < cuts[2] < cuts[3] <= now):
        raise ValueError("expected four increasing, elapsed UTC boundaries")


def _split(rows, cuts):
    folds = {k: [] for k in PERIODS}
    raw = Counter()
    gaps = Counter(outside=0, crossing=0, unavailable=0, late=0)
    for s in rows:
        if not cuts[0] <= s.quote < cuts[-1]:
            gaps["outside"] += 1
            continue
        i = next(i for i in range(3) if s.quote < cuts[i + 1])
        stop = cuts[i + 1]
        if s.end >= stop:
            gaps["crossing"] += 1
            continue
        raw[PERIODS[i]] += 1
        if s.known is None or s.outcome is None:
            gaps["unavailable"] += 1
        elif s.known >= stop:
            gaps["late"] += 1
        else:
            folds[PERIODS[i]].append(s)
    return folds, raw, dict(gaps)


def _cell(sample):
    # Only information frozen at execution. Do not use outcome timing or queue simulations.
    return sample.labels[0], sample.labels[3], sample.premium


def _stats(rows, total, kind):
    n = len(rows)
    positives = sum(s.outcome for s in rows)
    c = concentration(rows)
    issues = []
    if n < LIMITS["units" if kind == "unit" else "batches"]:
        issues.append("count")
    if min(positives, n - positives) < LIMITS[kind + "_class"]:
        issues.append("classes")
    if n * 100 < total * LIMITS["coverage"]:
        issues.append("coverage")
    if c["items"] < CHECKS["min_items"] or c["days"] < CHECKS["min_days"]:
        issues.append("diversity")
    if 100 * max(c["max_day"], c["max_item"]) > n * CHECKS["max_share_pct"]:
        issues.append("concentration")
    return dict(count=n, eligible=total, positive=positives, negative=n-positives,
                concentration=c, gaps=issues)


def _fit(train, calibration):
    # Smoothed historical frequency per cell, then a separate reliability mapping.
    cells = defaultdict(list)
    for s in train:
        cells[_cell(s)].append(s.outcome)
    prior = (sum(s.outcome for s in train) + 1) / (len(train) + 2)
    scores = {k: (sum(values) + 10 * prior) / (len(values) + 10)
              for k, values in cells.items() if len(values) >= CHECKS["min_cell"]}
    bins = defaultdict(list)
    for s in calibration:
        score = scores.get(_cell(s))
        if score is None:
            return None
        bins[int(score * 5)].append((score, s.outcome))
    mapping = {}
    for key, pairs in bins.items():
        if len(pairs) >= CHECKS["min_cell"]:
            average = sum(p for p, _ in pairs) / len(pairs)
            mapping[key] = (sum(y for _, y in pairs) + 10 * average) / (len(pairs) + 10)
    return prior, scores, mapping


def _metrics(pairs):
    buckets = defaultdict(list)
    for p, y in pairs:
        buckets[min(4, int(p * 5))].append((p, y))
    reliability, error = [], 0
    for i, group in sorted(buckets.items()):
        p = sum(x for x, _ in group) / len(group)
        y = sum(x for _, x in group) / len(group)
        error += len(group) * abs(p - y)
        reliability.append(dict(bin=i, count=len(group), predicted=round(p, 6), observed=round(y, 6)))
    return dict(brier=round(sum((p-y)**2 for p, y in pairs) / len(pairs), 6),
                ece=round(error / len(pairs), 6), bins=reliability)


def shifted(shifts, before, after):
    return bool(before and after and any(
        abs(g["before"] * after - g["after"] * before) * 100 >
        CHECKS["max_shift_pp"] * before * after
        for groups in shifts.values() for g in groups))


def evaluate(rows, cuts, kind, passed, approved=None):
    in_scope = [r for r in rows if r.quote is None or cuts[0] <= r.quote < cuts[-1]]
    selected, removed = thin(in_scope)
    folds, raw, exclusions = _split(selected, cuts)
    exclusions["outside"] += len(rows) - len(in_scope)
    reports = {k: _stats(v, raw[k], kind) for k, v in folds.items()}
    train, calibration, holdout = (folds[k] for k in PERIODS)
    prior_items = set()
    for name, period in folds.items():
        reports[name]["seen_items"] = len(prior_items.intersection(s.item for s in period))
        prior_items.update(s.item for s in period)
    blockers = [] if passed else ["quality"]
    blockers.extend(k for k in PERIODS if reports[k]["gaps"])
    shifts = {}
    for name in PERIODS[1:]:
        other = folds[name]
        shifts[name] = distribution(train, other)
        if shifted(shifts[name], len(train), len(other)):
            blockers.append(name + "_shift")
    result = dict(periods=reports, discarded=removed, exclusions=exclusions,
                  shifts=shifts, blockers=blockers, metrics=None)
    if blockers:
        return result
    model = _fit(train, calibration)
    if model is None:
        blockers.append("calibration_support")
        return result
    prior, scores, mapping = model
    raw_pairs, calibrated = [], []
    for s in holdout:
        score = scores.get(_cell(s))
        if score is None or int(score * 5) not in mapping:
            blockers.append("holdout_support")
            return result
        raw_pairs.append((score, s.outcome))
        calibrated.append((mapping[int(score * 5)], s.outcome))
    result["metrics"] = dict(constant=_metrics([(prior, s.outcome) for s in holdout]),
                             raw=_metrics(raw_pairs), calibrated=_metrics(calibrated))
    if approved is not None:
        approved[kind] = model
    return result


def main():
    from src.pricing_feedback import PricingFeedback
    parser = argparse.ArgumentParser(description="默认只读本地复盘，时间边界均为 UTC 日期，右端不含。")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--horizon", choices=(*HORIZONS, "ALL"), required=True,
                        help="ALL 只读核验全部窗口的 v3.8 评审条件")
    parser.add_argument("--cuts", nargs=4, required=True, metavar="YYYY-MM-DD")
    parser.add_argument("--register-shadow", action="store_true",
                        help="仅在已开启复盘且通过校准门槛时，保存本账号后续模拟预测所用参数")
    args = parser.parse_args()
    if args.horizon == "ALL" and args.register_shadow:
        parser.error("全窗口评审只读，注册预测须单独指定窗口。")
    try:
        cuts = tuple(int(dt.datetime.strptime(v, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc).timestamp())
                     for v in args.cuts)
        config = json.loads(args.config.read_text("utf-8-sig"))
        sid = str(config.get("steam_id") or "").strip()
        if not sid or sid == "0" or str(config.get("currency", 23)) != "23":
            raise ValueError("missing CNY account")
        ledger = args.config.parent / (config.get("listed_assets_file") or "listed_assets.json")
        store = PricingFeedback(ledger)
        if args.horizon == "ALL":
            windows = {h: store.calibrate(sid, h, cuts) for h in HORIZONS}
            pending = [h for h, report in windows.items() if not report["readiness"]["ready_for_review"]]
            result = dict(windows=windows, pending=pending, ready_for_review=not pending, rollout_allowed=False)
        else:
            result = store.calibrate(sid, args.horizon, cuts, register=args.register_shadow)
    except (ValueError, TypeError, KeyError, AttributeError, OSError, OverflowError, sqlite3.Error):
        parser.error("请检查本地人民币账号配置、复盘库及四个已到达的递增日期。")
    json.dump(result, sys.stdout, ensure_ascii=True, indent=2, allow_nan=False)
    print()


if __name__ == "__main__":
    main()
