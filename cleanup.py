import os
import time
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

SLACK_BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN")
SLACK_CHANNEL_ID = os.getenv("SLACK_CHANNEL_ID")

slack_client = WebClient(token=SLACK_BOT_TOKEN)

def purge_bot_messages():
    try:
        # Get bot user ID
        auth_info = slack_client.auth_test()
        bot_user_id = auth_info["user_id"]
        print(f"Connected as Bot User ID: {bot_user_id}")

        # Fetch up to 200 recent messages from channel
        response = slack_client.conversations_history(channel=SLACK_CHANNEL_ID, limit=200)
        messages = response.get("messages", [])
        print(f"Found {len(messages)} total messages in channel.")

        deleted_count = 0
        for msg in messages:
            # Match messages sent by this bot app or under your sender name
            is_bot = (
                msg.get("bot_id") is not None 
                or msg.get("user") == bot_user_id 
                or msg.get("username") == "Shahedul Islam"
            )

            if is_bot:
                ts = msg.get("ts")
                try:
                    slack_client.chat_delete(channel=SLACK_CHANNEL_ID, ts=ts)
                    deleted_count += 1
                    print(f"Deleted message ts: {ts}")
                    time.sleep(1)  # Rate limit prevention
                except SlackApiError as e:
                    print(f"Failed to delete {ts}: {e.response['error']}")

        print(f"Cleanup complete. Deleted {deleted_count} messages.")

    except SlackApiError as e:
        print(f"Slack API Error: {e.response['error']}")

if __name__ == "__main__":
    purge_bot_messages()
