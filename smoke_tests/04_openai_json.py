"""Smoke test 4: OpenAI returns schema-valid JSON (Structured Outputs)."""
import os, json, sys
from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()
client = OpenAI()
schema = {
    "name": "smoke",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {"status": {"type": "string"}, "category": {"type": "string", "enum": ["code_change", "data_quality", "timing", "permissions"]}},
        "required": ["status", "category"],
        "additionalProperties": False,
    },
}
try:
    r = client.chat.completions.create(
        model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
        messages=[{"role": "user", "content": "Reply with status 'ok' and category 'timing'."}],
        response_format={"type": "json_schema", "json_schema": schema},
    )
    data = json.loads(r.choices[0].message.content)
    print("[PASS]", data)
except Exception as e:
    print("[FAIL]", e); sys.exit(1)
