"""Bounded legal-name candidate search of the GLEIF Golden Copy."""
import asyncio
from datetime import datetime, timezone
import json
import re
import unicodedata

import httpx

from .lei_lookup import SOURCE, identifier

DESCRIPTION = "Find up to five unconfirmed GLEIF LEI candidates by legal name and optional exact legal jurisdiction."
NAME_MIN, NAME_MAX = 2, 200
JURISDICTION_PATTERN = r"^[A-Za-z]{2}(-[A-Za-z0-9]{1,3})?$"
SCHEMA = {
    "type": "object",
    "required": ["legal_name"],
    "additionalProperties": False,
    "properties": {
        "legal_name": {"type": "string", "minLength": NAME_MIN, "maxLength": NAME_MAX},
        "jurisdiction": {"anyOf": [{"type": "string", "pattern": JURISDICTION_PATTERN}, {"type": "null"}]},
    },
}
SEARCH_URL = SOURCE.rstrip("/")
PAGE_SIZE, MAX_CANDIDATES = 20, 5
MAX_BYTES = 192 * 1024
SLOTS = asyncio.Semaphore(2)


def _words(name):
    name = unicodedata.normalize("NFKC", name).casefold()
    return "".join(char if unicodedata.category(char)[0] in "LMN" else " " for char in name).split()


def query_name(name):
    if any(unicodedata.category(char) in {"Cc", "Cs"} for char in name):
        raise ValueError("Send a legal name without control characters.")
    name = " ".join(name.split())
    if sum(char.isalnum() for char in name) < NAME_MIN:
        raise ValueError("Send a legal name with at least two letters or digits.")
    return name


def _match(query_words, name):
    name_words = _words(name)
    if query_words == name_words:
        return 0, "normalized_exact"
    if f" {' '.join(query_words)} " in f" {' '.join(name_words)} ":
        return 1, "contains_name_phrase"
    if set(query_words).issubset(name_words):
        return 2, "contains_name_words"
    return None


def _candidate(record, query_words, jurisdiction):
    lei = identifier(record["id"])
    attributes = record["attributes"]
    if record["type"] != "lei-records" or attributes["lei"] != lei:
        raise ValueError("Mismatched GLEIF record")
    entity = attributes["entity"]
    name = entity["legalName"]["name"]
    legal_jurisdiction = entity["jurisdiction"]
    status = attributes["registration"]["status"]
    if any(not isinstance(value, str) or not value.strip() for value in (name, legal_jurisdiction, status)):
        raise ValueError("Incomplete GLEIF record")
    if jurisdiction and legal_jurisdiction != jurisdiction:
        return None
    match = _match(query_words, name)
    if match is None:
        return None
    rank, reason = match
    address = entity.get("legalAddress")
    city = address.get("city") if isinstance(address, dict) else None
    return (rank, name.casefold(), lei), {
        "lei": lei,
        "legal_name": name,
        "jurisdiction": legal_jurisdiction,
        "city": city if isinstance(city, str) and city.strip() else None,
        "registration_status": status,
        "name_match": reason,
        "source_url": SOURCE + lei,
    }


def _extract(payload, name, jurisdiction):
    data = payload["data"]
    pagination = payload["meta"]["pagination"]
    total = pagination["total"]
    if (type(total) is not int or total < 0 or pagination["currentPage"] != 1
            or not isinstance(data, list) or len(data) != min(total, PAGE_SIZE)):
        raise ValueError("Invalid GLEIF pagination")
    candidates = {}
    words = _words(name)
    for record in data:
        match = _candidate(record, words, jurisdiction)
        if match is None:
            continue
        _, candidate = match
        lei = candidate["lei"]
        if lei in candidates and candidates[lei] != match:
            raise ValueError("Conflicting GLEIF records share an LEI")
        candidates[lei] = match
    ranked = [candidate for _, candidate in sorted(candidates.values(), key=lambda item: item[0])]
    return {
        "status": "candidates_found" if ranked else "no_match",
        "candidates": ranked[:MAX_CANDIDATES],
        "coverage": {
            "provider_matches": total,
            "records_examined": len(data),
            "truncated": total > len(data) or len(ranked) > MAX_CANDIDATES,
        },
    }


async def _search(name, jurisdiction):
    # GLEIF treats commas as separators for multiple filter values.
    query = " ".join(name.replace(",", " ").split())
    params = {"filter[entity.legalName]": query, "page[number]": "1", "page[size]": str(PAGE_SIZE)}
    if jurisdiction:
        params["filter[entity.jurisdiction]"] = jurisdiction
    raw = bytearray()
    async with asyncio.timeout(7), httpx.AsyncClient(follow_redirects=False, timeout=6) as client:
        async with client.stream(
            "GET", SEARCH_URL, params=params, headers={"Accept": "application/vnd.api+json"},
        ) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes(chunk_size=32768):
                raw.extend(chunk)
                if len(raw) > MAX_BYTES:
                    raise ValueError("GLEIF result too large")
    return _extract(json.loads(raw), name, jurisdiction)


async def search(name, jurisdiction):
    result = {
        "source": "GLEIF",
        "source_url": SEARCH_URL,
        "observed_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "query": {"legal_name": name, "jurisdiction": jurisdiction},
        "selection_required": True,
    }
    unavailable = {
        **result,
        "status": "unavailable",
        "candidates": [],
        "coverage": {"provider_matches": None, "records_examined": None, "truncated": None},
    }
    if SLOTS.locked():
        return {**unavailable, "reason": "search_capacity"}
    async with SLOTS:
        try:
            return {**result, **await _search(name, jurisdiction)}
        except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError, RecursionError):
            return unavailable
