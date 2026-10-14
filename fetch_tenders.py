"""
HigherGov Tender to Slack Notifier (v10.6 - Profile-Targeted Collection)
Target: Small business, $50K-$800K contracts, NYC/NJ/PA focus, Gov/Edu/Healthcare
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
from typing import Optional, List, Dict, Any, Generator, Callable, Set
from urllib.parse import quote_plus

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

BUILD_TAG = "v10.6-profile-targeted"

# ==============================================================================
# 1. CONFIGURATION + BUSINESS PROFILE
# ==============================================================================
def _env_int(name: str, default: int) -> int:
    try:
        return int(str(os.getenv(name, "")).strip() or default)
    except (TypeError, ValueError):
        return default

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

    # BUSINESS PROFILE - Small Business Targeting
    MIN_BUDGET: int = 50000      # $50K minimum
    MAX_BUDGET: int = 800000     # $800K maximum
    PRIORITY_CITIES: List[str] = [
        # Queens (Primary Focus)
        "Jackson Heights", "Elmhurst", "Woodside", "East Elmhurst", "Corona",
        "Sunnyside", "Rego Park", "Maspeth", "Astoria", "Flushing",
        "Forest Hills", "Ridgewood", "Long Island City", "Bayside", "Jamaica",
        # Brooklyn
        "Greenpoint", "Williamsburg", "Bedford-Stuyvesant", "Crown Heights",
        "Bay Ridge", "Park Slope", "Coney Island", "Brooklyn Heights", "DUMBO",
        "Bushwick",
        # Manhattan
        "Upper East Side", "Midtown Manhattan", "Harlem", "East Village",
        "Upper West Side", "Greenwich Village", "SoHo", "Washington Heights",
        "Financial District", "Inwood",
        # Bronx
        "Mott Haven", "South Bronx", "Fordham", "Riverdale", "Pelham Bay",
        "Throggs Neck",
        # New Jersey
        "Weehawken", "West New York", "Hoboken", "Union City", "North Bergen",
        "Fort Lee", "Jersey City", "Secaucus", "Hackensack", "Bayonne",
        "Kearny", "Harrison", "Belleville", "Passaic", "Newark", "Nutley",
        "Bloomfield", "Clifton", "East Orange", "Montclair", "Elizabeth",
        "Orange", "West Orange", "Paterson", "Verona", "South Orange",
        "Maplewood", "Caldwell", "Millburn", "Livingston", "Edison",
        "New Brunswick", "Trenton", "Camden", "Atlantic City",
        # Other NY
        "Whitestone", "Great Neck", "Mount Vernon", "New Rochelle", "Yonkers",
        "Mineola", "Garden City", "White Plains", "Poughkeepsie", "Kingston",
        "Albany", "Troy", "Binghamton", "Schenectady", "Utica", "Syracuse",
        # Pennsylvania
        "Easton", "Bethlehem", "Allentown", "Norristown", "Chester", "Scranton",
        "Wilkes-Barre", "Reading", "Lancaster", "York", "Harrisburg", "Philadelphia"
    ]
    PRIORITY_AGENCIES: List[str] = [
        "State", "Federal", "Education", "School", "University", "College",
        "Health", "Hospital", "Medical", "Department of Health", "DOH",
        "Board of Education", "Public Schools", "Community College"
    ]
    MIN_RELEVANCE_SCORE: int = 2  # Minimum score to collect (0-5 scale)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger(__name__)

# ==============================================================================
# 2. RELEVANCE SCORING ENGINE
# ==============================================================================
class RelevanceScorer:
    @staticmethod
    def calculate_score(item: Dict[str, Any]) -> tuple[int, List[str]]:
        """
        Score 0-5 based on profile match.
        Returns: (score, list of reasons)
        """
        score = 0
        reasons = []

        # 1. Budget Match (0-2 points)
        budget = RelevanceScorer._extract_budget(item)
        if budget:
            if Config.MIN_BUDGET <= budget <= Config.MAX_BUDGET:
                score += 2
                reasons.append(f"💰 Budget ${budget:,} in range")
            elif budget < Config.MIN_BUDGET:
                reasons.append(f"⚠️ Budget ${budget:,} too low")
            else:
                reasons.append(f"⚠️ Budget ${budget:,} too high")

        # 2. Geographic Match (0-2 points)
        location = DataCleaner.clean_location(item)
        if location:
            loc_lower = location.lower()
            for city in Config.PRIORITY_CITIES:
                if city.lower() in loc_lower:
                    score += 2
                    reasons.append(f"📍 Priority city: {city}")
                    break
            else:
                # Check if it's at least in NY/NJ/PA
                if any(state in loc_lower for state in ["new york", "ny", "new jersey", "nj", "pennsylvania", "pa"]):
                    score += 1
                    reasons.append("📍 NY/NJ/PA region")

        # 3. Agency Type Match (0-1 point)
        agency = DataCleaner.clean_agency(item)
        if agency:
            agency_lower = agency.lower()
            for priority_agency in Config.PRIORITY_AGENCIES:
                if priority_agency.lower() in agency_lower:
                    score += 1
                    reasons.append(f"🏛️ Priority agency: {priority_agency}")
                    break

        return score, reasons

    @staticmethod
    def _extract_budget(item: Dict[str, Any]) -> Optional[float]:
        """Extract numeric budget from various fields."""
        val = item.get("estimated_value") or item.get("award_amount") or item.get("value") or item.get("potential_value")
        if not val:
            return None
        try:
            if isinstance(val, (int, float)):
                return float(val)
            clean_val = str(val).replace("$", "").replace(",", "").strip()
            num = float(clean_val)
            return num if num > 0 else None
        except (ValueError, TypeError):
            return None

# ==============================================================================
# 3. STATE MANAGEMENT (Unchanged from v10.5)
# ==============================================================================
class StateStore:
    def __init__(self, db_path: str):
        self.db_path = db_path
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        try:
            self._connect_and_init()
            self.count()
        except sqlite3.DatabaseError:
            logger.warning("State DB corrupted; quarantining and rebuilding fresh.")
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
        cursor = self.conn.execute("SELECT COUNT(*) FROM seen_ids")
        return cursor.fetchone()[0]

    def is_seen_any(self, ids: List[str]) -> bool:
        if not ids: return False
        placeholders = ",".join("?" * len(ids))
        try:
            cursor = self.conn.execute(f"SELECT 1 FROM seen_ids WHERE id IN ({placeholders}) LIMIT 1", ids)
            return cursor.fetchone() is not None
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
        except Exception:
            pass

# ==============================================================================
# 4. DATA CLEANING (Unchanged from v10.5)
# ==============================================================================
class DataCleaner:
    INVALID_VALUES = {
        "none", "n/a", "null", "", "not provided", "not disclosed", "not specified",
        "unknown", "solicitation", "rfp", "ifb", "rfq", "notice",
        "tbd", "tba", "to be determined", "to be announced"
    }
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
        clean = html.unescape(clean)
        return re.sub(r'\s+', ' ', clean).strip()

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
                seen_set.add(cid)
                candidates.append(cid)

        for key in ["opportunity_id", "key", "solicitation_number", "highergov_id", "notice_id"]:
            val = item.get(key)
            if DataCleaner.is_valid(val):
                raw = str(val).strip()
                add(raw); add(raw.lower())
                add(f"id:{raw}"); add(f"id:{raw.lower()}")

        url = DataCleaner.build_highergov_url(item)
        title = DataCleaner.display_text(item.get("title"))

        if url != DataCleaner.BASE_URL:
            add(f"url:{hashlib.md5(url.encode('utf-8')).hexdigest()}")
            add(hashlib.md5(f"{url}|{title}".encode('utf-8')).hexdigest())

        norm_title = DataCleaner.normalize_text(title)

        if title:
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
        if isinstance(raw, (int, float)): return DataCleaner._from_epoch(float(raw))
        s = str(raw).strip()
        if not s: return None
        if s.isdigit() and len(s) in (10, 13): return DataCleaner._from_epoch(float(s))
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
        for fmt in DataCleaner.DATE_FORMATS:
            try:
                return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
        return None

    @staticmethod
    def is_expired(item: Dict[str, Any]) -> bool:
        raw_date = item.get("response_deadline") or item.get("due_date") or item.get("deadline_date") or item.get("close_date")
        dt = DataCleaner.parse_date(raw_date)
        if dt is None: return False
        return dt < datetime.now(timezone.utc)

    @staticmethod
    def slugify(text: str) -> str:
        text = re.sub(r'[^\w\s-]', '', str(text)).strip().lower()
        return re.sub(r'[-\s]+', '-', text)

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
            valid_parts = [DataCleaner.display_text(p) for p in parts if DataCleaner.is_valid(p)]
            if valid_parts: return ", ".join(valid_parts)
        elif DataCleaner.is_valid(loc): return DataCleaner.display_text(loc)
        parts = [item.get("city") or item.get("pop_city"), item.get("state") or item.get("pop_state")]
        valid_parts = [DataCleaner.display_text(p) for p in parts if DataCleaner.is_valid(p)]
        return ", ".join(valid_parts) if valid_parts else None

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
                    elif isinstance(v, (dict, list)):
                        stack.append((v, depth + 1))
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
        identity = "
