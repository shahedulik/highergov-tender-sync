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

BUILD_TAG = "v15.5-20quota-clean-summary"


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


def _redact_secrets(text: Any) -> str:
    s = str(text or "")
    s = re.sub(r"(api_key=)[^&\s\"')]+", r"\1REDACTED", s, flags=re.I)
    s = re.sub(r"xox[baprs]-[A-Za-z0-9-]+", "xox-REDACTED", s)
    return s


class Config:
    HIGHERGOV_API_KEY = os.getenv("HIGHERGOV_API_KEY", "").strip()
    HIGHERGOV_SL_SEARCH_ID = os.getenv("HIGHERGOV_SL_SEARCH_ID", "").strip()
    HIGHERGOV_FED_SEARCH_ID = os.getenv("HIGHERGOV_FED_SEARCH_ID", "").strip()
    SLACK_BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN", "").strip()
    SLACK_CHANNEL_ID = os.getenv("SLACK_CHANNEL_ID", "").strip()
    SENDER_NAME = os.getenv("SENDER_NAME", "Shahedul Islam")
    GITHUB_REPO_URL = os.getenv("GITHUB_REPO_URL", "").strip().rstrip("/")

    MAX_TENDERS_PER_RUN = _env_int("MAX_TENDERS_PER_RUN", 20)
    NAICS_CODES = [c.strip() for c in os.getenv(
        "NAICS_CODES",
        "541511,541512,541519,518210,513210,511210,541611,541618,541690,"
        "541430,541810,541890,541910,611430,611710,561499,512191,541370"
    ).split(",") if c.strip()]
    TIER1_NAICS = {
        "541511", "541512", "541519", "518210", "513210", "511210",
        "541611", "541618", "541690",
    }
    TIER3_GOODS_NAICS = {"423430", "423420", "443142", "334111", "334112", "334118"}

    STATE_DB_PATH = os.getenv("STATE_DB_PATH", "seen_ids.db")
    REQUEST_TIMEOUT = _env_int("REQUEST_TIMEOUT", 25)
    SLACK_TIMEOUT = _env_int("SLACK_TIMEOUT", 120)
    FILE_TIMEOUT = _env_int("FILE_TIMEOUT", 120)
    MAX_FILE_SIZE_MB = _env_int("MAX_FILE_SIZE_MB", 50)

    # Pagination, rate-limit pacing, and date-harvest settings
    PAGE_SIZE = _env_int("PAGE_SIZE", 100)
    MIN_API_INTERVAL_SEC = _env_float("MIN_API_INTERVAL_SEC", 0.65)
    MAX_PAGES_TO_FETCH = _env_int("MAX_PAGES_TO_FETCH", 30)
    PAGES_PER_WAVE = _env_int("PAGES_PER_WAVE", 2)
    DATE_LOOKBACK_DAYS = _env_int("DATE_LOOKBACK_DAYS", 21)
    MAX_DATE_STREAM_PAGES = _env_int("MAX_DATE_STREAM_PAGES", 15)
    MAX_API_CALLS = _env_int("MAX_API_CALLS", 900)
    MAX_DOCS_PER_TENDER = _env_int("MAX_DOCS_PER_TENDER", 10)
    MAX_CONSECUTIVE_DUPLICATES = _env_int("MAX_CONSECUTIVE_DUPLICATES", 300)
    EMPTY_PAGE_LIMIT = _env_int("EMPTY_PAGE_LIMIT", 10)

    # Summary formatting: strict 2-3 lines max (~260 characters)
    MAX_SUMMARY_CHARS = _env_int("MAX_SUMMARY_CHARS", 260)
    MAX_SUMMARY_SENTENCES = _env_int("MAX_SUMMARY_SENTENCES", 2)
    INCLUDE_EXTRA_FIELDS = _env_bool("INCLUDE_EXTRA_FIELDS", True)

    # Value bands ($10k-$100k core, $100k-$500k stretch; tolerant ceiling for noisy HigherGov AI estimates)
    MIN_BUDGET = _env_int("MIN_BUDGET", 10000)
    MAX_BUDGET = _env_int("MAX_BUDGET", 100000)
    STRETCH_MAX = _env_int("STRETCH_MAX", 500000)
    AI_EST_HARD_FLOOR_MAX = _env_int("AI_EST_HARD_FLOOR_MAX", 2000000)

    # Weighted fit thresholds (Scope 45, Comp 35, Geo 15, Size 5 = 100)
    MIN_RELEVANCE_SCORE = _env_int("MIN_RELEVANCE_SCORE", 70)
    ALLOW_RESERVE_FILL = _env_bool("ALLOW_RESERVE_FILL", True)
    RESERVE_MIN_SCORE = _env_int("RESERVE_MIN_SCORE", 56)
    ALLOW_REMOTE_FEDERAL = _env_bool("ALLOW_REMOTE_FEDERAL", True)
    W_SCOPE, W_COMP, W_GEO, W_SIZE = 45, 35, 15, 5
    STATE_LOCAL_RATIO = 0.8
    MAX_DAYS_UNTIL_DEADLINE = _env_int("MAX_DAYS_UNTIL_DEADLINE", 75)

    # Bumped policy namespace unlocks items previously dropped by v15.4 AI-value/geo filters
    EVAL_POLICY = os.getenv("EVAL_POLICY", "").strip() or (
        f"v15.5-p{MIN_RELEVANCE_SCORE}-r{RESERVE_MIN_SCORE}-"
        f"{MIN_BUDGET}-{STRETCH_MAX}-{MAX_DAYS_UNTIL_DEADLINE}"
    )

    WOSB_TOKENS = ["wosb", "edwosb", "women-owned", "women owned", "women's small business"]

    SOFTWARE_DELIVERY = [
        "implementation", "integration", "migration", "configuration", "deployment",
        "customization", "modernization", "custom development", "software development",
        "application development", "web development", "website redesign", "website development",
        "mobile application", "mobile app", "software as a service", "saas",
        "cloud migration", "cloud hosting", "vendor-hosted", "hosted solution",
        "system integration", "api integration", "data migration", "workflow automation",
        "erp", "crm", "ecm", "cms", "lms", "ehr", "emr", "itsm", "content management",
        "case management", "permitting", "licensing", "data platform", "data warehouse",
        "business intelligence", "analytics platform", "dashboard", "document management",
        "records management", "grant management", "web portal", "portal", "gis",
        "geospatial", "asset management", "work order", "311", "chatbot",
        "artificial intelligence", "machine learning", "generative ai", "cybersecurity software",
        "software maintenance", "software support", "software licensing", "digital transformation",
        "database", "sharepoint", "salesforce", "servicenow", "drupal", "wordpress",
        "billing system", "utility billing", "scheduling system", "learning management",
        "electronic health", "financial system", "hris", "payroll system", "ticketing system",
    ]
    TITLE_DELIVERY = [
        "website", "web design", "web services", "web portal", "web-based", "digital marketing",
        "artificial intelligence", "machine learning", "software", "crm", "erp", "ecm",
        "cms", "lms", "ehr", "emr", "itsm", "portal", "platform", "automation", "gis", "data",
        "system", "application", "mobile app", "saas", "cloud", "ai", "cybersecurity",
        "dashboard", "database", "analytics", "it services", "information technology",
        "permitting", "modernization", "intranet", "redesign",
    ]
    SYSTEM_NOUNS = [
        "erp", "crm", "ecm", "cms", "gis", "sis", "lms", "ehr", "emr", "itsm", "permitting",
        "case management", "content management", "data platform", "data warehouse",
        "portal", "grant management", "asset management", "website", "utility billing",
        "document management", "records management", "work order", "311", "chatbot",
        "dashboard", "billing system", "ticketing",
    ]
    GOODS_TERMS = [
        "computers", "computer hardware", "hardware", "equipment", "laptops", "desktops",
        "devices", "peripherals", "supplies", "refresh", "fleet", "monitors", "printers",
        "servers", "chromebooks", "tablets", "network gear", "cabling", "toner",
    ]
    ADVISORY_TERMS = [
        "marketing plan", "advertising", "branding", "public relations", "workforce",
        "job training", "youth training", "strategic plan", "feasibility study",
        "assessment", "audit", "consulting study", "training services",
        "instructional coaching", "parent engagement",
    ]
    SKIP_NOTICE_TYPES = [
        "rfi", "sources sought", "sources-sought", "presolicitation", "pre-solicitation",
        "market research", "request for information", "notice of intent",
        "intent to sole source", "sole source notice", "auction", "surplus sale", "sale of",
    ]
    SKIP_NOTICE_TYPE_ONLY = ["forecast", "special notice", "award notice", "justification", "grant"]
    REMOTE_TERMS = [
        "remote", "virtual", "online", "telework", "off-site", "offsite",
        "cloud-based", "cloud hosted", "vendor-hosted", "contractor-hosted",
        "contractor facility", "contractor's facility", "work from home",
        "anywhere in the u.s", "nationwide", "saas", "software as a service",
    ]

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
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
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
            logger.warning("WAL unavailable; using default journal mode.")
        self.conn.execute("PRAGMA busy_timeout=5000;")
        self.conn.execute("CREATE TABLE IF NOT EXISTS seen_ids (id TEXT PRIMARY KEY)")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS stream_cursors ("
            "stream_key TEXT PRIMARY KEY, "
            "next_page INTEGER NOT NULL, "
            "updated_at TEXT NOT NULL)"
        )
        self.conn.commit()

    def prune_stale_daily_ids(self) -> None:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.conn.execute(
            "DELETE FROM seen_ids WHERE id >= 'dtf:0' AND id < ?", (f"dtf:{today}:",)
        )
        self.conn.execute(
            "DELETE FROM seen_ids WHERE id >= 'exh:0' AND id < ?", (f"exh:{today}:",)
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
        if not ids:
            return False
        ph = ",".join("?" * len(ids))
        try:
            return (
                self.conn.execute(
                    "SELECT 1 FROM seen_ids WHERE id IN (" + ph + ") LIMIT 1", ids
                ).fetchone()
                is not None
            )
        except sqlite3.DatabaseError:
            logger.critical("State read failed; rebuilding, failing open.")
            self._rebuild()
            return False

    def mark_seen(self, ids: List[str], checkpoint: bool = False) -> None:
        if not ids:
            return
        try:
            self._insert(ids, checkpoint)
        except sqlite3.DatabaseError:
            logger.critical("State write failed; rebuilding, retrying once.")
            self._rebuild()
            self._insert(ids, checkpoint)

    def _insert(self, ids: List[str], checkpoint: bool = False) -> None:
        self.conn.executemany(
            "INSERT OR IGNORE INTO seen_ids (id) VALUES (?)", [(i,) for i in ids if i]
        )
        self.conn.commit()
        if checkpoint:
            try:
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except sqlite3.DatabaseError:
                pass

    def _rebuild(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass
        try:
            os.replace(self.db_path, self.db_path + ".corrupt-" + str(int(time.time())))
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
        "notice", "tbd", "tba", "to be determined", "to be announced",
    }
    DATE_FORMATS = (
        "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%m/%d/%Y",
        "%m/%d/%Y %H:%M", "%m/%d/%Y %I:%M %p", "%d-%b-%Y",
    )
    DATE_ONLY_FORMATS = {"%Y-%m-%d", "%m/%d/%Y", "%d-%b-%Y"}
    BASE_URL = "https://www.highergov.com/contract-opportunity/"

    # Regexes for clean 2-3 line executive summaries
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
    def unwrap_text(val: Any, preferred_keys: Tuple[str, ...] = ("description", "name", "title", "type", "code")) -> str:
        if val is None or isinstance(val, bool):
            return ""
        if isinstance(val, dict):
            parts = []
            for k in preferred_keys:
                v = val.get(k)
                if v and not isinstance(v, (dict, list, bool)):
                    t = DataCleaner.display_text(v)
                    if t and t not in parts:
                        parts.append(t)
            return " - ".join(parts[:2])
        if isinstance(val, list):
            items = [DataCleaner.unwrap_text(x, preferred_keys) for x in val]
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
            t = DataCleaner.unwrap_text(v, ("type", "description", "name", "title"))
            if t and t.lower() not in {"none", "null", "n/a", "unknown"}:
                return t
        return ""

    @staticmethod
    def set_aside_text(item: Dict[str, Any]) -> str:
        for k in ("set_aside", "type_of_set_aside", "set_aside_type"):
            v = item.get(k)
            if v is None:
                continue
            t = DataCleaner.unwrap_text(v, ("description", "name", "title", "code"))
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
        out: List[str] = []
        if title:
            nt = DataCleaner.normalize_text(title)
            if len(nt) >= 30:
                out.append(nt[:160])
            if agency:
                comb = DataCleaner.normalize_text(agency + " " + title)
                if len(comb) >= 30:
                    out.append(comb[:160])
        return out

    @staticmethod
    def get_candidate_ids(item: Dict[str, Any]) -> List[str]:
        cands: List[str] = []
        seen: Set[str] = set()

        def add(c: str) -> None:
            if c and c not in seen:
                seen.add(c)
                cands.append(c)

        for k in ["opportunity_id", "opportunity_key", "opp_key", "key", "highergov_id"]:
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
            add("sol:" + hashlib.md5(DataCleaner.normalize_text(agency + "|" + sol_num).encode()).hexdigest())

        url = DataCleaner.build_highergov_url(item)
        title = DataCleaner.display_text(item.get("title"))
        if url != DataCleaner.BASE_URL and "?search=" not in url:
            add("url:" + hashlib.md5(url.encode()).hexdigest())
            add(hashlib.md5((url + "|" + title).encode()).hexdigest())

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
                add("tfp:" + hashlib.md5((nt + "|" + agency_norm + "|" + loc_state).encode()).hexdigest())
            add("afp:" + hashlib.md5((nt + "|" + agency_norm).encode()).hexdigest())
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
        if permanent:
            return "exh:perm:" + hashlib.md5(stream_key.encode()).hexdigest()
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return f"exh:{today}:" + hashlib.md5(stream_key.encode()).hexdigest()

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
        dt = DataCleaner.parse_date(DataCleaner.deadline_raw(item))
        return dt < datetime.now(timezone.utc) if dt else False

    @staticmethod
    def slugify(t: Any) -> str:
        return re.sub(r"[-\s]+", "-", re.sub(r"[^\w\s-]", "", str(t)).strip().lower())

    @staticmethod
    def build_highergov_url(item: Dict[str, Any]) -> str:
        for f in ["path", "opportunity_path", "ui_url", "highergov_url", "url", "link"]:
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
            parts = []
            for p in raw_parts:
                t = DataCleaner.unwrap_text(p, ("code", "name", "title"))
                if t and t.lower() not in DataCleaner.INVALID_VALUES:
                    parts.append(t)
            if parts:
                return ", ".join(parts)
        elif DataCleaner.is_valid(loc):
            return DataCleaner.display_text(loc)

        city = DataCleaner.unwrap_text(item.get("pop_city") or item.get("city"), ("name", "code"))
        state = DataCleaner.unwrap_text(item.get("pop_state") or item.get("state"), ("code", "name"))
        country = DataCleaner.unwrap_text(item.get("pop_country") or item.get("country"), ("code", "name"))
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
        for k in ["primary_contact_name", "contact_name", "point_of_contact_name"]:
            v = item.get(k)
            if DataCleaner.is_valid(v) and not isinstance(v, (dict, list)) and not str(v).strip().startswith("{"):
                name = DataCleaner.display_text(v)
                break
        for k in ["primary_contact_title", "contact_title", "point_of_contact_title"]:
            v = item.get(k)
            if DataCleaner.is_valid(v) and not isinstance(v, (dict, list)) and not str(v).strip().startswith("{"):
                title = DataCleaner.display_text(v)
                break
        for k in ["primary_contact_email", "contact_email", "point_of_contact_email"]:
            v = item.get(k)
            if DataCleaner.is_valid(v):
                m = _EMAIL_RE.search(str(v))
                if m:
                    email = m.group(0)
                    break
        for k in ["primary_contact_phone", "contact_phone", "point_of_contact_phone"]:
            v = item.get(k)
            if DataCleaner.is_valid(v):
                p = DataCleaner._extract_phone(v, explicit_phone_field=True)
                if p:
                    phone = p
                    break

        stack: List[Tuple[Any, int]] = []
        for f in ["primary_contact", "contact", "contacts", "point_of_contact"]:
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

        ident = " - ".join([p for p in [name, title] if p and len(p) < 100])
        methods = [m for m in [email, phone] if m]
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
        # Remove raw URLs that clutter short Slack lines
        t = re.sub(r"https?://\S+", "", t)

        # Split HigherGov's "Background ... Work Details - ..." format cleanly
        parts = cls._WORK_DETAILS_SPLIT_RE.split(t, maxsplit=1)
        bg = cls._LEADING_SECTION_RE.sub("", parts[0]).strip(" -•*:\t")
        if len(parts) > 1:
            wd = parts[1].strip(" -•*:\t")
            wd_first = re.split(r"\s+[-•*]\s+", wd, maxsplit=1)[0].strip()
            if len(bg) >= 85:
                t = bg
            elif bg and wd_first:
                t = (bg.rstrip(".") + ". " + wd_first).strip()
            else:
                t = bg or wd_first
        else:
            t = bg

        t = cls._LEADING_SECTION_RE.sub("", t)
        t = cls._BOILERPLATE_PREFIX_RE.sub("", t)
        # Collapse inline bullet lists (" - Item 1 - Item 2") into clean prose
        t = re.sub(r"\s*[-•*]\s+", " ", t)
        t = re.sub(r"\s+", " ", t).strip(" -•*:\t")
        if not t:
            return ""

        sentences = [s.strip() for s in cls._SENTENCE_SPLIT_RE.split(t) if len(s.strip()) >= 15]
        if sentences:
            chosen: List[str] = []
            for s in sentences:
                if any(
                    bp in s.lower()
                    for bp in ("see attached", "refer to attached", "questions must be submitted")
                ):
                    continue
                candidate = " ".join(chosen + [s])
                if not chosen:
                    chosen.append(s)
                    if len(s) >= max_chars or len(chosen) >= max_sentences:
                        break
                elif len(candidate) <= max_chars and len(chosen) < max_sentences:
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
        max_chars = max(140, Config.MAX_SUMMARY_CHARS)
        max_sents = max(1, Config.MAX_SUMMARY_SENTENCES)

        priority_fields = [
            "ai_summary", "summary_text", "short_description", "summary",
            "synopsis", "description_text", "description", "scope",
            "background", "overview",
        ]
        for field in priority_fields:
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
    def clean_est_value(item: Dict[str, Any]) -> Optional[str]:
        def fmt(v: Any) -> Optional[str]:
            f = RelevanceScorer._parse_num(v)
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
            return mn + "+"
        if mx:
            return "Up to " + mx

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
        n = RelevanceScorer._parse_num(s)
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
            ex["Category"] = DataCleaner.unwrap_text(cat)
        return ex


class ResilientHttpClient:
    def __init__(
        self,
        timeout: int = 25,
        max_file_size_mb: int = 50,
        file_timeout: int = 120,
        max_calls: int = 900,
        min_interval_sec: float = 0.65,
    ):
        self.timeout = timeout
        self.file_timeout = file_timeout
        self.max_file_size_mb = max_file_size_mb
        self.max_calls = max_calls
        self.min_interval_sec = max(0.0, min_interval_sec)
        self.last_hg_call_ts = 0.0
        self.calls = 0
        self.auth_failed = False
        self.any_auth_succeeded = False
        self.failures_by_bucket: Dict[str, int] = {}
        self.session = requests.Session()
        # Handle 429 explicitly with full rate-limit window sleep instead of rapid Retry exhaustion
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
        return self.auth_failed or self.failures_by_bucket.get(bucket, 0) >= 6

    def budget_exhausted(self) -> bool:
        return self.calls >= self.max_calls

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

    def get_json_with_status(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        is_document_endpoint: bool = False,
        is_probe: bool = False,
        is_pagination_page: bool = False,
        bucket: str = "default",
    ) -> Tuple[int, Any]:
        for rl_attempt in range(4):
            self._pace_highergov(url)
            self.calls += 1
            try:
                r = self.session.get(url, params=params, timeout=self.timeout)
                status = r.status_code

                if status == 429:
                    raw_ra = r.headers.get("Retry-After") or r.headers.get("retry-after")
                    try:
                        wait = int(float(raw_ra)) + 1 if raw_ra else 15 * (rl_attempt + 1)
                    except (TypeError, ValueError):
                        wait = 15 * (rl_attempt + 1)
                    wait = max(5, min(wait, 65))
                    logger.warning("HigherGov rate limit (429); sleeping %ss before retry %s/3...", wait, rl_attempt + 1)
                    time.sleep(wait)
                    continue

                if status == 401 and self._is_highergov_host(url):
                    self.auth_failed = True
                    logger.critical("HigherGov auth rejected (401). Check HIGHERGOV_API_KEY.")
                    return status, {}

                if status == 403 and self._is_highergov_host(url):
                    if not self.any_auth_succeeded and not is_document_endpoint and not is_probe:
                        self.auth_failed = True
                        logger.critical("HigherGov auth forbidden (403). Check HIGHERGOV_API_KEY.")
                    else:
                        logger.info("HigherGov 403 on optional filter/resource (skipping): %s", _redact_secrets(url.split("?")[0]))
                    return status, {}

                # DRF returns 404 (or 400) on page > max_pages; treat as normal EOF without failure penalty
                if (is_probe or is_pagination_page or is_document_endpoint) and status in (400, 404, 422):
                    return status, {}

                r.raise_for_status()
                if self._is_highergov_host(url):
                    self.any_auth_succeeded = True

                d = r.json()
                if not is_document_endpoint and not is_probe:
                    self.failures_by_bucket[bucket] = 0
                return status, (d if isinstance(d, (dict, list)) else {})
            except (requests.exceptions.RequestException, ValueError) as e:
                if not is_document_endpoint and not is_probe:
                    self.failures_by_bucket[bucket] = self.failures_by_bucket.get(bucket, 0) + 1
                if not is_probe:
                    logger.error(
                        "HTTP GET failed [%s] for %s: %s",
                        bucket,
                        _redact_secrets(url.split("?")[0]),
                        _redact_secrets(e),
                    )
                return 0, {}
        return 429, {}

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
                    time.sleep(10)
                    return None
                r.raise_for_status()
                cl = r.headers.get("content-length")
                if cl and cl.isdigit() and int(cl) > cap:
                    logger.warning("File too large by header, skipping: %s", safe_url)
                    return None
                chunks: List[bytes] = []
                total = 0
                for ch in r.iter_content(chunk_size=65536):
                    if not ch:
                        continue
                    total += len(ch)
                    if total > cap:
                        logger.warning("File exceeded cap mid-stream, aborting: %s", safe_url)
                        return None
                    chunks.append(ch)
                return b"".join(chunks) if chunks else None
        except (requests.exceptions.RequestException, ValueError) as e:
            logger.warning("File download failed for %s: %s", safe_url, _redact_secrets(e))
            return None


class HigherGovClient:
    OPPORTUNITY_URL = "https://www.highergov.com/api-external/opportunity/"
    DOCUMENT_URL = "https://www.highergov.com/api-external/document/"

    _SLED_SOURCE_TOKENS = {"sled", "state", "local", "state_local", "sl", "education", "municipal"}
    _FED_SOURCE_TOKENS = {"sam", "dibbs", "sbir", "federal", "fed"}
    _SLED_AGENCY_WORDS = (
        "state of ", "city of ", "county of ", "town of ", "village of ", "borough of ",
        "township of ", "school district", "board of education", "university", "college",
        "authority", "transit", "port authority", "mta", "nycha", "nyc ", "nys ",
        "commonwealth of pennsylvania", "county", "township", "borough", "municipal",
    )

    def __init__(self, http_client: ResilientHttpClient, api_key: str, page_size: int = 100):
        self.http_client = http_client
        self.api_key = api_key
        self.page_size_str: Optional[str] = str(max(20, min(100, page_size)))
        self.page_param: str = "page_number"
        self.sl_mode: str = "unified"
        self.fed_mode: str = "unified"
        self.date_filter_param: Optional[str] = None  # "captured_date" or "posted_date"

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
    def _extract_next_url(d: Any) -> Tuple[Optional[str], bool]:
        """Returns (next_url, has_explicit_pagination_field)."""
        if not isinstance(d, dict):
            return None, False
        if "next" in d:
            nxt = d.get("next")
            return (nxt.strip() if isinstance(nxt, str) and nxt.strip() else None), True
        links = d.get("links")
        if isinstance(links, dict) and "next" in links:
            ln = links.get("next")
            return (ln.strip() if isinstance(ln, str) and ln.strip() else None), True
        meta = d.get("meta")
        if isinstance(meta, dict):
            pag = meta.get("pagination")
            if isinstance(pag, dict):
                if "next" in pag:
                    pn = pag.get("next")
                    return (pn.strip() if isinstance(pn, str) and pn.strip() else None), True
                cur_p = pag.get("page")
                tot_p = pag.get("pages")
                if isinstance(cur_p, int) and isinstance(tot_p, int):
                    return None, (cur_p >= tot_p)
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

    def _base_params(self, page: int) -> Dict[str, str]:
        p: Dict[str, str] = {
            "api_key": self.api_key,
            self.page_param: str(page),
        }
        if self.page_size_str:
            p["page_size"] = self.page_size_str
        return p

    @staticmethod
    def _recent_weekday_str() -> str:
        dt = datetime.now(EASTERN_TZ) - timedelta(days=1)
        while dt.weekday() >= 5:  # Step back from Sat/Sun to Friday
            dt -= timedelta(days=1)
        return dt.strftime("%Y-%m-%d")

    def init_feed_mode(self, sample_naics: str) -> None:
        """Auto-detects HigherGov pagination param (`page_number` vs `page`), `source_type`, and `captured_date` support."""
        p_base = self._base_params(1)
        p_base["naics_code"] = sample_naics
        status, d_base = self.http_client.get_json_with_status(self.OPPORTUNITY_URL, p_base, is_probe=True)
        if self.http_client.auth_failed:
            return
        if status == 400 and self.page_size_str is not None:
            self.page_size_str = None
            p_base = self._base_params(1)
            p_base["naics_code"] = sample_naics
            status, d_base = self.http_client.get_json_with_status(self.OPPORTUNITY_URL, p_base, is_probe=True)
        if status == 200:
            self.http_client.any_auth_succeeded = True

        base_items = self._extract_results(d_base)
        base_sig = self._top_sig(base_items)

        # 1. Detect exact pagination parameter from `next` link or Page 2 probe
        nxt_url, _ = self._extract_next_url(d_base)
        detected_param = None
        if nxt_url:
            qs = parse_qs(urlparse(nxt_url).query)
            if "page_number" in qs:
                detected_param = "page_number"
            elif "page" in qs:
                detected_param = "page"

        if detected_param:
            self.page_param = detected_param
        elif base_items:
            # Empirically verify page_number=2 vs page=2 returns distinct items
            p2 = {"api_key": self.api_key, "naics_code": sample_naics, "page_number": "2"}
            if self.page_size_str:
                p2["page_size"] = self.page_size_str
            st2, d2 = self.http_client.get_json_with_status(self.OPPORTUNITY_URL, p2, is_probe=True)
            items2 = self._extract_results(d2)
            if st2 == 200 and items2 and self._top_sig(items2) != base_sig:
                self.page_param = "page_number"
            else:
                p2_alt = {"api_key": self.api_key, "naics_code": sample_naics, "page": "2"}
                if self.page_size_str:
                    p2_alt["page_size"] = self.page_size_str
                st2a, d2a = self.http_client.get_json_with_status(self.OPPORTUNITY_URL, p2_alt, is_probe=True)
                items2a = self._extract_results(d2a)
                if st2a == 200 and items2a and self._top_sig(items2a) != base_sig:
                    self.page_param = "page"

        # 2. Probe Federal & SLED `source_type` filtering
        sam_sig: Tuple[str, ...] = ()
        sled_sig: Tuple[str, ...] = ()

        if Config.HIGHERGOV_FED_SEARCH_ID:
            pf = self._base_params(1)
            pf["search_id"] = Config.HIGHERGOV_FED_SEARCH_ID
            st_f, d_f = self.http_client.get_json_with_status(self.OPPORTUNITY_URL, pf, is_probe=True)
            if st_f == 200 and self._extract_results(d_f):
                self.fed_mode = "search_id"

        if Config.HIGHERGOV_SL_SEARCH_ID:
            ps = self._base_params(1)
            ps["search_id"] = Config.HIGHERGOV_SL_SEARCH_ID
            st_s, d_s = self.http_client.get_json_with_status(self.OPPORTUNITY_URL, ps, is_probe=True)
            if st_s == 200 and self._extract_results(d_s):
                self.sl_mode = "search_id"

        if self.fed_mode != "search_id" or self.sl_mode != "search_id":
            p_sam = self._base_params(1)
            p_sam["naics_code"] = sample_naics
            p_sam["source_type"] = "sam"
            st_sam, d_sam = self.http_client.get_json_with_status(self.OPPORTUNITY_URL, p_sam, is_probe=True)
            sam_items = self._extract_results(d_sam)
            if st_sam == 200 and sam_items:
                sam_sig = self._top_sig(sam_items)

            p_sled = self._base_params(1)
            p_sled["naics_code"] = sample_naics
            p_sled["source_type"] = "sled"
            st_sn, d_sn = self.http_client.get_json_with_status(self.OPPORTUNITY_URL, p_sled, is_probe=True)
            sn_items = self._extract_results(d_sn)
            if st_sn == 200 and sn_items:
                sled_sig = self._top_sig(sn_items)

            source_type_works = bool(sam_sig and sled_sig and sam_sig != sled_sig)
            if not source_type_works and (sam_sig or sled_sig):
                if sam_sig and sam_sig != base_sig:
                    source_type_works = True
                elif sled_sig and sled_sig != base_sig:
                    source_type_works = True

            if source_type_works:
                if self.fed_mode != "search_id":
                    self.fed_mode = "naics_sam" if sam_sig else "naics_all"
                if self.sl_mode != "search_id":
                    self.sl_mode = "naics_sled" if sled_sig else "unified"
            else:
                if self.fed_mode != "search_id":
                    self.fed_mode = "unified"
                if self.sl_mode != "search_id":
                    self.sl_mode = "unified"

        # 3. Probe `captured_date` / `posted_date` to harvest SLED tenders that have NO NAICS code
        probe_day = self._recent_weekday_str()
        for df_param in ("captured_date", "posted_date"):
            p_dt = self._base_params(1)
            p_dt[df_param] = probe_day
            if self.sl_mode == "naics_sled":
                p_dt["source_type"] = "sled"
            st_dt, d_dt = self.http_client.get_json_with_status(self.OPPORTUNITY_URL, p_dt, is_probe=True)
            dt_items = self._extract_results(d_dt)
            if st_dt == 200 and dt_items and self._top_sig(dt_items) != base_sig:
                self.date_filter_param = df_param
                break

        logger.info(
            "Feed configured: SL=%s | FED=%s | page_param=%s | page_size=%s | date_harvester=%s",
            self.sl_mode,
            self.fed_mode,
            self.page_param,
            self.page_size_str or "default",
            self.date_filter_param or "off",
        )

    def fetch_page(
        self,
        page: int,
        bucket: str,
        naics: Optional[str] = None,
        source_type: Optional[str] = None,
        search_id: Optional[str] = None,
        date_filter: Optional[Tuple[str, str]] = None,
        next_url: Optional[str] = None,
    ) -> Tuple[List[Dict[str, Any]], Optional[str], bool]:
        """Returns (items, next_url, reached_eof)."""
        if self.http_client.unhealthy(bucket) or self.http_client.budget_exhausted():
            return [], None, False

        if next_url:
            ql = (urlparse(next_url).query or "").lower()
            params = {"api_key": self.api_key} if "api_key=" not in ql else None
            status, d = self.http_client.get_json_with_status(
                next_url, params=params, is_pagination_page=(page > 1), bucket=bucket
            )
        else:
            params = self._base_params(page)
            if naics:
                params["naics_code"] = naics
            if source_type:
                params["source_type"] = source_type
            if search_id:
                params["search_id"] = search_id
            if date_filter:
                params[date_filter[0]] = date_filter[1]
            status, d = self.http_client.get_json_with_status(
                self.OPPORTUNITY_URL, params=params, is_pagination_page=(page > 1), bucket=bucket
            )

        if status in (400, 404, 422):
            return [], None, True
        if status == 0 or status == 429:
            return [], None, False

        res = self._extract_results(d)
        for it in res:
            it["_page"] = page
        nxt, explicit_pag = self._extract_next_url(d)
        if not res:
            return [], None, True
        reached_eof = (explicit_pag and nxt is None)
        return res, nxt, reached_eof

    def enrich_description_if_needed(self, item: Dict[str, Any]) -> None:
        """Fetches description_path lazily ONLY for accepted tenders missing an inline summary."""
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
        _, d = self.http_client.get_json_with_status(url, params=pr, is_document_endpoint=True, bucket="desc")
        if isinstance(d, dict):
            for k in ("description_text", "description", "summary", "ai_summary", "text"):
                if d.get(k) and isinstance(d.get(k), str):
                    item[k] = d[k]
                    break
            else:
                res = self._extract_results(d)
                if res and isinstance(res[0], dict):
                    for k in ("description_text", "description", "summary", "text"):
                        if res[0].get(k) and isinstance(res[0].get(k), str):
                            item[k] = res[0][k]
                            break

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
            _, d_raw = self.http_client.get_json_with_status(url, pr, is_document_endpoint=True, bucket="docs")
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
            _, d_raw = self.http_client.get_json_with_status(
                self.DOCUMENT_URL,
                {"api_key": self.api_key, "opportunity_id": str(oid).strip()},
                is_document_endpoint=True,
                bucket="docs",
            )
            d = self._extract_results(d_raw)
            if d:
                return d
        for k in ["documents", "attachments", "files"]:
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
        timeout: int = 120,
    ):
        self.client = WebClient(token=token, timeout=timeout)
        self.channel_id = channel_id
        self.sender_name = sender_name
        self.http_client = http_client
        self.api_key = api_key
        self.max_docs = max_docs
        self.include_extras = include_extras

    def recent_topic_set(self) -> Set[str]:
        topics: Set[str] = set()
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
                if text.startswith("Topic : "):
                    topic_text = text.split(" | ")[0][len("Topic : "):].strip()
                    n = DataCleaner.normalize_text(topic_text)
                    if len(n) >= 30:
                        topics.add(n[:160])
            cursor = (res.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
        return topics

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
                        "Channel history unavailable (ensure channels:history/groups:history): %s",
                        _redact_secrets(e),
                    )
                else:
                    logger.error("Slack call failed permanently: %s", _redact_secrets(e))
                return None
            except (SlackRequestError, TimeoutError, OSError) as e:
                if attempt < 2:
                    wait = 3 * (attempt + 1)
                    logger.warning("Slack network/timeout error; retrying in %ss: %s", wait, _redact_secrets(e))
                    time.sleep(wait)
                    continue
                logger.error("Slack call timed out permanently: %s", _redact_secrets(e))
                return None
            except Exception as e:
                logger.error("Unexpected Slack error: %s", _redact_secrets(e))
                return None
        return None

    def _safe_message(self, text: str, thread_ts: Optional[str] = None, unfurl: bool = True) -> Optional[str]:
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
    ) -> bool:
        esc = DataCleaner.escape_for_slack
        cap = self._cap

        # Ensure accepted items without inline summary pull description_path if available
        hg_client.enrich_description_if_needed(item)

        title = DataCleaner.display_text(item.get("title")) or "Tender Opportunity"
        display_title = title[:260] + ("..." if len(title) > 260 else "")
        agency = cap(DataCleaner.clean_agency(item), 110)
        summary = DataCleaner.clean_summary(item)
        location = cap(DataCleaner.clean_location(item), 110)
        contact = cap(DataCleaner.clean_contact(item), 150)
        due = DataCleaner.clean_due_date(item)
        sol = cap(DataCleaner.clean_solicitation_id(item), 60)
        est_val = cap(DataCleaner.clean_est_value(item), 60)
        nt_raw = DataCleaner.notice_type_text(item)
        nt = nt_raw.upper() if DataCleaner.is_valid(nt_raw) else None
        extras = DataCleaner.get_enrichment_data(item)

        topic_part = f"Topic : {esc(agency)} — {esc(display_title)}" if agency else f"Topic : {esc(display_title)}"
        tail: List[str] = []
        if location:
            tail.append("Location : " + esc(location))
        if contact:
            tail.append("Contact: " + esc(contact))
        if due:
            tail.append("Due Date : " + esc(due))
        if self.include_extras:
            if sol:
                tail.append("Solicitation ID : " + esc(sol))
            if nt:
                tail.append("Type : " + esc(cap(nt, 50)))
            if est_val:
                tail.append("Est. Value : " + esc(est_val))
            if "Set-Aside" in extras:
                tail.append("Set-Aside : " + esc(cap(extras["Set-Aside"], 60)))
            if "Category" in extras:
                tail.append("Category : " + esc(cap(extras["Category"], 75)))
        if relevance_reasons:
            tail.append("Match : " + esc(cap("; ".join(relevance_reasons[:4]), 190)))

        parts = [topic_part]
        if summary:
            parts.append("Summary : " + esc(summary))
        parts.extend(tail)
        text = " | ".join(parts)
        if len(text) > 3900:
            text = re.sub(r"&[a-zA-Z]*$", "", text[:3897]) + "..."

        parent_ts = self._safe_message(text)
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


class RelevanceScorer:
    _TITLE_DELIVERY_RE = re.compile(
        r"\b(?:" + "|".join(re.escape(p) for p in sorted(Config.TITLE_DELIVERY, key=len, reverse=True)) + r")\b",
        re.I,
    )
    _SOFTWARE_DELIVERY_RE = re.compile(
        r"\b(?:" + "|".join(re.escape(p) for p in sorted(Config.SOFTWARE_DELIVERY, key=len, reverse=True)) + r")\b",
        re.I,
    )
    _GOODS_RE = re.compile(
        r"\b(?:" + "|".join(re.escape(p) for p in sorted(Config.GOODS_TERMS, key=len, reverse=True)) + r")\b",
        re.I,
    )
    _ADVISORY_RE = re.compile(
        r"\b(?:" + "|".join(re.escape(p) for p in sorted(Config.ADVISORY_TERMS, key=len, reverse=True)) + r")\b",
        re.I,
    )
    _SKIP_NOTICE_RE = re.compile(
        r"\b(?:" + "|".join(re.escape(k) for k in sorted(Config.SKIP_NOTICE_TYPES, key=len, reverse=True)) + r")\b",
        re.I,
    )
    _SKIP_NOTICE_TYPE_ONLY_RE = re.compile(
        r"\b(?:" + "|".join(re.escape(k) for k in sorted(Config.SKIP_NOTICE_TYPE_ONLY, key=len, reverse=True)) + r")\b",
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
        "delaware", "district of columbia", "florida", "georgia", "hawaii", "idaho",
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
            a = RelevanceScorer._parse_single_amount(m.group(1))
            b = RelevanceScorer._parse_single_amount(m.group(2))
            return (a + b) / 2.0 if (a is not None and b is not None) else None
        return RelevanceScorer._parse_single_amount(s)

    @staticmethod
    def _text(item: Dict[str, Any]) -> str:
        fields = [
            "title", "ai_summary", "summary_text", "short_description",
            "description_text", "description", "synopsis", "summary",
            "scope", "background", "overview",
        ]
        parts = []
        for f in fields:
            v = item.get(f)
            if v and not isinstance(v, (dict, list)):
                parts.append(DataCleaner.display_text(v))
        cat = DataCleaner.get_enrichment_data(item).get("Category")
        if cat:
            parts.append(cat)
        return " ".join(parts).lower()

    @staticmethod
    def notice_skip(item: Dict[str, Any]) -> bool:
        if str(item.get("source_type") or "").strip().lower() == "grant":
            return True
        nt = DataCleaner.notice_type_text(item)
        title = DataCleaner.display_text(item.get("title"))
        if RelevanceScorer._SKIP_NOTICE_RE.search(nt) or RelevanceScorer._SKIP_NOTICE_RE.search(title):
            return True
        if RelevanceScorer._SKIP_NOTICE_TYPE_ONLY_RE.search(nt):
            return True
        return False

    @staticmethod
    def wosb_reject(item: Dict[str, Any]) -> bool:
        sa = DataCleaner.set_aside_text(item).lower()
        title = DataCleaner.display_text(item.get("title")).lower()
        return any(w in sa or w in title for w in Config.WOSB_TOKENS)

    @staticmethod
    def delivery_core(item: Dict[str, Any]) -> bool:
        title = DataCleaner.display_text(item.get("title"))
        if RelevanceScorer._TITLE_DELIVERY_RE.search(title):
            return True
        return bool(RelevanceScorer._SOFTWARE_DELIVERY_RE.search(RelevanceScorer._text(item)))

    @staticmethod
    def goods_dominated(item: Dict[str, Any]) -> bool:
        title = DataCleaner.display_text(item.get("title"))
        text = RelevanceScorer._text(item)
        goods_hits = len(set(m.group(0).lower() for m in RelevanceScorer._GOODS_RE.finditer(text)))
        service_hits = len(set(m.group(0).lower() for m in RelevanceScorer._SOFTWARE_DELIVERY_RE.finditer(text)))
        title_goods = bool(RelevanceScorer._GOODS_RE.search(title))
        title_services = bool(
            RelevanceScorer._TITLE_DELIVERY_RE.search(title)
            or RelevanceScorer._SOFTWARE_DELIVERY_RE.search(title)
        )
        naics = set(DataCleaner.get_item_naics(item))
        tier3 = bool(naics & Config.TIER3_GOODS_NAICS)
        if (title_goods and not title_services) or (tier3 and service_hits == 0 and not title_services):
            return True
        return goods_hits > (service_hits + 1) and not title_services

    @staticmethod
    def advisory_only(item: Dict[str, Any]) -> bool:
        title = DataCleaner.display_text(item.get("title"))
        return bool(RelevanceScorer._ADVISORY_RE.search(title)) and not RelevanceScorer.delivery_core(item)

    @staticmethod
    def location_state(loc: str) -> Optional[str]:
        if not loc:
            return None
        parts = [p.strip() for p in loc.split(",") if p.strip()]
        for part in reversed(parts):
            cleaned = re.sub(r"\b\d{5}(?:-\d{4})?\b", "", part.lower())
            cleaned = re.sub(r"\s+", " ", cleaned).strip(" .-")
            if not cleaned or cleaned in RelevanceScorer._COUNTRY_TOKENS:
                continue
            if cleaned in RelevanceScorer._STATE_MAP:
                return RelevanceScorer._STATE_MAP[cleaned]
            m_tail = re.search(r"(?:^|\s)([a-z]{2})$", cleaned)
            if m_tail and m_tail.group(1) in RelevanceScorer._STATE_MAP:
                return RelevanceScorer._STATE_MAP[m_tail.group(1)]
        return None

    @classmethod
    def _has_non_target_state(cls, loc: str) -> bool:
        if cls._NON_TARGET_FULL_RE.search(loc):
            return True
        parts = [p.strip() for p in loc.split(",") if p.strip()]
        for part in reversed(parts):
            raw_no_zip = re.sub(r"\b\d{5}(?:-\d{4})?\b", "", part).strip()
            low = raw_no_zip.lower().strip(" .-")
            if not low or low in cls._COUNTRY_TOKENS:
                continue
            if low in cls._NON_TARGET_ABBR and not raw_no_zip.endswith("."):
                return True
            if cls._NON_TARGET_ABBR_TAIL_RE.search(raw_no_zip):
                return True
        return False

    @classmethod
    def geo_gate(cls, item: Dict[str, Any], source: str = "Federal") -> Tuple[bool, int, Optional[str]]:
        """NY/NJ/PA gate (+ remote-eligible Federal SaaS/cloud). Returns (passes, points, reason)."""
        loc = DataCleaner.clean_location(item) or ""
        agency = DataCleaner.clean_agency(item) or ""
        title = DataCleaner.display_text(item.get("title"))
        text = cls._text(item)
        is_remote = any(r in text for r in Config.REMOTE_TERMS) or any(
            r in loc.lower() for r in Config.REMOTE_TERMS
        )

        cls._init_city_regex()
        norm_loc = re.sub(r"\bmt\.\s*", "mount ", loc.lower())
        agency_title_blob = re.sub(r"\bmt\.\s*", "mount ", f"{agency} {title}")

        # 1. Explicit target state in location
        st = cls.location_state(loc)
        if not st:
            m_full = cls._TARGET_FULL_RE.search(loc)
            if m_full:
                st = cls._STATE_MAP[m_full.group(0).lower()]
            else:
                m_up = cls._TARGET_ABBR_UPPER_RE.search(loc)
                if m_up:
                    st = m_up.group(0).upper()

        if st:
            for check_st in (st, "NY", "NJ", "PA"):
                cre = cls._CITY_RE.get(check_st)
                if cre:
                    mm = cre.search(norm_loc) or cre.search(agency_title_blob.lower())
                    if mm:
                        city = cls._CANONICAL_CITY.get(mm.group(0).lower(), mm.group(0).title())
                        return True, Config.W_GEO, f"Priority city: {city}"
            return True, 13, f"Target state {st}"

        # 2. If location has a confirmed non-target state:
        if loc and cls._has_non_target_state(loc):
            if source == "Federal" and Config.ALLOW_REMOTE_FEDERAL and is_remote:
                return True, 9, "Remote-eligible Federal"
            return False, 0, "Out-of-target geography"

        # 3. Location is blank / "USA": check agency & title for NY/NJ/PA state or priority city!
        m_ag_full = cls._TARGET_FULL_RE.search(agency_title_blob)
        if m_ag_full:
            ag_st = cls._STATE_MAP[m_ag_full.group(0).lower()]
            cre = cls._CITY_RE.get(ag_st)
            if cre:
                mm = cre.search(agency_title_blob.lower())
                if mm:
                    city = cls._CANONICAL_CITY.get(mm.group(0).lower(), mm.group(0).title())
                    return True, Config.W_GEO, f"Priority city: {city}"
            return True, 13, f"Target state {ag_st}"

        for check_st in ("NY", "NJ", "PA"):
            cre = cls._CITY_RE.get(check_st)
            if cre:
                mm = cre.search(norm_loc) or cre.search(agency_title_blob.lower())
                if mm:
                    city = cls._CANONICAL_CITY.get(mm.group(0).lower(), mm.group(0).title())
                    return True, Config.W_GEO, f"Priority city: {city}"

        return True, (10 if is_remote else 7), ("Remote / Nationwide" if is_remote else "Location undisclosed")

    @staticmethod
    def budget_band(item: Dict[str, Any]) -> Tuple[int, bool, Optional[str]]:
        f = DataCleaner._fmt_money

        # 1. Explicit agency-disclosed budget fields
        exp_mn = RelevanceScorer._parse_num(
            item.get("estimated_value_min")
            or item.get("estimated_value_low")
            or item.get("award_amount_min")
            or item.get("budget_min")
        )
        exp_mx = RelevanceScorer._parse_num(
            item.get("estimated_value_max")
            or item.get("estimated_value_high")
            or item.get("award_amount_max")
            or item.get("budget_max")
        )
        single = None
        if exp_mn is None and exp_mx is None:
            single = RelevanceScorer._parse_num(
                item.get("estimated_value")
                or item.get("award_amount")
                or item.get("value")
                or item.get("potential_value")
                or item.get("budget")
            )

        if single is not None:
            if Config.MIN_BUDGET <= single <= Config.MAX_BUDGET:
                return Config.W_SIZE, False, f"Value {f(single)} core band"
            if Config.MAX_BUDGET < single <= Config.STRETCH_MAX:
                return 4, False, f"Value {f(single)} stretch band"
            return 0, True, f"Value {f(single)} out of band"

        if exp_mn is not None or exp_mx is not None:
            if exp_mx is not None and exp_mx < Config.MIN_BUDGET:
                return 0, True, "Ceiling below min budget"
            if exp_mn is not None and exp_mn > Config.STRETCH_MAX:
                return 0, True, "Floor above stretch max"
            if exp_mx is not None and exp_mx > 5_000_000 and (exp_mn is None or exp_mn < Config.MIN_BUDGET):
                return 0, True, "Large IDIQ out of band"
            if (exp_mn or Config.MIN_BUDGET) <= Config.MAX_BUDGET and (exp_mx or Config.MAX_BUDGET) >= Config.MIN_BUDGET:
                return Config.W_SIZE, False, "Budget overlaps core"
            return 4, False, "Budget overlaps stretch"

        # 2. HigherGov AI-estimated value range (`val_est_low`, `val_est_high`, `val_est`)
        ai_mn = RelevanceScorer._parse_num(item.get("val_est_low"))
        ai_mx = RelevanceScorer._parse_num(item.get("val_est_high"))
        ai_single = RelevanceScorer._parse_num(item.get("val_est")) if (ai_mn is None and ai_mx is None) else None

        if ai_single is not None:
            ai_mn = ai_mx = ai_single

        if ai_mn is None and ai_mx is None:
            return 3, False, None

        if ai_mx is not None and ai_mx < Config.MIN_BUDGET:
            return 0, True, "Est. ceiling below $10k"
        if ai_mn is not None and ai_mn > Config.AI_EST_HARD_FLOOR_MAX:
            return 0, True, "Est. floor above $2M enterprise cap"
        if ai_mx is not None and ai_mx > 15_000_000 and (ai_mn is None or ai_mn > Config.STRETCH_MAX):
            return 0, True, "Est. mega-IDIQ"

        low = ai_mn if ai_mn is not None else Config.MIN_BUDGET
        high = ai_mx if ai_mx is not None else low
        if low <= Config.MAX_BUDGET and high >= Config.MIN_BUDGET:
            return Config.W_SIZE, False, "Est. overlaps core"
        if low <= Config.STRETCH_MAX and high >= Config.MIN_BUDGET:
            return 4, False, "Est. overlaps stretch"
        return 2, False, "Est. multi-year range"

    @staticmethod
    def is_within_deadline_window(item: Dict[str, Any]) -> bool:
        raw = DataCleaner.deadline_raw(item)
        if not raw:
            return True
        dt = DataCleaner.parse_date(raw)
        if not dt:
            return True
        return (dt - datetime.now(timezone.utc)).days <= Config.MAX_DAYS_UNTIL_DEADLINE

    @staticmethod
    def weighted_score(item: Dict[str, Any], source: str = "Federal") -> Tuple[int, List[str], bool]:
        reasons: List[str] = []
        if not RelevanceScorer.delivery_core(item):
            return 0, ["No software-delivery core"], True
        if RelevanceScorer.goods_dominated(item):
            return 0, ["Goods/hardware-dominated"], True
        if RelevanceScorer.advisory_only(item):
            return 0, ["Advisory/workforce-only"], True

        text = RelevanceScorer._text(item)
        title = DataCleaner.display_text(item.get("title"))
        title_low = title.lower()

        mixed_hits = (
            len(set(m.group(0).lower() for m in RelevanceScorer._GOODS_RE.finditer(text)))
            + len(set(m.group(0).lower() for m in RelevanceScorer._ADVISORY_RE.finditer(text)))
        )
        mixed = mixed_hits >= 3
        scope = 38 if mixed else Config.W_SCOPE
        reasons.append("Software delivery" + (" (mixed)" if mixed else ""))

        item_naics = set(DataCleaner.get_item_naics(item))
        sys_text_hits = sum(1 for s in Config.SYSTEM_NOUNS if s in text)
        if any(s in title_low for s in Config.SYSTEM_NOUNS) or sys_text_hits >= 2:
            comp = Config.W_COMP  # 35
            reasons.append("Niche system scope")
        elif (
            RelevanceScorer._TITLE_DELIVERY_RE.search(title)
            or any(r in text for r in Config.REMOTE_TERMS)
            or bool(item_naics & Config.TIER1_NAICS)
        ):
            comp = 27
            reasons.append("Core software/remote fit")
        else:
            comp = 21

        geo_ok, geo, geo_reason = RelevanceScorer.geo_gate(item, source=source)
        if not geo_ok:
            return 0, [geo_reason or "Out-of-target geography"], True
        if geo_reason:
            reasons.append(geo_reason)

        size_pts, size_hard, size_reason = RelevanceScorer.budget_band(item)
        if size_hard:
            return 0, [size_reason or "Value out of band"], True
        if size_reason:
            reasons.append(size_reason)

        total = min(100, scope + comp + geo + size_pts)
        return total, reasons, False


def _build_stream_plan(config: Config, hg: HigherGovClient) -> List[Dict[str, Any]]:
    """
    Interleaves:
      1) Daily `captured_date` / `posted_date` SLED streams (catches non-NAICS NY/NJ/PA municipal RFPs)
      2) Tier-1 NAICS SLED & Federal streams
      3) Tier-2 NAICS SLED & Federal streams
    """
    today_et = datetime.now(EASTERN_TZ).date()
    tier1 = [c for c in config.NAICS_CODES if c in config.TIER1_NAICS]
    tier2 = [c for c in config.NAICS_CODES if c not in config.TIER1_NAICS]
    ordered_naics = tier1 + tier2

    date_streams: List[Dict[str, Any]] = []
    if hg.date_filter_param and config.DATE_LOOKBACK_DAYS > 0:
        df_key = hg.date_filter_param
        st_val = "sled" if hg.sl_mode == "naics_sled" else None
        for d_off in range(config.DATE_LOOKBACK_DAYS):
            day = today_et - timedelta(days=d_off)
            day_s = day.strftime("%Y-%m-%d")
            # Past days older than 2 days don't get newly captured items for that historical capture date
            is_historical_day = (df_key == "captured_date" and d_off >= 2)
            date_streams.append({
                "stream_key": f"{config.EVAL_POLICY}:DATE:{st_val or 'ALL'}:{df_key}:{day_s}",
                "bucket": "date_sled",
                "default_source": "State/Local" if st_val == "sled" else "Federal",
                "dynamic_source": st_val is None,
                "naics": None,
                "source_type": st_val,
                "search_id": None,
                "date_filter": (df_key, day_s),
                "permanent_eof": is_historical_day,
                "max_pages": config.MAX_DATE_STREAM_PAGES,
            })

    if hg.sl_mode == "unified" and hg.fed_mode == "unified":
        naics_streams: List[Dict[str, Any]] = []
        for naics in ordered_naics:
            naics_streams.append({
                "stream_key": f"{config.EVAL_POLICY}:UNIFIED:{naics}",
                "bucket": "unified",
                "default_source": "Federal",
                "dynamic_source": True,
                "naics": naics,
                "source_type": None,
                "search_id": None,
                "date_filter": None,
                "permanent_eof": False,
                "max_pages": config.MAX_PAGES_TO_FETCH,
            })
        out: List[Dict[str, Any]] = []
        for idx in range(max(len(date_streams), len(naics_streams))):
            if idx < len(date_streams):
                out.append(date_streams[idx])
            if idx < len(naics_streams):
                out.append(naics_streams[idx])
        return out

    sl_streams: List[Dict[str, Any]] = []
    fed_streams: List[Dict[str, Any]] = []

    if hg.sl_mode == "search_id":
        sl_streams.append({
            "stream_key": f"{config.EVAL_POLICY}:SL:SEARCH:{config.HIGHERGOV_SL_SEARCH_ID}",
            "bucket": "sled",
            "default_source": "State/Local",
            "dynamic_source": False,
            "naics": None,
            "source_type": None,
            "search_id": config.HIGHERGOV_SL_SEARCH_ID,
            "date_filter": None,
            "permanent_eof": False,
            "max_pages": config.MAX_PAGES_TO_FETCH * 2,
        })
    else:
        for naics in ordered_naics:
            sl_streams.append({
                "stream_key": f"{config.EVAL_POLICY}:SL:{naics}",
                "bucket": "sled",
                "default_source": "State/Local",
                "dynamic_source": False,
                "naics": naics,
                "source_type": "sled" if hg.sl_mode == "naics_sled" else None,
                "search_id": None,
                "date_filter": None,
                "permanent_eof": False,
                "max_pages": config.MAX_PAGES_TO_FETCH,
            })

    if hg.fed_mode == "search_id":
        fed_streams.append({
            "stream_key": f"{config.EVAL_POLICY}:FED:SEARCH:{config.HIGHERGOV_FED_SEARCH_ID}",
            "bucket": "fed",
            "default_source": "Federal",
            "dynamic_source": False,
            "naics": None,
            "source_type": None,
            "search_id": config.HIGHERGOV_FED_SEARCH_ID,
            "date_filter": None,
            "permanent_eof": False,
            "max_pages": config.MAX_PAGES_TO_FETCH * 2,
        })
    else:
        st_param = "sam" if hg.fed_mode == "naics_sam" else None
        for naics in ordered_naics:
            fed_streams.append({
                "stream_key": f"{config.EVAL_POLICY}:FED:{st_param or 'ALL'}:{naics}",
                "bucket": "fed",
                "default_source": "Federal",
                "dynamic_source": st_param is None,
                "naics": naics,
                "source_type": st_param,
                "search_id": None,
                "date_filter": None,
                "permanent_eof": False,
                "max_pages": config.MAX_PAGES_TO_FETCH,
            })

    streams: List[Dict[str, Any]] = []
    max_len = max(len(date_streams), len(sl_streams), len(fed_streams))
    for idx in range(max_len):
        if idx < len(date_streams):
            streams.append(date_streams[idx])
        if idx < len(sl_streams):
            streams.append(sl_streams[idx])
        if idx < len(fed_streams):
            streams.append(fed_streams[idx])
    return streams


def main() -> None:
    logger.info("=== BUILD %s START ===", BUILD_TAG)
    config = Config()
    if not config.HIGHERGOV_API_KEY or not config.SLACK_BOT_TOKEN or not config.SLACK_CHANNEL_ID:
        logger.error("Missing required env vars: HIGHERGOV_API_KEY, SLACK_BOT_TOKEN, SLACK_CHANNEL_ID")
        return
    if not config.NAICS_CODES:
        logger.error("No NAICS codes configured.")
        return

    n = config.MAX_TENDERS_PER_RUN
    sl_cap = max(1, round(n * config.STATE_LOCAL_RATIO))
    fed_cap = max(0, n - sl_cap)
    logger.info(
        "Quota: total=%s (State/Local=%s, Federal=%s) | value $%s-$%s (max $%s) | "
        "min fit %s (reserve %s) | window %sd | summary <=%sch | policy %s",
        n, sl_cap, fed_cap, config.MIN_BUDGET, config.MAX_BUDGET, config.STRETCH_MAX,
        config.MIN_RELEVANCE_SCORE, config.RESERVE_MIN_SCORE if config.ALLOW_RESERVE_FILL else "off",
        config.MAX_DAYS_UNTIL_DEADLINE, config.MAX_SUMMARY_CHARS, config.EVAL_POLICY,
    )

    http_client: Optional[ResilientHttpClient] = None
    state_store: Optional[StateStore] = None
    collected = 0
    posted = {"State/Local": 0, "Federal": 0}
    stats = {
        "pages_fetched": 0,
        "items_inspected": 0,
        "posted": 0,
        "backfill_posted": 0,
        "reserve_posted": 0,
        "duplicate_skipped": 0,
        "previously_decided": 0,
        "slack_duplicate_skipped": 0,
        "expired_skipped": 0,
        "deadline_too_far": 0,
        "notice_skipped": 0,
        "wosb_rejected": 0,
        "geo_rejected": 0,
        "hard_rejected": 0,
        "low_fit_skipped": 0,
        "unidentifiable": 0,
    }
    abort = False

    try:
        http_client = ResilientHttpClient(
            timeout=config.REQUEST_TIMEOUT,
            max_file_size_mb=config.MAX_FILE_SIZE_MB,
            file_timeout=config.FILE_TIMEOUT,
            max_calls=config.MAX_API_CALLS,
            min_interval_sec=config.MIN_API_INTERVAL_SEC,
        )
        state_store = StateStore(config.STATE_DB_PATH)
        hg = HigherGovClient(http_client, config.HIGHERGOV_API_KEY, page_size=config.PAGE_SIZE)
        slack = SlackService(
            config.SLACK_BOT_TOKEN,
            config.SLACK_CHANNEL_ID,
            config.SENDER_NAME,
            http_client,
            config.HIGHERGOV_API_KEY,
            config.MAX_DOCS_PER_TENDER,
            config.INCLUDE_EXTRA_FIELDS,
            timeout=config.SLACK_TIMEOUT,
        )

        known = state_store.count()
        logger.info("State loaded: %s known entries.", known)
        if known == 0:
            logger.warning("State DB EMPTY. If not first run, ensure seen_ids.db is persisted.")
        slack_topics = slack.recent_topic_set()
        logger.info("Channel memory loaded: %s recent topics.", len(slack_topics))

        hg.init_feed_mode(config.NAICS_CODES[0])
        if http_client.auth_failed:
            abort = True

        streams = _build_stream_plan(config, hg) if not abort else []
        logger.info("Stream plan ready: %s interleaved streams.", len(streams))

        seen_in_run: Set[str] = set()
        queued_in_run: Set[str] = set()
        exhausted_streams: Set[str] = set()

        # Per-stream runtime pagination state across waves
        stream_queues: Dict[str, List[int]] = {}
        stream_next_urls: Dict[Tuple[str, int], str] = {}
        stream_page1_sigs: Dict[str, Tuple[str, ...]] = {}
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
                pages = [1] + [p for p in range(max(2, cur), st["max_pages"] + 1)]
                stream_queues[skey] = pages

        capped_overflow: List[Tuple[int, str, Dict[str, Any], List[str], List[str], List[str]]] = []
        reserve_pool: List[Tuple[int, str, Dict[str, Any], List[str], List[str], List[str]]] = []

        def _deliver_candidate(
            item: Dict[str, Any],
            source: str,
            score: int,
            reasons: List[str],
            cands: List[str],
            variants: List[str],
            tag: str,
        ) -> bool:
            nonlocal collected
            link = DataCleaner.build_highergov_url(item)
            committed = {"done": False}

            def _commit(c: List[str] = cands) -> None:
                if not committed["done"]:
                    seen_in_run.update(c)
                    state_store.mark_seen(c, checkpoint=True)
                    committed["done"] = True

            badge = f"Fit {score}/100" + (" (reserve)" if tag == "reserve" else "")
            if slack.post_tender(
                item,
                link,
                hg,
                on_main_posted=_commit,
                relevance_reasons=[badge] + reasons,
            ):
                _commit()
                slack_topics.update(variants)
                collected += 1
                posted[source] += 1
                stats["posted"] += 1
                if tag == "backfill":
                    stats["backfill_posted"] += 1
                elif tag == "reserve":
                    stats["reserve_posted"] += 1
                logger.info(
                    "Posted [%s%s] (%s/%s) fit %s/100: %s",
                    source,
                    f" - {tag}" if tag != "primary" else "",
                    collected,
                    n,
                    score,
                    DataCleaner.display_text(item.get("title"))[:65],
                )
                return True
            return False

        def _drain_queue(
            queue: List[Tuple[int, str, Dict[str, Any], List[str], List[str], List[str]]],
            source_caps: Dict[str, int],
            tag: str,
        ) -> None:
            nonlocal collected
            if not queue or collected >= n:
                return
            # Prefer explicit NY/NJ/PA target geography & State/Local first, then highest fit score
            def _rank(entry: Tuple[int, str, Dict[str, Any], List[str], List[str], List[str]]) -> Tuple[int, int, int]:
                sc, src, _, rs, _, _ = entry
                is_local_geo = 1 if any("Priority city" in r or "Target state" in r for r in rs) else 0
                is_sl = 1 if src == "State/Local" else 0
                return (is_local_geo, is_sl, sc)

            queue.sort(key=_rank, reverse=True)
            remaining: List[Tuple[int, str, Dict[str, Any], List[str], List[str], List[str]]] = []
            for entry in queue:
                score, src, item, reasons, cands, variants = entry
                if collected >= n or posted[src] >= source_caps[src]:
                    remaining.append(entry)
                    continue
                if any(c in seen_in_run for c in cands) or (variants and any(v in slack_topics for v in variants)):
                    continue
                _deliver_candidate(item, src, score, reasons, cands, variants, tag)
            queue[:] = remaining

        def _run_wave_pass(source_caps: Dict[str, int], pass_label: str) -> None:
            """Scans streams breadth-first in waves of PAGES_PER_WAVE pages per stream."""
            nonlocal collected, abort
            made_progress = True
            while made_progress and not abort and collected < n:
                made_progress = False
                for st in streams:
                    if abort or collected >= n:
                        break
                    skey = st["stream_key"]
                    bucket = st["bucket"]
                    if skey in exhausted_streams:
                        continue
                    p_queue = stream_queues.get(skey)
                    if not p_queue:
                        exhausted_streams.add(skey)
                        continue
                    if not st["dynamic_source"]:
                        fixed_src = st["default_source"]
                        if posted[fixed_src] >= source_caps[fixed_src]:
                            continue
                    if http_client.unhealthy(bucket):
                        continue
                    if http_client.budget_exhausted():
                        logger.warning("API call budget (%s) reached; wrapping up.", config.MAX_API_CALLS)
                        abort = True
                        break

                    exh_id = DataCleaner.get_exhausted_id(skey, permanent=st["permanent_eof"])
                    pages_this_turn = 0
                    consec_db_dup = 0

                    while p_queue and pages_this_turn < config.PAGES_PER_WAVE:
                        if abort or collected >= n:
                            break
                        if not st["dynamic_source"] and posted[st["default_source"]] >= source_caps[st["default_source"]]:
                            break
                        if http_client.unhealthy(bucket) or http_client.budget_exhausted():
                            if http_client.budget_exhausted():
                                abort = True
                            break

                        page = p_queue[0]
                        nxt_override = stream_next_urls.get((skey, page))
                        items, nxt_url, reached_eof = hg.fetch_page(
                            page=page,
                            bucket=bucket,
                            naics=st["naics"],
                            source_type=st["source_type"],
                            search_id=st["search_id"],
                            date_filter=st["date_filter"],
                            next_url=nxt_override,
                        )
                        pages_this_turn += 1
                        made_progress = True
                        stats["pages_fetched"] += 1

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
                        elif cur_sig and cur_sig == stream_page1_sigs.get(skey):
                            # Defensive guard: pagination repeated Page 1 -> stop stream cleanly
                            stream_queues[skey] = []
                            exhausted_streams.add(skey)
                            break

                        page_fresh = 0
                        broke_mid_page = False

                        for item in items:
                            stats["items_inspected"] += 1
                            if collected >= n or abort:
                                broke_mid_page = True
                                break
                            if not st["dynamic_source"] and posted[st["default_source"]] >= source_caps[st["default_source"]]:
                                broke_mid_page = True
                                break
                            try:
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
                                    state_store.mark_seen(cands)
                                    continue

                                if DataCleaner.is_expired(item):
                                    stats["expired_skipped"] += 1
                                    seen_in_run.add(eval_id)
                                    state_store.mark_seen([eval_id])
                                    continue

                                if not RelevanceScorer.is_within_deadline_window(item):
                                    stats["deadline_too_far"] += 1
                                    seen_in_run.add(window_id)
                                    state_store.mark_seen([window_id])
                                    continue

                                if RelevanceScorer.notice_skip(item):
                                    stats["notice_skipped"] += 1
                                    seen_in_run.add(eval_id)
                                    state_store.mark_seen([eval_id])
                                    continue

                                if RelevanceScorer.wosb_reject(item):
                                    stats["wosb_rejected"] += 1
                                    seen_in_run.add(eval_id)
                                    state_store.mark_seen([eval_id])
                                    continue

                                geo_ok, _, _ = RelevanceScorer.geo_gate(item, source=item_source)
                                if not geo_ok:
                                    stats["geo_rejected"] += 1
                                    seen_in_run.add(eval_id)
                                    state_store.mark_seen([eval_id])
                                    continue

                                score, reasons, hard = RelevanceScorer.weighted_score(item, source=item_source)
                                if hard:
                                    stats["hard_rejected"] += 1
                                    seen_in_run.add(eval_id)
                                    state_store.mark_seen([eval_id])
                                    continue

                                if score < config.MIN_RELEVANCE_SCORE:
                                    if config.ALLOW_RESERVE_FILL and score >= config.RESERVE_MIN_SCORE:
                                        queued_in_run.update(cands)
                                        reserve_pool.append((score, item_source, item, reasons, cands, variants))
                                    else:
                                        stats["low_fit_skipped"] += 1
                                        seen_in_run.add(eval_id)
                                        state_store.mark_seen([eval_id])
                                    continue

                                # Qualifying tender (score >= MIN_RELEVANCE_SCORE)
                                if posted[item_source] >= source_caps[item_source]:
                                    queued_in_run.update(cands)
                                    capped_overflow.append((score, item_source, item, reasons, cands, variants))
                                    continue

                                _deliver_candidate(item, item_source, score, reasons, cands, variants, pass_label)
                            except Exception as e:
                                logger.error("Item processing failed (skipping): %s", _redact_secrets(e))
                                continue

                        if broke_mid_page:
                            if page >= 2:
                                state_store.set_cursor(skey, page)
                            if consec_db_dup >= config.MAX_CONSECUTIVE_DUPLICATES:
                                p_queue.pop(0)
                            break

                        # Finished entire page cleanly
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

        # Pass 1: Primary target split (16 State/Local + 4 Federal)
        if not abort:
            _run_wave_pass({"State/Local": sl_cap, "Federal": fed_cap}, "primary")

        # Pass 2: Backfill remaining slots up to 20 from overflow buffer + deeper waves
        if not abort and collected < n:
            logger.info("Backfill pass to fill %s remaining slot(s)...", n - collected)
            full_caps = {"State/Local": n, "Federal": n}
            _drain_queue(capped_overflow, full_caps, "backfill")
            if collected < n:
                _run_wave_pass(full_caps, "backfill")
                _drain_queue(capped_overflow, full_caps, "backfill")

        # Pass 3: Reserve top-up (hard-gate-passing tenders scoring >= RESERVE_MIN_SCORE)
        if collected < n and config.ALLOW_RESERVE_FILL and reserve_pool:
            logger.info(
                "Reserve fill pass (%s hard-gate candidates >= %s pts) for %s remaining slot(s)...",
                len(reserve_pool),
                config.RESERVE_MIN_SCORE,
                n - collected,
            )
            _drain_queue(reserve_pool, {"State/Local": n, "Federal": n}, "reserve")

        logger.info("Run complete. Stats: %s", stats)
        logger.info(
            "Source split: State/Local=%s Federal=%s (Total=%s/%s) | Pages=%s | Items=%s | API calls=%s",
            posted["State/Local"],
            posted["Federal"],
            collected,
            n,
            stats["pages_fetched"],
            stats["items_inspected"],
            http_client.calls,
        )

        if http_client.auth_failed:
            link = (
                SlackService._safe_slack_url(config.GITHUB_REPO_URL + "/settings/secrets/actions/HIGHERGOV_API_KEY")
                if config.GITHUB_REPO_URL
                else "GitHub repo -> Settings -> Secrets and variables -> Actions -> HIGHERGOV_API_KEY"
            )
            slack._safe_message(
                "CRITICAL: HigherGov API key EXPIRED or INVALID - collection stopped.\n"
                "1) Get your new key from HigherGov\n2) Update it here: "
                + link
                + "\n3) Re-run this workflow.",
                unfurl=False,
            )
            logger.critical("Expired-key alert posted to Slack.")
    except Exception as e:
        logger.critical("Fatal run error: %s", _redact_secrets(e))
    finally:
        logger.info("Run stats at exit: %s", stats)
        if state_store:
            state_store.close()
        if http_client:
            http_client.session.close()


if __name__ == "__main__":
    main()
