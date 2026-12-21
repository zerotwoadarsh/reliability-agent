"""Resolve: failed Airflow task -> diagnosis -> engineer thread + business update (+ automatic all-clear)."""
import re
import textwrap
import time
import json
import re
import textwrap
import time

from agent.core import airflow_tools, git_tools, impact, llm, memory, slack_tools

LOG_WAIT_SECONDS = 6        # the failure callback fires before Airflow has finished writing the log
CANDIDATE_DISTANCE = 0.6    # past incidents closer than this are shown to the LLM, which decides if they apply

CATEGORY_LABELS = {
    "code_change": "Code change",
    "data_quality": "Data quality",
    "upstream_timing": "Upstream timing",
    "permissions": "Permissions / credentials",
    "infrastructure": "Infrastructure",
    "unknown": "Unknown",
}
CONFIDENCE_VALUES = {"high": 0.9, "medium": 0.6, "low": 0.3}
BUSINESS_LABELS = {
    "delayed_no_action": ("⏳", "Delayed. No action needed from you."),
    "delayed_use_caution": ("⚠️", "Delayed. Please hold off relying on the affected dashboards until the all-clear."),
}

DIAGNOSIS_SCHEMA = {
    "type": "object",
    "properties": {
        "category": {"type": "string", "enum": list(CATEGORY_LABELS)},
        "root_cause": {"type": "string"},
        "evidence": {"type": "string"},
        "suspect_commit": {"type": ["string", "null"]},
        "matched_incident_id": {"type": ["string", "null"]},
        "fix_steps": {"type": "array", "items": {"type": "string"}},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "business_status": {"type": "string", "enum": list(BUSINESS_LABELS)},
        "business_message": {"type": "string"},
    },
    "required": [
        "category", "root_cause", "evidence", "suspect_commit", "matched_incident_id",
        "fix_steps", "confidence", "business_status", "business_message",
    ],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """You are the on-call assistant for a data pipeline that processes inflight viewership data (Airflow orchestrates dbt models on a Postgres warehouse). A pipeline task has failed. Diagnose it.

You are given the failed task, a trimmed log, recent git changes to pipeline code, and possibly similar past incidents. Follow these rules strictly:

1. Use only what is provided. Never invent log lines, file names, commit ids, numbers or dashboards.
2. category: code_change = a recent change to code, SQL or config broke the run; data_quality = the data itself violates a test or expectation (duplicates, nulls, unexpected values); upstream_timing = a source file or dependency has not arrived yet and nothing is actually broken; permissions = an authentication or access failure; infrastructure = a resource or system failure (memory, timeout, container); unknown = the material is not enough to tell.
3. suspect_commit: copy the exact id from RECENT CHANGES only if its diff plausibly causes the error (for example it renames or removes something the error says is missing). Otherwise null. Do not guess.
4. matched_incident_id: copy the exact id of a SIMILAR PAST INCIDENT only if it describes the same kind of failure with the same kind of cause. A past incident that merely involves the same DAG, or a different error, is NOT a match. If none matches, use null and reason from the log and the changes.
5. If you matched a past incident, base fix_steps on its documented fix, adapted to this run.
6. evidence: one exact log line (or one exact line from a diff) that best supports your diagnosis, copied verbatim, at most 200 characters.
7. fix_steps: 2 to 5 short, concrete steps an engineer can follow. Never suggest bypassing tests, auto-merging, or deleting data without confirming it first.Staging models are views, so data fixes happen in the raw source table.
8. confidence: high only if the log or a diff directly shows the cause; medium if it is likely; low if you are guessing.
9. business_status: delayed_no_action is the default. A failed run normally leaves dashboards showing the previous, correct data, so nothing is wrong with the numbers and business users have nothing to do. Use delayed_use_caution only if the log suggests incorrect data may already have been published to dashboards.
10. business_message: one or two plain-English sentences for non-technical stakeholders. No technical terms (no dbt, DAG, SQL, tests, column or model names). Say what is affected and what happens next. Never promise a time, never blame a person or team, and do not list dashboard names (they are added separately).Avoid time words such as "shortly", "soon" or "today"."""


# ---------- log handling ----------
_PREFIXES = (
    re.compile(r"^\[\d{4}-\d{2}-\d{2}[ T][\d:.,+Z-]+\]\s*(?:[A-Z]+\s+-\s+)?"),   # [2026-12-19 19:40:05] INFO -
    re.compile(r"^\d{2}:\d{2}:\d{2}(?:\.\d+)?\s+"),                              # 19:40:05  (dbt)
)
_ERROR_HINTS = (
    "error", "failure in test", "does not exist", "not found", "denied", "timeout",
    "timed out", "authentication failed", "got ", "killed", "exit code", "return code",
    "bash command failed", "task failed with exception",
)
_GENERIC = ("exit code", "return code", "bash command failed", "task failed with exception")


def clean_log(text: str) -> str:
    """Drop timestamps (noise for the LLM, and they make cached responses impossible to reuse)."""
    out = []
    for line in text.splitlines():
        line = line.rstrip()
        for p in _PREFIXES:
            line = p.sub("", line, count=1)
        if line.strip():
            out.append(line)
    return "\n".join(out)


def _split_error_lines(log: str) -> tuple[list[str], list[str]]:
    specific, generic, seen = [], [], set()
    for line in log.splitlines():
        low = line.lower()
        if not any(h in low for h in _ERROR_HINTS):
            continue
        s = line.strip()[:200]
        if s in seen:
            continue
        seen.add(s)
        (generic if any(g in low for g in _GENERIC) else specific).append(s)
    return specific, generic


def error_lines(log: str, limit: int = 6) -> list[str]:
    specific, generic = _split_error_lines(log)
    return (specific or generic)[:limit]


def fetch_log(dag_id: str, run_id: str, task_id: str, error: str | None) -> str:
    """Get the failed task's trimmed log from Airflow, retrying while the log is still being written."""
    text = ""
    for attempt in range(3):
        time.sleep(LOG_WAIT_SECONDS if attempt == 0 else 5)
        try:
            tis = {t["task_id"]: t for t in airflow_tools.failed_tasks(dag_id, run_id)}
            try_number = tis.get(task_id, {}).get("try_number", 1)
            text = airflow_tools.task_log(dag_id, run_id, task_id, try_number)
        except Exception as e:  # noqa: BLE001
            text = f"(could not read the Airflow log: {e})"
            continue
        if _split_error_lines(clean_log(text))[0]:
            break
    if error:
        text += f"\nTask exception: {error}"
    return text


# ---------- context + diagnosis ----------
def assemble_context(dag_id: str, task_id: str, log: str, commits: list[dict]) -> dict:
    """Everything the LLM sees. Used by the live path and by scripts/test_resolve.py."""
    log = clean_log(log)
    lines = error_lines(log) or log.splitlines()[-5:]
    query = f"{dag_id} {task_id} " + " ".join(lines)
    search = memory.search_similar(query, k=3)
    matches = [m for m in search if m["distance"] <= CANDIDATE_DISTANCE]
    models = [m for m in impact.load()["models"] if m in log]
    return {
        "dag_id": dag_id,
        "task_id": task_id,
        "log": log,
        "commits": commits,
        "matches": matches,
        "search": search,          # all candidates with distances (for calibration/debugging)
        "dashboards": impact.impact_for(dag_id, models),
    }


def _safe_changes() -> list[dict]:
    try:
        return git_tools.recent_changes()
    except Exception as e:  # noqa: BLE001
        print(f"[resolve] could not read git history: {e}")
        return []


def render_prompt(ctx: dict) -> str:
    commits = "\n".join(
        f"- {c['sha']} | {c['date']} | {c['author']} | {c['subject']}\n"
        f"  files: {', '.join(c.get('files') or []) or '(unknown)'}\n"
        f"  diff:\n{textwrap.indent(c['diff'], '    ')}"
        for c in ctx["commits"]
    ) or "(no recent changes to pipeline code)"
    past = "\n\n".join(
        f"- id: {m['id']} (distance {m['distance']})\n{m['text']}" for m in ctx["matches"]
    ) or "(none found)"
    return (
        f"FAILED TASK\nDAG: {ctx['dag_id']}\nTask: {ctx['task_id']}\n\n"
        f"LOG (trimmed, oldest first)\n{ctx['log']}\n\n"
        f"RECENT CHANGES TO PIPELINE CODE (newest first)\n{commits}\n\n"
        f"SIMILAR PAST INCIDENTS\n{past}"
    )


def _canon_sha(value: str | None, ctx: dict) -> str | None:
    if not value:
        return None
    for c in ctx["commits"]:
        if c["sha"] and (c["sha"].startswith(value) or value.startswith(c["sha"])):
            return c["sha"]
    return None


def diagnose(ctx: dict) -> dict:
    d = llm.structured(SYSTEM_PROMPT, render_prompt(ctx), "diagnosis", DIAGNOSIS_SCHEMA)
    d["suspect_commit"] = _canon_sha(d["suspect_commit"], ctx)                      # never trust an invented sha
    ids = {m["id"] for m in ctx["matches"]}
    if d["matched_incident_id"] not in ids:                                         # nor an invented incident
        d["matched_incident_id"] = None
    return d


# ---------- Slack text ----------
def short_id(full: str | None) -> str | None:
    m = re.match(r"(INC-\d+)", full or "")
    return m.group(1) if m else full


def _cut(text: str, n: int = 2500) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def engineer_text(incident_id: int, ctx: dict, d: dict) -> str:
    lines = [
        f"🚨 *Incident #{incident_id}* · `{ctx['dag_id']}` › `{ctx['task_id']}` failed",
        f"*Category:* {CATEGORY_LABELS[d['category']]}    *Confidence:* {d['confidence'].capitalize()}",
        f"*Root cause:* {d['root_cause']}",
    ]
    commit = next((c for c in ctx["commits"] if c["sha"] == d["suspect_commit"]), None)
    if commit and commit["sha"] == "uncommitted":
        lines.append(f"*Suspect change:* uncommitted edits in {', '.join(f'`{f}`' for f in commit['files'])}")
    elif commit:
        lines.append(f"*Suspect commit:* `{commit['sha']}` “{commit['subject']}” ({commit['author']})")
    match = next((m for m in ctx["matches"] if m["id"] == d["matched_incident_id"]), None)
    if match:
        lines.append(f"🧠 *Seen before:* {short_id(match['id'])}: {match['title']}")
    else:
        lines.append("🆕 *New failure:* no similar past incident. Diagnosis is based on the log and recent changes.")
    lines.append("_Details are in the thread. Click a button once you have tried the fix._")
    return _cut("\n".join(lines))


def details_text(ctx: dict, d: dict) -> str:
    steps = "\n".join(f"{i}. {s}" for i, s in enumerate(d["fix_steps"], 1))
    text = f"*Evidence*\n```{d['evidence']}```\n*Suggested fix*\n{steps}"
    match = next((m for m in ctx["matches"] if m["id"] == d["matched_incident_id"]), None)
    if match:
        text += f"\n\n_The fix above follows {short_id(match['id'])} ({match['title']})._"
    return _cut(text)


def _dashboard_lines(dashboards: list[dict]) -> str:
    return "\n".join(
        f"• *{x['dashboard']}*: owner {x['owner']}, usually refreshes {x['refresh_time']}" for x in dashboards
    )


def business_text(incident_id: int, ctx: dict, d: dict) -> str:
    emoji, label = BUSINESS_LABELS[d["business_status"]]
    names = ", ".join(x["dashboard"] for x in ctx["dashboards"]) or "reporting dashboards"
    lines = [f"{emoji} *Data update: {names}*", f"*Status:* {label}", d["business_message"]]
    if ctx["dashboards"]:
        lines += ["", "*Affected dashboards*", _dashboard_lines(ctx["dashboards"])]
    lines += ["", f"_Reference: incident #{incident_id}. Engineering is on it, and you will get an all-clear here when it is resolved._"]
    return _cut("\n".join(lines))


# ---------- entry points ----------
def _post_fallback(incident_id: int, dag_id: str, task_id: str, err: Exception) -> int:
    print(f"[resolve] diagnosis failed for incident #{incident_id}: {err}")
    text = (f"🚨 *Incident #{incident_id}* · `{dag_id}` › `{task_id}` failed.\n"
            f"Automatic diagnosis was not available (`{type(err).__name__}`). Please check the Airflow logs.")
    msg = slack_tools.post("incidents", text, blocks=slack_tools.feedback_blocks(incident_id, text))
    memory.update_incident(incident_id, summary="(diagnosis unavailable)",
                           slack_channel=msg["channel"], slack_ts=msg["ts"])
    return incident_id


def handle_failure(dag_id: str, run_id: str, task_id: str | None, error: str | None = None) -> int:
    task_id = task_id or "unknown"
    recent = memory.find_recent_incident(dag_id, run_id, task_id)
    if recent:
        return recent["id"]

    incident_id = memory.create_incident(
        "resolve", dag_id=dag_id, run_id=run_id, task_id=task_id, summary="(diagnosing)"
    )
    try:
        log = fetch_log(dag_id, run_id, task_id, error)
        ctx = assemble_context(dag_id, task_id, log, _safe_changes())
        d = diagnose(ctx)
    except Exception as e:  # noqa: BLE001
        return _post_fallback(incident_id, dag_id, task_id, e)

    main = slack_tools.post(
        "incidents",
        f"Incident #{incident_id}: {dag_id} › {task_id} failed ({CATEGORY_LABELS[d['category']]})",
        blocks=slack_tools.feedback_blocks(incident_id, engineer_text(incident_id, ctx, d)),
    )
    slack_tools.post(main["channel"], details_text(ctx, d), thread_ts=main["ts"])
    memory.update_incident(
        incident_id,
        category=d["category"], summary=d["root_cause"], confidence=CONFIDENCE_VALUES[d["confidence"]],
        diagnosis={**d, "dashboards": [x["dashboard"] for x in ctx["dashboards"]]},
        slack_channel=main["channel"], slack_ts=main["ts"],
    )

    biz = slack_tools.post("business", business_text(incident_id, ctx, d))
    memory.update_incident(incident_id, business_channel=biz["channel"], business_ts=biz["ts"])
    return incident_id


def handle_success(dag_id: str, run_id: str | None = None) -> list[int]:
    """A run of this DAG succeeded: close every open incident for it and send the all-clear."""
    resolved = []
    for inc in memory.unresolved_for_dag(dag_id):
        memory.mark_resolved(inc["id"])
        resolved.append(inc["id"])

        if inc["slack_channel"] and inc["slack_ts"]:
            slack_tools.post(
                inc["slack_channel"],
                f"✅ *Incident #{inc['id']} resolved automatically.* `{dag_id}` completed successfully"
                + (f" (run `{run_id}`)" if run_id else "")
                + ". Click *Fix worked* above if the suggested fix is what resolved it.",
                thread_ts=inc["slack_ts"],
            )

        if inc["business_channel"] and inc["business_ts"]:
            diagnosis = json.loads(inc["diagnosis"]) if inc.get("diagnosis") else {}
            names = diagnosis.get("dashboards") or []
            text = "✅ *All clear.* The data pipeline has completed successfully."
            if names:
                text += " These dashboards are up to date again:\n" + "\n".join(f"• {n}" for n in names)
            text += f"\n_Reference: incident #{inc['id']}._"
            slack_tools.post(inc["business_channel"], text, thread_ts=inc["business_ts"], broadcast=True)
    return resolved