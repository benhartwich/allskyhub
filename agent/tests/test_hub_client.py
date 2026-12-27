"""Hub client against a fake hub (SPEC §6): real Ed25519, real WebSocket, mocked HTTP."""

from __future__ import annotations

import asyncio
import contextlib
import json
import random
import stat
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import numpy as np
import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from allskyhub_agent.hub.backoff import MAX_S, Backoff
from allskyhub_agent.hub.client import HubConfig, HubSession
from allskyhub_agent.hub.identity import DeviceIdentity
from allskyhub_agent.hub.pairing import PairingState
from allskyhub_agent.hub.syncmark import MARGIN, SyncMark
from allskyhub_agent.live import LiveState
from allskyhub_agent.products.build import newest_products
from allskyhub_agent.store.images import ImageStore
from allskyhub_agent.store.linear import LinearStore
from allskyhub_agent.web.server import WebServer
from allskyhub_protocol import (
    Ack,
    Command,
    CommandName,
    Envelope,
    ErrorReply,
    Event,
    EventKind,
    EventLabel,
    FrameInfo,
    Hello,
    HubKey,
    Mode,
    NightDeleted,
    Products,
    Purpose,
    SetSettingsArgs,
    Status,
    b64url_decode,
    device_id_from_public_key,
    parse_envelope,
    signing_payload,
)

TZ = ZoneInfo("Europe/Vienna")
TS = datetime(2026, 10, 6, 20, 0, 5, tzinfo=UTC)


def test_identity_is_created_once_with_private_mode(tmp_path: Path) -> None:
    key = tmp_path / "sub" / "device.key"
    a = DeviceIdentity.load_or_create(key)
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    b = DeviceIdentity.load_or_create(key)
    assert a.device_id == b.device_id
    assert len(a.device_id) == 26


def test_backoff_doubles_with_jitter_and_caps() -> None:
    b = Backoff(random.Random(1))
    delays = [b.next() for _ in range(15)]
    assert 0.5 <= delays[0] <= 1.0
    assert 1.0 <= delays[1] <= 2.0
    assert all(d <= MAX_S for d in delays)
    assert delays[-1] >= MAX_S / 2
    b.reset()
    assert b.next() <= 1.0


def test_pairing_code_expires_locally() -> None:
    p = PairingState("a" * 26, "https://hub", "sim", "0.1.0")
    p.set_unpaired("ABCDEF", 60, now=100.0)
    assert p.info(now=130.0).pairing_code == "ABCDEF"
    assert p.info(now=130.0).expires_in == 30
    assert p.info(now=161.0).pairing_code is None
    p.set_paired()
    assert p.info(now=0.0).paired is True


@dataclass
class FakeHub:
    """HTTP side as an httpx MockTransport, WebSocket side as a real local server."""

    register_unpaired: int = 2
    close_code: int = 4403
    token_limited: int = 0  # answer this many token requests with 429
    token_times: list[float] = field(default_factory=list[float])
    public_key: bytes | None = None
    registers: int = 0
    tokens: int = 0
    nonces: set[str] = field(default_factory=set[str])
    uploads: list[tuple[str, str, bytes]] = field(default_factory=list[tuple[str, str, bytes]])
    upload_headers: list[dict[str, str]] = field(default_factory=list[dict[str, str]])
    received: list[Envelope] = field(default_factory=list[Envelope])
    ws_auth: list[str] = field(default_factory=list[str])
    hub_keys: list[dict[str, str]] = field(default_factory=list[dict[str, str]])
    commands: list[Command] = field(default_factory=list[Command])
    done: asyncio.Event = field(default_factory=asyncio.Event)
    replies: dict[str, Ack | ErrorReply] = field(default_factory=dict[str, Ack | ErrorReply])
    reply_order: list[Ack | ErrorReply | None] = field(
        default_factory=list[Ack | ErrorReply | None]
    )

    def _verify(self, purpose: Purpose, device_id: str, nonce: str, sig: str) -> bool:
        if nonce not in self.nonces or self.public_key is None:
            return False
        self.nonces.discard(nonce)
        try:
            Ed25519PublicKey.from_public_bytes(self.public_key).verify(
                b64url_decode(sig), signing_payload(purpose, device_id, nonce)
            )
        except InvalidSignature:
            return False
        return True

    def handle(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/device/v1/challenge":
            nonce = f"nonce-{len(self.nonces)}-{random.random():.12f}"
            self.nonces.add(nonce)
            return httpx.Response(200, json={"nonce": nonce, "expires_in": 300})
        if path == "/device/v1/register":
            body = json.loads(req.content)
            self.public_key = b64url_decode(body["public_key"])
            did = device_id_from_public_key(self.public_key)
            if not self._verify(Purpose.REGISTER, did, body["nonce"], body["signature"]):
                return httpx.Response(401, json={"detail": "bad signature"})
            self.registers += 1
            if self.registers <= self.register_unpaired:
                return httpx.Response(
                    200,
                    json={
                        "device_id": did,
                        "paired": False,
                        "pairing_code": "ABCDEF",
                        "expires_in": 900,
                    },
                )
            return httpx.Response(200, json={"device_id": did, "paired": True})
        if path == "/device/v1/token":
            self.token_times.append(time.monotonic())
            if self.token_limited > 0:
                self.token_limited -= 1
                return httpx.Response(429, headers={"Retry-After": "1"})
            body = json.loads(req.content)
            if not self._verify(Purpose.TOKEN, body["device_id"], body["nonce"], body["signature"]):
                return httpx.Response(401, json={"detail": "bad signature"})
            self.tokens += 1
            return httpx.Response(
                200,
                json={
                    "access_token": f"tok{self.tokens}",
                    "expires_in": 3600,
                    "hub_keys": self.hub_keys,
                },
            )
        if (
            path.startswith(("/device/v1/frames/", "/device/v1/products/", "/device/v1/events/"))
            and req.method == "PUT"
        ):
            assert req.headers["Authorization"].startswith("Bearer tok")
            self.uploads.append((path, req.url.params["variant"], req.content))
            self.upload_headers.append(dict(req.headers))
            return httpx.Response(204)
        return httpx.Response(404)

    async def ahandle(self, req: httpx.Request) -> httpx.Response:
        """For streamed bodies: read them first, then answer like `handle`."""
        await req.aread()
        return self.handle(req)

    async def ws_handler(self, ws: ServerConnection) -> None:
        assert ws.request is not None
        self.ws_auth.append(ws.request.headers["Authorization"])
        try:
            self.received.append(parse_envelope(await ws.recv()))  # hello
            sent: list[str] = []
            first = len(self.ws_auth) == 1  # commands only on the first connection
            for cmd in self.commands if first else []:
                env = Envelope.wrap(cmd, ts=TS)
                sent.append(env.id)
                await ws.send(env.model_dump_json())
            # Collect replies (status and frames may arrive in between), then a little more.
            deadline = asyncio.get_running_loop().time() + 5
            while asyncio.get_running_loop().time() < deadline:
                try:
                    env = parse_envelope(await asyncio.wait_for(ws.recv(), 0.5))
                except TimeoutError:
                    if len(self.replies) >= len(sent):
                        break
                    continue
                if isinstance(env.body, Ack | ErrorReply):
                    self.replies[env.body.ref] = env.body
                else:
                    self.received.append(env)
            if first:
                self.reply_order = [self.replies.get(i) for i in sent]
            await ws.close(self.close_code)
        except ConnectionClosed:
            pass
        finally:
            self.done.set()


def _store_with_frame(tmp_path: Path) -> tuple[ImageStore, str, str]:
    store = ImageStore(tmp_path / "data", TZ)
    s = store.save(np.zeros((90, 160, 3), dtype=np.uint8), TS)
    return store, s.night_id, s.name


def test_full_session_against_fake_hub(tmp_path: Path) -> None:
    store, night, name = _store_with_frame(tmp_path)
    live = LiveState()
    identity = DeviceIdentity.load_or_create(tmp_path / "device.key")
    hub = FakeHub()
    hub.commands = [
        Command(name=CommandName.UPLOAD_FRAME, args={"night_id": night, "name": name}),
        Command(
            name=CommandName.UPLOAD_FRAME,
            args={"night_id": night, "name": name, "variant": "thumb"},
        ),
        Command(name=CommandName.UPLOAD_FRAME, args={"night_id": night, "name": "gone.jpg"}),
        Command(name=CommandName.UPLOAD_FRAME, args={"night_id": "bad", "name": name}),
        Command(name=CommandName.FOCUS_MODE, args={"on": True}),
        Command(name=CommandName.RESTART),
    ]
    status = Status(mode=Mode.NIGHT, exposure_us=1, gain=0, mean=0.2, uptime_s=5, time_trusted=True)

    async def scenario() -> PairingState:
        async with serve(hub.ws_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = HubConfig(hub_url=f"http://127.0.0.1:{port}", register_interval_s=0.01)
            pairing = PairingState(identity.device_id, cfg.hub_url, "sim", "0.1.0")
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(hub.handle), base_url=cfg.hub_url
            ) as http:
                session = HubSession(
                    cfg, identity, pairing, store, live, "sim", "0.1.0", lambda: status, http
                )
                stop = asyncio.Event()
                task = asyncio.create_task(session.run(stop))
                await asyncio.wait_for(hub.done.wait(), 10)
                # 4403 sends the client back to pairing; it registers again (now paired).
                await asyncio.sleep(0.2)
                stop.set()
                await asyncio.wait_for(task, 10)
                return pairing

    pairing = asyncio.run(scenario())

    # Pairing: two unpaired answers with a code, then paired; after 4403 it registers again
    # and reconnects with a new token.
    assert hub.registers >= 4
    assert len(hub.ws_auth) >= 2
    assert hub.ws_auth[1] == "Bearer tok2"
    assert hub.ws_auth[0] == "Bearer tok1"
    hello = hub.received[0].body
    assert isinstance(hello, Hello)
    assert hello.device_id == identity.device_id

    kinds = [(r.TYPE, getattr(r, "code", None)) if r else None for r in hub.reply_order]
    assert kinds == [
        ("ack", None),
        ("ack", None),
        ("error", "not_found"),
        ("error", "invalid_args"),
        ("ack", None),
        ("error", "unsupported"),
    ]
    full = (store.images_dir / night / name).read_bytes()
    thumb = (store.images_dir / night / "thumbnails" / name).read_bytes()
    assert hub.uploads == [
        (f"/device/v1/frames/{night}/{name}", "full", full),
        (f"/device/v1/frames/{night}/{name}", "thumb", thumb),
    ]
    assert live.focus_mode is True
    assert any(isinstance(e.body, Status) for e in hub.received)
    assert pairing.info().connected is False


def test_frames_are_sent_while_connected_and_focus_frames_skipped(tmp_path: Path) -> None:
    store, night, name = _store_with_frame(tmp_path)
    identity = DeviceIdentity.load_or_create(tmp_path / "device.key")
    hub = FakeHub(register_unpaired=0, close_code=1000)
    frame = FrameInfo(
        captured_at=TS,
        night_id=night,
        name=name,
        mode=Mode.NIGHT,
        exposure_us=1000,
        gain=0,
        mean=0.2,
        sun_elevation=-30,
        profile="sim",
    )
    focus = frame.model_copy(update={"name": "focus.jpg"})

    async def scenario() -> None:
        async with serve(hub.ws_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = HubConfig(hub_url=f"http://127.0.0.1:{port}")
            pairing = PairingState(identity.device_id, cfg.hub_url, "sim", "0.1.0")
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(hub.handle), base_url=cfg.hub_url
            ) as http:
                session = HubSession(
                    cfg, identity, pairing, store, LiveState(), "sim", "0.1.0", lambda: None, http
                )
                session.offer_frame(frame)  # offline: dropped (SPEC §6.7)
                stop = asyncio.Event()
                task = asyncio.create_task(session.run(stop))
                while not pairing.info().connected:  # noqa: ASYNC110 - test polls shared state
                    await asyncio.sleep(0.01)
                session.offer_frame(focus)
                session.offer_frame(frame)
                await asyncio.wait_for(hub.done.wait(), 10)
                stop.set()
                await asyncio.wait_for(task, 10)

    asyncio.run(scenario())
    frames = [e.body for e in hub.received if isinstance(e.body, FrameInfo)]
    assert [f.name for f in frames] == [name]


@pytest.mark.parametrize("paired", [False, True])
def test_setup_endpoint(tmp_path: Path, paired: bool) -> None:
    pairing = PairingState("a" * 26, "https://allskyhub.org", "sim", "0.1.0")
    if paired:
        pairing.set_paired()
    else:
        pairing.set_unpaired("ABCDEF", 900, now=time.monotonic())
    web = WebServer(LiveState(), "127.0.0.1", 0, pairing)
    web.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{web.port}/api/setup", timeout=5) as r:
            body = json.loads(r.read())
    finally:
        web.stop()
    assert body["device_id"] == "a" * 26
    assert body["hub_url"] == "https://allskyhub.org"
    assert body["paired"] is paired
    assert body["pairing_code"] == (None if paired else "ABCDEF")


def test_products_announced_and_uploaded_streamed(tmp_path: Path) -> None:
    """SPEC §6.3/§6.5/§6.7: products after connect, upload_product streams the file."""
    store, night, _ = _store_with_frame(tmp_path)
    folder = store.night_dir(night)
    video = bytes(range(256)) * 9000  # ~2.3 MB, more than one 1 MB chunk
    (folder / "timelapse.mp4").write_bytes(video)
    (folder / "keogram.jpg").write_bytes(b"\xff\xd8keogram")
    (folder / "thumbnails" / "timelapse.jpg").write_bytes(b"\xff\xd8thumb")
    (folder / "products.json").write_text('{"duration_s": {"timelapse.mp4": 12.5}}')
    identity = DeviceIdentity.load_or_create(tmp_path / "device.key")
    hub = FakeHub(register_unpaired=0, close_code=1000)
    hub.commands = [
        Command(name=CommandName.UPLOAD_PRODUCT, args={"night_id": night, "name": "timelapse.mp4"}),
        Command(
            name=CommandName.UPLOAD_PRODUCT,
            args={"night_id": night, "name": "timelapse.mp4", "variant": "thumb"},
        ),
        Command(
            name=CommandName.UPLOAD_PRODUCT, args={"night_id": night, "name": "startrails.jpg"}
        ),
        Command(name=CommandName.UPLOAD_PRODUCT, args={"night_id": night, "name": "../x.jpg"}),
    ]

    async def scenario() -> None:
        async with serve(hub.ws_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = HubConfig(hub_url=f"http://127.0.0.1:{port}")
            pairing = PairingState(identity.device_id, cfg.hub_url, "sim", "0.1.0")
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(hub.ahandle), base_url=cfg.hub_url
            ) as http:
                session = HubSession(
                    cfg, identity, pairing, store, LiveState(), "sim", "0.1.0",
                    lambda: None, http, latest_products=lambda: newest_products(store),
                )  # fmt: skip
                stop = asyncio.Event()
                task = asyncio.create_task(session.run(stop))
                await asyncio.wait_for(hub.done.wait(), 10)
                stop.set()
                await asyncio.wait_for(task, 10)

    asyncio.run(scenario())
    announced = [e.body for e in hub.received if isinstance(e.body, Products)]
    assert announced, "no products message after connect"
    files = {p.name: p for p in announced[0].products}
    assert set(files) == {"keogram.jpg", "timelapse.mp4"}
    assert files["timelapse.mp4"].size == len(video)
    assert files["timelapse.mp4"].duration_s == 12.5
    assert files["timelapse.mp4"].thumbnail is True
    assert files["keogram.jpg"].thumbnail is False

    kinds = [(r.TYPE, getattr(r, "code", None)) if r else None for r in hub.reply_order]
    assert kinds == [
        ("ack", None),
        ("ack", None),
        ("error", "not_found"),
        ("error", "invalid_args"),
    ]
    # Product uploads run concurrently, so they may finish in any order.
    by_variant = {u[1]: (u, h) for u, h in zip(hub.uploads, hub.upload_headers, strict=True)}
    (path, _, body), headers = by_variant["full"]
    assert (path, body) == (f"/device/v1/products/{night}/timelapse.mp4", video)
    assert headers["content-type"] == "video/mp4"
    assert headers["content-length"] == str(len(video))
    (_, _, body), headers = by_variant["thumb"]
    assert body == b"\xff\xd8thumb"
    assert headers["content-type"] == "image/jpeg"


class _Events:
    def __init__(self, events: list[Event], pics: dict[tuple[str, bool], Path]) -> None:
        self.events = events
        self.pics = pics

    def current_events(self) -> list[Event]:
        return self.events

    def image_path(self, night: str, eid: str, thumbnail: bool) -> Path | None:
        return self.pics.get((eid, thumbnail))

    def original_path(self, night: str, eid: str) -> Path | None:
        return self.pics.get((eid + "#original", False))


def test_events_resent_after_connect_and_pictures_uploaded(tmp_path: Path) -> None:
    """SPEC §6.4/§6.5/§6.7: the current night's events after connect; upload_event."""
    store, night, _ = _store_with_frame(tmp_path)
    eid = "meteor-20261006T200005Z"
    ev = Event(
        id=eid, night_id=night, kind=EventKind.METEOR, start=TS, end=TS, confidence=0.7,
        has_image=True, data={"length_px": 120},
    )  # fmt: skip
    pic = tmp_path / "pic.jpg"
    pic.write_bytes(b"\xff\xd8meteor")
    thumb = tmp_path / "thumb.jpg"
    thumb.write_bytes(b"\xff\xd8thumb")
    whole = tmp_path / "frame.jpg"
    whole.write_bytes(b"\xff\xd8frame")
    pics = {(eid, False): pic, (eid, True): thumb, (eid + "#original", False): whole}
    events = _Events([ev], pics)
    identity = DeviceIdentity.load_or_create(tmp_path / "device.key")
    hub = FakeHub(register_unpaired=0, close_code=1000)
    hub.commands = [
        Command(
            name=CommandName.UPLOAD_EVENT,
            args={"night_id": night, "event_id": eid, "variant": "thumb"},
        ),
        Command(name=CommandName.UPLOAD_EVENT, args={"night_id": night, "event_id": eid}),
        Command(
            name=CommandName.UPLOAD_EVENT,
            args={"night_id": night, "event_id": "meteor-20261006T000000Z"},
        ),
        # SPEC §6.5, roadmap L28: the whole frame the event was found in.
        Command(
            name=CommandName.UPLOAD_EVENT,
            args={"night_id": night, "event_id": eid, "variant": "original"},
        ),
        Command(
            name=CommandName.UPLOAD_EVENT,
            args={"night_id": night, "event_id": "meteor-20261006T000000Z", "variant": "original"},
        ),
    ]

    async def scenario() -> None:
        async with serve(hub.ws_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = HubConfig(hub_url=f"http://127.0.0.1:{port}")
            pairing = PairingState(identity.device_id, cfg.hub_url, "sim", "0.1.0")
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(hub.handle), base_url=cfg.hub_url
            ) as http:
                session = HubSession(
                    cfg, identity, pairing, store, LiveState(), "sim", "0.1.0",
                    lambda: None, http, events=events,
                )  # fmt: skip
                stop = asyncio.Event()
                task = asyncio.create_task(session.run(stop))
                await asyncio.wait_for(hub.done.wait(), 10)
                stop.set()
                await asyncio.wait_for(task, 10)

    asyncio.run(scenario())
    sent = [e.body for e in hub.received if isinstance(e.body, Event)]
    assert sent == [ev]
    kinds = [(r.TYPE, getattr(r, "code", None)) if r else None for r in hub.reply_order]
    assert kinds == [
        ("ack", None), ("ack", None), ("error", "not_found"), ("ack", None), ("error", "not_found"),
    ]  # fmt: skip
    assert hub.uploads == [
        (f"/device/v1/events/{night}/{eid}", "thumb", b"\xff\xd8thumb"),
        (f"/device/v1/events/{night}/{eid}", "full", b"\xff\xd8meteor"),
        (f"/device/v1/events/{night}/{eid}", "original", b"\xff\xd8frame"),
    ]


def test_set_settings_command(tmp_path: Path) -> None:
    """SPEC §6.5: invalid args change nothing; valid ones are handed over, then ack."""
    store, _, _ = _store_with_frame(tmp_path)
    identity = DeviceIdentity.load_or_create(tmp_path / "device.key")
    hub = FakeHub(register_unpaired=0, close_code=1000)
    hub.commands = [
        Command(name=CommandName.SET_SETTINGS, args={"latitude": 48.0}),
        Command(
            name=CommandName.SET_SETTINGS,
            args={"latitude": 48.0, "longitude": 4.0, "night_delay_s": 5},
        ),
    ]
    got: list[SetSettingsArgs] = []

    async def scenario() -> None:
        async with serve(hub.ws_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = HubConfig(hub_url=f"http://127.0.0.1:{port}")
            pairing = PairingState(identity.device_id, cfg.hub_url, "sim", "0.1.0")
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(hub.handle), base_url=cfg.hub_url
            ) as http:
                session = HubSession(
                    cfg, identity, pairing, store, LiveState(), "sim", "0.1.0",
                    lambda: None, http, on_set_settings=got.append,
                )  # fmt: skip
                stop = asyncio.Event()
                task = asyncio.create_task(session.run(stop))
                await asyncio.wait_for(hub.done.wait(), 10)
                stop.set()
                await asyncio.wait_for(task, 10)

    asyncio.run(scenario())
    first, second = hub.reply_order
    assert isinstance(first, ErrorReply)
    assert first.code == "invalid_args"
    assert isinstance(second, Ack)
    assert len(got) == 1
    assert (got[0].latitude, got[0].longitude, got[0].night_delay_s) == (48.0, 4.0, 5)


class _Local:
    def __init__(self) -> None:
        self.keys: list[HubKey] = []
        self.verifiers: list[str | None] = []

    def set_hub_keys(self, keys: list[HubKey]) -> None:
        self.keys = keys

    def set_verifier(self, phc: str | None) -> None:
        self.verifiers.append(phc)


def test_hub_keys_and_local_access(tmp_path: Path) -> None:
    """SPEC §6.2 step 6 and §6.5 `local_access`: keys from the token, verifier by command."""
    store, _, _ = _store_with_frame(tmp_path)
    identity = DeviceIdentity.load_or_create(tmp_path / "device.key")
    hub = FakeHub(register_unpaired=0, close_code=1000)
    key = {"kid": "k1", "public_key": "A" * 43}
    hub.hub_keys = [key]
    good = "$argon2id$v=19$m=19456,t=2,p=1$c2FsdHNhbHRzYWx0$aGFzaGhhc2hoYXNoaGFzaA"
    weak = "$argon2id$v=19$m=4096,t=1,p=1$c2FsdHNhbHRzYWx0$aGFzaGhhc2hoYXNoaGFzaA"
    hub.commands = [
        Command(name=CommandName.LOCAL_ACCESS, args={"verifier": weak}),
        Command(name=CommandName.LOCAL_ACCESS, args={"verifier": good}),
        Command(name=CommandName.LOCAL_ACCESS, args={"verifier": None}),
    ]
    local = _Local()

    async def scenario() -> None:
        async with serve(hub.ws_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = HubConfig(hub_url=f"http://127.0.0.1:{port}")
            pairing = PairingState(identity.device_id, cfg.hub_url, "sim", "0.1.0")
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(hub.handle), base_url=cfg.hub_url
            ) as http:
                session = HubSession(
                    cfg, identity, pairing, store, LiveState(), "sim", "0.1.0",
                    lambda: None, http, local_access=local,
                )  # fmt: skip
                stop = asyncio.Event()
                task = asyncio.create_task(session.run(stop))
                await asyncio.wait_for(hub.done.wait(), 10)
                stop.set()
                await asyncio.wait_for(task, 10)

    asyncio.run(scenario())
    assert local.keys == [HubKey(**key)]
    weak_reply, good_reply, remove_reply = hub.reply_order
    assert isinstance(weak_reply, ErrorReply)
    assert weak_reply.code == "invalid_args"
    assert isinstance(good_reply, Ack)
    assert isinstance(remove_reply, Ack)
    assert local.verifiers == [good, None]


def test_hello_has_the_schema_and_set_settings_reports_bad_keys(tmp_path: Path) -> None:
    """SPEC §6.9: the schema goes out in hello; keys the device refuses are invalid_args."""
    from allskyhub_agent.profiles import get_profile
    from allskyhub_agent.settings_schema import build_schema, check

    store, _, _ = _store_with_frame(tmp_path)
    identity = DeviceIdentity.load_or_create(tmp_path / "device.key")
    hub = FakeHub(register_unpaired=0, close_code=1000)
    hub.commands = [
        Command(name=CommandName.SET_SETTINGS, args={"wb_r": 500}),
        Command(name=CommandName.SET_SETTINGS, args={"wb_r": None, "jpeg_quality": 95}),
    ]
    schema = build_schema(get_profile("zwo-asi678mc"))
    got: list[dict[str, object]] = []

    def on_set(a: SetSettingsArgs) -> list[str]:
        changes = a.model_dump(exclude_unset=True)
        bad = check(schema, changes)
        if not bad:
            got.append(changes)
        return bad

    async def scenario() -> None:
        async with serve(hub.ws_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = HubConfig(hub_url=f"http://127.0.0.1:{port}")
            pairing = PairingState(identity.device_id, cfg.hub_url, "sim", "0.1.0")
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(hub.handle), base_url=cfg.hub_url
            ) as http:
                session = HubSession(
                    cfg, identity, pairing, store, LiveState(), "sim", "0.1.0",
                    lambda: None, http, on_set_settings=on_set, settings_schema=lambda: schema,
                )  # fmt: skip
                stop = asyncio.Event()
                task = asyncio.create_task(session.run(stop))
                await asyncio.wait_for(hub.done.wait(), 10)
                stop.set()
                await asyncio.wait_for(task, 10)

    asyncio.run(scenario())
    hello = hub.received[0].body
    assert isinstance(hello, Hello)
    assert [s.key for s in hello.settings_schema] == [s.key for s in schema]
    bad, ok = hub.reply_order
    assert isinstance(bad, ErrorReply)
    assert (bad.code, bad.message) == ("invalid_args", "wb_r")
    assert isinstance(ok, Ack)
    assert got == [{"wb_r": None, "jpeg_quality": 95}]


def test_unknown_command_is_answered_unsupported(tmp_path: Path) -> None:
    """SPEC §6.1, §6.5: a command from a newer hub gets `unsupported`, not silence."""
    store, _, _ = _store_with_frame(tmp_path)
    identity = DeviceIdentity.load_or_create(tmp_path / "device.key")
    hub = FakeHub(register_unpaired=0, close_code=1000)
    replies: list[ErrorReply] = []

    async def handler(ws: ServerConnection) -> None:
        await ws.recv()  # hello
        await ws.send(
            '{"v":1,"type":"command","id":"cmd-1","ts":"2026-10-06T21:30:00Z",'
            '"body":{"name":"make_coffee","args":{}}}'
        )
        deadline = asyncio.get_running_loop().time() + 5
        while not replies and asyncio.get_running_loop().time() < deadline:
            with contextlib.suppress(TimeoutError):
                env = parse_envelope(await asyncio.wait_for(ws.recv(), 0.5))
                if isinstance(env.body, ErrorReply):
                    replies.append(env.body)
        await ws.close(1000)
        hub.done.set()

    async def scenario() -> None:
        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = HubConfig(hub_url=f"http://127.0.0.1:{port}")
            pairing = PairingState(identity.device_id, cfg.hub_url, "sim", "0.1.0")
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(hub.handle), base_url=cfg.hub_url
            ) as http:
                session = HubSession(
                    cfg, identity, pairing, store, LiveState(), "sim", "0.1.0", lambda: None, http
                )
                stop = asyncio.Event()
                task = asyncio.create_task(session.run(stop))
                await asyncio.wait_for(hub.done.wait(), 10)
                stop.set()
                await asyncio.wait_for(task, 10)

    asyncio.run(scenario())
    assert [(r.ref, r.code) for r in replies] == [("cmd-1", "unsupported")]


def test_imported_nights_are_announced_once(tmp_path: Path) -> None:
    """SPEC §6.7: an imported night's products and events go out, then it leaves the backlog."""
    from allskyhub_agent.detect.events import EventStore
    from allskyhub_agent.importer.backlog import Backlog
    from allskyhub_agent.products.build import night_products

    store, _, _ = _store_with_frame(tmp_path)
    old = "20260901"
    store.night_dir(old).mkdir(parents=True)
    (store.night_dir(old) / "keogram.jpg").write_bytes(b"\xff\xd8\xff")
    events = EventStore(store)
    start = datetime(2026, 9, 1, 22, 0, tzinfo=UTC)
    events.import_event(EventKind.METEOR, old, start, start, 0.7, {"frames": 1}, None)
    backlog = Backlog(tmp_path / "hub_backlog.json")
    backlog.add([old])
    identity = DeviceIdentity.load_or_create(tmp_path / "device.key")
    hub = FakeHub(register_unpaired=0, close_code=1000)

    async def scenario() -> None:
        async with serve(hub.ws_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = HubConfig(hub_url=f"http://127.0.0.1:{port}")
            pairing = PairingState(identity.device_id, cfg.hub_url, "sim", "0.1.0")
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(hub.handle), base_url=cfg.hub_url
            ) as http:
                session = HubSession(
                    cfg, identity, pairing, store, LiveState(), "sim", "0.1.0", lambda: None,
                    http, backlog=backlog, night_products=lambda n: night_products(store, n),
                    night_events=events.night_events,
                )  # fmt: skip
                stop = asyncio.Event()
                task = asyncio.create_task(session.run(stop))
                await asyncio.wait_for(hub.done.wait(), 10)
                stop.set()
                await asyncio.wait_for(task, 10)

    asyncio.run(scenario())
    bodies = [e.body for e in hub.received]
    products = [b for b in bodies if isinstance(b, Products)]
    assert [p.night_id for p in products] == [old]
    sent = [b for b in bodies if isinstance(b, Event)]
    assert [(e.night_id, e.imported) for e in sent] == [(old, True)]
    assert backlog.next() is None


def test_sky_logs_of_old_nights_reach_the_hub(tmp_path: Path) -> None:
    """SPEC §6.7: an imported night's sky log goes with it, in messages of at most 200
    samples; a night queued for its sky log alone sends nothing else."""
    from allskyhub_agent.importer.backlog import Backlog, queue_sky_logs
    from allskyhub_agent.products.build import night_products
    from allskyhub_protocol import MAX_SKY_LOG_SAMPLES, SkyLog, SkyMetrics

    store, running, _ = _store_with_frame(tmp_path)
    imported, offline = "20260901", "20260902"
    for night, count in ((imported, 450), (offline, 3), (running, 2)):
        start = datetime.strptime(night, "%Y%m%d").replace(tzinfo=UTC) + timedelta(hours=21)
        for k in range(count):
            store.append_sky(
                SkyMetrics(at=start + timedelta(seconds=30 * k), night_id=night,
                           cloud_cover=0.1, sqm_mag=21.3, stars=400)
            )  # fmt: skip
    (store.night_dir(imported) / "keogram.jpg").write_bytes(b"\xff\xd8\xff")
    (store.night_dir(offline) / "keogram.jpg").write_bytes(b"\xff\xd8\xff")
    backlog = Backlog(tmp_path / "hub_backlog.json")
    backlog.add([imported])
    # Once: the nights that are over and have a sky log; never the running one.
    assert store.sky_nights(TS) == [offline, imported]
    sky_backlog = queue_sky_logs(tmp_path, [offline])
    assert queue_sky_logs(tmp_path, [imported]).next() == offline  # queued only once
    identity = DeviceIdentity.load_or_create(tmp_path / "device.key")

    async def scenario(hub: FakeHub) -> None:
        async with serve(hub.ws_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = HubConfig(hub_url=f"http://127.0.0.1:{port}")
            pairing = PairingState(identity.device_id, cfg.hub_url, "sim", "0.1.0")
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(hub.handle), base_url=cfg.hub_url
            ) as http:
                session = HubSession(
                    cfg, identity, pairing, store, LiveState(), "sim", "0.1.0", lambda: None,
                    http, backlog=backlog, night_products=lambda n: night_products(store, n),
                    sky_backlog=sky_backlog, night_sky=store.read_sky,
                )  # fmt: skip
                stop = asyncio.Event()
                task = asyncio.create_task(session.run(stop))
                await asyncio.wait_for(hub.done.wait(), 10)
                stop.set()
                await asyncio.wait_for(task, 10)

    # One night per connection here (the fake hub hangs up before the next one is due).
    first, second = (FakeHub(register_unpaired=0, close_code=1000) for _ in range(2))
    asyncio.run(scenario(first))
    bodies = [e.body for e in first.received]
    logs = [b for b in bodies if isinstance(b, SkyLog)]
    assert [(b.night_id, len(b.samples)) for b in logs] == [
        (imported, MAX_SKY_LOG_SAMPLES), (imported, MAX_SKY_LOG_SAMPLES), (imported, 50),
    ]  # fmt: skip
    assert logs[0].samples[0].sqm_mag == 21.3
    assert [b.night_id for b in bodies if isinstance(b, Products)] == [imported]
    assert backlog.next() is None
    assert sky_backlog.next() == offline  # the imported nights go first

    asyncio.run(scenario(second))
    bodies = [e.body for e in second.received]
    logs = [b for b in bodies if isinstance(b, SkyLog)]
    assert [(b.night_id, len(b.samples)) for b in logs] == [(offline, 3)]
    assert not [b for b in bodies if isinstance(b, Products) and b.night_id == offline]
    assert sky_backlog.next() is None


def test_labels_both_ways(tmp_path: Path) -> None:
    """SPEC §6.4 Labels: all labels again after hello; `label_event` from the hub."""

    store, _, _ = _store_with_frame(tmp_path)
    identity = DeviceIdentity.load_or_create(tmp_path / "device.key")
    hub = FakeHub(register_unpaired=0, close_code=1000)
    mine = EventLabel(night_id="20261006", event_id="meteor-20261006T213000Z",
                      label="false_positive", reason="aircraft", at=TS)  # fmt: skip
    theirs = {"night_id": "20261006", "event_id": "meteor-20261006T214000Z",
              "label": "confirmed", "at": "2026-10-07T08:00:00Z"}  # fmt: skip
    unknown = theirs | {"event_id": "meteor-20261006T220000Z"}
    hub.commands = [
        Command(name=CommandName.LABEL_EVENT, args=theirs),
        Command(name=CommandName.LABEL_EVENT, args=unknown),
        Command(name=CommandName.LABEL_EVENT, args={"label": "nonsense"}),
    ]
    stored: list[EventLabel] = []

    def on_label(label: EventLabel) -> bool:
        if label.event_id != theirs["event_id"]:
            return False
        stored.append(label)
        return True

    async def scenario() -> None:
        async with serve(hub.ws_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = HubConfig(hub_url=f"http://127.0.0.1:{port}")
            pairing = PairingState(identity.device_id, cfg.hub_url, "sim", "0.1.0")
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(hub.handle), base_url=cfg.hub_url
            ) as http:
                session = HubSession(
                    cfg, identity, pairing, store, LiveState(), "sim", "0.1.0",
                    lambda: None, http, resend=lambda _: [mine, NightDeleted(night_id="20261001")],
                    on_label=on_label,
                )  # fmt: skip
                stop = asyncio.Event()
                task = asyncio.create_task(session.run(stop))
                await asyncio.wait_for(hub.done.wait(), 10)
                stop.set()
                await asyncio.wait_for(task, 10)

    asyncio.run(scenario())
    bodies = [e.body for e in hub.received]
    assert mine in bodies
    assert NightDeleted(night_id="20261001") in bodies
    ok, missing, bad = hub.reply_order
    assert isinstance(ok, Ack)
    assert isinstance(missing, ErrorReply)
    assert missing.code == "not_found"
    assert isinstance(bad, ErrorReply)
    assert bad.code == "invalid_args"
    assert [s.label for s in stored] == ["confirmed"]


def _run_for(hub: FakeHub, tmp_path: Path, seconds: float) -> None:
    store, _, _ = _store_with_frame(tmp_path)
    identity = DeviceIdentity.load_or_create(tmp_path / "device.key")
    status = Status(mode=Mode.NIGHT, exposure_us=1, gain=0, mean=0.2, uptime_s=5, time_trusted=True)

    async def scenario() -> None:
        async with serve(hub.ws_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = HubConfig(hub_url=f"http://127.0.0.1:{port}", register_interval_s=0.01)
            pairing = PairingState(identity.device_id, cfg.hub_url, "sim", "0.1.0")
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(hub.handle), base_url=cfg.hub_url
            ) as http:
                session = HubSession(
                    cfg, identity, pairing, store, LiveState(), "sim", "0.1.0", lambda: status,
                    http,
                )  # fmt: skip
                stop = asyncio.Event()
                task = asyncio.create_task(session.run(stop))
                await asyncio.sleep(seconds)
                stop.set()
                await asyncio.wait_for(task, 10)

    asyncio.run(scenario())


def test_token_refused_right_away_backs_off(tmp_path: Path) -> None:
    """SPEC §6.1: a hub that closes every session at once with 4401 is not asked for a new
    token at once each time (2026-10-13: the camera ran into the hub's token limit)."""
    hub = FakeHub(register_unpaired=0, close_code=4401)
    _run_for(hub, tmp_path, 3.2)
    # Each session lasts about 0.5 s; without backoff that would be 6 or more tokens.
    assert 2 <= len(hub.token_times) <= 3


def test_too_many_requests_waits_for_retry_after(tmp_path: Path) -> None:
    hub = FakeHub(register_unpaired=0, close_code=1000, token_limited=1)
    _run_for(hub, tmp_path, 1.6)
    assert len(hub.token_times) >= 2
    assert hub.token_times[1] - hub.token_times[0] >= 0.99  # Retry-After: 1, not 0.5 s


def test_slow_frame_upload_does_not_hold_up_the_connection(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """2026-11-20: ~1 MB storm frames over weak WLAN did not get through in 30 s; the upload
    held the reader, the connection dropped every minute and nothing said why. Now other
    commands are answered meanwhile, pictures go one at a time, and the end is logged."""
    store, night, name = _store_with_frame(tmp_path)
    live = LiveState()
    identity = DeviceIdentity.load_or_create(tmp_path / "device.key")
    hub = FakeHub(register_unpaired=0, close_code=1000)
    hub.commands = [
        Command(name=CommandName.UPLOAD_FRAME, args={"night_id": night, "name": name}),
        Command(
            name=CommandName.UPLOAD_FRAME,
            args={"night_id": night, "name": name, "variant": "thumb"},
        ),
        Command(name=CommandName.FOCUS_MODE, args={"on": True}),
        # No event source: not_found at once, an event does not wait for the frames.
        Command(name=CommandName.UPLOAD_EVENT, args={"night_id": night, "event_id": "x"}),
    ]
    running: list[int] = []
    most: list[int] = [0]

    async def slow(req: httpx.Request) -> httpx.Response:
        if req.url.path.startswith("/device/v1/frames/"):
            running.append(1)
            most[0] = max(most[0], len(running))
            await asyncio.sleep(0.6)
            running.pop()
        return await hub.ahandle(req)

    async def scenario() -> None:
        async with serve(hub.ws_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = HubConfig(hub_url=f"http://127.0.0.1:{port}")
            pairing = PairingState(identity.device_id, cfg.hub_url, "sim", "0.1.0")
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(slow), base_url=cfg.hub_url
            ) as http:
                session = HubSession(
                    cfg, identity, pairing, store, live, "sim", "0.1.0", lambda: None, http
                )
                stop = asyncio.Event()
                task = asyncio.create_task(session.run(stop))
                await asyncio.wait_for(hub.done.wait(), 10)
                stop.set()
                await asyncio.wait_for(task, 10)

    with caplog.at_level("INFO", logger="allskyhub_agent.hub.client"):
        asyncio.run(scenario())
    acks = [r.TYPE if r else None for r in hub.reply_order]
    assert acks == ["ack", "ack", "ack", "error"]
    # The focus command was answered first, while the frames were still on their way.
    focus = hub.reply_order[2]
    assert focus is not None
    assert next(iter(hub.replies)) == focus.ref
    event = hub.reply_order[3]
    assert event is not None
    assert list(hub.replies).index(event.ref) == 1
    assert [u[1] for u in hub.uploads] == ["full", "thumb"]
    assert most[0] == 1
    assert "hub connection closed" in caplog.text


def test_labels_go_again_only_since_the_last_connection_that_stayed_up(tmp_path: Path) -> None:
    """SPEC §6.4 Labels: after a reconnect only the labels set while offline (2026-11-20:
    all 4056 of 35 nights after every reconnect held up the hub for a minute)."""
    store, _, _ = _store_with_frame(tmp_path)
    identity = DeviceIdentity.load_or_create(tmp_path / "device.key")
    hub = FakeHub(register_unpaired=0, close_code=1000)
    mark = SyncMark(tmp_path / "data" / "hub-labels-synced")
    asked: list[datetime | None] = []
    twice = threading.Event()

    def resend(since: datetime | None) -> list[EventLabel | NightDeleted]:
        asked.append(since)
        if len(asked) >= 2:
            twice.set()
        return []

    async def scenario() -> None:
        async with serve(hub.ws_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = HubConfig(hub_url=f"http://127.0.0.1:{port}", stable_s=0.0)
            pairing = PairingState(identity.device_id, cfg.hub_url, "sim", "0.1.0")
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(hub.handle), base_url=cfg.hub_url
            ) as http:
                session = HubSession(
                    cfg, identity, pairing, store, LiveState(), "sim", "0.1.0",
                    lambda: None, http, resend=resend, synced=mark,
                )  # fmt: skip
                stop = asyncio.Event()
                task = asyncio.create_task(session.run(stop))
                assert await asyncio.to_thread(twice.wait, 10)
                stop.set()
                await asyncio.wait_for(task, 10)

    before = datetime.now(UTC)
    asyncio.run(scenario())
    assert asked[0] is None  # never synced: all of them
    second = asked[1]
    assert second is not None
    assert before - MARGIN <= second <= datetime.now(UTC) - MARGIN


def test_sync_mark_survives_and_ignores_garbage(tmp_path: Path) -> None:
    mark = SyncMark(tmp_path / "m")
    assert mark.get() is None
    at = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    mark.set(at)
    assert SyncMark(tmp_path / "m").get() == at - MARGIN
    mark.start(at + timedelta(days=5))  # a mark is there: kept
    assert mark.get() == at - MARGIN
    (tmp_path / "m").write_text("nonsense")
    assert mark.get() is None
    fresh = SyncMark(tmp_path / "new")
    fresh.start(at)
    assert fresh.get() == at - timedelta(days=1) - MARGIN


def test_estimated_nights_reach_the_hub_once(tmp_path: Path) -> None:
    """SPEC §5.1, §6.7 "Estimated nights": a past night's `estimate.json` goes to the hub
    once, again when the file changed; a night that cannot be judged goes as null."""
    import os

    from allskyhub_agent.importer.backlog import EstimateQueue
    from allskyhub_protocol import NightEstimate

    store, running, _ = _store_with_frame(tmp_path)
    clear, unjudged, broken = "20260301", "20260302", "20260303"
    for night, text in (
        (clear, '{"clear_hours": 5.5, "method": "stars-1"}'),
        (unjudged, '{"clear_hours": null, "method": "stars-1"}'),
        (broken, '{"clear_hours": 99, "method": "stars-1"}'),
        (running, '{"clear_hours": 1.0, "method": "stars-1"}'),
    ):
        store.night_dir(night).mkdir(parents=True, exist_ok=True)
        (store.night_dir(night) / "estimate.json").write_text(text)
    assert store.read_estimate(clear) == NightEstimate(
        night_id=clear, clear_hours=5.5, method="stars-1"
    )
    assert store.read_estimate(broken) is None
    assert set(store.estimates(TS)) == {clear, unjudged, broken}  # never the running night
    clock = [0.0]

    def queue() -> EstimateQueue:
        return EstimateQueue(
            tmp_path / "hub_estimates_sent.json", lambda: store.estimates(TS),
            rescan_s=600, monotonic=lambda: clock[0],
        )  # fmt: skip

    identity = DeviceIdentity.load_or_create(tmp_path / "device.key")

    async def scenario(hub: FakeHub, estimates: EstimateQueue) -> None:
        async with serve(hub.ws_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = HubConfig(hub_url=f"http://127.0.0.1:{port}", backlog_interval_s=0.01)
            pairing = PairingState(identity.device_id, cfg.hub_url, "sim", "0.1.0")
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(hub.handle), base_url=cfg.hub_url
            ) as http:
                session = HubSession(
                    cfg, identity, pairing, store, LiveState(), "sim", "0.1.0", lambda: None,
                    http, estimates=estimates, night_estimate=store.read_estimate,
                )  # fmt: skip
                stop = asyncio.Event()
                task = asyncio.create_task(session.run(stop))
                for _ in range(200):
                    if estimates.next() is None:
                        break
                    await asyncio.sleep(0.05)
                stop.set()
                await asyncio.wait_for(task, 10)

    def sent(hub: FakeHub) -> list[tuple[str, float | None]]:
        bodies = [e.body for e in hub.received]
        return [(b.night_id, b.clear_hours) for b in bodies if isinstance(b, NightEstimate)]

    first = FakeHub(register_unpaired=0)
    asyncio.run(scenario(first, queue()))
    assert sent(first) == [(clear, 5.5), (unjudged, None)]  # the unreadable one is left out

    # After a restart nothing goes again; a rewritten file does, once the queue looks again.
    again = queue()
    assert again.next() is None
    path = store.night_dir(clear) / "estimate.json"
    path.write_text('{"clear_hours": 6.25, "method": "stars-2"}')
    os.utime(path, ns=(1, 1))
    assert again.next() is None  # not before the next scan
    clock[0] = 601.0
    second = FakeHub(register_unpaired=0)
    asyncio.run(scenario(second, again))
    assert sent(second) == [(clear, 6.25)]


def test_linear_frame_is_uploaded_and_deleted(tmp_path: Path) -> None:
    """SPEC §6.5, §4.15: `variant: linear` uploads the linear file as PNG and deletes it
    after the hub's answer; the next one then waits in memory and is uploaded from there.
    A product has no linear variant."""
    store, night, name = _store_with_frame(tmp_path)
    linear = LinearStore(tmp_path / "data")
    rgb = np.full((4, 6, 3), 700, dtype=np.uint16)
    assert linear.save(night, name, rgb)  # the hub has not fetched yet: on the card
    on_card = linear.read(night, name)
    assert on_card is not None
    identity = DeviceIdentity.load_or_create(tmp_path / "device.key")
    hub = FakeHub(register_unpaired=0, close_code=1000)
    args = {"night_id": night, "name": name, "variant": "linear"}
    hub.commands = [
        Command(name=CommandName.UPLOAD_FRAME, args=args),
        Command(name=CommandName.UPLOAD_FRAME, args=args),  # gone by now
        Command(name=CommandName.UPLOAD_PRODUCT, args={**args, "name": "keogram.jpg"}),
    ]

    async def scenario() -> None:
        async with serve(hub.ws_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = HubConfig(hub_url=f"http://127.0.0.1:{port}", register_interval_s=0.01)
            pairing = PairingState(identity.device_id, cfg.hub_url, "sim", "0.1.0")
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(hub.handle), base_url=cfg.hub_url
            ) as http:
                session = HubSession(
                    cfg, identity, pairing, store, LiveState(), "sim", "0.1.0", lambda: None,
                    http, linear=linear,
                )  # fmt: skip
                stop = asyncio.Event()
                task = asyncio.create_task(session.run(stop))
                await asyncio.wait_for(hub.done.wait(), 10)
                stop.set()
                await asyncio.wait_for(task, 10)

    asyncio.run(scenario())
    kinds = [(r.TYPE, getattr(r, "code", None)) if r else None for r in hub.reply_order]
    assert kinds == [("ack", None), ("error", "not_found"), ("error", "invalid_args")]
    assert hub.uploads == [(f"/device/v1/frames/{night}/{name}", "linear", on_card)]
    assert hub.upload_headers[0]["content-type"] == "image/png"
    assert hub.upload_headers[0]["content-length"] == str(len(on_card))
    assert linear.path_for(night, name) is None
    # The hub fetches now: the next frame waits in memory, not on the card.
    assert linear.save(night, "next.jpg", rgb)
    assert linear.path_for(night, "next.jpg") is None


@pytest.mark.parametrize(("updater", "code"), [(True, None), (False, "not_found")])
def test_update_command_asks_the_updater(tmp_path: Path, updater: bool, code: str | None) -> None:
    """SPEC §6.5 update: ack once the request is left, not_found without an updater."""
    store, _, _ = _store_with_frame(tmp_path)
    asked: list[bool] = []

    def on_update() -> bool:
        asked.append(True)
        return updater

    async def scenario() -> Ack | ErrorReply:
        identity = DeviceIdentity.load_or_create(tmp_path / "device.key")
        cfg = HubConfig(hub_url="http://127.0.0.1:1")
        pairing = PairingState(identity.device_id, cfg.hub_url, "sim", "0.1.0")
        async with httpx.AsyncClient() as http:
            session = HubSession(
                cfg, identity, pairing, store, LiveState(), "sim", "0.1.0", lambda: None, http,
                on_update=on_update,
            )  # fmt: skip
            cmd = Command(name=CommandName.UPDATE)
            return await session._command("cmd-1", cmd, "token")  # pyright: ignore[reportPrivateUsage]

    reply = asyncio.run(scenario())
    assert asked == [True]
    assert getattr(reply, "code", None) == code
