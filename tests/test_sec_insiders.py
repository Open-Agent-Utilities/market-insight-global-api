from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock

from _shared_mirror import sec_insiders as sec


FIXTURE = b"""<ownershipDocument><documentType>4/A</documentType>
<periodOfReport>2026-01-03</periodOfReport><dateOfOriginalSubmission>2026-01-04</dateOfOriginalSubmission>
<issuer><issuerCik>320193</issuerCik></issuer><reportingOwner><reportingOwnerId><rptOwnerName>Example owner</rptOwnerName>
</reportingOwnerId></reportingOwner><derivativeTable><derivativeTransaction><securityTitle><value>Option</value></securityTitle>
<transactionCoding><transactionCode>M</transactionCode></transactionCoding>
<underlyingSecurity><underlyingSecurityShares><value>1000.0000</value></underlyingSecurityShares></underlyingSecurity>
</derivativeTransaction></derivativeTable></ownershipDocument>"""
ISSUER = {"cik": "0000320193", "name": "Example Issuer", "filings": {"recent": {
    "form": ["8-K", "4", "4/A"], "accessionNumber": ["8K", "0000000001-26-000002", "0000000001-26-000003"],
    "filingDate": ["2026-01-09", "2026-01-04", "2026-01-06"],
    "primaryDocument": ["example.htm", "xslF345X06/form.xml", "xslF345X06/form.xml"],
}}}


class FormTests(TestCase):
    def test_amendment_derivative_and_source_url(self):
        _, items, truncated = sec._get_filings(ISSUER, "0000320193", 1)
        self.assertTrue(truncated)
        self.assertTrue(items[0]["is_amendment"])
        self.assertTrue(items[0]["xml_url"].endswith("/000000000126000003/form.xml"))
        parsed = sec.xml_filing(FIXTURE, "0000320193", "4/A")
        self.assertEqual(parsed["original_submission_date"], "2026-01-04")
        self.assertEqual(parsed["transactions"][0]["underlying_shares"], "1000.0000")
        self.assertEqual(parsed["transactions"][0]["code"], "M")
        with self.assertRaises(ValueError):
            sec.xml_filing(FIXTURE, "0009999999", "4/A")
        with self.assertRaises(ValueError):
            sec.xml_filing(b'<!DOCTYPE test SYSTEM "example.xml">'+FIXTURE, "0000320193", "4/A")

    def test_issuer_validation(self):
        self.assertEqual(sec.issuer_value("brk.b"), "BRK-B")
        self.assertEqual(sec.issuer_value("320193"), "0000320193")
        with self.assertRaises(ValueError):
            sec.issuer_value("https://sec.gov")


class SourceTests(IsolatedAsyncioTestCase):
    async def test_unavailable_document_is_partial(self):
        upstream = sec.Edgardata()
        upstream.json = AsyncMock(return_value=ISSUER)
        upstream.get = AsyncMock(side_effect=sec.SourceUnavailable)
        report = await upstream.lookup("0000320193", 2)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["filings"][0]["status"], "source_unavailable")
        self.assertTrue(report["filings"][0]["is_amendment"])

    async def test_unavailable_issuer_is_not_empty(self):
        upstream = sec.Edgardata()
        upstream.json = AsyncMock(side_effect=sec.SourceUnavailable)
        with self.assertRaises(sec.SourceUnavailable):
            await upstream.lookup("0000320193", 1)
