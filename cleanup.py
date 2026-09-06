import os
import time
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

SLACK_BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN")
SLACK_CHANNEL_ID = os.getenv("SLACK_CHANNEL_ID")

slack_client = WebClient(token=SLACK_BOT_TOKEN)

def purge_all_messages_and_threads():
    try:
        auth_info = slack_client.auth_test()
        bot_user_id = auth_info["user_id"]
        print(f"Connected as Bot User ID: {bot_user_id}")

        # Fetch top-level channel history
        response = slack_client.conversations_history(channel=SLACK_CHANNEL_ID, limit=200)
        messages = response.get("messages", [])
        print(f"Found {len(messages)} top-level entries in channel.")

        deleted_count = 0

        for msg in messages:
            parent_ts = msg.get("ts")
            
            # Check if this parent message has replies attached
            if msg.get("reply_count", 0) > 0 or "thread_ts" in msg:
                try:
                    # Fetch all child replies inside this thread
                    replies_res = slack_client.conversations_replies(
                        channel=SLACK_CHANNEL_ID, 
                        ts=parent_ts
                    )
                    thread_messages = replies_res.get("messages", [])
                    
                    # Delete child thread replies first
                    for reply in thread_messages:
                        reply_ts = reply.get("ts")
                        if reply_ts != parent_ts:  # Skip parent message during reply pass
                            try:
                                slack_client.chat_delete(channel=SLACK_CHANNEL_ID, ts=reply_ts)
                                deleted_count += 1
                                print(f"Deleted thread reply ts: {reply_ts}")
                                time.sleep(1)
                            except SlackApiError as e:
                                print(f"Failed to delete reply {reply_ts}: {e.response['error']}")

                except SlackApiError as e:
                    print(f"Could not fetch replies for parent {parent_ts}: {e.response['error']}")

            # Delete the top-level parent message or tombstone
            try:
                slack_client.chat_delete(channel=SLACK_CHANNEL_ID, ts=parent_ts)
                deleted_count += 1
                print(f"Deleted parent message ts: {parent_ts}")
                time.sleep(1)
            except SlackApiError as e:
                print(f"Failed to delete parent {parent_ts}: {e.response['error']}")

        print(f"Cleanup complete. Deleted {deleted_count} messages and thread replies.")

    except SlackApiError as e:
        print(f"Slack API Error: {e.response['error']}")

if __name__ == "__main__":
    purge_all_messages_and_threads()
