"""Camera interface (architecture rule 2).

Real adapters (ZWO ASI SDK, libcamera) follow in M1; `SimCamera` lets everything run on a
laptop and makes the capture loop testable.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import numpy as np
import numpy.typing as npt

Image = npt.NDArray[np.uint8]
RawImage = npt.NDArray[np.uint16]


class CameraError(RuntimeError):
    """A capture failed; the runner logs it and tries again."""


class FrameDiscardedError(CameraError):
    """The camera is fine, but this exposure was only good for finding out something (SPEC
    §4.15, the Bayer pattern): the caller takes the next one at once, with its own time."""


@dataclass(frozen=True)
class CaptureRequest:
    exposure_us: int
    gain: float
    # SPEC §4.15: take the frame raw; a camera without a raw mode takes it as always.
    raw: bool = False


@dataclass(frozen=True)
class Frame:
    image: Image  # H x W x 3, RGB, 8 bit
    exposure_us: int
    gain: float
    sensor_temp_c: float | None = None
    # SPEC §4.15, only for a frame taken raw: the sensor's Bayer mosaic (H x W, 16 bit)
    # and its pattern (`process.raw.Bayer`); `image` was made from it.
    bayer: RawImage | None = None
    bayer_pattern: int = 0
    # The gains on red and blue that `bayer` still needs to look like `image` (green is 1).
    wb: tuple[float, float] | None = None


class Camera(Protocol):
    """A camera that takes one frame at a time."""

    @property
    def name(self) -> str: ...

    def capture(self, req: CaptureRequest) -> Frame: ...

    def close(self) -> None: ...
