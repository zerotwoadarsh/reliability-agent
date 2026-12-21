"""Airflow -> agent callbacks. They never raise: a broken callback must not break the pipeline."""
import json
import os
import urllib.request

AGENT_URL = os.getenv("AGENT_URL", "http://host.docker.internal:8000")


def _post(path: str, payload: dict) -> None:
    try:
        req = urllib.request.Request(
            f"{AGENT_URL}{path}",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as e:  # noqa: BLE001
        print(f"[callbacks] could not reach the agent at {AGENT_URL}{path}: {e}")


def _ids(context) -> tuple[str | None, str | None, str | None]:
    ti = context.get("ti") or context.get("task_instance")
    dag = context.get("dag")
    dag_id = getattr(ti, "dag_id", None) or (dag.dag_id if dag else None)
    run_id = context.get("run_id") or getattr(ti, "run_id", None)
    return dag_id, run_id, getattr(ti, "task_id", None)


def notify_failure(context):
    dag_id, run_id, task_id = _ids(context)
    _post("/incident", {
        "dag_id": dag_id or "unknown",
        "run_id": run_id or "unknown",
        "task_id": task_id,
        "state": "failed",
        "error": str(context.get("exception") or "")[:1000],
    })


def notify_success(**context):
    dag_id, run_id, _ = _ids(context)
    _post("/dag_success", {"dag_id": dag_id or "unknown", "run_id": run_id})

def request_briefing(**context):
    dag_id, run_id, _ = _ids(context)
    _post("/briefing", {"dag_id": dag_id, "run_id": run_id})