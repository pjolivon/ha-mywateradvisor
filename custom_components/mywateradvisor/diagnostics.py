"""Allowlist operational metadata only; never serialize entry or portal payloads."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict:
    coordinator = hass.data[DOMAIN][entry.entry_id]
    data = coordinator.data
    return {
        "api_health": coordinator.last_update_success,
        "poll_minutes": int(coordinator.update_interval.total_seconds() / 60),
        "source_stale": data["source_stale"],
        "last_successful_sync": data["last_successful_sync"].isoformat(),
        "covered_hours": len(coordinator._hours),
        "alerts_stale": data.get("alerts_stale", True),
    }
