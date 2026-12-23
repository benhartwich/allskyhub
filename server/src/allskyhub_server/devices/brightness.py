"""Sky brightness per sky cell (SPEC §6.3 ``brightness_map``, roadmap L37).

A single map is skewed by the Milky Way and passing clouds (SPEC §6.3, known limits), so
the hub shows only the night map: per cell the median over the night's frames in which
that cell was clear (its ``cloud_map`` cell below ``CLEAR_CELL``) and the moon was below
the horizon. The map is kept in ``NightStat`` and outlives the samples.

Cells: 16 azimuth sectors of 22.5° (sector k from k·22.5°, north through east) times the
three altitude bands of ``cloud_map``; index = 16·band + sector.
"""

from __future__ import annotations

import datetime as dt
import math
import statistics
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from allskyhub_server.devices.bright_satellites import location
from allskyhub_server.devices.sky_overlay import orientation
from allskyhub_server.models import Frame, NightStat, SkySample
from allskyhub_sky import project
from allskyhub_sky.astro import moon_altitude

SECTORS = 16
BANDS = ((15.0, 40.0), (40.0, 65.0), (65.0, 90.0))  # SPEC §6.3, as cloud_map
CELLS = SECTORS * len(BANDS)
CLEAR_CELL = 0.1  # cloud_map value below which a cell counts as clear
MIN_FRAMES = 6  # clear moonless frames per cell for its night value
# The colour scale is fixed so nights and cameras compare: city sky to a dark site.
SCALE = (17.0, 22.0)
# Sequential blue ramp (dataviz reference palette, steps 100..650): light = bright sky,
# dark = dark sky.
RAMP = ("#cde2fb", "#9ec5f4", "#6da7ec", "#3987e5", "#256abf", "#184f95", "#104281")
ARC_STEP = 4  # points per sector edge on a curved border


def cloud_cell(index: int) -> int:
    """The ``cloud_map`` cell a brightness cell lies in (SPEC §6.3)."""
    band, sector = divmod(index, SECTORS)
    return 8 * band + ((sector + 1) // 2) % 8


def cell_bounds(index: int) -> tuple[float, float, float, float]:
    """(alt_low, alt_high, az_start, az_end) in degrees."""
    band, sector = divmod(index, SECTORS)
    low, high = BANDS[band]
    return low, high, sector * 22.5, (sector + 1) * 22.5


def _floats(raw: Any, length: int) -> list[float | None] | None:
    if not isinstance(raw, list) or len(cast(list[Any], raw)) != length:
        return None
    out: list[float | None] = []
    for v in cast(list[Any], raw):
        out.append(float(v) if isinstance(v, int | float) and not isinstance(v, bool) else None)
    return out


@dataclass(frozen=True)
class NightMap:
    values: list[float | None]  # CELLS values, mag/arcsec²
    flat: str | None  # SPEC §6.3 brightness_map_flat of the frames used
    frames: int  # frames that gave at least one cell


def night_map(samples: Iterable[SkySample], lat: float, lon: float) -> NightMap | None:
    """The night's map from its samples; None if no cell has ``MIN_FRAMES`` values.

    Only frames with the night's most common correction (``flat``) are used, so a night
    in which the twilight flat arrived does not mix both."""
    usable: list[tuple[SkySample, list[float | None], list[float | None]]] = []
    for s in samples:
        values = _floats(s.brightness_map, CELLS)
        clouds = _floats(s.cloud_map, 24)
        if values is None or clouds is None or not any(v is not None for v in values):
            continue
        usable.append((s, values, clouds))
    if not usable:
        return None
    flat = Counter(s.brightness_map_flat for s, _, _ in usable).most_common(1)[0][0]
    per_cell: list[list[float]] = [[] for _ in range(CELLS)]
    frames = 0
    for s, values, clouds in usable:
        if s.brightness_map_flat != flat or moon_altitude(s.at, lat, lon) >= 0:
            continue
        used = False
        for i, v in enumerate(values):
            cloud = clouds[cloud_cell(i)]
            if v is not None and cloud is not None and cloud < CLEAR_CELL:
                per_cell[i].append(v)
                used = True
        frames += used
    result: list[float | None] = [
        round(statistics.median(vs), 2) if len(vs) >= MIN_FRAMES else None for vs in per_cell
    ]
    if all(v is None for v in result):
        return None
    return NightMap(result, flat, frames)


def color(value: float) -> str:
    """The ramp's colour for a value on the fixed ``SCALE``, interpolated between its
    steps (a tenth of a magnitude still shows)."""
    low, high = SCALE
    t = min(max((value - low) / (high - low), 0.0), 1.0) * (len(RAMP) - 1)
    k = min(int(t), len(RAMP) - 2)
    a, b = RAMP[k], RAMP[k + 1]
    f = t - k
    mixed = (round(int(a[i : i + 2], 16) * (1 - f) + int(b[i : i + 2], 16) * f) for i in (1, 3, 5))
    return "#" + "".join(f"{c:02x}" for c in mixed)


# The colour regions over a real frame of the night (Benjamin, 2026-11-30: a photo with
# coloured areas, not a schematic chart; the plain blue ramp hardly shows on a dark
# sky): the camera map's light-pollution classes (camera_map.SQM_CLASSES), city white
# to very dark blue, interpolated between them.
REGIONS = (
    (18.5, "#f2f2f2"), (19.5, "#d8392b"), (20.4, "#ec8a1c"),
    (21.0, "#d4c62b"), (21.5, "#2f9e5b"), (22.0, "#2846b8"),
)  # fmt: skip


def _mix(a: str, b: str, f: float) -> str:
    mixed = (round(int(a[i : i + 2], 16) * (1 - f) + int(b[i : i + 2], 16) * f) for i in (1, 3, 5))
    return "#" + "".join(f"{c:02x}" for c in mixed)


def region_color(value: float) -> str:
    """The photo's colour for a value: the light-pollution classes, blended."""
    if value <= REGIONS[0][0]:
        return REGIONS[0][1]
    for (v0, c0), (v1, c1) in pairwise(REGIONS):
        if value <= v1:
            return _mix(c0, c1, (value - v0) / (v1 - v0))
    return REGIONS[-1][1]


def region_legend(english: bool = False) -> list[dict[str, str]]:
    def number(v: float) -> str:
        return f"{v:.1f}" if english else f"{v:.1f}".replace(".", ",")

    return [{"color": c, "value": number(v)} for v, c in REGIONS]


# The heatmap over the photo (Benjamin, 2026-11-30, after a screenshot of another allsky
# UI): the cell values interpolated between the cell centres onto a finer grid, so the
# colours flow instead of showing 48 blocks; the page softens the seams with a blur.
HEAT_AZ = 32  # azimuth steps of the grid
HEAT_ALT = 5.0  # altitude step of the grid, degrees
_CENTRES = tuple((low + high) / 2 for low, high in BANDS)


def _ring_value(values: Sequence[float | None], band: int, az: float) -> float | None:
    """A band's value at an azimuth, linear between the two nearest sector centres."""
    pos = (az / (360.0 / SECTORS) - 0.5) % SECTORS
    k = int(pos)
    f = pos - k
    pairs = ((values[band * SECTORS + k], 1 - f), (values[band * SECTORS + (k + 1) % SECTORS], f))
    weight = sum(w for v, w in pairs if v is not None)
    if weight <= 0:
        return None
    return sum(v * w for v, w in pairs if v is not None) / weight


def heat_value(values: Sequence[float | None], alt: float, az: float) -> float | None:
    """The interpolated value at (alt, az): along the azimuth in each band, then between
    the bands' centre altitudes (held below the lowest and above the highest)."""
    if alt <= _CENTRES[0]:
        return _ring_value(values, 0, az)
    if alt >= _CENTRES[-1]:
        return _ring_value(values, len(BANDS) - 1, az)
    band = next(b for b in range(len(BANDS) - 1) if alt <= _CENTRES[b + 1])
    f = (alt - _CENTRES[band]) / (_CENTRES[band + 1] - _CENTRES[band])
    pairs = ((_ring_value(values, band, az), 1 - f), (_ring_value(values, band + 1, az), f))
    weight = sum(w for v, w in pairs if v is not None)
    if weight <= 0:
        return None
    return sum(v * w for v, w in pairs if v is not None) / weight


def heat(
    values: Sequence[float | None], point: Callable[[float, float], tuple[float, float]]
) -> list[tuple[str, str]]:
    """The heatmap as (path, colour) patches through ``point(alt, az) -> (x, y)``."""
    out: list[tuple[str, str]] = []
    step = 360.0 / HEAT_AZ
    rows = round((90.0 - BANDS[0][0]) / HEAT_ALT)
    for r in range(rows):
        low = BANDS[0][0] + r * HEAT_ALT
        high = low + HEAT_ALT
        for k in range(HEAT_AZ):
            az0, az1 = k * step, (k + 1) * step
            v = heat_value(values, (low + high) / 2, (az0 + az1) / 2)
            if v is None:
                continue
            ring = [point(low, az0), point(low, az1), point(high, az1), point(high, az0)]
            path = "M" + "L".join(f"{x:.0f} {y:.0f}" for x, y in ring) + "Z"
            out.append((path, region_color(v)))
    return out


def _cell_path(index: int, point: Callable[[float, float], tuple[float, float]]) -> str:
    """A closed SVG path around a cell: the lower arc, then the upper arc backwards."""
    low, high, az0, az1 = cell_bounds(index)
    azs = [az0 + (az1 - az0) * k / ARC_STEP for k in range(ARC_STEP + 1)]
    ring = [point(low, az) for az in azs] + [point(high, az) for az in reversed(azs)]
    return "M" + "L".join(f"{x:.1f} {y:.1f}" for x, y in ring) + "Z"


@dataclass(frozen=True)
class Cell:
    index: int
    path: str
    value: float
    color: str
    label: str  # "NNO · 40–65°: 20,85"


DIRECTIONS = (
    "N", "NNO", "NO", "ONO", "O", "OSO", "SO", "SSO",
    "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW",
)  # fmt: skip
DIRECTIONS_EN = (
    "N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
    "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW",
)  # fmt: skip


def cells(
    values: Sequence[float | None],
    point: Callable[[float, float], tuple[float, float]],
    english: bool = False,
) -> list[Cell]:
    """The measured cells as paths through ``point(alt, az) -> (x, y)``."""
    out: list[Cell] = []
    names = DIRECTIONS_EN if english else DIRECTIONS
    for i, v in enumerate(values):
        if v is None:
            continue
        low, high, _, _ = cell_bounds(i)
        number = f"{v:.2f}" if english else f"{v:.2f}".replace(".", ",")
        label = f"{names[i % SECTORS]} · {low:.0f}–{high:.0f}°: {number}"
        out.append(Cell(i, _cell_path(i, point), v, color(v), label))
    return out


# The polar chart of the web pages: zenith in the middle, the horizon (15°) at the rim,
# north up and east on the left, as one looks up at the sky (and as the image shows it).
CHART_SIZE = 240
CHART_RADIUS = 104.0


def chart_point(alt: float, az: float) -> tuple[float, float]:
    r = CHART_RADIUS * (90.0 - alt) / (90.0 - BANDS[0][0])
    c = CHART_SIZE / 2
    a = math.radians(az)
    return c - r * math.sin(a), c - r * math.cos(a)


@dataclass(frozen=True)
class Chart:
    night_id: str
    cells: list[Cell]
    flat: str | None
    english: bool = False
    empty: tuple[str, ...] = ()  # paths of the cells without a value
    size: int = CHART_SIZE

    @property
    def rings(self) -> list[float]:
        """Radii of the band borders, for the grid."""
        return [CHART_RADIUS * (90.0 - b[1]) / 75.0 for b in BANDS[:2]] + [CHART_RADIUS]

    @property
    def legend(self) -> list[dict[str, str]]:
        low, high = SCALE
        steps = len(RAMP)
        return [
            {"color": c, "value": f"{low + (high - low) * k / (steps - 1):.1f}"}
            for k, c in enumerate(RAMP)
        ]

    @property
    def cardinals(self) -> list[tuple[float, float, str]]:
        east = "E" if self.english else "O"
        return [
            (*chart_point(9.0, az), letter)
            for az, letter in ((0.0, "N"), (90.0, east), (180.0, "S"), (270.0, "W"))
        ]

    @property
    def darkest(self) -> Cell:
        return max(self.cells, key=lambda c: c.value)

    @property
    def brightest(self) -> Cell:
        return min(self.cells, key=lambda c: c.value)


def chart(night_id: str, values: Any, flat: str | None, english: bool = False) -> Chart | None:
    parsed = _floats(values, CELLS)
    if parsed is None:
        return None
    found = cells(parsed, chart_point, english)
    if not found:
        return None
    empty = tuple(_cell_path(i, chart_point) for i, v in enumerate(parsed) if v is None)
    return Chart(night_id, found, flat, english, empty)


RECENT_NIGHTS = 30  # the newest night map no older than this is shown


async def latest_chart(
    db: AsyncSession, device_id: str, today: dt.date, english: bool = False
) -> Chart | None:
    """The newest night map of the last ``RECENT_NIGHTS`` nights, as the pages' chart."""
    since = (today - dt.timedelta(days=RECENT_NIGHTS)).strftime("%Y%m%d")
    row = (
        await db.execute(
            select(NightStat.night_id, NightStat.brightness_map, NightStat.brightness_map_flat)
            .where(
                NightStat.device_id == device_id,
                NightStat.night_id >= since,
                NightStat.brightness_map.is_not(None),
            )
            .order_by(NightStat.night_id.desc())
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    return chart(row[0], row[1], row[2], english)


async def image_layer(
    db: AsyncSession,
    device_id: str,
    status: dict[str, Any] | None,
    today: dt.date,
    english: bool = False,
) -> dict[str, Any] | None:
    """The newest night map over the live image (the app's layer), in pixels of the lens's
    frame like the other layers; None without a map or a usable lens."""
    found = orientation(status)
    if found is None or found.lens is None:
        return None
    newest = await latest_chart(db, device_id, today, english)
    if newest is None:
        return None
    lens = found.lens

    def pixel(alt: float, az: float) -> tuple[float, float]:
        return project(alt, az, lens, found.north_deg, found.mirrored)

    values: list[float | None] = [None] * CELLS
    for c in newest.cells:
        values[c.index] = c.value
    return {
        "night_id": newest.night_id,
        "flat": newest.flat,
        "scale": list(SCALE),
        "cells": [
            {"path": c.path, "value": c.value, "color": c.color, "label": c.label}
            for c in cells(values, pixel, english)
        ],
    }


async def night_chart(
    db: AsyncSession, device_id: str, night_id: str, english: bool = False
) -> Chart | None:
    """One night's map, for its night page."""
    row = (
        await db.execute(
            select(NightStat.brightness_map, NightStat.brightness_map_flat).where(
                NightStat.device_id == device_id, NightStat.night_id == night_id
            )
        )
    ).first()
    if row is None or row[0] is None:
        return None
    return chart(night_id, row[0], row[1], english)


MIN_NIGHTS = 3  # night values per cell for a month's map


def combine(
    maps: Iterable[tuple[Any, str | None]], min_nights: int = MIN_NIGHTS
) -> tuple[list[float | None], str | None] | None:
    """Several night maps in one (a month's): per cell the median of the nights that
    have it, with at least ``min_nights``. Like a night, only the most common correction
    counts (twilight and geometry maps differ toward the horizon)."""
    parsed = [(v, flat) for raw, flat in maps if (v := _floats(raw, CELLS)) is not None]
    if not parsed:
        return None
    flat = Counter(f for _, f in parsed).most_common(1)[0][0]
    per_cell: list[list[float]] = [[] for _ in range(CELLS)]
    for values, f in parsed:
        if f != flat:
            continue
        for i, v in enumerate(values):
            if v is not None:
                per_cell[i].append(v)
    result: list[float | None] = [
        round(statistics.median(vs), 2) if len(vs) >= min_nights else None for vs in per_cell
    ]
    if all(v is None for v in result):
        return None
    return result, flat


DARK_SUN = -18.0  # a frame for the photo: astronomical night
CLEAR_FRAME = 0.2  # cloud cover of the sample next to it, at most
SAMPLE_GAP = dt.timedelta(minutes=10)  # frame to sample, at most


@dataclass(frozen=True)
class Photo:
    """A real frame of the map's night with the map's cells as colour regions over it,
    in pixels of the lens's frame (Benjamin, 2026-11-30)."""

    night_id: str
    frame: str  # Frame.name
    at: dt.datetime
    width: int
    height: int
    cells: list[Cell]  # color: region_color; the hover targets
    legend: list[dict[str, str]]
    flat: str | None
    brightest: str
    darkest: str
    heat: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    horizon: str = ""  # path of the map's lower edge (15°), clips the blurred heatmap

    @property
    def blur(self) -> float:
        return round(self.width / 90, 1)


def _pick(
    frames: Sequence[Frame], samples: Sequence[SkySample], where: tuple[float, float] | None
) -> Frame | None:
    """The darkest clear moonless moment's frame: the sample with the highest sky
    brightness value (cloud cover at most ``CLEAR_FRAME``, moon down) and the frame next
    to it; without samples (they expire) the moonless frame in the middle of the night."""
    dark = [f for f in frames if f.mode == "night" and f.sun_elevation <= DARK_SUN]
    if where is not None:
        dark = [f for f in dark if moon_altitude(f.captured_at, *where) < 0] or []
    if not dark:
        return None
    good = sorted(
        (
            s
            for s in samples
            if s.sqm_mag is not None
            and s.cloud_cover is not None
            and s.cloud_cover <= CLEAR_FRAME
            and (where is None or moon_altitude(s.at, *where) < 0)
        ),
        key=lambda s: -(s.sqm_mag or 0.0),
    )
    for s in good:
        near = min(dark, key=lambda f: abs(f.captured_at - s.at))
        if abs(near.captured_at - s.at) <= SAMPLE_GAP:
            return near
    return dark[len(dark) // 2]


async def photo(
    db: AsyncSession,
    device_id: str,
    status: dict[str, Any] | None,
    b: Chart,
    since: dt.datetime | None = None,
) -> Photo | None:
    """The chart's night as a photo with colour regions; None without a lens or a dark
    frame of that night (thumbnails expire like the samples). ``since``: only a frame that
    arrived after it, for the public page (devices/retention.py)."""
    found = orientation(status)
    if found is None or found.lens is None:
        return None
    lens = found.lens
    frames = (
        await db.scalars(
            select(Frame)
            .where(
                Frame.device_id == device_id,
                Frame.night_id == b.night_id,
                Frame.has_thumb.is_(True),
                Frame.mode == "night",
                Frame.sun_elevation <= DARK_SUN,
                *([Frame.created_at >= since] if since is not None else []),
            )
            .order_by(Frame.captured_at)
        )
    ).all()
    samples = (
        await db.scalars(
            select(SkySample).where(
                SkySample.device_id == device_id, SkySample.night_id == b.night_id
            )
        )
    ).all()

    frame = _pick(frames, samples, location(status))
    if frame is None:
        return None

    def pixel(alt: float, az: float) -> tuple[float, float]:
        return project(alt, az, lens, found.north_deg, found.mirrored)

    values: list[float | None] = [None] * CELLS
    for c in b.cells:
        values[c.index] = c.value
    painted = [
        Cell(c.index, c.path, c.value, region_color(c.value), c.label)
        for c in cells(values, pixel, b.english)
    ]
    return Photo(
        b.night_id,
        frame.name,
        frame.captured_at,
        lens.width,
        lens.height,
        painted,
        region_legend(b.english),
        b.flat,
        b.brightest.label,
        b.darkest.label,
        heat(values, pixel),
        "M"
        + "L".join(
            f"{x:.0f} {y:.0f}" for x, y in (pixel(BANDS[0][0], k * 360.0 / 72) for k in range(72))
        )
        + "Z",
    )
