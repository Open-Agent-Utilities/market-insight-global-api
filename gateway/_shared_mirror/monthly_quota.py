"""Read the calling credential's current monthly quota."""

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

from mcp_transport import ToolProxyError
from quota_admission import available


DESCRIPTION = "Read this key's monthly limit, remaining calls, and next UTC reset. Free to call even at zero balance."
SCHEMA = {"type": "object", "properties": {}, "additionalProperties": False}


def receipt(arguments, caller_key, keys, tiers, *, now=None, limit_for=None):
    if arguments:
        raise ToolProxyError("invalid_arguments")
    uri = Path(keys.path).absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        actor = keys.lookup_on(db, caller_key)
        if actor is None:
            raise ToolProxyError("invalid_api_key")
        if not actor["active"]:
            raise ToolProxyError("key_disabled")
        current = now or datetime.now(timezone.utc)
        year, month = current.year, current.month
        limit = tiers[actor["tier"]]["monthly_quota"]
        period = f"{year:04d}-{month:02d}"
        principal = actor["key_hash"]
        if limit_for is not None:
            limit = limit_for(db, principal, period, limit)
        remaining = available(db, period, principal, limit, now=int(current.timestamp()))
    reset = datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=timezone.utc)
    return {
        "limit": limit,
        "remaining": remaining,
        "resets_at_utc": reset.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
