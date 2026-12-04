"""The night's starogram video (SPEC §5.2, roadmap R7).

The star trails grow frame by frame: each video frame is the per-pixel maximum of the
startrails frames so far. Below it the keogram of the same frames runs along, filled up
to the current frame, with a line where it stands.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

import numpy as np
import numpy.typing as npt
from PIL import Image as PILImage

from allskyhub_agent.products import video

log = logging.getLogger(__name__)

U8 = npt.NDArray[np.uint8]

MAX_SIZE = (1920, 1080)
SMALL_SIZE = (1280, 720)
KEOGRAM_SHARE = 8  # the keogram strip is an eighth of the width high
BAND = 3  # px through the centre, averaged, like the keogram (§5.2)
CURSOR = 160


def _even(v: float) -> int:
    return max(2, int(v) // 2 * 2)


def layout(frame_size: tuple[int, int], max_size: tuple[int, int]) -> tuple[int, int, int]:
    """Width and height of the trails, and the keogram strip's height, so that both fit
    in ``max_size`` together and nothing is enlarged."""
    fw, fh = frame_size
    mw, mh = max_size
    s = min(1.0, mw / fw, mh / (fh + fw / KEOGRAM_SHARE))
    w = _even(fw * s)
    return w, _even(fh * s), _even(w / KEOGRAM_SHARE)


def _load(path: Path, size: tuple[int, int]) -> U8 | None:
    try:
        with PILImage.open(path) as im:
            im.draft("RGB", size)  # JPEG: decoded at a smaller scale already, much faster
            rgb = im.convert("RGB")
            if rgb.size != size:
                rgb = rgb.resize(size, PILImage.Resampling.BILINEAR)
            return np.asarray(rgb, dtype=np.uint8)
    except OSError:
        log.warning("starogram: cannot read %s, skipped", path)
        return None


def build(
    paths: list[Path],
    out: Path,
    *,
    fps: int,
    crf: int,
    ffmpeg: str,
    memory_total: int | None = None,
) -> tuple[int, U8] | str:
    """Write ``starogram.mp4`` from the startrails frames (dark, astronomical night, no
    flashes); the number of video frames and the last one (for the thumbnail), else why
    not."""
    try:
        with PILImage.open(paths[0]) as im:
            frame_size = im.size
    except (OSError, IndexError):
        return "first frame unreadable"
    w, h, kh = layout(frame_size, SMALL_SIZE if video.small_memory(memory_total) else MAX_SIZE)
    n = len(paths)
    trails: U8 | None = None
    keo = np.zeros((kh, w, 3), dtype=np.uint8)
    last: list[U8] = []
    count = 0

    def frames() -> Iterator[U8]:
        nonlocal trails, count
        for i, path in enumerate(paths):
            img = _load(path, (w, h))
            if img is None:
                continue
            if trails is None:
                trails = img.copy()
            else:
                np.maximum(trails, img, out=trails)
            x0 = max(0, w // 2 - BAND // 2)
            column = img[:, x0 : x0 + BAND].astype(np.float32).mean(axis=1)  # (h, 3)
            rows = np.linspace(0, h - 1, kh)
            band = np.empty((kh, 3), dtype=np.float32)
            for c in range(3):
                band[:, c] = np.interp(rows, np.arange(h), column[:, c])
            left, right = i * w // n, max(i * w // n + 1, (i + 1) * w // n)
            keo[:, left:right] = band.astype(np.uint8)[:, None, :]
            frame = np.empty((h + kh, w, 3), dtype=np.uint8)
            frame[:h] = trails
            frame[h:] = keo
            frame[h:, min(right, w - 1)] = CURSOR
            count += 1
            last[:] = [frame]
            yield frame

    reason = video.encode(frames(), (w, h + kh), out, fps, crf, ffmpeg)
    if reason is not None:
        return reason
    return count, last[0]
