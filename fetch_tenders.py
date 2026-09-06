import os
import requests

HIGHERGOV_API_KEY = os.getenv("HIGHERGOV_API_KEY")
SLACK_BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN")
SLACK_CHANNEL_ID = os.getenv("SLACK_CHANNEL_ID")
SENDER_NAME = "Shahedul Islam"

# All 26 target NAICS codes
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
        for item_id in seen_ids:
            f.write(f"{item_id}\n")

seen_ids = load_seen_ids()
new_seen_ids = set(seen_ids)
headers = {"Authorization": f"Bearer {SLACK_BOT_TOKEN}"}

for code in NAICS_CODES:
    url = "https://www.highergov.com/api-external/opportunity/"
    params = {"api_key": HIGHERGOV_API_KEY, "naics_code": code, "page_number": "1"}
    response = requests.get(url, params=params)
    
    if response.status_code != 200:
        continue

    data = response.json()

    for item in data.get("results", []):
        opp_id = str(item.get("opportunity_id") or item.get("solicitation_number") or item.get("title"))
        if opp_id in seen_ids:
            continue

        title = item.get("title", "N/A")
        agency = item.get("agency_name", "N/A")
        summary = item.get("synopsis") or item.get("description") or "N/A"
        location = item.get("place_of_performance") or item.get("pop_location") or "N/A"
        
        contact_name = item.get("primary_contact_name", "N/A")
        contact_email = item.get("primary_contact_email", "")
        contact = f"{contact_name} ({contact_email})" if contact_email else contact_name
        due_date = item.get("response_deadline", "N/A")
        link = item.get("ui_url", "#")

        # 1. Post Main Channel Message
        main_text = (
            f"Topic: {title} — {agency} | "
            f"Summary: {summary} | "
            f"Location: {location} | "
            f"Contact: {contact} | "
            f"Due Date: {due_date}"
        )

        res = requests.post(
            "https://slack.com/api/chat.postMessage",
            headers=headers,
            json={
                "channel": SLACK_CHANNEL_ID,
                "text": main_text,
                "username": SENDER_NAME
            }
        ).json()

        if not res.get("ok"):
            continue

        parent_ts = res.get("ts")

        # 2. Upload Tender Documents to Thread Reply 1
        doc_path = item.get("document_path")
        if doc_path:
            doc_res = requests.get(
                "https://www.highergov.com/api-external/document/",
                params={"api_key": HIGHERGOV_API_KEY, "document_path": doc_path}
            )
            if doc_res.status_code == 200:
                for doc in doc_res.json().get("results", []):
                    file_url = doc.get("download_url")
                    file_name = doc.get("file_name", "Tender_Document.pdf")
                    if file_url:
                        file_bytes = requests.get(file_url).content
                        requests.post(
                            "https://slack.com/api/files.upload_v2",
                            headers=headers,
                            data={
                                "channels": SLACK_CHANNEL_ID,
                                "thread_ts": parent_ts,
                                "filename": file_name
                            },
                            files={"file": file_bytes}
                        )

        # 3. Post HigherGov Tender Link as Next Thread Reply
        requests.post(
            "https://slack.com/api/chat.postMessage",
            headers=headers,
            json={
                "channel": SLACK_CHANNEL_ID,
                "thread_ts": parent_ts,
                "text": f"HigherGov Tender Link: {link}",
                "username": SENDER_NAME
            }
        )

        new_seen_ids.add(opp_id)

save_seen_ids(new_seen_ids)
