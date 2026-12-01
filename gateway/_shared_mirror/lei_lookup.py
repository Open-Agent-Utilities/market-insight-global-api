"""One exact GLEIF legal entity identifier record."""
import asyncio
from datetime import datetime, timezone
import json
import re

import httpx

DESCRIPTION = "Look up one exact Legal Entity Identifier in GLEIF and return entity and registration evidence."
SCHEMA = {"type":"object","required":["lei"],"additionalProperties":False,
          "properties":{"lei":{"type":"string","minLength":20,"maxLength":20}}}
SOURCE = "https://api.gleif.org/api/v1/lei-records/"
FORMAT = re.compile(r"[A-Z0-9]{18}[0-9]{2}")
SLOTS = asyncio.Semaphore(4)


def identifier(value):
    if not isinstance(value, str) or not value.isascii() or not FORMAT.fullmatch(value.upper()):
        raise ValueError("Send one 20-character LEI.")
    value = value.upper()
    checksum = 0
    for char in value:
        checksum = (checksum * (10 if char.isdigit() else 100) + int(char, 36)) % 97
    if checksum != 1:
        raise ValueError("The LEI checksum is invalid.")
    return value


def _utc(value):
    if not isinstance(value,str):
        return None
    try:
        timestamp=datetime.fromisoformat(value[:-1]+"+00:00" if value.endswith("Z") else value)
        return timestamp.astimezone(timezone.utc).isoformat() if timestamp.tzinfo else None
    except (ValueError,OverflowError):
        return None


def extract(payload, lei):
    record = payload["data"]
    if record["id"] != lei or record["attributes"]["lei"] != lei or record["type"] != "lei-records":
        raise ValueError("Mismatched GLEIF record")
    entity = record["attributes"]["entity"]
    registration = record["attributes"]["registration"]
    core = {"legal_name":entity["legalName"]["name"],"jurisdiction":entity["jurisdiction"],
            "entity_status":entity["status"],"registration_status":registration["status"]}
    if any(not isinstance(value, str) or not value.strip() for value in core.values()):
        raise ValueError("Incomplete GLEIF record")
    return {**core,"registered_utc":_utc(registration.get("initialRegistrationDate")),
            "last_updated_utc":_utc(registration.get("lastUpdateDate")),
            "next_renewal_utc":_utc(registration.get("nextRenewalDate"))}


async def lookup(lei):
    result = {"lei":lei,"source":"GLEIF","source_url":SOURCE+lei,
              "observed_utc":datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if SLOTS.locked():
        return {**result,"status":"unavailable","reason":"lookup_capacity"}
    async with SLOTS:
        return await _lookup(lei,result)


async def _lookup(lei,result):
    try:
        async with httpx.AsyncClient(follow_redirects=False,timeout=6) as client:
            async with client.stream("GET",SOURCE+lei,headers={"Accept":"application/vnd.api+json"}) as response:
                if response.status_code == 404:
                    return {**result,"status":"not_found"}
                response.raise_for_status()
                raw = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=32768):
                    raw.extend(chunk)
                    if len(raw) > 65536:
                        raise ValueError("GLEIF result too large")
        return {**result,"status":"found",**extract(json.loads(raw),lei)}
    except (httpx.HTTPError,ValueError,TypeError,KeyError,RecursionError):
        return {**result,"status":"unavailable"}
