"""App API v1 (M3): bearer-token login, cameras, claiming by code, images.

Only bearer tokens, never cookies, so no CSRF protection is needed. The pairing flow of
SPEC §6.2 step 3: the app reads the code from the camera's local setup API and posts it
to ``/api/v1/cameras/claim``.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert as pg_insert

from allskyhub_protocol import (
    EVENT_ID_PATTERN,
    CloseCode,
    EventVariant,
    FrameVariant,
    ProductKind,
    SetSettingsArgs,
    invalid_settings,
)
from allskyhub_server.admin import stores as admin_stores
from allskyhub_server.auth import accounts, app_tokens, lockout, ratelimit
from allskyhub_server.auth.passwords import verify_secret_async
from allskyhub_server.auth.tokens import hash_token
from allskyhub_server.devices import (
    aircraft,
    archive,
    bright_satellites,
    brightness,
    events,
    labels,
    lightning_li,
    milky_way,
    pairing,
    public,
    queries,
    radiosondes,
    sat_globe,
    settings_form,
    sightings,
    sky_history,
    sky_overlay,
    stack_sights,
    star_size,
)
from allskyhub_server.devices import settings as settings_mod
from allskyhub_server.devices.connections import ConnectionRegistry
from allskyhub_server.devices.images import ImageStore
from allskyhub_server.devices.queries import Role
from allskyhub_server.i18n import english, tr
from allskyhub_server.models import Device, EventRecord, Product, PushToken, User
from allskyhub_server.web.deps import DbSession, SettingsDep, client_ip
from allskyhub_server.web.routes_account import finish_deletion

router = APIRouter(prefix="/api/v1")


class _In(BaseModel):
    # Like the device protocol (SPEC §6.1, compatible changes): a newer app may send fields
    # this hub does not know yet; they are ignored, never refused.
    model_config = ConfigDict(extra="ignore")


class LoginRequest(_In):
    email: str = Field(max_length=254)
    password: str = Field(max_length=1024)
    # Name of the phone, e.g. "Pixel 8".
    label: str = Field(default="", max_length=100)


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"  # noqa: S105


class PasswordChange(_In):
    current: str = Field(max_length=1024)
    new: str = Field(max_length=1024)


class AccountSettings(BaseModel):
    """Per-account settings: days to keep detections (30, 90, 365) and push notifications
    (roadmap #6). Fields left out of a PUT stay as they are."""

    event_keep_days: int | None = None
    notify_events: bool | None = None
    notify_offline: bool | None = None
    notify_aurora: bool | None = None
    notify_summary: bool | None = None
    notify_tonight: bool | None = None
    notify_fireball: bool | None = None
    notify_by_mail: bool | None = None
    notify_rain: bool | None = None  # SPEC §7.13
    # Read only: the hub can send push notifications / e-mail at all.
    push_available: bool | None = None
    mail_available: bool | None = None
    # Read only: "owner" or "reporter" (auth/reporters.py; reporters cannot pair cameras).
    kind: str | None = None


class PushTokenRequest(_In):
    token: str = Field(min_length=10, max_length=4096)
    platform: Literal["android", "ios"]


class AccountDelete(_In):
    password: str = Field(max_length=1024)


class PublicRequest(_In):
    enabled: bool


class ClaimRequest(_In):
    code: str = Field(max_length=20)
    name: str = Field(default="", max_length=100)


class Night(BaseModel):
    night_id: str
    frames: int
    first: dt.datetime | None
    last: dt.datetime | None
    # Night products announced for this night (SPEC §5.2).
    products: int = 0
    # Detections reported for this night (SPEC §6.4).
    events: int = 0
    # Sky measurements (SPEC §6.3 status.sky).
    sky: int = 0


class ProductItem(BaseModel):
    """A night product (SPEC §5.2, §6.3). ``pending``: the hub has asked the camera for the
    full file and is waiting for it."""

    kind: str
    name: str
    content_type: str
    size: int
    duration_s: float | None
    has_full: bool
    has_thumb: bool
    pending: bool


class MilkyWayItem(BaseModel):
    night_id: str
    frames: int | None  # None: stacked on the camera
    finds: list[str]  # clear ones, in the app's language
    more: int  # finds beyond these
    product: ProductItem


def _product(p: Product, registry: ConnectionRegistry) -> ProductItem:
    return ProductItem(
        kind=p.kind,
        name=p.name,
        content_type=p.content_type,
        size=p.size,
        duration_s=p.duration_s,
        has_full=p.has_full,
        has_thumb=p.has_thumb,
        pending=registry.is_pending(p.device_id, p.night_id, p.name, FrameVariant.FULL, "product"),
    )


class SkyItem(BaseModel):
    """One sky measurement (SPEC §6.3): cloud cover 0..1, sky brightness, stars; null where
    the camera could not judge it (by day, at dusk)."""

    at: dt.datetime
    cloud_cover: float | None
    sqm_mag: float | None
    stars: int | None
    hfr: float | None = None  # draft E: star size in the zenith, px; for the app's 1.5.0


class FrameItem(BaseModel):
    """A frame in the archive (SPEC §4.4); ``has_full`` is false once the full image aged
    out (``keep_full_days``) or was not requested."""

    name: str
    captured_at: dt.datetime
    mode: str
    exposure_us: int
    gain: float
    sun_elevation: float
    has_full: bool
    # SPEC §4.13: the frame was fused with short exposures around the moon.
    hdr: bool = False


class EventItem(BaseModel):
    """A detection (SPEC §6.4). ``data`` keys per kind, e.g. for meteors ``length_px``,
    ``peak``, ``frames``, ``direction_deg``, ``shower``, ``shower_match``."""

    id: str
    night_id: str
    kind: str
    start: dt.datetime
    end: dt.datetime
    confidence: float
    has_image: bool
    has_thumb: bool
    has_full: bool
    data: dict[str, Any]
    # The owner's verdict: "confirmed", "false_positive" or None, and for a false positive
    # why: "aircraft", "satellite", "artifact" or "other" (SPEC §6.4 Labels).
    label: str | None = None
    label_reason: str | None = None
    # SPEC §6.4, §7.8: set by a matcher, and what it found ("DLH4AB 3c6444").
    label_auto: bool = False
    label_detail: str | None = None
    # SPEC §6.4: revision of the picture; put it into image URLs (``v``) so caches renew.
    image_rev: int = 1
    # SPEC §7.10, lightning only: what Meteosat's Lightning Imager saw, as a line of text
    # ("Blitze in 230 km Richtung NW", "keine Blitze im Umkreis von 400 km", "ungeprüft").
    lightning_check: str | None = None


class LabelRequest(_In):
    label: Literal["confirmed", "false_positive"] | None
    # SPEC §6.4 Labels: only with false_positive.
    reason: Literal["aircraft", "satellite", "artifact", "other"] | None = None


def _event(e: EventRecord) -> EventItem:
    return EventItem(
        id=e.event_id,
        night_id=e.night_id,
        kind=e.kind,
        start=e.start,
        end=e.end,
        confidence=e.confidence,
        has_image=e.has_image,
        has_thumb=e.has_thumb,
        has_full=e.has_full,
        data=e.data,
        label=e.label,
        label_reason=e.label_reason,
        label_auto=e.label_auto,
        label_detail=e.label_detail,
        image_rev=events.image_rev(e.data),
        lightning_check=lightning_li.summary(e),
    )


class Camera(BaseModel):
    id: str
    name: str
    profile: str
    agent_version: str
    online: bool
    paired_at: dt.datetime | None
    last_seen_at: dt.datetime | None
    latest_image_at: dt.datetime | None
    # Latest `status` and `frame` bodies as the camera sent them (SPEC §6.3).
    status: dict[str, Any] | None
    frame: dict[str, Any] | None
    # Opt-in public sky page (roadmap #9), or None.
    public_url: str | None = None
    # SPEC §6.9: the form for the settings screen (the fixed fields for old agents).
    settings_schema: list[dict[str, Any]] = []
    # Roadmap C10: "owner", or "admin"/"viewer" for a camera shared with this account.
    role: Role = "owner"
    # Draft E for app 1.5.0: the camera's usual star size (px) for "Himmel jetzt"; only in
    # GET /cameras/<id>, never on public pages.
    hfr_usual: float | None = None


def _bearer(request: Request) -> str:
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        raise HTTPException(401, "Missing bearer token", {"WWW-Authenticate": "Bearer"})
    return value.strip()


async def current_user(request: Request, db: DbSession) -> User:
    user = await app_tokens.user_for(db, _bearer(request))
    if user is None:
        raise HTTPException(401, "Invalid token", {"WWW-Authenticate": "Bearer"})
    return user


AppUser = Annotated[User, Depends(current_user)]


def _registry(request: Request) -> ConnectionRegistry:
    registry: ConnectionRegistry = request.app.state.connections
    return registry


def _camera(
    device: Device, registry: ConnectionRegistry, base_url: str, role: Role = "owner"
) -> Camera:
    return Camera(
        id=device.id,
        name=device.name,
        profile=device.profile,
        agent_version=device.agent_version,
        online=registry.is_online(device.id),
        paired_at=device.paired_at,
        last_seen_at=device.last_seen_at,
        latest_image_at=device.latest_image_at,
        status=_app_status(device.last_status, role),
        frame=device.last_frame,
        public_url=(
            f"{base_url.rstrip('/')}/sky/{device.public_slug}" if device.public_slug else None
        ),
        settings_schema=[s.model_dump(mode="json") for s in settings_form.schema_of(device)[0]],
        role=role,
    )


def _app_status(status: dict[str, Any] | None, role: Role = "owner") -> dict[str, Any] | None:
    """The camera's status as the app reads it: the star size only where the page shows
    one too (devices/star_size.clear: not under clouds, nor without a cloud cover), so App
    1.5.0 shows no misleadingly sharp value. The address at home is the owner's only
    (SPEC §6.3 `local_ui`)."""
    if status is not None and role != "owner":
        status = {k: v for k, v in status.items() if k != "local_ui"}
    sky = (status or {}).get("sky")
    if status is None or not isinstance(sky, dict) or "hfr" not in sky:
        return status
    if star_size.clear_now(status)[0] is not None:
        return status
    sky = {k: v for k, v in cast(dict[str, Any], sky).items() if k != "hfr"}
    return {**status, "sky": sky}


async def _limit(request: Request, key: str, limits: tuple[ratelimit.Limit, ...]) -> None:
    try:
        await ratelimit.hit(request.app.state.engine, key, limits)
    except ratelimit.RateLimitedError as exc:
        raise HTTPException(
            429, "Too many requests", {"Retry-After": str(exc.retry_after)}
        ) from None


@router.post("/auth/login")
async def login(
    request: Request, body: LoginRequest, db: DbSession, settings: SettingsDep
) -> LoginResponse:
    email, ip = accounts.normalize_email(body.email), client_ip(request, settings)
    try:
        await ratelimit.login(request.app.state.engine, email, ip)
    except ratelimit.RateLimitedError as exc:
        if isinstance(exc, ratelimit.AccountLockedError):
            lockout.warn_later(request.app, email, ip, settings.base_url)
        raise HTTPException(
            429, "Too many requests", {"Retry-After": str(exc.retry_after)}
        ) from None
    user = await accounts.authenticate(db, body.email, body.password)
    if user is None:
        raise HTTPException(401, "Wrong email or password")
    token = await app_tokens.issue(db, user.id, body.label)
    await db.commit()
    return LoginResponse(access_token=token)


@router.post("/auth/logout", status_code=204)
async def logout(request: Request, db: DbSession, user: AppUser) -> Response:
    await app_tokens.revoke(db, _bearer(request))
    return Response(status_code=204)


@router.get("/cameras")
async def cameras(request: Request, db: DbSession, user: AppUser) -> list[Camera]:
    registry = _registry(request)
    return [
        _camera(d, registry, request.app.state.settings.base_url, role)
        for d, role in await queries.visible(db, user.id)
    ]


@router.post("/cameras/claim")
async def claim(
    request: Request, body: ClaimRequest, db: DbSession, settings: SettingsDep, user: AppUser
) -> Camera:
    """SPEC §6.2 step 3. 400 for unknown, expired and used codes alike; 409 if the camera
    belongs to another account."""
    await _limit(request, f"claim:user:{user.id}", ratelimit.CLAIM_PER_USER)
    await _limit(request, f"claim:ip:{client_ip(request, settings)}", ratelimit.CLAIM_PER_IP)
    try:
        device = await pairing.claim(db, user.id, body.code, body.name)
    except pairing.PairedElsewhereError as exc:
        await db.rollback()
        raise HTTPException(409, str(exc)) from None
    except pairing.PairingError as exc:
        await db.rollback()
        raise HTTPException(400, str(exc)) from None
    await db.commit()
    return _camera(device, _registry(request), request.app.state.settings.base_url)


async def _own(db: DbSession, user: User, device_id: str, need: Role = "viewer") -> Device:
    """Roadmap C10: shared cameras are visible too; changing needs ``need``."""
    found = await queries.visible_one(db, user.id, device_id, need)
    if found is None:
        raise HTTPException(404, "Not found")
    return found[0]


@router.get("/cameras/{device_id}")
async def camera(request: Request, db: DbSession, user: AppUser, device_id: str) -> Camera:
    found = await queries.visible_one(db, user.id, device_id)
    if found is None:
        raise HTTPException(404, "Not found")
    device, role = found
    out = _camera(device, _registry(request), request.app.state.settings.base_url, role)
    out.hfr_usual = await star_size.usual_now(db, device)
    return out


@router.get("/cameras/{device_id}/image/{variant}.jpg")
async def image(
    request: Request,
    db: DbSession,
    user: AppUser,
    device_id: str,
    variant: FrameVariant,
    live: bool = False,
) -> Response:
    """``live=true`` while the app shows the live view: the hub then asks for every frame
    (SPEC §6.5). Poll it every few seconds."""
    device = await _own(db, user, device_id)
    if live:
        _registry(request).touch_live(device.id)
    store: ImageStore = request.app.state.images
    path = store.path(device.id, variant)
    if not path.is_file():
        raise HTTPException(404, "No image yet")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.delete("/cameras/{device_id}", status_code=204)
async def remove(request: Request, db: DbSession, user: AppUser, device_id: str) -> Response:
    """SPEC §6.2 step 4."""
    device = await _own(db, user, device_id, "owner")
    await pairing.unpair(db, device)
    await db.commit()
    store: ImageStore = request.app.state.images
    store.delete_device(device.id)
    await _registry(request).close(device.id, CloseCode.UNPAIRED)
    return Response(status_code=204)


@router.get("/cameras/{device_id}/sky-overlay")
async def camera_sky_overlay(
    request: Request, db: DbSession, user: AppUser, device_id: str
) -> dict[str, Any]:
    """Draft 1 for the app: everything the live image can show (constellations, star
    names, grid, moon and planets, satellites, aircraft) at the latest image's time, in
    pixels of the lens's frame; {} without a lens, a place or an image. Same JSON as the
    web's sky view (devices/sky_history.frame_sky) plus ``aircraft``. Only for the
    camera's own viewers: satellites would give the exact place away."""
    found = await queries.visible_one(db, user.id, device_id)
    if found is None:
        raise HTTPException(404, "Not found")
    device = found[0]
    if device.latest_image_at is None:
        return {}
    at = sky_overlay.image_time(device.last_frame, device.latest_image_at)
    satellites = request.app.state.bright_satellites
    if satellites.loaded() is None:
        await satellites.get()  # the app asks rarely; waits once for the elements
    recent = await events.events(db, device.id, limit=50)
    # Draft B for app 1.5.0: the weather balloons of the camera's cell (asked in the
    # background; the next call has them), as on the web's live image.
    sondes: radiosondes.Radiosondes | None = request.app.state.radiosondes
    where = bright_satellites.location(device.last_status)
    if sondes is not None and where is not None:
        sondes.warm(*where)
    balloons = sondes.near(*where) if sondes is not None and where is not None else None
    drawn = await sky_history.frame_sky(
        db, device, at, satellites.loaded(), recent, balloons=balloons
    )
    if drawn is None:
        return {}
    watch = aircraft.current
    planes = (
        sky_overlay.build_aircraft(device.last_status, at, watch.tracks, device.id)
        if watch is not None
        else None
    )
    drawn["at"] = at.isoformat()
    # L37: the newest night's sky brightness per cell, as filled paths (app layer).
    drawn["brightness"] = await brightness.image_layer(
        db, device.id, device.last_status, at.date(), english()
    )
    drawn["aircraft"] = (
        [{"x": round(a.x, 1), "y": round(a.y, 1), "text": a.text, "trail": a.trail}
         for a in planes.items]
        if planes is not None
        else []
    )  # fmt: skip
    drawn["aircraft_credit"] = aircraft.CREDIT if planes is not None else None
    drawn["balloons_credit"] = radiosondes.CREDIT if drawn["balloons"] else None
    # R5: where the telescope points, for the camera's own viewers like the observatory;
    # the app names it "Teleskop" / "Telescope" without a target.
    scope = sky_overlay.telescope(device.last_status, at)
    drawn["telescope"] = (
        {"x": round(scope.x, 1), "y": round(scope.y, 1), "target": scope.target}
        if scope is not None
        else None
    )
    return drawn


@router.get("/cameras/{device_id}/satellites")
async def camera_satellites(
    request: Request,
    db: DbSession,
    user: AppUser,
    device_id: str,
    f: bright_satellites.Filter = "jetzt",
) -> dict[str, Any]:
    """Draft 5 for the app: the bright satellites now (``jetzt``: naked eye, ``oben``:
    above the horizon) or tonight's good passes (``nacht``). Angles in degrees, azimuth
    from north over east, heights in km."""
    found = await queries.visible_one(db, user.id, device_id)
    if found is None:
        raise HTTPException(404, "Not found")
    device = found[0]
    where = bright_satellites.location(device.last_status)
    catalogue = await request.app.state.bright_satellites.get() if where else None
    v = await bright_satellites.view(catalogue, device.last_status, f, dt.datetime.now(dt.UTC))
    return {
        "located": v.where is not None,
        "loaded": v.loaded,
        "now": [
            {"norad": x.norad, "name": x.name, "altitude": round(x.altitude, 1),
             "azimuth": round(x.azimuth, 1), "height_km": round(x.height_km),
             "sunlit": x.sunlit, "naked_eye": x.naked_eye, "in_picture": x.in_picture}
            for x in v.now_list[:50]
        ],
        "passes": [
            {"norad": x.norad, "name": x.name, "start": x.start.isoformat(),
             "end": x.end.isoformat(), "top_altitude": round(x.top_altitude, 1),
             "top_azimuth": round(x.top_azimuth, 1), "start_azimuth": round(x.start_azimuth, 1),
             "end_azimuth": round(x.end_azimuth, 1)}
            for x in v.passes
        ],
    }  # fmt: skip


@router.get("/cameras/{device_id}/satellites/globe")
async def camera_satellite_globe(
    request: Request, response: Response, db: DbSession, user: AppUser, device_id: str
) -> dict[str, Any]:
    """Draft D for app 1.5.0: the bright satellites around the Earth, the same JSON as the
    web's globe (devices/sat_globe.py). Only the camera's viewers: it shows the place, so
    no cache keeps it (review of #473)."""
    response.headers["Cache-Control"] = "no-store"
    found = await queries.visible_one(db, user.id, device_id)
    if found is None:
        raise HTTPException(404, "Not found")
    where = bright_satellites.location(found[0].last_status)
    if where is None:
        raise HTTPException(404, "No location")
    catalogue = await request.app.state.bright_satellites.get()
    return await asyncio.to_thread(
        sat_globe.globe, catalogue, where[0], where[1], dt.datetime.now(dt.UTC)
    )


@router.get("/cameras/{device_id}/nights")
async def nights(db: DbSession, user: AppUser, device_id: str) -> list[Night]:
    """Nights with archived frames or products, newest first."""
    device = await _own(db, user, device_id)
    return [
        Night(
            night_id=n.night_id,
            frames=n.frames,
            first=n.first,
            last=n.last,
            products=n.products,
            events=n.events,
            sky=n.sky,
        )
        for n in await archive.nights(db, device.id)
    ]


@router.get("/cameras/{device_id}/nights/{night_id}/frames")
async def frames(
    db: DbSession,
    user: AppUser,
    device_id: str,
    night_id: Annotated[str, Path(pattern=archive.NIGHT_ID)],
) -> list[FrameItem]:
    device = await _own(db, user, device_id)
    return [
        FrameItem(
            name=f.name,
            captured_at=f.captured_at,
            mode=f.mode,
            exposure_us=f.exposure_us,
            gain=f.gain,
            sun_elevation=f.sun_elevation,
            has_full=f.has_full,
            hdr=f.hdr is not None,
        )
        for f in await archive.night_frames(db, device.id, night_id)
    ]


@router.get("/cameras/{device_id}/nights/{night_id}/sky")
async def night_sky(
    db: DbSession,
    user: AppUser,
    device_id: str,
    night_id: Annotated[str, Path(pattern=archive.NIGHT_ID)],
) -> list[SkyItem]:
    device = await _own(db, user, device_id)
    return [
        SkyItem(
            at=s.at,
            cloud_cover=s.cloud_cover,
            sqm_mag=s.sqm_mag,
            stars=s.stars,
            hfr=star_size.clear(s.hfr, s.cloud_cover),
        )
        for s in await archive.night_sky(db, device.id, night_id)
    ]


@router.get("/cameras/{device_id}/frames/{night_id}/{name}/{variant}.jpg")
async def frame_image(
    request: Request,
    db: DbSession,
    user: AppUser,
    device_id: str,
    night_id: Annotated[str, Path(pattern=archive.NIGHT_ID)],
    name: Annotated[str, Path(pattern=archive.FRAME_NAME)],
    variant: FrameVariant,
) -> Response:
    device = await _own(db, user, device_id)
    return await archive.frame_file(
        db, request.app.state.images, _registry(request), device.id, night_id, name, variant
    )


@router.get("/cameras/{device_id}/milkyway")
async def milky_way_pictures(
    request: Request, db: DbSession, user: AppUser, device_id: str
) -> list[MilkyWayItem]:
    """The camera's Milky Way pictures (SPEC §5.2 deep stack), newest first."""
    device = await _own(db, user, device_id)
    registry = _registry(request)
    return [
        MilkyWayItem(
            night_id=p.night_id,
            frames=p.frames,
            finds=p.finds,
            more=p.more,
            product=_product(p.product, registry),
        )
        for p in await milky_way.pictures(db, device.id, english=english())
    ]


@router.get("/cameras/{device_id}/nights/{night_id}/products")
async def products(
    request: Request,
    db: DbSession,
    user: AppUser,
    device_id: str,
    night_id: Annotated[str, Path(pattern=archive.NIGHT_ID)],
) -> list[ProductItem]:
    device = await _own(db, user, device_id)
    registry = _registry(request)
    return [
        _product(p, registry)
        for p in await archive.night_products(db, device.id, night_id)
        # The stack before stretching is a 32-bit TIFF: no app shows it (SPEC §5.2).
        if p.kind != ProductKind.DEEPSTACK_LINEAR.value
    ]


@router.get("/cameras/{device_id}/nights/{night_id}/sights")
async def night_sights(
    db: DbSession,
    user: AppUser,
    device_id: str,
    night_id: Annotated[str, Path(pattern=archive.NIGHT_ID)],
) -> stack_sights.Drawing:
    """What the night's Milky Way picture shows (SPEC §5.2 "What it shows"), placed on a
    square of ``side`` units and in the app's language; 404 when nothing was named."""
    device = await _own(db, user, device_id)
    found = await stack_sights.of_night(db, device.id, night_id, english=english())
    if found is None:
        raise HTTPException(404)
    return found


@router.get("/cameras/{device_id}/products/{night_id}/{name}", response_model=None)
async def product_file(
    request: Request,
    db: DbSession,
    user: AppUser,
    device_id: str,
    night_id: Annotated[str, Path(pattern=archive.NIGHT_ID)],
    name: Annotated[str, Path(pattern=archive.PRODUCT_NAME)],
    variant: FrameVariant = FrameVariant.FULL,
) -> Response:
    """See ``archive.product_file``: the file, or 202 while the hub fetches it."""
    device = await _own(db, user, device_id)
    return await archive.product_file(
        db, request.app.state.images, _registry(request), device.id, night_id, name, variant
    )


@router.get("/cameras/{device_id}/events")
async def camera_events(
    db: DbSession,
    user: AppUser,
    device_id: str,
    before: dt.datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    hide_false: bool = False,
) -> list[EventItem]:
    """Newest detections across nights; page with ``before`` (the last item's ``start``);
    ``hide_false`` leaves out the ones marked as false positives."""
    device = await _own(db, user, device_id)
    rows = await events.events(db, device.id, before=before, limit=limit, hide_false=hide_false)
    return [_event(e) for e in rows]


@router.get("/cameras/{device_id}/nights/{night_id}/events")
async def night_events(
    db: DbSession,
    user: AppUser,
    device_id: str,
    night_id: Annotated[str, Path(pattern=archive.NIGHT_ID)],
) -> list[EventItem]:
    device = await _own(db, user, device_id)
    rows = await events.events(db, device.id, night_id=night_id, limit=1000)
    return [_event(e) for e in rows]


@router.put("/cameras/{device_id}/settings")
async def camera_settings(
    request: Request, body: SetSettingsArgs, db: DbSession, user: AppUser, device_id: str
) -> dict[str, str]:
    """SPEC §6.5 ``set_settings`` (roadmap #2): only the given keys change. Waits for the
    camera's answer; 409 offline, 400 rejected (message in the app's language), 504 no
    answer. The camera then restarts its capture and reports the new values in
    ``status.settings``."""
    found = await queries.visible_one(db, user.id, device_id, "admin")
    if found is None:
        raise HTTPException(404, "Not found")
    device, role = found
    schema, own = settings_form.schema_of(device)
    changes = body.model_dump(mode="json", exclude_unset=True)
    lang = "en" if english() else "de"
    if own and (bad := invalid_settings(schema, changes)):
        names = settings_form.field_labels(schema, lang)
        listed = ", ".join(dict.fromkeys(names.get(k, k) for k in bad))
        raise HTTPException(400, tr(f"Ungültige Angabe: {listed}.", f"Not valid: {listed}."))
    outcome = await settings_mod.apply(
        _registry(request),
        device.id,
        changes,
        settings_form.field_labels(schema, lang),
        owner=role == "owner",
    )
    if not outcome.ok:
        raise HTTPException(outcome.status, outcome.message)
    return {"status": "applied"}


@router.get("/cameras/{device_id}/events/export")
async def export_events(
    db: DbSession, user: AppUser, device_id: str, labelled_only: bool = False
) -> list[dict[str, Any]]:
    """All events with data and the owner's labels, for tuning the detector."""
    device = await _own(db, user, device_id)
    rows = await events.events(db, device.id, limit=100_000)
    return [events.export_row(e) for e in rows if e.label or not labelled_only]


@router.put("/cameras/{device_id}/events/{night_id}/{event_id}/label")
async def label_event(
    request: Request,
    body: LabelRequest,
    db: DbSession,
    user: AppUser,
    device_id: str,
    night_id: Annotated[str, Path(pattern=archive.NIGHT_ID)],
    event_id: Annotated[str, Path(pattern=EVENT_ID_PATTERN)],
) -> EventItem:
    """The owner's verdict, e.g. "false_positive" for "kein Meteor"; null clears it."""
    device = await _own(db, user, device_id, "admin")
    event = await labels.set_on_hub(db, device.id, night_id, event_id, body.label, body.reason)
    await db.commit()
    labels.deliver_later(request.app.state.sessionmaker, _registry(request), device.id)
    return _event(event)


@router.get("/cameras/{device_id}/events/{night_id}/{event_id}/image", response_model=None)
async def event_image(
    request: Request,
    db: DbSession,
    user: AppUser,
    device_id: str,
    night_id: Annotated[str, Path(pattern=archive.NIGHT_ID)],
    event_id: Annotated[str, Path(pattern=EVENT_ID_PATTERN)],
    variant: EventVariant = EventVariant.FULL,
) -> Response:
    """The event's picture, or 202 while the hub fetches the full one from the camera."""
    device = await _own(db, user, device_id)
    return await events.event_file(
        db, request.app.state.images, _registry(request), device.id, night_id, event_id, variant
    )


async def _limit_account(request: Request, user: User) -> None:
    await _limit(request, f"account:{user.id}", ratelimit.LOGIN_PER_ACCOUNT)


def _account_settings(request: Request, user: User) -> AccountSettings:
    return AccountSettings(
        event_keep_days=user.event_keep_days,
        notify_events=user.notify_events,
        notify_offline=user.notify_offline,
        notify_aurora=user.notify_aurora,
        notify_summary=user.notify_summary,
        notify_tonight=user.notify_tonight,
        notify_fireball=user.notify_fireball,
        notify_by_mail=user.notify_by_mail,
        notify_rain=user.notify_rain,
        push_available=request.app.state.notifier.enabled,
        mail_available=request.app.state.mailer.enabled,
        kind=user.kind,
    )


@router.get("/account/settings")
async def get_settings(request: Request, user: AppUser) -> AccountSettings:
    return _account_settings(request, user)


@router.put("/account/settings")
async def put_settings(
    request: Request, body: AccountSettings, db: DbSession, user: AppUser
) -> AccountSettings:
    try:
        if body.event_keep_days is not None:
            accounts.set_event_keep_days(user, body.event_keep_days)
    except accounts.AccountError as exc:
        raise HTTPException(400, exc.message) from None
    if body.notify_events is not None:
        user.notify_events = body.notify_events
    if body.notify_offline is not None:
        user.notify_offline = body.notify_offline
    if body.notify_aurora is not None:
        user.notify_aurora = body.notify_aurora
    if body.notify_summary is not None:
        user.notify_summary = body.notify_summary
    if body.notify_tonight is not None:
        user.notify_tonight = body.notify_tonight
    if body.notify_fireball is not None:
        user.notify_fireball = body.notify_fireball
    if body.notify_by_mail is not None:
        user.notify_by_mail = body.notify_by_mail
    if body.notify_rain is not None:
        user.notify_rain = body.notify_rain
    await db.commit()
    return _account_settings(request, user)


class PushConfig(BaseModel):
    """What the app needs to register with Firebase (public identifiers)."""

    project_id: str
    sender_id: str
    android_app_id: str
    android_api_key: str
    ios_app_id: str
    ios_api_key: str


@router.get("/push/config")
async def push_config(request: Request, settings: SettingsDep) -> PushConfig:
    """404 while the hub cannot send push or the app's registration is not entered."""
    project_id = request.app.state.notifier.project_id
    # From the admin page (admin/stores.py, fcm_app.json), else the settings.
    stores: admin_stores.Stores = request.app.state.stores
    stored: dict[str, Any] = stores.vault.read_json(admin_stores.FCM_APP_FILE) or {}
    ids = {
        key: str(stored.get(key) or getattr(settings, f"fcm_{key}"))
        for key in admin_stores.FCM_APP_FIELDS
    }
    if project_id is None or not ids["sender_id"]:
        raise HTTPException(404)
    return PushConfig(project_id=project_id, **ids)


@router.post("/push/tokens", status_code=204)
async def register_push_token(body: PushTokenRequest, db: DbSession, user: AppUser) -> Response:
    """The app's FCM registration token (roadmap #6); a token moves to the current user."""
    await db.execute(
        pg_insert(PushToken)
        .values(user_id=user.id, token=body.token, platform=body.platform)
        .on_conflict_do_update(
            index_elements=["token"], set_={"user_id": user.id, "platform": body.platform}
        )
    )
    await db.commit()
    return Response(status_code=204)


@router.post("/push/tokens/delete", status_code=204)
async def delete_push_token(body: PushTokenRequest, db: DbSession, user: AppUser) -> Response:
    """On sign-out: this installation stops receiving notifications for this account."""
    await db.execute(
        delete(PushToken).where(PushToken.token == body.token, PushToken.user_id == user.id)
    )
    await db.commit()
    return Response(status_code=204)


@router.post("/account/password", status_code=204)
async def change_password(
    request: Request, body: PasswordChange, db: DbSession, user: AppUser
) -> Response:
    """Roadmap #10: signs out the web and every other app; this app stays signed in."""
    await _limit_account(request, user)
    try:
        await accounts.change_password(
            db, user, body.current, body.new, keep_app_token=hash_token(_bearer(request))
        )
    except accounts.AccountError as exc:
        await db.rollback()
        raise HTTPException(400, exc.message) from None
    await db.commit()
    return Response(status_code=204)


@router.post("/account/delete", status_code=204)
async def delete_account(
    request: Request, body: AccountDelete, db: DbSession, user: AppUser
) -> Response:
    """Roadmap #10: deletes the account at once, unpairs its cameras, removes their images."""
    await _limit_account(request, user)
    if not await verify_secret_async(user.password_hash, body.password):
        raise HTTPException(400, tr("Das Passwort stimmt nicht.", "The password is not right."))
    photos = await sightings.photo_ids(db, user.id)
    device_ids = await accounts.delete_account(db, user)
    await db.commit()
    await finish_deletion(request, device_ids, photos)
    return Response(status_code=204)


@router.put("/cameras/{device_id}/public")
async def set_public(
    request: Request, body: PublicRequest, db: DbSession, user: AppUser, device_id: str
) -> Camera:
    """Opt-in public sky page (roadmap #9); switching off invalidates the link."""
    device = await _own(db, user, device_id, "owner")
    if body.enabled:
        public.enable(device)
    else:
        public.disable(device)
    await db.commit()
    return _camera(device, _registry(request), request.app.state.settings.base_url)
