"""SQLite core for mailbox-verified product credentials and stable ownership."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
from hmac import compare_digest
import re
import secrets
import sqlite3
import time


class VerificationError(Exception):
    def __init__(self, code, *, retry_after=None):
        super().__init__(code)
        self.retry_after = retry_after


class VerifiedFreeKeys:
    TTL = 15 * 60
    RESEND_SECONDS = 120
    REQUESTS_PER_SOURCE_HOUR = 5
    REQUESTS_PER_MINUTE = 60
    SENDS_PER_RECIPIENT_DAY = 3
    MAX_ATTEMPTS = 5

    def __init__(self, path, key_prefix, *, clock=time.time, legacy_adoption_enabled=False, allow_paid_rotation=False,
                 daily_send_limit=None):
        self.path = path
        self.key_prefix = key_prefix
        self.clock = clock
        self.legacy_adoption_enabled = legacy_adoption_enabled is True
        self.allow_paid_rotation = allow_paid_rotation is True
        if daily_send_limit is not None and (type(daily_send_limit) is not int or daily_send_limit < 1):
            raise ValueError("Invalid daily verification email limit")
        self.daily_send_limit = daily_send_limit

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path, timeout=8)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _digest(value):
        return hashlib.sha256(value.encode("ascii")).hexdigest()

    @staticmethod
    def _email(value):
        if not isinstance(value, str) or not value.isascii():
            raise VerificationError("invalid_email")
        email = value.strip().lower()
        local, at, domain = email.rpartition("@")
        labels = domain.split(".")
        if (not at or len(email) > 254 or not 1 <= len(local) <= 64
                or not re.fullmatch(r"[a-z0-9.!#$%&'*+/=?^_\x60{|}~-]+", local)
                or local.startswith(".") or local.endswith(".") or ".." in local
                or len(labels) < 2 or any(
                    not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                    for label in labels)):
            raise VerificationError("invalid_email")
        return email

    def initialize(self):
        with self._transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS paid_key_credentials (
                principal_hash TEXT PRIMARY KEY, credential_hash TEXT NOT NULL UNIQUE
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS verified_free_accounts (
                email TEXT PRIMARY KEY, principal_hash TEXT NOT NULL UNIQUE,
                credential_hash TEXT NOT NULL UNIQUE
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS free_key_challenges (
                id TEXT PRIMARY KEY, email TEXT NOT NULL, scope_hash TEXT NOT NULL,
                proof_hash TEXT NOT NULL, legacy_hash TEXT, expected_credential TEXT,
                start_fresh INTEGER NOT NULL,
                requested_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
                delivered INTEGER NOT NULL DEFAULT 0, consumed INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0
            )""")
            db.execute("""CREATE INDEX IF NOT EXISTS free_key_challenge_address_time
                       ON free_key_challenges(email, requested_at)""")
            db.execute("""CREATE INDEX IF NOT EXISTS free_key_challenge_scope_time
                       ON free_key_challenges(scope_hash, requested_at)""")
            db.execute("""CREATE TABLE IF NOT EXISTS free_key_email_days (
                utc_day INTEGER PRIMARY KEY, attempts INTEGER NOT NULL
            )""")

            columns = {row["name"] for row in db.execute("PRAGMA table_info(free_key_challenges)")}
            if "signup_attribution" not in columns:
                db.execute("ALTER TABLE free_key_challenges ADD COLUMN signup_attribution TEXT")
            db.execute("""CREATE TABLE IF NOT EXISTS oa_signup_attribution (
                principal TEXT PRIMARY KEY, source TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS oa_welcome_mail_days (
                utc_day INTEGER PRIMARY KEY, attempts INTEGER NOT NULL
            )""")

    def start(self, email, trusted_scope, send, *, legacy_key=None, start_fresh=False, attribution=None):
        """Reserve a bounded email challenge, then send through the supplied mail transport."""
        email = self._email(email)
        if not isinstance(trusted_scope, str) or not re.fullmatch(r"[!-~]{1,128}", trusted_scope):
            raise VerificationError("invalid_rate_scope")
        if legacy_key is not None and (
                not isinstance(legacy_key, str) or not re.fullmatch(r"[!-~]{1,128}", legacy_key)):
            raise VerificationError("invalid_credential")
        if not isinstance(start_fresh, bool) or (start_fresh and legacy_key):
            raise VerificationError("invalid_recovery_choice")
        old_hash = self._digest(legacy_key) if legacy_key else None
        scope_hash = self._digest(trusted_scope)
        challenge_id = secrets.token_urlsafe(18)
        code = secrets.token_urlsafe(6)
        with self._transaction() as db:
            now = int(self.clock())
            db.execute("DELETE FROM free_key_challenges WHERE requested_at <= ?", (now - 86400,))
            wait = self._retry_after(db, email, scope_hash, now)
            if wait is not None:
                code, seconds = wait
                raise VerificationError(code, retry_after=seconds)
            if self.daily_send_limit is not None:
                self._reserve_send(db, now)
            existing = db.execute(
                "SELECT credential_hash FROM verified_free_accounts WHERE email=?", (email,),
            ).fetchone()
            db.execute("""INSERT INTO free_key_challenges
                (id,email,scope_hash,proof_hash,legacy_hash,expected_credential,start_fresh,requested_at,
                 expires_at,signup_attribution)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (challenge_id, email, scope_hash, self._digest(code), old_hash,
                 existing["credential_hash"] if existing else None, start_fresh, now, now + self.TTL,
                 json.dumps(attribution) if attribution else None))
        try:
            send(email, code)
        except Exception:
            raise VerificationError("verification_delivery_unavailable") from None
        with self._transaction() as db:
            db.execute("UPDATE free_key_challenges SET delivered=1 WHERE id=?", (challenge_id,))
        return challenge_id

    def _retry_after(self, db, email, scope_hash, now):
        resend = db.execute("SELECT max(requested_at) FROM free_key_challenges WHERE email=?", (email,)).fetchone()[0]
        scoped = db.execute(
            "SELECT requested_at FROM free_key_challenges WHERE scope_hash=? "
            "ORDER BY requested_at DESC LIMIT 1 OFFSET ?", (scope_hash, self.REQUESTS_PER_SOURCE_HOUR - 1),
        ).fetchone()
        total = db.execute(
            "SELECT requested_at FROM free_key_challenges ORDER BY requested_at DESC LIMIT 1 OFFSET ?",
            (self.REQUESTS_PER_MINUTE - 1,),
        ).fetchone()
        rate = max(0, resend + self.RESEND_SECONDS - now if resend is not None else 0,
                   scoped[0] + 3600 - now if scoped else 0,
                   total[0] + 60 - now if total else 0)
        daily = 0
        if self.daily_send_limit is not None:
            recipient = db.execute(
                "SELECT requested_at FROM free_key_challenges WHERE email=? "
                "ORDER BY requested_at DESC LIMIT 1 OFFSET ?", (email, self.SENDS_PER_RECIPIENT_DAY - 1),
            ).fetchone()
            if recipient:
                rate = max(rate, recipient[0] + 86400 - now)
            utc_day = now // 86400
            sent = db.execute("SELECT attempts FROM free_key_email_days WHERE utc_day=?", (utc_day,)).fetchone()
            if sent and sent[0] >= self.daily_send_limit:
                daily = (utc_day + 1) * 86400 - now
        if rate or daily:
            code = "verification_rate_limited" if rate else "verification_daily_limit"
            # Round up to avoid disclosing the exact time of another request for this email.
            seconds = ((now + max(rate, daily) + 59) // 60) * 60 - now
            return code, seconds
        return None

    def _reserve_send(self, db, now):
        utc_day = now // 86400
        reserved = db.execute("""INSERT INTO free_key_email_days (utc_day, attempts) VALUES (?, 1)
            ON CONFLICT(utc_day) DO UPDATE SET attempts=attempts+1 WHERE attempts < ?""",
            (utc_day, self.daily_send_limit))
        if reserved.rowcount != 1:
            raise VerificationError("verification_daily_limit", retry_after=(utc_day + 1) * 86400 - now)
        db.execute("DELETE FROM free_key_email_days WHERE utc_day < ?", (utc_day - 32,))

    @staticmethod
    def _pending(db, challenge_id, expected_email, now):
        return db.execute(
            """SELECT * FROM free_key_challenges WHERE id=? AND delivered=1 AND consumed=0
               AND expires_at>? AND attempts<? AND (? IS NULL OR email=?)""",
            (challenge_id, now, VerifiedFreeKeys.MAX_ATTEMPTS, expected_email, expected_email),
        ).fetchone()

    def complete(self, challenge_id, code, *, expected_email=None, on_new_key=None, include_tier=False):
        """Consume one delivered verification challenge and issue or rotate a free credential."""
        if (not isinstance(challenge_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{24}", challenge_id)
                or not isinstance(code, str) or not re.fullmatch(r"(?:[A-Za-z0-9_-]{8}|[A-Za-z0-9_-]{32})", code)):
            raise VerificationError("verification_invalid")
        with closing(sqlite3.connect(self.path, timeout=8)) as db:
            if not self._pending(db, challenge_id, expected_email, int(self.clock())):
                raise VerificationError("verification_invalid")
        with self._transaction() as db:
            now = int(self.clock())
            pending = self._pending(db, challenge_id, expected_email, now)
            if not pending:
                raise VerificationError("verification_invalid")
            if compare_digest(pending["proof_hash"], self._digest(code)):
                key, new_recipient, tier = self._issue(db, pending, now)
            else:
                db.execute("UPDATE free_key_challenges SET attempts=attempts+1 WHERE id=?", (challenge_id,))
                key = None
        if key is None:
            raise VerificationError("verification_invalid")
        if new_recipient is not None and on_new_key is not None:
            on_new_key(new_recipient, key)
        return (key, tier) if include_tier else key

    def _issue(self, db, pending, now):
        email = pending["email"]
        account = db.execute("SELECT * FROM verified_free_accounts WHERE email=?", (email,)).fetchone()
        current = account["credential_hash"] if account else None
        if current != pending["expected_credential"]:
            raise VerificationError("verification_invalid")
        if account and pending["start_fresh"]:
            raise VerificationError("verified_account_already_exists")
        key = self.key_prefix + secrets.token_urlsafe(30)
        credential = self._digest(key)
        collision = db.execute("""SELECT 1 FROM api_keys WHERE key_hash=?
            UNION ALL SELECT 1 FROM verified_free_accounts WHERE credential_hash=?
            UNION ALL SELECT 1 FROM paid_key_credentials WHERE credential_hash=? LIMIT 1""",
            (credential, credential, credential)).fetchone()
        if collision:
            raise VerificationError("key_recovery_unavailable")
        if account:
            principal = account["principal_hash"]
            holder = db.execute("SELECT active, tier FROM api_keys WHERE key_hash=?", (principal,)).fetchone()
            if not holder or not holder["active"] or (holder["tier"] != "free" and not self.allow_paid_rotation):
                raise VerificationError("key_recovery_unavailable")
            tier = holder["tier"]
            if pending["legacy_hash"] and pending["legacy_hash"] != current:
                raise VerificationError("key_recovery_unavailable")
            db.execute("UPDATE verified_free_accounts SET credential_hash=? WHERE email=?", (credential, email))
        else:
            principal = self._new_or_claimed_principal(db, pending, now, key[:8])
            db.execute("INSERT INTO verified_free_accounts VALUES (?,?,?)", (email, principal, credential))
            tier = "free"
        new_recipient = email if account is None and not pending["legacy_hash"] else None
        if new_recipient is not None and pending["signup_attribution"]:
            db.execute("INSERT INTO oa_signup_attribution VALUES (?, ?)",
                       (principal, pending["signup_attribution"]))
        db.execute("UPDATE api_keys SET prefix=? WHERE key_hash=?", (key[:8], principal))
        db.execute("UPDATE free_key_challenges SET consumed=1 WHERE id=?", (pending["id"],))
        return key, new_recipient, tier

    def _new_or_claimed_principal(self, db, pending, now, prefix):
        email, legacy = pending["email"], pending["legacy_hash"]
        label = "self-serve:" + email
        if legacy:
            if not self.legacy_adoption_enabled:
                raise VerificationError("legacy_recovery_unavailable")
            holder = db.execute("""SELECT 1 FROM api_keys WHERE key_hash=? AND active=1
                AND tier='free' AND lower(trim(label))=? AND NOT EXISTS
                (SELECT 1 FROM verified_free_accounts WHERE principal_hash=?)""",
                (legacy, label, legacy)).fetchone()
            if not holder:
                raise VerificationError("key_recovery_unavailable")
            return legacy
        if not pending["start_fresh"] and db.execute("""SELECT 1 FROM api_keys
                WHERE active=1 AND tier='free' AND lower(trim(label))=? LIMIT 1""", (label,)).fetchone():
            raise VerificationError("legacy_recovery_choice_required")
        principal = secrets.token_hex(32)
        created = datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds")
        db.execute("""INSERT INTO api_keys(key_hash,prefix,tier,created_utc,active,label)
                      VALUES (?,?,'free',?,1,'verified-free')""", (principal, prefix, created))
        return principal

    def lookup(self, raw):
        """Resolve the accepted credential to a principal without rescoping business rows."""
        with closing(sqlite3.connect(self.path, timeout=8)) as db:
            db.row_factory = sqlite3.Row
            return self.lookup_on(db, raw)

    def lookup_on(self, db, raw):
        """Resolve within the caller's transaction for administrative mutations."""
        if not isinstance(raw, str) or not re.fullmatch(r"[!-~]{1,128}", raw):
            return None
        credential = self._digest(raw)
        return db.execute("""SELECT k.key_hash,k.tier,k.active,? AS credential_hash
            FROM verified_free_accounts AS a JOIN api_keys AS k ON k.key_hash=a.principal_hash
            WHERE a.credential_hash=?
            UNION ALL
            SELECT k.key_hash,k.tier,k.active,? AS credential_hash
            FROM paid_key_credentials AS p JOIN api_keys AS k ON k.key_hash=p.principal_hash
            WHERE p.credential_hash=?
            UNION ALL
            SELECT k.key_hash,k.tier,k.active,? AS credential_hash FROM api_keys AS k
            WHERE k.key_hash=?
            AND NOT EXISTS (SELECT 1 FROM verified_free_accounts AS a WHERE a.principal_hash=k.key_hash)
            AND NOT EXISTS (SELECT 1 FROM paid_key_credentials AS p WHERE p.principal_hash=k.key_hash)""",
            (credential, credential, credential, credential, credential, credential)).fetchone()
