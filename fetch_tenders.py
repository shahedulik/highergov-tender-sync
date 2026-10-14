"""
HigherGov Tender to Slack Notifier (v10.8 - Audited & Corrected)
Profile targeting + hard budget filter + all v10.6 safeguards restored.
Author: Shahedul Islam
"""

import os
import re
import time
import json
import ast
import html
import logging
import sqlite3
import hashlib
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any, Generator, Callable, Set, Tuple
from urllib.parse import quote_plus

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

BUILD_TAG = "v10.8"

# ==============================================================================
# 1. CONFIGURATION + BUSINESS PROFILE
# ==============================================================================
def _env_int(name: str, default: int) -> int:
    try: return int(str(os.getenv(name, "")).strip() or default)
    except (TypeError, ValueError): return default

def _env_bool(name: str, default: bool = True) -> bool:
    return str(os.getenv(name, "")).strip().lower() in ("true", "1", "yes") if os.getenv(name) is not None else default

class Config:
    HIGHERGOV_API_KEY: str = os.getenv("HIGHERGOV_API_KEY", "").strip()
    SLACK_BOT_TOKEN: str = os.getenv("SLACK_BOT_TOKEN", "").strip()
    SLACK_CHANNEL_ID: str = os.getenv("SLACK_CHANNEL_ID", "").strip()
    SENDER_NAME: str = os.getenv("SENDER_NAME", "Shahedul Islam")

    MAX_TENDERS_PER_RUN: int = _env_int("MAX_TENDERS_PER_RUN", 10)
    NAICS_CODES: List[str] = [c.strip() for c in os.getenv("NAICS_CODES", "541511,541512,541519,423430,518210,541430,541810,512191,711510,541611,561110,561499,611430,611710,813410,722310,424410,423990,424990,523930,541513,541612,541613,541614,541618,611110,611210,611310,621111,621112,622110,622310,623110,623210,623310,623990,624110,624120,624190,624210,624221,624229,624310").split(",") if c.strip()]

    STATE_DB_PATH: str = os.getenv("STATE_DB_PATH", "seen_ids.db")
    REQUEST_TIMEOUT: int = _env_int("REQUEST_TIMEOUT", 15)
    MAX_FILE_SIZE_MB: int = _env_int("MAX_FILE_SIZE_MB", 50)
    MAX_PAGES_TO_FETCH: int = _env_int("MAX_PAGES_TO_FETCH", 5)
    MAX_DOCS_PER_TENDER: int = _env_int("MAX_DOCS_PER_TENDER", 10)
    INCLUDE_EXTRA_FIELDS: bool = _env_bool("INCLUDE_EXTRA_FIELDS", True)

    MIN_BUDGET: int = 50000
    MAX_BUDGET: int = 800000
    MIN_RELEVANCE_SCORE: int = 2
    PRIORITY_CITIES: List[str] = [
        "Jackson Heights", "Elmhurst", "Woodside", "East Elmhurst", "Corona",
        "Sunnyside", "Rego Park", "Maspeth", "Astoria", "Flushing",
        "Forest Hills", "Ridgewood", "Long Island City", "Bayside", "Jamaica",
        "Greenpoint", "Williamsburg", "Bedford-Stuyvesant", "Crown Heights",
        "Bay Ridge", "Park Slope", "Coney Island", "Brooklyn Heights", "DUMBO", "Bushwick",
        "Upper East Side", "Midtown Manhattan", "Harlem", "East Village",
        "Upper West Side", "Greenwich Village", "SoHo", "Washington Heights",
        "Financial District", "Inwood",
        "Mott Haven", "South Bronx", "Fordham", "Riverdale", "Pelham Bay", "Throggs Neck",
        "Weehawken", "West New York", "Hoboken", "Union City", "North Bergen",
        "Fort Lee", "Jersey City", "Secaucus", "Hackensack", "Bayonne",
        "Kearny", "Harrison", "Belleville", "Passaic", "Newark", "Nutley",
        "Bloomfield", "Clifton", "East Orange", "Montclair", "Elizabeth",
        "Orange", "West Orange", "Paterson", "Verona", "South Orange",
        "Maplewood", "Caldwell", "Millburn", "Livingston", "Edison",
        "New Brunswick", "Trenton", "Camden", "Atlantic City",
        "Whitestone", "Great Neck", "Mount Vernon", "New Rochelle", "Yonkers",
        "Mineola", "Garden City", "White Plains", "Poughkeepsie", "Kingston",
        "Albany", "Troy", "Binghamton", "Schenectady", "Utica", "Syracuse",
        "Easton", "Bethlehem", "Allentown", "Norristown", "Chester", "Scranton",
        "Wilkes-Barre", "Reading", "Lancaster", "York", "Harrisburg", "Philadelphia"
    ]
    PRIORITY_AGENCIES: List[str] = [
        "State", "Federal", "Education", "School", "University", "College",
        "Health", "Hospital", "Medical", "Department of Health", "DOH",
        "Board of Education", "Public Schools", "Community College"
    ]

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-8s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
logger = logging.getLogger(__name__)

# ==============================================================================
# 2. RELEVANCE SCORING (v10.8: hard budget reject + NYC fix)
# ==============================================================================
class RelevanceScorer:
    @staticmethod
    def _parse_num(v: Any) -> Optional[float]:
        if v is None or isinstance(v, bool): return None
        if isinstance(v, (int, float)): return float(v) if v > 0 else None
        try:
            s = str(v).replace("$", "").replace(",", "").strip()
            m = re.match(r'^([\d\.]+)\s*(?:-|–|:|to)\s*([\d\.]+)$', s, re.I)
            if m:
                a, b = float(m.group(1)), float(m.group(2))
                return (a + b) / 2 if (a > 0 and b > 0) else None
            f = float(s)
            return f if f > 0 else None
        except (ValueError, TypeError):
            return None

    @staticmethod
    def budget_match(item: Dict[str, Any]) -> Tuple[bool, Optional[float]]:
        mn = RelevanceScorer._parse_num(item.get("estimated_value_min") or item.get("award_amount_min") or item.get("budget_min"))
        mx = RelevanceScorer._parse_num(item.get("estimated_value_max") or item.get("award_amount_max") or item.get("budget_max"))
        if mn is not None and mx is not None:
            return (mx >= Config.MIN_BUDGET and mn <= Config.MAX_BUDGET), (mn + mx) / 2
        val = RelevanceScorer._parse_num(item.get("estimated_value") or item.get("award_amount") or item.get("value") or item.get("potential_value") or item.get("budget"))
        if val is not None:
            return (Config.MIN_BUDGET <= val <= Config.MAX_BUDGET), val
        return False, None

    @staticmethod
    def calculate_score(item: Dict[str, Any]) -> Tuple[int, List[str], bool]:
        score = 0
        reasons = []

        in_range, budget_val = RelevanceScorer.budget_match(item)
        hard_reject = False
        if budget_val is not None:
            if in_range:
                score += 2
                reasons.append(f"Budget ${budget_val:,.0f} in range")
            else:
                hard_reject = True  # Disclosed budget outside $50K-$800K = never collect
                reasons.append(f"Budget ${budget_val:,.0f} out of range")

        location = DataCleaner.clean_location(item) or ""
        agency = DataCleaner.clean_agency(item) or ""
        title = DataCleaner.display_text(item.get("title")) or ""
        geo_text = f"{location} {agency} {title}".lower()

        city_matched = False
        for city in Config.PRIORITY_CITIES:
            if re.search(rf'\b{re.escape(city.lower())}\b', geo_text):
                score += 2
                reasons.append(f"Priority: {city}")
                city_matched = True
                break
        if not city_matched and re.search(r'\b(ny|nyc|nj|pa|new york|new jersey|pennsylvania)\b', geo_text):
            score += 1
            reasons.append("NY/NJ/PA region")

        if agency:
            agency_lower = agency.lower()
            for pa in Config.PRIORITY_AGENCIES:
                if pa.lower() in agency_lower:
                    score += 1
                    reasons.append(pa)
                    break

        return score, reasons, hard_reject

# ==============================================================================
# 3. STATE MANAGEMENT (v10.6 restored)
# ==============================================================================
class StateStore:
    def __init__(self, db_path: str):
        self.db_path = db_path
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        try:
            self._connect_and_init()
            self.count()
        except sqlite3.DatabaseError:
            logger.warning("State DB corrupted; quarantining and rebuilding.")
            try: self.conn.close()
            except Exception: pass
            try: os.replace(self.db_path, f"{self.db_path}.corrupt-{int(time.time())}")
            except OSError: pass
            self._connect_and_init()

    def _connect_and_init(self):
        self.conn = sqlite3.connect(self.db_path, timeout=10.0)
        try:
            self.conn.execute("PRAGMA journal_mode=WAL;")
            self.conn.execute("PRAGMA synchronous=NORMAL;")
        except sqlite3.DatabaseError:
            logger.warning("WAL mode unavailable; using default journal mode.")
        self.conn.execute("PRAGMA busy_timeout=5000;")
        self.conn.execute("CREATE TABLE IF NOT EXISTS seen_ids (id TEXT PRIMARY KEY)")
        self.conn.commit()

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM seen_ids").fetchone()[0]

    def is_seen_any(self, ids: List[str]) -> bool:
        if not ids: return False
        placeholders = ",".join("?" * len(ids))
        try:
            return self.conn.execute(f"SELECT 1 FROM seen_ids WHERE id IN ({placeholders}) LIMIT 1", ids).fetchone() is not None
        except sqlite3.DatabaseError:
            logger.critical("State DB read failed; rebuilding and failing open.")
            self._rebuild()
            return False

    def mark_seen(self, ids: List[str]):
        if not ids: return
        try:
            self._insert(ids)
        except sqlite3.DatabaseError:
            logger.critical("State DB write failed; rebuilding and retrying once.")
            self._rebuild()
            self._insert(ids)

    def _insert(self, ids: List[str]):
        self.conn.executemany("INSERT OR IGNORE INTO seen_ids (id) VALUES (?)", [(i,) for i in ids])
        self.conn.commit()
        try: self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        except sqlite3.DatabaseError: pass

    def _rebuild(self):
        try: self.conn.close()
        except Exception: pass
        try: os.replace(self.db_path, f"{self.db_path}.corrupt-{int(time.time())}")
        except OSError: pass
        self._connect_and_init()

    def close(self):
        try:
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            self.conn.close()
        except Exception: pass

# ==============================================================================
# 4. DATA CLEANING (v10.6 formulas restored + v10.7 range display kept)
# ==============================================================================
class DataCleaner:
    INVALID_VALUES = {"none", "n/a", "null", "", "not provided", "not disclosed", "not specified", "unknown", "solicitation", "rfp", "ifb", "rfq", "notice", "tbd", "tba", "to be determined", "to be announced"}
    DATE_FORMATS = ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%m/%d/%Y", "%m/%d/%Y %H:%M", "%d-%b-%Y")
    BASE_URL = "https://www.highergov.com/contract-opportunity/"

    @staticmethod
    def is_valid(value: Any) -> bool:
        if value is None or isinstance(value, bool): return False
        val_str = str(value).strip().lower()
        if val_str.startswith("{") and "}" in val_str: return False
        if val_str.startswith("[") and "]" in val_str: return False
        if val_str in DataCleaner.INVALID_VALUES: return False
        if len(val_str.split()) == 1 and val_str in ["solicitation", "rfp", "ifb", "rfq", "notice", "contract", "award"]: return False
        return True

    @staticmethod
    def display_text(s: Any) -> str:
        clean = re.sub(r'<[^>]+>', '', str(s or ''))
        return re.sub(r'\s+', ' ', html.unescape(clean)).strip()

    @staticmethod
    def normalize_text(s: Any) -> str:
        return re.sub(r'[^a-z0-9]+', '', html.unescape(str(s or '')).lower())

    @staticmethod
    def topic_variants(item: Dict[str, Any]) -> List[str]:
        title = DataCleaner.display_text(item.get("title"))
        agency = DataCleaner.clean_agency(item)
        variants = []
        if title:
            nt = DataCleaner.normalize_text(title)
            if len(nt) >= 30: variants.append(nt[:160])
            if agency:
                comb = DataCleaner.normalize_text(f"{agency} — {title}")
                if len(comb) >= 30: variants.append(comb[:160])
        return variants

    @staticmethod
    def get_candidate_ids(item: Dict[str, Any]) -> List[str]:
        candidates: List[str] = []
        seen_set = set()
        def add(cid: str):
            if cid and cid not in seen_set:
                seen_set.add(cid); candidates.append(cid)

        for key in ["opportunity_id", "key", "solicitation_number", "highergov_id", "notice_id"]:
            val = item.get(key)
            if DataCleaner.is_valid(val):
                raw = str(val).strip()
                add(raw); add(raw.lower()); add(f"id:{raw}"); add(f"id:{raw.lower()}")

        url = DataCleaner.build_highergov_url(item)
        title = DataCleaner.display_text(item.get("title"))
        if url != DataCleaner.BASE_URL:
            add(f"url:{hashlib.md5(url.encode('utf-8')).hexdigest()}")
            add(hashlib.md5(f"{url}|{title}".encode('utf-8')).hexdigest())

        norm_title = DataCleaner.normalize_text(title)
        if title:
            # EXACT v10.5/v10.6 formula - do not change or old DB hashes break
            fp_src = "|".join([
                norm_title,
                DataCleaner.normalize_text(DataCleaner.clean_agency(item)),
                DataCleaner.normalize_text(item.get("solicitation_number")),
                str(item.get("response_deadline") or item.get("due_date") or item.get("deadline_date") or "")[:10],
            ])
            add(f"fp:{hashlib.md5(fp_src.encode('utf-8')).hexdigest()}")
        if len(norm_title) >= 30:
            add(f"tfp:{hashlib.md5(norm_title.encode('utf-8')).hexdigest()}")
            agency_norm = DataCleaner.normalize_text(DataCleaner.clean_agency(item))
            if agency_norm:
                add(f"afp:{hashlib.md5((norm_title + agency_norm).encode('utf-8')).hexdigest()}")
        return candidates

    @staticmethod
    def _from_epoch(value: float) -> Optional[datetime]:
        try:
            ts = value / 1000.0 if value > 1e11 else value
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None

    @staticmethod
    def parse_date(raw: Any) -> Optional[datetime]:
        if raw is None: return None
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return DataCleaner._from_epoch(float(raw))
        s = str(raw).strip()
        if not s: return None
        if s.isdigit() and len(s) in (10, 13): return DataCleaner._from_epoch(float(s))
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError: pass
        for fmt in DataCleaner.DATE_FORMATS:
            try: return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
            except ValueError: continue
        return None

    @staticmethod
    def is_expired(item: Dict[str, Any]) -> bool:
        dt = DataCleaner.parse_date(item.get("response_deadline") or item.get("due_date") or item.get("deadline_date") or item.get("close_date"))
        return dt < datetime.now(timezone.utc) if dt else False

    @staticmethod
    def slugify(text: str) -> str:
        return re.sub(r'[-\s]+', '-', re.sub(r'[^\w\s-]', '', str(text)).strip().lower())

    @staticmethod
    def build_highergov_url(item: Dict[str, Any]) -> str:
        for field in ["ui_url", "url", "link", "highergov_url", "path", "opportunity_path"]:
            val = item.get(field)
            if DataCleaner.is_valid(val):
                val = str(val).strip()
                if val.startswith("http"): return val
                if val.startswith("/"): return f"https://www.highergov.com{val}"
                return f"https://www.highergov.com/{val}"
        key = item.get("key") or item.get("opportunity_key") or item.get("highergov_id") or item.get("opportunity_id") or item.get("solicitation_number") or item.get("id")
        title = item.get("title") or ""
        if DataCleaner.is_valid(key):
            key_str = str(key).strip().lower()
            if title:
                title_slug = DataCleaner.slugify(title)[:60].strip("-")
                if title_slug: return f"https://www.highergov.com/contract-opportunity/{title_slug}-{key_str}/"
            return f"https://www.highergov.com/contract-opportunity/{key_str}/"
        sol_num = item.get("solicitation_number")
        if DataCleaner.is_valid(sol_num):
            return f"https://www.highergov.com/contract-opportunity/?search={quote_plus(str(sol_num))}"
        return f"https://www.highergov.com/contract-opportunity/?search={quote_plus(str(title))}" if title else DataCleaner.BASE_URL

    @staticmethod
    def clean_agency(item: Dict[str, Any]) -> Optional[str]:
        agency = item.get("agency_name") or item.get("agency") or item.get("department") or item.get("posted_agency") or item.get("buyer_name")
        if isinstance(agency, dict): agency = agency.get("name") or agency.get("agency_name")
        if not DataCleaner.is_valid(agency): return None
        return DataCleaner.display_text(agency) or None

    @staticmethod
    def clean_location(item: Dict[str, Any]) -> Optional[str]:
        loc = item.get("place_of_performance") or item.get("pop_location") or item.get("location")
        if isinstance(loc, list) and loc and isinstance(loc[0], dict): loc = loc[0]
        if isinstance(loc, dict):
            parts = [loc.get("city"), loc.get("state"), loc.get("country")]
            valid = [DataCleaner.display_text(p) for p in parts if DataCleaner.is_valid(p)]
            if valid: return ", ".join(valid)
        elif DataCleaner.is_valid(loc): return DataCleaner.display_text(loc)
        parts = [item.get("city") or item.get("pop_city"), item.get("state") or item.get("pop_state")]
        valid = [DataCleaner.display_text(p) for p in parts if DataCleaner.is_valid(p)]
        return ", ".join(valid) if valid else None

    @staticmethod
    def clean_contact(item: Dict[str, Any]) -> Optional[str]:
        email_pattern = re.compile(r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}')
        phone_pattern = re.compile(r'(?:\+?\d{1,3}[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}')
        name, title, email, phone = None, None, None, None

        for k in ["primary_contact_name", "contact_name", "point_of_contact_name"]:
            val = item.get(k)
            if DataCleaner.is_valid(val) and not str(val).strip().startswith("{"):
                name = DataCleaner.display_text(val); break
        for k in ["primary_contact_title", "contact_title"]:
            val = item.get(k)
            if DataCleaner.is_valid(val) and not str(val).strip().startswith("{"):
                title = DataCleaner.display_text(val); break

        stack = [(item, 0)]
        while stack:
            obj, depth = stack.pop()
            if depth > 3: continue
            if isinstance(obj, dict):
                for v in obj.values():
                    if isinstance(v, str):
                        if not email:
                            m = email_pattern.search(v)
                            if m: email = m.group(0)
                        if not phone:
                            m = phone_pattern.search(v)
                            if m: phone = m.group(0)
                    elif isinstance(v, (dict, list)): stack.append((v, depth + 1))
            elif isinstance(obj, list):
                for v in obj:
                    if isinstance(v, (dict, list)): stack.append((v, depth + 1))

        if not name:
            contact_obj = item.get("primary_contact") or item.get("contact") or item.get("contacts")
            if isinstance(contact_obj, str) and "{" in contact_obj:
                try: contact_obj = ast.literal_eval(contact_obj)
                except Exception:
                    try: contact_obj = json.loads(contact_obj.replace("'", '"'))
                    except Exception: contact_obj = None
            if isinstance(contact_obj, list) and contact_obj and isinstance(contact_obj[0], dict): contact_obj = contact_obj[0]
            if isinstance(contact_obj, dict):
                first = str(contact_obj.get("contact_first_name") or "").strip()
                last = str(contact_obj.get("contact_last_name") or "").strip()
                d_name = contact_obj.get("contact_name") or f"{first} {last}".strip()
                if not name and DataCleaner.is_valid(d_name) and not str(d_name).startswith("{"): name = DataCleaner.display_text(d_name)
                d_title = contact_obj.get("contact_title")
                if not title and DataCleaner.is_valid(d_title) and not str(d_title).startswith("{"): title = DataCleaner.display_text(d_title)

        identity_parts = []
        if name and len(name) < 100: identity_parts.append(name)
        if title and len(title) < 100: identity_parts.append(title)
        identity = " - ".join(identity_parts) if identity_parts else ""
        methods = [m for m in [email, phone] if m]
        if identity and methods: return f"{identity} ({', '.join(methods)})"
        if identity: return identity
        if methods: return ", ".join(methods)
        return None

    @staticmethod
    def clean_due_date(item: Dict[str, Any]) -> Optional[str]:
        raw = item.get("response_deadline") or item.get("due_date") or item.get("deadline_date") or item.get("close_date")
        if not DataCleaner.is_valid(raw): return None
        dt = DataCleaner.parse_date(raw)
        if dt: return dt.strftime("%d-%b-%Y")
        return str(raw)[:10]

    @staticmethod
    def clean_summary(item: Dict[str, Any]) -> Optional[str]:
        candidates = [item.get("description"), item.get("synopsis"), item.get("summary"), item.get("scope")]
        title = DataCleaner.display_text(item.get("title")).lower()
        for raw in candidates:
            if not DataCleaner.is_valid(raw): continue
            clean_text = DataCleaner.display_text(raw)
            if len(clean_text) < 20: continue
            lower_text = clean_text.lower()
            if lower_text in DataCleaner.INVALID_VALUES or lower_text == title: continue
            if any(p in lower_text for p in ["this is a solicitation", "see attached", "refer to attached"]): continue
            return clean_text[:600].rsplit(' ', 1)[0] + "..." if len(clean_text) > 600 else clean_text
        return None

    @staticmethod
    def clean_solicitation_id(item: Dict[str, Any]) -> Optional[str]:
        sol = item.get("solicitation_number") or item.get("solicitation_id") or item.get("notice_id")
        return str(sol).strip() if DataCleaner.is_valid(sol) else None

    @staticmethod
    def _fmt_money(num: float) -> str:
        return f"${num:,.0f}" if float(num).is_integer() else f"${num:,.2f}"

    @staticmethod
    def clean_est_value(item: Dict[str, Any]) -> Optional[str]:
        def fmt(v):
            f = RelevanceScorer._parse_num(v)
            return DataCleaner._fmt_money(f) if f is not None else None
        mn = fmt(item.get("estimated_value_min") or item.get("award_amount_min") or item.get("budget_min"))
        mx = fmt(item.get("estimated_value_max") or item.get("award_amount_max") or item.get("budget_max"))
        if mn and mx: return f"{mn} - {mx}"
        if mn: return f"{mn}+"
        if mx: return f"Up to {mx}"
        val = item.get("estimated_value") or item.get("award_amount") or item.get("value") or item.get("potential_value") or item.get("budget")
        if not DataCleaner.is_valid(val): return None
        s = str(val).strip()
        m = re.match(r'^\$?([\d,\.]+)\s*(?:-|–|:|to)\s*\$?([\d,\.]+)$', s, re.I)
        if m:
            a = fmt(m.group(1)); b = fmt(m.group(2))
            if a and b: return f"{a} - {b}"
        num = RelevanceScorer._parse_num(s)
        if num is not None: return DataCleaner._fmt_money(num)
        return s if len(s) < 60 else None

    @staticmethod
    def get_enrichment_data(item: Dict[str, Any]) -> Dict[str, str]:
        extras = {}
        set_aside = item.get("set_aside") or item.get("type_of_set_aside")
        if DataCleaner.is_valid(set_aside) and str(set_aside).lower() != "unrestricted":
            extras["Set-Aside"] = DataCleaner.display_text(set_aside)
        category = item.get("naics_title") or item.get("naics_description") or item.get("category")
        if DataCleaner.is_valid(category): extras["Category"] = DataCleaner.display_text(category)
        return extras

# ==============================================================================
# 5. HTTP CLIENT + API + SLACK (v10.6 restored)
# ==============================================================================
class ResilientHttpClient:
    def __init__(self, timeout: int = 15, max_file_size_mb: int = 50):
        self.timeout = timeout
        self.max_file_size_mb = max_file_size_mb
        self.auth_failed = False
        self.consecutive_failures = 0
        self.session = self._create_session()

    def _create_session(self) -> requests.Session:
        session = requests.Session()
        retry = Retry(total=3, backoff_factor=2, status_forcelist=[429, 500, 502, 503, 504])
        adapter = HTTPAdapter(max_retries=retry)
        session.mount('http://', adapter); session.mount('https://', adapter)
        return session

    def unhealthy(self) -> bool:
        return self.auth_failed or self.consecutive_failures >= 5

    def get_json(self, url: str, params: Dict[str, Any] = None) -> Dict[str, Any]:
        try:
            response = self.session.get(url, params=params, timeout=self.timeout)
            if response.status_code in (401, 403):
                self.auth_failed = True
                logger.critical(f"HigherGov auth rejected ({response.status_code}). Check HIGHERGOV_API_KEY.")
                return {}
            response.raise_for_status()
            data = response.json()
            self.consecutive_failures = 0
            return data if isinstance(data, dict) else {}
        except (requests.exceptions.RequestException, ValueError) as e:
            self.consecutive_failures += 1
            logger.error(f"HTTP GET failed for {url}: {e}")
            return {}

    def get_bytes_safe(self, url: str, api_key: str = None) -> Optional[bytes]:
        try:
            params = {"api_key": api_key} if api_key and "highergov.com" in url else None
            max_bytes = self.max_file_size_mb * 1024 * 1024
            with self.session.get(url, params=params, stream=True, timeout=30) as response:
                response.raise_for_status()
                cl = response.headers.get('content-length')
                if cl and cl.isdigit() and int(cl) > max_bytes:
                    logger.warning(f"File too large by header, skipping: {url}")
                    return None
                chunks, total = [], 0
                for chunk in response.iter_content(chunk_size=65536):
                    if not chunk: continue
                    total += len(chunk)
                    if total > max_bytes:
                        logger.warning(f"File exceeded cap mid-stream, aborting: {url}")
                        return None
                    chunks.append(chunk)
                return b"".join(chunks) if chunks else None
        except (requests.exceptions.RequestException, ValueError) as e:
            logger.warning(f"File download failed for {url}: {e}")
            return None

class HigherGovClient:
    FEDERAL_URL = "https://www.highergov.com/api-external/opportunity/"
    STATE_LOCAL_URL = "https://www.highergov.com/api-external/sl-contract/"

    def __init__(self, http_client: ResilientHttpClient, api_key: str):
        self.http_client = http_client
        self.api_key = api_key

    @staticmethod
    def _extract_results(data: Dict[str, Any]) -> List[Dict[str, Any]]:
        for key in ("results", "data", "items", "opportunities"):
            val = data.get(key)
            if isinstance(val, list): return val
        return []

    def stream_opportunities(self, naics_code: str, endpoint_url: str, max_pages: int) -> Generator[Dict[str, Any], None, None]:
        page = 1
        while page <= max_pages and not self.http_client.unhealthy():
            params = {"api_key": self.api_key, "naics_code": naics_code, "page_number": str(page), "is_active": "true"}
            results = self._extract_results(self.http_client.get_json(endpoint_url, params))
            if not results: break
            for item in results:
                if isinstance(item, dict): yield item
            page += 1

    def fetch_documents(self, item: Dict[str, Any]) -> List[Dict[str, Any]]:
        opp_id = item.get("opportunity_id") or item.get("key") or item.get("solicitation_number")
        if opp_id:
            docs = self._extract_results(self.http_client.get_json("https://www.highergov.com/api-external/document/", params={"api_key": self.api_key, "opportunity_id": opp_id}))
            if docs: return docs
        doc_path = item.get("document_path")
        if isinstance(doc_path, str) and doc_path.strip():
            doc_path = doc_path.strip()
            if doc_path.startswith("http"): url, params = doc_path, {"api_key": self.api_key}
            elif doc_path.startswith("/"): url, params = f"https://www.highergov.com{doc_path}", {"api_key": self.api_key}
            else: url, params = "https://www.highergov.com/api-external/document/", {"api_key": self.api_key, "document_path": doc_path}
            docs = self._extract_results(self.http_client.get_json(url, params))
            if docs: return docs
        for key in ["documents", "attachments", "files"]:
            if isinstance(item.get(key), list) and item[key]: return item[key]
        return []

class SlackService:
    def __init__(self, token, channel_id, sender_name, http_client, api_key, max_docs, include_extras):
        self.client = WebClient(token=token)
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
            try:
                kwargs = {"channel": self.channel_id, "limit": 200}
                if cursor: kwargs["cursor"] = cursor
                res = self.client.conversations_history(**kwargs)
                for msg in res.get("messages", []):
                    m = re.match(r'Topic\s*:\s*(.+?)(?:\s*\||$)', msg.get("text") or "")
                    if m:
                        norm = DataCleaner.normalize_text(m.group(1))
                        if len(norm) >= 30: topics.add(norm[:160])
                cursor = (res.get("response_metadata") or {}).get("next_cursor")
                if not cursor: break
            except SlackApiError as e:
                logger.warning(f"Channel history unavailable (add 'channels:history' scope): {e}")
                break
            except Exception as e:
                logger.warning(f"Channel history read failed: {e}")
                break
        return topics

    def _call_with_retry(self, func: Callable, **kwargs):
        for attempt in range(3):
            try:
                return func(**kwargs)
            except SlackApiError as e:
                status = getattr(e.response, "status_code", None)
                if attempt < 2 and status == 429:
                    headers = getattr(e.response, "headers", None) or {}
                    try: wait = int(headers.get("retry-after", 3) or 3)
                    except (TypeError, ValueError): wait = 3
                    logger.warning(f"Slack rate limited; waiting {wait}s.")
                    time.sleep(min(wait, 30) + 1)
                    continue
                if attempt < 2 and status in (500, 502, 503, 504):
                    time.sleep(2 * (attempt + 1))
                    continue
                logger.error(f"Slack call failed permanently: {e}")
                return None
            except Exception as e:
                logger.error(f"Unexpected Slack error: {e}")
                return None
        return None

    def _safe_message(self, text: str, thread_ts: Optional[str] = None, unfurl: bool = True) -> Optional[str]:
        kwargs = {"channel": self.channel_id, "text": text, "username": self.sender_name, "unfurl_links": unfurl, "unfurl_media": unfurl}
        if thread_ts: kwargs["thread_ts"] = thread_ts
        res = self._call_with_retry(self.client.chat_postMessage, **kwargs)
        if res: time.sleep(1)
        return res.get("ts") if res else None

    def post_tender(self, item, highergov_link, hg_client, on_main_posted=None, relevance_reasons=None) -> bool:
        title = DataCleaner.display_text(item.get("title")) or "Tender Opportunity"
        display_title = title[:300] + ("..." if len(title) > 300 else "")

        agency = DataCleaner.clean_agency(item)
        summary = DataCleaner.clean_summary(item)
        location = DataCleaner.clean_location(item)
        contact = DataCleaner.clean_contact(item)
        est_value = DataCleaner.clean_est_value(item)
        due_date = DataCleaner.clean_due_date(item)
        solicitation_id = DataCleaner.clean_solicitation_id(item)
        notice_type = item.get("type") or item.get("notice_type")
        notice_type = str(notice_type).upper() if DataCleaner.is_valid(notice_type) else None
        extras = DataCleaner.get_enrichment_data(item)

        parts = [f"Topic : {agency} — {display_title}" if agency else f"Topic : {display_title}"]
        if summary: parts.append(f"Summary : {summary}")
        if location: parts.append(f"Location : {location}")
        if contact: parts.append(f"Contact: {contact}")
        if est_value: parts.append(f"AI Estimated Budget : {est_value}")
        if due_date: parts.append(f"Due Date : {due_date}")
        if self.include_extras:
            if solicitation_id: parts.append(f"Solicitation ID : {solicitation_id}")
            if notice_type: parts.append(f"Type : {notice_type}")
            if "Set-Aside" in extras: parts.append(f"Set-Aside : {extras['Set-Aside']}")
            if "Category" in extras: parts.append(f"Category : {extras['Category']}")
        if relevance_reasons:
            parts.append(f"Match : {'; '.join(relevance_reasons[:2])}")

        text = " | ".join(parts)
        if len(text) > 3950: text = text[:3947] + "..."

        parent_ts = self._safe_message(text)
        if not parent_ts: return False

        if on_main_posted:
            try: on_main_posted()
            except Exception as e:
                logger.critical(f"Immediate state commit failed: {e}")

        docs_found = hg_client.fetch_documents(item)[:self.max_docs]
        fallback_links = []
        for doc in docs_found:
            if not isinstance(doc, dict): continue
            file_url = doc.get("download_url") or doc.get("url") or doc.get("file_url")
            file_name = str(doc.get("file_name") or doc.get("title") or doc.get("name") or "Tender_Document.pdf")[:100]
            if not file_url: continue
            file_bytes = self.http_client.get_bytes_safe(file_url, api_key=self.api_key)
            if not file_bytes:
                fallback_links.append(f"<{file_url}|{file_name}>"); continue
            res = self._call_with_retry(self.client.files_upload_v2, channel=self.channel_id, thread_ts=parent_ts, filename=file_name, content=file_bytes, title=file_name)
            if res: time.sleep(1)
            else: fallback_links.append(f"<{file_url}|{file_name}>")

        reply_parts = []
        if fallback_links: reply_parts.append("Attached Documents: " + ", ".join(fallback_links[:5]))
        reply_parts.append(f"HigherGov Tender Link: {highergov_link}")
        self._safe_message(" | ".join(reply_parts), thread_ts=parent_ts, unfurl=False)
        return True

# ==============================================================================
# 6. ORCHESTRATOR (guarded init + full diagnostics)
# ==============================================================================
def main():
    logger.info(f"=== BUILD {BUILD_TAG} START ===")
    config = Config()
    if not config.HIGHERGOV_API_KEY or not config.SLACK_BOT_TOKEN or not config.SLACK_CHANNEL_ID:
        logger.error("Missing required environment variables: HIGHERGOV_API_KEY, SLACK_BOT_TOKEN, SLACK_CHANNEL_ID")
        return
    if not config.NAICS_CODES:
        logger.error("No NAICS codes configured.")
        return
    logger.info(f"Profile: ${config.MIN_BUDGET:,}-${config.MAX_BUDGET:,} | {len(config.PRIORITY_CITIES)} priority cities | min score {config.MIN_RELEVANCE_SCORE}")

    http_client = None
    state_store = None
    collected_count = 0
    stats = {"posted": 0, "duplicate_skipped": 0, "slack_duplicate_skipped": 0, "expired_skipped": 0, "out_of_budget": 0, "low_relevance_skipped": 0, "unidentifiable": 0}
    abort_run = False

    try:
        http_client = ResilientHttpClient(timeout=config.REQUEST_TIMEOUT, max_file_size_mb=config.MAX_FILE_SIZE_MB)
        state_store = StateStore(config.STATE_DB_PATH)
        hg_client = HigherGovClient(http_client, config.HIGHERGOV_API_KEY)
        slack_service = SlackService(config.SLACK_BOT_TOKEN, config.SLACK_CHANNEL_ID, config.SENDER_NAME, http_client, config.HIGHERGOV_API_KEY, config.MAX_DOCS_PER_TENDER, config.INCLUDE_EXTRA_FIELDS)

        known = state_store.count()
        logger.info(f"State loaded: {known} known aliases.")
        if known == 0:
            logger.warning("State DB is EMPTY. If this is not your first run, your storage is ephemeral.")

        slack_topics = slack_service.recent_topic_set()
        logger.info(f"Channel memory loaded: {len(slack_topics)} recent topics.")

        in_run_seen = set()
        logger.info(f"Starting dual-jurisdiction fetch. Target: {config.MAX_TENDERS_PER_RUN} profile-matched tenders.")

        for naics_code in config.NAICS_CODES:
            if abort_run: break
            for endpoint_url in [HigherGovClient.FEDERAL_URL, HigherGovClient.STATE_LOCAL_URL]:
                if abort_run or collected_count >= config.MAX_TENDERS_PER_RUN: break

                for item in hg_client.stream_opportunities(naics_code, endpoint_url, config.MAX_PAGES_TO_FETCH):
                    if collected_count >= config.MAX_TENDERS_PER_RUN: break
                    if http_client.unhealthy():
                        logger.critical("Stopping run: HigherGov API unreachable or auth failed.")
                        abort_run = True
                        break

                    try:
                        candidates = DataCleaner.get_candidate_ids(item)
                        if not candidates:
                            stats["unidentifiable"] += 1; continue
                        if any(c in in_run_seen for c in candidates) or state_store.is_seen_any(candidates):
                            stats["duplicate_skipped"] += 1; continue
                        variants = DataCleaner.topic_variants(item)
                        if variants and any(v in slack_topics for v in variants):
                            stats["slack_duplicate_skipped"] += 1
                            in_run_seen.update(candidates); state_store.mark_seen(candidates); continue
                        if DataCleaner.is_expired(item):
                            in_run_seen.update(candidates); state_store.mark_seen(candidates)
                            stats["expired_skipped"] += 1; continue

                        score, reasons, hard_reject = RelevanceScorer.calculate_score(item)
                        if hard_reject:
                            stats["out_of_budget"] += 1; continue
                        if score < config.MIN_RELEVANCE_SCORE:
                            stats["low_relevance_skipped"] += 1; continue

                        committed = {"done": False}
                        def _commit(cands=candidates):
                            if not committed["done"]:
                                in_run_seen.update(cands)
                                state_store.mark_seen(cands)
                                committed["done"] = True

                        if slack_service.post_tender(item, DataCleaner.build_highergov_url(item), hg_client, on_main_posted=_commit, relevance_reasons=reasons):
                            _commit()
                            slack_topics.update(variants)
                            collected_count += 1
                            stats["posted"] += 1
                            logger.info(f"Posted tender (score {score}/5): {str(item.get('title', ''))[:60]}")
                    except Exception as e:
                        logger.error(f"Item processing failed (skipping): {e}")
                        continue

        logger.info(f"✅ Run complete. Stats: {stats}")

    except Exception as e:
        logger.critical(f"Fatal run error: {e}")
    finally:
        if state_store: state_store.close()
        if http_client: http_client.session.close()

if __name__ == "__main__":
    main()
