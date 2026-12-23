"""Notification rules of one's own (roadmap N12; push/rules.py): list, form, preview, test."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from pydantic import ValidationError
from sqlalchemy import func, select

from allskyhub_server.i18n import english, tr
from allskyhub_server.models import NotifyRule, PushToken, User
from allskyhub_server.push import rule_store, rules, webhook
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


async def _own(db: DbSession, user: User, rule_id: str) -> NotifyRule:
    try:
        return await rule_store.own(db, user, rule_id)
    except rule_store.NotFoundError:
        raise HTTPException(404) from None


async def _page(
    request: Request,
    db: DbSession,
    session: CurrentSession,
    form: RuleForm,
    status_code: int = 200,
    **context: object,
) -> Response:
    user = session.user
    cameras = await rule_store.cameras(db, user)
    names = {d.id: d.name for d in cameras}
    saved: list[dict[str, Any]] = []
    for rule in await rule_store.of(db, user):
        spec = rules.Spec.model_validate(rule.spec)
        saved.append(
            {
                "rule": rule,
                "sentence": rules.sentence(spec, english()),
                "gone": rule.device_id not in names,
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
    draft = rule_store.Draft(
        form.spec, form.name, form.device, form.by_push, form.by_mail, form.webhook,
        form.webhook_format,
    )  # fmt: skip
    try:
        await rule_store.save(db, session.user, draft, form.id)
    except rule_store.RuleError as exc:
        return await _page(request, db, session, form, 400, error=str(exc))
    except rule_store.NotFoundError:
        raise HTTPException(404) from None
    return RedirectResponse("/account/regeln?ok=gespeichert", status_code=303)


@router.post("/vorschau")
async def preview(
    request: Request, db: DbSession, session: CurrentSession, form: Filled
) -> Response:
    """The rule in words and the past nights it would have fitted (htmx)."""
    if rule_store.is_empty(form.spec):
        problem = rule_store.no_condition()
        return render(request, "_rule_preview.html", {"problem": problem}, session=session)
    nights = await rule_store.past_nights(
        db, request.app.state.engine, session.user, form.device, form.spec
    )
    return render(
        request,
        "_rule_preview.html",
        {
            "sentence": rules.sentence(form.spec, english()),
            "nights": nights,
            "fitted": sum(n.state == "fits" for n in nights),
            "states": _states(),
        },
        session=session,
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
        await rule_store.limit_test(request.app.state.engine, session.user)
    except rule_store.RuleError as exc:
        raise HTTPException(429, str(exc)) from None
    notifier: Notifier = request.app.state.notifier
    problem = await notifier.test_rule(db, rule, session.user)
    if problem:
        form = RuleForm(
            rules.Spec.model_validate(rule.spec), str(rule.id), rule.name, rule.device_id,
            rule.by_push, rule.by_mail, rule.webhook or "", rule.webhook_format,
        )  # fmt: skip
        return await _page(request, db, session, form, error=webhook.problem_text(problem))
    return RedirectResponse(f"/account/regeln?regel={rule.id}&ok=test", status_code=303)
