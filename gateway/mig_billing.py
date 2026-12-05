"""MIG plan links and Stripe Checkout session creation."""
import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
import os
from time import monotonic
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException

from metering import TIERS
from stripe_checkout import NO_STORE, SESSION_ID


ORIGIN = "https://market-insight-global.com"
PRICING_URL = ORIGIN + "/pricing"
SUPPORT_EMAIL = "support@market-insight-global.com"
CHECKOUT_AMOUNTS = {tier: plan["price_eur"] * 100 for tier, plan in TIERS.items() if plan["price_eur"]}
PLAN_NAMES = {"free": "Free", "builder": "Builder", "pro": "Pro"}
QUOTA_CHECKOUT_PRICE_IDS = {"builder": "price_1Uj55xE5aGz2GAmupZGFfCub", "pro": "price_1Uj56RE5aGz2GAmuOuMo6Ll5"}
QUOTA_CHECKOUT_WINDOW = 300
QUOTA_CHECKOUT_EXPIRY_AFTER_WINDOW = 31 * 60
QUOTA_CHECKOUT_TIMEOUT = 1.5
QUOTA_CHECKOUT_FAILURE_TTL = 5
QUOTA_CHECKOUT_CACHE_SIZE = 512
QUOTA_CHECKOUT_PENDING_LIMIT = 32


def upgrade_options(current_tier):
    return [
        {"tier": tier, "price_eur": plan["price_eur"], "quota": plan["monthly_quota"],
         "checkout_url": f"{ORIGIN}/pay/{tier}"}
        for tier, plan in TIERS.items() if plan["price_eur"] > TIERS[current_tier]["price_eur"]
    ]


def quota_checkout_owner(principal: str) -> str:
    """Identify the same metering principal across credential rotation without exposing it."""
    return sha256(f"mig-quota-owner-v1:{principal}".encode()).hexdigest()


def quota_checkout_ref(principal: str, tier: str, started_at: float) -> str:
    """Deduplicate a tier within a short UTC window, including across gateway workers."""
    window = int(started_at) // QUOTA_CHECKOUT_WINDOW
    return sha256(f"mig-quota-ref-v2:{principal}:{tier}:{window}".encode()).hexdigest()


@dataclass(frozen=True)
class _QuotaSession:
    owner: str
    ref: str
    expires_at: int


class QuotaCheckouts:
    """Per-worker cache of short-lived Checkout URLs and concurrent provider work."""

    def __init__(self):
        self._cache: OrderedDict[str, tuple[float, str | None]] = OrderedDict()
        self._pending: dict[str, asyncio.Task] = {}

    async def options(self, principal: str, started_at: float, options: list[dict]) -> list[dict]:
        if not options:
            return options
        owner = quota_checkout_owner(principal)
        window_end = (int(started_at) // QUOTA_CHECKOUT_WINDOW + 1) * QUOTA_CHECKOUT_WINDOW
        cache_until = monotonic() + (window_end - started_at)
        # Stripe requires at least 30 minutes from creation. A fixed expiry keeps each window's form idempotent.
        expires_at = window_end + QUOTA_CHECKOUT_EXPIRY_AFTER_WINDOW
        sessions = []
        for option in options:
            tier = option["tier"]
            quota = _QuotaSession(owner, quota_checkout_ref(principal, tier, started_at), expires_at)
            sessions.append(self._url(tier, quota, cache_until))
        urls = await asyncio.gather(*sessions)
        return [{**option, "checkout_url": url or option["checkout_url"], "updates_existing_key": url is not None}
                for option, url in zip(options, urls)]

    async def _url(self, tier: str, quota: _QuotaSession, cache_until: float) -> str | None:
        ref = quota.ref
        cached = self._cache.pop(ref, None)
        if cached is not None and cached[0] > monotonic():
            self._cache[ref] = cached
            return cached[1]
        pending = self._pending.get(ref)
        if pending is None:
            if len(self._pending) >= QUOTA_CHECKOUT_PENDING_LIMIT:
                return None
            pending = asyncio.create_task(self._create(tier, quota, cache_until))
            self._pending[ref] = pending
        return await asyncio.shield(pending)

    async def _create(self, tier: str, quota: _QuotaSession, cache_until: float) -> str | None:
        try:
            session = await asyncio.wait_for(create_checkout(tier, quota=quota), QUOTA_CHECKOUT_TIMEOUT)
            url = session["checkout_url"]
        except (HTTPException, asyncio.TimeoutError):
            url = None
            cache_until = min(cache_until, monotonic() + QUOTA_CHECKOUT_FAILURE_TTL)
        finally:
            self._pending.pop(quota.ref, None)
        self._cache[quota.ref] = (cache_until, url)
        if len(self._cache) > QUOTA_CHECKOUT_CACHE_SIZE:
            self._cache.popitem(last=False)
        return url


async def create_checkout(tier, *, list_tiers=False, quota: _QuotaSession | None = None):
    if tier not in CHECKOUT_AMOUNTS:
        detail = {"error": "unknown_tier"}
        if list_tiers:
            detail["valid_tiers"] = list(CHECKOUT_AMOUNTS)
        raise HTTPException(404, detail=detail, headers=NO_STORE)
    secret = os.environ.get("STRIPE_SECRET_KEY", "")
    if not secret:
        raise HTTPException(503, detail={"error": "billing_unconfigured"}, headers=NO_STORE)

    form = {
        "mode": "subscription",
        "success_url": ORIGIN + "/thanks?session_id={CHECKOUT_SESSION_ID}",
        "cancel_url": PRICING_URL,
        "client_reference_id": tier,
        "metadata[oa_product]": "mig",
        "line_items[0][quantity]": "1",
    }
    headers = {"Authorization": f"Bearer {secret}"}
    if quota is None:
        plan = TIERS[tier]
        name = "MIG Professional" if tier == "pro" else "MIG Builder"
        form.update({
            "line_items[0][price_data][currency]": "eur",
            "line_items[0][price_data][unit_amount]": str(CHECKOUT_AMOUNTS[tier]),
            "line_items[0][price_data][recurring][interval]": "month",
            "line_items[0][price_data][product_data][name]": name,
            "line_items[0][price_data][product_data][description]": (
                f'{plan["monthly_quota"]:,} API calls per month, {plan["max_freshness_min"]}-min fresh data'
            ),
        })
    else:
        price_id = QUOTA_CHECKOUT_PRICE_IDS.get(tier)
        if not price_id:
            raise HTTPException(503, detail={"error": "billing_unconfigured"}, headers=NO_STORE)
        form.update({
            "line_items[0][price]": price_id,
            "metadata[oa_quota_owner]": quota.owner,
            "metadata[oa_quota_ref]": quota.ref,
            "subscription_data[metadata][oa_product]": "mig",
            "subscription_data[metadata][oa_quota_owner]": quota.owner,
            "expires_at": str(quota.expires_at),
        })
        headers["Idempotency-Key"] = quota.ref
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
                or destination.path not in (f"/c/pay/{identifier}", f"/g/pay/{identifier}")):
            raise ValueError("Invalid live Checkout session")
        if quota is not None and (
            session.get("expires_at") != quota.expires_at
            or session.get("status") != "open"
            or session.get("mode") != "subscription"
            or session.get("currency") != "eur"
            or session.get("amount_subtotal") != CHECKOUT_AMOUNTS[tier]
        ):
            raise ValueError("Invalid quota Checkout session")
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
        raise HTTPException(502, detail={"error": "stripe_error"}, headers=NO_STORE) from None
    return {"session_id": identifier, "checkout_url": url, "tier": tier, "price_eur": CHECKOUT_AMOUNTS[tier] / 100}
