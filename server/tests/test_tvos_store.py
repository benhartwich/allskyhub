"""Planetarino's Apple TV version to the App Store (admin/appstore.py push_tvos, submit)."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from allskyhub_server.admin import apps, appstore, stores
from allskyhub_server.settings import Settings
from tests.helpers import app_state, csrf_from, make_account

PLANETARINO = stores.OTHER_APPS["planetarino"]


def _png(width: int, height: int) -> bytes:
    return b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + width.to_bytes(4) + height.to_bytes(4) + b"x"


def _files() -> dict[str, bytes]:
    files = {"review_notes_tv.txt": b"Use the remote.", "review_notes.txt": b"Tap."}
    for locale in appstore.LOCALES:
        for name in ("name", "subtitle", "keywords", "promotional_text", "description"):
            files[f"{locale}/{name}.txt"] = f"ios {name}".encode()
        files[f"{locale}/tv/description.txt"] = f"tv {locale}".encode()
        files[f"{locale}/tv/privacy_policy.txt"] = f"privacy {locale}".encode()
        files[f"screenshots/{locale}/1.png"] = _png(1290, 2796)
        files[f"screenshots/{locale}/tv/1.png"] = _png(1920, 1080)
        files[f"screenshots/{locale}/tv/2.png"] = _png(3840, 2160)
    return files


class Apple:
    """App Store Connect as far as the Apple TV version needs it, and the repository."""

    def __init__(self) -> None:
        self.files = _files()
        self.sent: list[tuple[str, str, dict[str, Any]]] = []
        self.versions: list[dict[str, Any]] = [
            {"id": "TV", "attributes": {"versionString": "1.0", "copyright": None,
                                        "appVersionState": "PREPARE_FOR_SUBMISSION"}}
        ]  # fmt: skip
        self.info_state = "WAITING_FOR_REVIEW"
        self.privacy: str | None = "as entered by hand"
        self.details = True  # the version has its review details already
        self.builds = [
            {"id": "B1", "attributes": {"version": "1", "usesNonExemptEncryption": False}}
        ]

    def tarball(self) -> bytes:
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w:gz") as tar:
            for name, data in self.files.items():
                info = tarfile.TarInfo(f"repo-abc/store/appstore/{name}")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return out.getvalue()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, params = request.url.path.removeprefix("/v1"), request.url.params
        if request.url.host in ("api.github.com", "codeload.github.com"):
            return httpx.Response(200, content=self.tarball())
        assert request.url.host == "api.appstoreconnect.apple.com"
        if request.method != "GET":
            data: dict[str, Any] = {}
            if request.content:
                data = json.loads(request.content)["data"]
            if path == "/appStoreReviewDetails":
                if "contactPhone" not in data["attributes"]:
                    detail = "You must provide a value for the attribute 'contactFirstName'"
                    return httpx.Response(409, json={"errors": [{"detail": detail}]})
                self.details = True
            self.sent.append((request.method, path, data))
            return httpx.Response(200, json={"data": {"id": "NEW", "attributes": {}}})
        found: Any = []
        if path == "/apps":
            found = [{"id": "APP"}]
        elif path == "/builds":
            assert params["filter[preReleaseVersion.platform]"] == "TV_OS"
            found = self.builds
        elif path == "/builds/B1/preReleaseVersion":
            found = {"id": "T", "attributes": {"version": "0.7.0"}}
        elif path == "/apps/APP/appStoreVersions":
            attrs = {"copyright": "2026 X", "appVersionState": "WAITING_FOR_REVIEW"}
            ios = {"id": "IOS", "attributes": {"versionString": "0.7.0", **attrs}}
            found = [ios] if params["filter[platform]"] == "IOS" else self.versions
        elif path == "/apps/APP/appInfos":
            found = [{"id": "INFO", "attributes": {"state": self.info_state}}]
        elif path == "/appInfos/INFO/appInfoLocalizations":
            text = {"privacyPolicyText": self.privacy}
            found = [
                {"id": f"I-{x}", "attributes": {"locale": x, **text}} for x in appstore.LOCALES
            ]
        elif path == "/appStoreVersions/TV/build":
            found = {"id": "B1", "attributes": {"version": "1"}}
        elif path == "/apps/APP/reviewSubmissions":
            assert params["filter[platform]"] == "TV_OS"
        elif path == "/appStoreVersions/TV/appStoreReviewDetail" and not self.details:
            return httpx.Response(404)
        elif path.endswith(("/appStoreReviewDetail", "/betaAppReviewDetail")):
            attrs = {"contactPhone": "+49 1", "demoAccountRequired": False}
            found = {"id": "D", "attributes": attrs}
        return httpx.Response(200, json={"data": found})


@pytest.fixture
def apple() -> Apple:
    return Apple()


@pytest.fixture
def hub(tmp_path: Path, apple: Apple, monkeypatch: pytest.MonkeyPatch) -> stores.Stores:
    hub = stores.Stores(
        tmp_path / "store",
        "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(apple)),
        release_out=tmp_path / "release",
    )
    monkeypatch.setattr(hub, "asc_auth", lambda: {"Authorization": "Bearer x"})
    hub.vault.put("asc", b"x", {}, "a")
    hub.vault.put("github", ("github_pat_" + "x" * 30).encode(), {}, "a")
    return hub


async def test_the_apple_tv_version_is_sent(hub: stores.Stores, apple: Apple) -> None:
    report = await appstore.push_report(hub, PLANETARINO, tvos=True)
    assert {s.state for s in report.steps} == {"ok"}, report.steps
    sent = {(path, str(data.get("id", ""))): data for _, path, data in apple.sent if data}
    # The version takes the build's number and the iOS version's copyright.
    own = [d["attributes"] for _, path, d in apple.sent if path == "/appStoreVersions/TV"]
    assert own == [{"versionString": "0.7.0"}, {"copyright": "2026 X"}]
    assert sent["/appStoreVersions/TV/relationships/build", "B1"] == {"type": "builds", "id": "B1"}
    texts = [d["attributes"] for _, path, d in apple.sent
             if path == "/appStoreVersionLocalizations"]  # fmt: skip
    assert [t["description"] for t in texts] == ["tv de-DE", "tv en-US"]
    assert texts[0]["keywords"] == "ios keywords"  # no own ones: those of iOS
    assert "whatsNew" not in texts[0]  # refused on a first version
    sets = [d["attributes"] for _, path, d in apple.sent if path == "/appScreenshotSets"]
    assert sets == [{"screenshotDisplayType": "APP_APPLE_TV"}] * 2
    notes = [d["attributes"] for _, path, d in apple.sent
             if path.startswith("/appStoreReviewDetails")]  # fmt: skip
    assert notes == [{"notes": "Use the remote."}]
    # Nothing of the iOS version or what both share.
    assert not [path for _, path, _ in apple.sent if "IOS" in path or "/appInfo" in path]


async def test_a_new_versions_review_details(hub: stores.Stores, apple: Apple) -> None:
    """Benjamin, 2026-12-25: Apple refused the notes before there was a contact."""
    apple.details = False
    report = await appstore.push_report(hub, PLANETARINO, tvos=True)
    assert {s.state for s in report.steps} == {"ok"}, report.steps
    made = [(method, d["attributes"]) for method, path, d in apple.sent
            if path.startswith("/appStoreReviewDetails")]  # fmt: skip
    assert made == [
        ("POST", {"contactPhone": "+49 1", "demoAccountRequired": False}),
        ("PATCH", {"notes": "Use the remote."}),
    ]


async def test_missing_material_sends_nothing(hub: stores.Stores, apple: Apple) -> None:
    del apple.files["de-DE/tv/description.txt"]
    del apple.files["review_notes_tv.txt"]
    apple.files["screenshots/en-US/tv/1.png"] = _png(1290, 2796)
    apple.files["en-US/tv/keywords.txt"] = b"x" * 101
    [step] = (await appstore.push_report(hub, PLANETARINO, tvos=True)).steps
    assert step.state == "fail"
    for text in ("de-DE/tv/description.txt fehlt", "review_notes_tv.txt fehlt",
                 "screenshots/en-US/tv/1.png ist nicht", "101 Zeichen"):  # fmt: skip
        assert text in step.text
    assert not apple.sent


async def test_the_privacy_text(hub: stores.Stores, apple: Apple) -> None:
    async def push() -> tuple[str, str]:
        report = await appstore.push_report(hub, PLANETARINO, tvos=True)
        return next((s.state, s.text) for s in report.steps if s.title == "Datenschutztext")

    apple.privacy = None  # and iOS is in review: Apple takes no change
    state, text = await push()
    assert state == "warn"
    assert "wenn die Prüfung der iOS-Version vorbei ist" in text
    assert not [path for _, path, _ in apple.sent if "/appInfo" in path]
    apple.info_state = "PREPARE_FOR_SUBMISSION"
    assert await push() == ("ok", "de-DE, en-US")
    own = [d["attributes"] for _, path, d in apple.sent if "/appInfoLocalizations/" in path]
    assert own == [{"privacyPolicyText": f"privacy {x}"} for x in appstore.LOCALES]


async def test_a_version_in_review_stays(hub: stores.Stores, apple: Apple) -> None:
    apple.versions[0]["attributes"]["appVersionState"] = "IN_REVIEW"
    [step] = (await appstore.push_report(hub, PLANETARINO, tvos=True)).steps
    assert (step.state, apple.sent) == ("warn", [])
    [step] = (await appstore.submit_report(hub, PLANETARINO, tvos=True)).steps
    assert "schon bei Apple" in step.text
    assert not apple.sent


async def test_no_build_yet(hub: stores.Stores, apple: Apple) -> None:
    apple.builds = []
    [step] = (await appstore.push_report(hub, PLANETARINO, tvos=True)).steps
    assert "noch keinen fertig verarbeiteten" in step.text
    assert not apple.sent


async def test_the_apple_tv_version_is_submitted(hub: stores.Stores, apple: Apple) -> None:
    # main may have moved on: the version keeps its build's number.
    hub.vault.write_json("live-planetarino.json", {"main_version": "0.8.0"})
    apple.versions[0]["attributes"]["versionString"] = "0.7.0"
    [step] = (await appstore.submit_report(hub, PLANETARINO, tvos=True)).steps
    assert step.text == "Version 0.7.0 mit Build 1 ist zur Prüfung eingereicht."
    assert [path for _, path, _ in apple.sent] == [
        "/reviewSubmissions", "/reviewSubmissionItems", "/reviewSubmissions/NEW",
    ]  # fmt: skip
    assert apple.sent[0][2]["attributes"] == {"platform": "TV_OS"}
    item = apple.sent[1][2]["relationships"]["appStoreVersion"]["data"]
    assert item == {"type": "appStoreVersions", "id": "TV"}


def test_the_steps_to_the_store() -> None:
    def way(
        pushed: Any = None, review: Any = None, state: str = "", main: str = "0.7.0"
    ) -> apps.Steps:
        check = {"id": "c", "app_id": "a", "status": "finished", "at": "2026-12-25T10:00:00+00:00"}
        build = {**check, "at": "2026-12-25T11:00:00+00:00"}
        there = {
            "build": "1",
            "version": "0.7.0",
            "state": "VALID",
            "at": "2026-12-25T11:20:00+00:00",
        }
        versions = [{"version": "0.7.0", "state": state}] if state else None
        return apps.tvos_steps(
            "planetarino", True, check, build, there, main, pushed, review, versions
        )

    def result(hour: int, state: str) -> dict[str, Any]:
        steps = [{"title": "Build", "state": state, "text": f"it is {state}"}]
        return {"at": f"2026-12-25T{hour}:00:00+00:00", "steps": steps}

    assert way().row.action == "appstore-tvos"
    assert way(result(10, "ok")).row.action == "appstore-tvos"  # an older build's
    assert way({"at": "x", "running": True}).row.tone == "wait"
    assert way(result(12, "fail")).row.tone == "fail"
    missing = way(result(12, "warn")).row
    assert (missing.action, missing.status) == ("appstore-tvos", "it is warn")
    assert way(result(12, "ok")).row.action == "review-tvos"
    assert way(result(12, "ok"), result(13, "fail")).row.tone == "fail"
    sent = way(result(12, "ok"), result(13, "ok"))
    assert [s.state for s in sent.steps] == ["done"] * 5 + ["todo"]
    assert way(result(12, "ok"), result(13, "ok"), "REJECTED").row.action == "review-tvos"
    assert way(state="WAITING_FOR_REVIEW").steps[-1].state == "store"
    assert way(state="READY_FOR_SALE").steps[-1].state == "done"
    # main has moved on to 0.8.0: Apple's word on the build's own version still counts.
    later = way(result(12, "ok"), result(13, "ok"), "REJECTED", main="0.8.0").row
    assert (later.action, "0.7.0" in later.status) == ("review-tvos", True)


async def test_the_buttons(
    app: FastAPI,
    client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    hub: stores.Stores,
    apple: Apple,
) -> None:
    now = "2999-01-01T00:00:00+00:00"  # the page asks nobody by itself
    for key in ("allskyhub", *stores.OTHER_APPS):
        hub.vault.write_json(apps.live_file(key), {"at": now})
    monkeypatch.setitem(app_state(app), "stores", hub)
    monkeypatch.setattr(settings, "admin_emails", await make_account(client))

    async def press(action: str, key: str = "planetarino") -> str:
        page = await client.get("/admin/apps")
        data = {"csrf_token": csrf_from(page.text), "app": key, "action": action}
        return (await client.post("/admin/apps", follow_redirects=True, data=data)).text

    assert "gibt es nicht für Apple TV" in await press("appstore-tvos", "bortle")
    assert "gibt es nicht für Apple TV" in await press("review-tvos", "allskyhub")
    assert not apple.sent
    assert "App Store für Apple TV übertragen gestartet" in await press("appstore-tvos")
    await hub.jobs[appstore.tv_profile(PLANETARINO).job]
    saved = appstore.state(hub, PLANETARINO, tvos=True)
    assert saved is not None
    assert saved["steps"][-1]["text"] == "Build 1 gewählt."
    assert appstore.state(hub, PLANETARINO) is None  # the iOS result is another file
    apple.versions[0]["attributes"]["versionString"] = "0.7.0"
    assert "ist zur Prüfung eingereicht" in await press("review-tvos")
    assert hub.vault.read_json("review-planetarino-appstore-tvos.json") is not None
    assert hub.vault.read_json("review-planetarino-appstore.json") is None
