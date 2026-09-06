"""
HigherGov Tender to Slack Notifier (v2.0 - Production Hardened)
Architecture: Modular, Resilient, Zero-Disk I/O, Idempotent, Memory-Safe
Author: Shahedul Islam
"""

import os
import re
import json
import ast
import logging
import sqlite3
import hashlib
from datetime import datetime
from typing import Optional, List, Dict, Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

# ==============================================================================
# 1. CONFIGURATION
# ==============================================================================
class Config:
    """Centralized configuration management with environment variable fallbacks."""
    HIGHERGOV_API_KEY: str = os.getenv("HIGHERGOV_API_KEY", "")
    SLACK_BOT_TOKEN: str = os.getenv("SLACK_BOT_TOKEN", "")
    SLACK_CHANNEL_ID: str = os.getenv("SLACK_CHANNEL_ID", "")
    SENDER_NAME: str = os.getenv("SENDER_NAME", "Shahedul Islam")
    
    MAX_TENDERS_PER_RUN: int = int(os.getenv("MAX_TENDERS_PER_RUN", "10"))
    NAICS_CODES: List[str] = [code.strip() for code in os.getenv("NAICS_CODES", "541310,531311,541511,541512,541519").split(",") if code.strip()]
    
    STATE_DB_PATH: str = os.getenv("STATE_DB_PATH", "seen_ids.db")
    DRY_RUN: bool = os.getenv("DRY_RUN", "false").lower() in ("true", "1", "yes")
    REQUEST_TIMEOUT: int = 15
    MAX_FILE_SIZE_MB: int = 50  # Prevent memory exhaustion from massive files

# Configure structured, clean logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger(__name__)

# ==============================================================================
# 2. STATE MANAGEMENT (SQLite - Persistent & Safe)
# ==============================================================================
class StateStore:
    """Thread-safe, persistent state management using SQLite."""
    def __init__(self, db_path: str):
        self.db_path = db_path
        # timeout=10.0 prevents "database is locked" errors during rapid operations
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
# 3. DATA CLEANING UTILITIES
# ==============================================================================
class DataCleaner:
    """Pure functions for sanitizing and formatting tender data."""
    
    @staticmethod
    def slugify(text: str) -> str:
        text = re.sub(r'[^\w\s-]', '', str(text)).strip().lower()
        return re.sub(r'[-\s]+', '-', text)

    @staticmethod
    def build_highergov_url(item: Dict[str, Any]) -> str:
        for field in ["ui_url", "url", "link", "highergov_url", "path", "opportunity_path"]:
            val = item.get(field)
            if val and isinstance(val, str) and val.strip() not in ["#", "", "None", "N/A"]:
                val = val.strip()
                if val.startswith("http"): return val
                if val.startswith("/"): return f"https://www.highergov.com{val}"
                return f"https://www.highergov.com/{val}"

        key = item.get("key") or item.get("opportunity_key") or item.get("highergov_id") or item.get("opportunity_id") or item.get("solicitation_number") or item.get("id")
        title = item.get("title") or ""

        if key and str(key).strip() not in ["None", "", "N/A"]:
            key_str = str(key).strip().lower()
            if title:
                title_slug = DataCleaner.slugify(title)[:60].strip("-")
                if title_slug: return f"https://www.highergov.com/contract-opportunity/{title_slug}-{key_str}/"
            return f"https://www.highergov.com/contract-opportunity/{key_str}/"

        sol_num = item.get("solicitation_number")
        if sol_num and str(sol_num).strip() not in ["None", "", "N/A"]:
            return f"https://www.highergov.com/contract-opportunity/?search={sol_num}"

        return f"https://www.highergov.com/contract-opportunity/?search={title.replace(' ', '+')}" if title else "https://www.highergov.com/contract-opportunity/"

    @staticmethod
    def get_opp_id(item: Dict[str, Any]) -> Optional[str]:
        """Safely extract a unique ID, falling back to a deterministic hash if API data is malformed."""
        for key in ["opportunity_id", "key", "solicitation_number", "highergov_id"]:
            val = item.get(key)
            if val and str(val).strip() not in ["", "None", "N/A"]:
                return str(val).strip()
        
        # Fallback: Deterministic hash of URL + Title to prevent duplicates on malformed API responses
        url = DataCleaner.build_highergov_url(item)
        title = str(item.get("title", "")).strip()
        if url != "https://www.highergov.com/contract-opportunity/":
            unique_string = f"{url}|{title}"
            return hashlib.md5(unique_string.encode('utf-8')).hexdigest()
        return None

    @staticmethod
    def clean_agency(item: Dict[str, Any]) -> str:
        agency = item.get("agency_name") or item.get("agency") or item.get("department") or item.get("posted_agency")
        if isinstance(agency, dict): return agency.get("name") or agency.get("agency_name") or "Not Provided"
        return str(agency) if agency and str(agency) not in ["None", "N/A", ""] else "Not Provided"

    @staticmethod
    def clean_location(item: Dict[str, Any]) -> str:
        loc = item.get("place_of_performance") or item.get("pop_location") or item.get("location")
        if isinstance(loc, dict):
            parts = [p for p in [loc.get("city"), loc.get("state"), loc.get("country")] if p and str(p) not in ["None", "N/A"]]
            if parts: return ", ".join(parts)
        elif loc and str(loc) not in ["None", "N/A", ""]:
            return str(loc)
        
        parts = [p for p in [item.get("city") or item.get("pop_city"), item.get("state") or item.get("pop_state")] if p and str(p) not in ["None", "N/A"]]
        return ", ".join(parts) if parts else "Not Provided"

    @staticmethod
    def clean_contact(item: Dict[str, Any]) -> str:
        contact_obj = item.get("primary_contact") or item.get("contact") or item.get("contacts")
        if isinstance(contact_obj, str) and contact_obj.strip().startswith("{"):
            try: contact_obj = ast.literal_eval(contact_obj)
            except Exception:
                try: contact_obj = json.loads(contact_obj)
                except Exception: contact_obj = None

        if isinstance(contact_obj, list) and contact_obj: contact_obj = contact_obj[0]
        
        if isinstance(contact_obj, dict):
            name = contact_obj.get("contact_name") or f"{contact_obj.get('contact_first_name', '')} {contact_obj.get('contact_last_name', '')}".strip()
            parts = []
            if name and name not in ["None", "N/A"]: parts.append(name)
            if contact_obj.get("contact_email"): parts.append(f"({contact_obj['contact_email']})")
            if contact_obj.get("contact_phone"): parts.append(f"[{contact_obj['contact_phone']}]")
            if parts: return " ".join(parts)

        parts = []
        for prefix in ["primary_", ""]:
            if item.get(f"{prefix}contact_name"): parts.append(str(item[f"{prefix}contact_name"]))
            if item.get(f"{prefix}contact_email"): parts.append(f"({item[f'{prefix}contact_email']})")
            if item.get(f"{prefix}contact_phone"): parts.append(f"[{item[f'{prefix}contact_phone']}]")
            if parts: break
        return " ".join(parts) if parts else "Not Provided"

    @staticmethod
    def clean_due_date(item: Dict[str, Any]) -> str:
        raw_date = item.get("response_deadline") or item.get("due_date") or item.get("deadline_date") or item.get("close_date")
        if not raw_date or str(raw_date) in ["None", "N/A", ""]: return "Not Provided"
        try:
            dt = datetime.fromisoformat(str(raw_date).replace("Z", "+00:00"))
            return dt.strftime("%d-%b-%Y")
        except Exception:
            return str(raw_date)[:10] # Safe fallback

    @staticmethod
    def clean_summary(item: Dict[str, Any]) -> str:
        raw = item.get("synopsis") or item.get("description") or item.get("summary") or item.get("title") or "Not Provided"
        clean_text = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', '', str(raw)).strip())
        return clean_text[:250].rsplit(' ', 1)[0] + "..." if len(clean_text) > 250 else clean_text

    @staticmethod
    def clean_est_value(item: Dict[str, Any]) -> str:
        val = item.get("estimated_value") or item.get("award_amount") or item.get("value") or item.get("potential_value")
        if not val or str(val).strip() in ["", "None", "N/A"]:
            return "Not Disclosed"
        try:
            # Robustly handle strings like "$1,234,567.89"
            clean_val = str(val).replace("$", "").replace(",", "").strip()
            return f"${float(clean_val):,.2f}"
        except (ValueError, TypeError):
            return str(val)

# ==============================================================================
# 4. UNIFIED RESILIENT HTTP CLIENT
# ==============================================================================
class ResilientHttpClient:
    """Single session for all HTTP calls with exponential backoff and memory safeguards."""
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

    def get_bytes_safe(self, url: str) -> Optional[bytes]:
        """Downloads file safely, checking Content-Length header first to prevent memory exhaustion."""
        try:
            with self.session.get(url, stream=True, timeout=self.timeout) as response:
                response.raise_for_status()
                content_length = response.headers.get('content-length')
                if content_length and int(content_length) > self.max_file_size_mb * 1024 * 1024:
                    logger.warning(f"File too large ({int(content_length)/1024/1024:.2f}MB > {self.max_file_size_mb}MB), skipping: {url}")
                    return None
                return response.content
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

    def fetch_opportunities(self, naics_code: str) -> List[Dict[str, Any]]:
        url = "https://www.highergov.com/api-external/opportunity/"
        params = {"api_key": self.api_key, "naics_code": naics_code, "page_number": "1"}
        data = self.http_client.get_json(url, params)
        return data.get("results", []) if isinstance(data.get("results"), list) else []

    def fetch_documents(self, item: Dict[str, Any]) -> List[Dict[str, Any]]:
        # 1. Direct document_path
        doc_path = item.get("document_path")
        if doc_path:
            url = doc_path if doc_path.startswith("http") else f"https://www.highergov.com{doc_path}" if doc_path.startswith("/") else "https://www.highergov.com/api-external/document/"
            params = {"api_key": self.api_key, "document_path": doc_path} if not doc_path.startswith("http") and not doc_path.startswith("/") else {"api_key": self.api_key}
            res = self.http_client.get_json(url, params)
            docs = res.get("results") or res.get("documents") or []
            if docs: return docs

        # 2. Opportunity ID lookup
        opp_id = item.get("opportunity_id") or item.get("key") or item.get("solicitation_number")
        if opp_id:
            res = self.http_client.get_json("https://www.highergov.com/api-external/document/", params={"api_key": self.api_key, "opportunity_id": opp_id})
            docs = res.get("results") or res.get("documents") or []
            if docs: return docs

        # 3. Embedded arrays
        for key in ["documents", "attachments", "files"]:
            if isinstance(item.get(key), list) and item[key]:
                return item[key]
        return []

class SlackService:
    def __init__(self, token: str, channel_id: str, sender_name: str, http_client: ResilientHttpClient):
        self.client = WebClient(token=token)
        self.channel_id = channel_id
        self.sender_name = sender_name
        self.http_client = http_client

    def post_tender(self, item: Dict[str, Any], highergov_link: str, hg_client: HigherGovClient) -> bool:
        title = item.get("title", "Not Provided")
        agency = DataCleaner.clean_agency(item)
        summary = DataCleaner.clean_summary(item)
        location = DataCleaner.clean_location(item)
        contact = DataCleaner.clean_contact(item)
        due_date = DataCleaner.clean_due_date(item)
        solicitation_id = item.get("solicitation_number") or item.get("opportunity_id") or "Not Provided"
        est_value = DataCleaner.clean_est_value(item)
        notice_type = str(item.get("type") or item.get("notice_type") or "RFP").upper()

        main_text = (
            f"📌 *Topic:* {agency} — {title}\n"
            f"📝 *Summary:* {summary}\n"
            f"📍 *Location:* {location} | 📞 *Contact:* {contact}\n"
            f"📅 *Due Date:* {due_date} | 🆔 *Solicitation ID:* {solicitation_id}\n"
            f"💰 *Est. Value:* {est_value} | 🏷️ *Type:* {notice_type}"
        )

        if Config.DRY_RUN:
            logger.info(f"[DRY RUN] Would post to Slack:\n{main_text}")
            return True

        try:
            main_res = self.client.chat_postMessage(channel=self.channel_id, text=main_text, username=self.sender_name)
            parent_ts = main_res["ts"]
        except SlackApiError as e:
            logger.error(f"Failed to post main message: {e}")
            return False

        docs_found = hg_client.fetch_documents(item)
        uploaded_any = False

        for doc in docs_found:
            file_url = doc.get("download_url") or doc.get("url") or doc.get("file_url")
            file_name = doc.get("file_name") or doc.get("title") or doc.get("name") or "Tender_Document.pdf"
            
            if file_url:
                file_bytes = self.http_client.get_bytes_safe(file_url)
                if file_bytes:
                    try:
                        self.client.files_upload_v2(
                            channel=self.channel_id,
                            thread_ts=parent_ts,
                            filename=file_name,
                            content=file_bytes,  # Zero-disk, memory-safe byte upload
                            title=file_name
                        )
                        uploaded_any = True
                    except SlackApiError as e:
                        logger.warning(f"Slack upload failed for {file_name}: {e}. Falling back to link.")
        
        # Fallback if upload failed or file was too large
        if not uploaded_any and docs_found:
            for doc in docs_found:
                file_url = doc.get("download_url") or doc.get("url") or doc.get("file_url")
                file_name = doc.get("file_name") or doc.get("title") or doc.get("name") or "Tender_Document.pdf"
                if file_url:
                    try:
                        self.client.chat_postMessage(channel=self.channel_id, thread_ts=parent_ts, text=f"📄 *Document:* <{file_url}|{file_name}>", username=self.sender_name)
                        uploaded_any = True
                    except SlackApiError:
                        pass

        if not uploaded_any:
            self.client.chat_postMessage(channel=self.channel_id, thread_ts=parent_ts, text="📄 *Documents:* No attached files published for this solicitation.", username=self.sender_name)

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

    if config.DRY_RUN:
        logger.warning("⚠️ RUNNING IN DRY RUN MODE. No messages will be sent to Slack.")

    # Initialize shared resources
    http_client = ResilientHttpClient(timeout=config.REQUEST_TIMEOUT, max_file_size_mb=config.MAX_FILE_SIZE_MB)
    state_store = StateStore(config.STATE_DB_PATH)
    hg_client = HigherGovClient(http_client, config.HIGHERGOV_API_KEY)
    slack_service = SlackService(config.SLACK_BOT_TOKEN, config.SLACK_CHANNEL_ID, config.SENDER_NAME, http_client)

    collected_count = 0
    new_seen_ids = []

    logger.info(f"Starting tender fetch. Target: {config.MAX_TENDERS_PER_RUN} tenders.")

    try:
        for naics_code in config.NAICS_CODES:
            if collected_count >= config.MAX_TENDERS_PER_RUN:
                break

            opportunities = hg_client.fetch_opportunities(naics_code)
            for item in opportunities:
                if collected_count >= config.MAX_TENDERS_PER_RUN:
                    break
                
                # Strict type checking to prevent crashes on malformed API responses
                if not isinstance(item, dict):
                    continue

                opp_id = DataCleaner.get_opp_id(item)
                if not opp_id or state_store.is_seen(opp_id):
                    continue

                highergov_link = DataCleaner.build_highergov_url(item)
                
                if slack_service.post_tender(item, highergov_link, hg_client):
                    new_seen_ids.append(opp_id)
                    collected_count += 1

        state_store.mark_seen(new_seen_ids)
        logger.info(f"✅ Run complete. Successfully processed {collected_count} tenders.")
    
    finally:
        # Ensure graceful cleanup of resources
        state_store.close()
        http_client.session.close()

if __name__ == "__main__":
    main()
