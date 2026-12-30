"""Database models. Schema changes go through Alembic (``server/migrations``)."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from allskyhub_server.ids import uuid7

# Deterministic constraint names so Alembic migrations stay stable.
NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def _tz() -> DateTime:
    return DateTime(timezone=True)


class User(Base):
    __tablename__ = "user_account"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    # Stored lower-cased (see auth.accounts.normalize_email).
    email: Mapped[str] = mapped_column(String(254), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    # How long detections are kept (privacy policy): 30 (default), 90 or 365 days. Above 30
    # the hub also keeps each event's full picture for that long.
    event_keep_days: Mapped[int] = mapped_column(Integer, default=30, server_default="30")
    # Push notifications (roadmap #6), each off until the user switches it on.
    notify_events: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    notify_offline: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Roadmap C2: Kp high enough for the camera's latitude while its sky is clear.
    notify_aurora: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Roadmap C3: a summary of each camera's night in the morning.
    notify_summary: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Roadmap C1: in the evening, when the night ahead looks clear.
    notify_tonight: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # A fireball that may have dropped meteorites, seen by the network near the user's cameras.
    notify_fireball: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Roadmap #15: the notifications above (all but single detections) also by e-mail.
    notify_by_mail: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # SPEC §7.13 (roadmap R1): the camera's rain sensor turned wet; off until switched on.
    notify_rain: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Roadmap N7: when this account started its one free Plus month.
    plus_trial_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    # "owner" (cameras, the default) or "reporter": signed up on /melden/konto only to
    # report the sky brightness from the app; cannot pair cameras (Benjamin, 2026-10-28).
    kind: Mapped[str] = mapped_column(String(16), default="owner", server_default="owner")
    # The app's alerts at a place of the user's choice, rounded to 0.1° (stage 5): aurora
    # sightings and fireballs nearby, a clear night there. Off until set in the app.
    alert_lat: Mapped[float | None] = mapped_column(Float)
    alert_lon: Mapped[float | None] = mapped_column(Float)
    alert_radius_km: Mapped[int] = mapped_column(Integer, default=300, server_default="300")
    alert_tz: Mapped[str | None] = mapped_column(String(64))
    # "de" or "en": mails to the user outside a request (station checked, paused), set at
    # sign-up and by the language switch (i18n.pick, web/lang.py; 2026-11-05).
    lang: Mapped[str] = mapped_column(String(2), default="de", server_default="de")
    notify_aurora_near: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    notify_fireball_near: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false"
    )
    notify_clear_here: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    aurora_near_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    clear_here_night: Mapped[str | None] = mapped_column(String(8))
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())


class EmailConfirmation(Base):
    """A reporter's sign-up link (SHA-256 of the token); the account stays inactive until
    it is opened."""

    __tablename__ = "email_confirmation"

    token_hash: Mapped[bytes] = mapped_column(LargeBinary(32), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    expires_at: Mapped[dt.datetime] = mapped_column(_tz())


class FireballReport(Base):
    """A fireball as a person saw it (stage 5): when, from where (0.1°), where in the sky
    it started and ended, how bright. Matched with the cameras when read."""

    __tablename__ = "fireball_report"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    seen_at: Mapped[dt.datetime] = mapped_column(_tz(), index=True)
    lat: Mapped[float] = mapped_column(Float)
    lon: Mapped[float] = mapped_column(Float)
    start_alt: Mapped[float | None] = mapped_column(Float)
    start_az: Mapped[float | None] = mapped_column(Float)
    end_alt: Mapped[float | None] = mapped_column(Float)
    end_az: Mapped[float | None] = mapped_column(Float)
    brightness: Mapped[str] = mapped_column(String(16))
    details: Mapped[list[str]] = mapped_column(JSONB, default=list)
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())


class AuroraReport(Base):
    """Aurora as a person saw it (stage 5), with an optional photo that shows publicly
    only after an admin approved it (Benjamin, 2026-10-28)."""

    __tablename__ = "aurora_report"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    seen_at: Mapped[dt.datetime] = mapped_column(_tz(), index=True)
    lat: Mapped[float] = mapped_column(Float)
    lon: Mapped[float] = mapped_column(Float)
    naked_eye: Mapped[bool] = mapped_column(Boolean)
    details: Mapped[list[str]] = mapped_column(JSONB, default=list)
    # "none", "pending" (waits for an admin), "approved", "rejected".
    photo: Mapped[str] = mapped_column(String(16), default="none", server_default="none")
    # How the photographer wants to be named (CC BY 4.0); empty: "anonym".
    author: Mapped[str] = mapped_column(String(100), default="", server_default="")
    flags: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())


class AuroraFlag(Base):
    """Someone reported an aurora photo as unsuitable (one flag per account)."""

    __tablename__ = "aurora_flag"

    report_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("aurora_report.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), primary_key=True
    )


class SkyReport(Base):
    """The sky brightness as a person saw it (app "Himmelshelligkeit melden"): the
    faintest stars in a constellation, at a place rounded to 0.1°."""

    __tablename__ = "sky_report"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    at: Mapped[dt.datetime] = mapped_column(_tz(), index=True)
    lat: Mapped[float] = mapped_column(Float)
    lon: Mapped[float] = mapped_column(Float)
    constellation: Mapped[str] = mapped_column(String(3))
    limit_mag: Mapped[float] = mapped_column(Float)
    sqm: Mapped[float] = mapped_column(Float)
    clouds: Mapped[bool] = mapped_column(Boolean)
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())


class WebSession(Base):
    """Server-side session; the cookie carries a token whose SHA-256 is stored here."""

    __tablename__ = "web_session"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    token_hash: Mapped[bytes] = mapped_column(LargeBinary(32), unique=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    csrf_token: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())
    last_seen_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())
    expires_at: Mapped[dt.datetime] = mapped_column(_tz())


class RateLimit(Base):
    """Fixed-window counters (auth.ratelimit)."""

    __tablename__ = "rate_limit"

    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    window_start: Mapped[dt.datetime] = mapped_column(_tz(), primary_key=True)
    count: Mapped[int] = mapped_column(Integer)


class Device(Base):
    """A camera (SPEC §6.2). Known from its first registration; paired while ``owner_id`` is set."""

    __tablename__ = "device"

    # SPEC §6.2: derived from the public key, 26 base32 characters.
    id: Mapped[str] = mapped_column(String(26), primary_key=True)
    public_key: Mapped[bytes] = mapped_column(LargeBinary(32), unique=True)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user_account.id", ondelete="SET NULL"), index=True
    )
    name: Mapped[str] = mapped_column(String(100), default="", server_default="")
    profile: Mapped[str] = mapped_column(String(64))
    agent_version: Mapped[str] = mapped_column(String(64))
    # Unpairing bumps it: tokens of an earlier pairing stop working at once.
    auth_generation: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())
    paired_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    last_seen_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    # Latest `status` and `frame` bodies (SPEC §6.3), as sent.
    last_status: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    last_frame: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # When the latest full image and thumbnail were stored (SPEC §6.5).
    latest_image_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    latest_thumb_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    # When an "offline" push was sent for the current outage (roadmap #6); cleared on reconnect.
    offline_notified_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    # Roadmap C2/C3: last aurora alarm, and the night whose summary went out.
    aurora_notified_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    # SPEC §7.13: when the owner last heard that its rain sensor turned wet.
    rain_notified_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    summary_night: Mapped[str | None] = mapped_column(String(8))
    # Roadmap C1: the night whose evening notice was decided (sent or not).
    tonight_night: Mapped[str | None] = mapped_column(String(8))
    # Roadmap #15: when the owner got an e-mail about this outage (long offline).
    offline_mailed_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    # Onboarding (push/notify.py, 2026-11-25): "one step left" when a paired camera sends
    # nothing, and "how is it going" a week after its first clear night; once each.
    onboard_mailed_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    checkin_mailed_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    # Roadmap C14: health problems (devices/health.py keys) already reported to the owner.
    health_notified: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    # SPEC §6.9: the settings schema from the newest valid `hello`; None for old agents.
    settings_schema: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB)
    # Opt-in public sky page (/sky/<slug>): a random slug, never the device id; switching the
    # page off drops it, so old links stop working.
    public_slug: Mapped[str | None] = mapped_column(String(32), unique=True)
    # What the public page shows and its texts (devices/public.py PublicProfile); None = defaults.
    public_profile: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # The public page also listed on the hub's start page; the owner's choice, kept on the
    # hub only (not part of the profile of SPEC §6.8).
    public_on_home: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # The newest Milky Way picture on the public page (devices/milky_way.py); as above.
    public_milky_way: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # The camera takes part in the network of other owners' cameras: meteors seen together
    # are triangulated with the exact places (devices/meteor_pairs.py), which tells the other
    # owner a lot about where this camera stands. The owner's choice, kept on the hub only.
    network: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # SPEC §10: a connected camera ("station", devices/stations.py) or one of ours; its
    # software, the SHA-256 of its secret and, for indi-allsky only, the secret encrypted
    # with the vault's key (§10.3 signs with it); when the owner agreed to the terms; and
    # the hub's check of its clock (§10.1: trusted, wrong and right frames in a row, the
    # last frames' taken and arrival times).
    kind: Mapped[str] = mapped_column(String(16), default="camera", server_default="camera")
    software: Mapped[str | None] = mapped_column(String(16))
    station_secret_hash: Mapped[bytes | None] = mapped_column(LargeBinary(32))
    station_secret_enc: Mapped[bytes | None] = mapped_column(LargeBinary)
    terms_accepted_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    clock: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # SPEC §10.6 Visibility: a station named in results and lists (else "eine Station im
    # Netz"); the rest of what it shows is ``public_slug`` and ``public_profile``. A station
    # that joined before these choices existed shows nothing publicly until ``public_from``,
    # a week after its owner was told by mail (``public_mailed_at``).
    named: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    public_from: Mapped[dt.datetime | None] = mapped_column(_tz())
    public_mailed_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    # Roadmap N7, "Plus": the longer archive (maintenance.py) until ``plus_until``; a gift
    # (``plus_gift``, set by an admin) never ends. Paid and trial periods come from Paddle.
    plus_until: Mapped[dt.datetime | None] = mapped_column(_tz())
    plus_gift: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # A gift for a term ends here (2026-11-25: a year for feedback); null: it never ends.
    plus_gift_until: Mapped[dt.datetime | None] = mapped_column(_tz())
    # The free trial month (billing/plus.py), once per account; ``plus_until`` covers it too.
    plus_trial_until: Mapped[dt.datetime | None] = mapped_column(_tz())
    # Roadmap H5: Discord webhook and what goes there (devices/discord.py), and the night
    # whose summary was posted.
    discord: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    discord_night: Mapped[str | None] = mapped_column(String(8))
    # Roadmap H9 (SPEC §7.8 By day): list the aircraft crossing the sky by day.
    day_aircraft: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    # SPEC §4.15 "Who stacks": the hub fetches this camera's linear frames and builds its
    # deep stack. Set by the hub's admin.
    stack_linear: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Roadmap H5: the owner's YouTube channel (devices/youtube.py): refresh token, privacy.
    youtube: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # Roadmap #17: the public page under the owner's own domain, set up by a root helper
    # (deploy/domains): state "pending", "active", "failed" or "removing".
    custom_domain: Mapped[str | None] = mapped_column(String(253), unique=True)
    custom_domain_state: Mapped[str | None] = mapped_column(String(10))
    custom_domain_error: Mapped[str | None] = mapped_column(String(300))
    # SPEC §7.4 B: the offline code's Argon2id verifier (never the code itself), whether the
    # device still has to get it (`local_access`, §6.5), and when the owner made it.
    local_access_verifier: Mapped[str | None] = mapped_column(String(512))
    local_access_pending: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false"
    )
    local_access_set_at: Mapped[dt.datetime | None] = mapped_column(_tz())


class DeviceNonce(Base):
    """Single-use challenge (SPEC §6.2), stored as SHA-256."""

    __tablename__ = "device_nonce"

    nonce_hash: Mapped[bytes] = mapped_column(LargeBinary(32), primary_key=True)
    device_id: Mapped[str] = mapped_column(String(26))
    expires_at: Mapped[dt.datetime] = mapped_column(_tz(), index=True)


class PairingCode(Base):
    """SPEC §6.2 step 2: one open code per device at a time."""

    __tablename__ = "pairing_code"
    __table_args__ = (
        # Open codes are unique; claimed ones may repeat later.
        Index(
            "uq_pairing_code_open_code",
            "code",
            unique=True,
            postgresql_where=text("claimed_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    device_id: Mapped[str] = mapped_column(ForeignKey("device.id", ondelete="CASCADE"), index=True)
    code: Mapped[str] = mapped_column(String(6))
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())
    expires_at: Mapped[dt.datetime] = mapped_column(_tz())
    claimed_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    claimed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user_account.id", ondelete="SET NULL")
    )


class DeviceToken(Base):
    """Bearer token of a paired device (SPEC §6.2 step 5), stored as SHA-256."""

    __tablename__ = "device_token"

    token_hash: Mapped[bytes] = mapped_column(LargeBinary(32), primary_key=True)
    device_id: Mapped[str] = mapped_column(ForeignKey("device.id", ondelete="CASCADE"), index=True)
    auth_generation: Mapped[int] = mapped_column(Integer)
    expires_at: Mapped[dt.datetime] = mapped_column(_tz())


class WidgetToken(Base):
    """Roadmap N6: a home-screen widget's read-only key for one camera (latest image and a
    few lines), stored as SHA-256. Separate from the app's token, so a widget, which keeps
    its key outside the app's secure storage, can never do more than show the camera."""

    __tablename__ = "widget_token"

    token_hash: Mapped[bytes] = mapped_column(LargeBinary(32), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    device_id: Mapped[str] = mapped_column(ForeignKey("device.id", ondelete="CASCADE"))
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())
    # Roadmap R3: "widget", "widget_ios" or "home_assistant", one key per camera for each.
    purpose: Mapped[str] = mapped_column(String(20), default="widget", server_default="widget")


class ObsToken(Base):
    """Draft C (2026-11-15): the key of a camera's stream view ``/obs/<key>``, stored as
    SHA-256; one per camera, made and revoked by its owner. It shows the latest image and
    its layers, nothing else, and only while its user still owns the camera."""

    __tablename__ = "obs_token"
    __table_args__ = (UniqueConstraint("device_id", name="uq_obs_token_device_id"),)

    token_hash: Mapped[bytes] = mapped_column(LargeBinary(32), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("user_account.id", ondelete="CASCADE"))
    device_id: Mapped[str] = mapped_column(ForeignKey("device.id", ondelete="CASCADE"))
    # Satellites and balloons give the place away: only when the owner allowed them when
    # making the key; the address can only leave layers out (allsky review of #463).
    place_layers: Mapped[bool] = mapped_column(Boolean, server_default="false")
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())


class TvScreen(Base):
    """Roadmap N14: a television showing the user's cameras on ``/tv``. It makes a secret
    (its cookie, stored here as SHA-256) and shows ``code``; a signed-in user enters the code
    on the phone, which gives the row its ``user_id`` and ends the code. Read only, and only
    cameras its user may see at that moment."""

    __tablename__ = "tv_screen"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_tv_screen_token_hash"),
        UniqueConstraint("code", name="uq_tv_screen_code"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    token_hash: Mapped[bytes] = mapped_column(LargeBinary(32))
    code: Mapped[str | None] = mapped_column(String(6))
    code_expires: Mapped[dt.datetime | None] = mapped_column(_tz())
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    # None: all cameras the user may see, one after the other.
    device_id: Mapped[str | None] = mapped_column(ForeignKey("device.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(60), default="", server_default="")
    events: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    red: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # "de" or "en", as the page on the phone was when connecting; None (connected before
    # 2026-12-26): the account's.
    lang: Mapped[str | None] = mapped_column(String(2))
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())
    last_seen_at: Mapped[dt.datetime | None] = mapped_column(_tz())


class ReadKey(Base):
    """A read-only key for another app's server, e.g. bortle (api/read.py, Benjamin
    2026-11-28), stored as SHA-256; several per camera, made and revoked by its owner on
    the camera page. Shown as ``ahr_`` + token once; ``prefix`` keeps its first 8 characters
    so the owner can tell keys apart. Valid only while its user still owns the camera, and
    deleted with the pairing (devices/pairing.unpair)."""

    __tablename__ = "read_key"

    token_hash: Mapped[bytes] = mapped_column(LargeBinary(32), primary_key=True)
    device_id: Mapped[str] = mapped_column(ForeignKey("device.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("user_account.id", ondelete="CASCADE"))
    label: Mapped[str] = mapped_column(String(60), default="", server_default="")
    prefix: Mapped[str] = mapped_column(String(8), default="", server_default="")
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())
    last_used_at: Mapped[dt.datetime | None] = mapped_column(_tz())


class AppToken(Base):
    """Bearer token of a signed-in app (M3), stored as SHA-256."""

    __tablename__ = "app_token"

    token_hash: Mapped[bytes] = mapped_column(LargeBinary(32), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    # Shown in a future "signed-in devices" list, e.g. "Pixel 8".
    label: Mapped[str] = mapped_column(String(100), default="", server_default="")
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())
    last_used_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())
    expires_at: Mapped[dt.datetime] = mapped_column(_tz())


class Invitation(Base):
    """Accounts exist only by invitation; the link carries a token stored here as SHA-256."""

    __tablename__ = "invitation"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    token_hash: Mapped[bytes] = mapped_column(LargeBinary(32), unique=True)
    email: Mapped[str] = mapped_column(String(254), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())
    expires_at: Mapped[dt.datetime] = mapped_column(_tz())
    used_at: Mapped[dt.datetime | None] = mapped_column(_tz())


class AccessRequest(Base):
    """Someone asks for an account on the public page (/zugang); an admin invites or declines."""

    __tablename__ = "access_request"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    email: Mapped[str] = mapped_column(String(254), index=True)
    name: Mapped[str] = mapped_column(String(100))
    place: Mapped[str] = mapped_column(String(100), default="", server_default="")
    # How far along: access_requests.STAGES.
    stage: Mapped[str] = mapped_column(String(16))
    message: Mapped[str] = mapped_column(String(1000), default="", server_default="")
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())
    # "invited" or "declined"; null while open.
    decision: Mapped[str | None] = mapped_column(String(16))
    decided_at: Mapped[dt.datetime | None] = mapped_column(_tz())


class Frame(Base):
    """A frame the hub asked the device for (SPEC §4.4 metadata) and what it holds of it."""

    __tablename__ = "frame"
    __table_args__ = (UniqueConstraint("device_id", "night_id", "name"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    device_id: Mapped[str] = mapped_column(ForeignKey("device.id", ondelete="CASCADE"))
    night_id: Mapped[str] = mapped_column(String(8))
    name: Mapped[str] = mapped_column(String(128))
    captured_at: Mapped[dt.datetime] = mapped_column(_tz())
    mode: Mapped[str] = mapped_column(String(8))
    exposure_us: Mapped[int] = mapped_column(BigInteger)
    gain: Mapped[float] = mapped_column(Float)
    mean: Mapped[float] = mapped_column(Float)
    sun_elevation: Mapped[float] = mapped_column(Float)
    has_full: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    has_thumb: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # SPEC §4.4 `hdr`: what the frame was fused from (§4.13 moon HDR); null for the others.
    hdr: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # SPEC §4.9 `bad`; null for a good frame and for rows from before 2026-12-21.
    bad: Mapped[str | None] = mapped_column(String(8))
    # SPEC §4.15: the camera has a linear file for this frame (`linear`, with the white
    # balance `wb` {red, blue} to stack it with), and the hub holds it (`has_linear`).
    linear: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    has_linear: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    wb: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # Retention counts from here, not from the device clock (SPEC §4.4: it may be wrong).
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now(), index=True)


class Product(Base):
    """A night product the device announced (SPEC §5.2, §6.3) and what the hub holds of it."""

    __tablename__ = "product"
    __table_args__ = (UniqueConstraint("device_id", "night_id", "name"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    device_id: Mapped[str] = mapped_column(ForeignKey("device.id", ondelete="CASCADE"))
    night_id: Mapped[str] = mapped_column(String(8))
    kind: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(32))
    content_type: Mapped[str] = mapped_column(String(32))
    size: Mapped[int] = mapped_column(BigInteger)
    duration_s: Mapped[float | None] = mapped_column(Float)
    # The device has a thumbnail to offer (always JPEG).
    thumbnail: Mapped[bool] = mapped_column(Boolean)
    has_full: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    has_thumb: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    full_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    # Roadmap H5: the video on the owner's YouTube channel, once uploaded.
    youtube_id: Mapped[str | None] = mapped_column(String(32))
    # Retention counts from the first announcement (privacy policy).
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now(), index=True)


class AircraftPass(Base):
    """Roadmap H9 (SPEC §7.8 By day): an aircraft at least 20° up seen from a camera by day,
    from ADS-B positions alone; under the night id of the date it started (like the day
    products, §5.2)."""

    __tablename__ = "aircraft_pass"
    __table_args__ = (Index("ix_aircraft_pass_device_night", "device_id", "night_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    device_id: Mapped[str] = mapped_column(ForeignKey("device.id", ondelete="CASCADE"))
    night_id: Mapped[str] = mapped_column(String(8))
    icao: Mapped[str] = mapped_column(String(8))
    callsign: Mapped[str | None] = mapped_column(String(10))
    registration: Mapped[str | None] = mapped_column(String(12))
    type_code: Mapped[str | None] = mapped_column(String(8))
    start: Mapped[dt.datetime] = mapped_column(_tz())
    end: Mapped[dt.datetime] = mapped_column(_tz())
    top_at: Mapped[dt.datetime] = mapped_column(_tz())
    top_alt_deg: Mapped[float] = mapped_column(Float)
    top_az_deg: Mapped[float] = mapped_column(Float)
    start_alt_deg: Mapped[float] = mapped_column(Float)
    start_az_deg: Mapped[float] = mapped_column(Float)
    end_alt_deg: Mapped[float] = mapped_column(Float)
    end_az_deg: Mapped[float] = mapped_column(Float)
    alt_m: Mapped[float | None] = mapped_column(Float)
    min_km: Mapped[float] = mapped_column(Float)
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now(), index=True)


class EventRecord(Base):
    """A detection the device reported (SPEC §6.4); upserted by the device's stable id."""

    __tablename__ = "event"
    __table_args__ = (UniqueConstraint("device_id", "event_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    device_id: Mapped[str] = mapped_column(ForeignKey("device.id", ondelete="CASCADE"))
    event_id: Mapped[str] = mapped_column(String(48))
    night_id: Mapped[str] = mapped_column(String(8), index=True)
    kind: Mapped[str] = mapped_column(String(16))
    start: Mapped[dt.datetime] = mapped_column(_tz(), index=True)
    end: Mapped[dt.datetime] = mapped_column(_tz())
    confidence: Mapped[float] = mapped_column(Float)
    has_image: Mapped[bool] = mapped_column(Boolean)
    data: Mapped[dict[str, Any]] = mapped_column(JSONB)
    has_full: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    has_thumb: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # SPEC §6.4 Original frame (roadmap L28): the whole frame the event was found in, and its
    # size in pixels (the picture's window, ``data.crop_*``, is outlined in it).
    has_original: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    original_w: Mapped[int | None] = mapped_column(Integer)
    original_h: Mapped[int | None] = mapped_column(Integer)
    # The owner's verdict: "confirmed" or "false_positive" (e.g. "kein Meteor", an aircraft);
    # exported for tuning the detector.
    label: Mapped[str | None] = mapped_column(String(16))
    # SPEC §6.4 Labels: why it is a false positive (aircraft, satellite, artifact, other);
    # ``labelled_at`` is the label's `at` (also of a removal), the newer one wins.
    label_reason: Mapped[str | None] = mapped_column(String(16))
    labelled_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    # Set on the hub and not yet acknowledged by the camera (`label_event`, SPEC §6.5).
    label_pending: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # SPEC §6.4: set by a matcher (aircraft, §7.8), never over a label, and what it found.
    label_auto: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    label_detail: Mapped[str | None] = mapped_column(String(100))
    # Roadmap H5: already posted to the owner's Discord channel.
    discord_posted: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # SPEC §7.10 (lightning): when the hub compared it with the Lightning Imager's flashes
    # (null: unchecked), and the nearest flash within reach then (null: none).
    li_checked_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    li_km: Mapped[float | None] = mapped_column(Float)
    li_bearing_deg: Mapped[float | None] = mapped_column(Float)
    # Retention counts from the first report (privacy policy).
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now(), index=True)


class LiFlash(Base):
    """A flash Meteosat's Lightning Imager saw over Europe (SPEC §7.10), kept 48 hours."""

    __tablename__ = "li_flash"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    at: Mapped[dt.datetime] = mapped_column(_tz(), index=True)
    lat: Mapped[float] = mapped_column(Float)
    lon: Mapped[float] = mapped_column(Float)


class LiGranule(Base):
    """A Lightning Imager product the hub has read: its time span counts as covered, also
    when it held no flash over Europe (SPEC §7.10)."""

    __tablename__ = "li_granule"

    id: Mapped[str] = mapped_column(String(160), primary_key=True)
    start: Mapped[dt.datetime] = mapped_column(_tz(), index=True)
    end: Mapped[dt.datetime] = mapped_column(_tz())
    flashes: Mapped[int] = mapped_column(Integer)
    read_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())


class PushToken(Base):
    """An app installation that receives push notifications (FCM registration token)."""

    __tablename__ = "push_token"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    token: Mapped[str] = mapped_column(String(4096), unique=True)
    platform: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())


class SkySample(Base):
    """One sky measurement from ``status.sky`` (SPEC §6.3): cloud cover, sky brightness, stars
    and their size (``hfr``).

    One row per measured frame (``at``); the device repeats the last one between frames."""

    __tablename__ = "sky_sample"
    __table_args__ = (UniqueConstraint("device_id", "at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    device_id: Mapped[str] = mapped_column(ForeignKey("device.id", ondelete="CASCADE"))
    night_id: Mapped[str] = mapped_column(String(8), index=True)
    at: Mapped[dt.datetime] = mapped_column(_tz())
    cloud_cover: Mapped[float | None] = mapped_column(Float)
    sqm_mag: Mapped[float | None] = mapped_column(Float)
    stars: Mapped[int | None] = mapped_column(Integer)
    hfr: Mapped[float | None] = mapped_column(Float)  # star size in the zenith, px (draft E)
    # L37: the cloud map (24 cells) gates the brightness map (48 cells) per cell for the
    # night map (devices/brightness.py); both as the device sent them.
    cloud_map: Mapped[list[float | None] | None] = mapped_column(JSONB(none_as_null=True))
    brightness_map: Mapped[list[float | None] | None] = mapped_column(JSONB(none_as_null=True))
    brightness_map_flat: Mapped[str | None] = mapped_column(String(10))
    # Retention counts from arrival at the hub (privacy policy, like thumbnails).
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now(), index=True)


class NightStat(Base):
    """One night of a camera in numbers (roadmap C7), kept after the samples and events
    expire, so statistics reach back years. Removed with the pairing."""

    __tablename__ = "night_stat"

    device_id: Mapped[str] = mapped_column(
        ForeignKey("device.id", ondelete="CASCADE"), primary_key=True
    )
    night_id: Mapped[str] = mapped_column(String(8), primary_key=True)
    clear_hours: Mapped[float | None] = mapped_column(Float)
    best_sqm: Mapped[float | None] = mapped_column(Float)
    # Draft E: the median star size (SPEC §6.3 `hfr`) of the night's clear measurements.
    median_hfr: Mapped[float | None] = mapped_column(Float)
    # ...and the camera that measured it (star_size.camera_key): sizes are in the frame's
    # pixels, so only nights of the same camera are compared. Kept from the first pass.
    hfr_camera: Mapped[str | None] = mapped_column(String(160))
    # L37: sky brightness per cell from the clear moonless frames (devices/brightness.py).
    brightness_map: Mapped[list[float | None] | None] = mapped_column(JSONB(none_as_null=True))
    brightness_map_flat: Mapped[str | None] = mapped_column(String(10))
    meteors: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Radiant-matched meteors per shower (German names), plus "sporadisch".
    showers: Mapped[dict[str, int]] = mapped_column(JSONB, default=dict, server_default="{}")
    aurora: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    storms: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    updated_at: Mapped[dt.datetime] = mapped_column(
        _tz(), server_default=func.now(), onupdate=func.now()
    )


class EstimatedNight(Base):
    """Clear hours of a night estimated by the camera from its timelapse (SPEC §6.3
    ``night_estimate``, §6.7), for nights without measurements. Kept apart from
    ``NightStat``: an estimate is only ever shown marked as one and never enters a
    comparison between cameras, a network figure, a trend or a push. ``clear_hours`` is
    None for a night that cannot be judged. Removed with the pairing."""

    __tablename__ = "estimated_night"

    device_id: Mapped[str] = mapped_column(
        ForeignKey("device.id", ondelete="CASCADE"), primary_key=True
    )
    night_id: Mapped[str] = mapped_column(String(8), primary_key=True)
    clear_hours: Mapped[float | None] = mapped_column(Float)
    method: Mapped[str] = mapped_column(String(32))
    updated_at: Mapped[dt.datetime] = mapped_column(
        _tz(), server_default=func.now(), onupdate=func.now()
    )


class LinearNight(Base):
    """What became of a night's linear frames on the hub (SPEC §4.15, §5.2): a deep stack
    ("built") or none; the frames go three days after ``built_at`` (``cleared_at``)."""

    __tablename__ = "linear_night"

    device_id: Mapped[str] = mapped_column(
        ForeignKey("device.id", ondelete="CASCADE"), primary_key=True
    )
    night_id: Mapped[str] = mapped_column(String(8), primary_key=True)
    state: Mapped[str] = mapped_column(String(8))
    frames: Mapped[int] = mapped_column(Integer)
    note: Mapped[str] = mapped_column(String(128))
    built_at: Mapped[dt.datetime] = mapped_column(_tz())
    cleared_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    # What the stack shows (allskyhub_stack.sights), None when the stars did not fit.
    sights: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class RenderJob(Base):
    """A timelapse or a keogram over several nights, made on the hub from the archive's
    thumbnails (roadmap C8). The file lives with the camera's images."""

    __tablename__ = "render_job"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    device_id: Mapped[str] = mapped_column(ForeignKey("device.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # "timelapse" or "keogram"
    start: Mapped[dt.datetime] = mapped_column(_tz())
    end: Mapped[dt.datetime] = mapped_column(_tz())
    fps: Mapped[int] = mapped_column(Integer, default=25, server_default="25")
    state: Mapped[str] = mapped_column(String(10), default="queued", server_default="queued")
    error: Mapped[str | None] = mapped_column(String(300))
    frames: Mapped[int | None] = mapped_column(Integer)
    size: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())
    finished_at: Mapped[dt.datetime | None] = mapped_column(_tz())


class CameraMember(Base):
    """A camera shared with another account (roadmap C10): ``viewer`` or ``admin``."""

    __tablename__ = "camera_member"

    device_id: Mapped[str] = mapped_column(
        ForeignKey("device.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    role: Mapped[str] = mapped_column(String(10))
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())


class MeteorPair(Base):
    """One meteor seen by two cameras and its trajectory (roadmap C4). ``a`` is the device
    with the smaller id. Kept after the events expire; removed with either pairing."""

    __tablename__ = "meteor_pair"
    __table_args__ = (UniqueConstraint("device_a", "event_a", "device_b", "event_b"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    device_a: Mapped[str] = mapped_column(ForeignKey("device.id", ondelete="CASCADE"), index=True)
    event_a: Mapped[str] = mapped_column(String(64))
    device_b: Mapped[str] = mapped_column(ForeignKey("device.id", ondelete="CASCADE"), index=True)
    event_b: Mapped[str] = mapped_column(String(64))
    at: Mapped[dt.datetime] = mapped_column(_tz())
    high_lat: Mapped[float] = mapped_column(Float)
    high_lon: Mapped[float] = mapped_column(Float)
    high_km: Mapped[float] = mapped_column(Float)
    low_lat: Mapped[float] = mapped_column(Float)
    low_lon: Mapped[float] = mapped_column(Float)
    low_km: Mapped[float] = mapped_column(Float)
    length_km: Mapped[float] = mapped_column(Float)
    convergence_deg: Mapped[float] = mapped_column(Float)
    # The brighter of the two events' `peak` (SPEC §6.4), for fireballs (devices/fireball.py),
    # and whether the fireball alarm for this meteor went out.
    peak: Mapped[float | None] = mapped_column(Float)
    alerted: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # All cameras of the meteor (devices/meteor_pairs.py: solved together; empty before
    # 2026-11-05) and how far the ends may be off (one sigma, km; None: not known).
    cameras: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    high_err_km: Mapped[float | None] = mapped_column(Float)
    low_err_km: Mapped[float | None] = mapped_column(Float)
    # Winds aloft above the end (devices/winds.py: source, run, levels) and the strewn
    # field they give (devices/dark_flight.py: landings, outline); None until fetched.
    wind: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    strewn: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # One of its meteors was sent later (SPEC §10.8): shown as such, never an alarm.
    late: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())


class CloudHeight(Base):
    """One try to measure the cloud base with two cameras (roadmap N10,
    devices/cloud_pairs.py), kept also when it found nothing: how often a pair works is
    what the trial is about. ``a`` is the camera whose two frames gave the clouds' motion."""

    __tablename__ = "cloud_height"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    device_a: Mapped[str] = mapped_column(ForeignKey("device.id", ondelete="CASCADE"), index=True)
    device_b: Mapped[str] = mapped_column(ForeignKey("device.id", ondelete="CASCADE"), index=True)
    at: Mapped[dt.datetime] = mapped_column(_tz(), index=True)
    status: Mapped[str] = mapped_column(String(24))
    baseline_km: Mapped[float] = mapped_column(Float)
    # The lowest layer (None without one) and half its middle half's range.
    height_km: Mapped[float | None] = mapped_column(Float)
    spread_km: Mapped[float | None] = mapped_column(Float)
    # Layers, patches with their directions from both cameras, the frames and how many
    # seconds lay between them.
    result: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")


class NetworkTransient(Base):
    """A new point of light (SPEC §6.4 Transients) and the cameras that saw it the same
    night within 0.5° (roadmap H7, devices/transients.py). ``sightings`` holds
    ``[device_id, event_id]`` pairs; ``notified_at`` is set once the owners heard of it."""

    __tablename__ = "network_transient"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    night_id: Mapped[str] = mapped_column(String(8), index=True)
    ra_deg: Mapped[float] = mapped_column(Float)
    dec_deg: Mapped[float] = mapped_column(Float)
    mag: Mapped[float | None] = mapped_column(Float)
    sightings: Mapped[list[list[str]]] = mapped_column(JSONB, default=list, server_default="[]")
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), default=lambda: dt.datetime.now(dt.UTC))
    notified_at: Mapped[dt.datetime | None] = mapped_column(_tz())


class LateFireball(Base):
    """A fireball its camera's owner sent later (SPEC §10.8): the frame waits here until the
    hub checked it against the stars; an accepted one becomes the meteor ``event_id``."""

    __tablename__ = "late_fireball"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    device_id: Mapped[str] = mapped_column(ForeignKey("device.id", ondelete="CASCADE"), index=True)
    # Mid-exposure, as the owner gave it, and the exposure in seconds.
    taken_at: Mapped[dt.datetime] = mapped_column(_tz())
    exposure_s: Mapped[float] = mapped_column(Float)
    track_px: Mapped[list[list[float]]] = mapped_column(JSONB, default=list)
    width: Mapped[int] = mapped_column(Integer)
    height: Mapped[int] = mapped_column(Integer)
    # "track" (waits for its track), "checking", "accepted", "failed".
    state: Mapped[str] = mapped_column(String(16), default="track", server_default="track")
    # Why it failed (devices/late_fireballs.py REASONS) and what the check found.
    reason: Mapped[str | None] = mapped_column(String(32))
    check: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    event_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())


class PastOrientation(Base):
    """An orientation (SPEC §6.3) a camera had until it was moved (devices/past_orientations.py),
    so that fireballs sent later from before are checked against it (§10.8)."""

    __tablename__ = "past_orientation"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    device_id: Mapped[str] = mapped_column(ForeignKey("device.id", ondelete="CASCADE"), index=True)
    orientation: Mapped[dict[str, Any]] = mapped_column(JSONB)
    # When the hub saw that it no longer held.
    until: Mapped[dt.datetime] = mapped_column(_tz())


class GmnMeteor(Base):
    """A meteor of ours the Global Meteor Network measured too (devices/gmn.py; CC BY 4.0):
    its time, path, speed and orbit. Kept after the event expires, like a pair."""

    __tablename__ = "gmn_meteor"
    __table_args__ = (UniqueConstraint("device_id", "event_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    device_id: Mapped[str] = mapped_column(ForeignKey("device.id", ondelete="CASCADE"), index=True)
    event_id: Mapped[str] = mapped_column(String(64))
    gmn_id: Mapped[str] = mapped_column(String(40))
    at: Mapped[dt.datetime] = mapped_column(_tz())
    shower: Mapped[str | None] = mapped_column(String(8))
    v_init_kms: Mapped[float] = mapped_column(Float)
    v_avg_kms: Mapped[float | None] = mapped_column(Float)
    beg_lat: Mapped[float] = mapped_column(Float)
    beg_lon: Mapped[float] = mapped_column(Float)
    beg_km: Mapped[float] = mapped_column(Float)
    end_lat: Mapped[float] = mapped_column(Float)
    end_lon: Mapped[float] = mapped_column(Float)
    end_km: Mapped[float] = mapped_column(Float)
    duration_s: Mapped[float | None] = mapped_column(Float)
    peak_mag: Mapped[float | None] = mapped_column(Float)
    mass_kg: Mapped[float | None] = mapped_column(Float)
    stations: Mapped[int] = mapped_column(Integer)
    a_au: Mapped[float | None] = mapped_column(Float)
    e: Mapped[float | None] = mapped_column(Float)
    i_deg: Mapped[float | None] = mapped_column(Float)
    q_au: Mapped[float | None] = mapped_column(Float)
    # How far the camera's track lay off GMN's path (degrees), the match's quality.
    offset_deg: Mapped[float] = mapped_column(Float)
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())


class StationSource(Base):
    """A station that joins by its image address (SPEC §10.7): the address, the proof the
    admin checks it by, the review, and how the hub fetches it (devices/image_url.py)."""

    __tablename__ = "station_source"

    device_id: Mapped[str] = mapped_column(
        ForeignKey("device.id", ondelete="CASCADE"), primary_key=True
    )
    url: Mapped[str] = mapped_column(String(2048))
    # pending (waits for an admin), approved (fetched), declined, paused (errors, removal ask)
    state: Mapped[str] = mapped_column(
        String(16), default="pending", server_default="pending", index=True
    )
    proof_text: Mapped[str] = mapped_column(String(2000), default="", server_default="")
    proof_image: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    requested_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())
    reviewed_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    reviewed_by: Mapped[str | None] = mapped_column(String(254))
    reason: Mapped[str] = mapped_column(String(500), default="", server_default="")
    etag: Mapped[str | None] = mapped_column(String(256))
    last_modified: Mapped[str | None] = mapped_column(String(64))
    content_hash: Mapped[bytes | None] = mapped_column(LargeBinary(32))
    next_fetch_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    interval_s: Mapped[int] = mapped_column(Integer, default=30, server_default="30")
    # The last moments the image changed (epoch seconds), for the interval (SPEC §10.7).
    changes: Mapped[list[float]] = mapped_column(JSONB, default=list, server_default="[]")
    errors: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    errors_since: Mapped[dt.datetime | None] = mapped_column(_tz())
    last_error: Mapped[str] = mapped_column(String(200), default="", server_default="")


class StatusSample(Base):
    """The camera's state every few minutes (SPEC §6.3 status), for the charts of exposure,
    gain, temperatures and disk. Kept like thumbnails; removed with the pairing."""

    __tablename__ = "status_sample"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    device_id: Mapped[str] = mapped_column(ForeignKey("device.id", ondelete="CASCADE"))
    at: Mapped[dt.datetime] = mapped_column(_tz())
    mode: Mapped[str | None] = mapped_column(String(8))
    exposure_us: Mapped[int | None] = mapped_column(BigInteger)
    gain: Mapped[float | None] = mapped_column(Float)
    sensor_temp_c: Mapped[float | None] = mapped_column(Float)
    cpu_temp_c: Mapped[float | None] = mapped_column(Float)
    disk_free_pct: Mapped[float | None] = mapped_column(Float)
    # SPEC §7.11 weather sensor and dew heater (roadmap L30), null without them.
    air_temp_c: Mapped[float | None] = mapped_column(Float)
    humidity_pct: Mapped[float | None] = mapped_column(Float)
    dewpoint_c: Mapped[float | None] = mapped_column(Float)
    pressure_hpa: Mapped[float | None] = mapped_column(Float)
    heater_on: Mapped[bool | None] = mapped_column(Boolean)

    __table_args__ = (Index("ix_status_sample_device_id_at", "device_id", "at"),)


class PasswordReset(Base):
    """A "Passwort vergessen" link (roadmap #15): stored as SHA-256, single use, one hour."""

    __tablename__ = "password_reset"

    token_hash: Mapped[bytes] = mapped_column(LargeBinary(32), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    expires_at: Mapped[dt.datetime] = mapped_column(_tz(), index=True)
    used_at: Mapped[dt.datetime | None] = mapped_column(_tz())


class WebHandoff(Base):
    """A link from the app into the web pages (auth/handoff.py): signs the browser in once,
    for one page, valid two minutes; stored as SHA-256 and deleted when used."""

    __tablename__ = "web_handoff"

    token_hash: Mapped[bytes] = mapped_column(LargeBinary(32), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    path: Mapped[str] = mapped_column(String(200))
    expires_at: Mapped[dt.datetime] = mapped_column(_tz(), index=True)


class Subscription(Base):
    """A Plus subscription at Paddle (roadmap N7, billing/paddle.py), as its webhooks last
    described it. Removing the camera keeps the row (``device_id`` None) until Paddle has
    cancelled it."""

    __tablename__ = "subscription"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # Paddle's sub_…
    device_id: Mapped[str | None] = mapped_column(
        ForeignKey("device.id", ondelete="SET NULL"), index=True
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user_account.id", ondelete="SET NULL"), index=True
    )
    customer_id: Mapped[str] = mapped_column(String(64))
    # Paddle's status: trialing, active, past_due, paused or canceled.
    status: Mapped[str] = mapped_column(String(16))
    price_id: Mapped[str] = mapped_column(String(64), default="", server_default="")
    period_end: Mapped[dt.datetime | None] = mapped_column(_tz())
    # Set while a cancellation at the end of the period is scheduled.
    cancel_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    ended_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    # Paddle's occurred_at of the event this row reflects; older events are ignored.
    event_at: Mapped[dt.datetime] = mapped_column(_tz())


class SecurityNotice(Base):
    """A critical warning to the owners of affected cameras (devices/security.py; Benjamin,
    2026-11-30): sent once by push and e-mail, shown on their home page until closed."""

    __tablename__ = "security_notice"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    title_de: Mapped[str] = mapped_column(String(120))
    title_en: Mapped[str] = mapped_column(String(120))
    body_de: Mapped[str] = mapped_column(Text)
    body_en: Mapped[str] = mapped_column(Text)
    # Which devices: "cameras" (ours), "stations" (SharedSky) or "all"; for cameras only
    # agent versions below ``below_version``, for stations only ``software`` (both optional).
    target: Mapped[str] = mapped_column(String(16), default="all", server_default="all")
    below_version: Mapped[str | None] = mapped_column(String(64))
    software: Mapped[str | None] = mapped_column(String(16))
    # SPEC §6.10: cameras whose `status.system.packages` has this package below this
    # Debian version (both or neither).
    package: Mapped[str | None] = mapped_column(String(64))
    package_below: Mapped[str | None] = mapped_column(String(64))
    created_by: Mapped[str] = mapped_column(String(254))
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())
    sent_at: Mapped[dt.datetime | None] = mapped_column(_tz())
    recipients: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    closed_at: Mapped[dt.datetime | None] = mapped_column(_tz())


class YearReviewNotice(Base):
    """The year in review (devices/year_review.py) announced to the owners: once per year,
    marked before sending so a restart never sends twice."""

    __tablename__ = "year_review_notice"

    year: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    sent_at: Mapped[dt.datetime] = mapped_column(_tz())
    recipients: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class NotifyRule(Base):
    """A notification under conditions of the user's own (roadmap N12, push/rules.py), for
    one of the cameras they can see."""

    __tablename__ = "notify_rule"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    device_id: Mapped[str] = mapped_column(ForeignKey("device.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(60))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    spec: Mapped[dict[str, Any]] = mapped_column(JSONB)  # rules.Spec
    by_push: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    by_mail: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # An address of the user's own (push/webhook.py): "json" or "text" (ntfy).
    webhook: Mapped[str | None] = mapped_column(String(500))
    webhook_format: Mapped[str] = mapped_column(String(8), default="json", server_default="json")
    webhook_problem: Mapped[str | None] = mapped_column(String(16))  # of the last message
    last_night: Mapped[str | None] = mapped_column(String(8))  # decided or told: once a night
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())


class NightFavorite(Base):
    """A camera's starred night (roadmap N13, devices/night_archive.py): the hub keeps its
    keogram, star trails, timelapse and best frame until the star is taken away."""

    __tablename__ = "night_favorite"

    device_id: Mapped[str] = mapped_column(
        ForeignKey("device.id", ondelete="CASCADE"), primary_key=True
    )
    night_id: Mapped[str] = mapped_column(String(8), primary_key=True)
    picture: Mapped[str | None] = mapped_column(String(128))  # the frame's name
    created_at: Mapped[dt.datetime] = mapped_column(_tz(), server_default=func.now())


class NightNote(Base):
    """What a user wrote about a night; only they see it."""

    __tablename__ = "night_note"

    device_id: Mapped[str] = mapped_column(
        ForeignKey("device.id", ondelete="CASCADE"), primary_key=True
    )
    night_id: Mapped[str] = mapped_column(String(8), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), primary_key=True
    )
    text: Mapped[str] = mapped_column(String(500))
    updated_at: Mapped[dt.datetime] = mapped_column(
        _tz(), server_default=func.now(), onupdate=func.now()
    )
