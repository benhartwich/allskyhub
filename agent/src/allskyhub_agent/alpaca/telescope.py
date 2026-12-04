"""Where an Alpaca telescope points (SPEC §7.5, roadmap R5).

With the setting `telescope_alpaca_url` the agent reads the mount's right ascension and
declination every 30 s over ASCOM Alpaca on the local network (Telescope interface:
`connected`, `atpark`, `rightascension`, `declination`). It only reads; it never moves the
mount. The hub draws the position on the live image.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast

import httpx

from allskyhub_agent.alpaca.nina import mount_from
from allskyhub_protocol import Observatory, ObservatoryMount

log = logging.getLogger(__name__)

POLL_S = 30.0
CLIENT_ID = 7311  # any number; Alpaca clients name themselves with it


def device_url(url: str) -> str:
    """`http://host:11111` means telescope 0; a full device URL stays."""
    base = url.strip().rstrip("/")
    return base if "/api/v1/telescope/" in base else base + "/api/v1/telescope/0"


def _value(http: httpx.Client, name: str, transaction: int) -> object:
    r = http.get(name, params={"ClientID": CLIENT_ID, "ClientTransactionID": transaction})
    if r.status_code != 200:
        raise ValueError(f"{name}: HTTP {r.status_code}")
    data: object = r.json()
    if not isinstance(data, dict):
        raise ValueError(f"{name}: no object")
    body = cast("dict[str, Any]", data)
    if body.get("ErrorNumber", 0) != 0:
        raise ValueError(f"{name}: Alpaca error {body.get('ErrorNumber')}")
    return body.get("Value")


class TelescopeReader:
    def __init__(
        self,
        url: str,
        client: Callable[[], httpx.Client] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        base = device_url(url)
        self._client = client or (lambda: httpx.Client(base_url=base, timeout=10.0))
        self._now = now
        self._lock = threading.Lock()
        self._at: datetime | None = None
        self._connected = False
        self._mount: ObservatoryMount | None = None
        self._transaction = 0
        self._stop = threading.Event()

    @property
    def mount(self) -> ObservatoryMount | None:
        with self._lock:
            return self._mount

    def observatory(self, safe: bool | None) -> Observatory | None:
        """`status.observatory` without N.I.N.A. (SPEC §6.3): only the mount."""
        with self._lock:
            if self._at is None:
                return None
            return Observatory(
                source="alpaca", at=self._at, connected=self._connected, safe=safe,
                mount=self._mount,
            )  # fmt: skip

    def poll(self) -> None:
        now = self._now()
        self._transaction += 1
        t = self._transaction
        try:
            with self._client() as http:
                connected = _value(http, "connected", t) is True
                parked = connected and _value(http, "atpark", t) is True
                mount = (
                    mount_from(
                        _value(http, "rightascension", t), _value(http, "declination", t), now
                    )
                    if connected and not parked
                    else None
                )
        except (httpx.HTTPError, ValueError) as exc:
            log.debug("Alpaca telescope not reachable: %s", exc)
            connected, mount = False, None
        with self._lock:
            self._at, self._connected, self._mount = now, connected, mount

    def run(self) -> None:
        while not self._stop.is_set():
            self.poll()
            self._stop.wait(POLL_S)

    def start(self) -> None:
        threading.Thread(target=self.run, name="telescope", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
