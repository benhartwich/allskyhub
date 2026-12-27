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
    Image,
    RawImage,
)
from allskyhub_agent.process.raw import Bayer, develop, flipped

log = logging.getLogger(__name__)

# SPEC §4.15: what the SDK's own conversion (RGB24) does, to be rebuilt from RAW16. Measured
# on the reference camera with `tools/raw-compare.py`: the SDK leaves green as it is (so the
# curve is a straight line and a gamma of 50 means none), does not touch raw values, and
# gives red and blue a gain of about value / unity, with a unity of its own for each channel
# and camera model. The unity values come with the profile (`ZwoSettings.wb_unity_*`).
GAMMA_LINEAR = 50


@dataclass(frozen=True)
class ZwoSettings:
    binning: int = 1
    wb_r: int | None = None  # None: keep the camera default
    wb_b: int | None = None
    # SPEC §4.15: the white balance value at which the SDK's gain is 1, red and blue. From
    # the profile; the defaults are the ASI678MC's (see `profiles.py`).
    wb_unity_r: float = 86.5
    wb_unity_b: float = 98.4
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
        # The camera also keeps FLIP from another program, and the SDK then hands the raw
        # mosaic over mirrored: its first cell is no longer the one `CameraInfo` names. Only
        # read, never written: writing it would turn the owner's picture under the masks,
        # the hot pixels and the orientation.
        flip = api.get_control(self._id, Control.FLIP) if Control.FLIP in caps else 0
        self._bayer = self._info.bayer
        if self._info.is_color:
            self._bayer = int(flipped(self._info.bayer, flip))
            log.info("ZWO flip %d, raw pattern %s", flip, Bayer(self._bayer).name)
        self._gamma = api.get_control(self._id, Control.GAMMA) if Control.GAMMA in caps else 50
        if self._gamma != GAMMA_LINEAR:
            log.warning("ZWO gamma is %d, not %d: raw frames are developed with a guessed "
                        "curve", self._gamma, GAMMA_LINEAR)  # fmt: skip

    @property
    def name(self) -> str:
        return self._info.name

    @property
    def bayer(self) -> int:
        """The pattern raw frames arrive in, the camera's FLIP counted in (SPEC §4.15)."""
        return self._bayer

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
        kind = ImageType.RAW16 if req.raw and self._info.is_color else ImageType.RGB24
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

        temp_of = lambda: self._api.get_control(self._id, Control.TEMPERATURE) / 10.0  # noqa: E731
        if kind is ImageType.RAW16:
            size = self._w * self._h * 2
            data = self._api.read_data(self._id, size)
            bayer: RawImage = np.ndarray(
                (self._h, self._w), dtype=np.dtype("<u2"), buffer=data[:size]
            ).astype(np.uint16)
            wb = (self._wb_gain(Control.WB_R), self._wb_gain(Control.WB_B))
            image = develop(
                bayer,
                self._bayer,
                wb[0],
                wb[1],
                GAMMA_LINEAR / self._gamma if self._gamma > 0 else 1.0,
            )
            return Frame(image, req.exposure_us, req.gain, temp_of(), bayer, self._bayer, wb)
        size = self._w * self._h * 3
        data = self._api.read_data(self._id, size)
        # ndarray(buffer=...) instead of frombuffer(): numpy 2.5's frombuffer stub is partially
        # unknown to pyright strict.
        bgr = np.ndarray((self._h, self._w, 3), dtype=np.uint8, buffer=data[:size])
        rgb: Image = bgr[:, :, ::-1].copy()  # the SDK delivers BGR
        return Frame(image=rgb, exposure_us=req.exposure_us, gain=req.gain, sensor_temp_c=temp_of())

    def close(self) -> None:
        if self._open:
            self._open = False
            self._api.close(self._id)


def _default(caps: dict[int, ControlCaps], control: int) -> int | None:
    cap = caps.get(control)
    return cap.default if cap is not None else None
