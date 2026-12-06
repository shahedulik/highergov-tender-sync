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
from typing import Any, Callable, Dict, Generator, List, Optional, Set, Tuple
from urllib.parse import quote_plus, urlparse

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

BUILD_TAG = "v13.1-naics-whitelist"


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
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
    SLACK_BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN", "").strip()
    SLACK_CHANNEL_ID = os.getenv("SLACK_CHANNEL_ID", "").strip()
    SENDER_NAME = os.getenv("SENDER_NAME", "Shahedul Islam")
    GITHUB_REPO_URL = os.getenv("GITHUB_REPO_URL", "").strip().rstrip("/")

    MAX_TENDERS_PER_RUN = _env_int("MAX_TENDERS_PER_RUN", 10)
    # EXACT delivery-capability NAICS whitelist (query + acceptance)
    NAICS_CODES = [c.strip() for c in os.getenv(
        "NAICS_CODES",
        "541511,541512,541519,423430,518210,541430,541810,512191,561499,611430,611710"
    ).split(",") if c.strip()]
    ALLOWED_NAICS: Set[str] = set(NAICS_CODES)
    NAICS_LABELS = {
        "541511": "Custom Computer Programming",
        "541512": "Computer Systems Design",
        "541519": "Other Computer Related Services",
        "423430": "Computer & Software Wholesalers",
        "518210": "Computing Infrastructure / Data Processing / Hosting",
        "541430": "Graphic Design Services",
        "541810": "Advertising Agencies",
        "512191": "Teleproduction & Postproduction",
        "561499": "All Other Business Support",
        "611430": "Professional & Management Development Training",
        "611710": "Educational Support Services",
    }

    STATE_DB_PATH = os.getenv("STATE_DB_PATH", "seen_ids.db")
    REQUEST_TIMEOUT = _env_int("REQUEST_TIMEOUT", 15)
    SLACK_TIMEOUT = _env_int("SLACK_TIMEOUT", 120)
    FILE_TIMEOUT = _env_int("FILE_TIMEOUT", 120)
    MAX_FILE_SIZE_MB = _env_int("MAX_FILE_SIZE_MB", 50)
    MAX_PAGES_TO_FETCH = _env_int("MAX_PAGES_TO_FETCH", 30)
    MAX_API_CALLS = _env_int("MAX_API_CALLS", 500)
    MAX_DOCS_PER_TENDER = _env_int("MAX_DOCS_PER_TENDER", 10)
    MAX_CONSECUTIVE_DUPLICATES = _env_int("MAX_CONSECUTIVE_DUPLICATES", 15)
    EMPTY_PAGE_LIMIT = _env_int("EMPTY_PAGE_LIMIT", 2)
    INCLUDE_EXTRA_FIELDS = _env_bool("INCLUDE_EXTRA_FIELDS", True)

    MIN_BUDGET = _env_int("MIN_BUDGET", 50000)
    MAX_BUDGET = _env_int("MAX_BUDGET", 800000)
    CEILING_FACTOR = 2.0
    MIN_RELEVANCE_SCORE = _env_int("MIN_RELEVANCE_SCORE", 2)
    FEDERAL_MIN_SCORE = _env_int("FEDERAL_MIN_SCORE", 2)
    STATE_LOCAL_RATIO = 0.8
    MAX_DAYS_UNTIL_DEADLINE = _env_int("MAX_DAYS_UNTIL_DEADLINE", 60)

    SCOPE_PHRASES = [
        "ai", "genai", "generative ai", "artificial intelligence", "machine learning",
        "data science", "data analytics", "predictive analytics", "analytics platform",
        "business intelligence", "power bi", "tableau", "data warehouse", "database",
        "software", "custom software", "software development", "software implementation",
        "application development", "app development", "web application", "mobile app",
        "mobile application", "web development", "website redesign", "website development",
        "web portal", "citizen portal", "client portal", "patient portal", "data portal",
        "web-based", "saas", "paas", "cloud", "cloud migration", "cloud hosting", "aws", "azure",
        "system implementation", "system integration", "api integration", "digital transformation",
        "it consulting", "technology consulting", "it modernization", "cybersecurity",
        "information security", "penetration testing", "gis", "geospatial", "arcgis", "lidar",
        "workflow automation", "process automation", "automation platform", "rpa",
        "marketing automation", "crm", "erp", "salesforce", "servicenow", "workday",
        "e-learning", "online training", "educational technology", "edtech", "lms",
        "learning management", "seo", "search engine optimization", "digital marketing",
        "content management", "cms", "help desk", "service desk", "it support",
        "managed it", "it managed services", "video conferencing", "unified communications",
        "voip", "smart city", "chatbot", "virtual assistant", "permitting system",
        "case management", "records management", "document management", "digital library",
        "online library", "appointment system", "scheduling system", "dispatch system", "cad/avl",
        # creative / production / training / business-support (your delivery NAICS)
        "graphic design", "advertising", "advertising agency", "marketing", "public relations",
        "branding", "video production", "postproduction", "post-production", "teleproduction",
        "animation", "multimedia", "media production", "training", "professional development",
        "management development", "leadership training", "educational support",
        "business support", "administrative support", "back office", "call center",
        "contact center", "document scanning", "digitization", "data entry", "transcription",
        "translation", "interpretation",
    ]
    TITLE_SCOPE_PHRASES = [
        "website", "portal", "platform", "analytics", "automation",
        "mapping", "telecom", "telecommunications", "dashboard", "managed services",
        "graphic design", "advertising", "training", "production", "design services",
    ]
    HARD_EXCLUDE_PHRASES = ["wosb", "edwosb", "women-owned", "women owned", "women's small business"]
    EXCLUDE_PHRASES = [
        "food service", "snack", "meal", "nutrition", "concession", "restaurant", "catering",
        "cafeteria", "grocery", "beverage", "produce", "de-icing", "rock salt", "road salt",
        "bus rental", "bus service", "charter bus", "vehicle leasing", "auction", "surplus",
        "office supplies", "textbook", "furniture", "uniform supply", "apparel",
        "construction", "renovation", "roofing", "paving", "asphalt", "hvac", "plumbing",
        "janitorial", "custodial", "cleaning service", "landscaping", "mowing", "snow removal",
        "security guard", "guarding", "hauling", "waste management", "recycling", "signage",
        "reading diagnostic", "instructional space", "temporary space", "modular building",
        "portable classroom", "refreshment", "transportation services", "printing services",
    ]

    CITY_STATE: Dict[str, str] = {}
    _NY = ["Jackson Heights", "Elmhurst", "Woodside", "East Elmhurst", "Corona", "Sunnyside",
           "Rego Park", "Maspeth", "Astoria", "Flushing", "Forest Hills", "Ridgewood",
           "Long Island City", "Bayside", "Jamaica", "Whitestone", "Great Neck", "Mount Vernon",
           "New Rochelle", "Yonkers", "Mineola", "Garden City", "White Plains", "Poughkeepsie",
           "Kingston", "Albany", "Troy", "Binghamton", "Schenectady", "Utica", "Syracuse",
           "Greenpoint", "Williamsburg", "Bedford-Stuyvesant", "Crown Heights", "Bay Ridge",
           "Park Slope", "Coney Island", "Brooklyn Heights", "DUMBO", "Bushwick",
           "Upper East Side", "Midtown Manhattan", "Harlem", "East Village", "Upper West Side",
           "Greenwich Village", "SoHo", "Washington Heights", "Financial District", "Inwood",
           "Mott Haven", "South Bronx", "Fordham", "Riverdale", "Pelham Bay", "Throggs Neck",
           "Queens", "Brooklyn", "Manhattan", "Bronx", "Staten Island", "New York City", "New York"]
    _NJ = ["Weehawken", "West New York", "Hoboken", "Union City", "North Bergen", "Fort Lee",
           "Jersey City", "Secaucus", "Hackensack", "Bayonne", "Kearny", "Harrison", "Belleville",
           "Passaic", "Newark", "Nutley", "Bloomfield", "Clifton", "East Orange", "Montclair",
           "Elizabeth", "Orange", "West Orange", "Paterson", "Verona", "South Orange", "Maplewood",
           "Caldwell", "Millburn", "Livingston", "Edison", "New Brunswick", "Trenton", "Camden",
           "Atlantic City"]
    _PA = ["Easton", "Bethlehem", "Allentown", "Norristown", "Chester", "Scranton", "Wilkes-Barre",
           "Reading", "Lancaster", "York", "Harrisburg", "Philadelphia"]
    for _c in _NY: CITY_STATE[_c] = "NY"
    for _c in _NJ: CITY_STATE[_c] = "NJ"
    for _c in _PA: CITY_STATE[_c] = "PA"

    PRIORITY_AGENCIES = [
        "City", "County", "Township", "Borough", "Town of", "Village", "State", "Commonwealth",
        "Department", "Authority", "Board of Education", "School District", "Public Schools",
        "University", "College", "Hospital", "Health", "Education", "School", "Transit",
        "Housing", "Port Authority", "Metropolitan", "Municipal",
    ]


logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s | %(levelname)-8s | %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S")
logger = logging.getLogger(__name__)

_EMAIL_RE = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d{1,3}[-.\s])?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)")


class StateStore:
    def __init__(self, db_path: str):
        self.db_path = db_path
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        try:
            self._connect_and_init()
            self.prune_stale_window_ids()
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
            logger.warning("WAL unavailable; default journal mode.")
        self.conn.execute("PRAGMA busy_timeout=5000;")
        self.conn.execute("CREATE TABLE IF NOT EXISTS seen_ids (id TEXT PRIMARY KEY)")
        self.conn.commit()

    def prune_stale_window_ids(self) -> None:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.conn.execute("DELETE FROM seen_ids WHERE id >= 'dtf:' AND id < ?", (f"dtf:{today}:",))
        self.conn.commit()

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM seen_ids").fetchone()[0]

    def is_seen_any(self, ids: List[str]) -> bool:
        if not ids: return False
        ph = ",".join("?" * len(ids))
        try:
            return self.conn.execute("SELECT 1 FROM seen_ids WHERE id IN (" + ph + ") LIMIT 1", ids).fetchone() is not None
        except sqlite3.DatabaseError:
            logger.critical("State read failed; rebuilding, failing open.")
            self._rebuild()
            return False

    def mark_seen(self, ids: List[str], checkpoint: bool = False) -> None:
        if not ids: return
        try:
            self._insert(ids, checkpoint)
        except sqlite3.DatabaseError:
            logger.critical("State write failed; rebuilding, retrying once.")
            self._rebuild()
            self._insert(ids, checkpoint)

    def _insert(self, ids: List[str], checkpoint: bool = False) -> None:
        self.conn.executemany("INSERT OR IGNORE INTO seen_ids (id) VALUES (?)", [(i,) for i in ids])
        self.conn.commit()
        if checkpoint:
            try: self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except sqlite3.DatabaseError: pass

    def _rebuild(self) -> None:
        try: self.conn.close()
        except Exception: pass
        try: os.replace(self.db_path, self.db_path + ".corrupt-" + str(int(time.time())))
        except OSError: pass
        self._connect_and_init()

    def close(self) -> None:
        try:
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            self.conn.close()
        except Exception:
            pass


class DataCleaner:
    INVALID_VALUES = {"none", "n/a", "na", "null", "", "0", "not provided", "not disclosed",
                      "not specified", "unknown", "solicitation", "rfp", "ifb", "rfq",
                      "notice", "tbd", "tba", "to be determined", "to be announced"}
    DATE_FORMATS = ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%m/%d/%Y",
                    "%m/%d/%Y %H:%M", "%m/%d/%Y %I:%M %p", "%d-%b-%Y")
    DATE_ONLY_FORMATS = {"%Y-%m-%d", "%m/%d/%Y", "%d-%b-%Y"}
    BASE_URL = "https://www.highergov.com/contract-opportunity/"

    @staticmethod
    def display_text(s: Any) -> str:
        clean = re.sub(r"<[^>]+>", "", str(s or ""))
        return re.sub(r"\s+", " ", html.unescape(clean)).strip()

    @staticmethod
    def is_valid(value: Any) -> bool:
        if value is None or isinstance(value, bool): return False
        raw = str(value).strip().lower()
        if (raw.startswith("{") and raw.endswith("}")) or (raw.startswith("[") and raw.endswith("]")):
            return False
        s = DataCleaner.display_text(value).lower()
        if not s or s in DataCleaner.INVALID_VALUES: return False
        if len(s.split()) == 1 and s in {"solicitation", "rfp", "ifb", "rfq", "notice", "contract", "award"}:
            return False
        return True

    @staticmethod
    def normalize_text(s: Any) -> str:
        return re.sub(r"[^a-z0-9]+", "", html.unescape(str(s or "")).lower())

    @staticmethod
    def escape_for_slack(text: Any) -> str:
        return (str(text or "").replace("|", "/")
                .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))

    @staticmethod
    def get_item_naics(item: Dict[str, Any]) -> List[str]:
        vals: List[str] = []
        for k in ("naics_code", "naics", "primary_naics_code", "primary_naics",
                  "naics_codes", "naics_code_list", "naics_list"):
            v = item.get(k)
            if v is None: continue
            if isinstance(v, (list, tuple)):
                vals.extend(str(x) for x in v)
            elif isinstance(v, dict):
                vals.extend(str(x) for x in v.values())
            else:
                vals.append(str(v))
        codes: List[str] = []
        for s in vals:
            for c in re.findall(r"\b(\d{6})\b", s):
                if c not in codes: codes.append(c)
        return codes

    @staticmethod
    def naics_fit(item: Dict[str, Any]) -> Optional[str]:
        for c in DataCleaner.get_item_naics(item):
            if c in Config.ALLOWED_NAICS:
                return c
        return None

    @staticmethod
    def topic_variants(item: Dict[str, Any]) -> List[str]:
        title = DataCleaner.display_text(item.get("title"))
        agency = DataCleaner.clean_agency(item)
        out: List[str] = []
        if title:
            nt = DataCleaner.normalize_text(title)
            if len(nt) >= 30: out.append(nt[:160])
            if agency:
                comb = DataCleaner.normalize_text(agency + " " + title)
                if len(comb) >= 30: out.append(comb[:160])
        return out

    @staticmethod
    def get_candidate_ids(item: Dict[str, Any]) -> List[str]:
        cands: List[str] = []
        seen: Set[str] = set()

        def add(c: str) -> None:
            if c and c not in seen:
                seen.add(c); cands.append(c)

        for k in ["opportunity_id", "key", "highergov_id"]:
            v = item.get(k)
            if DataCleaner.is_valid(v):
                raw = str(v).strip()
                add(raw); add(raw.lower()); add("id:" + raw); add("id:" + raw.lower())
        agency = DataCleaner.clean_agency(item) or ""
        agency_norm = DataCleaner.normalize_text(agency)
        notice_id = item.get("notice_id")
        if DataCleaner.is_valid(notice_id):
            raw_nid = str(notice_id).strip()
            if len(raw_nid) >= 20: add("id:" + raw_nid.lower())
            elif agency_norm:
                add("nid:" + hashlib.md5(f"{agency_norm}|{raw_nid.lower()}".encode()).hexdigest())
        sol_num = item.get("solicitation_number")
        if DataCleaner.is_valid(sol_num) and agency_norm:
            add("sol:" + hashlib.md5(DataCleaner.normalize_text(agency + "|" + str(sol_num)).encode()).hexdigest())
        url = DataCleaner.build_highergov_url(item)
        title = DataCleaner.display_text(item.get("title"))
        if url != DataCleaner.BASE_URL and "?search=" not in url:
            add("url:" + hashlib.md5(url.encode()).hexdigest())
            add(hashlib.md5((url + "|" + title).encode()).hexdigest())
        nt = DataCleaner.normalize_text(title)
        if title and (agency_norm or DataCleaner.is_valid(sol_num)):
            fp = "|".join([nt, agency_norm, DataCleaner.normalize_text(sol_num),
                           str(item.get("response_deadline") or item.get("due_date") or item.get("deadline_date") or "")[:10]])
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
        return "eval:" + hashlib.md5(f"{source}|{base}|{loc}|{est}".encode()).hexdigest()

    @staticmethod
    def get_window_id(cands: List[str]) -> str:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return f"dtf:{today}:" + hashlib.md5((cands[0] if cands else "").encode()).hexdigest()

    @staticmethod
    def _from_epoch(v: float) -> Optional[datetime]:
        try:
            ts = v / 1000.0 if v > 1e11 else v
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None

    @staticmethod
    def parse_date(raw: Any) -> Optional[datetime]:
        if raw is None or isinstance(raw, bool): return None
        if isinstance(raw, (int, float)): return DataCleaner._from_epoch(float(raw))
        s = str(raw).strip()
        if not s: return None
        if s.isdigit() and len(s) in (10, 13): return DataCleaner._from_epoch(float(s))
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is not None: return dt.astimezone(timezone.utc)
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
        return (item.get("response_deadline") or item.get("due_date")
                or item.get("deadline_date") or item.get("close_date"))

    @staticmethod
    def is_expired(item: Dict[str, Any]) -> bool:
        dt = DataCleaner.parse_date(DataCleaner.deadline_raw(item))
        return dt < datetime.now(timezone.utc) if dt else False

    @staticmethod
    def slugify(t: Any) -> str:
        return re.sub(r"[-\s]+", "-", re.sub(r"[^\w\s-]", "", str(t)).strip().lower())

    @staticmethod
    def build_highergov_url(item: Dict[str, Any]) -> str:
        for f in ["ui_url", "url", "link", "highergov_url", "path", "opportunity_path"]:
            v = item.get(f)
            if DataCleaner.is_valid(v):
                vs = str(v).strip()
                if vs.startswith("http"): return vs
                if vs.startswith("/"): return "https://www.highergov.com" + vs
                return "https://www.highergov.com/" + vs
        key = (item.get("key") or item.get("opportunity_key") or item.get("highergov_id")
               or item.get("opportunity_id") or item.get("id"))
        title = item.get("title") or ""
        if DataCleaner.is_valid(key):
            ks = str(key).strip().lower()
            if title:
                ts = DataCleaner.slugify(title)[:60].strip("-")
                if ts: return "https://www.highergov.com/contract-opportunity/" + ts + "-" + ks + "/"
            return "https://www.highergov.com/contract-opportunity/" + ks + "/"
        sol = item.get("solicitation_number")
        if DataCleaner.is_valid(sol):
            return "https://www.highergov.com/contract-opportunity/?search=" + quote_plus(str(sol))
        if title:
            return "https://www.highergov.com/contract-opportunity/?search=" + quote_plus(str(title))
        return DataCleaner.BASE_URL

    @staticmethod
    def clean_agency(item: Dict[str, Any]) -> Optional[str]:
        a = (item.get("agency_name") or item.get("agency") or item.get("department")
             or item.get("posted_agency") or item.get("buyer_name"))
        if isinstance(a, dict): a = a.get("name") or a.get("agency_name")
        if not DataCleaner.is_valid(a): return None
        return DataCleaner.display_text(a) or None

    @staticmethod
    def clean_location(item: Dict[str, Any]) -> Optional[str]:
        loc = item.get("place_of_performance") or item.get("pop_location") or item.get("location")
        if isinstance(loc, list) and loc and isinstance(loc[0], dict): loc = loc[0]
        if isinstance(loc, dict):
            parts = [DataCleaner.display_text(p) for p in
                     [loc.get("city"), loc.get("state"), loc.get("country")] if DataCleaner.is_valid(p)]
            if parts: return ", ".join(parts)
        elif DataCleaner.is_valid(loc):
            return DataCleaner.display_text(loc)
        parts = [DataCleaner.display_text(p) for p in
                 [item.get("city") or item.get("pop_city"), item.get("state") or item.get("pop_state")]
                 if DataCleaner.is_valid(p)]
        return ", ".join(parts) if parts else None

    @staticmethod
    def _parse_contact_obj(raw: Any) -> Any:
        if isinstance(raw, (dict, list)): return raw
        if isinstance(raw, str) and ("{" in raw or "[" in raw):
            try: return ast.literal_eval(raw)
            except Exception:
                try: return json.loads(raw.replace("'", '"'))
                except Exception: return None
        return None

    @staticmethod
    def _extract_phone(val: Any, explicit_phone_field: bool = False) -> Optional[str]:
        s = DataCleaner.display_text(val)
        if not s: return None
        m = _PHONE_RE.search(s)
        if m: return m.group(0)
        if explicit_phone_field:
            digits = re.sub(r"\D", "", s)
            if len(digits) == 11 and digits.startswith("1"): digits = digits[1:]
            if len(digits) == 10: return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"
        return None

    @staticmethod
    def clean_contact(item: Dict[str, Any]) -> Optional[str]:
        name = title = email = phone = None
        for k in ["primary_contact_name", "contact_name", "point_of_contact_name"]:
            v = item.get(k)
            if DataCleaner.is_valid(v) and not str(v).strip().startswith("{"):
                name = DataCleaner.display_text(v); break
        for k in ["primary_contact_title", "contact_title", "point_of_contact_title"]:
            v = item.get(k)
            if DataCleaner.is_valid(v) and not str(v).strip().startswith("{"):
                title = DataCleaner.display_text(v); break
        for k in ["primary_contact_email", "contact_email", "point_of_contact_email"]:
            v = item.get(k)
            if DataCleaner.is_valid(v):
                m = _EMAIL_RE.search(str(v))
                if m: email = m.group(0); break
        for k in ["primary_contact_phone", "contact_phone", "point_of_contact_phone"]:
            v = item.get(k)
            if DataCleaner.is_valid(v):
                p = DataCleaner._extract_phone(v, explicit_phone_field=True)
                if p: phone = p; break
        stack: List[Tuple[Any, int]] = []
        for f in ["primary_contact", "contact", "contacts", "point_of_contact"]:
            parsed = DataCleaner._parse_contact_obj(item.get(f))
            if parsed: stack.append((parsed, 0))
        while stack:
            obj, d = stack.pop()
            if d > 3: continue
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
                            if m: email = m.group(0)
                        if not phone:
                            is_phone_key = "phone" in kl or "tel" in kl
                            if is_phone_key or any(c in sv for c in "()-. "):
                                p = DataCleaner._extract_phone(sv, explicit_phone_field=is_phone_key)
                                if p: phone = p
                    elif isinstance(v, (dict, list)):
                        stack.append((v, d + 1))
            elif isinstance(obj, list):
                for v in reversed(obj):
                    if isinstance(v, (dict, list)): stack.append((v, d + 1))
        ident = " - ".join([p for p in [name, title] if p and len(p) < 100])
        methods = [m for m in [email, phone] if m]
        if ident and methods: return f"{ident} ({', '.join(methods)})"
        if ident: return ident
        return ", ".join(methods) if methods else None

    @staticmethod
    def clean_due_date(item: Dict[str, Any]) -> Optional[str]:
        raw = DataCleaner.deadline_raw(item)
        if not DataCleaner.is_valid(raw): return None
        dt = DataCleaner.parse_date(raw)
        return dt.astimezone(EASTERN_TZ).strftime("%d-%b-%Y") if dt else str(raw)[:10]

    @staticmethod
    def clean_summary(item: Dict[str, Any]) -> Optional[str]:
        title = DataCleaner.display_text(item.get("title")).lower()
        best, best_len = None, 0
        for field in ["description", "synopsis", "summary", "scope", "background", "overview"]:
            raw = item.get(field)
            if raw is None or not DataCleaner.is_valid(raw): continue
            t = DataCleaner.display_text(raw)
            if len(t) < 50: continue
            lt = t.lower()
            if lt in DataCleaner.INVALID_VALUES or lt == title: continue
            if len(t) < 150 and any(p in lt for p in ["this is a solicitation", "see attached", "refer to attached"]):
                continue
            if len(t) > best_len:
                best_len = len(t)
                best = t[:1200].rsplit(" ", 1)[0] + "..." if len(t) > 1200 else t
        return best

    @staticmethod
    def clean_solicitation_id(item: Dict[str, Any]) -> Optional[str]:
        s = item.get("solicitation_number") or item.get("solicitation_id") or item.get("notice_id")
        return DataCleaner.display_text(s) if DataCleaner.is_valid(s) else None

    @staticmethod
    def _fmt_money(n: float) -> str:
        return "${:,.0f}".format(n) if float(n).is_integer() else "${:,.2f}".format(n)

    @staticmethod
    def clean_est_value(item: Dict[str, Any]) -> Optional[str]:
        def fmt(v: Any) -> Optional[str]:
            f = RelevanceScorer._parse_num(v)
            return DataCleaner._fmt_money(f) if f is not None else None
        mn = fmt(item.get("estimated_value_min") or item.get("award_amount_min") or item.get("budget_min"))
        mx = fmt(item.get("estimated_value_max") or item.get("award_amount_max") or item.get("budget_max"))
        if mn and mx: return mn + " - " + mx
        if mn: return mn + "+"
        if mx: return "Up to " + mx
        val = (item.get("estimated_value") or item.get("award_amount") or item.get("value")
               or item.get("potential_value") or item.get("budget"))
        if not DataCleaner.is_valid(val): return None
        if isinstance(val, (int, float)):
            return DataCleaner._fmt_money(float(val)) if val > 0 else None
        s = str(val).strip()
        m = re.match(r"^\$?\s*([\d,\.]+\s*(?:k|m|b|thousand|million|billion)?)\s*(?:-|:|–|—|to)\s*\$?\s*([\d,\.]+\s*(?:k|m|b|thousand|million|billion)?)$", s, re.I)
        if m:
            a, b = fmt(m.group(1)), fmt(m.group(2))
            if a and b: return a + " - " + b
        n = RelevanceScorer._parse_num(s)
        if n is not None: return DataCleaner._fmt_money(n)
        return DataCleaner.display_text(s) if len(s) < 60 else None

    @staticmethod
    def get_enrichment_data(item: Dict[str, Any]) -> Dict[str, str]:
        ex: Dict[str, str] = {}
        sa = item.get("set_aside") or item.get("type_of_set_aside")
        if DataCleaner.is_valid(sa) and DataCleaner.display_text(sa).lower() != "unrestricted":
            ex["Set-Aside"] = DataCleaner.display_text(sa)
        cat = item.get("naics_title") or item.get("naics_description") or item.get("category")
        if DataCleaner.is_valid(cat): ex["Category"] = DataCleaner.display_text(cat)
        return ex


class ResilientHttpClient:
    def __init__(self, timeout=15, max_file_size_mb=50, file_timeout=120, max_calls=500):
        self.timeout = timeout
        self.file_timeout = file_timeout
        self.max_file_size_mb = max_file_size_mb
        self.max_calls = max_calls
        self.calls = 0
        self.auth_failed = False
        self.consecutive_failures = 0
        self.session = requests.Session()
        retry = Retry(total=3, backoff_factor=2, status_forcelist=[429, 500, 502, 503, 504],
                      allowed_methods=["GET", "HEAD"])
        ad = HTTPAdapter(max_retries=retry)
        self.session.mount("http://", ad)
        self.session.mount("https://", ad)

    def unhealthy(self) -> bool:
        return self.auth_failed or self.consecutive_failures >= 5

    def budget_exhausted(self) -> bool:
        return self.calls >= self.max_calls

    @staticmethod
    def _is_highergov_host(url: str) -> bool:
        host = (urlparse(url).hostname or "").lower()
        return host == "highergov.com" or host.endswith(".highergov.com")

    def get_json(self, url, params=None, is_document_endpoint=False) -> Any:
        self.calls += 1
        try:
            r = self.session.get(url, params=params, timeout=self.timeout)
            if r.status_code in (401, 403) and self._is_highergov_host(url):
                self.auth_failed = True
                logger.critical("HigherGov auth rejected (%s). Check HIGHERGOV_API_KEY.", r.status_code)
                return {}
            r.raise_for_status()
            d = r.json()
            if not is_document_endpoint:
                self.consecutive_failures = 0
            return d if isinstance(d, (dict, list)) else {}
        except (requests.exceptions.RequestException, ValueError) as e:
            if not is_document_endpoint:
                self.consecutive_failures += 1
            logger.error("HTTP GET failed for %s: %s",
                         _redact_secrets(url.split("?")[0]), _redact_secrets(e))
            return {}

    def get_bytes_safe(self, url, api_key=None) -> Optional[bytes]:
        safe_url = _redact_secrets(url.split("?")[0])
        try:
            parsed = urlparse(url)
            ql = (parsed.query or "").lower()
            needs_key = (bool(api_key) and self._is_highergov_host(url)
                         and "api_key=" not in ql and "x-amz-signature=" not in ql)
            params = {"api_key": api_key} if needs_key else None
            cap = self.max_file_size_mb * 1024 * 1024
            with self.session.get(url, params=params, stream=True, timeout=self.file_timeout) as r:
                r.raise_for_status()
                cl = r.headers.get("content-length")
                if cl and cl.isdigit() and int(cl) > cap:
                    logger.warning("File too large by header, skipping: %s", safe_url)
                    return None
                chunks: List[bytes] = []
                total = 0
                for ch in r.iter_content(chunk_size=65536):
                    if not ch: continue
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
    FEDERAL_URL = "https://www.highergov.com/api-external/opportunity/"
    STATE_LOCAL_URL = "https://www.highergov.com/api-external/sl-contract/"

    def __init__(self, http_client, api_key):
        self.http_client = http_client
        self.api_key = api_key

    @staticmethod
    def _extract_results(d: Any) -> List[Dict[str, Any]]:
        if isinstance(d, list): return [x for x in d if isinstance(x, dict)]
        if isinstance(d, dict):
            for k in ("results", "data", "items", "opportunities"):
                v = d.get(k)
                if isinstance(v, list): return [x for x in v if isinstance(x, dict)]
        return []

    def stream_opportunities(self, naics, endpoint, max_pages, start_page=1) -> Generator[Dict[str, Any], None, None]:
        page = start_page
        while page <= max_pages and not self.http_client.unhealthy() and not self.http_client.budget_exhausted():
            d = self.http_client.get_json(endpoint, {
                "api_key": self.api_key, "naics_code": naics,
                "page_number": str(page), "is_active": "true"})
            res = self._extract_results(d)
            if not res: return
            for it in res:
                it["_page"] = page
                yield it
            page += 1

    def fetch_documents(self, item) -> List[Dict[str, Any]]:
        dp = item.get("document_path")
        if isinstance(dp, str) and dp.strip():
            dp = dp.strip()
            if dp.startswith("http"):
                url = dp
                pr = {"api_key": self.api_key} if (
                    ResilientHttpClient._is_highergov_host(dp)
                    and "api_key=" not in (urlparse(dp).query or "").lower()) else None
            elif dp.startswith("/"):
                url = "https://www.highergov.com" + dp
                pr = {"api_key": self.api_key}
            else:
                url = "https://www.highergov.com/api-external/document/"
                pr = {"api_key": self.api_key, "document_path": dp}
            d = self._extract_results(self.http_client.get_json(url, pr, is_document_endpoint=True))
            if d: return d
        oid = item.get("opportunity_id") or item.get("key") or item.get("highergov_id")
        if DataCleaner.is_valid(oid):
            d = self._extract_results(self.http_client.get_json(
                "https://www.highergov.com/api-external/document/",
                {"api_key": self.api_key, "opportunity_id": str(oid).strip()},
                is_document_endpoint=True))
            if d: return d
        for k in ["documents", "attachments", "files"]:
            v = item.get(k)
            if isinstance(v, list) and v: return [x for x in v if isinstance(x, dict)]
        return []


class PageGate:
    def __init__(self, limit=2):
        self.limit = limit
        self.last = None
        self.total = 0
        self.new = 0
        self.streak = 0

    def observe(self, page) -> bool:
        if page != self.last:
            if self.last is not None:
                if self.total > 0 and self.new == 0: self.streak += 1
                else: self.streak = 0
            self.last = page
            self.total = 0
            self.new = 0
        self.total += 1
        return self.streak >= self.limit

    def mark_new(self):
        self.new += 1


class SlackService:
    def __init__(self, token, channel_id, sender_name, http_client, api_key,
                 max_docs, include_extras, timeout=120):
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
        for _ in range(2):
            kw: Dict[str, Any] = {"channel": self.channel_id, "limit": 200}
            if cursor: kw["cursor"] = cursor
            res = self._call_with_retry(self.client.conversations_history, log_perm_warn=True, **kw)
            if not res: break
            for msg in res.get("messages", []):
                text = msg.get("text") or ""
                if text.startswith("Topic : "):
                    topic_text = text.split(" | ")[0][len("Topic : "):].strip()
                    n = DataCleaner.normalize_text(topic_text)
                    if len(n) >= 30: topics.add(n[:160])
            cursor = (res.get("response_metadata") or {}).get("next_cursor")
            if not cursor: break
        return topics

    def _call_with_retry(self, func, log_perm_warn=False, **kw) -> Any:
        for attempt in range(3):
            fo = kw.get("file")
            if fo is not None and hasattr(fo, "seek"):
                try: fo.seek(0)
                except Exception: pass
            try:
                return func(**kw)
            except SlackApiError as e:
                st = getattr(e.response, "status_code", None)
                if attempt < 2 and st == 429:
                    headers = getattr(e.response, "headers", None) or {}
                    try: wait = int(headers.get("retry-after", 3) or 3)
                    except (TypeError, ValueError): wait = 3
                    logger.warning("Slack rate limited; waiting %ss.", wait)
                    time.sleep(min(wait, 30) + 1)
                    continue
                if attempt < 2 and st in (500, 502, 503, 504):
                    time.sleep(2 * (attempt + 1))
                    continue
                if log_perm_warn:
                    logger.warning("Channel history unavailable (ensure channels:history/groups:history): %s", _redact_secrets(e))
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

    def _safe_message(self, text, thread_ts=None, unfurl=True) -> Optional[str]:
        kw: Dict[str, Any] = {"channel": self.channel_id, "text": text, "username": self.sender_name,
                              "unfurl_links": unfurl, "unfurl_media": unfurl}
        if thread_ts: kw["thread_ts"] = thread_ts
        res = self._call_with_retry(self.client.chat_postMessage, **kw)
        if res: time.sleep(1)
        return res.get("ts") if res else None

    @staticmethod
    def _safe_slack_url(url: str) -> str:
        return url.strip().replace(" ", "%20").replace("<", "%3C").replace(">", "%3E").replace("|", "%7C")

    @staticmethod
    def _cap(s, limit):
        if not s: return s
        return s if len(s) <= limit else s[:limit - 3].rsplit(" ", 1)[0] + "..."

    def post_tender(self, item, highergov_link, hg_client, on_main_posted=None, relevance_reasons=None) -> bool:
        esc = DataCleaner.escape_for_slack
        cap = self._cap
        title = DataCleaner.display_text(item.get("title")) or "Tender Opportunity"
        display_title = title[:300] + ("..." if len(title) > 300 else "")
        agency = cap(DataCleaner.clean_agency(item), 120)
        summary = DataCleaner.clean_summary(item)
        location = cap(DataCleaner.clean_location(item), 120)
        contact = cap(DataCleaner.clean_contact(item), 160)
        due = DataCleaner.clean_due_date(item)
        sol = cap(DataCleaner.clean_solicitation_id(item), 60)
        est = cap(DataCleaner.clean_est_value(item), 60)
        nt_raw = item.get("type") or item.get("notice_type")
        nt = DataCleaner.display_text(nt_raw).upper() if DataCleaner.is_valid(nt_raw) else None
        extras = DataCleaner.get_enrichment_data(item)

        topic_part = f"Topic : {esc(agency)} — {esc(display_title)}" if agency else f"Topic : {esc(display_title)}"
        tail: List[str] = []
        if location: tail.append("Location : " + esc(location))
        if contact: tail.append("Contact: " + esc(contact))
        if est: tail.append("AI Estimated Budget : " + esc(est))
        if due: tail.append("Due Date : " + esc(due))
        if self.include_extras:
            if sol: tail.append("Solicitation ID : " + esc(sol))
            if nt: tail.append("Type : " + esc(nt))
            if "Set-Aside" in extras: tail.append("Set-Aside : " + esc(cap(extras["Set-Aside"], 60)))
            if "Category" in extras: tail.append("Category : " + esc(cap(extras["Category"], 80)))
        if relevance_reasons:
            tail.append("Match : " + esc(cap("; ".join(relevance_reasons[:3]), 160)))

        escaped_summary = None
        if summary:
            overhead = len(topic_part) + sum(len(p) + 3 for p in tail) + 3 + len("Summary : ")
            room = 3900 - overhead
            if room >= 150:
                ce = esc(summary)
                if len(ce) <= room:
                    escaped_summary = ce
                else:
                    cut = max(50, min(len(summary), room - 10))
                    while cut > 50:
                        trimmed = summary[:cut].rsplit(" ", 1)[0] + "..."
                        ce = esc(trimmed)
                        if len(ce) <= room:
                            escaped_summary = ce
                            break
                        cut -= 40
        parts = [topic_part]
        if escaped_summary: parts.append("Summary : " + escaped_summary)
        parts.extend(tail)
        text = " | ".join(parts)
        if len(text) > 3900:
            text = re.sub(r"&[a-zA-Z]*$", "", text[:3897]) + "..."

        parent_ts = self._safe_message(text)
        if not parent_ts: return False
        if on_main_posted:
            try: on_main_posted()
            except Exception as e: logger.critical("Immediate state commit failed: %s", _redact_secrets(e))

        docs = hg_client.fetch_documents(item)[:self.max_docs]
        fallback: List[str] = []
        for doc in docs:
            if not isinstance(doc, dict): continue
            fu = doc.get("download_url") or doc.get("url") or doc.get("file_url")
            if not fu or not isinstance(fu, str): continue
            fu = fu.strip()
            if fu.startswith("/"): fu = "https://www.highergov.com" + fu
            raw_fn = str(doc.get("file_name") or doc.get("title") or doc.get("name") or "Tender_Document.pdf")
            clean_fn = re.sub(r"[\r\n|]+", "-", raw_fn).strip()[:100] or "Tender_Document.pdf"
            fb = self.http_client.get_bytes_safe(fu, api_key=self.api_key)
            if not fb:
                fallback.append(f"<{self._safe_slack_url(fu)}|{esc(clean_fn)}>")
                continue
            res = self._call_with_retry(self.client.files_upload_v2, channel=self.channel_id,
                                        thread_ts=parent_ts, filename=clean_fn,
                                        file=io.BytesIO(fb), title=clean_fn)
            if res: time.sleep(1)
            else: fallback.append(f"<{self._safe_slack_url(fu)}|{esc(clean_fn)}>")
        reply: List[str] = []
        if fallback: reply.append("Attached Documents: " + ", ".join(fallback[:5]))
        reply.append("HigherGov Tender Link: " + self._safe_slack_url(highergov_link))
        self._safe_message(" | ".join(reply), thread_ts=parent_ts, unfurl=False)
        return True


class RelevanceScorer:
    _SCOPE_RE = re.compile(r"\b(?:" + "|".join(re.escape(p) for p in Config.SCOPE_PHRASES) + r")\b", re.I)
    _TITLE_SCOPE_RE = re.compile(r"\b(?:" + "|".join(re.escape(p) for p in Config.TITLE_SCOPE_PHRASES) + r")\b", re.I)
    _HARD_EXCLUDE_RE = re.compile(r"\b(?:" + "|".join(re.escape(p) for p in Config.HARD_EXCLUDE_PHRASES) + r")\b", re.I)
    _EXCLUDE_RE = re.compile(r"\b(?:" + "|".join(re.escape(p) for p in Config.EXCLUDE_PHRASES) + r")\b", re.I)
    _TECH_TITLE_OVERRIDE_RE = re.compile(
        r"\b(?:software|platform|portal|website|web-based|saas|cloud|database|gis|geospatial|"
        r"ai|artificial intelligence|machine learning|cybersecurity|automation|analytics|"
        r"dashboard|erp|crm|mobile app|application development|it consulting|graphic design|"
        r"advertising|teleproduction|postproduction|training)\b", re.I)
    
    _STATE_MAP = {"new york": "NY", "ny": "NY", "new jersey": "NJ", "nj": "NJ",
                  "pennsylvania": "PA", "pa": "PA"}
    _COUNTRY_TOKENS = {"usa", "us", "u.s.", "u.s.a.", "united states", "united states of america"}
    _NON_TARGET_STATES = {
        "al", "alabama", "ak", "alaska", "az", "arizona", "ar", "arkansas", "ca", "california",
        "co", "colorado", "ct", "connecticut", "de", "delaware", "dc", "d.c.",
        "district of columbia", "fl", "florida", "ga", "georgia", "hi", "hawaii", "id", "idaho",
        "il", "illinois", "in", "indiana", "ia", "iowa", "ks", "kansas", "ky", "kentucky",
        "la", "louisiana", "me", "maine", "md", "maryland", "ma", "massachusetts", "mi", "michigan",
        "mn", "minnesota", "ms", "mississippi", "mo", "missouri", "mt", "montana", "ne", "nebraska",
        "nv", "nevada", "nh", "new hampshire", "nm", "new mexico", "nc", "north carolina",
        "nd", "north dakota", "oh", "ohio", "ok", "oklahoma", "or", "oregon", "ri", "rhode island",
        "sc", "south carolina", "sd", "south dakota", "tn", "tennessee", "tx", "texas", "ut", "utah",
        "vt", "vermont", "va", "virginia", "wa", "washington", "wv", "west virginia", "wi", "wisconsin",
        "wy", "wyoming", "pr", "puerto rico", "vi", "gu",
    }
    
    # FIX: Initialize regex maps safely without class-body loops
    _CITY_RE: Dict[str, re.Pattern] = {}
    _CANONICAL_CITY: Dict[str, str] = {c.lower(): c for c in Config.CITY_STATE}
    
    @classmethod
    def _init_city_regex(cls):
        if cls._CITY_RE: return
        for st in ("NY", "NJ", "PA"):
            cities = sorted([c for c, s in Config.CITY_STATE.items() if s == st], key=len, reverse=True)
            pattern_str = "|".join(re.escape(c.lower()) for c in cities)
            cls._CITY_RE[st] = re.compile(r"\b(?:" + pattern_str + r")\b")

    @staticmethod
    def _parse_single_amount(s: str) -> Optional[float]:
        s = s.replace("$", "").replace(",", "").strip().lower()
        if not s: return None
        mult = 1.0
        for suffix, factor in (("billion", 1e9), ("million", 1e6), ("thousand", 1e3),
                               ("b", 1e9), ("m", 1e6), ("k", 1e3)):
            if s.endswith(suffix):
                s = s[:-len(suffix)].strip()
                mult = factor
                break
        try:
            val = float(s) * mult
            return val if val > 0 else None
        except ValueError:
            return None

    @staticmethod
    def _parse_num(v: Any) -> Optional[float]:
        if v is None or isinstance(v, bool): return None
        if isinstance(v, (int, float)): return float(v) if v > 0 else None
        s = str(v).strip()
        if not s: return None
        m = re.match(r"^\$?\s*([\d,\.]+\s*(?:k|m|b|thousand|million|billion)?)\s*(?:-|:|–|—|to)\s*\$?\s*([\d,\.]+\s*(?:k|m|b|thousand|million|billion)?)$", s, re.I)
        if m:
            a = RelevanceScorer._parse_single_amount(m.group(1))
            b = RelevanceScorer._parse_single_amount(m.group(2))
            return (a + b) / 2.0 if (a is not None and b is not None) else None
        return RelevanceScorer._parse_single_amount(s)

    @staticmethod
    def scope_gate(item) -> Tuple[bool, Optional[str], Optional[str]]:
        title = DataCleaner.display_text(item.get("title")).lower()
        sa = DataCleaner.display_text(item.get("set_aside") or item.get("type_of_set_aside") or "").lower()
        hm = RelevanceScorer._HARD_EXCLUDE_RE.search(title) or RelevanceScorer._HARD_EXCLUDE_RE.search(sa)
        if hm: return False, None, hm.group(0).lower()
        
        fit = DataCleaner.naics_fit(item)
        sm = RelevanceScorer._EXCLUDE_RE.search(sa)
        if sm: return False, None, sm.group(0).lower()
        
        tm = RelevanceScorer._EXCLUDE_RE.search(title)
        if tm and not RelevanceScorer._TECH_TITLE_OVERRIDE_RE.search(title) and not fit:
            return False, None, tm.group(0).lower()
            
        body_parts: List[str] = []
        for field in ["description", "synopsis", "summary", "scope", "background", "overview"]:
            raw = item.get(field)
            if raw is not None and DataCleaner.is_valid(raw):
                body_parts.append(DataCleaner.display_text(raw).lower())
        body = " ".join(body_parts)
        
        ms = RelevanceScorer._SCOPE_RE.search(title + " " + body) or RelevanceScorer._TITLE_SCOPE_RE.search(title)
        if ms: return True, ms.group(0), None
        
        if fit:
            return True, f"NAICS {fit} ({Config.NAICS_LABELS.get(fit, 'delivery capability')})", None
            
        return False, None, None

    @staticmethod
    def location_state(loc) -> Optional[str]:
        if not loc: return None
        parts = [p.strip() for p in loc.split(",") if p.strip()]
        for part in reversed(parts):
            cleaned = re.sub(r"\b\d{5}(?:-\d{4})?\b", "", part.lower())
            cleaned = re.sub(r"\s+", " ", cleaned).strip(" .-")
            if not cleaned or cleaned in RelevanceScorer._COUNTRY_TOKENS: continue
            if cleaned in RelevanceScorer._STATE_MAP: return RelevanceScorer._STATE_MAP[cleaned]
            if cleaned in RelevanceScorer._NON_TARGET_STATES: return None
            
            m_tail = re.search(r"\s+([a-z]{2})$", cleaned)
            if m_tail:
                code = m_tail.group(1)
                if code in RelevanceScorer._STATE_MAP: return RelevanceScorer._STATE_MAP[code]
                if code in RelevanceScorer._NON_TARGET_STATES: return None
        return None

    @staticmethod
    def budget_match(item) -> Tuple[bool, Optional[str]]:
        mn = RelevanceScorer._parse_num(item.get("estimated_value_min") or item.get("award_amount_min") or item.get("budget_min"))
        mx = RelevanceScorer._parse_num(item.get("estimated_value_max") or item.get("award_amount_max") or item.get("budget_max"))
        ceil = Config.MAX_BUDGET * Config.CEILING_FACTOR
        f = DataCleaner._fmt_money
        
        if mn is not None and mx is not None:
            overlap = mx >= Config.MIN_BUDGET and mn <= Config.MAX_BUDGET
            ok = overlap and (mx <= ceil or mn >= Config.MIN_BUDGET)
            label = f"{f(mn)} - {f(mx)}"
            return ok, ("Budget " + label + (" (task-order band fits)" if ok else " out of band"))
            
        if mx is not None and mn is None:
            ok = Config.MIN_BUDGET <= mx <= ceil
            return ok, ("Ceiling " + f(mx) + (" (task orders fit band)" if ok else " out of band"))
            
        if mn is not None and mx is None:
            ok = Config.MIN_BUDGET <= mn <= Config.MAX_BUDGET
            return ok, ("Floor " + f(mn) + (" in range" if ok else " out of range"))
            
        val = RelevanceScorer._parse_num(item.get("estimated_value") or item.get("award_amount")
                                         or item.get("value") or item.get("potential_value") or item.get("budget"))
        if val is not None:
            ok = Config.MIN_BUDGET <= val <= Config.MAX_BUDGET
            return ok, ("Budget " + f(val) + (" in range" if ok else " out of range"))
            
        return False, None

    @staticmethod
    def is_within_deadline_window(item) -> bool:
        raw = DataCleaner.deadline_raw(item)
        if not raw: return True
        dt = DataCleaner.parse_date(raw)
        if not dt: return True
        return (dt - datetime.now(timezone.utc)).days <= Config.MAX_DAYS_UNTIL_DEADLINE

    @staticmethod
    def calculate_score(item) -> Tuple[int, List[str], bool]:
        score = 0
        reasons: List[str] = []
        
        in_range, budget_reason = RelevanceScorer.budget_match(item)
        if budget_reason is not None:
            if in_range:
                score += 2; reasons.append(budget_reason)
            else:
                return 0, reasons + [budget_reason], True
                
        fit = DataCleaner.naics_fit(item)
        if fit:
            score += 1
            reasons.append("Business fit: NAICS " + fit)
            
        loc = DataCleaner.clean_location(item)
        st = RelevanceScorer.location_state(loc)
        if st in ("NY", "NJ", "PA"):
            # Ensure regex is initialized before use
            RelevanceScorer._init_city_regex() 
            m = RelevanceScorer._CITY_RE[st].search((loc or "").lower())
            if m:
                score += 2
                city_disp = RelevanceScorer._CANONICAL_CITY.get(m.group(0).lower(), m.group(0).title())
                reasons.append("Priority city: " + city_disp)
            else:
                score += 1; reasons.append("NY/NJ/PA region")
                
        agency = DataCleaner.clean_agency(item)
        if agency:
            al = agency.lower()
            for pa in Config.PRIORITY_AGENCIES:
                if pa.lower() in al:
                    score += 1; reasons.append("Agency: " + pa); break
                    
        return score, reasons, False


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
    logger.info("NAICS whitelist: %s", ", ".join(config.NAICS_CODES))
    logger.info("Quota: State/Local=%s Federal=%s (fed>=%s) | budget $%s-$%s | window %sd | pages<=%s | calls<=%s",
                sl_cap, fed_cap, config.FEDERAL_MIN_SCORE, config.MIN_BUDGET, config.MAX_BUDGET,
                config.MAX_DAYS_UNTIL_DEADLINE, config.MAX_PAGES_TO_FETCH, config.MAX_API_CALLS)

    http_client = None
    state_store = None
    collected = 0
    posted = {"State/Local": 0, "Federal": 0}
    stats = {"posted": 0, "backfill_posted": 0, "duplicate_skipped": 0, "slack_duplicate_skipped": 0,
             "expired_skipped": 0, "out_of_budget": 0, "out_of_scope": 0, "no_tech_scope": 0,
             "low_relevance_skipped": 0, "federal_low_match": 0, "unidentifiable": 0,
             "deadline_too_far": 0, "feed_collapse_skipped": 0, "naics_accepted": 0}
    abort = False
    resume_page: Dict[Tuple[str, str], int] = {}
    exhausted: Set[Tuple[str, str]] = set()
    feed_sigs: Dict[str, Set[str]] = {}

    try:
        http_client = ResilientHttpClient(config.REQUEST_TIMEOUT, config.MAX_FILE_SIZE_MB,
                                          config.FILE_TIMEOUT, config.MAX_API_CALLS)
        state_store = StateStore(config.STATE_DB_PATH)
        hg = HigherGovClient(http_client, config.HIGHERGOV_API_KEY)
        slack = SlackService(config.SLACK_BOT_TOKEN, config.SLACK_CHANNEL_ID, config.SENDER_NAME,
                             http_client, config.HIGHERGOV_API_KEY, config.MAX_DOCS_PER_TENDER,
                             config.INCLUDE_EXTRA_FIELDS, timeout=config.SLACK_TIMEOUT)
        known = state_store.count()
        logger.info("State loaded: %s known aliases.", known)
        if known == 0:
            logger.warning("State DB EMPTY. If not first run, storage is ephemeral.")
        slack_topics = slack.recent_topic_set()
        logger.info("Channel memory loaded: %s recent topics.", len(slack_topics))

        seen_in_run: Set[str] = set()
        sources = [(HigherGovClient.STATE_LOCAL_URL, "State/Local"),
                   (HigherGovClient.FEDERAL_URL, "Federal")]

        def _run_pass(source_caps, allowed_sources, pass_label, use_resume) -> Set[str]:
            nonlocal collected, abort
            capped_sources: Set[str] = set()
            for naics in config.NAICS_CODES:
                if abort or collected >= n: break
                for endpoint, source in sources:
                    if abort or collected >= n: break
                    if source not in allowed_sources: continue
                    cap = source_caps[source]
                    if posted[source] >= cap:
                        capped_sources.add(source); continue
                    key = (naics, endpoint)
                    if use_resume and key in exhausted: continue
                    start = resume_page.get(key, 1) if use_resume else 1
                    seen_in_stream: Set[str] = set()
                    consec_dup = 0
                    gate = PageGate(config.EMPTY_PAGE_LIMIT)
                    stream_exhausted = True
                    first_item = True
                    for item in hg.stream_opportunities(naics, endpoint, config.MAX_PAGES_TO_FETCH, start_page=start):
                        page = item.get("_page", start)
                        resume_page[key] = page
                        if first_item:
                            first_item = False
                            sig_c = DataCleaner.get_candidate_ids(item)
                            sig = sig_c[0] if sig_c else DataCleaner.normalize_text(item.get("title"))
                            bucket = feed_sigs.setdefault(endpoint, set())
                            if endpoint == HigherGovClient.STATE_LOCAL_URL and sig in bucket:
                                stats["feed_collapse_skipped"] += 1
                                stream_exhausted = False
                                break
                            bucket.add(sig)
                        if gate.observe(page):
                            logger.info("Stream %s/%s: %s fully-historical pages; stopping.",
                                        source, naics, gate.streak)
                            stream_exhausted = False; break
                        if collected >= n or abort:
                            stream_exhausted = False; break
                        if posted[source] >= cap:
                            capped_sources.add(source); stream_exhausted = False; break
                        if http_client.unhealthy() or http_client.budget_exhausted():
                            logger.critical("Stopping: API unhealthy or call budget exhausted.")
                            abort = True; stream_exhausted = False; break
                        try:
                            cands = DataCleaner.get_candidate_ids(item)
                            if not cands:
                                stats["unidentifiable"] += 1; continue
                            eval_id = DataCleaner.get_eval_id(source, item, cands)
                            window_id = DataCleaner.get_window_id(cands)
                            check_ids = cands + [eval_id, window_id]
                            in_stream = any(c in seen_in_stream for c in check_ids)
                            in_run = any(c in seen_in_run for c in check_ids)
                            in_db = (not in_run) and state_store.is_seen_any(check_ids)
                            if in_stream or in_run or in_db:
                                stats["duplicate_skipped"] += 1
                                seen_in_stream.update(check_ids)
                                if in_db or in_stream:
                                    consec_dup += 1
                                    if consec_dup >= config.MAX_CONSECUTIVE_DUPLICATES:
                                        logger.info("%s consecutive duplicates on %s/%s; stopping.",
                                                    consec_dup, naics, source)
                                        stream_exhausted = False; break
                                continue
                            consec_dup = 0
                            gate.mark_new()
                            variants = DataCleaner.topic_variants(item)
                            if variants and any(v in slack_topics for v in variants):
                                stats["slack_duplicate_skipped"] += 1
                                seen_in_stream.update(cands); seen_in_run.update(cands)
                                state_store.mark_seen(cands); continue
                            if DataCleaner.is_expired(item):
                                stats["expired_skipped"] += 1
                                seen_in_stream.update(cands); seen_in_run.update(cands)
                                state_store.mark_seen(cands); continue
                            if not RelevanceScorer.is_within_deadline_window(item):
                                stats["deadline_too_far"] += 1
                                seen_in_stream.update(cands + [window_id])
                                seen_in_run.update(cands + [window_id])
                                state_store.mark_seen([window_id]); continue
                            passes, kw, ex = RelevanceScorer.scope_gate(item)
                            if ex:
                                stats["out_of_scope"] += 1
                                seen_in_stream.update(cands); seen_in_run.update(cands)
                                state_store.mark_seen(cands); continue
                            if not passes:
                                stats["no_tech_scope"] += 1
                                seen_in_stream.update(cands); seen_in_run.update(cands)
                                state_store.mark_seen(cands); continue
                            if DataCleaner.naics_fit(item):
                                stats["naics_accepted"] += 1
                            score, reasons, hard_reject = RelevanceScorer.calculate_score(item)
                            score += 1
                            reasons = ["Scope: " + str(kw)] + reasons
                            if hard_reject:
                                stats["out_of_budget"] += 1
                                seen_in_stream.update([eval_id]); seen_in_run.update([eval_id])
                                state_store.mark_seen([eval_id]); continue
                            if source == "Federal" and score < config.FEDERAL_MIN_SCORE:
                                stats["federal_low_match"] += 1
                                seen_in_stream.update([eval_id]); seen_in_run.update([eval_id])
                                state_store.mark_seen([eval_id]); continue
                            if score < config.MIN_RELEVANCE_SCORE:
                                stats["low_relevance_skipped"] += 1
                                seen_in_stream.update([eval_id]); seen_in_run.update([eval_id])
                                state_store.mark_seen([eval_id]); continue

                            link = DataCleaner.build_highergov_url(item)
                            committed = {"done": False}

                            def _commit(c=cands):
                                if not committed["done"]:
                                    seen_in_stream.update(c); seen_in_run.update(c)
                                    state_store.mark_seen(c, checkpoint=True)
                                    committed["done"] = True

                            if slack.post_tender(item, link, hg, on_main_posted=_commit,
                                                 relevance_reasons=reasons):
                                _commit()
                                slack_topics.update(variants)
                                collected += 1
                                posted[source] += 1
                                stats["posted"] += 1
                                if pass_label == "backfill": stats["backfill_posted"] += 1
                                logger.info("Posted [%s%s] (score %s/5): %s", source,
                                            " - backfill" if pass_label == "backfill" else "",
                                            score, DataCleaner.display_text(item.get("title"))[:60])
                                if posted[source] >= cap:
                                    capped_sources.add(source); stream_exhausted = False; break
                        except Exception as e:
                            logger.error("Item processing failed (skipping): %s", _redact_secrets(e))
                            continue
                    if stream_exhausted:
                        exhausted.add(key)
            return capped_sources

        capped1 = _run_pass({"State/Local": sl_cap, "Federal": fed_cap},
                            {"State/Local", "Federal"}, "primary", False)
        if not abort and collected < n and capped1:
            logger.info("Backfill from %s to fill %s slot(s)...", sorted(capped1), n - collected)
            _run_pass({"State/Local": n, "Federal": n}, capped1, "backfill", True)

        logger.info("Run complete. Stats: %s", stats)
        logger.info("Source split: State/Local=%s Federal=%s | API calls=%s",
                    posted["State/Local"], posted["Federal"], http_client.calls)

        if http_client.auth_failed:
            link = (SlackService._safe_slack_url(config.GITHUB_REPO_URL + "/settings/secrets/actions/HIGHERGOV_API_KEY")
                    if config.GITHUB_REPO_URL
                    else "GitHub repo -> Settings -> Secrets and variables -> Actions -> HIGHERGOV_API_KEY")
            slack._safe_message("🚨 CRITICAL: HigherGov API key EXPIRED or INVALID - collection stopped.\n"
                                "1) Get your new key from HigherGov\n2) Update it here: " + link +
                                "\n3) Re-run this workflow.", unfurl=False)
            logger.critical("Expired-key alert posted to Slack.")
    except Exception as e:
        logger.critical("Fatal run error: %s", _redact_secrets(e))
    finally:
        logger.info("Run stats at exit: %s", stats)
        if state_store: state_store.close()
        if http_client: http_client.session.close()


if __name__ == "__main__":
    main()
