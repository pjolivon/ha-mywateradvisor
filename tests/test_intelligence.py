"""Offline coordinator-to-platform tests for historical insights."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.util import dt as dt_util

from custom_components.mywateradvisor import binary_sensor, coordinator, sensor
from custom_components.mywateradvisor.const import DOMAIN

NOW = datetime(2026, 6, 10, 8, 30, tzinfo=UTC)
HOUR = timedelta(hours=1)


def rows(*values, end=NOW):
    return [
        {"dateTime": (end.replace(minute=0) - HOUR * i).isoformat(), "cons": v}
        for i, v in enumerate(reversed(values), 1)
    ]


@pytest.fixture
def setup(monkeypatch):
    hass = MagicMock()
    entry = MagicMock(entry_id="entry", unique_id=None, options={})
    monkeypatch.setattr(coordinator, "async_get_clientsession", MagicMock())
    monkeypatch.setattr(coordinator, "Store", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr(dt_util, "utcnow", lambda: NOW)
    from homeassistant.helpers import issue_registry as ir

    monkeypatch.setattr(ir, "async_create_issue", MagicMock())
    monkeypatch.setattr(ir, "async_delete_issue", MagicMock())
    obj = coordinator.MyWaterAdvisorCoordinator(hass, entry, "entry", "user", "secret")
    obj.client = AsyncMock(_meter_info={})
    obj._async_backfill_statistics = AsyncMock(
        side_effect=lambda parsed: (0, 0) if parsed else (None, None)
    )
    obj._async_fetch_details = AsyncMock(return_value={})
    hass.data = {DOMAIN: {"entry": obj}}
    return obj


@pytest.fixture
def recorder(setup, monkeypatch):
    """Run the real backfill against persistent, per-statistic hourly upserts."""
    del setup._async_backfill_statistics
    setup._water_price_per_gallon = 0.01
    series = {setup._external_statistic_id: {}, setup._external_cost_statistic_id: {}}

    def upsert(hass, metadata, points):
        target = series[metadata["statistic_id"]]
        for point in points:
            target[point["start"]] = point["sum"]

    async def query(func, hass, *args):
        if func is coordinator.statistics_during_period:
            start, end, ids, *_ = args
            (key,) = ids
            times = [
                ts
                for ts in sorted(series[key])
                if start <= ts and (not end or ts < end)
            ]
        else:
            assert func is coordinator.get_last_statistics
            count, key, *_ = args
            times = sorted(series[key], reverse=True)[:count]
        return (
            {key: [{"start": ts.timestamp(), "sum": series[key][ts]} for ts in times]}
            if times
            else {}
        )

    monkeypatch.setattr(
        coordinator,
        "get_instance",
        lambda hass: MagicMock(async_add_executor_job=query),
    )
    monkeypatch.setattr(coordinator, "async_add_external_statistics", upsert)
    return tuple(series.values())


@pytest.mark.asyncio
async def test_only_verified_hours_reach_recorder_and_watermark(setup, recorder):
    good = NOW.replace(hour=4, minute=0)
    await poll(
        setup,
        [
            {"dateTime": good.isoformat(), "cons": 5},
            {"dateTime": "2026-06-10", "cons": 8},
            {"dateTime": "2026-06-10T05:20:00", "cons": 8},
            {"dateTime": "2026-06-10T06:00:00", "cons": 1},
            {"dateTime": "2026-06-10T06:00:00Z", "cons": 2},
            {"dateTime": "2026-06-10T07:00:00", "cons": 3},
            {"dateTime": "2026-06-10T07:00:00", "cons": None},
            *rows(4, 5, end=NOW + 2 * HOUR),
        ],
    )
    assert recorder == ({good: 5}, {good: 0.05})
    assert setup._hours == {good: 5}
    assert (
        setup._store.async_save.call_args.args[0]["last_processed"] == good.isoformat()
    )
    await poll(setup, [{"dateTime": "2026-06-10", "cons": 10}])
    assert setup.data["last_reading_time"] is None
    assert setup._last_processed == good
    assert recorder == ({good: 5}, {good: 0.05})


@pytest.mark.asyncio
@pytest.mark.parametrize("prior", [False, True])
async def test_first_overlap_revision_replays_once(setup, recorder, prior):
    await poll(setup, rows(*([100] if prior else []), 2, 3))
    for _ in range(2):
        await poll(setup, rows(7, 3))
        expected = [100, 107, 110] if prior else [7, 10]
        usage, cost = recorder
        assert list(usage.values()) == expected
        assert list(cost.values()) == [v / 100 for v in expected]
        assert setup.data["total"] == expected[-1]


@pytest.mark.asyncio
async def test_downward_first_bucket_correction_is_not_a_reset(setup, recorder):
    from homeassistant.components.sensor.const import (
        DEVICE_CLASS_STATE_CLASSES,
        DEVICE_CLASS_UNITS,
        SensorDeviceClass,
        SensorStateClass,
    )
    from homeassistant.const import UnitOfVolume

    total = (await poll(setup, rows(100)))["total_water"]
    assert total.native_value == 100
    await poll(setup, rows(10))
    assert total.native_value == 10
    assert list(recorder[0].values()) == [10]
    assert total.device_class == SensorDeviceClass.WATER
    assert total.native_unit_of_measurement == UnitOfVolume.GALLONS
    assert total.native_unit_of_measurement in DEVICE_CLASS_UNITS[total.device_class]
    assert total.state_class == SensorStateClass.TOTAL
    assert total.state_class in DEVICE_CLASS_STATE_CLASSES[total.device_class]
    assert total.last_reset is None


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [0, 1])
async def test_partial_overlap_defers_unsafe_rewrite(setup, recorder, missing):
    await poll(setup, rows(2, 3, 4))
    before = tuple(series.copy() for series in recorder)
    partial = rows(7, 3, 4)
    del partial[missing]
    await poll(setup, partial)
    assert recorder == before
    assert setup.data["total"] == 9
    await poll(setup, rows(7, 3, 4))
    assert setup.data["total"] == 14


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["omission", "volume", "cost"])
@pytest.mark.parametrize("mode", ["automatic", "restart", "manual_restart"])
async def test_retry_widened_import(setup, recorder, monkeypatch, failure, mode):
    clock = NOW - timedelta(days=7)
    monkeypatch.setattr(dt_util, "utcnow", lambda: clock)
    await poll(setup, rows(2, 3, end=clock))
    boundary = setup._last_processed
    if mode == "manual_restart":
        setup.async_request_refresh = AsyncMock()
        await setup.async_resync_statistics()
        boundary = None

    clock = NOW
    hourly = setup.client.async_get_hourly_consumption
    upsert = coordinator.async_add_external_statistics

    def submit(hass, metadata, points):
        if failure == ("cost" if metadata["unit_of_measurement"] == "USD" else "volume"):
            raise RuntimeError
        upsert(hass, metadata, points)

    # The portal serves whole local dates, including earlier hours on day one.
    def fetch(start, end):
        return [
            row for row in rows(*([1] * (7 * 24 + 3)), end=NOW + HOUR)
            if start.date() <= datetime.fromisoformat(row["dateTime"]).date()
            and (failure != "omission" or row["dateTime"] != boundary_time.isoformat())
        ]

    boundary_time = NOW.replace(minute=0) - timedelta(days=7, hours=1)
    hourly.side_effect = fetch
    monkeypatch.setattr(coordinator, "async_add_external_statistics", submit)
    await poll(setup, [])
    assert setup.data["last_reading_time"] == NOW.replace(minute=0) - HOUR
    assert setup.data["last_successful_sync"] == NOW
    assert setup.data["total"] == (170 if failure == "cost" else 5)
    saved = setup._store.async_save.call_args.args[0]
    if mode != "automatic":
        obj = coordinator.MyWaterAdvisorCoordinator(
            setup.hass, setup.config_entry, "entry", "user", "secret"
        )
        obj._store.async_load.return_value = saved
        await obj.async_load()
        obj.client = setup.client
        setup.hass.data[DOMAIN]["entry"] = obj
        setup = obj

    clock += HOUR
    failure = None
    await poll(setup, [])
    expected_start = boundary or clock - coordinator.INITIAL_BACKFILL_LOOKBACK
    assert hourly.call_args.args[0] == expected_start
    assert saved["last_processed"] == (boundary.isoformat() if boundary else None)
    latest = NOW.replace(minute=0)
    for series, scale in zip(recorder, (1, 0.01), strict=True):
        assert series[boundary_time + HOUR] == 3 * scale
        assert series[latest] == pytest.approx(171 * scale)
    assert setup._last_processed == latest


async def poll(obj, readings):
    obj.client.async_get_hourly_consumption.return_value = readings
    obj.data = await obj._async_update_data()
    entities = []
    for platform in (sensor, binary_sensor):
        await platform.async_setup_entry(obj.hass, obj.config_entry, entities.extend)
    return {e.unique_id.removeprefix("entry_"): e for e in entities}


@pytest.mark.asyncio
async def test_consecutive(setup):
    entities = await poll(setup, rows(1, 0, 1, 2, 3))
    assert entities["consecutive_hours"].native_value == 3


@pytest.mark.asyncio
async def test_possible_leak_independent_of_portal(setup):
    entities = await poll(setup, rows(0, *([1] * 6)))
    assert (entities["potential_leak"].is_on, entities["leak_alert"].is_on) == (
        True,
        None,
    )


@pytest.mark.asyncio
async def test_gap_cannot_clear_leak(setup):
    entities = await poll(setup, rows(1, 1, 1, None, 1, 1))
    assert entities["potential_leak"].is_on is None


@pytest.mark.asyncio
async def test_completed_overnight(setup):
    entities = await poll(setup, rows(9, 1, 2, 3, 4, 5, 6, 7, 8))
    assert entities["overnight"].native_value == 21


@pytest.mark.asyncio
async def test_average_7_across_spring_forward(setup, monkeypatch):
    from zoneinfo import ZoneInfo

    monkeypatch.setattr(dt_util, "DEFAULT_TIME_ZONE", ZoneInfo("America/Chicago"))
    end = datetime(2026, 3, 9, 5, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: end)
    entities = await poll(setup, rows(*([1] * 167), end=end))
    assert entities["average_7d"].native_value == pytest.approx(167 / 7)


@pytest.mark.asyncio
async def test_30_days_survive_routine_poll_and_correction(setup):
    await poll(setup, rows(*([1] * 728)))
    entities = await poll(setup, rows(*([2] * 80)))
    assert entities["average_30d"].native_value == pytest.approx((720 + 72) / 30)


@pytest.mark.asyncio
async def test_restart_retains_average(setup):
    await poll(setup, rows(*([1] * 728)))
    setup._store.async_load.return_value = setup._store.async_save.call_args.args[0]
    setup._hours = {}
    await setup.async_load()
    entities = await poll(setup, rows(*([1] * 80)))
    assert entities["average_30d"].native_value == 24


@pytest.mark.asyncio
async def test_abnormal_compares_yesterday_with_previous_week(setup):
    entities = await poll(setup, rows(*([1] * 168 + [2] * 24 + [0] * 8)))
    assert entities["abnormal_usage"].is_on is True


@pytest.mark.asyncio
async def test_month_projection_tracks_price_without_poll(setup):
    entities = await poll(setup, rows(*([2] * 176)))
    await setup.async_set_water_price_per_gallon(0.01)
    assert entities["projected_monthly_cost"].native_value == 14.4


@pytest.mark.asyncio
async def test_stale_ignores_open_future_and_cached_hours(setup):
    await poll(setup, rows(*([1] * 728)))
    entities = await poll(setup, rows(1, 2, end=NOW + 2 * HOUR))
    assert (
        entities["source_stale"].is_on,
        entities["consecutive_hours"].native_value,
        entities["last_reading_time"].native_value,
    ) == (True, None, None)


@pytest.mark.asyncio
async def test_invalid_hours_cannot_complete_overnight(setup):
    results = []
    for bad in (True, "nan", None):
        entities = await poll(setup, rows(1, 2, 3, bad, 5, 6, 7, 8))
        results.append(entities["overnight"].native_value)
    assert results == [None] * 3


@pytest.mark.asyncio
async def test_duplicate_hour_unknown(setup):
    readings = rows(*([1] * 8))
    entities = await poll(setup, readings + [readings[-1]])
    assert entities["overnight"].native_value is None


@pytest.mark.asyncio
async def test_spring_phantom_hour_ignored(setup, monkeypatch):
    from zoneinfo import ZoneInfo

    monkeypatch.setattr(dt_util, "DEFAULT_TIME_ZONE", ZoneInfo("America/Chicago"))
    monkeypatch.setattr(dt_util, "utcnow", lambda: datetime(2026, 3, 8, 12, tzinfo=UTC))
    entities = await poll(
        setup, [{"dateTime": f"2026-03-08T0{i}:00:00", "cons": 1} for i in range(6)]
    )
    assert entities["overnight"].native_value == 5


@pytest.mark.asyncio
async def test_health_remains_visible_on_failure(setup):
    entities = await poll(setup, rows(1))
    setup.client.async_get_hourly_consumption.side_effect = (
        coordinator.MyWaterAdvisorError("private")
    )
    await setup.async_refresh()
    health = entities["api_health"]
    sync = entities["last_successful_sync"]
    assert (health.available, health.is_on, sync.available, sync.native_value) == (
        True,
        False,
        True,
        NOW,
    )


@pytest.mark.asyncio
async def test_stale_repair_recovers(setup):
    from homeassistant.helpers import issue_registry as ir

    await poll(setup, rows(1, end=NOW - 24 * HOUR))
    await poll(setup, rows(0))
    assert (
        ir.async_create_issue.call_args.args,
        ir.async_delete_issue.call_args.args,
    ) == ((setup.hass, DOMAIN, "entry_source_stale"),) * 2


@pytest.mark.asyncio
async def test_api_repair_malformed_then_empty(setup):
    from homeassistant.helpers import issue_registry as ir

    setup.client.async_get_hourly_consumption.side_effect = [{"error": "secret"}, []]
    await setup.async_refresh()
    failed = not setup.last_update_success
    await setup.async_refresh()
    assert (
        failed,
        setup.last_update_success,
        [call.args[2] for call in ir.async_create_issue.call_args_list],
        ir.async_delete_issue.call_args.args[2],
    ) == (True, True, ["entry_api_failure", "entry_source_stale"], "entry_api_failure")


@pytest.mark.asyncio
async def test_diagnostics_allowlist(setup):
    from custom_components.mywateradvisor import diagnostics

    await poll(setup, [dict(rows(33)[0], private="secret")])
    setup.config_entry.options = {"irrigation": "switch.secret"}
    assert await diagnostics.async_get_config_entry_diagnostics(
        setup.hass, setup.config_entry
    ) == {
        "api_health": True,
        "poll_minutes": 60,
        "source_stale": False,
        "last_successful_sync": NOW.isoformat(),
        "covered_hours": 1,
        "alerts_stale": True,
    }


@pytest.mark.asyncio
async def test_poll_bounds(setup):
    entry = setup.config_entry
    intervals = []
    for minutes in (1, 90, 999):
        entry.options = {"poll_minutes": minutes}
        obj = coordinator.MyWaterAdvisorCoordinator(
            setup.hass, entry, "entry", "user", "secret"
        )
        intervals.append(obj.update_interval.total_seconds() / 60)
    assert intervals == [30, 90, 360]


@pytest.mark.asyncio
async def test_options_flow(setup, monkeypatch):
    from custom_components.mywateradvisor.config_flow import MyWaterAdvisorConfigFlow

    entry = setup.config_entry
    flow = MyWaterAdvisorConfigFlow.async_get_options_flow(entry)
    monkeypatch.setattr(type(flow), "config_entry", entry)
    schema = (await flow.async_step_init())["data_schema"]
    selected = {
        "poll_minutes": 120,
        "irrigation": ["switch.zone"],
        "soil_moisture": "sensor.soil",
    }
    assert (await flow.async_step_init(schema(selected)))["data"] == selected


@pytest.mark.asyncio
async def test_irrigation_in_latest_reported_hour_only(setup, monkeypatch):
    from types import SimpleNamespace

    from homeassistant.components.recorder import history

    start = datetime(2026, 6, 10, 5, tzinfo=UTC)
    setup.config_entry.options = {"irrigation": ["switch.zone"]}
    recorder = AsyncMock()
    monkeypatch.setattr(coordinator, "get_instance", lambda hass: recorder)
    recorder.async_add_executor_job.return_value = {
        "switch.zone": [
            SimpleNamespace(state="off", last_updated=start),
            SimpleNamespace(state="on", last_updated=start + HOUR),
        ]
    }
    entities = await poll(setup, rows(1, end=start + HOUR))
    args = recorder.async_add_executor_job.call_args.args
    assert (
        args[:5],
        entities["consecutive_hours"].extra_state_attributes["irrigation_observed"],
    ) == (
        (
            history.get_significant_states,
            setup.hass,
            start,
            start + HOUR,
            ["switch.zone"],
        ),
        False,
    )


@pytest.mark.asyncio
async def test_missing_zone_is_not_off(setup, monkeypatch):
    setup.config_entry.options = {"irrigation": ["switch.zone"]}
    recorder = AsyncMock()
    monkeypatch.setattr(coordinator, "get_instance", lambda hass: recorder)
    recorder.async_add_executor_job.return_value = {}
    entities = await poll(setup, rows(1))
    assert (
        entities["consecutive_hours"].extra_state_attributes["irrigation_observed"]
        is None
    )


@pytest.mark.asyncio
async def test_irrigation_and_soil_do_not_mask_leaks(setup, monkeypatch):
    from types import SimpleNamespace

    setup.config_entry.options = {
        "irrigation": ["switch.zone"],
        "soil_moisture": "sensor.soil",
    }
    setup.data = {}
    setup._async_fetch_details.return_value = {
        "alerts_stale": False,
        "alerts": [{"alertTypeName": "Leak"}],
    }
    recorder = AsyncMock()
    monkeypatch.setattr(coordinator, "get_instance", lambda hass: recorder)
    stamp = NOW - HOUR
    recorder.async_add_executor_job.return_value = {
        "switch.zone": [SimpleNamespace(state="on", last_updated=stamp)],
        "sensor.soil": [
            SimpleNamespace(
                state="42", attributes={"unit_of_measurement": "%"}, last_updated=stamp
            )
        ],
    }
    entities = await poll(setup, rows(*([1] * 6)))
    attrs = entities["consecutive_hours"].extra_state_attributes
    assert (
        attrs["soil_moisture_percent"],
        attrs["irrigation_observed"],
        entities["potential_leak"].is_on,
        entities["leak_alert"].is_on,
    ) == (42, True, True, True)


@pytest.mark.asyncio
async def test_context_failure_is_optional(setup, monkeypatch, caplog):
    setup.config_entry.options = {"soil_moisture": "sensor.soil"}
    monkeypatch.setattr(
        coordinator, "get_instance", MagicMock(side_effect=RuntimeError("private"))
    )
    entities = await poll(setup, rows(1))
    assert (entities["consecutive_hours"].native_value, "private" in caplog.text) == (
        1,
        False,
    )


@pytest.mark.asyncio
async def test_query_uses_local_calendar_dates(setup, monkeypatch):
    from zoneinfo import ZoneInfo

    monkeypatch.setattr(dt_util, "DEFAULT_TIME_ZONE", ZoneInfo("America/Chicago"))
    monkeypatch.setattr(dt_util, "utcnow", lambda: NOW.replace(hour=1))
    await poll(setup, [])
    assert setup.client.async_get_hourly_consumption.call_args.args[1].day == 9


@pytest.mark.asyncio
async def test_revision_missing_at_start_of_requested_date(setup):
    await poll(setup, rows(*([1] * 728)))
    entities = await poll(setup, rows(*([1] * 79)))
    assert entities["average_7d"].native_value is None


@pytest.mark.asyncio
async def test_ambiguous_naive_hour_cannot_be_matched_to_recorder(setup, monkeypatch):
    from zoneinfo import ZoneInfo

    monkeypatch.setattr(dt_util, "DEFAULT_TIME_ZONE", ZoneInfo("America/Chicago"))
    monkeypatch.setattr(
        dt_util, "utcnow", lambda: datetime(2026, 11, 1, 10, tzinfo=UTC)
    )
    entities = await poll(setup, [{"dateTime": "2026-11-01T01:00:00", "cons": 1}])
    assert entities["last_reading_time"].native_value is None


@pytest.mark.asyncio
async def test_off_grid_row_does_not_prove_freshness(setup):
    entities = await poll(setup, [{"dateTime": "2026-06-10T06:20:00", "cons": 1}])
    assert entities["source_stale"].is_on is True


@pytest.mark.asyncio
async def test_no_data_is_not_daily_zero(setup):
    entities = await poll(setup, [])
    assert entities["daily_water"].native_value is None


@pytest.mark.asyncio
async def test_partial_day_unknown_even_when_all_rows_zero(setup):
    entities = await poll(setup, rows(0, 0, None, 0, 0, 0, 0, 0))
    assert entities["daily_water"].native_value is None


@pytest.mark.asyncio
async def test_daily_reset_and_value_share_clock(setup):
    entities = await poll(setup, rows(*([1] * 8)))
    daily = entities["daily_water"]
    assert (daily.native_value, daily.last_reset) == (8, NOW.replace(hour=0, minute=0))


@pytest.mark.asyncio
async def test_empty_refresh_persists_invalidated_cache(setup):
    await poll(setup, rows(*([1] * 728)))
    await poll(setup, [])
    assert len(setup._store.async_save.call_args.args[0]["hours"]) == 648


@pytest.mark.asyncio
async def test_poll_error_log_does_not_export_provider_text(setup, caplog):
    setup.client.async_get_hourly_consumption.side_effect = (
        coordinator.MyWaterAdvisorError("private")
    )
    await setup.async_refresh()
    assert "private" not in caplog.text


@pytest.mark.asyncio
async def test_translations_cover_new_platforms_options_and_repairs(setup):
    import json
    from pathlib import Path

    root = Path(coordinator.__file__).parent
    entities = await poll(setup, [])
    strings = json.loads((root / "strings.json").read_text())
    translated = json.loads((root / "translations/en.json").read_text())
    keys = {
        entity.translation_key for entity in entities.values() if entity.translation_key
    }
    assert (
        strings == translated
        and keys
        == set(strings["entity"]["sensor"]) | set(strings["entity"]["binary_sensor"])
        and set(strings["issues"]) == {"api_failure", "source_stale"}
        and set(strings["options"]["step"]["init"]["data"])
        == {"poll_minutes", "irrigation", "soil_moisture"}
    )


@pytest.mark.asyncio
async def test_no_total_before_first_statistics_import(setup):
    entities = await poll(setup, [])
    assert entities["total_water"].native_value is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "dates",
    [
        ["2026-06-08", "2026-06-10"],
        ["2026-06-08", "2026-06-09", "2026-06-09"],
        ["2026-06-08", "2026-06-09", "2026-06-11"],
        ["2026-06-08", "2026-06-09", None],
    ],
)
async def test_billing_requires_exact_calendar_coverage(setup, dates):
    setup.client.async_get_billing_cycles.return_value = [
        {"type": "current", "billingCycleStart": "2026-06-08"}
    ]
    setup.client.async_get_daily_consumption.return_value = [
        {"dateTime": day, "cons": 5} for day in dates
    ]
    setup._async_reconcile_billing_cycle = AsyncMock(return_value={})
    details = await coordinator.MyWaterAdvisorCoordinator._async_fetch_details(
        setup, "meter", NOW
    )
    assert details["billing_cycle_usage"] is None
    setup._async_reconcile_billing_cycle.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("gallons", [0, 3500])
async def test_billing_local_dates_and_irrigation(setup, monkeypatch, gallons):
    from zoneinfo import ZoneInfo

    local = ZoneInfo("America/Chicago")
    monkeypatch.setattr(dt_util, "DEFAULT_TIME_ZONE", local)
    end = NOW.replace(hour=1)
    setup.client.async_get_billing_cycles.return_value = [
        {"type": "current", "billingCycleStart": "2026-06-08"}
    ]
    setup.client.async_get_daily_consumption.return_value = {
        "data": [
            {"dateTime": "2026-06-08", "cons": gallons},
            {"dateTime": "2026-06-10T01:00:00Z", "cons": "5"},
        ]
    }
    setup._async_reconcile_billing_cycle = AsyncMock(return_value={})
    details = await coordinator.MyWaterAdvisorCoordinator._async_fetch_details(
        setup, "meter", end
    )
    assert details["billing_cycle_usage"] == gallons + 5
    start = datetime(2026, 6, 8, tzinfo=local)
    setup.client.async_get_daily_consumption.assert_awaited_once_with(
        start, end.astimezone(local)
    )
    assert setup.client.async_get_daily_consumption.call_args.args[1].day == 9
    setup._async_reconcile_billing_cycle.assert_awaited_once_with(
        start, end, gallons + 5
    )


@pytest.mark.asyncio
async def test_billing_reconciliation_excludes_previous_local_day(
    setup, monkeypatch, recorder
):
    from zoneinfo import ZoneInfo

    monkeypatch.setattr(dt_util, "DEFAULT_TIME_ZONE", ZoneInfo("America/Chicago"))
    await poll(setup, rows(90, 1, 2, 3))  # 23:00 through 02:00 local
    setup.client.async_get_billing_cycles.return_value = [
        {"type": "current", "billingCycleStart": "2026-06-10"}
    ]
    setup.client.async_get_daily_consumption.return_value = [
        {"dateTime": "2026-06-10", "cons": 6}
    ]
    details = await coordinator.MyWaterAdvisorCoordinator._async_fetch_details(
        setup, "meter", NOW
    )
    assert details["cycle_reconciliation_hourly_total"] == 6
    assert details["cycle_reconciliation_delta"] == 0


@pytest.mark.asyncio
async def test_unknown_provider_daily_rows_are_not_billed_as_zero(setup):
    setup.client.async_get_billing_cycles.return_value = [
        {"type": "current", "billingCycleStart": "2026-06-01"}
    ]
    setup.client.async_get_daily_consumption.return_value = []
    details = await coordinator.MyWaterAdvisorCoordinator._async_fetch_details(
        setup, "meter", NOW
    )
    assert details["billing_cycle_usage"] is None


@pytest.mark.asyncio
async def test_partially_invalid_provider_days_unknown(setup):
    setup.client.async_get_billing_cycles.return_value = [
        {"type": "current", "billingCycleStart": "2026-06-01"}
    ]
    setup.client.async_get_daily_consumption.return_value = [
        {"cons": 0},
        {"cons": None},
    ]
    details = await coordinator.MyWaterAdvisorCoordinator._async_fetch_details(
        setup, "meter", NOW
    )
    assert details["billing_cycle_usage"] is None


@pytest.mark.asyncio
async def test_display_precision(setup):
    entities = await poll(setup, rows(1.23456))
    assert {
        key: entity.suggested_display_precision
        for key, entity in entities.items()
        if isinstance(entity, sensor.SensorEntity)
        and entity.suggested_display_precision is not None
    } == {
        "total_water": 1,
        "daily_water": 1,
        "billing_cycle_usage": 1,
        "forecast": 1,
        "neighborhood_average": 1,
        "overnight": 1,
        "average_7d": 1,
        "average_30d": 1,
        "forecasted_cost": 2,
        "projected_monthly_cost": 2,
        "alerts_count": 0,
        "consecutive_hours": 0,
    }


@pytest.mark.asyncio
async def test_insight_icons(setup):
    entities = await poll(setup, rows(1))
    assert {
        key: entity.icon for key, entity in entities.items()
        if isinstance(entity, sensor.InsightSensor)
    } == {
        "consecutive_hours": "mdi:timer-outline",
        "overnight": "mdi:weather-night",
        "average_7d": "mdi:calendar-week",
        "average_30d": "mdi:calendar-month",
        "projected_monthly_cost": None,
        "last_successful_sync": None,
    }


@pytest.mark.asyncio
async def test_entity_labels(setup):
    from custom_components.mywateradvisor import button, number, switch

    entities = await poll(setup, [])
    controls = []
    for platform in (button, number, switch):
        await platform.async_setup_entry(setup.hass, setup.config_entry, controls.extend)
    entities.update({e.unique_id.removeprefix("entry_"): e for e in controls})
    assert entities["water_price_per_gallon"].native_step == 0.00000001
    assert entities["total_water"].device_info["name"] == "Water Meter"
    assert {
        key: entity.name for key, entity in entities.items() if not entity.translation_key
    } == {
        "total_water": "Total usage",
        "daily_water": "Daily usage",
        "last_reading_time": "Last reading",
        "meter_serial": "Serial number",
        "service_address": "Service address",
        "debug": "Debug",
        "forecast": "Cycle usage forecast",
        "forecasted_cost": "Cycle cost estimate",
        "alerts_count": "Active alerts",
        "billing_cycle_usage": "Billing cycle usage",
        "neighborhood_average": "Neighborhood average",
        "leak_alert": "Leak alert",
        "billing_cycle_limit": "Billing cycle limit",
        "water_price_per_gallon": "Price per gallon",
        "vacation_mode": "Vacation mode",
        "resync_statistics": "Resync statistics",
    }


def test_insight_and_options_labels():
    import json
    from pathlib import Path

    strings = json.loads(Path(sensor.__file__).with_name("strings.json").read_text())
    assert {
        key: details["name"]
        for platform in strings["entity"].values()
        for key, details in platform.items()
    } == {
        "consecutive_hours": "Consecutive usage hours",
        "overnight": "Overnight usage",
        "average_7d": "7-day daily average",
        "average_30d": "30-day daily average",
        "projected_monthly_cost": "Monthly cost estimate",
        "last_successful_sync": "Last successful sync",
        "api_health": "API health",
        "source_stale": "Stale data",
        "potential_leak": "Potential leak (hourly)",
        "abnormal_usage": "Abnormal usage yesterday",
    }
    assert strings["options"]["step"]["init"]["data"] == {
        "poll_minutes": "Poll interval (minutes)",
        "irrigation": "Irrigation zones",
        "soil_moisture": "Soil moisture sensor (%)",
    }


def test_service_labels():
    from pathlib import Path

    import yaml

    services = yaml.safe_load(Path(sensor.__file__).with_name("services.yaml").read_text())
    for key, service in services.items():
        assert service["name"] == key.replace("_", " ").capitalize()
        for field, details in service["fields"].items():
            assert details["name"] == {
                "device_id": "Water meter account",
                "start_date": "Start date",
                "end_date": "End date",
                "daily_limit": "Daily limit",
                "vacation_id": "Vacation ID",
            }[field]
