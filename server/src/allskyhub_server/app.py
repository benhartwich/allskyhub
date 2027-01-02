"""FastAPI application factory."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from urllib.parse import quote

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from allskyhub_server import maintenance
from allskyhub_server.admin.deploy import GitHub
from allskyhub_server.admin.stores import Stores, github_token
from allskyhub_server.api import app as app_api
from allskyhub_server.api import (
    app_archive,
    app_late,
    app_manage,
    app_network,
    app_overview,
    app_public,
    app_reports,
    app_rules,
    app_sightings,
    app_sky,
    app_stations,
    sky_view,
)
from allskyhub_server.api import connect as connect_api
from allskyhub_server.api import device as device_api
from allskyhub_server.api import indi_allsky as indi_allsky_api
from allskyhub_server.api import read as read_api
from allskyhub_server.api import widget as app_widget
from allskyhub_server.api import zenivo as zenivo_api
from allskyhub_server.auth.hub_keys import HubKeys
from allskyhub_server.auth.reporters import turnstile_from
from allskyhub_server.billing import task as billing_task
from allskyhub_server.billing.paddle import Paddle
from allskyhub_server.db import create_engine, create_sessionmaker
from allskyhub_server.devices import (
    aircraft,
    aurora_check,
    bright_satellites,
    domains,
    gmn,
    image_url,
    late_fireballs,
    lightning_li,
    network,
    night_archive,
    radiosondes,
    station_detect,
    weather,
    winds,
)
from allskyhub_server.devices.cloud_pairs import CloudPairs
from allskyhub_server.devices.connections import ConnectionRegistry
from allskyhub_server.devices.discord import Discord, Poster
from allskyhub_server.devices.domains import HostMap
from allskyhub_server.devices.images import ImageStore
from allskyhub_server.devices.linear_fetch import LinearFetch
from allskyhub_server.devices.linear_stack import LinearStacker
from allskyhub_server.devices.map_tiles import MapTiles
from allskyhub_server.devices.renders import Renderer
from allskyhub_server.devices.satellite_match import SatelliteCatalogue
from allskyhub_server.devices.satellites import TleCache
from allskyhub_server.devices.sky_photos import SkyPhotos
from allskyhub_server.devices.space_weather import KpCache, OvationCache
from allskyhub_server.devices.starless import Starless
from allskyhub_server.devices.stations import SecretKey
from allskyhub_server.devices.tonight import ForecastCache
from allskyhub_server.devices.youtube import YouTube
from allskyhub_server.i18n import LanguageMiddleware, tr
from allskyhub_server.mail.send import SmtpMailer
from allskyhub_server.push.fcm import Sender
from allskyhub_server.push.notify import Notifier
from allskyhub_server.push.webhook import Webhooks
from allskyhub_server.settings import Settings, get_settings
from allskyhub_server.stall import StallWatch
from allskyhub_server.version import short as version
from allskyhub_server.web import (
    lang,
    routes_access,
    routes_account,
    routes_admin,
    routes_app_builds,
    routes_apps,
    routes_auth,
    routes_calendar,
    routes_cameras,
    routes_clouds,
    routes_fireballs,
    routes_gallery,
    routes_late,
    routes_legal,
    routes_local,
    routes_network,
    routes_obs,
    routes_plus,
    routes_public,
    routes_report,
    routes_rules,
    routes_showers,
    routes_signup,
    routes_stations,
    routes_stores,
    routes_tv,
    routes_users,
    routes_year,
)
from allskyhub_server.web.deps import LoginRequiredError
from allskyhub_server.web.image_download import LatestImage
from allskyhub_server.web.render import render
from allskyhub_server.web.templating import DESIGN_DIR, STATIC_DIR

access_log = logging.getLogger("allskyhub_server.access")

# Keys in a path, never logged: the stream view's (/obs/<key>) and Zenivo's sync
# (/zenivo/<station id>.<secret>, SPEC §10.9).
_SECRET_PATH = re.compile(r"^(/obs/)[^/]+|^(/zenivo/[^/.]*\.)[^/]*")


def log_path(path: str) -> str:
    """The path as logged, with any key in it replaced by "***"."""
    return _SECRET_PATH.sub(lambda m: (m.group(1) or m.group(2)) + "***", path)


SECURITY_HEADERS = {
    b"x-content-type-options": b"nosniff",
    b"x-frame-options": b"DENY",
    b"referrer-policy": b"same-origin",
    b"content-security-policy": (
        b"default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
        b"frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    ),
}


class CustomDomainMiddleware:
    """Roadmap #17: a request for an active custom domain gets that camera's public page;
    everything else of the hub is not served there. Unknown hosts pass unchanged."""

    def __init__(self, app: ASGIApp, hosts: HostMap) -> None:
        self.app = app
        self.hosts = hosts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket") and self.hosts.slugs:
            host = ""
            for key, value in scope.get("headers", []):
                if key == b"host":
                    host = value.decode("latin-1").split(":", 1)[0].lower()
                    break
            slug = self.hosts.slugs.get(host)
            if slug is not None:
                path = domains.rewrite(scope["path"], slug)
                if path is None:
                    response = Response("Nicht gefunden.", status_code=404)
                    await response(scope, receive, send)
                    return
                scope = {**scope, "path": path, "raw_path": path.encode()}
        await self.app(scope, receive, send)


class AccessLogMiddleware:
    """Logs method, path (never the query string), status and duration; adds security headers."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start = time.perf_counter()
        status = 500

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = list(message.get("headers", []))
                present = {k.lower() for k, _ in headers}
                headers.extend((k, v) for k, v in SECURITY_HEADERS.items() if k not in present)
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            access_log.info(
                "%s %s %s",
                scope["method"],
                log_path(scope["path"]),
                status,
                extra={"duration_ms": round((time.perf_counter() - start) * 1000, 1)},
            )


def _wants_html(request: Request) -> bool:
    return not request.url.path.startswith(("/api/", "/device/"))


_VERSIONED_DIR = re.compile(r"^[a-z0-9_]+-\d+\.\d+\.\d+/")


class CachedStaticFiles(StaticFiles):
    """Pages link static files with ``?v=<content hash>``: those never change. Neither do
    files in a folder named with its version (``three-0.186.1/``), which load each other
    by relative imports without a query."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        versioned = b"v=" in scope.get("query_string", b"") or bool(_VERSIONED_DIR.match(path))
        response.headers["Cache-Control"] = (
            "public, max-age=31536000, immutable" if versioned else "no-cache"
        )
        return response


_MESSAGES = {
    403: ("Dafür fehlt dir die Berechtigung.", "You are not allowed to do that."),
    404: ("Nicht gefunden.", "Not found."),
}


async def _http_error(request: Request, exc: HTTPException) -> Response:
    headers = dict(exc.headers or {})
    if not _wants_html(request):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=headers)
    known = _MESSAGES.get(exc.status_code)
    message = tr(*known) if known else str(exc.detail)
    response = render(
        request, "error.html", {"message": message, "status": exc.status_code},
        status_code=exc.status_code,
    )  # fmt: skip
    response.headers.update(headers)
    return response


def _install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(LoginRequiredError)
    async def login_required(request: Request, exc: LoginRequiredError) -> Response:  # pyright: ignore[reportUnusedFunction]
        if not _wants_html(request):
            return JSONResponse({"detail": "Not signed in"}, status_code=401)
        path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        target = "/login?next=" + quote(path, safe="/")
        if request.headers.get("hx-request"):
            return Response(status_code=204, headers={"HX-Redirect": target})
        return RedirectResponse(target, status_code=303)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> Response:  # pyright: ignore[reportUnusedFunction]
        return await _http_error(request, exc)

    @app.exception_handler(read_api.ReadError)
    async def read_error(request: Request, exc: read_api.ReadError) -> Response:  # pyright: ignore[reportUnusedFunction]
        return read_api.error_response(exc)

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError) -> Response:  # pyright: ignore[reportUnusedFunction]
        if not _wants_html(request):
            return JSONResponse({"detail": "Invalid request"}, status_code=400)
        return PlainTextResponse("Ungültige Eingabe.", status_code=422)


async def healthz(request: Request) -> dict[str, str]:
    """Outside create_app: FastAPI caches endpoints for the whole process, and one that
    closed over its app kept every app of a test run in memory (5.5 GB, 2026-12-23)."""
    async with request.app.state.engine.connect() as conn:
        await conn.execute(text("SELECT 1"))
    return {"status": "ok", "version": version()}


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        engine = create_engine(settings)
        app.state.engine = engine
        app.state.sessionmaker = create_sessionmaker(engine)
        cleanup = asyncio.create_task(
            maintenance.run_forever(app.state.sessionmaker, app.state.images, settings)
        )
        # SPEC §10.8: checks a restart ended start again.
        await late_fireballs.resume(app.state.sessionmaker, app.state.images)
        # The service account from the settings, else from the admin page's vault.
        vault = app.state.stores.vault
        sender = (
            Sender(settings.fcm_service_account_file)
            if settings.fcm_service_account_file is not None
            else Sender(vault.secret("fcm", "Push-Versand"))
            if vault.has("fcm")
            else None
        )
        app.state.notifier = Notifier(app.state.sessionmaker, sender)
        app.state.notifier.mailer = app.state.mailer
        app.state.notifier.base_url = settings.base_url
        app.state.notifier.reply_to = settings.mail_reply_to
        app.state.notifier.admins = settings.admins
        app.state.notifier.webhooks = Webhooks(image_url.own_addresses(settings.base_url))
        app.state.notifier.forecast = app.state.forecast
        app.state.notifier.discord = Discord(
            app.state.sessionmaker, app.state.images, Poster(), settings.base_url
        )
        app.state.youtube = YouTube(
            app.state.sessionmaker,
            app.state.images,
            app.state.connections,
            app.state.stores.vault,
            settings.base_url,
        )
        app.state.renderer = Renderer(app.state.sessionmaker, app.state.images, settings)
        app.state.star_fetch = night_archive.StarFetch(
            app.state.sessionmaker, app.state.connections
        )
        app.state.linear_fetch = LinearFetch(app.state.sessionmaker, app.state.connections)
        adsb_client = httpx.AsyncClient(headers={"User-Agent": f"allskyhub ({settings.base_url})"})
        quota = aircraft.Quota()
        app.state.aircraft = aircraft.Watch(
            app.state.sessionmaker,
            app.state.connections,
            aircraft.http_fetch(adsb_client, quota, settings.adsblol_key)
            if settings.adsb
            else None,
            quota,
        )
        app.state.aircraft.satellites = SatelliteCatalogue(
            settings.data_dir / "gp", adsb_client if settings.satellites else None
        )
        tasks = [
            cleanup,
            asyncio.create_task(app.state.renderer.run_forever()),
            asyncio.create_task(app.state.star_fetch.run_forever()),
            asyncio.create_task(
                LinearStacker(app.state.sessionmaker, app.state.images).run_forever()
            ),
            asyncio.create_task(
                domains.run_forever(app.state.sessionmaker, settings.data_dir, app.state.hosts)
            ),
            asyncio.create_task(app.state.notifier.discord.run_forever()),
            asyncio.create_task(app.state.youtube.run_forever()),
            asyncio.create_task(app.state.aircraft.run_forever()),
            asyncio.create_task(StallWatch().run_forever()),
            asyncio.create_task(
                aurora_check.run_forever(
                    app.state.sessionmaker,
                    app.state.kp,
                    app.state.connections,
                    app.state.notifier.lifted,
                )
            ),  # SPEC §7.14
            asyncio.create_task(
                CloudPairs(
                    app.state.sessionmaker, app.state.images, app.state.connections
                ).run_forever()
            ),  # roadmap N10
        ]
        li_store = (
            lightning_li.DataStore(settings.eumetsat_key, settings.eumetsat_secret)
            if settings.lightning_li
            else None
        )
        if li_store is not None:
            tasks.append(
                asyncio.create_task(
                    lightning_li.run_forever(
                        app.state.sessionmaker, li_store, app.state.connections
                    )
                )
            )
        if settings.gmn:
            tasks.append(asyncio.create_task(gmn.run_forever(app.state.sessionmaker, adsb_client)))
        if settings.weather:
            tasks.append(asyncio.create_task(app.state.gfs.run_forever()))
        if settings.winds:
            tasks.append(
                asyncio.create_task(winds.run_forever(app.state.sessionmaker, adsb_client))
            )
        if settings.image_url_stations:
            fetching = image_url.Context(
                app.state.sessionmaker, app.state.images, app.state.mailer, settings.base_url,
                app.state.image_fetcher, image_url.OverlayMask(settings.data_dir / "station-masks"),
                app.state.station_detector,
            )  # fmt: skip
            tasks.append(asyncio.create_task(image_url.run_forever(fetching)))
        if settings.billing:
            tasks.append(
                asyncio.create_task(
                    billing_task.run_forever(app.state.sessionmaker, app.state.paddle)
                )
            )
        if sender is not None or app.state.mailer.enabled:
            tasks.append(
                asyncio.create_task(app.state.notifier.run_offline_checks(app.state.connections))
            )
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await app.state.linear_fetch.stop()
            await adsb_client.aclose()
            await app.state.weather_client.aclose()
            if li_store is not None:
                await li_store.client.aclose()
            await app.state.paddle.client.aclose()
            await app.state.radiosondes.close()
            await engine.dispose()

    app = FastAPI(
        title="allskyhub",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/api/docs" if settings.is_dev else None,
        redoc_url=None,
        openapi_url="/api/openapi.json" if settings.is_dev else None,
    )
    app.state.settings = settings
    app.state.connections = ConnectionRegistry()
    app.state.images = ImageStore(settings.image_dir)
    app.state.starless = Starless()
    app.state.kp = KpCache()
    app.state.network = network.OverviewCache()
    app.state.hosts = HostMap()
    app.state.mailer = SmtpMailer(settings)
    app.state.ovation = OvationCache()
    app.state.map_tiles = MapTiles(
        settings.data_dir / "tiles",
        httpx.AsyncClient(headers={"User-Agent": f"allskyhub ({settings.base_url})"}),
    )
    app.state.sky_photos = SkyPhotos(
        settings.data_dir / "sky-photos",
        httpx.AsyncClient(headers={"User-Agent": f"allskyhub ({settings.base_url})"}),
    )
    app.state.hub_keys = HubKeys(settings.key_dir)
    # Clouds from DWD, the wind aloft from NOAA (devices/weather.py).
    weather_client = httpx.AsyncClient(headers={"User-Agent": f"allskyhub ({settings.base_url})"})
    app.state.weather_client = weather_client
    app.state.gfs = weather.Gfs(weather_client)
    app.state.forecast = ForecastCache(
        weather.Mosmix(settings.data_dir / "weather", weather_client).hours,
        lambda hours, lat, lon: weather.merge(hours, app.state.gfs.hours(lat, lon)),
    )
    app.state.tles = TleCache()
    # Draft 5: the bright satellites over a camera (devices/bright_satellites.py).
    app.state.bright_satellites = SatelliteCatalogue(
        settings.data_dir / "gp",
        httpx.AsyncClient(headers={"User-Agent": f"allskyhub ({settings.base_url})"})
        if settings.satellites
        else None,
        groups=(bright_satellites.GROUP,),
    )
    bright_satellites.current = app.state.bright_satellites
    # Draft B: weather balloons over the live image (devices/radiosondes.py).
    app.state.radiosondes = radiosondes.Radiosondes(
        httpx.AsyncClient(headers={"User-Agent": f"allskyhub ({settings.base_url})"})
        if settings.radiosondes
        else None
    )
    radiosondes.current = app.state.radiosondes
    app.state.paddle = Paddle(settings)
    app.state.github = GitHub(settings.deploy_repo, checks=settings.deploy_check_names)
    app.state.latest_image = LatestImage(settings.deploy_repo)
    app.state.stores = Stores(
        settings.data_dir / "store",
        settings.deploy_repo,
        release_out=settings.android_dir / "release",
    )
    app.state.turnstile = turnstile_from(settings, app.state.stores.vault)
    # SPEC §10.1: the key for indi-allsky stations' secrets exists before any station.
    SecretKey(app.state.stores.vault).ensure()
    # SPEC §10.7: one safe fetcher for the stations and the admin's look at their images.
    app.state.image_fetcher = image_url.Fetcher(own=image_url.own_addresses(settings.base_url))
    # Stations' meteors (SPEC §10.3, §10.7): the last two frames each on disk, anew at start.
    app.state.station_detector = station_detect.Detector(settings.data_dir / "tmp" / "detect")
    app.state.zenivo = zenivo_api.Pending(settings.data_dir / "tmp" / "zenivo")  # SPEC §10.9
    app.state.station_detector.buffer.clean(everything=True)
    app.state.github.token = app.state.latest_image.token = github_token(app.state.stores.vault)
    app.add_middleware(CustomDomainMiddleware, hosts=app.state.hosts)
    app.add_middleware(LanguageMiddleware)
    app.add_middleware(AccessLogMiddleware)
    _install_error_handlers(app)

    app.mount("/static/design", CachedStaticFiles(directory=DESIGN_DIR), name="design")
    app.mount("/static", CachedStaticFiles(directory=STATIC_DIR), name="static")
    app.include_router(routes_auth.router)
    app.include_router(routes_report.router)
    app.include_router(routes_signup.router)
    app.include_router(routes_access.router)
    app.include_router(lang.router)
    app.include_router(routes_account.router)
    app.include_router(routes_rules.router)
    app.include_router(routes_cameras.router)
    app.include_router(routes_obs.router)  # draft C
    app.include_router(routes_tv.router)  # roadmap N14
    app.include_router(routes_stations.router)  # SPEC §10
    app.include_router(routes_late.router)  # SPEC §10.8
    app.include_router(routes_gallery.router)
    app.include_router(routes_year.router)
    app.include_router(routes_legal.router)
    app.include_router(routes_public.router)
    app.include_router(routes_network.router)
    app.include_router(routes_showers.router)
    app.include_router(routes_calendar.router)
    app.include_router(routes_local.router)
    app.include_router(routes_admin.router)
    app.include_router(routes_clouds.router)  # roadmap N10
    app.include_router(routes_users.router)
    app.include_router(routes_stores.router)
    app.include_router(routes_apps.router)
    app.include_router(routes_app_builds.router)
    app.include_router(routes_fireballs.router)
    app.include_router(routes_plus.router)
    app.include_router(routes_plus.webhook_router)
    app.include_router(device_api.router)
    app.include_router(connect_api.router)  # SPEC §10.2
    app.include_router(indi_allsky_api.router)  # SPEC §10.3
    app.include_router(zenivo_api.router)  # SPEC §10.9
    app.include_router(app_api.router)
    app.include_router(app_overview.router)
    app.include_router(app_manage.router)
    app.include_router(app_widget.router)
    app.include_router(read_api.router)  # other apps' servers, e.g. bortle
    app.include_router(app_network.router)
    app.include_router(app_public.router)
    app.include_router(app_sky.router)
    app.include_router(app_reports.router)
    app.include_router(app_rules.router)
    app.include_router(app_archive.router)
    app.include_router(app_sightings.router)
    app.include_router(app_stations.router)
    app.include_router(app_late.router)  # SPEC §10.8
    app.include_router(sky_view.router)
    app.include_router(routes_admin.reload_router)  # last: it catches GET /admin/*

    app.get("/healthz", include_in_schema=False)(healthz)

    return app
