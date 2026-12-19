"""Local submission context and actual listing windows. No Steam or ledger writes."""
import secrets
from collections import Counter
from typing import NamedTuple, Optional

from src.pricing_replay import DAY


class Submission(NamedTuple):
    run: Optional[str]
    method: str
    deadline: str
    quote_at: Optional[int]


def new_run():
    """One random nonce per invocation, never a persistent job or account ID."""
    try:
        return secrets.token_hex(16)
    except Exception:
        return None


def record_plan(ledger, sid, run, members):
    """Pass the fixed queue to the optional recorder before any item can be skipped."""
    try:
        callback = getattr(ledger, "on_feedback_plan", None)
        if run and sid and callback and sid == ledger.active_steam_id:
            callback(sid, run, members)
    except Exception:
        # Never abort a trade or retry a write for a reporting failure.
        pass


def submission(run, method, valuation=None, deadline=""):
    """Snapshot only execution inputs. Optional metadata must never interrupt a sale."""
    try:
        quote_at = None
        if method.upper() in ("T1", "T14", "DEADLINE"):
            method = method.upper()
            if (getattr(valuation, "override_buyer_cny", None) or 0) > 0:
                method = "manual"
            elif not getattr(valuation, "restored_from_cache", False):
                quote_at = int(getattr(valuation, "cached_at", 0) or 0) or None
        elif method not in ("relist", "patrol", "targeted"):
            return None
        return Submission(run, method, getattr(valuation, "deadline_date", "") or deadline, quote_at)
    except Exception:
        return None


def window_end(row, horizon):
    start = row["first_live"]
    if start is None:
        return None
    if horizon == "DEADLINE":
        end = row["deadline"]
        return end if end and end > start else None
    return start + {"T1": DAY, "T14": 14 * DAY}[horizon]


def classify_window(row, now, horizon):
    """Endpoint evidence only. A later sale or disappearance cannot prove a negative."""
    if "initial_state" not in row.keys() or not row["initial_state"]:
        return "legacy"
    start = row["first_live"]
    if start is None or start > now:
        return "no_live"
    end = window_end(row, horizon)
    if end is None:
        return "no_window"
    sold = row["sold_at"]
    if sold is not None and start <= sold <= min(end, now):
        return "sold"
    if end <= (row["last_live"] or 0) <= now and (sold is None or sold > end):
        return "unsold"
    if row["state"] == "cancelled":
        return "cancelled"
    if row["state"] != "listed" or now - row["observed"] >= DAY:
        return "unknown"
    return "observing" if now < end else "unknown"


def summarize_windows(db, owner, now, horizon, quality=None, span=None):
    """Expose counts only. Observed members do not establish a complete batch."""
    counts = Counter(dict.fromkeys(("legacy", "no_live", "no_window", "sold", "unsold",
                                    "cancelled", "unknown", "observing", "priced",
                                    "members", "linked"), 0))
    batches = set()
    total = 0
    if db is not None:
        query = "SELECT o.* FROM offers o WHERE o.owner=?"
        if quality is not None and db.execute("PRAGMA user_version").fetchone()[0] >= 2:
            # Pruning can remove the input quote while the order remains active.
            query = ("SELECT o.*, q.ts AS retained_quote, q.payload AS frozen_quote FROM offers o LEFT JOIN quotes q "
                     "ON q.owner=o.owner AND q.app=o.app AND q.item=o.item AND q.ts=o.execution_quote_at "
                     "WHERE o.owner=?")
        params = (owner,)
        if span:
            query += " AND o.first_seen>=? AND o.first_seen<?"
            params += tuple(span)
        for row in db.execute(query, params):
            result = classify_window(row, now, horizon)
            counts[result] += 1
            if result == "legacy":
                continue
            if quality is not None:
                quality.observe(row, result)
            if row["live_buyer"] is not None:
                total += row["live_buyer"]
                counts["priced"] += 1
            if row["batch_key"]:
                batches.add(row["batch_key"])
                counts["members"] += 1
            counts["linked"] += int(row["execution_quote_at"] is not None)
    return dict(counts, horizon=horizon, batches=len(batches),
                mean_buyer=round(total / counts["priced"], 2) if counts["priced"] else None)
