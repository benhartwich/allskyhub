"""Estimated clear hours of nights without measurements (SPEC §5.1, §6.3 night_estimate,
§6.7 "Estimated nights"): kept apart from what was measured and always shown as estimated."""

from __future__ import annotations

import datetime as dt

import httpx
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_protocol import NightEstimate
from allskyhub_server.devices import stats, year_review
from allskyhub_server.models import Device, EstimatedNight, NightStat
from tests.fake_device import FakeDevice
from tests.helpers import home_csrf
from tests.test_app_manage import _camera  # pyright: ignore[reportPrivateUsage]
from tests.test_year_review import _year  # pyright: ignore[reportPrivateUsage]
from tests.ws_helpers import device_ws, paired_token, send, until


async def test_estimates_are_stored_apart_and_shown_marked(
    app: FastAPI, client: httpx.AsyncClient, live_app: str
) -> None:
    dev = FakeDevice()
    token = await paired_token(client, dev)
    await _year(app, dev.device_id)  # 20251010..13 measured: 1, 2, 3 and 4 clear hours
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    tomorrow = (dt.datetime.now(dt.UTC) + dt.timedelta(days=2)).strftime("%Y%m%d")

    async def rows() -> dict[str, EstimatedNight]:
        async with maker() as db:
            found = await db.scalars(
                select(EstimatedNight).where(EstimatedNight.device_id == dev.device_id)
            )
            return {e.night_id: e for e in found}

    async def arrived() -> bool:
        found = await rows()
        return len(found) == 4 and found["20250301"].clear_hours == 5.5

    async with device_ws(live_app, token) as ws:
        for night, hours, method in (
            ("20250301", 4.0, "stars-1"),
            ("20250301", 5.5, "stars-2"),  # the newest wins
            ("20250303", 1.0, "stars-1"),  # estimated, but no clear night
            ("20250402", None, "stars-1"),  # cannot be judged
            ("20251010", 8.0, "stars-1"),  # a measured night: its estimate counts nowhere
            ("20259999", 3.0, "stars-1"),  # no date
            (tomorrow, 3.0, "stars-1"),  # the future
        ):
            await send(ws, NightEstimate(night_id=night, clear_hours=hours, method=method))
        await until(arrived)
    found = await rows()
    assert set(found) == {"20250301", "20250303", "20250402", "20251010"}
    assert found["20250301"].method == "stars-2"
    assert found["20250402"].clear_hours is None

    async with maker() as db:
        # Nothing of it in the nights' numbers, which comparisons, network figures, trends
        # and pushes read.
        assert await db.scalar(select(func.count()).select_from(NightStat)) == 4
        year = await stats.year(db, dev.device_id, 2025)
        device = await db.get(Device, dev.device_id)
        assert device is not None
        review = await year_review.build(db, device, 2025, cover_url="", meteor_url="")
    total = year.total
    assert (total.nights, total.clear_nights, total.clear_hours) == (4, 3, 10.0)
    assert (total.estimated_nights, total.estimated_clear_nights) == (2, 1)
    assert (total.estimated_hours, total.unjudged_nights) == (6.5, 1)
    assert year.months[2].estimated_hours == 6.5
    assert (year.months[3].estimated_nights, year.months[3].unjudged_nights) == (0, 1)
    assert year.months[9].estimated_nights == 0  # measured clear hours take precedence
    assert year.has_estimates

    assert review is not None
    assert (review.clear_hours, review.estimated_hours) == (16.5, 6.5)
    assert (review.clear_nights, review.estimated_clear_nights) == (4, 1)
    march, october = review.bars[2], review.bars[9]
    assert march.height > 0
    assert march.measured == 0
    assert october.measured == october.height == 520.0

    page = (await client.get(f"/cameras/{dev.device_id}/stats?year=2025")).text
    assert "+ 6 geschätzt" in page  # next to the measured clear hours
    assert "Stunden klar, geschätzt" in page
    assert "keine Angabe" in page  # April: one night that cannot be judged
    card = (await client.get(f"/cameras/{dev.device_id}/jahr/2025")).text
    assert "geschätzt" in card
    assert "Gestrichelt: geschätzt aus den Sternen im Zeitraffer" in card
    page = (await client.get(f"/cameras/{dev.device_id}/stats?year=2025&lang=en")).text
    assert "estimated" in page
    assert "no data" in page

    # Removed with the pairing.
    await client.post(
        f"/cameras/{dev.device_id}/remove", data={"csrf_token": await home_csrf(client)}
    )
    assert await rows() == {}


async def test_a_year_without_estimates_says_nothing_of_them(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    dev = FakeDevice()
    await paired_token(client, dev)
    await _year(app, dev.device_id)
    for path in ("stats?year=2025", "jahr/2025"):
        page = (await client.get(f"/cameras/{dev.device_id}/{path}")).text
        assert "geschätzt" not in page
        assert "keine Angabe" not in page


async def test_the_app_gets_estimates_apart(app: FastAPI, client: httpx.AsyncClient) -> None:
    device_id, auth = await _camera(client)
    await _year(app, device_id)
    url = f"/api/v1/cameras/{device_id}/stats?year=2025"
    before = (await client.get(url, headers=auth)).json()["total"]
    assert (before["estimated_nights"], before["estimated_hours"]) == (0, 0.0)
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        db.add(EstimatedNight(device_id=device_id, night_id="20250301", clear_hours=5.5,
                              method="stars-1"))  # fmt: skip
        db.add(EstimatedNight(device_id=device_id, night_id="20250302", clear_hours=None,
                              method="stars-1"))  # fmt: skip
        await db.commit()
    body = (await client.get(url, headers=auth)).json()
    total, march = body["total"], body["months"][2]
    assert total["clear_hours"] == before["clear_hours"]
    assert (total["estimated_nights"], total["estimated_clear_nights"]) == (1, 1)
    assert (march["estimated_hours"], march["unjudged_nights"]) == (5.5, 1)


async def test_a_year_known_only_from_estimates_is_shown(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """An old archive brings a year without any measurement: the year is in the choice and
    its page shows the estimates, not "no nights yet"; a month without measured nights has
    no figure in the measured columns, not a zero."""
    device_id, auth = await _camera(client)
    await _year(app, device_id)  # 2025 measured
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        db.add(EstimatedNight(device_id=device_id, night_id="20240301", clear_hours=5.5,
                              method="stars-1"))  # fmt: skip
        db.add(EstimatedNight(device_id=device_id, night_id="20230402", clear_hours=None,
                              method="stars-1"))  # fmt: skip
        await db.commit()
        year = await stats.year(db, device_id, 2024)
    assert year.years == [2025, 2024, 2023]
    assert (year.total.nights, year.total.estimated_nights) == (0, 1)
    page = (await client.get(f"/cameras/{device_id}/stats?year=2024")).text
    assert "Noch keine Nächte" not in page
    assert "+ 6 geschätzt" in page
    assert "<td>Mär</td><td>0</td><td>–</td><td>–</td><td>5,5 " in page
    page = (await client.get(f"/cameras/{device_id}/stats?year=2023")).text  # only unjudged
    assert "Noch keine Nächte" not in page
    assert "keine Angabe" in page
    body = (await client.get(f"/api/v1/cameras/{device_id}/stats?year=2024", headers=auth)).json()
    assert body["years"] == [2025, 2024, 2023]
    assert body["total"]["estimated_hours"] == 5.5
