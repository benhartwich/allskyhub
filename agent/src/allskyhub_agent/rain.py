"""Rain on the dome from a rain board (SPEC §7.13, roadmap R1).

A cheap board (FC-37, YL-83 and the like) has a digital output that a comparator pulls
low while drops bridge the comb (`rain_active_low`, the default). The agent reads it every
10 s: wet after 3 wet readings in a row, dry again only after 10 minutes of dry readings
without a break, so a drying comb does not flicker. Wet makes the Alpaca safety monitor
unsafe (§7.5), lets the heater in `auto` dry the dome (§7.11) and goes to the hub with
`status.rain`, to MQTT (§7.7) and to the owner's rain notice.

The board's comparator pulls up to its own VCC: powered from 5 V it puts 5 V on the Pi's
3.3 V GPIO. It must be powered from 3.3 V (pin 1 or 17); the setting's help says so.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from allskyhub_agent.weather import header_chip
from allskyhub_protocol import RainStatus

log = logging.getLogger(__name__)

READ_S = 10.0
WET_READS = 3
DRY_FOR = timedelta(minutes=10)
RETRY_S = 60.0
SENSORS = ("off", "gpio")


class RainPin(Protocol):
    def wet(self) -> bool: ...

    def close(self) -> None: ...


class GpiodInput:
    """The board's digital output on a header pin; active means wet."""

    def __init__(self, pin: int, active_low: bool) -> None:
        import gpiod  # only on the camera
        from gpiod.line import Bias, Direction, Value

        self._pin = pin
        self._active = Value.ACTIVE
        self._req = gpiod.request_lines(
            header_chip(),
            consumer="allskyhub-rain",
            config={
                pin: gpiod.LineSettings(
                    direction=Direction.INPUT, active_low=active_low, bias=Bias.PULL_UP
                )
            },
        )

    def wet(self) -> bool:
        return self._req.get_value(self._pin) == self._active

    def close(self) -> None:
        self._req.release()


@dataclass(frozen=True)
class RainConfig:
    sensor: str = "off"  # SENSORS
    gpio: int | None = None
    active_low: bool = True


class RainSensor:
    """Reads the board on its own thread; `status` is what `status.rain` reports."""

    def __init__(
        self,
        cfg: RainConfig,
        open_pin: Callable[[], RainPin] | None = None,
        on_change: Callable[[bool, datetime], None] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cfg = cfg
        self._open_pin = open_pin or (lambda: GpiodInput(_pin(cfg.gpio), cfg.active_low))
        self._on_change = on_change
        self._now = now
        self._clock = clock
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._pin: RainPin | None = None
        self._next_try = -1e18
        self._wet_reads = 0
        self._dry_since: datetime | None = None
        self._status: RainStatus | None = RainStatus() if self.on else None

    @property
    def on(self) -> bool:
        return self._cfg.sensor == "gpio" and self._cfg.gpio is not None

    @property
    def status(self) -> RainStatus | None:
        with self._lock:
            return self._status

    @property
    def wet(self) -> bool:
        s = self.status
        return s is not None and s.wet

    def step(self) -> None:
        """One reading."""
        if not self.on:
            return
        now = self._now()
        if self._pin is None:
            if self._clock() < self._next_try:
                return
            try:
                self._pin = self._open_pin()
            except (OSError, ValueError, ImportError) as exc:  # no gpiod: not a Pi
                self._next_try = self._clock() + RETRY_S
                log.warning("rain sensor pin %s: %s", self._cfg.gpio, exc)
                with self._lock:
                    old = self._status or RainStatus()
                    self._status = old.model_copy(update={"error": "not_found"})
                return
        try:
            reading = self._pin.wet()
        except OSError as exc:
            log.warning("rain sensor pin %s: %s", self._cfg.gpio, exc)
            self._pin.close()
            self._pin = None
            return
        self.observe(reading, now)

    def observe(self, reading: bool, now: datetime) -> None:
        """One reading at `now`: wet after WET_READS, dry after DRY_FOR without a drop."""
        with self._lock:
            old = self._status or RainStatus()
            wet, since = old.wet, old.since
            if reading:
                self._wet_reads += 1
                self._dry_since = None
                if not wet and self._wet_reads >= WET_READS:
                    wet, since = True, now
            else:
                self._wet_reads = 0
                if self._dry_since is None:
                    self._dry_since = now
                if wet and now - self._dry_since >= DRY_FOR:
                    wet, since = False, now
            changed = wet != old.wet
            self._status = RainStatus(at=now, wet=wet, since=since or now)
        if changed:
            log.info("rain sensor: %s", "wet" if wet else "dry")
            if self._on_change is not None:
                self._on_change(wet, now)

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                self.step()
            except Exception:  # never stop the agent over this
                log.exception("rain sensor step failed")
            self._stop.wait(READ_S)

    def start(self) -> None:
        if self.on:
            threading.Thread(target=self.run, name="rain", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        if self._pin is not None:
            self._pin.close()
            self._pin = None


def _pin(pin: int | None) -> int:
    if pin is None:
        raise ValueError("no rain sensor pin set")
    return pin
