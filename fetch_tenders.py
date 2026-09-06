import os
import re
import time
import requests
from datetime import datetime
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

HIGHERGOV_API_KEY = os.getenv("HIGHERGOV_API_KEY")
SLACK_BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN")
SLACK_CHANNEL_ID = os.getenv("SLACK_CHANNEL_ID")
SENDER_NAME = "Shahedul Islam"

MAX_TENDERS_PER_RUN = 10  # Process exactly 10 tenders per manual run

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

def slugify(text):
    text = re.sub(r'[^\w\s-]', '', str(text)).strip().lower()
    return re.sub(r'[-\s]+', '-', text)

def build_highergov_url(item):
    ui_url = item.get("ui_url") or item.get("url")
    if ui_url and ui_url != "#" and "highergov.com/contract-opportunity/" in ui_url:
        return ui_url
    
    title = item.get("title") or "opportunity"
    key = item.get("key") or item.get("opportunity_key") or item.get("opportunity_id") or item.get("solicitation_number")
    
    if title and key:
        title_slug = slugify(title)[:50].strip("-")
        key_str = str(key).lower().strip()
        return f"https://www.highergov.com/contract-opportunity/{title_slug}-{key_str}/"
    elif key:
        return f"https://www.highergov.com/contract-opportunity/{key}/"
    return "https://www.highergov.com/contract-opportunity/"

def clean_agency(item):
    agency = item.get("agency_name") or item.get("agency") or item.get("department") or item.get("posted_agency")
    if isinstance(agency, dict):
        return agency.get("name") or agency.get("agency_name") or "Not Provided"
    return str(agency) if agency and str(agency) != "N/A" else "Not Provided"

def clean_location(item):
    loc = item.get("place_of_performance") or item.get("pop_location") or item.get("location")
    if isinstance(loc, dict):
        city = loc.get("city", "")
        state = loc.get("state", "")
        country = loc.get("country", "")
        parts = [p for p in [city, state, country] if p]
        if parts:
            return ", ".join(parts)
    elif loc and str(loc) != "N/A":
        return str(loc)
        
    state = item.get("state") or item.get("pop_state")
    city = item.get("city") or item.get("pop_city")
    if city or state:
        return f"{city + ', ' if city else ''}{state or ''}".strip(", ")
        
    return "Not Provided"

def clean_contact(item):
    contact_obj = item.get("primary_contact") or item.get("contact") or item.get("contacts")
    if isinstance(contact_obj, list) and len(contact_obj) > 0:
        contact_obj = contact_obj[0]
        
    if isinstance(contact_obj, dict):
        name = contact_obj.get("contact_name") or f"{contact_obj.get('contact_first_name', '')} {contact_obj.get('contact_last_name', '')}".strip()
        title = contact_obj.get("contact_title") or ""
        email = contact_obj.get("contact_email") or ""
        phone = contact_obj.get("contact_phone") or ""
        
        parts = []
        if name: parts.append(name)
        if title: parts.append(f"({title})")
        if email: parts.append(email)
        if phone: parts.append(phone)
        if parts:
            return ", ".join(parts)
            
    c_name = item.get("primary_contact_name") or item.get("contact_name")
    c_email = item.get("primary_contact_email") or item.get("contact_email")
    c_phone = item.get("primary_contact_phone") or item.get("contact_phone")
    
    parts = []
    if c_name and str(c_name) != "N/A": parts.append(str(c_name))
    if c_email and str(c_email) != "N/A": parts.append(str(c_email))
    if c_phone and str(c_phone) != "N/A": parts.append(str(c_phone))
    if parts:
        return ", ".join(parts)
        
    return "Not Provided"

def clean_due_date(item):
    raw_date = item.get("response_deadline") or item.get("due_date") or item.get("deadline_date") or item.get("close_date")
    if not raw_date or str(raw_date) == "N/A":
        return "Not Provided"
    try:
        dt = datetime.fromisoformat(str(raw_date).replace("Z", "+00:00"))
        return dt.strftime("%d-%b-%Y")
    except Exception:
        return str(raw_date)[:10]

def clean_summary(item):
    raw = item.get("synopsis") or item.get("description") or item.get("summary") or item.get("title") or "Not Provided"
    clean_text = re.sub(r'<[^>]+>', '', str(raw)).strip()
    sentences = re.split(r'(?<=[.!?]) +', clean_text)
    if sentences:
        summary_sentence = " ".join(sentences[:2])
        return summary_sentence[:300] + "..." if len(summary_sentence) > 300 else summary_sentence
    return "Not Provided"

def clean_est_value(item):
    val = item.get("estimated_value") or item.get("award_amount") or item.get("value") or item.get("potential_value")
    if val and str(val) != "N/A":
        if isinstance(val, (int, float)):
            return f"${val:,.2f}"
        return str(val)
    return "Not Disclosed"

def generate_key_details(item, summary_text):
    objective = item.get("title") or summary_text
    desc = item.get("description") or item.get("synopsis") or summary_text
    clean_desc = re.sub(r'<[^>]+>', '', str(desc))
    lines = [line.strip() for line in clean_desc.split("\n") if len(line.strip()) > 15]
    
    scope_bullets = lines[:3] if len(lines) >= 3 else [
        f"Execute procurement scope for {item.get('title', 'solicitation')}.",
        "Deliver all specified technical requirements per agency guidelines.",
        "Comply with performance milestones and reporting schedules."
    ]
    
    eval_method = item.get("evaluation_criteria") or item.get("award_type") or "Lowest Responsive Bidder / Best Value"
    terms = item.get("contract_term") or item.get("period_of_performance") or "Base Period + Option Years as specified"
    set_aside = item.get("set_aside") or item.get("type_of_set_aside") or "Full and Open / Unrestricted"
    
    bullets = "\n".join([f"    * {b}" for b in scope_bullets])
    
    return (
        f"**Key Details:**\n"
        f"* **Objective:** {objective}\n"
        f"* **Scope:**\n{bullets}\n"
        f"* **Evaluation:** {eval_method}\n"
        f"* **Terms:** {terms}\n"
        f"* **Special Notes:** {set_aside}"
    )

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

        title = item.get("title", "Not Provided")
        agency = clean_agency(item)
        summary = clean_summary(item)
        location = clean_location(item)
        contact = clean_contact(item)
        due_date = clean_due_date(item)
        solicitation_id = item.get("solicitation_number") or item.get("opportunity_id") or "Not Provided"
        est_value = clean_est_value(item)
        notice_type = str(item.get("type") or item.get("notice_type") or "RFP").upper()
        
        highergov_link = build_highergov_url(item)
        key_details_block = generate_key_details(item, summary)

        main_text = (
            f"Topic : {agency} — {title} | "
            f"Summary : {summary} | "
            f"Location : {location} | "
            f"Contact: {contact} | "
            f"Due Date : {due_date} | "
            f"Solicitation ID : {solicitation_id} | "
            f"Est. Value : {est_value} | "
            f"Type : {notice_type}\n\n"
            f"{key_details_block}"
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

        # 2. Upload Documents to Thread Reply 1 via HigherGov Document Endpoint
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
                print(f"Error fetching document endpoint for {opp_id}: {e}")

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

        # 3. Post Exact HigherGov Link to Thread Reply 2
        try:
            slack_client.chat_postMessage(
                channel=SLACK_CHANNEL_ID,
                thread_ts=parent_ts,
                text=f"HigherGov Tender Link: {highergov_link}",
                username=SENDER_NAME
            )
            time.sleep(1)
        except SlackApiError as e:
            print(f"Failed to post HigherGov link for {opp_id}: {e}")

        new_seen_ids.add(opp_id)
        collected_count += 1

save_seen_ids(new_seen_ids)
print(f"Successfully processed {collected_count} tenders.")
