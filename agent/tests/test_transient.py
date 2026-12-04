"""Roadmap L27: a new point of light fixed among the stars (SPEC §6.4 Transients)."""

# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import numpy.typing as npt
import pytest
from PIL import Image

from allskyhub_agent.detect import transient as tr
from allskyhub_agent.detect.events import EventStore
from allskyhub_agent.detect.transparency import Fit
from allskyhub_agent.store.images import ImageStore
from allskyhub_protocol import EventKind, FrameInfo, Mode
from allskyhub_solve.solve import Solution, alt_az, sidereal_deg

W = H = 1600
SOL = Solution(cx=800.0, cy=800.0, a1=740.0, a3=0.0, rot=20.0, flip=-1.0, tilt_east=0.0,
               tilt_north=0.0, stars=30, rms_px=1.0, rms_deg=0.1, width=W, height=H)  # fmt: skip
LAT, LON = 50.04, 10.39  # the allowed made-up place
START = datetime(2026, 10, 10, 21, 0, tzinfo=UTC)  # new moon, dark
EXPOSURE_US, GAIN = 10_000_000, 200.0
SKY = np.ones((H, W), dtype=np.bool_)
# An empty spot of the sky (no Hipparcos star to V 7 within a degree, far from the planets).
NOVA = (305.0, 33.0)


def _frame(i: int) -> FrameInfo:
    at = START + timedelta(minutes=3 * i)
    return FrameInfo(captured_at=at, night_id="20261010", name=f"f{i:03d}.jpg", mode=Mode.NIGHT,
                     exposure_us=EXPOSURE_US, gain=GAIN, mean=0.1, sun_elevation=-30.0,
                     profile="sim")  # fmt: skip


def _pixel(ra: float, dec: float, at: datetime) -> tuple[float, float, float]:
    mid = at + timedelta(microseconds=EXPOSURE_US / 2)
    alt, az = alt_az(np.array([ra]), np.array([dec]), sidereal_deg(mid, LON), LAT)
    x, y = SOL.project(alt, az)
    return float(x[0]), float(y[0]), float(alt[0])


def _image(points: list[tuple[float, float, float]]) -> npt.NDArray[np.uint8]:
    """Dark sky with noise and a disc per (x, y, magnitude)."""
    rng = np.random.default_rng(1)
    img = rng.normal(20.0, 1.0, (H, W))
    ys, xs = np.mgrid[-3:4, -3:4]
    disc = np.exp(-(xs * xs + ys * ys) / 2.0)
    disc /= disc.sum()
    for x, y, m in points:
        total = 200.0 * 10 ** (-0.4 * (m - 1.0))  # ADU summed over the disc
        cx, cy = round(x), round(y)
        img[cy - 3 : cy + 4, cx - 3 : cx + 4] += total * disc
    return np.minimum(np.maximum(img, 0), 255).astype(np.uint8)


def _points(
    points: list[tuple[float, float, float]],
) -> tuple[npt.NDArray[np.intp], npt.NDArray[np.intp]]:
    return (np.array([round(p[0]) for p in points], dtype=np.intp),
            np.array([round(p[1]) for p in points], dtype=np.intp))  # fmt: skip


def _ref_for(img: npt.NDArray[np.uint8], x: float, y: float, mag: float) -> Fit:
    """The reference that gives this point this magnitude (the drawing's own scale)."""
    from allskyhub_agent.detect.transparency import Aperture, instrumental

    flux = Aperture(img).flux(round(x), round(y))
    assert flux is not None
    inst = instrumental(flux, EXPOSURE_US, GAIN)
    assert inst is not None
    return Fit(1.0, (inst - mag, inst - mag, inst - mag))


def test_radec_round_trip() -> None:
    lst = sidereal_deg(START, LON)
    alt, az = alt_az(np.array([NOVA[0]]), np.array([NOVA[1]]), lst, LAT)
    ra, dec = tr.radec(float(alt[0]), float(az[0]), lst, LAT)
    assert tr.separation(ra, dec, *NOVA) < 1e-6


def test_known_stars_and_planets_are_vetoed() -> None:
    assert tr.vetoed(279.2341, 38.783, START)  # Vega
    assert not tr.vetoed(*NOVA, START)
    from allskyhub_sky.objects import planet_radec

    assert tr.vetoed(*planet_radec("jupiter", START), START)


def test_a_new_star_becomes_one_event(tmp_path: Path) -> None:
    """Found in 10 frames over 27 minutes: one event, resent as it grows, ended after 30
    minutes without it. A hot pixel, fixed in the image, never makes one."""
    store = ImageStore(tmp_path, ZoneInfo("UTC"))
    events = EventStore(store)
    det = tr.TransientDetector("normal")
    hot = (400.0, 900.0, 1.0)  # bright, but always on the same pixel
    first = _frame(0)
    x0, y0, _ = _pixel(*NOVA, first.captured_at)
    ref = _ref_for(_image([(x0, y0, 2.0)]), x0, y0, 2.0)
    saved = []
    for i in range(14):
        f = _frame(i)
        x, y, alt = _pixel(*NOVA, f.captured_at)
        assert alt > 20
        points = [(x, y, 2.0), hot]
        img = _image(points)
        folder = store.night_dir(f.night_id)
        folder.mkdir(parents=True, exist_ok=True)
        Image.fromarray(img).save(folder / f.name)
        xs, ys = _points(points)
        found = det.candidates(f, img, SKY, xs, ys, SOL, ref, LAT, LON)
        for u in det.feed(f, found):
            saved.append(events.save_transient(u, folder))
    # The hot pixel is a candidate in every frame, but the sky moved away from it.
    assert [e.data["frames"] for e in saved] == [10]
    event = saved[0]
    assert event.kind is EventKind.TRANSIENT
    assert event.data["ongoing"] is True
    assert event.data["mag"] == pytest.approx(2.0, abs=0.15)
    assert tr.separation(event.data["ra_deg"], event.data["dec_deg"], *NOVA) < 0.2  # pyright: ignore[reportArgumentType]
    assert event.has_image
    assert event.data["crop_w"] == tr.CROP_PX
    picture = store.night_dir("20261010") / "events" / f"{event.id}.jpg"
    assert picture.exists()
    # Five more sightings: sent again with the same id.
    for i in range(14, 19):
        f = _frame(i)
        x, y, _ = _pixel(*NOVA, f.captured_at)
        img = _image([(x, y, 2.0)])
        Image.fromarray(img).save(store.night_dir(f.night_id) / f.name)
        xs, ys = _points([(x, y, 2.0)])
        for u in det.feed(f, det.candidates(f, img, SKY, xs, ys, SOL, ref, LAT, LON)):
            saved.append(events.save_transient(u, store.night_dir(f.night_id)))
    assert [e.data["frames"] for e in saved] == [10, 15]
    assert saved[1].id == event.id
    # Half an hour without it: ended.
    later = _frame(40)
    ended = [events.save_transient(u, store.night_dir(later.night_id))
             for u in det.feed(later, [])]  # fmt: skip
    assert len(ended) == 1
    assert ended[0].data["ongoing"] is False


def test_too_faint_or_too_short_is_nothing() -> None:
    det = tr.TransientDetector("low")  # limit 3.0
    f = _frame(0)
    x, y, _ = _pixel(*NOVA, f.captured_at)
    img = _image([(x, y, 3.4)])
    ref = _ref_for(img, x, y, 3.4)
    xs, ys = _points([(x, y, 3.4)])
    assert det.candidates(f, img, SKY, xs, ys, SOL, ref, LAT, LON) == []
    # Bright enough, but only 15 minutes long: no event.
    bright = tr.TransientDetector("normal")
    c = tr.Candidate(*NOVA, mag=1.0, x=round(x), y=round(y), alt=50.0, az=90.0)
    out = []
    for i in range(6):
        out += bright.feed(_frame(i), [c])
    assert out == []


def test_at_most_three_a_night() -> None:
    det = tr.TransientDetector("normal")
    spots = [tr.Candidate(NOVA[0] + 3 * k, NOVA[1], 1.0, 800, 800, 50.0, 90.0) for k in range(5)]
    sent: set[int] = set()
    for i in range(12):
        for u in det.feed(_frame(i), spots):
            sent.add(round(u.track.ra))
    assert len(sent) == 3
    assert math.isclose(min(sent), NOVA[0], abs_tol=1)


def test_a_saturated_nova_still_counts() -> None:
    """allsky's review of #571: the brightest new lights clip; their flux reads too faint,
    but a clipped point is bright, so it stays a candidate (its magnitude a bound)."""
    det = tr.TransientDetector("normal")
    f = _frame(0)
    x, y, _ = _pixel(*NOVA, f.captured_at)
    dim = _image([(x, y, 3.0)])
    ref = _ref_for(dim, x, y, 3.0)
    bright = _image([(x, y, -3.0)])
    assert int(bright[round(y), round(x)]) == 255
    xs, ys = _points([(x, y, -3.0)])
    found = det.candidates(f, bright, SKY, xs, ys, SOL, ref, LAT, LON)
    assert len(found) == 1
    assert found[0].clipped


def test_only_with_a_good_orientation() -> None:
    """A rough orientation (0.4° RMS) could put a known star outside the 0.5° veto."""
    from dataclasses import replace

    det = tr.TransientDetector("normal")
    f = _frame(0)
    x, y, _ = _pixel(*NOVA, f.captured_at)
    img = _image([(x, y, 2.0)])
    ref = _ref_for(img, x, y, 2.0)
    xs, ys = _points([(x, y, 2.0)])
    assert det.candidates(f, img, SKY, xs, ys, SOL, ref, LAT, LON)
    rough = replace(SOL, rms_deg=0.4)
    assert det.candidates(f, img, SKY, xs, ys, rough, ref, LAT, LON) == []
    # The veto grows with the orientation's error: 0.2° RMS → 0.6°. A catalogue star with
    # no other within 2°, and a point 0.55° from it.
    stars = tr._known()  # pyright: ignore[reportPrivateUsage]
    near = stars @ stars.T
    np.fill_diagonal(near, -1.0)
    alone = int(np.argmin(near.max(axis=1)))
    v = stars[alone]
    ra, dec = math.degrees(math.atan2(v[1], v[0])) % 360, math.degrees(math.asin(v[2]))
    probe = (ra, dec + 0.55) if dec < 80 else (ra, dec - 0.55)
    if tr.vetoed(*probe, START, 0.0):  # a planet or the moon there tonight: skip that part
        return
    assert tr.vetoed(*probe, START, 0.2) is True
