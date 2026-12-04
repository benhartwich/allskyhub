"""The local UI's system page (roadmap L12)."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from allskyhub_agent import system
from allskyhub_agent.live import LiveState
from allskyhub_agent.web.server import SystemPage, WebServer


def test_memory_load_model(tmp_path: Path) -> None:
    mem = tmp_path / "meminfo"
    mem.write_text("MemTotal:  8000000 kB\nMemFree:  100 kB\nMemAvailable:  6000000 kB\n")
    # Without swap lines (or no swap): 0.
    assert system.memory(mem) == {"total": 8_192_000_000, "available": 6_144_000_000,
                                  "swap_total": 0, "swap_used": 0}  # fmt: skip
    assert system.memory(tmp_path / "missing") is None
    load = tmp_path / "loadavg"
    load.write_text("0.97 1.06 1.01 2/312 591167\n")
    assert system.load_avg(load) == [0.97, 1.06, 1.01]
    model = tmp_path / "model"
    model.write_bytes(b"Raspberry Pi 4 Model B Rev 1.5\x00")
    assert system.model(model) == "Raspberry Pi 4 Model B Rev 1.5"
    osr = tmp_path / "os-release"
    osr.write_text('NAME="Debian"\nPRETTY_NAME="Debian GNU/Linux 13 (trixie)"\n')
    assert system.os_name(osr) == "Debian GNU/Linux 13 (trixie)"


def test_power_flags(tmp_path: Path) -> None:
    fake = tmp_path / "vcgencmd"
    fake.write_text("#!/bin/sh\necho throttled=0x50005\n")
    fake.chmod(0o755)
    assert system.power_flags(str(fake)) == [
        "under_voltage",
        "throttled",
        "under_voltage_seen",
        "throttled_seen",
    ]
    # Without vcgencmd: under-voltage now from the rpi_volt sensor.
    sensor = tmp_path / "hwmon" / "hwmon1"
    sensor.mkdir(parents=True)
    (sensor / "name").write_text("rpi_volt\n")
    (sensor / "in0_lcrit_alarm").write_text("1\n")
    missing = str(tmp_path / "no-vcgencmd")
    assert system.power_flags(missing, tmp_path / "hwmon") == ["under_voltage"]
    assert system.power_flags(missing, tmp_path / "nothing") is None


@pytest.fixture
def web() -> Iterator[tuple[int, list[str]]]:
    asked: list[str] = []

    def action(name: str) -> str | None:
        asked.append(name)
        return "Nicht erlaubt." if name == "shutdown" else None

    page = SystemPage(lambda: {"uptime_s": 42}, action)
    server = WebServer(LiveState(), "127.0.0.1", 0, system_page=page)
    server.start()
    yield server.port, asked
    server.stop()


def _call(port: int, path: str, post: bool = False) -> tuple[int, Any]:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=b"" if post else None)
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_routes(web: tuple[int, list[str]]) -> None:
    port, asked = web
    assert _call(port, "/api/system") == (200, {"uptime_s": 42})
    assert _call(port, "/api/system/reboot", post=True) == (202, {"action": "reboot"})
    status, body = _call(port, "/api/system/shutdown", post=True)
    assert status == 503
    assert json.loads(body) == {"detail": "Nicht erlaubt."}
    assert _call(port, "/api/system/format", post=True)[0] == 404
    assert asked == ["reboot", "shutdown"]


def test_update_facts_and_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Roadmap L14: the agent only leaves a word for the root updater.
    from allskyhub_agent import cli

    install = tmp_path / "opt"
    for v in ("0.1.0-aaa", "0.2.0"):
        (install / "releases" / v).mkdir(parents=True)
    (install / "current").symlink_to(Path("releases") / "0.2.0")
    unit = tmp_path / "allskyhub-updater.path"
    monkeypatch.setattr(cli, "UPDATE_REQUEST", tmp_path / "update-request")
    facts = cli.update_facts(install, unit)
    assert (facts["release"], facts["releases"], facts["updater"]) == (
        "0.2.0", ["0.1.0-aaa", "0.2.0"], False,
    )  # fmt: skip
    assert not cli.request_update("now", unit)  # no updater on this installation
    unit.touch()
    assert cli.request_update("rollback", unit)
    assert (tmp_path / "update-request").read_text() == "rollback\n"
    assert cli.update_facts(install, unit)["pending"]


def test_package_versions(tmp_path: Path) -> None:
    """SPEC §6.3 `system.packages`: installed ones only, nothing without dpkg."""
    fake = tmp_path / "dpkg-query"
    fake.write_text(
        "#!/bin/sh\n"
        "printf 'openssl\\t3.5.1-1+deb13u1\\tii \\n'\n"
        "printf 'sudo\\t1.9.16p2-3\\trc \\n'\n"
        "printf 'other\\t1.0\\tii \\n'\n"
        "echo 'dpkg-query: no packages found matching ffmpeg' >&2\nexit 1\n"
    )
    fake.chmod(0o755)
    found = system.package_versions(("openssl", "sudo", "ffmpeg"), str(fake))
    assert found == {"openssl": "3.5.1-1+deb13u1"}
    assert system.package_versions(("openssl",), str(tmp_path / "missing")) == {}
    assert system.kernel()


def test_system_facts_read_hourly() -> None:
    """Read at the first status, then at most once an hour; the last value in between."""
    now = [0.0]
    reads: list[int] = []

    def read() -> dict[str, Any]:
        reads.append(1)
        return {"os": "Debian", "kernel": f"k{len(reads)}", "packages": {}}

    facts = system.SystemFacts((), clock=lambda: now[0], read=read)
    assert facts.current()["kernel"] == "k1"
    now[0] = 3599.0
    assert facts.current()["kernel"] == "k1"
    now[0] = 3600.0
    assert facts.current()["kernel"] == "k2"
    assert len(reads) == 2


def test_swap_and_when_it_slows_the_camera(tmp_path: Path) -> None:
    """allsky-modules#445: a 2 GB Pi 4 swapped over the timelapse; capture slowed down."""
    mem = tmp_path / "meminfo"
    mem.write_text("MemTotal: 2000000 kB\nMemAvailable: 200000 kB\n"
                   "SwapTotal: 512000 kB\nSwapFree: 312000 kB\n")  # fmt: skip
    found = system.memory(mem)
    assert found is not None
    assert found == {"total": 2_048_000_000, "available": 204_800_000,
                     "swap_total": 524_288_000, "swap_used": 204_800_000}  # fmt: skip
    assert system.swapping(found)
    # Much in swap, but memory free again (a burst long ago): no hint.
    assert not system.swapping(found | {"available": 1_000_000_000})
    # Little memory, little swap: no hint either.
    assert not system.swapping(found | {"swap_used": 50 * 1024 * 1024})
    assert not system.swapping(None)
    # An older dict without the swap keys.
    assert not system.swapping({"total": 1, "available": 0})
