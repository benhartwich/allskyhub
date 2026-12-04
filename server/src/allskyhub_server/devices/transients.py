"""New points of light confirmed by the network (roadmap H7).

A camera reports a `transient` (SPEC §6.4 Transients, roadmap L27): a point of light
fixed among the stars that its catalogue does not know. One camera alone can be fooled
(a reflection that follows the sky, a known star a rough orientation put aside); the
same place, within 0.5°, seen by a second camera the same night is not. The cameras'
data may meet as for meteors (``meteor_pairs.may_pair``). Once two cameras saw it, the
owners of all of them hear of it once (``Notifier.transient``): e-mail where they want
it, push once that is on. It is not checked against known novae and comets yet (TNS,
MPC), so it is called a new point of light, not a nova.
"""

from __future__ import annotations

import hashlib
import logging
import math
import uuid
from collections.abc import Awaitable, Callable

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_server.devices import meteor_pairs
from allskyhub_server.models import Device, EventRecord, NetworkTransient

log = logging.getLogger(__name__)

SAME_DEG = 0.5


def separation(ra1: float, dec1: float, ra2: float, dec2: float) -> float:
    r = math.radians
    c = math.sin(r(dec1)) * math.sin(r(dec2)) + math.cos(r(dec1)) * math.cos(r(dec2)) * math.cos(
        r(ra1 - ra2)
    )
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


def _position(event: EventRecord) -> tuple[float, float] | None:
    data = event.data or {}
    ra, dec = data.get("ra_deg"), data.get("dec_deg")
    if isinstance(ra, int | float) and isinstance(dec, int | float):
        return float(ra), float(dec)
    return None


def night_lock(night_id: str) -> int:
    """A stable 64-bit key for the night's advisory lock."""
    digest = hashlib.sha256(f"transient:{night_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def cameras(row: NetworkTransient) -> list[str]:
    return sorted({s[0] for s in row.sightings})


async def _sighted(db: AsyncSession, device: Device, event: EventRecord) -> NetworkTransient | None:
    """The night's network transient this sighting belongs to, created if new; None when
    its cameras may not meet."""
    pos = _position(event)
    if pos is None:
        return None
    # One night at a time (allsky's review of #572): FOR UPDATE locks only rows that
    # exist, so two first sightings at once would each make their own, never merged.
    await db.execute(select(func.pg_advisory_xact_lock(night_lock(event.night_id))))
    rows = list(
        await db.scalars(
            select(NetworkTransient)
            .where(NetworkTransient.night_id == event.night_id)
            .with_for_update()
        )
    )
    near = [r for r in rows if separation(*pos, r.ra_deg, r.dec_deg) <= SAME_DEG]
    for row in near:
        if [device.id, event.event_id] in row.sightings:
            return row
    for row in near:
        others = [await db.get(Device, d) for d in cameras(row) if d != device.id]
        if others and all(o is not None and meteor_pairs.may_pair(device, o) for o in others):
            row.sightings = [*row.sightings, [device.id, event.event_id]]
            return row
    mag = (event.data or {}).get("mag")
    row = NetworkTransient(
        night_id=event.night_id,
        ra_deg=pos[0],
        dec_deg=pos[1],
        mag=float(mag) if isinstance(mag, int | float) else None,
        sightings=[[device.id, event.event_id]],
    )
    db.add(row)
    return row


async def confirm(
    maker: async_sessionmaker[AsyncSession],
    device_id: str,
    event_id: str,
    notify: Callable[[uuid.UUID], Awaitable[None]] | None = None,
) -> uuid.UUID | None:
    """A transient arrived (new or updated): add it to the night's sightings; when a
    second camera has it, the owners hear of it once. Returns the network transient."""
    async with maker() as db:
        device = await db.get(Device, device_id)
        event = await db.scalar(
            select(EventRecord).where(
                EventRecord.device_id == device_id,
                EventRecord.event_id == event_id,
                EventRecord.kind == "transient",
            )
        )
        if device is None or event is None or device.owner_id is None:
            return None
        row = await _sighted(db, device, event)
        if row is None:
            return None
        fresh = len(cameras(row)) >= 2 and row.notified_at is None
        if fresh:
            row.notified_at = event.end
        await db.commit()
        found = row.id
    if fresh:
        log.info("transient confirmed by the network", extra={"device_id": device_id})
        if notify is not None:
            await notify(found)
    return found


async def seen_by(db: AsyncSession, event: EventRecord) -> int:
    """How many cameras saw this event's point of light (1: only its own)."""
    rows = await db.scalars(
        select(NetworkTransient).where(NetworkTransient.night_id == event.night_id)
    )
    for row in rows:
        if [event.device_id, event.event_id] in row.sightings:
            return len(cameras(row))
    return 1
