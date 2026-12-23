"""The night archive (roadmap N13): devices/night_archive.py and the gallery pages."""

from __future__ import annotations

import datetime as dt
import io
import json
import uuid
import zipfile
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_protocol import EventVariant, FrameVariant
from allskyhub_server import maintenance
from allskyhub_server.devices import labels, night_archive, sharing
from allskyhub_server.devices.images import ImageStore
from allskyhub_server.devices.night_archive import Night
from allskyhub_server.models import (
    CameraMember,
    Device,
    EstimatedNight,
    EventRecord,
    Frame,
    NightFavorite,
    NightNote,
    NightStat,
    Product,
    SkySample,
    User,
)
from allskyhub_server.settings import Settings
from tests.fake_device import FakeDevice
from tests.helpers import csrf_from, make_account
from tests.ws_helpers import JPEG, paired_token

NIGHT, OTHER = "20261109", "20261110"  # around the new moon
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"v" * 700_000


def _maker(app: FastAPI) -> async_sessionmaker[AsyncSession]:
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    return maker


async def _camera(client: httpx.AsyncClient) -> str:
    dev = FakeDevice()
    await paired_token(client, dev)
    return dev.device_id


async def _fill(app: FastAPI, device_id: str, night_id: str) -> None:
    """Three frames (the second with the most stars), three products, a meteor."""
    store: ImageStore = app.state.images
    start = dt.datetime.strptime(night_id, "%Y%m%d").replace(hour=21, tzinfo=dt.UTC)
    async with _maker(app)() as db:
        for i, stars in enumerate((100, 400, 200)):
            at = start + dt.timedelta(minutes=i)
            for variant in (FrameVariant.THUMB, FrameVariant.FULL):
                store.save_frame(device_id, night_id, f"{i}.jpg", variant, JPEG, latest=False)
            db.add(
                Frame(device_id=device_id, night_id=night_id, name=f"{i}.jpg", captured_at=at,
                      mode="night", exposure_us=1, gain=1, mean=0.1, sun_elevation=-30,
                      has_full=True, has_thumb=True)
            )  # fmt: skip
            db.add(SkySample(device_id=device_id, night_id=night_id, at=at, cloud_cover=0.1,
                             sqm_mag=21.0, stars=stars))  # fmt: skip
        for kind, name, content, data in (
            ("keogram", "keogram.jpg", "image/jpeg", JPEG),
            ("startrails", "startrails.jpg", "image/jpeg", JPEG),
            ("timelapse", "timelapse.mp4", "video/mp4", MP4),
            ("panorama", "panorama.mp4", "video/mp4", MP4),
        ):
            for variant in (FrameVariant.THUMB, FrameVariant.FULL):
                path = store.product_path(device_id, night_id, name, variant)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            db.add(Product(device_id=device_id, night_id=night_id, kind=kind, name=name,
                           content_type=content, size=len(data), thumbnail=True, has_full=True,
                           has_thumb=True, full_at=dt.datetime.now(dt.UTC)))  # fmt: skip
        store.save_event(device_id, night_id, f"m{night_id}", EventVariant.THUMB, JPEG)
        db.add(EventRecord(device_id=device_id, event_id=f"m{night_id}", night_id=night_id,
                           kind="meteor", start=start, end=start, confidence=0.9,
                           has_image=True, data={}, has_thumb=True))  # fmt: skip
        db.add(NightStat(device_id=device_id, night_id=night_id, clear_hours=5.5, best_sqm=21.2,
                         meteors=12, showers={"Leoniden": 7, "sporadisch": 5}))  # fmt: skip
        await db.commit()


def test_search_and_sort() -> None:
    nights = [
        Night("20261109", clear_hours=5.0, best_sqm=21.3, meteors=3),
        Night("20261124", clear_hours=8.0, best_sqm=19.0, meteors=20),  # full moon
        Night("20261110", clear_hours=1.0, meteors=20),
        Night("20261111"),
    ]

    def ids(*args: Any, **kw: Any) -> list[str]:
        return [n.night_id[4:] for n in night_archive.search(nights, *args, **kw)]

    assert ids([]) == ["1124", "1111", "1110", "1109"]
    assert ids(["klar"]) == ["1124", "1109"]
    assert ids(["klar", "mond"]) == ["1109"]
    assert ids(["meteore"], sort="klar") == ["1124", "1110"]
    assert ids([], sort="dunkel")[0] == "1109"
    assert ids([], 6) == ["1124"]
    assert ids(["unknown"], sort="nonsense") == ids([])


def test_levels() -> None:
    levels = [Night("20261109", clear_hours=h).level for h in (None, 0.0, 1.0, 2.0, 6.0)]
    assert levels == ["unknown", "cloudy", "short", "clear", "long"]


async def test_nights_come_from_every_source(app: FastAPI, client: httpx.AsyncClient) -> None:
    device_id = await _camera(client)
    async with _maker(app)() as db:
        user_id = await db.scalar(select(Device.owner_id).where(Device.id == device_id))
        assert user_id
        for day in range(1, 21):
            db.add(NightStat(device_id=device_id, night_id=f"202609{day:02d}", clear_hours=3.0,
                             best_sqm=18 + day / 10, meteors=0, showers={}))  # fmt: skip
        db.add(EstimatedNight(device_id=device_id, night_id="20260801", clear_hours=4.0,
                              method="timelapse"))  # fmt: skip
        db.add(EstimatedNight(device_id=device_id, night_id="20260901", clear_hours=9.0,
                              method="timelapse"))  # fmt: skip
        # Last night: measured, but not in the statistics yet.
        for i in range(13):
            at = dt.datetime(2026, 10, 1, 20, tzinfo=dt.UTC) + dt.timedelta(minutes=10 * i)
            db.add(SkySample(device_id=device_id, night_id="20261001", at=at, cloud_cover=0.0))
        await db.commit()
        found = {n.night_id: n for n in await night_archive.nights(db, device_id, user_id)}
    assert len(found) == 22
    assert (found["20260801"].clear_hours, found["20260801"].estimated) == (4.0, True)
    assert (found["20260901"].clear_hours, found["20260901"].estimated) == (3.0, False)
    assert found["20261001"].clear_hours == pytest.approx(2.0)
    # The darkest tenth of the camera's own nights, although no value is really dark.
    assert sorted(k for k, n in found.items() if n.darkest) == ["20260919", "20260920"]


async def test_a_star_keeps_the_nights_pictures(
    app: FastAPI, settings: Settings, client: httpx.AsyncClient
) -> None:
    device_id = await _camera(client)
    store: ImageStore = app.state.images
    for night_id in (NIGHT, OTHER):
        await _fill(app, device_id, night_id)
    page = (await client.get(f"/cameras/{device_id}/nights/{NIGHT}")).text
    data = {"csrf_token": csrf_from(page), "on": "true"}
    url = f"/cameras/{device_id}/nights/{NIGHT}/stern"
    r = await client.post(url, data=data, headers={"HX-Request": "true"})
    assert "★" in r.text
    async with _maker(app)() as db:
        starred = await night_archive.favorite(db, device_id, NIGHT)
        assert starred
        assert starred.picture == "1.jpg"  # the most stars
    # Long after everything has expired, also for a camera with Plus.
    later = dt.datetime.now(dt.UTC) + dt.timedelta(days=800)
    async with _maker(app)() as db:
        await maintenance.purge(db, store, settings, now=later)
        products = await db.execute(select(Product.night_id, Product.name, Product.has_full))
        assert sorted(tuple(p) for p in products) == [
            (NIGHT, "keogram.jpg", True), (NIGHT, "startrails.jpg", True),
            (NIGHT, "timelapse.mp4", True),
        ]  # fmt: skip
        frames = await db.execute(select(Frame.night_id, Frame.name, Frame.has_full))
        assert [tuple(f) for f in frames] == [(NIGHT, "1.jpg", True)]
    full = FrameVariant.FULL
    assert store.product_path(device_id, NIGHT, "timelapse.mp4", full).read_bytes() == MP4
    assert store.frame_path(device_id, NIGHT, "1.jpg", full).is_file()
    assert not store.product_path(device_id, NIGHT, "panorama.mp4", full).exists()
    assert not (store.root / device_id / OTHER).exists()
    # Without the star they go at the next clean-up.
    async with _maker(app)() as db:
        await night_archive.star(db, app.state.connections, device_id, NIGHT, on=False)
        await maintenance.purge(db, store, settings, now=later)
        assert (await db.scalars(select(Product))).all() == []
    assert not (store.root / device_id / NIGHT).exists()


async def test_a_night_without_pictures_keeps_its_numbers(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    device_id = await _camera(client)
    async with _maker(app)() as db:
        db.add(NightStat(device_id=device_id, night_id=NIGHT, clear_hours=5.5, meteors=4,
                         showers={}))  # fmt: skip
        await db.commit()
    page = (await client.get(f"/cameras/{device_id}/nights/{NIGHT}")).text
    assert "Die Bilder dieser Nacht sind abgelaufen" in page
    assert "5,5 Stunden klar" in page
    assert "4 Meteore" in page
    unknown = (await client.get(f"/cameras/{device_id}/nights/20270101")).text
    assert "nacht.zip" not in unknown


async def test_a_night_deleted_on_the_camera_goes_star_or_not(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    device_id = await _camera(client)
    await _fill(app, device_id, NIGHT)
    store: ImageStore = app.state.images
    async with _maker(app)() as db:
        await night_archive.star(db, app.state.connections, device_id, NIGHT, on=True)
        await labels.delete_night(db, store, device_id, NIGHT)
        assert await night_archive.favorite(db, device_id, NIGHT) is None
    assert not (store.root / device_id / NIGHT).exists()


async def test_star_limit(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(night_archive, "MAX_FAVORITES", 1)
    device_id = await _camera(client)
    for night_id in (NIGHT, OTHER):
        await _fill(app, device_id, night_id)
    base = f"/cameras/{device_id}/nights"
    data = {"csrf_token": csrf_from((await client.get(f"{base}/{NIGHT}")).text), "on": "true"}
    assert (await client.post(f"{base}/{NIGHT}/stern", data=data)).status_code == 303
    assert (await client.post(f"{base}/{NIGHT}/stern", data=data)).status_code == 303  # again
    r = await client.post(f"{base}/{OTHER}/stern", data=data, headers={"HX-Request": "true"})
    assert "Mehr als 1 Favoriten" in r.text
    assert "☆" in r.text
    assert (await client.post(f"{base}/{OTHER}/stern", data=data)).status_code == 409
    assert (await client.post(f"{base}/20270101/stern", data=data)).status_code == 404


class _Registry:
    """Stands in for the camera's connection: what was asked for."""

    def __init__(self, online: bool = True) -> None:
        self.online = online
        self.asked: list[str] = []

    def is_online(self, device_id: str) -> bool:
        return self.online

    def is_pending(self, device_id: str, night_id: str, name: str, *_: object) -> bool:
        return name in self.asked

    async def request_product(self, device_id: str, night_id: str, name: str, _: object) -> bool:
        self.asked.append(name)
        return True

    request_upload = request_product


async def test_missing_pictures_are_fetched_once(app: FastAPI, client: httpx.AsyncClient) -> None:
    device_id = await _camera(client)
    await _fill(app, device_id, NIGHT)
    async with _maker(app)() as db:
        await db.execute(update(Product).values(has_full=False))
        await db.execute(update(Frame).values(has_full=False))
        await db.commit()
        registry: Any = _Registry(online=False)
        await night_archive.star(db, registry, device_id, NIGHT, on=True)
        assert registry.asked == []
        registry.online = True
        for _ in range(2):
            await night_archive.fetch_missing(db, registry, device_id, NIGHT)
    assert registry.asked == ["keogram.jpg", "startrails.jpg", "timelapse.mp4", "1.jpg"]


async def test_gallery_filters_and_calendar(app: FastAPI, client: httpx.AsyncClient) -> None:
    device_id = await _camera(client)
    await _fill(app, device_id, NIGHT)
    async with _maker(app)() as db:
        db.add(NightStat(device_id=device_id, night_id="20261110", clear_hours=0.0, meteors=0,
                         showers={}))  # fmt: skip
        db.add(NightStat(device_id=device_id, night_id="20250315", clear_hours=7.0, meteors=0,
                         showers={}))  # fmt: skip
        await db.commit()
    url = f"/cameras/{device_id}/gallery"
    page = (await client.get(url)).text
    assert "2 von 2 Nächten" in page  # the newest year
    assert "5,5 Std. klar · 12 Meteore (Leoniden) · 21,2 mag · Mond" in page
    assert f'<a class="clear" href="/cameras/{device_id}/nights/{NIGHT}"' in page
    page = (await client.get(url, params={"f": ["klar", "nope"], "jahr": "2026"})).text
    assert "1 von 2 Nächten" in page
    assert "clear hit" in page
    page = (await client.get(url, params={"jahr": "alle", "klar": 6})).text
    assert "1 von 3 Nächten" in page
    assert "Bilder abgelaufen" in page
    assert "Keine Nacht passt" in (await client.get(url, params={"f": "polarlicht"})).text
    english = (await client.get(url, params={"lang": "en"})).text
    assert "12 meteors (Leonids)" in english
    for bad in ({"jahr": "20x6"}, {"klar": "-1"}, {"zeige": "0"}):
        assert (await client.get(url, params=bad)).status_code in (400, 422)


async def test_notes_are_private_and_go_with_the_share(
    app: FastAPI, client: httpx.AsyncClient, new_client: httpx.AsyncClient
) -> None:
    device_id = await _camera(client)
    await _fill(app, device_id, NIGHT)
    email = await make_account(new_client)
    async with _maker(app)() as db:
        guest = await db.scalar(select(User.id).where(User.email == email))
        assert guest
        db.add(CameraMember(device_id=device_id, user_id=guest, role="viewer"))
        await db.commit()
    url = f"/cameras/{device_id}/nights/{NIGHT}"

    async def write(who: httpx.AsyncClient, text: str) -> None:
        csrf = csrf_from((await who.get(url)).text)
        r = await who.post(f"{url}/notiz", data={"csrf_token": csrf, "text": text})
        assert r.status_code == 303

    await write(client, "  <b>Leoniden</b> mit den Kindern ")
    await write(new_client, "Gastnotiz")
    mine, theirs = (await client.get(url)).text, (await new_client.get(url)).text
    assert "&lt;b&gt;Leoniden&lt;/b&gt; mit den Kindern</textarea>" in mine
    assert "Gastnotiz" not in mine
    assert "Leoniden" not in theirs
    gallery = await client.get(f"/cameras/{device_id}/gallery", params={"f": "notiz"})
    assert "1 von 1 Nacht" in gallery.text
    # A viewer sees stars but sets none: they cost the hub's space.
    assert "/stern" not in theirs
    csrf = csrf_from(theirs)
    r = await new_client.post(f"{url}/stern", data={"csrf_token": csrf, "on": "true"})
    assert r.status_code == 404
    await write(client, " ")
    async with _maker(app)() as db:
        assert [n.text for n in await db.scalars(select(NightNote))] == ["Gastnotiz"]
        await sharing.remove(db, device_id, guest)
        await db.commit()
        assert (await db.scalars(select(NightNote))).all() == []


async def test_a_whole_night_as_zip(
    app: FastAPI, client: httpx.AsyncClient, new_client: httpx.AsyncClient
) -> None:
    device_id = await _camera(client)
    await _fill(app, device_id, NIGHT)
    async with _maker(app)() as db:
        owner = await db.scalar(select(Device.owner_id).where(Device.id == device_id))
        assert owner
        await night_archive.write_note(db, device_id, NIGHT, owner, "Schön!")
    # The clean-up took a file between the listing and the reading.
    store: ImageStore = app.state.images
    store.frame_path(device_id, NIGHT, "2.jpg", FrameVariant.FULL).unlink()
    url = f"/cameras/{device_id}/nights/{NIGHT}/nacht.zip"
    r = await client.get(url)
    assert r.headers["content-type"] == "application/zip"
    assert r.headers["content-disposition"] == f'attachment; filename="allskyhub-{NIGHT}.zip"'
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        assert z.testzip() is None
        names = set(z.namelist())
        assert {"keogram.jpg", "timelapse.mp4", "bilder/gross/1.jpg", "bilder/vorschau/2.jpg",
                f"ereignisse/meteor-m{NIGHT}.jpg", "notiz.txt"} <= names  # fmt: skip
        assert "bilder/gross/2.jpg" not in names
        assert z.read("timelapse.mp4") == MP4
        assert z.read("notiz.txt").decode() == "Schön!\n"
        rows = z.read("messwerte.csv").decode().splitlines()
        assert rows[0].startswith("zeit,bewoelkung")
        assert len(rows) == 4
        assert json.loads(z.read("nacht.json"))["meteore"] == 12
    assert (await new_client.get(url)).status_code in (303, 401)
    await make_account(new_client)
    assert (await new_client.get(url)).status_code == 404
    for _ in range(9):
        await client.get(url)
    assert (await client.get(url)).status_code == 429


async def test_favorites_and_notes_go_with_the_camera(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    device_id = await _camera(client)
    await _fill(app, device_id, NIGHT)
    async with _maker(app)() as db:
        await night_archive.star(db, app.state.connections, device_id, NIGHT, on=True)
        owner = await db.scalar(select(Device.owner_id).where(Device.id == device_id))
        assert isinstance(owner, uuid.UUID)
        await night_archive.write_note(db, device_id, NIGHT, owner, "weg damit")
        user = await db.get(User, owner)
        await db.delete(user)
        device = await db.get(Device, device_id)
        if device is not None:
            await db.delete(device)
        await db.commit()
        assert (await db.scalars(select(NightNote))).all() == []
        assert (await db.scalars(select(NightFavorite))).all() == []
