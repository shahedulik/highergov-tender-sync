import ast
import hashlib
import html
import io
import json
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qs, quote_plus, urlparse

try:
    from zoneinfo import ZoneInfo
    EASTERN_TZ = ZoneInfo("America/New_York")
except Exception:
    EASTERN_TZ = timezone(timedelta(hours=-5))

import requests
from requests.adapters import HTTPAdapter
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError, SlackRequestError
from urllib3.util.retry import Retry

from vault_enricher import VaultEnricher, normalize_agency_key

BUILD_TAG = "v18.1-sled-precision"


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except (TypeError, ValueError):
        return default


def _env_bool(name: str, default: bool = True) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("true", "1", "yes", "on")


def _clean_search_id(raw: Optional[str]) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if "://" in s or "?" in s or "searchid=" in s.lower() or "search_id=" in s.lower():
        parsed = urlparse(s if "://" in s else "https://www.highergov.com/?" + s.lstrip("?"))
        qs = parse_qs(parsed.query)
        for key in ("searchID", "search_id", "searchId"):
            vals = qs.get(key)
            if vals and vals[0].strip():
                return vals[0].strip()
    return s


def _redact_secrets(text: Any) -> str:
    s = str(text or "")
    s = re.sub(r"(api_key=)[^&\s\"')]+", r"\1REDACTED", s, flags=re.I)
    s = re.sub(r"(Bearer\s+)[A-Za-z0-9._-]+", r"\1REDACTED", s, flags=re.I)
    s = re.sub(r"xox[baprs]-[A-Za-z0-9-]+", "xox-REDACTED", s)
    return s


class Config:
    HIGHERGOV_API_KEY = os.getenv("HIGHERGOV_API_KEY", "").strip()
    HIGHERGOV_SEARCH_ID = _clean_search_id(os.getenv("HIGHERGOV_SEARCH_ID", ""))
    HIGHERGOV_SL_SEARCH_ID = _clean_search_id(os.getenv("HIGHERGOV_SL_SEARCH_ID", ""))
    HIGHERGOV_FED_SEARCH_ID = _clean_search_id(os.getenv("HIGHERGOV_FED_SEARCH_ID", ""))

    SLACK_BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN", "").strip()
    SLACK_CHANNEL_ID = os.getenv("SLACK_CHANNEL_ID", "").strip()
    SENDER_NAME = os.getenv("SENDER_NAME", "Shahedul Islam").strip() or "Shahedul Islam"
    GITHUB_REPO_URL = os.getenv("GITHUB_REPO_URL", "").strip().rstrip("/")
    ALERT_ON_AUTH_FAILURE = _env_bool("ALERT_ON_AUTH_FAILURE", True)

    MAX_TENDERS_PER_RUN = _env_int("MAX_TENDERS_PER_RUN", 20)
    STATE_LOCAL_RATIO = _env_float("STATE_LOCAL_RATIO", 1.0)

    NAICS_CODES = [c.strip() for c in os.getenv(
        "NAICS_CODES",
        "541511,541512,611420,611430,541519,518210"
    ).split(",") if c.strip()]
    ALLOWED_NAICS: Set[str] = set(NAICS_CODES)
    CORE_IT_NAICS: Set[str] = {"541511", "541512", "611420"}
    CONDITIONAL_TRAINING_NAICS: Set[str] = {"611430"}
    CONDITIONAL_INFRA_NAICS: Set[str] = {"541519", "518210"}
    TIER1_NAICS: Set[str] = {"541511", "541512", "611420"}
    TIER3_GOODS_NAICS: Set[str] = {
        "423430", "423420", "443142", "334111", "334112", "334118",
    }

    STATE_DB_PATH = os.getenv("STATE_DB_PATH", "seen_ids.db")
    VAULT_DB_PATH = os.getenv("VAULT_DB_PATH", "vault.db")
    TARGET_STATES = [s.strip().upper() for s in os.getenv("TARGET_STATES", "ALL").split(",") if s.strip()]
    PRIORITY_STATES = [s.strip().upper() for s in os.getenv("PRIORITY_STATES", "NY,NJ,PA,CT,MA").split(",") if s.strip()]
    REQUEST_TIMEOUT = _env_int("REQUEST_TIMEOUT", 25)
    SLACK_TIMEOUT = _env_int("SLACK_TIMEOUT", 120)
    FILE_TIMEOUT = _env_int("FILE_TIMEOUT", 120)
    MAX_FILE_SIZE_MB = _env_int("MAX_FILE_SIZE_MB", 50)
    MAX_DOCS_PER_TENDER = _env_int("MAX_DOCS_PER_TENDER", 10)

    PAGE_SIZE = max(10, min(100, _env_int("PAGE_SIZE", 50)))
    MAX_RECORDS_PER_RUN = _env_int("MAX_RECORDS_PER_RUN", 2000)
    MAX_API_CALLS = _env_int("MAX_API_CALLS", 200)
    MIN_API_INTERVAL_SEC = _env_float("MIN_API_INTERVAL_SEC", 0.5)
    MAX_PAGES_TO_FETCH = _env_int("MAX_PAGES_TO_FETCH", 25)
    PAGES_PER_WAVE = _env_int("PAGES_PER_WAVE", 2)
    DATE_LOOKBACK_DAYS = _env_int("DATE_LOOKBACK_DAYS", 10)
    MAX_CONSECUTIVE_DUPLICATES = _env_int("MAX_CONSECUTIVE_DUPLICATES", 150)
    EMPTY_PAGE_LIMIT = _env_int("EMPTY_PAGE_LIMIT", 6)

    MAX_SUMMARY_CHARS = _env_int("MAX_SUMMARY_CHARS", 250)
    MAX_SUMMARY_SENTENCES = _env_int("MAX_SUMMARY_SENTENCES", 2)
    INCLUDE_EXTRA_FIELDS = _env_bool("INCLUDE_EXTRA_FIELDS", True)
    INCLUDE_MATCH_REASON = _env_bool("INCLUDE_MATCH_REASON", True)
    INCLUDE_JURISDICTION_METRIC = _env_bool("INCLUDE_JURISDICTION_METRIC", True)

    MIN_BUDGET = _env_int("MIN_BUDGET", 15000)
    MAX_BUDGET = _env_int("MAX_BUDGET", 500000)
    CEILING_FACTOR = _env_float("CEILING_FACTOR", 1.0)
    HARD_MAX_CEILING = _env_int("HARD_MAX_CEILING", 500000)
    MIN_DAYS_UNTIL_DEADLINE = _env_int("MIN_DAYS_UNTIL_DEADLINE", 14)
    MAX_DAYS_UNTIL_DEADLINE = _env_int("MAX_DAYS_UNTIL_DEADLINE", 60)
    ALLOW_REMOTE_FEDERAL = _env_bool("ALLOW_REMOTE_FEDERAL", False)

    EVAL_POLICY = os.getenv("EVAL_POLICY", "").strip() or (
        f"v18.1-{MIN_BUDGET}-{MAX_BUDGET}-c{CEILING_FACTOR}-d{MIN_DAYS_UNTIL_DEADLINE}-{MAX_DAYS_UNTIL_DEADLINE}"
    )
    DIRECTORY_MATCH_BONUS = _env_int("DIRECTORY_MATCH_BONUS", 5)
    PRIORITY_STATE_BONUS = _env_int("PRIORITY_STATE_BONUS", 3)

    HARD_EXCLUDE_WOSB = [
        "wosb", "edwosb", "women-owned", "women owned", "women's small business",
        "woman-owned", "woman owned", "100% mwbe", "100% mbe", "mwbe set-aside",
        "mbe set-aside", "mwbe only", "mbe only", "8(a)", "hubzone", "gsa hacs",
        "seaport-nxg", "its87", "non-profit only", "nonprofit only",
        "for-profit ineligible", "nonprofits only",
    ]
    PORTAL_VERIFY_SET_ASIDES = ["sdvosbc", "sba"]
    SKIP_NOTICE_TYPES = [
        "rfi", "request for information", "sources sought", "sources-sought",
        "presolicitation", "pre-solicitation", "market research", "draft rfp",
        "draft solicitation", "award notice", "contract closeout", "closeout",
        "board agenda", "school board minutes", "budget signal",
        "auction", "surplus sale", "sale of",
    ]
    SKIP_NOTICE_FULLTEXT = [
        "notice of intent", "intent to sole source", "sole source", "single source",
        "single feasible source", "brand name only", "authorized reseller", "nofo",
    ]
    SKIP_NOTICE_TYPE_ONLY = [
        "forecast", "special notice", "award notice", "award", "justification", "grant",
    ]
    LMS_RESCUE_TRIGGERS = ["sole source", "single source", "brand name only"]
    LMS_RESCUE_TITLE = [
        "learning management system", "lms", "elearning", "e-learning",
        "online tutoring", "etutoring",
    ]
    POSITIVE_LANES: Dict[str, List[str]] = {
        "OmniSmartLMS": [
            "learning management system", "lms", "elearning", "e-learning",
            "online tutoring", "etutoring", "scorm", "xapi",
            "elearning course development",
        ],
        "Custom Apps": [
            "custom software development", "custom application development",
            "custom database", "web portal", "legacy system modernization",
            "application modernization", "database modernization",
            "compliance database", "workflow automation", "track and trace",
            "intake portal", "licensing portal", "certification portal",
            "grant management portal", "constituent portal", "public records portal",
            "software development", "application development", "web application",
            "mobile app", "portal development", "citizen portal", "online portal",
            "it modernization", "document management", "records management",
            "case management", "permitting system", "licensing system",
            "grant management",
        ],
        "Web & WCAG": [
            "website redesign", "content migration",
            "website hosting and maintenance", "wcag", "wcag 2.1", "wcag 2.2",
            "ada website compliance", "ada compliance website",
            "section 508 remediation", "digital accessibility", "drupal",
            "wordpress", "mobile application development", "ui and ux redesign",
            "ui/ux redesign", "website development", "web development", "web design",
            "website hosting", "cms", "content management", "accessibility remediation",
            "section 508",
        ],
        "Data & API": [
            "electronic data transfer", "api integration", "api development",
            "systems integration", "middleware development", "data migration",
            "data pipeline", "etl", "analytics dashboard",
            "outcomes monitoring dashboard", "open data portal", "reporting portal",
            "data analytics", "system integration", "data platform", "data warehouse",
            "business intelligence", "analytics platform", "reporting system",
            "dashboard development",
        ],
        "Applied AI": [
            "ai chatbot", "self-service chatbot", "generative ai", "virtual assistant",
            "decision support", "decision support system", "document intelligence",
            "intelligent document processing", "retrieval-augmented generation",
            "ai pilot", "ai prototype", "predictive analytics", "ai workflow",
            "artificial intelligence", "machine learning", "chatbot", "ai solution",
        ],
        "Cloud/QA/IT Training": [
            "full-stack development", "agile software development", "cloud-native",
            "qa automation", "automated software testing",
            "software maintenance and support", "power bi training",
            "applied ai workshop", "computer science educator training",
            "computer science training", "cybersecurity awareness training",
            "data analytics training", "cloud migration", "cloud hosting",
            "software testing", "software support", "cybersecurity training",
            "it training", "python training", "ai training",
        ],
    }
    TRAINING_KEYWORDS = [
        "power bi training", "applied ai workshop", "computer science educator training",
        "computer science training", "cybersecurity awareness training",
        "data analytics training", "learning management system", "lms", "elearning",
        "e-learning", "online tutoring", "etutoring", "scorm", "xapi",
        "elearning course development", "cybersecurity training", "it training",
        "python training", "ai training",
    ]
    SECURITY_OPS_TERMS = [
        "tx-ramp level ii", "tx-ramp level 2", "fedramp", "govramp", "top secret",
        "facility clearance", "soc 2 type 2", "soc 2 type ii", "$25m cyber",
        "$25,000,000 cyber", "hard mail only", "sealed mail only", "hard copy only",
        "no electronic submissions",
        "secretary of state registration required at submission",
    ]
    COTS_TERMS = [
        "cmms", "fmis", "rmis", "cad/avl", "scada", "cadd", "emr", "ehr",
        "electronic health", "judicial case management", "esri utility network",
        "hospital competency", "space occupancy", "prison pharmacy", "medicaid i-dd",
        "broadcast mam", "mobile ad attribution", "treasury management",
        "fleet management", "no custom development",
        "custom development will not be considered", "cots only",
        "commercial off-the-shelf only",
    ]
    OEM_ERATE_TERMS = [
        "cisco", "rubrik", "atlassian", "microsoft unified", "clearview",
        "magnet forensics", "wabco", "civicplus", "altera", "e-rate", "erate",
        "usac", "form 470",
    ]
    ERATE_CONTEXT_TERMS = [
        "e-rate", "erate", "usac", "internal connections", "switches", "cabling",
        "wireless access", "broadband", "telecom",
    ]
    HARDWARE_PHRASES = [
        "microsoft surface", "surface pro", "surface laptop", "firewall equipment",
        "network switches", "wireless access points", "battery backup", "ipad",
        "ipads", "printers", "audio visual", "avoip", "kiosks", "drones",
        "robotics supplies", "laptops", "desktops", "chromebooks", "monitors",
        "toner", "cabling",
    ]
    CLINICAL_K12_PHRASES = [
        "dialectical behavior", "physical restraint", "seclusion and timeout",
        "early literacy", "reading intervention", "k-12 reading",
        "gifted and talented", "probation officer", "adult protective",
        "guardianship", "arc-pa",
    ]
    TITLE_TRADE_TERMS = [
        "construction", "roof replacement", "roofing", "roof", "surveying",
        "pharmacy", "dental", "legal services", "security guards", "armed guards",
        "guard services", "hvac", "boiler", "chiller", "paving", "asphalt",
        "concrete", "plumbing", "excavation", "demolition", "sewer", "wastewater",
        "stormwater", "water main", "bridge", "highway", "sidewalk", "elevator",
        "fencing", "painting", "masonry", "carpentry", "flooring", "switchgear",
        "generator", "vehicles", "trucks", "school bus", "transit bus",
        "ambulance", "tractor", "furniture", "uniforms", "janitorial",
        "custodial", "landscaping", "mowing", "tree removal",
    ]
    NOISE_TERMS = [
        "staking", "brownfields", "snow removal", "road salt", "dining",
        "food service", "cafeteria", "meals", "snacks", "concession", "surplus",
        "auction", "nitrogen", "trailer", "tree corridor", "mural",
        "advertising agency", "insurance broker", "rate study", "ammunition",
    ]
    BUDGET_INSURANCE_TERMS = [
        "insurance", "liability", "bond", "bonding", "coverage", "umbrella",
        "workers comp", "errors and omissions", "indemnif", "policy limit", "surety",
        "annual operating budget", "general fund",
    ]
    BUDGET_CONTEXT_TERMS = [
        "budget", "estimated", "estimate", "value", "not to exceed", "nte",
        "ceiling", "funding", "allocation", "award", "contract", "cost",
        "price", "total", "spend",
    ]
    FEDERAL_AGENCY_PATTERNS = [
        "u.s. department of", "united states department of", "department of defense",
        "dod", "navsea", "nswc", "uscg", "coast guard", "veterans affairs",
        "va tac", "tsa", "u.s. treasury", "defense logistics agency", "dla",
        "defense health agency", "dha", "hanscom afb", "air force", "u.s. army",
        "u.s. navy", "ice ", "homeland security", "gsa", "epa", "nsf", "usaid",
    ]
    SOFTWARE_DELIVERY = [
        kw for kws in POSITIVE_LANES.values() for kw in kws
    ]
    TITLE_DELIVERY = SOFTWARE_DELIVERY[:]
    EXPLICIT_SW_RESCUE = LMS_RESCUE_TITLE[:]
    NON_IT_TRADE_TERMS = TITLE_TRADE_TERMS[:]
    REMOTE_TERMS = [
        "remote", "virtual", "online", "telework", "off-site", "offsite", "cloud-based",
        "cloud hosted", "vendor-hosted", "contractor-hosted", "contractor facility",
        "contractor's facility", "work from home", "anywhere in the u.s", "nationwide",
        "saas", "software as a service",
    ]

    CITY_OVERRIDES: Dict[str, str] = {
        "west new york": "NJ", "east newark": "NJ", "newark": "NJ", "jersey city": "NJ",
        "atlantic city": "NJ", "new brunswick": "NJ", "new rochelle": "NY", "new york city": "NY",
    }

    CITY_STATE: Dict[str, str] = {}
    _NY = [
        "Jackson Heights", "Elmhurst", "Woodside", "East Elmhurst", "Corona", "Sunnyside",
        "Rego Park", "Maspeth", "Astoria", "Flushing", "Forest Hills", "Ridgewood",
        "Long Island City", "Bayside", "Jamaica", "Whitestone", "Great Neck", "Mount Vernon",
        "Mt Vernon", "New Rochelle", "Yonkers", "Mineola", "Garden City", "White Plains",
        "Poughkeepsie", "Kingston", "Albany", "Troy", "Binghamton", "Schenectady", "Utica",
        "Syracuse", "Rochester", "Buffalo", "Ithaca", "Saratoga Springs", "Newburgh",
        "Middletown", "Hempstead", "Brookhaven", "Islip", "Oyster Bay", "Babylon",
        "Huntington", "Smithtown", "Riverhead", "Southampton", "Nassau County",
        "Suffolk County", "Westchester County", "Rockland County", "Dutchess County",
        "Orange County", "Ulster County", "Erie County", "Monroe County", "Onondaga County",
        "Albany County", "Oneida County", "Broome County", "Saratoga County", "Warren County",
        "Madison County", "Greenpoint", "Williamsburg", "Bedford-Stuyvesant", "Crown Heights",
        "Bay Ridge", "Park Slope", "Coney Island", "Brooklyn Heights", "DUMBO", "Bushwick",
        "Upper East Side", "Midtown Manhattan", "Harlem", "East Village", "Upper West Side",
        "Greenwich Village", "SoHo", "Washington Heights", "Financial District", "Inwood",
        "Mott Haven", "South Bronx", "Fordham", "Riverdale", "Pelham Bay", "Throggs Neck",
        "Queens", "Brooklyn", "Manhattan", "Bronx", "Staten Island", "New York City", "New York",
    ]
    _NJ = [
        "Weehawken", "West New York", "Hoboken", "Union City", "North Bergen", "Fort Lee",
        "Jersey City", "Secaucus", "Hackensack", "Bayonne", "Kearny", "Harrison", "Belleville",
        "Passaic", "Newark", "Nutley", "Bloomfield", "Clifton", "East Orange", "Montclair",
        "Elizabeth", "Orange", "West Orange", "Paterson", "Verona", "South Orange", "Maplewood",
        "Caldwell", "Millburn", "Livingston", "Edison", "New Brunswick", "Princeton",
        "Trenton", "Camden", "Cherry Hill", "Atlantic City", "Toms River", "Woodbridge",
        "Hamilton", "Parsippany", "Wayne", "Irvington", "Vineland", "Scotch Plains",
        "Morristown", "Freehold", "Somerville", "Flemington", "Bergen County", "Essex County",
        "Hudson County", "Middlesex County", "Monmouth County", "Morris County",
        "Passaic County", "Union County", "Mercer County", "Camden County", "Burlington County",
        "Somerset County",
    ]
    _PA = [
        "Easton", "Bethlehem", "Allentown", "Norristown", "Chester", "Scranton", "Wilkes-Barre",
        "Reading", "Lancaster", "York", "Harrisburg", "King of Prussia", "Philadelphia",
        "Pittsburgh", "Erie", "State College", "Doylestown", "Media", "West Chester",
        "Bucks County", "Montgomery County", "Delaware County", "Chester County",
        "Allegheny County", "Lehigh County", "Northampton County", "Dauphin County",
        "Lancaster County", "York County", "Berks County", "Luzerne County", "Lackawanna County",
    ]
    for _c in _NY:
        CITY_STATE[_c] = "NY"
    for _c in _NJ:
        CITY_STATE[_c] = "NJ"
    for _c in _PA:
        CITY_STATE[_c] = "PA"


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

_EMAIL_RE = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d{1,3}[-.\s])?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)")


class StateStore:
    def __init__(self, db_path: str):
        self.db_path = db_path
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        try:
            self._connect_and_init()
            self.prune_stale_daily_ids()
            self.count()
        except sqlite3.DatabaseError:
            logger.warning("State DB corrupted; rebuilding fresh.")
            self._rebuild()

    def _connect_and_init(self) -> None:
        self.conn = sqlite3.connect(self.db_path, timeout=10.0)
        try:
            self.conn.execute("PRAGMA journal_mode=WAL;")
            self.conn.execute("PRAGMA synchronous=NORMAL;")
        except sqlite3.DatabaseError:
            pass
        self.conn.execute("PRAGMA busy_timeout=5000;")
        self.conn.execute("CREATE TABLE IF NOT EXISTS seen_ids (id TEXT PRIMARY KEY)")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS stream_cursors ("
            "stream_key TEXT PRIMARY KEY, "
            "next_page INTEGER NOT NULL, "
            "updated_at TEXT NOT NULL)"
        )
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS discovered_contacts ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "name TEXT NOT NULL DEFAULT '', "
            "email TEXT NOT NULL DEFAULT '', "
            "email_norm TEXT NOT NULL DEFAULT '', "
            "email_valid INTEGER NOT NULL DEFAULT 0, "
            "email_domain TEXT NOT NULL DEFAULT '', "
            "phone TEXT NOT NULL DEFAULT '', "
            "agency_raw TEXT NOT NULL DEFAULT '', "
            "agency_norm TEXT NOT NULL DEFAULT '', "
            "contact_key TEXT NOT NULL, "
            "state_abbr TEXT NOT NULL DEFAULT '', "
            "is_generic_inbox INTEGER NOT NULL DEFAULT 0, "
            "source_url TEXT NOT NULL DEFAULT '', "
            "created_at TEXT NOT NULL, "
            "UNIQUE(contact_key, agency_norm))"
        )
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(discovered_contacts)")}
        if "state_abbr" not in columns:
            self.conn.execute("ALTER TABLE discovered_contacts ADD COLUMN state_abbr TEXT NOT NULL DEFAULT ''")
        self.conn.commit()

    def prune_stale_daily_ids(self) -> None:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        for prefix in ("dtf:", "exh:day:", "alert:"):
            self.conn.execute(
                "DELETE FROM seen_ids WHERE id >= ? AND id < ?",
                (prefix + "0", f"{prefix}{today}:"),
            )
        self.conn.commit()

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM seen_ids").fetchone()[0]

    def get_cursor(self, stream_key: str) -> int:
        try:
            row = self.conn.execute(
                "SELECT next_page FROM stream_cursors WHERE stream_key = ?", (stream_key,)
            ).fetchone()
            return max(2, int(row[0])) if row else 2
        except (sqlite3.DatabaseError, TypeError, ValueError):
            return 2

    def set_cursor(self, stream_key: str, next_page: int) -> None:
        now_s = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            self.conn.execute(
                "INSERT OR REPLACE INTO stream_cursors (stream_key, next_page, updated_at) "
                "VALUES (?, ?, ?)",
                (stream_key, max(2, int(next_page)), now_s),
            )
            self.conn.commit()
        except sqlite3.DatabaseError as e:
            logger.warning("Cursor update skipped: %s", _redact_secrets(e))

    def is_seen_any(self, ids: List[str]) -> bool:
        clean_ids = [i for i in ids if i]
        if not clean_ids:
            return False
        ph = ",".join("?" * len(clean_ids))
        try:
            return (
                self.conn.execute(
                    f"SELECT 1 FROM seen_ids WHERE id IN ({ph}) LIMIT 1", clean_ids
                ).fetchone()
                is not None
            )
        except sqlite3.DatabaseError:
            logger.critical("State read failed; rebuilding, failing open.")
            self._rebuild()
            return False

    def mark_seen(self, ids: List[str], checkpoint: bool = False, commit: bool = True) -> None:
        clean_ids = [i for i in ids if i]
        if not clean_ids:
            return
        try:
            self._insert(clean_ids, checkpoint=checkpoint, commit=commit)
        except sqlite3.DatabaseError:
            logger.critical("State write failed; rebuilding, retrying once.")
            self._rebuild()
            self._insert(clean_ids, checkpoint=checkpoint, commit=commit)

    def _insert(self, ids: List[str], checkpoint: bool = False, commit: bool = True) -> None:
        self.conn.executemany("INSERT OR IGNORE INTO seen_ids (id) VALUES (?)", [(i,) for i in ids])
        if commit:
            self.conn.commit()
        if checkpoint and commit:
            try:
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except sqlite3.DatabaseError:
                pass

    def save_discovered_contact(
        self,
        name: str,
        email: str,
        phone: str,
        agency_raw: str,
        source_url: str,
        state_abbr: str = "",
    ) -> None:
        agency_norm = normalize_agency_key(agency_raw or "")
        if not agency_norm:
            return

        email = (email or "").strip().lower()
        email_valid = int(bool(email and _EMAIL_RE.fullmatch(email)))
        email_norm = email if email_valid else ""
        email_domain = email_norm.split("@", 1)[1] if "@" in email_norm else ""

        phone = (phone or "").strip()
        phone_digits = re.sub(r"\D", "", phone)
        if len(phone_digits) == 11 and phone_digits.startswith("1"):
            phone_digits = phone_digits[1:]
        if len(phone_digits) == 10:
            phone = f"{phone_digits[:3]}-{phone_digits[3:6]}-{phone_digits[6:]}"

        contact_key = email_norm or phone_digits
        if not contact_key:
            return

        generic_prefixes = {
            "purchasing", "procurement", "bids", "bid", "gbids", "rfp", "proposals",
            "contracts", "solicitations", "vendor", "clerk", "finance", "info", "admin",
        }
        local = email_norm.split("@", 1)[0] if email_norm else ""
        local_tokens = [tok for tok in re.split(r"[^a-z0-9]+", local) if tok]
        context = f"{name or ''} {agency_raw or ''}".lower()
        is_generic = any(local.startswith(p) or p in local_tokens for p in generic_prefixes) or any(
            re.search(rf"\b{re.escape(p)}\b", context) for p in generic_prefixes
        )

        now_s = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.conn.execute(
            """
            INSERT OR IGNORE INTO discovered_contacts (
                name, email, email_norm, email_valid, email_domain, phone,
                agency_raw, agency_norm, contact_key, state_abbr, is_generic_inbox, source_url, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                (name or "").strip(),
                email_norm if email_valid else "",
                email_norm,
                email_valid,
                email_domain,
                phone,
                (agency_raw or "").strip(),
                agency_norm,
                contact_key,
                (state_abbr or "").strip().upper(),
                1 if is_generic else 0,
                (source_url or "").strip(),
                now_s,
            ),
        )
        self.conn.commit()

    def load_discovered_contacts(self) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT
                name, email, email_norm, email_valid, email_domain, phone,
                agency_raw, agency_norm, is_generic_inbox, state_abbr
            FROM discovered_contacts
            ORDER BY id ASC
            """
        ).fetchall()
        out: List[Dict[str, Any]] = []
        for row in rows:
            out.append(
                {
                    "name": row[0] or "",
                    "email": row[1] or "",
                    "email_norm": row[2] or "",
                    "email_valid": int(row[3] or 0),
                    "email_domain": row[4] or "",
                    "phone": row[5] or "",
                    "agency_raw": row[6] or "",
                    "agency_norm": row[7] or "",
                    "is_generic_inbox": int(row[8] or 0),
                    "state_abbr": row[9] or "",
                }
            )
        return out

    def flush(self) -> None:
        try:
            self.conn.commit()
        except sqlite3.DatabaseError as e:
            logger.warning("State flush skipped: %s", _redact_secrets(e))

    def _rebuild(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass
        try:
            os.replace(self.db_path, f"{self.db_path}.corrupt-{int(time.time())}")
        except OSError:
            pass
        self._connect_and_init()

    def close(self) -> None:
        try:
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            self.conn.close()
        except Exception:
            pass


class DataCleaner:
    INVALID_VALUES = {
        "none", "n/a", "na", "null", "", "0", "not provided", "not disclosed",
        "not specified", "unknown", "solicitation", "rfp", "ifb", "rfq",
        "notice", "tbd", "tba", "to be determined", "to be announced", "unspecified",
    }
    DATE_FORMATS = (
        "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%m/%d/%Y",
        "%m/%d/%Y %H:%M", "%m/%d/%Y %I:%M %p", "%d-%b-%Y",
    )
    DATE_ONLY_FORMATS = {"%Y-%m-%d", "%m/%d/%Y", "%d-%b-%Y"}
    BASE_URL = "https://www.highergov.com/contract-opportunity/"

    _WORK_DETAILS_SPLIT_RE = re.compile(
        r"\b(?:work\s+details|scope\s+of\s+work|key\s+requirements|deliverables|project\s+details)\s*:?\s*",
        re.I,
    )
    _LEADING_SECTION_RE = re.compile(
        r"^(?:background|summary|project\s+summary|overview|project\s+overview|description|"
        r"general\s+information|introduction|purpose|objective|scope)\s*:?\s+",
        re.I,
    )
    _BOILERPLATE_PREFIX_RE = re.compile(
        r"^(?:notice\s+is\s+hereby\s+given\s+that\s+|this\s+is\s+a\s+combined\s+synopsis/solicitation[^.]*\.\s*|"
        r"request\s+for\s+(?:proposals?|quotes?|qualifications?|bids?)\s*(?:\([^)]*\))?\s*[-:]?\s*)",
        re.I,
    )
    _SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9])")

    @staticmethod
    def display_text(s: Any) -> str:
        clean = re.sub(r"<[^>]+>", " ", str(s or ""))
        return re.sub(r"\s+", " ", html.unescape(clean)).strip()

    @staticmethod
    def unwrap_text(
        val: Any,
        preferred_keys: Tuple[str, ...] = ("description", "name", "title", "type", "code"),
        max_parts: int = 1,
    ) -> str:
        if val is None or isinstance(val, bool):
            return ""
        if isinstance(val, dict):
            parts = [
                DataCleaner.display_text(val.get(k))
                for k in preferred_keys
                if val.get(k) and not isinstance(val.get(k), (dict, list, bool))
            ]
            parts = list(dict.fromkeys(p for p in parts if p))
            return " - ".join(parts[: max(1, max_parts)])
        if isinstance(val, list):
            items = [DataCleaner.unwrap_text(x, preferred_keys, max_parts=max_parts) for x in val]
            return ", ".join(x for x in items if x)
        return DataCleaner.display_text(val)

    @staticmethod
    def is_valid(value: Any) -> bool:
        if value is None or isinstance(value, bool):
            return False
        if isinstance(value, (dict, list)):
            s = DataCleaner.unwrap_text(value).lower()
            return bool(s) and s not in DataCleaner.INVALID_VALUES
        raw = str(value).strip().lower()
        if (raw.startswith("{") and raw.endswith("}")) or (raw.startswith("[") and raw.endswith("]")):
            return False
        s = DataCleaner.display_text(value).lower()
        if not s or s in DataCleaner.INVALID_VALUES:
            return False
        if len(s.split()) == 1 and s in {"solicitation", "rfp", "ifb", "rfq", "notice", "contract", "award"}:
            return False
        return True

    @staticmethod
    def normalize_text(s: Any) -> str:
        return re.sub(r"[^a-z0-9]+", "", html.unescape(str(s or "")).lower())

    @staticmethod
    def escape_for_slack(text: Any) -> str:
        return (
            str(text or "")
            .replace("|", "/")
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )

    @staticmethod
    def notice_type_text(item: Dict[str, Any]) -> str:
        for k in ("opportunity_type", "notice_type", "type"):
            v = item.get(k)
            if v is None:
                continue
            t = DataCleaner.unwrap_text(v, ("type", "description", "name", "title"), max_parts=1)
            if t and t.lower() not in {"none", "null", "n/a", "unknown"}:
                return t
        return ""

    @staticmethod
    def set_aside_text(item: Dict[str, Any]) -> str:
        for k in ("set_aside", "type_of_set_aside", "set_aside_type"):
            v = item.get(k)
            if v is None:
                continue
            t = DataCleaner.unwrap_text(v, ("description", "name", "title", "code"), max_parts=1)
            if t and t.lower() not in {"none", "null", "n/a", "unknown"}:
                return t
        return ""

    @staticmethod
    def get_item_naics(item: Dict[str, Any]) -> List[str]:
        vals: List[str] = []
        for k in (
            "naics_code", "naics", "primary_naics_code", "primary_naics",
            "naics_codes", "naics_code_list", "naics_list",
        ):
            v = item.get(k)
            if v is None:
                continue
            if isinstance(v, (list, tuple)):
                for x in v:
                    if isinstance(x, dict):
                        vals.extend(str(dv) for dv in x.values())
                    else:
                        vals.append(str(x))
            elif isinstance(v, dict):
                vals.extend(str(x) for x in v.values())
            else:
                vals.append(str(v))
        codes: List[str] = []
        for s in vals:
            for c in re.findall(r"\b(\d{6})\b", s):
                if c not in codes:
                    codes.append(c)
        return codes

    @staticmethod
    def topic_variants(item: Dict[str, Any]) -> List[str]:
        title = DataCleaner.display_text(item.get("title"))
        agency = DataCleaner.clean_agency(item)
        sol = DataCleaner.clean_solicitation_id(item)
        out: List[str] = []
        if title:
            nt = DataCleaner.normalize_text(title)
            if len(nt) >= 24:
                out.append(nt[:160])
            if agency:
                comb = DataCleaner.normalize_text(f"{agency} {title}")
                if len(comb) >= 24:
                    out.append(comb[:160])
        if sol and agency:
            sol_key = DataCleaner.normalize_text(f"sol:{agency}:{sol}")
            if len(sol_key) >= 12:
                out.append(sol_key)
        return out

    @staticmethod
    def get_candidate_ids(item: Dict[str, Any]) -> List[str]:
        cands: List[str] = []
        seen: Set[str] = set()

        def add(c: str) -> None:
            if c and c not in seen:
                seen.add(c)
                cands.append(c)

        for k in ("opportunity_id", "opportunity_key", "opp_key", "key", "highergov_id"):
            v = item.get(k)
            if DataCleaner.is_valid(v) and not isinstance(v, (dict, list)):
                raw = str(v).strip()
                add(raw)
                add(raw.lower())
                add("id:" + raw)
                add("id:" + raw.lower())

        agency = DataCleaner.clean_agency(item) or ""
        agency_norm = DataCleaner.normalize_text(agency)

        for nk in ("notice_id", "source_id"):
            nid = item.get(nk)
            if DataCleaner.is_valid(nid) and not isinstance(nid, (dict, list)):
                raw_nid = str(nid).strip()
                if len(raw_nid) >= 20:
                    add("id:" + raw_nid.lower())
                elif agency_norm:
                    add("nid:" + hashlib.md5(f"{agency_norm}|{raw_nid.lower()}".encode()).hexdigest())

        sol_num = DataCleaner.clean_solicitation_id(item)
        if sol_num and agency_norm:
            add("sol:" + hashlib.md5(DataCleaner.normalize_text(f"{agency}|{sol_num}").encode()).hexdigest())

        url = DataCleaner.build_highergov_url(item)
        title = DataCleaner.display_text(item.get("title"))
        if url != DataCleaner.BASE_URL and "?search=" not in url:
            add("url:" + hashlib.md5(url.encode()).hexdigest())
            add(hashlib.md5(f"{url}|{title}".encode()).hexdigest())

        nt = DataCleaner.normalize_text(title)
        if title and (agency_norm or sol_num):
            fp = "|".join([
                nt,
                agency_norm,
                DataCleaner.normalize_text(sol_num or ""),
                str(DataCleaner.deadline_raw(item) or "")[:10],
            ])
            add("fp:" + hashlib.md5(fp.encode()).hexdigest())
        if len(nt) >= 30 and agency_norm:
            loc_state = RelevanceScorer.location_state(DataCleaner.clean_location(item) or "") or ""
            if loc_state:
                add("tfp:" + hashlib.md5(f"{nt}|{agency_norm}|{loc_state}".encode()).hexdigest())
            add("afp:" + hashlib.md5(f"{nt}|{agency_norm}".encode()).hexdigest())
        return cands

    @staticmethod
    def get_eval_id(source: str, item: Dict[str, Any], cands: List[str]) -> str:
        base = cands[0] if cands else ""
        loc = DataCleaner.normalize_text(DataCleaner.clean_location(item) or "")
        est = DataCleaner.clean_est_value(item) or ""
        nt = DataCleaner.normalize_text(DataCleaner.notice_type_text(item))
        sa = DataCleaner.normalize_text(DataCleaner.set_aside_text(item))
        due = str(DataCleaner.deadline_raw(item) or "")[:10]
        raw_sig = f"{source}|{base}|{loc}|{est}|{nt}|{sa}|{due}|{Config.EVAL_POLICY}"
        return "eval:" + hashlib.md5(raw_sig.encode()).hexdigest()

    @staticmethod
    def get_window_id(cands: List[str]) -> str:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return f"dtf:{today}:" + hashlib.md5((cands[0] if cands else "").encode()).hexdigest()

    @staticmethod
    def get_exhausted_id(stream_key: str, permanent: bool = False) -> str:
        digest = hashlib.md5(stream_key.encode()).hexdigest()
        if permanent:
            return f"exh:perm:{digest}"
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return f"exh:day:{today}:{digest}"

    @staticmethod
    def _from_epoch(v: float) -> Optional[datetime]:
        try:
            ts = v / 1000.0 if v > 1e11 else v
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None

    @staticmethod
    def parse_date(raw: Any) -> Optional[datetime]:
        if raw is None or isinstance(raw, bool):
            return None
        if isinstance(raw, (int, float)):
            return DataCleaner._from_epoch(float(raw))
        s = str(raw).strip()
        if not s:
            return None
        if s.isdigit() and len(s) in (10, 13):
            return DataCleaner._from_epoch(float(s))
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                return dt.astimezone(timezone.utc)
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
                dt = dt.replace(hour=23, minute=59, second=59, tzinfo=EASTERN_TZ)
            else:
                dt = dt.replace(tzinfo=EASTERN_TZ)
            return dt.astimezone(timezone.utc)
        except ValueError:
            pass
        for f in DataCleaner.DATE_FORMATS:
            try:
                dt = datetime.strptime(s, f)
                if f in DataCleaner.DATE_ONLY_FORMATS:
                    dt = dt.replace(hour=23, minute=59, second=59, tzinfo=EASTERN_TZ)
                else:
                    dt = dt.replace(tzinfo=EASTERN_TZ)
                return dt.astimezone(timezone.utc)
            except ValueError:
                continue
        return None

    @staticmethod
    def deadline_raw(item: Dict[str, Any]) -> Any:
        return (
            item.get("due_date")
            or item.get("response_deadline")
            or item.get("response_date")
            or item.get("deadline_date")
            or item.get("close_date")
            or item.get("closing_date")
        )

    @staticmethod
    def is_expired(item: Dict[str, Any]) -> bool:
        status = str(item.get("status") or "").strip().lower()
        if status in {"closed", "archived", "cancelled", "canceled", "awarded", "inactive"}:
            return True
        if item.get("is_active") is False:
            return True
        dt = DataCleaner.parse_date(DataCleaner.deadline_raw(item))
        return dt < datetime.now(timezone.utc) if dt else False

    @staticmethod
    def slugify(t: Any) -> str:
        return re.sub(r"[-\s]+", "-", re.sub(r"[^\w\s-]", "", str(t)).strip().lower())

    @staticmethod
    def build_highergov_url(item: Dict[str, Any]) -> str:
        for f in ("path", "opportunity_path", "ui_url", "highergov_url", "url", "link"):
            v = item.get(f)
            if DataCleaner.is_valid(v) and not isinstance(v, (dict, list)):
                vs = str(v).strip()
                if vs.startswith("http"):
                    if "highergov.com" in vs or f in ("url", "link"):
                        return vs
                elif vs.startswith("/"):
                    return "https://www.highergov.com" + vs
                else:
                    return "https://www.highergov.com/" + vs
        key = (
            item.get("key")
            or item.get("opportunity_key")
            or item.get("opp_key")
            or item.get("highergov_id")
            or item.get("opportunity_id")
            or item.get("id")
        )
        title = item.get("title") or ""
        if DataCleaner.is_valid(key) and not isinstance(key, (dict, list)):
            ks = str(key).strip().lower()
            if title:
                ts = DataCleaner.slugify(title)[:60].strip("-")
                if ts:
                    return f"https://www.highergov.com/contract-opportunity/{ts}-{ks}/"
            return f"https://www.highergov.com/contract-opportunity/{ks}/"
        sol = DataCleaner.clean_solicitation_id(item)
        if sol:
            return "https://www.highergov.com/contract-opportunity/?search=" + quote_plus(sol)
        if title:
            return "https://www.highergov.com/contract-opportunity/?search=" + quote_plus(str(title))
        return DataCleaner.BASE_URL

    @staticmethod
    def clean_agency(item: Dict[str, Any]) -> Optional[str]:
        a = (
            item.get("agency_name")
            or item.get("agency")
            or item.get("department")
            or item.get("posted_agency")
            or item.get("buyer_name")
            or item.get("organization")
        )
        if isinstance(a, dict):
            a = a.get("agency_name") or a.get("name") or a.get("title")
        if not DataCleaner.is_valid(a):
            return None
        return DataCleaner.display_text(a) or None

    @staticmethod
    def clean_location(item: Dict[str, Any]) -> Optional[str]:
        loc = item.get("place_of_performance") or item.get("pop_location") or item.get("location")
        if isinstance(loc, list) and loc and isinstance(loc[0], dict):
            loc = loc[0]
        if isinstance(loc, dict):
            raw_parts = [loc.get("city"), loc.get("state"), loc.get("country")]
            parts = [DataCleaner.unwrap_text(p, ("code", "name", "title"), max_parts=1) for p in raw_parts]
            parts = [p for p in parts if p and p.lower() not in DataCleaner.INVALID_VALUES]
            if parts:
                return ", ".join(parts)
        elif DataCleaner.is_valid(loc):
            return DataCleaner.display_text(loc)

        city = DataCleaner.unwrap_text(item.get("pop_city") or item.get("city"), ("name", "code"), max_parts=1)
        state = DataCleaner.unwrap_text(item.get("pop_state") or item.get("state"), ("code", "name"), max_parts=1)
        country = DataCleaner.unwrap_text(item.get("pop_country") or item.get("country"), ("code", "name"), max_parts=1)
        parts = [p for p in (city, state, country) if p and p.lower() not in DataCleaner.INVALID_VALUES]
        return ", ".join(parts) if parts else None

    @staticmethod
    def _parse_contact_obj(raw: Any) -> Any:
        if isinstance(raw, (dict, list)):
            return raw
        if isinstance(raw, str) and ("{" in raw or "[" in raw):
            try:
                return ast.literal_eval(raw)
            except Exception:
                try:
                    return json.loads(raw.replace("'", '"'))
                except Exception:
                    return None
        return None

    @staticmethod
    def _extract_phone(val: Any, explicit_phone_field: bool = False) -> Optional[str]:
        s = DataCleaner.display_text(val)
        if not s:
            return None
        m = _PHONE_RE.search(s)
        if m:
            return m.group(0)
        if explicit_phone_field:
            digits = re.sub(r"\D", "", s)
            if len(digits) == 11 and digits.startswith("1"):
                digits = digits[1:]
            if len(digits) == 10:
                return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"
        return None

    @staticmethod
    def clean_contact(item: Dict[str, Any]) -> Optional[str]:
        name = title = email = phone = None
        for k in ("primary_contact_name", "contact_name", "point_of_contact_name"):
            v = item.get(k)
            if DataCleaner.is_valid(v) and not isinstance(v, (dict, list)) and not str(v).strip().startswith("{"):
                name = DataCleaner.display_text(v)
                break
        for k in ("primary_contact_title", "contact_title", "point_of_contact_title"):
            v = item.get(k)
            if DataCleaner.is_valid(v) and not isinstance(v, (dict, list)) and not str(v).strip().startswith("{"):
                title = DataCleaner.display_text(v)
                break
        for k in ("primary_contact_email", "contact_email", "point_of_contact_email"):
            v = item.get(k)
            if DataCleaner.is_valid(v):
                m = _EMAIL_RE.search(str(v))
                if m:
                    email = m.group(0)
                    break
        for k in ("primary_contact_phone", "contact_phone", "point_of_contact_phone"):
            v = item.get(k)
            if DataCleaner.is_valid(v):
                p = DataCleaner._extract_phone(v, explicit_phone_field=True)
                if p:
                    phone = p
                    break

        stack: List[Tuple[Any, int]] = []
        for f in ("primary_contact", "contact", "contacts", "point_of_contact"):
            parsed = DataCleaner._parse_contact_obj(item.get(f))
            if parsed:
                stack.append((parsed, 0))
        while stack:
            obj, d = stack.pop()
            if d > 3:
                continue
            if isinstance(obj, dict):
                if not name:
                    first = DataCleaner.display_text(obj.get("contact_first_name") or obj.get("first_name") or "")
                    last = DataCleaner.display_text(obj.get("contact_last_name") or obj.get("last_name") or "")
                    dn = obj.get("contact_name") or obj.get("full_name") or obj.get("name") or f"{first} {last}".strip()
                    if DataCleaner.is_valid(dn) and not str(dn).strip().startswith("{"):
                        name = DataCleaner.display_text(dn)
                if not title:
                    dt = obj.get("contact_title") or obj.get("title") or obj.get("role")
                    if DataCleaner.is_valid(dt) and not str(dt).strip().startswith("{"):
                        title = DataCleaner.display_text(dt)
                for k, v in obj.items():
                    kl = str(k).lower()
                    if isinstance(v, (str, int, float)) and not isinstance(v, bool):
                        sv = str(v)
                        if not email and "@" in sv:
                            m = _EMAIL_RE.search(sv)
                            if m:
                                email = m.group(0)
                        if not phone:
                            is_phone_key = "phone" in kl or "tel" in kl
                            if is_phone_key or any(c in sv for c in "()-. "):
                                p = DataCleaner._extract_phone(sv, explicit_phone_field=is_phone_key)
                                if p:
                                    phone = p
                    elif isinstance(v, (dict, list)):
                        stack.append((v, d + 1))
            elif isinstance(obj, list):
                for v in reversed(obj):
                    if isinstance(v, (dict, list)):
                        stack.append((v, d + 1))

        ident = " - ".join([p for p in (name, title) if p and len(p) < 90])
        methods = [m for m in (email, phone) if m]
        if ident and methods:
            return f"{ident} ({', '.join(methods)})"
        if ident:
            return ident
        return ", ".join(methods) if methods else None

    @staticmethod
    def clean_due_date(item: Dict[str, Any]) -> Optional[str]:
        raw = DataCleaner.deadline_raw(item)
        if not DataCleaner.is_valid(raw):
            return None
        dt = DataCleaner.parse_date(raw)
        return dt.astimezone(EASTERN_TZ).strftime("%d-%b-%Y") if dt else str(raw)[:10]

    @classmethod
    def _condense_summary_text(cls, raw_text: str, max_chars: int, max_sentences: int) -> str:
        t = cls.display_text(raw_text)
        if not t:
            return ""
        t = re.sub(r"https?://\S+", "", t)

        parts = cls._WORK_DETAILS_SPLIT_RE.split(t, maxsplit=1)
        bg = cls._LEADING_SECTION_RE.sub("", parts[0]).strip(" -•*:\t")
        if len(parts) > 1:
            wd = parts[1].strip(" -•*:\t")
            wd_first = re.split(r"\s+[-•*]\s+", wd, maxsplit=1)[0].strip()
            if len(bg) >= 75:
                t = bg
            elif bg and wd_first:
                t = f"{bg.rstrip('.')}. {wd_first}".strip()
            else:
                t = bg or wd_first
        else:
            t = bg

        t = cls._LEADING_SECTION_RE.sub("", t)
        t = cls._BOILERPLATE_PREFIX_RE.sub("", t)
        t = re.sub(r"\s*[-•*]\s+", " ", t)
        t = re.sub(r"\s+", " ", t).strip(" -•*:\t")
        if not t:
            return ""

        sentences = [s.strip() for s in cls._SENTENCE_SPLIT_RE.split(t) if len(s.strip()) >= 15]
        if sentences:
            chosen: List[str] = []
            for s in sentences:
                sl = s.lower()
                if any(bp in sl for bp in ("see attached", "refer to attached", "questions must be submitted")):
                    continue
                cand = " ".join(chosen + [s])
                if not chosen:
                    chosen.append(s)
                    if len(s) >= max_chars or len(chosen) >= max_sentences:
                        break
                elif len(cand) <= max_chars and len(chosen) < max_sentences:
                    chosen.append(s)
                else:
                    break
            if chosen:
                t = " ".join(chosen)

        if len(t) > max_chars:
            cut = t[: max_chars - 3].rsplit(" ", 1)[0].rstrip(",;:- ")
            t = (cut or t[: max_chars - 3]) + "..."
        return t

    @classmethod
    def clean_summary(cls, item: Dict[str, Any]) -> Optional[str]:
        title = cls.display_text(item.get("title")).lower()
        max_chars = max(120, Config.MAX_SUMMARY_CHARS)
        max_sents = max(1, Config.MAX_SUMMARY_SENTENCES)

        for field in (
            "ai_summary", "summary_text", "short_description", "summary",
            "synopsis", "description_text", "description", "scope",
            "background", "overview",
        ):
            raw = item.get(field)
            if raw is None or isinstance(raw, (dict, list)) or not cls.is_valid(raw):
                continue
            raw_clean = cls.display_text(raw)
            if len(raw_clean) < 25:
                continue
            lt = raw_clean.lower()
            if lt in cls.INVALID_VALUES or lt == title:
                continue
            if len(raw_clean) < 110 and any(
                p in lt for p in ("this is a solicitation", "see attached", "refer to attached")
            ):
                continue
            condensed = cls._condense_summary_text(raw_clean, max_chars=max_chars, max_sentences=max_sents)
            if len(condensed) >= 25 and condensed.lower() != title:
                return condensed
        return None

    @staticmethod
    def clean_solicitation_id(item: Dict[str, Any]) -> Optional[str]:
        for k in ("solicitation_number", "solicitation_id", "source_id", "notice_id"):
            s = item.get(k)
            if DataCleaner.is_valid(s) and not isinstance(s, (dict, list)):
                return DataCleaner.display_text(s)
        return None

    @staticmethod
    def _fmt_money(n: float) -> str:
        return "${:,.0f}".format(n) if float(n).is_integer() else "${:,.2f}".format(n)

    @staticmethod
    def _parse_single_amount(s: str) -> Optional[float]:
        s = s.replace("$", "").replace(",", "").strip().lower()
        if not s:
            return None
        mult = 1.0
        for suffix, factor in (
            ("billion", 1e9), ("million", 1e6), ("thousand", 1e3),
            ("b", 1e9), ("m", 1e6), ("k", 1e3),
        ):
            if s.endswith(suffix):
                s = s[: -len(suffix)].strip()
                mult = factor
                break
        try:
            val = float(s) * mult
            return val if val > 0 else None
        except ValueError:
            return None

    @staticmethod
    def _parse_num(v: Any) -> Optional[float]:
        if v is None or isinstance(v, (bool, dict, list)):
            return None
        if isinstance(v, (int, float)):
            return float(v) if v > 0 else None
        s = str(v).strip()
        if not s:
            return None
        m = re.match(
            r"^\$?\s*([\d,\.]+\s*(?:k|m|b|thousand|million|billion)?)\s*(?:-|:|–|—|to)\s*"
            r"\$?\s*([\d,\.]+\s*(?:k|m|b|thousand|million|billion)?)$",
            s,
            re.I,
        )
        if m:
            a = DataCleaner._parse_single_amount(m.group(1))
            b = DataCleaner._parse_single_amount(m.group(2))
            return (a + b) / 2.0 if (a is not None and b is not None) else None
        return DataCleaner._parse_single_amount(s)

    @staticmethod
    def clean_est_value(item: Dict[str, Any]) -> Optional[str]:
        def fmt(v: Any) -> Optional[str]:
            f = DataCleaner._parse_num(v)
            return DataCleaner._fmt_money(f) if f is not None else None

        mn = fmt(
            item.get("estimated_value_min")
            or item.get("estimated_value_low")
            or item.get("award_amount_min")
            or item.get("budget_min")
            or item.get("val_est_low")
        )
        mx = fmt(
            item.get("estimated_value_max")
            or item.get("estimated_value_high")
            or item.get("award_amount_max")
            or item.get("budget_max")
            or item.get("val_est_high")
        )
        if mn and mx:
            return mn if mn == mx else f"{mn} - {mx}"
        if mn:
            return f"{mn}+"
        if mx:
            return f"Up to {mx}"

        val = (
            item.get("estimated_value")
            or item.get("val_est")
            or item.get("award_amount")
            or item.get("value")
            or item.get("potential_value")
            or item.get("budget")
        )
        if not DataCleaner.is_valid(val) or isinstance(val, (dict, list)):
            return None
        if isinstance(val, (int, float)):
            return DataCleaner._fmt_money(float(val)) if val > 0 else None
        s = str(val).strip()
        m = re.match(
            r"^\$?\s*([\d,\.]+\s*(?:k|m|b|thousand|million|billion)?)\s*(?:-|:|–|—|to)\s*"
            r"\$?\s*([\d,\.]+\s*(?:k|m|b|thousand|million|billion)?)$",
            s,
            re.I,
        )
        if m:
            a, b = fmt(m.group(1)), fmt(m.group(2))
            if a and b:
                return f"{a} - {b}"
        n = DataCleaner._parse_num(s)
        if n is not None:
            return DataCleaner._fmt_money(n)
        return DataCleaner.display_text(s) if len(s) < 60 else None

    @staticmethod
    def get_enrichment_data(item: Dict[str, Any]) -> Dict[str, str]:
        ex: Dict[str, str] = {}
        sa = DataCleaner.set_aside_text(item)
        if sa and sa.lower() not in {"unrestricted", "none", "no set aside", "no set-aside"}:
            ex["Set-Aside"] = sa
        cat = item.get("naics_title") or item.get("naics_description") or item.get("category")
        if not cat and isinstance(item.get("naics_code"), dict):
            cat = item["naics_code"].get("description") or item["naics_code"].get("title")
        if DataCleaner.is_valid(cat):
            ex["Category"] = DataCleaner.unwrap_text(cat, max_parts=1)
        return ex


class ResilientHttpClient:
    def __init__(
        self,
        timeout: int = 25,
        max_file_size_mb: int = 50,
        file_timeout: int = 120,
        max_calls: int = 200,
        max_records: int = 1200,
        min_interval_sec: float = 0.5,
    ):
        self.timeout = timeout
        self.file_timeout = file_timeout
        self.max_file_size_mb = max_file_size_mb
        self.max_calls = max_calls
        self.max_records = max_records
        self.min_interval_sec = max(0.0, min_interval_sec)
        self.last_hg_call_ts = 0.0

        self.calls = 0
        self.records_fetched = 0
        self.auth_failed = False
        self.auth_detail = ""
        self.quota_exceeded = False
        self.quota_detail = ""
        self.any_auth_succeeded = False
        self._key_check_attempted = False
        self.failures_by_bucket: Dict[str, int] = {}

        self.session = requests.Session()
        retry = Retry(
            total=2,
            backoff_factor=2,
            status_forcelist=[500, 502, 503, 504],
            allowed_methods=["GET", "HEAD"],
        )
        ad = HTTPAdapter(max_retries=retry)
        self.session.mount("http://", ad)
        self.session.mount("https://", ad)

    def unhealthy(self, bucket: str = "default") -> bool:
        return self.auth_failed or self.quota_exceeded or self.failures_by_bucket.get(bucket, 0) >= 5

    def budget_exhausted(self) -> bool:
        return self.calls >= self.max_calls or self.records_fetched >= self.max_records

    @staticmethod
    def _is_highergov_host(url: str) -> bool:
        host = (urlparse(url).hostname or "").lower()
        return host == "highergov.com" or host.endswith(".highergov.com")

    def _pace_highergov(self, url: str) -> None:
        if self.min_interval_sec > 0 and self._is_highergov_host(url):
            elapsed = time.monotonic() - self.last_hg_call_ts
            if elapsed < self.min_interval_sec:
                time.sleep(self.min_interval_sec - elapsed)
            self.last_hg_call_ts = time.monotonic()

    @staticmethod
    def _extract_error_detail(r: requests.Response) -> str:
        try:
            body = r.json()
            if isinstance(body, dict):
                for k in ("detail", "message", "error", "non_field_errors"):
                    v = body.get(k)
                    if v:
                        return _redact_secrets(DataCleaner.display_text(v))[:240]
        except Exception:
            pass
        return _redact_secrets(DataCleaner.display_text(r.text))[:240]

    @staticmethod
    def _is_quota_detail(detail: str) -> bool:
        dl = (detail or "").lower()
        has_scope = any(
            t in dl
            for t in (
                "month", "monthly", "10,000", "10000", "quota", "allowance",
                "plan limit", "record limit", "api limit", "billing", "credits",
            )
        )
        has_cap = any(
            t in dl
            for t in ("limit", "exceed", "reach", "maximum", "throttl", "used up", "exhaust")
        )
        return has_scope and has_cap

    @staticmethod
    def _is_explicit_key_error(detail: str) -> bool:
        dl = (detail or "").lower()
        return any(
            t in dl
            for t in (
                "invalid api key", "api key is invalid", "api key expired",
                "expired api key", "authentication credentials", "invalid token",
                "key has expired", "invalid_api_key",
            )
        )

    def _verify_api_key_directly(self, api_key: str) -> bool:
        """Minimal 1-record probe with captured_date to distinguish DRF 403 invalid key vs plan-restricted filter."""
        if self._key_check_attempted or not api_key:
            return self.any_auth_succeeded
        self._key_check_attempted = True
        probe_url = "https://www.highergov.com/api-external/opportunity/"
        self._pace_highergov(probe_url)
        self.calls += 1
        today_et = datetime.now(EASTERN_TZ).strftime("%Y-%m-%d")
        try:
            r = self.session.get(
                probe_url,
                params={
                    "api_key": api_key,
                    "captured_date": today_et,
                    "page_number": "1",
                    "page_size": "1",
                },
                timeout=self.timeout,
            )
            if r.status_code in (200, 400, 404, 422):
                if r.status_code == 200:
                    self.any_auth_succeeded = True
                return True
            detail = self._extract_error_detail(r)
            if self._is_quota_detail(detail):
                self.quota_exceeded = True
                self.quota_detail = detail or f"HTTP {r.status_code} monthly record quota reached"
                return True
            if r.status_code in (401, 403):
                self.auth_detail = detail or f"HTTP {r.status_code}"
                return False
        except requests.exceptions.RequestException:
            return True
        return True

    def get_json_with_status(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        is_document_endpoint: bool = False,
        bucket: str = "default",
    ) -> Tuple[int, Any, str]:
        """Returns (http_status, json_payload, error_detail)."""
        for rl_attempt in range(3):
            self._pace_highergov(url)
            self.calls += 1
            try:
                r = self.session.get(url, params=params, timeout=self.timeout)
                status = r.status_code

                if status == 429:
                    detail = self._extract_error_detail(r)
                    if self._is_quota_detail(detail):
                        self.quota_exceeded = True
                        self.quota_detail = detail
                        logger.critical("HigherGov monthly record quota reached (429): %s", detail)
                        return status, {}, detail
                    if rl_attempt < 2:
                        raw_ra = r.headers.get("Retry-After") or r.headers.get("retry-after")
                        try:
                            wait = int(float(raw_ra)) + 1 if raw_ra else 8 * (rl_attempt + 1)
                        except (TypeError, ValueError):
                            wait = 8 * (rl_attempt + 1)
                        wait = max(2, min(wait, 45))
                        logger.warning("HigherGov rate limit (429); waiting %ss...", wait)
                        time.sleep(wait)
                        continue
                    return status, {}, detail

                if status in (401, 403) and self._is_highergov_host(url):
                    detail = self._extract_error_detail(r)
                    if self._is_quota_detail(detail):
                        self.quota_exceeded = True
                        self.quota_detail = detail or f"HTTP {status} monthly record quota reached"
                        logger.critical("HigherGov API record limit reached (%s): %s", status, self.quota_detail)
                        return status, {}, detail

                    if is_document_endpoint or self.any_auth_succeeded:
                        logger.info(
                            "HigherGov %s on restricted filter/resource [%s] (skipping): %s",
                            status, bucket, detail or _redact_secrets(url.split("?")[0]),
                        )
                        if not is_document_endpoint:
                            self.failures_by_bucket[bucket] = 5
                        return status, {}, detail

                    if status == 401 or self._is_explicit_key_error(detail):
                        self.auth_failed = True
                        self.auth_detail = detail or f"HTTP {status}"
                        logger.critical("HigherGov API key rejected (%s): %s", status, self.auth_detail)
                        return status, {}, detail

                    # Ambiguous 403 on initial call: verify key directly once before blaming filter
                    api_key_val = (params or {}).get("api_key") or Config.HIGHERGOV_API_KEY
                    if not self._verify_api_key_directly(str(api_key_val)):
                        self.auth_failed = True
                        logger.critical("HigherGov API key confirmed invalid/expired (403): %s", self.auth_detail)
                    elif not self.quota_exceeded:
                        logger.warning("Filter [%s] forbidden on current HigherGov plan (%s); disabling bucket.", bucket, detail)
                        self.failures_by_bucket[bucket] = 5
                    return status, {}, detail

                if status in (400, 404, 422):
                    detail = self._extract_error_detail(r)
                    return status, {}, detail

                r.raise_for_status()
                if self._is_highergov_host(url):
                    self.any_auth_succeeded = True
                d = r.json()
                if not is_document_endpoint:
                    self.failures_by_bucket[bucket] = 0
                return status, (d if isinstance(d, (dict, list)) else {}), ""
            except (requests.exceptions.RequestException, ValueError) as e:
                if not is_document_endpoint:
                    self.failures_by_bucket[bucket] = self.failures_by_bucket.get(bucket, 0) + 1
                err_s = _redact_secrets(e)
                logger.error("HTTP GET failed [%s] for %s: %s", bucket, _redact_secrets(url.split("?")[0]), err_s)
                return 0, {}, err_s
        return 429, {}, "Rate limit retries exhausted"

    def get_bytes_safe(self, url: str, api_key: Optional[str] = None) -> Optional[bytes]:
        safe_url = _redact_secrets(url.split("?")[0])
        try:
            self._pace_highergov(url)
            parsed = urlparse(url)
            ql = (parsed.query or "").lower()
            needs_key = (
                bool(api_key)
                and self._is_highergov_host(url)
                and "api_key=" not in ql
                and "x-amz-signature=" not in ql
            )
            params = {"api_key": api_key} if needs_key else None
            cap = self.max_file_size_mb * 1024 * 1024
            with self.session.get(url, params=params, stream=True, timeout=self.file_timeout) as r:
                if r.status_code == 429:
                    time.sleep(6)
                    return None
                r.raise_for_status()
                cl = r.headers.get("content-length")
                if cl and cl.isdigit() and int(cl) > cap:
                    logger.warning("File exceeds %sMB cap by header, linking instead: %s", self.max_file_size_mb, safe_url)
                    return None
                chunks: List[bytes] = []
                total = 0
                for ch in r.iter_content(chunk_size=65536):
                    if not ch:
                        continue
                    total += len(ch)
                    if total > cap:
                        logger.warning("File exceeded %sMB mid-stream, linking instead: %s", self.max_file_size_mb, safe_url)
                        return None
                    chunks.append(ch)
                return b"".join(chunks) if chunks else None
        except (requests.exceptions.RequestException, ValueError) as e:
            logger.warning("File download skipped (%s), linking instead: %s", _redact_secrets(e), safe_url)
            return None


class HigherGovClient:
    OPPORTUNITY_URL = "https://www.highergov.com/api-external/opportunity/"
    DOCUMENT_URL = "https://www.highergov.com/api-external/document/"
    _SLED_SOURCE_TOKENS = {"sled", "state", "local", "state_local", "sl", "education", "municipal"}
    _FED_SOURCE_TOKENS = {"sam", "dibbs", "sbir", "federal", "fed"}
    _SLED_AGENCY_WORDS = (
        "state of ", "commonwealth of ", "city of ", "county of ", "town of ",
        "village of ", "borough of ", "township of ", "parish", "municipality",
        "planning region", "school district", "unified school", "public schools",
        "isd", "usd", "board of education", "community college", "university",
        "college", "housing authority", "water district", "water authority",
        "transit authority", "department of transportation", "port authority",
        "authority", "mta", "nycha", "nyc ", "nys ", "septa", "dasny",
    )

    def __init__(self, http_client: ResilientHttpClient, api_key: str, page_size: int = 50):
        self.http_client = http_client
        self.api_key = api_key
        self.page_size = max(10, min(100, page_size))
        self.unsupported_params: Set[str] = set()
        self.dateless_naics_unsupported = False
        self.source_type_unsupported = False

    @staticmethod
    def _extract_results(d: Any) -> List[Dict[str, Any]]:
        if isinstance(d, list):
            return [x for x in d if isinstance(x, dict)]
        if isinstance(d, dict):
            for k in ("results", "data", "items", "opportunities"):
                v = d.get(k)
                if isinstance(v, list):
                    return [x for x in v if isinstance(x, dict)]
        return []

    @staticmethod
    def _has_more_pages(d: Any, current_page: int, count_on_page: int) -> Tuple[Optional[str], bool]:
        if count_on_page == 0:
            return None, True
        if isinstance(d, dict):
            num_pages = d.get("num_pages")
            if isinstance(num_pages, int) and num_pages >= 1:
                return None, (current_page >= num_pages)
            if "next" in d:
                nxt = d.get("next")
                if isinstance(nxt, str) and nxt.strip():
                    return nxt.strip(), False
                return None, True
            meta = d.get("meta")
            if isinstance(meta, dict):
                pag = meta.get("pagination")
                if isinstance(pag, dict):
                    tot = pag.get("pages") or pag.get("num_pages")
                    if isinstance(tot, int) and tot >= 1:
                        return None, (current_page >= tot)
        # Never infer EOF from count_on_page < page_size (immune to default API page sizes)
        return None, False

    @staticmethod
    def _top_sig(items: List[Dict[str, Any]]) -> Tuple[str, ...]:
        out: List[str] = []
        for it in items[:5]:
            c = DataCleaner.get_candidate_ids(it)
            out.append(c[0] if c else DataCleaner.normalize_text(it.get("title"))[:40])
        return tuple(out)

    @classmethod
    def classify_source(cls, item: Dict[str, Any], default_source: str = "Federal") -> str:
        st = str(item.get("source_type") or "").strip().lower()
        if st in cls._SLED_SOURCE_TOKENS:
            return "State/Local"
        if st in cls._FED_SOURCE_TOKENS:
            return "Federal"
        ag = item.get("agency")
        at = str(
            item.get("agency_type")
            or (ag.get("agency_type") if isinstance(ag, dict) else "")
            or (ag.get("type") if isinstance(ag, dict) else "")
        ).strip().lower()
        if any(w in at for w in ("state", "local", "municipal", "county", "city", "school", "education", "sled")):
            return "State/Local"
        if "federal" in at:
            return "Federal"
        path = str(item.get("path") or item.get("ui_url") or "").lower()
        if "/sl-" in path:
            return "State/Local"
        ag_name = (DataCleaner.clean_agency(item) or "").lower()
        if any(w in ag_name for w in cls._SLED_AGENCY_WORDS):
            return "State/Local"
        return default_source

    def _build_query_params(
        self,
        page: int,
        naics: Optional[str],
        source_type: Optional[str],
        search_id: Optional[str],
        captured_date: Optional[str],
        extra_skip: Optional[Set[str]] = None,
    ) -> Dict[str, str]:
        skip = self.unsupported_params | (extra_skip or set())
        params: Dict[str, str] = {"api_key": self.api_key, "page_number": str(page)}
        if "page_size" not in skip:
            params["page_size"] = str(self.page_size)
        if "ordering" not in skip:
            params["ordering"] = "-captured_date"
        if naics:
            params["naics_code"] = naics
        if source_type and not self.source_type_unsupported and "source_type" not in skip:
            params["source_type"] = source_type
        if search_id:
            params["search_id"] = search_id
        if captured_date:
            params["captured_date"] = captured_date
        return params

    def fetch_page(
        self,
        page: int,
        bucket: str,
        naics: Optional[str] = None,
        source_type: Optional[str] = None,
        search_id: Optional[str] = None,
        captured_date: Optional[str] = None,
        next_url: Optional[str] = None,
    ) -> Tuple[List[Dict[str, Any]], Optional[str], bool, bool]:
        """Returns (items, next_url, reached_eof, dropped_source_type)."""
        if self.http_client.unhealthy(bucket) or self.http_client.budget_exhausted():
            return [], None, False, False

        is_dateless_naics = bool(naics and not captured_date and not search_id)
        if is_dateless_naics and self.dateless_naics_unsupported:
            return [], None, True, False

        dropped_source = bool(source_type and self.source_type_unsupported)

        if next_url:
            ql = (urlparse(next_url).query or "").lower()
            params = {"api_key": self.api_key} if "api_key=" not in ql else None
            status, d, _ = self.http_client.get_json_with_status(next_url, params=params, bucket=bucket)
        elif page > 1:
            # On page > 1, NEVER strip filters; 400/404/422 is strictly DRF End-Of-Feed
            params = self._build_query_params(page, naics, source_type, search_id, captured_date)
            status, d, _ = self.http_client.get_json_with_status(self.OPPORTUNITY_URL, params=params, bucket=bucket)
        else:
            # Page 1 safe self-healing ladder (never drops captured_date or naics_code)
            params = self._build_query_params(1, naics, source_type, search_id, captured_date)
            status, d, detail = self.http_client.get_json_with_status(self.OPPORTUNITY_URL, params=params, bucket=bucket)

            if status in (400, 422):
                dl = detail.lower()
                if is_dateless_naics and any(k in dl for k in ("captured_date", "posted_date", "search_id", "required", "at least one")):
                    logger.warning("HigherGov requires date or search_id on /opportunity/ (%s); using date-window streams.", detail)
                    self.dateless_naics_unsupported = True
                    return [], None, True, dropped_source

                # Test non-semantic params one at a time and cache ONLY if dropping fixes the 400
                trial_skips: List[Set[str]] = []
                if "ordering" in params:
                    trial_skips.append({"ordering"})
                if "page_size" in params:
                    trial_skips.append({"ordering", "page_size"})
                if source_type and "source_type" in params:
                    trial_skips.append({"ordering", "page_size", "source_type"})

                for t_skip in trial_skips:
                    if self.http_client.budget_exhausted() or self.http_client.unhealthy(bucket):
                        break
                    t_params = self._build_query_params(1, naics, source_type, search_id, captured_date, extra_skip=t_skip)
                    status, d, detail = self.http_client.get_json_with_status(
                        self.OPPORTUNITY_URL, params=t_params, bucket=bucket
                    )
                    if 200 <= status < 300:
                        newly_cached = t_skip - {"source_type"}
                        if newly_cached:
                            self.unsupported_params.update(newly_cached)
                            logger.warning("HigherGov rejected optional param(s) %s; cached for run.", sorted(newly_cached))
                        if "source_type" in t_skip:
                            self.source_type_unsupported = True
                            dropped_source = True
                            logger.warning("HigherGov rejected param 'source_type'; classifying sources dynamically.")
                        break
                    if status in (401, 403, 429, 0):
                        break

                if status in (400, 422) and is_dateless_naics:
                    logger.warning("Date-less NAICS filter unsupported on /opportunity/ (%s); switching to date streams.", detail)
                    self.dateless_naics_unsupported = True
                    return [], None, True, dropped_source

        if status in (400, 404, 422):
            return [], None, True, dropped_source
        if status in (0, 401, 403, 429):
            return [], None, False, dropped_source

        res = self._extract_results(d)
        self.http_client.records_fetched += len(res)
        for it in res:
            it["_page"] = page
        nxt, reached_eof = self._has_more_pages(d, page, len(res))
        return res, nxt, reached_eof, dropped_source

    def enrich_description_if_needed(self, item: Dict[str, Any]) -> None:
        if DataCleaner.clean_summary(item):
            return
        dp = item.get("description_path")
        if not isinstance(dp, str) or not dp.strip():
            return
        dp = dp.strip()
        if dp.startswith("http"):
            url = dp
            pr = (
                {"api_key": self.api_key}
                if (
                    ResilientHttpClient._is_highergov_host(dp)
                    and "api_key=" not in (urlparse(dp).query or "").lower()
                )
                else None
            )
        elif dp.startswith("/"):
            url = "https://www.highergov.com" + dp
            pr = {"api_key": self.api_key}
        else:
            return
        _, d, _ = self.http_client.get_json_with_status(url, params=pr, is_document_endpoint=True, bucket="desc")
        if isinstance(d, dict):
            for k in ("ai_summary", "description_text", "description", "summary", "text"):
                if isinstance(d.get(k), str) and d[k].strip():
                    item[k] = d[k]
                    return
            res = self._extract_results(d)
            if res and isinstance(res[0], dict):
                for k in ("ai_summary", "description_text", "description", "summary", "text"):
                    if isinstance(res[0].get(k), str) and res[0][k].strip():
                        item[k] = res[0][k]
                        return

    def fetch_documents(self, item: Dict[str, Any]) -> List[Dict[str, Any]]:
        dp = item.get("document_path")
        if isinstance(dp, str) and dp.strip():
            dp = dp.strip()
            if dp.startswith("http"):
                url = dp
                pr = (
                    {"api_key": self.api_key}
                    if (
                        ResilientHttpClient._is_highergov_host(dp)
                        and "api_key=" not in (urlparse(dp).query or "").lower()
                    )
                    else None
                )
            elif dp.startswith("/"):
                url = "https://www.highergov.com" + dp
                pr = {"api_key": self.api_key}
            else:
                url = self.DOCUMENT_URL
                pr = {"api_key": self.api_key, "document_path": dp}
            _, d_raw, _ = self.http_client.get_json_with_status(url, pr, is_document_endpoint=True, bucket="docs")
            d = self._extract_results(d_raw)
            if d:
                return d

        oid = (
            item.get("opportunity_id")
            or item.get("opportunity_key")
            or item.get("opp_key")
            or item.get("key")
            or item.get("highergov_id")
        )
        if DataCleaner.is_valid(oid) and not isinstance(oid, (dict, list)):
            _, d_raw, _ = self.http_client.get_json_with_status(
                self.DOCUMENT_URL,
                {"api_key": self.api_key, "opportunity_id": str(oid).strip()},
                is_document_endpoint=True,
                bucket="docs",
            )
            d = self._extract_results(d_raw)
            if d:
                return d

        for k in ("documents", "attachments", "files"):
            v = item.get(k)
            if isinstance(v, list) and v:
                return [x for x in v if isinstance(x, dict)]
        return []


class SlackService:
    def __init__(
        self,
        token: str,
        channel_id: str,
        sender_name: str,
        http_client: ResilientHttpClient,
        api_key: str,
        max_docs: int,
        include_extras: bool,
        include_match_reason: bool,
        timeout: int = 120,
    ):
        self.client = WebClient(token=token, timeout=timeout)
        self.channel_id = channel_id
        self.sender_name = sender_name
        self.http_client = http_client
        self.api_key = api_key
        self.max_docs = max_docs
        self.include_extras = include_extras
        self.include_match_reason = include_match_reason
        self._recent_auth_alert_seen = False
        self._recent_zero_alert_seen = False

    def load_channel_memory(self) -> Set[str]:
        topics: Set[str] = set()
        now_ts = time.time()
        cursor = None
        for _ in range(3):
            kw: Dict[str, Any] = {"channel": self.channel_id, "limit": 200}
            if cursor:
                kw["cursor"] = cursor
            res = self._call_with_retry(self.client.conversations_history, log_perm_warn=True, **kw)
            if not res:
                break
            for msg in res.get("messages", []):
                text = msg.get("text") or ""
                try:
                    msg_ts = float(msg.get("ts") or 0.0)
                except (TypeError, ValueError):
                    msg_ts = 0.0
                if (now_ts - msg_ts) < 86400:
                    if "HigherGov API key" in text:
                        self._recent_auth_alert_seen = True
                    if text.startswith("Collection run finished with 0 tenders."):
                        self._recent_zero_alert_seen = True
                if text.startswith("Topic : "):
                    segments = [seg.strip() for seg in text.split(" | ")]
                    topic_raw = segments[0][len("Topic : "):].strip()
                    n_full = DataCleaner.normalize_text(topic_raw)
                    if len(n_full) >= 24:
                        topics.add(n_full[:160])
                    if " — " in topic_raw:
                        agency_part, title_part = topic_raw.split(" — ", 1)
                        n_title = DataCleaner.normalize_text(title_part)
                        if len(n_title) >= 24:
                            topics.add(n_title[:160])
                        for seg in segments[1:]:
                            if seg.startswith("Solicitation ID : "):
                                sol_val = seg[len("Solicitation ID : "):].strip()
                                sol_key = DataCleaner.normalize_text(f"sol:{agency_part}:{sol_val}")
                                if len(sol_key) >= 12:
                                    topics.add(sol_key)
            cursor = (res.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
        return topics

    def has_recent_auth_alert(self) -> bool:
        return self._recent_auth_alert_seen

    def has_recent_zero_alert(self) -> bool:
        return self._recent_zero_alert_seen

    def _call_with_retry(self, func: Callable[..., Any], log_perm_warn: bool = False, **kw: Any) -> Any:
        for attempt in range(3):
            fo = kw.get("file")
            if fo is not None and hasattr(fo, "seek"):
                try:
                    fo.seek(0)
                except Exception:
                    pass
            try:
                return func(**kw)
            except SlackApiError as e:
                st = getattr(e.response, "status_code", None)
                if attempt < 2 and st == 429:
                    headers = getattr(e.response, "headers", None) or {}
                    try:
                        wait = int(headers.get("retry-after", 3) or 3)
                    except (TypeError, ValueError):
                        wait = 3
                    logger.warning("Slack rate limited; waiting %ss.", wait)
                    time.sleep(min(wait, 30) + 1)
                    continue
                if attempt < 2 and st in (500, 502, 503, 504):
                    time.sleep(2 * (attempt + 1))
                    continue
                if log_perm_warn:
                    logger.warning(
                        "Channel history unavailable (grant channels:history / groups:history): %s",
                        _redact_secrets(e),
                    )
                else:
                    logger.error("Slack API call failed permanently: %s", _redact_secrets(e))
                return None
            except (SlackRequestError, TimeoutError, OSError) as e:
                if attempt < 2:
                    wait = 3 * (attempt + 1)
                    logger.warning("Slack network timeout; retrying in %ss: %s", wait, _redact_secrets(e))
                    time.sleep(wait)
                    continue
                logger.error("Slack network call timed out permanently: %s", _redact_secrets(e))
                return None
            except Exception as e:
                logger.error("Unexpected Slack error: %s", _redact_secrets(e))
                return None
        return None

    def _safe_message(self, text: str, thread_ts: Optional[str] = None, unfurl: bool = False) -> Optional[str]:
        kw: Dict[str, Any] = {
            "channel": self.channel_id,
            "text": text,
            "username": self.sender_name,
            "unfurl_links": unfurl,
            "unfurl_media": unfurl,
        }
        if thread_ts:
            kw["thread_ts"] = thread_ts
        res = self._call_with_retry(self.client.chat_postMessage, **kw)
        if res:
            time.sleep(1)
        return res.get("ts") if res else None

    @staticmethod
    def _safe_slack_url(url: str) -> str:
        return url.strip().replace(" ", "%20").replace("<", "%3C").replace(">", "%3E").replace("|", "%7C")

    @staticmethod
    def _cap(s: Optional[str], limit: int) -> Optional[str]:
        if not s:
            return s
        return s if len(s) <= limit else s[: limit - 3].rsplit(" ", 1)[0] + "..."

    def post_tender(
        self,
        item: Dict[str, Any],
        highergov_link: str,
        hg_client: HigherGovClient,
        on_main_posted: Optional[Callable[[], None]] = None,
        relevance_reasons: Optional[List[str]] = None,
        enrichment: Optional[Dict[str, Any]] = None,
    ) -> bool:
        esc = DataCleaner.escape_for_slack
        cap = self._cap

        hg_client.enrich_description_if_needed(item)

        title = DataCleaner.display_text(item.get("title")) or "Tender Opportunity"
        display_title = title[:250] + ("..." if len(title) > 250 else "")
        agency = cap(DataCleaner.clean_agency(item), 110)
        summary = DataCleaner.clean_summary(item)
        location = cap(DataCleaner.clean_location(item), 110)
        contact = cap(DataCleaner.clean_contact(item), 150)
        budget = cap(DataCleaner.clean_est_value(item), 60)
        due = DataCleaner.clean_due_date(item)
        sol = cap(DataCleaner.clean_solicitation_id(item), 60)
        nt_raw = DataCleaner.notice_type_text(item)
        nt = nt_raw.upper() if DataCleaner.is_valid(nt_raw) else None
        extras = DataCleaner.get_enrichment_data(item)
        enrichment = enrichment or {}
        jur = enrichment.get("jurisdiction") if isinstance(enrichment.get("jurisdiction"), dict) else None
        directory_contact = (
            enrichment.get("directory_contact")
            if isinstance(enrichment.get("directory_contact"), dict)
            else None
        )

        parts: List[str] = [
            f"Topic : {esc(agency)} — {esc(display_title)}" if agency else f"Topic : {esc(display_title)}"
        ]
        if summary:
            parts.append("Summary : " + esc(summary))
        if location:
            parts.append("Location : " + esc(location))
        if jur and Config.INCLUDE_JURISDICTION_METRIC and str(jur.get("entity_type") or "") != "state":
            jur_name = DataCleaner.display_text(jur.get("display_name")) or "Unknown"
            jur_state = DataCleaner.display_text(jur.get("state_abbr")) or "NA"
            try:
                jur_pop = int(jur.get("pop_2025") or 0)
            except (TypeError, ValueError):
                jur_pop = 0
            try:
                jur_growth = float(jur.get("growth_5yr_pct") or 0.0)
            except (TypeError, ValueError):
                jur_growth = 0.0
            parts.append(
                f"Jurisdiction : {esc(jur_name)}, {esc(jur_state)} ({jur_pop:,} pop, {jur_growth:+.1f}% 5yr)"
            )
        lane = DataCleaner.display_text(enrichment.get("lane"))
        if lane:
            parts.append("Lane : " + esc(lane))
        portal_tag = DataCleaner.display_text(enrichment.get("portal_verify_set_aside"))
        if portal_tag:
            parts.append(
                "Set-Aside Check : Tagged "
                + esc(portal_tag)
                + " — Verify on Portal (possible preference points / subcontracting goal)"
            )
        if enrichment.get("lms_challenge"):
            parts.append("Notice Check : LMS Sole-Brand Challenge — Verify 90%+ OmniSmartLMS Fit")
        if contact:
            parts.append("Contact: " + esc(contact))
        has_highergov_email_contact = bool(contact and "@" in contact)
        if (not has_highergov_email_contact) and directory_contact:
            dc_name = DataCleaner.display_text(directory_contact.get("name"))
            dc_email = DataCleaner.display_text(directory_contact.get("email"))
            if int(directory_contact.get("email_valid") or 0) == 0:
                dc_email = ""
            dc_phone = DataCleaner.display_text(directory_contact.get("phone"))
            methods = [m for m in (dc_email, dc_phone) if m]
            if dc_name and methods:
                dc_text = f"{dc_name} ({', '.join(methods)})"
            elif dc_name:
                dc_text = dc_name
            else:
                dc_text = ", ".join(methods)
            if dc_text:
                label = (
                    "Directory Contact (Agency Desk) : "
                    if int(directory_contact.get("is_generic_inbox") or 0)
                    else "Directory Contact (Prior Buyer - Verify) : "
                )
                parts.append(label + esc(dc_text))
        if budget:
            parts.append("AI Estimated Budget : " + esc(budget))
        if due:
            parts.append("Due Date : " + esc(due))
        if self.include_extras:
            if sol:
                parts.append("Solicitation ID : " + esc(sol))
            if nt:
                parts.append("Type : " + esc(cap(nt, 50)))
            if "Set-Aside" in extras:
                parts.append("Set-Aside : " + esc(cap(extras["Set-Aside"], 60)))
            if "Category" in extras:
                parts.append("Category : " + esc(cap(extras["Category"], 75)))
        if self.include_match_reason and relevance_reasons:
            clean_reasons = [r for r in relevance_reasons if "undisclosed" not in r.lower()]
            if clean_reasons:
                parts.append("Match : " + esc(cap("; ".join(clean_reasons[:4]), 180)))

        text = " | ".join(parts)
        if len(text) > 3900:
            text = re.sub(r"&[a-zA-Z]*$", "", text[:3897]) + "..."

        parent_ts = self._safe_message(text, unfurl=False)
        if not parent_ts:
            return False
        if on_main_posted:
            try:
                on_main_posted()
            except Exception as e:
                logger.critical("Immediate state commit failed: %s", _redact_secrets(e))

        docs = hg_client.fetch_documents(item)[: self.max_docs]
        fallback: List[str] = []
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            fu = doc.get("download_url") or doc.get("url") or doc.get("file_url")
            if not fu or not isinstance(fu, str):
                continue
            fu = fu.strip()
            if fu.startswith("/"):
                fu = "https://www.highergov.com" + fu
            raw_fn = str(doc.get("file_name") or doc.get("title") or doc.get("name") or "Tender_Document.pdf")
            clean_fn = re.sub(r"[\r\n|]+", "-", raw_fn).strip()[:100] or "Tender_Document.pdf"
            fb = self.http_client.get_bytes_safe(fu, api_key=self.api_key)
            if not fb:
                fallback.append(f"<{self._safe_slack_url(fu)}|{esc(clean_fn)}>")
                continue
            res = self._call_with_retry(
                self.client.files_upload_v2,
                channel=self.channel_id,
                thread_ts=parent_ts,
                filename=clean_fn,
                file=io.BytesIO(fb),
                title=clean_fn,
            )
            if res:
                time.sleep(1)
            else:
                fallback.append(f"<{self._safe_slack_url(fu)}|{esc(clean_fn)}>")

        reply: List[str] = []
        if fallback:
            reply.append("Attached Documents: " + ", ".join(fallback[:5]))
        reply.append("HigherGov Tender Link: " + self._safe_slack_url(highergov_link))
        self._safe_message(" | ".join(reply), thread_ts=parent_ts, unfurl=False)
        return True


def _phrase_re(phrases: List[str], flags: int = re.I) -> re.Pattern:
    ordered = sorted({p.lower() for p in phrases if p}, key=len, reverse=True)
    if not ordered:
        return re.compile(r"(?!x)x")
    parts = [rf"(?<!\w){re.escape(p)}(?!\w)" for p in ordered]
    return re.compile("|".join(parts), flags)


class RelevanceScorer:
    _TITLE_DELIVERY_RE = _phrase_re(Config.TITLE_DELIVERY)
    _SOFTWARE_DELIVERY_RE = _phrase_re(Config.SOFTWARE_DELIVERY)
    _EXPLICIT_SW_RESCUE_RE = _phrase_re(Config.EXPLICIT_SW_RESCUE)
    _NON_IT_TRADE_RE = _phrase_re(Config.TITLE_TRADE_TERMS)
    _SKIP_NOTICE_RE = _phrase_re(Config.SKIP_NOTICE_TYPES)
    _SKIP_NOTICE_FULL_RE = _phrase_re(Config.SKIP_NOTICE_FULLTEXT)
    _LMS_RESCUE_TRIGGER_RE = _phrase_re(Config.LMS_RESCUE_TRIGGERS)
    _LMS_RESCUE_TITLE_RE = _phrase_re(Config.LMS_RESCUE_TITLE)
    _YCODE_RE = re.compile(r"\b\d{4,6}Y\d{3,5}\b", re.I)
    _HARD_SET_ASIDE_RE = _phrase_re(Config.HARD_EXCLUDE_WOSB)
    _PORTAL_SET_ASIDE_RE = _phrase_re(Config.PORTAL_VERIFY_SET_ASIDES)
    _SECURITY_OPS_RE = _phrase_re(Config.SECURITY_OPS_TERMS)
    _COTS_RE = _phrase_re(Config.COTS_TERMS)
    _OEM_ERATE_RE = _phrase_re(Config.OEM_ERATE_TERMS)
    _ERATE_CONTEXT_RE = _phrase_re(Config.ERATE_CONTEXT_TERMS)
    _HARDWARE_RE = _phrase_re(Config.HARDWARE_PHRASES)
    _CLINICAL_K12_RE = _phrase_re(Config.CLINICAL_K12_PHRASES)
    _NOISE_RE = _phrase_re(Config.NOISE_TERMS)
    _TRAINING_RE = _phrase_re(Config.TRAINING_KEYWORDS)
    _POSITIVE_LANE_RES = {
        lane: _phrase_re(keywords) for lane, keywords in Config.POSITIVE_LANES.items()
    }
    _CATEGORY_PAIR_RE = re.compile(r"\bcategory\s+[12]\b", re.I)
    _HARDWARE_PROCURE_RE = re.compile(
        r"\b(?:purchase of|supply of|procurement of|furnish and deliver)\b.{0,80}"
        r"(?:" + "|".join(re.escape(p.lower()) for p in sorted(Config.HARDWARE_PHRASES, key=len, reverse=True)) + r")",
        re.I,
    )
    _MONEY_RE = re.compile(
        r"(?:\$|USD)\s*(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*(million|billion|m|b|k)?\b",
        re.I,
    )
    _FEDERAL_AGENCY_RE = _phrase_re(Config.FEDERAL_AGENCY_PATTERNS)
    _SKIP_NOTICE_TYPE_ONLY_RE = _phrase_re(Config.SKIP_NOTICE_TYPE_ONLY)
    _OVERRIDE_CITY_RE = re.compile(
        r"\b(?:" + "|".join(re.escape(k) for k in sorted(Config.CITY_OVERRIDES.keys(), key=len, reverse=True)) + r")\b",
        re.I,
    )

    _STATE_MAP = {
        "new york": "NY", "ny": "NY", "nys": "NY", "nyc": "NY",
        "new jersey": "NJ", "nj": "NJ",
        "pennsylvania": "PA", "pa": "PA",
    }
    _TARGET_FULL_RE = re.compile(r"\b(?:new york|new jersey|pennsylvania|nyc|nys)\b", re.I)
    _TARGET_ABBR_UPPER_RE = re.compile(r"\b(?:NY|NJ|PA)\b")
    _NON_TARGET_ABBR = {
        "al", "ak", "az", "ar", "ca", "co", "ct", "de", "dc", "fl", "ga", "hi", "id",
        "il", "in", "ia", "ks", "ky", "la", "me", "md", "ma", "mi", "mn", "ms", "mo",
        "mt", "ne", "nv", "nh", "nm", "nc", "nd", "oh", "ok", "or", "ri", "sc", "sd",
        "tn", "tx", "ut", "vt", "va", "wa", "wv", "wi", "wy", "pr", "vi", "gu",
    }
    _NON_TARGET_FULL = {
        "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut",
        "delaware", "district of columbia", "d.c.", "florida", "georgia", "hawaii", "idaho",
        "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine",
        "maryland", "massachusetts", "michigan", "minnesota", "mississippi", "missouri",
        "montana", "nebraska", "nevada", "new hampshire", "new mexico", "north carolina",
        "north dakota", "ohio", "oklahoma", "oregon", "rhode island", "south carolina",
        "south dakota", "tennessee", "texas", "utah", "vermont", "virginia", "washington",
        "west virginia", "wisconsin", "wyoming", "puerto rico", "virgin islands", "guam",
    }
    _NON_TARGET_FULL_RE = re.compile(
        r"\b(?:" + "|".join(re.escape(s) for s in sorted(_NON_TARGET_FULL, key=len, reverse=True)) + r")\b",
        re.I,
    )
    _NON_TARGET_ABBR_TAIL_RE = re.compile(
        r"(?:,\s*|\s+)(?:" + "|".join(sorted(s.upper() for s in _NON_TARGET_ABBR)) + r")(?:\s+\d{5}(?:-\d{4})?)?\s*$"
    )
    _COUNTRY_TOKENS = {"usa", "us", "u.s.", "u.s.a.", "united states", "united states of america"}
    _CITY_RE: Dict[str, re.Pattern] = {}
    _CANONICAL_CITY: Dict[str, str] = {c.lower(): c for c in Config.CITY_STATE}
    vault: Optional[VaultEnricher] = None
    last_enrichment: Dict[str, Any] = {}

    @classmethod
    def _init_city_regex(cls) -> None:
        if cls._CITY_RE:
            return
        for st in ("NY", "NJ", "PA"):
            cities = sorted([c for c, s in Config.CITY_STATE.items() if s == st], key=len, reverse=True)
            if cities:
                cls._CITY_RE[st] = re.compile(
                    r"\b(?:" + "|".join(re.escape(c.lower()) for c in cities) + r")\b"
                )

    @staticmethod
    def _text(item: Dict[str, Any]) -> str:
        fields = (
            "title", "ai_summary", "summary_text", "short_description",
            "description_text", "description", "synopsis", "summary",
            "scope", "background", "overview",
        )
        parts = [
            DataCleaner.display_text(item.get(f))
            for f in fields
            if item.get(f) and not isinstance(item.get(f), (dict, list))
        ]
        cat = DataCleaner.get_enrichment_data(item).get("Category")
        if cat:
            parts.append(cat)
        return " ".join(parts).lower()

    @classmethod
    def _blob(cls, item: Dict[str, Any]) -> str:
        extras = DataCleaner.get_enrichment_data(item)
        parts = [
            DataCleaner.display_text(item.get("title")),
            cls._text(item),
            DataCleaner.notice_type_text(item),
            DataCleaner.clean_solicitation_id(item) or "",
            str(item.get("path") or item.get("ui_url") or item.get("url") or ""),
            extras.get("Set-Aside") or "",
            extras.get("Category") or "",
        ]
        return " ".join(p for p in parts if p)

    @classmethod
    def _match_lanes(cls, haystack: str) -> List[Tuple[str, str]]:
        hits: List[Tuple[str, str]] = []
        seen: Set[Tuple[str, str]] = set()
        for lane, pattern in cls._POSITIVE_LANE_RES.items():
            for match in pattern.finditer(haystack or ""):
                phrase = match.group(0).lower()
                key = (lane, phrase)
                if key in seen:
                    continue
                seen.add(key)
                hits.append((lane, phrase))
        return hits

    @classmethod
    def is_federal_item(cls, item: Dict[str, Any], item_source: str = "") -> bool:
        if item_source == "Federal":
            return True
        source_type = str(item.get("source_type") or "").strip().lower()
        if source_type in HigherGovClient._FED_SOURCE_TOKENS:
            return True
        url = " ".join(
            str(item.get(k) or "") for k in ("path", "ui_url", "url", "source_url", "opportunity_url")
        ).lower()
        if "sam.gov" in url:
            return True
        agency = (DataCleaner.clean_agency(item) or "").lower()
        title = DataCleaner.display_text(item.get("title")).lower()
        if cls._FEDERAL_AGENCY_RE.search(agency) or cls._FEDERAL_AGENCY_RE.search(title):
            return True
        return False

    @classmethod
    def _lms_rescue_ok(cls, item: Dict[str, Any], blob: str, title: str) -> bool:
        if not cls._LMS_RESCUE_TITLE_RE.search(title):
            return False
        if not cls._LMS_RESCUE_TRIGGER_RE.search(blob) and "brand name" not in blob.lower():
            return False
        if cls._YCODE_RE.search(blob):
            return False
        blocked = (
            "award notice", "contract closeout", "closeout", "rfi",
            "request for information", "grant", "nofo", "authorized reseller",
            "civicplus", "clearview", "altera",
        )
        low = blob.lower()
        return not any(term in low for term in blocked)

    @classmethod
    def notice_skip(cls, item: Dict[str, Any]) -> bool:
        title = DataCleaner.display_text(item.get("title"))
        nt = DataCleaner.notice_type_text(item)
        summary = cls._text(item)
        head = f"{nt} {title}"
        body = f"{head} {summary}"
        if cls._YCODE_RE.search(body):
            return True
        if cls._SKIP_NOTICE_TYPE_ONLY_RE.search(nt):
            return True
        if cls._lms_rescue_ok(item, body, title):
            cls.last_enrichment["lms_challenge"] = True
            return False
        if cls._SKIP_NOTICE_RE.search(head):
            return True
        if cls._SKIP_NOTICE_FULL_RE.search(body):
            return True
        return False

    @classmethod
    def wosb_reject(cls, item: Dict[str, Any]) -> bool:
        sa = DataCleaner.set_aside_text(item)
        extras = DataCleaner.get_enrichment_data(item)
        title = DataCleaner.display_text(item.get("title"))
        blob = " ".join(p for p in (sa, extras.get("Set-Aside") or "", title) if p)
        if cls._HARD_SET_ASIDE_RE.search(blob):
            return True
        portal = cls._PORTAL_SET_ASIDE_RE.search(blob)
        if portal and not cls._HARD_SET_ASIDE_RE.search(blob):
            cls.last_enrichment["portal_verify_set_aside"] = portal.group(0)
        return False

    @classmethod
    def set_aside_reject(cls, item: Dict[str, Any]) -> bool:
        return cls.wosb_reject(item)

    @classmethod
    def scope_gate(cls, item: Dict[str, Any], effective_naics: Optional[str] = None) -> Tuple[bool, int, str]:
        title = DataCleaner.display_text(item.get("title"))
        text = cls._text(item)
        blob = f"{title} {text}"
        item_naics = set(DataCleaner.get_item_naics(item))
        if effective_naics:
            item_naics.add(effective_naics)

        if cls._SECURITY_OPS_RE.search(blob):
            return False, 0, "security_or_ops_rejected"
        if cls._COTS_RE.search(blob):
            return False, 0, "cots_rejected"
        if cls._OEM_ERATE_RE.search(blob):
            return False, 0, "cots_rejected"
        if cls._CATEGORY_PAIR_RE.search(blob) and cls._ERATE_CONTEXT_RE.search(blob):
            return False, 0, "cots_rejected"
        if cls._HARDWARE_RE.search(title) or cls._HARDWARE_PROCURE_RE.search(blob):
            return False, 0, "cots_rejected"
        if cls._CLINICAL_K12_RE.search(blob):
            return False, 0, "scope_rejected"
        if cls._NOISE_RE.search(blob):
            return False, 0, "scope_rejected"

        title_hits = cls._match_lanes(title)
        text_hits = cls._match_lanes(blob)
        if cls._NON_IT_TRADE_RE.search(title) and not title_hits:
            return False, 0, "scope_rejected"
        if (item_naics & Config.TIER3_GOODS_NAICS) and not title_hits:
            return False, 0, "scope_rejected"
        if not text_hits:
            return False, 0, "scope_rejected"

        distinct = {phrase for _lane, phrase in text_hits}
        has_core = bool(item_naics & Config.CORE_IT_NAICS)
        only_training = bool(item_naics) and item_naics <= Config.CONDITIONAL_TRAINING_NAICS
        if only_training and not cls._TRAINING_RE.search(blob):
            return False, 0, "scope_rejected"
        if (item_naics & Config.CONDITIONAL_INFRA_NAICS) and not has_core:
            if cls._OEM_ERATE_RE.search(blob) or cls._HARDWARE_RE.search(blob):
                return False, 0, "cots_rejected"

        if title_hits and has_core:
            pts = 50
        elif title_hits:
            pts = 46
        elif len(distinct) >= 2 and has_core:
            pts = 45
        elif len(distinct) >= 2:
            pts = 42
        elif has_core:
            pts = 40
        else:
            pts = 34

        lane_rank = list(Config.POSITIVE_LANES.keys())
        ranked_hits = text_hits if only_training else (title_hits or text_hits)
        if only_training:
            training_hits = [hit for hit in ranked_hits if hit[0] == "Cloud/QA/IT Training"]
            ranked_hits = training_hits or ranked_hits
        primary = sorted(ranked_hits, key=lambda hit: lane_rank.index(hit[0]))[0][0]
        cls.last_enrichment["lane"] = primary
        cls.last_enrichment["matched_keywords"] = sorted(distinct)
        return True, pts, f"{primary} scope"

    @classmethod
    def location_state(cls, loc: str) -> Optional[str]:
        if not loc:
            return None
        m_ov = cls._OVERRIDE_CITY_RE.search(loc)
        if m_ov:
            ov_state = Config.CITY_OVERRIDES.get(m_ov.group(0).lower())
            parts = [p.strip() for p in loc.split(",") if p.strip()]
            for part in reversed(parts):
                cleaned = re.sub(r"\b\d{5}(?:-\d{4})?\b", "", part.lower())
                cleaned = re.sub(r"\s+", " ", cleaned).strip(" .-")
                if not cleaned or cleaned in cls._COUNTRY_TOKENS:
                    continue
                if cleaned in cls._NON_TARGET_ABBR or cleaned in cls._NON_TARGET_FULL:
                    return None
                if cleaned in cls._STATE_MAP:
                    return cls._STATE_MAP[cleaned]
            return ov_state

        parts = [p.strip() for p in loc.split(",") if p.strip()]
        for part in reversed(parts):
            cleaned = re.sub(r"\b\d{5}(?:-\d{4})?\b", "", part.lower())
            cleaned = re.sub(r"\s+", " ", cleaned).strip(" .-")
            if not cleaned or cleaned in cls._COUNTRY_TOKENS:
                continue
            if cleaned in cls._NON_TARGET_ABBR or cleaned in cls._NON_TARGET_FULL:
                return None
            if cleaned in cls._STATE_MAP:
                return cls._STATE_MAP[cleaned]
            m_tail = re.search(r"(?:^|\s)([a-z]{2})$", cleaned)
            if m_tail:
                code = m_tail.group(1)
                if code in cls._NON_TARGET_ABBR:
                    return None
                if code in cls._STATE_MAP:
                    return cls._STATE_MAP[code]
        return None

    @classmethod
    def _has_non_target_state(cls, loc: str) -> bool:
        if not loc:
            return False
        scrubbed = cls._OVERRIDE_CITY_RE.sub("", loc)
        if cls._NON_TARGET_FULL_RE.search(scrubbed):
            return True
        parts = [p.strip() for p in scrubbed.split(",") if p.strip()]
        for part in reversed(parts):
            raw_no_zip = re.sub(r"\b\d{5}(?:-\d{4})?\b", "", part).strip()
            low = raw_no_zip.lower().strip(" .-")
            if not low or low in cls._COUNTRY_TOKENS:
                continue
            if low in cls._STATE_MAP:
                return False
            if low in cls._NON_TARGET_ABBR and not raw_no_zip.endswith("."):
                return True
            if cls._NON_TARGET_ABBR_TAIL_RE.search(raw_no_zip):
                return True
        return False

    @classmethod
    def _jurisdiction_points(cls, jur: Dict[str, Any]) -> int:
        base = 22 if jur.get("entity_type") == "state" else 25
        if (jur.get("state_abbr") or "").upper() in set(Config.PRIORITY_STATES):
            base = min(25, base + Config.PRIORITY_STATE_BONUS)
        return base

    @classmethod
    def geo_gate(cls, item: Dict[str, Any], source: str = "Federal") -> Tuple[bool, int, Optional[str]]:
        loc = DataCleaner.clean_location(item) or ""
        agency = DataCleaner.clean_agency(item) or ""
        title = DataCleaner.display_text(item.get("title"))
        text = cls._text(item)
        is_remote = any(r in text for r in Config.REMOTE_TERMS) or any(r in loc.lower() for r in Config.REMOTE_TERMS)

        if cls.vault and cls.vault.loaded:
            if loc and cls.vault.is_foreign_location(loc):
                if source == "Federal" and Config.ALLOW_REMOTE_FEDERAL and is_remote:
                    return True, 12, "Remote Federal"
                return False, 0, "Out-of-target geography"
            loc_st = cls.vault.detect_state_from_location(loc)
            if loc_st and not cls.vault.is_state_in_target(loc_st):
                if source == "Federal" and Config.ALLOW_REMOTE_FEDERAL and is_remote:
                    return True, 12, "Remote Federal"
                return False, 0, "Out-of-target geography"
            contact = DataCleaner.clean_contact(item) or ""
            jur = cls.vault.resolve_jurisdiction(
                loc, agency, title, contact_str=contact, detected_state=loc_st
            )
            pinpoint = jur if jur and jur.get("entity_type") != "state" else None
            state_jur = jur if jur and jur.get("entity_type") == "state" else None
            if pinpoint:
                cls.last_enrichment["jurisdiction"] = pinpoint
                return True, cls._jurisdiction_points(pinpoint), (
                    f"Priority jurisdiction: {pinpoint['display_name']} ({pinpoint['state_abbr']})"
                )
            cls._init_city_regex()
            norm_loc = re.sub(r"\bmt\.\s*", "mount ", loc.lower())
            agency_title = re.sub(r"\bmt\.\s*", "mount ", f"{agency} {title}")
            m_ov = cls._OVERRIDE_CITY_RE.search(loc) or cls._OVERRIDE_CITY_RE.search(agency_title)
            if m_ov and (not loc_st or loc_st == Config.CITY_OVERRIDES.get(m_ov.group(0).lower())):
                ov_city = m_ov.group(0).title()
                ov_st = Config.CITY_OVERRIDES[m_ov.group(0).lower()]
                return True, 25, f"Priority city: {ov_city} ({ov_st})"
            scan_states = [loc_st] if loc_st in ("NY", "NJ", "PA") else ([] if loc_st else ["NY", "NJ", "PA"])
            for check_st in scan_states:
                cre = cls._CITY_RE.get(check_st)
                if not cre:
                    continue
                mm = cre.search(norm_loc) or cre.search(agency_title.lower())
                if mm:
                    city = cls._CANONICAL_CITY.get(mm.group(0).lower(), mm.group(0).title())
                    return True, 25, f"Priority city: {city}"
            if state_jur:
                cls.last_enrichment["jurisdiction"] = state_jur
                return True, cls._jurisdiction_points(state_jur), (
                    f"Priority jurisdiction: {state_jur['display_name']} ({state_jur['state_abbr']})"
                )
            return True, (14 if is_remote else 10), ("Remote" if is_remote else None)

        cls._init_city_regex()
        norm_loc = re.sub(r"\bmt\.\s*", "mount ", loc.lower())
        agency_title = re.sub(r"\bmt\.\s*", "mount ", f"{agency} {title}")

        m_ov = cls._OVERRIDE_CITY_RE.search(loc) or cls._OVERRIDE_CITY_RE.search(agency_title)
        has_non_target_state = bool(loc and cls._has_non_target_state(loc))
        if has_non_target_state:
            if source == "Federal" and Config.ALLOW_REMOTE_FEDERAL and is_remote:
                return True, 12, "Remote Federal"
            return False, 0, "Out-of-target geography"

        if m_ov:
            ov_city = m_ov.group(0).title()
            ov_st = Config.CITY_OVERRIDES[m_ov.group(0).lower()]
            return True, 25, f"Priority city: {ov_city} ({ov_st})"

        st = cls.location_state(loc)
        if not st:
            m_full = cls._TARGET_FULL_RE.search(loc)
            if m_full:
                st = cls._STATE_MAP[m_full.group(0).lower()]
            else:
                m_up = cls._TARGET_ABBR_UPPER_RE.search(loc)
                if m_up:
                    st = m_up.group(0).upper()

        if cls.vault:
            jur = cls.vault.resolve_jurisdiction(loc, agency, title, detected_state=st)
            if jur:
                cls.last_enrichment["jurisdiction"] = jur
                return True, 25, f"Priority city: {jur['display_name']} ({jur['state_abbr']})"

        if st:
            cre = cls._CITY_RE.get(st)
            if cre:
                mm = cre.search(norm_loc) or cre.search(agency_title.lower())
                if mm:
                    city = cls._CANONICAL_CITY.get(mm.group(0).lower(), mm.group(0).title())
                    return True, 25, f"Priority city: {city}"
            return True, 20, f"Target state {st}"

        if not cls._NON_TARGET_FULL_RE.search(agency_title):
            m_ag = cls._TARGET_FULL_RE.search(agency_title)
            if m_ag:
                ag_st = cls._STATE_MAP[m_ag.group(0).lower()]
                return True, 20, f"Target state {ag_st}"
            for check_st in ("NY", "NJ", "PA"):
                cre = cls._CITY_RE.get(check_st)
                if cre:
                    mm = cre.search(norm_loc) or cre.search(agency_title.lower())
                    if mm:
                        city = cls._CANONICAL_CITY.get(mm.group(0).lower(), mm.group(0).title())
                        return True, 24, f"Priority city: {city}"

        return True, (14 if is_remote else 10), ("Remote" if is_remote else None)

    @classmethod
    def _money_to_float(cls, number: str, suffix: str) -> Optional[float]:
        try:
            amount = float(number.replace(",", ""))
        except (TypeError, ValueError):
            return None
        token = (suffix or "").lower()
        if token in {"k"}:
            amount *= 1_000
        elif token in {"m", "million"}:
            amount *= 1_000_000
        elif token in {"b", "billion"}:
            amount *= 1_000_000_000
        return amount

    @classmethod
    def text_budget_exceeds_cap(cls, item: Dict[str, Any]) -> bool:
        haystack = f"{DataCleaner.display_text(item.get('title'))} {cls._text(item)}"
        for match in cls._MONEY_RE.finditer(haystack):
            amount = cls._money_to_float(match.group(1), match.group(2) or "")
            if amount is None or amount <= Config.HARD_MAX_CEILING:
                continue
            start = max(0, match.start() - 80)
            end = min(len(haystack), match.end() + 80)
            window = haystack[start:end].lower()
            if any(term in window for term in Config.BUDGET_INSURANCE_TERMS):
                continue
            if not any(term in window for term in Config.BUDGET_CONTEXT_TERMS):
                continue
            return True
        return False

    @classmethod
    def budget_match(
        cls,
        item: Dict[str, Any],
        source: str = "Federal",
        jur: Optional[Dict[str, Any]] = None,
    ) -> Tuple[bool, int, Optional[str]]:
        if cls.text_budget_exceeds_cap(item):
            return False, 0, "Text budget exceeds $500K cap"
        ceiling_cap = min(Config.MAX_BUDGET * Config.CEILING_FACTOR, Config.HARD_MAX_CEILING)
        mn = DataCleaner._parse_num(
            item.get("estimated_value_min")
            or item.get("estimated_value_low")
            or item.get("award_amount_min")
            or item.get("budget_min")
            or item.get("val_est_low")
        )
        mx = DataCleaner._parse_num(
            item.get("estimated_value_max")
            or item.get("estimated_value_high")
            or item.get("award_amount_max")
            or item.get("budget_max")
            or item.get("val_est_high")
        )
        single = None
        if mn is None and mx is None:
            single = DataCleaner._parse_num(
                item.get("estimated_value")
                or item.get("val_est")
                or item.get("award_amount")
                or item.get("value")
                or item.get("potential_value")
                or item.get("budget")
            )

        def _over_cap(value: Optional[float]) -> bool:
            return value is not None and value > Config.HARD_MAX_CEILING

        if _over_cap(single) or _over_cap(mn) or _over_cap(mx):
            return False, 0, "Budget above $500K cap"

        if single is None and mn is None and mx is None:
            if cls.vault:
                pts, reason = cls.vault.score_undisclosed_budget(source, jur)
                return True, pts, reason
            return True, 8, None
        if single is not None:
            if single < Config.MIN_BUDGET or single > ceiling_cap:
                return False, 0, "Budget out of band"
            return True, 15, "Budget fit"
        if mx is not None and mx < Config.MIN_BUDGET:
            return False, 0, "Budget below minimum"
        if mn is not None and mn > ceiling_cap:
            return False, 0, "Budget above $500K cap"
        if mx is not None and mx > ceiling_cap:
            return False, 0, "Budget above $500K cap"
        return True, 15, "Budget band fit"

    @staticmethod
    def deadline_days(item: Dict[str, Any]) -> Optional[int]:
        raw = DataCleaner.deadline_raw(item)
        if not raw:
            return None
        dt = DataCleaner.parse_date(raw)
        if not dt:
            return None
        return (dt - datetime.now(timezone.utc)).days

    @staticmethod
    def is_deadline_too_soon(item: Dict[str, Any]) -> bool:
        days = RelevanceScorer.deadline_days(item)
        return days is not None and days < Config.MIN_DAYS_UNTIL_DEADLINE

    @staticmethod
    def is_within_deadline_window(item: Dict[str, Any]) -> bool:
        days = RelevanceScorer.deadline_days(item)
        if days is None:
            return True
        return days <= Config.MAX_DAYS_UNTIL_DEADLINE

    @classmethod
    def evaluate(
        cls,
        item: Dict[str, Any],
        source: str,
        effective_naics: Optional[str] = None,
    ) -> Tuple[bool, int, List[str], str]:
        cls.last_enrichment = {}
        if cls.is_federal_item(item, source):
            return False, 0, ["federal_rejected"], "federal_rejected"
        if cls.notice_skip(item):
            return False, 0, ["notice_skipped"], "notice_skipped"
        if cls.set_aside_reject(item):
            return False, 0, ["set_aside_rejected"], "set_aside_rejected"
        scope_ok, scope_pts, scope_reason = cls.scope_gate(item, effective_naics=effective_naics)
        if not scope_ok:
            cat = scope_reason if scope_reason in {
                "security_or_ops_rejected", "cots_rejected", "scope_rejected"
            } else "scope_rejected"
            return False, 0, [scope_reason], cat
        geo_ok, geo_pts, geo_reason = cls.geo_gate(item, source=source)
        if not geo_ok:
            return False, 0, [geo_reason or "Out-of-target geography"], "geo_rejected"
        jur = cls.last_enrichment.get("jurisdiction") if cls.last_enrichment else None
        b_ok, b_pts, b_reason = cls.budget_match(item, source=source, jur=jur)
        if not b_ok:
            return False, 0, [b_reason or "Budget out of band"], "budget_rejected"

        reasons = [scope_reason]
        if geo_reason:
            reasons.append(geo_reason)
        if b_reason:
            reasons.append(b_reason)
        score = min(100, scope_pts + geo_pts + b_pts)
        if cls.vault:
            agency = DataCleaner.clean_agency(item)
            contact = DataCleaner.clean_contact(item)
            directory_contact = cls.vault.lookup_contact(agency, contact)
            if directory_contact:
                cls.last_enrichment["directory_contact"] = directory_contact
                score = min(100, score + Config.DIRECTORY_MATCH_BONUS)
                reasons.append("Directory Contact Match")
        return True, score, reasons, ""


def _build_stream_plan(config: Config) -> List[Dict[str, Any]]:
    streams: List[Dict[str, Any]] = []
    if config.HIGHERGOV_SEARCH_ID and not config.HIGHERGOV_SL_SEARCH_ID:
        streams.append({
            "stream_key": f"{config.EVAL_POLICY}:UNIFIED_SEARCH:{config.HIGHERGOV_SEARCH_ID}",
            "bucket": "search_unified",
            "default_source": "State/Local",
            "dynamic_source": True,
            "naics": None,
            "naics_trusted": False,
            "source_type": None,
            "search_id": config.HIGHERGOV_SEARCH_ID,
            "captured_date": None,
            "permanent_eof": False,
            "fallback_only": True,
            "max_pages": config.MAX_PAGES_TO_FETCH,
        })
        return streams

    preferred_naics = ["541511", "541512", "611420", "611430", "541519", "518210"]
    ordered_naics = [c for c in preferred_naics if c in config.NAICS_CODES] + [
        c for c in config.NAICS_CODES if c not in preferred_naics
    ]
    today_et = datetime.now(EASTERN_TZ).date()

    if config.HIGHERGOV_SL_SEARCH_ID:
        streams.append({
            "stream_key": f"{config.EVAL_POLICY}:SL_SEARCH:{config.HIGHERGOV_SL_SEARCH_ID}",
            "bucket": "sled_search",
            "default_source": "State/Local",
            "dynamic_source": False,
            "naics": None,
            "naics_trusted": False,
            "source_type": "sled",
            "search_id": config.HIGHERGOV_SL_SEARCH_ID,
            "captured_date": None,
            "permanent_eof": False,
            "fallback_only": False,
            "max_pages": config.MAX_PAGES_TO_FETCH,
        })
    else:
        for naics in ordered_naics:
            streams.append({
                "stream_key": f"{config.EVAL_POLICY}:SL_NAICS:{naics}",
                "bucket": "sled_naics",
                "default_source": "State/Local",
                "dynamic_source": False,
                "naics": naics,
                "naics_trusted": True,
                "source_type": "sled",
                "search_id": None,
                "captured_date": None,
                "permanent_eof": False,
                "fallback_only": False,
                "max_pages": config.MAX_PAGES_TO_FETCH,
            })
        for d_off in range(max(0, config.DATE_LOOKBACK_DAYS)):
            day_s = (today_et - timedelta(days=d_off)).strftime("%Y-%m-%d")
            streams.append({
                "stream_key": f"{config.EVAL_POLICY}:SL_DATE:{day_s}",
                "bucket": "sled_date",
                "default_source": "State/Local",
                "dynamic_source": False,
                "naics": None,
                "naics_trusted": False,
                "source_type": "sled",
                "search_id": None,
                "captured_date": day_s,
                "permanent_eof": d_off >= 2,
                "fallback_only": False,
                "max_pages": 10,
                "date_offset": d_off,
            })

    for d_off in range(max(0, config.DATE_LOOKBACK_DAYS)):
        day_s = (today_et - timedelta(days=d_off)).strftime("%Y-%m-%d")
        streams.append({
            "stream_key": f"{config.EVAL_POLICY}:UNIFIED_DATE:{day_s}",
            "bucket": "unified_date",
            "default_source": "State/Local",
            "dynamic_source": True,
            "naics": None,
            "naics_trusted": False,
            "source_type": None,
            "search_id": None,
            "captured_date": day_s,
            "permanent_eof": d_off >= 2,
            "fallback_only": True,
            "max_pages": 12,
        })
    for naics in ordered_naics:
        streams.append({
            "stream_key": f"{config.EVAL_POLICY}:UNIFIED_FALLBACK:{naics}",
            "bucket": "unified_naics",
            "default_source": "State/Local",
            "dynamic_source": True,
            "naics": naics,
            "naics_trusted": True,
            "source_type": None,
            "search_id": None,
            "captured_date": None,
            "permanent_eof": False,
            "fallback_only": True,
            "max_pages": config.MAX_PAGES_TO_FETCH,
        })
    return streams


def main() -> None:
    logger.info("=== TENDER COLLECTION BOT %s START ===", BUILD_TAG)
    config = Config()
    if not config.HIGHERGOV_API_KEY or not config.SLACK_BOT_TOKEN or not config.SLACK_CHANNEL_ID:
        logger.error("Missing required env vars: HIGHERGOV_API_KEY, SLACK_BOT_TOKEN, SLACK_CHANNEL_ID")
        return
    if not config.NAICS_CODES and not (
        config.HIGHERGOV_SEARCH_ID or config.HIGHERGOV_SL_SEARCH_ID or config.HIGHERGOV_FED_SEARCH_ID
    ):
        logger.error("Configure NAICS_CODES or HIGHERGOV_SEARCH_ID.")
        return

    n = config.MAX_TENDERS_PER_RUN
    sl_cap = n
    fed_cap = 0
    logger.info(
        "Target: %s tenders (State/Local=%s, Federal=%s) | budget $%s-$%s (ceiling x%s) | "
        "window %s-%sd | record cap %s/run | policy %s",
        n, sl_cap, fed_cap, config.MIN_BUDGET, config.MAX_BUDGET, config.CEILING_FACTOR,
        config.MIN_DAYS_UNTIL_DEADLINE, config.MAX_DAYS_UNTIL_DEADLINE,
        config.MAX_RECORDS_PER_RUN, config.EVAL_POLICY,
    )

    http_client: Optional[ResilientHttpClient] = None
    state_store: Optional[StateStore] = None
    vault: Optional[VaultEnricher] = None
    collected = 0
    posted = {"State/Local": 0, "Federal": 0}
    stats = {
        "pages_fetched": 0,
        "records_fetched": 0,
        "streams_collapsed": 0,
        "posted": 0,
        "backfill_posted": 0,
        "duplicate_skipped": 0,
        "previously_decided": 0,
        "slack_duplicate_skipped": 0,
        "expired_skipped": 0,
        "deadline_too_far": 0,
        "deadline_too_soon": 0,
        "federal_rejected": 0,
        "notice_skipped": 0,
        "wosb_rejected": 0,
        "set_aside_rejected": 0,
        "cots_rejected": 0,
        "security_or_ops_rejected": 0,
        "scope_rejected": 0,
        "geo_rejected": 0,
        "budget_rejected": 0,
        "unidentifiable": 0,
    }
    abort = False

    try:
        http_client = ResilientHttpClient(
            timeout=config.REQUEST_TIMEOUT,
            max_file_size_mb=config.MAX_FILE_SIZE_MB,
            file_timeout=config.FILE_TIMEOUT,
            max_calls=config.MAX_API_CALLS,
            max_records=config.MAX_RECORDS_PER_RUN,
            min_interval_sec=config.MIN_API_INTERVAL_SEC,
        )
        state_store = StateStore(config.STATE_DB_PATH)
        vault = VaultEnricher(
            config.VAULT_DB_PATH,
            config.TARGET_STATES,
            priority_states=config.PRIORITY_STATES,
        )
        vault.merge_discovered_contacts(state_store.load_discovered_contacts())
        RelevanceScorer.vault = vault
        hg = HigherGovClient(http_client, config.HIGHERGOV_API_KEY, page_size=config.PAGE_SIZE)
        slack = SlackService(
            token=config.SLACK_BOT_TOKEN,
            channel_id=config.SLACK_CHANNEL_ID,
            sender_name=config.SENDER_NAME,
            http_client=http_client,
            api_key=config.HIGHERGOV_API_KEY,
            max_docs=config.MAX_DOCS_PER_TENDER,
            include_extras=config.INCLUDE_EXTRA_FIELDS,
            include_match_reason=config.INCLUDE_MATCH_REASON,
            timeout=config.SLACK_TIMEOUT,
        )

        known = state_store.count()
        logger.info("State DB loaded: %s tracked IDs.", known)
        if known == 0:
            logger.warning("State DB is empty (first run or cache miss; Slack channel memory remains active).")
        slack_topics = slack.load_channel_memory()
        logger.info("Slack channel memory loaded: %s recent fingerprints.", len(slack_topics))

        streams = _build_stream_plan(config)
        streams_by_key: Dict[str, Dict[str, Any]] = {st["stream_key"]: st for st in streams}
        used_buckets = {st["bucket"] for st in streams if not st["fallback_only"]}

        seen_in_run: Set[str] = set()
        queued_in_run: Set[str] = set()
        exhausted_streams: Set[str] = set()
        started_streams: Set[str] = set()

        stream_queues: Dict[str, List[int]] = {}
        stream_next_urls: Dict[Tuple[str, int], str] = {}
        stream_page1_sigs: Dict[str, Tuple[str, ...]] = {}
        # bucket -> (owner_skey, page1_sig)
        bucket_page1_sigs: Dict[str, Tuple[str, Tuple[str, ...]]] = {}
        # page1_sig -> (owner_skey, owner_bucket)
        global_page1_sigs: Dict[Tuple[str, ...], Tuple[str, str]] = {}
        stream_empty_streaks: Dict[str, int] = {}

        for st in streams:
            skey = st["stream_key"]
            exh_id = DataCleaner.get_exhausted_id(skey, permanent=st["permanent_eof"])
            if state_store.is_seen_any([exh_id]):
                if st["permanent_eof"]:
                    exhausted_streams.add(skey)
                    continue
                stream_queues[skey] = [1]
            else:
                cur = state_store.get_cursor(skey)
                historical_date = st.get("bucket") == "sled_date" and int(st.get("date_offset") or 0) >= 2
                if historical_date and cur > 2:
                    stream_queues[skey] = list(range(cur, st["max_pages"] + 1))
                elif historical_date:
                    stream_queues[skey] = list(range(2, st["max_pages"] + 1))
                else:
                    stream_queues[skey] = [1] + list(range(max(2, cur), st["max_pages"] + 1))

        overflow_pool: List[Tuple[int, str, Dict[str, Any], List[str], List[str], List[str], Dict[str, Any]]] = []

        def _collapse_bucket_siblings(target_bucket: str, keep_skey: str) -> int:
            collapsed_cnt = 0
            for other in streams:
                okey = other["stream_key"]
                if other["bucket"] == target_bucket and okey != keep_skey and okey not in exhausted_streams:
                    stream_queues[okey] = []
                    exhausted_streams.add(okey)
                    collapsed_cnt += 1
            stats["streams_collapsed"] += collapsed_cnt
            return collapsed_cnt

        def _deliver_candidate(
            item: Dict[str, Any],
            source: str,
            score: int,
            reasons: List[str],
            cands: List[str],
            variants: List[str],
            is_backfill: bool,
            enrichment: Optional[Dict[str, Any]] = None,
        ) -> bool:
            nonlocal collected
            link = DataCleaner.build_highergov_url(item)
            committed = {"done": False}

            def _commit(c: List[str] = cands) -> None:
                if not committed["done"]:
                    seen_in_run.update(c)
                    state_store.mark_seen(c, checkpoint=True)
                    committed["done"] = True

            if slack.post_tender(
                item=item,
                highergov_link=link,
                hg_client=hg,
                on_main_posted=_commit,
                relevance_reasons=[f"Fit {score}/100"] + reasons,
                enrichment=enrichment,
            ):
                _commit()
                if vault:
                    contact_name, contact_email, contact_phone = vault.extract_structured_contact(item)
                    agency_raw = DataCleaner.clean_agency(item) or ""
                    state_store.save_discovered_contact(
                        contact_name,
                        contact_email,
                        contact_phone,
                        agency_raw,
                        link,
                        state_abbr=str((enrichment or {}).get("jurisdiction", {}).get("state_abbr") or "")
                        if isinstance((enrichment or {}).get("jurisdiction"), dict)
                        else "",
                    )
                    vault.merge_discovered_contacts(
                        [
                            {
                                "name": contact_name,
                                "email": contact_email,
                                "email_valid": 1 if contact_email else 0,
                                "phone": contact_phone,
                                "agency_raw": agency_raw,
                                "agency_norm": normalize_agency_key(agency_raw),
                            }
                        ]
                    )
                slack_topics.update(variants)
                collected += 1
                posted[source] += 1
                stats["posted"] += 1
                if is_backfill:
                    stats["backfill_posted"] += 1
                logger.info(
                    "Collected [%s%s] (%s/%s): %s",
                    source,
                    " - backfill" if is_backfill else "",
                    collected,
                    n,
                    DataCleaner.display_text(item.get("title"))[:70],
                )
                return True
            return False

        def _drain_overflow(source_caps: Dict[str, int], is_backfill: bool) -> None:
            nonlocal collected
            if not overflow_pool or collected >= n:
                return
            overflow_pool.sort(
                key=lambda e: (
                    1 if any(
                        "Priority city" in r or "Priority jurisdiction" in r or "Target state" in r for r in e[3]
                    ) else 0,
                    1 if e[1] == "State/Local" else 0,
                    e[0],
                ),
                reverse=True,
            )
            remaining: List[Tuple[int, str, Dict[str, Any], List[str], List[str], List[str], Dict[str, Any]]] = []
            for entry in overflow_pool:
                score, src, item, reasons, cands, variants, enrichment = entry
                if collected >= n or posted[src] >= source_caps[src]:
                    remaining.append(entry)
                    continue
                if any(c in seen_in_run for c in cands) or (variants and any(v in slack_topics for v in variants)):
                    continue
                _deliver_candidate(item, src, score, reasons, cands, variants, is_backfill, enrichment=enrichment)
            overflow_pool[:] = remaining

        def _run_wave_pass(source_caps: Dict[str, int], is_backfill: bool) -> None:
            nonlocal collected, abort
            made_progress = True
            while made_progress and not abort and collected < n:
                made_progress = False
                primary_buckets_dead = all(http_client.unhealthy(b) for b in used_buckets)

                for st in streams:
                    if abort or collected >= n:
                        break
                    if http_client.auth_failed or http_client.quota_exceeded:
                        abort = True
                        break
                    if st["fallback_only"] and not primary_buckets_dead:
                        continue

                    skey = st["stream_key"]
                    bucket = st["bucket"]
                    if skey in exhausted_streams or http_client.unhealthy(bucket):
                        continue
                    if hg.dateless_naics_unsupported and st["naics"] and not st["captured_date"] and not st["search_id"]:
                        stream_queues[skey] = []
                        exhausted_streams.add(skey)
                        continue

                    p_queue = stream_queues.get(skey)
                    if not p_queue:
                        exhausted_streams.add(skey)
                        continue
                    if not st["dynamic_source"] and posted[st["default_source"]] >= source_caps[st["default_source"]]:
                        continue
                    if http_client.budget_exhausted():
                        logger.info(
                            "Run record/call cap reached (%s records, %s calls); preserving monthly quota.",
                            http_client.records_fetched, http_client.calls,
                        )
                        abort = True
                        break

                    exh_id = DataCleaner.get_exhausted_id(skey, permanent=st["permanent_eof"])
                    pages_this_wave = 0
                    consec_db_dup = 0

                    while p_queue and pages_this_wave < config.PAGES_PER_WAVE:
                        if abort or collected >= n:
                            break
                        if not st["dynamic_source"] and posted[st["default_source"]] >= source_caps[st["default_source"]]:
                            break
                        if http_client.unhealthy(bucket) or http_client.budget_exhausted():
                            if http_client.auth_failed or http_client.quota_exceeded or http_client.budget_exhausted():
                                abort = True
                            break

                        page = p_queue[0]
                        started_streams.add(skey)
                        items, nxt_url, reached_eof, dropped_src = hg.fetch_page(
                            page=page,
                            bucket=bucket,
                            naics=st["naics"],
                            source_type=st["source_type"],
                            search_id=st["search_id"],
                            captured_date=st["captured_date"],
                            next_url=stream_next_urls.get((skey, page)),
                        )
                        if dropped_src:
                            st["dynamic_source"] = True

                        if http_client.auth_failed or http_client.quota_exceeded:
                            abort = True
                            break

                        pages_this_wave += 1
                        made_progress = True
                        stats["pages_fetched"] += 1
                        stats["records_fetched"] = http_client.records_fetched

                        if nxt_url:
                            stream_next_urls[(skey, page + 1)] = nxt_url

                        if not items:
                            p_queue.pop(0)
                            if reached_eof:
                                state_store.set_cursor(skey, 2)
                                state_store.mark_seen([exh_id])
                                stream_queues[skey] = []
                                exhausted_streams.add(skey)
                            break

                        cur_sig = hg._top_sig(items)
                        if page == 1:
                            stream_page1_sigs[skey] = cur_sig
                            if len(cur_sig) >= 3:
                                b_prior = bucket_page1_sigs.get(bucket)
                                if b_prior is not None and b_prior[0] != skey and b_prior[1] == cur_sig:
                                    # Endpoint is ignoring this bucket's filter: untrust NAICS on owner & collapse ALL siblings now
                                    owner_st = streams_by_key.get(b_prior[0])
                                    if owner_st:
                                        owner_st["naics_trusted"] = False
                                    collapsed_n = _collapse_bucket_siblings(bucket, keep_skey=b_prior[0])
                                    logger.info(
                                        "Stream %s duplicates %s in bucket [%s] (filter ignored); collapsed %s sibling stream(s) so budget goes deep.",
                                        skey, b_prior[0], bucket, collapsed_n,
                                    )
                                    break
                                if b_prior is None:
                                    bucket_page1_sigs[bucket] = (skey, cur_sig)

                                g_prior = global_page1_sigs.get(cur_sig)
                                if g_prior is not None and g_prior[0] != skey:
                                    owner_st = streams_by_key.get(g_prior[0])
                                    if owner_st:
                                        owner_st["dynamic_source"] = True
                                        owner_st["naics_trusted"] = False
                                    collapsed_n = _collapse_bucket_siblings(bucket, keep_skey=g_prior[0])
                                    logger.info(
                                        "Stream %s duplicates cross-bucket stream %s (source_type ignored); promoted owner to dynamic & collapsed %s stream(s).",
                                        skey, g_prior[0], collapsed_n,
                                    )
                                    break
                                if g_prior is None:
                                    global_page1_sigs[cur_sig] = (skey, bucket)
                        elif cur_sig and cur_sig == stream_page1_sigs.get(skey):
                            stream_queues[skey] = []
                            exhausted_streams.add(skey)
                            break

                        page_fresh = 0
                        broke_mid_page = False
                        eff_naics = st["naics"] if st.get("naics_trusted") else None
                        page_passes: List[
                            Tuple[int, str, Dict[str, Any], List[str], List[str], List[str], Dict[str, Any]]
                        ] = []

                        for item in items:
                            # Only stop mid-page if total run quota (20) is complete; otherwise buffer overflow from this paid page
                            if collected >= n or abort:
                                broke_mid_page = True
                                break
                            try:
                                RelevanceScorer.last_enrichment = {}
                                cands = DataCleaner.get_candidate_ids(item)
                                if not cands:
                                    stats["unidentifiable"] += 1
                                    continue
                                if any(c in seen_in_run for c in cands) or any(c in queued_in_run for c in cands):
                                    continue

                                if state_store.is_seen_any(cands):
                                    stats["duplicate_skipped"] += 1
                                    seen_in_run.update(cands)
                                    consec_db_dup += 1
                                    if consec_db_dup >= config.MAX_CONSECUTIVE_DUPLICATES:
                                        broke_mid_page = True
                                        break
                                    continue
                                consec_db_dup = 0

                                item_source = (
                                    hg.classify_source(item, st["default_source"])
                                    if st["dynamic_source"]
                                    else st["default_source"]
                                )
                                if RelevanceScorer.is_federal_item(item, item_source):
                                    stats["federal_rejected"] += 1
                                    seen_in_run.update(cands)
                                    state_store.mark_seen(cands, commit=False)
                                    continue
                                eval_id = DataCleaner.get_eval_id(item_source, item, cands)
                                window_id = DataCleaner.get_window_id(cands)

                                if (
                                    eval_id in seen_in_run
                                    or window_id in seen_in_run
                                    or state_store.is_seen_any([eval_id, window_id])
                                ):
                                    stats["previously_decided"] += 1
                                    seen_in_run.add(eval_id)
                                    continue

                                page_fresh += 1

                                variants = DataCleaner.topic_variants(item)
                                if variants and any(v in slack_topics for v in variants):
                                    stats["slack_duplicate_skipped"] += 1
                                    seen_in_run.update(cands)
                                    state_store.mark_seen(cands, commit=False)
                                    continue

                                if DataCleaner.is_expired(item):
                                    stats["expired_skipped"] += 1
                                    seen_in_run.update(cands)
                                    state_store.mark_seen(cands, commit=False)
                                    continue

                                if RelevanceScorer.notice_skip(item):
                                    stats["notice_skipped"] += 1
                                    seen_in_run.update(cands)
                                    state_store.mark_seen(cands, commit=False)
                                    continue

                                if RelevanceScorer.wosb_reject(item):
                                    stats["wosb_rejected"] += 1
                                    stats["set_aside_rejected"] += 1
                                    seen_in_run.update(cands)
                                    state_store.mark_seen(cands, commit=False)
                                    continue

                                if RelevanceScorer.is_deadline_too_soon(item):
                                    stats["deadline_too_soon"] += 1
                                    seen_in_run.add(window_id)
                                    state_store.mark_seen([window_id], commit=False)
                                    continue

                                if not RelevanceScorer.is_within_deadline_window(item):
                                    stats["deadline_too_far"] += 1
                                    seen_in_run.add(window_id)
                                    state_store.mark_seen([window_id], commit=False)
                                    continue

                                ok, score, reasons, rej_cat = RelevanceScorer.evaluate(
                                    item, source=item_source, effective_naics=eff_naics
                                )
                                if not ok:
                                    stats[rej_cat] = stats.get(rej_cat, 0) + 1
                                    seen_in_run.add(eval_id)
                                    state_store.mark_seen([eval_id], commit=False)
                                    continue

                                enrichment = dict(RelevanceScorer.last_enrichment) if RelevanceScorer.last_enrichment else {}
                                page_passes.append((score, item_source, item, reasons, cands, variants, enrichment))
                            except Exception as e:
                                logger.error("Item processing error (skipping): %s", _redact_secrets(e))
                                continue

                        page_passes.sort(
                            key=lambda entry: (
                                1 if (entry[6].get("jurisdiction") or {}).get("entity_type") not in (None, "", "state") else 0,
                                1 if entry[6].get("directory_contact") else 0,
                                1 if entry[1] == "State/Local" else 0,
                                entry[0],
                            ),
                            reverse=True,
                        )
                        for score, item_source, item, reasons, cands, variants, enrichment in page_passes:
                            if collected >= n or abort:
                                broke_mid_page = True
                                break
                            if posted[item_source] >= source_caps[item_source]:
                                queued_in_run.update(cands)
                                overflow_pool.append((score, item_source, item, reasons, cands, variants, enrichment))
                                continue
                            if any(c in seen_in_run for c in cands) or (variants and any(v in slack_topics for v in variants)):
                                continue
                            _deliver_candidate(
                                item,
                                item_source,
                                score,
                                reasons,
                                cands,
                                variants,
                                is_backfill,
                                enrichment=enrichment,
                            )

                        state_store.flush()
                        if broke_mid_page:
                            if page >= 2:
                                state_store.set_cursor(skey, page)
                            if consec_db_dup >= config.MAX_CONSECUTIVE_DUPLICATES:
                                p_queue.pop(0)
                            break

                        p_queue.pop(0)
                        if reached_eof or page >= st["max_pages"]:
                            state_store.set_cursor(skey, 2)
                            state_store.mark_seen([exh_id])
                            stream_queues[skey] = []
                            exhausted_streams.add(skey)
                            break
                        elif page >= 2:
                            state_store.set_cursor(skey, page + 1)
                            if page_fresh == 0:
                                streak = stream_empty_streaks.get(skey, 0) + 1
                                stream_empty_streaks[skey] = streak
                                if streak >= config.EMPTY_PAGE_LIMIT:
                                    exhausted_streams.add(skey)
                                    break
                            else:
                                stream_empty_streaks[skey] = 0

        # Pass 1: 100% State/Local. Federal cap stays 0.
        _run_wave_pass({"State/Local": sl_cap, "Federal": fed_cap}, is_backfill=False)

        # Pass 2: SLED-only backfill. Federal remains 0.
        if collected < n and not http_client.auth_failed and not http_client.quota_exceeded:
            full_caps = {"State/Local": n, "Federal": 0}
            _drain_overflow(full_caps, is_backfill=True)
            if collected < n and not abort:
                logger.info("Cross-fill backfill scanning for %s remaining slot(s)...", n - collected)
                _run_wave_pass(full_caps, is_backfill=True)
                _drain_overflow(full_caps, is_backfill=True)

        stats["records_fetched"] = http_client.records_fetched
        logger.info("Collection complete. Stats: %s", stats)
        logger.info(
            "Collected: %s/%s (State/Local=%s, Federal=%s) | Pages=%s | Collapsed=%s | Records=%s/%s | HTTP calls=%s",
            collected, n, posted["State/Local"], posted["Federal"], stats["pages_fetched"],
            stats["streams_collapsed"], http_client.records_fetched, config.MAX_RECORDS_PER_RUN, http_client.calls,
        )

        # Mutually exclusive, 24h-deduplicated operational diagnosis (at most ONE Slack message when collected == 0)
        today_s = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if http_client.quota_exceeded:
            logger.critical(
                "HigherGov monthly record limit reached (%s). Key is valid; collection paused until quota resets or limit is raised.",
                http_client.quota_detail,
            )
            if collected == 0:
                zero_id = f"alert:{today_s}:zero_collection"
                if not state_store.is_seen_any([zero_id]) and not slack.has_recent_zero_alert():
                    state_store.mark_seen([zero_id], checkpoint=True)
                    slack._safe_message(
                        f"Collection run finished with 0 tenders. Diagnosis: HigherGov monthly record quota exhausted ({DataCleaner.escape_for_slack(http_client.quota_detail)})."
                        f" | Stats: {json.dumps(stats)}",
                        unfurl=False,
                    )
        elif http_client.auth_failed:
            logger.critical("HigherGov authentication failed (%s).", http_client.auth_detail)
            if config.ALERT_ON_AUTH_FAILURE:
                alert_id = f"alert:{today_s}:highergov_auth"
                if state_store.is_seen_any([alert_id]) or slack.has_recent_auth_alert():
                    logger.warning("Auth failure already alerted within last 24h; suppressing duplicate Slack alert.")
                else:
                    link = (
                        SlackService._safe_slack_url(f"{config.GITHUB_REPO_URL}/settings/secrets/actions/HIGHERGOV_API_KEY")
                        if config.GITHUB_REPO_URL
                        else "GitHub repo -> Settings -> Secrets and variables -> Actions -> HIGHERGOV_API_KEY"
                    )
                    detail_note = f" ({DataCleaner.escape_for_slack(http_client.auth_detail)})" if http_client.auth_detail else ""
                    state_store.mark_seen([alert_id], checkpoint=True)
                    slack._safe_message(
                        f"HigherGov API key expired or invalid{detail_note} - tender collection paused. "
                        f"Update HIGHERGOV_API_KEY at {link} and re-run.",
                        unfurl=False,
                    )
        elif collected == 0:
            if stats["records_fetched"] == 0:
                reason = "API returned zero records (plan/param restriction)."
            else:
                reason = "Records scanned but none passed gates: " + json.dumps(stats)
            logger.critical("ZERO-COLLECTION RUN: %s", reason)
            zero_id = f"alert:{today_s}:zero_collection"
            if not state_store.is_seen_any([zero_id]) and not slack.has_recent_zero_alert():
                state_store.mark_seen([zero_id], checkpoint=True)
                slack._safe_message(
                    "Collection run finished with 0 tenders. Diagnosis: " + reason
                    + " | Stats: " + json.dumps(stats)
                    + " | Action: verify HIGHERGOV_API_KEY / plan filters; targeting gates unchanged.",
                    unfurl=False,
                )
    except Exception as e:
        logger.critical("Fatal collector error: %s", _redact_secrets(e))
    finally:
        logger.info("Final stats at exit: %s", stats)
        RelevanceScorer.vault = None
        RelevanceScorer.last_enrichment = {}
        if state_store:
            state_store.close()
        if http_client:
            http_client.session.close()


if __name__ == "__main__":
    main()
