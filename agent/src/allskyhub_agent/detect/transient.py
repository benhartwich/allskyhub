"""New points of light fixed among the stars: a nova, a bright comet's head (SPEC §6.4
Transients, roadmap L27).

On each measured night frame (sun ≤ -15°, an orientation, the photometric reference of
`transparency_map` and a trusted clock) the detected stars above 20° and at least 50 px
inside the sky mask's edge get a magnitude from the reference. One of magnitude 3.5 or
brighter (3.0 `low`, 4.0 `high`) with nothing known within 0.5° (a Hipparcos star to
Vmag 7.0, which holds every Hipparcos variable with Hpmax 4.0 or brighter, a planet
Mercury to Saturn, the moon) is a candidate. The same place on the sky (within 0.3°)
found in 10 frames over at least 20 minutes of one night becomes a `transient` event: the
sky turns 5° meanwhile, so a hot pixel or a lamp, fixed in the image, never stays with
the stars, and a satellite or an aircraft moves on. At most 3 a night; an event is
resent as more frames find it and ends (`ongoing` false) after 30 minutes without it.
"""

# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import cache

import cv2
import numpy as np
import numpy.typing as npt

from allskyhub_agent.detect.cloudmap import BANDS
from allskyhub_agent.detect.transparency import Aperture, Fit, instrumental
from allskyhub_protocol import FrameInfo
from allskyhub_sky.astro import moon_radec
from allskyhub_sky.objects import planet_radec
from allskyhub_solve.solve import STARS_MAG7, Solution, sidereal_deg

F = npt.NDArray[np.float64]
Gray = npt.NDArray[np.uint8]
Mask = npt.NDArray[np.bool_]
Points = npt.NDArray[np.intp]

MAX_SUN_DEG = -15.0
MIN_ALT = 20.0
EDGE_PX = 50
LIMITS = {"low": 3.0, "normal": 3.5, "high": 4.0}  # setting detect_transient
VETO_DEG = 0.5
SAME_DEG = 0.3
MIN_FRAMES = 10
MIN_SPAN = timedelta(minutes=20)
GAP = timedelta(minutes=30)
PER_NIGHT = 3
RESEND_FRAMES = 5  # an event is sent again after this many more frames
CROP_PX = 300
PLANETS = ("mercury", "venus", "mars", "jupiter", "saturn")
# Only with an orientation this good (allsky's review of #571): the veto is 0.5°, and a
# known star a poor fit puts further off would become a "new" one. The pooled refit (R9)
# reaches it as a rule. Near it, the veto grows to three times the orientation's error.
MAX_RMS_DEG = 0.2
VETO_RMS = 3.0


def unit(ra_deg: F, dec_deg: F) -> F:
    ra, dec = np.radians(ra_deg), np.radians(dec_deg)
    out = np.empty((ra.size, 3))
    out[:, 0] = np.cos(dec) * np.cos(ra)
    out[:, 1] = np.cos(dec) * np.sin(ra)
    out[:, 2] = np.sin(dec)
    return out


@cache
def _known() -> F:
    """Unit vectors of the Hipparcos stars to Vmag 7.0 (J2000)."""
    rows: list[list[float]] = json.loads(STARS_MAG7.read_text(encoding="utf-8"))["stars"]
    return unit(np.array([r[0] for r in rows]), np.array([r[1] for r in rows]))


def radec(alt_deg: float, az_deg: float, lst_deg: float, lat_deg: float) -> tuple[float, float]:
    """(ra, dec) in degrees of a direction (altitude, azimuth from north over east)."""
    alt, az, lat = math.radians(alt_deg), math.radians(az_deg), math.radians(lat_deg)
    sin_dec = math.sin(alt) * math.sin(lat) + math.cos(alt) * math.cos(lat) * math.cos(az)
    dec = math.asin(max(-1.0, min(1.0, sin_dec)))
    ha = math.atan2(
        -math.sin(az) * math.cos(alt),
        math.sin(alt) * math.cos(lat) - math.cos(alt) * math.sin(lat) * math.cos(az),
    )
    return (lst_deg - math.degrees(ha)) % 360.0, math.degrees(dec)


def separation(ra1: float, dec1: float, ra2: float, dec2: float) -> float:
    r = math.radians
    c = math.sin(r(dec1)) * math.sin(r(dec2)) + math.cos(r(dec1)) * math.cos(r(dec2)) * math.cos(
        r(ra1 - ra2)
    )
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


def vetoed(ra: float, dec: float, at: datetime, rms_deg: float = 0.0) -> bool:
    """Something known within 0.5° (or three times the orientation's error): a catalogue
    star, a planet, the moon."""
    radius = max(VETO_DEG, VETO_RMS * rms_deg)
    v = unit(np.array([ra]), np.array([dec]))[0]
    if float((_known() @ v).max()) >= math.cos(math.radians(radius)):
        return True
    bodies = [planet_radec(p, at) for p in PLANETS] + [moon_radec(at)]
    # The moon's disc is half a degree itself: its whole glow is vetoed.
    return any(separation(ra, dec, b_ra, b_dec) <= radius + (0.5 if i == len(PLANETS) else 0.0)
               for i, (b_ra, b_dec) in enumerate(bodies))  # fmt: skip


@dataclass(frozen=True)
class Candidate:
    ra: float
    dec: float
    mag: float  # for a clipped point the faint end: it is brighter
    x: int
    y: int
    alt: float
    az: float
    clipped: bool = False


@dataclass
class Track:
    ra: float
    dec: float
    hits: list[tuple[FrameInfo, Candidate]] = field(default_factory=list)
    event_id: str | None = None
    image_rev: int = 0
    sent_frames: int = 0
    ongoing: bool = True
    picture_frame: str | None = None
    window: tuple[int, int, int, int] | None = None  # the picture's crop in its frame
    promoted: bool = False

    @property
    def first(self) -> datetime:
        return self.hits[0][0].captured_at

    @property
    def last(self) -> datetime:
        return self.hits[-1][0].captured_at

    @property
    def best(self) -> tuple[FrameInfo, Candidate]:
        """The brightest sighting: the picture's frame."""
        return min(self.hits, key=lambda h: h[1].mag)

    def add(self, frame: FrameInfo, c: Candidate) -> None:
        self.hits.append((frame, c))
        v = unit(np.array([h[1].ra for h in self.hits]), np.array([h[1].dec for h in self.hits]))
        m = v.mean(axis=0)
        self.ra = math.degrees(math.atan2(float(m[1]), float(m[0]))) % 360.0
        self.dec = math.degrees(math.asin(float(m[2]) / float(np.linalg.norm(m))))


@dataclass(frozen=True)
class TransientUpdate:
    track: Track
    picture_changed: bool


class TransientDetector:
    def __init__(self, level: str = "normal") -> None:
        self._limit = LIMITS.get(level, LIMITS["normal"])
        self._night: str | None = None
        self._tracks: list[Track] = []
        self._events = 0
        self._edge: tuple[tuple[int, int], int, Mask] | None = None

    def _inner(self, mask: Mask) -> Mask:
        """The sky at least EDGE_PX inside the mask's edge (cached per mask)."""
        key = (mask.shape[0], mask.shape[1])
        if self._edge is None or self._edge[0] != key or self._edge[1] != id(mask):
            dist = cv2.distanceTransform(mask.astype(np.uint8), cv2.DIST_L2, 5)
            self._edge = (key, id(mask), np.asarray(dist >= EDGE_PX))
        return self._edge[2]

    def candidates(
        self,
        frame: FrameInfo,
        gray: Gray,
        mask: Mask,
        xs: Points,
        ys: Points,
        sol: Solution,
        ref: Fit,
        lat: float,
        lon: float,
        srgb: bool = False,
    ) -> list[Candidate]:
        if sol.rms_deg > MAX_RMS_DEG:
            return []  # too rough to tell a new star from a known one
        h, w = gray.shape
        scale = w / sol.width if sol.width else 1.0
        inner = self._inner(mask)
        ap = Aperture(gray, srgb)
        mid = frame.captured_at + timedelta(microseconds=frame.exposure_us / 2)
        lst = sidereal_deg(mid, lon)
        seen: set[int] = set()
        out: list[Candidate] = []
        for x, y in zip(xs.tolist(), ys.tolist(), strict=True):
            cell = (y // 10) * 1_000_003 + x // 10  # one point per 10 px cell
            if cell in seen or not (0 <= x < w and 0 <= y < h) or not inner[y, x]:
                continue
            seen.add(cell)
            alt_a, az_a = sol.unproject(np.array([x / scale]), np.array([y / scale]))
            alt, az = float(alt_a[0]), float(az_a[0]) % 360.0
            if alt < MIN_ALT:
                continue
            band = next((i for i in range(len(BANDS) - 1) if alt < BANDS[i + 1]), 2)
            zp = ref.zp[band]
            measured = ap.measure(x, y)
            if measured is None:
                continue
            flux, clipped = measured
            inst = instrumental(flux, frame.exposure_us, frame.gain)
            if zp is None or inst is None or ref.slope <= 0:
                continue
            # A clipped point reads too faint: its magnitude is a bound, and it is bright.
            mag = (inst - zp) / ref.slope
            if mag > self._limit and not clipped:
                continue
            ra, dec = radec(alt, az, lst, lat)
            if any(separation(ra, dec, c.ra, c.dec) < SAME_DEG for c in out):
                continue  # the same point found twice
            if vetoed(ra, dec, mid, sol.rms_deg):
                continue
            out.append(
                Candidate(ra, dec, round(mag, 2), x, y, round(alt, 1), round(az, 1), clipped)
            )
        return out

    def feed(self, frame: FrameInfo, found: list[Candidate] | None) -> list[TransientUpdate]:
        """One measured frame and its candidates (None: not checked, e.g. by day); the
        events to save."""
        if frame.night_id != self._night:
            self._night, self._tracks, self._events = frame.night_id, [], 0
        now = frame.captured_at
        updates: list[TransientUpdate] = []
        for c in found or []:
            track = next(
                (t for t in self._tracks if separation(c.ra, c.dec, t.ra, t.dec) < SAME_DEG),
                None,
            )
            if track is None:
                track = Track(c.ra, c.dec)
                self._tracks.append(track)
            before = track.best[0].name if track.hits else None
            track.add(frame, c)
            if not track.promoted and not self._promote(track):
                continue
            if track.sent_frames == 0 or len(track.hits) - track.sent_frames >= RESEND_FRAMES:
                track.sent_frames = len(track.hits)
                updates.append(TransientUpdate(track, track.best[0].name != before))
        for track in list(self._tracks):
            if now - track.last < GAP:
                continue
            self._tracks.remove(track)
            if track.sent_frames and track.ongoing:
                track.ongoing = False
                updates.append(TransientUpdate(track, False))
        return updates

    def _promote(self, track: Track) -> bool:
        """Found often enough over long enough, and not past the night's limit."""
        if len(track.hits) < MIN_FRAMES or track.last - track.first < MIN_SPAN:
            return False
        if self._events >= PER_NIGHT:
            return False
        self._events += 1
        track.promoted = True
        return True
