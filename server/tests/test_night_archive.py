"""The night archive (roadmap N13): devices/night_archive.py and the gallery pages."""

from __future__ import annotations

import asyncio
import datetime as dt
import io
import json
import zipfile
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_protocol import EventVariant, FrameVariant
from allskyhub_server import maintenance
from allskyhub_server.devices import labels, night_archive, public, retention, sharing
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
from tests.helpers import PASSWORD, csrf_from, make_account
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
        await night_archive.star(db, device_id, NIGHT, on=False)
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
        await night_archive.star(db, device_id, NIGHT, on=True)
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

    def __init__(self) -> None:
        self.online = True
        self.pending: set[str] = set()
        self.asked: list[tuple[str, str]] = []

    def is_online(self, device_id: str) -> bool:
        return self.online

    def is_pending(self, device_id: str, night_id: str, name: str, *_: object) -> bool:
        return name in self.pending

    async def request_product(self, device_id: str, night_id: str, name: str, _: object) -> bool:
        self.asked.append((night_id, name))
        return True

    request_upload = request_product

    def nights(self) -> list[str]:
        found = sorted({n for n, _ in self.asked})
        self.asked.clear()
        return found


async def test_missing_pictures_one_night_at_a_time(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    device_id = await _camera(client)
    registry: Any = _Registry()
    fetch = night_archive.StarFetch(_maker(app), registry)
    now = dt.datetime.now(dt.UTC)
    quarter = dt.timedelta(minutes=15)
    async with _maker(app)() as db:
        for night_id in (NIGHT, OTHER, "20261111"):
            await _fill(app, device_id, night_id)
            await night_archive.star(db, device_id, night_id, on=True)
        await db.execute(update(Product).values(has_full=False))
        await db.execute(update(Frame).values(has_full=False))
        # Nothing is left to get for the third.
        await db.execute(
            update(Product).where(Product.night_id == "20261111").values(has_full=True)
        )
        await db.execute(update(Frame).where(Frame.night_id == "20261111").values(has_full=True))
        await db.commit()
    registry.online = False
    await fetch.round_once(now)
    assert registry.asked == []
    registry.online = True
    registry.pending = {"startrails.jpg"}
    await fetch.round_once(now)
    assert registry.asked == [
        (NIGHT, "keogram.jpg"), (NIGHT, "timelapse.mp4"), (NIGHT, "1.jpg"),
    ]  # fmt: skip
    registry.nights()
    async with _maker(app)() as db:  # another star a moment later does not add to it
        await fetch.next(db, device_id, now + dt.timedelta(minutes=1))
    assert registry.asked == []
    # A night the camera cannot complete any more does not hold up the others.
    seen: list[list[str]] = []
    for i in range(1, 5):
        await fetch.round_once(now + i * quarter)
        seen.append(registry.nights())
    assert seen == [[OTHER], [NIGHT], [OTHER], [NIGHT]]
    await fetch.round_once(now + night_archive.FETCH_FOR + quarter)
    assert registry.asked == []


async def test_the_best_picture_is_chosen_again_after_the_night(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    device_id = await _camera(client)
    registry: Any = _Registry()
    fetch = night_archive.StarFetch(_maker(app), registry)
    evening = dt.datetime(2026, 11, 9, 20, tzinfo=dt.UTC)
    async with _maker(app)() as db:
        db.add(NightFavorite(device_id=device_id, night_id=NIGHT, created_at=evening))
        await db.commit()
    await _fill(app, device_id, NIGHT)
    for hours, picture in ((6, None), (30, "1.jpg")):
        await fetch.round_once(evening + dt.timedelta(hours=hours))
        async with _maker(app)() as db:
            found = await night_archive.favorite(db, device_id, NIGHT)
            assert found
            assert found.picture == picture


async def test_clean_up_while_a_star_changes(
    app: FastAPI, settings: Settings, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Files and rows are decided together: a star set or taken away while the clean-up
    deletes files leaves neither a file without a row nor a row without its file."""
    device_id = await _camera(client)
    store: ImageStore = app.state.images
    for night_id in (NIGHT, OTHER):
        await _fill(app, device_id, night_id)
    maker = _maker(app)
    async with maker() as db:
        await night_archive.star(db, device_id, OTHER, on=True)
    changed: list[str] = []
    delete_frame, delete_product = store.delete_frame, store.delete_product

    def frame_too(*args: Any) -> None:
        changed.append("frame")
        delete_frame(*args)

    def product_too(*args: Any) -> None:
        changed.append("product")
        delete_product(*args)

    monkeypatch.setattr(store, "delete_frame", frame_too)
    monkeypatch.setattr(store, "delete_product", product_too)
    real = asyncio.to_thread

    async def meanwhile(function: Any, *args: Any) -> Any:
        """Before the first file goes, someone swaps the stars."""
        if not changed and function in (frame_too, product_too):
            async with maker() as other:
                await night_archive.star(other, device_id, OTHER, on=False)
                await night_archive.star(other, device_id, NIGHT, on=True)
        return await real(function, *args)

    monkeypatch.setattr(asyncio, "to_thread", meanwhile)
    later = dt.datetime.now(dt.UTC) + dt.timedelta(days=60)
    async with maker() as db:
        await maintenance.purge(db, store, settings, now=later)
    assert changed
    on_disk = {p for p in (store.root / device_id).rglob("*") if p.is_file()}
    known: set[Any] = set()
    async with maker() as db:
        for f in await db.scalars(select(Frame)):
            for variant, held in (
                (FrameVariant.FULL, f.has_full),
                (FrameVariant.THUMB, f.has_thumb),
            ):
                if held:
                    known.add(store.frame_path(device_id, f.night_id, f.name, variant))
        for p in await db.scalars(select(Product)):
            for variant, held in (
                (FrameVariant.FULL, p.has_full),
                (FrameVariant.THUMB, p.has_thumb),
            ):
                if held:
                    known.add(store.product_path(device_id, p.night_id, p.name, variant))
        for e in await db.scalars(select(EventRecord)):
            known.add(store.event_path(device_id, e.night_id, e.event_id, EventVariant.THUMB))
    assert on_disk == known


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


async def test_a_download_holds_no_database_connection(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    device_id = await _camera(client)
    await _fill(app, device_id, NIGHT)
    busy: list[int] = []
    zipped = night_archive.zipped

    def watched(content: night_archive.Bundle) -> Iterator[bytes]:
        for block in zipped(content):
            busy.append(app.state.engine.pool.checkedout())
            yield block

    before = app.state.engine.pool.checkedout()
    monkeypatch.setattr(night_archive, "zipped", watched)
    r = await client.get(f"/cameras/{device_id}/nights/{NIGHT}/nacht.zip")
    assert r.status_code == 200
    assert busy
    assert max(busy) <= before


@pytest.mark.parametrize("how", ["camera", "account"])
async def test_stars_and_notes_go_with_the_pairing(
    app: FastAPI, client: httpx.AsyncClient, how: str
) -> None:
    """Removing a camera keeps its row for a later owner, who must see nothing of this."""
    device_id = await _camera(client)
    await _fill(app, device_id, NIGHT)
    async with _maker(app)() as db:
        await night_archive.star(db, device_id, NIGHT, on=True)
        owner = await db.scalar(select(Device.owner_id).where(Device.id == device_id))
        assert owner
        await night_archive.write_note(db, device_id, NIGHT, owner, "weg damit")
    csrf = csrf_from((await client.get("/account")).text)
    if how == "camera":
        r = await client.post(f"/cameras/{device_id}/remove", data={"csrf_token": csrf})
    else:
        data = {"csrf_token": csrf, "current": PASSWORD, "confirm": "true"}
        r = await client.post("/account/delete", data=data)
    assert r.status_code == 303
    async with _maker(app)() as db:
        assert await db.get(Device, device_id) is not None
        assert (await db.scalars(select(NightNote))).all() == []
        assert (await db.scalars(select(NightFavorite))).all() == []


@pytest.mark.parametrize("plus", [False, True])
async def test_a_star_does_not_keep_a_night_public(
    app: FastAPI, client: httpx.AsyncClient, new_client: httpx.AsyncClient, plus: bool
) -> None:
    """On the public page a night ends with the camera's usual time, on every way to it:
    after 30 days, with Plus after a year (videos after 7 and 90)."""
    device_id = await _camera(client)
    now = dt.datetime.now(dt.UTC)
    ages = {60: "20261001", 5: OTHER}
    async with _maker(app)() as db:
        for age, night_id in ages.items():
            await _fill(app, device_id, night_id)
            await night_archive.star(db, device_id, night_id, on=True)
            arrived = now - dt.timedelta(days=age)
            for model in (Frame, Product):
                await db.execute(
                    update(model).where(model.night_id == night_id).values(created_at=arrived)
                )
            await db.execute(
                update(Product).where(Product.night_id == night_id).values(full_at=arrived)
            )
        device = await db.get(Device, device_id)
        assert device
        device.plus_gift = plus
        device.public_slug = "garten"
        device.public_profile = public.PublicProfile(
            sections=public.PublicSections(live=True, loop=True, archive=True, events=False)
        ).model_dump()
        await db.commit()
    page = (await new_client.get("/sky/garten")).text
    app_page = (await new_client.get("/api/v1/public/cameras/garten")).json()
    for age, night_id in ages.items():
        visible = plus or age < 30
        assert (f"/nights/{night_id}" in page) is visible
        assert (night_id in app_page["nights"]) is visible
        base = "/sky/garten"
        for path in (
            f"{base}/products/{night_id}/keogram.jpg",
            f"{base}/products/{night_id}/keogram.jpg?full=true",
            f"{base}/frames/{night_id}/1.jpg",
            f"{base}/nights/{night_id}/timelapse.mp4",
        ):
            r = await new_client.get(path)
            assert r.status_code == (200 if visible else 404), path
        night = (await new_client.get(f"{base}/nights/{night_id}")).text
        assert ("keogram.jpg" in night) is visible
        assert ("/frames/" in night) is visible
        # The camera's own people see it all the same.
        mine = (await client.get(f"/cameras/{device_id}/nights/{night_id}")).text
        assert "keogram.jpg" in mine


async def test_a_video_fetched_again_for_a_star_stays_private(
    app: FastAPI, client: httpx.AsyncClient, new_client: httpx.AsyncClient
) -> None:
    device_id = await _camera(client)
    await _fill(app, device_id, NIGHT)  # its video is here since a moment
    async with _maker(app)() as db:
        old = dt.datetime.now(dt.UTC) - dt.timedelta(days=40)
        await db.execute(update(Product).values(created_at=old))
        device = await db.get(Device, device_id)
        assert device
        device.public_slug = "garten"
        await db.commit()
    url = f"/sky/garten/nights/{NIGHT}/timelapse.mp4"
    assert (await new_client.get(url)).status_code == 404
    async with _maker(app)() as db:
        await db.execute(update(Product).values(created_at=dt.datetime.now(dt.UTC)))
        await db.commit()
    assert (await new_client.get(url)).status_code == 200


async def test_the_archive_in_the_app(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    device_id = await _camera(client)
    await _fill(app, device_id, NIGHT)
    async with _maker(app)() as db:
        email = await db.scalar(select(User.email))
        db.add(NightStat(device_id=device_id, night_id="20250101", clear_hours=1.234, meteors=0,
                         showers={}))  # fmt: skip
        await db.commit()
    r = await client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    auth = {"Authorization": f"Bearer {r.json()['access_token']}"}
    base = f"/api/v1/cameras/{device_id}"
    found = (await client.get(f"{base}/archive", headers=auth)).json()
    assert (found["may_star"], found["max_favorites"]) == (True, 50)
    night, bare = found["nights"]
    assert (night["night_id"], night["shower"], night["products"]) == (NIGHT, "Leoniden", 4)
    assert (night["frames"], night["events"], night["sky"]) == (3, 1, 3)
    assert night["keogram"] is True
    assert (bare["clear_hours"], bare["first"], bare["frames"]) == (1.23, None, 0)
    english = await client.get(f"{base}/archive", headers={**auth, "Accept-Language": "en"})
    assert english.json()["nights"][0]["shower"] == "Leonids"

    async def put(path: str, body: dict[str, Any]) -> httpx.Response:
        return await client.put(f"{base}/nights/{path}", json=body, headers=auth)

    assert (await put(f"{NIGHT}/favorite", {"on": True})).status_code == 204
    assert (await put(f"{NIGHT}/note", {"text": " schön "})).status_code == 204
    night = (await client.get(f"{base}/archive", headers=auth)).json()["nights"][0]
    assert (night["favorite"], night["note"]) == (True, "schön")
    monkeypatch.setattr(night_archive, "MAX_FAVORITES", 1)
    r = await put("20250101/favorite", {"on": True})
    assert r.status_code == 409
    assert "Mehr als 1" in r.json()["detail"]
    assert (await put(f"{NIGHT}/favorite", {"on": False})).status_code == 204
    assert (await put("20270101/note", {"text": "x"})).status_code == 404
    assert (await client.get(f"{base}/archive")).status_code == 401


def test_public_time_is_the_clean_ups() -> None:
    now = dt.datetime(2026, 12, 23, tzinfo=dt.UTC)
    settings = Settings(database_url="postgresql://x")
    month, year = now - dt.timedelta(days=30), now - dt.timedelta(days=365)

    def since(**plus: Any) -> dt.datetime:
        return retention.since(Device(**{"plus_gift": False, **plus}), settings, now).pictures

    assert since() == month
    assert since(plus_gift=True) == year
    assert since(plus_until=now - dt.timedelta(days=29)) == year  # the grace time
    assert since(plus_until=now - dt.timedelta(days=31)) == month
    assert since(plus_gift=True, plus_gift_until=now - dt.timedelta(days=31)) == month
