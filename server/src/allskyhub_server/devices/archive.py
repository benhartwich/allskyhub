"""Queries and file answers for a camera's archive (frames and night products), shared by the
app API and the web UI."""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field

from fastapi import HTTPException
from fastapi.responses import FileResponse, JSONResponse, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from allskyhub_protocol import PRODUCT_NAMES, FrameVariant
from allskyhub_server.devices import sky_chart
from allskyhub_server.devices.connections import ConnectionRegistry
from allskyhub_server.devices.images import ImageStore
from allskyhub_server.models import EventRecord, Frame, Product, SkySample, StatusSample

NIGHT_ID = r"^\d{8}$"
FRAME_NAME = r"^[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}$"  # never "." or ".."
# Every product file name of SPEC §5.2, night and day.
PRODUCT_NAME = "^(" + "|".join(re.escape(name) for name, _ in PRODUCT_NAMES.values()) + ")$"
# Archived files never change once stored.
PRIVATE_CACHE = "private, max-age=86400"


@dataclass
class NightSummary:
    night_id: str
    frames: int = 0
    first: dt.datetime | None = None
    last: dt.datetime | None = None
    products: int = 0
    kinds: list[str] = field(default_factory=list[str])
    # Detections reported for this night (SPEC §6.4).
    events: int = 0
    # Sky measurements (SPEC §6.3 status.sky).
    sky: int = 0


async def nights(db: AsyncSession, device_id: str) -> list[NightSummary]:
    """Nights with archived frames or products, newest first."""
    by_night: dict[str, NightSummary] = {}
    rows = await db.execute(
        select(
            Frame.night_id, func.count(), func.min(Frame.captured_at), func.max(Frame.captured_at)
        )
        .where(Frame.device_id == device_id, Frame.has_thumb.is_(True))
        .group_by(Frame.night_id)
    )
    for night_id, count, first, last in rows:
        by_night[night_id] = NightSummary(night_id, count, first, last)
    products = await db.execute(
        select(Product.night_id, Product.kind).where(Product.device_id == device_id)
    )
    for night_id, kind in products:
        night = by_night.setdefault(night_id, NightSummary(night_id))
        night.products += 1
        night.kinds.append(kind)
    events = await db.execute(
        select(EventRecord.night_id, func.count())
        .where(EventRecord.device_id == device_id)
        .group_by(EventRecord.night_id)
    )
    for night_id, count in events:
        by_night.setdefault(night_id, NightSummary(night_id)).events = count
    sky = await db.execute(
        select(SkySample.night_id, func.count())
        .where(SkySample.device_id == device_id)
        .group_by(SkySample.night_id)
    )
    for night_id, count in sky:
        by_night.setdefault(night_id, NightSummary(night_id)).sky = count
    return sorted(by_night.values(), key=lambda n: n.night_id, reverse=True)


async def night_frames(db: AsyncSession, device_id: str, night_id: str) -> list[Frame]:
    rows = await db.scalars(
        select(Frame)
        .where(Frame.device_id == device_id, Frame.night_id == night_id, Frame.has_thumb.is_(True))
        .order_by(Frame.captured_at)
    )
    return list(rows)


# The night's own products first, then the day's after it (SPEC §5.2).
PRODUCT_ORDER = (
    "keogram", "startrails", "deepstack", "deepstack_linear", "timelapse", "panorama",
    "starogram", "day_keogram", "day_timelapse",
)  # fmt: skip


async def night_products(db: AsyncSession, device_id: str, night_id: str) -> list[Product]:
    rows = await db.scalars(
        select(Product).where(Product.device_id == device_id, Product.night_id == night_id)
    )
    rank = {kind: i for i, kind in enumerate(PRODUCT_ORDER)}
    return sorted(rows, key=lambda p: (rank.get(p.kind, len(rank)), p.kind))


async def frame_file(
    db: AsyncSession,
    store: ImageStore,
    registry: ConnectionRegistry,
    device_id: str,
    night_id: str,
    name: str,
    variant: FrameVariant,
) -> Response:
    """The frame's file. Without the full frame the hub asks the camera, which keeps it
    for ``keep_days`` (SPEC §4.5, §6.5 ``upload_frame``), and answers 202
    ``{"status": "requested"}`` (Benjamin, 2026-11-24: enlarged night frames were the
    640 px preview); 404 when the camera is offline or the frame unknown."""
    path = store.frame_path(device_id, night_id, name, variant)
    if path.is_file():
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": PRIVATE_CACHE})
    if variant is FrameVariant.FULL:
        known = await db.scalar(
            select(Frame.id).where(
                Frame.device_id == device_id, Frame.night_id == night_id, Frame.name == name
            )
        )
        if known is not None and (
            registry.is_pending(device_id, night_id, name, variant, "frame")
            or await registry.request_upload(device_id, night_id, name, variant)
        ):
            return JSONResponse({"status": "requested"}, status_code=202)
    raise HTTPException(404, "Not found")


async def product_file(
    db: AsyncSession,
    store: ImageStore,
    registry: ConnectionRegistry,
    device_id: str,
    night_id: str,
    name: str,
    variant: FrameVariant,
) -> Response:
    """The product file (videos with range requests, so players can seek). Without the full
    file the hub asks the camera and answers 202 ``{"status": "requested"}``; 404 when the
    camera is offline."""
    product = await db.scalar(
        select(Product).where(
            Product.device_id == device_id, Product.night_id == night_id, Product.name == name
        )
    )
    if product is None:
        raise HTTPException(404, "Not found")
    path = store.product_path(device_id, night_id, name, variant)
    if path.is_file():
        media = product.content_type if variant is FrameVariant.FULL else "image/jpeg"
        return FileResponse(path, media_type=media, headers={"Cache-Control": PRIVATE_CACHE})
    if variant is FrameVariant.FULL and (
        registry.is_pending(device_id, night_id, name, variant, "product")
        or await registry.request_product(device_id, night_id, name, variant)
    ):
        return JSONResponse({"status": "requested"}, status_code=202)
    raise HTTPException(404, "Not available")


async def night_sky(db: AsyncSession, device_id: str, night_id: str) -> list[SkySample]:
    rows = await db.scalars(
        select(SkySample)
        .where(SkySample.device_id == device_id, SkySample.night_id == night_id)
        .order_by(SkySample.at)
    )
    return list(rows)


async def recent_charts(
    db: AsyncSession, device_id: str, since: dt.datetime
) -> list[sky_chart.Chart]:
    """Sky and camera charts since ``since`` (camera page: the last 24 hours)."""
    sky = list(
        await db.scalars(
            select(SkySample)
            .where(SkySample.device_id == device_id, SkySample.at >= since)
            .order_by(SkySample.at)
        )
    )
    state = list(
        await db.scalars(
            select(StatusSample)
            .where(StatusSample.device_id == device_id, StatusSample.at >= since)
            .order_by(StatusSample.at)
        )
    )
    return sky_chart.charts(sky) + sky_chart.charts(state, sky_chart.STATUS_SERIES)


async def night_status(
    db: AsyncSession, device_id: str, start: dt.datetime, end: dt.datetime
) -> list[StatusSample]:
    rows = await db.scalars(
        select(StatusSample)
        .where(
            StatusSample.device_id == device_id,
            StatusSample.at >= start,
            StatusSample.at < end,
        )
        .order_by(StatusSample.at)
    )
    return list(rows)
