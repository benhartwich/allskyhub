"""Notification rules of one's own (roadmap N12): push/rules.py, push/webhook.py, the page."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import uuid
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_server.devices.tonight import ForecastCache, Hour
from allskyhub_server.logconfig import OutgoingFilter
from allskyhub_server.mail.send import MemoryMailer
from allskyhub_server.models import Device, NotifyRule, SkySample, User
from allskyhub_server.push import rules, webhook
from allskyhub_server.push.fcm import Message
from allskyhub_server.push.notify import Notifier
from allskyhub_server.push.rules import Sample, Spec
from allskyhub_server.push.webhook import Webhooks, check
from tests.fake_device import FakeDevice
from tests.helpers import PASSWORD, csrf_from
from tests.ws_helpers import paired_token

LAT, LON = 50.04, 10.39
ZONE = ZoneInfo("Europe/Vienna")
# 9 November 2026: new moon. Dusk about 17:25 UTC, dawn about 04:20.
EVENING = dt.datetime(2026, 11, 9, 15, 20, tzinfo=dt.UTC)
MIDNIGHT = dt.datetime(2026, 11, 9, 23, 0, tzinfo=dt.UTC)


def _hours(clear: set[int]) -> list[tuple[dt.datetime, float | None]]:
    start = dt.datetime(2026, 11, 9, 17, tzinfo=dt.UTC)
    return [(start + dt.timedelta(hours=i), 5.0 if i in clear else 90.0) for i in range(12)]


def test_a_rule_needs_a_condition_and_a_known_object() -> None:
    with pytest.raises(ValidationError):
        Spec(when="evening", clear=False)
    with pytest.raises(ValidationError):
        Spec(when="evening", object="M999")
    with pytest.raises(ValidationError):  # measured darkness alone is nothing for a forecast
        Spec(when="evening", clear=False, sqm=21)
    assert Spec(when="now", clear=False, sqm=21).sqm == 21


def test_sentences() -> None:
    spec = Spec(when="evening", hours=2, no_moon=True, object="M42", altitude=30)
    assert rules.sentence(spec, en=False) == (
        "Sag mir abends Bescheid, wenn es mindestens 2 Stunden am Stück klar wird, "
        "kein heller Mond stört und M42 Orionnebel über 30° steht."
    )
    assert rules.sentence(Spec(when="now"), en=False) == "Melde dich sofort, wenn es klar ist."
    assert rules.sentence(Spec(when="now", sqm=21.3), en=True) == (
        "Tell me at once when it is clear and the sky is darker than 21.3 mag."
    )
    assert "one" not in rules.sentence(Spec(when="evening", hours=1), en=True)


def test_evening_window_wants_the_hours_in_a_row() -> None:
    spec = Spec(when="evening", hours=3)
    assert rules.evening_window(spec, _hours({0, 1, 3, 4}), LAT, LON) is None
    window = rules.evening_window(spec, _hours({0, 1, 3, 4, 5}), LAT, LON)
    assert window is not None
    assert [t.hour for t in window] == [20, 23]
    unknown: list[tuple[dt.datetime, float | None]] = [(h, None) for h, _ in _hours(set())]
    assert rules.evening_window(spec, unknown, LAT, LON) is None


def test_evening_window_ends_when_the_object_is_too_low() -> None:
    clear = _hours(set(range(12)))
    window = rules.evening_window(
        Spec(when="evening", hours=1, object="M42", altitude=30), clear, LAT, LON
    )
    assert window is not None
    for t in (window[0], window[1] - dt.timedelta(hours=1)):
        assert rules.altitude("M42", t + dt.timedelta(minutes=30), LAT, LON) >= 30
    assert window[0].day == 10  # Orion is that high only after midnight in November
    never = Spec(when="evening", hours=1, object="M42", altitude=60)  # not at 50 degrees north
    assert rules.evening_window(never, clear, LAT, LON) is None


def test_bright_moon() -> None:
    start = dt.datetime(2026, 11, 24, 18, tzinfo=dt.UTC)  # full moon, up all night
    night: list[tuple[dt.datetime, float | None]] = [
        (start + dt.timedelta(hours=i), 0.0) for i in range(8)
    ]
    assert rules.evening_window(Spec(when="evening"), night, LAT, LON) is not None
    assert rules.evening_window(Spec(when="evening", no_moon=True), night, LAT, LON) is None


def _samples(now: dt.datetime, clouds: float = 0.1, sqm: float | None = 21.2) -> list[Sample]:
    return [Sample(now - dt.timedelta(minutes=m), clouds, sqm) for m in range(20, -1, -2)]


def test_fits_now_needs_fresh_steady_measurements_in_the_dark() -> None:
    spec = Spec(when="now", sqm=21.0)
    good = _samples(MIDNIGHT)
    assert rules.fits_now(spec, good, MIDNIGHT, LAT, LON)
    assert not rules.fits_now(spec, good[-3:], MIDNIGHT, LAT, LON)  # only four minutes
    assert not rules.fits_now(spec, good, MIDNIGHT + dt.timedelta(minutes=12), LAT, LON)
    assert not rules.fits_now(spec, _samples(MIDNIGHT, sqm=20.5), MIDNIGHT, LAT, LON)
    assert not rules.fits_now(spec, _samples(MIDNIGHT, sqm=None), MIDNIGHT, LAT, LON)
    one_cloud = [*good[:4], Sample(good[4].at, 0.8, 21.2), *good[5:]]
    assert not rules.fits_now(spec, one_cloud, MIDNIGHT, LAT, LON)
    noon = dt.datetime(2026, 11, 9, 11, tzinfo=dt.UTC)
    assert not rules.fits_now(Spec(when="now"), _samples(noon), noon, LAT, LON)


def test_history_of_past_nights() -> None:
    def night(day: int, clouds: float) -> list[Sample]:
        start = dt.datetime(2026, 11, day, 18, tzinfo=dt.UTC)
        return [Sample(start + dt.timedelta(minutes=5 * i), clouds, 21.5) for i in range(100)]

    samples = {"20261108": night(8, 0.05), "20261107": night(7, 0.9)}
    today = dt.date(2026, 11, 9)
    past = rules.history(Spec(when="evening"), samples, today, LAT, LON, ZONE)
    assert len(past) == rules.NIGHTS
    assert [(n.day, n.state) for n in past[-3:]] == [
        ("06.11.", "unknown"), ("07.11.", "cloudy"), ("08.11.", "fits"),
    ]  # fmt: skip
    high = Spec(when="now", object="M42", altitude=60)
    assert rules.history(high, samples, today, LAT, LON, ZONE)[-1].state == "clear"
    dark = Spec(when="now", sqm=21.0)
    assert rules.history(dark, samples, today, LAT, LON, ZONE)[-1].state == "fits"


# --- the user's own address ---------------------------------------------------------------


async def _public(host: str, port: int) -> list[str]:
    return {"inside.example": ["10.0.0.5"], "mixed.example": ["93.184.216.34", "127.0.0.1"]}.get(
        host, ["93.184.216.34"]
    )


@pytest.mark.parametrize(
    ("url", "problem"),
    [
        ("http://ntfy.example/x", "bad_url"),
        ("https://user:pw@ntfy.example/x", "bad_url"),
        ("https://ntfy.example:8443/x", "bad_url"),
        ("https://ntfy.example:80/x", "bad_url"),
        ("ftp://ntfy.example/x", "bad_url"),
        ("https://a..example/x", "bad_url"),
        (f"https://{'a' * 64}.example/x", "bad_url"),
        ("https://-a.example/x", "bad_url"),
        ("https://ntfy.example/a\x01b", "bad_url"),
        ("https://inside.example/x", "not_public"),
        ("https://mixed.example/x", "not_public"),
        ("https://127.0.0.1/x", "not_public"),
        ("https://[::ffff:10.0.0.1]/x", "not_public"),
        ("https://169.254.169.254/latest", "not_public"),
    ],
)
async def test_webhooks_reach_only_the_public_internet(url: str, problem: str) -> None:
    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError("asked")

    hooks = Webhooks(resolve=_public, transport=httpx.MockTransport(never))
    assert await hooks.send(url, "json", Message("t", "b", {}), "https://hub") == problem


async def test_webhooks_do_not_reach_the_hub_itself() -> None:
    hooks = Webhooks(own=frozenset({"93.184.216.34"}), resolve=_public)
    assert await hooks.send("https://hub.example/", "json", Message("t", "b", {}), "") == (
        "not_public"
    )


async def test_webhook_formats_and_answers() -> None:
    asked: list[httpx.Request] = []
    status = 200

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(status, headers={"location": "https://127.0.0.1/"})

    hooks = Webhooks(resolve=_public, transport=httpx.MockTransport(answer))
    message = Message("Größe", "klar", {})
    url = check(" https://ntfy.example/himmel?x=1 ")
    assert await hooks.send(url, "text", message, "https://hub/c") is None
    assert asked[0].content.decode() == "Größe\nklar\nhttps://hub/c"
    assert str(asked[0].url) == "https://93.184.216.34/himmel?x=1"  # the checked address
    assert asked[0].headers["host"] == "ntfy.example"
    assert asked[0].extensions["sni_hostname"] == "ntfy.example"
    assert await hooks.send(url, "json", message, "https://hub/c") is None
    assert json.loads(asked[1].content) == {
        "title": "Größe", "message": "klar", "url": "https://hub/c",
    }  # fmt: skip
    status = 302
    assert await hooks.send(url, "json", message, "") == "refused"  # not followed
    assert len(asked) == 3


async def test_webhook_to_a_name_with_umlauts() -> None:
    asked: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200)

    hooks = Webhooks(resolve=_public, transport=httpx.MockTransport(answer))
    assert await hooks.send("https://müller.example/ä", "text", Message("t", "b", {}), "") is None
    assert asked[0].headers["host"] == "xn--mller-kva.example"
    assert asked[0].extensions["sni_hostname"] == "xn--mller-kva.example"


async def test_webhook_that_never_finishes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server may answer each step in time and still never end; so may a name lookup."""
    monkeypatch.setattr(webhook, "TOTAL_S", 0.05)

    async def slow_answer(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200)

    async def slow_lookup(host: str, port: int) -> list[str]:
        await asyncio.sleep(5)
        return ["93.184.216.34"]

    message = Message("t", "b", {})
    hooks = Webhooks(resolve=_public, transport=httpx.MockTransport(slow_answer))
    assert await hooks.send("https://ntfy.example/x", "json", message, "") == "timeout"
    assert await Webhooks(resolve=slow_lookup).send(
        "https://ntfy.example/", "json", message, ""
    ) == ("timeout")


async def test_webhook_never_raises() -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("surprise")

    hooks = Webhooks(resolve=_public, transport=httpx.MockTransport(broken))
    assert await hooks.send("https://ntfy.example/x", "json", Message("t", "b", {}), "") == (
        "unreachable"
    )


async def test_webhook_secrets_stay_out_of_the_log(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    outgoing = logging.getLogger("httpx")
    outgoing.addFilter(kept := OutgoingFilter())
    try:
        hooks = Webhooks(
            resolve=_public, transport=httpx.MockTransport(lambda _: httpx.Response(200))
        )
        url = "https://ntfy.example/SECRET?auth=SECRET"
        assert await hooks.send(url, "json", Message("t", "b", {}), "") is None
    finally:
        outgoing.removeFilter(kept)
    assert "HTTP Request: POST" in caplog.text
    assert "SECRET" not in caplog.text


# --- sending ------------------------------------------------------------------------------


class _Sender:
    def __init__(self) -> None:
        self.sent: list[Message] = []

    async def send(self, tokens: list[str], message: Message) -> list[str]:
        self.sent.append(message)
        return []


async def _camera(app: FastAPI, client: httpx.AsyncClient) -> str:
    dev = FakeDevice()
    await paired_token(client, dev)
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        await db.execute(
            update(Device)
            .where(Device.id == dev.device_id)
            .values(
                last_status={"settings": {"latitude": LAT, "longitude": LON,
                                          "timezone": "Europe/Vienna"}}
            )
        )  # fmt: skip
        await db.commit()
    return dev.device_id


async def _rule(app: FastAPI, device_id: str, spec: Spec, **values: Any) -> uuid.UUID:
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        device = await db.get(Device, device_id)
        assert device
        rule = NotifyRule(
            user_id=device.owner_id, device_id=device_id, name="Orion", spec=spec.model_dump(),
            **values,
        )  # fmt: skip
        db.add(rule)
        await db.commit()
        return rule.id


def _notifier(app: FastAPI, clouds: int | None) -> tuple[Notifier, _Sender]:
    async def forecast(lat: float, lon: float) -> list[Hour] | None:
        start = dt.datetime(2026, 11, 9, 12, tzinfo=dt.UTC)
        if clouds is None:
            return None
        return [Hour(start + dt.timedelta(hours=i), clouds, 0, 0, 0, None) for i in range(30)]

    sender = _Sender()
    notifier = Notifier(app.state.sessionmaker, sender)
    notifier.base_url = "https://hub.example.org"
    notifier.forecast = ForecastCache(forecast)
    return notifier, sender


async def test_evening_rule_speaks_once(app: FastAPI, client: httpx.AsyncClient) -> None:
    device_id = await _camera(app, client)
    await _rule(app, device_id, Spec(when="evening", hours=2, object="M42", altitude=30),
                by_mail=True)  # fmt: skip
    await _rule(app, device_id, Spec(when="evening"), enabled=False)
    notifier, sender = _notifier(app, clouds=5)
    mailer = MemoryMailer()
    notifier.mailer = mailer
    await notifier.check_rules(EVENING - dt.timedelta(hours=2))  # too early
    assert sender.sent == []
    await notifier.check_rules(EVENING)
    await notifier.check_rules(EVENING + dt.timedelta(minutes=5))
    [message] = sender.sent
    assert message.title.startswith("Orion: ")
    assert " bis " in message.title
    assert "Vorhersage für Garten" in message.body
    assert "M42 Orionnebel bis 3" in message.body
    assert message.data["path"] == f"/cameras/{device_id}"
    assert [m.subject for m in mailer.sent] == [f"allskyhub: {message.title}"]


async def test_evening_rule_waits_for_a_forecast(app: FastAPI, client: httpx.AsyncClient) -> None:
    device_id = await _camera(app, client)
    rule_id = await _rule(app, device_id, Spec(when="evening"))
    notifier, sender = _notifier(app, clouds=None)
    await notifier.check_rules(EVENING)
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        rule = await db.get(NotifyRule, rule_id)
        assert rule
        assert rule.last_night is None  # still open
    notifier, sender = _notifier(app, clouds=90)
    await notifier.check_rules(EVENING)
    assert sender.sent == []
    async with maker() as db:
        rule = await db.get(NotifyRule, rule_id)
        assert rule
        assert rule.last_night == "20261109"  # decided: cloudy


async def test_rule_at_once_from_measurements(app: FastAPI, client: httpx.AsyncClient) -> None:
    device_id = await _camera(app, client)
    seen: list[bytes] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.content)
        return httpx.Response(500)

    rule_id = await _rule(app, device_id, Spec(when="now", sqm=21.0),
                          webhook="https://ntfy.example/x", webhook_format="text")  # fmt: skip
    broken = await _rule(app, device_id, Spec(when="now"))
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:  # a rule that cannot be read must not stop the others
        await db.execute(
            update(NotifyRule).where(NotifyRule.id == broken).values(spec={"when": "never"})
        )
        await db.commit()
    notifier, sender = _notifier(app, clouds=90)
    notifier.webhooks = Webhooks(resolve=_public, transport=httpx.MockTransport(answer))
    await notifier.check_rules(MIDNIGHT)
    assert sender.sent == []  # nothing measured
    async with maker() as db:
        for s in _samples(MIDNIGHT):
            db.add(SkySample(device_id=device_id, night_id="20261109", at=s.at,
                             cloud_cover=s.clouds, sqm_mag=s.sqm))  # fmt: skip
        await db.commit()
    await notifier.check_rules(MIDNIGHT)
    await notifier.check_rules(MIDNIGHT + dt.timedelta(minutes=5))
    [message] = sender.sent
    assert message.title == "Orion: jetzt"
    assert message.body == "Gemessen von Garten · 10 % Wolken · 21,2 mag"
    assert len(seen) == 1
    async with maker() as db:
        rule = await db.get(NotifyRule, rule_id)
        assert rule
        assert rule.webhook_problem == "refused"  # shown on the page


async def test_no_message_about_a_camera_not_shared_any_more(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    device_id = await _camera(app, client)
    await _rule(app, device_id, Spec(when="evening"))
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        await db.execute(update(Device).where(Device.id == device_id).values(owner_id=None))
        await db.commit()
    notifier, sender = _notifier(app, clouds=5)
    await notifier.check_rules(EVENING)
    assert sender.sent == []


# --- the page -----------------------------------------------------------------------------

FORM = {
    "when": "evening", "clear": "true", "hours": "3", "with_object": "true", "object": "M31",
    "altitude": "40", "name": "Andromeda", "by_mail": "true",
}  # fmt: skip


async def test_page_create_change_switch_delete(app: FastAPI, client: httpx.AsyncClient) -> None:
    device_id = await _camera(app, client)
    page = (await client.get("/account/regeln?vorlage=foto")).text
    assert "Fotonacht" in page
    assert 'href="/account/regeln"' in (await client.get("/account")).text
    csrf = csrf_from(page)
    form = {**FORM, "device": device_id, "csrf_token": csrf}
    r = await client.post("/account/regeln", data=form, follow_redirects=True)
    assert "Gespeichert." in r.text
    assert "3 Stunden am Stück klar wird und M31 Andromedagalaxie über 40° steht" in r.text
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        rule = (await db.scalars(select(NotifyRule))).one()
        assert (rule.by_push, rule.by_mail, rule.webhook) == (False, True, None)
        rule.last_night = "20261109"
        await db.commit()
    rule_id = str(rule.id)
    form |= {"regel": rule_id, "webhook": "https://ntfy.example/x", "webhook_format": "json"}
    assert (await client.post("/account/regeln", data=form)).status_code == 303
    page = (await client.get(f"/account/regeln?regel={rule_id}")).text
    assert "https://ntfy.example/x" in page
    async with maker() as db:
        rule = (await db.scalars(select(NotifyRule))).one()  # changed, not added
        assert rule.last_night is None
    only = {"csrf_token": csrf}
    await client.post(f"/account/regeln/{rule_id}/schalter", data=only)
    async with maker() as db:
        assert not (await db.scalars(select(NotifyRule))).one().enabled
    await client.post(f"/account/regeln/{rule_id}/loeschen", data=only)
    async with maker() as db:
        assert (await db.scalars(select(NotifyRule))).all() == []
    assert (await client.get(f"/account/regeln?regel={rule_id}")).status_code == 404


async def test_page_refuses_what_makes_no_rule(app: FastAPI, client: httpx.AsyncClient) -> None:
    device_id = await _camera(app, client)
    csrf = csrf_from((await client.get("/account/regeln")).text)
    good = {**FORM, "device": device_id, "csrf_token": csrf}
    for change, said in (
        ({"clear": "", "with_object": ""}, "mindestens eine Bedingung"),
        ({"name": "  "}, "einen Namen"),
        ({"by_mail": ""}, "wie du es erfahren willst"),
        ({"webhook": "http://ntfy.example/x"}, "https://"),
    ):
        data = {k: v for k, v in {**good, **change}.items() if v}
        r = await client.post("/account/regeln", data=data)
        assert (r.status_code, said in r.text) == (400, True), change
    assert (await client.post("/account/regeln", data={**good, "hours": "99"})).status_code == 400
    assert (await client.post("/account/regeln", data={**good, "device": "x"})).status_code == 404
    no_token = {k: v for k, v in good.items() if k != "csrf_token"}
    assert (await client.post("/account/regeln", data=no_token)).status_code == 403
    for _ in range(rules.MAX_RULES):
        assert (await client.post("/account/regeln", data=good)).status_code == 303
    assert (await client.post("/account/regeln", data=good)).status_code == 400


async def test_preview_and_test_message(app: FastAPI, client: httpx.AsyncClient) -> None:
    device_id = await _camera(app, client)
    csrf = csrf_from((await client.get("/account/regeln")).text)
    form = {**FORM, "device": device_id, "csrf_token": csrf}
    preview = await client.post("/account/regeln/vorschau", data=form)
    assert "Sag mir abends Bescheid" in preview.text
    assert "rule-nights" not in preview.text  # nothing measured yet
    night = dt.datetime.now(ZONE).date() - dt.timedelta(days=2)
    start = dt.datetime.combine(night, dt.time(23), ZONE)
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        for i in range(30):
            db.add(SkySample(device_id=device_id, night_id=f"{night:%Y%m%d}",
                             at=start + dt.timedelta(minutes=5 * i), cloud_cover=0.9))  # fmt: skip
        await db.commit()
    preview = await client.post("/account/regeln/vorschau", data=form)
    assert "0 der letzten 30 Nächte" in preview.text
    empty = {"csrf_token": csrf, "device": device_id, "when": "now"}
    preview = await client.post("/account/regeln/vorschau", data=empty)
    assert "mindestens eine Bedingung" in preview.text

    rule_id = await _rule(app, device_id, Spec(when="now"), by_mail=True)
    mailer: MemoryMailer = app.state.mailer
    before = len(mailer.sent)
    r = await client.post(f"/account/regeln/{rule_id}/test", data={"csrf_token": csrf})
    assert r.status_code == 303
    assert mailer.sent[before].subject == "allskyhub: Test: Orion"


async def test_rules_of_others_stay_hidden(
    app: FastAPI, client: httpx.AsyncClient, new_client: httpx.AsyncClient
) -> None:
    device_id = await _camera(app, client)
    rule_id = await _rule(app, device_id, Spec(when="now"))
    assert (await new_client.get("/account/regeln")).status_code in (303, 401)
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        other = User(email="other@example.org", password_hash="x")  # noqa: S106
        db.add(other)
        await db.flush()
        await db.execute(
            update(NotifyRule).where(NotifyRule.id == rule_id).values(user_id=other.id)
        )
        await db.commit()
    csrf = csrf_from((await client.get("/account/regeln")).text)
    assert (await client.get(f"/account/regeln?regel={rule_id}")).status_code == 404
    for action in ("schalter", "loeschen", "test"):
        r = await client.post(f"/account/regeln/{rule_id}/{action}", data={"csrf_token": csrf})
        assert r.status_code == 404


async def test_rules_can_be_deleted_without_their_camera(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """Privacy policy: kept "until you delete the rule", so the list must stay reachable."""
    device_id = await _camera(app, client)
    rule_id = await _rule(app, device_id, Spec(when="now"), webhook="https://ntfy.example/x")
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        await db.execute(update(Device).where(Device.id == device_id).values(owner_id=None))
        await db.commit()
    page = (await client.get("/account/regeln")).text
    assert "Regeln gehören zu einer Kamera" in page
    assert "Kamera nicht mehr geteilt" in page
    assert f"/account/regeln/{rule_id}/loeschen" in page
    assert 'id="rule-form"' not in page
    assert (await client.get(f"/account/regeln?regel={rule_id}")).status_code == 200
    data = {"csrf_token": csrf_from(page)}
    assert (await client.post(f"/account/regeln/{rule_id}/loeschen", data=data)).status_code == 303
    assert "Kamera nicht mehr geteilt" not in (await client.get("/account/regeln")).text


async def test_page_in_english(app: FastAPI, client: httpx.AsyncClient) -> None:
    await _camera(app, client)
    page = (await client.get("/account/regeln", params={"lang": "en"})).text
    assert "Rules of your own" in page
    assert "Orion Nebula" in page
    for german in ("Eigene Regeln", "Klarer Himmel", "Speichern", "Objekt", "Merkur"):
        assert german not in page


# --- the app ------------------------------------------------------------------------------

API = "/api/v1/account/rules"


async def test_rules_in_the_app(app: FastAPI, client: httpx.AsyncClient) -> None:
    device_id = await _camera(app, client)
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        email = await db.scalar(select(User.email))
    r = await client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    auth = {"Authorization": f"Bearer {r.json()['access_token']}"}
    found = (await client.get(API, headers=auth)).json()
    assert found["rules"] == []
    assert found["cameras"] == [{"id": device_id, "name": "Garten"}]
    assert {"key": "M42", "label": "M42 Orionnebel"} in found["objects"]
    assert found["presets"][0]["spec"]["object"] == "M42"
    assert (found["max_rules"], found["mail_available"]) == (rules.MAX_RULES, True)

    body: dict[str, Any] = {
        "name": " Orion  heute ", "camera": device_id, "by_push": False, "by_mail": True,
        "spec": {"when": "evening", "clear": True, "hours": 3, "object": "M42"},
    }  # fmt: skip
    r = await client.post(API, json=body, headers=auth)
    assert r.status_code == 201
    rule = r.json()
    assert rule["name"] == "Orion heute"
    assert "3 Stunden am Stück" in rule["sentence"]
    english = await client.get(API, headers={**auth, "Accept-Language": "en"})
    assert "Orion Nebula is above 30" in english.json()["rules"][0]["sentence"]

    url = f"{API}/{rule['id']}"
    changed = {**body, "spec": {"when": "now", "clear": True}}
    assert (await client.put(url, json=changed, headers=auth)).json()["spec"]["when"] == "now"
    r = await client.put(f"{url}/enabled", json={"enabled": False}, headers=auth)
    assert r.json()["enabled"] is False
    assert (await client.post(f"{url}/test", headers=auth)).json()["problem"] is None
    preview = {"camera": device_id, "spec": body["spec"]}
    r = await client.post(f"{API}/preview", json=preview, headers=auth)
    assert r.json()["nights"] == []

    for wrong, status, said in (
        ({"spec": {"when": "now"}}, 400, "mindestens eine Bedingung"),
        ({"spec": {"when": "now", "object": "M999"}}, 422, "object"),
        ({"spec": {"when": "now", "clear": True, "hours": 99}}, 400, ""),
        ({"name": " "}, 400, "einen Namen"),
        ({"webhook": "http://x.example/"}, 400, "https://"),
        ({"camera": "nope"}, 404, ""),
    ):
        r = await client.post(API, json={**body, **wrong}, headers=auth)
        assert r.status_code == status, wrong
        assert said in r.text
    assert (await client.delete(url, headers=auth)).status_code == 204
    assert (await client.put(url, json=body, headers=auth)).status_code == 404
    assert (await client.get(API)).status_code == 401
