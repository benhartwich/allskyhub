"""The hub's weather forecast from open data that may also be used commercially (roadmap C1).

Open-Meteo's free API is for non-commercial use only, and a hub with Plus is not. Instead:

- **Clouds and the chance of rain** from DWD's MOSMIX_L (CC BY 4.0): hourly point forecasts
  for some 5600 stations worldwide, one small file per station, four runs a day. A place
  takes the nearest station within ``MAX_STATION_KM``. The chance of rain is only given in
  and around Germany.
- **The wind at 700 hPa** (about 3 km, where most clouds drift; for the nowcast, roadmap
  N4) from NOAA's GFS (public domain), as one coarse grid of the whole world every three
  hours, kept in memory for all places. The same grid has the clouds, for places without a
  station nearby and while DWD does not answer.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import importlib
import io
import itertools
import logging
import math
import re
import tempfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import numpy.typing as npt

from allskyhub_server.devices.tonight import Hour

log = logging.getLogger(__name__)

# DWD MOSMIX
CATALOGUE_URL = (
    "https://www.dwd.de/DE/leistungen/met_verfahren_mosmix/"
    "mosmix_stationskatalog.cfg?view=nasPublication"
)
STATION_URL = (
    "https://opendata.dwd.de/weather/local_forecasts/mos/MOSMIX_L/single_stations/"
    "{id}/kml/MOSMIX_L_LATEST_{id}.kmz"
)
CATALOGUE_AGE_S = 30 * 86400
CATALOGUE_RETRY_S = 3600
MIN_STATIONS = 1000  # fewer: not the catalogue
MAX_STATION_KM = 60.0
TRY_STATIONS = 3
MAX_KMZ = 2 * 1024 * 1024
MAX_KML = 20 * 1024 * 1024
STATION_TIMEOUT_S = 8.0

# NOAA GFS
GFS_FILTER = "https://nomads.ncep.noaa.gov/cgi-bin/filter_gfs_1p00.pl"
GFS_EVERY_S = 1800.0
GFS_CYCLE_H = 6
GFS_DELAY = dt.timedelta(hours=4)  # the first files of a run are out about then
GFS_STEP_H = 3
GFS_LAST_H = 84  # three nights, also from a run that is some hours old
GFS_KEEP = dt.timedelta(hours=30)  # an older run is not used any more
GFS_PAUSE_S = 1.0  # NOMADS blocks above about 120 requests a minute
GFS_TIMEOUT_S = 60.0
GFS_NI, GFS_NJ = 360, 181

Field = npt.NDArray[np.float32]
# (shortName, typeOfLevel) of the fields, in the order they are kept.
FIELDS = (
    ("tcc", "atmosphere"),
    ("lcc", "lowCloudLayer"),
    ("mcc", "middleCloudLayer"),
    ("hcc", "highCloudLayer"),
    ("u", "isobaricInhPa"),
    ("v", "isobaricInhPa"),
)


# --- DWD MOSMIX ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Station:
    id: str
    lat: float
    lon: float


_STATION = re.compile(
    r"^(?P<id>.{5}) .{4} .{20} +(?P<lat>-?\d+\.\d\d) +(?P<lon>-?\d+\.\d\d) +-?\d+\s*$"
)


def _degrees(text: str) -> float:
    """The catalogue writes degrees and minutes: "50.03" is 50°03'."""
    whole, minutes = text.lstrip("-").split(".")
    value = int(whole) + int(minutes) / 60
    return -value if text.startswith("-") else value


def parse_catalogue(text: str) -> list[Station]:
    stations: list[Station] = []
    for line in text.splitlines():
        if m := _STATION.match(line):
            sid = m["id"].strip()
            if re.fullmatch(r"[A-Z0-9]{3,5}", sid):  # it becomes part of an address
                stations.append(Station(sid, _degrees(m["lat"]), _degrees(m["lon"])))
    return stations


def _km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    a, b = math.radians(lat1), math.radians(lat2)
    h = (
        math.sin((b - a) / 2) ** 2
        + math.cos(a) * math.cos(b) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    )
    return 2 * 6371.0 * math.asin(min(1.0, math.sqrt(h)))


def nearest(stations: list[Station], lat: float, lon: float) -> list[Station]:
    """The nearest stations within ``MAX_STATION_KM``, closest first."""
    near = [(d, s) for s in stations if (d := _km(lat, lon, s.lat, s.lon)) <= MAX_STATION_KM]
    return [s for _, s in sorted(near, key=lambda e: e[0])[:TRY_STATIONS]]


def _series(kml: str, name: str) -> list[float | None]:
    m = re.search(rf'elementName="{name}">\s*<dwd:value>([^<]*)<', kml)
    return [None if v == "-" else float(v) for v in m[1].split()] if m else []


def parse_mosmix(kmz: bytes) -> list[Hour]:
    """The hours of a station's file; without the wind, which MOSMIX has only at the ground."""
    with zipfile.ZipFile(io.BytesIO(kmz)) as z:
        info = z.infolist()[0]
        if info.file_size > MAX_KML:
            raise ValueError("MOSMIX file too large")
        kml = z.read(info).decode("latin-1")
    times = [
        dt.datetime.fromisoformat(t).astimezone(dt.UTC)
        for t in re.findall(r"<dwd:TimeStep>([^<]+)<", kml)
    ]
    series = {k: _series(kml, k) for k in ("N", "Nl", "Nm", "Nh", "R101")}

    def at(key: str, i: int) -> int | None:
        value = series[key][i] if i < len(series[key]) else None
        return None if value is None else round(min(100.0, max(0.0, value)))

    hours: list[Hour] = []
    for i, t in enumerate(times):
        clouds = at("N", i)
        if clouds is None:
            continue
        hours.append(
            Hour(t, clouds, at("Nl", i) or 0, at("Nm", i) or 0, at("Nh", i) or 0, at("R101", i))
        )
    return hours


class Mosmix:
    """Station forecasts; the catalogue is kept on disk and fetched anew once a month."""

    def __init__(self, folder: Path, client: httpx.AsyncClient) -> None:
        self._file = folder / "mosmix-stations.cfg"
        self._client = client
        self._stations: list[Station] = []
        self._checked: float | None = None
        self._lock = asyncio.Lock()

    async def hours(self, lat: float, lon: float) -> list[Hour] | None:
        """None when no station is near or none of the nearest answers."""
        for station in nearest(await self._catalogue(), lat, lon):
            try:
                r = await self._client.get(
                    STATION_URL.format(id=station.id), timeout=STATION_TIMEOUT_S
                )
                if r.status_code == 404:  # in the catalogue, but without a forecast
                    continue
                r.raise_for_status()
                if len(r.content) > MAX_KMZ:
                    raise ValueError("MOSMIX file too large")
                if found := await asyncio.to_thread(parse_mosmix, r.content):
                    return found
            except (httpx.HTTPError, ValueError, LookupError, zipfile.BadZipFile) as e:
                log.warning("MOSMIX %s: %s", station.id, e or type(e).__name__)
        return None

    async def _catalogue(self) -> list[Station]:
        async with self._lock:
            now = time.monotonic()
            if self._checked is not None and now - self._checked < CATALOGUE_RETRY_S:
                return self._stations
            self._checked = now
            text = await asyncio.to_thread(self._read)
            if text is None:
                try:
                    r = await self._client.get(
                        CATALOGUE_URL, timeout=STATION_TIMEOUT_S, follow_redirects=True
                    )
                    r.raise_for_status()
                    fetched = r.content.decode("latin-1")
                    if len(parse_catalogue(fetched)) < MIN_STATIONS:
                        raise ValueError("not the station catalogue")
                    await asyncio.to_thread(self._write, fetched)
                    text = fetched
                except (httpx.HTTPError, ValueError, OSError) as e:
                    log.warning("MOSMIX station catalogue: %s", e or type(e).__name__)
                    text = await asyncio.to_thread(self._read, True)
            if text is not None:
                self._stations = parse_catalogue(text)
            return self._stations

    def _read(self, any_age: bool = False) -> str | None:
        try:
            if any_age or time.time() - self._file.stat().st_mtime < CATALOGUE_AGE_S:
                return self._file.read_text("latin-1")
        except OSError:
            pass
        return None

    def _write(self, text: str) -> None:
        self._file.parent.mkdir(parents=True, exist_ok=True)
        part = self._file.with_suffix(".part")
        part.write_text(text, "latin-1")
        part.replace(self._file)


# --- NOAA GFS -----------------------------------------------------------------------------


def gfs_url(run: dt.datetime, step: int) -> str:
    return (
        f"{GFS_FILTER}?dir=%2Fgfs.{run:%Y%m%d}%2F{run:%H}%2Fatmos"
        f"&file=gfs.t{run:%H}z.pgrb2.1p00.f{step:03d}&var_UGRD=on&var_VGRD=on"
        "&var_TCDC=on&var_LCDC=on&var_MCDC=on&var_HCDC=on&lev_700_mb=on"
        "&lev_entire_atmosphere=on&lev_low_cloud_layer=on&lev_middle_cloud_layer=on"
        "&lev_high_cloud_layer=on"
    )


def parse_gfs(grib: bytes) -> list[Field]:
    """The fields of one step in the order of ``FIELDS``, rows from 90° north, columns from
    0° east."""
    # Its typing is partial and not ours to fix; everything it gives is checked below.
    ec: Any = importlib.import_module("eccodes")

    found: dict[tuple[str, str], Field] = {}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "gfs.grb2"
        path.write_bytes(grib)
        with path.open("rb") as f:
            while (h := ec.codes_grib_new_from_file(f)) is not None:
                try:
                    key = (str(ec.codes_get(h, "shortName")), str(ec.codes_get(h, "typeOfLevel")))
                    if key not in FIELDS or str(ec.codes_get(h, "stepType")) != "instant":
                        continue
                    shape = (int(ec.codes_get(h, "Ni")), int(ec.codes_get(h, "Nj")))
                    first = float(ec.codes_get(h, "latitudeOfFirstGridPointInDegrees"))
                    if shape != (GFS_NI, GFS_NJ) or first != 90.0:
                        raise ValueError("unexpected GFS grid")
                    values = np.asarray(ec.codes_get_array(h, "values"), dtype=np.float32)
                finally:
                    ec.codes_release(h)
                found[key] = values.reshape(GFS_NJ, GFS_NI)
    if missing := [k for k in FIELDS if k not in found]:
        raise ValueError(f"GFS file without {missing}")
    return [found[k] for k in FIELDS]


def _bilinear(field: Field, lat: float, lon: float) -> float:
    y, x = min(90.0 - lat, GFS_NJ - 1.0), lon % 360.0
    j, i = min(int(y), GFS_NJ - 2), int(x) % GFS_NI
    fy, fx, k = y - j, x - int(x), (i + 1) % GFS_NI
    top = float(field[j, i]) * (1 - fx) + float(field[j, k]) * fx
    low = float(field[j + 1, i]) * (1 - fx) + float(field[j + 1, k]) * fx
    return top * (1 - fy) + low * fy


@dataclass(frozen=True)
class Grid:
    run: dt.datetime
    steps: list[tuple[int, list[Field]]]  # hours after the run, ascending

    def hours(self, lat: float, lon: float) -> list[Hour]:
        """Every hour from the first step to the last, straight between the steps."""
        points = [(step, [_bilinear(f, lat, lon) for f in fields]) for step, fields in self.steps]
        out: list[Hour] = []
        for (s0, a), (s1, b) in itertools.pairwise(points):
            for h in range(s0, s1):
                w = (h - s0) / (s1 - s0)
                out.append(self._hour(h, [p * (1 - w) + q * w for p, q in zip(a, b, strict=True)]))
        if points:
            out.append(self._hour(*points[-1]))
        return out

    def _hour(self, step: int, v: list[float]) -> Hour:
        clouds = [round(min(100.0, max(0.0, c))) for c in v[:4]]
        u, n = v[4], v[5]  # towards east and north, m/s
        return Hour(
            self.run + dt.timedelta(hours=step),
            *clouds,
            rain=None,
            wind_kmh=round(math.hypot(u, n) * 3.6, 1),
            wind_from=round(math.degrees(math.atan2(-u, -n)) % 360.0, 1),
        )


class Gfs:
    """The newest run of the whole world in memory (about 45 MB), looked for every half hour."""

    def __init__(self, client: httpx.AsyncClient, pause_s: float = GFS_PAUSE_S) -> None:
        self._client = client
        self._pause_s = pause_s
        self.grid: Grid | None = None

    def hours(self, lat: float, lon: float, now: dt.datetime | None = None) -> list[Hour]:
        grid = self.grid
        if grid is None or (now or dt.datetime.now(dt.UTC)) - grid.run > GFS_KEEP:
            return []
        return grid.hours(lat, lon)

    async def round_once(self, now: dt.datetime) -> bool:
        """Takes the newest run that is complete; True when there was a newer one."""
        newest = (now - GFS_DELAY).replace(minute=0, second=0, microsecond=0)
        newest -= dt.timedelta(hours=newest.hour % GFS_CYCLE_H)
        for back in range(3):
            run = newest - dt.timedelta(hours=GFS_CYCLE_H * back)
            if self.grid is not None and self.grid.run >= run:
                return False
            # The last step comes out last: with it the others are there.
            last = await self._step(run, GFS_LAST_H)
            if last is None:
                continue
            steps: list[tuple[int, list[Field]]] = []
            for step in range(GFS_STEP_H, GFS_LAST_H, GFS_STEP_H):
                fields = await self._step(run, step)
                if fields is None:
                    break
                steps.append((step, fields))
            else:
                self.grid = Grid(run, [*steps, (GFS_LAST_H, last)])
                return True
        return False

    async def _step(self, run: dt.datetime, step: int) -> list[Field] | None:
        await asyncio.sleep(self._pause_s)
        r = await self._client.get(gfs_url(run, step), timeout=GFS_TIMEOUT_S)
        if r.status_code == 404 or (r.is_success and not r.content.startswith(b"GRIB")):
            return None  # not out yet
        r.raise_for_status()
        return await asyncio.to_thread(parse_gfs, r.content)

    async def run_forever(self) -> None:
        while True:
            try:
                if await self.round_once(dt.datetime.now(dt.UTC)) and self.grid:
                    log.info("GFS run %s loaded", self.grid.run.isoformat())
            except httpx.HTTPError as e:  # the next round tries again
                log.warning("GFS round failed: %s", e or type(e).__name__)
            except Exception:  # a broken file: the same
                log.exception("GFS round failed")
            await asyncio.sleep(GFS_EVERY_S)


def merge(station: list[Hour], grid: list[Hour]) -> list[Hour]:
    """The station's hours with the grid's wind, the grid's own before the station's first
    (its file starts after the run); the grid's alone without a station."""
    if not station:
        return grid
    wind = {h.at: h for h in grid}
    return [h for h in grid if h.at < station[0].at] + [
        dataclasses.replace(h, wind_kmh=w.wind_kmh, wind_from=w.wind_from)
        if (w := wind.get(h.at))
        else h
        for h in station
    ]
