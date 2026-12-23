"""Keeping notification rules (roadmap N12), the same for the web page and the app."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from allskyhub_server.auth import ratelimit
from allskyhub_server.devices import image_url, queries, tonight
from allskyhub_server.i18n import tr
from allskyhub_server.models import Device, NotifyRule, SkySample, User
from allskyhub_server.push import rules, webhook

NAME_LENGTH = 60


class RuleError(Exception):
    """What is wrong with a rule, in the language of the request."""


class NotFoundError(Exception):
    """No such rule or camera for this user."""


@dataclass
class Draft:
    """A rule as it was filled in."""

    spec: rules.Spec
    name: str
    device: str
    by_push: bool = True
    by_mail: bool = False
    webhook: str = ""
    webhook_format: str = "text"


def no_condition() -> str:
    return tr("Wähle mindestens eine Bedingung.", "Choose at least one condition.")


def is_empty(spec: rules.Spec) -> bool:
    return not (spec.clear or spec.no_moon or spec.object or spec.sqm is not None)


async def own(db: AsyncSession, user: User, rule_id: str) -> NotifyRule:
    try:
        key = uuid.UUID(rule_id)
    except ValueError:
        raise NotFoundError from None
    rule = await db.get(NotifyRule, key)
    if rule is None or rule.user_id != user.id:
        raise NotFoundError
    return rule


async def of(db: AsyncSession, user: User) -> list[NotifyRule]:
    """The user's rules, the oldest first."""
    found = await db.scalars(
        select(NotifyRule).where(NotifyRule.user_id == user.id).order_by(NotifyRule.created_at)
    )
    return list(found)


async def cameras(db: AsyncSession, user: User) -> list[Device]:
    """The cameras a rule can be for: own and shared, no stations."""
    return [d for d, _ in await queries.visible(db, user.id) if d.kind == "camera"]


async def save(db: AsyncSession, user: User, draft: Draft, rule_id: str = "") -> NotifyRule:
    """Adds the rule, or changes ``rule_id``; commits."""
    if is_empty(draft.spec):
        raise RuleError(no_condition())
    name = " ".join(draft.name.split())
    if not name or len(name) > NAME_LENGTH:
        raise RuleError(tr("Gib der Regel einen Namen.", "Give the rule a name."))
    address = draft.webhook.strip()
    if not (draft.by_push or draft.by_mail or address):
        raise RuleError(tr("Wähle, wie du es erfahren willst.", "Choose how to be told."))
    if address:
        try:
            address = webhook.check(address)
        except image_url.FetchError as exc:
            raise RuleError(webhook.problem_text(exc.code)) from None
    found = await queries.visible_one(db, user.id, draft.device)
    if found is None or found[0].kind != "camera":
        raise NotFoundError
    if rule_id:
        rule = await own(db, user, rule_id)
    else:
        # The account's row is locked while counting: two tabs cannot pass the limit together.
        await db.execute(select(User.id).where(User.id == user.id).with_for_update())
        count = await db.scalar(
            select(func.count()).select_from(NotifyRule).where(NotifyRule.user_id == user.id)
        )
        if (count or 0) >= rules.MAX_RULES:
            raise RuleError(
                tr(
                    f"Mehr als {rules.MAX_RULES} Regeln gehen nicht.",
                    f"More than {rules.MAX_RULES} rules are not possible.",
                )
            )
        rule = NotifyRule(user_id=user.id)
        db.add(rule)
    rule.device_id, rule.name, rule.spec = draft.device, name, draft.spec.model_dump()
    rule.by_push, rule.by_mail = draft.by_push, draft.by_mail
    rule.webhook, rule.webhook_format = address or None, draft.webhook_format
    rule.webhook_problem = None
    rule.last_night = None  # a changed rule may speak again tonight
    await db.commit()
    return rule


async def past_nights(
    db: AsyncSession, engine: AsyncEngine, user: User, device_id: str, spec: rules.Spec
) -> list[rules.PastNight]:
    """When the rule would have fitted; empty without measurements, without the camera's
    place, or when the user asks too often."""
    found = await queries.visible_one(db, user.id, device_id)
    if found is None:
        return []
    try:
        await ratelimit.hit(engine, f"rule-preview:{user.id}", ratelimit.RULE_PREVIEW_PER_USER)
    except ratelimit.RateLimitedError:
        return []
    device = found[0]
    settings: dict[str, Any] = (device.last_status or {}).get("settings") or {}
    lat, lon = settings.get("latitude"), settings.get("longitude")
    if not isinstance(lat, int | float) or not isinstance(lon, int | float):
        return []
    zone = tonight.zone_for(settings.get("timezone"))
    today = dt.datetime.now(zone).date()
    first = f"{today - dt.timedelta(days=rules.NIGHTS):%Y%m%d}"
    samples: dict[str, list[rules.Sample]] = {}
    for night_id, at, clouds, sqm in await db.execute(
        select(SkySample.night_id, SkySample.at, SkySample.cloud_cover, SkySample.sqm_mag)
        .where(SkySample.device_id == device.id, SkySample.night_id >= first)
        .order_by(SkySample.at)
    ):
        samples.setdefault(night_id, []).append(rules.Sample(at, clouds, sqm))
    nights = await asyncio.to_thread(
        rules.history, spec, samples, today, float(lat), float(lon), zone
    )
    return nights if any(n.state != "unknown" for n in nights) else []


async def limit_test(engine: AsyncEngine, user: User) -> None:
    """Raises RuleError when the user has sent too many test messages."""
    try:
        await ratelimit.hit(engine, f"rule-test:{user.id}", ratelimit.RULE_TEST_PER_USER)
    except ratelimit.RateLimitedError:
        raise RuleError(
            tr("Zu viele Tests. Bitte kurz warten.", "Too many tests. Please wait a moment.")
        ) from None
