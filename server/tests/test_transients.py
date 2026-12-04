"""Roadmap H7: a new point of light (SPEC §6.4 Transients) confirmed by a second camera."""

from __future__ import annotations

import datetime as dt
import uuid

import httpx
from fastapi import FastAPI
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_server.devices import transients
from allskyhub_server.mail.send import MemoryMailer
from allskyhub_server.models import Device, EventRecord, User
from allskyhub_server.push.notify import Notifier
from tests.fake_device import FakeDevice
from tests.helpers import claim, make_account

NIGHT = "20261010"
NOVA = (305.0, 33.0)


async def _camera(
    app: FastAPI, network: bool, client: httpx.AsyncClient | None = None
) -> tuple[str, httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    c = client or httpx.AsyncClient(transport=transport, base_url="http://testserver")
    await make_account(c)
    dev = FakeDevice()
    reg = await dev.register(c)
    assert reg.pairing_code
    await claim(c, reg.pairing_code, "Kamera")
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        device = await db.get(Device, dev.device_id)
        assert device is not None
        device.network = network
        device.last_status = {"settings": {"latitude": 50.04, "longitude": 10.39}}
        await db.execute(
            update(User)
            .where(User.id == device.owner_id)
            .values(notify_events=True, notify_by_mail=True)
        )
        await db.commit()
    return dev.device_id, c


async def _transient(app: FastAPI, device_id: str, ra: float, dec: float) -> str:
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    start = dt.datetime(2026, 10, 10, 21, 0, tzinfo=dt.UTC)
    event_id = f"transient-{NIGHT}T210000Z"
    async with maker() as db:
        db.add(EventRecord(device_id=device_id, event_id=event_id, night_id=NIGHT,
                           kind="transient", start=start, end=start + dt.timedelta(minutes=30),
                           confidence=0.8, has_image=False,
                           data={"ra_deg": ra, "dec_deg": dec, "mag": 2.1, "frames": 12,
                                 "ongoing": True}))  # fmt: skip
        await db.commit()
    return event_id


async def test_a_second_camera_confirms_it(app: FastAPI, client: httpx.AsyncClient) -> None:
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    a, page = await _camera(app, network=True, client=client)
    b, _ = await _camera(app, network=True)
    private, _ = await _camera(app, network=False)
    told: list[uuid.UUID] = []

    async def notify(found: uuid.UUID) -> None:
        told.append(found)

    ea = await _transient(app, a, *NOVA)
    first = await transients.confirm(maker, a, ea, notify)
    assert first is not None
    assert told == []  # one camera alone: not yet
    # A camera outside the network does not count, even at the same place.
    ep = await _transient(app, private, NOVA[0] + 0.1, NOVA[1])
    assert await transients.confirm(maker, private, ep, notify) != first
    assert told == []
    eb = await _transient(app, b, NOVA[0] + 0.2, NOVA[1] - 0.2)
    assert await transients.confirm(maker, b, eb, notify) == first
    assert told == [first]
    # The camera sends its event again as it grows: no second message.
    assert await transients.confirm(maker, a, ea, notify) == first
    assert told == [first]
    async with maker() as db:
        event = await db.get(EventRecord, (await _id(db, a, ea)))
        assert event is not None
        assert await transients.seen_by(db, event) == 2

    # The owners hear of it, by e-mail as they want it.
    mailer = MemoryMailer()
    notifier = Notifier(maker, None)
    notifier.mailer = mailer
    notifier.base_url = "https://hub.example.org"
    await notifier.transient(first)
    assert len(mailer.sent) == 2
    mail = mailer.sent[0]
    assert "Neuer Lichtpunkt" in mail.subject
    assert "2 Kameras" in mail.body
    assert f"/nights/{NIGHT}" in mail.body

    # The event page says so, without naming the other camera.
    r = await page.get(f"/cameras/{a}/events/{NIGHT}/{ea}")
    assert r.status_code == 200
    assert "bestätigt: 2 Kameras sehen ihn" in r.text


async def _id(db: AsyncSession, device_id: str, event_id: str) -> uuid.UUID:
    from sqlalchemy import select

    found = await db.scalar(
        select(EventRecord.id).where(
            EventRecord.device_id == device_id, EventRecord.event_id == event_id
        )
    )
    assert found is not None
    return found


async def test_two_first_sightings_at_once_make_one(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """allsky's review of #572: both cameras' first transient at the same moment must not
    make two rows that never merge."""
    import asyncio

    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    a, _ = await _camera(app, network=True, client=client)
    b, _ = await _camera(app, network=True)
    ea = await _transient(app, a, *NOVA)
    eb = await _transient(app, b, NOVA[0] + 0.1, NOVA[1])
    told: list[uuid.UUID] = []

    async def notify(found: uuid.UUID) -> None:
        told.append(found)

    found = await asyncio.gather(
        transients.confirm(maker, a, ea, notify), transients.confirm(maker, b, eb, notify)
    )
    assert found[0] == found[1]
    assert len(told) == 1
