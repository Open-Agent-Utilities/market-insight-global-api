"""MIG plan links and Stripe Checkout session creation."""
from hashlib import sha256
import os
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException, Request

import checkout_action
import paid_catalog

from metering import TIERS
from stripe_checkout import NO_STORE, SESSION_ID


ORIGIN = "https://market-insight-global.com"
PRICING_URL = ORIGIN + "/pricing"
SUPPORT_EMAIL = "support@market-insight-global.com"
CHECKOUT_AMOUNTS = {tier: euros * 100 for tier, euros in paid_catalog.PRODUCT_PRICE_EUROS["mig"].items()}
LEGACY_CHECKOUT_AMOUNTS = {"builder": 1900, "pro": 7900}
LEGACY_QUOTA_PRICE_IDS = {"builder": "price_1Uj55xE5aGz2GAmupZGFfCub", "pro": "price_1Uj56RE5aGz2GAmuOuMo6Ll5"}
PUBLIC_PLANS = {"free": TIERS["free"], **{tier: TIERS[paid_catalog.stored_tier("mig", tier)]
                                        for tier in CHECKOUT_AMOUNTS}}
PLAN_NAMES = {"free": "Free", "starter": "Starter", "builder": "Builder", "pro": "Pro", "pro_49": "Pro"}


def upgrade_options(current_tier):
    return paid_catalog.upgrade_options("mig", TIERS[current_tier]["monthly_quota"], ORIGIN)


def quota_checkout_owner(principal: str) -> str:
    """Identify the same metering principal across credential rotation without exposing it."""
    return sha256(f"mig-quota-owner-v1:{principal}".encode()).hexdigest()


def quota_upgrade_options(principal, options):
    secret = os.environ.get("STRIPE_SECRET_KEY", "")
    if not secret:
        return [{**option, "updates_existing_key": False} for option in options]
    owner = quota_checkout_owner(principal)
    return [
        {**option, "checkout_url": option["checkout_url"] + "/upgrade#" +
         checkout_action.quota_offer(secret, option["tier"], owner), "updates_existing_key": True}
        for option in options
    ]


async def create_checkout(
    tier, request: Request, *, list_tiers=False, idempotency_key=None, owner=None, expires_at=None,
):
    if tier not in CHECKOUT_AMOUNTS:
        detail = {"error": "unknown_tier"}
        if list_tiers:
            detail["valid_tiers"] = list(CHECKOUT_AMOUNTS)
        raise HTTPException(404, detail=detail, headers=NO_STORE)
    if paid_catalog.checkout_paused():
        raise HTTPException(503, detail={"error": "checkout_paused"}, headers=NO_STORE)
    secret = os.environ.get("STRIPE_SECRET_KEY", "")
    if not secret:
        raise HTTPException(503, detail={"error": "billing_unconfigured"}, headers=NO_STORE)

    form = {
        "mode": "subscription",
        "success_url": ORIGIN + "/thanks?session_id={CHECKOUT_SESSION_ID}",
        "cancel_url": PRICING_URL,
        "client_reference_id": tier,
        **paid_catalog.checkout_fields("mig", tier),
    }
    headers = checkout_action.stripe_headers(secret, idempotency_key)
    if owner is not None:
        form.update({
            "metadata[oa_quota_owner]": owner,
            "metadata[oa_quota_ref]": idempotency_key,
            "subscription_data[metadata][oa_quota_owner]": owner,
            "expires_at": str(expires_at),
        })
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post("https://api.stripe.com/v1/checkout/sessions", data=form,
                                         headers=headers)
        response.raise_for_status()
        session = response.json()
        identifier, url = session["id"], session["url"]
        destination = urlsplit(url)
        if (not SESSION_ID.fullmatch(identifier) or not identifier.startswith("cs_live_")
                or destination.scheme != "https" or destination.netloc != "checkout.stripe.com"
                or destination.path not in (f"/c/pay/{identifier}", f"/g/pay/{identifier}")
                or session.get("mode") != "subscription"
                or session.get("currency") != "eur"
                or session.get("amount_subtotal") != CHECKOUT_AMOUNTS[tier]):
            raise ValueError("Invalid live Checkout session")
        if owner is not None and (
            session.get("expires_at") != expires_at
            or session.get("status") != "open"
        ):
            raise ValueError("Invalid quota Checkout session")
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
        raise HTTPException(502, detail={"error": "stripe_error"}, headers=NO_STORE) from None
    checkout_action.log_creation(response, request, secret, "mig", tier, quota_owner=owner is not None)
    return {"session_id": identifier, "checkout_url": url, "tier": tier, "price_eur": CHECKOUT_AMOUNTS[tier] / 100}
