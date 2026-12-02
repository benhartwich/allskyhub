"""The Android store build's version and build number (deploy/android/
allskyhub-android-build.sh, store_version): the version iOS got automatically, and a version
code Google has not seen yet (Benjamin 2026-12-02, allsky's review of #560)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy/android/allskyhub-android-build.sh"
FUNCTION = re.search(r"^store_version\(\) \{\n.*?^\}\n", SCRIPT.read_text(), re.M | re.S)

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _run(tmp_path: Path, version: str, wanted: str, build: int, commit: str,
         last: tuple[int, str, str] | None) -> tuple[str, int]:  # fmt: skip
    if last is not None:
        number, last_version, last_commit = last
        latest = {"build": number, "version": last_version, "commit": last_commit}
        (tmp_path / "latest.json").write_text(json.dumps(latest))
    assert FUNCTION is not None
    shell = (FUNCTION.group(0) + 'RELEASE=$1 version=$2 wanted=$3 build=$4 commit=$5\n'
             'store_version\necho "$version $build"\n')  # fmt: skip
    out = subprocess.run(
        ["bash", "-c", shell, "test", str(tmp_path), version, wanted, str(build), commit],
        capture_output=True, text=True, check=True,
    ).stdout.split()  # fmt: skip
    return out[0], int(out[1])


@pytest.mark.parametrize(
    ("version", "wanted", "build", "commit", "last", "expected"),
    [
        # Apple closed 1.6.0: the same commit as 1.6.1 needs a new code.
        ("1.6.0", "1.6.1", 537, "c537", (537, "1.6.0", "c537"), ("1.6.1", 538)),
        # The very same build again keeps its number (Google has it).
        ("1.6.0", "1.6.1", 537, "c537", (538, "1.6.1", "c537"), ("1.6.1", 538)),
        # A new commit after the raise: its count 538 is taken already.
        ("1.6.0", "1.6.1", 538, "c538", (538, "1.6.1", "c537"), ("1.6.1", 539)),
        # No automatic version: as before.
        ("1.6.0", "", 537, "c537", (537, "1.6.0", "c537"), ("1.6.0", 537)),
        # main raised by hand past the automatic one: main counts.
        ("1.7.0", "1.6.1", 545, "c545", (538, "1.6.1", "c537"), ("1.7.0", 545)),
        # New commits and the raise: the commit count is free.
        ("1.6.0", "1.6.1", 540, "c540", (537, "1.6.0", "c537"), ("1.6.1", 540)),
        # The first store build.
        ("0.7.2", "0.7.3", 85, "c85", None, ("0.7.3", 85)),
    ],
)
def test_store_version(
    tmp_path: Path,
    version: str,
    wanted: str,
    build: int,
    commit: str,
    last: tuple[int, str, str] | None,
    expected: tuple[str, int],
) -> None:
    assert _run(tmp_path, version, wanted, build, commit, last) == expected
