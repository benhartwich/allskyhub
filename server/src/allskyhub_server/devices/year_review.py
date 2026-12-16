"""The year in review ("Mein Allsky-Jahr", Benjamin 2026-12-02): a camera's year as story
cards, each one a 1080x1920 picture to share.

Everything comes from what outlives the samples and events: ``NightStat`` (statistics,
roadmap C7) and ``MeteorPair``; pictures only while the archive still holds them. A card
without data is left out. The year shows from 15 December (``REVEAL``) and grows until the
year is over; the push and mail go out once on that day (push/notify.py).
"""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field

from sqlalchemy import Float, and_, cast, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from allskyhub_server.devices import brightness, events, stats
from allskyhub_server.devices.camera_map import sqm_classes
from allskyhub_server.devices.night_summary import CLEAR_BELOW
from allskyhub_server.i18n import english
from allskyhub_server.models import (
    Device,
    EventRecord,
    Frame,
    MeteorPair,
    NightStat,
    Product,
    SkySample,
)

REVEAL = (12, 15)  # month, day (Europe/Berlin): from then the year can be looked back on
LINK_UNTIL = (1, 31)  # the next year's day until which pages point to the review
MIN_NIGHTS = 3  # a camera with fewer nights in the year has no review
SPORADIC = "sporadisch"

# The cards' canvas and the sky disc on the title and sky cards.
WIDTH, HEIGHT = 1080, 1920
DISC_X, DISC_Y, DISC_R = 540.0, 760.0, 400.0


def shown_year(today: dt.date) -> int:
    """The newest year that can be looked back on (the current one from ``REVEAL``)."""
    return today.year if (today.month, today.day) >= REVEAL else today.year - 1


def visible(year: int, today: dt.date) -> bool:
    return year <= shown_year(today)


def linked_year(today: dt.date) -> int | None:
    """The year pages point to (from 15 December to 31 January), else None."""
    if (today.month, today.day) >= REVEAL:
        return today.year
    if (today.month, today.day) <= LINK_UNTIL:
        return today.year - 1
    return None


@dataclass(frozen=True)
class Bar:
    label: str
    hours: float  # measured and estimated
    height: float  # px on the card
    measured: float = 0.0  # px of it from measurements; the rest is estimated (SPEC §6.7)


@dataclass(frozen=True)
class Picture:
    url: str
    night_id: str


@dataclass
class Review:
    year: int
    name: str
    nights: int
    clear_nights: int  # measured and estimated
    clear_hours: float  # measured and estimated
    bars: list[Bar]
    clearest: str | None  # month label
    best_sqm: float | None
    best_night: str | None  # night id of best_sqm
    sky_class: str | None
    heat: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    meteors: int = 0
    shower: tuple[str, int] | None = None  # the shower with the most meteors
    meteor: Picture | None = None  # the brightest meteor still in the archive
    shared: int = 0  # meteors also seen by other cameras (MeteorPair)
    aurora_nights: int = 0
    storm_nights: int = 0
    cover: Picture | None = None
    # SPEC §6.7 "Estimated nights": what of the sums above is estimated; the card says so.
    estimated_clear_nights: int = 0
    estimated_hours: float = 0.0
    cameras: int = 0  # cameras in the network with nights this year
    meteor_share: float | None = None  # this camera's part of the network's meteors, 0..1

    @property
    def has_sky(self) -> bool:
        return self.best_sqm is not None

    @property
    def has_meteors(self) -> bool:
        return self.meteors > 0

    @property
    def has_weather(self) -> bool:
        return self.aurora_nights > 0 or self.storm_nights > 0

    @property
    def cards(self) -> list[str]:
        """The cards in order, by name (the template draws each)."""
        out = ["title", "nights"]
        out += ["sky"] if self.has_sky else []
        out += ["meteors"] if self.has_meteors else []
        out += ["weather"] if self.has_weather else []
        return [*out, "network"]


def night_date(night_id: str) -> dt.date:
    return dt.date(int(night_id[:4]), int(night_id[4:6]), int(night_id[6:]))


def disc_point(alt: float, az: float) -> tuple[float, float]:
    """(alt, az) on the cards' sky disc: zenith in the middle, north up, east left."""
    r = DISC_R * (90.0 - alt) / (90.0 - brightness.BANDS[0][0])
    a = math.radians(az)
    return DISC_X - r * math.sin(a), DISC_Y - r * math.cos(a)


def sky_class(sqm: float) -> str:
    """The hub's sky class (camera map, roughly Bortle) without its numbers."""
    for low, _, label in sqm_classes():
        if sqm >= low:
            return label.split(" (")[0]
    return ""  # pragma: no cover - the last class starts at 0


async def build(
    db: AsyncSession, device: Device, year: int, *, cover_url: str, meteor_url: str
) -> Review | None:
    """The review of ``device`` in ``year``; None with fewer than ``MIN_NIGHTS`` nights.

    ``cover_url`` and ``meteor_url`` are format strings for the pictures (``night_id``,
    ``name`` or ``event_id``): the owner's and the public page link them differently; an
    empty string leaves the picture out."""
    s = await stats.year(db, device.id, year)
    total = s.total
    if total.nights < MIN_NIGHTS:
        return None
    nights = total.nights + await _picture_nights(db, device.id, year)
    rows = list(
        await db.scalars(
            select(NightStat).where(
                NightStat.device_id == device.id,
                NightStat.night_id >= f"{year}0101",
                NightStat.night_id <= f"{year}1231",
            )
        )
    )

    # Measured and estimated hours share a bar; the estimated part is drawn differently.
    def hours(m: stats.Period) -> float:
        return m.clear_hours + m.estimated_hours

    tallest = max((hours(m) for m in s.months), default=0.0)
    scale = 520.0 / tallest if tallest else 0.0
    bars = [Bar(m.label, hours(m), scale * hours(m), scale * m.clear_hours) for m in s.months]
    clearest = max(s.months, key=hours).label if tallest else None
    best = max(
        (n for n in rows if n.best_sqm is not None),
        key=lambda n: n.best_sqm or 0.0,
        default=None,
    )
    combined = brightness.combine(total.maps)
    showers = [(k, v) for k, v in s.showers.items() if k != SPORADIC and v > 0]
    review = Review(
        year=year,
        name=device.name or "Allsky",
        nights=nights,
        clear_nights=total.clear_nights + total.estimated_clear_nights,
        clear_hours=total.clear_hours + total.estimated_hours,
        estimated_clear_nights=total.estimated_clear_nights,
        estimated_hours=total.estimated_hours,
        bars=bars,
        clearest=clearest,
        best_sqm=best.best_sqm if best else None,
        best_night=best.night_id if best else None,
        sky_class=sky_class(best.best_sqm) if best and best.best_sqm else None,
        heat=brightness.heat(combined[0], disc_point) if combined else [],
        meteors=total.meteors,
        shower=showers[0] if showers else None,
        aurora_nights=sum(1 for n in rows if n.aurora),
        storm_nights=sum(1 for n in rows if n.storms),
    )
    review.shared = await _shared(db, device.id, year)
    if meteor_url:
        review.meteor = await _meteor(db, device.id, year, meteor_url)
    if cover_url:
        review.cover = await _cover(db, device.id, year, review.best_night, cover_url)
    review.cameras, network_meteors = await _network(db, year)
    if network_meteors and review.meteors:
        review.meteor_share = review.meteors / network_meteors
    return review


async def _picture_nights(db: AsyncSession, device_id: str, year: int) -> int:
    """Nights of the year the hub has only pictures of: products, but no measurement or
    event (nights imported from a program whose values do not come over, SPEC §6.7). They
    were recorded too, so they count as nights; all other numbers have nothing from them.
    Counted from the products the archive still keeps (the owner's plan, like the pictures
    on the cards): once those expire, such a night is no longer known to the hub."""
    counted = select(NightStat.night_id).where(NightStat.device_id == device_id)
    return (
        await db.scalar(
            select(func.count(func.distinct(Product.night_id))).where(
                Product.device_id == device_id,
                Product.night_id >= f"{year}0101",
                Product.night_id <= f"{year}1231",
                Product.night_id.not_in(counted),
            )
        )
        or 0
    )


async def _shared(db: AsyncSession, device_id: str, year: int) -> int:
    start = dt.datetime(year, 1, 1, tzinfo=dt.UTC)
    end = dt.datetime(year + 1, 1, 1, 12, tzinfo=dt.UTC)  # the last night ends next year
    count = await db.scalar(
        select(func.count())
        .select_from(MeteorPair)
        .where(
            MeteorPair.at >= start,
            MeteorPair.at < end,
            or_(
                MeteorPair.device_a == device_id,
                MeteorPair.device_b == device_id,
                MeteorPair.cameras.contains([device_id]),
            ),
        )
    )
    return int(count or 0)


async def _meteor(db: AsyncSession, device_id: str, year: int, url: str) -> Picture | None:
    """The meteor to show: the brightest (SPEC §6.4 ``peak``) whose picture the hub still
    has, never one marked as false (SPEC §6.4 labels). A bright streak in one frame may be a
    satellite the trail checks let through (Benjamin, 2026-12-16), so the sure ones go
    first: one the owner confirmed, then one another camera saw too (``MeteorPair``), then
    one whose path leads back to a shower's radiant (SPEC §6.4 ``shower_match``)."""
    peak = cast(EventRecord.data["peak"].astext, Float)
    paired = exists().where(
        or_(
            and_(MeteorPair.device_a == device_id, MeteorPair.event_a == EventRecord.event_id),
            and_(MeteorPair.device_b == device_id, MeteorPair.event_b == EventRecord.event_id),
        )
    )
    radiant = and_(
        EventRecord.data["shower_match"].astext == "radiant",
        EventRecord.data["shower"].astext.is_not(None),
    )
    event = await db.scalar(
        select(EventRecord)
        .where(
            EventRecord.device_id == device_id,
            EventRecord.kind == "meteor",
            EventRecord.night_id >= f"{year}0101",
            EventRecord.night_id <= f"{year}1231",
            EventRecord.has_thumb.is_(True),  # as the public page wants it
            events.counted(),
        )
        .order_by(
            (func.coalesce(EventRecord.label, "") == "confirmed").desc(),
            paired.desc(),
            func.coalesce(radiant, False).desc(),
            peak.desc().nulls_last(),
            EventRecord.confidence.desc(),
        )
        .limit(1)
    )
    if event is None:
        return None
    full = "full" if event.has_full else "thumb"
    return Picture(
        url.format(night_id=event.night_id, event_id=event.event_id, variant=full),
        event.night_id,
    )


async def _cover(
    db: AsyncSession, device_id: str, year: int, best_night: str | None, url: str
) -> Picture | None:
    """A dark frame under a clear sky, of the darkest night if it has one: the frame's own
    sky measurement decides (``SkySample.at`` is the frame's ``captured_at``, SPEC §6.3), a
    clear one with the most stars first. Without any measured clear frame, a dark frame of
    the darkest night, else the year's newest (Benjamin, 2026-12-15: the cover was cloudy)."""
    cloud = func.coalesce(SkySample.cloud_cover, 1.0)
    frame = await db.scalar(
        select(Frame)
        .outerjoin(
            SkySample,
            and_(SkySample.device_id == Frame.device_id, SkySample.at == Frame.captured_at),
        )
        .where(
            Frame.device_id == device_id,
            Frame.night_id >= f"{year}0101",
            Frame.night_id <= f"{year}1231",
            Frame.has_thumb.is_(True),
            Frame.sun_elevation < -18.0,
        )
        .order_by(
            (cloud < CLEAR_BELOW).desc(),
            (Frame.night_id == (best_night or "")).desc(),
            func.coalesce(SkySample.stars, 0).desc(),
            Frame.has_full.desc(),
            Frame.captured_at.desc(),
        )
        .limit(1)
    )
    if frame is None:
        return None
    variant = "full" if frame.has_full else "thumb"
    return Picture(
        url.format(night_id=frame.night_id, name=frame.name, variant=variant), frame.night_id
    )


async def _network(db: AsyncSession, year: int) -> tuple[int, int]:
    """Cameras with nights this year, and their meteors."""
    row = (
        await db.execute(
            select(func.count(func.distinct(NightStat.device_id)), func.sum(NightStat.meteors))
            .join(Device, Device.id == NightStat.device_id)
            .where(
                Device.kind == "camera",
                NightStat.night_id >= f"{year}0101",
                NightStat.night_id <= f"{year}1231",
            )
        )
    ).one()
    return int(row[0] or 0), int(row[1] or 0)


def number(value: float, digits: int = 0) -> str:
    """A number in the page's language (thousands apart, comma or point)."""
    text = f"{value:,.{digits}f}"
    if english():
        return text
    return text.replace(",", " ").replace(".", ",").replace(" ", ".")


def day_label(night_id: str) -> str:
    """'12. Okt' or 'Oct 12' for a night (its evening, SPEC §4.5)."""
    day = night_date(night_id)
    if english():
        return f"{stats.MONTHS_EN[day.month - 1]} {day.day}"
    return f"{day.day}. {stats.MONTHS[day.month - 1]}"


def percent(share: float) -> str:
    """A share as '12 %', or '0,4 %' below one percent."""
    return f"{number(share * 100, 1 if share < 0.01 else 0)} %"


# Fixed stars of the cards' background (x, y, r): the same on every card and render.
STARS = (
    (96, 260, 2.0),
    (210, 420, 1.4),
    (330, 300, 1.8),
    (470, 210, 1.2),
    (612, 330, 2.2),
    (760, 250, 1.5),
    (905, 380, 1.9),
    (1000, 240, 1.3),
    (150, 1180, 1.6),
    (980, 1100, 2.0),
    (60, 1500, 1.4),
    (1020, 1560, 1.7),
    (300, 1700, 1.3),
    (820, 1690, 1.8),
    (520, 1250, 1.2),
    (130, 820, 1.5),
    (960, 760, 1.4),
    (420, 1460, 1.6),
    (700, 1450, 1.3),
    (250, 980, 1.1),
)
