"""Fetching a camera's linear frames for the deep stack (SPEC §4.15 "Who stacks", §6.5).

The hub stacks for the cameras it was told to (``Device.stack_linear``, set by the hub's
admin). For those it fetches every frame whose ``frame`` message said ``linear: true``,
one at a time: ``upload_frame`` with ``variant: linear``, then the device's ``ack`` after
its upload. After a break the rest is fetched when the camera is back, oldest first, as
long as the camera still has them (two days after the night, §4.15).

One task per camera, started by a frame, a connection or the switch; it ends when nothing
is left, the camera is gone or does not know the variant.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_protocol import Ack, ErrorCode
from allskyhub_server.devices.connections import ConnectionRegistry, DeviceOfflineError
from allskyhub_server.models import Device, Frame

log = logging.getLogger(__name__)

# The camera keeps a linear frame two days after its night (SPEC §4.15); older ones are gone.
KEPT = dt.timedelta(days=3)
# An upload of about 10 MB over a slow line, and the camera's answer after it.
WAIT_S = 300.0


class LinearFetch:
    def __init__(
        self, maker: async_sessionmaker[AsyncSession], registry: ConnectionRegistry
    ) -> None:
        self._maker = maker
        self._registry = registry
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def kick(self, device_id: str) -> None:
        """Fetch what is missing for this camera, unless that already runs."""
        task = self._tasks.get(device_id)
        if task is None or task.done():
            self._tasks[device_id] = asyncio.create_task(self._run(device_id))

    async def restart(self, device_id: str) -> None:
        """A new connection: what waited for an answer on the old one never gets it."""
        task = self._tasks.pop(device_id, None)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.kick(device_id)

    async def stop(self) -> None:
        tasks = [t for t in self._tasks.values() if not t.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def idle(self, device_id: str) -> None:
        """For tests: until this camera's fetching has ended."""
        task = self._tasks.get(device_id)
        if task is not None:
            await asyncio.wait({task})

    async def _next(self, device_id: str) -> tuple[str, str] | None:
        async with self._maker() as db:
            device = await db.get(Device, device_id)
            if device is None or not device.stack_linear:
                return None
            row = (
                await db.execute(
                    select(Frame.night_id, Frame.name)
                    .where(
                        Frame.device_id == device_id,
                        Frame.linear.is_(True),
                        Frame.has_linear.is_(False),
                        Frame.created_at > dt.datetime.now(dt.UTC) - KEPT,
                    )
                    .order_by(Frame.captured_at)
                    .limit(1)
                )
            ).first()
            return (row[0], row[1]) if row is not None else None

    async def _gone(self, device_id: str, night_id: str, name: str) -> None:
        """The camera has no linear file for this frame (any more)."""
        async with self._maker() as db:
            await db.execute(
                update(Frame)
                .where(Frame.device_id == device_id, Frame.night_id == night_id, Frame.name == name)
                .values(linear=False)
            )
            await db.commit()

    async def _run(self, device_id: str) -> None:
        try:
            while (wanted := await self._next(device_id)) is not None:
                night_id, name = wanted
                try:
                    reply = await self._registry.fetch_linear(device_id, night_id, name, WAIT_S)
                except (DeviceOfflineError, TimeoutError):
                    return  # the next frame or connection starts it again
                if isinstance(reply, Ack):
                    continue
                if reply.code == ErrorCode.NOT_FOUND:
                    await self._gone(device_id, night_id, name)
                    continue
                # `invalid_args`: an older device; `failed`: the upload did not get through.
                log.info(
                    "linear frame not fetched: %s",
                    reply.code,
                    extra={"device_id": device_id},
                )
                return
        except asyncio.CancelledError:
            raise
        except Exception:  # a fetch must never take the connection's handler with it
            log.exception("fetching linear frames failed", extra={"device_id": device_id})
