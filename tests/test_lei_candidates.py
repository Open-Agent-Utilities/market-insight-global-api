import json
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

import httpx

from _shared_mirror import lei_candidates as candidates


BELGIUM = "967600DJA1Q8K13MZ845"
WASHINGTON = "INR2EJN1ERAN0W5ZP974"
INDIA_BRANCH = "8945006U6W5TYUM16C74"
APPLE = "HWUPKR0MPOU8FGXBT394"


def record(lei, name, jurisdiction="US-WA", status="ISSUED", city=None):
    return {"id": lei, "type": "lei-records", "attributes": {
        "lei": lei,
        "entity": {"legalName": {"name": name}, "jurisdiction": jurisdiction,
                   "legalAddress": {"city": city}},
        "registration": {"status": status},
    }}


def payload(rows, total=None):
    return {"data": rows, "meta": {"pagination": {
        "currentPage": 1, "total": len(rows) if total is None else total,
    }}}


class CandidateTests(TestCase):
    def test_exact_name_first_then_stable_order_with_duplicate_and_lapsed_record(self):
        belgium = record(BELGIUM, "Microsoft", "BE", "LAPSED", "Zaventem")
        washington = record(WASHINGTON, "MICROSOFT CORPORATION")
        india = record(INDIA_BRANCH, "Microsoft India Corporation")
        unrelated = record(APPLE, "Apple Inc.", "US-CA")
        results = candidates._extract(payload([india, unrelated, washington, belgium, washington]), "microsoft", None)
        ranked = results["candidates"]
        self.assertEqual([r["lei"] for r in ranked], [BELGIUM, WASHINGTON, INDIA_BRANCH])
        self.assertEqual(ranked[0]["name_match"], "normalized_exact")
        self.assertEqual(ranked[1]["name_match"], "contains_name_phrase")
        self.assertEqual(ranked[0]["registration_status"], "LAPSED")
        self.assertEqual(ranked[0]["city"], "Zaventem")
        self.assertIsNone(ranked[1]["city"])
        self.assertEqual(ranked[0]["source_url"], candidates.SOURCE + BELGIUM)
        self.assertNotIn("entity_status", ranked[0])

    def test_exact_jurisdiction_even_when_provider_expands_country(self):
        rows = [record(WASHINGTON, "Microsoft Corporation", "US-WA"),
                record(INDIA_BRANCH, "Microsoft India Corporation", "US")]
        result = candidates._extract(payload(rows), "Microsoft", "US")
        self.assertEqual([r["lei"] for r in result["candidates"]], [INDIA_BRANCH])
        self.assertEqual(candidates._extract(payload(rows), "Microsoft", "GB")["status"], "no_match")

    def test_accent_and_punctuation_normalization_without_losing_source_name(self):
        rows = [record(APPLE, "Élan, Incorporated.", "US-CA")]
        result = candidates._extract(payload(rows), "ÉLAN Incorporated", None)
        self.assertEqual(result["candidates"][0]["legal_name"], "Élan, Incorporated.")
        self.assertEqual(result["candidates"][0]["name_match"], "normalized_exact")
        self.assertEqual(candidates.query_name("  Élan    Group "), "Élan Group")
        for value in ("...", " A ", "Ab\x00"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                candidates.query_name(value)

    def test_reports_caps_for_source_window_and_candidate_count(self):
        with patch.object(candidates, "PAGE_SIZE", 2):
            rows = [record(WASHINGTON, "Microsoft Corporation"), record(INDIA_BRANCH, "Microsoft India Corporation")]
            result = candidates._extract(payload(rows, total=9), "Microsoft", None)
            self.assertEqual(result["coverage"], {"provider_matches": 9, "records_examined": 2, "truncated": True})
            missed = candidates._extract(payload(rows, total=9), "Apple", None)
            self.assertEqual(missed["status"], "no_match")
            self.assertTrue(missed["coverage"]["truncated"])
        with patch.object(candidates, "MAX_CANDIDATES", 1):
            result = candidates._extract(payload(rows), "Microsoft", None)
            self.assertEqual(len(result["candidates"]), 1)
            self.assertTrue(result["coverage"]["truncated"])

    def test_rejects_bad_pagination_and_conflicting_duplicate(self):
        first = record(WASHINGTON, "Microsoft Corporation")
        with self.assertRaises(ValueError):
            candidates._extract(payload([first], total=9), "Microsoft", None)
        duplicate = record(WASHINGTON, "Microsoft Corporation", status="LAPSED")
        with self.assertRaises(ValueError):
            candidates._extract(payload([first, duplicate]), "Microsoft", None)


class ProviderTests(IsolatedAsyncioTestCase):
    async def check_response(self, handler, jurisdiction="US-CA"):
        client = httpx.AsyncClient
        with patch.object(httpx, "AsyncClient", side_effect=lambda **kwargs: client(
            transport=httpx.MockTransport(handler), **kwargs,
        )):
            return await candidates.search("Apple, Inc.", jurisdiction)

    async def test_one_candidate_is_unconfirmed_and_uses_legal_jurisdiction_filter(self):
        def handler(request):
            self.assertEqual(str(request.url.copy_with(query=None)), candidates.SEARCH_URL)
            self.assertEqual(dict(request.url.params), {"filter[entity.legalName]": "Apple Inc.",
                "filter[entity.jurisdiction]": "US-CA", "page[number]": "1", "page[size]": "20"})
            return httpx.Response(200, json=payload([record(APPLE, "Apple Inc.", "US-CA")]))

        result = await self.check_response(handler)
        self.assertEqual(result["status"], "candidates_found")
        self.assertTrue(result["selection_required"])
        self.assertNotIn("lei", result)
        self.assertNotIn("selected_lei", result)
        self.assertFalse(result["coverage"]["truncated"])
        self.assertEqual([value["lei"] for value in result["candidates"]], [APPLE])

    async def test_empty_response_is_distinct_from_upstream_failure_or_bad_data(self):
        empty = await self.check_response(lambda _: httpx.Response(200, json=payload([])), None)
        self.assertEqual(empty["status"], "no_match")
        self.assertEqual(empty["coverage"]["provider_matches"], 0)
        for response in (
            httpx.Response(503),
            httpx.Response(200, content=b" " * (candidates.MAX_BYTES + 1)),
            httpx.Response(200, content=b"not JSON"),
            httpx.Response(200, content=json.dumps(payload([], total=1)).encode()),
        ):
            with self.subTest(response=response):
                result = await self.check_response(lambda _: response)
                self.assertEqual(result["status"], "unavailable")
                self.assertEqual(result["candidates"], [])
                self.assertIsNone(result["coverage"]["truncated"])
