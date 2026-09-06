import os
import time
import requests
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

HIGHERGOV_API_KEY = os.getenv("HIGHERGOV_API_KEY")
SLACK_BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN")
SLACK_CHANNEL_ID = os.getenv("SLACK_CHANNEL_ID")
SENDER_NAME = "Shahedul Islam"

MAX_TENDERS_PER_RUN = 10  # Strictly processes 10 new tenders per run

NAICS_CODES = [
    "541310", "531311", "531312", "561210", "561790", 
    "541511", "541512", "541519", "423430", "518210", 
    "541430", "541810", "512191", "711510", "541611", 
    "561110", "561499", "611430", "611710", "813410", 
    "722310", "424410", "423990", "424990", "524298", 
    "523930"
]

SEEN_FILE = "seen_ids.txt"

def load_seen_ids():
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE, "r") as f:
            return set(line.strip() for line in f if line.strip())
    return set()

def save_seen_ids(seen_ids):
    with open(SEEN_FILE, "w") as f:
        for item_id in sorted(seen_ids):
            f.write(f"{item_id}\n")

def parse_contact(item):
    contact_obj = item.get("primary_contact") or item.get("contact") or item.get("contacts")
    if isinstance(contact_obj, list) and len(contact_obj) > 0:
        contact_obj = contact_obj[0]
        
    if isinstance(contact_obj, dict):
        name = contact_obj.get("contact_name") or f"{contact_obj.get('contact_first_name', '')} {contact_obj.get('contact_last_name', '')}".strip()
        email = contact_obj.get("contact_email") or ""
        phone = contact_obj.get("contact_phone") or ""
        
        parts = []
        if name: parts.append(name)
        if email: parts.append(f"({email})")
        if phone: parts.append(f"[{phone}]")
        return " ".join(parts) if parts else "N/A"
        
    c_name = item.get("primary_contact_name") or item.get("contact_name")
    c_email = item.get("primary_contact_email") or item.get("contact_email")
    if c_name or c_email:
        return f"{c_name or 'N/A'} ({c_email or ''})".strip()
        
    return "N/A"

def parse_agency(item):
    agency = item.get("agency_name") or item.get("agency") or item.get("department") or item.get("posted_agency")
    if isinstance(agency, dict):
        return agency.get("name") or agency.get("agency_name") or "N/A"
    return str(agency) if agency else "N/A"

def parse_location(item):
    loc = item.get("place_of_performance") or item.get("pop_location") or item.get("location")
    if isinstance(loc, dict):
        city = loc.get("city", "")
        state = loc.get("state", "")
        country = loc.get("country", "")
        parts = [p for p in [city, state, country] if p]
        return ", ".join(parts) if parts else "N/A"
    return str(loc) if loc else "N/A"

def get_highergov_link(item):
    url = item.get("ui_url") or item.get("url") or item.get("highergov_url") or item.get("link")
    if url and url != "#":
        return url
    key = item.get("key") or item.get("opportunity_key")
    if key:
        return f"https://www.highergov.com/contract-opportunity/{key}/"
    opp_id = item.get("opportunity_id") or item.get("id")
    if opp_id:
        return f"https://www.highergov.com/contract-opportunity/{opp_id}/"
    sol_num = item.get("solicitation_number")
    if sol_num:
        return f"https://www.highergov.com/contract-opportunity/?search={sol_num}"
    return "https://www.highergov.com/contract-opportunity/"

slack_client = WebClient(token=SLACK_BOT_TOKEN)
seen_ids = load_seen_ids()
new_seen_ids = set(seen_ids)
collected_count = 0

for code in NAICS_CODES:
    if collected_count >= MAX_TENDERS_PER_RUN:
        break

    url = "https://www.highergov.com/api-external/opportunity/"
    params = {"api_key": HIGHERGOV_API_KEY, "naics_code": code, "page_number": "1"}
    
    try:
        response = requests.get(url, params=params, timeout=15)
        if response.status_code != 200:
            continue
        data = response.json()
    except Exception as e:
        print(f"Error fetching NAICS {code}: {e}")
        continue

    results = data.get("results", [])
    if not isinstance(results, list):
        continue

    for item in results:
        if collected_count >= MAX_TENDERS_PER_RUN:
            break

        opp_id = str(item.get("opportunity_id") or item.get("key") or item.get("solicitation_number") or item.get("title"))
        if not opp_id or opp_id in seen_ids:
            continue

        title = item.get("title", "N/A")
        agency = parse_agency(item)
        
        summary_raw = item.get("synopsis") or item.get("description") or item.get("summary") or "N/A"
        summary = summary_raw[:400] + "..." if len(summary_raw) > 400 else summary_raw
        
        location = parse_location(item)
        contact = parse_contact(item)
        due_date = item.get("response_deadline") or item.get("due_date") or item.get("deadline_date") or "N/A"
        link = get_highergov_link(item)

        main_text = (
            f"Topic: {title} — {agency} | "
            f"Summary: {summary} | "
            f"Location: {location} | "
            f"Contact: {contact} | "
            f"Due Date: {due_date}"
        )

        # 1. Post Main Channel Message
        try:
            main_res = slack_client.chat_postMessage(
                channel=SLACK_CHANNEL_ID,
                text=main_text,
                username=SENDER_NAME
            )
            parent_ts = main_res["ts"]
            time.sleep(1)
        except SlackApiError as e:
            print(f"Failed to post main message for {opp_id}: {e}")
            continue

        # 2. Upload Documents / Fallback Links to Thread Reply 1
        doc_path = item.get("document_path")
        docs_found = []
        
        if doc_path:
            try:
                doc_res = requests.get(
                    "https://www.highergov.com/api-external/document/",
                    params={"api_key": HIGHERGOV_API_KEY, "document_path": doc_path},
                    timeout=15
                )
                if doc_res.status_code == 200:
                    docs_found = doc_res.json().get("results", [])
            except Exception as e:
                print(f"Error fetching documents for {opp_id}: {e}")

        if not docs_found and isinstance(item.get("documents"), list):
            docs_found = item.get("documents")

        uploaded_any_doc = False
        if docs_found:
            for doc in docs_found:
                file_url = doc.get("download_url") or doc.get("url")
                file_name = doc.get("file_name") or doc.get("title") or "Tender_Document.pdf"
                
                if file_url:
                    try:
                        file_bytes = requests.get(file_url, timeout=30).content
                        slack_client.files_upload_v2(
                            channel=SLACK_CHANNEL_ID,
                            thread_ts=parent_ts,
                            filename=file_name,
                            content=file_bytes
                        )
                        uploaded_any_doc = True
                        time.sleep(1)
                    except Exception as e:
                        print(f"File upload failed for {file_name}: {e}")
                        try:
                            slack_client.chat_postMessage(
                                channel=SLACK_CHANNEL_ID,
                                thread_ts=parent_ts,
                                text=f"📄 *Document:* <{file_url}|{file_name}>",
                                username=SENDER_NAME
                            )
                            uploaded_any_doc = True
                            time.sleep(1)
                        except SlackApiError:
                            pass

        if not uploaded_any_doc:
            try:
                slack_client.chat_postMessage(
                    channel=SLACK_CHANNEL_ID,
                    thread_ts=parent_ts,
                    text="📄 *Documents:* No attached files published for this solicitation.",
                    username=SENDER_NAME
                )
                time.sleep(1)
            except SlackApiError:
                pass

        # 3. Post HigherGov Link to Thread Reply 2
        try:
            slack_client.chat_postMessage(
                channel=SLACK_CHANNEL_ID,
                thread_ts=parent_ts,
                text=f"HigherGov Tender Link: {link}",
                username=SENDER_NAME
            )
            time.sleep(1)
        except SlackApiError as e:
            print(f"Failed to post HigherGov link for {opp_id}: {e}")

        new_seen_ids.add(opp_id)
        collected_count += 1

save_seen_ids(new_seen_ids)
print(f"Successfully processed {collected_count} tenders.")
