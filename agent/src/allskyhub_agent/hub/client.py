"""Hub client (SPEC §6): register until paired, get a token, keep a WebSocket, upload on request.

Runs in its own thread with its own asyncio loop, so the capture loop never waits for the
network (architecture rule 1). The capture loop only calls `HubClient.notify_frame()`, which
never blocks; while the hub is unreachable frames are dropped, not queued (SPEC §6.7).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, cast

import httpx
from pydantic import ValidationError
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

from allskyhub_agent.hub.backoff import Backoff
from allskyhub_agent.hub.identity import DeviceIdentity
from allskyhub_agent.hub.pairing import PairingState
from allskyhub_agent.hub.syncmark import SyncMark
from allskyhub_agent.importer.backlog import Backlog, EstimateQueue
from allskyhub_agent.live import LiveState
from allskyhub_agent.products.build import product_path
from allskyhub_agent.runner import FOCUS_FRAME_NAME
from allskyhub_agent.store.images import ImageStore
from allskyhub_agent.store.linear import LinearStore
from allskyhub_protocol import (
    MAX_SKY_LOG_SAMPLES,
    Ack,
    Aircraft,
    ChallengeRequest,
    ChallengeResponse,
    CloseCode,
    Command,
    CommandName,
    Envelope,
    ErrorCode,
    ErrorReply,
    Event,
    EventLabel,
    EventVariant,
    FrameInfo,
    FrameVariant,
    Hello,
    HubKey,
    LocalAccessArgs,
    NightDeleted,
    NightEstimate,
    Products,
    Purpose,
    RegisterRequest,
    RegisterResponse,
    SetSettingsArgs,
    SettingSpec,
    SkyLog,
    SkyMetrics,
    Status,
    TokenRequest,
    TokenResponse,
    UploadEventArgs,
    UploadFrameArgs,
    UploadProductArgs,
    parse_envelope,
)

log = logging.getLogger(__name__)

CAPABILITIES = [
    "upload_frame",
    "upload_product",
    "upload_event",
    "focus_mode",
    "set_settings",
    "local_access",
    "label_event",
    "update",
]


def _retry_after(exc: Exception) -> float:
    """Seconds a 429 or 503 asks to wait (Retry-After in seconds), else 0; at most 1 h."""
    if not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code not in (429, 503):
        return 0.0
    try:
        return min(3600.0, max(0.0, float(exc.response.headers.get("retry-after", "0"))))
    except ValueError:
        return 0.0


_UPLOADS = frozenset(
    {CommandName.UPLOAD_PRODUCT, CommandName.UPLOAD_FRAME, CommandName.UPLOAD_EVENT}
)


@dataclass(frozen=True)
class HubConfig:
    hub_url: str = "https://allskyhub.org"
    register_interval_s: float = 5.0
    status_interval_s: float = 60.0
    # Imported nights are announced one per interval (SPEC §6.7).
    backlog_interval_s: float = 1.0
    replaced_wait_s: float = 300.0
    # A session counts as working once it stayed up this long; only then the backoff starts
    # anew, and a 4401 right after connecting waits like any other failure (SPEC §6.1).
    stable_s: float = 60.0
    http_timeout_s: float = 30.0
    # A frame or event picture over a poor uplink (2026-11-20: ~1 MB storm frames over weak
    # WLAN took minutes): sending it may take this long, one at a time.
    picture_timeout_s: float = 300.0
    # Keepalive pings may wait behind such an upload on the same uplink.
    ping_timeout_s: float = 60.0

    @property
    def ws_url(self) -> str:
        base = self.hub_url.rstrip("/")
        if base.startswith("https://"):
            base = "wss://" + base.removeprefix("https://")
        elif base.startswith("http://"):
            base = "ws://" + base.removeprefix("http://")
        return base + "/device/v1/ws"


class WebSocketLike(Protocol):
    async def send(self, message: str) -> None: ...
    async def recv(self) -> str | bytes: ...
    def __aiter__(self) -> AsyncIterator[str | bytes]: ...


Connector = Callable[[str, str], AbstractAsyncContextManager[WebSocketLike]]


def default_connector(url: str, token: str) -> AbstractAsyncContextManager[WebSocketLike]:
    return ws_connect(  # pyright: ignore[reportReturnType]
        url,
        additional_headers={"Authorization": f"Bearer {token}"},
        open_timeout=30,
        ping_timeout=HubConfig.ping_timeout_s,
    )


def _closed(exc: ConnectionClosed) -> int | None:
    """The hub's close code; says why the connection ended (2026-11-20: it ended every
    minute and nothing in the journal said so)."""
    rcvd, sent = exc.rcvd, exc.sent
    log.info(
        "hub connection closed: received %s, sent %s",
        f"{rcvd.code} {rcvd.reason}".strip() if rcvd else "nothing",
        f"{sent.code} {sent.reason}".strip() if sent else "nothing",
    )
    return rcvd.code if rcvd else None


class _NotPaired(Exception):
    pass


def _unknown_command_ref(raw: str | bytes) -> str | None:
    """The envelope id of a command that could not be parsed, else None."""
    try:
        data: object = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    d = cast(dict[str, Any], data)
    ref = d.get("id")
    if d.get("type") != "command" or not isinstance(ref, str) or not ref:
        return None
    return ref


def _now() -> datetime:
    return datetime.now(UTC)


class EventSource(Protocol):
    """Where the session gets events and their pictures (the detection worker's store)."""

    def current_events(self) -> list[Event]: ...

    def image_path(self, night: str, eid: str, thumbnail: bool) -> Path | None: ...

    def original_path(self, night: str, eid: str) -> Path | None: ...


class LocalAccess(Protocol):
    """The local login's store (SPEC §7.4), written from the hub connection."""

    def set_hub_keys(self, keys: list[HubKey]) -> None: ...

    def set_verifier(self, phc: str | None) -> None: ...


class HubSession:
    """The connection logic; `HubClient` runs it in a thread."""

    def __init__(
        self,
        cfg: HubConfig,
        identity: DeviceIdentity,
        pairing: PairingState,
        store: ImageStore,
        live: LiveState,
        profile: str,
        agent_version: str,
        status: Callable[[], Status | None],
        http: httpx.AsyncClient,
        connect: Connector = default_connector,
        monotonic: Callable[[], float] = time.monotonic,
        latest_products: Callable[[], Products | None] | None = None,
        events: EventSource | None = None,
        on_set_settings: Callable[[SetSettingsArgs], list[str] | None] | None = None,
        local_access: LocalAccess | None = None,
        settings_schema: Callable[[], list[SettingSpec]] | None = None,
        backlog: Backlog | None = None,
        night_products: Callable[[str], Products | None] | None = None,
        night_events: Callable[[str], list[Event]] | None = None,
        sky_backlog: Backlog | None = None,
        night_sky: Callable[[str], list[SkyMetrics]] | None = None,
        estimates: EstimateQueue | None = None,
        night_estimate: Callable[[str], NightEstimate | None] | None = None,
        resend: Callable[[datetime | None], list[EventLabel | NightDeleted]] | None = None,
        on_label: Callable[[EventLabel], bool] | None = None,
        synced: SyncMark | None = None,
        linear: LinearStore | None = None,
        on_update: Callable[[], bool] | None = None,
    ) -> None:
        self._cfg = cfg
        self._on_update = on_update  # SPEC §6.5 update: False without an updater
        self._linear = linear  # SPEC §4.15: the linear frames the hub may fetch
        # SPEC §6.4 Labels, §7: the owner's labels and deleted nights, sent again after
        # every hello (the hub keeps the newest); `on_label` stores one from the hub and says
        # whether the event is known.
        self._resend = resend
        self._on_label = on_label
        # Labels go again only from this mark on, moved after every connection that stayed up.
        self._synced = synced
        self._messages: list[EventLabel | NightDeleted | Aircraft] = []
        self._backlog = backlog
        self._night_products = night_products
        self._night_events = night_events
        self._sky_backlog = sky_backlog
        self._night_sky = night_sky
        self._estimates = estimates
        self._night_estimate = night_estimate
        self._settings_schema = settings_schema
        self._local_access = local_access
        self._id = identity
        self._pairing = pairing
        self._store = store
        self._live = live
        self._profile = profile
        self._version = agent_version
        self._status = status
        self._http = http
        self._connect = connect
        self._monotonic = monotonic
        self._frames: asyncio.Queue[FrameInfo] | None = None
        self._latest_products = latest_products
        self._events_src = events
        self._on_set_settings = on_set_settings
        # Events wait here until the writer sends them (SPEC §6.4).
        self._events: list[Event] = []
        # Products wait here until the writer sends them; a newer night replaces an older one.
        self._products: Products | None = None
        self._uploads: set[asyncio.Task[None]] = set()
        # Frame and event pictures one at a time per kind, in the hub's order: on a poor uplink
        # more at once only slow each other down. Frames have their own lane, so the newest
        # frame does not wait behind a night's event originals (~1 MB each; 2026-11-20: 224
        # meteor originals asked for again after every reconnect).
        self._pictures = {
            CommandName.UPLOAD_FRAME: asyncio.Lock(),
            CommandName.UPLOAD_EVENT: asyncio.Lock(),
        }
        self._backoff = Backoff()

    # --- called from the capture thread via HubClient -------------------------------------
    def offer_frame(self, info: FrameInfo) -> None:
        """Queue a frame for the open connection; dropped when offline or the queue is full."""
        q = self._frames
        if q is None or info.name == FOCUS_FRAME_NAME:
            return
        if q.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                q.get_nowait()
        q.put_nowait(info)

    def offer_products(self, products: Products) -> None:
        """Announce a night's products on the open connection (SPEC §6.3)."""
        if self._frames is not None:
            self._products = products

    def offer_event(self, event: Event) -> None:
        """Send a detection on the open connection; after a reconnect it is resent anyway."""
        if self._frames is not None:
            self._events.append(event)

    def offer_message(self, body: EventLabel | NightDeleted | Aircraft) -> None:
        """A label or a deleted night; after a reconnect all are resent anyway."""
        if self._frames is not None:
            self._messages.append(body)

    # --- main loop ---------------------------------------------------------------------
    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            delay = 0.0
            try:
                await self._until_paired(stop)
                if stop.is_set():
                    return
                token = await self._token()
                started, started_at = self._monotonic(), _now()
                code = await self._session(token, stop)
                if self._monotonic() - started >= self._cfg.stable_s:
                    self._backoff.reset()
                    if self._synced is not None:
                        await asyncio.to_thread(self._synced.set, started_at)
                if code == CloseCode.REPLACED:
                    log.warning("another connection of this device took over; waiting")
                    delay = self._cfg.replaced_wait_s
                elif code == CloseCode.UNPAIRED:
                    log.info("device was removed from its account; pairing again")
                    self._pairing.set_unpaired(None, None, self._monotonic())
                elif code != CloseCode.REAUTH or self._monotonic() - started < self._cfg.stable_s:
                    # A token refused right away again and again must not run into the
                    # hub's token limit: only an expired token is renewed at once.
                    delay = self._backoff.next()
            except _NotPaired:
                self._pairing.set_unpaired(None, None, self._monotonic())
            except (httpx.HTTPError, OSError, WebSocketException, ValidationError) as exc:
                log.info("hub not reachable: %s", exc)
                delay = max(self._backoff.next(), _retry_after(exc))
            if delay > 0:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), delay)

    async def _nonce(self) -> str:
        r = await self._http.post(
            "/device/v1/challenge",
            json=ChallengeRequest(device_id=self._id.device_id).model_dump(),
        )
        r.raise_for_status()
        return ChallengeResponse.model_validate_json(r.content).nonce

    async def _until_paired(self, stop: asyncio.Event) -> None:
        """SPEC §6.2 steps 2-4: register every few seconds until the hub says paired."""
        while not stop.is_set():
            nonce = await self._nonce()
            body = RegisterRequest(
                public_key=self._id.public_key_b64,
                profile=self._profile,
                agent_version=self._version,
                nonce=nonce,
                signature=self._id.sign(Purpose.REGISTER, nonce),
            )
            r = await self._http.post("/device/v1/register", json=body.model_dump())
            r.raise_for_status()
            reg = RegisterResponse.model_validate_json(r.content)
            if reg.paired:
                self._pairing.set_paired()
                return
            self._pairing.set_unpaired(reg.pairing_code, reg.expires_in, self._monotonic())
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), self._cfg.register_interval_s)

    async def _token(self) -> str:
        nonce = await self._nonce()
        body = TokenRequest(
            device_id=self._id.device_id,
            nonce=nonce,
            signature=self._id.sign(Purpose.TOKEN, nonce),
        )
        r = await self._http.post("/device/v1/token", json=body.model_dump())
        if r.status_code == 403:
            raise _NotPaired
        r.raise_for_status()
        resp = TokenResponse.model_validate_json(r.content)
        if self._local_access is not None:
            # SPEC §6.2 step 6: every token answer replaces the stored hub keys.
            await asyncio.to_thread(self._local_access.set_hub_keys, list(resp.hub_keys))
        return resp.access_token

    async def _session(self, token: str, stop: asyncio.Event) -> int | None:
        """One WebSocket connection; returns the close code (None if we stopped)."""
        try:
            async with self._connect(self._cfg.ws_url, token) as ws:
                self._frames = asyncio.Queue(maxsize=10)
                self._pairing.set_connected(True)
                await self._send(
                    ws,
                    Hello(
                        device_id=self._id.device_id,
                        profile=self._profile,
                        agent_version=self._version,
                        capabilities=CAPABILITIES,
                        settings_schema=self._settings_schema() if self._settings_schema else [],
                    ),
                )
                if self._latest_products is not None:
                    # SPEC §6.7: the newest night's products after every (re)connect.
                    self._products = await asyncio.to_thread(self._latest_products)
                if self._events_src is not None:
                    # SPEC §6.4/§6.7: the current night's events again; the hub upserts.
                    self._events = await asyncio.to_thread(self._events_src.current_events)
                if self._resend is not None:
                    since = self._synced.get() if self._synced is not None else None
                    self._messages = [*await asyncio.to_thread(self._resend, since)]
                tasks: list[asyncio.Task[Any]] = [
                    asyncio.create_task(self._reader(ws, token)),
                    asyncio.create_task(self._writer(ws)),
                    asyncio.create_task(stop.wait()),
                ]
                try:
                    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for t in tasks:
                        t.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                for t in done:
                    exc = t.exception()
                    if isinstance(exc, ConnectionClosed):
                        return _closed(exc)
                    if exc is not None:
                        raise exc
                if tasks[0] in done:
                    log.info("hub connection closed normally")
                return None
        except InvalidStatus as exc:
            if exc.response.status_code == 401:
                return CloseCode.REAUTH
            raise
        except ConnectionClosed as exc:
            return _closed(exc)
        finally:
            self._frames = None
            self._products = None
            self._events = []
            self._messages = []
            for task in self._uploads:
                task.cancel()
            self._pairing.set_connected(False)

    async def _send(
        self,
        ws: WebSocketLike,
        body: Hello
        | Status
        | FrameInfo
        | Products
        | Event
        | Ack
        | ErrorReply
        | EventLabel
        | NightDeleted
        | Aircraft
        | SkyLog
        | NightEstimate,
    ) -> None:
        await ws.send(Envelope.wrap(body, ts=_now()).model_dump_json())

    async def _writer(self, ws: WebSocketLike) -> None:
        q = self._frames
        if q is None:
            return
        next_status = 0.0
        next_backlog = 0.0
        while True:
            now = self._monotonic()
            old_nights = (self._backlog, self._sky_backlog, self._estimates)
            if any(q is not None for q in old_nights) and now >= next_backlog:
                next_backlog = now + self._cfg.backlog_interval_s
                await self._announce_old_night(ws)
            products, self._products = self._products, None
            if products is not None:
                await self._send(ws, products)
            events, self._events = self._events, []
            for event in events:
                await self._send(ws, event)
            messages, self._messages = self._messages, []
            for message in messages:
                await self._send(ws, message)
            if now >= next_status:
                status = self._status()
                if status is not None:
                    await self._send(ws, status)
                next_status = now + self._cfg.status_interval_s
            try:
                frame = await asyncio.wait_for(q.get(), min(0.5, max(0.1, next_status - now)))
            except TimeoutError:
                continue
            await self._send(ws, frame)

    async def _announce_old_night(self, ws: WebSocketLike) -> None:
        """SPEC §6.7: one imported night per call, its products, events and sky log; the
        hub asks for the files it wants. Kept across reconnects until every night is
        through. After those, the nights whose sky log alone is still to go, then the
        estimated nights."""
        night = await asyncio.to_thread(self._backlog.next) if self._backlog else None
        if self._backlog is not None and night is not None:
            if self._night_products is not None:
                products = await asyncio.to_thread(self._night_products, night)
                if products is not None:
                    await self._send(ws, products)
            if self._night_events is not None:
                for event in await asyncio.to_thread(self._night_events, night):
                    await self._send(ws, event)
            await self._send_sky_log(ws, night)
            await asyncio.to_thread(self._backlog.done, night)
            return
        if self._sky_backlog is not None:
            night = await asyncio.to_thread(self._sky_backlog.next)
            if night is not None:
                await self._send_sky_log(ws, night)
                await asyncio.to_thread(self._sky_backlog.done, night)
                return
        if self._estimates is None or self._night_estimate is None:
            return
        # SPEC §6.7 "Estimated nights": last, one night per call like the others.
        night = await asyncio.to_thread(self._estimates.next)
        if night is not None:
            estimate = await asyncio.to_thread(self._night_estimate, night)
            if estimate is not None:
                await self._send(ws, estimate)
            await asyncio.to_thread(self._estimates.done, night)

    async def _send_sky_log(self, ws: WebSocketLike, night: str) -> None:
        """SPEC §6.7: the night's sky measurements, in messages the hub can read."""
        if self._night_sky is None:
            return
        samples = await asyncio.to_thread(self._night_sky, night)
        for i in range(0, len(samples), MAX_SKY_LOG_SAMPLES):
            chunk = samples[i : i + MAX_SKY_LOG_SAMPLES]
            await self._send(ws, SkyLog(night_id=night, samples=chunk))

    async def _reader(self, ws: WebSocketLike, token: str) -> None:
        async for raw in ws:
            try:
                env = parse_envelope(raw)
            except ValidationError:
                ref = _unknown_command_ref(raw)
                if ref is not None:
                    # A command this agent does not know yet (SPEC §6.1, §6.5): say so, so the
                    # hub does not wait for an answer.
                    await self._send(ws, ErrorReply(ref=ref, code=ErrorCode.UNSUPPORTED))
                else:
                    log.warning("invalid message from hub")
                continue
            if not isinstance(env.body, Command):
                continue
            if env.body.name in _UPLOADS:
                # A timelapse, or a frame over a poor uplink, can take minutes to upload; keep
                # reading commands (and the connection) meanwhile.
                task = asyncio.create_task(self._reply_later(ws, env.id, env.body, token))
                self._uploads.add(task)
                task.add_done_callback(self._uploads.discard)
                continue
            reply = await self._command(env.id, env.body, token)
            await self._send(ws, reply)

    async def _reply_later(self, ws: WebSocketLike, ref: str, cmd: Command, token: str) -> None:
        if cmd.name is CommandName.UPLOAD_PRODUCT:
            reply = await self._upload_product(ref, cmd, token)
        else:
            async with self._pictures[cmd.name]:
                try:
                    async with asyncio.timeout(self._cfg.picture_timeout_s):
                        reply = await self._command(ref, cmd, token)
                except TimeoutError:
                    reply = ErrorReply(ref=ref, code=ErrorCode.FAILED, message="timeout")
        with contextlib.suppress(ConnectionClosed):
            await self._send(ws, reply)

    async def _command(self, ref: str, cmd: Command, token: str) -> Ack | ErrorReply:
        if cmd.name is CommandName.UPLOAD_FRAME:
            return await self._upload(ref, cmd, token)
        if cmd.name is CommandName.SET_SETTINGS and self._on_set_settings is not None:
            try:
                args = SetSettingsArgs.model_validate(cmd.args)
            except ValidationError as exc:
                fields = sorted(
                    {".".join(str(p) for p in e["loc"]) or "args" for e in exc.errors()}
                )
                return ErrorReply(ref=ref, code=ErrorCode.INVALID_ARGS, message=", ".join(fields))
            # SPEC §6.5, §6.9: check against the schema, store, ack; the capture restarts with
            # the new settings afterwards.
            bad = await asyncio.to_thread(self._on_set_settings, args)
            if bad:
                return ErrorReply(ref=ref, code=ErrorCode.INVALID_ARGS, message=", ".join(bad))
            return Ack(ref=ref)
        if cmd.name is CommandName.UPLOAD_EVENT:
            return await self._upload_event(ref, cmd, token)
        if cmd.name is CommandName.LOCAL_ACCESS and self._local_access is not None:
            try:
                local = LocalAccessArgs.model_validate(cmd.args)
            except ValidationError:
                return ErrorReply(ref=ref, code=ErrorCode.INVALID_ARGS, message="verifier")
            # SPEC §6.5: store it and drop the sessions opened with the old code.
            await asyncio.to_thread(self._local_access.set_verifier, local.verifier)
            return Ack(ref=ref)
        if cmd.name is CommandName.LABEL_EVENT and self._on_label is not None:
            try:
                label = EventLabel.model_validate(cmd.args)
            except ValidationError:
                return ErrorReply(ref=ref, code=ErrorCode.INVALID_ARGS, message="label")
            # SPEC §6.5: stored unless a newer one is there; unknown events are not_found.
            known = await asyncio.to_thread(self._on_label, label)
            return Ack(ref=ref) if known else ErrorReply(ref=ref, code=ErrorCode.NOT_FOUND)
        if cmd.name is CommandName.UPDATE and self._on_update is not None:
            # SPEC §6.5, §8: only a request; the updater decides what is newer and signed.
            asked = await asyncio.to_thread(self._on_update)
            return Ack(ref=ref) if asked else ErrorReply(ref=ref, code=ErrorCode.NOT_FOUND)
        if cmd.name is CommandName.FOCUS_MODE:
            on = cmd.args.get("on")
            if not isinstance(on, bool):
                return ErrorReply(ref=ref, code=ErrorCode.INVALID_ARGS, message="need {on: bool}")
            self._live.set_focus_mode(on)
            return Ack(ref=ref)
        return ErrorReply(ref=ref, code=ErrorCode.UNSUPPORTED, message=cmd.name.value)

    async def _upload(self, ref: str, cmd: Command, token: str) -> Ack | ErrorReply:
        """SPEC §6.5: PUT the requested image, then ack."""
        try:
            args = UploadFrameArgs.model_validate(cmd.args)
        except ValidationError:
            return ErrorReply(ref=ref, code=ErrorCode.INVALID_ARGS)
        linear = self._linear if args.variant is FrameVariant.LINEAR else None
        if args.variant is FrameVariant.LINEAR:
            # SPEC §4.15: from memory while it waits there, else from the card.
            data = (
                await asyncio.to_thread(linear.read, args.night_id, args.name)
                if linear is not None
                else None
            )
        else:
            path = self._store.path_for(
                args.night_id, args.name, thumbnail=args.variant is FrameVariant.THUMB
            )
            data = await asyncio.to_thread(path.read_bytes) if path is not None else None
        if data is None:
            return ErrorReply(ref=ref, code=ErrorCode.NOT_FOUND)
        media = "image/png" if linear is not None else "image/jpeg"
        try:
            r = await self._http.put(
                f"/device/v1/frames/{args.night_id}/{args.name}",
                params={"variant": args.variant.value},
                content=data,
                headers={"Authorization": f"Bearer {token}", "Content-Type": media},
                timeout=httpx.Timeout(self._cfg.http_timeout_s, write=None),
            )
        except httpx.HTTPError as exc:
            return ErrorReply(ref=ref, code=ErrorCode.FAILED, message=str(exc)[:200])
        if r.is_success:
            if linear is not None:
                # SPEC §6.5: deleted after the hub's answer, then the ack.
                await asyncio.to_thread(linear.fetched, args.night_id, args.name)
            return Ack(ref=ref)
        return ErrorReply(ref=ref, code=ErrorCode.FAILED, message=f"HTTP {r.status_code}")

    async def _upload_event(self, ref: str, cmd: Command, token: str) -> Ack | ErrorReply:
        """SPEC §6.5: PUT the event's picture, then ack."""
        try:
            args = UploadEventArgs.model_validate(cmd.args)
        except ValidationError:
            return ErrorReply(ref=ref, code=ErrorCode.INVALID_ARGS)
        src = self._events_src
        if src is None:
            path = None
        elif args.variant is EventVariant.ORIGINAL:
            path = src.original_path(args.night_id, args.event_id)  # SPEC §6.5, roadmap L28
        else:
            path = src.image_path(
                args.night_id, args.event_id, thumbnail=args.variant is EventVariant.THUMB
            )
        if path is None:
            return ErrorReply(ref=ref, code=ErrorCode.NOT_FOUND)
        data = await asyncio.to_thread(path.read_bytes)
        try:
            r = await self._http.put(
                f"/device/v1/events/{args.night_id}/{args.event_id}",
                params={"variant": args.variant.value},
                content=data,
                headers={"Authorization": f"Bearer {token}", "Content-Type": "image/jpeg"},
                timeout=httpx.Timeout(self._cfg.http_timeout_s, write=None),
            )
        except httpx.HTTPError as exc:
            return ErrorReply(ref=ref, code=ErrorCode.FAILED, message=str(exc)[:200])
        if r.is_success:
            return Ack(ref=ref)
        return ErrorReply(ref=ref, code=ErrorCode.FAILED, message=f"HTTP {r.status_code}")

    async def _upload_product(self, ref: str, cmd: Command, token: str) -> Ack | ErrorReply:
        """SPEC §6.5: PUT the requested night product, streamed, then ack."""
        try:
            args = UploadProductArgs.model_validate(cmd.args)
        except ValidationError:
            return ErrorReply(ref=ref, code=ErrorCode.INVALID_ARGS)
        if args.variant is FrameVariant.LINEAR:  # for frames only (SPEC §6.5)
            return ErrorReply(ref=ref, code=ErrorCode.INVALID_ARGS)
        thumb = args.variant is FrameVariant.THUMB
        path = product_path(self._store, args.night_id, args.name, thumbnail=thumb)
        if path is None:
            return ErrorReply(ref=ref, code=ErrorCode.NOT_FOUND)
        ctype = "video/mp4" if path.suffix == ".mp4" else "image/jpeg"
        size = path.stat().st_size

        async def chunks() -> AsyncIterator[bytes]:
            with path.open("rb") as f:
                while chunk := await asyncio.to_thread(f.read, 1 << 20):
                    yield chunk

        try:
            r = await self._http.put(
                f"/device/v1/products/{args.night_id}/{args.name}",
                params={"variant": args.variant.value},
                content=chunks(),
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": ctype,
                    "Content-Length": str(size),
                },
                timeout=httpx.Timeout(self._cfg.http_timeout_s, write=None),
            )
        except (httpx.HTTPError, OSError) as exc:
            return ErrorReply(ref=ref, code=ErrorCode.FAILED, message=str(exc)[:200])
        if r.is_success:
            return Ack(ref=ref)
        return ErrorReply(ref=ref, code=ErrorCode.FAILED, message=f"HTTP {r.status_code}")


class HubClient:
    """Runs a `HubSession` in a daemon thread."""

    def __init__(
        self, make_session: Callable[[httpx.AsyncClient], HubSession], cfg: HubConfig
    ) -> None:
        self._make = make_session
        self._cfg = cfg
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self._session: HubSession | None = None
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._main, name="hub", daemon=True)

    def start(self) -> None:
        self._thread.start()
        self._ready.wait(10)

    def _main(self) -> None:
        asyncio.run(self._amain())

    async def _amain(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stop = asyncio.Event()
        async with httpx.AsyncClient(
            base_url=self._cfg.hub_url, timeout=self._cfg.http_timeout_s
        ) as http:
            self._session = self._make(http)
            self._ready.set()
            await self._session.run(self._stop)

    def notify_frame(self, info: FrameInfo) -> None:
        """Never blocks; safe to call from the capture thread."""
        loop, session = self._loop, self._session
        if loop is not None and session is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(session.offer_frame, info)

    def notify_message(self, body: EventLabel | NightDeleted | Aircraft) -> None:
        """Never blocks; a label or a deleted night (SPEC §6.3)."""
        loop, session = self._loop, self._session
        if loop is not None and session is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(session.offer_message, body)

    def notify_products(self, products: Products) -> None:
        """Never blocks; safe to call from the products worker."""
        loop, session = self._loop, self._session
        if loop is not None and session is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(session.offer_products, products)

    def notify_event(self, event: Event) -> None:
        """Never blocks; safe to call from the detection worker."""
        loop, session = self._loop, self._session
        if loop is not None and session is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(session.offer_event, event)

    def stop(self, timeout: float = 5.0) -> None:
        loop, stop = self._loop, self._stop
        if loop is not None and stop is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(stop.set)
        self._thread.join(timeout)
