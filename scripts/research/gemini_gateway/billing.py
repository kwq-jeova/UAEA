"""Durable pre-dispatch holds. All money is integer billionths of a US dollar."""
import calendar
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

USD = 10**9
MODEL = "gemini-3.8-flash"
RATE_CARD = "gemini-3.8-flash-standard-text-through-2026-12-31"
INPUT, CACHED, OUTPUT = 750, 75, 3750
MONTH_CAP, SMOKE_CAP = 38 * USD, USD // 20
SMOKE_BATCH = "first-paid-smoke-v1"


class Refused(ValueError):
    """A local admission or wire-contract failure."""


def window_start(now, day):
    if day is None:
        return now - 31 * 86400
    if type(day) is not int or not 1 <= day <= 31:
        raise Refused("Invalid UTC entitlement day")
    instant = datetime.fromtimestamp(now, timezone.utc)
    year, month = instant.year, instant.month
    def boundary(year, month):
        return datetime(year, month, min(day, calendar.monthrange(year, month)[1]),
                        tzinfo=timezone.utc).timestamp()
    start = boundary(year, month)
    if start > now:
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
        start = boundary(year, month)
    return start


def cost(usage):
    if not isinstance(usage, dict):
        raise Refused("Missing final usage")
    p, o, t = (usage.get(k) for k in ("promptTokenCount", "candidatesTokenCount", "totalTokenCount"))
    c, r = (usage.get(k, 0) for k in ("cachedContentTokenCount", "thoughtsTokenCount"))
    if any(type(n) is not int or n < 0 for n in (p, c, o, r, t)) or c > p or t != p + o + r or not t:
        raise Refused("Incomplete or inconsistent final usage")
    return (p - c) * INPUT + c * CACHED + (o + r) * OUTPUT


class Ledger:
    def __init__(self, path, day=None, clock=time.time):
        self.path, self.day, self.clock = path, day, clock
        window_start(clock(), day)
        with self.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS attempts
                (id TEXT PRIMARY KEY, batch TEXT NOT NULL, at REAL NOT NULL, settled REAL,
                 reserve INTEGER NOT NULL, charge INTEGER, usage TEXT, state TEXT NOT NULL)""")
            db.execute("CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY, cycle TEXT NOT NULL)")
            cycle = str(day or "rolling31")
            db.execute("INSERT OR IGNORE INTO settings VALUES(1,?)", (cycle,))
            if db.execute("SELECT cycle FROM settings WHERE id=1").fetchone()[0] != cycle:
                raise Refused("Budget cycle changed; reconcile existing ledger first")

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    def exposure(self, db, now):
        return db.execute("""SELECT coalesce(sum(CASE WHEN state='settled' THEN charge
            ELSE reserve END),0) FROM attempts WHERE settled >= ? OR state!='settled'""",
                          (window_start(now, self.day),)).fetchone()[0]

    def reserve(self, batch, body, output_cap, *, smoke):
        # Text-only native wire. No cached discount assumed. Include protocol framing margin.
        estimate = (len(body) + 1024) * INPUT + output_cap * OUTPUT
        now, rid = self.clock(), uuid.uuid4().hex
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM attempts WHERE charge > reserve LIMIT 1").fetchone():
                raise Refused("Observed cost exceeded preflight bound; reconcile before further dispatch")
            count, prebooked = db.execute(
                "SELECT count(*), coalesce(sum(max(reserve,coalesce(charge,0))),0) FROM attempts WHERE batch=?",
                (batch,)).fetchone()
            if count >= (2 if smoke else 30) or (smoke and prebooked + estimate > SMOKE_CAP):
                raise Refused("Batch preflight limit reached")
            if self.exposure(db, now) + estimate > MONTH_CAP:
                raise Refused("Entitlement budget exhausted")
            db.execute("INSERT INTO attempts VALUES(?,?,?,NULL,?,NULL,NULL,'inflight')", (rid,batch,now,estimate))
        return rid

    def finish(self, rid, usage):
        try:
            charge = cost(usage)
        except Refused:
            charge = None
        now = self.clock()
        with self.transaction() as db:
            state = "pending" if charge is None else "settled"
            row = db.execute("""UPDATE attempts SET state=?, settled=?, charge=?, usage=?
                WHERE id=? AND state='inflight' RETURNING reserve""",
                (state, now if charge is not None else None, charge, json.dumps(usage), rid)).fetchone()
            if row is None:
                raise Refused("Reservation is not outstanding")
            exposure = self.exposure(db, now)
            return dict(request=rid, state=state, usageMetadata=usage, reserved_nano_usd=row[0],
                        charge_nano_usd=charge, window_exposure_nano_usd=exposure,
                        exceeded_reserve=(charge is not None and charge > row[0]),
                        soft_warning=exposure >= 32 * USD)
