"""The hub's deep stack of a night with clouds (SPEC §5.2 "On the hub")."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import numpy as np
import numpy.typing as npt
import pytest

from allskyhub_protocol import FrameInfo, Mode
from allskyhub_solve.solve import STARS_MAG4, Solution, alt_az, sidereal_deg
from allskyhub_stack import clouds
from allskyhub_stack import deepstack as ds

HW = HH = 480  # the linear frame; the stored one is twice as large
SOL = Solution(cx=480.0, cy=480.0, a1=456.0, a3=0.0, rot=20.0, flip=-1.0, tilt_east=0.0,
               tilt_north=0.0, stars=30, rms_px=1.0, rms_deg=0.1, width=960,
               height=960)  # fmt: skip
LAT, LON = 50.04, 10.39  # the allowed made-up place
START = datetime(2026, 10, 10, 19, 0, tzinfo=UTC)  # new moon, dark
PLACE = ds.Place(SOL, LAT, LON)
VEGA = (279.2341, 38.783)
SKY = 4000.0
U16 = npt.NDArray[np.uint16]


def _frame(i: int) -> FrameInfo:
    return FrameInfo.model_validate(
        {
            "captured_at": START + timedelta(minutes=8 * i), "night_id": "20261010",
            "name": f"f{i:03d}.jpg", "mode": Mode.NIGHT, "exposure_us": 30_000_000, "gain": 200.0,
            "mean": 0.1, "sun_elevation": -30.0, "profile": "sim", "linear": True,
            "wb": {"red": 1.0, "blue": 1.0},
        }
    )  # fmt: skip


def _render(i: int, *, cloud: bool = False, overcast: bool = False) -> U16:
    """Stars over a sky glow; a cloud covers the left part of the sky, a roof stands above."""
    at = _frame(i).captured_at
    rows = json.loads(STARS_MAG4.read_text())["stars"]
    ra, dec = np.array([r[0] for r in rows]), np.array([r[1] for r in rows])
    alt, az = alt_az(ra, dec, sidereal_deg(at, LON), LAT)
    x, y = SOL.project(alt[alt > 5], az[alt > 5])
    yy, xx = np.mgrid[:HH, :HW]
    img = np.full((HH, HW, 3), SKY)
    for xs, ys in zip(x.tolist(), y.tolist(), strict=True):
        spot = np.exp(-((xx - xs / 2) ** 2 + (yy - ys / 2) ** 2) / 1.6)
        img += 15000.0 * spot[..., None]
    if cloud:
        img[:, :190] = img[:, :190] * 0.3 + 9000.0
    if overcast:
        img[:] = 14000.0
    rng = np.random.default_rng(i)
    img += rng.normal(0.0, 80.0, img.shape) + 2000.0
    img[np.hypot(xx - HW / 2, yy - HH / 2) > 0.98 * HW / 2] = 2000.0
    return np.minimum(np.maximum(img, 0), 65535).astype(np.uint16)


def _vega(at: datetime) -> tuple[int, int]:
    alt, az = alt_az(np.array([VEGA[0]]), np.array([VEGA[1]]), sidereal_deg(at, LON), LAT)
    x, y = SOL.project(alt, az)
    return round(float(x[0]) / 2), round(float(y[0]) / 2)


def test_frames_are_chosen_by_their_stars() -> None:
    hour = 3600.0
    # Clear, then five cloudy hours with one thinner spot, then another part of the sky
    # with fewer stars.
    counts = [900, 950, 300, 1000, 40, 60, 200, 50, 45, 500, 520, 510, 100]
    at = [0.0, 0.1, 0.2, 0.3, 3, 4, 5, 6, 7, 10, 10.1, 10.2, 10.3]
    assert clouds.choose(counts, [h * hour for h in at]) == [0, 1, 3, 9, 10, 11]
    assert clouds.choose([3, 4, 5], [0.0, 1.0, 2.0]) == []  # noise is no sky
    assert clouds.choose([], []) == []


def test_clouds_leave_no_veil(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO")
    frames = [_frame(i) for i in range(32)]
    cloudy = {3, 4, 5, 6, 7, 20, 21, 22, 23}
    images = {
        f.name: _render(i, cloud=i in cloudy, overcast=i in (12, 13)) for i, f in enumerate(frames)
    }

    def read(f: FrameInfo) -> U16 | None:
        return images[f.name]

    out = clouds.stack(frames, read, PLACE)
    assert out is not None
    assert 20 <= out.frames <= 30  # not the overcast ones
    assert "with a clear sky" in caplog.text
    assert out.linear.shape == (HH, HW, 3)
    # The picture is a square with a round cut-out of the sky.
    side = out.image.shape[0]
    assert out.image.shape == (side, side, 3)
    assert side > HH // 3
    assert not out.image[0, 0].any()
    assert int(out.image[side // 2 - 9 : side // 2 + 9, side // 2 - 9 : side // 2 + 9].max()) > 20
    # The clouds were 9000 bright: next to nothing of them is left in the sky.
    green = out.linear[..., 1][out.sky]
    ordered: list[float] = sorted(green.tolist())
    assert ordered[int(0.9 * len(ordered))] - ordered[int(0.1 * len(ordered))] < 300
    # The stars stand still and keep their light.
    chosen = [f for i, f in enumerate(frames) if i not in (12, 13)]
    best = max(
        float(out.linear[y - 3 : y + 4, x - 3 : x + 4, 1].max())
        for x, y in (_vega(f.captured_at) for f in chosen)
    )
    assert best > 7000


def test_an_overcast_night_gives_no_stack() -> None:
    frames = [_frame(i) for i in range(24)]
    images = {f.name: _render(i, overcast=i > 10) for i, f in enumerate(frames)}
    assert clouds.stack(frames, lambda f: images[f.name], PLACE) is None
    assert clouds.stack(frames[:10], lambda f: images[f.name], PLACE) is None
    assert clouds.stack(frames, lambda _: None, PLACE) is None


def test_a_cloud_counts_less_than_a_clear_place() -> None:
    levels = np.full((20, 12, 16, 3), 1000.0, np.float32)
    levels[4, :, :6] = 2000.0
    weights = clouds._weights(levels, np.ones((12, 16), np.float32))  # pyright: ignore[reportPrivateUsage]
    assert float(weights[4, 6, 2]) < 0.1 * float(weights[5, 6, 2])
    assert float(weights[4, 6, 14]) > 0.8 * float(weights[5, 6, 14])


def test_the_maps_have_no_seam_where_the_sky_ends() -> None:
    turn = ds._Turn(SOL, LAT, (HW, HH), 960)  # pyright: ignore[reportPrivateUsage]
    mx, my = clouds._maps(turn, 3600.0)  # pyright: ignore[reportPrivateUsage]
    inside = (mx[:, 1:] > -1) & (mx[:, :-1] > -1)
    assert inside.any()
    assert float(np.abs(mx[:, 1:] - mx[:, :-1])[inside].max()) < 2.0
    assert float(np.abs(my[:, 1:] - my[:, :-1])[inside].max()) < 2.0


def test_the_milky_way_stays_when_the_gradient_goes() -> None:
    h, w = 540, 960
    yy, xx = np.mgrid[:h, :w].astype(np.float32)
    band = np.abs(yy - 270) < 130
    glow = 300.0 * np.exp(-(((yy - 270) / 50.0) ** 2))
    ramp = 2.0 * xx
    rng = np.random.default_rng(1)
    image = np.empty((h, w, 3), np.float32)
    for c, share in enumerate((1.0, 0.8, 1.2)):
        image[..., c] = glow + share * ramp + rng.normal(0.0, 5.0, (h, w))
    covered = np.ones((h, w), dtype=np.bool_)
    out, levels = clouds.develop(image, covered, band)
    assert len(levels) == 3
    grey = out.mean(axis=2)
    mid = grey.shape[0] // 2
    sky = [float(np.median(grey[mid - 180 : mid - 140, x : x + 60]))
           for x in (mid - 150, mid - 30, mid + 90)]  # fmt: skip
    assert max(sky) - min(sky) < 12
    assert float(np.median(grey[mid - 8 : mid + 8, mid - 180 : mid + 180])) > max(sky) + 60
    empty, none = clouds.develop(image, np.zeros((h, w), dtype=np.bool_), band)
    assert not empty.any()
    assert none == []


def test_the_picture_is_the_largest_circle_in_the_sky() -> None:
    covered = np.zeros((300, 500), dtype=np.bool_)
    covered[20:280, 40:460] = True
    covered[:140, :230] = False  # a tree
    x, y, radius = clouds._circle(covered)  # pyright: ignore[reportPrivateUsage]
    yy, xx = np.mgrid[:300, :500]
    assert covered[np.hypot(xx - x, yy - y) < radius * 0.97].all()
    assert 110 < radius <= 131
    ones = np.ones((300, 500, 3), np.float32)
    cut = clouds._cut(ones, covered, 1.0)  # pyright: ignore[reportPrivateUsage]
    side = cut.shape[0]
    assert cut.shape == (side, side, 3)
    assert int(cut[side // 2, side // 2, 0]) == 255
    assert not cut[:4].any()
    assert not cut[:, -4:].any()
    # Where the circle meets the frame's edge the square is still whole.
    full = clouds._cut(ones, np.ones((300, 500), dtype=np.bool_), 0.0)  # pyright: ignore[reportPrivateUsage]
    assert full.shape[0] == full.shape[1] >= 299


def test_the_glow_that_moves_is_told_from_the_one_that_stays() -> None:
    n, ch, cw = 30, 24, 40
    yy, xx = np.mgrid[:ch, :cw]
    way = 300.0 * np.exp(-(((yy - 12) / 2.5) ** 2))  # a band in the sky ...
    dome = 4000.0 + 6.0 * (yy - 5.0) ** 2 + 20.0 * xx  # ... and light domes, brighter below
    levels = np.empty((n, ch, cw, 3), np.float32)
    sky_at = np.full((n, ch, cw), -1, np.int64)
    for i in range(n):
        move = i // 2 - 7  # the sky moves by a cell every second frame
        at = yy + move
        on = (at >= 0) & (at < ch)
        sky_at[i][on] = at[on] * cw + xx[on]
        moved = 300.0 * np.exp(-(((at - 12) / 2.5) ** 2))
        for c in range(3):
            levels[i, :, :, c] = dome + moved + 3.0 * i + 2.0 * (i % 5) * xx / cw
    band = np.abs(yy - 12) <= 7
    found = clouds._glow(levels, np.ones((n, ch, cw), np.float32), sky_at, band)  # pyright: ignore[reportPrivateUsage]
    assert not found[~band].any()
    # Its height above its edges, on both sides alike.
    middle = float(np.median(found[12, 5:35, 1]))
    above, below = float(np.median(found[6, 5:35, 1])), float(np.median(found[18, 5:35, 1]))
    assert middle - above == pytest.approx(300.0, rel=0.2)
    assert middle - below == pytest.approx(300.0, rel=0.2)
    assert float(np.abs(way[12] - 300.0).max()) < 1e-6
    none = clouds._glow(levels, np.zeros((n, ch, cw), np.float32), sky_at, band)  # pyright: ignore[reportPrivateUsage]
    assert not none.any()


def test_stars_keep_their_colour_and_are_fine() -> None:
    h, w = 540, 960
    rng = np.random.default_rng(2)
    image = rng.normal(0.0, 20.0, (h, w, 3)).astype(np.float32)
    yy, xx = np.mgrid[:h, :w]
    for i in range(150):
        x, y = 260 + (i % 15) * 31, 60 + (i // 15) * 43
        spot = np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / 2.2)
        tint = (1.4, 1.0, 0.7) if i == 82 else (1.0, 1.0, 1.0)
        for c in range(3):
            image[..., c] += 6000.0 * tint[c] * spot
    covered = np.ones((h, w), dtype=np.bool_)
    out, _ = clouds.develop(image, covered, np.zeros((h, w), dtype=np.bool_))
    mid = out.shape[0] // 2
    x, y = 260 + 7 * 31 - w // 2 + mid, 60 + 5 * 43 - h // 2 + mid
    box = out[y - 12 : y + 13, x - 12 : x + 13].astype(int)
    peak = box.sum(axis=2) == box.sum(axis=2).max()
    red, _green, blue = box[peak][0]
    assert red > blue + 40
    assert int((box.sum(axis=2) > 0.5 * box.sum(axis=2).max()).sum()) < 40


def test_a_frame_beside_the_stack_is_put_onto_it() -> None:
    h, w = 300, 400
    rng = np.random.default_rng(3)
    yy, xx = np.mgrid[:h, :w].astype(np.float32)
    here = np.zeros((h, w, 3), np.float32)
    beside = np.zeros((h, w), np.float32)
    for y in range(25, h - 20, 25):
        for x in range(25, w - 20, 25):
            px, py = x + rng.uniform(-0.5, 0.5), y + rng.uniform(-0.5, 0.5)
            here += 8000 * np.exp(-((xx - px) ** 2 + (yy - py) ** 2) / 2.5)[..., None]
            # Further right the more to the right of the picture, and a little up.
            away = 0.2 + 0.4 * x / w
            beside += 8000 * np.exp(-((xx - px - away) ** 2 + (yy - py + 0.3) ** 2) / 2.5)
    here += rng.normal(0.0, 10.0, here.shape).astype(np.float32)
    covered = np.ones((h, w), dtype=np.bool_)
    marks = clouds._marks(here, covered)  # pyright: ignore[reportPrivateUsage]
    assert len(marks) > 100
    shift = clouds._shifts(beside, here[..., 1], marks)  # pyright: ignore[reportPrivateUsage]
    assert shift is not None
    right, down = shift(xx, yy)
    assert float(right[150, 100]) == pytest.approx(0.3, abs=0.08)
    assert float(right[150, 300]) == pytest.approx(0.5, abs=0.08)
    assert float(down[150, 200]) == pytest.approx(-0.3, abs=0.08)
    # Where the frame has no sky its stars are missing: they do not count as in place.
    part = beside.copy()
    part[:, 230:] = 0.0
    shift = clouds._shifts(part, here[..., 1], marks)  # pyright: ignore[reportPrivateUsage]
    assert shift is not None
    assert float(shift(xx, yy)[0][150, 100]) == pytest.approx(0.3, abs=0.08)
    assert float(shift(xx, yy)[1][150, 200]) == pytest.approx(-0.3, abs=0.08)
    # With too few stars the lens is trusted as it is.
    assert clouds._shifts(beside, here[..., 1], marks[:20]) is None  # pyright: ignore[reportPrivateUsage]
