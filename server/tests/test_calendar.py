"""The sky calendar to subscribe to (web/routes_calendar.py, devices/ical.py)."""

from __future__ import annotations

import datetime as dt
import re

import httpx

from allskyhub_server.api import app_sky
from allskyhub_server.devices import ical
from allskyhub_server.web import routes_calendar

PLACE = {"lat": "50.04", "lon": "10.39", "tz": "Europe/Berlin", "ort": "Musterdorf"}


def _unfold(text: str) -> list[str]:
    return text.replace("\r\n ", "").split("\r\n")


def test_ical_text_and_folding() -> None:
    now = dt.datetime(2026, 12, 23, 12, tzinfo=dt.UTC)
    long = "Größe; mit, Komma\nund Zeile \\ " + "ü" * 80
    text = ical.build(
        "Himmel, hier",
        "https://example.org/kalender",
        [
            ical.Entry("a@x", "Tag", long, dt.date(2026, 12, 31)),
            ical.Entry("b@x", "Zeit", "", now, now + dt.timedelta(minutes=6)),
            ical.Entry("c@x", "Ohne Ende", "", now),
        ],
        now,
        12,
    )
    assert text.endswith("END:VCALENDAR\r\n")
    assert all(len(line.encode()) <= 75 for line in text.split("\r\n"))
    lines = _unfold(text)
    assert "X-WR-CALNAME:Himmel\\, hier" in lines
    assert "DESCRIPTION:Größe\\; mit\\, Komma\\nund Zeile \\\\ " + "ü" * 80 in lines
    assert "DTSTART;VALUE=DATE:20261231" in lines
    assert "DTEND;VALUE=DATE:20270101" in lines
    assert "DTEND:20261223T120600Z" in lines
    assert "DTEND:20261223T123000Z" in lines  # half an hour without an end


async def test_almanac_reaches_a_year_ahead() -> None:
    now = dt.datetime(2026, 12, 23, 12, tzinfo=dt.UTC)
    items = await app_sky.almanac(50.0, 10.4, "Europe/Berlin", now, 365, 60)
    showers = [i for i in items if i.kind == "shower"]
    assert len(showers) == 9  # each once
    assert {i.at.year for i in showers} == {2027}  # the Ursids were yesterday
    assert 12 <= sum(i.kind == "full_moon" for i in items) <= 13
    # 2 August 2027: the great eclipse in the south of Spain, partial here.
    assert [i.at.date() for i in items if i.kind == "solar_eclipse"] == [dt.date(2027, 8, 2)]


async def test_feed(client: httpx.AsyncClient) -> None:
    r = await client.get("/kalender.ics", params=PLACE)
    assert r.status_code == 200
    assert r.headers["content-type"] == "text/calendar; charset=utf-8"
    assert "set-cookie" not in r.headers
    lines = _unfold(r.text)
    assert "X-WR-CALNAME:Himmelskalender Musterdorf" in lines
    assert "SUMMARY:Perseiden-Maximum" in lines
    uids = [line for line in lines if line.startswith("UID:")]
    assert uids
    assert len(set(uids)) == len(uids)
    assert not any("pass-" in u or "good_night" in u for u in uids)  # only when chosen
    again = _unfold((await client.get("/kalender.ics", params=PLACE)).text)
    assert [line for line in again if line.startswith("UID:")] == uids


async def test_feed_in_english_with_a_choice(client: httpx.AsyncClient) -> None:
    query = {**PLACE, "art": ["mond", "iss", "nope"], "lang": "en"}
    text = (await client.get("/kalender.ics", params=query)).text
    titles = {line for line in _unfold(text) if line.startswith("SUMMARY:")}
    assert not any("Raumstation" in line for line in titles)
    assert "SUMMARY:Full moon" in titles
    assert not any("Perseid" in line for line in titles)


async def test_feed_needs_a_place(client: httpx.AsyncClient) -> None:
    assert (await client.get("/kalender.ics")).status_code == 422
    assert (await client.get("/kalender.ics", params={"lat": "91", "lon": "0"})).status_code == 422


async def test_page(client: httpx.AsyncClient) -> None:
    page = (await client.get("/kalender?lang=de")).text
    assert "Noch kein Ort gewählt" in page
    assert "webcal://" not in page
    assert 'href="/kalender">Himmelskalender</a>' in page  # the footer
    page = (await client.get("/kalender", params={**PLACE, "art": ["mond", "stroeme"]})).text
    link = re.search(r'data-copy="([^"]+)"', page)
    assert link
    url = link[1].replace("&amp;", "&")
    assert "lat=50.0&lon=10.4&" in url  # rounded before it goes into the link
    assert url.endswith("&art=stroeme&art=mond&lang=de")
    assert "Das steht als Nächstes darin" in page
    assert "Musterdorf (50,0° / 10,4°)" in page
    feed = await client.get("/kalender.ics?" + url.split("?", 1)[1])
    assert "SUMMARY:Vollmond" in _unfold(feed.text)
    english = (await client.get("/kalender", params={**PLACE, "lang": "en"})).text
    assert "Subscribe in my calendar" in english
    for german in ("Abonnieren", "Dein Ort", "Meteorströme", "Gewählt"):
        assert german not in english


def test_two_stations_in_one_hour_stay_two_events() -> None:
    at = dt.datetime(2026, 12, 24, 4, 8, tzinfo=dt.UTC)

    def uid(title: str, minutes: int) -> str:
        item = app_sky.CalendarItem(
            kind="pass", at=at + dt.timedelta(minutes=minutes), all_day=False, title=title, text=""
        )
        return routes_calendar._entry(item, dt.UTC, "x").uid  # pyright: ignore[reportPrivateUsage]

    assert uid("Raumstation ISS", 0) != uid("Raumstation Tiangong", 0)
    assert uid("Raumstation ISS", 0) == uid("Raumstation ISS", 1)  # new orbital elements
