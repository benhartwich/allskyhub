"""Online, rain on the dome (SPEC §7.13) and the camera's safety monitor (§7.5)."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import AllskyConfigEntry
from .coordinator import AllskyCoordinator
from .entity import AllskyEntity

# key -> device class; "safe" is inverted: Home Assistant's safety sensor is on when unsafe.
BINARY = {
    "online": BinarySensorDeviceClass.CONNECTIVITY,
    "rain": BinarySensorDeviceClass.MOISTURE,
    "safe": BinarySensorDeviceClass.SAFETY,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AllskyConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities(AllskyBinary(entry.runtime_data, key) for key in BINARY)


class AllskyBinary(AllskyEntity, BinarySensorEntity):
    def __init__(self, coordinator: AllskyCoordinator, key: str) -> None:
        super().__init__(coordinator, key)
        self._key = key
        self._attr_device_class = BINARY[key]

    @property
    def is_on(self) -> bool | None:
        value = self.coordinator.data.get(self._key)
        if not isinstance(value, bool):
            return None
        return not value if self._key == "safe" else value
