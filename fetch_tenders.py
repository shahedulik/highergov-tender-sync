"""
HigherGov Tender to Slack Notifier (v10.7 - Bug-Proof Profile Targeting)
Fixes: Range budget parsing, multi-field geo scanning, strict state regex, range display.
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

BUILD_TAG = "v10.7-bugfix"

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
    NAICS_CODES: List[str] = [c.strip() for c in os.getenv("NAICS_CODES", "541511,541512,541519,423430,518210,541430,541810,512191,711510,541611,561110,561499,611430,611710,813410,722310,424410,423990,424990,523930,541513,541611,541612,541613,541614,541618,611110,611210,611310,621111,621112,622110,622310,623110,623210,623310,623990,624110,624120,624190,624210,624221,624229,624310").split(",") if c.strip()]

    STATE_DB_PATH: str = os.getenv("STATE_DB_PATH", "seen_ids.db")
    REQUEST_TIMEOUT: int = _env_int("REQUEST_TIMEOUT", 15)
    MAX_FILE_SIZE_MB: int = _env_int("MAX_FILE_SIZE_MB", 50)
    MAX_PAGES_TO_FETCH: int = _env_int("MAX_PAGES_TO_FETCH", 5)
    MAX_DOCS_PER_TENDER: int = _env_int("MAX_DOCS_PER_TENDER", 10)
    INCLUDE_EXTRA_FIELDS: bool = _env_bool("INCLUDE_EXTRA_FIELDS", True)

    # BUSINESS PROFILE
    MIN_BUDGET: int = 50000      
    MAX_BUDGET: int = 800000     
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
    MIN_RELEVANCE_SCORE: int = 2

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-8s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
logger = logging.getLogger(__name__)

# ==============================================================================
# 2. RELEVANCE SCORING ENGINE (v10.7 Patched)
# ==============================================================================
class RelevanceScorer:
    @staticmethod
    def calculate_score(item: Dict[str, Any]) -> Tuple[int, List[str]]:
        score = 0
        reasons = []

        # 1. Budget Match (0-2 points) - NOW HANDLES RANGES
        in_range, budget_val = RelevanceScorer._extract_budget_match(item)
        if budget_val is not None:
            if in_range:
                score += 2
                reasons.append(f"💰 Budget ${budget_val:,.0f} in range")
            else:
                reasons.append(f"⚠️ Budget ${budget_val:,.0f} out of range")

        # 2. Geographic Match (0-2 points) - NOW SCANS AGENCY & TITLE TOO
        location = DataCleaner.clean_location(item) or ""
        agency = DataCleaner.clean_agency(item) or ""
        title = DataCleaner.display_text(item.get("title")) or ""
        geo_text = f"{location} {agency} {title}".lower()

        city_matched = False
        for city in Config.PRIORITY_CITIES:
            # Strict word boundary match to avoid "corona" matching "coronavirus"
            if re.search(rf'\b{re.escape(city.lower())}\b', geo_text):
                score += 2
                reasons.append(f"📍 Priority: {city}")
                city_matched = True
                break

        if not city_matched:
            # Strict state abbreviation match (word boundaries)
            if re.search(r'\b(ny|nj|pa|new york|new jersey|pennsylvania)\b', geo_text):
                score += 1
                reasons.append("📍 NY/NJ/PA region")

        # 3. Agency Type Match (0-1 point)
        if agency:
            agency_lower = agency.lower()
            for priority_agency in Config.PRIORITY_AGENCIES:
                if priority_agency.lower() in agency_lower:
                    score += 1
                    reasons.append(f"🏛️ {priority_agency}")
                    break

        return score, reasons

    @staticmethod
    def _extract_budget_match(item: Dict[str, Any]) -> Tuple[bool, Optional[float]]:
        """Robust budget extraction that handles min/max fields and ranges."""
        def parse_num(v):
            if v is None: return None
            if isinstance(v, (int, float)): return float(v) if v > 0 else None
            try:
                s = str(v).replace("$", "").replace(",", "").strip()
                f = float(s)
                return f if f > 0 else None
            except: return None

        # Check min/max fields first (common in gov tenders)
        mn = parse_num(item.get("estimated_value_min") or item.get("award_amount_min") or item.get("budget_min"))
        mx = parse_num(item.get("estimated_value_max") or item.get("award_amount_max") or item.get("budget_max"))
        
        if mn is not None and mx is not None:
            # Overlap check: does the tender range overlap with our target range?
            overlaps = (mx >= Config.MIN_BUDGET and mn <= Config.MAX_BUDGET)
            return overlaps, (mn + mx) / 2  # Return midpoint for display
            
        # Fallback to single value
        val = parse_num(item.get("estimated_value") or item.get("award_amount") or item.get("value") or item.get("potential_value") or item.get("budget"))
        if val is not None:
            return (Config.MIN_BUDGET <= val <= Config.MAX_BUDGET), val
            
        return False, None

# ==============================================================================
# 3. STATE MANAGEMENT (Unchanged)
# ==============================================================================
class StateStore:
    def __init__(self, db_path: str):
        self.db_path = db_path
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        try:
            self._connect_and_init()
            self.count()
        except sqlite3.DatabaseError:
            logger.warning("State DB corrupted; rebuilding.")
            try: os.replace(self.db_path, f"{self.db_path}.corrupt-{int(time.time())}")
            except OSError: pass
            self._connect_and_init()

    def _connect_and_init(self):
        self.conn = sqlite3.connect(self.db_path, timeout=10.0)
        try: self.conn.execute("PRAGMA journal_mode=WAL;")
        except sqlite3.DatabaseError: pass
        self.conn.execute("PRAGMA busy_timeout=5000;")
        self.conn.execute("CREATE TABLE IF NOT EXISTS seen_ids (id TEXT PRIMARY KEY)")
        self.conn.commit()

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM seen_ids").fetchone()[0]

    def is_seen_any(self, ids: List[str]) -> bool:
        if not ids: return False
        placeholders = ",".join("?" * len(ids))
        try: return self.conn.execute(f"SELECT 1 FROM seen_ids WHERE id IN ({placeholders}) LIMIT 1", ids).fetchone() is not None
        except sqlite3.DatabaseError: return False

    def mark_seen(self, ids: List[str]):
        if not ids: return
        self.conn.executemany("INSERT OR IGNORE INTO seen_ids (id) VALUES (?)", [(i,) for i in ids])
        self.conn.commit()
        try: self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        except: pass

    def close(self):
        try: self.conn.close()
        except: pass

# ==============================================================================
# 4. DATA CLEANING (v10.7 Patched: Range Display)
# ==============================================================================
class DataCleaner:
    INVALID_VALUES = {"none", "n/a", "null", "", "not provided", "not disclosed", "not specified", "unknown", "solicitation", "rfp", "ifb", "rfq", "notice", "tbd", "tba"}
    DATE_FORMATS = ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%m/%d/%Y", "%m/%d/%Y %H:%M", "%d-%b-%Y")
    BASE_URL = "https://www.highergov.com/contract-opportunity/"

    @staticmethod
    def is_valid(value: Any) -> bool:
        if value is None or isinstance(value, bool): return False
        val_str = str(value).strip().lower()
        if val_str.startswith("{") or val_str.startswith("["): return False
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
        candidates = []
        seen_set = set()
        def add(cid):
            if cid and cid not in seen_set:
                seen_set.add(cid)
                candidates.append(cid)

        for key in ["opportunity_id", "key", "solicitation_number", "highergov_id", "notice_id"]:
            val = item.get(key)
            if DataCleaner.is_valid(val):
                raw = str(val).strip()
                add(raw); add(raw.lower()); add(f"id:{raw}"); add(f"id:{raw.lower()}")

        url = DataCleaner.build_highergov_url(item)
        title = DataCleaner.display_text(item.get("title"))
        if url != DataCleaner.BASE_URL:
            add(f"url:{hashlib.md5(url.encode()).hexdigest()}")
            add(hashlib.md5(f"{url}|{title}".encode()).hexdigest())

        norm_title = DataCleaner.normalize_text(title)
        if title:
            fp_src = "|".join([norm_title, DataCleaner.normalize_text(DataCleaner.clean_agency(item)), str(item.get("response_deadline") or "")[:10]])
            add(f"fp:{hashlib.md5(fp_src.encode()).hexdigest()}")
        if len(norm_title) >= 30:
            add(f"tfp:{hashlib.md5(norm_title.encode()).hexdigest()}")
            agency_norm = DataCleaner.normalize_text(DataCleaner.clean_agency(item))
            if agency_norm: add(f"afp:{hashlib.md5((norm_title + agency_norm).encode()).hexdigest()}")
        return candidates

    @staticmethod
    def parse_date(raw: Any) -> Optional[datetime]:
        if raw is None: return None
        if isinstance(raw, (int, float)):
            try: return datetime.fromtimestamp(raw / 1000.0 if raw > 1e11 else raw, tz=timezone.utc)
            except: return None
        s = str(raw).strip()
        if not s: return None
        if s.isdigit() and len(s) in (10, 13):
            try: return datetime.fromtimestamp(float(s) / 1000.0 if float(s) > 1e11 else float(s), tz=timezone.utc)
            except: return None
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
        for field in ["ui_url", "url", "link", "highergov_url", "path"]:
            val = item.get(field)
            if DataCleaner.is_valid(val):
                val = str(val).strip()
                if val.startswith("http"): return val
                if val.startswith("/"): return f"https://www.highergov.com{val}"
                return f"https://www.highergov.com/{val}"
        key = item.get("key") or item.get("opportunity_id") or item.get("solicitation_number")
        title = item.get("title") or ""
        if DataCleaner.is_valid(key):
            key_str = str(key).strip().lower()
            if title: return f"https://www.highergov.com/contract-opportunity/{DataCleaner.slugify(title)[:60].strip('-')}-{key_str}/"
            return f"https://www.highergov.com/contract-opportunity/{key_str}/"
        return f"https://www.highergov.com/contract-opportunity/?search={quote_plus(str(title))}" if title else DataCleaner.BASE_URL

    @staticmethod
    def clean_agency(item: Dict[str, Any]) -> Optional[str]:
        agency = item.get("agency_name") or item.get("agency") or item.get("department") or item.get("buyer_name")
        if isinstance(agency, dict): agency = agency.get("name")
        return DataCleaner.display_text(agency) if DataCleaner.is_valid(agency) else None

    @staticmethod
    def clean_location(item: Dict[str, Any]) -> Optional[str]:
        loc = item.get("place_of_performance") or item.get("pop_location") or item.get("location")
        if isinstance(loc, list) and loc: loc = loc[0]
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

        for k in ["primary_contact_name", "contact_name"]:
            if DataCleaner.is_valid(item.get(k)): name = DataCleaner.display_text(item.get(k)); break
        for k in ["primary_contact_title", "contact_title"]:
            if DataCleaner.is_valid(item.get(k)): title = DataCleaner.display_text(item.get(k)); break

        stack = [(item, 0)]
        while stack:
            obj, depth = stack.pop()
            if depth > 3: continue
            if isinstance(obj, dict):
                for v in obj.values():
                    if isinstance(v, str):
                        if not email: email = email_pattern.search(v).group(0) if email_pattern.search(v) else None
                        if not phone: phone = phone_pattern.search(v).group(0) if phone_pattern.search(v) else None
                    elif isinstance(v, (dict, list)): stack.append((v, depth + 1))
            elif isinstance(obj, list):
                for v in obj:
                    if isinstance(v, (dict, list)): stack.append((v, depth + 1))

        if not name:
            contact_obj = item.get("primary_contact") or item.get("contact")
            if isinstance(contact_obj, str) and "{" in contact_obj:
                try: contact_obj = ast.literal_eval(contact_obj)
                except: contact_obj = None
            if isinstance(contact_obj, list) and contact_obj: contact_obj = contact_obj[0]
            if isinstance(contact_obj, dict):
                first = str(contact_obj.get("contact_first_name") or "").strip()
                last = str(contact_obj.get("contact_last_name") or "").strip()
                d_name = contact_obj.get("contact_name") or f"{first} {last}".strip()
                if DataCleaner.is_valid(d_name): name = DataCleaner.display_text(d_name)

        identity = " - ".join([p for p in [name, title] if p and len(p) < 100])
        methods = [m for m in [email, phone] if m]
        if identity and methods: return f"{identity} ({', '.join(methods)})"
        return identity or ", ".join(methods) or None

    @staticmethod
    def clean_due_date(item: Dict[str, Any]) -> Optional[str]:
        dt = DataCleaner.parse_date(item.get("response_deadline") or item.get("due_date"))
        return dt.strftime("%d-%b-%Y") if dt else None

    @staticmethod
    def clean_summary(item: Dict[str, Any]) -> Optional[str]:
        for raw in [item.get("description"), item.get("synopsis"), item.get("summary")]:
            if not DataCleaner.is_valid(raw): continue
            clean = DataCleaner.display_text(raw)
            if len(clean) < 20: continue
            if clean.lower() == DataCleaner.display_text(item.get("title")).lower(): continue
            return clean[:600].rsplit(' ', 1)[0] + "..." if len(clean) > 600 else clean
        return None

    @staticmethod
    def clean_solicitation_id(item: Dict[str, Any]) -> Optional[str]:
        sol = item.get("solicitation_number") or item.get("notice_id")
        return str(sol).strip() if DataCleaner.is_valid(sol) else None

    @staticmethod
    def _to_float(v: Any) -> Optional[float]:
        if v is None: return None
        try:
            f = float(str(v).replace("$", "").replace(",", "").strip())
            return f if f > 0 else None
        except: return None

    @staticmethod
    def _fmt_money(num: float) -> str:
        return f"${num:,.0f}" if float(num).is_integer() else f"${num:,.2f}"

    @staticmethod
    def clean_est_value(item: Dict[str, Any]) -> Optional[str]:
        """v10.7: Now properly formats and displays budget ranges."""
        def fmt(v):
            try:
                f = float(str(v).replace("$","").replace(",","").strip())
                return f"${f:,.0f}" if f.is_integer() else f"${f:,.2f}"
            except: return None

        mn = fmt(item.get("estimated_value_min") or item.get("award_amount_min") or item.get("budget_min"))
        mx = fmt(item.get("estimated_value_max") or item.get("award_amount_max") or item.get("budget_max"))
        if mn and mx: return f"{mn} - {mx}"
        if mn: return f"{mn}+"
        if mx: return f"Up to {mx}"

        val = item.get("estimated_value") or item.get("award_amount") or item.get("value") or item.get("budget")
        if not DataCleaner.is_valid(val): return None
        
        s = str(val).strip()
        m = re.match(r'^\$?([\d,\.]+)\s*(?:-|–|:|to)\s*\$?([\d,\.]+)$', s, re.I)
        if m:
            a, b = fmt(m.group(1)), fmt(m.group(2))
            if a and b: return f"{a} - {b}"
            
        num = DataCleaner._to_float(s)
        if num is not None: return DataCleaner._fmt_money(num)
        return s if len(s) < 60 else None

    @staticmethod
    def get_enrichment_data(item: Dict[str, Any]) -> Dict[str, str]:
        extras = {}
        set_aside = item.get("set_aside") or item.get("type_of_set_aside")
        if DataCleaner.is_valid(set_aside) and str(set_aside).lower() != "unrestricted":
            extras["Set-Aside"] = DataCleaner.display_text(set_aside)
        category = item.get("naics_title") or item.get("category")
        if DataCleaner.is_valid(category): extras["Category"] = DataCleaner.display_text(category)
        return extras

# ==============================================================================
# 5. HTTP CLIENT & API SERVICES (Unchanged)
# ==============================================================================
class ResilientHttpClient:
    def __init__(self, timeout: int = 15, max_file_size_mb: int = 50):
        self.timeout = timeout
        self.max_file_size_mb = max_file_size_mb
        self.auth_failed = False
        self.consecutive_failures = 0
        session = requests.Session()
        retry = Retry(total=3, backoff_factor=2, status_forcelist=[429, 500, 502, 503, 504])
        adapter = HTTPAdapter(max_retries=retry)
        session.mount('http://', adapter)
        session.mount('https://', adapter)
        self.session = session

    def unhealthy(self) -> bool: return self.auth_failed or self.consecutive_failures >= 5

    def get_json(self, url: str, params: Dict[str, Any] = None) -> Dict[str, Any]:
        try:
            response = self.session.get(url, params=params, timeout=self.timeout)
            if response.status_code in (401, 403):
                self.auth_failed = True
                return {}
            response.raise_for_status()
            self.consecutive_failures = 0
            return response.json() if isinstance(response.json(), dict) else {}
        except: 
            self.consecutive_failures += 1
            return {}

    def get_bytes_safe(self, url: str, api_key: str = None) -> Optional[bytes]:
        try:
            params = {"api_key": api_key} if api_key and "highergov.com" in url else None
            max_bytes = self.max_file_size_mb * 1024 * 1024
            with self.session.get(url, params=params, stream=True, timeout=30) as response:
                response.raise_for_status()
                if response.headers.get('content-length') and int(response.headers.get('content-length')) > max_bytes: return None
                chunks, total = [], 0
                for chunk in response.iter_content(chunk_size=65536):
                    if not chunk: continue
                    total += len(chunk)
                    if total > max_bytes: return None
                    chunks.append(chunk)
                return b"".join(chunks)
        except: return None

class HigherGovClient:
    FEDERAL_URL = "https://www.highergov.com/api-external/opportunity/"
    STATE_LOCAL_URL = "https://www.highergov.com/api-external/sl-contract/"

    def __init__(self, http_client: ResilientHttpClient, api_key: str):
        self.http_client = http_client
        self.api_key = api_key

    def stream_opportunities(self, naics_code: str, endpoint_url: str, max_pages: int) -> Generator[Dict[str, Any], None, None]:
        page = 1
        while page <= max_pages and not self.http_client.unhealthy():
            params = {"api_key": self.api_key, "naics_code": naics_code, "page_number": str(page), "is_active": "true"}
            data = self.http_client.get_json(endpoint_url, params)
            results = data.get("results") or data.get("data") or []
            if not results: break
            for item in results:
                if isinstance(item, dict): yield item
            page += 1

    def fetch_documents(self, item: Dict[str, Any]) -> List[Dict[str, Any]]:
        opp_id = item.get("opportunity_id") or item.get("key")
        if opp_id:
            res = self.http_client.get_json("https://www.highergov.com/api-external/document/", params={"api_key": self.api_key, "opportunity_id": opp_id})
            docs = res.get("results") or res.get("documents") or []
            if docs: return docs
        for key in ["documents", "attachments", "files"]:
            if isinstance(item.get(key), list) and item[key]: return item[key]
        return []

class SlackService:
    def __init__(self, token: str, channel_id: str, sender_name: str, http_client: ResilientHttpClient, api_key: str, max_docs: int, include_extras: bool):
        self.client = WebClient(token=token)
        self.channel_id = channel_id
        self.sender_name = sender_name
        self.http_client = http_client
        self.api_key = api_key
        self.max_docs = max_docs
        self.include_extras = include_extras

    def recent_topic_set(self) -> Set[str]:
        topics = set()
        try:
            res = self.client.conversations_history(channel=self.channel_id, limit=200)
            for msg in res.get("messages", []):
                m = re.match(r'Topic\s*:\s*(.+?)(?:\s*\||$)', msg.get("text", ""))
                if m:
                    norm = DataCleaner.normalize_text(m.group(1))
                    if len(norm) >= 30: topics.add(norm[:160])
        except: pass
        return topics

    def _call_with_retry(self, func: Callable, **kwargs):
        for attempt in range(3):
            try: return func(**kwargs)
            except SlackApiError as e:
                if attempt < 2 and getattr(e.response, "status_code", None) == 429:
                    time.sleep(int(getattr(e.response, "headers", {}).get("retry-after", 3)) + 1)
                    continue
                return None
            except: return None
        return None

    def _safe_message(self, text: str, thread_ts: Optional[str] = None) -> Optional[str]:
        kwargs = {"channel": self.channel_id, "text": text, "username": self.sender_name, "unfurl_links": False, "unfurl_media": False}
        if thread_ts: kwargs["thread_ts"] = thread_ts
        res = self._call_with_retry(self.client.chat_postMessage, **kwargs)
        if res: time.sleep(1)
        return res.get("ts") if res else None

    def post_tender(self, item: Dict[str, Any], highergov_link: str, hg_client: HigherGovClient, on_main_posted: Optional[Callable] = None, relevance_reasons: List[str] = None) -> bool:
        title = DataCleaner.display_text(item.get("title")) or "Tender"
        agency = DataCleaner.clean_agency(item)
        parts = [f"Topic : {agency} — {title}" if agency else f"Topic : {title}"]
        
        if DataCleaner.clean_summary(item): parts.append(f"Summary : {DataCleaner.clean_summary(item)}")
        if DataCleaner.clean_location(item): parts.append(f"Location : {DataCleaner.clean_location(item)}")
        if DataCleaner.clean_contact(item): parts.append(f"Contact: {DataCleaner.clean_contact(item)}")
        if DataCleaner.clean_est_value(item): parts.append(f"AI Estimated Budget : {DataCleaner.clean_est_value(item)}")
        if DataCleaner.clean_due_date(item): parts.append(f"Due Date : {DataCleaner.clean_due_date(item)}")

        if self.include_extras:
            if DataCleaner.clean_solicitation_id(item): parts.append(f"Solicitation ID : {DataCleaner.clean_solicitation_id(item)}")
            notice_type = item.get("type") or item.get("notice_type")
            if DataCleaner.is_valid(notice_type): parts.append(f"Type : {str(notice_type).upper()}")
            extras = DataCleaner.get_enrichment_data(item)
            if "Set-Aside" in extras: parts.append(f"Set-Aside : {extras['Set-Aside']}")
            if "Category" in extras: parts.append(f"Category : {extras['Category']}")

        if relevance_reasons:
            parts.append(f"🎯 Relevance: {'; '.join(relevance_reasons[:2])}")

        parent_ts = self._safe_message(" | ".join(parts)[:3950])
        if not parent_ts: return False

        if on_main_posted:
            try: on_main_posted()
            except: pass

        docs = hg_client.fetch_documents(item)[:self.max_docs]
        fallback = []
        for doc in docs:
            url = doc.get("download_url") or doc.get("url")
            name = str(doc.get("file_name") or "Document.pdf")[:100]
            if url:
                bytes_data = self.http_client.get_bytes_safe(url, self.api_key)
                if bytes_data:
                    if self._call_with_retry(self.client.files_upload_v2, channel=self.channel_id, thread_ts=parent_ts, filename=name, content=bytes_data):
                        time.sleep(1)
                    else: fallback.append(f"<{url}|{name}>")
                else: fallback.append(f"<{url}|{name}>")

        reply = []
        if fallback: reply.append("Attached Documents: " + ", ".join(fallback[:5]))
        reply.append(f"HigherGov Tender Link: {highergov_link}")
        self._safe_message(" | ".join(reply), thread_ts=parent_ts)
        return True

# ==============================================================================
# 6. ORCHESTRATOR
# ==============================================================================
def main():
    logger.info(f"=== BUILD {BUILD_TAG} START ===")
    config = Config()
    if not config.HIGHERGOV_API_KEY or not config.SLACK_BOT_TOKEN or not config.SLACK_CHANNEL_ID: return

    http_client = ResilientHttpClient()
    state_store = StateStore(config.STATE_DB_PATH)
    hg_client = HigherGovClient(http_client, config.HIGHERGOV_API_KEY)
    slack_service = SlackService(config.SLACK_BOT_TOKEN, config.SLACK_CHANNEL_ID, config.SENDER_NAME, http_client, config.HIGHERGOV_API_KEY, config.MAX_DOCS_PER_TENDER, config.INCLUDE_EXTRA_FIELDS)

    stats = {"posted": 0, "dup": 0, "slack_dup": 0, "expired": 0, "low_rel": 0}
    slack_topics = slack_service.recent_topic_set()
    in_run_seen = set()

    try:
        for naics_code in config.NAICS_CODES:
            for endpoint_url in [HigherGovClient.FEDERAL_URL, HigherGovClient.STATE_LOCAL_URL]:
                if stats["posted"] >= config.MAX_TENDERS_PER_RUN: break
                for item in hg_client.stream_opportunities(naics_code, endpoint_url, config.MAX_PAGES_TO_FETCH):
                    if stats["posted"] >= config.MAX_TENDERS_PER_RUN: break
                    try:
                        candidates = DataCleaner.get_candidate_ids(item)
                        if not candidates: continue
                        if any(c in in_run_seen for c in candidates) or state_store.is_seen_any(candidates):
                            stats["dup"] += 1; continue
                        variants = DataCleaner.topic_variants(item)
                        if variants and any(v in slack_topics for v in variants):
                            stats["slack_dup"] += 1; state_store.mark_seen(candidates); continue
                        if DataCleaner.is_expired(item):
                            stats["expired"] += 1; state_store.mark_seen(candidates); continue
                        
                        score, reasons = RelevanceScorer.calculate_score(item)
                        if score < Config.MIN_RELEVANCE_SCORE:
                            stats["low_rel"] += 1; continue

                        if slack_service.post_tender(item, DataCleaner.build_highergov_url(item), hg_client, on_main_posted=lambda c=candidates: state_store.mark_seen(c), relevance_reasons=reasons):
                            in_run_seen.update(candidates)
                            slack_topics.update(variants)
                            stats["posted"] += 1
                    except: continue
    finally:
        state_store.close()
        http_client.session.close()
        logger.info(f"✅ Run complete. Stats: {stats}")

if __name__ == "__main__":
    main()
