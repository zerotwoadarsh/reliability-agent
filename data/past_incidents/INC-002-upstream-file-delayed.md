# Monthly load started before the upstream source file arrived
- **Date:** 2026-02-05
- **DAG / task:** sport24_monthly / check_source_ready
- **Symptom:** The monthly DAG failed at the first task because the expected source file was not found. No data was loaded or changed.
- **Root cause:** Timing. The vendor delivered the monthly file about 3 hours later than the DAG schedule. This is not a code or data problem.
- **Fix:** No fix needed. Wait for the file, then re-trigger the DAG. Dashboards simply show last month's data until the load completes. Business users need a "delayed, no action needed" message.
- **Prevention:** Add a sensor that waits for the file instead of failing, and agree a delivery SLA with the vendor.