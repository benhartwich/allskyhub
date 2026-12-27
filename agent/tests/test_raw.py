"""Raw frames and linear frames for the deep stack (SPEC §4.15)."""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from allskyhub_agent.adapters.camera import CaptureRequest, Frame, FrameDiscardedError
from allskyhub_agent.adapters.sim import SimCamera, sky_radiance
from allskyhub_agent.core.clock import SimClock
from allskyhub_agent.core.exposure import AutoExposure
from allskyhub_agent.core.sun import sun_elevation
from allskyhub_agent.process.raw import (
    U16,
    Bayer,
    decode_png,
    develop,
    encode_png,
    linear_rgb,
)
from allskyhub_agent.products.build import (
    DEEPSTACK,
    DEEPSTACK_LINEAR,
    ProductConfig,
    build_night,
    night_products,
)
from allskyhub_agent.products.worker import ProductWorker
from allskyhub_agent.profiles import PROFILES, get_profile
from allskyhub_agent.runner import Location, LoopConfig, Runner
from allskyhub_agent.store.images import ImageStore
from allskyhub_agent.store.linear import LinearStore
from allskyhub_protocol import FrameInfo, Mode, WhiteBalance
from allskyhub_stack.deepstack import Place

LOC = Location(50.04, 10.39)
TZ = ZoneInfo("Europe/Vienna")
# Astronomical night at LOC: the moon far below the horizon, and 23° above it.
DARK = datetime(2026, 10, 6, 22, 0, tzinfo=UTC)
MOONLIT = datetime(2026, 10, 1, 22, 0, tzinfo=UTC)


def mosaic(pattern: Bayer, red: int, green: int, blue: int, h: int = 8, w: int = 16) -> U16:
    """A flat colour as the sensor would give it."""
    value = {"R": red, "G": green, "B": blue}
    raw: U16 = np.empty((h, w), dtype=np.uint16)
    first, second = pattern.name
    other = {"RG": "GB", "BG": "GR", "GR": "BG", "GB": "RG"}[pattern.name]
    raw[0::2, 0::2], raw[0::2, 1::2] = value[first], value[second]
    raw[1::2, 0::2], raw[1::2, 1::2] = value[other[0]], value[other[1]]
    return raw


@pytest.mark.parametrize("pattern", list(Bayer))
def test_develop_gives_the_colour_for_every_pattern(pattern: Bayer) -> None:
    raw = mosaic(pattern, 200 << 8, 100 << 8, 20 << 8)
    image = develop(raw, pattern)
    assert image.shape == (8, 16, 3)
    assert image[4, 8].tolist() == [200, 100, 20]  # the upper 8 bits, linear
    assert develop(raw, pattern, edge_aware=True)[4, 8].tolist() == [200, 100, 20]


def test_develop_applies_white_balance_and_clips() -> None:
    raw = mosaic(Bayer.RG, 100 << 8, 100 << 8, 200 << 8)
    image = develop(raw, Bayer.RG, red=1.5, blue=2.0)
    assert image[4, 8].tolist() == [150, 100, 255]
    darker = develop(raw, Bayer.RG, gamma=2.0)[4, 8]
    assert darker[1] < 100  # an exponent above 1 darkens the mid-tones


@pytest.mark.parametrize("pattern", list(Bayer))
def test_linear_rgb_is_one_pixel_per_cell_untouched(pattern: Bayer) -> None:
    raw = mosaic(pattern, 40000, 1000, 7)
    raw[0, 0 if pattern.name[0] == "G" else 1] += 3  # one of the two greens of the first cell
    linear = linear_rgb(raw, pattern)
    assert linear.shape == (4, 8, 3)
    assert linear.dtype == np.uint16
    assert linear[1, 1].tolist() == [40000, 1000, 7]
    assert linear[0, 0].tolist() == [40000, 1002, 7]  # the mean of 1000 and 1003, rounded


def test_png_keeps_all_16_bits() -> None:
    rng = np.random.default_rng(3)
    rgb: U16 = rng.integers(0, 65536, (6, 10, 3)).astype(np.uint16)
    assert bool((decode_png(encode_png(rgb)) == rgb).all())
    with pytest.raises(ValueError, match="not a linear frame"):
        decode_png(b"no png")


def runner_at(
    tmp_path: Path, start: datetime, linear: LinearStore | None, trusted: bool = True
) -> tuple[Runner, SimClock, SimCamera]:
    clock = SimClock(start)
    profile = get_profile("sim")
    camera = SimCamera(
        lambda: sky_radiance(sun_elevation(clock.now(), LOC.lat, LOC.lon)),
        width=160,
        height=90,
        clock=clock,
    )
    runner = Runner(
        camera=camera,
        auto_exposure=AutoExposure(profile.exposure),
        store=ImageStore(tmp_path, TZ),
        clock=clock,
        location=LOC,
        profile=profile.id,
        loop=LoopConfig(day_delay_s=60.0, night_delay_s=30.0),
        mask_radius_frac=profile.image_circle_frac,
        raw_night=True,
        linear=linear,
        time_trusted=lambda: trusted,
        rotate=180,
    )
    return runner, clock, camera


def test_a_frame_after_a_discarded_one_has_its_own_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SPEC §4.15: the raw frame that showed no pattern is not stored, and the colour frame
    after it starts when it really does, not one exposure earlier."""
    linear = LinearStore(tmp_path)
    runner, clock, camera = runner_at(tmp_path, DARK, linear)
    take = camera.capture
    asked: list[datetime] = []

    def capture(req: CaptureRequest) -> Frame:
        asked.append(clock.now())
        if len(asked) == 1:
            clock.sleep(60)
            raise FrameDiscardedError("raw pattern undecided")
        return take(replace(req, raw=False))

    monkeypatch.setattr(camera, "capture", capture)
    info = runner.step()
    assert len(asked) == 2
    assert info.captured_at == asked[1] == DARK + timedelta(seconds=60)
    assert not info.linear
    assert linear.path_for(info.night_id, info.name) is None
    assert len(list((tmp_path / "images" / info.night_id).glob("*.jpg"))) == 1


def test_dark_moonless_frames_get_a_linear_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    linear = LinearStore(tmp_path)
    runner, clock, _ = runner_at(tmp_path, DARK, linear)
    with caplog.at_level("INFO", logger="allskyhub_agent.runner"):
        info = runner.step()
        clock.sleep(runner.delay())
        assert runner.step().linear is True
    # The time it takes is logged once a night.
    assert sum("linear frame:" in r.message for r in caplog.records) == 1
    assert info.mode is Mode.NIGHT
    assert info.linear is True
    path = linear.path_for(info.night_id, info.name)
    assert path is not None
    assert path.parent == tmp_path / "linear" / info.night_id
    assert path.name == info.name.replace(".jpg", ".png")
    data = decode_png(path.read_bytes())
    assert data.shape == (45, 80, 3)  # half the frame
    assert info.name in linear.names(info.night_id)
    # The index and the message carry the mark; a frame without it has no such field.
    stored = ImageStore(tmp_path, TZ).read_index(info.night_id)
    assert stored[0].linear is True
    assert "linear" not in FrameInfo.model_validate(info.model_dump(exclude={"linear"})).model_dump(
        exclude_none=True
    )


def test_no_linear_file_with_the_moon_up_an_untrusted_clock_or_the_stack_off(
    tmp_path: Path,
) -> None:
    for start, store, trusted in (
        (MOONLIT, LinearStore(tmp_path / "a"), True),
        (DARK, LinearStore(tmp_path / "b"), False),
        (DARK, None, True),
    ):
        runner, _, _ = runner_at(tmp_path / "x", start, store, trusted)
        info = runner.step()
        assert info.mode is Mode.NIGHT
        assert info.linear is None
    assert not (tmp_path / "a" / "linear").exists()
    assert not (tmp_path / "b" / "linear").exists()


def test_raw_only_at_night_and_never_in_twilight_files(tmp_path: Path) -> None:
    asked: list[bool] = []
    linear = LinearStore(tmp_path)
    # 2026-10-06 16:30 UTC: the sun about 1° up; run through dusk into the night.
    runner, clock, camera = runner_at(tmp_path, datetime(2026, 10, 6, 16, 30, tzinfo=UTC), linear)
    take = camera.capture

    def capture(req: CaptureRequest):
        asked.append(req.raw)
        return take(req)

    camera.capture = capture  # type: ignore[method-assign]
    infos: list[FrameInfo] = []
    while clock.now() < datetime(2026, 10, 6, 18, 0, tzinfo=UTC):
        infos.append(runner.step())
        clock.sleep(runner.delay())
    assert [i.mode is Mode.NIGHT for i in infos] == asked  # raw exactly in night mode
    assert asked[0] is False
    assert asked[-1] is True
    assert all(i.linear is None for i in infos)  # the sun is still above -18°
    assert infos[-1].sun_elevation > -18.0


def test_no_linear_file_under_15_percent_free_and_capture_goes_on(tmp_path: Path) -> None:
    linear = LinearStore(tmp_path, usage=lambda _p: (1000, 149))
    runner, _, _ = runner_at(tmp_path, DARK, linear)
    info = runner.step()
    assert info.linear is None
    assert info.name.endswith(".jpg")
    assert linear.names(info.night_id) == []


def filled(tmp_path: Path, usage: list[int]) -> LinearStore:
    store = LinearStore(tmp_path, usage=lambda _p: (1000, usage[0]))
    frame: U16 = np.zeros((4, 6, 3), dtype=np.uint16)
    for night in ("20261003", "20261004", "20261006"):
        for name in ("image-1.jpg", "image-2.jpg"):
            assert store.save(night, name, frame)
    return store


def test_linear_frames_go_two_days_after_their_night(tmp_path: Path) -> None:
    store = filled(tmp_path, [500])
    assert store.cleanup("20261006") == ["20261003", "20261004"]
    assert store.names("20261006") == ["image-1.jpg", "image-2.jpg"]
    assert not (tmp_path / "linear" / "20261004").exists()
    assert store.cleanup("20261007") == []  # last night's stay one more day


def test_make_room_removes_the_oldest_first_also_the_current_night(tmp_path: Path) -> None:
    usage = [500]
    store = filled(tmp_path, usage)
    usage[0] = 50
    seen: list[int] = []

    def measure(_p: Path) -> tuple[int, int]:
        seen.append(1)
        return (1000, 50 if len(seen) <= 3 else 200)  # room after three files went

    store = LinearStore(tmp_path, usage=measure)
    assert store.make_room(10.0) == 3
    assert store.names("20261003") == []
    assert store.names("20261004") == ["image-2.jpg"]
    assert not (tmp_path / "linear" / "20261003").exists()
    # Still short: everything goes, the newest night too.
    assert LinearStore(tmp_path, usage=lambda _p: (1000, 50)).make_room(10.0) == 3
    assert store.names("20261006") == []


def test_path_for_takes_only_plain_names(tmp_path: Path) -> None:
    store = filled(tmp_path, [500])
    assert store.path_for("20261006", "image-1.jpg") is not None
    assert store.path_for("20261006", "../20261004/image-1.jpg") is None
    assert store.path_for("../x", "image-1.jpg") is None
    assert store.path_for("20261006", "image-9.jpg") is None


def test_worker_frees_linear_frames_before_any_night(tmp_path: Path) -> None:
    images = ImageStore(tmp_path, TZ)
    for night in ("20261004", "20261005"):
        images.night_dir(night).mkdir(parents=True)
    filled(tmp_path, [500])
    free = [50]
    linear = LinearStore(tmp_path, usage=lambda _p: (1000, free[0]))
    worker = ProductWorker(images, linear=linear, min_free_pct=10.0)
    linear_dir = tmp_path / "linear"

    def usage(_p: Path) -> tuple[int, int]:
        return (1000, 500)  # room again once the linear frames are gone

    from allskyhub_agent.store import images as images_mod

    original = images_mod._disk_usage  # pyright: ignore[reportPrivateUsage]
    images_mod._disk_usage = usage  # pyright: ignore[reportPrivateUsage]
    try:
        worker._check_free()  # pyright: ignore[reportPrivateUsage]
    finally:
        images_mod._disk_usage = original  # pyright: ignore[reportPrivateUsage]
    assert not any(linear_dir.rglob("*.png"))
    assert images.night_dir("20261004").is_dir()


# SPEC §4.15 Space: held in memory while the hub fetches (#626).


class Tick:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _held_store(tmp_path: Path) -> tuple[LinearStore, Tick, U16]:
    tick = Tick()
    store = LinearStore(tmp_path, usage=lambda _: (100, 80), monotonic=tick)
    rgb = np.full((4, 6, 3), 700, dtype=np.uint16)
    return store, tick, rgb


def test_linear_frame_goes_to_the_card_while_the_hub_does_not_fetch(tmp_path: Path) -> None:
    store, _, rgb = _held_store(tmp_path)
    assert store.save("20261007", "a.jpg", rgb)
    assert store.path_for("20261007", "a.jpg") is not None


def test_linear_frame_waits_in_memory_while_the_hub_fetches(tmp_path: Path) -> None:
    store, tick, rgb = _held_store(tmp_path)
    store.save("20261007", "a.jpg", rgb)
    data = store.read("20261007", "a.jpg")
    assert data is not None
    assert (decode_png(data) == rgb).all()
    store.fetched("20261007", "a.jpg")  # the hub's 204: gone from the card
    assert store.read("20261007", "a.jpg") is None

    tick.t += 60
    assert store.save("20261007", "b.jpg", rgb)
    assert store.path_for("20261007", "b.jpg") is None  # not on the card
    assert store.names("20261007") == ["b.jpg"]
    assert store.read("20261007", "b.jpg") is not None
    store.fetched("20261007", "b.jpg")
    assert store.names("20261007") == []
    assert not (tmp_path / "linear" / "20261007" / "b.png").exists()


def test_linear_frame_is_written_after_two_minutes_in_memory(tmp_path: Path) -> None:
    store, tick, rgb = _held_store(tmp_path)
    store.fetched("20261007", "none.jpg")
    store.save("20261007", "a.jpg", rgb)
    tick.t += 119
    assert store.flush() == 0
    assert store.path_for("20261007", "a.jpg") is None
    tick.t += 1
    assert store.flush() == 1
    assert store.path_for("20261007", "a.jpg") is not None
    assert store.read("20261007", "a.jpg") is not None  # still there for a late fetch


def test_at_most_three_linear_frames_wait_in_memory(tmp_path: Path) -> None:
    store, tick, rgb = _held_store(tmp_path)
    store.fetched("20261007", "none.jpg")
    for name in ("a.jpg", "b.jpg", "c.jpg", "d.jpg"):
        tick.t += 20
        store.save("20261007", name, rgb)
    assert store.path_for("20261007", "a.jpg") is not None  # the oldest went to the card
    assert [store.path_for("20261007", n) for n in ("b.jpg", "c.jpg", "d.jpg")] == [None] * 3
    assert store.names("20261007") == ["a.jpg", "b.jpg", "c.jpg", "d.jpg"]


def test_the_hub_no_longer_fetches_after_five_minutes(tmp_path: Path) -> None:
    store, tick, rgb = _held_store(tmp_path)
    store.fetched("20261007", "none.jpg")
    tick.t += 301
    store.save("20261007", "a.jpg", rgb)
    assert store.path_for("20261007", "a.jpg") is not None


def test_flush_everything_writes_what_waits(tmp_path: Path) -> None:
    store, _, rgb = _held_store(tmp_path)
    store.fetched("20261007", "none.jpg")
    store.save("20261007", "a.jpg", rgb)
    assert store.flush(everything=True) == 1
    assert store.path_for("20261007", "a.jpg") is not None


def test_held_linear_frame_is_dropped_when_the_disk_is_full(tmp_path: Path) -> None:
    tick = Tick()
    store = LinearStore(tmp_path, usage=lambda _: (100, 10), monotonic=tick)
    store.fetched("20261007", "none.jpg")
    assert store.save("20261007", "a.jpg", np.zeros((2, 2, 3), dtype=np.uint16))  # in memory
    tick.t += 120
    assert store.flush() == 1
    assert store.read("20261007", "a.jpg") is None


def test_a_fetch_during_the_write_leaves_no_file_behind(tmp_path: Path) -> None:
    """A frame the hub fetches while it goes from memory to the card must not stay on the
    card (it would be fetched or stacked twice), and is found the whole time."""
    store, tick, rgb = _held_store(tmp_path)
    store.fetched("20261007", "none.jpg")
    store.save("20261007", "a.jpg", rgb)
    tick.t += 120
    seen: list[bytes | None] = []

    def fetch() -> None:
        seen.append(store.read("20261007", "a.jpg"))
        store.fetched("20261007", "a.jpg")

    hub = threading.Thread(target=fetch)
    write = store._write  # pyright: ignore[reportPrivateUsage]

    def slow_write(key: tuple[str, str], data: bytes) -> bool:
        hub.start()  # the hub's thread comes while the file is being written
        time.sleep(0.05)
        return write(key, data)

    store._write = slow_write  # type: ignore[method-assign]  # pyright: ignore[reportPrivateUsage]
    assert store.flush() == 1
    hub.join(5)
    assert seen[0] is not None
    assert store.read("20261007", "a.jpg") is None
    assert not (tmp_path / "linear" / "20261007" / "a.png").exists()


# SPEC §5.2 "From linear frames", §4.15 "Who stacks": the camera's own stack.


def _linear_night(tmp_path: Path) -> tuple[ImageStore, LinearStore, Place, str]:
    from allskyhub_protocol import SkyMetrics
    from allskyhub_solve.solve import Solution

    store = ImageStore(tmp_path, ZoneInfo("Europe/Berlin"))
    linear = LinearStore(tmp_path, usage=lambda _: (100, 80))
    sol = Solution(cx=32.0, cy=32.0, a1=30.0, a3=0.0, rot=20.0, flip=-1.0, tilt_east=0.0,
                   tilt_north=0.0, stars=30, rms_px=1.0, rms_deg=0.1,
                   width=64, height=64)  # fmt: skip
    rng = np.random.default_rng(3)
    night = ""
    for i in range(22):
        at = datetime(2026, 10, 10, 21, 0, tzinfo=UTC) + timedelta(minutes=6 * i)
        stored = store.save(np.full((64, 64, 3), 30, dtype=np.uint8), at)
        night = stored.night_id
        info = FrameInfo(
            captured_at=at, night_id=night, name=stored.name, mode=Mode.NIGHT,
            exposure_us=30_000_000, gain=200.0, mean=0.1, sun_elevation=-30.0, profile="sim",
            linear=True, wb=WhiteBalance(red=1.2, blue=0.9),
        )  # fmt: skip
        store.append_index(info)
        store.append_sky(SkyMetrics(at=at, night_id=night, cloud_cover=0.0))
        raw = rng.normal(3000.0, 50.0, (32, 32, 3)).astype(np.uint16)
        assert linear.save(night, stored.name, raw)
    return store, linear, Place(sol, 50.04, 10.39), night


def test_the_camera_stacks_its_linear_frames_and_removes_them(tmp_path: Path) -> None:
    store, linear, place, night = _linear_night(tmp_path)
    result = build_night(
        store, night, ProductConfig(keogram=False, startrails=False, timelapse=False), place, linear
    )
    assert DEEPSTACK in result.built
    folder = store.night_dir(night)
    assert (folder / DEEPSTACK).is_file()
    assert (folder / DEEPSTACK_LINEAR).is_file()
    assert (folder / "deepstack-rest.jpg").is_file()
    assert linear.names(night) == []  # gone once the stack was built from them
    # SPEC §5.2: the stack before stretching is announced too (kind deepstack_linear, no
    # thumbnail); a hub that does not know the kind skips the entry (§6.1).
    announced = night_products(store, night)
    assert announced is not None
    kept = {p.kind.value: p for p in announced.products}["deepstack_linear"]
    assert (kept.name, kept.content_type, kept.thumbnail) == (
        DEEPSTACK_LINEAR,
        "image/tiff",
        False,
    )


def test_the_camera_leaves_the_stack_to_a_hub_that_fetched(tmp_path: Path) -> None:
    store, linear, place, night = _linear_night(tmp_path)
    first = linear.names(night)[0]
    linear.fetched(night, first)
    assert linear.hub_fetched(night)
    mark = tmp_path / "linear" / f"{night}.fetched"
    written = mark.stat().st_mtime_ns
    linear.fetched(night, linear.names(night)[0])  # the mark is written once a night
    assert mark.stat().st_mtime_ns == written
    result = build_night(
        store, night, ProductConfig(keogram=False, startrails=False, timelapse=False), place, linear
    )
    assert result.skipped[DEEPSTACK] == "the hub builds it from the linear frames"
    assert len(linear.names(night)) == 20  # they wait for the hub
    assert LinearStore(tmp_path).hub_fetched(night)  # also after a restart
    later = (datetime.strptime(night, "%Y%m%d") + timedelta(days=3)).strftime("%Y%m%d")  # noqa: DTZ007
    linear.cleanup(later)
    assert not linear.hub_fetched(night)


def test_only_the_compared_camera_takes_its_nights_raw() -> None:
    """SPEC §4.15 "When": the profiles that name a raw mode."""
    raw = {p for p in PROFILES if get_profile(p).raw_night}
    assert raw == {"zwo-asi678mc"}
