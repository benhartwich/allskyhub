"""The night's deep stack: a Milky Way image from the stars held still (SPEC §5.2, roadmap
R6, after BluffSky).

The good frames of the darkest part of the night (sun at or below -18°, the moon below
the horizon, `cloud_cover` at most 0.1, not bad) are turned back to the sky of the middle
one with the plate-solved lens (SPEC §4.8): a direction of that moment is followed to
where the sky's turning put it in each frame, so the stars stay at one place while the
ground smears (it is left black). The frames are averaged twice, the second time
without the values more than 2.5 standard deviations from the first mean, so aircraft,
satellites and meteors drop out. At least 20 frames; the image is at most 2048 px wide
and stretched from the 1st to the 99.9th percentile of the sky.
"""

# OpenCV's type stubs leave many return types unknown; the numbers are checked here.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import cv2
import numpy as np
import numpy.typing as npt
from PIL import Image as PILImage

from allskyhub_protocol import FrameInfo, Mode, SkyMetrics
from allskyhub_sky.astro import moon_altitude
from allskyhub_solve.solve import Solution

log = logging.getLogger(__name__)

F = npt.NDArray[np.float64]
F32 = npt.NDArray[np.float32]
U8 = npt.NDArray[np.uint8]

MAX_SUN_DEG = -18.0
MAX_CLOUD = 0.1
MIN_FRAMES = 20
MAX_WIDTH = 2048
# A Zero 2 W has 512 MB: the stack's arrays (float32, 3 channels) take some 35 MB each at
# 2048 px; below 1 GB of memory the width is smaller (allsky's review of #576).
SMALL_MEMORY = 1024 * 1024 * 1024
SMALL_WIDTH = 1440
GRID = 4  # the lens is evaluated every GRID px, the maps are interpolated between
CLIP_SIGMA = 2.5
MIN_SIGMA = 2.0
SIDEREAL_DEG_PER_S = 360.0 / 86164.0905
LOW_PCT, HIGH_PCT = 1.0, 99.9


@dataclass(frozen=True)
class Place:
    """The orientation and where the camera stands, for `pick` and `stack`."""

    sol: Solution
    lat: float
    lon: float


def pick(frames: list[FrameInfo], sky: list[SkyMetrics], lat: float, lon: float) -> list[FrameInfo]:
    """The night's frames that go into the stack."""
    clear = {m.at: m.cloud_cover for m in sky}
    out: list[FrameInfo] = []
    for f in frames:
        if f.mode is not Mode.NIGHT or f.bad is not None or f.sun_elevation > MAX_SUN_DEG:
            continue
        cover = clear.get(f.captured_at)
        if cover is None or cover > MAX_CLOUD:
            continue
        mid = f.captured_at + timedelta(microseconds=f.exposure_us / 2)
        if moon_altitude(mid, lat, lon) >= 0.0:
            continue
        out.append(f)
    return out


def _to_hadec(alt: F, az: F, lat: float) -> tuple[F, F]:
    """Hour angle and declination (degrees) of directions (az from north over east)."""
    a, z, la = np.radians(alt), np.radians(az), math.radians(lat)
    sin_dec = np.sin(a) * math.sin(la) + np.cos(a) * math.cos(la) * np.cos(z)
    dec = np.arcsin(np.minimum(np.maximum(sin_dec, -1.0), 1.0))
    ha = np.arctan2(
        -np.sin(z) * np.cos(a), np.sin(a) * math.cos(la) - np.cos(a) * math.sin(la) * np.cos(z)
    )
    return np.degrees(ha), np.degrees(dec)


def _to_altaz(ha: F, dec: F, lat: float) -> tuple[F, F]:
    h, d, la = np.radians(ha), np.radians(dec), math.radians(lat)
    sin_alt = np.sin(d) * math.sin(la) + np.cos(d) * math.cos(la) * np.cos(h)
    alt = np.arcsin(np.minimum(np.maximum(sin_alt, -1.0), 1.0))
    az = np.arctan2(
        -np.sin(h) * np.cos(d), np.sin(d) * math.cos(la) - np.cos(d) * math.sin(la) * np.cos(h)
    )
    return np.degrees(alt), np.degrees(az) % 360.0


class _Turn:
    """Maps from the reference frame's pixels to each frame's, at working size."""

    def __init__(self, sol: Solution, lat: float, size: tuple[int, int], frame_w: int) -> None:
        w, h = size
        self.size = size
        self.sol, self.lat = sol, lat
        self.to_sol = (sol.width or frame_w) / w  # working px -> solved px
        gy, gx = np.mgrid[0 : h + GRID : GRID, 0 : w + GRID : GRID].astype(np.float64)
        self.grid = gx.shape
        alt, az = sol.unproject(gx.ravel() * self.to_sol, gy.ravel() * self.to_sol)
        self.sky = alt >= 0.0
        self.ha, self.dec = _to_hadec(alt, az % 360.0, lat)
        up = np.zeros(gx.shape, dtype=np.float32)
        up.ravel()[:] = self.sky
        self.mask = cv2.resize(up, (w, h), interpolation=cv2.INTER_LINEAR) > 0.5

    def maps(self, dt_s: float) -> tuple[F32, F32]:
        """Where each reference pixel's direction lies in a frame `dt_s` seconds later."""
        alt, az = _to_altaz(self.ha + SIDEREAL_DEG_PER_S * dt_s, self.dec, self.lat)
        x, y = self.sol.project(alt, az)
        x, y = x / self.to_sol, y / self.to_sol
        x[~self.sky | (alt < 0)] = -1.0
        y[~self.sky | (alt < 0)] = -1.0
        w, h = self.size
        mx = cv2.resize(
            x.reshape(self.grid).astype(np.float32), (w, h), interpolation=cv2.INTER_LINEAR
        )
        my = cv2.resize(
            y.reshape(self.grid).astype(np.float32), (w, h), interpolation=cv2.INTER_LINEAR
        )
        return np.asarray(mx, dtype=np.float32), np.asarray(my, dtype=np.float32)


def _load(path: Path, size: tuple[int, int]) -> F32 | None:
    try:
        with PILImage.open(path) as im:
            rgb = im.convert("RGB")
            if rgb.size != size:
                rgb = rgb.resize(size, PILImage.Resampling.BILINEAR)
            return np.asarray(rgb, dtype=np.float32)
    except OSError:
        log.warning("deep stack: cannot read %s, skipped", path)
        return None


def _warped(
    frames: list[tuple[datetime, Path]],
    load: Callable[[Path, tuple[int, int]], F32 | None],
    turn: _Turn,
    ref: datetime,
) -> Iterator[tuple[F32, F32]]:
    """Each readable frame turned to the reference sky, and where it has data (h, w, 1)."""
    w, h = turn.size
    for at, path in frames:
        img = load(path, turn.size)
        if img is None:
            continue
        mx, my = turn.maps((at - ref).total_seconds())
        moved = cv2.remap(img, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT,
                          borderValue=0)  # fmt: skip
        valid = ((mx >= 0) & (my >= 0) & (mx <= w - 1) & (my <= h - 1)).astype(np.float32)
        yield np.asarray(moved, dtype=np.float32), valid[..., None]


def stack(
    frames: list[FrameInfo],
    folder: Path,
    place: Place,
    load: Callable[[Path, tuple[int, int]], F32 | None] = _load,
    memory_total: int | None = None,
) -> U8 | None:
    """The stretched deep stack, None with fewer than MIN_FRAMES readable frames. Two
    passes over the files: keeping the turned frames would take hundreds of MB."""
    if len(frames) < MIN_FRAMES:
        return None
    try:
        with PILImage.open(folder / frames[0].name) as im:
            fw, fh = im.size
    except OSError:
        return None
    width = SMALL_WIDTH if memory_total is not None and memory_total < SMALL_MEMORY else MAX_WIDTH
    scale = min(1.0, width / fw)
    size = (round(fw * scale), round(fh * scale))
    ref = frames[len(frames) // 2].captured_at
    turn = _Turn(place.sol, place.lat, size, fw)
    w, h = size
    files = [(f.captured_at, folder / f.name) for f in frames]
    total = np.zeros((h, w, 3), np.float32)
    squares = np.zeros((h, w, 3), np.float32)
    count = np.zeros((h, w, 1), np.float32)
    used = 0
    for moved, valid in _warped(files, load, turn, ref):
        total += moved * valid
        squares += moved * moved * valid
        count += valid
        used += 1
    if used < MIN_FRAMES:
        return None
    # Mean and spread in place of the sums: no further full-size arrays.
    n = np.maximum(count, 1.0)
    del count
    mean = total
    mean /= n
    sigma = squares
    sigma /= n
    sigma -= mean * mean
    np.maximum(sigma, 0.0, out=sigma)
    np.sqrt(sigma, out=sigma)
    np.maximum(sigma, MIN_SIGMA, out=sigma)
    del n
    # Pass 2: without what lies far from the mean (aircraft, satellites, meteors).
    total = np.zeros((h, w, 3), np.float32)
    kept = np.zeros((h, w, 3), np.float32)
    for moved, valid in _warped(files, load, turn, ref):
        keep = valid * (np.abs(moved - mean) <= CLIP_SIGMA * sigma).astype(np.float32)
        total += moved * keep
        kept += keep
    result = np.where(kept > 0, total / np.maximum(kept, 1.0), mean)
    result[~turn.mask] = 0.0
    return _stretch(result, turn.mask)


def _stretch(image: F32, sky: npt.NDArray[np.bool_]) -> U8:
    """From the 1st to the 99.9th percentile of the sky, per channel."""
    out = np.zeros(image.shape, dtype=np.uint8)
    if not sky.any():
        return out
    for c in range(3):
        values = image[..., c][sky]
        lo, hi = np.percentile(values, [LOW_PCT, HIGH_PCT])
        span = max(float(hi - lo), 1e-3)
        scaled = (image[..., c] - float(lo)) / span * 255.0
        out[..., c] = np.minimum(np.maximum(scaled, 0.0), 255.0).astype(np.uint8)
    out[~sky] = 0
    return out
