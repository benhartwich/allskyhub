"""Planetarino's Google Play listing (admin/playlisting.py, Benjamin 2026-12-25)."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from allskyhub_server.admin import apps, appstore, playlisting, stores
from allskyhub_server.admin.stores import StoreError
from tests.test_stores import _play_json, _png  # pyright: ignore[reportPrivateUsage]

APP = stores.OTHER_APPS["planetarino"]


def _files() -> dict[str, bytes]:
    files = {
        "icon.png": _png(512, 512),
        "feature.png": _png(1024, 500),
        "tv_banner.png": _png(1280, 720),
        "screenshots/1.png": _png(1920, 1080),
        "screenshots/2.jpg": b"\xff\xd8second",
    }
    for language in stores.LANGUAGES:
        files[f"{language}/title.txt"] = b"Planetarino\n"
        files[f"{language}/short_description.txt"] = f"Short {language}".encode()
        files[f"{language}/full_description.txt"] = f"Full {language}".encode()
    return files


class Google:
    """Google Play with one listing; a change counts only once it is committed."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.details: dict[str, Any] = {"defaultLanguage": "de-DE", "contactPhone": "+49 1"}
        self.listings: dict[str, dict[str, Any]] = {}
        self.pictures: dict[str, list[bytes]] = {}  # "<language>/<kind>"
        self.sent: list[tuple[str, str]] = []
        self.commits: list[bool] = []  # with changesNotSentForReview?
        self.may_wait = True
        self.reviewing = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        if request.url.host == "api.github.com":
            return httpx.Response(200, content=self.tarball())
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "t"})
        assert "/applications/org.planetarino.tv/edits" in path
        rest = path.split("/edits", 1)[1]
        if rest == "":
            return httpx.Response(200, json={"id": "E"})
        assert "/tracks" not in rest
        rest = rest.removeprefix("/E")
        if method != "GET":
            self.sent.append((method, rest))
        if rest == ":commit":
            # Never a commit that would cancel a running review.
            assert request.url.params["changesInReviewBehavior"] == "ERROR_IF_IN_REVIEW"
            if self.reviewing:
                text = "You already have changes in review."
                return httpx.Response(400, json={"error": {"message": text}})
            waits = request.url.params.get("changesNotSentForReview") == "true"
            if waits and not self.may_wait:
                text = "The query parameter changesNotSentForReview must not be set."
                return httpx.Response(400, json={"error": {"message": text}})
            self.commits.append(waits)
            return httpx.Response(200, json={})
        if rest == "" and method == "DELETE":
            return httpx.Response(204)
        if rest == "/details":
            if method == "PUT":
                self.details = json.loads(request.content)
            return httpx.Response(200, json=self.details)
        if rest == "/listings":
            return httpx.Response(200, json={"listings": list(self.listings.values())})
        name = rest.removeprefix("/listings/")
        if method == "PUT":
            self.listings[name] = json.loads(request.content)
            return httpx.Response(200, json={})
        if method == "DELETE":
            self.pictures[name] = []
        elif method == "POST":
            assert path.startswith("/upload/")
            self.pictures.setdefault(name, []).append(request.content)
        found = [{"sha256": hashlib.sha256(b).hexdigest()} for b in self.pictures.get(name, [])]
        return httpx.Response(200, json={"images": found})

    def tarball(self) -> bytes:
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w:gz") as tar:
            for name, data in self.files.items():
                info = tarfile.TarInfo(f"planetarino-abc/store/play/{name}")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return out.getvalue()


def _hub(tmp_path: Path, google: Google) -> stores.Stores:
    hub = stores.Stores(
        tmp_path / "store",
        "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(google)),
        release_out=tmp_path / "release",
    )
    hub.vault.put("play", *stores.parse_play(_play_json()), by="a")
    hub.vault.put("github", ("github_pat_" + "x" * 30).encode(), {}, "a")
    return hub


async def test_an_empty_entry_is_filled(tmp_path: Path) -> None:
    google = Google(_files())
    hub = _hub(tmp_path, google)
    report = await hub.push_listing(APP)
    assert report.ok, report.steps
    assert [s.title for s in report.steps] == [
        "Store-Eintrag de-DE", "Store-Eintrag en-US", "Zur Prüfung senden",
    ]  # fmt: skip
    assert google.commits == [True]  # never to review by itself
    assert google.details["contactEmail"] == "support@webinx.eu"
    assert google.details["contactPhone"] == "+49 1"  # as entered in the Play Console
    assert google.listings["en-US"]["shortDescription"] == "Short en-US"
    shots = [google.files["screenshots/1.png"], google.files["screenshots/2.jpg"]]
    for language in stores.LANGUAGES:
        assert google.pictures[f"{language}/tvBanner"] == [google.files["tv_banner.png"]]
        for kind in playlisting.SHOTS:
            assert google.pictures[f"{language}/{kind}"] == shots
    assert playlisting.waiting(hub, APP.key) is None

    google.sent.clear()  # the same once more: no picture goes again
    google.details["contactWebsite"] += "/"  # as Google keeps it (Benjamin, 2026-12-25)
    assert (await hub.push_listing(APP)).ok
    assert not [p for m, p in google.sent if m in ("POST", "DELETE") and p != ":commit"]
    assert "/details" not in [p for _, p in google.sent]


async def test_another_entry_is_shown_first(tmp_path: Path) -> None:
    google = Google(_files())
    google.listings["en-GB"] = {"language": "en-GB", "title": "Old name", "video": "v"}
    google.listings["fr-FR"] = {"language": "fr-FR", "title": "Planetarino"}
    google.pictures["en-GB/icon"] = [b"old"]
    hub = _hub(tmp_path, google)
    report = await hub.push_listing(APP)
    texts = {s.title: s.text for s in report.steps}
    assert texts["Titel en-GB"] == "Bei Google „Old name“, neu „Planetarino“."
    assert "nicht dieselben Bilder" in texts["Symbol en-GB"]
    assert "Nichts übertragen" in texts
    assert google.sent == [("DELETE", "")]  # only the open edit thrown away
    [card] = await apps.cards(hub, APP.key)
    assert card.listing_waits

    google.listings["en-GB"]["title"] = "Newer name"  # changed since: shown again
    report = await hub.push_listing(APP, confirmed=True)
    assert "Newer name" in report.steps[0].text
    assert not google.commits

    report = await hub.push_listing(APP, confirmed=True)
    assert google.commits == [True]
    assert google.listings["en-GB"]["title"] == "Planetarino"
    assert google.listings["en-GB"]["video"] == "v"
    assert google.pictures["en-GB/icon"] == [google.files["icon.png"]]
    assert "en-US" not in google.listings
    assert "Nicht angefasst: fr-FR." in [s.text for s in report.steps]
    [card] = await apps.cards(hub, APP.key)
    assert not card.listing_waits


async def test_a_running_review_goes_on(tmp_path: Path) -> None:
    google = Google(_files())
    google.reviewing = True
    report = await _hub(tmp_path, google).push_listing(APP)
    assert [(s.state, s.text) for s in report.steps] == [("fail", stores.IN_REVIEW)]
    assert not google.commits
    assert google.sent[-1] == ("DELETE", "")  # the open edit thrown away


async def test_asks_before_google_reviews_at_once(tmp_path: Path) -> None:
    google = Google(_files())
    google.may_wait = False
    hub = _hub(tmp_path, google)
    report = await hub.push_listing(APP)
    assert [s.title for s in report.steps] == ["Nichts übertragen"]
    assert "sofort prüfen" in report.steps[0].text
    assert google.commits == []
    # The fake keeps uncommitted changes; the real edit was thrown away.
    assert google.sent[-1] == ("DELETE", "")
    google.listings, google.pictures = {}, {}
    google.details = {"defaultLanguage": "de-DE", "contactPhone": "+49 1"}
    report = await hub.push_listing(APP, confirmed=True)
    assert google.commits == [False]
    assert [s.state for s in report.steps] == ["ok", "ok"]


@pytest.mark.parametrize(
    ("name", "data", "message"),
    [
        ("tv_banner.png", None, "Im Repository fehlt play/tv_banner.png."),
        ("screenshots/2.jpg", None, "liegen 1 Bilder"),
        ("de-DE/title.txt", b"x" * 31, "Titel de-DE hat 31 Zeichen"),
    ],
)
async def test_the_files_are_checked_before_google_is_asked(
    tmp_path: Path, name: str, data: bytes | None, message: str
) -> None:
    google = Google(_files())
    if data is None:
        del google.files[name]
    else:
        google.files[name] = data
    report = await _hub(tmp_path, google).push_listing(APP)
    assert message in report.steps[0].text
    assert not google.sent


async def test_the_app_store_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Benjamin, 2026-12-25: "und appstore bitte auch einrichten lassen". An own description
    for the iPhone, the developer's contact, no test account, iPad found in its project."""
    sent: dict[str, Any] = {}
    files = {f"store/play/{name}": data for name, data in _files().items()}
    files["pyproject.toml"] = b'[project]\nversion = "0.7.0"\n'
    files["ios/Planetarino.xcodeproj/project.pbxproj"] = b'TARGETED_DEVICE_FAMILY = "1,2";\n'
    files["store/appstore/review_notes.txt"] = b"Start a show."
    for language in stores.LANGUAGES:
        for name in ("name", "subtitle", "keywords", "promotional_text", "description"):
            files[f"store/appstore/{language}/{name}.txt"] = f"{name} {language}".encode()

    def apple(request: httpx.Request) -> httpx.Response:
        path, method = request.url.path.removeprefix("/v1"), request.method
        if request.url.host == "api.github.com":
            out = io.BytesIO()
            with tarfile.open(fileobj=out, mode="w:gz") as tar:
                for name, data in files.items():
                    info = tarfile.TarInfo(f"planetarino-abc/{name}")
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
            return httpx.Response(200, content=out.getvalue())
        if method != "GET":
            body = json.loads(request.content)["data"]
            attributes = body.get("attributes", {})
            sent.setdefault(f"{method} {path}", []).append(attributes)
            return httpx.Response(200, json={"data": {"id": "X", "attributes": attributes}})
        data: Any = []
        if path == "/apps":
            hub_app = request.url.params["filter[bundleId]"] == stores.PACKAGE
            data = [{"id": "HUB" if hub_app else "PLAN"}]
        elif path == "/apps/PLAN/appStoreVersions":
            state = {"appVersionState": "PREPARE_FOR_SUBMISSION", "versionString": "1.0"}
            data = [{"id": "V", "attributes": state}]
        elif path == "/apps/PLAN/appInfos":
            data = [{"id": "I", "attributes": {"state": "PREPARE_FOR_SUBMISSION"}}]
        elif path == "/appInfos/I/ageRatingDeclaration":
            data = {"id": "A", "attributes": {"gambling": None}}
        elif path == "/appStoreVersions/V/appStoreReviewDetail":
            data = {"id": "R", "attributes": {"contactPhone": "", "demoAccountRequired": True}}
        elif path == "/apps/HUB/betaAppReviewDetail":
            attributes = {"contactPhone": "+49 1", "demoAccountPassword": "s3cret"}
            data = {"id": "HUB", "attributes": attributes}
        elif path == "/apps/PLAN/betaAppReviewDetail":
            data = {"id": "PLAN", "attributes": {"contactPhone": "+49 2"}}
        return httpx.Response(200, json={"data": data})

    hub = stores.Stores(
        tmp_path / "store",
        "benhartwich/allskyhub",
        httpx.AsyncClient(transport=httpx.MockTransport(apple)),
        release_out=tmp_path / "release",
    )
    monkeypatch.setattr(hub, "asc_auth", lambda: {"Authorization": "Bearer x"})
    hub.vault.put("asc", b"x", {}, "a")
    hub.vault.put("github", ("github_pat_" + "x" * 30).encode(), {}, "a")
    hub.vault.write_json("live-planetarino.json", {"main_version": "0.7.0"})
    report = await appstore.push_report(hub, APP)
    steps = {s.title: (s.state, s.text) for s in report.steps}
    assert steps["Versionsnummer"] == ("ok", "1.0 → 0.7.0")
    assert steps["Prüfkontakt"][0] == "ok", steps
    assert "2064 x 2752" in steps["iPad-Screenshots"][1]
    texts = sent["POST /appStoreVersionLocalizations"]
    assert [t["description"] for t in texts] == ["description de-DE", "description en-US"]
    # The contact before the notes: Apple refuses notes without one.
    assert sent["PATCH /appStoreReviewDetails/R"] == [
        {"contactPhone": "+49 1", "demoAccountRequired": False},
        {"notes": "Start a show."},
    ]
    # The beta contact that is there stays.
    assert sent["PATCH /betaAppReviewDetails/PLAN"] == [{"demoAccountRequired": False}]
    assert "s3cret" not in json.dumps(sent)
    assert not [key for key in sent if "Submission" in key]  # nothing to review by itself


@pytest.mark.parametrize("status", [200, 404])
@pytest.mark.parametrize("refused", [False, True])
async def test_the_review_contact_without_a_detail(status: int, refused: bool) -> None:
    """No review detail at Apple yet: it is made; a refusal never quotes the number."""
    sent: list[tuple[str, str, Any]] = []

    def apple(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1")
        if request.method != "GET":
            sent.append((request.method, path, json.loads(request.content)["data"]))
            if refused and path == "/appStoreReviewDetails":
                return httpx.Response(409, json={"errors": [{"detail": "bad phone +49 1"}]})
            return httpx.Response(200, json={"data": {}})
        if path == "/apps":
            return httpx.Response(200, json={"data": [{"id": "HUB"}]})
        if path.startswith("/appStoreVersions/"):
            return httpx.Response(status, json={"data": None})
        attributes = {"contactPhone": "+49 1"} if "/HUB/" in path else {}
        return httpx.Response(200, json={"data": {"id": "B", "attributes": attributes}})

    api = appstore._Api(  # pyright: ignore[reportPrivateUsage]
        httpx.AsyncClient(transport=httpx.MockTransport(apple)), lambda: {}
    )
    step = appstore._review_contact(api, "PLAN", "V")  # pyright: ignore[reportPrivateUsage]
    if refused:
        with pytest.raises(StoreError) as error:
            await step
        assert "HTTP 409" in str(error.value)
        assert "+49" not in str(error.value)
    else:
        assert "kein Testkonto" in await step
    wanted = {"contactPhone": "+49 1", "demoAccountRequired": False}
    assert [(m, p, d["attributes"]) for m, p, d in sent] == [
        ("POST", "/appStoreReviewDetails", wanted),
        ("PATCH", "/betaAppReviewDetails/B", wanted),  # also after a refusal
    ]
    version = {"data": {"type": "appStoreVersions", "id": "V"}}
    assert sent[0][2]["relationships"] == {"appStoreVersion": version}
