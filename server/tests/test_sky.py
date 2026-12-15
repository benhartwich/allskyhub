"""Sky measurements from status.sky (SPEC §6.3): stored per frame, charted per night."""

from __future__ import annotations

import asyncio
import datetime as dt

import httpx
from fastapi import FastAPI
from sqlalchemy import func, select

from allskyhub_protocol import Mode, SkyLog, SkyMetrics, Status
from allskyhub_server import maintenance
from allskyhub_server.devices.sky_chart import charts
from allskyhub_server.models import NightStat, SkySample
from allskyhub_server.settings import Settings
from tests.fake_device import FakeDevice
from tests.helpers import PASSWORD, home_csrf, owner_email
from tests.ws_helpers import device_ws, paired_token, send, until

NIGHT = "20261008"
T0 = dt.datetime(2026, 10, 8, 19, 0, tzinfo=dt.UTC)


def status(
    minute: int,
    clouds: float | None,
    sqm: float | None,
    stars: int | None,
    hfr: float | None = None,
) -> Status:
    return Status(
        mode=Mode.NIGHT, exposure_us=20_000_000, gain=100, mean=0.2, uptime_s=60,
        time_trusted=True,
        sky=SkyMetrics(at=T0 + dt.timedelta(minutes=minute), night_id=NIGHT,
                       cloud_cover=clouds, sqm_mag=sqm, stars=stars, hfr=hfr),
    )  # fmt: skip


async def test_sky_samples_stored_charted_and_purged(
    app: FastAPI, settings: Settings, client: httpx.AsyncClient, live_app: str
) -> None:
    dev = FakeDevice()
    token = await paired_token(client, dev)
    async with device_ws(live_app, token) as ws:
        await send(ws, status(0, None, None, None))  # dusk: nothing to judge
        await send(ws, status(30, 0.9, 18.8, 40))
        await send(ws, status(30, 0.9, 18.8, 40))  # repeated until the next frame
        await send(ws, status(60, 0.05, 20.8, 900, hfr=1.84))

        async def stored() -> bool:
            async with app.state.sessionmaker() as db:
                return await db.scalar(select(func.count()).select_from(SkySample)) == 3

        await until(stored)

    r = await client.post(
        "/api/v1/auth/login",
        json={"email": await owner_email(app, dev.device_id), "password": PASSWORD},
    )
    auth = {"Authorization": f"Bearer {r.json()['access_token']}"}
    api = f"/api/v1/cameras/{dev.device_id}"
    sky = (await client.get(f"{api}/nights/{NIGHT}/sky", headers=auth)).json()
    assert [s["cloud_cover"] for s in sky] == [None, 0.9, 0.05]
    assert [s["hfr"] for s in sky] == [None, None, 1.84]  # draft E
    nights = (await client.get(f"{api}/nights", headers=auth)).json()
    assert nights[0]["sky"] == 3

    page = (await client.get(f"/cameras/{dev.device_id}/nights/{NIGHT}")).text
    assert "Messwerte dieser Nacht" in page
    assert f'data-default="{NIGHT}"' in page
    charts = await client.get(f"/cameras/{dev.device_id}/charts/data", params={"night": NIGHT})
    data = charts.json()
    assert data["sky"]["sqm"][-1] == 20.8
    assert data["sky"]["hfr"][-1] == 1.84
    assert data["hfr_usual"] is None  # no clear nights before this one yet
    assert "Himmelsdaten" in (await client.get(f"/cameras/{dev.device_id}/gallery")).text

    async with app.state.sessionmaker() as db:
        later = dt.datetime.now(dt.UTC) + dt.timedelta(days=31)
        await maintenance.purge(db, app.state.images, settings, now=later)
        assert await db.scalar(select(func.count()).select_from(SkySample)) == 0


async def test_unpairing_removes_sky_samples(
    app: FastAPI, client: httpx.AsyncClient, live_app: str
) -> None:
    dev = FakeDevice()
    token = await paired_token(client, dev)
    async with device_ws(live_app, token) as ws:
        await send(ws, status(10, 0.5, None, 10))
        # Wait until the hub stored it (a fixed sleep raced on a slow CI runner).
        for _ in range(100):
            async with app.state.sessionmaker() as db:
                if await db.scalar(select(func.count()).select_from(SkySample)):
                    break
            await asyncio.sleep(0.05)
        else:
            raise AssertionError("sky sample was not stored")
    await client.post(
        f"/cameras/{dev.device_id}/remove", data={"csrf_token": await home_csrf(client)}
    )
    async with app.state.sessionmaker() as db:
        assert await db.scalar(select(func.count()).select_from(SkySample)) == 0


def test_chart_gaps_and_scales() -> None:
    def sample(minute: int, clouds: float | None) -> SkySample:
        return SkySample(at=T0 + dt.timedelta(minutes=minute), cloud_cover=clouds,
                         sqm_mag=None, stars=None)  # fmt: skip

    result = charts([sample(0, 0.2), sample(10, 0.4), sample(20, None), sample(30, 0.8)])
    assert [c.title for c in result] == ["Bewölkung"]  # no SQM or stars: no empty charts
    svg = str(result[0].svg)
    assert svg.count("<polyline") == 1  # 0-10 min as a line
    assert svg.count("<circle") == 1  # after the gap a single point, not joined
    assert result[0].latest == "80"
    assert charts([]) == []


async def test_data_after_removal_is_dropped(
    app: FastAPI, client: httpx.AsyncClient, live_app: str
) -> None:
    """A status or event the hub reads after the camera was removed must not be stored."""
    from allskyhub_server.models import Device, EventRecord
    from tests.test_events import meteor

    dev = FakeDevice()
    token = await paired_token(client, dev)
    async with device_ws(live_app, token) as ws:
        async with app.state.sessionmaker() as db:  # removed while the socket is still open
            from sqlalchemy import update

            await db.execute(update(Device).where(Device.id == dev.device_id).values(owner_id=None))
            await db.commit()
        await send(ws, status(20, 0.3, None, 5))
        await send(ws, meteor())
        await asyncio.sleep(0.3)
    async with app.state.sessionmaker() as db:
        assert await db.scalar(select(func.count()).select_from(SkySample)) == 0
        assert await db.scalar(select(func.count()).select_from(EventRecord)) == 0


async def test_sky_log_of_a_past_night(
    app: FastAPI, client: httpx.AsyncClient, live_app: str
) -> None:
    """SPEC §6.7 sky_log: a past night's measurements are kept like those of status.sky and
    the night gets its numbers, so statistics and the year in review know it."""
    dev = FakeDevice()
    token = await paired_token(client, dev)
    night = "20260901"
    start = dt.datetime(2026, 9, 1, 20, 0, tzinfo=dt.UTC)
    samples = [
        SkyMetrics(at=start + dt.timedelta(minutes=k), night_id=night, cloud_cover=0.1,
                   sqm_mag=21.0 + 0.001 * k, stars=300)
        for k in range(181)
    ]  # fmt: skip
    strays = [
        # Another night, far from the night's days, and the future: all dropped.
        SkyMetrics(at=start, night_id="20260902", cloud_cover=0.9),
        SkyMetrics(at=start + dt.timedelta(days=9), night_id=night, cloud_cover=0.9),
        SkyMetrics(at=dt.datetime.now(dt.UTC) + dt.timedelta(hours=1), night_id=night),
    ]
    maker = app.state.sessionmaker

    async def stat() -> NightStat | None:
        async with maker() as db:
            return await db.get(NightStat, (dev.device_id, night))

    async def arrived() -> bool:
        found = await stat()
        return found is not None and (found.clear_hours or 0) > 2.9

    async with device_ws(live_app, token) as ws:
        await send(ws, SkyLog(night_id=night, samples=samples[:100] + strays))
        await send(ws, SkyLog(night_id=night, samples=samples[90:]))  # overlap: known ones skipped
        await send(ws, SkyLog(night_id="20269999", samples=samples[:1]))  # no date: ignored
        await until(arrived)
    found = await stat()
    assert found is not None
    assert round(found.clear_hours or 0, 2) == 3.0
    assert found.best_sqm == 21.18
    async with maker() as db:
        rows = await db.scalar(
            select(func.count()).select_from(SkySample).where(SkySample.device_id == dev.device_id)
        )
        other = await db.get(NightStat, (dev.device_id, "20260902"))
    assert rows == 181
    assert other is None


async def test_sky_log_keeps_what_was_counted_from_events(
    app: FastAPI, client: httpx.AsyncClient, live_app: str
) -> None:
    """Review of #602: an old night's events have expired (maintenance), its numbers have
    not. The sky log brings the measurements and must leave meteors, showers, aurora and
    storms as they were counted."""
    dev = FakeDevice()
    token = await paired_token(client, dev)
    night = "20260901"
    maker = app.state.sessionmaker
    async with maker() as db:
        showers = {"Perseiden": 9, "sporadisch": 3}
        db.add(NightStat(device_id=dev.device_id, night_id=night, meteors=12,
                         showers=showers, aurora=1, storms=1))  # fmt: skip
        await db.commit()
    start = dt.datetime(2026, 9, 1, 20, 0, tzinfo=dt.UTC)
    samples = [
        SkyMetrics(at=start + dt.timedelta(minutes=k), night_id=night, cloud_cover=0.1,
                   sqm_mag=21.2)
        for k in range(61)
    ]  # fmt: skip

    async def stat() -> NightStat | None:
        async with maker() as db:
            return await db.get(NightStat, (dev.device_id, night))

    async def measured() -> bool:
        found = await stat()
        return found is not None and found.clear_hours is not None

    async with device_ws(live_app, token) as ws:
        await send(ws, SkyLog(night_id=night, samples=samples))
        await until(measured)
    found = await stat()
    assert found is not None
    assert (round(found.clear_hours or 0, 2), found.best_sqm) == (1.0, 21.2)
    assert (found.meteors, found.aurora, found.storms) == (12, 1, 1)
    assert found.showers == {"Perseiden": 9, "sporadisch": 3}
