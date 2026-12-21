"""Phase 2 checks. Run from the repo root:  python -m scripts.test_core"""
import json
import sys

from agent.core import airflow_tools, git_tools, impact, llm, memory, slack_tools, warehouse

results = []


def check(name, fn):
    try:
        detail = fn()
        results.append(True)
        print(f"[PASS] {name}" + (f"  ->  {detail}" if detail else ""))
    except Exception as e:  # noqa: BLE001
        results.append(False)
        print(f"[FAIL] {name}  ->  {type(e).__name__}: {e}")


def t_llm():
    schema = {
        "type": "object",
        "properties": {"category": {"type": "string", "enum": ["code_change", "data_quality", "timing"]}},
        "required": ["category"],
        "additionalProperties": False,
    }
    out = llm.structured("Classify the incident.", "The source file arrived 3 hours late.", "smoke", schema)
    return json.dumps(out)


def t_warehouse():
    rows = warehouse.query("select count(*) as n from fct_daily_kpis")
    try:
        warehouse.query("delete from fct_daily_kpis")
        raise AssertionError("write was NOT blocked")
    except ValueError:
        pass
    return f"{rows[0]['n']} rows in fct_daily_kpis; writes blocked"


def t_slack():
    msg = slack_tools.post("briefings", "Phase 2 core test :white_check_mark:")
    return f"posted ts={msg['ts']}"


def t_airflow():
    runs = airflow_tools.recent_runs("sport24_daily", limit=3)
    return ", ".join(f"{r['dag_run_id'][:28]}={r['state']}" for r in runs) or "no runs yet"


def t_git():
    commits = git_tools.recent_commits(3)
    return f"{len(commits)} commits, latest: {commits[0]['sha']} {commits[0]['subject'][:40]}" if commits else "no commits"


def t_memory_sqlite():
    memory.init_db()
    iid = memory.create_incident("resolve", dag_id="sport24_daily", summary="core test")
    memory.record_feedback(iid, "worked")
    row = memory.get_incident(iid)
    assert row["status"] == "fix_confirmed"
    return f"incident #{iid} round-trip ok"


def t_memory_chroma():
    n = memory.ingest_past_incidents()
    dup = memory.search_similar("dbt unique test failed, duplicate session_id rows after redelivery", k=2)
    delay = memory.search_similar("monthly DAG failed because the source file has not arrived yet", k=2)
    rename = memory.search_similar('column "unique_viewers" does not exist in stg_sessions', k=2)
    print(f"        duplicates query -> {dup[0]['id']} (distance {dup[0]['distance']})")
    print(f"        delay query      -> {delay[0]['id']} (distance {delay[0]['distance']})")
    print(f"        rename query     -> {rename[0]['id']} (distance {rename[0]['distance']})  <- should be the weakest")
    assert dup[0]["id"].startswith("INC-001") and delay[0]["id"].startswith("INC-002")
    return f"{n} notes embedded"


def t_impact():
    out = impact.impact_for("sport24_daily", ["fct_daily_kpis"])
    return ", ".join(d["dashboard"] for d in out)


check("llm.structured", t_llm)
check("warehouse.query (read-only)", t_warehouse)
check("slack_tools.post", t_slack)
check("airflow_tools.recent_runs", t_airflow)
check("git_tools.recent_commits", t_git)
check("memory (SQLite)", t_memory_sqlite)
check("memory (Chroma search)", t_memory_chroma)
check("impact.impact_for", t_impact)

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)