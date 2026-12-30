"""The night's deep stack: a Milky Way image from the stars held still (SPEC §5.2, roadmap
R6, after BluffSky).

The good frames of the darkest part of the night (sun at or below -18°, the moon below
the horizon, `cloud_cover` at most 0.1, not bad) are turned back to the sky of the middle
one with the plate-solved lens (SPEC §4.8): a direction of that moment is followed to
where the sky's turning put it in each frame, so the stars stay at one place while the
ground smears (it is left black). The frames are averaged twice, the second time
without the values more than 2.5 standard deviations from the first mean, so aircraft,
satellites and meteors drop out. At least 20 frames; the image is at most 2048 px wide
and stretched from just below the sky's background to its 99.9th percentile.

What stands still in the camera is not sky (Benjamin, 2026-12-13: the first real stack
showed hard edges, smeared trees and a blotchy background): only pixels at least 15°
above the horizon and inside the sky mask count, in the reference and in every frame.
When the frames span three hours or more (the sky turns 45°), the camera's own
background (per pixel the median
of up to 60 frames of the night: sky glow, light domes, vignetting, trees) is taken off
each frame before it is turned, in that frame's own brightness, so the frames agree
where their edges cross. The median keeps what stood at a pixel in over half of the
frames: with a shorter span the Milky Way's band (20° to 30° wide) would be in it and
be taken off, so then nothing is taken off. Near the celestial pole the sky hardly
moves at any span, so there some of the stars and of the band are in the median and
come out fainter; that is expected. A place fewer than half of the frames cover is
left black.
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
BLACK_SPREADS = 0.5  # black lies this many spreads below the sky's median
MIN_SPAN_SPREADS = 25.0  # and white at least this many above black
GAMMA = 0.55  # lifts the faint stars and the Milky Way
MIN_ALT_DEG = 15.0  # below it: haze, light domes, trees and roofs
BACKGROUND_MIN_SPAN_S = 3 * 3600.0  # the sky turns 45°; shorter, the Milky Way would go too
BACKGROUND_SCALE = 4  # the background is worked out at 1/4 size
BACKGROUND_FRAMES = 60  # 27 MB at 2048 px
BACKGROUND_MIN_FRAMES = 10
SAMPLE = 8  # every 8th pixel is enough for a frame's brightness
MIN_COVER = 0.5  # of the frames
MASK_KEEP = 0.99  # of a turned mask: one pixel off the masked area


@dataclass(frozen=True)
class Place:
    """The orientation and where the camera stands, for `pick` and `stack`."""

    sol: Solution
    lat: float
    lon: float
    # The sky mask (SPEC §4.7) for a frame of (height, width), None while there is none.
    mask: Callable[[int, int], npt.NDArray[np.bool_] | None] | None = None


def pick(frames: list[FrameInfo], sky: list[SkyMetrics], lat: float, lon: float) -> list[FrameInfo]:
    """The night's frames that go into the stack."""
    clear = {m.at for m in sky if m.cloud_cover is not None and m.cloud_cover <= MAX_CLOUD}
    return dark([f for f in frames if f.captured_at in clear], lat, lon)


def dark(frames: list[FrameInfo], lat: float, lon: float) -> list[FrameInfo]:
    """The night's good frames without sun and moon, whatever the clouds."""
    out: list[FrameInfo] = []
    for f in frames:
        if f.mode is not Mode.NIGHT or f.bad is not None or f.sun_elevation > MAX_SUN_DEG:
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

    def __init__(
        self,
        sol: Solution,
        lat: float,
        size: tuple[int, int],
        frame_w: int,
        sky_mask: npt.NDArray[np.bool_] | None = None,
    ) -> None:
        w, h = size
        self.size = size
        self.sol, self.lat = sol, lat
        self.to_sol = (sol.width or frame_w) / w  # working px -> solved px
        gy, gx = np.mgrid[0 : h + GRID : GRID, 0 : w + GRID : GRID].astype(np.float64)
        self.grid = gx.shape
        alt, az = sol.unproject(gx.ravel() * self.to_sol, gy.ravel() * self.to_sol)
        self.sky = alt >= MIN_ALT_DEG
        self.ha, self.dec = _to_hadec(alt, az % 360.0, lat)
        up = np.zeros(gx.shape, dtype=np.float32)
        up.ravel()[:] = self.sky
        self.mask = cv2.resize(up, (w, h), interpolation=cv2.INTER_LINEAR) > 0.5
        # Where a frame shows sky: the mask as 0/1, turned with each frame.
        self.usable: F32 | None = None
        if sky_mask is not None:
            self.usable = np.asarray(sky_mask, dtype=np.float32)
            self.mask &= sky_mask

    def maps(self, dt_s: float) -> tuple[F32, F32]:
        """Where each reference pixel's direction lies in a frame `dt_s` seconds later."""
        alt, az = _to_altaz(self.ha + SIDEREAL_DEG_PER_S * dt_s, self.dec, self.lat)
        x, y = self.sol.project(alt, az)
        x, y = x / self.to_sol, y / self.to_sol
        x[~self.sky | (alt < MIN_ALT_DEG)] = -1.0
        y[~self.sky | (alt < MIN_ALT_DEG)] = -1.0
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
    background: F32 | None = None,
) -> Iterator[tuple[F32, F32]]:
    """Each readable frame turned to the reference sky, and where it has data (h, w, 1)."""
    w, h = turn.size
    for at, path in frames:
        img = load(path, turn.size)
        if img is None:
            continue
        if background is not None:
            # The sky's brightness drifts over the night: the background in this frame's
            # strength, per channel, so no frame keeps a rest of it.
            for c in range(3):
                level = float(np.median(background[::SAMPLE, ::SAMPLE, c]))
                here = float(np.median(img[::SAMPLE, ::SAMPLE, c]))
                gain = here / level if level > 1.0 else 1.0
                img[..., c] -= background[..., c] * min(max(gain, 0.5), 2.0)
        mx, my = turn.maps((at - ref).total_seconds())
        moved = cv2.remap(img, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT,
                          borderValue=0)  # fmt: skip
        valid = ((mx >= 0) & (my >= 0) & (mx <= w - 1) & (my <= h - 1)).astype(np.float32)
        if turn.usable is not None:
            there = cv2.remap(turn.usable, mx, my, cv2.INTER_LINEAR,
                              borderMode=cv2.BORDER_CONSTANT, borderValue=0)  # fmt: skip
            valid *= (np.asarray(there) >= MASK_KEEP).astype(np.float32)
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
    w, h = size
    sky_mask = place.mask(h, w) if place.mask is not None else None
    turn = _Turn(place.sol, place.lat, size, fw, sky_mask)
    files = [(f.captured_at, folder / f.name) for f in frames]
    span = (frames[-1].captured_at - frames[0].captured_at).total_seconds()
    background = _background(files, load, size) if span >= BACKGROUND_MIN_SPAN_S else None
    total = np.zeros((h, w, 3), np.float32)
    squares = np.zeros((h, w, 3), np.float32)
    count = np.zeros((h, w, 1), np.float32)
    used = 0
    for moved, valid in _warped(files, load, turn, ref, background):
        total += moved * valid
        squares += moved * moved * valid
        count += valid
        used += 1
    if used < MIN_FRAMES:
        return None
    # Mean and spread in place of the sums: no further full-size arrays.
    n = np.maximum(count, 1.0)
    covered = turn.mask & (count[..., 0] >= MIN_COVER * used)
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
    for moved, valid in _warped(files, load, turn, ref, background):
        keep = valid * (np.abs(moved - mean) <= CLIP_SIGMA * sigma).astype(np.float32)
        total += moved * keep
        kept += keep
    result = np.where(kept > 0, total / np.maximum(kept, 1.0), mean)
    result[~covered] = 0.0
    out, levels = _stretch(result, covered)
    log_line(used, frames[0].captured_at, frames[-1].captured_at, "JPEGs",
             background is not None, levels)  # fmt: skip
    return out


def log_line(
    used: int,
    first: datetime,
    last: datetime,
    source: str,
    background: bool,
    levels: list[tuple[float, float]],
    note: str = "",
) -> None:
    """SPEC §5.2: one line for every deep stack, from linear frames or from JPEGs."""
    log.info(
        "deep stack: %d frames, %s to %s UTC, from %s, background %s, black %s, white %s%s",
        used,
        first.strftime("%Y-%m-%d %H:%M"),
        last.strftime("%H:%M"),
        source,
        "taken off" if background else "not taken off",
        "/".join(f"{lo:.4g}" for lo, _ in levels),
        "/".join(f"{hi:.4g}" for _, hi in levels),
        note,
    )


def _background(
    files: list[tuple[datetime, Path]],
    load: Callable[[Path, tuple[int, int]], F32 | None],
    size: tuple[int, int],
) -> F32 | None:
    """What stands still in the camera, at full size: per pixel the median of up to
    BACKGROUND_FRAMES frames spread over the night. A star crosses a pixel in a few
    frames only, so it is not in the median; sky glow, light domes, vignetting, trees
    and roofs are."""
    w, h = size
    small = (max(w // BACKGROUND_SCALE, 1), max(h // BACKGROUND_SCALE, 1))
    step = max(math.ceil(len(files) / BACKGROUND_FRAMES), 1)
    samples: list[U8] = []
    for _, path in files[::step]:
        img = load(path, size)
        if img is not None:
            tiny = cv2.resize(img, small, interpolation=cv2.INTER_AREA)
            samples.append(np.asarray(np.rint(tiny), dtype=np.uint8))
    if len(samples) < BACKGROUND_MIN_FRAMES:
        return None
    cube = np.empty((len(samples), small[1], small[0], 3), dtype=np.uint8)
    for i, sample in enumerate(samples):
        cube[i] = sample
    median = np.asarray(np.median(cube, axis=0), dtype=np.float32)
    smooth = cv2.GaussianBlur(median, (0, 0), 1.0)
    return np.asarray(cv2.resize(smooth, size, interpolation=cv2.INTER_LINEAR), np.float32)


def _stretch(image: F32, sky: npt.NDArray[np.bool_]) -> tuple[U8, list[tuple[float, float]]]:
    """Per channel from just below the sky's background (its median less half its
    spread, at least the 1st percentile) to the 99.9th percentile, with a gamma that lifts
    the faint: the background ends dark and neutral, and what is left of an uneven sky
    is not stretched into view. Also the black and white value of each channel."""
    out = np.zeros(image.shape, dtype=np.uint8)
    levels: list[tuple[float, float]] = []
    if not sky.any():
        return out, levels
    for c in range(3):
        values = image[..., c][sky]
        low, mid, hi = (float(v) for v in np.percentile(values, [LOW_PCT, 50.0, HIGH_PCT]))
        spread = 1.4826 * float(np.median(np.abs(values - mid)))
        lo = max(low, mid - BLACK_SPREADS * spread)
        span = max(hi - lo, MIN_SPAN_SPREADS * spread, 1e-3)
        levels.append((lo, lo + span))
        scaled = np.minimum(np.maximum((image[..., c] - lo) / span, 0.0), 1.0)
        out[..., c] = (np.power(scaled, GAMMA) * 255.0).astype(np.uint8)
    out[~sky] = 0
    return out, levels
