"""Public-data adapters. All data sourced from free public endpoints, cached."""
from __future__ import annotations
import asyncio
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import math
import time
from urllib.parse import quote

import httpx

CACHE: OrderedDict[str, tuple[float, object]] = OrderedDict()
_pending: dict[str, asyncio.Task] = {}
_workers = asyncio.Semaphore(4)
_cache_limit = 512

_UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"}


async def _load(key, factory):
    try:
        async with _workers:
            result = await asyncio.to_thread(factory)
        CACHE[key] = (time.monotonic(), result)
        CACHE.move_to_end(key)
        if len(CACHE) > _cache_limit:
            CACHE.popitem(last=False)
        return result
    finally:
        _pending.pop(key, None)


async def cached(key: str, ttl_sec: int, factory):
    """Run a bounded blocking provider read outside the event loop."""
    hit = CACHE.get(key)
    if hit and time.monotonic() - hit[0] < ttl_sec:
        CACHE.move_to_end(key)
        return hit[1]
    task = _pending.get(key)
    if task is None:
        task = asyncio.create_task(_load(key, factory))
        # Collect errors after a cancelled caller without cancelling the shared read.
        task.add_done_callback(lambda completed: None if completed.cancelled() else completed.exception())
        _pending[key] = task
    return await asyncio.shield(task)


# ---------------------------------------------------------------- macro ---
FRED_SERIES = {
    "CPI": "CPIAUCSL",
    "RATE": "FEDFUNDS",
    "GDP": "GDP",
    "UNEMPLOYMENT": "UNRATE",
}


def _fred_fetch(series_id: str, limit: int) -> list[dict]:
    import csv
    import io
    url = (
        "https://fred.stlouisfed.org/graph/fredgraph.csv?id="
        f"{series_id}&cosd=2000-01-01"
    )
    with httpx.Client(timeout=25, follow_redirects=True) as cli:
        r = cli.get(url)
        r.raise_for_status()
    rows = list(csv.DictReader(io.StringIO(r.text)))
    out = []
    for row in rows[-limit:]:
        date = row.get("DATE") or row.get("observation_date")
        val = row.get(series_id) or row.get("value")
        if val not in (".", "", None):
            out.append({"date": date, "value": float(val)})
    return out


async def fred_series(series_id: str, limit: int = 24, *, ttl_seconds: int = 21600) -> list[dict]:
    if limit < 1:
        raise ValueError("limit must be positive")
    return await cached(f"fred:{series_id}:{limit}", ttl_seconds,
                        lambda: _fred_fetch(series_id, limit))


async def macro_series(dataset: str, limit: int = 24, *, ttl_seconds: int = 21600) -> dict:
    sid = FRED_SERIES.get(dataset.upper())
    if not sid:
        return {"error": f"unknown dataset '{dataset}'", "available": list(FRED_SERIES)}
    obs = await fred_series(sid, limit, ttl_seconds=ttl_seconds)
    return {"dataset": dataset.upper(), "series_id": sid, "observations": obs}


# -------------------------------------------------------------- markets ---
def _yahoo_chart(sym: str) -> dict:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(sym, safe='')}"
    with httpx.Client(timeout=25, follow_redirects=True) as cli:
        r = cli.get(url, params={"range": "5d", "interval": "1d"}, headers=_UA)
        r.raise_for_status()
    j = r.json()["chart"]["result"][0]["meta"]
    price = j.get("regularMarketPrice")
    prev = j.get("chartPreviousClose") or j.get("previousClose")
    chg = round(price - prev, 4) if (price is not None and prev) else None
    observed_epoch = j.get("regularMarketTime")
    return {
        "symbol": j.get("symbol", sym),
        "price": price,
        "change": chg,
        "currency": j.get("currency"),
        "exchange": j.get("fullExchangeName"),
        "time_utc": datetime.fromtimestamp(observed_epoch, timezone.utc).isoformat()
        if type(observed_epoch) is int else None,
    }


async def market_snapshot(symbols: list[str], *, ttl_seconds: int = 900) -> dict:
    async def read(symbol):
        try:
            return await cached(f"quote:{symbol}", ttl_seconds, lambda: _yahoo_chart(symbol))
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError, OSError, OverflowError):
            return {"symbol": symbol, "error": "quote_unavailable"}

    return {"quotes": await asyncio.gather(*(read(symbol) for symbol in symbols))}


TENOR_SYMS = {"3M": "^IRX", "5Y": "^FVX", "10Y": "^TNX", "30Y": "^TYX"}


async def yield_curve(country: str = "US", *, ttl_seconds: int = 900) -> dict:
    if country.upper() != "US":
        return {"error": f"curve for '{country}' not implemented yet; try 'US'"}
    snap = await market_snapshot(list(TENOR_SYMS.values()), ttl_seconds=ttl_seconds)
    by_sym = {q["symbol"]: q for q in snap.get("quotes", []) if "error" not in q}
    curve = []
    for name, sym in TENOR_SYMS.items():
        q = by_sym.get(sym)
        if q and type(q["price"]) in (int, float) and math.isfinite(q["price"]):
            curve.append({"tenor": name, "yield_pct": round(q["price"], 3)})
    by_tenor = {point["tenor"]: point["yield_pct"] for point in curve}
    spread = round(by_tenor["30Y"] - by_tenor["3M"], 3) if {"3M", "30Y"} <= by_tenor.keys() else None
    return {
        "country": "US",
        "curve": curve,
        "flags": {"flat_within_10bps": abs(spread) < 0.10 if spread is not None else None,
                  "inverted_3m_vs_long": spread < 0 if spread is not None else None},
        "comparison_tenors": ["3M", "30Y"],
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


# ----------------------------------------------------------------- news ---
FINANCE_FEEDS = [
    "https://feeds.a.dj.com/rss/RSSMarketsMain.xml",
    "https://finance.yahoo.com/news/rssindex",
    "https://seekingalpha.com/market_currents.xml",
]

_POSITIVE = {
    "surge", "beat", "record", "gain", "rally", "growth", "profit", "upgrade",
    "bullish", "optimism", "strong", "jump", "soar", "boost", "rise",
}
_NEGATIVE = {
    "fall", "drop", "loss", "plunge", "downgrade", "bearish", "fear", "warn",
    "cut", "slide", "crisis", "slump", "weak", "layoff", "recession", "selloff",
}


def _score(text: str) -> float:
    words = [w.strip(".,:;!?") for w in text.lower().split()]
    if not words:
        return 0.0
    hits_pos = sum(1 for w in words if w in _POSITIVE)
    hits_neg = sum(1 for w in words if w in _NEGATIVE)
    total = hits_pos + hits_neg
    if not total:
        return 0.0
    return round((hits_pos - hits_neg) / total, 3)


def _feeds_sync() -> list[dict]:
    import feedparser
    items = []
    for feed in FINANCE_FEEDS:
        try:
            with httpx.Client(timeout=8, follow_redirects=True) as client:
                response = client.get(feed, headers=_UA)
                response.raise_for_status()
            parsed = feedparser.parse(response.content)
            for e in parsed.entries[:60]:
                title = getattr(e, "title", "").strip()
                link = getattr(e, "link", "")
                pub = getattr(e, "published", "") or getattr(e, "updated", "")
                if title:
                    items.append({"title": title, "link": link, "published": pub})
        except Exception:
            continue
    return items[:200]


def _published(value):
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        try:
            stamp = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
    return stamp.astimezone(timezone.utc) if stamp.tzinfo is not None else None


async def news_sentiment(hours: int = 24, limit: int = 30, *, ttl_seconds: int = 1800) -> dict:
    items = await cached("rss-all", ttl_seconds, _feeds_sync)
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=hours)
    scored = []
    for item in items:
        published = _published(item["published"])
        if published is not None and cutoff <= published <= now:
            scored.append({"title": item["title"], "link": item["link"],
                           "sentiment": _score(item["title"]), "published": published.isoformat()})
    scored.sort(key=lambda item: item["published"], reverse=True)
    avg = round(sum(s["sentiment"] for s in scored) / len(scored), 4) if scored else None
    return {
        "window_hours": hours,
        "items_considered": len(scored),
        "avg_sentiment": avg,
        "interpretation": (
            "unknown" if avg is None else
            "positive" if avg > 0.15 else
            "negative" if avg < -0.15 else "mixed"
        ),
        "items": scored[:limit],
    }
