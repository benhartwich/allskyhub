"""Linear frames for the deep stack (SPEC §4.15): `<data>/linear/<night-id>/<name>.png`.

They are the first to go when space runs short: none is written under 15 % free disk, the
oldest are removed before any night, and none stays longer than two days after its night.

A card wears from writing. While the hub fetches the linear frames, a new one is therefore
held in memory and uploaded from there; it is written to the card only when the hub has not
fetched it within two minutes, and at most three wait in memory. "The hub fetches" means: it
fetched one within the last five minutes. The first frame of a night, and every frame of a
camera whose hub does not fetch, goes to the card at once.

The capture thread saves, the hub's thread reads and removes: one lock guards the frames in
memory and the step from there to the card, so a frame is always found in one of the two,
and one the hub has fetched meanwhile is not written after it.
"""

from __future__ import annotations

import logging
import shutil
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from allskyhub_agent.process.raw import U16, decode_png, encode_png

log = logging.getLogger(__name__)

MIN_FREE_PCT = 15.0
KEEP_DAYS = 2
HOLD_S = 120.0  # in memory at most this long before it goes to the card
MAX_HELD = 3
FETCH_WINDOW_S = 300.0  # the hub "fetches" while its last fetch is not older


def _disk_usage(path: Path) -> tuple[int, int]:
    """(total, free) bytes of the file system that holds `path`."""
    u = shutil.disk_usage(path)
    return u.total, u.free


def _is_night(name: str) -> bool:
    return len(name) == 8 and name.isdigit()


def _key(night: str, name: str) -> tuple[str, str] | None:
    if not _is_night(night) or "/" in name or name.startswith("."):
        return None
    return night, Path(name).stem


class LinearStore:
    def __init__(
        self,
        root: Path,
        usage: Callable[[Path], tuple[int, int]] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._dir = root / "linear"
        self._usage = usage or _disk_usage
        self._monotonic = monotonic
        self._full_night: str | None = None  # the night whose "no room" was logged
        self._lock = threading.Lock()
        # (night, stem) → (held since, the PNG), oldest first.
        self._held: dict[tuple[str, str], tuple[float, bytes]] = {}
        self._fetched_at: float | None = None

    def _free_pct(self) -> float:
        probe = self._dir if self._dir.is_dir() else self._dir.parent
        total, free = self._usage(probe)
        return 100.0 * free / total if total > 0 else 100.0

    def save(self, night: str, name: str, rgb: U16) -> bool:
        """Keep the linear frame of the stored frame `name`: in memory while the hub
        fetches, else on the card. False when there is no room or the write failed. The
        capture goes on either way (architecture rule 1)."""
        key = _key(night, name)
        if key is None:
            return False
        try:
            data = encode_png(rgb)
        except ValueError as exc:
            log.warning("linear frame %s/%s not encoded: %s", night, name, exc)
            return False
        self.flush()
        now = self._monotonic()
        with self._lock:
            fetching = self._fetched_at is not None and now - self._fetched_at <= FETCH_WINDOW_S
            if not fetching:
                return self._write(key, data)
            self._held[key] = (now, data)
            for old in list(self._held)[:-MAX_HELD]:
                # More than three wait: the oldest go to the card.
                self._write(old, self._held[old][1])
                del self._held[old]
        return True

    def _write(self, key: tuple[str, str], data: bytes) -> bool:
        night, stem = key
        try:
            if self._free_pct() < MIN_FREE_PCT:
                if self._full_night != night:
                    self._full_night = night
                    log.warning("linear frames: less than %.0f %% of the disk is free, none "
                                "written", MIN_FREE_PCT)  # fmt: skip
                return False
            folder = self._dir / night
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / (stem + ".png")
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(path)  # never a half-written file under its final name
        except OSError as exc:
            log.warning("linear frame %s/%s not written: %s", night, stem, exc)
            return False
        return True

    def flush(self, everything: bool = False) -> int:
        """Write the frames that waited two minutes in memory to the card (`everything`:
        all of them, before the agent ends or a night is stacked). Returns how many."""
        now = self._monotonic()
        with self._lock:
            due = [k for k, (since, _) in self._held.items() if everything or now - since >= HOLD_S]
            for key in due:
                # Written before it leaves the memory, and under the lock: `read` finds it
                # in one of the two, and `fetched` cannot remove the file before it is there.
                self._write(key, self._held[key][1])
                del self._held[key]
        return len(due)

    def read(self, night: str, name: str) -> bytes | None:
        """The linear frame's PNG, from memory or the card; None if there is none."""
        key = _key(night, name)
        if key is None:
            return None
        with self._lock:
            held = self._held.get(key)
            if held is not None:
                return held[1]
            path = self.path_for(night, name)
            try:
                return path.read_bytes() if path is not None else None
            except OSError:
                return None

    def fetched(self, night: str, name: str) -> None:
        """SPEC §6.5: the hub has it, so it goes, and the next ones wait in memory."""
        key = _key(night, name)
        with self._lock:
            self._fetched_at = self._monotonic()
            if key is not None:
                self._held.pop(key, None)
            self.remove(night, name)
        if key is not None:
            mark = self._dir / f"{night}.fetched"
            try:  # for `hub_fetched`, also after a restart; once a night, the card wears
                if not mark.is_file():
                    self._dir.mkdir(parents=True, exist_ok=True)
                    mark.touch()
            except OSError as exc:
                log.warning("linear frames: cannot note the hub's fetch of %s: %s", night, exc)

    def hub_fetched(self, night: str) -> bool:
        """SPEC §4.15 "Who stacks": the hub fetched a linear frame of this night, so it
        builds the night's deep stack and the camera does not."""
        return _is_night(night) and (self._dir / f"{night}.fetched").is_file()

    def read_rgb(self, night: str, name: str) -> U16 | None:
        """The linear frame as an image, None if there is none or it cannot be read."""
        data = self.read(night, name)
        if data is None:
            return None
        try:
            return decode_png(data)
        except ValueError as exc:
            log.warning("linear frame %s/%s cannot be read: %s", night, name, exc)
            return None

    def path_for(self, night: str, name: str) -> Path | None:
        """The linear file of the stored frame `name`; None if there is none (any more)."""
        if not _is_night(night) or "/" in name or name.startswith("."):
            return None
        path = self._dir / night / (Path(name).stem + ".png")
        return path if path.is_file() else None

    def names(self, night: str) -> list[str]:
        """The stored frames of a night that have a linear frame, on the card or in
        memory, as `<name>.jpg`."""
        if not _is_night(night):
            return []
        with self._lock:
            stems = {stem for held_night, stem in self._held if held_night == night}
        folder = self._dir / night
        if folder.is_dir():
            stems.update(p.stem for p in folder.glob("*.png"))
        return sorted(stem + ".jpg" for stem in stems)

    def remove(self, night: str, name: str) -> None:
        path = self.path_for(night, name)
        if path is not None:
            path.unlink(missing_ok=True)

    def remove_night(self, night: str) -> None:
        """Every linear frame of a night, on the card and in memory."""
        if _is_night(night):
            with self._lock:
                for key in [k for k in self._held if k[0] == night]:
                    del self._held[key]
                shutil.rmtree(self._dir / night, ignore_errors=True)

    def _nights(self) -> list[str]:
        if not self._dir.is_dir():
            return []
        return sorted(d.name for d in self._dir.iterdir() if d.is_dir() and _is_night(d.name))

    def cleanup(self, current_night: str) -> list[str]:
        """Remove the nights that ended two days ago or earlier; returns them."""
        today = datetime.strptime(current_night, "%Y%m%d")  # noqa: DTZ007
        cutoff = (today - timedelta(days=KEEP_DAYS)).strftime("%Y%m%d")
        removed = [n for n in self._nights() if n <= cutoff]
        for night in removed:
            self.remove_night(night)
        if self._dir.is_dir():
            for mark in self._dir.glob("*.fetched"):
                if mark.stem <= cutoff:
                    mark.unlink(missing_ok=True)
        return removed

    def make_room(self, min_free_pct: float) -> int:
        """SPEC §4.15: the oldest linear frames go, also the current night's, until
        `min_free_pct` of the disk is free or none is left. Returns how many went."""
        removed = 0
        for night in self._nights():
            folder = self._dir / night
            for path in sorted(folder.glob("*.png")):
                if self._free_pct() >= min_free_pct:
                    return removed
                path.unlink(missing_ok=True)
                removed += 1
            if not any(folder.iterdir()):
                folder.rmdir()
        return removed
