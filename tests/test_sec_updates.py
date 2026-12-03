from unittest import IsolatedAsyncioTestCase

from _shared_mirror import edgar_batch, sec_8k, sec_insiders as sec, sec_updates
from test_sec_8k import AMENDMENT, CIK, FOREIGN, MockEdgar, OLDER, ORIGINAL, TIE, payload


FORM4 = ["0001111111-26-123455", "0001111111-26-123456", "0001111111-26-123457"]
COMMON = {"issuer", "source_url", "coverage", "observed_utc"}


def both_forms():
    data = payload()
    recent = data["filings"]["recent"]
    recent["filingDate"][4] = "2026-11-01"
    recent["acceptanceDateTime"][4] = "2026-11-01T10:00:00Z"
    recent["primaryDocument"][4] = "form4.xml"
    for index in (1, 2):
        filing = f"2026-11-0{index + 1}"
        entries = {"form": "4/A" if index == 2 else "4", "accessionNumber": FORM4[index],
                   "filingDate": filing, "acceptanceDateTime": f"{filing}T10:00:00Z",
                   "items": "", "primaryDocument": "form4.xml"}
        for field, value in entries.items():
            recent[field].append(value)
    recent["reportDate"] = [""] * len(recent["form"])
    return data


class CountingEdgar(MockEdgar):
    def __init__(self, data=None, note=None):
        super().__init__(both_forms() if data is None else data, note)
        self.index_reads = []
        self.resolutions = []

    async def cik(self, client, issuer):
        self.resolutions.append(issuer)
        return await super().cik(client, issuer)

    async def json(self, client, url):
        self.index_reads.append(url)
        if isinstance(self.data, Exception):
            raise self.data
        return await super().json(client, url)


def poll(edgar, form4_cursor=FORM4[0], form8k_cursor=OLDER, form4_limit=1, form8k_limit=2):
    return sec_updates.updates(edgar, "TRIP", form4_cursor=form4_cursor, form8k_cursor=form8k_cursor,
                               form4_limit=form4_limit, form8k_limit=form8k_limit)


class CombinedUpdatesTests(IsolatedAsyncioTestCase):
    async def test_one_index_and_standalone_parity(self):
        reader = CountingEdgar()
        result = await poll(reader, form8k_limit=25)
        self.assertEqual(reader.resolutions, ["TRIP"])
        self.assertEqual(reader.index_reads, [f"{sec.SEC_DATA}/submissions/CIK{CIK}.json"])
        self.assertEqual(len(reader.document_reads), 1)
        self.assertEqual(result["form8k"]["filings"][-1]["accession"], AMENDMENT)
        self.assertEqual(result["form8k"]["filings"][-1]["amended_accession"], ORIGINAL)
        standalone4 = await edgar_batch.updates(CountingEdgar(), "TRIP", FORM4[0], 1)
        standalone8 = await sec_8k.updates(CountingEdgar(), "TRIP", OLDER, 25)
        for key, standalone in [("form4", standalone4), ("form8k", standalone8)]:
            self.assertEqual(result[key], {k: v for k, v in standalone.items() if k not in COMMON})
            self.assertEqual(result["issuer"], standalone["issuer"])
            self.assertEqual(result["source_url"], standalone["source_url"])

    async def test_initialization_and_independent_resume(self):
        reader = CountingEdgar()
        seed = await poll(reader, None, None)
        self.assertEqual([seed[k]["status"] for k in ("form4", "form8k")], ["initialized"] * 2)
        self.assertEqual([seed[k]["next_cursor"] for k in ("form4", "form8k")], [FORM4[-1], AMENDMENT])
        first = await poll(reader)
        second = await poll(reader, first["form4"]["next_cursor"], first["form8k"]["next_cursor"], 1, 1)
        self.assertEqual(second["form4"]["filings"][0]["accession"], FORM4[2])
        self.assertTrue(second["form4"]["filings"][0]["is_amendment"])
        self.assertEqual(second["form8k"]["next_cursor"], TIE)
        done = await poll(reader, second["form4"]["next_cursor"], second["form8k"]["next_cursor"])
        self.assertEqual(done["form4"]["status"], "no_later_indexed_filings")
        self.assertEqual(done["form4"]["next_cursor"], FORM4[2])
        self.assertEqual(done["form8k"]["next_cursor"], AMENDMENT)
        repeat = await poll(reader)
        self.assertEqual((repeat["form4"], repeat["form8k"]), (first["form4"], first["form8k"]))

    async def test_wrong_form_and_stale_cursors_are_isolated(self):
        first = await poll(CountingEdgar(), OLDER, OLDER)
        self.assertEqual(first["form4"]["status"], "cursor_outside_coverage")
        self.assertIsNone(first["form4"]["next_cursor"])
        self.assertEqual(first["form8k"]["status"], "updates")
        second = await poll(CountingEdgar(), FORM4[0], FOREIGN)
        self.assertEqual(second["form8k"]["status"], "cursor_outside_coverage")
        self.assertNotIn("next_cursor", second["form8k"])
        self.assertEqual(second["form4"]["status"], "updates")

    async def test_incomplete_stream_holds_cursor_and_sibling_advances(self):
        data = both_forms()
        del data["filings"]["recent"]["reportDate"]
        first = await poll(CountingEdgar(data))
        self.assertEqual(first["form4"], {
            "status": "index_incomplete", "next_cursor": FORM4[0], "filings": [],
            "has_more": None, "unusable_index_rows": None,
        })
        self.assertEqual(first["form8k"]["status"], "updates")
        data = both_forms()
        data["filings"]["recent"]["acceptanceDateTime"][0] = "unparseable"
        second = await poll(CountingEdgar(data))
        self.assertEqual(second["form8k"]["status"], "index_incomplete")
        self.assertEqual(second["form8k"]["next_cursor"], OLDER)
        self.assertEqual(second["form4"]["next_cursor"], FORM4[1])

    async def test_outage_and_wrong_issuer_index_are_shared_errors(self):
        for reader in (CountingEdgar(sec.SourceUnavailable()), CountingEdgar(payload("1234"))):
            with self.assertRaises(sec.SourceUnavailable):
                await poll(reader)
            self.assertEqual(len(reader.index_reads), 1)
            self.assertEqual(reader.document_reads, [])

    async def test_empty_stateless_checkpoints_retain_first_filings(self):
        empty = both_forms()
        recent = empty["filings"]["recent"]
        for key in recent:
            recent[key] = []
        seed = await poll(CountingEdgar(empty), None, None)
        form4 = seed["form4"]
        form8k = seed["form8k"]
        for page in (form4, form8k):
            self.assertEqual(page["status"], "no_recent_filings")
            self.assertEqual(page["next_cursor"], edgar_batch.EMPTY_CURSOR)
        resumed = await poll(CountingEdgar(), form4["next_cursor"], form8k["next_cursor"], 1, 1)
        self.assertEqual(resumed["form4"]["filings"][0]["accession"], FORM4[0])
        self.assertEqual(resumed["form8k"]["filings"][0]["accession"], OLDER)
        standalone4 = await edgar_batch.updates(CountingEdgar(), "TRIP", edgar_batch.EMPTY_CURSOR, 1)
        standalone8 = await sec_8k.updates(CountingEdgar(), "TRIP", edgar_batch.EMPTY_CURSOR, 1)
        self.assertEqual(standalone4["filings"], resumed["form4"]["filings"])
        self.assertEqual(standalone8["filings"], resumed["form8k"]["filings"])
