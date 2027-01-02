# Changelog

## 1.8.0 — Historical water insights

- Retry deferred usage or cost imports across restarts, including manual resyncs, within the rolling 35-day limit.
- Total Usage now uses `total` without a reset so downward corrections no longer imply meter resets. Earlier live statistics are not rewritten.
- Added consecutive reported use, a six-hour potential leak indicator independent of provider alerts, overnight usage, 7/30-day averages, abnormal use and a calendar-month cost estimate using Price Per Gallon.
- Added optional local Recorder context for irrigation zones and soil moisture in the latest completed water hour. No new utility endpoints or alert suppression.
- Added 30–360 minute polling options (60 by default), source freshness, API connectivity, last successful sync, allowlisted diagnostics and self-clearing Repairs.
- Query hourly dates in HA local time. Last Reading Time now identifies completed coverage, not future buckets. Incomplete windows report unknown instead of filling gaps with zeros. Upgrades may need a one-time statistics resync or time to build the local hourly cache.

See [setup, definitions and limitations](README.md#historical-water-insights-180). These are historical indicators, not real-time leak detection.
