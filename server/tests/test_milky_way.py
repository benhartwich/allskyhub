"""The Milky Way pictures (deep stacks, SPEC §5.2) on the camera page, all of them on a page
of their own, and the same for the app."""

from __future__ import annotations

import datetime as dt
from typing import Any

import httpx
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_server.models import LinearNight, Product
from tests.fake_device import FakeDevice
from tests.helpers import make_account
from tests.test_app_api import _app_login as login  # pyright: ignore[reportPrivateUsage]
from tests.test_push import _app_login as app_login  # pyright: ignore[reportPrivateUsage]
from tests.ws_helpers import paired_token

AT = dt.datetime(2026, 10, 11, 8, 0, tzinfo=dt.UTC)
KEYS = {"M31": True, "NGC752": True, "M45": True, "Mel25": True, "NGC869": True, "M33": False}
SIGHTS: dict[str, Any] = {
    "stars_used": 80, "rms_px": 0.2, "lines": {}, "stars": [],
    "objects": [
        {"key": key, "at": [0.3 + i / 20, 0.4], "r": 0.01, "clear": clear}
        for i, (key, clear) in enumerate(KEYS.items())
    ],
}  # fmt: skip


async def _add(app: FastAPI, device_id: str, night: str, *, stacked: bool, **more: Any) -> None:
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    values = {"has_full": True, "has_thumb": True, **more}
    async with maker() as db:
        db.add(
            Product(
                device_id=device_id, night_id=night, kind="deepstack", name="deepstack.jpg",
                content_type="image/jpeg", size=3, thumbnail=True, **values,
            )
        )  # fmt: skip
        if stacked:
            db.add(
                LinearNight(
                    device_id=device_id, night_id=night, state="built", frames=58, note="",
                    built_at=AT, sights=SIGHTS,
                )
            )  # fmt: skip
        await db.commit()


async def test_the_camera_page_shows_the_newest(app: FastAPI, client: httpx.AsyncClient) -> None:
    dev = FakeDevice()
    await paired_token(client, dev)
    url = f"/cameras/{dev.device_id}"
    de = {"Accept-Language": "de"}
    assert 'id="milchstrasse"' not in (await client.get(url, headers=de)).text
    assert "Noch kein Milchstraßenbild" in (await client.get(f"{url}/milchstrasse")).text

    await _add(app, dev.device_id, "20261010", stacked=True)
    page = (await client.get(url, headers=de)).text
    assert f"{url}/products/20261010/deepstack.jpg/file" in page
    assert "aus 58 Aufnahmen" in page
    # Those with a name before a number alone; the rest, the faint one too, is counted.
    shown = "Andromedagalaxie, Plejaden, Hyaden, h und χ Persei und 2 weitere"
    assert shown in " ".join(page.split())
    assert f"{url}/milchstrasse" not in page  # no earlier one yet

    # One stacked on the camera has no list; a picture that expired is not shown.
    await _add(app, dev.device_id, "20261003", stacked=False, has_full=False)
    await _add(app, dev.device_id, "20261020", stacked=False, has_full=False, has_thumb=False)
    page = (await client.get(url, headers=de)).text
    assert "products/20261010/deepstack.jpg" in page
    assert f"{url}/milchstrasse" in page
    every = (await client.get(f"{url}/milchstrasse", headers=de)).text
    assert every.index("products/20261010/") < every.index("products/20261003/")
    assert "products/20261020/" not in every


async def test_the_app_gets_them(
    app: FastAPI, client: httpx.AsyncClient, new_client: httpx.AsyncClient
) -> None:
    dev = FakeDevice()
    await paired_token(client, dev)
    await _add(app, dev.device_id, "20261010", stacked=True)
    await _add(app, dev.device_id, "20261003", stacked=False)
    auth = await app_login(app, client, dev.device_id)
    url = f"/api/v1/cameras/{dev.device_id}/milkyway"
    first, second = (await client.get(url, headers={**auth, "Accept-Language": "en"})).json()
    assert first["night_id"] == "20261010"
    assert (first["frames"], first["more"]) == (58, 2)
    assert first["finds"][:2] == ["Andromeda Galaxy", "Pleiades"]
    assert first["product"]["name"] == "deepstack.jpg"
    assert (second["frames"], second["finds"], second["more"]) == (None, [], 0)
    # Another account does not see them.
    other = await login(new_client, await make_account(new_client))
    assert (await new_client.get(url, headers=other)).status_code == 404
    assert (await new_client.get(f"/cameras/{dev.device_id}/milchstrasse")).status_code == 404
