# Duplicate rows in staging after source file was re-delivered
- **Date:** 2026-03-14
- **DAG / task:** sport24_daily / dbt_build
- **Symptom:** dbt test `unique_stg_sessions_session_id` failed. Views for one airline were roughly double the usual value. Downstream marts were skipped.
- **Root cause:** The upstream vendor re-sent the previous day's file for one airline. The load appended it, so every session for that airline-day appeared twice.
- **Fix:** Deleted the duplicated rows from the raw table for that airline and date (keep one copy per session_id), then re-ran the nightly DAG. Confirmed the unique test passed.
- **Prevention:** Make the load idempotent (replace the airline-day partition instead of appending). Ask the vendor to stop re-delivering files.