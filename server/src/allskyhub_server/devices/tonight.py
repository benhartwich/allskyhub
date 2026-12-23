"""'Heute Nacht': when the coming night is dark and clear at a camera (roadmap C1).

Cloud forecast from DWD and NOAA (devices/weather.py), fetched per 0.1° cell at most once an
hour; darkness and moon from ``astro``. A dark hour is good when the forecast cloud cover
is below ``CLEAR_BELOW`` and the moon is down or less than ``BRIGHT_MOON`` lit.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from allskyhub_server.devices import astro, satellites
from allskyhub_server.devices.refresh import Refreshing
from allskyhub_server.i18n import tr

MAX_AGE_S = 3600
KEEP_PAST = dt.timedelta(hours=24)
CLEAR_BELOW = 30  # % cloud cover
BRIGHT_MOON = 0.3  # illuminated fraction
DEFAULT_ZONE = "Europe/Berlin"


@dataclass(frozen=True)
class Hour:
    at: dt.datetime  # UTC, start of the hour
    clouds: int  # %
    low: int
    mid: int
    high: int
    rain: int | None  # % probability
    # Wind at 700 hPa (about 3 km, where most clouds drift), for the nowcast (roadmap N4).
    wind_kmh: float | None = None
    wind_from: float | None = None  # degrees, where the wind comes from


class ForecastCache:
    """Per 0.1° cell, at most once an hour; a page never waits long (``refresh``).

    ``fetch`` gives a cell's hours (or None), ``finish`` adds to them on every call what is
    in memory anyway (the wind, or the clouds where ``fetch`` has none)."""

    def __init__(
        self,
        fetch: Callable[[float, float], Awaitable[list[Hour] | None]],
        finish: Callable[[list[Hour], float, float], list[Hour]] | None = None,
    ) -> None:
        self._fetch_cell = fetch
        self._finish = finish
        self._last: dict[tuple[float, float], list[Hour]] = {}
        self._cells: Refreshing[tuple[float, float], list[Hour]] = Refreshing(
            self._fetch, MAX_AGE_S
        )

    async def get(self, lat: float, lon: float) -> list[Hour]:
        key = (round(lat, 1), round(lon, 1))
        hours = await self._cells.get(key) or []
        return self._finish(hours, *key) if self._finish else hours

    async def _fetch(self, key: tuple[float, float]) -> list[Hour] | None:
        """A new forecast starts about now: the hours before it stay from the last one, for
        the night already running (its bars, the dome hint in ``health``)."""
        hours = await self._fetch_cell(*key)
        if not hours:
            return None
        start = hours[0].at
        kept = [h for h in self._last.get(key, []) if start - KEEP_PAST <= h.at < start]
        self._last[key] = [*kept, *hours]
        return self._last[key]


@dataclass(frozen=True)
class NightHour:
    at: dt.datetime  # UTC
    clouds: int | None
    moon_up: bool
    good: bool


@dataclass(frozen=True)
class Tonight:
    zone: ZoneInfo
    night: astro.Night
    hours: list[NightHour]  # the dark hours (dusk to dawn)
    best: tuple[dt.datetime, dt.datetime] | None  # longest good stretch
    summary: str
    passes: list[satellites.Pass] = field(default_factory=list[satellites.Pass])

    def fmt(self, t: dt.datetime | None) -> str:
        """Local "HH:MM" for templates; "–" for none."""
        return "–" if t is None else _clock(t, self.zone)

    @property
    def moon_events(self) -> list[tuple[str, dt.datetime]]:
        """Moonrise and moonset of this night in the order they happen."""
        events = [
            (tr("auf", "rises"), self.night.moonrise),
            (tr("unter", "sets"), self.night.moonset),
        ]
        return sorted(((name, t) for name, t in events if t is not None), key=lambda e: e[1])

    @property
    def moon_phase(self) -> str:
        return moon_phase_name(self.night.moon_illumination, self.night.moon_waxing)


async def for_device(
    cache: ForecastCache,
    status: dict[str, Any] | None,
    now: dt.datetime,
    tles: satellites.TleCache | None = None,
) -> Tonight | None:
    """None while the camera has not reported its location."""
    settings = cast(dict[str, Any], (status or {}).get("settings") or {})
    lat, lon = settings.get("latitude"), settings.get("longitude")
    if not isinstance(lat, int | float) or not isinstance(lon, int | float):
        return None
    zone = zone_for(settings.get("timezone"))
    result = build(now, float(lat), float(lon), zone, await cache.get(float(lat), float(lon)))
    night = result.night
    if tles is not None and night.sunset and night.sunrise:
        # Roadmap C6: passes still ahead tonight (computed off the event loop).
        start = max(night.sunset, now)
        found = await asyncio.to_thread(
            satellites.passes, await tles.get(), float(lat), float(lon), start, night.sunrise
        )
        result = dataclasses.replace(result, passes=found)
    return result


def zone_for(name: object) -> ZoneInfo:
    try:
        return ZoneInfo(name) if isinstance(name, str) and name else ZoneInfo(DEFAULT_ZONE)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(DEFAULT_ZONE)


def _evening_noon(now: dt.datetime, zone: ZoneInfo, lat: float, lon: float) -> dt.datetime:
    """Local noon of the evening whose night is still ahead or running."""
    local = now.astimezone(zone)
    today = dt.datetime.combine(local.date(), dt.time(12), zone)
    yesterday = today - dt.timedelta(days=1)
    night = astro.night_after(yesterday.astimezone(dt.UTC), lat, lon)
    end = night.dawn or night.sunrise
    if end is not None and now < end:
        return yesterday.astimezone(dt.UTC)
    return today.astimezone(dt.UTC)


def night_now(now: dt.datetime, lat: float, lon: float, zone: ZoneInfo) -> astro.Night:
    """The night still ahead or running (sunset, sunrise, …)."""
    return astro.night_after(_evening_noon(now, zone, lat, lon), lat, lon)


def _clock(t: dt.datetime, zone: ZoneInfo) -> str:
    return t.astimezone(zone).strftime("%H:%M")


def build(
    now: dt.datetime, lat: float, lon: float, zone: ZoneInfo, forecast: list[Hour]
) -> Tonight:
    return build_night(_evening_noon(now, zone, lat, lon), now, lat, lon, zone, forecast)


def coming_nights(
    now: dt.datetime, lat: float, lon: float, zone: ZoneInfo, forecast: list[Hour], count: int
) -> list[tuple[dt.date, Tonight]]:
    """Tonight (or the night still running) and the ``count - 1`` after it, each with the
    date of its evening."""
    noon = _evening_noon(now, zone, lat, lon)
    out: list[tuple[dt.date, Tonight]] = []
    for i in range(count):
        evening = noon + dt.timedelta(days=i)
        out.append(
            (evening.astimezone(zone).date(), build_night(evening, now, lat, lon, zone, forecast))
        )
    return out


def build_night(
    noon: dt.datetime,
    now: dt.datetime,
    lat: float,
    lon: float,
    zone: ZoneInfo,
    forecast: list[Hour],
) -> Tonight:
    night = astro.night_after(noon, lat, lon)
    by_hour = {h.at: h for h in forecast}
    hours: list[NightHour] = []
    if night.dusk and night.dawn:
        t = night.dusk.replace(minute=0, second=0)
        while t < night.dawn:
            mid = t + dt.timedelta(minutes=30)
            fc = by_hour.get(t)
            moon_up = astro.moon_altitude(mid, lat, lon) > 0
            bright = moon_up and night.moon_illumination >= BRIGHT_MOON
            good = fc is not None and fc.clouds < CLEAR_BELOW and not bright
            hours.append(NightHour(t, fc.clouds if fc else None, moon_up, good))
            t += dt.timedelta(hours=1)
    best: tuple[dt.datetime, dt.datetime] | None = None
    run_start: dt.datetime | None = None
    for i, h in enumerate([*hours, NightHour(now, None, False, False)]):
        if h.good and run_start is None:
            run_start = h.at
        elif not h.good and run_start is not None:
            end = hours[i - 1].at + dt.timedelta(hours=1)
            if best is None or end - run_start > best[1] - best[0]:
                best = (run_start, end)
            run_start = None
    if best and night.dusk and night.dawn:
        best = (max(best[0], night.dusk), min(best[1], night.dawn))
    return Tonight(zone, night, hours, best, _summary(night, hours, best, zone))


def _summary(
    night: astro.Night,
    hours: list[NightHour],
    best: tuple[dt.datetime, dt.datetime] | None,
    zone: ZoneInfo,
) -> str:
    if night.dusk is None or night.dawn is None:
        return tr(
            "Heute wird es nicht astronomisch dunkel.",
            "It does not get astronomically dark tonight.",
        )
    if not any(h.clouds is not None for h in hours):
        return tr("Keine Wolkenvorhersage verfügbar.", "No cloud forecast available.")
    if best is None:
        if all(h.clouds is None or h.clouds >= CLEAR_BELOW for h in hours):
            return tr("Bewölkt, die ganze Nacht.", "Cloudy all night.")
        return tr("Klare Abschnitte nur bei hellem Mond.", "Clear spells only with a bright moon.")
    start, end = _clock(best[0], zone), _clock(best[1], zone)
    text = tr(
        f"Klar und dunkel von {start} bis {end} Uhr.", f"Clear and dark from {start} to {end}."
    )
    if night.moon_illumination >= BRIGHT_MOON and night.moonset and best[0] >= night.moonset:
        moonset = _clock(night.moonset, zone)
        text += tr(f" Der Mond geht um {moonset} unter.", f" The moon sets at {moonset}.")
    return text


def moon_phase_name(illumination: float, waxing: bool) -> str:
    if illumination < 0.03:
        return tr("Neumond", "new moon")
    if illumination > 0.97:
        return tr("Vollmond", "full moon")
    if 0.4 <= illumination <= 0.6:
        if waxing:
            return tr("zunehmender Halbmond", "first quarter")
        return tr("abnehmender Halbmond", "last quarter")
    if illumination < 0.4:
        return (
            tr("zunehmende Sichel", "waxing crescent")
            if waxing
            else tr("abnehmende Sichel", "waning crescent")
        )
    return (
        tr("zunehmender Mond", "waxing gibbous")
        if waxing
        else tr("abnehmender Mond", "waning gibbous")
    )
