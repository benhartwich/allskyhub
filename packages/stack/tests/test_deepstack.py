"""Roadmap R6: the night's deep stack with the stars held still (SPEC §5.2)."""

# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import numpy.typing as npt
import pytest
from PIL import Image

from allskyhub_protocol import FrameInfo, Mode, SkyMetrics
from allskyhub_solve.solve import STARS_MAG4, Solution, alt_az, sidereal_deg
from allskyhub_stack import deepstack as ds

W = H = 400
SOL = Solution(cx=200.0, cy=200.0, a1=190.0, a3=0.0, rot=20.0, flip=-1.0, tilt_east=0.0,
               tilt_north=0.0, stars=30, rms_px=1.0, rms_deg=0.1, width=W, height=H)  # fmt: skip
LAT, LON = 50.04, 10.39  # the allowed made-up place
START = datetime(2026, 10, 10, 21, 0, tzinfo=UTC)  # new moon, dark
PLACE = ds.Place(SOL, LAT, LON)
VEGA = (279.2341, 38.783)


def _frame(i: int, **kw: object) -> FrameInfo:
    at = START + timedelta(minutes=6 * i)
    values: dict[str, object] = {
        "captured_at": at, "night_id": "20261010", "name": f"f{i:03d}.jpg",
        "mode": Mode.NIGHT, "exposure_us": 30_000_000, "gain": 200.0, "mean": 0.1,
        "sun_elevation": -30.0, "profile": "sim",
    } | kw  # fmt: skip
    return FrameInfo.model_validate(values)


def _render(at: datetime, plane: bool = False) -> npt.NDArray[np.uint8]:
    """Bright catalogue stars where the lens puts them at mid-exposure, noise, and a plane
    trail through the middle when asked."""
    import json

    rows = json.loads(STARS_MAG4.read_text())["stars"]
    ra = np.array([r[0] for r in rows])
    dec = np.array([r[1] for r in rows])
    mid = at + timedelta(seconds=15)
    alt, az = alt_az(ra, dec, sidereal_deg(mid, LON), LAT)
    up = alt > 5
    x, y = SOL.project(alt[up], az[up])
    rng = np.random.default_rng(int(at.timestamp()))
    img = rng.normal(30.0, 3.0, (H, W, 3))
    for xx, yy in zip(x.tolist(), y.tolist(), strict=True):
        cx, cy = round(xx), round(yy)
        if 2 <= cx < W - 2 and 2 <= cy < H - 2:
            img[cy - 1 : cy + 2, cx - 1 : cx + 2] += 150.0
    if plane:
        img[195:198, 50:350] = 250.0
    return np.minimum(np.maximum(img, 0), 255).astype(np.uint8)


def _vega(at: datetime) -> tuple[int, int]:
    alt, az = alt_az(np.array([VEGA[0]]), np.array([VEGA[1]]), sidereal_deg(at, LON), LAT)
    x, y = SOL.project(alt, az)
    return round(float(x[0])), round(float(y[0]))


def test_pick_takes_only_clear_dark_moonless_good_frames() -> None:
    frames = [_frame(0), _frame(1, sun_elevation=-12.0), _frame(2, bad="bright"), _frame(3),
              _frame(4)]  # fmt: skip
    sky = [SkyMetrics(at=f.captured_at, night_id="20261010", cloud_cover=c)
           for f, c in zip(frames, [0.05, 0.0, 0.0, 0.5, 0.0], strict=True)]  # fmt: skip
    assert [f.name for f in ds.pick(frames, sky, LAT, LON)] == ["f000.jpg", "f004.jpg"]
    full_moon = _frame(0, captured_at=datetime(2026, 10, 26, 0, 0, tzinfo=UTC))
    moon_sky = [SkyMetrics(at=full_moon.captured_at, night_id="20261025", cloud_cover=0.0)]
    assert ds.pick([full_moon], moon_sky, LAT, LON) == []


def test_the_stars_stay_still_and_a_plane_drops_out(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    frames = [_frame(i) for i in range(24)]  # over 2.3 hours the sky turns 35°
    for i, f in enumerate(frames):
        Image.fromarray(_render(f.captured_at, plane=i == 5)).save(tmp_path / f.name, quality=95)
    assert ds.stack(frames[:10], tmp_path, PLACE) is None  # too few
    out = ds.stack(frames, tmp_path, PLACE)
    assert out is not None
    assert out.shape == (H, W, 3)
    # SPEC §5.2: one line for every deep stack.
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("deep stack"))
    assert "24 frames" in line
    assert "from JPEGs, background not taken off, black " in line
    # Vega where it stood at the middle frame: a sharp, bright point.
    ref = frames[len(frames) // 2].captured_at + timedelta(seconds=15)
    x, y = _vega(ref)
    patch = out[y - 6 : y + 7, x - 6 : x + 7].astype(int).sum(axis=2)
    assert patch.max() > 600
    patch = np.maximum(patch - int(np.median(patch)) - 40, 0)  # above the sky and its noise
    assert patch[6 - 2 : 6 + 3, 6 - 2 : 6 + 3].sum() > 0.5 * patch.sum()  # within 2 px
    # Without turning the frames back the same place holds only a smear: the star's
    # 3 x 150 above the sky is spread thin.
    plain = np.mean([np.asarray(Image.open(tmp_path / f.name), dtype=np.float32) for f in frames],
                    axis=0)  # fmt: skip
    smear = plain[y - 6 : y + 7, x - 6 : x + 7].sum(axis=2)
    assert float(smear.max() - np.median(smear)) < 0.4 * 450
    assert float(patch.max() - np.median(patch)) > 400
    # The plane in one frame is gone: the trail's row is as dark as the sky around it.
    row = out[196, 120:280].astype(int).sum(axis=1)
    near = out[205, 120:280].astype(int).sum(axis=1)
    assert float(np.median(row)) < float(np.median(near)) + 60
    # Below the horizon: black.
    assert int(out[0, 0].max()) == 0


def test_less_memory_a_smaller_stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """allsky's review of #576: below 1 GB of memory (a Zero 2 W) the stack is narrower."""
    monkeypatch.setattr(ds, "SMALL_WIDTH", 300)
    frames = [_frame(i) for i in range(20)]
    for f in frames:
        Image.fromarray(_render(f.captured_at)).save(tmp_path / f.name, quality=90)
    small = ds.stack(frames, tmp_path, PLACE, memory_total=512 * 1024 * 1024)
    big = ds.stack(frames, tmp_path, PLACE, memory_total=4 * 1024 * 1024 * 1024)
    assert small is not None
    assert big is not None
    assert small.shape[1] == 300
    assert big.shape[1] == W


def _glow(at: datetime) -> npt.NDArray[np.uint8]:
    """Stars over a light dome that stands still in the camera: brighter to the right."""
    img = _render(at).astype(np.float32)
    img += np.linspace(0.0, 60.0, W, dtype=np.float32)[None, :, None]
    return np.minimum(img, 255).astype(np.uint8)


def test_what_stands_still_in_the_camera_is_taken_off(tmp_path: Path) -> None:
    """Benjamin, 2026-12-13: the first real stack had hard edges and a blotchy background.
    A light dome fixed in the camera is not in the stack; the stars are."""
    frames = [_frame(i) for i in range(36)]  # 3.5 hours: long enough to take it off
    for f in frames:
        Image.fromarray(_glow(f.captured_at)).save(tmp_path / f.name, quality=95)
    out = ds.stack(frames, tmp_path, PLACE)
    assert out is not None
    lum = out.astype(int).sum(axis=2)
    left = lum[150:250, 120:160]
    right = lum[150:250, 240:280]
    # The camera frames differ by 3 x 18 between these columns; the stack hardly does.
    assert abs(float(np.median(left)) - float(np.median(right))) < 25
    x, y = _vega(frames[len(frames) // 2].captured_at + timedelta(seconds=15))
    assert int(lum[y - 2 : y + 3, x - 2 : x + 3].max()) > 500


def test_low_sky_and_masked_places_stay_black(tmp_path: Path) -> None:
    frames = [_frame(i) for i in range(24)]
    for f in frames:
        Image.fromarray(_render(f.captured_at)).save(tmp_path / f.name, quality=95)

    def mask(h: int, w: int) -> npt.NDArray[np.bool_]:
        m = np.ones((h, w), dtype=np.bool_)
        m[:, : w // 2] = False  # a house over the left half
        return m

    out = ds.stack(frames, tmp_path, ds.Place(SOL, LAT, LON, mask))
    assert out is not None
    assert int(out[:, : W // 2 - 2].max()) == 0
    assert int(out[:, W // 2 + 40 :].max()) > 0
    # 12° above the horizon (below MIN_ALT_DEG) is not sky, 30° is.
    plain = ds.stack(frames, tmp_path, PLACE)
    assert plain is not None
    for alt, lit in ((12.0, False), (30.0, True)):
        xs, ys = SOL.project(np.full(36, alt), np.arange(0.0, 360.0, 10.0))
        values = [int(plain[round(y), round(x)].max()) for x, y in zip(xs, ys, strict=True)
                  if 0 <= round(x) < W and 0 <= round(y) < H]  # fmt: skip
        assert (max(values) > 0) is lit


def _band_at(ra: float, dec: float, pole_ra: float) -> float:
    """0..1: how deep (ra, dec) lies in a 20° wide band along the great circle whose pole
    is (pole_ra, 0): it runs through both celestial poles, like a meridian."""
    off = np.degrees(np.arcsin(np.cos(np.radians(dec)) * np.cos(np.radians(ra - pole_ra))))
    return float(np.exp(-0.5 * (off / 6.0) ** 2))


def _banded(at: datetime, pole_ra: float) -> npt.NDArray[np.uint8]:
    """Stars and a wide band that turns with the sky (the Milky Way)."""
    img = _render(at).astype(np.float32)
    lst = sidereal_deg(at + timedelta(seconds=15), LON)
    ra, dec = np.meshgrid(np.arange(0.0, 360.0, 1.0), np.arange(-30.0, 90.0, 1.0))
    alt, az = alt_az(ra.ravel(), dec.ravel(), lst, LAT)
    up = alt > 5
    x, y = SOL.project(alt[up], az[up])
    glow = np.zeros((H, W), dtype=np.float32)
    for xx, yy, r, d in zip(x.tolist(), y.tolist(), ra.ravel()[up].tolist(),
                            dec.ravel()[up].tolist(), strict=True):  # fmt: skip
        cx, cy = round(xx), round(yy)
        if 3 <= cx < W - 3 and 3 <= cy < H - 3:
            patch = glow[cy - 3 : cy + 4, cx - 3 : cx + 4]
            np.maximum(patch, 40.0 * _band_at(r, d, pole_ra), out=patch)
    img += glow[..., None]
    return np.minimum(img, 255).astype(np.uint8)


@pytest.mark.parametrize("minutes", [4, 10])  # 1.5 hours: nothing taken off; 4 hours: taken off
def test_the_milky_way_stays(tmp_path: Path, minutes: int) -> None:
    """Review of #592: a wide band that turns with the sky must not go with the camera's
    background, neither in a short night nor in a long one."""
    frames = [_frame(i, captured_at=START + timedelta(minutes=minutes * i)) for i in range(24)]
    ref = frames[len(frames) // 2].captured_at + timedelta(seconds=15)
    lst = sidereal_deg(ref, LON)
    pole_ra = lst + 90.0  # the band goes through the zenith at the middle frame
    for f in frames:
        Image.fromarray(_banded(f.captured_at, pole_ra)).save(tmp_path / f.name, quality=95)
    out = ds.stack(frames, tmp_path, PLACE)
    assert out is not None
    lum = out.astype(int).sum(axis=2)

    def level(ra: float, dec: float) -> float:
        alt, az = alt_az(np.array([ra]), np.array([dec]), lst, LAT)
        x, y = SOL.project(alt, az)
        cx, cy = round(float(x[0])), round(float(y[0]))
        return float(np.median(lum[cy - 6 : cy + 7, cx - 6 : cx + 7]))

    inside, outside = level(lst, LAT), level(lst + 50.0, LAT)
    # Taken off after only an hour, the band at 1.5 hours would keep a third (about 105).
    assert inside - outside > 200, (inside, outside)
