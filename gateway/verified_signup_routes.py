"""Public mailbox-proof signup using the shared Cloudflare sender."""
import asyncio
from email.message import EmailMessage
import json
import os
from pathlib import Path
import smtplib
import sqlite3
import ssl

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from verified_free_keys import VerificationError, VerifiedFreeKeys


SENDER = "access@verify.market-insight-global.com"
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
    message = EmailMessage()
    message["From"] = f"Open Agent Utilities <{SENDER}>"
    message["To"] = recipient
    message["Subject"] = f"{product} verification code"
    message.set_content(
        f"Your {product} verification code is:\n\n{code}\n\n"
        "It expires in 15 minutes. If you did not request it, you can ignore this email."
    )
    with smtplib.SMTP_SSL(
        "smtp.mx.cloudflare.net", 465, timeout=8, context=ssl.create_default_context(),
    ) as smtp:
        smtp.login("api_token", token)
        if smtp.send_message(message):
            raise OSError("Mail recipient refused")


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
    return _error(status, code, retry_after=error.retry_after)


def signup_router(store: VerifiedFreeKeys, product: str):
    name, budget = PRODUCTS[product]
    issuer = VerifiedFreeKeys(
        store.path, store.key_prefix, legacy_adoption_enabled=store.legacy_adoption_enabled,
        daily_send_limit=budget,
    )
    router = APIRouter()
    token = _mail_token()

    def ensure_available():
        if token is None:
            raise _error(503, "verified_signup_unavailable",
                         "New free-key signup is paused. Existing API keys still work.")

    @router.post("/keys/self-serve", include_in_schema=False)
    async def start(request: Request):
        ensure_available()
        body = await _body(request, {"email", "legacy_key", "start_fresh"})
        try:
            challenge = await asyncio.to_thread(
                issuer.start, body.get("email"), "public-signup",
                lambda recipient, code: _send_code(token, name, recipient, code),
                legacy_key=body.get("legacy_key"), start_fresh=body.get("start_fresh", False),
            )
        except VerificationError as error:
            raise _verification_error(error) from None
        except sqlite3.OperationalError:
            raise _error(503, "verification_temporarily_unavailable") from None
        return JSONResponse(
            {"ok": True, "data": {"challenge_id": challenge, "expires_in": issuer.TTL}},
            status_code=202, headers=NO_STORE,
        )

    @router.post("/keys/self-serve/confirm", include_in_schema=False)
    async def confirm(request: Request):
        ensure_available()
        body = await _body(request, {"challenge_id", "code"})
        try:
            key = await asyncio.to_thread(issuer.complete, body.get("challenge_id"), body.get("code"))
        except VerificationError as error:
            raise _verification_error(error) from None
        except sqlite3.OperationalError:
            raise _error(503, "verification_temporarily_unavailable") from None
        return JSONResponse({"ok": True, "data": {"api_key": key, "tier": "free"}}, headers=NO_STORE)

    return router
