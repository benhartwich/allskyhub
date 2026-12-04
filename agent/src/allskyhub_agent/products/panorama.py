"""The night's panorama video (SPEC §5.2, roadmap R7).

Every night frame's horizon is unwrapped with the plate-solved lens (SPEC §4.8) into a 360°
strip from the horizon up to 40° altitude, north at the left edge and east to its right.
Below it a camera window 90° wide shows the same band larger and turns once around the
horizon over the video; a frame on the strip marks where it looks. Below the horizon and
outside the image stays black.
"""

# OpenCV's type stubs leave many return types unknown; the numbers are checked here.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

import cv2
import numpy as np
import numpy.typing as npt
from PIL import Image as PILImage

from allskyhub_agent.products import video
from allskyhub_solve.solve import Solution

log = logging.getLogger(__name__)

F = npt.NDArray[np.float64]
F32 = npt.NDArray[np.float32]
U8 = npt.NDArray[np.uint8]

TOP_ALT = 40.0
WINDOW_DEG = 90.0
WIDTH = 1920
SMALL_WIDTH = 1280
GRID = 4  # the window's lens maps are evaluated every GRID px and interpolated between
MIN_FRAMES = 10
BOX = (255, 255, 255)


def _even(v: float) -> int:
    return max(2, round(v / 2) * 2)


class Unwrap:
    """Lens maps from the panorama's pixels into a frame of ``frame_size``."""

    def __init__(self, sol: Solution, frame_size: tuple[int, int], width: int) -> None:
        self.sol = sol
        fw, _ = frame_size
        self.scale = fw / sol.width if sol.width else 1.0  # solved px -> frame px
        self.width = width
        self.strip_h = _even(width * TOP_ALT / 360.0)
        self.window_h = _even(width * TOP_ALT / WINDOW_DEG)
        gx, gy = np.meshgrid(
            (np.arange(width, dtype=np.float64) + 0.5) * 360.0 / width,
            TOP_ALT - (np.arange(self.strip_h, dtype=np.float64) + 0.5) * TOP_ALT / self.strip_h,
        )
        self.strip_maps = self._maps(gy, gx)
        # The window's grid, as offsets from its centre azimuth.
        wy, wx = np.mgrid[0 : self.window_h + GRID : GRID, 0 : width + GRID : GRID].astype(
            np.float64
        )
        self._grid = wx.shape
        self._w_alt = TOP_ALT - (wy + 0.5) * TOP_ALT / self.window_h
        self._w_daz = (wx + 0.5) * WINDOW_DEG / width - WINDOW_DEG / 2.0

    @property
    def size(self) -> tuple[int, int]:
        return self.width, self.strip_h + self.window_h

    def _maps(self, alt: F, az: F) -> tuple[F32, F32]:
        x, y = self.sol.project(alt.ravel(), az.ravel())
        x, y = x * self.scale, y * self.scale
        bad = ~(np.isfinite(x) & np.isfinite(y))
        x[bad], y[bad] = -1.0, -1.0
        return (
            np.asarray(x.reshape(alt.shape), dtype=np.float32),
            np.asarray(y.reshape(alt.shape), dtype=np.float32),
        )

    def window_maps(self, centre_az: float) -> tuple[F32, F32]:
        mx, my = self._maps(self._w_alt, (self._w_daz + centre_az) % 360.0)
        size = (self.width, self.window_h)
        return (
            np.asarray(cv2.resize(mx, size, interpolation=cv2.INTER_LINEAR), dtype=np.float32),
            np.asarray(cv2.resize(my, size, interpolation=cv2.INTER_LINEAR), dtype=np.float32),
        )

    def render(self, img: U8, centre_az: float) -> U8:
        """One video frame: the strip with the window's frame on it, the window below."""
        out = np.empty((self.strip_h + self.window_h, self.width, 3), dtype=np.uint8)
        sx, sy = self.strip_maps
        out[: self.strip_h] = cv2.remap(img, sx, sy, cv2.INTER_LINEAR,
                                        borderMode=cv2.BORDER_CONSTANT, borderValue=0)  # fmt: skip
        wx, wy = self.window_maps(centre_az)
        out[self.strip_h :] = cv2.remap(img, wx, wy, cv2.INTER_LINEAR,
                                        borderMode=cv2.BORDER_CONSTANT, borderValue=0)  # fmt: skip
        self._box(out, centre_az)
        return out

    def _box(self, out: U8, centre_az: float) -> None:
        w = self.width
        x0 = round((centre_az - WINDOW_DEG / 2.0) / 360.0 * w)
        cols = np.arange(x0, x0 + round(WINDOW_DEG / 360.0 * w)) % w
        out[0:2, cols] = BOX
        out[self.strip_h - 2 : self.strip_h, cols] = BOX
        for c in (cols[0], cols[1], cols[-2], cols[-1]):
            out[: self.strip_h, c] = BOX


def _load(path: Path) -> U8 | None:
    try:
        with PILImage.open(path) as im:
            return np.asarray(im.convert("RGB"), dtype=np.uint8)
    except OSError:
        log.warning("panorama: cannot read %s, skipped", path)
        return None


def build(
    paths: list[Path],
    sol: Solution,
    out: Path,
    *,
    fps: int,
    crf: int,
    ffmpeg: str,
    memory_total: int | None = None,
) -> tuple[int, U8] | str:
    """Write ``panorama.mp4``; the number of video frames and the middle one (for the
    thumbnail), else why not."""
    if len(paths) < MIN_FRAMES:
        return f"fewer than {MIN_FRAMES} night frames"
    try:
        with PILImage.open(paths[0]) as im:
            frame_size = im.size
    except OSError:
        return "first frame unreadable"
    width = SMALL_WIDTH if video.small_memory(memory_total) else WIDTH
    unwrap = Unwrap(sol, frame_size, width)
    middle: list[U8] = []
    count = 0

    def frames() -> Iterator[U8]:
        nonlocal count
        for i, path in enumerate(paths):
            img = _load(path)
            if img is None or (img.shape[1], img.shape[0]) != frame_size:
                continue
            frame = unwrap.render(img, 360.0 * i / len(paths))
            if i >= len(paths) // 2 and not middle:
                middle.append(frame)
            count += 1
            yield frame

    reason = video.encode(frames(), unwrap.size, out, fps, crf, ffmpeg)
    if reason is not None:
        return reason
    return count, middle[0]
