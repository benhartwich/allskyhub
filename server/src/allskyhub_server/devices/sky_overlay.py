"""Constellations over a camera's image on the hub (roadmap H1): reads the lens and the
place from the camera's status; the drawing itself is shared with the camera
(``allskyhub_sky``)."""

from __future__ import annotations

import dataclasses
import datetime as dt
from dataclasses import dataclass, field
from functools import cache
from typing import Any

from pydantic import ValidationError

from allskyhub_protocol import Observatory, Orientation
from allskyhub_server.devices.aircraft import CREDIT, TRAIL, Tracks
from allskyhub_server.models import AircraftPass
from allskyhub_sky import (
    Overlay,
    alt_az,
    constellations,
    overlay,
    project,
    sidereal_deg,
    usable,
)


def orientation(status: dict[str, Any] | None) -> Orientation | None:
    raw = (status or {}).get("orientation")
    if not isinstance(raw, dict):
        return None
    try:
        found = Orientation.model_validate(raw)
    except ValidationError:
        return None
    return found if usable(found.lens) else None


def build(status: dict[str, Any] | None, at: dt.datetime) -> Overlay | None:
    """The overlay for an image taken ``at``; None without a usable lens or place."""
    found = orientation(status)
    settings: dict[str, Any] = (status or {}).get("settings") or {}
    lat, lon = settings.get("latitude"), settings.get("longitude")
    if found is None or found.lens is None:
        return None
    if not isinstance(lat, int | float) or not isinstance(lon, int | float):
        return None
    return overlay(found.lens, found.north_deg, found.mirrored, float(lat), float(lon), at)


# English: the IAU names of the constellations and E for east.
CARDINALS_EN = {"O": "E"}


@cache
def latin_names() -> dict[str, str]:
    """German constellation name → IAU name (Fuhrmann → Auriga)."""
    german, latin = constellations(), constellations(latin=True)
    return {name: latin[key][0] for key, (name, _ra, _dec) in german.items()}


def in_english(found: Overlay) -> Overlay:
    """The overlay with English labels, for the public pages in English."""
    names = latin_names()
    return dataclasses.replace(
        found,
        names=[dataclasses.replace(n, text=names.get(n.text, n.text)) for n in found.names],
        cardinals=[
            dataclasses.replace(c, text=CARDINALS_EN.get(c.text, c.text)) for c in found.cardinals
        ],
    )


def image_time(device_last_frame: dict[str, Any] | None, fallback: dt.datetime) -> dt.datetime:
    """When the shown image was taken (``captured_at`` of the last frame), else ``fallback``."""
    raw = (device_last_frame or {}).get("captured_at")
    if isinstance(raw, str):
        try:
            at = dt.datetime.fromisoformat(raw)
        except ValueError:
            return fallback
        return at if at.tzinfo else at.replace(tzinfo=dt.UTC)
    return fallback


@dataclass(frozen=True)
class Aircraft:
    x: float
    y: float
    text: str
    trail: str  # SVG path of the last minute, or ""


@dataclass(frozen=True)
class AircraftOverlay:
    """Roadmap H3 (SPEC §7.8): the aircraft above the horizon at the image's time."""

    width: int
    height: int
    items: list[Aircraft] = field(default_factory=lambda: list[Aircraft]())
    credit: str = CREDIT

    @property
    def font(self) -> float:
        return round(self.width / 80, 1)


TRAIL_STEP = dt.timedelta(seconds=10)


def _altitude(metres: float | None) -> str:
    return "" if metres is None else f" · {metres / 1000:.1f} km".replace(".", ",")


def build_aircraft(
    status: dict[str, Any] | None, at: dt.datetime, tracks: Tracks, device_id: str = ""
) -> AircraftOverlay | None:
    """None without a usable lens or place; an empty overlay when no aircraft is up."""
    found = orientation(status)
    settings: dict[str, Any] = (status or {}).get("settings") or {}
    lat, lon = settings.get("latitude"), settings.get("longitude")
    if found is None or found.lens is None:
        return None
    if not isinstance(lat, int | float) or not isinstance(lon, int | float):
        return None
    lens = found.lens

    def pixel(elevation: float, azimuth: float) -> tuple[float, float]:
        return project(elevation, azimuth, lens, found.north_deg, found.mirrored)

    result = AircraftOverlay(lens.width, lens.height)
    trails: dict[str, list[tuple[float, float]]] = {}
    t = at - TRAIL
    while t < at:
        for plane in tracks.planes(t, float(lat), float(lon), device_id=device_id):
            trails.setdefault(plane.hex, []).append(pixel(plane.elevation, plane.azimuth))
        t += TRAIL_STEP
    for plane in tracks.planes(at, float(lat), float(lon), device_id=device_id):
        x, y = pixel(plane.elevation, plane.azimuth)
        points = [*trails.get(plane.hex, []), (x, y)]
        trail = "M" + "L".join(f"{px:.1f} {py:.1f}" for px, py in points) if len(points) > 1 else ""
        result.items.append(Aircraft(x, y, plane.name + _altitude(plane.alt_m), trail))
    return result


@dataclass(frozen=True)
class DayPass:
    """Roadmap H9 (SPEC §7.8 By day): a pass from its start through its highest point to
    its end, in the camera image's pixels."""

    width: int
    height: int
    path: str
    top: tuple[float, float]


def day_pass(status: dict[str, Any] | None, found: AircraftPass) -> DayPass | None:
    """None without a usable lens (no orientation yet)."""
    from allskyhub_server.devices.overflight_map import great_circle

    lens_found = orientation(status)
    if lens_found is None or lens_found.lens is None:
        return None
    lens = lens_found.lens

    def pixel(alt: float, az: float) -> tuple[float, float]:
        return project(alt, az, lens, lens_found.north_deg, lens_found.mirrored)

    start = (found.start_alt_deg, found.start_az_deg)
    top = (found.top_alt_deg, found.top_az_deg)
    end = (found.end_alt_deg, found.end_az_deg)
    points = [*great_circle(start, top), *great_circle(top, end)[1:]]
    path = "M" + "L".join(f"{x:.1f} {y:.1f}" for x, y in (pixel(*p) for p in points))
    return DayPass(lens.width, lens.height, path, pixel(*top))


# Roadmap R5: a mount position older than this (against the image's time) is not drawn.
MOUNT_FRESH = dt.timedelta(minutes=10)


@dataclass(frozen=True)
class Telescope:
    """Roadmap R5 (SPEC §7.5): where the telescope points, in the image's pixels."""

    width: int
    height: int
    x: float
    y: float
    text: str  # the target's name, else "Teleskop" / "Telescope"
    target: str | None = None

    @property
    def size(self) -> float:
        """Half the crosshair's arm length."""
        return round(self.width / 40, 1)


def telescope(
    status: dict[str, Any] | None, at: dt.datetime, *, english: bool = False
) -> Telescope | None:
    """The mount's position (``status.observatory.mount``, SPEC §6.3) on an image taken
    ``at``; None without a lens, a place or a recent position, or when the telescope
    points below the horizon or outside the frame. The mount's coordinates are taken as of
    date: a mount reporting J2000 is off by a few tenths of a degree, inside the cross.
    Owner and members only: the caller checks that."""
    raw = (status or {}).get("observatory")
    if not isinstance(raw, dict):
        return None
    try:
        obs = Observatory.model_validate(raw)
    except ValidationError:
        return None
    mount = obs.mount
    if mount is None or abs(at - mount.at) > MOUNT_FRESH:
        return None
    found = orientation(status)
    settings: dict[str, Any] = (status or {}).get("settings") or {}
    lat, lon = settings.get("latitude"), settings.get("longitude")
    if found is None or found.lens is None:
        return None
    if not isinstance(lat, int | float) or not isinstance(lon, int | float):
        return None
    alt, az = alt_az(mount.ra_deg, mount.dec_deg, sidereal_deg(at, float(lon)), float(lat))
    if alt < 0:
        return None
    lens = found.lens
    x, y = project(alt, az, lens, found.north_deg, found.mirrored)
    if not (0 <= x <= lens.width and 0 <= y <= lens.height):
        return None
    text = obs.target or ("Telescope" if english else "Teleskop")
    return Telescope(lens.width, lens.height, x, y, text, obs.target)
