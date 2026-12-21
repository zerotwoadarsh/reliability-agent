# Authentication failed after warehouse password rotation
- **Date:** 2026-01-22
- **DAG / task:** sport24_daily / dbt_build
- **Symptom:** `FATAL: password authentication failed for user` at the start of the dbt task. All tasks that touch the warehouse failed.
- **Root cause:** The service account password was rotated, but the Airflow connection still held the old one.
- **Fix:** Updated the password in the Airflow connection and re-ran the DAG.
- **Prevention:** Rotate credentials through a secrets manager that Airflow reads from, and alert before expiry.