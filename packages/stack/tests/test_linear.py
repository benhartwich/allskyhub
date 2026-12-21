"""The deep stack from linear frames (SPEC §5.2 "From linear frames", §4.15)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import cv2
import numpy as np
import numpy.typing as npt
import pytest

from allskyhub_protocol import FrameInfo, Mode
from allskyhub_solve.solve import STARS_MAG4, Solution, alt_az, sidereal_deg
from allskyhub_stack import deepstack as ds
from allskyhub_stack import linear as ls

W = H = 400  # the stored frame; the linear frame is half of it
HW = HH = 200
SOL = Solution(cx=200.0, cy=200.0, a1=190.0, a3=0.0, rot=20.0, flip=-1.0, tilt_east=0.0,
               tilt_north=0.0, stars=30, rms_px=1.0, rms_deg=0.1, width=W, height=H)  # fmt: skip
LAT, LON = 50.04, 10.39  # the allowed made-up place
START = datetime(2026, 10, 10, 21, 0, tzinfo=UTC)  # new moon, dark
PLACE = ds.Place(SOL, LAT, LON)
VEGA = (279.2341, 38.783)
BLACK = 3000.0
STAR = 20000.0
U16 = npt.NDArray[np.uint16]


def _frame(i: int, minutes: float = 6.0, **kw: object) -> FrameInfo:
    values: dict[str, object] = {
        "captured_at": START + timedelta(minutes=minutes * i), "night_id": "20261010",
        "name": f"f{i:03d}.jpg", "mode": Mode.NIGHT, "exposure_us": 30_000_000, "gain": 200.0,
        "mean": 0.1, "sun_elevation": -30.0, "profile": "sim", "linear": True,
        "wb": {"red": 2.0, "blue": 0.5},
    } | kw  # fmt: skip
    return FrameInfo.model_validate(values)


def _render(f: FrameInfo, plane: bool = False, glow: float = 0.0) -> U16:
    """The sensor's values at half size: a black level, a sky glow that falls off to the
    edge (vignetting), the catalogue stars with the same value in every channel, noise."""
    rows = json.loads(STARS_MAG4.read_text())["stars"]
    ra = np.array([r[0] for r in rows])
    dec = np.array([r[1] for r in rows])
    mid = f.captured_at + timedelta(seconds=15)
    alt, az = alt_az(ra, dec, sidereal_deg(mid, LON), LAT)
    up = alt > 5
    x, y = SOL.project(alt[up], az[up])
    rng = np.random.default_rng(int(f.captured_at.timestamp()))
    yy, xx = np.mgrid[:HH, :HW]
    r = np.hypot(xx - HW / 2, yy - HH / 2) / (HW / 2)
    vignette = 1.0 - 0.4 * np.minimum(r, 1.0) ** 2
    img = np.zeros((HH, HW, 3))
    for xs, ys in zip(x.tolist(), y.tolist(), strict=True):
        cx, cy = round(xs / 2), round(ys / 2)
        if 1 <= cx < HW - 1 and 1 <= cy < HH - 1:
            img[cy, cx] += STAR
    if plane:
        img[97:99, 25:175] = 40000.0
    img = (img + glow) * vignette[..., None] + BLACK + rng.normal(0.0, 60.0, (HH, HW, 3))
    img[r > 0.98] = BLACK  # outside the image circle: no light
    return np.minimum(np.maximum(img, 0), 65535).astype(np.uint16)


def _vega(at: datetime) -> tuple[int, int]:
    alt, az = alt_az(np.array([VEGA[0]]), np.array([VEGA[1]]), sidereal_deg(at, LON), LAT)
    x, y = SOL.project(alt, az)
    return round(float(x[0]) / 2), round(float(y[0]) / 2)


def test_the_stars_stay_still_in_linear_values(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO")
    frames = [_frame(i) for i in range(24)]  # 2.3 hours: nothing is taken off
    images = {f.name: _render(f, plane=i == 5) for i, f in enumerate(frames)}
    assert ls.stack(frames[:10], lambda f: images[f.name], PLACE) is None  # too few
    out = ls.stack(frames, lambda f: images[f.name], PLACE)
    assert out is not None
    assert out.frames == 24
    assert out.linear.shape == (HH, HW, 3)
    assert out.linear.dtype == np.float32
    # Vega where it stood at the middle frame's start, and the white balance on it: the
    # star has the same value in every channel of the sensor, red x2, blue x0.5.
    vx, vy = _vega(frames[12].captured_at)
    patch = out.linear[vy - 2 : vy + 3, vx - 2 : vx + 3]
    red, green, blue = (float(patch[..., c].max()) for c in range(3))
    assert green > 3000
    assert red / green == pytest.approx(2.0, rel=0.2)
    assert blue / green == pytest.approx(0.5, rel=0.2)
    # The black level is off and the plane dropped out: the sky around is near zero.
    assert abs(float(np.median(out.linear[..., 1][out.sky]))) < 60
    assert float(np.median(out.linear[97:99, 30:170, 1])) < 300  # the plane's 40000
    # SPEC §5.2: the sky's median is shown at 0.13 of white.
    assert int(np.median(out.image[..., 1][out.sky])) == pytest.approx(0.13 * 255, abs=3)
    assert not out.image[~out.sky].any()
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("deep stack:"))
    assert "24 frames" in line
    assert "from linear frames, background not taken off" in line
    # The rest taken off the middle frame is kept as a small picture and logged.
    assert out.rest is not None
    assert out.rest.shape == (HH // 4, HW // 4, 3)
    assert "deep stack rest: taken off the middle frame" in caplog.text


def test_what_stands_still_in_the_camera_is_taken_off(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO")
    frames = [_frame(i, minutes=8.0) for i in range(30)]  # 3.9 hours
    images = {f.name: _render(f, glow=4000.0) for f in frames}
    out = ls.stack(frames, lambda f: images[f.name], PLACE)
    assert out is not None
    assert "background taken off" in caplog.text
    sky = out.linear[..., 1][out.sky]
    # The glow (4000 at the centre, 2400 at the edge) is gone, not just its mean.
    ordered: list[float] = sorted(sky.tolist())
    assert float(ordered[int(0.9 * len(ordered))] - ordered[int(0.1 * len(ordered))]) < 150
    vx, vy = _vega(frames[15].captured_at)
    assert float(out.linear[vy - 2 : vy + 3, vx - 2 : vx + 3, 1].max()) > 3000


def test_a_frame_without_white_balance_takes_its_neighbours() -> None:
    frames = [_frame(i, wb=None) if i == 3 else _frame(i) for i in range(24)]
    images = {f.name: _render(f) for f in frames}
    out = ls.stack(frames, lambda f: images[f.name], PLACE)
    assert out is not None
    assert out.frames == 24
    none = [_frame(i, wb=None) for i in range(24)]
    assert ls.stack(none, lambda f: images[f.name], PLACE) is None


def test_only_frames_with_a_linear_file_are_usable() -> None:
    frames = [_frame(0), _frame(1, linear=None, wb=None), _frame(2)]
    assert [f.name for f in ls.usable(frames)] == ["f000.jpg", "f002.jpg"]


def test_unreadable_linear_frames_are_skipped() -> None:
    frames = [_frame(i) for i in range(24)]
    images = {f.name: _render(f) for f in frames}
    out = ls.stack(frames, lambda f: None if f.name == "f004.jpg" else images[f.name], PLACE)
    assert out is not None
    assert out.frames == 23
    assert (
        ls.stack(frames, lambda f: images[f.name] if f.name < "f010.jpg" else None, PLACE) is None
    )


def test_black_level_from_the_sky_when_the_circle_fills_the_sensor(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO")
    frames = [_frame(i) for i in range(24)]
    images = {f.name: _render(f) for f in frames}
    out = ls.stack(frames, lambda f: images[f.name], PLACE, circle_frac=2.0)
    assert out is not None
    assert "black level from the sky's darkest pixels" in caplog.text


def test_linear_tiff_is_float_rgb_with_the_mask_as_alpha(tmp_path: Path) -> None:
    rng = np.random.default_rng(1)
    linear = rng.normal(0.0, 500.0, (7, 9, 3)).astype(np.float32)
    sky = rng.random((7, 9)) > 0.5
    path = tmp_path / ls.LINEAR_NAME
    ls.save_tiff(path, ls.LinearStack(linear, sky, np.zeros((7, 9, 3), np.uint8), 20))
    back = np.asarray(cv2.imread(str(path), cv2.IMREAD_UNCHANGED))
    assert back.dtype == np.float32
    assert back.shape == (7, 9, 4)
    assert (back[..., 2::-1] == linear).all()  # OpenCV reads blue first
    assert (back[..., 3] == sky).all()
