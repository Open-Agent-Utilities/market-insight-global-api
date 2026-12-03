"""Sync + async HTTP clients for the MIG API."""
from __future__ import annotations

from typing import Callable

import httpx

from .exceptions import MIGError, AuthError, QuotaExceeded

DEFAULT_BASE = "https://market-insight-global.com"
_USER_AGENT = "mig-data-python/1.1"


def _handle(resp: httpx.Response) -> dict:
    if resp.status_code in (401, 403, 429):
        try:
            detail = resp.json().get("detail", {})
        except (ValueError, AttributeError):
            detail = {}
        if not isinstance(detail, dict):
            detail = {"message": str(detail)}
        if resp.status_code == 429:
            if retry_after := resp.headers.get("Retry-After"):
                detail.setdefault("retry_after", retry_after)
            raise QuotaExceeded(str(detail.get("message", "Rate limit reached.")), detail)
        raise AuthError(str(detail.get("message", "Invalid or disabled API key.")))
    resp.raise_for_status()
    return resp.json()


class MIGClient:
    """Synchronous client.

    >>> client = MIGClient(api_key="mig_...")
    >>> curve = client.yield_curve()
    >>> curve["data"]["flags"]["inverted_3m_vs_long"]
    """

    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE, timeout: float = 30.0):
        self._base = base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {api_key}",
                         "User-Agent": _USER_AGENT}
        self._timeout = timeout

    def _get(self, path: str, params: dict | None = None) -> dict:
        with httpx.Client(timeout=self._timeout) as cli:
            resp = cli.get(self._base + path, params=params, headers=self._headers)
        return _handle(resp)

    def macro_series(self, dataset: str = "CPI", limit: int = 24) -> dict:
        return self._get("/v1/macro/series", {"dataset": dataset, "limit": limit})

    def market_snapshot(self, symbols: list[str]) -> dict:
        return self._get("/v1/markets/snapshot", {"symbols": ",".join(symbols)})

    def yield_curve(self, country: str = "US") -> dict:
        return self._get("/v1/analytics/yield-curve", {"country": country})

    def news_sentiment(self, hours: int = 24) -> dict:
        return self._get("/v1/news/sentiment", {"hours": hours})


class AsyncMIGClient:
    """Async twin using httpx.AsyncClient."""

    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE, timeout: float = 30.0):
        self._base = base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {api_key}",
                         "User-Agent": _USER_AGENT}
        self._timeout = timeout

    async def _get(self, path: str, params: dict | None = None) -> dict:
        async with httpx.AsyncClient(timeout=self._timeout) as cli:
            resp = await cli.get(self._base + path, params=params, headers=self._headers)
        return _handle(resp)

    async def macro_series(self, dataset: str = "CPI", limit: int = 24) -> dict:
        return await self._get("/v1/macro/series", {"dataset": dataset, "limit": limit})

    async def market_snapshot(self, symbols: list[str]) -> dict:
        return await self._get("/v1/markets/snapshot", {"symbols": ",".join(symbols)})

    async def yield_curve(self, country: str = "US") -> dict:
        return await self._get("/v1/analytics/yield-curve", {"country": country})

    async def news_sentiment(self, hours: int = 24) -> dict:
        return await self._get("/v1/news/sentiment", {"hours": hours})


def _signup_field(base_url: str, suffix: str, data: dict, field: str) -> str:
    with httpx.Client(timeout=30, headers={"User-Agent": _USER_AGENT}) as client:
        response = client.post(base_url.rstrip("/") + "/keys/self-serve" + suffix, json=data)
    result = _handle(response)
    try:
        value = result["data"][field]
    except (TypeError, KeyError) as error:
        raise MIGError("Unexpected response from MIG key signup.") from error
    if not isinstance(value, str) or not value:
        raise MIGError("Unexpected response from MIG key signup.")
    return value


def begin_free_key_signup(email: str, base_url: str = DEFAULT_BASE) -> str:
    """Send an email verification code and return its challenge ID."""
    return _signup_field(base_url, "", {"email": email}, "challenge_id")


def confirm_free_key_signup(challenge_id: str, code: str, base_url: str = DEFAULT_BASE) -> str:
    """Exchange the challenge ID and its emailed code for a product key."""
    return _signup_field(base_url, "/confirm", {"challenge_id": challenge_id, "code": code}, "api_key")


def request_free_key(email: str, base_url: str = DEFAULT_BASE, *,
                     read_code: Callable[[str], str] | None = None) -> str:
    """Request a key, using read_code(challenge_id) to retrieve the emailed code."""
    if read_code is None:
        raise MIGError("Use begin_free_key_signup and confirm_free_key_signup, or supply read_code.")
    challenge_id = begin_free_key_signup(email, base_url)
    return confirm_free_key_signup(challenge_id, read_code(challenge_id), base_url)
