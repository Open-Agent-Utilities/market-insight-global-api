"""Sync + async HTTP clients for the MIG API."""
from __future__ import annotations

import json as _json
import urllib.request as _ur
from typing import Any

import httpx

from .exceptions import MIGError, AuthError, QuotaExceeded

DEFAULT_BASE = "https://market-insight-global.com"


def _handle(resp: httpx.Response) -> dict:
    if resp.status_code in (401, 403):
        try:
            detail = resp.json().get("detail", {})
        except Exception:
            detail = {}
        raise AuthError(str(detail.get("message", resp.text[:200])))
    if resp.status_code == 429:
        try:
            detail = resp.json().get("detail", {})
        except Exception:
            detail = {}
        raise QuotaExceeded(str(detail.get("message", "quota")), detail)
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
                         "User-Agent": f"mig-data-python/1.0"}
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
                         "User-Agent": "mig-data-python/1.0"}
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


def request_free_key(email: str, base_url: str = DEFAULT_BASE) -> str:
    """Self-serve: obtain a free-tier key via email (rate limited 1/email/day)."""
    body = _json.dumps({"email": email}).encode()
    req = _ur.Request(base_url + "/keys/self-serve", data=body,
                      headers={"Content-Type": "application/json",
                               "User-Agent": "mig-data-python/1.0"}, method="POST")
    with _ur.urlopen(req, timeout=30) as resp:
        return _json.loads(resp.read())["data"]["api_key"]
