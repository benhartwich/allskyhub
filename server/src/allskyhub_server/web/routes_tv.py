"""The view for televisions (roadmap N14; devices/tv.py): ``/tv`` on the television shows a
code, ``/tv/verbinden`` on the phone takes it. The television's secret stays in its cookie
(HttpOnly, only for ``/tv``), never in an address."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Path, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response

from allskyhub_protocol import EventVariant, FrameVariant
from allskyhub_server.auth import ratelimit
from allskyhub_server.devices import archive, public, queries, tv
from allskyhub_server.devices.connections import ConnectionRegistry
from allskyhub_server.devices.images import ImageStore
from allskyhub_server.i18n import english, tr
from allskyhub_server.models import Device, TvScreen, User
from allskyhub_server.settings import Settings
from allskyhub_server.web.deps import (
    CurrentSession,
    DbSession,
    OptionalSession,
    SettingsDep,
    client_ip,
    csrf_protect,
)
from allskyhub_server.web.render import render

router = APIRouter(prefix="/tv", dependencies=[Depends(csrf_protect)])

COOKIE = "allskyhub_tv"
COOKIE_AGE = 400 * 86400  # the most browsers keep; renewed whenever the view opens
NO_STORE = {"Cache-Control": "no-store"}
NightId = Annotated[str, Path(pattern=r"^[0-9]{8}$")]
FileName = Annotated[str, Path(pattern=r"^[A-Za-z0-9._-]{1,128}$")]


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _remember(response: Response, settings: Settings, token: str) -> None:
    response.set_cookie(
        COOKIE, token, max_age=COOKIE_AGE, path="/tv", httponly=True,
        secure=settings.session_cookie_secure, samesite="lax",
    )  # fmt: skip


async def _screen(request: Request, db: DbSession) -> tuple[TvScreen, User]:
    screen = await tv.by_token(db, request.cookies.get(COOKIE))
    user = await tv.user_of(db, screen)
    if screen is None or user is None:
        raise HTTPException(401, "Not connected")
    return screen, user


async def _camera(request: Request, db: DbSession, device_id: str, key: str = "") -> Device:
    if key:  # a film's address (tv.film_key)
        found = await tv.by_film_key(db, key, request.url.path, _now())
        user = await tv.user_of(db, found)
        if found is None or user is None:
            raise HTTPException(401, "Not connected")
        screen = found
    else:
        screen, user = await _screen(request, db)
    for device in await tv.cameras(db, screen, user):
        if device.id == device_id:
            return device
    raise HTTPException(404)


# On the television


@router.get("")
async def view(
    request: Request, db: DbSession, session: OptionalSession, settings: SettingsDep
) -> Response:
    token = request.cookies.get(COOKIE)
    if token and await tv.user_of(db, await tv.by_token(db, token)) is not None:
        response: Response = render(request, "tv.html", {"connected": True})
        _remember(response, settings, token)
        return response
    if session is not None:  # the phone or computer of someone who came to connect one
        return RedirectResponse("/tv/verbinden", status_code=303)
    return render(request, "tv.html", {"connected": False})


@router.post("/code")
async def code(request: Request, db: DbSession, settings: SettingsDep) -> Response:
    try:
        await ratelimit.hit(
            request.app.state.engine,
            f"tv-code:{client_ip(request, settings)}",
            ratelimit.TV_CODE_PER_IP,
        )
    except ratelimit.RateLimitedError as exc:
        raise HTTPException(429, headers={"Retry-After": str(exc.retry_after)}) from None
    token, screen = await tv.new_code(db, _now())
    await db.commit()
    response = JSONResponse({"code": screen.code}, headers=NO_STORE)
    _remember(response, settings, token)
    return response


@router.get("/stand")
async def state(request: Request, db: DbSession) -> Response:
    """Polled while the code is on the screen."""
    screen = await tv.by_token(db, request.cookies.get(COOKIE))
    user = await tv.user_of(db, screen)
    if user is not None:
        body = {
            "state": "ready",
            "lang": (screen.lang if screen is not None else None) or user.lang,
        }
    elif screen is None or screen.code_expires is None or screen.code_expires <= _now():
        body = {"state": "expired"}
    else:
        body = {"state": "waiting"}
    return JSONResponse(body, headers=NO_STORE)


@router.get("/daten")
async def data(request: Request, db: DbSession, kamera: int = 0, live: bool = False) -> Response:
    """``live``: the live image is on the screen and someone used the remote lately, so the
    camera is asked for a fresh one."""
    screen, user = await _screen(request, db)
    now = _now()
    if screen.last_seen_at is None or now - screen.last_seen_at > tv.SEEN_EVERY:
        screen.last_seen_at = now
        await db.commit()
    found = await tv.cameras(db, screen, user)
    if not found:
        return JSONResponse({"cameras": 0, "scenes": []}, headers=NO_STORE)
    device = found[kamera % len(found)]
    if live and (device.latest_image_at is None or now - device.latest_image_at > tv.LIVE_EVERY):
        registry: ConnectionRegistry = request.app.state.connections
        registry.wish_frames(device.id, 1, dt.datetime.now(dt.UTC) + tv.LIVE_WISH)
    shown = await tv.show(db, screen, found, kamera, request.app.state.forecast, now, user.lang)
    return JSONResponse(shown.model_dump(mode="json"), headers=NO_STORE)


@router.get("/{device_id}/bild.jpg")
async def image(request: Request, db: DbSession, device_id: str) -> Response:
    device = await _camera(request, db, device_id)
    store: ImageStore = request.app.state.images
    for variant in (FrameVariant.FULL, FrameVariant.THUMB):
        path = store.path(device.id, variant)
        if path.is_file():
            return FileResponse(
                path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=60"}
            )
    raise HTTPException(404)


@router.get("/{device_id}/nacht/{night_id}/{name}", response_model=None)
async def night_file(
    request: Request,
    db: DbSession,
    device_id: str,
    night_id: NightId,
    name: FileName,
    k: str = "",
) -> Response:
    """202 while the hub asks the camera for the file: the page goes on and it comes in a
    later round."""
    device = await _camera(request, db, device_id, k[:200])
    return await archive.product_file(
        db, request.app.state.images, request.app.state.connections, device.id, night_id, name,
        FrameVariant.FULL,
    )  # fmt: skip


@router.get("/{device_id}/ereignis/{night_id}/{event_id}.jpg")
async def event_image(
    request: Request, db: DbSession, device_id: str, night_id: NightId, event_id: FileName
) -> Response:
    device = await _camera(request, db, device_id)
    if await public.event(db, device, night_id, event_id) is None:
        raise HTTPException(404)
    store: ImageStore = request.app.state.images
    path = store.event_path(device.id, night_id, event_id, EventVariant.THUMB)
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(
        path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=600"}
    )


# On the phone


async def _page(
    request: Request, db: DbSession, session: CurrentSession, status: int = 200, **more: Any
) -> Response:
    context = {
        "screens": await tv.screens(db, session.user.id),
        "cameras": [d for d, _ in await queries.visible(db, session.user.id) if d.kind == "camera"],
        **more,
    }
    return render(request, "tv_connect.html", context, session=session, status_code=status)


@router.get("/verbinden")
async def connect_form(request: Request, db: DbSession, session: CurrentSession) -> Response:
    return await _page(request, db, session)


def _lang(chosen: str) -> str:
    """The one chosen, else the language of the page on the phone."""
    return chosen if chosen in ("de", "en") else ("en" if english() else "de")


async def _device_id(db: DbSession, user: User, wanted: str) -> str | None:
    if not wanted:
        return None
    if await queries.visible_one(db, user.id, wanted) is None:
        raise HTTPException(404)
    return wanted


@router.post("/verbinden")
async def connect(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    code: Annotated[str, Form(max_length=20)] = "",
    name: Annotated[str, Form(max_length=60)] = "",
    kamera: Annotated[str, Form(max_length=26)] = "",
    ereignisse: Annotated[bool, Form()] = False,
    rotlicht: Annotated[bool, Form()] = False,
    sprache: Annotated[str, Form(max_length=2)] = "",
) -> Response:
    user = session.user
    device_id = await _device_id(db, user, kamera)
    try:
        screen = await tv.connect(db, request.app.state.engine, user.id, code, _now())
    except tv.ConnectError as exc:
        return await _page(request, db, session, 400, error=str(exc), code=code, name=name)
    screen.name = name.strip() or tr("Fernseher", "Television")
    screen.device_id, screen.events, screen.red = device_id, ereignisse, rotlicht
    screen.lang = _lang(sprache)
    await db.commit()
    return RedirectResponse("/tv/verbinden#fernseher", status_code=303)


@router.post("/hier")
async def connect_here(
    request: Request, db: DbSession, session: CurrentSession, settings: SettingsDep
) -> Response:
    """This browser itself becomes a screen: a computer at the television."""
    user_id = session.user.id
    try:
        await tv.room(db, user_id)
    except tv.ConnectError as exc:
        return await _page(request, db, session, 400, error=str(exc))
    token, screen = await tv.new_code(db, _now())
    screen.user_id, screen.code, screen.code_expires = user_id, None, None
    screen.name = tr("Dieser Browser", "This browser")
    screen.lang = _lang("")
    await db.commit()
    response = RedirectResponse("/tv", status_code=303)
    _remember(response, settings, token)
    return response


async def _own(db: DbSession, session: CurrentSession, screen_id: uuid.UUID) -> TvScreen:
    screen = await db.get(TvScreen, screen_id)
    if screen is None or screen.user_id != session.user.id:
        raise HTTPException(404)
    return screen


@router.post("/{screen_id}/aendern")
async def change(
    db: DbSession,
    session: CurrentSession,
    screen_id: uuid.UUID,
    kamera: Annotated[str, Form(max_length=26)] = "",
    ereignisse: Annotated[bool, Form()] = False,
    rotlicht: Annotated[bool, Form()] = False,
    sprache: Annotated[str, Form(max_length=2)] = "",
) -> Response:
    screen = await _own(db, session, screen_id)
    screen.device_id = await _device_id(db, session.user, kamera)
    screen.events, screen.red = ereignisse, rotlicht
    screen.lang = _lang(sprache)
    await db.commit()
    return RedirectResponse("/tv/verbinden#fernseher", status_code=303)


@router.post("/{screen_id}/abmelden")
async def disconnect(db: DbSession, session: CurrentSession, screen_id: uuid.UUID) -> Response:
    await db.delete(await _own(db, session, screen_id))
    await db.commit()
    return RedirectResponse("/tv/verbinden#fernseher", status_code=303)
