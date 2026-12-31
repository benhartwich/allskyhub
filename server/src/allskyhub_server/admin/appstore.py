"""The App Store listing (Benjamin, 2026-10-25), like the Play listing in stores.py.

Name, subtitle, keywords and promotional text (app/store/appstore), the description of
the Play listing (app/store/play), the iPhone screenshots and the newest processed build
go to the iOS version in preparation, through the App Store Connect API with the hub's
key. The build also goes to an external TestFlight group with a public link. Apple's API
does not take the privacy answers or the price, and the review contact with the test
account stays as entered there; those stay for App Store Connect itself. The notes for
App Review come from store/appstore/review_notes.txt.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import httpx

from allskyhub_server.admin.deploy import github_headers
from allskyhub_server.admin.stores import (
    ASC,
    CONTACT_EMAIL,
    IOS_PROJECT,
    LISTING,
    PACKAGE,
    UPLOAD_TIMEOUT,
    WHATS_NEW,
    OtherApp,
    Report,
    StoreError,
    Stores,
    _dict,  # pyright: ignore[reportPrivateUsage]
    _list,  # pyright: ignore[reportPrivateUsage]
    _message,  # pyright: ignore[reportPrivateUsage]
    _now,  # pyright: ignore[reportPrivateUsage]
    github_token,
    image_size,
    whats_new,
)

log = logging.getLogger(__name__)

APPSTORE = LISTING.parent / "appstore"
LOCALES = ("de-DE", "en-US")  # the first is the primary language chosen when creating the app


def app_version(pubspec: Path = LISTING.parents[1] / "pubspec.yaml", default: str = "1.0.0") -> str:
    """The app's version (``version: 1.1.0+1`` in app/pubspec.yaml, or ``expo.version``
    in an Expo app's app.json), for the App Store version: Apple ties it to the build's
    CFBundleShortVersionString, and each update needs a new one."""
    try:
        return version_in(pubspec.name, pubspec.read_text()) or default
    except OSError:
        return default


def version_in(name: str, text: str) -> str | None:
    """The version in a pubspec.yaml's, an Expo app.json's or a pyproject.toml's text
    (``name`` tells which)."""
    try:
        if name.endswith(".json"):
            found = str(_dict(_dict(json.loads(text)).get("expo")).get("version"))
            return found if re.fullmatch(r"\d+(\.\d+){0,2}", found) else None
    except ValueError:
        return None
    if name.endswith(".toml"):
        line = re.search(r'(?m)^version = "(\d+(?:\.\d+){0,2})"$', text)
        return line.group(1) if line else None
    for line in text.splitlines():
        if line.startswith("version:"):
            found = line.split(":", 1)[1].strip().split("+", 1)[0]
            if re.fullmatch(r"\d+(\.\d+){0,2}", found):
                return found
    return None


# What the stores and GitHub last said about an app (apps.refresh_live).
LIVE_FILE = "live-{key}.json"


def listing_version(stores: Stores, app: OtherApp) -> str:
    """A further app's version, from its repository as the last listing fetch left it
    (listings/<key>/), else its fixed fallback. A TV app's is main's,
    as last asked (apps.refresh_live)."""
    if app.tv:
        main = (stores.vault.read_json(LIVE_FILE.format(key=app.key)) or {}).get("main_version")
        return main if isinstance(main, str) else app.version
    return app_version(stores.vault.root / "listings" / app.key / app.version_name, app.version)


VERSION = app_version()


# Benjamin, 2026-11-30: a maintenance update needs no hand-raised version. When Apple has
# closed main's version (CLOSED), "iOS-Release bauen" builds the next patch version
# (0.1.1 -> 0.1.2) without touching the repository: Codemagic gets it as APP_VERSION
# (codemagic.yaml: --build-name), and the listing push and the review use it. Kept per
# app with the main version it was made for; a raised main version replaces it.
AUTO_VERSION = "version-{key}.json"
# Apple wants "what's new" for each update; an automatic one says this.
WHATS_NEW_DEFAULT = {
    "de-DE": "Fehlerbehebungen und kleinere Verbesserungen.",
    "en-US": "Bug fixes and small improvements.",
}


def _parts(version: str) -> tuple[int, int, int]:
    numbers = [int(n) for n in version.split(".")[:3] if n.isdigit()]
    numbers += [0] * (3 - len(numbers))
    return numbers[0], numbers[1], numbers[2]


def next_patch(version: str) -> str:
    major, minor, patch = _parts(version)
    return f"{major}.{minor}.{patch + 1}"


def automatic_version(stores: Stores, app: OtherApp | None, main: str) -> str | None:
    """The version the hub chose (``choose_version``), while ``main`` has not moved past
    the main version it was chosen for. Not equality: allskyhub's own ``main`` is the
    deployed hub's pubspec, which may lag GitHub's main (allsky's review of #550)."""
    saved = stores.vault.read_json(AUTO_VERSION.format(key=app.key if app else "allskyhub"))
    if not saved:
        return None
    found, base = saved.get("version"), saved.get("base")
    if not isinstance(found, str) or not re.fullmatch(r"\d+\.\d+\.\d+", found):
        return None
    if not isinstance(base, str) or _parts(base) < _parts(main):
        return None
    return found if _parts(found) > _parts(main) else None


def automatic(stores: Stores, app: OtherApp | None) -> str | None:
    """The automatic version still in force (``choose_version``), for the Android build
    too: both stores show the same version (Benjamin, 2026-12-02)."""
    main = VERSION if app is None else listing_version(stores, app)
    return automatic_version(stores, app, main)


def store_version(stores: Stores, app: OtherApp | None) -> str:
    """The version the stores get: the repository's (app/pubspec.yaml here, a further
    app's as the last listing fetch left it), or the automatic one chosen for it."""
    main = VERSION if app is None else listing_version(stores, app)
    return automatic_version(stores, app, main) or main


def pick_version(main: str, found: list[dict[str, str]]) -> str | None:
    """The version to build when Apple has closed ``main``, else None. One still open at
    Apple above main (an automatic one not yet out) is used again; otherwise the patch
    after the highest closed one."""
    above = [v for v in found if re.fullmatch(r"\d+(\.\d+){0,2}", v["version"])
             and _parts(v["version"]) >= _parts(main)]  # fmt: skip
    closed = [v["version"] for v in above if v["state"] in CLOSED]
    if not closed:
        return None
    waiting = [v["version"] for v in above
               if v["state"] not in CLOSED and _parts(v["version"]) > _parts(main)]  # fmt: skip
    if waiting:
        return max(waiting, key=_parts)
    return next_patch(max(closed, key=_parts))


# 1290 x 2796 (app/test/store, STORE_DEVICE=iphone): Apple's 6.7" and 6.9" iPhone set.
DISPLAY_TYPE = "APP_IPHONE_67"
# 2064 x 2752 or 2048 x 2732 (screenshots/<locale>/ipad/): Apple's 13" iPad set, from which
# it makes every smaller iPad size. Required once a build runs on iPad (bortle 0.7.2,
# 2026-11-29: "A screenshot for ... IPAD_13_PROFILE is required").
IPAD_DISPLAY_TYPE = "APP_IPAD_PRO_3GEN_129"
# Apple TV (screenshots/<locale>/tv/), and the sizes Apple takes for it.
TV_DISPLAY_TYPE = "APP_APPLE_TV"
TV_SIZES = frozenset({(1920, 1080), (3840, 2160)})
TV_SHOTS_MAX = 10
TV_NOTES = "review_notes_tv.txt"
SUPPORT_URL = "https://allskyhub.org"
PRIVACY_URL = "https://allskyhub.org/datenschutz"
# Versions whose metadata can still be changed.
EDITABLE = frozenset(
    {"PREPARE_FOR_SUBMISSION", "DEVELOPER_REJECTED", "REJECTED", "METADATA_REJECTED"}
)
# A withdrawn review, and a version still under its old number: step titles that lead to
# the listing push, never to submitting; and how long Apple gets to hand the version back.
WITHDRAWN = "Zurückgezogen"
OUTDATED = "Versionsnummer"
TO_PUSH = frozenset({WITHDRAWN, OUTDATED})
# Step title of a push that found only a build of another version: build first, then push.
OLD_BUILD = "Build fehlt"
WITHDRAW_TRIES = 10
WITHDRAW_PAUSE = 3.0
# Versions Apple has finished with; after them a new version can be made.
RELEASED = frozenset(
    {
        "READY_FOR_SALE", "READY_FOR_DISTRIBUTION", "REMOVED_FROM_SALE",
        "DEVELOPER_REMOVED_FROM_SALE", "REPLACED_WITH_NEW_VERSION",
    }
)  # fmt: skip
PRIMARY_CATEGORY = "WEATHER"
SECONDARY_CATEGORY = "EDUCATION"  # astronomy
_NONE = (
    "alcoholTobaccoOrDrugUseOrReferences", "contests", "gamblingSimulated",
    "gunsOrOtherWeapons", "horrorOrFearThemes", "matureOrSuggestiveThemes",
    "medicalOrTreatmentInformation", "profanityOrCrudeHumor",
    "sexualContentGraphicAndNudity", "sexualContentOrNudity", "violenceCartoonOrFantasy",
    "violenceRealistic", "violenceRealisticProlongedGraphicOrSadistic",
)  # fmt: skip
_NO = (
    "gambling", "unrestrictedWebAccess", "lootBox", "messagingAndChat", "parentalControls",
    "ageAssurance", "userGeneratedContent", "advertising", "healthOrWellnessTopics",
)  # fmt: skip
AGE_RATING: dict[str, Any] = {**dict.fromkeys(_NONE, "NONE"), **dict.fromkeys(_NO, False)}
TITLE = "App Store"
# Contact and test account, named alike in the App Review and the beta review details.
REVIEW_FIELDS = (
    "contactFirstName", "contactLastName", "contactPhone", "contactEmail",
    "demoAccountName", "demoAccountPassword", "demoAccountRequired", "notes",
)  # fmt: skip
# The external TestFlight group with the public link (Benjamin, 2026-10-26).
BETA_GROUP = "Öffentlich"
WHAT_TO_TEST = {
    "de-DE": "Anmelden, eigene oder freigegebene Kameras ansehen, Bilder, Ereignisse und "
    "die Vorhersage für heute Nacht. Rückmeldungen gern über TestFlight.",
    "en-US": "Sign in, look at your own or shared cameras, pictures, events and tonight's "
    "forecast. Feedback is welcome through TestFlight.",
}
STATE_FILE = "appstore.json"
# App Review's notes, one text for all languages (Apple's reviewers read English).
REVIEW_NOTES = "review_notes.txt"
NOTES_MAX = 4000
# Submissions the hub can (re)submit: still open, or handed back with Apple's questions.
OPEN_SUBMISSIONS = "READY_FOR_REVIEW,UNRESOLVED_ISSUES"


@dataclass(frozen=True)
class Profile:
    """What differs between the apps on the same accounts (stores.OTHER_APPS)."""

    key: str
    package: str
    support_url: str
    privacy_url: str
    contact_email: str
    categories: tuple[str, str]
    version: str
    what_to_test: dict[str, str]
    # Age-rating answers that differ from "none"/"no" (stores.OtherApp.age_rating).
    age_rating: dict[str, Any] = field(default_factory=dict[str, Any])
    no_account: bool = False  # stores.OtherApp.no_account
    platform: str = "IOS"  # or "TV_OS" (tv_profile)

    @property
    def state_file(self) -> str:
        return STATE_FILE if self.key == "allskyhub" else f"appstore-{self.key}.json"

    @property
    def job(self) -> str:
        return TITLE if self.key == "allskyhub" else f"{TITLE} {self.key}"


ALLSKYHUB = Profile(
    key="allskyhub",
    package=PACKAGE,
    support_url=SUPPORT_URL,
    privacy_url=PRIVACY_URL,
    contact_email=CONTACT_EMAIL,
    categories=(PRIMARY_CATEGORY, SECONDARY_CATEGORY),
    version=VERSION,
    what_to_test=WHAT_TO_TEST,
)


def profile(app: OtherApp | None) -> Profile:
    if app is None:
        return ALLSKYHUB
    return Profile(
        key=app.key,
        package=app.package,
        support_url=app.website,
        privacy_url=app.privacy_url,
        contact_email=app.contact_email,
        categories=app.categories,
        version=app.version,
        what_to_test=app.what_to_test,
        age_rating=app.age_rating,
        no_account=app.no_account,
    )


def tv_profile(app: OtherApp) -> Profile:
    """The same app at Apple, its Apple TV version; the key only keeps its results apart."""
    return replace(profile(app), key=f"{app.key}-tvos", platform="TV_OS")


Auth = Callable[[], dict[str, str]]


class _Api:
    """App Store Connect calls; a fresh token for each (the token lives 20 minutes)."""

    def __init__(self, client: httpx.AsyncClient, auth: Auth) -> None:
        self.client = client
        self.auth = auth

    async def call(
        self,
        method: str,
        path: str,
        what: str,
        *,
        body: Any = None,
        params: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        r = await self.client.request(
            method, f"{ASC}{path}", json=body, params=params, headers=self.auth()
        )
        if r.status_code >= 300:
            raise StoreError(f"{what}: {_message(r)}")
        return _dict(r.json()) if r.content else {}

    async def items(self, path: str, what: str, **params: str) -> list[dict[str, Any]]:
        return _list((await self.call("GET", path, what, params=params or None)).get("data"))

    async def upsert(
        self,
        existing: str | None,
        kind: str,
        attributes: dict[str, Any],
        create: dict[str, Any],
        what: str,
    ) -> str:
        """PATCH the object ``existing`` or POST a new one with ``create`` (locale and
        relationships); returns its id."""
        if existing is not None:
            body = {"data": {"type": kind, "id": existing, "attributes": attributes}}
            await self.call("PATCH", f"/{kind}/{existing}", what, body=body)
            return existing
        body = {
            "data": {
                "type": kind,
                "attributes": {**attributes, **create.get("attributes", {})},
                "relationships": create["relationships"],
            }
        }
        return str(_dict((await self.call("POST", f"/{kind}", what, body=body)).get("data"))["id"])


def _rel(kind: str, id_: str) -> dict[str, Any]:
    return {"data": {"type": kind, "id": id_}}


def _state(item: dict[str, Any]) -> str:
    attrs = _dict(item.get("attributes"))
    return str(
        attrs.get("appVersionState") or attrs.get("state") or attrs.get("appStoreState") or ""
    )


def texts(locale: str, root: Path = APPSTORE, play: Path = LISTING) -> dict[str, str]:
    def read(folder: Path, name: str) -> str:
        return (folder / name).read_text().strip()

    own = root / locale
    return {
        "name": read(own, "name.txt"),
        "subtitle": read(own, "subtitle.txt"),
        "keywords": read(own, "keywords.txt"),
        "promotionalText": read(own, "promotional_text.txt"),
        # Its own where the Play text does not fit (Planetarino: a TV there, an iPhone here).
        "description": read(own, "description.txt")
        if (own / "description.txt").is_file()
        else read(play / locale, "full_description.txt"),
    }


def screenshots(
    locale: str, root: Path = APPSTORE, made: Path | None = None, device: str = ""
) -> list[Path]:
    """Those the app made at Codemagic (``Stores.take_screenshots``), else the repository's;
    with ``device="ipad"`` the iPad ones in the ``ipad/`` folder below."""
    for folder in ((made / locale,) if made else ()) + (root / "screenshots" / locale,):
        folder = folder / device if device else folder
        if not folder.is_dir():
            continue
        # Apple takes both (Planetarino's are JPEG: as PNG about 40 MB in its repository).
        if found := sorted(p for p in folder.iterdir() if p.suffix in (".png", ".jpg")):
            return found
    return []


def on_ipad(folder: Path) -> bool:
    """Whether the app is built for iPad too: TARGETED_DEVICE_FAMILY with 2 in its Xcode
    project (``project.pbxproj`` as ``extract_listing`` keeps it, or Flutter's place
    below ``folder``), or an Expo app's ``ios.supportsTablet``."""
    for project in (folder / IOS_PROJECT.name, folder / IOS_PROJECT):
        try:
            text = project.read_text()
        except OSError:
            continue
        families = re.findall(r'TARGETED_DEVICE_FAMILY\s*=\s*"?([0-9,]+)"?\s*;', text)
        return any("2" in f.split(",") for f in families)
    try:
        expo = _dict(_dict(json.loads((folder / "app.json").read_text())).get("expo"))
    except (OSError, ValueError):
        return False
    return _dict(expo.get("ios")).get("supportsTablet") is True


async def push(
    client: httpx.AsyncClient,
    auth: Auth,
    report: Report,
    root: Path = APPSTORE,
    play: Path = LISTING,
    p: Profile = ALLSKYHUB,
    made: Path | None = None,
    ipad: bool = False,
    automatic: bool = False,
) -> None:
    api = _Api(client, auth)
    apps = await api.items("/apps", "App", **{"filter[bundleId]": p.package})
    if not apps:
        raise StoreError(
            f"Die App fehlt in App Store Connect: Apps → + → Neue App, Bundle-ID {p.package}."
        )
    app_id = str(apps[0]["id"])

    # The version first: Apple makes the editable app info (name, subtitle) only with a
    # new version; while the only one is the live app's, it refuses changes with 409.
    versions = await api.items(
        f"/apps/{app_id}/appStoreVersions", "Versionen", **{"filter[platform]": "IOS"}
    )
    version = next((v for v in versions if _state(v) in EDITABLE), None)
    # A version Apple is reviewing (or that waits for release) stays as it is; a new one
    # can only be made once the last one is out (Apple answers 409 otherwise).
    busy = next((v for v in versions if _state(v) not in EDITABLE | RELEASED), None)
    if version is None and busy is None:
        body = {
            "data": {
                "type": "appStoreVersions",
                "attributes": {"platform": "IOS", "versionString": p.version},
                "relationships": {"app": _rel("apps", app_id)},
            }
        }
        version = _dict(
            (await api.call("POST", "/appStoreVersions", "Version", body=body)).get("data")
        )

    # Name, subtitle and privacy policy belong to the app info, not to a version.
    infos = await api.items(f"/apps/{app_id}/appInfos", "App-Infos")
    if not infos:
        raise StoreError("App-Infos: Apple liefert keine.")
    # Only an app info in preparation takes changes: the live app's and one in review
    # (WAITING_FOR_REVIEW, IN_REVIEW) answer 409 (allsky review of #481).
    info = next((i for i in infos if _state(i) in EDITABLE), None)
    if info is None:
        report.add(
            "Name und Untertitel",
            "warn",
            "Unverändert: Apple lässt sie nur bei einer Version in Vorbereitung ändern.",
        )
    else:
        known = {
            str(_dict(x.get("attributes")).get("locale")): str(x["id"])
            for x in await api.items(f"/appInfos/{info['id']}/appInfoLocalizations", "Sprachen")
        }
        for locale in LOCALES:
            t = texts(locale, root, play)
            await api.upsert(
                known.get(locale),
                "appInfoLocalizations",
                {"name": t["name"], "subtitle": t["subtitle"], "privacyPolicyUrl": p.privacy_url},
                {
                    "attributes": {"locale": locale},
                    "relationships": {"appInfo": _rel("appInfos", str(info["id"]))},
                },
                f"Name {locale}",
            )
        report.add("Name und Untertitel", "ok", ", ".join(LOCALES))
        await _soft(report, "Kategorie", _category(api, str(info["id"]), p))
        await _soft(report, "Altersfreigabe", _age_rating(api, str(info["id"]), p.age_rating))

    if version is None and busy is not None:
        report.add(
            "Version",
            "warn",
            f"Version {_dict(busy.get('attributes')).get('versionString', '')} ist bei Apple "
            f"({_state(busy)}); Texte, Screenshots und Build bleiben dort unverändert.",
        )
    if version is not None:
        await _soft(report, "Versionsnummer", _version_string(api, version, p.version))
        # Apple wants "what's new" for every update and refuses it on an app's first one.
        update = any(_state(v) in RELEASED for v in versions)
        await _version_texts(api, report, version, root, play, p, made, update, ipad, automatic)
        # The contact first: Apple makes a version's review details only with one, never
        # with the notes alone (409 on contactFirstName, 2026-12-25).
        if p.no_account:
            await _soft(report, "Prüfkontakt", _review_contact(api, app_id, str(version["id"])))
        await _soft(report, "Prüfnotizen", _review_notes(api, str(version["id"]), root))

    build = await _newest_build(api, app_id)
    if build is not None and version is not None:
        # Apple takes a build only into the version of its number and otherwise answers
        # 409 "could not be added" (Planetarino 0.9.1 with a build of 0.9.0, 2026-12-31).
        made_for = await _build_version(api, str(build["id"]))
        if made_for and made_for != p.version:
            if await _processing(api, app_id, p.version):
                build = None
            else:
                old = _dict(build.get("attributes")).get("version")
                report.add(
                    OLD_BUILD,
                    "warn",
                    f"Der neueste Build bei Apple ({old}) ist Version {made_for}, nicht "
                    f"{p.version}. Erst den iOS-Release bauen, dann noch einmal übertragen.",
                )
                return
    if build is not None:
        number = _dict(build.get("attributes")).get("version")
        if version is not None:
            await api.call(
                "PATCH",
                f"/appStoreVersions/{version['id']}/relationships/build",
                "Build",
                body=_rel("builds", str(build["id"])),
            )
            report.add("Build", "ok", f"Build {number} gewählt.")
        else:
            report.add("Build", "ok", f"Build {number} nur für TestFlight.")
        await _soft(report, "TestFlight-Link", _public_group(api, app_id, str(build["id"])))
        reviewed = version or busy
        await _soft(
            report,
            "TestFlight-Prüfung",
            _beta_review(
                api,
                app_id,
                str(build["id"]),
                {locale: texts(locale, root, play)["description"] for locale in LOCALES},
                str(reviewed["id"]) if reviewed is not None else None,
                p,
            ),
        )
    else:
        report.add(
            "Build",
            "warn",
            "Noch kein fertig verarbeiteter Build in TestFlight; "
            "nach dem iOS-Release noch einmal übertragen.",
        )
    report.add(
        "Noch in App Store Connect",
        "warn",
        "App-Datenschutz, Preis und Länder; dann hier „zur Prüfung einreichen“."
        if p.no_account
        else "App-Datenschutz, Preis und Länder, Kontakt und Testkonto für die Prüfung, die "
        "Bildschirmaufnahme als Anhang unter App-Review-Informationen; dann hier „zur "
        "Prüfung einreichen“.",
    )


async def _newest_build(api: _Api, app_id: str, platform: str = "IOS") -> dict[str, Any] | None:
    """The platform's newest build Apple has processed, its export compliance answered.
    Planetarino's Apple TV builds are under the same app at Apple as the iOS ones."""
    builds = await api.items(
        "/builds",
        "Builds",
        **{
            "filter[app]": app_id,
            "filter[preReleaseVersion.platform]": platform,
            "filter[processingState]": "VALID",
            "filter[expired]": "false",
            "sort": "-uploadedDate",
            "limit": "1",
        },
    )
    if not builds:
        return None
    build = builds[0]
    if _dict(build.get("attributes")).get("usesNonExemptEncryption") is None:
        body = {
            "data": {
                "type": "builds",
                "id": build["id"],
                "attributes": {"usesNonExemptEncryption": False},
            }
        }
        await api.call("PATCH", f"/builds/{build['id']}", "Verschlüsselung", body=body)
    return build


async def _version_string(api: _Api, version: dict[str, Any], wanted: str) -> str:
    """The version in preparation renamed to the app's (pubspec), e.g. "1.0" → "0.3.0"."""
    attrs = _dict(version.get("attributes"))
    now = str(attrs.get("versionString", ""))
    if now == wanted:
        return wanted
    body = {
        "data": {
            "type": "appStoreVersions",
            "id": version["id"],
            "attributes": {"versionString": wanted},
        }
    }
    await api.call("PATCH", f"/appStoreVersions/{version['id']}", "Versionsnummer", body=body)
    attrs["versionString"] = wanted
    return f"{now} → {wanted}"


async def _version_texts(
    api: _Api,
    report: Report,
    version: dict[str, Any],
    root: Path,
    play: Path,
    p: Profile = ALLSKYHUB,
    made: Path | None = None,
    update: bool = False,
    ipad: bool = False,
    automatic: bool = False,
) -> None:
    """Texts and screenshots of the version in preparation, in both languages; for an
    update also what's new: ``whats_new/<locale>.txt`` next to the store folders
    (app/store/whats_new here, store/whats_new in a further app's repository; for every
    app since 2026-11-28)."""
    version_id = str(version["id"])
    number = _dict(version.get("attributes")).get("versionString", p.version)
    folder = WHATS_NEW if p.key == "allskyhub" else play.parent / "whats_new"
    news = whats_new(folder) if update else {}
    if update and automatic:
        # The repository's text belongs to the version before; this one is maintenance.
        news = dict(WHATS_NEW_DEFAULT)
        report.add(
            "Neu in dieser Version",
            "ok",
            f"Automatische Version {p.version}: „{WHATS_NEW_DEFAULT['de-DE']}“",
        )
    if update and any(locale not in news for locale in LOCALES):
        where = "app/store/whats_new" if p.key == "allskyhub" else "store/whats_new"
        report.add(
            "Neu in dieser Version",
            "warn",
            "Apple verlangt den Text für ein Update; bitte in App Store Connect eintragen "
            f"oder im Repository unter {where}/de-DE.txt und en-US.txt ablegen.",
        )

    # Apple refuses the review without the 13" iPad set once a build runs on iPad; said
    # here, before submitting (allsky's review of #543, 2026-11-29).
    if ipad and (bare := [x for x in LOCALES if not screenshots(x, root, made, "ipad")]):
        where = "app/store" if p.key == "allskyhub" else "store"
        report.add(
            "iPad-Screenshots",
            "warn",
            "Die App läuft auch auf dem iPad; Apple verlangt dafür Screenshots in 13″ "
            f"(2064 x 2752 hochkant) unter {where}/appstore/screenshots/<Sprache>/ipad/. "
            f"Es fehlen: {', '.join(bare)}.",
        )

    known = {
        str(_dict(x.get("attributes")).get("locale")): str(x["id"])
        for x in await api.items(
            f"/appStoreVersions/{version_id}/appStoreVersionLocalizations", "Texte"
        )
    }
    for locale in LOCALES:
        t = texts(locale, root, play)
        attributes: dict[str, Any] = {
            "description": t["description"],
            "keywords": t["keywords"],
            "promotionalText": t["promotionalText"],
            "supportUrl": p.support_url,
            "marketingUrl": p.support_url,
        }
        if locale in news:
            attributes["whatsNew"] = news[locale]
        localization = await api.upsert(
            known.get(locale),
            "appStoreVersionLocalizations",
            attributes,
            {
                "attributes": {"locale": locale},
                "relationships": {"appStoreVersion": _rel("appStoreVersions", version_id)},
            },
            f"Texte {locale}",
        )
        shots = screenshots(locale, root, made)
        await _screenshots(api, localization, shots, locale)
        text = f"Version {number}, {len(shots)} iPhone-Screenshots"
        if ipad_shots := screenshots(locale, root, made, "ipad"):
            await _screenshots(api, localization, ipad_shots, locale, IPAD_DISPLAY_TYPE)
            text += f", {len(ipad_shots)} iPad-Screenshots"
        report.add(f"Texte und Screenshots {locale}", "ok", text + ".")


async def _review_notes(api: _Api, version: str, root: Path, name: str = REVIEW_NOTES) -> str:
    """The notes for App Review (Benjamin, 2026-10-31: Guideline 2.1 asked every app for
    its purpose, how to reach its features, its services and regional differences). Only
    the notes: contact and test account stay as entered in App Store Connect."""
    path = root / name
    if not path.is_file():
        raise StoreError(f"{name} fehlt in store/appstore.")
    notes = path.read_text().strip()
    if len(notes) > NOTES_MAX:
        raise StoreError(f"{name} hat {len(notes)} Zeichen, Apple nimmt {NOTES_MAX}.")
    r = await api.client.request(
        "GET", f"{ASC}/appStoreVersions/{version}/appStoreReviewDetail", headers=api.auth()
    )
    if r.status_code >= 300 and r.status_code != 404:
        raise StoreError(f"Prüfnotizen: {_message(r)}")
    detail = _dict(_dict(r.json()).get("data")) if r.status_code < 300 and r.content else {}
    if _dict(detail.get("attributes")).get("notes") == notes:
        return f"Unverändert ({len(notes)} Zeichen)."
    await api.upsert(
        str(detail["id"]) if detail.get("id") else None,
        "appStoreReviewDetails",
        {"notes": notes},
        {"relationships": {"appStoreVersion": _rel("appStoreVersions", version)}},
        "Prüfnotizen",
    )
    return f"{len(notes)} Zeichen übertragen."


async def _soft(report: Report, title: str, step: Coroutine[Any, Any, str]) -> None:
    """A step whose failure leaves the rest standing; it can be done by hand."""
    try:
        report.add(title, "ok", await step)
    except StoreError as exc:
        report.add(title, "warn", f"{exc} Bitte in App Store Connect setzen.")


async def _category(api: _Api, info: str, p: Profile = ALLSKYHUB) -> str:
    primary, secondary = p.categories
    body = {
        "data": {
            "type": "appInfos",
            "id": info,
            "relationships": {
                "primaryCategory": _rel("appCategories", primary),
                "secondaryCategory": _rel("appCategories", secondary),
            },
        }
    }
    await api.call("PATCH", f"/appInfos/{info}", "Kategorie", body=body)
    return f"{primary}, {secondary}"


async def _age_rating(api: _Api, info: str, differs: dict[str, Any] | None = None) -> str:
    """Every question answered "none"/"no" (as for Google Play: no violence, no
    purchases, no web browser, no chat, no feed of other people's content), except the
    app's own answers (Vinventory: alcohol). Only the questions Apple's declaration has
    right now are sent."""
    found = _dict(
        (await api.call("GET", f"/appInfos/{info}/ageRatingDeclaration", "Altersfreigabe")).get(
            "data"
        )
    )
    present = _dict(found.get("attributes"))
    own = differs or {}
    answers = {k: own.get(k, v) for k, v in {**AGE_RATING, **own}.items() if k in present}
    body = {"data": {"type": "ageRatingDeclarations", "id": found["id"], "attributes": answers}}
    await api.call("PATCH", f"/ageRatingDeclarations/{found['id']}", "Altersfreigabe", body=body)
    named = [f"{k}: {v}" for k, v in own.items() if k in present]
    rest = len(answers) - len(named)
    return f"{rest} Fragen mit „keine“ beantwortet" + (f"; {', '.join(named)}." if named else ".")


async def _public_group(api: _Api, app_id: str, build: str) -> str:
    """The external group with the public link, the build added to it. The link works
    once Apple's beta review has passed the build (:func:`_beta_review`)."""
    groups = await api.items(f"/apps/{app_id}/betaGroups", "TestFlight-Gruppen")
    group = next(
        (
            g
            for g in groups
            if _dict(g.get("attributes")).get("name") == BETA_GROUP
            and not _dict(g.get("attributes")).get("isInternalGroup")
        ),
        None,
    )
    if group is None:
        body = {
            "data": {
                "type": "betaGroups",
                "attributes": {
                    "name": BETA_GROUP,
                    "publicLinkEnabled": True,
                    "publicLinkLimitEnabled": False,
                    "feedbackEnabled": True,
                },
                "relationships": {"app": _rel("apps", app_id)},
            }
        }
        group = _dict(
            (await api.call("POST", "/betaGroups", "TestFlight-Gruppe", body=body)).get("data")
        )
    elif not _dict(group.get("attributes")).get("publicLinkEnabled"):
        body = {
            "data": {
                "type": "betaGroups",
                "id": group["id"],
                "attributes": {"publicLinkEnabled": True},
            }
        }
        group = (
            _dict(
                (
                    await api.call(
                        "PATCH", f"/betaGroups/{group['id']}", "Öffentlicher Link", body=body
                    )
                ).get("data")
            )
            or group
        )
    await api.call(
        "POST",
        f"/betaGroups/{group['id']}/relationships/builds",
        "Build in die TestFlight-Gruppe",
        body={"data": [{"type": "builds", "id": build}]},
    )
    link = _dict(group.get("attributes")).get("publicLink")
    if not link:
        raise StoreError(f"Gruppe „{BETA_GROUP}“ ohne öffentlichen Link.")
    return str(link)


async def _beta_review(
    api: _Api,
    app_id: str,
    build: str,
    about: dict[str, str],
    version: str | None,
    p: Profile = ALLSKYHUB,
) -> str:
    """Test information (description, what to test) and the build to Apple's beta review,
    which external testers need. The review contact and test account are Benjamin's to
    enter; the ones he gave for the App Review of ``version`` are taken over where the
    beta ones are empty (:func:`_beta_contact`); without them Apple refuses."""
    if version is not None:
        await _beta_contact(api, app_id, version)
    known = {
        str(_dict(x.get("attributes")).get("locale")): str(x["id"])
        for x in await api.items(f"/apps/{app_id}/betaAppLocalizations", "Testinformationen")
    }
    for locale in LOCALES:
        await api.upsert(
            known.get(locale),
            "betaAppLocalizations",
            {
                "description": about[locale],
                "feedbackEmail": p.contact_email,
                "marketingUrl": p.support_url,
                "privacyPolicyUrl": p.privacy_url,
            },
            {"attributes": {"locale": locale}, "relationships": {"app": _rel("apps", app_id)}},
            f"Testinformationen {locale}",
        )
    known = {
        str(_dict(x.get("attributes")).get("locale")): str(x["id"])
        for x in await api.items(f"/builds/{build}/betaBuildLocalizations", "Was testen")
    }
    for locale in LOCALES:
        await api.upsert(
            known.get(locale),
            "betaBuildLocalizations",
            {"whatsNew": p.what_to_test[locale]},
            {"attributes": {"locale": locale}, "relationships": {"build": _rel("builds", build)}},
            f"Was testen {locale}",
        )
    submitted = await api.items(
        "/betaAppReviewSubmissions", "Beta-Prüfung", **{"filter[build]": build}
    )
    if submitted:
        state = str(_dict(submitted[0].get("attributes")).get("betaReviewState") or "")
        return {"APPROVED": "Freigegeben, der Link ist aktiv."}.get(
            state, f"Bei Apple in Prüfung ({state or 'eingereicht'})."
        )
    body = {
        "data": {
            "type": "betaAppReviewSubmissions",
            "relationships": {"build": _rel("builds", build)},
        }
    }
    try:
        await api.call("POST", "/betaAppReviewSubmissions", "Beta-Prüfung", body=body)
    except StoreError as exc:
        if "already in beta review" in str(exc):
            # One build per version at a time; once that one is through, later builds of
            # the same version usually pass without a full review.
            return (
                "Ein früherer Build ist noch in der Beta-Prüfung; der Link gilt nach dessen "
                "Freigabe. Danach noch einmal übertragen, dann kommt dieser Build nach."
            )
        raise StoreError(
            f"{exc} Unter TestFlight → Testinformationen Kontakt und Testkonto eintragen, "
            "dann noch einmal übertragen."
        ) from None
    return "Zur Beta-Prüfung eingereicht; der Link wird danach aktiv."


async def _beta_contact(api: _Api, app_id: str, version: str) -> None:
    """Copy the App Review contact and test account into the beta review details, field
    by field where those are still empty. The values pass through, never into a report
    or a log."""
    review = _dict(
        _dict(
            (
                await api.call(
                    "GET", f"/appStoreVersions/{version}/appStoreReviewDetail", "Prüfkontakt"
                )
            ).get("data")
        ).get("attributes")
    )
    await _fill_beta_contact(api, app_id, review)


async def _beta_detail(api: _Api, app_id: str) -> dict[str, Any]:
    path = f"/apps/{app_id}/betaAppReviewDetail"
    return _dict((await api.call("GET", path, "Beta-Prüfkontakt")).get("data"))


async def _developer(api: _Api) -> dict[str, Any]:
    """The review contact of allskyhub's own beta (the same developer), for an app without
    accounts; never its test account."""
    apps = await api.items("/apps", "App", **{"filter[bundleId]": PACKAGE})
    if not apps:
        return {}
    own = _dict((await _beta_detail(api, str(apps[0]["id"]))).get("attributes"))
    return {k: v for k, v in own.items() if k.startswith("contact") and k in REVIEW_FIELDS}


async def _own_contact(api: _Api, app_id: str) -> None:
    await _fill_beta_contact(api, app_id, await _developer(api), no_account=True)


async def _review_contact(api: _Api, app_id: str, version: str) -> str:
    """Contact and "no sign-in needed" for the App Review and the beta review of an app
    without accounts; what is entered there already stays."""
    developer = await _developer(api)
    r = await api.client.request(
        "GET", f"{ASC}/appStoreVersions/{version}/appStoreReviewDetail", headers=api.auth()
    )
    if r.status_code >= 300 and r.status_code != 404:
        raise StoreError(f"Prüfkontakt nicht lesbar (HTTP {r.status_code}).")
    # None yet on a new version.
    detail = _dict(_dict(r.json()).get("data")) if r.status_code < 300 and r.content else {}
    have = _dict(detail.get("attributes"))
    new = {k: v for k, v in developer.items() if v and have.get(k) in (None, "")}
    if have.get("demoAccountRequired") is not False:
        new["demoAccountRequired"] = False
    refused = 0
    if new:
        data: dict[str, Any] = {"type": "appStoreReviewDetails", "attributes": new}
        method, path = "POST", "/appStoreReviewDetails"
        if detail.get("id"):
            data["id"] = detail["id"]
            method, path = "PATCH", f"{path}/{detail['id']}"
        else:
            data["relationships"] = {"appStoreVersion": _rel("appStoreVersions", version)}
        r = await api.client.request(
            method, f"{ASC}{path}", json={"data": data}, headers=api.auth()
        )
        refused = r.status_code if r.status_code >= 300 else 0
    await _fill_beta_contact(api, app_id, developer, no_account=True)
    if refused:  # Not Apple's text, as in _fill_beta_contact
        raise StoreError(f"Prüfkontakt: Apple lehnt ab (HTTP {refused}).")
    if not (have.get("contactPhone") or developer.get("contactPhone")):
        raise StoreError("Kein Testkonto nötig, aber bei allskyhub steht kein Kontakt.")
    return "Kontakt eingetragen, kein Testkonto nötig."


async def _fill_beta_contact(
    api: _Api, app_id: str, review: dict[str, Any], no_account: bool = False
) -> None:
    beta = await _beta_detail(api, app_id)
    have = _dict(beta.get("attributes"))
    missing = {
        k: review[k]
        for k in REVIEW_FIELDS
        if review.get(k) not in (None, "") and have.get(k) in (None, "")
    }
    if no_account and have.get("demoAccountRequired") is not False:
        missing["demoAccountRequired"] = False
    if not missing or not beta.get("id"):
        return
    body = {"data": {"type": "betaAppReviewDetails", "id": beta["id"], "attributes": missing}}
    r = await api.client.request(
        "PATCH", f"{ASC}/betaAppReviewDetails/{beta['id']}", json=body, headers=api.auth()
    )
    if r.status_code >= 300:
        # Not Apple's text: it can quote the refused value (a phone number, the password).
        raise StoreError(
            f"Beta-Prüfkontakt: Apple lehnt ab (HTTP {r.status_code}), bitte in TestFlight → "
            "Testinformationen prüfen."
        )


async def _screenshots(
    api: _Api,
    localization: str,
    shots: list[Path],
    locale: str,
    display_type: str = DISPLAY_TYPE,
) -> None:
    """Replace one language's screenshots of one device (iPhone unless ``display_type``
    says otherwise): create the set, upload in parts, commit."""
    sets = await api.items(
        f"/appStoreVersionLocalizations/{localization}/appScreenshotSets", "Screenshot-Sätze"
    )
    found = next(
        (
            s
            for s in sets
            if _dict(s.get("attributes")).get("screenshotDisplayType") == display_type
        ),
        None,
    )
    if found is None:
        body = {
            "data": {
                "type": "appScreenshotSets",
                "attributes": {"screenshotDisplayType": display_type},
                "relationships": {
                    "appStoreVersionLocalization": _rel(
                        "appStoreVersionLocalizations", localization
                    )
                },
            }
        }
        found = _dict(
            (await api.call("POST", "/appScreenshotSets", "Screenshot-Satz", body=body)).get("data")
        )
    set_id = str(found["id"])
    for old in await api.items(f"/appScreenshotSets/{set_id}/appScreenshots", "Screenshots"):
        await api.call("DELETE", f"/appScreenshots/{old['id']}", "Alter Screenshot")
    for path in shots:
        data = await asyncio.to_thread(path.read_bytes)
        what = f"Screenshot {locale} {path.name}"
        body = {
            "data": {
                "type": "appScreenshots",
                "attributes": {"fileName": path.name, "fileSize": len(data)},
                "relationships": {"appScreenshotSet": _rel("appScreenshotSets", set_id)},
            }
        }
        shot = _dict((await api.call("POST", "/appScreenshots", what, body=body)).get("data"))
        for op in _list(_dict(shot.get("attributes")).get("uploadOperations")):
            start, length = int(op.get("offset", 0)), int(op.get("length", len(data)))
            headers = {str(h["name"]): str(h["value"]) for h in _list(op.get("requestHeaders"))}
            r = await api.client.request(
                str(op.get("method", "PUT")),
                str(op["url"]),
                headers=headers,
                content=data[start : start + length],
            )
            if r.status_code >= 300:
                raise StoreError(f"{what}: Hochladen {_message(r)}")
        checksum = hashlib.md5(data).hexdigest()  # noqa: S324 - Apple asks for MD5
        body = {
            "data": {
                "type": "appScreenshots",
                "id": shot["id"],
                "attributes": {"uploaded": True, "sourceFileChecksum": checksum},
            }
        }
        await api.call("PATCH", f"/appScreenshots/{shot['id']}", what, body=body)


def tv_material(root: Path, play: Path) -> tuple[dict[str, dict[str, str]], dict[str, list[Path]]]:
    """Texts and pictures for Apple TV by language, all checked before anything goes to
    Apple. The description, the privacy text, the pictures and the review notes must be its
    own: those for the iPhone speak of touching the screen."""
    wrong: list[str] = []
    found: dict[str, dict[str, str]] = {}
    shots: dict[str, list[Path]] = {}
    if not (root / TV_NOTES).is_file():
        wrong.append(f"{TV_NOTES} fehlt")
    for locale in LOCALES:
        t = texts(locale, root, play)
        own = root / locale / "tv"
        for key, name, most, needed in (
            ("description", "description.txt", 4000, True),
            ("privacyPolicyText", "privacy_policy.txt", 4000, True),
            ("keywords", "keywords.txt", 100, False),
            ("promotionalText", "promotional_text.txt", 170, False),
        ):
            text = (own / name).read_text().strip() if (own / name).is_file() else ""
            if needed and not text:
                wrong.append(f"{locale}/tv/{name} fehlt")
            t[key] = text or t.get(key, "")
            if len(t[key]) > most:
                wrong.append(f"{locale}/tv/{name} hat {len(t[key])} Zeichen, Apple nimmt {most}")
        found[locale] = t
        shots[locale] = screenshots(locale, root, None, "tv")
        if not 1 <= len(shots[locale]) <= TV_SHOTS_MAX:
            wrong.append(f"screenshots/{locale}/tv/ hat {len(shots[locale])} Bilder statt 1 bis 10")
        for path in shots[locale]:
            size, _ = image_size(path.read_bytes())
            if size not in TV_SIZES:
                wrong.append(f"screenshots/{locale}/tv/{path.name} ist nicht 1920x1080/3840x2160")
    if wrong:
        raise StoreError(
            "Nichts übertragen; im Repository unter store/appstore: " + "; ".join(wrong) + "."
        )
    return found, shots


async def push_tvos(
    client: httpx.AsyncClient, auth: Auth, report: Report, root: Path, play: Path, p: Profile
) -> None:
    """The Apple TV version of an app that is in App Store Connect for iOS already
    (Benjamin, 2026-12-25): texts, pictures and the newest tvOS build. Name, subtitle,
    category and age rating belong to both and stay as the iOS transfer set them."""
    material, shots = await asyncio.to_thread(tv_material, root, play)
    api = _Api(client, auth)
    apps = await api.items("/apps", "App", **{"filter[bundleId]": p.package})
    if not apps:
        raise StoreError(f"Die App {p.package} fehlt in App Store Connect.")
    app_id = str(apps[0]["id"])
    build = await _newest_build(api, app_id, p.platform)
    if build is None:
        raise StoreError("Apple hat noch keinen fertig verarbeiteten Apple-TV-Build.")
    # The build's own version: Apple takes a build only into the version of its number.
    number = await _build_version(api, str(build["id"]))
    if not number:
        raise StoreError("Apple nennt die Version des Apple-TV-Builds nicht.")

    versions = await api.items(
        f"/apps/{app_id}/appStoreVersions", "Versionen", **{"filter[platform]": p.platform}
    )
    version = next((v for v in versions if _state(v) in EDITABLE), None)
    busy = next((v for v in versions if _state(v) not in EDITABLE | RELEASED), None)
    if version is None and busy is not None:
        name = _dict(busy.get("attributes")).get("versionString", "")
        report.add("Version", "warn", f"Version {name} ist bei Apple ({_state(busy)}) und bleibt "
                   "unverändert.")  # fmt: skip
        return
    if version is None:
        body = {
            "data": {
                "type": "appStoreVersions",
                "attributes": {"platform": p.platform, "versionString": number},
                "relationships": {"app": _rel("apps", app_id)},
            }
        }
        version = _dict(
            (await api.call("POST", "/appStoreVersions", "Version", body=body)).get("data")
        )
    version_id = str(version["id"])
    report.add("Versionsnummer", "ok", await _version_string(api, version, number))

    update = any(_state(v) in RELEASED for v in versions)
    news = {**WHATS_NEW_DEFAULT, **whats_new(play.parent / "whats_new")} if update else {}
    known = {
        str(_dict(x.get("attributes")).get("locale")): str(x["id"])
        for x in await api.items(
            f"/appStoreVersions/{version_id}/appStoreVersionLocalizations", "Texte"
        )
    }
    for locale in LOCALES:
        t = material[locale]
        attributes = {
            "description": t["description"],
            "keywords": t["keywords"],
            "promotionalText": t["promotionalText"],
            "supportUrl": p.support_url,
            "marketingUrl": p.support_url,
        }
        if locale in news:
            attributes["whatsNew"] = news[locale]
        localization = await api.upsert(
            known.get(locale),
            "appStoreVersionLocalizations",
            attributes,
            {
                "attributes": {"locale": locale},
                "relationships": {"appStoreVersion": _rel("appStoreVersions", version_id)},
            },
            f"Texte {locale}",
        )
        await _screenshots(api, localization, shots[locale], locale, TV_DISPLAY_TYPE)
        report.add(
            f"Texte und Screenshots {locale}",
            "ok",
            f"Version {number}, {len(shots[locale])} Apple-TV-Screenshots.",
        )
    if p.no_account:  # before the notes, as in push()
        await _soft(report, "Prüfkontakt", _review_contact(api, app_id, version_id))
    await _soft(report, "Prüfnotizen", _review_notes(api, version_id, root, TV_NOTES))
    await _soft(report, "Copyright", _copyright(api, app_id, version))
    await _soft(report, "Datenschutztext", _privacy_text(api, app_id, material))
    await api.call(
        "PATCH",
        f"/appStoreVersions/{version_id}/relationships/build",
        "Build",
        body=_rel("builds", str(build["id"])),
    )
    report.add("Build", "ok", f"Build {_dict(build.get('attributes')).get('version')} gewählt.")


async def _copyright(api: _Api, app_id: str, version: dict[str, Any]) -> str:
    """Apple wants one per version; the iOS version's, as entered there."""
    if own := _dict(version.get("attributes")).get("copyright"):
        return f"Unverändert: {own}"
    ios = await api.items(
        f"/apps/{app_id}/appStoreVersions", "Versionen", **{"filter[platform]": "IOS"}
    )
    found = next((c for v in ios if (c := _dict(v.get("attributes")).get("copyright"))), None)
    if not found:
        raise StoreError("Auch die iOS-Version hat keinen Copyright-Eintrag.")
    body = {
        "data": {
            "type": "appStoreVersions",
            "id": version["id"],
            "attributes": {"copyright": found},
        }
    }
    await api.call("PATCH", f"/appStoreVersions/{version['id']}", "Copyright", body=body)
    return f"Von iOS übernommen: {found}"


async def _privacy_text(api: _Api, app_id: str, material: dict[str, dict[str, str]]) -> str:
    """The privacy policy as text, which Apple wants for Apple TV. It belongs to the app
    info both platforms share: a text that is there stays, and while a version is in
    review Apple takes no new one."""
    infos = await api.items(f"/apps/{app_id}/appInfos", "App-Infos")
    if not infos:
        raise StoreError("App-Infos: Apple liefert keine.")
    info = next((i for i in infos if _state(i) in EDITABLE), infos[0])
    known = {
        str(_dict(x.get("attributes")).get("locale")): x
        for x in await api.items(f"/appInfos/{info['id']}/appInfoLocalizations", "Sprachen")
    }
    empty = [
        locale
        for locale in LOCALES
        if not _dict(_dict(known.get(locale)).get("attributes")).get("privacyPolicyText")
    ]
    if not empty:
        return "Steht schon bei Apple, unverändert."
    if _state(info) not in EDITABLE:
        raise StoreError(
            f"Fehlt für {', '.join(empty)}; Apple nimmt ihn erst an, wenn die Prüfung der "
            "iOS-Version vorbei ist. Danach noch einmal übertragen."
        )
    for locale in empty:
        if locale not in known:
            raise StoreError(f"Die Sprache {locale} fehlt bei Apple; erst iOS übertragen.")
        body = {
            "data": {
                "type": "appInfoLocalizations",
                "id": known[locale]["id"],
                "attributes": {"privacyPolicyText": material[locale]["privacyPolicyText"]},
            }
        }
        path = f"/appInfoLocalizations/{known[locale]['id']}"
        await api.call("PATCH", path, f"Datenschutztext {locale}", body=body)
    return ", ".join(empty)


async def testflight(
    client: httpx.AsyncClient, auth: Auth, report: Report, p: Profile, about: dict[str, str]
) -> None:
    """Only the public TestFlight link: the newest build into the external group and to
    Apple's beta review. The App Store entry stays untouched."""
    api = _Api(client, auth)
    apps = await api.items("/apps", "App", **{"filter[bundleId]": p.package})
    if not apps:
        raise StoreError(
            f"Die App fehlt in App Store Connect: Apps → + → Neue App, Bundle-ID {p.package}."
        )
    app_id = str(apps[0]["id"])
    build = await _newest_build(api, app_id)
    if build is None:
        report.add(
            "Build",
            "warn",
            "Noch kein fertig verarbeiteter Build in TestFlight; in einigen Minuten noch "
            "einmal versuchen.",
        )
        return
    number, build_id = _dict(build.get("attributes")).get("version"), str(build["id"])
    report.add("Build", "ok", f"Build {number} für TestFlight.")
    await _soft(report, "TestFlight-Link", _public_group(api, app_id, build_id))
    try:
        await _own_contact(api, app_id)
    except StoreError as exc:  # Apple may have one already; the review below says if not
        report.add("Prüfkontakt", "warn", str(exc))
    await _soft(report, "TestFlight-Prüfung", _beta_review(api, app_id, build_id, about, None, p))


async def testflight_report(stores: Stores, app: OtherApp) -> Report:
    report = Report()
    if not stores.vault.has("asc"):
        report.add(TITLE, "warn", "Kein App-Store-Connect-Schlüssel hinterlegt.")
        return report
    client = stores.client or httpx.AsyncClient(timeout=UPLOAD_TIMEOUT)
    try:
        await testflight(client, stores.asc_auth, report, profile(app), app.about)
    except StoreError as exc:
        report.add("TestFlight", "fail", str(exc))
    except httpx.HTTPError as exc:
        report.add("TestFlight", "fail", f"Apple nicht erreichbar ({type(exc).__name__}).")
    finally:
        if client is not stores.client:
            await client.aclose()
    return report


async def push_report(stores: Stores, app: OtherApp | None = None, tvos: bool = False) -> Report:
    report = Report()
    if not stores.vault.has("asc"):
        report.add(TITLE, "warn", "Kein App-Store-Connect-Schlüssel hinterlegt.")
        return report
    client = stores.client or httpx.AsyncClient(timeout=UPLOAD_TIMEOUT)
    try:
        if app is None:
            made = stores.generated_dir("allskyhub") / "appstore"
            await push(
                client,
                stores.asc_auth,
                report,
                p=replace(ALLSKYHUB, version=store_version(stores, None)),
                made=made,
                ipad=on_ipad(LISTING.parents[1]),
                automatic=automatic_version(stores, None, VERSION) is not None,
            )
        else:
            # A further app's texts and screenshots: store/ of its repository's main.
            store = await stores.fetch_listing(client, app)
            if tvos:
                tv = tv_profile(app)
                await push_tvos(
                    client, stores.asc_auth, report, store / "appstore", store / "play", tv
                )
                return report
            # Its version (pubspec.yaml or app.json), fetched with store/.
            p = profile(app)
            p = replace(p, version=store_version(stores, app))
            made = stores.generated_dir(app.key) / "appstore"
            await push(
                client,
                stores.asc_auth,
                report,
                store / "appstore",
                store / "play",
                p,
                made,
                ipad=on_ipad(store.parent),
                automatic=p.version != listing_version(stores, app),
            )
    except StoreError as exc:
        report.add(TITLE, "fail", str(exc))
    except httpx.HTTPError as exc:
        report.add(TITLE, "fail", f"Apple nicht erreichbar ({type(exc).__name__}).")
    finally:
        if client is not stores.client:
            await client.aclose()
    return report


async def submit(client: httpx.AsyncClient, auth: Auth, report: Report, p: Profile) -> None:
    """The version in preparation, with the build the listing push chose, to Apple's App
    Store review (a review submission with that version as its item). Apple names what is
    still missing (privacy, price, review contact) in its answer."""
    api = _Api(client, auth)
    apps = await api.items("/apps", "App", **{"filter[bundleId]": p.package})
    if not apps:
        raise StoreError(f"Die App {p.package} fehlt in App Store Connect.")
    app_id = str(apps[0]["id"])
    versions = await api.items(
        f"/apps/{app_id}/appStoreVersions", "Versionen", **{"filter[platform]": p.platform}
    )
    version = next((v for v in versions if _state(v) in EDITABLE), None)
    # An Apple TV version has its build's number (push_tvos), not main's.
    numbered = p.platform == "IOS"
    if version is None:
        busy = next((v for v in versions if _state(v) not in RELEASED), None)
        if busy is not None:
            name = _dict(busy.get("attributes")).get("versionString", "")
            if numbered and _state(busy) == "WAITING_FOR_REVIEW" and name != p.version:
                back = await _withdraw(api, app_id, str(busy["id"]))
                text = (
                    f"Version {name} wartete noch mit einem älteren Build auf die Prüfung und "
                    f"ist zurückgezogen. Die Übertragung von {p.version} läuft, danach "
                    "einreichen."
                )
                if not back:
                    text += " (Apple gibt die Version erst gleich frei; wenn die Übertragung "
                    text += "sie noch nicht ändern konnte, einfach noch einmal übertragen.)"
                report.add(WITHDRAWN, "warn", text)
                return
            report.add("Prüfung", "ok", f"Version {name} ist schon bei Apple ({_state(busy)}).")
            return
        raise StoreError("Keine Version in Vorbereitung; erst „App Store übertragen“.")
    name = _dict(version.get("attributes")).get("versionString", "")
    if (
        numbered and name != p.version
    ):  # its build is likely the old one too; the push renames and picks
        report.add(
            OUTDATED,
            "warn",
            f"Version {name} ist noch nicht {p.version}; erst „App Store übertragen“, "
            "dann einreichen.",
        )
        return
    build = _dict(
        (await api.call("GET", f"/appStoreVersions/{version['id']}/build", "Build")).get("data")
    )
    if not build:
        raise StoreError(
            f"Version {name} hat noch keinen Build; erst den Release bauen, dann übertragen."
        )
    number = _dict(build.get("attributes")).get("version", "")
    open_ = await api.items(
        f"/apps/{app_id}/reviewSubmissions",
        "Einreichungen",
        **{"filter[platform]": p.platform, "filter[state]": OPEN_SUBMISSIONS},
    )
    if open_:
        # The one Apple handed back first: its questions are what is being answered.
        open_.sort(key=lambda x: _state(x) != "UNRESOLVED_ISSUES")
        submission = str(open_[0]["id"])
    else:
        body = {
            "data": {
                "type": "reviewSubmissions",
                "attributes": {"platform": p.platform},
                "relationships": {"app": _rel("apps", app_id)},
            }
        }
        submission = str(
            _dict(
                (await api.call("POST", "/reviewSubmissions", "Einreichung", body=body)).get("data")
            )["id"]
        )
    items = await api.items(
        f"/reviewSubmissions/{submission}/items", "Einreichung", include="appStoreVersion"
    )
    mine = [
        i
        for i in items
        if _dict(_dict(_dict(i.get("relationships")).get("appStoreVersion")).get("data")).get("id")
        == version["id"]
    ]
    # Apple's questions answered (the notes, the recording): the rejected item resolved.
    for item in mine:
        if _state(item) == "REJECTED":
            body = {
                "data": {
                    "type": "reviewSubmissionItems",
                    "id": item["id"],
                    "attributes": {"resolved": True},
                }
            }
            await api.call(
                "PATCH", f"/reviewSubmissionItems/{item['id']}", "Beanstandung erledigt", body=body
            )
    if not mine:
        body = {
            "data": {
                "type": "reviewSubmissionItems",
                "relationships": {
                    "reviewSubmission": _rel("reviewSubmissions", submission),
                    "appStoreVersion": _rel("appStoreVersions", str(version["id"])),
                },
            }
        }
        await api.call("POST", "/reviewSubmissionItems", "Version zur Einreichung", body=body)
    body = {
        "data": {"type": "reviewSubmissions", "id": submission, "attributes": {"submitted": True}}
    }
    await api.call("PATCH", f"/reviewSubmissions/{submission}", "Einreichen", body=body)
    report.add("Prüfung", "ok", f"Version {name} mit Build {number} ist zur Prüfung eingereicht.")


async def _withdraw(api: _Api, app_id: str, version: str) -> bool:
    """Takes a version that still waits for Apple's review back out of the queue (Benjamin,
    2026-10-28: 1.0 waited with an old build while 1.1.0 was ready), and waits until Apple
    hands it back for editing (False if it has not yet), so the listing push that follows
    can rename it and pick the build."""
    waiting = await api.items(
        f"/apps/{app_id}/reviewSubmissions",
        "Einreichungen",
        **{"filter[platform]": "IOS", "filter[state]": "WAITING_FOR_REVIEW"},
    )
    if not waiting:
        raise StoreError("Apple nennt keine wartende Einreichung zum Zurückziehen.")
    for submission in waiting:
        body = {
            "data": {
                "type": "reviewSubmissions",
                "id": submission["id"],
                "attributes": {"canceled": True},
            }
        }
        await api.call("PATCH", f"/reviewSubmissions/{submission['id']}", "Zurückziehen", body=body)
    for _ in range(WITHDRAW_TRIES):
        found = _dict(
            (await api.call("GET", f"/appStoreVersions/{version}", "Version")).get("data")
        )
        if _state(found) in EDITABLE:
            return True
        await asyncio.sleep(WITHDRAW_PAUSE)
    return False  # withdrawn all the same; Apple hands it back a little later


async def live(client: httpx.AsyncClient, auth: Auth, p: Profile) -> list[dict[str, str]]:
    """The app's App Store versions as Apple has them now (number and state), for the
    apps page: so it also sees what was submitted in App Store Connect by hand."""
    api = _Api(client, auth)
    apps = await api.items("/apps", "App", **{"filter[bundleId]": p.package})
    if not apps:
        return []
    versions = await api.items(
        f"/apps/{apps[0]['id']}/appStoreVersions", "Versionen", **{"filter[platform]": p.platform}
    )
    return [
        {"version": str(_dict(v.get("attributes")).get("versionString", "")), "state": _state(v)}
        for v in versions
    ]


async def _processing(api: _Api, app_id: str, version: str) -> bool:
    """Whether Apple has an iOS build of ``version`` it is still processing."""
    return bool(
        await api.items(
            "/builds",
            "Builds",
            **{
                "filter[app]": app_id,
                "filter[preReleaseVersion.platform]": "IOS",
                "filter[preReleaseVersion.version]": version,
                "filter[processingState]": "PROCESSING",
                "limit": "1",
            },
        )
    )


async def _build_version(api: _Api, build: str) -> str:
    """The app version a build was made for; empty when Apple names none."""
    path = f"/builds/{build}/preReleaseVersion"
    train = _dict((await api.call("GET", path, "Version des Builds")).get("data"))
    return str(_dict(train.get("attributes")).get("version") or "")


async def tvos_build(client: httpx.AsyncClient, auth: Auth, p: Profile) -> dict[str, str] | None:
    """The newest Apple TV build Apple has: number, version, state (PROCESSING, VALID, ...),
    upload. The App Store version carries the build's version (push_tvos), not main's."""
    api = _Api(client, auth)
    apps = await api.items("/apps", "App", **{"filter[bundleId]": p.package})
    if not apps:
        return None
    builds = await api.items(
        "/builds",
        "Builds",
        **{
            "filter[app]": str(apps[0]["id"]),
            "filter[preReleaseVersion.platform]": "TV_OS",
            "sort": "-uploadedDate",
            "limit": "1",
        },
    )
    if not builds:
        return None
    attrs = _dict(builds[0].get("attributes"))
    return {
        "build": str(attrs.get("version", "")),
        "version": await _build_version(api, str(builds[0]["id"])),
        "state": str(attrs.get("processingState", "")),
        "at": str(attrs.get("uploadedDate", "")),
    }


# A version Apple has approved or released takes no new builds ("Invalid Pre-Release
# Train ... is closed for new build submissions", allskyhub 1.5.0 and bortle 0.7.1 on
# 2026-11-28): the version number must go up first.
CLOSED = RELEASED | {
    "ACCEPTED",
    "PROCESSING_FOR_DISTRIBUTION",
    "PENDING_DEVELOPER_RELEASE",
    "PENDING_APPLE_RELEASE",
}


async def main_version(
    client: httpx.AsyncClient, stores: Stores, app: OtherApp | None
) -> str | None:
    """The version on the repository's main, the one Codemagic builds; None if unknown."""
    repo = app.repo if app else stores.repo
    path = app.version_file if app else "app/pubspec.yaml"
    headers = github_headers(github_token(stores.vault))
    headers["Accept"] = "application/vnd.github.raw+json"
    r = await client.get(
        f"https://api.github.com/repos/{repo}/contents/{path}", params={"ref": "main"},
        headers=headers,
    )  # fmt: skip
    if r.status_code != 200:
        return None
    return version_in(Path(path).name, r.text)


async def choose_version(stores: Stores, app: OtherApp | None) -> str | None:
    """Before an iOS build: when Apple has closed main's version, the next one (kept for
    the listing push and the review) for Codemagic's APP_VERSION; None to build main's
    as it is (open at Apple, or nothing can be checked)."""
    if not stores.vault.has("asc"):
        return None
    client = stores.client or httpx.AsyncClient(timeout=30)
    try:
        main = await main_version(client, stores, app)
        if main is None:
            return None
        found = await live(client, stores.asc_auth, profile(app))
    except (httpx.HTTPError, StoreError, KeyError, ValueError, OSError):
        return None
    finally:
        if stores.client is None:
            await client.aclose()
    return remember_version(stores, app, main, found)


def remember_version(
    stores: Stores, app: OtherApp | None, main: str, found: list[dict[str, str]]
) -> str | None:
    """Keep the version ``pick_version`` chooses. Its time stays while the choice does:
    an iOS build started before it was made is of an older version (apps.cards)."""
    chosen = pick_version(main, found)
    if chosen is not None:
        name = AUTO_VERSION.format(key=app.key if app else "allskyhub")
        saved = stores.vault.read_json(name) or {}
        if saved.get("version") != chosen or saved.get("base") != main:
            stores.vault.write_json(name, {"version": chosen, "base": main, "at": _now()})
    return chosen


def automatic_since(stores: Stores, app: OtherApp | None) -> str | None:
    """When the automatic version still in force was chosen; None without one."""
    if automatic(stores, app) is None:
        return None
    saved = stores.vault.read_json(AUTO_VERSION.format(key=app.key if app else "allskyhub"))
    at = (saved or {}).get("at")
    return at if isinstance(at, str) else None


async def submit_report(stores: Stores, app: OtherApp | None = None, tvos: bool = False) -> Report:
    report = Report()
    if not stores.vault.has("asc"):
        report.add(TITLE, "warn", "Kein App-Store-Connect-Schlüssel hinterlegt.")
        return report
    client = stores.client or httpx.AsyncClient(timeout=UPLOAD_TIMEOUT)
    try:
        # Its version as the last listing push fetched it, or the automatic one.
        p = (
            tv_profile(app)
            if app and tvos
            else replace(profile(app), version=store_version(stores, app))
        )
        await submit(client, stores.asc_auth, report, p)
    except StoreError as exc:
        report.add("Prüfung", "fail", str(exc))
    except httpx.HTTPError as exc:
        report.add("Prüfung", "fail", f"Apple nicht erreichbar ({type(exc).__name__}).")
    finally:
        if client is not stores.client:
            await client.aclose()
    return report


def _profile(app: OtherApp | None, tvos: bool) -> Profile:
    return tv_profile(app) if app and tvos else profile(app)


def start(stores: Stores, by: str, app: OtherApp | None = None, tvos: bool = False) -> bool:
    """Push in the background, like the Play listing; False while one of the app's still
    runs (iOS and Apple TV read the same fetched folder)."""
    p = _profile(app, tvos)
    for other in (profile(app), _profile(app, True)):
        task = stores.jobs.get(other.job)
        if task is not None and not task.done():
            return False
    stores.vault.write_json(p.state_file, {"at": _now(), "by": by, "running": True})

    async def run() -> Report:
        try:
            report = await push_report(stores, app, tvos)
        except Exception:  # a bug, not Apple: say so instead of "restarted"
            log.exception("app store listing push failed")
            report = Report()
            report.add(TITLE, "fail", "Interner Fehler, siehe Log des Hubs.")
        steps = [{"title": x.title, "state": x.state, "text": x.text} for x in report.steps]
        stores.vault.write_json(p.state_file, {"at": _now(), "by": by, "steps": steps})
        log.info(
            # With the texts: the public link and Apple's answers, nothing secret.
            "app store listing %s pushed by %s: %s",
            p.key,
            by,
            [(x.title, x.state, x.text) for x in report.steps],
        )
        return report

    stores.jobs[p.job] = asyncio.create_task(run())
    return True


def state(stores: Stores, app: OtherApp | None = None, tvos: bool = False) -> dict[str, Any] | None:
    p = _profile(app, tvos)
    found = stores.vault.read_json(p.state_file)
    task = stores.jobs.get(p.job)
    if found and found.get("running") and (task is None or task.done()):
        text = "Abgebrochen (der Hub wurde neu gestartet), bitte noch einmal übertragen."
        return {
            **found,
            "running": False,
            "steps": [{"title": TITLE, "state": "fail", "text": text}],
        }
    return found
