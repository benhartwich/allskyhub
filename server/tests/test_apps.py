"""The admin's app page (admin/apps.py, web/routes_apps.py): each store's next step."""

from __future__ import annotations

import datetime as dt
import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from allskyhub_server.admin import apps, appstore, stores
from allskyhub_server.admin.stores import AndroidJob
from allskyhub_server.auth import ratelimit
from allskyhub_server.settings import Settings
from tests.helpers import PASSWORD, app_state, csrf_from, make_account
from tests.test_stores import ISSUER, _p8, _play_json  # pyright: ignore[reportPrivateUsage]


def _job(state: str = "ok", version: str = "1.1.0", at: str = "2026-10-28T14:13:47Z") -> AndroidJob:
    latest = {"build": 323, "version": version, "built_at": at, "file": "allskyhub-323.aab"}
    return AndroidJob(state, "", latest)


def test_android_steps() -> None:
    """Benjamin, 2026-10-28: one next step per store, nothing to puzzle out."""
    row = apps.android_row("1.1.0", False, _job(), None, "")
    assert (row.tone, row.action) == ("todo", "setup")
    assert apps.android_row("1.1.0", True, AndroidJob("running", "", None), None, "").tone == "wait"
    row = apps.android_row("1.1.0", True, AndroidJob("idle", "", None), None, "")
    assert row.action == "build-android"
    row = apps.android_row("1.1.0", True, _job(version="1.0.0"), None, "")
    assert (row.action, row.status) == (
        "build-android",
        "Build 323 ist Version 1.0.0, nicht 1.1.0.",
    )
    # A further app built past the hub's copy of its version: fetch the listing, don't
    # build again (bortle 0.4.0 against 0.3.x, 2026-11-07).
    row = apps.android_row("0.3.1", True, _job(version="0.4.0"), None, "", further=True)
    assert (row.action, row.label) == ("play-listing", "Store-Eintrag übertragen")
    assert "der Hub kennt noch 0.3.1" in row.status
    row = apps.android_row("0.4.0", True, _job(version="0.3.1"), None, "", further=True)
    assert row.action == "build-android"
    row = apps.android_row("1.1.0", True, _job("failed"), None, "")
    assert (row.tone, row.action) == ("fail", "build-android")
    row = apps.android_row("1.1.0", True, _job("built"), None, "/admin/stores-android/a.aab")
    assert (row.action, row.link) == (None, "/admin/stores-android/a.aab")
    row = apps.android_row("1.1.0", True, _job(), None, "")
    assert (row.action, row.label) == ("review-play", "Zur Prüfung einreichen")
    step = {
        "title": "Google Play: Produktion",
        "state": "ok",
        "text": "Version 323 ist eingereicht.",
    }
    sent = {"at": "2026-10-28T15:00:00+00:00", "steps": [step]}
    row = apps.android_row("1.1.0", True, _job(), sent, "")
    assert (row.tone, row.action, row.status) == ("done", None, "Version 323 ist eingereicht.")
    refused = {"at": "2026-10-28T15:00:00+00:00", "steps": [
        {"title": "Google Play: Produktion", "state": "fail", "text": "Nein."}]}  # fmt: skip
    assert apps.android_row("1.1.0", True, _job(), refused, "").action == "review-play"
    # A review from before the newest build does not count for it.
    old = {**sent, "at": "2026-10-27T00:00:00+00:00"}
    assert apps.android_row("1.1.0", True, _job(), old, "").action == "review-play"


def test_rows_follow_what_the_stores_say() -> None:
    """Benjamin, 2026-10-29: rows said "failed" for apps submitted by hand in the
    consoles. What Google and Apple have now comes first."""
    refused = {"at": "2026-10-28T15:00:00+00:00", "steps": [
        {"title": "Google Play: Produktion", "state": "fail", "text": "Nein."}]}  # fmt: skip
    play = {"production": [{"name": "1.1.0", "status": "completed", "codes": ["323"]}]}
    for job in (_job(), _job("failed")):  # a failed later upload of the same build too
        row = apps.android_row("1.1.0", True, job, refused, "", play)
        assert (row.tone, row.action) == ("done", None), row
    draft = {"production": [{"status": "draft", "codes": ["323"]}]}
    assert "Entwurf" in apps.android_row("1.1.0", True, _job(), None, "", draft).status
    other = {"production": [{"status": "completed", "codes": ["322"]}]}
    assert apps.android_row("1.1.0", True, _job(), None, "", other).action == "review-play"
    # A newer version in the repository still asks for a new build.
    assert apps.android_row("1.2.0", True, _job(), None, "", play).action == "build-android"

    build: dict[str, Any] = {"id": "CM", "status": "finished", "at": "2026-10-28T14:09:56+00:00"}
    failed = {"at": "2026-10-28T15:00:00+00:00", "steps": [
        {"title": "Prüfung", "state": "fail", "text": "409"}]}  # fmt: skip
    waiting = [{"version": "1.1.0", "state": "WAITING_FOR_REVIEW"},
               {"version": "1.0", "state": "DEVELOPER_REJECTED"}]  # fmt: skip
    row = apps.ios_row(True, build, None, failed, waiting, "1.1.0")
    assert (row.tone, row.status) == ("done", "Version 1.1.0 wartet bei Apple auf die Prüfung.")
    live = [{"version": "1.1.0", "state": "READY_FOR_SALE"}]
    assert apps.ios_row(True, None, None, None, live, "1.1.0").status.endswith("im App Store.")
    rejected = [{"version": "1.1.0", "state": "REJECTED"}]
    # A finished build not yet sent to Apple comes first; the rejection is a note.
    row = apps.ios_row(True, build, None, None, rejected, "1.1.0")
    assert (row.tone, row.action) == ("todo", "appstore")
    # Another version waiting does not count for this one.
    assert apps.ios_row(True, None, None, None, waiting, "1.2.0").action == "build-ios"


async def test_live_state_from_both_stores(tmp_path: Path) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "t"})
        if path.endswith("/edits") and request.method == "POST":
            return httpx.Response(200, json={"id": "E1"})
        if path.endswith("/edits/E1/tracks"):
            return httpx.Response(200, json={"tracks": [{"track": "production", "releases": [
                {"name": "17", "status": "completed", "versionCodes": ["17"]}]}]})  # fmt: skip
        if path.endswith("/edits/E1") and request.method == "DELETE":
            return httpx.Response(204)
        if request.url.host == "play.google.com":
            return httpx.Response(200, text='x"141":[[["17.0.1"]],[[[36]],[[[24,"7.0"]]]]]')
        if path == "/v1/apps":
            return httpx.Response(200, json={"data": [{"id": "A1"}]})
        if path == "/v1/apps/A1/appStoreVersions":
            return httpx.Response(200, json={"data": [{"id": "V1", "attributes": {
                "versionString": "0.3.0", "appVersionState": "IN_REVIEW"}}]})  # fmt: skip
        return httpx.Response(404)

    hub = stores.Stores(
        tmp_path / "store",
        "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    assert apps.start_live(hub)  # no keys yet: nothing to ask, the time still recorded
    await hub.jobs[apps.LIVE_JOB]
    assert apps.live_of(hub, "bortle").get("play") is None
    hub.vault.put("play", *stores.parse_play(_play_json()), by="a")
    hub.vault.put("asc", *stores.parse_asc(_p8(), "2X9R4HXF34", ISSUER), by="a")
    assert apps.start_live(hub) is False  # asked a moment ago
    assert apps.start_live(hub, force=True) is True
    await hub.jobs[apps.LIVE_JOB]
    live = apps.live_of(hub, "bortle")
    assert live["play"]["production"] == [{"name": "17", "status": "completed", "codes": ["17"]}]
    assert live["apple"] == [{"version": "0.3.0", "state": "IN_REVIEW"}]
    assert live["play_public"] == "17.0.1"

    # Never a Play edit while an App Bundle goes up: it would expire the upload's edit.
    answers = tmp_path / "release-bortle"
    answers.mkdir(parents=True, exist_ok=True)
    (answers / "state").write_text("running\n")
    hub.release_out = tmp_path / "release"
    await apps.refresh_live(hub)
    assert "play" not in apps.live_of(hub, "bortle")
    assert apps.live_of(hub, "bortle")["apple"]  # Apple is still asked

    # Nor while the hub has a Play edit of its own open.
    (answers / "state").write_text("ok\n")
    async with hub.play_edits:
        await apps.refresh_live(hub)
    assert "play" not in apps.live_of(hub, "bortle")
    await apps.refresh_live(hub)
    assert apps.live_of(hub, "bortle")["play"]


def test_ios_steps() -> None:
    build: dict[str, Any] = {"id": "CM", "app_id": "A", "at": "2026-10-28T14:09:56+00:00"}
    assert apps.ios_row(False, None, None, None).action == "setup"
    assert apps.ios_row(True, None, None, None).action == "build-ios"
    row = apps.ios_row(True, {**build, "status": "building"}, None, None)
    assert (row.tone, row.link) == ("wait", "https://codemagic.io/app/A/build/CM")
    assert apps.ios_row(True, {**build, "status": "failed"}, None, None).action == "build-ios"
    done = {**build, "status": "finished"}
    assert apps.ios_row(True, done, None, None).action == "appstore"
    before = {"at": "2026-10-28T13:00:00+00:00", "steps": [{"title": "Build", "state": "ok"}]}
    assert apps.ios_row(True, done, before, None).action == "appstore"  # pushed before the build
    step = {"title": "Build", "state": "warn", "text": "Noch kein fertig verarbeiteter Build"}
    waiting = {"at": "2026-10-28T15:00:00+00:00", "steps": [step]}
    row = apps.ios_row(True, done, waiting, None)
    assert (row.action, "verarbeitet den Build noch" in row.status) == ("appstore", True)
    assert apps.ios_row(True, done, {**waiting, "running": True}, None).tone == "wait"
    pushed = {"at": "2026-10-28T15:00:00+00:00", "steps": [
        {"title": "Build", "state": "ok", "text": "Build 57 gewählt."}]}  # fmt: skip
    row = apps.ios_row(True, done, pushed, None)
    assert (row.action, row.label, row.status) == (
        "review-appstore",
        "Zur Prüfung einreichen",
        "Bereit für die Prüfung.",
    )
    way = apps.ios_steps(True, done, pushed, None)
    assert [s.state for s in way.steps] == ["done", "done", "done", "current", "todo"]
    assert way.steps[0].text == "Build 57"
    assert way.steps[2].text.startswith("Build 57 gewählt.")
    text = "Version 1.1.0 mit Build 57 ist zur Prüfung eingereicht."
    sent = {
        "at": "2026-10-28T15:10:00+00:00",
        "steps": [{"title": "Prüfung", "state": "ok", "text": text}],
    }
    assert apps.ios_row(True, done, pushed, sent).tone == "done"
    # An outdated version withdrawn from the queue: the push comes next, not a resubmission.
    back = {**sent, "steps": [{"title": appstore.WITHDRAWN, "state": "warn", "text": "Zurück."}]}
    assert apps.ios_row(True, done, pushed, back).action == "appstore"
    old = {**sent, "steps": [{"title": appstore.OUTDATED, "state": "warn", "text": "Alt."}]}
    assert apps.ios_row(True, done, pushed, old).action == "appstore"


async def test_apps_page_and_actions(
    app: FastAPI,
    client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    email = await make_account(client)
    out = tmp_path / "release"
    hub = stores.Stores(tmp_path / "store", "benhartwich/allskyhub", release_out=out)
    monkeypatch.setitem(app_state(app), "stores", hub)
    assert (await client.get("/admin/apps")).status_code == 404  # admins only
    assert (await client.get("/admin/apps/todo")).status_code == 404
    monkeypatch.setattr(settings, "admin_emails", email)
    page = await client.get("/admin/apps")
    assert page.status_code == 200
    assert 'id="app-allskyhub"' in page.text
    assert 'id="app-bortle"' in page.text
    assert f"Version {appstore.VERSION}" in page.text  # app/pubspec.yaml
    # Apple, Google and GitHub are asked anew in the background: until they have answered the
    # page says so and reloads itself (Benjamin, 2026-12-30: it showed "aktuell" from before).
    assert "Wird gerade neu geprüft" in page.text
    assert 'hx-get="/admin/apps/todo"' in page.text
    assert 'hx-get="/admin/apps/card/bortle"' in page.text
    await hub.jobs[apps.LIVE_JOB]
    for url in ("/admin/apps", "/admin/apps/todo", "/admin/apps/card/bortle"):
        done = await client.get(url)
        assert done.status_code == 200
        assert "hx-trigger" not in done.text  # nothing on its way: nothing polls
        assert "Wird gerade neu geprüft" not in done.text
    assert "<html" not in (await client.get("/admin/apps/todo")).text
    token = csrf_from(page.text)

    def act(app_key: str, action: str) -> dict[str, str]:
        return {"csrf_token": token, "app": app_key, "action": action}

    assert (
        await client.post(follow_redirects=True, url="/admin/apps", data=act("nope", "setup"))
    ).status_code == 400
    assert (
        await client.post(follow_redirects=True, url="/admin/apps", data=act("bortle", "deploy"))
    ).status_code == 400
    r = await client.post(
        follow_redirects=True, url="/admin/apps", data=act("allskyhub", "build-android")
    )
    assert r.status_code == 400
    assert "Erst „Prüfen und einrichten“" in r.text

    hub.ensure_keys(stores.Report(), email)
    r = await client.post(
        follow_redirects=True, url="/admin/apps", data=act("allskyhub", "build-android")
    )
    assert r.status_code == 200, r.text
    assert "Der Server baut gerade" in r.text
    # Post/Redirect/Get (Benjamin, 2026-10-29): reloading shows the page, never re-runs.
    assert [x.status_code for x in r.history] == [303]
    assert "?m=" in str(r.url)
    assert "Der Server baut das App Bundle" in r.text
    page = await client.get(str(r.url))  # the browser's reload
    assert "Der Server baut das App Bundle" not in page.text  # the notice only once
    # While it builds, the card polls itself (no reload of the whole page).
    assert 'hx-get="/admin/apps/card/allskyhub"' in page.text
    # The others too, to get their build buttons back; till then they say why.
    assert 'hx-get="/admin/apps/card/bortle"' in page.text
    assert "der Server baut allskyhub" in page.text
    card = await client.get("/admin/apps/card/allskyhub")
    assert card.status_code == 200
    assert 'id="app-allskyhub"' in card.text
    assert "<html" not in card.text
    assert "Der Server baut gerade" in card.text
    assert (await client.get("/admin/apps/card/nope")).status_code == 404

    # Built and in the internal test: the next step is the review; its result stays.
    (tmp_path / "android-release" / "request").unlink()
    out.mkdir()
    (out / "state").write_text("ok\n")
    (out / "allskyhub-323.aab").write_bytes(b"x")
    latest = {"build": 323, "version": appstore.VERSION, "built_at": "2026-10-28T14:13:47Z",
              "size": 1, "file": "allskyhub-323.aab"}  # fmt: skip
    (out / "latest.json").write_text(json.dumps(latest))
    page = await client.get("/admin/apps")
    assert f"Build 323 (Version {appstore.VERSION}) ist im internen Test." in page.text
    r = await client.post(
        follow_redirects=True, url="/admin/apps", data=act("allskyhub", "review-play")
    )
    assert "Kein Google-Play-Dienstkonto hinterlegt." in r.text
    assert hub.vault.read_json("review-allskyhub-play.json") is not None
    # A warning (here: no account) leaves the step to try again, not a dead end.
    assert "Erneut einreichen" in (await client.get("/admin/apps")).text


async def test_public_apk_download(
    app: FastAPI,
    client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Benjamin, 2026-10-29: a public download link for the Android app."""
    # The limit's windows are fixed (epoch-aligned): one with minutes left, so the test's
    # downloads all count in it (CI failed at 20:00, 2026-10-29, across the full hour).
    window = next(w for w in (3600, 86400, 7 * 86400, 10**6) if w - time.time() % w > 300)
    monkeypatch.setattr(ratelimit, "APK_PER_IP", (ratelimit.Limit(10, window),))
    out = tmp_path / "release"
    hub = stores.Stores(tmp_path / "store", "benhartwich/allskyhub", release_out=out)
    monkeypatch.setitem(app_state(app), "stores", hub)
    assert (await client.get("/download/vinventory.apk")).status_code == 404
    hub.apk_dir.mkdir()
    (hub.apk_dir / "vinventory.apk").write_bytes(b"PK\x03\x04apk")
    facts = {"version": "0.1.0", "build": 33, "at": "2026-10-29T12:00:00Z"}
    (hub.apk_dir / "vinventory.json").write_text(json.dumps(facts))
    r = await client.get("/download/vinventory.apk")  # no login
    assert r.status_code == 200
    assert r.content == b"PK\x03\x04apk"
    assert r.headers["content-type"] == "application/vnd.android.package-archive"
    assert "vinventory-0.1.0-33.apk" in r.headers["content-disposition"]
    assert (await client.get("/download/nope.apk")).status_code == 404
    # Some 100 MB each: ten an hour per IP (review of #354), the test APK's included.
    for _ in range(9):
        assert (await client.get("/download/vinventory.apk")).status_code == 200
    r = await client.get("/download/vinventory.apk")
    assert r.status_code == 429
    assert int(r.headers["retry-after"]) > 0

    email = await make_account(client)
    monkeypatch.setattr(settings, "admin_emails", email)
    page = await client.get("/admin/apps")
    assert 'href="/download/vinventory.apk"' in page.text
    assert 'href="/download/bortle.apk"' not in page.text
    token = csrf_from(page.text)
    r = await client.post(
        follow_redirects=True,
        url="/admin/apps",
        data={"csrf_token": token, "app": "bortle", "action": "apk"},
    )
    assert "APK zum Herunterladen holen gestartet" in r.text
    task = hub.jobs["apk-bortle.json"]
    await task
    assert "Kein Google-Play-Dienstkonto" in (await client.get("/admin/apps")).text


async def test_vinventory_test_apk(
    app: FastAPI,
    client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Benjamin, 2026-10-29: Google's APK sends to Play; a plain test APK from the server."""
    out = tmp_path / "release"
    hub = stores.Stores(tmp_path / "store", "benhartwich/allskyhub", release_out=out)
    monkeypatch.setitem(app_state(app), "stores", hub)
    email = await make_account(client)
    monkeypatch.setattr(settings, "admin_emails", email)
    page = await client.get("/admin/apps")
    assert "Test-APK" in page.text
    assert page.text.count('value="build-test-apk"') == 4  # Vinventory, Wichtl, Krok, Planetarino
    token = csrf_from(page.text)
    r = await client.post(
        follow_redirects=True,
        url="/admin/apps",
        data={"csrf_token": token, "app": "bortle", "action": "build-test-apk"},
    )
    assert "keine Test-APK" in r.text
    r = await client.post(
        follow_redirects=True,
        url="/admin/apps",
        data={"csrf_token": token, "app": "vinventory", "action": "build-test-apk"},
    )
    assert "baut die Test-APK" in r.text
    assert (
        (tmp_path / "android-release" / "request").read_text().startswith("app=vinventory-test\n")
    )
    vinventory = stores.OTHER_APPS["vinventory"]
    assert hub.test_job(vinventory).state == "requested"
    assert hub.android_job(vinventory).state == "idle"  # not the store build
    assert hub.android_busy()
    with pytest.raises(stores.StoreError):
        hub.request_android(email, vinventory)
    # The other cards say why their build buttons are missing.
    page = (await client.get("/admin/apps")).text
    assert "der Server baut Vinventory: Test-APK" in page
    assert "apps_poll" in page  # the cards wait while someone types

    # The root helper built it.
    (tmp_path / "android-release" / "request").unlink()
    done = tmp_path / "release-vinventory-test"
    done.mkdir()
    (done / "state").write_text("ok\n")
    (done / "vinventory-test-41.apk").write_bytes(b"PK\x03\x04test")
    latest = {"build": 41, "version": "0.1.0", "commit": "128ea0c",
              "file": "vinventory-test-41.apk"}  # fmt: skip
    (done / "latest.json").write_text(json.dumps(latest))
    page = await client.get("/admin/apps")
    assert 'href="/download/vinventory-test.apk"' in page.text
    assert "Build 41" in page.text
    r = await client.get("/download/vinventory-test.apk")
    assert r.status_code == 200
    assert r.content == b"PK\x03\x04test"
    assert "vinventory-test-41.apk" in r.headers["content-disposition"]
    assert (await client.get("/download/bortle-test.apk")).status_code == 404
    assert (await client.get("/download/vinventory-test-test.apk")).status_code == 404
    # A latest.json naming another file is not served.
    (done / "latest.json").write_text(json.dumps({**latest, "file": "../store/play.secret"}))
    assert (await client.get("/download/vinventory-test.apk")).status_code == 404


async def test_wichtl_only_a_test_apk(
    app: FastAPI,
    client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Benjamin, 2026-11-08: Wichtl has only its test APK, no store; the app reads
    /download/wichtl-test.json for its update notice."""
    hub = stores.Stores(
        tmp_path / "store", "benhartwich/allskyhub", release_out=tmp_path / "release"
    )
    monkeypatch.setitem(app_state(app), "stores", hub)
    email = await make_account(client)
    monkeypatch.setattr(settings, "admin_emails", email)
    page = await client.get("/admin/apps")
    card = page.text.split('id="app-wichtl"', 1)[1].split("</section>\n", 1)[0]
    assert "Nur Test-APK" in card
    assert 'value="build-test-apk"' in card
    assert 'value="setup"' not in card
    assert 'value="build-android"' not in card
    token = csrf_from(page.text)
    for action in ("setup", "build-ios", "apk"):
        r = await client.post(
            "/admin/apps", follow_redirects=True,
            data={"csrf_token": token, "app": "wichtl", "action": action},
        )  # fmt: skip
        assert "nur die Test-APK" in r.text
    r = await client.post(
        "/admin/apps", follow_redirects=True,
        data={"csrf_token": token, "app": "wichtl", "action": "build-test-apk"},
    )  # fmt: skip
    assert "baut die Test-APK" in r.text
    request = (tmp_path / "android-release" / "request").read_text()
    assert request.startswith("app=wichtl-test\n")
    wichtl = stores.OTHER_APPS["wichtl"]
    with pytest.raises(stores.StoreError):  # the script would build allskyhub's
        hub.request_android(email, wichtl)
    with pytest.raises(stores.StoreError):
        await hub.build("ios", email, app=wichtl)

    assert (await client.get("/download/wichtl-test.json")).status_code == 404  # none yet
    (tmp_path / "android-release" / "request").unlink()
    done = tmp_path / "release-wichtl-test"
    done.mkdir()
    (done / "state").write_text("ok\n")
    (done / "wichtl-test-7.apk").write_bytes(b"PK\x03\x04test")
    latest = {"build": 7, "version": "0.1.0", "commit": "abc1234",
              "built_at": "2026-11-08T12:00:00Z", "size": 8, "sha256": "00",
              "file": "wichtl-test-7.apk"}  # fmt: skip
    (done / "latest.json").write_text(json.dumps(latest))
    r = await client.get("/download/wichtl-test.json")
    assert r.status_code == 200
    assert r.json() == latest | {"url": "/download/wichtl-test.apk"}
    r = await client.get("/download/wichtl-test.apk")
    assert r.content == b"PK\x03\x04test"
    assert (await client.get("/download/bortle-test.json")).status_code == 404
    (done / "latest.json").write_text(json.dumps({**latest, "file": "../x.apk"}))
    assert (await client.get("/download/wichtl-test.json")).status_code == 404


async def test_krok_only_a_test_apk(
    app: FastAPI,
    client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Benjamin, 2026-11-22: Krok, like Wichtl only a test APK; the app's server reads
    /download/krok-test.json for its update notice."""
    hub = stores.Stores(
        tmp_path / "store", "benhartwich/allskyhub", release_out=tmp_path / "release"
    )
    monkeypatch.setitem(app_state(app), "stores", hub)
    email = await make_account(client)
    monkeypatch.setattr(settings, "admin_emails", email)
    page = await client.get("/admin/apps")
    card = page.text.split('id="app-krok"', 1)[1].split("</section>\n", 1)[0]
    assert "Nur Test-APK" in card
    assert 'value="setup"' not in card
    r = await client.post(
        "/admin/apps", follow_redirects=True,
        data={"csrf_token": csrf_from(page.text), "app": "krok", "action": "build-test-apk"},
    )  # fmt: skip
    assert "baut die Test-APK" in r.text
    assert (tmp_path / "android-release" / "request").read_text().startswith("app=krok-test\n")
    done = tmp_path / "release-krok-test"
    done.mkdir()
    (done / "krok-test-12.apk").write_bytes(b"PK\x03\x04krok")
    latest = {"build": 12, "version": "0.1.0", "commit": "2ce4721",
              "built_at": "2026-11-22T12:00:00Z", "size": 8, "sha256": "00",
              "file": "krok-test-12.apk"}  # fmt: skip
    (done / "latest.json").write_text(json.dumps(latest))
    r = await client.get("/download/krok-test.json")
    assert r.json() == latest | {"url": "/download/krok-test.apk"}
    assert (await client.get("/download/krok-test.apk")).content == b"PK\x03\x04krok"


async def test_planetarino_on_the_apps_page(
    app: FastAPI,
    client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Benjamin, 2026-12-23: Planetarino for the TV, Google Play and a test APK; 2026-12-24:
    also iOS at Codemagic; 2026-12-25: its store listings too."""
    started: list[tuple[str, Any]] = []
    groups: list[str] = []

    def outside(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.host == "api.github.com":
            return httpx.Response(404 if "Runner" in path else 200, json={})
        assert request.url.host == "codemagic.io"
        if path.endswith("/user/apps"):
            return httpx.Response(200, json={"data": [{"id": "cm1", "name": "planetarino"}]})
        if path.endswith("/apps/cm1/builds"):
            started.append((path, json.loads(request.content)))
            return httpx.Response(200, json={"data": {"id": "b1"}})
        if path.endswith("/builds/b1"):
            return httpx.Response(200, json={"data": {"status": "finished"}})
        if path.endswith("/variable-groups") and request.method == "POST":
            groups.append(json.loads(request.content)["name"])
            return httpx.Response(201, json={"data": {"id": "g1"}})
        return httpx.Response(200, json={"data": []})

    hub = stores.Stores(
        tmp_path / "store",
        "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(outside)),
        release_out=tmp_path / "release",
    )
    hub.vault.put("github", ("github_pat_" + "x" * 30).encode(), {}, "a")
    hub.vault.put("codemagic", b"token", {}, "a")
    hub.vault.write_json(
        "live-planetarino.json",
        {"at": dt.datetime.now(dt.UTC).isoformat(), "main_version": "0.1.6"},
    )
    monkeypatch.setitem(app_state(app), "stores", hub)
    email = await make_account(client)
    monkeypatch.setattr(settings, "admin_emails", email)

    async def act(action: str) -> httpx.Response:
        page = await client.get("/admin/apps")
        data = {"csrf_token": csrf_from(page.text), "app": "planetarino", "action": action}
        return await client.post("/admin/apps", follow_redirects=True, data=data)

    async def card() -> str:
        page = await client.get("/admin/apps")
        return page.text.split('id="app-planetarino"', 1)[1].split('id="app-', 1)[0]

    text = await card()
    assert "Version 0.1.6" in text
    assert 'value="setup"' in text
    assert 'value="build-ios"' in text
    assert 'value="play-listing"' in text
    assert 'value="play-listing-confirm"' not in text  # nothing waits
    assert 'value="appstore"' in text
    assert "Hier wartet nichts" in (await act("play-listing-confirm")).text
    r = await act("build-ios")
    assert "Erst „Prüfen und einrichten“" in r.text
    assert not (tmp_path / "android-release" / "request").exists()

    r = await act("setup")
    assert "Das GitHub-Token liest benhartwich/planetarino" in r.text
    assert "Die App ist in Codemagic vorhanden" in r.text
    assert groups == ["planetarino_store"]
    assert hub.vault.has("planetarino_android_upload")

    r = await act("build-ios")
    assert "schickt den Build nach TestFlight" in r.text
    assert [body["workflow_id"] for _, body in started] == ["ios-release"]
    text = await card()
    assert "Jetzt Texte, Screenshots und Build zum App Store übertragen" in text

    async def closed(*_: object) -> str:  # Apple has released main's version
        return "0.1.7"

    monkeypatch.setattr(appstore, "choose_version", closed)
    r = await act("build-ios")
    assert "bekommt automatisch 0.1.7" in r.text
    assert started[-1][1]["environment"] == {"variables": {"APP_VERSION": "0.1.7"}}

    r = await act("build-android")
    assert "baut das App Bundle" in r.text
    request = (tmp_path / "android-release" / "request").read_text()
    assert request.startswith("app=planetarino\n")
    (tmp_path / "android-release" / "request").unlink()

    r = await act("build-test-apk")
    assert "baut die Test-APK" in r.text
    request = (tmp_path / "android-release" / "request").read_text()
    assert request.startswith("app=planetarino-test\n")


def test_tvos_steps() -> None:
    def way(check: Any, build: Any = None, apple: Any = None) -> apps.Steps:
        return apps.tvos_steps("planetarino", True, check, build, apple, "0.7.0")

    def run(status: str, hour: int) -> dict[str, Any]:
        at = f"2026-12-25T{hour:02d}:00:00+00:00"
        return {"id": "b", "app_id": "a", "status": status, "at": at}

    assert way(None).row.action == "check-tvos"
    assert way(run("building", 10)).row.tone == "wait"
    failed = way(run("failed", 10), run("finished", 9)).steps[0]
    assert (failed.state, failed.action) == ("fail", "check-tvos")
    assert failed.more[0][0].endswith("/planetarino/xcodebuild.txt")
    green = run("finished", 10)
    assert way(green).row.action == "build-tvos"
    assert way(green, run("finished", 9)).row.action == "build-tvos"  # before this check
    assert way(green, run("building", 11)).row.tone == "wait"
    assert way(green, run("failed", 11)).row.action == "build-tvos"
    done = run("finished", 11)
    old = {"build": "4", "state": "VALID", "at": "2026-12-25T01:00:00-08:00"}
    assert _names(way(green, done, old))[2] == ("Bei Apple", "store")
    # Apple's times are in California: 03:20 there is 11:20 UTC.
    new = {"build": "5", "state": "PROCESSING", "at": "2026-12-25T03:20:00-08:00"}
    assert _names(way(green, done, new))[2] == ("Bei Apple", "store")
    assert way(green, done, new | {"state": "VALID"}).steps[2].text == "Build 5 in TestFlight."
    assert _names(way(green, done, new | {"state": "INVALID"}))[2] == ("Bei Apple", "fail")


async def test_planetarino_for_apple_tv(
    app: FastAPI,
    client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Benjamin, 2026-12-25: check and release at Codemagic, the release only after a green
    check; the check's files come through the hub."""
    started: list[Any] = []
    status = {"T1": "failed", "T2": "finished", "T3": "queued"}
    names = ["build/xcodebuild.txt", "start.png"]

    def outside(request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host == "files.example":  # never with Codemagic's token
            assert "x-auth-token" not in request.headers
            return httpx.Response(200, content=b"<b>error:</b> no such module")
        assert request.headers["x-auth-token"] == "token"
        if path.endswith("/apps/cm1/builds"):
            started.append(json.loads(request.content))
            return httpx.Response(200, json={"data": {"id": f"T{len(started)}"}})
        if host == "api.codemagic.io" and path.startswith("/builds/"):
            found = [{"name": n, "url": f"https://api.codemagic.io/artifacts/{n}"} for n in names]
            return httpx.Response(200, json={"build": {"artefacts": found}})
        if path.startswith("/artifacts/"):
            return httpx.Response(302, headers={"location": "https://files.example/x"})
        return httpx.Response(200, json={"data": {"status": status[path.rsplit("/", 1)[-1]]}})

    hub = stores.Stores(
        tmp_path / "store",
        "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(outside)),
        release_out=tmp_path / "release",
    )
    hub.vault.put("codemagic", b"token", {"planetarino_app_id": "cm1", "bortle_app_id": "cm2"}, "a")
    now = dt.datetime.now(dt.UTC).isoformat()
    for key in ("allskyhub", *stores.OTHER_APPS):
        hub.vault.write_json(apps.live_file(key), {"at": now})
    monkeypatch.setitem(app_state(app), "stores", hub)
    address = "/admin/apps/check/planetarino/xcodebuild.txt"
    email = await make_account(client)
    assert (await client.get(address)).status_code in (403, 404)  # only the admin
    monkeypatch.setattr(settings, "admin_emails", email)

    async def act(action: str, key: str = "planetarino") -> str:
        page = await client.get("/admin/apps")
        data = {"csrf_token": csrf_from(page.text), "app": key, "action": action}
        return (await client.post("/admin/apps", follow_redirects=True, data=data)).text

    async def card() -> str:
        return (await client.get("/admin/apps/card/planetarino")).text

    assert "Noch kein Apple-TV-Check" in (await client.get(address)).text
    assert "gibt es nicht für Apple TV" in await act("check-tvos", "bortle")
    assert "Erst muss ein Apple-TV-Check grün sein" in await act("build-tvos")
    assert not started

    assert "Apple-TV-Simulator" in await act("check-tvos")
    text = await card()
    assert address in text
    assert 'value="build-tvos"' not in text
    r = await client.get(address)
    assert r.headers["content-type"].startswith("text/plain")  # never shown as a page
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "no such module" in r.text
    missing = await client.get("/admin/apps/check/planetarino/log.txt")
    assert "hat log.txt nicht abgelegt" in missing.text
    assert (await client.get("/admin/apps/check/planetarino/other")).status_code == 404
    assert (await client.get("/admin/apps/check/bortle/log.txt")).status_code == 404
    assert "Erst muss ein Apple-TV-Check grün sein" in await act("build-tvos")

    await act("check-tvos")
    assert 'value="build-tvos"' in await card()
    assert "lädt den Build zu Apple hoch" in await act("build-tvos")
    assert started == [
        {"workflow_id": w, "branch": "main"} for w in ("tvos-check", "tvos-check", "tvos-release")
    ]
    assert "Codemagic baut (queued)" in await card()


async def test_the_apple_tv_build_at_apple() -> None:
    def apple(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/apps"):
            return httpx.Response(200, json={"data": [{"id": "PLAN"}]})
        if request.url.path.endswith("/builds/B/preReleaseVersion"):
            return httpx.Response(200, json={"data": {"attributes": {"version": "0.7.0"}}})
        assert request.url.params["filter[preReleaseVersion.platform]"] == "TV_OS"
        attrs = {
            "version": "5",
            "processingState": "VALID",
            "uploadedDate": "2026-12-25T03:20:00-08:00",
        }
        return httpx.Response(200, json={"data": [{"id": "B", "attributes": attrs}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(apple)) as client:
        found = await appstore.tvos_build(
            client,
            lambda: {"Authorization": "Bearer x"},
            appstore.profile(stores.OTHER_APPS["planetarino"]),
        )
    assert found == {
        "build": "5",
        "version": "0.7.0",
        "state": "VALID",
        "at": "2026-12-25T03:20:00-08:00",
    }


async def test_planetarinos_first_bundle_goes_by_hand(tmp_path: Path) -> None:
    hub = stores.Stores(tmp_path / "store", "benhartwich/allskyhub", release_out=tmp_path / "rel")
    other = stores.OTHER_APPS["planetarino"]
    hub.vault.put(other.android_upload, *stores.make_android_upload(other.title), by="a")
    out = tmp_path / "release-planetarino"
    out.mkdir()
    (out / "planetarino-90.aab").write_bytes(b"x")
    (out / "state").write_text("built\n")
    (out / "latest.json").write_text(json.dumps(
        {"build": 90, "version": "0.1.7", "commit": "abc1234", "file": "planetarino-90.aab"}
    ))  # fmt: skip
    hub.vault.write_json("live-planetarino.json", {"main_version": "0.1.6"})  # asked before
    [card] = await apps.cards(hub, "planetarino")
    assert card.version == "0.1.7"
    way, tv, ios, apple_tv = card.steps
    assert (way.store, way.row.action) == ("Android", None)
    assert "von Hand" in way.row.status
    assert (tv.store, tv.row.action) == ("Android TV", None)
    assert (ios.store, ios.row.action) == ("iOS", "setup")
    assert (apple_tv.store, apple_tv.row.action) == ("Apple TV", "setup")


async def test_planetarinos_public_testflight_link(
    app: FastAPI,
    client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Benjamin, 2026-12-24: the link and Apple's beta review, nothing of the App Store entry."""
    sent: list[tuple[str, str, Any]] = []
    builds: list[dict[str, Any]] = []

    def apple(request: httpx.Request) -> httpx.Response:
        path, method = request.url.path.removeprefix("/v1"), request.method
        if request.url.host != "api.appstoreconnect.apple.com":
            return httpx.Response(404)
        if method != "GET":
            body: Any = json.loads(request.content)
            sent.append((method, path, body["data"]))
            if path == "/betaGroups":
                attrs = {"publicLink": "https://tf.example/join/P"}
                return httpx.Response(201, json={"data": {"id": "G", "attributes": attrs}})
            return httpx.Response(200, json={"data": {"id": "X"}})
        data: Any = []
        if path == "/apps":
            package = request.url.params["filter[bundleId]"]
            data = [{"id": "PLAN" if package == "org.planetarino.tv" else "HUB"}]
        elif path == "/builds":
            assert request.url.params["filter[app]"] == "PLAN"
            # Never an Apple TV build, which Apple keeps under the same app.
            assert request.url.params["filter[preReleaseVersion.platform]"] == "IOS"
            data = builds
        elif path == "/apps/HUB/betaAppReviewDetail":
            attrs = {"contactPhone": "+49 1", "demoAccountPassword": "s3cret"}
            data = {"id": "HUB", "attributes": attrs}
        elif path == "/apps/PLAN/betaAppReviewDetail":
            data = {"id": "PLAN", "attributes": {"contactPhone": None}}
        return httpx.Response(200, json={"data": data})

    hub = stores.Stores(
        tmp_path / "store",
        "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(apple)),
        release_out=tmp_path / "release",
    )
    monkeypatch.setattr(hub, "asc_auth", lambda: {"Authorization": "Bearer x"})
    hub.vault.put("asc", b"x", {}, "a")
    now = dt.datetime.now(dt.UTC).isoformat()
    for key in ("allskyhub", *stores.OTHER_APPS):  # the page asks nobody by itself
        hub.vault.write_json(apps.live_file(key), {"at": now})
    monkeypatch.setitem(app_state(app), "stores", hub)
    email = await make_account(client)
    monkeypatch.setattr(settings, "admin_emails", email)

    async def press(key: str) -> httpx.Response:
        page = await client.get("/admin/apps")
        data = {"csrf_token": csrf_from(page.text), "app": key, "action": "testflight"}
        return await client.post("/admin/apps", follow_redirects=True, data=data)

    assert "macht „App Store übertragen“" in (await press("bortle")).text
    assert "Noch kein fertig verarbeiteter Build" in (await press("planetarino")).text
    assert not sent

    builds.append({"id": "B7", "attributes": {"version": "7", "usesNonExemptEncryption": False}})
    r = await press("planetarino")
    assert "https://tf.example/join/P" in r.text
    assert "Zur Beta-Prüfung eingereicht" in r.text
    by_path = {path: data for _, path, data in sent}
    assert by_path["/betaGroups/G/relationships/builds"] == [{"type": "builds", "id": "B7"}]
    # The developer's own contact, never allskyhub's test account.
    assert by_path["/betaAppReviewDetails/PLAN"]["attributes"] == {
        "contactPhone": "+49 1",
        "demoAccountRequired": False,
    }
    about = [data["attributes"] for _, path, data in sent if path == "/betaAppLocalizations"]
    assert [a["locale"] for a in about] == ["de-DE", "en-US"]
    assert about[0]["privacyPolicyUrl"] == "https://planetarino.org/datenschutz"
    assert "/betaAppReviewSubmissions" in by_path
    assert not [path for path in by_path if path.startswith(("/appStore", "/appInfo"))]
    # The link stays on the card.
    card = (await client.get("/admin/apps/card/planetarino")).text
    assert "https://tf.example/join/P" in card


async def test_planetarinos_automatic_version_is_only_for_ios(tmp_path: Path) -> None:
    """Apple closed main's version: iOS gets the next one, Android keeps main's (its Gradle
    build reads pyproject.toml)."""
    hub = stores.Stores(tmp_path / "store", "benhartwich/allskyhub", release_out=tmp_path / "rel")
    other = stores.OTHER_APPS["planetarino"]
    hub.vault.put(other.android_upload, *stores.make_android_upload(other.title), by="a")
    hub.vault.write_json("live-planetarino.json", {"main_version": "0.1.9"})
    released = [{"version": "0.1.9", "state": "READY_FOR_SALE"}]
    assert appstore.remember_version(hub, other, "0.1.9", released) == "0.1.10"
    [card] = await apps.cards(hub, "planetarino")
    assert [way.version for way in card.steps] == ["0.1.9", "0.1.9", "0.1.10", "0.1.9"]
    await hub.build("android", "a", app=other)
    assert "version=" not in (hub.release_dir / "request").read_text()


def test_the_version_of_a_pyproject() -> None:
    text = '[project]\nname = "planetarino"\nversion = "0.1.6"\nrequires-python = ">=3.13"\n'
    assert appstore.version_in("pyproject.toml", text) == "0.1.6"
    assert appstore.version_in("pyproject.toml", 'version = "x"\n') is None


async def test_a_flash_only_for_its_session(
    app: FastAPI,
    client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    out = tmp_path / "release"
    monkeypatch.setitem(
        app_state(app), "stores", stores.Stores(tmp_path / "store", "x/y", release_out=out)
    )
    email = await make_account(client)
    monkeypatch.setattr(settings, "admin_emails", email)
    token = csrf_from((await client.get("/admin/apps")).text)
    r = await client.post(
        "/admin/apps", data={"csrf_token": token, "app": "nope", "action": "setup"}
    )
    assert r.status_code == 303
    url = r.headers["location"]
    other = httpx.AsyncClient(transport=client._transport, base_url=client.base_url)  # pyright: ignore[reportPrivateUsage]
    await make_account(other, "zwei@example.org")
    monkeypatch.setattr(settings, "admin_emails", f"{email},zwei@example.org")
    assert "Unbekannte App" not in (await other.get(url)).text
    shown = await client.get(url)
    assert shown.status_code == 400
    assert "Unbekannte App" in shown.text


async def test_which_app_needs_a_new_build(tmp_path: Path) -> None:
    """Benjamin, 2026-10-29: see which apps have a new state and need a new build."""
    out = tmp_path / "release"
    hub = stores.Stores(tmp_path / "store", "benhartwich/allskyhub", release_out=out)
    vinventory = stores.OTHER_APPS["vinventory"]
    done = tmp_path / "release-vinventory"
    done.mkdir()
    (done / "vinventory-32.aab").write_bytes(b"x")
    latest = {"build": 32, "version": "0.1.0", "commit": "20cbf47",
              "built_at": "2026-10-29T09:12:14Z", "file": "vinventory-32.aab"}  # fmt: skip
    (done / "latest.json").write_text(json.dumps(latest))
    hub.vault.add_build({"id": "B1", "platform": "ios", "app": "vinventory",
                         "at": "2026-10-29T08:00:00+00:00"})  # fmt: skip

    def commit(sha: str, date: str) -> dict[str, Any]:
        return {"sha": sha, "commit": {"message": f"{sha}\n\nbody", "committer": {"date": date}}}

    c1, c2 = commit("c1", "2026-10-29T07:00:00Z"), commit("c2", "2026-10-29T11:00:00Z")
    c3, built = commit("c3", "2026-10-29T12:00:00Z"), commit("20cbf47aa", "2026-10-29T08:58:44Z")
    by_path = {"apps/mobile": [c3, built], "packages/shared": [c2], "package-lock.json": [c3, c1]}
    asked: list[dict[str, str]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/repos/benhartwich/vinventory/commits"
        asked.append(dict(request.url.params))
        return httpx.Response(200, json=by_path[request.url.params["path"]])

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    since = apps._since(hub, vinventory)  # pyright: ignore[reportPrivateUsage]
    assert since == "2026-10-28T08:00:00+00:00"  # the older build, a day earlier
    commits = await apps.main_commits(client, hub, vinventory, since)
    assert [c["sha"] for c in commits] == ["c3", "c2", "20cbf47aa", "c1"]
    assert commits[0]["title"] == "c3"
    assert {a["path"] for a in asked} == set(vinventory.app_paths)
    assert all(a["sha"] == "main" and a["since"] == since for a in asked)

    assert apps.pending(commits, "20cbf47", "2026-10-29T09:12:14Z") == 2  # Android: c3, c2
    assert apps.pending(commits, "", "2026-10-29T08:00:00+00:00") == 3  # iOS: all after
    assert apps.pending(commits, "c3", "") == 0
    assert apps.pending(None, "c3", "") is None
    assert apps.pending(commits, "", "") is None

    hub.vault.write_json(apps.live_file("vinventory"), {"at": "2026-10-29T12:30:00+00:00",
                                                         "commits": commits})  # fmt: skip
    card = (await apps.cards(hub, only="vinventory"))[0]
    assert card.pending == {"android": 2, "ios": 3}
    # bortle: the whole repository, no path.
    asked.clear()

    def whole(request: httpx.Request) -> httpx.Response:
        asked.append(dict(request.url.params))
        return httpx.Response(200, json=[])

    client = httpx.AsyncClient(transport=httpx.MockTransport(whole))
    assert await apps.main_commits(client, hub, stores.OTHER_APPS["bortle"], since) == []
    assert "path" not in asked[0]


async def test_the_last_ios_build_from_codemagic(tmp_path: Path) -> None:
    """Benjamin, 2026-10-29: iOS "unbekannt" for two apps. Android builds had pushed their
    iOS builds out of the hub's list; Codemagic's own list knows them."""
    hub = stores.Stores(tmp_path / "store", "benhartwich/allskyhub")
    hub.vault.add_build(
        {"id": "I1", "platform": "ios", "app": "bortle", "at": "2026-10-20T08:00:00Z"}
    )
    for n in range(12):
        hub.vault.add_build({"id": "local", "platform": "android", "app": "vinventory", "n": n})
    builds = hub.vault.builds()
    assert len(builds) == 11
    assert builds[-1]["id"] == "I1"  # an app's newest per platform stays
    assert builds[0]["n"] == 11
    assert apps._ios_at(hub, "bortle", {}) == "2026-10-20T08:00:00Z"  # pyright: ignore[reportPrivateUsage]

    assert await hub.last_ios_build(stores.OTHER_APPS["bortle"]) is None  # no Codemagic
    hub.vault.put("codemagic", *stores.parse_codemagic("t" * 30), by="a")
    hub.vault.update_meta("codemagic", app_id="APP1", bortle_app_id="APP2")

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/builds/I1"):  # kept past the newest ten, asked too
            return httpx.Response(200, json={"data": {"status": "finished"}})
        assert request.url.path == "/builds"
        assert request.url.params["appId"] == "APP2"
        ios, fin = "ios-release", "finished"
        return httpx.Response(200, json={"builds": [
            # A codemagic.yaml workflow: its name in fileWorkflowId.
            {"workflowId": "6ae1", "fileWorkflowId": ios, "status": fin,
             "startedAt": "2026-10-28T10:00:00.000+0000"},
            {"workflowId": ios, "status": "failed", "startedAt": "2026-10-29T10:00:00.000+0000"},
            {"workflowId": "android", "status": fin, "startedAt": "2026-10-29T11:00:00.000+0000"},
            {"workflowId": ios, "status": fin, "startedAt": "2026-10-27T10:00:00.000+0000"},
        ]})  # fmt: skip

    hub._client = httpx.AsyncClient(transport=httpx.MockTransport(answer))  # pyright: ignore[reportPrivateUsage]
    built = await hub.last_ios_build(stores.OTHER_APPS["bortle"])
    assert built == "2026-10-28T10:00:00.000+0000"
    # Codemagic's record wins over the hub's.
    assert apps._ios_at(hub, "bortle", {"ios_built": built}) == built  # pyright: ignore[reportPrivateUsage]
    commits = [{"sha": "c2", "date": "2026-10-29T09:00:00Z", "title": ""},
               {"sha": "c1", "date": "2026-10-27T09:00:00Z", "title": ""}]  # fmt: skip
    hub.vault.write_json(
        apps.live_file("bortle"), {"at": "x", "ios_built": built, "commits": commits}
    )
    card = (await apps.cards(hub, only="bortle"))[0]
    assert card.pending["ios"] == 1
    assert card.steps[1].steps[0].state == "done"  # not "Noch kein Build"


async def test_demo_account_for_screenshots(
    app: FastAPI,
    client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    email = await make_account(client)
    hub = stores.Stores(tmp_path / "store", "benhartwich/allskyhub")
    monkeypatch.setitem(app_state(app), "stores", hub)
    monkeypatch.setattr(settings, "admin_emails", email)
    page = await client.get("/admin/apps")
    assert "Demo-Konto für Screenshots · fehlt" in page.text
    token = csrf_from(page.text)
    data = {"csrf_token": token, "app": "bortle", "login": "store-review",
            "secret": "geheim-123", "password": "wrong"}  # fmt: skip
    r = await client.post("/admin/apps/review-account", data=data, follow_redirects=True)
    assert "Dein Passwort stimmt nicht" in r.text
    assert not hub.vault.has("bortle_review")
    data["password"] = PASSWORD
    r = await client.post("/admin/apps/review-account", data=data, follow_redirects=True)
    assert "Demo-Konto gespeichert" in r.text
    assert "Demo-Konto für Screenshots · store-review · Passwort gespeichert ✓" in r.text
    assert "Anmeldung und Passwort sind gespeichert (20" in r.text
    assert 'placeholder="gespeichert, nicht angezeigt"' in r.text
    assert "geheim-123" not in r.text
    assert hub.vault.has("bortle_review")
    r = await client.post(
        "/admin/apps/review-account", data={**data, "app": "currywursttest"},
        follow_redirects=True,
    )  # fmt: skip
    assert "braucht kein Demo-Konto" in r.text


def test_a_build_on_mains_state_says_what_comes_next() -> None:
    """Benjamin, 2026-11-05: "aktuell" alone was confusing; it says whether to submit."""
    from allskyhub_server.web.templating import templates

    macro = templates.env.get_template("_pending.html").module.pending  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]
    card = apps.Card("bortle", "bortle", "org.bortle", "1.0.0")
    card.pending = {"android": 0, "ios": 0}
    card.rows = [
        apps.Row("Android", "todo", "im internen Test", "review-play", "Zur Prüfung einreichen"),
        apps.Row("iOS", "done", "in Prüfung"),
    ]
    text = str(macro(card))  # pyright: ignore[reportUnknownArgumentType]
    assert "Android ✓ aktuell, bereit zum Einreichen" in text
    assert "iOS ✓ aktuell, eingereicht" in text
    card.pending = {"android": 2, "ios": None}
    text = str(macro(card))  # pyright: ignore[reportUnknownArgumentType]
    assert "Android → 2 neue Commits" in text
    assert "bereit" not in text


def _names(way: apps.Steps) -> list[tuple[str, str]]:
    return [(s.name, s.state) for s in way.steps]


def test_ios_steps_after_a_push_that_failed() -> None:
    """Planetarino 0.9.1, 2026-12-31: the push ended in an error and the card offered the
    same button again without a word."""
    build: dict[str, Any] = {"id": "CM", "app_id": "A", "status": "finished",
                             "at": "2026-12-27T04:36:28+00:00"}  # fmt: skip

    def row(title: str, state: str, at: str = "2026-12-31T05:26:38+00:00") -> apps.Row:
        steps = [{"title": "Versionsnummer", "state": "ok", "text": "0.9.1"},
                 {"title": title, "state": state, "text": "Warum."}]  # fmt: skip
        return apps.ios_steps(True, build, {"at": at, "steps": steps}, None, None, "0.9.1").row

    failed = row(appstore.TITLE, "fail")
    assert (failed.tone, failed.action) == ("fail", "appstore")
    assert failed.status == "Übertragen ging nicht: Warum."
    old = row(appstore.OLD_BUILD, "warn")
    assert (old.tone, old.action, old.status) == ("todo", "build-ios", "Warum.")
    # Built since: push again.
    assert row(appstore.OLD_BUILD, "warn", "2026-12-26T00:00:00+00:00").action == "appstore"


def test_ios_steps_after_a_rejection() -> None:
    """Benjamin, 2026-11-05: Apple's rejection of what was submitted before must not hide
    where the new build stands (Vinventory 0.1.0 rejected, 1.0.0 built)."""
    build: dict[str, Any] = {"id": "CM", "app_id": "A", "status": "finished",
                             "at": "2026-11-05T13:00:00+00:00"}  # fmt: skip
    before = [{"version": "0.1.0", "state": "REJECTED"}]
    way = apps.ios_steps(True, build, None, None, before, "1.0.0")
    assert _names(way) == [
        ("Gebaut", "done"),
        ("Übertragen", "current"),
        ("Bei Apple", "todo"),
        ("Eingereicht", "todo"),
        ("Apple", "todo"),
    ]
    assert way.steps[-1].text == "zuletzt: 0.1.0 abgelehnt"
    assert way.steps[1].action == "appstore"

    # The hub renamed the rejected version to 1.0.0 and put the new build on it.
    renamed = [{"version": "1.0.0", "state": "REJECTED"}]
    sent = {"title": "Prüfung", "state": "ok", "text": "Eingereicht."}
    submitted = {"at": "2026-11-04T10:00:00+00:00", "steps": [sent]}
    chosen = {"title": "Build", "state": "ok", "text": "Build 14 gewählt."}
    pushed = {"at": "2026-11-05T14:00:00+00:00", "steps": [chosen]}
    way = apps.ios_steps(True, build, pushed, submitted, renamed, "1.0.0")
    assert way.row.action == "review-appstore"
    assert way.row.tone == "todo"  # not "fail": the rejection was of the old build
    current = way.steps[3]
    assert (current.name, current.state, current.label) == (
        "Eingereicht", "current", "Erneut einreichen")  # fmt: skip
    assert way.steps[-1].text == "zuletzt: 1.0.0 abgelehnt"
    assert way.steps[0].text == "Build 14"

    # Submitted after that push and rejected again: then it is Apple's verdict on it.
    again = {**submitted, "at": "2026-11-05T15:00:00+00:00"}
    way = apps.ios_steps(True, build, pushed, again, renamed, "1.0.0")
    assert way.steps[-1].state == "fail"
    assert way.row.action == "review-appstore"
    assert way.row.tone == "fail"


def test_ios_steps_at_apple_and_on_the_way() -> None:
    build: dict[str, Any] = {"id": "CM", "app_id": "A", "status": "building",
                             "at": "2026-11-05T13:00:00+00:00"}  # fmt: skip
    way = apps.ios_steps(True, build, None, None, None, "1.0.0")
    assert _names(way)[0] == ("Gebaut", "wait")
    assert way.steps[0].link == "https://codemagic.io/app/A/build/CM"
    review = [{"version": "1.0.0", "state": "IN_REVIEW"}]
    way = apps.ios_steps(True, {**build, "status": "finished"}, None, None, review, "1.0.0")
    assert [s.state for s in way.steps] == ["done", "done", "done", "done", "store"]
    assert way.row.tone == "done"
    assert way.row.status == "Version 1.0.0 wird von Apple geprüft."


def test_android_steps_as_a_way() -> None:
    way = apps.android_steps("1.1.0", True, _job(), None, "/admin/stores-android/a.aab")
    assert _names(way) == [("Gebaut", "done"), ("Interner Test", "done"),
                           ("Eingereicht", "current"), ("Google", "todo")]  # fmt: skip
    assert way.steps[0].text == "Build 323 (Version 1.1.0)"
    assert way.steps[0].at == "2026-10-28T14:13:47Z"
    assert way.steps[0].link == "/admin/stores-android/a.aab"
    # Google has an older build in production: a note on the last step.
    older = {"production": [{"status": "completed", "codes": ["322"]}]}
    way = apps.android_steps("1.1.0", True, _job(), None, "", older)
    assert way.steps[-1].text == "zuletzt: Build 322 in der Produktion (completed)"
    assert way.steps[2].state == "current"
    live = {"production": [{"status": "completed", "codes": ["323"]}]}
    way = apps.android_steps("1.1.0", True, _job(), None, "", live)
    assert way.steps[-1].state == "store"
    # The public Play page has that version: live (Benjamin, 2026-11-13).
    way = apps.android_steps("1.1.0", True, _job(), None, "", live, public="1.1.0")
    assert (way.steps[-1].state, way.row.tone) == ("done", "done")
    assert way.row.status == "Build 323 (1.1.0) ist bei Google Play live."
    way = apps.android_steps("1.1.0", True, _job(), None, "", live, public="1.0.0")
    assert way.steps[-1].state == "store"
    failed = apps.android_steps("1.1.0", True, _job("failed"), None, "")
    assert (failed.steps[0].state, failed.steps[0].label) == ("fail", "Neu bauen")
    # Also while the build before is live: the page said "live" and nothing of the failure
    # (Benjamin, 2026-12-23). A failed upload after the build is another matter.
    job = AndroidJob("failed", "BUILD FAILED in 24s\nFEHLER beim Bauen.", _job().latest)
    failed = apps.android_steps("1.1.0", True, job, None, "", live, public="1.1.0")
    assert (failed.steps[0].state, failed.steps[0].action) == ("fail", "build-android")
    job = AndroidJob("failed", "Hochladen zu Google Play …\n403", _job().latest)
    way = apps.android_steps("1.1.0", True, job, None, "", live, public="1.1.0")
    assert way.steps[-1].state == "done"


def test_the_card_shows_the_ways(tmp_path: Path) -> None:
    """The steps as the page renders them (_app_card.html), with the one button."""
    from allskyhub_server.web.templating import templates

    card = apps.Card("vinventory", "Vinventory", "eu.vinventory.app", "1.0.0")
    build: dict[str, Any] = {"id": "CM", "app_id": "A", "status": "finished",
                             "at": "2026-11-05T13:00:00+00:00"}  # fmt: skip
    card.steps = [
        apps.android_steps("1.0.0", True, _job(version="1.0.0"), None, "/a.aab"),
        apps.ios_steps(True, build, None, None, [{"version": "0.1.0", "state": "REJECTED"}],
                       "1.0.0"),
    ]  # fmt: skip
    card.rows = [w.row for w in card.steps]
    html = templates.env.get_template("_app_card.html").render(
        card=card,
        titles={},
        android_busy="",
        csrf_token="t",  # noqa: S106
    )
    assert html.count('aria-current="step"') == 2  # one current step per platform
    assert "zuletzt: 0.1.0 abgelehnt" in html
    assert 'value="appstore"' in html
    assert 'value="review-play"' in html
    assert "Codemagic ↗" in html


async def test_play_public_version() -> None:
    """The version on the public Play page; None without a page or a version on it."""
    pages = {"a.app": (200, 'x"141":[[["1.3.0"]],[[[36]],[[[24,"7.0"]]]]]'),
             "b.app": (404, ""), "c.app": (200, "<html>no version</html>")}  # fmt: skip

    def answer(request: httpx.Request) -> httpx.Response:
        code, text = pages[request.url.params["id"]]
        return httpx.Response(code, text=text)

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        assert await apps.play_public_version(client, "a.app") == "1.3.0"
        assert await apps.play_public_version(client, "b.app") is None
        assert await apps.play_public_version(client, "c.app") is None


def test_a_newer_version_on_main_asks_for_the_listing() -> None:
    """Benjamin, 2026-11-14: bortle 0.7.0 on main, the hub still at 0.4.0 (its listing
    copy) and live at Google, so the card looked done and offered no build."""
    play = {"production": [{"name": "0.4.0", "status": "completed", "codes": ["323"]}]}
    job = _job(version="0.4.0")
    row = apps.android_row("0.4.0", True, job, None, "", play, True, "0.4.0", "0.7.0")
    assert (row.action, row.tone) == ("play-listing", "todo")
    assert row.status.startswith("main ist Version 0.7.0; der Hub kennt noch 0.4.0.")
    # Same version on main, or allskyhub itself: as before.
    assert (
        apps.android_row("0.4.0", True, job, None, "", play, True, "0.4.0", "0.4.0").tone == "done"
    )
    assert (
        apps.android_row("0.4.0", True, job, None, "", play, False, "0.4.0", "0.7.0").tone == "done"
    )


async def test_main_version(tmp_path: Path) -> None:
    files = {"/repos/benhartwich/bortle-app/contents/pubspec.yaml": "name: x\nversion: 0.7.0+13\n",
             "/repos/benhartwich/vinventory/contents/apps/mobile/app.json":
                 '{"expo": {"version": "0.2.1"}}'}  # fmt: skip

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.url.params["ref"] == "main"
        text = files.get(request.url.path)
        return httpx.Response(200, text=text) if text else httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        hub = stores.Stores(tmp_path / "store", "benhartwich/allskyhub", client)
        assert await apps.main_version(client, hub, stores.OTHER_APPS["bortle"]) == "0.7.0"
        assert await apps.main_version(client, hub, stores.OTHER_APPS["vinventory"]) == "0.2.1"
        assert await apps.main_version(client, hub, stores.OTHER_APPS["wichtl"]) is None


async def test_a_released_version_with_new_commits_gets_the_next_one(tmp_path: Path) -> None:
    """Benjamin, 2026-12-04: Vinventory 1.0.0 released at Apple, a new commit on main, and
    the card stayed at 1.0.0 with nothing to build. The store check now chooses 1.0.1."""
    vinventory = stores.OTHER_APPS["vinventory"]
    new_commits: list[dict[str, Any]] = [{"sha": "c2", "commit": {
        "message": "Expo SDK", "committer": {"date": "2026-11-30T13:25:42Z"}}}]  # fmt: skip

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/apps":
            return httpx.Response(200, json={"data": [{"id": "A1"}]})
        if path == "/v1/apps/A1/appStoreVersions":
            released = {"versionString": "1.0.0", "appVersionState": "READY_FOR_DISTRIBUTION"}
            return httpx.Response(200, json={"data": [{"id": "V1", "attributes": released}]})
        if path == "/repos/benhartwich/vinventory/commits":
            return httpx.Response(200, json=new_commits)
        if path.endswith("/commits"):
            return httpx.Response(200, json=[])
        if path == "/repos/benhartwich/vinventory/contents/apps/mobile/app.json":
            return httpx.Response(200, text='{"expo": {"version": "1.0.0"}}')
        return httpx.Response(404)

    hub = stores.Stores(
        tmp_path / "store",
        "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(answer)),
        release_out=tmp_path / "release",
    )
    hub.vault.put("asc", *stores.parse_asc(_p8(), "2X9R4HXF34", ISSUER), by="a")
    hub.vault.put("codemagic", b"token", {"vinventory_app_id": "CM1"}, by="a")
    hub.vault.put(vinventory.android_upload, b"key", {}, by="a")
    done = tmp_path / "release-vinventory"
    done.mkdir()
    latest = {"build": 60, "version": "1.0.0", "commit": "69a7a5d",
              "built_at": "2026-11-24T21:31:03Z", "file": "vinventory-60.aab"}  # fmt: skip
    (done / "latest.json").write_text(json.dumps(latest))
    hub.vault.add_build({"id": "B1", "platform": "ios", "app": "vinventory",
                         "at": "2026-11-23T20:09:35+00:00"})  # fmt: skip

    # No new commit yet: a release stays as it is.
    saved = appstore.AUTO_VERSION.format(key="vinventory")
    new_commits_kept = new_commits[:]
    new_commits.clear()
    await apps.refresh_live(hub)
    assert hub.vault.read_json(saved) is None
    card = (await apps.cards(hub, only="vinventory"))[0]
    assert card.version != "1.0.1"

    new_commits.extend(new_commits_kept)
    await apps.refresh_live(hub)
    chosen = hub.vault.read_json(saved)
    assert chosen is not None
    assert (chosen["version"], chosen["base"]) == ("1.0.1", "1.0.0")
    card = (await apps.cards(hub, only="vinventory"))[0]
    assert card.version == "1.0.1"
    rows = {r.store: r for r in card.rows}
    # The iOS build of 23 November was 1.0.0: 1.0.1 is still to build, on both.
    assert rows["iOS"].action == "build-ios"
    assert rows["Android"].action == "build-android"
    # The time of the choice stays while it does (older iOS builds are of 1.0.0).
    await apps.refresh_live(hub)
    assert hub.vault.read_json(saved) == chosen
    # Android's request carries it.
    await hub.build("android", "a", app=vinventory)
    request = tmp_path / "android-release" / "request"
    assert request.read_text() == "app=vinventory\nversion=1.0.1\na\n"


def test_the_android_build_names_an_expo_apps_version() -> None:
    """Vinventory gets the automatic version too (store_version for every store build),
    as VINVENTORY_VERSION_NAME for its config plugin."""
    script = (
        Path(__file__).resolve().parents[2] / "deploy/android/allskyhub-android-build.sh"
    ).read_text()
    assert "if [[ $force == --release && -z $VARIANT ]]; then\n        store_version" in script
    assert '-e "VINVENTORY_VERSION_NAME=$version"' in script
