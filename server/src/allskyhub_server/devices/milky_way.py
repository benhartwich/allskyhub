"""A camera's Milky Way pictures (the deep stacks, SPEC §5.2), newest first: the card on the
camera page, the page with all of them, and the same in the app."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from allskyhub_protocol import ProductKind
from allskyhub_server.devices import stack_sights
from allskyhub_server.devices.retention import Since
from allskyhub_server.models import Device, LinearNight, Product

MOST = 100
NAMED = 4  # finds the card names; the rest is counted
_NUMBERED = re.compile(r"^(?:M|NGC|IC) ?\d+(?: (?P<name>.+))?$")


@dataclass(frozen=True)
class Picture:
    night_id: str
    product: Product
    frames: int | None  # None: stacked on the camera
    finds: list[str]  # the clear ones, those with a name of their own first
    more: int  # finds beyond these, the faint ones included


def _short(name: str) -> tuple[str, bool]:
    """ "M31 Andromeda Galaxy" → "Andromeda Galaxy"; False for a number alone."""
    found = _NUMBERED.match(name)
    if found is None:
        return name, True
    own = found["name"]
    return (own, True) if own else (name, False)


async def pictures(
    db: AsyncSession, device_id: str, *, english: bool, limit: int = MOST
) -> list[Picture]:
    rows = await db.execute(
        select(Product, LinearNight.frames, LinearNight.sights)
        .outerjoin(
            LinearNight,
            and_(
                LinearNight.device_id == Product.device_id,
                LinearNight.night_id == Product.night_id,
                LinearNight.state == "built",
            ),
        )
        .where(
            Product.device_id == device_id,
            Product.kind == ProductKind.DEEPSTACK.value,
            or_(Product.has_full.is_(True), Product.has_thumb.is_(True)),
        )
        .order_by(Product.night_id.desc())
        .limit(limit)
    )
    return [_picture(product, frames, sights, english) for product, frames, sights in rows]


def _picture(
    product: Product, frames: int | None, sights: dict[str, Any] | None, english: bool
) -> Picture:
    finds = stack_sights.finds(sights, english=english) if sights else []
    clear = sorted((_short(f.name) for f in finds if f.clear), key=lambda s: not s[1])
    named = [name for name, _ in clear[:NAMED]]
    return Picture(product.night_id, product, frames, named, len(finds) - len(named))


@dataclass(frozen=True)
class PublicPicture:
    picture: Picture
    sights: stack_sights.Drawing


async def public_picture(
    db: AsyncSession, device: Device, since: Since, *, english: bool
) -> PublicPicture | None:
    """The one picture the public page shows, when the owner switched it on (Benjamin,
    2026-12-30): the newest from linear frames whose stars the hub found again (SPEC §5.2).
    Those stacked from JPEGs, and the hub's first ones, are not good enough to show."""
    if not device.public_milky_way:
        return None
    row = (
        await db.execute(
            select(Product, LinearNight)
            .join(
                LinearNight,
                and_(
                    LinearNight.device_id == Product.device_id,
                    LinearNight.night_id == Product.night_id,
                ),
            )
            .where(
                Product.device_id == device.id,
                Product.kind == ProductKind.DEEPSTACK.value,
                or_(Product.has_full.is_(True), Product.has_thumb.is_(True)),
                Product.created_at >= since.pictures,
                LinearNight.state == "built",
                func.jsonb_typeof(LinearNight.sights) == "object",
            )
            .order_by(Product.night_id.desc())
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    product, stacked = row
    sights = stacked.sights or {}  # an object, by the query
    return PublicPicture(
        _picture(product, stacked.frames, sights, english),
        stack_sights.drawing(sights, english=english),
    )
