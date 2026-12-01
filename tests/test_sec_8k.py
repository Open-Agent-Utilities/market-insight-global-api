from copy import deepcopy
from unittest import IsolatedAsyncioTestCase, TestCase

from _shared_mirror import sec_8k as reports, sec_insiders as sec

CIK = "0001526520"
OTHER_CIK = "0001111111"
OLDER, ORIGINAL, EARLY, TIE, AMENDMENT, FOREIGN = [
    f"0001193125-26-{index:06d}" for index in range(1, 7)
]


def payload(cik=CIK):
    return {"cik": int(cik), "name": "Example Issuer", "filings": {"recent": {
        "form": ["8-K/A", "8-K", "8-K", "8-K", "4", "8-K"],
        "accessionNumber": [AMENDMENT, TIE, ORIGINAL, EARLY, "0001111111-26-123455", OLDER],
        "filingDate": ["2026-11-05", "2026-11-03", "2026-11-02", "2026-11-03", "", "2026-10-01"],
        "acceptanceDateTime": ["2026-11-05T11:00:00Z", "2026-11-03T11:01:00+00:00",
                               "2026-11-02T11:00:00Z", "2026-11-03T12:01:00+01:00",
                               "", "2026-10-01T11:00:00Z"],
        "items": ["9.01", "oops", "2.01, 9.01, 2.01", "", "bad", "8.01"],
        "primaryDocument": ["filing-8ka.htm", "filing-4.htm", "filing-2.htm",
                            "filing-3.htm", "", "filing-1.htm"],
    }}}


def amendment_note(date="November 2, 2026"):
    return ('<html><ix:nonNumeric name="dei:AmendmentDescription">'
            'This amendment amends the Current Report on Form 8-K filed by the issuer on '
            + date + ' (the &ldquo;Original Report&rdquo;).'
            '</ix:nonNumeric></html>').encode()


class MockEdgar:
    def __init__(self, data=None, note=None):
        self.data = payload() if data is None else data
        self.note = amendment_note() if note is None else note
        self.document_reads = []

    async def cik(self, client, issuer):
        return OTHER_CIK if issuer == "OTHER" else CIK

    async def json(self, client, url):
        if OTHER_CIK in url:
            return {"cik": int(OTHER_CIK), "name": "Another Issuer", "filings": {"recent": {
                "form": ["8-K"], "accessionNumber": [FOREIGN], "filingDate": ["2026-11-05"],
                "acceptanceDateTime": ["2026-11-05T11:00:00Z"],
            }}}
        return self.data

    async def get(self, client, url):
        self.document_reads.append(url)
        if isinstance(self.note, Exception):
            raise self.note
        return self.note


class IndexedReportsTests(TestCase):
    def test_orders_ties_and_preserves_optional_items(self):
        name, rows, incomplete = reports.indexed_reports(payload(), CIK)
        self.assertEqual(name, "Example Issuer")
        self.assertEqual(incomplete, 0)
        self.assertEqual([row["accession"] for row in rows], [OLDER, ORIGINAL, EARLY, TIE, AMENDMENT])
        self.assertEqual(rows[1]["item_codes"], ["2.01", "9.01"])
        self.assertEqual([row["items_status"] for row in rows[2:4]], ["missing", "unparseable"])
        self.assertEqual(rows[2]["accepted_utc"], rows[3]["accepted_utc"])
        self.assertEqual(rows[1]["filing_url"],
                         f"https://www.sec.gov/Archives/edgar/data/{int(CIK)}/000119312526000002/{ORIGINAL}-index.html")
        self.assertTrue(rows[-1]["is_amendment"])
        self.assertEqual(rows[-1]["amendment_linkage"], "unknown")

    def test_duplicates_and_conflicting_optional_items(self):
        data = payload()
        recent = data["filings"]["recent"]
        for column in recent.values():
            column.append(column[2])
        _, rows, incomplete = reports.indexed_reports(data, CIK)
        self.assertEqual((len(rows), incomplete), (5, 0))
        recent["items"][-1] = "3.01"
        _, rows, incomplete = reports.indexed_reports(data, CIK)
        self.assertEqual((len(rows), incomplete), (5, 0))
        self.assertEqual(rows[1]["items_status"], "conflicting")
        recent["acceptanceDateTime"][-1] = "2026-11-02T13:00:00Z"
        self.assertEqual(reports.indexed_reports(data, CIK)[2], 1)

    def test_optional_columns_and_unsafe_document(self):
        data = payload()
        recent = data["filings"]["recent"]
        recent["items"].pop()
        recent["primaryDocument"][0] = "../other.htm"
        _, rows, incomplete = reports.indexed_reports(data, CIK)
        self.assertEqual(incomplete, 0)
        self.assertTrue(all(row["items_status"] == "missing" for row in rows))
        self.assertIsNone(rows[-1]["document_url"])
        del recent["primaryDocument"]
        self.assertEqual(reports.indexed_reports(data, CIK)[2], 0)

    def test_only_unique_explicit_original_date_links(self):
        _, rows, _ = reports.indexed_reports(payload(), CIK)
        original = rows[1]
        originals = rows[:-1]
        amend = rows[-1]
        self.assertEqual(reports.amended_filing(amendment_note(), amend, originals), original)
        self.assertIsNone(reports.amended_filing(b"<p>See earlier 8-K on November 2, 2026.</p>", amend, originals))
        self.assertIsNone(reports.amended_filing(amendment_note(), amend, [*originals, {**original, "accession": FOREIGN}]))
        self.assertIsNone(reports.amended_filing(amendment_note(), amend, originals[1:]))
        self.assertIsNone(reports.amended_filing(amendment_note("November 31, 2026"), amend, originals))


class UpdateTests(IsolatedAsyncioTestCase):
    async def test_initialization_replay_and_foreign_cursor(self):
        edgar = MockEdgar()
        seed = await reports.updates(edgar, "TRIP", None, 2)
        self.assertEqual((seed["status"], seed["next_cursor"], seed["filings"]), ("initialized", AMENDMENT, []))
        self.assertEqual(seed["issuer"]["cik"], CIK)
        page = await reports.updates(edgar, "TRIP", OLDER, 2)
        replay = await reports.updates(edgar, "TRIP", OLDER, 2)
        self.assertEqual(page["filings"], replay["filings"])
        self.assertEqual([x["accession"] for x in page["filings"]], [ORIGINAL, EARLY])
        self.assertTrue(page["has_more"])
        final = await reports.updates(edgar, "TRIP", page["next_cursor"], 2)
        self.assertEqual([x["accession"] for x in final["filings"]], [TIE, AMENDMENT])
        self.assertFalse(final["has_more"])
        self.assertEqual(final["filings"][-1]["amended_accession"], ORIGINAL)
        self.assertTrue(final["filings"][-1]["amendment_source_url"].endswith("/filing-8ka.htm"))
        empty = await reports.updates(edgar, "TRIP", final["next_cursor"], 2)
        self.assertEqual((empty["filings"], empty["next_cursor"]), ([], AMENDMENT))
        foreign = await reports.updates(edgar, "OTHER", EARLY, 2)
        self.assertEqual(foreign["issuer"]["cik"], OTHER_CIK)
        self.assertEqual(foreign["status"], "cursor_outside_coverage")
        self.assertNotIn("next_cursor", foreign)

    async def test_incomplete_index_holds_cursor_and_skips_enrichment(self):
        data = payload()
        data["filings"]["recent"]["acceptanceDateTime"][0] = "unknown"
        edgar = MockEdgar(data)
        partial = await reports.updates(edgar, "TRIP", ORIGINAL, 25)
        self.assertEqual((partial["status"], partial["next_cursor"], partial["unusable_index_rows"]),
                         ("index_incomplete", ORIGINAL, 1))
        self.assertEqual(edgar.document_reads, [])
        data = deepcopy(data)
        data["filings"]["recent"]["acceptanceDateTime"].pop()
        partial = await reports.updates(MockEdgar(data), "TRIP", ORIGINAL, 25)
        self.assertEqual((partial["status"], partial["next_cursor"]), ("index_incomplete", ORIGINAL))
        self.assertIsNone(partial["unusable_index_rows"])

    async def test_amendment_outage_does_not_skip_the_filing(self):
        edgar = MockEdgar(note=sec.SourceUnavailable())
        data = await reports.updates(edgar, "TRIP", TIE, 25)
        self.assertEqual(data["next_cursor"], AMENDMENT)
        row = data["filings"][0]
        self.assertEqual(row["amendment_linkage"], "unknown")
        self.assertNotIn("amended_accession", row)
        self.assertEqual(len(edgar.document_reads), 1)
