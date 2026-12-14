"""Signed agent updates (SPEC §8): manifest signature, atomic switch, health, rollback."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import tarfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from allskyhub_agent.update.installer import Paths, Updater, read_request
from allskyhub_agent.update.manifest import fingerprint, verify_signature
from allskyhub_protocol.updates import is_newer

URL = "https://updates.test/channel-stable/manifest.json"
BUNDLE_URL = "https://updates.test/allskyhub-agent-{v}-arm64.tar.xz"


@pytest.fixture
def key(tmp_path: Path) -> tuple[Ed25519PrivateKey, Path]:
    private = Ed25519PrivateKey.generate()
    trusted = tmp_path / "keys"
    trusted.mkdir()
    pem = private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    (trusted / "main.pem").write_bytes(pem)
    return private, trusted


def bundle_bytes(version: str, extra: str | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:xz") as tar:
        for name in (f"{version}/VERSION", f"{version}/.venv/bin/allskyhub-agent"):
            data = version.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        if extra:
            tar.addfile(tarfile.TarInfo(extra), io.BytesIO(b""))
    return buf.getvalue()


@dataclass
class Channel:
    files: dict[str, bytes] = field(default_factory=dict[str, bytes])

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = self.files.get(str(request.url))
        if body is None:
            return httpx.Response(404)
        if rng := request.headers.get("range"):
            start = int(rng.removeprefix("bytes=").split("-")[0])
            return httpx.Response(206, content=body[start:])
        return httpx.Response(200, content=body)

    def publish(self, private: Ed25519PrivateKey, version: str, bundle: bytes | None = None,
                sha: str | None = None) -> None:  # fmt: skip
        data = bundle if bundle is not None else bundle_bytes(version)
        url = BUNDLE_URL.format(v=version)
        manifest = json.dumps({
            "channel": "stable", "version": version, "released_at": "2026-10-08T12:00:00Z",
            "bundle": {"url": url, "sha256": sha or hashlib.sha256(data).hexdigest(),
                       "size": len(data)},
        }).encode()  # fmt: skip
        self.files[URL] = manifest
        self.files[URL + ".sig"] = private.sign(manifest)
        self.files[url] = data


@dataclass
class Camera:
    """The camera around the updater: releases, the running agent, its mode and the clock."""

    root: Path
    healthy_versions: set[str] = field(default_factory=lambda: {"0.1.0", "0.2.0"})
    mode: str = "day"
    capturing: bool = True
    running: str | None = "0.1.0"
    commands: list[list[str]] = field(default_factory=list[list[str]])
    now: float = 0.0
    foreign: set[str] = field(default_factory=set[str])  # built for another system

    def install(self, version: str) -> None:
        (self.root / "opt" / "releases" / version / ".venv").mkdir(parents=True, exist_ok=True)
        (self.root / "opt" / "current").unlink(missing_ok=True)
        (self.root / "opt" / "current").symlink_to(Path("releases") / version)

    def current(self) -> str:
        return (self.root / "opt" / "current").readlink().name

    def status(self) -> dict[str, Any] | None:
        if self.running is None:
            return None
        return {"version": self.running, "frames": 3 if self.capturing else 0,
                "frame": {"mode": self.mode}}  # fmt: skip

    def run(self, cmd: list[str]) -> int:
        self.commands.append(cmd)
        if cmd[1:] == ["--version"]:
            version = Path(cmd[0]).parents[2].name
            if version == "missing":
                raise FileNotFoundError(cmd[0])
            return 1 if version in self.foreign else 0
        if cmd[:2] == ["systemctl", "restart"]:
            v = self.current()
            self.running = v if v in self.healthy_versions else None
        return 0

    def sleep(self, s: float) -> None:
        self.now += s


def make(cam: Camera, channel: Channel, keys: Path) -> Updater:
    root = cam.root
    return Updater(
        paths=Paths(root / "opt", root / "work", root / "state.json", keys),
        manifest_url=URL,
        http=httpx.Client(transport=httpx.MockTransport(channel.handler)),
        status=cam.status,
        run=cam.run,
        sleep=cam.sleep,
        monotonic=lambda: cam.now,
        fallback_version="0.1.0",
    )


def state(cam: Camera) -> dict[str, Any]:
    return json.loads((cam.root / "state.json").read_text())


def test_versions_and_signature(key: tuple[Ed25519PrivateKey, Path]) -> None:
    private, keys = key
    assert is_newer("0.10.0", "0.9.9")
    assert not is_newer("0.1.0", "0.1.0")
    assert not is_newer("1.0", "0.1.0")
    assert verify_signature(b"x", private.sign(b"x"), keys)
    assert not verify_signature(b"y", private.sign(b"x"), keys)
    assert not verify_signature(b"x", Ed25519PrivateKey.generate().sign(b"x"), keys)


def test_installs_a_newer_release(tmp_path: Path, key: tuple[Ed25519PrivateKey, Path]) -> None:
    private, keys = key
    cam = Camera(tmp_path)
    cam.install("0.1.0")
    ch = Channel()
    ch.publish(private, "0.2.0")
    make(cam, ch, keys).run_once()
    assert cam.current() == "0.2.0"
    assert cam.running == "0.2.0"
    assert state(cam)["state"] == "installed"
    assert (tmp_path / "opt" / "releases" / "0.2.0" / "VERSION").read_text() == "0.2.0"
    assert ["systemctl", "restart", "allskyhub-agent.service"] in cam.commands
    make(cam, ch, keys).run_once()  # nothing newer: stays
    assert cam.commands.count(["systemctl", "restart", "allskyhub-agent.service"]) == 1


def test_rolls_back_an_unhealthy_release(
    tmp_path: Path, key: tuple[Ed25519PrivateKey, Path]
) -> None:
    private, keys = key
    cam = Camera(tmp_path, healthy_versions={"0.1.0"})
    cam.install("0.1.0")
    ch = Channel()
    ch.publish(private, "0.2.0")
    make(cam, ch, keys).run_once()
    assert cam.current() == "0.1.0"
    assert cam.running == "0.1.0"
    st = state(cam)
    assert (st["state"], st["failed_version"]) == ("rolled_back", "0.2.0")
    assert not (tmp_path / "opt" / "releases" / "0.2.0").exists()
    restarts = len(cam.commands)
    make(cam, ch, keys).run_once()  # the same release again: not retried
    assert len(cam.commands) == restarts


def test_a_release_for_another_system_never_stops_the_agent(
    tmp_path: Path, key: tuple[Ed25519PrivateKey, Path]
) -> None:
    """SPEC §8: a bundle whose agent does not start here (another Python) is not switched to."""
    private, keys = key
    cam = Camera(tmp_path, foreign={"0.2.0"})
    cam.install("0.1.0")
    ch = Channel()
    ch.publish(private, "0.2.0")
    make(cam, ch, keys).run_once()
    assert cam.current() == "0.1.0"
    assert not [c for c in cam.commands if c[0] == "systemctl"]
    st = state(cam)
    assert (st["state"], st["code"], st["failed_version"]) == ("failed", "incompatible", "0.2.0")
    assert not (tmp_path / "opt" / "releases" / "0.2.0").exists()  # does not stay on the card
    tried = len(cam.commands)
    make(cam, ch, keys).run_once()  # not tried every hour
    assert len(cam.commands) == tried
    ch.publish(private, "0.3.0")  # the next release is tried again
    cam.healthy_versions.add("0.3.0")
    make(cam, ch, keys).run_once()
    assert (cam.current(), state(cam)["state"]) == ("0.3.0", "installed")


def test_a_release_without_its_interpreter_does_not_start(tmp_path: Path) -> None:
    cam = Camera(tmp_path)
    updater = make(cam, Channel(), tmp_path)
    assert not updater.starts(tmp_path / "opt" / "releases" / "missing")
    assert updater.starts(tmp_path / "opt" / "releases" / "0.2.0")


def test_never_during_the_night(tmp_path: Path, key: tuple[Ed25519PrivateKey, Path]) -> None:
    private, keys = key
    cam = Camera(tmp_path, mode="night")
    cam.install("0.1.0")
    ch = Channel()
    ch.publish(private, "0.2.0")
    make(cam, ch, keys).run_once()
    assert cam.current() == "0.1.0"
    assert state(cam)["state"] == "waiting"
    assert (tmp_path / "opt" / "releases" / "0.2.0").is_dir()  # downloaded already
    cam.mode = "day"
    make(cam, ch, keys).run_once()
    assert cam.current() == "0.2.0"


@pytest.mark.parametrize(
    ("kind", "code"),
    [("bad_sig", "bad_signature"), ("bad_sha", "checksum"), ("escape", "bad_bundle")],
)
def test_rejects_bad_updates(tmp_path: Path, key: tuple[Ed25519PrivateKey, Path], kind: str,
                             code: str) -> None:  # fmt: skip
    private, keys = key
    cam = Camera(tmp_path)
    cam.install("0.1.0")
    ch = Channel()
    if kind == "bad_sig":
        ch.publish(Ed25519PrivateKey.generate(), "0.2.0")
    elif kind == "bad_sha":
        ch.publish(private, "0.2.0", sha="0" * 64)
    else:
        ch.publish(private, "0.2.0", bundle=bundle_bytes("0.2.0", extra="../evil"))
    make(cam, ch, keys).run_once()
    assert cam.current() == "0.1.0"
    assert state(cam)["code"] == code
    assert not (tmp_path / "evil").exists()


def test_offline_or_no_keys_does_nothing(
    tmp_path: Path, key: tuple[Ed25519PrivateKey, Path]
) -> None:
    _, keys = key
    cam = Camera(tmp_path)
    cam.install("0.1.0")
    make(cam, Channel(), keys).run_once()  # 404: nothing published yet
    assert not (tmp_path / "state.json").exists()
    empty = tmp_path / "nokeys"
    empty.mkdir()
    make(cam, Channel(), empty).run_once()  # no keys in the image: updates are off, quietly
    assert not (tmp_path / "state.json").exists()
    assert cam.current() == "0.1.0"


def test_power_cut_after_the_switch_is_finished(
    tmp_path: Path, key: tuple[Ed25519PrivateKey, Path]
) -> None:
    _, keys = key
    cam = Camera(tmp_path, healthy_versions={"0.1.0"})
    cam.install("0.1.0")
    (tmp_path / "opt" / "releases" / "0.2.0").mkdir(parents=True)
    cam.install("0.2.0")  # switched, then the power went
    cam.running = None
    (tmp_path / "state.json").write_text(json.dumps(
        {"state": "installing", "version": "0.2.0", "previous": "0.1.0", "was_capturing": True}
    ))  # fmt: skip
    make(cam, Channel(), keys).run_once()
    assert cam.current() == "0.1.0"
    assert state(cam)["state"] == "rolled_back"


def test_status_reports_the_updater_state(
    tmp_path: Path, key: tuple[Ed25519PrivateKey, Path]
) -> None:
    from allskyhub_agent.update.status import update_status
    from allskyhub_protocol import UpdateState

    assert update_status(tmp_path / "state.json") is None
    private, keys = key
    cam = Camera(tmp_path, healthy_versions={"0.1.0"})
    cam.install("0.1.0")
    ch = Channel()
    ch.publish(private, "0.2.0")
    make(cam, ch, keys).run_once()
    st = update_status(tmp_path / "state.json")
    assert st is not None
    assert (st.state, st.version, st.code) == (UpdateState.ROLLED_BACK, "0.2.0", "unhealthy")
    (tmp_path / "state.json").write_text('{"state": "weird"}')
    assert update_status(tmp_path / "state.json") is None


def test_asked_to_install_now_also_at_night(
    tmp_path: Path, key: tuple[Ed25519PrivateKey, Path]
) -> None:
    # Roadmap L14: "jetzt installieren" in the local UI does not wait for the day.
    private, keys = key
    cam = Camera(tmp_path, mode="night")
    cam.install("0.1.0")
    ch = Channel()
    ch.publish(private, "0.2.0")
    make(cam, ch, keys).run_once("now")
    assert cam.current() == "0.2.0"
    assert state(cam)["state"] == "installed"


def test_asked_to_roll_back(tmp_path: Path, key: tuple[Ed25519PrivateKey, Path]) -> None:
    private, keys = key
    cam = Camera(tmp_path)
    cam.install("0.1.0")
    ch = Channel()
    ch.publish(private, "0.2.0")
    make(cam, ch, keys).run_once()
    assert cam.current() == "0.2.0"
    make(cam, ch, keys).run_once("rollback")
    assert cam.current() == "0.1.0"
    assert cam.running == "0.1.0"
    st = state(cam)
    assert (st["state"], st["version"], st["code"], st["failed_version"]) == (
        "rolled_back", "0.2.0", "asked", "0.2.0",
    )  # fmt: skip
    make(cam, ch, keys).run_once()  # the timer does not put 0.2.0 back by itself
    assert cam.current() == "0.1.0"


def test_rollback_without_a_previous_release(
    tmp_path: Path, key: tuple[Ed25519PrivateKey, Path]
) -> None:
    _, keys = key
    cam = Camera(tmp_path)
    cam.install("0.1.0")
    make(cam, Channel(), keys).run_once("rollback")
    assert cam.current() == "0.1.0"
    assert state(cam)["code"] == "no_previous"


def test_read_request(tmp_path: Path) -> None:
    req = tmp_path / "update-request"
    assert read_request(req) is None
    req.write_text("rollback\n")
    assert read_request(req) == "rollback"
    assert not req.exists()  # read once
    req.write_text("rm -rf /\n")
    assert read_request(req) is None


# --- key revocation (SPEC §8 Key revocation) --------------------------------------------


def _b64(private: Ed25519PrivateKey) -> str:
    der = private.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return base64.b64encode(der).decode()


def publish_keys(
    ch: Channel,
    emergency: Ed25519PrivateKey,
    serial: int,
    revoked: list[Ed25519PrivateKey],
    added: list[Ed25519PrivateKey],
) -> None:
    body = json.dumps({
        "serial": serial, "issued_at": "2026-10-13T18:00:00Z",
        "revoked": [fingerprint(k.public_key()) for k in revoked],
        "added": [_b64(k) for k in added],
    }).encode()  # fmt: skip
    url = URL.rsplit("/", 1)[0] + "/keys.json"
    ch.files[url] = body
    ch.files[url + ".sig"] = emergency.sign(body)


@pytest.fixture
def emergency(key: tuple[Ed25519PrivateKey, Path]) -> Ed25519PrivateKey:
    private = Ed25519PrivateKey.generate()
    folder = key[1] / "emergency"
    folder.mkdir()
    (folder / "backup.pem").write_bytes(private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))  # fmt: skip
    return private


def test_emergency_key_signs_no_release(
    tmp_path: Path, key: tuple[Ed25519PrivateKey, Path], emergency: Ed25519PrivateKey
) -> None:
    cam = Camera(tmp_path)
    cam.install("0.1.0")
    ch = Channel()
    ch.publish(emergency, "0.2.0")
    make(cam, ch, key[1]).run_once()
    assert cam.current() == "0.1.0"
    assert state(cam)["code"] == "bad_signature"


def test_revoked_key_is_replaced_by_the_added_one(
    tmp_path: Path, key: tuple[Ed25519PrivateKey, Path], emergency: Ed25519PrivateKey
) -> None:
    main, keys = key
    new_main = Ed25519PrivateKey.generate()
    cam = Camera(tmp_path)
    cam.install("0.1.0")
    ch = Channel()
    publish_keys(ch, emergency, 1, revoked=[main], added=[new_main])
    ch.publish(main, "0.2.0")  # signed with the leaked key: refused
    make(cam, ch, keys).run_once()
    assert cam.current() == "0.1.0"
    assert state(cam)["code"] == "bad_signature"
    ch.publish(new_main, "0.2.0")
    make(cam, ch, keys).run_once()
    assert cam.current() == "0.2.0"


def test_key_list_cannot_be_rolled_back_or_faked(
    tmp_path: Path, key: tuple[Ed25519PrivateKey, Path], emergency: Ed25519PrivateKey
) -> None:
    main, keys = key
    cam = Camera(tmp_path)
    cam.install("0.1.0")
    ch = Channel()
    publish_keys(ch, emergency, 2, revoked=[main], added=[])
    make(cam, ch, keys).run_once()
    # The leaked key cannot sign a list, an older list does not count, and a list taken
    # off the channel stays revoked on the camera.
    publish_keys(ch, main, 3, revoked=[], added=[])
    ch.publish(main, "0.2.0")
    make(cam, ch, keys).run_once()
    publish_keys(ch, emergency, 1, revoked=[], added=[])
    make(cam, ch, keys).run_once()
    del ch.files[URL.rsplit("/", 1)[0] + "/keys.json"]
    make(cam, ch, keys).run_once()
    assert cam.current() == "0.1.0"
    assert not verify_signature(b"x", main.sign(b"x"), keys, tmp_path)
    assert verify_signature(b"x", main.sign(b"x"), keys)  # without the kept list


def test_system_steps_by_day_only(tmp_path: Path, key: tuple[Ed25519PrivateKey, Path]) -> None:
    # SPEC §8 System steps: they may restart the agent, so never at night.
    from allskyhub_agent.update.system import Result

    _, keys = key
    cam = Camera(tmp_path, mode="night")
    cam.install("0.1.0")
    calls: list[int] = []

    def system() -> Result:
        calls.append(1)
        return Result(done=["group gpio"], restart=True)

    up = make(cam, Channel(), keys)
    up.system = system
    up.run_once()
    assert calls == []
    assert cam.commands == []
    cam.mode = "day"
    up.run_once()
    assert calls == [1]
    assert ["systemctl", "restart", "allskyhub-agent.service"] in cam.commands
