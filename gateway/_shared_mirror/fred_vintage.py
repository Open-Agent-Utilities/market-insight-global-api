"""Bounded historical GDP snapshots from the official ALFRED CSV export."""
import asyncio
import csv
from datetime import date, datetime, timezone
import io
import re
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field


DESCRIPTION = "Read quarterly US GDP as available on a chosen date, with ALFRED vintage and BEA release provenance."
SERIES_URL = "https://alfred.stlouisfed.org/series?seid=GDP"
CSV_URL = "https://alfred.stlouisfed.org/graph/alfredgraph.csv"
DATE = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"
SLOTS = asyncio.Semaphore(4)


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")
    as_of: str = Field(pattern=DATE, max_length=10)
    observation_start: str = Field(pattern=DATE, max_length=10)
    observation_end: str = Field(pattern=DATE, max_length=10)
    series_id: Literal["GDP"] = "GDP"
    limit: int = Field(default=24, strict=True, ge=1, le=40)
    offset: int = Field(default=0, strict=True, ge=0, le=40)


# The same request contract powers REST and MCP.
SCHEMA = Request.model_json_schema(mode="validation")
SCHEMA.pop("title")


def dates(body):
    try:
        as_of, start, end = [date.fromisoformat(value) for value in
                             (body.as_of, body.observation_start, body.observation_end)]
    except ValueError:
        raise ValueError("Use valid calendar dates in YYYY-MM-DD format.") from None
    if not start <= end <= as_of <= datetime.now(timezone.utc).date():
        raise ValueError("Require observation_start <= observation_end <= as_of <= today in UTC.")
    if (end - start).days > 3653:
        raise ValueError("The observation window is limited to ten years.")
    return as_of, start, end


def observations(raw, as_of, start, end):
    rows = csv.reader(io.StringIO(raw.decode("utf-8-sig")), strict=True)
    if next(rows, []) != ["observation_date", "GDP_" + as_of.strftime("%Y%m%d")]:
        raise ValueError("ALFRED did not confirm the requested vintage.")
    result = []
    previous = None
    for row in rows:
        day, value = row
        if not re.fullmatch(DATE, day):
            raise ValueError("Invalid observation date.")
        observed = date.fromisoformat(day)
        if observed > as_of or (previous and observed <= previous):
            raise ValueError("Invalid observation order.")
        previous = observed
        if value in ("", "."):
            continue
        if not re.fullmatch(r"[0-9]{1,14}(?:\.[0-9]{1,8})?", value):
            raise ValueError("Invalid GDP value.")
        if start <= observed <= end:
            result.append({"date": day, "value": value})
    return result


async def lookup(body, *, transport=None):
    as_of, start, end = dates(body)
    base = {
        "series_id": "GDP", "as_of": body.as_of, "observation_start": body.observation_start,
        "observation_end": body.observation_end, "frequency": "quarterly",
        "units": "billions of US dollars, seasonally adjusted annual rate",
        "source": "ALFRED, Federal Reserve Bank of St. Louis",
        "series_url": SERIES_URL, "release_publisher": "U.S. Bureau of Economic Analysis",
        "release_url": "https://www.bea.gov/data/gdp/gross-domestic-product",
        "retrieved_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    unavailable = {**base, "status": "unavailable", "vintage_date": None, "observations": [],
                   "offset": body.offset, "next_offset": None, "total_observations": None}
    if SLOTS.locked():
        return {**unavailable, "reason": "lookup_capacity"}
    try:
        async with SLOTS, httpx.AsyncClient(
                follow_redirects=False, timeout=8, transport=transport, trust_env=False) as client:
            async with client.stream("GET", CSV_URL, params={
                "id": body.series_id, "vintage_date": body.as_of,
                "cosd": body.observation_start, "coed": body.observation_end,
            }) as response:
                response.raise_for_status()
                raw = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=4096):
                    if len(raw) + len(chunk) > 32768:
                        raise ValueError("Oversized ALFRED result.")
                    raw.extend(chunk)
        rows = observations(raw, as_of, start, end)
    except (httpx.HTTPError, ValueError, csv.Error):
        return unavailable
    page_end = body.offset + body.limit
    return {**base, "status": "available" if rows else "empty", "vintage_date": body.as_of,
            "observations": rows[body.offset:page_end], "offset": body.offset,
            "next_offset": page_end if page_end < len(rows) else None, "total_observations": len(rows)}
