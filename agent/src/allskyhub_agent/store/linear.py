"""Linear frames for the deep stack (SPEC §4.15): `<data>/linear/<night-id>/<name>.png`.

They are the first to go when space runs short: none is written under 15 % free disk, the
oldest are removed before any night, and none stays longer than two days after its night.

TODO(#626): while the hub fetches, a linear frame is to be held in memory and uploaded from
there, and written to the card only after two minutes (SPEC §4.15, card wear). Until then
every one is written here, so no profile may switch `raw_night` on.
"""

from __future__ import annotations

import logging
import shutil
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from allskyhub_agent.process.raw import U16, encode_png

log = logging.getLogger(__name__)

MIN_FREE_PCT = 15.0
KEEP_DAYS = 2


def _disk_usage(path: Path) -> tuple[int, int]:
    """(total, free) bytes of the file system that holds `path`."""
    u = shutil.disk_usage(path)
    return u.total, u.free


def _is_night(name: str) -> bool:
    return len(name) == 8 and name.isdigit()


class LinearStore:
    def __init__(self, root: Path, usage: Callable[[Path], tuple[int, int]] | None = None) -> None:
        self._dir = root / "linear"
        self._usage = usage or _disk_usage
        self._full_night: str | None = None  # the night whose "no room" was logged

    def _free_pct(self) -> float:
        probe = self._dir if self._dir.is_dir() else self._dir.parent
        total, free = self._usage(probe)
        return 100.0 * free / total if total > 0 else 100.0

    def save(self, night: str, name: str, rgb: U16) -> bool:
        """Write the linear frame of the stored frame `name`; False when there is no room
        or the write failed. The capture goes on either way (architecture rule 1)."""
        try:
            if self._free_pct() < MIN_FREE_PCT:
                if self._full_night != night:
                    self._full_night = night
                    log.warning("linear frames: less than %.0f %% of the disk is free, none "
                                "written", MIN_FREE_PCT)  # fmt: skip
                return False
            folder = self._dir / night
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / (Path(name).stem + ".png")
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(encode_png(rgb))
            tmp.replace(path)  # never a half-written file under its final name
        except (OSError, ValueError) as exc:
            log.warning("linear frame %s/%s not written: %s", night, name, exc)
            return False
        return True

    def path_for(self, night: str, name: str) -> Path | None:
        """The linear file of the stored frame `name`; None if there is none (any more)."""
        if not _is_night(night) or "/" in name or name.startswith("."):
            return None
        path = self._dir / night / (Path(name).stem + ".png")
        return path if path.is_file() else None

    def names(self, night: str) -> list[str]:
        """The stored frames of a night that have a linear file, as `<name>.jpg`."""
        folder = self._dir / night
        if not _is_night(night) or not folder.is_dir():
            return []
        return sorted(p.stem + ".jpg" for p in folder.glob("*.png"))

    def remove(self, night: str, name: str) -> None:
        path = self.path_for(night, name)
        if path is not None:
            path.unlink(missing_ok=True)

    def remove_night(self, night: str) -> None:
        if _is_night(night):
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
