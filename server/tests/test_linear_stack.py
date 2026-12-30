"""The deep stack from linear frames, built on the hub (SPEC §5.2, §4.15 "Who stacks")."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
from pathlib import Path

import cv2
import httpx
import numpy as np
import numpy.typing as npt
import pytest
from fastapi import FastAPI
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_protocol import FrameVariant
from allskyhub_server import maintenance
from allskyhub_server.devices import linear_stack
from allskyhub_server.devices.images import ImageStore
from allskyhub_server.devices.linear_stack import GIVE_UP, KEEP_AFTER, LinearStacker, night_end
from allskyhub_server.devices.station_solve import to_orientation
from allskyhub_server.devices.tonight import zone_for
from allskyhub_server.models import Device, Frame, LinearNight, Product, SkySample
from allskyhub_server.settings import Settings
from allskyhub_solve.solve import STARS_MAG4, Solution, alt_az, sidereal_deg
from tests.fake_device import FakeDevice
from tests.helpers import PASSWORD, owner_email
from tests.ws_helpers import paired_token

W = H = 400  # the stored frame; the linear frame is half of it
HW = HH = 200
SOL = Solution(cx=200.0, cy=200.0, a1=190.0, a3=0.0, rot=20.0, flip=-1.0, tilt_east=0.0,
               tilt_north=0.0, stars=30, rms_px=1.0, rms_deg=0.1, width=W, height=H)  # fmt: skip
LAT, LON = 50.04, 10.39  # the allowed made-up place
START = dt.datetime(2026, 10, 10, 21, 0, tzinfo=dt.UTC)  # new moon, dark
NIGHT = "20261010"
END = night_end(NIGHT, zone_for("Europe/Berlin"), (LAT, LON))


def _png(at: dt.datetime) -> bytes:
    """A linear frame: a black level, the catalogue stars, noise (as packages/stack's tests)."""
    rows = json.loads(STARS_MAG4.read_text())["stars"]
    ra = np.array([r[0] for r in rows])
    dec = np.array([r[1] for r in rows])
    alt, az = alt_az(ra, dec, sidereal_deg(at + dt.timedelta(seconds=15), LON), LAT)
    up = alt > 5
    x, y = SOL.project(alt[up], az[up])
    rng = np.random.default_rng(int(at.timestamp()))
    img = 3000.0 + rng.normal(0.0, 60.0, (HH, HW, 3))
    for xs, ys in zip(x.tolist(), y.tolist(), strict=True):
        cx, cy = round(xs / 2), round(ys / 2)
        if 1 <= cx < HW - 1 and 1 <= cy < HH - 1:
            img[cy, cx] += 20000.0
    yy, xx = np.mgrid[:HH, :HW]
    img[np.hypot(xx - HW / 2, yy - HH / 2) > 0.98 * HW / 2] = 3000.0
    raw: npt.NDArray[np.uint16] = np.minimum(np.maximum(img, 0), 65535).astype(np.uint16)
    ok, data = cv2.imencode(".png", cv2.cvtColor(raw, cv2.COLOR_RGB2BGR))
    assert ok
    return data.tobytes()


async def _night(app: FastAPI, device_id: str, count: int, *, missing: int = 0) -> None:
    """A camera at the place with its plate solve and ``count`` linear frames of one night
    on the hub, ``missing`` more still on the camera."""
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    store: ImageStore = app.state.images
    async with maker() as db:
        await db.execute(
            update(Device)
            .where(Device.id == device_id)
            .values(
                stack_linear=True,
                last_status={
                    "settings": {"latitude": LAT, "longitude": LON, "timezone": "Europe/Berlin"},
                    "orientation": to_orientation(SOL, START),
                },
            )
        )
        for i in range(count + missing):
            at = START + dt.timedelta(minutes=6 * i)
            name = f"image-{at:%Y%m%d%H%M%S}.jpg"
            here = i < count
            if here:
                path = store.linear_path(device_id, NIGHT, name)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(_png(at))
            db.add(
                Frame(
                    device_id=device_id, night_id=NIGHT, name=name, captured_at=at, mode="night",
                    exposure_us=30_000_000, gain=200.0, mean=0.1, sun_elevation=-30.0,
                    linear=True, has_linear=here, wb={"red": 2.0, "blue": 0.5},
                )
            )  # fmt: skip
            db.add(SkySample(device_id=device_id, night_id=NIGHT, at=at, cloud_cover=0.0))
        await db.commit()


async def _decision(app: FastAPI, device_id: str) -> LinearNight | None:
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        return await db.get(LinearNight, (device_id, NIGHT))


async def test_the_hub_builds_the_stack_and_lists_it(
    app: FastAPI, client: httpx.AsyncClient, settings: Settings
) -> None:
    dev = FakeDevice()
    await paired_token(client, dev)
    await _night(app, dev.device_id, 24, missing=1)
    store: ImageStore = app.state.images
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    stacker = LinearStacker(maker, store)

    # During the night nothing is built; after it the hub waits for the frame the camera
    # still has, but no longer than two days.
    assert await stacker.run_once(END - dt.timedelta(hours=1)) == 0
    assert await stacker.run_once(END + dt.timedelta(hours=1)) == 0
    assert await _decision(app, dev.device_id) is None
    built_at = END + GIVE_UP + dt.timedelta(minutes=1)
    assert await stacker.run_once(built_at) == 1
    assert await stacker.run_once(built_at) == 0  # once

    decision = await _decision(app, dev.device_id)
    assert decision is not None
    assert (decision.state, decision.frames) == ("built", 24)
    jpg = store.product_path(dev.device_id, NIGHT, "deepstack.jpg", FrameVariant.FULL)
    thumb = store.product_path(dev.device_id, NIGHT, "deepstack.jpg", FrameVariant.THUMB)
    tif = store.product_path(dev.device_id, NIGHT, "deepstack-linear.tif", FrameVariant.FULL)
    assert jpg.read_bytes().startswith(b"\xff\xd8")
    assert thumb.read_bytes().startswith(b"\xff\xd8")
    assert tif.read_bytes().startswith(b"II*\x00")
    async with maker() as db:
        products = {
            p.name: p
            for p in await db.scalars(select(Product).where(Product.device_id == dev.device_id))
        }
    assert set(products) == {"deepstack.jpg", "deepstack-linear.tif"}
    shown, kept = products["deepstack.jpg"], products["deepstack-linear.tif"]
    assert (shown.kind, shown.has_full, shown.has_thumb) == ("deepstack", True, True)
    assert (kept.kind, kept.content_type, kept.has_full) == (
        "deepstack_linear", "image/tiff", True,
    )  # fmt: skip
    assert (shown.size, kept.size) == (jpg.stat().st_size, tif.stat().st_size)

    # Listed for the night like products the camera sent; the TIFF is a download.
    page = (await client.get(f"/cameras/{dev.device_id}/nights/{NIGHT}")).text
    assert "Milchstraße (Tiefenstapel)" in page
    assert "Tiefenstapel, ungestreckt (TIFF)" in page
    view = (
        await client.get(f"/cameras/{dev.device_id}/products/{NIGHT}/deepstack-linear.tif")
    ).text
    assert "TIFF herunterladen" in view
    assert '<img class="product-image"' not in view
    file = await client.get(f"/cameras/{dev.device_id}/products/{NIGHT}/deepstack-linear.tif/file")
    assert file.headers["content-type"] == "image/tiff"
    # The app cannot show a TIFF: its list leaves it out.
    login = {"email": await owner_email(app, dev.device_id), "password": PASSWORD}
    r = await client.post("/api/v1/auth/login", json=login)
    auth = {"Authorization": f"Bearer {r.json()['access_token']}"}
    listing = await client.get(
        f"/api/v1/cameras/{dev.device_id}/nights/{NIGHT}/products", headers=auth
    )
    assert [p["name"] for p in listing.json()] == ["deepstack.jpg"]

    # The linear frames stay three days after the stack, then go; the products stay.
    linear = store.linear_path(dev.device_id, NIGHT, f"image-{START:%Y%m%d%H%M%S}.jpg")
    async with maker() as db:
        await maintenance.purge(db, store, settings, built_at + KEEP_AFTER - dt.timedelta(hours=1))
    assert linear.exists()
    async with maker() as db:
        await maintenance.purge(db, store, settings, built_at + KEEP_AFTER + dt.timedelta(hours=1))
    assert not linear.exists()
    assert tif.exists()
    cleared = await _decision(app, dev.device_id)
    assert cleared is not None
    assert cleared.cleared_at is not None
    assert await stacker.run_once(built_at + dt.timedelta(days=4)) == 0


async def test_too_few_frames_give_no_stack(app: FastAPI, client: httpx.AsyncClient) -> None:
    dev = FakeDevice()
    await paired_token(client, dev)
    await _night(app, dev.device_id, 5)
    stacker = LinearStacker(app.state.sessionmaker, app.state.images)
    assert await stacker.run_once(END + dt.timedelta(hours=1)) == 1
    decision = await _decision(app, dev.device_id)
    assert decision is not None
    assert (decision.state, decision.frames) == ("none", 5)
    assert "fewer than 20" in decision.note
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        assert (await db.scalars(select(Product))).first() is None


async def test_nights_stacked_with_the_white_balance_twice_are_stacked_again(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """Migration 0075: agent 0.1.21 sent gains the raw values already carried."""
    path = Path(__file__).parents[1] / "migrations/versions/20261230_0075_linear_white_balance.py"
    spec = importlib.util.spec_from_file_location("migration_0075", path)
    assert spec is not None
    assert spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    async def migrate() -> None:
        async with maker() as db:
            await db.execute(text(migration.AGAIN))
            await db.execute(text(migration.GAINS))
            await db.commit()

    dev = FakeDevice()
    await paired_token(client, dev)
    await _night(app, dev.device_id, 24)
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    stacker = LinearStacker(maker, app.state.images)
    later = END + dt.timedelta(hours=1)
    assert await stacker.run_once(later) == 1
    async with maker() as db:
        first = await db.scalar(select(Frame).where(Frame.device_id == dev.device_id).limit(1))
        assert first is not None
        first.wb = None  # one without gains stays without
        await db.commit()

    await migrate()
    assert await _decision(app, dev.device_id) is None
    async with maker() as db:
        found = list(await db.scalars(select(Frame.wb).where(Frame.device_id == dev.device_id)))
    assert found.count(None) == 1
    assert found.count({"red": 1.0, "blue": 1.0}) == 23
    assert await stacker.run_once(later) == 1
    decision = await _decision(app, dev.device_id)
    assert decision is not None
    assert (decision.state, decision.frames) == ("built", 24)
    # What was stacked with the right gains is left alone.
    await migrate()
    assert await _decision(app, dev.device_id) is not None


async def test_stacks_are_built_again_with_clouds_weighted(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """Migration 0076: only nights whose linear frames are still here."""
    path = Path(__file__).parents[1] / "migrations/versions/20261230_0076_stack_clouds.py"
    spec = importlib.util.spec_from_file_location("migration_0076", path)
    assert spec is not None
    assert spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    dev = FakeDevice()
    await paired_token(client, dev)
    await _night(app, dev.device_id, 24)
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    assert await LinearStacker(maker, app.state.images).run_once(END + dt.timedelta(hours=1)) == 1

    async def migrate() -> None:
        async with maker() as db:
            await db.execute(text(migration.AGAIN))
            await db.commit()

    async with maker() as db:  # the frames are gone: the stack stays as it is
        await db.execute(update(LinearNight).values(cleared_at=END))
        await db.commit()
    await migrate()
    assert await _decision(app, dev.device_id) is not None
    async with maker() as db:
        await db.execute(update(LinearNight).values(cleared_at=None))
        await db.commit()
    await migrate()
    assert await _decision(app, dev.device_id) is None


async def test_a_stack_that_fails_is_given_up(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    dev = FakeDevice()
    await paired_token(client, dev)
    await _night(app, dev.device_id, 24)

    def broken(*_: object) -> None:
        raise RuntimeError("no stack today")

    monkeypatch.setattr(linear_stack, "_build", broken)
    stacker = LinearStacker(app.state.sessionmaker, app.state.images)
    later = END + dt.timedelta(hours=1)
    for _ in range(linear_stack.TRIES - 1):
        assert await stacker.run_once(later) == 0
        assert await _decision(app, dev.device_id) is None
    assert await stacker.run_once(later) == 1
    decision = await _decision(app, dev.device_id)
    assert decision is not None
    assert (decision.state, decision.note) == ("none", "failed 3 times")
    assert await stacker.run_once(later) == 0
