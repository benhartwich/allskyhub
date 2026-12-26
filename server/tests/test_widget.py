"""Home-screen widgets: a read-only key per camera (roadmap N6)."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_protocol import FrameVariant
from allskyhub_server.devices.connections import ConnectionRegistry
from allskyhub_server.devices.images import ImageStore
from allskyhub_server.models import Device, Product
from tests.helpers import PASSWORD
from tests.test_app_manage import _camera  # pyright: ignore[reportPrivateUsage]


async def test_widget_key_reads_only_its_camera(app: FastAPI, client: httpx.AsyncClient) -> None:
    device_id, auth = await _camera(client)
    key = (await client.post(f"/api/v1/cameras/{device_id}/widget", headers=auth)).json()["token"]
    widget = {"Authorization": f"Bearer {key}"}

    state = (await client.get("/api/v1/widget", headers=widget)).json()
    assert state["name"] == "Garten"
    assert state["online"] is False
    assert (await client.get("/api/v1/widget/image.jpg", headers=widget)).status_code == 404
    store: ImageStore = app.state.images
    path = store.path(device_id, FrameVariant.THUMB)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xd8\xffthumb")
    image = await client.get("/api/v1/widget/image.jpg", headers=widget)
    assert image.content == b"\xff\xd8\xffthumb"

    # Nothing else: the key is no app token.
    assert (await client.get("/api/v1/cameras", headers=widget)).status_code == 401
    assert (await client.get("/api/v1/widget")).status_code == 401

    # A new key replaces the old one; deleting it ends the widget.
    again = (await client.post(f"/api/v1/cameras/{device_id}/widget", headers=auth)).json()
    assert (await client.get("/api/v1/widget", headers=widget)).status_code == 401
    widget = {"Authorization": f"Bearer {again['token']}"}
    assert (await client.get("/api/v1/widget", headers=widget)).status_code == 200
    r = await client.delete(f"/api/v1/cameras/{device_id}/widget", headers=auth)
    assert r.status_code == 204
    assert (await client.get("/api/v1/widget", headers=widget)).status_code == 401


async def test_no_key_for_someone_elses_camera(
    client: httpx.AsyncClient, new_client: httpx.AsyncClient
) -> None:
    device_id, _ = await _camera(client)
    _, other = await _camera(new_client)
    r = await new_client.post(f"/api/v1/cameras/{device_id}/widget", headers=other)
    assert r.status_code == 404


async def test_home_assistant_key_beside_the_widget(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """Roadmap R3: Home Assistant has a key of its own; a new widget key leaves it alone."""
    device_id, auth = await _camera(client)
    base = f"/api/v1/cameras/{device_id}/widget"
    ha = (await client.post(f"{base}?purpose=home_assistant", headers=auth)).json()["token"]
    ha_auth = {"Authorization": f"Bearer {ha}"}
    widget = (await client.post(base, headers=auth)).json()["token"]
    assert (await client.get("/api/v1/widget", headers=ha_auth)).status_code == 200
    w_auth = {"Authorization": f"Bearer {widget}"}
    assert (await client.get("/api/v1/widget", headers=w_auth)).status_code == 200
    assert (await client.post(f"{base}?purpose=other", headers=auth)).status_code == 400

    # Removing the widget keeps Home Assistant's key, and the other way round.
    assert (await client.delete(base, headers=auth)).status_code == 204
    assert (await client.get("/api/v1/widget", headers=ha_auth)).status_code == 200
    r = await client.delete(f"{base}?purpose=home_assistant", headers=auth)
    assert r.status_code == 204
    assert (await client.get("/api/v1/widget", headers=ha_auth)).status_code == 401


async def test_iphone_widget_beside_the_android_one(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """Roadmap N6: each phone system's widget has its own key, neither ends the other's."""
    device_id, auth = await _camera(client)
    base = f"/api/v1/cameras/{device_id}/widget"
    keys = [
        (await client.post(f"{base}{query}", headers=auth)).json()["token"]
        for query in ("", "?purpose=widget_ios")
    ]
    for key in keys:
        r = await client.get("/api/v1/widget", headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 200


async def test_home_assistant_values_and_products(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Roadmap R3: the sky values of the last status and the newest keogram and star trails."""
    device_id, auth = await _camera(client)
    key = (
        await client.post(f"/api/v1/cameras/{device_id}/widget?purpose=home_assistant",
                          headers=auth)
    ).json()["token"]  # fmt: skip
    ha = {"Authorization": f"Bearer {key}"}

    state = (await client.get("/api/v1/widget", headers=ha)).json()
    assert state["camera_id"] == device_id
    assert [state[k] for k in ("sqm_mag", "stars", "transparency", "rain", "safe", "mode")] == [
        None, None, None, None, None, None,
    ]  # fmt: skip
    assert (await client.get("/api/v1/widget/product/keogram.jpg", headers=ha)).status_code == 404

    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        device = await db.get(Device, device_id)
        assert device
        device.last_status = {
            "mode": "night",
            "sky": {"cloud_cover": 0.1, "sqm_mag": 21.2, "stars": 812, "transparency": 0.15},
            "rain": {"wet": True, "error": None},
            "observatory": {"safe": False},
        }
        db.add_all(
            [
                Product(device_id=device_id, night_id="20261201", kind="keogram",
                        name="keogram.jpg", content_type="image/jpeg", size=10,
                        thumbnail=True, has_full=True),
                Product(device_id=device_id, night_id="20261202", kind="keogram",
                        name="keogram.jpg", content_type="image/jpeg", size=10,
                        thumbnail=True, has_thumb=True),
                Product(device_id=device_id, night_id="20261202", kind="startrails",
                        name="startrails.jpg", content_type="image/jpeg", size=10,
                        thumbnail=True),
            ]
        )  # fmt: skip
        await db.commit()

    # Offline: the stored status is stale, so no sky, rain or safety values.
    state = (await client.get("/api/v1/widget", headers=ha)).json()
    assert state["online"] is False
    assert [state[k] for k in ("cloud_cover", "sqm_mag", "rain", "safe", "mode")] == [
        None, None, None, None, None,
    ]  # fmt: skip

    registry: ConnectionRegistry = app.state.connections

    def online(device: str) -> bool:
        return device == device_id

    monkeypatch.setattr(registry, "is_online", online)
    state = (await client.get("/api/v1/widget", headers=ha)).json()
    assert state["online"] is True
    assert state["cloud_cover"] == 0.1
    assert [state[k] for k in ("sqm_mag", "stars", "transparency", "rain", "safe", "mode")] == [
        21.2, 812, 0.15, True, False, "night",
    ]  # fmt: skip

    # A broken rain sensor says nothing about rain.
    async with maker() as db:
        device = await db.get(Device, device_id)
        assert device
        device.last_status = {"rain": {"wet": False, "error": "not_found"}}
        await db.commit()
    assert (await client.get("/api/v1/widget", headers=ha)).json()["rain"] is None

    store: ImageStore = app.state.images
    old = store.product_path(device_id, "20261201", "keogram.jpg", FrameVariant.FULL)
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_bytes(b"\xff\xd8\xffold")
    thumb = store.product_path(device_id, "20261202", "keogram.jpg", FrameVariant.THUMB)
    thumb.parent.mkdir(parents=True, exist_ok=True)
    thumb.write_bytes(b"\xff\xd8\xffthumb")
    # The newest night only: its thumbnail until the full keogram is here.
    r = await client.get("/api/v1/widget/product/keogram.jpg", headers=ha)
    assert r.content == b"\xff\xd8\xffthumb"
    full = store.product_path(device_id, "20261202", "keogram.jpg", FrameVariant.FULL)
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_bytes(b"\xff\xd8\xfffull")
    r = await client.get("/api/v1/widget/product/keogram.jpg", headers=ha)
    assert r.content == b"\xff\xd8\xfffull"
    # Star trails without any file yet; no other product kind.
    r = await client.get("/api/v1/widget/product/startrails.jpg", headers=ha)
    assert r.status_code == 404
    r = await client.get("/api/v1/widget/product/timelapse.jpg", headers=ha)
    assert r.status_code == 400


async def test_a_new_password_ends_the_keys(client: httpx.AsyncClient) -> None:
    """Security review 2026-12-26: a key made by someone who had the account for a moment
    must not outlive the password."""
    device_id, auth = await _camera(client)
    base = f"/api/v1/cameras/{device_id}/widget"
    keys = [
        (await client.post(url, headers=auth)).json()["token"]
        for url in (base, f"{base}?purpose=home_assistant")
    ]
    r = await client.post(
        "/api/v1/account/password",
        json={"current": PASSWORD, "new": "ganz-neues-passwort"},
        headers=auth,
    )
    assert r.status_code == 204
    for key in keys:
        r = await client.get("/api/v1/widget", headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 401
