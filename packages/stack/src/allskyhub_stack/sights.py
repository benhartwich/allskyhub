"""What a deep stack shows (SPEC §5.2 "What it shows"): constellations, named stars, and the
galaxies, clusters, nebulae and planets that stand out of the stack where the catalogue
puts them.

The camera's lens is known to some pixels only. So the catalogue stars are looked for in
the stack first, and their mean offset over the picture (a surface of the second degree)
corrects every place. Without enough stars that fit, nothing is named.
"""

from __future__ import annotations

import datetime as dt
import json
import math
from dataclasses import dataclass
from typing import Any

import cv2
import numpy as np
import numpy.typing as npt

from allskyhub_sky import constellation_lines, deepsky, objects, precess
from allskyhub_solve.solve import STARS_MAG4, Solution, alt_az, sidereal_deg
from allskyhub_stack.deepstack import MIN_ALT_DEG

F32 = npt.NDArray[np.float32]
F64 = npt.NDArray[np.float64]
Mask = npt.NDArray[np.bool_]

BASE_WIDTH = 1920
# The clock and the camera's bearing may be a little off: the same to the stars.
TIME_RANGE_S = 900
MIN_STARS = 20
MAX_RMS = 0.7  # px at BASE_WIDTH
COMPARED = 400  # other places around an object
# Of those, this share must be darker for an object to be "clear" or "faint", and it
# stands out by this many times their scatter. Set on the night of 2026-12-28; there 3 % of
# places without an object count as faint and 1 % as clear.
CLEAR, FAINT = 0.99, 0.96
CLEAR_BY, FAINT_BY = 4.5, 3.0
PLANET_PX = 0.6  # a planet's point is that near its place, at BASE_WIDTH
PLANET_CHANCE = 0.01  # that one of the stars around lies there by accident
BRIGHT_PLANETS = {"venus", "mars", "jupiter", "saturn"}


@dataclass(frozen=True)
class Cut:
    """The picture's square in the stack's pixels: its corner, its side, its circle."""

    left: float
    top: float
    side: float
    radius: float


class _Sky:
    """Catalogue places in the stack's pixels."""

    def __init__(self, sol: Solution, lat: float, lon: float, at: dt.datetime, width: int) -> None:
        self.sol, self.lat, self.lon, self.at = sol, lat, lon, at
        self.to_sol = sol.width / width
        self.k = width / BASE_WIDTH
        self.fit: F64 | None = None
        self.middle = np.array([sol.width, sol.height]) / self.to_sol / 2

    def places(self, radec: list[tuple[float, float]]) -> tuple[F64, F64]:
        """(n, 2) pixels and the altitudes of J2000 places."""
        now = np.array([precess(ra, dec, self.at) for ra, dec in radec], np.float64)
        alt, az = alt_az(now[:, 0], now[:, 1], sidereal_deg(self.at, self.lon), self.lat)
        x, y = self.sol.project(alt, az)
        at = np.empty((len(radec), 2))
        at[:, 0], at[:, 1] = x / self.to_sol, y / self.to_sol
        if self.fit is not None:
            at += self.terms(at) @ self.fit
        return at, np.asarray(alt, np.float64)

    def terms(self, at: F64) -> F64:
        u, v = ((at - self.middle) / self.middle.max()).T
        out = np.empty((len(at), 6))
        for i, term in enumerate((np.ones_like(u), u, v, u * u, u * v, v * v)):
            out[:, i] = term
        return out


def _peaks(linear: F32, sky: Mask, k: float) -> F32:
    """The stars above what is around them, 0 outside the sky."""
    grey = np.asarray(linear.mean(axis=2), np.float32)
    out = np.asarray(grey - cv2.GaussianBlur(grey, (0, 0), 6 * k), np.float32)
    out[~sky] = 0.0
    return out


def _centre(peaks: F32, x: float, y: float, reach: int) -> tuple[float, float, float]:
    """The centre of light of the brightest spot around a place, and its height."""
    h, w = peaks.shape
    cx, cy = round(x), round(y)
    if not (reach + 3 <= cx < w - reach - 3 and reach + 3 <= cy < h - reach - 3):
        return x, y, 0.0
    box = peaks[cy - reach : cy + reach + 1, cx - reach : cx + reach + 1]
    j, i = divmod(box.ravel().tolist().index(float(box.max())), 2 * reach + 1)
    cx, cy = cx + i - reach, cy + j - reach
    light = np.maximum(peaks[cy - 3 : cy + 4, cx - 3 : cx + 4], 0.0).astype(np.float64)
    total = float(light.sum())
    if total <= 0:
        return x, y, 0.0
    yy, xx = np.mgrid[-3:4, -3:4]
    return (
        cx + float((light * xx).sum()) / total,
        cy + float((light * yy).sum()) / total,
        float(peaks[cy, cx]),
    )


def _inside(at: F64, sky: Mask, margin: float) -> Mask:
    h, w = sky.shape
    x, y = at[:, 0], at[:, 1]
    near = (x >= margin) & (y >= margin) & (x < w - margin - 1) & (y < h - margin - 1)
    out = near.copy()
    cols, rows = np.rint(x[near]).astype(np.int64), np.rint(y[near]).astype(np.int64)
    out[near] = sky[rows, cols]
    return out


def _align(sky: _Sky, peaks: F32, covered: Mask) -> tuple[int, float] | None:
    """Put the catalogue onto the stack's stars: (stars, rms in px at BASE_WIDTH)."""
    k = sky.k
    rows: list[list[float]] = json.loads(STARS_MAG4.read_text())["stars"]
    where = [(float(r[0]), float(r[1])) for r in rows]
    ordered: F32 = peaks.ravel().copy()
    ordered.sort()
    cap = max(float(ordered[int(0.999 * (len(ordered) - 1))]), 1e-3)
    capped = np.minimum(np.maximum(peaks, 0.0), cap)
    soft = np.asarray(cv2.GaussianBlur(capped, (0, 0), 1.5 * k), np.float32)
    middle = sky.at

    def light(offset: float) -> float:
        sky.at = middle + dt.timedelta(seconds=offset)
        at, alt = sky.places(where)
        at = at[(alt > MIN_ALT_DEG) & _inside(at, covered, 8 * k)]
        if len(at) < MIN_STARS:
            return 0.0
        spots = np.rint(at).astype(np.int64)
        return float(soft[spots[:, 1], spots[:, 0]].mean())

    best = max(range(-TIME_RANGE_S, TIME_RANGE_S + 1, 20), key=light)
    best = max(range(best - 20, best + 21, 4), key=light)
    sky.at = middle + dt.timedelta(seconds=best)
    at, alt = sky.places(where)
    use = (alt > MIN_ALT_DEG) & _inside(at, covered, 12 * k)
    at = at[use]
    if len(at) < MIN_STARS:
        return None
    found = np.array([_centre(peaks, x, y, round(5 * k))[:2] for x, y in at.tolist()])
    off, terms = found - at, sky.terms(at)
    keep = np.ones(len(at), np.bool_)
    fit, left = np.zeros((6, 2)), np.zeros(len(at))
    for _ in range(6):
        fit = np.linalg.lstsq(terms[keep], off[keep], rcond=None)[0]
        rest = off - terms @ fit
        left = np.hypot(rest[:, 0], rest[:, 1])
        keep = left < max(3.0 * float(np.median(left[keep])), 0.6 * k)
        if int(keep.sum()) < MIN_STARS:
            return None
    rms = math.sqrt(float((left[keep] ** 2).mean())) / k
    if rms > MAX_RMS or keep.sum() < 0.6 * len(at):
        return None
    sky.fit = np.asarray(fit, np.float64)
    return int(keep.sum()), rms


def _px_per_deg(sol: Solution) -> float:
    """In the middle of the solved frame: `a1` is the pixels to 90° from there."""
    return abs(sol.a1) / 90.0


def _stands_out(
    grey: F32, covered: Mask, x: float, y: float, r: float, k: float
) -> tuple[float, float]:
    """The share of other places around with less light in the same circle than here, and
    by how many times their scatter this one is brighter. The light is the median: single
    stars do not move it, a glow or a crowd of stars does."""
    outer = r + 12 * k
    reach = math.ceil(outer)
    yy, xx = np.mgrid[-reach : reach + 1, -reach : reach + 1]
    away = np.hypot(xx, yy)
    disc, ring = away <= r, (away > r + 3 * k) & (away <= outer)

    def light(cx: int, cy: int) -> float:
        box = grey[cy - reach : cy + reach + 1, cx - reach : cx + reach + 1]
        return float(np.median(box[disc])) - float(np.median(box[ring]))

    rng = np.random.default_rng(1)
    far = 110 * k + r
    tries = np.array([x, y]) + rng.uniform(-far, far, (COMPARED * 4, 2))
    apart = np.hypot(tries[:, 0] - x, tries[:, 1] - y) > 2 * r + 4 * k
    tries = tries[apart & _inside(tries, covered, reach + 1)][:COMPARED]
    if len(tries) < COMPARED // 4:
        return 0.0, 0.0
    here = light(round(x), round(y))
    others = np.array([light(round(a), round(b)) for a, b in tries.tolist()], np.float64)
    usual = float(np.median(others))
    scatter = 1.4826 * float(np.median(np.abs(others - usual)))
    return float((others < here).mean()), (here - usual) / max(scatter, 1e-6)


def _planet_there(peaks: F32, covered: Mask, x: float, y: float, k: float) -> bool:
    cx, cy, height = _centre(peaks, x, y, max(round(2 * k), 1))
    away = math.hypot(cx - x, cy - y)
    if height <= 0 or away > PLANET_PX * k:
        return False
    # How many points as bright are around, and so how likely one of them lies here.
    reach = round(60 * k)
    top, left = max(round(y) - reach, 0), max(round(x) - reach, 0)
    part = peaks[top : round(y) + reach + 1, left : round(x) + reach + 1]
    seen = covered[top : round(y) + reach + 1, left : round(x) + reach + 1]
    tops = np.asarray(cv2.dilate(part, np.ones((5, 5), np.uint8)))
    others = int(((part >= tops) & (part >= height) & seen).sum())
    chance = others / max(int(seen.sum()), 1) * math.pi * (PLANET_PX * k) ** 2
    return chance < PLANET_CHANCE


def look(
    linear: F32, covered: Mask, cut: Cut, sol: Solution, lat: float, lon: float, at: dt.datetime
) -> dict[str, Any] | None:
    """What the picture shows, in shares of its side (0 to 1), or None when the stars do not
    fit. Names are keys; the hub says them in the reader's language."""
    sky = _Sky(sol, lat, lon, at, covered.shape[1])
    k = sky.k
    peaks = _peaks(linear, covered, k)
    aligned = _align(sky, peaks, covered)
    if aligned is None:
        return None
    grey = np.asarray(linear.mean(axis=2), np.float32)
    half = cut.side / 2

    def shown(x: float, y: float, margin: float = 0.0) -> bool:
        away = math.hypot(x - cut.left - half, y - cut.top - half)
        return away < cut.radius - margin

    def share(x: float, y: float) -> list[float]:
        return [
            round((x + 0.5 - cut.left) / cut.side, 5),
            round((y + 0.5 - cut.top) / cut.side, 5),
        ]

    lines: dict[str, list[list[float]]] = {}
    for name, paths in constellation_lines().items():
        for path in paths:
            pts, alt = sky.places(path)
            ends = pts.tolist()
            for i in range(len(ends) - 1):
                a, b = ends[i], ends[i + 1]
                if min(alt[i], alt[i + 1]) > MIN_ALT_DEG and shown(*a) and shown(*b):
                    lines.setdefault(name, []).append([*share(*a), *share(*b)])

    stars: list[dict[str, Any]] = []
    pts, alt = sky.places([s.radec for s in deepsky.STARS])
    for star, (x, y), up in zip(deepsky.STARS, pts.tolist(), alt.tolist(), strict=True):
        if up > MIN_ALT_DEG and shown(x, y, 6 * k):
            stars.append({"key": star.key, "at": share(x, y)})

    seen: list[dict[str, Any]] = []
    wanted = deepsky.candidates()
    pts, alt = sky.places([o.radec for o in wanted])
    scale = _px_per_deg(sol) / sky.to_sol
    for obj, (x, y), up in zip(wanted, pts.tolist(), alt.tolist(), strict=True):
        if up <= MIN_ALT_DEG or not shown(x, y, 6 * k):
            continue
        r = min(max(obj.size_deg / 2 * scale, 3.5 * k), 16 * k)
        rank, by = _stands_out(grey, covered, x, y, r, k)
        strong = rank >= CLEAR and by >= CLEAR_BY
        if strong or (rank >= FAINT and by >= FAINT_BY and not obj.doubtful):
            clear = strong and not obj.doubtful
            ring = max(obj.size_deg / 2 * scale, 9 * k) / cut.side
            seen.append({"key": obj.key, "at": share(x, y), "r": round(ring, 5), "clear": clear})
    pts, alt = sky.places([objects.planet_radec(p, sky.at) for p in objects.PLANETS])
    for planet, (x, y), up in zip(objects.PLANETS, pts.tolist(), alt.tolist(), strict=True):
        if up > MIN_ALT_DEG and shown(x, y, 6 * k) and _planet_there(peaks, covered, x, y, k):
            r = round(9 * k / cut.side, 5)
            clear = planet in BRIGHT_PLANETS
            seen.append({"key": planet, "at": share(x, y), "r": r, "clear": clear})
    return {
        "stars_used": aligned[0],
        "rms_px": round(aligned[1], 2),
        "lines": lines,
        "stars": stars,
        "objects": seen,
    }
