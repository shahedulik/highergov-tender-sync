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
from typing import Optional, List, Dict, Any, Generator, Callable, Set
from urllib.parse import quote_plus

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

BUILD_TAG = "v10.4-deep-pagination"

# ==============================================================================
# 1. CONFIGURATION
# ==============================================================================
def _env_int(name: str, default: int) -> int:
    try:
        return int(str(os.getenv(name, "")).strip() or default)
    except (TypeError, ValueError):
        return default

def _env_bool(name: str, default: bool = True) -> bool:
    return str(os.getenv(name, "")).strip().lower() in ("true", "1", "yes") if os.getenv(name) is not None else default

class Config:
    HIGHERGOV_API_KEY: str = os.getenv("HIGHERGOV_API_KEY", "")
    SLACK_BOT_TOKEN: str = os.getenv("SLACK_BOT_TOKEN", "")
    SLACK_CHANNEL_ID: str = os.getenv("SLACK_CHANNEL_ID", "")
    SENDER_NAME: str = os.getenv("SENDER_NAME", "Shahedul Islam")

    MAX_TENDERS_PER_RUN: int = _env_int("MAX_TENDERS_PER_RUN", 10)
    NAICS_CODES: List[str] = [c.strip() for c in os.getenv("NAICS_CODES", "541511,541512,541519,541820,541890,541990,611430,611710").split(",") if c.strip()]

    STATE_DB_PATH: str = os.getenv("STATE_DB_PATH", "seen_ids.db")
    REQUEST_TIMEOUT: int = _env_int("REQUEST_TIMEOUT", 15)
    MAX_FILE_SIZE_MB: int = _env_int("MAX_FILE_SIZE_MB", 50)
    MAX_PAGES_TO_FETCH: int = _env_int("MAX_PAGES_TO_FETCH", 30)  # Increased from 5 to 30
    MAX_DOCS_PER_TENDER: int = _env_int("MAX_DOCS_PER_TENDER", 10)
    INCLUDE_EXTRA_FIELDS: bool = _env_bool("INCLUDE_EXTRA_FIELDS", True)

    MIN_BUDGET: int = _env_int("MIN_BUDGET", 50000)
    MAX_BUDGET: int = _env_int("MAX_BUDGET", 800000)
    MIN_RELEVANCE_SCORE: int = _env_int("MIN_RELEVANCE_SCORE", 2)
    FEDERAL_MIN_SCORE: int = _env_int("FEDERAL_MIN_SCORE", 4)
    STATE_LOCAL_RATIO: float = 0.8
    MAX_DAYS_UNTIL_DEADLINE: int = _env_int("MAX_DAYS_UNTIL_DEADLINE", 60)

    # Smart skip thresholds
    MAX_CONSECUTIVE_DUPLICATES: int = _env_int("MAX_CONSECUTIVE_DUPLICATES", 15)
    MAX_CONSECUTIVE_REJECTIONS: int = _env_int("MAX_CONSECUTIVE_REJECTIONS", 25)

    SCOPE_PHRASES: List[str] = [
        "ai", "artificial intelligence", "machine learning", "data science", "analytics",
        "software", "application", "platform", "portal", "website", "app development",
        "custom software", "system implementation", "system integration", "saas", "cloud",
        "digital transformation", "it consulting", "technology consulting", "cybersecurity",
        "gis", "geospatial", "mapping", "lidar", "mobile app", "api integration",
        "automation", "workflow", "crm", "erp", "salesforce", "servicenow",
        "e-learning", "online training", "educational technology", "lms", "curriculum",
        "marketing automation", "seo", "digital marketing", "content management",
        "database", "data warehouse", "bi tools", "tableau", "power bi",
        "help desk", "service desk", "it support", "managed services",
        "video conferencing", "unified communications", "voip", "telecom"
    ]

    EXCLUDE_PHRASES: List[str] = [
        "construction", "renovation", "landscaping", "janitorial", "security guard",
        "food service", "catering", "hauling", "snow removal", "mowing",
        "printing services", "office supplies", "furniture", "textbooks",
        "bus rental", "vehicle leasing", "waste management"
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
           "Queens", "Brooklyn", "Manhattan", "Bronx", "Staten Island", "New York City"]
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

    PRIORITY_AGENCIES: List[str] = [
        "City", "County", "Township", "Borough", "Town of", "Village", "State", "Commonwealth",
        "Department", "Authority", "Board of Education", "School District", "Public Schools",
        "University", "College", "Hospital", "Health", "Education", "School", "Transit",
        "Housing", "Port Authority", "Metropolitan", "Municipal"
    ]

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-8s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
logger = logging.getLogger(__name__)

# ==============================================================================
# 2. STATE MANAGEMENT
# ==============================================================================
class StateStore:
    def __init__(self, db_path: str):
        self.db_path = db_path
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        try:
            self._connect_and_init()
            self.count()
        except sqlite3.DatabaseError:
            logger.warning("State DB corrupted; rebuilding fresh.")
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
            logger.warning("WAL unavailable; default journal mode.")
        self.conn.execute("PRAGMA busy_timeout=5000;")
        self.conn.execute("CREATE TABLE IF NOT EXISTS seen_ids (id TEXT PRIMARY KEY)")
        self.conn.commit()

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM seen_ids").fetchone()[0]

    def is_seen_any(self, ids: List[str]) -> bool:
        if not ids: return False
        ph = ",".join("?" * len(ids))
        try:
            return self.conn.execute(f"SELECT 1 FROM seen_ids WHERE id IN ({ph}) LIMIT 1", ids).fetchone() is not None
        except sqlite3.DatabaseError:
            logger.critical("State read failed; rebuilding, failing open.")
            self._rebuild()
            return False

    def mark_seen(self, ids: List[str]):
        if not ids: return
        try:
            self._insert(ids)
        except sqlite3.DatabaseError:
            logger.critical("State write failed; rebuilding, retrying once.")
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
# 3. DATA CLEANING
# ==============================================================================
class DataCleaner:
    INVALID_VALUES = {"none", "n/a", "null", "", "not provided", "not disclosed", "not specified",
                      "unknown", "solicitation", "rfp", "ifb", "rfq", "notice", "tbd", "tba",
                      "to be determined", "to be announced"}
    DATE_FORMATS = ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%m/%d/%Y", "%m/%d/%Y %H:%M", "%d-%b-%Y")
    BASE_URL = "https://www.highergov.com/contract-opportunity/"

    @staticmethod
    def is_valid(value: Any) -> bool:
        if value is None or isinstance(value, bool): return False
        s = str(value).strip().lower()
        if s.startswith("{") and "}" in s: return False
        if s.startswith("[") and "]" in s: return False
        if s in DataCleaner.INVALID_VALUES: return False
        if len(s.split()) == 1 and s in ["solicitation", "rfp", "ifb", "rfq", "notice", "contract", "award"]: return False
        return True

    @staticmethod
    def display_text(s: Any) -> str:
        return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', '', str(s or '')))).strip()

    @staticmethod
    def normalize_text(s: Any) -> str:
        return re.sub(r'[^a-z0-9]+', '', html.unescape(str(s or '')).lower())

    @staticmethod
    def get_candidate_ids(item: Dict[str, Any]) -> List[str]:
        cands, seen = [], set()
        def add(c):
            if c and c not in seen:
                seen.add(c)
                cands.append(c)
        for k in ["opportunity_id", "key", "solicitation_number", "highergov_id", "notice_id"]:
            v = item.get(k)
            if DataCleaner.is_valid(v):
                raw = str(v).strip()
                add(raw)
                add(raw.lower())
                add(f"id:{raw}")
                add(f"id:{raw.lower()}")
        url = DataCleaner.build_highergov_url(item)
        title = DataCleaner.display_text(item.get("title"))
        if url != DataCleaner.BASE_URL:
            add(f"url:{hashlib.md5(url.encode()).hexdigest()}")
            add(hashlib.md5(f"{url}|{title}".encode()).hexdigest())
        nt = DataCleaner.normalize_text(title)
        if title:
            fp = "|".join([nt, DataCleaner.normalize_text(DataCleaner.clean_agency(item)),
                           DataCleaner.normalize_text(item.get("solicitation_number")),
                           str(item.get("response_deadline") or item.get("due_date") or item.get("deadline_date") or "")[:10]])
            add(f"fp:{hashlib.md5(fp.encode()).hexdigest()}")
        if len(nt) >= 30:
            add(f"tfp:{hashlib.md5(nt.encode()).hexdigest()}")
            an = DataCleaner.normalize_text(DataCleaner.clean_agency(item))
            if an: add(f"afp:{hashlib.md5((nt + an).encode()).hexdigest()}")
        return cands

    @staticmethod
    def parse_date(raw: Any) -> Optional[datetime]:
        if raw is None: return None
        s = str(raw).strip()
        if not s: return None
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
        for f in DataCleaner.DATE_FORMATS:
            try:
                return datetime.strptime(s, f).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
        return None

    @staticmethod
    def is_expired(item: Dict[str, Any]) -> bool:
        raw = item.get("response_deadline") or item.get("due_date") or item.get("deadline_date") or item.get("close_date")
        dt = DataCleaner.parse_date(raw)
        return dt < datetime.now(timezone.utc) if dt else False

    @staticmethod
    def slugify(t: str) -> str:
        return re.sub(r'[-\s]+', '-', re.sub(r'[^\w\s-]', '', str(t)).strip().lower())

    @staticmethod
    def build_highergov_url(item: Dict[str, Any]) -> str:
        for f in ["ui_url", "url", "link", "highergov_url", "path", "opportunity_path"]:
            v = item.get(f)
            if DataCleaner.is_valid(v):
                v = str(v).strip()
                if v.startswith("http"): return v
                if v.startswith("/"): return f"https://www.highergov.com{v}"
                return f"https://www.highergov.com/{v}"
        key = item.get("key") or item.get("opportunity_key") or item.get("highergov_id") or item.get("opportunity_id") or item.get("solicitation_number") or item.get("id")
        title = item.get("title") or ""
        if DataCleaner.is_valid(key):
            ks = str(key).strip().lower()
            if title:
                ts = DataCleaner.slugify(title)[:60].strip("-")
                if ts: return f"https://www.highergov.com/contract-opportunity/{ts}-{ks}/"
            return f"https://www.highergov.com/contract-opportunity/{ks}/"
        sol = item.get("solicitation_number")
        if DataCleaner.is_valid(sol):
            return f"https://www.highergov.com/contract-opportunity/?search={quote_plus(str(sol))}"
        return f"https://www.highergov.com/contract-opportunity/?search={quote_plus(str(title))}" if title else DataCleaner.BASE_URL

    @staticmethod
    def clean_agency(item: Dict[str, Any]) -> Optional[str]:
        a = item.get("agency_name") or item.get("agency") or item.get("department") or item.get("posted_agency") or item.get("buyer_name")
        if isinstance(a, dict): a = a.get("name") or a.get("agency_name")
        return DataCleaner.display_text(a) or None if DataCleaner.is_valid(a) else None

    @staticmethod
    def clean_location(item: Dict[str, Any]) -> Optional[str]:
        loc = item.get("place_of_performance") or item.get("pop_location") or item.get("location")
        if isinstance(loc, list) and loc and isinstance(loc[0], dict): loc = loc[0]
        if isinstance(loc, dict):
            parts = [DataCleaner.display_text(p) for p in [loc.get("city"), loc.get("state"), loc.get("country")] if DataCleaner.is_valid(p)]
            if parts: return ", ".join(parts)
        elif DataCleaner.is_valid(loc):
            return DataCleaner.display_text(loc)
        parts = [DataCleaner.display_text(p) for p in [item.get("city") or item.get("pop_city"), item.get("state") or item.get("pop_state")] if DataCleaner.is_valid(p)]
        return ", ".join(parts) if parts else None

    @staticmethod
    def clean_contact(item: Dict[str, Any]) -> Optional[str]:
        ep = re.compile(r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}')
        pp = re.compile(r'(?:\+?\d{1,3}[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}')
        name = title = email = phone = None
        for k in ["primary_contact_name", "contact_name", "point_of_contact_name"]:
            v = item.get(k)
            if DataCleaner.is_valid(v) and not str(v).strip().startswith("{"):
                name = DataCleaner.display_text(v)
                break
        for k in ["primary_contact_title", "contact_title"]:
            v = item.get(k)
            if DataCleaner.is_valid(v) and not str(v).strip().startswith("{"):
                title = DataCleaner.display_text(v)
                break
        stack = [(item, 0)]
        while stack:
            obj, d = stack.pop()
            if d > 3: continue
            if isinstance(obj, dict):
                for v in obj.values():
                    if isinstance(v, str):
                        if not email:
                            m = ep.search(v)
                            if m: email = m.group(0)
                        if not phone:
                            m = pp.search(v)
                            if m: phone = m.group(0)
                    elif isinstance(v, (dict, list)):
                        stack.append((v, d + 1))
            elif isinstance(obj, list):
                for v in obj:
                    if isinstance(v, (dict, list)): stack.append((v, d + 1))
        if not name:
            co = item.get("primary_contact") or item.get("contact") or item.get("contacts")
            if isinstance(co, str) and "{" in co:
                try: co = ast.literal_eval(co)
                except Exception:
                    try: co = json.loads(co.replace("'", '"'))
                    except Exception: co = None
            if isinstance(co, list) and co and isinstance(co[0], dict): co = co[0]
            if isinstance(co, dict):
                dn = co.get("contact_name") or f"{str(co.get('contact_first_name') or '').strip()} {str(co.get('contact_last_name') or '').strip()}".strip()
                if not name and DataCleaner.is_valid(dn) and not str(dn).startswith("{"): name = DataCleaner.display_text(dn)
                dt = co.get("contact_title")
                if not title and DataCleaner.is_valid(dt) and not str(dt).startswith("{"): title = DataCleaner.display_text(dt)
        ident = " - ".join([p for p in [name, title] if p and len(p) < 100])
        methods = [m for m in [email, phone] if m]
        if ident and methods: return f"{ident} ({', '.join(methods)})"
        if ident: return ident
        return ", ".join(methods) if methods else None

    @staticmethod
    def clean_due_date(item: Dict[str, Any]) -> Optional[str]:
        raw = item.get("response_deadline") or item.get("due_date") or item.get("deadline_date") or item.get("close_date")
        if not DataCleaner.is_valid(raw): return None
        dt = DataCleaner.parse_date(raw)
        return dt.strftime("%d-%b-%Y") if dt else str(raw)[:10]

    @staticmethod
    def clean_summary(item: Dict[str, Any]) -> Optional[str]:
        title = DataCleaner.display_text(item.get("title")).lower()
        for raw in [item.get("description"), item.get("synopsis"), item.get("summary"), item.get("scope"), item.get("background"), item.get("overview")]:
            if not DataCleaner.is_valid(raw): continue
            t = DataCleaner.display_text(raw)
            if len(t) < 50: continue
            lt = t.lower()
            if lt in DataCleaner.INVALID_VALUES or lt == title: continue
            if any(p in lt for p in ["this is a solicitation", "see attached", "refer to attached", "the contractor shall", "the vendor shall", "submit your proposal", "proposals are invited", "this rfp seeks"]): continue
            return t[:1200].rsplit(' ', 1)[0] + "..." if len(t) > 1200 else t
        return None

    @staticmethod
    def clean_solicitation_id(item: Dict[str, Any]) -> Optional[str]:
        s = item.get("solicitation_number") or item.get("solicitation_id") or item.get("notice_id")
        return str(s).strip() if DataCleaner.is_valid(s) else None

    @staticmethod
    def _fmt_money(n: float) -> str:
        return f"${n:,.0f}" if float(n).is_integer() else f"${n:,.2f}"

    @staticmethod
    def clean_est_value(item: Dict[str, Any]) -> Optional[str]:
        def fmt(v):
            try:
                f = float(str(v).replace("$", "").replace(",", "").strip())
                return DataCleaner._fmt_money(f) if f > 0 else None
            except (ValueError, TypeError):
                return None
        mn = fmt(item.get("estimated_value_min") or item.get("award_amount_min") or item.get("budget_min"))
        mx = fmt(item.get("estimated_value_max") or item.get("award_amount_max") or item.get("budget_max"))
        if mn and mx: return f"{mn} - {mx}"
        if mn: return f"{mn}+"
        if mx: return f"Up to {mx}"
        val = item.get("estimated_value") or item.get("award_amount") or item.get("value") or item.get("potential_value") or item.get("budget")
        if not DataCleaner.is_valid(val): return None
        if isinstance(val, (int, float)): return DataCleaner._fmt_money(float(val))
        s = str(val).strip()
        m = re.match(r'^\$?([\d,\.]+)\s*(?:-|–|:|to)\s*\$?([\d,\.]+)$', s, re.I)
        if m:
            a, b = fmt(m.group(1)), fmt(m.group(2))
            if a and b: return f"{a} - {b}"
        try:
            n = float(s.replace("$", "").replace(",", ""))
            if n > 0: return DataCleaner._fmt_money(n)
        except (ValueError, TypeError):
            pass
        return s if len(s) < 60 else None

    @staticmethod
    def get_enrichment_data(item: Dict[str, Any]) -> Dict[str, str]:
        ex = {}
        sa = item.get("set_aside") or item.get("type_of_set_aside")
        if DataCleaner.is_valid(sa) and str(sa).lower() != "unrestricted":
            ex["Set-Aside"] = DataCleaner.display_text(sa)
        cat = item.get("naics_title") or item.get("naics_description") or item.get("category")
        if DataCleaner.is_valid(cat): ex["Category"] = DataCleaner.display_text(cat)
        return ex

# ==============================================================================
# 4. HTTP CLIENT
# ==============================================================================
class ResilientHttpClient:
    def __init__(self, timeout: int = 15, max_file_size_mb: int = 50):
        self.timeout = timeout
        self.max_file_size_mb = max_file_size_mb
        self.auth_failed = False
        self.consecutive_failures = 0
        self.session = requests.Session()
        retry = Retry(total=3, backoff_factor=2, status_forcelist=[429, 500, 502, 503, 504])
        ad = HTTPAdapter(max_retries=retry)
        self.session.mount('http://', ad)
        self.session.mount('https://', ad)

    def unhealthy(self) -> bool:
        return self.auth_failed or self.consecutive_failures >= 5

    def get_json(self, url: str, params: Dict[str, Any] = None) -> Dict[str, Any]:
    try:
        r = self.session.get(url, params=params, timeout=self.timeout)
        if r.status_code in (401, 403):
            self.auth_failed = True
            error_msg = f"🚨 **API KEY FAILED** ({r.status_code}): HigherGov rejected authentication. Update HIGHERGOV_API_KEY in GitHub Secrets immediately."
            logger.critical(error_msg)
            # Try to post alert to Slack if we have a client
            if hasattr(self, '_slack_client') and hasattr(self, '_slack_channel'):
                try:
                    self._slack_client.chat_postMessage(
                        channel=self._slack_channel,
                        text=error_msg,
                        username="Tender Bot Alert"
                    )
                except:
                    pass
            return {}
            r.raise_for_status()
            d = r.json()
            self.consecutive_failures = 0
            return d if isinstance(d, dict) else {}
        except (requests.exceptions.RequestException, ValueError) as e:
            self.consecutive_failures += 1
            logger.error(f"HTTP GET failed for {url}: {e}")
            return {}

    def get_bytes_safe(self, url: str, api_key: str = None) -> Optional[bytes]:
        try:
            params = {"api_key": api_key} if api_key and "highergov.com" in url else None
            cap = self.max_file_size_mb * 1024 * 1024
            with self.session.get(url, params=params, stream=True, timeout=30) as r:
                r.raise_for_status()
                cl = r.headers.get('content-length')
                if cl and cl.isdigit() and int(cl) > cap:
                    logger.warning(f"File too large by header, skipping: {url}")
                    return None
                chunks, total = [], 0
                for ch in r.iter_content(chunk_size=65536):
                    if not ch: continue
                    total += len(ch)
                    if total > cap:
                        logger.warning(f"File exceeded cap mid-stream, aborting: {url}")
                        return None
                    chunks.append(ch)
                return b"".join(chunks) if chunks else None
        except (requests.exceptions.RequestException, ValueError) as e:
            logger.warning(f"File download failed for {url}: {e}")
            return None

# ==============================================================================
# 5. API + SLACK
# ==============================================================================
class HigherGovClient:
    FEDERAL_URL = "https://www.highergov.com/api-external/opportunity/"
    STATE_LOCAL_URL = "https://www.highergov.com/api-external/sl-contract/"

    def __init__(self, http_client: ResilientHttpClient, api_key: str):
        self.http_client = http_client
        self.api_key = api_key

    @staticmethod
    def _extract_results(d: Dict[str, Any]) -> List[Dict[str, Any]]:
        for k in ("results", "data", "items", "opportunities"):
            v = d.get(k)
            if isinstance(v, list): return v
        return []

    def stream_opportunities(self, naics: str, endpoint: str, max_pages: int) -> Generator[Dict[str, Any], None, None]:
        """Generator that walks through pages 1, 2, 3... until max_pages or no more results."""
        page = 1
        while page <= max_pages and not self.http_client.unhealthy():
            logger.info(f"Scanning page {page}/{max_pages} for NAICS {naics}")
            d = self.http_client.get_json(endpoint, {
                "api_key": self.api_key,
                "naics_code": naics,
                "page_number": str(page),
                "is_active": "true"
            })
            res = self._extract_results(d)
            if not res:
                logger.info(f"No more results at page {page}, stopping pagination.")
                break
            logger.info(f"Found {len(res)} tenders on page {page}")
            for it in res:
                if isinstance(it, dict):
                    yield it
            page += 1

    def fetch_documents(self, item: Dict[str, Any]) -> List[Dict[str, Any]]:
        oid = item.get("opportunity_id") or item.get("key") or item.get("solicitation_number")
        if oid:
            d = self._extract_results(self.http_client.get_json("https://www.highergov.com/api-external/document/",
                                                                {"api_key": self.api_key, "opportunity_id": oid}))
            if d: return d
        dp = item.get("document_path")
        if isinstance(dp, str) and dp.strip():
            dp = dp.strip()
            if dp.startswith("http"): url, pr = dp, {"api_key": self.api_key}
            elif dp.startswith("/"): url, pr = f"https://www.highergov.com{dp}", {"api_key": self.api_key}
            else: url, pr = "https://www.highergov.com/api-external/document/", {"api_key": self.api_key, "document_path": dp}
            d = self._extract_results(self.http_client.get_json(url, pr))
            if d: return d
        for k in ["documents", "attachments", "files"]:
            if isinstance(item.get(k), list) and item[k]: return item[k]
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
        topics, cursor = set(), None
        for _ in range(2):
            try:
                kw = {"channel": self.channel_id, "limit": 200}
                if cursor: kw["cursor"] = cursor
                res = self.client.conversations_history(**kw)
                for msg in res.get("messages", []):
                    m = re.match(r'Topic\s*:\s*(.+?)(?:\s*\||$)', msg.get("text") or "")
                    if m:
                        n = DataCleaner.normalize_text(m.group(1))
                        if len(n) >= 30: topics.add(n[:160])
                cursor = (res.get("response_metadata") or {}).get("next_cursor")
                if not cursor: break
            except SlackApiError as e:
                logger.warning(f"Channel history unavailable (add 'channels:history' scope): {e}")
                break
            except Exception as e:
                logger.warning(f"Channel history read failed: {e}")
                break
        return topics

    def _call_with_retry(self, func: Callable, **kw):
        for attempt in range(3):
            try:
                return func(**kw)
            except SlackApiError as e:
                st = getattr(e.response, "status_code", None)
                if attempt < 2 and st == 429:
                    try: wait = int((getattr(e.response, "headers", None) or {}).get("retry-after", 3) or 3)
                    except (TypeError, ValueError): wait = 3
                    logger.warning(f"Slack rate limited; waiting {wait}s.")
                    time.sleep(min(wait, 30) + 1)
                    continue
                if attempt < 2 and st in (500, 502, 503, 504):
                    time.sleep(2 * (attempt + 1))
                    continue
                logger.error(f"Slack call failed permanently: {e}")
                return None
            except Exception as e:
                logger.error(f"Unexpected Slack error: {e}")
                return None
        return None

    def _safe_message(self, text: str, thread_ts: Optional[str] = None, unfurl: bool = True) -> Optional[str]:
        kw = {"channel": self.channel_id, "text": text, "username": self.sender_name,
              "unfurl_links": unfurl, "unfurl_media": unfurl}
        if thread_ts: kw["thread_ts"] = thread_ts
        res = self._call_with_retry(self.client.chat_postMessage, **kw)
        if res: time.sleep(1)
        return res.get("ts") if res else None

    def post_tender(self, item, highergov_link, hg_client, on_main_posted=None, relevance_reasons=None) -> bool:
        title = DataCleaner.display_text(item.get("title")) or "Tender Opportunity"
        display_title = title[:300] + ("..." if len(title) > 300 else "")
        agency = DataCleaner.clean_agency(item)
        summary = DataCleaner.clean_summary(item)
        location = DataCleaner.clean_location(item)
        contact = DataCleaner.clean_contact(item)
        due = DataCleaner.clean_due_date(item)
        sol = DataCleaner.clean_solicitation_id(item)
        est = DataCleaner.clean_est_value(item)
        nt = item.get("type") or item.get("notice_type")
        nt = str(nt).upper() if DataCleaner.is_valid(nt) else None
        extras = DataCleaner.get_enrichment_data(item)

        topic_part = f"Topic : {agency} — {display_title}" if agency else f"Topic : {display_title}"
        tail = []
        if location: tail.append(f"Location : {location}")
        if contact: tail.append(f"Contact: {contact}")
        if est: tail.append(f"AI Estimated Budget : {est}")
        if due: tail.append(f"Due Date : {due}")
        if self.include_extras:
            if sol: tail.append(f"Solicitation ID : {sol}")
            if nt: tail.append(f"Type : {nt}")
            if "Set-Aside" in extras: tail.append(f"Set-Aside : {extras['Set-Aside']}")
            if "Category" in extras: tail.append(f"Category : {extras['Category']}")
        if relevance_reasons:
            tail.append(f"Match : {'; '.join(relevance_reasons[:3])}")

        if summary:
            overhead = len(topic_part) + sum(len(p) + 3 for p in tail) + 3 + len("Summary : ")
            room = 3940 - overhead
            if room < 150:
                summary = None
            elif len(summary) > room:
                summary = summary[:room - 4].rsplit(' ', 1)[0] + "..."

        parts = [topic_part]
        if summary: parts.append(f"Summary : {summary}")
        parts.extend(tail)
        text = " | ".join(parts)
        if len(text) > 3950: text = text[:3947] + "..."

        parent_ts = self._safe_message(text)
        if not parent_ts: return False
        if on_main_posted:
            try: on_main_posted()
            except Exception as e: logger.critical(f"Immediate state commit failed: {e}")

        docs = hg_client.fetch_documents(item)[:self.max_docs]
        fallback = []
        for doc in docs:
            if not isinstance(doc, dict): continue
            fu = doc.get("download_url") or doc.get("url") or doc.get("file_url")
            fn = str(doc.get("file_name") or doc.get("title") or doc.get("name") or "Tender_Document.pdf")[:100]
            if not fu: continue
            fb = self.http_client.get_bytes_safe(fu, api_key=self.api_key)
            if not fb:
                fallback.append(f"<{fu}|{fn}>")
                continue
            res = self._call_with_retry(self.client.files_upload_v2, channel=self.channel_id,
                                        thread_ts=parent_ts, filename=fn, content=fb, title=fn)
            if res: time.sleep(1)
            else: fallback.append(f"<{fu}|{fn}>")
        reply = []
        if fallback: reply.append("Attached Documents: " + ", ".join(fallback[:5]))
        reply.append(f"HigherGov Tender Link: {highergov_link}")
        self._safe_message(" | ".join(reply), thread_ts=parent_ts, unfurl=False)
        return True

# ==============================================================================
# 6. ORCHESTRATOR (with Smart Skip)
# ==============================================================================
class RelevanceScorer:
    _SCOPE_RE = re.compile(r'\b(?:' + '|'.join(re.escape(p) for p in Config.SCOPE_PHRASES) + r')\b', re.I)
    _EXCLUDE_RE = re.compile(r'\b(?:' + '|'.join(re.escape(p) for p in Config.EXCLUDE_PHRASES) + r')\b', re.I)

    @staticmethod
    def scope_gate(item: Dict[str, Any]) -> tuple[bool, Optional[str], Optional[str]]:
        title = DataCleaner.display_text(item.get("title")).lower()
        body = DataCleaner.display_text(item.get("description") or item.get("synopsis") or item.get("summary") or "").lower()
        text = f"{title} {body}"
        if RelevanceScorer._EXCLUDE_RE.search(text):
            return False, None, "excluded scope"
        m = RelevanceScorer._SCOPE_RE.search(text)
        if m: return True, m.group(0), None
        return False, None, None

    @staticmethod
    def location_state(loc: Optional[str]) -> Optional[str]:
        if not loc: return None
        ll = loc.lower()
        for t, s in [("new york", "NY"), ("ny", "NY"), ("new jersey", "NJ"), ("nj", "NJ"), ("pennsylvania", "PA"), ("pa", "PA")]:
            if re.search(rf'\b{re.escape(t)}\b', ll): return s
        return None

    @staticmethod
    def budget_match(item: Dict[str, Any]) -> tuple[bool, Optional[float]]:
        def parse(v):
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
        mn = parse(item.get("estimated_value_min") or item.get("award_amount_min") or item.get("budget_min"))
        mx = parse(item.get("estimated_value_max") or item.get("award_amount_max") or item.get("budget_max"))
        if mn is not None and mx is not None:
            return (mx >= Config.MIN_BUDGET and mn <= Config.MAX_BUDGET), (mn + mx) / 2
        val = parse(item.get("estimated_value") or item.get("award_amount") or item.get("value") or item.get("potential_value"))
        if val is not None:
            return (Config.MIN_BUDGET <= val <= Config.MAX_BUDGET), val
        return False, None

    @staticmethod
    def is_within_deadline_window(item: Dict[str, Any]) -> bool:
        raw = item.get("response_deadline") or item.get("due_date") or item.get("deadline_date") or item.get("close_date")
        if not raw: return True
        dt = DataCleaner.parse_date(raw)
        if not dt: return True
        return (dt - datetime.now(timezone.utc)).days <= Config.MAX_DAYS_UNTIL_DEADLINE

    @staticmethod
    def calculate_score(item: Dict[str, Any]) -> tuple[int, List[str], bool]:
        score, reasons, hard_reject = 0, [], False
        in_range, budget_val = RelevanceScorer.budget_match(item)
        if budget_val is not None:
            if in_range:
                score += 2
                reasons.append(f"Budget ${budget_val:,.0f} in range")
            else:
                hard_reject = True
                reasons.append(f"Budget ${budget_val:,.0f} out of range")
        loc = DataCleaner.clean_location(item)
        st = RelevanceScorer.location_state(loc)
        if st in ("NY", "NJ", "PA"):
            m = re.search(r'\b(?:' + '|'.join(re.escape(c.lower()) for c, s in Config.CITY_STATE.items() if s == st) + r')\b', (loc or "").lower())
            if m:
                score += 2
                reasons.append(f"Priority city: {m.group(0).title()}")
            else:
                score += 1
                reasons.append("NY/NJ/PA region")
        agency = DataCleaner.clean_agency(item)
        if agency:
            al = agency.lower()
            for pa in Config.PRIORITY_AGENCIES:
                if pa.lower() in al:
                    score += 1
                    reasons.append(f"Agency: {pa}")
                    break
        return score, reasons, hard_reject

def main():
    logger.info(f"=== BUILD {BUILD_TAG} START ===")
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
    logger.info(f"Quota: State/Local={sl_cap}, Federal={fed_cap} (federal needs score>={config.FEDERAL_MIN_SCORE})")
    logger.info(f"Deadline window: max {config.MAX_DAYS_UNTIL_DEADLINE} days; budget ${config.MIN_BUDGET:,}-${config.MAX_BUDGET:,}")
    logger.info(f"Deep pagination: scanning up to {config.MAX_PAGES_TO_FETCH} pages per NAICS code")

    http_client = state_store = None
    collected = 0
    posted = {"State/Local": 0, "Federal": 0}
    stats = {"posted": 0, "duplicate_skipped": 0, "slack_duplicate_skipped": 0, "expired_skipped": 0,
             "out_of_budget": 0, "out_of_scope": 0, "no_tech_scope": 0, "low_relevance_skipped": 0,
             "federal_low_match": 0, "unidentifiable": 0, "deadline_too_far": 0, "pages_scanned": 0}
    abort = False

    try:
        http_client = ResilientHttpClient(config.REQUEST_TIMEOUT, config.MAX_FILE_SIZE_MB)
        state_store = StateStore(config.STATE_DB_PATH)
        hg = HigherGovClient(http_client, config.HIGHERGOV_API_KEY)
        slack = SlackService(config.SLACK_BOT_TOKEN, config.SLACK_CHANNEL_ID, config.SENDER_NAME,
                             http_client, config.HIGHERGOV_API_KEY, config.MAX_DOCS_PER_TENDER, config.INCLUDE_EXTRA_FIELDS)

        known = state_store.count()
        logger.info(f"State loaded: {known} known aliases.")
        if known == 0:
            logger.warning("State DB EMPTY. If not first run, storage is ephemeral.")
        slack_topics = slack.recent_topic_set()
        logger.info(f"Channel memory loaded: {len(slack_topics)} recent topics.")
        in_run = set()

        for naics in config.NAICS_CODES:
            if abort or collected >= n: break
            for endpoint, source in [(HigherGovClient.STATE_LOCAL_URL, "State/Local"),
                                     (HigherGovClient.FEDERAL_URL, "Federal")]:
                if abort or collected >= n: break
                cap = sl_cap if source == "State/Local" else fed_cap
                if cap == 0: continue
                
                # Smart skip counters for this NAICS/endpoint combo
                consec_dup = 0
                consec_reject = 0
                
                logger.info(f"Scanning {source} NAICS {naics} (up to {config.MAX_PAGES_TO_FETCH} pages)")
                
                for item in hg.stream_opportunities(naics, endpoint, config.MAX_PAGES_TO_FETCH):
                    stats["pages_scanned"] += 1
                    if collected >= n or posted[source] >= cap or abort: break
                    if http_client.unhealthy():
                        logger.critical("Stopping: HigherGov unreachable or auth failed.")
                        abort = True
                        break
                    try:
                        cands = DataCleaner.get_candidate_ids(item)
                        if not cands:
                            stats["unidentifiable"] += 1
                            continue
                        
                        if any(c in in_run for c in cands) or state_store.is_seen_any(cands):
                            stats["duplicate_skipped"] += 1
                            consec_dup += 1
                            consec_reject = 0  # Reset rejection counter
                            if consec_dup >= config.MAX_CONSECUTIVE_DUPLICATES:
                                logger.info(f"{consec_dup} consecutive duplicates; skipping to next NAICS.")
                                break  # Break to next NAICS
                            continue
                        
                        consec_dup = 0  # Reset duplicate counter
                        
                        variants = [DataCleaner.normalize_text(t) for t in [DataCleaner.display_text(item.get("title")),
                                                                             f"{DataCleaner.clean_agency(item) or ''} {DataCleaner.display_text(item.get('title'))}"]
                                    if len(DataCleaner.normalize_text(t)) >= 30]
                        if variants and any(v in slack_topics for v in variants):
                            stats["slack_duplicate_skipped"] += 1
                            in_run.update(cands)
                            state_store.mark_seen(cands)
                            continue
                        
                        if DataCleaner.is_expired(item):
                            in_run.update(cands)
                            state_store.mark_seen(cands)
                            stats["expired_skipped"] += 1
                            continue
                        
                        if not RelevanceScorer.is_within_deadline_window(item):
                            stats["deadline_too_far"] += 1
                            in_run.update(cands)
                            state_store.mark_seen(cands)
                            continue
                        
                        passes, kw, ex = RelevanceScorer.scope_gate(item)
                        if ex:
                            stats["out_of_scope"] += 1
                            in_run.update(cands)
                            state_store.mark_seen(cands)
                            consec_reject += 1
                            if consec_reject >= config.MAX_CONSECUTIVE_REJECTIONS:
                                logger.info(f"{consec_reject} consecutive rejections; skipping to next NAICS.")
                                break
                            continue
                        
                        if not passes:
                            stats["no_tech_scope"] += 1
                            in_run.update(cands)
                            state_store.mark_seen(cands)
                            consec_reject += 1
                            if consec_reject >= config.MAX_CONSECUTIVE_REJECTIONS:
                                logger.info(f"{consec_reject} consecutive rejections; skipping to next NAICS.")
                                break
                            continue
                        
                        score, reasons, hard_reject = RelevanceScorer.calculate_score(item)
                        if hard_reject:
                            stats["out_of_budget"] += 1
                            consec_reject += 1
                            if consec_reject >= config.MAX_CONSECUTIVE_REJECTIONS:
                                logger.info(f"{consec_reject} consecutive rejections; skipping to next NAICS.")
                                break
                            continue
                        
                        if source == "Federal" and score < config.FEDERAL_MIN_SCORE:
                            stats["federal_low_match"] += 1
                            in_run.update(cands)
                            state_store.mark_seen(cands)
                            consec_reject += 1
                            if consec_reject >= config.MAX_CONSECUTIVE_REJECTIONS:
                                logger.info(f"{consec_reject} consecutive rejections; skipping to next NAICS.")
                                break
                            continue
                        
                        if score < config.MIN_RELEVANCE_SCORE:
                            stats["low_relevance_skipped"] += 1
                            consec_reject += 1
                            if consec_reject >= config.MAX_CONSECUTIVE_REJECTIONS:
                                logger.info(f"{consec_reject} consecutive rejections; skipping to next NAICS.")
                                break
                            continue
                        
                        # Reset counters on successful match
                        consec_reject = 0
                        
                        reasons = [f"Scope: {kw}"] + reasons
                        link = DataCleaner.build_highergov_url(item)
                        committed = {"done": False}
                        def _commit(c=cands):
                            if not committed["done"]:
                                in_run.update(c)
                                state_store.mark_seen(c)
                                committed["done"] = True
                        if slack.post_tender(item, link, hg, on_main_posted=_commit, relevance_reasons=reasons):
                            _commit()
                            slack_topics.update(variants)
                            collected += 1
                            posted[source] += 1
                            stats["posted"] += 1
                            logger.info(f"✅ Posted [{source}] (score {score}/5): {str(item.get('title',''))[:60]}")
                    except Exception as e:
                        logger.error(f"Item processing failed (skipping): {e}")
                        continue

        logger.info(f"✅ Run complete. Stats: {stats}")
        logger.info(f"Source split: State/Local={posted['State/Local']}, Federal={posted['Federal']}")

        if http_client.auth_failed:
            link = "GitHub repo → Settings → Secrets and variables → Actions → HIGHERGOV_API_KEY"
            alert = (f"🚨 CRITICAL: HigherGov API key EXPIRED or INVALID — collection stopped.\n"
                     f"Fix in 15 seconds:\n1) Get your new key from HigherGov\n"
                     f"2) Update it here: {link}\n3) Re-run this workflow.")
            slack._safe_message(alert)
            logger.critical("Expired-key alert posted to Slack.")
    except Exception as e:
        logger.critical(f"Fatal run error: {e}")
    finally:
        logger.info(f"Run stats at exit: {stats}")
        if state_store: state_store.close()
        if http_client: http_client.session.close()

if __name__ == "__main__":
    main()
