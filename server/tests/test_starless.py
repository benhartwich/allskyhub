"""A night photo without its stars (SPEC §6.11)."""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path

import cv2
import numpy as np
import numpy.typing as npt
import pytest

from allskyhub_server.devices import starless
from allskyhub_solve.solve import Solution

U8 = npt.NDArray[np.uint8]
W, H = 1920, 1080
STARS = [(300 + 130 * i, 250 + 97 * (i % 5)) for i in range(10)]
PLACE = (50.04, 10.39)


def _sky() -> npt.NDArray[np.float32]:
    """A grainy sky that brightens to the right, with dark branches at the left."""
    rng = np.random.default_rng(3)
    sky = rng.normal(0.0, 2.0, (H, W, 3)).astype(np.float32)
    sky += np.linspace(35.0, 70.0, W, dtype=np.float32)[None, :, None]
    for i in range(12):
        cv2.line(sky, (0, 60 * i), (220, 60 * i + 90), (12.0, 10.0, 9.0), 3)
    return sky


def _light(sky: npt.NDArray[np.float32], x: int, y: int, height: float, sigma: float) -> None:
    yy, xx = np.mgrid[:H, :W]
    spot = height * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2 * sigma**2))
    sky += spot[..., None].astype(np.float32)


def _photo(sky: npt.NDArray[np.float32]) -> U8:
    return np.minimum(np.maximum(sky, 0.0), 255.0).astype(np.uint8)


def _same(a: U8, b: U8) -> bool:
    return a.shape == b.shape and bool((a == b).all())


def test_stars_go_and_everything_else_stays() -> None:
    sky = _sky()
    bare = _photo(sky)
    for i, (x, y) in enumerate(STARS):
        _light(sky, x, y, 60.0 + 15 * i, 1.6)
    cv2.line(sky, (900, 900), (1300, 960), (160.0, 160.0, 160.0), 2)  # a satellite
    photo = _photo(sky)
    out = starless.without(photo)
    for x, y in STARS:
        box = (slice(y - 8, y + 9), slice(x - 8, x + 9))
        # The sky's own level and its grain, not a smooth dot.
        assert abs(float(out[box].mean()) - float(bare[box].mean())) < 1.5
        assert float(out[box].max()) < float(bare[box].max()) + 6
        assert float(out[box].std()) > 0.6 * float(bare[box].std())
    changed = (out != photo).any(axis=2)
    assert changed.mean() < 0.02
    assert _same(out[880:980, 880:1320], photo[880:980, 880:1320])
    assert changed[:, :215].mean() < 0.005


def test_a_photo_without_stars_stays_as_it_is() -> None:
    flat = np.full((H, W, 3), 40, np.uint8)
    assert _same(starless.without(flat), flat)


def test_the_moon_stays() -> None:
    sky = _sky()
    _light(sky, 1200, 400, 300.0, 3.5)
    _light(sky, *STARS[0], 120.0, 1.6)
    photo = _photo(sky)
    moon = (slice(370, 431), slice(1170, 1231))
    star = (slice(STARS[0][1] - 3, STARS[0][1] + 4), slice(STARS[0][0] - 3, STARS[0][0] + 4))
    assert starless.without(photo)[moon].max() < 90  # as small and round as a bright planet
    near = starless.Moon((1230 / W, 420 / W, 80 / W))
    for known in (near, starless.Moon()):
        out = starless.without(photo, known)
        assert _same(out[moon], photo[moon])
        assert out[star].max() < 70


def test_nothing_goes_around_a_large_bright_light() -> None:
    sky = _sky()
    cv2.circle(sky, (1200, 400), 40, (255.0, 255.0, 255.0), -1)
    _light(sky, 1262, 400, 120.0, 1.6)  # a ray's end or a drop beside it
    _light(sky, *STARS[0], 120.0, 1.6)
    photo = _photo(sky)
    out = starless.without(photo)
    assert _same(out[330:470, 1130:1275], photo[330:470, 1130:1275])
    assert out[STARS[0][1], STARS[0][0]].max() < 70


def test_where_the_moon_may_be() -> None:
    sol = Solution(cx=1920.0, cy=1080.0, a1=1000.0, a3=0.0, rot=0.0, flip=-1.0,
                   tilt_east=0.0, tilt_north=0.0, stars=30, rms_px=1.0, rms_deg=0.1,
                   width=3840, height=2160)  # fmt: skip
    up = dt.datetime(2026, 12, 24, 23, 0, tzinfo=dt.UTC)  # full moon, high at midnight
    down = dt.datetime(2026, 12, 24, 11, 0, tzinfo=dt.UTC)
    found = starless.moon_at(up, PLACE, sol)
    assert found is not None
    assert found.place is not None
    x, y, radius = found.place
    assert np.hypot(x - 0.5, y - 1080 / 3840) < 45 / 90 * 1000 / 3840  # above 45°
    assert radius == pytest.approx(1000 / 90 * 7 / 3840)
    assert starless.moon_at(down, PLACE, sol) is None
    assert starless.moon_at(up, PLACE, None) == starless.Moon()
    assert starless.moon_at(down, None, sol) == starless.Moon()  # nobody knows


def test_a_file_that_is_no_picture(tmp_path: Path) -> None:
    path = tmp_path / "a.jpg"
    path.write_bytes(b"\xff\xd8\xffnothing")
    with pytest.raises(ValueError, match="not a picture"):
        starless.jpeg(path, None)


async def test_one_at_a_time_and_few_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    running: list[int] = []
    most = 0
    gate = asyncio.Event()

    async def slow(*_: object) -> bytes:
        nonlocal most
        running.append(1)
        most = max(most, len(running))
        await gate.wait()
        running.pop()
        return b"x"

    monkeypatch.setattr(asyncio, "to_thread", slow)
    worker = starless.Starless()
    asked = [
        asyncio.create_task(worker.jpeg(tmp_path / "a.jpg", None)) for _ in range(starless.WAITING)
    ]
    await asyncio.sleep(0)
    with pytest.raises(starless.Busy):
        await worker.jpeg(tmp_path / "a.jpg", None)
    gate.set()
    assert await asyncio.gather(*asked) == [b"x"] * starless.WAITING
    assert most == 1
    assert await worker.jpeg(tmp_path / "a.jpg", None) == b"x"
