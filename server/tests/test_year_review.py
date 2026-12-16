"""The year in review (devices/year_review.py, Benjamin 2026-12-02)."""

from __future__ import annotations

import datetime as dt
import uuid

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_server.auth import handoff
from allskyhub_server.devices import year_review
from allskyhub_server.mail.send import MemoryMailer
from allskyhub_server.models import (
    Device,
    EventRecord,
    Frame,
    MeteorPair,
    NightStat,
    Product,
    PushToken,
    SkySample,
    User,
    WebHandoff,
    YearReviewNotice,
)
from allskyhub_server.push.notify import Notifier
from allskyhub_server.settings import Settings
from allskyhub_server.web import templating
from allskyhub_server.web.templating import UI_ZONE
from tests.fake_device import FakeDevice
from tests.helpers import app_state, csrf_from, make_account
from tests.test_admin import FakeGitHub
from tests.test_app_manage import _camera  # pyright: ignore[reportPrivateUsage]
from tests.test_push import FakeSender
from tests.ws_helpers import paired_token

YEAR = 2031  # for the announcement test
MAP = [21.4 + 0.01 * k for k in range(48)]


def test_the_year_shows_from_15_december() -> None:
    assert year_review.shown_year(dt.date(2026, 12, 14)) == 2025
    assert year_review.shown_year(dt.date(2026, 12, 15)) == 2026
    assert year_review.visible(2025, dt.date(2026, 3, 1))
    assert not year_review.visible(2026, dt.date(2026, 12, 2))
    assert year_review.linked_year(dt.date(2026, 12, 20)) == 2026
    assert year_review.linked_year(dt.date(2027, 1, 31)) == 2026
    assert year_review.linked_year(dt.date(2027, 2, 1)) is None
    assert year_review.linked_year(dt.date(2026, 12, 14)) is None


async def _year(app: FastAPI, device_id: str, nights: int = 4) -> None:
    """Nights of 2025 in numbers, a meteor and a frame still in the archive."""
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        for k in range(nights):
            db.add(
                NightStat(device_id=device_id, night_id=f"202510{10 + k}",
                          clear_hours=1.0 + k, best_sqm=21.0 + 0.1 * k, meteors=3,
                          showers={"Orioniden": 2, "sporadisch": 1}, aurora=int(k == 1),
                          storms=0, brightness_map=MAP, brightness_map_flat="geometry")
            )  # fmt: skip
        t = dt.datetime(2025, 10, 12, 22, tzinfo=dt.UTC)
        for i, peak in enumerate((0.4, 0.9)):
            db.add(EventRecord(device_id=device_id, event_id=f"meteor-{i}", night_id="20251012",
                               kind="meteor", start=t, end=t, confidence=0.9, has_image=True,
                               has_thumb=True, data={"peak": peak}))  # fmt: skip
        db.add(Frame(device_id=device_id, night_id=f"202510{10 + nights - 1}", name="f1.jpg",
                     captured_at=t, mode="night", exposure_us=1, gain=1.0, mean=10.0,
                     sun_elevation=-30.0, has_thumb=True))  # fmt: skip
        await db.commit()


async def test_review_page_with_its_cards(app: FastAPI, client: httpx.AsyncClient) -> None:
    dev = FakeDevice()
    await paired_token(client, dev)
    await _year(app, dev.device_id)
    page = (await client.get(f"/cameras/{dev.device_id}/jahr/2025")).text
    assert "Mein Allsky-Jahr 2025" in page
    for name in ("title", "nights", "sky", "meteors", "weather", "network"):
        assert f'data-name="{name}"' in page
    assert ">12<" in page  # meteors
    assert "21,30" in page  # the darkest night ...
    assert "13. Okt" in page  # ... and its evening
    assert "Orioniden" in page
    assert "sporadisch" not in page
    # The brightest meteor and a dark frame of the darkest night, as the owner sees them.
    assert f"/cameras/{dev.device_id}/events/20251012/meteor-1/image?variant=thumb" in page
    assert f"/cameras/{dev.device_id}/frames/20251013/f1.jpg/thumb.jpg" in page
    assert "year_review.js" in page
    # The video's music: a switch, the piece (loaded only for a video) and its author.
    assert "data-yr-music" in page
    assert 'data-music="/static/year_review_music.mp3?v=' in page
    assert "Another August, The Cynic Project" in page
    assert (await client.get("/static/year_review_music.mp3")).headers[
        "content-type"
    ] == "audio/mpeg"
    assert templating.asset_if_there("no_such_file.mp3") == ""

    # Not yet: a year before 15 December, and a year without enough nights.
    assert (await client.get(f"/cameras/{dev.device_id}/jahr/2099")).status_code == 404
    page = (await client.get(f"/cameras/{dev.device_id}/jahr/2024")).text
    assert "Noch zu wenig Nächte" in page
    latest = await client.get(f"/cameras/{dev.device_id}/jahr")
    assert latest.status_code == 303
    assert latest.headers["location"].startswith(f"/cameras/{dev.device_id}/jahr/20")


async def test_nights_with_only_pictures_count_as_nights(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """Imported nights whose measurements did not come over (SPEC §6.7) have products but
    no numbers: they were recorded, so the review counts them as nights and nothing else."""
    dev = FakeDevice()
    await paired_token(client, dev)
    await _year(app, dev.device_id)  # four nights in numbers, 20251010..13
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        for night in ("20250301", "20250302", "20251010", "20240101"):
            for name, kind in (("keogram.jpg", "keogram"), ("startrails.jpg", "startrails")):
                db.add(
                    Product(device_id=dev.device_id, night_id=night, kind=kind, name=name,
                            content_type="image/jpeg", size=10, thumbnail=True)
                )  # fmt: skip
        await db.commit()
        device = await db.get(Device, dev.device_id)
        assert device is not None
        review = await year_review.build(db, device, 2025, cover_url="", meteor_url="")
    assert review is not None
    # Two more nights: 20251010 is counted already, 20240101 is another year.
    assert (review.nights, review.clear_nights, review.meteors) == (6, 3, 12)


async def test_the_meteor_shown_is_a_sure_one_first(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """A bright streak may be a satellite: a confirmed meteor, then one from a shower's
    radiant, go before the brightest (Benjamin, 2026-12-16)."""
    dev = FakeDevice()
    await paired_token(client, dev)
    await _year(app, dev.device_id)  # meteor-1 is the brightest so far (peak 0.9)
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    t = dt.datetime(2025, 10, 12, 23, tzinfo=dt.UTC)

    async def shown() -> str:
        async with maker() as db:
            device = await db.get(Device, dev.device_id)
            assert device is not None
            review = await year_review.build(
                db, device, 2025, cover_url="", meteor_url="{event_id}"
            )
        assert review is not None
        assert review.meteor is not None
        return review.meteor.url

    assert await shown() == "meteor-1"
    async with maker() as db:
        for name, data, label in (
            ("date", {"peak": 0.95, "shower": "Orioniden", "shower_match": "date"}, None),
            ("sporadic", {"peak": 0.95, "shower": None, "shower_match": "radiant"}, None),
            ("radiant", {"peak": 0.3, "shower": "Orioniden", "shower_match": "radiant"}, None),
        ):
            db.add(EventRecord(device_id=dev.device_id, event_id=f"meteor-{name}",
                               night_id="20251012", kind="meteor", start=t, end=t,
                               confidence=0.9, has_image=True, has_thumb=True, data=data,
                               label=label))  # fmt: skip
        await db.commit()
    assert await shown() == "meteor-radiant"
    # Seen by a second camera too (the pair may name this camera as a or as b).
    other = FakeDevice()
    await paired_token(client, other)
    a, b = sorted((dev.device_id, other.device_id))
    mine, theirs = "meteor-pair", "meteor-there"
    async with maker() as db:
        db.add(EventRecord(device_id=dev.device_id, event_id=mine, night_id="20251012",
                           kind="meteor", start=t, end=t, confidence=0.9, has_image=True,
                           has_thumb=True, data={"peak": 0.1}))  # fmt: skip
        db.add(MeteorPair(device_a=a, event_a=mine if a == dev.device_id else theirs,
                          device_b=b, event_b=theirs if a == dev.device_id else mine, at=t,
                          high_lat=50.3, high_lon=10.4, high_km=95.0, low_lat=50.1,
                          low_lon=10.5, low_km=70.0, length_km=40.0, convergence_deg=30.0,
                          cameras=[a, b]))  # fmt: skip
        await db.commit()
    assert await shown() == "meteor-pair"
    async with maker() as db:
        db.add(EventRecord(device_id=dev.device_id, event_id="meteor-owner",
                           night_id="20251012", kind="meteor", start=t, end=t,
                           confidence=0.5, has_image=True, has_thumb=True,
                           data={"peak": 0.2}, label="confirmed"))  # fmt: skip
        await db.commit()
    assert await shown() == "meteor-owner"


async def test_the_cover_is_a_clear_frame(app: FastAPI, client: httpx.AsyncClient) -> None:
    """Benjamin, 2026-12-15: the cover was cloudy. The frame's own sky measurement decides:
    a clear one with the most stars, of the darkest night if that has one."""
    dev = FakeDevice()
    await paired_token(client, dev)
    await _year(app, dev.device_id)  # darkest night 20251013, one unmeasured frame f1.jpg
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    t = dt.datetime(2025, 10, 13, 23, tzinfo=dt.UTC)

    async def frame(name: str, night: str, at: dt.datetime, cloud: float, stars: int) -> None:
        async with maker() as db:
            db.add(Frame(device_id=dev.device_id, night_id=night, name=name, captured_at=at,
                         mode="night", exposure_us=1, gain=1.0, mean=10.0, sun_elevation=-30.0,
                         has_thumb=True))  # fmt: skip
            db.add(SkySample(device_id=dev.device_id, night_id=night, at=at, cloud_cover=cloud,
                             stars=stars))  # fmt: skip
            await db.commit()

    async def cover() -> str:
        async with maker() as db:
            device = await db.get(Device, dev.device_id)
            assert device is not None
            review = await year_review.build(
                db, device, 2025, cover_url="{night_id}/{name}", meteor_url=""
            )
        assert review is not None
        assert review.cover is not None
        return review.cover.url

    # Only cloudy measured frames: as before, a frame of the darkest night.
    await frame("cloudy.jpg", "20251013", t, 0.9, 20)
    assert (await cover()).startswith("20251013/")
    # A clear frame of another night beats the cloudy darkest night ...
    await frame("clear.jpg", "20251011", t - dt.timedelta(days=2), 0.1, 300)
    assert await cover() == "20251011/clear.jpg"
    # ... and a clear frame of the darkest night beats that, the one with the most stars.
    await frame("few.jpg", "20251013", t + dt.timedelta(minutes=5), 0.2, 150)
    await frame("many.jpg", "20251013", t + dt.timedelta(minutes=10), 0.2, 250)
    assert await cover() == "20251013/many.jpg"


async def test_review_only_for_those_who_may_see_the_camera(
    app: FastAPI, client: httpx.AsyncClient, new_client: httpx.AsyncClient
) -> None:
    dev = FakeDevice()
    await paired_token(client, dev)
    await _year(app, dev.device_id)
    assert (await new_client.get(f"/cameras/{dev.device_id}/jahr/2025")).status_code in (303, 404)


async def test_public_review_with_public_pictures_only(
    app: FastAPI, client: httpx.AsyncClient, new_client: httpx.AsyncClient
) -> None:
    dev = FakeDevice()
    await paired_token(client, dev)
    await _year(app, dev.device_id)
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        await db.execute(
            update(Device).where(Device.id == dev.device_id).values(public_slug="sued-tal")
        )
        await db.commit()
    page = (await new_client.get("/sky/sued-tal/jahr/2025")).text
    assert "Allsky-Jahr 2025" in page
    assert "/sky/sued-tal/events/20251012/meteor-1.jpg" in page
    assert f"/cameras/{dev.device_id}/" not in page
    own = (await client.get(f"/cameras/{dev.device_id}/jahr/2025")).text
    assert "/sky/sued-tal/jahr/2025" in own  # the owner sees the public link
    assert (await new_client.get("/sky/nirgends/jahr/2025")).status_code == 404


async def test_review_announced_once_on_15_december(
    app: FastAPI, client: httpx.AsyncClient, new_client: httpx.AsyncClient
) -> None:
    # Not the running year: from 15 December the app's own loop notes that one as sent.
    dev = FakeDevice()
    await paired_token(client, dev)
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        for k in range(3):
            db.add(NightStat(device_id=dev.device_id, night_id=f"{YEAR}06{10 + k}",
                             clear_hours=2.0, meteors=1, showers={}, aurora=0,
                             storms=0))  # fmt: skip
        await db.commit()
    quiet = FakeDevice()  # two nights: no review, no mail
    await paired_token(client, quiet)
    async with maker() as db:
        for k in range(2):
            db.add(NightStat(device_id=quiet.device_id, night_id=f"{YEAR}06{10 + k}",
                             clear_hours=2.0, meteors=1, showers={}, aurora=0,
                             storms=0))  # fmt: skip
        await db.commit()
    # Mail only for those who want mail at all; a third owner does not.
    silent = FakeDevice()
    await paired_token(new_client, silent)
    async with maker() as db:
        for k in range(3):
            db.add(NightStat(device_id=silent.device_id, night_id=f"{YEAR}06{10 + k}",
                             clear_hours=2.0, meteors=1, showers={}, aurora=0,
                             storms=0))  # fmt: skip
        owner = select(Device.owner_id).where(Device.id == dev.device_id)
        await db.execute(update(User).where(User.id.in_(owner)).values(notify_by_mail=True))
        await db.commit()
    mailer = MemoryMailer()
    notifier = Notifier(maker, None)
    notifier.mailer = mailer
    notifier.base_url = "https://hub.example.org"
    # 09:30 in Berlin on 15 December: not yet.
    assert await notifier.check_year_review(dt.datetime(YEAR, 12, 15, 8, 30, tzinfo=dt.UTC)) == 0
    assert await notifier.check_year_review(dt.datetime(YEAR, 12, 15, 9, 30, tzinfo=dt.UTC)) == 1
    assert len(mailer.sent) == 1
    mail = mailer.sent[0]
    assert f"Allsky-Jahr {YEAR}" in mail.subject
    assert f"https://hub.example.org/cameras/{dev.device_id}/jahr/{YEAR}" in mail.body
    assert quiet.device_id not in mail.body
    assert silent.device_id not in mail.body
    assert "https://hub.example.org/account" in mail.body
    assert await notifier.check_year_review(dt.datetime(YEAR, 12, 16, 9, tzinfo=dt.UTC)) == 0
    assert len(mailer.sent) == 1  # once a year
    async with maker() as db:
        notice = await db.get(YearReviewNotice, YEAR)
    assert notice is not None
    assert (notice.year, notice.recipients) == (YEAR, 1)


async def test_admin_sends_the_push_to_their_own_phones(
    app: FastAPI,
    client: httpx.AsyncClient,
    new_client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The admin page sends the push of the year in review once more, to try the tap on it
    in the app: to the admin's phones alone, without e-mail, and the yearly one still goes."""
    year = year_review.shown_year(dt.datetime.now(UI_ZONE).date())
    dev = FakeDevice()
    await paired_token(client, dev)
    other = FakeDevice()  # somebody else's camera and phone: not touched
    await paired_token(new_client, other)
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        owner = await db.get(User, (await db.get_one(Device, dev.device_id)).owner_id)
        stranger = (await db.get_one(Device, other.device_id)).owner_id
        assert owner is not None
        await db.execute(update(User).where(User.id == owner.id).values(notify_by_mail=True))
        db.add(PushToken(user_id=stranger, token="phone-other", platform="ios"))  # noqa: S106
        for device in (dev, other):
            for k in range(3):
                db.add(NightStat(device_id=device.device_id, night_id=f"{year}06{10 + k}",
                                 clear_hours=2.0, meteors=1, showers={}, aurora=0,
                                 storms=0))  # fmt: skip
        await db.commit()
    monkeypatch.setitem(app_state(app), "github", FakeGitHub())
    sender = FakeSender()
    notifier: Notifier = app.state.notifier
    monkeypatch.setattr(notifier, "_sender", None)
    mailer: MemoryMailer = app.state.mailer
    mails = len(mailer.sent)
    async with maker() as db:
        yearly = await db.get(YearReviewNotice, year)
        before = yearly and yearly.sent_at

    # Not an admin: as if the route did not exist.
    csrf = csrf_from((await client.get("/account")).text)
    r = await client.post("/admin/push-test", data={"csrf_token": csrf})
    assert r.status_code == 404
    monkeypatch.setattr(settings, "admin_emails", owner.email)
    assert "/admin/push-test" not in (await client.get("/admin")).text  # push is off

    notifier.set_sender(sender)
    assert "/admin/push-test" in (await client.get("/admin")).text

    async def post() -> httpx.Response:
        return await client.post(
            "/admin/push-test", data={"csrf_token": csrf}, follow_redirects=True
        )

    r = await post()
    assert "kein Handy angemeldet" in r.text
    async with maker() as db:
        db.add(PushToken(user_id=owner.id, token="phone-own", platform="android"))  # noqa: S106
        await db.commit()
    r = await post()
    assert "an 1 Handy(s)" in r.text
    ((tokens, message),) = sender.sent[-1:]
    assert tokens == ["phone-own"]
    assert message.title == f"Dein Allsky-Jahr {year} ist da"
    assert message.data["kind"] == "year_review"
    assert message.data["path"] == f"/cameras/{dev.device_id}/jahr/{year}"
    assert len(mailer.sent) == mails
    async with maker() as db:
        after = await db.get(YearReviewNotice, year)
    assert (after and after.sent_at) == before  # the yearly one is not touched

    # Without a camera that has a review there is nothing to open.
    async with maker() as db:
        await db.execute(delete(NightStat).where(NightStat.device_id == dev.device_id))
        await db.commit()
    sent = len(sender.sent)
    r = await post()
    assert "keine Kamera mit einem Jahresrückblick" in r.text
    assert len(sender.sent) == sent


async def test_admins_preview_the_running_year(
    app: FastAPI,
    client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dev = FakeDevice()
    await paired_token(client, dev)
    year = dt.datetime.now(UI_ZONE).year
    url = f"/cameras/{dev.device_id}/jahr/{year}"
    if year_review.visible(year, dt.datetime.now(UI_ZONE).date()):
        pytest.skip("the running year already shows for everyone")
    assert (await client.get(url)).status_code == 404
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        device = await db.get(Device, dev.device_id)
        assert device is not None
        owner = await db.get(User, device.owner_id)
        assert owner is not None
        monkeypatch.setattr(settings, "admin_emails", owner.email)
    page = (await client.get(url)).text
    assert "Vorschau für Admins" in page


async def test_app_opens_the_review_signed_in(
    app: FastAPI,
    client: httpx.AsyncClient,
    new_client: httpx.AsyncClient,
    settings: Settings,
) -> None:
    """auth/handoff.py: the app gets a link that signs the browser in once, for the review."""
    device_id, auth = await _camera(client)
    await _year(app, device_id)
    stats = (await client.get(f"/api/v1/cameras/{device_id}/stats?year=2025", headers=auth)).json()
    assert stats["review_year"] == 2025
    few = (await client.get(f"/api/v1/cameras/{device_id}/stats?year=2024", headers=auth)).json()
    assert few["review_year"] is None
    link = f"/api/v1/cameras/{device_id}/year-review/2025/link"
    assert (await new_client.post(link)).status_code == 401
    assert (await client.post(f"/api/v1/cameras/{device_id}/year-review/2099/link",
                              headers=auth)).status_code == 404  # fmt: skip
    url = (await client.post(link, headers=auth)).json()["url"]
    path = url.removeprefix(str(settings.base_url).rstrip("/"))
    assert path.startswith("/app-link/")

    # A browser without a session: signed in, on the review page.
    r = await new_client.get(path)
    assert (r.status_code, r.headers["location"]) == (303, f"/cameras/{device_id}/jahr/2025")
    assert "Mein Allsky-Jahr 2025" in (await new_client.get(r.headers["location"])).text
    # Once only.
    async with _browser(app) as other:
        again = await other.get(path)
        assert (again.status_code, again.headers["location"]) == (303, "/login")

    # Signed in as someone else: stays so, the link changes nothing (login CSRF).
    async with _browser(app) as other:
        await make_account(other)
        before = other.cookies.get(settings.session_cookie_name)
        url = (await client.post(link, headers=auth)).json()["url"]
        r = await other.get(url.removeprefix(str(settings.base_url).rstrip("/")))
        assert (r.status_code, r.headers["location"]) == (303, "/")
        assert other.cookies.get(settings.session_cookie_name) == before
        assert (await other.get(f"/cameras/{device_id}/jahr/2025")).status_code in (303, 404)

    # Two minutes, then gone.
    url = (await client.post(link, headers=auth)).json()["url"]
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        past = dt.datetime(2020, 1, 1, tzinfo=dt.UTC)
        await db.execute(update(WebHandoff).values(expires_at=past))
        await db.commit()
    async with _browser(app) as late:
        r = await late.get(url.removeprefix(str(settings.base_url).rstrip("/")))
        assert r.headers["location"] == "/login"

    # Only for pages meant for it.
    with pytest.raises(ValueError, match="/account"):
        async with maker() as db:
            await handoff.create(db, uuid.uuid4(), "/account")
    assert handoff.allowed(f"/cameras/{device_id}/jahr/2025")
    assert not handoff.allowed(f"/cameras/{device_id}/jahr/2025/../../account")


def _browser(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")
