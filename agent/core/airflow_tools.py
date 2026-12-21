"""Airflow 3 REST API (v2): run status and task logs."""
import requests

from agent.core.config import env

BASE = env("AIRFLOW_URL", "http://localhost:8080")
_token_cache: str | None = None

_KEYWORDS = (
    "error", "exception", "failed", "traceback", "exit code",
    "does not exist", "not found", "denied", "timeout", "refused",
)


def _token() -> str:
    global _token_cache
    if _token_cache:
        return _token_cache
    creds = {"username": env("AIRFLOW_USER", "admin"), "password": env("AIRFLOW_PASSWORD", "admin")}
    attempts = [
        lambda: requests.post(f"{BASE}/auth/token", json=creds, timeout=10),
        lambda: requests.get(f"{BASE}/auth/token", timeout=10),   # all-admins mode
    ]
    for attempt in attempts:
        try:
            r = attempt()
            if r.ok and "access_token" in r.json():
                _token_cache = r.json()["access_token"]
                return _token_cache
        except (requests.RequestException, ValueError):
            continue
    raise RuntimeError(f"Could not get an Airflow API token from {BASE}/auth/token")


def _get(path: str, params: dict | None = None, accept: str = "application/json"):
    global _token_cache
    for _ in range(2):
        r = requests.get(
            f"{BASE}{path}",
            params=params,
            headers={"Authorization": f"Bearer {_token()}", "Accept": accept},
            timeout=30,
        )
        if r.status_code == 401:
            _token_cache = None
            continue
        r.raise_for_status()
        return r
    raise RuntimeError("Airflow API returned 401 twice")


def recent_runs(dag_id: str, limit: int = 5) -> list[dict]:
    r = _get(f"/api/v2/dags/{dag_id}/dagRuns", {"order_by": "-run_after", "limit": limit})
    return r.json()["dag_runs"]


def failed_tasks(dag_id: str, run_id: str) -> list[dict]:
    r = _get(f"/api/v2/dags/{dag_id}/dagRuns/{run_id}/taskInstances")
    return [t for t in r.json()["task_instances"] if t["state"] in ("failed", "upstream_failed")]


def run_state(dag_id: str, run_id: str) -> str:
    return _get(f"/api/v2/dags/{dag_id}/dagRuns/{run_id}").json()["state"]


def task_log(dag_id: str, run_id: str, task_id: str, try_number: int = 1, max_chars: int = 4000) -> str:
    r = _get(f"/api/v2/dags/{dag_id}/dagRuns/{run_id}/taskInstances/{task_id}/logs/{try_number}")
    if "json" in r.headers.get("content-type", ""):
        content = r.json().get("content", [])
        lines = [c.get("event", "") if isinstance(c, dict) else str(c) for c in content]
        text = "\n".join(lines)
    else:
        text = r.text
    return trim_log(text, max_chars)


def trim_log(text: str, max_chars: int = 4000, tail_lines: int = 30) -> str:
    """Keep error-looking lines from earlier in the log plus the tail. Saves tokens, keeps the cause."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    head, tail = lines[:-tail_lines], lines[-tail_lines:]
    hits = [ln for ln in head if any(k in ln.lower() for k in _KEYWORDS)][:40]
    parts = hits + (["... (trimmed) ..."] if hits else []) + tail
    return "\n".join(parts)[-max_chars:]