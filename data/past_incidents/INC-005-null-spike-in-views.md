# Not-null test failed: NULL views from the source
- **Date:** 2026-05-02
- **DAG / task:** sport24_daily / dbt_build
- **Symptom:** `not_null_stg_sessions_views` failed with several hundred rows. The values were blank in the source file for one content provider.
- **Root cause:** The vendor's export job failed partway and wrote empty view counts instead of aborting.
- **Fix:** Asked the vendor to re-send the affected files, reloaded them, and re-ran the DAG.
- **Prevention:** Validate the source file (null rate per column) before loading it.