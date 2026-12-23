"""The night archive (roadmap N13; Benjamin, 2026-12-23): every night a camera has seen in
numbers, to be searched, starred and noted on.

A night's numbers (``NightStat``) stay for good; its pictures expire (maintenance.py). A
starred night keeps its keogram, star trails, timelapse and best frame until the star is
taken away: at most ``MAX_FAVORITES`` per camera. Stars belong to the camera, notes to the
user who wrote them. A night the owner deletes on the camera (SPEC §6.3 ``night_deleted``)
goes here too, star or not.
"""

from __future__ import annotations

import asyncio
import csv
import datetime as dt
import io
import json
import logging
import uuid
import zipfile
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from sqlalchemy import ColumnElement, and_, delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import InstrumentedAttribute

from allskyhub_protocol import EventVariant, FrameVariant
from allskyhub_server.devices import archive, events, night_summary
from allskyhub_server.devices.connections import ConnectionRegistry
from allskyhub_server.devices.images import ImageStore
from allskyhub_server.i18n import tr
from allskyhub_server.models import (
    Device,
    EstimatedNight,
    EventRecord,
    Frame,
    NightFavorite,
    NightNote,
    NightStat,
    Product,
    SkySample,
)
from allskyhub_sky.astro import moon_illumination

log = logging.getLogger(__name__)

KEPT_KINDS = ("keogram", "startrails", "timelapse")
MAX_FAVORITES = 50
NOTE_LENGTH = 500
# A star is often set while the camera is offline: what is missing is asked for this long.
FETCH_FOR = dt.timedelta(days=14)
FETCH_EVERY_S = 900.0
FETCH_PAUSE = dt.timedelta(minutes=10)
# A star keeps a night for its people; on the public page it ends with the usual time.
PUBLIC_FOR = dt.timedelta(days=30)
MOON_DARK = 0.3  # lit share, as for "good" hours (devices/tonight.py)
CLEAR_NIGHT_H = 2.0
MANY_METEORS = 10
DARKEST_SHARE = 0.1
DARKEST_MIN_NIGHTS = 10  # fewer measured nights: no "especially dark" yet


class FavoritesFullError(Exception):
    pass


@dataclass
class Night:
    night_id: str
    clear_hours: float | None = None
    # Judged by the camera from its timelapse, not measured (``EstimatedNight``).
    estimated: bool = False
    best_sqm: float | None = None
    meteors: int = 0
    shower: str | None = None  # the one most of them came from
    aurora: int = 0
    storms: int = 0
    frames: int = 0
    kinds: list[str] = field(default_factory=list[str])
    keogram: bool = False  # the hub has its picture
    favorite: bool = False
    note: str = ""
    darkest: bool = False

    @property
    def day(self) -> dt.date:
        return dt.date(int(self.night_id[:4]), int(self.night_id[4:6]), int(self.night_id[6:8]))

    @property
    def moon(self) -> float:
        """Its lit share around midnight."""
        midnight = dt.datetime.combine(self.day + dt.timedelta(days=1), dt.time(), dt.UTC)
        return moon_illumination(midnight)

    @property
    def level(self) -> str:
        """The calendar's shade."""
        if self.clear_hours is None:
            return "unknown"
        if self.clear_hours >= 6:
            return "long"
        if self.clear_hours >= CLEAR_NIGHT_H:
            return "clear"
        return "short" if self.clear_hours >= 0.5 else "cloudy"

    @property
    def pictures(self) -> bool:
        return bool(self.frames or self.kinds)


FILTERS: dict[str, Callable[[Night], bool]] = {
    "klar": lambda n: n.clear_hours is not None and n.clear_hours >= CLEAR_NIGHT_H,
    "mond": lambda n: n.moon < MOON_DARK,
    "meteore": lambda n: n.meteors >= MANY_METEORS,
    "polarlicht": lambda n: n.aurora > 0,
    "dunkel": lambda n: n.darkest,
    "favoriten": lambda n: n.favorite,
    "notiz": lambda n: bool(n.note),
}


def filter_names() -> dict[str, str]:
    return {
        "klar": tr("Klar", "Clear"),
        "mond": tr("Ohne hellen Mond", "No bright moon"),
        "meteore": tr("Viele Meteore", "Many meteors"),
        "polarlicht": tr("Polarlicht", "Aurora"),
        "dunkel": tr("Besonders dunkel", "Especially dark"),
        "favoriten": tr("Favoriten", "Favourites"),
        "notiz": tr("Mit Notiz", "With a note"),
    }


SORTS: dict[str, Callable[[Night], float]] = {
    "neu": lambda n: float(n.night_id),
    "klar": lambda n: n.clear_hours if n.clear_hours is not None else -1.0,
    "meteore": lambda n: n.meteors,
    "dunkel": lambda n: n.best_sqm if n.best_sqm is not None else -1.0,
}


def sort_names() -> dict[str, str]:
    return {
        "neu": tr("Neueste zuerst", "Newest first"),
        "klar": tr("Klarste zuerst", "Clearest first"),
        "meteore": tr("Meiste Meteore", "Most meteors"),
        "dunkel": tr("Dunkelste zuerst", "Darkest first"),
    }


def search(
    nights: Iterable[Night], filters: Iterable[str], hours: float = 0, sort: str = "neu"
) -> list[Night]:
    """The nights that pass every filter; equal ones the newest first."""
    wanted = [FILTERS[f] for f in filters if f in FILTERS]
    found = [
        n
        for n in nights
        if all(f(n) for f in wanted) and (not hours or (n.clear_hours or 0) >= hours)
    ]
    key = SORTS.get(sort, SORTS["neu"])
    return sorted(found, key=lambda n: (key(n), n.night_id), reverse=True)


async def nights(db: AsyncSession, device_id: str, user_id: uuid.UUID) -> list[Night]:
    """Every night the hub knows anything of, the newest first."""
    out: dict[str, Night] = {}

    def at(night_id: str) -> Night:
        return out.setdefault(night_id, Night(night_id))

    for stat in await db.scalars(select(NightStat).where(NightStat.device_id == device_id)):
        n = at(stat.night_id)
        n.clear_hours, n.best_sqm = stat.clear_hours, stat.best_sqm
        n.meteors, n.aurora, n.storms = stat.meteors, stat.aurora, stat.storms
        n.shower = _main_shower(stat.showers)
    measured = set(out)
    stored = await archive.nights(db, device_id)
    # The newest nights get their row only at the next clean-up (stats.refresh).
    fresh = [s.night_id for s in stored if s.night_id not in measured and (s.sky or s.events)]
    for night_id in fresh[:3]:
        s = await night_summary.summarize(db, device_id, night_id)
        n = at(night_id)
        n.clear_hours, n.best_sqm = s.clear_hours, s.best_sqm
        n.meteors, n.aurora, n.storms = s.meteor_count, s.aurora, s.storms
        n.shower = _main_shower(s.showers)
    for s in stored:
        n = at(s.night_id)
        n.frames, n.kinds = s.frames, s.kinds
    for guess in await db.scalars(
        select(EstimatedNight).where(EstimatedNight.device_id == device_id)
    ):
        n = at(guess.night_id)
        if n.clear_hours is None and guess.clear_hours is not None:
            n.clear_hours, n.estimated = guess.clear_hours, True
    for night_id in await db.scalars(
        select(Product.night_id).where(
            Product.device_id == device_id, Product.kind == "keogram", Product.has_thumb.is_(True)
        )
    ):
        at(night_id).keogram = True
    for night_id in await db.scalars(
        select(NightFavorite.night_id).where(NightFavorite.device_id == device_id)
    ):
        at(night_id).favorite = True
    for night_id, text in await db.execute(
        select(NightNote.night_id, NightNote.text).where(
            NightNote.device_id == device_id, NightNote.user_id == user_id
        )
    ):
        at(night_id).note = text
    _mark_darkest(out.values())
    return sorted(out.values(), key=lambda n: n.night_id, reverse=True)


def _main_shower(showers: dict[str, int]) -> str | None:
    named = {k: v for k, v in showers.items() if k != "sporadisch" and v > 0}
    return max(named, key=lambda k: named[k]) if named else None


def _mark_darkest(found: Iterable[Night]) -> None:
    """The darkest tenth of the camera's own nights: a city camera has some too."""
    dark = sorted((n for n in found if n.best_sqm is not None), key=lambda n: -(n.best_sqm or 0))
    if len(dark) >= DARKEST_MIN_NIGHTS:
        for n in dark[: max(1, round(len(dark) * DARKEST_SHARE))]:
            n.darkest = True


async def known(db: AsyncSession, device_id: str, night_id: str) -> bool:
    """The hub knows something of this night (nobody stars or notes the future)."""
    for model in (NightStat, Product, Frame, SkySample, EstimatedNight):
        if await db.scalar(
            select(func.count())
            .select_from(model)
            .where(model.device_id == device_id, model.night_id == night_id)
        ):
            return True
    return False


# --- stars and notes ----------------------------------------------------------------------


async def favorite(db: AsyncSession, device_id: str, night_id: str) -> NightFavorite | None:
    return await db.get(NightFavorite, (device_id, night_id))


async def star(db: AsyncSession, device_id: str, night_id: str, on: bool) -> None:
    """Sets or takes the star; raises FavoritesFullError. Commits. Without the star the
    pictures expire as usual, at the next clean-up if they are old."""
    if not on:
        await db.execute(
            delete(NightFavorite).where(
                NightFavorite.device_id == device_id, NightFavorite.night_id == night_id
            )
        )
        await db.commit()
        return
    # The camera's row is locked while counting: two tabs cannot pass the limit together.
    await db.execute(select(Device.id).where(Device.id == device_id).with_for_update())
    if await favorite(db, device_id, night_id) is None:
        count = await db.scalar(
            select(func.count())
            .select_from(NightFavorite)
            .where(NightFavorite.device_id == device_id)
        )
        if (count or 0) >= MAX_FAVORITES:
            await db.commit()  # lets go of the lock; a rollback would expire the caller's rows
            raise FavoritesFullError
        picture = await best_frame(db, device_id, night_id)
        db.add(NightFavorite(device_id=device_id, night_id=night_id, picture=picture))
    await db.commit()


async def best_frame(db: AsyncSession, device_id: str, night_id: str) -> str | None:
    """The frame with the most stars, else the one in the middle of the night."""
    frames = [
        f
        for f in await archive.night_frames(db, device_id, night_id)
        if f.mode == "night" and f.bad is None
    ]
    if not frames:
        return None
    best = await db.scalar(
        select(SkySample.at)
        .where(
            SkySample.device_id == device_id,
            SkySample.night_id == night_id,
            SkySample.stars.is_not(None),
        )
        .order_by(SkySample.stars.desc(), SkySample.at)
        .limit(1)
    )
    if best is None:
        return frames[len(frames) // 2].name
    return min(frames, key=lambda f: abs(f.captured_at - best)).name


def _over(night_id: str, now: dt.datetime) -> bool:
    """The night has ended everywhere on earth."""
    day = dt.datetime.strptime(night_id, "%Y%m%d").replace(tzinfo=dt.UTC)
    return now >= day + dt.timedelta(days=1, hours=24)


class StarFetch:
    """Asks the cameras for what starred nights keep and the hub does not hold yet.

    One night per camera and round: a camera sends products side by side (unlike its
    pictures), so ten new stars at once would be thirty uploads next to its live frames.
    The night asked for longest ago comes first, then the older star; so one whose file
    the camera no longer has does not hold up the others."""

    def __init__(
        self, maker: async_sessionmaker[AsyncSession], registry: ConnectionRegistry
    ) -> None:
        self._maker = maker
        self._registry = registry
        self._asked: dict[tuple[str, str], dt.datetime] = {}
        self._last: dict[str, dt.datetime] = {}

    async def run_forever(self) -> None:
        while True:
            await asyncio.sleep(FETCH_EVERY_S)
            try:
                await self.round_once(dt.datetime.now(dt.UTC))
            except Exception:
                log.exception("fetching starred nights failed")

    async def round_once(self, now: dt.datetime) -> None:
        async with self._maker() as db:
            devices = await db.scalars(
                select(NightFavorite.device_id)
                .where(NightFavorite.created_at >= now - FETCH_FOR)
                .distinct()
            )
            for device_id in devices.all():
                await self.next(db, device_id, now)

    async def next(self, db: AsyncSession, device_id: str, now: dt.datetime) -> None:
        """One night of this camera, unless one was asked for a moment ago."""
        since = now - FETCH_FOR
        self._asked = {k: at for k, at in self._asked.items() if at >= since}
        last = self._last.get(device_id)
        if not self._registry.is_online(device_id) or (last and now - last < FETCH_PAUSE):
            return
        stars = list(
            await db.scalars(
                select(NightFavorite)
                .where(NightFavorite.device_id == device_id, NightFavorite.created_at >= since)
                .order_by(NightFavorite.created_at, NightFavorite.night_id)
            )
        )
        never = dt.datetime.min.replace(tzinfo=dt.UTC)
        stars.sort(key=lambda f: self._asked.get((device_id, f.night_id), never))
        for found in stars:
            await _choose_again(db, found, now)
            wanted = await missing(db, found)
            if not wanted:
                continue
            self._asked[(device_id, found.night_id)] = self._last[device_id] = now
            for what, name in wanted:
                full = FrameVariant.FULL
                if self._registry.is_pending(device_id, found.night_id, name, full, what):
                    continue
                if what == "product":
                    await self._registry.request_product(device_id, found.night_id, name, full)
                else:
                    await self._registry.request_upload(device_id, found.night_id, name, full)
            return


async def _choose_again(db: AsyncSession, found: NightFavorite, now: dt.datetime) -> None:
    """A star set during the night, or before its frames were here, knew too few of them."""
    if not _over(found.night_id, now) or _over(found.night_id, found.created_at):
        return
    best = await best_frame(db, found.device_id, found.night_id)
    if best is not None and best != found.picture:
        found.picture = best
        await db.commit()


async def missing(
    db: AsyncSession, found: NightFavorite
) -> list[tuple[Literal["product", "frame"], str]]:
    """What the starred night keeps and the hub does not hold in full."""
    out: list[tuple[Literal["product", "frame"], str]] = [
        ("product", p.name)
        for p in await archive.night_products(db, found.device_id, found.night_id)
        if p.kind in KEPT_KINDS and not p.has_full
    ]
    if found.picture is not None and await db.scalar(
        select(Frame.id).where(
            Frame.device_id == found.device_id,
            Frame.night_id == found.night_id,
            Frame.name == found.picture,
            Frame.has_full.is_(False),
        )
    ):
        out.append(("frame", found.picture))
    return out


def kept_product() -> ColumnElement[bool]:
    """For the clean-up: this ``Product`` belongs to a starred night and stays."""
    return and_(
        Product.kind.in_(KEPT_KINDS),
        select(NightFavorite.night_id)
        .where(
            NightFavorite.device_id == Product.device_id,
            NightFavorite.night_id == Product.night_id,
        )
        .exists(),
    )


def kept_frame() -> ColumnElement[bool]:
    """For the clean-up: this ``Frame`` is a starred night's best and stays."""
    return (
        select(NightFavorite.night_id)
        .where(
            NightFavorite.device_id == Frame.device_id,
            NightFavorite.night_id == Frame.night_id,
            NightFavorite.picture == Frame.name,
        )
        .exists()
    )


def outlived(night_id: InstrumentedAttribute[str], device_id: str) -> ColumnElement[bool]:
    """Only its star still keeps this night: nothing for the public page."""
    today = dt.datetime.now(dt.UTC).date()
    return and_(
        night_id < f"{today - PUBLIC_FOR:%Y%m%d}",
        night_id.in_(select(NightFavorite.night_id).where(NightFavorite.device_id == device_id)),
    )


async def public_nights(db: AsyncSession, device_id: str, count: int) -> list[archive.NightSummary]:
    """The newest nights with pictures, for the public page and the app's."""
    old = set(
        await db.scalars(
            select(NightFavorite.night_id).where(outlived(NightFavorite.night_id, device_id))
        )
    )
    found = [
        n
        for n in await archive.nights(db, device_id)
        if (n.frames or n.products) and n.night_id not in old
    ]
    return found[:count]


async def note_of(db: AsyncSession, device_id: str, night_id: str, user_id: uuid.UUID) -> str:
    found = await db.get(NightNote, (device_id, night_id, user_id))
    return found.text if found else ""


async def write_note(
    db: AsyncSession, device_id: str, night_id: str, user_id: uuid.UUID, text: str
) -> None:
    """Keeps the note; an empty one deletes it. Commits."""
    text = text.replace("\r\n", "\n").strip()[:NOTE_LENGTH]
    if text:
        await db.execute(
            pg_insert(NightNote)
            .values(device_id=device_id, night_id=night_id, user_id=user_id, text=text)
            .on_conflict_do_update(
                index_elements=["device_id", "night_id", "user_id"],
                set_={"text": text, "updated_at": func.now()},
            )
        )
    else:
        await db.execute(
            delete(NightNote).where(
                NightNote.device_id == device_id,
                NightNote.night_id == night_id,
                NightNote.user_id == user_id,
            )
        )
    await db.commit()


# --- a whole night as one file ------------------------------------------------------------


@dataclass
class Bundle:
    files: list[tuple[Path, str]]  # on the disk, in the archive
    texts: list[tuple[str, str]]  # name, content


async def bundle(
    db: AsyncSession,
    store: ImageStore,
    device: Device,
    night_id: str,
    note: str,
    zone: dt.tzinfo,
) -> Bundle:
    """What the hub holds of the night: products, frames (in full where it has them),
    detections and the measurements."""
    full, thumb = FrameVariant.FULL, FrameVariant.THUMB
    files: list[tuple[Path, str]] = []
    for p in await archive.night_products(db, device.id, night_id):
        if p.has_full:
            files.append((store.product_path(device.id, night_id, p.name, full), p.name))
    for f in await archive.night_frames(db, device.id, night_id):
        if f.has_full:
            path = store.frame_path(device.id, night_id, f.name, full)
            files.append((path, f"bilder/gross/{f.name}"))
        path = store.frame_path(device.id, night_id, f.name, thumb)
        files.append((path, f"bilder/vorschau/{f.name}"))
    shown = [
        e
        for e in await db.scalars(
            select(EventRecord)
            .where(EventRecord.device_id == device.id, EventRecord.night_id == night_id)
            .order_by(EventRecord.start)
        )
        if not events.dismissed(e)
    ]
    for e in shown:
        if e.has_full or e.has_thumb:
            variant = EventVariant.FULL if e.has_full else EventVariant.THUMB
            path = store.event_path(device.id, night_id, e.event_id, variant)
            files.append((path, f"ereignisse/{e.kind}-{e.event_id}.jpg"))
    texts = [
        (
            "messwerte.csv",
            _csv(
                ("zeit", "bewoelkung", "himmelshelligkeit_mag", "sterne", "sterngroesse_px"),
                (
                    (_local(s.at, zone), s.cloud_cover, s.sqm_mag, s.stars, s.hfr)
                    for s in await archive.night_sky(db, device.id, night_id)
                ),
            ),
        ),
        (
            "ereignisse.csv",
            _csv(
                ("beginn", "ende", "art", "sicherheit", "kennung"),
                (
                    (_local(e.start, zone), _local(e.end, zone), e.kind, e.confidence, e.event_id)
                    for e in shown
                ),
            ),
        ),
    ]
    stat = await db.get(NightStat, (device.id, night_id))
    if stat is not None:
        numbers = {
            "kamera": device.name, "nacht": night_id, "klare_stunden": stat.clear_hours,
            "dunkelster_wert_mag": stat.best_sqm, "meteore": stat.meteors,
            "stroeme": stat.showers, "polarlichter": stat.aurora, "gewitter": stat.storms,
        }  # fmt: skip
        texts.append(("nacht.json", json.dumps(numbers, ensure_ascii=False, indent=2) + "\n"))
    if note:
        texts.append(("notiz.txt", note + "\n"))
    return Bundle(files, texts)


def _local(t: dt.datetime, zone: dt.tzinfo) -> str:
    return t.astimezone(zone).isoformat(timespec="seconds")


def _csv(header: tuple[str, ...], rows: Iterable[tuple[object, ...]]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(["" if v is None else v for v in row] for row in rows)
    return out.getvalue()


class _Sink(io.RawIOBase):
    """Takes what zipfile writes until it is sent on; not seekable, so zipfile writes the
    sizes after each file."""

    def __init__(self) -> None:
        self._parts: list[bytes] = []

    def writable(self) -> bool:
        return True

    def write(self, data: object) -> int:
        block = bytes(data)  # type: ignore[call-overload]
        self._parts.append(block)
        return len(block)

    def take(self) -> bytes:
        found = b"".join(self._parts)
        self._parts.clear()
        return found


CHUNK = 256 * 1024


def zipped(content: Bundle) -> Iterator[bytes]:
    """The archive piece by piece, without a copy on the disk. Pictures and videos are
    stored as they are; a file the clean-up took meanwhile is left out."""
    sink = _Sink()
    with zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED) as z:
        for name, text in content.texts:
            z.writestr(name, text, zipfile.ZIP_DEFLATED)
        yield sink.take()
        for path, name in content.files:
            try:
                source = path.open("rb")
            except OSError:
                continue
            with source, z.open(zipfile.ZipInfo.from_file(path, name), "w") as target:
                while block := source.read(CHUNK):
                    target.write(block)
                    yield sink.take()
    yield sink.take()
