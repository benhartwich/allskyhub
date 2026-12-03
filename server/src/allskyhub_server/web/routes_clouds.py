"""Admin: the cloud base trial (roadmap N10, devices/cloud_pairs.py): which camera pairs
measure now, how often they find the clouds and how well their heights agree."""

from __future__ import annotations

import datetime as dt
import statistics
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response
from sqlalchemy import select

from allskyhub_server.devices import cloud_pairs
from allskyhub_server.devices.connections import ConnectionRegistry
from allskyhub_server.models import CloudHeight, Device
from allskyhub_server.web.deps import CurrentSession, DbSession, SettingsDep
from allskyhub_server.web.render import render
from allskyhub_server.web.routes_admin import admin_only

router = APIRouter()

DAYS = 14
SHOWN = 80
# Compass sectors of 45°, from north clockwise (German, English).
SECTORS = (("N", "N"), ("NO", "NE"), ("O", "E"), ("SO", "SE"), ("S", "S"), ("SW", "SW"),
           ("W", "W"), ("NW", "NW"))  # fmt: skip


@dataclass
class PairStats:
    a: str
    b: str
    baseline_km: float
    tries: int = 0
    found: int = 0
    heights: list[float] = field(default_factory=lambda: list[float]())

    @property
    def share(self) -> int:
        return round(100 * self.found / self.tries) if self.tries else 0

    @property
    def median_km(self) -> float | None:
        return statistics.median(self.heights) if self.heights else None


@dataclass(frozen=True)
class Sector:
    index: int  # into SECTORS
    height_km: float
    patches: int


def sectors(patches: list[dict[str, Any]], key: str) -> list[Sector]:
    """The patches' heights by the compass direction seen from camera ``key`` ("a"/"b")."""
    groups: dict[int, list[float]] = {}
    for p in patches:
        az, h = p.get(f"{key}_az"), p.get("height_km")
        if isinstance(az, int | float) and isinstance(h, int | float):
            groups.setdefault(round(az / 45) % 8, []).append(float(h))
    return [Sector(i, round(statistics.median(hs), 2), len(hs)) for i, hs in sorted(groups.items())]


@router.get("/admin/wolken")
async def clouds_page(
    request: Request, db: DbSession, session: CurrentSession, settings: SettingsDep
) -> Response:
    admin_only(session, settings)
    registry: ConnectionRegistry = request.app.state.connections
    now = dt.datetime.now(dt.UTC)
    rows = list(
        await db.scalars(
            select(CloudHeight)
            .where(CloudHeight.at >= now - dt.timedelta(days=DAYS))
            .order_by(CloudHeight.at.desc())
        )
    )
    current = await cloud_pairs.pairs(db, registry.online_ids())
    ids = {r.device_a for r in rows} | {r.device_b for r in rows}
    ids |= {p.a.id for p in current} | {p.b.id for p in current}
    names = {
        d.id: d.name or d.id for d in await db.scalars(select(Device).where(Device.id.in_(ids)))
    }
    by_pair: dict[tuple[str, str], PairStats] = {}
    for r in rows:
        a, b = sorted((r.device_a, r.device_b))
        stats = by_pair.setdefault((a, b), PairStats(a, b, r.baseline_km))
        stats.tries += 1
        if r.status == "ok" and r.height_km is not None:
            stats.found += 1
            stats.heights.append(r.height_km)
    shown = [
        (
            r,
            sectors(r.result.get("patches") or [], "a"),
            sectors(r.result.get("patches") or [], "b"),
        )
        for r in rows[:SHOWN]
    ]
    return render(
        request,
        "admin_clouds.html",
        {
            "current": current,
            "names": names,
            "pairs": sorted(by_pair.values(), key=lambda s: -s.tries),
            "rows": shown,
            "days": DAYS,
            "every_min": int(cloud_pairs.EVERY.total_seconds() // 60),
            "sector_names": SECTORS,
        },
        session=session,
    )
