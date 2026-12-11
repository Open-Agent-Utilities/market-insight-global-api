"""Best-effort notices for a verified quota principal's monthly limit."""
import asyncio
from contextlib import closing
from hashlib import sha256
import logging
import re
import secrets
import sqlite3
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from mig_billing import ORIGIN, PLAN_NAMES, PRICING_URL, SUPPORT_EMAIL
from signup_activation import PRODUCTS, reserve_activation_slot, send_message
from stripe_checkout import NO_STORE
from verified_signup_routes import _mail_token


LOG = logging.getLogger(__name__)
UNSUBSCRIBE_PATH = "/quota-email/unsubscribe"
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")
PAGE_HEADERS = {
    **NO_STORE,
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    ),
}


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS oa_quota_notice_attempts (
        principal TEXT NOT NULL, month TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,
        PRIMARY KEY(principal, month))""")
    db.execute("""CREATE TABLE IF NOT EXISTS oa_quota_notice_opt_out (
        principal TEXT PRIMARY KEY)""")


def _token_hash(token):
    return sha256(token.encode("ascii")).hexdigest()


def _recipient(db, principal):
    # Verified free accounts retain a stable principal on credential rotation.
    # Stripe invoice addresses and legacy signup labels do not establish mailbox proof.
    row = db.execute("""SELECT account.email FROM verified_free_accounts AS account
        JOIN api_keys AS k ON k.key_hash=account.principal_hash
        WHERE account.principal_hash=? AND k.active=1 AND NOT EXISTS
            (SELECT 1 FROM oa_quota_notice_opt_out WHERE principal=?)""",
        (principal, principal)).fetchone()
    return row[0] if row else None


def _unnotified(db, principal, month):
    return db.execute(
        "SELECT 1 FROM oa_quota_notice_attempts WHERE principal=? AND month=?",
        (principal, month),
    ).fetchone() is None


def send(path, principal, tier, now, resets_at_utc, options):
    """Reserve and commit before sending. Ambiguous SMTP failures are never retried."""
    try:
        mail_token = _mail_token()
        if mail_token is None:
            return
        month = now.strftime("%Y-%m")
        name, _, _, _, budget = PRODUCTS["mig"]
        with closing(sqlite3.connect(path, timeout=8)) as db:
            if not _unnotified(db, principal, month) or not _recipient(db, principal):
                return
            with db:
                db.execute("BEGIN IMMEDIATE")
                if not _unnotified(db, principal, month) or not _recipient(db, principal):
                    return
                if not reserve_activation_slot(db, budget, now.timestamp()):
                    return
                token = secrets.token_urlsafe(32)
                db.execute("INSERT INTO oa_quota_notice_attempts VALUES (?, ?, ?)",
                           (principal, month, _token_hash(token)))
            recipient = _recipient(db, principal)
        if not recipient:
            return

        body = (
            f"Your {name} {PLAN_NAMES[tier]} plan reached its monthly API call limit.\n"
            f"Your quota resets at {resets_at_utc}.\n\n"
        )
        if options:
            body += "Higher monthly plans:\n" + "\n".join(
                f'{PLAN_NAMES[plan["tier"]]}: €{plan["price_eur"]} for {plan["quota"]:,} calls. '
                f'{plan["checkout_url"]}' for plan in options
            ) + (
                "\n\nTo upgrade the API key you already use, choose a Checkout link marked "
                "updates_existing_key in that key's quota response. The email links above give you a new API key.\n"
                f"Compare plans: {PRICING_URL}\n"
            )
        else:
            body += f"Questions about your quota? Contact {SUPPORT_EMAIL}.\n"
        body += (f"\nTurn off monthly quota emails: {ORIGIN}{UNSUBSCRIBE_PATH}#{token}\n")
        send_message(mail_token, name, recipient, f"{name} monthly API quota reached", body)
    except Exception:
        # SMTP and storage errors can contain private information.
        LOG.warning("MIG quota email attempt failed")


def _unsubscribe(path, token):
    with closing(sqlite3.connect(path, timeout=8)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT principal FROM oa_quota_notice_attempts WHERE token_hash=?",
                         (_token_hash(token),)).fetchone()
        if row is None:
            return False
        db.execute("INSERT OR IGNORE INTO oa_quota_notice_opt_out VALUES (?)", row)
        return True


def router(path, template):
    routes = APIRouter()

    def page(status=200, result=None):
        return HTMLResponse(template.render(result=result), status_code=status, headers=PAGE_HEADERS)

    @routes.get(UNSUBSCRIBE_PATH, include_in_schema=False)
    def confirm():
        return page()

    @routes.post(UNSUBSCRIBE_PATH, include_in_schema=False)
    async def unsubscribe(request: Request):
        if request.headers.get("content-type", "").split(";", 1)[0].strip() != "application/x-www-form-urlencoded":
            return page(400, "invalid")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 256:
                return page(400, "invalid")
            body.extend(chunk)
        try:
            token = parse_qs(body.decode("ascii"), max_num_fields=1).get("token", [""])[0]
        except ValueError:
            return page(400, "invalid")
        if not TOKEN_PATTERN.fullmatch(token):
            return page(400, "invalid")
        try:
            unsubscribed = await asyncio.to_thread(_unsubscribe, path, token)
        except sqlite3.Error:
            LOG.warning("MIG quota email unsubscribe failed")
            return page(503, "unavailable")
        return page(result="done") if unsubscribed else page(400, "invalid")

    return routes
