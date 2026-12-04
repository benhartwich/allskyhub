"""Settings the agent changes itself (setup, SPEC §7.1, §7.3), kept across restarts."""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_PATH = Path("/var/lib/allskyhub-agent/settings.json")
DEFAULT_HUB = "https://allskyhub.org"
CAMERA_CHOICES = ("auto", "zwo-asi678mc", "rpi-hq", "sim")
# Per detector (roadmap L8): off, or how readily it reports (detect/tuning.py).
DETECTORS = ("meteor", "aurora", "lightning", "nlc", "transient")
DETECT_CHOICES = ("off", "low", "normal", "high")
# Night products (roadmap L9): x264 CRF per quality.
TIMELAPSE_CRF = {"small": 28, "normal": 23, "high": 19}
DEFAULT_KEEP_DAYS = 14
DEFAULT_KEEP_PRODUCT_DAYS = 90  # SPEC §4.5: about 50 MB a night instead of 1–2 GB
# Choices (SPEC §4.1, §7).
DAY_CAPTURE_CHOICES = ("save", "live", "off")
# SPEC §4.12: the mean of the newest frames for the live image.
LIVE_STACK_CHOICES = ("auto", "off")
MOON_HDR_CHOICES = ("off", "on")  # SPEC §4.13
NIGHT_DENOISE_CHOICES = ("off", "low", "high")  # SPEC §4.14
# SPEC §4.11: white balance at night from the sky, or the fixed values.
NIGHT_WB_CHOICES = ("auto", "fixed")
# SPEC §4.10: the flat field.
FLAT_CHOICES = ("auto", "off")
FLIP_CHOICES = ("none", "horizontal", "vertical")
ROTATE_CHOICES = ("0", "90", "180", "270")
LANGUAGE_CHOICES = ("de", "en")
TEMPERATURE_CHOICES = ("c", "f")
# Weather sensor and dew heater (SPEC §7.11, roadmap L30).
ENV_SENSOR_CHOICES = ("off", "bme280")
ENV_ADDRESS_CHOICES = ("0x76", "0x77")
HEATER_CHOICES = ("off", "auto", "on")
HEATER_GPIO_RANGE = (2, 27)  # BCM numbers of the 40-pin header
DEW_MARGIN_RANGE = (0.5, 10.0)
# Lightning sensor (SPEC §7.12, roadmap L31).
LIGHTNING_SENSOR_CHOICES = ("off", "as3935")
RAIN_SENSOR_CHOICES = ("off", "gpio")  # SPEC §7.13
LIGHTNING_ADDRESS_CHOICES = ("0x01", "0x02", "0x03")
# SPEC §6.4 Light source check (roadmap L35).
LIGHT_SOURCE_CHOICES = ("label", "drop", "off")
_CHOICES = {
    "day_capture": DAY_CAPTURE_CHOICES,
    "live_stack": LIVE_STACK_CHOICES,
    "moon_hdr": MOON_HDR_CHOICES,
    "night_denoise": NIGHT_DENOISE_CHOICES,
    "night_wb": NIGHT_WB_CHOICES,
    "flat_correction": FLAT_CHOICES,
    "image_flip": FLIP_CHOICES,
    "image_rotate": ROTATE_CHOICES,
    "language": LANGUAGE_CHOICES,
    "temperature_unit": TEMPERATURE_CHOICES,
    "env_sensor": ENV_SENSOR_CHOICES,
    "env_sensor_address": ENV_ADDRESS_CHOICES,
    "heater": HEATER_CHOICES,
    "lightning_sensor": LIGHTNING_SENSOR_CHOICES,
    "rain_sensor": RAIN_SENSOR_CHOICES,
    "lightning_sensor_address": LIGHTNING_ADDRESS_CHOICES,
    "lightning_light_source": LIGHT_SOURCE_CHOICES,
}
_PRODUCT_SWITCHES = (
    "product_keogram",
    "product_startrails",
    "product_deepstack",
    "product_panorama",
    "product_starogram",
    "product_timelapse",
    "product_day_timelapse",
    "product_day_keogram",
    "product_mini_timelapse",
    "alpaca_enabled",
    "bad_frames",
    "moon_mode",
    "mqtt_tls",
    "https",
    "heater_active_low",
    "lightning_sensor_indoor",
    "rain_active_low",
)
# MQTT (SPEC §7.7, roadmap L23): free text, checked by `valid_mqtt`.
_MQTT_STRINGS = ("mqtt_host", "mqtt_user", "mqtt_prefix")
# Whole numbers the schema bounds (settings_schema.py); load() and with_values() keep them.
_INT_RANGES = {
    "keep_days": (1, 3650),
    "keep_product_days": (1, 3650),
    "timelapse_fps": (1, 60),
    "alpaca_port": (1024, 65535),
    "safe_cloud_max": (5, 95),
    "safe_hold_min": (0, 120),
    "bad_dark_pct": (0, 20),
    "bad_bright_pct": (50, 100),
    "mqtt_port": (1, 65535),
    "day_target_pct": (5, 80),
    "night_target_pct": (5, 80),
}


def valid_http_url(url: str) -> bool:
    """Empty (off) or an http(s) address with a host (SPEC §7.5 N.I.N.A., §7.8 ADS-B)."""
    u = url.strip()
    if not u:
        return True
    head, sep, rest = u.partition("://")
    return sep == "://" and head in ("http", "https") and bool(rest.split("/", 1)[0])


_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_HOSTNAME = re.compile(rf"^(?=.{{1,253}}$){_LABEL}(?:\.{_LABEL})*$")


def host_names(value: str) -> list[str]:
    """The names of `local_hostnames` (SPEC §7.4): separated by commas or spaces."""
    return [n.lower().rstrip(".") for n in re.split(r"[\s,]+", value.strip()) if n]


def valid_hostnames(value: str) -> bool:
    """Empty, or at most 10 host names (SPEC §7.4 Addresses)."""
    names = host_names(value)
    return len(value) <= 500 and len(names) <= 10 and all(_HOSTNAME.match(n) for n in names)


def valid_mqtt(key: str, value: str) -> bool:
    """SPEC §7.7: a host name or address without scheme, a topic prefix without MQTT
    wildcards; the user is free text."""
    v = value.strip()
    if key == "mqtt_host":
        return v == "" or ("://" not in v and " " not in v and "/" not in v and len(v) <= 253)
    if key == "mqtt_prefix":
        return (
            0 < len(v) <= 40
            and not any(c in v for c in "#+ \0")
            and not v.startswith("/")
            and not v.endswith("/")
        )
    return len(v) <= 100


_PIN_KEYS = ("heater_gpio", "lightning_sensor_irq_gpio", "rain_gpio")  # SPEC §7.11–§7.13


def _heater_numbers(d: Mapping[str, object]) -> dict[str, Any]:
    """Header pins and `heater_dew_margin_c` when valid (SPEC §7.11, §7.12)."""
    out: dict[str, Any] = {}
    lo, hi = HEATER_GPIO_RANGE
    for k in _PIN_KEYS:
        pin = d.get(k)
        if isinstance(pin, int) and not isinstance(pin, bool) and lo <= pin <= hi:
            out[k] = pin
    margin = d.get("heater_dew_margin_c")
    lo_m, hi_m = DEW_MARGIN_RANGE
    if isinstance(margin, int | float) and not isinstance(margin, bool) and lo_m <= margin <= hi_m:
        out["heater_dew_margin_c"] = float(margin)
    return out


def valid_timezone(name: str) -> bool:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


@dataclass(frozen=True)
class AgentSettings:
    hub_url: str = DEFAULT_HUB
    latitude: float | None = None
    longitude: float | None = None
    timezone: str = "UTC"
    # "auto": a ZWO camera if one is connected, else a Raspberry Pi camera (SPEC §3).
    camera: str = "auto"
    # Pause between frames (SPEC §4.1).
    day_delay_s: float = 30.0
    night_delay_s: float = 0.0
    # Settings from the local UI and the hub's form (SPEC §6.9, roadmap L7). None: the
    # hardware profile's or the camera's own value.
    night_max_exposure_s: float | None = None
    night_max_gain: int | None = None
    wb_r: int | None = None
    wb_b: int | None = None
    jpeg_quality: int = 90
    # Target brightness (SPEC §4.3), day capture (SPEC §4.1), flip and rotation.
    day_target_pct: int = 35
    night_target_pct: int = 20
    day_capture: str = "save"
    live_stack: str = "auto"  # SPEC §4.12
    night_wb: str = "auto"  # SPEC §4.11
    flat_correction: str = "auto"  # SPEC §4.10
    image_flip: str = "none"
    image_rotate: str = "0"
    # How the local UI shows texts and temperatures (SPEC §7).
    language: str = "de"
    temperature_unit: str = "c"
    # Moon mode (SPEC §4.3, roadmap L20) and bad frames (SPEC §4.9, roadmap L19).
    moon_mode: bool = True
    moon_hdr: str = "off"  # SPEC §4.13
    night_denoise: str = "off"  # SPEC §4.14
    bad_frames: bool = True
    bad_dark_pct: int = 2
    bad_bright_pct: int = 90
    detect_meteor: str = "normal"
    detect_aurora: str = "normal"
    detect_lightning: str = "normal"
    detect_nlc: str = "normal"
    detect_transient: str = "normal"  # SPEC §6.4 Transients (roadmap L27)
    lightning_light_source: str = "label"  # SPEC §6.4 Light source check
    # Night products and retention (roadmap L9, SPEC §4.5, §5.2).
    keep_days: int = DEFAULT_KEEP_DAYS
    keep_product_days: int = DEFAULT_KEEP_PRODUCT_DAYS
    product_keogram: bool = True
    product_startrails: bool = True
    product_timelapse: bool = True
    product_deepstack: bool = True  # SPEC §5.2 (roadmap R6)
    product_panorama: bool = False  # SPEC §5.2 (roadmap R7)
    product_starogram: bool = False  # SPEC §5.2 (roadmap R7)
    # Day products and the mini timelapse (roadmap L21, SPEC §5.2).
    product_day_timelapse: bool = True
    product_day_keogram: bool = False
    product_mini_timelapse: bool = False
    timelapse_fps: int = 25
    timelapse_quality: str = "normal"
    # ASCOM Alpaca for observatory software (SPEC §7.5, roadmap L16).
    alpaca_enabled: bool = False
    alpaca_port: int = 11111
    safe_cloud_max: int = 30  # %
    safe_hold_min: int = 10
    nina_url: str = ""  # N.I.N.A.'s Advanced API, e.g. http://192.168.1.30:1888; "" = off
    # An Alpaca telescope whose position the hub draws (SPEC §7.5, roadmap R5); "" = off.
    telescope_alpaca_url: str = ""
    # The owner's ADS-B receiver's aircraft.json (SPEC §7.8, roadmap H3); "" = off.
    adsb_url: str = ""
    # MQTT for home automation (SPEC §7.7, roadmap L23); "" = off.
    mqtt_host: str = ""
    mqtt_port: int = 1883
    mqtt_tls: bool = False
    mqtt_user: str = ""
    mqtt_password: str | None = None  # write_only (SPEC §6.9)
    mqtt_prefix: str = "allskyhub"
    # HTTPS for the local UI (SPEC §7.6, roadmap L24).
    https: bool = False
    # SPEC §7.4 Addresses: own host names the local UI also answers under.
    local_hostnames: str = ""
    # Weather sensor and dew heater (SPEC §7.11, roadmap L30). No pin: nothing is switched.
    env_sensor: str = "off"
    env_sensor_address: str = "0x76"
    heater: str = "off"
    heater_gpio: int | None = None
    heater_active_low: bool = False
    heater_dew_margin_c: float = 3.0
    # Lightning sensor (SPEC §7.12, roadmap L31). No interrupt pin: it cannot work.
    lightning_sensor: str = "off"
    lightning_sensor_address: str = "0x03"
    lightning_sensor_irq_gpio: int | None = None
    lightning_sensor_indoor: bool = False
    # Rain sensor (SPEC §7.13, roadmap R1): a rain board's digital output, low when wet.
    rain_sensor: str = "off"
    rain_gpio: int | None = None
    rain_active_low: bool = True

    @property
    def has_location(self) -> bool:
        return self.latitude is not None and self.longitude is not None

    def with_updates(
        self,
        hub_url: str | None = None,
        latitude: float | None = None,
        longitude: float | None = None,
        timezone: str | None = None,
        camera: str | None = None,
        day_delay_s: float | None = None,
        night_delay_s: float | None = None,
    ) -> AgentSettings:
        """A copy with every given value replaced; None keeps the current one."""
        s = self
        if hub_url:
            s = replace(s, hub_url=hub_url)
        if latitude is not None and longitude is not None:
            s = replace(s, latitude=latitude, longitude=longitude)
        if timezone and valid_timezone(timezone):
            s = replace(s, timezone=timezone)
        if camera in CAMERA_CHOICES:
            s = replace(s, camera=camera)
        if day_delay_s is not None and 0 <= day_delay_s <= 3600:
            s = replace(s, day_delay_s=float(day_delay_s))
        if night_delay_s is not None and 0 <= night_delay_s <= 3600:
            s = replace(s, night_delay_s=float(night_delay_s))
        return s

    @classmethod
    def load(cls, path: Path) -> AgentSettings:
        try:
            data: object = json.loads(path.read_text())
        except (OSError, ValueError):
            return cls()
        if not isinstance(data, dict):
            return cls()
        d = cast("dict[str, object]", data)
        hub, lat, lon, tz, cam = (
            d.get("hub_url"),
            d.get("latitude"),
            d.get("longitude"),
            d.get("timezone"),
            d.get("camera"),
        )
        dd, nd = d.get("day_delay_s"), d.get("night_delay_s")
        later = {
            k: d[k]
            for k in ("night_max_exposure_s", "night_max_gain", "wb_r", "wb_b", "jpeg_quality")
            if isinstance(d.get(k), int | float) and not isinstance(d.get(k), bool)
        }
        detect = {
            f"detect_{k}": d[f"detect_{k}"]
            for k in DETECTORS
            if d.get(f"detect_{k}") in DETECT_CHOICES
        }
        later.update(detect)
        later.update(
            {
                k: d[k]
                for k in _INT_RANGES
                if isinstance(d.get(k), int) and not isinstance(d.get(k), bool)
            }
        )
        later.update({k: d[k] for k in _PRODUCT_SWITCHES if isinstance(d.get(k), bool)})
        if d.get("timelapse_quality") in TIMELAPSE_CRF:
            later["timelapse_quality"] = d["timelapse_quality"]
        later.update({k: d[k] for k, ok in _CHOICES.items() if d.get(k) in ok})
        if "night_wb" not in later and ("wb_r" in later or "wb_b" in later):
            later["night_wb"] = "fixed"  # SPEC §4.11: the owner's own white balance stays
        for k in ("nina_url", "adsb_url", "telescope_alpaca_url"):
            if isinstance(d.get(k), str):
                later[k] = d[k]
        names = d.get("local_hostnames")
        if isinstance(names, str) and valid_hostnames(names):
            later["local_hostnames"] = names
        later.update(_heater_numbers(d))
        for k in _MQTT_STRINGS:
            v = d.get(k)
            if isinstance(v, str) and valid_mqtt(k, v):
                later[k] = v
        if isinstance(d.get("mqtt_password"), str):
            later["mqtt_password"] = d["mqtt_password"]
        location_ok = (
            isinstance(lat, int | float)
            and isinstance(lon, int | float)
            and -90 <= lat <= 90
            and -180 <= lon <= 180
        )
        return (
            cls()
            .with_values(later)
            .with_updates(
                hub_url=hub if isinstance(hub, str) else None,
                latitude=float(lat) if location_ok and isinstance(lat, int | float) else None,
                longitude=float(lon) if location_ok and isinstance(lon, int | float) else None,
                timezone=tz if isinstance(tz, str) else None,
                camera=cam if isinstance(cam, str) else None,
                day_delay_s=float(dd) if isinstance(dd, int | float) else None,
                night_delay_s=float(nd) if isinstance(nd, int | float) else None,
            )
        )

    def with_values(self, values: Mapping[str, Any]) -> AgentSettings:
        """A copy with the keys in `values` set; `None` resets a nullable setting (SPEC
        §6.5). The caller has checked them against the settings schema (SPEC §6.9)."""
        s = self.with_updates(
            latitude=values.get("latitude"),
            longitude=values.get("longitude"),
            timezone=values.get("timezone"),
            camera=values.get("camera"),
            day_delay_s=values.get("day_delay_s"),
            night_delay_s=values.get("night_delay_s"),
        )
        extra: dict[str, Any] = {}
        for key in ("night_max_exposure_s", "night_max_gain", "wb_r", "wb_b"):
            if key in values:
                v = values[key]
                extra[key] = None if v is None else (float(v) if key.endswith("_s") else int(v))
        if values.get("jpeg_quality") is not None:
            extra["jpeg_quality"] = int(values["jpeg_quality"])
        for k in DETECTORS:
            if values.get(f"detect_{k}") in DETECT_CHOICES:
                extra[f"detect_{k}"] = values[f"detect_{k}"]
        for k, (lo, hi) in _INT_RANGES.items():
            v = values.get(k)
            if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi:
                extra[k] = v
        for k in _PRODUCT_SWITCHES:
            if isinstance(values.get(k), bool):
                extra[k] = values[k]
        if values.get("timelapse_quality") in TIMELAPSE_CRF:
            extra["timelapse_quality"] = values["timelapse_quality"]
        extra.update({k: values[k] for k, ok in _CHOICES.items() if values.get(k) in ok})
        for k in ("nina_url", "adsb_url", "telescope_alpaca_url"):
            if isinstance(values.get(k), str) and valid_http_url(values[k]):
                extra[k] = values[k].strip()
        for k in _MQTT_STRINGS:
            v = values.get(k)
            if isinstance(v, str) and valid_mqtt(k, v):
                extra[k] = v.strip()
        if "mqtt_password" in values:
            pw = values["mqtt_password"]
            if pw is None or (isinstance(pw, str) and pw):
                extra["mqtt_password"] = pw  # None deletes, "" keeps (SPEC §6.9)
        moved = (
            extra.get("mqtt_host", s.mqtt_host) != s.mqtt_host
            or extra.get("mqtt_port", s.mqtt_port) != s.mqtt_port
        )
        if moved and "mqtt_password" not in extra:
            # SPEC §7.7: the password never goes to another broker than it was set for.
            extra["mqtt_password"] = None
        v = values.get("local_hostnames")
        if isinstance(v, str) and valid_hostnames(v):
            extra["local_hostnames"] = " ".join(host_names(v))
        extra.update(_heater_numbers(values))
        for k in _PIN_KEYS:
            if k in values and values[k] is None:
                extra[k] = None  # SPEC §6.5: null takes the pin away
        return replace(s, **extra)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Only the agent may read it: it can hold the MQTT password (SPEC §7.7). A fresh,
        # random name (O_EXCL): root tools must never write through a link the agent's
        # user planted in its own folder.
        fd, name = tempfile.mkstemp(prefix=".settings-", dir=path.parent)
        tmp = Path(name)
        os.fchmod(fd, 0o600)
        try:
            # Root tools (the import, the updater) must leave the file to its owner, the
            # agent's user: with mode 0600 nobody else can read it.
            st = path.stat()
            if os.geteuid() == 0 and (st.st_uid, st.st_gid) != (0, 0):
                os.fchown(fd, st.st_uid, st.st_gid)
        except OSError:
            pass
        with os.fdopen(fd, "w") as f:
            json.dump(asdict(self), f)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
