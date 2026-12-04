"""SPEC §4.14 (roadmap R8): night denoising of the stored picture only."""

# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false

from __future__ import annotations

import numpy as np
import numpy.typing as npt

from allskyhub_agent.process.denoise import denoise


def _night(seed: int = 1) -> npt.NDArray[np.uint8]:
    """Dark sky with colour noise and a few stars."""
    rng = np.random.default_rng(seed)
    img = rng.normal(25.0, 6.0, (200, 200, 3))
    for x, y in ((50, 60), (120, 40), (150, 150)):
        img[y - 1 : y + 2, x - 1 : x + 2] = 230.0
    return np.minimum(np.maximum(img, 0), 255).astype(np.uint8)


def _chroma_noise(img: npt.NDArray[np.uint8]) -> float:
    """How much the channels differ from each other in the sky (colour noise)."""
    sky = img[100:110, 10:200].astype(np.float64)
    return float(np.std(sky[..., 0] - sky[..., 1]) + np.std(sky[..., 2] - sky[..., 1]))


def test_levels() -> None:
    img = _night()
    assert denoise(img, "off") is img
    low, high = denoise(img, "low"), denoise(img, "high")
    assert low.shape == img.shape
    assert low.dtype == np.uint8
    assert _chroma_noise(low) < 0.7 * _chroma_noise(img)
    assert _chroma_noise(high) < _chroma_noise(low)
    # Stars stay bright.
    for x, y in ((50, 60), (120, 40), (150, 150)):
        assert int(low[y, x].max()) > 150
    # Gray frames too.
    gray = img[..., 1].copy()
    assert denoise(gray, "low").shape == gray.shape
