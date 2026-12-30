"""The Google Play listing of a TV app (``OtherApp.tv``; Planetarino, Benjamin 2026-12-25).

Texts, contact and pictures (also the TV banner, TV and tablet screenshots) come from
``store/play`` of the app's repository. Unlike ``Stores.push_listing`` it first reads what
Google has, and stops where it would replace something else or where Google would send
the change to review at once: Benjamin then sees why and decides with a second button
(``CONFIRM``). It never touches a track, so it publishes nothing.

    store/play/icon.png, feature.png, tv_banner.png, screenshots/*.png|jpg
    store/play/<language>/title.txt, short_description.txt, full_description.txt
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from allskyhub_server.admin.stores import (
    IN_REVIEW,
    KEEP_REVIEW,
    LANGUAGES,
    NOT_SENT,
    PLAY,
    PLAY_UPLOAD,
    SCREENSHOT_MAX,
    SCREENSHOTS,
    SEND_BY_HAND,
    OtherApp,
    Report,
    StoreError,
    Stores,
    _dict,  # pyright: ignore[reportPrivateUsage]
    _list,  # pyright: ignore[reportPrivateUsage]
    _message,  # pyright: ignore[reportPrivateUsage]
    in_review,
)

# What waits for Benjamin's second button: {"seen": <fingerprint>, "review": bool}.
CONFIRM = "listing-{key}-confirm.json"
SHOTS = ("phoneScreenshots", "sevenInchScreenshots", "tenInchScreenshots", "tvScreenshots")
PICTURES = {
    "icon": "Symbol",
    "featureGraphic": "Vorstellungsgrafik",
    "tvBanner": "TV-Banner",
    "phoneScreenshots": "Handy-Screenshots",
    "sevenInchScreenshots": "Screenshots Tablet 7 Zoll",
    "tenInchScreenshots": "Screenshots Tablet 10 Zoll",
    "tvScreenshots": "TV-Screenshots",
}
TEXTS = {  # field: (name, Google's limit)
    "title": ("Titel", 30),
    "shortDescription": ("Kurzbeschreibung", 80),
    "fullDescription": ("Beschreibung", 4000),
}
CONTACT = {"contactEmail": "Kontakt-E-Mail", "contactWebsite": "Website"}
SHOWN = 300  # characters of a text of Google's in the report


@dataclass(frozen=True)
class Material:
    texts: dict[str, dict[str, str]]  # per language, Google's field names
    pictures: dict[str, list[tuple[Path, str]]]  # per kind: file and its SHA-256


def waiting(stores: Stores, key: str) -> dict[str, Any] | None:
    """What the last transfer stopped at, if it waits for the second button."""
    return stores.vault.read_json(CONFIRM.format(key=key)) or None


def read_material(stores: Stores, root: Path) -> Material:
    """The repository's texts and pictures, checked before Google is asked."""
    shots = sorted(p for p in (root / "screenshots").glob("*") if p.suffix in (".png", ".jpg"))
    single = {"icon": "icon.png", "featureGraphic": "feature.png", "tvBanner": "tv_banner.png"}
    files = {kind: [root / name] for kind, name in single.items()}
    needed = [p for paths in files.values() for p in paths]
    needed += [
        root / language / f"{name}.txt"
        for language in LANGUAGES
        for name in ("title", "short_description", "full_description")
    ]
    if missing := [str(p.relative_to(root.parent)) for p in needed if not p.is_file()]:
        raise StoreError(f"Im Repository fehlt {', '.join(missing)}.")
    low, high = SCREENSHOTS
    if not low <= len(shots) <= high:
        raise StoreError(
            f"In play/screenshots liegen {len(shots)} Bilder; Google nimmt {low} bis {high}."
        )
    files |= dict.fromkeys(SHOTS, shots)
    if big := sorted({p.name for ps in files.values() for p in ps
                      if p.stat().st_size > SCREENSHOT_MAX}):  # fmt: skip
        raise StoreError(f"Größer als 8 MB: {', '.join(big)}.")
    texts = {language: stores.listing_texts(language, root) for language in LANGUAGES}
    for language, own in texts.items():
        for name, (label, limit) in TEXTS.items():
            if not 0 < len(own[name]) <= limit:
                raise StoreError(
                    f"{label} {language} hat {len(own[name])} Zeichen; erlaubt sind 1 bis {limit}."
                )
    return Material(
        texts,
        {
            kind: [(p, hashlib.sha256(p.read_bytes()).hexdigest()) for p in paths]
            for kind, paths in files.items()
        },
    )


def codes(there: list[str]) -> dict[str, str]:
    """Our language: the code to write to. A listing in the same language under another
    code (``en-GB``) is used instead of adding a second one."""
    out: dict[str, str] = {}
    for language in LANGUAGES:
        same = [c for c in there if c.split("-")[0] == language.split("-")[0]]
        out[language] = language if language in there or not same else same[0]
    return out


async def push(
    stores: Stores, client: httpx.AsyncClient, report: Report, app: OtherApp, confirmed: bool
) -> None:
    """Compare, then transfer. ``confirmed``: the second button, valid only for exactly
    the state of Google's entry that the first run showed."""
    allowed = (waiting(stores, app.key) or {}) if confirmed else {}
    stores.vault.write_json(CONFIRM.format(key=app.key), {})
    root = (await stores.fetch_listing(client, app)) / "play"
    material = await asyncio.to_thread(read_material, stores, root)
    token = await stores._play_token(client)  # pyright: ignore[reportPrivateUsage]
    auth = {"Authorization": f"Bearer {token}"}
    base = f"{PLAY}/applications/{app.package}/edits"
    r = await client.post(base, headers=auth)
    if r.status_code == 404:
        raise StoreError(
            "Google kennt die App über die Schnittstelle noch nicht: erst das erste App "
            "Bundle von Hand hochladen."
        )
    if r.status_code != 200:
        raise StoreError(f"Bearbeitung nicht möglich ({_message(r)}).")
    number = str(_dict(r.json())["id"])
    entry = _Entry(
        client, auth, f"{base}/{number}", f"{PLAY_UPLOAD}/applications/{app.package}/edits/{number}"
    )
    done = False
    try:
        done = await _transfer(stores, entry, report, app, material, allowed)
    finally:
        if not done:  # nothing of it stays at Google
            await client.delete(entry.edit, headers=auth)


@dataclass(frozen=True)
class _Entry:
    client: httpx.AsyncClient
    auth: dict[str, str]
    edit: str
    upload: str

    async def get(self, path: str, what: str) -> dict[str, Any]:
        r = await self.client.get(f"{self.edit}/{path}", headers=self.auth)
        if r.status_code == 404:
            return {}
        if r.status_code != 200:
            raise StoreError(f"{what} nicht lesbar ({_message(r)}).")
        return _dict(r.json())


async def _transfer(
    stores: Stores,
    entry: _Entry,
    report: Report,
    app: OtherApp,
    material: Material,
    allowed: dict[str, Any],
) -> bool:
    details = await entry.get("details", "Kontaktdaten")
    listings = {
        str(x.get("language")): x
        for x in _list((await entry.get("listings", "Texte")).get("listings"))
    }
    code = codes(list(listings))
    pictures: dict[tuple[str, str], list[str]] = {}
    for language in LANGUAGES:
        for kind in PICTURES:
            found = (
                await entry.get(f"listings/{code[language]}/{kind}", PICTURES[kind])
                if code[language] in listings
                else {}
            )
            pictures[language, kind] = [
                str(x.get("sha256", "")) for x in _list(found.get("images"))
            ]
    contact = {"contactEmail": app.contact_email, "contactWebsite": app.website}

    # What is there and differs: shown, and replaced only after the second button.
    differs: list[tuple[str, str]] = []
    for name, label in CONTACT.items():
        old = str(details.get(name) or "")
        if old.rstrip("/") == contact[name].rstrip("/"):
            contact[name] = old or contact[name]  # Google adds a slash to the website
        elif old:
            differs.append((label, f"Bei Google „{old}“, neu „{contact[name]}“."))
    for language in LANGUAGES:
        for name, (label, _) in TEXTS.items():
            old = str(listings.get(code[language], {}).get(name) or "").strip()
            new = material.texts[language][name]
            if old and old != new:
                cut = old if len(old) <= SHOWN else old[:SHOWN] + " …"
                told = f"neu „{new}“" if len(new) <= SHOWN else f"neu {len(new)} Zeichen"
                differs.append((f"{label} {code[language]}", f"Bei Google „{cut}“, {told}."))
        for kind, label in PICTURES.items():
            there, ours = pictures[language, kind], [h for _, h in material.pictures[kind]]
            if there and there != ours:
                differs.append(
                    (f"{label} {code[language]}",
                     f"Bei Google {len(there)}, neu {len(ours)}, nicht dieselben Bilder.")
                )  # fmt: skip
    seen = hashlib.sha256(
        json.dumps(
            [details, listings, sorted((*k, *v) for k, v in pictures.items())], sort_keys=True
        ).encode()
    ).hexdigest()
    confirm = CONFIRM.format(key=app.key)
    if differs and allowed.get("seen") != seen:
        for title, text in differs:
            report.add(title, "warn", text)
        report.add(
            "Nichts übertragen", "warn",
            "Bei Google steht schon etwas anderes. „Google-Play-Eintrag ersetzen“ überschreibt es.",
        )  # fmt: skip
        stores.vault.write_json(confirm, {"seen": seen, "review": False})
        return False

    client, auth = entry.client, entry.auth
    if any(details.get(k) != v for k, v in contact.items()) or not details.get("defaultLanguage"):
        # The phone number and the default language chosen in the Play Console stay.
        body = {"defaultLanguage": code[LANGUAGES[0]], **details, **contact}
        r = await client.put(f"{entry.edit}/details", json=body, headers=auth)
        if r.status_code != 200:
            raise StoreError(f"Kontaktdaten abgelehnt ({_message(r)}).")
    for language in LANGUAGES:
        target = code[language]
        texts = {**listings.get(target, {}), **material.texts[language], "language": target}
        r = await client.put(f"{entry.edit}/listings/{target}", json=texts, headers=auth)
        if r.status_code != 200:
            raise StoreError(f"Texte {target} abgelehnt ({_message(r)}).")
        for kind, label in PICTURES.items():
            files = material.pictures[kind]
            if pictures[language, kind] == [h for _, h in files]:
                continue
            if pictures[language, kind]:
                r = await client.delete(f"{entry.edit}/listings/{target}/{kind}", headers=auth)
                if r.status_code not in (200, 204):
                    raise StoreError(f"{label} {target}: {_message(r)}")
            for path, _ in files:
                r = await client.post(
                    f"{entry.upload}/listings/{target}/{kind}",
                    params={"uploadType": "media"},
                    content=await asyncio.to_thread(path.read_bytes),
                    headers={
                        **auth,
                        "Content-Type": "image/png" if path.suffix == ".png" else "image/jpeg",
                    },
                )
                if r.status_code != 200:
                    raise StoreError(f"{label} {target}: {path.name} abgelehnt ({_message(r)}).")

    # Never to review by itself: Google takes the parameter only where changes can wait,
    # and otherwise answers 400 with its name.
    commit = f"{entry.edit}:commit"
    if allowed.get("review"):
        r = await client.post(commit, params=KEEP_REVIEW, headers=auth)
    else:
        r = await client.post(commit, params={**KEEP_REVIEW, NOT_SENT: "true"}, headers=auth)
        if not in_review(r) and r.status_code == 400 and NOT_SENT in r.text:
            report.add(
                "Nichts übertragen", "warn",
                "Google nimmt alle Texte und Bilder an, aber nicht mit dem Vermerk „noch nicht "
                "zur Prüfung schicken“. „Google-Play-Eintrag ersetzen“ überträgt sie ohne den "
                "Vermerk; Google kann die Änderung dann sofort prüfen.",
            )  # fmt: skip
            stores.vault.write_json(confirm, {"seen": seen, "review": True})
            return False
    if in_review(r):
        raise StoreError(IN_REVIEW)
    if r.status_code != 200:
        raise StoreError(f"Abschließen abgelehnt ({_message(r)}).")
    shots = len(material.pictures["tvScreenshots"])
    for language in LANGUAGES:
        report.add(
            f"Store-Eintrag {code[language]}", "ok",
            f"„{material.texts[language]['title']}“: Texte, Symbol, Vorstellungsgrafik, "
            f"TV-Banner und je {shots} Screenshots für Handy, Tablets und TV.",
        )  # fmt: skip
    if others := sorted(set(listings) - set(code.values())):
        report.add("Weitere Sprachen", "warn", f"Nicht angefasst: {', '.join(others)}.")
    if not allowed.get("review"):
        report.add("Zur Prüfung senden", "warn", SEND_BY_HAND)
    return True
