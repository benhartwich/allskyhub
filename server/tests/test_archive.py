"""Frame archive: request cadence, gallery API, unpairing and retention (SPEC §6.5)."""

from __future__ import annotations

import asyncio
import datetime as dt

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from websockets.asyncio.client import ClientConnection

from allskyhub_protocol import FrameVariant, UploadFrameArgs
from allskyhub_server import maintenance
from allskyhub_server.devices.images import ImageStore
from allskyhub_server.models import Device, Frame
from allskyhub_server.settings import Settings
from tests.fake_device import FakeDevice
from tests.helpers import home_csrf, owner_email
from tests.ws_helpers import (
    JPEG,
    TS,
    device_ws,
    frame_handled,
    frame_info,
    next_command,
    paired_token,
    send,
)


async def _app_auth(client: httpx.AsyncClient, email: str) -> dict[str, str]:
    from tests.helpers import PASSWORD

    r = await client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def _upload_requested(
    host: str, token: str, ws: ClientConnection, count: int
) -> list[UploadFrameArgs]:
    done: list[UploadFrameArgs] = []
    async with httpx.AsyncClient(base_url=f"http://{host}") as dc:
        for _ in range(count):
            args = UploadFrameArgs.model_validate((await next_command(ws)).args)
            r = await dc.put(
                f"/device/v1/frames/{args.night_id}/{args.name}",
                params={"variant": args.variant.value},
                content=JPEG,
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 204
            done.append(args)
    return done


async def test_gallery_lists_archived_frames_and_thumbs_come_more_often(
    app: FastAPI, client: httpx.AsyncClient, live_app: str
) -> None:
    dev = FakeDevice()
    token = await paired_token(client, dev)
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with device_ws(live_app, token) as ws:
        await send(ws, frame_info("image-1.jpg"))
        first = await _upload_requested(live_app, token, ws, 2)
        assert {a.variant for a in first} == {FrameVariant.FULL, FrameVariant.THUMB}

        # A minute later: only a thumbnail is due, the full image not yet.
        async with maker() as db:
            await db.execute(
                update(Device)
                .where(Device.id == dev.device_id)
                .values(latest_thumb_at=dt.datetime.now(dt.UTC) - dt.timedelta(seconds=61))
            )
            await db.commit()
        await send(ws, frame_info("image-2.jpg"))
        second = await _upload_requested(live_app, token, ws, 1)
        assert second[0].variant == FrameVariant.THUMB
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(ws.recv(), 0.3)

    # The app's gallery: one night, two frames, the first with its full image.
    auth = await _app_auth(client, (await owner_email(app, dev.device_id)))
    base = f"/api/v1/cameras/{dev.device_id}"
    nights = (await client.get(f"{base}/nights", headers=auth)).json()
    assert [(n["night_id"], n["frames"]) for n in nights] == [("20261006", 2)]
    frames = (await client.get(f"{base}/nights/20261006/frames", headers=auth)).json()
    assert [(f["name"], f["has_full"]) for f in frames] == [
        ("image-1.jpg", True),
        ("image-2.jpg", False),
    ]
    img = await client.get(f"{base}/frames/20261006/image-2.jpg/thumb.jpg", headers=auth)
    assert img.content == JPEG
    missing = await client.get(f"{base}/frames/20261006/image-2.jpg/full.jpg", headers=auth)
    assert missing.status_code == 404
    bad = await client.get(f"{base}/frames/2026/..%2Fx/thumb.jpg", headers=auth)
    assert bad.status_code in (400, 404)

    # Removing the camera deletes the archive at once.
    store: ImageStore = app.state.images
    assert store.frame_path(dev.device_id, "20261006", "image-1.jpg", FrameVariant.FULL).exists()
    await client.post(
        f"/cameras/{dev.device_id}/remove", data={"csrf_token": await home_csrf(client)}
    )
    assert not (store.root / dev.device_id).exists()
    async with maker() as db:
        from sqlalchemy import func, select

        assert await db.scalar(select(func.count()).select_from(Frame)) == 0


async def test_an_enlarged_frame_is_fetched_and_stays_out_of_the_latest(
    app: FastAPI, client: httpx.AsyncClient, live_app: str
) -> None:
    """Benjamin, 2026-11-24: an enlarged night frame was the 640 px preview. The hub now
    asks the camera for the full frame (202 meanwhile); an older frame fetched that way
    does not become the camera's latest image."""
    dev = FakeDevice()
    token = await paired_token(client, dev)
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    store: ImageStore = app.state.images
    auth = await _app_auth(client, (await owner_email(app, dev.device_id)))
    base = f"/api/v1/cameras/{dev.device_id}"
    async with device_ws(live_app, token) as ws:
        await send(ws, frame_info("image-1.jpg"))
        await _upload_requested(live_app, token, ws, 2)
        async with maker() as db:
            await db.execute(
                update(Device)
                .where(Device.id == dev.device_id)
                .values(
                    latest_thumb_at=dt.datetime.now(dt.UTC) - dt.timedelta(hours=1),
                    latest_image_at=dt.datetime.now(dt.UTC) - dt.timedelta(hours=1),
                )
            )
            await db.commit()
        later = frame_info("image-2.jpg")
        await send(ws, later.model_copy(update={"captured_at": TS + dt.timedelta(hours=1)}))
        await _upload_requested(live_app, token, ws, 2)
        newest = store.frame_path(dev.device_id, "20261006", "image-2.jpg", FrameVariant.FULL)
        latest = store.path(dev.device_id, FrameVariant.FULL)
        assert latest.samefile(newest)
        # image-1's full frame is gone from the hub (retention), the camera still has it.
        store.frame_path(dev.device_id, "20261006", "image-1.jpg", FrameVariant.FULL).unlink()
        async with maker() as db:
            await db.execute(
                update(Frame).where(Frame.name == "image-1.jpg").values(has_full=False)
            )
            image_at = await db.scalar(
                select(Device.latest_image_at).where(Device.id == dev.device_id)
            )
            await db.commit()

        url = f"{base}/frames/20261006/image-1.jpg/full.jpg"
        asked = await client.get(url, headers=auth)
        assert (asked.status_code, asked.json()) == (202, {"status": "requested"})
        again = await client.get(url, headers=auth)
        assert again.status_code == 202  # asked once, still on its way
        fetched = await _upload_requested(live_app, token, ws, 1)
        assert (fetched[0].name, fetched[0].variant) == ("image-1.jpg", FrameVariant.FULL)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(ws.recv(), 0.3)

    got = await client.get(url, headers=auth)
    assert (got.status_code, got.content) == (200, JPEG)
    assert latest.samefile(newest)
    async with maker() as db:
        assert (
            await db.scalar(select(Device.latest_image_at).where(Device.id == dev.device_id))
            == image_at
        )
    # Offline: nothing to ask, and an unknown frame is never asked for.
    unknown = await client.get(f"{base}/frames/20261006/nope.jpg/full.jpg", headers=auth)
    assert unknown.status_code == 404


async def test_retention_drops_full_images_first_then_frames(
    app: FastAPI, settings: Settings, client: httpx.AsyncClient, live_app: str
) -> None:
    dev = FakeDevice()
    token = await paired_token(client, dev)
    async with device_ws(live_app, token) as ws:
        await send(ws, frame_info("old.jpg"))
        await _upload_requested(live_app, token, ws, 2)
    store: ImageStore = app.state.images
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    full = store.frame_path(dev.device_id, "20261006", "old.jpg", FrameVariant.FULL)
    thumb = store.frame_path(dev.device_id, "20261006", "old.jpg", FrameVariant.THUMB)

    now = dt.datetime.now(dt.UTC)
    async with maker() as db:
        await maintenance.purge(db, store, settings, now=now + dt.timedelta(days=8))
    assert not full.exists()
    assert thumb.exists()
    async with maker() as db:
        await maintenance.purge(db, store, settings, now=now + dt.timedelta(days=31))
    assert not thumb.exists()
    assert not (store.root / dev.device_id / "20261006").exists()
    # The latest image (a hard link) survives the archive clean-up.
    assert store.path(dev.device_id, FrameVariant.THUMB).exists()


async def test_bad_frames_stay_out_of_the_archive(
    app: FastAPI, client: httpx.AsyncClient, live_app: str
) -> None:
    """SPEC §4.9: a bad frame is fetched only for the live view, never as a thumbnail."""
    dev = FakeDevice()
    token = await paired_token(client, dev)
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    bright = frame_info("image-bright.jpg").model_copy(update={"bad": "bright", "mean": 0.95})
    async with device_ws(live_app, token) as ws:
        await send(ws, bright)  # full and thumbnail would both be due
        await frame_handled(app, dev.device_id, "image-bright.jpg")
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(ws.recv(), 0.3)
        # Someone watches live: the full image comes, still no thumbnail.
        app.state.connections.touch_live(dev.device_id)
        await send(ws, frame_info("image-dark.jpg").model_copy(update={"bad": "dark"}))
        [live] = await _upload_requested(live_app, token, ws, 1)
        assert (live.name, live.variant) == ("image-dark.jpg", FrameVariant.FULL)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(ws.recv(), 0.3)
    async with maker() as db:
        from sqlalchemy import select

        rows = (await db.execute(select(Frame.name, Frame.has_full, Frame.has_thumb))).all()
    assert rows == [("image-dark.jpg", True, False)]  # a row, so retention removes it
    auth = await _app_auth(client, (await owner_email(app, dev.device_id)))
    nights = (await client.get(f"/api/v1/cameras/{dev.device_id}/nights", headers=auth)).json()
    assert nights == []


async def test_plus_keeps_the_archive_longer(
    app: FastAPI, settings: Settings, client: httpx.AsyncClient, live_app: str
) -> None:
    """Roadmap N7: with Plus 90 days of full images and a year of thumbnails, and a grace
    period after Plus ends before the normal retention applies again."""
    dev = FakeDevice()
    token = await paired_token(client, dev)
    async with device_ws(live_app, token) as ws:
        await send(ws, frame_info("old.jpg"))
        await _upload_requested(live_app, token, ws, 2)
    store: ImageStore = app.state.images
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    full = store.frame_path(dev.device_id, "20261006", "old.jpg", FrameVariant.FULL)
    thumb = store.frame_path(dev.device_id, "20261006", "old.jpg", FrameVariant.THUMB)
    now = dt.datetime.now(dt.UTC)

    async def purge(days: int, plus_until: dt.datetime | None) -> None:
        async with maker() as db:
            await db.execute(
                update(Device).where(Device.id == dev.device_id).values(plus_until=plus_until)
            )
            await maintenance.purge(db, store, settings, now=now + dt.timedelta(days=days))

    # Plus ran out 20 days ago: still within the grace period.
    await purge(40, now + dt.timedelta(days=20))
    assert full.exists()
    assert thumb.exists()
    # Paid for a year: 90 days of full images.
    year = now + dt.timedelta(days=400)
    await purge(89, year)
    assert full.exists()
    await purge(91, year)
    assert not full.exists()
    assert thumb.exists()
    # Plus ended long ago: the normal 30 days apply again.
    await purge(91, now)
    assert not thumb.exists()


async def test_a_gift_never_ends(
    app: FastAPI, settings: Settings, client: httpx.AsyncClient, live_app: str
) -> None:
    dev = FakeDevice()
    token = await paired_token(client, dev)
    async with device_ws(live_app, token) as ws:
        await send(ws, frame_info("old.jpg"))
        await _upload_requested(live_app, token, ws, 2)
    store: ImageStore = app.state.images
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    thumb = store.frame_path(dev.device_id, "20261006", "old.jpg", FrameVariant.THUMB)
    async with maker() as db:
        await db.execute(update(Device).where(Device.id == dev.device_id).values(plus_gift=True))
        await maintenance.purge(
            db, store, settings, now=dt.datetime.now(dt.UTC) + dt.timedelta(days=300)
        )
    assert thumb.exists()


async def test_a_gift_for_a_term_ends(
    app: FastAPI, settings: Settings, client: httpx.AsyncClient, live_app: str
) -> None:
    """2026-11-25: Plus for a year; afterwards (and its grace) the short archive again."""
    dev = FakeDevice()
    token = await paired_token(client, dev)
    async with device_ws(live_app, token) as ws:
        await send(ws, frame_info("old.jpg"))
        await _upload_requested(live_app, token, ws, 2)
    store: ImageStore = app.state.images
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    thumb = store.frame_path(dev.device_id, "20261006", "old.jpg", FrameVariant.THUMB)
    now = dt.datetime.now(dt.UTC)
    async with maker() as db:
        await db.execute(
            update(Device)
            .where(Device.id == dev.device_id)
            .values(plus_gift=True, plus_gift_until=now + dt.timedelta(days=365))
        )
        await maintenance.purge(db, store, settings, now=now + dt.timedelta(days=300))
    assert thumb.exists()  # within the year
    async with maker() as db:
        await maintenance.purge(db, store, settings, now=now + dt.timedelta(days=500))
    assert not thumb.exists()  # the year and its grace are over


async def test_a_moon_hdr_frame_is_marked(
    app: FastAPI, client: httpx.AsyncClient, live_app: str
) -> None:
    """SPEC §4.4 `hdr`, §4.13: a fused frame is kept as such and labelled in the app list
    and the web viewer's caption."""
    from allskyhub_protocol import HdrInfo

    dev = FakeDevice()
    token = await paired_token(client, dev)
    hdr = HdrInfo(short_exposures_us=[1000, 10000, 100000, 500000], short_gain=0, region_px=9200)
    async with device_ws(live_app, token) as ws:
        await send(ws, frame_info("moon.jpg").model_copy(update={"hdr": hdr}))
        await _upload_requested(live_app, token, ws, 2)
    auth = await _app_auth(client, (await owner_email(app, dev.device_id)))
    frames = (
        await client.get(f"/api/v1/cameras/{dev.device_id}/nights/20261006/frames", headers=auth)
    ).json()
    assert [(f["name"], f["hdr"]) for f in frames] == [("moon.jpg", True)]
    page = (await client.get(f"/cameras/{dev.device_id}/nights/20261006")).text
    assert "Uhr · Mond-HDR" in page
