# Changelog

## 1.8.1 — Display updates

- Shorter sentence-case labels for entities, settings and actions. Cycle and calendar-month estimates remain distinct.
- Added icons for consecutive hours, overnight usage and daily averages.
- Suggested display precision: two decimals for USD estimates, one for gallon readings and daily averages, none for counts and hours. No changes to native values, units, price precision, IDs, statistics or automation targets.

<details>
<summary>Changed default entity names (without the device prefix)</summary>

| Previous | New |
|---|---|
| Total Usage | Total usage |
| Daily Usage | Daily usage |
| Last Reading Time | Last reading |
| Serial Number | Serial number |
| Service Address | Service address |
| Billing Cycle Forecast | Cycle usage forecast |
| Forecasted Cost | Cycle cost estimate |
| Active Alerts | Active alerts |
| Billing Cycle Usage | Billing cycle usage |
| Neighborhood Average Usage | Neighborhood average |
| Leak Alert | Leak alert |
| Resync Statistics | Resync statistics |
| Billing Cycle Limit | Billing cycle limit |
| Price Per Gallon | Price per gallon |
| Vacation Mode | Vacation mode |
| Consecutive hours of reported use | Consecutive usage hours |
| 7-day average daily usage | 7-day daily average |
| 30-day average daily usage | 30-day daily average |
| Projected monthly cost | Monthly cost estimate |
| Potential leak (hourly pattern) | Potential leak (hourly) |
| Source stale | Stale data |

</details>

## 1.8.0 — Historical water insights

- Retry deferred usage or cost imports across restarts, including manual resyncs, within the rolling 35-day limit.
- Total Usage now uses `total` without a reset so downward corrections no longer imply meter resets. Earlier live statistics are not rewritten.
- Added consecutive reported use, a six-hour potential leak indicator independent of provider alerts, overnight usage, 7/30-day averages, abnormal use and a calendar-month cost estimate using Price Per Gallon.
- Added optional local Recorder context for irrigation zones and soil moisture in the latest completed water hour. No new utility endpoints or alert suppression.
- Added 30–360 minute polling options (60 by default), source freshness, API connectivity, last successful sync, allowlisted diagnostics and self-clearing Repairs.
- Query hourly dates in HA local time. Last Reading Time now identifies completed coverage, not future buckets. Incomplete windows report unknown instead of filling gaps with zeros. Upgrades may need a one-time statistics resync or time to build the local hourly cache.

See [setup, definitions and limitations](README.md#historical-water-insights-180). These are historical indicators, not real-time leak detection.
