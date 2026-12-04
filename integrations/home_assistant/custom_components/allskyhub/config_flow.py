"""Set up with the hub's address and the key from the allskyhub app."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import AuthError, HubClient, HubError
from .const import CONF_HUB, CONF_KEY, DEFAULT_HUB, DOMAIN


class AllskyConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def _check(self, hub: str, key: str) -> tuple[dict[str, Any] | None, dict[str, str]]:
        client = HubClient(async_get_clientsession(self.hass), hub, key)
        try:
            return await client.state(), {}
        except AuthError:
            return None, {"base": "invalid_auth"}
        except HubError:
            return None, {"base": "cannot_connect"}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            hub = user_input[CONF_HUB].strip().rstrip("/")
            key = user_input[CONF_KEY].strip()
            state, errors = await self._check(hub, key)
            if state is not None:
                # The key itself never becomes the unique id: it is a secret.
                await self.async_set_unique_id(state.get("camera_id"))
                if self.unique_id is not None:
                    self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=state.get("name") or "allskyhub", data={CONF_HUB: hub, CONF_KEY: key}
                )
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HUB, default=DEFAULT_HUB): str,
                    vol.Required(CONF_KEY): str,
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """A new key from the app after the old one was replaced or removed."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            key = user_input[CONF_KEY].strip()
            state, errors = await self._check(entry.data[CONF_HUB], key)
            if state is not None:
                # A key of another camera would silently switch this entry's camera.
                await self.async_set_unique_id(state.get("camera_id"))
                self._abort_if_unique_id_mismatch(reason="wrong_camera")
                return self.async_update_reload_and_abort(entry, data_updates={CONF_KEY: key})
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_KEY): str}),
            errors=errors,
        )
