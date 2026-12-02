"""Login, logout and accepting an invitation (the only way to an account)."""

from __future__ import annotations

import uuid
from typing import Annotated
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from allskyhub_server.auth import (
    accounts,
    handoff,
    invitations,
    lockout,
    password_reset,
    ratelimit,
)
from allskyhub_server.auth.sessions import ABSOLUTE_LIFETIME, create_session, delete_session
from allskyhub_server.i18n import english, tr
from allskyhub_server.mail.send import Mail, Mailer
from allskyhub_server.settings import Settings
from allskyhub_server.web.deps import (
    DbSession,
    OptionalSession,
    SettingsDep,
    client_ip,
    csrf_protect,
)
from allskyhub_server.web.render import render

router = APIRouter(dependencies=[Depends(csrf_protect)])


def safe_next(target: str | None) -> str:
    """Only local paths: ``//evil.example`` and absolute URLs fall back to ``/``."""
    if not target:
        return "/"
    parts = urlsplit(target)
    if parts.scheme or parts.netloc or not target.startswith("/") or target.startswith("//"):
        return "/"
    if "\\" in target:
        return "/"
    return target


def _set_session_cookie(response: Response, settings: Settings, token: str) -> None:
    response.set_cookie(
        settings.session_cookie_name,
        token,
        max_age=int(ABSOLUTE_LIFETIME.total_seconds()),
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite="lax",
        path="/",
    )


async def start_session(
    request: Request, db: DbSession, settings: Settings, user_id: uuid.UUID, target: str
) -> Response:
    old = request.cookies.get(settings.session_cookie_name)
    if old:
        await delete_session(db, old)
    token = await create_session(db, user_id)
    await db.commit()
    response = RedirectResponse(safe_next(target), status_code=303)
    _set_session_cookie(response, settings, token)
    return response


@router.get("/app-link/{token}")
async def app_link(
    request: Request, db: DbSession, settings: SettingsDep, session: OptionalSession, token: str
) -> Response:
    """From the app into a web page (auth/handoff.py); a used or expired link asks to sign in.

    A browser signed in as someone else stays so: a link must never switch accounts (else
    anyone could slip their own link to others, login CSRF)."""
    found = await handoff.use(db, token)
    await db.commit()
    if found is None:
        return RedirectResponse("/login", status_code=303)
    if session is not None:
        return RedirectResponse(found.path if session.user.id == found.user_id else "/",
                                status_code=303)  # fmt: skip
    return await start_session(request, db, settings, found.user_id, found.path)


@router.get("/login")
async def login_form(request: Request, session: OptionalSession, next: str = "/") -> Response:
    if session is not None:
        return RedirectResponse(safe_next(next), status_code=303)
    return render(request, "login.html", {"next": safe_next(next)})


@router.post("/login")
async def login(
    request: Request,
    db: DbSession,
    settings: SettingsDep,
    email: Annotated[str, Form(max_length=254)],
    password: Annotated[str, Form(max_length=1024)],
    next: Annotated[str, Form()] = "/",
) -> Response:
    engine = request.app.state.engine
    ip = client_ip(request, settings)
    try:
        await ratelimit.login(engine, accounts.normalize_email(email), ip)
    except ratelimit.RateLimitedError as exc:
        if isinstance(exc, ratelimit.AccountLockedError):
            lockout.warn_later(request.app, accounts.normalize_email(email), ip, settings.base_url)
        resp = render(
            request,
            "login.html",
            {
                "error": tr(
                    "Zu viele Anmeldeversuche. Bitte später erneut versuchen.",
                    "Too many sign-in attempts. Please try again later.",
                ),
                "email": email,
            },
            status_code=429,
        )
        resp.headers["Retry-After"] = str(exc.retry_after)
        return resp
    user = await accounts.authenticate(db, email, password)
    if user is None:
        return render(
            request,
            "login.html",
            {
                "error": tr(
                    "E-Mail-Adresse oder Passwort ist falsch.", "Wrong email address or password."
                ),
                "email": email,
                "next": next,
            },
            status_code=400,
        )
    return await start_session(request, db, settings, user.id, next)


# The invitation token travels in the query string: never logged (app and nginx log paths only).
@router.get("/invite")
async def invitation_form(
    request: Request, db: DbSession, session: OptionalSession, token: str = ""
) -> Response:
    invitation = await invitations.open_invitation(db, token)
    return render(
        request,
        "invite.html",
        {"invitation": invitation, "token": token},
        session=session,
        status_code=200 if invitation else 404,
    )


@router.post("/invite")
async def accept_invitation(
    request: Request,
    db: DbSession,
    settings: SettingsDep,
    token: Annotated[str, Form(max_length=100)],
    password: Annotated[str, Form(max_length=1024)],
    password2: Annotated[str, Form(max_length=1024)],
) -> Response:
    try:
        await ratelimit.hit(
            request.app.state.engine,
            f"invite:ip:{client_ip(request, settings)}",
            ratelimit.INVITE_PER_IP,
        )
    except ratelimit.RateLimitedError as exc:
        raise HTTPException(
            429, "Zu viele Versuche.", {"Retry-After": str(exc.retry_after)}
        ) from None
    try:
        if password != password2:
            raise accounts.AccountError("Die Passwörter stimmen nicht überein.")
        user = await invitations.accept(db, token, password)
    except accounts.AccountError as exc:
        await db.rollback()
        invitation = await invitations.open_invitation(db, token)
        return render(
            request,
            "invite.html",
            {"invitation": invitation, "token": token, "error": exc.message},
            status_code=400,
        )
    return await start_session(request, db, settings, user.id, "/")


@router.post("/logout")
async def logout(request: Request, db: DbSession, settings: SettingsDep) -> Response:
    token = request.cookies.get(settings.session_cookie_name)
    if token:
        await delete_session(db, token)
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(settings.session_cookie_name, path="/")
    return response


def _mailer(request: Request) -> Mailer:
    mailer: Mailer = request.app.state.mailer
    return mailer


@router.get("/password/forgot")
async def forgot_form(request: Request) -> Response:
    if not _mailer(request).enabled:
        raise HTTPException(404)
    return render(request, "password_forgot.html")


@router.post("/password/forgot")
async def forgot(
    request: Request,
    db: DbSession,
    settings: SettingsDep,
    email: Annotated[str, Form(max_length=254)],
) -> Response:
    """Roadmap #15: always the same answer, whether the address has an account or not."""
    mailer = _mailer(request)
    if not mailer.enabled:
        raise HTTPException(404)
    try:
        await ratelimit.hit(
            request.app.state.engine,
            f"reset:ip:{client_ip(request, settings)}",
            ratelimit.RESET_PER_IP,
        )
        await ratelimit.hit(
            request.app.state.engine,
            f"reset:email:{accounts.normalize_email(email)}",
            ratelimit.RESET_PER_EMAIL,
        )
    except ratelimit.RateLimitedError as exc:
        raise HTTPException(
            429, "Zu viele Versuche.", {"Retry-After": str(exc.retry_after)}
        ) from None
    created = await password_reset.create(db, email)
    await db.commit()
    if created is not None:
        user, token = created
        query = {"token": token} | ({"lang": "en"} if english() else {})
        link = f"{settings.base_url.rstrip('/')}/password/reset?{urlencode(query)}"
        await mailer.send(
            Mail(
                to=user.email,
                subject=tr("allskyhub: neues Passwort", "allskyhub: new password"),
                body=tr(
                    "Hallo,\n\nfür dein allskyhub-Konto wurde ein neues Passwort angefordert. "
                    f"Mit diesem Link legst du es fest (eine Stunde gültig, nur einmal):\n\n{link}"
                    "\n\nWarst du das nicht, ignoriere diese Nachricht; dein Passwort bleibt "
                    "dann, wie es ist.\n\nallskyhub\n",
                    "Hello,\n\na new password was asked for your allskyhub account. This link "
                    f"sets it (it works for one hour, once):\n\n{link}\n\nIf this wasn't you, "
                    "just ignore this message; your password stays as it is.\n\nallskyhub\n",
                ),
            )
        )
    return render(request, "password_forgot.html", {"sent": True})


@router.get("/password/reset")
async def reset_form(request: Request, db: DbSession, token: str = "") -> Response:
    valid = await password_reset.open_reset(db, token) is not None
    return render(
        request,
        "password_reset.html",
        {"token": token, "valid": valid},
        status_code=200 if valid else 404,
    )


@router.post("/password/reset")
async def reset(
    request: Request,
    db: DbSession,
    settings: SettingsDep,
    token: Annotated[str, Form(max_length=100)],
    password: Annotated[str, Form(max_length=1024)],
    password2: Annotated[str, Form(max_length=1024)],
) -> Response:
    try:
        if password != password2:
            raise accounts.AccountError(
                tr("Die Passwörter stimmen nicht überein.", "The passwords don't match.")
            )
        user = await password_reset.use(db, token, password)
    except accounts.AccountError as exc:
        return render(
            request,
            "password_reset.html",
            {"token": token, "valid": True, "error": exc.message},
            status_code=400,
        )
    await db.commit()
    return await start_session(request, db, settings, user.id, "/")
