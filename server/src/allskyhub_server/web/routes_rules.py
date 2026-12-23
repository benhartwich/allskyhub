"""Notification rules of one's own (roadmap N12; push/rules.py): list, form, preview, test."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from pydantic import ValidationError
from sqlalchemy import func, select

from allskyhub_server.auth import ratelimit
from allskyhub_server.devices import image_url, queries, tonight
from allskyhub_server.i18n import english, tr
from allskyhub_server.models import Device, NotifyRule, PushToken, SkySample, User
from allskyhub_server.push import rules, webhook
from allskyhub_server.push.notify import Notifier
from allskyhub_server.web.deps import CurrentSession, DbSession, csrf_protect
from allskyhub_server.web.render import render
from allskyhub_sky.objects import catalogue

router = APIRouter(prefix="/account/regeln", dependencies=[Depends(csrf_protect)])


@dataclass
class RuleForm:
    """The form's fields, from a request, a saved rule or a preset."""

    spec: rules.Spec
    id: str = ""
    name: str = ""
    device: str = ""
    by_push: bool = True
    by_mail: bool = False
    webhook: str = ""
    webhook_format: str = "text"


def _states() -> dict[str, str]:
    return {
        "fits": tr("Regel trifft zu", "rule fits"),
        "clear": tr("klar, trifft nicht zu", "clear, does not fit"),
        "cloudy": tr("bewölkt", "cloudy"),
        "unknown": tr("keine Messwerte", "no measurements"),
    }


async def rule_form(
    when: Annotated[str, Form(max_length=10)] = "evening",
    clear: Annotated[bool, Form()] = False,
    hours: Annotated[int, Form()] = 2,
    no_moon: Annotated[bool, Form()] = False,
    with_object: Annotated[bool, Form()] = False,
    object: Annotated[str, Form(max_length=16)] = "",
    altitude: Annotated[int, Form()] = 30,
    with_sqm: Annotated[bool, Form()] = False,
    sqm: Annotated[float, Form()] = 21.0,
    regel: Annotated[str, Form(max_length=36)] = "",
    name: Annotated[str, Form(max_length=200)] = "",
    device: Annotated[str, Form(max_length=26)] = "",
    by_push: Annotated[bool, Form()] = False,
    by_mail: Annotated[bool, Form()] = False,
    webhook: Annotated[str, Form(max_length=2000)] = "",
    webhook_format: Annotated[str, Form(max_length=8)] = "text",
) -> RuleForm:
    """Raises 400 for what the page's own form cannot send."""
    try:
        spec = rules.Spec.model_validate(
            {
                "when": when, "clear": clear, "hours": hours, "no_moon": no_moon,
                "object": object if with_object else None, "altitude": altitude,
                "sqm": sqm if with_sqm else None,
            }
        )  # fmt: skip
    except ValidationError as exc:
        # No condition at all is the one mistake the form allows: kept as it is, told below.
        if any(e["loc"] for e in exc.errors()) or when not in ("evening", "now"):
            raise HTTPException(400) from None
        spec = rules.Spec.model_construct(
            when=when, clear=False, hours=hours, no_moon=False, object=None,
            altitude=altitude, sqm=None,
        )  # fmt: skip
    return RuleForm(
        spec, regel, " ".join(name.split()), device, by_push, by_mail, webhook.strip(),
        webhook_format if webhook_format in ("json", "text") else "text",
    )  # fmt: skip


Filled = Annotated[RuleForm, Depends(rule_form)]


def _empty(spec: rules.Spec) -> bool:
    return not (spec.clear or spec.no_moon or spec.object or spec.sqm is not None)


def _no_condition() -> str:
    return tr("Wähle mindestens eine Bedingung.", "Choose at least one condition.")


async def _own(db: DbSession, user: User, rule_id: str) -> NotifyRule:
    try:
        key = uuid.UUID(rule_id)
    except ValueError:
        raise HTTPException(404) from None
    rule = await db.get(NotifyRule, key)
    if rule is None or rule.user_id != user.id:
        raise HTTPException(404)
    return rule


async def _page(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    form: RuleForm,
    status_code: int = 200,
    **context: object,
) -> Response:
    user = session.user
    cameras = [d for d, _ in await queries.visible(db, user.id) if d.kind == "camera"]
    names = {d.id: d.name for d in cameras}
    saved: list[dict[str, Any]] = []
    for rule in await db.scalars(
        select(NotifyRule).where(NotifyRule.user_id == user.id).order_by(NotifyRule.created_at)
    ):
        spec = rules.Spec.model_validate(rule.spec)
        saved.append(
            {
                "rule": rule,
                "sentence": rules.sentence(spec, english()),
                "camera": names.get(rule.device_id)
                or tr("Kamera nicht mehr geteilt", "Camera no longer shared"),
                "problem": webhook.problem_text(rule.webhook_problem)
                if rule.webhook_problem
                else None,
            }
        )
    phones = await db.scalar(
        select(func.count()).select_from(PushToken).where(PushToken.user_id == user.id)
    )
    return render(
        request,
        "rules.html",
        {
            "cameras": cameras,
            "saved": saved,
            "form": form,
            "presets": rules.PRESETS,
            "objects": catalogue(english=english()),
            "max_rules": rules.MAX_RULES,
            "phones": phones,
            "push_available": request.app.state.notifier.enabled,
            **context,
        },
        session=session,
        status_code=status_code,
    )


@router.get("")
async def page(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    regel: str = "",
    vorlage: str = "",
    ok: str = "",
) -> Response:
    if regel:
        rule = await _own(db, session.user, regel)
        form = RuleForm(
            rules.Spec.model_validate(rule.spec), str(rule.id), rule.name, rule.device_id,
            rule.by_push, rule.by_mail, rule.webhook or "", rule.webhook_format,
        )  # fmt: skip
    else:
        preset = next((p for p in rules.PRESETS if p.key == vorlage), rules.PRESETS[0])
        form = RuleForm(preset.spec, name=tr(preset.de, preset.en))
    notices = {
        "gespeichert": tr("Gespeichert.", "Saved."),
        "geloescht": tr("Gelöscht.", "Deleted."),
        "test": tr("Testnachricht verschickt.", "Test message sent."),
    }
    return await _page(request, db, session, form, notice=notices.get(ok))


@router.post("")
async def save(request: Request, db: DbSession, session: CurrentSession, form: Filled) -> Response:
    user = session.user

    async def again(error: str) -> Response:
        return await _page(request, db, session, form, 400, error=error)

    if _empty(form.spec):
        return await again(_no_condition())
    if not form.name or len(form.name) > 60:
        return await again(tr("Gib der Regel einen Namen.", "Give the rule a name."))
    if not (form.by_push or form.by_mail or form.webhook):
        return await again(tr("Wähle, wie du es erfahren willst.", "Choose how to be told."))
    if form.webhook:
        try:
            form.webhook = webhook.check(form.webhook)
        except image_url.FetchError as exc:
            return await again(webhook.problem_text(exc.code))
    found = await queries.visible_one(db, user.id, form.device)
    if found is None or found[0].kind != "camera":
        raise HTTPException(404)
    if form.id:
        rule = await _own(db, user, form.id)
    else:
        # The account's row is locked while counting: two tabs cannot pass the limit together.
        await db.execute(select(User.id).where(User.id == user.id).with_for_update())
        count = await db.scalar(
            select(func.count()).select_from(NotifyRule).where(NotifyRule.user_id == user.id)
        )
        if (count or 0) >= rules.MAX_RULES:
            return await again(
                tr(f"Mehr als {rules.MAX_RULES} Regeln gehen nicht.",
                   f"More than {rules.MAX_RULES} rules are not possible.")
            )  # fmt: skip
        rule = NotifyRule(user_id=user.id)
        db.add(rule)
    rule.device_id, rule.name, rule.spec = form.device, form.name, form.spec.model_dump()
    rule.by_push, rule.by_mail = form.by_push, form.by_mail
    rule.webhook, rule.webhook_format = form.webhook or None, form.webhook_format
    rule.webhook_problem = None
    rule.last_night = None  # a changed rule may speak again tonight
    await db.commit()
    return RedirectResponse("/account/regeln?ok=gespeichert", status_code=303)


@router.post("/vorschau")
async def preview(
    request: Request, db: DbSession, session: CurrentSession, form: Filled
) -> Response:
    """The rule in words and the past nights it would have fitted (htmx)."""
    if _empty(form.spec):
        return render(request, "_rule_preview.html", {"problem": _no_condition()}, session=session)
    found = await queries.visible_one(db, session.user.id, form.device)
    try:
        await ratelimit.hit(
            request.app.state.engine,
            f"rule-preview:{session.user.id}",
            ratelimit.RULE_PREVIEW_PER_USER,
        )
    except ratelimit.RateLimitedError:
        found = None  # the sentence alone
    nights = await _history(db, found[0], form.spec) if found else []
    return render(
        request,
        "_rule_preview.html",
        {
            "sentence": rules.sentence(form.spec, english()),
            "nights": nights if any(n.state != "unknown" for n in nights) else [],
            "fitted": sum(n.state == "fits" for n in nights),
            "states": _states(),
        },
        session=session,
    )


async def _history(db: DbSession, device: Device, spec: rules.Spec) -> list[rules.PastNight]:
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
    return await asyncio.to_thread(
        rules.history, spec, samples, today, float(lat), float(lon), zone
    )


@router.post("/{rule_id}/schalter")
async def switch(db: DbSession, session: CurrentSession, rule_id: str) -> Response:
    rule = await _own(db, session.user, rule_id)
    rule.enabled = not rule.enabled
    await db.commit()
    return RedirectResponse("/account/regeln", status_code=303)


@router.post("/{rule_id}/loeschen")
async def delete(db: DbSession, session: CurrentSession, rule_id: str) -> Response:
    await db.delete(await _own(db, session.user, rule_id))
    await db.commit()
    return RedirectResponse("/account/regeln?ok=geloescht", status_code=303)


@router.post("/{rule_id}/test")
async def test(request: Request, db: DbSession, session: CurrentSession, rule_id: str) -> Response:
    rule = await _own(db, session.user, rule_id)
    try:
        await ratelimit.hit(
            request.app.state.engine, f"rule-test:{session.user.id}", ratelimit.RULE_TEST_PER_USER
        )
    except ratelimit.RateLimitedError:
        raise HTTPException(
            429, tr("Zu viele Tests. Bitte kurz warten.", "Too many tests. Please wait a moment.")
        ) from None
    notifier: Notifier = request.app.state.notifier
    problem = await notifier.test_rule(db, rule, session.user)
    if problem:
        form = RuleForm(
            rules.Spec.model_validate(rule.spec), str(rule.id), rule.name, rule.device_id,
            rule.by_push, rule.by_mail, rule.webhook or "", rule.webhook_format,
        )  # fmt: skip
        return await _page(request, db, session, form, error=webhook.problem_text(problem))
    return RedirectResponse(f"/account/regeln?regel={rule.id}&ok=test", status_code=303)
