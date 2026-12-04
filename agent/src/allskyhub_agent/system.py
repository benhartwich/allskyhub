"""System facts for the `status` message (SPEC §6.3). Every reader fails soft to None/False."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

# systemd-timesyncd creates this file once the clock is synchronized (Raspberry Pi OS).
_TIMESYNC_FLAG = Path("/run/systemd/timesync/synchronized")
_CPU_TEMP = Path("/sys/class/thermal/thermal_zone0/temp")
_UPTIME = Path("/proc/uptime")


def time_trusted(flag: Path = _TIMESYNC_FLAG) -> bool:
    """SPEC §4.4: True once the system clock has been NTP-synchronized."""
    return flag.exists()


def cpu_temp_c(path: Path = _CPU_TEMP) -> float | None:
    try:
        return round(int(path.read_text().strip()) / 1000.0, 1)
    except (OSError, ValueError):
        return None


def disk_free_pct(path: Path) -> float | None:
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    return round(100.0 * usage.free / usage.total, 1) if usage.total else None


def uptime_s(path: Path = _UPTIME) -> int:
    try:
        return int(float(path.read_text().split()[0]))
    except (OSError, ValueError, IndexError):
        return 0


# --- the local UI's system page (roadmap L12) -------------------------------------------
_LOADAVG = Path("/proc/loadavg")
_MEMINFO = Path("/proc/meminfo")
_MODEL = Path("/proc/device-tree/model")
_OS_RELEASE = Path("/etc/os-release")
_HWMON = Path("/sys/class/hwmon")
# vcgencmd get_throttled bits: now (0-3) and since boot (16-19).
_THROTTLE_BITS = {
    0: "under_voltage",
    1: "freq_capped",
    2: "throttled",
    3: "temp_limit",
    16: "under_voltage_seen",
    17: "freq_capped_seen",
    18: "throttled_seen",
    19: "temp_limit_seen",
}


def load_avg(path: Path = _LOADAVG) -> list[float] | None:
    try:
        return [float(x) for x in path.read_text().split()[:3]]
    except (OSError, ValueError):
        return None


def memory(path: Path = _MEMINFO) -> dict[str, int] | None:
    """Total and available memory in bytes, and the swap's size and use (0 without swap:
    a camera that swaps captures and saves slowly, allsky-modules#445)."""
    try:
        rows = dict(line.split(":", 1) for line in path.read_text().splitlines() if ":" in line)
        total = int(rows["MemTotal"].split()[0]) * 1024
        available = int(rows["MemAvailable"].split()[0]) * 1024
    except (OSError, ValueError, KeyError, IndexError):
        return None
    try:
        swap_total = int(rows["SwapTotal"].split()[0]) * 1024
        swap_free = int(rows["SwapFree"].split()[0]) * 1024
    except (ValueError, KeyError, IndexError):
        swap_total = swap_free = 0
    return {
        "total": total,
        "available": available,
        "swap_total": swap_total,
        "swap_used": max(0, swap_total - swap_free),
    }


# Swapping noticeably: much in swap and little memory left (both, as swap a burst filled
# may stay used for days while memory is free again).
SWAP_USED_MIN = 100 * 1024 * 1024
AVAILABLE_LOW = 0.15


def swapping(mem: dict[str, int] | None) -> bool:
    if not mem or not mem.get("total"):
        return False
    return (
        mem.get("swap_used", 0) > SWAP_USED_MIN and mem["available"] < AVAILABLE_LOW * mem["total"]
    )


def disk(path: Path) -> dict[str, int] | None:
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    return {"total": usage.total, "free": usage.free}


def model(path: Path = _MODEL) -> str | None:
    try:
        return path.read_text().strip("\x00\n ") or None
    except OSError:
        return None


def os_name(path: Path = _OS_RELEASE) -> str | None:
    try:
        for line in path.read_text().splitlines():
            if line.startswith("PRETTY_NAME="):
                return line.split("=", 1)[1].strip().strip('"') or None
    except OSError:
        pass
    return None


def power_flags(vcgencmd: str | None = None, hwmon: Path = _HWMON) -> list[str] | None:
    """Raspberry Pi power and heat warnings now and since boot (`vcgencmd
    get_throttled`), else under-voltage now from the rpi_volt sensor; None off a Pi."""
    exe = vcgencmd or shutil.which("vcgencmd")
    if exe is not None:
        try:
            out = subprocess.run(  # noqa: S603 - fixed arguments
                [exe, "get_throttled"], capture_output=True, text=True, timeout=5, check=False
            ).stdout
            value = int(out.strip().split("=", 1)[1], 16)
        except (OSError, subprocess.SubprocessError, ValueError, IndexError):
            pass
        else:
            return [name for bit, name in _THROTTLE_BITS.items() if value & (1 << bit)]
    try:
        for d in hwmon.iterdir():
            if (d / "name").read_text().strip() == "rpi_volt":
                alarm = (d / "in0_lcrit_alarm").read_text().strip()
                return ["under_voltage"] if alarm == "1" else []
    except OSError:
        pass
    return None


# --- `status.system` (SPEC §6.3) ----------------------------------------------------------
_SYSTEM_EVERY_S = 3600.0


def kernel() -> str | None:
    """The running kernel's release (`uname -r`)."""
    try:
        return os.uname().release or None
    except OSError:
        return None


def package_versions(names: Iterable[str], dpkg_query: str | None = None) -> dict[str, str]:
    """Installed versions of these Debian packages; packages that are not installed are left
    out, and without dpkg (simulator, laptop) the result is empty."""
    exe = dpkg_query or shutil.which("dpkg-query")
    wanted = set(names)
    if exe is None or not wanted:
        return {}
    try:
        out = subprocess.run(  # noqa: S603 - fixed arguments
            [exe, "-W", "-f", "${Package}\t${Version}\t${db:Status-Abbrev}\n", *sorted(wanted)],
            capture_output=True, text=True, timeout=20, check=False,
        ).stdout  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return {}
    found: dict[str, str] = {}
    for line in out.splitlines():
        parts = line.split("\t")
        # `ii` = installed; dpkg-query also lists removed packages it still knows.
        if len(parts) == 3 and parts[0] in wanted and parts[1] and parts[2].startswith("ii"):
            found[parts[0]] = parts[1]
    return found


class SystemFacts:
    """SPEC §6.3 `status.system`: read at the first status, then at most once an hour; every
    status repeats the last value."""

    def __init__(
        self,
        packages: Iterable[str],
        clock: Callable[[], float] = time.monotonic,
        read: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self._packages = tuple(packages)
        self._clock = clock
        self._read = read or self._read_system
        self._value: dict[str, Any] | None = None
        self._at = 0.0

    def _read_system(self) -> dict[str, Any]:
        return {"os": os_name(), "kernel": kernel(),
                "packages": package_versions(self._packages)}  # fmt: skip

    def current(self) -> dict[str, Any]:
        now = self._clock()
        if self._value is None or now - self._at >= _SYSTEM_EVERY_S:
            self._value, self._at = self._read(), now
        return self._value
