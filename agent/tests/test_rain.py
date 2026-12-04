"""Roadmap R1: rain on the dome from a rain board (SPEC §7.13)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from allskyhub_agent.alpaca.safety import SafetyMonitor
from allskyhub_agent.mqtt import discovery
from allskyhub_agent.rain import RainConfig, RainSensor
from allskyhub_agent.weather import EnvReading, heater_wants
from allskyhub_protocol import SkyMetrics

T0 = datetime(2026, 10, 10, 21, 0, tzinfo=UTC)


class FakePin:
    def __init__(self) -> None:
        self.value = False
        self.closed = False

    def wet(self) -> bool:
        return self.value

    def close(self) -> None:
        self.closed = True


def test_wet_after_three_readings_dry_after_ten_minutes() -> None:
    changes: list[tuple[bool, datetime]] = []
    pin = FakePin()
    rain = RainSensor(RainConfig("gpio", 22), open_pin=lambda: pin,
                      on_change=lambda wet, at: changes.append((wet, at)))  # fmt: skip
    assert rain.on
    status = rain.status
    assert status is not None
    assert not status.wet
    t = T0
    for _ in range(2):
        rain.observe(True, t)
        t += timedelta(seconds=10)
    assert not rain.wet  # two drops are not rain yet
    rain.observe(True, t)
    assert rain.wet
    assert changes == [(True, t)]
    # Dry readings, but one wet in between starts the ten minutes again.
    for _ in range(30):
        t += timedelta(seconds=10)
        rain.observe(False, t)
    rain.observe(True, t + timedelta(seconds=5))
    for _ in range(59):
        t += timedelta(seconds=10)
        rain.observe(False, t)
    assert rain.wet
    t += timedelta(seconds=20)
    rain.observe(False, t)
    assert not rain.wet
    assert changes[-1] == (False, t)
    # The pin through step(): opened on demand, closed on stop.
    pin.value = True
    rain.step()
    rain.stop()
    assert pin.closed


def test_off_or_without_a_pin_reports_nothing() -> None:
    assert RainSensor(RainConfig()).status is None
    assert RainSensor(RainConfig("gpio", None)).status is None


def test_a_missing_pin_is_an_error_not_a_crash() -> None:
    def broken() -> FakePin:
        raise ImportError("No module named 'gpiod'")  # not a Pi

    rain = RainSensor(RainConfig("gpio", 22), open_pin=broken)
    rain.step()
    status = rain.status
    assert status is not None
    assert status.error == "not_found"


def test_rain_makes_the_sky_unsafe_for_half_an_hour() -> None:
    safety = SafetyMonitor()
    for i in range(12):  # a clear night for long enough
        safety.observe(SkyMetrics(at=T0 + timedelta(minutes=i), night_id="20261010",
                                  cloud_cover=0.0))  # fmt: skip
    now = T0 + timedelta(minutes=11)
    assert safety.is_safe(now)
    safety.rain(True, now)
    assert not safety.is_safe(now)
    safety.rain(False, now)
    assert not safety.is_safe(now + timedelta(minutes=29))
    later = now + timedelta(minutes=31)
    safety.observe(SkyMetrics(at=later, night_id="20261010", cloud_cover=0.0))
    assert safety.is_safe(later)


def test_the_heater_dries_the_dome_in_rain() -> None:
    dry_air = EnvReading(temperature_c=15.0, humidity_pct=50.0, pressure_hpa=1000.0)
    assert heater_wants("auto", dry_air, 4.6, False, False, 3.0) == (False, "off")
    assert heater_wants("auto", dry_air, 4.6, False, False, 3.0, rain=True) == (True, "rain")
    assert heater_wants("off", dry_air, 4.6, False, False, 3.0, rain=True) == (False, "off")
    hot = EnvReading(temperature_c=50.0, humidity_pct=50.0, pressure_hpa=1000.0)
    assert heater_wants("auto", hot, 4.6, False, False, 3.0, rain=True) == (False, "too_warm")


def test_mqtt_announces_the_rain_sensor() -> None:
    topics = [t for t, _ in discovery("allskyhub", "abc", "n", "m", "v", rain=True)]
    assert "homeassistant/binary_sensor/abc/rain/config" in topics
    assert not any("rain" in t for t, _ in discovery("allskyhub", "abc", "n", "m", "v"))
