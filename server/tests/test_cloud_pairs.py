"""Roadmap N10: camera pairs for the cloud base, their frames, the tries and the admin page."""

from __future__ import annotations

import asyncio
import datetime as dt
import io
from typing import Any

import httpx
import numpy as np
import pytest
from fastapi import FastAPI
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_protocol import CommandName, FrameVariant, Hello, Mode, Status, UploadFrameArgs
from allskyhub_server.devices import cloud_height, cloud_pairs
from allskyhub_server.devices.connections import ConnectionRegistry
from allskyhub_server.devices.images import ImageStore
from allskyhub_server.models import CloudHeight, Device, Frame
from allskyhub_server.settings import Settings
from tests import test_cloud_height as scene
from tests.fake_device import FakeDevice
from tests.helpers import claim, make_account
from tests.ws_helpers import JPEG, device_ws, frame_info, next_command, paired_token, send

# Now: the wishes for frames run on the real clock.
T0 = dt.datetime.now(dt.UTC).replace(microsecond=0)


def _status(cam: cloud_height.Camera, *, trusted: bool = True) -> dict[str, Any]:
    return {
        "time_trusted": trusted,
        "settings": {
            "latitude": cam.lat,
            "longitude": cam.lon,
            "elevation_m": cam.height_km * 1000,
        },
        "orientation": {
            "north_deg": cam.north_deg,
            "mirrored": cam.mirrored,
            "solved_at": "2026-12-01T20:00:00Z",
            "stars": 300,
            "rms_deg": 0.2,
            "lens": cam.lens.model_dump(),
        },
    }


async def _camera(
    app: FastAPI,
    cam: cloud_height.Camera,
    *,
    network: bool = True,
    owner: httpx.AsyncClient | None = None,
) -> str:
    """A paired camera at ``cam``'s place with its plate solve; a new owner unless given."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        client = owner or c
        if owner is None:
            await make_account(client)
        dev = FakeDevice()
        reg = await dev.register(client)
        assert reg.pairing_code
        await claim(client, reg.pairing_code, f"Kamera {cam.lon}")
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        device = await db.get(Device, dev.device_id)
        assert device
        device.network = network
        device.last_status = _status(cam)
        await db.commit()
    return dev.device_id


def test_wishes_count_down_and_expire(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = ConnectionRegistry()
    now = dt.datetime.now(dt.UTC)
    registry.wish_frames("d", 2, now + dt.timedelta(minutes=5))
    assert registry.take_wish("d")
    assert registry.take_wish("d")
    assert not registry.take_wish("d")
    registry.wish_frames("d", 2, now - dt.timedelta(seconds=1))
    assert not registry.take_wish("d")
    assert not registry.take_wish("other")


async def test_pairs_need_consent_distance_and_a_trusted_clock(app: FastAPI) -> None:
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    a = await _camera(app, scene.A)
    b = await _camera(app, scene.B)
    # 60 km away: too far for a common cloud.
    far = await _camera(app, cloud_height.Camera(50.04, 11.23, 0.3, scene.LENS, 0.0, True))
    async with maker() as db:
        found = await cloud_pairs.pairs(db, [a, b, far])
        assert [(p.a.id, p.b.id) for p in found] == [tuple(sorted((a, b)))]
        assert 7 < found[0].distance_km < 9
        # Not connected: no pair.
        assert await cloud_pairs.pairs(db, [a, far]) == []
        # One owner left the network: other owners' cameras do not pair.
        device = await db.get(Device, b)
        assert device
        device.network = False
        await db.commit()
        assert await cloud_pairs.pairs(db, [a, b]) == []
        device.network = True
        device.last_status = _status(scene.B, trusted=False)
        await db.commit()
        assert await cloud_pairs.pairs(db, [a, b]) == []


async def test_one_owners_cameras_pair_without_the_network(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await make_account(client)
    a = await _camera(app, scene.A, network=False, owner=client)
    b = await _camera(app, scene.B, network=False, owner=client)
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        assert len(await cloud_pairs.pairs(db, [a, b])) == 1


def _jpeg(shot: cloud_height.Shot) -> bytes:
    out = io.BytesIO()
    Image.fromarray(np.minimum(np.maximum(shot.image, 0), 255).astype(np.uint8)).save(
        out, "JPEG", quality=92
    )
    return out.getvalue()


async def _frame(
    app: FastAPI, device_id: str, name: str, at: dt.datetime, shot: cloud_height.Shot | None
) -> None:
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    store: ImageStore = app.state.images
    if shot is not None:
        store.save_frame(device_id, "20261202", name, FrameVariant.FULL, _jpeg(shot))
    async with maker() as db:
        db.add(Frame(device_id=device_id, night_id="20261202", name=name, captured_at=at,
                     mode="day", exposure_us=1000, gain=0.0, mean=0.4, sun_elevation=12.0,
                     has_full=shot is not None))  # fmt: skip
        await db.commit()


async def test_a_round_asks_for_frames_and_measures_them(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cloud_height, "STEP", 40)
    a = await _camera(app, scene.A)
    b = await _camera(app, scene.B)
    registry: ConnectionRegistry = app.state.connections
    monkeypatch.setattr(registry, "online_ids", lambda: [a, b])
    rounds = cloud_pairs.CloudPairs(app.state.sessionmaker, app.state.images, registry)

    assert await rounds.round_once(T0) == 0
    # Both cameras' next two frames come in full.
    for device_id in (a, b):
        assert registry.take_wish(device_id)
        assert registry.take_wish(device_id)
        assert not registry.take_wish(device_id)
    # Not twice while the first try is open.
    assert await rounds.round_once(T0 + dt.timedelta(minutes=1)) == 0

    frame = cloud_height.Frame(scene.A, scene.B)
    clouds = scene._clouds(7)  # pyright: ignore[reportPrivateUsage]
    wind = (0.01, 0.004)

    def shot(key: str, t: float) -> cloud_height.Shot:
        return scene._render(frame, key, 2.4, t, wind, clouds)  # pyright: ignore[reportPrivateUsage]

    # The plane's x runs from A to B: "a" is the camera at scene.A, whichever id is smaller.
    await _frame(app, a, "a1.jpg", T0 + dt.timedelta(seconds=20), shot("a", 0.0))
    await _frame(app, a, "a2.jpg", T0 + dt.timedelta(seconds=50), shot("a", 30.0))
    await _frame(app, b, "b1.jpg", T0 + dt.timedelta(seconds=32), shot("b", 12.0))
    # A frame without its full picture is not used.
    await _frame(app, b, "b0.jpg", T0 + dt.timedelta(seconds=21), None)

    assert await rounds.round_once(T0 + cloud_pairs.ANALYSE_AFTER) == 1
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        row = (await db.scalars(select(CloudHeight))).one()
    assert row.status == "ok"
    assert (row.device_a, row.device_b) == (a, b)
    assert row.height_km == pytest.approx(2.4, rel=0.02)
    assert row.result["frames"] == {"a": ["a1.jpg", "a2.jpg"], "b": ["b1.jpg"]}
    assert row.result["gap_s"] == 12.0
    assert row.result["layers"][0]["patches"] >= cloud_height.MIN_PATCHES

    # The admin's page; others get a 404 as for every admin page.
    settings: Settings = app.state.settings
    email = await make_account(client)
    assert (await client.get("/admin/wolken")).status_code == 404
    monkeypatch.setattr(settings, "admin_emails", email)
    page = await client.get("/admin/wolken")
    assert page.status_code == 200
    assert "Wolkenhöhe aus Kamerapaaren" in page.text
    assert "Kamera 10.39" in page.text
    assert "2,4" in page.text
    english = await client.get("/admin/wolken", params={"lang": "en"})
    assert "Cloud height from camera pairs" in english.text


async def test_missing_frames_are_kept_as_a_try(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = await _camera(app, scene.A)
    b = await _camera(app, scene.B)
    registry: ConnectionRegistry = app.state.connections
    monkeypatch.setattr(registry, "online_ids", lambda: [a, b])
    rounds = cloud_pairs.CloudPairs(app.state.sessionmaker, app.state.images, registry)
    await rounds.round_once(T0)
    assert await rounds.round_once(T0 + cloud_pairs.ANALYSE_AFTER) == 1
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        row = (await db.scalars(select(CloudHeight))).one()
        assert row.status == "frames_missing"
        assert row.height_km is None
        # Kept for 60 days.
        await cloud_pairs.purge(db, T0 + dt.timedelta(days=59))
        await db.commit()
        assert (await db.scalars(select(CloudHeight))).all()
        await cloud_pairs.purge(db, T0 + dt.timedelta(days=61))
        await db.commit()
        assert not (await db.scalars(select(CloudHeight))).all()


def test_the_frames_closest_in_time_are_chosen() -> None:
    def f(device: str, second: int) -> Frame:
        return Frame(device_id=device, night_id="20261202", name=f"{device}{second}.jpg",
                     captured_at=T0 + dt.timedelta(seconds=second), sun_elevation=10.0)  # fmt: skip

    choice = cloud_pairs.choose({"x": [f("x", 0), f("x", 60)], "y": [f("y", 50), f("y", 110)]})
    assert choice is not None
    assert (choice.a, choice.a1.name, choice.b1.name) == ("x", "x60.jpg", "y50.jpg")
    assert choice.a2 is not None
    assert choice.a2.name == "x0.jpg"
    # One frame each: only when taken together.
    assert cloud_pairs.choose({"x": [f("x", 0)], "y": [f("y", 30)]}) is None
    together = cloud_pairs.choose({"x": [f("x", 0)], "y": [f("y", 1)]})
    assert together is not None
    assert together.a2 is None
    assert cloud_pairs.choose({"x": [], "y": [f("y", 1)]}) is None


async def test_a_wished_frame_is_fetched_in_full(
    app: FastAPI, client: httpx.AsyncClient, live_app: str
) -> None:
    dev = FakeDevice()
    token = await paired_token(client, dev)
    registry: ConnectionRegistry = app.state.connections
    async with device_ws(live_app, token) as ws:
        await send(ws, Hello(device_id=dev.device_id, profile=dev.profile, agent_version="0.2"))
        await send(ws, Status(mode=Mode.DAY, exposure_us=1000, gain=0, mean=0.4, uptime_s=60,
                              time_trusted=True))  # fmt: skip
        await send(ws, frame_info())
        for _ in range(2):
            await next_command(ws)
        async with httpx.AsyncClient(base_url=f"http://{live_app}") as dc:
            url = "/device/v1/frames/20261006/image-20261006213000.jpg"
            auth = {"Authorization": f"Bearer {token}"}
            assert (await dc.put(url, content=JPEG, headers=auth)).status_code == 204
        # The latest image is fresh, but the cloud pair wants the next frame.
        registry.wish_frames(dev.device_id, 1, dt.datetime.now(dt.UTC) + dt.timedelta(minutes=5))
        await send(ws, frame_info("image-20261006213100.jpg"))
        cmd = await next_command(ws)
        assert cmd.name is CommandName.UPLOAD_FRAME
        assert UploadFrameArgs.model_validate(cmd.args).variant is FrameVariant.FULL
        await next_command(ws)  # its thumbnail
        async with httpx.AsyncClient(base_url=f"http://{live_app}") as dc:
            url = "/device/v1/frames/20261006/image-20261006213100.jpg"
            auth = {"Authorization": f"Bearer {token}"}
            assert (await dc.put(url, content=JPEG, headers=auth)).status_code == 204
            thumb = await dc.put(url + "?variant=thumb", content=JPEG, headers=auth)
            assert thumb.status_code == 204
        # Only that one.
        await send(ws, frame_info("image-20261006213200.jpg"))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(ws.recv(), 0.5)
