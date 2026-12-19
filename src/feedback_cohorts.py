"""Offline sample selection. Identifiers stay inside this process."""
from collections import Counter
import json
from typing import NamedTuple

from src.liquidity_review import DIMENSIONS, VERSION
from src.pricing_replay import CATEGORIES, DAY, VERSIONS


BUCKETS = {
    "app": ("730", "570"), "category": CATEGORIES,
    "days": ("0-2", "3-5", "6-7"), "volume": ("0-34", "35-349", "350+"),
    "spread": ("tight", "medium", "wide", "unknown"),
    "freshness": ("missing", "stale", "6h", "24h"),
}


class Sample(NamedTuple):
    item: tuple
    assets: tuple
    batch: bytes
    quote: int
    start: int
    end: int
    known: int
    labels: tuple
    premium: int
    outcome: int


def _profile(row, horizon):
    """Only frozen, whitelisted labels and the actually executed fixed quote qualify."""
    try:
        frame = json.loads(row["frozen_quote"])
        profile = frame["liquidity"]
        labels = tuple(profile["labels"][d] for d in DIMENSIONS)
        if (profile["version"] != VERSION or frame["at"] != row["retained_quote"]
                or frame["app"] != row["app"] or labels[0] != str(row["app"])
                or any(value not in BUCKETS[d] for d, value in zip(DIMENSIONS, labels))):
            return (), None
        plan = frame["plans"].get(horizon)
        if (not plan or plan["blocked"] or not frame["book"] or not profile["usable"]
                or frame["versions"]["fixed"] != VERSIONS["fixed"]
                or (horizon == "DEADLINE" and plan["end"] != row["deadline"])):
            return labels, None
        ask = plan["quotes"]["ask"]["buyer"]
        buyer = plan["quotes"]["fixed"]["buyer"]
        if type(ask) is not int or ask <= 0 or buyer != row["live_buyer"]:
            return labels, None
        return labels, (0 if buyer <= ask else 1 if buyer * 100 <= ask * 101 else 2)
    except (ValueError, TypeError, KeyError, AttributeError):
        return (), None


def _receipt(row, result, end):
    if result == "sold":
        seen = row.get("sold_seen")
        return seen if seen and seen >= row["sold_at"] else None
    if result == "unsold":
        # A batch endpoint can precede a member's own endpoint.
        times = (row.get(k) for k in ("live_day", "live_fortnight", "live_deadline", "last_live"))
        return min((t for t in times if t and t >= end), default=None)
    return None


class Cohorts:
    def __init__(self, horizon):
        self.horizon = horizon
        self.samples = {"unit": [], "batch": []}

    def add(self, rows, end, results, attributed):
        rows = [dict(r) for r in rows]
        row = rows[0]
        profiles = {_profile(r, self.horizon) for r in rows}
        labels, premium = next(iter(profiles)) if len(profiles) == 1 else ((), None)
        quote = row["retained_quote"]
        if not attributed or not quote or any(
                r["retained_quote"] != quote or r["first_live"] < quote for r in rows):
            premium = None
        received = [_receipt(r, result, end) for r, result in zip(rows, results)]
        outcome = (int(all(r == "sold" for r in results))
                   if all(x in ("sold", "unsold") for x in results) else None)
        kind = "unit" if len(rows) == 1 else "batch"
        self.samples[kind].append(Sample(
            (row["app"], row["item"]), tuple(sorted(r["asset"] for r in rows)), row["batch_key"],
            quote, min(r["first_live"] for r in rows), end,
            max(received) if all(received) else None, labels, premium, outcome))

    def diagnostics(self):
        return {kind: describe(rows) for kind, rows in self.samples.items()}


def thin(rows):
    """Choose representatives without looking at sale results. Intervals include both ends."""
    eligible = [s for s in rows if s.premium is not None and s.batch]
    seen_batches, assets, last_end = set(), set(), {}
    selected = []
    gaps = Counter(excluded=len(rows) - len(eligible), same_batch=0, repeated_asset=0, overlap=0)
    for s in sorted(eligible, key=lambda x: (x.quote, x.start, x.assets, x.batch)):
        if s.batch in seen_batches:
            gaps["same_batch"] += 1
            continue
        seen_batches.add(s.batch)
        if not assets.isdisjoint(s.assets):
            gaps["repeated_asset"] += 1
            continue
        if last_end.get(s.item, -1) >= s.quote:
            gaps["overlap"] += 1
            continue
        selected.append(s)
        assets.update(s.assets)
        last_end[s.item] = s.end
    return selected, dict(gaps)


def _pct(n, total):
    return round(100 * n / total, 2) if total else None


def distribution(rows, reference):
    """Signed share changes per liquidity dimension. No user labels or keys are emitted."""
    report = {}
    for i, dim in enumerate(DIMENSIONS):
        a, b = (Counter(s.labels[i] if s.labels else "unlabeled" for s in group)
                for group in (rows, reference))
        differences = []
        for label in sorted(a.keys() | b.keys()):
            delta = (b[label] / len(reference) - a[label] / len(rows)) if rows and reference else None
            differences.append(dict(label=label, before=a[label], after=b[label],
                                    delta_pp=round(delta * 100, 2) if delta is not None else None))
        report[dim] = differences
    return report


def concentration(rows):
    items = Counter(s.item for s in rows)
    days = Counter(s.start // DAY for s in rows)
    return dict(items=len(items), days=len(days), max_item=max(items.values(), default=0),
                max_day=max(days.values(), default=0),
                top_item_pct=_pct(max(items.values(), default=0), len(rows)),
                top_day_pct=_pct(max(days.values(), default=0), len(rows)))


def describe(rows):
    selected, removed = thin(rows)
    ready = [s for s in selected if s.known is not None and s.outcome is not None]
    daily = Counter(s.start // DAY for s in ready)
    return dict(mature=len(rows), selected=len(selected), discarded=removed,
                timed=len(ready), missing_time_or_label=len(selected) - len(ready),
                unlabeled=sum(not s.labels for s in rows), concentration=concentration(ready),
                daily=[dict(utc_day=d, count=daily[d]) for d in sorted(daily)],
                liquidity=distribution(rows, ready))
