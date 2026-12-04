"""How much the sky dims the stars, per sky cell (SPEC §6.3 `transparency_map`, roadmap L26).

The catalogue stars down to magnitude 5.0 are measured by aperture photometry where the
plate-solved lens (SPEC §4.8) puts them: an aperture of 3.5 px on a 3840 px wide frame
(scaled with the width) around the brightest pixel within 4 px of the predicted position,
the background the median of a ring from 7 to 11 px, on linear values (an sRGB frame
of libcamera linearised as in SPEC §4.10; a star with a clipped pixel is left out, it
would read too faint). The instrumental magnitude
-2.5·log10(flux) is normalised by exposure and gain like `sqm_mag` (detect/sky.py).

On clear, dark, moonless frames the agent fits per frame `inst = slope·catalogue +
zp[band]` and keeps the fits of the last 30 nights; the reference is the clearest of them
(per band the zero point that 90 % of those frames reach or exceed: the 10th percentile,
since a lower zero point means brighter stars) and the median slope, after 20 frames
from 2 nights. A cell's value is the median over its stars of `inst - slope·cat -
zp[band]`, clipped to 0..2.50: 0 is as clear as the camera's clearest nights there.
"""

# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false

from __future__ import annotations

import json
import logging
import math
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any

import numpy as np
import numpy.typing as npt

from allskyhub_agent.detect.cloudmap import BANDS, CELLS, SECTORS, cell_of
from allskyhub_agent.detect.cloudmap import _moon_cells as moon_cells  # pyright: ignore[reportPrivateUsage]
from allskyhub_agent.process.flat import to_linear
from allskyhub_sky.astro import moon_illumination, moon_radec
from allskyhub_solve.solve import STARS_MAG5, Solution, alt_az, sidereal_deg

log = logging.getLogger(__name__)

F = npt.NDArray[np.float64]
Gray = npt.NDArray[np.uint8]
Mask = npt.NDArray[np.bool_]

APERTURE_PX = 3.5  # on a frame REFERENCE_WIDTH wide, scaled with the width
REFERENCE_WIDTH = 3840
SEARCH_PX = 4
RING_PX = (7.0, 11.0)
MAX_DIMMED = 2.5
MIN_STARS = 5
SATURATED = 250  # an aperture pixel at or above this: clipped
# The reference: clear, dark, moonless frames of the last 30 nights, 20 of them from 2.
FIT_SUN_DEG = -18.0
FIT_CLOUD = 0.05
MOON_LIT = 0.25
KEEP_NIGHTS = 30
MIN_FRAMES = 20
MIN_NIGHTS = 2
CLEAREST = 10.0  # percentile of the zero point: lower is brighter, so the clearest
MIN_FIT_STARS = 8  # per band, for a frame's fit


@cache
def _stars() -> tuple[F, F, F]:
    rows: list[list[float]] = json.loads(STARS_MAG5.read_text(encoding="utf-8"))["stars"]
    return (
        np.array([r[0] for r in rows]),
        np.array([r[1] for r in rows]),
        np.array([r[2] for r in rows]),
    )


@dataclass(frozen=True)
class Star:
    cell: int
    band: int
    catalogue: float
    inst: float | None  # None: no positive flux


def instrumental(flux: float, exposure_us: int, gain: float) -> float | None:
    """-2.5·log10 of the flux per second at gain 0 (gain in 0.1 dB, as for `sqm_mag`)."""
    if flux <= 0 or exposure_us <= 0:
        return None
    return -2.5 * math.log10(flux / (exposure_us / 1e6) / 10.0 ** (gain / 200.0))


def _offsets(radius: float) -> tuple[npt.NDArray[np.intp], npt.NDArray[np.intp]]:
    r = math.ceil(radius)
    ys, xs = np.mgrid[-r : r + 1, -r : r + 1]
    keep = xs * xs + ys * ys <= radius * radius
    return xs[keep], ys[keep]


class Aperture:
    """Aperture photometry on one frame (SPEC §6.3 `transparency_map`): linear values, the
    aperture scaled with the width, the background ring and the 4 px search."""

    def __init__(self, gray: Gray, srgb: bool = False) -> None:
        h, w = gray.shape
        self.gray = gray
        # Linear, in 8-bit units like the encoded values (a linear camera's stay as they are).
        self.img = to_linear(gray, srgb).astype(np.float64) * 255.0
        self.ap_x, self.ap_y = _offsets(APERTURE_PX * w / REFERENCE_WIDTH)
        rx, ry = _offsets(RING_PX[1])
        inner = rx * rx + ry * ry >= RING_PX[0] * RING_PX[0]
        self.rx, self.ry = rx[inner], ry[inner]
        self.margin = int(RING_PX[1]) + SEARCH_PX + 1
        self.size = (w, h)

    def inside(self, x: int, y: int) -> bool:
        w, h = self.size
        return self.margin <= x < w - self.margin and self.margin <= y < h - self.margin

    def flux(self, x: int, y: int) -> float | None:
        """The background-subtracted flux around the brightest pixel within 4 px of (x, y);
        None near the edge or when clipped (it would read too faint)."""
        found = self.measure(x, y)
        return None if found is None or found[1] else found[0]

    def measure(self, x: int, y: int) -> tuple[float, bool] | None:
        """(flux, clipped) as `flux`, also for a clipped point, whose flux is then a lower
        bound (SPEC §6.4 Transients: a saturated new light is bright); None near the edge."""
        if not self.inside(x, y):
            return None
        img = self.img
        box = img[y - SEARCH_PX : y + SEARCH_PX + 1, x - SEARCH_PX : x + SEARCH_PX + 1]
        dy, dx = divmod(int(np.argmax(box)), box.shape[1])
        cx, cy = x - SEARCH_PX + dx, y - SEARCH_PX + dy
        clipped = int(self.gray[cy + self.ap_y, cx + self.ap_x].max()) >= SATURATED
        background = float(np.median(img[cy + self.ry, cx + self.rx]))
        return float((img[cy + self.ap_y, cx + self.ap_x] - background).sum()), clipped


def measure_stars(
    sol: Solution,
    gray: Gray,
    sky: Mask,
    at: datetime,
    exposure_us: int,
    gain: float,
    lat: float,
    lon: float,
    srgb: bool = False,
) -> list[Star]:
    """The catalogue stars to mag 5 inside the cells and the sky mask, measured on linear
    values (``srgb``: the frame is sRGB-encoded, libcamera)."""
    w = gray.shape[1]
    scale = w / sol.width if sol.width else 1.0
    mid = at + timedelta(microseconds=exposure_us / 2)
    ra, dec, mag = _stars()
    alt, az = alt_az(ra, dec, sidereal_deg(mid, lon), lat)
    up = alt >= BANDS[0]
    alt, az, mag = alt[up], az[up], mag[up]
    px, py = sol.project(alt, az)
    px, py = px * scale, py * scale
    ap = Aperture(gray, srgb)
    out: list[Star] = []
    for i in range(alt.size):
        x, y = round(float(px[i])), round(float(py[i]))
        if not ap.inside(x, y) or not sky[y, x]:
            continue
        cell = cell_of(float(alt[i]), float(az[i]))
        if cell is None:
            continue
        flux = ap.flux(x, y)
        if flux is None:
            continue  # clipped: too faint on clear nights
        out.append(
            Star(cell, cell // SECTORS, float(mag[i]), instrumental(flux, exposure_us, gain))
        )
    return out


@dataclass(frozen=True)
class Fit:
    slope: float
    zp: tuple[float | None, float | None, float | None]


def fit_frame(stars: list[Star]) -> Fit | None:
    """inst = slope·catalogue + zp[band] by least squares over the frame's measured stars."""
    measured = [s for s in stars if s.inst is not None]
    bands = [
        b for b in range(len(BANDS) - 1) if sum(s.band == b for s in measured) >= MIN_FIT_STARS
    ]
    if not bands:
        return None
    rows = [s for s in measured if s.band in bands]
    a = np.zeros((len(rows), 1 + len(bands)))
    b = np.zeros(len(rows))
    for i, s in enumerate(rows):
        a[i, 0] = s.catalogue
        a[i, 1 + bands.index(s.band)] = 1.0
        b[i] = s.inst if s.inst is not None else 0.0
    sol, *_ = np.linalg.lstsq(a, b, rcond=None)
    zp: list[float | None] = [None, None, None]
    for k, band in enumerate(bands):
        zp[band] = float(sol[1 + k])
    return Fit(float(sol[0]), (zp[0], zp[1], zp[2]))


def cells(stars: list[Star], ref: Fit, moon: set[int]) -> list[float | None]:
    """The 24 cell values against the reference."""
    per: list[list[float]] = [[] for _ in range(CELLS)]
    for s in stars:
        zp = ref.zp[s.band]
        if zp is None:
            continue
        dimmed = MAX_DIMMED if s.inst is None else s.inst - ref.slope * s.catalogue - zp
        per[s.cell].append(min(MAX_DIMMED, max(0.0, dimmed)))
    return [
        round(float(np.median(v)), 2) if len(v) >= MIN_STARS and i not in moon else None
        for i, v in enumerate(per)
    ]


def overall(values: list[float | None]) -> float | None:
    """SPEC §6.3 `transparency`: the median of the non-null cells above 40° (bands 1, 2)."""
    above = [v for i, v in enumerate(values) if i >= SECTORS and v is not None]
    return round(float(np.median(above)), 2) if above else None


def _moon_up(at: datetime, lat: float, lon: float) -> bool:
    """A moon at least 25 % lit above the horizon (no reference frames then)."""
    if moon_illumination(at) < MOON_LIT:
        return False
    ra, dec = moon_radec(at)
    m_alt, _ = alt_az(np.array([ra]), np.array([dec]), sidereal_deg(at, lon), lat)
    return float(m_alt[0]) > 0.0


class Photometry:
    """The camera's photometric reference in `<data>/calibration/photometry.json` and the
    measurement of each frame against it."""

    def __init__(self, path: Path, camera: str, srgb: bool = False) -> None:
        self._path = path
        self._camera = camera
        self._srgb = srgb
        self._lock = threading.Lock()
        self._fits: list[dict[str, Any]] = []
        self._ref: Fit | None = None
        self._size: tuple[int, int] | None = None
        self._load()

    @property
    def reference(self) -> Fit | None:
        return self._ref

    @property
    def srgb(self) -> bool:
        return self._srgb

    def _load(self) -> None:
        try:
            body: dict[str, Any] = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if body.get("camera") != self._camera:
            return  # another camera or profile: start again
        self._fits = [f for f in body.get("fits") or [] if isinstance(f, dict)]
        width, height = body.get("width"), body.get("height")
        if isinstance(width, int) and isinstance(height, int):
            self._size = (width, height)
        slope, zp = body.get("slope"), body.get("zp")
        if isinstance(slope, int | float) and isinstance(zp, list) and len(zp) == 3:
            values = [float(z) if isinstance(z, int | float) else None for z in zp]
            self._ref = Fit(float(slope), (values[0], values[1], values[2]))

    def _save(self, now: datetime) -> None:
        ref = self._ref
        body = {
            "slope": ref.slope if ref else None,
            "zp": list(ref.zp) if ref else None,
            "frames": len(self._fits),
            "updated_at": now.isoformat(),
            "width": self._size[0] if self._size else None,
            "height": self._size[1] if self._size else None,
            "camera": self._camera,
            "fits": self._fits,
        }
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(body, separators=(",", ":")), encoding="utf-8")
            tmp.replace(self._path)
        except OSError:
            log.exception("photometric reference not saved")

    def _learn(self, fit: Fit, night: str, now: datetime) -> None:
        self._fits.append({"night": night, "slope": fit.slope, "zp": list(fit.zp)})
        nights = sorted({str(f["night"]) for f in self._fits})[-KEEP_NIGHTS:]
        self._fits = [f for f in self._fits if str(f["night"]) in nights]
        if len(self._fits) >= MIN_FRAMES and len(nights) >= MIN_NIGHTS:
            zp: list[float | None] = []
            for band in range(len(BANDS) - 1):
                values = [f["zp"][band] for f in self._fits if f["zp"][band] is not None]
                zp.append(float(np.percentile(values, CLEAREST)) if values else None)
            slope = float(np.median([f["slope"] for f in self._fits]))
            self._ref = Fit(slope, (zp[0], zp[1], zp[2]))
        self._save(now)

    def measure(
        self,
        sol: Solution,
        gray: Gray,
        sky: Mask,
        at: datetime,
        night: str,
        exposure_us: int,
        gain: float,
        sun_deg: float,
        cloud_cover: float | None,
        lat: float,
        lon: float,
    ) -> tuple[list[float | None], float | None] | None:
        """The map and the overall value of a frame, None without a reference; a clear,
        dark, moonless frame also goes into the reference."""
        h, w = gray.shape
        stars = measure_stars(sol, gray, sky, at, exposure_us, gain, lat, lon, self._srgb)
        mid = at + timedelta(microseconds=exposure_us / 2)
        with self._lock:
            if self._size is not None and self._size != (w, h):
                # Another frame size: start again (SPEC §6.3).
                self._fits, self._ref = [], None
            self._size = (w, h)
            if (
                sun_deg <= FIT_SUN_DEG
                and cloud_cover is not None
                and cloud_cover <= FIT_CLOUD
                and not _moon_up(mid, lat, lon)
                and (fit := fit_frame(stars)) is not None
            ):
                self._learn(fit, night, at)
            ref = self._ref
        if ref is None:
            return None
        values = cells(stars, ref, moon_cells(mid, lat, lon))
        return values, overall(values)

    def reset(self) -> None:
        """A new orientation of another frame size or another camera starts again."""
        with self._lock:
            self._fits, self._ref, self._size = [], None, None
