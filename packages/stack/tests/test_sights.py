"""What a deep stack shows (SPEC §5.2 "What it shows")."""

from __future__ import annotations

import datetime as dt
import json
import math
from typing import Any

import numpy as np
import numpy.typing as npt
import pytest

from allskyhub_sky import deepsky, objects, precess
from allskyhub_solve.solve import STARS_MAG4, Solution, alt_az, sidereal_deg
from allskyhub_stack import sights

W = H = 960
SOL = Solution(cx=960.0, cy=960.0, a1=1000.0, a3=0.0, rot=20.0, flip=-1.0, tilt_east=0.0,
               tilt_north=0.0, stars=30, rms_px=1.0, rms_deg=0.1, width=1920,
               height=1920)  # fmt: skip
LAT, LON = 50.04, 10.39  # the allowed made-up place
AT = dt.datetime(2026, 12, 10, 20, 0, tzinfo=dt.UTC)
CUT = sights.Cut(0.0, 0.0, float(W), W / 2 - 10)
F32 = npt.NDArray[np.float32]


def _pixel(ra: float, dec: float) -> tuple[float, float, float]:
    ra, dec = precess(ra, dec, AT)
    alt, az = alt_az(np.array([ra]), np.array([dec]), sidereal_deg(AT, LON), LAT)
    x, y = SOL.project(alt, az)
    return float(x[0]) / 2, float(y[0]) / 2, float(alt[0])


def _sky(*, glow: tuple[str, ...] = (), planets: tuple[str, ...] = (), stars: bool = True) -> F32:
    """Catalogue stars, faint ones at random, and soft patches at the objects named."""
    yy, xx = np.mgrid[:H, :W].astype(np.float32)
    rng = np.random.default_rng(5)
    img = rng.normal(0.0, 20.0, (H, W))

    def spot(x: float, y: float, light: float, sigma: float) -> None:
        r = math.ceil(4 * sigma)
        cx, cy = round(x), round(y)
        if r < cx < W - r and r < cy < H - r:
            part = np.s_[cy - r : cy + r + 1, cx - r : cx + r + 1]
            away = (xx[part] - x) ** 2 + (yy[part] - y) ** 2
            img[part] += light * np.exp(-away / (2 * sigma**2))

    if stars:
        for ra, dec, mag, *_ in json.loads(STARS_MAG4.read_text())["stars"]:
            x, y, alt = _pixel(ra, dec)
            if alt > 5:
                spot(x, y, 30000.0 * 10 ** (-0.4 * mag), 1.0)
    for x, y in rng.uniform(0, W, (1500, 2)).tolist():
        spot(x, y, 300.0, 1.0)
    for key in glow:
        found = deepsky.candidate(key)
        assert found is not None
        x, y, _ = _pixel(*found.radec)
        spot(x, y, 400.0, 4.0)
    for key in planets:
        x, y, _ = _pixel(*objects.planet_radec(key, AT))
        spot(x, y, 3000.0, 1.0)
    out = np.empty((H, W, 3), np.float32)
    out[:] = img[..., None]
    return out


def _look(img: F32, at: dt.datetime = AT) -> dict[str, Any] | None:
    yy, xx = np.mgrid[:H, :W]
    covered = np.asarray(np.hypot(xx - W / 2, yy - H / 2) < W / 2 - 4, np.bool_)
    return sights.look(img, covered, CUT, SOL, LAT, LON, at)


def test_it_names_what_stands_out() -> None:
    # The clock is three minutes off: the stars put it right.
    img = _sky(glow=("M31", "NGC1499"), planets=("uranus",))
    seen = _look(img, AT + dt.timedelta(minutes=3))
    assert seen is not None
    assert seen["rms_px"] < 0.5
    found = {o["key"]: o for o in seen["objects"]}
    assert found["M31"]["clear"] is True
    assert found["NGC1499"]["clear"] is False  # a nebula: it may be stars alone
    assert found["uranus"]["clear"] is False
    x, y, _ = _pixel(10.68, 41.27)
    assert found["M31"]["at"] == pytest.approx([(x + 0.5) / W, (y + 0.5) / W], abs=0.002)
    assert "capella" in {s["key"] for s in seen["stars"]}
    assert seen["lines"]["Cas"]
    json.dumps(seen)  # goes into the database as it is


def test_it_does_not_name_what_is_not_there() -> None:
    seen = _look(_sky())
    assert seen is not None
    names = {o["key"] for o in seen["objects"]}
    assert not names & {"M31", "M33", "NGC1499", "IC1805", "uranus", "saturn"}


def test_without_the_catalogue_stars_nothing_is_named() -> None:
    assert _look(_sky(stars=False)) is None


def test_the_catalogue_has_the_stars_where_they_are() -> None:
    rows = json.loads(STARS_MAG4.read_text())["stars"]
    for star in deepsky.STARS:
        ra, dec = star.radec
        off = min(math.hypot((r[0] - ra) * math.cos(math.radians(dec)), r[1] - dec) for r in rows)
        assert off < 0.03, star.key
    assert len({c.key for c in deepsky.candidates()}) == len(deepsky.candidates())


def test_the_circles_have_the_objects_size() -> None:
    # Two places a degree apart near the zenith, against the scale used for the circles.
    x, y = SOL.project(np.array([88.0, 87.0]), np.array([40.0, 40.0]))
    degree = math.hypot(float(x[1] - x[0]), float(y[1] - y[0]))
    scale = sights._px_per_deg(SOL)  # pyright: ignore[reportPrivateUsage]
    assert scale == pytest.approx(degree, rel=0.01)
    seen = _look(_sky(glow=("Mel25",)))
    assert seen is not None
    # The Hyades are 5 degrees wide in the catalogue; the stack is half the solved frame.
    sizes = {o["key"]: o["r"] for o in seen["objects"]}
    assert sizes["Mel25"] * W == pytest.approx(2.5 * degree / 2, rel=0.02)
