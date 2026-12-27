"""Asking a camera to install a newer version at once (SPEC §6.5 `update`, §8).

The hub only asks. What is installed the camera's own updater decides: a newer version with
a valid signature from the release channel, never anything the hub names.
"""

from __future__ import annotations

from allskyhub_protocol import Ack, Command, CommandName
from allskyhub_server.devices.connections import ConnectionRegistry, DeviceOfflineError
from allskyhub_server.devices.settings import REPLY_TIMEOUT_S, Outcome
from allskyhub_server.i18n import tr


async def ask(registry: ConnectionRegistry, device_id: str) -> Outcome:
    try:
        reply = await registry.command(device_id, Command(name=CommandName.UPDATE), REPLY_TIMEOUT_S)
    except DeviceOfflineError:
        text = tr(
            "Die Kamera ist gerade nicht verbunden. Versuch es noch einmal, sobald sie online ist.",
            "The camera is not connected right now. Try again once it is online.",
        )
        return Outcome(False, text, 409)
    except TimeoutError:
        text = tr(
            "Die Kamera hat nicht rechtzeitig geantwortet.", "The camera did not answer in time."
        )
        return Outcome(False, text, 504)
    if isinstance(reply, Ack):
        text = tr(
            "Die Kamera sucht jetzt nach einem Update. Gibt es ein neues, installiert sie es "
            "gleich; das dauert ein paar Minuten, und die Aufnahme pausiert kurz.",
            "The camera is looking for an update now. If there is a new one, it installs it "
            "right away; this takes a few minutes, and capture pauses briefly.",
        )
        return Outcome(True, text, 200)
    if reply.code == "unsupported":
        text = tr(
            "Diese Kamera-Version kann das noch nicht von hier aus. Auf der lokalen Seite der "
            "Kamera geht es unter System → Updates.",
            "This camera version cannot do that from here yet. It works on the camera's local "
            "page under System → Updates.",
        )
        return Outcome(False, text, 409)
    if reply.code == "not_found":
        text = tr(
            "Auf dieser Kamera werden Updates von Hand eingespielt.",
            "On this camera updates are installed by hand.",
        )
        return Outcome(False, text, 409)
    text = tr(
        f"Die Kamera meldet einen Fehler ({reply.code}).",
        f"The camera reports an error ({reply.code}).",
    )
    return Outcome(False, text, 502)
