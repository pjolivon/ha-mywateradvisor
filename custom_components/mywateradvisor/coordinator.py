"""Data update coordinator for MyWaterAdvisor."""
from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from math import isfinite
from time import monotonic
from typing import Any

from homeassistant.components.recorder import get_instance, history
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import VOLUME, UnitOfVolume
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import MyWaterAdvisorAuthError, MyWaterAdvisorClient, MyWaterAdvisorError
from .const import (
    ANOMALY_GALLONS_PER_HOUR,
    DEFAULT_POLL,
    DEFAULT_WATER_PRICE_PER_GALLON,
    DOMAIN,
    MAX_POLL,
    MIN_POLL,
)
from .insights import HOUR, insights

_LOGGER = logging.getLogger(__name__)

LOOKBACK = timedelta(days=3)
# How far back a single poll is allowed to reach to recover a gap (fresh
# install, or the coordinator/HA having been down or unavailable for a
# while). Without this, a plain `end - LOOKBACK` window permanently loses
# any consumption older than LOOKBACK the moment it ages out of range, with
# no way to ever recover it — confirmed to have dropped several real days
# of usage from the Energy dashboard after this integration's own
# multi-day outage during initial setup.
INITIAL_BACKFILL_LOOKBACK = timedelta(days=35)
AVG_HOUSEHOLDS_MONTHS = timedelta(days=365)
STORAGE_VERSION = 1

# Names shown for the backfilled statistics in the Energy dashboard's source picker.
EXTERNAL_STATISTIC_NAME = "Water Meter Consumption"
EXTERNAL_COST_STATISTIC_NAME = "Water Meter Cost"

_MONTHLY_LIMIT_KEYS = ("limit", "monthlyLimit", "value", "consumptionLimit", "dailyLimit")


def _coerce_limit(value) -> float | None:
    """The portal's GET returns {"limit": ...} where the value may be a number
    or a numeric string, and the string "null" (or empty) means "not set" —
    per the JS: e.limit && "null" !== e.limit ? e.limit : 0."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or stripped.lower() == "null":
            return None
        try:
            return float(stripped)
        except ValueError:
            return None
    return None


def _consumption(row: dict, *, hourly: bool) -> float | None:
    value = row.get("cons")
    if isinstance(value, bool) or row.get("estimationType") not in (0, None):
        return None
    try:
        gallons = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not isfinite(gallons) or gallons < 0 or (hourly and gallons > ANOMALY_GALLONS_PER_HOUR):
        return None
    return gallons


def _billing_total(readings: list, start: datetime, end: datetime) -> float:
    """Require exactly one valid reading per local calendar date, inclusive."""
    expected = (end.date() - start.date()).days + 1
    if not isinstance(readings, list) or not readings or len(readings) != expected:
        raise ValueError("Incomplete daily readings")
    seen = set()
    total = 0.0
    for row in readings:
        if not isinstance(row, dict):
            raise TypeError("Invalid daily reading")
        day = dt_util.as_local(datetime.fromisoformat(row["dateTime"])).date()
        gallons = _consumption(row, hourly=False)
        if gallons is None or day in seen or not start.date() <= day <= end.date():
            raise ValueError("Invalid daily coverage")
        seen.add(day)
        total += gallons
    if not isfinite(total):
        raise ValueError("Invalid daily total")
    return round(total, 2)


def _completed_hours(readings: list, end: datetime) -> dict[datetime, float]:
    """Count timestamp collisions before dropping invalid consumption values."""
    aligned = []
    for row in readings:
        if not isinstance(row, dict):
            continue
        raw_dt = row.get("dateTime")
        if not isinstance(raw_dt, str) or raw_dt[10:11] not in ("T", " "):
            continue
        try:
            # The portal returns naive "YYYY-MM-DDTHH:MM:SS" strings. The
            # reference project's documented assumption was that these are
            # UTC, but that's wrong: confirmed against a real account, two
            # ~100 gallon hourly spikes landed on the wrong side of a day
            # boundary under that assumption (the two days summed correctly,
            # ~5 gal apart, but split ~100 gal wrong between them) — and
            # exactly right once the naive value is treated as HA's own
            # local wall-clock time instead. as_local() on a naive datetime
            # stamps it with the local zone rather than converting, which is
            # what we want here; as_utc() then gives a proper tz-aware
            # instant (DST-safe) for the rest of the pipeline.
            stamp = datetime.fromisoformat(raw_dt)
            local = dt_util.as_local(stamp)
            if local.minute or local.second or local.microsecond:
                continue
            if (
                stamp.tzinfo is None
                and local.utcoffset() != local.replace(fold=1).utcoffset()
            ):
                continue  # Cannot align ambiguous or nonexistent local times to history.
            ts = dt_util.as_utc(local)
        except (ValueError, TypeError, OverflowError):
            continue
        if end - INITIAL_BACKFILL_LOOKBACK <= ts <= end - HOUR:
            aligned.append((ts, row))
    counts = Counter(ts for ts, _ in aligned)
    return {
        ts: gallons
        for ts, row in aligned
        if counts[ts] == 1 and (gallons := _consumption(row, hourly=True)) is not None
    }


def _parse_monthly_limit(raw) -> float | None:
    if isinstance(raw, (int, float, str)):
        return _coerce_limit(raw)
    if isinstance(raw, dict):
        for key in _MONTHLY_LIMIT_KEYS:
            if key in raw:
                return _coerce_limit(raw.get(key))
        return None
    if isinstance(raw, list) and raw:
        return _parse_monthly_limit(raw[0])
    return None


class MyWaterAdvisorCoordinator(DataUpdateCoordinator):
    """Fetches hourly consumption and maintains running totals."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, entry_id: str, email: str, password: str
    ) -> None:
        minutes = entry.options.get("poll_minutes", DEFAULT_POLL)
        if type(minutes) is not int:
            minutes = DEFAULT_POLL
        interval = timedelta(minutes=max(MIN_POLL, min(minutes, MAX_POLL)))
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=interval
        )
        self.client = MyWaterAdvisorClient(
            async_get_clientsession(hass), email, password
        )
        self._store = Store(hass, STORAGE_VERSION, f"{DOMAIN}_{entry_id}")
        self._initial_details_task: asyncio.Task[None] | None = None
        self._total: float | None = None
        self._daily_total = 0.0
        self._daily_date: str | None = None
        self._daily_reset_at: datetime | None = None
        self._last_processed: datetime | None = None
        self._hours: dict[datetime, float] = {}
        self.meter_info: dict = {}
        # Dedicated external statistics — deliberately NOT the live sensor's
        # own statistic_id (see MyWaterAdvisorTotalSensor's docstring for why
        # sharing one corrupted the Energy dashboard). Fed directly from the
        # API's real hourly rows, so they carry full history and are
        # unaffected by the live entities going unavailable/reloading.
        self._external_statistic_id = f"{DOMAIN}:{entry_id}_water_consumption"
        self._external_cost_statistic_id = f"{DOMAIN}:{entry_id}_water_cost"
        self._water_price_per_gallon = DEFAULT_WATER_PRICE_PER_GALLON

    @property
    def water_price_per_gallon(self) -> float:
        return self._water_price_per_gallon

    async def async_set_water_price_per_gallon(self, value: float) -> None:
        """Update the rate used for the cost backfill statistic — set from the
        "Water Price Per Gallon" number entity, so the rate is editable in
        the UI instead of requiring a code change."""
        self._water_price_per_gallon = value
        await self._async_save()
        self.async_update_listeners()

    async def async_resync_statistics(self) -> None:
        """One-time recovery for a gap that predates this coordinator's own
        fixes (e.g. data missed before the INITIAL_BACKFILL_LOOKBACK/
        late-bucket fixes existed, or lost during initial setup).

        Resetting ``_last_processed`` to None makes the next
        ``_async_update_data`` treat this like a fresh install and fetch
        INITIAL_BACKFILL_LOOKBACK days instead of just LOOKBACK — the same
        path a real first run takes, just triggered on demand. Total/Daily
        get recomputed from that wider fetch automatically; nothing here
        needs to guess or carry forward old (possibly wrong) values.
        """
        self._last_processed = None
        await self._async_save()
        await self.async_request_refresh()

    async def async_load(self) -> None:
        """Restore persisted totals before the first refresh."""
        stored = await self._store.async_load()
        if not stored:
            return
        self._hours = {
            datetime.fromisoformat(k): v for k, v in stored.get("hours", {}).items()
        }
        self._total = stored.get("total")
        self._daily_total = stored.get("daily_total", 0.0)
        self._daily_date = stored.get("daily_date")
        daily_reset_at = stored.get("daily_reset_at")
        if daily_reset_at:
            self._daily_reset_at = datetime.fromisoformat(daily_reset_at)
        last_processed = stored.get("last_processed")
        if last_processed:
            parsed_ts = datetime.fromisoformat(last_processed)
            if parsed_ts.tzinfo is None:
                # Migrate a baseline saved before dateTime values were
                # normalized to UTC.
                parsed_ts = parsed_ts.replace(tzinfo=UTC)
            self._last_processed = parsed_ts
        self._water_price_per_gallon = stored.get(
            "water_price_per_gallon", DEFAULT_WATER_PRICE_PER_GALLON
        )

    async def _async_save(self) -> None:
        await self._store.async_save(
            {
                "hours": {k.isoformat(): v for k, v in self._hours.items()},
                "total": self._total,
                "daily_total": self._daily_total,
                "daily_date": self._daily_date,
                "daily_reset_at": self._daily_reset_at.isoformat()
                if self._daily_reset_at
                else None,
                "last_processed": self._last_processed.isoformat()
                if self._last_processed
                else None,
                "water_price_per_gallon": self._water_price_per_gallon,
            }
        )

    async def _async_import_external_statistic(
        self,
        parsed: list[tuple[datetime, float]],
        *,
        statistic_id: str,
        name: str,
        unit: str,
        unit_class: str | None,
        per_reading_value,
        round_digits: int,
    ) -> float | None:
        """Import real hourly readings into a dedicated external statistic.

        Returns the final running sum (baseline-before-window plus this
        window's total) so callers can reuse it as an authoritative,
        late-bucket-aware total instead of maintaining their own separately
        — or None if there was nothing to import.

        Uses async_add_external_statistics under our own "mywateradvisor:..."
        statistic_id rather than the live sensor's entity-based one, so this
        can never collide with HA's native statistics compiler (that
        collision is what corrupted the Energy dashboard previously — see
        MyWaterAdvisorTotalSensor's docstring).

        Re-imports the entire lookback window every poll rather than only
        appending rows newer than the last stored one. async_add_external_statistics
        is an upsert keyed on (statistic_id, start), so re-sending a bucket
        whose consumption the portal revised after first publish (late mesh
        reads, spike corrections — confirmed in the upstream API docs) updates
        the existing row in place instead of dropping it. The previous
        ``ts > last_start`` filter silently discarded those revisions and left
        the Energy dashboard with wrong/stale totals.

        Seed from the last stored sum strictly before the first bucket.
        Defer partial rewrites that would strand a stored downstream sum.

        Wrapped in one broad try/except, like the optional-feature fetches
        below: this is a nice-to-have for the Energy dashboard, and a
        recorder-internals surprise here (e.g. get_last_statistics returning
        "start" as a raw Unix timestamp instead of a datetime, depending on
        HA version) must never take down the core water-total tracking.
        Failures are logged at WARNING by exception type so a regression here
        is visible — the previous DEBUG log hid a missing get_instance import
        for an entire release.
        """
        if not parsed:
            return

        try:
            running_sum = await self._async_baseline_sum(statistic_id, {ts for ts, _ in parsed})
            if running_sum is None:
                return None

            statistics: list[StatisticData] = []
            for ts, cons in parsed:
                running_sum = round(running_sum + per_reading_value(cons), round_digits)
                statistics.append(StatisticData(start=ts, sum=running_sum))

            metadata = StatisticMetaData(
                has_mean=False,
                mean_type=StatisticMeanType.NONE,
                has_sum=True,
                name=name,
                source=DOMAIN,
                statistic_id=statistic_id,
                unit_of_measurement=unit,
                # unit_class is required from HA 2026.11 (omitting it raises a
                # deprecation warning on current HA). "volume" for gallons
                # (VolumeConverter.UNIT_CLASS == const.VOLUME); None for the USD
                # cost statistic — there is no monetary unit converter, and None
                # is the value HA itself assigns for units outside
                # STATISTIC_UNIT_TO_UNIT_CONVERTER.
                unit_class=unit_class,
            )
            async_add_external_statistics(self.hass, metadata, statistics)
            return running_sum
        except Exception as err:  # noqa: BLE001 - recorder internals; never fail the poll over this
            _LOGGER.warning(
                "MyWaterAdvisor: statistics import failed (non-fatal): %s",
                type(err).__name__,
            )

    async def _async_baseline_sum(
        self, statistic_id: str, starts: set[datetime]
    ) -> float | None:
        """Return the predecessor sum, or defer if any later point is missing.

        With N unique starts, the latest N+1 rows must include a predecessor,
        exhaust this integration's zero-based series, or reveal an omitted row.
        Never subtract a revised amount from the old cumulative sum.
        """
        first_start = min(starts)
        stats = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics, self.hass, len(starts) + 1, statistic_id, False, {"sum"}
        )
        previous = {}
        for record in stats.get(statistic_id, []):
            raw_start = record.get("start")
            record_start = (
                dt_util.utc_from_timestamp(raw_start)
                if isinstance(raw_start, (int, float))
                else dt_util.as_utc(raw_start)
            )
            if record_start < first_start:
                previous[record_start] = record["sum"]
            elif record_start not in starts:
                return None
        return float(previous[max(previous)]) if previous else 0.0

    async def _async_stat_sum_before(self, statistic_id: str, at: datetime) -> float:
        """Return the external statistic's cumulative sum as of just before
        ``at`` (0.0 if there's no stored row that far back).

        Reads persisted long-term stats directly, independent of the current
        poll's hourly lookback window — so, unlike ``parsed``, this reflects
        the full stored history even beyond LOOKBACK/INITIAL_BACKFILL_LOOKBACK.
        Used by the billing-cycle reconciliation check below.
        """
        period_stats = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period, self.hass, datetime(1970, 1, 1, tzinfo=UTC),
            at, {statistic_id}, "hour", None, {"sum"},
        )
        rows = period_stats.get(statistic_id, []) if period_stats else []
        if not rows:
            return 0.0
        last_sum = rows[-1].get("sum")
        return float(last_sum) if last_sum is not None else 0.0

    async def _async_reconcile_billing_cycle(
        self, cycle_start_dt: datetime, end: datetime, billing_cycle_usage: float
    ) -> dict:
        """Compare the hourly-derived total for the current billing cycle
        against the portal's own daily-consumption total for the same
        window (``billing_cycle_usage`` — confirmed to match the provider's
        billing statements exactly, since it isn't bounded by any lookback
        window).

        This is a diagnostic check only — it never corrects
        ``self._total``/``self._daily_total`` itself, since the hourly path
        is kept for its finer granularity and the daily endpoint has its own
        publish lag. It exists to surface a regression like the LOOKBACK/
        watermark bugs fixed in 1.3.0 (a real, silent divergence between the
        two) instead of only discovering it by manually diffing against the
        provider's portal again.
        """
        try:
            hourly_cycle_usage = round(
                await self._async_stat_sum_before(self._external_statistic_id, end)
                - await self._async_stat_sum_before(self._external_statistic_id, cycle_start_dt),
                2,
            )
        except Exception as err:  # noqa: BLE001 - recorder internals; never fail the poll over this
            _LOGGER.debug("MyWaterAdvisor: billing cycle reconciliation failed (non-fatal): %s", type(err).__name__)
            return {}

        delta = round(billing_cycle_usage - hourly_cycle_usage, 2)
        # Ignore tiny/early-cycle noise: require a delta that's both a
        # meaningful fraction of the cycle and not just rounding dust.
        threshold = max(10.0, 0.02 * billing_cycle_usage)
        if abs(delta) > threshold:
            _LOGGER.warning(
                "MyWaterAdvisor: billing cycle reconciliation mismatch — "
                "hourly-derived total %.2f gal vs portal daily total %.2f gal "
                "(delta %.2f gal). The hourly/Energy-dashboard totals may be "
                "under- or over-reporting; the portal's own daily total is "
                "the reference.",
                hourly_cycle_usage,
                billing_cycle_usage,
                delta,
            )
        return {
            "hourly_derived_total": hourly_cycle_usage,
            "delta": delta,
        }

    async def _async_backfill_statistics(
        self, parsed: list[tuple[datetime, float]]
    ) -> tuple[float | None, float | None]:
        """Return submitted volume and cost sums independently; None means deferred."""
        if not parsed:
            return None, None
        volume_total = await self._async_import_external_statistic(
            parsed,
            statistic_id=self._external_statistic_id,
            name=EXTERNAL_STATISTIC_NAME,
            unit=UnitOfVolume.GALLONS,
            unit_class=VOLUME,
            per_reading_value=lambda cons: cons,
            round_digits=2,
        )
        cost_total = await self._async_import_external_statistic(
            parsed,
            statistic_id=self._external_cost_statistic_id,
            name=EXTERNAL_COST_STATISTIC_NAME,
            unit="USD",
            unit_class=None,
            per_reading_value=lambda cons: cons * self._water_price_per_gallon,
            round_digits=4,
        )
        return volume_total, cost_total

    @callback
    def async_start_initial_details(self, entry: ConfigEntry) -> None:
        """Fetch optional data after the entity platforms have been set up."""
        self._initial_details_task = entry.async_create_background_task(
            self.hass,
            self._async_load_initial_details(entry),
            name=f"{DOMAIN} initial details",
            eager_start=False,
        )

    async def async_wait_for_initial_details(self) -> None:
        """Keep a regular refresh or vacation lookup from racing the initial fetch."""
        if self._initial_details_task is not None:
            await asyncio.shield(self._initial_details_task)

    async def _async_load_initial_details(self, entry: ConfigEntry) -> None:
        """Publish optional data without another hourly fetch or statistics import."""
        try:
            meter_id = await self.client.async_get_meter_id()
            details = await self._async_fetch_details(meter_id, datetime.now(UTC))
        except ConfigEntryAuthFailed as err:
            self.async_set_update_error(err)
            entry.async_start_reauth_if_available(self.hass)
        except Exception as err:  # noqa: BLE001 - keep optional setup failures non-fatal
            _LOGGER.error("MyWaterAdvisor: initial optional data fetch failed: %s", type(err).__name__)
        else:
            self.async_set_updated_data({**self.data, **details})
        finally:
            self._initial_details_task = None

    async def _fetch_optional_parallel(
        self, *requests: tuple[str, Callable[[], Awaitable[Any]]]
    ) -> dict[str, Any]:
        """Run multiple optional fetches concurrently.

        Each task is a (label, callable) pair. Auth errors from any task
        propagate immediately; all other errors are logged and the result
        for that label is None. Returns a {label: result} dict.
        """
        async def _run_one(label: str, fetch: Callable[[], Awaitable[Any]]) -> tuple[str, Any]:
            started = monotonic()
            try:
                return label, await fetch()
            except MyWaterAdvisorAuthError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except MyWaterAdvisorError as err:
                _LOGGER.debug("MyWaterAdvisor: %s fetch failed (non-fatal): %s", label, type(err).__name__)
                return label, None
            finally:
                _LOGGER.debug("MyWaterAdvisor: %s fetch took %.3fs", label, monotonic() - started)

        tasks = [asyncio.create_task(_run_one(label, fetch)) for label, fetch in requests]
        try:
            return dict(await asyncio.gather(*tasks))
        except (Exception, asyncio.CancelledError):
            # A fatal error or unload must not leave sibling requests running.
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    def _repair(self, key: str, active: bool) -> None:
        entry_id = self.config_entry.entry_id
        issue_id = f"{entry_id}_{key}"
        if active:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                config_entry_id=entry_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=key,
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    async def _async_update_data(self) -> dict:
        try:
            data = await self._async_poll()
        except UpdateFailed:
            self._repair("api_failure", True)
            raise
        self._repair("api_failure", False)
        self._repair("source_stale", data["source_stale"])
        try:
            data["context"] = await self._async_context(data["last_reading_time"])
        except Exception as err:  # noqa: BLE001 - Optional local history must never block alert updates.
            _LOGGER.debug("Recorder context unavailable: %s", type(err).__name__)
            data["context"] = {}
        return data

    async def _async_context(self, start):
        zones = self.config_entry.options.get("irrigation", [])
        soil = self.config_entry.options.get("soil_moisture")
        sources = [*zones, soil] if soil else zones
        if not start or not sources:
            return {}
        end = start + HOUR
        records = await get_instance(self.hass).async_add_executor_job(
            history.get_significant_states, self.hass, start, end, sources
        )

        def samples(entity_id):
            return [
                s for s in records.get(entity_id, []) if start <= s.last_updated < end
            ]

        observed = False
        for zone in zones:
            states = samples(zone)
            if any(s.state in ("on", "open") for s in states):
                observed = True
                break
            if (
                not states
                or states[0].last_updated != start
                or any(s.state not in ("off", "closed") for s in states)
            ):
                observed = None
        result = {"irrigation_observed": observed} if zones else {}
        if soil:
            states = samples(soil)
            percent = None
            if states and states[-1].attributes.get("unit_of_measurement") == "%":
                value = _coerce_limit(states[-1].state)
                if value is not None and 0 <= value <= 100:
                    percent = value
            result["soil_moisture_percent"] = percent
        return result

    async def _async_poll(self) -> dict:
        await self.async_wait_for_initial_details()
        try:
            started = monotonic()
            meter_id = await self.client.async_get_meter_id()
            _LOGGER.debug(
                "MyWaterAdvisor: meter lookup took %.3fs", monotonic() - started
            )
            # _ensure_meter_info() (called by async_get_meter_id) already caches
            # the meter object — grab it instead of fetching again.
            self.meter_info = self.client._meter_info or {}
            end = dt_util.utcnow()
            # Normally just LOOKBACK days back. But widen back to
            # `_last_processed` (capped at INITIAL_BACKFILL_LOOKBACK so a very
            # long outage doesn't balloon the request) whenever the gap since
            # the last joint statistics submission is bigger than LOOKBACK — see
            # INITIAL_BACKFILL_LOOKBACK's docstring for why.
            if self._last_processed is None:
                start = end - INITIAL_BACKFILL_LOOKBACK
            else:
                start = max(
                    min(end - LOOKBACK, self._last_processed),
                    end - INITIAL_BACKFILL_LOOKBACK,
                )
            started = monotonic()
            rows = await self.client.async_get_hourly_consumption(
                dt_util.as_local(start), dt_util.as_local(end)
            )
            _LOGGER.debug(
                "MyWaterAdvisor: hourly readings took %.3fs", monotonic() - started
            )
        except MyWaterAdvisorAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except MyWaterAdvisorError as err:
            raise UpdateFailed("Hourly request failed") from err

        readings = rows.get("data") if isinstance(rows, dict) else rows
        if not isinstance(readings, list):
            raise UpdateFailed("Invalid hourly response")
        clean = [
            {**row, "cons": gallons}
            for row in readings
            if isinstance(row, dict) and (gallons := _consumption(row, hourly=True)) is not None
        ]
        completed = _completed_hours(readings, end)

        started = monotonic()
        volume_total, cost_total = await self._async_backfill_statistics(sorted(completed.items()))
        _LOGGER.debug(
            "MyWaterAdvisor: statistics backfill took %.3fs", monotonic() - started
        )

        # Roll the daily counter over at local midnight even when no new
        # reading has arrived yet — otherwise "Today's Water Usage" keeps
        # showing yesterday's total until a reading dated in the new day
        # finally comes in.
        current_local_day = dt_util.as_local(end).strftime("%Y-%m-%d")
        day_rolled_over = current_local_day != self._daily_date
        if day_rolled_over:
            self._daily_date = current_local_day
            self._daily_total = 0.0
            # Mark the rollover with the exact reset instant (local midnight)
            # so the daily sensor's TOTAL statistics treat it as a deliberate
            # reset rather than an anomalous drop.
            self._daily_reset_at = dt_util.start_of_local_day(
                dt_util.as_local(end).date()
            )

        # Replace the requested window wholesale: missing rows invalidate prior values.
        requested_day = dt_util.as_local(start).date()
        self._hours = {
            ts: v
            for ts, v in self._hours.items()
            if end - INITIAL_BACKFILL_LOOKBACK <= ts
            and dt_util.as_local(ts).date() < requested_day
        }
        latest = max(completed, default=None)
        self._hours.update(completed)
        metrics = insights(self._hours, end, latest)
        self._daily_total = metrics["daily_total"]
        if volume_total is not None:
            self._total = round(volume_total, 2)

        # Source freshness is independent of Recorder. Keep the recovery window
        # (including a manual resync's None) until both submissions succeed.
        if (
            volume_total is not None
            and cost_total is not None
            and latest is not None
            and (self._last_processed is None or latest > self._last_processed)
        ):
            self._last_processed = latest

        await self._async_save()

        data = {
            "total": self._total,
            "daily_reset_at": self._daily_reset_at,
            "last_reading_time": latest,
            "meter_info": self.meter_info,
            "raw_rows": clean,
            **metrics,
            "last_successful_sync": dt_util.utcnow(),
        }
        if self.data_or_none is not None:
            data.update(await self._async_fetch_details(meter_id, end))
        return data

    async def _async_fetch_details(self, meter_id: str, end: datetime) -> dict:
        """Fetch alerts, account settings, and billing details."""
        optional = await self._fetch_optional_parallel(
            ("alerts", lambda: self.client.async_get_alerts()),
            ("forecast", lambda: self.client.async_get_forecast()),
            ("vacations", lambda: self.client.async_get_vacations()),
            ("billing_cycles", lambda: self.client.async_get_billing_cycles()),
            ("monthly_limit", lambda: self.client.async_get_monthly_limit()),
            ("avg_households", lambda: self.client.async_get_avg_households(
                end - AVG_HOUSEHOLDS_MONTHS, end,
            )),
        )

        # Only a validated list (including []) can establish current alert state.
        alerts = optional.get("alerts")
        alerts_fresh = isinstance(alerts, list) and all(
            isinstance(item, dict)
            and isinstance(item.get("alertTypeName"), str)
            and item["alertTypeName"].strip()
            # This optional field is published in both alert entities.
            and (item.get("alertTime") is None or isinstance(item["alertTime"], str))
            for item in alerts
        )
        previous = self.data or {}
        if alerts_fresh:
            alerts_last_success = datetime.now(UTC).isoformat()
        else:
            alerts = previous.get("alerts")
            alerts_last_success = previous.get("alerts_last_success")

        forecast_raw = optional.get("forecast")
        forecast_gallons = (
            forecast_raw.get("estimatedConsumption")
            if isinstance(forecast_raw, dict)
            else None
        )

        vacations = optional.get("vacations") or []
        if not isinstance(vacations, list):
            vacations = []
        my_vacations = [
            v for v in vacations if not isinstance(v, dict) or v.get("meterCount") in (None, meter_id)
        ]

        billing_cycle_start = None
        billing_cycle_end = None
        billing_cycle_usage = None
        monthly_limit = None
        cycle_reconciliation: dict = {}

        billing_cycles = optional.get("billing_cycles")
        if isinstance(billing_cycles, list):
            current_cycle = next(
                (
                    c
                    for c in billing_cycles
                    if isinstance(c, dict)
                    and c.get("type") == "current"
                    and c.get("meterCount") in (None, meter_id)
                ),
                None,
            )
            if current_cycle:
                billing_cycle_start = current_cycle.get("billingCycleStart")
                billing_cycle_end = current_cycle.get("billingCycleEnd")

        if billing_cycle_start:
            started = monotonic()
            try:
                first_day = dt_util.as_local(datetime.fromisoformat(billing_cycle_start)).date()
                cycle_start_dt = dt_util.start_of_local_day(first_day)
                local_end = dt_util.as_local(end)
                daily_rows = await self.client.async_get_daily_consumption(cycle_start_dt, local_end)
                daily_readings = daily_rows.get("data") if isinstance(daily_rows, dict) else daily_rows
                billing_cycle_usage = _billing_total(daily_readings, cycle_start_dt, local_end)
                cycle_reconciliation = await self._async_reconcile_billing_cycle(
                    cycle_start_dt, end, billing_cycle_usage
                )
            except MyWaterAdvisorAuthError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except (MyWaterAdvisorError, ValueError, KeyError, TypeError, OverflowError) as err:
                _LOGGER.debug("MyWaterAdvisor: billing cycle usage fetch failed (non-fatal): %s", type(err).__name__)
            finally:
                _LOGGER.debug(
                    "MyWaterAdvisor: billing usage and reconciliation took %.3fs",
                    monotonic() - started,
                )

        monthly_limit_raw = optional.get("monthly_limit")
        monthly_limit = _parse_monthly_limit(monthly_limit_raw)

        avg_households_raw = optional.get("avg_households")

        return {
            "alerts": alerts,
            "alerts_stale": not alerts_fresh,
            "alerts_last_success": alerts_last_success,
            "forecast_gallons": forecast_gallons,
            "vacations": my_vacations,
            "billing_cycle_start": billing_cycle_start,
            "billing_cycle_end": billing_cycle_end,
            "billing_cycle_usage": billing_cycle_usage,
            "cycle_reconciliation_hourly_total": cycle_reconciliation.get("hourly_derived_total"),
            "cycle_reconciliation_delta": cycle_reconciliation.get("delta"),
            "monthly_limit": monthly_limit,
            "avg_households_raw": avg_households_raw,
        }
