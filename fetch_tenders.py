"""
HigherGov Tender to Slack Notifier (v7.0 - Enterprise Auto-Paginated Build)
Architecture: Generator Pagination, Slack Markdown, Dynamic Omission, 
              Rich Enrichment, Zero-Disk I/O, SQLite State.
Author: Shahedul Islam
"""

import os
import re
import time
import json
import ast
import logging
import sqlite3
import hashlib
from datetime import datetime
from typing import Optional, List, Dict, Any, Generator

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

# ==============================================================================
# 1. CONFIGURATION
# ==============================================================================
class Config:
    HIGHERGOV_API_KEY: str = os.getenv("HIGHERGOV_API_KEY", "")
    SLACK_BOT_TOKEN: str = os.getenv("SLACK_BOT_TOKEN", "")
    SLACK_CHANNEL_ID: str = os.getenv("SLACK_CHANNEL_ID", "")
    SENDER_NAME: str = os.getenv("SENDER_NAME", "Shahedul Islam")
    
    MAX_TENDERS_PER_RUN: int = int(os.getenv("MAX_TENDERS_PER_RUN", "10"))
    NAICS_CODES: List[str] = [code.strip() for code in os.getenv("NAICS_CODES", "541511,541512,541519,423430,518210,541430,541810,512191,711510,541611,561110,561499,611430,611710,813410,722310,424410,423990,424990,523930").split(",") if code.strip()]
    
    STATE_DB_PATH: str = os.getenv("STATE_DB_PATH", "seen_ids.db")
    REQUEST_TIMEOUT: int = 15
    MAX_FILE_SIZE_MB: int = 50
    MAX_PAGES_TO_FETCH: int = 5  # Safety valve for pagination

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger(__name__)

# ==============================================================================
# 2. STATE MANAGEMENT (SQLite - Robust & Corruption-Proof)
# ==============================================================================
class StateStore:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self.conn = sqlite3.connect(self.db_path, timeout=10.0)
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA busy_timeout=5000;")
        self.conn.execute("CREATE TABLE IF NOT EXISTS seen_ids (id TEXT PRIMARY KEY)")

    def is_seen(self, item_id: str) -> bool:
        cursor = self.conn.execute("SELECT 1 FROM seen_ids WHERE id = ?", (item_id,))
        return cursor.fetchone() is not None

    def mark_seen(self, item_ids: List[str]):
        if not item_ids: return
        self.conn.executemany("INSERT OR IGNORE INTO seen_ids (id) VALUES (?)", [(iid,) for iid in item_ids])
        self.conn.commit()
        logger.info(f"State updated: {len(item_ids)} new IDs marked as seen.")

    def close(self):
        self.conn.close()

# ==============================================================================
# 3. STRICT DATA CLEANING & ENRICHMENT
# ==============================================================================
class DataCleaner:
    INVALID_VALUES = {
        "none", "n/a", "null", "", "not provided", "not disclosed", 
        "not specified", "unknown", "solicitation", "rfp", "ifb", "rfq", "notice"
    }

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
    def is_expired(item: Dict[str, Any]) -> bool:
        raw_date = item.get("response_deadline") or item.get("due_date") or item.get("deadline_date") or item.get("close_date")
        if not DataCleaner.is_valid(raw_date): return False
        try:
            dt_str = str(raw_date).replace("Z", "+00:00")
            dt = datetime.fromisoformat(dt_str)
            # Strip timezone info to prevent Python TypeError when comparing with datetime.now()
            dt = dt.replace(tzinfo=None) 
            return dt < datetime.now()
        except Exception:
            return False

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
            return f"https://www.highergov.com/contract-opportunity/?search={sol_num}"

        return f"https://www.highergov.com/contract-opportunity/?search={str(title).replace(' ', '+')}" if title else "https://www.highergov.com/contract-opportunity/"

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
                
        def scan_dict(d):
            nonlocal email, phone
            for sub_k, sub_v in d.items():
                if isinstance(sub_v, str):
                    if not email:
                        e_match = email_pattern.search(sub_v)
                        if e_match: email = e_match.group(0)
                    if not phone:
                        p_match = phone_pattern.search(sub_v)
                        if p_match: phone = p_match.group(0)
                elif isinstance(sub_v, dict): scan_dict(sub_v)
        scan_dict(item)

        if not name:
            contact_obj = item.get("primary_contact") or item.get("contact") or item.get("contacts")
            if isinstance(contact_obj, str) and "{" in contact_obj:
                try: contact_obj = ast.literal_eval(contact_obj)
                except: 
                    try: contact_obj = json.loads(contact_obj.replace("'", '"'))
                    except: contact_obj = None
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
        try:
            dt = datetime.fromisoformat(str(raw_date).replace("Z", "+00:00"))
            return dt.strftime("%d-%b-%Y")
        except Exception: return str(raw_date)[:10]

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
        posted_date = item.get("posted_date") or item.get("date_posted")
        if DataCleaner.is_valid(posted_date):
            try:
                dt = datetime.fromisoformat(str(posted_date).replace("Z", "+00:00"))
                extras["Posted"] = dt.strftime("%d-%b-%Y")
            except Exception: extras["Posted"] = str(posted_date)[:10]
        return extras

# ==============================================================================
# 4. UNIFIED RESILIENT HTTP CLIENT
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
        except requests.exceptions.RequestException as e:
            logger.error(f"HTTP GET failed for {url}: {e}")
            return {}

    def get_bytes_safe(self, url: str, api_key: str = None) -> Optional[bytes]:
        try:
            params = {"api_key": api_key} if api_key and "highergov.com" in url else None
            with self.session.get(url, params=params, stream=True, timeout=30) as response:
                response.raise_for_status()
                content_length = response.headers.get('content-length')
                if content_length and int(content_length) > self.max_file_size_mb * 1024 * 1024:
                    return None
                chunks = [chunk for chunk in response.iter_content(chunk_size=8192) if chunk]
                return b"".join(chunks)
        except requests.exceptions.RequestException as e:
            logger.warning(f"File download failed for {url}: {e}")
            return None

# ==============================================================================
# 5. API & SLACK SERVICES
# ==============================================================================
class HigherGovClient:
    def __init__(self, http_client: ResilientHttpClient, api_key: str):
        self.http_client = http_client
        self.api_key = api_key

    def stream_opportunities(self, naics_code: str, max_pages: int) -> Generator[Dict[str, Any], None, None]:
        """Auto-paginates through API results to guarantee target count is met."""
        url = "https://www.highergov.com/api-external/opportunity/"
        page = 1
        while page <= max_pages:
            params = {"api_key": self.api_key, "naics_code": naics_code, "page_number": str(page), "is_active": "true"}
            data = self.http_client.get_json(url, params)
            results = data.get("results", [])
            if not results or not isinstance(results, list): break
            for item in results:
                if isinstance(item, dict): yield item
            page += 1

    def fetch_documents(self, item: Dict[str, Any]) -> List[Dict[str, Any]]:
        opp_id = item.get("opportunity_id") or item.get("key") or item.get("solicitation_number")
        if opp_id:
            res = self.http_client.get_json("https://www.highergov.com/api-external/document/", params={"api_key": self.api_key, "opportunity_id": opp_id})
            docs = res.get("results") or res.get("documents") or []
            if docs: return docs
        for key in ["documents", "attachments", "files"]:
            if isinstance(item.get(key), list) and item[key]: return item[key]
        return []

class SlackService:
    def __init__(self, token: str, channel_id: str, sender_name: str, http_client: ResilientHttpClient, api_key: str):
        self.client = WebClient(token=token)
        self.channel_id = channel_id
        self.sender_name = sender_name
        self.http_client = http_client
        self.api_key = api_key

    def post_tender(self, item: Dict[str, Any], highergov_link: str, hg_client: HigherGovClient) -> bool:
        title = item.get("title") or "Tender Opportunity"
        agency = DataCleaner.clean_agency(item)
        summary = DataCleaner.clean_summary(item)
        location = DataCleaner.clean_location(item)
        contact = DataCleaner.clean_contact(item)
        due_date = DataCleaner.clean_due_date(item)
        solicitation_id = DataCleaner.clean_solicitation_id(item)
        est_value = DataCleaner.clean_est_value(item)
        notice_type = item.get("type") or item.get("notice_type")
        notice_type = str(notice_type).upper() if DataCleaner.is_valid(notice_type) else None
        extras = DataCleaner.get_enrichment_data(item)

        # DYNAMIC SLACK MARKDOWN BUILDING (Omits empty fields entirely)
        text = f"*📌 Topic:* *{agency}* — {title}" if agency else f"*📌 Topic:* {title}"
        if summary: text += f"\n*📝 Summary:* {summary}"
        
        # Group smaller metadata fields cleanly
        meta_parts = []
        if location: meta_parts.append(f"*📍 Location:* {location}")
        if due_date: meta_parts.append(f"*📅 Due Date:* {due_date}")
        if est_value: meta_parts.append(f"*💰 Est. Value:* {est_value}")
        if notice_type: meta_parts.append(f"*🏷️ Type:* {notice_type}")
        if "Set-Aside" in extras: meta_parts.append(f"*🏛️ Set-Aside:* {extras['Set-Aside']}")
        if "Category" in extras: meta_parts.append(f"*📂 Category:* {extras['Category']}")
        if "Posted" in extras: meta_parts.append(f"*📢 Posted:* {extras['Posted']}")
        
        if meta_parts: text += "\n" + " | ".join(meta_parts)
        
        if contact: text += f"\n*📞 Contact:* {contact}"
        if solicitation_id: text += f"\n*🆔 Solicitation ID:* {solicitation_id}"

        try:
            main_res = self.client.chat_postMessage(channel=self.channel_id, text=text, username=self.sender_name)
            parent_ts = main_res["ts"]
            time.sleep(1)
        except SlackApiError as e:
            logger.error(f"Failed to post main message: {e}")
            return False

        # ZERO-DISK I/O Document Uploads & Smart Threading
        docs_found = hg_client.fetch_documents(item)
        fallback_links = []

        for doc in docs_found:
            file_url = doc.get("download_url") or doc.get("url") or doc.get("file_url")
            file_name = doc.get("file_name") or doc.get("title") or doc.get("name") or "Tender_Document.pdf"
            
            if file_url:
                file_bytes = self.http_client.get_bytes_safe(file_url, api_key=self.api_key)
                if file_bytes:
                    try:
                        self.client.files_upload_v2(channel=self.channel_id, thread_ts=parent_ts, filename=file_name, content=file_bytes, title=file_name)
                        time.sleep(1)
                    except SlackApiError:
                        fallback_links.append(f"<{file_url}|{file_name}>")
                else:
                    fallback_links.append(f"<{file_url}|{file_name}>")

        # Group fallback links into ONE single thread message to prevent spam
        if fallback_links:
            fallback_text = "📄 *Attached Documents:* " + ", ".join(fallback_links[:5])
            self.client.chat_postMessage(channel=self.channel_id, thread_ts=parent_ts, text=fallback_text, username=self.sender_name)
        elif not docs_found:
            self.client.chat_postMessage(channel=self.channel_id, thread_ts=parent_ts, text="📄 *Documents:* No attached files published.", username=self.sender_name)

        # Post HigherGov Link
        self.client.chat_postMessage(channel=self.channel_id, thread_ts=parent_ts, text=f"🔗 *HigherGov Link:* {highergov_link}", username=self.sender_name)
        return True

# ==============================================================================
# 6. ORCHESTRATOR
# ==============================================================================
def main():
    config = Config()
    if not config.HIGHERGOV_API_KEY or not config.SLACK_BOT_TOKEN:
        logger.error("Missing required environment variables: HIGHERGOV_API_KEY, SLACK_BOT_TOKEN")
        return

    http_client = ResilientHttpClient(timeout=config.REQUEST_TIMEOUT, max_file_size_mb=config.MAX_FILE_SIZE_MB)
    state_store = StateStore(config.STATE_DB_PATH)
    hg_client = HigherGovClient(http_client, config.HIGHERGOV_API_KEY)
    slack_service = SlackService(config.SLACK_BOT_TOKEN, config.SLACK_CHANNEL_ID, config.SENDER_NAME, http_client, config.HIGHERGOV_API_KEY)

    collected_count = 0
    new_seen_ids = []

    logger.info(f"Starting auto-paginated fetch. Target: {config.MAX_TENDERS_PER_RUN} Active non-expired tenders.")

    try:
        for naics_code in config.NAICS_CODES:
            if collected_count >= config.MAX_TENDERS_PER_RUN: break

            # Generator seamlessly handles pagination behind the scenes
            for item in hg_client.stream_opportunities(naics_code, config.MAX_PAGES_TO_FETCH):
                if collected_count >= config.MAX_TENDERS_PER_RUN: break
                
                opp_id = DataCleaner.get_opp_id(item)
                if not opp_id or state_store.is_seen(opp_id): continue
                if DataCleaner.is_expired(item): continue

                highergov_link = DataCleaner.build_highergov_url(item)
                
                if slack_service.post_tender(item, highergov_link, hg_client):
                    new_seen_ids.append(opp_id)
                    collected_count += 1

        state_store.mark_seen(new_seen_ids)
        logger.info(f"✅ Run complete. Successfully processed {collected_count} active tenders.")
    
    finally:
        state_store.close()
        http_client.session.close()

if __name__ == "__main__":
    main()
