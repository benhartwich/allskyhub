"""Roadmap R7: the panorama and the starogram videos of a night (SPEC §5.2)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import numpy.typing as npt
import pytest
from PIL import Image

from allskyhub_agent.products import panorama, starogram, video
from allskyhub_agent.products.build import (
    PANORAMA,
    STAROGRAM,
    ProductConfig,
    build_night,
    night_products,
)
from allskyhub_agent.products.deepstack import Place
from allskyhub_agent.store.images import ImageStore
from allskyhub_protocol import FrameInfo, Mode, ProductKind
from allskyhub_solve.solve import Solution

HAVE_FFMPEG = shutil.which("ffmpeg") is not None
needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not installed")

W = H = 400
SOL = Solution(cx=200.0, cy=200.0, a1=190.0, a3=0.0, rot=20.0, flip=-1.0, tilt_east=0.0,
               tilt_north=0.0, stars=30, rms_px=1.0, rms_deg=0.1, width=W, height=H)  # fmt: skip
START = datetime(2026, 10, 10, 21, 0, tzinfo=UTC)
NIGHT = "20261010"


def _spot(alt: float, az: float, scale: float = 1.0) -> tuple[int, int]:
    x, y = SOL.project(np.array([alt]), np.array([az]))
    return round(float(x[0]) * scale), round(float(y[0]) * scale)


def _centre(img: npt.NDArray[np.uint8], lo: int = 120) -> tuple[float, float]:
    """(x, y) of the star's light, the drawn window frame (pure white) left out."""
    total = img.astype(np.int32).sum(axis=2)
    total[total >= 765] = 0
    ys, xs = np.nonzero(total > 3 * lo)
    return float(xs.mean()), float(ys.mean())


def _dark(size: int = W) -> npt.NDArray[np.uint8]:
    return np.full((size, size, 3), 10, dtype=np.uint8)


def test_the_strip_puts_east_at_a_quarter_and_low_at_the_bottom() -> None:
    """A light 10° above the east horizon lands a quarter across, near the bottom."""
    img = _dark()
    x, y = _spot(10.0, 90.0)
    img[y - 3 : y + 4, x - 3 : x + 4] = 250
    unwrap = panorama.Unwrap(SOL, (W, H), 720)
    assert unwrap.size == (720, 80 + 320)
    frame = unwrap.render(img, 270.0)  # the window looks west, away from the light
    sx, sy = _centre(frame[: unwrap.strip_h])
    assert abs(sx - 180) <= 2  # 90° of 360° at 720 px
    assert abs(sy - unwrap.strip_h * 30 / 40) <= 2  # 10° up from the bottom of 0..40°
    window = frame[unwrap.strip_h :]
    assert window.max() < 200  # not in the western window


def test_the_window_follows_its_azimuth_and_is_marked_on_the_strip() -> None:
    img = _dark()
    x, y = _spot(20.0, 90.0)
    img[y - 3 : y + 4, x - 3 : x + 4] = 250
    unwrap = panorama.Unwrap(SOL, (W, H), 720)
    frame = unwrap.render(img, 90.0)
    wx, wy = _centre(frame[unwrap.strip_h :])
    assert abs(wx - 360) <= 4  # straight ahead in the window's middle
    assert abs(wy - unwrap.window_h / 2) <= 4  # 20° of 0..40°
    # The window's frame on the strip spans azimuth 45..135°: columns 90..270.
    top = frame[0, :, 0]
    assert top[100] == 255
    assert top[260] == 255
    assert top[300] != 255


def test_a_frame_of_another_size_is_scaled_to_the_solved_one() -> None:
    img = _dark(800)
    x, y = _spot(10.0, 90.0, scale=2.0)
    img[y - 6 : y + 7, x - 6 : x + 7] = 250
    unwrap = panorama.Unwrap(SOL, (800, 800), 720)
    sx, _ = _centre(unwrap.render(img, 270.0)[: unwrap.strip_h])
    assert abs(sx - 180) <= 2


def test_starogram_layout_fits_and_never_enlarges() -> None:
    assert starogram.layout((3096, 2080), (1920, 1080)) == (1354, 910, 168)
    w, h, kh = starogram.layout((400, 400), (1920, 1080))
    assert (w, h, kh) == (400, 400, 50)
    w, h, kh = starogram.layout((4056, 3040), (1280, 720))
    assert h + kh <= 720
    assert w <= 1280
    assert w % 2 == h % 2 == kh % 2 == 0


def test_small_memory() -> None:
    assert video.small_memory(512 * 1024 * 1024)
    assert not video.small_memory(4 * 1024 * 1024 * 1024)
    assert not video.small_memory(None)


def _store(tmp_path: Path, n: int = 12) -> ImageStore:
    """A night of n frames with a star moving from east to south (keogram changes)."""
    store = ImageStore(tmp_path, UTC)
    folder = store.night_dir(NIGHT)
    folder.mkdir(parents=True)
    lines: list[str] = []
    for i in range(n):
        img = _dark()
        x, y = _spot(15.0 + i, 90.0 + 8 * i)
        img[y - 2 : y + 3, x - 2 : x + 3] = 240
        name = f"f{i:03d}.jpg"
        Image.fromarray(img).save(folder / name, quality=95)
        info = FrameInfo.model_validate({
            "captured_at": START + timedelta(minutes=5 * i), "night_id": NIGHT, "name": name,
            "mode": Mode.NIGHT, "exposure_us": 30_000_000, "gain": 200.0, "mean": 0.05,
            "sun_elevation": -30.0, "profile": "sim",
        })  # fmt: skip
        lines.append(info.model_dump_json())
    (folder / "frames.jsonl").write_text("\n".join(lines) + "\n")
    return store


def _probe(path: Path) -> tuple[int, int, int]:
    """Width, height and frame count of a video, read back by decoding it."""
    res = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", str(path), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, check=True,
    )  # fmt: skip
    found = re.search(r"Video: .*?(\d{2,5})x(\d{2,5})", res.stderr.decode())
    assert found is not None
    w, h = int(found[1]), int(found[2])
    return w, h, len(res.stdout) // (w * h * 3)


@needs_ffmpeg
def test_both_videos_are_built_announced_and_timed(tmp_path: Path) -> None:
    store = _store(tmp_path)
    cfg = ProductConfig(keogram=False, startrails=False, deepstack=False, timelapse=False,
                        panorama=True, starogram=True)  # fmt: skip
    result = build_night(store, NIGHT, cfg, place=Place(SOL, 50.04, 10.39))
    assert result.built == [PANORAMA, STAROGRAM], result.skipped
    folder = store.night_dir(NIGHT)
    assert _probe(folder / PANORAMA) == (1920, 214 + 854, 12)
    assert _probe(folder / STAROGRAM) == (400, 450, 12)
    assert (folder / "thumbnails" / "panorama.jpg").is_file()
    assert (folder / "thumbnails" / "starogram.jpg").is_file()
    manifest = json.loads((folder / "products.json").read_text())
    assert manifest["duration_s"] == {PANORAMA: 0.5, STAROGRAM: 0.5}
    products = night_products(store, NIGHT)
    assert products is not None
    kinds = {p.kind: p for p in products.products}
    assert kinds[ProductKind.PANORAMA].content_type == "video/mp4"
    assert kinds[ProductKind.STAROGRAM].duration_s == 0.5


@needs_ffmpeg
def test_starogram_trails_grow_and_keep_what_was(tmp_path: Path) -> None:
    store = _store(tmp_path)
    folder = store.night_dir(NIGHT)
    paths = sorted(folder.glob("f*.jpg"))
    made = starogram.build(paths, tmp_path / "s.mp4", fps=25, crf=18, ffmpeg="ffmpeg")
    assert not isinstance(made, str)
    count, last = made
    assert count == 12
    # The last frame holds every position of the star, the first one's too.
    for i in (0, 11):
        x, y = _spot(15.0 + i, 90.0 + 8 * i)
        assert last[y, x].min() > 150
    # The keogram strip is filled across.
    assert last[400:, 5:-5].mean() > 5


def test_off_by_default_and_skipped_without_orientation(tmp_path: Path) -> None:
    store = _store(tmp_path)
    result = build_night(store, NIGHT, ProductConfig(ffmpeg="no-such-ffmpeg"))
    assert result.skipped[PANORAMA] == "switched off"
    assert result.skipped[STAROGRAM] == "switched off"
    result = build_night(
        store, NIGHT, ProductConfig(ffmpeg="no-such-ffmpeg", panorama=True, starogram=True)
    )
    assert result.skipped[PANORAMA] == "no orientation"
    assert result.skipped[STAROGRAM] == "ffmpeg not found"


def test_starogram_needs_enough_dark_frames(tmp_path: Path) -> None:
    store = _store(tmp_path, n=5)
    result = build_night(store, NIGHT, ProductConfig(ffmpeg="no-such-ffmpeg", starogram=True))
    assert result.skipped[STAROGRAM].startswith("fewer than 10 frames")


def _fake_ffmpeg(tmp_path: Path, body: str) -> str:
    exe = tmp_path / "fake-ffmpeg"
    exe.write_text("#!/bin/sh\n" + body + "\n")
    exe.chmod(0o755)
    return str(exe)


def _frames(n: int) -> Iterator[npt.NDArray[np.uint8]]:
    for _ in range(n):
        yield np.zeros((400, 400, 3), dtype=np.uint8)


def test_a_failing_ffmpeg_reports_its_error(tmp_path: Path) -> None:
    """It exits before taking a frame: its message counts, not "fewer than 2 frames"."""
    ffmpeg = _fake_ffmpeg(tmp_path, 'echo "Unknown encoder libx264" >&2; exit 1')
    reason = video.encode(_frames(5), (400, 400), tmp_path / "v.mp4", 25, 23, ffmpeg)
    assert reason == "ffmpeg failed (exit 1): Unknown encoder libx264"
    assert not (tmp_path / "v.tmp.mp4").exists()


def test_a_hung_ffmpeg_is_stopped(tmp_path: Path) -> None:
    """It takes no input: the full pipe would block the worker for ever."""
    ffmpeg = _fake_ffmpeg(tmp_path, "exec sleep 60")
    started = time.monotonic()
    reason = video.encode(_frames(5), (400, 400), tmp_path / "v.mp4", 25, 23, ffmpeg, stall_s=0.5)
    assert reason == "ffmpeg hung (no frame taken for 0.5 s), stopped"
    assert time.monotonic() - started < 10
