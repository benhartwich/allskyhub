"""Names over the Milky Way picture (SPEC §5.2 "What it shows")."""

from __future__ import annotations

import datetime as dt
from typing import Any

import httpx
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_protocol import FrameVariant
from allskyhub_server.devices import stack_sights
from allskyhub_server.models import LinearNight, Product
from tests.fake_device import FakeDevice
from tests.helpers import make_account
from tests.test_app_api import _app_login as login  # pyright: ignore[reportPrivateUsage]
from tests.test_push import _app_login as app_login  # pyright: ignore[reportPrivateUsage]
from tests.ws_helpers import paired_token

NIGHT = "20261010"
AT = dt.datetime(2026, 10, 11, 8, 0, tzinfo=dt.UTC)
SIGHTS: dict[str, Any] = {
    "stars_used": 80,
    "rms_px": 0.2,
    "lines": {"And": [[0.3, 0.3, 0.4, 0.35], [0.4, 0.35, 0.405, 0.35]]},
    "stars": [{"key": "capella", "at": [0.7, 0.7]}, {"key": "unknown", "at": [0.5, 0.5]}],
    "objects": [
        {"key": "M33", "at": [0.46, 0.32], "r": 0.009, "clear": False},
        {"key": "M31", "at": [0.32, 0.41], "r": 0.013, "clear": True},
        {"key": "uranus", "at": [0.81, 0.39], "r": 0.009, "clear": False},
        {"key": "gone", "at": [0.5, 0.5], "r": 0.01, "clear": True},
    ],
}


def test_labels_are_in_the_readers_language_and_apart() -> None:
    de = stack_sights.drawing(SIGHTS, english=False)
    en = stack_sights.drawing(SIGHTS, english=True)
    # The clear ones first; what this version does not know is left out.
    assert [f.name for f in de.finds] == ["M31 Andromedagalaxie", "M33 Dreiecksgalaxie", "Uranus"]
    assert [f.name for f in en.finds] == ["M31 Andromeda Galaxy", "M33 Triangulum Galaxy", "Uranus"]
    assert {t.text for t in de.labels} >= {"Kapella", "ANDROMEDA"}
    assert "Capella" in {t.text for t in en.labels}
    assert de.path.count("M") == 1  # too short a piece is not drawn
    side = {"start": 0.5, "middle": 0.0, "end": -0.5}
    boxes = [
        (
            t.x + side[t.anchor] * len(t.text) * t.size * 0.58,
            t.y,
            len(t.text) * t.size * 0.58,
            t.size,
        )
        for t in de.labels
    ]
    for i, (x, y, w, h) in enumerate(boxes):
        for x2, y2, w2, h2 in boxes[i + 1 :]:
            assert abs(x - x2) >= (w + w2) / 2 or abs(y - y2) >= (h + h2) / 2


async def _picture(app: FastAPI, device_id: str, sights: dict[str, Any] | None) -> None:
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        db.add(
            Product(
                device_id=device_id, night_id=NIGHT, kind="deepstack", name="deepstack.jpg",
                content_type="image/jpeg", size=3, thumbnail=False, has_full=True, full_at=AT,
            )
        )  # fmt: skip
        db.add(
            LinearNight(
                device_id=device_id, night_id=NIGHT, state="built", frames=30, note="",
                built_at=AT, sights=sights,
            )
        )  # fmt: skip
        await db.commit()
    path = app.state.images.product_path(device_id, NIGHT, "deepstack.jpg", FrameVariant.FULL)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"jpg")


async def test_the_page_has_the_switch_and_the_list(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    dev = FakeDevice()
    await paired_token(client, dev)
    await _picture(app, dev.device_id, SIGHTS)
    url = f"/cameras/{dev.device_id}/products/{NIGHT}/deepstack.jpg"
    page = (await client.get(url, headers={"Accept-Language": "de"})).text
    assert 'data-overlay-toggle="sights"' in page
    assert "Das ist zu sehen" in page
    assert "Andromedagalaxie" in page
    assert "schwach" in page


async def test_without_names_the_page_shows_the_picture_alone(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    dev = FakeDevice()
    await paired_token(client, dev)
    await _picture(app, dev.device_id, None)
    page = (await client.get(f"/cameras/{dev.device_id}/products/{NIGHT}/deepstack.jpg")).text
    assert "product-image" in page
    assert 'data-overlay-toggle="sights"' not in page


async def test_the_app_gets_it_in_its_language(
    app: FastAPI, client: httpx.AsyncClient, new_client: httpx.AsyncClient
) -> None:
    dev = FakeDevice()
    await paired_token(client, dev)
    await _picture(app, dev.device_id, SIGHTS)
    url = f"/api/v1/cameras/{dev.device_id}/nights/{NIGHT}/sights"
    auth = await app_login(app, client, dev.device_id)
    answer = await client.get(url, headers={**auth, "Accept-Language": "en"})
    assert answer.status_code == 200
    data = answer.json()
    assert data["side"] == 1000
    assert data["finds"][0]["name"] == "M31 Andromeda Galaxy"
    assert len(data["lines"]) == 1
    assert {"x", "y", "size", "text", "css", "anchor"} == set(data["labels"][0])
    assert {"x", "y", "r", "faint"} == set(data["rings"][0])
    assert (await client.get(url.replace(NIGHT, "20261011"), headers=auth)).status_code == 404
    # Another account does not see it.
    other = await login(new_client, await make_account(new_client))
    assert (await new_client.get(url, headers=other)).status_code == 404
