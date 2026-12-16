"""Old nights still to announce to the hub, kept across restarts (SPEC §6.7, roadmap L18)."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

BACKLOG_NAME = "hub_backlog.json"
# Nights whose sky log alone goes to the hub once (SPEC §6.7), and the mark that the
# nights from before that rule were queued.
SKY_BACKLOG_NAME = "hub_sky_backlog.json"
SKY_QUEUED_NAME = "hub_sky_queued"
# The estimates the hub has (SPEC §6.7 "Estimated nights"): night id -> the file's signature.
ESTIMATES_SENT_NAME = "hub_estimates_sent.json"


class Backlog:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()

    def _read(self) -> list[str]:
        try:
            data: object = json.loads(self._path.read_text())
        except (OSError, ValueError):
            return []
        items = cast(list[Any], data) if isinstance(data, list) else []
        return [n for n in items if isinstance(n, str) and len(n) == 8 and n.isdigit()]

    def _write(self, nights: list[str]) -> None:
        if not nights:
            self._path.unlink(missing_ok=True)
            return
        # A fresh, random name (O_EXCL): the import runs as root in the agent's folder and
        # must never write through a link planted there.
        fd, name = tempfile.mkstemp(prefix=".backlog-", dir=self._path.parent)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(nights))
        Path(name).replace(self._path)

    def add(self, nights: list[str], owner: tuple[int, int] | None = None) -> None:
        with self._lock:
            merged = sorted(set(self._read()) | set(nights))
            self._write(merged)
            if owner is not None and self._path.exists() and os.geteuid() == 0:
                os.chown(self._path, *owner, follow_symlinks=False)

    def next(self) -> str | None:
        with self._lock:
            nights = self._read()
            return nights[0] if nights else None

    def done(self, night: str) -> None:
        with self._lock:
            self._write([n for n in self._read() if n != night])


def queue_sky_logs(data: Path, nights: list[str]) -> Backlog:
    """The sky backlog; the first time, with `nights` (the stored nights that have a sky
    log and are over): the hub of a camera that imported or was offline before SPEC §6.7
    sent sky logs never got their measurements."""
    backlog = Backlog(data / SKY_BACKLOG_NAME)
    mark = data / SKY_QUEUED_NAME
    if not mark.exists():
        try:
            backlog.add(nights)
            mark.touch()
        except OSError:  # a full or read-only card: capture goes on, next start tries again
            pass
    return backlog


class EstimateQueue:
    """Nights whose estimate (SPEC §5.1 `estimate.json`) is still to go to the hub: each
    once, and again when its file changed. `found` lists the nights that have one with a
    signature of the file; it is asked again every `rescan_s`, so estimates written while
    the agent runs go out without a restart."""

    def __init__(
        self,
        path: Path,
        found: Callable[[], dict[str, str]],
        rescan_s: float = 600.0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._path = path
        self._found = found
        self._rescan_s = rescan_s
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._todo: dict[str, str] = {}
        self._scanned: float | None = None

    def _sent(self) -> dict[str, str]:
        try:
            data: object = json.loads(self._path.read_text())
        except (OSError, ValueError):
            return {}
        items = cast(dict[Any, Any], data) if isinstance(data, dict) else {}
        return {k: v for k, v in items.items() if isinstance(k, str) and isinstance(v, str)}

    def next(self) -> str | None:
        with self._lock:
            now = self._monotonic()
            if not self._todo and (self._scanned is None or now - self._scanned >= self._rescan_s):
                self._scanned = now
                sent = self._sent()
                self._todo = {n: sig for n, sig in self._found().items() if sent.get(n) != sig}
            return min(self._todo) if self._todo else None

    def done(self, night: str) -> None:
        with self._lock:
            signature = self._todo.pop(night, None)
            if signature is None:
                return
            sent = {**self._sent(), night: signature}
            try:
                fd, name = tempfile.mkstemp(prefix=".estimates-", dir=self._path.parent)
                with os.fdopen(fd, "w") as f:
                    f.write(json.dumps(sent, sort_keys=True))
                Path(name).replace(self._path)
            except OSError:  # a full card: the night goes again after the next start
                pass
