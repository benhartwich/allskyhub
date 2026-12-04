"""SPEC §7.13 (roadmap R1): the rain sensor on the hub: the camera page and the notice."""

from __future__ import annotations

import asyncio
import datetime as dt

import httpx
from fastapi import FastAPI
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_protocol import Mode, RainStatus, Status
from allskyhub_server.devices import health
from allskyhub_server.mail.send import MemoryMailer
from allskyhub_server.models import Device, User
from allskyhub_server.push.notify import Notifier
from tests.fake_device import FakeDevice
from tests.ws_helpers import device_ws, paired_token, send

NOW = dt.datetime(2026, 10, 10, 21, 0, tzinfo=dt.UTC)


def _status(wet: bool, error: str | None = None) -> Status:
    return Status(mode=Mode.NIGHT, exposure_us=1, gain=1, mean=0.1, uptime_s=1,
                  time_trusted=True,
                  rain=RainStatus(at=NOW, wet=wet, since=NOW, error=error))  # fmt: skip


async def test_rain_notice_once_and_the_live_page(
    app: FastAPI, client: httpx.AsyncClient, live_app: str
) -> None:
    dev = FakeDevice()
    token = await paired_token(client, dev)
    mailer = MemoryMailer()
    notifier = Notifier(app.state.sessionmaker, None)
    notifier.mailer = mailer
    notifier.base_url = "https://hub.example.org"
    app.state.notifier = notifier
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        device = await db.get(Device, dev.device_id)
        assert device
        await db.execute(
            update(User)
            .where(User.id == device.owner_id)
            .values(notify_rain=True, notify_by_mail=True)
        )
        await db.commit()
    async with device_ws(live_app, token) as ws:
        await send(ws, _status(False))
        await send(ws, _status(True))
        for _ in range(100):
            if mailer.sent:
                break
            await asyncio.sleep(0.05)
        await send(ws, _status(False))
        await send(ws, _status(True))  # wet again within 6 hours: no second notice
        await asyncio.sleep(0.3)
    assert len(mailer.sent) == 1
    assert "Regen auf der Kuppel" in mailer.sent[0].subject
    page = await client.get(f"/cameras/{dev.device_id}")
    assert "Regensensor" in page.text
    assert "Regen auf der Kuppel" in page.text


async def test_account_switch_and_sensor_error(client: httpx.AsyncClient) -> None:
    from tests.helpers import home_csrf, make_account

    await make_account(client)
    r = await client.post(
        "/account/notifications",
        data={"notify_rain": "true", "csrf_token": await home_csrf(client)},
    )
    assert r.status_code == 200
    assert 'name="notify_rain" value="true" checked' in r.text
    device = Device(
        id="R" * 26, name="Dach", last_status=_status(False, "not_found").model_dump(mode="json")
    )
    keys = [p.key for p in health.check(device, True, NOW)]
    assert "rain" in keys
