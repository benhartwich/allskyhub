"""When to plate-solve and what status reports (SPEC §4.8).

The solve takes about 20 s on a Pi 4, so it runs in its own thread on a stored frame:
a clear frame at astronomical night (sky meter: little cloud, many stars) with a second
clear frame 20-40 min before it, at most a few tries per night, and again after a week
to notice a camera that was bumped or turned. The result is kept on disk.

Lens refit (SPEC §4.8, RMS PR #1154/#1158): once a night, on a clear frame, the stars are
matched from the kept orientation and their pairs (alt, az, x, y) kept per night for the
last `refit_keep_nights` nights (`calibration/lens_pairs.json`). From `refit_min_nights`
nights on, the lens is fitted to all of them at once: many more stars across the whole
sky than one frame has, so the distortion and the tilt stay right as the housing settles.
A night whose own fit lies away from the kept orientation (turned or shifted) means the
camera moved: the pairs start again from that night, and its fit becomes the orientation.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path

import cv2
import numpy as np
import numpy.typing as npt

from allskyhub_protocol import FrameInfo, Lens, Orientation, SkyMetrics
from allskyhub_solve.solve import Solution, fit_pooled, match_stars, solve

PAIRS_FILE = "lens_pairs.json"

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class OrientationConfig:
    max_sun_deg: float = -18.0
    max_cloud: float = 0.1
    min_stars: int = 150
    pair_min_s: float = 1200.0  # the second frame: 20 to 40 min earlier
    pair_max_s: float = 2400.0
    retry_s: float = 1800.0  # between tries in one night
    max_tries: int = 3  # per night
    resolve_after: timedelta = timedelta(days=7)
    refit_min_nights: int = 3
    refit_keep_nights: int = 7
    refit_pairs_per_night: int = 400
    # A night's own fit this far from the kept one: the camera moved.
    moved_deg: float = 0.25
    moved_px_frac: float = 0.003  # of the frame width, for the centre


def read_orientation(path: Path) -> tuple[Solution, datetime] | None:
    """The kept solution and when it was solved, None if there is none (yet)."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        sol = Solution(**{k: v for k, v in raw.items() if k not in ("solved_at", "nights")})
        at = datetime.fromisoformat(raw["solved_at"])
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
    return sol, at


def deltas(new: Solution, kept: Solution) -> tuple[float, float, float]:
    """How far one fit lies from another: turn and tilt in degrees, the centre in px."""
    turn = abs((new.rot - kept.rot + 180.0) % 360.0 - 180.0)
    tilt = max(abs(new.tilt_east - kept.tilt_east), abs(new.tilt_north - kept.tilt_north))
    return turn, tilt, float(np.hypot(new.cx - kept.cx, new.cy - kept.cy))


class Orienter:
    def __init__(
        self,
        path: Path,
        location: Callable[[], tuple[float, float] | None],
        time_trusted: Callable[[], bool] = lambda: True,
        cfg: OrientationConfig | None = None,
    ) -> None:
        self._path = path
        self._location = location
        self._time_trusted = time_trusted
        self._cfg = cfg or OrientationConfig()
        self._lock = threading.Lock()
        self._solution: Solution | None = None
        self._solved_at: datetime | None = None
        self._clear: list[tuple[datetime, Path]] = []
        self._night: str | None = None
        self._tries = 0
        self._last_try: datetime | None = None
        self._thread: threading.Thread | None = None
        self._nights = 0  # nights the kept lens was fitted over (1: a single frame)
        self._pairs_path = path.with_name(PAIRS_FILE)
        self._pairs: dict[str, list[list[float]]] = {}
        self._collected: str | None = None  # the night whose pairs are kept
        self._load()

    def _load(self) -> None:
        kept = read_orientation(self._path)
        if kept is not None:
            self._solution, self._solved_at = kept
            try:
                nights = json.loads(self._path.read_text(encoding="utf-8")).get("nights")
            except (OSError, ValueError, AttributeError):
                nights = None
            self._nights = nights if isinstance(nights, int) else 1
        try:
            raw = json.loads(self._pairs_path.read_text(encoding="utf-8"))
            sol = self._solution
            if sol is not None and (raw.get("width"), raw.get("height")) == (sol.width, sol.height):
                self._pairs = {str(k): v for k, v in raw.get("nights", {}).items()}
        except (OSError, ValueError, AttributeError):
            self._pairs = {}

    @property
    def solution(self) -> Solution | None:
        with self._lock:
            return self._solution

    @property
    def latest(self) -> Orientation | None:
        """For status (SPEC §6.3)."""
        with self._lock:
            sol, at = self._solution, self._solved_at
        if sol is None or at is None:
            return None
        return Orientation(
            north_deg=round(sol.rot % 360.0, 1),
            mirrored=sol.flip < 0,
            solved_at=at,
            stars=sol.stars,
            rms_deg=sol.rms_deg,
            nights=self._nights,
            # The fitted lens for drawing the sky onto the image (SPEC §4.8); unknown
            # without the frame size (files from before it was kept).
            lens=Lens(
                cx=sol.cx,
                cy=sol.cy,
                a1=sol.a1,
                a3=sol.a3,
                tilt_east_deg=sol.tilt_east,
                tilt_north_deg=sol.tilt_north,
                width=sol.width,
                height=sol.height,
            )
            if sol.width and sol.height
            else None,
        )

    def busy(self) -> bool:
        t = self._thread
        return t is not None and t.is_alive()

    def consider(
        self,
        frame: FrameInfo,
        image_path: Path,
        sky: SkyMetrics | None,
        gray: npt.NDArray[np.uint8] | None = None,
    ) -> bool:
        """Called for every stored frame; starts a solve when it is time. True if started.
        ``gray``: the frame as captured, solved instead of the stored picture (which may be
        denoised or moon-fused, SPEC §4.13, §4.14)."""
        cfg = self._cfg
        if frame.night_id != self._night:
            self._night, self._clear, self._tries, self._last_try = frame.night_id, [], 0, None
        clear = (
            frame.sun_elevation <= cfg.max_sun_deg
            and sky is not None
            and sky.cloud_cover is not None
            and sky.cloud_cover <= cfg.max_cloud
            and (sky.stars or 0) >= cfg.min_stars
        )
        if not clear:
            return False
        at = frame.captured_at
        self._clear.append((at, image_path))
        self._clear = [c for c in self._clear if (at - c[0]).total_seconds() <= cfg.pair_max_s]
        with self._lock:
            solved_at, sol = self._solved_at, self._solution
        due = solved_at is None or at - solved_at >= cfg.resolve_after
        # Once a night the stars for the lens refit, from the kept orientation.
        collect = not due and sol is not None and self._collected != frame.night_id
        if not due and not collect:
            return False
        if self._tries >= cfg.max_tries or self.busy():
            return False
        if self._last_try is not None and (at - self._last_try).total_seconds() < cfg.retry_s:
            return False
        earlier = [c for c in self._clear if (at - c[0]).total_seconds() >= cfg.pair_min_s]
        loc = self._location()
        if not earlier or loc is None or not self._time_trusted():
            return False
        self._tries += 1
        self._last_try = at
        # Stars at mid-exposure: they move up to 0.4° during a 90 s exposure.
        mid = at + timedelta(microseconds=frame.exposure_us // 2)
        if collect:
            self._thread = threading.Thread(
                target=self._collect, args=(image_path, mid, loc, frame.night_id, gray),
                name="lens-refit", daemon=True,
            )  # fmt: skip
        else:
            self._thread = threading.Thread(
                target=self._solve,
                args=(image_path, earlier[0][1], mid, loc, frame.night_id, gray),
                name="solve", daemon=True,
            )  # fmt: skip
        self._thread.start()
        return True

    def _solve(
        self,
        path: Path,
        static_path: Path,
        at: datetime,
        loc: tuple[float, float],
        night: str,
        captured: npt.NDArray[np.uint8] | None = None,
    ) -> None:
        try:
            gray = captured if captured is not None else cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
            static = cv2.imread(str(static_path), cv2.IMREAD_GRAYSCALE)
            if gray is None:
                return
            sol = solve(
                np.asarray(gray, dtype=np.uint8),
                at,
                loc[0],
                loc[1],
                np.asarray(static, dtype=np.uint8) if static is not None else None,
            )
        except Exception:  # a broken frame must not stop the agent
            log.exception("plate solve failed for %s", path.name)
            return
        if sol is None:
            log.info("plate solve: no clear solution for %s", path.name)
            return
        with self._lock:
            before = self._solution
        if before is None or self.moved(sol, before):
            self._reset_pairs()  # a new camera position: the refit starts again
        self._collected = night  # this night's try is spent on the solve
        self.store(sol, at)
        log.info("plate solve: north at %.1f°, %d stars, %.2f°", sol.rot, sol.stars, sol.rms_deg)

    def moved(self, new: Solution, kept: Solution) -> bool:
        """The camera was turned, tilted or shifted: another frame size, or a fit of one
        night this far from the kept orientation."""
        cfg = self._cfg
        if (new.width, new.height) != (kept.width, kept.height) or new.flip != kept.flip:
            return True
        turn, tilt, shift = deltas(new, kept)
        return (
            turn > cfg.moved_deg
            or tilt > cfg.moved_deg
            or shift > cfg.moved_px_frac * max(new.width, 1)
        )

    def _collect(
        self,
        path: Path,
        at: datetime,
        loc: tuple[float, float],
        night: str,
        captured: npt.NDArray[np.uint8] | None = None,
    ) -> None:
        """SPEC §4.8 lens refit: this night's stars from the kept orientation."""
        with self._lock:
            kept = self._solution
        if kept is None:
            return
        try:
            gray = captured if captured is not None else cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
            if gray is None:
                return
            found = match_stars(np.asarray(gray, dtype=np.uint8), at, loc[0], loc[1], kept)
        except Exception:  # a broken frame must not stop the agent
            log.exception("lens refit: matching failed for %s", path.name)
            return
        if found is None:
            log.info("lens refit: no clear match for %s", path.name)
            return
        tonight, pairs = found
        self._collected = night
        turn, tilt, shift = deltas(tonight, kept)
        # The scatter of one night's own fit against the kept one (allsky's review of #569):
        # if a normal night trips `moved`, the thresholds or the test need to change.
        log.info(
            "lens refit night %s: %d stars, %.3f° rms, turn %.3f°, tilt %.3f°, centre %.1f px",
            night, tonight.stars, tonight.rms_deg, turn, tilt, shift,
        )  # fmt: skip
        if self.moved(tonight, kept):
            # Moved: tonight's own fit is the orientation, the refit starts from it.
            log.info("lens refit: the camera moved, starting again from night %s", night)
            self._reset_pairs()
            self._keep_pairs(night, pairs, tonight)
            self.store(tonight, at, nights=1)
            return
        self._keep_pairs(night, pairs, kept)
        if len(self._pairs) < self._cfg.refit_min_nights:
            return
        pooled = fit_pooled(np.array([p for n in self._pairs.values() for p in n]), kept)
        if pooled is None:
            log.info("lens refit over %d nights not accepted", len(self._pairs))
            return
        self.store(pooled, at, nights=len(self._pairs))
        log.info("lens refit over %d nights: %d stars, %.3f°, a3 %.2f", len(self._pairs),
                 pooled.stars, pooled.rms_deg, pooled.a3)  # fmt: skip

    def _keep_pairs(self, night: str, pairs: npt.NDArray[np.float64], sol: Solution) -> None:
        cfg = self._cfg
        rows = [[round(float(v), 3) for v in row] for row in pairs[: cfg.refit_pairs_per_night]]
        self._pairs[night] = rows
        for old in sorted(self._pairs)[: -cfg.refit_keep_nights]:
            del self._pairs[old]
        body = {"width": sol.width, "height": sol.height, "nights": self._pairs}
        try:
            self._pairs_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._pairs_path.with_name(self._pairs_path.stem + ".tmp.json")
            tmp.write_text(json.dumps(body, separators=(",", ":")), encoding="utf-8")
            tmp.replace(self._pairs_path)
        except OSError:
            log.exception("lens refit: pairs not kept")

    def _reset_pairs(self) -> None:
        self._pairs = {}
        self._pairs_path.unlink(missing_ok=True)

    def store(self, sol: Solution, at: datetime, nights: int = 1) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(self._path.stem + ".tmp.json")
        body = {**asdict(sol), "solved_at": at.isoformat(), "nights": nights}
        tmp.write_text(json.dumps(body), encoding="utf-8")
        tmp.replace(self._path)
        with self._lock:
            self._solution, self._solved_at, self._nights = sol, at, nights

    def join(self, timeout: float | None = None) -> None:
        t = self._thread
        if t is not None:
            t.join(timeout)
