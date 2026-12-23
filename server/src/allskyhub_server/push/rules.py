"""Notifications under conditions of one's own (roadmap N12; Benjamin, 2026-12-23).

A rule belongs to one camera and speaks either in the evening, from the forecast ("tell me
when it will be clear for two hours without a bright moon and M31 above 40°"), or at once,
when the camera itself has measured it for a while. Once a night at most (notify.py).

Pure: what fits, how a rule reads, and which of the past nights it would have fitted, from
the camera's measurements. Past forecasts are not kept, so an evening rule is judged by
what the night really was.
"""

from __future__ import annotations

import bisect
import datetime as dt
import statistics
from dataclasses import dataclass
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, field_validator, model_validator

from allskyhub_server.devices import astro
from allskyhub_server.devices.tonight import BRIGHT_MOON, CLEAR_BELOW
from allskyhub_sky import alt_az, precess, sidereal_deg
from allskyhub_sky.astro import moon_altitude, moon_illumination, sun_altitude
from allskyhub_sky.objects import catalogue, radec

MAX_RULES = 10
NIGHTS = 30
# "At once": the measurements of this long must all agree, up to now.
WINDOW = dt.timedelta(minutes=25)
SPAN = dt.timedelta(minutes=15)
FRESH = dt.timedelta(minutes=10)
MIN_SAMPLES = 3
DARK_SUN = -12.0
HOUR = dt.timedelta(hours=1)


class Spec(BaseModel):
    """``notify_rule.spec``."""

    when: Literal["evening", "now"]
    clear: bool = True
    hours: int = Field(default=2, ge=1, le=10)  # in a row; evening only
    no_moon: bool = False
    object: str | None = Field(default=None, max_length=16)  # a catalogue key
    altitude: int = Field(default=30, ge=15, le=85)
    sqm: float | None = Field(default=None, ge=17, le=22.5)  # measured: at once only

    @field_validator("object")
    @classmethod
    def _known(cls, value: str | None) -> str | None:
        if value is not None and value not in {o.key for o in catalogue()}:
            raise ValueError("unknown object")
        return value

    @model_validator(mode="after")
    def _some_condition(self) -> Spec:
        if self.when == "evening":
            self.sqm = None
        if not (self.clear or self.no_moon or self.object or self.sqm is not None):
            raise ValueError("no condition")
        return self


@dataclass(frozen=True)
class Preset:
    key: str
    de: str
    en: str
    spec: Spec


PRESETS = (
    Preset("objekt", "Ein Objekt steht gut", "An object stands well",
           Spec(when="evening", hours=2, no_moon=True, object="M42", altitude=30)),
    Preset("foto", "Fotonacht", "Night for photos", Spec(when="evening", hours=3, no_moon=True)),
    Preset("klart", "Es klart auf", "It clears up", Spec(when="now")),
    Preset("dunkel", "Besonders dunkel", "Very dark", Spec(when="now", no_moon=True, sqm=21.0)),
)  # fmt: skip


def object_name(key: str, en: bool) -> str:
    return next((o.label for o in catalogue(english=en) if o.key == key), key)


def number(value: float, en: bool) -> str:
    return f"{value:.1f}" if en else f"{value:.1f}".replace(".", ",")


def sentence(spec: Spec, en: bool) -> str:
    """The rule as one sentence."""
    parts: list[str] = []
    evening = spec.when == "evening"
    if spec.clear and evening:
        if en:
            parts.append(f"it will be clear for {spec.hours} hour{'s' * (spec.hours > 1)} or more")
        else:
            span = "eine Stunde" if spec.hours == 1 else f"{spec.hours} Stunden"
            parts.append(f"es mindestens {span} am Stück klar wird")
    elif spec.clear:
        parts.append("it is clear" if en else "es klar ist")
    if spec.no_moon:
        parts.append("no bright moon interferes" if en else "kein heller Mond stört")
    if spec.object:
        name = object_name(spec.object, en)
        parts.append(
            f"{name} is above {spec.altitude}°" if en else f"{name} über {spec.altitude}° steht"
        )
    if spec.sqm is not None:
        value = number(spec.sqm, en)
        parts.append(
            f"the sky is darker than {value} mag"
            if en
            else f"der Himmel dunkler als {value} mag ist"
        )
    last = parts.pop()
    joined = f"{', '.join(parts)} {'and' if en else 'und'} {last}" if parts else last
    if en:
        return f"{'Tell me in the evening' if evening else 'Tell me at once'} when {joined}."
    return f"{'Sag mir abends Bescheid' if evening else 'Melde dich sofort'}, wenn {joined}."


def altitude(key: str, at: dt.datetime, lat: float, lon: float) -> float:
    found = radec(key, at)
    if found is None:
        return -90.0
    return alt_az(*precess(*found, at), sidereal_deg(at, lon), lat)[0]


def _sky_fits(spec: Spec, at: dt.datetime, lat: float, lon: float) -> bool:
    """Moon and object at the time: they need no measurement."""
    if (
        spec.no_moon
        and moon_illumination(at) >= BRIGHT_MOON
        and moon_altitude(at, lat, lon) > 0
    ):  # fmt: skip
        return False
    return spec.object is None or altitude(spec.object, at, lat, lon) >= spec.altitude


def evening_window(
    spec: Spec, hours: list[tuple[dt.datetime, float | None]], lat: float, lon: float
) -> tuple[dt.datetime, dt.datetime] | None:
    """The longest fitting stretch of the night's dark hours (start, % clouds), or None when
    it is too short."""
    best: tuple[dt.datetime, dt.datetime] | None = None
    start: dt.datetime | None = None
    for at, clouds in hours:
        clear = not spec.clear or (clouds is not None and clouds < CLEAR_BELOW)
        if not clear or not _sky_fits(spec, at + HOUR / 2, lat, lon):
            start = None
            continue
        start = start or at
        if best is None or at + HOUR - start > best[1] - best[0]:
            best = (start, at + HOUR)
    need = HOUR * (spec.hours if spec.clear else 1)
    return best if best and best[1] - best[0] >= need else None


@dataclass(frozen=True)
class Sample:
    at: dt.datetime
    clouds: float | None  # 0..1
    sqm: float | None


def fits_now(spec: Spec, samples: list[Sample], now: dt.datetime, lat: float, lon: float) -> bool:
    """The camera's measurements up to ``now`` (oldest first) have all agreed for a while,
    in the dark."""
    recent = [s for s in samples if now - WINDOW <= s.at <= now]
    if (
        len(recent) < MIN_SAMPLES
        or now - recent[-1].at > FRESH
        or recent[-1].at - recent[0].at < SPAN
    ):
        return False
    if spec.clear and any(s.clouds is None or s.clouds * 100 >= CLEAR_BELOW for s in recent):
        return False
    if spec.sqm is not None:
        values = [s.sqm for s in recent if s.sqm is not None]
        if len(values) < MIN_SAMPLES or statistics.median(values) < spec.sqm:
            return False
    return sun_altitude(now, lat, lon) < DARK_SUN and _sky_fits(spec, now, lat, lon)


@dataclass(frozen=True)
class PastNight:
    night_id: str
    state: Literal["fits", "clear", "cloudy", "unknown"]

    @property
    def day(self) -> str:
        return f"{self.night_id[6:8]}.{self.night_id[4:6]}."


def history(
    spec: Spec,
    samples: dict[str, list[Sample]],
    today: dt.date,
    lat: float,
    lon: float,
    zone: ZoneInfo,
) -> list[PastNight]:
    """The last ``NIGHTS`` nights, oldest first: would the rule have fitted?"""
    out: list[PastNight] = []
    for back in range(NIGHTS, 0, -1):
        day = today - dt.timedelta(days=back)
        night_id = f"{day:%Y%m%d}"
        rows = samples.get(night_id, [])
        noon = dt.datetime.combine(day, dt.time(12), zone).astimezone(dt.UTC)
        night = astro.night_after(noon, lat, lon)
        hours = _measured_hours(rows, night)
        if not any(c is not None for _, c in hours):
            out.append(PastNight(night_id, "unknown"))
            continue
        if spec.when == "evening":
            fits = evening_window(spec, hours, lat, lon) is not None
        else:
            fits = _fitted_once(spec, rows, lat, lon)
        clear = any(c is not None and c < CLEAR_BELOW for _, c in hours)
        out.append(PastNight(night_id, "fits" if fits else "clear" if clear else "cloudy"))
    return out


def _measured_hours(
    rows: list[Sample], night: astro.Night
) -> list[tuple[dt.datetime, float | None]]:
    """The dark hours with the median of the measured cloud cover (%)."""
    if night.dusk is None or night.dawn is None:
        return []
    covers: dict[dt.datetime, list[float]] = {}
    for s in rows:
        if s.clouds is not None:
            hour = s.at.astimezone(dt.UTC).replace(minute=0, second=0, microsecond=0)
            covers.setdefault(hour, []).append(s.clouds * 100)
    hours: list[tuple[dt.datetime, float | None]] = []
    at = night.dusk.replace(minute=0, second=0, microsecond=0)
    while at < night.dawn:
        found = covers.get(at)
        hours.append((at, statistics.median(found) if found else None))
        at += HOUR
    return hours


def _fitted_once(spec: Spec, rows: list[Sample], lat: float, lon: float) -> bool:
    """As the hub would have looked, every ten minutes."""
    if not rows:
        return False
    times = [s.at for s in rows]
    at = times[0] + SPAN
    while at <= times[-1] + FRESH:
        first = bisect.bisect_left(times, at - WINDOW)
        if fits_now(spec, rows[first : bisect.bisect_right(times, at)], at, lat, lon):
            return True
        at += dt.timedelta(minutes=10)
    return False
