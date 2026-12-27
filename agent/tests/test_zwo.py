"""ZWO adapter against a fake SDK (no hardware needed)."""

from __future__ import annotations

import numpy as np
import pytest

from allskyhub_agent.adapters.asi_sdk import (
    CameraInfo,
    Control,
    ControlCaps,
    ExposureStatus,
    ImageType,
)
from allskyhub_agent.adapters.camera import CameraError, CaptureRequest, FrameDiscardedError
from allskyhub_agent.adapters.zwo import PATTERN_RETRY_S, ZwoCamera, ZwoSettings
from allskyhub_agent.process.bayer import colour_reference, decide, pattern_scores
from allskyhub_agent.process.raw import CELL, Bayer


class FakeAsi:
    def __init__(self, width: int = 64, height: int = 36, finish_after: int = 2) -> None:
        self.info = CameraInfo(0, "ZWO ASI678MC", width, height, True, 2.0, 12)
        self.calls: list[tuple[str, tuple[int, ...]]] = []
        self.values: dict[int, int] = {Control.TEMPERATURE: 215}
        self.finish_after = finish_after
        self.fail = False
        self._polls = 0
        self.roi: tuple[int, int, int, int] = (0, 0, 0, 0)
        self.opened = False

    def num_cameras(self) -> int:
        return 1

    def camera_info(self, index: int) -> CameraInfo:
        return self.info

    def open(self, camera_id: int) -> None:
        self.opened = True

    def close(self, camera_id: int) -> None:
        self.opened = False

    def controls(self, camera_id: int) -> list[ControlCaps]:
        writable = (
            Control.GAIN,
            Control.EXPOSURE,
            Control.WB_R,
            Control.WB_B,
            Control.BANDWIDTHOVERLOAD,
        )
        caps = [ControlCaps(int(c), c.name, 0, 1000, 0, True) for c in writable]
        caps.append(ControlCaps(int(Control.TEMPERATURE), "Temperature", -500, 1000, 0, False))
        return caps

    def set_control(self, camera_id: int, control: int, value: int) -> None:
        self.calls.append(("set", (control, value)))
        self.values[control] = value

    def get_control(self, camera_id: int, control: int) -> int:
        return self.values.get(control, 0)

    def set_roi(self, camera_id: int, width: int, height: int, binning: int, img: int) -> None:
        self.roi = (width, height, binning, img)

    def start_exposure(self, camera_id: int) -> None:
        self.calls.append(("start", ()))
        self._polls = 0

    def stop_exposure(self, camera_id: int) -> None:
        self.calls.append(("stop", ()))

    def exposure_status(self, camera_id: int) -> ExposureStatus:
        if self.fail:
            return ExposureStatus.FAILED
        self._polls += 1
        return ExposureStatus.SUCCESS if self._polls > self.finish_after else ExposureStatus.WORKING

    def read_data(self, camera_id: int, size: int) -> bytes:
        w, h = self.roi[0], self.roi[1]
        bgr = np.zeros((h, w, 3), dtype=np.uint8)
        bgr[:, :, 0] = 10  # blue
        bgr[:, :, 2] = 200  # red
        return bgr.tobytes()


class FakeTime:
    def __init__(self) -> None:
        self.t = 0.0
        self.slept: list[float] = []

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.t += s

    def monotonic(self) -> float:
        return self.t


def make(api: FakeAsi, settings: ZwoSettings | None = None) -> tuple[ZwoCamera, FakeTime]:
    ft = FakeTime()
    return ZwoCamera(api, settings=settings, sleep=ft.sleep, monotonic=ft.monotonic), ft


def test_open_sets_roi_and_bandwidth() -> None:
    api = FakeAsi(width=3840, height=2160)
    cam, _ = make(api)
    assert api.opened
    assert api.roi == (3840, 2160, 1, ImageType.RGB24)
    assert ("set", (Control.BANDWIDTHOVERLOAD, 40)) in api.calls
    cam.close()
    assert not api.opened


def test_roi_rounded_to_sdk_multiples() -> None:
    api = FakeAsi(width=3001, height=2001)
    make(api, ZwoSettings(binning=2))
    assert api.roi[:3] == (1496, 1000, 2)


def test_capture_sets_manual_exposure_and_returns_rgb() -> None:
    api = FakeAsi()
    cam, ft = make(api)
    frame = cam.capture(CaptureRequest(exposure_us=2_000_000, gain=150.4))
    assert ("set", (Control.GAIN, 150)) in api.calls
    assert ("set", (Control.EXPOSURE, 2_000_000)) in api.calls
    assert frame.image.shape == (36, 64, 3)
    assert frame.image[0, 0].tolist() == [200, 0, 10]  # BGR from the SDK turned into RGB
    assert frame.sensor_temp_c == pytest.approx(21.5)
    # Slept through the exposure before polling.
    assert ft.slept[0] == pytest.approx(1.9)


def test_open_writes_the_normal_white_balance() -> None:
    """The camera keeps the last process's values (a learned night white balance, SPEC
    §4.11): the camera's default is written at open, or the owner's values."""
    api = FakeAsi()
    api.values[Control.WB_R] = 87  # left by the process before
    make(api)
    assert api.values[Control.WB_R] == 0  # the fake's default
    assert ("set", (Control.WB_B, 0)) in api.calls
    api2 = FakeAsi()
    make(api2, ZwoSettings(wb_r=52, wb_b=95))
    assert ("set", (Control.WB_R, 52)) in api2.calls
    assert ("set", (Control.WB_B, 95)) in api2.calls


def test_failed_exposure_raises() -> None:
    api = FakeAsi()
    cam, _ = make(api)
    api.fail = True
    with pytest.raises(CameraError, match="failed"):
        cam.capture(CaptureRequest(1000, 0))


def test_timeout_stops_exposure() -> None:
    api = FakeAsi(finish_after=10**9)
    cam, _ = make(api, ZwoSettings(readout_timeout_s=1.0, poll_s=0.25))
    with pytest.raises(CameraError, match="in time"):
        cam.capture(CaptureRequest(1000, 0))
    assert api.calls[-1] == ("stop", ())


def test_night_white_balance_scales_the_normal_values() -> None:
    """SPEC §4.11: factors on the owner's values, or the camera's default; set only on a
    change and within the control's range."""
    asi = FakeAsi()
    cam = ZwoCamera(asi, settings=ZwoSettings(wb_r=50), sleep=lambda s: None)
    asi.calls.clear()
    cam.set_white_balance(0.9, 1.2)
    assert asi.values[Control.WB_R] == 45
    assert asi.values[Control.WB_B] == 0  # the camera default (0 in the fake) times 1.2
    n = len(asi.calls)
    cam.set_white_balance(0.9, 1.2)
    assert len(asi.calls) == n  # unchanged: nothing sent
    cam.set_white_balance(30.0, 1.0)
    assert asi.values[Control.WB_R] == 1000  # the control's maximum


# SPEC §4.15: raw frames.


class RawAsi(FakeAsi):
    """The fake SDK with a raw mode: RGGB, red 200, green 100, blue 10 in the upper byte."""

    def __init__(self) -> None:
        super().__init__()
        self.info = CameraInfo(0, "ZWO ASI678MC", 64, 36, True, 2.0, 12, 0)
        self.values[Control.GAMMA] = 50
        self.types: list[int] = []

    def set_roi(self, camera_id: int, width: int, height: int, binning: int, img: int) -> None:
        super().set_roi(camera_id, width, height, binning, img)
        self.types.append(img)

    def read_data(self, camera_id: int, size: int) -> bytes:
        if self.roi[3] != ImageType.RAW16:
            return super().read_data(camera_id, size)
        raw = np.empty((self.roi[1], self.roi[0]), dtype="<u2")
        raw[0::2, 0::2], raw[1::2, 1::2] = 200 << 8, 10 << 8
        raw[0::2, 1::2], raw[1::2, 0::2] = 100 << 8, 100 << 8
        return raw.tobytes()


def test_zwo_takes_a_raw_frame_and_makes_the_same_picture() -> None:
    api = RawAsi()
    cam, _ = make(api, ZwoSettings(bayer=0, wb_r=50, wb_b=50, wb_unity_r=50, wb_unity_b=50))
    plain = cam.capture(CaptureRequest(1_000_000, 100.0))
    assert plain.bayer is None
    frame = cam.capture(CaptureRequest(1_000_000, 100.0, raw=True))
    assert api.roi == (64, 36, 1, ImageType.RAW16)
    assert frame.bayer is not None
    assert frame.bayer.shape == (36, 64)
    assert frame.bayer_pattern == 0
    # The SDK's own picture of this sky (FakeAsi) is red 200, blue 10.
    assert frame.image[10, 10].tolist() == [200, 100, 10]
    assert plain.image[10, 10, 0] == frame.image[10, 10, 0]


def test_zwo_changes_the_image_type_only_when_asked() -> None:
    api = RawAsi()
    cam, _ = make(api, ZwoSettings(bayer=0))
    for raw in (True, True, True, False, False):
        cam.capture(CaptureRequest(1_000_000, 100.0, raw=raw))
    assert api.types == [ImageType.RGB24, ImageType.RAW16, ImageType.RGB24]


def test_zwo_develops_with_the_white_balance_in_force() -> None:
    api = RawAsi()
    cam, _ = make(api, ZwoSettings(bayer=0, wb_r=50, wb_b=100, wb_unity_r=50, wb_unity_b=50))
    assert cam.capture(CaptureRequest(1_000_000, 100.0, raw=True)).image[10, 10, 2] == 20
    cam.set_white_balance(0.5, 1.0)  # SPEC §4.11: factors on the normal values
    assert cam.capture(CaptureRequest(1_000_000, 100.0, raw=True)).image[10, 10, 0] == 100


def test_zwo_white_balance_gain_has_a_unity_per_channel() -> None:
    """SPEC §4.15: the SDK's gain is 1 at another value for red than for blue."""
    api = RawAsi()
    cam, _ = make(api, ZwoSettings(bayer=0, wb_r=40, wb_b=100, wb_unity_r=80, wb_unity_b=100))
    pixel = cam.capture(CaptureRequest(1_000_000, 100.0, raw=True)).image[10, 10].tolist()
    assert pixel == [100, 100, 10]  # raw 200, 100, 10: red halved, blue as it is


def test_zwo_develops_with_the_values_written_at_open() -> None:
    """Whatever the process before left in the camera does not reach the raw picture."""
    api = RawAsi()
    api.values[Control.WB_R] = 87
    cam, _ = make(api, ZwoSettings(bayer=0, wb_unity_r=50, wb_unity_b=50))
    cam.capture(CaptureRequest(1_000_000, 100.0, raw=True))
    assert api.values[Control.WB_R] == 0  # the fake's default, as `_wb_gain` assumes


class SkyAsi(FakeAsi):
    """A sky redder on one side and bluer on the other, through any Bayer pattern."""

    def __init__(self, truth: Bayer, colourful: bool = True) -> None:
        super().__init__(width=1600, height=1200)
        self.info = CameraInfo(0, "ZWO ASI678MC", 1600, 1200, True, 2.0, 12, int(Bayer.RG))
        self.values[Control.GAMMA] = 50
        self.truth, self.colourful = truth, colourful
        self.taken: list[int] = []

    def read_data(self, camera_id: int, size: int) -> bytes:
        self.taken.append(self.roi[3])
        w, h = self.roi[0], self.roi[1]
        noise = np.random.default_rng(len(self.taken)).normal(0, 3, (h, w))
        slope = np.linspace(-6, 6, w) if self.colourful else np.zeros(w)
        red, green, blue = (40 + k * slope + noise for k in (1, 0, -1))
        if self.roi[3] != ImageType.RAW16:
            bgr = np.empty((h, w, 3), dtype=np.uint8)
            for c, plane in enumerate((blue, green, red)):
                bgr[:, :, c] = plane
            return bgr.tobytes()
        raw = np.empty((h, w), dtype="<u2")
        for (y, x), plane in zip(CELL[self.truth], (red, green, green, blue), strict=True):
            raw[y::2, x::2] = plane[y::2, x::2] * 256
        return raw.tobytes()


def _raw(exposure_us: int = 30_000_000, gain: float = 100.0) -> CaptureRequest:
    return CaptureRequest(exposure_us, gain, raw=True)


@pytest.mark.parametrize("truth", list(Bayer))
def test_zwo_measures_the_pattern_whatever_the_sdk_says(truth: Bayer) -> None:
    """SPEC §4.15: the SDK says RGGB; on the reference camera the mosaic is BGGR."""
    api = SkyAsi(truth)
    cam, _ = make(api, ZwoSettings(wb_r=50, wb_b=50, wb_unity_r=50, wb_unity_b=50))
    first = cam.capture(_raw())
    assert first.bayer is None  # a colour frame, stored like any other
    assert cam.bayer is None
    second = cam.capture(_raw())
    assert second.bayer is not None
    assert cam.bayer == second.bayer_pattern == truth
    # Redder on the right, as the camera's own picture shows it: no swap.
    for frame in (first, second):
        left, right = frame.image[:, :300].mean((0, 1)), frame.image[:, -300:].mean((0, 1))
        assert right[0] > left[0] + 5
        assert right[2] < left[2] - 5
    cam.capture(_raw())
    assert api.taken == [ImageType.RGB24, ImageType.RAW16, ImageType.RAW16]


def test_zwo_stays_with_colour_frames_while_the_pattern_is_undecided() -> None:
    """SPEC §4.15: nothing raw leaves the adapter, and it tries again after 30 min."""
    api = SkyAsi(Bayer.BG, colourful=False)
    cam, ft = make(api)
    frames = [cam.capture(_raw())]
    with pytest.raises(FrameDiscardedError):
        cam.capture(_raw())
    frames += [cam.capture(_raw()) for _ in range(3)]
    assert all(f.bayer is None and f.wb is None for f in frames)
    # The raw frame that showed nothing was thrown away; colour frames follow.
    assert api.taken == [ImageType.RGB24, ImageType.RAW16, *[ImageType.RGB24] * 3]
    ft.t += PATTERN_RETRY_S
    api.colourful = True
    assert cam.capture(_raw()).bayer is None
    assert cam.capture(_raw()).bayer is not None
    assert cam.bayer == Bayer.BG


def test_zwo_compares_only_frames_that_belong_together() -> None:
    """SPEC §4.15: not after a pause, not after a mode change, not a short exposure."""
    api = SkyAsi(Bayer.BG)
    cam, ft = make(api)
    cam.capture(_raw())
    ft.t += 61
    assert cam.capture(_raw()).bayer is None
    cam.capture(CaptureRequest(30_000_000, 100.0))  # a day frame between
    assert cam.capture(_raw()).bayer is None
    assert cam.capture(_raw(1000, 0.0)).bayer is None  # the moon HDR ladder
    assert cam.capture(_raw(gain=170.0)).bayer is None
    assert ImageType.RAW16 not in api.taken
    assert cam.capture(_raw(gain=170.0)).bayer is not None


def test_pattern_scores_need_enough_sky() -> None:
    small = np.zeros((200, 200, 3), dtype=np.uint8)
    reference = colour_reference(small)
    assert reference is not None
    scores = pattern_scores(reference, np.zeros((200, 200), dtype=np.uint16))
    assert decide(scores) is None
    assert colour_reference(small[:100]) is None
