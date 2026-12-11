"""Public mailbox-proof signup using the shared Cloudflare sender."""
import asyncio
import logging
import json
import os
from pathlib import Path
import sqlite3

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import JSONResponse

from verified_free_keys import VerificationError, VerifiedFreeKeys


from signup_activation import (
    PRODUCTS as ACTIVATION, SENDER, UTM_FIELDS, attribution, email_copy, reserve_welcome_slot, send_message,
)


LOG = logging.getLogger(__name__)
NO_STORE = {"Cache-Control": "no-store"}
MAX_BODY_BYTES = 2048

# Aggregate maximum is 80 attempts/day under a single account's included send quota.
PRODUCTS = {
    "mig": ("Market Insight Global", 24),
    "registrylens": ("RegistryLens", 10),
    "edgescope": ("EdgeScope", 12),
    "breachwatch": ("BreachWatch", 14),
    "onchainwatch": ("OnChain Watch", 14),
    "dropradar": ("DropRadar", 6),
}


def _error(status, code, message=None, *, retry_after=None):
    detail = {"error": code}
    if message:
        detail["message"] = message
    headers = NO_STORE
    if retry_after is not None:
        detail["retry_after_seconds"] = retry_after
        headers = {**NO_STORE, "Retry-After": str(retry_after)}
    return HTTPException(status, detail=detail, headers=headers)


def _mail_token():
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if os.environ.get("OA_VERIFIED_SIGNUP") != "1" or not directory:
        return None
    try:
        return (Path(directory) / "oa-email-sending").read_text(encoding="ascii").strip() or None
    except (OSError, UnicodeError):
        return None


def _send_code(token, product, recipient, code):
    send_message(token, product, recipient, f"{product} verification code",
                 f"Your {product} verification code is:\n\n{code}\n\n"
                 "It expires in 15 minutes. If you did not request it, you can ignore this email.")


async def _body(request, allowed):
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise _error(415, "json_required")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_BODY_BYTES:
            raise _error(413, "request_too_large")
        raw.extend(chunk)
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        raise _error(400, "invalid_arguments") from None
    if not isinstance(body, dict) or body.keys() - allowed:
        raise _error(400, "invalid_arguments")
    return body


def _verification_error(error):
    code = str(error)
    status = {
        "verification_rate_limited": 429,
        "verification_daily_limit": 429,
        "verification_delivery_unavailable": 503,
        "legacy_recovery_unavailable": 503,
        "key_recovery_unavailable": 409,
        "legacy_recovery_choice_required": 409,
        "verified_account_already_exists": 409,
    }.get(code, 400)
    message = None
    if code == "verification_invalid":
        message = ("The code is incorrect, expired or already used. Check the code, or request a new one "
                   "with POST /keys/self-serve or the free-key form.")
    return _error(status, code, message, retry_after=error.retry_after)


def signup_router(store: VerifiedFreeKeys, product: str, *, include_in_schema=False):
    name, budget = PRODUCTS[product]
    issuer = VerifiedFreeKeys(
        store.path, store.key_prefix, legacy_adoption_enabled=store.legacy_adoption_enabled,
        daily_send_limit=budget, allow_paid_rotation=store.allow_paid_rotation,
    )
    router = APIRouter()
    token = _mail_token()

    def send_welcome(recipient, key):
        try:
            if not reserve_welcome_slot(issuer.path, ACTIVATION[product][4], issuer.clock()):
                LOG.warning("Welcome mail budget reached for %s", product)
                return
            send_message(token, name, recipient, *email_copy(product, key))
        except Exception:
            # SMTP responses can contain recipient information. Log only the product.
            LOG.warning("Welcome mail attempt failed for %s", product)

    def ensure_available():
        if token is None:
            raise _error(503, "verified_signup_unavailable",
                         "New free-key signup is paused. Existing API keys still work.")

    @router.post(
        "/keys/self-serve", include_in_schema=include_in_schema, status_code=202,
        summary="Email a verification code for a free API key",
        openapi_extra={"requestBody": {"required": True, "content": {"application/json": {
            "schema": {"type": "object", "required": ["email"], "additionalProperties": False,
                       "properties": {
                           "email": {"type": "string", "format": "email"},
                           "legacy_key": {"type": "string", "description": "Optional existing key to recover."},
                           "start_fresh": {"type": "boolean", "default": False},
                           **{name: {"type": "string", "maxLength": 40} for name in UTM_FIELDS},
                       }},
        }}}},
        responses={202: {"description": "Code sent. Use data.challenge_id to confirm."},
                   429: {"description": "Rate limit reached. See Retry-After."}},
    )
    async def start(request: Request):
        ensure_available()
        body = await _body(request, {"email", "legacy_key", "start_fresh", *UTM_FIELDS})
        source = attribution(product, body, request.query_params, request.headers.get("referer"))
        try:
            challenge = await asyncio.to_thread(
                issuer.start, body.get("email"), "public-signup",
                lambda recipient, code: _send_code(token, name, recipient, code),
                legacy_key=body.get("legacy_key"), start_fresh=body.get("start_fresh", False),
                attribution=source,
            )
        except VerificationError as error:
            raise _verification_error(error) from None
        except sqlite3.OperationalError:
            raise _error(503, "verification_temporarily_unavailable") from None
        return JSONResponse(
            {"ok": True, "data": {"challenge_id": challenge, "expires_in": issuer.TTL}},
            status_code=202, headers=NO_STORE,
        )

    @router.post(
        "/keys/self-serve/confirm", include_in_schema=include_in_schema,
        summary="Verify the emailed code and receive a free API key",
        openapi_extra={"requestBody": {"required": True, "content": {"application/json": {
            "schema": {"type": "object", "required": ["challenge_id", "code"], "additionalProperties": False,
                       "properties": {"challenge_id": {"type": "string"}, "code": {"type": "string"}}},
        }}}},
        responses={200: {"description": "Verified. Save data.api_key."},
                   400: {"description": "Incorrect, expired, used or malformed code or challenge."}},
    )
    async def confirm(request: Request, background: BackgroundTasks):
        ensure_available()
        body = await _body(request, {"challenge_id", "code"})
        try:
            key, tier = await asyncio.to_thread(
                issuer.complete, body.get("challenge_id"), body.get("code"),
                on_new_key=lambda recipient, key: background.add_task(send_welcome, recipient, key),
                include_tier=True,
            )
        except VerificationError as error:
            raise _verification_error(error) from None
        except sqlite3.OperationalError:
            raise _error(503, "verification_temporarily_unavailable") from None
        return JSONResponse({"ok": True, "data": {"api_key": key, "tier": tier}}, headers=NO_STORE, background=background)

    return router
