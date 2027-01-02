"""Offline regression tests against Home Assistant and the integration."""

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed

from custom_components.mywateradvisor.api import (
    MyWaterAdvisorAuthError,
    MyWaterAdvisorClient,
    MyWaterAdvisorError,
)
from custom_components.mywateradvisor.binary_sensor import MyWaterAdvisorLeakAlertSensor
from custom_components.mywateradvisor.coordinator import MyWaterAdvisorCoordinator
from custom_components.mywateradvisor.sensor import MyWaterAdvisorAlertsSensor

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    "bad",
    [
        MyWaterAdvisorError(),
        None,
        {},
        [None],
        [{}],
        [{"alertTypeName": 1}],
        [{"alertTypeName": " "}],
        [{"alertTypeName": "Budget"}, {}],
        [{"alertTypeName": "Leak", "alertTime": {"address": "private"}}],
        [{"alertTypeName": "Budget", "alertTime": [{"meterSn": "private"}]}],
    ],
)
async def test_alert_outage_and_recovery(bad):
    coordinator = object.__new__(MyWaterAdvisorCoordinator)
    coordinator.data = {}
    coordinator.client = AsyncMock(spec=MyWaterAdvisorClient)
    record = {
        "alertTypeName": "Suspected Leak",
        "alertTime": "12:00",
        "address": "private",
    }
    coordinator.client.async_get_alerts.side_effect = [bad, [record], bad, [], bad]
    entry = SimpleNamespace(unique_id="account")
    leak = MyWaterAdvisorLeakAlertSensor(coordinator, entry)
    count = MyWaterAdvisorAlertsSensor(coordinator, entry)

    async def poll():
        coordinator.data = await coordinator._async_fetch_details(
            "meter", datetime.now(UTC)
        )
        return leak.is_on, count.native_value

    assert await poll() == (None, None)
    assert leak.extra_state_attributes["alerts_last_success"] is None
    assert await poll() == (True, 1)
    stamp = count.extra_state_attributes["alerts_last_success"]
    assert datetime.fromisoformat(stamp).tzinfo
    assert await poll() == (None, None)
    for entity, key in [(leak, "leak_alerts"), (count, "alerts")]:
        attrs = entity.extra_state_attributes
        assert attrs["alerts_stale"] is True
        assert attrs["alerts_last_success"] == stamp
        assert attrs[key] == [{"type": "Suspected Leak", "time": "12:00"}]
    assert await poll() == (False, 0)
    assert not leak.extra_state_attributes["alerts_stale"]
    assert count.extra_state_attributes["alerts"] == []
    assert await poll() == (None, None)


class Response:
    def __init__(self, status, text="[]", headers=None):
        self.status = status
        self.body = text
        self.headers = headers or {}

    async def __aenter__(self):
        await asyncio.sleep(0)
        return self

    async def __aexit__(self, *args):
        pass

    async def text(self):
        return self.body

    async def json(self):
        return json.loads(self.body)


class Portal:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.logins = 0
        self.calls = []
        self.client = MyWaterAdvisorClient(self, "private", "private")
        self.client._app_id = "app"
        self.client._meter_id = "private"

    def post(self, url, **kwargs):
        self.logins += 1
        return Response(200, '{"token":"same-token"}')

    def request(self, method, url, **kwargs):
        assert kwargs["allow_redirects"] is False
        self.calls.append((method, kwargs["headers"]["x-access-token"]))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


@pytest.mark.parametrize("expired", [True, False])
async def test_concurrent_reads_share_login(expired):
    portal = Portal(*([Response(401)] * 6 if expired else []), *[Response(200)] * 6)
    if expired:
        portal.client._token = "same-token"
    assert (
        await asyncio.gather(*(portal.client.async_get_alerts() for _ in range(6)))
        == [[]] * 6
    )
    assert portal.logins == 1


@pytest.mark.parametrize("status", [401, 403])
async def test_rejected_refresh_triggers_reauth_without_more_logins(status):
    portal = Portal(*[Response(status)] * 10)
    portal.client._token = "expired"
    coordinator = object.__new__(MyWaterAdvisorCoordinator)
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._fetch_optional_parallel(
            ("alerts", portal.client.async_get_alerts)
        )
    assert len(portal.calls) == 2
    assert portal.logins == 1


@pytest.mark.parametrize("body", ["{}", "[]", '{"token": " "}', '{"token": [1]}'])
async def test_malformed_login_recovers_without_reauth(body):
    portal = Portal(Response(200))
    portal.post = Mock(
        side_effect=[Response(200, body), Response(200, '{"token":"ok"}')]
    )
    with pytest.raises(MyWaterAdvisorError) as exc:
        await portal.client.async_get_alerts()
    assert not isinstance(exc.value, MyWaterAdvisorAuthError)
    assert await portal.client.async_get_alerts() == []


async def test_concurrent_rejected_login_stops_waiters():
    portal = Portal()

    def rejected(*args, **kwargs):
        portal.logins += 1
        return Response(401)

    portal.post = rejected
    errors = await asyncio.gather(
        *(portal.client.async_get_alerts() for _ in range(6)), return_exceptions=True
    )
    assert all(isinstance(e, MyWaterAdvisorAuthError) for e in errors)
    assert portal.logins == 1


@pytest.mark.parametrize("operation", ["create", "cancel", "set", "clear"])
@pytest.mark.parametrize(
    "failure", [Response(503), Response(401), TimeoutError("private")]
)
async def test_no_write_replay(operation, failure, monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    portal = Portal(failure, Response(200, ""))
    client = portal.client
    now = datetime.now(UTC)
    write = {
        "create": lambda: client.async_create_vacation(now, now, None),
        "cancel": lambda: client.async_cancel_vacation(123),
        "set": lambda: client.async_set_monthly_limit(100),
        "clear": client.async_clear_monthly_limit,
    }[operation]
    with pytest.raises(MyWaterAdvisorError):
        await write()
    assert len(portal.calls) == 1


@pytest.mark.parametrize("status", [400, 404, 422, 501])
async def test_permanent_read_failure_is_final(status, monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    portal = Portal(Response(status), Response(200))
    with pytest.raises(MyWaterAdvisorError):
        await portal.client.async_get_alerts()
    assert len(portal.calls) == 1


@pytest.mark.parametrize("expired", [True, False])
async def test_login_and_get_share_retry_budget(monkeypatch, expired):
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    portal = Portal(*([Response(401)] if expired else []), Response(503), Response(200))
    if expired:
        portal.client._token = "old"
    portal.post = Mock(
        side_effect=[
            TimeoutError("private"),
            Response(503, headers={"Retry-After": "999"}),
            Response(200, '{"token":"ok"}'),
        ]
    )
    with pytest.raises(MyWaterAdvisorError, match="HTTP 503"):
        await portal.client.async_get_alerts()
    assert portal.post.call_count == 3
    assert len(portal.calls) == (2 if expired else 1)
    assert [a.args[0] for a in sleep.await_args_list if a.args[0]] == [2, 30]
    assert await portal.client.async_get_alerts() == []


async def test_transient_login_before_write_is_not_retried(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    portal = Portal(Response(200))
    portal.post = Mock(side_effect=[Response(503), Response(200, '{"token":"ok"}')])
    with pytest.raises(MyWaterAdvisorError):
        await portal.client.async_cancel_vacation(12)
    assert portal.post.call_count == 1
    assert not portal.calls


async def test_auth_budget_survives_transient_read(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    portal = Portal(Response(401), Response(503), Response(403), Response(200))
    portal.client._token = "old"
    with pytest.raises(ConfigEntryAuthFailed):
        coordinator = object.__new__(MyWaterAdvisorCoordinator)
        await coordinator._fetch_optional_parallel(
            ("alerts", portal.client.async_get_alerts)
        )
    assert portal.logins == 1


@pytest.mark.parametrize("failure", [Response(400, "private"), TimeoutError("private")])
async def test_request_error_privacy(failure, caplog, monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    caplog.set_level("DEBUG")
    portal = Portal(failure, failure, failure)
    with pytest.raises(MyWaterAdvisorError) as exc:
        await portal.client.async_get_forecast()
    assert "private" not in str(exc.value) + caplog.text
    assert exc.value.__cause__ is None


@pytest.mark.parametrize(
    ("header", "delay"),
    [
        ("7", 7),
        ("999999", 30),
        ("Sun, 06 Nov 2095 08:49:37 GMT", 30),
        ("invalid", 2),
        ("-1", 2),
    ],
)
async def test_bounded_retry_after(header, delay, monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    portal = Portal(
        Response(429, headers={"Retry-After": header}), TimeoutError(), Response(200)
    )
    assert await portal.client.async_get_alerts() == []
    assert [a.args[0] for a in sleep.await_args_list if a.args[0]] == [delay, 2]
    assert len(portal.calls) == 3


@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError("private"),
        Response(200, "private"),
        Response(200, "[]"),
        Response(200, '{"token": ["private"]}'),
    ],
)
async def test_login_error_privacy(failure):
    portal = Portal()

    def login(*args, **kwargs):
        if isinstance(failure, Exception):
            raise failure
        return failure

    portal.post = login
    with pytest.raises(MyWaterAdvisorError) as exc:
        await portal.client.async_login()
    assert "private" not in str(exc.value)
    assert exc.value.__cause__ is None


@pytest.mark.parametrize(
    "payload", ['{"error":"private"}', '[{"private":1}]', "[null]"]
)
async def test_meter_error_privacy(payload):
    portal = Portal(Response(200, payload))
    portal.client._meter_id = None
    with pytest.raises(MyWaterAdvisorError) as exc:
        await portal.client.async_get_meter_id()
    assert "private" not in str(exc.value)


async def test_rejected_new_token_stops_future_requests():
    portal = Portal(Response(401), Response(403), Response(200))
    portal.client._token = "old"
    for _ in range(2):
        with pytest.raises(MyWaterAdvisorError):
            await portal.client.async_get_alerts()
    assert portal.logins == 1


async def test_write_redirect_is_not_followed():
    portal = Portal(Response(307))
    with pytest.raises(MyWaterAdvisorError):
        await portal.client.async_cancel_vacation(12)


async def test_coordinator_logs_omit_private_data(caplog):
    caplog.set_level("DEBUG")
    coordinator = object.__new__(MyWaterAdvisorCoordinator)
    coordinator.data = {}
    coordinator.client = AsyncMock(spec=MyWaterAdvisorClient)
    coordinator.client.async_get_alerts.side_effect = MyWaterAdvisorError("private")
    coordinator.client.async_get_billing_cycles.return_value = [
        {"type": "current", "billingCycleStart": "private"}
    ]
    await coordinator._async_fetch_details("meter", datetime.now(UTC))
    await coordinator._async_import_external_statistic(
        [(datetime.now(UTC), 1)],
        statistic_id="private",
        name="usage",
        unit="gal",
        unit_class=None,
        per_reading_value=lambda value: int("private"),
        round_digits=2,
    )
    coordinator.client.async_get_meter_id.side_effect = ValueError("private")
    await coordinator._async_load_initial_details(None)
    assert "private" not in caplog.text
