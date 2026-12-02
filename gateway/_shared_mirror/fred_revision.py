"""Bounded comparisons of confirmed ALFRED GDP snapshots."""
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from . import fred_vintage as fred

DESCRIPTION = "Compare two ALFRED GDP vintages and identify revised, new, missing and unchanged quarterly observations."


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")
    earlier_as_of: str = Field(pattern=fred.DATE, max_length=10)
    later_as_of: str = Field(pattern=fred.DATE, max_length=10)
    observation_start: str = Field(pattern=fred.DATE, max_length=10)
    observation_end: str = Field(pattern=fred.DATE, max_length=10)
    series_id: Literal["GDP"] = "GDP"


SCHEMA = Request.model_json_schema(mode="validation")


async def compare(body, *, read=None):
    bounds = {"observation_start": body.observation_start, "observation_end": body.observation_end, "limit": 40}
    first = fred.Request(series_id=body.series_id, as_of=body.earlier_as_of, **bounds)
    second = fred.Request(series_id=body.series_id, as_of=body.later_as_of, **bounds)
    early, start, end = fred.dates(first)
    late, _, _ = fred.dates(second)
    if early >= late or (end - start).days > 1827:
        raise ValueError("Choose two increasing snapshot dates and an observation window no wider than five years.")

    read = fred.lookup if read is None else read
    before, after = await read(first), await read(second)
    result = {"receipt_version": 1, "series_id": body.series_id, "frequency": before["frequency"],
              "units": before["units"], "series_url": before["series_url"], "release_url": before["release_url"],
              "release_publisher": before["release_publisher"], "observation_start": body.observation_start,
              "observation_end": body.observation_end, "rows": [],
              "earlier": {key: before[key] for key in ("as_of", "status", "vintage_date", "retrieved_utc")},
              "later": {key: after[key] for key in ("as_of", "status", "vintage_date", "retrieved_utc")}}
    if any(item["status"] not in ("available", "empty") or item["vintage_date"] != item["as_of"]
           or item["next_offset"] is not None for item in (before, after)):
        return {**result, "status": "unavailable", "reason": "unconfirmed_or_incomplete_vintage"}
    older = {row["date"]: row["value"] for row in before["observations"]}
    newer = {row["date"]: row["value"] for row in after["observations"]}
    for day in sorted(older.keys() | newer.keys()):
        old, new = older.get(day), newer.get(day)
        delta = None
        if old is None:
            status = "newly_available"
        elif new is None:
            status = "absent_in_later_vintage"
        else:
            amount = Decimal(new) - Decimal(old)
            status = "revised" if amount else "unchanged"
            delta = format(amount, "f") if amount else "0"
        result["rows"].append({"date": day, "status": status, "earlier_value": old, "later_value": new, "delta": delta})
    return {**result, "status": "compared" if result["rows"] else "empty", "reason": None}
