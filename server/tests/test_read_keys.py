"""Read-only keys for other apps such as bortle (api/read.py, Benjamin 2026-11-28)."""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

import httpx
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_protocol import FrameVariant
from allskyhub_server.api.read import darkness
from allskyhub_server.devices import target
from allskyhub_server.devices.images import ImageStore
from allskyhub_server.models import Device, EventRecord, ReadKey, SkySample
from allskyhub_sky.objects import radec
from tests.fake_device import FakeDevice
from tests.helpers import csrf_from, home_csrf, make_account
from tests.ws_helpers import paired_token

# NORDHEIM, a made-up place.
LAT, LON = 48.30, 4.29


def _sessions(app: FastAPI) -> async_sessionmaker[AsyncSession]:
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    return maker


async def _camera(
    app: FastAPI, client: httpx.AsyncClient, status: dict[str, Any] | None = None
) -> str:
    dev = FakeDevice()
    await paired_token(client, dev)
    async with _sessions(app)() as db:
        device = await db.get(Device, dev.device_id)
        assert device
        device.name = "Gartensternwarte"
        device.last_status = status
        await db.commit()
    return dev.device_id


async def _new_key(client: httpx.AsyncClient, device_id: str, label: str = "bortle") -> str:
    page = await client.get(f"/cameras/{device_id}")
    assert page.status_code == 200
    r = await client.post(
        f"/cameras/{device_id}/read-keys",
        data={"label": label, "csrf_token": csrf_from(page.text)},
        follow_redirects=True,
    )
    assert r.status_code == 200
    found = re.search(r'value="(ahr_[A-Za-z0-9_-]+)" data-read-key', r.text)
    assert found
    return found[1]


def _bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def _other(client: httpx.AsyncClient) -> httpx.AsyncClient:
    """bortle's server: no session cookies."""
    return httpx.AsyncClient(
        transport=client._transport,  # pyright: ignore[reportPrivateUsage]
        base_url=str(client.base_url),
    )


async def test_create_list_and_revoke(app: FastAPI, client: httpx.AsyncClient) -> None:
    device_id = await _camera(app, client)
    page = (await client.get(f"/cameras/{device_id}")).text
    assert "Für andere Apps freigeben" in page
    # Review of #542: /target reveals the place (altitude and azimuth of any position).
    assert "genauen Standort der Kamera ableiten" in page
    key = await _new_key(client, device_id)
    assert len(key) == 4 + 43
    again = (await client.get(f"/cameras/{device_id}")).text
    assert key not in again  # shown once
    assert "bortle" in again
    assert f"<code>{key[:8]}…</code>" in again
    assert "noch nie benutzt" in again
    async with _sessions(app)() as db:
        stored = (await db.scalars(select(ReadKey))).one()
        assert stored.prefix == key[:8]
        assert stored.label == "bortle"
        assert stored.last_used_at is None

    async with _other(client) as bortle:
        assert (await bortle.get("/api/v1/read/now", headers=_bearer(key))).status_code == 200
        second = await _new_key(client, device_id, "Laptop")  # several keys per camera
        assert (await bortle.get("/api/v1/read/now", headers=_bearer(second))).status_code == 200
        assert (await bortle.get("/api/v1/read/now", headers=_bearer(key))).status_code == 200
        listed = (await client.get(f"/cameras/{device_id}")).text
        assert "zuletzt benutzt" in listed
        assert "Laptop" in listed

        r = await client.post(
            f"/cameras/{device_id}/read-keys/{stored.token_hash.hex()}/revoke",
            data={"csrf_token": csrf_from(listed)},
        )
        assert r.status_code == 303
        gone = await bortle.get("/api/v1/read/now", headers=_bearer(key))
        assert gone.status_code == 401
        assert gone.json() == {"error": "invalid_key"}
        assert (await bortle.get("/api/v1/read/now", headers=_bearer(second))).status_code == 200

    async with _sessions(app)() as db:
        left = (await db.scalars(select(ReadKey))).one()
        assert left.label == "Laptop"
        assert left.last_used_at is not None


async def test_english_page(app: FastAPI, client: httpx.AsyncClient) -> None:
    device_id = await _camera(app, client)
    page = (await client.get(f"/cameras/{device_id}", params={"lang": "en"})).text
    assert "Share with other apps" in page
    assert "Create a key" in page
    assert "Für andere Apps freigeben" not in page


def test_position_plan_matches_the_catalogue() -> None:
    """plan_position for M31's place gives the plan of M31 (devices/target.py)."""
    at = dt.datetime(2026, 11, 28, 21, tzinfo=dt.UTC)
    status: dict[str, Any] = {"settings": {"latitude": LAT, "longitude": LON}}
    m31 = target.find("M31")
    assert m31
    place = radec("M31", at)
    assert place
    by_name = target.plan(m31, status, [], at)
    by_place = target.plan_position(*place, status, [], at)
    assert by_name
    assert by_place
    assert abs(by_name.now.alt - by_place.now.alt) < 1e-6
    assert [h.verdict for h in by_name.hours] == [h.verdict for h in by_place.hours]
    assert target.plan_position(10.0, 41.0, {}, [], at) is None  # no place


async def test_only_the_owner(
    app: FastAPI, client: httpx.AsyncClient, new_client: httpx.AsyncClient
) -> None:
    device_id = await _camera(app, client)
    friend = await make_account(new_client)
    for role in ("viewer", "admin"):
        data = {"email": friend, "role": role, "csrf_token": await home_csrf(client)}
        assert (await client.post(f"/cameras/{device_id}/members", data=data)).status_code == 303
        page = await new_client.get(f"/cameras/{device_id}")
        assert page.status_code == 200
        assert "Für andere Apps freigeben" not in page.text
        r = await new_client.post(
            f"/cameras/{device_id}/read-keys",
            data={"label": "x", "csrf_token": csrf_from(page.text)},
        )
        assert r.status_code == 404, role
    async with _sessions(app)() as db:
        assert await db.scalar(select(func.count()).select_from(ReadKey)) == 0


async def test_only_a_bearer_header(app: FastAPI, client: httpx.AsyncClient) -> None:
    device_id = await _camera(app, client)
    key = await _new_key(client, device_id)
    async with _other(client) as bortle:
        for path in ("/api/v1/read/now", "/api/v1/read/image.jpg", "/api/v1/read/target"):
            missing = await bortle.get(path)
            assert missing.status_code == 401, path
            assert missing.json() == {"error": "missing_key"}
            assert missing.headers["www-authenticate"] == "Bearer"
        query = await bortle.get("/api/v1/read/now", params={"key": key})
        assert query.status_code == 401
        assert query.json() == {"error": "key_in_query"}
        # Even with a good header: the key must not be in the address.
        both = await bortle.get("/api/v1/read/now", params={"token": key}, headers=_bearer(key))
        assert both.status_code == 401
        assert both.json() == {"error": "key_in_query"}
        # Review of #542: a repeated name hid the key from query_params.values().
        twice = await bortle.get(f"/api/v1/read/now?x={key}&x=1", headers=_bearer(key))
        assert twice.json() == {"error": "key_in_query"}
        in_name = await bortle.get(f"/api/v1/read/now?{key}=1", headers=_bearer(key))
        assert in_name.json() == {"error": "key_in_query"}
        basic = await bortle.get("/api/v1/read/now", headers={"Authorization": f"Basic {key}"})
        assert basic.json() == {"error": "missing_key"}
        bare = await bortle.get("/api/v1/read/now", headers=_bearer(key.removeprefix("ahr_")))
        assert bare.json() == {"error": "missing_key"}
        wrong = await bortle.get("/api/v1/read/now", headers=_bearer("ahr_nothing"))
        assert wrong.status_code == 401
        assert wrong.json() == {"error": "invalid_key"}
        # The session of the owner is no key either.
        assert (await client.get("/api/v1/read/now")).status_code == 401


async def test_rate_limited_per_key(app: FastAPI, client: httpx.AsyncClient) -> None:
    device_id = await _camera(app, client)
    key = await _new_key(client, device_id)
    async with _other(client) as bortle:
        for _ in range(60):
            assert (await bortle.get("/api/v1/read/now", headers=_bearer(key))).status_code == 200
        over = await bortle.get("/api/v1/read/now", headers=_bearer(key))
        assert over.status_code == 429
        assert over.json() == {"error": "too_often"}
        assert int(over.headers["retry-after"]) >= 1


async def test_images_have_their_own_limit(app: FastAPI, client: httpx.AsyncClient) -> None:
    """Review of #542: a full image is up to 8 MB; a leaked key must not pull gigabytes."""

    device_id = await _camera(app, client)
    key = await _new_key(client, device_id)
    store: ImageStore = app.state.images
    latest = store.path(device_id, FrameVariant.THUMB)
    latest.parent.mkdir(parents=True, exist_ok=True)
    latest.write_bytes(b"\xff\xd8thumb")
    async with _other(client) as bortle:
        for _ in range(3):
            got = await bortle.get("/api/v1/read/image.jpg", headers=_bearer(key))
            assert got.status_code == 200
        over = await bortle.get("/api/v1/read/image.jpg", headers=_bearer(key))
        assert over.status_code == 429
        assert over.json() == {"error": "too_often"}


async def test_unknown_values_are_null(app: FastAPI, client: httpx.AsyncClient) -> None:
    device_id = await _camera(app, client)
    key = await _new_key(client, device_id)
    async with _other(client) as bortle:
        r = await bortle.get("/api/v1/read/now", headers=_bearer(key))
        assert r.status_code == 200
        assert r.headers["cache-control"] == "no-store"
        body = r.json()
        assert body["name"] == "Gartensternwarte"
        assert body["image_url"].endswith("/api/v1/read/image.jpg")
        for name in ("image_at", "image_age_s", "sky_at", "cloud_cover", "cloud_map", "sqm_mag",
                     "allsky_star_hfr_px", "environment"):  # fmt: skip
            assert body[name] is None, name
        assert body["cloud_trend"] == []
        assert body["lightning"] == {
            "events_30min": 0, "last_event_at": None, "sensor_strikes_30min": None,
            "sensor_nearest_km": None, "sensor_last_strike_at": None,
        }  # fmt: skip
        layout = body["cloud_map_layout"]
        assert layout["cells"] == 24
        assert layout["bands_deg"] == [[15, 40], [40, 65], [65, 90]]
        assert layout["index"] == "8*band + sector"
        image = await bortle.get("/api/v1/read/image.jpg", headers=_bearer(key))
        assert image.status_code == 404
        assert image.json() == {"error": "no_image"}
        target = await bortle.get(
            "/api/v1/read/target", params={"ra": "10", "dec": "41"}, headers=_bearer(key)
        )
        assert target.status_code == 409
        assert target.json() == {"error": "no_location"}


async def test_now_with_values(app: FastAPI, client: httpx.AsyncClient) -> None:
    now = dt.datetime.now(dt.UTC).replace(microsecond=0)
    cloud_map: list[float | None] = [0.1] * 24
    cloud_map[3] = None
    status: dict[str, Any] = {
        "settings": {"latitude": LAT, "longitude": LON},
        "sky": {"at": (now - dt.timedelta(minutes=2)).isoformat(), "cloud_cover": 0.12,
                "cloud_map": cloud_map, "sqm_mag": 20.8, "hfr": 1.9},
        "env": {"at": now.isoformat(), "temperature_c": 3.2, "humidity_pct": 81.0,
                "pressure_hpa": 1012.0, "dewpoint_c": 0.2, "error": None},
        "lightning_sensor": {"at": now.isoformat(), "strikes_30min": 4, "nearest_km": 12.0,
                             "last_strike_at": now.isoformat(), "error": None},
    }  # fmt: skip
    device_id = await _camera(app, client, status)
    store: ImageStore = app.state.images
    path = store.path(device_id, FrameVariant.THUMB)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xd8thumb")
    async with _sessions(app)() as db:
        device = await db.get(Device, device_id)
        assert device
        device.latest_thumb_at = now - dt.timedelta(seconds=30)
        for minutes, cover in ((50, 0.9), (25, 0.6), (10, None), (5, 0.2)):
            at = now - dt.timedelta(minutes=minutes)
            db.add(SkySample(device_id=device_id, night_id="20261128", at=at, cloud_cover=cover))
        for minutes, label in ((40, None), (20, None), (8, "false_positive"), (6, None)):
            start = now - dt.timedelta(minutes=minutes)
            db.add(EventRecord(device_id=device_id, event_id=f"e{minutes}", night_id="20261128",
                               kind="lightning", start=start, end=start, confidence=0.9,
                               has_image=False, data={}, label=label))  # fmt: skip
        db.add(EventRecord(device_id=device_id, event_id="m1", night_id="20261128",
                           kind="meteor", start=now, end=now, confidence=0.9, has_image=False,
                           data={}))  # fmt: skip
        await db.commit()
    key = await _new_key(client, device_id)
    async with _other(client) as bortle:
        body = (await bortle.get("/api/v1/read/now", headers=_bearer(key))).json()
        assert body["cloud_cover"] == 0.12
        assert body["cloud_map"][3] is None
        assert body["cloud_map"][0] == 0.1
        assert body["sqm_mag"] == 20.8
        assert body["allsky_star_hfr_px"] == 1.9
        assert 25 <= body["image_age_s"] <= 60
        assert body["environment"]["humidity_pct"] == 81.0
        assert body["environment"]["dewpoint_c"] == 0.2
        # Only the last 30 minutes, oldest first, without unknown values.
        assert [p["cloud_cover"] for p in body["cloud_trend"]] == [0.6, 0.2]
        lightning = body["lightning"]
        assert lightning["events_30min"] == 2  # not the false positive, not 40 min ago
        assert dt.datetime.fromisoformat(lightning["last_event_at"]) == now - dt.timedelta(
            minutes=6
        )
        assert lightning["sensor_strikes_30min"] == 4
        assert lightning["sensor_nearest_km"] == 12.0

        image = await bortle.get("/api/v1/read/image.jpg", headers=_bearer(key))
        assert image.status_code == 200
        assert image.content == b"\xff\xd8thumb"  # no full image: the thumbnail
        assert image.headers["cache-control"] == "private, max-age=60"
        full = store.path(device_id, FrameVariant.FULL)
        full.write_bytes(b"\xff\xd8full")
        image = await bortle.get("/api/v1/read/image.jpg", headers=_bearer(key))
        assert image.content == b"\xff\xd8full"

    # Old measurements are not given as current.
    async with _sessions(app)() as db:
        device = await db.get(Device, device_id)
        assert device
        old = (now - dt.timedelta(hours=2)).isoformat()
        device.last_status = {**status, "sky": {**status["sky"], "at": old},
                              "env": {**status["env"], "at": old}}  # fmt: skip
        await db.commit()
    async with _other(client) as bortle:
        body = (await bortle.get("/api/v1/read/now", headers=_bearer(key))).json()
        assert body["sky_at"] is not None
        assert body["cloud_cover"] is None
        assert body["cloud_map"] is None
        assert body["environment"] is None


async def test_target(app: FastAPI, client: httpx.AsyncClient) -> None:
    now = dt.datetime.now(dt.UTC)
    status: dict[str, Any] = {
        "settings": {"latitude": LAT, "longitude": LON, "timezone": "Europe/Berlin"},
        "sky": {"at": now.isoformat(), "cloud_cover": 0.4, "cloud_map": [0.05] * 24},
    }
    device_id = await _camera(app, client, status)
    key = await _new_key(client, device_id)
    async with _other(client) as bortle:
        for ra, dec in (("-1", "0"), ("360.5", "0"), ("10", "91"), ("10", "-90.1"),
                        ("x", "0"), ("nan", "0"), (None, "10")):  # fmt: skip
            params = {k: v for k, v in (("ra", ra), ("dec", dec)) if v is not None}
            r = await bortle.get("/api/v1/read/target", params=params, headers=_bearer(key))
            assert r.status_code == 400, (ra, dec)
            assert r.json() == {"error": "invalid_position"}
        # The celestial pole stands at the place's latitude, always above 20°.
        r = await bortle.get(
            "/api/v1/read/target", params={"ra": "0", "dec": "90"}, headers=_bearer(key)
        )
        assert r.status_code == 200
        assert r.headers["cache-control"] == "no-store"
        body = r.json()
        assert abs(body["now"]["alt"] - LAT) < 1.0
        assert body["now"]["cloud_cover"] == 0.05
        assert body["now"]["cloud_source"] == "direction"
        assert body["now"]["darkness"] in ("day", "civil", "nautical", "astronomical", "night")
        assert 0 <= body["now"]["moon"]["illumination"] <= 1
        assert len(body["hours"]) == 12
        hour = body["hours"][0]
        assert hour["clouds_forecast_pct"] in (5, None)
        assert abs(hour["alt"] - LAT) < 1.0
        assert hour["verdict"] in ("clear", "bright")
        assert body["tz"] == "Europe/Berlin"


def test_darkness() -> None:
    assert darkness(10) == "day"
    assert darkness(-3) == "civil"
    assert darkness(-8) == "nautical"
    assert darkness(-15) == "astronomical"
    assert darkness(-30) == "night"


async def test_unpairing_deletes_keys(app: FastAPI, client: httpx.AsyncClient) -> None:
    device_id = await _camera(app, client)
    key = await _new_key(client, device_id)
    page = await client.get(f"/cameras/{device_id}")
    r = await client.post(f"/cameras/{device_id}/remove", data={"csrf_token": csrf_from(page.text)})
    assert r.status_code == 303
    async with _sessions(app)() as db:
        assert await db.scalar(select(func.count()).select_from(ReadKey)) == 0
    async with _other(client) as bortle:
        r = await bortle.get("/api/v1/read/now", headers=_bearer(key))
        assert r.status_code == 401
        assert r.json() == {"error": "invalid_key"}
