"""Exact periods, filings, currency, and ambiguity in SEC fact comparisons."""
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from _shared_mirror import sec_fact_changes as facts, sec_insiders as sec


CIK = "0000104169"
CONCEPT = "NetIncomeLoss"
ENDS = (
    "2024-01-31", "2024-04-30", "2024-07-31", "2024-10-31", "2025-01-31",
    "2025-04-30", "2025-07-31", "2025-10-31", "2026-01-31", "2026-04-30",
)
ACCESSIONS = [f"0000104169-{end[2:4]}-{position + 1:06}" for position, end in enumerate(ENDS)]
ANCHOR = date.fromisoformat(ENDS[6])
AMENDMENT = "0000104169-25-009999"
INDEX = f"{sec.SEC_DATA}/submissions/CIK{CIK}.json"
CONCEPT_URL = f"{sec.SEC_DATA}/api/xbrl/companyconcept/CIK{CIK}/us-gaap/{CONCEPT}.json"


def issuer_index():
    recent = {"form": [], "reportDate": [], "filingDate": [], "accessionNumber": [], "acceptanceDateTime": []}
    data = {"cik": int(CIK), "name": "Fixture issuer", "filings": {"recent": recent}}
    for index, end in enumerate(ENDS):
        add_filing(data, "10-K" if index % 4 == 0 else "10-Q", end, end, ACCESSIONS[index])
    return data


def add_filing(index, form, end, filed, accession, accepted=None):
    columns = index["filings"]["recent"]
    for field, value in zip(columns, (form, end, filed, accession, accepted or filed + "T12:00:00Z")):
        columns[field].append(value)


def item(position, value, *, overrides=None):
    next_day = (date.fromisoformat(ENDS[position - 1]).toordinal() + 1)
    return {
        "start": date.fromordinal(next_day).isoformat(), "end": ENDS[position], "accn": ACCESSIONS[position],
        "val": value, "form": "10-K" if position % 4 == 0 else "10-Q", "filed": ENDS[position],
        "fy": 2024 + (position + 3) // 4, "fp": "FY" if position % 4 == 0 else f"Q{position % 4}",
        **(overrides or {}),
    }


def company_concept():
    return {"cik": int(CIK), "taxonomy": "us-gaap", "tag": CONCEPT, "units": {"USD": [
        item(2, 60), item(5, 80), item(6, 100),
        item(6, 180, overrides={"start": "2025-02-01"}),  # Same end, year to date.
        item(2, 220, overrides={"accn": ACCESSIONS[6], "fy": 2026, "filed": ENDS[6]}),
    ]}}


class FixtureEDGAR:
    def __init__(self):
        self.index = issuer_index()
        self.concept = company_concept()
        self.calls = []

    async def cik(self, _client, issuer):
        self.calls.append(issuer)
        return CIK

    async def json(self, _client, url):
        self.calls.append(url)
        assert url == INDEX
        return self.index

    async def get(self, _client, url):
        self.calls.append(url)
        assert url == CONCEPT_URL
        if isinstance(self.concept, Exception):
            raise self.concept
        return json.dumps(self.concept).encode()


class FactChangesTests(IsolatedAsyncioTestCase):
    async def compare(self, upstream, *, end=ANCHOR, mode="qoq", unit="USD", sources=None):
        return await facts.compare(upstream, sources or facts.Sources(), "WMT", concept=CONCEPT,
                                   comparison=mode, period_end=end, unit=unit)

    async def test_exact_fiscal_periods_values_and_both_original_links(self):
        for mode, value, index, change in (
            ("qoq", "80", 5, "20"), ("yoy", "60", 2, "40"),
        ):
            result = await self.compare(FixtureEDGAR(), mode=mode)
            self.assertEqual(result["status"], "comparable", result)
            self.assertEqual(result["current"]["fiscal_year"], 2026)  # Calendar end is in 2025.
            self.assertEqual(result["current"]["fiscal_quarter"], 2)
            self.assertEqual(result["current"]["period_start"], "2025-05-01")
            self.assertEqual(result["current"]["latest"]["amount"], "100")
            self.assertEqual(result["previous"]["latest"]["amount"], value)
            self.assertEqual(result["change"]["amount"], change)
            for side, accession in (("current", ACCESSIONS[6]), ("previous", ACCESSIONS[index])):
                self.assertEqual(result[side]["latest"]["filing_url"],
                                 f"https://www.sec.gov/Archives/edgar/data/{int(CIK)}/{accession.replace('-', '')}/{accession}-index.html")
                self.assertEqual(result[side]["original"], result[side]["latest"])

    async def test_only_same_period_amendment_can_replace_direct_fact(self):
        upstream = FixtureEDGAR()
        filed = "2025-08-03"
        add_filing(upstream.index, "10-Q/A", ENDS[6], filed, AMENDMENT)
        revised = item(6, 130, overrides={"accn": AMENDMENT, "form": "10-Q/A", "filed": filed})
        upstream.concept["units"]["USD"].append(revised)
        omitted = "0000104169-25-009998"
        add_filing(upstream.index, "10-Q/A", ENDS[6], "2025-08-05", omitted)
        result = await self.compare(upstream)
        self.assertEqual(result["current"]["original"]["amount"], "100")
        self.assertEqual(result["current"]["latest"]["amount"], "130")
        self.assertEqual(result["current"]["latest"]["accession"], AMENDMENT)
        self.assertEqual([filing["accession"] for filing in result["current"]["amendments_without_fact"]], [omitted])
        self.assertIn(omitted, result["current"]["amendments_without_fact"][0]["filing_url"])
        self.assertEqual(result["change"]["amount"], "50")
        revised["fp"] = "Q3"
        conflict = await self.compare(upstream)
        self.assertEqual(conflict["reasons"], ["current_amendment_fiscal_focus_mismatch"])
        self.assertIsNone(conflict["change"])

    async def test_latest_reporting_end_and_no_ytd_or_annual_derivation(self):
        upstream = FixtureEDGAR()
        upstream.concept["units"]["USD"].append(item(8, 320, overrides={"start": "2025-02-01"}))
        result = await self.compare(upstream, end=date.fromisoformat(ENDS[8]))
        self.assertEqual(result["current"]["period_end"], ENDS[8])
        self.assertIn("current_direct_quarter_fact_unavailable", result["reasons"])
        self.assertIsNone(result["change"])
        latest = await self.compare(upstream, end=None)
        self.assertEqual(latest["anchor_period_end"], ENDS[-1])
        self.assertEqual(latest["status"], "inconclusive")
        upstream.concept["units"]["USD"].extend([item(8, 111), item(9, 123)])
        direct = await self.compare(upstream, end=None)
        self.assertEqual(direct["status"], "comparable")
        self.assertEqual(direct["previous"]["fiscal_quarter"], 4)
        self.assertEqual(direct["current"]["fiscal_year"], 2027)
        self.assertEqual(direct["change"]["amount"], "12")

    async def test_unit_tag_and_filing_conflicts_never_fall_back(self):
        upstream = FixtureEDGAR()
        upstream.concept["units"]["EUR"] = [item(5, 74), item(6, 90)]
        self.assertEqual((await self.compare(upstream, unit="CAD"))["reasons"], ["unit_unavailable"])
        result = await self.compare(upstream, unit="EUR")
        self.assertEqual(result["change"]["amount"], "16")
        upstream.concept["units"]["EUR"].pop(0)
        missing = await self.compare(upstream, unit="EUR")
        self.assertEqual(missing["reasons"], ["previous_direct_quarter_fact_unavailable"])
        self.assertIsNone(missing["change"])
        upstream.concept["units"]["USD"].append(item(6, 101))
        self.assertEqual((await self.compare(upstream))["reasons"], ["current_conflicting_exact_facts"])
        upstream.concept["units"]["USD"].pop()
        upstream.concept["units"]["USD"].append(item(6, 100, overrides={"filed": "2025-08-01"}))
        self.assertEqual((await self.compare(upstream))["reasons"], ["current_fact_filing_context_mismatch"])
        upstream.concept["tag"] = "Revenues"
        with self.assertRaises(sec.SourceUnavailable):
            await self.compare(upstream)
        upstream.concept = sec.IssuerNotFound()
        self.assertEqual((await self.compare(upstream))["reasons"], ["concept_unavailable"])

    async def test_transitions_missing_periods_and_fiscal_label_mismatch(self):
        upstream = FixtureEDGAR()
        result = await self.compare(upstream, end=date(2025, 7, 30))
        self.assertEqual(result["reasons"], ["current_period_not_indexed"])
        self.assertEqual(upstream.calls, ["WMT", INDEX])
        upstream.concept["units"]["USD"][2]["fp"] = "Q3"
        result = await self.compare(upstream, mode="yoy")
        self.assertEqual(result["reasons"], ["fiscal_focus_not_comparable"])
        upstream.index["filings"]["recent"]["form"][5] = "10-QT"
        self.assertEqual((await self.compare(upstream))["reasons"], ["transition_period"])
        upstream.index["filings"]["recent"]["form"][5] = "8-K"
        self.assertEqual((await self.compare(upstream))["reasons"], ["nonconsecutive_quarter_boundaries"])

    async def test_source_cache_reused_without_reducing_quarter_coverage(self):
        upstream = FixtureEDGAR()
        sources = facts.Sources()
        with patch.object(facts, "monotonic", return_value=100):
            await self.compare(upstream, sources=sources)
            await self.compare(upstream, mode="yoy", sources=sources)
            self.assertEqual(upstream.calls.count(INDEX), 1)
            self.assertEqual(upstream.calls.count(CONCEPT_URL), 1)
        with patch.object(facts, "monotonic", return_value=401):
            await self.compare(upstream, sources=sources)
            self.assertEqual(upstream.calls.count(INDEX), 2)
            self.assertEqual(upstream.calls.count(CONCEPT_URL), 2)

    async def test_incomplete_index_only_blocks_a_potentially_affected_window(self):
        upstream = FixtureEDGAR()
        add_filing(upstream.index, "10-Q", "", "2003-05-01", "0000104169-03-000001")
        add_filing(upstream.index, "10-K", "2003-06-30", "2003-07-31", "damaged")
        self.assertEqual((await self.compare(upstream))["status"], "comparable")
        add_filing(upstream.index, "10-Q/A", ENDS[6], "2025-08-03", "damaged")
        self.assertEqual((await self.compare(upstream))["reasons"], ["period_index_incomplete"])
        upstream.index = issuer_index()
        add_filing(upstream.index, "10-Q/A", "", "2025-08-03", AMENDMENT)
        self.assertEqual((await self.compare(upstream))["reasons"], ["period_index_incomplete"])

    def test_published_sdk_schema_agrees_with_runtime_input(self):
        manifest = Path(__file__).resolve().parents[1] / "sdks/mig_data/mcp_manifest.json"
        tools = json.loads(manifest.read_bytes())["tools"]
        tool = next(item for item in tools if item["name"] == "mig_financials_diff")
        self.assertIn("issuer", tool["inputSchema"]["properties"])

    def test_numeric_and_date_edges(self):
        for value in ("2025-02-30", "2025-6-28", "20250701"):
            with self.assertRaises(ValueError):
                facts.period_end_value(value)
        change = facts._change((Decimal("100.01"), 2026, 2), (Decimal("-1.25"), 2026, 1), "qoq")
        self.assertEqual(change, {"amount": "101.26", "direction": "increased", "percent": None,
                                  "percent_reason": "nonpositive_prior"})
        for value in (True, Decimal("NaN"), Decimal("1.2345678901234"), 10 ** 30):
            with self.assertRaises(facts.Inconclusive):
                facts._money(value)
