"""The year in review (devices/year_review.py): for everyone the camera is shared with, and
on the public page when it shows sky values."""

from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select

from allskyhub_server.auth.sessions import SessionInfo
from allskyhub_server.devices import public, year_review
from allskyhub_server.models import Device, NightStat
from allskyhub_server.web.deps import CurrentSession, DbSession, OptionalSession
from allskyhub_server.web.render import render
from allskyhub_server.web.routes_gallery import _own  # pyright: ignore[reportPrivateUsage]
from allskyhub_server.web.routes_public import _device  # pyright: ignore[reportPrivateUsage]
from allskyhub_server.web.templating import UI_ZONE

router = APIRouter()


def _admin(request: Request, session: SessionInfo | None) -> bool:
    admins: frozenset[str] = request.app.state.settings.admins
    return session is not None and session.user.email.lower() in admins


def _today() -> dt.date:
    return dt.datetime.now(UI_ZONE).date()


async def _years(db: DbSession, device: Device, today: dt.date) -> list[int]:
    """Years with nights that can be looked back on, newest first."""
    found = {int(n[:4]) for n in await db.scalars(
        select(NightStat.night_id).where(NightStat.device_id == device.id)
    )}  # fmt: skip
    return sorted((y for y in found if year_review.visible(y, today)), reverse=True)


async def _page(
    request: Request,
    db: DbSession,
    session: SessionInfo | None,
    device: Device,
    year: int,
    *,
    base: str,
    back_url: str,
    name: str,
    cover_url: str,
    meteor_url: str,
    public_url: str | None = None,
) -> Response:
    today = _today()
    # Admins look at the running year before it shows for everyone (a preview).
    preview = _admin(request, session) and year == today.year
    if not year_review.visible(year, today) and not preview:
        raise HTTPException(404)
    review = await year_review.build(db, device, year, cover_url=cover_url, meteor_url=meteor_url)
    if review is not None:
        review.name = name
    return render(
        request,
        "year_review.html",
        {
            "device": device,
            "year": year,
            "years": await _years(db, device, today),
            "review": review,
            "name": name,
            "base": base,
            "back_url": back_url,
            "public_url": public_url,
            "year_over": year < today.year,
            "preview": preview and not year_review.visible(year, today),
            "yr": year_review,
            "stars": year_review.STARS,
        },
        session=session,
    )


@router.get("/cameras/{device_id}/jahr")
async def own_latest(db: DbSession, session: CurrentSession, device_id: str) -> Response:
    device = await _own(db, session, device_id)
    year = year_review.shown_year(_today())
    return RedirectResponse(f"/cameras/{device.id}/jahr/{year}", status_code=303)


@router.get("/cameras/{device_id}/jahr/{year}")
async def own_year(
    request: Request, db: DbSession, session: CurrentSession, device_id: str, year: int
) -> Response:
    device = await _own(db, session, device_id)
    slug = device.public_slug if public.profile(device).sections.sky else None
    base_url = str(request.base_url).rstrip("/")
    return await _page(
        request,
        db,
        session,
        device,
        year,
        base=f"/cameras/{device.id}/jahr",
        back_url=f"/cameras/{device.id}",
        name=device.name or "Allsky",
        cover_url=f"/cameras/{device.id}/frames/{{night_id}}/{{name}}/{{variant}}.jpg",
        meteor_url=f"/cameras/{device.id}/events/{{night_id}}/{{event_id}}/image?variant={{variant}}",
        public_url=f"{base_url}/sky/{slug}/jahr/{year}" if slug else None,
    )


@router.get("/sky/{slug}/jahr/{year}")
async def public_year(
    request: Request, db: DbSession, session: OptionalSession, slug: str, year: int
) -> Response:
    """Only for a public page that shows sky values; pictures as that page shows them."""
    device = await _device(db, slug)
    sections = public.profile(device).sections
    if not sections.sky:
        raise HTTPException(404)
    return await _page(
        request,
        db,
        session,
        device,
        year,
        base=f"/sky/{slug}/jahr",
        back_url=f"/sky/{slug}",
        name=public.title(device),
        cover_url=f"/sky/{slug}/frames/{{night_id}}/{{name}}"
        if sections.loop or sections.archive
        else "",
        meteor_url=f"/sky/{slug}/events/{{night_id}}/{{event_id}}.jpg" if sections.events else "",
    )
