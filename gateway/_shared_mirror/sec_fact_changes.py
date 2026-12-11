"""Compare exact directly reported fiscal-quarter facts from SEC EDGAR."""
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, localcontext
import json
import re
from time import monotonic
from typing import Literal, get_args

import httpx

from . import edgar_batch, sec_insiders as sec


DESCRIPTION = "Compare one directly reported SEC fiscal-quarter fact QoQ or YoY with exact context and both filing links."
TAXONOMY = "us-gaap"
Concept = Literal["NetIncomeLoss", "Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax"]
Comparison = Literal["qoq", "yoy"]
CONCEPTS = get_args(Concept)
MODES = get_args(Comparison)
UNIT = re.compile(r"[A-Z]{3}")
DATE_PATTERN = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"
ORIGINALS = {"10-Q", "10-K"}
AMENDMENTS = {"10-Q/A", "10-K/A"}
TRANSITIONS = {"10-QT", "10-KT", "10-QT/A", "10-KT/A"}
PERIODIC = ORIGINALS | AMENDMENTS | TRANSITIONS
CACHE_SECONDS = 300
CACHE_ENTRIES = 12
MAX_CONCEPT_BYTES = 512 * 1024
SCHEMA = {
    "type": "object", "required": ["issuer", "concept"], "additionalProperties": False,
    "properties": {
        "issuer": {**sec.SCHEMA["properties"]["issuer"], "description": "SEC ticker or 1–10 digit CIK, e.g. AAPL."},
        "concept": {"type": "string", "enum": list(CONCEPTS),
                    "description": "Supported SEC US-GAAP tag: NetIncomeLoss, Revenues or RevenueFromContractWithCustomerExcludingAssessedTax, e.g. NetIncomeLoss."},
        "comparison": {"type": "string", "enum": list(MODES), "default": "yoy",
                       "description": "Quarter-over-quarter (qoq) or year-over-year (yoy), e.g. yoy."},
        "period_end": {"anyOf": [{"type": "string", "pattern": DATE_PATTERN}, {"type": "null"}],
                       "default": None,
                       "description": "Fiscal period end date. Omit or send null to choose the latest period. ISO 8601 calendar date (YYYY-MM-DD), e.g. 2026-10-17."},
        "unit": {"type": "string", "pattern": "^" + UNIT.pattern + "$", "default": "USD",
                 "description": "Three-letter uppercase currency unit, e.g. USD."},
    },
}


class Inconclusive(ValueError):
    """Stable reason for an unsupported or ambiguous comparison."""


@dataclass(frozen=True)
class Filing:
    accession: str
    form: str
    filed: date
    accepted: datetime | None

    def reference(self, cik):
        base = edgar_batch._directory(cik, self.accession)
        return {"accession": self.accession, "form": self.form, "filing_date": self.filed.isoformat(),
                "filing_url": f"{base}/{self.accession}-index.html"}


@dataclass(frozen=True)
class Quarter:
    start: date
    end: date
    original: Filing
    amendments: tuple[Filing, ...]

    @property
    def days(self):
        return (self.end - self.start).days + 1


class Sources:
    def __init__(self):
        self.cache = OrderedDict()

    async def get(self, url, read):
        entry = self.cache.get(url)
        if entry is not None and entry[0] > monotonic():
            self.cache.move_to_end(url)
            return entry[1]
        value = await read()
        self.cache[url] = (monotonic() + CACHE_SECONDS, value)
        self.cache.move_to_end(url)
        while len(self.cache) > CACHE_ENTRIES:
            self.cache.popitem(last=False)
        return value


def period_end_value(value):
    if value is None:
        return None
    if isinstance(value, str) and sec.DATE.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise ValueError("Use a valid YYYY-MM-DD fiscal period end.")


def _accepted(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _source_date(value):
    try:
        return period_end_value(value)
    except ValueError:
        return None


def indexed_periods(payload, cik):
    name = edgar_batch._issuer_name(payload, cik)
    try:
        recent = payload["filings"]["recent"]
        columns = [recent[field] for field in ("form", "accessionNumber", "filingDate", "reportDate", "acceptanceDateTime")]
        if not all(isinstance(col, list) for col in columns) or len({len(col) for col in columns}) != 1:
            raise ValueError
        periods = defaultdict(list)
        incomplete = set()
        undated = []
        seen = {}
        for form, accession, filed, end, accepted in zip(*columns):
            if not isinstance(form, str):
                raise ValueError
            if form not in PERIODIC:
                continue
            end, filed = _source_date(end), _source_date(filed)
            if end is None:
                undated.append(filed)
                continue
            if (filed is None or filed < end or not isinstance(accession, str)
                    or not sec.ACCESSION.fullmatch(accession)):
                incomplete.add(end)
                continue
            filing = Filing(accession, form, filed, _accepted(accepted))
            if accession in seen:
                if seen[accession] != (end, filing):
                    incomplete.update((end, seen[accession][0]))
                continue
            seen[accession] = (end, filing)
            periods[end].append(filing)
    except (KeyError, TypeError, ValueError):
        raise sec.SourceUnavailable from None
    return name, periods, incomplete, undated


async def _read_index(edgar, client, url, cik):
    return indexed_periods(await edgar.json(client, url), cik)


def _quarter_bounds(periods, ends, index):
    start, end = ends[index - 1] + timedelta(days=1), ends[index]
    originals = [f for f in periods[end] if f.form in ORIGINALS]
    original = originals[0]
    amendments = tuple(f for f in periods[end] if f.form == original.form + "/A")
    return Quarter(start, end, original, amendments)


def _windows(periods, incomplete, undated, wanted, mode):
    ends = sorted(periods.keys() | incomplete)
    if not ends:
        raise Inconclusive("period_index_incomplete" if undated else "no_indexed_periods")
    anchor = wanted or ends[-1]
    if anchor not in ends:
        raise Inconclusive("current_period_not_indexed")
    current = ends.index(anchor)
    previous = current - (1 if mode == "qoq" else 4)
    if previous < 1:
        raise Inconclusive("insufficient_recent_index_coverage")
    chain = ends[previous - 1:current + 1]
    # A missing report date cannot affect the chain when its filing was
    # already public before the earliest reporting boundary we are using.
    if incomplete.intersection(chain) or any(filed is None or filed >= chain[0] for filed in undated):
        raise Inconclusive("period_index_incomplete")
    for end in chain:
        forms = [f.form for f in periods[end]]
        if TRANSITIONS.intersection(forms):
            raise Inconclusive("transition_period")
        if sum(form in ORIGINALS for form in forms) != 1:
            raise Inconclusive("period_filing_ambiguous")
    if any(not 77 <= (end - start).days <= 105 for start, end in zip(chain, chain[1:])):
        raise Inconclusive("nonconsecutive_quarter_boundaries")
    if mode == "yoy" and (not 357 <= (anchor - ends[previous]).days <= 378
                          or sum(f.form == "10-K" for end in chain[2:] for f in periods[end]) != 1):
        raise Inconclusive("fiscal_year_boundaries_mismatch")
    current_quarter = _quarter_bounds(periods, ends, current)
    previous_quarter = _quarter_bounds(periods, ends, previous)
    if abs(current_quarter.days - previous_quarter.days) > 7:
        raise Inconclusive("quarter_duration_mismatch")
    return current_quarter, previous_quarter


async def _read_concept(edgar, client, url, cik, concept):
    raw = await edgar.get(client, url)
    if len(raw) > MAX_CONCEPT_BYTES:
        raise sec.SourceUnavailable
    try:
        item = json.loads(raw, parse_float=Decimal)
        if (str(item["cik"]).zfill(10) != cik or item["tag"] != concept or item["taxonomy"] != TAXONOMY
                or not isinstance(item["units"], dict)):
            raise ValueError
        return item["units"]
    except (KeyError, TypeError, ValueError, RecursionError):
        raise sec.SourceUnavailable from None


def _money(amount):
    if type(amount) not in (int, Decimal):
        raise Inconclusive("invalid_reported_amount")
    value = Decimal(amount)
    if (not value.is_finite() or len(value.as_tuple().digits) > 30
            or not -12 <= value.as_tuple().exponent <= 12 or value.adjusted() > 29):
        raise Inconclusive("invalid_reported_amount")
    return value


def _fact(rows, quarter, filing):
    values = set()
    for row in rows.get(filing.accession, []):
        if (row.get("start"), row.get("end")) != (quarter.start.isoformat(), quarter.end.isoformat()):
            continue
        fy, fp = row.get("fy"), row.get("fp")
        if (row.get("form") != filing.form or row.get("filed") != filing.filed.isoformat()
                or type(fy) is not int or not 1900 <= fy <= 9999):
            raise Inconclusive("fact_filing_context_mismatch")
        if quarter.original.form == "10-K" and fp == "FY":
            number = 4
        elif quarter.original.form == "10-Q" and fp in ("Q1", "Q2", "Q3"):
            number = int(fp[-1])
        else:
            raise Inconclusive("invalid_fiscal_focus")
        values.add((_money(row.get("val")), fy, number))
    if len(values) > 1:
        raise Inconclusive("conflicting_exact_facts")
    return next(iter(values), None)


def _select(rows, quarter):
    original = _fact(rows, quarter, quarter.original)
    found = [(quarter.original, original)] if original is not None else []
    omitted_amendments = []
    for filing in quarter.amendments:
        fact = _fact(rows, quarter, filing)
        if fact is None:
            omitted_amendments.append(filing)
            continue
        if original and fact[1:] != original[1:]:
            raise Inconclusive("amendment_fiscal_focus_mismatch")
        if filing.filed < quarter.original.filed:
            raise Inconclusive("amendment_filing_order_unknown")
        if filing.filed == quarter.original.filed and (
            filing.accepted is None or quarter.original.accepted is None or filing.accepted <= quarter.original.accepted
        ):
            raise Inconclusive("amendment_filing_order_unknown")
        found.append((filing, fact))
    if not found:
        return original, None, omitted_amendments
    if len({fact[1:] for _, fact in found}) != 1:
        raise Inconclusive("amendment_fiscal_focus_mismatch")
    last_date = max(filing.filed for filing, _ in found)
    latest = [(filing, fact) for filing, fact in found if filing.filed == last_date]
    if len(latest) > 1:
        order = [filing.accepted for filing, _ in latest]
        if None in order or len(set(order)) != len(order):
            raise Inconclusive("amendment_filing_order_unknown")
        latest.sort(key=lambda item: item[0].accepted)
    return original, latest[-1], omitted_amendments


def _receipt(rows, quarter, cik):
    result = {
        "period_start": quarter.start.isoformat(), "period_end": quarter.end.isoformat(), "days": quarter.days,
        "period_filing": quarter.original.reference(cik), "original": None, "latest": None,
        "fiscal_year": None, "fiscal_quarter": None, "amendments_without_fact": None,
    }
    try:
        original, latest, omitted = _select(rows, quarter)
    except Inconclusive as error:
        return result, None, str(error)
    result["amendments_without_fact"] = [filing.reference(cik) for filing in omitted]
    if latest is None:
        return result, None, "direct_quarter_fact_unavailable"
    filing, (amount, year, number) = latest
    if original is not None:
        result["original"] = {**quarter.original.reference(cik), "amount": format(original[0], "f")}
    result["latest"] = {**filing.reference(cik), "amount": format(amount, "f")}
    result["fiscal_year"], result["fiscal_quarter"] = year, number
    return result, (amount, year, number), None


def _change(current, previous, mode):
    amount, year, quarter = current
    baseline, prior_year, prior_quarter = previous
    expected = ((prior_year + 1, prior_quarter) if mode == "yoy" else
                (prior_year + (prior_quarter == 4), prior_quarter % 4 + 1))
    if (year, quarter) != expected:
        raise Inconclusive("fiscal_focus_not_comparable")
    with localcontext() as context:
        context.prec = 64
        change = amount - baseline
        percent = (change * 100 / baseline).quantize(Decimal("0.000001")) if baseline > 0 else None
    return {
        "amount": format(change, "f"),
        "direction": "increased" if change > 0 else "decreased" if change < 0 else "unchanged",
        "percent": format(percent, "f") if percent is not None else None,
        "percent_reason": None if percent is not None else "nonpositive_prior",
    }


PACKET_DESCRIPTION = "Compare up to three SEC facts on one issuer, fiscal window and currency, keeping both filing links."
PACKET_SCHEMA = {
    **SCHEMA, "required": ["issuer", "concepts"],
    "properties": {**{key: value for key, value in SCHEMA["properties"].items() if key != "concept"},
                   "concepts": {"type": "array", "minItems": 1, "maxItems": len(CONCEPTS), "uniqueItems": True,
                                "items": SCHEMA["properties"]["concept"]}},
}


def _with_units(result, units, unit, current, previous, cik):
    result["available_units"] = sorted(key for key in units if UNIT.fullmatch(key))
    if unit not in units:
        result["reasons"] = ["unit_unavailable"]
        return result
    raw = units[unit]
    if not isinstance(raw, list) or not all(isinstance(row, dict) for row in raw):
        raise sec.SourceUnavailable
    rows = defaultdict(list)
    for row in raw:
        accession = row.get("accn")
        if isinstance(accession, str):
            rows[accession].append(row)
    result["current"], current_fact, current_error = _receipt(rows, current, cik)
    result["previous"], prior_fact, prior_error = _receipt(rows, previous, cik)
    if current_error or prior_error:
        result["reasons"] = [f"{side}_{reason}" for side, reason in
                             (("current", current_error), ("previous", prior_error)) if reason]
        return result
    try:
        result["change"] = _change(current_fact, prior_fact, result["comparison"])
    except Inconclusive as error:
        result["reasons"] = [str(error)]
    else:
        result["status"] = "comparable"
    return result


async def compare_packet(edgar, sources, issuer, *, concepts, comparison, period_end, unit, strict_sources=False):
    if not 1 <= len(concepts) <= len(CONCEPTS) or len(set(concepts)) != len(concepts) or set(concepts) - set(CONCEPTS):
        raise ValueError("Choose distinct supported SEC concepts.")
    async with httpx.AsyncClient(headers={"User-Agent": sec.USER_AGENT}, timeout=6, follow_redirects=False) as client:
        cik = await edgar.cik(client, issuer)
        index_url = f"{sec.SEC_DATA}/submissions/CIK{cik}.json"
        name, periods, incomplete, undated = await sources.get(
            index_url, lambda: _read_index(edgar, client, index_url, cik),
        )
        anchor = period_end or max(periods.keys() | incomplete, default=None)
        shared = {"receipt_version": 1, "issuer": {"cik": cik, "name": name}, "taxonomy": TAXONOMY,
                  "comparison": comparison, "unit": unit, "anchor_period_end": anchor.isoformat() if anchor else None,
                  "coverage": "recent_periodic_filings_and_entity_wide_company_concept",
                  "observed_utc": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        window_error = None
        try:
            current, previous = _windows(periods, incomplete, undated, period_end, comparison)
        except Inconclusive as error:
            window_error = str(error)

        results = []
        for concept in concepts:
            concept_url = f"{sec.SEC_DATA}/api/xbrl/companyconcept/CIK{cik}/{TAXONOMY}/{concept}.json"
            result = {**shared, "concept": concept, "source_urls": {"submissions": index_url, "company_concept": concept_url},
                      "status": "inconclusive", "reasons": [], "available_units": None,
                      "current": None, "previous": None, "change": None}
            if window_error:
                result["reasons"] = [window_error]
            else:
                try:
                    units = await sources.get(concept_url, lambda: _read_concept(edgar, client, concept_url, cik, concept))
                    _with_units(result, units, unit, current, previous, cik)
                except sec.IssuerNotFound:
                    result["reasons"] = ["concept_unavailable"]
                except sec.SourceUnavailable:
                    if strict_sources:
                        raise
                    result["reasons"] = ["concept_source_unavailable"]
            results.append(result)
    count = sum(result["status"] == "comparable" for result in results)
    return {**shared, "status": "comparable" if count == len(results) else "partial" if count else "inconclusive",
            "requested_concepts": len(concepts), "comparable_concepts": count,
            "source_url": index_url, "comparisons": results}


async def compare(edgar, sources, issuer, *, concept, comparison, period_end, unit):
    report = await compare_packet(edgar, sources, issuer, concepts=[concept], comparison=comparison,
                                  period_end=period_end, unit=unit, strict_sources=True)
    return report["comparisons"][0]
