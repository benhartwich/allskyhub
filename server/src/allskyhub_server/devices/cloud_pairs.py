"""Cloud base heights from camera pairs (roadmap N10; devices/cloud_height.py measures).

A pair is two cameras 2–30 km apart, both connected, with a trusted clock (SPEC §4.4) and a
plate solve with its lens (§4.8, §6.3), whose data may meet as for meteors
(``meteor_pairs.may_pair``: the same owner, or both owners joined the network). Stations
(§10) are left out: the hub cannot ask them for the next frame.

Every ``EVERY`` the hub asks both cameras of each pair for their next two good frames in
full (§6.5: the hub decides what it fetches; these count as the latest image, like the
one it fetches every few minutes anyway). ``ANALYSE_AFTER`` later it takes two frames of
one camera and the other camera's frame closest in time, and measures. Every try is kept,
also without a height: the trial (admins only, like N9b) is about how often a pair finds
the clouds and how well the heights agree.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import itertools
import logging
import math
from dataclasses import dataclass
from typing import Any

import numpy as np
from PIL import Image
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_protocol import FrameVariant
from allskyhub_server.devices import (
    cloud_height,
    fireball,
    meteor_pairs,
    sky_overlay,
    triangulation,
)
from allskyhub_server.devices.connections import ConnectionRegistry
from allskyhub_server.devices.images import ImageStore
from allskyhub_server.models import CloudHeight, Device, Frame

log = logging.getLogger(__name__)

EVERY = dt.timedelta(minutes=30)
WISH_FRAMES = 2
WISH_FOR = dt.timedelta(minutes=5)
# Long enough for two frames of a camera that waits a minute between frames, and their
# uploads.
ANALYSE_AFTER = dt.timedelta(minutes=7)
TICK_S = 60.0
KEEP = dt.timedelta(days=60)
MAX_PIXELS = 50_000_000  # a larger picture is left out before it is decoded
STATUSES = ("ok", "no_texture", "no_match", "too_far_apart_in_time", "frames_missing")


def camera(device: Device) -> cloud_height.Camera | None:
    """The camera as the measurement needs it; None without place, lens or a trusted clock."""
    status: dict[str, Any] = device.last_status or {}
    if status.get("time_trusted") is not True:
        return None
    found = sky_overlay.orientation(status)
    if found is None or found.lens is None:
        return None
    settings: dict[str, Any] = status.get("settings") or {}
    lat, lon = settings.get("latitude"), settings.get("longitude")
    if not isinstance(lat, int | float) or not isinstance(lon, int | float):
        return None
    elevation = settings.get("elevation_m")
    height = float(elevation) / 1000 if isinstance(elevation, int | float) else 0.0
    sigma = triangulation.DEFAULT_SIGMA_DEG
    if math.isfinite(found.rms_deg):
        sigma = min(max(found.rms_deg, triangulation.MIN_SIGMA_DEG), 2.0)
    return cloud_height.Camera(
        float(lat), float(lon), height, found.lens, found.north_deg, found.mirrored, sigma
    )


@dataclass(frozen=True)
class Pair:
    a: Device
    b: Device
    distance_km: float

    @property
    def key(self) -> tuple[str, str]:
        return (self.a.id, self.b.id)


async def pairs(db: AsyncSession, online: list[str]) -> list[Pair]:
    """The pairs among the connected cameras, the smaller id first."""
    if len(online) < 2:
        return []
    devices = list(
        await db.scalars(
            select(Device)
            .where(Device.id.in_(online), Device.kind == "camera", Device.owner_id.is_not(None))
            .order_by(Device.id)
        )
    )
    cams = [(d, c) for d in devices if (c := camera(d)) is not None]
    found: list[Pair] = []
    for (da, ca), (db_, cb) in itertools.combinations(cams, 2):
        if not meteor_pairs.may_pair(da, db_):
            continue
        km = fireball.distance_km(ca.lat, ca.lon, cb.lat, cb.lon)
        if cloud_height.MIN_BASELINE_KM <= km <= cloud_height.MAX_BASELINE_KM:
            found.append(Pair(da, db_, km))
    return found


@dataclass(frozen=True)
class Choice:
    """Two frames of camera ``a`` (the clouds' motion) and camera ``b``'s frame."""

    a: str
    a1: Frame
    a2: Frame | None
    b: str
    b1: Frame

    @property
    def gap_s(self) -> float:
        return (self.b1.captured_at - self.a1.captured_at).total_seconds()


def choose(frames: dict[str, list[Frame]]) -> Choice | None:
    """The frames closest in time: for each frame of one camera the nearest frame of the
    other, which needs a second frame for the motion."""
    best: Choice | None = None
    keys = list(frames)
    for x, y in ((keys[0], keys[1]), (keys[1], keys[0])):
        xs, ys = frames[x], frames[y]
        for yf in ys:
            by_gap = sorted(xs, key=lambda f: abs((f.captured_at - yf.captured_at).total_seconds()))
            if not by_gap:
                continue
            option = Choice(x, by_gap[0], by_gap[1] if len(by_gap) > 1 else None, y, yf)
            if option.a2 is None and abs(option.gap_s) > 2:
                continue
            if best is None or abs(option.gap_s) < abs(best.gap_s):
                best = option
    return best


def _grey(path: str) -> cloud_height.Image | None:
    try:
        with Image.open(path) as image:
            if image.size[0] * image.size[1] > MAX_PIXELS:
                return None
            return np.asarray(image.convert("L"), dtype=np.float32)
    except Exception:  # Pillow raises many kinds for broken files; one must not end the round
        return None


def _measure(
    paths: dict[str, str], cams: dict[str, cloud_height.Camera], choice: Choice
) -> cloud_height.Result | None:
    """Decoding and measuring take seconds: run in a thread."""
    grey = {k: _grey(p) for k, p in paths.items()}
    a1, b1 = grey["a1"], grey["b1"]
    if a1 is None or b1 is None:
        return None
    t0 = choice.a1.captured_at

    def shot(image: cloud_height.Image, frame: Frame) -> cloud_height.Shot:
        return cloud_height.Shot(image, (frame.captured_at - t0).total_seconds())

    a2 = grey.get("a2")
    return cloud_height.measure(
        cams[choice.a],
        cams[choice.b],
        shot(a1, choice.a1),
        shot(a2, choice.a2) if a2 is not None and choice.a2 is not None else None,
        shot(b1, choice.b1),
    )


async def analyse(
    db: AsyncSession, store: ImageStore, pair: Pair, start: dt.datetime
) -> CloudHeight:
    """Measure with the full frames the pair took since ``start`` and keep the try."""
    frames: dict[str, list[Frame]] = {}
    for device in (pair.a, pair.b):
        frames[device.id] = list(
            await db.scalars(
                select(Frame)
                .where(
                    Frame.device_id == device.id,
                    Frame.has_full.is_(True),
                    Frame.captured_at >= start - dt.timedelta(minutes=1),
                    Frame.captured_at <= start + ANALYSE_AFTER,
                )
                .order_by(Frame.captured_at)
            )
        )
    row = CloudHeight(
        device_a=pair.a.id,
        device_b=pair.b.id,
        at=start,
        status="frames_missing",
        baseline_km=round(pair.distance_km, 2),
        result={},
    )
    choice = choose(frames)
    cams = {d.id: camera(d) for d in (pair.a, pair.b)}
    if choice is None or any(c is None for c in cams.values()):
        db.add(row)
        await db.commit()
        return row
    paths = {"a1": choice.a1, "b1": choice.b1} | ({"a2": choice.a2} if choice.a2 else {})
    files = {
        k: str(store.frame_path(f.device_id, f.night_id, f.name, FrameVariant.FULL))
        for k, f in paths.items()
    }
    ready = {k: v for k, v in cams.items() if v is not None}
    # Measuring takes seconds: give the connection back meanwhile. Detached first, the
    # frames and cameras keep what they loaded (a rollback would expire it).
    db.expunge_all()
    await db.rollback()
    result = await asyncio.to_thread(_measure, files, ready, choice)
    row.device_a, row.device_b = choice.a, choice.b
    row.at = choice.a1.captured_at
    if result is not None:
        row.status = result.status
        row.height_km = result.height_km
        row.spread_km = result.spread_km
        row.result = {
            "layers": [dataclasses.asdict(layer) for layer in result.layers],
            "patches": [dataclasses.asdict(p) for p in result.patches],
            "tried": result.tried,
            "frames": {
                "a": [f.name for f in (choice.a1, choice.a2) if f is not None],
                "b": [choice.b1.name],
            },
            "gap_s": round(choice.gap_s, 1),
            "sun_deg": round(choice.a1.sun_elevation, 1),
        }
    db.add(row)
    await db.commit()
    return row


class CloudPairs:
    """The trial's clock: asks the pairs for frames and measures them a little later."""

    def __init__(
        self,
        maker: async_sessionmaker[AsyncSession],
        store: ImageStore,
        registry: ConnectionRegistry,
    ) -> None:
        self.maker, self.store, self.registry = maker, store, registry
        self.pending: dict[tuple[str, str], dt.datetime] = {}
        self.next_start: dt.datetime | None = None

    async def round_once(self, now: dt.datetime) -> int:
        """One tick; returns how many tries it measured."""
        done = 0
        async with self.maker() as db:
            due = [k for k, started in self.pending.items() if now - started >= ANALYSE_AFTER]
            for key in due:
                start = self.pending.pop(key)
                a, b = await db.get(Device, key[0]), await db.get(Device, key[1])
                if a is None or b is None or not meteor_pairs.may_pair(a, b):
                    continue
                ca, cb = camera(a), camera(b)
                if ca is None or cb is None:
                    continue
                km = fireball.distance_km(ca.lat, ca.lon, cb.lat, cb.lon)
                await analyse(db, self.store, Pair(a, b, km), start)
                done += 1
            if self.next_start is None or now >= self.next_start:
                self.next_start = now + EVERY
                for pair in await pairs(db, self.registry.online_ids()):
                    if pair.key in self.pending:
                        continue
                    for device in (pair.a, pair.b):
                        self.registry.wish_frames(device.id, WISH_FRAMES, now + WISH_FOR)
                    self.pending[pair.key] = now
        return done

    async def run_forever(self) -> None:
        while True:
            try:
                done = await self.round_once(dt.datetime.now(dt.UTC))
                if done:
                    log.info("cloud heights: %d pairs measured", done)
            except Exception:  # a broken frame or the database away: the next tick tries again
                log.exception("cloud heights round failed")
            await asyncio.sleep(TICK_S)


async def purge(db: AsyncSession, now: dt.datetime) -> None:
    await db.execute(delete(CloudHeight).where(CloudHeight.at < now - KEEP))
