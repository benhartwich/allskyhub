"""ZWO ASI camera adapter (SPEC §3, profile `zwo-asi678mc`).

Uses snap mode (`ASIStartExposure`), which handles exposures from microseconds to many
minutes, and reads RGB24 frames, or RAW16 ones when a frame is asked for raw (SPEC §4.15).
Exposure and gain are always set manually: the agent's own controller decides them
(architecture rule 4), never the camera's auto modes.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np

from allskyhub_agent.adapters.asi_sdk import (
    AsiApi,
    CameraInfo,
    Control,
    ControlCaps,
    ExposureStatus,
    ImageType,
)
from allskyhub_agent.adapters.camera import (
    CameraError,
    CaptureRequest,
    Frame,
    FrameDiscardedError,
    Image,
    RawImage,
)
from allskyhub_agent.process.bayer import (
    Means,
    colour_reference,
    decide,
    describe,
    pattern_scores,
)
from allskyhub_agent.process.raw import Bayer, develop

log = logging.getLogger(__name__)

# SPEC §4.15: what the SDK's own conversion (RGB24) does, to be rebuilt from RAW16. Measured
# on the reference camera with `tools/raw-compare.py`: the SDK leaves green as it is (so the
# curve is a straight line and a gamma of 50 means none), does not touch raw values, and
# gives red and blue a gain of about value / unity, with a unity of its own for each channel
# and camera model. The unity values come with the profile (`ZwoSettings.wb_unity_*`).
GAMMA_LINEAR = 50
# SPEC §4.15: after a raw frame that did not show its pattern, colour frames for this long.
PATTERN_RETRY_S = 1800.0
# How far the colour frame before may be from the raw one it is compared with. In twilight
# a few minutes cost a third of the correlation (measured 2026-12-27).
REFERENCE_MAX_WAIT_S = 60.0
REFERENCE_MAX_GAIN_STEP = 60.0  # 6 dB


@dataclass(frozen=True)
class _Reference:
    """A colour frame a raw one is compared with."""

    cells: Means
    exposure_us: int
    gain: float
    at: float  # monotonic, when it was read out


@dataclass(frozen=True)
class ZwoSettings:
    binning: int = 1
    wb_r: int | None = None  # None: keep the camera default
    wb_b: int | None = None
    # SPEC §4.15: the white balance value at which the SDK's gain is 1, red and blue. From
    # the profile; the defaults are the ASI678MC's (see `profiles.py`).
    wb_unity_r: float = 86.5
    wb_unity_b: float = 98.4
    # The Bayer pattern raw frames arrive in, if known; None: measured (SPEC §4.15).
    bayer: int | None = None
    offset: int | None = None
    bandwidth: int = 40  # USB bandwidth percent; low values are more robust on a Pi
    readout_timeout_s: float = 30.0
    poll_s: float = 0.05


class ZwoCamera:
    """`Camera` implementation for ZWO ASI cameras."""

    def __init__(
        self,
        api: AsiApi,
        index: int = 0,
        settings: ZwoSettings | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._api = api
        self._cfg = settings or ZwoSettings()
        self._sleep = sleep
        self._monotonic = monotonic
        if api.num_cameras() <= index:
            raise CameraError(f"no ZWO camera at index {index}")
        self._info: CameraInfo = api.camera_info(index)
        self._id = self._info.camera_id
        api.open(self._id)
        self._open = True
        b = self._cfg.binning
        # Width must be a multiple of 8 and height of 2 (SDK rule).
        self._w = (self._info.width // b) // 8 * 8
        self._h = (self._info.height // b) // 2 * 2
        self._type = ImageType.RGB24
        api.set_roi(self._id, self._w, self._h, b, self._type)
        caps = {c.control: c for c in api.controls(self._id)}
        self._writable = {k for k, c in caps.items() if c.writable}
        self._caps = caps
        # SPEC §4.11: the normal white balance, the owner's or the camera's own.
        wb_r, wb_b = self._cfg.wb_r, self._cfg.wb_b
        self._wb_base = {
            Control.WB_R: wb_r if wb_r is not None else _default(caps, Control.WB_R),
            Control.WB_B: wb_b if wb_b is not None else _default(caps, Control.WB_B),
        }
        self._wb_now: dict[int, int] = {}
        self._set(Control.BANDWIDTHOVERLOAD, self._cfg.bandwidth)
        # The camera keeps its controls from the process before (a learned night white
        # balance, §4.11), so the normal values are written, not assumed: what `_wb_gain`
        # takes for a raw frame (§4.15) is then what the SDK works with.
        for control, base in self._wb_base.items():
            if base is not None and control in self._writable:
                self._set(control, base)
                self._wb_now[control] = base
        if self._cfg.offset is not None:
            self._set(Control.OFFSET, self._cfg.offset)
        # SPEC §4.15: what the SDK names is only logged; the pattern is measured with the
        # first raw frame after every open (`_capture_raw`).
        self._pattern: int | None = self._cfg.bayer
        self._reference: _Reference | None = None
        self._retry_at = 0.0
        self._gamma = api.get_control(self._id, Control.GAMMA) if Control.GAMMA in caps else 50
        if self._gamma != GAMMA_LINEAR:
            log.warning("ZWO gamma is %d, not %d: raw frames are developed with a guessed "
                        "curve", self._gamma, GAMMA_LINEAR)  # fmt: skip

    @property
    def name(self) -> str:
        return self._info.name

    @property
    def bayer(self) -> int | None:
        """The pattern raw frames arrive in, None until it is measured (SPEC §4.15)."""
        return self._pattern

    @property
    def info(self) -> CameraInfo:
        return self._info

    def _set(self, control: Control, value: int) -> None:
        if control in self._writable:
            self._api.set_control(self._id, control, value)

    def set_white_balance(self, red: float, blue: float) -> None:
        """SPEC §4.11: red and blue as factors on the normal white balance."""
        for control, factor in ((Control.WB_R, red), (Control.WB_B, blue)):
            base, cap = self._wb_base.get(control), self._caps.get(control)
            if base is None or cap is None or control not in self._writable:
                continue
            value = min(cap.max_value, max(cap.min_value, round(base * factor)))
            if self._wb_now.get(control) != value:
                self._set(control, value)
                self._wb_now[control] = value

    def _wb_gain(self, control: Control) -> float:
        """The white balance in force as a gain (SPEC §4.15)."""
        value = self._wb_now.get(control, self._wb_base.get(control))
        unity = self._cfg.wb_unity_r if control == Control.WB_R else self._cfg.wb_unity_b
        return value / unity if value and unity > 0 else 1.0

    def capture(self, req: CaptureRequest) -> Frame:
        if not req.raw or not self._info.is_color:
            self._reference = None  # a colour frame before a raw one is taken for it anew
            return self._take(req, ImageType.RGB24)
        if self._pattern is not None:
            return self._take(req, ImageType.RAW16)
        return self._capture_raw(req)

    def _capture_raw(self, req: CaptureRequest) -> Frame:
        """SPEC §4.15: the pattern is not known yet. A colour frame, then a raw one compared
        with it; nothing raw leaves here before the pattern is decided."""
        if self._monotonic() < self._retry_at:
            return self._take(req, ImageType.RGB24)
        ref = self._reference
        if ref is None or not self._comparable(ref, req):
            frame = self._take(req, ImageType.RGB24)
            # A short exposure of the moon HDR ladder (§4.13) does not replace a long one.
            if ref is None or req.exposure_us >= ref.exposure_us or self._stale(ref):
                cells = colour_reference(frame.image)
                self._reference = (
                    _Reference(cells, req.exposure_us, req.gain, self._monotonic())
                    if cells is not None
                    else None
                )
            return frame
        self._reference = None
        bayer = self._expose(req, ImageType.RAW16)
        scores = pattern_scores(ref.cells, self._mosaic(bayer))
        found = decide(scores)
        log.info(
            "raw pattern %s (%s; the SDK says %s, flip %d)",
            found.name if found is not None else "undecided", describe(scores),
            Bayer(self._info.bayer).name, self._flip(),
        )  # fmt: skip
        if found is None:
            self._retry_at = self._monotonic() + PATTERN_RETRY_S
            raise FrameDiscardedError("raw pattern undecided")
        self._pattern = int(found)
        return self._raw_frame(req, self._mosaic(bayer), self._pattern)

    def _stale(self, ref: _Reference) -> bool:
        return self._monotonic() - ref.at > REFERENCE_MAX_WAIT_S

    def _comparable(self, ref: _Reference, req: CaptureRequest) -> bool:
        return (
            not self._stale(ref)
            and ref.exposure_us <= 2 * req.exposure_us
            and req.exposure_us <= 2 * ref.exposure_us
            and abs(ref.gain - req.gain) <= REFERENCE_MAX_GAIN_STEP
        )

    def _take(self, req: CaptureRequest, kind: ImageType) -> Frame:
        data = self._expose(req, kind)
        if kind is ImageType.RAW16 and self._pattern is not None:
            return self._raw_frame(req, self._mosaic(data), self._pattern)
        size = self._w * self._h * 3
        # ndarray(buffer=...) instead of frombuffer(): numpy 2.5's frombuffer stub is partially
        # unknown to pyright strict.
        bgr = np.ndarray((self._h, self._w, 3), dtype=np.uint8, buffer=data[:size])
        rgb: Image = bgr[:, :, ::-1].copy()  # the SDK delivers BGR
        return Frame(
            image=rgb, exposure_us=req.exposure_us, gain=req.gain, sensor_temp_c=self._temp()
        )

    def _mosaic(self, data: bytes) -> RawImage:
        out: RawImage = np.ndarray(
            (self._h, self._w), dtype=np.dtype("<u2"), buffer=data[: self._w * self._h * 2]
        ).astype(np.uint16)
        return out

    def _raw_frame(self, req: CaptureRequest, bayer: RawImage, pattern: int) -> Frame:
        wb = (self._wb_gain(Control.WB_R), self._wb_gain(Control.WB_B))
        gamma = GAMMA_LINEAR / self._gamma if self._gamma > 0 else 1.0
        image = develop(bayer, pattern, wb[0], wb[1], gamma)
        return Frame(image, req.exposure_us, req.gain, self._temp(), bayer, pattern, wb)

    def _flip(self) -> int:
        """Only for the log: the reference camera read 0 once and 3 later (2026-12-27)."""
        return self._api.get_control(self._id, Control.FLIP) if Control.FLIP in self._caps else 0

    def _temp(self) -> float:
        return self._api.get_control(self._id, Control.TEMPERATURE) / 10.0

    def _expose(self, req: CaptureRequest, kind: ImageType) -> bytes:
        """One exposure, as the SDK hands it over."""
        if kind is not self._type:
            # Between exposures only. The region is the whole sensor, which the SDK centres
            # itself, so there is no start position to set again (SPEC §4.15).
            self._api.set_roi(self._id, self._w, self._h, self._cfg.binning, kind)
            self._type = kind
        self._set(Control.GAIN, round(req.gain))
        self._set(Control.EXPOSURE, max(1, req.exposure_us))
        self._api.start_exposure(self._id)

        # Sleep through most of the exposure, then poll for the end.
        self._sleep(max(0.0, req.exposure_us / 1e6 - 0.1))
        deadline = self._monotonic() + self._cfg.readout_timeout_s
        while True:
            status = self._api.exposure_status(self._id)
            if status is ExposureStatus.SUCCESS:
                break
            if status is ExposureStatus.FAILED:
                raise CameraError("exposure failed")
            if self._monotonic() > deadline:
                self._api.stop_exposure(self._id)
                raise CameraError("exposure did not finish in time")
            self._sleep(self._cfg.poll_s)

        return self._api.read_data(
            self._id, self._w * self._h * (2 if kind is ImageType.RAW16 else 3)
        )

    def close(self) -> None:
        if self._open:
            self._open = False
            self._api.close(self._id)


def _default(caps: dict[int, ControlCaps], control: int) -> int | None:
    cap = caps.get(control)
    return cap.default if cap is not None else None
