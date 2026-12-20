"""Reconcile MIG Checkout sessions and subscriptions against their quota principals."""
import asyncio
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import html
import re
import sqlite3

from fastapi import HTTPException
from fastapi.responses import HTMLResponse
import httpx

from metering import TIERS
from mig_billing import LEGACY_CHECKOUT_AMOUNTS, LEGACY_QUOTA_PRICE_IDS, quota_checkout_owner
import paid_catalog
import stripe_checkout


_UPDATED = "customer.subscription.updated"
_DELETED = "customer.subscription.deleted"
_FAILED = "invoice.payment_failed"
_INVOICE_EVENTS = {_FAILED, "invoice.paid", "invoice.payment_succeeded"}
_LIFECYCLE_EVENTS = {_UPDATED, _DELETED, *_INVOICE_EVENTS}
_OWNER = re.compile(r"[0-9a-f]{64}")
_RECEIVED = {"ok": True, "data": {"received": True}}


@dataclass(frozen=True)
class Checkout:
    payment: tuple[str, str, str]
    owner: str | None
    subscription: str
    customer: str
    active_tier: str | None = None
    inline_tier: str | None = None


@dataclass(frozen=True)
class Change:
    checkout: Checkout | None
    state: str
    tier: str


@dataclass(frozen=True)
class EarlierGrant:
    session_id: str | None
    change: Change | None


def initialize(db):
    columns = {row[1] for row in db.execute("PRAGMA table_info(oa_stripe_events)")}
    if "mig_subscription_id" not in columns:
        db.execute("ALTER TABLE oa_stripe_events ADD COLUMN mig_subscription_id TEXT")
    if "mig_event_type" not in columns:
        db.execute("ALTER TABLE oa_stripe_events ADD COLUMN mig_event_type TEXT")
    if "mig_entitlement_changed" not in columns:
        db.execute("ALTER TABLE oa_stripe_events ADD COLUMN mig_entitlement_changed INTEGER NOT NULL DEFAULT 0")
    db.execute("CREATE INDEX IF NOT EXISTS oa_mig_stripe_events_subscription ON oa_stripe_events(mig_subscription_id)")
    db.execute("""CREATE TABLE IF NOT EXISTS oa_mig_subscriptions (
        subscription_id TEXT PRIMARY KEY, session_id TEXT NOT NULL UNIQUE,
        principal TEXT, customer_id TEXT NOT NULL,
        tier TEXT NOT NULL, state TEXT NOT NULL, source TEXT NOT NULL, owner_hash TEXT,
        is_inline INTEGER NOT NULL DEFAULT 0
    )""")
    subscription_columns = {row[1] for row in db.execute("PRAGMA table_info(oa_mig_subscriptions)")}
    if "owner_hash" not in subscription_columns:
        db.execute("ALTER TABLE oa_mig_subscriptions ADD COLUMN owner_hash TEXT")
    if "is_inline" not in subscription_columns:
        db.execute("ALTER TABLE oa_mig_subscriptions ADD COLUMN is_inline INTEGER NOT NULL DEFAULT 0")
    db.execute("""CREATE INDEX IF NOT EXISTS oa_mig_subscriptions_principal
        ON oa_mig_subscriptions(principal, state)""")
    db.execute("""CREATE TABLE IF NOT EXISTS oa_mig_prior_grants (
        principal TEXT PRIMARY KEY, tier TEXT NOT NULL, legacy_session_id TEXT
    )""")


def _object(value):
    return value if isinstance(value, dict) else {}


def _stripe_id(value, prefix):
    if isinstance(value, dict):
        value = value.get("id")
    return value if isinstance(value, str) and re.fullmatch(prefix + r"_[A-Za-z0-9]{6,160}", value) else None


def _invoice_subscription(invoice):
    parent = _object(invoice.get("parent"))
    details = _object(parent.get("subscription_details")) if parent.get("type") == "subscription_details" else {}
    modern = _stripe_id(details.get("subscription"), "sub")
    legacy = _stripe_id(invoice.get("subscription"), "sub")
    return None if modern and legacy and modern != legacy else modern or legacy


def _checkout(session):
    metadata = _object(session.get("metadata"))
    owner = metadata.get("oa_quota_owner")
    if session.get("livemode") is not True or session.get("status") != "complete":
        return None
    if "oa_quota_owner" in metadata and (
        metadata.get("oa_product") != "mig" or not isinstance(owner, str) or not _OWNER.fullmatch(owner)
    ):
        return None
    payment = stripe_checkout.paid_session(session, "mig", LEGACY_CHECKOUT_AMOUNTS, allow_inline=True)
    subscription = _stripe_id(session.get("subscription"), "sub")
    customer = _stripe_id(session.get("customer"), "cus")
    if payment and payment[0].startswith("cs_live_") and subscription and customer:
        return Checkout(payment, owner, subscription, customer, inline_tier=metadata.get("oa_tier"))
    return None


def _plan(subscription, *, allow_legacy_inline):
    items = _object(subscription.get("items"))
    lines = items.get("data")
    if not isinstance(lines, list) or len(lines) != 1 or items.get("has_more") is not False:
        return None
    line = _object(lines[0])
    price = _object(line.get("price"))
    cadence = _object(price.get("recurring"))
    if (type(line.get("quantity")) is not int or line["quantity"] != 1
            or price.get("currency") != "eur" or type(price.get("unit_amount")) is not int
            or cadence.get("interval") != "month" or type(cadence.get("interval_count")) is not int
            or cadence["interval_count"] != 1):
        return None
    identifier = _stripe_id(price.get("id"), "price")
    if not identifier:
        return None
    metadata = _object(subscription.get("metadata"))
    if "oa_tier" in metadata:
        tier = metadata["oa_tier"]
        if not isinstance(tier, str) or metadata.get("oa_product") != "mig" or tier not in paid_catalog.PRODUCT_PRICE_EUROS["mig"]:
            return None
        if price["unit_amount"] not in paid_catalog.allowed_amounts_cents("mig", tier):
            return None
        return ("pro" if tier == "pro" and price["unit_amount"] == 7900 else paid_catalog.stored_tier("mig", tier)), identifier
    for tier, amount in LEGACY_CHECKOUT_AMOUNTS.items():
        if price["unit_amount"] == amount:
            if identifier == LEGACY_QUOTA_PRICE_IDS[tier]:
                return tier, identifier
            if allow_legacy_inline:
                return tier, None
    return None


def _unavailable():
    return HTTPException(503, detail={"error": "billing_reconciliation_unavailable"}, headers=stripe_checkout.NO_STORE)


async def _stripe_get(secret, resource, *, params=None, missing_ok=False):
    if not secret:
        raise _unavailable()
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            response = await client.get("https://api.stripe.com/v1/" + resource, params=params,
                                        headers={"Authorization": "Bearer " + secret})
        if response.status_code == 404 and missing_ok:
            return None
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError):
        raise _unavailable() from None
    if not isinstance(data, dict):
        raise _unavailable()
    return data


async def _find_checkout(secret, subscription, customer):
    # A subscription/invoice can reach the endpoint before its Checkout event.
    # Recover the original paid session even for sessions created before subscription metadata was added.
    result = await _stripe_get(secret, "checkout/sessions", params={"subscription": subscription, "limit": 2})
    sessions = result.get("data")
    if not isinstance(sessions, list) or result.get("has_more") is not False:
        raise _unavailable()
    matches = [
        checkout for session in sessions
        if (checkout := _checkout(_object(session))) and checkout.subscription == subscription
        and checkout.customer == customer
    ]
    return matches[0] if len(matches) == 1 else None


def _revision(db, subscription):
    return db.execute("SELECT max(rowid) FROM oa_stripe_events WHERE mig_subscription_id=?", (subscription,)).fetchone()[0]


def _reconciled(db, event_id):
    return db.execute("SELECT 1 FROM oa_stripe_events WHERE event_id=? AND mig_subscription_id IS NOT NULL",
                      (event_id,)).fetchone() is not None


def _snapshot(connect, event_id, subscription):
    with closing(connect()) as db, db:
        db.execute("BEGIN")
        seen = _reconciled(db, event_id)
        binding = db.execute("SELECT * FROM oa_mig_subscriptions WHERE subscription_id=?", (subscription,)).fetchone()
        return seen, binding, _revision(db, subscription)


def _effective_tier(db, principal):
    plans = db.execute("""SELECT tier FROM oa_mig_subscriptions WHERE principal=? AND state='active'
        UNION ALL SELECT tier FROM oa_mig_prior_grants WHERE principal=?""", (principal, principal))
    return max((row[0] for row in plans), key=lambda tier: TIERS[tier]["monthly_quota"], default="free")


def _principal(db, owner):
    # Older sessions carry the stable owner hash only. Never resolve an owner using payer email.
    for (principal,) in db.execute("SELECT key_hash FROM api_keys"):
        if quota_checkout_owner(principal) == owner:
            return principal
    return None


def _legacy_principal(db, session_id):
    claim = db.execute("""SELECT k.key_hash FROM oa_paid_claims AS c
        LEFT JOIN api_keys AS k ON k.key_hash=c.principal_hash WHERE c.session_id=?""", (session_id,)).fetchone()
    if claim:
        return claim[0]
    legacy = db.execute("SELECT key_hash FROM api_keys WHERE label=? LIMIT 2", ("stripe:" + session_id,)).fetchall()
    return legacy[0][0] if len(legacy) == 1 else None


def _historical_owner_claim(db, session_id):
    return db.execute("""SELECT k.key_hash,k.label FROM oa_paid_claims AS c
        LEFT JOIN api_keys AS k ON k.key_hash=c.principal_hash WHERE c.session_id=?""", (session_id,)).fetchone()


def _bound_owner(binding):
    # Older bindings used the same principal for Checkout metadata and metering.
    return binding["owner_hash"] or quota_checkout_owner(binding["principal"])


def _legacy_session(db, principal):
    record = db.execute("""SELECT c.session_id,k.label FROM api_keys AS k
        LEFT JOIN oa_paid_claims AS c ON c.principal_hash=k.key_hash WHERE k.key_hash=?""", (principal,)).fetchone()
    if record:
        label = record[1] or ""
        candidate = record[0] or (label.removeprefix("stripe:") if label.startswith("stripe:") else "")
        if candidate.startswith("cs_live_") and stripe_checkout.SESSION_ID.fullmatch(candidate):
            return candidate
    return None


def _store_change(db, previous, subscription, customer, change, principal, source):
    checkout = change.checkout
    if previous is None:
        if db.execute("SELECT 1 FROM oa_mig_subscriptions WHERE session_id=?", (checkout.payment[0],)).fetchone():
            return False
        if not stripe_checkout.record_payment(db, checkout.payment):
            return False
        db.execute("""INSERT INTO oa_mig_subscriptions
            (subscription_id,session_id,principal,customer_id,tier,state,source,owner_hash,is_inline)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                   (subscription, checkout.payment[0], principal, customer, change.tier, change.state, source,
                    checkout.owner, int(checkout.inline_tier is not None)))
    else:
        db.execute("""UPDATE oa_mig_subscriptions SET tier=?,state=?,principal=?
            WHERE subscription_id=?""", (change.tier, change.state, principal, subscription))
    if principal and source == "legacy":
        session_id = previous["session_id"] if previous else checkout.payment[0]
        db.execute("DELETE FROM oa_mig_prior_grants WHERE principal=? AND legacy_session_id=?", (principal, session_id))
    return True


def _write_change(db, previous, subscription, customer, change, earlier):
    checkout = change.checkout
    source = previous["source"] if previous else ("owner" if checkout.owner else "legacy")
    issued = None
    if source == "owner":
        principal = previous["principal"] if previous else _principal(db, checkout.owner)
        if not previous:
            issued = _historical_owner_claim(db, checkout.payment[0])
            if issued:
                # The prior gateway could already have issued this exact session's
                # separate credential. Preserve that one grant and track its cancellation.
                if not issued["key_hash"] or (issued["key_hash"] != principal
                        and issued["label"] != "stripe:" + checkout.payment[0]):
                    return False, False
                if principal is None and change.state == "active":
                    return False, False
                principal = issued["key_hash"]
        if principal is None:
            return False, False
    else:
        session_id = previous["session_id"] if previous else checkout.payment[0]
        principal = (previous["principal"] if previous else None) or _legacy_principal(db, session_id)
        if principal and checkout and checkout.owner:
            return False, False
    if not _store_change(db, previous, subscription, customer, change, principal, source):
        return False, False
    if principal is None:
        return True, False

    holder = db.execute("SELECT tier FROM api_keys WHERE key_hash=?", (principal,)).fetchone()
    if holder and holder["tier"] != "free" and source == "owner" and previous is None and not issued:
        # Backfill only this key's original anonymous claim. Existing bindings take
        # precedence if a concurrent event already established their Stripe state.
        if earlier and earlier.change:
            legacy = earlier.change.checkout
            known = db.execute("SELECT 1 FROM oa_mig_subscriptions WHERE subscription_id=?",
                               (legacy.subscription,)).fetchone()
            if not known and _legacy_principal(db, legacy.payment[0]) == principal:
                _store_change(db, None, legacy.subscription, legacy.customer, earlier.change, principal, "legacy")
        # If there is no managed prior Stripe binding, retain the preexisting grant.
        # A later verified event for the exact unresolved legacy session replaces it.
        if not db.execute("SELECT 1 FROM oa_mig_subscriptions WHERE principal=? AND subscription_id<>?",
                          (principal, subscription)).fetchone():
            prior_session = earlier.session_id if earlier else None
            db.execute("INSERT OR IGNORE INTO oa_mig_prior_grants VALUES (?,?,?)",
                       (principal, holder["tier"], prior_session))

    after = _effective_tier(db, principal)
    if holder and holder["tier"] != after:
        db.execute("UPDATE api_keys SET tier=? WHERE key_hash=?", (after, principal))
        if after == "free" and holder["tier"] != "free":
            # Keep historical periods and accepted in-flight holds. An accepted call settling
            # after this transaction counts against the new budget.
            month = datetime.now(timezone.utc).strftime("%Y-%m")
            db.execute("DELETE FROM usage_month WHERE month=? AND key_hash=?", (month, principal))
        return True, True
    return True, False


def _commit(connect, event_id, kind, subscription, customer, expected, change, earlier):
    with closing(connect()) as db, db:
        db.execute("PRAGMA busy_timeout=1000")
        db.execute("BEGIN IMMEDIATE")
        if _reconciled(db, event_id):
            return True
        if _revision(db, subscription) != expected:
            return False
        if change:
            current = db.execute("SELECT * FROM oa_mig_subscriptions WHERE subscription_id=?", (subscription,)).fetchone()
            stored, entitlement_changed = _write_change(db, current, subscription, customer, change, earlier)
            if stored:
                # The old gateway only recorded payment. Upgrade its id-only
                # receipt in place logically, with a new rowid for reconciliation ordering.
                db.execute("""INSERT OR REPLACE INTO oa_stripe_events
                    (event_id,mig_subscription_id,mig_event_type,mig_entitlement_changed) VALUES (?,?,?,?)""",
                    (event_id, subscription, kind, entitlement_changed))
        return True


def _invoice_paid(invoice):
    return invoice.get("status") == "paid" and type(invoice.get("amount_remaining")) is int and invoice["amount_remaining"] == 0


def _invoice_paid_for_price(invoice, subscription, expected_price):
    if not expected_price or not _invoice_paid(invoice):
        return False
    lines = _object(invoice.get("lines")).get("data")
    if not isinstance(lines, list):
        return False
    for raw in lines:
        line = _object(raw)
        if line.get("currency") != "eur" or type(line.get("amount")) is not int or line["amount"] <= 0:
            continue
        parent = _object(line.get("parent"))
        detail_kind = parent.get("type")
        detail = _object(parent.get(detail_kind)) if detail_kind in ("invoice_item_details", "subscription_item_details") else {}
        line_sub = _stripe_id(detail.get("subscription") or line.get("subscription"), "sub")
        pricing = _object(line.get("pricing"))
        price = _object(pricing.get("price_details")).get("price") or line.get("price")
        if line_sub == subscription and _stripe_id(price, "price") == expected_price:
            return True
    return False


def _current_state(subscription, invoice, invoice_id, kind, previous):
    status = subscription.get("status")
    if status in ("canceled", "incomplete_expired"):
        return "deleted"
    if status in ("past_due", "unpaid", "incomplete", "paused", "trialing"):
        return "inactive"
    if status != "active":
        raise _unavailable()
    if _invoice_paid(invoice):
        return "active"
    if (kind == _FAILED and invoice.get("id") == invoice_id and invoice.get("status") in ("open", "uncollectible")
            and invoice.get("attempted") is True
            and type(invoice.get("amount_remaining")) is int and invoice["amount_remaining"] > 0):
        return "inactive"
    # Stripe creates a draft/open renewal invoice before charging it. Preserve an
    # existing grant while awaiting the result, but never restore one on a pending invoice.
    return previous["state"] if previous else "inactive"


def _subscription_change(subscription, subscription_id, customer, kind, invoice_id, previous, checkout,
                         *, checkout_price=None):
    if (subscription.get("object") != "subscription" or subscription.get("livemode") is not True
            or subscription.get("id") != subscription_id or _stripe_id(subscription.get("customer"), "cus") != customer):
        raise _unavailable()
    owner_tagged = previous["source"] == "owner" if previous else checkout.owner is not None
    metadata = _object(subscription.get("metadata"))
    owner = _bound_owner(previous) if previous and owner_tagged else (checkout.owner if checkout else None)
    current_tier = previous["tier"] if previous else checkout.payment[1]
    is_inline = previous["is_inline"] if previous else checkout.inline_tier is not None
    if is_inline and (metadata.get("oa_product") != "mig" or "oa_tier" not in metadata
                      or metadata.get("oa_quota_owner") != owner):
        return Change(None, "inactive", current_tier) if previous else None
    if (("oa_product" in metadata and metadata["oa_product"] != "mig")
            or ("oa_quota_owner" in metadata and metadata["oa_quota_owner"] != owner)):
        return None
    if not previous and checkout.inline_tier != metadata.get("oa_tier"):
        return None
    if not previous and checkout.inline_tier and not checkout_price:
        return None
    allow_inline = not owner_tagged and "oa_tier" not in metadata
    plan = _plan(subscription, allow_legacy_inline=allow_inline)
    if plan is None:
        return Change(None, "inactive", current_tier) if previous else None
    tier, price_id = plan
    if not previous and checkout_price and price_id != checkout_price:
        return None
    if tier != current_tier and not price_id:
        return Change(None, "inactive", current_tier) if previous else None
    invoice = _object(subscription.get("latest_invoice"))
    if subscription.get("status") == "active" and (
        not _stripe_id(invoice.get("id"), "in") or invoice.get("object") != "invoice"
        or invoice.get("livemode") is not True or invoice.get("currency") != "eur"
        or _invoice_subscription(invoice) != subscription_id or _stripe_id(invoice.get("customer"), "cus") != customer
    ):
        raise _unavailable()
    state = _current_state(subscription, invoice, invoice_id, kind, previous)
    if ("oa_tier" in metadata and state == "active" and
            (not previous or previous["state"] != "active") and
            not _invoice_paid_for_price(invoice, subscription_id, price_id)):
        return None
    # A paid invoice for the former Price does not authorize a new plan. Retain
    # the established tier while Stripe prepares or retries the change invoice.
    if tier != current_tier and not (state == "active" and _invoice_paid_for_price(invoice, subscription_id, price_id)):
        tier = current_tier
    return Change(checkout, state, tier)


def _earlier_session(connect, checkout):
    with closing(connect()) as db:
        if _historical_owner_claim(db, checkout.payment[0]):
            return None
        principal = _principal(db, checkout.owner)
        if principal and not db.execute("SELECT 1 FROM oa_mig_subscriptions WHERE principal=?", (principal,)).fetchone():
            return _legacy_session(db, principal)
    return None


async def _earlier_grant(connect, secret, checkout):
    session_id = await asyncio.to_thread(_earlier_session, connect, checkout)
    if not session_id or session_id == checkout.payment[0]:
        return EarlierGrant(None, None)
    session = await _stripe_get(secret, "checkout/sessions/" + session_id,
                                params={"expand[]": ["subscription.latest_invoice", "line_items"]}, missing_ok=True)
    original = _checkout(session) if session and session.get("id") == session_id else None
    if not original or original.owner is not None:
        return EarlierGrant(session_id, None)
    price = _inline_checkout_price(session, original)
    state = _subscription_change(_object(session.get("subscription")), original.subscription, original.customer,
                                 _UPDATED, None, None, original, checkout_price=price)
    if state and state.state == "inactive":
        subscription = session["subscription"]
        invoice = _object(subscription.get("latest_invoice"))
        if (subscription.get("status") == "active" and invoice.get("status") in ("draft", "open")
                and invoice.get("attempted") is False):
            state = Change(original, "active", state.tier)
    return EarlierGrant(session_id, state)


async def _reconcile(secret, kind, subscription_id, customer, invoice_id, previous, checkout, event_object):
    if previous and previous["customer_id"] != customer:
        return None
    if previous and checkout:
        expected = _bound_owner(previous) if previous["source"] == "owner" else None
        if checkout.payment[0] != previous["session_id"] or checkout.owner != expected:
            return None
    if previous and previous["state"] == "deleted":
        return Change(None, "deleted", previous["tier"])
    if previous is None and checkout is None:
        if "oa_product" in _object(event_object.get("metadata")) and event_object["metadata"]["oa_product"] != "mig":
            return None
        checkout = await _find_checkout(secret, subscription_id, customer)
        if checkout is None:
            return None
    if kind == _DELETED:
        # A signed deletion revokes the exact paid session, even if Stripe's
        # cancelled subscription now carries a different or unavailable Price.
        return Change(checkout, "deleted", previous["tier"] if previous else checkout.payment[1])

    subscription = await _stripe_get(secret, "subscriptions/" + subscription_id, params={"expand[]": "latest_invoice"})
    price = None
    if not previous and checkout.inline_tier:
        amount = paid_catalog.PRICE_EUROS[checkout.inline_tier] * 100
        price = await stripe_checkout.checkout_line_price(secret, checkout.payment[0], amount)
    return _subscription_change(subscription, subscription_id, customer, kind, invoice_id, previous, checkout,
                                checkout_price=price)


async def webhook_reply(event, connect, secret):
    # The caller verifies the Stripe signature before reaching this function.
    kind = event.get("type")
    if not isinstance(kind, str):
        return _RECEIVED
    obj = _object(_object(event.get("data")).get("object"))
    checkout, invoice_id = None, None
    if kind in stripe_checkout.EVENT_TYPES:
        checkout = _checkout(obj)
        subscription = checkout.subscription if checkout else None
    elif kind in _LIFECYCLE_EVENTS:
        if kind in _INVOICE_EVENTS and obj.get("object") == "invoice":
            subscription = _invoice_subscription(obj)
            invoice_id = _stripe_id(obj.get("id"), "in")
            if not invoice_id:
                return _RECEIVED
        elif kind in (_UPDATED, _DELETED) and obj.get("object") == "subscription":
            subscription = _stripe_id(obj.get("id"), "sub")
            if kind == _DELETED and obj.get("status") != "canceled":
                return _RECEIVED
        else:
            return _RECEIVED
    else:
        return _RECEIVED

    customer = _stripe_id(obj.get("customer"), "cus")
    if event.get("livemode") is not True or obj.get("livemode") is not True or not subscription or not customer:
        return _RECEIVED
    event_id = _stripe_id(event.get("id"), "evt")
    if not event_id:
        raise HTTPException(400, detail={"error": "bad_json"})
    try:
        for _ in range(3):
            seen, previous, revision = await asyncio.to_thread(_snapshot, connect, event_id, subscription)
            if seen:
                return _RECEIVED
            change = await _reconcile(secret, kind, subscription, customer, invoice_id, previous, checkout, obj)
            earlier = None
            if previous is None and change and change.checkout.owner:
                earlier = await _earlier_grant(connect, secret, change.checkout)
            # Stripe IDs and event timestamps do not order deliveries. If another
            # event committed during this read, reload the current Stripe state.
            if await asyncio.to_thread(_commit, connect, event_id, kind, subscription, customer, revision, change, earlier):
                return _RECEIVED
    except sqlite3.Error:
        raise _unavailable() from None
    raise _unavailable()


async def _fetch_checkout(secret, session_id):
    if not stripe_checkout.SESSION_ID.fullmatch(session_id) or not secret:
        return None
    try:
        session = await _stripe_get(secret, "checkout/sessions/" + session_id,
                                    params={"expand[]": ["subscription.latest_invoice", "line_items"]}, missing_ok=True)
    except HTTPException:
        return None
    return session if session and session.get("id") == session_id else None


def _inline_checkout_price(session, checkout):
    if checkout.inline_tier:
        amount = paid_catalog.PRICE_EUROS[checkout.inline_tier] * 100
        return stripe_checkout.monthly_line_price(session.get("line_items"), amount)
    return None


def _legacy_payment(session):
    if not session:
        return None
    checkout = _checkout(session)
    if not checkout or checkout.owner is not None:
        return None
    try:
        state = _subscription_change(_object(session.get("subscription")), checkout.subscription, checkout.customer,
                                     _UPDATED, None, None, checkout,
                                     checkout_price=_inline_checkout_price(session, checkout))
    except HTTPException:
        return None
    return replace(checkout, active_tier=state.tier) if state and state.state == "active" else None


async def legacy_payment(session_id, secret):
    """Only anonymous Checkout purchases may issue or recover a key by billing mailbox."""
    return _legacy_payment(await _fetch_checkout(secret, session_id))


def _legacy_binding(db, checkout):
    row = db.execute("""SELECT * FROM oa_mig_subscriptions WHERE subscription_id=? OR session_id=?""",
                     (checkout.subscription, checkout.payment[0])).fetchall()
    if not row:
        return True
    return len(row) == 1 and (row[0]["subscription_id"], row[0]["session_id"], row[0]["customer_id"],
                             row[0]["source"], row[0]["state"]) == (
        checkout.subscription, checkout.payment[0], checkout.customer, "legacy", "active",
    )


def link_legacy_claim(db, checkout, principal):
    """Bind the bearer owner already chosen by the anonymous Checkout claim transaction."""
    if not _legacy_binding(db, checkout):
        return False
    row = db.execute("SELECT principal FROM oa_mig_subscriptions WHERE subscription_id=?",
                     (checkout.subscription,)).fetchone()
    if row and row["principal"] not in (None, principal):
        return False
    db.execute("""INSERT INTO oa_mig_subscriptions
        (subscription_id,session_id,principal,customer_id,tier,state,source,is_inline) VALUES (?,?,?,?,?,'active','legacy',?)
        ON CONFLICT(subscription_id) DO UPDATE SET principal=excluded.principal""",
        (checkout.subscription, checkout.payment[0], principal, checkout.customer, checkout.active_tier,
         int(checkout.inline_tier is not None)))
    db.execute("DELETE FROM oa_mig_prior_grants WHERE principal=? AND legacy_session_id=?", (principal, checkout.payment[0]))
    tier = _effective_tier(db, principal)
    holder = db.execute("SELECT tier FROM api_keys WHERE key_hash=?", (principal,)).fetchone()
    if holder and TIERS[holder["tier"]]["monthly_quota"] < TIERS[tier]["monthly_quota"]:
        db.execute("UPDATE api_keys SET tier=? WHERE key_hash=?", (tier, principal))
    return True


def claim_legacy_key(db, checkout):
    if not _legacy_binding(db, checkout):
        return None
    key = stripe_checkout.claim_key(db, checkout.payment, "mig_", "stripe_customer")
    if key:
        holder = _legacy_principal(db, checkout.payment[0])
        if not holder or not link_legacy_claim(db, checkout, holder):
            raise _unavailable()
    return key


def _claim_legacy(connect, checkout):
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        return claim_legacy_key(db, checkout)


async def thank_you(connect, session_id, secret):
    session = await _fetch_checkout(secret, session_id)
    if session and "oa_quota_owner" in _object(session.get("metadata")):
        content = ("<h2>Thanks for your order</h2><p>Keep using your existing MIG API key. "
                   "The plan change appears after Stripe confirms payment.</p>")
    else:
        checkout = _legacy_payment(session)
        key = await asyncio.to_thread(_claim_legacy, connect, checkout) if checkout else None
        if key:
            content = ("<h2>Save your API key</h2><p>Tier: " + html.escape(checkout.active_tier) +
                       "</p><pre>" + html.escape(key) + "</pre>")
        else:
            content = ("<h2>Thanks for your order</h2><p>For a previously issued MIG paid key, confirm a code sent to your "
                       "billing mailbox using paid key recovery.</p><p>Contact support@market-insight-global.com "
                       "if your order needs assistance.</p>")
    return HTMLResponse(content, headers=stripe_checkout.NO_STORE)
