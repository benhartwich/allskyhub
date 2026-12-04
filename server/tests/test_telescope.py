"""Where the telescope points, on the live image (roadmap R5, SPEC §7.5)."""

from __future__ import annotations

import datetime as dt
from typing import Any

import httpx
from fastapi import FastAPI
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_server.devices import sky_overlay as so
from allskyhub_server.models import Device
from allskyhub_server.web.templating import MINUS, PRIME, dec_dms, ra_hms
from allskyhub_sky import sidereal_deg
from tests.helpers import owner_email
from tests.test_app_api import _app_login  # pyright: ignore[reportPrivateUsage]
from tests.test_public_page import _public, _save  # pyright: ignore[reportPrivateUsage]
from tests.test_sky_overlay import AT, LENS, _status  # pyright: ignore[reportPrivateUsage]

LAT, LON = 50.04, 10.39  # _status's place


def _with_mount(
    ra: float, dec: float, at: dt.datetime = AT, target: str | None = "NGC 7000"
) -> dict[str, Any]:
    status = _status()
    status["observatory"] = {
        "source": "nina", "at": at.isoformat(), "connected": True, "target": target,
        "mount": {"ra_deg": ra, "dec_deg": dec, "at": at.isoformat()},
    }  # fmt: skip
    return status


def _zenith() -> tuple[float, float]:
    return sidereal_deg(AT, LON), LAT


def test_the_zenith_is_the_lens_centre() -> None:
    scope = so.telescope(_with_mount(*_zenith()), AT)
    assert scope is not None
    assert (round(scope.x), round(scope.y)) == (LENS.cx, LENS.cy)
    assert scope.text == "NGC 7000"
    assert (scope.width, scope.height) == (LENS.width, LENS.height)
    nameless = so.telescope(_with_mount(*_zenith(), target=None), AT, english=True)
    assert nameless is not None
    assert nameless.text == "Telescope"


def test_no_cross_without_a_fresh_position_above_the_horizon() -> None:
    ra, dec = _zenith()
    assert so.telescope(_status(), AT) is None  # no observatory
    old = AT - so.MOUNT_FRESH - dt.timedelta(seconds=1)
    assert so.telescope(_with_mount(ra, dec, at=old), AT) is None
    assert so.telescope(_with_mount((ra + 180) % 360, -dec), AT) is None  # nadir
    no_lens = _with_mount(ra, dec)
    del no_lens["orientation"]["lens"]
    assert so.telescope(no_lens, AT) is None
    broken = _with_mount(ra, dec)
    broken["observatory"]["mount"]["dec_deg"] = 120
    assert so.telescope(broken, AT) is None


def test_coordinates_as_text() -> None:
    assert ra_hms(83.8221) == "05h 35m 17s"
    assert ra_hms(359.9999) == "00h 00m 00s"
    assert dec_dms(-5.391) == f"{MINUS}05° 23{PRIME}"
    assert dec_dms(41.269) == f"+41° 16{PRIME}"
    assert dec_dms(-0.001) == f"+00° 00{PRIME}"


async def test_cross_on_the_camera_page_and_in_the_app_never_public(
    app: FastAPI, client: httpx.AsyncClient, new_client: httpx.AsyncClient
) -> None:
    device_id, slug = await _public(app, client, new_client)
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        await db.execute(
            update(Device)
            .where(Device.id == device_id)
            .values(
                last_status=_with_mount(*_zenith()),
                last_frame={"captured_at": AT.isoformat()},
                latest_image_at=AT,
            )
        )
        await db.commit()
    page = (await client.get(f"/cameras/{device_id}")).text
    assert 'class="telescope-overlay"' in page
    assert "Position" in page
    await _save(client, device_id, section_observatory="on")
    public = (await new_client.get(f"/sky/{slug}")).text
    assert "NGC 7000" in public  # the observatory section, as before
    assert "telescope-overlay" not in public

    auth = await _app_login(client, await owner_email(app, device_id))
    d = (await client.get(f"/api/v1/cameras/{device_id}/sky-overlay", headers=auth)).json()
    assert d["telescope"] == {"x": LENS.cx, "y": LENS.cy, "target": "NGC 7000"}
