"""Aurora events against the Kp index (SPEC §7.14)."""

from __future__ import annotations

import asyncio
import datetime as dt
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from allskyhub_protocol import Event, EventKind, event_id
from allskyhub_server.devices import aurora_check, events, labels
from allskyhub_server.devices.space_weather import KpCache, KpForecast, parse
from allskyhub_server.models import Device, EventRecord
from tests.fake_device import FakeDevice
from tests.test_events import expect_request
from tests.ws_helpers import device_ws, paired_token, send

START = dt.datetime(2026, 12, 29, 21, 6, tzinfo=dt.UTC)
END = START + dt.timedelta(minutes=40)
PLACE = (50.04, 10.39)
NIGHT = "20261229"
FALSE_ONE = "aurora-20261229T210600Z"


def kp(*values: float, start: dt.datetime | None = None) -> KpForecast:
    """Kp values every three hours, the third of them at the event."""
    first = start or dt.datetime(2026, 12, 29, 15, tzinfo=dt.UTC)
    return KpForecast(
        values[-1], [], [(first + i * aurora_check.STEP, v) for i, v in enumerate(values)]
    )


def test_noaas_list_is_kept_with_its_times() -> None:
    rows = [
        {"time_tag": "2026-12-29T18:00:00", "kp": 3.0, "observed": "observed"},
        {"time_tag": "2026-12-29T21:00:00", "kp": 4.0, "observed": "estimated"},
    ]
    assert parse(rows, dt.date(2026, 12, 30)).values == [
        (dt.datetime(2026, 12, 29, 18, tzinfo=dt.UTC), 3.0),
        (dt.datetime(2026, 12, 29, 21, tzinfo=dt.UTC), 4.0),
    ]


def test_geomagnetic_latitude() -> None:
    assert aurora_check.geomagnetic_latitude(80.8, -72.8) == pytest.approx(90)
    # The same latitude is about ten degrees closer to the oval in North America.
    europe = aurora_check.geomagnetic_latitude(*PLACE)
    america = aurora_check.geomagnetic_latitude(50.04, -90)
    assert 48 < europe < 52
    assert america > europe + 8
    assert aurora_check.geomagnetic_latitude(-45, 170) < -45


@pytest.mark.parametrize(
    ("values", "place", "expected"),
    [
        ((3.0, 3.0, 4.0, 4.33), PLACE, False),  # the night it was reported in
        ((3.0, 3.0, 6.0, 4.0), PLACE, True),
        ((3.0, 6.0, 4.0, 4.0), PLACE, True),  # three hours before
        ((3.0, 3.0, 4.0, 6.0), PLACE, True),  # and after
        ((7.0, 3.0, 4.0, 4.0), PLACE, False),  # but no earlier
        ((1.0, 1.0, 1.0, 1.0), (69.6, 19.0), True),  # under the oval always
        ((3.0, 3.0), PLACE, None),  # not covered
        ((), PLACE, None),
    ],
)
def test_possible(
    values: tuple[float, ...], place: tuple[float, float], expected: bool | None
) -> None:
    forecast = kp(*values) if values else KpForecast(None, [])
    assert aurora_check.possible(forecast, place, START, END) is expected


async def _camera(app: FastAPI, client: httpx.AsyncClient) -> str:
    dev = FakeDevice()
    await paired_token(client, dev)
    async with app.state.sessionmaker() as db:
        device = await db.get(Device, dev.device_id)
        assert device is not None
        device.last_status = {"settings": {"latitude": PLACE[0], "longitude": PLACE[1]}}
        await db.commit()
    return dev.device_id


def _row(device_id: str, name: str, **more: Any) -> EventRecord:
    values: dict[str, Any] = {
        "device_id": device_id, "event_id": name, "night_id": NIGHT, "kind": "aurora",
        "start": START, "end": END, "confidence": 0.7, "has_image": False,
        "data": dict[str, Any](), **more,
    }  # fmt: skip
    return EventRecord(**values)


async def test_the_round_labels_and_takes_back(app: FastAPI, client: httpx.AsyncClient) -> None:
    device_id = await _camera(app, client)
    now = END + dt.timedelta(hours=8)
    async with app.state.sessionmaker() as db:
        db.add_all(
            [
                _row(device_id, FALSE_ONE),
                _row(device_id, "aurora-mine", label="confirmed", labelled_at=END),
                _row(device_id, "aurora-undone", labelled_at=END),  # the owner took it off
                _row(device_id, "aurora-imported", data={"imported": True}),
                _row(device_id, "meteor-1", kind="meteor"),
                _row(device_id, "aurora-old", start=START - dt.timedelta(days=20)),
            ]
        )
        await db.commit()

    async def state() -> dict[str, tuple[str | None, bool]]:
        async with app.state.sessionmaker() as db:
            rows = await db.scalars(select(EventRecord).where(EventRecord.device_id == device_id))
            return {e.event_id: (e.label, events.dismissed(e)) for e in rows}

    async with app.state.sessionmaker() as db:
        assert await aurora_check.check(db, kp(3.0, 3.0, 4.0, 4.33), now) == {
            (device_id, FALSE_ONE): "labelled"
        }
    assert await state() == {
        FALSE_ONE: ("false_positive", True),
        "aurora-mine": ("confirmed", False),
        "aurora-undone": (None, False),
        "aurora-imported": (None, False),
        "meteor-1": (None, False),
        "aurora-old": (None, False),
    }
    async with app.state.sessionmaker() as db:
        assert await aurora_check.check(db, kp(3.0, 3.0, 4.0, 4.33), now) == {}  # once
        assert await aurora_check.check(db, kp(3.0, 3.0), now) == {}  # unknown: stays
        event = await db.scalar(select(EventRecord).where(EventRecord.event_id == FALSE_ONE))
        assert event is not None
        label = labels.stored(event)
        assert label is not None
        assert (label.auto, label.detail) == (True, aurora_check.DETAIL)
    # NOAA's estimate rose to a storm.
    async with app.state.sessionmaker() as db:
        assert await aurora_check.check(db, kp(3.0, 3.0, 7.0, 7.0), now) == {
            (device_id, FALSE_ONE): "lifted"
        }
    assert (await state())[FALSE_ONE] == (None, False)


async def test_a_lifted_label_is_told_as_news(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NOAA's estimate lags behind a storm: the push must come once it has caught up."""
    device_id = await _camera(app, client)
    async with app.state.sessionmaker() as db:
        db.add(_row(device_id, FALSE_ONE))
        await db.commit()
    told: list[tuple[str, str]] = []

    async def tell(device: str, name: str) -> None:
        told.append((device, name))

    answers = [kp(3.0, 3.0, 4.0, 4.33), kp(3.0, 3.0, 7.0, 7.0), kp(3.0, 3.0, 7.0, 7.0)]
    rounds = 0

    async def get(self: KpCache) -> KpForecast:
        nonlocal rounds
        if rounds == len(answers):
            raise asyncio.CancelledError
        rounds += 1
        return answers[rounds - 1]

    monkeypatch.setattr(KpCache, "get", get)
    monkeypatch.setattr(aurora_check, "EVERY", dt.timedelta(0))
    monkeypatch.setattr(aurora_check, "LOOK_BACK", dt.timedelta(days=36500))
    with pytest.raises(asyncio.CancelledError):
        await aurora_check.run_forever(
            app.state.sessionmaker, app.state.kp, app.state.connections, tell
        )
    assert told == [(device_id, FALSE_ONE)]  # not while labelled, and only once


async def test_the_notifier_tells_of_a_lifted_event(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    said: list[str] = []

    async def event(device_id: str, name: str) -> None:
        said.append(f"push {name}")

    async def seen(device_id: str, name: str) -> None:
        said.append(f"around {name}")

    monkeypatch.setattr(app.state.notifier, "event", event)
    monkeypatch.setattr(app.state.notifier, "aurora_seen", seen)
    await app.state.notifier.lifted("d", "e")
    assert said == ["push e", "around e"]


async def test_an_event_is_judged_before_anyone_hears_of_it(
    app: FastAPI, client: httpx.AsyncClient, live_app: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    dev = FakeDevice()
    token = await paired_token(client, dev)
    async with app.state.sessionmaker() as db:
        device = await db.get(Device, dev.device_id)
        assert device is not None
        device.last_status = {"settings": {"latitude": PLACE[0], "longitude": PLACE[1]}}
        await db.commit()

    async def quiet(self: KpCache) -> KpForecast:
        return kp(3.0, 3.0, 4.0, 4.33)

    monkeypatch.setattr(KpCache, "get", quiet)
    seen: list[bool] = []

    async def heard(device_id: str, name: str) -> None:
        async with app.state.sessionmaker() as db:
            event = await db.scalar(select(EventRecord).where(EventRecord.event_id == name))
            assert event is not None
            seen.append(events.dismissed(event))

    monkeypatch.setattr(app.state.notifier, "event", heard)
    async with device_ws(live_app, token) as ws:
        await send(
            ws,
            Event(
                id=event_id(EventKind.AURORA, START), night_id=NIGHT, kind=EventKind.AURORA,
                start=START, end=END, confidence=0.7, has_image=True,
                data={"peak_index": 9.0, "ongoing": True, "image_rev": 1},
            ),
        )  # fmt: skip
        await expect_request(ws)
        for _ in range(100):  # told in a task of its own
            if seen:
                break
            await asyncio.sleep(0.02)
    assert seen == [True]
