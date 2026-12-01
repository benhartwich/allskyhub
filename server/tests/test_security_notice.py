"""Security notices to the owners of affected devices (devices/security.py)."""

from __future__ import annotations

import uuid

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_server.devices import security
from allskyhub_server.mail.send import MemoryMailer
from allskyhub_server.models import Device, SecurityNotice
from allskyhub_server.settings import Settings
from tests.fake_device import FakeDevice
from tests.helpers import PASSWORD, app_state, csrf_from, owner_email
from tests.test_admin import FakeGitHub
from tests.ws_helpers import paired_token, until


def test_version_parts() -> None:
    assert security.version_parts("0.12.3") == (0, 12, 3)
    assert security.version_parts("v1.2-rc1") == (1, 2)
    rc = security.version_parts("1.2-rc1")
    assert rc is not None
    assert rc < (1, 2, 0)  # a release candidate sorts before its release
    assert security.version_parts("dev") is None


def _device(kind: str = "camera", version: str = "0.12.3", software: str | None = None) -> Device:
    return Device(
        id="a" * 26, public_key=b"k" * 32, profile="sim", agent_version=version,
        owner_id=uuid.uuid4(), kind=kind, software=software,
    )  # fmt: skip


def _notice(**kw: str | None) -> SecurityNotice:
    values: dict[str, str | None] = {
        "target": "all", "below_version": None, "software": None, "package": None,
        "package_below": None,
    }  # fmt: skip
    values.update(kw)
    return SecurityNotice(title_de="t", title_en="t", body_de="b", body_en="b",
                          created_by="x", **values)  # fmt: skip


def test_which_devices_a_notice_affects() -> None:
    camera = _device(version="0.12.3")
    station = _device(kind="station", version="", software="allsky")
    assert security.affects(_notice(), camera)
    assert security.affects(_notice(), station)
    assert not security.affects(_notice(target="stations"), camera)
    assert not security.affects(_notice(target="cameras"), station)
    # Versions: only below the fixed one; an unreadable one counts as affected.
    assert security.affects(_notice(below_version="0.13.0"), camera)
    assert not security.affects(_notice(below_version="0.12.3"), camera)
    assert not security.affects(_notice(below_version="0.9"), camera)
    assert security.affects(_notice(below_version="0.13"), _device(version="dev"))
    # Stations by software.
    assert security.affects(_notice(target="stations", software="allsky"), station)
    assert not security.affects(_notice(software="indi-allsky"), station)
    # Unpaired devices have nobody to tell.
    loose = _device()
    loose.owner_id = None
    assert not security.affects(_notice(), loose)


async def test_admin_previews_sends_and_closes(
    app: FastAPI, client: httpx.AsyncClient, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    dev = FakeDevice()
    await paired_token(client, dev)
    email = await owner_email(app, dev.device_id)
    monkeypatch.setattr(settings, "admin_emails", email)
    monkeypatch.setitem(app_state(app), "github", FakeGitHub())
    mailer: MemoryMailer = app.state.mailer
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        device = await db.get(Device, dev.device_id)
        assert device
        device.agent_version = "0.12.3"
        await db.commit()

    csrf = csrf_from((await client.get("/admin")).text)
    form = {
        "csrf_token": csrf, "title_de": "PHP-Lücke", "title_en": "PHP flaw",
        "body_de": "Bitte jetzt aktualisieren.", "body_en": "Please update now.",
        "target": "cameras", "below_version": "0.13.0",
    }  # fmt: skip
    # The preview counts and sends nothing.
    preview = await client.post("/admin/security", data=form, follow_redirects=True)
    assert preview.status_code == 200
    assert "Betrifft 1 Geräte · 1 Konten" in preview.text
    before = len(mailer.sent)
    # Fixed versions are not counted.
    fixed = await client.post(
        "/admin/security", data={**form, "below_version": "0.12.0"}, follow_redirects=True
    )
    assert "Betrifft 0 Geräte · 0 Konten" in fixed.text

    wrong = await client.post(
        "/admin/security", data={**form, "send": "1", "password": "nope"}, follow_redirects=True
    )
    assert wrong.status_code == 400
    async with maker() as db:
        assert (await db.scalars(select(SecurityNotice))).first() is None

    sent = await client.post(
        "/admin/security", data={**form, "send": "1", "password": PASSWORD},
        follow_redirects=True,
    )  # fmt: skip
    assert sent.status_code == 200
    assert "geht an 1 Konten" in sent.text

    async def mailed() -> bool:
        return len(mailer.sent) > before

    await until(mailed)
    mail = mailer.sent[-1]
    assert mail.to == email
    assert mail.subject == "allskyhub: PHP-Lücke"
    assert "Bitte jetzt aktualisieren." in mail.body

    async def counted() -> bool:
        async with maker() as db:
            n = (await db.scalars(select(SecurityNotice))).one()
            return n.recipients == 1

    await until(counted)
    home = (await client.get("/")).text
    assert "security-notice" in home
    assert "PHP-Lücke" in home
    assert "PHP flaw" in (await client.get("/", params={"lang": "en"})).text
    await client.get("/", params={"lang": "de"})

    async with maker() as db:
        notice = (await db.scalars(select(SecurityNotice))).one()
    csrf = csrf_from((await client.get("/admin")).text)
    closed = await client.post(
        f"/admin/security/{notice.id}/close", data={"csrf_token": csrf}, follow_redirects=True
    )
    assert closed.status_code == 200
    assert "security-notice" not in (await client.get("/")).text


async def test_only_admins_send(app: FastAPI, client: httpx.AsyncClient) -> None:
    dev = FakeDevice()
    await paired_token(client, dev)
    csrf = csrf_from((await client.get("/account")).text)
    r = await client.post(
        "/admin/security",
        data={"csrf_token": csrf, "title_de": "abc", "title_en": "abc", "body_de": "abc",
              "body_en": "abc"},
    )  # fmt: skip
    assert r.status_code == 404


@pytest.mark.parametrize(
    ("a", "b", "sign"),
    [
        ("3.5.1-1", "3.5.1-1", 0),
        ("3.5.1-1", "3.5.1-1+deb13u1", -1),
        ("3.5.1-1+deb13u1", "3.5.1-1+deb13u2", -1),
        ("1.0~rc1-1", "1.0-1", -1),  # ~ sorts before the end
        ("1.0-1", "1.0a-1", -1),
        ("1.10", "1.9", 1),
        ("1:0.1", "2.0", 1),  # the epoch wins
        ("257.9-1~deb13u1", "257.9-1", -1),
        ("1.0.0", "1.0", 1),
        ("9.9p1-3+deb13u1", "10.0p1-1", -1),
    ],
)
def test_debian_compare(a: str, b: str, sign: int) -> None:
    result = security.debian_compare(a, b)
    assert (result > 0) - (result < 0) == sign
    back = security.debian_compare(b, a)
    assert (back > 0) - (back < 0) == -sign


def test_package_filter() -> None:
    """SPEC §6.10: below the fixed version affected, an old agent without `system` too,
    a camera without the package not."""
    notice = _notice(target="cameras", package="openssl", package_below="3.5.1-1+deb13u1")
    old = _device()
    assert security.affects(notice, old)  # no `system` yet
    current = _device()
    current.last_status = {"system": {"packages": {"openssl": "3.5.1-1+deb13u1"}}}
    assert not security.affects(notice, current)
    behind = _device()
    behind.last_status = {"system": {"packages": {"openssl": "3.5.1-1"}}}
    assert security.affects(notice, behind)
    without = _device()
    without.last_status = {"system": {"packages": {"sudo": "1.9.16p2-3"}}}
    assert not security.affects(notice, without)
    # Both filters: a camera must match both to be affected.
    both = _notice(target="cameras", below_version="0.13", package="openssl",
                   package_below="3.5.1-1+deb13u1")  # fmt: skip
    behind.agent_version = "0.13.1"
    assert not security.affects(both, behind)


async def test_package_without_version_is_refused(
    app: FastAPI, client: httpx.AsyncClient, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    dev = FakeDevice()
    await paired_token(client, dev)
    monkeypatch.setattr(settings, "admin_emails", await owner_email(app, dev.device_id))
    monkeypatch.setitem(app_state(app), "github", FakeGitHub())
    csrf = csrf_from((await client.get("/admin")).text)
    r = await client.post(
        "/admin/security",
        data={"csrf_token": csrf, "title_de": "abc", "title_en": "abc", "body_de": "abc",
              "body_en": "abc", "target": "cameras", "package": "openssl"},
        follow_redirects=True,
    )  # fmt: skip
    assert r.status_code == 400
    assert "Paket und Version gehören zusammen" in r.text
