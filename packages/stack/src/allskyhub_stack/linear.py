"""The deep stack from linear frames (SPEC §5.2 "From linear frames", §4.15).

A linear frame holds the sensor's own values at half size (16 bits, no black level taken
off, no white balance). Against the stack from JPEGs (`deepstack.py`), whose frame choice,
turning and two averaging passes are used here as they are:

- every frame is made linear from the start: its black level, measured in the frame,
  comes off, then its white balance (`FrameInfo.wb`) goes on;
- what stands still in the camera is the per-pixel median of up to 60 frames spread over
  the whole span, with the stars opened away, so a star near the pole stays;
- a frame is divided by that median, normalised to its centre, after the median was
  subtracted (vignetting multiplies);
- every frame loses its own large-scale rest before it is turned, so no steps stay where
  frames end;
- the result is kept linear (`deepstack-linear.tif`) and stretched with an arcsinh curve
  from the sky's median (`deepstack.jpg`).

A camera that stacks itself uses this; the hub uses `clouds.py`, which shares the reading,
the black level and the TIFF with it.
"""

# OpenCV's type stubs leave many return types unknown; the numbers are checked here.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false

from __future__ import annotations

import logging
import math
import struct
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import numpy.typing as npt

from allskyhub_protocol import FrameInfo
from allskyhub_stack import deepstack as ds

log = logging.getLogger(__name__)

F32 = npt.NDArray[np.float32]
U8 = npt.NDArray[np.uint8]
U16 = npt.NDArray[np.uint16]
Mask = npt.NDArray[np.bool_]
# The linear frame of a stored frame: (h, w, 3) in 16 bits, None when it cannot be read.
Read = Callable[[FrameInfo], U16 | None]

LINEAR_NAME = "deepstack-linear.tif"
WHITE = 65535.0
BLACK_PCT = 1.0  # of the pixels outside the sky mask and the image circle
BLACK_SKY_PCT = 0.1  # of the sky's pixels, where the circle fills the sensor
MIN_OUTSIDE = 0.01  # of the pixels
OPEN_PX = 9  # at a quarter of the size: larger than a star, smaller than the Milky Way
OPEN_SIGMA = 3.0
FLAT_FLOOR = 0.3
CELL = 32
CELL_SIGMA = 6.0  # cells
CELL_MIN_SKY = 0.25  # of a cell's pixels
SKY_AT = 0.13  # of white: where the sky's median is shown
SOFT = 0.05  # the arcsinh curve's softness
MIN_SIGMA = ds.MIN_SIGMA / 255.0 * WHITE


@dataclass(frozen=True)
class LinearStack:
    linear: F32  # (h, w, 3): not stretched, in the sensor's 16-bit units, black at 0
    sky: Mask  # where the stack has sky
    image: U8  # stretched, for `deepstack.jpg`; the hub's is a square cut-out
    frames: int
    # The large-scale rest taken off the middle frame, as a picture (dark to bright over
    # its own range): to see on a real night whether it takes the Milky Way's glow too.
    rest: U8 | None = None
    # What the picture shows (sights.py), on the hub only.
    sights: dict[str, Any] | None = None


def usable(frames: list[FrameInfo]) -> list[FrameInfo]:
    """Of the frames `deepstack.pick` chose, those that say they have a linear file."""
    return [f for f in frames if f.linear]


def _wb(frames: list[FrameInfo]) -> dict[str, tuple[float, float]]:
    """SPEC §4.15: a frame's own gains on red and blue; one without them takes those of
    the nearest frame that has them, and is left out when none has."""
    known = [(f.captured_at, (f.wb.red, f.wb.blue)) for f in frames if f.wb is not None]
    out: dict[str, tuple[float, float]] = {}
    for f in frames:
        if f.wb is not None:
            out[f.name] = (f.wb.red, f.wb.blue)
        elif known:
            at = f.captured_at
            out[f.name] = min(known, key=lambda k: abs((k[0] - at).total_seconds()))[1]
    return out


def _circle(h: int, w: int, frac: float) -> Mask:
    yy, xx = np.ogrid[:h, :w]
    r = frac * min(h, w)
    inside: Mask = (xx - (w - 1) / 2.0) ** 2 + (yy - (h - 1) / 2.0) ** 2 <= r * r
    return inside


class _Prepare:
    """A linear frame as floats at working size: black level off, white balance on."""

    def __init__(self, size: tuple[int, int], sky: Mask, circle_frac: float) -> None:
        w, h = size
        self.size = size
        outside = ~sky & ~_circle(h, w, circle_frac)
        self.from_sky = float(outside.mean()) < MIN_OUTSIDE
        # Every 4th pixel is enough for a percentile.
        self._where = (sky if self.from_sky else outside)[::4, ::4]
        self._pct = BLACK_SKY_PCT if self.from_sky else BLACK_PCT

    def __call__(self, raw: U16, wb: tuple[float, float]) -> F32:
        img = raw.astype(np.float32)
        if (img.shape[1], img.shape[0]) != self.size:
            img = np.asarray(cv2.resize(img, self.size, interpolation=cv2.INTER_AREA), np.float32)
        for c, gain in enumerate((wb[0], 1.0, wb[1])):
            values = img[::4, ::4, c][self._where]
            black = float(np.percentile(values, self._pct)) if values.size else 0.0
            img[..., c] -= black
            if gain != 1.0:
                img[..., c] *= gain
        return img


def _still(samples: list[F32], size: tuple[int, int]) -> F32 | None:
    """What stands still in the camera, at full size: per pixel the median of the frames
    (at a quarter of the size) with the stars opened away, so a star near the pole, which
    hardly moves, is not in it."""
    if len(samples) < ds.BACKGROUND_MIN_FRAMES:
        return None
    h, w = samples[0].shape[:2]
    median = np.empty((h, w, 3), dtype=np.float32)
    cube = np.empty((len(samples), h, w), dtype=np.float32)
    for c in range(3):  # a channel at a time: a third of the memory
        for i, sample in enumerate(samples):
            cube[i] = sample[..., c]
        median[..., c] = np.median(cube, axis=0)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (OPEN_PX, OPEN_PX))
    opened = cv2.morphologyEx(median, cv2.MORPH_OPEN, kernel)
    smooth = cv2.GaussianBlur(opened, (0, 0), OPEN_SIGMA)
    return np.asarray(cv2.resize(smooth, size, interpolation=cv2.INTER_LINEAR), np.float32)


def _flat(still: F32) -> F32:
    """The median normalised to its centre, per channel, not below FLAT_FLOOR."""
    h, w = still.shape[:2]
    y, x, r = h // 2, w // 2, max(4, min(h, w) // 20)
    flat = np.empty_like(still)
    for c in range(3):
        centre = float(np.median(still[y - r : y + r, x - r : x + r, c]))
        flat[..., c] = still[..., c] / centre if centre > 1e-6 else 1.0
    return np.maximum(flat, FLAT_FLOOR)


def _rest(img: F32, sky: Mask) -> F32:
    """A frame's own large-scale rest: the sky's median in cells of CELL px, smoothed over
    CELL_SIGMA cells (cells with little sky take their neighbours'), at full size."""
    h, w = sky.shape
    ch, cw = math.ceil(h / CELL), math.ceil(w / CELL)
    padded = np.full((ch * CELL, cw * CELL, 3), np.nan, dtype=np.float32)
    padded[:h, :w] = img
    padded[:h, :w][~sky] = np.nan
    # Every second pixel of a cell: 256 values are enough for its median.
    cells = padded.reshape(ch, CELL, cw, CELL, 3)[:, ::2, :, ::2]
    flat = cells.transpose(0, 2, 1, 3, 4).reshape(ch, cw, -1, 3)
    enough = np.isfinite(flat[..., 0]).mean(axis=2) >= CELL_MIN_SKY
    values = np.zeros((ch, cw, 3), dtype=np.float32)
    if enough.any():
        with np.errstate(invalid="ignore"):
            values[enough] = np.nanmedian(flat[enough], axis=1)
    weight = enough.astype(np.float32)
    # A weighted blur: cells without sky do not pull the others to zero.
    top = cv2.GaussianBlur(values * weight[..., None], (0, 0), CELL_SIGMA)
    bottom = cv2.GaussianBlur(weight, (0, 0), CELL_SIGMA)
    coarse = (
        np.asarray(top, np.float32) / np.maximum(np.asarray(bottom, np.float32), 1e-6)[..., None]
    )
    full = cv2.resize(coarse, (cw * CELL, ch * CELL), interpolation=cv2.INTER_CUBIC)
    return np.asarray(full, np.float32)[:h, :w]


def stretch(image: F32, sky: Mask) -> tuple[U8, list[tuple[float, float]]]:
    """SPEC §5.2: per channel from the sky's median, shown at SKY_AT of white, to the
    99.9th percentile with an arcsinh curve. Also each channel's median and white value."""
    out = np.zeros(image.shape, dtype=np.uint8)
    levels: list[tuple[float, float]] = []
    if not sky.any():
        return out, levels
    top = math.asinh(1.0 / SOFT)
    for c in range(3):
        values = image[..., c][sky]
        mid, hi = (float(v) for v in np.percentile(values, [50.0, ds.HIGH_PCT]))
        span = max(hi - mid, 1e-6)
        levels.append((mid, mid + span))
        t = (image[..., c] - mid) / span
        shown = SKY_AT + (1.0 - SKY_AT) * np.arcsinh(t / SOFT) / top
        out[..., c] = (np.minimum(np.maximum(shown, 0.0), 1.0) * 255.0).astype(np.uint8)
    out[~sky] = 0
    return out, levels


def stack(
    frames: list[FrameInfo],
    read: Read,
    place: ds.Place,
    circle_frac: float = 0.48,
    memory_total: int | None = None,
) -> LinearStack | None:
    """The deep stack of the chosen frames' linear files, None with fewer than
    `deepstack.MIN_FRAMES` readable ones. The files are read three times (the median, then
    the two averaging passes): keeping them would take gigabytes."""
    gains = _wb(frames)
    frames = [f for f in frames if f.name in gains]
    if len(frames) < ds.MIN_FRAMES:
        return None
    first = next((raw for raw in (read(f) for f in frames) if raw is not None), None)
    if first is None:
        return None
    fh, fw = first.shape[:2]
    del first
    small = memory_total is not None and memory_total < ds.SMALL_MEMORY
    scale = min(1.0, (ds.SMALL_WIDTH if small else ds.MAX_WIDTH) / fw)
    size = (round(fw * scale), round(fh * scale))
    w, h = size
    sky_mask = place.mask(h, w) if place.mask is not None else None
    # The lens was solved on the stored frame, which is twice the linear frame's size.
    turn = ds._Turn(place.sol, place.lat, size, fw * 2, sky_mask)  # pyright: ignore[reportPrivateUsage]
    sky = turn.mask
    prepare = _Prepare(size, sky if sky_mask is None else sky_mask, circle_frac)

    def prepared(chosen: list[FrameInfo]) -> Iterator[tuple[FrameInfo, F32]]:
        for f in chosen:
            raw = read(f)
            if raw is None or raw.shape[:2] != (fh, fw):
                log.warning("deep stack: no linear frame for %s, skipped", f.name)
                continue
            yield f, prepare(raw, gains[f.name])

    span = (frames[-1].captured_at - frames[0].captured_at).total_seconds()
    still: F32 | None = None
    if span >= ds.BACKGROUND_MIN_SPAN_S:
        quarter = (max(w // ds.BACKGROUND_SCALE, 1), max(h // ds.BACKGROUND_SCALE, 1))
        step = max(math.ceil(len(frames) / ds.BACKGROUND_FRAMES), 1)
        samples = [
            np.asarray(cv2.resize(img, quarter, interpolation=cv2.INTER_AREA), np.float32)
            for _, img in prepared(frames[::step])
        ]
        still = _still(samples, size)
        del samples
    flat = _flat(still) if still is not None else None
    ref = frames[len(frames) // 2].captured_at
    sampled = sky[:: ds.SAMPLE, :: ds.SAMPLE]
    seen: dict[str, U8] = {}

    def warped() -> Iterator[tuple[F32, F32]]:
        for f, img in prepared(frames):
            if still is not None and flat is not None:
                # In this frame's own brightness, as for the JPEGs: the sky's level drifts.
                # Over the sky only: the black outside the image circle says nothing.
                for c in range(3):
                    level = float(np.median(still[:: ds.SAMPLE, :: ds.SAMPLE, c][sampled]))
                    here = float(np.median(img[:: ds.SAMPLE, :: ds.SAMPLE, c][sampled]))
                    gain = here / level if level > 1e-6 else 1.0
                    img[..., c] -= still[..., c] * min(max(gain, 0.5), 2.0)
                img /= flat
            rest = _rest(img, sky)
            if f.captured_at == ref and sky.any():
                # Kept once, for the eye and the log: how large the rest is against the
                # sky's own noise in this frame.
                values = rest[sky]
                lo, hi = float(values.min()), float(values.max())
                left = (img - rest)[..., 1][sky]
                noise = 1.4826 * float(np.median(np.abs(left - np.median(left))))
                seen["rest"] = np.asarray(
                    cv2.resize(
                        np.where(sky[..., None], (rest - lo) / max(hi - lo, 1e-6) * 255.0, 0.0),
                        (max(w // 4, 1), max(h // 4, 1)),
                        interpolation=cv2.INTER_AREA,
                    ),
                    dtype=np.uint8,
                )
                if "logged" not in seen:
                    seen["logged"] = np.zeros(0, np.uint8)
                    log.info("deep stack rest: taken off the middle frame, %.4g to %.4g "
                             "(the sky's noise there: %.4g)", lo, hi, noise)  # fmt: skip
            img -= rest
            mx, my = turn.maps((f.captured_at - ref).total_seconds())
            moved = cv2.remap(img, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT,
                              borderValue=0)  # fmt: skip
            valid = ((mx >= 0) & (my >= 0) & (mx <= w - 1) & (my <= h - 1)).astype(np.float32)
            if turn.usable is not None:
                there = cv2.remap(turn.usable, mx, my, cv2.INTER_LINEAR,
                                  borderMode=cv2.BORDER_CONSTANT, borderValue=0)  # fmt: skip
                valid *= (np.asarray(there) >= ds.MASK_KEEP).astype(np.float32)
            yield np.asarray(moved, dtype=np.float32), valid[..., None]

    total = np.zeros((h, w, 3), np.float32)
    squares = np.zeros((h, w, 3), np.float32)
    count = np.zeros((h, w, 1), np.float32)
    used = 0
    for moved, valid in warped():
        total += moved * valid
        squares += moved * moved * valid
        count += valid
        used += 1
    if used < ds.MIN_FRAMES:
        return None
    n = np.maximum(count, 1.0)
    covered = sky & (count[..., 0] >= ds.MIN_COVER * used)
    del count
    mean = total
    mean /= n
    sigma = squares
    sigma /= n
    sigma -= mean * mean
    np.maximum(sigma, 0.0, out=sigma)
    np.sqrt(sigma, out=sigma)
    np.maximum(sigma, MIN_SIGMA, out=sigma)
    del n
    # Pass 2: without what lies far from the mean (aircraft, satellites, meteors).
    total = np.zeros((h, w, 3), np.float32)
    kept = np.zeros((h, w, 3), np.float32)
    for moved, valid in warped():
        keep = valid * (np.abs(moved - mean) <= ds.CLIP_SIGMA * sigma).astype(np.float32)
        total += moved * keep
        kept += keep
    result = np.where(kept > 0, total / np.maximum(kept, 1.0), mean).astype(np.float32)
    result[~covered] = 0.0
    image, levels = stretch(result, covered)
    ds.log_line(
        used,
        frames[0].captured_at,
        frames[-1].captured_at,
        "linear frames",
        still is not None,
        levels,
        ", black level from the sky's darkest pixels" if prepare.from_sky else "",
    )
    return LinearStack(result, covered, image, used, seen.get("rest"))


def decode(data: bytes) -> U16:
    """A linear frame's PNG (SPEC §4.15: 16-bit RGB) as an array."""
    buf = np.ndarray((len(data),), dtype=np.uint8, buffer=data)
    bgr = cv2.imdecode(buf, cv2.IMREAD_UNCHANGED)
    if bgr is None or bgr.dtype != np.uint16 or bgr.ndim != 3:  # pyright: ignore[reportUnnecessaryComparison]
        raise ValueError("not a linear frame")
    out: U16 = np.asarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB), dtype=np.uint16)
    return out


def save_tiff(path: Path, stacked: LinearStack) -> None:
    """`deepstack-linear.tif` (SPEC §5.2): 32-bit float RGB, not stretched, the sky mask as
    alpha (1 where the stack has sky). A plain TIFF, uncompressed, in one strip, written
    here because neither Pillow nor OpenCV writes float RGB with a declared alpha."""
    h, w = stacked.sky.shape
    pixels = np.empty((h, w, 4), dtype="<f4")
    pixels[..., :3] = stacked.linear
    pixels[..., 3] = stacked.sky
    data = pixels.tobytes()
    entries: list[tuple[int, int, int, bytes]] = []  # tag, type, count, value

    def short(tag: int, *values: int) -> None:
        entries.append((tag, 3, len(values), struct.pack(f"<{len(values)}H", *values)))

    def long(tag: int, value: int) -> None:
        entries.append((tag, 4, 1, struct.pack("<I", value)))

    long(256, w)  # ImageWidth
    long(257, h)  # ImageLength
    short(258, 32, 32, 32, 32)  # BitsPerSample
    short(259, 1)  # Compression: none
    short(262, 2)  # PhotometricInterpretation: RGB
    long(273, 8)  # StripOffsets: right after the header
    short(277, 4)  # SamplesPerPixel
    long(278, h)  # RowsPerStrip
    long(279, len(data))  # StripByteCounts
    short(284, 1)  # PlanarConfiguration: chunky
    short(338, 2)  # ExtraSamples: unassociated alpha
    short(339, 3, 3, 3, 3)  # SampleFormat: IEEE float
    ifd_at = 8 + len(data) + (len(data) % 2)
    extra_at = ifd_at + 2 + 12 * len(entries) + 4
    ifd = struct.pack("<H", len(entries))
    extra = b""
    for tag, kind, count, value in entries:
        if len(value) <= 4:
            field = value.ljust(4, b"\0")
        else:
            field = struct.pack("<I", extra_at + len(extra))
            extra += value + b"\0" * (len(value) % 2)
        ifd += struct.pack("<HHI", tag, kind, count) + field
    ifd += struct.pack("<I", 0)
    tmp = path.with_suffix(".tmp")
    with tmp.open("wb") as out:
        out.write(b"II" + struct.pack("<HI", 42, ifd_at))
        out.write(data)
        out.write(b"\0" * (len(data) % 2))
        out.write(ifd)
        out.write(extra)
    tmp.replace(path)
