"""Minimal API client for the MyWaterAdvisor (Harmony Encore) portal.

Reverse-engineered endpoints, documented publicly at
https://github.com/nitrogen76/ha-mywateradvisor/blob/master/API.md
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import aiohttp

from .const import (
    BASE_URL,
    KNOWN_APP_ID_FALLBACK,
    PORTAL_ROOT_URL,
    VACATION_DEFAULT_DAILY_LIMIT_GALLONS,
)

_LOGGER = logging.getLogger(__name__)

_TIMEOUT = aiohttp.ClientTimeout(total=30)
_RETRY_COUNT = 2
_TRANSIENT_STATUSES = (408, 429, 500, 502, 503, 504)
_RETRY_BACKOFF = 2  # seconds between retries
_APP_ID_RE = re.compile(r'app:\s*"([0-9a-fA-F-]{36})"')
_SCRIPT_SRC_RE = re.compile(r'<script[^>]+src="([^"]+\.js)"')


class MyWaterAdvisorError(Exception):
    """Generic API error."""


class MyWaterAdvisorAuthError(MyWaterAdvisorError):
    """Raised only for explicit authorization failures."""


class _TransientLoginError(MyWaterAdvisorError):
    """Let the caller decide whether its operation can be retried."""

    def __init__(self, message: str, delay: float = _RETRY_BACKOFF) -> None:
        super().__init__(message)
        self.delay = delay


def _retry_delay(value: str | None) -> float:
    """Accept delta seconds or HTTP dates without blocking a poll indefinitely."""
    if not value:
        return _RETRY_BACKOFF
    try:
        if value.isdecimal():
            return min(int(value), 30)
        seconds = (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
        return max(0, min(seconds, 30))
    except (TypeError, ValueError, OverflowError):
        return _RETRY_BACKOFF


async def _safe_json(resp: aiohttp.ClientResponse):
    """Write endpoints (POST/PUT/DELETE) often return an empty body."""
    text = await resp.text()
    if not text:
        return {}
    try:
        return json.loads(text)
    except ValueError:
        return {}


async def _discover_app_id(session: aiohttp.ClientSession) -> str | None:
    """Best-effort: pull the live app id out of the portal's JS bundle."""
    try:
        async with session.get(PORTAL_ROOT_URL, timeout=_TIMEOUT) as resp:
            html = await resp.text()
    except (aiohttp.ClientError, TimeoutError):
        return None

    for src in _SCRIPT_SRC_RE.findall(html):
        url = src if src.startswith("http") else f"{PORTAL_ROOT_URL}{src if src.startswith('/') else '/' + src}"
        try:
            async with session.get(url, timeout=_TIMEOUT) as resp:
                text = await resp.text()
        except (aiohttp.ClientError, TimeoutError):
            continue
        match = _APP_ID_RE.search(text)
        if match:
            return match.group(1)
    return None


class MyWaterAdvisorClient:
    """Talks to the MyWaterAdvisor customer portal API."""

    def __init__(self, session: aiohttp.ClientSession, email: str, password: str) -> None:
        self._session = session
        self._email = email
        self._password = password
        self._token: str | None = None
        self._login_lock = asyncio.Lock()
        self._generation = 0
        self._auth_failed = False
        self._app_id: str | None = None
        self._meter_id: str | None = None
        self._meter_info: dict | None = None

    async def _get_app_id(self) -> str:
        if self._app_id is None:
            self._app_id = await _discover_app_id(self._session) or KNOWN_APP_ID_FALLBACK
        return self._app_id

    async def async_login(self) -> str:
        async with self._login_lock:
            if self._token is None:
                # Reauthentication creates a new client with new credentials.
                if self._auth_failed:
                    raise MyWaterAdvisorAuthError("Authentication required")
                try:
                    self._token = await self._login()
                except MyWaterAdvisorAuthError:
                    self._auth_failed = True
                    raise
                self._generation += 1
            return self._token

    async def _login(self) -> str:
        app_id = await self._get_app_id()
        payload = {
            "email": self._email,
            "pw": self._password,
            "type": 1,
            "app": app_id,
            "deviceId": str(uuid.uuid4()),
            "osType": 3,
        }
        headers = {"x-app-id": app_id, "Content-Type": "application/json"}
        try:
            async with self._session.post(
                f"{BASE_URL}/consumer/login", json=payload, headers=headers,
                timeout=_TIMEOUT, allow_redirects=False,
            ) as resp:
                if resp.status in (401, 403):
                    raise MyWaterAdvisorAuthError("Invalid email or password")
                if resp.status in _TRANSIENT_STATUSES:
                    raise _TransientLoginError(
                        f"Login failed (HTTP {resp.status})",
                        _retry_delay(resp.headers.get("Retry-After")),
                    )
                if not 200 <= resp.status < 300:
                    raise MyWaterAdvisorError(f"Login failed (HTTP {resp.status})")
                data = await resp.json()
        except (aiohttp.ClientSSLError, aiohttp.ServerFingerprintMismatch):
            raise MyWaterAdvisorError("Secure connection failed") from None
        except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, TimeoutError):
            raise _TransientLoginError("Login connection interrupted") from None
        except (aiohttp.ClientError, ValueError):
            raise MyWaterAdvisorError("Login request failed") from None

        token = data.get("token") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token.strip():
            raise MyWaterAdvisorError("Login response did not include a valid token")
        return token

    async def _request(self, method: str, path: str, json_body=None):
        """Keep a single auth refresh budget across all transient GET retries."""
        remaining = _RETRY_COUNT if method == "GET" else 0
        refreshed = False
        while True:
            delay = _RETRY_BACKOFF
            try:
                token = await self.async_login()
                generation = self._generation
                headers = {"x-app-id": await self._get_app_id(), "x-access-token": token}
                async with self._session.request(
                    method, f"{BASE_URL}{path}", headers=headers, json=json_body,
                    timeout=_TIMEOUT, allow_redirects=False,
                ) as resp:
                    status = resp.status
                    if status in (401, 403):
                        # A late response must not invalidate another task's new login.
                        if generation == self._generation:
                            self._token = None
                            if refreshed:
                                self._auth_failed = True
                        if refreshed or method != "GET":
                            raise MyWaterAdvisorAuthError("Authorization rejected")
                        refreshed = True
                        continue
                    if 200 <= status < 300:
                        return await _safe_json(resp)
                    failure = f"Portal request failed (HTTP {status})"
                    if status not in _TRANSIENT_STATUSES:
                        raise MyWaterAdvisorError(failure)
                    delay = _retry_delay(resp.headers.get("Retry-After"))
            except _TransientLoginError as err:
                failure, delay = str(err), err.delay
            except (aiohttp.ClientSSLError, aiohttp.ServerFingerprintMismatch):
                raise MyWaterAdvisorError("Secure connection failed") from None
            except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, TimeoutError):
                failure = "Portal connection interrupted"
            except (aiohttp.ClientError, ValueError):
                raise MyWaterAdvisorError("Portal request failed") from None

            if not remaining:
                raise MyWaterAdvisorError(failure)
            remaining -= 1
            _LOGGER.debug("%s; retrying read in %ss", failure, delay)
            await asyncio.sleep(delay)

    async def async_get_meters(self):
        return await self._request("GET", "/consumer/meters")

    async def _ensure_meter_info(self) -> dict:
        """Fetch and cache the account's meter object. One network call, ever."""
        if self._meter_info is not None:
            return self._meter_info

        data = await self.async_get_meters()
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            items = data.get("meters") or data.get("data") or []
        else:
            items = []

        if not isinstance(items, list) or not items or not isinstance(items[0], dict):
            raise MyWaterAdvisorError("No valid meter found in response")

        self._meter_info = items[0]
        return self._meter_info

    async def async_get_meter_info(self) -> dict:
        return await self._ensure_meter_info()

    async def async_get_meter_id(self) -> str:
        if self._meter_id is not None:
            return self._meter_id

        meter = await self._ensure_meter_info()
        # Despite the name, the portal's path parameter is this "meterCount"
        # value, not the meter serial number (meterSn) — confirmed by the
        # portal returning {"error": "Invalid meter count"} when meterSn
        # was used instead.
        for key in ("meterCount", "id", "meterId", "meter_id", "meterID", "meterSn"):
            if key in meter:
                self._meter_id = meter[key]
                return self._meter_id

        raise MyWaterAdvisorError("No meter ID found in response")

    async def async_get_hourly_consumption(self, start: datetime, end: datetime):
        meter_id = await self.async_get_meter_id()
        start_str = start.strftime("%m-%d-%Y")
        end_str = end.strftime("%m-%d-%Y")
        return await self._request("GET", f"/consumption/hourly/{meter_id}/{start_str}/{end_str}")

    async def async_get_daily_consumption(self, start: datetime, end: datetime):
        meter_id = await self.async_get_meter_id()
        start_str = start.strftime("%m-%d-%Y")
        end_str = end.strftime("%m-%d-%Y")
        return await self._request("GET", f"/consumption/daily/{meter_id}/{start_str}/{end_str}")

    async def async_get_alerts(self):
        """GET /consumer/myalerts — items carry logId, alertTypeId, alertTypeName,
        alertTime, meterSn, address (confirmed from the portal's own JS bundle)."""
        return await self._request("GET", "/consumer/myalerts")

    async def async_get_forecast(self):
        """GET /v1/consumption/forecast/{meterId} — {"estimatedConsumption": <gallons>}."""
        meter_id = await self.async_get_meter_id()
        return await self._request("GET", f"/v1/consumption/forecast/{meter_id}")

    async def async_get_vacations(self):
        """GET /consumer/vacations/ — list of {vacationID, startDate, endDate,
        consumptionDailyLimit, meterCount} scheduled date ranges."""
        return await self._request("GET", "/consumer/vacations/")

    async def async_get_billing_cycles(self):
        """GET /v1.1/meters/billing-cycles — list of {type: current|previous,
        billingCycleStart, billingCycleEnd} per meter."""
        return await self._request("GET", "/v1.1/meters/billing-cycles")

    async def async_get_monthly_limit(self):
        """GET /v1.1/consumer/settings/monthlylimit/{meterId} — the user's configured
        billing-cycle consumption budget. Response shape unconfirmed against a live
        account; parsed defensively by the caller."""
        meter_id = await self.async_get_meter_id()
        return await self._request("GET", f"/v1.1/consumer/settings/monthlylimit/{meter_id}")

    async def async_get_avg_households(self, start: datetime, end: datetime):
        """GET /consumption/avghouseholds/{start}/{end} — neighborhood comparison data.

        Least-confirmed endpoint: the portal's own JS only shows the call site, not
        the response shape or exact date-string format it expects. Guessing MM-YYYY
        to match this month-granularity feature; caller must treat failures/odd
        shapes as non-fatal.
        """
        start_str = start.strftime("%m-%Y")
        end_str = end.strftime("%m-%Y")
        return await self._request("GET", f"/consumption/avghouseholds/{start_str}/{end_str}")

    @staticmethod
    def _standard_datetime(value: datetime) -> str:
        """Match the portal's moment.js STANDARD_FORMAT: YYYY-MM-DDTHH:mm:ss.SSSZ."""
        return value.isoformat(timespec="milliseconds")

    async def async_create_vacation(
        self, start: datetime, end: datetime, daily_limit: float | None
    ) -> None:
        """POST /consumer/vacations/ — schedule a new vacation date range.

        The portal 400s with {"errors":{"ConsumptionDailyLimit":["...required"]}}
        if this is null — confirmed live. Falls back to a default rather than
        sending null.
        """
        meter_id = await self.async_get_meter_id()
        if daily_limit is None:
            daily_limit = VACATION_DEFAULT_DAILY_LIMIT_GALLONS
        body = {
            "vacationID": 0,
            "startDate": self._standard_datetime(start),
            "endDate": self._standard_datetime(end),
            "consumptionDailyLimit": daily_limit,
            "meterCount": meter_id,
        }
        await self._request("POST", "/consumer/vacations/", json_body=body)

    async def async_cancel_vacation(self, vacation_id) -> None:
        """DELETE /consumer/vacations/{vacationID}.

        The portal sends an empty JSON object body (F(a,{},!0,t) in the JS),
        so we send {} too rather than a bodyless DELETE.
        """
        await self._request("DELETE", f"/consumer/vacations/{vacation_id}", json_body={})

    async def async_set_monthly_limit(self, limit: float) -> None:
        """POST /v1.1/consumer/settings/monthlylimit/{meterId}/{limit}.

        The value is a URL path segment, not a body field — matches the
        portal's own call site. Order confirmed from the JS call site itself:
        function(e,t,a){...+t+"/"+e}(monthlyLimit, meterCount, cb) means the
        URL is .../{meterCount}/{monthlyLimit}, meter id first.

        The portal's POST wrapper is j(n,{},!0,a): a POST whose body is an
        empty JSON object with Content-Type: application/json. We send {} to
        reproduce that exactly rather than a bodyless POST (aiohttp sends no
        body and no Content-Type when json_body is None), since the server
        accepted the empty-object form and may otherwise silently no-op.
        """
        meter_id = await self.async_get_meter_id()
        limit_str = str(int(limit)) if float(limit).is_integer() else str(limit)
        await self._request(
            "POST",
            f"/v1.1/consumer/settings/monthlylimit/{meter_id}/{limit_str}",
            json_body={},
        )

    async def async_clear_monthly_limit(self) -> None:
        """DELETE /v1.1/consumer/settings/monthlylimit/{meterId}.

        Portal sends an empty JSON object body (F(a,{},!0,t)); we match it.
        """
        meter_id = await self.async_get_meter_id()
        await self._request(
            "DELETE", f"/v1.1/consumer/settings/monthlylimit/{meter_id}", json_body={}
        )
