"""The hub's deep stack from linear frames of a night with clouds (SPEC §5.2 "On the hub").

`linear.stack`, which a camera without a hub uses, counts every chosen frame alike
everywhere. A night's clouds drift along the edge of the sky, trees and drops on the dome
stand still: turned with the sky they become veils, streaks and rings. Here

- the frames are chosen by the stars they show themselves;
- a frame counts less where it is brighter than that place is when clear (`_weights`);
- what is still and finely structured (branches, roofs) is masked (`_still_things`);
- each frame's background is measured after the stack so far was taken off it, a little
  finer in every pass, so the Milky Way's glow stays in the stack;
- the Milky Way's glow is told from the sky's first: it moves with the stars, light domes
  stay where they are (`_glow`);
- drops and reflections are the median over the frames of what is left, taken off as well;
- the last pass has twice the resolution and puts every frame's red, green and blue on the
  stack's stars by themselves;
- `develop` takes off the sky's last gradient, sets the colours so that the stars are white
  on average, and shows the stars and the Milky Way each with a curve of its own; the
  picture is the largest circle that lies wholly in the sky, without the gaps of trees and
  clouds.

The frames are read once a pass and never kept: about 3.5 GB of memory whatever their
number, one and a half minutes for 60 frames.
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
from datetime import datetime
from typing import Any, TypeVar

import cv2
import numpy as np
import numpy.typing as npt

from allskyhub_protocol import FrameInfo
from allskyhub_solve.solve import sidereal_deg
from allskyhub_stack import deepstack as ds
from allskyhub_stack import linear as ls
from allskyhub_stack import sights

log = logging.getLogger(__name__)

F32 = npt.NDArray[np.float32]
U8 = npt.NDArray[np.uint8]
F64 = npt.NDArray[np.float64]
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
# Wide gaps are bridged by wider surfaces: times the smoothing, and how much they count.
WIDER = ((1.0, 1.0), (3.0, 0.03), (9.0, 0.001))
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

GLOW_FRAMES = 60
GLOW_ROUNDS, GLOW_STEPS = 3, 120
GLOW_DONE = 1e-7  # of the first step's error
GLOW_RIDGE = 1e-4
GLOW_SMOOTH = 0.3

REST_FRAMES = 60
REST_FROM_PASS = 2
REST_WIDE = 25.0
POLE_DEC = 86.5  # beyond it stars hardly move: they would count as still

FINE = 2  # the picture's grid against the frames'
MARKS = 800  # stars that show how a frame lies on the stack

CLIP_SIGMA = 2.7
MIN_WEIGHT = 0.3  # of the 95th percentile: less, and a place has no sky

BAND_DEG = 17.0  # galactic latitude: the Milky Way
GRAD_CELL = 20
GRAD_SIGMA = 45.0
# Stars this many times above the noise are cut out of the glow, this wide (at BASE_WIDTH).
STAR_WIDTHS = ((2.5, 3), (20.0, 9), (60.0, 17), (150.0, 29))
STAR_SHARP, STAR_BLUR = 3, 0.65
STAR_COLOUR = 1.7
STAR_SOFT = 0.03  # the arcsinh curve's softness
# The glow's sizes and how much each is raised. Measured on 2026-12-28 against NASA's map
# from Gaia: what is larger than some 3 px is real, below it is mostly noise.
GLOW_SIZES = ((2.2, 1.6), (3.6, 1.8), (6.0, 1.7), (10.0, 1.4), (18.0, 1.1), (40.0, 1.0))
GLOW_COLOUR = (1.06, 1.0, 0.94)
GLOW_SHOWN = 0.50  # the Milky Way's brightest parts, of white
SKY_COLOUR = (0.036, 0.042, 0.062)
RIM = 34.0  # the picture's circle stays this far inside the sky, where few frames meet
RIM_SOFT = 6.0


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

    def across(self, values: F32, there: F32, sigma: float) -> F32:
        """As `surface`, but wide gaps (the Milky Way, left out) are bridged by wider
        surfaces, which count only where the narrow one has nothing."""
        top = np.zeros(values.shape, np.float32)
        bottom = np.zeros(there.shape, np.float32)
        for times, share in WIDER:
            top += share * _blur(values * there[..., None], times * sigma)
            bottom += share * _blur(there, times * sigma)
        return self.full(np.asarray(top / np.maximum(bottom, 1e-9)[..., None], np.float32))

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


def _glow(levels: F32, weights: F32, sky_at: npt.NDArray[np.int64], band: Mask) -> F32:
    """The Milky Way's own light in cells of the reference sky, 0 off its band.

    A cell's level in a frame is the light that stands still in the camera (light domes,
    vignetting) + a smooth surface of that frame (its drifting haze) + the Milky Way, which
    moves with the sky. All three are fitted together, so that nothing has to be guessed
    under the Milky Way. `levels` (frames, ch, cw, 3); `sky_at` the reference cell each
    camera cell looks at, -1 for none."""
    n, ch, cw = weights.shape
    yy, xx = np.mgrid[:ch, :cw]
    u, v = ((xx / max(cw - 1, 1) - 0.5) * 2).ravel(), ((yy / max(ch - 1, 1) - 0.5) * 2).ravel()
    shape = np.empty((ch * cw, 6))
    for i, term in enumerate((np.ones_like(u), u, v, u * u, u * v, v * v)):
        shape[:, i] = term
    use = (weights > 0) & (sky_at >= 0)
    frame, cell = np.nonzero(use.reshape(n, -1))
    out = np.zeros((ch, cw, 3), np.float32)
    if not len(frame) or not band.any():
        return out
    at = sky_at.reshape(n, -1)[frame, cell]
    inside = band.ravel()[at].astype(np.float64)
    base = weights.reshape(n, -1)[frame, cell].astype(np.float64)
    base = np.minimum(base / float(np.median(base)), 3.0)
    terms = shape[cell]
    size = ch * cw

    def rough(x: F64) -> F64:
        """The second differences' normal equations: keeps the cells' surfaces smooth."""
        g = x.reshape(ch, cw)
        out = np.zeros_like(g)
        dx, dy = g[:, 1:] - g[:, :-1], g[1:] - g[:-1]
        out[:, 1:] += dx
        out[:, :-1] -= dx
        out[1:] += dy
        out[:-1] -= dy
        return out.ravel()

    def model(x: F64) -> F64:
        way, still, own = x[:size], x[size : 2 * size], x[2 * size :].reshape(n, 6)
        return way[at] * inside + still[cell] + (terms * own[frame]).sum(axis=1)

    def back(y: F64) -> F64:
        own = np.empty((n, 6))
        for i in range(6):
            own[:, i] = np.bincount(frame, y * terms[:, i], n)
        out = np.empty(2 * size + 6 * n)
        out[:size] = np.bincount(at, y * inside, size)
        out[size : 2 * size] = np.bincount(cell, y, size)
        out[2 * size :] = own.ravel()
        return out

    for c in range(3):
        y = levels[..., c].reshape(n, -1)[frame, cell].astype(np.float64)
        scale = max(float(np.median(np.abs(y))), 1e-6)
        y = y / scale
        w = base.copy()
        x = np.zeros(2 * size + 6 * n)
        for _ in range(GLOW_ROUNDS):

            def normal(x: F64, w: F64 = w) -> F64:
                out = back(w * model(x)) + GLOW_RIDGE * x
                out[:size] += GLOW_SMOOTH * rough(x[:size])
                out[size : 2 * size] += GLOW_SMOOTH * rough(x[size : 2 * size])
                return out

            diag = back(w)
            for i in range(6):
                diag[2 * size + i :: 6] = np.bincount(frame, w * terms[:, i] ** 2, n)
            diag += GLOW_RIDGE + 1e-3
            diag[: 2 * size] += 4 * GLOW_SMOOTH
            left = back(w * y) - normal(x)
            z = left / diag
            step = z.copy()
            rz = float(left @ z)
            enough = GLOW_DONE * max(float((base * y) @ y), 1e-30)
            for _ in range(GLOW_STEPS):
                q = normal(step)
                a = rz / max(float(step @ q), 1e-30)
                x += a * step
                left -= a * q
                z = left / diag
                rz, last = float(left @ z), rz
                if rz <= enough:
                    break
                step = z + rz / last * step
            off = np.abs(y - model(x))
            usual = 1.4826 * float(np.median(off))
            w = base / (1.0 + (off / max(2.0 * usual, 1e-9)) ** 2)
        way = x[:size] * band.ravel() * scale
        out[..., c] = way.reshape(ch, cw)
    return out


def _marks(image: F32, covered: Mask) -> npt.NDArray[np.int64]:
    """Well measurable stars of the stack, (n, 2) as y, x."""
    grey = np.asarray(image.mean(axis=2), np.float32)
    fine = grey - _blur(grey, 6.0)
    top = np.asarray(cv2.dilate(fine, np.ones((11, 11), np.uint8)), np.float32)
    inner = _shrink_mask(covered, 12)
    h, w = grey.shape
    inner[:12] = inner[h - 12 :] = False
    inner[:, :12] = inner[:, w - 12 :] = False
    if not inner.any():
        return np.zeros((0, 2), np.int64)
    noise = max(_mad(fine[inner]), 1e-3)
    at = np.argwhere((fine == top) & (fine > 15 * noise) & (grey < 0.6 * ls.WHITE) & inner)
    order = np.argsort(-fine[at[:, 0], at[:, 1]])[:MARKS]
    return np.asarray(at[order], np.int64)


def _light(image: F32, at: npt.NDArray[np.int64]) -> F64:
    """Of every mark how far its brightest pixel stands above what is around it."""
    reach = np.arange(-3, 4)
    box = image[at[:, 0, None, None] + reach[None, :, None], at[:, 1, None, None] + reach]
    grey = box.astype(np.float64)
    return np.asarray(grey.max(axis=(1, 2)) - np.median(grey, axis=(1, 2)), np.float64)


def _centres(image: F32, at: npt.NDArray[np.int64]) -> F64:
    """Of every mark its light's centre against the mark, (n, 2) as y, x."""
    reach = np.arange(-3, 4)
    box = image[at[:, 0, None, None] + reach[None, :, None], at[:, 1, None, None] + reach]
    grey = box.astype(np.float64)
    grey = np.maximum(grey - np.percentile(grey, 40.0, axis=(1, 2))[:, None, None], 0.0)
    light = np.maximum(grey.sum(axis=(1, 2)), 1e-6)
    out = np.empty((len(at), 2))
    out[:, 0] = (grey * reach[None, :, None]).sum(axis=(1, 2)) / light
    out[:, 1] = (grey * reach[None, None, :]).sum(axis=(1, 2)) / light
    return out


def _powers(x: F32 | F64, y: F32 | F64, size: tuple[int, int]) -> list[F64]:
    u, v = x / size[0] * 2 - 1, y / size[1] * 2 - 1
    return [np.asarray(u**i * v**j, np.float64) for i in range(4) for j in range(4 - i)]


def _shifts(
    moved: F32, stacked: F32, marks: npt.NDArray[np.int64]
) -> Callable[[F32, F32], tuple[F32, F32]] | None:
    """How far a turned frame's stars lie beside the stack's, as a smooth surface: the
    lens is known to half a pixel only, and that blurs. None with too few stars."""
    if len(marks) < 60:
        return None
    h, w = stacked.shape
    # Only stars this frame shows: outside its sky it is empty, which would look like a
    # star in the right place.
    light, usual = _light(moved, marks), _light(stacked, marks)
    marks = marks[(light > 0.3 * usual) & (light < 3.0 * usual)]
    if len(marks) < 40:
        return None
    off = _centres(moved, marks) - _centres(stacked, marks)
    good = np.hypot(off[:, 0], off[:, 1]) < 1.5
    terms = _powers(marks[:, 1].astype(np.float64), marks[:, 0].astype(np.float64), (w, h))
    table = np.empty((len(marks), len(terms)))
    for i, term in enumerate(terms):
        table[:, i] = term
    fits = np.zeros((2, len(terms)))
    for _ in range(4):
        if int(good.sum()) < 40:
            return None
        for a in range(2):
            fits[a] = np.linalg.lstsq(table[good], off[good, a], rcond=None)[0]
        left = np.hypot(off[:, 0] - table @ fits[0], off[:, 1] - table @ fits[1])
        good = left < max(3.0 * float(np.median(left[good])), 0.05)

    def shift(x: F32, y: F32) -> tuple[F32, F32]:
        # Smooth: worked out on every 16th pixel.
        gx, gy = x[::16, ::16], y[::16, ::16]
        parts = _powers(gx, gy, (w, h))
        out: list[F32] = []
        for a in (1, 0):
            coarse = np.zeros(gx.shape)
            for i, part in enumerate(parts):
                coarse += fits[a, i] * part
            full = _resize(coarse.astype(np.float32), (x.shape[1], x.shape[0]), cv2.INTER_CUBIC)
            out.append(np.minimum(np.maximum(full, -1.5), 1.5))
        return out[0], out[1]

    return shift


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
    del measured

    ref = chosen[len(chosen) // 2].captured_at
    dec = _resize(turn.dec.reshape(turn.grid).astype(np.float32), size)
    moving = 1.0 - _blur((dec > POLE_DEC).astype(np.float32), 8 * k)
    band = np.abs(_galactic_latitude(turn, sidereal_deg(ref, place.lon))) <= BAND_DEG
    # The Milky Way's light first: every frame's background is measured without it.
    c = cells.cell
    cy = np.minimum(np.arange(cells.ch) * c + c // 2, h - 1)
    cx = np.minimum(np.arange(cells.cw) * c + c // 2, w - 1)
    sky_at = np.full((len(chosen), cells.ch, cells.cw), -1, np.int64)
    fitted = _spread(len(chosen), GLOW_FRAMES)
    for i in fitted:
        f = chosen[i]
        mx, my = _maps(turn, -(f.captured_at - ref).total_seconds())
        x, y = mx[np.ix_(cy, cx)], my[np.ix_(cy, cx)]
        on = (x >= 0) & (y >= 0) & (x < w) & (y < h) & (there > 0)
        sky_at[i][on] = (y[on] // c).astype(np.int64) * cells.cw + (x[on] // c).astype(np.int64)
    way = _glow(levels[fitted], weights[fitted], sky_at[fitted], band[np.ix_(cy, cx)])
    del levels
    rest_of = set(_spread(len(chosen), REST_FRAMES))
    result = cells.full(way, cv2.INTER_LINEAR).copy()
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
            # The stack so far, turned back into this frame.
            bx, by = _maps(turn, -dt_s)
            seen = np.asarray(
                cv2.remap(result, bx, by, cv2.INTER_LINEAR, borderValue=0), np.float32
            )
            if 0 < number < KNOWN_SKY_PASSES:
                known = cv2.remap(
                    covered.astype(np.float32), bx, by, cv2.INTER_LINEAR, borderValue=0
                )
                where = use & (np.asarray(known) > 0.99)
            values, enough = cells.median(img - seen, where)
            img -= cells.across(values, enough, smooth)
            left: npt.NDArray[np.int16] | None = None
            if keep_rest and i in rest_of:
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
    if sigma is None or not covered.any():
        return None

    # Once more on a grid twice as fine: the sky turns between the frames, so each falls on
    # other pixels, and together they show more than one alone.
    big = w * FINE, h * FINE
    turn_fine = ds._Turn(place.sol, place.lat, big, fw * 2)
    gy, gx = np.mgrid[: big[1], : big[0]].astype(np.float32)
    gx /= FINE
    gy /= FINE

    def enlarge(img: F32, how: int = cv2.INTER_LINEAR) -> F32:
        return np.asarray(cv2.remap(img, gx, gy, how, borderMode=cv2.BORDER_REPLICATE), np.float32)

    first_mean = enlarge(result, cv2.INTER_CUBIC)
    # Beside a star the finer grid is steeper than the mean it is compared with.
    grey = result.mean(axis=2)
    slope = np.asarray(cv2.morphologyEx(grey, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8)))
    bound = enlarge(np.asarray(CLIP_SIGMA * sigma + 1.0 * slope[..., None], np.float32))
    marks = _marks(result, covered)

    def finest(i: int) -> tuple[F32, F32] | None:
        img = load(chosen[i])
        if img is None:
            return None
        if rest is not None:
            img -= rest
        dt_s = (chosen[i].captured_at - ref).total_seconds()
        bx, by = _maps(turn, -dt_s)
        seen = cv2.remap(result, bx, by, cv2.INTER_LINEAR, borderValue=0)
        values, enough = cells.median(np.asarray(img - seen, np.float32), use)
        img -= cells.across(values, enough, PASSES[-1])
        mx, my = _maps(turn, dt_s)
        moved = np.asarray(cv2.remap(img, mx, my, cv2.INTER_CUBIC, borderValue=0), np.float32)
        fx, fy = _maps(turn_fine, dt_s)
        out = np.empty((big[1], big[0], 3), np.float32)
        for c in range(3):
            # Every colour by itself, all onto the stack's green: the lens bends blue and
            # red light a little differently, which gave stars a blue and a red side.
            shift = _shifts(moved[..., c], result[..., 1], marks)
            cx, cy = fx, fy
            if shift is not None:
                ox, oy = shift(gx, gy)
                px, py = (gx + ox) * FINE, (gy + oy) * FINE
                cx = np.asarray(cv2.remap(fx, px, py, cv2.INTER_LINEAR, borderValue=-1e4))
                cy = np.asarray(cv2.remap(fy, px, py, cv2.INTER_LINEAR, borderValue=-1e4))
            out[..., c] = cv2.remap(
                img[..., c], cx / FINE, cy / FINE, cv2.INTER_LANCZOS4, borderValue=0
            )
        weight = np.maximum(cells.full(weights[i], cv2.INTER_LINEAR), 0.0) * feather
        turned = cv2.remap(weight, fx / FINE, fy / FINE, cv2.INTER_LINEAR, borderValue=0)
        return out, np.asarray(turned, np.float32)

    total = np.zeros((big[1], big[0], 3), np.float32)
    kept = np.zeros((big[1], big[0], 3), np.float32)
    for one in _each(pool, finest, list(range(len(chosen)))):
        if one is None:
            continue
        moved, turned = one
        weight = np.empty_like(moved)
        weight[:] = turned[..., None]
        weight *= np.abs(moved - first_mean) <= bound
        total += moved * weight
        kept += weight
    fine_sky = enlarge(covered.astype(np.float32)) > 0.5
    fine = np.where(kept > 1e-6, total / np.maximum(kept, 1e-6), first_mean).astype(np.float32)
    fine[~fine_sky] = 0.0
    image, shown = develop(fine, fine_sky, enlarge(band.astype(np.float32)) > 0.5)
    ds.log_line(
        used, chosen[0].captured_at, chosen[-1].captured_at,
        f"linear frames ({len(clear)} of {len(frames)} with a clear sky)", True, shown,
        ", black level from the sky's darkest pixels" if prepare.from_sky else "",
    )  # fmt: skip
    return ls.LinearStack(
        result, covered, image, used, sights=_sights(result, covered, fine_sky, k, place, ref)
    )


def _sights(
    result: F32, covered: Mask, fine_sky: Mask, k: float, place: ds.Place, at: datetime
) -> dict[str, Any] | None:
    x, y, radius, half = _window(fine_sky, k * FINE)
    # The fine grid's pixel 2n lies on the stack's pixel n.
    cut = sights.Cut(
        (x - half + 0.5) / FINE, (y - half + 0.5) / FINE, 2 * half / FINE, radius / FINE
    )
    try:
        seen = sights.look(result, covered, cut, place.sol, place.lat, place.lon, at)
    except Exception:  # a picture without names is better than none
        log.exception("deep stack: naming what it shows failed")
        return None
    if seen is None:
        log.info("deep stack: the catalogue does not fit the stars, nothing is named")
    return seen


def _gradient(image: F32, covered: Mask, band: Mask, k: float) -> F32:
    """The light left in the stack, measured off the Milky Way: a surface of the second
    degree over the whole sky and, off the Milky Way, what is left of it. Under the Milky
    Way only the surface counts: bridging it from its sides took half of it away."""
    h, w = covered.shape
    cells = _Cells((w, h), max(4, round(GRAD_CELL * k)))
    values, there = cells.median(image, covered & ~band)
    if int(there.sum()) < 12:
        values, there = cells.median(image, covered)
    yy, xx = np.mgrid[: cells.ch, : cells.cw]
    u, v = xx / max(cells.cw - 1, 1) * 2 - 1, yy / max(cells.ch - 1, 1) * 2 - 1
    terms = np.empty((cells.ch, cells.cw, 6))
    for i, term in enumerate((np.ones_like(u), u, v, u * u, u * v, v * v)):
        terms[..., i] = term
    known = there > 0
    surface = np.zeros(values.shape, np.float32)
    if int(known.sum()) >= 12:
        for c in range(3):
            y = values[..., c][known].astype(np.float64)
            weight = np.ones(len(y))
            fit = np.zeros(6)
            for _ in range(5):
                fit = np.linalg.lstsq(terms[known] * weight[:, None], y * weight, rcond=None)[0]
                off = np.abs(y - terms[known] @ fit)
                weight = 1.0 / (1.0 + off / max(2.0 * float(np.median(off)), 1e-6))
            surface[..., c] = terms @ fit
    sigma = GRAD_SIGMA * k / cells.cell
    left = _blur(np.asarray((values - surface) * there[..., None], np.float32), sigma)
    left /= np.maximum(_blur(there, sigma), 0.4)[..., None]
    return cells.full(np.asarray(surface + left, np.float32))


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


def _circle(covered: Mask) -> tuple[int, int, float]:
    """The centre and radius of the largest circle inside the sky and the frame."""
    h, w = covered.shape
    padded = np.zeros((h + 2, w + 2), np.uint8)
    padded[1:-1, 1:-1] = covered
    far = np.asarray(cv2.distanceTransform(padded, cv2.DIST_L2, 5), np.float32)[1:-1, 1:-1]
    # Under a clear sky as wide as the frame many are as large: the one nearest the middle.
    yy, xx = np.mgrid[:h, :w]
    away = np.hypot(xx - (w - 1) / 2, yy - (h - 1) / 2)
    y, x = divmod(int(np.argmin(np.where(far >= far.max() - 1.0, away, np.inf))), w)
    return x, y, float(far[y, x])


def _window(covered: Mask, k: float) -> tuple[int, int, float, int]:
    """The picture's circle, a little inside the sky's: its middle and radius, and half the
    side of the square around it."""
    x, y, radius = _circle(covered)
    radius = max(radius - RIM * k, radius / 2)
    return x, y, radius, math.ceil(radius + 2 * RIM_SOFT * k)


def _cut(picture: F32, covered: Mask, k: float) -> U8:
    """The circle as a square picture, black around it."""
    x, y, radius, half = _window(covered, k)
    h, w = covered.shape
    out = np.zeros((2 * half, 2 * half, 3), np.uint8)
    top, left = max(y - half, 0), max(x - half, 0)
    part = picture[top : min(y + half, h), left : min(x + half, w)]
    ph, pw = part.shape[:2]
    yy, xx = np.ogrid[top : top + ph, left : left + pw]
    inside = (radius - np.hypot(xx - x, yy - y)) / max(RIM_SOFT * k, 1.0)
    fade = np.minimum(np.maximum(inside, 0.0), 1.0)[..., None]
    oy, ox = top - (y - half), left - (x - half)
    out[oy : oy + ph, ox : ox + pw] = (part * fade * 255.0).astype(np.uint8)
    return out


def _bounded(x: F32, low: float, high: float) -> F32:
    return np.asarray(np.minimum(np.maximum(x, low), high), np.float32)


def _wide(img: F32, sigma: float) -> F32:
    """`_blur`, a wide one worked out at a reduced size."""
    f = max(1, int(sigma // 4))
    h, w = img.shape[:2]
    if f == 1 or min(h, w) < 8 * f:
        return _blur(img, sigma)
    small = _blur(_resize(img, (w // f, h // f), cv2.INTER_AREA), sigma / f)
    return _resize(small, (w, h), cv2.INTER_CUBIC)


def _between(img: F32, free: F32, sigma: float) -> tuple[F32, F32]:
    """A blur over the pixels without stars, and how much of it was free."""
    share = _wide(free, sigma)
    if img.ndim == 3:
        return np.asarray(
            _wide(np.asarray(img * free[..., None], np.float32), sigma)
            / np.maximum(share, 1e-3)[..., None],
            np.float32,
        ), share
    top = _wide(np.asarray(img * free, np.float32), sigma)
    return np.asarray(top / np.maximum(share, 1e-3), np.float32), share


def _starless(grey: F32, covered: Mask, off: Mask, k: float) -> F32:
    """1 where no star is. Found at the frames' own resolution, brighter ones wider."""
    h, w = grey.shape
    half = (max(round(w / k), 8), max(round(h / k), 8))
    small = _resize(grey, half, cv2.INTER_AREA)
    near = np.asarray(cv2.medianBlur(cv2.medianBlur(small, 5), 5), np.float32)
    above = small - _blur(near, 4.0)
    dark = _resize(off.astype(np.float32), half, cv2.INTER_AREA) > 0.5
    if not dark.any():
        dark = np.ones_like(dark)
    above -= float(np.median(above[dark]))
    noise = max(_mad(above[dark]), 1e-3)
    mask = np.zeros(above.shape, np.uint8)
    for times, px in STAR_WIDTHS:
        found = np.asarray(cv2.dilate((above > times * noise).astype(np.uint8), _ellipse(px)))
        mask = np.maximum(mask, found)
    full = np.asarray(cv2.resize(mask, (w, h), interpolation=cv2.INTER_NEAREST))
    return np.asarray((full == 0) & covered, np.float32)


def _shown_glow(image: F32, free: F32, covered: Mask, band: Mask, off: Mask, k: float) -> F32:
    """The Milky Way over a dark, slightly blue sky, 0 to 1: what lies between the stars, by
    sizes; each size is raised, and what is not above its own noise is left out."""
    grey = np.asarray(image.mean(axis=2), np.float32)
    layers = [_between(grey, free, size * k) for size, _ in GLOW_SIZES]
    levels = [layers[-1][0]]
    for level, share in reversed(layers[:-1]):  # where stars leave nothing, the wider one
        known = np.minimum(share / 0.25, 1.0)
        levels.append(np.asarray(levels[-1] * (1.0 - known) + level * known, np.float32))
    levels.reverse()
    glow = levels[-1].copy()
    for i, (_, gain) in enumerate(GLOW_SIZES[:-1]):
        part = levels[i] - levels[i + 1]
        noise = max(_mad(np.asarray(part[off][::7], np.float32)), 1e-6)
        glow += gain * part * (part * part / (part * part + noise * noise))
    glow -= float(np.median(glow[off][::7]))
    way = covered & band
    high = float(np.percentile(glow[way if way.any() else covered][::7], 99.3))
    low = float(np.percentile(glow[covered][::7], 22.0))
    # Without a Milky Way (or with one that drowns) the noise is not blown up to one.
    span = max(high - low, 6.0 * _mad(np.asarray(glow[off][::7], np.float32)), 1e-3)
    level = _bounded(np.asarray((glow - low) / span, np.float32), -0.3, 1.6)
    level = np.maximum((1.0 / (1.0 + np.exp(-(level - 0.55) * 4.0)) - 0.05) / 0.95, 0.0)
    tint = _between(image, free, 16 * k)[0]
    tint -= tint.mean(axis=2, keepdims=True)
    there = covered.astype(np.float32)
    cast = _wide(np.asarray(tint * there[..., None], np.float32), 75 * k)
    cast /= np.maximum(_wide(there, 75 * k), 0.05)[..., None]
    colour = _bounded(np.asarray((tint - 0.8 * cast) / span, np.float32), -0.35, 0.35)
    tone = np.array(GLOW_COLOUR, np.float32) + colour
    sky = np.array(SKY_COLOUR, np.float32)
    return _bounded(np.asarray(sky + GLOW_SHOWN * level[..., None] * tone, np.float32), 0.0, 1.0)


def _shown_stars(image: F32, free: F32, off: Mask, k: float) -> F32:
    """The stars as fine points in their own colours, 0 to 1."""
    stars = np.asarray(image - _between(image, free, 5 * k)[0], np.float32)
    grey = np.asarray(stars.mean(axis=2), np.float32)
    noise = max(_mad(np.asarray(grey[off][::7], np.float32)), 1e-3)
    # A star is wider than a pixel of noise.
    sure = _bounded(_blur(grey, 0.8 * k) / (2.2 * noise), 0.0, 1.0) ** 2
    light = np.asarray(np.maximum(grey - noise, 0.0) * sure + 1e-3, np.float32)
    # Richardson-Lucy with a small Gaussian: takes back what the lens and turning blurred.
    sharp = light.copy()
    for _ in range(STAR_SHARP):
        ratio = light / np.maximum(_blur(sharp, STAR_BLUR * k), 1e-3)
        sharp *= _blur(np.asarray(ratio, np.float32), STAR_BLUR * k)
    # A star has one colour: its light over its own area. Faint ones, mostly noise, are white.
    weight = np.minimum(light / (5 * noise), 1.0)[..., None]
    own = _blur(np.asarray(np.maximum(stars, 0.0) * weight, np.float32), 1.8 * k)
    colour = np.asarray(own / np.maximum(own.mean(axis=2, keepdims=True), 1e-3), np.float32)
    colour = _bounded(np.asarray(1.0 + (colour - 1.0) * STAR_COLOUR, np.float32), 0.25, 2.2)
    known = np.asarray(np.minimum(light / (9 * noise), 1.0), np.float32)
    known = _blur(np.asarray(cv2.dilate(known, np.ones((3, 3), np.uint8)), np.float32), 0.75 * k)
    colour = np.asarray(1.0 + (colour - 1.0) * known[..., None], np.float32)
    colour /= np.maximum(colour.max(axis=2, keepdims=True), 1.0)
    white = max(float(np.percentile(sharp[off][::7], 99.93)), 1e-3)
    bent = np.arcsinh(sharp / white / STAR_SOFT) / math.asinh(1.0 / STAR_SOFT)
    shown = _bounded(np.asarray(bent, np.float32), 0.0, 1.0) ** 1.35
    return _bounded(np.asarray(1.15 * shown[..., None] * colour, np.float32), 0.0, 1.0)


def develop(linear: F32, covered: Mask, band: Mask) -> tuple[U8, list[tuple[float, float]]]:
    """The picture for `deepstack.jpg`, and each channel's sky and white value."""
    k = covered.shape[1] / BASE_WIDTH
    if not covered.any():
        return np.zeros(linear.shape, dtype=np.uint8), []
    inner = _shrink_mask(covered, 20 * k)
    if not inner.any():
        inner = covered
    off = covered & ~band
    if not off.any():
        off = covered
    image = linear - _gradient(linear, covered, band, k)
    image[~covered] = 0.0
    for c in range(3):
        image[..., c] -= float(np.median(image[..., c][off]))
    red, blue = _star_gains(image, inner, k)
    image[..., 0] *= red
    image[..., 2] *= blue
    image[~covered] = 0.0
    free = _starless(np.asarray(image.mean(axis=2), np.float32), covered, off, k)
    under = _shown_glow(image, free, covered, band, off, k)
    over = _shown_stars(image, free, off, k)
    white = max(float(np.percentile(image.mean(axis=2)[inner], ds.HIGH_PCT)), 1e-3)
    picture = np.asarray(1.0 - (1.0 - under) * (1.0 - over), np.float32)
    return _cut(picture, covered, k), [(0.0, white / red), (0.0, white), (0.0, white / blue)]
