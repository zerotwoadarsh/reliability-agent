# Smoke tests (all 4 must pass before Phase 1)

Run from the repo root, with your venv active and `.env` filled in.

| # | Command | Passes when |
|---|---------|-------------|
| 1 | `python smoke_tests/01_check_tools.py` | Docker, Astro, Python 3.11+, dbt found; then run `astro dev init` in `airflow/` (if empty) and `astro dev start` -> Airflow UI at http://localhost:8080 |
| 2 | `docker compose -f docker-compose.warehouse.yml up -d` then `python smoke_tests/02_postgres.py` then `cd dbt_project && dbt debug --profiles-dir .` | Postgres reachable, `dbt debug` says "All checks passed" |
| 3 | `python smoke_tests/03_slack_hello.py` | "hello" appears in #data-incidents |
| 4 | `python smoke_tests/04_openai_json.py` | Prints a valid JSON object |
| bonus | `python smoke_tests/05_github.py` | Token can see your repo |
