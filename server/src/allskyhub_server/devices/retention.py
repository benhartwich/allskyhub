"""How long a camera's pictures are kept (privacy policy): for the clean-up
(maintenance.py) and for the public page, where a starred night (night_archive.py) ends with
the usual time although its owner still has it."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from allskyhub_server.models import Device
from allskyhub_server.settings import Settings

# Roadmap N7: after Plus ends the longer archive stays this long, so a late renewal or a
# changed card does not cost the pictures.
PLUS_GRACE = dt.timedelta(days=30)


def has_plus(device: Device, now: dt.datetime) -> bool:
    """Plus or its grace time; the same as in the clean-up's ``_expired``."""
    since = now - PLUS_GRACE
    gift = device.plus_gift and (device.plus_gift_until is None or device.plus_gift_until > since)
    return gift or (device.plus_until is not None and device.plus_until > since)


@dataclass(frozen=True)
class Since:
    """What arrived at the hub before these is over without a star."""

    pictures: dt.datetime  # thumbnails, keograms, star trails
    videos: dt.datetime


def since(device: Device, settings: Settings, now: dt.datetime) -> Since:
    pictures, videos = settings.keep_thumb_days, settings.keep_full_days
    if has_plus(device, now):
        pictures = max(pictures, settings.keep_plus_thumb_days)
        videos = max(videos, settings.keep_plus_full_days)
    return Since(now - dt.timedelta(days=pictures), now - dt.timedelta(days=videos))
