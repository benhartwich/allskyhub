"""Which Bayer pattern raw frames arrive in, measured against the camera's own colour
picture (SPEC §4.15).

What the SDK names cannot be trusted: on the reference camera it says RGGB, the mosaic is
BGGR (2026-12-27; the cause is unknown, the FLIP control read 0). So red against blue over
the sky is compared between a colour frame and a raw one, for each pattern. The right one
correlates strongly, the one with red and blue swapped just as strongly the other way, and
the two that take green pixels for red and blue hardly at all (measured: +0.94 to +0.96,
-0.94 to -0.96, at most 0.26).
"""

from __future__ import annotations

import cv2
import numpy as np
import numpy.typing as npt

from allskyhub_agent.core.metering import circle_mask
from allskyhub_agent.process.raw import CELL, U8, U16, Bayer

CELL_PX = 48  # of the half-size picture
MIN_CELLS = 12
MIN_SCORE = 0.5
MIN_LEAD = 0.3

Means = npt.NDArray[np.float32]


def _cells(plane: npt.NDArray[np.float32]) -> Means:
    """Means of the cells of a half-size plane."""
    h, w = plane.shape[0] // CELL_PX, plane.shape[1] // CELL_PX
    part = plane[: h * CELL_PX, : w * CELL_PX]
    out: Means = np.asarray(
        cv2.resize(part, (w, h), interpolation=cv2.INTER_AREA), dtype=np.float32
    )
    return out


def _too_small(height: int, width: int) -> bool:
    return min(height, width) < 2 * CELL_PX


def colour_reference(rgb: U8) -> Means | None:
    """Red over blue per cell of a colour frame; None for a frame too small to compare."""
    h, w = rgb.shape[0] // 2, rgb.shape[1] // 2
    if _too_small(h, w):
        return None
    planes = [
        _cells(
            np.asarray(
                cv2.resize(rgb[: h * 2, : w * 2, c], (w, h), interpolation=cv2.INTER_AREA),
                dtype=np.float32,
            )
        )
        for c in (0, 2)
    ]
    return _ratio(planes[0], planes[1])


def _ratio(red: Means, blue: Means) -> Means:
    # Half a step for the 8-bit frame's cut-off, and no division by zero.
    out: Means = np.asarray((red + 0.5) / (blue + 0.5), dtype=np.float32)
    return out


def pattern_scores(reference: Means, raw: U16) -> dict[Bayer, float]:
    """Per pattern how well red over blue agrees with the colour frame's, -1..1."""
    h, w = raw.shape[0] // 2, raw.shape[1] // 2
    if _too_small(h, w):
        return dict.fromkeys(Bayer, 0.0)
    phase = {
        (y, x): _cells(np.asarray(raw[y : h * 2 : 2, x : w * 2 : 2], dtype=np.float32) / 256.0)
        for y in (0, 1)
        for x in (0, 1)
    }
    # Only cells wholly inside the image circle.
    circle = _cells(np.asarray(circle_mask(h, w), dtype=np.float32)) > 0.999
    if reference.shape != circle.shape or int(circle.sum()) < MIN_CELLS:
        return dict.fromkeys(Bayer, 0.0)
    wanted = reference[circle].astype(np.float64)
    return {
        p: _correlation(wanted, _ratio(phase[CELL[p][0]], phase[CELL[p][3]])[circle]) for p in Bayer
    }


def _correlation(a: npt.NDArray[np.float64], b: npt.NDArray[np.float32]) -> float:
    x = a - a.mean()
    y = b.astype(np.float64) - float(b.mean())
    size = float(np.sqrt((x * x).sum() * (y * y).sum()))
    return float((x * y).sum()) / size if size > 1e-9 else 0.0


def decide(scores: dict[Bayer, float]) -> Bayer | None:
    """The pattern, when one is clearly right."""
    first, second = sorted(scores, key=lambda p: scores[p], reverse=True)[:2]
    clear = scores[first] >= MIN_SCORE and scores[first] - scores[second] >= MIN_LEAD
    return first if clear else None


def describe(scores: dict[Bayer, float]) -> str:
    return " ".join(f"{p.name} {s:+.2f}" for p, s in scores.items())
