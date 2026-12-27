"""Raw sensor frames (SPEC §4.15): the 8-bit picture the camera's own conversion gave, and
the linear frame for the deep stack.

A raw frame is the sensor's Bayer mosaic in 16 bits (a 12-bit sensor fills the upper 12).
"""

from __future__ import annotations

from enum import IntEnum
from functools import lru_cache

import cv2
import numpy as np
import numpy.typing as npt

U8 = npt.NDArray[np.uint8]
U16 = npt.NDArray[np.uint16]

PNG_LEVEL = 1  # SPEC §4.15: the noise does not compress, and more costs seconds on a Pi


class Bayer(IntEnum):
    """The colours of the first two pixels of the first row; the numbers are the ZWO SDK's."""

    RG = 0
    BG = 1
    GR = 2
    GB = 3


_DEMOSAIC = {
    Bayer.RG: cv2.COLOR_BayerRGGB2RGB,
    Bayer.BG: cv2.COLOR_BayerBGGR2RGB,
    Bayer.GR: cv2.COLOR_BayerGRBG2RGB,
    Bayer.GB: cv2.COLOR_BayerGBRG2RGB,
}
# Edge-aware: interpolates along edges, not across them. Slower; for comparisons.
_DEMOSAIC_EA = {
    Bayer.RG: cv2.COLOR_BayerRGGB2RGB_EA,
    Bayer.BG: cv2.COLOR_BayerBGGR2RGB_EA,
    Bayer.GR: cv2.COLOR_BayerGRBG2RGB_EA,
    Bayer.GB: cv2.COLOR_BayerGBRG2RGB_EA,
}
# (row, column) of red, the two greens and blue in a cell.
_CELL = {
    Bayer.RG: ((0, 0), (0, 1), (1, 0), (1, 1)),
    Bayer.BG: ((1, 1), (0, 1), (1, 0), (0, 0)),
    Bayer.GR: ((0, 1), (0, 0), (1, 1), (1, 0)),
    Bayer.GB: ((1, 0), (0, 0), (1, 1), (0, 1)),
}


def flipped(pattern: int, flip: int) -> Bayer:
    """The pattern of a mosaic the camera hands over mirrored (the ZWO SDK's FLIP control:
    0 none, 1 horizontal, 2 vertical, 3 both). With an even width and height the first cell
    is then the mirrored one: RGGB turned by 180 degrees reads BGGR."""
    cell = _CELL[Bayer(pattern)]
    dy, dx = (flip >> 1) & 1, flip & 1
    red, blue = ((y ^ dy, x ^ dx) for y, x in (cell[0], cell[3]))
    return next(p for p, c in _CELL.items() if (c[0], c[3]) == (red, blue))


@lru_cache(maxsize=8)
def _curve(gain: float, gamma: float) -> U8:
    """16-bit value → 8-bit value: the gain, the curve, then the upper 8 bits."""
    v = np.arange(65536, dtype=np.float64) * gain / 65535.0
    v = np.minimum(v, 1.0)
    if gamma != 1.0:
        v = v**gamma
    out: U8 = np.floor(v * 65535.0 / 256.0).astype(np.uint8)
    return out


def develop(
    raw: U16,
    pattern: int,
    red: float = 1.0,
    blue: float = 1.0,
    gamma: float = 1.0,
    edge_aware: bool = False,
) -> U8:
    """The 8-bit RGB picture of a raw frame (SPEC §4.15): demosaiced (bilinear, or
    `edge_aware`), the white balance as gains on red and blue, the curve (`gamma` 1:
    linear), and the upper 8 bits."""
    code = (_DEMOSAIC_EA if edge_aware else _DEMOSAIC)[Bayer(pattern)]
    rgb: U16 = np.asarray(cv2.cvtColor(raw, code), dtype=np.uint16)
    out: U8 = np.empty(rgb.shape, dtype=np.uint8)
    for channel, gain in enumerate((red, 1.0, blue)):
        out[:, :, channel] = _curve(round(gain, 4), round(gamma, 4))[rgb[:, :, channel]]
    return out


def linear_rgb(raw: U16, pattern: int) -> U16:
    """SPEC §4.15: half the width and height, each pixel one Bayer cell (red, the mean of
    the two greens, blue), the values as the sensor gave them."""
    h, w = raw.shape[0] // 2 * 2, raw.shape[1] // 2 * 2
    (ry, rx), (ay, ax), (by, bx), (ly, lx) = _CELL[Bayer(pattern)]
    out: U16 = np.empty((h // 2, w // 2, 3), dtype=np.uint16)
    out[:, :, 0] = raw[ry:h:2, rx:w:2]
    greens = raw[ay:h:2, ax:w:2].astype(np.uint32) + raw[by:h:2, bx:w:2]
    out[:, :, 1] = ((greens + np.uint32(1)) >> np.uint32(1)).astype(np.uint16)
    out[:, :, 2] = raw[ly:h:2, lx:w:2]
    return out


def encode_png(rgb: U16) -> bytes:
    """A linear frame as a 16-bit RGB PNG."""
    ok, data = cv2.imencode(
        ".png", cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR), [cv2.IMWRITE_PNG_COMPRESSION, PNG_LEVEL]
    )
    if not ok:
        raise ValueError("cannot encode the linear frame")
    return data.tobytes()


def decode_png(data: bytes) -> U16:
    """The linear frame of `encode_png`."""
    buf = np.ndarray((len(data),), dtype=np.uint8, buffer=data)
    bgr = cv2.imdecode(buf, cv2.IMREAD_UNCHANGED)
    if bgr is None or bgr.dtype != np.uint16 or bgr.ndim != 3:  # pyright: ignore[reportUnnecessaryComparison]
        raise ValueError("not a linear frame")
    out: U16 = np.asarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB), dtype=np.uint16)
    return out
