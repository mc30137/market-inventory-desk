"""Optional local-only feedback. No Steam calls and no dependency on account credentials."""
import calendar
import datetime as dt
import json
import math
from pathlib import Path
import sqlite3
import time
from contextlib import closing, contextmanager

from src import feedback_orders as orders
from src import forward_review
from src.feedback_cohorts import Cohorts
from src.feedback_evidence import summarize_windows
from src.feedback_quality import PLAN_SCHEMA, SampleQuality, save_plan
from src.pricing_replay import DAY, HORIZONS, compare_items, freeze_quote
from src.pricing import PricingBaselineV34

RETENTION = 90 * DAY
_SCHEMA = """
CREATE TABLE installation(salt BLOB NOT NULL);
INSERT INTO installation VALUES(randomblob(32));
CREATE TABLE accounts(owner BLOB PRIMARY KEY, enabled INTEGER, since INTEGER, pruned INTEGER);
CREATE TABLE quotes(owner BLOB,app INTEGER,item BLOB,ts INTEGER,payload TEXT,
                    PRIMARY KEY(owner,app,item,ts));
CREATE TABLE points(owner BLOB,app INTEGER,item BLOB,ts INTEGER,seen INTEGER,cents INTEGER,volume INTEGER,
                    PRIMARY KEY(owner,app,item,ts));
CREATE TABLE spans(owner BLOB,app INTEGER,item BLOB,ts INTEGER,start INTEGER,through INTEGER,
                   PRIMARY KEY(owner,app,item,ts));
""" + orders.SCHEMA + PLAN_SCHEMA + ";".join(forward_review.TABLES) + ";PRAGMA user_version=5;"


def _tables(db):
    base = ("offers", "quotes", "points", "spans")
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version >= 3:
        base += ("batch_plans",)
    if version >= 5:
        base += ("shadow_models", "predictions")
    return base


class PricingFeedback:
    """Open short-lived transactions. An absent file stays absent until explicit opt-in."""

    def __init__(self, ledger_path, clock=time.time):
        self.path = Path(ledger_path).absolute().with_name("pricing_feedback.sqlite3")
        self.clock = clock
        self._failed_accounts = set()

    @contextmanager
    def _session(self, sid, *, create=False, readonly=False):
        if not sid or str(sid).strip() in ("", "0"):
            raise ValueError("missing account")
        if not create and not self.path.is_file():
            yield None, None, None
            return
        mode = "ro" if readonly else "rwc" if create else "rw"
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=" + mode,
                                     uri=True, timeout=0.08)) as db, db:
            db.row_factory = sqlite3.Row
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0 and create:
                # A report may scan many items while a trade appends an observation.
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript("BEGIN IMMEDIATE;" + _SCHEMA + "COMMIT;")
            elif version not in (1, 2, 3, 4, 5):
                raise ValueError("incompatible feedback schema")
            db.execute("BEGIN" if readonly else "BEGIN IMMEDIATE")
            secret = db.execute("SELECT salt FROM installation").fetchone()[0]
            owner = orders.token(secret, "account", str(sid).strip())
            account = db.execute("SELECT * FROM accounts WHERE owner=?", (owner,)).fetchone()
            yield db, owner, account

    @staticmethod
    def _purge(db, owner, before=None):
        for table in _tables(db):
            column = "observed" if table == "offers" else "ts"
            if before is None:
                db.execute("DELETE FROM " + table + " WHERE owner=?", (owner,))
            else:
                db.execute("DELETE FROM " + table + " WHERE owner=? AND " + column + "<?",
                           (owner, before))

    def configure(self, sid, action, horizon="T1"):
        if action in ("auto_on", "auto_off", "stop_shadow"):
            def change(db, owner, account, now):
                if action == "stop_shadow":
                    db.execute("DELETE FROM shadow_models WHERE owner=? AND horizon=?", (owner, horizon))
                elif action == "auto_on":
                    db.execute("INSERT OR IGNORE INTO automatic_checks VALUES(?)", (owner,))
                else:
                    db.execute("DELETE FROM automatic_checks WHERE owner=?", (owner,))
                return True
            if not self._write(sid, change):
                raise ValueError("feedback not enabled")
            return
        if action not in ("enable", "pause", "clear"):
            raise ValueError("invalid action")
        with self._session(sid, create=action == "enable") as (db, owner, account):
            if db is None:
                return
            if action in ("clear", "pause") and "predictions" in _tables(db):
                db.execute("DELETE FROM automatic_checks WHERE owner=?", (owner,))
                db.execute("DELETE FROM shadow_models WHERE owner=?", (owner,))
            if action == "clear":
                db.execute("PRAGMA secure_delete=ON")
                self._purge(db, owner)
                db.execute("DELETE FROM accounts WHERE owner=?", (owner,))
            elif action == "pause":
                db.execute("UPDATE accounts SET enabled=0 WHERE owner=?", (owner,))
            elif not account or not account["enabled"]:
                now = int(self.clock())
                self._purge(db, owner, now - RETENTION)
                db.execute("INSERT OR REPLACE INTO accounts VALUES(?,1,?,?)", (owner, now, now))
        self._failed_accounts.discard(sid)

    def _write(self, sid, operation):
        # A feedback failure must never change the success or retry semantics of a trade.
        try:
            if not sid or not self.path.is_file():
                return 0
            with self._session(sid) as (db, owner, account):
                if not account or not account["enabled"]:
                    return 0
                # Only an opted-in write can migrate the database. Never infer old plans.
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version == 1:
                    for column in orders.EVIDENCE_COLUMNS:
                        db.execute("ALTER TABLE offers ADD COLUMN " + column)
                if version < 3:
                    db.execute(PLAN_SCHEMA)
                if version < 4:
                    columns = {row[1] for row in db.execute("PRAGMA table_info(offers)")}
                    for name in orders.TIMING_COLUMNS:
                        if name not in columns:
                            db.execute("ALTER TABLE offers ADD COLUMN " + name + " INTEGER")
                if version < 5:
                    for statement in forward_review.TABLES:
                        db.execute(statement)
                    db.execute("PRAGMA user_version=5")
                now = int(self.clock())
                if now - account["pruned"] >= DAY:
                    self._purge(db, owner, now - RETENTION)
                    db.execute("UPDATE accounts SET pruned=? WHERE owner=?", (now, owner))
                return operation(db, owner, account, now)
        except Exception:
            self._failed_accounts.add(sid)
            return 0

    def observe_plan(self, sid, run, members):
        def record(db, owner, account, now):
            plan = list(members)
            save_plan(db, owner, now, run, plan)
            db.execute("SAVEPOINT predictions_only")
            try:
                forward_review.predict(db, owner, now, run, plan)
            except Exception:
                db.execute("ROLLBACK TO predictions_only")
                self._failed_accounts.add(sid)
            finally:
                db.execute("RELEASE predictions_only")
        self._write(sid, record)

    def observe_listing(self, entry, ttl=1800):
        def record(db, owner, account, now):
            orders.observe(db, owner, entry, account["since"], now, ttl)
        self._write(entry.get("steam_id"), record)

    def observe_sales(self, sid, history, *, automatic=False):
        def record(db, owner, account, now):
            if automatic and not self._automatic(db, owner, account):
                return 0
            return orders.confirm(db, owner, history, now)
        return self._write(sid, record)

    def observe_quote(self, sid, val, strategy, floor_cny=0):
        def record(db, owner, account, now):
            at = int(val.cached_at)
            if not account["since"] <= at <= now or not val.group.market_hash_name:
                return
            end = PricingBaselineV34.parse_deadline_datetime(val.deadline_date)
            frame = freeze_quote(val, at, int(end.timestamp()) if end else 0, strategy, floor_cny)
            if frame:
                item = orders.token(owner, "item", val.group.market_hash_name, frame["app"])
                db.execute("INSERT OR IGNORE INTO quotes VALUES(?,?,?,?,?)",
                           (owner, frame["app"], item, at, json.dumps(frame, separators=(",", ":"))))
        self._write(sid, record)

    def observe_history(self, sid, app, name, history):
        """Called only for real successful fetches. Require overlap, never extend to fetch time."""
        def record(db, owner, account, now):
            if (app not in (730, 570) or not name or not history or len(history) < 2
                    or getattr(history, "status", "") in ("sparse", "unavailable", "no_trades")):
                return
            item = orders.token(owner, "item", name, app)
            key = (owner, app, item)
            first = db.execute("SELECT MIN(ts) FROM quotes WHERE owner=? AND app=? AND item=?",
                               key).fetchone()[0]
            if first is None or first >= now:
                return
            buckets = {}
            for point in history:
                ts = point.timestamp
                if ts.tzinfo is not None:
                    ts = ts.astimezone(dt.timezone.utc)
                stamp = calendar.timegm(ts.timetuple())
                if (stamp <= 0 or stamp > now or type(point.volume) is not int or point.volume < 0
                        or not math.isfinite(point.price_cny) or point.price_cny <= 0):
                    continue
                cents = round(100 * point.price_cny)
                if cents <= 0:
                    continue
                buckets[stamp] = (cents, point.volume)
            if len(buckets) < 2 or max(buckets) <= first:
                return
            db.executemany("INSERT OR REPLACE INTO points VALUES(?,?,?,?,?,?,?)",
                           ((*key, stamp, now, cents, volume)
                            for stamp, (cents, volume) in buckets.items() if stamp > first))
            db.execute("INSERT OR REPLACE INTO spans VALUES(?,?,?,?,?,?)",
                       (*key, now, min(buckets), max(buckets)))
        self._write(sid, record)

    @staticmethod
    def _automatic(db, owner, account):
        return bool(account and account["enabled"] and "predictions" in _tables(db)
                    and db.execute("SELECT 1 FROM automatic_checks WHERE owner=?", (owner,)).fetchone())

    def oldest_open(self, sid, *, automatic=False):
        with self._session(sid, readonly=True) as (db, owner, account):
            if not account or not account["enabled"]:
                return None
            if automatic:
                if not self._automatic(db, owner, account):
                    return None
                return db.execute("SELECT MIN(first_seen) FROM offers WHERE owner=? AND state='unknown'",
                                  (owner,)).fetchone()[0]
            return db.execute("SELECT MIN(first_seen) FROM offers WHERE owner=? AND state!='cancelled' "
                              "AND (state!='sold' OR net IS NULL)", (owner,)).fetchone()[0]

    @staticmethod
    def _item_groups(db, owner):
        if db is None:
            return
        for app, item in db.execute("SELECT DISTINCT app,item FROM quotes WHERE owner=?", (owner,)):
            key = (owner, app, item)
            rows = db.execute("SELECT payload FROM quotes WHERE owner=? AND app=? AND item=? ORDER BY ts", key)
            history = db.execute("SELECT ts,seen,cents,volume FROM points WHERE owner=? AND app=? AND item=?", key)
            spans = db.execute("SELECT start,through,ts FROM spans WHERE owner=? AND app=? AND item=?", key)
            yield (json.loads(row[0]) for row in rows), history, spans

    def _audit(self, db, owner, now, horizon, failed, span=None):
        cohorts = Cohorts(horizon)
        quality = SampleQuality(now, horizon, cohorts)
        evidence = summarize_windows(db, owner, now, horizon, quality, span)
        plans = ()
        if db is not None and "batch_plans" in _tables(db):
            query = "SELECT * FROM batch_plans WHERE owner=?"
            if span:
                query += " AND ts>=? AND ts<?"
            plans = db.execute(query, (owner,) + (span or ()))
        return evidence, quality.finish(plans, failed), cohorts

    def calibrate(self, sid, horizon, cuts, *, register=False):
        """Explicit offline evaluation only. No UI poll or trade calls this method."""
        from src.offline_calibration import CHECKS, evaluate, validate_cuts
        from src.feedback_readiness import assess
        if horizon not in HORIZONS:
            raise ValueError("invalid horizon")
        now = int(self.clock())
        validate_cuts(cuts, now)
        with self._session(sid, readonly=True) as (db, owner, account):
            if register and not (account and account["enabled"]):
                raise ValueError("enable feedback before registration")
            _, quality, cohorts = self._audit(db, owner, now, horizon, sid in self._failed_accounts,
                                              (cuts[0], cuts[-1]))
            approved = {}
            evaluations = {kind: evaluate(rows, cuts, kind, quality[kind + "_pass"], approved)
                           for kind, rows in cohorts.samples.items()}
            failed = sid in self._failed_accounts
            _, recent, future = self._audit(db, owner, now, horizon, failed, (cuts[-1], now + 1))
            readiness = assess(db, owner, now, horizon, cuts, cohorts, future, recent,
                               evaluations, approved, failed)
        registered = []
        if register and approved:
            def save(db, active, current, stamp):
                if active != owner or current["since"] != account["since"] or stamp < now:
                    return None
                return forward_review.register(db, active, stamp, horizon, cuts, approved)
            registered = self._write(sid, save)
            if not registered:
                raise ValueError("registration failed")
        return dict(horizon=horizon, cuts_utc=list(cuts), checks=CHECKS.copy(), quality=quality,
                    diagnostics=cohorts.diagnostics(), evaluations=evaluations, registered=registered,
                    readiness=readiness)

    def report(self, sid, horizon="T1"):
        if horizon not in HORIZONS:
            raise ValueError("invalid horizon")
        now = int(self.clock())
        with self._session(sid, readonly=True) as (db, owner, account):
            enabled = bool(account and account["enabled"])
            actual = orders.summarize(db, owner, now)
            evidence, assessment, cohorts = self._audit(db, owner, now, horizon, sid in self._failed_accounts)
            tables = _tables(db) if db is not None else ()
            automatic = self._automatic(db, owner, account)
            forward = (forward_review.report(db, owner, horizon, now, sid in self._failed_accounts)
                       if "predictions" in tables else dict(active=[], reviews=[]))
            comparison = compare_items(self._item_groups(db, owner), now, horizon)
            has_data = bool(account and any(db.execute(
                "SELECT 1 FROM " + table + " WHERE owner=? LIMIT 1", (owner,)).fetchone()
                for table in tables))
        return {"enabled": enabled, "has_data": has_data, "write_failed": sid in self._failed_accounts,
                "actual": actual, "evidence": evidence, "quality": assessment,
                "diagnostics": cohorts.diagnostics(), "comparison": comparison,
                "automatic": automatic, "forward": forward}
