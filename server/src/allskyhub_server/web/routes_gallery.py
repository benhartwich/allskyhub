"""Gallery in the web UI (roadmap #13): nights, frames and night products, like in the app."""

from __future__ import annotations

import calendar
import datetime as dt
import uuid
from typing import Annotated, Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, HTTPException, Path, Query, Request
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from allskyhub_protocol import EVENT_ID_PATTERN, EventVariant, FrameVariant, ProductKind
from allskyhub_server.auth import ratelimit
from allskyhub_server.auth.sessions import SessionInfo
from allskyhub_server.devices import (
    aircraft,
    archive,
    brightness,
    day_aircraft,
    events,
    fireball,
    gmn,
    labels,
    lightning_li,
    meteor_pairs,
    milky_way,
    night_archive,
    overflight_map,
    public,
    queries,
    renders,
    science,
    series,
    sky_chart,
    sky_history,
    sky_overlay,
    sqm_trend,
    stack_sights,
    starless,
    station_solve,
    stats,
    target,
    tonight,
    transients,
)
from allskyhub_server.devices.connections import ConnectionRegistry
from allskyhub_server.devices.event_text import event_rows, event_titles, meteor_summary
from allskyhub_server.devices.images import ImageStore
from allskyhub_server.devices.queries import Role
from allskyhub_server.devices.tonight import ForecastCache
from allskyhub_server.i18n import english, tr
from allskyhub_server.models import (
    AircraftPass,
    Device,
    EventRecord,
    Frame,
    NightStat,
    RenderJob,
)
from allskyhub_server.web import lang
from allskyhub_server.web.deps import CurrentSession, DbSession, csrf_protect
from allskyhub_server.web.render import render
from allskyhub_server.web.templating import MONTHS_EN, UI_ZONE
from allskyhub_sky.objects import catalogue

router = APIRouter(dependencies=[Depends(csrf_protect)])

NightId = Annotated[str, Path(pattern=archive.NIGHT_ID)]
ProductName = Annotated[str, Path(pattern=archive.PRODUCT_NAME)]
EventId = Annotated[str, Path(pattern=EVENT_ID_PATTERN)]
# The sky layers' names follow the page's language (the ash_lang cookie, web/lang.py),
# which the URL does not carry: a stored copy only for the same cookies.
STARLESS_HEADERS = {"Cache-Control": "private, max-age=3600"}
SKY_HEADERS = {"Cache-Control": "private, max-age=300", "Vary": "Cookie"}
PRODUCT_TITLES = {
    "keogram": "Keogramm",
    "startrails": "Sternspuren",
    "timelapse": "Zeitraffer",
    "day_timelapse": "Zeitraffer am Tag",
    "day_keogram": "Keogramm am Tag",
    "deepstack": "Milchstraße (Tiefenstapel)",
    "deepstack_linear": "Tiefenstapel, ungestreckt (TIFF)",
    "panorama": "Panorama",
    "starogram": "Sternspuren-Video",
}
PRODUCT_TITLES_EN = {
    "keogram": "Keogram",
    "startrails": "Star trails",
    "timelapse": "Timelapse",
    "day_timelapse": "Daytime timelapse",
    "day_keogram": "Daytime keogram",
    "deepstack": "Milky Way (deep stack)",
    "deepstack_linear": "Deep stack, not stretched (TIFF)",
    "panorama": "Panorama",
    "starogram": "Star trails video",
}


def product_titles() -> dict[str, str]:
    """``PRODUCT_TITLES`` in the request's language (every page is bilingual, 2026-11-27)."""
    return PRODUCT_TITLES_EN if english() else PRODUCT_TITLES


async def _access(
    db: DbSession, session: SessionInfo, device_id: str, need: Role = "viewer"
) -> tuple[Device, Role]:
    """The camera and the user's role (roadmap C10); 404 below ``need``."""
    found = await queries.visible_one(db, session.user.id, device_id, need)
    if found is None:
        raise HTTPException(404)
    return found


async def _own(
    db: DbSession, session: SessionInfo, device_id: str, need: Role = "viewer"
) -> Device:
    """Everything in the gallery can be seen by everyone the camera is shared with."""
    return (await _access(db, session, device_id, need))[0]


def _registry(request: Request) -> ConnectionRegistry:
    registry: ConnectionRegistry = request.app.state.connections
    return registry


async def _brightness(db: AsyncSession, device: Device, night_id: str) -> dict[str, object]:
    """L37: the night's map on a real frame of it, else as the polar chart."""
    chart = await brightness.night_chart(db, device.id, night_id, english())
    found = await brightness.photo(db, device.id, device.last_status, chart) if chart else None
    return {"brightness_chart": chart, "brightness_photo": found}


GALLERY_STEP = 30
MONTHS = ("Jan", "Feb", "Mär", "Apr", "Mai", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dez")


@router.get("/cameras/{device_id}/gallery")
async def gallery(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    jahr: Annotated[str, Query(pattern=r"^(\d{4}|alle)?$")] = "",
    f: Annotated[list[str] | None, Query(max_length=len(night_archive.FILTERS))] = None,
    klar: Annotated[float, Query(ge=0, le=12)] = 0,
    sort: Annotated[str, Query(max_length=10)] = "neu",
    zeige: Annotated[int, Query(ge=1, le=5000)] = GALLERY_STEP,
) -> Response:
    """Roadmap N13: every night in a calendar, filters, the nights that pass them."""
    device, role = await _access(db, session, device_id)
    everything = await night_archive.nights(db, device.id, session.user.id)
    years = sorted({n.night_id[:4] for n in everything}, reverse=True)
    year = jahr if jahr in (*years, "alle") else (years[0] if years else "")
    nights = [n for n in everything if year == "alle" or n.night_id.startswith(year)]
    chosen = [key for key in night_archive.FILTERS if f and key in f]
    found = night_archive.search(nights, chosen, klar, sort)

    def link(**change: object) -> str:
        """This page with other filters; back at the start of the list unless asked."""
        now: dict[str, object] = {"jahr": year, "f": chosen, "klar": f"{klar:g}", "sort": sort}
        return "?" + urlencode({**now, **change}, doseq=True)

    return render(
        request,
        "gallery.html",
        {
            "device": device,
            "role": role,
            "nights": nights,
            "found": found[:zeige],
            "count": len(found),
            "marked": {n.night_id for n in found} if chosen or klar else None,
            "calendar": _calendar(nights),
            "month_names": MONTHS_EN if english() else MONTHS,
            "years": years,
            "year": year,
            "filters": night_archive.filter_names(),
            "chosen": chosen,
            "clear": klar,
            "sort": sort,
            "sorts": night_archive.sort_names(),
            "link": link,
            "more": link(zeige=zeige + GALLERY_STEP) if len(found) > zeige else None,
        },
        session=session,
    )


def _calendar(
    nights: list[night_archive.Night],
) -> list[tuple[str, list[tuple[int, list[night_archive.Night | None]]]]]:
    """Years, the newest first, with their months and one place for every day."""
    by_id = {n.night_id: n for n in nights}
    return [
        (
            year,
            [
                (
                    month,
                    [
                        by_id.get(f"{year}{month:02d}{day:02d}")
                        for day in range(1, calendar.monthrange(int(year), month)[1] + 1)
                    ],
                )
                for month in range(1, 13)
            ],
        )
        for year in sorted({n.night_id[:4] for n in nights}, reverse=True)
    ]


@router.post("/cameras/{device_id}/nights/{night_id}/stern")
async def night_star(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    night_id: NightId,
    on: Annotated[bool, Form()] = False,
) -> Response:
    """The star keeps pictures on the hub, so it is for those who run the camera."""
    device = await _own(db, session, device_id, "admin")
    if on and not await night_archive.known(db, device.id, night_id):
        raise HTTPException(404)
    problem = None
    try:
        await night_archive.star(db, device.id, night_id, on)
        if on:
            fetch: night_archive.StarFetch = request.app.state.star_fetch
            await fetch.next(db, device.id, dt.datetime.now(dt.UTC))
    except night_archive.FavoritesFullError:
        limit, on = night_archive.MAX_FAVORITES, False
        problem = tr(
            f"Mehr als {limit} Favoriten pro Kamera gehen nicht.",
            f"More than {limit} favourites per camera are not possible.",
        )
    if request.headers.get("hx-request") == "true":
        return render(
            request,
            "_night_star.html",
            {"device": device, "night_id": night_id, "starred": on, "may_star": True,
             "problem": problem},
            session=session,
        )  # fmt: skip
    if problem:
        raise HTTPException(409, problem)
    return RedirectResponse(f"/cameras/{device.id}/nights/{night_id}", status_code=303)


@router.post("/cameras/{device_id}/nights/{night_id}/notiz")
async def night_note(
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    night_id: NightId,
    text: Annotated[str, Form(max_length=2000)] = "",
) -> Response:
    device = await _own(db, session, device_id)
    if not await night_archive.known(db, device.id, night_id):
        raise HTTPException(404)
    await night_archive.write_note(db, device.id, night_id, session.user.id, text)
    return RedirectResponse(f"/cameras/{device.id}/nights/{night_id}#notiz", status_code=303)


@router.get("/cameras/{device_id}/nights/{night_id}/nacht.zip")
async def night_zip(
    request: Request, db: DbSession, session: CurrentSession, device_id: str, night_id: NightId
) -> Response:
    """Everything the hub holds of the night in one file."""
    device = await _own(db, session, device_id)
    if not await night_archive.known(db, device.id, night_id):
        raise HTTPException(404)
    try:
        await ratelimit.hit(
            request.app.state.engine,
            f"night-zip:{session.user.id}",
            ratelimit.NIGHT_ZIP_PER_USER,
        )
    except ratelimit.RateLimitedError as exc:
        raise HTTPException(
            429,
            tr("Zu viele Downloads. Bitte später noch einmal versuchen.",
               "Too many downloads. Please try again later."),
            {"Retry-After": str(exc.retry_after)},
        ) from None  # fmt: skip
    store: ImageStore = request.app.state.images
    note = await night_archive.note_of(db, device.id, night_id, session.user.id)
    content = await night_archive.bundle(db, store, device, night_id, note, _zone(device))
    # The dependency ends only after the last byte: a slow download must not hold one of
    # the few database connections all the while.
    await db.close()
    return StreamingResponse(
        night_archive.zipped(content),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="allskyhub-{night_id}.zip"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/cameras/{device_id}/nights/{night_id}")
async def night(
    request: Request, db: DbSession, session: CurrentSession, device_id: str, night_id: NightId
) -> Response:
    device, role = await _access(db, session, device_id)
    all_events = await events.events(db, device.id, night_id=night_id, limit=2000)
    # Overflights are dismissed meteors (SPEC §6.4): apart from the night's events, linked.
    night_events = [e for e in all_events if not events.dismissed(e)]
    return render(
        request,
        "night.html",
        {
            "device": device,
            "night_id": night_id,
            "frames": await archive.night_frames(db, device.id, night_id),
            "sky_charts": sky_chart.charts(await archive.night_sky(db, device.id, night_id))
            + sky_chart.charts(
                await archive.night_status(db, device.id, *_night_window(device, night_id)),
                sky_chart.STATUS_SERIES,
            ),
            "products": await archive.night_products(db, device.id, night_id),
            **await _brightness(db, device, night_id),
            "events": events.collapse(night_events),
            "meteors": meteor_summary(night_events),
            "overflights": events.overflight_count(all_events),
            "day_aircraft": await day_aircraft.count(db, device.id, night_id),
            "titles": product_titles(),
            "event_titles": event_titles(),
            "stat": await db.get(NightStat, (device.id, night_id)),
            "starred": await night_archive.favorite(db, device.id, night_id) is not None,
            "may_star": role != "viewer",
            "note": await night_archive.note_of(db, device.id, night_id, session.user.id),
            "note_length": night_archive.NOTE_LENGTH,
            "known": await night_archive.known(db, device.id, night_id),
        },
        session=session,
    )


@router.get("/cameras/{device_id}/himmel")
async def sky_history_page(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    nacht: Annotated[str | None, Query(pattern=archive.NIGHT_ID)] = None,
) -> Response:
    """Draft 6: a night's saved frames one after the other with the sky drawn over them
    (devices/sky_history.py); the newest night with frames unless ``nacht`` says."""
    device = await _own(db, session, device_id)
    nights = [n for n in await archive.nights(db, device.id) if n.frames][:30]
    where = sky_history_place(device)
    tonight_id = _tonight_id(device, where)
    if tonight_id and all(n.night_id != tonight_id for n in nights):
        nights.insert(0, archive.NightSummary(tonight_id))  # step 2: no frames yet
    with_frames = next((n.night_id for n in nights if n.frames), None)
    night_id = nacht or with_frames or tonight_id
    frames = await archive.night_frames(db, device.id, night_id) if night_id else []
    times: list[dict[str, str]] = []
    if night_id and where:
        window = sky_history.night_window(night_id, *where, _zone(device))
        if window:
            times = [
                {"at": t.isoformat(), "clock": t.astimezone(UI_ZONE).strftime("%H:%M")}
                for t in sky_history.planetarium_times(window)
            ]
    return render(
        request,
        "sky_history.html",
        {
            "device": device,
            "night_id": night_id,
            "nights": nights,
            "tonight_id": tonight_id,
            "times": times,
            "frames": [
                {
                    "name": f.name,
                    "at": f.captured_at.isoformat(),
                    "clock": f.captured_at.astimezone(UI_ZONE).strftime("%H:%M"),
                    "full": f.has_full,
                }
                for f in frames
            ],
        },
        session=session,
    )


@router.get("/cameras/{device_id}/himmel/{night_id}/{name}.json")
async def sky_history_frame(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    night_id: NightId,
    name: Annotated[str, Path(pattern=archive.FRAME_NAME)],
) -> JSONResponse:
    """The sky over one saved frame at its time (draft 6)."""
    device = await _own(db, session, device_id)
    frame = await db.scalar(
        select(Frame).where(
            Frame.device_id == device.id, Frame.night_id == night_id, Frame.name == name
        )
    )
    if frame is None:
        raise HTTPException(404)
    satellites = request.app.state.bright_satellites.loaded()
    night_events = await events.events(db, device.id, night_id=night_id, limit=2000)
    drawn = await sky_history.frame_sky(
        db, device, frame.captured_at, satellites, night_events, english=lang.is_en(request)
    )
    return JSONResponse(drawn or {}, headers=SKY_HEADERS)


def sky_history_place(device: Device) -> tuple[float, float] | None:
    from allskyhub_server.devices import bright_satellites

    return bright_satellites.location(device.last_status)


def _tonight_id(device: Device, where: tuple[float, float] | None) -> str | None:
    """The night still ahead or running at the camera (its evening's date), for the
    planetarium before any frame of it is stored."""
    if where is None:
        return None
    zone = _zone(device)
    night = tonight.night_now(dt.datetime.now(dt.UTC), *where, zone)
    evening = night.sunset or night.dusk
    return evening.astimezone(zone).strftime("%Y%m%d") if evening else None


@router.get("/cameras/{device_id}/himmel/{night_id}/zeit")
async def sky_history_time(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    night_id: NightId,
    at: dt.datetime,
) -> JSONResponse:
    """Draft 6, step 2: the sky at any time of the night, without a frame (planetarium);
    only between that night's sunset and sunrise."""
    device = await _own(db, session, device_id)
    where = sky_history_place(device)
    window = sky_history.night_window(night_id, *where, _zone(device)) if where else None
    if at.tzinfo is None:
        at = at.replace(tzinfo=dt.UTC)
    slack = sky_history.PLANETARIUM_STEP
    if window is None or not window[0] - slack <= at <= window[1] + slack:
        raise HTTPException(422, tr("Zeit außerhalb dieser Nacht", "Time outside this night"))
    satellites = request.app.state.bright_satellites.loaded()
    night_events = await events.events(db, device.id, night_id=night_id, limit=2000)
    drawn = await sky_history.frame_sky(
        db, device, at, satellites, night_events, english=lang.is_en(request)
    )
    return JSONResponse(drawn or {}, headers=SKY_HEADERS)


@router.get("/cameras/{device_id}/frames/{night_id}/{name}/ohne-sterne.jpg")
async def frame_without_stars(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    night_id: NightId,
    name: Annotated[str, Path(pattern=archive.FRAME_NAME)],
) -> Response:
    """SPEC §6.11: a stored night frame without its stars, worked out now and not kept."""
    device = await _own(db, session, device_id)
    frame = await db.scalar(
        select(Frame).where(
            Frame.device_id == device.id, Frame.night_id == night_id, Frame.name == name
        )
    )
    store: ImageStore = request.app.state.images
    path = store.frame_path(device.id, night_id, name, FrameVariant.FULL)
    if frame is None or frame.mode != "night" or not path.is_file():
        raise HTTPException(404)
    found = await sky_history.orientation_at(db, device, frame.captured_at)
    moon = starless.moon_at(
        frame.captured_at,
        sky_history_place(device),
        station_solve.from_orientation(found) if found else None,
    )
    # Seconds of work: the connection to the database goes back first.
    await db.close()
    worker: starless.Starless = request.app.state.starless
    try:
        body = await worker.jpeg(path, moon)
    except starless.Busy:
        return JSONResponse({"status": "busy"}, status_code=503, headers={"Retry-After": "10"})
    except ValueError:
        raise HTTPException(404) from None
    return Response(body, media_type="image/jpeg", headers=STARLESS_HEADERS)


@router.get("/cameras/{device_id}/frames/{night_id}/{name}/{variant}.jpg")
async def frame_image(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    night_id: NightId,
    name: Annotated[str, Path(pattern=archive.FRAME_NAME)],
    variant: FrameVariant,
) -> Response:
    device = await _own(db, session, device_id)
    return await archive.frame_file(
        db, request.app.state.images, _registry(request), device.id, night_id, name, variant
    )


@router.get("/cameras/{device_id}/milchstrasse")
async def milky_way_page(
    request: Request, db: DbSession, session: CurrentSession, device_id: str
) -> Response:
    """All Milky Way pictures of the camera, newest first."""
    device = await _own(db, session, device_id)
    found = await milky_way.pictures(db, device.id, english=lang.is_en(request))
    return render(request, "milky_way.html", {"device": device, "pictures": found}, session=session)


@router.get("/cameras/{device_id}/products/{night_id}/{name}/file", response_model=None)
async def product_file(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    night_id: NightId,
    name: ProductName,
    variant: FrameVariant = FrameVariant.FULL,
) -> Response:
    device = await _own(db, session, device_id)
    return await archive.product_file(
        db, request.app.state.images, _registry(request), device.id, night_id, name, variant
    )


@router.get("/cameras/{device_id}/products/{night_id}/{name}")
async def product_page(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    night_id: NightId,
    name: ProductName,
) -> Response:
    """Viewer page; when the hub does not have the file yet it asks the camera and the page
    polls ``…/state`` until it is there."""
    device = await _own(db, session, device_id)
    return render(
        request,
        "product.html",
        {**await _product_state(request, db, device, night_id, name), "titles": product_titles()},
        session=session,
    )


@router.get("/cameras/{device_id}/products/{night_id}/{name}/state")
async def product_state(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    night_id: NightId,
    name: ProductName,
) -> Response:
    device = await _own(db, session, device_id)
    return render(
        request,
        "_product_view.html",
        await _product_state(request, db, device, night_id, name),
        session=session,
    )


async def _product_state(
    request: Request, db: DbSession, device: Device, night_id: str, name: str
) -> dict[str, object]:
    product = next(
        (p for p in await archive.night_products(db, device.id, night_id) if p.name == name), None
    )
    if product is None:
        raise HTTPException(404)
    registry = _registry(request)
    state = "ready"
    if not product.has_full:
        pending = registry.is_pending(device.id, night_id, name, FrameVariant.FULL, "product")
        requested = pending or await registry.request_product(
            device.id, night_id, name, FrameVariant.FULL
        )
        state = "fetching" if requested else "offline"
    sights = None
    if product.kind == ProductKind.DEEPSTACK.value and state == "ready":
        en = lang.is_en(request)
        sights = await stack_sights.of_night(db, device.id, night_id, english=en)
    return {
        "device": device, "night_id": night_id, "product": product, "state": state,
        "sights": sights,
    }  # fmt: skip


@router.get("/cameras/{device_id}/events")
async def event_list(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    page: Annotated[int, Query(ge=1, le=1000)] = 1,
    all: bool = False,
) -> Response:
    """All detections, newest first, 50 per page; false positives only with ``all``."""
    device = await _own(db, session, device_id)
    rows = await events.events(db, device.id, limit=50 * page + 1, hide_false=not all)
    return render(
        request,
        "events.html",
        {
            "device": device,
            "events": events.collapse(rows[50 * (page - 1) : 50 * page]),
            "page": page,
            "more": len(rows) > 50 * page,
            "show_all": all,
            "event_titles": event_titles(),
        },
        session=session,
    )


@router.get("/cameras/{device_id}/ueberfluege")
async def overflights(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    nacht: Annotated[str | None, Query(pattern=r"^\d{8}$")] = None,
) -> Response:
    """SPEC §6.4 Overflights (roadmap L29): the night's satellites, aircraft and unknown
    objects on a sky map that plays like a timelapse, and as a compact list."""
    device = await _own(db, session, device_id)
    meteor_nights = await db.scalars(
        select(EventRecord.night_id)
        .where(
            EventRecord.device_id == device.id,
            EventRecord.kind == "meteor",
        )
        .group_by(EventRecord.night_id)
        .order_by(EventRecord.night_id.desc())
        .limit(90)
    )
    day_nights = await db.scalars(  # roadmap H9: days with aircraft count too
        select(AircraftPass.night_id)
        .where(AircraftPass.device_id == device.id)
        .group_by(AircraftPass.night_id)
        .order_by(AircraftPass.night_id.desc())
        .limit(90)
    )
    nights = sorted({*meteor_nights, *day_nights}, reverse=True)[:90]
    night_id = nacht or (nights[0] if nights else None)
    day_passes = await day_aircraft.for_night(db, device.id, night_id) if night_id else []
    tracks: list[overflight_map.Track] = []
    skies: list[overflight_map.Sky] = []
    if night_id is not None:
        rows = await db.scalars(
            select(EventRecord)
            .where(
                EventRecord.device_id == device.id,
                EventRecord.night_id == night_id,
                EventRecord.kind == "meteor",
            )
            .order_by(EventRecord.start)
        )
        tracks = overflight_map.tracks(list(rows))
    if tracks:
        first, last = tracks[0].event.start, max(t.event.end for t in tracks)
        skies = overflight_map.skies(series.location(device, public=False), first, last)
    newer = [n for n in nights if night_id and n > night_id]
    older = [n for n in nights if night_id and n < night_id]
    return render(
        request,
        "overflights.html",
        {
            "device": device,
            "night_id": night_id,
            "nights": nights,
            "newer": newer[-1] if newer else None,
            "older": older[0] if older else None,
            "tracks": tracks,
            "mapped": [t for t in tracks if t.path],
            "night_lines": overflight_map.lines([t for t in tracks if t.path]),
            "day_lines": overflight_map.day_lines(day_passes),
            "skies": skies,
            "group_titles": MAP_GROUPS_EN if english() else MAP_GROUPS,
            "one": OVERFLIGHT_TITLES_EN if english() else OVERFLIGHT_TITLES,
            "count": events.overflight_count([t.event for t in tracks]),
            "meteor_count": sum(t.group == "meteor" for t in tracks),
            "zone": str(series.zone(device)),
            "map": overflight_map,
            "day_passes": day_passes,
            "adsb_link": day_aircraft.adsb_link,
            "credit": aircraft.CREDIT,
        },
        session=session,
    )


OVERFLIGHT_TITLES = {
    "satellite": "Satellit", "aircraft": "Flugzeug", "unknown": "Unbekannt", "meteor": "Meteor",
}  # fmt: skip
# The map's kinds: the overflights and, for comparison, the possible meteors.
MAP_GROUPS = {**events.OVERFLIGHT_GROUPS, "meteor": "Meteore"}
OVERFLIGHT_HEADINGS = {**OVERFLIGHT_TITLES, "unknown": "Unbekanntes Objekt"}
OVERFLIGHT_TITLES_EN = {
    "satellite": "Satellite", "aircraft": "Aircraft", "unknown": "Unknown", "meteor": "Meteor",
}  # fmt: skip
MAP_GROUPS_EN = {"satellite": "Satellites", "aircraft": "Aircraft", "unknown": "Unknown",
                 "meteor": "Meteors"}  # fmt: skip
OVERFLIGHT_HEADINGS_EN = {**OVERFLIGHT_TITLES_EN, "unknown": "Unknown object"}


async def _event(db: DbSession, device: Device, night_id: str, event_id: str) -> EventRecord:
    for event in await events.events(db, device.id, night_id=night_id, limit=1000):
        if event.event_id == event_id:
            return event
    raise HTTPException(404)


async def _event_state(request: Request, device: Device, event: EventRecord) -> str:
    """ready, fetching (the hub asked the camera), offline or none (no picture)."""
    if not event.has_image:
        return "none"
    if event.has_full:
        return "ready"
    registry = _registry(request)
    if registry.is_pending(
        device.id, event.night_id, event.event_id, EventVariant.FULL, "event"
    ) or await registry.request_event(device.id, event.night_id, event.event_id, EventVariant.FULL):
        return "fetching"
    return "offline"


@router.get("/cameras/{device_id}/flugzeuge/{pass_id}")
async def day_pass(
    request: Request, db: DbSession, session: CurrentSession, device_id: str, pass_id: str
) -> Response:
    """Roadmap H9 (SPEC §7.8 By day): one aircraft's pass on the camera's frame nearest its
    highest point, drawn with the lens; the full frame is fetched when first opened."""
    device = await _own(db, session, device_id)
    found = await day_aircraft.one(db, device.id, pass_id)
    if found is None:
        raise HTTPException(404)
    frame = await day_aircraft.frame_for(db, found)
    if frame is not None and not frame.has_full:
        await _registry(request).request_upload(
            device.id, frame.night_id, frame.name, FrameVariant.FULL
        )
    return render(
        request,
        "day_pass.html",
        {
            "device": device,
            "p": found,
            "frame": frame,
            "drawing": sky_overlay.day_pass(device.last_status, found),
            "adsb_link": day_aircraft.adsb_link(found),
            "credit": aircraft.CREDIT,
        },
        session=session,
    )


@router.get("/cameras/{device_id}/events/{night_id}/{event_id}")
async def event_page(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    night_id: NightId,
    event_id: EventId,
    von: str = "",
) -> Response:
    device = await _own(db, session, device_id)
    event = await _event(db, device, night_id, event_id)
    seen_too: list[dict[str, Any]] = []
    for pair, other in await meteor_pairs.for_event(db, device.id, event.event_id):
        # The reader's own, not the owner's: a member sees only what is shared with them.
        own = other.owner_id == session.user.id
        credit = public.credit(other, session.user.id)
        other_event = pair.event_b if pair.device_a == device.id else pair.event_a
        camera = {
            "name": credit["name"],
            "link": (f"/cameras/{other.id}/events/{other_event[7:15]}/{other_event}" if own
                     else credit["link"]),
        }  # fmt: skip
        # The pairs of one meteor solved together (devices/meteor_pairs.py) share one
        # solution: one card naming all the other cameras (Benjamin, 2026-11-05).
        joint = next(
            (s for s in seen_too if len(pair.cameras) > 2 and s["pair"].cameras == pair.cameras),
            None,
        )
        if joint is not None:
            joint["cameras"].append(camera)
            continue
        seen_too.append({
            "pair": pair,
            "fireball": fireball.is_fireball(pair),
            "meteorite": pair.low_km <= fireball.METEORITE_END_KM,
            "cameras": [camera],
        })  # fmt: skip
    return render(
        request,
        "event.html",
        {
            "device": device,
            "event": event,
            "state": await _event_state(request, device, event),
            "rows": event_rows(event) + await _network_rows(db, event),
            "has_frame": events.has_frame(event),
            # SPEC §6.4 Overflights: named as what they are, and back to their list.
            "heading": (
                (OVERFLIGHT_HEADINGS_EN if english() else OVERFLIGHT_HEADINGS)[group]
                if (group := events.overflight(event))
                else event_titles().get(event.kind, event.kind)
            ),
            "back_overflights": von == "ueberfluege",
            "original_state": "ready" if event.has_original else "none",
            "crop": events.crop(event),
            "seen_too": seen_too,
            "gmn": next(iter(await gmn.for_events(db, device.id, [event.event_id])), None),
            "gmn_source": gmn.SOURCE,
            "gmn_shower": gmn.shower_name,
            "fireball": science.fireball_facts(event),
            "fireball_form": science.FIREBALL_FORM,
            "event_titles": event_titles(),
            "label_reasons": labels.REASONS_EN if english() else labels.REASONS,
        },
        session=session,
    )


@router.get("/cameras/{device_id}/events/{night_id}/{event_id}/state")
async def event_state(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    night_id: NightId,
    event_id: EventId,
) -> Response:
    device = await _own(db, session, device_id)
    event = await _event(db, device, night_id, event_id)
    return render(
        request,
        "_event_view.html",
        {"device": device, "event": event, "state": await _event_state(request, device, event)},
        session=session,
    )


# Polls of "wird geholt" for the original before the page gives up (every 3 s).
ORIGINAL_POLLS = 20


@router.get("/cameras/{device_id}/events/{night_id}/{event_id}/original")
async def event_original(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    night_id: NightId,
    event_id: EventId,
    n: Annotated[int, Query(ge=0, le=ORIGINAL_POLLS)] = 0,
) -> Response:
    """SPEC §6.5 (roadmap L28): the whole frame with the event's window outlined; fetched
    from the camera when someone asks (false positives) or not there yet."""
    device = await _own(db, session, device_id)
    event = await _event(db, device, night_id, event_id)
    state = "none"
    if events.has_frame(event):
        state = "ready" if event.has_original else "offline"
        registry = _registry(request)
        if (
            not event.has_original
            and n < ORIGINAL_POLLS
            and (
                registry.is_pending(
                    device.id, event.night_id, event.event_id, EventVariant.ORIGINAL, "event"
                )
                or await registry.request_event(
                    device.id, event.night_id, event.event_id, EventVariant.ORIGINAL
                )
            )
        ):
            state = "fetching"
        elif not event.has_original and n >= ORIGINAL_POLLS:
            state = "gone"
    return render(
        request,
        "_event_original.html",
        {
            "device": device,
            "event": event,
            "original_state": state,
            "crop": events.crop(event),
            "n": n + 1,
        },
        session=session,
    )


@router.get("/cameras/{device_id}/events/{night_id}/{event_id}/image", response_model=None)
async def event_image(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    night_id: NightId,
    event_id: EventId,
    variant: EventVariant = EventVariant.FULL,
) -> Response:
    device = await _own(db, session, device_id)
    return await events.event_file(
        db, request.app.state.images, _registry(request), device.id, night_id, event_id, variant
    )


@router.post("/cameras/{device_id}/events/{night_id}/{event_id}/label")
async def label_event(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    night_id: NightId,
    event_id: EventId,
    label: Annotated[str, Form()],
    reason: Annotated[str, Form(max_length=16)] = "",
) -> Response:
    """ "Kein Meteor" (with a reason) / "Echt" / reset; ``label`` "" clears it (owner,
    admin). The camera gets it too (SPEC §6.4 Labels)."""
    device = await _own(db, session, device_id, "admin")
    # The reason buttons send "false_positive:<reason>".
    label, _, picked = label.partition(":")
    reason = picked or reason
    await labels.set_on_hub(db, device.id, night_id, event_id, label or None, reason or None)
    await db.commit()
    labels.deliver_later(request.app.state.sessionmaker, _registry(request), device.id)
    return RedirectResponse(f"/cameras/{device.id}/events/{night_id}/{event_id}", status_code=303)


@router.get("/cameras/{device_id}/events.json")
async def export_events(db: DbSession, session: CurrentSession, device_id: str) -> Response:
    """Download of all events with labels (for tuning the detector)."""
    device = await _own(db, session, device_id)
    rows = [events.export_row(e) for e in await events.events(db, device.id, limit=100_000)]
    return JSONResponse(
        rows,
        headers={"Content-Disposition": f'attachment; filename="events-{device.id[:8]}.json"'},
    )


@router.get("/cameras/{device_id}/storms/{storm}")
async def storm_page(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    storm: Annotated[str, Path(pattern=events.STORM_PATTERN)],
) -> Response:
    """All flashes of one thunderstorm (SPEC §6.4 lightning ``data.storm``)."""
    device = await _own(db, session, device_id)
    flashes = await events.storm_flashes(db, device.id, storm)
    if not flashes:
        raise HTTPException(404)
    return render(
        request,
        "storm.html",
        {
            "device": device,
            "storm": events.Storm(storm, flashes),
            "event_titles": event_titles(),
            "li": lightning_li.storm_check(flashes),
            "direction": lightning_li.direction,
        },
        session=session,
    )


@router.get("/cameras/{device_id}/stats")
async def statistics(
    request: Request, db: DbSession, session: CurrentSession, device_id: str, year: int = 0
) -> Response:
    """Roadmap C7: clear nights, sky brightness and detections per month."""
    device = await _own(db, session, device_id)
    this_year = dt.datetime.now(dt.UTC).year
    chosen = year if 2000 <= year <= this_year + 1 else this_year
    return render(
        request,
        "stats.html",
        {
            "device": device,
            "stats": await stats.year(db, device.id, chosen),
            "trend": await sqm_trend.for_device(db, device),
        },
        session=session,
    )


NIGHT_PATTERN = r"^\d{8}$"


@router.get("/cameras/{device_id}/charts")
async def charts_page(
    request: Request, db: DbSession, session: CurrentSession, device_id: str
) -> Response:
    """The measurement viewer: sky values and the camera's own state over a chosen range."""
    device = await _own(db, session, device_id)
    return render(
        request,
        "charts.html",
        {
            "device": device,
            "data_url": f"/cameras/{device.id}/charts/data",
            "nights_url": f"/cameras/{device.id}/charts/nights",
            "back_url": f"/cameras/{device.id}",
            "back_title": device.name,
            "with_status": True,
        },
        session=session,
    )


@router.get("/cameras/{device_id}/charts/data")
async def charts_data(
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    night: Annotated[str | None, Query(pattern=NIGHT_PATTERN)] = None,
    hours: int | None = None,
) -> JSONResponse:
    device = await _own(db, session, device_id)
    rng = await series.resolve(db, device, night, hours, dt.datetime.now(dt.UTC))
    data = await series.load(db, device, rng, with_status=True, public=False)
    return JSONResponse(data, headers={"Cache-Control": "private, no-store"})


@router.get("/cameras/{device_id}/charts/nights")
async def charts_nights(
    db: DbSession, session: CurrentSession, device_id: str, year: int = 0
) -> JSONResponse:
    """Roadmap C7 over a year: darkest sky and clear hours per night, with the moon."""
    device = await _own(db, session, device_id)
    this_year = dt.datetime.now(dt.UTC).year
    chosen = year if 2000 <= year <= this_year + 1 else this_year
    data = await series.nights(db, device, chosen)
    return JSONResponse(data, headers={"Cache-Control": "private, no-store"})


def _night_window(device: Device, night_id: str) -> tuple[dt.datetime, dt.datetime]:
    """Local noon of the evening to noon of the next day (SPEC §4.5 night id)."""
    zone = _zone(device)
    evening = dt.datetime.strptime(night_id, "%Y%m%d").replace(hour=12, tzinfo=zone)
    return evening.astimezone(dt.UTC), (evening + dt.timedelta(days=1)).astimezone(dt.UTC)


def _zone(device: Device) -> ZoneInfo:
    settings: dict[str, Any] = (device.last_status or {}).get("settings") or {}
    return tonight.zone_for(settings.get("timezone"))


async def _render_page(
    request: Request, db: DbSession, session: SessionInfo, device: Device, **extra: object
) -> Response:
    jobs = list(
        await db.scalars(
            select(RenderJob)
            .where(RenderJob.device_id == device.id)
            .order_by(RenderJob.created_at.desc())
        )
    )
    zone = _zone(device)
    now = dt.datetime.now(zone)
    evening = (now - dt.timedelta(days=1)).replace(hour=18, minute=0, second=0, microsecond=0)
    return render(
        request,
        "renders.html",
        {
            "device": device,
            "jobs": jobs,
            "zone": zone,
            "busy": any(j.state in ("queued", "running") for j in jobs),
            "default_start": evening.strftime("%Y-%m-%dT%H:%M"),
            "default_end": (evening + dt.timedelta(hours=14)).strftime("%Y-%m-%dT%H:%M"),
            "default_from": (now.date() - dt.timedelta(days=30)).isoformat(),
            "default_to": now.date().isoformat(),
            "role": "admin",
            **extra,
        },
        session=session,
        status_code=400 if extra.get("error") else 200,
    )


@router.get("/cameras/{device_id}/renders")
async def renders_page(
    request: Request, db: DbSession, session: CurrentSession, device_id: str
) -> Response:
    """Roadmap C8: timelapse over a chosen period, keogram over several nights."""
    device, role = await _access(db, session, device_id)
    return await _render_page(request, db, session, device, role=role)


@router.get("/cameras/{device_id}/renders/list")
async def renders_list(
    request: Request, db: DbSession, session: CurrentSession, device_id: str
) -> Response:
    """Polled while a job runs."""
    device = await _own(db, session, device_id)
    jobs = list(
        await db.scalars(
            select(RenderJob)
            .where(RenderJob.device_id == device.id)
            .order_by(RenderJob.created_at.desc())
        )
    )
    busy = any(j.state in ("queued", "running") for j in jobs)
    context = {"device": device, "jobs": jobs, "zone": _zone(device), "busy": busy}
    return render(request, "_render_jobs.html", context, session=session)


def _local(value: str, zone: ZoneInfo) -> dt.datetime:
    return dt.datetime.fromisoformat(value).replace(tzinfo=zone).astimezone(dt.UTC)


@router.post("/cameras/{device_id}/renders")
async def render_request(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    kind: Annotated[str, Form()],
    start: Annotated[str, Form(max_length=20)] = "",
    end: Annotated[str, Form(max_length=20)] = "",
    fps: Annotated[int, Form()] = 25,
) -> Response:
    device = await _own(db, session, device_id, "admin")
    zone = _zone(device)
    try:
        if kind == "keogram":
            begin = _local(f"{start}T00:00", zone)
            finish = _local(f"{end}T23:59", zone)
        else:
            begin, finish = _local(start, zone), _local(end, zone)
        await renders.request(db, device, kind, begin, finish, fps)
    except ValueError:
        return await _render_page(
            request,
            db,
            session,
            device,
            error=tr("Bitte Datum und Uhrzeit angeben.", "Please give a date and time."),
        )
    except renders.RenderError as exc:
        return await _render_page(request, db, session, device, error=str(exc))
    await db.commit()
    request.app.state.renderer.wake()
    return RedirectResponse(f"/cameras/{device.id}/renders", status_code=303)


async def _job(db: DbSession, device: Device, job_id: str) -> RenderJob:
    try:
        job = await db.get(RenderJob, uuid.UUID(job_id))
    except ValueError:
        job = None
    if job is None or job.device_id != device.id:
        raise HTTPException(404)
    return job


@router.get("/cameras/{device_id}/renders/{job_id}/file", response_model=None)
async def render_file(
    request: Request, db: DbSession, session: CurrentSession, device_id: str, job_id: str
) -> Response:
    device = await _own(db, session, device_id)
    job = await _job(db, device, job_id)
    store: ImageStore = request.app.state.images
    path = store.render_path(device.id, str(job.id), renders.SUFFIX[job.kind])
    if job.state != "done" or not path.is_file():
        raise HTTPException(404)
    return FileResponse(
        path,
        media_type=renders.MEDIA[job.kind],
        headers={"Cache-Control": "private, max-age=86400"},
    )


@router.post("/cameras/{device_id}/renders/{job_id}/delete")
async def render_delete(
    request: Request, db: DbSession, session: CurrentSession, device_id: str, job_id: str
) -> Response:
    device = await _own(db, session, device_id, "admin")
    job = await _job(db, device, job_id)
    if job.state == "running":
        return await _render_page(
            request,
            db,
            session,
            device,
            error=tr("Läuft gerade, bitte warten.", "Running right now, please wait."),
        )
    store: ImageStore = request.app.state.images
    store.render_path(device.id, str(job.id), renders.SUFFIX[job.kind]).unlink(missing_ok=True)
    await db.delete(job)
    await db.commit()
    return RedirectResponse(f"/cameras/{device.id}/renders", status_code=303)


@router.get("/cameras/{device_id}/export")
async def export_page(
    request: Request, db: DbSession, session: CurrentSession, device_id: str
) -> Response:
    """Roadmap C11: downloads for science."""
    device = await _own(db, session, device_id)
    context = {
        "device": device,
        "exports": science.EXPORTS,
        "globe_at_night": science.GLOBE_AT_NIGHT,
    }
    return render(request, "export.html", context, session=session)


@router.get("/cameras/{device_id}/export/{name}.csv")
async def export_csv(db: DbSession, session: CurrentSession, device_id: str, name: str) -> Response:
    device = await _own(db, session, device_id)
    if name not in science.EXPORTS:
        raise HTTPException(404)
    body, filename = await science.export(db, device, name)
    return Response(
        body,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/cameras/{device_id}/ziel")
async def target_page(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    device_id: str,
    objekt: Annotated[str, Query(max_length=20)] = "",
) -> Response:
    """Roadmap H4: is an object clear now and in the next hours?"""
    device = await _own(db, session, device_id)
    chosen = target.find(objekt) if objekt else None
    found = None
    if chosen is not None:
        settings: dict[str, Any] = (device.last_status or {}).get("settings") or {}
        lat, lon = settings.get("latitude"), settings.get("longitude")
        hours: list[tonight.Hour] = []
        if isinstance(lat, int | float) and isinstance(lon, int | float):
            forecast: ForecastCache = request.app.state.forecast
            hours = await forecast.get(float(lat), float(lon))
        found = target.plan(chosen, device.last_status, hours, dt.datetime.now(dt.UTC))
    return render(
        request,
        "target.html",
        {
            "device": device,
            "objects": catalogue(),
            "chosen": chosen,
            "plan": found,
            "unknown": bool(objekt) and chosen is None,
            "verdicts": target.VERDICT_TEXT_EN if english() else target.VERDICT_TEXT,
        },
        session=session,
    )


async def _network_rows(db: AsyncSession, event: EventRecord) -> list[tuple[str, str]]:
    """Roadmap H7: how many cameras saw a new point of light (without naming them)."""
    if event.kind != "transient":
        return []
    n = await transients.seen_by(db, event)
    if n < 2:
        return [(tr("Netz", "Network"), tr("nur diese Kamera bisher", "only this camera so far"))]
    seen = tr(f"bestätigt: {n} Kameras sehen ihn", f"confirmed: {n} cameras see it")
    return [(tr("Netz", "Network"), seen)]
