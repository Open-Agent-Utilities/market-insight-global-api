"""Read recent official Form 4 filings for one issuer."""
import asyncio
from datetime import datetime, timezone
import json
import re
from time import monotonic
from xml.etree import ElementTree

import httpx

DESCRIPTION = "Look up recent SEC Form 4 insider transactions and amendments for one issuer ticker or CIK."
MAX_LIMIT = 5
SCHEMA = {
    "type": "object", "required": ["issuer"], "additionalProperties": False,
    "properties": {"issuer": {"type": "string", "minLength": 1, "maxLength": 16},
                   "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT, "default": 3}},
}
SEC_DATA = "https://data.sec.gov"
SEC_FILES = "https://www.sec.gov"
USER_AGENT = "Market Insight Global support@market-insight-global.com"
MAX_SOURCE_BYTES = 5 * 1024 * 1024
ACCESSION = re.compile(r"[0-9]{10}-[0-9]{2}-[0-9]{6}")
DOCUMENT = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,119}\.xml", re.IGNORECASE)
SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9.-]{0,15}")
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
FORMS = {"4", "4/A"}


class SourceUnavailable(Exception):
    pass


class IssuerNotFound(Exception):
    pass


class IssuerAmbiguous(Exception):
    pass


def issuer_value(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 16:
        raise ValueError("Send one issuer ticker or CIK as text.")
    value = value.strip().upper()
    if value.isascii() and value.isdecimal():
        if len(value) <= 10 and int(value):
            return value.zfill(10)
        raise ValueError("Send a nonzero CIK of up to ten digits.")
    if not SYMBOL.fullmatch(value):
        raise ValueError("Use a ticker such as AAPL or a SEC CIK.")
    return value.replace(".", "-")


def _text(root, path):
    return (root.findtext(path) or "").strip() or None


def _transaction(row, security_type):
    paths = {
        "security_title": "securityTitle/value", "transaction_date": "transactionDate/value",
        "code": "transactionCoding/transactionCode", "shares": "transactionAmounts/transactionShares/value",
        "price_per_share": "transactionAmounts/transactionPricePerShare/value",
        "acquired_disposed": "transactionAmounts/transactionAcquiredDisposedCode/value",
        "shares_after": "postTransactionAmounts/sharesOwnedFollowingTransaction/value",
        "ownership": "ownershipNature/directOrIndirectOwnership/value",
    }
    if security_type == "derivative":
        paths.update({"exercise_price": "conversionOrExercisePrice/value",
                      "underlying_title": "underlyingSecurity/underlyingSecurityTitle/value",
                      "underlying_shares": "underlyingSecurity/underlyingSecurityShares/value",
                      "expiration_date": "expirationDate/value"})
    return {"security_type": security_type, **{key: _text(row, path) for key, path in paths.items()}}


def xml_filing(source, cik, form):
    text = source.decode("utf-8-sig")
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        raise ValueError("Unexpected XML declarations")
    root = ElementTree.fromstring(text)
    for node in root.iter():
        node.tag = node.tag.rsplit("}", 1)[-1]
    authority = _text(root, "issuer/issuerCik")
    if (root.tag != "ownershipDocument" or not authority or authority.zfill(10) != cik
            or _text(root, "documentType") != form):
        raise ValueError("Filing does not match the issuer and form")
    owners = [{
        "cik": _text(owner, "reportingOwnerId/rptOwnerCik"),
        "name": _text(owner, "reportingOwnerId/rptOwnerName"),
        "officer_title": _text(owner, "reportingOwnerRelationship/officerTitle"),
    } for owner in root.findall("reportingOwner")]
    rows = []
    for kind, path in [("non_derivative", "nonDerivativeTable/nonDerivativeTransaction"),
                       ("derivative", "derivativeTable/derivativeTransaction")]:
        rows.extend(_transaction(node, kind) for node in root.findall(path))
    return {"status": "parsed", "reporting_owners": owners, "period_of_report": _text(root, "periodOfReport"),
            "original_submission_date": _text(root, "dateOfOriginalSubmission"),
            "transactions": rows[:100], "transaction_count": len(rows), "transactions_truncated": len(rows) > 100}


def _get_filings(payload, cik, limit):
    try:
        matched = str(payload["cik"]).zfill(10) == cik
        name = payload["name"]
        recent = payload["filings"]["recent"]
        columns = [recent[column] for column in ("form", "accessionNumber", "filingDate", "primaryDocument")]
    except (KeyError, TypeError):
        raise SourceUnavailable from None
    if not matched or not isinstance(name, str) or not all(isinstance(column, list) for column in columns):
        raise SourceUnavailable
    if len({len(column) for column in columns}) != 1:
        raise SourceUnavailable
    selected = []
    seen = set()
    for form, accession, date, path in zip(*columns):
        if not isinstance(form, str):
            raise SourceUnavailable
        if form not in FORMS:
            continue
        if not isinstance(accession, str) or not ACCESSION.fullmatch(accession) or not isinstance(date, str) or not DATE.fullmatch(date):
            raise SourceUnavailable
        if accession in seen:
            continue
        seen.add(accession)
        filename = path.rsplit("/", 1)[-1] if isinstance(path, str) else ""
        directory = f"{SEC_FILES}/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}"
        selected.append({"form": form, "is_amendment": form == "4/A", "accession": accession, "filing_date": date,
                         "filing_url": f"{directory}/{accession}-index.html",
                         "xml_url": f"{directory}/{filename}" if DOCUMENT.fullmatch(filename) else None})
    selected.sort(key=lambda item: (item["filing_date"], item["accession"]), reverse=True)
    return name, selected[:limit], len(selected) > limit


class Edgardata:
    def __init__(self):
        self.rate = asyncio.Lock()
        self.map_lock = asyncio.Lock()
        self.concurrency = asyncio.Semaphore(3)
        self.next_request = 0.0
        self.tickers = {}
        self.map_until = 0.0

    async def get(self, client, url):
        async with self.rate:
            await asyncio.sleep(max(0, self.next_request - monotonic()))
            self.next_request = monotonic() + 0.25
        try:
            async with client.stream("GET", url) as response:
                if response.status_code == 404:
                    raise IssuerNotFound
                if response.status_code != 200:
                    raise SourceUnavailable
                data = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    if len(data) + len(chunk) > MAX_SOURCE_BYTES:
                        raise SourceUnavailable
                    data.extend(chunk)
                return bytes(data)
        except httpx.HTTPError:
            raise SourceUnavailable from None

    async def json(self, client, url):
        try:
            return json.loads(await self.get(client, url))
        except (ValueError, UnicodeError, RecursionError):
            raise SourceUnavailable from None

    async def cik(self, client, value):
        if value.isdecimal():
            return value
        async with self.map_lock:
            if monotonic() >= self.map_until:
                try:
                    payload = await self.json(client, SEC_FILES + "/files/company_tickers.json")
                    tickers = {}
                    for row in payload.values():
                        ticker, cik = row["ticker"], row["cik_str"]
                        if not isinstance(ticker, str) or type(cik) is not int or not 0 < cik < 10**10:
                            raise ValueError
                        tickers.setdefault(ticker.upper().replace(".", "-"), set()).add(str(cik).zfill(10))
                    if not tickers:
                        raise ValueError
                except (AttributeError, TypeError, KeyError, ValueError, IssuerNotFound):
                    raise SourceUnavailable from None
                self.tickers = tickers
                self.map_until = monotonic() + 6 * 3600
        candidates = self.tickers.get(value)
        if not candidates:
            raise IssuerNotFound
        if len(candidates) != 1:
            raise IssuerAmbiguous
        return next(iter(candidates))

    async def lookup(self, issuer, limit):
        try:
            await asyncio.wait_for(self.concurrency.acquire(), timeout=2)
        except asyncio.TimeoutError:
            raise SourceUnavailable from None
        try:
            async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=6, follow_redirects=False) as client:
                cik = await self.cik(client, issuer)
                submissions_url = f"{SEC_DATA}/submissions/CIK{cik}.json"
                payload = await self.json(client, submissions_url)
                name, filings, truncated = _get_filings(payload, cik, limit)
                for filing in filings:
                    try:
                        if not filing["xml_url"]:
                            raise ValueError
                        data = await self.get(client, filing["xml_url"])
                        filing.update(xml_filing(data, cik, filing["form"]))
                    except (ValueError, UnicodeError, ElementTree.ParseError):
                        filing.update(status="unparsed")
                    except (IssuerNotFound, SourceUnavailable):
                        filing.update(status="source_unavailable")
                status = "no_recent_filings" if not filings else (
                    "complete" if all(filing["status"] == "parsed" and not filing["transactions_truncated"] for filing in filings) else "partial")
                return {"issuer": {"cik": cik, "name": name}, "source_url": submissions_url, "status": status,
                        "coverage": "recent_issuer_index", "observed_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        "filings": filings, "limit": limit, "truncated": truncated}
        finally:
            self.concurrency.release()
