"""Security notices (Benjamin, 2026-11-30, after AllskyTeam/allsky discussion #5457: an
owner saw a critical PHP warning too late, there was no channel for it).

The admin writes a notice in German and English and picks the affected devices: our
cameras (optionally only agent versions below one and/or a package below a Debian
version, SPEC §6.10), SharedSky stations (optionally only
one software) or all. Their owners and camera admins get it once by push and by e-mail,
whatever they switched on for other notifications, and see it on their home page until
the admin closes it.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable
from typing import Any, cast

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


def _order(c: str) -> int:
    """dpkg's sort weight of one character in a non-digit run."""
    if c == "~":
        return -1
    if c.isalpha():
        return ord(c)
    return ord(c) + 256


def _compare_part(a: str, b: str) -> int:
    """dpkg's comparison of an upstream version or revision: alternating non-digit runs
    (letters before other characters, ``~`` before everything, even the end) and numbers."""
    i = j = 0
    while i < len(a) or j < len(b):
        diff = 0
        while (i < len(a) and not a[i].isdigit()) or (j < len(b) and not b[j].isdigit()):
            ca = _order(a[i]) if i < len(a) and not a[i].isdigit() else 0
            cb = _order(b[j]) if j < len(b) and not b[j].isdigit() else 0
            if ca != cb:
                return ca - cb
            i += i < len(a) and not a[i].isdigit()
            j += j < len(b) and not b[j].isdigit()
        while i < len(a) and a[i] == "0":
            i += 1
        while j < len(b) and b[j] == "0":
            j += 1
        while i < len(a) and a[i].isdigit() and j < len(b) and b[j].isdigit():
            if not diff:
                diff = ord(a[i]) - ord(b[j])
            i += 1
            j += 1
        if i < len(a) and a[i].isdigit():
            return 1
        if j < len(b) and b[j].isdigit():
            return -1
        if diff:
            return diff
    return 0


def _split_debian(version: str) -> tuple[int, str, str]:
    epoch, _, rest = version.rpartition(":") if ":" in version else ("0", "", version)
    upstream, _, revision = rest.rpartition("-") if "-" in rest else (rest, "", "")
    return (int(epoch) if epoch.isdigit() else 0), upstream, revision


def debian_compare(a: str, b: str) -> int:
    """Negative, zero or positive as Debian version ``a`` sorts before, equal to or after
    ``b`` (epoch, upstream version, revision; ``dpkg --compare-versions``)."""
    ea, ua, ra = _split_debian(a.strip())
    eb, ub, rb = _split_debian(b.strip())
    if ea != eb:
        return ea - eb
    return _compare_part(ua, ub) or _compare_part(ra, rb)


def _package_version(device: Device, package: str) -> tuple[bool, str | None]:
    """(reports system, version of the package) from the camera's last status (SPEC §6.3)."""
    system = (device.last_status or {}).get("system")
    if not isinstance(system, dict):
        return False, None
    packages = cast(dict[str, Any], system).get("packages")
    if not isinstance(packages, dict):
        return True, None
    found = cast(dict[str, Any], packages).get(package)
    return True, found if isinstance(found, str) else None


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
    if notice.below_version:
        limit = version_parts(notice.below_version)
        have = version_parts(device.agent_version or "")
        if limit is not None and have is not None and have >= limit:
            return False
    if notice.package and notice.package_below:
        # SPEC §6.10: without `system` (old agent) affected; without the package not.
        reports, version = _package_version(device, notice.package)
        if reports and (version is None or debian_compare(version, notice.package_below) >= 0):
            return False
    return True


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
