"""Binary sensor platform for MyWaterAdvisor."""
from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .sensor import _MyWaterAdvisorEntity
from .util import stable_entry_id


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            MyWaterAdvisorLeakAlertSensor(coordinator, entry),
            InsightProblem(coordinator, entry, "potential_leak"),
            InsightProblem(coordinator, entry, "api_health"),
            InsightProblem(coordinator, entry, "source_stale"),
            InsightProblem(coordinator, entry, "abnormal_usage"),
        ]
    )


class MyWaterAdvisorLeakAlertSensor(_MyWaterAdvisorEntity, BinarySensorEntity):
    """On when the portal has an active 'Suspected Leak' style alert."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_name = "Leak Alert"

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{stable_entry_id(entry)}_leak_alert"

    @property
    def is_on(self) -> bool | None:
        if (self.coordinator.data or {}).get("alerts_stale", True):
            return None
        alerts = self.coordinator.data.get("alerts") or []
        return any(
            "leak" in (a.get("alertTypeName") or "").lower() for a in alerts if isinstance(a, dict)
        )

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data or {}
        alerts = data.get("alerts") or []
        # Only type + time: raw portal records carry the service address and
        # meter serial (Frenck's HACS review nit, PR #15920). Same shape as
        # the Alerts Count sensor.
        leaks = [
            {"type": a.get("alertTypeName"), "time": a.get("alertTime")}
            for a in alerts
            if isinstance(a, dict) and "leak" in (a.get("alertTypeName") or "").lower()
        ]
        return {
            "alerts_stale": data.get("alerts_stale", True),
            "alerts_last_success": data.get("alerts_last_success"),
            "leak_alerts": leaks,
        }


class InsightProblem(_MyWaterAdvisorEntity, BinarySensorEntity):
    """Local indication, independent of utility alerts."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator, entry, key):
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{stable_entry_id(entry)}_{key}"
        self._attr_translation_key = key
        if key in ("api_health", "source_stale"):
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        if key == "api_health":
            self._attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    @property
    def available(self):
        return self.translation_key == "api_health" or super().available

    @property
    def is_on(self):
        if self.translation_key == "api_health":
            return self.coordinator.last_update_success
        return self.coordinator.data.get(self.translation_key)
