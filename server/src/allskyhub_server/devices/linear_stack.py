"""The deep stack from a camera's linear frames, built on the hub (SPEC §5.2 "From linear
frames", §4.15 "Who stacks").

For a night whose linear frames the hub fetched (devices/linear_fetch.py) it builds the
stack (packages/stack, clouds.py): once the night is over and every
linear frame the camera named is here, or two days after the night from those that came.
With fewer than 20 frames that pass the tests there is none. The result is listed as the
night's products ``deepstack.jpg`` and ``deepstack-linear.tif``; the linear frames go
three days after. Of a night with enough frames under a clear sky it takes every dark,
moonless one and lets the stars in them decide (packages/stack, clouds.py).

The hub has neither the camera's sky mask nor its profile's image circle (SPEC §4.7 keeps
both on the camera): it stacks inside the default circle.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from PIL import Image as PILImage
from sqlalchemy import and_, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_protocol import PRODUCT_NAMES, FrameInfo, FrameVariant, ProductKind, SkyMetrics
from allskyhub_server.devices import astro, tonight
from allskyhub_server.devices.images import ImageStore
from allskyhub_server.devices.station_solve import from_orientation
from allskyhub_server.models import Device, Frame, LinearNight, Product, SkySample
from allskyhub_solve.solve import Solution
from allskyhub_stack import clouds
from allskyhub_stack import deepstack as ds
from allskyhub_stack import linear as ls

log = logging.getLogger(__name__)

INTERVAL_S = 600.0
# A stack takes most of the processor for minutes: not while the cameras connect again and
# send their backlog after a start.
START_DELAY_S = 180.0
# SPEC §4.15: without every frame, the stack is built two days after the night.
GIVE_UP = dt.timedelta(days=2)
# SPEC §5.2: the linear frames stay three days after the stack.
KEEP_AFTER = dt.timedelta(days=3)
TRIES = 3  # a stack that fails takes minutes: not every INTERVAL_S for good
THUMB_WIDTH = 400  # as the camera's product thumbnails
BUILT, NONE = "built", "none"


@dataclass(frozen=True)
class _Job:
    device_id: str
    night_id: str
    frames: list[FrameInfo]
    sol: Solution
    lat: float
    lon: float


def night_end(night_id: str, zone: dt.tzinfo, place: tuple[float, float] | None) -> dt.datetime:
    """When the night is over: sunrise at the camera, or the next local noon without a
    place or a sunrise."""
    noon = dt.datetime.strptime(night_id, "%Y%m%d").replace(hour=12, tzinfo=zone)
    if place is not None:
        sunrise = astro.night_after(noon.astimezone(dt.UTC), *place).sunrise
        if sunrise is not None:
            return sunrise
    return (noon + dt.timedelta(days=1)).astimezone(dt.UTC)


def _build(store: ImageStore, job: _Job) -> tuple[int, int, int, dict[str, Any] | None] | None:
    """In a thread: stack and write the files. Returns (frames, size of the JPEG, size of
    the TIFF, what it shows), None when too few frames could be read."""

    def read(f: FrameInfo) -> ls.U16 | None:
        try:
            return ls.decode(store.linear_path(job.device_id, job.night_id, f.name).read_bytes())
        except (OSError, ValueError):
            return None

    stacked = clouds.stack(job.frames, read, ds.Place(job.sol, job.lat, job.lon))
    if stacked is None:
        return None
    jpg_name, tif_name = (PRODUCT_NAMES[k][0] for k in (ProductKind.DEEPSTACK, _TIF))
    jpg = store.product_path(job.device_id, job.night_id, jpg_name, FrameVariant.FULL)
    thumb = store.product_path(job.device_id, job.night_id, jpg_name, FrameVariant.THUMB)
    tif = store.product_path(job.device_id, job.night_id, tif_name, FrameVariant.FULL)
    for path in (jpg, thumb, tif):
        path.parent.mkdir(parents=True, exist_ok=True)
    image = PILImage.fromarray(stacked.image)
    _replace(jpg, lambda tmp: image.save(tmp, format="JPEG", quality=90))
    height = max(1, round(image.height * THUMB_WIDTH / image.width))
    small = image.resize((THUMB_WIDTH, height))
    _replace(thumb, lambda tmp: small.save(tmp, format="JPEG", quality=80))
    _replace(tif, lambda tmp: ls.save_tiff(tmp, stacked))
    return stacked.frames, jpg.stat().st_size, tif.stat().st_size, stacked.sights


_TIF = ProductKind.DEEPSTACK_LINEAR


def _replace(path: Path, write: Callable[[Path], None]) -> None:
    tmp = path.with_name(path.name + ".part")
    try:
        write(tmp)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


class LinearStacker:
    def __init__(self, maker: async_sessionmaker[AsyncSession], store: ImageStore) -> None:
        self._maker = maker
        self._store = store
        self._failed: dict[tuple[str, str], int] = {}

    async def run_forever(self) -> None:
        await asyncio.sleep(START_DELAY_S)
        while True:
            try:
                await self.run_once()
            except Exception:
                log.exception("stacking linear frames failed")
            await asyncio.sleep(INTERVAL_S)

    async def run_once(self, now: dt.datetime | None = None) -> int:
        """Look at every night with linear frames and no decision yet; how many were
        decided (a stack, or none)."""
        now = now or dt.datetime.now(dt.UTC)
        async with self._maker() as db:
            nights = (
                await db.execute(
                    select(Frame.device_id, Frame.night_id)
                    .outerjoin(
                        LinearNight,
                        and_(
                            LinearNight.device_id == Frame.device_id,
                            LinearNight.night_id == Frame.night_id,
                        ),
                    )
                    .where(Frame.has_linear.is_(True), LinearNight.device_id.is_(None))
                    .group_by(Frame.device_id, Frame.night_id)
                    .order_by(Frame.night_id)
                )
            ).all()
        done = 0
        for device_id, night_id in nights:
            try:
                done += await self._night(device_id, night_id, now)
            except Exception:
                log.exception(
                    "deep stack of night %s failed", night_id, extra={"device_id": device_id}
                )
        return done

    async def _night(self, device_id: str, night_id: str, now: dt.datetime) -> bool:
        async with self._maker() as db:
            device = await db.get(Device, device_id)
            if device is None:
                return False
            status = device.last_status or {}
            settings = cast(dict[str, Any], status.get("settings") or {})
            lat, lon = settings.get("latitude"), settings.get("longitude")
            place = (
                (float(lat), float(lon))
                if isinstance(lat, int | float) and isinstance(lon, int | float)
                else None
            )
            end = night_end(night_id, tonight.zone_for(settings.get("timezone")), place)
            if now < end:
                return False
            late = now >= end + GIVE_UP
            missing = await db.scalar(
                select(func.count())
                .select_from(Frame)
                .where(
                    Frame.device_id == device_id,
                    Frame.night_id == night_id,
                    Frame.linear.is_(True),
                    Frame.has_linear.is_(False),
                )
            )
            if missing and not late:
                return False  # the camera still has some: linear_fetch gets them
            found: object = status.get("orientation")
            sol = from_orientation(cast(dict[str, Any], found)) if isinstance(found, dict) else None
            if place is None or sol is None:
                if late:
                    await self._decide(device_id, night_id, NONE, 0, "no place or orientation", now)
                return late
            rows = await db.scalars(
                select(Frame)
                .where(
                    Frame.device_id == device_id,
                    Frame.night_id == night_id,
                    Frame.has_linear.is_(True),
                )
                .order_by(Frame.captured_at)
            )
            frames = [
                FrameInfo.model_validate(
                    {
                        "captured_at": f.captured_at, "night_id": f.night_id, "name": f.name,
                        "mode": f.mode, "exposure_us": f.exposure_us, "gain": f.gain,
                        "mean": f.mean, "sun_elevation": f.sun_elevation,
                        "profile": device.profile or "", "bad": f.bad, "linear": True, "wb": f.wb,
                    }
                )
                for f in rows
            ]  # fmt: skip
            samples = await db.scalars(
                select(SkySample).where(
                    SkySample.device_id == device_id, SkySample.night_id == night_id
                )
            )
            sky = [
                SkyMetrics(at=s.at, night_id=night_id, cloud_cover=s.cloud_cover) for s in samples
            ]
        chosen = ls.usable(ds.pick(frames, sky, *place))
        few = f"fewer than {ds.MIN_FRAMES} clear, dark, moonless frames"
        if len(chosen) < ds.MIN_FRAMES:
            await self._decide(device_id, night_id, NONE, len(chosen), few, now)
            return True
        dark = ls.usable(ds.dark(frames, *place))
        job = _Job(device_id, night_id, dark, sol, *place)
        # No database connection is held while the stack is built (minutes).
        try:
            built = await asyncio.to_thread(_build, self._store, job)
        except Exception:
            tries = self._failed[device_id, night_id] = (
                self._failed.get((device_id, night_id), 0) + 1
            )
            if tries < TRIES:
                raise
            log.exception("deep stack of night %s failed", night_id, extra={"device_id": device_id})
            note = f"failed {tries} times"
            await self._decide(device_id, night_id, NONE, len(chosen), note, now)
            return True
        if built is None:
            await self._decide(device_id, night_id, NONE, len(chosen), few, now)
            return True
        used, jpg_size, tif_size, sights = built
        async with self._maker() as db:
            for kind, size, thumb in (
                (ProductKind.DEEPSTACK, jpg_size, True),
                (_TIF, tif_size, False),
            ):
                name, content_type = PRODUCT_NAMES[kind]
                values = {
                    "kind": kind.value, "content_type": content_type, "size": size,
                    "duration_s": None, "thumbnail": thumb, "has_full": True,
                    "has_thumb": thumb, "full_at": now,
                }  # fmt: skip
                await db.execute(
                    pg_insert(Product)
                    .values(device_id=device_id, night_id=night_id, name=name, **values)
                    .on_conflict_do_update(
                        index_elements=["device_id", "night_id", "name"], set_=values
                    )
                )
            await db.commit()
        await self._decide(device_id, night_id, BUILT, used, "", now, sights)
        return True

    async def _decide(
        self,
        device_id: str,
        night_id: str,
        state: str,
        frames: int,
        note: str,
        now: dt.datetime,
        sights: dict[str, Any] | None = None,
    ) -> None:
        async with self._maker() as db:
            await db.execute(
                pg_insert(LinearNight)
                .values(
                    device_id=device_id, night_id=night_id, state=state, frames=frames,
                    note=note, built_at=now, sights=sights,
                )
                .on_conflict_do_nothing()
            )  # fmt: skip
            await db.commit()
        log.info(
            "deep stack on the hub, night %s: %s, %d frames%s",
            night_id,
            state,
            frames,
            f" ({note})" if note else "",
            extra={"device_id": device_id},
        )


async def purge(db: AsyncSession, store: ImageStore, now: dt.datetime) -> None:
    """SPEC §5.2: a night's linear frames go three days after its stack (or after the
    decision that there is none)."""
    old = (
        await db.execute(
            select(LinearNight.device_id, LinearNight.night_id).where(
                LinearNight.cleared_at.is_(None), LinearNight.built_at < now - KEEP_AFTER
            )
        )
    ).all()
    for device_id, night_id in old:
        names = await db.scalars(
            select(Frame.name).where(
                Frame.device_id == device_id,
                Frame.night_id == night_id,
                Frame.has_linear.is_(True),
            )
        )
        for name in names:
            with contextlib.suppress(OSError):
                await asyncio.to_thread(
                    store.delete_frame, device_id, night_id, name, FrameVariant.LINEAR
                )
        await db.execute(
            update(Frame)
            .where(Frame.device_id == device_id, Frame.night_id == night_id)
            .values(has_linear=False, linear=False)
        )
        await db.execute(
            update(LinearNight)
            .where(LinearNight.device_id == device_id, LinearNight.night_id == night_id)
            .values(cleared_at=now)
        )
