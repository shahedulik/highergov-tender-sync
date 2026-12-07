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

BUILD_TAG = "v15.4-full-quota"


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
    REQUEST_TIMEOUT = _env_int("REQUEST_TIMEOUT", 20)
    SLACK_TIMEOUT = _env_int("SLACK_TIMEOUT", 120)
    FILE_TIMEOUT = _env_int("FILE_TIMEOUT", 120)
    MAX_FILE_SIZE_MB = _env_int("MAX_FILE_SIZE_MB", 50)

    # Deep pagination and supply settings
    PAGE_SIZE = _env_int("PAGE_SIZE", 100)
    MAX_PAGES_TO_FETCH = _env_int("MAX_PAGES_TO_FETCH", 40)
    MAX_GLOBAL_SLED_PAGES = _env_int("MAX_GLOBAL_SLED_PAGES", 80)
    MAX_API_CALLS = _env_int("MAX_API_CALLS", 1200)
    MAX_DOCS_PER_TENDER = _env_int("MAX_DOCS_PER_TENDER", 10)
    MAX_CONSECUTIVE_DUPLICATES = _env_int("MAX_CONSECUTIVE_DUPLICATES", 250)
    EMPTY_PAGE_LIMIT = _env_int("EMPTY_PAGE_LIMIT", 8)

    INCLUDE_EXTRA_FIELDS = _env_bool("INCLUDE_EXTRA_FIELDS", True)

    # Value bands ($10k-$100k core, $100k-$500k stretch)
    MIN_BUDGET = _env_int("MIN_BUDGET", 10000)
    MAX_BUDGET = _env_int("MAX_BUDGET", 100000)
    STRETCH_MAX = _env_int("STRETCH_MAX", 500000)

    # Weighted fit thresholds (Scope 45, Comp 35, Geo 15, Size 5 = 100)
    MIN_RELEVANCE_SCORE = _env_int("MIN_RELEVANCE_SCORE", 70)
    ALLOW_RESERVE_FILL = _env_bool("ALLOW_RESERVE_FILL", True)
    RESERVE_MIN_SCORE = _env_int("RESERVE_MIN_SCORE", 58)
    W_SCOPE, W_COMP, W_GEO, W_SIZE = 45, 35, 15, 5
    STATE_LOCAL_RATIO = 0.8
    MAX_DAYS_UNTIL_DEADLINE = _env_int("MAX_DAYS_UNTIL_DEADLINE", 60)

    # Versioned EVAL_POLICY invalidates stale v15/v15.3 false-rejection hashes automatically
    EVAL_POLICY = os.getenv("EVAL_POLICY", "").strip() or (
        f"v15.4-p{MIN_RELEVANCE_SCORE}-r{RESERVE_MIN_SCORE}-"
        f"{MIN_BUDGET}-{MAX_BUDGET}-{STRETCH_MAX}-{MAX_DAYS_UNTIL_DEADLINE}"
    )

    WOSB_TOKENS = ["wosb", "edwosb", "women-owned", "women owned", "women's small business"]

    SOFTWARE_DELIVERY = [
        "implementation", "integration", "migration", "configuration", "deployment",
        "customization", "modernization", "custom development", "software development",
        "application development", "web development", "mobile application", "mobile app",
        "software as a service", "saas", "cloud migration", "cloud hosting",
        "system integration", "api integration", "data migration", "workflow automation",
        "erp", "crm", "ecm", "cms", "lms", "ehr", "itsm", "content management",
        "case management", "permitting", "licensing", "data platform", "data warehouse",
        "business intelligence", "analytics platform", "dashboard", "document management",
        "records management", "grant management", "web portal", "portal", "gis",
        "geospatial", "asset management", "work order", "311", "chatbot",
        "artificial intelligence", "machine learning", "generative ai", "cybersecurity software",
        "software maintenance", "software support", "digital transformation", "database",
        "sharepoint", "salesforce", "servicenow", "drupal", "wordpress", "billing system",
        "scheduling system", "learning management", "electronic health",
    ]
    TITLE_DELIVERY = [
        "website", "web design", "web services", "web portal", "digital marketing",
        "artificial intelligence", "machine learning", "software", "crm", "erp", "ecm",
        "cms", "lms", "ehr", "itsm", "portal", "platform", "automation", "gis", "data",
        "system", "application", "mobile app", "saas", "cloud", "ai", "cybersecurity",
        "dashboard", "database", "analytics", "it services", "information technology",
    ]
    SYSTEM_NOUNS = [
        "erp", "crm", "ecm", "cms", "gis", "sis", "lms", "ehr", "itsm", "permitting",
        "case management", "content management", "data platform", "data warehouse",
        "portal", "grant management", "asset management", "website", "utility billing",
        "document management", "records management", "work order", "311", "chatbot",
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
    SKIP_NOTICE_TYPE_ONLY = ["forecast", "special notice", "award notice", "justification"]
    REMOTE_TERMS = [
        "remote", "virtual", "online", "telework", "off-site", "offsite",
        "cloud-based", "work from home", "anywhere in the u.s", "nationwide",
    ]

    CITY_STATE: Dict[str, str] = {}
    _NY = [
        "Jackson Heights", "Elmhurst", "Woodside", "East Elmhurst", "Corona", "Sunnyside",
        "Rego Park", "Maspeth", "Astoria", "Flushing", "Forest Hills", "Ridgewood",
        "Long Island City", "Bayside", "Jamaica", "Whitestone", "Great Neck", "Mount Vernon",
        "Mt Vernon", "New Rochelle", "Yonkers", "Mineola", "Garden City", "White Plains",
        "Poughkeepsie", "Kingston", "Albany", "Troy", "Binghamton", "Schenectady", "Utica",
        "Syracuse", "Rochester", "Buffalo", "Ithaca", "Greenpoint", "Williamsburg",
        "Bedford-Stuyvesant", "Crown Heights", "Bay Ridge", "Park Slope", "Coney Island",
        "Brooklyn Heights", "DUMBO", "Bushwick", "Upper East Side", "Midtown Manhattan",
        "Harlem", "East Village", "Upper West Side", "Greenwich Village", "SoHo",
        "Washington Heights", "Financial District", "Inwood", "Mott Haven", "South Bronx",
        "Fordham", "Riverdale", "Pelham Bay", "Throggs Neck", "Queens", "Brooklyn",
        "Manhattan", "Bronx", "Staten Island", "New York City", "New York",
    ]
    _NJ = [
        "Weehawken", "West New York", "Hoboken", "Union City", "North Bergen", "Fort Lee",
        "Jersey City", "Secaucus", "Hackensack", "Bayonne", "Kearny", "Harrison", "Belleville",
        "Passaic", "Newark", "Nutley", "Bloomfield", "Clifton", "East Orange", "Montclair",
        "Elizabeth", "Orange", "West Orange", "Paterson", "Verona", "South Orange", "Maplewood",
        "Caldwell", "Millburn", "Livingston", "Edison", "New Brunswick", "Princeton",
        "Trenton", "Camden", "Cherry Hill", "Atlantic City",
    ]
    _PA = [
        "Easton", "Bethlehem", "Allentown", "Norristown", "Chester", "Scranton", "Wilkes-Barre",
        "Reading", "Lancaster", "York", "Harrisburg", "King of Prussia", "Philadelphia",
        "Pittsburgh", "Erie", "State College",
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
                        vals.extend(str( dv) for dv in x.values())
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

        for k in ["opportunity_id", "opportunity_key", "key", "highergov_id"]:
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
    def get_exhausted_id(stream_key: str) -> str:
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

    @staticmethod
    def clean_summary(item: Dict[str, Any]) -> Optional[str]:
        title = DataCleaner.display_text(item.get("title")).lower()
        best, best_len = None, 0
        for field in [
            "ai_summary", "description_text", "description", "synopsis",
            "summary", "scope", "background", "overview",
        ]:
            raw = item.get(field)
            if raw is None or isinstance(raw, (dict, list)) or not DataCleaner.is_valid(raw):
                continue
            t = DataCleaner.display_text(raw)
            if len(t) < 40:
                continue
            lt = t.lower()
            if lt in DataCleaner.INVALID_VALUES or lt == title:
                continue
            if len(t) < 140 and any(p in lt for p in ["this is a solicitation", "see attached", "refer to attached"]):
                continue
            # Prefer clean AI summary if substantial, otherwise longest rich description
            if field == "ai_summary" and len(t) >= 80:
                return t[:1200].rsplit(" ", 1)[0] + "..." if len(t) > 1200 else t
            if len(t) > best_len:
                best_len = len(t)
                best = t[:1200].rsplit(" ", 1)[0] + "..." if len(t) > 1200 else t
        return best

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
            item.get("val_est_low")
            or item.get("estimated_value_min")
            or item.get("estimated_value_low")
            or item.get("award_amount_min")
            or item.get("budget_min")
        )
        mx = fmt(
            item.get("val_est_high")
            or item.get("estimated_value_max")
            or item.get("estimated_value_high")
            or item.get("award_amount_max")
            or item.get("budget_max")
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
    def __init__(self, timeout: int = 20, max_file_size_mb: int = 50, file_timeout: int = 120, max_calls: int = 1200):
        self.timeout = timeout
        self.file_timeout = file_timeout
        self.max_file_size_mb = max_file_size_mb
        self.max_calls = max_calls
        self.calls = 0
        self.auth_failed = False
        self.any_auth_succeeded = False
        self.failures_by_bucket: Dict[str, int] = {}
        self.session = requests.Session()
        retry = Retry(
            total=3,
            backoff_factor=2,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET", "HEAD"],
        )
        ad = HTTPAdapter(max_retries=retry)
        self.session.mount("http://", ad)
        self.session.mount("https://", ad)

    def unhealthy(self, bucket: str = "default") -> bool:
        return self.auth_failed or self.failures_by_bucket.get(bucket, 0) >= 5

    def budget_exhausted(self) -> bool:
        return self.calls >= self.max_calls

    @staticmethod
    def _is_highergov_host(url: str) -> bool:
        host = (urlparse(url).hostname or "").lower()
        return host == "highergov.com" or host.endswith(".highergov.com")

    def get_json_with_status(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        is_document_endpoint: bool = False,
        is_probe: bool = False,
        bucket: str = "default",
    ) -> Tuple[int, Any]:
        self.calls += 1
        try:
            r = self.session.get(url, params=params, timeout=self.timeout)
            status = r.status_code
            if status == 401 and self._is_highergov_host(url):
                self.auth_failed = True
                logger.critical("HigherGov auth rejected (401). Check HIGHERGOV_API_KEY.")
                return status, {}
            if status == 403 and self._is_highergov_host(url):
                if not self.any_auth_succeeded and not is_document_endpoint and not is_probe:
                    self.auth_failed = True
                    logger.critical("HigherGov auth forbidden (403). Check HIGHERGOV_API_KEY.")
                else:
                    logger.warning("HigherGov 403 on restricted resource/filter (continuing): %s", _redact_secrets(url.split("?")[0]))
                return status, {}
            if is_probe and status in (400, 404, 422):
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
                logger.error("HTTP GET failed [%s] for %s: %s", bucket, _redact_secrets(url.split("?")[0]), _redact_secrets(e))
            return 0, {}

    def get_json(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        is_document_endpoint: bool = False,
        bucket: str = "default",
    ) -> Any:
        _, data = self.get_json_with_status(
            url, params=params, is_document_endpoint=is_document_endpoint, is_probe=False, bucket=bucket
        )
        return data

    def get_bytes_safe(self, url: str, api_key: Optional[str] = None) -> Optional[bytes]:
        safe_url = _redact_secrets(url.split("?")[0])
        try:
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
    )

    def __init__(self, http_client: ResilientHttpClient, api_key: str, page_size: int = 100):
        self.http_client = http_client
        self.api_key = api_key
        self.page_size_str: Optional[str] = str(max(20, min(100, page_size)))
        self.sl_mode = "unified"   # "search_id", "naics_sled", "global_sled", or "unified"
        self.fed_mode = "unified"  # "search_id", "naics_sam", "naics_all", or "unified"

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
        if any(w in at for w in ("state", "local", "municipal", "county", "city", "school", "education")):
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
            "page_number": str(page),
            "is_active": "true",
        }
        if self.page_size_str:
            p["page_size"] = self.page_size_str
        return p

    def init_feed_mode(self, sample_naics: str) -> None:
        """Auto-probes HigherGov /api-external/opportunity/ once to configure SLED & Federal streams cleanly."""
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

        # Federal mode resolution
        sam_sig: Tuple[str, ...] = ()
        if Config.HIGHERGOV_FED_SEARCH_ID:
            p_fed = self._base_params(1)
            p_fed["search_id"] = Config.HIGHERGOV_FED_SEARCH_ID
            st_f, d_f = self.http_client.get_json_with_status(self.OPPORTUNITY_URL, p_fed, is_probe=True)
            if st_f == 200 and self._extract_results(d_f):
                self.fed_mode = "search_id"
        if self.fed_mode == "unified":
            p_sam = self._base_params(1)
            p_sam["naics_code"] = sample_naics
            p_sam["source_type"] = "sam"
            st_sam, d_sam = self.http_client.get_json_with_status(self.OPPORTUNITY_URL, p_sam, is_probe=True)
            sam_items = self._extract_results(d_sam)
            if st_sam == 200 and sam_items:
                sam_sig = self._top_sig(sam_items)
                self.fed_mode = "naics_sam"
            else:
                self.fed_mode = "naics_all"

        # State/Local mode resolution
        if Config.HIGHERGOV_SL_SEARCH_ID:
            p_sl = self._base_params(1)
            p_sl["search_id"] = Config.HIGHERGOV_SL_SEARCH_ID
            st_s, d_s = self.http_client.get_json_with_status(self.OPPORTUNITY_URL, p_sl, is_probe=True)
            if st_s == 200 and self._extract_results(d_s):
                self.sl_mode = "search_id"
                logger.info("Feed mode configured: State/Local=search_id | Federal=%s", self.fed_mode)
                return

        p_sled_naics = self._base_params(1)
        p_sled_naics["naics_code"] = sample_naics
        p_sled_naics["source_type"] = "sled"
        st_sn, d_sn = self.http_client.get_json_with_status(self.OPPORTUNITY_URL, p_sled_naics, is_probe=True)
        sn_items = self._extract_results(d_sn)
        ref_sig = sam_sig or base_sig

        if st_sn == 200 and sn_items and self._top_sig(sn_items) != ref_sig:
            self.sl_mode = "naics_sled"
        elif st_sn == 200 and not sn_items:
            # SLED notices may lack NAICS indexing; probe SLED without NAICS filter
            p_sled_all = self._base_params(1)
            p_sled_all["source_type"] = "sled"
            st_sa, d_sa = self.http_client.get_json_with_status(self.OPPORTUNITY_URL, p_sled_all, is_probe=True)
            sa_items = self._extract_results(d_sa)
            if st_sa == 200 and sa_items and self._top_sig(sa_items) != ref_sig:
                self.sl_mode = "global_sled"
            else:
                self.sl_mode = "unified"
                self.fed_mode = "unified"
        else:
            # source_type unsupported, restricted, or ignored -> single unified stream per NAICS
            self.sl_mode = "unified"
            self.fed_mode = "unified"

        logger.info(
            "Feed mode configured: State/Local=%s | Federal=%s | page_size=%s",
            self.sl_mode,
            self.fed_mode,
            self.page_size_str or "default",
        )

    def fetch_page(
        self,
        page: int,
        bucket: str,
        naics: Optional[str] = None,
        source_type: Optional[str] = None,
        search_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        if self.http_client.unhealthy(bucket) or self.http_client.budget_exhausted():
            return []
        params = self._base_params(page)
        if naics:
            params["naics_code"] = naics
        if source_type:
            params["source_type"] = source_type
        if search_id:
            params["search_id"] = search_id
        d = self.http_client.get_json(self.OPPORTUNITY_URL, params=params, bucket=bucket)
        res = self._extract_results(d)
        for it in res:
            it["_page"] = page
        return res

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
            d = self._extract_results(self.http_client.get_json(url, pr, is_document_endpoint=True, bucket="docs"))
            if d:
                return d
        oid = item.get("opportunity_id") or item.get("opportunity_key") or item.get("key") or item.get("highergov_id")
        if DataCleaner.is_valid(oid) and not isinstance(oid, (dict, list)):
            d = self._extract_results(
                self.http_client.get_json(
                    self.DOCUMENT_URL,
                    {"api_key": self.api_key, "opportunity_id": str(oid).strip()},
                    is_document_endpoint=True,
                    bucket="docs",
                )
            )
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
        title = DataCleaner.display_text(item.get("title")) or "Tender Opportunity"
        display_title = title[:300] + ("..." if len(title) > 300 else "")
        agency = cap(DataCleaner.clean_agency(item), 120)
        summary = DataCleaner.clean_summary(item)
        location = cap(DataCleaner.clean_location(item), 120)
        contact = cap(DataCleaner.clean_contact(item), 160)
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
                tail.append("Type : " + esc(cap(nt, 60)))
            if est_val:
                tail.append("Est. Value : " + esc(est_val))
            if "Set-Aside" in extras:
                tail.append("Set-Aside : " + esc(cap(extras["Set-Aside"], 60)))
            if "Category" in extras:
                tail.append("Category : " + esc(cap(extras["Category"], 80)))
        if relevance_reasons:
            tail.append("Match : " + esc(cap("; ".join(relevance_reasons[:4]), 200)))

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
        if escaped_summary:
            parts.append("Summary : " + escaped_summary)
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
        "new york": "NY", "ny": "NY",
        "new jersey": "NJ", "nj": "NJ",
        "pennsylvania": "PA", "pa": "PA",
    }
    _TARGET_FULL_RE = re.compile(r"\b(?:new york|new jersey|pennsylvania)\b", re.I)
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
    # Matches uppercase 2-letter non-target state codes in address/state position (never matching lowercase "in", "or", "Mt.")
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
            "title", "ai_summary", "description_text", "description",
            "synopsis", "summary", "scope", "background", "overview",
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
    def geo_gate(cls, item: Dict[str, Any]) -> Tuple[bool, int, Optional[str]]:
        """NY/NJ/PA geography gate. Returns (passes, points, reason)."""
        loc = DataCleaner.clean_location(item)
        text = cls._text(item)
        is_remote = any(r in text for r in Config.REMOTE_TERMS) or any(
            r in (loc or "").lower() for r in Config.REMOTE_TERMS
        )

        if not loc:
            return True, (10 if is_remote else 6), ("Remote / Location undisclosed" if is_remote else "Location undisclosed")

        cls._init_city_regex()
        norm_loc = re.sub(r"\bmt\.\s*", "mount ", loc.lower())

        # 1. Identify explicit NY / NJ / PA state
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
                    mm = cre.search(norm_loc)
                    if mm:
                        city = cls._CANONICAL_CITY.get(mm.group(0).lower(), mm.group(0).title())
                        return True, Config.W_GEO, f"Priority city: {city}"
            return True, 12, f"Target state {st}"

        # 2. Reject confirmed non-target states (without falsely matching "Remote in USA" or "Virtual or Telework")
        if cls._has_non_target_state(loc):
            return False, 0, "Out-of-target geography"

        # 3. Check unambiguous priority city when state was omitted (e.g. "New York City", "Philadelphia", "Brooklyn")
        for check_st in ("NY", "NJ", "PA"):
            cre = cls._CITY_RE.get(check_st)
            if cre:
                mm = cre.search(norm_loc)
                if mm:
                    city = cls._CANONICAL_CITY.get(mm.group(0).lower(), mm.group(0).title())
                    return True, Config.W_GEO, f"Priority city: {city}"

        return True, (10 if is_remote else 6), ("Remote / Nationwide" if is_remote else "Location undisclosed")

    @staticmethod
    def budget_band(item: Dict[str, Any]) -> Tuple[int, bool, Optional[str]]:
        f = DataCleaner._fmt_money
        mn = RelevanceScorer._parse_num(
            item.get("val_est_low")
            or item.get("estimated_value_min")
            or item.get("estimated_value_low")
            or item.get("award_amount_min")
            or item.get("budget_min")
        )
        mx = RelevanceScorer._parse_num(
            item.get("val_est_high")
            or item.get("estimated_value_max")
            or item.get("estimated_value_high")
            or item.get("award_amount_max")
            or item.get("budget_max")
        )
        single = None
        if mn is None and mx is None:
            single = RelevanceScorer._parse_num(
                item.get("estimated_value")
                or item.get("val_est")
                or item.get("award_amount")
                or item.get("value")
                or item.get("potential_value")
                or item.get("budget")
            )
        if single is None and mn is None and mx is None:
            return 2, False, None
        if single is not None:
            if Config.MIN_BUDGET <= single <= Config.MAX_BUDGET:
                return Config.W_SIZE, False, f"Value {f(single)} core band"
            if Config.MAX_BUDGET < single <= Config.STRETCH_MAX:
                return 3, False, f"Value {f(single)} stretch band"
            return 0, True, f"Value {f(single)} out of band"
        if mx is not None and mn is None:
            if mx < Config.MIN_BUDGET or mx > Config.STRETCH_MAX:
                return 0, True, "Ceiling out of band"
            return (Config.W_SIZE if mx <= Config.MAX_BUDGET else 3), False, f"Ceiling {f(mx)}"
        if mn is not None and mx is not None:
            if mn > Config.STRETCH_MAX or mx < Config.MIN_BUDGET:
                return 0, True, "Range out of band"
            if mx > Config.STRETCH_MAX and mn < Config.MIN_BUDGET:
                return 0, True, "Wide IDIQ above stretch"
            if mn <= Config.MAX_BUDGET and mx >= Config.MIN_BUDGET:
                return Config.W_SIZE, False, "Range overlaps core"
            return 3, False, "Range overlaps stretch"
        if mn is not None:
            if Config.MIN_BUDGET <= mn <= Config.MAX_BUDGET:
                return Config.W_SIZE, False, f"Floor {f(mn)} core"
            if mn <= Config.STRETCH_MAX:
                return 3, False, f"Floor {f(mn)} stretch"
            return 0, True, "Floor above stretch"
        return 2, False, None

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
    def weighted_score(item: Dict[str, Any]) -> Tuple[int, List[str], bool]:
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
        scope = 36 if mixed else Config.W_SCOPE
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
            comp = 26
            reasons.append("Core software/remote fit")
        else:
            comp = 20

        geo_ok, geo, geo_reason = RelevanceScorer.geo_gate(item)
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
    """Builds interleaved stream descriptors across State/Local and Federal pools."""
    streams: List[Dict[str, Any]] = []

    if hg.sl_mode == "unified" and hg.fed_mode == "unified":
        for naics in config.NAICS_CODES:
            streams.append({
                "stream_key": f"{config.EVAL_POLICY}:UNIFIED:{naics}",
                "bucket": "unified",
                "default_source": "Federal",
                "dynamic_source": True,
                "naics": naics,
                "source_type": None,
                "search_id": None,
                "max_pages": config.MAX_PAGES_TO_FETCH,
            })
        return streams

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
            "max_pages": config.MAX_GLOBAL_SLED_PAGES,
        })
    elif hg.sl_mode == "global_sled":
        sl_streams.append({
            "stream_key": f"{config.EVAL_POLICY}:SL:GLOBAL_SLED",
            "bucket": "sled",
            "default_source": "State/Local",
            "dynamic_source": False,
            "naics": None,
            "source_type": "sled",
            "search_id": None,
            "max_pages": config.MAX_GLOBAL_SLED_PAGES,
        })
    else:
        for naics in config.NAICS_CODES:
            sl_streams.append({
                "stream_key": f"{config.EVAL_POLICY}:SL:{naics}",
                "bucket": "sled",
                "default_source": "State/Local",
                "dynamic_source": False,
                "naics": naics,
                "source_type": "sled",
                "search_id": None,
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
            "max_pages": config.MAX_PAGES_TO_FETCH,
        })
    else:
        st_param = "sam" if hg.fed_mode == "naics_sam" else None
        for naics in config.NAICS_CODES:
            fed_streams.append({
                "stream_key": f"{config.EVAL_POLICY}:FED:{st_param or 'ALL'}:{naics}",
                "bucket": "fed",
                "default_source": "Federal",
                "dynamic_source": hg.fed_mode == "naics_all",
                "naics": naics,
                "source_type": st_param,
                "search_id": None,
                "max_pages": config.MAX_PAGES_TO_FETCH,
            })

    max_len = max(len(sl_streams), len(fed_streams))
    for idx in range(max_len):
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
        "min fit %s (reserve %s) | window %sd | policy %s",
        n, sl_cap, fed_cap, config.MIN_BUDGET, config.MAX_BUDGET, config.STRETCH_MAX,
        config.MIN_RELEVANCE_SCORE, config.RESERVE_MIN_SCORE if config.ALLOW_RESERVE_FILL else "off",
        config.MAX_DAYS_UNTIL_DEADLINE, config.EVAL_POLICY,
    )

    http_client: Optional[ResilientHttpClient] = None
    state_store: Optional[StateStore] = None
    collected = 0
    posted = {"State/Local": 0, "Federal": 0}
    stats = {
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
            config.REQUEST_TIMEOUT, config.MAX_FILE_SIZE_MB, config.FILE_TIMEOUT, config.MAX_API_CALLS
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
            logger.warning("State DB EMPTY. If not first run, ensure seen_ids.db is cached/persisted.")
        slack_topics = slack.recent_topic_set()
        logger.info("Channel memory loaded: %s recent topics.", len(slack_topics))

        hg.init_feed_mode(config.NAICS_CODES[0])
        if http_client.auth_failed:
            abort = True

        streams = _build_stream_plan(config, hg) if not abort else []
        seen_in_run: Set[str] = set()
        queued_in_run: Set[str] = set()
        page1_checked_in_run: Set[str] = set()
        exhausted_streams: Set[str] = set()

        # In-memory buffers:
        # 1) capped_overflow holds >=70-score items whose source already hit its primary cap
        # 2) reserve_pool holds 58..69-score items that passed 100% of hard gates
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
            # Prefer State/Local first when tied or filling target mix, then highest fit score
            queue.sort(key=lambda x: (1 if x[1] == "State/Local" else 0, x[0]), reverse=True)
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

        def _run_stream_pass(source_caps: Dict[str, int], pass_label: str) -> None:
            nonlocal collected, abort
            for st in streams:
                if abort or collected >= n:
                    break
                skey = st["stream_key"]
                bucket = st["bucket"]
                if skey in exhausted_streams:
                    continue
                if not st["dynamic_source"]:
                    fixed_src = st["default_source"]
                    if posted[fixed_src] >= source_caps[fixed_src]:
                        continue
                if http_client.unhealthy(bucket):
                    logger.warning("Skipping unhealthy bucket [%s] for %s", bucket, skey)
                    continue
                if http_client.budget_exhausted():
                    logger.critical("Stopping: API call budget (%s) exhausted.", config.MAX_API_CALLS)
                    abort = True
                    break

                exh_id = DataCleaner.get_exhausted_id(skey)
                already_eof_today = state_store.is_seen_any([exh_id])
                saved_cursor = state_store.get_cursor(skey)
                max_p = st["max_pages"]

                page_plan: List[int] = []
                if skey not in page1_checked_in_run:
                    page_plan.append(1)
                if not already_eof_today:
                    start_deep = max(2, saved_cursor)
                    for p in range(start_deep, max_p + 1):
                        if p not in page_plan:
                            page_plan.append(p)

                if not page_plan:
                    exhausted_streams.add(skey)
                    continue

                empty_fresh_streak = 0
                consec_db_dup = 0

                for page in page_plan:
                    if abort or collected >= n:
                        break
                    if not st["dynamic_source"] and posted[st["default_source"]] >= source_caps[st["default_source"]]:
                        break
                    if http_client.unhealthy(bucket) or http_client.budget_exhausted():
                        if http_client.budget_exhausted():
                            abort = True
                        break

                    items = hg.fetch_page(
                        page=page,
                        bucket=bucket,
                        naics=st["naics"],
                        source_type=st["source_type"],
                        search_id=st["search_id"],
                    )
                    if page == 1:
                        page1_checked_in_run.add(skey)

                    if not items:
                        if not http_client.unhealthy(bucket):
                            # Reached genuine end of HigherGov pages for this stream
                            state_store.set_cursor(skey, 2)
                            state_store.mark_seen([exh_id])
                            exhausted_streams.add(skey)
                        break

                    is_deep_segment = (page >= 2) or (saved_cursor <= 2 and not already_eof_today)
                    page_fresh = 0
                    broke_mid_page = False

                    for item in items:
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

                            # Skip items already processed or buffered earlier in THIS run without dup penalty
                            if any(c in seen_in_run for c in cands) or any(c in queued_in_run for c in cands):
                                continue

                            # Check permanent DB records (posted tenders / Slack duplicates)
                            if state_store.is_seen_any(cands):
                                stats["duplicate_skipped"] += 1
                                seen_in_run.update(cands)
                                if is_deep_segment and page != saved_cursor:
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

                            if eval_id in seen_in_run or window_id in seen_in_run or state_store.is_seen_any([eval_id, window_id]):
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

                            geo_ok, _, _ = RelevanceScorer.geo_gate(item)
                            if not geo_ok:
                                stats["geo_rejected"] += 1
                                seen_in_run.add(eval_id)
                                state_store.mark_seen([eval_id])
                                continue

                            score, reasons, hard = RelevanceScorer.weighted_score(item)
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
                                # Hold in overflow buffer for instant backfill if the other pool falls short
                                queued_in_run.update(cands)
                                capped_overflow.append((score, item_source, item, reasons, cands, variants))
                                continue

                            _deliver_candidate(item, item_source, score, reasons, cands, variants, pass_label)
                        except Exception as e:
                            logger.error("Item processing failed (skipping): %s", _redact_secrets(e))
                            continue

                    if is_deep_segment:
                        if broke_mid_page:
                            # Keep cursor on current partially consumed page for next pass/run
                            state_store.set_cursor(skey, max(2, page))
                            if consec_db_dup >= config.MAX_CONSECUTIVE_DUPLICATES:
                                break
                        else:
                            # Completed entire page cleanly -> advance cursor
                            if page >= max_p:
                                state_store.set_cursor(skey, 2)
                                state_store.mark_seen([exh_id])
                                exhausted_streams.add(skey)
                            else:
                                state_store.set_cursor(skey, max(2, page + 1))

                            if page >= 2:
                                if page_fresh == 0:
                                    empty_fresh_streak += 1
                                    if empty_fresh_streak >= config.EMPTY_PAGE_LIMIT:
                                        break
                                else:
                                    empty_fresh_streak = 0

        # Pass 1: Primary target split (16 State/Local + 4 Federal)
        if not abort:
            _run_stream_pass({"State/Local": sl_cap, "Federal": fed_cap}, "primary")

        # Pass 2: Backfill open slots up to 20 from overflow buffer + deeper pagination on any active source
        if not abort and collected < n:
            logger.info("Backfill pass to fill %s remaining slot(s)...", n - collected)
            full_caps = {"State/Local": n, "Federal": n}
            _drain_queue(capped_overflow, full_caps, "backfill")
            if collected < n:
                _run_stream_pass(full_caps, "backfill")
                _drain_queue(capped_overflow, full_caps, "backfill")

        # Pass 3: Reserve top-up (hard-gate-passing tenders scoring RESERVE_MIN_SCORE..MIN_RELEVANCE_SCORE-1)
        if not abort and collected < n and config.ALLOW_RESERVE_FILL and reserve_pool:
            logger.info(
                "Reserve fill pass (%s hard-gate candidates >= %s pts) for %s remaining slot(s)...",
                len(reserve_pool),
                config.RESERVE_MIN_SCORE,
                n - collected,
            )
            _drain_queue(reserve_pool, {"State/Local": n, "Federal": n}, "reserve")

        logger.info("Run complete. Stats: %s", stats)
        logger.info(
            "Source split: State/Local=%s Federal=%s (Total=%s/%s) | API calls=%s",
            posted["State/Local"],
            posted["Federal"],
            collected,
            n,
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
