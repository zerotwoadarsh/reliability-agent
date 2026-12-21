# accepted_values test failed: unknown airline name
- **Date:** 2026-05-27
- **DAG / task:** sport24_daily / dbt_build
- **Symptom:** `accepted_values_stg_sessions_airline` failed. A new airline name appeared in the data.
- **Root cause:** A new airline partner went live. The data was correct, but the test list had not been updated.
- **Fix:** Confirmed with the partnerships team that the airline was real, added it to the accepted values list, and re-ran the DAG.
- **Prevention:** Drive the accepted values from a reference table that the business updates when partners onboard.