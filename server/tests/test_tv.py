"""The view for televisions (roadmap N14; devices/tv.py, web/routes_tv.py)."""

from __future__ import annotations

import datetime as dt

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_protocol import EventVariant, FrameVariant
from allskyhub_server.devices import tv
from allskyhub_server.devices.images import ImageStore
from allskyhub_server.models import Device, EventRecord, NightStat, Product, TvScreen
from allskyhub_server.web import routes_tv
from tests.fake_device import FakeDevice
from tests.helpers import PASSWORD, csrf_from, home_csrf, make_account
from tests.ws_helpers import paired_token

# 50.04/10.39: a December night, the morning after, and the afternoon.
NIGHT = dt.datetime(2026, 12, 26, 22, 0, tzinfo=dt.UTC)
MORNING = dt.datetime(2026, 12, 27, 9, 0, tzinfo=dt.UTC)
AFTERNOON = dt.datetime(2026, 12, 27, 13, 30, tzinfo=dt.UTC)
JPEG = b"\xff\xd8\xff\xe0tv"


def _maker(app: FastAPI) -> async_sessionmaker[AsyncSession]:
    return app.state.sessionmaker


@pytest.fixture(autouse=True)
def _night(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routes_tv, "_now", lambda: NIGHT)


async def _camera(app: FastAPI, client: httpx.AsyncClient) -> str:
    """A camera with a cloudy last night, a clear one before it, and a live image."""
    dev = FakeDevice()
    await paired_token(client, dev)
    store: ImageStore = app.state.images
    async with _maker(app)() as db:
        device = await db.get(Device, dev.device_id)
        assert device
        device.name = "Garten"
        device.last_status = {
            "settings": {"latitude": 50.04, "longitude": 10.39, "timezone": "Europe/Berlin"},
            "sky": {"cloud_cover": 0.05, "sqm_mag": 20.6},
        }
        device.latest_image_at = NIGHT - dt.timedelta(minutes=1)
        for night_id, clear in (("20261225", 0.0), ("20261224", 6.2)):
            db.add(NightStat(device_id=device.id, night_id=night_id, clear_hours=clear,
                             best_sqm=20.0, meteors=4, showers={}))  # fmt: skip
            for kind, name, media in (("timelapse", "timelapse.mp4", "video/mp4"),
                                      ("startrails", "startrails.jpg", "image/jpeg")):  # fmt: skip
                db.add(Product(device_id=device.id, night_id=night_id, name=name, kind=kind,
                               content_type=media, size=5, thumbnail=True,
                               has_full=True))  # fmt: skip
                path = store.product_path(device.id, night_id, name, FrameVariant.FULL)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(JPEG)
        await db.commit()
    live = store.path(dev.device_id, FrameVariant.FULL)
    live.parent.mkdir(parents=True, exist_ok=True)
    live.write_bytes(JPEG)
    return dev.device_id


async def _code(tv_client: httpx.AsyncClient) -> str:
    page = await tv_client.get("/tv")
    assert "allskyhub.org/tv" in page.text
    r = await tv_client.post("/tv/code", headers={"X-CSRF-Token": csrf_from_body(page.text)})
    assert r.status_code == 200
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie
    assert "Path=/tv" in cookie
    return r.json()["code"]


def csrf_from_body(html: str) -> str:
    return html.split('data-csrf="')[1].split('"')[0]


async def _connect(client: httpx.AsyncClient, code: str, **form: str) -> httpx.Response:
    data = {"csrf_token": await home_csrf(client), "code": code, "name": "Wohnzimmer", **form}
    return await client.post("/tv/verbinden", data=data)


async def test_connect_show_and_disconnect(
    app: FastAPI, client: httpx.AsyncClient, new_client: httpx.AsyncClient
) -> None:
    device_id = await _camera(app, client)
    television = new_client
    code = await _code(television)
    assert len(code) == tv.CODE_LENGTH
    assert (await television.get("/tv/stand")).json() == {"state": "waiting"}
    assert (await television.get("/tv/daten")).status_code == 401
    assert (await television.get(f"/tv/{device_id}/bild.jpg")).status_code == 401

    assert "Fernseher verbinden" in (await client.get("/account")).text
    assert (await client.get("/tv")).headers["location"] == "/tv/verbinden"
    wrong = await _connect(client, "AAA AAA")
    assert wrong.status_code == 400
    assert "zeigt gerade kein Fernseher" in wrong.text
    # As people type it: small letters and a gap.
    done = await _connect(client, f" {code[:3].lower()} {code[3:]}", ereignisse="true")
    assert done.status_code == 303
    assert (await television.get("/tv/stand")).json() == {"state": "ready", "lang": "de"}
    assert (await _connect(client, code)).status_code == 400  # once

    page = await television.get("/tv")
    assert 'data-connected="1"' in page.text
    shown = (await television.get("/tv/daten")).json()
    assert (shown["camera"], shown["cameras"], shown["red"]) == ("Garten", 1, False)
    # At night the live image comes again and again.
    assert [s["kind"] for s in shown["scenes"]] == ["live", "tonight", "live", "film", "trails"]
    live, outlook, _, film, _ = shown["scenes"]
    assert (live["title"], live["corner"], live["corner_line"]) == (
        "22:59", "klar", "Himmel 20,6 mag/″²",
    )  # fmt: skip
    assert outlook["line"].startswith("Mond zu 8")
    assert (outlook["corner"], outlook["corner_line"]) == ("Quadrantiden", "Höhepunkt in 9 Tagen")
    # The clear night, not the cloudy one after it.
    assert film["url"].startswith(f"/tv/{device_id}/nacht/20261224/timelapse.mp4?k=")
    assert (film["line"], film["corner"], film["corner_line"]) == (
        "Nacht vom 24.12. auf 25.12.", "6 Stunden klar", "4 Meteore",
    )  # fmt: skip
    for scene in shown["scenes"]:
        if scene["url"]:
            r = await television.get(scene["url"])
            assert (r.status_code, r.content) == (200, JPEG), scene["url"]
    # Read only, and nothing else of the account.
    assert (await television.get(f"/cameras/{device_id}")).status_code in (303, 401)

    listed = await client.get("/tv/verbinden")
    assert "Wohnzimmer" in listed.text
    async with _maker(app)() as db:
        screen = await db.scalar(select(TvScreen))
    assert screen is not None
    csrf = csrf_from(listed.text)
    r = await client.post(
        f"/tv/{screen.id}/aendern",
        data={"csrf_token": csrf, "kamera": device_id, "rotlicht": "true", "sprache": "en"},
    )
    assert r.status_code == 303
    shown = (await television.get("/tv/daten")).json()
    assert (shown["red"], shown["events"], shown["lang"]) == (True, False, "en")
    r = await client.post(f"/tv/{screen.id}/abmelden", data={"csrf_token": csrf})
    assert r.status_code == 303
    assert (await television.get("/tv/daten")).status_code == 401
    assert (await television.get(f"/tv/{device_id}/bild.jpg")).status_code == 401
    assert 'data-connected=""' in (await television.get("/tv")).text


async def test_only_what_its_user_may_see(
    app: FastAPI, client: httpx.AsyncClient, new_client: httpx.AsyncClient
) -> None:
    device_id = await _camera(app, client)
    await make_account(new_client)
    # A stranger cannot choose someone else's camera, and sees none of their own.
    data = {"csrf_token": await home_csrf(new_client), "kamera": device_id, "code": "AAAAAA"}
    assert (await new_client.post("/tv/verbinden", data=data)).status_code == 404
    r = await new_client.post("/tv/hier", data={"csrf_token": await home_csrf(new_client)})
    assert r.headers["location"] == "/tv"
    assert (await new_client.get("/tv/daten")).json() == {"cameras": 0, "scenes": []}
    for path in ("bild.jpg", "nacht/20261224/timelapse.mp4", "ereignis/20261224/x.jpg"):
        assert (await new_client.get(f"/tv/{device_id}/{path}")).status_code == 404
    # Nor change or disconnect another's screen.
    async with _maker(app)() as db:
        screen = await db.scalar(select(TvScreen))
    assert screen is not None
    csrf = {"csrf_token": await home_csrf(client)}
    assert (await client.post(f"/tv/{screen.id}/abmelden", data=csrf)).status_code == 404
    assert (await client.post(f"/tv/{screen.id}/aendern", data=csrf)).status_code == 404


async def test_films_play_without_the_cookie(
    app: FastAPI,
    client: httpx.AsyncClient,
    new_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Samsung's player (Tizen 9, 2026-12-26) sends no cookies: the address carries a key
    for this one film."""
    device_id = await _camera(app, client)
    await client.post("/tv/hier", data={"csrf_token": await home_csrf(client)})
    scenes = (await client.get("/tv/daten")).json()["scenes"]
    url = next(s["url"] for s in scenes if s["kind"] == "film")
    part = await new_client.get(url, headers={"Range": "bytes=0-2"})
    assert (part.status_code, part.content) == (206, JPEG[:3])
    path, key = url.split("?k=")
    assert (await new_client.get(path)).status_code == 401
    # Nothing but this film: no other file, no other night, no changed key.
    other = f"/tv/{device_id}/nacht/20261224/startrails.jpg"
    for wrong in (f"{other}?k={key}", f"{path.replace('1224', '1225')}?k={key}",
                  f"{path}?k={key[:-1]}x", f"{path}?k=x", f"{path}?k=x.y.\u00e4"):  # fmt: skip
        assert (await new_client.get(wrong)).status_code == 401, wrong
    monkeypatch.setattr(routes_tv, "_now", lambda: NIGHT + tv.FILM_KEY_FOR)
    assert (await new_client.get(url)).status_code == 401
    monkeypatch.setattr(routes_tv, "_now", lambda: NIGHT)
    assert (await new_client.get(url)).status_code == 200
    async with _maker(app)() as db:  # disconnected: over at once
        await db.delete(await db.scalar(select(TvScreen)))
        await db.commit()
    assert (await new_client.get(url)).status_code == 401


async def test_the_live_image_asks_for_fresh_ones(app: FastAPI, client: httpx.AsyncClient) -> None:
    device_id = await _camera(app, client)
    await client.post("/tv/hier", data={"csrf_token": await home_csrf(client)})
    registry = app.state.connections
    await client.get("/tv/daten")
    assert not registry.take_wish(device_id)  # another scene is on, or nobody watches
    await client.get("/tv/daten", params={"live": "1"})
    assert registry.take_wish(device_id)
    async with _maker(app)() as db:
        device = await db.get(Device, device_id)
        assert device is not None
        device.latest_image_at = NIGHT - dt.timedelta(seconds=20)
        await db.commit()
    await client.get("/tv/daten", params={"live": "1"})
    assert not registry.take_wish(device_id)  # fresh enough
    # A wish of someone else for more is kept (devices/cloud_pairs.py asks for two).
    soon = dt.datetime.now(dt.UTC) + dt.timedelta(minutes=5)
    registry.wish_frames(device_id, 2, soon)
    registry.wish_frames(device_id, 1, soon - dt.timedelta(minutes=4))
    assert [registry.take_wish(device_id) for _ in range(3)] == [True, True, False]


async def test_codes_end(
    app: FastAPI,
    client: httpx.AsyncClient,
    new_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await make_account(client)
    code = await _code(new_client)
    later = NIGHT + tv.CODE_FOR
    monkeypatch.setattr(routes_tv, "_now", lambda: later)
    assert (await new_client.get("/tv/stand")).json() == {"state": "expired"}
    assert (await _connect(client, code)).status_code == 400
    async with _maker(app)() as db:
        await tv.purge(db, later + dt.timedelta(seconds=1))
        await db.commit()
        assert await db.scalar(select(TvScreen.id)) is None


async def test_guessing_codes_is_limited(client: httpx.AsyncClient) -> None:
    await make_account(client)
    for _ in range(15):
        assert "zeigt gerade kein" in (await _connect(client, "AAAAAA")).text
    assert "Zu viele Versuche" in (await _connect(client, "AAAAAA")).text


async def test_a_new_password_disconnects(app: FastAPI, client: httpx.AsyncClient) -> None:
    await _camera(app, client)
    await client.post("/tv/hier", data={"csrf_token": await home_csrf(client)})
    assert (await client.get("/tv/daten")).status_code == 200
    page = await client.get("/account")
    r = await client.post(
        "/account/password",
        data={"csrf_token": csrf_from(page.text), "current": PASSWORD,
              "password": "ganz-neues-passwort", "password2": "ganz-neues-passwort"},
    )  # fmt: skip
    assert "Fernseher" in r.text
    assert (await client.get("/tv/daten")).status_code == 401


async def test_order_by_the_time_of_day(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _camera(app, client)
    await client.post("/tv/hier", data={"csrf_token": await home_csrf(client)})

    async def kinds(at: dt.datetime) -> list[str]:
        monkeypatch.setattr(routes_tv, "_now", lambda: at)
        return [s["kind"] for s in (await client.get("/tv/daten")).json()["scenes"]]

    assert await kinds(MORNING) == ["film", "trails", "live", "tonight"]
    assert await kinds(AFTERNOON) == ["tonight", "live", "film", "trails"]
    # The camera sent nothing for a day: said so, and no sky values from yesterday.
    live = (await client.get("/tv/daten")).json()["scenes"][1]
    assert "nicht verbunden" in live["line"]
    assert live["corner"] == ""


async def test_new_events_come_large(
    app: FastAPI, client: httpx.AsyncClient, new_client: httpx.AsyncClient
) -> None:
    device_id = await _camera(app, client)
    store: ImageStore = app.state.images
    async with _maker(app)() as db:
        for event_id, kind, minutes, label in (
            ("meteor-new", "meteor", 3, None),
            ("lightning-new", "lightning", 1, None),
            ("meteor-false", "meteor", 2, "false_positive"),
            ("meteor-old", "meteor", 40, None),
        ):
            at = NIGHT - dt.timedelta(minutes=minutes)
            db.add(EventRecord(device_id=device_id, event_id=event_id, night_id="20261226",
                               kind=kind, start=at, end=at, confidence=0.9, has_image=True,
                               has_thumb=True, label=label, data={}))  # fmt: skip
        await db.commit()
    path = store.event_path(device_id, "20261226", "meteor-new", EventVariant.THUMB)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(JPEG)
    code = {"csrf_token": await home_csrf(client)}
    await client.post("/tv/hier", data=code)
    event = (await client.get("/tv/daten")).json()["event"]
    assert event["id"] == f"{device_id}/meteor-new"
    assert (event["title"], event["line"]) == ("Meteor", "22:57 Uhr · Garten")
    assert (await client.get(event["url"])).content == JPEG
    false = event["url"].replace("meteor-new", "meteor-false")
    assert (await client.get(false)).status_code == 404
    # With a second camera, also while that one is on the screen.
    second = await _camera(app, new_client)
    async with _maker(app)() as db:
        first, other = await db.get(Device, device_id), await db.get(Device, second)
        assert first is not None
        assert other is not None
        other.owner_id = first.owner_id
        await db.commit()
    rounds = [(await client.get("/tv/daten", params={"kamera": n})).json() for n in range(3)]
    assert [r["cameras"] for r in rounds] == [2, 2, 2]
    urls = [next(s["url"] for s in r["scenes"] if s["kind"] == "live") for r in rounds]
    assert [u.split("/")[2] for u in urls] == [device_id, second, device_id]
    assert {r["event"]["id"] for r in rounds} == {f"{device_id}/meteor-new"}


async def test_the_privacy_policy_names_the_cookie(client: httpx.AsyncClient) -> None:
    german = (await client.get("/datenschutz", params={"lang": "de"})).text
    assert "Ansicht für den Fernseher" in german
    english = (await client.get("/datenschutz", params={"lang": "en"})).text
    assert "view for televisions" in english


async def test_in_english(
    app: FastAPI, client: httpx.AsyncClient, new_client: httpx.AsyncClient
) -> None:
    await _camera(app, client)
    page = (await new_client.get("/tv", params={"lang": "en"})).text
    assert "and enter this code:" in page
    assert "Handy" not in page
    phone = (await client.get("/tv/verbinden", params={"lang": "en"})).text
    for text in ("Connect a television", "Code on the television", "Red light", "This screen"):
        assert text in phone
    assert "Fernseher" not in phone
    await client.post("/tv/hier", data={"csrf_token": await home_csrf(client)})
    shown = (await client.get("/tv/daten")).json()
    assert shown["lang"] == "en"  # as the page was, whatever the account's mails are in
    scenes = shown["scenes"]
    assert scenes[0]["corner_line"] == "Sky 20.6 mag/″²"
    assert scenes[3]["line"] == "Night of 24 to 25 Dec"
