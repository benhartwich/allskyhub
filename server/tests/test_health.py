"""Camera health (roadmap C14): checks, card and notifications once per change."""

from __future__ import annotations

import datetime as dt

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from allskyhub_server.devices import health
from allskyhub_server.models import Device, PushToken, User
from allskyhub_server.push.notify import Notifier
from tests.fake_device import FakeDevice
from tests.test_push import FakeSender
from tests.ws_helpers import paired_token

NOW = dt.datetime(2026, 10, 13, 22, tzinfo=dt.UTC)


def _device(**values: object) -> Device:
    d = Device(id="x" * 26, name="Garten", last_seen_at=NOW - dt.timedelta(minutes=1))
    d.last_status = {"time_trusted": True, "disk_free_pct": 50, "settings": {"night_delay_s": 5}}
    d.last_frame = {"captured_at": (NOW - dt.timedelta(minutes=1)).isoformat()}
    for k, v in values.items():
        setattr(d, k, v)
    return d


def test_checks() -> None:
    assert health.check(_device(), True, NOW) == []
    offline = health.check(_device(last_seen_at=NOW - dt.timedelta(hours=3)), False, NOW)
    assert [(p.key, p.text) for p in offline] == [
        ("offline", "Die Kamera ist offline seit 3 Stunden.")
    ]
    assert health.check(_device(last_seen_at=NOW - dt.timedelta(minutes=5)), False, NOW) == []
    stale = _device(last_frame={"captured_at": (NOW - dt.timedelta(hours=1)).isoformat()})
    assert [p.key for p in health.check(stale, True, NOW)] == ["no_frames"]
    # A long pause between frames (day, 30 min) is not "stuck".
    slow = _device(
        last_status={"time_trusted": True, "settings": {"day_delay_s": 1800}},
        last_frame={"captured_at": (NOW - dt.timedelta(minutes=40)).isoformat()},
    )
    assert health.check(slow, True, NOW) == []
    bad = _device(
        last_status={"time_trusted": False, "disk_free_pct": 8, "sensor_temp_c": 61,
                     "cpu_temp_c": 85, "update": {"state": "rolled_back"}}
    )  # fmt: skip
    problems = {p.key: p.level for p in health.check(bad, True, NOW)}
    assert problems == {"disk": "error", "sensor_hot": "warn", "cpu_hot": "warn",
                        "clock": "warn", "update": "warn"}  # fmt: skip
    # SPEC §4.1: no pictures while the owner paused capture is not a problem.
    stopped = _device(
        last_status={"time_trusted": True, "capture_paused": True},
        last_frame={"captured_at": (NOW - dt.timedelta(hours=2)).isoformat()},
    )
    assert health.check(stopped, True, NOW) == []
    assert health.paused(stopped)
    # SPEC §8: updates waiting for the reboot by day are shown, but are no problem.
    waiting = _device(last_status={"time_trusted": True, "reboot_required": True})
    assert health.reboot_required(waiting)
    assert not health.reboot_required(stopped)
    # SPEC §6.3 alpaca_error: shown with the configured port; unknown values as they are.
    taken = _device(last_status={"alpaca_error": "port_in_use",
                                 "settings": {"alpaca_port": 11111}})  # fmt: skip
    [problem] = health.check(taken, True, NOW)
    assert problem.key == "alpaca"
    assert problem.text.startswith("Alpaca-Port belegt: Port 11111 oder UDP 32227")
    odd = _device(last_status={"alpaca_error": "bind_failed"})
    assert [p.text for p in health.check(odd, True, NOW)] == [
        "Die Alpaca-Schnittstelle meldet einen Fehler (bind_failed)."
    ]


class _Online:
    def is_online(self, device_id: str) -> bool:
        return True


async def test_notified_once_per_change(app: FastAPI, client: httpx.AsyncClient) -> None:
    dev = FakeDevice()
    await paired_token(client, dev)
    sender = FakeSender()
    notifier = Notifier(app.state.sessionmaker, sender)
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    now = dt.datetime.now(dt.UTC)
    fresh = {"captured_at": now.isoformat()}
    async with maker() as db:
        device = await db.get(Device, dev.device_id)
        assert device
        await db.execute(update(User).where(User.id == device.owner_id).values(notify_offline=True))
        db.add(PushToken(user_id=device.owner_id, token=f"t-{dev.device_id}", platform="ios"))
        await db.execute(
            update(Device)
            .where(Device.id == dev.device_id)
            .values(last_frame=fresh, last_status={"time_trusted": True, "disk_free_pct": 5})
        )
        await db.commit()
    registry = _Online()
    await notifier.check_health(registry, now)  # type: ignore[arg-type]
    await notifier.check_health(registry, now)  # type: ignore[arg-type]
    assert [(m.title, m.body) for _, m in sender.sent] == [
        ("Garten: Problem", "Nur noch 5 % Speicher frei.")
    ]
    async with maker() as db:
        await db.execute(
            update(Device)
            .where(Device.id == dev.device_id)
            .values(last_status={"time_trusted": True, "disk_free_pct": 50})
        )
        await db.commit()
    await notifier.check_health(registry, now)  # type: ignore[arg-type]
    assert sender.sent[-1][1].title == "Garten ist wieder in Ordnung"
    assert len(sender.sent) == 2


async def test_camera_page_shows_health(app: FastAPI, client: httpx.AsyncClient) -> None:
    dev = FakeDevice()
    await paired_token(client, dev)
    page = (await client.get(f"/cameras/{dev.device_id}")).text
    assert "Zustand" in page
    assert "Die Kamera ist offline" in page  # never connected


def test_night_products_all_off_is_said_but_not_sent() -> None:
    off = {"product_keogram": False, "product_startrails": False, "product_timelapse": False}
    status = {"time_trusted": True, "disk_free_pct": 50, "settings": {"night_delay_s": 5} | off}
    found = health.check(_device(last_status=status), True, NOW)
    assert [(p.key, p.level, p.push) for p in found] == [("products_off", "warn", False)]
    # One still on, or an old agent that reports none of them: nothing to say.
    status["settings"] = {"night_delay_s": 5} | off | {"product_keogram": True}
    assert health.check(_device(last_status=status), True, NOW) == []
    assert health.check(_device(), True, NOW) == []


def test_dome_hint() -> None:
    """Roadmap C12: forecast clear, camera overcast for two hours."""
    now = dt.datetime(2026, 10, 13, 23, 30, tzinfo=dt.UTC)
    samples = [(now - dt.timedelta(minutes=10 * i), 0.95) for i in range(12)]
    clear = {dt.datetime(2026, 10, 13, h, tzinfo=dt.UTC): 5 for h in range(20, 24)}
    hint = health.dome_hint(samples, clear, now)
    assert hint is not None
    assert hint.key == "dome"
    # Clouds in the forecast, a clear moment, too few samples or no forecast: no hint.
    assert health.dome_hint(samples, dict.fromkeys(clear, 60), now) is None
    assert health.dome_hint([*samples[:-1], (now, 0.2)], clear, now) is None
    assert health.dome_hint(samples[:3], clear, now) is None
    assert health.dome_hint(samples, {}, now) is None


def _with_checks(*checks: tuple[str, str], disk: float = 50) -> Device:
    """SPEC §6.3 ``checks``: (id, state) pairs, detail "<id> tun"."""
    items = [{"id": i, "state": s, "detail": f"{i} tun"} for i, s in checks]
    return _device(last_status={"time_trusted": True, "disk_free_pct": disk, "checks": items})


def test_setup_card_and_check_warnings() -> None:
    assert health.setup_steps(_device()) == []  # an older agent: no checks, no card
    done = _with_checks(("frames", "ok"), ("mask", "ok"), ("orientation", "ok"))
    assert health.setup_steps(done) == []
    fresh = _with_checks(
        ("power", "ok"), ("frames", "ok"), ("mask", "warn"), ("orientation", "fail")
    )
    assert [(s.title, s.state, s.detail) for s in health.setup_steps(fresh)] == [
        ("Bilder kommen an", "ok", "frames tun"),
        ("Himmelsmaske gelernt", "warn", "mask tun"),
        ("Ausrichtung (Norden) bestimmt", "fail", "orientation tun"),
    ]
    # Setup steps are not repeated as warnings; other fails are, by their detail, unknown
    # ids too; what the hub says itself (free disk) is said once.
    many = _with_checks(
        ("orientation", "fail"), ("power", "fail"), ("dew", "fail"), ("weather", "warn"),
        ("disk", "fail"), disk=5,
    )  # fmt: skip
    assert [(p.key, p.text) for p in health.check(many, True, NOW)] == [
        ("disk", "Nur noch 5 % Speicher frei."),
        ("check_power", "power tun"),
        ("check_dew", "dew tun"),
    ]


async def test_camera_page_shows_setup_card(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    dev = FakeDevice()
    await paired_token(client, dev)
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        await db.execute(
            update(Device)
            .where(Device.id == dev.device_id)
            .values(last_status={"checks": [{"id": "mask", "state": "warn", "detail": "Abwarten"}]})
        )
        await db.commit()
    page = (await client.get(f"/cameras/{dev.device_id}")).text
    assert "Einrichtung" not in page  # offline: the last status may be old

    def online(_device_id: str) -> bool:
        return True

    monkeypatch.setattr(app.state.connections, "is_online", online)
    page = (await client.get(f"/cameras/{dev.device_id}")).text
    assert "<h2>Einrichtung</h2>" in page
    assert "<strong>Himmelsmaske gelernt</strong>: Abwarten" in page


async def test_all_well_only_says_connected_while_it_is(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Benjamin, 2026-11-05: "verbunden" next to OFFLINE contradicted itself."""
    dev = FakeDevice()
    await paired_token(client, dev)
    maker: async_sessionmaker[AsyncSession] = app.state.sessionmaker
    async with maker() as db:
        await db.execute(
            update(Device)
            .where(Device.id == dev.device_id)
            .values(last_seen_at=dt.datetime.now(dt.UTC))
        )
        await db.commit()

    async def well(*_args: object) -> list[health.Problem]:
        return []

    monkeypatch.setattr(health, "full_check", well)
    page = (await client.get(f"/cameras/{dev.device_id}")).text
    assert "Gerade nicht verbunden (zuletzt" in page
    assert "Alles in Ordnung: verbunden" not in page

    def online(_device_id: str) -> bool:
        return True

    monkeypatch.setattr(app.state.connections, "is_online", online)
    page = (await client.get(f"/cameras/{dev.device_id}")).text
    assert "Alles in Ordnung: verbunden" in page


def test_waiting_says_why_and_what_to_do() -> None:
    """SPEC §6.3 `waiting`: instead of "no new pictures", the reason and the next step."""
    status: dict[str, object] = {"time_trusted": True, "disk_free_pct": 50, "settings": {}}
    place = _device(
        last_status={**status, "waiting": {"reason": "location", "since": NOW.isoformat()}},
        last_frame=None,
    )
    found = health.check(place, True, NOW)
    assert [(p.key, p.level) for p in found] == [("waiting_location", "warn")]
    assert "Einrichtung in der allskyhub-App" in found[0].text
    broken = _device(
        last_status={
            **status,
            "waiting": {"reason": "camera", "since": NOW.isoformat(), "message": "no camera found"},
        },
        last_frame=None,
    )
    found = health.check(broken, True, NOW)
    assert [(p.key, p.level) for p in found] == [("waiting_camera", "error")]
    assert "no camera found" in found[0].text
    assert health.waiting(broken) == ("camera", "no camera found")
    assert health.waiting(_device()) is None
    assert health.waiting(_device(last_status={"waiting": {"reason": "other"}})) is None


def test_a_camera_that_swaps() -> None:
    """SPEC §6.3 `memory` (allsky-modules#445): much swapped out and little memory left."""
    mb = 1024 * 1024

    def memory(**values: int) -> list[str]:
        status = {"time_trusted": True,
                  "memory": {"total": 2048 * mb, "available": 200 * mb, "swap_total": 512 * mb,
                             "swap_used": 300 * mb} | values}  # fmt: skip
        return [p.key for p in health.check(_device(last_status=status), True, NOW)]

    assert memory() == ["swapping"]
    problems = health.check(_device(last_status={"time_trusted": True, "memory": {
        "total": 2048 * mb, "available": 200 * mb, "swap_total": 512 * mb,
        "swap_used": 300 * mb}}), True, NOW)  # fmt: skip
    assert problems[0].text.startswith("Die Kamera lagert Speicher aus")
    assert memory(available=1000 * mb) == []  # swap left over from a burst, memory free
    assert memory(swap_used=50 * mb) == []
    assert health.swapping(None) is False
    assert health.swapping({"total": 1}) is False  # an older or broken value
