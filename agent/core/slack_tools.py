from slack_sdk import WebClient

from agent.core.config import env

_client = None

_CHANNELS = {
    "incidents": ("SLACK_CHANNEL_INCIDENTS", "data-incidents"),
    "business": ("SLACK_CHANNEL_BUSINESS", "data-business-updates"),
    "briefings": ("SLACK_CHANNEL_BRIEFINGS", "data-briefings"),
}


def client() -> WebClient:
    global _client
    if _client is None:
        _client = WebClient(token=env("SLACK_BOT_TOKEN", required=True))
    return _client


def channel_name(key_or_name: str) -> str:
    if key_or_name in _CHANNELS:
        var, default = _CHANNELS[key_or_name]
        return env(var, default)
    return key_or_name


def post(channel: str, text: str, blocks: list | None = None,
         thread_ts: str | None = None, broadcast: bool = False) -> dict:
    """Post a message. `channel` is a key (incidents/business/briefings), a name, or a channel ID.
    broadcast=True also shows a thread reply in the channel itself.
    Returns {'channel': <id>, 'ts': <timestamp>}."""
    name = channel_name(channel)
    target = name if name.startswith(("C", "G")) and name.isupper() else f"#{name}"
    kwargs = {"channel": target, "text": text, "blocks": blocks, "thread_ts": thread_ts}
    if thread_ts and broadcast:
        kwargs["reply_broadcast"] = True
    resp = client().chat_postMessage(**kwargs)
    return {"channel": resp["channel"], "ts": resp["ts"]}


def update(channel_id: str, ts: str, text: str, blocks: list | None = None) -> None:
    client().chat_update(channel=channel_id, ts=ts, text=text, blocks=blocks)


def feedback_blocks(incident_id: int, text: str) -> list:
    """A message body with 'Fix worked' / 'Didn't work' buttons."""
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": text}},
        {
            "type": "actions",
            "block_id": f"feedback_{incident_id}",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "✅ Fix worked"},
                    "style": "primary",
                    "action_id": "fix_worked",
                    "value": str(incident_id),
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "❌ Didn't work"},
                    "action_id": "fix_failed",
                    "value": str(incident_id),
                },
            ],
        },
    ]