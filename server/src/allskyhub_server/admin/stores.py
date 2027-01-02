"""App store accounts and app releases from the admin page (Benjamin, 2026-10-15).

Benjamin uploads the Google Play service account, an App Store Connect API key and a
Codemagic API token on the admin page. The hub keeps them in ``<data>/store`` (folder
0700, files 0600, never in the database, never shown again) and makes the two signing
keys itself: the Android upload keystore and the private key of the iOS distribution
certificate.

"Einrichten" checks each account, registers the bundle id with Apple, adds the public
repository to Codemagic and puts the build secrets into the app's secure variable group
``allskyhub_store`` there. The release workflows in codemagic.yaml read them from that
group; Codemagic's own signing setup (keystore upload, App Store Connect integration) is
not needed. Android release builds run on the hub's own server instead
(deploy/android/allskyhub-android-build.sh --release, started through ``<data>/android-release``
like a deploy, answers in ``RELEASE_OUT``); the root helper hands the App Bundle back to the hub
(``allskyhub-server play-upload``), which sends it to Play's internal test track. Nothing
here prints or renders a secret: pages and the CLI only see the
non-secret facts kept next to each one (service account address, key id, fingerprints).
"""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import hashlib
import json
import logging
import os
import plistlib
import re
import secrets as _random
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from xml.parsers.expat import ExpatError

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID

from allskyhub_server.admin.deploy import github_headers
from allskyhub_server.devices.images import jpeg_size
from allskyhub_server.i18n import english, tr

log = logging.getLogger(__name__)

PACKAGE = "org.allskyhub.app"  # Android application id and iOS bundle id
APP_PATHS = ("app",)  # allskyhub's commits that change the app (OtherApp.app_paths)
APP_NAME = "allskyhub"
GROUP = "allskyhub_store"  # Codemagic variable group, read by codemagic.yaml
WORKFLOWS = {"ios": "ios-release"}  # Android builds on the hub's server (deploy/android)
# Store screenshots from the real app (Benjamin, 2026-11-04: "wieso machen wir keine
# Screenshots beim iOS- und APK-Build?"): a manual Codemagic workflow drives the app in an
# iPhone simulator and an Android emulator and keeps the pictures as artefacts named
# <store>_<locale>_<NN-name>.png; "Screenshots übernehmen" fetches them into the vault,
# and the listing pushes take them before the repository's.
SCREENSHOT_WORKFLOW = "store-screenshots"
SHOT_NAME = re.compile(r"^(appstore|play)_(de-DE|en-US)_(\d{2}-[a-z0-9-]{1,40})\.png$")
IPHONE_SHOT = (1290, 2796)  # appstore.DISPLAY_TYPE, APP_IPHONE_67
SHOTS_MAX = {"appstore": 10, "play": 8}
SHOT_MAX_BYTES = 8_000_000
# What an Apple TV check leaves at Codemagic, by file name (Stores.check_file).
CHECK_FILES = {
    "xcodebuild.txt": "text/plain; charset=utf-8",
    "start.png": "image/png",
    "log.txt": "text/plain; charset=utf-8",
}
CHECK_MAX_BYTES = 30_000_000  # xcodebuild writes a lot
PLATFORMS = ("android", "ios")
KEY_ALIAS = "upload"
MAX_UPLOAD = 64 * 1024
TIMEOUT = 20.0
UPLOAD_TIMEOUT = 600.0  # an App Bundle is some 50 MB
TRACK = "internal"
PRODUCTION = "production"
# Google's own track for Android TV, once it is switched on in the Play Console: phones
# and TV are then two releases (https://developers.google.com/android-publisher/tracks).
TV_PRODUCTION = "tv:production"
# While the root helper's build runs, its upload (another process) may hold a Play edit;
# Google would expire it if the hub opened one for the listing or the submission.
ANDROID_BUSY = "Erst wenn der Android-Build fertig ist (sein Upload braucht Google für sich)."
RELEASE_OUT = Path("/var/lib/allskyhub-android/release")  # deploy/android, root-owned
# The store listing: texts, graphics and screenshots in the repository (app/store/play);
# screenshots uploaded on the admin page take the place of the repository's.
LISTING = Path(__file__).resolve().parents[4] / "app" / "store" / "play"
LANGUAGES = ("de-DE", "en-US")  # the first is the default language
# What's new in a version, one text per language for both stores (app/store/whats_new):
# Apple wants it for every update, Google shows it on the listing (Benjamin, 2026-11-07).
WHATS_NEW = LISTING.parent / "whats_new"
WHATS_NEW_PLAY_MAX = 500


def whats_new(folder: Path = WHATS_NEW) -> dict[str, str]:
    """The texts there are, by language."""
    found: dict[str, str] = {}
    for language in LANGUAGES:
        try:
            text = (folder / f"{language}.txt").read_text().strip()
        except OSError:
            continue
        if text:
            found[language] = text
    return found


def play_notes(folder: Path) -> dict[str, str]:
    """What's new for Google Play: the short text in ``play/`` where there is one, else
    the stores' common one, cut after the last whole sentence Google has room for."""
    found = {**whats_new(folder), **whats_new(folder / "play")}
    return {language: _shorter(text, WHATS_NEW_PLAY_MAX) for language, text in found.items()}


def _shorter(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[: limit + 1]
    end = max(cut.rfind(mark) for mark in (". ", ".\n", "! ", "!\n", "? ", "?\n", "\n"))
    return cut[: end + 1].strip() if end > 0 else text[:limit]


CONTACT_EMAIL = "support@webinx.eu"  # as in the imprint
CONTACT_WEBSITE = "https://allskyhub.org"
SCREENSHOTS = (2, 8)
SCREENSHOT_MAX = 8 * 1024 * 1024
LOG_TAIL = 60
# Codemagic's states of a build that is over: they never change again.
CM_DONE = frozenset({"finished"})
CM_FAILED = frozenset({"failed", "canceled", "timeout", "skipped"})
CM_OVER = CM_DONE | CM_FAILED
CM_STATUS_TTL = 25.0  # seconds a Codemagic build status is reused (Stores.recent_builds)
APK_MAX = 300 * 1024 * 1024  # a universal APK holds every ABI; Vinventory's is some 100 MB

CODEMAGIC = "https://codemagic.io/api/v3"
CODEMAGIC_V1 = "https://api.codemagic.io"
ASC = "https://api.appstoreconnect.apple.com/v1"
PLAY = "https://androidpublisher.googleapis.com/androidpublisher/v3"
PLAY_UPLOAD = "https://androidpublisher.googleapis.com/upload/androidpublisher/v3"
PLAY_SCOPE = "https://www.googleapis.com/auth/androidpublisher"

# What Benjamin uploads, then what the hub makes itself.
TITLES = {
    "play": "Google-Play-Dienstkonto",
    "asc": "App-Store-Connect-API-Schlüssel",
    "codemagic": "Codemagic-API-Token",
    # SharedSky (SPEC §10.1): encrypts indi-allsky stations' secrets; made by the hub itself.
    "station_key": "SharedSky: Schlüssel für die Geheimnisse der indi-allsky-Stationen",
    "android_upload": "Android-Upload-Schlüssel",
    "ios_certificate": "Schlüssel des iOS-Zertifikats",
    "youtube": "YouTube-OAuth-Client",
    "fcm": "Firebase-Dienstkonto (Push)",
    "turnstile": "Cloudflare Turnstile",
    "github": "GitHub-Token (nur lesen)",
    # Further apps' own upload keys (OtherApp.android_upload), made on their setup.
    "bortle_android_upload": "bortle: Android-Upload-Schlüssel",
    "vinventory_android_upload": "Vinventory: Android-Upload-Schlüssel",
    "currywursttest_android_upload": "Currywurst Test: Android-Upload-Schlüssel",
    "planetarino_android_upload": "Planetarino: Android-Upload-Schlüssel",
    # The demo account a further app's store-screenshots run signs in with (OtherApp.review).
    "bortle_review": "bortle: Demo-Konto für Screenshots",
    "vinventory_review": "Vinventory: Demo-Konto für Screenshots",
}
TITLES_EN = {
    "play": "Google Play service account",
    "asc": "App Store Connect API key",
    "codemagic": "Codemagic API token",
    "station_key": "SharedSky: key for the secrets of the indi-allsky stations",
    "android_upload": "Android upload key",
    "ios_certificate": "Key of the iOS certificate",
    "youtube": "YouTube OAuth client",
    "fcm": "Firebase service account (push)",
    "turnstile": "Cloudflare Turnstile",
    "github": "GitHub token (read only)",
    "bortle_android_upload": "bortle: Android upload key",
    "vinventory_android_upload": "Vinventory: Android upload key",
    "currywursttest_android_upload": "Currywurst Test: Android upload key",
    "planetarino_android_upload": "Planetarino: Android upload key",
    "bortle_review": "bortle: demo account for screenshots",
    "vinventory_review": "Vinventory: demo account for screenshots",
}


def titles() -> dict[str, str]:
    """TITLES in the request's language, for the admin pages (reports stay German)."""
    return TITLES_EN if english() else TITLES


# Apple capabilities the hub switches on for a bundle id, with their report titles.
CAPABILITIES = {
    "PUSH_NOTIFICATIONS": "Push-Benachrichtigungen",
    "ASSOCIATED_DOMAINS": "Associated Domains",
}
# Entitlement keys of an app's Runner.entitlements and the capability each needs: what the
# app's main branch names is switched on, nobody keeps a second list.
ENTITLEMENT_CAPABILITIES = {
    "aps-environment": "PUSH_NOTIFICATIONS",
    "com.apple.developer.associated-domains": "ASSOCIATED_DOMAINS",
}
GITHUB_API = "https://api.github.com"
GITHUB_ACCESS = "GitHub-Zugriff"
UPLOADED = ("play", "asc", "codemagic", "youtube", "fcm", "turnstile", "github")
GITHUB_TOKEN = re.compile(r"^(github_pat_|ghp_)[A-Za-z0-9_]{20,255}$")
# The app's own Firebase registration (public identifiers, not in the vault's secrets).
FCM_APP_FIELDS = ("sender_id", "android_app_id", "android_api_key", "ios_app_id", "ios_api_key")
FCM_APP_FILE = "fcm_app.json"
FCM_ID = re.compile(r"^[A-Za-z0-9:._-]{1,200}$")
TURNSTILE_KEY = re.compile(r"^[A-Za-z0-9_-]{10,200}$")
# Variables an earlier version put into the Codemagic group, for the Android builds there.
OBSOLETE = frozenset(
    {
        "GCLOUD_SERVICE_ACCOUNT_CREDENTIALS",
        "ALLSKYHUB_UPLOAD_KEYSTORE",
        "ALLSKYHUB_KEYSTORE_PASSWORD",
        "ALLSKYHUB_KEY_PASSWORD",
        "ALLSKYHUB_KEY_ALIAS",
    }
)


@dataclass(frozen=True)
class OtherApp:
    """A further iOS app of the same developer accounts (Benjamin, 2026-10-28: one App
    Store Connect key and one Codemagic token for all). The hub registers its bundle id,
    adds its repository to Codemagic and fills its variable group with the same keys:
    nobody uploads them again, and they go only to Codemagic, as secure variables."""

    key: str
    title: str
    package: str
    name: str  # the bundle id's name at Apple
    repo: str  # owner/name on GitHub
    codemagic_name: str  # Codemagic names an app after its repository
    group: str
    workflow: str = "ios-release"
    # Its own app for Apple TV (same bundle id and App Store entry as iOS): the workflows
    # that try it in the simulator and that build and upload it; empty: none.
    tvos_check: str = ""
    tvos_release: str = ""
    # Its store listings, from ``store/`` of the repository's main branch (layout as
    # app/store here): contact, links, App Store categories and the first version.
    contact_email: str = ""
    website: str = ""
    privacy_url: str = ""
    categories: tuple[str, str] = ("", "")
    version: str = "1.0.0"
    what_to_test: dict[str, str] = field(default_factory=dict[str, str])
    # What the app is, for the TestFlight link alone (appstore.testflight_report).
    about: dict[str, str] = field(default_factory=dict[str, str])
    # Where its version is: a Flutter app's pubspec.yaml, or an Expo app's app.json.
    version_file: str = "pubspec.yaml"
    # A private repository: its store files come with the hub's GitHub token.
    private: bool = False
    # A test APK built on the server (deploy/android, request "app=<key>-test"): package
    # <package>.test beside the store app, signed with a key of the server, public at
    # /download/<key>-test.apk (Benjamin, 2026-10-29: Google's universal APK sends to Play).
    test_apk: bool = False
    # False: nothing in the stores, only the test APK (Wichtl, Benjamin 2026-11-08: no
    # store before 2027); Apple, Google Play and Codemagic are never asked for it.
    stores: bool = True
    # A TV app (Planetarino, Benjamin 2026-12-23): its Google Play listing, with TV banner
    # and TV screenshots, goes through playlisting.py, which asks before it replaces
    # anything; Android always takes main's version. The App Store entry is sent like every
    # app's (Benjamin, 2026-12-25), the TestFlight link also on its own (testflight_report).
    tv: bool = False
    # No sign-in: Apple's reviewers are told that no test account is needed, and get the
    # developer's contact as in allskyhub's own beta (appstore.py).
    no_account: bool = False
    # Its Xcode project in the repository, for "runs on iPad" (appstore.on_ipad); empty:
    # Flutter's place next to the version file.
    xcode_project: str = ""
    # App Store age-rating answers other than "none"/"no" (appstore.AGE_RATING).
    age_rating: dict[str, Any] = field(default_factory=dict[str, Any])
    # The folders whose commits change the app (admin/apps.py, "N neue Commits"); empty:
    # the whole repository.
    app_paths: tuple[str, ...] = ()
    # Apple capabilities of its bundle id (CAPABILITIES) besides those its entitlements name.
    capabilities: tuple[str, ...] = ("PUSH_NOTIFICATIONS",)
    # Its iOS entitlements in the repository, read on setup (ENTITLEMENT_CAPABILITIES).
    entitlements: str = "ios/Runner/Runner.entitlements"
    # Its codemagic.yaml has the store-screenshots workflow (SCREENSHOT_WORKFLOW).
    screenshots: bool = False
    # The names of the login and password its screenshot run reads, when it signs in: the
    # admin enters the demo account on the apps page once, "Einrichten" puts it into the
    # Codemagic group <key>_screenshots (secure, nothing else in it).
    review_vars: tuple[str, str] | tuple[()] = ()

    @property
    def version_name(self) -> str:
        """The version file's name in the hub's copy of the listing (listings/<key>/)."""
        return Path(self.version_file).name

    @property
    def fcm_file(self) -> str:
        """Its Firebase identifiers (from the same google-services.json and plists)."""
        return f"fcm_app_{self.key}.json"

    @property
    def android_upload(self) -> str:
        """The vault kind of its own Play upload key (built on the hub's server like
        allskyhub's, deploy/android: the request's first line is ``app=<key>``)."""
        return f"{self.key}_android_upload"

    @property
    def review(self) -> str:
        """The vault kind of its demo account for screenshots (``review_vars``)."""
        return f"{self.key}_review"

    @property
    def screenshot_group(self) -> str:
        return f"{self.key}_screenshots"


OTHER_APPS = {
    "bortle": OtherApp(
        key="bortle",
        title="bortle",
        package="eu.bortle.app",
        name="bortle",
        repo="benhartwich/bortle-app",
        codemagic_name="bortle-app",
        group="bortle_store",
        contact_email="info@bortle.eu",
        website="https://bortle.eu",
        privacy_url="https://bortle.eu/privacy",
        categories=("PHOTO_AND_VIDEO", "UTILITIES"),
        version="0.2.0",
        what_to_test={
            "de-DE": "Anmelden bei bortle.eu oder dem eigenen Server, Sitzungen planen und "
            "verfolgen. Rückmeldungen gern über TestFlight.",
            "en-US": "Sign in to bortle.eu or your own server, plan and follow sessions. "
            "Feedback is welcome through TestFlight.",
        },
        screenshots=True,  # bortle-app#4
        review_vars=("SHOT_LOGIN", "SHOT_PASSWORD"),
    ),
    # Benjamin, 2026-10-29: Vinventory, an Expo app (React Native) in a private repository;
    # Android built on the hub's server like the others (deploy/android, app=vinventory).
    "vinventory": OtherApp(
        key="vinventory",
        title="Vinventory",
        package="eu.vinventory.app",
        name="Vinventory",
        repo="benhartwich/vinventory",
        codemagic_name="vinventory",
        group="vinventory_store",
        contact_email="support@webinx.eu",
        website="https://vinventory.eu",
        privacy_url="https://vinventory.eu/datenschutz",
        categories=("FOOD_AND_DRINK", "LIFESTYLE"),
        version="0.1.0",
        what_to_test={
            "de-DE": "Anmelden per E-Mail-Link, eine Flasche scannen (Vorder- und Rückseite), "
            "im Keller öffnen und bewerten, unter Pairen ein Gericht eingeben.",
            "en-US": "Sign in with the e-mail link, scan a bottle (front and back), open and "
            "rate it in the cellar, and enter a dish under Pairing.",
        },
        version_file="apps/mobile/app.json",
        private=True,
        test_apk=True,
        app_paths=("apps/mobile", "packages/shared", "package-lock.json"),
        # A wine cellar: alcohol throughout (its store/README.md: 17+ at Apple).
        age_rating={"alcoholTobaccoOrDrugUseOrReferences": "FREQUENT_OR_INTENSE"},
        screenshots=True,  # vinventory#8
        review_vars=("VINVENTORY_REVIEW_EMAIL", "VINVENTORY_REVIEW_PASSWORD"),
    ),
    # Benjamin, 2026-10-30: the Currywurst Test app (Flutter, private repository) on the
    # same accounts and keys; Android built on the hub's server (app=currywursttest).
    # Benjamin, 2026-11-08: Wichtl (Flutter in app/ of a private repository), for now only
    # its test APK built here (app=wichtl-test), read at /download/wichtl-test.json.
    "wichtl": OtherApp(
        key="wichtl",
        title="Wichtl",
        package="eu.webinx.wichtl",
        name="Wichtl",
        repo="benhartwich/wichtl-app",
        codemagic_name="",
        group="",
        contact_email="support@webinx.eu",
        website="https://wichtl.eu",
        privacy_url="https://wichtl.eu/datenschutz",
        version_file="app/pubspec.yaml",
        private=True,
        test_apk=True,
        stores=False,
        app_paths=("app",),
        capabilities=(),
    ),
    # Benjamin, 2026-11-22: Krok, a German learning app (Flutter in app/ of a private
    # repository), only its test APK built here (app=krok-test) for sideloading, read at
    # /download/krok-test.json for its update notice.
    "krok": OtherApp(
        key="krok",
        title="Krok",
        package="eu.webinx.krok",
        name="Krok",
        repo="benhartwich/krok",
        codemagic_name="",
        group="",
        contact_email="support@webinx.eu",
        website="https://krok.webinx.eu",
        version_file="app/pubspec.yaml",
        private=True,
        test_apk=True,
        stores=False,
        app_paths=("app",),
        capabilities=(),
    ),
    # Benjamin, 2026-12-23: Planetarino, a planetarium for the TV (Fire TV, Google TV; plain
    # Gradle in android/ of a private repository), built here for Google Play
    # (app=planetarino; Amazon takes the same App Bundle, by hand) and as a test APK for
    # sideloading (app=planetarino-test). Benjamin, 2026-12-24: also for iPhone and iPad
    # (Swift in ios/, no entitlements), at Codemagic like the others.
    "planetarino": OtherApp(
        key="planetarino",
        title="Planetarino",
        package="org.planetarino.tv",
        name="Planetarino",
        repo="benhartwich/planetarino",
        codemagic_name="planetarino",
        group="planetarino_store",
        contact_email="support@webinx.eu",
        website="https://planetarino.org",
        privacy_url="https://planetarino.org/datenschutz",
        what_to_test={
            "de-DE": "Die Show starten und den Sternenhimmel ansehen, das Gerät dabei auch "
            "quer halten. Läuft alles flüssig, sind Stimme und Musik gut zu hören? "
            "Rückmeldungen gern über TestFlight.",
            "en-US": "Start the show and look around the night sky, also with the device held "
            "sideways. Does it run smoothly, are voice and music clear? Feedback is welcome "
            "through TestFlight.",
        },
        about={
            "de-DE": "Planetarino ist ein kleines Planetarium für zu Hause: Sterne, "
            "Sternbilder und Planeten, dazu erzählte Shows für Kinder und Erwachsene. Ein "
            "Konto ist nicht nötig.",
            "en-US": "Planetarino is a small planetarium for your home: stars, constellations "
            "and planets, with narrated shows for children and adults. No account is needed.",
        },
        version_file="pyproject.toml",
        private=True,
        test_apk=True,
        categories=("EDUCATION", "REFERENCE"),
        tv=True,
        no_account=True,
        xcode_project="ios/Planetarino.xcodeproj/project.pbxproj",
        tvos_check="tvos-check",  # Benjamin, 2026-12-25
        tvos_release="tvos-release",
        app_paths=(
            "android",
            "ios",
            "static",
            "shows",
            "codemagic.yaml",
            "tools/tv.py",
            "tools/inside.py",
            "tools/inside.json",
        ),
        capabilities=(),
    ),
    "currywursttest": OtherApp(
        key="currywursttest",
        title="Currywurst Test",
        package="com.currywursttest.app",
        name="Currywurst Test",
        repo="benhartwich/currywursttest-app",
        codemagic_name="currywursttest-app",
        group="currywursttest_store",
        contact_email="support@webinx.eu",
        website="https://currywursttest.com",
        privacy_url="https://currywursttest.com/seite/datenschutzerklaerung",
        categories=("FOOD_AND_DRINK", "TRAVEL"),
        version="0.1.0",
        what_to_test={
            "de-DE": "Imbisse in der Nähe und auf der Karte finden, Testberichte lesen, "
            "per E-Mail-Code anmelden, einen Imbiss mit Fotos bewerten und einen neuen "
            "melden. Rückmeldungen gern über TestFlight.",
            "en-US": "Find snack bars nearby and on the map, read test reports, sign in "
            "with the e-mail code, rate a snack bar with photos and suggest a new one. "
            "Feedback is welcome through TestFlight.",
        },
        private=True,
        # Ratings, photos and suggestions by users, moderated (report and block in the app).
        age_rating={"userGeneratedContent": True},
        screenshots=True,
    ),
}
# A repository's store folder, downloaded for a listing push (codeload, no API quota).
IOS_PROJECT = Path("ios/Runner.xcodeproj/project.pbxproj")  # Flutter's, next to pubspec.yaml
LISTING_TARBALL = "https://codeload.github.com/{repo}/tar.gz/refs/heads/main"
# A private one through the API with the token (it redirects to a short-lived codeload link).
PRIVATE_TARBALL = "https://api.github.com/repos/{repo}/tarball/main"
LISTING_MAX_BYTES = 200_000_000


def extract_listing(
    tarball: bytes, dest: Path, version_file: str = "pubspec.yaml", xcode_project: str = ""
) -> Path:
    """Unpack only ``store/`` and the file with the app's version (``pubspec.yaml``, or
    an Expo app's ``app.json``, kept under its own name) of a GitHub tarball into
    ``dest`` (replaced), with the tarfile data filter: no links, devices or paths
    outside. A Flutter app's Xcode project next to its pubspec comes along too, as
    ``project.pbxproj`` (``appstore.on_ipad``). Returns ``dest/store``."""
    import io
    import shutil
    import tarfile

    project = xcode_project or (Path(version_file).parent / IOS_PROJECT).as_posix()
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as tar:
        members: list[tarfile.TarInfo] = []
        for m in tar.getmembers():
            parts = m.name.split("/", 1)  # "<repo>-<sha>/store/..."
            if len(parts) != 2:
                continue
            if parts[1].startswith("store/") and (m.isfile() or m.isdir()):
                m.name = parts[1]
                members.append(m)
            elif parts[1] == version_file and m.isfile():  # its version
                m.name = Path(version_file).name
                members.append(m)
            elif parts[1] == project and m.isfile():  # whether it runs on iPad
                m.name = IOS_PROJECT.name
                members.append(m)
        tar.extractall(dest, members=members, filter="data")
    store = dest / "store"
    if not store.is_dir():
        raise StoreError("Im Repository fehlt der Ordner store/.")
    return store


KEY_ID = re.compile(r"^[A-Z0-9]{10}$")
ISSUER_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
TOKEN = re.compile(r"^[A-Za-z0-9._~+/=-]{16,512}$")


class StoreError(Exception):
    """A message for the page; never contains a secret. Where it is shown right away
    (uploads, starting a build) it is in the admin's language (``tr``); where it ends up
    in a run report (Report steps, kept in the vault) it stays German."""


def _no_json() -> str:
    return tr("Das ist keine JSON-Datei.", "This is no JSON file.")


def _set_up_first() -> str:
    return tr("Erst „Prüfen und einrichten“, dann bauen.", 'First "Check and set up", then build.')


def _android_busy() -> str:
    return tr("Es läuft schon ein Android-Build.", "An Android build is already running.")


def _test_apk_only(app: OtherApp) -> str:
    return tr(
        f"{app.title} kommt nicht in die Stores, nur die Test-APK.",
        f"{app.title} does not go to the stores, only the test APK.",
    )


# --- The vault -------------------------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    kind: str
    title: str
    meta: dict[str, Any] | None  # None: not there yet


class Vault:
    """One secret per kind in ``<kind>.secret``, its non-secret facts in ``<kind>.json``."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def _write(self, name: str, data: bytes) -> None:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = self.root / f".{name}.{_random.token_hex(4)}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        tmp.replace(self.root / name)

    def put(self, kind: str, secret: bytes, meta: dict[str, Any], by: str) -> None:
        if kind not in TITLES:
            raise ValueError(kind)
        self._write(f"{kind}.secret", secret)
        self._write(f"{kind}.json", json.dumps({**meta, "at": _now(), "by": by}).encode())
        log.info("store secret %s saved by %s", kind, by)

    def put_if_absent(self, kind: str, secret: bytes, meta: dict[str, Any], by: str) -> bool:
        """Like ``put``, but only when there is no secret of this kind yet; of two at once
        exactly one wins (the file is linked into place complete, ``link`` fails if it
        exists). Returns whether this one was stored."""
        if kind not in TITLES:
            raise ValueError(kind)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = self.root / f".{kind}.secret.{_random.token_hex(4)}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, secret)
        finally:
            os.close(fd)
        try:
            os.link(tmp, self.root / f"{kind}.secret")
        except FileExistsError:
            return False
        finally:
            tmp.unlink(missing_ok=True)
        self._write(f"{kind}.json", json.dumps({**meta, "at": _now(), "by": by}).encode())
        log.info("store secret %s made by %s", kind, by)
        return True

    def update_meta(self, kind: str, **values: Any) -> None:
        meta = self.meta(kind)
        if meta is not None:
            self._write(f"{kind}.json", json.dumps({**meta, **values}).encode())

    def meta(self, kind: str) -> dict[str, Any] | None:
        try:
            raw = json.loads((self.root / f"{kind}.json").read_text())
        except (OSError, ValueError):
            return None
        if not (self.root / f"{kind}.secret").exists() or not isinstance(raw, dict):
            return None
        return cast(dict[str, Any], raw)

    def has(self, kind: str) -> bool:
        return self.meta(kind) is not None

    def secret(self, kind: str, purpose: str) -> bytes:
        log.info("store secret %s used: %s", kind, purpose)
        return (self.root / f"{kind}.secret").read_bytes()

    def entries(self) -> list[Entry]:
        return [Entry(kind, title, self.meta(kind)) for kind, title in titles().items()]

    def write_json(self, name: str, data: dict[str, Any]) -> None:
        self._write(name, json.dumps(data).encode())

    def read_json(self, name: str) -> dict[str, Any] | None:
        try:
            raw = json.loads((self.root / name).read_text())
        except (OSError, ValueError):
            return None
        return cast(dict[str, Any], raw) if isinstance(raw, dict) else None

    def builds(self) -> list[dict[str, Any]]:
        try:
            raw = json.loads((self.root / "builds.json").read_text())
        except (OSError, ValueError):
            return []
        return cast(list[dict[str, Any]], raw) if isinstance(raw, list) else []

    def add_build(self, build: dict[str, Any]) -> None:
        """The newest ten, and each app's newest per platform (Android builds pushed the
        iOS ones out, and the apps page lost what its last iOS build was)."""
        builds = [build, *self.builds()]
        kept = builds[:10]
        seen = {(str(b.get("app", "")), b.get("platform")) for b in kept}
        for b in builds[10:]:
            if (key := (str(b.get("app", "")), b.get("platform"))) not in seen:
                seen.add(key)
                kept.append(b)
        self._write("builds.json", json.dumps(kept).encode())


async def _artefact(client: httpx.AsyncClient, url: str, auth: dict[str, str]) -> httpx.Response:
    """A build's file from Codemagic. A redirect to the file store is followed without the
    token: httpx drops only ``Authorization`` for another host, not ``x-auth-token``."""
    r = await client.get(url, headers=auth, follow_redirects=False)
    if r.next_request is not None and r.next_request.url.scheme == "https":
        r = await client.get(r.next_request.url)
    return r


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


# --- What Benjamin uploads -------------------------------------------------------------


def parse_play(raw: bytes) -> tuple[bytes, dict[str, Any]]:
    """A Google Cloud service account key (JSON)."""
    try:
        data = json.loads(raw)
    except ValueError:
        raise StoreError(_no_json()) from None
    if not isinstance(data, dict):
        raise StoreError(
            tr("Das ist kein Dienstkonto-Schlüssel.", "This is no service account key.")
        )
    key = cast(dict[str, Any], data)
    if key.get("type") != "service_account" or not all(
        isinstance(key.get(k), str) and key[k]
        for k in ("client_email", "private_key", "token_uri", "project_id")
    ):
        raise StoreError(
            tr(
                "Das ist kein Dienstkonto-Schlüssel (type service_account mit private_key).",
                "This is no service account key (type service_account with private_key).",
            )
        )
    try:
        _rsa_key(key["private_key"].encode())
    except StoreError:
        raise StoreError(
            tr(
                "Der private Schlüssel in der Datei lässt sich nicht lesen.",
                "The private key in the file cannot be read.",
            )
        ) from None
    return raw, {"client_email": key["client_email"], "project_id": key["project_id"]}


def parse_asc(p8: bytes, key_id: str, issuer_id: str) -> tuple[bytes, dict[str, Any]]:
    """An App Store Connect team API key: the .p8 file, its key id and the issuer id."""
    key_id, issuer_id = key_id.strip().upper(), issuer_id.strip().lower()
    if not KEY_ID.match(key_id):
        raise StoreError(
            tr(
                "Die Key-ID hat zehn Zeichen, z. B. 2X9R4HXF34.",
                "The key ID has ten characters, e.g. 2X9R4HXF34.",
            )
        )
    if not ISSUER_ID.match(issuer_id):
        raise StoreError(
            tr(
                "Die Issuer-ID ist eine UUID, sie steht über der Schlüsselliste.",
                "The issuer ID is a UUID; it is shown above the list of keys.",
            )
        )
    try:
        key = serialization.load_pem_private_key(p8.strip(), password=None)
    except (ValueError, TypeError):
        raise StoreError(
            tr("Die .p8-Datei lässt sich nicht lesen.", "The .p8 file cannot be read.")
        ) from None
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise StoreError(
            tr(
                "Die .p8-Datei enthält keinen App-Store-Connect-Schlüssel.",
                "The .p8 file holds no App Store Connect key.",
            )
        )
    return p8.strip() + b"\n", {"key_id": key_id, "issuer_id": issuer_id}


def parse_fcm(raw: bytes) -> tuple[bytes, dict[str, Any]]:
    """The Firebase service account that sends push (Cloud Messaging)."""
    try:
        info = json.loads(raw)
    except ValueError:
        raise StoreError(_no_json()) from None
    data = cast(dict[str, Any], info) if isinstance(info, dict) else {}
    if data.get("type") != "service_account":
        raise StoreError(
            tr(
                "Bitte den JSON-Schlüssel eines Dienstkontos hochladen.",
                "Please upload the JSON key of a service account.",
            )
        )
    try:
        _rsa_key(str(data["private_key"]).encode())
        project, email = str(data["project_id"]), str(data["client_email"])
    except (KeyError, StoreError, ValueError):
        raise StoreError(
            tr(
                "Im Schlüssel fehlt etwas (project_id, client_email, private_key).",
                "Something is missing in the key (project_id, client_email, private_key).",
            )
        ) from None
    return raw, {"project_id": project, "client_email": email}


def parse_turnstile(site_key: str, secret: str) -> tuple[bytes, dict[str, Any]]:
    site_key, secret = site_key.strip(), secret.strip()
    if not TURNSTILE_KEY.match(site_key) or not TURNSTILE_KEY.match(secret):
        raise StoreError(
            tr(
                "Site-Key und Secret-Key bitte aus dem Turnstile-Widget kopieren.",
                "Please copy the site key and the secret key from the Turnstile widget.",
            )
        )
    return secret.encode(), {"site_key": site_key}


def parse_fcm_app(fields: dict[str, str]) -> dict[str, str]:
    out = {k: fields.get(k, "").strip() for k in FCM_APP_FIELDS}
    for key, value in out.items():
        if value and not FCM_ID.match(value):
            raise StoreError(tr(f"{key} sieht nicht richtig aus.", f"{key} does not look right."))
    if not out["sender_id"]:
        raise StoreError(tr("Die Sender-ID fehlt.", "The sender ID is missing."))
    return out


def parse_google_services(raw: bytes, package: str = PACKAGE) -> dict[str, str]:
    """``google-services.json`` from the Firebase console: the project number and the
    Android app's id and API key. It lists every Android app of the project (bortle's
    too), so only ``package``'s entry counts."""
    try:
        data = json.loads(raw)
    except ValueError:
        raise StoreError(
            tr(
                "google-services.json ist keine JSON-Datei.",
                "google-services.json is no JSON file.",
            )
        ) from None
    root = cast(dict[str, Any], data) if isinstance(data, dict) else {}
    sender = str(_dict(root.get("project_info")).get("project_number", ""))
    for c in _list(root.get("client")):
        info = _dict(c.get("client_info"))
        if _dict(info.get("android_client_info")).get("package_name") != package:
            continue
        keys = _list(c.get("api_key"))
        key = keys[0].get("current_key", "") if keys else ""
        return {
            "project_id": str(_dict(root.get("project_info")).get("project_id", "")),
            "sender_id": sender,
            "android_app_id": str(info.get("mobilesdk_app_id", "")),
            "android_api_key": str(key),
        }
    raise StoreError(
        tr(
            f"In google-services.json fehlt die Android-App {package}.",
            f"The Android app {package} is missing in google-services.json.",
        )
    )


def parse_service_info(raw: bytes, package: str = PACKAGE) -> dict[str, str]:
    """``GoogleService-Info.plist`` of the iOS app ``package`` from the Firebase console."""
    try:
        data: object = plistlib.loads(raw)
    except (plistlib.InvalidFileException, ValueError, ExpatError):
        raise StoreError(
            tr(
                "GoogleService-Info.plist ist keine Plist-Datei.",
                "GoogleService-Info.plist is no plist file.",
            )
        ) from None
    info = _dict(data)
    if info.get("BUNDLE_ID") != package:
        raise StoreError(
            tr(
                f"GoogleService-Info.plist gehört nicht zur iOS-App {package}.",
                f"GoogleService-Info.plist does not belong to the iOS app {package}.",
            )
        )
    return {
        "project_id": str(info.get("PROJECT_ID", "")),
        "sender_id": str(info.get("GCM_SENDER_ID", "")),
        "ios_app_id": str(info.get("GOOGLE_APP_ID", "")),
        "ios_api_key": str(info.get("API_KEY", "")),
    }


def plist_package(raw: bytes) -> str:
    """The bundle id a GoogleService-Info.plist belongs to ("" when unreadable)."""
    try:
        return str(_dict(plistlib.loads(raw)).get("BUNDLE_ID", ""))
    except (plistlib.InvalidFileException, ValueError, ExpatError):
        return ""


def fcm_defines(app: OtherApp, ids: dict[str, Any] | None) -> dict[str, str]:
    """A further app's Firebase identifiers as its build's ``--dart-define`` names
    (``BORTLE_FCM_SENDER_ID`` …); public, like the files they come from."""
    out: dict[str, str] = {}
    for field_name in ("project_id", *FCM_APP_FIELDS):
        value = str((ids or {}).get(field_name, ""))
        if value and FCM_ID.match(value):
            out[f"{app.key.upper()}_FCM_{field_name.upper()}"] = value
    return out


def parse_github(token: str) -> tuple[bytes, dict[str, Any]]:
    """A read-only GitHub token: 5000 API requests an hour instead of 60 per address."""
    token = token.strip()
    if not GITHUB_TOKEN.match(token):
        raise StoreError(
            tr(
                "Das sieht nicht wie ein GitHub-Token aus (github_pat_… oder ghp_…).",
                "This does not look like a GitHub token (github_pat_… or ghp_…).",
            )
        )
    return token.encode(), {}


def github_token(vault: Vault) -> str | None:
    if not vault.has("github"):
        return None
    return vault.secret("github", "GitHub-API").decode()


def parse_review(login: str, password: str) -> tuple[bytes, dict[str, Any]]:
    """A demo account for the screenshot runs: login and password, as entered."""
    login = login.strip()
    if not 3 <= len(login) <= 254 or any(c in login for c in "\r\n\t "):
        raise StoreError(
            tr(
                "Bitte die Anmeldung des Demo-Kontos (E-Mail oder Name).",
                "Please enter the demo account's sign-in (email or name).",
            )
        )
    if not 1 <= len(password) <= 256 or any(c in password for c in "\r\n"):
        raise StoreError(
            tr("Bitte das Passwort des Demo-Kontos.", "Please enter the demo account's password.")
        )
    return json.dumps({"login": login, "password": password}).encode(), {"login": login}


def parse_codemagic(token: str) -> tuple[bytes, dict[str, Any]]:
    token = token.strip()
    if not TOKEN.match(token):
        raise StoreError(
            tr(
                "Das sieht nicht wie ein Codemagic-API-Token aus.",
                "This does not look like a Codemagic API token.",
            )
        )
    return token.encode(), {}


def parse_youtube(raw: bytes, redirect_uri: str) -> tuple[bytes, dict[str, Any]]:
    """Roadmap H5: the OAuth client (type web application) the owners connect their YouTube
    channels with; Google Cloud → APIs & Services → Credentials → Download JSON."""
    try:
        data = json.loads(raw)
    except ValueError:
        raise StoreError(_no_json()) from None
    web: object = cast(dict[str, Any], data).get("web") if isinstance(data, dict) else None
    if not isinstance(web, dict):
        raise StoreError(
            tr(
                "Das ist kein OAuth-Client vom Typ „Webanwendung“ (in der Datei fehlt „web“).",
                'This is no OAuth client of the type "Web application" ("web" is missing in '
                "the file).",
            )
        )
    client = cast(dict[str, Any], web)
    if not all(
        isinstance(client.get(k), str) and client[k] for k in ("client_id", "client_secret")
    ):
        raise StoreError(
            tr(
                "In der Datei fehlen client_id oder client_secret.",
                "client_id or client_secret is missing in the file.",
            )
        )
    uris: object = client.get("redirect_uris") or []
    if not isinstance(uris, list) or redirect_uri not in cast(list[object], uris):
        raise StoreError(
            tr(
                f"Beim OAuth-Client fehlt der autorisierte Weiterleitungs-URI {redirect_uri}. "
                "Bitte in Google Cloud eintragen und die JSON-Datei neu herunterladen.",
                f"The OAuth client lacks the authorised redirect URI {redirect_uri}. Please "
                "add it in Google Cloud and download the JSON file again.",
            )
        )
    return raw, {"client_id": client["client_id"], "project_id": client.get("project_id")}


# --- What the hub makes itself ---------------------------------------------------------


def make_android_upload(app: str = "allskyhub") -> tuple[bytes, dict[str, Any]]:
    """The upload key for Play App Signing: RSA 4096 in a PKCS#12 keystore, alias
    ``upload``, valid for 30 years (Play wants validity past 2033)."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=4096)
    name = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, f"{app} upload"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, app),
        ]
    )
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=30 * 365))
        .sign(key, hashes.SHA256())
    )
    password = _random.token_urlsafe(24)
    p12 = pkcs12.serialize_key_and_certificates(
        KEY_ALIAS.encode(),
        key,
        cert,
        None,
        serialization.BestAvailableEncryption(password.encode()),
    )
    secret = json.dumps({"p12": base64.b64encode(p12).decode(), "password": password})
    return secret.encode(), {
        "sha256": _fingerprint(cert, hashes.SHA256()),
        "sha1": _fingerprint(cert, hashes.SHA1()),  # noqa: S303 - Google still asks for it
        "valid_until": cert.not_valid_after_utc.date().isoformat(),
    }


def _fingerprint(cert: x509.Certificate, algorithm: hashes.HashAlgorithm) -> str:
    return ":".join(f"{b:02X}" for b in cert.fingerprint(algorithm))


def make_ios_certificate_key() -> tuple[bytes, dict[str, Any]]:
    """The private key Codemagic's ``fetch-signing-files --create`` makes the distribution
    certificate with (RSA 2048, PEM)."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    return pem, {}


# --- JSON web tokens -------------------------------------------------------------------


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _signing_input(header: dict[str, Any], claims: dict[str, Any]) -> bytes:
    parts = (json.dumps(x, separators=(",", ":")).encode() for x in (header, claims))
    return ".".join(_b64url(p) for p in parts).encode()


def _rsa_key(pem: bytes) -> rsa.RSAPrivateKey:
    try:
        key = serialization.load_pem_private_key(pem, password=None)
    except (ValueError, TypeError):
        raise StoreError("Schlüssel nicht lesbar.") from None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise StoreError("Kein RSA-Schlüssel.")
    return key


def jwt_rs256(pem: bytes, claims: dict[str, Any]) -> str:
    signing = _signing_input({"alg": "RS256", "typ": "JWT"}, claims)
    signature = _rsa_key(pem).sign(signing, padding.PKCS1v15(), hashes.SHA256())
    return f"{signing.decode()}.{_b64url(signature)}"


def jwt_es256(pem: bytes, key_id: str, claims: dict[str, Any]) -> str:
    key = serialization.load_pem_private_key(pem, password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise StoreError("Kein App-Store-Connect-Schlüssel.")
    signing = _signing_input({"alg": "ES256", "kid": key_id, "typ": "JWT"}, claims)
    r, s = decode_dss_signature(key.sign(signing, ec.ECDSA(hashes.SHA256())))
    return f"{signing.decode()}.{_b64url(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


# --- Results ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Step:
    title: str
    state: str  # ok, warn, fail
    text: str


@dataclass
class Report:
    steps: list[Step] = field(default_factory=lambda: list[Step]())

    def add(self, title: str, state: str, text: str) -> None:
        self.steps.append(Step(title, state, text))

    @property
    def ok(self) -> bool:
        return all(s.state != "fail" for s in self.steps)


def _message(r: httpx.Response) -> str:
    """The service's own error text (never an echo of what we sent)."""
    try:
        body: Any = r.json()
    except ValueError:
        return f"HTTP {r.status_code}"
    if isinstance(body, dict):
        b = cast(dict[str, Any], body)
        err: Any = b.get("error")
        if isinstance(err, dict):
            text = cast(dict[str, Any], err).get("message")
            if isinstance(text, str):
                return f"HTTP {r.status_code}: {text[:300]}"
        errors: Any = b.get("errors")
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            first = cast(dict[str, Any], errors[0])
            text = first.get("detail") or first.get("title")
            if isinstance(text, str):
                return f"HTTP {r.status_code}: {text[:300]}{_associated(first)}"
        for k in ("message", "detail", "error_description"):
            if isinstance(b.get(k), str):
                return f"HTTP {r.status_code}: {str(b[k])[:300]}"
    return f"HTTP {r.status_code}"


def _associated(error: dict[str, Any]) -> str:
    """What Apple lists behind "please check associated errors" (meta.associatedErrors:
    per resource, each with its own detail), e.g. the missing privacy answers."""
    found: list[str] = []
    for errors in _dict(_dict(error.get("meta")).get("associatedErrors")).values():
        for e in _list(errors):
            text = e.get("detail") or e.get("title")
            if isinstance(text, str) and text not in found:
                found.append(text)
    return f" – {' '.join(found)}"[:900] if found else ""


def _dict(body: Any) -> dict[str, Any]:
    return cast(dict[str, Any], body) if isinstance(body, dict) else {}


def _list_any(body: Any) -> list[Any]:
    return cast(list[Any], body) if isinstance(body, list) else []


def _list(body: Any) -> list[dict[str, Any]]:
    items = cast(list[Any], body) if isinstance(body, list) else []
    return [cast(dict[str, Any], x) for x in items if isinstance(x, dict)]


# --- The accounts ----------------------------------------------------------------------


# Google answers a commit with 400 and this parameter's name once changes to an app
# have to go to review by hand (Currywurst Test, 2026-11-30, after a rejection): the
# edit is then committed with it and sent from the Play Console.
NOT_SENT = "changesNotSentForReview"
SEND_BY_HAND = (
    "Google schickt diese Änderung nicht von selbst zur Prüfung: in der Play Console unter "
    "„Veröffentlichungsübersicht“ → „Änderungen zur Prüfung senden“."
)
# Without this parameter a commit cancels a review that is under way and sends everything
# in again. With it Google answers 400 instead, and the review goes on.
KEEP_REVIEW = {"changesInReviewBehavior": "ERROR_IF_IN_REVIEW"}
IN_REVIEW = (
    "Google prüft gerade noch eine Einreichung dieser App; sie läuft unverändert weiter. Sobald "
    "sie fertig ist, noch einmal drücken."
)
# The apps page knows a refused submission by this start of IN_REVIEW, and offers to put the
# new version in place of the one under review (``submit_play(replace=True)``).
STILL_REVIEWED = "Google prüft gerade noch eine Einreichung"
# The same for a new App Bundle; the apps page knows the build log by this text.
UPLOAD_WAITS = (
    "Google prüft gerade noch eine Einreichung dieser App; sie läuft unverändert weiter. Der "
    "neue Build ist deshalb nicht hochgeladen: nach der Prüfung noch einmal bauen."
)


def in_review(r: httpx.Response) -> bool:
    """Whether Google refused a commit with ``KEEP_REVIEW`` because of a running review."""
    return r.status_code == 400 and (
        "CHANGES_ALREADY_IN_REVIEW" in r.text or "already have changes in review" in r.text
    )


async def _commit(
    client: httpx.AsyncClient,
    edit: str,
    auth: dict[str, str],
    keep_review: bool = False,
    waits: str = IN_REVIEW,
) -> tuple[httpx.Response, bool]:
    """Commit an edit (``.../edits/<id>``); the answer and whether it waits to be sent
    to review in the Play Console (``NOT_SENT``). ``keep_review``: never cancel a review
    that is under way (``KEEP_REVIEW``); then a StoreError with the text ``waits``."""
    params = dict(KEEP_REVIEW) if keep_review else {}
    r = await client.post(f"{edit}:commit", params=params, headers=auth)
    by_hand = r.status_code == 400 and NOT_SENT in r.text
    if by_hand:
        r = await client.post(f"{edit}:commit", params={**params, NOT_SENT: "true"}, headers=auth)
    if keep_review and in_review(r):
        await client.delete(edit, headers=auth)
        raise StoreError(waits)
    return r, by_hand and r.status_code == 200


class Stores:
    """The vault plus the three services, for the admin page and the CLI."""

    def __init__(
        self,
        root: Path,
        repo: str,
        client: httpx.AsyncClient | None = None,
        release_dir: Path | None = None,
        release_out: Path | None = None,
    ) -> None:
        self.vault = Vault(root)
        self.repo = repo
        self._client = client
        # The hub writes only the request; the root helper answers in a folder of its own
        # that the hub can read but not change (no symlink tricks on root).
        self.release_dir = release_dir or root.parent / "android-release"
        self.release_out = release_out or RELEASE_OUT
        self.listing = LISTING
        self._listing_task: asyncio.Task[Report] | None = None
        self.jobs: dict[str, asyncio.Task[Report]] = {}  # background pushes (appstore.py)
        # Google expires an open edit when another one is opened for the app: every edit
        # here holds this lock, and the apps page's look at Play skips while it is held.
        self.play_edits = asyncio.Lock()
        self.screenshot_dir = root / "screenshots"
        # Google's universal APKs for the public download (/download/<app>.apk), next to
        # the vault, never in it: the folder is served.
        self.apk_dir = root.parent / "apk"
        # Codemagic's answer per build, briefly: an app card polls every ten seconds.
        self._cm_status: dict[str, tuple[float, str]] = {}

    @property
    def client(self) -> httpx.AsyncClient | None:
        """The client given for tests, else None (each call makes its own)."""
        return self._client

    def _http(self) -> httpx.AsyncClient:
        return self._client or httpx.AsyncClient(timeout=TIMEOUT)

    async def _close(self, client: httpx.AsyncClient) -> None:
        if client is not self._client:
            await client.aclose()

    # Google Play

    async def _play_token(self, client: httpx.AsyncClient) -> str:
        key = _dict(json.loads(self.vault.secret("play", "Google-Token")))
        now = int(time.time())
        assertion = jwt_rs256(
            str(key["private_key"]).encode(),
            {
                "iss": key["client_email"],
                "scope": PLAY_SCOPE,
                "aud": key["token_uri"],
                "iat": now,
                "exp": now + 3600,
            },
        )
        r = await client.post(
            str(key["token_uri"]),
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": assertion,
            },
        )
        if r.status_code != 200:
            raise StoreError(f"Google lehnt das Dienstkonto ab ({_message(r)}).")
        token = _dict(r.json()).get("access_token")
        if not isinstance(token, str):
            raise StoreError("Google gab kein Zugriffstoken zurück.")
        return token

    async def _check_play(self, client: httpx.AsyncClient, report: Report) -> None:
        title = TITLES["play"]
        if not self.vault.has("play"):
            report.add(title, "warn", "Noch nicht hochgeladen.")
            return
        try:
            token = await self._play_token(client)
        except StoreError as exc:
            report.add(title, "fail", str(exc))
            return
        auth = {"Authorization": f"Bearer {token}"}
        async with self.play_edits:
            r = await client.post(f"{PLAY}/applications/{PACKAGE}/edits", headers=auth)
            if r.status_code == 200:
                edit = _dict(r.json()).get("id")
                if isinstance(edit, str):
                    await client.delete(f"{PLAY}/applications/{PACKAGE}/edits/{edit}", headers=auth)
        if r.status_code == 200:
            report.add(title, "ok", f"Zugriff auf {PACKAGE} in der Play Console.")
        elif r.status_code == 404:
            report.add(
                title,
                "warn",
                "Angemeldet, aber Google kennt die App über die Schnittstelle noch nicht: das "
                "erste App Bundle einmal von Hand in der Play Console hochladen (Interner "
                "Test). Danach lädt der Server selbst hoch.",
            )
        elif r.status_code in (401, 403):
            report.add(
                title,
                "fail",
                "Angemeldet, aber ohne Rechte an der App: in der Play Console unter Nutzer "
                "und Berechtigungen das Dienstkonto einladen und Releases erlauben "
                f"({_message(r)}).",
            )
        else:
            report.add(title, "fail", _message(r))

    # App Store Connect

    def asc_auth(self) -> dict[str, str]:
        meta = self.vault.meta("asc") or {}
        now = int(time.time())
        token = jwt_es256(
            self.vault.secret("asc", "App-Store-Connect-Token"),
            str(meta["key_id"]),
            {"iss": meta["issuer_id"], "iat": now, "exp": now + 1200, "aud": "appstoreconnect-v1"},
        )
        return {"Authorization": f"Bearer {token}"}

    async def _check_asc(
        self,
        client: httpx.AsyncClient,
        report: Report,
        package: str = PACKAGE,
        name: str = APP_NAME,
        capabilities: tuple[str, ...] = ("PUSH_NOTIFICATIONS",),
    ) -> None:
        title = TITLES["asc"]
        if not self.vault.has("asc"):
            report.add(title, "warn", "Noch nicht hochgeladen.")
            return
        auth = self.asc_auth()
        r = await client.get(
            f"{ASC}/bundleIds", params={"filter[identifier]": package}, headers=auth
        )
        if r.status_code != 200:
            report.add(title, "fail", f"Apple lehnt den Schlüssel ab ({_message(r)}).")
            return
        found = [
            b for b in _list(_dict(r.json()).get("data"))
            if _dict(b.get("attributes")).get("identifier") == package
        ]  # fmt: skip
        if found:
            report.add("Bundle-ID", "ok", f"{package} ist bei Apple registriert.")
            await self._capabilities(
                client, report, auth, str(found[0]["id"]), package, capabilities
            )
        else:
            body = {
                "data": {
                    "type": "bundleIds",
                    "attributes": {"identifier": package, "name": name, "platform": "IOS"},
                }
            }
            r = await client.post(f"{ASC}/bundleIds", json=body, headers=auth)
            if r.status_code != 201:
                report.add("Bundle-ID", "fail", f"Anlegen ging nicht ({_message(r)}).")
                return
            report.add("Bundle-ID", "ok", f"{package} bei Apple angelegt.")
            created = _dict(_dict(r.json()).get("data")).get("id")
            if isinstance(created, str):
                await self._capabilities(client, report, auth, created, package, capabilities)
        r = await client.get(f"{ASC}/apps", params={"filter[bundleId]": package}, headers=auth)
        if r.status_code == 200 and _list(_dict(r.json()).get("data")):
            report.add(title, "ok", "Die App ist in App Store Connect angelegt.")
        elif r.status_code == 200:
            report.add(
                title,
                "warn",
                "Schlüssel gilt. Die App selbst kann nur von Hand angelegt werden: App Store "
                f"Connect → Apps → + → Neue App, Bundle-ID {package}, Name {name}.",
            )
        else:
            report.add(title, "fail", _message(r))

    async def _capabilities(
        self,
        client: httpx.AsyncClient,
        report: Report,
        auth: dict[str, str],
        bundle_id: str,
        package: str,
        wanted: tuple[str, ...],
    ) -> None:
        """The bundle id's capabilities: push (stage 5), and for an app with App Links
        Associated Domains (its entitlements name them; without the capability the
        profile does not match and the build fails). Switching one on makes the App Store
        provisioning profiles outdated: they are deleted, so the next release build
        (fetch-signing-files --create) makes a new one with it."""
        r = await client.get(f"{ASC}/bundleIds/{bundle_id}/bundleIdCapabilities", headers=auth)
        if r.status_code != 200:
            for kind in wanted:
                report.add(CAPABILITIES[kind], "warn", f"Nicht prüfbar ({_message(r)}).")
            return
        have = {
            _dict(c.get("attributes")).get("capabilityType")
            for c in _list(_dict(r.json()).get("data"))
        }
        switched: list[str] = []
        for kind in wanted:
            if kind in have:
                report.add(CAPABILITIES[kind], "ok", f"Für {package} eingeschaltet.")
                continue
            body = {
                "data": {
                    "type": "bundleIdCapabilities",
                    "attributes": {"capabilityType": kind},
                    "relationships": {"bundleId": {"data": {"type": "bundleIds", "id": bundle_id}}},
                }
            }
            r = await client.post(f"{ASC}/bundleIdCapabilities", json=body, headers=auth)
            if r.status_code != 201:
                report.add(CAPABILITIES[kind], "fail", f"Einschalten ging nicht ({_message(r)}).")
                continue
            switched.append(kind)
        if not switched:
            return
        r = await client.get(f"{ASC}/bundleIds/{bundle_id}/profiles", headers=auth)
        stale = [str(p["id"]) for p in _list(_dict(r.json()).get("data"))] if r.is_success else []
        for profile in stale:
            await client.delete(f"{ASC}/profiles/{profile}", headers=auth)
        for kind in switched:
            report.add(
                CAPABILITIES[kind],
                "ok",
                f"Für {package} eingeschaltet; {len(stale)} alte Profile gelöscht, der nächste "
                "iOS-Build legt ein neues an.",
            )

    # Codemagic

    def _cm_auth(self, purpose: str) -> dict[str, str]:
        return {"x-auth-token": self.vault.secret("codemagic", purpose).decode()}

    async def _cm_app(
        self,
        client: httpx.AsyncClient,
        report: Report,
        name: str = APP_NAME,
        repo: str | None = None,
        private: bool = False,
    ) -> str | None:
        """The Codemagic app of the repository: the one there, or added now. A private
        repository is never added here: added by its address, Codemagic cannot read it
        (Currywurst Test, 2026-10-30: "Invalid username or token"); it has to come through
        Codemagic's GitHub integration, and is then found by its name."""
        auth = self._cm_auth("Codemagic-App")
        r = await client.get(f"{CODEMAGIC}/user/apps", params={"page_size": 100}, headers=auth)
        if r.status_code != 200:
            report.add(
                TITLES["codemagic"], "fail", f"Codemagic lehnt das Token ab ({_message(r)})."
            )
            return None
        for app in _list(_dict(r.json()).get("data")):
            if app.get("name") == name and not app.get("archived"):
                app_id = str(app["id"])
                report.add(TITLES["codemagic"], "ok", "Die App ist in Codemagic vorhanden.")
                return app_id
        if private:
            report.add(
                TITLES["codemagic"],
                "fail",
                f"{repo} ist privat; Codemagic liest es nur über seine GitHub-Integration. In "
                f"GitHub der Codemagic-App Zugriff auf {repo} geben, dann in Codemagic "
                f"„Add application“ → GitHub → {repo} (Name {name} lassen), danach hier "
                "noch einmal einrichten.",
            )
            return None
        body: dict[str, Any] = {"repositoryUrl": f"https://github.com/{repo or self.repo}.git"}
        r = await client.get(f"{CODEMAGIC}/user/teams", headers=auth)
        teams = _list(_dict(r.json()).get("data")) if r.status_code == 200 else []
        if len(teams) == 1:
            body["teamId"] = teams[0]["id"]
        r = await client.post(f"{CODEMAGIC_V1}/apps", json=body, headers=auth)
        app_id = _dict(r.json()).get("_id") if r.status_code in (200, 201) else None
        if not isinstance(app_id, str):
            report.add(TITLES["codemagic"], "fail", f"App anlegen ging nicht ({_message(r)}).")
            return None
        where = f" im Team {teams[0].get('name')}" if len(teams) == 1 else ""
        report.add(TITLES["codemagic"], "ok", f"Die App in Codemagic angelegt{where}.")
        return app_id

    def _variables(self) -> dict[str, str]:
        """The build secrets for codemagic.yaml, as far as they are there."""
        out: dict[str, str] = {}
        meta = self.vault.meta("asc")
        if meta is not None:
            out["APP_STORE_CONNECT_PRIVATE_KEY"] = self.vault.secret(
                "asc", "Codemagic-Gruppe"
            ).decode()
            out["APP_STORE_CONNECT_KEY_IDENTIFIER"] = str(meta["key_id"])
            out["APP_STORE_CONNECT_ISSUER_ID"] = str(meta["issuer_id"])
        out["CERTIFICATE_PRIVATE_KEY"] = self.vault.secret(
            "ios_certificate", "Codemagic-Gruppe"
        ).decode()
        return out

    async def _cm_group(
        self,
        client: httpx.AsyncClient,
        app_id: str,
        report: Report,
        name: str = GROUP,
        public: dict[str, str] | None = None,
        secure: dict[str, str] | None = None,
    ) -> None:
        """The group's secure variables (the store keys, or ``secure``), plus ``public``
        ones in plain sight (a further app's Firebase identifiers for its --dart-define)."""
        auth = self._cm_auth("Codemagic-Gruppe")
        title = f"Codemagic-Gruppe {name}"
        r = await client.get(
            f"{CODEMAGIC}/apps/{app_id}/variable-groups", params={"page_size": 100}, headers=auth
        )
        if r.status_code != 200:
            report.add(title, "fail", _message(r))
            return
        group = next(
            (g["id"] for g in _list(_dict(r.json()).get("data")) if g.get("name") == name), None
        )
        if group is None:
            r = await client.post(
                f"{CODEMAGIC}/apps/{app_id}/variable-groups", json={"name": name}, headers=auth
            )
            group = _dict(_dict(r.json()).get("data")).get("id") if r.status_code < 300 else None
            if not isinstance(group, str):
                report.add(title, "fail", f"Anlegen ging nicht ({_message(r)}).")
                return
        r = await client.get(
            f"{CODEMAGIC}/variable-groups/{group}/variables",
            params={"page_size": 100},
            headers=auth,
        )
        if r.status_code != 200:
            report.add(title, "fail", _message(r))
            return
        there = {str(v["name"]): str(v["id"]) for v in _list(_dict(r.json()).get("data"))}
        variables = self._variables() if secure is None else secure
        for name in sorted(OBSOLETE & there.keys()):  # Android keys stay on the hub now
            r = await client.delete(
                f"{CODEMAGIC}/variable-groups/{group}/variables/{there.pop(name)}", headers=auth
            )
            if r.status_code >= 300 and r.status_code != 404:
                report.add(title, "fail", f"{name} entfernen: {_message(r)}")
                return
        new = [{"name": k, "value": v} for k, v in variables.items() if k not in there]
        for name, value in variables.items():
            if name in there:
                r = await client.patch(
                    f"{CODEMAGIC}/variable-groups/{group}/variables/{there[name]}",
                    json={"value": value, "secure": True},
                    headers=auth,
                )
                if r.status_code >= 300:
                    report.add(title, "fail", f"{name}: {_message(r)}")
                    return
        if new:
            r = await client.post(
                f"{CODEMAGIC}/variable-groups/{group}/variables",
                json={"secure": True, "variables": new},
                headers=auth,
            )
            if r.status_code >= 300:
                report.add(title, "fail", _message(r))
                return
        public = public or {}
        for name, value in public.items():
            if name in there:
                r = await client.patch(
                    f"{CODEMAGIC}/variable-groups/{group}/variables/{there[name]}",
                    json={"value": value, "secure": False},
                    headers=auth,
                )
                if r.status_code >= 300:
                    report.add(title, "fail", f"{name}: {_message(r)}")
                    return
        plain = [{"name": k, "value": v} for k, v in public.items() if k not in there]
        if plain:
            r = await client.post(
                f"{CODEMAGIC}/variable-groups/{group}/variables",
                json={"secure": False, "variables": plain},
                headers=auth,
            )
            if r.status_code >= 300:
                report.add(title, "fail", _message(r))
                return
        text = f"{len(variables)} geheime Variablen hinterlegt: {', '.join(variables)}."
        if public:
            text += f" Dazu öffentlich: {', '.join(public)}."
        report.add(title, "ok", text)

    # The whole round

    def ensure_keys(self, report: Report, by: str) -> None:
        for kind, make in (
            ("android_upload", make_android_upload),
            ("ios_certificate", make_ios_certificate_key),
        ):
            if self.vault.has(kind):
                continue
            secret, meta = make()
            self.vault.put(kind, secret, meta, by)
            report.add(TITLES[kind], "ok", "Neu erzeugt.")

    async def setup(self, by: str) -> Report:
        """Check every account and set up what the API can set up."""
        report = Report()
        self.ensure_keys(report, by)
        client = self._http()
        try:
            for check in (self._check_play, self._check_asc):
                try:
                    await check(client, report)
                except httpx.HTTPError as exc:
                    report.add("Verbindung", "fail", f"{type(exc).__name__}")
            if not self.vault.has("codemagic"):
                report.add(TITLES["codemagic"], "warn", "Noch nicht hochgeladen.")
                return report
            try:
                app_id = await self._cm_app(client, report)
                if app_id:
                    self.vault.update_meta("codemagic", app_id=app_id)
                    await self._cm_group(client, app_id, report)
            except httpx.HTTPError as exc:
                report.add("Codemagic", "fail", f"{type(exc).__name__}")
        finally:
            await self._close(client)
        return report

    async def setup_other(self, app: OtherApp, by: str) -> Report:
        """Like ``setup`` for a further iOS app, with the same Apple key, Codemagic token
        and distribution certificate (Apple allows only a few per team)."""
        report = Report()
        if not self.vault.has("ios_certificate"):
            secret, meta = make_ios_certificate_key()
            self.vault.put("ios_certificate", secret, meta, by)
            report.add(TITLES["ios_certificate"], "ok", "Neu erzeugt.")
        if not self.vault.has(app.android_upload):
            secret, meta = make_android_upload(app.title)
            self.vault.put(app.android_upload, secret, meta, by)
            report.add(TITLES[app.android_upload], "ok", "Neu erzeugt.")
        client = self._http()
        try:
            capabilities = app.capabilities
            try:
                capabilities = await self._repo_checks(client, report, app)
            except httpx.HTTPError as exc:  # GitHub away: Apple is still checked
                report.add(
                    GITHUB_ACCESS, "warn", f"GitHub nicht erreichbar ({type(exc).__name__})."
                )
            try:
                await self._check_asc(client, report, app.package, app.name, capabilities)
            except httpx.HTTPError as exc:
                report.add("Verbindung", "fail", f"{type(exc).__name__}")
            if not self.vault.has("codemagic"):
                report.add(TITLES["codemagic"], "warn", "Noch nicht hochgeladen.")
                return report
            try:
                app_id = await self._cm_app(
                    client, report, app.codemagic_name, app.repo, app.private
                )
                if app_id:
                    self.vault.update_meta("codemagic", **{f"{app.key}_app_id": app_id})
                    public = fcm_defines(app, self.vault.read_json(app.fcm_file))
                    await self._cm_group(client, app_id, report, app.group, public)
                    await self._screenshot_group(client, app_id, report, app)
            except httpx.HTTPError as exc:
                report.add("Codemagic", "fail", f"{type(exc).__name__}")
        finally:
            await self._close(client)
        return report

    async def _screenshot_group(
        self, client: httpx.AsyncClient, app_id: str, report: Report, app: OtherApp
    ) -> None:
        """The demo account for the screenshot runs, in a group of its own: the store
        keys stay out of the run that signs in with it."""
        if not app.review_vars:
            return
        if not self.vault.has(app.review):
            report.add(
                TITLES[app.review],
                "warn",
                "Noch nicht eingetragen (Karte → Mehr → Demo-Konto für Screenshots); ohne "
                "es bricht „Screenshots erzeugen“ ab.",
            )
            return
        account = _dict(json.loads(self.vault.secret(app.review, "Codemagic-Gruppe")))
        login_var, password_var = app.review_vars
        secure = {login_var: str(account["login"]), password_var: str(account["password"])}
        await self._cm_group(client, app_id, report, app.screenshot_group, secure=secure)

    async def _repo_checks(
        self, client: httpx.AsyncClient, report: Report, app: OtherApp
    ) -> tuple[str, ...]:
        """What setup can know from the repository before a build fails on it: for a private
        one whether the hub's GitHub token reads it (the server's Android build clones with
        it), and the capabilities its iOS entitlements need. Returns the capabilities."""
        headers = github_headers(None)
        if app.private:
            token = github_token(self.vault)
            if token is None:
                report.add(
                    GITHUB_ACCESS,
                    "fail",
                    f"{app.repo} ist privat: erst unter Version ein GitHub-Token mit Lesezugriff "
                    "darauf hinterlegen.",
                )
                return app.capabilities
            headers = github_headers(token)
            r = await client.get(f"{GITHUB_API}/repos/{app.repo}", headers=headers)
            if r.status_code != 200:
                report.add(
                    GITHUB_ACCESS,
                    "fail",
                    f"Das GitHub-Token liest {app.repo} nicht ({r.status_code}). In GitHub → "
                    "Settings → Developer settings → Fine-grained tokens beim Token des Hubs "
                    f"unter „Repository access“ {app.repo} hinzufügen, Contents: Read-only.",
                )
                return app.capabilities
            report.add(GITHUB_ACCESS, "ok", f"Das GitHub-Token liest {app.repo}.")
        try:
            r = await client.get(
                f"{GITHUB_API}/repos/{app.repo}/contents/{app.entitlements}",
                params={"ref": "main"},
                headers={**headers, "Accept": "application/vnd.github.raw"},
            )
        except httpx.HTTPError as exc:  # access was checked; no second "GitHub-Zugriff"
            report.add(
                "Fähigkeiten",
                "warn",
                f"{app.entitlements} nicht ladbar ({type(exc).__name__}); "
                "nur die Grundausstattung.",
            )
            return app.capabilities
        if r.status_code == 404:  # no entitlements (an Expo app makes them on its build)
            return app.capabilities
        try:
            if r.status_code != 200:
                raise ValueError(r.status_code)
            keys = _dict(plistlib.loads(r.content)).keys()
        except (plistlib.InvalidFileException, ValueError, ExpatError) as exc:
            report.add(
                "Fähigkeiten",
                "warn",
                f"{app.entitlements} nicht lesbar ({exc}); nur die Grundausstattung.",
            )
            return app.capabilities
        named = [ENTITLEMENT_CAPABILITIES[k] for k in keys if k in ENTITLEMENT_CAPABILITIES]
        return tuple(dict.fromkeys([*app.capabilities, *named]))

    async def last_ios_build(self, app: OtherApp | None = None) -> str | None:
        """When Codemagic started the app's newest finished iOS release build (its own
        record, also for builds started there): what TestFlight has is main as of then."""
        app_id = (
            self.other_app_id(app) if app else (self.vault.meta("codemagic") or {}).get("app_id")
        )
        if not isinstance(app_id, str) or not self.vault.has("codemagic"):
            return None
        workflow = app.workflow if app else WORKFLOWS["ios"]
        client = self._http()
        try:
            r = await client.get(
                f"{CODEMAGIC_V1}/builds",
                params={"appId": app_id},
                headers=self._cm_auth("Build-Liste"),
            )
        finally:
            await self._close(client)
        if r.status_code != 200:
            raise StoreError(f"Codemagic: {_message(r)}")
        builds = _list(_dict(r.json()).get("builds"))
        # A codemagic.yaml workflow is named in fileWorkflowId; workflowId is then
        # Codemagic's own id (2026-10-29: allskyhub and bortle stayed "unbekannt").
        started = [
            str(b.get("startedAt", ""))
            for b in builds
            if workflow in (b.get("fileWorkflowId"), b.get("workflowId"))
            and b.get("status") == "finished"
        ]
        if not any(started):
            seen = {(b.get("fileWorkflowId"), b.get("workflowId"), b.get("status")) for b in builds}
            log.info("no finished %s build of %s at Codemagic: %s", workflow, app_id, sorted(
                seen, key=str)[:20])  # fmt: skip
        return max((s for s in started if s), default=None)

    def other_app_id(self, app: OtherApp) -> str | None:
        value = (self.vault.meta("codemagic") or {}).get(f"{app.key}_app_id")
        return value if isinstance(value, str) else None

    async def build(
        self,
        platform: str,
        by: str,
        branch: str = "main",
        app: OtherApp | None = None,
        version: str | None = None,
    ) -> str:
        """Start a release build; the build id (Codemagic's, or "local"). ``version``
        (iOS) goes to Codemagic as APP_VERSION, the build's version instead of the
        repository's (appstore.choose_version)."""
        if app is not None and not app.stores:
            raise StoreError(_test_apk_only(app))
        if platform == "screenshots" and app is not None and not app.screenshots:
            raise StoreError(
                tr(
                    "Diese App macht noch keine Screenshots bei Codemagic.",
                    "This app takes no screenshots at Codemagic yet.",
                )
            )
        if platform == "android":
            # The version iOS got automatically, so Google shows the same one.
            # Imported here: appstore imports this module.
            from allskyhub_server.admin import appstore

            # Not for a TV app: Planetarino's Gradle build takes main's.
            if version is None and not (app and app.tv):
                version = appstore.automatic(self, app)
            self.request_android(by, app, version)
            return "local"
        meta = self.vault.meta("codemagic") or {}
        app_id = self.other_app_id(app) if app else meta.get("app_id")
        if not isinstance(app_id, str):
            raise StoreError(_set_up_first())
        if platform == "screenshots":
            workflow = SCREENSHOT_WORKFLOW
        elif platform in ("tvos", "tvos-check"):
            workflow = (app.tvos_release if platform == "tvos" else app.tvos_check) if app else ""
            if not workflow:
                raise StoreError(tr("Diese App gibt es nicht für Apple TV.",
                                    "This app does not exist for Apple TV."))  # fmt: skip
        else:
            workflow = app.workflow if app else WORKFLOWS[platform]
        client = self._http()
        try:
            r = await client.post(
                f"{CODEMAGIC}/apps/{app_id}/builds",
                json={"workflow_id": workflow, "branch": branch}
                | ({"environment": {"variables": {"APP_VERSION": version}}} if version else {}),
                headers=self._cm_auth(f"Build {platform}"),
            )
        except httpx.HTTPError as exc:
            raise StoreError(
                tr(
                    f"Codemagic nicht erreichbar ({type(exc).__name__}).",
                    f"Codemagic cannot be reached ({type(exc).__name__}).",
                )
            ) from None
        finally:
            await self._close(client)
        build_id = _dict(_dict(r.json()).get("data")).get("id") if r.status_code < 300 else None
        if not isinstance(build_id, str):
            raise StoreError(
                tr(
                    f"Codemagic startet den Build nicht ({_message(r)}).",
                    f"Codemagic does not start the build ({_message(r)}).",
                )
            )
        self.vault.add_build(
            {"id": build_id, "app_id": app_id, "platform": platform, "at": _now(), "by": by}
            | ({"app": app.key} if app else {})
            | ({"version": version} if version else {})
        )
        return build_id

    async def recent_builds(self, limit: int = 3) -> list[dict[str, Any]]:
        """The last builds started here, with Codemagic's current status."""
        builds = self.vault.builds()[:limit]
        seen: set[str] = set()
        for i, b in enumerate(builds):
            key = str(b.get("app", ""))
            if b.get("id") != "local" or key in seen:
                continue
            seen.add(key)  # only an app's newest local build has a state; older ones are done
            builds[i] = {**b, "status": self.android_job(OTHER_APPS.get(key)).state}
        if not self.vault.has("codemagic"):
            return builds
        client = self._http()
        out: list[dict[str, Any]] = []
        try:
            auth = self._cm_auth("Build-Status")
            for b in builds:
                if b.get("id") == "local":
                    out.append(b)
                    continue
                build_id = str(b["id"])
                cached = self._cm_status.get(build_id)
                if cached is not None and (
                    cached[1] in CM_OVER or time.monotonic() - cached[0] < CM_STATUS_TTL
                ):
                    out.append({**b, "status": cached[1]})
                    continue
                status = "unbekannt"
                try:
                    r = await client.get(f"{CODEMAGIC}/builds/{build_id}", headers=auth)
                    if r.status_code == 200:
                        status = str(_dict(_dict(r.json()).get("data")).get("status", status))
                        self._cm_status[build_id] = (time.monotonic(), status)
                except (httpx.HTTPError, ValueError):
                    # ValueError: an empty 200 for a build of a deleted app (Vinventory,
                    # 2026-10-29), which took the whole apps page down.
                    pass
                out.append({**b, "status": status})
        finally:
            await self._close(client)
        return out

    async def check_file(self, app: OtherApp, name: str) -> bytes:
        """A file (CHECK_FILES) of the newest Apple TV check started here."""
        build = next(
            (b for b in self.vault.builds()
             if b.get("platform") == "tvos-check" and b.get("app") == app.key),
            None,
        )  # fmt: skip
        if name not in CHECK_FILES or build is None or not self.vault.has("codemagic"):
            raise StoreError(tr("Noch kein Apple-TV-Check.", "No Apple TV check yet."))
        client = self._http()
        try:
            auth = self._cm_auth("Apple-TV-Check")
            r = await client.get(f"{CODEMAGIC_V1}/builds/{build['id']}", headers=auth)
            if r.status_code != 200:
                raise StoreError(f"Codemagic: {_message(r)}")
            url = next(
                (str(a.get("url", ""))
                 for a in _list(_dict(_dict(r.json()).get("build")).get("artefacts"))
                 if str(a.get("name", "")).rsplit("/", 1)[-1] == name),
                "",
            )  # fmt: skip
            if not url.startswith(f"{CODEMAGIC_V1}/"):
                raise StoreError(
                    tr(
                        f"Der letzte Check hat {name} nicht abgelegt.",
                        f"The last check left no {name}.",
                    )
                )
            r = await _artefact(client, url, auth)
        except (httpx.HTTPError, ValueError) as exc:
            raise StoreError(
                tr(
                    f"Codemagic nicht erreichbar ({type(exc).__name__}).",
                    f"Codemagic cannot be reached ({type(exc).__name__}).",
                )
            ) from None
        finally:
            await self._close(client)
        if r.status_code != 200 or len(r.content) > CHECK_MAX_BYTES:
            raise StoreError(
                tr(
                    f"{name} ist nicht ladbar ({r.status_code}).",
                    f"{name} cannot be loaded ({r.status_code}).",
                )
            )
        return r.content

    def generated_dir(self, key: str) -> Path:
        """The screenshots an app made at Codemagic: ``<store>/<locale>/NN-name.png``."""
        return self.vault.root / "generated" / key

    async def take_screenshots(self, app: OtherApp | None = None) -> Report:
        """The newest finished store-screenshots build's pictures into ``generated_dir``,
        checked like an upload: PNG, the App Store's iPhone size, Play's proportions."""
        report = Report()
        key = app.key if app else "allskyhub"
        meta = self.vault.meta("codemagic") or {}
        app_id = self.other_app_id(app) if app else meta.get("app_id")
        if not isinstance(app_id, str) or not self.vault.has("codemagic"):
            report.add("Screenshots", "fail", "Erst „Einrichten“, dann Screenshots erzeugen.")
            return report
        client = self._http()
        try:
            auth = self._cm_auth("Screenshots")
            r = await client.get(f"{CODEMAGIC_V1}/builds", params={"appId": app_id}, headers=auth)
            if r.status_code != 200:
                raise StoreError(f"Codemagic: {_message(r)}")
            done = [
                b
                for b in _list(_dict(r.json()).get("builds"))
                if SCREENSHOT_WORKFLOW in (b.get("fileWorkflowId"), b.get("workflowId"))
                and b.get("status") == "finished"
            ]
            if not done:
                raise StoreError("Noch kein fertiger Lauf „Screenshots erzeugen“ bei Codemagic.")
            build = max(done, key=lambda b: str(b.get("startedAt", "")))
            artefacts = _list(build.get("artefacts"))
            if not artefacts and build.get("_id"):
                r = await client.get(f"{CODEMAGIC_V1}/builds/{build['_id']}", headers=auth)
                if r.status_code == 200:
                    artefacts = _list(_dict(_dict(r.json()).get("build")).get("artefacts"))
            found: dict[str, dict[str, list[tuple[str, bytes]]]] = {}
            for a in artefacts:
                m = SHOT_NAME.fullmatch(str(a.get("name", "")))
                url = str(a.get("url", ""))
                if m is None or not url.startswith(("https://api.codemagic.io/", CODEMAGIC_V1)):
                    continue
                store, locale, name = m.groups()
                r = await _artefact(client, url, auth)
                if r.status_code != 200 or len(r.content) > SHOT_MAX_BYTES:
                    raise StoreError(f"{a.get('name')}: nicht ladbar ({r.status_code}).")
                size, suffix = image_size(r.content)
                if suffix != ".png" or size is None:
                    raise StoreError(f"{a.get('name')}: kein PNG.")
                short, long = sorted(size)
                fits = (
                    size == IPHONE_SHOT
                    if store == "appstore"
                    else short >= 320 and long <= 3840 and long <= 2 * short
                )
                if not fits:
                    raise StoreError(f"{a.get('name')}: {size[0]} x {size[1]} passt nicht.")
                found.setdefault(store, {}).setdefault(locale, []).append((name, r.content))
        except StoreError as exc:
            report.add("Screenshots", "fail", str(exc))
            return report
        except httpx.HTTPError as exc:
            report.add("Screenshots", "fail", f"Codemagic nicht erreichbar ({type(exc).__name__}).")
            return report
        finally:
            await self._close(client)
        if not found:
            report.add("Screenshots", "fail", "Der letzte Lauf hat keine Screenshots abgelegt.")
            return report
        started = str(build.get("startedAt", ""))[:16].replace("T", " ")
        for store, locales in found.items():
            folder = self.generated_dir(key) / store
            shutil.rmtree(folder, ignore_errors=True)
            for locale, shots in locales.items():
                (folder / locale).mkdir(mode=0o700, parents=True, exist_ok=True)
                for name, data in sorted(shots)[: SHOTS_MAX[store]]:
                    (folder / locale / f"{name}.png").write_bytes(data)
            counts = ", ".join(
                f"{loc}: {min(len(v), SHOTS_MAX[store])}" for loc, v in sorted(locales.items())
            )
            title = "App Store" if store == "appstore" else "Google Play"
            report.add(
                f"Screenshots {title}",
                "ok",
                f"{counts} (Lauf vom {started} UTC).",
            )
        report.add(
            "Danach",
            "ok",
            "Sie gehen mit dem nächsten „App Store übertragen“ und „Play-Eintrag übertragen“ raus.",
        )
        return report

    # Android on the hub's server

    def request_android(
        self, by: str, app: OtherApp | None = None, version: str | None = None
    ) -> None:
        """Leave a request for the root helper (allskyhub-android-release.path); for a
        further app its first line is ``app=<key>``. One build at a time. ``version``
        (a line ``version=x.y.z``) is the hub's automatic one (appstore.automatic); the
        script takes it only above the repository's."""
        if app is not None and not app.stores:
            # The build script knows no store build of it and would build allskyhub's.
            raise StoreError(_test_apk_only(app))
        if not self.vault.has(app.android_upload if app else "android_upload"):
            raise StoreError(_set_up_first())
        if self.android_busy():
            raise StoreError(_android_busy())
        self.release_dir.mkdir(mode=0o750, parents=True, exist_ok=True)
        valid = version is not None and re.fullmatch(r"\d{1,4}\.\d{1,4}\.\d{1,4}", version)
        (self.release_dir / "request").write_text(
            (f"app={app.key}\n" if app else "")
            + (f"version={version}\n" if valid else "")
            + f"{by}\n"
        )
        self.vault.add_build(
            {"id": "local", "platform": "android", "at": _now(), "by": by}
            | ({"app": app.key} if app else {})
        )
        log.info("android release of %s requested by %s", app.key if app else "allskyhub", by)

    def request_test_apk(self, by: str, app: OtherApp) -> None:
        """Leave a request for the app's test APK (first line ``app=<key>-test``)."""
        if not app.test_apk:
            raise StoreError(
                tr("Für diese App gibt es keine Test-APK.", "This app has no test APK.")
            )
        if self.android_busy():
            raise StoreError(_android_busy())
        self.release_dir.mkdir(mode=0o750, parents=True, exist_ok=True)
        (self.release_dir / "request").write_text(f"app={app.key}-test\n{by}\n")
        log.info("test apk of %s requested by %s", app.key, by)

    def android_busy(self) -> bool:
        return bool(self.android_building())

    def android_building(self) -> str:
        """What the server builds right now ("bortle", "Vinventory: Test-APK"), or "".
        The cards name it where the build buttons are missing (Benjamin, 2026-11-05)."""
        for app in (None, *OTHER_APPS.values()):
            if self.android_job(app).busy:
                return app.title if app else "allskyhub"
        for app in OTHER_APPS.values():
            if app.test_apk and self.test_job(app).busy:
                return f"{app.title}: Test-APK"
        return ""

    def _release_out(self, app: OtherApp | None) -> Path:
        """Where the root helper answers for the app (deploy/android: release-<key>)."""
        return self.release_out if app is None else self.release_out.with_name(f"release-{app.key}")

    def _requested(self) -> str | None:
        """The build a waiting request names: "allskyhub", a further app's key,
        "<key>-test" for its test APK, or None."""
        try:
            first = (self.release_dir / "request").read_text().split("\n", 1)[0]
        except OSError:
            return None
        key = first.removeprefix("app=")
        tests = {f"{a.key}-test" for a in OTHER_APPS.values() if a.test_apk}
        known = first.startswith("app=") and (key in OTHER_APPS or key in tests)
        return key if known else "allskyhub"

    def android_job(self, app: OtherApp | None = None) -> AndroidJob:
        name = app.key if app else "allskyhub"
        return self._job(self._release_out(app), name, rf"{name}-\d+\.aab")

    def test_job(self, app: OtherApp) -> AndroidJob:
        """The app's test APK (deploy/android answers in release-<key>-test)."""
        out = self.release_out.with_name(f"release-{app.key}-test")
        return self._job(out, f"{app.key}-test", rf"{app.key}-test-\d+\.apk")

    def test_apk(self, key: str) -> Path | None:
        """The newest test APK for ``<key>-test``, for /download/<key>-test.apk."""
        app = OTHER_APPS.get(key.removesuffix("-test"))
        if app is None or not app.test_apk or not key.endswith("-test"):
            return None
        latest = self.test_job(app).latest
        return self.release_out.with_name(f"release-{key}") / latest["file"] if latest else None

    def _job(self, out: Path, requested: str, pattern: str) -> AndroidJob:

        def read(name: str) -> str:
            try:
                return (out / name).read_text()
            except OSError:
                return ""

        state = read("state").strip() or "idle"
        if self._requested() == requested:
            state = "requested"
        latest: dict[str, Any] | None = None
        try:
            raw = json.loads(read("latest.json"))
            if isinstance(raw, dict):
                latest = cast(dict[str, Any], raw)
        except ValueError:
            pass
        name = str(latest.get("file", "")) if latest else ""
        if latest and not (re.fullmatch(pattern, name) and (out / name).is_file()):
            latest = None
        return AndroidJob(state, "\n".join(read("log").splitlines()[-LOG_TAIL:]), latest)

    def aab(self, name: str) -> Path | None:
        """An App Bundle built here, by its name (``<app>-<build>.aab``)."""
        for app in (None, *OTHER_APPS.values()):
            if re.fullmatch(rf"{app.key if app else 'allskyhub'}-\d+\.aab", name):
                path = self._release_out(app) / name
                return path if path.is_file() else None
        return None

    async def play_upload(self, aab: Path, package: str = PACKAGE) -> tuple[int, str]:
        """Send an App Bundle to the internal test track: (0, text) when it is there,
        (3, text) when Google does not know the app yet (the first one goes by hand)."""
        if not self.vault.has("play"):
            return 1, "Kein Google-Play-Dienstkonto hinterlegt."
        client = self._client or httpx.AsyncClient(timeout=UPLOAD_TIMEOUT)
        try:
            return await self._play_upload(client, aab, package)
        except StoreError as exc:
            return 1, str(exc)
        except httpx.HTTPError as exc:
            return 1, f"Google Play nicht erreichbar ({type(exc).__name__})."
        finally:
            await self._close(client)

    async def _play_upload(
        self, client: httpx.AsyncClient, aab: Path, package: str
    ) -> tuple[int, str]:
        auth = {"Authorization": f"Bearer {await self._play_token(client)}"}
        app = f"{PLAY}/applications/{package}"
        r = await client.post(f"{app}/edits", headers=auth)
        if r.status_code == 404:
            return 3, (
                "Google kennt die App über die Schnittstelle noch nicht. Diese erste Version "
                "bitte von Hand in der Play Console hochladen (Testen → Interner Test → Neuen "
                "Release erstellen); die Datei liegt auf der Admin-Seite. Danach geht es "
                "von selbst."
            )
        if r.status_code != 200:
            raise StoreError(f"Bearbeitung nicht möglich ({_message(r)}).")
        edit = str(_dict(r.json())["id"])
        bundle = await asyncio.to_thread(aab.read_bytes)
        r = await client.post(
            f"{PLAY_UPLOAD}/applications/{package}/edits/{edit}/bundles",
            params={"uploadType": "media"},
            content=bundle,
            headers={**auth, "Content-Type": "application/octet-stream"},
        )
        if r.status_code == 403 and "has already been used" in r.text:
            # The build number counts commits: a rebuild of the same commit is one Google
            # already has (Benjamin pressed twice, 2026-10-28). The open edit just expires.
            return 0, (
                "Diese Version hat Google schon; seit dem letzten Build gab es keinen neuen "
                "Stand. Der vorige Upload gilt."
            )
        if r.status_code != 200:
            raise StoreError(f"Upload abgelehnt ({_message(r)}).")
        code = _dict(r.json()).get("versionCode")
        release: dict[str, Any] = {"versionCodes": [str(code)], "status": "completed"}
        track = f"{app}/edits/{edit}/tracks/{TRACK}"
        r = await client.put(track, json={"track": TRACK, "releases": [release]}, headers=auth)
        if r.status_code == 400 and "draft" in r.text.lower():
            # An app nobody can install yet takes draft releases only.
            release["status"] = "draft"
            r = await client.put(track, json={"track": TRACK, "releases": [release]}, headers=auth)
        if r.status_code != 200:
            raise StoreError(f"Interner Test nicht gesetzt ({_message(r)}).")
        keep_review = any(a.tv and a.package == package for a in OTHER_APPS.values())
        r, by_hand = await _commit(
            client, f"{app}/edits/{edit}", auth, keep_review, waits=UPLOAD_WAITS
        )
        if r.status_code != 200:
            raise StoreError(f"Abschließen abgelehnt ({_message(r)}).")
        if release["status"] == "draft":
            return 0, (
                f"Version {code} liegt als Entwurf im internen Test. Solange die App noch nie "
                "veröffentlicht war, gibt Google sie nur in der Play Console frei "
                "(Interner Test → Release prüfen → Einführen)."
            )
        if by_hand:
            return 0, f"Version {code} ist im internen Test. {SEND_BY_HAND}"
        return 0, f"Version {code} ist im internen Test."

    async def play_tracks(self, package: str = PACKAGE) -> dict[str, list[dict[str, Any]]]:
        """What Google has on each track, read in an edit that is thrown away: per track
        its releases (name, status, version codes). For the apps page (apps.py), which
        so also sees what was submitted by hand in the Play Console."""
        client = self._http()
        try:
            auth = {"Authorization": f"Bearer {await self._play_token(client)}"}
            app = f"{PLAY}/applications/{package}"
            async with self.play_edits:
                return await self._tracks(client, auth, app)
        finally:
            await self._close(client)

    async def _tracks(
        self, client: httpx.AsyncClient, auth: dict[str, str], app: str
    ) -> dict[str, list[dict[str, Any]]]:
        r = await client.post(f"{app}/edits", headers=auth)
        if r.status_code != 200:
            raise StoreError(f"Google Play: {_message(r)}")
        edit = str(_dict(r.json())["id"])
        try:
            r = await client.get(f"{app}/edits/{edit}/tracks", headers=auth)
        finally:
            await client.delete(f"{app}/edits/{edit}", headers=auth)
        if r.status_code != 200:
            raise StoreError(f"Google Play: {_message(r)}")
        return {
            str(t.get("track")): [
                {
                    "name": str(x.get("name", "")),
                    "status": str(x.get("status", "")),
                    "codes": [str(c) for c in _list_any(x.get("versionCodes"))],
                }
                for x in _list(t.get("releases"))
            ]
            for t in _list(_dict(r.json()).get("tracks"))
        }

    # The APK for a download link (Benjamin, 2026-10-29: "einen downloadlink für die
    # vinventory app android", public). Google makes a universal APK of every App Bundle
    # and signs it with the app key, like the store's: it installs directly and later
    # takes the store's updates. One signed with the upload key would do neither.

    def start_apk(self, by: str, other: OtherApp | None = None) -> bool:
        """Fetch the APK in the background (some 100 MB); False while one is on its way.
        The result lands in ``apk-<app>.json``."""
        key = other.key if other else "allskyhub"
        name = f"apk-{key}.json"
        task = self.jobs.get(name)
        if task is not None and not task.done():
            return False
        self.vault.write_json(name, {"at": _now(), "by": by, "running": True})

        async def run() -> Report:
            try:
                report = await self.fetch_apk(other)
            except Exception:  # a bug, not Google
                log.exception("apk fetch failed")
                report = Report()
                report.add("APK", "fail", "Interner Fehler, siehe Log des Hubs.")
            steps = [{"title": x.title, "state": x.state, "text": x.text} for x in report.steps]
            self.vault.write_json(name, {"at": _now(), "by": by, "steps": steps})
            log.info("apk %s fetched by %s: %s", key, by,
                     [(x.title, x.state, x.text) for x in report.steps])  # fmt: skip
            return report

        self.jobs[name] = asyncio.create_task(run())
        return True

    def apk_state(self, other: OtherApp | None = None) -> dict[str, Any] | None:
        """The last fetch: ``running``, or its ``steps``."""
        name = f"apk-{other.key if other else 'allskyhub'}.json"
        state = self.vault.read_json(name)
        task = self.jobs.get(name)
        if state and state.get("running") and (task is None or task.done()):
            text = "Abgebrochen (der Hub wurde neu gestartet), bitte noch einmal holen."
            return {**state, "running": False,
                    "steps": [{"title": "APK", "state": "fail", "text": text}]}  # fmt: skip
        return state

    def apk(self, key: str) -> tuple[Path, dict[str, Any]] | None:
        """The APK fetched for an app and its facts (version, build, size, SHA-256)."""
        if key != "allskyhub" and key not in OTHER_APPS:
            return None
        path = self.apk_dir / f"{key}.apk"
        try:
            raw = json.loads((self.apk_dir / f"{key}.json").read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict) or not path.is_file():
            return None
        return path, cast(dict[str, Any], raw)

    async def fetch_apk(self, other: OtherApp | None = None) -> Report:
        """Google's universal APK of the newest App Bundle built here."""
        report = Report()
        latest = self.android_job(other).latest
        if not self.vault.has("play"):
            report.add("APK", "warn", "Kein Google-Play-Dienstkonto hinterlegt.")
            return report
        if latest is None:
            report.add("APK", "warn", "Noch kein App Bundle gebaut („Android-Release bauen“).")
            return report
        client = self._client or httpx.AsyncClient(timeout=UPLOAD_TIMEOUT)
        try:
            await self._fetch_apk(client, other, latest, report)
        except StoreError as exc:
            report.add("APK", "fail", str(exc))
        except httpx.HTTPError as exc:
            report.add("APK", "fail", f"Google Play nicht erreichbar ({type(exc).__name__}).")
        finally:
            await self._close(client)
        return report

    async def _fetch_apk(
        self,
        client: httpx.AsyncClient,
        other: OtherApp | None,
        latest: dict[str, Any],
        report: Report,
    ) -> None:
        key, package = (other.key, other.package) if other else ("allskyhub", PACKAGE)
        code = int(latest["build"])
        auth = {"Authorization": f"Bearer {await self._play_token(client)}"}
        base = f"{PLAY}/applications/{package}/generatedApks/{code}"
        r = await client.get(base, headers=auth)
        if r.status_code != 200:
            raise StoreError(f"Google hat keine APKs zu Version {code} ({_message(r)}).")
        found = [
            str(_dict(x.get("generatedUniversalApk")).get("downloadId", ""))
            for x in _list(_dict(r.json()).get("generatedApks"))
        ]
        download = next((x for x in found if x), "")
        if not download:
            raise StoreError(
                f"Google hat zu Version {code} (noch) keine universelle APK; ein frisch "
                "hochgeladenes App Bundle braucht ein paar Minuten."
            )
        self.apk_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
        tmp = self.apk_dir / f".{key}.{_random.token_hex(4)}"
        digest, size = hashlib.sha256(), 0
        try:
            async with client.stream(
                "GET", f"{base}/downloads/{download}:download", params={"alt": "media"},
                headers=auth, follow_redirects=True,
            ) as r:  # fmt: skip
                if r.status_code != 200:
                    await r.aread()
                    raise StoreError(f"Download abgelehnt ({_message(r)}).")
                with tmp.open("xb") as f:
                    async for chunk in r.aiter_bytes():
                        size += len(chunk)
                        if size > APK_MAX:
                            raise StoreError("Die APK ist größer als erwartet; abgebrochen.")
                        digest.update(chunk)
                        f.write(chunk)
            with tmp.open("rb") as f:
                if f.read(4) != b"PK\x03\x04":
                    raise StoreError("Google schickte keine APK.")
            tmp.chmod(0o644)
            tmp.replace(self.apk_dir / f"{key}.apk")
        finally:
            tmp.unlink(missing_ok=True)
        facts = {
            "version": str(latest.get("version", "")),
            "build": code,
            "commit": str(latest.get("commit", "")),
            "size": size,
            "sha256": digest.hexdigest(),
            "at": _now(),
        }
        meta = self.apk_dir / f".{key}.json.{_random.token_hex(4)}"
        meta.write_text(json.dumps(facts))
        meta.chmod(0o644)
        meta.replace(self.apk_dir / f"{key}.json")
        report.add(
            "APK", "ok",
            f"Version {facts['version']} ({code}), {size // (1024 * 1024)} MB, von Google "
            "signiert; zum Herunterladen unter /download/" + f"{key}.apk.",
        )  # fmt: skip

    async def submit_play(
        self, package: str = PACKAGE, tv: bool = False, replace: bool = False
    ) -> Report:
        """The newest App Bundle of the internal test into production, which sends it to
        Google's review; with ``tv`` into the production of Android TV, nothing else. A TV
        app's running review goes on, unless ``replace``: then Google cancels it and reviews
        everything anew with this version (Benjamin, 2027-01-02)."""
        report = Report()
        title = "Google Play: Android TV" if tv else "Google Play: Produktion"
        if not self.vault.has("play"):
            report.add(title, "warn", "Kein Google-Play-Dienstkonto hinterlegt.")
            return report
        if self.android_busy():
            report.add(title, "fail", ANDROID_BUSY)
            return report
        client = self._http()
        try:
            async with self.play_edits:
                state, text = await self._submit_play(
                    client, package, TV_PRODUCTION if tv else PRODUCTION, replace
                )
            report.add(title, state, text)
        except StoreError as exc:
            report.add(title, "fail", str(exc))
        except httpx.HTTPError as exc:
            report.add(title, "fail", f"Google Play nicht erreichbar ({type(exc).__name__}).")
        finally:
            await self._close(client)
        return report

    async def _submit_play(
        self, client: httpx.AsyncClient, package: str, track: str, replace: bool
    ) -> tuple[str, str]:
        where = "Produktion für Android TV" if track == TV_PRODUCTION else "Produktion"
        # An app never published takes draft releases only; Google says so when the
        # track is set or only at the commit, which spoils the edit: then once more.
        for status in ("completed", "draft"):
            code, refused, by_hand = await self._production(client, package, status, track, replace)
            if not refused:
                break
        else:
            raise StoreError("Google nimmt auch keinen Entwurf an.")
        if by_hand and status != "draft":
            return "warn", f"Version {code} steht in der {where}. {SEND_BY_HAND}"
        if status == "draft":
            return "warn", (
                f"Version {code} liegt als Entwurf in der {where}. Die erste "
                "Veröffentlichung gibt Google nur in der Play Console frei (Produktion → "
                "Release prüfen → Einführen); vorher müssen dort alle Punkte unter „App "
                "einrichten“ erledigt sein."
            )
        on = " für Android TV" if track == TV_PRODUCTION else ""
        return "ok", f"Version {code} ist{on} eingereicht und geht nach Googles Prüfung live."

    async def _production(
        self, client: httpx.AsyncClient, package: str, status: str, track: str, replace: bool
    ) -> tuple[str, bool, bool]:
        """One edit: the internal test's newest version code to ``track`` with
        ``status``. Returns the code, whether Google wants a draft instead and whether
        the change waits to be sent to review by hand (``NOT_SENT``)."""
        auth = {"Authorization": f"Bearer {await self._play_token(client)}"}
        app = f"{PLAY}/applications/{package}"
        r = await client.post(f"{app}/edits", headers=auth)
        if r.status_code != 200:
            raise StoreError(f"Bearbeitung nicht möglich ({_message(r)}).")
        edit = str(_dict(r.json())["id"])
        r = await client.get(f"{app}/edits/{edit}/tracks/{TRACK}", headers=auth)
        if r.status_code != 200:
            raise StoreError(f"Interner Test nicht lesbar ({_message(r)}).")
        codes: set[int] = set()
        for release in _list(_dict(r.json()).get("releases")):
            raw = release.get("versionCodes")
            for c in cast(list[Any], raw) if isinstance(raw, list) else []:
                if str(c).isdigit():
                    codes.add(int(c))
        if not codes:
            raise StoreError("Im internen Test liegt noch keine Version; erst Release bauen.")
        code = str(max(codes))
        release: dict[str, Any] = {"versionCodes": [code], "status": status}
        other = next((a for a in OTHER_APPS.values() if a.package == package and a.tv), None)
        notes: dict[str, str] = {}
        if package == PACKAGE:
            notes = play_notes(WHATS_NEW)
        elif other is not None:
            notes = await self._notes(client, other, f"{app}/edits/{edit}", auth)
        if notes:
            release["releaseNotes"] = [
                {"language": language, "text": text} for language, text in notes.items()
            ]
        body = {"track": track, "releases": [release]}
        target = f"{app}/edits/{edit}/tracks/{track.replace(':', '%3A')}"
        r = await client.put(target, json=body, headers=auth)
        if r.status_code == 404 and track == TV_PRODUCTION:
            await client.delete(f"{app}/edits/{edit}", headers=auth)
            raise StoreError(
                "Diese App hat bei Google keinen eigenen Release-Track für Android TV. Fernseher "
                "bekommen sie mit dem Release für Handy und Tablet; hier ist nichts zu tun."
            )
        if r.status_code == 400 and status != "draft" and "draft" in r.text.lower():
            await client.delete(f"{app}/edits/{edit}", headers=auth)
            return code, True, False
        if r.status_code != 200:
            raise StoreError(f"Produktion nicht gesetzt ({_message(r)}).")
        keep = other is not None and not replace
        r, by_hand = await _commit(client, f"{app}/edits/{edit}", auth, keep)
        if r.status_code == 400 and status != "draft" and "draft" in r.text.lower():
            return code, True, False
        if r.status_code != 200:
            raise StoreError(f"Einreichen abgelehnt ({_message(r)}).")
        return code, False, by_hand

    async def _notes(
        self, client: httpx.AsyncClient, app: OtherApp, edit: str, auth: dict[str, str]
    ) -> dict[str, str]:
        """What's new of a further app from its repository, under the languages its entry
        at Google has. Without the repository the release goes without a text."""
        from allskyhub_server.admin import playlisting

        try:
            notes = play_notes(await self.fetch_listing(client, app) / "whats_new")
        except (StoreError, httpx.HTTPError) as exc:
            log.warning("what's new of %s: %s", app.key, exc)
            return {}
        r = await client.get(f"{edit}/listings", headers=auth)
        if r.status_code != 200:
            return {}
        there = [str(x.get("language")) for x in _list(_dict(r.json()).get("listings"))]
        code = playlisting.codes(there)
        return {code[la]: text for la, text in notes.items() if code[la] in there}

    # Store listing

    def screenshots(
        self, language: str | None = None, root: Path | None = None, key: str = "allskyhub"
    ) -> list[Path]:
        """The uploaded phone screenshots, else those the app made at Codemagic
        (``take_screenshots``), else the repository's (made from the app with sample data,
        app/test/store): the language's own (``<language>/screenshots``), else the shared
        ones. With ``root`` (a further app's listing) nothing uploaded."""
        listing = root or self.listing
        uploaded = [] if root is not None else [self.screenshot_dir]
        made = [self.generated_dir(key) / "play" / language] if language else []
        own = [listing / language / "screenshots"] if language else []
        for folder in (*uploaded, *made, *own, listing / "screenshots"):
            if folder.is_dir():
                found = sorted(p for p in folder.iterdir() if p.suffix in (".png", ".jpg"))
                if found:
                    return found
        return []

    def put_screenshots(self, files: list[bytes]) -> None:
        """Replace the phone screenshots (2 to 8, PNG or JPEG, as Play takes them)."""
        low, high = SCREENSHOTS
        if not low <= len(files) <= high:
            raise StoreError(
                tr(
                    f"Google Play nimmt {low} bis {high} Screenshots.",
                    f"Google Play takes {low} to {high} screenshots.",
                )
            )
        named: list[tuple[str, bytes]] = []
        for i, data in enumerate(files, 1):
            size, suffix = image_size(data)
            if size is None:
                raise StoreError(
                    tr(f"Bild {i} ist kein PNG oder JPEG.", f"Image {i} is no PNG or JPEG.")
                )
            short, long = sorted(size)
            if len(data) > SCREENSHOT_MAX or short < 320 or long > 3840 or long > 2 * short:
                raise StoreError(
                    tr(
                        f"Bild {i} passt nicht: 320 bis 3840 Pixel, die lange Seite höchstens "
                        "doppelt so lang wie die kurze, bis 8 MB.",
                        f"Image {i} does not fit: 320 to 3840 pixels, the long side at most "
                        "twice the short one, up to 8 MB.",
                    )
                )
            named.append((f"{i:02d}{suffix}", data))
        self.screenshot_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        for old in self.screenshot_dir.iterdir():  # never the repository's
            old.unlink()
        for name, data in named:
            (self.screenshot_dir / name).write_bytes(data)

    def listing_texts(self, language: str, root: Path | None = None) -> dict[str, str]:
        folder = (root or self.listing) / language
        return {
            "language": language,
            "title": (folder / "title.txt").read_text().strip(),
            "shortDescription": (folder / "short_description.txt").read_text().strip(),
            "fullDescription": (folder / "full_description.txt").read_text().strip(),
        }

    def start_listing(
        self, by: str, other: OtherApp | None = None, confirmed: bool = False
    ) -> bool:
        """Push the listing in the background (it takes longer than the proxy waits for a
        page); False while one is still running. The result lands in ``listing.json``
        (``listing-<app>.json`` for a further app)."""
        name = f"listing-{other.key}.json" if other else "listing.json"
        task = self.jobs.get(name) if other else self._listing_task
        if task is not None and not task.done():
            return False
        self.vault.write_json(name, {"at": _now(), "by": by, "running": True})

        async def run() -> Report:
            try:
                report = await self.push_listing(other, confirmed)
            except Exception:  # a bug, not Google: say so instead of "restarted"
                log.exception("store listing push failed")
                report = Report()
                report.add("Store-Eintrag", "fail", "Interner Fehler, siehe Log des Hubs.")
            steps = [{"title": x.title, "state": x.state, "text": x.text} for x in report.steps]
            self.vault.write_json(name, {"at": _now(), "by": by, "steps": steps})
            log.info(
                "store listing %s pushed by %s: %s",
                other.key if other else "allskyhub",
                by,
                [(x.title, x.state) for x in report.steps],
            )
            return report

        job = asyncio.create_task(run())
        if other:
            self.jobs[name] = job
        else:
            self._listing_task = job
        return True

    def listing_state(self, other: OtherApp | None = None) -> dict[str, Any] | None:
        """The last push: ``running``, or its ``steps`` (title, state, text)."""
        name = f"listing-{other.key}.json" if other else "listing.json"
        state = self.vault.read_json(name)
        task = self.jobs.get(name) if other else self._listing_task
        alive = task is not None and not task.done()
        if state and state.get("running") and not alive:  # the hub restarted meanwhile
            text = "Abgebrochen (der Hub wurde neu gestartet), bitte noch einmal übertragen."
            return {**state, "running": False, "steps": [
                {"title": "Store-Eintrag", "state": "fail", "text": text}
            ]}  # fmt: skip
        return state

    async def push_listing(self, other: OtherApp | None = None, confirmed: bool = False) -> Report:
        """Texts, icon, feature graphic and screenshots of every language to Play.
        ``confirmed`` counts only for an app of playlisting.py."""
        from allskyhub_server.admin import playlisting

        report = Report()
        if not self.vault.has("play"):
            report.add("Store-Eintrag", "warn", "Kein Google-Play-Dienstkonto hinterlegt.")
            return report
        if self.android_busy():
            report.add("Store-Eintrag", "fail", ANDROID_BUSY)
            return report
        client = self._client or httpx.AsyncClient(timeout=UPLOAD_TIMEOUT)
        try:
            async with self.play_edits:
                if other and other.tv:
                    await playlisting.push(self, client, report, other, confirmed)
                else:
                    await self._push_listing(client, report, other)
        except StoreError as exc:
            report.add("Store-Eintrag", "fail", str(exc))
        except httpx.HTTPError as exc:
            report.add(
                "Store-Eintrag", "fail", f"Google Play nicht erreichbar ({type(exc).__name__})."
            )
        finally:
            await self._close(client)
        return report

    async def fetch_listing(self, client: httpx.AsyncClient, app: OtherApp) -> Path:
        """A further app's ``store/`` from its repository's main branch, fresh."""
        url, headers = LISTING_TARBALL.format(repo=app.repo), {}
        if app.private:
            token = github_token(self.vault)
            if token is None:
                raise StoreError(
                    f"{app.repo} ist privat: erst ein GitHub-Token mit Lesezugriff darauf "
                    "hinterlegen."
                )
            url, headers = PRIVATE_TARBALL.format(repo=app.repo), github_headers(token)
        r = await client.get(url, headers=headers, timeout=UPLOAD_TIMEOUT, follow_redirects=True)
        if r.status_code != 200 or len(r.content) > LISTING_MAX_BYTES:
            hint = " (hat das GitHub-Token Lesezugriff darauf?)" if app.private else ""
            raise StoreError(f"Store-Dateien von {app.repo} nicht ladbar ({r.status_code}){hint}.")
        dest = self.vault.root / "listings" / app.key
        return await asyncio.to_thread(
            extract_listing, r.content, dest, app.version_file, app.xcode_project
        )

    async def _push_listing(
        self, client: httpx.AsyncClient, report: Report, other: OtherApp | None = None
    ) -> None:
        auth = {"Authorization": f"Bearer {await self._play_token(client)}"}
        package = other.package if other else PACKAGE
        root = (await self.fetch_listing(client, other)) / "play" if other else self.listing
        email = other.contact_email if other else CONTACT_EMAIL
        website = other.website if other else CONTACT_WEBSITE
        # Checked before Google is asked: a missing picture broke the push halfway as an
        # internal error (currywursttest, 2026-11-23: no feature.png).
        missing = [
            str(p.relative_to(root.parent))
            for p in (root / "icon.png", *(root / lang / "feature.png" for lang in LANGUAGES))
            if not p.is_file()
        ]
        if missing:
            raise StoreError(f"Im Repository fehlt {', '.join(missing)}.")
        app = f"{PLAY}/applications/{package}"
        r = await client.post(f"{app}/edits", headers=auth)
        if r.status_code == 404:
            raise StoreError(
                "Google kennt die App über die Schnittstelle noch nicht: erst das erste App "
                "Bundle von Hand hochladen."
            )
        if r.status_code != 200:
            raise StoreError(f"Bearbeitung nicht möglich ({_message(r)}).")
        edit = f"{app}/edits/{_dict(r.json())['id']}"
        upload = f"{PLAY_UPLOAD}/applications/{package}/edits/{_dict(r.json())['id']}"
        details = {
            "defaultLanguage": LANGUAGES[0],
            "contactEmail": email,
            "contactWebsite": website,
        }
        r = await client.put(f"{edit}/details", json=details, headers=auth)
        if r.status_code != 200:
            raise StoreError(f"Kontaktdaten abgelehnt ({_message(r)}).")
        for language in LANGUAGES:
            shots = self.screenshots(
                language, root if other else None, other.key if other else "allskyhub"
            )
            texts = self.listing_texts(language, root)
            r = await client.put(f"{edit}/listings/{language}", json=texts, headers=auth)
            if r.status_code != 200:
                raise StoreError(f"Texte {language} abgelehnt ({_message(r)}).")
            images: list[tuple[str, Path]] = [
                ("icon", root / "icon.png"),
                ("featureGraphic", root / language / "feature.png"),
                *(("phoneScreenshots", p) for p in shots),
            ]
            for kind in dict.fromkeys(k for k, _ in images):
                r = await client.delete(f"{edit}/listings/{language}/{kind}", headers=auth)
                if r.status_code not in (200, 204, 404):
                    raise StoreError(f"{kind} {language}: {_message(r)}")
            for kind, path in images:
                data = await asyncio.to_thread(path.read_bytes)
                kind_type = "image/png" if path.suffix == ".png" else "image/jpeg"
                r = await client.post(
                    f"{upload}/listings/{language}/{kind}",
                    params={"uploadType": "media"},
                    content=data,
                    headers={**auth, "Content-Type": kind_type},
                )
                if r.status_code != 200:
                    raise StoreError(f"{kind} {language} abgelehnt ({_message(r)}).")
            report.add(
                f"Store-Eintrag {language}",
                "ok",
                f"„{texts['title']}“: Texte, Icon, Grafik"
                + (f" und {len(shots)} Screenshots" if shots else ", noch ohne Screenshots"),
            )
        r, by_hand = await _commit(client, edit, auth)
        if r.status_code != 200:
            raise StoreError(f"Abschließen abgelehnt ({_message(r)}).")
        if by_hand:
            report.add("Zur Prüfung senden", "warn", SEND_BY_HAND)
        if any(
            len(
                self.screenshots(lang, root if other else None, other.key if other else "allskyhub")
            )
            < SCREENSHOTS[0]
            for lang in LANGUAGES
        ):
            report.add(
                "Screenshots",
                "warn",
                "Für die Veröffentlichung braucht Google mindestens zwei Handy-Screenshots: "
                "unten hochladen und den Store-Eintrag noch einmal übertragen.",
            )


def image_size(data: bytes) -> tuple[tuple[int, int] | None, str]:
    """(width, height) and suffix of a PNG or JPEG, (None, "") for anything else."""
    if data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR":
        return (int.from_bytes(data[16:20]), int.from_bytes(data[20:24])), ".png"
    if data.startswith(b"\xff\xd8"):
        return jpeg_size(data), ".jpg"
    return None, ""


@dataclass(frozen=True)
class AndroidJob:
    state: str  # idle, requested, running, ok, built, failed
    log: str
    latest: dict[str, Any] | None  # the newest App Bundle (latest.json)

    @property
    def busy(self) -> bool:
        return self.state in ("requested", "running")

    @property
    def build_failed(self) -> bool:
        """The build itself failed (the script's last word), not the upload after it."""
        return self.state == "failed" and "FEHLER beim Bauen." in self.log

    @property
    def upload_waits(self) -> bool:
        """Built, but not uploaded: that would have cancelled a review at Google."""
        return self.state == "failed" and UPLOAD_WAITS in self.log


def build_url(build: dict[str, Any]) -> str | None:
    if build.get("id") == "local":
        return None
    return f"https://codemagic.io/app/{build.get('app_id')}/build/{build.get('id')}"
