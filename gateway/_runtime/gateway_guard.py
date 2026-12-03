"""Shared input and administration guards for Open Agent Utilities."""
from hmac import compare_digest
import json

from fastapi import HTTPException


async def bounded_body(request, limit):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(413, detail={"error": "request_too_large"})
        body.extend(chunk)
    return bytes(body)


def require_admin(creds, username, password):
    if not password:
        raise HTTPException(503, detail={"error": "admin_unavailable"})
    if (creds is None or not compare_digest(creds.username.encode(), username.encode())
            or not compare_digest(creds.password.encode(), password.encode())):
        raise HTTPException(401, detail={"error": "admin_auth_required"},
                            headers={"WWW-Authenticate": "Basic"})


async def json_object(request, limit):
    try:
        body = json.loads(await bounded_body(request, limit))
    except (ValueError, RecursionError):
        raise HTTPException(400, detail={"error": "invalid_json"}) from None
    if not isinstance(body, dict):
        raise HTTPException(400, detail={"error": "invalid_arguments"})
    return body
