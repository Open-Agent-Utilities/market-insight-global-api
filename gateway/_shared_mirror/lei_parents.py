"""GLEIF Level 2 direct and ultimate accounting parent evidence."""
from collections import OrderedDict
from datetime import datetime, timezone
import json
import re
from time import monotonic

import httpx

from . import lei_lookup as lei


DESCRIPTION = "Look up current GLEIF Level 2 direct and ultimate accounting-parent relationships or reporting exceptions."
SCHEMA = lei.SCHEMA
KINDS = {"direct": "IS_DIRECTLY_CONSOLIDATED_BY", "ultimate": "IS_ULTIMATELY_CONSOLIDATED_BY"}
_CACHE = OrderedDict()


async def _document(client, url):
    async with client.stream("GET", url, headers={"Accept": "application/vnd.api+json"}) as response:
        if response.status_code == 404:
            return None
        response.raise_for_status()
        data = bytearray()
        async for part in response.aiter_bytes(chunk_size=8192):
            if len(data) + len(part) > 65536:
                raise ValueError("Oversized GLEIF result")
            data.extend(part)
    return json.loads(data)


def _timestamp(value):
    parsed = lei._utc(value)
    if value is not None and parsed is None:
        raise ValueError("Invalid date")
    return parsed


def _code(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Z0-9_]{1,80}", value):
        raise ValueError("Invalid GLEIF code")
    return value


def _relationship(record, identifier, kind, now):
    attrs = record["attributes"]
    relation = attrs["relationship"]
    start, end = relation["startNode"], relation["endNode"]
    if (record["type"] != "relationship-records" or relation["type"] != KINDS[kind]
            or start["id"] != identifier or start["type"] != "LEI" or end["type"] != "LEI"):
        raise ValueError("Wrong relationship")
    parent = lei.identifier(end["id"])
    if parent == identifier:
        raise ValueError("Self relationship")
    registration = attrs["registration"]
    registered = _code(registration["status"])
    active = _code(relation["status"])
    valid_from, valid_to = _timestamp(attrs.get("validFrom")), _timestamp(attrs.get("validTo"))
    renewal = _timestamp(registration.get("nextRenewalDate"))
    periods = relation["periods"]
    if not isinstance(periods, list) or len(periods) > 12:
        raise ValueError("Invalid GLEIF periods")
    windows = [{"kind": _code(p["type"]), "start_utc": _timestamp(p.get("startDate")),
                "end_utc": _timestamp(p.get("endDate"))} for p in periods]
    def passed(timestamp):
        return timestamp is not None and datetime.fromisoformat(timestamp) <= now
    def future(timestamp):
        return timestamp is not None and datetime.fromisoformat(timestamp) > now
    if active != "ACTIVE" or passed(valid_to) or future(valid_from) or any(
        p["kind"] == "RELATIONSHIP_PERIOD" and (passed(p["end_utc"]) or future(p["start_utc"])) for p in windows
    ):
        status = "not_current"
    elif registered != "PUBLISHED" or passed(renewal):
        status = "reported_stale"
    else:
        status = "reported"
    return {"status": status, "parent_lei": parent, "parent_url": lei.SOURCE + parent,
            "relationship_status": active, "registration_status": registered,
            "corroboration": _code(registration["corroborationLevel"]) if registration.get("corroborationLevel") else None,
            "last_updated_utc": _timestamp(registration.get("lastUpdateDate")), "next_renewal_utc": renewal,
            "valid_from_utc": valid_from, "valid_to_utc": valid_to, "periods": windows}


def _exception(record, identifier, kind, now):
    attrs = record["attributes"]
    if (record["type"] != "reporting-exceptions" or attrs["lei"] != identifier
            or attrs["category"] != kind.upper() + "_ACCOUNTING_CONSOLIDATION_PARENT"):
        raise ValueError("Wrong reporting exception")
    reason = _code(attrs["reason"])
    valid_from, valid_to = _timestamp(attrs.get("validFrom")), _timestamp(attrs.get("validTo"))
    if ((valid_from and datetime.fromisoformat(valid_from) > now)
            or (valid_to and datetime.fromisoformat(valid_to) <= now)):
        status = "not_current"
    elif reason == "NO_LEI":
        status = "no_parent_lei"
    elif reason in ("NON_CONSOLIDATING", "NATURAL_PERSONS", "NO_KNOWN_PERSON"):
        status = "no_reportable_parent"
    else:
        status = "reporting_exception"
    return {"status": status, "reason": reason, "parent_lei": None,
            "valid_from_utc": valid_from, "valid_to_utc": valid_to}


async def _side(client, entity, identifier, kind, now):
    base = lei.SOURCE + identifier + "/" + kind + "-parent-"
    try:
        links = entity.get("relationships", {}).get(kind + "-parent", {}).get("links", {})
        if not isinstance(links, dict):
            raise ValueError("Invalid GLEIF links")
        options = [("relationship-record", "relationship", _relationship),
                   ("reporting-exception", "reporting-exception", _exception)]
        found = [(field, suffix, parse) for field, suffix, parse in options if field in links]
        if not found:
            return {"status": "not_reported", "parent_lei": None, "source_url": lei.SOURCE + identifier}
        if len(found) != 1:
            raise ValueError("Conflicting GLEIF links")
        field, suffix, parse = found[0]
        source = base + suffix
        if links[field] != source:
            raise ValueError("Unexpected GLEIF link")
        doc = await _document(client, source)
        if doc is None:
            raise ValueError("Announced record not available")
        return {"source_url": source, **parse(doc["data"], identifier, kind, now)}
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return {"status": "unavailable", "parent_lei": None, "source_url": lei.SOURCE + identifier}


async def lookup(identifier, *, transport=None):
    base = {"lei": identifier, "source": "GLEIF", "source_url": lei.SOURCE + identifier,
            "scope": "accounting_consolidation", "direct": None, "ultimate": None}
    if transport is None:
        entry = _CACHE.get(identifier)
        if entry and entry[0] > monotonic():
            _CACHE.move_to_end(identifier)
            return entry[1]
    now = datetime.now(timezone.utc)
    base["observed_utc"] = now.isoformat(timespec="seconds")
    unavailable = {**base, "status": "unavailable"}
    if lei.SLOTS.locked():
        return {**unavailable, "reason": "lookup_capacity"}
    try:
        async with lei.SLOTS, httpx.AsyncClient(
                follow_redirects=False, timeout=6, transport=transport, trust_env=False) as client:
            payload = await _document(client, base["source_url"])
            if payload is None:
                return {**base, "status": "not_found"}
            child = lei.extract(payload, identifier)
            sides = {kind: await _side(client, payload["data"], identifier, kind, now) for kind in KINDS}
    except (httpx.HTTPError, ValueError, KeyError, TypeError, RecursionError):
        return unavailable
    complete = all(side["status"] != "unavailable" for side in sides.values())
    result = {**base, **sides, "entity_registration_status": child["registration_status"],
              "status": "complete" if complete else "partial"}
    if complete and transport is None:
        _CACHE[identifier] = (monotonic() + 300, result)
        _CACHE.move_to_end(identifier)
        if len(_CACHE) > 64:
            _CACHE.popitem(last=False)
    return result
