"""Home-screen widgets (roadmap N6): a read-only key per camera and what a widget shows.

The app asks for a key (``POST /api/v1/cameras/{id}/widget``) and hands it to the widget,
which keeps it outside the app's secure storage. With it the widget reads the latest
picture and a few lines, nothing else, and only while its user may still see the camera.
A new key for the same camera replaces the old one; removing the widget deletes it.

Roadmap R3: Home Assistant (benhartwich/allskyhub-homeassistant) reads the same API with a key of
its own (``purpose=home_assistant``), so placing a widget never ends the integration's key
and the other way round. It also reads the sky values and last night's keogram and star
trails; all of them are optional fields, older widgets ignore them.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel
from sqlalchemy import delete, select

from allskyhub_protocol import FrameVariant
from allskyhub_server.api.app import AppUser
from allskyhub_server.auth.tokens import hash_token, new_token
from allskyhub_server.devices import queries, tonight
from allskyhub_server.devices.connections import ConnectionRegistry
from allskyhub_server.devices.images import ImageStore
from allskyhub_server.i18n import tr
from allskyhub_server.models import Device, Product, User, WidgetToken
from allskyhub_server.web.deps import DbSession

router = APIRouter(prefix="/api/v1")

# Roadmap R3: one key per camera for each of these, so one never replaces the other.
# The iPhone's widget has its own (N6), so it and an Android phone's work side by side.
Purpose = Literal["widget", "widget_ios", "home_assistant"]


class WidgetKey(BaseModel):
    token: str


class WidgetState(BaseModel):
    name: str
    # Roadmap R3: Home Assistant tells cameras apart by it.
    camera_id: str | None = None
    online: bool
    image_at: dt.datetime | None
    # "Heute Nacht" in one sentence, or None without a place or forecast.
    tonight: str | None
    # Cloud cover now (0..1) from the camera's own measurement, None by day.
    cloud_cover: float | None
    # Roadmap R3 (Home Assistant), all from the last status (SPEC §6.3), None when missing:
    # sky brightness in mag/arcsec², stars found, transparency in magnitudes dimmed.
    sqm_mag: float | None = None
    stars: int | None = None
    transparency: float | None = None
    # SPEC §7.13: rain on the dome; None while the rain sensor is off or broken.
    rain: bool | None = None
    # SPEC §6.3 ``observatory.safe``: the camera's own verdict (§7.5), only when N.I.N.A.
    # or an Alpaca telescope is configured; None otherwise.
    safe: bool | None = None
    mode: str | None = None


async def _visible(db: DbSession, user: User, device_id: str) -> Device:
    found = await queries.visible_one(db, user.id, device_id)
    if found is None:
        raise HTTPException(404)
    return found[0]


@router.post("/cameras/{device_id}/widget")
async def widget_key(
    db: DbSession, user: AppUser, device_id: str, purpose: Purpose = "widget"
) -> WidgetKey:
    device = await _visible(db, user, device_id)
    await db.execute(
        delete(WidgetToken).where(
            WidgetToken.user_id == user.id,
            WidgetToken.device_id == device.id,
            WidgetToken.purpose == purpose,
        )
    )
    token = new_token()
    db.add(
        WidgetToken(
            token_hash=hash_token(token), user_id=user.id, device_id=device.id, purpose=purpose
        )
    )
    await db.commit()
    return WidgetKey(token=token)


@router.delete("/cameras/{device_id}/widget", status_code=204)
async def widget_key_delete(
    db: DbSession, user: AppUser, device_id: str, purpose: Purpose = "widget"
) -> Response:
    await db.execute(
        delete(WidgetToken).where(
            WidgetToken.user_id == user.id,
            WidgetToken.device_id == device_id,
            WidgetToken.purpose == purpose,
        )
    )
    await db.commit()
    return Response(status_code=204)


async def _widget_device(request: Request, db: DbSession) -> Device:
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        raise HTTPException(401, "Missing widget key", {"WWW-Authenticate": "Bearer"})
    row = (
        await db.execute(
            select(WidgetToken, User)
            .join(User, User.id == WidgetToken.user_id)
            .where(WidgetToken.token_hash == hash_token(value.strip()))
        )
    ).one_or_none()
    if row is None or not row[1].is_active:
        raise HTTPException(401, "Invalid widget key", {"WWW-Authenticate": "Bearer"})
    key, user = row
    # Sharing may have ended, or the camera been removed since.
    found = await queries.visible_one(db, user.id, key.device_id)
    if found is None:
        raise HTTPException(401, "Invalid widget key", {"WWW-Authenticate": "Bearer"})
    return found[0]


@router.get("/widget")
async def widget_state(request: Request, db: DbSession) -> WidgetState:
    device = await _widget_device(request, db)
    registry: ConnectionRegistry = request.app.state.connections
    now = dt.datetime.now(dt.UTC)
    night = await tonight.for_device(request.app.state.forecast, device.last_status, now)
    online = registry.is_online(device.id)
    # The last status stays stored after a disconnect: an offline camera reports no sky,
    # rain or safety values, so Home Assistant never acts on stale ones (the widget's
    # cloud cover included).
    status: dict[str, Any] = (device.last_status or {}) if online else {}
    sky: dict[str, Any] = status.get("sky") or {}
    cover = sky.get("cloud_cover")
    rain: dict[str, Any] = status.get("rain") or {}
    observatory: dict[str, Any] = status.get("observatory") or {}
    mode = status.get("mode")
    return WidgetState(
        name=device.name or tr("Allsky-Kamera", "Allsky camera"),
        camera_id=device.id,
        online=online,
        image_at=device.latest_image_at,
        tonight=night.summary if night is not None else None,
        cloud_cover=float(cover) if isinstance(cover, int | float) else None,
        sqm_mag=_number(sky.get("sqm_mag")),
        stars=sky.get("stars") if _is_int(sky.get("stars")) else None,
        transparency=_number(sky.get("transparency")),
        rain=bool(rain.get("wet")) if rain and rain.get("error") is None else None,
        safe=observatory.get("safe") if isinstance(observatory.get("safe"), bool) else None,
        mode=mode if mode in ("day", "night") else None,
    )


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _latest(store: ImageStore, device_id: str) -> Path | None:
    for variant in (FrameVariant.THUMB, FrameVariant.FULL):
        path = store.path(device_id, variant)
        if path.is_file():
            return path
    return None


@router.get("/widget/image.jpg")
async def widget_image(request: Request, db: DbSession) -> Response:
    device = await _widget_device(request, db)
    path = _latest(request.app.state.images, device.id)
    if path is None:
        raise HTTPException(404)
    return FileResponse(
        path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=60"}
    )


@router.get("/widget/product/{kind}.jpg")
async def widget_product(
    request: Request, db: DbSession, kind: Literal["keogram", "startrails"]
) -> Response:
    """Roadmap R3: the newest night's keogram or star trails (SPEC §5.2). The full picture
    once the hub holds it, else its thumbnail while the hub asks the camera for the full
    one; 404 while there is neither."""
    device = await _widget_device(request, db)
    product = await db.scalar(
        select(Product)
        .where(Product.device_id == device.id, Product.kind == kind)
        .order_by(Product.night_id.desc())
        .limit(1)
    )
    if product is None:
        raise HTTPException(404)
    store: ImageStore = request.app.state.images
    full = store.product_path(device.id, product.night_id, product.name, FrameVariant.FULL)
    if full.is_file():
        return FileResponse(
            full,
            media_type=product.content_type,
            headers={"Cache-Control": "private, max-age=600"},
        )
    registry: ConnectionRegistry = request.app.state.connections
    if not registry.is_pending(
        device.id, product.night_id, product.name, FrameVariant.FULL, "product"
    ):
        await registry.request_product(device.id, product.night_id, product.name, FrameVariant.FULL)
    thumb = store.product_path(device.id, product.night_id, product.name, FrameVariant.THUMB)
    if thumb.is_file():
        return FileResponse(
            thumb, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=60"}
        )
    raise HTTPException(404)
