"""Read API for other apps (Benjamin, 2026-11-28): what another app's *server* may read of
one camera, e.g. bortle, the owner's astrophotography cockpit. Read-only: nothing here can
change the camera.

Keys
----
The owner makes a key on the camera page ("Für andere Apps freigeben", web/routes_cameras.py),
with a label such as "bortle". It is shown once, as ``ahr_`` + 43 characters; the hub keeps
only its SHA-256 (models.ReadKey). A camera may have several keys; each can be revoked on
its own. A key works only while its creator still owns the camera and is gone when the
camera is removed or unpaired.

Every request carries ``Authorization: Bearer ahr_…``. Nothing else is accepted, and never
a key in the address: a request whose query holds a value starting with ``ahr_`` is
refused even with a good header (addresses end up in logs).

Errors are JSON with a stable ``error``:

- 401 ``{"error": "missing_key"}``: no ``Authorization: Bearer ahr_…`` header.
- 401 ``{"error": "invalid_key"}``: unknown or revoked key, or the camera is no longer the
  creator's.
- 401 ``{"error": "key_in_query"}``: a key in the query string.
- 429 ``{"error": "too_often"}`` with ``Retry-After`` (seconds): more than 60 requests a
  minute or 1500 an hour per key (``ratelimit.READ_PER_KEY``: /now once a minute plus
  images and targets fits easily), or more than 30 wrong keys in 15 minutes from one
  address (``READ_AUTH_PER_IP``).
- 400 ``{"error": "invalid_position"}`` (/target): ``ra`` not in 0..360 or ``dec`` not in
  -90..90 (degrees, J2000).
- 404 ``{"error": "no_image"}`` (/image.jpg): the camera has sent no image yet.
- 409 ``{"error": "no_location"}`` (/target): the camera does not know its place yet.

Endpoints (prefix ``/api/v1/read``)
-----------------------------------
``GET /now`` (``Cache-Control: no-store``): the camera now. Every value is null when the
camera has not measured it, or when the measurement is older than 20 minutes
(``FRESH``); nothing is estimated. Times are ISO 8601 UTC::

    {
      "name": "Gartensternwarte",
      "online": true,
      "last_seen_at": "2026-11-28T21:40:05Z",
      "image_url": "https://allskyhub.org/api/v1/read/image.jpg",
      "image_at": "2026-11-28T21:39:50Z",
      "image_age_s": 15,
      "sky_at": "2026-11-28T21:39:20Z",
      "cloud_cover": 0.12,
      "cloud_map": [0.0, 0.1, null, ...24 values...],
      "cloud_map_layout": {"cells": 24, "bands_deg": [[15, 40], [40, 65], [65, 90]],
                           "sectors": 8, "sector_width_deg": 45,
                           "sector_centres_deg": [0, 45, 90, 135, 180, 225, 270, 315],
                           "index": "8*band + sector", "sector_0": "north, clockwise", ...},
      "cloud_trend": [{"at": "2026-11-28T21:10:20Z", "cloud_cover": 0.3}, ...],
      "sqm_mag": 20.8,
      "allsky_star_hfr_px": 1.9,
      "environment": {"at": "...", "temperature_c": 3.2, "humidity_pct": 81.0,
                      "dewpoint_c": 0.2, "pressure_hpa": 1012.0},
      "lightning": {"events_30min": 0, "last_event_at": null, "sensor_strikes_30min": null,
                    "sensor_nearest_km": null, "sensor_last_strike_at": null}
    }

- ``image_url`` needs the same Bearer key; it is not public. Fetch it server-side and
  proxy it.
- ``cloud_cover`` 0..1: at night from the stars of the upper sky, by day from the sky's
  colour (SPEC §6.3 ``status.sky.cloud_cover``).
- ``cloud_map`` (SPEC §6.3 ``status.sky.cloud_map``): null by day and without a trusted
  clock and orientation, else 24 values 0..1 or null (cell not judgeable). Index =
  8·band + sector. Bands from the horizon up: 0 = altitude 15°..40°, 1 = 40°..65°,
  2 = 65°..90°. Sector k (0..7) is centred on azimuth k·45° and covers
  k·45° - 22.5° .. k·45° + 22.5°; azimuth on the horizon from north (0°) clockwise over
  east (90°), altitude above the horizon. This is the sky, not the picture: it does not
  depend on how the camera is turned or whether its image is mirrored. A direction on a
  limit belongs to the higher band or sector; below 15° belongs to no cell.
  ``cloud_map_layout`` says the same in fields.
- ``cloud_trend``: the camera's cloud cover of the last 30 minutes, oldest first.
- ``sqm_mag``: sky brightness in mag/arcsec², approximate, only at astronomical night.
- ``allsky_star_hfr_px``: the median half-flux radius in pixels of the stars in the
  all-sky camera's zenith (SPEC §6.3 ``hfr``). It is the all-sky camera's star size, a hint
  for transparency and seeing or a fogging dome; it is NOT the telescope's HFR and not
  comparable to it.
- ``environment``: the camera's weather sensor (SPEC §7.11), null without one.
- ``lightning``: lightning the camera saw in the last 30 minutes (``lightning`` events,
  SPEC §6.4, without false positives), and its lightning sensor's counts (SPEC §7.12) when
  it has one.

``GET /image.jpg`` (``Cache-Control: private, max-age=60``; at most 3 a minute and 120 an
hour per camera, ``ratelimit.READ_IMAGE_PER_CAMERA``, as a full image is up to 8 MB): the
latest picture, full size
if the hub has it, else the thumbnail.

``GET /target?ra=<deg>&dec=<deg>`` (``Cache-Control: no-store``): "Ziel frei?" (roadmap H4,
devices/target.py) for a position given in J2000 (epoch 2000.0, ICRS-like), **right
ascension in degrees 0..360, not hours**, declination in degrees -90..90. Not JNow: the hub
precesses to the date itself, so a mount's JNow coordinates would be off by that amount
(about 0.3° in 2026); convert them to J2000 first. It answers where the position stands now
and in each of the next 12 hours, how dark it is, the moon, the forecast cloud cover per
hour (%, DWD or NOAA) and the cloud cover the camera sees now in that direction (its
``cloud_map`` cell, else the whole sky). ``verdict``: ``clear``, ``partly``, ``cloudy``,
``low`` (below 20°) or ``bright`` (sun above -12°).
"""

from __future__ import annotations

import datetime as dt
import math
from pathlib import Path
from typing import Annotated, Any, Literal, cast
from urllib.parse import unquote_plus

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel
from sqlalchemy import func, select

from allskyhub_protocol import FrameVariant
from allskyhub_server.auth import ratelimit
from allskyhub_server.auth.tokens import hash_token
from allskyhub_server.devices import events, queries, target
from allskyhub_server.devices.connections import ConnectionRegistry
from allskyhub_server.devices.images import ImageStore
from allskyhub_server.devices.tonight import ForecastCache, Hour
from allskyhub_server.models import Device, EventRecord, ReadKey, SkySample, User
from allskyhub_server.web.deps import DbSession, client_ip
from allskyhub_sky.astro import moon_altitude, moon_illumination, moon_radec, sun_altitude

router = APIRouter(prefix="/api/v1/read")

PREFIX = "ahr_"
FRESH = dt.timedelta(minutes=20)  # like devices/target.NOW_FRESH
TREND = dt.timedelta(minutes=30)
LIGHTNING = dt.timedelta(minutes=30)
TOUCH = dt.timedelta(minutes=1)  # last_used_at is written at most this often
NO_STORE = {"Cache-Control": "no-store"}


class ReadError(Exception):
    """An answer with ``{"error": code}`` (app.py turns it into JSON)."""

    def __init__(self, status: int, code: str, retry_after: int | None = None) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.retry_after = retry_after


def error_response(exc: ReadError) -> JSONResponse:
    headers = {"Cache-Control": "no-store"}
    if exc.status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    if exc.retry_after:
        headers["Retry-After"] = str(exc.retry_after)
    return JSONResponse({"error": exc.code}, status_code=exc.status, headers=headers)


def _ip_key(request: Request) -> str:
    return f"read-auth:{client_ip(request, request.app.state.settings)}"


async def _wrong_key(request: Request, code: str) -> ReadError:
    try:
        await ratelimit.hit(request.app.state.engine, _ip_key(request), ratelimit.READ_AUTH_PER_IP)
    except ratelimit.RateLimitedError as exc:
        return ReadError(429, "too_often", exc.retry_after)
    return ReadError(401, code)


async def _camera(request: Request, db: DbSession) -> Device:
    """The camera of the request's key, counted against the key's limit."""
    # The whole raw query, every name and value (review of #542: query_params.values() gives
    # only the last value per name, so ?x=ahr_…&x=1 slipped through).
    if PREFIX in unquote_plus(request.url.query):
        raise ReadError(401, "key_in_query")
    engine = request.app.state.engine
    retry = await ratelimit.blocked(engine, _ip_key(request), ratelimit.READ_AUTH_PER_IP)
    if retry:
        raise ReadError(429, "too_often", retry)
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    value = value.strip()
    if scheme.lower() != "bearer" or not value.startswith(PREFIX):
        raise ReadError(401, "missing_key")
    token = value.removeprefix(PREFIX)
    row = (
        await db.execute(
            select(ReadKey, User)
            .join(User, User.id == ReadKey.user_id)
            .where(ReadKey.token_hash == hash_token(token))
        )
    ).one_or_none()
    if row is None or not row[1].is_active:
        raise await _wrong_key(request, "invalid_key")
    key, user = row
    device = await queries.owned_one(db, user.id, key.device_id)
    if device is None or device.kind == "station":
        raise await _wrong_key(request, "invalid_key")
    try:
        await ratelimit.hit(engine, f"read:{key.token_hash.hex()}", ratelimit.READ_PER_KEY)
    except ratelimit.RateLimitedError as exc:
        raise ReadError(429, "too_often", exc.retry_after) from None
    now = dt.datetime.now(dt.UTC)
    if key.last_used_at is None or now - key.last_used_at >= TOUCH:
        key.last_used_at = now
        await db.commit()
    return device


ReadCamera = Annotated[Device, Depends(_camera)]


# /now


class CloudMapLayout(BaseModel):
    """SPEC §6.3 ``status.sky.cloud_map``, so clients need not hard-code it."""

    cells: int = target.MAP_CELLS
    bands_deg: list[tuple[float, float]] = [(15.0, 40.0), (40.0, 65.0), (65.0, 90.0)]
    sectors: int = 8
    sector_width_deg: float = 45.0
    sector_centres_deg: list[float] = [k * 45.0 for k in range(8)]
    index: str = "8*band + sector"
    sector_0: str = "north, clockwise"
    azimuth: str = (
        "horizon-based: 0 = north, 90 = east, clockwise; sector k covers "
        "k*45-22.5 .. k*45+22.5 degrees; independent of the image's orientation"
    )
    altitude: str = "degrees above the horizon; band b covers bands_deg[b]; below 15 is in no cell"
    limits: str = "a direction on a limit belongs to the higher band or sector"
    values: str = "cloud cover 0..1, null where the camera could not judge the cell"


class TrendPoint(BaseModel):
    at: dt.datetime
    cloud_cover: float


class Environment(BaseModel):
    """The camera's weather sensor (SPEC §7.11)."""

    at: dt.datetime
    temperature_c: float | None
    humidity_pct: float | None
    dewpoint_c: float | None
    pressure_hpa: float | None


class Lightning(BaseModel):
    # ``lightning`` events (flashes the camera saw, SPEC §6.4) in the last 30 minutes.
    events_30min: int
    last_event_at: dt.datetime | None
    # The camera's lightning sensor (SPEC §7.12), null without one.
    sensor_strikes_30min: int | None
    sensor_nearest_km: float | None
    sensor_last_strike_at: dt.datetime | None


class Now(BaseModel):
    name: str
    online: bool
    last_seen_at: dt.datetime | None
    # Needs the same ``Authorization: Bearer ahr_…``; not a public address.
    image_url: str
    image_at: dt.datetime | None
    image_age_s: int | None
    # When the sky values below were measured (also when they are too old to be given).
    sky_at: dt.datetime | None
    cloud_cover: float | None
    cloud_map: list[float | None] | None
    cloud_map_layout: CloudMapLayout
    cloud_trend: list[TrendPoint]
    sqm_mag: float | None
    # The ALL-SKY camera's star size in its zenith (half-flux radius, px): a transparency
    # hint, not the telescope's HFR.
    allsky_star_hfr_px: float | None
    environment: Environment | None
    lightning: Lightning


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _time(value: object) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        found = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    return found if found.tzinfo is not None else found.replace(tzinfo=dt.UTC)


def _section(status: dict[str, Any], name: str) -> dict[str, Any]:
    found = status.get(name)
    return cast(dict[str, Any], found) if isinstance(found, dict) else {}


def _fresh(at: dt.datetime | None, now: dt.datetime) -> bool:
    return at is not None and now - at <= FRESH


def _cloud_map(raw: object) -> list[float | None] | None:
    if not isinstance(raw, list) or len(cast(list[object], raw)) != target.MAP_CELLS:
        return None
    out: list[float | None] = []
    for v in cast(list[object], raw):
        number = _number(v)
        out.append(number if number is not None and 0 <= number <= 1 else None)
    return out


def _latest_image(store: ImageStore, device: Device) -> tuple[Path, dt.datetime | None] | None:
    full = store.path(device.id, FrameVariant.FULL)
    if full.is_file():
        return full, device.latest_image_at
    thumb = store.path(device.id, FrameVariant.THUMB)
    if thumb.is_file():
        return thumb, device.latest_thumb_at
    return None


def _environment(status: dict[str, Any], now: dt.datetime) -> Environment | None:
    env = _section(status, "env")
    at = _time(env.get("at"))
    if not env or env.get("error") or at is None or not _fresh(at, now):
        return None
    return Environment(
        at=at,
        temperature_c=_number(env.get("temperature_c")),
        humidity_pct=_number(env.get("humidity_pct")),
        dewpoint_c=_number(env.get("dewpoint_c")),
        pressure_hpa=_number(env.get("pressure_hpa")),
    )


async def _lightning(
    db: DbSession, device: Device, status: dict[str, Any], now: dt.datetime
) -> Lightning:
    count, last = (
        await db.execute(
            select(func.count(), func.max(EventRecord.start)).where(
                EventRecord.device_id == device.id,
                EventRecord.kind == "lightning",
                EventRecord.start >= now - LIGHTNING,
                events.counted(),
            )
        )
    ).one()
    sensor = _section(status, "lightning_sensor")
    usable = bool(sensor) and not sensor.get("error") and _fresh(_time(sensor.get("at")), now)
    strikes = _number(sensor.get("strikes_30min")) if usable else None
    return Lightning(
        events_30min=int(count),
        last_event_at=last,
        sensor_strikes_30min=int(strikes) if strikes is not None else None,
        sensor_nearest_km=_number(sensor.get("nearest_km")) if usable else None,
        sensor_last_strike_at=_time(sensor.get("last_strike_at")) if usable else None,
    )


@router.get("/now")
async def now_state(request: Request, db: DbSession, device: ReadCamera) -> JSONResponse:
    now = dt.datetime.now(dt.UTC)
    status: dict[str, Any] = device.last_status or {}
    sky = _section(status, "sky")
    sky_at = _time(sky.get("at"))
    fresh = _fresh(sky_at, now)
    registry: ConnectionRegistry = request.app.state.connections
    latest = _latest_image(request.app.state.images, device)
    image_at = latest[1] if latest else None
    trend = (
        await db.execute(
            select(SkySample.at, SkySample.cloud_cover)
            .where(
                SkySample.device_id == device.id,
                SkySample.at >= now - TREND,
                SkySample.cloud_cover.is_not(None),
            )
            .order_by(SkySample.at)
        )
    ).all()
    cover = _number(sky.get("cloud_cover")) if fresh else None
    base = request.app.state.settings.base_url.rstrip("/")
    body = Now(
        name=device.name or "Allsky camera",
        online=registry.is_online(device.id),
        last_seen_at=device.last_seen_at,
        image_url=f"{base}{router.prefix}/image.jpg",
        image_at=image_at,
        image_age_s=max(0, int((now - image_at).total_seconds())) if image_at else None,
        sky_at=sky_at,
        cloud_cover=cover if cover is not None and 0 <= cover <= 1 else None,
        cloud_map=_cloud_map(sky.get("cloud_map")) if fresh else None,
        cloud_map_layout=CloudMapLayout(),
        cloud_trend=[TrendPoint(at=at, cloud_cover=c) for at, c in trend if c is not None],
        sqm_mag=_number(sky.get("sqm_mag")) if fresh else None,
        allsky_star_hfr_px=_number(sky.get("hfr")) if fresh else None,
        environment=_environment(status, now),
        lightning=await _lightning(db, device, status, now),
    )
    return JSONResponse(body.model_dump(mode="json"), headers=NO_STORE)


# /image.jpg


@router.get("/image.jpg")
async def image(request: Request, device: ReadCamera) -> Response:
    # A full image is up to 8 MB: its own small limit (review of #542), max-age is 60 s.
    try:
        await ratelimit.hit(
            request.app.state.engine, f"read-image:{device.id}", ratelimit.READ_IMAGE_PER_CAMERA
        )
    except ratelimit.RateLimitedError as exc:
        raise ReadError(429, "too_often", exc.retry_after) from None
    latest = _latest_image(request.app.state.images, device)
    if latest is None:
        raise ReadError(404, "no_image")
    return FileResponse(
        latest[0], media_type="image/jpeg", headers={"Cache-Control": "private, max-age=60"}
    )


# /target

Darkness = Literal["day", "civil", "nautical", "astronomical", "night"]


def darkness(sun_alt: float) -> Darkness:
    """Twilight by the sun's altitude: below -18° it is night."""
    if sun_alt > -0.833:
        return "day"
    if sun_alt > -6:
        return "civil"
    if sun_alt > -12:
        return "nautical"
    return "astronomical" if sun_alt > -18 else "night"


class Moon(BaseModel):
    illumination: float  # 0..1
    alt: float
    separation_deg: float  # from the target


class TargetNowItem(BaseModel):
    at: dt.datetime
    alt: float
    az: float
    sun_alt: float
    darkness: Darkness
    moon: Moon
    # The camera's own cloud cover now (0..1): in the target's direction ("direction", its
    # cloud_map cell) or of the whole sky ("whole_sky"); null without a fresh value.
    cloud_cover: float | None
    cloud_source: Literal["direction", "whole_sky"] | None
    verdict: target.Verdict


class TargetHourItem(BaseModel):
    at: dt.datetime  # start of the hour, UTC
    alt: float
    az: float
    sun_alt: float
    darkness: Darkness
    moon_alt: float
    # A bright moon (≥ 50 % lit) above the horizon within 15° of the target.
    moon_near: bool
    clouds_forecast_pct: int | None
    verdict: target.Verdict


class TargetPlan(BaseModel):
    ra: float
    dec: float
    tz: str
    now: TargetNowItem
    best_start: dt.datetime | None
    best_end: dt.datetime | None
    hours: list[TargetHourItem]


def _degrees(raw: str | None, low: float, high: float) -> float:
    try:
        value = float(raw) if raw is not None else math.nan
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or not low <= value <= high:
        raise ReadError(400, "invalid_position")
    return value


def _separation(a: tuple[float, float], b: tuple[float, float]) -> float:
    ra1, d1, ra2, d2 = (math.radians(v) for v in (*a, *b))
    c = math.sin(d1) * math.sin(d2) + math.cos(d1) * math.cos(d2) * math.cos(ra1 - ra2)
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


@router.get("/target")
async def target_plan(
    request: Request,
    device: ReadCamera,
    ra: Annotated[str | None, Query(max_length=32)] = None,
    dec: Annotated[str | None, Query(max_length=32)] = None,
) -> JSONResponse:
    ra_deg = _degrees(ra, 0.0, 360.0) % 360.0
    dec_deg = _degrees(dec, -90.0, 90.0)
    settings = _section(device.last_status or {}, "settings")
    lat, lon = _number(settings.get("latitude")), _number(settings.get("longitude"))
    if lat is None or lon is None:
        raise ReadError(409, "no_location")
    forecast: ForecastCache = request.app.state.forecast
    hours: list[Hour] = await forecast.get(lat, lon)
    now = dt.datetime.now(dt.UTC)
    found = target.plan_position(ra_deg, dec_deg, device.last_status, hours, now)
    if found is None:
        raise ReadError(409, "no_location")
    sun_now = sun_altitude(now, lat, lon)
    source: Literal["direction", "whole_sky"] | None = None
    if found.now.cloud_cover is not None:
        source = "direction" if found.now.from_map else "whole_sky"
    best = found.best
    body = TargetPlan(
        ra=ra_deg,
        dec=dec_deg,
        tz=found.tz,
        now=TargetNowItem(
            at=now,
            alt=round(found.now.alt, 1),
            az=round(found.now.az, 1),
            sun_alt=round(sun_now, 1),
            darkness=darkness(sun_now),
            moon=Moon(
                illumination=round(moon_illumination(now), 2),
                alt=round(moon_altitude(now, lat, lon), 1),
                separation_deg=round(_separation((ra_deg, dec_deg), moon_radec(now)), 1),
            ),
            cloud_cover=found.now.cloud_cover,
            cloud_source=source,
            verdict=found.now.verdict,
        ),
        best_start=best[0] if best else None,
        best_end=best[1] if best else None,
        hours=[
            TargetHourItem(
                at=h.at,
                alt=round(h.alt, 1),
                az=round(h.az, 1),
                sun_alt=round(h.sun_alt, 1),
                darkness=darkness(h.sun_alt),
                moon_alt=round(moon_altitude(h.at, lat, lon), 1),
                moon_near=h.moon_near,
                clouds_forecast_pct=h.clouds,
                verdict=h.verdict,
            )
            for h in found.hours
        ],
    )
    return JSONResponse(body.model_dump(mode="json"), headers=NO_STORE)
