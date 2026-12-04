"""The live picture and last night's keogram and star trails as camera entities."""

from __future__ import annotations

from datetime import datetime, timedelta

from homeassistant.components.camera import Camera
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import AllskyConfigEntry
from .api import AuthError, HubError
from .const import PRODUCT_REFRESH
from .coordinator import AllskyCoordinator
from .entity import AllskyEntity

# entity key -> path below /api/v1/widget, and how long a fetched picture is kept
PICTURES = {
    "live": ("/image.jpg", timedelta(seconds=30)),
    "keogram": ("/product/keogram.jpg", PRODUCT_REFRESH),
    "startrails": ("/product/startrails.jpg", PRODUCT_REFRESH),
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AllskyConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities(AllskyPicture(entry.runtime_data, key) for key in PICTURES)


class AllskyPicture(AllskyEntity, Camera):
    _attr_content_type = "image/jpeg"

    def __init__(self, coordinator: AllskyCoordinator, key: str) -> None:
        AllskyEntity.__init__(self, coordinator, key)
        Camera.__init__(self)
        self._path, self._keep = PICTURES[key]
        self._image: bytes | None = None
        self._fetched: datetime | None = None

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        now = dt_util.utcnow()
        if self._fetched is None or now - self._fetched >= self._keep:
            try:
                self._image = await self.coordinator.client.image(self._path)
                self._fetched = now
            except (AuthError, HubError):
                # Keep showing the last picture; the coordinator reports the problem.
                pass
        return self._image
