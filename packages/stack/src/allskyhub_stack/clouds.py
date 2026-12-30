"""The hub's deep stack from linear frames of a night with clouds (SPEC §5.2 "On the hub").

`linear.stack`, which a camera without a hub uses, counts every chosen frame alike
everywhere. A night's clouds drift along the edge of the sky, trees and drops on the dome
stand still: turned with the sky they become veils, streaks and rings. Here

- the frames are chosen by the stars they show themselves;
- a frame counts less where it is brighter than that place is when clear (`_weights`);
- what is still and finely structured (branches, roofs) is masked (`_still_things`);
- each frame's background is measured after the stack so far was taken off it, a little
  finer in every pass, so the Milky Way's glow stays in the stack;
- drops and reflections are the median over the frames of what is left, taken off as well;
- `develop` takes off the sky's last gradient, fitted away from the Milky Way, and sets the
  colours so that the stars are white on average.

The frames are read once a pass and never kept: about 1.5 GB of memory whatever their number,
a minute for 60 frames.
"""

# OpenCV's type stubs leave many return types unknown; the numbers are checked here.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
# pyright: reportPrivateUsage=false

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import TypeVar

import cv2
import numpy as np
import numpy.typing as npt

from allskyhub_protocol import FrameInfo
from allskyhub_solve.solve import sidereal_deg
from allskyhub_stack import deepstack as ds
from allskyhub_stack import linear as ls

log = logging.getLogger(__name__)

F32 = npt.NDArray[np.float32]
U8 = npt.NDArray[np.uint8]
Mask = npt.NDArray[np.bool_]
T = TypeVar("T")
R = TypeVar("R")

WORKERS = 4
BASE_WIDTH = 1920  # the sizes below are pixels at this width, and grow or shrink with it
MAX_FRAMES = 300  # spread evenly over the night's good ones: some minutes, not an hour

STAR_SIGMA = 8.0
MIN_STARS = 10
STARS_NEAR, NEAR_S = 0.65, 5400.0  # of the 90th percentile within ± 1.5 hours ...
STARS_NIGHT = 0.4  # ... and of the night's 95th

CELL = 16
CELL_MIN_SKY = 0.3
PASSES = (10.0, 6.0, 4.0, 3.0, 3.0)  # the background's smoothing in cells, pass by pass
KNOWN_SKY_PASSES = 3  # so long the background is measured only where the stack has sky

CLEAR_PCT = 15.0  # over the frames: how bright a place is when clear
CLOUD_FROM, CLOUD_SOFT = 0.12, 0.12  # brighter than clear by this share: a cloud
PATCH_SOFT = 0.05  # and so is structure between neighbouring cells

STILL_FRAMES = 40
STILL_OPEN = 9
STILL_FINE, STILL_WIDE = 4.0, 7.0
STILL_FROM = 0.024
STILL_MIN_AREA = 1500

REST_FRAMES = 60
REST_FROM_PASS = 2
REST_WIDE = 25.0
POLE_DEC = 86.5  # beyond it stars hardly move: they would count as still

CLIP_SIGMA = 2.7
MIN_WEIGHT = 0.3  # of the 95th percentile: less, and a place has no sky

BAND_DEG = 17.0  # galactic latitude: the Milky Way
GRAD_CELL = 20
GRAD_SIGMA = 45.0
SKY_AT = 0.11
SOFT = 0.05
TINT_SIGMA, TINT_OFF = 30.0, 0.75  # wide colour casts are damped to a quarter


def _blur(img: F32, sigma: float) -> F32:
    return np.asarray(cv2.GaussianBlur(img, (0, 0), max(sigma, 0.3)), np.float32)


def _odd(px: float, least: int = 3) -> int:
    return max(least, round(px) | 1)


def _ellipse(px: float) -> U8:
    n = _odd(px)
    return np.asarray(cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (n, n)), np.uint8)


def _resize(img: F32, size: tuple[int, int], how: int = cv2.INTER_LINEAR) -> F32:
    return np.asarray(cv2.resize(img, size, interpolation=how), np.float32)


def _shrink_mask(mask: Mask, px: float) -> Mask:
    """The mask without its outer `px` pixels; the picture's own border does not count."""
    n = _odd(2 * px)
    inner: Mask = np.asarray(cv2.erode(mask.astype(np.uint8), np.ones((n, n), np.uint8))) > 0
    return inner


def _spread(count: int, most: int) -> list[int]:
    """At most `most` of `count` indices, evenly spread."""
    if count <= most:
        return list(range(count))
    return [round(i * (count - 1) / (most - 1)) for i in range(most)]


def _mad(values: F32) -> float:
    return 1.4826 * float(np.median(np.abs(values - np.median(values))))


def stars(green: F32, sky: Mask) -> int:
    """How many stars a frame shows inside `sky`: spots STAR_SIGMA above their surroundings."""
    near = np.asarray(cv2.medianBlur(green, 5), np.float32)
    fine = green - _blur(near, 3.0)
    noise = _mad(fine[::2, ::2][sky[::2, ::2]])
    spots = ((fine > STAR_SIGMA * max(noise, 1e-3)) & sky).astype(np.uint8)
    return int(cv2.connectedComponents(spots)[0]) - 1


def choose(counts: list[int], at_s: list[float]) -> list[int]:
    """The frames with a clear sky, by their stars: against those around them (another part
    of the sky has other stars) and against the night's best (a cloudy hour has no good
    frame at all)."""
    n = np.array(counts, dtype=np.float64)
    at = np.array(at_s, dtype=np.float64)
    if not len(n):
        return []
    night = float(np.percentile(n, 95.0))
    good: list[int] = []
    for i, count in enumerate(counts):
        near = float(np.percentile(n[np.abs(at - at[i]) <= NEAR_S], 90.0))
        if count >= max(STARS_NEAR * near, STARS_NIGHT * night, MIN_STARS):
            good.append(i)
    return good


class _Cells:
    """The median of the sky in square cells, and a smooth surface through them."""

    def __init__(self, size: tuple[int, int], cell: int) -> None:
        self.w, self.h = size
        self.cell = cell
        self.ch, self.cw = math.ceil(self.h / cell), math.ceil(self.w / cell)

    def median(self, img: F32, sky: Mask) -> tuple[F32, F32]:
        """Per cell the median of the channels, and 1 where enough of the cell is sky."""
        c = self.cell
        padded = np.full((self.ch * c, self.cw * c, 3), np.nan, dtype=np.float32)
        padded[: self.h, : self.w] = np.where(sky[..., None], img, np.nan)
        # Every second pixel is enough for a median.
        cells = padded.reshape(self.ch, c, self.cw, c, 3)[:, ::2, :, ::2]
        flat = cells.transpose(0, 2, 1, 3, 4).reshape(self.ch, self.cw, -1, 3)
        enough = np.isfinite(flat[..., 0]).mean(axis=2) >= CELL_MIN_SKY
        out = np.zeros((self.ch, self.cw, 3), dtype=np.float32)
        if enough.any():
            out[enough] = np.nanmedian(flat[enough], axis=1)
        return out, enough.astype(np.float32)

    def full(self, coarse: F32, how: int = cv2.INTER_CUBIC) -> F32:
        big = _resize(coarse, (self.cw * self.cell, self.ch * self.cell), how)
        return big[: self.h, : self.w]

    def surface(self, values: F32, there: F32, sigma: float) -> F32:
        """Cells without sky take their neighbours' value."""
        top, bottom = _blur(values * there[..., None], sigma), _blur(there, sigma)
        return self.full(np.asarray(top / np.maximum(bottom, 1e-4)[..., None], np.float32))


def _weights(levels: F32, there: F32) -> F32:
    """Per frame and cell, how much it counts. A cloud over a town is brighter than the
    clear sky at the same place of the camera, and patchy; a bright place is noisier."""
    grey = levels.mean(axis=3)
    known = there > 0
    if not known.any():
        return np.zeros(grey.shape, np.float32)
    usual = float(np.median(grey[:, known]))
    clear = np.maximum(np.percentile(grey, CLEAR_PCT, axis=0), max(0.3 * usual, 1e-3))
    rel = (grey / clear).astype(np.float32)
    centre = float(np.median(clear[known]))
    out = np.empty(grey.shape, np.float32)
    for i in range(len(rel)):
        cloud = np.maximum(rel[i] - 1.0 - CLOUD_FROM, 0.0) / CLOUD_SOFT
        around = _blur(rel[i] * there, 3.0) / np.maximum(_blur(there, 3.0), 1e-4)
        patch = np.abs(rel[i] - around) / PATCH_SOFT
        noise = np.maximum(rel[i] * clear / centre, 0.3)
        weight = known / ((1.0 + cloud**2) * (1.0 + patch**2) * noise)
        out[i] = _blur(np.asarray(weight, np.float32), 1.5)
    return out


def _still_things(samples: list[F32], k: float) -> Mask:
    """Branches, masts and roofs, at half size: fine structure in the median of the frames.
    Opened first, so a star near the pole, which hardly moves, is none."""
    cube = np.empty((len(samples), *samples[0].shape), np.float32)
    for i, sample in enumerate(samples):
        cube[i] = sample
    median = np.asarray(np.median(cube, axis=0), np.float32)
    opened = np.asarray(
        cv2.morphologyEx(median, cv2.MORPH_OPEN, _ellipse(STILL_OPEN * k)), np.float32
    )
    around = _blur(opened, STILL_FINE * k)
    texture = np.abs(opened - around) / np.maximum(around, 0.05)
    solid = _blur(np.asarray(texture, np.float32), STILL_WIDE * k) > STILL_FROM
    count, labels, stats, _ = cv2.connectedComponentsWithStats(solid.astype(np.uint8))
    out = np.zeros(solid.shape, np.uint8)
    for i in range(1, count):
        if int(stats[i, cv2.CC_STAT_AREA]) >= STILL_MIN_AREA * k * k:
            out[np.asarray(labels) == i] = 1
    return np.asarray(cv2.dilate(out, _ellipse(9 * k))) > 0


def _maps(turn: ds._Turn, dt_s: float) -> tuple[F32, F32]:
    """`_Turn.maps` without the seam where the sky ends: between a grid point with sky and
    one without (-1) the maps are interpolated and point to a wrong place."""
    mx, my = turn.maps(dt_s)
    n = 2 * ds.GRID + 1
    lowest = cv2.erode(np.minimum(mx, my), np.ones((n, n), np.uint8))
    outside = np.asarray(lowest) < 0.0
    mx[outside] = my[outside] = -1e4
    return mx, my


def _galactic_latitude(turn: ds._Turn, lst_deg: float) -> F32:
    """Of every pixel of the reference sky, in degrees."""
    ra, dec = np.radians(lst_deg - turn.ha), np.radians(turn.dec)
    pole_ra, pole_dec = math.radians(192.859), math.radians(27.128)
    sin_b = np.sin(dec) * math.sin(pole_dec) + np.cos(dec) * math.cos(pole_dec) * np.cos(
        ra - pole_ra
    )
    b = np.degrees(np.arcsin(np.minimum(np.maximum(sin_b, -1.0), 1.0)))
    return _resize(b.reshape(turn.grid).astype(np.float32), turn.size)


@dataclass
class _Sums:
    total: F32
    squares: F32
    weight: F32  # per channel: a value may be clipped in one only
    cover: F32  # (h, w): with nothing clipped

    @classmethod
    def zero(cls, h: int, w: int) -> _Sums:
        return cls(
            np.zeros((h, w, 3), np.float32),
            np.zeros((h, w, 3), np.float32),
            np.zeros((h, w, 3), np.float32),
            np.zeros((h, w), np.float32),
        )


def stack(
    frames: list[FrameInfo], read: ls.Read, place: ds.Place, circle_frac: float = 0.48
) -> ls.LinearStack | None:
    """The deep stack of a night's dark, moonless frames (with clouds or not), None when
    fewer than `deepstack.MIN_FRAMES` of them show a clear sky."""
    with ThreadPoolExecutor(WORKERS, thread_name_prefix="deepstack") as pool:
        return _stack(frames, read, place, circle_frac, pool)


def _each(pool: ThreadPoolExecutor, work: Callable[[T], R], items: list[T]) -> Iterator[R]:
    """In order, with only a few results in memory at a time."""
    for i in range(0, len(items), WORKERS):
        yield from pool.map(work, items[i : i + WORKERS])


def _stack(
    frames: list[FrameInfo],
    read: ls.Read,
    place: ds.Place,
    circle_frac: float,
    pool: ThreadPoolExecutor,
) -> ls.LinearStack | None:
    gains = ls._wb(frames)
    frames = [f for f in frames if f.name in gains]
    if len(frames) < ds.MIN_FRAMES:
        return None
    first = next((raw for raw in (read(f) for f in frames) if raw is not None), None)
    if first is None:
        return None
    fh, fw = first.shape[:2]
    scale = min(1.0, ds.MAX_WIDTH / fw)
    size = w, h = round(fw * scale), round(fh * scale)
    k = w / BASE_WIDTH
    half = (max(w // 2, 1), max(h // 2, 1))
    sky_mask = place.mask(h, w) if place.mask is not None else None
    # The lens was solved on the stored frame, which is twice the linear frame's size.
    turn = ds._Turn(place.sol, place.lat, size, fw * 2, sky_mask)
    sky = turn.mask
    if not sky.any():
        return None
    prepare = ls._Prepare(size, sky, circle_frac)

    def load(f: FrameInfo) -> F32 | None:
        raw = read(f)
        if raw is None or raw.shape[:2] != (fh, fw):
            log.warning("deep stack: no linear frame for %s, skipped", f.name)
            return None
        return prepare(raw, gains[f.name])

    # Which frames show stars.
    def count(f: FrameInfo) -> int | None:
        img = load(f)
        return None if img is None else stars(img[..., 1], sky)

    counted = [
        (f, n)
        for f, n in zip(frames, _each(pool, count, frames), strict=True)
        if n is not None
    ]  # fmt: skip
    start = frames[0].captured_at
    good = choose([n for _, n in counted], [(f.captured_at - start).total_seconds()
                                            for f, _ in counted])  # fmt: skip
    clear = [counted[i][0] for i in good]
    chosen = [clear[i] for i in _spread(len(clear), MAX_FRAMES)]
    if len(chosen) < ds.MIN_FRAMES:
        log.info("deep stack: %d of %d frames show a clear sky", len(chosen), len(frames))
        return None

    # What stands still, and how bright each place is in each frame.
    def sample(f: FrameInfo) -> F32 | None:
        img = load(f)
        if img is None:
            return None
        level = float(np.median(img[..., 1][sky]))
        return _resize(img[..., 1], half, cv2.INTER_AREA) / max(level, 1.0)

    picked = [chosen[i] for i in _spread(len(chosen), STILL_FRAMES)]
    samples = [s for s in _each(pool, sample, picked) if s is not None]
    if not samples:
        return None
    still = np.asarray(
        cv2.resize(
            _still_things(samples, k).astype(np.uint8), size, interpolation=cv2.INTER_NEAREST
        )
    )
    del samples
    use: Mask = sky & (still == 0)
    if not use.any():
        return None
    # A frame fades out towards its edges, so none of them shows in the stack.
    feather = _blur(_shrink_mask(use, 5 * k).astype(np.float32), 5 * k) * use
    cells = _Cells(size, max(4, round(CELL * k)))

    def levels_of(f: FrameInfo) -> tuple[F32, F32] | None:
        img = load(f)
        return None if img is None else cells.median(img, use)

    measured = [
        (f, m)
        for f, m in zip(chosen, _each(pool, levels_of, chosen), strict=True)
        if m is not None
    ]  # fmt: skip
    if len(measured) < ds.MIN_FRAMES:
        return None
    chosen = [f for f, _ in measured]
    there = measured[0][1][1]
    levels = np.empty((len(measured), cells.ch, cells.cw, 3), np.float32)
    for i, (_, (level, _)) in enumerate(measured):
        levels[i] = level
    weights = _weights(levels, there)
    del measured, levels

    ref = chosen[len(chosen) // 2].captured_at
    dec = _resize(turn.dec.reshape(turn.grid).astype(np.float32), size)
    moving = 1.0 - _blur((dec > POLE_DEC).astype(np.float32), 8 * k)
    rest_of = set(_spread(len(chosen), REST_FRAMES))
    result = np.zeros((h, w, 3), np.float32)
    covered = np.zeros((h, w), dtype=np.bool_)
    sigma: F32 | None = None
    rest: F32 | None = None
    used = 0
    for number, smooth in enumerate(PASSES):
        keep_rest = REST_FROM_PASS <= number < len(PASSES) - 1

        def work(
            i: int,
            number: int = number,
            smooth: float = smooth,
            keep_rest: bool = keep_rest,
            result: F32 = result,
            covered: Mask = covered,
            rest: F32 | None = rest,
        ) -> tuple[F32, F32, npt.NDArray[np.int16] | None] | None:
            img = load(chosen[i])
            if img is None:
                return None
            if rest is not None:
                img -= rest
            dt_s = (chosen[i].captured_at - ref).total_seconds()
            where = use
            seen: F32 | None = None
            if number > 0:
                # The stack so far, turned back into this frame.
                bx, by = _maps(turn, -dt_s)
                seen = np.asarray(
                    cv2.remap(result, bx, by, cv2.INTER_LINEAR, borderValue=0), np.float32
                )
                if number < KNOWN_SKY_PASSES:
                    known = cv2.remap(
                        covered.astype(np.float32), bx, by, cv2.INTER_LINEAR, borderValue=0
                    )
                    where = use & (np.asarray(known) > 0.99)
                values, enough = cells.median(img - seen, where)
            else:
                values, enough = cells.median(img, where)
            img -= cells.surface(values, enough, smooth)
            left: npt.NDArray[np.int16] | None = None
            if keep_rest and seen is not None and i in rest_of:
                small = _resize(img - seen, half, cv2.INTER_AREA)
                left = np.minimum(np.maximum(small, -32000.0), 32000.0).astype(np.int16)
            mx, my = _maps(turn, dt_s)
            moved = np.asarray(
                cv2.remap(img, mx, my, cv2.INTER_LANCZOS4, borderValue=0), np.float32
            )
            weight = np.maximum(cells.full(weights[i], cv2.INTER_LINEAR), 0.0) * feather
            turned = np.asarray(
                cv2.remap(weight, mx, my, cv2.INTER_LINEAR, borderValue=0), np.float32
            )
            return moved, turned, left

        sums = _Sums.zero(h, w)
        lefts: list[npt.NDArray[np.int16]] = []
        used = 0
        for done in _each(pool, work, list(range(len(chosen)))):
            if done is None:
                continue
            moved, turned, left = done
            weight = np.empty_like(moved)
            weight[:] = turned[..., None]
            if sigma is not None:  # aircraft, satellites, meteors
                weight *= np.abs(moved - result) <= CLIP_SIGMA * sigma
            sums.cover += turned
            sums.weight += weight
            sums.total += moved * weight
            sums.squares += moved * moved * weight
            if left is not None:
                lefts.append(left)
            used += 1
        if used < ds.MIN_FRAMES:
            return None
        n = np.maximum(sums.weight, 1e-6)
        mean = sums.total / n
        found = np.sqrt(np.maximum(sums.squares / n - mean * mean, 0.0))
        nothing = sums.weight <= 1e-6  # everything clipped: the last mean stays
        result = np.where(nothing, result, mean).astype(np.float32)
        sigma = np.maximum(np.where(nothing & (sigma is not None), 1e9, found), ls.MIN_SIGMA)
        sigma = np.asarray(sigma, np.float32)
        full = float(np.percentile(sums.cover[sky], 95.0))
        covered = sky & (sums.cover > MIN_WEIGHT * full) & (sums.cover > 1e-6)
        result[~covered] = 0.0
        if len(lefts) >= ds.BACKGROUND_MIN_FRAMES:
            cube = np.empty((len(lefts), *lefts[0].shape), np.int16)
            for i, one in enumerate(lefts):
                cube[i] = one
            fine = np.asarray(np.median(cube, axis=0), np.float32)
            del cube
            fine = _blur(fine - _blur(fine, REST_WIDE * k), 1.0)
            add = _resize(fine, size) * (moving * use)[..., None]
            rest = np.asarray(add if rest is None else rest + add, np.float32)
        del lefts
    if not covered.any():
        return None
    band = np.abs(_galactic_latitude(turn, sidereal_deg(ref, place.lon))) <= BAND_DEG
    image, shown = develop(result, covered, band)
    ds.log_line(
        used, chosen[0].captured_at, chosen[-1].captured_at,
        f"linear frames ({len(clear)} of {len(frames)} with a clear sky)", True, shown,
        ", black level from the sky's darkest pixels" if prepare.from_sky else "",
    )  # fmt: skip
    return ls.LinearStack(result, covered, image, used)


def _gradient(image: F32, covered: Mask, band: Mask, k: float) -> F32:
    """The light left in the stack, from the sky off the Milky Way and carried across it."""
    h, w = covered.shape
    cells = _Cells((w, h), max(4, round(GRAD_CELL * k)))
    values, there = cells.median(image, covered & ~band)
    if not there.any():
        values, there = cells.median(image, covered)
    top = np.zeros(values.shape, np.float32)
    bottom = np.zeros(there.shape, np.float32)
    # Wider surfaces count only where the narrow one has nothing.
    for times, share in ((1.0, 1.0), (3.0, 0.03), (9.0, 0.001)):
        sigma = times * GRAD_SIGMA * k / cells.cell
        top += share * _blur(values * there[..., None], sigma)
        bottom += share * _blur(there, sigma)
    return cells.full(np.asarray(top / np.maximum(bottom, 1e-9)[..., None], np.float32))


def _star_gains(image: F32, inner: Mask, k: float) -> tuple[float, float]:
    """Red and blue so that the stars are white on average; 1 and 1 with too few stars."""
    fine = image - _blur(image, 8 * k)
    green = fine[..., 1]
    star = inner & (green > 12.0 * max(_mad(green[inner]), 1e-3))
    if int(star.sum()) < 100:
        return 1.0, 1.0
    red, blue = (
        float(np.median(green[star] / np.maximum(fine[..., c][star], 1.0))) for c in (0, 2)
    )
    return min(max(red, 0.5), 2.0), min(max(blue, 0.5), 2.0)


def develop(linear: F32, covered: Mask, band: Mask) -> tuple[U8, list[tuple[float, float]]]:
    """The picture for `deepstack.jpg`, and each channel's sky and white value."""
    k = covered.shape[1] / BASE_WIDTH
    out = np.zeros(linear.shape, dtype=np.uint8)
    inner = _shrink_mask(covered, 20 * k)
    if not inner.any():
        inner = covered
    if not inner.any():
        return out, []
    image = linear - _gradient(linear, covered, band, k)
    off = inner & ~band
    if not off.any():
        off = inner
    for c in range(3):
        image[..., c] -= float(np.median(image[..., c][off]))
    red, blue = _star_gains(image, inner, k)
    image[..., 0] *= red
    image[..., 2] *= blue
    image[~covered] = 0.0
    grey = np.asarray(image.mean(axis=2), np.float32)
    white = max(float(np.percentile(grey[inner], ds.HIGH_PCT)), 1e-3)
    # The colour is smoothed, the brightness is not; wide casts are damped.
    tint = np.asarray(
        cv2.bilateralFilter(np.asarray(image - grey[..., None], np.float32), 9, 0.035 * white, 3),
        np.float32,
    )
    there = covered.astype(np.float32)
    bound = 0.07 * white
    limited = np.minimum(np.maximum(tint, -bound), bound) * there[..., None]
    wide = _blur(np.asarray(limited, np.float32), TINT_SIGMA * k)
    wide /= np.maximum(_blur(there, TINT_SIGMA * k), 0.05)[..., None]
    image = grey[..., None] + tint - TINT_OFF * wide
    bent = np.arcsinh(image / white / SOFT) / math.asinh(1.0 / SOFT)
    edge = _blur(_shrink_mask(covered, 30 * k).astype(np.float32), 14 * k) * there
    lit = np.minimum(np.maximum(SKY_AT + (1.0 - SKY_AT) * bent, 0.0), 1.0)
    out[:] = (lit * edge[..., None] * 255.0).astype(np.uint8)
    return out, [(0.0, white / red), (0.0, white), (0.0, white / blue)]
