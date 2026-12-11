"""Metering subsystem: API-key issuing, quota accounting, SQLite (WAL) persistence."""
from __future__ import annotations
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from verified_free_keys import VerifiedFreeKeys

DEFAULT_DB = os.environ.get("MIG_DB_PATH", str(Path(__file__).resolve().parents[1] / "data" / "metering.db"))

TIERS = {
    "free":    {"monthly_quota": 500,    "max_freshness_min": 1440, "price_eur": 0},
    "starter": {"monthly_quota": 10_000, "max_freshness_min": 60, "price_eur": 9},
    "builder": {"monthly_quota": 50_000, "max_freshness_min": 15,   "price_eur": 19},
    "pro_49":  {"monthly_quota": 250_000, "max_freshness_min": 5, "price_eur": 49},
    "pro":     {"monthly_quota": 500_000,"max_freshness_min": 5,    "price_eur": 79},
}


def _conn(db_path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path or DEFAULT_DB, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


class MeteringDB:
    """Thread-safe wrapper. SQLite in WAL mode tolerates concurrent readers;
    a single writer lock avoids 'database is locked' storms under bursts."""

    def __init__(self, db_path: str | None = None):
        self._path = db_path or DEFAULT_DB
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._local = threading.local()
        self._migrate()
        self.verified_keys = VerifiedFreeKeys(
            self._path, "mig_", legacy_adoption_enabled=True, allow_paid_rotation=True,
        )
        self.verified_keys.initialize()

    @property
    def conn(self) -> sqlite3.Connection:
        if not hasattr(self._local, "conn"):
            self._local.conn = _conn(self._path)
        return self._local.conn

    def _migrate(self) -> None:
        with self._lock, self.conn as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS api_keys (
                    key_hash     TEXT PRIMARY KEY,
                    prefix       TEXT NOT NULL,
                    tier         TEXT NOT NULL,
                    created_utc  TEXT NOT NULL,
                    active       INTEGER NOT NULL DEFAULT 1,
                    label        TEXT DEFAULT '',
                    stripe_customer TEXT DEFAULT '',
                    stripe_sub      TEXT DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS usage_month (
                    month     TEXT NOT NULL,           -- 'YYYY-MM'
                    key_hash  TEXT NOT NULL,
                    calls     INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (month, key_hash)
                );
                CREATE TABLE IF NOT EXISTS invoices (
                    id        INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_utc TEXT NOT NULL,
                    source    TEXT NOT NULL,           -- 'stripe'|'crypto'|'comp'
                    external_id  TEXT,
                    tier      TEXT NOT NULL,
                    email     TEXT DEFAULT '',
                    payload_json TEXT DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_usage_month ON usage_month(month);
                CREATE INDEX IF NOT EXISTS idx_invoices_ext ON invoices(external_id);
                """
            )

    # ---- key management -------------------------------------------------
    @staticmethod
    def _hash(raw: str) -> str:
        return hashlib.sha256(raw.encode()).hexdigest()

    def issue_key(self, tier: str = "free", label: str = "", email: str = "") -> str:
        assert tier in TIERS, f"unknown tier {tier}"
        raw = "mig_" + secrets.token_urlsafe(30)
        rec = (
            self._hash(raw),
            raw[:8],
            tier,
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
            1,
            label,
            email,
        )
        with self._lock, self.conn as c:
            c.execute(
                "INSERT INTO api_keys(key_hash,prefix,tier,created_utc,active,label,stripe_customer)"
                " VALUES(?,?,?,?,?,?,?)",
                rec,
            )
        return raw

    def lookup(self, raw_key: str) -> sqlite3.Row | None:
        return self.verified_keys.lookup_on(self.conn, raw_key)

    def deactivate(self, raw_key: str) -> bool:
        with self._lock, self.conn as c:
            c.execute("BEGIN IMMEDIATE")
            row = self.verified_keys.lookup_on(c, raw_key)
            if row is None:
                return False
            c.execute("UPDATE api_keys SET active=0 WHERE key_hash=?", (row["key_hash"],))
        return True

    def set_tier(self, raw_key: str, tier: str) -> bool:
        assert tier in TIERS
        with self._lock, self.conn as c:
            c.execute("BEGIN IMMEDIATE")
            row = self.verified_keys.lookup_on(c, raw_key)
            if row is None:
                return False
            c.execute("UPDATE api_keys SET tier=?,active=1 WHERE key_hash=?", (tier, row["key_hash"]))
        return True

    # ---- quota accounting -----------------------------------------------
    @staticmethod
    def _month() -> str:
        now = datetime.now(timezone.utc)
        return f"{now.year:04d}-{now.month:02d}"

    def usage(self, key_hash: str, *, month: str | None = None) -> int:
        row = self.conn.execute(
            "SELECT calls FROM usage_month WHERE month=? AND key_hash=?",
            (month if month is not None else self._month(), key_hash),
        ).fetchone()
        return row["calls"] if row else 0

    def increment(self, key_hash: str, n: int = 1) -> None:
        m = self._month()
        with self._lock, self.conn as c:
            c.execute(
                "INSERT INTO usage_month(month,key_hash,calls) VALUES(?,?,?) "
                "ON CONFLICT(month,key_hash) DO UPDATE SET calls=calls+?",
                (m, key_hash, n, n),
            )

    def remaining(self, tier: str, key_hash: str) -> int:
        return max(0, TIERS[tier]["monthly_quota"] - self.usage(key_hash))

    # ---- invoices -------------------------------------------------------
    def record_invoice(self, source: str, external_id: str, tier: str, email: str, payload: dict) -> int:
        with self._lock, self.conn as c:
            cur = c.execute(
                "INSERT INTO invoices(created_utc,source,external_id,tier,email,payload_json)"
                " VALUES(?,?,?,?,?,?)",
                (
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    source,
                    external_id,
                    tier,
                    email,
                    json.dumps(payload),
                ),
            )
            return cur.lastrowid or 0

    def invoice_seen(self, external_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM invoices WHERE external_id=?", (external_id,)
        ).fetchone()
        return row is not None

    def stats(self) -> dict:
        month = self._month()
        keys = self.conn.execute("SELECT COUNT(*) c, SUM(active) a FROM api_keys").fetchone()
        usage = self.conn.execute(
            "SELECT COUNT(DISTINCT key_hash) active_users, SUM(calls) calls FROM usage_month WHERE month=?",
            (month,),
        ).fetchone()
        inv = self.conn.execute(
            "SELECT source, tier, COUNT(*) n FROM invoices GROUP BY source, tier"
        ).fetchall()
        return {
            "month": month,
            "keys_total": keys["c"],
            "keys_active": keys["a"] or 0,
            "users_this_month": usage["active_users"] or 0,
            "calls_this_month": usage["calls"] or 0,
            "invoices": [dict(r) for r in inv],
        }
