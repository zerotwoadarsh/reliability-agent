"""Offline check of the Resolve brain: canned failures -> real Chroma search + real LLM.
No Airflow or Slack needed.   Run from the repo root:  python -m scripts.test_resolve"""
import sys

from agent.core import memory
from agent.modules import resolve

OLD_COMMIT = {
    "sha": "9f8e7d6", "author": "Adarsh", "date": "2026-12-10 11:20:00 +0530",
    "subject": "Add engagement_rate to daily KPIs",
    "files": ["dbt_project/models/marts/fct_daily_kpis.sql"],
    "diff": "@@ -22,6 +22,7 @@\n     imputed_share,\n+    round(s.views::numeric / nullif(s.impressions, 0), 4) as engagement_rate,\n",
}
RENAME_COMMIT = {
    "sha": "a1b2c3d", "author": "Adarsh", "date": "2026-12-19 18:02:11 +0530",
    "subject": "Rename unique_viewers to uniq_viewers in staging",
    "files": ["dbt_project/models/staging/stg_sessions.sql"],
    "diff": "@@ -9,7 +9,7 @@\n     session_minutes,\n     views,\n-    unique_viewers,\n+    unique_viewers as uniq_viewers,\n     impressions,\n",
}

RENAME_LOG = """Running with dbt=1.9.0
Found 4 models, 1 seed, 33 data tests, 433 macros
Concurrency: 4 threads (target='dev')
1 of 33 START sql view model public.stg_sessions ........................ [RUN]
1 of 33 OK created sql view model public.stg_sessions ................... [CREATE VIEW in 0.09s]
12 of 33 START sql table model public.fct_daily_kpis ..................... [RUN]
12 of 33 ERROR creating sql table model public.fct_daily_kpis ............ [ERROR in 0.07s]
Completed with 1 error and 0 warnings:
Database Error in model fct_daily_kpis (models/marts/fct_daily_kpis.sql)
  column "unique_viewers" does not exist
  LINE 7:         sum(unique_viewers)                          as unique_viewers,
Done. PASS=19 WARN=0 ERROR=1 SKIP=13 TOTAL=33
Command exited with return code 1"""

DUP_LOG = """Running with dbt=1.9.0
Found 4 models, 1 seed, 33 data tests, 433 macros
10 of 33 START test unique_stg_sessions_session_id ....................... [RUN]
10 of 33 FAIL 9 unique_stg_sessions_session_id ........................... [FAIL 9 in 0.05s]
Completed with 1 error and 0 warnings:
Failure in test unique_stg_sessions_session_id (models/staging/schema.yml)
  Got 9 results, configured to fail if != 0
Done. PASS=14 WARN=0 ERROR=1 SKIP=18 TOTAL=33
Command exited with return code 1"""

DELAY_LOG = """Running command: ['/usr/bin/bash', '-c', 'if [ -f /usr/local/airflow/include/source_delayed.flag ]; then ...']
Output:
ERROR: expected source file sport24_monthly_export.csv not found; upstream delivery has not arrived yet
Command exited with return code 1
Task failed with exception
AirflowException: Bash command failed. The command returned a non-zero exit code 1."""

CREDS_LOG = """Running with dbt=1.9.0
Encountered an error:
Runtime Error
  Database error while listing schemas in database "sport24"
  Database Error
    connection to server at "host.docker.internal" (192.168.65.254), port 5433 failed: FATAL:  password authentication failed for user "dbt_user"
Command exited with return code 2"""

FIXTURES = [
    dict(name="1. column rename (new)", dag="sport24_daily", task="dbt_build", log=RENAME_LOG,
         commits=[RENAME_COMMIT, OLD_COMMIT], category="code_change", match=None, suspect="a1b2c3d"),
    dict(name="2. duplicate rows (seen)", dag="sport24_daily", task="dbt_build", log=DUP_LOG,
         commits=[OLD_COMMIT], category="data_quality", match="INC-001", suspect=None),
    dict(name="4. upstream delay (seen)", dag="sport24_monthly", task="check_source_ready", log=DELAY_LOG,
         commits=[OLD_COMMIT], category="upstream_timing", match="INC-002", suspect=None),
    dict(name="5. bad credentials (seen)", dag="sport24_daily", task="dbt_build", log=CREDS_LOG,
         commits=[OLD_COMMIT], category="permissions", match="INC-003", suspect=None),
]


def main() -> int:
    memory.ingest_past_incidents()
    perfect = 0
    for fx in FIXTURES:
        ctx = resolve.assemble_context(fx["dag"], fx["task"], fx["log"], fx["commits"])
        d = resolve.diagnose(ctx)
        matched = resolve.short_id(d["matched_incident_id"])
        checks = {
            "category": d["category"] == fx["category"],
            "match": matched == fx["match"],
            "suspect": d["suspect_commit"] == fx["suspect"],
        }
        perfect += all(checks.values())

        print("=" * 78)
        print(fx["name"], "->", "PASS" if all(checks.values()) else "CHECK")
        print("closest notes:", ", ".join(f"{resolve.short_id(m['id'])} ({m['distance']})" for m in ctx["search"]))
        print(f"got: category={d['category']} | match={matched} | suspect={d['suspect_commit']} | "
              f"confidence={d['confidence']} | business={d['business_status']}")
        print("failed checks:", [k for k, ok in checks.items() if not ok] or "none")
        print("\n--- Slack preview (engineer) ---")
        print(resolve.engineer_text(0, ctx, d))
        print(resolve.details_text(ctx, d))
        print("\n--- Slack preview (business) ---")
        print(resolve.business_text(0, ctx, d))

    print("=" * 78)
    print(f"{perfect}/{len(FIXTURES)} fixtures fully correct")
    return 0 if perfect == len(FIXTURES) else 1


if __name__ == "__main__":
    sys.exit(main())