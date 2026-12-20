"""Read-only operations report and successful MCP call ledger (attribution v3)."""

from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse


DAY = 86400
WINDOWS = (7, 30)
ADMIN_TOKEN = re.compile(r"stats_[A-Za-z0-9_-]{43}")
HASH_FIELDS = {"principal_hashes", "non_test_principal_hashes"}
RULE_FIELDS = HASH_FIELDS | {"emails", "email_alias_patterns", "operator_labels"}
COHORTS = {True: "test", False: "non_test", None: "unattributed"}
FOUR_BUCKETS = ("operator_test", "eval_bot", "external_human", "unattributed")
CANARY_LABEL = re.compile(r"OA quota canary [0-9a-f]{12}")
FIXED_CANARY_LABELS = {"portfolio-stats-test", "ms02-public-install-proof", "oa-anon-mcp-trial"}
PRODUCT_CANARY_LABELS = {
    "mig": re.compile(r"(?:OAF-09|OAU-04) canary [0-9a-f]{12}"),
    "dropradar": re.compile(r"(?:Drop R2|MS-16|OAF-10) canary [0-9a-f]{12}|fr-shortlist-release [0-9a-f]{16}"
                            r"|ms03-live-registration-canary|ms16-release-check"),
    "breachwatch": re.compile(r"BW demo canary [0-9a-f]{12}"),
    "edgescope": re.compile(r"Edge R2 canary [0-9a-f]{12}|OAU-01 disposable release proof"),
    "onchainwatch": re.compile(r"ocw-r2-canary:[0-9a-f]{12}"),
}
OPERATOR_TEST_DOMAINS = frozenset({
    "openagents.dev",
    "mail.grokbot.com",
    "internal.openagents",
    "test.org",
    "x.org",
    "example.com",
    "example.org",
    "market-insight-global.com",
    "consensus-protocol-v4.org",
    "identity-breach-response.org",
    "edge-compliance-node.org",
    "digital-asset-mart.org",
    "global-transit-authority.org",
})
EVAL_BOT_DOMAINS = frozenset({
    "fastmesh.dev",
})
DOMAIN_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
EMAIL_LOCAL = re.compile(r"[a-z0-9!#$%&'*+/=?^_`{|}~.-]{1,64}")
EMAIL_ALIAS_PATTERN = re.compile(r"([a-z0-9._-]+\+[a-z0-9._-]+-)\*(@[a-z0-9.-]+)")
LOG = logging.getLogger(__name__)
NO_STORE = {"Cache-Control": "no-store"}


def _utc(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")


def _signup_time(value):
    try:
        candidate = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return candidate.replace(tzinfo=timezone.utc) if candidate.tzinfo is None else candidate.astimezone(timezone.utc)


def _email(value):
    if not isinstance(value, str) or not value.isascii():
        return None
    address = value.strip().lower()
    local, separator, domain = address.rpartition("@")
    labels = domain.split(".")
    if (separator and len(address) <= 254 and EMAIL_LOCAL.fullmatch(local)
            and not local.startswith(".") and not local.endswith(".") and ".." not in local
            and len(labels) >= 2 and all(DOMAIN_LABEL.fullmatch(label) for label in labels)):
        return address
    return None


def _test_rules(path):
    if not path:
        return {field: set() for field in RULE_FIELDS}
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or set(data) - RULE_FIELDS:
        raise ValueError("Invalid test rules")
    rules = {}
    for field in RULE_FIELDS:
        values = data.get(field, [])
        if not isinstance(values, list) or not all(isinstance(value, str) and value for value in values):
            raise ValueError("Invalid test rule values")
        rules[field] = set(values)
    if (any(not re.fullmatch(r"[0-9a-f]{64}", value) for field in HASH_FIELDS for value in rules[field])
            or rules["principal_hashes"] & rules["non_test_principal_hashes"]
            or any(_email(value) != value for value in rules["emails"])
            or any(value.lower().startswith(("self-serve:", "stripe:", "verified-free"))
                   for value in rules["operator_labels"])):
        raise ValueError("Invalid test rule values")
    alias_patterns = set()
    for pattern in rules["email_alias_patterns"]:
        match = EMAIL_ALIAS_PATTERN.fullmatch(pattern)
        if not match or _email(pattern) != pattern:
            raise ValueError("Invalid test email alias pattern")
        alias_patterns.add(match.groups())
    rules["email_alias_patterns"] = alias_patterns
    return rules


def _is_test_alias(verified_email, patterns):
    if not verified_email:
        return False
    return any(verified_email.startswith(prefix) and verified_email.endswith(domain)
               and len(verified_email) > len(prefix) + len(domain) for prefix, domain in patterns)


class PortfolioStats:
    def __init__(self, path, product, lookup, *, email_column="email", clock=time.time, extra_snapshot=None):
        if email_column not in {"email", "stripe_customer"}:
            raise ValueError("Unknown key email column")
        self.path = Path(path).resolve()
        self.gap_path = self.path.with_name(self.path.name + ".portfolio-gaps")
        self.product = product
        self.canary_label = PRODUCT_CANARY_LABELS.get(product)
        self.lookup = lookup
        self.email_column = email_column
        self.clock = clock
        self.extra_snapshot = extra_snapshot
        self._dropped = 0
        self._last_marked_day = None
        self._gap_unavailable = False
        self._drop_lock = threading.Lock()
        self._initialize()

    def _initialize(self):
        now = int(self.clock())
        with closing(sqlite3.connect(self.path, timeout=8)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS oa_portfolio_coverage (
                singleton INTEGER PRIMARY KEY CHECK (singleton=1), started INTEGER NOT NULL,
                last_prune_day INTEGER NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS oa_portfolio_calls (
                called INTEGER NOT NULL, principal TEXT NOT NULL, tool TEXT NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS oa_portfolio_calls_time ON oa_portfolio_calls(called)")
            db.execute("INSERT OR IGNORE INTO oa_portfolio_coverage VALUES (1, ?, -1)", (now,))
            db.execute("""CREATE TABLE IF NOT EXISTS oa_portfolio_observed_calls (
                principal TEXT PRIMARY KEY, call_count INTEGER NOT NULL, last_call INTEGER NOT NULL)""")
            rollout = db.execute("""SELECT 1 FROM sqlite_master
                WHERE type='trigger' AND name='oa_portfolio_rollup_call'""").fetchone()
            if rollout is None:
                db.execute("""INSERT INTO oa_portfolio_observed_calls
                    SELECT principal, count(*), max(called) FROM oa_portfolio_calls GROUP BY principal""")
                db.execute("""CREATE TRIGGER oa_portfolio_rollup_call AFTER INSERT ON oa_portfolio_calls BEGIN
                    INSERT INTO oa_portfolio_observed_calls VALUES (NEW.principal, 1, NEW.called)
                    ON CONFLICT(principal) DO UPDATE SET call_count=call_count+1,
                        last_call=max(last_call, excluded.last_call);
                END""")
            self._prune(db, now)

    @staticmethod
    def _prune(db, now):
        changed = db.execute("""UPDATE oa_portfolio_coverage SET last_prune_day=?
            WHERE singleton=1 AND last_prune_day<?""", (now // DAY, now // DAY)).rowcount
        if changed:
            db.execute("DELETE FROM oa_portfolio_calls WHERE called<?", (now - 31 * DAY,))
            db.execute("""DELETE FROM oa_portfolio_observed_calls WHERE last_call<?
                AND NOT EXISTS (SELECT 1 FROM api_keys WHERE key_hash=principal)""", (now - 31 * DAY,))
            db.execute("""DELETE FROM oa_signup_attribution
                WHERE NOT EXISTS (SELECT 1 FROM api_keys WHERE key_hash=principal)""")

    def resolve(self, raw_key):
        try:
            row = self.lookup(raw_key)
            return row["key_hash"] if row is not None else None
        except sqlite3.Error:
            return None

    def record(self, events):
        rows = [event for event in events if event[1] is not None]
        missed = len(events) - len(rows)
        if rows:
            try:
                with closing(sqlite3.connect(self.path, timeout=0.1)) as db, db:
                    db.executemany("INSERT INTO oa_portfolio_calls VALUES (?, ?, ?)", rows)
                    self._prune(db, int(self.clock()))
            except sqlite3.Error:
                missed += len(rows)
        if missed:
            with self._drop_lock:
                if self._dropped == 0:
                    LOG.warning("Portfolio stats missed successful calls for %s", self.product)
                self._dropped += missed
                for day in sorted({event[0] // DAY for event in events}):
                    if day == self._last_marked_day:
                        continue
                    try:
                        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
                        with os.fdopen(os.open(self.gap_path, flags, 0o600), "ab") as handle:
                            handle.write(f"{day}\n".encode("ascii"))
                            handle.flush()
                            os.fsync(handle.fileno())
                        self._last_marked_day = day
                    except OSError:
                        if not self._gap_unavailable:
                            LOG.error("Portfolio stats could not persist a coverage gap for %s", self.product)
                        self._gap_unavailable = True

    def _gap_days(self):
        try:
            with self.gap_path.open(encoding="ascii") as handle:
                return {int(line) for line in handle if line.strip()}
        except FileNotFoundError:
            return set()

    def _classify_key(self, principal, email, verified_email, label, rules):
        domain = email.rpartition("@")[2] if email else None
        if (principal in rules["principal_hashes"] or verified_email in rules["emails"]
                or email in rules["emails"]
                or _is_test_alias(verified_email, rules["email_alias_patterns"])
                or _is_test_alias(email, rules["email_alias_patterns"])
                or label in FIXED_CANARY_LABELS or CANARY_LABEL.fullmatch(label)
                or (self.canary_label and self.canary_label.fullmatch(label))
                or label in rules["operator_labels"]
                or domain in OPERATOR_TEST_DOMAINS):
            return "operator_test", True
        if domain in EVAL_BOT_DOMAINS:
            return "eval_bot", None
        if principal in rules["non_test_principal_hashes"] or domain is not None:
            return "external_human", False
        return "unattributed", None

    def snapshot(self, rules):
        now = int(self.clock())
        lower = {days: now - days * DAY for days in WINDOWS}
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            started = db.execute("SELECT started FROM oa_portfolio_coverage WHERE singleton=1").fetchone()[0]
            keys = db.execute(f"""SELECT k.key_hash, k.tier, k.created_utc, k.active AS is_active, k.label,
                k.{self.email_column} AS recorded_email, f.email AS verified_email, s.source
                FROM api_keys AS k LEFT JOIN verified_free_accounts AS f ON f.principal_hash=k.key_hash
                LEFT JOIN oa_signup_attribution AS s ON s.principal=k.key_hash""").fetchall()
            observations = {row["principal"]: (row["call_count"], row["last_call"]) for row in db.execute(
                "SELECT principal, call_count, last_call FROM oa_portfolio_observed_calls")}
            calls = db.execute("""SELECT principal, tool, count(*) AS calls_30d,
                sum(called>=?) AS calls_7d, max(called) AS last_call
                FROM oa_portfolio_calls WHERE called>=? AND called<=? GROUP BY principal, tool""",
                (lower[7], lower[30], now)).fetchall()
            extra = (self.extra_snapshot(db, keys, rules, datetime.fromtimestamp(now, timezone.utc), self.path)
                     if self.extra_snapshot else {})
        with self._drop_lock:
            dropped = self._dropped
            gap_unavailable = self._gap_unavailable
        gap_days = self._gap_days()

        active = {}
        anon_by_principal = {}
        anon_tools = {days: Counter() for days in WINDOWS}
        per_tool = {cohort: {days: Counter() for days in WINDOWS} for cohort in COHORTS.values()}
        per_bucket_tools = {b: {days: Counter() for days in WINDOWS} for b in FOUR_BUCKETS}
        orphan_calls = {days: 0 for days in WINDOWS}
        orphan_keys = {days: set() for days in WINDOWS}
        key_details = {}
        issued = {cohort: Counter() for cohort in COHORTS.values()}
        bucket_issued = {b: Counter() for b in FOUR_BUCKETS}
        for key in keys:
            principal = key["key_hash"]
            verified_email = _email(key["verified_email"])
            email = verified_email or _email(key["recorded_email"])
            label = key["label"] or ""
            if not email and label.lower().startswith("self-serve:"):
                email = _email(label[len("self-serve:"):])
            bucket, is_test = self._classify_key(principal, email, verified_email, label, rules)
            cohort = COHORTS[is_test]
            signup = _signup_time(key["created_utc"])
            issued[cohort]["total"] += 1
            bucket_issued[bucket]["total"] += 1
            for days in WINDOWS:
                if signup is not None and lower[days] <= signup.timestamp() <= now:
                    issued[cohort][days] += 1
                    bucket_issued[bucket][days] += 1
            key_details[principal] = (key["tier"], email, is_test, bucket, signup,
                                      json.loads(key["source"]) if key["source"] else None)

        for call in calls:
            principal, tool = call["principal"], call["tool"]
            if isinstance(principal, str) and principal.startswith("anon:"):
                entry = anon_by_principal.setdefault(principal, {7: 0, 30: 0, "last_call": call["last_call"]})
                entry["last_call"] = max(entry["last_call"], call["last_call"])
                for days in WINDOWS:
                    count = call[f"calls_{days}d"]
                    if count:
                        anon_tools[days][tool] += count
                        entry[days] += count
                continue
            known_key = key_details.get(principal)
            orphan_status = True if principal in rules["principal_hashes"] else None
            orphan_bucket = "operator_test" if orphan_status is True else "unattributed"
            cohort = COHORTS[known_key[2] if known_key is not None else orphan_status]
            bucket = known_key[3] if known_key is not None else orphan_bucket
            summary = active.setdefault(principal, {7: 0, 30: 0, "last_call": call["last_call"]})
            summary["last_call"] = max(summary["last_call"], call["last_call"])
            for days in WINDOWS:
                count = call[f"calls_{days}d"]
                if count:
                    per_tool[cohort][days][tool] += count
                    per_bucket_tools[bucket][days][tool] += count
                    summary[days] += count
                    if known_key is None:
                        orphan_calls[days] += count
                        orphan_keys[days].add(principal)

        def detail(principal, counts):
            retained = principal in key_details
            tier, email, is_test, bucket, signup, source = key_details.get(
                principal, (None, None, True if principal in rules["principal_hashes"] else None,
                            "operator_test" if principal in rules["principal_hashes"] else "unattributed", None, None))
            key_id = hashlib.sha256(f"portfolio-stats:{self.product}:{principal}".encode()).hexdigest()
            count, last = observations.get(principal, (0, None))
            return {"key_id": key_id, "signup_date": _utc(signup.timestamp()) if signup else None,
                    "plan": ("free" if tier == "free" else "paid") if retained else None,
                    "tier": tier if retained else None,
                    "call_count": count, "call_count_7d": counts[7], "call_count_30d": counts[30],
                    "last_call_time": _utc(last) if last is not None else None,
                    "signup_email_domain": email.rpartition("@")[2] if email else None,
                    "signup_attribution": source, "is_test": is_test, "cohort": bucket,
                    "key_record_retained": retained}

        active_keys = [detail(principal, counts) for principal, counts in active.items()]
        active_keys.sort(key=lambda key: (key["last_call_time"] or "", key["key_id"]), reverse=True)
        inactive_keys = [detail(principal, {7: 0, 30: 0}) for principal, data in key_details.items()
                         if principal not in active and data[2] is not True]
        inactive_keys.sort(key=lambda key: (key["signup_date"] or "", key["key_id"]), reverse=True)

        totals = {"keys_issued_total": len(keys)}
        metrics = {cohort: {"keys_issued_total": issued[cohort]["total"]} for cohort in COHORTS.values()}
        bucket_metrics = {b: {"keys_issued_total": bucket_issued[b]["total"]} for b in FOUR_BUCKETS}
        anon_summary = {}
        for days in WINDOWS:
            suffix = f"{days}d"
            key_counts = Counter(COHORTS[key["is_test"]] for key in active_keys if key[f"call_count_{suffix}"] > 0)
            bucket_key_counts = Counter(key["cohort"] for key in active_keys if key[f"call_count_{suffix}"] > 0)
            bucket_repeat_counts = Counter(key["cohort"] for key in active_keys if key[f"call_count_{suffix}"] >= 2)
            all_tools = Counter()
            for cohort, values in metrics.items():
                tools = per_tool[cohort][days]
                all_tools.update(tools)
                values[f"keys_issued_{suffix}"] = issued[cohort][days]
                values[f"active_keys_{suffix}"] = key_counts[cohort]
                values[f"tool_calls_{suffix}"] = sum(tools.values())
                values[f"tool_calls_by_tool_{suffix}"] = dict(sorted(tools.items()))
            for b, values in bucket_metrics.items():
                tools = per_bucket_tools[b][days]
                values[f"keys_issued_{suffix}"] = bucket_issued[b][days]
                values[f"active_keys_{suffix}"] = bucket_key_counts[b]
                values[f"repeat_keys_2plus_{suffix}"] = bucket_repeat_counts[b]
                values[f"tool_calls_{suffix}"] = sum(tools.values())
                values[f"tool_calls_by_tool_{suffix}"] = dict(sorted(tools.items()))
            anon_unique = sum(1 for entry in anon_by_principal.values() if entry[days] > 0)
            anon_repeat = sum(1 for entry in anon_by_principal.values() if entry[days] >= 2)
            anon_summary[f"unique_ips_{suffix}"] = anon_unique
            anon_summary[f"repeat_ips_2plus_calls_{suffix}"] = anon_repeat
            anon_summary[f"tool_calls_{suffix}"] = sum(anon_tools[days].values())
            anon_summary[f"tool_calls_by_tool_{suffix}"] = dict(sorted(anon_tools[days].items()))
            totals[f"keys_issued_{suffix}"] = sum(counts[days] for counts in issued.values())
            totals[f"active_keys_{suffix}"] = sum(key_counts.values())
            totals[f"tool_calls_{suffix}"] = sum(all_tools.values())
            totals[f"tool_calls_by_tool_{suffix}"] = dict(sorted(all_tools.items()))
            totals[f"active_keys_without_retained_record_{suffix}"] = len(orphan_keys[days])
            totals[f"calls_without_retained_key_{suffix}"] = orphan_calls[days]
            gaps = sorted(day for day in gap_days if lower[days] // DAY <= day <= now // DAY)
            totals[f"usage_gap_utc_dates_{suffix}"] = [_utc(day * DAY)[:10] for day in gaps]
            totals[f"usage_window_has_known_gaps_{suffix}"] = lower[days] < started or bool(gaps) or gap_unavailable

        ext_7d_repeat = bucket_metrics["external_human"]["repeat_keys_2plus_7d"]
        anon_7d_repeat = anon_summary["repeat_ips_2plus_calls_7d"]
        traction = {
            "external_human_keys_total": bucket_metrics["external_human"]["keys_issued_total"],
            "external_human_keys_7d": bucket_metrics["external_human"]["keys_issued_7d"],
            "external_human_active_7d": bucket_metrics["external_human"]["active_keys_7d"],
            "external_human_repeat_2plus_calls_7d": ext_7d_repeat,
            "anonymous_trial_unique_ips_7d": anon_summary["unique_ips_7d"],
            "anonymous_trial_repeat_2plus_ips_7d": anon_7d_repeat,
            "total_real_external_callers_2plus_7d": ext_7d_repeat + anon_7d_repeat,
        }
        return {"product": self.product, "as_of": _utc(now), "usage_history_started_at": _utc(started),
                "attribution_version": 3, "missed_calls_since_process_start": dropped,
                **totals, "active_keys": active_keys, "inactive_keys": inactive_keys,
                **metrics, "cohorts": bucket_metrics, "anonymous_trial": anon_summary,
                "traction_summary": traction, **extra}

    def router(self):
        router = APIRouter()

        @router.get("/admin/stats", include_in_schema=False)
        def admin_stats(request: Request):
            headers = request.headers.getlist("authorization")
            auth = headers[0].split() if len(headers) == 1 else []
            incoming = auth[1] if len(auth) == 2 and auth[0].lower() == "bearer" else ""
            path = os.environ.get("OA_STATS_ADMIN_KEY_FILE")
            try:
                expected = Path(path).read_text(encoding="ascii").strip() if path else ""
            except (OSError, UnicodeError):
                expected = ""
            if (not ADMIN_TOKEN.fullmatch(expected) or not ADMIN_TOKEN.fullmatch(incoming)
                    or not hmac.compare_digest(incoming, expected)):
                return JSONResponse({"error": "unauthorized"}, status_code=401,
                                    headers={**NO_STORE, "WWW-Authenticate": "Bearer"})
            try:
                rules = _test_rules(os.environ.get("OA_STATS_TEST_RULES_FILE"))
                return JSONResponse(self.snapshot(rules), headers=NO_STORE)
            except (OSError, sqlite3.Error, ValueError):
                return JSONResponse({"error": "stats_unavailable"}, status_code=503, headers=NO_STORE)

        return router
