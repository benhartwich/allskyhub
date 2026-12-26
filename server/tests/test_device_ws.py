"""Device WebSocket, upload_frame and the live view (SPEC §6.1, §6.3, §6.5)."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, WebSocketDisconnect
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from allskyhub_protocol import (
    CloseCode,
    CommandName,
    FrameVariant,
    Hello,
    Mode,
    Status,
    UploadFrameArgs,
)
from allskyhub_server.devices.connections import (
    Connection,
    ConnectionLostError,
    ConnectionRegistry,
)
from allskyhub_server.devices.images import ImageStore
from allskyhub_server.models import Frame
from tests.fake_device import FakeDevice
from tests.helpers import home_csrf
from tests.ws_helpers import (
    JPEG,
    closed_with,
    device_ws,
    frame_handled,
    frame_info,
    next_command,
    online,
    paired_token,
    send,
    until,
)


async def test_invalid_token_closes_with_reauth(live_app: str) -> None:
    async with device_ws(live_app, "nope") as ws:
        assert await closed_with(ws) == CloseCode.REAUTH


async def test_frame_triggers_upload_and_image_is_shown(
    app: FastAPI, client: httpx.AsyncClient, live_app: str
) -> None:
    dev = FakeDevice()
    token = await paired_token(client, dev)
    async with device_ws(live_app, token) as ws:
        await send(ws, Hello(device_id=dev.device_id, profile=dev.profile, agent_version="0.2"))
        await send(
            ws,
            Status(
                mode=Mode.NIGHT, exposure_us=30_000_000, gain=120, mean=0.2,
                sensor_temp_c=21.5, uptime_s=60, time_trusted=True,
            ),
        )  # fmt: skip
        await send(ws, frame_info())
        wanted = {
            UploadFrameArgs.model_validate((await next_command(ws)).args).variant for _ in range(2)
        }
        assert wanted == {FrameVariant.FULL, FrameVariant.THUMB}

        async with httpx.AsyncClient(base_url=f"http://{live_app}") as dc:
            auth = {"Authorization": f"Bearer {token}"}
            url = "/device/v1/frames/20261006/image-20261006213000.jpg"
            r = await dc.put(url, content=JPEG, headers=auth)
            assert r.status_code == 204, r.text
            # Only once, and only what was asked for.
            assert (await dc.put(url, content=JPEG, headers=auth)).status_code == 404
            other = "/device/v1/frames/20261006/other.jpg"
            assert (await dc.put(other, content=JPEG, headers=auth)).status_code == 404
            bad = await dc.put(url + "?variant=thumb", content=b"GIF89a", headers=auth)
            assert bad.status_code == 400
            # A rejected upload can be retried.
            thumb = await dc.put(url + "?variant=thumb", content=JPEG, headers=auth)
            assert thumb.status_code == 204
            assert (await dc.put(url, content=JPEG)).status_code == 401

        # The latest image was just stored: the next frame asks for nothing.
        await send(ws, frame_info("image-20261006213100.jpg"))
        await frame_handled(app, dev.device_id, "image-20261006213100.jpg")
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(ws.recv(), 0.5)

        page = await client.get(f"/cameras/{dev.device_id}")
        assert "online" in page.text
        assert "21.5 °C" in page.text
        img = await client.get(f"/cameras/{dev.device_id}/image/full.jpg")
        assert img.content == JPEG

        # Someone watches live: every frame is requested in full.
        await client.get(f"/cameras/{dev.device_id}/live")
        await send(ws, frame_info("image-20261006213200.jpg"))
        cmd = await next_command(ws)
        assert cmd.name is CommandName.UPLOAD_FRAME
        assert UploadFrameArgs.model_validate(cmd.args).variant is FrameVariant.FULL


async def test_new_connection_replaces_old(client: httpx.AsyncClient, live_app: str) -> None:
    dev = FakeDevice()
    token = await paired_token(client, dev)
    async with device_ws(live_app, token) as first:
        await send(first, Hello(device_id=dev.device_id, profile=dev.profile, agent_version="1"))
        async with device_ws(live_app, token):
            assert await closed_with(first) == CloseCode.REPLACED


async def test_replacing_logs_no_error(
    client: httpx.AsyncClient, live_app: str, caplog: pytest.LogCaptureFixture
) -> None:
    """2026-10-15: the old connection's loop, waiting for a message when the hub closed it,
    raised "WebSocket is not connected" and uvicorn logged it as an error on every
    reconnect of a camera."""
    dev = FakeDevice()
    token = await paired_token(client, dev)
    with caplog.at_level(logging.ERROR):
        async with device_ws(live_app, token) as first, device_ws(live_app, token):
            assert await closed_with(first) == CloseCode.REPLACED
            await asyncio.sleep(0.2)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_a_dead_old_connection_does_not_break_the_new_one(
    app: FastAPI, client: httpx.AsyncClient, live_app: str
) -> None:
    """2026-10-13: closing a connection whose device was gone raised, which ended the new
    connection before it was detached, so it became the next dead one: every reconnect
    failed until the token limit (429) stopped the camera."""
    dev = FakeDevice()
    token = await paired_token(client, dev)
    registry: ConnectionRegistry = app.state.connections

    async def gone(code: int) -> None:
        raise WebSocketDisconnect(code=1006)

    async def unused(text: str) -> None:
        pass

    await registry.attach(Connection(dev.device_id, unused, gone))
    async with device_ws(live_app, token) as ws:
        await send(ws, Hello(device_id=dev.device_id, profile=dev.profile, agent_version="1"))
        await online(app, dev.device_id)
        await send(ws, frame_info())
        cmd = await next_command(ws)  # the connection works
        assert cmd.name is CommandName.UPLOAD_FRAME
        connected = registry.get(dev.device_id)
    assert connected is not None

    async def detached() -> bool:
        return registry.get(dev.device_id) is None

    await until(detached)  # and detached when it ends


async def test_remove_closes_with_unpaired(
    app: FastAPI, client: httpx.AsyncClient, live_app: str
) -> None:
    dev = FakeDevice()
    token = await paired_token(client, dev)
    async with device_ws(live_app, token) as ws:
        await send(ws, Hello(device_id=dev.device_id, profile=dev.profile, agent_version="1"))
        await online(app, dev.device_id)
        await client.post(
            f"/cameras/{dev.device_id}/remove", data={"csrf_token": await home_csrf(client)}
        )
        assert await closed_with(ws) == CloseCode.UNPAIRED


async def test_hello_with_other_device_id_is_refused(
    client: httpx.AsyncClient, live_app: str
) -> None:
    dev = FakeDevice()
    token = await paired_token(client, dev)
    async with device_ws(live_app, token) as ws:
        await send(ws, Hello(device_id="b" * 26, profile=dev.profile, agent_version="1"))
        assert await closed_with(ws) == CloseCode.REAUTH


async def test_frame_with_a_path_as_name_is_dropped(
    client: httpx.AsyncClient, live_app: str, engine: AsyncEngine
) -> None:
    """Security review 2026-11-04: a frame name is checked like the upload URL's, before it
    gets a row (retention would turn it into a file path and delete that file)."""
    dev = FakeDevice()
    token = await paired_token(client, dev)
    async with device_ws(live_app, token) as ws:
        await send(ws, Hello(device_id=dev.device_id, profile=dev.profile, agent_version="0.2"))
        await send(ws, frame_info("../../../../keys/x"))
        with pytest.raises(TimeoutError):  # no upload asked for
            await asyncio.wait_for(ws.recv(), 0.5)
    async with engine.connect() as db:
        rows = await db.execute(select(Frame.name).where(Frame.device_id == dev.device_id))
    assert rows.scalars().all() == []


def test_store_paths_stay_in_the_device_folder(tmp_path: Path) -> None:
    store = ImageStore(tmp_path / "images")
    secret = tmp_path / "keys" / "x"
    secret.parent.mkdir()
    secret.write_text("key")
    (tmp_path / "images" / "dev" / "20261006" / "full").mkdir(parents=True)
    with pytest.raises(ValueError, match="outside"):
        store.frame_path("dev", "20261006", "../../../../keys/x", FrameVariant.FULL)
    store.delete_frame("dev", "20261006", "../../../../keys/x", FrameVariant.FULL)
    store.delete_product("dev", "20261006", "../../../../../keys/x", FrameVariant.FULL)
    assert secret.read_text() == "key"
    assert store.frame_path("dev", "20261006", "a.jpg", FrameVariant.FULL).name == "a.jpg"


@pytest.mark.parametrize("replaced", [False, True])
async def test_a_waiting_command_ends_with_its_connection(replaced: bool) -> None:
    """#640: not only after the whole waiting time (up to 660 s for a linear frame)."""
    registry = ConnectionRegistry()
    sent = asyncio.Event()

    async def send_text(text: str) -> None:
        sent.set()

    async def close(code: int) -> None:
        pass

    conn = Connection("cam", send_text, close)
    await registry.attach(conn)
    waiting = asyncio.create_task(registry.fetch_linear("cam", "20261221", "a.jpg", 600))
    await sent.wait()
    if replaced:
        await registry.attach(Connection("cam", send_text, close))
    else:
        await registry.detach(conn)
    with pytest.raises(ConnectionLostError):
        await asyncio.wait_for(waiting, 1)
    assert not conn.replies
    assert not registry.is_requested("cam", "20261221", "a.jpg", FrameVariant.LINEAR)
