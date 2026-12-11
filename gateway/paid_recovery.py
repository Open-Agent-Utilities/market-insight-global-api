"""One-time mailbox proof for recovery of an existing paid MIG purchase."""
import asyncio
import os
from hashlib import sha256
from hmac import compare_digest
import re
import secrets
import sqlite3

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

import stripe_checkout
from metering import TIERS
from mig_subscriptions import claim_legacy_key, legacy_payment, link_legacy_claim
from verified_free_keys import VerificationError, VerifiedFreeKeys
from verified_signup_routes import _body, _mail_token, _send_code, _verification_error


PROOF = re.compile(r"[A-Za-z0-9_-]{32}")
CHALLENGE = re.compile(r"[A-Za-z0-9_-]{24}")
PAID_TIERS = tuple(tier for tier in TIERS if tier != "free")
PAID_TIER_BINDS = ",".join("?" for _ in PAID_TIERS)


def hash_value(value):
    return sha256(value.encode("ascii")).hexdigest()


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS paid_key_credentials (
        principal_hash TEXT PRIMARY KEY, credential_hash TEXT NOT NULL UNIQUE
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS paid_key_challenges (
        id TEXT PRIMARY KEY, email TEXT NOT NULL, session_id TEXT, tier TEXT,
        expected_credential TEXT, proof_hash TEXT NOT NULL, requested_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL, delivered INTEGER NOT NULL DEFAULT 0,
        consumed INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS paid_key_challenges_email_time ON paid_key_challenges(email,requested_at)")


class PaidRecovery(VerifiedFreeKeys):
    def _holder(self, db, session):
        rows = db.execute("""SELECT k.key_hash,k.active,COALESCE(p.credential_hash,k.key_hash) AS current_credential
            FROM api_keys AS k LEFT JOIN oa_paid_claims AS c ON c.principal_hash=k.key_hash
            LEFT JOIN paid_key_credentials AS p ON p.principal_hash=k.key_hash
            WHERE (c.session_id=? OR k.label=?)
            ORDER BY (c.session_id IS NOT NULL) DESC, k.created_utc DESC, k.key_hash DESC LIMIT 2""",
            (session, "stripe:" + session)).fetchall()
        return rows[0] if len(rows) == 1 else None

    def start_paid(self, email, send, session_id=None):
        email = self._email(email)
        if session_id is not None and (not isinstance(session_id,str) or not stripe_checkout.SESSION_ID.fullmatch(session_id)):
            raise VerificationError("invalid_arguments")
        challenge = secrets.token_urlsafe(18)
        code = secrets.token_urlsafe(24)
        with self._transaction() as db:
            now = int(self.clock())
            db.execute("DELETE FROM paid_key_challenges WHERE requested_at<=?", (now - 86400,))
            recent = db.execute("SELECT max(requested_at),count(*) FROM paid_key_challenges WHERE email=?", (email,)).fetchone()
            starts = db.execute("SELECT count(*) FROM paid_key_challenges WHERE requested_at>?", (now - 3600,)).fetchone()[0]
            if starts >= self.REQUESTS_PER_SOURCE_HOUR or recent[1] >= self.SENDS_PER_RECIPIENT_DAY:
                raise VerificationError("verification_rate_limited", retry_after=3600 if starts >= self.REQUESTS_PER_SOURCE_HOUR else 86400)
            if recent[0] is not None and recent[0] + self.RESEND_SECONDS > now:
                raise VerificationError("verification_rate_limited", retry_after=self.RESEND_SECONDS)
            self._reserve_send(db, now)
            purchase = db.execute(f"""SELECT external_id,tier FROM invoices AS i
                WHERE source='stripe' AND external_id LIKE 'cs_%' AND tier IN ({PAID_TIER_BINDS}) AND lower(trim(email))=?
                AND (? IS NULL OR external_id=?)
                AND NOT EXISTS (SELECT 1 FROM oa_mig_subscriptions WHERE session_id=i.external_id AND source='owner')
                ORDER BY id DESC LIMIT 1""", (*PAID_TIERS, email, session_id, session_id)).fetchone()
            session, tier = tuple(purchase) if purchase else (None, None)
            holder = self._holder(db, session) if session else None
            expected = holder["current_credential"] if holder else None
            db.execute("""INSERT INTO paid_key_challenges
                   (id,email,session_id,tier,expected_credential,proof_hash,requested_at,expires_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                       (challenge,email,session,tier,expected,hash_value(code),now,now+self.TTL))
        try:
            send(email, code)
        except Exception:
            raise VerificationError("verification_delivery_unavailable") from None
        with self._transaction() as db:
            db.execute("UPDATE paid_key_challenges SET delivered=1 WHERE id=?", (challenge,))
        return challenge

    def _pending_paid(self, db, challenge):
        return db.execute("""SELECT * FROM paid_key_challenges WHERE id=? AND delivered=1
            AND consumed=0 AND expires_at>? AND attempts<?""",
            (challenge,int(self.clock()),self.MAX_ATTEMPTS)).fetchone()

    def complete_paid(self, challenge, code, verify_checkout):
        if (not isinstance(challenge, str) or not CHALLENGE.fullmatch(challenge)
                or not isinstance(code, str) or not PROOF.fullmatch(code)):
            raise VerificationError("verification_invalid")
        with self._transaction() as db:
            pending = self._pending_paid(db, challenge)
            if pending is None:
                raise VerificationError("verification_invalid")
            correct = compare_digest(pending["proof_hash"], hash_value(code))
            if not correct:
                db.execute("UPDATE paid_key_challenges SET attempts=attempts+1 WHERE id=?", (challenge,))
        if not correct:
            raise VerificationError("verification_invalid")
        session, tier, email = (pending[field] for field in ("session_id", "tier", "email"))
        confirmed = verify_checkout(session) if session else None
        if session and confirmed is None:
            raise VerificationError("verification_delivery_unavailable")
        with self._transaction() as db:
            latest = self._pending_paid(db, challenge)
            if latest is not None:
                db.execute("UPDATE paid_key_challenges SET consumed=1 WHERE id=?", (challenge,))
                if confirmed and confirmed.payment == (session, tier, email):
                    key = self._rotate(db, latest, confirmed)
                    if key:
                        return key
        raise VerificationError("verification_invalid")

    def _rotate(self, db, pending, checkout):
        session, tier, email = (pending[field] for field in ("session_id", "tier", "email"))
        if not session or not stripe_checkout.SESSION_ID.fullmatch(session) or tier not in PAID_TIERS:
            return None
        if not db.execute("""SELECT 1 FROM invoices WHERE external_id=? AND source='stripe' AND tier=?
                          AND lower(trim(email))=?""", (session,tier,email)).fetchone():
            return None
        holder = self._holder(db, session)
        if holder is None:
            if pending["expected_credential"] is not None:
                return None
            return claim_legacy_key(db, checkout)
        principal = holder["key_hash"]
        if not holder["active"] or holder["current_credential"] != pending["expected_credential"]:
            return None
        key = self.key_prefix + secrets.token_urlsafe(30)
        current = hash_value(key)
        if db.execute("""SELECT 1 FROM api_keys WHERE key_hash=? UNION ALL
                        SELECT 1 FROM verified_free_accounts WHERE credential_hash=? UNION ALL
                        SELECT 1 FROM paid_key_credentials WHERE credential_hash=? LIMIT 1""",
                      (current,current,current)).fetchone():
            return None
        if db.execute("SELECT 1 FROM verified_free_accounts WHERE principal_hash=?", (principal,)).fetchone():
            return None
        if not link_legacy_claim(db, checkout, principal):
            return None
        db.execute("""INSERT INTO paid_key_credentials VALUES (?,?)
                      ON CONFLICT(principal_hash) DO UPDATE SET credential_hash=excluded.credential_hash""",
                   (principal,current))
        db.execute("INSERT OR IGNORE INTO oa_paid_claims VALUES (?,?)", (session,principal))
        db.execute("UPDATE api_keys SET prefix=? WHERE key_hash=?", (key[:8],principal))
        db.execute("""UPDATE invoices SET payload_json=json_remove(payload_json,'$._issued_key')
                      WHERE source='stripe' AND external_id=? AND json_valid(payload_json)""", (session,))
        return key


def router(path):
    paid = PaidRecovery(path, "mig_", daily_send_limit=24)
    router = APIRouter()

    @router.post("/keys/paid-recovery", include_in_schema=False)
    async def start(request: Request):
        token = _mail_token()
        if token is None:
            raise HTTPException(503, detail={"error": "paid_recovery_unavailable"}, headers=stripe_checkout.NO_STORE)
        body = await _body(request, {"email", "session_id"})
        try:
            challenge = await asyncio.to_thread(paid.start_paid, body.get("email"),
                         lambda recipient, code: _send_code(token, "Market Insight Global paid key recovery", recipient, code),
                         body.get("session_id"))
        except VerificationError as error:
            raise _verification_error(error) from None
        except sqlite3.OperationalError:
            raise HTTPException(503, detail={"error": "paid_recovery_unavailable"}, headers=stripe_checkout.NO_STORE) from None
        return JSONResponse({"ok": True, "data": {"challenge_id": challenge, "expires_in": paid.TTL}},
                            status_code=202, headers=stripe_checkout.NO_STORE)

    @router.post("/keys/paid-recovery/confirm", include_in_schema=False)
    async def confirm(request: Request):
        body = await _body(request, {"challenge_id", "code"})
        try:
            key = await asyncio.to_thread(
                paid.complete_paid, body.get("challenge_id"), body.get("code"),
                lambda session: asyncio.run(legacy_payment(session, os.environ.get("STRIPE_SECRET_KEY", ""))),
            )
        except VerificationError as error:
            raise _verification_error(error) from None
        except sqlite3.OperationalError:
            raise HTTPException(503, detail={"error": "paid_recovery_unavailable"}, headers=stripe_checkout.NO_STORE) from None
        return JSONResponse({"ok": True, "data": {"api_key": key}}, headers=stripe_checkout.NO_STORE)

    return router
