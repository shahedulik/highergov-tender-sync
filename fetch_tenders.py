"""
Shahedul Islam
"""

import os
import re
import time
import json
import ast
import logging
import sqlite3
import hashlib
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any, Generator
from urllib.parse import quote_plus

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

# ==============================================================================
# 1. CONFIGURATION (Crash-Safe Env Parsing)
# ==============================================================================
def _env_int(name: str, default: int) -> int:
    """Safely parse integer env vars; never crash on malformed input."""
    try:
        return int(str(os.getenv(name, "")).strip() or default)
    except (TypeError, ValueError):
        return default

class Config:
    HIGHERGOV_API_KEY: str = os.getenv("HIGHERGOV_API_KEY", "").strip()
    SLACK_BOT_TOKEN: str = os.getenv("SLACK_BOT_TOKEN", "").strip()
    SLACK_CHANNEL_ID: str = os.getenv("SLACK_CHANNEL_ID", "").strip()
    SENDER_NAME: str = os.getenv("SENDER_NAME", "Shahedul Islam")
    
    MAX_TENDERS_PER_RUN: int = _env_int("MAX_TENDERS_PER_RUN", 10)
    NAICS_CODES: List[str] = [c.strip() for c in os.getenv("NAICS_CODES", "541511,541512,541519,423430,518210,541430,541810,512191,711510,541611,561110,561499,611430,611710,813410,722310,424410,423990,424990,523930").split(",") if c.strip()]
    
    STATE_DB_PATH: str = os.getenv("STATE_DB_PATH", "seen_ids.db")
    REQUEST_TIMEOUT: int = _env_int("REQUEST_TIMEOUT", 15)
    MAX_FILE_SIZE_MB: int = _env_int("MAX_FILE_SIZE_MB", 50)
    MAX_PAGES_TO_FETCH: int = _env_int("MAX_PAGES_TO_FETCH", 5)
    MAX_DOCS_PER_TENDER: int = 10

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger(__name__)

# ==============================================================================
# 2. STATE MANAGEMENT (SQLite - Path-Safe, WAL-Fallback, Immediate Persistence)
# ==============================================================================
class StateStore:
    def __init__(self, db_path: str):
        self.db_path = db_path
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self.conn = sqlite3.connect(self.db_path, timeout=10.0)
        try:
            self.conn.execute("PRAGMA journal_mode=WAL;")
        except sqlite3.DatabaseError:
            logger.warning("WAL mode unavailable; using default journal mode.")
        self.conn.execute("PRAGMA busy_timeout=5000;")
        self.conn.execute("CREATE TABLE IF NOT EXISTS seen_ids (id TEXT PRIMARY KEY)")
        self.conn.commit()

    def is_seen(self, item_id: str) -> bool:
        cursor = self.conn.execute("SELECT 1 FROM seen_ids WHERE id = ?", (item_id,))
        return cursor.fetchone() is not None

    def mark_seen(self, item_ids: List[str]):
        if not item_ids: return
        self.conn.executemany("INSERT OR IGNORE INTO seen_ids (id) VALUES (?)", [(i,) for i in item_ids])
        self.conn.commit()

    def close(self):
        try: self.conn.close()
        except Exception: pass

# ==============================================================================
# 3. STRICT DATA CLEANING (Universal Date Parsing, Iterative Scanning)
# ==============================================================================
class DataCleaner:
    INVALID_VALUES = {
        "none", "n/a", "null", "", "not provided", "not disclosed", "not specified",
        "unknown", "solicitation", "rfp", "ifb", "rfq", "notice",
        "tbd", "tba", "to be determined", "to be announced"
    }
    DATE_FORMATS = ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%m/%d/%Y", "%m/%d/%Y %H:%M", "%d-%b-%Y")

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
    def _from_epoch(value: float) -> Optional[datetime]:
        try:
            ts = value / 1000.0 if value > 1e11 else value
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None

    @staticmethod
    def parse_date(raw: Any) -> Optional[datetime]:
        """Universal parser: ISO, epoch sec/ms, and common US formats. Always tz-aware (UTC)."""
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
        if dt is None: return False  # Never drop data we cannot parse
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

        return f"https://www.highergov.com/contract-opportunity/?search={quote_plus(str(title))}" if title else "https://www.highergov.com/contract-opportunity/"

    @staticmethod
    def get_opp_id(item: Dict[str, Any]) -> Optional[str]:
        for key in ["opportunity_id", "key", "solicitation_number", "highergov_id"]:
            val = item.get(key)
            if DataCleaner.is_valid(val): return str(val).strip()
        url = DataCleaner.build_highergov_url(item)
        title = str(item.get("title", "")).strip()
        if url != "https://www.highergov.com/contract-opportunity/":
            return hashlib.md5(f"{url}|{title}".encode('utf-8')).hexdigest()
        return None

    @staticmethod
    def clean_agency(item: Dict[str, Any]) -> Optional[str]:
        agency = item.get("agency_name") or item.get("agency") or item.get("department") or item.get("posted_agency") or item.get("buyer_name")
        if isinstance(agency, dict): agency = agency.get("name") or agency.get("agency_name")
        return str(agency).strip() if DataCleaner.is_valid(agency) else None

    @staticmethod
    def clean_location(item: Dict[str, Any]) -> Optional[str]:
        loc = item.get("place_of_performance") or item.get("pop_location") or item.get("location")
        if isinstance(loc, list) and loc and isinstance(loc[0], dict): loc = loc[0]
        if isinstance(loc, dict):
            parts = [loc.get("city"), loc.get("state"), loc.get("country")]
            valid_parts = [str(p).strip() for p in parts if DataCleaner.is_valid(p)]
            if valid_parts: return ", ".join(valid_parts)
        elif DataCleaner.is_valid(loc): return str(loc).strip()
        parts = [item.get("city") or item.get("pop_city"), item.get("state") or item.get("pop_state")]
        valid_parts = [str(p).strip() for p in parts if DataCleaner.is_valid(p)]
        return ", ".join(valid_parts) if valid_parts else None

    @staticmethod
    def clean_contact(item: Dict[str, Any]) -> Optional[str]:
        email_pattern = re.compile(r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}')
        phone_pattern = re.compile(r'(?:\+?\d{1,3}[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}')
        name, email, phone = None, None, None

        for k in ["primary_contact_name", "contact_name", "point_of_contact_name"]:
            val = item.get(k)
            if DataCleaner.is_valid(val) and not str(val).strip().startswith("{"):
                name = str(val).strip()
                break

        # Iterative, depth-capped traversal (no RecursionError, scans lists too)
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
                if DataCleaner.is_valid(d_name) and not str(d_name).startswith("{"): name = str(d_name).strip()

        parts = []
        if name and len(name) < 100: parts.append(name)
        if email: parts.append(f"({email})")
        if phone: parts.append(f"[{phone}]")
        return " ".join(parts) if parts else None

    @staticmethod
    def clean_due_date(item: Dict[str, Any]) -> Optional[str]:
        raw_date = item.get("response_deadline") or item.get("due_date") or item.get("deadline_date") or item.get("close_date")
        if not DataCleaner.is_valid(raw_date): return None
        dt = DataCleaner.parse_date(raw_date)
        if dt: return dt.strftime("%d-%b-%Y")
        return str(raw_date)[:10]

    @staticmethod
    def clean_summary(item: Dict[str, Any]) -> Optional[str]:
        candidates = [item.get("description"), item.get("synopsis"), item.get("summary"), item.get("scope")]
        title = str(item.get("title", "")).strip().lower()
        for raw in candidates:
            if not DataCleaner.is_valid(raw): continue
            clean_text = re.sub(r'<[^>]+>', '', str(raw))
            clean_text = re.sub(r'\s+', ' ', clean_text).strip()
            if len(clean_text) < 20: continue
            lower_text = clean_text.lower()
            if lower_text in DataCleaner.INVALID_VALUES or lower_text == title: continue
            if any(p in lower_text for p in ["this is a solicitation", "see attached", "refer to attached"]): continue
            return clean_text[:250].rsplit(' ', 1)[0] + "..." if len(clean_text) > 250 else clean_text
        return None

    @staticmethod
    def clean_solicitation_id(item: Dict[str, Any]) -> Optional[str]:
        sol = item.get("solicitation_number") or item.get("solicitation_id") or item.get("notice_id")
        return str(sol).strip() if DataCleaner.is_valid(sol) else None

    @staticmethod
    def clean_est_value(item: Dict[str, Any]) -> Optional[str]:
        val = item.get("estimated_value") or item.get("award_amount") or item.get("value") or item.get("potential_value")
        if not DataCleaner.is_valid(val): return None
        try:
            clean_val = str(val).replace("$", "").replace(",", "").strip()
            num = float(clean_val)
            if num > 0: return f"${num:,.2f}"
        except (ValueError, TypeError): return str(val)
        return None

    @staticmethod
    def get_enrichment_data(item: Dict[str, Any]) -> Dict[str, str]:
        extras = {}
        set_aside = item.get("set_aside") or item.get("type_of_set_aside")
        if DataCleaner.is_valid(set_aside) and str(set_aside).lower() != "unrestricted":
            extras["Set-Aside"] = str(set_aside).strip()
        category = item.get("naics_title") or item.get("naics_description") or item.get("category")
        if DataCleaner.is_valid(category): extras["Category"] = str(category).strip()
        posted = DataCleaner.parse_date(item.get("posted_date") or item.get("date_posted"))
        if posted: extras["Posted"] = posted.strftime("%d-%b-%Y")
        return extras

# ==============================================================================
# 4. UNIFIED RESILIENT HTTP CLIENT (Bounded Downloads, JSON-Safe)
# ==============================================================================
class ResilientHttpClient:
    def __init__(self, timeout: int = 15, max_file_size_mb: int = 50):
        self.timeout = timeout
        self.max_file_size_mb = max_file_size_mb
        self.session = self._create_session()

    def _create_session(self) -> requests.Session:
        session = requests.Session()
        retry = Retry(total=3, backoff_factor=2, status_forcelist=[429, 500, 502, 503, 504])
        adapter = HTTPAdapter(max_retries=retry)
        session.mount('http://', adapter)
        session.mount('https://', adapter)
        return session

    def get_json(self, url: str, params: Dict[str, Any] = None) -> Dict[str, Any]:
        try:
            response = self.session.get(url, params=params, timeout=self.timeout)
            response.raise_for_status()
            return response.json()
        except (requests.exceptions.RequestException, ValueError) as e:
            logger.error(f"HTTP GET failed for {url}: {e}")
            return {}

    def get_bytes_safe(self, url: str, api_key: str = None) -> Optional[bytes]:
        """Bounded streaming download: header check AND running byte counter."""
        try:
            params = {"api_key": api_key} if api_key and "highergov.com" in url else None
            max_bytes = self.max_file_size_mb * 1024 * 1024
            with self.session.get(url, params=params, stream=True, timeout=30) as response:
                response.raise_for_status()
                content_length = response.headers.get('content-length')
                if content_length and content_length.isdigit() and int(content_length) > max_bytes:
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

# ==============================================================================
# 5. API & SLACK SERVICES (Dual-Jurisdiction, Fully Guarded)
# ==============================================================================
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

    def stream_opportunities(self, naics_code: str, endpoint_url: str, source_type: str, max_pages: int) -> Generator[Dict[str, Any], None, None]:
        page = 1
        while page <= max_pages:
            params = {"api_key": self.api_key, "naics_code": naics_code, "page_number": str(page), "is_active": "true"}
            data = self.http_client.get_json(endpoint_url, params)
            results = self._extract_results(data)
            if not results: break
            for item in results:
                if isinstance(item, dict):
                    item['_source_type'] = source_type
                    yield item
            page += 1

    def fetch_documents(self, item: Dict[str, Any]) -> List[Dict[str, Any]]:
        # 1. Opportunity ID lookup
        opp_id = item.get("opportunity_id") or item.get("key") or item.get("solicitation_number")
        if opp_id:
            res = self.http_client.get_json("https://www.highergov.com/api-external/document/", params={"api_key": self.api_key, "opportunity_id": opp_id})
            docs = self._extract_results(res)
            if docs: return docs

        # 2. Direct document_path (restored branch)
        doc_path = item.get("document_path")
        if isinstance(doc_path, str) and doc_path.strip():
            doc_path = doc_path.strip()
            if doc_path.startswith("http"):
                url, params = doc_path, {"api_key": self.api_key}
            elif doc_path.startswith("/"):
                url, params = f"https://www.highergov.com{doc_path}", {"api_key": self.api_key}
            else:
                url, params = "https://www.highergov.com/api-external/document/", {"api_key": self.api_key, "document_path": doc_path}
            res = self.http_client.get_json(url, params)
            docs = self._extract_results(res)
            if docs: return docs

        # 3. Embedded arrays
        for key in ["documents", "attachments", "files"]:
            if isinstance(item.get(key), list) and item[key]: return item[key]
        return []

class SlackService:
    def __init__(self, token: str, channel_id: str, sender_name: str, http_client: ResilientHttpClient, api_key: str, max_docs: int):
        self.client = WebClient(token=token)
        self.channel_id = channel_id
        self.sender_name = sender_name
        self.http_client = http_client
        self.api_key = api_key
        self.max_docs = max_docs

    def _safe_message(self, text: str, thread_ts: Optional[str] = None) -> Optional[str]:
        """Single guarded entry point for ALL Slack messages. Never raises."""
        try:
            kwargs = {"channel": self.channel_id, "text": text, "username": self.sender_name}
            if thread_ts: kwargs["thread_ts"] = thread_ts
            res = self.client.chat_postMessage(**kwargs)
            time.sleep(1)
            return res.get("ts")
        except SlackApiError as e:
            logger.error(f"Slack message failed: {e}")
            return None
        except Exception as e:
            logger.error(f"Unexpected Slack error: {e}")
            return None

    def post_tender(self, item: Dict[str, Any], highergov_link: str, hg_client: HigherGovClient) -> bool:
        raw_title = item.get("title")
        title = str(raw_title).strip() if DataCleaner.is_valid(raw_title) else "Tender Opportunity"
        display_title = title[:300] + ("..." if len(title) > 300 else "")

        agency = DataCleaner.clean_agency(item)
        summary = DataCleaner.clean_summary(item)
        location = DataCleaner.clean_location(item)
        contact = DataCleaner.clean_contact(item)
        due_date = DataCleaner.clean_due_date(item)
        solicitation_id = DataCleaner.clean_solicitation_id(item)
        est_value = DataCleaner.clean_est_value(item)
        notice_type = item.get("type") or item.get("notice_type")
        notice_type = str(notice_type).upper() if DataCleaner.is_valid(notice_type) else None
        source_type = item.get("_source_type", "Unknown")
        extras = DataCleaner.get_enrichment_data(item)

        text = f"*📌 Topic:* *{agency}* — {display_title}" if agency else f"*📌 Topic:* {display_title}"
        if summary: text += f"\n*📝 Summary:* {summary}"

        meta_parts = [f"*🏛️ Source:* {source_type}"]
        if location: meta_parts.append(f"*📍 Location:* {location}")
        if due_date: meta_parts.append(f"*📅 Due Date:* {due_date}")
        if est_value: meta_parts.append(f"*💰 Est. Value:* {est_value}")
        if notice_type: meta_parts.append(f"*🏷️ Type:* {notice_type}")
        if "Set-Aside" in extras: meta_parts.append(f"*🎯 Set-Aside:* {extras['Set-Aside']}")
        if "Category" in extras: meta_parts.append(f"*📂 Category:* {extras['Category']}")
        if "Posted" in extras: meta_parts.append(f"*📢 Posted:* {extras['Posted']}")
        text += "\n" + " | ".join(meta_parts)

        if contact: text += f"\n*📞 Contact:* {contact}"
        if solicitation_id: text += f"\n*🆔 Solicitation ID:* {solicitation_id}"

        parent_ts = self._safe_message(text)
        if not parent_ts:
            return False

        # Zero-Disk I/O uploads, bounded doc count, guarded fallbacks
        docs_found = hg_client.fetch_documents(item)[:self.max_docs]
        fallback_links = []

        for doc in docs_found:
            if not isinstance(doc, dict): continue
            file_url = doc.get("download_url") or doc.get("url") or doc.get("file_url")
            file_name = doc.get("file_name") or doc.get("title") or doc.get("name") or "Tender_Document.pdf"
            if not file_url: continue
            file_bytes = self.http_client.get_bytes_safe(file_url, api_key=self.api_key)
            if not file_bytes:
                fallback_links.append(f"<{file_url}|{file_name}>")
                continue
            try:
                self.client.files_upload_v2(channel=self.channel_id, thread_ts=parent_ts, filename=str(file_name)[:100], content=file_bytes, title=str(file_name)[:100])
                time.sleep(1)
            except Exception as e:
                logger.warning(f"Upload failed for {file_name}: {e}")
                fallback_links.append(f"<{file_url}|{file_name}>")

        if fallback_links:
            self._safe_message("📄 *Attached Documents:* " + ", ".join(fallback_links[:5]), thread_ts=parent_ts)
        elif not docs_found:
            self._safe_message("📄 *Documents:* No attached files published.", thread_ts=parent_ts)

        self._safe_message(f"🔗 *HigherGov Link:* {highergov_link}", thread_ts=parent_ts)
        return True

# ==============================================================================
# 6. ORCHESTRATOR (In-Run Dedup, Immediate Persistence, Per-Item Isolation)
# ==============================================================================
def main():
    config = Config()
    if not config.HIGHERGOV_API_KEY or not config.SLACK_BOT_TOKEN:
        logger.error("Missing required environment variables: HIGHERGOV_API_KEY, SLACK_BOT_TOKEN")
        return
    if not config.NAICS_CODES:
        logger.error("No NAICS codes configured.")
        return

    http_client = None
    state_store = None
    collected_count = 0

    ENDPOINTS = [
        (HigherGovClient.FEDERAL_URL, "Federal"),
        (HigherGovClient.STATE_LOCAL_URL, "State/Local")
    ]

    try:
        http_client = ResilientHttpClient(timeout=config.REQUEST_TIMEOUT, max_file_size_mb=config.MAX_FILE_SIZE_MB)
        state_store = StateStore(config.STATE_DB_PATH)
        hg_client = HigherGovClient(http_client, config.HIGHERGOV_API_KEY)
        slack_service = SlackService(config.SLACK_BOT_TOKEN, config.SLACK_CHANNEL_ID, config.SENDER_NAME, http_client, config.HIGHERGOV_API_KEY, config.MAX_DOCS_PER_TENDER)

        in_run_seen = set()  # Prevents duplicate posts within a single run
        logger.info(f"Starting dual-jurisdiction fetch. Target: {config.MAX_TENDERS_PER_RUN} active tenders.")

        for naics_code in config.NAICS_CODES:
            for endpoint_url, source_type in ENDPOINTS:
                if collected_count >= config.MAX_TENDERS_PER_RUN: break

                for item in hg_client.stream_opportunities(naics_code, endpoint_url, source_type, config.MAX_PAGES_TO_FETCH):
                    if collected_count >= config.MAX_TENDERS_PER_RUN: break

                    # Per-item isolation: one bad payload can never kill the run
                    try:
                        opp_id = DataCleaner.get_opp_id(item)
                        if not opp_id or opp_id in in_run_seen or state_store.is_seen(opp_id):
                            continue

                        if DataCleaner.is_expired(item):
                            in_run_seen.add(opp_id)
                            state_store.mark_seen([opp_id])  # Never re-evaluate expired items
                            continue

                        highergov_link = DataCleaner.build_highergov_url(item)
                        if slack_service.post_tender(item, highergov_link, hg_client):
                            in_run_seen.add(opp_id)
                            state_store.mark_seen([opp_id])  # Immediate persistence (crash-safe)
                            collected_count += 1
                    except Exception as e:
                        logger.error(f"Item processing failed (skipping): {e}")
                        continue

        logger.info(f"✅ Run complete. Successfully processed {collected_count} active tenders.")

    except Exception as e:
        logger.critical(f"Fatal run error: {e}")
    finally:
        if state_store: state_store.close()
        if http_client: http_client.session.close()

if __name__ == "__main__":
    main()
