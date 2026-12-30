"""Cameras of the signed-in user: list, pairing by code, latest image, live view, removal."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from pydantic import ValidationError
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from allskyhub_protocol import CloseCode, FrameVariant, LocalUi
from allskyhub_server.api import read as read_api
from allskyhub_server.auth import ratelimit
from allskyhub_server.auth.sessions import SessionInfo
from allskyhub_server.auth.tokens import hash_token, new_token
from allskyhub_server.billing import plus
from allskyhub_server.devices import (
    aircraft,
    archive,
    bright_satellites,
    brightness,
    camera_map,
    discord,
    domains,
    events,
    flight_map,
    health,
    map_tiles,
    milky_way,
    night_summary,
    nowcast,
    pairing,
    public,
    queries,
    sat_globe,
    security,
    settings_form,
    sharing,
    star_size,
    tonight,
    youtube,
)
from allskyhub_server.devices import settings as camera_settings
from allskyhub_server.devices import update as update_command
from allskyhub_server.devices.connections import ConnectionRegistry
from allskyhub_server.devices.event_text import event_titles, orientation_line, update_line
from allskyhub_server.devices.images import ImageStore
from allskyhub_server.devices.queries import Role
from allskyhub_server.devices.tonight import ForecastCache
from allskyhub_server.i18n import english, tr
from allskyhub_server.models import Device, Product, ReadKey, User
from allskyhub_server.web import flash
from allskyhub_server.web.deps import (
    CurrentSession,
    DbSession,
    OptionalSession,
    SettingsDep,
    client_ip,
    csrf_protect,
)
from allskyhub_server.web.render import render

router = APIRouter(dependencies=[Depends(csrf_protect)])


def _registry(request: Request) -> ConnectionRegistry:
    registry: ConnectionRegistry = request.app.state.connections
    return registry


async def _visible(
    db: DbSession, session: SessionInfo, device_id: str, need: Role = "viewer"
) -> tuple[Device, Role]:
    """Roadmap C10: shared cameras; 404 below ``need``."""
    found = await queries.visible_one(db, session.user.id, device_id, need)
    # A station (SPEC §10) has its own pages (web/routes_stations.py), no camera ones.
    if found is None or found[0].kind == "station":
        raise HTTPException(404)
    return found


async def _own_device(db: DbSession, session: SessionInfo, device_id: str) -> Device:
    """404 for unknown devices and devices of other accounts alike."""
    device = await queries.owned_one(db, session.user.id, device_id)
    if device is None or device.kind == "station":
        raise HTTPException(404)
    return device


@router.get("/")
async def home(request: Request, db: DbSession, session: OptionalSession) -> Response:
    """Signed in: the user's cameras. Otherwise the public start page, German or English
    (web/lang.py)."""
    if session is None:
        return render(request, "landing.html", {"cameras": await camera_map.home_cameras(db)})
    registry = _registry(request)
    now = dt.datetime.now(dt.UTC)
    cameras = [
        (d, registry.is_online(d.id), health.check(d, registry.is_online(d.id), now), role)
        for d, role in await queries.visible(db, session.user.id)
    ]
    own_stations = (
        await db.scalars(
            select(Device)
            .where(Device.owner_id == session.user.id, Device.kind == "station")
            .order_by(Device.paired_at)
        )
    ).all()
    return render(
        request,
        "home.html",
        {
            "cameras": cameras,
            "stations": own_stations,
            "security_notices": await security.open_for(db, session.user.id),
        },
        session=session,
    )


@router.get("/cameras/pair")
async def pair_form(request: Request, session: CurrentSession, code: str = "") -> Response:
    return render(request, "pair.html", {"code": code}, session=session)


@router.post("/cameras/pair")
async def pair(
    request: Request,
    db: DbSession,
    settings: SettingsDep,
    session: CurrentSession,
    code: Annotated[str, Form(max_length=20)],
    name: Annotated[str, Form(max_length=100)] = "",
) -> Response:
    """SPEC §6.2 step 3 (fallback: typing the code)."""
    engine = request.app.state.engine
    try:
        await ratelimit.hit(engine, f"claim:user:{session.user.id}", ratelimit.CLAIM_PER_USER)
        await ratelimit.hit(
            engine, f"claim:ip:{client_ip(request, settings)}", ratelimit.CLAIM_PER_IP
        )
        device = await pairing.claim(db, session.user.id, code, name)
    except ratelimit.RateLimitedError:
        error = tr(
            "Zu viele Versuche. Bitte später erneut versuchen.",
            "Too many attempts. Please try again later.",
        )
        status = 429
    except pairing.PairingError as exc:
        await db.rollback()
        error, status = str(exc), 400
    else:
        await db.commit()
        return RedirectResponse(f"/cameras/{device.id}", status_code=303)
    return render(
        request,
        "pair.html",
        {"code": code, "name": name, "error": error},
        session=session,
        status_code=status,
    )


@router.get("/cameras/{device_id}")
async def camera(
    request: Request, db: DbSession, session: CurrentSession, device_id: str
) -> Response:
    station = await queries.owned_one(db, session.user.id, device_id)
    if station is not None and station.kind == "station":
        return RedirectResponse(f"/stationen/{station.id}", status_code=303)
    device, role = await _visible(db, session, device_id)
    status, kept = flash.take(request, session)
    new_key = kept.get("read_key") if role == "owner" else None
    context = await _camera_context(
        request, db, device, role=role, read_key_new=new_key, update_asked=kept.get("update_asked")
    )
    return render(request, "camera.html", context, session=session, status_code=status)


@router.post("/cameras/{device_id}/update")
async def update_now(
    request: Request, db: DbSession, session: CurrentSession, device_id: str
) -> Response:
    """SPEC §6.5 `update`: the owner asks the camera to install a newer version now."""
    device, _ = await _visible(db, session, device_id, "owner")
    outcome = await update_command.ask(_registry(request), device.id)
    shown = {"ok": outcome.ok, "text": outcome.message}
    return flash.redirect(
        request, session, f"/cameras/{device.id}", outcome.status, {"update_asked": shown}
    )


async def _trial_free(db: DbSession, device: Device) -> bool:
    """Whether the owner's account may still start the free Plus month."""
    if device.owner_id is None:
        return False
    owner = await db.get(User, device.owner_id)
    return owner is not None and owner.plus_trial_at is None


async def _brightness(db: AsyncSession, device: Device, now: dt.datetime) -> dict[str, object]:
    """L37: the newest night map, as a real frame of that night with colour regions
    (Benjamin, 2026-11-30), else as the polar chart."""
    chart = await brightness.latest_chart(db, device.id, now.date(), english())
    found = await brightness.photo(db, device.id, device.last_status, chart) if chart else None
    return {"brightness_chart": chart, "brightness_photo": found}


async def _camera_context(
    request: Request,
    db: DbSession,
    device: Device,
    form: dict[str, str] | None = None,
    role: Role = "owner",
    **extra: object,
) -> dict[str, object]:
    forecast: ForecastCache = request.app.state.forecast
    online = _registry(request).is_online(device.id)
    now = dt.datetime.now(dt.UTC)
    schema, own_schema = settings_form.schema_of(device)
    current = settings_form.current_values(device)
    return {
        "device": device,
        "public_profile": public.profile(device),
        "public_coordinates": public.coordinates(device),
        "tonight": await tonight.for_device(
            forecast, device.last_status, now, request.app.state.tles
        ),
        "nowcast": await nowcast.for_device(db, forecast, device, now),
        "last_night": await _last_night(db, device),
        # Two: with an earlier one the card links to the page with all of them.
        "milky_way": await milky_way.pictures(db, device.id, english=english(), limit=2),
        **await _brightness(db, device, now),
        "health": await health.full_check(db, device, online, now, forecast),
        "hfr_usual": await star_size.usual_now(db, device),
        "paused": health.paused(device),
        "setup_steps": health.setup_steps(device) if online else [],
        "reboot_required": health.reboot_required(device),
        "online": online,
        "events": events.collapse(await events.events(db, device.id, limit=200, hide_false=True))[
            :6
        ],
        "event_titles": event_titles(),
        "settings_groups": settings_form.groups(schema, current, form, _lang()),
        "own_schema": own_schema,
        "orientation": orientation_line(device.last_status),
        "update": update_line(device.last_status),
        "settings_reported": bool(current),
        "local_ui": _local_ui(device) if role == "owner" else None,
        "role": role,
        "observatory": public.observatory(device),
        "charts": await archive.recent_charts(db, device.id, now - dt.timedelta(hours=24)),
        "members": await sharing.members(db, device.id) if role == "owner" else [],
        "discord": discord.settings_of(device) if role == "owner" else None,
        "plus": await plus.state(db, device, now) if role == "owner" else None,
        "plus_message": plus.message(request.query_params.get("plus", "")),
        "plus_trial_free": role == "owner" and await _trial_free(db, device),
        "billing": request.app.state.settings.billing,
        "price_month": tr(plus.PRICE_MONTH, plus.PRICE_MONTH_EN),
        "price_year": tr(plus.PRICE_YEAR, plus.PRICE_YEAR_EN),
        "discord_kinds": discord.kinds(),
        "youtube": youtube.settings_of(device) if role == "owner" else None,
        "youtube_available": role == "owner" and request.app.state.youtube.available,
        "youtube_privacy": youtube.PRIVACY_EN if english() else youtube.PRIVACY,
        "youtube_videos": await _youtube_videos(db, device) if role == "owner" else [],
        "masked": discord.masked,
        "read_keys": await _read_keys(db, device) if role == "owner" else [],
        **extra,
    }


def _local_ui(device: Device) -> str | None:
    """SPEC §6.3 `local_ui`: the address of the camera's own page at home, as last sent."""
    try:
        at = LocalUi.model_validate((device.last_status or {}).get("local_ui"))
    except ValidationError:
        return None
    return f"{'https' if at.https else 'http'}://{at.address}:{at.port}"


async def _youtube_videos(db: DbSession, device: Device) -> list[tuple[str, str, str]]:
    """Roadmap H5: the last uploads as (night id, kind, address)."""
    if device.youtube is None:
        return []
    rows = await db.execute(
        select(Product.night_id, Product.kind, Product.youtube_id)
        .where(Product.device_id == device.id, Product.youtube_id.is_not(None))
        .order_by(Product.night_id.desc())
        .limit(5)
    )
    return [(night, kind, youtube.video_url(video)) for night, kind, video in rows if video]


async def _last_night(db: DbSession, device: Device) -> night_summary.NightSummary | None:
    """Roadmap C3: the night that ended this morning, if anything is known about it."""
    settings: dict[str, Any] = (device.last_status or {}).get("settings") or {}
    zone = tonight.zone_for(settings.get("timezone"))
    night_id = night_summary.last_night_id(dt.datetime.now(dt.UTC), zone)
    summary = await night_summary.summarize(db, device.id, night_id)
    return None if summary.empty else summary


@router.get("/cameras/{device_id}/live")
async def live_fragment(
    request: Request, db: DbSession, session: CurrentSession, device_id: str
) -> Response:
    """Polled by the camera page while it is open: marks the device as watched, so the hub
    asks for every frame (SPEC §6.5)."""
    device, _ = await _visible(db, session, device_id)
    registry = _registry(request)
    registry.touch_live(device.id)
    _warm_satellites(request)
    # Draft B: the balloons of the camera's cell, asked in the background.
    where = bright_satellites.location(device.last_status)
    if where is not None:
        request.app.state.radiosondes.warm(*where)
    return render(
        request,
        "_live.html",
        {
            "device": device,
            "online": registry.is_online(device.id),
            "hfr_usual": await star_size.usual_now(db, device),
        },
        session=session,
    )


_warming: set[asyncio.Task[Any]] = set()


def _warm_satellites(request: Request) -> None:
    """Draft 1: load the bright satellites' elements once in the background, so the live
    image can draw them; the page never waits for CelesTrak."""
    catalogue = request.app.state.bright_satellites
    if catalogue.loaded() is None and not _warming:
        task = asyncio.create_task(catalogue.get())
        _warming.add(task)
        task.add_done_callback(_warming.discard)


SatFilter = bright_satellites.Filter


@router.get("/cameras/{device_id}/satelliten")
async def satellites_fragment(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    f: SatFilter = "jetzt",
) -> Response:
    """Draft 5: the bright satellites over the camera, now (naked eye or above the
    horizon) or tonight's good passes (devices/bright_satellites.py)."""
    device, _ = await _visible(db, session, device_id)
    where = bright_satellites.location(device.last_status)
    catalogue = await request.app.state.bright_satellites.get() if where else None
    found = await bright_satellites.view(catalogue, device.last_status, f, dt.datetime.now(dt.UTC))
    context: dict[str, Any] = {
        "device": device,
        "f": f,
        "where": found.where,
        "loaded": found.loaded,
        "now_list": found.now_list,
        "passes": found.passes,
    }
    return render(request, "_satellites.html", context, session=session)


@router.get("/cameras/{device_id}/satelliten/3d")
async def satellites_3d(
    request: Request, db: DbSession, session: CurrentSession, device_id: str
) -> Response:
    """Draft D: the bright satellites around the Earth (devices/sat_globe.py); the globe
    loads its data from the JSON below. Only the camera's viewers: it shows the place."""
    device, _ = await _visible(db, session, device_id)
    _warm_satellites(request)
    where = bright_satellites.location(device.last_status)
    return render(
        request, "satellites_3d.html", {"device": device, "where": where}, session=session
    )


@router.get("/cameras/{device_id}/satelliten/3d.json")
async def satellites_3d_json(
    request: Request, db: DbSession, session: CurrentSession, device_id: str
) -> JSONResponse:
    device, _ = await _visible(db, session, device_id)
    where = bright_satellites.location(device.last_status)
    if where is None:
        raise HTTPException(404)
    catalogue = await request.app.state.bright_satellites.get()
    data = await asyncio.to_thread(
        sat_globe.globe, catalogue, where[0], where[1], dt.datetime.now(dt.UTC)
    )
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@router.get("/cameras/{device_id}/flugzeuge")
async def flight_map_page(
    request: Request, db: DbSession, session: CurrentSession, device_id: str
) -> Response:
    """Draft 7: the aircraft around the camera on a map, with the area where they show in
    the picture (devices/flight_map.py). Owners and shared viewers only: it shows the
    camera's exact place."""
    device, _ = await _visible(db, session, device_id)
    where = bright_satellites.location(device.last_status)
    rings = flight_map.rings(*where) if where else []
    return render(
        request,
        "flight_map.html",
        {
            "device": device,
            "where": where,
            "rings": rings,
            "map_config": {
                "maxZoom": map_tiles.MAX_ZOOM,
                "layers": {
                    key: {"maxZoom": t.max_zoom, "credit": t.credit}
                    for key, t in map_tiles.LAYERS.items()
                },
                "camera": where,
                "rings": [{"elevation": r.elevation, "km": r.km} for r in rings],
            },
            "adsb": aircraft.current is not None,
        },
        session=session,
    )


@router.get("/cameras/{device_id}/flugzeuge.json")
async def flight_map_data(
    request: Request, db: DbSession, session: CurrentSession, device_id: str
) -> JSONResponse:
    """Polled by the map every 10 s; keeps the camera's aircraft coming (SPEC §7.8)."""
    device, _ = await _visible(db, session, device_id)
    where = bright_satellites.location(device.last_status)
    watch = aircraft.current
    if where is None or watch is None:
        return JSONResponse({"planes": [], "credit": aircraft.CREDIT})
    watch.watched(device.id)
    now = dt.datetime.now(dt.UTC)
    found = flight_map.planes(watch.tracks, *where, now, device.id)
    return JSONResponse(
        {
            "credit": aircraft.CREDIT,
            "planes": [
                {
                    "hex": p.hex,
                    "name": p.name,
                    "type": p.type_code,
                    "alt_km": round(p.alt_m / 1000, 1),
                    "lat": round(p.lat, 4),
                    "lon": round(p.lon, 4),
                    "track": p.track_deg,
                    "elevation": round(p.elevation, 1),
                    "distance_km": round(p.distance_km, 1),
                    "in_picture": p.in_picture,
                    "trail": [[round(a, 4), round(b, 4)] for a, b in p.trail],
                }
                for p in found
            ],
        }
    )


@router.get("/cameras/{device_id}/image/{variant}.jpg")
async def image(
    request: Request, db: DbSession, session: CurrentSession, device_id: str, variant: FrameVariant
) -> Response:
    device, _ = await _visible(db, session, device_id)
    store: ImageStore = request.app.state.images
    path = store.path(device.id, variant)
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.post("/cameras/{device_id}/remove")
async def remove(
    request: Request, db: DbSession, session: CurrentSession, device_id: str
) -> Response:
    """SPEC §6.2 step 4: unpair; the device registers again and gets a new code."""
    device = await _own_device(db, session, device_id)
    await pairing.unpair(db, device)
    await db.commit()
    store: ImageStore = request.app.state.images
    store.delete_device(device.id)
    await _registry(request).close(device.id, CloseCode.UNPAIRED)
    return RedirectResponse("/", status_code=303)


@router.post("/cameras/{device_id}/public")
async def set_public(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    enabled: Annotated[bool, Form()],
) -> Response:
    """Opt-in public sky page (roadmap #9)."""
    device = await _own_device(db, session, device_id)
    if enabled:
        public.enable(device)
    else:
        public.disable(device)
    await db.commit()
    return RedirectResponse(f"/cameras/{device.id}", status_code=303)


PUBLIC_TEXTS = ("title", "location_label", "camera", "lens", "computer", "owner", "notes")
PUBLIC_SECTIONS = {
    "live": "Aktuelles Bild",
    "loop": "Die letzte Stunde als Loop",
    "events": "Meteore, Polarlicht und Blitze",
    "sky": "Himmelsqualität (Wolken, SQM, Sterne)",
    "aurora": "Polarlicht-Aussichten (Kp-Index)",
    "archive": "Nachtarchiv mit Keogramm und Sternspuren",
    "observatory": "Was das Teleskop gerade aufnimmt (N.I.N.A.: Ziel, Sequenz, letztes Bild)",
}
PUBLIC_SECTIONS_EN = {
    "live": "Current image",
    "loop": "The last hour as a loop",
    "events": "Meteors, aurora and lightning",
    "sky": "Sky quality (clouds, SQM, stars)",
    "aurora": "Aurora outlook (Kp index)",
    "archive": "Night archive with keogram and star trails",
    "observatory": "What the telescope is imaging now (N.I.N.A.: target, sequence, last image)",
}


def _sections() -> dict[str, str]:
    return PUBLIC_SECTIONS_EN if english() else PUBLIC_SECTIONS


def _lang() -> str:
    return "en" if english() else "de"


@router.post("/cameras/{device_id}/public/visibility")
async def public_visibility(
    request: Request, db: DbSession, session: CurrentSession, device_id: str
) -> Response:
    """The switches from the camera page: camera map, start page, Milky Way picture."""
    device = await _own_device(db, session, device_id)
    form = await request.form()
    profile = public.profile(device).model_copy(
        update={"show_coordinates": form.get("show_coordinates") == "on"}
    )
    device.public_profile = profile.model_dump()
    device.public_on_home = form.get("on_home") == "on"
    device.public_milky_way = form.get("milky_way") == "on"
    await db.commit()
    return RedirectResponse(f"/cameras/{device.id}#oeffentlich", status_code=303)


@router.get("/cameras/{device_id}/public/edit")
async def public_edit(
    request: Request, db: DbSession, session: CurrentSession, device_id: str
) -> Response:
    device = await _own_device(db, session, device_id)
    return render(request, "public_edit.html", _public_edit_context(device), session=session)


def _public_edit_context(device: Device) -> dict[str, object]:
    return {"device": device, "profile": public.profile(device), "sections": _sections()}


@router.post("/cameras/{device_id}/public/edit")
async def public_save(
    request: Request, db: DbSession, session: CurrentSession, device_id: str
) -> Response:
    """What the public page shows (devices/public.py PublicProfile)."""
    device = await _own_device(db, session, device_id)
    form = await request.form()
    data: dict[str, Any] = {key: str(form.get(key) or "") for key in PUBLIC_TEXTS}
    data["show_coordinates"] = form.get("show_coordinates") == "on"
    device.public_on_home = form.get("on_home") == "on"
    device.public_milky_way = form.get("milky_way") == "on"
    data["sections"] = {key: form.get(f"section_{key}") == "on" for key in PUBLIC_SECTIONS}
    try:
        profile = public.PublicProfile.model_validate(data)
    except ValidationError:
        return render(
            request,
            "public_edit.html",
            {
                "device": device,
                "profile": public.profile(device),
                "sections": _sections(),
                "error": tr(
                    "Ein Text ist zu lang (Titel 100, Felder 200, Notizen 2000 Zeichen).",
                    "A text is too long (title 100, fields 200, notes 2000 characters).",
                ),
            },
            session=session,
            status_code=400,
        )
    device.public_profile = profile.model_dump()
    await db.commit()
    return RedirectResponse(f"/cameras/{device.id}", status_code=303)


SAVED = "Gespeichert. Die Kamera startet die Aufnahme neu und meldet sich gleich wieder."


@router.post("/cameras/{device_id}/settings")
async def change_settings(
    request: Request, db: DbSession, session: CurrentSession, device_id: str
) -> Response:
    """SPEC §6.5 ``set_settings`` from the web UI, form from the schema (§6.9); owner and
    admins (roadmap C10)."""
    device, role = await _visible(db, session, device_id, "admin")
    form = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
    schema, _ = settings_form.schema_of(device)
    diff, error = settings_form.changes(schema, settings_form.current_values(device), form, _lang())
    notice = None
    if error is None and not diff:
        # Nothing differs from what the camera reports now (e.g. the page was older than
        # its last status): no error, the page shows the current values again.
        notice = tr(
            "Nichts zu speichern: Die Kamera hat diese Einstellungen schon.",
            "Nothing to save: the camera has these settings already.",
        )
        form = {}
    elif error is None:
        outcome = await camera_settings.apply(
            _registry(request),
            device.id,
            diff,
            settings_form.field_labels(schema, _lang()),
            owner=role == "owner",
        )
        error = outcome.message
        if outcome.ok:
            notice = tr(
                "Gespeichert. Die Kamera startet die Aufnahme neu und meldet sich gleich wieder.",
                "Saved. The camera restarts its capture and reports back in a moment.",
            )
    context = await _camera_context(
        request, db, device, form, role=role, error=error, notice=notice
    )
    return render(
        request, "camera.html", context, session=session, status_code=200 if error is None else 400
    )


@router.post("/cameras/{device_id}/members")
async def share(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    email: Annotated[str, Form(max_length=254)],
    role: Annotated[str, Form(max_length=10)] = "viewer",
) -> Response:
    """Roadmap C10: share the camera with an existing account (owner only)."""
    device = await _own_device(db, session, device_id)
    try:
        await sharing.limit(request.app.state.engine, session.user.id)
        await sharing.add(db, device, email, role)
    except sharing.SharingError as exc:
        # Nothing was written; no rollback (it would expire the loaded device).
        context = await _camera_context(request, db, device, error=str(exc))
        return render(request, "camera.html", context, session=session, status_code=400)
    await db.commit()
    return RedirectResponse(f"/cameras/{device.id}#teilen", status_code=303)


@router.post("/cameras/{device_id}/members/{user_id}/remove")
async def unshare(
    db: DbSession, session: CurrentSession, device_id: str, user_id: uuid.UUID
) -> Response:
    """The owner removes someone, or a member leaves the camera."""
    if user_id == session.user.id:
        device, _ = await _visible(db, session, device_id)
        await sharing.remove(db, device.id, user_id)
        await db.commit()
        return RedirectResponse("/", status_code=303)
    device = await _own_device(db, session, device_id)
    await sharing.remove(db, device.id, user_id)
    await db.commit()
    return RedirectResponse(f"/cameras/{device.id}#teilen", status_code=303)


# Read-only keys for other apps (api/read.py), e.g. bortle; owner only.

READ_KEYS_MAX = 20


async def _read_keys(db: DbSession, device: Device) -> list[ReadKey]:
    rows = await db.scalars(
        select(ReadKey).where(ReadKey.device_id == device.id).order_by(ReadKey.created_at)
    )
    return list(rows)


@router.post("/cameras/{device_id}/read-keys")
async def read_key_new(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    label: Annotated[str, Form(max_length=200)] = "",
) -> Response:
    """A new key, shown once on the camera page; the others keep working."""
    device = await _own_device(db, session, device_id)
    if len(await _read_keys(db, device)) >= READ_KEYS_MAX:
        context = await _camera_context(
            request, db, device,
            read_key_error=tr(f"Höchstens {READ_KEYS_MAX} Schlüssel pro Kamera.",
                              f"At most {READ_KEYS_MAX} keys per camera."),
        )  # fmt: skip
        return render(request, "camera.html", context, session=session, status_code=400)
    token = new_token()
    shown = read_api.PREFIX + token
    db.add(
        ReadKey(
            token_hash=hash_token(token),
            device_id=device.id,
            user_id=session.user.id,
            label=" ".join(label.split())[:60],
            prefix=shown[:8],
        )
    )
    await db.commit()
    return flash.redirect(request, session, f"/cameras/{device.id}", 200, {"read_key": shown})


@router.post("/cameras/{device_id}/read-keys/{key_id}/revoke")
async def read_key_revoke(
    db: DbSession, session: CurrentSession, device_id: str, key_id: str
) -> Response:
    """``key_id`` is the key's SHA-256 in hex (it is no secret)."""
    device = await _own_device(db, session, device_id)
    try:
        key_hash = bytes.fromhex(key_id)
    except ValueError:
        raise HTTPException(404) from None
    await db.execute(
        delete(ReadKey).where(ReadKey.device_id == device.id, ReadKey.token_hash == key_hash)
    )
    await db.commit()
    return RedirectResponse(f"/cameras/{device.id}#apps", status_code=303)


@router.post("/cameras/{device_id}/public/domain")
async def public_domain(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    settings: SettingsDep,
    device_id: str,
    domain: Annotated[str, Form(max_length=300)],
) -> Response:
    """Roadmap #17: the public page under the owner's own domain."""
    device = await _own_device(db, session, device_id)
    try:
        await ratelimit.hit(
            request.app.state.engine, f"domain:user:{session.user.id}", ratelimit.DOMAIN_PER_USER
        )
        await domains.request(db, device, domain, settings.base_url, settings.data_dir)
    except (domains.DomainError, ratelimit.RateLimitedError) as exc:
        limited = isinstance(exc, ratelimit.RateLimitedError)
        error = (
            tr(
                "Zu viele Versuche. Bitte später erneut versuchen.",
                "Too many attempts. Please try again later.",
            )
            if limited
            else str(exc)
        )
        return render(
            request,
            "public_edit.html",
            {**_public_edit_context(device), "domain_error": error, "domain_value": domain},
            session=session,
            status_code=429 if limited else 400,
        )
    await db.commit()
    return RedirectResponse(f"/cameras/{device.id}/public/edit#domain", status_code=303)


@router.post("/cameras/{device_id}/public/domain/remove")
async def public_domain_remove(
    db: DbSession, session: CurrentSession, settings: SettingsDep, device_id: str
) -> Response:
    device = await _own_device(db, session, device_id)
    domains.remove(device, settings.data_dir)
    await db.commit()
    return RedirectResponse(f"/cameras/{device.id}/public/edit#domain", status_code=303)


@router.post("/cameras/{device_id}/network")
async def network_save(
    request: Request, db: DbSession, session: CurrentSession, device_id: str
) -> Response:
    """Audit L2: the owner's consent to the network of other owners' cameras."""
    device = await _own_device(db, session, device_id)
    device.network = (await request.form()).get("network") == "on"
    await db.commit()
    return RedirectResponse(f"/cameras/{device.id}#netz", status_code=303)


@router.post("/cameras/{device_id}/day-aircraft")
async def day_aircraft_save(
    request: Request, db: DbSession, session: CurrentSession, device_id: str
) -> Response:
    """Roadmap H9 (SPEC §7.8 By day): the owner's switch for the day list."""
    device = await _own_device(db, session, device_id)
    device.day_aircraft = (await request.form()).get("day_aircraft") == "on"
    await db.commit()
    return RedirectResponse(f"/cameras/{device.id}#flugzeuge", status_code=303)


@router.post("/cameras/{device_id}/discord")
async def discord_save(
    request: Request, db: DbSession, session: CurrentSession, device_id: str
) -> Response:
    """Roadmap H5: the webhook and what goes to the channel; an empty address keeps the
    stored one."""
    device = await _own_device(db, session, device_id)
    form = await request.form()
    old = discord.settings_of(device)
    webhook = str(form.get("webhook") or "").strip() or (old.webhook if old else "")
    try:
        config = discord.DiscordSettings(
            webhook=webhook,
            kinds=[k for k in discord.KINDS if form.get(f"kind_{k}") == "on"],  # pyright: ignore[reportArgumentType]
            summary=form.get("summary") == "on",
        )
    except ValidationError:
        context = await _camera_context(request, db, device, error=discord.BAD_WEBHOOK)
        return render(request, "camera.html", context, session=session, status_code=400)
    device.discord = config.model_dump()
    await db.commit()
    return RedirectResponse(f"/cameras/{device.id}#discord", status_code=303)


@router.post("/cameras/{device_id}/discord/test")
async def discord_test(
    request: Request, db: DbSession, session: CurrentSession, device_id: str
) -> Response:
    device = await _own_device(db, session, device_id)
    try:
        await ratelimit.hit(
            request.app.state.engine, f"discord-test:{device.id}", ratelimit.DISCORD_TEST
        )
        poster: discord.Discord = request.app.state.notifier.discord
        result = await poster.test(device)
    except ratelimit.RateLimitedError:
        result = "limited"
    notice = error = None
    if result == "limited":
        error = tr(
            "Bitte ein paar Minuten warten, bevor du noch eine Testnachricht schickst.",
            "Please wait a few minutes before you send another test message.",
        )
    elif result == "ok":
        notice = tr(
            "Testnachricht gesendet. Schau in deinen Discord-Kanal.",
            "Test message sent. Have a look at your Discord channel.",
        )
    elif result == "gone":
        error = tr(
            "Discord kennt diesen Webhook nicht (mehr). Bitte eine neue Adresse eintragen.",
            "Discord does not know this webhook (any more). Please enter a new address.",
        )
    else:
        error = tr(
            "Discord war nicht erreichbar. Bitte später noch einmal versuchen.",
            "Discord could not be reached. Please try again later.",
        )
    context = await _camera_context(request, db, device, error=error, notice=notice)
    return render(request, "camera.html", context, session=session)


@router.post("/cameras/{device_id}/discord/remove")
async def discord_remove(db: DbSession, session: CurrentSession, device_id: str) -> Response:
    device = await _own_device(db, session, device_id)
    device.discord = None
    await db.commit()
    return RedirectResponse(f"/cameras/{device.id}#discord", status_code=303)


# --- Roadmap H5: YouTube (devices/youtube.py) ---------------------------------------------
# Google's consent page comes back to /youtube/callback; the state travels in a short-lived
# cookie, so only the browser that started can finish.


def _youtube(request: Request) -> youtube.YouTube:
    service: youtube.YouTube = request.app.state.youtube
    return service


async def _youtube_error(
    request: Request, db: DbSession, session: CurrentSession, device: Device, error: str
) -> Response:
    context = await _camera_context(request, db, device, error=error)
    return render(request, "camera.html", context, session=session, status_code=400)


@router.post("/cameras/{device_id}/youtube/verbinden")
async def youtube_start(
    request: Request, db: DbSession, session: CurrentSession, device_id: str
) -> Response:
    device = await _own_device(db, session, device_id)
    try:
        url, cookie = _youtube(request).start(device.id)
    except youtube.YouTubeError as exc:
        return await _youtube_error(request, db, session, device, str(exc))
    response = RedirectResponse(url, status_code=303)
    response.set_cookie(
        youtube.STATE_COOKIE,
        cookie,
        max_age=youtube.STATE_AGE_S,
        path=youtube.CALLBACK,
        httponly=True,
        secure=request.app.state.settings.session_cookie_secure,
        samesite="lax",  # Google's redirect back is a top-level GET
    )
    return response


@router.get(youtube.CALLBACK)
async def youtube_callback(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    state: str = "",
    code: str = "",
    error: str = "",
) -> Response:
    device_id = youtube.check_state(request.cookies.get(youtube.STATE_COOKIE), state)
    if device_id is None:
        return RedirectResponse("/", status_code=303)
    device = await _own_device(db, session, device_id)
    if error or not code:
        response = await _youtube_error(
            request, db, session, device, "Die Verbindung mit YouTube wurde abgebrochen."
        )
    else:
        service = _youtube(request)
        try:
            refresh = await service.connect(code[:2048])
        except youtube.YouTubeError as exc:
            response = await _youtube_error(request, db, session, device, str(exc))
        else:
            old = youtube.settings_of(device)
            if old is not None and old.refresh_token != refresh:
                await service.revoke(old.refresh_token)
            settings: dict[str, Any] = (device.last_status or {}).get("settings") or {}
            zone = tonight.zone_for(settings.get("timezone"))
            config = youtube.YouTubeSettings(
                refresh_token=refresh,
                privacy=old.privacy if old else "unlisted",
                day=old.day if old else False,
                since=night_summary.last_night_id(dt.datetime.now(dt.UTC), zone),
            )
            device.youtube = config.model_dump()
            await db.commit()
            response = RedirectResponse(f"/cameras/{device.id}#youtube", status_code=303)
    response.delete_cookie(youtube.STATE_COOKIE, path=youtube.CALLBACK)
    return response


@router.post("/cameras/{device_id}/youtube")
async def youtube_save(
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    privacy: Annotated[str, Form(max_length=16)] = "unlisted",
    day: Annotated[str, Form(max_length=4)] = "",
) -> Response:
    device = await _own_device(db, session, device_id)
    config = youtube.settings_of(device)
    if config is not None and privacy in youtube.PRIVACY:
        device.youtube = {**config.model_dump(), "privacy": privacy, "day": day == "on"}
        await db.commit()
    return RedirectResponse(f"/cameras/{device.id}#youtube", status_code=303)


@router.post("/cameras/{device_id}/youtube/trennen")
async def youtube_remove(
    request: Request, db: DbSession, session: CurrentSession, device_id: str
) -> Response:
    device = await _own_device(db, session, device_id)
    config = youtube.settings_of(device)
    device.youtube = None
    await db.commit()
    if config is not None:
        await _youtube(request).revoke(config.refresh_token)
    return RedirectResponse(f"/cameras/{device.id}#youtube", status_code=303)
