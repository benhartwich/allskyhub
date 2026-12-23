"""Notification rules of one's own in the app (roadmap N12; push/rules.py)."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError

from allskyhub_server.api.app import AppUser, _In  # pyright: ignore[reportPrivateUsage]
from allskyhub_server.i18n import english, tr
from allskyhub_server.models import NotifyRule, User
from allskyhub_server.push import rule_store, rules, webhook
from allskyhub_server.push.notify import Notifier
from allskyhub_server.web.deps import DbSession
from allskyhub_sky.objects import catalogue

router = APIRouter(prefix="/api/v1/account/rules")


class SpecIn(_In):
    when: Literal["evening", "now"]
    clear: bool = False
    hours: int = Field(default=2, ge=1, le=10)
    no_moon: bool = False
    object: str | None = Field(default=None, max_length=16)
    altitude: int = Field(default=30, ge=15, le=85)
    sqm: float | None = Field(default=None, ge=17, le=22.5)

    def spec(self) -> rules.Spec:
        try:
            return rules.Spec.model_validate(self.model_dump())
        except ValidationError as exc:
            if any(e["loc"] for e in exc.errors()):
                raise HTTPException(422, "object") from None
            raise HTTPException(400, rule_store.no_condition()) from None


class RuleIn(_In):
    """Everything of the rule: a change sends it whole."""

    name: str = Field(max_length=200)
    camera: str = Field(max_length=26)
    spec: SpecIn
    by_push: bool = True
    by_mail: bool = False
    webhook: str = Field(default="", max_length=2000)
    webhook_format: Literal["json", "text"] = "text"


class PreviewIn(_In):
    camera: str = Field(max_length=26)
    spec: SpecIn


class RuleOut(BaseModel):
    id: str
    name: str
    camera: str
    enabled: bool
    spec: rules.Spec
    sentence: str
    by_push: bool
    by_mail: bool
    webhook: str
    webhook_format: str
    # Why the last message did not reach the own address, in words.
    problem: str | None


class CameraOut(BaseModel):
    id: str
    name: str


class ObjectOut(BaseModel):
    key: str
    label: str


class PresetOut(BaseModel):
    name: str
    spec: rules.Spec


class RulesOut(BaseModel):
    rules: list[RuleOut]
    cameras: list[CameraOut]
    objects: list[ObjectOut]
    presets: list[PresetOut]
    max_rules: int
    push_available: bool
    mail_available: bool


class NightOut(BaseModel):
    day: str
    state: str  # fits, clear, cloudy, unknown


class PreviewOut(BaseModel):
    sentence: str
    nights: list[NightOut]  # empty: nothing measured


class SwitchIn(_In):
    enabled: bool


def _out(rule: NotifyRule) -> RuleOut:
    spec = rules.Spec.model_validate(rule.spec)
    return RuleOut(
        id=str(rule.id),
        name=rule.name,
        camera=rule.device_id,
        enabled=rule.enabled,
        spec=spec,
        sentence=rules.sentence(spec, english()),
        by_push=rule.by_push,
        by_mail=rule.by_mail,
        webhook=rule.webhook or "",
        webhook_format=rule.webhook_format,
        problem=webhook.problem_text(rule.webhook_problem) if rule.webhook_problem else None,
    )


async def _own(db: DbSession, user: User, rule_id: str) -> NotifyRule:
    try:
        return await rule_store.own(db, user, rule_id)
    except rule_store.NotFoundError:
        raise HTTPException(404, tr("Nicht gefunden.", "Not found.")) from None


async def _save(db: DbSession, user: User, body: RuleIn, rule_id: str = "") -> RuleOut:
    draft = rule_store.Draft(
        body.spec.spec(), body.name, body.camera, body.by_push, body.by_mail, body.webhook,
        body.webhook_format,
    )  # fmt: skip
    try:
        return _out(await rule_store.save(db, user, draft, rule_id))
    except rule_store.RuleError as exc:
        raise HTTPException(400, str(exc)) from None
    except rule_store.NotFoundError:
        raise HTTPException(404, tr("Nicht gefunden.", "Not found.")) from None


@router.get("")
async def all_rules(request: Request, db: DbSession, user: AppUser) -> RulesOut:
    """The rules and what a form for them needs."""
    notifier: Notifier = request.app.state.notifier
    return RulesOut(
        rules=[_out(r) for r in await rule_store.of(db, user)],
        cameras=[CameraOut(id=d.id, name=d.name) for d in await rule_store.cameras(db, user)],
        objects=[ObjectOut(key=o.key, label=o.label) for o in catalogue(english=english())],
        presets=[PresetOut(name=tr(p.de, p.en), spec=p.spec) for p in rules.PRESETS],
        max_rules=rules.MAX_RULES,
        push_available=notifier.enabled,
        mail_available=notifier.mailer is not None and notifier.mailer.enabled,
    )


@router.post("", status_code=201)
async def add(db: DbSession, user: AppUser, body: RuleIn) -> RuleOut:
    return await _save(db, user, body)


@router.post("/preview")
async def preview(request: Request, db: DbSession, user: AppUser, body: PreviewIn) -> PreviewOut:
    spec = body.spec.spec()
    nights = await rule_store.past_nights(db, request.app.state.engine, user, body.camera, spec)
    return PreviewOut(
        sentence=rules.sentence(spec, english()),
        nights=[NightOut(day=n.day, state=n.state) for n in nights],
    )


@router.put("/{rule_id}")
async def change(db: DbSession, user: AppUser, rule_id: str, body: RuleIn) -> RuleOut:
    return await _save(db, user, body, rule_id)


@router.put("/{rule_id}/enabled")
async def switch(db: DbSession, user: AppUser, rule_id: str, body: SwitchIn) -> RuleOut:
    rule = await _own(db, user, rule_id)
    rule.enabled = body.enabled
    await db.commit()
    return _out(rule)


@router.delete("/{rule_id}", status_code=204)
async def delete(db: DbSession, user: AppUser, rule_id: str) -> None:
    await db.delete(await _own(db, user, rule_id))
    await db.commit()


@router.post("/{rule_id}/test")
async def test(request: Request, db: DbSession, user: AppUser, rule_id: str) -> RuleOut:
    """Sends a test message; ``problem`` says when the own address did not take it."""
    rule = await _own(db, user, rule_id)
    try:
        await rule_store.limit_test(request.app.state.engine, user)
    except rule_store.RuleError as exc:
        raise HTTPException(429, str(exc)) from None
    notifier: Notifier = request.app.state.notifier
    await notifier.test_rule(db, rule, user)
    return _out(rule)
