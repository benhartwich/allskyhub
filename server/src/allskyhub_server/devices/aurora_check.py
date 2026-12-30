"""Aurora events against the measured geomagnetic activity (SPEC §7.14).

The camera knows aurora by its colour alone, and cloud lit from below or a white balance
that is off can be just as green (Benjamin, 2026-12-30: seven "auroras" in two nights at
Kp 2 to 4, about 50° N). Without a geomagnetic storm there is no aurora at mid latitudes, so
the hub compares each event with NOAA's Kp and labels what cannot be one.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import math
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_server.devices import labels
from allskyhub_server.devices.connections import ConnectionRegistry
from allskyhub_server.devices.space_weather import KpCache, KpForecast, needed_kp
from allskyhub_server.models import Device, EventRecord

# "labelled": it cannot be aurora; "lifted": our label went off again; None: no change.
Verdict = Literal["labelled", "lifted"] | None
# Tells people of an event nobody heard of while the label was on: device, event.
Tell = Callable[[str, str], Awaitable[None]]

log = logging.getLogger(__name__)

DETAIL = "zu ruhiges Erdmagnetfeld (Kp)"
# A camera sees aurora fainter and lower than the eye does, for which `needed_kp` stands.
MARGIN = 2.0
STEP = dt.timedelta(hours=3)  # a Kp value holds for three hours
# NOAA's list goes back about a week.
LOOK_BACK = dt.timedelta(days=6)
EVERY = dt.timedelta(minutes=10)
# The north geomagnetic pole of the centred dipole (IGRF-14, 2025).
POLE_LAT, POLE_LON = 80.8, -72.8


def geomagnetic_latitude(lat: float, lon: float) -> float:
    """Of the centred dipole: aurora follows it, not the geographic one (North America
    lies about 10° closer to the oval than Europe at the same latitude)."""
    a, p = math.radians(lat), math.radians(POLE_LAT)
    s = math.sin(a) * math.sin(p) + math.cos(a) * math.cos(p) * math.cos(
        math.radians(lon - POLE_LON)
    )
    return math.degrees(math.asin(max(-1.0, min(1.0, s))))


def highest_kp(forecast: KpForecast, start: dt.datetime, end: dt.datetime) -> float | None:
    """The highest Kp from three hours before the event to three hours after it; None when
    the values do not cover the event itself."""
    if not any(at <= start < at + STEP for at, _ in forecast.values):
        return None
    if not any(at <= end < at + STEP for at, _ in forecast.values):
        return None
    return max(kp for at, kp in forecast.values if at < end + STEP and at + STEP > start - STEP)


def possible(
    forecast: KpForecast, place: tuple[float, float], start: dt.datetime, end: dt.datetime
) -> bool | None:
    """Whether aurora could be seen there and then; None: not known."""
    kp = highest_kp(forecast, start, end)
    if kp is None:
        return None
    return kp >= needed_kp(geomagnetic_latitude(*place)) - MARGIN


def place_of(device: Device) -> tuple[float, float] | None:
    settings: dict[str, Any] = (device.last_status or {}).get("settings") or {}
    lat, lon = settings.get("latitude"), settings.get("longitude")
    if not isinstance(lat, int | float) or not isinstance(lon, int | float):
        return None
    return float(lat), float(lon)


def _ours(event: EventRecord) -> bool:
    return event.label_auto and event.label_detail == DETAIL


async def judge(db: AsyncSession, event: EventRecord, forecast: KpForecast) -> Verdict:
    """Labels one aurora event, or takes the label off again when the Kp has risen since.
    The caller commits, delivers the label and tells people of a lifted one."""
    if event.kind != "aurora" or (event.data or {}).get("imported"):
        return None
    device = await db.get(Device, event.device_id)
    place = place_of(device) if device is not None else None
    if place is None:
        return None
    verdict = possible(forecast, place, event.start, event.end)
    now = dt.datetime.now(dt.UTC)
    if verdict is False:
        return "labelled" if await labels.set_auto(db, event, "other", DETAIL, now) else None
    if verdict is True and _ours(event) and await labels.clear_auto(db, event, now):
        return "lifted"
    return None


async def check(
    db: AsyncSession, forecast: KpForecast, now: dt.datetime
) -> dict[tuple[str, str], Verdict]:
    """All aurora events the values reach back to, without the owner's own label. Commits;
    returns the events (camera, id) whose labels changed."""
    changed: dict[tuple[str, str], Verdict] = {}
    rows = await db.scalars(
        select(EventRecord).where(
            EventRecord.kind == "aurora",
            EventRecord.start >= now - LOOK_BACK,
            or_(EventRecord.labelled_at.is_(None), EventRecord.label_auto.is_(True)),
        )
    )
    for event in list(rows):
        verdict = await judge(db, event, forecast)
        if verdict is not None:
            changed[event.device_id, event.event_id] = verdict
    await db.commit()
    return changed


async def run_forever(
    maker: async_sessionmaker[AsyncSession], kp: KpCache, registry: ConnectionRegistry, tell: Tell
) -> None:
    while True:
        try:
            forecast = await kp.get()
            if forecast is not None:
                async with maker() as db:
                    changed = await check(db, forecast, dt.datetime.now(dt.UTC))
                for device_id in {device for device, _ in changed}:
                    if registry.is_online(device_id):
                        labels.deliver_later(maker, registry, device_id)
                for (device_id, event_id), verdict in changed.items():
                    if verdict == "lifted":
                        await tell(device_id, event_id)
        except Exception:  # never let one bad round end the loop
            log.exception("aurora check failed")
        await asyncio.sleep(EVERY.total_seconds())
