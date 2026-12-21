# Airflow task killed with exit code -9
- **Date:** 2026-07-30
- **DAG / task:** sport24_monthly / dbt_build
- **Symptom:** The task ended abruptly with return code -9 and no dbt error message. It had been running normally for a few minutes.
- **Root cause:** The worker container ran out of memory while building the largest model and the operating system killed the process.
- **Fix:** Increased the worker memory limit and re-ran the DAG.
- **Prevention:** Reduce dbt threads for the monthly run and monitor worker memory.