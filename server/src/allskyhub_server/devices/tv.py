"""Televisions (roadmap N14, draft approved by Benjamin 2026-12-26): what ``/tv`` shows.

A round of scenes: the live image, the last good night's timelapse and star trails, and
tonight's outlook. What comes first follows the camera's sky: at night mostly the live
image, in the morning the night just past, in the afternoon and evening the outlook. A new
meteor or aurora comes over the scene for a moment. The page (web/static/tv.js) only shows
what is described here.
"""

from __future__ import annotations

import datetime as dt
import hmac
import secrets
import uuid
from typing import Any, Literal, cast

from pydantic import BaseModel
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from allskyhub_server.auth import ratelimit
from allskyhub_server.auth.tokens import hash_token, new_token
from allskyhub_server.devices import events, queries, showers, tonight
from allskyhub_server.devices.event_text import event_titles, shower_name
from allskyhub_server.i18n import english, tr
from allskyhub_server.models import Device, EventRecord, NightStat, Product, TvScreen, User
from allskyhub_sky.astro import sun_altitude

# No 0/O, 1/I/L: read from across the room.
ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 6
CODE_FOR = dt.timedelta(minutes=10)
MAX_SCREENS = 20
SEEN_EVERY = dt.timedelta(minutes=5)

NIGHT_SUN = -6.0
STALE = dt.timedelta(minutes=30)
# A night worth showing, looked for this many nights back.
GOOD_HOURS = 2.0
NIGHTS_BACK = 30
EVENT_KINDS = ("meteor", "aurora", "nlc")
EVENT_FOR = dt.timedelta(minutes=15)
SHOWER_AHEAD = 14
# While the live image is on a screen the hub asks the camera for a new one once a minute
# (else it fetches one every five, settings.latest_image_interval_s).
LIVE_EVERY = dt.timedelta(seconds=50)
LIVE_WISH = dt.timedelta(seconds=90)
FILM_KEY_FOR = dt.timedelta(hours=6)


class ConnectError(Exception):
    """A sentence for the person at the phone."""


async def new_code(db: AsyncSession, now: dt.datetime) -> tuple[str, TvScreen]:
    """A screen waiting for its user: its secret and the row with the code. Commits not."""
    token = new_token()
    while True:
        code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))
        if await db.scalar(select(TvScreen.id).where(TvScreen.code == code)) is None:
            break
    screen = TvScreen(token_hash=hash_token(token), code=code, code_expires=now + CODE_FOR)
    db.add(screen)
    await db.flush()
    return token, screen


async def by_token(db: AsyncSession, token: str | None) -> TvScreen | None:
    if not token or len(token) > 100:
        return None
    return await db.scalar(select(TvScreen).where(TvScreen.token_hash == hash_token(token)))


async def user_of(db: AsyncSession, screen: TvScreen | None) -> User | None:
    """The connected screen's user; None while it waits, or for a locked account."""
    if screen is None or screen.user_id is None:
        return None
    user = await db.get(User, screen.user_id)
    return user if user is not None and user.is_active else None


async def screens(db: AsyncSession, user_id: uuid.UUID) -> list[TvScreen]:
    return list(
        await db.scalars(
            select(TvScreen).where(TvScreen.user_id == user_id).order_by(TvScreen.created_at)
        )
    )


async def room(db: AsyncSession, user_id: uuid.UUID) -> None:
    count = await db.scalar(
        select(func.count()).select_from(TvScreen).where(TvScreen.user_id == user_id)
    )
    if (count or 0) >= MAX_SCREENS:
        raise ConnectError(
            tr(f"Höchstens {MAX_SCREENS} Fernseher. Melde zuerst einen ab.",
               f"At most {MAX_SCREENS} televisions. Disconnect one first.")
        )  # fmt: skip


async def connect(
    db: AsyncSession, engine: AsyncEngine, user_id: uuid.UUID, entered: str, now: dt.datetime
) -> TvScreen:
    """The screen that shows ``entered`` becomes this user's. The caller commits."""
    try:
        await ratelimit.hit(engine, f"tv-connect:{user_id}", ratelimit.TV_CONNECT_PER_USER)
    except ratelimit.RateLimitedError:
        raise ConnectError(
            tr("Zu viele Versuche. Bitte später erneut.", "Too many tries. Please try later.")
        ) from None
    await room(db, user_id)
    code = "".join(c for c in entered.upper() if c.isalnum())
    screen = (
        await db.scalar(
            select(TvScreen)
            .where(TvScreen.code == code, TvScreen.user_id.is_(None), TvScreen.code_expires > now)
            .with_for_update()
        )
        if len(code) == CODE_LENGTH
        else None
    )
    if screen is None:
        raise ConnectError(
            tr("Diesen Code zeigt gerade kein Fernseher. Prüfe ihn; er wechselt alle zehn "
               "Minuten.",
               "No television shows this code right now. Check it; it changes every ten "
               "minutes.")
        )  # fmt: skip
    screen.user_id, screen.code, screen.code_expires = user_id, None, None
    return screen


def _film_sign(screen: TvScreen, path: str, until: int) -> str:
    # The key is the stored hash of the screen's secret: it ends with the screen.
    return hmac.new(screen.token_hash, f"{path}|{until}".encode(), "sha256").hexdigest()


def film_key(screen: TvScreen, path: str, now: dt.datetime) -> str:
    """A key in the film's address, for this one file and some hours: the players of some
    televisions (Samsung, Tizen 9) fetch films without the browser's cookies. In the query,
    which the access logs leave out (an nginx error line would have it: hence one file and
    some hours only)."""
    until = int((now + FILM_KEY_FOR).timestamp())
    return f"{screen.id}.{until}.{_film_sign(screen, path, until)}"


async def by_film_key(db: AsyncSession, key: str, path: str, now: dt.datetime) -> TvScreen | None:
    screen_id, _, rest = key.partition(".")
    until, _, sign = rest.partition(".")
    try:
        found = uuid.UUID(screen_id)
        ends = int(until)
    except ValueError:
        return None
    screen = await db.get(TvScreen, found)
    if screen is None or ends <= now.timestamp():
        return None
    good = hmac.compare_digest(_film_sign(screen, path, ends).encode(), sign.encode())
    return screen if good else None


async def purge(db: AsyncSession, now: dt.datetime) -> None:
    """Codes nobody entered."""
    await db.execute(
        delete(TvScreen).where(TvScreen.user_id.is_(None), TvScreen.code_expires < now)
    )


async def cameras(db: AsyncSession, screen: TvScreen, user: User) -> list[Device]:
    """What the screen may show now: sharing that ended counts at once."""
    seen = [d for d, _ in await queries.visible(db, user.id) if d.kind == "camera"]
    return [d for d in seen if screen.device_id is None or d.id == screen.device_id]


# The scenes


class Hour(BaseModel):
    hour: int
    clear: int | None  # percent
    good: bool


class Scene(BaseModel):
    kind: Literal["live", "film", "trails", "tonight"]
    seconds: int  # a film plays to its end, at most this long
    url: str | None = None
    title: str = ""
    line: str = ""
    corner: str = ""
    corner_line: str = ""
    hours: list[Hour] = []


class Event(BaseModel):
    id: str
    url: str
    title: str
    line: str


class Show(BaseModel):
    camera: str
    cameras: int  # how many there are; the page asks for the next one after each round
    events: bool
    red: bool
    lang: str  # the page opens anew when this is not its own
    scenes: list[Scene]
    event: Event | None = None


def _settings(device: Device) -> dict[str, Any]:
    return cast(dict[str, Any], (device.last_status or {}).get("settings") or {})


def phase(device: Device, now: dt.datetime) -> Literal["night", "morning", "day"]:
    """By the sun over the camera; without a place by its clock."""
    found = _settings(device)
    local = now.astimezone(tonight.zone_for(found.get("timezone")))
    lat, lon = found.get("latitude"), found.get("longitude")
    if isinstance(lat, int | float) and isinstance(lon, int | float):
        dark = sun_altitude(now, float(lat), float(lon)) < NIGHT_SUN
    else:
        dark = local.hour >= 21 or local.hour < 6
    if dark:
        return "night"
    return "morning" if local.hour < 13 else "day"


def _night_text(night_id: str) -> str:
    first = dt.date(int(night_id[:4]), int(night_id[4:6]), int(night_id[6:8]))
    second = first + dt.timedelta(days=1)
    if english():
        return f"{first.day} to {second.day} {second:%b}"
    return f"{first.day}.{first.month}. auf {second.day}.{second.month}."


async def _good_night(db: AsyncSession, device: Device, now: dt.datetime) -> str | None:
    """The newest night with a timelapse that was clear for a while, else the newest one."""
    since = (now - dt.timedelta(days=NIGHTS_BACK)).strftime("%Y%m%d")
    rows = (
        await db.execute(
            select(Product.night_id, NightStat.clear_hours)
            .outerjoin(
                NightStat,
                (NightStat.device_id == Product.device_id)
                & (NightStat.night_id == Product.night_id),
            )
            .where(
                Product.device_id == device.id,
                Product.kind == "timelapse",
                Product.night_id >= since,
            )
            .order_by(Product.night_id.desc())
        )
    ).all()
    good = next((n for n, clear in rows if clear is not None and clear >= GOOD_HOURS), None)
    return good or (rows[0][0] if rows else None)


async def _live(device: Device, now: dt.datetime, seconds: int) -> Scene | None:
    at = device.latest_image_at
    if at is None:
        return None
    zone = tonight.zone_for(_settings(device).get("timezone"))
    clock = f"{at.astimezone(zone):%H:%M}"
    status: dict[str, Any] = device.last_status or {}
    sky: dict[str, Any] = status.get("sky") or {}
    cover, sqm = sky.get("cloud_cover"), sky.get("sqm_mag")
    fresh = now - at < STALE
    scene = Scene(
        kind="live",
        seconds=seconds,
        url=f"/tv/{device.id}/bild.jpg?t={int(at.timestamp())}",
        title=clock,
        line=tr("Livebild", "Live image")
        if fresh
        else tr("Letztes Bild, die Kamera ist gerade nicht verbunden",
                "Last image, the camera is not connected right now"),
    )  # fmt: skip
    if fresh and isinstance(cover, int | float):
        scene.corner = (
            tr("klar", "clear") if cover < 0.2
            else tr("teils bewölkt", "partly cloudy") if cover < 0.7
            else tr("bewölkt", "cloudy")
        )  # fmt: skip
    if scene.corner and isinstance(sqm, int | float):
        value = f"{sqm:.1f}" if english() else f"{sqm:.1f}".replace(".", ",")
        scene.corner_line = tr(f"Himmel {value} mag/″²", f"Sky {value} mag/″²")
    return scene


async def _night(
    db: AsyncSession, screen: TvScreen, device: Device, now: dt.datetime
) -> list[Scene]:
    night_id = await _good_night(db, device, now)
    if night_id is None:
        return []
    stat = await db.get(NightStat, (device.id, night_id))
    corner = line = ""
    if stat is not None and stat.clear_hours:
        hours = round(stat.clear_hours)
        corner = tr(f"{hours} Stunden klar", f"{hours} clear hours") if hours > 1 else ""
    if stat is not None and stat.meteors:
        many = stat.meteors != 1
        line = tr(f"{stat.meteors} Meteor{'e' if many else ''}",
                  f"{stat.meteors} meteor{'s' if many else ''}")  # fmt: skip
    out: list[Scene] = []
    rows = await db.scalars(
        select(Product).where(
            Product.device_id == device.id,
            Product.night_id == night_id,
            Product.kind.in_(("timelapse", "startrails")),
        )
    )
    for p in sorted(rows, key=lambda p: p.kind != "timelapse"):
        film = p.kind == "timelapse"
        path = f"/tv/{device.id}/nacht/{night_id}/{p.name}"
        out.append(
            Scene(
                kind="film" if film else "trails",
                seconds=180 if film else 25,
                url=f"{path}?k={film_key(screen, path, now)}" if film else path,
                title=tr("Zeitraffer", "Timelapse") if film else tr("Sternspuren", "Star trails"),
                line=tr("Nacht vom ", "Night of ") + _night_text(night_id),
                corner=corner if film else "",
                corner_line=line if film else "",
            )
        )
    return out


def _shower(day: dt.date) -> tuple[str, str]:
    """The strongest shower with its peak today or within two weeks."""
    for s in sorted(showers.SHOWERS, key=lambda s: -s.zhr):
        days = showers.days_to_peak(s, day)
        if 0 <= days <= SHOWER_AHEAD:
            when = (
                tr("Höhepunkt heute", "peak today") if days == 0
                else tr("Höhepunkt morgen", "peak tomorrow") if days == 1
                else tr(f"Höhepunkt in {days} Tagen", f"peak in {days} days")
            )  # fmt: skip
            return shower_name(s.key), when
    return "", ""


async def _tonight(
    device: Device, forecast: tonight.ForecastCache, now: dt.datetime, seconds: int
) -> Scene | None:
    found = await tonight.for_device(forecast, device.last_status, now)
    if found is None:
        return None
    share = round(found.night.moon_illumination * 100)
    corner, corner_line = _shower(now.astimezone(found.zone).date())
    return Scene(
        kind="tonight",
        seconds=seconds,
        title=found.summary,
        line=tr(f"Mond zu {share} % beleuchtet", f"Moon {share} % lit"),
        corner=corner,
        corner_line=corner_line,
        hours=[
            Hour(
                hour=h.at.astimezone(found.zone).hour,
                clear=None if h.clouds is None else 100 - h.clouds,
                good=h.good,
            )
            for h in found.hours
        ]
        if any(h.clouds is not None for h in found.hours)
        else [],
    )


async def _event(db: AsyncSession, found: list[Device], now: dt.datetime) -> Event | None:
    """The newest one of all the screen's cameras, whichever is on it right now."""
    e = await db.scalar(
        select(EventRecord)
        .where(
            EventRecord.device_id.in_([d.id for d in found]),
            EventRecord.kind.in_(EVENT_KINDS),
            EventRecord.has_thumb.is_(True),
            EventRecord.start >= now - EVENT_FOR,
            events.counted(),
        )
        .order_by(EventRecord.start.desc())
        .limit(1)
    )
    if e is None:
        return None
    device = next(d for d in found if d.id == e.device_id)
    zone = tonight.zone_for(_settings(device).get("timezone"))
    return Event(
        id=f"{device.id}/{e.event_id}",
        url=f"/tv/{device.id}/ereignis/{e.night_id}/{e.event_id}.jpg",
        title=event_titles().get(e.kind, e.kind),
        line=f"{e.start.astimezone(zone):%H:%M}{tr(' Uhr', '')} · {device.name}",
    )


async def show(
    db: AsyncSession,
    screen: TvScreen,
    found: list[Device],
    turn: int,
    forecast: tonight.ForecastCache,
    now: dt.datetime,
    lang: str,
) -> Show:
    """``turn`` counts the rounds: with several cameras each has its own; ``lang``: the
    account's, for a screen without one."""
    device = found[turn % len(found)]
    part = phase(device, now)
    live = await _live(device, now, 90 if part == "night" else 30)
    outlook = await _tonight(device, forecast, now, 25 if part == "day" else 15)
    night = await _night(db, screen, device, now)
    # At night the live image comes again between the others.
    order = {
        "night": [live, outlook, live, *night],
        "morning": [*night, live, outlook],
        "day": [outlook, live, *night],
    }[part]
    return Show(
        camera=device.name or tr("Allsky-Kamera", "All-sky camera"),
        cameras=len(found),
        events=screen.events,
        red=screen.red,
        lang=screen.lang or lang,
        scenes=[s for s in order if s is not None],
        event=await _event(db, found, now) if screen.events else None,
    )
