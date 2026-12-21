# Mart build failed on a query timeout
- **Date:** 2026-04-09
- **DAG / task:** sport24_daily / dbt_build
- **Symptom:** `canceling statement due to statement timeout` while building a mart model. Staging models built fine.
- **Root cause:** The warehouse was busy with an ad-hoc analyst query at the same time, so the mart's aggregation ran past the timeout.
- **Fix:** Re-ran the DAG after the competing query finished. Raised the statement timeout for the dbt user.
- **Prevention:** Schedule heavy models outside business hours and move ad-hoc work to a separate compute pool.