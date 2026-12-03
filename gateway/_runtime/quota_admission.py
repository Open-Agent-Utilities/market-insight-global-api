"""Atomic admission and settlement for a successful-call monthly quota."""
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from secrets import token_hex
import time


LEASE_SECONDS = 3600


@dataclass(frozen=True)
class Hold:
    reference: str
    month: str
    principal: str
    limit: int
    prior_remaining: int


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS oa_quota_hold (
                reference TEXT PRIMARY KEY, month TEXT NOT NULL, owner TEXT NOT NULL,
                expires INTEGER NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS oa_quota_scope ON oa_quota_hold(month,owner,expires)")
    db.execute("CREATE INDEX IF NOT EXISTS oa_quota_expiry ON oa_quota_hold(expires)")


def _used(db, month, owner):
    return db.execute("""SELECT COALESCE((SELECT calls FROM usage_month WHERE month=? AND key_hash=?),0)""",
                      (month, owner)).fetchone()[0]


def _reserved(db, month, owner, now):
    return db.execute("SELECT count(*) FROM oa_quota_hold WHERE month=? AND owner=? AND expires>?",
                      (month, owner, now)).fetchone()[0]


def admit(connect, owner, limit, *, now=None):
    now = int(time.time()) if now is None else now
    month = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m")
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM oa_quota_hold WHERE expires<=?", (now,))
        remaining = limit - _used(db, month, owner) - _reserved(db, month, owner, now)
        if remaining <= 0:
            return None
        reference = token_hex(16)
        db.execute("INSERT INTO oa_quota_hold VALUES (?,?,?,?)", (reference, month, owner, now + LEASE_SECONDS))
    return Hold(reference, month, owner, limit, remaining)


def settle_on(db, hold, charge, now):
    removed = db.execute("DELETE FROM oa_quota_hold WHERE reference=? AND month=? AND owner=?",
                         (hold.reference, hold.month, hold.principal))
    if removed.rowcount and charge:
        db.execute("""INSERT INTO usage_month(month,key_hash,calls) VALUES (?,?,1)
                      ON CONFLICT(month,key_hash) DO UPDATE SET calls=calls+1""",
                   (hold.month, hold.principal))
    current = _used(db, hold.month, hold.principal) + _reserved(db, hold.month, hold.principal, now)
    return max(0, hold.limit - current), bool(removed.rowcount)


def settle(connect, hold, charge, *, now=None):
    now = int(time.time()) if now is None else now
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        return settle_on(db, hold, charge, now)[0]


def available(db, month, owner, quota, *, now=None):
    now = int(time.time()) if now is None else now
    return max(0, quota - _used(db, month, owner) - _reserved(db, month, owner, now))


async def metered(request, call_next, connect, state_key, *, tier_header=None, unmetered_state=None):
    try:
        response = await call_next(request)
    except BaseException:
        hold = getattr(request.state, "quota_hold", None)
        if hold is not None:
            settle(connect, hold, False)
        raise
    hold = getattr(request.state, "quota_hold", None)
    if hold is not None:
        row = getattr(request.state, state_key, None)
        charge = row is not None and 200 <= response.status_code < 300
        remaining = settle(connect, hold, charge)
        unmetered = getattr(request.state, unmetered_state, None) if unmetered_state else None
        row = row if charge else unmetered
        if row is not None:
            response.headers["X-QuotaRemaining"] = str(remaining)
            if tier_header:
                response.headers[tier_header] = row["tier"]
    return response
