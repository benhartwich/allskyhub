"""Android TV as a release of its own at Google Play (Planetarino, Benjamin 2026-12-30)."""

from __future__ import annotations

import datetime as dt
import io
import json
import tarfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from allskyhub_server.admin import apps, stores
from allskyhub_server.settings import Settings
from tests.helpers import app_state, csrf_from, make_account
from tests.test_stores import _play_json  # pyright: ignore[reportPrivateUsage]

APP = stores.OTHER_APPS["planetarino"]
LONG = "Neue Show. " * 60


class Google:
    """Google Play with 0.9.1 (169) in the internal test."""

    def __init__(self) -> None:
        self.tracks: dict[str, Any] = {}
        self.raw: list[str] = []
        self.commits: list[dict[str, str]] = []
        self.deleted = 0
        self.has_tv = True
        self.reviewing = False
        self.by_hand = False
        self.repository = True

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        if request.url.host == "api.github.com":
            return httpx.Response(200, content=_store()) if self.repository else httpx.Response(500)
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "t"})
        assert "/applications/org.planetarino.tv/edits" in path
        rest = path.split("/edits", 1)[1]
        if rest == "":
            return httpx.Response(200, json={"id": "E"})
        if rest == "/E" and method == "DELETE":
            self.deleted += 1
            return httpx.Response(204)
        if rest == "/E/bundles":
            return httpx.Response(200, json={"versionCode": 170})
        if rest == "/E/listings":
            return httpx.Response(200, json={"listings": [
                {"language": "de-DE"}, {"language": "en-GB"}]})  # fmt: skip
        if rest == "/E/tracks/internal":
            return httpx.Response(200, json={"releases": [{"versionCodes": ["169"]}]})
        if rest.startswith("/E/tracks/") and method == "PUT":
            self.raw.append(request.url.raw_path.decode())
            track = rest.removeprefix("/E/tracks/")
            if track.startswith("tv:") and not self.has_tv:
                return httpx.Response(404, json={"error": {"message": "Track not found"}})
            self.tracks[track] = json.loads(request.content)
            return httpx.Response(200, json={})
        assert rest == "/E:commit"
        params = dict(request.url.params)
        if self.reviewing and "changesInReviewBehavior" in params:
            return httpx.Response(400, json={"error": {
                "message": "You already have changes in review.",
                "details": [{"reason": "CHANGES_ALREADY_IN_REVIEW"}]}})  # fmt: skip
        if self.by_hand and stores.NOT_SENT not in params:
            message = f"Please set the query parameter {stores.NOT_SENT} to true."
            return httpx.Response(400, json={"error": {"message": message}})
        self.commits.append(params)
        return httpx.Response(200, json={})


def _store() -> bytes:
    files = {
        "store/whats_new/de-DE.txt": LONG,
        "store/whats_new/en-US.txt": "The long text for Apple.",
        "store/whats_new/play/en-US.txt": "Short.",
    }
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, text in files.items():
            info = tarfile.TarInfo(f"planetarino-abc/{name}")
            info.size = len(text.encode())
            tar.addfile(info, io.BytesIO(text.encode()))
    return out.getvalue()


@pytest.fixture
def google() -> Google:
    return Google()


@pytest.fixture
def hub(tmp_path: Path, google: Google) -> stores.Stores:
    hub = stores.Stores(
        tmp_path / "store",
        "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(google)),
        release_out=tmp_path / "release",
    )
    hub.vault.put("play", *stores.parse_play(_play_json()), by="a")
    hub.vault.put("github", ("github_pat_" + "x" * 30).encode(), {}, "a")
    return hub


async def test_only_the_tv_track(hub: stores.Stores, google: Google) -> None:
    report = await hub.submit_play(APP.package, tv=True)
    assert [(s.title, s.state, s.text) for s in report.steps] == [
        ("Google Play: Android TV", "ok",
         "Version 169 ist für Android TV eingereicht und geht nach Googles Prüfung live.")
    ]  # fmt: skip
    assert list(google.tracks) == ["tv:production"]
    assert google.raw[0].endswith("/tracks/tv%3Aproduction")
    [release] = google.tracks["tv:production"]["releases"]
    assert (release["versionCodes"], release["status"]) == (["169"], "completed")
    notes = {n["language"]: n["text"] for n in release["releaseNotes"]}
    assert set(notes) == {"de-DE", "en-GB"}  # the languages Google's entry has
    assert notes["en-GB"] == "Short."
    assert len(notes["de-DE"]) <= 500
    assert notes["de-DE"].endswith("Show.")  # no half sentence
    assert google.commits == [stores.KEEP_REVIEW]

    google.tracks.clear()
    google.by_hand = True
    report = await hub.submit_play(APP.package)  # phones and tablets stay as they were
    assert list(google.tracks) == ["production"]
    assert report.steps[0].text == f"Version 169 steht in der Produktion. {stores.SEND_BY_HAND}"
    assert google.commits[-1] == {**stores.KEEP_REVIEW, stores.NOT_SENT: "true"}


async def test_a_running_review_goes_on(hub: stores.Stores, google: Google) -> None:
    google.reviewing = True
    for tv in (True, False):
        report = await hub.submit_play(APP.package, tv=tv)
        assert [(s.state, s.text) for s in report.steps] == [("fail", stores.IN_REVIEW)]
    assert not google.commits
    assert google.deleted == 2


async def test_a_running_review_is_replaced_on_request(hub: stores.Stores, google: Google) -> None:
    """Benjamin, 2027-01-02: 0.9.1 was still under review when 0.9.2 was ready."""
    google.reviewing = True
    report = await hub.submit_play(APP.package, replace=True)
    assert report.ok
    assert list(google.tracks) == ["production"]
    assert google.commits == [{}]  # Google's default: cancel the review, send all in again


def test_the_card_offers_to_replace_a_running_review() -> None:
    assert stores.IN_REVIEW.startswith(stores.STILL_REVIEWED)
    latest = {"build": 202, "version": "0.9.2", "built_at": "2027-01-02T08:28:18Z"}
    job = stores.AndroidJob("ok", "", latest)

    def row(text: str) -> apps.Row:
        steps = [{"title": "x", "state": "fail", "text": text}]
        saved = {"at": "2027-01-02T10:16:12+00:00", "steps": steps}
        return apps.android_steps("0.9.2", True, job, saved, "").row

    refused = row(stores.IN_REVIEW)
    assert (refused.tone, refused.action) == ("fail", "review-play-replace")
    assert "Build 202 (0.9.2)" in refused.status
    assert row("Etwas anderes.").action == "review-play"


async def test_a_new_build_never_cancels_a_review(
    hub: stores.Stores, google: Google, tmp_path: Path
) -> None:
    aab = tmp_path / "planetarino-170.aab"
    aab.write_bytes(b"x")
    google.reviewing = True
    assert await hub.play_upload(aab, APP.package) == (1, stores.UPLOAD_WAITS)
    assert (google.commits, google.deleted) == ([], 1)
    google.reviewing = False
    assert await hub.play_upload(aab, APP.package) == (0, "Version 170 ist im internen Test.")
    assert google.commits == [stores.KEEP_REVIEW]

    # The card says why, and TV waits for a build that is at Google.
    latest = {"build": 170, "version": "0.9.2", "built_at": "2026-12-31T10:00:00+00:00"}
    job = stores.AndroidJob("failed", f"Building\n{stores.UPLOAD_WAITS}", latest)
    row = apps.android_steps("0.9.2", True, job, None, "").row
    assert (row.tone, row.action) == ("fail", "build-android")
    assert "Google prüft gerade noch" in row.status
    assert apps.android_tv_steps("0.9.2", job, None, {"tv:production": []}).row.action is None


async def test_without_a_tv_track_or_the_repository(hub: stores.Stores, google: Google) -> None:
    google.has_tv = False
    report = await hub.submit_play(APP.package, tv=True)
    assert report.steps[0].state == "fail"
    assert "keinen eigenen Release-Track für Android TV" in report.steps[0].text
    assert not google.commits
    google.has_tv, google.repository = True, False
    assert (await hub.submit_play(APP.package, tv=True)).ok
    assert "releaseNotes" not in google.tracks["tv:production"]["releases"][0]


def test_the_tv_steps() -> None:
    latest = {"build": 169, "version": "0.9.1", "built_at": "2026-12-30T10:00:00+00:00"}
    job = stores.AndroidJob("ok", "", latest)

    def row(play: dict[str, Any] | None = None, review: str = "", version: str = "0.9.1",
            job: stores.AndroidJob = job) -> tuple[str, str | None]:  # fmt: skip
        steps = [{"title": "x", "state": review, "text": "Antwort."}]
        saved = {"at": "2026-12-30T11:00:00+00:00", "steps": steps} if review else None
        found = apps.android_tv_steps(
            version, job, saved, {"tv:production": [], **(play or {})}
        ).row
        return found.tone, found.action

    def at(status: str) -> dict[str, Any]:
        return {"tv:production": [{"status": status, "codes": ["169"]}]}

    submit = "review-play-tv"
    # The phones' release says nothing about TV.
    assert row({"production": [{"status": "completed", "codes": ["169"]}]}) == ("todo", submit)
    assert row(review="ok") == ("done", None)
    assert row(review="warn") == ("todo", submit)
    assert row(review="fail") == ("fail", submit)
    assert row(at("completed"), review="fail") == ("done", None)
    assert row(at("draft")) == ("todo", None)
    assert row(at("halted")) == ("fail", None)
    assert row(version="0.9.2") == ("done", None)  # first a new build
    assert row(job=stores.AndroidJob("running", "", latest)) == ("done", None)
    assert row(job=stores.AndroidJob("idle", "", None)) == ("done", None)


def test_without_its_own_track_tv_goes_with_the_phones() -> None:
    """Planetarino, 2026-12-31: Android TV "active" in the Play Console, but no TV track."""
    job = stores.AndroidJob("ok", "", {"build": 169, "version": "0.9.1"})
    play = {"production": [{"status": "completed", "codes": ["169"]}], "beta": []}
    way = apps.android_tv_steps("0.9.1", job, None, play)
    assert way.row.action is None
    assert "nichts extra" in way.row.status
    assert "noch nicht gefragt" in apps.android_tv_steps("0.9.1", job, None).row.status


async def test_the_button(
    app: FastAPI,
    client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    hub: stores.Stores,
    google: Google,
) -> None:
    hub.vault.put(APP.android_upload, *stores.make_android_upload(APP.title), by="a")
    out = tmp_path / "release-planetarino"
    out.mkdir()
    (out / "state").write_text("ok\n")
    (out / "planetarino-169.aab").write_bytes(b"x")
    (out / "latest.json").write_text(json.dumps(
        {"build": 169, "version": "0.9.1", "commit": "abc1234", "file": "planetarino-169.aab",
         "built_at": "2026-12-30T10:00:00+00:00"}
    ))  # fmt: skip
    now = dt.datetime.now(dt.UTC).isoformat()
    for key in ("allskyhub", *stores.OTHER_APPS):  # the page asks nobody by itself
        hub.vault.write_json(apps.live_file(key), {"at": now, "play": {"tv:production": []}})
    monkeypatch.setitem(app_state(app), "stores", hub)
    monkeypatch.setattr(settings, "admin_emails", await make_account(client))

    async def press(key: str, action: str = "review-play-tv") -> str:
        page = await client.get("/admin/apps")
        data = {"csrf_token": csrf_from(page.text), "app": key, "action": action}
        return (await client.post("/admin/apps", follow_redirects=True, data=data)).text

    card = (await client.get("/admin/apps/card/planetarino")).text
    assert "Android TV" in card
    assert "TV einreichen" in card
    assert "Submit TV" in (await client.get("/admin/apps/card/planetarino?lang=en")).text
    assert "TV einreichen" not in (await client.get("/admin/apps/card/bortle?lang=de")).text
    assert "keine eigene Einreichung für Android TV" in await press("bortle")
    assert not google.commits
    assert "ist für Android TV eingereicht" in await press("planetarino")
    assert list(google.tracks) == ["tv:production"]
    assert hub.vault.read_json("review-planetarino-play-tv.json") is not None
    assert hub.vault.read_json("review-planetarino-play.json") is None  # phones: their own

    # Google still reviews: the card offers to replace, and only that button cancels.
    google.commits.clear()
    google.reviewing = True
    assert "läuft unverändert weiter" in await press("planetarino", "review-play")
    assert not google.commits
    card = (await client.get("/admin/apps/card/planetarino?lang=de")).text
    assert 'value="review-play-replace"' in card
    assert "Prüfung abbrechen und neu einreichen" in card
    assert "ist eingereicht" in await press("planetarino", "review-play-replace")
    assert google.commits == [{}]
    saved = hub.vault.read_json("review-planetarino-play.json")
    assert saved is not None
    assert saved["steps"][0]["state"] == "ok"
