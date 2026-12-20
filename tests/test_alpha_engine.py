import unittest
import alpha_engine
import paid_catalog


SAMPLE_F4_CLEAN_BUY = b"""<?xml version="1.0"?>
<ownershipDocument>
  <aff10b5One>0</aff10b5One>
  <issuer><issuerCik>0001045810</issuerCik><issuerName>TEST CORP</issuerName><issuerTradingSymbol>TST</issuerTradingSymbol></issuer>
  <reportingOwner>
    <reportingOwnerId><rptOwnerCik>0009990001</rptOwnerCik><rptOwnerName>Jane CEO</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship><isDirector>1</isDirector><isOfficer>1</isOfficer><officerTitle>Chief Executive Officer</officerTitle></reportingOwnerRelationship>
  </reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <transactionDate><value>2026-12-18</value></transactionDate>
      <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>10000</value></transactionShares>
        <transactionPricePerShare><value>50.00</value></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
      <postTransactionAmounts><sharesOwnedFollowingTransaction><value>20000</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
      <ownershipNature><directOrIndirectOwnership><value>D</value></directOrIndirectOwnership></ownershipNature>
      <footnoteId id="F1"/>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
  <footnotes><footnote id="F1">This transaction was not made pursuant to a Rule 10b5-1 plan.</footnote></footnotes>
</ownershipDocument>"""

SAMPLE_F4_10B5_BUY = SAMPLE_F4_CLEAN_BUY.replace(
    b"not made pursuant to a Rule 10b5-1 plan",
    b"effected pursuant to a Rule 10b5-1 trading plan adopted in 2025",
)


class AlphaEngineTests(unittest.TestCase):
    def test_10b5_1_negation_guard(self):
        clean = alpha_engine.parse_form4_xml(
            SAMPLE_F4_CLEAN_BUY, accession="0001045810-26-000001",
            is_amendment=False, accepted_utc="2026-12-18T21:15:00Z", fallback_url="https://sec.gov/test",
        )
        self.assertEqual(len(clean), 1)
        self.assertEqual(clean[0]["is_10b5_1"], 0)
        self.assertEqual(clean[0]["usd_value"], 500000.0)
        self.assertEqual(clean[0]["stake_bump_pct"], 100.0)

        planned = alpha_engine.parse_form4_xml(
            SAMPLE_F4_10B5_BUY, accession="0001045810-26-000002",
            is_amendment=False, accepted_utc="2026-12-18T21:15:00Z", fallback_url="https://sec.gov/test",
        )
        self.assertEqual(len(planned), 1)
        self.assertEqual(planned[0]["is_10b5_1"], 1)

    def test_friday_after_close_uses_et_zoneinfo(self):
        # 2026-12-18 is a Friday (EST = UTC-5): 21:05 UTC = 16:05 ET (True); 20:30 UTC = 15:30 ET (False)
        self.assertTrue(alpha_engine._is_friday_after_close("2026-12-18T21:05:00Z"))
        self.assertFalse(alpha_engine._is_friday_after_close("2026-12-18T20:30:00Z"))
        # Thursday evening is False
        self.assertFalse(alpha_engine._is_friday_after_close("2026-12-17T22:00:00Z"))

    def test_item_502_disambiguation(self):
        routine = alpha_engine._classify_8k_items(["5.02"], "Ms. Smith was appointed as a director and elected to the board.", False)
        self.assertIsNone(routine)
        departure = alpha_engine._classify_8k_items(["5.02"], "The Chief Financial Officer resigned effective immediately.", True)
        self.assertIsNotNone(departure)
        self.assertEqual(departure[0], "high")
        self.assertIn("Friday after-close", departure[2])

    def test_per_product_pricing_and_legacy_retention(self):
        self.assertEqual(paid_catalog.price_euros("mig", "starter"), 29)
        self.assertEqual(paid_catalog.price_euros("mig", "builder"), 79)
        self.assertEqual(paid_catalog.price_euros("mig", "pro"), 149)
        self.assertEqual(paid_catalog.price_euros("registrylens", "starter"), 9)
        # Legacy renewal amounts retained for MIG
        self.assertIn(900, paid_catalog.allowed_amounts_cents("mig", "starter"))
        self.assertIn(2900, paid_catalog.allowed_amounts_cents("mig", "starter"))
        self.assertIn(1900, paid_catalog.allowed_amounts_cents("mig", "builder"))
        self.assertIn(7900, paid_catalog.allowed_amounts_cents("mig", "builder"))
        self.assertIn(4900, paid_catalog.allowed_amounts_cents("mig", "pro"))
        self.assertIn(14900, paid_catalog.allowed_amounts_cents("mig", "pro"))



    def test_xbrl_revenue_tag_switch_picks_newest_period(self):
        gaap = {
            "RevenueFromContractWithCustomerExcludingAssessedTax": {
                "units": {"USD": [
                    {"form": "10-K", "start": "2020-01-27", "end": "2021-01-31", "val": 16e9, "filed": "2021-02-26"},
                    {"form": "10-K", "start": "2021-02-01", "end": "2022-01-30", "val": 26.9e9, "filed": "2022-03-18"},
                ]}
            },
            "Revenues": {
                "units": {"USD": [
                    {"form": "10-K", "start": "2024-01-29", "end": "2025-01-26", "val": 130.5e9, "filed": "2025-02-26"},
                    {"form": "10-K", "start": "2025-01-27", "end": "2026-01-25", "val": 215.9e9, "filed": "2026-02-25"},
                ]}
            },
        }
        tag, rows = alpha_engine._extract_comparable_periods(gaap, alpha_engine.REVENUE_TAGS)
        self.assertEqual(tag, "Revenues")
        self.assertEqual(rows[0]["end"], "2026-01-25")

    def test_legacy_eur_79_pro_keeps_500k_tier(self):
        import mig_subscriptions
        sub = {
            "metadata": {"oa_product": "mig", "oa_tier": "pro"},
            "items": {
                "has_more": False,
                "data": [{
                    "quantity": 1,
                    "price": {
                        "id": "price_1Uj56RE5aGz2GAmuOuMo6Ll5",
                        "currency": "eur",
                        "unit_amount": 7900,
                        "recurring": {"interval": "month", "interval_count": 1},
                    },
                }],
            },
        }
        tier, pid = mig_subscriptions._plan(sub, allow_legacy_inline=False)
        self.assertEqual(tier, "pro")
        self.assertEqual(pid, "price_1Uj56RE5aGz2GAmuOuMo6Ll5")


if __name__ == "__main__":
    unittest.main()
