"""Background worker for night and day products (SPEC §5.2): capture never waits for it."""

from __future__ import annotations

import contextlib
import logging
import os
import queue
import threading
from collections.abc import Callable
from datetime import UTC, datetime, tzinfo

from allskyhub_agent.products.build import (
    BACKGROUND_NICE,
    NightProducts,
    ProductConfig,
    build_night,
)
from allskyhub_agent.products.day import DayConfig, DuskDetector, build_day
from allskyhub_agent.store.images import ImageStore
from allskyhub_agent.store.linear import LinearStore
from allskyhub_protocol import FrameInfo, Mode
from allskyhub_stack.deepstack import Place

log = logging.getLogger(__name__)


class DawnDetector:
    """Says which night just ended when the mode switches from night to day."""

    def __init__(self) -> None:
        self._prev: FrameInfo | None = None

    def feed(self, info: FrameInfo) -> str | None:
        prev, self._prev = self._prev, info
        if prev is not None and prev.mode is Mode.NIGHT and info.mode is Mode.DAY:
            return prev.night_id
        return None


class ProductWorker:
    def __init__(
        self,
        store: ImageStore,
        cfg: ProductConfig | None = None,
        on_done: Callable[[NightProducts], None] | None = None,
        keep_days: int | None = 14,
        keep_product_days: int | None = None,
        min_free_pct: float | None = 10.0,
        free_check_s: float = 600.0,
        day: DayConfig | None = None,
        local_tz: tzinfo = UTC,
        on_day_done: Callable[[str], None] | None = None,
        place: Callable[[], Place | None] | None = None,
        retention: Callable[[], tuple[int, int | None]] | None = None,
        linear: LinearStore | None = None,
    ) -> None:
        self._store = store
        self._linear = linear  # SPEC §4.15
        self._keep_days = keep_days
        self._keep_product_days = keep_product_days
        # Read at every cleanup: an import raises the retention while the agent runs, and
        # the values from the start would delete what was just taken over (SPEC §4.5).
        self._retention = retention
        self._min_free_pct = min_free_pct
        self._free_check_s = free_check_s
        self._cfg = cfg or ProductConfig()
        self._on_done = on_done
        # ("night", id) at dawn, ("day", id) at dusk; None stops the worker.
        self._q: queue.Queue[tuple[str, str] | None] = queue.Queue()
        self._dawn = DawnDetector()
        self._dusk = DuskDetector()
        self._day = day
        self._tz = local_tz
        self._on_day_done = on_day_done
        self._place = place or (lambda: None)  # SPEC §5.2 deep stack: orientation and site
        self._building = False
        self._thread = threading.Thread(target=self._run, name="products", daemon=True)

    def retention(self) -> tuple[int, int]:
        """Days to keep frames and products at this cleanup (SPEC §4.5): the highest values
        seen since the start. While the agent runs the retention only grows; settings that
        cannot be read come back as the defaults and must not delete what the values
        before kept. A shorter retention applies after a restart."""
        keep = self._keep_days or 0
        products = max(keep, self._keep_product_days or 0)
        if self._retention is not None:
            now_keep, now_products = self._retention()
            keep = max(keep, now_keep)
            products = max(products, now_products or now_keep, keep)
        self._keep_days, self._keep_product_days = keep, products
        return keep, products

    def start(self) -> None:
        self._thread.start()

    @property
    def busy(self) -> bool:
        """Products are being built or wait to be (SPEC §8: no reboot meanwhile)."""
        return self._building or not self._q.empty()

    def on_frame(self, info: FrameInfo) -> None:
        """Called for every frame from the capture thread; never blocks."""
        night = self._dawn.feed(info)
        if night is not None:
            self.submit(night)
        day = self._dusk.feed(info)
        if day is not None and self._day is not None:
            self._q.put(("day", day))

    def submit(self, night: str) -> None:
        self._q.put(("night", night))

    def _run(self) -> None:
        _lower_priority()
        while True:
            try:
                item = self._q.get(timeout=self._free_check_s)
            except queue.Empty:
                self._check_free()  # every few minutes, so a full card never stops capture
                continue
            if item is None:
                return
            self._building = True
            try:
                self._handle(item)
            finally:
                self._building = False

    def _handle(self, item: tuple[str, str]) -> None:
        what, night = item
        if what == "day":
            self._build_day(night)
            return
        try:
            result = build_night(self._store, night, self._cfg, self._place(), self._linear)
            log.info("night %s: built %s from %d frames", night, result.built, result.frames)
            if self._on_done is not None:
                self._on_done(result)
        except Exception:  # a broken night must not stop later ones
            log.exception("building products of night %s failed", night)
        if self._keep_days is not None:
            # Retention by days (SPEC §4.5), once a day after the products are done.
            try:
                keep, keep_products = self.retention()
                removed = self._store.cleanup(datetime.now(UTC), keep, keep_products)
                if removed:
                    log.info("removed old nights %s", removed)
            except Exception:  # unreadable settings must not stop the worker
                log.exception("cleanup failed")
        if self._linear is not None:
            # SPEC §4.15: no linear frame stays longer than two days after its night.
            try:
                self._linear.cleanup(night)
            except OSError:
                log.exception("cleanup of linear frames failed")
        self._check_free()

    def _build_day(self, night: str) -> None:
        try:
            result = build_day(self._store, night, self._tz, self._day, self._cfg)
            log.info("day %s: built %s from %d frames", night, result.built, result.frames)
            if result.built and self._on_day_done is not None:
                self._on_day_done(night)  # SPEC §5.2: announced with the night's products
        except Exception:  # a broken day must not stop the nights
            log.exception("building day products of %s failed", night)

    def _check_free(self) -> None:
        if self._min_free_pct is None:
            return
        try:
            if self._linear is not None:
                # SPEC §4.15: linear frames go before any night.
                gone = self._linear.make_room(self._min_free_pct)
                if gone:
                    log.warning("disk almost full: removed %d linear frames", gone)
            removed = self._store.ensure_free(datetime.now(UTC), self._min_free_pct)
        except OSError:
            log.exception("free-space check failed")
            return
        if removed:
            log.warning("disk almost full: removed nights %s", removed)

    def stop(self, timeout: float = 5.0) -> None:
        self._q.put(None)
        self._thread.join(timeout)


def _lower_priority() -> None:
    """Keogram and startrails are built in this thread: below capture (Linux gives each
    thread its own nice value; ffmpeg gets its own in build.background)."""
    # Not Linux, or not allowed: build as before.
    with contextlib.suppress(OSError, AttributeError):
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), BACKGROUND_NICE)
