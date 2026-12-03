"""Compare two issuer-furnished GAAP earnings exhibits with cell provenance."""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, localcontext
from hashlib import sha256
from html.parser import HTMLParser
import re
from urllib.parse import urlsplit

import httpx

from . import edgar_batch, sec_8k, sec_fact_changes, sec_insiders as sec


DESCRIPTION = "Compare Apple or Microsoft quarterly GAAP revenue and diluted EPS from two original SEC 8-K earnings exhibits."
SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["issuer", "previous_accession", "current_accession"],
    "properties": {
        "issuer": {"type": "string", "minLength": 1, "maxLength": 16},
        "previous_accession": {"type": "string", "pattern": sec_8k.CURSOR_PATTERN},
        "current_accession": {"type": "string", "pattern": sec_8k.CURSOR_PATTERN},
    },
}
METRICS = ("revenue", "diluted_eps")
MAX_HTML_BYTES = 2 * 1024 * 1024
MAX_HEADER_ROWS = 6
MAX_COLS = 64
MAX_ROWS = 250
MAX_TABLES = 80
SCALES = {"thousands": 1_000, "millions": 1_000_000, "billions": 1_000_000_000}
UNIT_PATTERN = r"(thousands|millions|billions)"
LAYOUTS = {
    "0000320193": (
        re.compile(r"apple inc\.\s+(condensed consolidated statements of operations)\s*\(unaudited\)\s*"
                   rf"\(in {UNIT_PATTERN}, except number of shares, which are reflected in thousands, and per-share amounts\)\s*$",
                   re.I),
        "total net sales",
    ),
    "0000789019": (
        re.compile(r"microsoft corporation\s+(income statements)\s*"
                   rf"\(in {UNIT_PATTERN}, except per share amounts\)\s*\(unaudited\)\s*$", re.I),
        "total revenue",
    ),
}
DURATION = re.compile(r"(three|six|nine|twelve) months ended(?:\s+(.+))?", re.I)
DATE_LABEL = re.compile(r"[A-Za-z]+ [0-9]{1,2}, [0-9]{4}")
YEAR_LABEL = re.compile(r"[0-9]{4}")
NUMBER = re.compile(r"(?P<open>\()?-?\$?(?P<number>[0-9]{1,18}|[0-9]{1,3}(?:,[0-9]{3}){1,5})(?:\.[0-9]{1,6})?(?P<close>\))?")
HIDDEN = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.I)
NON_CONTENT = {"style", "script", "template", "noscript", "ix:hidden"}
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
NON_GAAP = re.compile(r"\b(non[ -]?gaap|as adjusted|adjusted|pro forma|constant currency)\b", re.I)
OTHER_CURRENCY = re.compile(r"\b(CAD|EUR|GBP|JPY|CNY|RMB|HKD|AUD|NZD|CHF|INR|SGD|"
                            r"canadian dollars?|australian dollars?|euros?|pounds sterling)\b|[€£¥]|C\$|A\$", re.I)
ORIGINAL_FILING = re.compile(
    r"\bcurrent report on form 8-k (?:filed|furnished)(?: with (?:the )?sec)? on "
    r"([a-z]+ [0-9]{1,2}, [0-9]{4})\s*\(\s*(?:the\s+)?[“\"']\s*"
    r"original (?:form 8-k|report|filing)\s*[”\"']\s*\)", re.I,
)


class Inconclusive(ValueError):
    """The available exhibit evidence does not establish a comparable fact."""


@dataclass
class Cell:
    column: int
    span: int
    parts: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)

    @property
    def text(self):
        return " ".join(" ".join(self.parts).split())


@dataclass
class Table:
    index: int
    context: str
    summary: str
    rows: list[list[Cell]] = field(default_factory=list)
    valid: bool = True
    has_caption: bool = False


class Tables(HTMLParser):
    def __init__(self, *, capture_text=False):
        super().__init__()
        self.tables = []
        self.table = None
        self.row = None
        self.cell = None
        self.depth = 0
        self.index = 0
        self.context = deque(maxlen=80)
        self.ignored = []
        self.text = [] if capture_text else None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        hidden = "hidden" in attributes or HIDDEN.search(attributes.get("style") or "")
        if tag == "table":
            self.index += 1
            if self.index > MAX_TABLES:
                raise Inconclusive("exhibit_layout_limit")
        if self.ignored or tag in NON_CONTENT or hidden:
            if hidden and self.depth == 1:
                self.table.valid = False
            if tag == "table" and self.depth == 0:
                self.context.clear()
            if tag not in VOID:
                self.ignored.append(tag)
            return
        if tag == "table":
            if self.depth == 0:
                context = " ".join(" ".join(self.context).split())[-900:]
                self.table = Table(self.index, context, attributes.get("summary") or "")
                self.context.clear()
            else:
                self.table.valid = False
            self.depth += 1
            return
        if self.depth != 1:
            return
        if not self.table.valid:
            return
        if tag == "caption":
            self.table.has_caption = True
        elif tag == "tr":
            if self.row is not None or len(self.table.rows) >= MAX_ROWS:
                self.table.valid = False
                return
            self.row = []
        elif tag in {"td", "th"}:
            if self.row is None or self.cell is not None:
                self.table.valid = False
                return
            raw_span = attributes.get("colspan", "1")
            if (not re.fullmatch(r"[1-9][0-9]?", raw_span or "")
                    or attributes.get("rowspan", "1") != "1"):
                self.table.valid = False
                return
            column = 1 if not self.row else self.row[-1].column + self.row[-1].span
            span = int(raw_span)
            if column + span - 1 > MAX_COLS:
                self.table.valid = False
                return
            self.cell = Cell(column, span)
            self.row.append(self.cell)
        elif tag == "a" and self.cell is not None and attributes.get("href"):
            self.cell.links.append(attributes["href"])

    def handle_endtag(self, tag):
        if self.ignored:
            for position in range(len(self.ignored) - 1, -1, -1):
                if self.ignored[position] == tag:
                    del self.ignored[position:]
                    break
            return
        if tag == "table" and self.depth:
            self.depth -= 1
            if self.depth == 0:
                self.table.valid &= self.row is None and self.cell is None
                self.tables.append(self.table)
                self.table = self.row = self.cell = None
            return
        if self.depth != 1 or not self.table.valid:
            return
        if tag in {"td", "th"}:
            self.cell = None
        elif tag == "tr":
            if self.row is None or self.cell is not None:
                self.table.valid = False
                return
            self.table.rows.append(self.row)
            self.row = None

    def handle_data(self, data):
        if self.ignored or not data.strip():
            return
        if self.text is not None:
            self.text.append(data)
        if self.depth == 0:
            self.context.append(data[-900:])
        elif self.depth == 1 and self.cell is not None and self.table.valid:
            self.cell.parts.append(data)


def parse(raw, *, capture_text=False):
    if not 0 < len(raw) <= MAX_HTML_BYTES:
        raise Inconclusive("document_size_unsupported")
    parser = Tables(capture_text=capture_text)
    try:
        parser.feed(raw.decode("utf-8-sig"))
        parser.close()
    except UnicodeError:
        raise Inconclusive("document_encoding_unsupported") from None
    if parser.depth or parser.ignored:
        raise Inconclusive("document_markup_incomplete")
    return parser


def exhibit_url(raw, directory):
    choices = [table for table in parse(raw).tables if table.summary == "Document Format Files"]
    if len(choices) != 1 or not choices[0].valid:
        raise Inconclusive("exhibit_index_unusable")
    exhibits = [row[2] for row in choices[0].rows if len(row) >= 4 and row[3].text.upper() == "EX-99.1"]
    if not exhibits:
        raise Inconclusive("earnings_exhibit_missing")
    if len(exhibits) != 1 or len(exhibits[0].links) != 1:
        raise Inconclusive("earnings_exhibit_ambiguous")
    path_prefix = urlsplit(directory).path + "/"
    link = exhibits[0].links[0]
    if not link.startswith(path_prefix) or not sec_8k.HTML_DOCUMENT.fullmatch(link[len(path_prefix):]):
        raise Inconclusive("earnings_exhibit_link_unsupported")
    return sec.SEC_FILES + link


def within(cell, group):
    return group.column <= cell.column and cell.column + cell.span <= group.column + group.span


def quarter_column(rows, filing_date):
    headers = [(i, cell, match) for i, row in enumerate(rows[:MAX_HEADER_ROWS]) for cell in row
               if (match := DURATION.fullmatch(cell.text)) and match[1].lower() == "three"]
    if len(headers) != 1:
        raise Inconclusive("quarter_header_unconfirmed")
    row_index, span, match = headers[0]
    if row_index + 1 >= len(rows):
        raise Inconclusive("quarter_header_unconfirmed")
    candidates = []
    for cell in rows[row_index + 1]:
        if not cell.text or not within(cell, span):
            continue
        label = cell.text
        if match[2] and YEAR_LABEL.fullmatch(label):
            label = f"{match[2]} {label}"
        try:
            if not DATE_LABEL.fullmatch(label):
                raise ValueError
            end = datetime.strptime(label, "%B %d, %Y").date()
        except ValueError:
            raise Inconclusive("quarter_date_unconfirmed") from None
        if 0 <= (filing_date - end).days <= 90:
            candidates.append((end, cell, label))
    if len(candidates) != 1:
        raise Inconclusive("quarter_date_unconfirmed")
    return candidates[0]


def normalized_label(value):
    return re.sub(r"\s+\([0-9]{1,2}\)$", "", value.lower().rstrip(":"))


def line_items(rows, revenue_label):
    labels = [normalized_label(row[0].text) if row else "" for row in rows]
    revenue = []
    starts = [index for index, label in enumerate(labels) if label in {"net sales", "revenue"}]
    ends = [index for index, label in enumerate(labels) if label in {"cost of sales", "cost of revenue"}]
    if len(starts) == len(ends) == 1 and starts[0] < ends[0]:
        revenue = [index for index in range(starts[0] + 1, ends[0]) if labels[index] == revenue_label]
    eps = []
    sections = [index for index, value in enumerate(labels) if value == "earnings per share"]
    if len(sections) == 1:
        for index in range(sections[0] + 1, len(labels)):
            label = labels[index]
            if label == "diluted":
                eps.append(index)
            elif label not in {"basic", ""}:
                break
    return {"revenue": revenue, "diluted_eps": eps}


def cell_evidence(table, row_index, span, date_label, metric, scale):
    row = table.rows[row_index]
    grouped = [(index, cell, re.sub(r"(?<=[$(])\s+|\s+(?=\))", "", cell.text)) for index, cell in enumerate(row, 1)
               if within(cell, span) and cell.text]
    values = [(index, cell, text, NUMBER.fullmatch(text)) for index, cell, text in grouped if text != "$"]
    if len(values) != 1 or values[0][3] is None or len(grouped) > 2:
        raise Inconclusive("statement_value_unconfirmed")
    index, cell, text, number = values[0]
    if bool(number["open"]) != bool(number["close"]) or (number["open"] and "-" in text):
        raise Inconclusive("statement_value_unconfirmed")
    value = Decimal(text.replace("$", "").replace(",", "").replace("(", "-").replace(")", ""))
    return {"value": format(value, "f"), "unit": "USD" if metric == "revenue" else "USD/share",
            "scale": scale if metric == "revenue" else 1, "table": table.index, "row": row_index + 1,
            "cell": index, "column": cell.column, "row_label": row[0].text,
            "section_label": "Earnings per share" if metric == "diluted_eps" else None,
            "column_label": "Three Months Ended " + date_label}


def extract(raw, cik, filing_date):
    caption, revenue_label = LAYOUTS[cik]
    candidates = [(table, head) for table in parse(raw).tables if (head := caption.search(table.context))]
    if len(candidates) != 1 or not candidates[0][0].valid:
        raise Inconclusive("gaap_statement_unconfirmed")
    table, head = candidates[0]
    if table.has_caption:
        raise Inconclusive("statement_caption_unsupported")
    preface = table.context[max(0, head.start() - 180):head.start()]
    if NON_GAAP.search(preface):
        raise Inconclusive("gaap_statement_unconfirmed")
    if OTHER_CURRENCY.search(preface):
        raise Inconclusive("statement_currency_unconfirmed")
    for row in table.rows:
        if row and normalized_label(row[0].text) in {"net sales", "revenue"}:
            break
        if any(cell.text and not (DURATION.fullmatch(cell.text) or DATE_LABEL.fullmatch(cell.text)
                                 or YEAR_LABEL.fullmatch(cell.text)) for cell in row):
            raise Inconclusive("statement_header_unsupported")
    else:
        raise Inconclusive("statement_header_unsupported")
    end, span, label = quarter_column(table.rows, filing_date)
    statement_rows = []
    for row in table.rows:
        if row and normalized_label(row[0].text) in {
            "shares used in computing earnings per share", "weighted average shares outstanding",
        }:
            break
        statement_rows.append(row)
    if any(NON_GAAP.search(cell.text) for row in statement_rows for cell in row if cell.column == 1 or within(cell, span)):
        raise Inconclusive("statement_row_basis_unconfirmed")
    selected_text = [cell.text for row in statement_rows for cell in row if cell.column == 1 or within(cell, span)]
    if not any("$" in text for text in selected_text) or any(OTHER_CURRENCY.search(text) for text in selected_text):
        raise Inconclusive("statement_currency_unconfirmed")
    values = {}
    for metric, positions in line_items(table.rows, revenue_label).items():
        try:
            if len(positions) != 1:
                raise Inconclusive("statement_row_ambiguous" if positions else "statement_row_missing")
            values[metric] = cell_evidence(table, positions[0], span, label, metric, SCALES[head[2].lower()])
        except Inconclusive as error:
            values[metric] = {"reason": str(error)}
    return {"period_end": end, "table_label": head[1], "exhibit_sha256": sha256(raw).hexdigest(),
            "values": values}


def quarter_bounds(period_index, cik, end, filing_date):
    _, periods, incomplete, undated = period_index
    prior = max((value for value in periods.keys() | incomplete if value < end), default=None)
    if (prior is None or prior in incomplete or end in incomplete
            or not 77 <= (end - prior).days <= 105
            or any(filed is None or prior <= filed <= filing_date for filed in undated)):
        raise Inconclusive("quarter_bounds_unconfirmed")
    if any(filing.form in sec_fact_changes.TRANSITIONS for value in (prior, end) for filing in periods[value]):
        raise Inconclusive("transition_period")
    originals = [filing for filing in periods[prior] if filing.form in sec_fact_changes.ORIGINALS]
    current_originals = [filing for filing in periods[end] if filing.form in sec_fact_changes.ORIGINALS]
    if len(originals) != 1 or len(current_originals) > 1 or originals[0].filed > filing_date:
        raise Inconclusive("quarter_bounds_unconfirmed")
    return {"start": (prior + timedelta(days=1)).isoformat(), "end": end.isoformat(), "days": (end - prior).days,
            "type": "fiscal_quarter", "start_basis": originals[0].reference(cik)}


def amendment_parent(raw, row, originals):
    if parent := sec_8k.amended_filing(raw, row, originals):
        return parent
    if len(raw) > sec_8k.MAX_AMENDMENT_BYTES or not originals:
        return None
    try:
        text = " ".join(" ".join(parse(raw, capture_text=True).text).split())
        dates = {datetime.strptime(label.title(), "%B %d, %Y").date().isoformat()
                 for label in ORIGINAL_FILING.findall(text)}
    except ValueError:
        return None
    if len(dates) != 1:
        return None
    original_date = dates.pop()
    if original_date <= min(item["filing_date"] for item in originals):
        return None
    matches = [item for item in originals if item["filing_date"] == original_date
               and item["accepted_utc"] < row["accepted_utc"]]
    return matches[0] if len(matches) == 1 else None


async def check_amendments(edgar, client, sources, rows, requested):
    originals = [row for row in rows if row["form"] == "8-K"]
    earliest = min(row["accepted_utc"] for row in requested)
    amendments = [row for row in rows if row["is_amendment"] and row["accepted_utc"] >= earliest]
    if len(amendments) > sec_8k.MAX_AMENDMENT_LOOKUPS:
        raise Inconclusive("earnings_amendment_unresolved")
    requested_accessions = {row["accession"] for row in requested}
    for row in amendments:
        if not row["document_url"]:
            raise Inconclusive("earnings_amendment_unresolved")
        try:
            url = row["document_url"]
            raw = await sources.get(("amendment", url), lambda: edgar.get(client, url))
        except (sec.IssuerNotFound, sec.SourceUnavailable):
            raise Inconclusive("earnings_amendment_unresolved") from None
        parent = amendment_parent(raw, row, originals)
        if parent is None:
            raise Inconclusive("earnings_amendment_unresolved")
        if parent["accession"] in requested_accessions:
            raise Inconclusive("earnings_amendment_requires_review")


async def read_exhibit(edgar, client, cik, row):
    accession = row["accession"]
    directory = edgar_batch._directory(cik, accession)
    filing_url = f"{directory}/{accession}-index.htm"
    try:
        index = await edgar.get(client, filing_url)
        source = await asyncio.to_thread(exhibit_url, index, directory)
        raw = await edgar.get(client, source)
    except (sec.IssuerNotFound, sec.SourceUnavailable):
        raise Inconclusive("earnings_exhibit_unavailable") from None
    extracted = await asyncio.to_thread(extract, raw, cik, date.fromisoformat(row["filing_date"]))
    return {"accession": accession, "filing_url": filing_url, "exhibit_url": source, **extracted}


def compare_values(metric, previous, current):
    result = {"metric": metric, "status": "inconclusive", "reason": None,
              "previous": previous if "reason" not in previous else None,
              "current": current if "reason" not in current else None, "change": None}
    if "reason" in previous or "reason" in current:
        result["reason"] = previous.get("reason") or current["reason"]
    elif (previous["unit"], previous["scale"]) != (current["unit"], current["scale"]):
        result["reason"] = "statement_units_or_scale_mismatch"
    else:
        old, new = Decimal(previous["value"]), Decimal(current["value"])
        with localcontext() as context:
            context.prec = 40
            difference = new - old
            percent = (100 * difference / old).quantize(Decimal("0.0001")) if old > 0 else None
        result.update(status="comparable", change={"absolute": format(difference, "f"),
                      "percent": format(percent, "f") if percent is not None else None,
                      "unit": current["unit"], "scale": current["scale"]})
    return result


async def compare(edgar, sources, issuer, previous_accession, current_accession):
    if (not edgar_batch._accession(previous_accession) or not edgar_batch._accession(current_accession)
            or previous_accession == current_accession):
        raise ValueError("Send two distinct SEC accessions, previous then current.")
    result = {"receipt_version": 1, "basis": "original_as_furnished_gaap",
              "coverage": "recent_sec_submissions_and_original_earnings_exhibits", "issuer": None,
              "status": "inconclusive", "reason": None, "previous": {"accession": previous_accession},
              "current": {"accession": current_accession}, "comparisons": []}
    try:
        async with asyncio.timeout(22), httpx.AsyncClient(
            headers={"User-Agent": sec.USER_AGENT}, timeout=5, follow_redirects=False,
        ) as client:
            cik = await edgar.cik(client, issuer)
            result["issuer"] = {"cik": cik, "name": None}
            if cik not in LAYOUTS:
                raise Inconclusive("issuer_layout_unsupported")
            url = f"{sec.SEC_DATA}/submissions/CIK{cik}.json"
            payload = await sources.get(url, lambda: edgar.json(client, url))
            name, rows, unusable = sec_8k.indexed_reports(payload, cik)
            result.update(issuer={"cik": cik, "name": name}, submissions_url=url)
            if unusable != 0:
                raise Inconclusive("recent_filing_index_incomplete")
            indexed = {row["accession"]: row for row in rows}
            requested = [indexed.get(accession) for accession in (previous_accession, current_accession)]
            if any(row is None for row in requested):
                raise Inconclusive("accession_outside_recent_issuer_index")
            for row in requested:
                if row["is_amendment"]:
                    raise Inconclusive("earnings_amendment_requires_review")
                if row["items_status"] != "reported" or "2.02" not in row["item_codes"]:
                    raise Inconclusive("earnings_item_unconfirmed")
            if requested[0]["accepted_utc"] >= requested[1]["accepted_utc"]:
                raise Inconclusive("accessions_not_chronological")
            await check_amendments(edgar, client, sources, rows, requested)
            period_index = sec_fact_changes.indexed_periods(payload, cik)
            values = []
            for side, row in zip(("previous", "current"), requested):
                data = await sources.get((cik, row["accession"]), lambda: read_exhibit(edgar, client, cik, row))
                bounds = quarter_bounds(period_index, cik, data["period_end"], date.fromisoformat(row["filing_date"]))
                result[side] = {k: v for k, v in data.items() if k not in {"period_end", "values"}}
                result[side]["period"] = bounds
                values.append(data["values"])
            prior, current = (result[side]["period"] for side in ("previous", "current"))
            if prior["end"] >= current["start"]:
                raise Inconclusive("fiscal_quarters_overlap_or_out_of_order")
            if abs(prior["days"] - current["days"]) > 7:
                raise Inconclusive("quarter_duration_mismatch")
            result["comparisons"] = [compare_values(metric, values[0][metric], values[1][metric]) for metric in METRICS]
            count = sum(item["status"] == "comparable" for item in result["comparisons"])
            result["status"] = "comparable" if count == len(METRICS) else "partial" if count else "inconclusive"
            if not count:
                result["reason"] = "no_comparable_measures"
    except (Inconclusive, TimeoutError) as error:
        result["reason"] = "sec_lookup_timeout" if isinstance(error, TimeoutError) else str(error)
    return {**result, "observed_utc": datetime.now(timezone.utc).isoformat(timespec="seconds")}
