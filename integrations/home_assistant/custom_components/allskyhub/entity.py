"""Shared base: every entity belongs to the one camera device."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import AllskyCoordinator


class AllskyEntity(CoordinatorEntity[AllskyCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, coordinator: AllskyCoordinator, key: str) -> None:
        super().__init__(coordinator)
        camera_id = coordinator.config_entry.unique_id or coordinator.config_entry.entry_id
        self._attr_unique_id = f"{camera_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, camera_id)},
            name=coordinator.data.get("name"),
            manufacturer="allskyhub",
            model="Allsky camera",
        )
