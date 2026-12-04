"""allskyhub: an allskyhub camera in Home Assistant (roadmap R3), without MQTT.

Reads the hub's read-only widget API with a key made in the allskyhub app.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import HubClient
from .const import CONF_HUB, CONF_KEY
from .coordinator import AllskyCoordinator

PLATFORMS = [Platform.BINARY_SENSOR, Platform.CAMERA, Platform.SENSOR]

type AllskyConfigEntry = ConfigEntry[AllskyCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: AllskyConfigEntry) -> bool:
    client = HubClient(async_get_clientsession(hass), entry.data[CONF_HUB], entry.data[CONF_KEY])
    coordinator = AllskyCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: AllskyConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
