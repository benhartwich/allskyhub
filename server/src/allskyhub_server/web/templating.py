"""Jinja2 environment: static files with content hashes, date filters."""

from __future__ import annotations

import datetime as dt
import hashlib
from collections.abc import Callable
from functools import cache
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

import allskyhub_design
from fastapi.templating import Jinja2Templates
from jinja2 import pass_context
from jinja2.runtime import Context

from allskyhub_server import i18n
from allskyhub_server.devices import public, year_review
from allskyhub_server.devices import radiosondes as radiosondes_module
from allskyhub_server.devices import sky_now as sky_now_module
from allskyhub_server.devices import sky_overlay as overlay
from allskyhub_server.devices.event_text import SHOWER_NAMES, compass

# Event kind → title in the request's language; kept importable from here.
from allskyhub_server.devices.event_text import event_titles as event_titles

TEMPLATE_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"

templates = Jinja2Templates(directory=TEMPLATE_DIR)


# The shared look (packages/design) is served under /static/design/.
DESIGN_DIR = allskyhub_design.static_dir()


def _static_file(path: str) -> Path:
    if path.startswith("design/"):
        return DESIGN_DIR / path.removeprefix("design/")
    return STATIC_DIR / path


@cache
def _static_digest(path: str) -> str:
    return hashlib.sha256(_static_file(path).read_bytes()).hexdigest()[:10]


def asset(path: str) -> str:
    """URL of a static file with its content hash, so browsers never keep an old copy."""
    return f"/static/{path}?v={_static_digest(path)}"


def asset_if_there(path: str) -> str:
    """``asset(path)``, or "" if the hub has no such file (the year review's music is put
    there or left out without a change of code)."""
    return asset(path) if _static_file(path).is_file() else ""


# Until accounts have a time zone setting, times are shown in Central European time.
UI_ZONE = ZoneInfo("Europe/Berlin")


def localtime(value: dt.datetime | None, en: bool = False) -> str:
    if value is None:
        return "–"
    return value.astimezone(UI_ZONE).strftime("%Y-%m-%d %H:%M" if en else "%d.%m.%Y %H:%M")


def age(value: dt.datetime | None, en: bool = False) -> str:
    """Age for status lines: "vor 3 Min." ("3 min ago")."""
    if value is None:
        return "never" if en else "nie"
    seconds = int((dt.datetime.now(dt.UTC) - value).total_seconds())
    if seconds < 60:
        return "just now" if en else "gerade eben"
    if seconds < 3600:
        return f"{seconds // 60} min ago" if en else f"vor {seconds // 60} Min."
    if seconds < 86400:
        return f"{seconds // 3600} h ago" if en else f"vor {seconds // 3600} Std."
    days = seconds // 86400
    return (f"{days} day{'s' if days != 1 else ''} ago") if en else f"vor {days} Tagen"


_WEEKDAYS = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")
WEEKDAYS_EN = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MONTHS_EN = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def day_month(day: dt.date, en: bool = False) -> str:
    """ "07.10." ("7 Oct")."""
    return f"{day.day} {MONTHS_EN[day.month - 1]}" if en else f"{day.day:02d}.{day.month:02d}."


def night_title(night_id: str, en: bool = False) -> str:
    """ "Di 06.10. → Mi 07.10." ("Tue 6 Oct → Wed 7 Oct"): a night spans two dates
    (SPEC §4.5, id = evening)."""
    evening = dt.date(int(night_id[:4]), int(night_id[4:6]), int(night_id[6:8]))
    morning = evening + dt.timedelta(days=1)
    names = WEEKDAYS_EN if en else _WEEKDAYS
    return " → ".join(f"{names[d.weekday()]} {day_month(d, en)}" for d in (evening, morning))


def night_day(night_id: str, en: bool = False) -> str:
    """The evening of a night alone: "06.10." ("6 Oct")."""
    return day_month(dt.date(int(night_id[:4]), int(night_id[4:6]), int(night_id[6:8])), en)


def clock(value: dt.datetime | None) -> str:
    return "–" if value is None else value.astimezone(UI_ZONE).strftime("%H:%M")


def when(value: dt.datetime, en: bool = False) -> str:
    """ "14.10.2026, 22:14" ("2026-10-14, 22:14") in the hub's time zone."""
    return value.astimezone(UI_ZONE).strftime("%Y-%m-%d, %H:%M" if en else "%d.%m.%Y, %H:%M")


def stamp(value: str | dt.datetime | None, en: bool = False) -> str:
    """ "heute 14:02", "gestern 22:10" or "05.11. 14:02" in the hub's time zone; an ISO
    text too (the apps page keeps its times as text)."""
    if not value:
        return ""
    if isinstance(value, str):
        try:
            value = dt.datetime.fromisoformat(value)
        except ValueError:
            return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    local = value.astimezone(UI_ZONE)
    today = dt.datetime.now(UI_ZONE).date()
    day = local.date()
    if day == today:
        return f"{'today' if en else 'heute'} {local:%H:%M}"
    if day == today - dt.timedelta(days=1):
        return f"{'yesterday' if en else 'gestern'} {local:%H:%M}"
    return f"{day_month(day, en)} {local:%H:%M}"


def mmss(seconds: float | None) -> str:
    if seconds is None:
        return "–"
    s = round(seconds)
    return f"{s // 60}:{s % 60:02d}"


def filesize(size: int, en: bool = False) -> str:
    if size >= 1024 * 1024:
        text = f"{size / (1024 * 1024):.1f} MB"
        return text if en else text.replace(".", ",")
    return f"{-(-size // 1024)} KB"


def num1(value: float, en: bool = False) -> str:
    """One decimal, "3,5" ("3.5")."""
    return f"{value:.1f}" if en else f"{value:.1f}".replace(".", ",")


def kept_shower(name: str, en: bool = False) -> str:
    """A shower as the statistics keep it (``NightStat.showers``: German names)."""
    if not en:
        return name
    return next((k for k, german in SHOWER_NAMES.items() if german == name), name)


def _by_page_language(
    function: Callable[..., str],
) -> Callable[..., str]:
    """The filter in the page's language (``en`` from web/render.py)."""

    @pass_context
    def filtered(context: Context, value: Any, *args: Any) -> str:
        return function(value, *args, en=bool(context.get("en")))

    return filtered


@pass_context
def sky_overlay(context: Context, device: Any, exact: bool = True) -> Any:
    """Roadmap H1: constellations for the device's latest image, None without a lens;
    IAU names on a page in English. ``exact`` False on public pages (public.drawn_status)."""
    if device.latest_image_at is None:
        return None
    at = overlay.image_time(device.last_frame, device.latest_image_at)
    status = device.last_status if exact else public.drawn_status(device)
    found = overlay.build(status, at)
    return overlay.in_english(found) if found is not None and context.get("en") else found


@pass_context
def telescope_marker(context: Context, device: Any) -> Any:
    """Roadmap R5: where the telescope points on the latest image, None without one. Only
    on the camera page (owner and members), never on public pages."""
    if device.latest_image_at is None:
        return None
    at = overlay.image_time(device.last_frame, device.latest_image_at)
    return overlay.telescope(device.last_status, at, english=bool(context.get("en")))


def air_overlay(device: Any) -> Any:
    """Roadmap H3: aircraft over the device's latest image, None without a lens."""
    from allskyhub_server.devices import aircraft

    if device.latest_image_at is None or aircraft.current is None:
        return None
    at = overlay.image_time(device.last_frame, device.latest_image_at)
    return overlay.build_aircraft(device.last_status, at, aircraft.current.tracks, device.id)


def sky_now(device: Any) -> Any:
    """Drafts 2 and 4: the sky tiles of the camera page, None before the first measurement."""
    return sky_now_module.sky_now(device.last_status)


def orientation_badge(device: Any) -> Any:
    """Draft 2: how well the camera knows its orientation, None before the first solve."""
    return sky_now_module.orientation(device.last_status)


def flat_line(device: Any) -> Any:
    """SPEC §4.10: the flat in use, under the orientation line; None from older agents."""
    return sky_now_module.flat(device.last_status)


@pass_context
def sky_layers(context: Context, device: Any, satellites: bool = True) -> Any:
    """Draft 1: stars, grid, moon and planets, satellites over the latest image; None
    without a lens. Satellites only once their elements are loaded (live_fragment), and
    never on public pages: a satellite's place in the sky moves about 1.4° per 10 km of
    the observer's, so its marks and trails would give the exact place away."""
    from allskyhub_server.devices import bright_satellites, radiosondes
    from allskyhub_server.devices import sky_layers as layers

    if device.latest_image_at is None:
        return None
    at = overlay.image_time(device.last_frame, device.latest_image_at)
    current = bright_satellites.current
    catalogue = current.loaded() if satellites and current else None
    # Draft B: weather balloons, for the same reason only where satellites are shown.
    where = bright_satellites.location(device.last_status)
    sondes = radiosondes.current
    balloons = sondes.near(*where) if satellites and sondes and where else None
    status = device.last_status if satellites else public.drawn_status(device)
    found = layers.build(status, at, catalogue, balloons)
    return layers.in_english(found) if found is not None and context.get("en") else found


# SPEC §7.11 status.heater reasons.
HEATER_REASONS = {
    "off": "aus", "on": "an (dauernd)", "dew": "an: Taugefahr", "humidity": "an: hohe Luftfeuchte",
    "night": "an: Nacht (ohne Sensor)", "too_warm": "aus: zu warm",
    "rain": "an: Regen (trocknet die Kuppel)",
}  # fmt: skip
HEATER_REASONS_EN = {
    "off": "off", "on": "on (always)", "dew": "on: risk of dew", "humidity": "on: high humidity",
    "night": "on: night (no sensor)", "too_warm": "off: too warm",
    "rain": "on: rain (drying the dome)",
}  # fmt: skip


def heater_text(heater: object) -> str:
    if not isinstance(heater, dict):
        return ""
    h = cast(dict[str, Any], heater)
    reason = h.get("reason")
    reasons = HEATER_REASONS_EN if i18n.english() else HEATER_REASONS
    text = reasons.get(reason) if isinstance(reason, str) else None
    return text or (i18n.tr("an", "on") if h.get("on") else i18n.tr("aus", "off"))


@pass_context
def t(context: Context, de: str, en: str) -> str:
    """German or English by the page's language (``en`` from web/render.py, web/lang.py):
    ``{{ t('Anmelden', 'Sign in') }}`` on the pages that have both."""
    return en if context.get("en") else de


@pass_context
def coords(context: Context, lat: float, lon: float, digits: int = 1) -> str:
    """ "33,5° S, 151,2° O" ("33.5° S, 151.2° E"): the hemisphere letter carries the sign
    (2026-11-24: south and west showed a minus before the S or W, and the owner's page
    always N and O)."""
    en = bool(context.get("en"))

    def part(value: float, plus: str, minus: str) -> str:
        number = f"{abs(value):.{digits}f}"
        return f"{number if en else number.replace('.', ',')}° {plus if value >= 0 else minus}"

    return f"{part(lat, 'N', 'S')}, {part(lon, 'E' if en else 'O', 'W')}"


MINUS, PRIME = "\u2212", "\u2032"


def ra_hms(deg: float) -> str:
    """Roadmap R5: right ascension as "05h 35m 17s"."""
    total = round(deg % 360.0 / 15.0 * 3600) % 86400
    return f"{total // 3600:02d}h {total // 60 % 60:02d}m {total % 60:02d}s"


def dec_dms(deg: float) -> str:
    """Roadmap R5: declination as "-05° 23'" (to the arc minute, with a real minus sign
    and prime)."""
    minutes = round(abs(deg) * 60)
    sign = MINUS if deg < 0 and minutes else "+"
    return f"{sign}{minutes // 60:02d}° {minutes % 60:02d}{PRIME}"


cast(dict[str, Any], templates.env.globals)["t"] = t
cast(dict[str, Any], templates.env.globals)["coords"] = coords
cast(dict[str, Any], templates.env.globals)["asset"] = asset
cast(dict[str, Any], templates.env.globals)["asset_if_there"] = asset_if_there
# The app in the stores (Benjamin, 2026-10-28; iOS released 2026-11-07).
PLAY_STORE_URL = "https://play.google.com/store/apps/details?id=org.allskyhub.app"
APP_STORE_ID = "6826841463"
APP_STORE_URL = f"https://apps.apple.com/app/id{APP_STORE_ID}"
cast(dict[str, Any], templates.env.globals)["play_store_url"] = PLAY_STORE_URL
cast(dict[str, Any], templates.env.globals)["app_store_url"] = APP_STORE_URL
cast(dict[str, Any], templates.env.globals)["app_store_id"] = APP_STORE_ID
cast(dict[str, Any], templates.env.globals)["heater_text"] = heater_text
cast(dict[str, Any], templates.env.globals)["air_overlay"] = air_overlay
cast(dict[str, Any], templates.env.globals)["telescope_marker"] = telescope_marker
cast(dict[str, Any], templates.env.globals)["sky_overlay"] = sky_overlay
cast(dict[str, Any], templates.env.globals)["sky_layers"] = sky_layers
cast(dict[str, Any], templates.env.globals)["balloon_credit"] = radiosondes_module.CREDIT
cast(dict[str, Any], templates.env.globals)["sky_now"] = sky_now
cast(dict[str, Any], templates.env.globals)["orientation_badge"] = orientation_badge
cast(dict[str, Any], templates.env.globals)["flat_line"] = flat_line


def review_year() -> int | None:
    """The year in review that pages point to now (15 December to 31 January)."""
    return year_review.linked_year(dt.datetime.now(UI_ZONE).date())


def review_visible(year: int) -> bool:
    return year_review.visible(year, dt.datetime.now(UI_ZONE).date())


cast(dict[str, Any], templates.env.globals)["review_year"] = review_year
cast(dict[str, Any], templates.env.globals)["review_visible"] = review_visible
cast(dict[str, Any], templates.env.globals)["review_min_nights"] = year_review.MIN_NIGHTS
_filters = cast(dict[str, Any], templates.env.filters)
_filters["age"] = _by_page_language(age)
_filters["night_title"] = _by_page_language(night_title)
_filters["night_day"] = _by_page_language(night_day)
_filters["clock"] = clock
_filters["when"] = _by_page_language(when)
_filters["stamp"] = _by_page_language(stamp)
_filters["compass"] = _by_page_language(compass)
_filters["mmss"] = mmss
_filters["ra_hms"] = ra_hms
_filters["dec_dms"] = dec_dms
_filters["filesize"] = _by_page_language(filesize)
_filters["num1"] = _by_page_language(num1)
_filters["shower"] = _by_page_language(kept_shower)
_filters["localtime"] = _by_page_language(localtime)
