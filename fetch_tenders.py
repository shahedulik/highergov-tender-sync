import os
import re
import time
import json
import ast
import logging
import hashlib
import tempfile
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
    HIGHERGOV_API_KEY: str = os.getenv("HIGHERGOV_API_KEY", "")
    SLACK_BOT_TOKEN: str = os.getenv("SLACK_BOT_TOKEN", "")
    SLACK_CHANNEL_ID: str = os.getenv("SLACK_CHANNEL_ID", "")
    SENDER_NAME: str = "Shahedul Islam"
    
    MAX_TENDERS_PER_RUN: int = 10
    NAICS_CODES: List[str] = [
        "541310", "531311", "531312", "561210", "561790", 
        "541511", "541512", "541519", "423430", "518210", 
        "541430", "541810", "512191", "711510", "541611", 
        "561110", "561499", "611430", "611710", "813410", 
        "722310", "424410", "423990", "424990", "524298", 
        "523930"
    ]
    
    STATE_FILE_PATH: str = "seen_ids.txt"
    REQUEST_TIMEOUT: int = 15
    MAX_FILE_SIZE_MB: int = 50

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger(__name__)

# ==============================================================================
# 2. STATE MANAGEMENT
# ==============================================================================
class StateStore:
    def __init__(self, file_path: str):
        self.file_path = file_path
        self.seen = self._load()

    def _load(self) -> set:
        if os.path.exists(self.file_path):
            with open(self.file_path, "r") as f:
                return set(line.strip() for line in f if line.strip())
        return set()

    def is_seen(self, item_id: str) -> bool:
        return item_id in self.seen

    def mark_seen(self, item_ids: List[str]):
        if not item_ids: return
        self.seen.update(item_ids)
        with open(self.file_path, "w") as f:
            for item_id in sorted(self.seen):
                f.write(f"{item_id}\n")

# ==============================================================================
# 3. DATA CLEANING & FORMATTING
# ==============================================================================
class DataCleaner:
    INVALID_VALUES = {"none", "n/a", "null", "", "not provided", "not disclosed", "unknown"}

    @staticmethod
    def is_valid(value: Any) -> bool:
        if value is None:
            return False
        val_str = str(value).strip().lower()
        return val_str not in DataCleaner.INVALID_VALUES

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
            if DataCleaner.is_valid(val):
                return str(val).strip()
        
        url = DataCleaner.build_highergov_url(item)
        title = str(item.get("title", "")).strip()
        if url != "https://www.highergov.com/contract-opportunity/":
            return hashlib.md5(f"{url}|{title}".encode('utf-8')).hexdigest()
        return None

    @staticmethod
    def clean_agency(item: Dict[str, Any]) -> str:
        agency = item.get("agency_name") or item.get("agency") or item.get("department") or item.get("posted_agency")
        if isinstance(agency, dict):
            agency = agency.get("name") or agency.get("agency_name")
        return str(agency).strip() if DataCleaner.is_valid(agency) else "Not Provided"

    @staticmethod
    def clean_location(item: Dict[str, Any]) -> str:
        loc = item.get("place_of_performance") or item.get("pop_location") or item.get("location")
        if isinstance(loc, dict):
            parts = [loc.get("city"), loc.get("state"), loc.get("country")]
            valid_parts = [str(p).strip() for p in parts if DataCleaner.is_valid(p)]
            if valid_parts: return ", ".join(valid_parts)
        elif DataCleaner.is_valid(loc):
            return str(loc).strip()
        
        parts = [item.get("city") or item.get("pop_city"), item.get("state") or item.get("pop_state")]
        valid_parts = [str(p).strip() for p in parts if DataCleaner.is_valid(p)]
        return ", ".join(valid_parts) if valid_parts else "Not Provided"

    @staticmethod
    def clean_contact(item: Dict[str, Any]) -> str:
        contact_dict = None
        contact_obj = item.get("primary_contact") or item.get("contact") or item.get("contacts") or item.get("point_of_contact")
        
        if isinstance(contact_obj, str) and contact_obj.strip().startswith("{"):
            try: contact_dict = ast.literal_eval(contact_obj)
            except Exception:
                try: contact_dict = json.loads(contact_obj)
                except Exception: contact_dict = None
        elif isinstance(contact_obj, dict):
            contact_dict = contact_obj
        elif isinstance(contact_obj, list) and len(contact_obj) > 0 and isinstance(contact_obj[0], dict):
            contact_dict = contact_obj[0]

        if contact_dict:
            first = contact_dict.get("contact_first_name") or ""
            last = contact_dict.get("contact_last_name") or ""
            name = contact_dict.get("contact_name") or f"{first} {last}".strip()
            title = contact_dict.get("contact_title") or ""
            email = contact_dict.get("contact_email") or ""
            phone = contact_dict.get("contact_phone") or ""
            
            parts = []
            if DataCleaner.is_valid(name): parts.append(str(name).strip())
            if DataCleaner.is_valid(title): parts.append(f"({str(title).strip()})")
            if DataCleaner.is_valid(email): parts.append(str(email).strip())
            if DataCleaner.is_valid(phone): parts.append(f"[{str(phone).strip()}]")
            if parts: return " ".join(parts)

        c_name = item.get("primary_contact_name") or item.get("contact_name")
        c_email = item.get("primary_contact_email") or item.get("contact_email")
        c_phone = item.get("primary_contact_phone") or item.get("contact_phone")
        
        parts = []
        if DataCleaner.is_valid(c_name): parts.append(str(c_name).strip())
        if DataCleaner.is_valid(c_email): parts.append(f"({str(c_email).strip()})")
        if DataCleaner.is_valid(c_phone): parts.append(f"[{str(c_phone).strip()}]")
        
        return " ".join(parts) if parts else "Not Provided"

    @staticmethod
    def clean_due_date(item: Dict[str, Any]) -> str:
        raw_date = item.get("response_deadline") or item.get("due_date") or item.get("deadline_date") or item.get("close_date")
        if not DataCleaner.is_valid(raw_date): return "Not Provided"
        try:
            dt = datetime.fromisoformat(str(raw_date).replace("Z", "+00:00"))
            return dt.strftime("%d-%b-%Y")
        except Exception:
            return str(raw_date)[:10]

    @staticmethod
    def clean_summary(item: Dict[str, Any]) -> str:
        raw = item.get("synopsis") or item.get("description") or item.get("summary") or item.get("title") or "Not Provided"
        clean_text = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', '', str(raw)).strip())
        if not DataCleaner.is_valid(clean_text) or len(clean_text) < 3:
            return "Not Provided"
        return clean_text[:250].rsplit(' ', 1)[0] + "..." if len(clean_text) > 250 else clean_text

    @staticmethod
    def clean_solicitation_id(item: Dict[str, Any]) -> str:
        sol = item.get("solicitation_number") or item.get("solicitation_id") or item.get("notice_id")
        return str(sol).strip() if DataCleaner.is_valid(sol) else "Not Provided"

    @staticmethod
    def clean_est_value(item: Dict[str, Any]) -> str:
        val = item.get("estimated_value") or item.get("award_amount") or item.get("value") or item.get("potential_value")
        if not DataCleaner.is_valid(val): return "Not Disclosed"
        try:
            clean_val = str(val).replace("$", "").replace(",", "").strip()
            num = float(clean_val)
            if num > 0: return f"${num:,.2f}"
        except (ValueError, TypeError):
            return str(val)
        return "Not Disclosed"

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
                    logger.warning(f"File too large ({int(content_length)/1024/1024:.2f}MB), skipping: {url}")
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
        params = {
            "api_key": self.api_key, 
            "naics_code": naics_code, 
            "page_number": "1",
            "is_active": "true"
        }
        data = self.http_client.get_json(url, params)
        return data.get("results", []) if isinstance(data.get("results"), list) else []

    def fetch_documents(self, item: Dict[str, Any]) -> List[Dict[str, Any]]:
        opp_id = item.get("opportunity_id") or item.get("key") or item.get("solicitation_number")
        if opp_id:
            res = self.http_client.get_json("https://www.highergov.com/api-external/document/", params={"api_key": self.api_key, "opportunity_id": opp_id})
            docs = res.get("results") or res.get("documents") or []
            if docs: return docs

        doc_path = item.get("document_path")
        if doc_path:
            url = doc_path if doc_path.startswith("http") else f"https://www.highergov.com{doc_path}" if doc_path.startswith("/") else "https://www.highergov.com/api-external/document/"
            params = {"api_key": self.api_key, "document_path": doc_path} if not doc_path.startswith("http") and not doc_path.startswith("/") else {"api_key": self.api_key}
            res = self.http_client.get_json(url, params)
            docs = res.get("results") or res.get("documents") or []
            if docs: return docs

        for key in ["documents", "attachments", "files"]:
            if isinstance(item.get(key), list) and item[key]:
                return item[key]
        return []

class SlackService:
    def __init__(self, token: str, channel_id: str, sender_name: str, http_client: ResilientHttpClient, api_key: str):
        self.client = WebClient(token=token)
        self.channel_id = channel_id
        self.sender_name = sender_name
        self.http_client = http_client
        self.api_key = api_key

    def post_tender(self, item: Dict[str, Any], highergov_link: str, hg_client: HigherGovClient) -> bool:
        title = item.get("title") or "Not Provided"
        agency = DataCleaner.clean_agency(item)
        summary = DataCleaner.clean_summary(item)
        location = DataCleaner.clean_location(item)
        contact = DataCleaner.clean_contact(item)
        due_date = DataCleaner.clean_due_date(item)
        solicitation_id = DataCleaner.clean_solicitation_id(item)
        est_value = DataCleaner.clean_est_value(item)
        
        notice_type = item.get("type") or item.get("notice_type") or "RFP"
        notice_type = str(notice_type).upper() if DataCleaner.is_valid(notice_type) else "RFP"

        main_text = (
            f"Topic : {agency} — {title} | "
            f"Summary : {summary} | "
            f"Location : {location} | "
            f"Contact: {contact} | "
            f"Due Date : {due_date} | "
            f"Solicitation ID : {solicitation_id} | "
            f"Est. Value : {est_value} | "
            f"Type : {notice_type}"
        )

        try:
            main_res = self.client.chat_postMessage(channel=self.channel_id, text=main_text, username=self.sender_name)
            parent_ts = main_res["ts"]
            time.sleep(1)
        except SlackApiError as e:
            logger.error(f"Failed to post main message: {e}")
            return False

        # 2. Upload documents into Thread 1
        docs_found = hg_client.fetch_documents(item)
        uploaded_any = False

        for doc in docs_found:
            file_url = doc.get("download_url") or doc.get("url") or doc.get("file_url")
            file_name = doc.get("file_name") or doc.get("title") or doc.get("name") or "Tender_Document.pdf"
            
            if file_url:
                file_bytes = self.http_client.get_bytes_safe(file_url, api_key=self.api_key)
                if file_bytes:
                    try:
                        ext = os.path.splitext(file_name)[1] or ".pdf"
                        with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp:
                            tmp.write(file_bytes)
                            tmp_path = tmp.name

                        try:
                            self.client.files_upload_v2(
                                channel=self.channel_id,
                                thread_ts=parent_ts,
                                filename=file_name,
                                file=tmp_path,
                                title=file_name
                            )
                            uploaded_any = True
                            time.sleep(1)
                        finally:
                            if os.path.exists(tmp_path):
                                os.remove(tmp_path)
                    except SlackApiError as e:
                        logger.warning(f"Slack upload failed for {file_name}: {e}.")

        if not uploaded_any:
            try:
                self.client.chat_postMessage(channel=self.channel_id, thread_ts=parent_ts, text="📄 *Documents:* No attached files published for this solicitation.", username=self.sender_name)
                time.sleep(1)
            except SlackApiError: pass

        # 3. Post HigherGov Link into Thread 2
        try:
            self.client.chat_postMessage(channel=self.channel_id, thread_ts=parent_ts, text=f"HigherGov Tender Link: {highergov_link}", username=self.sender_name)
            time.sleep(1)
        except SlackApiError as e:
            logger.error(f"Failed to post link: {e}")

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
    state_store = StateStore(config.STATE_FILE_PATH)
    hg_client = HigherGovClient(http_client, config.HIGHERGOV_API_KEY)
    slack_service = SlackService(config.SLACK_BOT_TOKEN, config.SLACK_CHANNEL_ID, config.SENDER_NAME, http_client, config.HIGHERGOV_API_KEY)

    collected_count = 0
    new_seen_ids = []

    logger.info(f"Starting tender fetch. Target: {config.MAX_TENDERS_PER_RUN} Active tenders.")

    try:
        for naics_code in config.NAICS_CODES:
            if collected_count >= config.MAX_TENDERS_PER_RUN:
                break

            opportunities = hg_client.fetch_opportunities(naics_code)
            for item in opportunities:
                if collected_count >= config.MAX_TENDERS_PER_RUN:
                    break
                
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
        logger.info(f"✅ Run complete. Successfully processed {collected_count} active tenders.")
    
    finally:
        http_client.session.close()

if __name__ == "__main__":
    main()
