"""
HigherGov Tender to Slack Notifier (v6.0 - Ultimate Dynamic Quality Build)
Architecture: Auto-Paginated, Dynamic Block-Kit UI, Deep Payload Search, 
              Zero-Disk I/O, SQLite State, Raw Dict Parsing.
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
    NAICS_CODES: List[str] = [code.strip() for code in os.getenv("NAICS_CODES", "541310,531311,541511,541512,541519").split(",") if code.strip()]
    
    STATE_DB_PATH: str = os.getenv("STATE_DB_PATH", "seen_ids.db")
    DRY_RUN: bool = os.getenv("DRY_RUN", "false").lower() in ("true", "1", "yes")
    REQUEST_TIMEOUT: int = 15
    MAX_FILE_SIZE_MB: int = 50  
    
    DEFAULT_API_FILTERS: Dict[str, str] = {
        "is_active": "true"  # Mirrors the "Active Opportunity" UI filter
    }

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
# 3. ADVANCED DATA CLEANING & ENRICHMENT
# ==============================================================================
class DataCleaner:
    INVALID_VALUES = {"none", "n/a", "null", "", "not provided", "not disclosed", "not specified", "unknown"}

    @staticmethod
    def is_valid(value: Any) -> bool:
        if value is None: return False
        val_str = str(value).strip().lower()
        return val_str not in DataCleaner.INVALID_VALUES

    @staticmethod
    def deep_get(item: Dict[str, Any], keys: List[str]) -> Any:
        """Searches root and one-level nested dicts for a value to find missing data."""
        for key in keys:
            if key in item and DataCleaner.is_valid(item[key]):
                return item[key]
        for k, v in item.items():
            if isinstance(v, dict):
                for key in keys:
                    if key in v and DataCleaner.is_valid(v[key]):
                        return v[key]
        return None

    @staticmethod
    def slugify(text: str) -> str:
        text = re.sub(r'[^\w\s-]', '', str(text)).strip().lower()
        return re.sub(r'[-\s]+', '-', text)

    @staticmethod
    def build_highergov_url(item: Dict[str, Any]) -> str:
        for field in ["ui_url", "url", "link", "highergov_url", "path", "opportunity_path"]:
            val = DataCleaner.deep_get(item, [field])
            if DataCleaner.is_valid(val):
                val = str(val).strip()
                if val.startswith("http"): return val
                if val.startswith("/"): return f"https://www.highergov.com{val}"
                return f"https://www.highergov.com/{val}"

        key = DataCleaner.deep_get(item, ["key", "opportunity_key", "highergov_id", "opportunity_id", "solicitation_number", "id"])
        title = item.get("title") or ""

        if DataCleaner.is_valid(key):
            key_str = str(key).strip().lower()
            if title:
                title_slug = DataCleaner.slugify(title)[:60].strip("-")
                if title_slug: return f"https://www.highergov.com/contract-opportunity/{title_slug}-{key_str}/"
            return f"https://www.highergov.com/contract-opportunity/{key_str}/"

        sol_num = DataCleaner.deep_get(item, ["solicitation_number"])
        if DataCleaner.is_valid(sol_num):
            return f"https://www.highergov.com/contract-opportunity/?search={sol_num}"

        return f"https://www.highergov.com/contract-opportunity/?search={str(title).replace(' ', '+')}" if title else "https://www.highergov.com/contract-opportunity/"

    @staticmethod
    def get_opp_id(item: Dict[str, Any]) -> Optional[str]:
        val = DataCleaner.deep_get(item, ["opportunity_id", "key", "solicitation_number", "highergov_id"])
        if DataCleaner.is_valid(val): return str(val).strip()
        
        url = DataCleaner.build_highergov_url(item)
        title = str(item.get("title", "")).strip()
        if url != "https://www.highergov.com/contract-opportunity/":
            return hashlib.md5(f"{url}|{title}".encode('utf-8')).hexdigest()
        return None

    @staticmethod
    def clean_agency(item: Dict[str, Any]) -> Optional[str]:
        agency = DataCleaner.deep_get(item, ["agency_name", "agency", "department", "posted_agency", "buyer_name", "organization_name"])
        if isinstance(agency, dict):
            agency = agency.get("name") or agency.get("agency_name")
        return str(agency).strip() if DataCleaner.is_valid(agency) else None

    @staticmethod
    def clean_location(item: Dict[str, Any]) -> Optional[str]:
        loc = DataCleaner.deep_get(item, ["place_of_performance", "pop_location", "location"])
        if isinstance(loc, dict):
            parts = [loc.get("city"), loc.get("state"), loc.get("country")]
            valid_parts = [str(p).strip() for p in parts if DataCleaner.is_valid(p)]
            if valid_parts: return ", ".join(valid_parts)
        elif DataCleaner.is_valid(loc):
            return str(loc).strip()
        
        city = DataCleaner.deep_get(item, ["city", "pop_city"])
        state = DataCleaner.deep_get(item, ["state", "pop_state"])
        country = DataCleaner.deep_get(item, ["country", "pop_country"])
        parts = [str(p).strip() for p in [city, state, country] if DataCleaner.is_valid(p)]
        return ", ".join(parts) if parts else None

    @staticmethod
    def clean_contact(item: Dict[str, Any]) -> Optional[str]:
        """Fixes raw dict output (e.g. {'contact_title': None}) into clean text like 'Purchasing (email)'"""
        contact_obj = DataCleaner.deep_get(item, ["primary_contact", "contact", "contacts", "point_of_contact"])
        
        if isinstance(contact_obj, str) and contact_obj.strip().startswith("{"):
            try: contact_obj = ast.literal_eval(contact_obj)
            except Exception:
                try: contact_obj = json.loads(contact_obj)
                except Exception: contact_obj = None

        if isinstance(contact_obj, list) and contact_obj: contact_obj = contact_obj[0]
        
        name, title, email, phone = None, None, None, None
        
        if isinstance(contact_obj, dict):
            name = contact_obj.get("contact_name") or f"{contact_obj.get('contact_first_name', '')} {contact_obj.get('contact_last_name', '')}".strip()
            title = contact_obj.get("contact_title")
            email = contact_obj.get("contact_email")
            phone = contact_obj.get("contact_phone")
        else:
            name = DataCleaner.deep_get(item, ["primary_contact_name", "contact_name"])
            title = DataCleaner.deep_get(item, ["primary_contact_title", "contact_title"])
            email = DataCleaner.deep_get(item, ["primary_contact_email", "contact_email"])
            phone = DataCleaner.deep_get(item, ["primary_contact_phone", "contact_phone"])

        identity_parts = []
        if DataCleaner.is_valid(name): identity_parts.append(str(name).strip())
        if DataCleaner.is_valid(title): identity_parts.append(str(title).strip())
        
        contact_parts = []
        if DataCleaner.is_valid(email): contact_parts.append(str(email).strip())
        if DataCleaner.is_valid(phone): contact_parts.append(str(phone).strip())
        
        identity_str = " - ".join(identity_parts) if identity_parts else ""
        contact_str = ", ".join(contact_parts)
        
        if identity_str and contact_str: return f"{identity_str} ({contact_str})"
        elif identity_str: return identity_str
        elif contact_str: return contact_str
            
        return None

    @staticmethod
    def clean_due_date(item: Dict[str, Any]) -> Optional[str]:
        raw_date = DataCleaner.deep_get(item, ["response_deadline", "due_date", "deadline_date", "close_date"])
        if not DataCleaner.is_valid(raw_date): return None
        try:
            dt = datetime.fromisoformat(str(raw_date).replace("Z", "+00:00"))
            return dt.strftime("%d-%b-%Y")
        except Exception:
            return str(raw_date)[:10]

    @staticmethod
    def clean_summary(item: Dict[str, Any]) -> Optional[str]:
        raw = DataCleaner.deep_get(item, ["synopsis", "description", "summary", "scope", "body"])
        if not DataCleaner.is_valid(raw): return None
        clean_text = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', '', str(raw)).strip())
        return clean_text[:250].rsplit(' ', 1)[0] + "..." if len(clean_text) > 250 else clean_text

    @staticmethod
    def clean_solicitation_id(item: Dict[str, Any]) -> Optional[str]:
        sol = DataCleaner.deep_get(item, ["solicitation_number", "solicitation_id", "notice_id", "rfp_number"])
        return str(sol).strip() if DataCleaner.is_valid(sol) else None

    @staticmethod
    def clean_est_value(item: Dict[str, Any]) -> Optional[str]:
        val = DataCleaner.deep_get(item, ["estimated_value", "award_amount", "value", "potential_value", "budget"])
        if not DataCleaner.is_valid(val): return None
        try:
            clean_val = str(val).replace("$", "").replace(",", "").strip()
            num = float(clean_val)
            if num > 0: return f"${num:,.2f}"
        except (ValueError, TypeError):
            return str(val)
        return None

    @staticmethod
    def get_enrichment_data(item: Dict[str, Any]) -> Dict[str, str]:
        """Finds secondary metadata to enrich output quality when standard fields are missing."""
        extras = {}
        
        set_aside = DataCleaner.deep_get(item, ["set_aside", "type_of_set_aside", "set_aside_description"])
        if DataCleaner.is_valid(set_aside) and str(set_aside).lower() != "unrestricted":
            extras["Set-Aside"] = str(set_aside).strip()
            
        category = DataCleaner.deep_get(item, ["naics_title", "naics_description", "category", "psc_description"])
        if DataCleaner.is_valid(category):
            extras["Category"] = str(category).strip()
            
        posted_date = DataCleaner.deep_get(item, ["posted_date", "date_posted", "issue_date"])
        if DataCleaner.is_valid(posted_date):
            try:
                dt = datetime.fromisoformat(str(posted_date).replace("Z", "+00:00"))
                extras["Posted"] = dt.strftime("%d-%b-%Y")
            except Exception:
                extras["Posted"] = str(posted_date)[:10]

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

    def get_bytes_safe(self, url: str) -> Optional[bytes]:
        try:
            with self.session.get(url, stream=True, timeout=30) as response:
                response.raise_for_status()
                max_bytes = self.max_file_size_mb * 1024 * 1024
                content_length = response.headers.get('content-length')
                if content_length and int(content_length) > max_bytes:
                    logger.warning(f"File too large ({int(content_length)/1024/1024:.2f}MB), skipping: {url}")
                    return None
                
                chunks = []
                total_size = 0
                for chunk in response.iter_content(chunk_size=8192):
                    if chunk:
                        chunks.append(chunk)
                        total_size += len(chunk)
                        if total_size > max_bytes: return None
                return b"".join(chunks)
        except requests.exceptions.RequestException as e:
            logger.warning(f"File download failed for {url}: {e}")
            return None

# ==============================================================================
# 5. API & SLACK SERVICES
# ==============================================================================
class HigherGovClient:
    def __init__(self, http_client: ResilientHttpClient, api_key: str, filters: Dict[str, str]):
        self.http_client = http_client
        self.api_key = api_key
        self.filters = filters

    def stream_opportunities(self, naics_code: str) -> Generator[Dict[str, Any], None, None]:
        url = "https://www.highergov.com/api-external/opportunity/"
        page = 1
        while page <= 10:
            params = {"api_key": self.api_key, "naics_code": naics_code, "page_number": str(page), **self.filters}
            data = self.http_client.get_json(url, params)
            results = data.get("results", [])
            if not results or not isinstance(results, list): break
            for item in results:
                if isinstance(item, dict): yield item
            page += 1

    def fetch_documents(self, item: Dict[str, Any]) -> List[Dict[str, Any]]:
        opp_id = DataCleaner.deep_get(item, ["opportunity_id", "key", "solicitation_number"])
        if opp_id:
            res = self.http_client.get_json("https://www.highergov.com/api-external/document/", params={"api_key": self.api_key, "opportunity_id": opp_id})
            docs = res.get("results") or res.get("documents") or []
            if docs: return docs

        doc_path = DataCleaner.deep_get(item, ["document_path"])
        if doc_path and isinstance(doc_path, str):
            url = doc_path if doc_path.startswith("http") else f"https://www.highergov.com{doc_path}" if doc_path.startswith("/") else "https://www.highergov.com/api-external/document/"
            params = {"api_key": self.api_key, "document_path": doc_path} if not doc_path.startswith("http") and not doc_path.startswith("/") else {"api_key": self.api_key}
            res = self.http_client.get_json(url, params)
            docs = res.get("results") or res.get("documents") or []
            if docs: return docs

        for key in ["documents", "attachments", "files"]:
            if isinstance(item.get(key), list) and item[key]: return item[key]
        return []

class SlackService:
    def __init__(self, token: str, channel_id: str, sender_name: str, http_client: ResilientHttpClient):
        self.client = WebClient(token=token)
        self.channel_id = channel_id
        self.sender_name = sender_name
        self.http_client = http_client

    def post_tender(self, item: Dict[str, Any], highergov_link: str, hg_client: HigherGovClient) -> bool:
        title = item.get("title") or "Tender Opportunity"
        agency = DataCleaner.clean_agency(item)
        summary = DataCleaner.clean_summary(item)
        location = DataCleaner.clean_location(item)
        contact = DataCleaner.clean_contact(item)
        due_date = DataCleaner.clean_due_date(item)
        solicitation_id = DataCleaner.clean_solicitation_id(item)
        est_value = DataCleaner.clean_est_value(item)
        notice_type = DataCleaner.deep_get(item, ["type", "notice_type"])
        notice_type = str(notice_type).upper() if DataCleaner.is_valid(notice_type) else None
        
        extras = DataCleaner.get_enrichment_data(item)

        # DYNAMIC BLOCK KIT UI: Completely removes missing/invalid fields automatically
        blocks = []
        header_text = title[:145] + "..." if len(title) > 145 else title
        blocks.append({"type": "header", "text": {"type": "plain_text", "text": f"📌 {header_text}", "emoji": True}})

        fields = []
        if agency: fields.append({"type": "mrkdwn", "text": f"*Agency:*\n{agency}"})
        if notice_type: fields.append({"type": "mrkdwn", "text": f"*Type:*\n{notice_type}"})
        if due_date: fields.append({"type": "mrkdwn", "text": f"*Due Date:*\n{due_date}"})
        if est_value: fields.append({"type": "mrkdwn", "text": f"*Est. Value:*\n{est_value}"})
        if solicitation_id: fields.append({"type": "mrkdwn", "text": f"*Solicitation ID:*\n{solicitation_id}"})
        if "Set-Aside" in extras: fields.append({"type": "mrkdwn", "text": f"*Set-Aside:*\n{extras['Set-Aside']}"})
        if "Category" in extras: fields.append({"type": "mrkdwn", "text": f"*Category:*\n{extras['Category']}"})
        if "Posted" in extras: fields.append({"type": "mrkdwn", "text": f"*Posted:*\n{extras['Posted']}"})

        if fields:
            for i in range(0, len(fields), 10): # Slack limits to 10 fields per section
                blocks.append({"type": "section", "fields": fields[i:i+10]})

        if summary:
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"*Summary:*\n{summary}"}})

        loc_cont_fields = []
        if location: loc_cont_fields.append({"type": "mrkdwn", "text": f"*Location:*\n{location}"})
        if contact: loc_cont_fields.append({"type": "mrkdwn", "text": f"*Contact:*\n{contact}"})
        if loc_cont_fields:
            blocks.append({"type": "section", "fields": loc_cont_fields})

        blocks.append({
            "type": "actions",
            "elements": [{"type": "button", "text": {"type": "plain_text", "text": "View on HigherGov", "emoji": True}, "url": highergov_link, "style": "primary"}]
        })

        if Config.DRY_RUN:
            logger.info(f"[DRY RUN] Would post Block Kit to Slack for: {title}")
            return True

        try:
            main_res = self.client.chat_postMessage(
                channel=self.channel_id, 
                text=f"🚨 New Active Tender: {title}", 
                blocks=blocks, 
                username=self.sender_name
            )
            parent_ts = main_res["ts"]
        except SlackApiError as e:
            logger.error(f"Failed to post main message: {e}")
            return False

        # Memory-Safe Document Uploads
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
                            content=file_bytes, # Zero-Disk I/O
                            title=file_name
                        )
                        uploaded_any = True
                    except SlackApiError as e:
                        logger.warning(f"Slack upload failed for {file_name}: {e}.")
        
        if not uploaded_any and docs_found:
            for doc in docs_found[:3]: # Limit fallback links to 3
                file_url = doc.get("download_url") or doc.get("url") or doc.get("file_url")
                file_name = doc.get("file_name") or doc.get("title") or doc.get("name") or "Tender_Document.pdf"
                if file_url:
                    try:
                        self.client.chat_postMessage(channel=self.channel_id, thread_ts=parent_ts, text=f"📄 *Document:* <{file_url}|{file_name}>", username=self.sender_name)
                        uploaded_any = True
                    except SlackApiError: pass

        if not uploaded_any:
            self.client.chat_postMessage(channel=self.channel_id, thread_ts=parent_ts, text="📄 *Documents:* No attached files published for this solicitation.", username=self.sender_name)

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

    http_client = ResilientHttpClient(timeout=config.REQUEST_TIMEOUT, max_file_size_mb=config.MAX_FILE_SIZE_MB)
    state_store = StateStore(config.STATE_DB_PATH)
    
    hg_client = HigherGovClient(http_client, config.HIGHERGOV_API_KEY, config.DEFAULT_API_FILTERS)
    slack_service = SlackService(config.SLACK_BOT_TOKEN, config.SLACK_CHANNEL_ID, config.SENDER_NAME, http_client)

    collected_count = 0
    new_seen_ids = []

    logger.info(f"Starting tender fetch. Target: {config.MAX_TENDERS_PER_RUN} Active tenders.")

    try:
        for naics_code in config.NAICS_CODES:
            if collected_count >= config.MAX_TENDERS_PER_RUN: break

            for item in hg_client.stream_opportunities(naics_code):
                if collected_count >= config.MAX_TENDERS_PER_RUN: break

                opp_id = DataCleaner.get_opp_id(item)
                if not opp_id or state_store.is_seen(opp_id): continue 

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
