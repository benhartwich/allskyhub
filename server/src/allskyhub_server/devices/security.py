"""Security notices (Benjamin, 2026-11-30, after AllskyTeam/allsky discussion #5457: an
owner saw a critical PHP warning too late, there was no channel for it).

The admin writes a notice in German and English and picks the affected devices: our
cameras (optionally only agent versions below one), SharedSky stations (optionally only
one software) or all. Their owners and camera admins get it once by push and by e-mail,
whatever they switched on for other notifications, and see it on their home page until
the admin closes it.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from allskyhub_server.models import CameraMember, Device, SecurityNotice, User

TARGETS = ("all", "cameras", "stations")
_NUMBER = re.compile(r"\d+")


def version_parts(version: str) -> tuple[int, ...] | None:
    """The numbers of a version ("0.12.3" -> (0, 12, 3)); None without any. A pre-release
    or build suffix after "-", "+" or "~" is left out, so "1.2-rc1" gives (1, 2) and
    sorts before 1.2.0."""
    found = tuple(int(n) for n in _NUMBER.findall(re.split(r"[-+~]", version, maxsplit=1)[0]))
    return found or None


def affects(notice: SecurityNotice, device: Device) -> bool:
    """Whether the notice is meant for this device. A camera whose version cannot be read
    counts as affected: a warning too many beats one too few."""
    if device.owner_id is None:
        return False
    if device.kind == "station":
        if notice.target == "cameras":
            return False
        return not notice.software or device.software == notice.software
    if notice.target == "stations":
        return False
    if not notice.below_version:
        return True
    limit = version_parts(notice.below_version)
    have = version_parts(device.agent_version or "")
    if limit is None or have is None:
        return True
    return have < limit


async def affected(db: AsyncSession, notice: SecurityNotice) -> list[Device]:
    devices = (await db.scalars(select(Device).where(Device.owner_id.is_not(None)))).all()
    return [d for d in devices if affects(notice, d)]


async def recipients(db: AsyncSession, devices: Iterable[Device]) -> list[User]:
    """Owners and camera admins of the devices, each once."""
    ids = list({d.id for d in devices})
    if not ids:
        return []
    owners = {d.owner_id for d in devices if d.owner_id is not None}
    admins = set(
        await db.scalars(
            select(CameraMember.user_id).where(
                CameraMember.device_id.in_(ids), CameraMember.role == "admin"
            )
        )
    )
    wanted: set[uuid.UUID] = owners | admins
    users = await db.scalars(
        select(User).where(User.id.in_(wanted), User.is_active.is_(True)).order_by(User.email)
    )
    return list(users)


async def open_for(db: AsyncSession, user_id: uuid.UUID) -> list[SecurityNotice]:
    """The notices still open that concern one of the user's devices (own or as admin)."""
    notices = (
        await db.scalars(
            select(SecurityNotice)
            .where(SecurityNotice.closed_at.is_(None), SecurityNotice.sent_at.is_not(None))
            .order_by(SecurityNotice.created_at.desc())
        )
    ).all()
    if not notices:
        return []
    member = select(CameraMember.device_id).where(
        CameraMember.user_id == user_id, CameraMember.role == "admin"
    )
    devices = (
        await db.scalars(select(Device).where((Device.owner_id == user_id) | Device.id.in_(member)))
    ).all()
    return [n for n in notices if any(affects(n, d) for d in devices)]
