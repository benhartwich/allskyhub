"""Reporter accounts (app "Himmelshelligkeit melden", Benjamin 2026-10-28): signed up on
/melden/konto behind Cloudflare Turnstile, confirmed by a link in an e-mail, then able to
sign in to the app and report; never to pair a camera (devices/pairing.py).

Signing up never tells whether an address already has an account: the page always says
that a mail is on its way, and an existing account gets a mail saying so instead. An
unconfirmed reporter who signs up again gets a fresh confirmation link. The password is
chosen on the page the link opens, so only whoever reads the mail can set it.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import secrets

import httpx
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from allskyhub_server.admin.stores import Vault
from allskyhub_server.auth.accounts import MIN_PASSWORD_LENGTH, AccountError, normalize_email
from allskyhub_server.auth.passwords import hash_secret_async
from allskyhub_server.i18n import tr
from allskyhub_server.models import EmailConfirmation, User
from allskyhub_server.settings import Settings

KIND = "reporter"
TTL = dt.timedelta(days=2)
SITEVERIFY = "https://challenges.cloudflare.com/turnstile/v0/siteverify"


def _hash(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


async def sign_up(db: AsyncSession, email: str, kind: str = KIND) -> tuple[User, str | None]:
    """A new inactive account of ``kind`` (reporter, or owner on /konto/anlegen) with a
    confirmation token, a new token for one still unconfirmed, or the existing account and
    None (also one an admin locked: it has no open link). Raises AccountError for an
    invalid address. The caller commits."""
    email = normalize_email(email)
    if "@" not in email or len(email) > 254 or email.startswith("@"):
        raise AccountError(
            tr("Bitte eine gültige E-Mail-Adresse angeben.", "Please enter a valid email address.")
        )
    # One nobody knows until the link is confirmed; hashed also when not used: timing.
    password_hash = await hash_secret_async(secrets.token_urlsafe(32))
    existing = await db.scalar(select(User).where(User.email == email))
    if existing is not None:
        open_link = await db.scalar(
            select(EmailConfirmation.user_id).where(EmailConfirmation.user_id == existing.id)
        )
        if existing.is_active or existing.kind != kind or open_link is None:
            return existing, None
        user = existing
        await db.execute(delete(EmailConfirmation).where(EmailConfirmation.user_id == user.id))
    else:
        user = User(email=email, password_hash=password_hash, kind=kind, is_active=False)
        db.add(user)
        await db.flush()
    token = secrets.token_urlsafe(32)
    db.add(EmailConfirmation(token_hash=_hash(token), user_id=user.id, expires_at=_now() + TTL))
    return user, token


async def valid(db: AsyncSession, token: str) -> EmailConfirmation | None:
    """The open link, without using it (the page asks for a click first, so mail scanners
    that fetch links do not confirm)."""
    if not token or len(token) > 100:
        return None
    found = await db.get(EmailConfirmation, _hash(token))
    return found if found is not None and found.expires_at > _now() else None


async def confirm(db: AsyncSession, token: str, password: str, kind: str = KIND) -> User | None:
    """Activate the account of ``kind`` of a valid link (single use) with this password; None
    for any other link. AccountError for a password that is too short: the link stays good.
    The caller commits."""
    found = await valid(db, token)
    if found is None:
        return None
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AccountError(
            tr(
                f"Das Passwort braucht mindestens {MIN_PASSWORD_LENGTH} Zeichen.",
                f"The password needs at least {MIN_PASSWORD_LENGTH} characters.",
            )
        )
    user = await db.get(User, found.user_id)
    if user is None or user.kind != kind:
        return None
    await db.delete(found)
    user.password_hash = await hash_secret_async(password)
    user.is_active = True
    return user


async def purge(db: AsyncSession, now: dt.datetime) -> None:
    """Expired links go, and the accounts never confirmed with them (reporters, and owners
    who signed up on /konto/anlegen; a locked account has no link, so it stays)."""
    expired = list(
        await db.scalars(
            select(EmailConfirmation.user_id).where(EmailConfirmation.expires_at < now)
        )
    )
    await db.execute(delete(EmailConfirmation).where(EmailConfirmation.expires_at < now))
    if expired:
        await db.execute(
            delete(User).where(
                User.id.in_(expired), User.kind.in_((KIND, "owner")), User.is_active.is_(False)
            )
        )


class Turnstile:
    """Cloudflare Turnstile's server-side check of the widget's token. From the settings
    or the admin's vault (admin/stores.py); the sign-up is off without both keys."""

    def __init__(
        self, secret: str, site_key: str = "", client: httpx.AsyncClient | None = None
    ) -> None:
        self._secret = secret
        self.site_key = site_key
        self._client = client

    @property
    def enabled(self) -> bool:
        return bool(self._secret and self.site_key)

    async def verify(self, token: str, ip: str) -> bool:
        if not token or len(token) > 2048:
            return False
        client = self._client or httpx.AsyncClient(timeout=10)
        try:
            r = await client.post(
                SITEVERIFY, data={"secret": self._secret, "response": token, "remoteip": ip}
            )
            return r.status_code == 200 and r.json().get("success") is True
        except (httpx.HTTPError, ValueError):
            return False
        finally:
            if self._client is None:
                await client.aclose()


def turnstile_from(settings: Settings, vault: Vault) -> Turnstile:
    """The sign-up's keys from the settings, else from the admin page's vault."""
    if settings.turnstile_secret:
        return Turnstile(settings.turnstile_secret, settings.turnstile_site_key)
    meta = vault.meta("turnstile")
    if meta is None:
        return Turnstile("", "")
    secret = vault.secret("turnstile", "Melder-Registrierung").decode()
    return Turnstile(secret, str(meta.get("site_key", "")))
