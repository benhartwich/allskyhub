"""The night archive in the app (roadmap N13; devices/night_archive.py)."""

from __future__ import annotations

import datetime as dt
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Request
from pydantic import BaseModel, Field

from allskyhub_server.api.app import AppUser, _In  # pyright: ignore[reportPrivateUsage]
from allskyhub_server.devices import archive, night_archive, queries
from allskyhub_server.devices.queries import Role
from allskyhub_server.i18n import english, tr
from allskyhub_server.models import Device, User
from allskyhub_server.web.deps import DbSession
from allskyhub_server.web.templating import kept_shower

router = APIRouter(prefix="/api/v1/cameras/{device_id}")

NightId = Annotated[str, Path(pattern=archive.NIGHT_ID)]


class ArchiveNight(BaseModel):
    night_id: str
    clear_hours: float | None
    estimated: bool  # judged from the timelapse, not measured
    best_sqm: float | None
    darkest: bool  # among the darkest tenth of this camera's nights
    meteors: int
    shower: str | None
    aurora: int
    storms: int
    moon: float  # lit share, 0..1
    favorite: bool
    note: str  # the user's own
    keogram: bool  # its thumbnail is here
    # As in /nights: what there is to open.
    frames: int
    first: dt.datetime | None
    last: dt.datetime | None
    products: int
    events: int
    sky: int


class ArchiveOut(BaseModel):
    nights: list[ArchiveNight]  # the newest first
    may_star: bool
    max_favorites: int


class FavoriteIn(_In):
    on: bool


class NoteIn(_In):
    text: str = Field(max_length=2000)


async def _access(
    db: DbSession, user: User, device_id: str, need: Role = "viewer"
) -> tuple[Device, Role]:
    found = await queries.visible_one(db, user.id, device_id, need)
    if found is None:
        raise HTTPException(404, "Not found")
    return found


async def _known(db: DbSession, device: Device, night_id: str) -> None:
    if not await night_archive.known(db, device.id, night_id):
        raise HTTPException(404, "Not found")


@router.get("/archive")
async def all_nights(db: DbSession, user: AppUser, device_id: str) -> ArchiveOut:
    """Every night in numbers; the app filters and sorts itself."""
    device, role = await _access(db, user, device_id)
    en = english()
    return ArchiveOut(
        nights=[
            ArchiveNight(
                night_id=n.night_id,
                clear_hours=None if n.clear_hours is None else round(n.clear_hours, 2),
                estimated=n.estimated,
                best_sqm=n.best_sqm,
                darkest=n.darkest,
                meteors=n.meteors,
                shower=kept_shower(n.shower, en) if n.shower else None,
                aurora=n.aurora,
                storms=n.storms,
                moon=round(n.moon, 2),
                favorite=n.favorite,
                note=n.note,
                keogram=n.keogram,
                frames=n.frames,
                first=n.first,
                last=n.last,
                products=len(n.kinds),
                events=n.events,
                sky=n.sky,
            )
            for n in await night_archive.nights(db, device.id, user.id)
        ],
        may_star=role != "viewer",
        max_favorites=night_archive.MAX_FAVORITES,
    )


@router.put("/nights/{night_id}/favorite", status_code=204)
async def set_favorite(
    request: Request,
    db: DbSession,
    user: AppUser,
    device_id: str,
    night_id: NightId,
    body: FavoriteIn,
) -> None:
    """The star keeps pictures on the hub, so it is for those who run the camera."""
    device, _ = await _access(db, user, device_id, "admin")
    if body.on:
        await _known(db, device, night_id)
    try:
        await night_archive.star(db, device.id, night_id, body.on)
    except night_archive.FavoritesFullError:
        limit = night_archive.MAX_FAVORITES
        raise HTTPException(
            409,
            tr(
                f"Mehr als {limit} Favoriten pro Kamera gehen nicht.",
                f"More than {limit} favourites per camera are not possible.",
            ),
        ) from None
    if body.on:
        fetch: night_archive.StarFetch = request.app.state.star_fetch
        await fetch.next(db, device.id, dt.datetime.now(dt.UTC))


@router.put("/nights/{night_id}/note", status_code=204)
async def set_note(
    db: DbSession, user: AppUser, device_id: str, night_id: NightId, body: NoteIn
) -> None:
    """The user's own note; an empty one deletes it."""
    device, _ = await _access(db, user, device_id)
    await _known(db, device, night_id)
    await night_archive.write_note(db, device.id, night_id, user.id, body.text)
