"""Night-image denoising for the Pi (SPEC §4.14, roadmap R8, after indi-allsky #2759/#2774).

Only the stored night picture: the auto exposure, bad frames, sky values, detections and
the plate solve keep the frame as captured, so no measurement changes with the setting.
`low` takes the colour noise out (median 3 x 3 on the two chroma channels) and smooths the
brightness a little (bilateral filter, edges and stars kept); `high` does both stronger.
A 12 MP frame takes about a second on a Pi 4, run between night exposures.
"""

# OpenCV's type stubs leave many return types unknown; the numbers are checked here.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np
import numpy.typing as npt

Image = npt.NDArray[np.uint8]
LEVELS = ("off", "low", "high")


@dataclass(frozen=True)
class Strength:
    chroma_median: int  # kernel of the median on the chroma channels
    diameter: int  # bilateral filter on the brightness
    sigma_color: float
    sigma_space: float


STRENGTH = {
    "low": Strength(3, 5, 12.0, 3.0),
    "high": Strength(5, 7, 22.0, 5.0),
}


def denoise(image: Image, level: str) -> Image:
    """The picture with less noise; unchanged for `off` or an unknown level."""
    s = STRENGTH.get(level)
    if s is None:
        return image
    if image.ndim == 2:
        return np.asarray(
            cv2.bilateralFilter(image, s.diameter, s.sigma_color, s.sigma_space), dtype=np.uint8
        )
    ycc = cv2.cvtColor(image, cv2.COLOR_RGB2YCrCb)
    y, cr, cb = cv2.split(ycc)
    y = cv2.bilateralFilter(y, s.diameter, s.sigma_color, s.sigma_space)
    cr = cv2.medianBlur(cr, s.chroma_median)
    cb = cv2.medianBlur(cb, s.chroma_median)
    return np.asarray(cv2.cvtColor(cv2.merge((y, cr, cb)), cv2.COLOR_YCrCb2RGB), dtype=np.uint8)
