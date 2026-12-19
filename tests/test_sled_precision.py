import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import fetch_tenders
from fetch_tenders import Config, RelevanceScorer, SlackService, _build_stream_plan


def _due(days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d")


def _item(**kwargs):
    base = {
        "title": "Website Redesign",
        "agency_name": "City of Syracuse",
        "location": "Syracuse, NY",
        "source_type": "sled",
        "naics_code": "541511",
        "due_date": _due(21),
        "estimated_value": 450000,
        "description": "Website redesign and WCAG 2.1 accessibility remediation.",
    }
    base.update(kwargs)
    return base


def _eval(item, source="State/Local", effective_naics="541511"):
    RelevanceScorer.last_enrichment = {}
    return RelevanceScorer.evaluate(item, source=source, effective_naics=effective_naics)


class SledPrecisionTests(unittest.TestCase):
    def setUp(self):
        self.prev_vault = RelevanceScorer.vault
        RelevanceScorer.vault = None
        RelevanceScorer.last_enrichment = {}

    def tearDown(self):
        RelevanceScorer.vault = self.prev_vault
        RelevanceScorer.last_enrichment = {}

    def test_federal_and_rfi_elimination(self):
        sam_ok, _, _, sam_cat = _eval(
            _item(title="Custom software development", source_type="sam", url="https://sam.gov/opp/1"),
            source="Federal",
        )
        self.assertFalse(sam_ok)
        self.assertEqual(sam_cat, "federal_rejected")
        self.assertTrue(RelevanceScorer.is_federal_item(_item(agency_name="NAVSEA", title="Software"), "State/Local"))
        dod_ok, _, _, dod_cat = _eval(_item(agency_name="Department of Defense", title="Custom software development"))
        self.assertFalse(dod_ok)
        self.assertEqual(dod_cat, "federal_rejected")
        rfi_ok, _, _, rfi_cat = _eval(_item(title="Request for Information custom software development"))
        self.assertFalse(rfi_ok)
        self.assertEqual(rfi_cat, "notice_skipped")
        self.assertTrue(RelevanceScorer.notice_skip(_item(title="Sources Sought website redesign")))
        self.assertTrue(RelevanceScorer.notice_skip(_item(title="Draft RFP website redesign")))
        cfg = SimpleNamespace(
            EVAL_POLICY="v18.0-test",
            HIGHERGOV_SEARCH_ID="",
            HIGHERGOV_SL_SEARCH_ID="",
            HIGHERGOV_FED_SEARCH_ID="should-be-ignored",
            NAICS_CODES=list(Config.NAICS_CODES),
            TIER1_NAICS=set(Config.TIER1_NAICS),
            DATE_LOOKBACK_DAYS=2,
            MAX_PAGES_TO_FETCH=5,
        )
        streams = _build_stream_plan(cfg)
        self.assertFalse(any(st.get("source_type") == "sam" for st in streams))
        self.assertFalse(any(str(st.get("bucket") or "").startswith("fed_") for st in streams))
        self.assertTrue(all(st.get("default_source") == "State/Local" for st in streams))

    def test_budget_cap_and_sanity(self):
        ok, score, reasons, cat = _eval(_item(estimated_value=450000, title="Custom web portal"))
        self.assertTrue(ok)
        self.assertEqual(cat, "")
        self.assertGreater(score, 0)
        high_ok, _, high_reasons, high_cat = _eval(_item(estimated_value=500001, title="Custom web portal"))
        self.assertFalse(high_ok)
        self.assertEqual(high_cat, "budget_rejected")
        self.assertIn("Budget above $500K cap", high_reasons)
        stretch_ok, _, stretch_reasons, _ = _eval(_item(estimated_value=750000, title="Custom web portal"))
        self.assertFalse(stretch_ok)
        self.assertIn("Budget above $500K cap", stretch_reasons)
        scrape_ok, _, scrape_reasons, scrape_cat = _eval(
            _item(
                estimated_value=100000,
                title="Custom web portal",
                description="Agency estimated project budget is $8M to $25M",
            )
        )
        self.assertFalse(scrape_ok)
        self.assertEqual(scrape_cat, "budget_rejected")
        self.assertIn("Text budget exceeds $500K cap", scrape_reasons)
        insured = _item(
            estimated_value=None,
            title="Website redesign",
            description="Website redesign and WCAG 2.1. Vendor must carry $2,000,000 general liability insurance.",
        )
        insured.pop("estimated_value", None)
        ins_ok, _, ins_reasons, ins_cat = _eval(insured)
        self.assertTrue(ins_ok, ins_reasons)
        self.assertEqual(ins_cat, "")

    def test_deadline_window(self):
        soon = _item(due_date=_due(5), title="Custom software development")
        self.assertTrue(RelevanceScorer.is_deadline_too_soon(soon))
        self.assertTrue(RelevanceScorer.is_within_deadline_window(soon))
        mid = _item(due_date=_due(21), title="Custom software development")
        self.assertFalse(RelevanceScorer.is_deadline_too_soon(mid))
        self.assertTrue(RelevanceScorer.is_within_deadline_window(mid))
        far = _item(due_date=_due(75), title="Custom software development")
        self.assertFalse(RelevanceScorer.is_deadline_too_soon(far))
        self.assertFalse(RelevanceScorer.is_within_deadline_window(far))
        ok, _, _, cat = _eval(mid)
        self.assertTrue(ok)
        self.assertEqual(cat, "")

    def test_disqualifier_modes(self):
        y_ok, _, _, y_cat = _eval(_item(title="Website redesign 85027Y0188"))
        self.assertFalse(y_ok)
        self.assertEqual(y_cat, "notice_skipped")
        for title in (
            "CivicPlus sole source website",
            "Clearview AI brand name only",
            "Altera authorized reseller website",
        ):
            self.assertTrue(RelevanceScorer.notice_skip(_item(title=title)), title)
        lms = _item(title="Learning Management System Brand Name Equivalent")
        self.assertFalse(RelevanceScorer.notice_skip(lms))
        self.assertTrue(RelevanceScorer.last_enrichment.get("lms_challenge"))
        lms_ok, _, _, lms_cat = _eval(lms)
        self.assertTrue(lms_ok)
        self.assertEqual(lms_cat, "")
        self.assertTrue(RelevanceScorer.last_enrichment.get("lms_challenge"))
        for title, desc, cat in (
            ("FMIS replacement", "Replace the FMIS system", "cots_rejected"),
            ("CMMS software", "CMMS work orders", "cots_rejected"),
            ("RMIS platform", "RMIS claims", "cots_rejected"),
            ("CAD/AVL upgrade", "CAD/AVL transit", "cots_rejected"),
            ("Esri Utility Network", "Esri Utility Network implementation", "cots_rejected"),
            ("Judicial Case Management", "Judicial case management software", "cots_rejected"),
            ("EHR rollout", "Electronic health record", "cots_rejected"),
            ("TX-RAMP Level II hosting", "TX-RAMP Level II required", "security_or_ops_rejected"),
            ("FedRAMP cloud", "FedRAMP authorized", "security_or_ops_rejected"),
            ("SOC 2 Type 2 mandate", "SOC 2 Type 2 required", "security_or_ops_rejected"),
            ("Hard Mail Only bid", "Hard Mail Only submissions", "security_or_ops_rejected"),
            ("E-Rate Category 2 Network Switches", "Category 2 network switches e-rate", "cots_rejected"),
            ("Dialectical Behavior Therapy training", "Dialectical behavior therapy", "scope_rejected"),
            ("Physical Restraint training", "Physical restraint curriculum", "scope_rejected"),
            ("Early Literacy software", "Early literacy program", "scope_rejected"),
            ("Roof Replacement", "Roof replacement project", "scope_rejected"),
        ):
            ok, _, _, got = _eval(_item(title=title, description=desc, naics_code="541511"))
            self.assertFalse(ok, title)
            self.assertEqual(got, cat, title)
        for tag in ("100% MWBE", "WOSB", "GSA HACS 8(a)", "ITS87"):
            ok, _, _, cat = _eval(_item(title="Website redesign", set_aside=tag))
            self.assertFalse(ok, tag)
            self.assertEqual(cat, "set_aside_rejected", tag)
        sba = _item(title="Website redesign RFQ 27-158", set_aside="SDVOSBC")
        sba_ok, _, _, sba_cat = _eval(sba)
        self.assertTrue(sba_ok)
        self.assertEqual(sba_cat, "")
        self.assertTrue(RelevanceScorer.last_enrichment.get("portal_verify_set_aside"))

    def test_false_drop_prevention(self):
        cases = [
            (
                "Website Redesign & WCAG 2.1 Screen Reader Accessibility",
                "Website redesign with screen reader support.",
                "Web & WCAG",
            ),
            (
                "Data Analytics & Data Literacy Training",
                "Data analytics training for municipal staff.",
                "Cloud/QA/IT Training",
                "611430",
            ),
            (
                "Custom Web Portal with API Integration and Session Timeout Security",
                "Custom web portal, API integration, session timeout, and attack surface review.",
                "Custom Apps",
            ),
            (
                "Board of Pharmacy Website Redesign — Category 1: CMS Migration; Category 2: WCAG Remediation",
                "Website redesign Category 1 CMS migration Category 2 WCAG remediation.",
                "Web & WCAG",
            ),
            (
                "Construction Permitting Intake Portal Modernization",
                "Construction permitting intake portal modernization.",
                "Custom Apps",
            ),
            (
                "Municipality Website Portal (Printer-Friendly PDF & Kiosk Compatible)",
                "Website redesign for a municipality website portal with printer-friendly PDF and kiosk compatible pages.",
                "Web & WCAG",
            ),
        ]
        for row in cases:
            title, desc, lane = row[0], row[1], row[2]
            naics = row[3] if len(row) > 3 else "541511"
            ok, _, reasons, cat = _eval(_item(title=title, description=desc, naics_code=naics), effective_naics=naics)
            self.assertTrue(ok, title)
            self.assertEqual(cat, "")
            self.assertEqual(RelevanceScorer.last_enrichment.get("lane"), lane, title)
            self.assertTrue(any(lane in r or "scope" in r.lower() for r in reasons))

    def test_slack_lane_and_checks(self):
        captured = []

        class HG:
            def enrich_description_if_needed(self, item):
                return None

            def fetch_documents(self, item):
                return []

        slack = SlackService("xoxb-test", "C1", "Bot", None, "key", 0, False, False)
        slack._safe_message = lambda text, thread_ts=None, unfurl=False: captured.append(text) or "1.0"
        slack.post_tender(
            _item(title="Website redesign"),
            "https://www.highergov.com/contract-opportunity/example/",
            HG(),
            enrichment={
                "lane": "Web & WCAG",
                "portal_verify_set_aside": "SDVOSBC",
                "lms_challenge": True,
            },
        )
        self.assertIn("Lane : Web &amp; WCAG", captured[0])
        self.assertIn("Set-Aside Check : Tagged SDVOSBC", captured[0])
        self.assertIn("Notice Check : LMS Sole-Brand Challenge", captured[0])


if __name__ == "__main__":
    unittest.main()
