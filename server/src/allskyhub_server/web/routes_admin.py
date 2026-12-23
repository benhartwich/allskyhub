"""Admin page: the server's state, all cameras and deploying new versions (admin/deploy.py).

Only for accounts in ``admin_emails``; everyone else gets a 404, as if the page did not
exist. Starting a deploy needs the password again.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import shutil
import uuid
from dataclasses import dataclass
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import distinct_on
from starlette.routing import Match

from allskyhub_protocol import SYSTEM_PACKAGES
from allskyhub_server.admin import deploy, storage
from allskyhub_server.admin import stores as admin_stores
from allskyhub_server.auth import access_requests, ratelimit
from allskyhub_server.auth.accounts import AccountError
from allskyhub_server.auth.passwords import verify_secret_async
from allskyhub_server.auth.sessions import SessionInfo
from allskyhub_server.devices import health, security, sightings, youtube
from allskyhub_server.devices.connections import ConnectionRegistry
from allskyhub_server.devices.stations import SOFTWARE
from allskyhub_server.i18n import english, tr
from allskyhub_server.mail.send import Mail, Mailer
from allskyhub_server.models import (
    AuroraFlag,
    AuroraReport,
    Device,
    SecurityNotice,
    SkySample,
    User,
)
from allskyhub_server.push.notify import Notifier
from allskyhub_server.settings import Settings
from allskyhub_server.version import full as running_version
from allskyhub_server.web import flash
from allskyhub_server.web.deps import CurrentSession, DbSession, SettingsDep, csrf_protect
from allskyhub_server.web.render import render

log = logging.getLogger(__name__)
router = APIRouter(dependencies=[Depends(csrf_protect)])

UPDATE_STATES = {
    "downloading": "lädt ein Update",
    "waiting": "Update wartet auf den Tag",
    "installing": "installiert ein Update",
    "installed": "Update installiert",
    "rolled_back": "Update zurückgerollt",
    "failed": "Update fehlgeschlagen",
}
UPDATE_STATES_EN = {
    "downloading": "downloading an update",
    "waiting": "update waits for the day",
    "installing": "installing an update",
    "installed": "update installed",
    "rolled_back": "update rolled back",
    "failed": "update failed",
}


def admin_only(session: SessionInfo, settings: Settings) -> None:
    if session.user.email.lower() not in settings.admins:
        raise HTTPException(404)


async def confirmed(request: Request, session: SessionInfo, password: str) -> bool:
    """The admin's password again, for deploys and store keys (rate limited like logins)."""
    try:
        await ratelimit.hit(
            request.app.state.engine, f"account:{session.user.id}", ratelimit.LOGIN_PER_ACCOUNT
        )
    except ratelimit.RateLimitedError as exc:
        raise HTTPException(
            429,
            tr("Zu viele Versuche.", "Too many attempts."),
            {"Retry-After": str(exc.retry_after)},
        ) from None
    return await verify_secret_async(session.user.password_hash, password)


# Sending notices runs past the request; kept here so the tasks are not collected early.
_tasks: set[asyncio.Task[int]] = set()


# Messages the admin pages share, in the request's language.
def wrong_password() -> str:
    return tr("Das Passwort stimmt nicht.", "The password is wrong.")


def your_password_wrong() -> str:
    return tr("Dein Passwort stimmt nicht.", "Your password is wrong.")


def mail_refused() -> str:
    return tr("Der Mailserver hat die Mail nicht angenommen.", "The mail server refused the mail.")


def invite_sent(email: str) -> str:
    return tr(f"Einladung an {email} ist raus.", f"Invitation sent to {email}.")


def mail_not_sent(email: str, link: str) -> str:
    """No mail: the admin passes the link on by hand."""
    return tr(
        f"Die Mail an {email} ging nicht raus. Schick den Link selbst: {link}",
        f"The mail to {email} did not go out. Send the link yourself: {link}",
    )


# The admin's camera list shows the newest star count of this many days.
STARS_DAYS = 3


@dataclass(frozen=True)
class CameraRow:
    device: Device
    email: str
    online: bool
    update: str | None  # the updater's state unless it is up to date (SPEC §8)
    stars: int | None = None  # the newest sky sample's star count (SPEC §6.3)
    stars_at: dt.datetime | None = None

    @property
    def picture_at(self) -> dt.datetime | None:
        """The newest picture the hub has, full or preview."""
        times = [t for t in (self.device.latest_image_at, self.device.latest_thumb_at) if t]
        return max(times) if times else None

    @property
    def waiting(self) -> str | None:
        """SPEC §6.3 ``waiting``, as the admin list names it."""
        found = health.waiting(self.device)
        if found is None:
            return None
        reason, message = found
        if reason == "location":
            return tr("wartet auf Standort", "waiting for its location")
        return tr("Kamerafehler", "Camera error") + f": {message or '?'}"

    @property
    def silent(self) -> bool:
        """Paired but nothing arrived yet: no status, no picture (2026-11-25: a Pi camera
        paired, online for an evening, sent nothing, and nobody noticed)."""
        return self.device.last_status is None and self.picture_at is None


async def all_cameras(db: DbSession, registry: ConnectionRegistry) -> list[CameraRow]:
    """Every paired camera without its pictures, for help and for following updates
    (Benjamin, 2026-10-24): online first, then by when it was last seen."""
    rows = (
        await db.execute(
            select(Device, User.email)
            .join(User, User.id == Device.owner_id)
            .order_by(Device.last_seen_at.desc().nulls_last(), Device.name)
        )
    ).all()
    newest = (
        select(SkySample.device_id, SkySample.stars, SkySample.at)
        .ext(distinct_on(SkySample.device_id))
        .where(SkySample.at > dt.datetime.now(dt.UTC) - dt.timedelta(days=STARS_DAYS))
        .order_by(SkySample.device_id, SkySample.at.desc())
    )
    stars = {d: (n, at) for d, n, at in (await db.execute(newest)).all()}
    cameras: list[CameraRow] = []
    for device, email in rows:
        update = cast(dict[str, Any], (device.last_status or {}).get("update") or {})
        state = update.get("state")
        cameras.append(
            CameraRow(
                device,
                email,
                registry.is_online(device.id),
                state if isinstance(state, str) and state != "up_to_date" else None,
                *stars.get(device.id, (None, None)),
            )
        )
    cameras.sort(key=lambda c: not c.online)  # stable: keeps last seen within each part
    return cameras


async def page(
    request: Request,
    db: DbSession,
    session: SessionInfo,
    status_code: int = 200,
    **extra: object,
) -> Response:
    if request.method == "POST":  # reloading must not run the action again
        return flash.redirect(request, session, "/admin", status_code, extra)
    if status_code == 200:
        status_code, kept = flash.take(request, session)
        extra = {**kept, **extra}
    settings: Settings = request.app.state.settings
    github: deploy.GitHub = request.app.state.github
    stores: admin_stores.Stores = request.app.state.stores
    running = running_version()
    upstream: deploy.Upstream | None = None
    upstream_error: str | None = None
    try:
        upstream = await github.upstream(running)
    except deploy.DeployError as exc:
        upstream_error = str(exc)
    disk = await asyncio.to_thread(shutil.disk_usage, settings.data_dir)
    return render(
        request,
        "admin.html",
        {
            "running": running,
            "upstream": upstream,
            "upstream_error": upstream_error,
            "github_token": stores.vault.has("github"),
            "job": deploy.job(settings.data_dir),
            "images_disk": await asyncio.to_thread(storage.disk, settings.image_dir),
            "storage_job": storage.job(settings.data_dir),
            "disk_free_gb": disk.free / 1e9,
            "disk_free_pct": 100 * disk.free / disk.total,
            "users": await db.scalar(select(func.count()).select_from(User)),
            "cameras": await db.scalar(
                select(func.count()).select_from(Device).where(Device.owner_id.is_not(None))
            ),
            "camera_rows": await all_cameras(db, request.app.state.connections),
            "now": dt.datetime.now(dt.UTC),
            "update_states": UPDATE_STATES_EN if english() else UPDATE_STATES,
            "repo": settings.deploy_repo,
            "access_requests": await access_requests.open_requests(db),
            "fcm_app": stores.vault.read_json(admin_stores.FCM_APP_FILE) or {},
            "fcm_meta": stores.vault.meta("fcm"),
            "push_on": request.app.state.notifier.enabled,
            "push_from_settings": settings.fcm_service_account_file is not None,
            "turnstile_meta": stores.vault.meta("turnstile"),
            "turnstile_on": request.app.state.turnstile.enabled,
            "turnstile_from_settings": bool(settings.turnstile_secret),
            "aurora_photos": list(
                await db.scalars(
                    select(AuroraReport)
                    .where(AuroraReport.photo == "pending")
                    .order_by(AuroraReport.created_at)
                )
            ),
            "stages": access_requests.STAGES_EN if english() else access_requests.STAGES,
            "plus": (
                await db.execute(
                    select(Device, User.email)
                    .join(User, User.id == Device.owner_id)
                    .where(Device.plus_gift.is_(True) | Device.plus_until.is_not(None))
                    .order_by(User.email, Device.name)
                )
            ).all(),
            "stores": stores.vault.entries(),
            "store_titles": admin_stores.titles(),
            "youtube_redirect": youtube.redirect_uri(request.app.state.settings.base_url),
            "other_apps": [
                a for a in admin_stores.OTHER_APPS.values() if a.stores and not a.android_only
            ],
            "screenshots": len(stores.screenshots()),
            "uploaded_screenshots": stores.screenshot_dir.is_dir()
            and any(stores.screenshot_dir.iterdir()),
            "package": admin_stores.PACKAGE,
            "security_notices": list(
                await db.scalars(
                    select(SecurityNotice).order_by(SecurityNotice.created_at.desc()).limit(10)
                )
            ),
            "station_software": SOFTWARE,
            "system_packages": SYSTEM_PACKAGES,
            **extra,
        },
        session=session,
        status_code=status_code,
    )


@router.get("/admin")
async def admin_page(
    request: Request, db: DbSession, session: CurrentSession, settings: SettingsDep
) -> Response:
    admin_only(session, settings)
    return await page(request, db, session)


@router.get("/admin/deploy/job")
async def deploy_job(request: Request, session: CurrentSession, settings: SettingsDep) -> Response:
    """The helper's progress, polled by the page while a deploy runs."""
    admin_only(session, settings)
    return render(
        request,
        "_deploy_job.html",
        {"job": deploy.job(settings.data_dir), "running": running_version()},
        session=session,
    )


@router.post("/admin/deploy")
async def start_deploy(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    settings: SettingsDep,
    sha: Annotated[str, Form(max_length=40)],
    password: Annotated[str, Form(max_length=1024)],
) -> Response:
    admin_only(session, settings)
    if not await confirmed(request, session, password):
        return await page(request, db, session, 400, error=wrong_password())
    github: deploy.GitHub = request.app.state.github
    github.forget()  # decide on GitHub's current answer, not a cached one
    try:
        upstream = await github.upstream(running_version())
        deploy.request(settings.data_dir, sha, session.user.email, running_version(), upstream)
    except deploy.DeployError as exc:
        return await page(request, db, session, 400, error=str(exc))
    return await page(
        request, db, session,
        notice=tr("Deploy angefordert. Der Server holt ihn gleich ab.",
                  "Deploy requested. The server picks it up shortly."),
    )  # fmt: skip


@router.get("/admin/storage/job")
async def storage_job(request: Request, session: CurrentSession, settings: SettingsDep) -> Response:
    """The root helper's progress, polled by the page while the disk grows."""
    admin_only(session, settings)
    return render(
        request,
        "_storage_job.html",
        {"storage_job": storage.job(settings.data_dir),
         "images_disk": await asyncio.to_thread(storage.disk, settings.image_dir)},
        session=session,
    )  # fmt: skip


@router.post("/admin/storage/grow")
async def grow_storage(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    settings: SettingsDep,
    password: Annotated[str, Form(max_length=1024)],
) -> Response:
    """Grow the images' file system to the disk's new size (admin/storage.py)."""
    admin_only(session, settings)
    if not await confirmed(request, session, password):
        return await page(request, db, session, 400, error=wrong_password())
    found = await asyncio.to_thread(storage.disk, settings.image_dir)
    try:
        storage.request(settings.data_dir, found, session.user.email)
    except storage.StorageError as exc:
        return await page(request, db, session, 400, error=str(exc))
    device = found.device if found else None
    log.info("admin storage grow", extra={"admin": session.user.email, "device": device})
    return await page(
        request, db, session,
        notice=tr("Vergrößern angefordert. Der Server holt es gleich ab.",
                  "Growing requested. The server picks it up shortly."),
    )  # fmt: skip


@router.post("/admin/stack-linear")
async def stack_linear(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    settings: SettingsDep,
    device_id: Annotated[str, Form(max_length=26)],
    on: Annotated[bool, Form()] = False,
) -> Response:
    """SPEC §4.15 "Who stacks": the hub fetches this camera's linear frames and builds its
    deep stack, or leaves that to the camera again."""
    admin_only(session, settings)
    device = await db.get(Device, device_id.strip().lower())
    if device is None or device.owner_id is None or device.kind == "station":
        error = tr("Keine gekoppelte Kamera mit dieser ID.", "No paired camera with this ID.")
        return await page(request, db, session, 400, error=error)
    device.stack_linear = on
    await db.commit()
    name = device.name or device.id
    if on:
        request.app.state.linear_fetch.kick(device.id)
        notice = tr(
            f"Der Hub stapelt jetzt für „{name}“ und holt die linearen Aufnahmen.",
            f'The hub now stacks for "{name}" and fetches its linear frames.',
        )
    else:
        notice = tr(
            f"„{name}“ stapelt wieder selbst.", f'"{name}" builds its deep stack itself again.'
        )
    return await page(request, db, session, notice=notice)


@router.post("/admin/plus")
async def gift_plus(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    settings: SettingsDep,
    device_id: Annotated[str, Form(max_length=26)],
    gift: Annotated[bool, Form()] = False,
    days: Annotated[int, Form(ge=0, le=3650)] = 0,
) -> Response:
    """Roadmap N7: Plus as a gift, for ``days`` or (0) without end, or taking it back."""
    admin_only(session, settings)
    device = await db.get(Device, device_id.strip().lower())
    if device is None or device.owner_id is None:
        error = tr("Keine gekoppelte Kamera mit dieser ID.", "No paired camera with this ID.")
        return await page(request, db, session, 400, error=error)
    device.plus_gift = gift
    until = dt.datetime.now(dt.UTC) + dt.timedelta(days=days) if gift and days else None
    device.plus_gift_until = until
    await db.commit()
    name = device.name or device.id
    if not gift:
        notice = tr(f"Plus-Geschenk für „{name}“ beendet.", f'Plus gift for "{name}" ended.')
    elif until is not None:
        notice = tr(
            f"Plus für „{name}“ geschenkt bis {until:%d.%m.%Y}.",
            f'Plus given to "{name}" until {until:%Y-%m-%d}.',
        )
    else:
        notice = tr(f"Plus für „{name}“ geschenkt.", f'Plus given to "{name}".')
    return await page(request, db, session, notice=notice)


@router.post("/admin/mail-test")
async def mail_test(
    request: Request, db: DbSession, session: CurrentSession, settings: SettingsDep
) -> Response:
    admin_only(session, settings)
    mailer: Mailer = request.app.state.mailer
    if not mailer.enabled:
        error = tr("E-Mail ist nicht eingerichtet.", "Email is not set up.")
        return await page(request, db, session, 400, error=error)
    sent = await mailer.send(
        Mail(
            to=session.user.email,
            subject="allskyhub: Testmail",
            body="Diese Testmail kam von der Admin-Seite. Der Versand funktioniert.\n",
        )
    )
    if not sent:
        return await page(request, db, session, 502, error=mail_refused())
    notice = tr(
        f"Testmail an {session.user.email} ist raus.", f"Test mail sent to {session.user.email}."
    )
    return await page(request, db, session, notice=notice)


@router.post("/admin/push-test")
async def push_test(
    request: Request, db: DbSession, session: CurrentSession, settings: SettingsDep
) -> Response:
    """The push of the year in review to the admin's own phones, to try the tap on it in
    the app: the real one goes out once a year."""
    admin_only(session, settings)
    notifier: Notifier = request.app.state.notifier
    if not notifier.enabled:
        error = tr("Push ist nicht eingerichtet.", "Push is not set up.")
        return await page(request, db, session, 400, error=error)
    phones = await notifier.year_review_test(session.user.id)
    if phones is None:
        error = tr(
            "Dein Konto hat keine Kamera mit einem Jahresrückblick.",
            "Your account has no camera with a year in review.",
        )
        return await page(request, db, session, 400, error=error)
    if not phones:
        error = tr(
            "Für dein Konto ist kein Handy angemeldet: in der App anmelden und Mitteilungen "
            "erlauben.",
            "No phone is registered for your account: sign in to the app and allow notifications.",
        )
        return await page(request, db, session, 400, error=error)
    notice = tr(
        f"Die Rückblick-Mitteilung ist an {phones} Handy(s) deines Kontos raus.",
        f"The year-in-review notification went to {phones} phone(s) of your account.",
    )
    return await page(request, db, session, notice=notice)


@router.post("/admin/security")
async def security_notice(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    settings: SettingsDep,
    title_de: Annotated[str, Form(min_length=3, max_length=120)],
    title_en: Annotated[str, Form(min_length=3, max_length=120)],
    body_de: Annotated[str, Form(min_length=3, max_length=4000)],
    body_en: Annotated[str, Form(min_length=3, max_length=4000)],
    target: Annotated[str, Form(max_length=16)] = "all",
    below_version: Annotated[str, Form(max_length=64)] = "",
    software: Annotated[str, Form(max_length=16)] = "",
    package: Annotated[str, Form(max_length=64)] = "",
    package_below: Annotated[str, Form(max_length=64)] = "",
    password: Annotated[str, Form(max_length=1024)] = "",
    send: Annotated[str, Form(max_length=8)] = "",
) -> Response:
    """A security notice (devices/security.py): first a preview with the number of
    accounts it reaches, then, with the password, sent once by push and e-mail."""
    admin_only(session, settings)
    if target not in security.TARGETS or (software and software not in SOFTWARE):
        raise HTTPException(400)
    if package and package not in SYSTEM_PACKAGES:
        raise HTTPException(400)
    package_below = package_below.strip()
    if bool(package) != bool(package_below):
        error = tr(
            "Paket und Version gehören zusammen: beides angeben oder beides leer lassen.",
            "Package and version go together: give both or leave both empty.",
        )
        draft = {
            "title_de": title_de, "title_en": title_en, "body_de": body_de,
            "body_en": body_en, "target": target, "below_version": below_version,
            "software": software, "package": package, "package_below": package_below,
        }  # fmt: skip
        return await page(request, db, session, 400, error=error, security_draft=draft)
    notice = SecurityNotice(
        title_de=title_de.strip(),
        title_en=title_en.strip(),
        body_de=body_de.strip(),
        body_en=body_en.strip(),
        target=target,
        below_version=below_version.strip() or None,
        software=software or None,
        package=package or None,
        package_below=package_below or None,
        created_by=session.user.email,
    )
    devices = await security.affected(db, notice)
    users = await security.recipients(db, devices)
    draft = {
        "title_de": notice.title_de, "title_en": notice.title_en,
        "body_de": notice.body_de, "body_en": notice.body_en, "target": target,
        "below_version": below_version.strip(), "software": software,
        "package": package, "package_below": package_below,
        "devices": len(devices), "accounts": len(users),
    }  # fmt: skip
    if not send:
        return await page(request, db, session, security_draft=draft)
    if not await confirmed(request, session, password):
        return await page(request, db, session, 400, error=wrong_password(), security_draft=draft)
    if not users:
        error = tr("Kein Konto betroffen, nichts gesendet.", "No account affected, nothing sent.")
        return await page(request, db, session, 400, error=error, security_draft=draft)
    db.add(notice)
    await db.commit()
    notifier: Notifier = request.app.state.notifier
    task = asyncio.create_task(notifier.security(notice.id))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return await page(
        request, db, session,
        notice=tr(f"Sicherheitswarnung geht an {len(users)} Konten.",
                  f"Security notice going to {len(users)} accounts."),
    )  # fmt: skip


@router.post("/admin/security/{notice_id}/close")
async def close_security_notice(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    settings: SettingsDep,
    notice_id: uuid.UUID,
) -> Response:
    """The notice leaves the owners' home pages (it was sent already)."""
    admin_only(session, settings)
    notice = await db.get(SecurityNotice, notice_id)
    if notice is None:
        raise HTTPException(404)
    if notice.closed_at is None:
        notice.closed_at = dt.datetime.now(dt.UTC)
        await db.commit()
    return await page(request, db, session, notice=tr("Warnung beendet.", "Notice closed."))


@router.post("/admin/access/{request_id}/invite")
async def invite_request(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    settings: SettingsDep,
    request_id: uuid.UUID,
) -> Response:
    """Invite whoever asked on /zugang: the invitation link goes out by mail."""
    admin_only(session, settings)
    try:
        asked, link, mail = await access_requests.invite(db, request_id, settings.base_url)
    except AccountError as exc:
        await db.rollback()
        return await page(request, db, session, 400, error=exc.message)
    await db.commit()
    mailer: Mailer = request.app.state.mailer
    if mailer.enabled and await mailer.send(mail):
        return await page(request, db, session, notice=invite_sent(asked.email))
    # No mail: the admin passes the link on by hand.
    return await page(request, db, session, notice=mail_not_sent(asked.email, link))


@router.post("/admin/access/{request_id}/decline")
async def decline_request(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    settings: SettingsDep,
    request_id: uuid.UUID,
) -> Response:
    admin_only(session, settings)
    try:
        asked = await access_requests.decline(db, request_id)
    except AccountError as exc:
        return await page(request, db, session, 400, error=exc.message)
    await db.commit()
    notice = tr(f"Anfrage von {asked.email} abgelehnt.", f"Request from {asked.email} declined.")
    return await page(request, db, session, notice=notice)


@router.get("/admin/aurora-photos/{report_id}.jpg")
async def aurora_photo(
    request: Request, session: CurrentSession, settings: SettingsDep, report_id: uuid.UUID
) -> Response:
    """The photo for the admin, whatever its state."""
    admin_only(session, settings)
    path = sightings.photo_path(settings.data_dir / "sightings", report_id)
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.post("/admin/aurora-photos/{report_id}")
async def review_aurora_photo(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    settings: SettingsDep,
    report_id: uuid.UUID,
    action: Annotated[str, Form(max_length=16)],
) -> Response:
    """Approve a photo from the app (then it shows publicly) or reject it (then the file
    is deleted; the report stays without a photo)."""
    admin_only(session, settings)
    report = await db.get(AuroraReport, report_id)
    if report is None or action not in ("approve", "reject"):
        return await page(
            request, db, session, 400, error=tr("Unbekanntes Foto.", "Unknown photo.")
        )
    if action == "approve":
        report.photo = "approved"
        report.flags = 0
        await db.execute(delete(AuroraFlag).where(AuroraFlag.report_id == report.id))
    else:
        report.photo = "rejected"
        await asyncio.to_thread(sightings.delete_photo, settings.data_dir / "sightings", report.id)
    await db.commit()
    if action == "approve":
        notice = tr("Foto freigegeben.", "Photo approved.")
    else:
        notice = tr("Foto abgelehnt und gelöscht.", "Photo rejected and deleted.")
    return await page(request, db, session, notice=notice)


# Included after every other router (app.py): the admin forms answer with the page itself,
# so reloading it afterwards asks for the form's address with GET; that leads back to the
# page instead of "405 Method Not Allowed".
reload_router = APIRouter()


@reload_router.get("/admin/{rest:path}", include_in_schema=False)
async def back_to_admin(request: Request, rest: str) -> Response:
    # PARTIAL: a route has this address, only not for GET (a form's POST).
    if any(route.matches(request.scope)[0] == Match.PARTIAL for route in request.app.routes):
        return RedirectResponse("/admin", status_code=303)
    raise HTTPException(404)
