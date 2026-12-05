"""Authenticate Stripe callbacks and claim only supported paid checkout sessions."""
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from hmac import compare_digest, digest
import html
import json
import re
import secrets
import sqlite3
import time
from urllib.parse import urlsplit

from fastapi import HTTPException
from fastapi.responses import HTMLResponse
import httpx

from gateway_guard import bounded_body


NO_STORE = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}
EVENT_TYPES = frozenset({"checkout.session.completed", "checkout.session.async_payment_succeeded"})
SESSION_ID = re.compile(r"cs_(?:live|test)_[a-zA-Z0-9]{12,160}")
HOSTS = {
    "mig": "market-insight-global.com",
    "registrylens": "global-transit-authority.org",
    "edgescope": "edge-compliance-node.org",
    "breachwatch": "identity-breach-response.org",
    "onchainwatch": "digital-asset-mart.org",
    "dropradar": "consensus-protocol-v4.org",
}


def verified_event(payload, signature, signing_key, *, now=None):
    if not signing_key:
        raise HTTPException(503, detail={"error": "billing_verification_unavailable"})
    fields = [part.strip().partition("=") for part in signature.split(",")]
    times = [value for name, sep, value in fields if name == "t" and sep]
    candidates = [value for name, sep, value in fields if name == "v1" and sep]
    if (len(times) != 1 or not re.fullmatch(r"[0-9]{1,14}", times[0])
            or not 1 <= len(candidates) <= 8 or abs((time.time() if now is None else now) - int(times[0])) > 300):
        raise HTTPException(400, detail={"error": "bad_signature"})
    expected = digest(signing_key.encode(), times[0].encode("ascii") + b"." + payload, "sha256").hex()
    if not any(re.fullmatch(r"[0-9a-f]{64}", candidate) and compare_digest(expected, candidate)
               for candidate in candidates):
        raise HTTPException(400, detail={"error": "bad_signature"})
    try:
        event = json.loads(payload)
    except (ValueError, RecursionError):
        raise HTTPException(400, detail={"error": "bad_json"}) from None
    if not isinstance(event, dict):
        raise HTTPException(400, detail={"error": "bad_json"})
    return event


async def read_event(request, signing_key):
    signature = request.headers.get("Stripe-Signature", "")
    if not signing_key:
        raise HTTPException(503, detail={"error": "billing_verification_unavailable"})
    if not signature or len(signature) > 2048:
        raise HTTPException(400, detail={"error": "bad_signature"})
    return verified_event(await bounded_body(request, 262144), signature, signing_key)


def paid_session(session, product, prices):
    if not isinstance(session, dict) or session.get("object") != "checkout.session":
        return None
    identifier, tier = session.get("id"), session.get("client_reference_id")
    metadata = session.get("metadata") or {}
    if (not isinstance(identifier, str) or not SESSION_ID.fullmatch(identifier)
            or not isinstance(tier, str) or tier not in prices or not isinstance(metadata, dict)
            or session.get("payment_status") != "paid" or session.get("currency") != "eur"):
        return None
    owner = metadata.get("oa_product")
    if owner != product:
        if owner is not None:
            return None
        success = session.get("success_url")
        try:
            expected = urlsplit(success) if isinstance(success, str) else None
        except ValueError:
            return None
        if not expected or expected.scheme != "https" or expected.netloc != HOSTS[product] or expected.path != "/thanks":
            return None
    price = session.get("amount_total")
    if type(price) is not int or price != prices[tier] or session.get("mode") != "subscription":
        return None
    details = session.get("customer_details") or {}
    email = details.get("email", "") if isinstance(details, dict) else ""
    if not isinstance(email, str) or len(email) > 254:
        return None
    return identifier, tier, email.strip().lower()


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS oa_paid_claims (
        session_id TEXT PRIMARY KEY, principal_hash TEXT NOT NULL UNIQUE
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS oa_stripe_events (
        event_id TEXT PRIMARY KEY
    )""")
    db.execute("""UPDATE invoices SET payload_json=json_remove(payload_json,'$._issued_key')
                  WHERE source='stripe' AND json_valid(payload_json)
                  AND json_type(payload_json,'$._issued_key') IS NOT NULL""")


def record_payment(db, payment):
    session, tier, email = payment
    existing = db.execute("SELECT tier, email FROM invoices WHERE source='stripe' AND external_id=? ORDER BY id LIMIT 1",
                          (session,)).fetchone()
    if existing is not None:
        return existing[0] == tier and (existing[1] or "").strip().lower() == email
    db.execute("""INSERT INTO invoices(created_utc,source,external_id,tier,email,payload_json)
                  VALUES(?, 'stripe', ?, ?, ?, '{}')""",
               (datetime.now(timezone.utc).isoformat(timespec="seconds"), session, tier, email))
    return True


def claim_key(db, payment, prefix, email_column):
    assert email_column in ("email", "stripe_customer")
    session, tier, email = payment
    if not record_payment(db, payment) or db.execute(
            "SELECT 1 FROM oa_paid_claims WHERE session_id=?", (session,)).fetchone():
        return None
    if db.execute("SELECT 1 FROM api_keys WHERE label=?", ("stripe:" + session,)).fetchone():
        return None
    raw = prefix + secrets.token_urlsafe(30)
    principal = sha256(raw.encode()).hexdigest()
    db.execute(f"""INSERT INTO api_keys(key_hash,prefix,tier,created_utc,active,label,{email_column})
          VALUES (?,?,?,?,1,?,?)""",
               (principal, raw[:8], tier, datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "stripe:" + session, email))
    db.execute("INSERT INTO oa_paid_claims VALUES(?,?)", (session, principal))
    return raw


def webhook_reply(event, connect, product, prices):
    payload = event.get("data")
    payment = paid_session(payload.get("object"), product, prices) if (
        isinstance(payload, dict) and isinstance(event.get("type"), str) and event["type"] in EVENT_TYPES) else None
    if payment is not None:
        event_id = event.get("id")
        if not isinstance(event_id, str) or not event_id:
            raise HTTPException(400, detail={"error": "bad_json"})
        try:
            with closing(connect()) as db, db:
                db.execute("PRAGMA busy_timeout=1000")
                db.execute("BEGIN IMMEDIATE")
                receipt = db.execute(
                    "INSERT INTO oa_stripe_events(event_id) VALUES (?) ON CONFLICT(event_id) DO NOTHING",
                    (event_id,),
                )
                if receipt.rowcount:
                    record_payment(db, payment)
        except sqlite3.OperationalError as exc:
            if (getattr(exc, "sqlite_errorcode", 0) & 0xFF) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            raise HTTPException(503, detail={"error": "billing_storage_busy"}) from None
    return {"ok": True, "data": {"received": True}}


def subscription_matches(session, amount):
    subscription = session.get("subscription")
    if (not isinstance(subscription, dict) or subscription.get("status") != "active"
            or not session.get("customer") or subscription.get("customer") != session["customer"]):
        return False
    collection = subscription.get("items")
    items = collection.get("data") if isinstance(collection, dict) else None
    if not isinstance(items, list) or len(items) != 1 or collection.get("has_more"):
        return False
    line = items[0]
    price = line.get("price") if isinstance(line, dict) else None
    if not isinstance(price, dict) or line.get("quantity") != 1:
        return False
    cadence = price.get("recurring")
    return (price.get("currency") == "eur" and price.get("unit_amount") == amount
            and isinstance(cadence, dict) and cadence.get("interval") == "month"
            and cadence.get("interval_count") == 1)


async def fetch_paid_session(session_id, secret, product, prices):
    if not SESSION_ID.fullmatch(session_id) or not secret:
        return None
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            response = await client.get("https://api.stripe.com/v1/checkout/sessions/" + session_id,
                                        params={"expand[]": "subscription"},
                                        headers={"Authorization": "Bearer " + secret})
        if response.status_code != 200:
            return None
        session = response.json()
        payment = paid_session(session, product, prices)
        if payment is None or not subscription_matches(session, prices[payment[1]]):
            return None
    except (httpx.HTTPError, ValueError):
        return None
    return payment if payment and payment[0] == session_id else None


async def thank_you(connect, product, prices, prefix, email_column, session_id, secret, help_text):
    payment = await fetch_paid_session(session_id, secret, product, prices)
    if payment:
        with closing(connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            key = claim_key(db, payment, prefix, email_column)
        if key:
            return HTMLResponse("<h2>Save your API key</h2><p>Tier: " + html.escape(payment[1]) +
                                "</p><pre>" + html.escape(key) + "</pre>", headers=NO_STORE)
    return HTMLResponse("<h2>Thanks for your order</h2>" + help_text, headers=NO_STORE)
