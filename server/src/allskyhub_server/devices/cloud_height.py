"""Cloud base height from two cameras (roadmap N10): the measurement itself, without the
database (devices/cloud_pairs.py fetches the frames and keeps the results).

Both cameras' frames are projected onto one flat plane at a reference height ``ref`` above
the pair's midpoint, with their plate solves (SPEC §4.8). A flat cloud layer at height
``h`` then looks the same in both projections, only moved along the baseline by
``b·(1 - ref/h)``: the pattern each camera casts onto the plane is the layer scaled by
``ref/h`` around the camera's foot point, and the two foot points are a baseline apart.
So every small patch of camera A's projection is searched for along that line in camera
B's projection (normalised cross-correlation after a high-pass, so the different
brightness and colour of two cameras does not matter); where it fits best gives the
directions from both cameras, and the two rays give the height and how close they meet.

Clouds move while the two cameras take their frames at slightly different times. Two
frames of camera A show how far each patch moves per second on the plane; camera A's
patch is moved by that much to camera B's capture time before it is searched for.

Heights are above the mean ground of the two cameras (their ``elevation_m``). The error
of a patch comes from the plate solves' error: an angle error moves a point on a cloud
base by ``range·sigma/sin(alt)``, which the baseline turns into a height error.
"""

from __future__ import annotations

# numpy's stubs leave many results "partially unknown" for pyright strict (as in
# allskyhub_detect and allskyhub_solve).
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
import math
from dataclasses import dataclass, field

import numpy as np
import numpy.typing as npt

from allskyhub_protocol import Lens
from allskyhub_server.devices import triangulation

Array = npt.NDArray[np.float64]
Image = npt.NDArray[np.float32]

MIN_BASELINE_KM, MAX_BASELINE_KM = 2.0, 30.0
# Cloud bases between fog and the highest cirrus.
MIN_HEIGHT_KM, MAX_HEIGHT_KM = 0.2, 12.0
# Patches closer to a camera's horizon are too distorted (and often trees or houses).
MAX_ZENITH_DEG = 75.0
# The plane's pixel is this part of the reference height (about 0.5° seen from below).
SPACING = 0.008
PATCH = 40  # pixels of the plane, a patch is PATCH x PATCH
STEP = 24  # distance between patch centres
# Wrong orientation by a few tenths of a degree and a wind estimate that is a little off
# move the match across the baseline; more than this is not the same cloud.
ACROSS = 6
# Clouds faster than this (m/s) on the plane are not searched for.
MAX_WIND_MS = 40.0
FLOW_MAX = 80  # pixels
MIN_SCORE = 0.6  # normalised cross-correlation of a match
# The two rays of one cloud patch pass this close (as an angle seen from the cameras) plus
# the plate solves' error; a wrong match on another cloud misses by much more.
MAX_MISS_DEG = 0.5
MIN_MARGIN = 0.08  # over the best other place along the line: no repeating pattern
MIN_TEXTURE = 1.5  # grey levels (0..255) of the high-passed patch: no blue sky or flat grey
MIN_VALID = 0.9  # part of a patch that both frames must cover
BLUR = 15  # box size of the high-pass
# The longest time between the two cameras' frames that can be bridged with the wind.
MAX_DT_S = 120.0
MIN_PATCHES = 6
LAYER_WIDTH = 0.08  # patches within this part of a height belong to one layer


@dataclass(frozen=True)
class Camera:
    lat: float
    lon: float
    height_km: float  # of the camera above sea level
    lens: Lens
    north_deg: float
    mirrored: bool
    sigma_deg: float = triangulation.DEFAULT_SIGMA_DEG


@dataclass(frozen=True)
class Shot:
    """A frame as grey values (any size of the frame the lens was solved on) and its time
    in seconds (any common origin)."""

    image: Image
    t: float


@dataclass(frozen=True)
class Patch:
    height_km: float  # above the mean ground of the two cameras
    sigma_km: float
    score: float
    a_az: float
    a_alt: float
    b_az: float
    b_alt: float
    miss_km: float  # how close the two rays pass


@dataclass(frozen=True)
class Layer:
    height_km: float  # median of its patches
    spread_km: float  # half the range of the middle half
    patches: int


@dataclass
class Result:
    status: str  # "ok", "no_texture", "no_match", "too_far_apart_in_time"
    patches: list[Patch] = field(default_factory=lambda: list[Patch]())
    layers: list[Layer] = field(default_factory=lambda: list[Layer]())  # lowest first
    tried: int = 0  # patches with enough structure

    @property
    def height_km(self) -> float | None:
        """The cloud base: the lowest layer."""
        return self.layers[0].height_km if self.layers else None

    @property
    def spread_km(self) -> float | None:
        return self.layers[0].spread_km if self.layers else None


def layers(heights: list[float]) -> list[Layer]:
    """Groups of patches at one height. Patches of one cloud layer agree to a few per cent;
    wrong matches scatter. The biggest group first, then the next among the rest, each with
    at least ``MIN_PATCHES`` and a quarter of all patches."""
    rest = sorted(heights)
    found: list[Layer] = []
    while rest:
        arr = np.array(rest)
        counts = [int((np.abs(arr - h) <= LAYER_WIDTH * h).sum()) for h in rest]
        best = int(np.argmax(counts))
        centre = rest[best]
        members = arr[np.abs(arr - centre) <= LAYER_WIDTH * centre]
        if len(members) < max(MIN_PATCHES, len(heights) / 4):
            break
        q1, q2, q3 = np.percentile(members, [25, 50, 75])
        found.append(Layer(round(float(q2), 3), round(float(q3 - q1) / 2, 3), len(members)))
        rest = [h for h in rest if abs(h - centre) > LAYER_WIDTH * centre]
    return sorted(found, key=lambda layer: layer.height_km)


# --- geometry ------------------------------------------------------------------------------


def _enu_matrix(lat: float, lon: float) -> Array:
    """Rows: east, north, up in ECEF."""
    la, lo = math.radians(lat), math.radians(lon)
    return np.array([
        [-math.sin(lo), math.cos(lo), 0.0],
        [-math.sin(la) * math.cos(lo), -math.sin(la) * math.sin(lo), math.cos(la)],
        [math.cos(la) * math.cos(lo), math.cos(la) * math.sin(lo), math.sin(la)],
    ])  # fmt: skip


def _tilt_matrix(lens: Lens) -> Array:
    """SPEC §4.8 step 1 (allskyhub_sky.tilt) as a matrix on (east, north, up)."""
    te, tn = lens.tilt_east_deg, lens.tilt_north_deg
    tau = math.radians(math.hypot(te, tn))
    if tau < 1e-14:
        return np.eye(3)
    phi = math.atan2(te, tn)
    k = np.array([math.cos(phi), -math.sin(phi), 0.0])  # axis x up, normalised
    kx = np.array([[0.0, -k[2], k[1]], [k[2], 0.0, -k[0]], [-k[1], k[0], 0.0]])
    c, s = math.cos(tau), math.sin(tau)
    return c * np.eye(3) + s * kx + (1 - c) * np.outer(k, k)


class Frame:
    """A camera in the plane's coordinates: x along the baseline from A to B, y to its
    left, z up, in km, origin on the ground at the midpoint of the pair."""

    def __init__(self, a: Camera, b: Camera) -> None:
        self.mid_lat, self.mid_lon = (a.lat + b.lat) / 2, (a.lon + b.lon) / 2
        self.origin = np.array(triangulation.ecef(self.mid_lat, self.mid_lon, 0.0))
        enu = _enu_matrix(self.mid_lat, self.mid_lon)
        pa = enu @ (np.array(triangulation.ecef(a.lat, a.lon, a.height_km)) - self.origin)
        pb = enu @ (np.array(triangulation.ecef(b.lat, b.lon, b.height_km)) - self.origin)
        u = (pb - pa)[:2]
        self.baseline_km = float(np.hypot(*u))
        u = u / self.baseline_km
        # Rows: x, y, z of the plane in the midpoint's east, north, up.
        self.axes = np.array([[u[0], u[1], 0.0], [-u[1], u[0], 0.0], [0.0, 0.0, 1.0]])
        self.to_ecef = enu.T @ self.axes.T  # plane vector → ECEF vector
        self.ground_km = (a.height_km + b.height_km) / 2
        self.pos = {"a": self.axes @ pa, "b": self.axes @ pb}
        self.cams = {"a": a, "b": b}
        # Plane direction → the camera's tilted (east, north, up).
        self.turn = {
            k: _tilt_matrix(c.lens) @ _enu_matrix(c.lat, c.lon) @ self.to_ecef
            for k, c in self.cams.items()
        }

    def directions(self, key: str, vec: Array) -> tuple[Array, Array]:
        """(alt, az) in degrees, untilted, of plane vectors ``vec`` (..., 3) seen from the
        camera."""
        enu = vec @ (_enu_matrix(self.cams[key].lat, self.cams[key].lon) @ self.to_ecef).T
        horiz = np.hypot(enu[..., 0], enu[..., 1])
        alt = np.degrees(np.arctan2(enu[..., 2], horiz))
        az = np.degrees(np.arctan2(enu[..., 0], enu[..., 1])) % 360.0
        return alt, az

    def pixels(self, key: str, vec: Array, width: int, height: int) -> tuple[Array, Array, Array]:
        """Pixel x, y in a frame of ``width`` x ``height`` (SPEC §4.8, the same as
        allskyhub_sky.project) and the zenith angle, of plane vectors (..., 3)."""
        cam = self.cams[key]
        lens = cam.lens
        w = vec @ self.turn[key].T
        norm = np.linalg.norm(w, axis=-1)
        alt = np.degrees(np.arcsin(np.clip(w[..., 2] / norm, -1.0, 1.0)))
        az = np.degrees(np.arctan2(w[..., 0], w[..., 1]))
        t = (90.0 - alt) / 90.0
        r = lens.a1 * t + lens.a3 * t**3
        ang = np.radians(cam.north_deg - az if cam.mirrored else cam.north_deg + az)
        sx, sy = width / lens.width, height / lens.height
        return (lens.cx + r * np.sin(ang)) * sx, (lens.cy - r * np.cos(ang)) * sy, 90.0 - alt

    def point_ecef(self, p: Array) -> Array:
        return self.origin + self.to_ecef @ p

    def height(self, p: Array) -> float:
        """Height of a plane point above the mean ground, along the local vertical."""
        _, _, h = _geodetic(self.point_ecef(p))
        return h - self.ground_km


def _geodetic(x: Array) -> tuple[float, float, float]:
    """ECEF (km) → latitude, longitude (degrees), height above the ellipsoid (km)."""
    a, e2 = triangulation.A, triangulation.E2
    lon = math.atan2(x[1], x[0])
    p = math.hypot(x[0], x[1])
    lat = math.atan2(x[2], p * (1 - e2))
    h = 0.0
    for _ in range(5):
        n = a / math.sqrt(1 - e2 * math.sin(lat) ** 2)
        h = p / math.cos(lat) - n
        lat = math.atan2(x[2], p * (1 - e2 * n / (n + h)))
    return math.degrees(lat), math.degrees(lon), h


# --- images on the plane -------------------------------------------------------------------


def _bilinear(image: Image, x: Array, y: Array) -> Array:
    h, w = image.shape
    inside = (x >= 0) & (y >= 0) & (x <= w - 1) & (y <= h - 1) & np.isfinite(x) & np.isfinite(y)
    xc = np.where(inside, x, 0.0)
    yc = np.where(inside, y, 0.0)
    x0 = np.minimum(np.floor(xc).astype(np.intp), w - 2)
    y0 = np.minimum(np.floor(yc).astype(np.intp), h - 2)
    fx, fy = xc - x0, yc - y0
    img = image.astype(np.float64)
    top = img[y0, x0] * (1 - fx) + img[y0, x0 + 1] * fx
    bottom = img[y0 + 1, x0] * (1 - fx) + img[y0 + 1, x0 + 1] * fx
    out = top * (1 - fy) + bottom * fy
    return np.where(inside, out, np.nan)


def _box(values: Array, size: int) -> tuple[Array, Array]:
    """Sum of finite values and their count in a size x size box around each pixel."""
    finite = np.isfinite(values)
    v = np.where(finite, values, 0.0)
    half = size // 2

    def boxed(a: Array) -> Array:
        padded = np.zeros((a.shape[0] + size, a.shape[1] + size))
        padded[half + 1 : half + 1 + a.shape[0], half + 1 : half + 1 + a.shape[1]] = a
        c = padded.cumsum(0).cumsum(1)
        return c[size:, size:] - c[:-size, size:] - c[size:, :-size] + c[:-size, :-size]

    return boxed(v), boxed(finite.astype(np.float64))


def high_pass(values: Array) -> Array:
    """The image minus its local mean: sky gradients and the two cameras' different
    brightness drop out, cloud edges stay."""
    total, count = _box(values, BLUR)
    with np.errstate(invalid="ignore", divide="ignore"):
        mean = total / count
    return values - mean


@dataclass(frozen=True)
class Grid:
    ref_km: float  # height of the plane above the midpoint
    x0: float
    y0: float
    spacing: float
    nx: int
    ny: int

    def coords(self) -> Array:
        xs = self.x0 + np.arange(self.nx) * self.spacing
        ys = self.y0 + np.arange(self.ny) * self.spacing
        out = np.empty((self.ny, self.nx, 3))
        out[..., 0] = xs[None, :]
        out[..., 1] = ys[:, None]
        out[..., 2] = self.ref_km
        return out

    def point(self, col: float, row: float) -> Array:
        return np.array([self.x0 + col * self.spacing, self.y0 + row * self.spacing, self.ref_km])


def grid(frame: Frame) -> Grid:
    """The plane: low enough to keep the image fine for a long baseline, high enough to
    keep the grid small."""
    b = frame.baseline_km
    ref = min(5.0, max(0.7, b / 6))
    reach = ref * math.tan(math.radians(MAX_ZENITH_DEG))
    xa, xb = frame.pos["a"][0], frame.pos["b"][0]
    spacing = SPACING * ref
    x0, x1 = min(xa, xb) - reach, max(xa, xb) + reach
    nx = math.ceil((x1 - x0) / spacing) + 1
    ny = math.ceil(2 * reach / spacing) + 1
    return Grid(ref, x0, -reach, spacing, nx, ny)


def project(frame: Frame, key: str, shot: Shot, g: Grid) -> Array:
    """The frame on the plane, high-passed; NaN where the camera does not see the plane
    (outside the frame, near the horizon)."""
    image = shot.image
    height, width = image.shape
    lens = frame.cams[key].lens
    vec = g.coords() - frame.pos[key]
    px, py, zenith = frame.pixels(key, vec, width, height)
    # Fold neighbouring pixels together down to about the plane's resolution, so the
    # plane does not pick single noisy pixels.
    deg_per_px = 90.0 / max(lens.a1 * width / lens.width, 1.0)
    factor = max(1, int(0.3 / deg_per_px))
    if factor > 1:
        h, w = (height // factor) * factor, (width // factor) * factor
        image = image[:h, :w].reshape(h // factor, factor, w // factor, factor).mean(axis=(1, 3))
        px, py = (px + 0.5) / factor - 0.5, (py + 0.5) / factor - 0.5
    values = _bilinear(image.astype(np.float32), px, py)
    values[zenith > MAX_ZENITH_DEG] = np.nan
    return high_pass(values)


# --- matching -----------------------------------------------------------------------------


def _fast(n: int) -> int:
    """The next length >= n made of 2, 3 and 5 only, which the FFT does fast."""
    while True:
        m = n
        for p in (2, 3, 5):
            while m % p == 0:
                m //= p
        if m == 1:
            return n
        n += 1


def ncc(template: Array, region: Array) -> Array:
    """Normalised cross-correlation of ``template`` at every place inside ``region``
    ("valid"); NaN in the region counts as 0 after its local mean, places with little
    valid area get -1."""
    th, tw = template.shape
    rh, rw = region.shape
    if rh < th or rw < tw:
        return np.full((0, 0), -1.0)
    t = template - template.mean()
    tn = math.sqrt(float((t * t).sum()))
    finite = np.isfinite(region)
    r = np.where(finite, region, 0.0)
    shape = (_fast(rh + th), _fast(rw + tw))
    f = np.fft.rfft2(r, shape)
    k = np.fft.rfft2(t[::-1, ::-1], shape)
    corr = np.fft.irfft2(f * k, shape)[th - 1 : rh, tw - 1 : rw]

    def window(a: Array) -> Array:
        c = np.zeros((rh + 1, rw + 1))
        c[1:, 1:] = a.cumsum(0).cumsum(1)
        return c[th:, tw:] - c[:-th, tw:] - c[th:, :-tw] + c[:-th, :-tw]

    n = window(finite.astype(np.float64))
    s1 = window(r)
    s2 = window(r * r)
    with np.errstate(invalid="ignore", divide="ignore"):
        var = s2 - s1 * s1 / np.maximum(n, 1)
        out = corr / (np.sqrt(np.maximum(var, 0)) * tn)
    out[(n < MIN_VALID * th * tw) | ~np.isfinite(out)] = -1.0
    return out


def _peak(scores: Array) -> tuple[float, float, float]:
    """(row, col) of the best score with a parabola through its neighbours, and the score."""
    row, col = np.unravel_index(int(np.argmax(scores)), scores.shape)
    best = float(scores[row, col])

    def sub(m: float, c: float, p: float) -> float:
        d = m - 2 * c + p
        return 0.0 if d >= 0 else max(-0.5, min(0.5, 0.5 * (m - p) / d))

    dr = (
        sub(scores[row - 1, col], best, scores[row + 1, col])
        if 0 < row < scores.shape[0] - 1
        else 0
    )
    dc = (
        sub(scores[row, col - 1], best, scores[row, col + 1])
        if 0 < col < scores.shape[1] - 1
        else 0
    )
    return float(row) + dr, float(col) + dc, best


def _second(scores: Array, row: float, col: float) -> float:
    """The best score away from the peak (more than half a patch along the line)."""
    cols = np.arange(scores.shape[1])
    away = np.abs(cols - col) > PATCH / 2
    if not away.any():
        return -1.0
    del row
    return float(scores[:, away].max())


def _cut(plane: Array, row0: int, row1: int, col0: int, col1: int) -> tuple[Array, int, int]:
    """Part of ``plane``, clipped to it; returns where it starts."""
    r0, c0 = max(row0, 0), max(col0, 0)
    r1, c1 = min(row1, plane.shape[0]), min(col1, plane.shape[1])
    part = plane[r0:r1, c0:c1]
    # Columns where the camera sees nothing cost time and find nothing.
    seen = np.flatnonzero(np.isfinite(part).any(axis=0))
    if seen.size == 0:
        return part[:, :0], r0, c0
    return part[:, seen[0] : seen[-1] + 1], r0, c0 + int(seen[0])


def _flow(template: Array, second: Array, row: int, col: int, dt_s: float, g: Grid) -> Array | None:
    """How far the patch at (row, col) moves per second, in plane pixels (dx, dy); None
    when the second frame shows no matching patch."""
    if abs(dt_s) < 0.5:
        return None
    reach = min(
        FLOW_MAX, math.ceil(MAX_WIND_MS / 1000 * abs(dt_s) * g.ref_km / MIN_HEIGHT_KM / g.spacing)
    )
    region, r0, c0 = _cut(
        second, row - reach, row + PATCH + reach, col - reach, col + PATCH + reach
    )
    scores = ncc(template, region)
    if scores.size == 0:
        return None
    pr, pc, best = _peak(scores)
    if best < MIN_SCORE:
        return None
    return np.array([(c0 + pc - col) / dt_s, (r0 + pr - row) / dt_s])


def _back(
    pa: Array,
    pb: Array,
    found: tuple[float, float],
    start: tuple[int, int],
    shift: Array,
    span: tuple[float, float],
) -> bool:
    """The other way round: B's patch searched for in A along the same line must land
    where A's patch was. A match on another cloud that only happens to look alike rarely
    does."""
    row_b, col_b = round(found[0]), round(found[1])
    template = pb[row_b : row_b + PATCH, col_b : col_b + PATCH]
    finite = np.isfinite(template)
    if template.shape != (PATCH, PATCH) or finite.mean() < MIN_VALID:
        return False
    template = np.where(finite, template, 0.0)
    lo, hi = span
    r0 = round(row_b - shift[1]) - ACROSS
    c0 = math.floor(col_b - shift[0] - hi)
    c1 = math.ceil(col_b - shift[0] - lo) + PATCH
    region, rr, cc = _cut(pa, r0, r0 + PATCH + 2 * ACROSS, c0, c1)
    scores = ncc(template, region)
    if scores.size == 0:
        return False
    pr, pc, best = _peak(scores)
    del best
    return abs(rr + pr - start[0]) <= 2 and abs(cc + pc - start[1]) <= 2


def _rays(frame: Frame, pa: Array, pb: Array) -> tuple[Array, float]:
    """The point nearest to both rays (camera A through plane point ``pa``, B through
    ``pb``) and how far apart they pass."""
    oa, ob = frame.pos["a"], frame.pos["b"]
    da, db = pa - oa, pb - ob
    da, db = da / np.linalg.norm(da), db / np.linalg.norm(db)
    w = oa - ob
    a, b, c = 1.0, float(da @ db), 1.0
    d, e = float(da @ w), float(db @ w)
    den = a * c - b * b
    if den < 1e-12:
        return (oa + ob) / 2, math.inf
    s = (b * e - c * d) / den
    t = (a * e - b * d) / den
    qa, qb = oa + s * da, ob + t * db
    return (qa + qb) / 2, float(np.linalg.norm(qa - qb))


def _sigma(frame: Frame, point: Array, height: float) -> float:
    """Height error from the plate solves' angle errors (one sigma, km)."""
    total = 0.0
    for key, cam in frame.cams.items():
        v = point - frame.pos[key]
        rng = float(np.linalg.norm(v))
        alt = math.asin(max(1e-3, min(1.0, v[2] / rng)))
        total += (rng * math.radians(cam.sigma_deg) / math.sin(alt)) ** 2
    return height / frame.baseline_km * math.sqrt(total)


def measure(a: Camera, b: Camera, a1: Shot, a2: Shot | None, b1: Shot) -> Result:
    """The cloud base as seen by A (frames ``a1``, ``a2``) and B (``b1``): one height per
    patch of A's projection that B shows too. ``a2`` gives the clouds' motion; without it
    the frames must be nearly simultaneous."""
    frame = Frame(a, b)
    dt_ab = b1.t - a1.t
    if abs(dt_ab) > MAX_DT_S or (a2 is None and abs(dt_ab) > 2.0):
        return Result("too_far_apart_in_time")
    g = grid(frame)
    pa1 = project(frame, "a", a1, g)
    pa2 = project(frame, "a", a2, g) if a2 is not None else None
    pb = project(frame, "b", b1, g)
    base_px = frame.baseline_km / g.spacing
    # Where along the line a height lands: x_B - x_A = b·(1 - ref/h) (the plane is ref
    # above the midpoint; the cameras' own height above it changes this only a little).
    lo = base_px * (1 - g.ref_km / MIN_HEIGHT_KM)
    hi = base_px * (1 - g.ref_km / MAX_HEIGHT_KM)
    result = Result("no_texture")
    for row in range(0, g.ny - PATCH, STEP):
        for col in range(0, g.nx - PATCH, STEP):
            template = pa1[row : row + PATCH, col : col + PATCH]
            finite = np.isfinite(template)
            if finite.mean() < MIN_VALID:
                continue
            filled = np.where(finite, template, 0.0)
            if float(filled[finite].std()) < MIN_TEXTURE:
                continue
            result.tried += 1
            shift = np.zeros(2)
            if a2 is not None and pa2 is not None and abs(dt_ab) > 0.5:
                v = _flow(filled, pa2, row, col, a2.t - a1.t, g)
                if v is None:
                    continue
                shift = v * dt_ab
            r0 = round(row + shift[1]) - ACROSS
            c0 = math.floor(col + shift[0] + lo)
            c1 = math.ceil(col + shift[0] + hi) + PATCH
            region, rr, cc = _cut(pb, r0, r0 + PATCH + 2 * ACROSS, c0, c1)
            scores = ncc(filled, region)
            if scores.size == 0:
                continue
            pr, pc, best = _peak(scores)
            if best < MIN_SCORE or best - _second(scores, pr, pc) < MIN_MARGIN:
                continue
            if not _back(pa1, pb, (rr + pr, cc + pc), (row, col), shift, (lo, hi)):
                continue
            # Plane points: A's patch centre at A's time, B's match moved back to A's time.
            centre = (PATCH - 1) / 2
            qa = g.point(col + centre, row + centre)
            qb = g.point(cc + pc + centre - shift[0], rr + pr + centre - shift[1])
            point, miss = _rays(frame, qa, qb)
            height = frame.height(point)
            if not MIN_HEIGHT_KM <= height <= MAX_HEIGHT_KM:
                continue
            ranges = [float(np.linalg.norm(point - frame.pos[k])) for k in ("a", "b")]
            allowed = MAX_MISS_DEG + 2 * (a.sigma_deg + b.sigma_deg)
            if math.degrees(miss / min(ranges)) > allowed:
                continue
            a_alt, a_az = frame.directions("a", point - frame.pos["a"])
            b_alt, b_az = frame.directions("b", point - frame.pos["b"])
            if min(float(a_alt), float(b_alt)) < 90.0 - MAX_ZENITH_DEG:
                continue
            result.patches.append(
                Patch(
                    height_km=round(height, 3),
                    sigma_km=round(_sigma(frame, point, height), 3),
                    score=round(best, 3),
                    a_az=round(float(a_az), 1),
                    a_alt=round(float(a_alt), 1),
                    b_az=round(float(b_az), 1),
                    b_alt=round(float(b_alt), 1),
                    miss_km=round(miss, 3),
                )
            )
    result.layers = layers([p.height_km for p in result.patches])
    if result.layers:
        result.status = "ok"
    elif result.tried:
        result.status = "no_match"
    return result
