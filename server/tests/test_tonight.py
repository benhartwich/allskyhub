"""'Heute Nacht' (roadmap C1): sun, moon and the cloud forecast."""

from __future__ import annotations

import asyncio
import datetime as dt
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_server.devices import astro, tonight
from allskyhub_server.models import Device
from tests.fake_device import FakeDevice
from tests.ws_helpers import paired_token

LAT, LON = 50.036, 10.39  # Musterdorf
PLACE = ZoneInfo("Europe/Vienna")


def _local(t: dt.datetime | None) -> str:
    assert t is not None
    return t.astimezone(PLACE).strftime("%d. %H:%M")


def test_night_times_and_moon() -> None:
    """Regression values for 12/13 October 2026; the sun agrees with the agent's sun code
    (SPEC §4.2) to 0.01°, the moon with the lunation (new 10 Oct, full 26 Oct)."""
    noon = dt.datetime(2026, 10, 12, 10, tzinfo=dt.UTC)
    n = astro.night_after(noon, LAT, LON)
    assert _local(n.sunset) == "12. 18:33"
    assert _local(n.dusk) == "12. 20:20"
    assert _local(n.dawn) == "13. 05:49"
    assert _local(n.sunrise) == "13. 07:36"
    assert n.moon_waxing
    assert n.moon_illumination < 0.1  # new moon on 10 October
    full = astro.moon_illumination(dt.datetime(2026, 10, 26, tzinfo=dt.UTC))
    assert full > 0.99


def test_no_dark_night_in_the_arctic_summer() -> None:
    n = astro.night_after(dt.datetime(2026, 6, 21, 10, tzinfo=dt.UTC), 69.6, 18.9)
    assert n.dusk is None
    assert n.dawn is None
    t = tonight.build(dt.datetime(2026, 6, 21, 12, tzinfo=dt.UTC), 69.6, 18.9, PLACE, [])
    assert t.summary == "Heute wird es nicht astronomisch dunkel."


def _forecast(clouds: dict[int, int], day: int = 12) -> list[tonight.Hour]:
    start = dt.datetime(2026, 10, day, 12, tzinfo=dt.UTC)
    return [
        tonight.Hour(start + dt.timedelta(hours=i), clouds.get(i, 90), 0, 0, 0, None)
        for i in range(24)
    ]


def test_best_window_and_summary() -> None:
    now = dt.datetime(2026, 10, 12, 15, tzinfo=dt.UTC)
    # Clear from 21 UTC (hour 9) to 02 UTC, cloudy otherwise; the moon is new.
    clear = dict.fromkeys(range(9, 14), 10)
    t = tonight.build(now, LAT, LON, PLACE, _forecast(clear))
    assert t.best is not None
    assert t.summary == "Klar und dunkel von 23:00 bis 04:00 Uhr."
    assert [h.good for h in t.hours].count(True) == 5
    assert t.fmt(None) == "–"
    assert t.moon_phase == "zunehmende Sichel"

    cloudy = tonight.build(now, LAT, LON, PLACE, _forecast({}))
    assert cloudy.best is None
    assert cloudy.summary == "Bewölkt, die ganze Nacht."
    assert tonight.build(now, LAT, LON, PLACE, []).summary == "Keine Wolkenvorhersage verfügbar."


def test_bright_moon_spoils_clear_hours() -> None:
    """Near full moon (26 October) clear hours with the moon up are not good."""
    now = dt.datetime(2026, 10, 26, 15, tzinfo=dt.UTC)
    t = tonight.build(now, LAT, LON, PLACE, _forecast(dict.fromkeys(range(24), 0), day=26))
    assert t.night.moon_illumination > 0.9
    assert all(not h.good for h in t.hours if h.moon_up)
    assert any(h.moon_up for h in t.hours)


def test_after_midnight_it_is_still_the_same_night() -> None:
    before = tonight.build(dt.datetime(2026, 10, 12, 20, tzinfo=dt.UTC), LAT, LON, PLACE, [])
    after = tonight.build(dt.datetime(2026, 10, 13, 1, tzinfo=dt.UTC), LAT, LON, PLACE, [])
    assert before.night.dusk == after.night.dusk
    later = tonight.build(dt.datetime(2026, 10, 13, 9, tzinfo=dt.UTC), LAT, LON, PLACE, [])
    assert later.night.dusk != before.night.dusk


def test_unknown_hours_do_not_hide_a_cloudy_night() -> None:
    now = dt.datetime(2026, 10, 12, 20, tzinfo=dt.UTC)
    late = [h for h in _forecast({}) if h.at >= now]  # the forecast starts within the night
    assert tonight.build(now, LAT, LON, PLACE, late).summary == "Bewölkt, die ganze Nacht."


async def test_cache_keeps_the_hours_before_a_new_forecast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tonight, "MAX_AGE_S", 0)
    start = dt.datetime(2026, 10, 12, 18, tzinfo=dt.UTC)
    runs = iter([0, 6, None])

    async def fetch(lat: float, lon: float) -> list[tonight.Hour] | None:
        first = next(runs, None)
        if first is None:
            return None
        return [
            tonight.Hour(start + dt.timedelta(hours=first + i), 10 + first, 0, 0, 0, None)
            for i in range(8)
        ]

    cache = tonight.ForecastCache(fetch)
    assert len(await cache.get(LAT, LON)) == 8
    for _ in range(4):  # served at once, fetched behind it; the last fetch fails
        await cache.get(LAT, LON)
        await asyncio.sleep(0.01)
    hours = await cache.get(LAT, LON)
    assert [h.at for h in hours] == [start + dt.timedelta(hours=i) for i in range(14)]
    assert [h.clouds for h in hours] == [10] * 6 + [16] * 8


def test_unknown_zone() -> None:
    assert tonight.zone_for("Nowhere/City").key == "Europe/Berlin"


async def test_camera_and_public_page_show_tonight(
    app: FastAPI, client: httpx.AsyncClient, new_client: httpx.AsyncClient
) -> None:
    dev = FakeDevice()
    await paired_token(client, dev)
    page = (await client.get(f"/cameras/{dev.device_id}")).text
    assert "Heute Nacht" not in page  # no location reported yet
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
    page = (await client.get(f"/cameras/{dev.device_id}")).text
    assert "Heute Nacht" in page
    # The test forecast is clear; the real moon decides whether it is also dark (around
    # full moon it is not), so either verdict about a clear sky is right.
    assert "Klar und dunkel von" in page or "Klare Abschnitte nur bei hellem Mond" in page
    assert "night-bars" in page
