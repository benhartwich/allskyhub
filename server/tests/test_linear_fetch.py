"""The hub fetches a camera's linear frames for the deep stack (SPEC §4.15, §6.5)."""

from __future__ import annotations

import asyncio
import datetime as dt
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from websockets.asyncio.client import ClientConnection

from allskyhub_protocol import (
    Ack,
    Command,
    CommandName,
    Envelope,
    ErrorCode,
    ErrorReply,
    FrameInfo,
    FrameVariant,
    Hello,
    UploadFrameArgs,
    WhiteBalance,
    parse_envelope,
)
from allskyhub_server import maintenance
from allskyhub_server.devices.images import ImageStore
from allskyhub_server.devices.linear_fetch import LinearFetch
from allskyhub_server.models import Device, Frame
from allskyhub_server.settings import Settings
from tests.fake_device import FakeDevice
from tests.helpers import csrf_from, owner_email
from tests.ws_helpers import JPEG, TS, device_ws, frame_info, paired_token, send

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
NIGHT = "20261006"


def linear_frame(minute: int) -> FrameInfo:
    name = f"image-202610062{minute:03d}00.jpg"
    return frame_info(name).model_copy(
        update={
            "captured_at": TS + dt.timedelta(minutes=minute),
            "linear": True,
            "wb": WhiteBalance(red=1.05, blue=0.96),
        }
    )


async def switch(app: FastAPI, device_id: str, on: bool = True) -> None:
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        await db.execute(update(Device).where(Device.id == device_id).values(stack_linear=on))
        await db.commit()


async def linear_request(ws: ClientConnection) -> tuple[str, UploadFrameArgs]:
    """The next ``upload_frame`` for a linear file (others are skipped) and its id."""
    while True:
        env = parse_envelope(await asyncio.wait_for(ws.recv(), 15))
        if isinstance(env.body, Command) and env.body.name is CommandName.UPLOAD_FRAME:
            args = UploadFrameArgs.model_validate(env.body.args)
            if args.variant is FrameVariant.LINEAR:
                return env.id, args


async def no_linear_request(ws: ClientConnection, within: float = 0.5) -> None:
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(within):
            await linear_request(ws)


async def rows(app: FastAPI, device_id: str) -> dict[str, Frame]:
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        found = await db.scalars(select(Frame).where(Frame.device_id == device_id))
        return {f.name: f for f in found}


async def test_linear_frames_are_fetched_one_at_a_time(
    app: FastAPI, client: httpx.AsyncClient, live_app: str, settings: Settings
) -> None:
    dev = FakeDevice()
    token = await paired_token(client, dev)
    await switch(app, dev.device_id)
    store: ImageStore = app.state.images
    auth = {"Authorization": f"Bearer {token}"}
    async with (
        device_ws(live_app, token) as ws,
        httpx.AsyncClient(base_url=f"http://{live_app}") as dc,
    ):
        await send(ws, Hello(device_id=dev.device_id, profile=dev.profile, agent_version="0.9"))
        first, second = linear_frame(1), linear_frame(2)
        await send(ws, first)
        await send(ws, second)
        ref, args = await linear_request(ws)
        assert (args.night_id, args.name) == (NIGHT, "image-20261006200100.jpg")
        # One at a time: the second waits for the first one's answer.
        await no_linear_request(ws)

        url = f"/device/v1/frames/{NIGHT}/{args.name}?variant=linear"
        wrong = await dc.put(url, content=PNG, headers=auth)
        assert wrong.status_code == 400  # no Content-Type image/png
        png = {**auth, "Content-Type": "image/png"}
        assert (await dc.put(url, content=JPEG, headers=png)).status_code == 400
        other = f"/device/v1/frames/{NIGHT}/image-20261006200200.jpg?variant=linear"
        assert (await dc.put(other, content=PNG, headers=png)).status_code == 404
        # A rejected upload can be retried.
        assert (await dc.put(url, content=PNG, headers=png)).status_code == 204
        assert (await dc.put(url, content=PNG, headers=png)).status_code == 404
        path = store.linear_path(dev.device_id, NIGHT, args.name)
        assert path.name == "image-20261006200100.png"
        assert path.read_bytes() == PNG

        await ws.send(Envelope.wrap(Ack(ref=ref), ts=TS).model_dump_json())
        ref, args = await linear_request(ws)
        assert args.name == "image-20261006200200.jpg"
        # The camera has that file no more: the hub does not ask again.
        gone = ErrorReply(ref=ref, code=ErrorCode.NOT_FOUND, message="no linear file")
        await ws.send(Envelope.wrap(gone, ts=TS).model_dump_json())
        await app.state.linear_fetch.idle(dev.device_id)

    found = await rows(app, dev.device_id)
    one, two = found["image-20261006200100.jpg"], found["image-20261006200200.jpg"]
    assert (one.linear, one.has_linear, one.wb) == (True, True, {"red": 1.05, "blue": 0.96})
    assert (two.linear, two.has_linear) == (False, False)

    # The last resort: a linear file no stack took goes after `keep_linear_days`.
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    later = dt.datetime.now(dt.UTC) + dt.timedelta(days=settings.keep_linear_days, hours=1)
    async with maker() as db:
        await maintenance.purge(db, store, settings, later)
    assert not path.exists()
    assert not (await rows(app, dev.device_id))["image-20261006200100.jpg"].has_linear


async def test_without_the_switch_nothing_linear_is_fetched(
    app: FastAPI, client: httpx.AsyncClient, live_app: str
) -> None:
    dev = FakeDevice()
    token = await paired_token(client, dev)
    async with device_ws(live_app, token) as ws:
        await send(ws, Hello(device_id=dev.device_id, profile=dev.profile, agent_version="0.9"))
        await send(ws, linear_frame(1))
        await send(ws, linear_frame(2))
        await no_linear_request(ws)
        async with httpx.AsyncClient(base_url=f"http://{live_app}") as dc:
            url = f"/device/v1/frames/{NIGHT}/image-20261006200100.jpg?variant=linear"
            headers = {"Authorization": f"Bearer {token}", "Content-Type": "image/png"}
            assert (await dc.put(url, content=PNG, headers=headers)).status_code == 404


async def test_missed_frames_are_fetched_when_the_camera_is_back(
    app: FastAPI, client: httpx.AsyncClient, live_app: str
) -> None:
    dev = FakeDevice()
    token = await paired_token(client, dev)
    await switch(app, dev.device_id)
    async with device_ws(live_app, token) as ws:
        await send(ws, Hello(device_id=dev.device_id, profile=dev.profile, agent_version="0.9"))
        await send(ws, linear_frame(1))
        await linear_request(ws)
    # Gone without an answer. Back: the hub asks again, from the hello on.
    async with device_ws(live_app, token) as ws:
        await send(ws, Hello(device_id=dev.device_id, profile=dev.profile, agent_version="0.9"))
        ref, args = await linear_request(ws)
        assert args.name == "image-20261006200100.jpg"
        # The upload fails three times: the hub gives the frame up and goes on.
        for _ in range(2):
            failed = ErrorReply(ref=ref, code=ErrorCode.FAILED, message="timeout")
            await ws.send(Envelope.wrap(failed, ts=TS).model_dump_json())
            await app.state.linear_fetch.idle(dev.device_id)
            await send(ws, linear_frame(2))  # the next frame starts it again
            ref, args = await linear_request(ws)
            assert args.name == "image-20261006200100.jpg"
        failed = ErrorReply(ref=ref, code=ErrorCode.FAILED, message="timeout")
        await ws.send(Envelope.wrap(failed, ts=TS).model_dump_json())
        ref, args = await linear_request(ws)
        assert args.name == "image-20261006200200.jpg"
        # An older agent does not know the variant: the hub stops asking on this connection.
        old = ErrorReply(ref=ref, code=ErrorCode.INVALID_ARGS, message="unknown variant")
        await ws.send(Envelope.wrap(old, ts=TS).model_dump_json())
        await app.state.linear_fetch.idle(dev.device_id)
        await no_linear_request(ws)
    found = await rows(app, dev.device_id)
    assert not found["image-20261006200100.jpg"].linear
    assert found["image-20261006200200.jpg"].linear


async def test_admin_switches_who_stacks(
    app: FastAPI,
    client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dev = FakeDevice()
    await paired_token(client, dev)
    csrf = csrf_from((await client.get("/account")).text)
    on = {"device_id": dev.device_id, "on": "true", "csrf_token": csrf}
    r = await client.post("/admin/stack-linear", data=on, follow_redirects=True)
    assert r.status_code == 404  # not an admin

    monkeypatch.setattr(settings, "admin_emails", await owner_email(app, dev.device_id))
    r = await client.post("/admin/stack-linear", data=on, follow_redirects=True)
    assert r.status_code == 200
    assert "Der Hub stapelt jetzt" in r.text
    assert "Kamera stapelt" in r.text  # the button to hand it back

    async def state() -> bool:
        maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
        async with maker() as db:
            device = await db.get(Device, dev.device_id)
            assert device is not None
            return device.stack_linear

    assert await state()
    off = {"device_id": dev.device_id, "csrf_token": csrf}
    r = await client.post("/admin/stack-linear", data=off, follow_redirects=True)
    assert "stapelt wieder selbst" in r.text
    assert not await state()
    bad = {"device_id": "nope", "on": "true", "csrf_token": csrf}
    r = await client.post("/admin/stack-linear", data=bad, follow_redirects=True)
    assert r.status_code == 400


async def test_a_frame_at_the_last_look_is_not_forgotten(app: FastAPI) -> None:
    """The run had just found nothing left when the next frame came in (seen as a rare
    failure of a loaded test run, 2026-12-23)."""
    looks: list[tuple[str, str] | None] = [None, ("20261006", "a.jpg"), None]
    looking, go_on = asyncio.Event(), asyncio.Event()
    asked: list[str] = []

    class Registry:
        async def fetch_linear(self, device_id: str, night_id: str, name: str, _: float) -> Ack:
            asked.append(name)
            return Ack(ref="x")

    registry: Any = Registry()
    fetch = LinearFetch(app.state.sessionmaker, registry)

    async def next_(device_id: str) -> tuple[str, str] | None:
        found = looks.pop(0)
        looking.set()
        await go_on.wait()
        return found

    fetch._next = next_  # type: ignore[method-assign]  # pyright: ignore[reportPrivateUsage]
    fetch.kick("cam")
    await looking.wait()
    fetch.kick("cam")  # the frame is there now, the run does not know it
    go_on.set()
    await fetch.idle("cam")
    assert asked == ["a.jpg"]
    assert looks == []
