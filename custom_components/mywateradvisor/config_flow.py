"""Config flow for MyWaterAdvisor."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import MyWaterAdvisorAuthError, MyWaterAdvisorClient, MyWaterAdvisorError
from .const import CONF_EMAIL, CONF_PASSWORD, DEFAULT_POLL, DOMAIN, MAX_POLL, MIN_POLL

_LOGGER = logging.getLogger(__name__)

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): str,
        vol.Required(CONF_PASSWORD): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
    }
)


class MyWaterAdvisorConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for MyWaterAdvisor."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return WaterOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        if user_input is not None:
            await self.async_set_unique_id(user_input[CONF_EMAIL].lower())
            self._abort_if_unique_id_configured()

            client = MyWaterAdvisorClient(
                async_get_clientsession(self.hass),
                user_input[CONF_EMAIL],
                user_input[CONF_PASSWORD],
            )
            try:
                await client.async_login()
                await client.async_get_meters()
            except MyWaterAdvisorAuthError:
                errors["base"] = "auth"
            except MyWaterAdvisorError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error validating MyWaterAdvisor credentials")
                errors["base"] = "unknown"
            else:
                return self.async_create_entry(title=user_input[CONF_EMAIL], data=user_input)

        return self.async_show_form(step_id="user", data_schema=STEP_USER_SCHEMA, errors=errors)

    async def async_step_reauth(self, entry_data: dict[str, Any]):
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        reauth_entry = self._get_reauth_entry()

        if user_input is not None:
            client = MyWaterAdvisorClient(
                async_get_clientsession(self.hass),
                reauth_entry.data[CONF_EMAIL],
                user_input[CONF_PASSWORD],
            )
            try:
                await client.async_login()
            except MyWaterAdvisorAuthError:
                errors["base"] = "auth"
            except MyWaterAdvisorError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error validating MyWaterAdvisor credentials")
                errors["base"] = "unknown"
            else:
                return self.async_update_reload_and_abort(
                    reauth_entry,
                    data={**reauth_entry.data, CONF_PASSWORD: user_input[CONF_PASSWORD]},
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PASSWORD): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    )
                }
            ),
            errors=errors,
            description_placeholders={"email": reauth_entry.data[CONF_EMAIL]},
        )


class WaterOptionsFlow(config_entries.OptionsFlowWithReload):
    """Reload with the selected cadence and local recorder sources."""

    async def async_step_init(self, user_input=None):
        schema = vol.Schema(
            {
                vol.Required("poll_minutes", default=DEFAULT_POLL): vol.All(
                    vol.Coerce(int), vol.Range(min=MIN_POLL, max=MAX_POLL)
                ),
                vol.Optional("irrigation"): EntitySelector(
                    EntitySelectorConfig(
                        domain=["switch", "binary_sensor", "valve"], multiple=True
                    )
                ),
                vol.Optional("soil_moisture"): EntitySelector(
                    EntitySelectorConfig(domain="sensor")
                ),
            }
        )
        if user_input is not None:
            return self.async_create_entry(title="", data=schema(user_input))
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                schema, self.config_entry.options
            ),
        )
