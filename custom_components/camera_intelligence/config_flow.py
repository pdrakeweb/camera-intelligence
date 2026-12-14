"""Config flow for the Camera Intelligence integration.

Single-step setup (no user input required): the integration is fed by an
external agent over its local HTTP API. The options flow edits the driver
list used by sensor.drivers_home and the vehicle presence hints, so who
counts as a driver is a settings change, not a code change.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.helpers import selector

from .const import CONF_DRIVERS, DEFAULT_DRIVERS, DOMAIN
from .presence_hints import PERSONS


class CameraIntelligenceConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle the config flow for Camera Intelligence."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        """Confirm setup from the UI (no input needed)."""
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")
        if user_input is not None:
            return self.async_create_entry(title="Camera Intelligence", data={})
        return self.async_show_form(step_id="user")

    async def async_step_import(self, import_config: dict[str, Any] | None):
        """Import a legacy YAML configuration."""
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")
        return self.async_create_entry(
            title="Camera Intelligence", data=dict(import_config or {})
        )

    @staticmethod
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Return the options flow handler."""
        return CameraIntelligenceOptionsFlow()


class CameraIntelligenceOptionsFlow(config_entries.OptionsFlow):
    """Edit the driver list (who counts in sensor.drivers_home)."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ):
        """Show/edit the driver multi-select."""
        if user_input is not None:
            drivers = [d for d in user_input.get(CONF_DRIVERS, []) if d in PERSONS]
            return self.async_create_entry(title="", data={CONF_DRIVERS: drivers})

        current = self.config_entry.options.get(
            CONF_DRIVERS,
            self.config_entry.data.get(CONF_DRIVERS, DEFAULT_DRIVERS),
        )
        schema = vol.Schema(
            {
                vol.Required(CONF_DRIVERS, default=list(current)): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            selector.SelectOptionDict(
                                value=person_id, label=cfg["name"]
                            )
                            for person_id, cfg in PERSONS.items()
                        ],
                        multiple=True,
                        mode=selector.SelectSelectorMode.LIST,
                    )
                )
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
