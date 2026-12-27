"""Message models for the device protocol v1 (SPEC §6).

Every message travels in an `Envelope` (SPEC §6.1). The envelope's `type` names the
body model; `Envelope.wrap()` builds one from a body, `parse_envelope()` reads one.
"""

from __future__ import annotations

import ipaddress
import math
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any, ClassVar, Literal, cast
from uuid import uuid4

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

PROTOCOL_VERSION: Literal[1] = 1


class _Body(BaseModel):
    # SPEC §6.1: receivers ignore fields they do not know, so either side can add one.
    model_config = ConfigDict(extra="ignore", frozen=True)
    TYPE: ClassVar[str]


class Mode(StrEnum):
    """Capture mode (SPEC §4.2)."""

    DAY = "day"
    NIGHT = "night"


class SettingType(StrEnum):
    """Kind of a setting in the settings schema (SPEC §6.9)."""

    NUMBER = "number"
    INT = "int"
    BOOL = "bool"
    CHOICE = "choice"
    STRING = "string"
    LOCATION = "location"  # latitude + longitude, key "location"


_Label = Annotated[str, Field(min_length=1, max_length=60)]
_Group = Annotated[str, Field(min_length=1, max_length=40)]
_Help = Annotated[str, Field(min_length=1, max_length=300)]


class LabelText(BaseModel):
    """A schema text in German and optionally English (SPEC §6.9)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    de: _Label
    en: _Label | None = None


class GroupText(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    de: _Group
    en: _Group | None = None


class HelpText(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    de: _Help
    en: _Help | None = None


def localized(text: str | LabelText | GroupText | HelpText, lang: str = "de") -> str:
    """A schema text in `lang`, falling back to German (SPEC §6.9)."""
    if isinstance(text, str):
        return text
    return (text.en if lang == "en" else None) or text.de


class SettingChoice(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    value: str = Field(min_length=1, max_length=40)
    label: _Label | LabelText


class SettingSpec(BaseModel):
    """One entry of `hello.settings_schema` (SPEC §6.9)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    key: str = Field(pattern=r"^[a-z][a-z0-9_]{0,39}$")
    type: SettingType
    label: _Label | LabelText
    group: _Group | GroupText
    help: _Help | HelpText | None = None
    unit: str | None = Field(default=None, max_length=10)
    min: float | None = None
    max: float | None = None
    step: float | None = Field(default=None, gt=0)
    choices: list[SettingChoice] | None = None
    max_length: int | None = Field(default=None, ge=1, le=2000)
    nullable: bool = False
    # A secret (SPEC §6.9): never reported, only `<key>_set`; an empty form field keeps it.
    write_only: bool = False

    @model_validator(mode="after")
    def _fits_type(self) -> SettingSpec:
        numeric = self.type in (SettingType.NUMBER, SettingType.INT)
        if not numeric and (self.min, self.max, self.step) != (None, None, None):
            raise ValueError("min, max and step only for number and int")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("min > max")
        if (self.type is SettingType.CHOICE) != bool(self.choices):
            raise ValueError("choices exactly for choice")
        if self.max_length is not None and self.type is not SettingType.STRING:
            raise ValueError("max_length only for string")
        if self.write_only and self.type is not SettingType.STRING:
            raise ValueError("write_only only for string")
        if (self.type is SettingType.LOCATION) != (self.key == "location"):
            raise ValueError("the location type has the key location")
        return self


def _invalid_value(spec: SettingSpec, v: object) -> bool:
    if v is None:
        return not spec.nullable
    match spec.type:
        case SettingType.BOOL:
            return not isinstance(v, bool)
        case SettingType.INT | SettingType.NUMBER:
            if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v):
                return True
            if spec.type is SettingType.INT and not float(v).is_integer():
                return True
            return (spec.min is not None and v < spec.min) or (
                spec.max is not None and v > spec.max
            )
        case SettingType.CHOICE:
            return v not in {c.value for c in spec.choices or []}
        case SettingType.STRING:
            return not isinstance(v, str) or len(v) > (spec.max_length or 200)
        case SettingType.LOCATION:
            return True  # set through latitude and longitude


def schema_problems(schema: list[SettingSpec]) -> list[str]:
    """Why a settings schema cannot be used (SPEC §6.9); empty if it is fine. The hub
    then keeps the device's previous schema."""
    keys = [s.key for s in schema]
    problems = [f"duplicate key {k}" for k in sorted({k for k in keys if keys.count(k) > 1})]
    problems += [f"{k} is part of location" for k in ("latitude", "longitude") if k in keys]
    return problems


def invalid_settings(schema: list[SettingSpec], values: Mapping[str, object]) -> list[str]:
    """The keys of a partial `set_settings` object the schema does not allow (SPEC §6.9),
    sorted; empty if all are fine."""
    specs = {s.key: s for s in schema}
    bad: set[str] = set()
    if "location" in specs:
        lat, lon = values.get("latitude"), values.get("longitude")
        if ("latitude" in values) != ("longitude" in values):
            bad.update(k for k in ("latitude", "longitude") if k in values)
        elif "latitude" in values:
            for k, v, lim in (("latitude", lat, 90), ("longitude", lon, 180)):
                ok = v is None and specs["location"].nullable
                number = not isinstance(v, bool) and isinstance(v, int | float) and math.isfinite(v)
                ok = ok or (number and -lim <= cast(float, v) <= lim)
                if not ok:
                    bad.add(k)
    for k, v in values.items():
        if k in ("latitude", "longitude") and "location" in specs:
            continue
        spec = specs.get(k)
        if spec is None or _invalid_value(spec, v):
            bad.add(k)
    return sorted(bad)


class Hello(_Body):
    """First message after connecting (SPEC §6.3)."""

    TYPE: ClassVar[str] = "hello"
    device_id: str = Field(pattern=r"^[a-z2-7]{26}$")  # SPEC §6.2
    profile: str
    agent_version: str
    capabilities: list[str] = Field(default_factory=list[str])
    # SPEC §6.9: the settings form for web, app and local UI; empty for old agents.
    settings_schema: list[SettingSpec] = Field(default_factory=list[SettingSpec])


class DeviceSettings(BaseModel):
    """The device's current settings, reported in `status` (SPEC §6.3). Further keys from
    the settings schema (SPEC §6.9) come as extra fields, JSON scalars only."""

    model_config = ConfigDict(extra="allow", frozen=True)
    __pydantic_extra__: dict[str, bool | int | float | str | None] = Field(  # pyright: ignore[reportIncompatibleVariableOverride]
        init=False
    )

    latitude: float | None = None
    longitude: float | None = None
    timezone: str
    camera: str
    day_delay_s: float = Field(ge=0)
    night_delay_s: float = Field(ge=0)


class SkyMetrics(BaseModel):
    """Sky condition measured on the newest frame, reported in `status` (SPEC §6.3)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    at: AwareDatetime  # captured_at of the measured frame
    night_id: str = Field(pattern=r"^\d{8}$")  # SPEC §4.5
    cloud_cover: float | None = Field(default=None, ge=0, le=1)
    sqm_mag: float | None = None  # mag/arcsec², approximate until calibrated
    stars: int | None = Field(default=None, ge=0)
    hfr: float | None = Field(default=None, ge=0)  # SPEC §6.3: star size in the zenith, px
    # SPEC §6.3: cloud cover per sky cell (8 azimuth sectors x 3 altitude bands, index =
    # 8·band + sector), each 0..1 or null; null unless the camera is oriented and it is night.
    cloud_map: list[Annotated[float, Field(ge=0, le=1)] | None] | None = Field(
        default=None, min_length=24, max_length=24
    )
    # SPEC §6.3 (roadmap L37): sky brightness per sky cell in mag/arcsec² (16 azimuth
    # sectors x the 3 bands of `cloud_map`, index = 16·band + sector), each or the whole
    # map null; anchored to `sqm_mag`. `brightness_map_flat` says how it was corrected.
    brightness_map: list[Annotated[float, Field(ge=14, le=23)] | None] | None = Field(
        default=None, min_length=48, max_length=48
    )
    brightness_map_flat: Literal["twilight", "geometry"] | None = None
    # SPEC §6.3 (roadmap L26): how much the sky dims the stars per cell of `cloud_map`, in
    # magnitudes against the camera's clearest nights (0..2.50), each or the whole map
    # null; `transparency` the median of the cells above 40°.
    transparency_map: list[Annotated[float, Field(ge=0, le=2.5)] | None] | None = Field(
        default=None, min_length=24, max_length=24
    )
    transparency: float | None = Field(default=None, ge=0, le=2.5)


class Lens(BaseModel):
    """The fitted lens of a plate solve (SPEC §4.8, §6.3), in pixels of a width x height
    frame: r = a1·t + a3·t³ with t = zenith angle / 90°, centred on (cx, cy), after the
    tilt of the camera axis toward east and north. No bounds on purpose: a bad value must
    not cost the whole status; users check plausibility (width/height 0 = unknown)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    cx: float
    cy: float
    a1: float
    a3: float
    tilt_east_deg: float
    tilt_north_deg: float
    width: int
    height: int


class Orientation(BaseModel):
    """The image's orientation from a plate solve, reported in `status` (SPEC §6.3, §4.8)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    north_deg: float = Field(ge=0, lt=360)  # image direction of north, 0 = up, clockwise
    mirrored: bool  # east counter-clockwise from north (the usual view of a sky camera)
    solved_at: AwareDatetime
    stars: int = Field(ge=0)
    rms_deg: float = Field(ge=0)
    lens: Lens | None = None  # optional, for drawing the sky onto the image
    # SPEC §4.8 lens refit: the nights the lens was fitted over (1: a single frame); null
    # on older agents.
    nights: int | None = Field(default=None, ge=1)


class Flat(BaseModel):
    """The flat field in use, reported in `status` (SPEC §6.3, §4.10)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    source: Literal["twilight", "night"] | None = None  # null: no flat in use
    at: AwareDatetime | None = None
    max_gain: float | None = Field(default=None, ge=0)
    reason: str | None = Field(default=None, max_length=300)  # German: why none is used


class ObservatorySequence(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    name: str | None = Field(default=None, max_length=200)
    progress: float = Field(ge=0, le=1)


class ObservatoryImage(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    at: AwareDatetime | None = None
    filter: str | None = Field(default=None, max_length=40)
    exposure_s: float | None = Field(default=None, ge=0)
    hfr: float | None = Field(default=None, ge=0)
    stars: int | None = Field(default=None, ge=0)


class ObservatoryMount(BaseModel):
    """Where the telescope points (SPEC §6.3, roadmap R5): right ascension and declination
    as the mount reports them (normally of date), `at` when the agent read them."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    ra_deg: float = Field(ge=0, lt=360)
    dec_deg: float = Field(ge=-90, le=90)
    at: AwareDatetime


class Observatory(BaseModel):
    """What the telescope next to the camera does, relayed from N.I.N.A. (SPEC §6.3, C15).
    Metadata only, never images."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    source: str = Field(default="nina", max_length=20)
    at: AwareDatetime
    connected: bool
    target: str | None = Field(default=None, max_length=200)
    sequence: ObservatorySequence | None = None
    last_image: ObservatoryImage | None = None
    safe: bool | None = None
    mount: ObservatoryMount | None = (
        None  # R5; null when unknown or parked, missing from old agents
    )


class AdsbStatus(BaseModel):
    """The owner's ADS-B receiver (SPEC §6.3, §7.8)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    at: AwareDatetime | None = None  # when it was last read
    aircraft: int = Field(default=0, ge=0)
    error: str | None = Field(default=None, max_length=40)  # unreachable, bad_data


class EnvStatus(BaseModel):
    """The weather sensor (SPEC §6.3, §7.11): the newest reading, null values until one."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    at: AwareDatetime | None = None  # when it was last read
    temperature_c: float | None = None
    humidity_pct: float | None = Field(default=None, ge=0, le=100)
    pressure_hpa: float | None = None
    dewpoint_c: float | None = None
    error: str | None = Field(default=None, max_length=40)  # not_found, bad_data


class HeaterStatus(BaseModel):
    """The dome heater (SPEC §6.3, §7.11)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    on: bool = False
    # off, on, dew, humidity, night, too_warm; a newer agent may add more.
    reason: str = Field(default="off", max_length=20)


class RainStatus(BaseModel):
    """The rain sensor (SPEC §6.3, §7.13): wet since when, or the sensor's error."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    at: AwareDatetime | None = None  # the last reading
    wet: bool = False
    since: AwareDatetime | None = None  # when it turned wet or dry
    error: str | None = Field(default=None, max_length=20)  # not_found


class LightningSensorStatus(BaseModel):
    """The lightning sensor (SPEC §6.3, §7.12)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    at: AwareDatetime | None = None  # when the sensor last answered
    strikes_30min: int = Field(default=0, ge=0)
    nearest_km: float | None = None  # of the strikes in the last 30 minutes, if estimated
    last_strike_at: AwareDatetime | None = None
    error: str | None = Field(default=None, max_length=40)  # not_found, no_pin, bad_data


class UpdateState(StrEnum):
    """The updater's last state (SPEC §8)."""

    UP_TO_DATE = "up_to_date"
    DOWNLOADING = "downloading"
    WAITING = "waiting"  # downloaded, waits for the day
    INSTALLING = "installing"
    INSTALLED = "installed"
    ROLLED_BACK = "rolled_back"
    FAILED = "failed"


class UpdateStatus(BaseModel):
    """Reported in `status` (SPEC §6.3, §8)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    state: UpdateState
    version: str | None = None  # the version the state is about
    at: AwareDatetime  # when the updater reached this state
    code: str | None = None  # why it failed or rolled back, e.g. "unhealthy", "checksum"


class CheckState(StrEnum):
    OK = "ok"
    WARN = "warn"
    FAIL = "fail"


class CheckItem(BaseModel):
    """One light of the camera check (SPEC §7 Camera check), also sent in `status`."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    id: str = Field(max_length=40)  # stable: power, clock, disk, frames, mask, orientation, …
    state: CheckState
    detail: str = Field(max_length=300)  # German, what to do about it


class Waiting(BaseModel):
    """Why the camera takes no frames yet (SPEC §6.3 `waiting`)."""

    model_config = ConfigDict(extra="ignore", frozen=True)
    reason: Literal["location", "camera"]
    since: AwareDatetime
    message: str | None = Field(default=None, max_length=200)


# SPEC §6.3 `system.packages`: the Debian packages a camera reports, network-facing ones of
# the image and the base system (libssl3 is libssl3t64's name before Trixie). The list
# may grow; the hub ignores names it does not know.
SYSTEM_PACKAGES = (
    "openssl", "libssl3t64", "libssl3", "openssh-server", "sudo", "systemd", "network-manager",
    "avahi-daemon", "polkitd", "dnsmasq-base", "nftables", "python3", "ffmpeg",
    "rpicam-apps-lite", "libusb-1.0-0",
)  # fmt: skip
SYSTEM_TEXT_MAX = 64
SYSTEM_PACKAGES_MAX = 40


class SystemInfo(BaseModel):
    """The camera's operating system and package versions (SPEC §6.3 `system`). Too long
    texts are cut and too many packages dropped rather than refused: a status must never
    fail over it (deployed cameras keep working)."""

    model_config = ConfigDict(extra="ignore", frozen=True)
    os: str | None = None
    kernel: str | None = None
    packages: dict[str, str] = Field(default_factory=dict[str, str])

    @field_validator("os", "kernel", mode="before")
    @classmethod
    def _cut(cls, value: Any) -> str | None:
        return value[:SYSTEM_TEXT_MAX] if isinstance(value, str) else None

    @field_validator("packages", mode="before")
    @classmethod
    def _cut_packages(cls, value: Any) -> dict[str, str]:
        if not isinstance(value, dict):
            return {}
        pairs = [
            (k[:SYSTEM_TEXT_MAX], v[:SYSTEM_TEXT_MAX])
            for k, v in cast(dict[Any, Any], value).items()
            if isinstance(k, str) and isinstance(v, str)
        ]
        return dict(pairs[:SYSTEM_PACKAGES_MAX])


class MemoryInfo(BaseModel):
    """Memory and swap in bytes (SPEC §6.3 `memory`): a camera that swaps captures and
    saves slowly (allsky-modules#445)."""

    model_config = ConfigDict(extra="ignore", frozen=True)
    total: int = Field(ge=0)
    available: int = Field(ge=0)
    swap_total: int = Field(default=0, ge=0)
    swap_used: int = Field(default=0, ge=0)


# The home networks of RFC 1918: no other address of a camera goes to the hub.
_HOME_NETWORKS = tuple(
    ipaddress.IPv4Network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)


def is_home_address(value: str) -> bool:
    """Whether this is an IPv4 address of a home network (SPEC §6.3 `local_ui`)."""
    try:
        address = ipaddress.IPv4Address(value)
    except ValueError:
        return False
    return any(address in n for n in _HOME_NETWORKS)


class LocalUi(BaseModel):
    """Where the camera's local UI answers on the home network (SPEC §6.3 `local_ui`)."""

    model_config = ConfigDict(extra="ignore", frozen=True)
    address: str = Field(max_length=15)
    port: int = Field(ge=1, le=65535)
    https: bool = False

    @field_validator("address")
    @classmethod
    def _home(cls, value: str) -> str:
        if not is_home_address(value):
            raise ValueError("not an address of a home network")
        return value


class Status(_Body):
    """Periodic device status (SPEC §6.3)."""

    TYPE: ClassVar[str] = "status"
    mode: Mode
    exposure_us: int = Field(ge=0)
    gain: float = Field(ge=0)
    mean: float = Field(ge=0, le=1)
    sensor_temp_c: float | None = None
    cpu_temp_c: float | None = None
    disk_free_pct: float | None = Field(default=None, ge=0, le=100)
    uptime_s: int = Field(ge=0)
    # SPEC §4.4: whether the system clock is NTP-synchronized (no RTC on a Pi).
    time_trusted: bool
    settings: DeviceSettings | None = None
    sky: SkyMetrics | None = None
    orientation: Orientation | None = None
    # SPEC §4.10: the flat field in use; missing from older agents.
    flat: Flat | None = None
    update: UpdateStatus | None = None
    # SPEC §6.3: N.I.N.A.'s state (roadmap C15), null unless configured.
    observatory: Observatory | None = None
    # SPEC §7.5: why the Alpaca server does not run although it is switched on.
    alpaca_error: str | None = Field(default=None, max_length=40)
    # SPEC §4.1: the owner paused capture (cleaning the dome); no warnings meanwhile.
    capture_paused: bool = False
    # SPEC §8: system updates wait for a reboot, done by day.
    reboot_required: bool = False
    # SPEC §7.8: the owner's ADS-B receiver, null unless `adsb_url` is set.
    adsb: AdsbStatus | None = None
    # SPEC §7.11: weather sensor and dew heater, null unless switched on.
    env: EnvStatus | None = None
    heater: HeaterStatus | None = None
    # SPEC §7.12: the lightning sensor, null unless switched on.
    lightning_sensor: LightningSensorStatus | None = None
    # SPEC §7.13: the rain sensor, null unless switched on.
    rain: RainStatus | None = None
    # SPEC §6.3: the camera check (§7) without the hub's own light; null on older agents.
    checks: list[CheckItem] | None = Field(default=None, max_length=30)
    # SPEC §6.3: why no frames come yet (no place from setup, or the camera fails).
    waiting: Waiting | None = None
    # SPEC §6.3: OS, kernel and the versions of SYSTEM_PACKAGES; null on older agents.
    system: SystemInfo | None = None
    # SPEC §6.3: memory and swap from /proc/meminfo; null on older agents. An odd value
    # is dropped, never a refused status (deployed cameras keep working).
    memory: MemoryInfo | None = None

    @field_validator("memory", mode="before")
    @classmethod
    def _memory(cls, value: Any) -> Any:
        try:
            return MemoryInfo.model_validate(value) if value is not None else None
        except ValidationError:
            return None

    # SPEC §6.3: for the camera's owner only; null on older agents. An odd value is dropped.
    local_ui: LocalUi | None = None

    @field_validator("local_ui", mode="before")
    @classmethod
    def _local_ui(cls, value: Any) -> Any:
        try:
            return LocalUi.model_validate(value) if value is not None else None
        except ValidationError:
            return None


class HdrInfo(BaseModel):
    """What a frame was fused from (SPEC §4.4, §4.13 moon HDR)."""

    model_config = ConfigDict(extra="ignore", frozen=True)
    short_exposures_us: list[int]
    short_gain: float = Field(ge=0)
    region_px: int = Field(ge=0)


class WhiteBalance(BaseModel):
    """The gains on red and blue that made a frame's stored picture; green is 1 (SPEC §4.4,
    §4.15)."""

    model_config = ConfigDict(extra="ignore", frozen=True)
    red: float = Field(gt=0)
    blue: float = Field(gt=0)


class FrameInfo(_Body):
    """Metadata of one captured frame (SPEC §4.4)."""

    TYPE: ClassVar[str] = "frame"
    captured_at: AwareDatetime
    night_id: str = Field(pattern=r"^\d{8}$")
    name: str
    mode: Mode
    exposure_us: int = Field(ge=0)
    gain: float = Field(ge=0)
    mean: float = Field(ge=0, le=1)
    sun_elevation: float = Field(ge=-90, le=90)
    sensor_temp_c: float | None = None
    profile: str
    # SPEC §4.9: a bad frame (too dark or too bright), left out of products and grids.
    bad: Literal["dark", "bright"] | None = None
    # SPEC §4.13: fused with short exposures around the moon; None for every other frame.
    hdr: HdrInfo | None = None
    # SPEC §4.15: the frame has a linear file for the deep stack; None for every other.
    linear: bool | None = None
    # SPEC §4.15: with a linear file, the white balance whoever stacks it puts on.
    wb: WhiteBalance | None = None


class EventKind(StrEnum):
    """Detection kinds (SPEC §6.4)."""

    METEOR = "meteor"
    LIGHTNING = "lightning"
    AURORA = "aurora"
    NLC = "nlc"
    TRANSIENT = "transient"  # SPEC §6.4 Transients (roadmap L27)
    SATELLITE = "satellite"
    CLOUDS = "clouds"
    SKY_QUALITY = "sky_quality"


EVENT_ID_PATTERN = r"^[a-z]+-\d{8}T\d{6}Z(-\d+)?$"


# A value of an event's `data` (SPEC §6.4).
EventValue = float | int | str | bool | None | list[list[float]]


class Event(_Body):
    """A detection (SPEC §6.4)."""

    TYPE: ClassVar[str] = "event"
    # Stable per device: kind and UTC start, "-2" etc. for a second one in the same second.
    id: str = Field(pattern=EVENT_ID_PATTERN)
    night_id: str = Field(pattern=r"^\d{8}$")
    kind: EventKind
    start: AwareDatetime
    end: AwareDatetime
    confidence: float = Field(ge=0, le=1)
    has_image: bool = False
    # SPEC §6.4: taken over from another program's records (roadmap L18), never a push.
    imported: bool = False
    # JSON scalars; the one list is a meteor's `track` (SPEC §6.4, fireball package B).
    data: dict[str, EventValue] = Field(default_factory=dict[str, EventValue])

    @model_validator(mode="after")
    def _end_after_start(self) -> Event:
        if self.end < self.start:
            raise ValueError("end is before start")
        if not self.id.startswith(self.kind.value.replace("_", "") + "-"):
            raise ValueError("id must start with the kind")
        for key, value in self.data.items():
            if isinstance(value, list) and key != "track":
                raise ValueError(f"data.{key}: only `track` may be a list")
        _check_track(self.data.get("track"), self.data.get("track_rms_deg"))
        return self


TRACK_POINTS = (2, 32)  # SPEC §6.4 `track`: points along a meteor's streak
TRACK_RMS_MAX = 5.0


def _check_track(track: object, rms: object) -> None:
    """SPEC §6.4: `track` 2-32 [azimuth, altitude] points, `track_rms_deg` 0-5 degrees."""
    if track is not None:
        points = cast("list[list[float]]", track)
        if not TRACK_POINTS[0] <= len(points) <= TRACK_POINTS[1]:
            raise ValueError("data.track: 2 to 32 points")
        for point in points:
            if len(point) != 2 or not all(math.isfinite(v) for v in point):
                raise ValueError("data.track: points are [azimuth_deg, altitude_deg]")
            if not (0.0 <= point[0] <= 360.0 and -90.0 <= point[1] <= 90.0):
                raise ValueError("data.track: azimuth 0-360, altitude -90-90")
    if rms is None:
        return
    if not isinstance(rms, int | float) or isinstance(rms, bool):
        raise ValueError("data.track_rms_deg: 0 to 5")
    if not (math.isfinite(rms) and 0.0 <= rms <= TRACK_RMS_MAX):
        raise ValueError("data.track_rms_deg: 0 to 5")


def event_id(kind: EventKind, start: datetime, seq: int = 1) -> str:
    """SPEC §6.4: e.g. "meteor-20261008T214512Z", "-2" for a second one in that second."""
    stamp = start.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    base = f"{kind.value.replace('_', '')}-{stamp}"
    return base if seq <= 1 else f"{base}-{seq}"


class ProductKind(StrEnum):
    """Night and day products (SPEC §5.2)."""

    KEOGRAM = "keogram"
    STARTRAILS = "startrails"
    TIMELAPSE = "timelapse"
    DAY_TIMELAPSE = "day_timelapse"
    DAY_KEOGRAM = "day_keogram"
    DEEPSTACK = "deepstack"  # SPEC §5.2 (roadmap R6)
    PANORAMA = "panorama"  # SPEC §5.2 (roadmap R7)
    STAROGRAM = "starogram"  # SPEC §5.2 (roadmap R7)
    # SPEC §5.2 "From linear frames": the stack before stretching, never shown as a picture.
    DEEPSTACK_LINEAR = "deepstack_linear"


PRODUCT_NAMES: dict[ProductKind, tuple[str, str]] = {
    ProductKind.KEOGRAM: ("keogram.jpg", "image/jpeg"),
    ProductKind.STARTRAILS: ("startrails.jpg", "image/jpeg"),
    ProductKind.TIMELAPSE: ("timelapse.mp4", "video/mp4"),
    ProductKind.DAY_TIMELAPSE: ("day-timelapse.mp4", "video/mp4"),
    ProductKind.DAY_KEOGRAM: ("day-keogram.jpg", "image/jpeg"),
    ProductKind.DEEPSTACK: ("deepstack.jpg", "image/jpeg"),
    ProductKind.PANORAMA: ("panorama.mp4", "video/mp4"),
    ProductKind.STAROGRAM: ("starogram.mp4", "video/mp4"),
    ProductKind.DEEPSTACK_LINEAR: ("deepstack-linear.tif", "image/tiff"),
}


class ProductFile(BaseModel):
    """One night product in a `products` message (SPEC §6.3)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    kind: ProductKind
    name: str
    content_type: Literal["image/jpeg", "video/mp4", "image/tiff"]
    size: int = Field(ge=0)
    thumbnail: bool
    duration_s: float | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _name_matches_kind(self) -> ProductFile:
        if (self.name, self.content_type) != PRODUCT_NAMES[self.kind]:
            raise ValueError(f"{self.kind.value} must be {PRODUCT_NAMES[self.kind]}")
        return self


# Upper bound of a `products` list, with room for kinds a newer agent adds.
MAX_PRODUCTS = 20


class Products(_Body):
    """The night products of one night (SPEC §6.3)."""

    TYPE: ClassVar[str] = "products"
    night_id: str = Field(pattern=r"^\d{8}$")
    products: list[ProductFile] = Field(max_length=MAX_PRODUCTS)

    @field_validator("products", mode="before")
    @classmethod
    def _skip_unknown_kinds(cls, value: object) -> object:
        """SPEC §6.1: entries of a kind this side does not know yet are skipped, so a
        newer agent's products never make an older hub refuse the whole message."""
        if not isinstance(value, list):
            return value
        items = cast(list[object], value)
        if not items:
            raise ValueError("at least one product")
        known = {k.value for k in ProductKind}
        kept: list[object] = []
        for item in items:
            entry: object = item
            if isinstance(entry, dict) and cast(dict[str, object], entry).get("kind") not in known:
                continue
            kept.append(item)
        return kept


class CommandName(StrEnum):
    """Commands from the hub (SPEC §6.5)."""

    SET_SETTINGS = "set_settings"
    FOCUS_MODE = "focus_mode"
    RESTART = "restart"
    UPDATE = "update"
    UPLOAD_FRAME = "upload_frame"
    UPLOAD_PRODUCT = "upload_product"
    UPLOAD_EVENT = "upload_event"
    LOCAL_ACCESS = "local_access"
    LABEL_EVENT = "label_event"


class Command(_Body):
    """Hub → device command (SPEC §6.5)."""

    TYPE: ClassVar[str] = "command"
    name: CommandName
    args: dict[str, Any] = Field(default_factory=dict[str, Any])


class Ack(_Body):
    """Successful reply to a command (SPEC §6.5)."""

    TYPE: ClassVar[str] = "ack"
    ref: str


class ErrorReply(_Body):
    """Failed reply to a command (SPEC §6.5)."""

    TYPE: ClassVar[str] = "error"
    ref: str
    code: str
    message: str = ""


LabelName = Literal["confirmed", "false_positive"]
LabelReason = Literal["aircraft", "satellite", "artifact", "other"]


class EventLabel(_Body):
    """A label of a detection, set on the camera (SPEC §6.4 Labels); the same fields are
    the `args` of the `label_event` command (SPEC §6.5). `auto` labels come from a
    matcher (trail verdicts, aircraft, satellites, SPEC §6.4, §7.8, §7.9): never over the
    owner's label, which always replaces them; between two automatic ones the newer wins."""

    TYPE: ClassVar[str] = "event_label"
    night_id: str = Field(pattern=r"^\d{8}$")
    event_id: str = Field(pattern=EVENT_ID_PATTERN)
    label: LabelName | None = None  # null removes the label
    reason: LabelReason | None = None  # only with false_positive
    at: AwareDatetime
    auto: bool = False
    detail: str | None = Field(default=None, max_length=100)  # only with auto

    @model_validator(mode="after")
    def _reason_only_for_false_positive(self) -> EventLabel:
        if self.reason is not None and self.label != "false_positive":
            raise ValueError("reason only with false_positive")
        if self.detail is not None and not self.auto:
            raise ValueError("detail only with auto")
        return self

    def replaces(self, old: EventLabel | None) -> bool:
        """Whether this label wins over the stored one (SPEC §6.4 Labels)."""
        if old is None:
            return True
        if self.auto and not old.auto:
            return False  # never over the owner's
        if old.auto and not self.auto:
            return True  # the owner's always wins
        return self.at > old.at  # two of the same kind: the newer one


class AircraftPosition(BaseModel):
    """One aircraft seen by the owner's receiver (SPEC §6.3 `aircraft`)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    hex: str = Field(pattern=r"^[0-9a-f]{6}$")
    flight: str | None = Field(default=None, max_length=8)
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    alt_m: float | None = None
    track_deg: float | None = Field(default=None, ge=0, lt=360)
    speed_kn: float | None = Field(default=None, ge=0)
    seen_s: float = Field(ge=0, le=60)


class Aircraft(_Body):
    """The aircraft the owner's ADS-B receiver sees (SPEC §6.3, §7.8)."""

    TYPE: ClassVar[str] = "aircraft"
    at: AwareDatetime
    aircraft: list[AircraftPosition] = Field(default_factory=list[AircraftPosition], max_length=200)


class NightDeleted(_Body):
    """The owner deleted a whole night on the camera (SPEC §6.3, §7)."""

    TYPE: ClassVar[str] = "night_deleted"
    night_id: str = Field(pattern=r"^\d{8}$")


# Upper bound of one `sky_log` message: a sample with all its maps is under 1 kB, so a
# message stays well below what the hub reads; a night goes in several messages.
MAX_SKY_LOG_SAMPLES = 200


class SkyLog(_Body):
    """Sky measurements of a past night (SPEC §6.7): what `status.sky` would have brought
    had the camera been connected, for imported nights and nights it was offline."""

    TYPE: ClassVar[str] = "sky_log"
    night_id: str = Field(pattern=r"^\d{8}$")
    samples: list[SkyMetrics] = Field(min_length=1, max_length=MAX_SKY_LOG_SAMPLES)


class NightEstimate(_Body):
    """Clear hours of a past night estimated from its timelapse (SPEC §5.1, §6.7), for a
    night without sky measurements. `clear_hours` is None when the night cannot be judged.
    The hub keeps it apart from measured values and always shows it as an estimate."""

    TYPE: ClassVar[str] = "night_estimate"
    night_id: str = Field(pattern=r"^\d{8}$")
    clear_hours: float | None = Field(default=None, ge=0, le=24)
    # A short name of the procedure and its version, e.g. "stars-1".
    method: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,31}$")


Body = (
    Hello
    | Status
    | FrameInfo
    | Products
    | Event
    | Command
    | Ack
    | ErrorReply
    | EventLabel
    | NightDeleted
    | Aircraft
    | SkyLog
    | NightEstimate
)

_BODY_TYPES: dict[str, type[_Body]] = {
    m.TYPE: m
    for m in (
        Hello, Status, FrameInfo, Products, Event, Command, Ack, ErrorReply, EventLabel,
        NightDeleted, Aircraft, SkyLog, NightEstimate,
    )
}  # fmt: skip


class Envelope(BaseModel):
    """Wrapper of every protocol message (SPEC §6.1)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    v: Literal[1] = PROTOCOL_VERSION
    type: str
    id: str = Field(min_length=1, max_length=64)
    ts: AwareDatetime
    body: Body

    @model_validator(mode="before")
    @classmethod
    def _parse_body(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        raw = cast("dict[str, Any]", data)
        body = raw.get("body")
        if not isinstance(body, dict):
            return raw
        model = _BODY_TYPES.get(str(raw.get("type")))
        if model is None:
            raise ValueError(f"unknown message type {raw.get('type')!r}")
        return {**raw, "body": model.model_validate(body)}

    @model_validator(mode="after")
    def _type_matches_body(self) -> Envelope:
        if self.type != self.body.TYPE:
            raise ValueError(f"type {self.type!r} does not match body {self.body.TYPE!r}")
        return self

    @classmethod
    def wrap(cls, body: Body, ts: datetime, msg_id: str | None = None) -> Envelope:
        """Build an envelope for `body`; `ts` must be timezone-aware."""
        return cls(type=body.TYPE, id=msg_id or uuid4().hex, ts=ts, body=body)


def parse_envelope(raw: str | bytes) -> Envelope:
    """Parse a JSON message; raises `pydantic.ValidationError` on invalid input."""
    return Envelope.model_validate_json(raw)
