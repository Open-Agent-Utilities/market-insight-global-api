"""Private acquisition metrics for the MIG gateway."""
import asyncio
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from hmac import compare_digest
import logging
import os
from pathlib import Path
import re
from secrets import token_hex
import sqlite3
import stat
from threading import Lock

import quota_admission
from portfolio_stats import (
    CANARY_LABEL, FIXED_CANARY_LABELS, PRODUCT_CANARY_LABELS, _email, _is_test_alias,
)

INTERNAL_HEADER = "X-MIG-Internal-MCP"
INTERNAL_TAG = token_hex(24)
RETENTION_DAYS = 30
DIRECTORY_ALIASES = ("atlas-reg-", "glama-health-", "glama-health2-")
DIRECTORY_AGENTS = re.compile(r"(?:mcpbeat|hostedmcpbot|mcptry\.com|everymcp-probe|mcpwatch|io\.verifymcp)(?:\b|/)")
TEST_LABEL = re.compile(r"test:oa-(?:task|overnight)[a-zA-Z0-9.:-]{1,82}\Z")
LOG = logging.getLogger(__name__)
_gap_lock = Lock()
_gap_days_written = set()
_gap_journal_faults = set()


def _gap_path(path):
    path = Path(path)
    return path.with_name(path.name + ".mig-traffic-gaps")


def _mark_gap(path, scope, now):
    journal = _gap_path(path)
    key = (journal, scope, now.date().isoformat())
    with _gap_lock:
        if key in _gap_days_written:
            return
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
            descriptor = os.open(journal, flags, 0o600)
            with os.fdopen(descriptor, "ab") as handle:
                info = os.fstat(handle.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_mode & 0o077):
                    raise OSError("Invalid MIG metrics coverage journal")
                handle.write(f"{key[2]} {scope}\n".encode("ascii"))
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:
            _gap_journal_faults.add(journal)
            LOG.error("MIG traffic metrics coverage could not be recorded")
            return
        _gap_days_written.add(key)


def _gap_days(path, rest_first_day):
    journal = _gap_path(path)
    gaps = {"rest": set(), "quota": set()}
    malformed = False
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW
        with os.fdopen(os.open(journal, flags), encoding="ascii") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise OSError("Invalid MIG metrics coverage journal")
            for line in handle:
                day, scope = line.split()
                if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day) or scope not in gaps:
                    raise ValueError("Invalid MIG metrics coverage")
                if scope == "quota" or day >= rest_first_day:
                    gaps[scope].add(day)
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        malformed = True
    with _gap_lock:
        unknown = malformed or journal in _gap_journal_faults
    return {scope: sorted(days) for scope, days in gaps.items()}, unknown


def initialize(db, now=None):
    clock = now or datetime.now(timezone.utc)
    today = clock.date().isoformat()
    db.execute("""CREATE TABLE IF NOT EXISTS oa_mig_rest_daily (
        day TEXT NOT NULL, principal TEXT NOT NULL, ua_class TEXT NOT NULL, calls INTEGER NOT NULL,
        PRIMARY KEY (day, principal, ua_class)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS oa_mig_stats_coverage (
        id INTEGER PRIMARY KEY CHECK(id=1), started TEXT NOT NULL, pruned_day TEXT NOT NULL
    )""")
    db.execute("INSERT OR IGNORE INTO oa_mig_stats_coverage VALUES (1, ?, '')", (today,))
    db.execute("""CREATE TABLE IF NOT EXISTS oa_mig_rest_endpoint_coverage (
        id INTEGER PRIMARY KEY CHECK(id=1), started TEXT NOT NULL
    )""")
    db.execute("INSERT OR IGNORE INTO oa_mig_rest_endpoint_coverage VALUES (1, ?)", (clock.isoformat(timespec="seconds"),))
    db.execute("""CREATE TABLE IF NOT EXISTS oa_mig_rest_endpoint_daily (
        day TEXT NOT NULL, principal TEXT NOT NULL, endpoint TEXT NOT NULL,
        outcome TEXT NOT NULL, calls INTEGER NOT NULL,
        PRIMARY KEY (day, principal, endpoint, outcome)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS oa_mig_quota_observations (
        principal TEXT NOT NULL, month TEXT NOT NULL, evidence TEXT NOT NULL,
        PRIMARY KEY (principal, month)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS oa_mig_quota_checkouts (
        session_id TEXT PRIMARY KEY, principal TEXT NOT NULL, created_day TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS oa_mig_outside_designations (
        principal TEXT PRIMARY KEY, evidence TEXT NOT NULL, recorded_at TEXT NOT NULL
    )""")


def classify_agent(user_agent):
    value = user_agent[:512].lower()
    if DIRECTORY_AGENTS.search(value):
        return "directory_bot"
    if value.startswith("mig-data-python/"):
        return "mig_sdk"
    if value.startswith(("mozilla/", "opera/")):
        return "browser"
    return "other" if value else "unknown"


def classify_key(row, rules, designated):
    principal = row["key_hash"]
    email = _email(row["verified_email"])
    label = row["label"] or ""
    if (principal in rules["principal_hashes"] or label in FIXED_CANARY_LABELS
            or label in rules["operator_labels"] or CANARY_LABEL.fullmatch(label)
            or PRODUCT_CANARY_LABELS["mig"].fullmatch(label) or TEST_LABEL.fullmatch(label)):
        return "test"
    if email and (email in rules["emails"] or _is_test_alias(email, rules["email_alias_patterns"])):
        alias = email.partition("@")[0].partition("+")[2]
        return "directory_bot" if alias.startswith(DIRECTORY_ALIASES) else "operator_alias"
    if principal in rules["non_test_principal_hashes"] or principal in designated:
        return "outside"
    return "unattributed"


def internal_transport(request):
    value = request.headers.get(INTERNAL_HEADER, "")
    return (len(value) == len(INTERNAL_TAG) and value.isascii()
            and request.client is not None and request.client.host == "127.0.0.1"
            and compare_digest(value, INTERNAL_TAG))


def direct_endpoint(request):
    if internal_transport(request):
        return None
    route = getattr(request.scope.get("route"), "path", "")
    return f"{request.method} {route}" if route.startswith("/v1/") else None


def _record_rest_endpoint(db, principal, endpoint, outcome, now):
    day = now.date().isoformat()
    db.execute("""INSERT INTO oa_mig_rest_endpoint_daily VALUES (?,?,?,?,1)
        ON CONFLICT(day,principal,endpoint,outcome) DO UPDATE SET calls=calls+1""",
               (day, principal, endpoint, outcome))
    changed = db.execute("""UPDATE oa_mig_stats_coverage SET pruned_day=?
        WHERE id=1 AND pruned_day<?""", (day, day)).rowcount
    if changed:
        cutoff = (now.date() - timedelta(days=RETENTION_DAYS - 1)).isoformat()
        db.execute("DELETE FROM oa_mig_rest_daily WHERE day<?", (cutoff,))
        db.execute("DELETE FROM oa_mig_rest_endpoint_daily WHERE day<?", (cutoff,))


def record_rest(db, principal, user_agent, now, endpoint):
    db.execute("""INSERT INTO oa_mig_rest_daily VALUES (?,?,?,1)
        ON CONFLICT(day,principal,ua_class) DO UPDATE SET calls=calls+1""",
               (now.date().isoformat(), principal, classify_agent(user_agent)))
    _record_rest_endpoint(db, principal, endpoint, "success", now)


def record_quota_denial(path, principal, now, endpoint=None):
    missed = False
    try:
        with closing(sqlite3.connect(path, timeout=0.1)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT INTO oa_mig_quota_observations VALUES (?, ?, 'observed_denial')
                ON CONFLICT(principal,month) DO UPDATE SET evidence='observed_denial'""",
                       (principal, now.strftime("%Y-%m")))
            if endpoint:
                db.execute("SAVEPOINT mig_rest")
                try:
                    _record_rest_endpoint(db, principal, endpoint, "monthly_quota_denial", now)
                except sqlite3.Error:
                    db.execute("ROLLBACK TO mig_rest")
                    missed = True
                finally:
                    db.execute("RELEASE mig_rest")
    except sqlite3.Error:
        _mark_gap(path, "quota", now)
        missed = bool(endpoint)
    if missed:
        _mark_gap(path, "rest", now)


def record_quota_checkout(path, principal, now, session_id):
    try:
        with closing(sqlite3.connect(path, timeout=0.1)) as db, db:
            db.execute("INSERT OR IGNORE INTO oa_mig_quota_checkouts VALUES (?,?,?)",
                       (session_id, principal, now.date().isoformat()))
    except sqlite3.Error:
        _mark_gap(path, "quota", now)


def _settle(connect, path, hold, charge, endpoint, user_agent):
    clock = datetime.now(timezone.utc)
    missed = False
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        remaining, removed = quota_admission.settle_on(db, hold, charge, int(clock.timestamp()))
        if removed and endpoint:
            db.execute("SAVEPOINT mig_rest")
            try:
                record_rest(db, hold.principal, user_agent, clock, endpoint)
            except sqlite3.Error:
                db.execute("ROLLBACK TO mig_rest")
                missed = True
            finally:
                db.execute("RELEASE mig_rest")
    if missed:
        _mark_gap(path, "rest", clock)
    return remaining


async def metered(request, call_next, connect, path):
    try:
        response = await call_next(request)
    except BaseException:
        hold = getattr(request.state, "quota_hold", None)
        if hold is not None:
            await asyncio.to_thread(quota_admission.settle, connect, hold, False)
        raise
    hold = getattr(request.state, "quota_hold", None)
    if hold is None:
        return response

    row = getattr(request.state, "mig_key", None)
    successful = 200 <= response.status_code < 300
    charge = row is not None and successful
    endpoint = direct_endpoint(request) if charge else None
    remaining = await asyncio.to_thread(
        _settle, connect, path, hold, charge, endpoint, request.headers.get("User-Agent", ""),
    )
    if charge:
        response.headers["X-QuotaRemaining"] = str(remaining)
        response.headers["X-MIG-Tier"] = row["tier"]
    return response


def stats(db, keys, rules, now, path):
    designated = {row[0] for row in db.execute("SELECT principal FROM oa_mig_outside_designations")}
    classifications = {key["key_hash"]: classify_key(key, rules, designated) for key in keys}
    outside = {key["key_hash"] for key in keys if key["is_active"] and classifications[key["key_hash"]] == "outside"}
    evidence = {principal: kind for principal, kind in db.execute(
        "SELECT principal,evidence FROM oa_mig_quota_observations WHERE month=?", (now.strftime("%Y-%m"),))
        if principal in outside}
    paid = db.execute("SELECT session_id,principal_hash FROM oa_paid_claims").fetchall()
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='oa_mig_subscriptions'").fetchone():
        paid += db.execute("SELECT session_id,principal FROM oa_mig_subscriptions WHERE principal IS NOT NULL").fetchall()
    internal_cohorts = {"test", "operator_alias", "directory_bot"}
    checkout_count = sum(classifications.get(principal, "unattributed") not in internal_cohorts
                         for (principal,) in db.execute("SELECT principal FROM oa_mig_quota_checkouts"))
    paid_count = len({session for session, principal in paid
                      if classifications.get(principal, "unattributed") not in internal_cohorts})

    first_day = (now.date() - timedelta(days=RETENTION_DAYS - 1)).isoformat()
    daily = []
    for day, principal, count in db.execute("""SELECT day,principal,sum(calls)
        FROM oa_mig_rest_daily WHERE day>=? GROUP BY day,principal ORDER BY day DESC, principal""", (first_day,)):
        daily.append({
            "day_utc": day,
            "key_id": sha256(f"portfolio-stats:mig:{principal}".encode()).hexdigest(),
            "cohort": classifications.get(principal, "unattributed"),
            "calls": count,
        })
    agents = [{"day_utc": day, "user_agent_class": kind, "calls": count}
              for day, kind, count in db.execute("""SELECT day,ua_class,sum(calls) FROM oa_mig_rest_daily
                   WHERE day>=? GROUP BY day,ua_class ORDER BY day DESC,ua_class""", (first_day,))]
    endpoints = [
        {"day_utc": day, "key_id": sha256(f"portfolio-stats:mig:{principal}".encode()).hexdigest(),
         "cohort": classifications.get(principal, "unattributed"),
         "endpoint": endpoint, "outcome": outcome, "calls": count}
        for day, principal, endpoint, outcome, count in db.execute("""SELECT day,principal,endpoint,outcome,calls
            FROM oa_mig_rest_endpoint_daily WHERE day>=? ORDER BY day DESC,principal,endpoint,outcome""", (first_day,))
    ]
    started, = db.execute("SELECT started FROM oa_mig_stats_coverage WHERE id=1").fetchone()
    endpoint_started, = db.execute("SELECT started FROM oa_mig_rest_endpoint_coverage WHERE id=1").fetchone()
    gaps, coverage_unknown = _gap_days(path, first_day)
    return {
        "outside_keys": len(outside),
        "outside_keys_quota_hit": len(evidence),
        "outside_quota_hit_evidence": dict(sorted(Counter(evidence.values()).items())),
        "checkouts_from_quota_link": checkout_count,
        "checkout_metric": "Stripe sessions linked to authenticated quota offers, excluding identified tests (earlier records include automatic offers)",
        "paid_claims": paid_count,
        "paid_claims_metric": "distinct validated Stripe claims excluding identified tests, including ended entitlements",
        "rest_calls_per_key_daily": daily,
        "rest_endpoint_calls_per_key_daily": endpoints,
        "rest_endpoint_coverage_started_utc": endpoint_started,
        "rest_user_agent_classes_daily": agents,
        "rest_daily_coverage_started_utc": started,
        "rest_historical_daily_attribution_available": False,
        "rest_daily_coverage_gap_days_utc": gaps["rest"],
        "quota_coverage_gap_days_utc": gaps["quota"],
        "traffic_coverage_status_unknown": coverage_unknown,
        "acquisition_cohorts": dict(sorted(Counter(classifications.values()).items())),
    }
