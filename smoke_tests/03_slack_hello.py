"""Smoke test 3: bot can post to Slack."""
import os, sys
from dotenv import load_dotenv
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

load_dotenv()
client = WebClient(token=os.environ["SLACK_BOT_TOKEN"])
channel = os.getenv("SLACK_CHANNEL_INCIDENTS", "data-incidents")
try:
    print("[PASS] auth as", client.auth_test()["user"])
    client.chat_postMessage(channel=f"#{channel}", text="hello from the Reliability Agent :wave:")
    print(f"[PASS] posted to #{channel}")
except SlackApiError as e:
    print("[FAIL]", e.response["error"])
    print("Hint: invite the bot with `/invite @YourBot` in the channel, and check scopes chat:write, channels:read.")
    sys.exit(1)
