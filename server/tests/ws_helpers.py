"""Shared helpers for tests that talk to the device WebSocket (SPEC §6.1)."""

from __future__ import annotations

import asyncio
import datetime as dt
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

from allskyhub_protocol import (
    Command,
    Envelope,
    FrameInfo,
    Mode,
    parse_envelope,
)
from allskyhub_protocol.models import Body
from allskyhub_server.models import Device, EventRecord
from tests.fake_device import FakeDevice
from tests.helpers import claim, make_account

TS = dt.datetime(2026, 10, 6, 21, 30, tzinfo=dt.UTC)
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


def frame_info(name: str = "image-20261006213000.jpg") -> FrameInfo:
    return FrameInfo(
        captured_at=TS,
        night_id="20261006",
        name=name,
        mode=Mode.NIGHT,
        exposure_us=30_000_000,
        gain=120,
        mean=0.21,
        sun_elevation=-35.2,
        profile="zwo-asi678mc",
    )


async def paired_token(client: httpx.AsyncClient, dev: FakeDevice) -> str:
    reg = await dev.register(client)
    assert reg.pairing_code
    await make_account(client)
    await claim(client, reg.pairing_code)
    return await dev.token(client)


def device_ws(host: str, token: str) -> connect:
    return connect(
        f"ws://{host}/device/v1/ws", additional_headers={"Authorization": f"Bearer {token}"}
    )


async def send(ws: ClientConnection, body: Body) -> None:
    await ws.send(Envelope.wrap(body, ts=TS).model_dump_json())


async def next_command(ws: ClientConnection, within: float = 15.0) -> Command:
    """The hub's next command; 15 s for a loaded CI machine, like ``until``."""
    env = parse_envelope(await asyncio.wait_for(ws.recv(), within))
    assert isinstance(env.body, Command)
    return env.body


async def closed_with(ws: ClientConnection) -> int | None:
    with pytest.raises(ConnectionClosed) as info:
        await asyncio.wait_for(ws.recv(), 5)
    return info.value.rcvd.code if info.value.rcvd else None


async def until(check: Callable[[], Awaitable[bool]], within: float = 15.0) -> None:
    """Wait until ``check`` holds; a fixed sleep raced on a loaded CI machine. 15 s, not
    5: test_sky.py ran out of 5 s once on a busy runner (#442, 2026-11-13); waiting longer
    costs nothing while the check passes early."""
    loop = asyncio.get_running_loop()
    end = loop.time() + within
    while not await check():
        if loop.time() > end:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.05)


async def online(app: FastAPI, device_id: str) -> None:
    """Wait until the hub has registered the device's WebSocket."""

    async def check() -> bool:
        return bool(app.state.connections.is_online(device_id))

    await until(check)


async def frame_handled(app: FastAPI, device_id: str, name: str) -> None:
    """Wait until the hub has handled the frame ``name``: only then does "nothing was asked
    for" say something, and only then may a test change what the hub decides by. A fixed
    wait raced on slow machines (13a26fe, 2026-12-26)."""

    async def check() -> bool:
        async with app.state.sessionmaker() as db:
            device = await db.get(Device, device_id)
            last: dict[str, Any] = (device.last_frame if device is not None else None) or {}
            return last.get("name") == name

    await until(check)


async def event_handled(app: FastAPI, device_id: str, event_id: str, confidence: float) -> None:
    """Wait until the hub has stored the event with this confidence (see above)."""

    async def check() -> bool:
        async with app.state.sessionmaker() as db:
            stored = await db.scalar(
                select(EventRecord.confidence).where(
                    EventRecord.device_id == device_id, EventRecord.event_id == event_id
                )
            )
            return stored == confidence

    await until(check)
