"""Sky values from the camera's last status (SPEC §6.3), unknown while missing (by day)."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.sensor import (
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import AllskyConfigEntry
from .coordinator import AllskyCoordinator
from .entity import AllskyEntity


@dataclass(frozen=True, kw_only=True)
class AllskySensorDescription(SensorEntityDescription):
    scale: float = 1.0
    digits: int | None = None


SENSORS = (
    AllskySensorDescription(
        key="cloud_cover",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        scale=100.0,
        digits=0,
    ),
    AllskySensorDescription(
        key="sqm_mag",
        native_unit_of_measurement="mag/arcsec²",
        state_class=SensorStateClass.MEASUREMENT,
        digits=2,
    ),
    AllskySensorDescription(key="stars", state_class=SensorStateClass.MEASUREMENT),
    AllskySensorDescription(
        key="transparency",
        native_unit_of_measurement="mag",
        state_class=SensorStateClass.MEASUREMENT,
        digits=2,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AllskyConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities(AllskySensor(entry.runtime_data, d) for d in SENSORS)


class AllskySensor(AllskyEntity, SensorEntity):
    entity_description: AllskySensorDescription

    def __init__(
        self, coordinator: AllskyCoordinator, description: AllskySensorDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description
        self._attr_suggested_display_precision = description.digits

    @property
    def native_value(self) -> float | int | None:
        value = self.coordinator.data.get(self.entity_description.key)
        if not isinstance(value, int | float) or isinstance(value, bool):
            return None
        if self.entity_description.scale != 1.0:
            return value * self.entity_description.scale
        return value
