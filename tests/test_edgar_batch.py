from unittest import TestCase

from _shared_mirror import edgar_batch as edgar, lei_lookup as lei


CIK="0001067983"
ACCS=["0001111111-26-000001","0001111111-26-000002","0001111111-26-000003"]
TABLE=b"""<informationTable xmlns="urn:sec:13f"><infoTable><nameOfIssuer>Example</nameOfIssuer>
<titleOfClass>COM</titleOfClass><cusip>000000001</cusip><value>200</value>
<shrsOrPrnAmt><sshPrnamt>11</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt>
</infoTable></informationTable>"""


class BatchTests(TestCase):
    def test_exact_lei_fields_and_checksum(self):
        apple="HWUPKR0MPOU8FGXBT394"
        self.assertEqual(lei.identifier(apple.lower()),apple)
        with self.assertRaises(ValueError):
            lei.identifier(apple[:-1]+"3")
        payload={"data":{"id":apple,"type":"lei-records","attributes":{"lei":apple,
            "entity":{"legalName":{"name":"Apple Inc."},"jurisdiction":"US-CA","status":"ACTIVE"},
            "registration":{"status":"LAPSED","lastUpdateDate":"2026-10-01T04:05:00+01:00"}}}}
        self.assertEqual(lei.extract(payload,apple)["registration_status"],"LAPSED")
        self.assertEqual(lei.extract(payload,apple)["entity_status"],"ACTIVE")
        self.assertEqual(lei.extract(payload,apple)["last_updated_utc"],"2026-10-01T03:05:00+00:00")
        with self.assertRaises(ValueError):
            lei.extract(payload,"bad")

    def test_cursor_order_and_no_skips_between_pages(self):
        payload={"cik":CIK,"name":"fixture","filings":{"recent":{
            "form":["4","4","4/A"],"accessionNumber":[ACCS[1],ACCS[0],ACCS[2]],
            "filingDate":["2026-10-01"]*3,"reportDate":[""]*3,
            "acceptanceDateTime":["2026-10-01T21:02:00Z","2026-10-01T21:01:00Z","2026-10-01T21:03:00Z"],
            "primaryDocument":["xslF345X06/form4.xml"]*3}}}
        _,rows,unusable=edgar._issuer_rows(payload,CIK,{"4","4/A"})
        self.assertEqual(unusable,0)
        first=edgar.update_page(rows,None,1)
        self.assertEqual((first["filings"],first["next_cursor"]),([],ACCS[2]))
        second=edgar.update_page(rows,ACCS[0],1)
        self.assertTrue(second["has_more"])
        self.assertEqual(second["filings"][0]["accession"],ACCS[1])
        third=edgar.update_page(rows,second["next_cursor"],1)
        self.assertTrue(third["filings"][0]["is_amendment"])
        self.assertFalse(third["has_more"])
        old=edgar.update_page(rows,"0001111111-25-000001",1)
        self.assertEqual(old["status"],"cursor_outside_coverage")
        self.assertIsNone(old["next_cursor"])
        payload["filings"]["recent"]["acceptanceDateTime"][0]=""
        _,remaining,unusable=edgar._issuer_rows(payload,CIK,{"4","4/A"})
        self.assertEqual((len(remaining),unusable),(2,1))

    def test_original_quarters_include_visible_amendment_links(self):
        rows=[{"form":"13F-HR","report_period":"2026-03-31","is_amendment":False,"accession":ACCS[0],"filing_url":"one"},
              {"form":"13F-HR","report_period":"2026-06-30","is_amendment":False,"accession":ACCS[1],"filing_url":"two"},
              {"form":"13F-HR/A","report_period":"2026-06-30","is_amendment":True,"accession":ACCS[2],"filing_url":"amended"}]
        selected=edgar.filing_pair(rows)
        self.assertEqual([row["accession"] for row in selected],ACCS[:2])
        self.assertEqual(selected[1]["visible_amendments"],[{"accession":ACCS[2],"filing_url":"amended"}])

    def test_reported_position_changes_and_count_check(self):
        old=edgar.parse_holdings(TABLE,1)
        new=edgar.parse_holdings(TABLE.replace(b">11<",b">12<"),1)
        result=edgar.comparison(old,new)
        self.assertEqual(result["counts"],{"added":0,"removed":0,"changed":1})
        self.assertEqual(result["changes"][0]["after"]["reported_shares_or_principal"],12)
        self.assertEqual(edgar.comparison({},new)["counts"]["added"],1)
        self.assertEqual(edgar.comparison(old,{})["counts"]["removed"],1)
        with self.assertRaises(ValueError):
            edgar.parse_holdings(TABLE,2)
