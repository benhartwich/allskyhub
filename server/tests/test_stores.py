"""App store accounts and release builds from the admin page (admin/stores.py)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import plistlib
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.serialization import pkcs12
from fastapi import FastAPI

from allskyhub_server.admin import apps, appstore, stores
from allskyhub_server.settings import Settings
from tests.helpers import PASSWORD, app_state, csrf_from, make_account

ISSUER = "69a6de70-03db-47e3-e053-5b8c7c11a4d1"


def _play_json() -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return json.dumps(
        {
            "type": "service_account",
            "project_id": "allskyhub-store",
            "client_email": "codemagic@allskyhub-store.iam.gserviceaccount.com",
            "private_key": pem,
            "token_uri": "https://oauth2.googleapis.com/token",
        }
    ).encode()


def _p8() -> bytes:
    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def test_uploads_are_checked() -> None:
    _, meta = stores.parse_play(_play_json())
    assert meta == {
        "client_email": "codemagic@allskyhub-store.iam.gserviceaccount.com",
        "project_id": "allskyhub-store",
    }
    with pytest.raises(stores.StoreError):
        stores.parse_play(b"{nope")
    with pytest.raises(stores.StoreError):
        stores.parse_play(json.dumps({"type": "authorized_user"}).encode())

    secret, meta = stores.parse_asc(_p8(), "2x9r4hxf34", ISSUER.upper())
    assert meta == {"key_id": "2X9R4HXF34", "issuer_id": ISSUER}
    assert secret.startswith(b"-----BEGIN PRIVATE KEY-----")
    with pytest.raises(stores.StoreError, match="Key-ID"):
        stores.parse_asc(_p8(), "short", ISSUER)
    with pytest.raises(stores.StoreError, match="Issuer"):
        stores.parse_asc(_p8(), "2X9R4HXF34", "nope")
    with pytest.raises(stores.StoreError, match=r"\.p8"):
        stores.parse_asc(b"not a key", "2X9R4HXF34", ISSUER)

    assert stores.parse_codemagic("  abcdefghijklmnopqrstuvwxyz0123  ")[0] == (
        b"abcdefghijklmnopqrstuvwxyz0123"
    )
    with pytest.raises(stores.StoreError):
        stores.parse_codemagic("has spaces in it, sure")


def test_the_upload_keystore_opens_with_its_password() -> None:
    secret, meta = stores.make_android_upload()
    data = json.loads(secret)
    p12 = pkcs12.load_pkcs12(base64.b64decode(data["p12"]), data["password"].encode())
    assert p12.key is not None
    assert p12.cert is not None
    assert p12.cert.friendly_name == b"upload"  # the alias Gradle asks for
    assert meta["valid_until"] > "2055"
    assert len(meta["sha256"].split(":")) == 32


def test_es256_tokens_verify() -> None:
    p8 = _p8()
    token = stores.jwt_es256(p8, "2X9R4HXF34", {"iss": ISSUER})
    head, body, sig = token.split(".")

    def pad(s: str) -> bytes:
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))

    assert json.loads(pad(head)) == {"alg": "ES256", "kid": "2X9R4HXF34", "typ": "JWT"}
    raw = pad(sig)
    key = serialization.load_pem_private_key(p8, password=None)
    assert isinstance(key, ec.EllipticCurvePrivateKey)
    der = encode_dss_signature(int.from_bytes(raw[:32]), int.from_bytes(raw[32:]))
    key.public_key().verify(der, f"{head}.{body}".encode(), ec.ECDSA(hashes.SHA256()))


class FakeServices:
    """Google, Apple and Codemagic as far as the setup talks to them."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, str, Any]] = []
        self.patched: list[str] = []
        self.imported: dict[str, Any] = {}
        self.bundle = False
        self.builds = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        body: Any = json.loads(request.content) if request.content.startswith(b"{") else None
        self.seen.append((request.method, url, body))
        path = request.url.path
        if url == "https://oauth2.googleapis.com/token":
            assert b"jwt-bearer" in request.content
            return httpx.Response(200, json={"access_token": "ya29.x", "expires_in": 3600})
        if path == "/androidpublisher/v3/applications/org.allskyhub.app/edits":
            return httpx.Response(200, json={"id": "edit-1"})
        if path.endswith("/edits/edit-1"):
            return httpx.Response(204)
        if request.url.host == "api.appstoreconnect.apple.com":
            assert request.headers["authorization"].startswith("Bearer ey")
            if path == "/v1/bundleIds" and request.method == "GET":
                return httpx.Response(200, json={"data": []})
            if path == "/v1/bundleIds":
                self.bundle = True
                return httpx.Response(201, json={"data": {"id": "B1"}})
            if path == "/v1/bundleIds/B1/bundleIdCapabilities":
                push = {"attributes": {"capabilityType": "PUSH_NOTIFICATIONS"}}
                return httpx.Response(200, json={"data": [push]})
            if path == "/v1/apps":
                return httpx.Response(200, json={"data": []})
        if request.url.host in ("codemagic.io", "api.codemagic.io"):
            assert request.headers["x-auth-token"] == "abcdefghijklmnopqrstuvwxyz0123"
            if path == "/api/v3/user/apps":
                return httpx.Response(200, json={"data": [{"id": "x", "name": "other"}]})
            if path == "/api/v3/user/teams":
                return httpx.Response(200, json={"data": [{"id": "T1", "name": "Sternwarte"}]})
            if path == "/apps":
                assert body == {
                    "repositoryUrl": "https://github.com/benhartwich/allskyhub.git",
                    "teamId": "T1",
                }
                return httpx.Response(200, json={"_id": "APP1", "appName": "allskyhub"})
            if path == "/api/v3/apps/APP1/variable-groups" and request.method == "GET":
                return httpx.Response(200, json={"data": []})
            if path == "/api/v3/apps/APP1/variable-groups":
                return httpx.Response(201, json={"data": {"id": "G1", "name": "allskyhub_store"}})
            if path == "/api/v3/variable-groups/G1/variables" and request.method == "GET":
                old = [
                    {"id": "V1", "name": "ALLSKYHUB_KEY_ALIAS", "value": None, "secure": True},
                    {"id": "V2", "name": "CERTIFICATE_PRIVATE_KEY", "value": None, "secure": True},
                ]
                return httpx.Response(200, json={"data": old})
            if path == "/api/v3/variable-groups/G1/variables/V1":
                assert request.method == "DELETE"  # Android keys left Codemagic
                self.patched.append("deleted")
                return httpx.Response(204)
            if path == "/api/v3/variable-groups/G1/variables/V2":
                self.patched.append(body["value"][:31])
                return httpx.Response(200, json={"data": {}})
            if path == "/api/v3/variable-groups/G1/variables":
                self.imported = body
                return httpx.Response(201, json={"data": []})
            if path == "/api/v3/apps/APP1/builds":
                self.builds += 1
                assert body == {"workflow_id": "ios-release", "branch": "main"}
                return httpx.Response(202, json={"data": {"id": "BUILD1"}})
            if path == "/api/v3/builds/BUILD1":
                return httpx.Response(200, json={"data": {"id": "BUILD1", "status": "building"}})
        return httpx.Response(404, json={"message": f"unexpected {path}"})


async def test_setup_registers_everything(tmp_path: Path) -> None:
    fake = FakeServices()
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    hub = stores.Stores(tmp_path / "store", "benhartwich/allskyhub", client)

    report = await hub.setup("admin@example.org")
    assert [s.state for s in report.steps] == ["ok", "ok", "warn", "warn", "warn"]
    assert not fake.seen  # nothing uploaded yet: no calls at all
    assert oct((tmp_path / "store").stat().st_mode & 0o777) == "0o700"
    assert oct((tmp_path / "store" / "android_upload.secret").stat().st_mode & 0o777) == "0o600"
    fingerprint = hub.vault.meta("android_upload")
    assert fingerprint
    assert fingerprint["sha256"]

    hub.vault.put("play", *stores.parse_play(_play_json()), by="admin@example.org")
    hub.vault.put("asc", *stores.parse_asc(_p8(), "2X9R4HXF34", ISSUER), by="admin@example.org")
    hub.vault.put(
        "codemagic",
        *stores.parse_codemagic("abcdefghijklmnopqrstuvwxyz0123"),
        by="admin@example.org",
    )
    report = await hub.setup("admin@example.org")
    states = {s.title: s.state for s in report.steps}
    assert states == {
        "Google-Play-Dienstkonto": "ok",
        "Bundle-ID": "ok",
        "Push-Benachrichtigungen": "ok",  # right after registering
        "App-Store-Connect-API-Schlüssel": "warn",  # the app record is made by hand
        "Codemagic-API-Token": "ok",
        "Codemagic-Gruppe allskyhub_store": "ok",
    }, report.steps
    assert report.ok
    assert fake.bundle
    assert (
        "DELETE",
        stores.PLAY + "/applications/org.allskyhub.app/edits/edit-1",
        None,
    ) in fake.seen
    assert fake.patched == ["deleted", "-----BEGIN RSA PRIVATE KEY-----"]
    assert fake.imported["secure"] is True
    names = {v["name"] for v in fake.imported["variables"]}
    assert names == {
        "APP_STORE_CONNECT_PRIVATE_KEY",
        "APP_STORE_CONNECT_KEY_IDENTIFIER",
        "APP_STORE_CONNECT_ISSUER_ID",
    }
    # The reports name variables, never their values.
    text = " ".join(s.text for s in report.steps)
    assert "PRIVATE KEY-----" not in text
    assert (hub.vault.meta("codemagic") or {})["app_id"] == "APP1"

    assert await hub.build("ios", "admin@example.org") == "BUILD1"
    builds = await hub.recent_builds()
    assert builds[0]["status"] == "building"
    assert stores.build_url(builds[0]) == "https://codemagic.io/app/APP1/build/BUILD1"
    # An app card polls every ten seconds: Codemagic is asked again only after a while.
    asked = sum(1 for x in fake.seen if "/builds/BUILD1" in str(x[1]))
    assert asked >= 1
    await hub.recent_builds()
    assert sum(1 for x in fake.seen if "/builds/BUILD1" in str(x[1])) == asked


async def test_a_play_app_without_any_upload_is_a_warning(tmp_path: Path) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "t"})
        return httpx.Response(404, json={"error": {"message": "Package not found"}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    hub = stores.Stores(tmp_path, "benhartwich/allskyhub", client)
    hub.vault.put("play", *stores.parse_play(_play_json()), by="a")
    report = await hub.setup("a")
    play = next(s for s in report.steps if s.title == "Google-Play-Dienstkonto")
    assert play.state == "warn"
    assert "von Hand" in play.text


async def test_admin_uploads_keys_and_never_sees_them_again(
    app: FastAPI,
    client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    email = await make_account(client)
    monkeypatch.setattr(settings, "admin_emails", email)
    monkeypatch.setitem(app_state(app), "stores", stores.Stores(tmp_path, "benhartwich/allskyhub"))
    page = await client.get("/admin")
    assert "Store-Zugänge" in page.text
    assert 'href="/admin/apps"' in page.text
    token = csrf_from(page.text)
    play = _play_json()

    r = await client.post(
        follow_redirects=True,
        url="/admin/stores/play",
        data={"csrf_token": token, "password": "wrong password"},
        files={"file": ("key.json", play, "application/json")},
    )
    assert r.status_code == 400
    assert not (tmp_path / "play.secret").exists()

    r = await client.post(
        follow_redirects=True,
        url="/admin/stores/play",
        data={"csrf_token": token, "password": PASSWORD},
        files={"file": ("key.json", play, "application/json")},
    )
    assert r.status_code == 200, r.text
    assert "codemagic@allskyhub-store.iam.gserviceaccount.com" in r.text
    assert "PRIVATE KEY" not in r.text
    assert (tmp_path / "play.secret").read_bytes() == play

    r = await client.post(
        follow_redirects=True,
        url="/admin/stores/asc",
        data={"csrf_token": token, "password": PASSWORD, "key_id": "nope", "issuer_id": ISSUER},
        files={"file": ("AuthKey.p8", _p8(), "application/octet-stream")},
    )
    assert r.status_code == 400
    assert "Key-ID" in r.text

    r = await client.post(
        follow_redirects=True,
        url="/admin/stores/codemagic",
        data={"csrf_token": token, "password": PASSWORD, "token": "abcdefghijklmnopqrstuvwxyz0123"},
    )
    assert r.status_code == 200
    assert "abcdefghijklmnopqrstuvwxyz0123" not in r.text

    r = await client.post(
        follow_redirects=True,
        url="/admin/stores/other",
        data={"csrf_token": token, "password": PASSWORD},
    )
    assert r.status_code == 404

    # Building waits for the setup.
    r = await client.post(
        follow_redirects=True,
        url="/admin/stores-build",
        data={"csrf_token": token, "platform": "ios"},
    )
    assert r.status_code == 400
    assert "einrichten" in r.text


async def test_others_cannot_upload(app: FastAPI, client: httpx.AsyncClient) -> None:
    await make_account(client)
    page = await client.get("/account")
    r = await client.post(
        follow_redirects=True,
        url="/admin/stores/codemagic",
        data={"csrf_token": csrf_from(page.text), "password": PASSWORD, "token": "x" * 20},
    )
    assert r.status_code == 404


def _play_answers(
    seen: list[tuple[str, str]], track_status: int = 200, by_hand: bool = False
) -> httpx.MockTransport:
    def answer(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        path = request.url.path
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "t"})
        if path.endswith(
            ("/applications/org.allskyhub.app/edits", "/applications/eu.bortle.app/edits")
        ):
            return httpx.Response(200, json={"id": "E1"})
        if path.endswith("/edits/E1/bundles"):
            assert path.startswith("/upload/")
            assert request.url.params["uploadType"] == "media"
            assert request.content == b"bundle"
            return httpx.Response(200, json={"versionCode": 412})
        if path.endswith("/edits/E1/tracks/internal"):
            release = json.loads(request.content)["releases"][0]
            assert release["versionCodes"] == ["412"]
            if release["status"] == "completed" and track_status == 400:
                msg = "Only releases with status draft may be created on draft app."
                return httpx.Response(400, json={"error": {"message": msg}})
            return httpx.Response(200, json={})
        if path.endswith("/edits/E1:commit"):
            if by_hand and request.url.params.get("changesNotSentForReview") != "true":
                msg = (
                    "Changes cannot be sent for review automatically. Please set the query "
                    "parameter changesNotSentForReview to true."
                )
                return httpx.Response(400, json={"error": {"message": msg}})
            return httpx.Response(200, json={"id": "E1"})
        return httpx.Response(404, json={"error": {"message": "Package not found"}})

    return httpx.MockTransport(answer)


async def test_play_upload(tmp_path: Path) -> None:
    aab = tmp_path / "allskyhub-412.aab"
    aab.write_bytes(b"bundle")
    hub = stores.Stores(tmp_path / "store", "benhartwich/allskyhub")
    assert (await hub.play_upload(aab))[0] == 1  # no service account yet
    hub.vault.put("play", *stores.parse_play(_play_json()), by="a")

    seen: list[tuple[str, str]] = []
    hub._client = httpx.AsyncClient(transport=_play_answers(seen))  # pyright: ignore[reportPrivateUsage]
    code, text = await hub.play_upload(aab)
    assert code == 0
    assert text == "Version 412 ist im internen Test."
    assert seen[-1] == (
        "POST",
        "/androidpublisher/v3/applications/org.allskyhub.app/edits/E1:commit",
    )

    # After a rejection Google sends changes to review only from the Console
    # (Currywurst Test, 2026-11-30): committed with changesNotSentForReview, said so.
    seen.clear()
    hub._client = httpx.AsyncClient(transport=_play_answers(seen, by_hand=True))  # pyright: ignore[reportPrivateUsage]
    code, text = await hub.play_upload(aab)
    assert code == 0
    assert text.startswith("Version 412 ist im internen Test.")
    assert "Änderungen zur Prüfung senden" in text
    assert [p for _, p in seen].count(
        "/androidpublisher/v3/applications/org.allskyhub.app/edits/E1:commit"
    ) == 2

    # A draft app (never published) takes draft releases only.
    hub._client = httpx.AsyncClient(transport=_play_answers(seen, 400))  # pyright: ignore[reportPrivateUsage]
    code, text = await hub.play_upload(aab)
    assert code == 0
    assert "Entwurf" in text

    # Google does not know the app yet: the first bundle goes by hand.
    def unknown(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "t"})
        return httpx.Response(404, json={"error": {"message": "Package not found"}})

    hub._client = httpx.AsyncClient(transport=httpx.MockTransport(unknown))  # pyright: ignore[reportPrivateUsage]
    code, text = await hub.play_upload(aab)
    assert code == 3
    assert "von Hand" in text


async def test_android_release_through_the_spool(
    app: FastAPI,
    client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    email = await make_account(client)
    monkeypatch.setattr(settings, "admin_emails", email)
    out = tmp_path / "out"  # the root helper's own folder
    hub = stores.Stores(tmp_path / "store", "benhartwich/allskyhub", release_out=out)
    monkeypatch.setitem(app_state(app), "stores", hub)
    token = csrf_from((await client.get("/admin")).text)
    build = {"csrf_token": token, "platform": "android"}

    r = await client.post(follow_redirects=True, url="/admin/stores-build", data=build)
    assert r.status_code == 400  # no upload key yet
    hub.ensure_keys(stores.Report(), email)
    r = await client.post(follow_redirects=True, url="/admin/stores-build", data=build)
    assert r.status_code == 200, r.text
    spool = tmp_path / "android-release"
    assert (spool / "request").read_text() == f"{email}\n"
    assert hub.android_job().busy
    assert "angefordert" in r.text
    assert "Android: Release bauen" not in r.text  # one at a time
    assert (
        await client.post(follow_redirects=True, url="/admin/stores-build", data=build)
    ).status_code == 400

    assert [p.name for p in spool.iterdir()] == ["request"]  # all the hub writes there

    # The root helper took the request, built and could not upload yet; it answers in
    # its own folder, never in the hub's.
    (spool / "request").unlink()
    out.mkdir()
    (out / "state").write_text("built\n")
    (out / "log").write_text("allskyhub-412.aab gebaut.\nGoogle kennt die App noch nicht.\n")
    (out / "allskyhub-412.aab").write_bytes(b"bundle")
    latest = {"build": 412, "version": "1.0.0", "commit": "abc1234", "size": 6}
    (out / "latest.json").write_text(json.dumps({**latest, "file": "allskyhub-412.aab"}))
    # An Android build from Codemagic's time is labelled as Android, not iOS.
    old = {"id": "CM1", "app_id": "A1", "platform": "android", "at": "2026-10-16T03:33:00+00:00"}
    hub.vault.add_build({**old, "by": email})
    page = await client.get("/admin/apps")
    # The build is 1.0.0, the app (app/pubspec.yaml) newer.
    assert f"Build 412 ist Version 1.0.0, nicht {appstore.VERSION}." in page.text
    assert "Google kennt die App noch nicht." in page.text
    assert 'href="/admin/stores-android/allskyhub-412.aab"' in page.text
    r = await client.get("/admin/stores-android/allskyhub-412.aab")
    assert r.status_code == 200
    assert r.content == b"bundle"
    assert (await client.get("/admin/stores-android/latest.json")).status_code == 404
    assert (await client.get("/admin/stores-android/..%2Fstore%2Fplay.secret")).status_code == 404


def _png(width: int, height: int) -> bytes:
    """Enough of a PNG for its size: signature and IHDR."""
    ihdr = width.to_bytes(4) + height.to_bytes(4) + b"\x08\x06\x00\x00\x00"
    return b"\x89PNG\r\n\x1a\n" + len(ihdr).to_bytes(4) + b"IHDR" + ihdr + b"\x00" * 4


def test_screenshots_must_fit_play(tmp_path: Path) -> None:
    hub = stores.Stores(tmp_path / "store", "benhartwich/allskyhub")
    repo = hub.screenshots()  # the repository's, made from the app (app/test/store)
    assert [p.parent.name for p in repo] == ["screenshots"] * len(repo)
    assert 2 <= len(repo) <= 8
    for path in repo:
        size, _ = stores.image_size(path.read_bytes())
        assert size is not None
        short, long = sorted(size)
        assert short >= 320
        assert long <= min(3840, 2 * short), path.name
    with pytest.raises(stores.StoreError, match="2 bis 8"):
        hub.put_screenshots([_png(1080, 1920)])
    with pytest.raises(stores.StoreError, match="Bild 2 passt nicht"):
        hub.put_screenshots([_png(1080, 1920), _png(1080, 2400)])  # longer than 2:1
    with pytest.raises(stores.StoreError, match="kein PNG"):
        hub.put_screenshots([_png(1080, 1920), b"GIF89a"])
    hub.put_screenshots([_png(1080, 1920)] * 3)
    assert [p.name for p in hub.screenshots()] == ["01.png", "02.png", "03.png"]
    hub.put_screenshots([_png(1080, 1920)] * 2)
    assert len(hub.screenshots()) == 2  # replaced, not added


async def test_push_listing(tmp_path: Path) -> None:
    seen: list[tuple[str, str, str]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        seen.append((request.method, path, request.headers.get("content-type", "")))
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "t"})
        if path.endswith("/edits"):
            return httpx.Response(200, json={"id": "E1"})
        if path.endswith("/edits/E1/details"):
            assert json.loads(request.content)["contactEmail"] == stores.CONTACT_EMAIL
            return httpx.Response(200, json={})
        if path.endswith(("/listings/de-DE", "/listings/en-US")) and request.method == "PUT":
            texts = json.loads(request.content)
            assert len(texts["title"]) <= 30
            assert len(texts["shortDescription"]) <= 80
            assert len(texts["fullDescription"]) <= 4000
            return httpx.Response(200, json=texts)
        if request.method == "DELETE":
            return httpx.Response(200, json={"deleted": []})
        if "/listings/" in path and request.method == "POST":
            assert path.startswith("/upload/")
            return httpx.Response(200, json={"image": {"id": "I"}})
        if path.endswith("/edits/E1:commit"):
            return httpx.Response(200, json={})
        return httpx.Response(500, json={"error": {"message": f"unexpected {path}"}})

    hub = stores.Stores(
        tmp_path / "store",
        "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    hub.vault.put("play", *stores.parse_play(_play_json()), by="a")
    real = hub.listing
    bare = tmp_path / "listing"  # a listing without screenshots
    for f in [
        "icon.png",
        *(
            f"{lang}/{n}"
            for lang in stores.LANGUAGES
            for n in ("title.txt", "short_description.txt", "full_description.txt", "feature.png")
        ),
    ]:
        (bare / f).parent.mkdir(parents=True, exist_ok=True)
        (bare / f).write_bytes((real / f).read_bytes())
    hub.listing = bare
    report = await hub.push_listing()
    assert [(s.title, s.state) for s in report.steps] == [
        ("Store-Eintrag de-DE", "ok"),
        ("Store-Eintrag en-US", "ok"),
        ("Screenshots", "warn"),
    ], report.steps
    assert "allskyhub – Allsky-Kamera" in report.steps[0].text

    hub.listing = real  # with the repository's screenshots
    seen.clear()
    report = await hub.push_listing()
    assert report.ok
    assert len(report.steps) == 2
    uploads = [(p.rsplit("/", 1)[1], t) for m, p, t in seen if m == "POST" and "/listings/" in p]
    shots = len(hub.screenshots())
    assert uploads.count(("phoneScreenshots", "image/png")) == 2 * shots  # per language

    hub.put_screenshots([_png(1080, 1920)] * 2)  # uploaded ones take their place
    seen.clear()
    await hub.push_listing()
    uploads = [(p.rsplit("/", 1)[1], t) for m, p, t in seen if m == "POST" and "/listings/" in p]
    assert uploads.count(("phoneScreenshots", "image/png")) == 4
    assert ("featureGraphic", "image/png") in uploads
    assert ("icon", "image/png") in uploads


async def test_listing_runs_in_the_background(
    app: FastAPI,
    client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A push takes longer than nginx waits (60 s): the page answers at once and shows
    the result once it is there."""
    gate = asyncio.Event()

    async def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            await gate.wait()
            return httpx.Response(200, json={"access_token": "t"})
        return httpx.Response(404, json={"error": {"message": "Package not found"}})

    email = await make_account(client)
    monkeypatch.setattr(settings, "admin_emails", email)
    hub = stores.Stores(
        tmp_path / "store", "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )  # fmt: skip
    hub.vault.put("play", *stores.parse_play(_play_json()), by="a")
    monkeypatch.setitem(app_state(app), "stores", hub)
    token = csrf_from((await client.get("/admin")).text)

    r = await client.post(
        follow_redirects=True, url="/admin/stores-listing", data={"csrf_token": token}
    )
    assert r.status_code == 200
    assert "gestartet" in r.text
    assert "läuft …" in (await client.get("/admin/apps")).text
    again = await client.post(
        follow_redirects=True, url="/admin/stores-listing", data={"csrf_token": token}
    )
    assert again.status_code == 409

    gate.set()
    for _ in range(100):
        state = hub.listing_state()
        if state and not state.get("running"):
            break
        await asyncio.sleep(0.01)
    page = (await client.get("/admin/apps")).text
    assert "läuft …" not in page
    assert "erst das erste App Bundle von Hand hochladen" in page

    # Running in the file but no task here: the hub restarted during a push.
    hub.vault.write_json("listing.json", {"at": "2026-10-16T07:39:00+00:00", "running": True})
    assert "neu gestartet" in (await client.get("/admin/apps")).text


async def test_a_failing_listing_push_says_so(tmp_path: Path) -> None:
    hub = stores.Stores(tmp_path / "store", "benhartwich/allskyhub")

    async def boom() -> stores.Report:
        raise RuntimeError("bug")

    hub.push_listing = boom  # type: ignore[method-assign]
    assert hub.start_listing("a")
    state = hub.listing_state()
    for _ in range(100):
        state = hub.listing_state()
        if state and not state.get("running"):
            break
        await asyncio.sleep(0.01)
    assert state
    assert state["steps"][0]["text"] == "Interner Fehler, siehe Log des Hubs."


async def test_push_appstore(tmp_path: Path) -> None:
    """Texts, screenshots and the build to App Store Connect (admin/appstore.py)."""
    calls: list[tuple[str, str]] = []
    created: dict[str, list[dict[str, Any]]] = {}
    shots: dict[str, int] = {}
    version_state = ["PREPARE_FOR_SUBMISSION"]
    beta_contact: list[dict[str, Any]] = []
    busy_review: list[bool] = []
    review_notes: list[str] = []
    released: list[dict[str, Any]] = []
    made_for = [appstore.VERSION]
    processing: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        calls.append((method, path))
        if request.url.host == "upload.example":
            return httpx.Response(200)
        assert request.headers["authorization"].startswith("Bearer ")
        body: Any = json.loads(request.content) if request.content else None
        if method == "POST" and path == "/v1/betaAppReviewSubmissions" and busy_review:
            detail = "Another build in the same train is already in beta review."
            return httpx.Response(422, json={"errors": [{"detail": detail}]})
        if method == "POST" and path.endswith("/relationships/builds"):
            assert body["data"] == [{"type": "builds", "id": "B1"}]
            return httpx.Response(204)
        if method == "POST":
            kind = path.rsplit("/", 1)[1]
            created.setdefault(kind, []).append(body["data"].get("attributes", {}))
            n = len(created[kind])
            data: dict[str, Any] = {
                "id": f"{kind}-{n}",
                "attributes": body["data"].get("attributes", {}),
            }
            if kind == "betaGroups":
                data["attributes"] = {
                    **data["attributes"],
                    "publicLink": "https://tf.example/join/X",
                }
            if kind == "appScreenshots":
                size = body["data"]["attributes"]["fileSize"]
                data["attributes"] = {
                    "uploadOperations": [
                        {
                            "method": "PUT",
                            "url": f"https://upload.example/{n}",
                            "offset": 0,
                            "length": size,
                            "requestHeaders": [{"name": "Content-Type", "value": "image/png"}],
                        }
                    ]
                }
            return httpx.Response(201, json={"data": data})
        if method == "PATCH" and path == "/v1/ageRatingDeclarations/AGE":
            # Only the questions Apple has; none that it does not know.
            assert body["data"]["attributes"] == {"violenceRealistic": "NONE", "gambling": False}
        if method == "PATCH" and path == "/v1/appInfos/INFO":
            rel = body["data"]["relationships"]
            assert rel["primaryCategory"]["data"]["id"] == "WEATHER"
        if method == "PATCH" and path == "/v1/betaAppReviewDetails/APP":
            # Only what the beta details lack; their own contact e-mail stays.
            beta_contact.append(body["data"]["attributes"])
            if version_state[0] == "REJECTED":
                detail = "'s3cret-pass' is not a valid value for 'demoAccountPassword'"
                return httpx.Response(
                    422, json={"errors": [{"code": "ENTITY_ERROR", "detail": detail}]}
                )
        if method == "PATCH" and path == "/v1/appStoreReviewDetails/RD":
            assert body["data"]["attributes"].keys() == {"notes"}
            review_notes.append(body["data"]["attributes"]["notes"])
        if method == "PATCH" and "/appScreenshots/" in path:
            assert body["data"]["attributes"]["uploaded"] is True
            assert len(body["data"]["attributes"]["sourceFileChecksum"]) == 32
            shots[path] = 1
        if method in ("PATCH", "DELETE"):
            return httpx.Response(
                204 if method == "DELETE" or "relationships" in path else 200, json={"data": {}}
            )
        found: list[dict[str, Any]] = []
        if path == "/v1/apps":
            assert request.url.params["filter[bundleId]"] == stores.PACKAGE
            found = [{"id": "APP"}]
        elif path.endswith("/appInfos"):
            # The app info goes along with the version (in review: no changes).
            found = [{"id": "INFO", "attributes": {"appStoreState": version_state[0]}}]
        elif path.endswith("/appInfoLocalizations"):
            found = [{"id": "INFO-DE", "attributes": {"locale": "de-DE"}}]
        elif path.endswith("/appStoreVersions"):
            found = [
                *released,
                {
                    "id": "V1",
                    "attributes": {
                        "versionString": "1.0",
                        "appVersionState": version_state[0],
                    },
                },
            ]
        elif path.endswith("/appStoreVersionLocalizations"):
            found = [{"id": "VL-DE", "attributes": {"locale": "de-DE"}}]
        elif path.endswith("/appScreenshotSets"):
            found = []
        elif path.endswith("/appScreenshots"):
            found = [{"id": "OLD"}]
        elif path.endswith("/appStoreReviewDetail"):
            attrs = {
                "contactEmail": "ben@example.org",
                "contactPhone": "+49 1",
                "demoAccountName": "reviewer@example.org",
                "demoAccountPassword": "s3cret-pass",
                "demoAccountRequired": True,
            }
            return httpx.Response(200, json={"data": {"id": "RD", "attributes": attrs}})
        elif path.endswith("/betaAppReviewDetail"):
            attrs = {"contactEmail": "beta@example.org", "demoAccountName": None}
            return httpx.Response(200, json={"data": {"id": "APP", "attributes": attrs}})
        elif path.endswith("/ageRatingDeclaration"):
            attrs = {"violenceRealistic": None, "gambling": None, "somethingNew": None}
            return httpx.Response(200, json={"data": {"id": "AGE", "attributes": attrs}})
        elif path == "/v1/builds/B1/preReleaseVersion":
            data = {"id": "T", "attributes": {"version": made_for[0]}}
            return httpx.Response(200, json={"data": data})
        elif path == "/v1/builds" and request.url.params["filter[processingState]"] != "VALID":
            assert request.url.params["filter[preReleaseVersion.version]"] == appstore.VERSION
            found = processing
        elif path == "/v1/builds":
            found = [
                {"id": "B1", "attributes": {"version": "300", "usesNonExemptEncryption": None}}
            ]
        return httpx.Response(200, json={"data": found})

    hub = stores.Stores(
        tmp_path / "store",
        "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    report = await appstore.push_report(hub)
    assert [(s.title, s.state) for s in report.steps] == [("App Store", "warn")]  # no key yet

    hub.vault.put("asc", *stores.parse_asc(_p8(), "2X9R4HXF34", ISSUER), by="a")
    report = await appstore.push_report(hub)
    assert [(s.title, s.state) for s in report.steps] == [
        ("Name und Untertitel", "ok"),
        ("Kategorie", "ok"),
        ("Altersfreigabe", "ok"),
        ("Versionsnummer", "ok"),
        ("Texte und Screenshots de-DE", "ok"),
        ("Texte und Screenshots en-US", "ok"),
        ("Prüfnotizen", "ok"),
        ("Build", "ok"),
        ("TestFlight-Link", "ok"),
        ("TestFlight-Prüfung", "ok"),
        ("Noch in App Store Connect", "warn"),
    ], report.steps
    # The notes for App Review, from app/store/appstore; contact and test account stay.
    assert review_notes[0] == (appstore.APPSTORE / appstore.REVIEW_NOTES).read_text().strip()
    assert len(review_notes[0]) <= appstore.NOTES_MAX
    # The version in preparation takes the app's version (Apple ties it to the build).
    assert report.steps[3].text == f"1.0 → {appstore.VERSION}"
    assert ("PATCH", "/v1/appStoreVersions/V1") in calls
    # The public TestFlight group, made once, with the build in it and sent to review.
    assert report.steps[8].text == "https://tf.example/join/X"
    assert created["betaGroups"][0]["publicLinkEnabled"] is True
    assert ("POST", "/v1/betaGroups/betaGroups-1/relationships/builds") in calls
    assert [a["locale"] for a in created["betaAppLocalizations"]] == ["de-DE", "en-US"]
    assert [a["locale"] for a in created["betaBuildLocalizations"]] == ["de-DE", "en-US"]
    assert len(created["betaAppReviewSubmissions"]) == 1
    # German existed and was changed; English was made.
    assert ("PATCH", "/v1/appInfoLocalizations/INFO-DE") in calls
    assert [a["locale"] for a in created["appInfoLocalizations"]] == ["en-US"]
    assert created["appInfoLocalizations"][0]["name"] == "allskyhub – All-Sky Camera"
    for a in [*created["appInfoLocalizations"]]:
        assert len(a["name"]) <= 30
        assert len(a["subtitle"]) <= 30
    assert [a["locale"] for a in created["appStoreVersionLocalizations"]] == ["en-US"]
    english = created["appStoreVersionLocalizations"][0]
    assert len(english["keywords"]) <= 100
    assert len(english["promotionalText"]) <= 170
    assert "German for now" not in english["description"]
    assert "whatsNew" not in english  # Apple refuses it on an app's first version
    assert {a["screenshotDisplayType"] for a in created["appScreenshotSets"]} == {"APP_IPHONE_67"}
    per_language = len(appstore.screenshots("de-DE"))
    assert per_language >= 3
    assert len(created["appScreenshots"]) == len(shots) == 2 * per_language
    assert calls.count(("DELETE", "/v1/appScreenshots/OLD")) == 2
    assert ("PATCH", "/v1/builds/B1") in calls  # export compliance answered
    assert ("PATCH", "/v1/appStoreVersions/V1/relationships/build") in calls
    assert "appStoreVersions" not in created  # Apple's own 1.0 is used

    # While Apple reviews 1.0 it stays as it is (no new version: Apple says 409), but the
    # build still goes to the public TestFlight group.
    version_state[0] = "WAITING_FOR_REVIEW"
    calls.clear()
    report = await appstore.push_report(hub)
    assert [(s.title, s.state) for s in report.steps] == [
        ("Name und Untertitel", "warn"),  # Apple answers 409 while it reviews
        ("Version", "warn"),
        ("Build", "ok"),
        ("TestFlight-Link", "ok"),
        ("TestFlight-Prüfung", "ok"),
        ("Noch in App Store Connect", "warn"),
    ], report.steps
    assert "appStoreVersions" not in created
    assert not [c for c in calls if "appStoreVersion" in c[1] and c[0] != "GET"]
    assert not [c for c in calls if c[1].startswith(("/v1/appInfoLocalizations", "/v1/appInfos/"))]
    assert ("POST", "/v1/betaGroups/betaGroups-2/relationships/builds") in calls
    # The App Review's contact and test account filled the empty beta fields, both times.
    assert beta_contact[-1] == {
        "contactPhone": "+49 1",
        "demoAccountName": "reviewer@example.org",
        "demoAccountPassword": "s3cret-pass",
        "demoAccountRequired": True,
    }
    assert len(beta_contact) == 2
    assert all("s3cret" not in s.text for s in report.steps)

    # An earlier build of the same version still in beta review: no error, just wait.
    busy_review.append(True)
    report = await appstore.push_report(hub)
    step = next(s for s in report.steps if s.title == "TestFlight-Prüfung")
    assert (step.state, "früherer Build" in step.text) == ("ok", True), step
    busy_review.clear()

    # Apple refusing a copied value: its answer may quote it, so the report does not.
    version_state[0] = "REJECTED"
    report = await appstore.push_report(hub)
    step = next(s for s in report.steps if s.title == "TestFlight-Prüfung")
    assert step.state == "warn"
    assert "HTTP 422" in step.text
    assert all("s3cret" not in s.text for s in report.steps)

    # An update: what's new from app/store/whats_new, in both languages.
    version_state[0] = "PREPARE_FOR_SUBMISSION"
    released.append({"id": "V0", "attributes": {"appVersionState": "READY_FOR_SALE"}})
    created.pop("appStoreVersionLocalizations", None)
    report = await appstore.push_report(hub)
    assert "Neu in dieser Version" not in [s.title for s in report.steps], report.steps
    news = stores.whats_new()
    assert set(news) == {"de-DE", "en-US"}
    assert created["appStoreVersionLocalizations"][0]["whatsNew"] == news["en-US"]

    # Apple's newest build is of the version before: never put into this one, nor to beta
    # review (Planetarino, 2026-12-31).
    made_for[0] = "0.0.1"
    calls.clear()
    report = await appstore.push_report(hub)
    assert (report.steps[-1].title, report.steps[-1].state) == (appstore.OLD_BUILD, "warn")
    assert "(300) ist Version 0.0.1" in report.steps[-1].text
    assert ("PATCH", "/v1/appStoreVersions/V1/relationships/build") not in calls
    assert ("POST", "/v1/betaAppReviewSubmissions") not in calls
    # Its own build is there but not processed yet: just wait.
    processing.append({"id": "B2", "attributes": {"version": "301"}})
    report = await appstore.push_report(hub)
    step = next(s for s in report.steps if s.title == "Build")
    assert (step.state, "Noch kein fertig verarbeiteter" in step.text) == ("warn", True)
    assert ("PATCH", "/v1/appStoreVersions/V1/relationships/build") not in calls


async def test_a_further_app_shares_the_keys(tmp_path: Path) -> None:
    """Benjamin, 2026-10-28: bortle uses the same Apple key, Codemagic token and
    distribution certificate; only bundle id, repository and variable group differ."""
    seen: list[tuple[str, str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        body: Any = json.loads(request.content) if request.content.startswith(b"{") else None
        path = request.url.path
        seen.append((request.method, path, body))
        if request.url.host == "api.appstoreconnect.apple.com":
            if path == "/v1/bundleIds" and request.method == "GET":
                assert request.url.params["filter[identifier]"] == "eu.bortle.app"
                return httpx.Response(200, json={"data": []})
            if path == "/v1/bundleIds":
                return httpx.Response(201, json={"data": {"id": "B2"}})
            if path == "/v1/bundleIds/B2/bundleIdCapabilities":
                push = {"attributes": {"capabilityType": "PUSH_NOTIFICATIONS"}}
                return httpx.Response(200, json={"data": [push]})
            if path == "/v1/apps":
                return httpx.Response(200, json={"data": []})
        if path == "/api/v3/user/apps":
            return httpx.Response(200, json={"data": [{"id": "APP1", "name": "allskyhub"}]})
        if path == "/api/v3/user/teams":
            return httpx.Response(200, json={"data": [{"id": "T1", "name": "Sternwarte"}]})
        if path == "/apps":
            return httpx.Response(200, json={"_id": "APP2"})
        if path == "/api/v3/apps/APP2/variable-groups" and request.method == "GET":
            return httpx.Response(200, json={"data": []})
        if path == "/api/v3/apps/APP2/variable-groups":
            return httpx.Response(201, json={"data": {"id": "G2"}})
        if path == "/api/v3/variable-groups/G2/variables" and request.method == "GET":
            return httpx.Response(200, json={"data": []})
        if path == "/api/v3/variable-groups/G2/variables":
            return httpx.Response(201, json={"data": []})
        if path == "/api/v3/apps/APP2/builds":
            return httpx.Response(202, json={"data": {"id": "BUILD2"}})
        return httpx.Response(404, json={"message": f"unexpected {path}"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    hub = stores.Stores(tmp_path, "benhartwich/allskyhub", client)
    hub.vault.put("asc", *stores.parse_asc(_p8(), "2X9R4HXF34", ISSUER), by="a")
    hub.vault.put("codemagic", *stores.parse_codemagic("abcdefghijklmnopqrstuvwxyz0123"), by="a")
    hub.vault.update_meta("codemagic", app_id="APP1")
    bortle = stores.OTHER_APPS["bortle"]

    # Its Firebase identifiers (from the admin page's files) go along in plain sight.
    hub.vault.write_json(bortle.fcm_file, {"sender_id": "5678", "ios_app_id": "1:5678:ios:b1"})
    report = await hub.setup_other(bortle, "a")
    states = {s.title: s.state for s in report.steps}
    assert states == {
        "Schlüssel des iOS-Zertifikats": "ok",
        "bortle: Android-Upload-Schlüssel": "ok",  # its own, not allskyhub's
        "Bundle-ID": "ok",
        "Push-Benachrichtigungen": "ok",
        "App-Store-Connect-API-Schlüssel": "warn",
        "Codemagic-API-Token": "ok",
        "Codemagic-Gruppe bortle_store": "ok",
        "bortle: Demo-Konto für Screenshots": "warn",  # not entered yet
    }, report.steps
    assert ("POST", "/v1/bundleIds", {"data": {"type": "bundleIds", "attributes": {
        "identifier": "eu.bortle.app", "name": "bortle", "platform": "IOS"}}}) in seen  # fmt: skip
    assert ("POST", "/apps", {"repositoryUrl": "https://github.com/benhartwich/bortle-app.git",
                              "teamId": "T1"}) in seen  # fmt: skip
    assert ("POST", "/api/v3/apps/APP2/variable-groups", {"name": "bortle_store"}) in seen
    names = {
        v["name"]
        for m, p, b in seen
        if m == "POST" and p == "/api/v3/variable-groups/G2/variables" and b["secure"]
        for v in b["variables"]
    }
    assert names == {
        "APP_STORE_CONNECT_PRIVATE_KEY",
        "APP_STORE_CONNECT_KEY_IDENTIFIER",
        "APP_STORE_CONNECT_ISSUER_ID",
        "CERTIFICATE_PRIVATE_KEY",
    }
    assert ("POST", "/api/v3/variable-groups/G2/variables", {"secure": False, "variables": [
        {"name": "BORTLE_FCM_SENDER_ID", "value": "5678"},
        {"name": "BORTLE_FCM_IOS_APP_ID", "value": "1:5678:ios:b1"}]}) in seen  # fmt: skip
    meta = hub.vault.meta("codemagic") or {}
    assert (meta["app_id"], meta["bortle_app_id"]) == ("APP1", "APP2")  # allskyhub's stays
    assert "Neue App, Bundle-ID eu.bortle.app, Name bortle" in " ".join(
        s.text for s in report.steps
    )

    assert await hub.build("ios", "a", app=bortle) == "BUILD2"
    assert ("POST", "/api/v3/apps/APP2/builds", {"workflow_id": "ios-release",
                                                 "branch": "main"}) in seen  # fmt: skip
    assert hub.vault.builds()[0]["app"] == "bortle"


async def test_admin_page_offers_the_further_app(
    app: FastAPI,
    client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    email = await make_account(client)
    monkeypatch.setattr(settings, "admin_emails", email)
    monkeypatch.setitem(app_state(app), "stores", stores.Stores(tmp_path, "benhartwich/allskyhub"))
    page = await client.get("/admin/apps")
    assert 'id="app-bortle"' in page.text
    # Five apps, both stores, and Planetarino for Apple TV: in the card and in "Was ist zu tun?".
    assert page.text.count("Noch nicht eingerichtet.") == 22
    page = await client.get("/admin")
    token = csrf_from(page.text)
    r = await client.post(
        follow_redirects=True,
        url="/admin/stores-other",
        data={"csrf_token": token, "app": "nope", "action": "setup"},
    )
    assert r.status_code == 400
    r = await client.post(
        follow_redirects=True,
        url="/admin/stores-other",
        data={"csrf_token": token, "app": "bortle", "action": "build"},
    )
    assert r.status_code == 400
    assert "einrichten" in r.text


async def test_push_capability_on_and_old_profiles_gone(tmp_path: Path) -> None:
    """Stage 5: push for the bundle id; profiles made before it lack it and go."""
    seen: list[tuple[str, str]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        seen.append((request.method, path))
        if path == "/v1/bundleIds":
            attrs = {"identifier": "org.allskyhub.app"}
            return httpx.Response(200, json={"data": [{"id": "B1", "attributes": attrs}]})
        if path == "/v1/bundleIds/B1/bundleIdCapabilities":
            caps = [{"attributes": {"capabilityType": "IN_APP_PURCHASE"}}]
            return httpx.Response(200, json={"data": caps})
        if path == "/v1/bundleIdCapabilities":
            body = json.loads(request.content)
            assert body["data"]["attributes"]["capabilityType"] == "PUSH_NOTIFICATIONS"
            return httpx.Response(201, json={"data": {"id": "C1"}})
        if path == "/v1/bundleIds/B1/profiles":
            return httpx.Response(200, json={"data": [{"id": "P1"}, {"id": "P2"}]})
        if path.startswith("/v1/profiles/"):
            return httpx.Response(204)
        if path == "/v1/apps":
            return httpx.Response(200, json={"data": [{"id": "A1"}]})
        return httpx.Response(404, json={"message": path})

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    hub = stores.Stores(tmp_path, "benhartwich/allskyhub", client)
    hub.vault.put("asc", *stores.parse_asc(_p8(), "2X9R4HXF34", ISSUER), by="a")
    report = await hub.setup("a")
    step = next(s for s in report.steps if s.title == "Push-Benachrichtigungen")
    assert step.state == "ok"
    assert "2 alte Profile gelöscht" in step.text
    assert ("DELETE", "/v1/profiles/P1") in seen
    assert ("DELETE", "/v1/profiles/P2") in seen


ENTITLEMENTS = b"""<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>com.apple.developer.associated-domains</key>
<array><string>applinks:currywursttest.com</string></array>
</dict></plist>"""


def _setup_answers(
    seen: list[tuple[str, str]], switched: list[str], repo_status: int = 200
) -> httpx.MockTransport:
    """Apple, GitHub and Codemagic for a private app's setup; Codemagic knows no app."""

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        seen.append((request.method, path))
        if request.url.host == "api.github.com":
            assert request.headers["authorization"].startswith("Bearer github_pat_")
            if path == "/repos/benhartwich/currywursttest-app":
                return httpx.Response(repo_status, json={})
            if path.endswith("/contents/ios/Runner/Runner.entitlements"):
                assert request.url.params["ref"] == "main"
                return httpx.Response(200, content=ENTITLEMENTS)
        if path == "/v1/bundleIds" and request.method == "GET":
            return httpx.Response(200, json={"data": []})
        if path == "/v1/bundleIds":
            return httpx.Response(201, json={"data": {"id": "B9"}})
        if path == "/v1/bundleIds/B9/bundleIdCapabilities":
            return httpx.Response(200, json={"data": []})
        if path == "/v1/bundleIdCapabilities":
            switched.append(json.loads(request.content)["data"]["attributes"]["capabilityType"])
            return httpx.Response(201, json={"data": {"id": "C"}})
        if path == "/v1/bundleIds/B9/profiles":
            return httpx.Response(200, json={"data": [{"id": "P1"}]})
        if path.startswith("/v1/profiles/"):
            return httpx.Response(204)
        if path == "/v1/apps":
            return httpx.Response(200, json={"data": []})
        if path == "/api/v3/user/apps":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(404, json={"message": path})

    return httpx.MockTransport(answer)


async def test_setup_reads_the_capabilities_from_the_entitlements(tmp_path: Path) -> None:
    """Benjamin, 2026-10-30: "Einrichten" went wrong three times for Currywurst Test. Its
    entitlements name Associated Domains, so that is switched on (right after registering,
    old profiles go once); the token's access is checked; a private repository is not added
    to Codemagic by its address, which Codemagic cannot read."""
    seen: list[tuple[str, str]] = []
    switched: list[str] = []
    client = httpx.AsyncClient(transport=_setup_answers(seen, switched))
    hub = stores.Stores(tmp_path, "benhartwich/allskyhub", client)
    hub.vault.put("asc", *stores.parse_asc(_p8(), "2X9R4HXF34", ISSUER), by="a")
    hub.vault.put("github", *stores.parse_github("github_pat_" + "a" * 40), by="a")
    hub.vault.put("codemagic", *stores.parse_codemagic("c" * 40), by="a")
    report = await hub.setup_other(stores.OTHER_APPS["currywursttest"], "a")
    states = {s.title: s.state for s in report.steps}
    assert switched == ["PUSH_NOTIFICATIONS", "ASSOCIATED_DOMAINS"]
    assert states[stores.GITHUB_ACCESS] == "ok"
    assert states["Associated Domains"] == "ok"
    assert seen.count(("DELETE", "/v1/profiles/P1")) == 1
    assert states[stores.TITLES["codemagic"]] == "fail"
    step = next(s for s in report.steps if s.title == stores.TITLES["codemagic"])
    assert "GitHub-Integration" in step.text
    assert not any(m == "POST" and p == "/apps" for m, p in seen)  # never by its address


async def test_github_away_still_checks_apple(tmp_path: Path) -> None:
    """allsky's review of #367: a GitHub timeout must not skip the Apple checks."""
    seen: list[tuple[str, str]] = []
    inner = _setup_answers(seen, [])

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            raise httpx.ConnectTimeout("slow", request=request)
        return inner.handle_request(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    hub = stores.Stores(tmp_path, "benhartwich/allskyhub", client)
    hub.vault.put("asc", *stores.parse_asc(_p8(), "2X9R4HXF34", ISSUER), by="a")
    hub.vault.put("github", *stores.parse_github("github_pat_" + "a" * 40), by="a")
    report = await hub.setup_other(stores.OTHER_APPS["currywursttest"], "a")
    states = {s.title: s.state for s in report.steps}
    assert states[stores.GITHUB_ACCESS] == "warn"
    assert states["Bundle-ID"] == "ok"
    assert states["Push-Benachrichtigungen"] == "ok"


async def test_entitlements_timeout_names_access_once(tmp_path: Path) -> None:
    """allsky's review of #368: access read, then the entitlements time out; one
    "GitHub-Zugriff" (ok), the capabilities fall back to the base set."""
    seen: list[tuple[str, str]] = []
    inner = _setup_answers(seen, [])

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("Runner.entitlements"):
            raise httpx.ReadTimeout("slow", request=request)
        return inner.handle_request(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    hub = stores.Stores(tmp_path, "benhartwich/allskyhub", client)
    hub.vault.put("asc", *stores.parse_asc(_p8(), "2X9R4HXF34", ISSUER), by="a")
    hub.vault.put("github", *stores.parse_github("github_pat_" + "a" * 40), by="a")
    report = await hub.setup_other(stores.OTHER_APPS["currywursttest"], "a")
    access = [s.state for s in report.steps if s.title == stores.GITHUB_ACCESS]
    assert access == ["ok"]
    states = {s.title: s.state for s in report.steps}
    assert states["Fähigkeiten"] == "warn"
    assert states["Push-Benachrichtigungen"] == "ok"


async def test_setup_names_a_token_without_access(tmp_path: Path) -> None:
    seen: list[tuple[str, str]] = []
    client = httpx.AsyncClient(transport=_setup_answers(seen, [], repo_status=404))
    hub = stores.Stores(tmp_path, "benhartwich/allskyhub", client)
    hub.vault.put("github", *stores.parse_github("github_pat_" + "a" * 40), by="a")
    report = await hub.setup_other(stores.OTHER_APPS["currywursttest"], "a")
    step = next(s for s in report.steps if s.title == stores.GITHUB_ACCESS)
    assert step.state == "fail"
    assert "Repository access" in step.text
    assert not any(p.endswith("Runner.entitlements") for _, p in seen)


async def test_admin_enters_push_and_turnstile(
    app: FastAPI,
    client: httpx.AsyncClient,
    new_client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Benjamin, 2026-10-28: Firebase and Turnstile from the admin page, at once."""
    from allskyhub_server.push.notify import Notifier

    email = await make_account(client)
    monkeypatch.setattr(settings, "admin_emails", email)
    monkeypatch.setitem(app_state(app), "stores", stores.Stores(tmp_path, "benhartwich/allskyhub"))
    app.state.notifier = Notifier(app.state.sessionmaker, None)
    page = await client.get("/admin")
    assert "Push und Melder-Registrierung" in page.text
    token = csrf_from(page.text)
    assert (await new_client.get("/api/v1/push/config")).status_code == 404
    assert (await new_client.get("/melden/konto")).status_code == 404

    account = _play_json()  # a service account like Firebase's
    r = await client.post(
        follow_redirects=True,
        url="/admin/stores/fcm",
        data={"csrf_token": token, "password": PASSWORD},
        files={"file": ("firebase.json", account, "application/json")},
    )
    assert "Push-Nachrichten senden" in r.text
    assert "PRIVATE KEY" not in r.text
    assert app.state.notifier.enabled
    r = await client.post(
        follow_redirects=True, url="/admin/stores-fcm-app",
        data={"csrf_token": token, "sender_id": "1234", "android_app_id": "1:1234:android:ab",
              "android_api_key": "AIzaSyA-android"},
    )  # fmt: skip
    assert "Kennungen der App gespeichert" in r.text
    config = (await new_client.get("/api/v1/push/config")).json()
    assert (config["project_id"], config["sender_id"]) == ("allskyhub-store", "1234")
    assert config["android_api_key"] == "AIzaSyA-android"
    bad = await client.post(
        follow_redirects=True,
        url="/admin/stores-fcm-app",
        data={"csrf_token": token, "sender_id": "<script>"},
    )
    assert bad.status_code == 400

    # Firebase's own files instead: the project lists bortle's apps too.
    services = {
        "project_info": {"project_number": "5678", "project_id": "shared"},
        "client": [
            {"client_info": {"mobilesdk_app_id": "1:5678:android:b0",
                             "android_client_info": {"package_name": "eu.bortle.app"}},
             "api_key": [{"current_key": "AIzaSyB-bortle"}]},
            {"client_info": {"mobilesdk_app_id": "1:5678:android:a1",
                             "android_client_info": {"package_name": "org.allskyhub.app"}},
             "api_key": [{"current_key": "AIzaSyA-android2"}]},
        ],
    }  # fmt: skip
    plist = plistlib.dumps(
        {"BUNDLE_ID": "org.allskyhub.app", "GCM_SENDER_ID": "5678",
         "GOOGLE_APP_ID": "1:5678:ios:c2", "API_KEY": "AIzaSyC-ios"}
    )  # fmt: skip
    r = await client.post(
        follow_redirects=True, url="/admin/stores-fcm-app",
        data={"csrf_token": token},
        files={"android_file": ("google-services.json", json.dumps(services), "application/json"),
               "ios_files": ("GoogleService-Info.plist", plist, "application/xml")},
    )  # fmt: skip
    assert "Kennungen der App gespeichert" in r.text, r.text
    config = (await new_client.get("/api/v1/push/config")).json()
    assert (config["sender_id"], config["android_app_id"], config["android_api_key"]) == (
        "5678", "1:5678:android:a1", "AIzaSyA-android2")  # fmt: skip
    assert (config["ios_app_id"], config["ios_api_key"]) == ("1:5678:ios:c2", "AIzaSyC-ios")
    # bortle's entries go to its own file, for its builds' --dart-define.
    bortle = stores.OTHER_APPS["bortle"]
    assert app.state.stores.vault.read_json(bortle.fcm_file) == {
        "project_id": "shared", "sender_id": "5678",
        "android_app_id": "1:5678:android:b0", "android_api_key": "AIzaSyB-bortle",
    }  # fmt: skip
    bortle_plist = plistlib.dumps(
        {"BUNDLE_ID": "eu.bortle.app", "GCM_SENDER_ID": "5678", "PROJECT_ID": "shared",
         "GOOGLE_APP_ID": "1:5678:ios:b1", "API_KEY": "AIzaSyD-bortle"}
    )  # fmt: skip
    r = await client.post(
        follow_redirects=True,
        url="/admin/stores-fcm-app",
        data={"csrf_token": token},
        files={"ios_files": ("GoogleService-Info.plist", bortle_plist, "application/xml")},
    )
    assert r.status_code == 200
    assert "für bortle gespeichert" in r.text
    assert stores.fcm_defines(bortle, app.state.stores.vault.read_json(bortle.fcm_file)) == {
        "BORTLE_FCM_PROJECT_ID": "shared", "BORTLE_FCM_SENDER_ID": "5678",
        "BORTLE_FCM_ANDROID_APP_ID": "1:5678:android:b0",
        "BORTLE_FCM_ANDROID_API_KEY": "AIzaSyB-bortle",
        "BORTLE_FCM_IOS_APP_ID": "1:5678:ios:b1", "BORTLE_FCM_IOS_API_KEY": "AIzaSyD-bortle",
    }  # fmt: skip
    # allskyhub's stay as they were.
    assert (await new_client.get("/api/v1/push/config")).json()["ios_app_id"] == "1:5678:ios:c2"
    unknown = plistlib.dumps({"BUNDLE_ID": "com.example", "GCM_SENDER_ID": "5678"})
    r = await client.post(
        follow_redirects=True,
        url="/admin/stores-fcm-app",
        data={"csrf_token": token},
        files={"ios_files": ("GoogleService-Info.plist", unknown, "application/xml")},
    )
    assert r.status_code == 400
    assert "nicht zur iOS-App org.allskyhub.app" in r.text
    other = plistlib.dumps({"BUNDLE_ID": "org.allskyhub.app", "GCM_SENDER_ID": "9999",
                            "GOOGLE_APP_ID": "1:9999:ios:x", "API_KEY": "AIzaSyX"})  # fmt: skip
    r = await client.post(
        follow_redirects=True, url="/admin/stores-fcm-app",
        data={"csrf_token": token},
        files={"android_file": ("google-services.json", json.dumps(services), "application/json"),
               "ios_files": ("GoogleService-Info.plist", other, "application/xml")},
    )  # fmt: skip
    assert "verschiedenen Projekten" in r.text
    r = await client.post(
        follow_redirects=True,
        url="/admin/stores-fcm-app",
        data={"csrf_token": token},
        files={"ios_files": ("GoogleService-Info.plist", b"<not a plist", "application/xml")},
    )
    assert "keine Plist-Datei" in r.text

    r = await client.post(
        follow_redirects=True, url="/admin/stores/turnstile",
        data={"csrf_token": token, "password": PASSWORD, "site_key": "0x4AAAAAAAsite",
              "token": "0x4AAAAAAAsecret-value"},
    )  # fmt: skip
    assert "Melder-Registrierung (/melden/konto) ist offen" in r.text
    assert "0x4AAAAAAAsecret-value" not in r.text
    assert "0x4AAAAAAAsite" in r.text  # the public site key shows
    signup = await new_client.get("/melden/konto")
    assert signup.status_code == 200
    assert 'data-sitekey="0x4AAAAAAAsite"' in signup.text
    assert stores.TITLES["fcm"] in (await client.get("/admin")).text


def _bortle_tarball(leave_out: str = "") -> bytes:
    """Like GitHub's tarball of bortle-app main: store/ plus things to leave out."""
    import io
    import tarfile

    png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + (1080).to_bytes(4) + (2400).to_bytes(4) + b"rest"
    files = {
        "store/play/icon.png": png,
        "lib/main.dart": b"void main() {}",
        "pubspec.yaml": b"name: bortle\nversion: 0.3.0+4\n",
        "ios/Runner.xcodeproj/project.pbxproj": b'TARGETED_DEVICE_FAMILY = "1,2";\n',
        "../evil.txt": b"outside",
    }
    for lang in ("de-DE", "en-US"):
        files |= {
            f"store/play/{lang}/title.txt": b"bortle",
            f"store/play/{lang}/short_description.txt": b"Astro-Cockpit",
            f"store/play/{lang}/full_description.txt": b"Plane und verfolge deine Nacht.",
            f"store/play/{lang}/feature.png": png,
            f"store/play/{lang}/screenshots/01.png": png,
            f"store/play/{lang}/screenshots/02.png": png,
            f"store/appstore/{lang}/name.txt": b"bortle",
            f"store/appstore/{lang}/subtitle.txt": b"Astrofotografie",
            f"store/appstore/{lang}/keywords.txt": b"astro,teleskop",
            f"store/appstore/{lang}/promotional_text.txt": b"Neu",
        }
    files.pop(leave_out, None)
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(f"bortle-app-43d8cab/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        link = tarfile.TarInfo("bortle-app-43d8cab/store/link")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        tar.addfile(link)
    return out.getvalue()


async def test_bortle_play_listing_from_its_repository(tmp_path: Path) -> None:
    seen: list[tuple[str, str]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        seen.append((request.method, f"{request.url.host}{path}"))
        if request.url.host == "codeload.github.com":
            assert path == "/benhartwich/bortle-app/tar.gz/refs/heads/main"
            return httpx.Response(200, content=_bortle_tarball())
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "t"})
        assert "org.allskyhub.app" not in path
        if path.endswith("/applications/eu.bortle.app/edits"):
            return httpx.Response(200, json={"id": "E9"})
        if path.endswith("/edits/E9/details"):
            assert json.loads(request.content)["contactEmail"] == "info@bortle.eu"
            return httpx.Response(200, json={})
        if "/edits/E9/listings/" in path or path.endswith("/edits/E9:commit"):
            return httpx.Response(200, json={})
        return httpx.Response(404, json={"error": {"message": path}})

    hub = stores.Stores(
        tmp_path / "store",
        "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    hub.vault.put("play", *stores.parse_play(_play_json()), by="a")
    report = await hub.push_listing(stores.OTHER_APPS["bortle"])
    states = {s.title: (s.state, s.text) for s in report.steps}
    assert states["Store-Eintrag de-DE"] == (
        "ok", "„bortle“: Texte, Icon, Grafik und 2 Screenshots"
    )  # fmt: skip
    assert "Screenshots" not in states  # two each are enough
    extracted = tmp_path / "store" / "listings" / "bortle"
    assert (extracted / "store" / "play" / "icon.png").is_file()
    assert not (extracted / "lib").exists()
    assert not (extracted / "store" / "link").exists()
    assert not (tmp_path / "store" / "listings" / "evil.txt").exists()


async def test_listing_without_its_feature_graphic_names_the_file(tmp_path: Path) -> None:
    """currywursttest, 2026-11-23: a missing feature.png was an internal error halfway
    through the push; now it is named, before Google is asked for an edit."""
    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.host == "codeload.github.com":
            return httpx.Response(200, content=_bortle_tarball("store/play/en-US/feature.png"))
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "t"})
        return httpx.Response(500)

    hub = stores.Stores(
        tmp_path / "store",
        "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    hub.vault.put("play", *stores.parse_play(_play_json()), by="a")
    report = await hub.push_listing(stores.OTHER_APPS["bortle"])
    states = {s.title: (s.state, s.text) for s in report.steps}
    assert states["Store-Eintrag"] == ("fail", "Im Repository fehlt play/en-US/feature.png.")
    assert not any(p.endswith("/edits") for p in seen)


async def test_bortle_app_store_push_uses_its_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Path, Path, appstore.Profile]] = []

    async def fake_push(
        client: object, auth: object, report: stores.Report, root: Path, play: Path,
        p: appstore.Profile, made: Path | None = None, ipad: bool = False,
        automatic: bool = False,
    ) -> None:  # fmt: skip
        calls.append((root, play, p))
        assert ipad  # bortle's Xcode project says iPad too
        report.add("Name und Untertitel", "ok", "de-DE, en-US")

    monkeypatch.setattr(appstore, "push", fake_push)

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_bortle_tarball())

    hub = stores.Stores(
        tmp_path / "store",
        "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    hub.vault.put("asc", *stores.parse_asc(_p8(), "2X9R4HXF34", ISSUER), by="a")
    report = await appstore.push_report(hub, stores.OTHER_APPS["bortle"])
    assert report.ok
    [(root, play, p)] = calls
    assert (root / "de-DE" / "name.txt").read_text() == "bortle"
    assert appstore.texts("de-DE", root, play)["description"] == "Plane und verfolge deine Nacht."
    assert (p.package, p.privacy_url, p.categories) == (
        "eu.bortle.app", "https://bortle.eu/privacy", ("PHOTO_AND_VIDEO", "UTILITIES"),
    )  # fmt: skip
    assert p.state_file == "appstore-bortle.json"
    assert appstore.profile(None) is appstore.ALLSKYHUB


async def test_other_app_android_release(
    app: FastAPI,
    client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """bortle's App Bundle through the same spool: its own key, request line and answers."""
    email = await make_account(client)
    monkeypatch.setattr(settings, "admin_emails", email)
    out = tmp_path / "release"
    hub = stores.Stores(tmp_path / "store", "benhartwich/allskyhub", release_out=out)
    monkeypatch.setitem(app_state(app), "stores", hub)
    bortle = stores.OTHER_APPS["bortle"]
    token = csrf_from((await client.get("/admin")).text)
    form = {"csrf_token": token, "app": "bortle", "action": "android"}

    assert (
        await client.post(follow_redirects=True, url="/admin/stores-other", data=form)
    ).status_code == 400  # no key
    hub.ensure_keys(stores.Report(), email)  # allskyhub's key is not bortle's
    assert (
        await client.post(follow_redirects=True, url="/admin/stores-other", data=form)
    ).status_code == 400
    secret, meta = stores.make_android_upload(bortle.title)
    hub.vault.put(bortle.android_upload, secret, meta, email)
    r = await client.post(follow_redirects=True, url="/admin/stores-other", data=form)
    assert r.status_code == 200, r.text
    spool = tmp_path / "android-release"
    assert (spool / "request").read_text() == f"app=bortle\n{email}\n"
    assert hub.android_job(bortle).state == "requested"
    assert hub.android_job().state == "idle"
    assert "Android-Release bauen" not in r.text  # one build at a time, either app
    build = {"csrf_token": token, "platform": "android"}
    assert (
        await client.post(follow_redirects=True, url="/admin/stores-build", data=build)
    ).status_code == 400

    (spool / "request").unlink()
    answers = tmp_path / "release-bortle"
    answers.mkdir()
    (answers / "state").write_text("built\n")
    (answers / "log").write_text("bortle-13.aab gebaut.\n")
    (answers / "bortle-13.aab").write_bytes(b"bortle bundle")
    latest = {"build": 13, "version": "0.2.0", "commit": "be1070c", "size": 13}
    (answers / "latest.json").write_text(json.dumps({**latest, "file": "bortle-13.aab"}))
    page = await client.get("/admin/apps")
    assert 'href="/admin/stores-android/bortle-13.aab"' in page.text
    assert "bortle-13.aab gebaut." in page.text
    assert "Build 13 ist gebaut. Google kennt die App noch nicht" in page.text
    r = await client.get("/admin/stores-android/bortle-13.aab")
    assert r.content == b"bortle bundle"
    # Names choose the folder: an allskyhub name never reaches bortle's, and back.
    assert (await client.get("/admin/stores-android/allskyhub-13.aab")).status_code == 404
    assert hub.android_job().latest is None


async def test_play_upload_same_version_again(tmp_path: Path) -> None:
    """A rebuild of the same commit gets the same version code; Google has it already."""
    aab = tmp_path / "bortle-17.aab"
    aab.write_bytes(b"bundle")
    hub = stores.Stores(tmp_path / "store", "benhartwich/allskyhub")
    hub.vault.put("play", *stores.parse_play(_play_json()), by="a")
    seen: list[tuple[str, str]] = []
    play = _play_answers(seen)
    used = {"error": {"code": 403, "message": "Version code 17 has already been used."}}

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/edits/E1/bundles"):
            seen.append((request.method, request.url.path))
            return httpx.Response(403, json=used)
        return play.handle_request(request)

    hub._client = httpx.AsyncClient(transport=httpx.MockTransport(answer))  # pyright: ignore[reportPrivateUsage]
    code, text = await hub.play_upload(aab, "eu.bortle.app")
    assert code == 0
    assert "Google schon" in text
    assert not any(p.endswith(":commit") for _, p in seen)


async def test_play_upload_other_package(tmp_path: Path) -> None:
    aab = tmp_path / "bortle-13.aab"
    aab.write_bytes(b"bundle")
    hub = stores.Stores(tmp_path / "store", "benhartwich/allskyhub")
    hub.vault.put("play", *stores.parse_play(_play_json()), by="a")
    seen: list[tuple[str, str]] = []
    hub._client = httpx.AsyncClient(transport=_play_answers(seen))  # pyright: ignore[reportPrivateUsage]
    code, _ = await hub.play_upload(aab, "eu.bortle.app")
    assert code == 0
    assert seen[-1] == ("POST", "/androidpublisher/v3/applications/eu.bortle.app/edits/E1:commit")


async def test_submit_to_apple_review(tmp_path: Path) -> None:
    """Benjamin, 2026-10-28: "danach apple und android einreichen" from the hub."""
    seen: list[tuple[str, str, Any]] = []
    version_build: dict[str, Any] = {"data": {"id": "B1", "attributes": {"version": "57"}}}
    current = {"name": "0.2.0"}  # bortle's fallback; no listing fetched here

    def answer(request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        body = json.loads(request.content) if request.content else None
        seen.append((method, path, body))
        if path == "/v1/apps":
            return httpx.Response(200, json={"data": [{"id": "A1"}]})
        if path == "/v1/apps/A1/appStoreVersions":
            return httpx.Response(200, json={"data": [{"id": "V1", "attributes": {
                "versionString": current["name"],
                "appVersionState": "PREPARE_FOR_SUBMISSION"}}]})  # fmt: skip
        if path == "/v1/appStoreVersions/V1/build":
            return httpx.Response(200, json=version_build)
        if path == "/v1/apps/A1/reviewSubmissions":
            return httpx.Response(200, json={"data": []})
        if path == "/v1/reviewSubmissions" and method == "POST":
            return httpx.Response(201, json={"data": {"id": "S1"}})
        if path == "/v1/reviewSubmissions/S1/items":
            return httpx.Response(200, json={"data": []})
        if path == "/v1/reviewSubmissionItems":
            return httpx.Response(201, json={"data": {"id": "I1"}})
        if path == "/v1/reviewSubmissions/S1" and method == "PATCH":
            return httpx.Response(200, json={"data": {"id": "S1"}})
        return httpx.Response(404)

    hub = stores.Stores(
        tmp_path / "store",
        "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    assert (await appstore.submit_report(hub)).steps[0].state == "warn"  # no key yet
    hub.vault.put("asc", *stores.parse_asc(_p8(), "2X9R4HXF34", ISSUER), by="a")
    report = await appstore.submit_report(hub, stores.OTHER_APPS["bortle"])
    assert [(s.state, s.text) for s in report.steps] == [
        ("ok", "Version 0.2.0 mit Build 57 ist zur Prüfung eingereicht.")
    ]
    assert ("GET", "/v1/apps", None) in seen
    assert seen[-1] == ("PATCH", "/v1/reviewSubmissions/S1", {"data": {
        "type": "reviewSubmissions", "id": "S1", "attributes": {"submitted": True}}})  # fmt: skip
    item = next(b for _, p, b in seen if p == "/v1/reviewSubmissionItems")
    assert item["data"]["relationships"]["appStoreVersion"]["data"]["id"] == "V1"

    # A version still under its old number is never submitted: the push renames it first.
    seen.clear()
    report = await appstore.submit_report(hub)  # allskyhub's version is appstore.VERSION
    assert [(s.title, s.state) for s in report.steps] == [(appstore.OUTDATED, "warn")]
    assert f"Version 0.2.0 ist noch nicht {appstore.VERSION}" in report.steps[0].text
    assert not [m for m, _, _ in seen if m in ("POST", "PATCH")]
    current["name"] = appstore.VERSION

    # Apple refuses the item and names the reasons only as associated errors.
    refused = {"errors": [{"status": "409", "detail": "This resource cannot be reviewed.",
        "meta": {"associatedErrors": {"/v1/appStoreVersions/V1": [
            {"code": "ENTITY_ERROR.ATTRIBUTE.REQUIRED", "detail": "App privacy is missing."},
            {"detail": "Pricing is missing."}]}}}]}  # fmt: skip
    hub._client = httpx.AsyncClient(  # pyright: ignore[reportPrivateUsage]
        transport=httpx.MockTransport(
            lambda r: (
                httpx.Response(409, json=refused)
                if r.url.path == "/v1/reviewSubmissionItems"
                else answer(r)
            )
        )
    )
    report = await appstore.submit_report(hub)
    assert report.steps[0].text == (
        "Version zur Einreichung: HTTP 409: This resource cannot be reviewed. – "
        "App privacy is missing. Pricing is missing."
    )

    version_build["data"] = None  # no build chosen yet
    report = await appstore.submit_report(hub)
    assert report.steps[0].state == "fail"
    assert "noch keinen Build" in report.steps[0].text


async def test_withdraw_an_outdated_waiting_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Benjamin, 2026-10-28: 1.0 waited for review with an old build while 1.1.0 was built;
    submitting takes 1.0 back so the push can rename it and attach the new build."""
    monkeypatch.setattr(appstore, "WITHDRAW_PAUSE", 0)
    seen: list[tuple[str, str, Any]] = []
    state: dict[str, Any] = {"version": "WAITING_FOR_REVIEW", "polls": 0, "name": "1.0"}

    def answer(request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        body = json.loads(request.content) if request.content else None
        seen.append((method, path, body))
        version = {"id": "V1", "attributes": {
            "versionString": state["name"], "appVersionState": state["version"]}}  # fmt: skip
        if path == "/v1/apps":
            return httpx.Response(200, json={"data": [{"id": "A1"}]})
        if path == "/v1/apps/A1/appStoreVersions":
            return httpx.Response(200, json={"data": [version]})
        if path == "/v1/apps/A1/reviewSubmissions":
            assert request.url.params["filter[state]"] == "WAITING_FOR_REVIEW"
            return httpx.Response(200, json={"data": [{"id": "S0"}]})
        if path == "/v1/reviewSubmissions/S0" and method == "PATCH":
            return httpx.Response(200, json={"data": {"id": "S0"}})
        if path == "/v1/appStoreVersions/V1":
            state["polls"] += 1
            if state["polls"] > 1:  # Apple hands it back a moment later
                state["version"] = "DEVELOPER_REJECTED"
            return httpx.Response(200, json={"data": version})
        return httpx.Response(404)

    hub = stores.Stores(
        tmp_path / "store",
        "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    hub.vault.put("asc", *stores.parse_asc(_p8(), "2X9R4HXF34", ISSUER), by="a")
    report = await appstore.submit_report(hub)
    assert [(s.title, s.state) for s in report.steps] == [(appstore.WITHDRAWN, "warn")]
    assert f"Die Übertragung von {appstore.VERSION} läuft" in report.steps[0].text
    assert "erst gleich frei" not in report.steps[0].text
    cancel = {"data": {"type": "reviewSubmissions", "id": "S0", "attributes": {"canceled": True}}}
    assert ("PATCH", "/v1/reviewSubmissions/S0", cancel) in seen
    assert state["polls"] == 3

    # Apple takes longer to hand it back: still withdrawn, and the push comes next.
    state.update(version="WAITING_FOR_REVIEW", polls=-100)
    report = await appstore.submit_report(hub)
    assert [(s.title, s.state) for s in report.steps] == [(appstore.WITHDRAWN, "warn")]
    assert "erst gleich frei" in report.steps[0].text

    # The current version waiting for review stays there; bortle's comes from its pubspec.
    state.update(version="WAITING_FOR_REVIEW", polls=0, name="0.3.0")
    listing = tmp_path / "store" / "listings" / "bortle"
    listing.mkdir(parents=True)
    (listing / "pubspec.yaml").write_text("name: bortle\nversion: 0.3.0+4\n")
    seen.clear()
    report = await appstore.submit_report(hub, stores.OTHER_APPS["bortle"])
    assert [(s.state, s.text) for s in report.steps] == [
        ("ok", "Version 0.3.0 ist schon bei Apple (WAITING_FOR_REVIEW).")
    ]
    assert not [m for m, _, _ in seen if m == "PATCH"]


async def test_submit_to_play_production(tmp_path: Path) -> None:
    seen: list[tuple[str, str, Any]] = []
    draft_only = False
    at_commit = False
    by_hand = False
    puts_status: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.host == "oauth2.googleapis.com":  # a form, not JSON
            return httpx.Response(200, json={"access_token": "t"})
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, path, body))
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "t"})
        if path.endswith("/edits"):
            return httpx.Response(200, json={"id": "E1"})
        if path.endswith("/tracks/internal"):
            return httpx.Response(200, json={"releases": [
                {"versionCodes": ["294"]}, {"versionCodes": ["301"]}]})  # fmt: skip
        if path.endswith("/tracks/production"):
            status = str(body["releases"][0]["status"]) if body else ""
            puts_status.append(status)
            if draft_only and status != "draft":
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "message": "Only releases with status draft may be created "
                            "on draft app."
                        }
                    },
                )
            return httpx.Response(200, json={})
        if path.endswith(":commit"):
            if by_hand and request.url.params.get("changesNotSentForReview") != "true":
                message = "Changes cannot be sent for review automatically. Please set the "
                message += "query parameter changesNotSentForReview to true."
                return httpx.Response(400, json={"error": {"message": message}})
            if at_commit and puts_status[-1] != "draft":
                message = "Only releases with status draft may be created on draft app."
                return httpx.Response(400, json={"error": {"message": message}})
            return httpx.Response(200, json={})
        return httpx.Response(404)

    hub = stores.Stores(
        tmp_path / "store",
        "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    hub.vault.put("play", *stores.parse_play(_play_json()), by="a")
    report = await hub.submit_play("eu.bortle.app")
    assert [(s.state, s.text) for s in report.steps] == [
        ("ok", "Version 301 ist eingereicht und geht nach Googles Prüfung live.")
    ]
    assert ("PUT", "/androidpublisher/v3/applications/eu.bortle.app/edits/E1/tracks/production",
            {"track": "production", "releases": [
                {"versionCodes": ["301"], "status": "completed"}]}) in seen  # fmt: skip
    # After a rejection Google wants the change sent from the Console (Currywurst Test,
    # 2026-11-30): committed with changesNotSentForReview and said so, not a failure.
    by_hand = True
    report = await hub.submit_play("eu.bortle.app")
    assert [(s.state, s.text) for s in report.steps] == [
        ("warn", f"Version 301 steht in der Produktion. {stores.SEND_BY_HAND}")
    ]
    by_hand = False
    # allskyhub's own release takes what's new (app/store/whats_new), within Google's 500.
    seen.clear()
    await hub.submit_play()
    put = next(b for m, path, b in seen if m == "PUT" and path.endswith("/tracks/production"))
    notes = put["releases"][0]["releaseNotes"]
    assert [n["language"] for n in notes] == ["de-DE", "en-US"]
    assert all(0 < len(n["text"]) <= stores.WHATS_NEW_PLAY_MAX for n in notes)
    draft_only = True
    report = await hub.submit_play()
    assert report.steps[0].state == "warn"
    assert "Entwurf" in report.steps[0].text

    # Google may say so only at the commit (eu.bortle.app, 2026-10-28).
    draft_only = False
    at_commit = True
    seen.clear()
    report = await hub.submit_play("eu.bortle.app")
    assert report.steps[0].state == "warn", report.steps
    puts = [b["releases"][0]["status"] for m, _, b in seen if m == "PUT" and b]
    assert puts == ["completed", "draft"]


def test_a_further_apps_version_comes_with_its_store(tmp_path: Path) -> None:
    """bortle, 2026-10-28: the App Store version from its pubspec, no fixed value."""
    store = stores.extract_listing(_bortle_tarball(), tmp_path / "bortle")
    assert appstore.app_version(store.parent / "pubspec.yaml", "0.2.0") == "0.3.0"
    assert not (tmp_path / "bortle" / "lib").exists()
    assert appstore.on_ipad(store.parent)  # its Xcode project came along
    (store.parent / "pubspec.yaml").write_text("version: ../evil\n")
    assert appstore.app_version(store.parent / "pubspec.yaml", "0.2.0") == "0.2.0"


async def test_an_expo_app_from_a_private_repository(tmp_path: Path) -> None:
    """Vinventory, 2026-10-29: its store files come with the GitHub token, its version
    from apps/mobile/app.json."""
    import io
    import tarfile

    files = {
        "store/appstore/de-DE/name.txt": b"Vinventory",
        "apps/mobile/app.json": json.dumps({"expo": {"version": "0.4.1"}}).encode(),
        "apps/mobile/src/index.tsx": b"export {}",
        "app.json": b"{}",  # another one at the root is not its version
    }
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(f"benhartwich-vinventory-1147cc4/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url.host == "api.github.com"
        assert request.url.path == "/repos/benhartwich/vinventory/tarball/main"
        return httpx.Response(200, content=out.getvalue())

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    hub = stores.Stores(tmp_path / "store", "benhartwich/allskyhub", client)
    app = stores.OTHER_APPS["vinventory"]
    with pytest.raises(stores.StoreError, match="GitHub-Token"):
        await hub.fetch_listing(client, app)
    assert not seen  # never anonymously
    assert apps.version_of(hub, app) == "0.1.0"  # its fallback until the first fetch

    token = "github_pat_" + "a" * 40
    hub.vault.put("github", *stores.parse_github(token), by="a")
    store = await hub.fetch_listing(client, app)
    assert seen[0].headers["Authorization"] == f"Bearer {token}"
    assert (store / "appstore" / "de-DE" / "name.txt").read_text() == "Vinventory"
    assert not (store.parent / "apps").exists()
    assert apps.version_of(hub, app) == "0.4.1"
    assert appstore.listing_version(hub, app) == "0.4.1"
    (store.parent / "app.json").write_text('{"expo": {"version": "../evil"}}')
    assert appstore.listing_version(hub, app) == "0.1.0"
    (store.parent / "app.json").write_text("not json")
    assert appstore.listing_version(hub, app) == "0.1.0"


def test_currywursttest_on_the_same_accounts(tmp_path: Path) -> None:
    """Benjamin, 2026-10-30: Currywurst Test with the same keys, its own upload key, built
    on the server from its private repository, user content in the age rating."""
    app = stores.OTHER_APPS["currywursttest"]
    assert (app.package, app.group, app.codemagic_name) == (
        "com.currywursttest.app",
        "currywursttest_store",
        "currywursttest-app",
    )
    assert app.private
    assert not app.test_apk
    assert app.android_upload in stores.TITLES
    assert appstore.profile(app).age_rating == {"userGeneratedContent": True}

    hub = stores.Stores(tmp_path / "store", "benhartwich/allskyhub", release_out=tmp_path / "rel")
    secret, meta = stores.make_android_upload(app.title)
    hub.vault.put(app.android_upload, secret, meta, "a")
    hub.request_android("a", app)
    assert (hub.release_dir / "request").read_text() == "app=currywursttest\na\n"
    assert hub.android_job(app).state == "requested"
    assert hub.android_job(stores.OTHER_APPS["bortle"]).state == "idle"


def test_app_store_version_follows_pubspec(tmp_path: Path) -> None:
    assert appstore.app_version() == appstore.VERSION  # app/pubspec.yaml, now 1.2.0
    pubspec = tmp_path / "pubspec.yaml"
    pubspec.write_text("name: app\nversion: 2.3.4+17\n")
    assert appstore.app_version(pubspec) == "2.3.4"
    assert appstore.app_version(tmp_path / "missing.yaml") == "1.0.0"


async def test_age_rating_with_an_apps_own_answers() -> None:
    """Vinventory, 2026-10-29: a wine cellar answers the alcohol question, not "none"."""
    sent: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            attrs = {"alcoholTobaccoOrDrugUseOrReferences": None, "gambling": None}
            return httpx.Response(200, json={"data": {"id": "AGE", "attributes": attrs}})
        sent.append(json.loads(request.content)["data"]["attributes"])
        return httpx.Response(200, json={"data": {}})

    api = appstore._Api(  # pyright: ignore[reportPrivateUsage]
        httpx.AsyncClient(transport=httpx.MockTransport(answer)), lambda: {}
    )
    own = stores.OTHER_APPS["vinventory"].age_rating
    text = await appstore._age_rating(api, "INFO", own)  # pyright: ignore[reportPrivateUsage]
    assert sent[-1] == {
        "alcoholTobaccoOrDrugUseOrReferences": "FREQUENT_OR_INTENSE",
        "gambling": False,
    }
    assert text.startswith("1 Fragen mit „keine“ beantwortet; alcoholTobacco")
    assert appstore.profile(stores.OTHER_APPS["vinventory"]).age_rating == own
    await appstore._age_rating(api, "INFO")  # pyright: ignore[reportPrivateUsage]
    assert sent[-1]["alcoholTobaccoOrDrugUseOrReferences"] == "NONE"


async def test_no_play_edit_while_the_android_build_runs(tmp_path: Path) -> None:
    """allsky's review of #351: the build's upload holds an edit, so neither the
    submission nor the listing push opens one meanwhile, whichever page starts them."""
    hub = stores.Stores(tmp_path / "store", "benhartwich/allskyhub", release_out=tmp_path / "rel")
    hub.vault.put("play", *stores.parse_play(_play_json()), by="a")
    (tmp_path / "rel").mkdir()
    (tmp_path / "rel" / "state").write_text("running\n")
    report = await hub.submit_play()
    assert [(s.state, s.text) for s in report.steps] == [("fail", stores.ANDROID_BUSY)]
    report = await hub.push_listing()
    assert [(s.state, s.text) for s in report.steps] == [("fail", stores.ANDROID_BUSY)]


async def test_a_build_codemagic_no_longer_knows_keeps_the_page(tmp_path: Path) -> None:
    """Vinventory, 2026-10-29: after its Codemagic app was deleted, a build's status came
    back as an empty 200, and the apps page answered 500."""
    hub = stores.Stores(
        tmp_path / "store",
        "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))),
    )
    hub.vault.put("codemagic", *stores.parse_codemagic("t" * 40), by="a")
    hub.vault.add_build({"id": "GONE", "platform": "ios", "at": "x", "app": "vinventory"})
    assert [b["status"] for b in await hub.recent_builds()] == ["unbekannt"]


def _built(tmp_path: Path, key: str, build: int) -> Path:
    """An App Bundle the root helper built, as it leaves it in release-<key>."""
    out = tmp_path / f"release-{key}"
    out.mkdir()
    (out / f"{key}-{build}.aab").write_bytes(b"x")
    latest = {"build": build, "version": "0.1.0", "commit": "6e54f99",
              "file": f"{key}-{build}.aab"}  # fmt: skip
    (out / "latest.json").write_text(json.dumps(latest))
    return out


async def test_universal_apk_from_google(tmp_path: Path) -> None:
    """Benjamin, 2026-10-29: a public download link for Vinventory's Android app. Google's
    universal APK is signed with the app key, so it installs and takes store updates."""
    _built(tmp_path, "vinventory", 33)
    out = tmp_path / "release"
    hub = stores.Stores(tmp_path / "store", "benhartwich/allskyhub", release_out=out)
    hub.vault.put("play", *stores.parse_play(_play_json()), by="a")
    apk = b"PK\x03\x04" + b"apk" * 1000
    seen: list[str] = []
    base = "/androidpublisher/v3/applications/eu.vinventory.app/generatedApks/33"

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "t"})
        if request.url.path == base:
            return httpx.Response(200, json={"generatedApks": [{
                "certificateSha256Hash": "AB",
                "generatedSplitApks": [{"downloadId": "split"}],
                "generatedUniversalApk": {"downloadId": "U1"},
            }]})  # fmt: skip
        if request.url.path == f"{base}/downloads/U1:download":
            assert request.url.params["alt"] == "media"
            return httpx.Response(302, headers={"Location": "https://dl.example/u1"})
        if request.url.host == "dl.example":
            assert "Authorization" not in request.headers  # not to another host
            return httpx.Response(200, content=apk)
        return httpx.Response(404, json={"error": {"message": "nope"}})

    hub._client = httpx.AsyncClient(transport=httpx.MockTransport(answer))  # pyright: ignore[reportPrivateUsage]
    vinventory = stores.OTHER_APPS["vinventory"]
    report = await hub.fetch_apk(vinventory)
    assert report.ok, report.steps
    assert "/download/vinventory.apk" in report.steps[0].text
    found = hub.apk("vinventory")
    assert found is not None
    path, facts = found
    assert path.read_bytes() == apk
    assert facts["build"] == 33
    assert facts["version"] == "0.1.0"
    assert facts["size"] == len(apk)
    assert facts["sha256"] == hashlib.sha256(apk).hexdigest()
    assert sorted(p.name for p in hub.apk_dir.iterdir()) == ["vinventory.apk", "vinventory.json"]
    assert hub.apk("bortle") is None
    assert hub.apk("../store/play") is None

    # Not a ZIP: the APK there stays as it was, nothing half-written is left.
    apk_before = path.read_bytes()
    apk = b"<html>"
    report = await hub.fetch_apk(vinventory)
    assert not report.ok
    assert path.read_bytes() == apk_before
    assert sorted(p.name for p in hub.apk_dir.iterdir()) == ["vinventory.apk", "vinventory.json"]


async def test_no_universal_apk_yet(tmp_path: Path) -> None:
    _built(tmp_path, "bortle", 18)
    out = tmp_path / "release"
    hub = stores.Stores(tmp_path / "store", "benhartwich/allskyhub", release_out=out)
    bortle = stores.OTHER_APPS["bortle"]
    assert "Kein Google-Play-Dienstkonto" in (await hub.fetch_apk(bortle)).steps[0].text
    hub.vault.put("play", *stores.parse_play(_play_json()), by="a")

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "t"})
        return httpx.Response(200, json={"generatedApks": [{"certificateSha256Hash": "AB"}]})

    hub._client = httpx.AsyncClient(transport=httpx.MockTransport(answer))  # pyright: ignore[reportPrivateUsage]
    report = await hub.fetch_apk(bortle)
    assert [x.state for x in report.steps] == ["fail"]
    assert "keine universelle APK" in report.steps[0].text
    assert hub.apk("bortle") is None
    assert "Noch kein App Bundle" in (await hub.fetch_apk(None)).steps[0].text


async def test_review_notes_from_the_repository(tmp_path: Path) -> None:
    """Benjamin, 2026-10-31: Apple's Guideline 2.1 asked every app for notes on purpose,
    use, services and regions; they go from store/appstore/review_notes.txt."""
    seen: list[tuple[str, str, Any]] = []
    detail: dict[str, Any] = {}

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.path, body))
        if request.method == "GET":
            if not detail:  # no review details yet
                return httpx.Response(404, json={"errors": [{"detail": "none"}]})
            return httpx.Response(200, json={"data": detail})
        return httpx.Response(201, json={"data": {"id": "RD"}})

    api = appstore._Api(  # pyright: ignore[reportPrivateUsage]
        httpx.AsyncClient(transport=httpx.MockTransport(answer)), lambda: {}
    )
    notes = appstore._review_notes  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(stores.StoreError, match=r"review_notes\.txt fehlt"):
        await notes(api, "V1", tmp_path)

    (tmp_path / appstore.REVIEW_NOTES).write_text("PURPOSE\nSee the sky.\n")
    assert await notes(api, "V1", tmp_path) == "20 Zeichen übertragen."
    method, path, body = seen[-1]
    assert (method, path) == ("POST", "/v1/appStoreReviewDetails")
    assert body["data"]["attributes"] == {"notes": "PURPOSE\nSee the sky."}
    assert body["data"]["relationships"]["appStoreVersion"]["data"]["id"] == "V1"

    detail.update(id="RD", attributes={"notes": "PURPOSE\nSee the sky.", "contactPhone": "+49"})
    seen.clear()
    assert await notes(api, "V1", tmp_path) == "Unverändert (20 Zeichen)."
    assert [m for m, _, _ in seen] == ["GET"]

    (tmp_path / appstore.REVIEW_NOTES).write_text("x" * (appstore.NOTES_MAX + 1))
    with pytest.raises(stores.StoreError, match="4001 Zeichen"):
        await notes(api, "V1", tmp_path)


async def test_resubmit_after_apple_asked(tmp_path: Path) -> None:
    """A submission Apple handed back (UNRESOLVED_ISSUES): its rejected item is marked
    resolved and the same submission goes back, no second one."""
    seen: list[tuple[str, str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        body = json.loads(request.content) if request.content else None
        seen.append((method, path, body))
        if path == "/v1/apps":
            return httpx.Response(200, json={"data": [{"id": "A1"}]})
        if path == "/v1/apps/A1/appStoreVersions":
            return httpx.Response(200, json={"data": [{"id": "V1", "attributes": {
                "versionString": "0.2.0", "appVersionState": "REJECTED"}}]})  # fmt: skip
        if path == "/v1/appStoreVersions/V1/build":
            return httpx.Response(200, json={"data": {"id": "B1", "attributes": {"version": "9"}}})
        if path == "/v1/apps/A1/reviewSubmissions":
            assert request.url.params["filter[state]"] == "READY_FOR_REVIEW,UNRESOLVED_ISSUES"
            return httpx.Response(200, json={"data": [  # the handed-back one goes first
                {"id": "S2", "attributes": {"state": "READY_FOR_REVIEW"}},
                {"id": "S1", "attributes": {"state": "UNRESOLVED_ISSUES"}}]})  # fmt: skip
        if path == "/v1/reviewSubmissions/S1/items":
            assert request.url.params["include"] == "appStoreVersion"
            return httpx.Response(200, json={"data": [{"id": "I1", "attributes": {
                "state": "REJECTED"}, "relationships": {"appStoreVersion": {
                "data": {"type": "appStoreVersions", "id": "V1"}}}}]})  # fmt: skip
        if method == "PATCH":
            return httpx.Response(200, json={"data": {}})
        return httpx.Response(404)

    hub = stores.Stores(
        tmp_path / "store",
        "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    hub.vault.put("asc", *stores.parse_asc(_p8(), "2X9R4HXF34", ISSUER), by="a")
    report = await appstore.submit_report(hub, stores.OTHER_APPS["bortle"])
    assert [(s.state, s.text) for s in report.steps] == [
        ("ok", "Version 0.2.0 mit Build 9 ist zur Prüfung eingereicht.")
    ]
    writes = [(m, p, b) for m, p, b in seen if m != "GET"]
    assert writes == [
        ("PATCH", "/v1/reviewSubmissionItems/I1", {"data": {
            "type": "reviewSubmissionItems", "id": "I1", "attributes": {"resolved": True}}}),
        ("PATCH", "/v1/reviewSubmissions/S1", {"data": {
            "type": "reviewSubmissions", "id": "S1", "attributes": {"submitted": True}}}),
    ]  # fmt: skip


def _png_header(width: int, height: int) -> bytes:
    return b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + width.to_bytes(4) + height.to_bytes(4) + b"x"


async def test_screenshots_from_codemagic(tmp_path: Path) -> None:
    """Benjamin, 2026-11-04: screenshots of the real app, made at Codemagic, taken over by
    the hub and pushed before the repository's."""
    files = {
        "appstore_de-DE_01-finden.png": _png_header(1290, 2796),
        "appstore_de-DE_02-imbiss.png": _png_header(1290, 2796),
        "play_de-DE_01-finden.png": _png_header(1080, 2160),
        "notes.txt": b"x",
    }
    builds: list[dict[str, Any]] = [
        {"_id": "OLD", "fileWorkflowId": "store-screenshots", "status": "finished",
         "startedAt": "2026-11-01T10:00:00Z", "artefacts": []},
        {"_id": "NEW", "fileWorkflowId": "store-screenshots", "status": "finished",
         "startedAt": "2026-11-04T10:00:00Z", "artefacts": [
             {"name": n, "url": f"https://api.codemagic.io/artifacts/NEW/{n}"} for n in files]},
        {"_id": "IOS", "fileWorkflowId": "ios-release", "status": "finished",
         "startedAt": "2026-11-05T10:00:00Z", "artefacts": []},
    ]  # fmt: skip
    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == "files.example":  # never with Codemagic's token
            assert "x-auth-token" not in request.headers
            return httpx.Response(200, content=files[request.url.path.rsplit("/", 1)[1]])
        assert request.headers["x-auth-token"]
        seen.append(request.url.path)
        if request.url.path == "/builds":
            assert request.url.params["appId"] == "APP3"
            return httpx.Response(200, json={"builds": builds})
        if request.url.path.startswith("/artifacts/NEW/"):
            name = request.url.path.rsplit("/", 1)[1]
            return httpx.Response(302, headers={"location": f"https://files.example/{name}"})
        return httpx.Response(404)

    hub = stores.Stores(
        tmp_path / "store",
        "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    app = stores.OTHER_APPS["currywursttest"]
    report = await hub.take_screenshots(app)
    assert report.steps[0].state == "fail"  # no Codemagic token yet
    hub.vault.put("codemagic", *stores.parse_codemagic("c" * 40), by="a")
    hub.vault.update_meta("codemagic", currywursttest_app_id="APP3")
    report = await hub.take_screenshots(app)
    assert [(s.title, s.state) for s in report.steps] == [
        ("Screenshots App Store", "ok"), ("Screenshots Google Play", "ok"), ("Danach", "ok"),
    ], report.steps  # fmt: skip
    assert "de-DE: 2" in report.steps[0].text
    assert "/artifacts/NEW/notes.txt" not in seen
    made = hub.generated_dir("currywursttest")
    assert [p.name for p in appstore.screenshots("de-DE", tmp_path, made / "appstore")] == [
        "01-finden.png", "02-imbiss.png",
    ]  # fmt: skip
    # English had none: the repository's stay.
    (tmp_path / "screenshots" / "en-US").mkdir(parents=True)
    (tmp_path / "screenshots" / "en-US" / "repo.png").write_bytes(b"x")
    assert [p.name for p in appstore.screenshots("en-US", tmp_path, made / "appstore")] == [
        "repo.png"
    ]
    play = hub.screenshots("de-DE", tmp_path, "currywursttest")
    assert [p.name for p in play] == ["01-finden.png"]

    # A wrong size is refused, and what was taken over stays.
    files["appstore_de-DE_02-imbiss.png"] = _png_header(1170, 2532)
    report = await hub.take_screenshots(app)
    assert report.steps[0].state == "fail"
    assert "1170 x 2532" in report.steps[0].text
    assert len(appstore.screenshots("de-DE", tmp_path, made / "appstore")) == 2


def test_app_store_screenshots_as_jpeg(tmp_path: Path) -> None:
    """Planetarino, 2026-12-25; the iPad folder beside them is no picture."""
    folder = tmp_path / "screenshots" / "de-DE"
    (folder / "ipad").mkdir(parents=True)
    for name in ("2.png", "1.jpg", "notes.txt", "ipad/1.jpg"):
        (folder / name).write_bytes(b"x")
    assert [p.name for p in appstore.screenshots("de-DE", tmp_path)] == ["1.jpg", "2.png"]
    ipad = appstore.screenshots("de-DE", tmp_path, device="ipad")
    assert ipad == [folder / "ipad" / "1.jpg"]


async def test_screenshots_only_where_the_workflow_is() -> None:
    hub = stores.Stores.__new__(stores.Stores)
    app = replace(stores.OTHER_APPS["vinventory"], screenshots=False)
    with pytest.raises(stores.StoreError, match="noch keine Screenshots"):
        await hub.build("screenshots", "a", app=app)


async def test_the_demo_account_goes_to_its_own_codemagic_group(tmp_path: Path) -> None:
    """Benjamin, 2026-11-04: "bitte du anlegen via einrichten" – the screenshot run's demo
    account, entered once on the apps page, in a group without the store keys."""
    posted: list[tuple[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        path = request.url.path
        if request.method == "GET" and path.endswith("/variable-groups"):
            return httpx.Response(200, json={"data": [{"id": "G1", "name": "bortle_store"}]})
        if request.method == "POST" and path.endswith("/variable-groups"):
            posted.append((path, body))
            return httpx.Response(201, json={"data": {"id": "G2"}})
        if request.method == "GET" and path.endswith("/variables"):
            return httpx.Response(200, json={"data": []})
        if request.method == "POST" and path.endswith("/variables"):
            posted.append((path, body))
            return httpx.Response(201, json={"data": {}})
        return httpx.Response(404)

    hub = stores.Stores(
        tmp_path / "store",
        "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    hub.vault.put("codemagic", *stores.parse_codemagic("c" * 40), by="a")
    bortle = stores.OTHER_APPS["bortle"]
    report = stores.Report()
    client = hub._http()  # pyright: ignore[reportPrivateUsage]
    await hub._screenshot_group(client, "APP2", report, bortle)  # pyright: ignore[reportPrivateUsage]
    assert [(s.title, s.state) for s in report.steps] == [(stores.TITLES[bortle.review], "warn")]

    with pytest.raises(stores.StoreError):
        stores.parse_review("store review", "x")
    hub.vault.put(bortle.review, *stores.parse_review("store-review", "Pw 7731"), by="a")
    assert (hub.vault.meta(bortle.review) or {})["login"] == "store-review"
    report = stores.Report()
    await hub._screenshot_group(client, "APP2", report, bortle)  # pyright: ignore[reportPrivateUsage]
    assert report.steps[0].state == "ok", report.steps
    assert "7731" not in report.steps[0].text
    assert posted[0] == ("/api/v3/apps/APP2/variable-groups", {"name": "bortle_screenshots"})
    assert posted[1][1] == {"secure": True, "variables": [
        {"name": "SHOT_LOGIN", "value": "store-review"},
        {"name": "SHOT_PASSWORD", "value": "Pw 7731"},
    ]}  # fmt: skip
    # Currywurst Test shows only public data: no account, no group.
    report = stores.Report()
    await hub._screenshot_group(  # pyright: ignore[reportPrivateUsage]
        client, "APP3", report, stores.OTHER_APPS["currywursttest"]
    )
    assert report.steps == []


async def test_push_appstore_makes_the_next_version_first(tmp_path: Path) -> None:
    """Only the live 1.1.0 at Apple: its app info refuses a new name (409), so the hub
    makes the new version first and writes the app info Apple then adds (Ben, 2026-11-18:
    "es wird keine neue Version angelegt")."""
    calls: list[tuple[str, str]] = []
    made: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        calls.append((method, path))
        if request.url.host == "upload.example":
            return httpx.Response(200)
        body: Any = json.loads(request.content) if request.content else None
        if method == "PATCH" and path.startswith("/v1/appInfoLocalizations/LIVE"):
            detail = "The field 'name' can not be modified in the current state."
            return httpx.Response(409, json={"errors": [{"detail": detail}]})
        if method == "POST":
            kind = path.rsplit("/", 1)[1]
            if kind == "appStoreVersions":
                made.append(body["data"]["attributes"])
            return httpx.Response(201, json={"data": {"id": f"{kind}-new", "attributes": {}}})
        if method in ("PATCH", "DELETE"):
            return httpx.Response(204 if method == "DELETE" else 200, json={"data": {}})
        found: list[dict[str, Any]] = []
        if path == "/v1/apps":
            found = [{"id": "APP"}]
        elif path.endswith("/appStoreVersions"):
            live = {"versionString": "1.1.0", "appVersionState": "READY_FOR_DISTRIBUTION"}
            found = [{"id": "V0", "attributes": live}]
            found += [{"id": "appStoreVersions-new", "attributes": {
                "versionString": appstore.VERSION, "appVersionState": "PREPARE_FOR_SUBMISSION"}}
                for _ in made]  # fmt: skip
        elif path.endswith("/appInfos"):
            found = [{"id": "LIVE", "attributes": {"state": "READY_FOR_DISTRIBUTION"}}]
            if made:
                found.append({"id": "NEXT", "attributes": {"state": "PREPARE_FOR_SUBMISSION"}})
        elif path.endswith("/appInfoLocalizations"):
            owner = path.split("/")[3]
            found = [{"id": f"{owner}-DE", "attributes": {"locale": "de-DE"}}]
        elif path.endswith(("/appStoreReviewDetail", "/betaAppReviewDetail")):
            return httpx.Response(200, json={"data": {"id": "RD", "attributes": {}}})
        elif path.endswith("/ageRatingDeclaration"):
            return httpx.Response(200, json={"data": {"id": "AGE", "attributes": {}}})
        return httpx.Response(200, json={"data": found})

    hub = stores.Stores(
        tmp_path / "store",
        "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    hub.vault.put("asc", *stores.parse_asc(_p8(), "2X9R4HXF34", ISSUER), by="a")
    report = await appstore.push_report(hub)
    states = {s.title: s.state for s in report.steps}
    assert states["Name und Untertitel"] == "ok", report.steps
    assert made == [{"platform": "IOS", "versionString": appstore.VERSION}]
    assert ("PATCH", "/v1/appInfoLocalizations/NEXT-DE") in calls
    assert not [c for c in calls if c[1].startswith("/v1/appInfoLocalizations/LIVE")]
    assert not [c for c in calls if c == ("PATCH", "/v1/appInfos/LIVE")]


def test_pick_version() -> None:
    """Benjamin, 2026-11-30: a closed version is followed by the next patch, without a
    commit; one still open at Apple above main is used again."""

    def v(version: str, state: str) -> dict[str, str]:
        return {"version": version, "state": state}

    assert appstore.pick_version("0.1.1", []) is None  # a first version
    assert appstore.pick_version("0.1.1", [v("0.1.0", "READY_FOR_DISTRIBUTION")]) is None
    assert appstore.pick_version("0.1.1", [v("0.1.1", "PREPARE_FOR_SUBMISSION")]) is None
    assert appstore.pick_version("0.1.1", [v("0.1.1", "READY_FOR_DISTRIBUTION")]) == "0.1.2"
    assert appstore.pick_version("0.1.1", [v("0.1.1", "ACCEPTED")]) == "0.1.2"
    shipped = [v("0.1.1", "READY_FOR_DISTRIBUTION"), v("0.1.2", "READY_FOR_DISTRIBUTION")]
    assert appstore.pick_version("0.1.1", shipped) == "0.1.3"
    waiting = [v("0.1.1", "READY_FOR_DISTRIBUTION"), v("0.1.2", "PREPARE_FOR_SUBMISSION")]
    assert appstore.pick_version("0.1.1", waiting) == "0.1.2"
    assert appstore.pick_version("1.6", [v("1.6", "READY_FOR_DISTRIBUTION")]) == "1.6.1"
    # Vinventory's note (2026-11-30): main raised by hand, but still below automatic
    # versions already out: past the highest of them, never back to main's.
    behind = [v("1.0.0", "READY_FOR_DISTRIBUTION"), v("1.0.3", "READY_FOR_DISTRIBUTION")]
    assert appstore.pick_version("1.0.1", behind) == "1.0.4"
    assert appstore.pick_version("1.1.0", behind) is None  # past them all: main counts
    assert appstore.next_patch("0.7.9") == "0.7.10"


async def test_ios_build_of_a_closed_version_gets_the_next_one(tmp_path: Path) -> None:
    """2026-11-28: Codemagic's builds of released versions failed ("train ... is
    closed"); 2026-11-30: the hub then builds the next patch version on its own."""
    seen: list[httpx.Request] = []
    state = {"version": "0.7.1", "apple": "READY_FOR_DISTRIBUTION"}

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "api.github.com":
            assert request.url.path == "/repos/benhartwich/bortle-app/contents/pubspec.yaml"
            return httpx.Response(200, text=f"name: bortle\nversion: {state['version']}+15\n")
        if request.url.path.endswith("/apps"):
            return httpx.Response(200, json={"data": [{"id": "A1", "attributes": {}}]})
        if request.url.path.endswith("/apps/A1/appStoreVersions"):
            version = {"versionString": "0.7.1", "appVersionState": state["apple"]}
            return httpx.Response(200, json={"data": [{"id": "V1", "attributes": version}]})
        if request.url.path.endswith("/builds"):
            return httpx.Response(201, json={"data": {"id": "B9"}})
        return httpx.Response(404)

    hub = stores.Stores(
        tmp_path / "store", "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )  # fmt: skip
    bortle = stores.OTHER_APPS["bortle"]
    assert await appstore.choose_version(hub, bortle) is None  # no App Store key: no check
    secret, meta = stores.parse_asc(_p8(), "2X9R4HXF34", ISSUER)
    hub.vault.put("asc", secret, meta, by="a")
    assert await appstore.choose_version(hub, bortle) == "0.7.2"
    # The listing push and the review use it while main stays at 0.7.1.
    listing = hub.vault.root / "listings" / "bortle"
    listing.mkdir(parents=True)
    (listing / "pubspec.yaml").write_text("name: bortle\nversion: 0.7.1+15\n")
    assert appstore.store_version(hub, bortle) == "0.7.2"
    # The copy here may lag GitHub's main (allskyhub's own is the deployed pubspec):
    # the automatic version still counts until main passes the version it was made for.
    (listing / "pubspec.yaml").write_text("name: bortle\nversion: 0.7.0+14\n")
    assert appstore.store_version(hub, bortle) == "0.7.2"
    (listing / "pubspec.yaml").write_text("name: bortle\nversion: 0.7.1+15\n")
    # Codemagic gets it as APP_VERSION.
    hub.vault.put("codemagic", b"token", {"bortle_app_id": "CM1"}, by="a")
    await hub.build("ios", "a", app=bortle, version="0.7.2")
    started = next(r for r in seen if r.url.path.endswith("/builds"))
    assert json.loads(started.content)["environment"] == {"variables": {"APP_VERSION": "0.7.2"}}
    # Android gets the same (2026-12-02: Google kept 0.7.1 and the page asked for 0.7.2).
    hub.vault.put(bortle.android_upload, b"key", {}, by="a")
    await hub.build("android", "a", app=bortle)
    request = tmp_path / "android-release" / "request"
    assert request.read_text() == "app=bortle\nversion=0.7.2\na\n"
    request.unlink()
    hub.request_android("a", bortle, "0.7.2; rm -rf /")  # only a plain version goes there
    assert request.read_text() == "app=bortle\na\n"
    request.unlink()

    state["version"] = "0.7.3"  # raised on main by hand: builds as it is, main counts
    (listing / "pubspec.yaml").write_text("name: bortle\nversion: 0.7.3+16\n")
    assert await appstore.choose_version(hub, bortle) is None
    assert appstore.store_version(hub, bortle) == "0.7.3"
    state["version"], state["apple"] = "0.7.1", "PREPARE_FOR_SUBMISSION"  # still open
    assert await appstore.choose_version(hub, bortle) is None


def test_a_further_apps_whats_new_comes_from_its_repository(tmp_path: Path) -> None:
    """2026-11-28: what's new for an update of any app, from store/whats_new in its
    repository (the App Store step reads it next to store/play)."""
    import io
    import tarfile

    files = {
        "store/play/de-DE/title.txt": b"bortle",
        "store/whats_new/de-DE.txt": b"Fehlerbehebungen.",
        "store/whats_new/en-US.txt": b"Bug fixes.",
        "pubspec.yaml": b"name: bortle\nversion: 0.7.2+15\n",
    }
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(f"bortle-app-0d8b95b/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    store = stores.extract_listing(out.getvalue(), tmp_path / "bortle")
    play = store / "play"
    assert stores.whats_new(play.parent / "whats_new") == {
        "de-DE": "Fehlerbehebungen.",
        "en-US": "Bug fixes.",
    }


async def test_ipad_screenshots_where_the_app_has_them(tmp_path: Path) -> None:
    """A further app built for iPad too (bortle 0.7.2, 2026-11-29: Apple asked for the 13"
    iPad set) gets its ``screenshots/<locale>/ipad/`` as that set next to the iPhone one;
    an app without that folder only the iPhone set, as before."""
    store = tmp_path / "store"
    for locale in appstore.LOCALES:
        own = store / "appstore" / locale
        own.mkdir(parents=True)
        for name in ("name", "subtitle", "keywords", "promotional_text"):
            (own / f"{name}.txt").write_text(f"{name} {locale}")
        (store / "play" / locale).mkdir(parents=True)
        (store / "play" / locale / "full_description.txt").write_text("Beschreibung")
        shots = store / "appstore" / "screenshots" / locale
        (shots / "ipad").mkdir(parents=True)
        for n in ("01-tonight.png", "02-plan.png"):
            (shots / n).write_bytes(_png(1320, 2868))
        (shots / "ipad" / "01-tonight.png").write_bytes(_png(2064, 2752))
    sets: list[str] = []
    uploads: dict[str, list[str]] = {}

    def answer(request: httpx.Request) -> httpx.Response:
        body: dict[str, Any] = json.loads(request.content) if request.content else {}
        path = request.url.path
        if request.method == "POST" and path == "/v1/appScreenshotSets":
            sets.append(body["data"]["attributes"]["screenshotDisplayType"])
            return httpx.Response(201, json={"data": {"id": f"SET{len(sets)}"}})
        if request.method == "POST" and path == "/v1/appScreenshots":
            set_id = body["data"]["relationships"]["appScreenshotSet"]["data"]["id"]
            uploads.setdefault(set_id, []).append(body["data"]["attributes"]["fileName"])
            return httpx.Response(201, json={"data": {"id": "S", "attributes": {}}})
        if request.method == "POST":
            return httpx.Response(201, json={"data": {"id": "VL"}})
        if request.method == "PATCH":
            return httpx.Response(200, json={"data": {}})
        return httpx.Response(200, json={"data": []})

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    api = appstore._Api(client, lambda: {})  # pyright: ignore[reportPrivateUsage]
    report = stores.Report()
    version = {"id": "V1", "attributes": {"versionString": "0.7.2"}}
    await appstore._version_texts(  # pyright: ignore[reportPrivateUsage]
        api, report, version, store / "appstore", store / "play"
    )
    assert sets == [appstore.DISPLAY_TYPE, appstore.IPAD_DISPLAY_TYPE] * 2
    assert uploads["SET1"] == ["01-tonight.png", "02-plan.png"]  # not the iPad one
    assert uploads["SET2"] == ["01-tonight.png"]
    assert report.steps[0].text == "Version 0.7.2, 2 iPhone-Screenshots, 1 iPad-Screenshots."

    # An automatic version (pick_version): Apple's text is the standard one, not the
    # repository's, which belongs to the version before.
    seen_whats_new: list[str] = []
    real_answer = answer

    def recording(request: httpx.Request) -> httpx.Response:
        body: dict[str, Any] = json.loads(request.content) if request.content else {}
        attributes: dict[str, Any] = body.get("data", {}).get("attributes", {})
        if isinstance(news := attributes.get("whatsNew"), str):
            seen_whats_new.append(news)
        return real_answer(request)

    for locale in appstore.LOCALES:
        (store / "whats_new").mkdir(exist_ok=True)
        (store / "whats_new" / f"{locale}.txt").write_text("Alter Text")
    api = appstore._Api(httpx.AsyncClient(transport=httpx.MockTransport(recording)), lambda: {})  # pyright: ignore[reportPrivateUsage]
    report = stores.Report()
    await appstore._version_texts(  # pyright: ignore[reportPrivateUsage]
        api, report, version, store / "appstore", store / "play", update=True, automatic=True
    )
    assert seen_whats_new == list(appstore.WHATS_NEW_DEFAULT.values())
    assert report.steps[0].title == "Neu in dieser Version"

    sets.clear()
    for locale in appstore.LOCALES:
        shutil.rmtree(store / "appstore" / "screenshots" / locale / "ipad")
    report = stores.Report()
    await appstore._version_texts(  # pyright: ignore[reportPrivateUsage]
        api, report, version, store / "appstore", store / "play"
    )
    assert sets == [appstore.DISPLAY_TYPE] * 2
    assert "iPad-Screenshots" not in [s.title for s in report.steps]  # iPhone only

    # Built for iPad but without the set: said before submitting, not by Apple's 409
    # (allsky's review of #543).
    report = stores.Report()
    await appstore._version_texts(  # pyright: ignore[reportPrivateUsage]
        api, report, version, store / "appstore", store / "play", ipad=True
    )
    step = next(s for s in report.steps if s.title == "iPad-Screenshots")
    assert step.state == "warn"
    assert "store/appstore/screenshots/<Sprache>/ipad/" in step.text
    assert "de-DE, en-US" in step.text


def test_on_ipad_from_the_xcode_project_or_expo(tmp_path: Path) -> None:
    """Flutter's TARGETED_DEVICE_FAMILY (as extract_listing keeps it, or in place), else
    an Expo app's ios.supportsTablet; allskyhub itself is iPhone only."""
    assert not appstore.on_ipad(stores.LISTING.parents[1])
    kept = tmp_path / "kept"
    kept.mkdir()
    (kept / "project.pbxproj").write_text('TARGETED_DEVICE_FAMILY = "1,2";\n')
    assert appstore.on_ipad(kept)
    (kept / "project.pbxproj").write_text("TARGETED_DEVICE_FAMILY = 1;\n")
    assert not appstore.on_ipad(kept)
    flutter = tmp_path / "flutter"
    (flutter / stores.IOS_PROJECT).parent.mkdir(parents=True)
    (flutter / stores.IOS_PROJECT).write_text("TARGETED_DEVICE_FAMILY = 2;\n")
    assert appstore.on_ipad(flutter)
    expo = tmp_path / "expo"
    expo.mkdir()
    (expo / "app.json").write_text(json.dumps({"expo": {"ios": {"supportsTablet": True}}}))
    assert appstore.on_ipad(expo)
    (expo / "app.json").write_text(json.dumps({"expo": {"ios": {"supportsTablet": False}}}))
    assert not appstore.on_ipad(expo)
    assert not appstore.on_ipad(tmp_path / "nothing")
