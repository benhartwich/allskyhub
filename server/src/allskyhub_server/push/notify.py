"""When to notify whom (roadmap #6, C1, C2, C3, #15): new detections, cameras that went
offline or have a problem, aurora while the camera's sky is clear, the morning summary of
a night and, in the evening, a clear night ahead.

Push needs ``fcm_service_account_file``; e-mail needs ``smtp_host`` and the user's
``notify_by_mail``. Single detections go by push only (a meteor night would flood the
inbox; they are in the morning summary). Per user only what they switched on.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import uuid
from typing import Any, Protocol, cast

from sqlalchemy import Select, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_server.devices import (
    astro,
    events,
    fireball,
    health,
    night_summary,
    public,
    queries,
    security,
    sightings,
    space_weather,
    tonight,
    transients,
    year_review,
)
from allskyhub_server.devices.connections import ConnectionRegistry
from allskyhub_server.devices.discord import Discord
from allskyhub_server.devices.event_text import EVENT_TITLES
from allskyhub_server.devices.events import storm_key
from allskyhub_server.devices.stats import CLEAR_NIGHT_HOURS
from allskyhub_server.devices.tonight import ForecastCache
from allskyhub_server.i18n import pick
from allskyhub_server.mail.send import Mail, Mailer
from allskyhub_server.models import (
    AuroraReport,
    Device,
    EventRecord,
    MeteorPair,
    NetworkTransient,
    NightStat,
    NotifyRule,
    PushToken,
    SecurityNotice,
    SkySample,
    User,
    YearReviewNotice,
)
from allskyhub_server.push import rules
from allskyhub_server.push.fcm import Message
from allskyhub_server.push.webhook import Webhooks

log = logging.getLogger(__name__)

# At most one event notification per camera in this time: aircraft and bursts would spam.
EVENT_QUIET = dt.timedelta(minutes=10)
EVENT_TOO_OLD = dt.timedelta(hours=6)
OFFLINE_AFTER = dt.timedelta(minutes=30)
OFFLINE_CHECK = dt.timedelta(minutes=5)
# Roadmap #15: a long outage also by e-mail, once.
OFFLINE_MAIL_AFTER = dt.timedelta(hours=6)
# Onboarding mails (check_onboarding, check_checkin; Benjamin, 2026-11-25).
ONBOARD_AFTER = dt.timedelta(hours=2)
ONBOARD_WINDOW = dt.timedelta(days=14)  # older pairings are given up, not greeted
ONLINE_LATELY = dt.timedelta(hours=2)  # seen this recently: it waits rather than is gone
CHECKIN_AFTER = dt.timedelta(days=8)  # the evening of the first clear night + a week
CHECKIN_WINDOW = dt.timedelta(days=30)
YEAR_REVIEW_HOUR = 10  # on year_review.REVEAL, local time (UI_ZONE)
# Roadmap C2: at most one aurora alarm per camera in this time; the sky measurement must
# be this fresh (status repeats the last one, SPEC §6.3).
AURORA_QUIET = dt.timedelta(hours=6)
RAIN_QUIET = dt.timedelta(hours=6)  # SPEC §7.13: one rain notice per camera in this time
SKY_FRESH = dt.timedelta(minutes=20)
CLEAR_BELOW = 0.3
# Roadmap C3: the summary goes out this long after sunrise, and not after local noon.
SUMMARY_AFTER_SUNRISE = dt.timedelta(minutes=30)
# Roadmap C1: the evening notice goes out from this long before sunset until dusk, when
# the forecast has a good stretch of at least this length.
TONIGHT_BEFORE_SUNSET = dt.timedelta(hours=1)
TONIGHT_MIN_CLEAR = dt.timedelta(hours=2)
# Roadmap N2: an aurora seen by a network camera alerts cameras this far around it, not
# much further poleward (they would see it themselves), while the sighting is this fresh.
AURORA_NET_KM = 800.0
AURORA_NET_POLEWARD_DEG = 2.0
AURORA_NET_FRESH = dt.timedelta(minutes=30)
# SPEC §6.4 `peak_index`: % of the searched band that is aurora-green.
AURORA_NET_MIN_INDEX = 5
# Fireball alarm: pairs this close in time are the same meteor; members with a camera this
# close to the fall area hear of it.
FIREBALL_SAME = dt.timedelta(seconds=30)
FIREBALL_RADIUS_KM = 300.0
# Stage 5: aurora seen by people near the alert place, at most this often per account.
AURORA_NEAR_QUIET = dt.timedelta(hours=2)


class PushSender(Protocol):
    async def send(self, tokens: list[str], message: Message) -> list[str]: ...


def _both(lang: str, de: str, en: str, between: str = " · ") -> str:
    """English alone for English accounts, else German and English: the account's
    language is German by default and may never have been chosen (2026-11-25)."""
    return en if lang == "en" else f"{de}{between}{en}"


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class Notifier:
    def __init__(self, maker: async_sessionmaker[AsyncSession], sender: PushSender | None) -> None:
        self._maker = maker
        self._sender = sender
        self._last_event: dict[str, dt.datetime] = {}
        self._storms_notified: set[str] = set()
        # Set by the app: the dome hint (roadmap C12) compares with the cloud forecast.
        self.forecast: ForecastCache | None = None
        # Set by the app: e-mail (roadmap #15, C14) and the hub's address for links in it.
        self.mailer: Mailer | None = None
        self.base_url = ""
        self.reply_to = ""  # where replies to the "how is it going" mail go
        # Set by the app: the owner's Discord channel (roadmap H5).
        self.discord: Discord | None = None
        # Set by the app: addresses of the users' own (roadmap N12).
        self.webhooks = Webhooks()
        # Set by the app: who approves aurora photos (settings.admins).
        self.admins: frozenset[str] = frozenset()

    @property
    def enabled(self) -> bool:
        """Push is possible (the app shows its switches only then)."""
        return self._sender is not None

    @property
    def project_id(self) -> str | None:
        """The Firebase project of the sender, for the app's registration."""
        value = getattr(self._sender, "project_id", None)
        return value if isinstance(value, str) else None

    def set_sender(self, sender: PushSender | None) -> None:
        """A new service account from the admin page takes effect at once. In this worker
        only: the hub runs with ``--workers 1``; with more, the others would see a new key
        only after a restart (the same holds for the Turnstile keys)."""
        self._sender = sender

    @property
    def _mail(self) -> bool:
        return self.mailer is not None and self.mailer.enabled

    @property
    def _active(self) -> bool:
        return self._sender is not None or self._mail

    async def _deliver(
        self, db: AsyncSession, user: User, message: Message, *, by_mail: bool = True
    ) -> None:
        """Push to the user's phones; also e-mail if allowed for this kind and wanted."""
        await self._push(db, user, message)
        if by_mail and user.notify_by_mail and self.mailer is not None and self._mail:
            await self.mailer.send(self._as_mail(user.email, message))

    async def _push(self, db: AsyncSession, user: User, message: Message) -> None:
        if self._sender is not None:
            tokens = list(
                await db.scalars(select(PushToken.token).where(PushToken.user_id == user.id))
            )
            dead = await self._sender.send(tokens, message)
            if dead:
                await db.execute(delete(PushToken).where(PushToken.token.in_(dead)))
                await db.commit()

    def _as_mail(self, to: str, message: Message) -> Mail:
        camera, night = message.data.get("camera"), message.data.get("night")
        path = f"/cameras/{camera}" if camera else "/"
        if camera and night:
            path += f"/nights/{night}"
        path = message.data.get("path", path)
        base = self.base_url.rstrip("/")
        return Mail(
            to=to,
            subject=f"allskyhub: {message.title}",
            body=(
                f"{message.title}\n\n{message.body}\n\n{base}{path}\n\n"
                f"Welche Nachrichten per E-Mail kommen, stellst du unter {base}/account ein.\n"
            ),
        )

    async def security(self, notice_id: uuid.UUID, now: dt.datetime | None = None) -> int:
        """A security notice (devices/security.py) to the owners and camera admins of the
        affected devices: push and e-mail, whatever they switched on otherwise, each in
        their language. Sent once; returns (and keeps) how many accounts it reached: a mail
        the server took, or a push to at least one phone."""
        now = now or _now()
        async with self._maker() as db:
            notice = await db.get(SecurityNotice, notice_id)
            if notice is None or notice.sent_at is not None:
                return 0
            notice.sent_at = now  # before sending: a second call does not send twice
            await db.commit()
            users = await security.recipients(db, await security.affected(db, notice))
            base = self.base_url.rstrip("/")
            reached = 0
            for user in users:
                en = user.lang == "en"
                pushed = mailed = False
                title = notice.title_en if en else notice.title_de
                body = notice.body_en if en else notice.body_de
                phones = await db.scalar(
                    select(func.count()).select_from(PushToken).where(PushToken.user_id == user.id)
                )
                if self._sender is not None and phones:
                    try:
                        await self._deliver(
                            db,
                            user,
                            Message(title, body, _data("security", "/", str(notice.id))),
                            by_mail=False,
                        )
                        pushed = True
                    except Exception:
                        log.exception("push: security notice failed")
                if self.mailer is not None and self._mail:
                    footer = (
                        "This message goes to the owners of all affected cameras, whatever "
                        "notifications they switched on."
                        if en
                        else "Diese Nachricht geht an die Besitzer aller betroffenen Kameras, "
                        "unabhängig von den eingestellten Benachrichtigungen."
                    )
                    mailed = await self.mailer.send(
                        Mail(
                            to=user.email,
                            subject=f"allskyhub: {title}",
                            body=f"{title}\n\n{body}\n\n{base}/\n\n{footer}\n",
                            reply_to=self.reply_to,
                        )
                    )
                reached += pushed or mailed
            notice.recipients = reached
            await db.commit()
            return reached

    async def event(self, device_id: str, event_id: str) -> None:
        """A new detection (not a resent one). Called in its own task."""
        if self._sender is None:
            return
        now = _now()
        try:
            async with self._maker() as db:
                row = (
                    await db.execute(
                        select(Device, User, EventRecord)
                        .join(User, User.id == Device.owner_id)
                        .join(EventRecord, EventRecord.device_id == Device.id)
                        .where(Device.id == device_id, EventRecord.event_id == event_id)
                    )
                ).one_or_none()
                if row is None:
                    return
                device, user, event = row
                if not user.notify_events or events.dismissed(event):
                    return
                # Old detections (an import, a camera that was offline for long) are news
                # no more: no push for them.
                if now - event.start > EVENT_TOO_OLD or (event.data or {}).get("imported"):
                    return
                storm = storm_key(event)
                if storm is not None:
                    # Thunderstorms: once per storm, whatever its length.
                    if storm in self._storms_notified:
                        return
                    self._storms_notified.add(storm)
                else:
                    last = self._last_event.get(device_id)
                    if last is not None and now - last < EVENT_QUIET:
                        return
                    self._last_event[device_id] = now
                title = "Gewitter" if storm else EVENT_TITLES.get(event.kind, event.kind)
                await self._deliver(
                    db,
                    user,
                    Message(
                        title=f"{title} über {device.name}",
                        body=f"Erkannt um {event.start.astimezone(_zone()).strftime('%H:%M')} Uhr.",
                        data={
                            "camera": device.id,
                            "night": event.night_id,
                            "event": event.event_id,
                        },
                    ),
                    by_mail=False,
                )
        except Exception:
            log.exception("push: event notification failed")

    async def lifted(self, device_id: str, event_id: str) -> None:
        """SPEC §7.14: an aurora dismissed for a quiet field is possible after all. Told now
        as if it were new; what is too old to be news stays unsaid, as always."""
        await self.event(device_id, event_id)
        if self.discord is not None:
            async with self._maker() as db:
                has_thumb = await db.scalar(
                    select(EventRecord.has_thumb).where(
                        EventRecord.device_id == device_id, EventRecord.event_id == event_id
                    )
                )
            # Without its picture yet, the picture's arrival posts it.
            await self.discord.event(device_id, event_id, picture_arrived=bool(has_thumb))
        await self.aurora_seen(device_id, event_id)

    async def check_offline(self, registry: ConnectionRegistry) -> None:
        """One pass: cameras silent for ``OFFLINE_AFTER`` whose owner wants to know."""
        if self._sender is None:
            return
        cutoff = _now() - OFFLINE_AFTER
        async with self._maker() as db:
            rows = (
                await db.execute(
                    select(Device, User)
                    .join(User, User.id == Device.owner_id)
                    .where(
                        User.notify_offline.is_(True),
                        # Stations (SPEC §10) have no connection to come back on: not yet.
                        Device.kind == "camera",
                        Device.last_seen_at < cutoff,
                        Device.offline_notified_at.is_(None),
                    )
                )
            ).all()
            for device, user in rows:
                if registry.is_online(device.id):
                    continue
                await db.execute(
                    update(Device).where(Device.id == device.id).values(offline_notified_at=_now())
                )
                await db.commit()
                # By e-mail only after hours (check_offline_mail): short outages are common.
                await self._deliver(
                    db,
                    user,
                    Message(
                        title=f"{device.name} ist offline",
                        body="Die Kamera hat sich seit 30 Minuten nicht gemeldet.",
                        data={"camera": device.id},
                    ),
                    by_mail=False,
                )

    async def check_health(
        self, registry: ConnectionRegistry, now: dt.datetime | None = None
    ) -> None:
        """Roadmap C14, one pass: tell owners (who want offline notices) about each new
        problem of a connected camera once, and once when it is gone. Offline itself is
        ``check_offline``."""
        if not self._active:
            return
        now = now or _now()
        async with self._maker() as db:
            rows = (
                await db.execute(
                    select(Device, User)
                    .join(User, User.id == Device.owner_id)
                    .where(User.notify_offline.is_(True), Device.kind == "camera")
                )
            ).all()
            for device, user in rows:
                online = registry.is_online(device.id)
                if not online:
                    continue  # nothing new can be known; keep what was reported
                found = await health.full_check(db, device, online, now, self.forecast)
                problems = {p.key: p for p in found if p.push}  # draft E: focus stays quiet
                before = set(device.health_notified or [])
                new = [p for k, p in problems.items() if k not in before]
                gone = before - problems.keys()
                if not new and not gone:
                    continue
                device.health_notified = sorted(problems)
                await db.commit()
                for problem in new:
                    kind = "Problem" if problem.level == "error" else "Hinweis"
                    await self._deliver(
                        db,
                        user,
                        Message(
                            title=f"{device.name}: {kind}",
                            body=problem.text,
                            data={"camera": device.id},
                        ),
                    )
                if gone and not problems:
                    await self._deliver(
                        db,
                        user,
                        Message(
                            title=f"{device.name} ist wieder in Ordnung",
                            body="Alle Prüfungen sind wieder unauffällig.",
                            data={"camera": device.id},
                        ),
                    )

    async def rain(self, device_id: str) -> None:
        """SPEC §7.13 (roadmap R1): the camera's rain sensor turned wet; owners with
        ``notify_rain`` hear of it at most every ``RAIN_QUIET`` per camera, by e-mail where
        they want it (push once that is on)."""
        if not self._active:
            return
        now = _now()
        try:
            async with self._maker() as db:
                row = (
                    await db.execute(
                        select(Device, User)
                        .join(User, User.id == Device.owner_id)
                        .where(Device.id == device_id, User.notify_rain.is_(True))
                    )
                ).one_or_none()
                if row is None:
                    return
                device, user = row
                if device.rain_notified_at and now - device.rain_notified_at < RAIN_QUIET:
                    return
                device.rain_notified_at = now
                await db.commit()
                await self._deliver(
                    db,
                    user,
                    Message(
                        title=_both(user.lang, f"Regen auf der Kuppel von {device.name}",
                                    f"Rain on the dome of {device.name}"),
                        body=_both(
                            user.lang,
                            "Der Regensensor der Kamera ist nass. Alpaca meldet unsicher, und "
                            "die Heizung trocknet die Kuppel, wenn sie auf Automatisch steht.",
                            "The camera's rain sensor is wet. Alpaca reports unsafe, and the "
                            "heater dries the dome when it is set to automatic.",
                            "\n\n",
                        ),
                        data={"camera": device.id},
                    ),
                )  # fmt: skip
        except Exception:
            log.exception("push: rain notice failed")

    async def unsafe(self, device_id: str) -> None:
        """Roadmap C15: the camera's safety monitor turned unsafe while N.I.N.A. is
        connected; owners with problem notices get it once per change."""
        if not self._active:
            return
        try:
            async with self._maker() as db:
                row = (
                    await db.execute(
                        select(Device, User)
                        .join(User, User.id == Device.owner_id)
                        .where(Device.id == device_id, User.notify_offline.is_(True))
                    )
                ).one_or_none()
                if row is None:
                    return
                device, user = row
                await self._deliver(
                    db,
                    user,
                    Message(
                        title=f"{device.name}: Himmel unsicher",
                        body="Wolken, Regen oder Gewitter: Das Teleskop sollte jetzt pausieren.",
                        data={"camera": device.id},
                    ),
                )
        except Exception:
            log.exception("push: unsafe notice failed")

    async def fireball(self, pair_id: uuid.UUID) -> None:
        """A fireball that may have dropped meteorites (devices/fireball.py): once per
        meteor, to the owners of the cameras that saw it and to network members with a
        camera nearby, each only with ``notify_fireball``."""
        if not self._active:
            return
        try:
            async with self._maker() as db:
                pair = await db.get(MeteorPair, pair_id)
                area = fireball.fall_area(pair) if pair is not None else None
                if pair is None or area is None or pair.alerted:
                    return
                # Three cameras give three pairs of one meteor: one alarm.
                near = await db.scalar(
                    select(MeteorPair.id).where(
                        MeteorPair.alerted.is_(True),
                        MeteorPair.at.between(pair.at - FIREBALL_SAME, pair.at + FIREBALL_SAME),
                    )
                )
                if near is not None:
                    return
                pair.alerted = True
                await db.commit()
                mid = ((area.near[0] + area.far[0]) / 2, (area.near[1] + area.far[1]) / 2)
                rows = (
                    await db.execute(
                        select(Device, User)
                        .join(User, User.id == Device.owner_id)
                        .where(
                            User.notify_fireball.is_(True),
                            (Device.network.is_(True))
                            | Device.id.in_((pair.device_a, pair.device_b)),
                        )
                    )
                ).all()
                # The nearest camera of each user, for the text.
                best: dict[uuid.UUID, tuple[float, tuple[float, float], Device, User]] = {}
                for device, user in rows:
                    place = _place(device)
                    if place is None:
                        continue
                    km = fireball.distance_km(*place, *mid)
                    saw = device.id in (pair.device_a, pair.device_b)
                    if km > FIREBALL_RADIUS_KM and not saw:
                        continue
                    if user.id not in best or km < best[user.id][0]:
                        best[user.id] = (km, place, device, user)
                when = pair.at.astimezone(_zone()).strftime("%H:%M")
                # Stage 5: people with fireball alerts around their chosen place.
                near_users = await db.scalars(
                    select(User).where(
                        User.notify_fireball_near.is_(True), User.alert_lat.is_not(None)
                    )
                )
                for user in near_users:
                    if user.id in best or user.alert_lat is None or user.alert_lon is None:
                        continue
                    here = (user.alert_lat, user.alert_lon)
                    km = fireball.distance_km(*here, *mid)
                    if km > user.alert_radius_km:
                        continue
                    where = fireball.compass(fireball.bearing_deg(*here, *mid))
                    await self._deliver(
                        db,
                        user,
                        Message(
                            title="Feuerkugel in deiner Nähe",
                            body=(
                                f"Um {when} Uhr, vermessen von den Kameras: Ende in "
                                f"{area.end_km:.0f} km Höhe, etwa {km:.0f} km {where} von dir."
                            ),
                            data=_data("fireball_near", f"/feuerkugeln/{pair.id}", str(pair.id)),
                        ),
                        by_mail=False,
                    )
                for km, place, device, user in best.values():
                    where = fireball.compass(fireball.bearing_deg(*place, *mid))
                    await self._deliver(
                        db,
                        user,
                        Message(
                            title="Feuerkugel: Meteoritenfall möglich",
                            body=(
                                f"Um {when} Uhr endete eine Feuerkugel in "
                                f"{area.end_km:.0f} km Höhe. Mögliches Fallgebiet etwa "
                                f"{km:.0f} km {where} von {device.name}."
                            ),
                            data={"fireball": str(pair.id), "path": f"/feuerkugeln/{pair.id}"},
                        ),
                    )
        except Exception:
            log.exception("push: fireball alarm failed")

    async def transient(self, found_id: uuid.UUID) -> None:
        """Roadmap H7: a new point of light that two cameras saw the same night
        (devices/transients.py); once, to the owners of the cameras that saw it, each
        only with ``notify_events`` (by e-mail where wanted, push once that is on)."""
        if not self._active:
            return
        try:
            async with self._maker() as db:
                row = await db.get(NetworkTransient, found_id)
                if row is None:
                    return
                seen = transients.cameras(row)
                told: set[uuid.UUID] = set()
                for device_id in seen:
                    pair = (
                        await db.execute(
                            select(Device, User)
                            .join(User, User.id == Device.owner_id)
                            .where(Device.id == device_id, User.notify_events.is_(True))
                        )
                    ).one_or_none()
                    if pair is None or pair[1].id in told:
                        continue
                    device, user = pair
                    told.add(user.id)
                    event_id = next(s[1] for s in row.sightings if s[0] == device_id)
                    mag = f", {row.mag:.1f} mag" if row.mag is not None else ""
                    where = f"RA {row.ra_deg:.2f}°, Dec {row.dec_deg:+.2f}°{mag}"
                    await self._deliver(
                        db,
                        user,
                        Message(
                            title=_both(
                                user.lang,
                                f"Neuer Lichtpunkt am Himmel über {device.name}",
                                f"New point of light in the sky over {device.name}",
                            ),
                            body=_both(
                                user.lang,
                                f"{len(seen)} Kameras sehen heute Nacht an derselben Stelle "
                                f"einen Lichtpunkt, den kein Sternkatalog kennt ({where}). "
                                "Vielleicht eine Nova oder ein heller Komet; noch nicht mit "
                                "bekannten Objekten abgeglichen.",
                                f"{len(seen)} cameras see a point of light tonight at the "
                                f"same place that no star catalogue knows ({where}). Perhaps "
                                "a nova or a bright comet; not checked against known objects "
                                "yet.",
                                "\n\n",
                            ),
                            data={
                                "camera": device.id,
                                "night": row.night_id,
                                "event": event_id,
                            },
                        ),
                    )
        except Exception:
            log.exception("push: transient notification failed")

    async def aurora(self, device_id: str, kp: space_weather.KpCache) -> None:
        """Roadmap C2, after a status with a sky measurement: Kp at or above the rule of
        thumb for the camera's latitude while its own sky is clear and dark."""
        if not self._active:
            return
        now = _now()
        try:
            async with self._maker() as db:
                row = (
                    await db.execute(
                        select(Device, User)
                        .join(User, User.id == Device.owner_id)
                        .where(Device.id == device_id, User.notify_aurora.is_(True))
                    )
                ).one_or_none()
                if row is None:
                    return
                device, user = row
                place = _place(device)
                if place is None or not _clear_and_dark(device, now):
                    return
                lat = place[0]
                if device.aurora_notified_at and now - device.aurora_notified_at < AURORA_QUIET:
                    return
                forecast = await kp.get()
                need = space_weather.needed_kp(float(lat))
                if forecast is None or forecast.now is None or forecast.now < need:
                    return
                device.aurora_notified_at = now
                await db.commit()
                kp_text = f"{forecast.now:.1f}".replace(".", ",")
                await self._deliver(
                    db,
                    user,
                    Message(
                        title=f"Polarlicht möglich über {device.name}",
                        body=f"Kp {kp_text} (hier ab etwa {need:.0f}) und der Himmel ist klar.",
                        data={"camera": device.id},
                    ),
                )
        except Exception:
            log.exception("push: aurora alarm failed")

    async def aurora_seen(self, device_id: str, event_id: str) -> None:
        """Roadmap N2: a network camera sees aurora (its own detection, not a forecast).
        Owners of cameras up to ``AURORA_NET_KM`` away and not much further poleward, whose
        sky is clear and dark, hear of it, at most once per ``AURORA_QUIET`` per camera
        (shared with the Kp alarm)."""
        if not self._active:
            return
        now = _now()
        try:
            async with self._maker() as db:
                source = await db.get(Device, device_id)
                event = await db.scalar(
                    select(EventRecord).where(
                        EventRecord.device_id == device_id, EventRecord.event_id == event_id
                    )
                )
                if source is None or event is None or not source.network:
                    return
                if not _aurora_sighting(event, now):
                    return
                origin = _place(source)
                if origin is None:
                    return
                rows = (
                    await db.execute(
                        select(Device, User)
                        .join(User, User.id == Device.owner_id)
                        .where(User.notify_aurora.is_(True), Device.id != device_id)
                    )
                ).all()
                for device, user in rows:
                    place = _place(device)
                    if place is None or place[0] * origin[0] <= 0:
                        continue  # no place, or the other hemisphere
                    if abs(place[0]) > abs(origin[0]) + AURORA_NET_POLEWARD_DEG:
                        continue
                    km = fireball.distance_km(*origin, *place)
                    if km > AURORA_NET_KM or not _clear_and_dark(device, now):
                        continue
                    if device.aurora_notified_at and now - device.aurora_notified_at < AURORA_QUIET:
                        continue
                    # Its own camera sees it already: that is its own news.
                    own = await db.scalar(
                        select(EventRecord.event_id).where(
                            EventRecord.device_id == device.id,
                            EventRecord.kind == "aurora",
                            EventRecord.end >= now - AURORA_NET_FRESH,
                        )
                    )
                    if own is not None:
                        continue
                    device.aurora_notified_at = now
                    await db.commit()
                    where = fireball.compass(fireball.bearing_deg(*place, *origin))
                    pole = "Norden" if place[0] > 0 else "Süden"
                    await self._deliver(
                        db,
                        user,
                        Message(
                            title=f"Polarlicht gesichtet, Himmel klar über {device.name}",
                            body=(
                                f"Eine Kamera etwa {km:.0f} km {where} sieht gerade "
                                f"Polarlicht. Bei dir ist es klar: Blick tief nach {pole}."
                            ),
                            data={"camera": device.id},
                        ),
                    )
        except Exception:
            log.exception("push: aurora network alarm failed")

    async def check_morning(self, now: dt.datetime | None = None) -> None:
        """Roadmap C3, one pass: send each camera's summary of the night once, in the
        morning after sunrise at the camera."""
        if not self._active:
            return
        now = now or _now()
        async with self._maker() as db:
            rows = (
                await db.execute(
                    select(Device, User)
                    .join(User, User.id == Device.owner_id)
                    # Stations (SPEC §10) get their own notices with their pages.
                    .where(User.notify_summary.is_(True), Device.kind == "camera")
                )
            ).all()
            for device, user in rows:
                settings = cast(dict[str, Any], (device.last_status or {}).get("settings") or {})
                lat, lon = settings.get("latitude"), settings.get("longitude")
                if not isinstance(lat, int | float) or not isinstance(lon, int | float):
                    continue
                zone = tonight.zone_for(settings.get("timezone"))
                night_id = night_summary.last_night_id(now, zone)
                if device.summary_night == night_id:
                    continue
                evening = dt.datetime.strptime(night_id, "%Y%m%d").replace(hour=12, tzinfo=zone)
                sunrise = astro.night_after(evening.astimezone(dt.UTC), lat, lon).sunrise
                local = now.astimezone(zone)
                if sunrise is None or now < sunrise + SUMMARY_AFTER_SUNRISE:
                    continue
                device.summary_night = night_id
                await db.commit()
                if local.hour >= 12:
                    continue  # too late to be news (hub was down in the morning)
                summary = await night_summary.summarize(db, device.id, night_id)
                if summary.empty:
                    continue
                data = {"camera": device.id, "night": night_id}
                if summary.best is not None:
                    data["event"] = summary.best.event_id
                await self._deliver(
                    db,
                    user,
                    Message(title=f"Die Nacht über {device.name}", body=summary.line(), data=data),
                )

    async def check_tonight(self, now: dt.datetime | None = None) -> None:
        """Roadmap C1, one pass: in the evening (from an hour before sunset until dusk) tell
        owners once per night and camera when the forecast has a clear, dark stretch of
        at least ``TONIGHT_MIN_CLEAR``. Nothing on cloudy nights."""
        if not self._active or self.forecast is None:
            return
        now = now or _now()
        async with self._maker() as db:
            rows = (
                await db.execute(
                    select(Device, User)
                    .join(User, User.id == Device.owner_id)
                    .where(User.notify_tonight.is_(True), Device.kind == "camera")
                )
            ).all()
            for device, user in rows:
                result = await tonight.for_device(self.forecast, device.last_status, now)
                if result is None or result.night.sunset is None:
                    continue
                night, sunset = result.night, result.night.sunset
                night_id = sunset.astimezone(result.zone).strftime("%Y%m%d")
                if device.tonight_night == night_id or now < sunset - TONIGHT_BEFORE_SUNSET:
                    continue
                device.tonight_night = night_id
                await db.commit()
                if night.dusk is None or now > night.dusk or result.best is None:
                    continue
                if result.best[1] - result.best[0] < TONIGHT_MIN_CLEAR:
                    continue
                moon = (
                    f"Mond: {result.moon_phase}, {night.moon_illumination * 100:.0f} % beleuchtet."
                )
                await self._deliver(
                    db,
                    user,
                    Message(
                        title=f"Heute Nacht klar über {device.name}",
                        body=f"{result.summary} {moon}",
                        data={"camera": device.id},
                    ),
                )

    async def aurora_near(self, report_id: uuid.UUID) -> None:
        """Stage 5: a person reports aurora; tell those whose alert place is within their
        radius, at most once per ``AURORA_NEAR_QUIET``. Push only."""
        if self._sender is None:
            return
        now = _now()
        try:
            async with self._maker() as db:
                report = await db.get(AuroraReport, report_id)
                if report is None:
                    return
                users = await db.scalars(
                    select(User).where(
                        User.notify_aurora_near.is_(True),
                        User.alert_lat.is_not(None),
                        User.id != report.user_id,
                    )
                )
                for user in users:
                    if user.alert_lat is None or user.alert_lon is None:
                        continue
                    if user.aurora_near_at and now - user.aurora_near_at < AURORA_NEAR_QUIET:
                        continue
                    here = (user.alert_lat, user.alert_lon)
                    if sightings.distance_km(here, (report.lat, report.lon)) > user.alert_radius_km:
                        continue
                    found = await sightings.aurora_near(
                        db, here, now - dt.timedelta(hours=1), user.alert_radius_km
                    )
                    eye = sum(r.naked_eye for r, _ in found)
                    nearest = sightings.step_km(
                        found[0][1] if found else 0, sightings.AURORA_STEP_KM
                    )
                    user.aurora_near_at = now
                    await db.commit()
                    body = (
                        f"{len(found)} Meldung{'en' if len(found) != 1 else ''} im Umkreis, "
                        f"die nächste bis {nearest} km entfernt"
                        + (f", {eye} mit bloßem Auge" if eye else ", auf Fotos")
                        + ". Schau Richtung Pol!"
                    )
                    await self._deliver(
                        db,
                        user,
                        Message(
                            title="Polarlicht gesichtet",
                            body=body,
                            data=_data("aurora_near", "/sightings/aurora", str(report.id)),
                        ),
                        by_mail=False,
                    )
        except Exception:
            log.exception("push: aurora sighting failed")

    async def photo_to_review(self, report_id: uuid.UUID) -> None:
        """A mail to the admins: an aurora photo waits for approval."""
        if self.mailer is None or not self._mail or not self.admins:
            return
        base = self.base_url.rstrip("/")
        for to in sorted(self.admins):
            await self.mailer.send(
                Mail(
                    to=to,
                    subject="allskyhub: Polarlicht-Foto zur Freigabe",
                    body=f"Ein Foto aus der App wartet auf Freigabe:\n\n{base}/admin#fotos\n",
                )
            )

    async def check_clear_here(self, now: dt.datetime | None = None) -> None:
        """Stage 5, like ``check_tonight`` but at the app's alert place: once per night,
        in the evening, when the forecast has a clear, dark stretch there."""
        if self._sender is None or self.forecast is None:
            return
        now = now or _now()
        async with self._maker() as db:
            users = list(
                await db.scalars(
                    select(User).where(
                        User.notify_clear_here.is_(True), User.alert_lat.is_not(None)
                    )
                )
            )
            for user in users:
                if user.alert_lat is None or user.alert_lon is None:
                    continue
                lat, lon = user.alert_lat, user.alert_lon
                zone = tonight.zone_for(user.alert_tz)
                result = tonight.build(now, lat, lon, zone, await self.forecast.get(lat, lon))
                night = result.night
                if night.sunset is None:
                    continue
                night_id = night.sunset.astimezone(zone).strftime("%Y%m%d")
                if user.clear_here_night == night_id or now < night.sunset - TONIGHT_BEFORE_SUNSET:
                    continue
                user.clear_here_night = night_id
                await db.commit()
                if night.dusk is None or now > night.dusk or result.best is None:
                    continue
                if result.best[1] - result.best[0] < TONIGHT_MIN_CLEAR:
                    continue
                await self._deliver(
                    db,
                    user,
                    Message(
                        title="Heute Nacht klar bei dir",
                        body=result.summary,
                        data=_data("clear_night", "/sky", night_id),
                    ),
                    by_mail=False,
                )

    async def check_rules(self, now: dt.datetime | None = None) -> None:
        """Roadmap N12, one pass: the users' own rules (push/rules.py), each at most once a
        night. An evening rule is decided like ``check_tonight``; an "at once" rule is
        looked at again and again until it fits."""
        now = now or _now()
        outside: list[tuple[uuid.UUID, str, str, Message, str]] = []
        async with self._maker() as db:
            ids = list(
                await db.scalars(
                    select(NotifyRule.id)
                    .join(Device, Device.id == NotifyRule.device_id)
                    .where(NotifyRule.enabled.is_(True), Device.kind == "camera")
                )
            )
        for rule_id in ids:
            try:
                async with self._maker() as db:
                    rule = await db.get(NotifyRule, rule_id)
                    device = await db.get(Device, rule.device_id) if rule else None
                    user = await db.get(User, rule.user_id) if rule else None
                    if rule is None or device is None or user is None:
                        continue  # deleted meanwhile
                    message = await self._rule_message(db, rule, device, user, now)
                    if message is None:
                        continue
                    if rule.webhook:
                        link = f"{self.base_url.rstrip('/')}/cameras/{device.id}"
                        outside.append((rule.id, rule.webhook, rule.webhook_format, message, link))
                    if rule.by_push:
                        await self._push(db, user, message)
                    if rule.by_mail and self.mailer is not None and self._mail:
                        await self.mailer.send(self._as_mail(user.email, message))
            except Exception:  # one rule must not keep the others from speaking
                log.exception("rule failed", extra={"rule": str(rule_id)})
        # Slow or dead addresses together, after the others.
        problems = await asyncio.gather(
            *(self.webhooks.send(url, form, m, link) for _, url, form, m, link in outside)
        )
        if outside:
            async with self._maker() as db:
                for (rule_id, *_), problem in zip(outside, problems, strict=True):
                    await db.execute(
                        update(NotifyRule)
                        .where(NotifyRule.id == rule_id)
                        .values(webhook_problem=problem)
                    )
                await db.commit()

    async def test_rule(self, db: AsyncSession, rule: NotifyRule, user: User) -> str | None:
        """Sends the rule's own words in every way chosen; the own address's problem."""
        text = rules.sentence(rules.Spec.model_validate(rule.spec), user.lang == "en")
        message = Message(
            title=f"Test: {rule.name}",
            body=text,
            data={**_data("rule", f"/cameras/{rule.device_id}", f"{rule.id}-test"),
                  "camera": rule.device_id},
        )  # fmt: skip
        if rule.by_push:
            await self._push(db, user, message)
        if rule.by_mail and self.mailer is not None and self._mail:
            await self.mailer.send(self._as_mail(user.email, message))
        if not rule.webhook:
            return None
        link = f"{self.base_url.rstrip('/')}/cameras/{rule.device_id}"
        problem = await self.webhooks.send(rule.webhook, rule.webhook_format, message, link)
        rule.webhook_problem = problem
        await db.commit()
        return problem

    async def _rule_message(
        self, db: AsyncSession, rule: NotifyRule, device: Device, user: User, now: dt.datetime
    ) -> Message | None:
        """What to say now, or None; notes the night once it is decided."""
        place = _place(device)
        if place is None or await queries.role_of(db, user.id, device) is None:
            return None  # no location yet, or the camera is not shared with them any more
        spec = rules.Spec.model_validate(rule.spec)
        settings: dict[str, Any] = (device.last_status or {}).get("settings") or {}
        zone = tonight.zone_for(settings.get("timezone"))
        night = tonight.night_now(now, *place, zone)
        if night.sunset is None:
            return None
        night_id = night.sunset.astimezone(zone).strftime("%Y%m%d")
        if rule.last_night == night_id:
            return None
        en = user.lang == "en"
        if spec.when == "evening":
            if self.forecast is None or now < night.sunset - TONIGHT_BEFORE_SUNSET:
                return None
            forecast = await self.forecast.get(*place)
            result = tonight.build(now, *place, zone, forecast)
            if night.dusk is not None and now <= night.dusk and not any(
                h.clouds is not None for h in result.hours
            ):  # fmt: skip
                return None  # no forecast right now: look again
            rule.last_night = night_id
            await db.commit()
            if night.dusk is None or night.dawn is None or now > night.dusk:
                return None
            window = rules.evening_window(spec, [(h.at, h.clouds) for h in result.hours], *place)
            if window is None:
                return None
            start, end = max(window[0], night.dusk), min(window[1], night.dawn)
            clock = [t.astimezone(zone).strftime("%H:%M") for t in (start, end)]
            title = pick(
                user.lang,
                f"{rule.name}: {clock[0]} bis {clock[1]} Uhr",
                f"{rule.name}: {clock[0]} to {clock[1]}",
            )
            facts = [
                pick(user.lang, f"Vorhersage für {device.name}", f"Forecast for {device.name}")
            ]
            if spec.object:
                steps = [start + (end - start) * i / 8 for i in range(9)]
                highest = max(rules.altitude(spec.object, t, *place) for t in steps)
                name = rules.object_name(spec.object, en)
                facts.append(
                    pick(
                        user.lang, f"{name} bis {highest:.0f}° hoch", f"{name} up to {highest:.0f}°"
                    )
                )
        else:
            samples = [
                rules.Sample(at, clouds, sqm)
                for at, clouds, sqm in await db.execute(
                    select(SkySample.at, SkySample.cloud_cover, SkySample.sqm_mag)
                    .where(
                        SkySample.device_id == device.id,
                        SkySample.at >= now - rules.WINDOW,
                        SkySample.at <= now,
                    )
                    .order_by(SkySample.at)
                )
            ]
            if not rules.fits_now(spec, samples, now, *place):
                return None
            rule.last_night = night_id
            await db.commit()
            title = f"{rule.name}: {pick(user.lang, 'jetzt', 'now')}"
            facts = [pick(user.lang, f"Gemessen von {device.name}", f"Measured by {device.name}")]
            last = samples[-1]
            if last.clouds is not None:
                facts.append(
                    pick(user.lang, f"{last.clouds:.0%} Wolken".replace("%", " %"),
                         f"{last.clouds:.0%} clouds")
                )  # fmt: skip
            if last.sqm is not None:
                facts.append(f"{rules.number(last.sqm, en)} mag")
            if spec.object:
                name = rules.object_name(spec.object, en)
                high = rules.altitude(spec.object, now, *place)
                facts.append(pick(user.lang, f"{name} {high:.0f}° hoch", f"{name} at {high:.0f}°"))
        data = _data("rule", f"/cameras/{device.id}", f"{rule.id}-{night_id}")
        return Message(title, " · ".join(facts), {**data, "camera": device.id})

    async def check_offline_mail(
        self, registry: ConnectionRegistry, now: dt.datetime | None = None
    ) -> None:
        """Roadmap C14/#15: an e-mail once per outage when a camera is silent for hours,
        for owners who want to hear about problems. Push may not reach a phone for that long."""
        if self.mailer is None or not self.mailer.enabled:
            return
        now = now or _now()
        async with self._maker() as db:
            rows = (
                await db.execute(
                    select(Device, User)
                    .join(User, User.id == Device.owner_id)
                    .where(
                        User.notify_offline.is_(True),
                        Device.kind == "camera",
                        Device.last_seen_at < now - OFFLINE_MAIL_AFTER,
                        Device.offline_mailed_at.is_(None),
                    )
                )
            ).all()
            for device, user in rows:
                if registry.is_online(device.id):
                    continue
                device.offline_mailed_at = now
                await db.commit()
                hours = int((now - (device.last_seen_at or now)).total_seconds() // 3600)
                await self.mailer.send(
                    Mail(
                        to=user.email,
                        subject=f"allskyhub: {device.name} ist seit {hours} Stunden offline",
                        body=(
                            f"Hallo,\n\ndeine Kamera „{device.name}“ hat sich seit {hours} "
                            "Stunden nicht beim Hub gemeldet. Sie nimmt weiter auf, wenn nur das "
                            "Netz fehlt; Strom, WLAN oder Router sind die üblichen Ursachen.\n\n"
                            "Sobald sie wieder verbunden ist, holt der Hub nach, was fehlt.\n\n"
                            "allskyhub\n"
                        ),
                    )
                )

    async def check_station_notice(self, now: dt.datetime | None = None) -> None:
        """SPEC §10.6 Visibility: owners of stations that joined before the choices hear once
        that their station goes public a week later, and how to change it; a week after the
        mail went out, it does. Without mail (none set up, or sending failed) it stays as it
        was and the mail is tried again."""
        now = now or _now()
        async with self._maker() as db:
            rows = (
                await db.execute(
                    select(Device, User)
                    .join(User, User.id == Device.owner_id)
                    .where(Device.kind == "station", Device.public_from.is_not(None))
                )
            ).all()
            for device, user in rows:
                if public.go_public(device, now):
                    await db.commit()
                    continue
                if device.public_mailed_at is not None or self.mailer is None or not self._mail:
                    continue
                start = now + public.NOTICE
                if not await self.mailer.send(self._station_notice(device, user, start)):
                    continue
                device.public_from, device.public_mailed_at = start, now
                await db.commit()

    def _station_notice(self, device: Device, user: User, start: dt.datetime) -> Mail:
        link = f"{self.base_url.rstrip('/')}/stationen/{device.id}#oeffentlich"
        day = start.astimezone(_zone()).strftime("%d.%m.%Y")
        return Mail(
            to=user.email,
            subject=pick(
                user.lang,
                f"SharedSky: {device.name} wird ab {day} öffentlich gezeigt",
                f"SharedSky: {device.name} will be shown publicly from {day}",
            ),
            body=pick(
                user.lang,
                f"Hallo,\n\nSharedSky zeigt ab jetzt, wer mitmacht: auf der Seite „Das Netz“, "
                f"auf einer Karte und mit einer öffentlichen Seite pro Station. Deine Station "
                f"„{device.name}“ erscheint dort ab {day}: mit Namen, auf der Karte (der Ort "
                f"auf etwa 10 km gerundet) und mit einer eigenen Seite mit Himmel und Meteoren. "
                f"Bilder zeigt der Hub nur, wenn du es einschaltest.\n\n"
                f"Wenn du das anders möchtest, stell es hier ein:\n{link}\n\nallskyhub\n",
                f'Hello,\n\nSharedSky now shows who takes part: on the page "The network", '
                f'on a map and with a public page per station. Your station "{device.name}" '
                f"appears there from {day}: with its name, on the map (its place rounded to "
                f"about 10 km) and with its own page with the sky and meteors. The hub shows "
                f"images only if you switch them on.\n\n"
                f"If you would like it otherwise, set it here:\n{link}\n\nallskyhub\n",
            ),
        )

    async def check_onboarding(self, now: dt.datetime | None = None) -> None:
        """2026-11-25: a camera paired ``ONBOARD_AFTER`` ago that has sent nothing (no
        status, no picture), or reports what it waits for (SPEC §6.3 ``waiting``), gets
        its owner one mail with what to do. Once per pairing; without mail it is tried
        again."""
        if self.mailer is None or not self._mail:
            return
        now = now or _now()
        async with self._maker() as db:
            rows = (
                await db.execute(
                    select(Device, User)
                    .join(User, User.id == Device.owner_id)
                    .where(
                        Device.kind == "camera",
                        Device.onboard_mailed_at.is_(None),
                        Device.paired_at < now - ONBOARD_AFTER,
                        Device.paired_at > now - ONBOARD_WINDOW,
                        Device.latest_image_at.is_(None),
                        Device.latest_thumb_at.is_(None),
                    )
                )
            ).all()
            for device, user in rows:
                waiting = cast(dict[str, Any], (device.last_status or {}).get("waiting") or {})
                if device.last_status is not None and not waiting:
                    continue  # it reports and does not wait: frames are on their way
                seen = device.last_seen_at
                offline = seen is None or seen < now - ONLINE_LATELY
                mail = self._onboarding(device, user, waiting, offline=offline and not waiting)
                if not await self.mailer.send(mail):
                    continue
                device.onboard_mailed_at = now
                await db.commit()

    def _onboarding(
        self, device: Device, user: User, waiting: dict[str, Any], *, offline: bool = False
    ) -> Mail:
        name = device.name or "Allsky-Kamera"
        error = str(waiting.get("message") or "")[:200]
        if offline:
            de_step = (
                "Sie hat sich seit der Kopplung aber nicht mehr beim Hub gemeldet. Meist "
                "fehlt Strom oder WLAN: Ist der Pi eingeschaltet und im Netz? Nach dem "
                "Einschalten meldet er sich innerhalb einer Minute; danach in der "
                "allskyhub-App die Einrichtung abschließen (Standort)."
            )
            en_step = (
                "But it has not been in touch with the hub since the pairing. Usually power "
                "or Wi-Fi is missing: is the Pi switched on and on the network? Once on, it "
                "connects within a minute; then finish the setup in the allskyhub app "
                "(location)."
            )
        elif waiting.get("reason") == "camera":
            de_step = (
                f"Die Kamera meldet einen Fehler beim Aufnehmen:\n  {error}\n\nMeist hilft es, "
                "das Kamerakabel am Pi zu prüfen und den Pi neu zu starten. Hilft das nicht, "
                "antworte auf diese Mail mit der Fehlermeldung."
            )
            en_step = (
                f"The camera reports an error when capturing:\n  {error}\n\nUsually it "
                "helps to check the camera cable at the Pi and to restart the Pi. If that does "
                "not help, reply to this mail with the error."
            )
        else:
            de_step = (
                "Ihr fehlen noch Standort und Zeitzone aus der Einrichtung; ohne den Standort "
                "weiß sie nicht, wann es Nacht wird.\n\nSo geht es weiter: Öffne die "
                "allskyhub-App, tippe auf deine Kamera und schließe die Einrichtung ab. Den "
                "Standort kannst du vom Handy übernehmen. Danach nimmt die Kamera innerhalb "
                "weniger Sekunden auf."
            )
            en_step = (
                "It still needs its location and time zone from the setup; without the "
                "location it does not know when night begins.\n\nWhat to do: open the "
                "allskyhub app, tap your camera and finish the setup. You can take the "
                "location from your phone. The camera then starts capturing within a few "
                "seconds."
            )
        de = (
            f"Hallo,\n\ndanke, dass du deine Kamera „{name}“ bei allskyhub gekoppelt hast! "
            f"{'' if offline else 'Sie ist verbunden, nimmt aber noch keine Bilder auf. '}"
            f"{de_step}\n\n"
            "Fragen? Antworte einfach auf diese Mail.\n\nallskyhub\n"
        )
        en = (
            f'Hello,\n\nthank you for pairing your camera "{name}" with allskyhub! '
            f"{'' if offline else 'It is connected but not taking pictures yet. '}"
            f"{en_step}\n\n"
            "Questions? Just reply to this mail.\n\nallskyhub\n"
        )
        return Mail(
            to=user.email,
            subject=_both(
                user.lang,
                f"allskyhub: {name} – ein Schritt fehlt noch",
                f"allskyhub: {name} – one step left",
            ),
            body=_both(user.lang, de, en, "\n---\n\n"),
            reply_to=self.reply_to,
        )

    async def check_checkin(self, now: dt.datetime | None = None) -> None:
        """2026-11-25: a week after a camera's first clear night (``CLEAR_NIGHT_HOURS``), its
        owner hears how it went so far and is asked for feedback (replies go to
        ``reply_to``). Once per pairing; only for first nights within ``CHECKIN_WINDOW``,
        so cameras that were running long before this mail existed get none."""
        if self.mailer is None or not self._mail:
            return
        now = now or _now()
        async with self._maker() as db:
            first = (
                select(NightStat.device_id, func.min(NightStat.night_id).label("night"))
                .where(NightStat.clear_hours >= CLEAR_NIGHT_HOURS)
                .group_by(NightStat.device_id)
                .subquery()
            )
            rows = (
                await db.execute(
                    select(Device, User)
                    .join(User, User.id == Device.owner_id)
                    .join(first, first.c.device_id == Device.id)
                    .where(
                        Device.kind == "camera",
                        Device.checkin_mailed_at.is_(None),
                        first.c.night > (now - CHECKIN_WINDOW).strftime("%Y%m%d"),
                        first.c.night <= (now - CHECKIN_AFTER).strftime("%Y%m%d"),
                    )
                )
            ).all()
            for device, user in rows:
                nights = list(
                    await db.scalars(select(NightStat).where(NightStat.device_id == device.id))
                )
                if not await self.mailer.send(self._checkin(device, user, nights)):
                    continue
                device.checkin_mailed_at = now
                await db.commit()

    def _checkin(self, device: Device, user: User, nights: list[NightStat]) -> Mail:
        name = device.name or "Allsky-Kamera"
        clear = sum(1 for n in nights if (n.clear_hours or 0) >= CLEAR_NIGHT_HOURS)
        meteors = sum(n.meteors for n in nights)
        sqm = max((n.best_sqm for n in nights if n.best_sqm is not None), default=None)
        link = f"{self.base_url.rstrip('/')}/cameras/{device.id}"
        de_sqm = f", dunkelster Himmel {sqm:.2f} mag/arcsec²".replace(".", ",") if sqm else ""
        en_sqm = f", darkest sky {sqm:.2f} mag/arcsec²" if sqm else ""
        de = (
            f"Hallo,\n\ndeine Kamera „{name}“ läuft jetzt seit gut einer Woche: "
            f"{len(nights)} Nächte, davon {clear} klar, {meteors} Meteore{de_sqm}.\n{link}\n\n"
            "Wie läuft es bei dir? Was klappt gut, was hakt, was fehlt dir? Antworte einfach "
            "auf diese Mail, jede Rückmeldung hilft uns sehr.\n\nallskyhub\n"
        )
        en = (
            f'Hello,\n\nyour camera "{name}" has now been running for a good week: '
            f"{len(nights)} nights, {clear} of them clear, {meteors} meteors{en_sqm}.\n{link}\n\n"
            "How is it going? What works well, what gets stuck, what do you miss? Just reply "
            "to this mail, every answer helps us a lot.\n\nallskyhub\n"
        )
        return Mail(
            to=user.email,
            subject=_both(
                user.lang, f"allskyhub: Wie läuft {name}?", f"allskyhub: how is {name} doing?"
            ),
            body=_both(user.lang, de, en, "\n---\n\n"),
            reply_to=self.reply_to,
        )

    async def check_year_review(self, now: dt.datetime | None = None) -> int:
        """The year in review (devices/year_review.py) is there: once a year on 15 December
        from 10:00 until New Year's Eve, to the owners of cameras with at least
        ``year_review.MIN_NIGHTS`` nights that year, by push and (if they want mail at all,
        ``notify_by_mail``) e-mail in their language.
        Returns how many accounts it reached."""
        now = now or _now()
        local = now.astimezone(_zone())
        today = (local.month, local.day)
        if today < year_review.REVEAL or (
            today == year_review.REVEAL and local.hour < YEAR_REVIEW_HOUR
        ):
            return 0
        year = local.year
        async with self._maker() as db:
            if await db.get(YearReviewNotice, year) is not None:
                return 0
            notice = YearReviewNotice(year=year, sent_at=now)
            db.add(notice)  # before sending: a second call does not send twice
            await db.commit()
            nights = _review_cameras(year)
            rows = (
                await db.execute(
                    select(Device, User)
                    .join(User, User.id == Device.owner_id)
                    .where(
                        Device.kind == "camera",
                        Device.id.in_(nights),
                        User.is_active.is_(True),
                    )
                    .order_by(User.email, Device.name)
                )
            ).all()
            cameras: dict[uuid.UUID, tuple[User, list[Device]]] = {}
            for device, user in rows:
                cameras.setdefault(user.id, (user, []))[1].append(device)
            reached = 0
            for user, devices in cameras.values():
                reached += await self._year_review(db, user, devices, year)
            notice.recipients = reached
            await db.commit()
            return reached

    async def _year_review(
        self, db: AsyncSession, user: User, devices: list[Device], year: int
    ) -> bool:
        base = self.base_url.rstrip("/")
        message = _review_message(user, devices, year)
        title, body = message.title, message.body
        pushed = mailed = False
        phones = await db.scalar(
            select(func.count()).select_from(PushToken).where(PushToken.user_id == user.id)
        )
        if self._sender is not None and phones:
            try:
                await self._deliver(db, user, message, by_mail=False)
                pushed = True
            except Exception:
                log.exception("push: year in review failed")
        if user.notify_by_mail and self.mailer is not None and self._mail:
            links = "\n".join(
                f"{d.name or 'Allsky-Kamera'}: {base}/cameras/{d.id}/jahr/{year}" for d in devices
            )
            footer = pick(
                user.lang,
                f"Welche Nachrichten per E-Mail kommen, stellst du unter {base}/account ein.",
                f"Choose which messages come by e-mail at {base}/account.",
            )
            mailed = await self.mailer.send(
                Mail(
                    to=user.email,
                    subject=f"allskyhub: {title}",
                    body=f"{title}\n\n{body}\n\n{links}\n\n{footer}\n",
                    reply_to=self.reply_to,
                )
            )
        return pushed or mailed

    async def year_review_test(
        self, user_id: uuid.UUID, now: dt.datetime | None = None
    ) -> int | None:
        """The push of the year in review once more, to this account's phones alone (the
        admin page: to try the tap on it in the app, which else comes once a year). The same
        message for the same cameras as ``check_year_review``, of the newest year that can be
        looked back on; no e-mail, and nothing is kept. Returns how many phones it went to,
        or None if the account has no camera with a review of that year."""
        if self._sender is None:
            return 0
        year = year_review.shown_year((now or _now()).astimezone(_zone()).date())
        async with self._maker() as db:
            user = await db.get(User, user_id)
            if user is None:
                return None
            devices = list(
                await db.scalars(
                    select(Device)
                    .where(
                        Device.kind == "camera",
                        Device.owner_id == user.id,
                        Device.id.in_(_review_cameras(year)),
                    )
                    .order_by(Device.name)
                )
            )
            if not devices:
                return None
            await self._deliver(db, user, _review_message(user, devices, year), by_mail=False)
            return (
                await db.scalar(
                    select(func.count()).select_from(PushToken).where(PushToken.user_id == user.id)
                )
                or 0
            )

    async def run_offline_checks(self, registry: ConnectionRegistry) -> None:
        while True:
            try:
                await self.check_offline_mail(registry)
            except Exception:
                log.exception("mail: offline check failed")
            try:
                await self.check_onboarding()
            except Exception:
                log.exception("mail: onboarding check failed")
            try:
                await self.check_checkin()
            except Exception:
                log.exception("mail: check-in failed")
            try:
                await self.check_station_notice()
            except Exception:
                log.exception("mail: station notice failed")
            try:
                await self.check_year_review()
            except Exception:
                log.exception("push: year in review failed")
            try:
                await self.check_offline(registry)
            except Exception:
                log.exception("push: offline check failed")
            try:
                await self.check_health(registry)
            except Exception:
                log.exception("push: health check failed")
            try:
                await self.check_morning()
            except Exception:
                log.exception("push: morning summary failed")
            try:
                await self.check_tonight()
            except Exception:
                log.exception("push: evening notice failed")
            try:
                await self.check_clear_here()
            except Exception:
                log.exception("push: evening notice at the alert place failed")
            try:
                await self.check_rules()
            except Exception:
                log.exception("push: own rules failed")
            await asyncio.sleep(OFFLINE_CHECK.total_seconds())


def _review_cameras(year: int) -> Select[str]:
    """The cameras with a year in review of ``year``: enough measured nights."""
    return (
        select(NightStat.device_id)
        .where(NightStat.night_id >= f"{year}0101", NightStat.night_id <= f"{year}1231")
        .group_by(NightStat.device_id)
        .having(func.count() >= year_review.MIN_NIGHTS)
    )


def _review_message(user: User, devices: list[Device], year: int) -> Message:
    """The year in review of the user's cameras; a tap opens the first one's."""
    names = [d.name or "Allsky-Kamera" for d in devices]
    title = pick(user.lang, f"Dein Allsky-Jahr {year} ist da", f"Your allsky year {year} is here")
    body = pick(
        user.lang,
        f"Nächte, Meteore und der dunkelste Himmel von {', '.join(names)}, als Karten zum Teilen.",
        f"Nights, meteors and the darkest sky of {', '.join(names)}, as cards to share.",
    )
    path = f"/cameras/{devices[0].id}/jahr/{year}"
    return Message(title, body, _data("year_review", path, str(year)))


def _data(kind: str, path: str, id_: str) -> dict[str, str]:
    """Data of the newer messages, the convention shared with bortle's app: what it is,
    where it opens in the app, what replaces an earlier one, when it was sent."""
    return {"kind": kind, "path": path, "id": id_, "sent_at": _now().isoformat()}


def _clear_and_dark(device: Device, now: dt.datetime) -> bool:
    """The camera's own sky measurement says clear, it is fresh, and it is night there."""
    sky = cast(dict[str, Any], (device.last_status or {}).get("sky") or {})
    cloud = sky.get("cloud_cover")
    if not isinstance(cloud, int | float) or cloud >= CLEAR_BELOW:
        return False
    try:
        measured = dt.datetime.fromisoformat(str(sky.get("at")))
    except ValueError:
        return False
    return now - measured <= SKY_FRESH and (device.last_frame or {}).get("mode") == "night"


def _aurora_sighting(event: EventRecord, now: dt.datetime) -> bool:
    """A fresh aurora event of an oriented camera (azimuth known, SPEC §6.4) that is strong
    enough and not marked a false alarm."""
    data: dict[str, Any] = event.data or {}
    index = data.get("peak_index")
    return (
        event.kind == "aurora"
        and not events.dismissed(event)
        and isinstance(data.get("azimuth_deg"), int | float)
        and isinstance(index, int | float)
        and index >= AURORA_NET_MIN_INDEX
        and now - event.end <= AURORA_NET_FRESH
        and not data.get("imported")
    )


def _place(device: Device) -> tuple[float, float] | None:
    settings: dict[str, Any] = (device.last_status or {}).get("settings") or {}
    lat, lon = settings.get("latitude"), settings.get("longitude")
    if not isinstance(lat, int | float) or not isinstance(lon, int | float):
        return None
    return float(lat), float(lon)


def _zone() -> dt.tzinfo:
    from allskyhub_server.web.templating import UI_ZONE

    return UI_ZONE
