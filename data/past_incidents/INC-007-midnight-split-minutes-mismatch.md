# Singular test failed: split minutes did not match session minutes
- **Date:** 2026-06-18
- **DAG / task:** sport24_daily / dbt_build
- **Symptom:** `assert_split_minutes_match_sessions` returned rows. Watch minutes for sessions crossing midnight were off by one hour.
- **Root cause:** A source change started sending session timestamps in local time instead of UTC, which broke the midnight boundary logic during the daylight saving shift.
- **Fix:** Normalised timestamps to UTC in staging and re-built the affected days.
- **Prevention:** Keep the midnight-split unit tests, including a case across a DST change.