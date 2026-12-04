"""Roadmap L26: how much the sky dims the stars, per sky cell (SPEC §6.3 `transparency_map`)."""

# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import numpy.typing as npt
import pytest

from allskyhub_agent.detect import transparency as tr
from allskyhub_agent.detect.cloudmap import SECTORS, cell_of
from allskyhub_solve.solve import Solution, alt_az, sidereal_deg

W = H = 1600
SOL = Solution(cx=800.0, cy=800.0, a1=740.0, a3=0.0, rot=20.0, flip=-1.0, tilt_east=0.0,
               tilt_north=0.0, stars=30, rms_px=1.0, rms_deg=0.1, width=W, height=H)  # fmt: skip
LAT, LON = 50.04, 10.39  # the allowed made-up place
NEW_MOON = datetime(2026, 10, 10, 22, 0, tzinfo=UTC)
EXPOSURE_US, GAIN = 10_000_000, 200.0
SKY = np.ones((H, W), dtype=np.bool_)


def _frame(
    at: datetime,
    dim: dict[int, float] | None = None,
    seed: int = 0,
    srgb: bool = False,
    sky: float = 20.0,
) -> npt.NDArray[np.uint8]:
    """Stars of the mag 5 catalogue as small discs, brighter for brighter stars, on a dark
    sky with noise; cells in ``dim`` lose that many magnitudes. ``srgb``: encoded with the
    sRGB curve, as libcamera's frames are."""
    rng = np.random.default_rng(seed)
    img = rng.normal(sky, 1.0, (H, W))
    ra, dec, mag = tr._stars()  # pyright: ignore[reportPrivateUsage]
    mid = at + timedelta(microseconds=EXPOSURE_US / 2)
    alt, az = alt_az(ra, dec, sidereal_deg(mid, LON), LAT)
    up = alt >= 15.0
    px, py = SOL.project(alt[up], az[up])
    ys, xs = np.mgrid[-3:4, -3:4]
    disc = np.exp(-(xs * xs + ys * ys) / 2.0)
    disc /= disc.sum()
    for x, y, m, a, z in zip(px, py, mag[up], alt[up], az[up], strict=True):
        cell = cell_of(float(a), float(z))
        loss = (dim or {}).get(cell, 0.0) if cell is not None else 0.0
        flux = 4000.0 * 10 ** (-0.4 * (float(m) + loss))
        cx, cy = round(float(x)), round(float(y))
        if 10 <= cx < W - 10 and 10 <= cy < H - 10:
            img[cy - 3 : cy + 4, cx - 3 : cx + 4] += flux * disc
    img = np.minimum(np.maximum(img, 0), 255)
    if srgb:
        x = img / 255.0
        img = np.where(x <= 0.0031308, x * 12.92, 1.055 * x ** (1 / 2.4) - 0.055) * 255.0
    return np.round(img).astype(np.uint8)


def _measure(
    p: tr.Photometry, at: datetime, frame: npt.NDArray[np.uint8], cloud: float = 0.0
) -> tuple[list[float | None], float | None] | None:
    return p.measure(SOL, frame, SKY, at, at.strftime("%Y%m%d"), EXPOSURE_US, GAIN, -30.0,
                     cloud, LAT, LON)  # fmt: skip


def test_instrumental_magnitude_like_sqm() -> None:
    assert tr.instrumental(0.0, EXPOSURE_US, GAIN) is None
    # Ten times the flux: 2.5 magnitudes brighter; 20 dB more gain: 2.5 dimmer.
    a = tr.instrumental(100.0, EXPOSURE_US, GAIN)
    b = tr.instrumental(1000.0, EXPOSURE_US, GAIN)
    c = tr.instrumental(1000.0, EXPOSURE_US, GAIN + 200)
    assert a is not None
    assert b is not None
    assert c is not None
    assert a - b == pytest.approx(2.5)
    assert c - b == pytest.approx(2.5)


def test_reference_then_a_dimmed_direction(tmp_path: Path) -> None:
    path = tmp_path / "calibration" / "photometry.json"
    p = tr.Photometry(path, "asi678mc/zwo")
    # Clear frames of two nights build the reference; no map before it.
    shots = [NEW_MOON + timedelta(minutes=12 * i) for i in range(10)]
    shots += [NEW_MOON + timedelta(days=1, minutes=12 * i) for i in range(10)]
    for i, at in enumerate(shots):
        result = _measure(p, at, _frame(at, seed=i))
        assert (result is None) == (i < tr.MIN_FRAMES - 1)
    ref = p.reference
    assert ref is not None
    assert ref.slope == pytest.approx(1.0, abs=0.15)
    saved = json.loads(path.read_text())
    assert saved["frames"] == 20
    assert saved["width"] == W
    assert saved["camera"] == "asi678mc/zwo"

    # Haze in the south (sectors 3..5 of every band) dims the stars there by 1 mag.
    at = NEW_MOON + timedelta(days=2)
    south = {SECTORS * band + s for band in range(3) for s in (3, 4, 5)}
    cloudy = _measure(p, at, _frame(at, dict.fromkeys(south, 1.0), seed=99), cloud=0.3)
    assert cloudy is not None
    values, overall = cloudy
    assert len(values) == 24
    dimmed = [v for i, v in enumerate(values) if i in south and v is not None]
    clear = [v for i, v in enumerate(values) if i not in south and v is not None]
    assert len(dimmed) >= 3
    assert len(clear) >= 6
    assert float(np.median(dimmed)) == pytest.approx(1.0, abs=0.3)
    assert float(np.median(clear)) < 0.3
    assert overall is not None
    assert 0 <= overall <= tr.MAX_DIMMED
    # Cloudy frames do not go into the reference.
    assert json.loads(path.read_text())["frames"] == 20

    # Kept across a restart, not for another camera.
    assert tr.Photometry(path, "asi678mc/zwo").reference == ref
    assert tr.Photometry(path, "imx477/libcamera").reference is None


def test_overcast_counts_as_fully_dimmed() -> None:
    ref = tr.Fit(1.0, (0.0, 0.0, 0.0))
    stars = [tr.Star(9, 1, 3.0, None) for _ in range(5)]  # no positive flux
    stars += [tr.Star(10, 1, 3.0, 3.4) for _ in range(5)]
    values = tr.cells(stars, ref, moon=set())
    assert values[9] == tr.MAX_DIMMED
    assert values[10] == pytest.approx(0.4)
    assert values[0] is None  # no stars
    assert tr.cells(stars, ref, moon={9})[9] is None  # near a lit moon
    assert tr.overall(values) == pytest.approx(1.45)
    assert tr.overall([None] * 24) is None


def test_only_where_the_cloud_map_is() -> None:
    """SPEC §6.3: `transparency_map` is null whenever `cloud_map` is."""
    from allskyhub_agent.detect.sky import SkyMeter
    from allskyhub_protocol import FrameInfo, Mode

    calls: list[float | None] = []

    def transparency(
        frame: FrameInfo,
        gray: npt.NDArray[np.uint8],
        sky: npt.NDArray[np.bool_],
        cloud: float | None,
    ) -> tuple[list[float | None], float | None]:
        calls.append(cloud)
        return [0.5] * 24, 0.5

    meter = SkyMeter()
    meter.set_transparency(transparency)
    frame = FrameInfo(captured_at=NEW_MOON, night_id="20261010", name="f.jpg", mode=Mode.NIGHT,
                      exposure_us=EXPOSURE_US, gain=GAIN, mean=0.1, sun_elevation=-30.0,
                      profile="sim")  # fmt: skip
    image = _frame(NEW_MOON)
    assert meter.measure(frame, image).transparency_map is None  # no cloud map: no call
    assert calls == []

    def clouds(*_: object) -> list[float | None]:
        return [0.0] * 24

    meter.set_mapper(clouds)
    m = meter.measure(frame, image)
    assert m.transparency_map == [0.5] * 24
    assert m.transparency == 0.5
    assert len(calls) == 1


def test_srgb_frames_give_the_same_extinction(tmp_path: Path) -> None:
    """allsky's review of #567: libcamera's frames are sRGB-encoded. On encoded values a
    star's flux depends on the background it sits on; linearised as in SPEC §4.10, 1 mag
    of haze over a brighter sky is 1 mag."""
    p = tr.Photometry(tmp_path / "photometry.json", "imx477/libcamera", srgb=True)
    for i in range(tr.MIN_FRAMES):
        at = NEW_MOON + timedelta(days=i // 10, minutes=12 * (i % 10))
        _measure(p, at, _frame(at, seed=i, srgb=True))
    assert p.reference is not None
    at = NEW_MOON + timedelta(days=2)
    south = {SECTORS * band + s for band in range(3) for s in (3, 4, 5)}
    # Haze also brightens the sky (light pollution, moonlight): on encoded values a star's
    # step above a brighter background is smaller, so it would read dimmer still.
    hazy = _frame(at, dict.fromkeys(south, 1.0), seed=99, srgb=True, sky=60.0)
    result = _measure(p, at, hazy, 0.3)
    assert result is not None
    dimmed = [v for i, v in enumerate(result[0]) if i in south and v is not None]
    assert len(dimmed) >= 3
    assert float(np.median(dimmed)) == pytest.approx(1.0, abs=0.3)


def test_clipped_stars_are_left_out() -> None:
    """A star with a pixel at 250 or more reads too faint: not measured."""
    at = NEW_MOON
    frame = _frame(at)
    stars = tr.measure_stars(SOL, frame, SKY, at, EXPOSURE_US, GAIN, LAT, LON)
    ra, dec, mag = tr._stars()  # pyright: ignore[reportPrivateUsage]
    mid = at + timedelta(microseconds=EXPOSURE_US / 2)
    alt, _ = alt_az(ra, dec, sidereal_deg(mid, LON), LAT)
    bright = int(((alt >= 15.0) & (mag < 0.5)).sum())
    assert bright > 0  # the brightest clip in this frame
    assert all(s.catalogue >= 0.5 for s in stars)
