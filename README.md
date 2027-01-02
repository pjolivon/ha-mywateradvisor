# MyWaterAdvisor for Home Assistant

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=pjolivon&repository=ha-mywateradvisor&category=integration)
[![License: MIT][license-badge]][license-url]

Custom Home Assistant integration for the **MyWaterAdvisor** customer portal
(the "Harmony Encore" water-meter platform used by [mywateradvisor2.com](https://mywateradvisor2.com)
and similar utility-branded portals).

Polls your water utility's portal hourly by default and exposes consumption, cost,
leak alerts, billing-cycle usage/forecast, and vacation mode as native Home
Assistant entities — with full history backfilled into the **Energy**
dashboard.

> **Disclaimer:** This integration talks to reverse-engineered, undocumented
> endpoints (see [`api.py`](custom_components/mywateradvisor/api.py) for the
> confirmed request/response shapes). It is not affiliated with or endorsed
> by MyWaterAdvisor, Harmony Encore, or Master Meter. Endpoints may change or
> break without notice.

## Features

- **Energy dashboard integration** — real hourly consumption and a computed
  cost backfilled as external statistics (`Water Meter Consumption` /
  `Water Meter Cost`), independent of the live entities so dashboard history
  survives reloads and account re-adds.
- **Leak and alert monitoring** — a `Leak Alert` binary sensor plus an
  `Active Alerts` count sourced from the portal's own alerting.
- **Vacation mode** — toggle a switch to schedule/cancel a vacation, or call
  a service for a specific date range and daily limit.
- **Billing-cycle tracking** — usage so far, an end-of-cycle forecast, and an
  editable consumption budget synced back to the portal.
- **Reauth support** — a failed login prompts Home Assistant's standard
  re-authentication flow instead of silently going unavailable.

## Installation

### HACS (recommended)

1. In HACS, go to **Integrations → ⋮ → Custom repositories**.
2. Add this repository URL with category **Integration**.
3. Install **MyWaterAdvisor**, then restart Home Assistant.

### Manual

1. Copy `custom_components/mywateradvisor` into your Home Assistant
   `config/custom_components/` directory.
2. Restart Home Assistant.

## Configuration

Configuration is done entirely through the UI:

**Settings → Devices & Services → Add Integration → MyWaterAdvisor**

Enter the email and password you use to log into the MyWaterAdvisor portal.

## Historical water insights (1.8.0)

These are **reported hours, not live flow**. The portal can publish late, revise
past hours, or fill hours with zeros. A zero is a reported value, not proof that
no water is flowing. Check the meter and the utility directly if you suspect a
leak. Do not use these signals alone to operate a shutoff valve.

1. Check that Home Assistant's time zone matches the utility's local clock.
2. Under **Settings → Devices & services → MyWaterAdvisor → Configure**, set
   the poll interval (30–360 minutes, default 60). Saving reloads the entry.
   Polling faster does not make the utility publish faster.
3. Set **Price Per Gallon** on the Water Meter device to your variable USD rate.
   Divide a rate quoted per thousand gallons by 1,000. The initial rate is
   $0.00439167 per gallon; it is not obtained from your bill.
4. Optionally select Rain Bird or other irrigation zone switches, binary sensors
   or valves and/or a percentage soil moisture sensor. Select entities that
   represent actual watering, not schedule enablement. Include them in Recorder.

| Entity | Meaning |
|---|---|
| Consecutive hours of reported use | Number of adjacent positive hours ending at Last Reading Time. A zero or gap stops the run. It is a lower bound if earlier history is missing; unknown on stale data. |
| Potential leak (hourly pattern) | On for at least six such hours. Off if an explicit zero breaks the run before six. Otherwise unknown, including stale coverage. Separate from the utility's **Leak Alert**. Normal use can trigger it. |
| Overnight usage | Gallons from local midnight up to 06:00 for the most recently ended night. Before 06:00 this is yesterday's window. |
| 7-day / 30-day average daily usage | Gallons per day over exactly the preceding 7 or 30 local calendar days, excluding today. |
| Abnormal usage yesterday | Yesterday used at least twice the daily average of the seven days immediately before it. Unknown for a zero baseline or incomplete days. |
| Projected monthly cost | 7-day daily average × days in this calendar month × Price Per Gallon. Not the portal billing-cycle forecast. Excludes fixed charges, taxes, tiers and seasonal changes. |
| Source stale | At the last successful poll, no usable completed hour was returned or its end was at least 24 hours old. This checks coverage, not meter health. |
| API health | Connectivity for the coordinator refresh. A valid empty hourly list can mean connected **and** stale. Optional portal alerts have their own `alerts_stale` indicator. |
| Last successful sync | Time of the last successful core poll, not a reading time. Remains visible with API health after a failed refresh while the entry is loaded. |

`dateTime` is interpreted as the hour **start**. Naive times use HA local time;
explicit offsets distinguish repeated DST hours. Insights, Energy statistics
and the recovery watermark skip open, future, estimated, invalid, date-only,
duplicate and ambiguous hours. If a response omits a stored hour at or after
the first hour being rewritten, the integration defers that statistics update
rather than changing cumulative sums across the gap. Local days can have
23 or 25 hours. Totals and averages need every hour in their window; a gap is
not zero. Daily Usage covers midnight through the last completed hour returned
for today, or is unknown if missing or interrupted. A new installation without
a successful statistics import does not report an initial zero total.

The integration stores up to 35 days of normalized hourly usage locally. Each
poll replaces the requested dates, normally the past three days through today.
On upgrade, allow time to accumulate history or enable the **Resync
Statistics** button (disabled by default) and press it once to request a wider backfill. This also reimports Energy
statistics; it cannot recover data the provider does not supply. No additional
portal calls are made for these insights.

Last successful sync and Last Reading Time describe the portal response, not
Recorder writes. If either usage or cost is deferred, the next poll retries
from the previous import boundary, even after restart. Manual resync keeps
the full rolling 35-day window until both submissions succeed. Older data can
age out, and Recorder accepting a submission does not confirm a database write.

**Total Usage** now uses `total` without a reset instead of `total_increasing`.
A downward revision counts as a negative change when received, not a new meter
cycle. This does not repair earlier live sensor statistics. Use the separate
**Water Meter Consumption** statistic for usage by the original hour.

**Historical context:** On Consecutive hours, `interval_start` identifies the
latest reported hour. Only that hour, from its start up to but not including its
end, is queried in local Recorder history. `irrigation_observed` means a selected
zone was on/open during it. False requires known off/closed history from the
start for every selected zone. `soil_moisture_percent` is the last recorded
percentage in effect during that hour, not necessarily a new measurement.
Missing or excluded history can leave attributes absent or unknown. Today's
entity states are never substituted. Context does not establish cause, change
water calculations or suppress either leak indicator.

**Troubleshooting:** Check Settings → System → Repairs for failed hourly requests
or stale data. Connectivity and coverage warnings clear independently on recovery;
authentication failures use HA reauthentication. Download diagnostics from the
integration entry for poll health, freshness flags, sync time, interval and
cached hour count. The integration payload excludes credentials, identifiers,
raw records, consumption values and entity selections. The separate opt-in Debug
sensor exposes raw rows locally; do not share its attributes publicly.

## Entities

| Entity | Type | Notes |
|---|---|---|
| Total Usage | Sensor | Correctable running total, gallons (`total`, no reset) |
| Daily Usage | Sensor | Resets at local midnight |
| Billing Cycle Usage | Sensor | Requires one valid portal daily total for each local date from cycle start through today, inclusive. Unknown if coverage is incomplete. The hourly spike limit does not apply to whole days. |
| Billing Cycle Forecast | Sensor | Portal's own end-of-cycle projection |
| Forecasted Cost | Sensor | Billing Cycle Forecast × Price Per Gallon |
| Neighborhood Average Usage | Sensor | Diagnostic — most recent completed month |
| Active Alerts | Sensor | Diagnostic — count of active portal alerts |
| Last Reading Time | Sensor | Diagnostic — start of the latest usable completed portal hour, not a physical read |
| Serial Number | Sensor | Diagnostic |
| Service Address | Sensor | Diagnostic |
| Debug | Sensor | Diagnostic, **disabled by default** — raw last-poll payload |
| Leak Alert | Binary sensor | On when the portal reports a suspected leak |
| Billing Cycle Limit | Number | Editable consumption budget sent to the portal |
| Price Per Gallon | Number | Local USD/gallon rate for statistics and both cost estimates |
| Vacation Mode | Switch | On schedules a 30-day vacation from today; off cancels it |

## Services

All four services accept an optional `device_id` to target one account;
omitted, they apply to every configured MyWaterAdvisor account.

| Service | Description |
|---|---|
| `mywateradvisor.schedule_vacation` | Schedule a specific start/end date and optional daily limit |
| `mywateradvisor.cancel_vacation` | Cancel a vacation by ID, or the currently active one |
| `mywateradvisor.clear_billing_cycle_limit` | Remove the configured consumption budget |
| `mywateradvisor.resync_statistics` | Request a wider hourly refresh and statistics reimport |

## Reliability changes in 1.7.5

A failed or malformed alert response now means **unknown**, not “no leak.” A valid empty list still means off and zero active alerts. Check `alerts_stale` and `alerts_last_success` before using cached alert details. In automations, test explicitly for `off` rather than treating any state other than `on` as safe.

Parallel reads share a login refresh. Transient reads can retry twice, with a maximum delay of 30 seconds per retry. Writes are not replayed: after a timeout, check the portal before repeating a vacation or limit change. Errors no longer include raw provider response bodies.

## Known limitations

- The portal's `avghouseholds` (Neighborhood Average) response shape is
  unconfirmed against a live account and is parsed defensively.
- The API is undocumented and reverse-engineered — see `scripts/diagnose_api.py`
  for a standalone credential/endpoint troubleshooting tool.

## License

[MIT](LICENSE)

[license-badge]: https://img.shields.io/badge/license-MIT-blue.svg
[license-url]: LICENSE
