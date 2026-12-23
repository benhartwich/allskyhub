"""The sky calendar to subscribe to, without an account: ``/kalender`` picks a place and
what should be in it, ``/kalender.ics`` is the calendar (Benjamin, 2026-12-23).

The same events as the app's calendar (api/app_sky.py), the lasting ones a year ahead. The
place is in the link, rounded to 0.1°; the hub keeps nothing of it, and neither its log nor
nginx's writes query strings.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from dataclasses import dataclass
from typing import Annotated
from urllib.parse import quote, urlencode, urlsplit

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response

from allskyhub_server.api import app_sky
from allskyhub_server.auth import ratelimit
from allskyhub_server.devices import ical, tonight
from allskyhub_server.i18n import english, tr
from allskyhub_server.web.deps import OptionalSession, SettingsDep, client_ip
from allskyhub_server.web.render import render

router = APIRouter()

DAYS = 365
MEETING_DAYS = 60
REFRESH_H = 12
PREVIEW = 12

Lat = Annotated[float | None, Query(ge=-90, le=90)]
Lon = Annotated[float | None, Query(ge=-180, le=180)]
Zone = Annotated[str, Query(max_length=64)]
Place = Annotated[str, Query(max_length=120)]
Kinds = Annotated[list[str] | None, Query(max_length=20)]


@dataclass(frozen=True)
class Group:
    key: str  # in the link: never rename
    kinds: tuple[str, ...]
    de: str
    en: str
    on: bool = True
    forecast: bool = False

    @property
    def label(self) -> str:
        return tr(self.de, self.en)


GROUPS = (
    Group("stroeme", ("shower",), "Meteorströme", "Meteor showers"),
    Group(
        "finsternisse", ("lunar_eclipse", "solar_eclipse"),
        "Sonnen- und Mondfinsternisse", "Solar and lunar eclipses",
    ),
    Group("paare", ("moon_planet",), "Mond bei hellen Planeten", "Moon near bright planets"),
    Group("mond", ("new_moon", "full_moon"), "Neumond und Vollmond", "New moon and full moon"),
    Group(
        "iss", ("pass",),
        "Helle Überflüge (ISS und andere), zwei Nächte voraus",
        "Bright passes (ISS and others), two nights ahead", on=False, forecast=True,
    ),
    Group(
        "klar", ("good_night",),
        "Klare, dunkle Nächte laut Vorhersage", "Clear, dark nights by the forecast",
        on=False, forecast=True,
    ),
    Group(
        "polarlicht", ("aurora",), "Polarlicht möglich", "Aurora possible",
        on=False, forecast=True,
    ),
)  # fmt: skip


def _chosen(art: list[str] | None) -> list[Group]:
    """The groups named; without a (known) one the usual."""
    return [g for g in GROUPS if art and g.key in art] or [g for g in GROUPS if g.on]


async def _items(
    request: Request, lat: float, lon: float, tz: str, groups: list[Group], now: dt.datetime
) -> list[app_sky.CalendarItem]:
    items = await app_sky.almanac(lat, lon, tz, now, DAYS, MEETING_DAYS)
    if any(g.forecast for g in groups):
        items += await app_sky.forecast_items(request, lat, lon, tz, now)
    kinds = {k for g in groups for k in g.kinds}
    return sorted((i for i in items if i.kind in kinds), key=lambda i: i.at)


def _entry(item: app_sky.CalendarItem, zone: dt.tzinfo, host: str) -> ical.Entry:
    local = item.at.astimezone(zone)
    # Several passes a night, an hour and a half apart; anything else at most once a day.
    # Not the exact time: it moves by seconds from one fetch to the next.
    when = f"{local:%Y%m%d}" + (f"-{local:%H}" if item.kind == "pass" else "")
    name = hashlib.sha256(item.title.encode()).hexdigest()[:10]  # ISS and Tiangong in one hour
    return ical.Entry(
        uid=f"{item.kind}-{when}-{name}@{host}",
        title=item.title,
        text=item.text,
        start=local.date() if item.all_day else item.at,
        end=item.end,
    )


async def _limit(request: Request, settings: SettingsDep) -> None:
    try:
        await ratelimit.hit(
            request.app.state.engine,
            f"calendar:{client_ip(request, settings)}",
            ratelimit.CALENDAR_PER_IP,
        )
    except ratelimit.RateLimitedError as exc:
        raise HTTPException(
            429, "Too many requests", {"Retry-After": str(exc.retry_after)}
        ) from None


@router.get("/kalender.ics")
async def feed(
    request: Request,
    settings: SettingsDep,
    lat: Lat = None,
    lon: Lon = None,
    tz: Zone = "",
    ort: Place = "",
    art: Kinds = None,
) -> Response:
    if lat is None or lon is None:
        raise HTTPException(422, tr("Der Ort fehlt.", "The place is missing."))
    await _limit(request, settings)
    lat, lon = round(lat, 1), round(lon, 1)
    now = dt.datetime.now(dt.UTC)
    zone = tonight.zone_for(tz)
    items = await _items(request, lat, lon, tz, _chosen(art), now)
    host = urlsplit(settings.base_url).hostname or "allskyhub"
    name = tr("Himmelskalender", "Sky calendar") + (f" {ort}" if ort else "")
    text = ical.build(
        name,
        f"{settings.base_url}/kalender",
        [_entry(i, zone, host) for i in items],
        now,
        REFRESH_H,
    )
    return Response(
        text,
        media_type="text/calendar; charset=utf-8",
        headers={
            "Cache-Control": "public, max-age=3600",
            "Content-Disposition": 'inline; filename="allskyhub.ics"',
        },
    )


@router.get("/kalender")
async def page(
    request: Request,
    session: OptionalSession,
    settings: SettingsDep,
    lat: Lat = None,
    lon: Lon = None,
    tz: Zone = "",
    ort: Place = "",
    art: Kinds = None,
) -> Response:
    groups = _chosen(art)
    context: dict[str, object] = {
        "groups": GROUPS, "chosen": [g.key for g in groups], "place": ort, "tz": tz,
        "items": None,
    }  # fmt: skip
    if lat is not None and lon is not None:
        await _limit(request, settings)
        lat, lon = round(lat, 1), round(lon, 1)
        now = dt.datetime.now(dt.UTC)
        zone = tonight.zone_for(tz)
        items = await _items(request, lat, lon, tz, groups, now)
        query = urlencode(
            [
                ("lat", lat), ("lon", lon), ("tz", zone.key),
                *([("ort", ort)] if ort else []),
                *(("art", g.key) for g in groups),
                ("lang", "en" if english() else "de"),
            ]
        )  # fmt: skip
        link = f"{settings.base_url}/kalender.ics?{query}"
        webcal = "webcal://" + link.split("://", 1)[1]
        context |= {
            "lat": lat, "lon": lon, "link": link, "webcal": webcal,
            "google": f"https://calendar.google.com/calendar/r?cid={quote(webcal, safe='')}",
            "items": [
                {"item": i, "local": i.at.astimezone(zone)} for i in items[:PREVIEW]
            ],
            "count": len(items),
        }  # fmt: skip
    return render(request, "calendar.html", context, session=session)
