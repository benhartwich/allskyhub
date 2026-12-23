"""A build container runs again when an Android SDK package came broken from Google
(deploy/android/allskyhub-android-build.sh, sdk_retry; a release ended so, 2026-12-23)."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy/android/allskyhub-android-build.sh"
FUNCTION = re.search(r"^sdk_retry\(\) \{.*?^\}\n", SCRIPT.read_text(), re.M | re.S)
BROKEN = "Warning: An error occurred while preparing SDK package NDK (Side by side) 28.2: Error"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _run(tmp_path: Path, says: str, good_from: int) -> tuple[int, int, str]:
    """The exit code, the number of runs and the output, under the script's own error
    handling; the command succeeds from its ``good_from``th run on."""
    command = tmp_path / "build"
    command.write_text(
        f"#!/bin/bash\necho x >> '{tmp_path}/runs'\n"
        f"(($(wc -l < '{tmp_path}/runs') >= {good_from})) && exit 0\n"
        f"echo '{says}' >&2\nexit 7\n"
    )
    command.chmod(0o755)
    assert FUNCTION is not None
    shell = ("set -euo pipefail\nset -E\ntrap 'echo TRAP' ERR\n" + FUNCTION.group(0) +
             'main() { sdk_retry "$1"; echo DONE; }\nmain "$1"\n')  # fmt: skip
    done = subprocess.run(
        ["bash", "-c", shell, "test", str(command)],
        capture_output=True, text=True, check=False,
        env={"PATH": "/usr/bin:/bin", "TMPDIR": str(tmp_path), "ALLSKYHUB_SDK_RETRY_WAIT": "0"},
    )  # fmt: skip
    runs = len((tmp_path / "runs").read_text().splitlines())
    assert not list(tmp_path.glob("tmp.*"))  # the copy of the output is gone
    return done.returncode, runs, done.stdout


def test_a_broken_package_is_loaded_again(tmp_path: Path) -> None:
    code, runs, out = _run(tmp_path, BROKEN, 2)
    assert (code, runs) == (0, 2)
    assert "neuer Versuch (2 von 3)" in out
    assert "TRAP" not in out  # else the hub would read "failed" while it still builds
    assert out.endswith("DONE\n")


def test_it_gives_up_after_three(tmp_path: Path) -> None:
    code, runs, out = _run(tmp_path, BROKEN, 9)
    assert (code, runs) == (7, 3)
    assert "TRAP" in out
    assert "DONE" not in out


def test_another_failure_counts_at_once(tmp_path: Path) -> None:
    code, runs, out = _run(tmp_path, "error: expected a semicolon", 2)
    assert (code, runs) == (7, 1)
    assert "TRAP" in out


def test_both_flutter_builds_use_it() -> None:
    text = SCRIPT.read_text()
    assert "sdk_retry docker run --rm --name allskyhub-android-build" in text
    assert "run=(sdk_retry docker run --rm --name allskyhub-android-release" in text
