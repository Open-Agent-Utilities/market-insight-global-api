"""One issuer's current reports from the recent SEC submissions index."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from html.parser import HTMLParser
import re

import httpx

from . import edgar_batch, sec_insiders as sec

DESCRIPTION = "List new SEC 8-K and 8-K/A filings for one issuer after a saved accession cursor."
LIMIT = 25
CURSOR_PATTERN = f"^{sec.ACCESSION.pattern}$"
SCHEMA = {
    "type": "object", "required": ["issuer"], "additionalProperties": False,
    "properties": {
        "issuer": {"type": "string", "minLength": 1, "maxLength": 16},
        "cursor": {"anyOf": [{"type": "string", "pattern": edgar_batch.UPDATES_CURSOR_PATTERN},
                             {"type": "null"}]},
        "limit": {"type": "integer", "minimum": 1, "maximum": LIMIT, "default": 10},
    },
}
FORMS = {"8-K", "8-K/A"}
ITEM_CODE = re.compile(r"[0-9]\.[0-9]{2}")
HTML_DOCUMENT = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,119}\.html?", re.IGNORECASE)
AMENDMENT_DATE = re.compile(
    r"\b(?:amends|to amend)(?: and (?:supplements|restates))? the (?:current report on )?"
    r"form 8-k (?:filed|furnished) .{0,240}?\b"
    r"([a-z]+ [0-9]{1,2}, [0-9]{4})\s*\(\s*(?:the\s+)?[“\"']"
    r"original (?:report|filing|form 8-k)[”\"']\s*\)",
    re.IGNORECASE,
)
ASCII_DASHES = str.maketrans("‐‑–—", "----")
MAX_AMENDMENT_LOOKUPS = 3
MAX_AMENDMENT_BYTES = 1024 * 1024


def _items(raw):
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None, "missing"
    if not isinstance(raw, str):
        return None, "unparseable"
    entries = [item.strip() for item in raw.split(",")]
    if not all(ITEM_CODE.fullmatch(item) for item in entries):
        return None, "unparseable"
    return list(dict.fromkeys(entries)), "reported"


def indexed_reports(payload, cik):
    name = edgar_batch._issuer_name(payload, cik)
    try:
        recent = payload["filings"]["recent"]
        required = {key: recent[key] for key in ("form", "accessionNumber", "filingDate", "acceptanceDateTime")}
        if not all(isinstance(column, list) for column in required.values()):
            return name, [], None
        count = len(required["form"])
        if any(len(column) != count for column in required.values()):
            return name, [], None
        ordered_index = {**required, "reportDate": [None] * count, "primaryDocument": [None] * count}
        _, rows, unusable = edgar_batch._issuer_rows(
            {"cik": cik, "name": name, "filings": {"recent": ordered_index}}, cik, FORMS,
        )
    except (KeyError, TypeError, sec.SourceUnavailable):
        return name, [], None

    raw_items = recent.get("items")
    filenames = recent.get("primaryDocument")
    item_column = isinstance(raw_items, list) and len(raw_items) == count
    file_column = isinstance(filenames, list) and len(filenames) == count
    metadata = {}
    for i, form in enumerate(required["form"]):
        accession = required["accessionNumber"][i]
        if form not in FORMS or not edgar_batch._accession(accession):
            continue
        codes, item_status = _items(raw_items[i] if item_column else None)
        filename = filenames[i] if file_column else None
        document = filename if isinstance(filename, str) and HTML_DOCUMENT.fullmatch(filename) else None
        if accession in metadata:
            previous_codes, previous_status, previous_document = metadata[accession]
            if (previous_codes, previous_status) != (codes, item_status):
                codes, item_status = None, "conflicting"
            if previous_document != document:
                document = None
        metadata[accession] = (codes, item_status, document)

    for row in rows:
        accession = row["accession"]
        codes, item_status, filename = metadata[accession]
        row.pop("report_period")
        row.update(item_codes=codes, items_status=item_status,
                   document_url=edgar_batch._directory(cik, accession)+"/"+filename if filename else None)
        if row["is_amendment"]:
            row["amendment_linkage"] = "unknown"
    return name, rows, unusable


class _AmendmentDescriptions(HTMLParser):
    def __init__(self):
        super().__init__()
        self.descriptions = []
        self.parts = None

    def handle_starttag(self, tag, attrs):
        if tag == "ix:nonnumeric" and (dict(attrs).get("name") or "").lower() == "dei:amendmentdescription":
            self.parts = []

    def handle_data(self, data):
        if self.parts is not None:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "ix:nonnumeric" and self.parts is not None:
            self.descriptions.append(" ".join("".join(self.parts).translate(ASCII_DASHES).split()))
            self.parts = None


def amended_filing(raw, amendment, originals):
    if len(raw) > MAX_AMENDMENT_BYTES:
        return None
    parser = _AmendmentDescriptions()
    try:
        parser.feed(raw.decode("utf-8-sig"))
        parser.close()
        dates = {datetime.strptime(text.title(), "%B %d, %Y").date().isoformat()
                 for description in parser.descriptions for text in AMENDMENT_DATE.findall(description)}
    except (ValueError, UnicodeError):
        return None
    if len(dates) != 1 or not originals:
        return None
    original_date = dates.pop()
    # The first covered filing day can be an incomplete day at the index boundary.
    if original_date <= min(row["filing_date"] for row in originals):
        return None
    matches = [row for row in originals if row["filing_date"] == original_date
               and row["accepted_utc"] < amendment["accepted_utc"]]
    return matches[0] if len(matches) == 1 else None


async def page_from_index(edgar, client, payload, cik, cursor, limit, *, after_empty=False, link_amendments=True):
    name, rows, unusable = indexed_reports(payload, cik)
    if unusable != 0:
        page = {"status": "index_incomplete", "filings": [], "next_cursor": cursor,
                "has_more": None, "unusable_index_rows": unusable}
    else:
        page = edgar_batch.update_page(rows, cursor, limit, after_empty=after_empty)
        if page["status"] == "cursor_outside_coverage":
            page.pop("next_cursor")
        if not link_amendments:
            return name, page
        amendments = [row for row in page["filings"] if row["is_amendment"] and row["document_url"]]
        originals = [row for row in rows if row["form"] == "8-K"]
        try:
            async with asyncio.timeout(4):
                for row in amendments[:MAX_AMENDMENT_LOOKUPS]:
                    try:
                        raw = await edgar.get(client, row["document_url"])
                    except (sec.IssuerNotFound, sec.SourceUnavailable):
                        continue
                    if original := amended_filing(raw, row, originals):
                        row.update(amendment_linkage="linked", amended_accession=original["accession"],
                                   amendment_source_url=row["document_url"])
        except TimeoutError:
            pass
    return name, page


async def updates(edgar, issuer, cursor, limit):
    if cursor not in (None, edgar_batch.EMPTY_CURSOR) and not edgar_batch._accession(cursor):
        raise ValueError("Send a SEC accession or observed-empty cursor.")
    async with httpx.AsyncClient(headers={"User-Agent": sec.USER_AGENT}, timeout=6, follow_redirects=False) as client:
        cik = await edgar.cik(client, issuer)
        source = f"{sec.SEC_DATA}/submissions/CIK{cik}.json"
        payload = await edgar.json(client, source)
        name, page = await page_from_index(edgar, client, payload, cik, cursor, limit)
    return {"issuer": {"cik": cik, "name": name}, "source_url": source,
            "coverage": "recent_index_by_acceptance_time",
            "observed_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"), **edgar_batch.external_checkpoint(page)}
