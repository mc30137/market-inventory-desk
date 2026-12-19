"""Account-scoped listing observations. These operations never write to the trading ledger."""
import hashlib
import hmac
import math
from collections import Counter, defaultdict

from src.feedback_evidence import Submission
from src.pricing import PricingBaselineV34
from src.pricing_replay import DAY

EVIDENCE_COLUMNS = (
    "initial_state TEXT", "first_live INTEGER", "last_live INTEGER", "live_buyer INTEGER",
    "deadline INTEGER", "batch_key BLOB", "method TEXT", "execution_quote_at INTEGER",
    "submitted_seller INTEGER",
)
TIMING_COLUMNS = ("sold_seen", "live_day", "live_fortnight", "live_deadline")
_FIELDS = ("owner", "app", "asset", "item", "lid", "opened", "first_seen", "observed",
           "state", "buyer", "quote_at") + tuple(column.split()[0] for column in EVIDENCE_COLUMNS)
_INSERT = "INSERT INTO offers({}) VALUES({})".format(",".join(_FIELDS), ",".join("?" for _ in _FIELDS))

SCHEMA = """
CREATE TABLE offers(
    owner BLOB, app INTEGER, asset BLOB, item BLOB, lid BLOB, opened REAL,
    first_seen INTEGER, observed INTEGER, state TEXT, buyer INTEGER, quote_at INTEGER, sold_at INTEGER, net INTEGER,
    """ + ", ".join(EVIDENCE_COLUMNS) + """,
    """ + ", ".join(name + " INTEGER" for name in TIMING_COLUMNS) + """,
    PRIMARY KEY(owner,app,asset,opened), UNIQUE(owner,app,lid)
);
CREATE INDEX offer_age ON offers(owner, observed);
"""
STATES = {"listed": "listed", "pending_confirmation": "pending", "on_hold": "hold",
          "unverified": "unknown", "cancelled": "cancelled"}


def token(secret, kind, value, app=0):
    if not value or (kind != "item" and str(value) == "0"):
        return None
    content = "{}:{}:{}".format(kind, app, value).encode("utf-8")
    return hmac.new(secret, content, hashlib.sha256).digest()[:16]


def batch_key(owner, run, app, item):
    return token(owner, "batch", run + ":" + item.hex(), app) if run else None


def _execution(db, owner, app, item, context, enabled_at, opened):
    if not isinstance(context, Submission):
        return None, None, None, None
    batch = batch_key(owner, context.run, app, item)
    end = PricingBaselineV34.parse_deadline_datetime(context.deadline)
    try:
        deadline = int(end.timestamp()) if end else None
    except (OverflowError, OSError, ValueError):
        deadline = None
    stamp = context.quote_at
    if not (stamp and enabled_at <= stamp <= opened and db.execute(
            "SELECT 1 FROM quotes WHERE owner=? AND app=? AND item=? AND ts=?",
            (owner, app, item, stamp)).fetchone()):
        stamp = None
    return deadline, batch, context.method, stamp


def observe(db, owner, entry, enabled_at, now, ttl):
    """A changed listing ID starts a new attempt. Filling in a missing ID does not."""
    app = entry.get("app_id")
    state = STATES.get(entry.get("status"))
    asset = token(owner, "asset", entry.get("asset_id"), app)
    item = token(owner, "item", entry.get("market_hash_name"), app)
    lid = token(owner, "listing", entry.get("listing_id"), app)
    opened = float(entry.get("listed_at") or 0)
    if (app not in (730, 570) or not state or not asset or not item or not 0 < opened <= now + 1):
        return
    key = (owner, app, asset)
    current = db.execute(
        "SELECT rowid,* FROM offers WHERE owner=? AND app=? AND asset=? "
        "AND (opened=? OR lid=?) ORDER BY opened DESC LIMIT 1", (*key, opened, lid)
    ).fetchone()
    price = float(entry.get("buyer_cny") or 0)
    buyer = (round(price * 100) if math.isfinite(price) and price > 0
             and state in ("listed", "hold", "pending") else None)
    # The ledger can retain an earlier price when a live response omits it.
    raw = float(entry.get("observed_buyer_cny", price) or 0)
    live_buyer = round(raw * 100) if state == "listed" and math.isfinite(raw) and raw >= 0.01 else None
    live_at = now if state == "listed" else None
    if current:
        if (current["state"] in ("sold", "cancelled") or current["item"] != item
                or (current["lid"] and lid and current["lid"] != lid)
                or now < current["observed"]):
            return
        db.execute("UPDATE offers SET state=?, observed=?, lid=COALESCE(lid,?), "
                   "buyer=COALESCE(?,buyer) WHERE rowid=?",
                   (state, now, lid, buyer, current["rowid"]))
        if live_at is not None and current["initial_state"]:
            start = current["first_live"] or now
            deadline = current["deadline"]
            db.execute("UPDATE offers SET last_live=?, first_live=COALESCE(first_live,?), "
                       "live_buyer=CASE WHEN first_live IS NULL THEN ? ELSE live_buyer END, "
                       "live_day=COALESCE(live_day,?), live_fortnight=COALESCE(live_fortnight,?), "
                       "live_deadline=COALESCE(live_deadline,?) WHERE rowid=?",
                       (now, now, live_buyer, now if now >= start + DAY else None,
                        now if now >= start + 14 * DAY else None,
                        now if deadline and start < deadline <= now else None, current["rowid"]))
        return
    # Never import earlier sales or standalone removals from the pre-opt-in ledger.
    if state == "cancelled" or (state == "unknown" and opened < enabled_at):
        return
    if db.execute("SELECT 1 FROM offers WHERE owner=? AND app=? AND asset=? AND opened>?",
                  (*key, opened)).fetchone():
        return
    db.execute("UPDATE offers SET state='unknown',observed=? WHERE owner=? AND app=? AND asset=? "
               "AND state IN ('listed','hold','pending')", (now, *key))
    # A recent local suggestion is context, never proof of which strategy was executed.
    quote_at = None
    if opened >= enabled_at and entry.get("source") != "steam_live":
        quote_at = db.execute("SELECT MAX(ts) FROM quotes WHERE owner=? AND app=? AND item=? "
                              "AND ts BETWEEN ? AND ?", (owner, app, item, opened - ttl, opened)
                              ).fetchone()[0]
    evidence = (None,) * len(EVIDENCE_COLUMNS)
    if opened >= enabled_at:
        context = entry.get("submission")
        seller = _integer(entry.get("submitted_seller"))
        evidence = (state, live_at, live_at, live_buyer,
                    *_execution(db, owner, app, item, context, enabled_at, opened),
                    seller if context and seller > 0 and state in ("pending", "listed") else None)
    db.execute(_INSERT, (*key, item, lid, opened, now, now, state, buyer, quote_at, *evidence))


def _integer(raw):
    if type(raw) in (int, str) and str(raw).isascii() and str(raw).isdigit() and len(str(raw)) <= 12:
        return int(raw)
    return 0


def _events(response):
    # Steam can expose a single event under original, unowned and current asset IDs.
    events = {}
    for field in ("meta_by_lid", "meta_by_aid"):
        ids = response.get("sold_listing_ids" if field == "meta_by_lid" else "sold_asset_ids")
        allowed = {str(identifier) for identifier in ids} if ids is not None else None
        for identifier, meta in (response.get(field) or {}).items():
            if not isinstance(meta, dict) or (allowed is not None and str(identifier) not in allowed):
                continue
            lid = str(meta.get("listing_id") or "")
            if field == "meta_by_lid" and str(identifier) != lid:
                continue
            app = _integer(meta.get("appid"))
            try:
                stamp = int(float(meta.get("time_event_sec") or 0))
            except (ValueError, OverflowError, TypeError):
                continue
            if app not in (730, 570) or not stamp:
                continue
            # Preserve object identity for id-less aliases from the history parser.
            key = (app, lid or id(meta))
            event = events.setdefault(key, (meta, stamp, set()))
            if field == "meta_by_aid":
                event[2].add(str(identifier))
    return events


def confirm(db, owner, response, now):
    """Only positive Steam history can prove sale. Amount and currency are separate evidence."""
    if response.get("ok") is not True or response.get("rate_limited") or response.get("rateLimited"):
        return 0
    by_id, by_asset = {}, defaultdict(list)
    for offer in db.execute("SELECT rowid,* FROM offers WHERE owner=?", (owner,)):
        if offer["lid"]:
            by_id[offer["lid"]] = offer
        by_asset[offer["asset"]].append(offer)
    matches = defaultdict(list)
    for (app, _), (meta, stamp, aids) in _events(response).items():
        lid = token(owner, "listing", meta.get("listing_id"), app)
        item = token(owner, "item", meta.get("market_hash_name"), app)
        row = by_id.get(lid)
        if not row:
            if not item:
                continue
            candidates = [offer for aid in aids for offer in by_asset[token(owner, "asset", aid, app)]
                          if offer["item"] == item and offer["first_seen"] <= stamp
                          and (not lid or not offer["lid"] or offer["lid"] == lid)]
            if len(candidates) != 1:
                continue
            row = candidates[0]
        if (row["app"] != app or (item and item != row["item"]) or row["state"] == "cancelled"
                or not row["first_seen"] <= stamp <= now
                or any(row["opened"] < newer["opened"] and newer["first_seen"] <= stamp
                       for newer in by_asset[row["asset"]])
                or (row["sold_at"] and row["sold_at"] != stamp)):
            continue
        amount = _integer(meta.get("received_amount"))
        currency = _integer(meta.get("received_currencyid"))
        net = amount if (currency in (23, 2023) and amount > 0
                         and (not row["buyer"] or amount <= row["buyer"])) else None
        matches[row["rowid"]].append((lid, stamp, net, row["state"]))
    count = 0
    for rowid, rows in matches.items():
        if len(rows) != 1:
            continue
        lid, stamp, net, state = rows[0]
        db.execute("UPDATE offers SET state='sold',lid=COALESCE(lid,?),sold_at=?,"
                   "sold_seen=CASE WHEN state='sold' THEN sold_seen ELSE ? END,"
                   "net=COALESCE(net,?) WHERE rowid=?", (lid, stamp, now, net, rowid))
        count += int(state != "sold")
    return count


def classify_offer(row, now: int) -> str:
    """Classify one snapshot for the report without changing the stored state."""
    state = row["state"]
    if state not in ("listed", "hold", "pending"):
        return state
    observed = row["observed"]
    if now - observed >= DAY:
        return "unknown"
    if state != "listed":
        return state
    # first_seen includes pending time. Age alone cannot confirm a listing at 24h.
    first_seen = row["first_seen"]
    if observed - first_seen >= DAY:
        return "unsold_24h"
    return "observing" if now - first_seen < DAY else "unknown"


def summarize(db, owner, now):
    counts = Counter({k: 0 for k in ("total", "sold", "cancelled", "pending", "hold", "unknown",
                                     "observing", "unsold_24h", "net_known", "net_cents",
                                     "priced", "linked")})
    buyer = 0
    if db is not None:
        for row in db.execute("SELECT * FROM offers WHERE owner=?", (owner,)):
            state = classify_offer(row, now)
            counts["total"] += 1
            counts[state] += 1
            counts["linked"] += int(row["quote_at"] is not None)
            if row["buyer"] is not None:
                buyer += row["buyer"]
                counts["priced"] += 1
            if state == "sold" and row["net"] is not None:
                counts["net_known"] += 1
                counts["net_cents"] += row["net"]
    return dict(counts, mean_buyer=round(buyer / counts["priced"], 2) if counts["priced"] else None,
                unknown_pct=round(100 * counts["unknown"] / counts["total"], 2) if counts["total"] else None)
