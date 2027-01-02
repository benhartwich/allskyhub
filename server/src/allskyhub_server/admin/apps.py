"""The admin's app page (/admin/apps): one card per app, one row per store, each with
where it stands and the one next step (Benjamin, 2026-10-28: the store part of the admin
page was too hard to follow).

It reads what the hub keeps (the Android job, Codemagic's build states, the last listing
push and review submission) and what the stores say now (live-<app>.json, refreshed in
the background at most every ten minutes): a release submitted by hand in the Play
Console or App Store Connect counts too (Benjamin, 2026-10-29: rows said "failed" for
apps that were in review). The steps are pure; the routes act.

Each platform shows its whole way as steps (Benjamin, 2026-11-05: "die anzeige ist so
schlecht und verwirrend"): iOS built → sent to App Store Connect → processed by Apple →
submitted → Apple's verdict; Android built → internal test → submitted → Google. One
step is the current one and carries the one button; a store's verdict on an older build
or version is only a note and never hides where the new build stands.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import re
from dataclasses import dataclass, field
from typing import Any, cast

import httpx

from allskyhub_server.admin import appstore, playlisting
from allskyhub_server.admin.deploy import API as GITHUB
from allskyhub_server.admin.deploy import github_headers
from allskyhub_server.admin.stores import (
    APP_PATHS,
    CM_DONE,
    CM_FAILED,
    OTHER_APPS,
    PACKAGE,
    PRODUCTION,
    STILL_REVIEWED,
    TV_PRODUCTION,
    AndroidJob,
    OtherApp,
    Report,
    StoreError,
    Stores,
    build_url,
    github_token,
)
from allskyhub_server.i18n import english, tr

log = logging.getLogger(__name__)

ACTIONS = (
    "setup", "build-android", "build-ios", "play-listing", "appstore",
    "review-play", "review-appstore", "apk", "build-test-apk", "build-screenshots",
    "take-screenshots", "testflight", "play-listing-confirm", "check-tvos", "build-tvos",
    "appstore-tvos", "review-tvos", "review-play-tv", "review-play-replace",
)  # fmt: skip
# What the stores say, kept this long before the page asks again.
LIVE_MAX_AGE = dt.timedelta(minutes=10)
LIVE_JOB = "live"
# The public store page: the version people get now. The Play API only tells that a
# release was sent to production, not whether Google still reviews it or it is live
# (Benjamin, 2026-11-13: 1.3.0 live, the page still waiting).
PLAY_PAGE = "https://play.google.com/store/apps/details"
_PLAY_VERSION = re.compile(r'\[\[\["(\d+(?:\.\d+){1,3})"\]\]')
# Apple's states of a version on its way and in the store.
APPLE_REVIEW = {
    "WAITING_FOR_REVIEW": "wartet bei Apple auf die Prüfung",
    "IN_REVIEW": "wird von Apple geprüft",
    "PENDING_DEVELOPER_RELEASE": "ist von Apple freigegeben und wartet auf die Veröffentlichung",
    "PENDING_APPLE_RELEASE": "ist von Apple freigegeben",
    "PROCESSING_FOR_APP_STORE": "ist freigegeben und kommt gleich in den App Store",
    "READY_FOR_SALE": "ist im App Store",
    "READY_FOR_DISTRIBUTION": "ist im App Store",
}
APPLE_REVIEW_EN = {
    "WAITING_FOR_REVIEW": "waits at Apple for review",
    "IN_REVIEW": "is in review at Apple",
    "PENDING_DEVELOPER_RELEASE": "is approved by Apple and waits to be released",
    "PENDING_APPLE_RELEASE": "is approved by Apple",
    "PROCESSING_FOR_APP_STORE": "is approved and comes to the App Store shortly",
    "READY_FOR_SALE": "is in the App Store",
    "READY_FOR_DISTRIBUTION": "is in the App Store",
}
APPLE_REJECTED = {"REJECTED", "METADATA_REJECTED", "INVALID_BINARY"}
# main's commits read per app and path at most (GitHub's page); more show as "100+".
COMMITS_MAX = 100
# All the hub keeps: the newest ten and each app's newest per platform (Vault.add_build).
BUILDS = 100
COMMITS_DEFAULT_DAYS = 30  # how far back when no build is known


@dataclass(frozen=True)
class Step:
    """One stage of a platform's way: done, current (the next thing to do), wait (the hub
    or Codemagic is busy), store (Apple or Google have it), fail, or todo (later)."""

    name: str
    state: str
    text: str = ""
    at: str = ""  # ISO time, shown in the hub's zone
    link: str | None = None
    link_label: str = ""
    action: str | None = None  # one of ACTIONS
    label: str = ""
    more: tuple[tuple[str, str], ...] = ()  # further links: address, label


@dataclass(frozen=True)
class Steps:
    store: str  # "Android", "Android TV", "iOS" or "Apple TV"
    version: str
    steps: tuple[Step, ...]

    @property
    def row(self) -> Row:
        """The one line for the overview and the commits line (_pending.html): the
        current step, else the last one reached."""
        tones = {"current": "todo", "wait": "wait", "fail": "fail"}
        now = next((s for s in self.steps if s.state in tones), None)
        if now is not None:
            return Row(self.store, tones[now.state], now.text, now.action, now.label,
                       now.link, now.link_label)  # fmt: skip
        reached = [s for s in self.steps if s.state in ("done", "store")]
        last = reached[-1] if reached else self.steps[0]
        return Row(self.store, "done", last.text, None, "", last.link, last.link_label)


@dataclass(frozen=True)
class Row:
    store: str  # "Android", "Android TV", "iOS" or "Apple TV"
    tone: str  # done, todo, wait, fail
    status: str
    action: str | None = None  # one of ACTIONS
    label: str = ""
    link: str | None = None  # a build on Codemagic, or the App Bundle
    link_label: str = ""


@dataclass
class Card:
    key: str  # "allskyhub" or OtherApp.key
    title: str
    package: str
    version: str
    rows: list[Row] = field(default_factory=lambda: list[Row]())
    steps: list[Steps] = field(default_factory=lambda: list[Steps]())
    android: AndroidJob | None = None
    results: list[tuple[str, dict[str, Any]]] = field(
        default_factory=lambda: list[tuple[str, dict[str, Any]]]()
    )
    live_at: str = ""  # when Apple and Google were last asked
    # main's commits that change the app and are newer than the platform's last build:
    # {"android": n, "ios": n}; None where unknown (no build, GitHub not asked yet).
    pending: dict[str, int | None] = field(default_factory=dict[str, int | None])
    apk: dict[str, Any] | None = None  # the APK for /download/<key>.apk (Stores.apk)
    test: AndroidJob | None = None  # the server's test APK (OtherApp.test_apk)
    screenshots: bool = False  # its codemagic.yaml can make store screenshots
    # The demo account for the screenshot run: None when the app needs none, "" when it
    # is not entered yet, else its login (OtherApp.review_vars).
    review_login: str | None = None
    review_at: str = ""  # when the demo account was saved
    stores: bool = True  # False: only the test APK (OtherApp.stores)
    tv: bool = False  # OtherApp.tv
    tvos: bool = False  # OtherApp.tvos_check
    tvos_ready: bool = False  # its last check was green
    # The last Play listing transfer stopped and waits for a second button (playlisting.py).
    listing_waits: bool = False

    @property
    def waiting(self) -> bool:
        """Something of this app is on its way: the card then polls itself."""
        return (
            any(r.tone == "wait" for r in self.rows)
            or bool(self.test and self.test.busy)
            or any(result.get("running") for _, result in self.results)
        )


def live_file(key: str) -> str:
    return appstore.LIVE_FILE.format(key=key)


def live_of(stores: Stores, key: str) -> dict[str, Any]:
    return stores.vault.read_json(live_file(key)) or {}


def _stale(stores: Stores) -> bool:
    now = dt.datetime.now(dt.UTC)
    for key in ("allskyhub", *OTHER_APPS):
        try:
            at = dt.datetime.fromisoformat(str(live_of(stores, key).get("at", "")))
        except ValueError:
            return True
        if now - at > LIVE_MAX_AGE:
            return True
    return False


def _sent(play: dict[str, Any] | None) -> bool:
    """Whether Google has a release sent to production (not only a draft)."""
    releases: list[dict[str, Any]] = (play or {}).get("production") or []
    return any(r.get("status") in ("completed", "inProgress") for r in releases)


async def play_public_version(client: httpx.AsyncClient, package: str) -> str | None:
    """The version on the app's public Play page, None where there is none (not yet
    published, or Google changed the page)."""
    r = await client.get(PLAY_PAGE, params={"id": package, "hl": "en"},
                         headers={"User-Agent": "Mozilla/5.0"}, follow_redirects=True)  # fmt: skip
    if r.status_code != 200:
        return None
    found = _PLAY_VERSION.search(r.text)
    return found.group(1) if found else None


async def refresh_live(stores: Stores) -> None:
    """Ask Apple and Google where each app stands; what one of them cannot answer is
    left out (the rows then go by the hub's own records)."""
    client = stores.client or httpx.AsyncClient(timeout=30)
    try:
        for app in (None, *OTHER_APPS.values()):
            key = app.key if app else "allskyhub"
            found: dict[str, Any] = {"at": _now()}
            if app is not None and not app.stores:
                # Only the test APK: main's commits since its last build, nothing else.
                built = str((stores.test_job(app).latest or {}).get("built_at", ""))
                since = (_when(built) or dt.datetime.now(dt.UTC)) - dt.timedelta(
                    days=1 if built else COMMITS_DEFAULT_DAYS
                )
                try:
                    found["commits"] = await main_commits(
                        client, stores, app, since.isoformat(timespec="seconds")
                    )
                except (StoreError, httpx.HTTPError, KeyError, ValueError) as exc:
                    log.info("main's commits of %s: %s", key, exc)
                stores.vault.write_json(live_file(key), found)
                continue
            if stores.vault.has("asc"):
                try:
                    found["apple"] = await appstore.live(
                        client, stores.asc_auth, appstore.profile(app)
                    )
                except (StoreError, httpx.HTTPError, KeyError, ValueError) as exc:
                    log.info("live state %s at Apple: %s", key, exc)
            if stores.vault.has("asc") and app is not None and app.tvos_release:
                try:
                    found["tvos"] = await appstore.tvos_build(
                        client, stores.asc_auth, appstore.profile(app)
                    )
                except (StoreError, httpx.HTTPError, KeyError, ValueError) as exc:
                    log.info("Apple TV build of %s at Apple: %s", key, exc)
                try:
                    found["apple_tvos"] = await appstore.live(
                        client, stores.asc_auth, appstore.tv_profile(app)
                    )
                except (StoreError, httpx.HTTPError, KeyError, ValueError) as exc:
                    log.info("Apple TV versions of %s at Apple: %s", key, exc)
            # Not while an App Bundle goes up: Google lets a new edit expire the upload's
            # (vinventory build 25, 2026-10-29: "This edit has expired").
            # Nor while the hub has an edit of its own open (listing, submission).
            busy = stores.android_busy() or stores.play_edits.locked()
            if stores.vault.has("play") and not busy:
                try:
                    found["play"] = await stores.play_tracks(app.package if app else PACKAGE)
                except (StoreError, httpx.HTTPError, KeyError, ValueError) as exc:
                    log.info("live state %s at Google: %s", key, exc)
            if _sent(cast(dict[str, Any] | None, found.get("play"))):
                try:
                    found["play_public"] = await play_public_version(
                        client, app.package if app else PACKAGE
                    )
                except httpx.HTTPError as exc:
                    log.info("public Play page of %s: %s", key, exc)
            try:
                found["ios_built"] = await stores.last_ios_build(app)
            except (StoreError, httpx.HTTPError, KeyError, ValueError) as exc:
                log.info("last iOS build of %s: %s", key, exc)
            try:
                found["commits"] = await main_commits(client, stores, app, _since(stores, app))
            except (StoreError, httpx.HTTPError, KeyError, ValueError) as exc:
                log.info("main's commits of %s: %s", key, exc)
            main: str | None = None
            try:
                main = await (
                    main_version(client, stores, app)
                    if app
                    else appstore.main_version(client, stores, None)
                )
            except (
                StoreError,
                httpx.HTTPError,
            ) as exc:  # the GitHub token, say: the rest still runs
                log.info("main's version of %s: %s", key, exc)
            if app is not None:
                found["main_version"] = main
            _choose_version(stores, app, found, main)
            stores.vault.write_json(live_file(key), found)
    finally:
        if client is not stores.client:
            await client.aclose()


# Which app needs a new build (Benjamin, 2026-10-29: "welche Apps einen neuen Stand haben
# und entsprechend neu gebaut und eingereicht werden müssen"): main's commits that touch
# the app's folders, against each platform's last build.


def _when(text: object) -> dt.datetime | None:
    try:
        when = dt.datetime.fromisoformat(str(text))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=dt.UTC)


def _ios_build(stores: Stores, key: str) -> dict[str, Any] | None:
    """The newest iOS build started here (Codemagic builds main as it is then)."""
    return next(
        (b for b in stores.vault.builds()
         if b.get("platform") == "ios" and str(b.get("app") or "allskyhub") == key),
        None,
    )  # fmt: skip


def _ios_at(stores: Stores, key: str, live: dict[str, Any]) -> str:
    """The start of the last iOS build: Codemagic's own record, else the hub's."""
    return str(live.get("ios_built") or (_ios_build(stores, key) or {}).get("at", ""))


def _since(stores: Stores, app: OtherApp | None) -> str:
    """From the older of the two last builds on, a day earlier for clock skew."""
    key = app.key if app else "allskyhub"
    bases = [
        _when((stores.android_job(app).latest or {}).get("built_at")),
        _when(_ios_at(stores, key, live_of(stores, key))),
    ]
    known = [b for b in bases if b is not None]
    start = (
        min(known) - dt.timedelta(days=1)
        if len(known) == len(bases)
        else dt.datetime.now(dt.UTC) - dt.timedelta(days=COMMITS_DEFAULT_DAYS)
    )
    return start.isoformat(timespec="seconds")


def _choose_version(
    stores: Stores, app: OtherApp | None, found: dict[str, Any], main: str | None
) -> None:
    """Apple closed main's version and main has new app commits: the next patch version
    now, not only when an iOS build starts (Vinventory, 2026-12-04: 1.0.0 released, a
    new commit, and the card still at 1.0.0 with nothing to build). Without new commits
    a release stays as it is."""
    apple = cast(list[dict[str, str]] | None, found.get("apple"))
    commits = cast(list[dict[str, str]] | None, found.get("commits"))
    if not main or apple is None:
        return
    key = app.key if app else "allskyhub"
    latest = stores.android_job(app).latest or {}
    new = (
        pending(commits, "", _ios_at(stores, key, found)),
        pending(commits, str(latest.get("commit", "")), str(latest.get("built_at", ""))),
    )
    if any(n for n in new):
        appstore.remember_version(stores, app, main, apple)


async def main_version(client: httpx.AsyncClient, stores: Stores, app: OtherApp) -> str | None:
    """A further app's version on main. The hub otherwise knows only its copy from the
    last listing fetch (Benjamin, 2026-11-14: bortle 0.7.0 on main, the hub still at
    0.4.0 and no way to build)."""
    headers = {**github_headers(github_token(stores.vault)),
               "Accept": "application/vnd.github.raw+json"}  # fmt: skip
    r = await client.get(f"{GITHUB}/repos/{app.repo}/contents/{app.version_file}",
                         params={"ref": "main"}, headers=headers)  # fmt: skip
    if r.status_code != 200:
        return None
    return appstore.version_in(app.version_file, r.text)


async def main_commits(
    client: httpx.AsyncClient, stores: Stores, app: OtherApp | None, since: str
) -> list[dict[str, str]]:
    """main's commits since ``since`` that touch the app, newest first (sha, date, title)."""
    repo = app.repo if app else stores.repo
    paths = app.app_paths if app else APP_PATHS
    headers = github_headers(github_token(stores.vault))
    found: dict[str, dict[str, str]] = {}
    for path in paths or ("",):
        params = {"sha": "main", "since": since, "per_page": str(COMMITS_MAX)}
        if path:
            params["path"] = path
        r = await client.get(f"{GITHUB}/repos/{repo}/commits", params=params, headers=headers)
        if r.status_code != 200:
            raise StoreError(f"GitHub antwortet HTTP {r.status_code}.")
        body: Any = r.json()
        for c in cast(list[Any], body) if isinstance(body, list) else []:
            if not isinstance(c, dict):
                continue
            item = cast(dict[str, Any], c)
            commit = cast(dict[str, Any], item.get("commit") or {})
            committer = cast(dict[str, Any], commit.get("committer") or {})
            sha = str(item.get("sha", ""))
            if sha:
                found[sha] = {
                    "sha": sha,
                    "date": str(committer.get("date", "")),
                    "title": str(commit.get("message", "")).split("\n", 1)[0][:120],
                }
    return sorted(found.values(), key=lambda c: c["date"], reverse=True)


def pending(commits: list[dict[str, str]] | None, sha: str, at: str) -> int | None:
    """How many of main's app commits a build of ``sha`` (or, without one, started at
    ``at``) does not have; None when that is not known."""
    if commits is None:
        return None
    if sha:
        for i, c in enumerate(commits):
            if c["sha"].startswith(sha):
                return i
    base = _when(at)
    if base is None:
        return None
    return sum(1 for c in commits if (d := _when(c["date"])) is not None and d > base)


def live_busy(stores: Stores) -> bool:
    """Apple, Google and GitHub are being asked right now: what the page shows is from
    before, so it reloads itself until the answers are there."""
    task = stores.jobs.get(LIVE_JOB)
    return task is not None and not task.done()


def start_live(stores: Stores, *, force: bool = False) -> bool:
    """Refresh in the background when the last answers are older than LIVE_MAX_AGE."""
    if live_busy(stores) or not (force or _stale(stores)):
        return False

    async def run() -> Report:
        try:
            await refresh_live(stores)
        except Exception:  # a bug: the page still works from the hub's own records
            log.exception("live store state failed")
        return Report()

    stores.jobs[LIVE_JOB] = asyncio.create_task(run())
    return True


def review_file(key: str, store: str) -> str:
    return f"review-{key}-{store}.json"


def save_review(stores: Stores, key: str, store: str, by: str, report: Report) -> None:
    steps = [{"title": s.title, "state": s.state, "text": s.text} for s in report.steps]
    stores.vault.write_json(review_file(key, store), {"at": _now(), "by": by, "steps": steps})


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def _state(steps: list[dict[str, Any]]) -> str:
    """The worst state of a result's steps: ok, warn or fail."""
    states = {str(s.get("state")) for s in steps}
    return "fail" if "fail" in states else "warn" if "warn" in states else "ok"


def _text(steps: list[dict[str, Any]]) -> str:
    return " ".join(str(s.get("text", "")) for s in steps if s.get("state") != "ok") or " ".join(
        str(s.get("text", "")) for s in steps
    )


def version_of(stores: Stores, app: OtherApp | None) -> str:
    """The version the stores get: app/pubspec.yaml here, a further app's from its
    repository (the copy of the last listing fetch), else its fixed fallback."""
    return appstore.store_version(stores, app)


def _newer(a: str, b: str) -> bool:
    """Whether version ``a`` is past ``b`` ("0.4.0" > "0.3.1"); unreadable ones are not."""

    def parts(v: str) -> tuple[int, ...] | None:
        try:
            return tuple(int(x) for x in v.split("+")[0].split("."))
        except ValueError:
            return None

    pa, pb = parts(a), parts(b)
    return pa is not None and pb is not None and pa > pb


def _production(
    play: dict[str, Any] | None, code: str, track: str = PRODUCTION
) -> dict[str, Any] | None:
    """The production release holding that version code, if Google has one."""
    releases: list[dict[str, Any]] = (play or {}).get(track) or []
    return next((r for r in releases if code in (r.get("codes") or [])), None)


def _steps(store: str, version: str, names: tuple[str, ...], *done: Step) -> Steps:
    """The steps given, then the rest of ``names`` still to come."""
    rest = tuple(Step(n, "todo") for n in names[len(done) :])
    return Steps(store, version, (*done, *rest))


# Texts of several steps, in the request's language (step names stay German keys; the
# page translates them, _app_card.html).
def _not_set_up() -> str:
    return tr("Noch nicht eingerichtet.", "Not set up yet.")


def _no_build() -> str:
    return tr("Noch kein Build.", "No build yet.")


def _build_release() -> str:
    return tr("Release bauen", "Build release")


def _build_again() -> str:
    return tr("Neu bauen", "Build again")


def _send_listing() -> str:
    return tr("Store-Eintrag übertragen", "Send store listing")


def _send_appstore() -> str:
    return tr("App Store übertragen", "Send to App Store")


def _submit() -> str:
    return tr("Zur Prüfung einreichen", "Submit for review")


def _submit_again() -> str:
    return tr("Erneut einreichen", "Submit again")


def _submit_failed() -> str:
    return tr("Einreichen ging nicht: ", "Submitting failed: ")


def _at_codemagic() -> str:
    return tr("Bei Codemagic ansehen", "View at Codemagic")


def _last() -> str:
    return tr("zuletzt:", "last:")


ANDROID = ("Gebaut", "Interner Test", "Eingereicht", "Google")


def android_steps(
    version: str,
    has_key: bool,
    job: AndroidJob,
    review: dict[str, Any] | None,
    aab: str,
    play: dict[str, Any] | None = None,
    further: bool = False,
    public: str | None = None,
    main: str | None = None,
) -> Steps:
    latest = job.latest or {}

    def way(*done: Step) -> Steps:
        return _steps("Android", version, ANDROID, *done)

    if not has_key:
        return way(Step("Gebaut", "current", _not_set_up(), action="setup",
                        label=tr("Einrichten", "Set up")))  # fmt: skip
    if job.busy:
        return way(
            Step(
                "Gebaut",
                "wait",
                tr(
                    "Der Server baut gerade das App Bundle …",
                    "The server is building the App Bundle …",
                ),
            )
        )
    if further and main and _newer(main, version):
        newer = tr(f"main ist Version {main}; der Hub kennt noch {version}. „Store-Eintrag "
                   "übertragen“ holt den neuen Stand, danach lässt er sich bauen.",
                   f"main is version {main}; the hub still knows {version}. \"Send store "
                   "listing\" fetches the new state, then it can be built.")  # fmt: skip
        return way(Step("Gebaut", "current", newer, action="play-listing",
                        label=_send_listing()))  # fmt: skip
    number, built = latest.get("build"), str(latest.get("version", ""))
    at = str(latest.get("built_at", ""))
    made = Step("Gebaut", "done", f"Build {number} (Version {built})", at, aab or None,
                "App Bundle ↓")  # fmt: skip
    release = _production(play, str(number)) if latest and built == version else None
    if job.build_failed:  # a later build than the one Google has (2026-12-23)
        release = None
    if release is not None:  # also when submitted by hand in the Play Console
        status = release.get("status")
        earlier = (made, Step("Interner Test", "done"), Step("Eingereicht", "done"))
        if status == "draft":
            draft = tr(f"Build {number} ({built}) liegt als Entwurf in der Produktion: in der "
                       "Play Console einführen.",
                       f"Build {number} ({built}) is a draft in production: roll it out in the "
                       "Play Console.")  # fmt: skip
            return way(*earlier, Step("Google", "current", draft))
        if status == "halted":
            return way(*earlier, Step("Google", "fail", tr(f"Build {number} ({built}): die "
                       "Einführung ist angehalten (Play Console).",
                       f"Build {number} ({built}): the rollout is halted "
                       "(Play Console).")))  # fmt: skip
        if public == built:
            return way(*earlier, Step("Google", "done", tr(f"Build {number} ({built}) ist bei "
                       "Google Play live.",
                       f"Build {number} ({built}) is live on Google Play.")))  # fmt: skip
        return way(*earlier, Step("Google", "store", tr(f"Build {number} ({built}) ist in der "
                   "Produktion: bei Google in Prüfung oder schon live.",
                   f"Build {number} ({built}) is in production: in review at Google or already "
                   "live.")))  # fmt: skip
    if job.upload_waits:
        return way(Step("Gebaut", "fail", tr("Google prüft gerade noch eine Einreichung; der neue "
                        "Build ist deshalb nicht hochgeladen. Nach der Prüfung noch einmal bauen.",
                        "Google is still reviewing a submission, so the new build is not "
                        "uploaded. Build again after the review."), action="build-android",
                        label=_build_again()))  # fmt: skip
    if job.state == "failed":
        return way(Step("Gebaut", "fail", tr("Der letzte Build ist fehlgeschlagen (Protokoll "
                        "unten).", "The last build failed (log below)."), action="build-android",
                        label=_build_again()))  # fmt: skip
    if not latest:
        return way(Step("Gebaut", "current", _no_build(), action="build-android",
                        label=_build_release()))  # fmt: skip
    if built != version and further and _newer(built, version):
        # The build is main; the hub's copy of a further app's version is from the last
        # listing fetch. Building again never changes that (bortle, Benjamin 2026-11-07).
        stale = tr(f"Build {number} ist Version {built}; der Hub kennt noch {version}. "
                   "„Store-Eintrag übertragen“ holt den neuen Stand aus dem Repository.",
                   f"Build {number} is version {built}; the hub still knows {version}. "
                   "\"Send store listing\" fetches the new state from the repository.")  # fmt: skip
        return way(Step("Gebaut", "current", stale, at, action="play-listing",
                        label=_send_listing()))  # fmt: skip
    if built != version:
        other = tr(
            f"Build {number} ist Version {built}, nicht {version}.",
            f"Build {number} is version {built}, not {version}.",
        )
        return way(Step("Gebaut", "current", other, at, action="build-android",
                        label=_build_release()))  # fmt: skip
    if job.state == "built":
        return way(made, Step("Interner Test", "current", tr(f"Build {number} ist gebaut. "
                   "Google kennt die App noch nicht: dieses erste App Bundle einmal von Hand "
                   "in der Play Console hochladen.", f"Build {number} is built. Google does not "
                   "know the app yet: upload this first App Bundle once by hand in the Play "
                   "Console."), link=aab, link_label=tr("App Bundle herunterladen",
                   "Download App Bundle")))  # fmt: skip
    tested = Step(
        "Interner Test", "done", tr("Google Play: interner Test", "Google Play: internal test")
    )
    google = Step("Google", "todo", _older_release(play, str(number)))
    if review and str(review.get("at", "")) > at:
        steps: list[dict[str, Any]] = review.get("steps") or []
        state, sent_at = _state(steps), str(review.get("at", ""))
        if state == "fail" and _text(steps).startswith(STILL_REVIEWED):
            return way(made, tested, Step("Eingereicht", "fail", tr(
                       "Google prüft noch eine frühere Einreichung. Warten und danach einreichen, "
                       f"oder jetzt abbrechen: dann prüft Google gleich Build {number} ({built}).",
                       "Google is still reviewing an earlier submission. Wait and submit then, or "
                       f"cancel it now: Google then reviews build {number} ({built}) instead."),
                       sent_at, action="review-play-replace",
                       label=tr("Prüfung abbrechen und neu einreichen",
                                "Cancel review and submit again")), google)  # fmt: skip
        if state == "fail":
            return way(made, tested, Step("Eingereicht", "fail", _submit_failed() +
                       f"{_text(steps)}", sent_at, action="review-play",
                       label=_submit_again()), google)  # fmt: skip
        if state == "warn":  # a draft to roll out in the Play Console, or an account missing
            return way(made, tested, Step("Eingereicht", "current", _text(steps), sent_at,
                       action="review-play", label=_submit_again()), google)  # fmt: skip
        return way(made, tested, Step("Eingereicht", "done", _text(steps), sent_at), google)
    return way(made, tested, Step("Eingereicht", "current", tr(f"Build {number} (Version "
               f"{built}) ist im internen Test.", f"Build {number} (version {built}) is in "
               "internal testing."), action="review-play",
               label=_submit()), google)  # fmt: skip


ANDROID_TV = ("Interner Test", "Eingereicht", "Google")


def android_tv_steps(
    version: str,
    job: AndroidJob,
    review: dict[str, Any] | None,
    play: dict[str, Any] | None = None,
) -> Steps:
    """Android TV: part of the release for phones and tablets, unless the app has its own
    track for it at Google (``tv:...`` in the track list; an "active" form factor alone
    is not one). Then the App Bundle of the Android row is a release of its own."""
    if not any(track.startswith("tv:") for track in play or {}):
        text = tr("Geht mit dem Release für Handy und Tablet mit; hier ist nichts extra "
                  "einzureichen.", "Part of the release for phones and tablets; nothing to "
                  "submit here.") if play else tr("Google wurde noch nicht gefragt.",
                  "Google has not been asked yet.")  # fmt: skip
        return Steps("Android TV", version, (Step("Google", "todo", text),))
    latest = job.latest or {}

    def way(*done: Step) -> Steps:
        return _steps("Android TV", version, ANDROID_TV, *done)

    number, built = str(latest.get("build", "")), str(latest.get("version", ""))
    google = Step("Google", "todo", _older_release(play, number, TV_PRODUCTION))
    if not latest or job.busy or job.state in ("built", "failed") or built != version:
        first = tr("Erst muss der Android-Build im internen Test sein.",
                   "The Android build has to be in internal testing first.")  # fmt: skip
        return way(Step("Interner Test", "todo", first), Step("Eingereicht", "todo"), google)
    tested = Step("Interner Test", "done", f"Build {number} (Version {built})")
    release = _production(play, number, TV_PRODUCTION)
    if release is not None:  # also when submitted by hand in the Play Console
        kind, text = {
            "draft": ("current", tr(
                f"Build {number} ({built}) liegt als Entwurf in der Produktion für Android TV: "
                "in der Play Console einführen.",
                f"Build {number} ({built}) is a draft in production for Android TV: roll it out "
                "in the Play Console.")),
            "halted": ("fail", tr(
                f"Build {number} ({built}): die Einführung ist angehalten (Play Console).",
                f"Build {number} ({built}): the rollout is halted (Play Console).")),
        }.get(str(release.get("status")), ("store", tr(
            f"Build {number} ({built}) ist in der Produktion für Android TV: bei Google in "
            "Prüfung oder schon live.",
            f"Build {number} ({built}) is in production for Android TV: in review at Google or "
            "already live.")))  # fmt: skip
        return way(tested, Step("Eingereicht", "done"), Step("Google", kind, text))
    if review and str(review.get("at", "")) > str(latest.get("built_at", "")):
        steps: list[dict[str, Any]] = review.get("steps") or []
        state, text, sent_at = _state(steps), _text(steps), str(review.get("at", ""))
        if state == "ok":
            return way(tested, Step("Eingereicht", "done", text, sent_at), google)
        failed = state == "fail"
        return way(tested, Step("Eingereicht", "fail" if failed else "current",
                   (_submit_failed() if failed else "") + text, sent_at,
                   action="review-play-tv", label=_submit_again()), google)  # fmt: skip
    ready = tr(f"Build {number} (Version {built}) ist für Android TV noch nicht eingereicht.",
               f"Build {number} (version {built}) is not yet submitted for TV.")  # fmt: skip
    return way(tested, Step("Eingereicht", "current", ready, action="review-play-tv",
               label=tr("TV einreichen", "Submit TV")), google)  # fmt: skip


def _older_release(play: dict[str, Any] | None, code: str, track: str = PRODUCTION) -> str:
    """A note on what Google has in production now, when it is another build."""
    releases: list[dict[str, Any]] = (play or {}).get(track) or []
    other = next((r for r in releases if code not in (r.get("codes") or [])), None)
    if other is None:
        return ""
    found: list[Any] = other.get("codes") or []
    codes = ", ".join(str(c) for c in found)
    return tr(
        f"zuletzt: Build {codes} in der Produktion ({other.get('status', '')})",
        f"last: build {codes} in production ({other.get('status', '')})",
    )


def android_row(
    version: str,
    has_key: bool,
    job: AndroidJob,
    review: dict[str, Any] | None,
    aab: str,
    play: dict[str, Any] | None = None,
    further: bool = False,
    public: str | None = None,
    main: str | None = None,
) -> Row:
    return android_steps(version, has_key, job, review, aab, play, further, public, main).row


IOS = ("Gebaut", "Übertragen", "Bei Apple", "Eingereicht", "Apple")
APPLE_SHORT = {"REJECTED": "abgelehnt", "METADATA_REJECTED": "abgelehnt (Texte)",
               "INVALID_BINARY": "ungültiger Build", "DEVELOPER_REJECTED": "zurückgezogen",
               "READY_FOR_SALE": "im App Store", "READY_FOR_DISTRIBUTION": "im App Store",
               "PREPARE_FOR_SUBMISSION": "in Vorbereitung"}  # fmt: skip
APPLE_SHORT_EN = {"REJECTED": "rejected", "METADATA_REJECTED": "rejected (texts)",
                  "INVALID_BINARY": "invalid build", "DEVELOPER_REJECTED": "withdrawn",
                  "READY_FOR_SALE": "in the App Store",
                  "READY_FOR_DISTRIBUTION": "in the App Store",
                  "PREPARE_FOR_SUBMISSION": "being prepared"}  # fmt: skip


def _apple_note(apple: list[dict[str, str]] | None, version: str) -> str:
    """What Apple last said about another version (a note, never the current step)."""
    other = next((v for v in apple or [] if v.get("version") != version), None)
    if other is None:
        return ""
    state = other.get("state", "")
    short = APPLE_SHORT_EN if english() else APPLE_SHORT
    return f"{_last()} {other.get('version', '')} {short.get(state, state.lower())}"


def ios_steps(
    codemagic: bool,
    build: dict[str, Any] | None,
    pushed: dict[str, Any] | None,
    review: dict[str, Any] | None,
    apple: list[dict[str, str]] | None = None,
    version: str = "",
) -> Steps:
    def way(*done: Step) -> Steps:
        return _steps("iOS", version, IOS, *done)

    if not codemagic:
        return way(Step("Gebaut", "current", _not_set_up(), action="setup",
                        label=tr("Einrichten", "Set up")))  # fmt: skip
    # Where Apple has the current version (also when submitted in App Store Connect).
    there = next((v for v in apple or [] if v.get("version") == version), None)
    state = (there or {}).get("state", "")
    note = _apple_note(apple, version)
    link = build_url(build) if build else None
    status = str((build or {}).get("status") or "")
    built_at = str((build or {}).get("at", ""))
    steps: list[dict[str, Any]] = (pushed or {}).get("steps") or []
    pushed_at = str((pushed or {}).get("at", ""))
    chosen = next((s for s in steps if s.get("title") == "Build"), None)
    fresh = bool(pushed) and pushed_at >= built_at and chosen is not None  # this build pushed
    number = _build_number(str((chosen or {}).get("text", ""))) if fresh else ""
    made = Step("Gebaut", "done",
                f"Build {number}" if number else tr("bei Codemagic", "at Codemagic"), built_at,
                link, "Codemagic ↗")  # fmt: skip
    if state in APPLE_REVIEW:
        apple_state = "done" if state in ("READY_FOR_SALE", "READY_FOR_DISTRIBUTION") else "store"
        return Steps("iOS", version, (
            made if build else Step("Gebaut", "done"), Step("Übertragen", "done"),
            Step("Bei Apple", "done"), Step("Eingereicht", "done"),
            Step("Apple", apple_state,
                 f"Version {version} {(APPLE_REVIEW_EN if english() else APPLE_REVIEW)[state]}."),
        ))  # fmt: skip
    rsteps: list[dict[str, Any]] = (review or {}).get("steps") or []
    sent_at = str((review or {}).get("at", ""))
    rejected = state in APPLE_REJECTED
    if build is None:
        if rejected:  # rejected, and no build started here: build anew
            return way(Step("Gebaut", "current", tr(f"Apple hat Version {version} abgelehnt; "
                            "für einen neuen Versuch neu bauen.", f"Apple rejected version "
                            f"{version}; build again for a new attempt."), action="build-ios",
                            label=_build_release()))  # fmt: skip
        return way(Step("Gebaut", "current", _no_build(), action="build-ios",
                        label=_build_release()))  # fmt: skip
    if status in CM_FAILED:
        failed = tr(
            f"Der letzte Build bei Codemagic: {status}.", f"The last build at Codemagic: {status}."
        )
        return way(Step("Gebaut", "fail", failed, built_at, link, _at_codemagic(),
                        "build-ios", _build_again()))  # fmt: skip
    if status not in CM_DONE:
        return way(Step("Gebaut", "wait", tr(f"Codemagic baut ({status or 'gestartet'}) …",
                        f"Codemagic is building ({status or 'started'}) …"),
                        built_at, link, _at_codemagic()))  # fmt: skip
    verdict = Step(
        "Apple",
        "todo",
        tr(f"zuletzt: {version} abgelehnt", f"last: {version} rejected") if rejected else note,
    )
    if pushed and pushed.get("running"):
        return way(made, Step("Übertragen", "wait", tr("Die Übertragung zum App Store läuft …",
                                                       "Sending to the App Store …")),
                   Step("Bei Apple", "todo"), Step("Eingereicht", "todo"), verdict)  # fmt: skip
    refused = pushed_at >= built_at and next(
        (s for s in steps if s.get("title") == appstore.OLD_BUILD or s.get("state") == "fail"), None
    )
    if refused and refused.get("title") == appstore.OLD_BUILD:
        return way(Step("Gebaut", "current", str(refused.get("text", "")), pushed_at,
                        action="build-ios", label=_build_release()),
                   Step("Übertragen", "todo"), Step("Bei Apple", "todo"),
                   Step("Eingereicht", "todo"), verdict)  # fmt: skip
    if refused and not fresh:  # else the button just came back, as if nothing had happened
        return way(made, Step("Übertragen", "fail", tr("Übertragen ging nicht: ", "Sending "
                   "failed: ") + str(refused.get("text", "")), pushed_at, action="appstore",
                   label=_send_appstore()), Step("Bei Apple", "todo"),
                   Step("Eingereicht", "todo"), verdict)  # fmt: skip
    if not fresh:
        return way(made, Step("Übertragen", "current", tr("Der Build ist fertig. Jetzt Texte, "
                   "Screenshots und Build zum App Store übertragen.", "The build is done. Now send "
                   "texts, screenshots and build to the App Store."), action="appstore",
                   label=_send_appstore()), Step("Bei Apple", "todo"),
                   Step("Eingereicht", "todo"), verdict)  # fmt: skip
    sent = Step(
        "Übertragen",
        "done",
        tr("Texte, Screenshots und Build", "Texts, screenshots and build"),
        pushed_at,
    )
    if (chosen or {}).get("state") != "ok":
        return way(made, sent, Step("Bei Apple", "current", tr("Apple verarbeitet den Build noch "
                   "(dauert meist 10–30 Minuten); danach noch einmal übertragen.",
                   "Apple is still processing the build (mostly 10–30 minutes); then send "
                   "again."), action="appstore", label=_send_appstore()),
                   Step("Eingereicht", "todo"), verdict)  # fmt: skip
    ready = Step("Bei Apple", "done", f"{(chosen or {}).get('text', '')} In TestFlight.".strip())
    if review and sent_at > pushed_at:  # submitted after this push
        if any(s.get("title") in appstore.TO_PUSH for s in rsteps):  # the new build next
            return way(made, Step("Übertragen", "current", _text(rsteps), sent_at,
                       action="appstore", label=_send_appstore()),
                       Step("Bei Apple", "todo"), Step("Eingereicht", "todo"), verdict)  # fmt: skip
        if _state(rsteps) == "fail":
            return way(made, sent, ready, Step("Eingereicht", "fail", _submit_failed() +
                       f"{_text(rsteps)}", sent_at, action="review-appstore",
                       label=_submit_again()), verdict)  # fmt: skip
        if _state(rsteps) == "warn":
            return way(made, sent, ready, Step("Eingereicht", "current", _text(rsteps), sent_at,
                       action="review-appstore", label=_submit_again()), verdict)  # fmt: skip
        if rejected:  # what was submitted here came back
            return way(made, sent, ready, Step("Eingereicht", "done", _text(rsteps), sent_at),
                       Step("Apple", "fail", tr(f"Apple hat Version {version} abgelehnt; die "
                            "Begründung steht in App Store Connect (App-Prüfung).",
                            f"Apple rejected version {version}; the reason is in App Store "
                            "Connect (App Review)."),
                            action="review-appstore", label=_submit_again()))  # fmt: skip
        return way(made, sent, ready, Step("Eingereicht", "done", _text(rsteps), sent_at),
                   Step("Apple", "todo", note))  # fmt: skip
    # This build went to Apple after the last submission: a rejection is only a note now.
    return way(made, sent, ready, Step("Eingereicht", "current",
               tr("Bereit für die Prüfung.", "Ready for review."),
               action="review-appstore",
               label=_submit_again() if rejected else _submit()),
               verdict)  # fmt: skip


TVOS = ("Check", "Gebaut", "Bei Apple", "Übertragen", "Eingereicht", "Apple")


def tvos_steps(
    key: str,
    codemagic: bool,
    check: dict[str, Any] | None,
    build: dict[str, Any] | None,
    apple: dict[str, str] | None = None,
    version: str = "",
    pushed: dict[str, Any] | None = None,
    review: dict[str, Any] | None = None,
    versions: list[dict[str, str]] | None = None,
) -> Steps:
    """Apple TV (Benjamin, 2026-12-25): a check in the simulator, only after a green one the
    release build, then texts, pictures and build to the App Store, and the submission.
    ``apple`` is Apple's newest build, ``versions`` its Apple TV versions."""

    def way(*done: Step) -> Steps:
        return _steps("Apple TV", version, TVOS, *done)

    def running(name: str, status: str, at: str, link: str | None) -> Step:
        text = tr(f"Codemagic baut ({status or 'gestartet'}) …",
                  f"Codemagic is building ({status or 'started'}) …")  # fmt: skip
        return Step(name, "wait", text, at, link, _at_codemagic())

    if not codemagic:
        return way(Step("Check", "current", _not_set_up(), action="setup",
                        label=tr("Einrichten", "Set up")))  # fmt: skip
    if check is None:
        return way(Step("Check", "current", tr("Baut die App und startet sie im Apple-TV-"
                        "Simulator; bei Apple landet dabei nichts.", "Builds the app and starts it "
                        "in the Apple TV simulator; nothing goes to Apple."),
                        action="check-tvos", label=tr("Check starten", "Start check")))  # fmt: skip
    status, at, link = str(check.get("status") or ""), str(check.get("at", "")), build_url(check)
    built = (f"/admin/apps/check/{key}/xcodebuild.txt", tr("Bauprotokoll", "Build log"))
    seen = (
        (f"/admin/apps/check/{key}/start.png", tr("Bild ansehen", "View picture")),
        (f"/admin/apps/check/{key}/log.txt", tr("Meldungen der App", "Messages of the app")),
    )
    if status in CM_FAILED:
        return way(Step("Check", "fail", tr(f"Der letzte Check: {status}.",
                        f"The last check: {status}."), at, link, _at_codemagic(), "check-tvos",
                        tr("Neu prüfen", "Check again"), (built, *seen)))  # fmt: skip
    if status not in CM_DONE:
        return way(running("Check", status, at, link))
    green = Step("Check", "done", tr("läuft im Simulator", "runs in the simulator"), at, link,
                 "Codemagic ↗", more=(*seen, built))  # fmt: skip
    if build is None or str(build.get("at", "")) < at:  # none yet, or from before this check
        return way(green, Step("Gebaut", "current", tr("Der Check ist grün.", "The check is "
                   "green."), action="build-tvos", label=_build_release()))  # fmt: skip
    status, at, link = str(build.get("status") or ""), str(build.get("at", "")), build_url(build)
    if status in CM_FAILED:
        return way(green, Step("Gebaut", "fail", tr(f"Der letzte Build bei Codemagic: {status}.",
                   f"The last build at Codemagic: {status}."), at, link, _at_codemagic(),
                   "build-tvos", _build_again()))  # fmt: skip
    if status not in CM_DONE:
        return way(green, running("Gebaut", status, at, link))
    made = Step("Gebaut", "done", tr("bei Codemagic", "at Codemagic"), at, link, "Codemagic ↗")
    start, there = _when(at), _when((apple or {}).get("at", ""))
    if apple is None or start is None or there is None or there < start:
        return way(green, made, Step("Bei Apple", "store", tr("Hochgeladen; Apple zeigt den Build "
                   "noch nicht.", "Uploaded; Apple does not show the build yet.")))  # fmt: skip
    number, state = apple.get("build", ""), apple.get("state", "")
    if state == "VALID":
        there_ = Step("Bei Apple", "done", f"Build {number} in TestFlight.")
        # main may have moved on; Apple has the version under the build's number.
        own = apple.get("version") or version
        return way(green, made, there_, *_tvos_store(own, at, pushed, review, versions))
    if state == "PROCESSING":
        return way(green, made, Step("Bei Apple", "store", tr(f"Apple verarbeitet Build {number}.",
                   f"Apple is processing build {number}.")))  # fmt: skip
    return way(green, made, Step("Bei Apple", "fail", tr(f"Apple nimmt Build {number} nicht an "
               f"({state}).", f"Apple does not accept build {number} ({state}).")))  # fmt: skip


def _tvos_store(
    version: str,
    built_at: str,
    pushed: dict[str, Any] | None,
    review: dict[str, Any] | None,
    versions: list[dict[str, str]] | None,
) -> tuple[Step, ...]:
    """Sent, submitted and Apple's verdict, once Apple has processed the build."""
    state = next((v["state"] for v in versions or [] if v.get("version") == version), "")
    if state in APPLE_REVIEW:  # also when submitted in App Store Connect
        out = state in ("READY_FOR_SALE", "READY_FOR_DISTRIBUTION")
        text = f"Version {version} {(APPLE_REVIEW_EN if english() else APPLE_REVIEW)[state]}."
        return (Step("Übertragen", "done"), Step("Eingereicht", "done"),
                Step("Apple", "done" if out else "store", text))  # fmt: skip
    steps: list[dict[str, Any]] = (pushed or {}).get("steps") or []
    pushed_at = str((pushed or {}).get("at", ""))

    def send(kind: str, text: str, at: str = "") -> tuple[Step, ...]:
        return (Step("Übertragen", kind, text, at, action="appstore-tvos",
                     label=_send_appstore()),)  # fmt: skip

    if pushed and pushed.get("running"):
        return (Step("Übertragen", "wait", tr("Die Übertragung zum App Store läuft …",
                                              "Sending to the App Store …")),)  # fmt: skip
    if not steps or pushed_at < built_at:
        return send(
            "current",
            tr(
                "Jetzt Texte, Bilder und Build zum App Store übertragen.",
                "Now send texts, pictures and build to the App Store.",
            ),
        )
    if _state(steps) != "ok":  # something is missing; Apple would refuse the review
        return send("fail" if _state(steps) == "fail" else "current", _text(steps), pushed_at)
    sent = Step("Übertragen", "done", tr("Texte, Bilder und Build", "Texts, pictures and build"),
                pushed_at)  # fmt: skip
    rsteps: list[dict[str, Any]] = (review or {}).get("steps") or []
    sent_at = str((review or {}).get("at", ""))
    rejected = state in APPLE_REJECTED
    if rsteps and sent_at > pushed_at:
        if _state(rsteps) != "ok":
            return (sent, Step("Eingereicht", "fail", _submit_failed() + _text(rsteps), sent_at,
                               action="review-tvos", label=_submit_again()))  # fmt: skip
        verdict = Step("Apple", "fail", tr(f"Apple hat Version {version} abgelehnt; die Begründung "
                       "steht in App Store Connect (App-Prüfung).", f"Apple rejected version "
                       f"{version}; the reason is in App Store Connect (App Review)."),
                       action="review-tvos", label=_submit_again())  # fmt: skip
        done = Step("Eingereicht", "done", _text(rsteps), sent_at)
        return (sent, done, verdict) if rejected else (sent, done)
    return (sent, Step("Eingereicht", "current", tr("Bereit für die Prüfung.", "Ready for review."),
                       action="review-tvos",
                       label=_submit_again() if rejected else _submit()))  # fmt: skip


def _newest(builds: list[dict[str, Any]], key: str, platform: str) -> dict[str, Any] | None:
    return next((b for b in builds if b.get("platform") == platform and b.get("app") == key), None)


async def tvos_ready(stores: Stores, app: OtherApp) -> bool:
    """Whether the newest Apple TV check was green: only then a release build."""
    check = _newest(await stores.recent_builds(limit=BUILDS), app.key, "tvos-check")
    return check is not None and check.get("status") in CM_DONE


def _build_number(text: str) -> str:
    """ "Build 57 gewählt." → "57"."""
    found = re.search(r"Build (\S+?)[ .]", text)
    return found[1] if found else ""


def ios_row(
    codemagic: bool,
    build: dict[str, Any] | None,
    pushed: dict[str, Any] | None,
    review: dict[str, Any] | None,
    apple: list[dict[str, str]] | None = None,
    version: str = "",
) -> Row:
    return ios_steps(codemagic, build, pushed, review, apple, version).row


def _test_only(stores: Stores, app: OtherApp, card: Card) -> Card:
    """The card of an app with only a test APK: its build and main's commits since."""
    card.stores, card.android = False, None
    card.test = stores.test_job(app)
    latest = card.test.latest or {}
    card.version = str(latest.get("version") or card.version)
    live = live_of(stores, app.key)
    card.live_at = str(live.get("at", ""))
    commits = cast(list[dict[str, str]] | None, live.get("commits"))
    card.pending = {
        "test": pending(commits, str(latest.get("commit", "")), str(latest.get("built_at", "")))
    }
    return card


def _ios_way(
    stores: Stores,
    app: OtherApp | None,
    key: str,
    version: str,
    builds: list[dict[str, Any]],
    live: dict[str, Any],
) -> Steps:
    codemagic = (
        stores.other_app_id(app) if app else (stores.vault.meta("codemagic") or {}).get("app_id")
    )
    build = next(
        (b for b in builds
         if b.get("platform") == "ios" and str(b.get("app") or "allskyhub") == key),
        None,
    )  # fmt: skip
    since = appstore.automatic_since(stores, app)
    if build and since and str(build.get("at", "")) < since:
        build = None  # a build of the version before: the new one is still to build
    return ios_steps(
        bool(codemagic),
        build,
        appstore.state(stores, app),
        stores.vault.read_json(review_file(key, "appstore")),
        live.get("apple"),
        version,
    )


async def cards(stores: Stores, only: str | None = None) -> list[Card]:
    """Every app's card, or only the one with the key ``only`` (a card polling itself)."""
    builds = await stores.recent_builds(limit=BUILDS)
    out: list[Card] = []
    for app in (None, *OTHER_APPS.values()):
        key = app.key if app else "allskyhub"
        if only is not None and key != only:
            continue
        version = version_of(stores, app)
        job = stores.android_job(app)
        card = Card(key, app.title if app else "allskyhub",
                    app.package if app else "org.allskyhub.app", version, android=job)  # fmt: skip
        # allskyhub's own come from sample data (app/test/store): the owner's screens
        # need an account a simulator run would not have.
        card.screenshots = bool(app and app.screenshots)
        if app and app.review_vars:
            saved = stores.vault.meta(app.review) or {}
            card.review_login = str(saved.get("login", ""))
            card.review_at = str(saved.get("at", ""))
        if app is not None and not app.stores:
            out.append(_test_only(stores, app, card))
            continue
        latest_file = str((job.latest or {}).get("file", ""))
        live = live_of(stores, key)
        card.live_at = str(live.get("at", ""))
        commits = cast(list[dict[str, str]] | None, live.get("commits"))
        main = cast(str | None, live.get("main_version"))
        ios_version = version
        if app is not None and app.tv:
            # Its version is main's own, not the last listing fetch's.
            card.tv = True
            card.listing_waits = playlisting.waiting(stores, key) is not None
            built = str((job.latest or {}).get("version") or "")
            version = built if not main or _newer(built, main) else main
            version = card.version = version or app.version
            # Apple may have closed main's version; the automatic next one is only for iOS.
            ios_version = appstore.automatic(stores, app) or version
        card.pending = {
            "android": pending(commits, str((job.latest or {}).get("commit", "")),
                               str((job.latest or {}).get("built_at", ""))),
            "ios": pending(commits, "", _ios_at(stores, key, live)),
        }  # fmt: skip
        card.steps.append(
            android_steps(
                version,
                stores.vault.has(app.android_upload if app else "android_upload"),
                job,
                stores.vault.read_json(review_file(key, "play")),
                f"/admin/stores-android/{latest_file}" if latest_file else "",
                live.get("play"),
                further=app is not None,
                public=cast(str | None, live.get("play_public")),
                main=main,
            )
        )
        if app is not None and app.tv:
            card.steps.append(
                android_tv_steps(
                    version,
                    job,
                    stores.vault.read_json(review_file(key, "play-tv")),
                    live.get("play"),
                )
            )
        card.steps.append(_ios_way(stores, app, key, ios_version, builds, live))
        if app is not None and app.tvos_check:
            check = _newest(builds, key, "tvos-check")
            card.tvos = True
            card.tvos_ready = check is not None and check.get("status") in CM_DONE
            card.steps.append(
                tvos_steps(
                    key,
                    bool(stores.other_app_id(app)),
                    check,
                    _newest(builds, key, "tvos"),
                    cast(dict[str, str] | None, live.get("tvos")),
                    version,
                    appstore.state(stores, app, tvos=True),
                    stores.vault.read_json(review_file(key, "appstore-tvos")),
                    cast(list[dict[str, str]] | None, live.get("apple_tvos")),
                )
            )
        card.rows = [s.row for s in card.steps]
        listing = stores.listing_state(app)
        pushed = appstore.state(stores, app)
        found = stores.apk(key)
        card.apk = found[1] if found else None
        card.test = stores.test_job(app) if app and app.test_apk else None
        results = ((tr("Google-Play-Eintrag", "Google Play listing"), listing),
                   ("App Store", pushed),
                   ("App Store Apple TV", appstore.state(stores, app, tvos=True) if card.tvos
                    else None), ("APK", stores.apk_state(app)),
                   (tr("Öffentlicher TestFlight-Link", "Public TestFlight link"),
                    stores.vault.read_json(review_file(key, "testflight"))))  # fmt: skip
        for name, result in results:
            if result:
                card.results.append((name, result))
        out.append(card)
    return out
