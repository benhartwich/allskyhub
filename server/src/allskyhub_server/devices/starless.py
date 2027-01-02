"""A night frame without its stars (SPEC §6.11): "Ohne Sterne" in the picture viewer.

Every pixel but those of the small, round points of light stays as it is. A point's place
is filled from its surroundings, with the grain of the photo next to it, so that no smooth
dot is left. Trails of aircraft and satellites, branches and clouds are not points and
stay. The moon can be as small and round as a planet (short exposures, §4.13, or thin
clouds), so its place is worked out and left alone. Nothing is stored: the picture is
worked out when somebody asks for it.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import io
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
import numpy.typing as npt
from PIL import Image as PILImage

from allskyhub_server.devices.late_fireballs import moon_place
from allskyhub_solve.solve import Solution

F32 = npt.NDArray[np.float32]
U8 = npt.NDArray[np.uint8]
Mask = npt.NDArray[np.bool_]

BASE_WIDTH = 3840  # the sizes below are pixels at this width
MAX_PIXELS = 26_000_000
SIGMA = 4.5  # above the noise around: a point of light
MAX_POINT = 60.0  # longer is no star
MAX_LONG = 3.2  # times its width (and 3 px): a trail
# A star's light reaches further the brighter it is: (levels above the sky, cut-out).
REACH = ((0.0, 7.0), (25.0, 15.0), (70.0, 31.0))
LARGE_AREA, LARGE_REACH = 350.0, 75.0  # the brightest planets and stars with their halo
FILL = (40.0, 16.0, 7.0, 3.5)  # wide to narrow: the narrowest that knows enough counts
GRAIN_FROM = (
    (0, 37), (37, 0), (0, -41), (-41, 0), (59, 59), (-61, 61), (83, -31), (-97, -83),
)  # fmt: skip
# Around a large bright light (the moon, a lamp) nothing is taken out.
GLARE, GLARE_AREA, GLARE_REACH = 235.0, 1500.0, 150.0
MOON_DEG = 7.0  # around its place, for an orientation that is a little off
MOON_ALT = -2.0
QUALITY = 90
WAITING = 4  # requests at a time, of which one is worked on


@dataclass(frozen=True)
class Moon:
    """Where the moon may be in the frame, in shares of its width; without a place
    somewhere in it."""

    place: tuple[float, float, float] | None = None  # x, y, radius


def moon_at(
    at: dt.datetime, where: tuple[float, float] | None, sol: Solution | None
) -> Moon | None:
    """None when the moon was down."""
    if where is None:
        return Moon()
    alt, az, _ = moon_place(at, *where)
    if alt < MOON_ALT:
        return None
    if sol is None or not sol.width:
        return Moon()
    x, y = sol.project(np.array([alt]), np.array([az]))
    radius = abs(sol.a1) / 90.0 * MOON_DEG
    return Moon((float(x[0]) / sol.width, float(y[0]) / sol.width, radius / sol.width))


class Busy(Exception):
    """Too many are waiting already."""


def _blur(img: F32, sigma: float) -> F32:
    """A Gaussian; a wide one worked out at a reduced size."""
    f = max(1, int(sigma // 4))
    h, w = img.shape[:2]
    if f == 1 or min(h, w) < 8 * f:
        return np.asarray(cv2.GaussianBlur(img, (0, 0), max(sigma, 0.3)), np.float32)
    small = cv2.resize(img, (w // f, h // f), interpolation=cv2.INTER_AREA)
    small = cv2.GaussianBlur(small, (0, 0), sigma / f)
    return np.asarray(cv2.resize(small, (w, h), interpolation=cv2.INTER_LINEAR), np.float32)


def _wider(mask: Mask, px: float) -> Mask:
    n = max(3, round(px) | 1)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (n, n))
    return np.asarray(cv2.dilate(mask.astype(np.uint8), kernel), np.uint8) > 0


def _left_alone(grey: F32, moon: Moon | None) -> Mask:
    """The moon and large bright lights with what is around them."""
    h, w = grey.shape
    k = w / BASE_WIDTH
    bright = (grey > GLARE).astype(np.uint8)
    _, label_map, stats, _ = cv2.connectedComponentsWithStats(bright, connectivity=8)
    large = np.asarray(stats[:, cv2.CC_STAT_AREA], np.float64) > GLARE_AREA * k * k
    large[0] = False
    out = np.zeros((h, w), np.uint8)
    if large.any():
        glare = np.asarray(large[np.asarray(label_map, np.int32)], np.uint8)
        far = cv2.distanceTransform(1 - glare, cv2.DIST_L2, 5)
        out[np.asarray(far, np.float32) < GLARE_REACH * k] = 1
    if moon is not None and moon.place is not None:
        x, y, radius = (round(v * w) for v in moon.place)
        cv2.circle(out, (x, y), radius, 1, -1)
    return np.asarray(out > 0, np.bool_)


def points(image: U8, moon: Moon | None = None) -> Mask:
    """Where stars are, with the light around them."""
    h, w = image.shape[:2]
    k = w / BASE_WIDTH
    grey = np.asarray(image.mean(axis=2, dtype=np.float32), np.float32)
    small = cv2.resize(grey, (max(w // 4, 1), max(h // 4, 1)), interpolation=cv2.INTER_AREA)
    small = cv2.medianBlur(cv2.medianBlur(small, 5), 5)
    around = np.asarray(cv2.resize(small, (w, h), interpolation=cv2.INTER_CUBIC), np.float32)
    above = _blur(np.asarray(grey - around, np.float32), 1.2 * k)
    # The noise and the texture around, from the dark side only: stars do not count into
    # it, branches against the sky do.
    dark = np.minimum(above, 0.0)
    noise = np.sqrt(2.0 * _blur(np.asarray(dark * dark, np.float32), 25 * k)) + 0.35
    found = (above > SIGMA * noise).astype(np.uint8)
    count, label_map, stats, _ = cv2.connectedComponentsWithStats(found, connectivity=8)
    labels = np.asarray(label_map, np.int32)
    wide = np.asarray(stats[:, cv2.CC_STAT_WIDTH], np.float64)
    high = np.asarray(stats[:, cv2.CC_STAT_HEIGHT], np.float64)
    area = np.asarray(stats[:, cv2.CC_STAT_AREA], np.float64)
    long, short = np.maximum(wide, high), np.minimum(wide, high)
    # A slanting trail's box is square, but it fills little of it.
    star = (long < MAX_POINT * k) & (long < MAX_LONG * short + 3) & (area > 0.3 * wide * high)
    if moon is not None and moon.place is None:
        star &= area <= LARGE_AREA * k * k  # a large point could be the moon
    star[0] = False  # the background
    alone = _left_alone(grey, moon)
    star[labels[alone]] = False
    if count < 2 or not star.any():
        return np.zeros((h, w), np.bool_)
    core: Mask = np.asarray(star[labels], np.bool_)
    out = np.zeros((h, w), np.bool_)
    for level, px in REACH:
        out |= _wider(np.asarray(core & (above > level), np.bool_), px * k)
    large = np.asarray((star & (area > LARGE_AREA * k * k))[labels], np.bool_)
    return np.asarray((out | _wider(large, LARGE_REACH * k)) & ~alone, np.bool_)


def _from(size: int, by: int) -> tuple[slice, slice]:
    """(to, from) along one side, for a copy moved by `by` pixels."""
    if by >= 0:
        return slice(by, size), slice(0, max(size - by, 0))
    return slice(0, max(size + by, 0)), slice(-by, size)


def without(image: U8, moon: Moon | None = None) -> U8:
    """The picture without its stars."""
    gone = points(image, moon)
    if not gone.any():
        return image
    h, w = gone.shape
    k = w / BASE_WIDTH
    free = (~gone).astype(np.float32)
    soft = np.maximum(_blur(gone.astype(np.float32), 1.2 * k), gone.astype(np.float32))
    shares = [(_blur(free, sigma * k), sigma * k) for sigma in FILL]
    out = image.copy()
    # One colour at a time: the whole picture as floats takes a gigabyte.
    for c in range(3):
        own = image[..., c].astype(np.float32)
        known = own * free
        fill = np.zeros((h, w), np.float32)
        for i, (share, sigma) in enumerate(shares):
            level = _blur(known, sigma) / np.maximum(share, 1e-3)
            if i == 0:
                fill = np.asarray(level, np.float32)
                continue
            sure = np.minimum(np.maximum((share - 0.1) / 0.3, 0.0), 1.0)
            fill += (level - fill) * sure
        fine = (own - fill) * free
        grain = np.zeros((h, w), np.float32)
        todo = gone.copy()
        for dy, dx in GRAIN_FROM:
            to_y, from_y = _from(h, dy)
            to_x, from_x = _from(w, dx)
            use = todo[to_y, to_x] & ~gone[from_y, from_x]
            grain[to_y, to_x][use] = fine[from_y, from_x][use]
            todo[to_y, to_x] &= ~use
        shown = own + (fill + grain - own) * soft
        out[..., c] = np.minimum(np.maximum(np.rint(shown), 0.0), 255.0).astype(np.uint8)
    return out


def jpeg(path: Path, moon: Moon | None) -> bytes:
    """The stored frame as a JPEG without stars; ValueError when it cannot be read."""
    try:
        with PILImage.open(path) as im:
            if im.width * im.height > MAX_PIXELS:
                raise ValueError("picture too large")
            image = np.asarray(im.convert("RGB"), np.uint8)
    except (OSError, SyntaxError) as e:
        raise ValueError("not a picture") from e
    out = io.BytesIO()
    PILImage.fromarray(without(image, moon)).save(out, format="JPEG", quality=QUALITY)
    return out.getvalue()


class Starless:
    """One picture at a time: each takes seconds of a processor."""

    def __init__(self) -> None:
        self._gate = asyncio.Lock()
        self._asked = 0

    async def jpeg(self, path: Path, moon: Moon | None) -> bytes:
        if self._asked >= WAITING:
            raise Busy
        self._asked += 1
        try:
            async with self._gate:
                return await asyncio.to_thread(jpeg, path, moon)
        finally:
            self._asked -= 1
