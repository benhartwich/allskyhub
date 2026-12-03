"""Roadmap N10: cloud base height from two cameras, on clouds drawn into made-up frames."""

from __future__ import annotations

# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
import dataclasses
import math

import numpy as np
import pytest

from allskyhub_protocol import Lens
from allskyhub_server.devices import cloud_height as ch
from allskyhub_sky import project

SIZE = 900
LENS = Lens(
    cx=450, cy=450, a1=430, a3=0, tilt_east_deg=0, tilt_north_deg=0, width=SIZE, height=SIZE
)
# Made-up places (feedback: never near a real camera): 50.04/10.39 and about 8 km east-north-east.
A = ch.Camera(50.04, 10.39, 0.3, LENS, north_deg=20.0, mirrored=True)
B = ch.Camera(
    50.065,
    10.495,
    0.42,
    LENS.model_copy(update={"tilt_east_deg": 1.0}),
    north_deg=300.0,
    mirrored=False,
)


@pytest.fixture(autouse=True)
def _fewer_patches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patches further apart: the same result in a third of the time."""
    monkeypatch.setattr(ch, "STEP", 40)


def _clouds(seed: int) -> tuple[np.ndarray, float]:
    """Brightness on a 40 x 40 km field around the midpoint, 0.1 km cells."""
    rng = np.random.default_rng(seed)
    coarse = rng.random((90, 90))
    cell = 0.5  # km between random values
    xs = np.arange(0, 400) * 0.1 / cell
    i = np.floor(xs).astype(int)
    f = xs - i
    rows = coarse[i] * (1 - f)[:, None] + coarse[i + 1] * f[:, None]
    field = rows[:, i] * (1 - f)[None, :] + rows[:, i + 1] * f[None, :]
    return np.clip((field - 0.45) * 600, 0, 255), 0.1


def _render(
    frame: ch.Frame,
    key: str,
    height_km: float,
    t: float,
    wind: tuple[float, float],
    texture: tuple[np.ndarray, float] | None,
) -> ch.Shot:
    """The camera's frame of a flat cloud layer ``height_km`` above the pair's mean ground,
    moved by ``wind`` (km/s along the plane's x, y) after ``t`` seconds."""
    cam = frame.cams[key]
    ys, xs = np.mgrid[0:SIZE, 0:SIZE].astype(np.float64)
    dx, dy = xs - LENS.cx, ys - LENS.cy
    r = np.hypot(dx, dy)
    alt = 90.0 * (1 - r / LENS.a1)
    ang = np.degrees(np.arctan2(dx, -dy))
    az = (cam.north_deg - ang) if cam.mirrored else (ang - cam.north_deg)
    a, z = np.radians(alt), np.radians(az)
    tilted = np.stack([np.cos(a) * np.sin(z), np.cos(a) * np.cos(z), np.sin(a)], axis=-1)
    vec = tilted @ frame.turn[key]  # the transpose turns back into plane directions
    pos = frame.pos[key]
    level = height_km + frame.ground_km - 0.0
    with np.errstate(divide="ignore", invalid="ignore"):
        k = (level - pos[2]) / vec[..., 2]
    px = pos[0] + k * vec[..., 0] - wind[0] * t
    py = pos[1] + k * vec[..., 1] - wind[1] * t
    image = np.full((SIZE, SIZE), 20.0)
    if texture is not None:
        field, cell = texture
        ix = np.clip(((px + 20) / cell).astype(int), 0, field.shape[1] - 1)
        iy = np.clip(((py + 20) / cell).astype(int), 0, field.shape[0] - 1)
        seen = (alt > 0) & (k > 0) & (r <= LENS.a1)
        image = np.where(seen, 20.0 + field[iy, ix], 0.0)
    return ch.Shot(image.astype(np.float32), t)


def test_pixels_match_the_shared_projection() -> None:
    frame = ch.Frame(A, B)
    for key, cam in frame.cams.items():
        for alt, az in [(80.0, 10.0), (40.0, 135.0), (20.0, 290.0)]:
            # A direction from the camera in its own east, north, up …
            a, z = math.radians(alt), math.radians(az)
            enu = np.array([math.cos(a) * math.sin(z), math.cos(a) * math.cos(z), math.sin(a)])
            # … turned into the plane's axes.
            vec = enu @ (ch._enu_matrix(cam.lat, cam.lon) @ frame.to_ecef)  # pyright: ignore[reportPrivateUsage]
            x, y, _ = frame.pixels(key, vec, SIZE, SIZE)
            want = project(alt, az, cam.lens, cam.north_deg, cam.mirrored)
            assert float(x) == pytest.approx(want[0], abs=1e-6)
            assert float(y) == pytest.approx(want[1], abs=1e-6)


@pytest.mark.parametrize("height_km", [1.6, 3.5, 6.0])
def test_height_of_a_moving_layer(height_km: float) -> None:
    frame = ch.Frame(A, B)
    assert 7 < frame.baseline_km < 9
    clouds = _clouds(7)
    wind = (0.012, -0.006)  # about 13 m/s
    a1 = _render(frame, "a", height_km, 0.0, wind, clouds)
    a2 = _render(frame, "a", height_km, 30.0, wind, clouds)
    b1 = _render(frame, "b", height_km, 14.0, wind, clouds)
    result = ch.measure(A, B, a1, a2, b1)
    assert result.status == "ok", (result.status, result.tried)
    assert len(result.patches) >= 10
    assert result.height_km == pytest.approx(height_km, rel=0.01)
    assert len(result.layers) == 1
    for p in result.patches:
        assert 0 <= p.a_az < 360
        assert 90 - ch.MAX_ZENITH_DEG <= p.a_alt <= 90
        assert p.sigma_km > 0


def test_without_the_wind_a_late_frame_is_off() -> None:
    """The motion between A's two frames is what puts B's frame right."""
    frame = ch.Frame(A, B)
    clouds = _clouds(3)
    wind = (0.015, 0.0)
    a1 = _render(frame, "a", 1.6, 0.0, wind, clouds)
    b1 = _render(frame, "b", 1.6, 20.0, wind, clouds)
    assert ch.measure(A, B, a1, None, b1).status == "too_far_apart_in_time"


def test_blue_sky_has_nothing_to_match() -> None:
    frame = ch.Frame(A, B)
    a1 = _render(frame, "a", 1.6, 0.0, (0.0, 0.0), None)
    a2 = _render(frame, "a", 1.6, 30.0, (0.0, 0.0), None)
    b1 = _render(frame, "b", 1.6, 14.0, (0.0, 0.0), None)
    result = ch.measure(A, B, a1, a2, b1)
    assert result.status == "no_texture"
    assert result.height_km is None


def test_low_clouds_far_from_both_cameras_give_no_height() -> None:
    """At 0.8 km the clouds both cameras could see lie below 15° for both: nothing to
    measure, and the few look-alike matches scatter too much to make a layer."""
    frame = ch.Frame(A, B)
    clouds = _clouds(11)
    a1 = _render(frame, "a", 0.8, 0.0, (0.01, 0.004), clouds)
    a2 = _render(frame, "a", 0.8, 30.0, (0.01, 0.004), clouds)
    b1 = _render(frame, "b", 0.8, 12.0, (0.01, 0.004), clouds)
    result = ch.measure(A, B, a1, a2, b1)
    assert result.status == "no_match"
    assert result.height_km is None


def test_a_slightly_wrong_plate_solve_moves_the_height_little() -> None:
    frame = ch.Frame(A, B)
    clouds = _clouds(7)
    a1 = _render(frame, "a", 3.5, 0.0, (0.01, 0.004), clouds)
    a2 = _render(frame, "a", 3.5, 30.0, (0.01, 0.004), clouds)
    b1 = _render(frame, "b", 3.5, 12.0, (0.01, 0.004), clouds)
    off = dataclasses.replace(
        A, north_deg=A.north_deg + 1.0, lens=A.lens.model_copy(update={"tilt_north_deg": 0.5})
    )
    result = ch.measure(off, B, a1, a2, b1)
    assert result.height_km == pytest.approx(3.5, rel=0.02)


def test_layers_keep_the_groups_and_drop_the_scatter() -> None:
    heights = [1.2 + 0.01 * i for i in range(8)] + [4.0 + 0.02 * i for i in range(10)]
    heights += [2.5, 6.3, 9.1]
    found = ch.layers(heights)
    assert [layer.patches for layer in found] == [8, 10]
    assert found[0].height_km == pytest.approx(1.235, abs=0.01)
    assert ch.layers([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0]) == []
