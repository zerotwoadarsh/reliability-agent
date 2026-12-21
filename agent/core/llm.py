"""OpenAI calls with Structured Outputs, plus record/replay for demo day."""
import hashlib
import json

from openai import OpenAI

from agent.core.config import ROOT, env

CACHE_DIR = ROOT / "data" / "llm_cache"
_client = None


def client() -> OpenAI:
    global _client
    if _client is None:
        _client = OpenAI(api_key=env("OPENAI_API_KEY", required=True))
    return _client


def structured(system: str, user: str, schema_name: str, schema: dict) -> dict:
    """Return a dict that is guaranteed to match `schema` (a JSON schema)."""
    mode = env("LLM_MODE", "live")
    key = hashlib.sha256(
        json.dumps([system, user, schema_name, schema], sort_keys=True).encode()
    ).hexdigest()[:16]
    cache_file = CACHE_DIR / f"{key}.json"

    if mode == "replay" and cache_file.exists():
        return json.loads(cache_file.read_text())

    resp = client().chat.completions.create(
        model=env("OPENAI_MODEL", "gpt-4o-mini"),
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        response_format={
            "type": "json_schema",
            "json_schema": {"name": schema_name, "strict": True, "schema": schema},
        },
    )
    data = json.loads(resp.choices[0].message.content)

    if mode == "record":
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(data, indent=2))
    return data