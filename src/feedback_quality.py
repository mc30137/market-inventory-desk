"""Read-only sample diagnostics. Passing the screening rules never enables trading."""
import hashlib
from collections import Counter, defaultdict

from src import feedback_orders as orders
from src.feedback_evidence import classify_window, window_end


PLAN_SCHEMA = """
CREATE TABLE IF NOT EXISTS batch_plans(
    owner BLOB, batch_key BLOB, ts INTEGER, expected INTEGER, members BLOB,
    PRIMARY KEY(owner, batch_key)
);
"""

# Initial screening policy, not fitted probabilities or claims of statistical power.
LIMITS = dict(units=100, unit_class=20, batches=30, batch_class=5,
              coverage=90, priced=95, unknown=5, complete=90)


def _signature(assets):
    # Each asset token is 16 bytes and already scoped to owner and game.
    if not all(assets) or len(set(assets)) != len(assets):
        return None
    return hashlib.sha256(b"".join(sorted(assets))).digest()


def save_plan(db, owner, now, run, members):
    groups = defaultdict(list)
    for app, name, aid, *_ in members:
        if app not in (730, 570) or not name or not run:
            raise ValueError("invalid feedback plan")
        item = orders.token(owner, "item", name, app)
        key = orders.batch_key(owner, run, app, item)
        groups[key].append(orders.token(owner, "asset", aid, app))
    db.executemany("INSERT INTO batch_plans VALUES(?,?,?,?,?)",
                   ((owner, key, now, len(ids), _signature(ids)) for key, ids in groups.items()))


def _percent(n, total):
    return round(n * 100 / total, 2) if total else None


def _at_least(n, total, limit):
    return total > 0 and n * 100 >= total * limit


def screen(counts, write_failed=False):
    """Compare integer counts, never rounded display percentages."""
    c = counts
    unit = []
    if write_failed:
        unit.append("write_failed")
    if c["usable"] < LIMITS["units"]:
        unit.append("units")
    if min(c["positive"], c["negative"]) < LIMITS["unit_class"]:
        unit.append("unit_class")
    for key in ("coverage", "priced"):
        if not _at_least(c[key], c["mature"], LIMITS[key]):
            unit.append(key)
    if c["unknown"] * 100 > c["mature"] * LIMITS["unknown"]:
        unit.append("unknown")
    batch = []
    if c["batch_usable"] < LIMITS["batches"]:
        batch.append("batches")
    if min(c["all_sold"], c["not_all_sold"]) < LIMITS["batch_class"]:
        batch.append("batch_class")
    if not _at_least(c["multi_complete"], c["multi"], LIMITS["complete"]):
        batch.append("complete")
    if not _at_least(c["batch_known"], c["batch_mature"], LIMITS["coverage"]):
        batch.append("batch_coverage")
    return dict(unit_pass=not unit, batch_pass=not unit and not batch,
                unit_gaps=unit, batch_gaps=batch, limits=LIMITS.copy())


def _price_ok(row):
    return bool(row["live_buyer"] and row["live_buyer"] > 0 and row["live_buyer"] == row["buyer"])


def _attributed(row, horizon):
    return (row["method"] == horizon and row["execution_quote_at"] is not None
            and row["execution_quote_at"] == row["retained_quote"]
            and row["initial_state"] in ("listed", "pending") and _price_ok(row))


class SampleQuality:
    def __init__(self, now, horizon, cohorts=None):
        self.now, self.horizon = now, horizon
        self.cohorts = cohorts
        self.rows = defaultdict(list)
        self.counts = Counter(dict.fromkeys((
            "mature", "immature", "coverage", "priced", "unknown", "cancelled", "usable",
            "positive", "negative", "plans", "expected", "complete", "partial", "empty",
            "unplanned", "multi", "multi_complete", "batch_mature", "batch_known", "batch_usable",
            "all_sold", "not_all_sold"), 0))

    def observe(self, row, result):
        c = self.counts
        if row["batch_key"]:
            self.rows[row["batch_key"]].append(row)
        end = window_end(row, self.horizon)
        if end is None:
            return
        # Early successes do not enter a cohort before its losses can be known.
        if end > self.now:
            c["immature"] += 1
            return
        c["mature"] += 1
        if self.cohorts is not None:
            self.cohorts.add((row,), end, (result,), _attributed(row, self.horizon))
        c["priced"] += int(_price_ok(row))
        if result not in ("sold", "unsold"):
            c["cancelled" if result == "cancelled" else "unknown"] += 1
            return
        c["coverage"] += 1
        if _attributed(row, self.horizon):
            c["usable"] += 1
            c["positive" if result == "sold" else "negative"] += 1

    def _plan(self, plan):
        c = self.counts
        rows = self.rows.pop(plan["batch_key"], [])
        n = plan["expected"]
        c["plans"] += 1
        c["expected"] += n
        c["multi"] += int(n > 1)
        if not rows:
            c["empty"] += 1
            return
        if (not plan["members"] or len(rows) != n
                or _signature([r["asset"] for r in rows]) != plan["members"]
                or any(r["initial_state"] not in ("pending", "listed") for r in rows)):
            c["partial"] += 1
            return
        c["complete"] += 1
        if n < 2:
            return
        c["multi_complete"] += 1
        # A shared deadline or a fixed interval from the earliest live member.
        ends = [window_end(r, self.horizon) for r in rows if r["first_live"] is not None]
        if not ends or None in ends or (self.horizon == "DEADLINE" and len({r["deadline"] for r in rows}) != 1):
            return
        end = min(ends)
        if end > self.now:
            return
        c["batch_mature"] += 1
        if len(ends) != n or any(r["first_live"] >= end for r in rows):
            return
        results = [classify_window(dict(r, deadline=end), self.now, "DEADLINE") for r in rows]
        attributed = all(_attributed(r, self.horizon) for r in rows)
        if self.cohorts is not None:
            self.cohorts.add(rows, end, results, attributed)
        if all(x in ("sold", "unsold") for x in results):
            c["batch_known"] += 1
            if not attributed:
                return
            c["batch_usable"] += 1
            c["all_sold" if all(x == "sold" for x in results) else "not_all_sold"] += 1

    def finish(self, plans, write_failed=False):
        for plan in plans:
            self._plan(plan)
        c = self.counts
        c["unplanned"] = len(self.rows)
        return dict(c, coverage_pct=_percent(c["coverage"], c["mature"]),
                    priced_pct=_percent(c["priced"], c["mature"]),
                    unknown_pct=_percent(c["unknown"], c["mature"]),
                    usable_pct=_percent(c["usable"], c["mature"]),
                    complete_pct=_percent(c["multi_complete"], c["multi"]),
                    batch_coverage_pct=_percent(c["batch_known"], c["batch_mature"]),
                    **screen(c, write_failed))
