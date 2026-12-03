"""Private, mailbox-verified free-key pilot for Market Insight Global."""
import asyncio
from email.message import EmailMessage
import hmac
import json
import os
from pathlib import Path
import smtplib
import ssl

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from verified_free_keys import VerificationError, VerifiedFreeKeys


SENDER = "access@verify.market-insight-global.com"
NO_STORE = {"Cache-Control": "no-store"}
MAX_BODY_BYTES = 2048


def _error(status, code, message=None):
    detail = {"error": code}
    if message:
        detail["message"] = message
    return HTTPException(status, detail=detail, headers=NO_STORE)


def _unavailable():
    return _error(
        503, "verified_signup_unavailable",
        "New free-key signup is paused. Existing API keys still work.",
    )


def _credential(name):
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if directory:
        try:
            token = (Path(directory) / name).read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            return None
        if token:
            return token
    return None


def _pilot_credentials(request):
    pilot_key = _credential("mig-email-pilot")
    supplied = request.headers.get("x-mig-email-pilot", "")
    if not pilot_key or not supplied.isascii() or not hmac.compare_digest(supplied, pilot_key):
        raise _unavailable()
    token = _credential("mig-email-sending")
    mailbox = os.environ.get("MIG_VERIFIED_PILOT_EMAIL", "").strip().lower()
    if not token or not mailbox:
        raise _unavailable()
    return token, mailbox


def _send_code(token, recipient, code):
    message = EmailMessage()
    message["From"] = f"Open Agent Utilities <{SENDER}>"
    message["To"] = recipient
    message["Subject"] = "Market Insight Global verification code"
    message.set_content(
        f"Your Market Insight Global verification code is:\n\n{code}\n\n"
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
        "verification_delivery_unavailable": 503,
        "legacy_recovery_unavailable": 503,
        "key_recovery_unavailable": 409,
        "legacy_recovery_choice_required": 409,
    }.get(code, 400)
    return _error(status, code)


def signup_router(store: VerifiedFreeKeys):
    router = APIRouter()

    @router.post("/keys/self-serve", include_in_schema=False)
    async def start(request: Request):
        token, mailbox = _pilot_credentials(request)
        body = await _body(request, {"email", "legacy_key", "start_fresh"})
        raw_email = body.get("email")
        if (not isinstance(raw_email, str) or not raw_email.isascii()
                or not hmac.compare_digest(raw_email.strip().lower(), mailbox)):
            raise _unavailable()
        try:
            challenge = await asyncio.to_thread(
                store.start, mailbox, "mig-mail-pilot",
                lambda recipient, code: _send_code(token, recipient, code),
                legacy_key=body.get("legacy_key"), start_fresh=body.get("start_fresh", False),
            )
        except VerificationError as error:
            raise _verification_error(error) from None
        return JSONResponse(
            {"ok": True, "data": {"challenge_id": challenge, "expires_in": store.TTL}},
            status_code=202, headers=NO_STORE,
        )

    @router.post("/keys/self-serve/confirm", include_in_schema=False)
    async def confirm(request: Request):
        _, mailbox = _pilot_credentials(request)
        body = await _body(request, {"challenge_id", "code"})
        try:
            key = await asyncio.to_thread(
                store.complete, body.get("challenge_id"), body.get("code"), expected_email=mailbox,
            )
        except VerificationError as error:
            raise _verification_error(error) from None
        return JSONResponse({"ok": True, "data": {"api_key": key, "tier": "free"}}, headers=NO_STORE)

    return router
