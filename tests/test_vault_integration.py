import csv
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import build_vault_db
import fetch_tenders
from fetch_tenders import RelevanceScorer, SlackService, StateStore
from vault_enricher import VaultEnricher


FIPS = {
    "AL": "01", "AK": "02", "AZ": "04", "AR": "05", "CA": "06", "CO": "08", "CT": "09",
    "DE": "10", "DC": "11", "FL": "12", "GA": "13", "HI": "15", "ID": "16", "IL": "17",
    "IN": "18", "IA": "19", "KS": "20", "KY": "21", "LA": "22", "ME": "23", "MD": "24",
    "MA": "25", "MI": "26", "MN": "27", "MS": "28", "MO": "29", "MT": "30", "NE": "31",
    "NV": "32", "NH": "33", "NJ": "34", "NM": "35", "NY": "36", "NC": "37", "ND": "38",
    "OH": "39", "OK": "40", "OR": "41", "PA": "42", "RI": "44", "SC": "45", "SD": "46",
    "TN": "47", "TX": "48", "UT": "49", "VT": "50", "VA": "51", "WA": "53", "WV": "54",
    "WI": "55", "WY": "56",
}
NAMES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon",
    "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia",
    "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}
LISTED = ["NY", "NJ", "PA", "MA", "WA", "VA", "MO", "CA", "FL", "AZ", "TN", "KY", "IN", "HI", "LA", "CT", "AK", "DC"]


def _row(sumlev, st, name, pop, base, county="000"):
    return {
        "SUMLEV": str(sumlev),
        "STATE": FIPS[st],
        "STNAME": NAMES[st],
        "STUSAB": st,
        "COUNTY": county,
        "NAME": name,
        "ESTIMATESBASE2020": str(base),
        "POPESTIMATE2025": str(pop),
    }


class VaultIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        data = os.path.join(cls.tmp.name, "data")
        os.makedirs(data)
        pop_rows = []
        for st in FIPS:
            pop_rows.append(_row(40, st, NAMES[st], 1_000_000 if st != "MA" else 7_000_000, 900_000 if st != "MA" else 6_800_000))
            pop_rows.append(_row(162, st, f"{st}metropolis city", 50_000, 48_000, "001"))
        pop_rows.extend([
            _row(61, "NY", "Hempstead town", 795734, 790000, "059"),
            _row(162, "NY", "Hempstead village", 59819, 59000, "059"),
            _row(61, "NY", "Brookhaven town", 485000, 480000, "103"),
            _row(162, "MA", "Brookhaven city", 12000, 11800, "017"),
            _row(162, "NY", "New York city", 8400000, 8800000, "061"),
            _row(50, "NY", "New York County", 1600000, 1580000, "061"),
            _row(50, "NY", "Kings County", 2600000, 2550000, "047"),
            _row(50, "NY", "Queens County", 2300000, 2270000, "081"),
            _row(50, "NY", "Bronx County", 1400000, 1410000, "005"),
            _row(50, "NY", "Richmond County", 490000, 475000, "085"),
            _row(162, "NJ", "Jersey City city", 290000, 292000, "017"),
            _row(162, "MO", "Kansas City city", 510000, 508000, "095"),
            _row(50, "VA", "James City County", 80000, 76000, "095"),
            _row(50, "VA", "Fairfax County", 1150000, 1140000, "059"),
            _row(162, "VA", "Fairfax city", 24000, 24100, "600"),
            _row(50, "MO", "St. Louis County", 1000000, 998000, "189"),
            _row(162, "MO", "St. Louis city", 290000, 301000, "510"),
            _row(50, "AZ", "Maricopa County", 4500000, 4400000, "013"),
            _row(50, "LA", "East Baton Rouge Parish", 450000, 440000, "033"),
            _row(162, "CA", "Ontario city", 175000, 175500, "071"),
            _row(50, "WA", "King County", 2300000, 2250000, "033"),
            _row(50, "TX", "King County", 300, 280, "269"),
            _row(50, "PA", "Erie County", 270000, 269000, "049"),
            _row(170, "TN", "Nashville-Davidson metropolitan government", 689000, 689500, "037"),
            _row(162, "TN", "Nashville-Davidson metropolitan government (balance)", 100, 100, "037"),
            _row(162, "KY", "Louisville city", 630000, 620000, "111"),
            _row(162, "KY", "Lexington city", 320000, 322000, "067"),
            _row(170, "GA", "Athens-Clarke unified government", 128000, 127000, "059"),
            _row(170, "GA", "Augusta-Richmond consolidated government", 202000, 201000, "245"),
            _row(170, "MT", "Butte-Silver Bow consolidated government", 35000, 34000, "093"),
            _row(162, "HI", "Honolulu city and county", 350000, 345000, "003"),
            _row(162, "MA", "Boston city", 650000, 675000, "025"),
            _row(162, "WA", "Seattle city", 750000, 737000, "033"),
            _row(162, "FL", "Miami city", 450000, 442000, "086"),
            _row(162, "AZ", "Phoenix city", 1600000, 1608000, "013"),
            _row(162, "IN", "Indianapolis city", 880000, 887000, "097"),
            _row(162, "LA", "New Orleans city", 380000, 383000, "071"),
            _row(162, "CT", "Hartford city", 120000, 121000, "003"),
            _row(162, "AK", "Anchorage city", 290000, 291000, "020"),
            _row(162, "PA", "Philadelphia city", 1500000, 1580000, "101"),
            _row(162, "NJ", "Newark city", 310000, 311000, "013"),
            _row(162, "DC", "Washington city", 690000, 689000, "001"),
            _row(50, "UT", "Washington County", 180000, 170000, "053"),
            _row(50, "OR", "Washington County", 600000, 590000, "067"),
            _row(162, "NJ", "Union town", 60000, 59000, "039"),
            _row(162, "OH", "Union city", 8000, 7900, "159"),
            _row(162, "NJ", "Growthville city", 106000, 100000, "001"),
            _row(162, "DE", "Microtown city", 900, 1000, "001"),
            _row(162, "DE", "Smalltown city", 8000, 7900, "003"),
            _row(61, "NY", "Foo UT", 10, 10, "001"),
            _row(61, "NY", "Bar not defined", 10, 10, "001"),
            _row(71, "NY", "Skip Tract", 10, 10, "001"),
        ])
        for st, fips in FIPS.items():
            if st in {"NY", "DC"}:
                continue
            special = {
                "VA": "Fairfax County", "WA": "King County", "PA": "Erie County",
                "AZ": "Maricopa County", "LA": "East Baton Rouge Parish", "MO": "St. Louis County",
                "TX": "King County", "UT": "Washington County", "OR": "Washington County",
            }
            if st not in special:
                pop_rows.append(_row(50, st, f"{st}shire County", 20000, 19000, "001"))
        pop_path = os.path.join(data, "PROCUREMENT_VAULT_POPULATION.csv")
        with open(pop_path, "w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(pop_rows[0].keys()))
            writer.writeheader()
            writer.writerows(pop_rows)

        county_rows = []
        for st in FIPS:
            if st in {"NY", "DC"}:
                continue
            special = {
                "VA": ("Fairfax County", "Fairfax Co"),
                "WA": ("King County", ""),
                "PA": ("Erie County", ""),
                "AZ": ("Maricopa County", ""),
                "LA": ("East Baton Rouge Parish", ""),
                "MO": ("St. Louis County", ""),
                "TX": ("King County", ""),
                "UT": ("Washington County", ""),
                "OR": ("Washington County", ""),
            }
            name, alias = special.get(st, (f"{st}shire County", ""))
            county_rows.append({"State": NAMES[st], "Counties": name, "Alias": alias})
        with open(os.path.join(data, "PROCUREMENT_VAULT_COUNTY_LIST.csv"), "w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=["State", "Counties", "Alias"])
            writer.writeheader()
            writer.writerows(county_rows)
        cls.county_rows = county_rows

        contacts = [
            {"Name": "RFP Contacts", "Email": "rfp contacts@nychhc.org", "Phone": "212-555-0100", "Agency": "NYC Health and Hospitals"},
            {"Name": "Kiersten Vanderhoof", "Email": "kiersten vanderhoof@washingtoncountyor.gov", "Phone": "503-555-0101", "Agency": "Washington County"},
            {"Name": "", "Email": "ukpurchasing@uky.edu", "Phone": "", "Agency": "University of Kentucky"},
            {"Name": "Sylvia Deleon", "Email": "sylvia.deleon@hcisd.org", "Phone": "956-555-0102", "Agency": "Harlingen CISD"},
            {"Name": "Sylvia Deleon", "Email": "sylvia.deleon@hcisd.org", "Phone": "956-555-0199", "Agency": "Another ISD"},
            {"Name": "Stacy", "Email": "stacy@watkinseng.com", "Phone": "214-555-0103", "Agency": "Watkins Engineering"},
            {"Name": "Stacy", "Email": "stacy@watkinseng.com", "Phone": "214-555-0104", "Agency": "Watkins Field Office"},
            {"Name": "Purchasing Desk", "Email": "purchasing@taunton-ma.gov", "Phone": "508-555-0105", "Agency": "City of Taunton"},
            {"Name": "King Desk", "Email": "bids@kingcounty.gov", "Phone": "206-555-0106", "Agency": "King County"},
            {"Name": "James Desk", "Email": "clerk@jamescitycountyva.gov", "Phone": "757-555-0107", "Agency": "James City County"},
            {"Name": "Erie Desk", "Email": "finance@eriecountypa.gov", "Phone": "814-555-0108", "Agency": "Erie County"},
            {"Name": "BBP Desk", "Email": "info@bbp.nyc", "Phone": "212-555-0109", "Agency": "Brooklyn Bridge Park"},
            {"Name": "TxDOT Desk", "Email": "admin@txdot.gov", "Phone": "512-555-0110", "Agency": "Texas Department of Transportation"},
            {"Name": "Metro Buyer", "Email": "buyer@mtra.example.gov", "Phone": "617-555-0111", "Agency": "Metro Transit Rail Authority"},
            {"Name": "Alpha Lead", "Email": "lead@alphabravo.example.gov", "Phone": "", "Agency": "Alpha Bravo Charlie Delta Board"},
        ]
        with open(os.path.join(data, "PROCUREMENT_VAULT_Procurement_Officers_Contact_Directory.csv"), "w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=["Name", "Email", "Phone", "Agency"])
            writer.writeheader()
            writer.writerows(contacts)
        cls.db_path = os.path.join(cls.tmp.name, "vault.db")
        build_vault_db.build_vault_db(cls.db_path, data)
        cls.vault = VaultEnricher(cls.db_path, ["ALL"])

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_fixture_covers_every_state_and_county_list_gap(self):
        with sqlite3.connect(self.db_path) as conn:
            states = conn.execute("SELECT COUNT(*) FROM states").fetchone()[0]
            dc = conn.execute("SELECT state_fips, state_name FROM states WHERE state_abbr = 'DC'").fetchone()
            ny_verified = conn.execute(
                "SELECT MAX(verified_county) FROM jurisdictions WHERE state_abbr = 'NY' AND entity_type = 'county'"
            ).fetchone()[0]
            fairfax = conn.execute(
                "SELECT verified_county FROM jurisdictions WHERE state_abbr = 'VA' AND display_name = 'Fairfax County'"
            ).fetchone()[0]
            balance = conn.execute(
                "SELECT COUNT(*) FROM jurisdictions WHERE norm_name = 'nashville davidson'"
            ).fetchone()[0]
            excluded = conn.execute(
                "SELECT COUNT(*) FROM jurisdictions WHERE display_name IN ('Foo UT', 'Bar not defined', 'Skip Tract')"
            ).fetchone()[0]
            growth = conn.execute(
                "SELECT growth_5yr_pct FROM jurisdictions WHERE display_name = 'Growthville city'"
            ).fetchone()[0]
            emails = conn.execute("SELECT email, email_valid FROM directory_contacts WHERE name = 'RFP Contacts'").fetchone()
            blank = conn.execute("SELECT COUNT(*) FROM directory_contacts WHERE email_norm = 'ukpurchasing@uky.edu'").fetchone()[0]
            sylvia = conn.execute("SELECT COUNT(*) FROM directory_contacts WHERE email_norm = 'sylvia.deleon@hcisd.org'").fetchone()[0]
            domains = dict(conn.execute("SELECT email_domain, state_abbr FROM directory_contacts WHERE email_domain != ''"))
        self.assertEqual(states, 51)
        self.assertEqual(dc, ("11", "District of Columbia"))
        self.assertEqual(ny_verified, 0)
        self.assertEqual(fairfax, 1)
        self.assertEqual(len(self.county_rows), 49)
        self.assertEqual(balance, 1)
        self.assertEqual(excluded, 0)
        self.assertEqual(growth, 6.0)
        self.assertEqual(emails, ("", 0))
        self.assertEqual(blank, 1)
        self.assertEqual(sylvia, 2)
        self.assertEqual(domains["taunton-ma.gov"], "MA")
        self.assertEqual(domains["kingcounty.gov"], "WA")
        self.assertEqual(domains["jamescitycountyva.gov"], "VA")
        self.assertEqual(domains["eriecountypa.gov"], "PA")
        self.assertEqual(domains["bbp.nyc"], "NY")
        self.assertEqual(domains["txdot.gov"], "TX")

    def test_nationwide_resolution_cases(self):
        vault = self.vault
        for st in LISTED:
            jur = vault.resolve_jurisdiction(f"{st}metropolis, {st}", "", "")
            self.assertIsNotNone(jur, st)
            self.assertEqual(jur["state_abbr"], st)
        hemp_town = vault.resolve_jurisdiction("Hempstead town", "Town of Hempstead", "")
        hemp_village = vault.resolve_jurisdiction("Hempstead village", "", "")
        self.assertEqual(hemp_town["pop_2025"], 795734)
        self.assertEqual(hemp_town["entity_subtype"], "town")
        self.assertEqual(hemp_village["pop_2025"], 59819)
        self.assertEqual(hemp_village["entity_subtype"], "village")
        fairfax_county = vault.resolve_jurisdiction("Fairfax County", "", "")
        fairfax_city = vault.resolve_jurisdiction("Fairfax city", "", "")
        self.assertEqual(fairfax_county["entity_type"], "county")
        self.assertEqual(fairfax_city["entity_subtype"], "city")
        self.assertNotEqual(fairfax_county["pop_2025"], fairfax_city["pop_2025"])
        brook = vault.resolve_jurisdiction("", "Town of Brookhaven", "")
        self.assertEqual((brook["state_abbr"], brook["entity_subtype"]), ("NY", "town"))
        self.assertIsNone(vault.resolve_jurisdiction("Washington Water District", "", ""))
        self.assertIsNone(vault.resolve_jurisdiction("Union Public Schools", "", ""))
        self.assertTrue(vault.is_foreign_location("Toronto, ON, Canada"))
        self.assertIsNone(vault.resolve_jurisdiction("Toronto, ON, Canada", "", ""))
        self.assertFalse(vault.is_foreign_location("Ontario, CA 91761"))
        ontario = vault.resolve_jurisdiction("Ontario, CA 91761", "", "")
        self.assertEqual((ontario["state_abbr"], ontario["norm_name"]), ("CA", "ontario"))
        self.assertEqual(vault.resolve_jurisdiction("Maricopa County", "", "")["state_abbr"], "AZ")
        self.assertEqual(vault.resolve_jurisdiction("East Baton Rouge Parish", "", "")["state_abbr"], "LA")
        self.assertEqual(vault.resolve_jurisdiction("St. Louis County", "", "")["entity_type"], "county")
        self.assertEqual(vault.resolve_jurisdiction("St. Louis city", "", "")["entity_subtype"], "city")
        self.assertEqual(vault.resolve_jurisdiction("Jersey City", "", "")["state_abbr"], "NJ")
        self.assertEqual(vault.resolve_jurisdiction("James City County", "", "")["norm_name"], "james city")
        self.assertEqual(vault.resolve_jurisdiction("Kansas City", "", "")["state_abbr"], "MO")
        self.assertEqual(vault.resolve_jurisdiction("Brooklyn", "", "")["norm_name"], "kings")
        self.assertEqual(vault.resolve_jurisdiction("NYC", "", "")["entity_type"], "place")
        self.assertIn("nashville", vault.resolve_jurisdiction("Nashville", "", "")["norm_name"])
        self.assertEqual(vault.detect_state_from_location("Washington"), None)
        self.assertEqual(vault.detect_state_from_location("Seattle, Washington"), "WA")
        self.assertEqual(vault.detect_state_from_location("Washington, DC"), "DC")

    def test_budget_contact_and_fail_open(self):
        vault = self.vault
        growth = vault.resolve_jurisdiction("Growthville, NJ", "", "")
        micro = vault.resolve_jurisdiction("Microtown, DE", "", "")
        small = vault.resolve_jurisdiction("Smalltown, DE", "", "")
        major = vault.resolve_jurisdiction("King County, WA", "", "")
        self.assertEqual(vault.score_undisclosed_budget("State/Local", growth), (15, "Mid-size pop fit"))
        self.assertEqual(vault.score_undisclosed_budget("State/Local", micro), (5, "Micro-muni pop"))
        self.assertEqual(vault.score_undisclosed_budget("State/Local", small), (9, "Small muni pop fit"))
        self.assertEqual(vault.score_undisclosed_budget("State/Local", major)[0], 11)
        self.assertEqual(vault.score_undisclosed_budget("State/Local", vault.states_meta["MA"])[0], 12)
        self.assertEqual(vault.score_undisclosed_budget("Federal", growth), (8, None))
        malformed = vault.lookup_contact("NYC Health and Hospitals", "")
        self.assertEqual(malformed["email"], "")
        self.assertEqual(malformed["phone"], "212-555-0100")
        generic = vault.lookup_contact("City of Taunton", "")
        self.assertEqual(generic["is_generic_inbox"], 1)
        self.assertEqual(generic["state_abbr"], "MA")
        acronym = vault.lookup_contact("MTRA", "")
        self.assertEqual(acronym["name"], "Metro Buyer")
        fuzzy = vault.lookup_contact("Alpha Bravo Charlie Delta", "")
        self.assertEqual(fuzzy["name"], "Alpha Lead")
        missing = VaultEnricher(os.path.join(self.tmp.name, "missing.db"), ["ALL"])
        self.assertFalse(missing.loaded)
        self.assertIsNone(missing.resolve_jurisdiction("Boston, MA", "", ""))
        self.assertEqual(missing.lookup_contact("City of Boston", "buyer@boston.gov"), None)

    def test_scorer_keyword_and_nationwide_gate(self):
        previous = RelevanceScorer.vault
        previous_priority = list(fetch_tenders.Config.PRIORITY_STATES)
        try:
            RelevanceScorer.vault = self.vault
            fetch_tenders.Config.PRIORITY_STATES = []
            due = (datetime.now(timezone.utc) + timedelta(days=21)).strftime("%Y-%m-%d")
            result = RelevanceScorer.evaluate(
                {
                    "title": "Custom software development",
                    "naics_code": "541511",
                    "location": "Town of Brookhaven, NY",
                    "due_date": due,
                    "estimated_value": 450000,
                },
                source="State/Local",
                effective_naics="541511",
            )
            self.assertIsInstance(result, tuple)
            self.assertEqual(len(result), 4)
            passed, points, reason = RelevanceScorer.geo_gate(
                {"title": "Software", "location": "Toronto, ON, Canada"}, source="State/Local"
            )
            self.assertFalse(passed)
            self.assertEqual(points, 0)
            ontario_ok, ontario_pts, ontario_reason = RelevanceScorer.geo_gate(
                {"title": "Software", "location": "Ontario, CA 91761"}, source="State/Local"
            )
            self.assertTrue(ontario_ok)
            self.assertEqual(ontario_pts, 25)
            self.assertIn("Priority jurisdiction", ontario_reason)
            fetch_tenders.Config.PRIORITY_STATES = ["MA"]
            _ok, state_pts, state_reason = RelevanceScorer.geo_gate(
                {"title": "Software", "location": "Massachusetts"}, source="State/Local"
            )
            self.assertEqual(state_pts, 25)
            self.assertIn("Massachusetts", state_reason)
            fetch_tenders.Config.PRIORITY_STATES = []
            _ok, plain_pts, _reason = RelevanceScorer.geo_gate(
                {"title": "Software", "location": "Massachusetts"}, source="State/Local"
            )
            self.assertEqual(plain_pts, 22)
        finally:
            RelevanceScorer.vault = previous
            fetch_tenders.Config.PRIORITY_STATES = previous_priority

    def test_phone_only_discovered_contacts_stay_unique(self):
        path = os.path.join(self.tmp.name, "seen.db")
        store = StateStore(path)
        store.save_discovered_contact("Ann", "", "212-555-1111", "Town of Hempstead", "https://a.example", "NY")
        store.save_discovered_contact("Ben", "", "212-555-2222", "Town of Hempstead", "https://b.example", "NY")
        store.save_discovered_contact("Ann", "", "(212) 555-1111", "Town of Hempstead", "https://c.example", "NY")
        store.save_discovered_contact("Cara", "", "212-555-1111", "Town of Brookhaven", "https://d.example", "NY")
        rows = store.load_discovered_contacts()
        self.assertEqual(len(rows), 3)
        self.assertEqual({row["state_abbr"] for row in rows}, {"NY"})
        store.mark_seen(["skip-1", "skip-2"], commit=False)
        external = sqlite3.connect(path)
        self.assertIsNone(external.execute("SELECT 1 FROM seen_ids WHERE id = 'skip-1'").fetchone())
        store.flush()
        self.assertIsNotNone(external.execute("SELECT 1 FROM seen_ids WHERE id = 'skip-1'").fetchone())
        external.close()
        store.close()

    def test_slack_renders_jurisdiction_without_overwriting_contact(self):
        captured = []

        class HG:
            def enrich_description_if_needed(self, item):
                return None

            def fetch_documents(self, item):
                return []

        slack = SlackService("xoxb-test", "C1", "Bot", None, "key", 0, False, False)
        slack._safe_message = lambda text, thread_ts=None, unfurl=False: captured.append(text) or "1.0"
        jur = self.vault.resolve_jurisdiction("Ontario, CA 91761", "", "")
        slack.post_tender(
            {"title": "Software portal", "location": "Ontario, CA 91761", "agency_name": "City of Ontario"},
            "https://www.highergov.com/contract-opportunity/example/",
            HG(),
            enrichment={
                "jurisdiction": jur,
                "directory_contact": {
                    "name": "Purchasing Desk",
                    "email": "purchasing@taunton-ma.gov",
                    "email_valid": 1,
                    "phone": "508-555-0105",
                    "is_generic_inbox": 1,
                },
            },
        )
        self.assertIn("Jurisdiction :", captured[0])
        self.assertIn("Directory Contact (Agency Desk)", captured[0])
        captured.clear()
        slack.post_tender(
            {
                "title": "Software portal",
                "location": "Ontario, CA 91761",
                "agency_name": "City of Ontario",
                "contact_email": "jane@ontario.ca.gov",
                "contact_name": "Jane Buyer",
            },
            "https://www.highergov.com/contract-opportunity/example/",
            HG(),
            enrichment={
                "jurisdiction": jur,
                "directory_contact": {"name": "Other", "email": "other@example.gov", "email_valid": 1, "is_generic_inbox": 0},
            },
        )
        self.assertIn("Contact:", captured[0])
        self.assertNotIn("Directory Contact", captured[0])

    def test_production_extract_when_present(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        pop = os.path.join(root, "data", "PROCUREMENT_VAULT_POPULATION.csv")
        if not os.path.isfile(pop):
            self.skipTest("production census extract is not in the repo")
        db_path = os.path.join(self.tmp.name, "production.db")
        build_vault_db.build_vault_db(db_path, os.path.join(root, "data"))
        with sqlite3.connect(db_path) as conn:
            states = conn.execute("SELECT COUNT(*) FROM states").fetchone()[0]
            counties = conn.execute(
                "SELECT COUNT(*) FROM jurisdictions WHERE entity_type = 'county'"
            ).fetchone()[0]
        self.assertEqual(states, 51)
        self.assertGreaterEqual(counties, 3000)


if __name__ == "__main__":
    unittest.main()
