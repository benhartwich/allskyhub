"""The forecast from DWD's MOSMIX and NOAA's GFS (devices/weather.py), without the network."""

from __future__ import annotations

import datetime as dt
import importlib
import io
import os
import re
import time
import zipfile
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest

from allskyhub_server.devices import weather
from allskyhub_server.devices.tonight import Hour

RUN = dt.datetime(2026, 12, 23, 0, tzinfo=dt.UTC)
HERE = (50.04, 10.39)
CATALOGUE = """ID    ICAO NAME                 LAT    LON     ELEV
----- ---- -------------------- -----  ------- -----
99001 ---- NORDHEIM              50.03   10.31   220
 A002 ENXX SUEDTAL (BERGDORF)    49.54   10.24  1220
99003 ---- FAR AWAY             -23.30  -70.06    91
../x  ---- NOT AN ID             50.03   10.31   220
"""


def _kmz(values: dict[str, str], count: int = 3) -> bytes:
    steps = "".join(
        f"<dwd:TimeStep>2026-12-23T{4 + i:02d}:00:00.000Z</dwd:TimeStep>" for i in range(count)
    )
    series = "".join(
        f'<dwd:Forecast dwd:elementName="{k}">\n <dwd:value>  {v} </dwd:value></dwd:Forecast>'
        for k, v in values.items()
    )
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("MOSMIX_L.kml", f"<kml>{steps}{series}</kml>")
    return out.getvalue()


def test_catalogue_is_in_degrees_and_minutes() -> None:
    nordheim, suedtal, far = weather.parse_catalogue(CATALOGUE)
    assert (nordheim.id, suedtal.id) == ("99001", "A002")
    assert (nordheim.lat, nordheim.lon) == pytest.approx((50.05, 10.5167), abs=1e-3)
    assert (far.lat, far.lon) == pytest.approx((-23.5, -70.1), abs=1e-3)
    assert [s.id for s in weather.nearest([far, suedtal, nordheim], *HERE)] == ["99001", "A002"]
    assert weather.nearest([far], *HERE) == []


def test_mosmix_hours() -> None:
    hours = weather.parse_mosmix(
        _kmz({"Nl": "3.00 - 7.00", "N": "12.40 - 100.00", "Neff": "1 1 1", "R101": "- 5.00 30.00"})
    )
    assert hours == [
        Hour(RUN + dt.timedelta(hours=4), 12, 3, 0, 0, None),
        Hour(RUN + dt.timedelta(hours=6), 100, 7, 0, 0, 30),
    ]


async def test_mosmix_takes_the_next_station_and_keeps_the_catalogue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(weather, "MIN_STATIONS", 2)
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        if "stationskatalog" in request.url.path:
            return httpx.Response(200, content=CATALOGUE.encode("latin-1"))
        if "99001" in request.url.path:
            return httpx.Response(404)
        return httpx.Response(200, content=_kmz({"N": "10 20 30"}))

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    source = weather.Mosmix(tmp_path, client)
    hours = await source.hours(*HERE)
    assert hours is not None
    assert [h.clouds for h in hours] == [10, 20, 30]
    assert len(asked) == 3
    assert await source.hours(0.0, 0.0) is None  # no station near: nothing asked
    # After a restart the catalogue comes from the disk.
    await weather.Mosmix(tmp_path, client).hours(*HERE)
    assert sum("stationskatalog" in path for path in asked) == 1


async def test_mosmix_survives_broken_answers(tmp_path: Path) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html>maintenance</html>")

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    assert await weather.Mosmix(tmp_path, client).hours(*HERE) is None
    old = tmp_path / "mosmix-stations.cfg"
    assert not old.exists()  # not taken for the catalogue
    old.write_text(CATALOGUE, "latin-1")
    month = time.time() - weather.CATALOGUE_AGE_S - 10
    os.utime(old, (month, month))
    source = weather.Mosmix(tmp_path, client)
    assert await source.hours(*HERE) is None  # the stations answer with rubbish as well
    assert old.read_text("latin-1") == CATALOGUE


def _grib(step: int) -> bytes:
    """One GFS step: cloud cover = the step in %, wind from the west rising with the step."""
    ec: Any = importlib.import_module("eccodes")
    out = b""
    for name, level_type, level, value in (
        ("tcc", "isobaricInhPa", 700, 99.0),  # also in the real files, not wanted
        ("tcc", "atmosphere", 0, float(step)),
        ("lcc", "lowCloudLayer", 0, 1.0),
        ("mcc", "middleCloudLayer", 0, 2.0),
        ("hcc", "highCloudLayer", 0, 3.0),
        ("u", "isobaricInhPa", 700, step / 3.6),
        ("v", "isobaricInhPa", 700, 0.0),
    ):
        h = ec.codes_grib_new_from_samples("regular_ll_sfc_grib2")
        try:
            for key, v in (
                ("centre", "kwbc"), ("Ni", 360), ("Nj", 181),
                ("latitudeOfFirstGridPointInDegrees", 90.0),
                ("longitudeOfFirstGridPointInDegrees", 0.0),
                ("latitudeOfLastGridPointInDegrees", -90.0),
                ("longitudeOfLastGridPointInDegrees", 359.0),
                ("iDirectionIncrementInDegrees", 1.0), ("jDirectionIncrementInDegrees", 1.0),
                ("typeOfLevel", level_type), ("level", level), ("shortName", name),
            ):  # fmt: skip
                ec.codes_set(h, key, v)
            ec.codes_set_values(h, np.full(360 * 181, value))
            out += bytes(ec.codes_get_message(h))
        finally:
            ec.codes_release(h)
    return out


def test_bilinear_across_the_date_line_and_the_poles() -> None:
    field = np.zeros((181, 360), dtype=np.float32)
    field[40, 359], field[40, 0] = 10.0, 20.0
    assert weather._bilinear(field, 50.0, -0.5) == pytest.approx(15.0)  # pyright: ignore[reportPrivateUsage]
    assert weather._bilinear(field, 49.5, 0.0) == pytest.approx(10.0)  # pyright: ignore[reportPrivateUsage]
    assert weather._bilinear(field, -90.0, 180.0) == 0.0  # pyright: ignore[reportPrivateUsage]


async def test_gfs_takes_the_newest_complete_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(weather, "GFS_LAST_H", 9)
    out: set[int] = {0}  # the runs of the day that are complete

    def answer(request: httpx.Request) -> httpx.Response:
        m = re.search(r"gfs\.t(\d\d)z\.pgrb2\.1p00\.f(\d{3})", str(request.url))
        assert m
        run, step = int(m[1]), int(m[2])
        if run not in out and step == 9:
            return httpx.Response(404)
        return httpx.Response(200, content=_grib(step))

    gfs = weather.Gfs(httpx.AsyncClient(transport=httpx.MockTransport(answer)), pause_s=0)
    now = RUN + dt.timedelta(hours=11)
    assert gfs.hours(*HERE, now) == []
    assert await gfs.round_once(now)  # 06 UTC is not complete: the one before
    hours = gfs.hours(*HERE, now)
    assert [h.at for h in hours] == [RUN + dt.timedelta(hours=i) for i in range(3, 10)]
    assert [h.clouds for h in hours] == [3, 4, 5, 6, 7, 8, 9]
    assert (hours[0].low, hours[0].mid, hours[0].high, hours[0].rain) == (1, 2, 3, None)
    assert (hours[1].wind_kmh, hours[1].wind_from) == (4.0, 270.0)
    assert not await gfs.round_once(now)
    out.add(6)
    assert await gfs.round_once(now)
    assert gfs.grid is not None
    assert gfs.grid.run == RUN + dt.timedelta(hours=6)
    assert gfs.hours(*HERE, now + dt.timedelta(days=2)) == []  # too old to go by


def test_merge() -> None:
    def hour(h: int, clouds: int, wind: float | None = None) -> Hour:
        return Hour(RUN + dt.timedelta(hours=h), clouds, 0, 0, 0, None, wind, wind and 270.0)

    grid = [hour(h, 90, 20.0) for h in range(3, 6)]
    assert weather.merge([], grid) == grid
    assert weather.merge([hour(4, 10), hour(5, 11), hour(6, 12)], grid) == [
        grid[0], hour(4, 10, 20.0), hour(5, 11, 20.0), hour(6, 12),
    ]  # fmt: skip
