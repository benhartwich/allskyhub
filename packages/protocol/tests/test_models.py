"""Protocol model tests (SPEC §6)."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from allskyhub_protocol import (
    SYSTEM_PACKAGES,
    Command,
    CommandName,
    DeviceSettings,
    Envelope,
    Event,
    EventKind,
    FrameInfo,
    Hello,
    Lens,
    Mode,
    Orientation,
    SetSettingsArgs,
    Status,
    parse_envelope,
)
from allskyhub_protocol.models import SYSTEM_PACKAGES_MAX, SYSTEM_TEXT_MAX

TS = datetime(2026, 10, 6, 21, 30, tzinfo=UTC)


def test_roundtrip_frame() -> None:
    body = FrameInfo(
        captured_at=TS,
        night_id="20261006",
        name="image-20261006233000.jpg",
        mode=Mode.NIGHT,
        exposure_us=30_000_000,
        gain=120,
        mean=0.21,
        sun_elevation=-35.2,
        profile="zwo-asi678mc",
    )
    env = Envelope.wrap(body, ts=TS, msg_id="m1")
    back = parse_envelope(env.model_dump_json())
    assert back == env
    assert isinstance(back.body, FrameInfo)
    assert back.type == "frame"


def test_unknown_type_rejected() -> None:
    raw = '{"v":1,"type":"bogus","id":"x","ts":"2026-10-06T21:30:00Z","body":{}}'
    with pytest.raises(ValidationError):
        parse_envelope(raw)


def test_type_body_mismatch_rejected() -> None:
    hello = Hello(device_id="a" * 26, profile="rpi-hq", agent_version="0.1.0")
    with pytest.raises(ValidationError):
        Envelope(type="status", id="x", ts=TS, body=hello)


def test_wrong_version_rejected() -> None:
    raw = Envelope.wrap(Command(name=CommandName.RESTART), ts=TS).model_dump_json()
    with pytest.raises(ValidationError):
        parse_envelope(raw.replace('"v":1', '"v":2'))


def test_naive_timestamp_rejected() -> None:
    raw = '{"v":1,"type":"command","id":"x","ts":"2026-10-06T21:30:00","body":{"name":"restart"}}'
    with pytest.raises(ValidationError):
        parse_envelope(raw)


def test_event_end_before_start_rejected() -> None:
    with pytest.raises(ValidationError):
        Event(
            id="meteor-20261006T213000Z",
            night_id="20261006",
            kind=EventKind.METEOR,
            start=TS,
            end=TS - timedelta(seconds=1),
            confidence=0.9,
        )


def test_unknown_fields_are_ignored() -> None:
    """SPEC §6.1: a newer peer may add fields; an older one must still understand it."""
    from allskyhub_protocol import PublicUpdate, TokenResponse

    raw = (
        '{"v":1,"type":"command","id":"x","ts":"2026-10-06T21:30:00Z",'
        '"body":{"name":"restart","oops":1}}'
    )
    env = parse_envelope(raw)
    assert isinstance(env.body, Command)
    assert env.body.name == "restart"
    token = TokenResponse.model_validate(
        {"access_token": "t", "expires_in": 60, "hub_keys": [], "something_new": True}
    )
    assert token.expires_in == 60
    # What an owner typed is checked strictly (SPEC §6.8).
    with pytest.raises(ValidationError):
        PublicUpdate.model_validate({"enabled": True, "titel": "typo"})


def test_products_roundtrip_and_name_kind_check() -> None:
    from allskyhub_protocol import ProductFile, ProductKind, Products

    body = Products(
        night_id="20261006",
        products=[
            ProductFile(
                kind=ProductKind.KEOGRAM,
                name="keogram.jpg",
                content_type="image/jpeg",
                size=1234,
                thumbnail=True,
            ),
            ProductFile(
                kind=ProductKind.TIMELAPSE,
                name="timelapse.mp4",
                content_type="video/mp4",
                size=99_000_000,
                thumbnail=True,
                duration_s=21.4,
            ),
        ],
    )
    back = parse_envelope(Envelope.wrap(body, ts=TS).model_dump_json())
    assert back.body == body
    with pytest.raises(ValidationError):
        ProductFile(
            kind=ProductKind.KEOGRAM,
            name="timelapse.mp4",
            content_type="video/mp4",
            size=1,
            thumbnail=False,
        )
    with pytest.raises(ValidationError):
        Products(night_id="20261006", products=[])
    # SPEC §6.1: a kind this side does not know yet is skipped, not the whole message.
    newer = Products.model_validate(
        {
            "night_id": "20261006",
            "products": [
                {"kind": "moonlapse", "name": "moonlapse.mp4",
                 "content_type": "video/mp4", "size": 5, "thumbnail": True},
                {"kind": "keogram", "name": "keogram.jpg", "content_type": "image/jpeg",
                 "size": 5, "thumbnail": True},
            ],
        }
    )  # fmt: skip
    assert [p.kind for p in newer.products] == [ProductKind.KEOGRAM]
    only_new = Products.model_validate(
        {"night_id": "20261006", "products": [{"kind": "keolapse", "name": "x.jpg",
                                               "content_type": "image/jpeg", "size": 1,
                                               "thumbnail": False}]}
    )  # fmt: skip
    assert only_new.products == []


def test_upload_product_args() -> None:
    from allskyhub_protocol import FrameVariant, UploadProductArgs

    a = UploadProductArgs.model_validate({"night_id": "20261006", "name": "timelapse.mp4"})
    assert a.variant is FrameVariant.FULL
    with pytest.raises(ValidationError):
        UploadProductArgs.model_validate({"night_id": "20261006", "name": "../etc/passwd"})
    day = UploadProductArgs.model_validate({"night_id": "20261006", "name": "day-keogram.jpg"})
    assert day.name == "day-keogram.jpg"  # SPEC §5.2 day products


def test_event_ids_and_upload_event_args() -> None:
    from allskyhub_protocol import UploadEventArgs, event_id

    assert event_id(EventKind.METEOR, TS) == "meteor-20261006T213000Z"
    assert event_id(EventKind.SKY_QUALITY, TS, seq=2) == "skyquality-20261006T213000Z-2"
    ev = Event(
        id=event_id(EventKind.METEOR, TS),
        night_id="20261006",
        kind=EventKind.METEOR,
        start=TS,
        end=TS + timedelta(seconds=2),
        confidence=0.8,
        has_image=True,
        data={"length_px": 120, "peak": 0.9, "frames": 2, "direction_deg": 45.0, "shower": None},
    )
    assert parse_envelope(Envelope.wrap(ev, ts=TS).model_dump_json()).body == ev
    with pytest.raises(ValidationError):  # id of another kind
        Event(id="lightning-20261006T213000Z", night_id="20261006", kind=EventKind.METEOR,
              start=TS, end=TS, confidence=0.5)  # fmt: skip
    a = UploadEventArgs.model_validate({"night_id": "20261006", "event_id": ev.id})
    assert a.variant.value == "full"
    with pytest.raises(ValidationError):
        UploadEventArgs.model_validate({"night_id": "20261006", "event_id": "../../etc"})


def test_meteor_track_points() -> None:
    """SPEC §6.4 `track`: 2-32 [azimuth, altitude] points, `track_rms_deg` 0-5."""

    def meteor(data: dict[str, Any]) -> Event:
        return Event(id="meteor-20261006T213000Z", night_id="20261006", kind=EventKind.METEOR,
                     start=TS, end=TS, confidence=0.8, data=data)  # fmt: skip

    track = [[164.9, 38.02], [185.3, 45.1], [205.11, 52.0]]
    ev = meteor({"track": track, "track_rms_deg": 0.12, "peak": 0.95})
    assert parse_envelope(Envelope.wrap(ev, ts=TS).model_dump_json()).body == ev
    assert ev.data["track"] == track
    assert meteor({"track": None, "track_rms_deg": None}).data["track"] is None
    for bad in (
        {"track": [[10.0, 20.0]]},  # one point
        {"track": [[10.0, 20.0]] * 33},
        {"track": [[10.0, 20.0, 1.0], [11.0, 21.0]]},
        {"track": [[361.0, 20.0], [11.0, 21.0]]},
        {"track": [[10.0, 91.0], [11.0, 21.0]]},
        {"track": [[float("nan"), 20.0], [11.0, 21.0]]},
        {"track_rms_deg": 5.5},
        {"track_rms_deg": -0.1},
        {"track_rms_deg": "0.2"},
        {"frames": [[1.0, 2.0], [3.0, 4.0]]},  # only `track` is a list
    ):
        with pytest.raises(ValidationError):
            meteor(bad)


def test_set_settings_args() -> None:
    from allskyhub_protocol import SetSettingsArgs

    a = SetSettingsArgs.model_validate({"latitude": 50.0, "longitude": 10.4, "night_delay_s": 5})
    assert (a.latitude, a.night_delay_s, a.camera) == (50.0, 5, None)
    for bad in (
        {"latitude": 50.0},
        {"timezone": "Nowhere/Town"},
        {"camera": "nikon"},
        {"day_delay_s": -1},
        {"unknown": {"not": "a scalar"}},
    ):
        with pytest.raises(ValidationError):
            SetSettingsArgs.model_validate(bad)


SCHEMA_JSON = [
    {"key": "location", "type": "location", "label": "Standort", "group": "Standort"},
    {"key": "timezone", "type": "string", "label": "Zeitzone", "group": "Standort"},
    {
        "key": "night_delay_s",
        "type": "number",
        "label": "Pause nachts",
        "group": "Aufnahme",
        "unit": "s",
        "min": 0,
        "max": 3600,
    },
    {
        "key": "max_gain",
        "type": "int",
        "label": "Höchster Gain",
        "group": "Aufnahme",
        "min": 0,
        "max": 600,
        "step": 1,
    },
    {
        "key": "flip",
        "type": "choice",
        "label": "Spiegeln",
        "group": "Bild",
        "choices": [{"value": "none", "label": "Nein"}, {"value": "h", "label": "Horizontal"}],
    },
    {
        "key": "overlay",
        "type": "bool",
        "label": {"de": "Einblendung", "en": "Overlay"},
        "group": {"de": "Bild", "en": "Image"},
        "help": {"de": "Text im Bild"},
    },
    {
        "key": "title",
        "type": "string",
        "label": "Titel",
        "group": "Bild",
        "max_length": 5,
        "nullable": True,
    },
]


def test_settings_schema_in_hello_and_checks() -> None:
    """SPEC §6.9: one schema, the same checks for hub and device."""
    from allskyhub_protocol import Hello, SetSettingsArgs, SettingSpec, invalid_settings

    hello = Hello.model_validate(
        {
            "device_id": "a" * 26,
            "profile": "sim",
            "agent_version": "1",
            "settings_schema": SCHEMA_JSON,
        }
    )
    schema = hello.settings_schema
    assert [s.key for s in schema][:2] == ["location", "timezone"]
    good = {
        "latitude": 50.0,
        "longitude": 10.4,
        "max_gain": 300,
        "flip": "h",
        "overlay": True,
        "title": None,
    }
    assert invalid_settings(schema, good) == []
    assert SetSettingsArgs.model_validate(good).model_extra == {
        "max_gain": 300,
        "flip": "h",
        "overlay": True,
        "title": None,
    }
    bad = {
        "latitude": 50.0,
        "max_gain": 2.5,
        "flip": "v",
        "overlay": 1,
        "title": "zu lang",
        "night_delay_s": 4000,
        "nope": 1,
    }
    assert invalid_settings(schema, bad) == [
        "flip",
        "latitude",
        "max_gain",
        "night_delay_s",
        "nope",
        "overlay",
        "title",
    ]
    assert (
        Hello.model_validate(
            {"device_id": "a" * 26, "profile": "p", "agent_version": "1"}
        ).settings_schema
        == []
    )
    for broken in (
        {"key": "x", "type": "choice", "label": "X", "group": "G"},
        {"key": "x", "type": "bool", "label": "X", "group": "G", "min": 1},
        {"key": "x", "type": "location", "label": "X", "group": "G"},
        {"key": "X", "type": "bool", "label": "X", "group": "G"},
    ):
        with pytest.raises(ValidationError):
            SettingSpec.model_validate(broken)


def test_settings_schema_texts_problems_and_numbers() -> None:
    """SPEC §6.9: German or German + English texts, unusable schemas, NaN and infinity."""
    from allskyhub_protocol import Hello, SettingSpec, invalid_settings, localized, schema_problems

    hello = Hello.model_validate(
        {
            "device_id": "a" * 26,
            "profile": "sim",
            "agent_version": "1",
            "settings_schema": SCHEMA_JSON,
        }
    )
    overlay = next(s for s in hello.settings_schema if s.key == "overlay")
    assert localized(overlay.label, "en") == "Overlay"
    assert localized(overlay.label) == "Einblendung"
    assert overlay.help is not None
    assert localized(overlay.help, "en") == "Text im Bild"  # falls back to German
    assert schema_problems(hello.settings_schema) == []
    dup = [*hello.settings_schema, hello.settings_schema[1]]
    lat = SettingSpec.model_validate(
        {"key": "latitude", "type": "number", "label": "Breite", "group": "Standort"}
    )
    assert schema_problems([*dup, lat]) == [
        "duplicate key timezone",
        "latitude is part of location",
    ]
    for v in (float("nan"), float("inf")):
        assert invalid_settings(hello.settings_schema, {"night_delay_s": v}) == ["night_delay_s"]
        assert invalid_settings(hello.settings_schema, {"latitude": v, "longitude": 1.0}) == [
            "latitude"
        ]


def test_write_only_setting() -> None:
    """SPEC §6.9: a secret is a string field that is never reported."""
    from allskyhub_protocol import SettingSpec

    key = SettingSpec.model_validate(
        {
            "key": "mqtt_password",
            "type": "string",
            "label": "Passwort",
            "group": "MQTT",
            "write_only": True,
            "nullable": True,
        }
    )
    assert key.write_only
    with pytest.raises(ValidationError):
        SettingSpec.model_validate(
            {"key": "x", "type": "int", "label": "X", "group": "G", "write_only": True}
        )


def test_orientation_lens_is_optional() -> None:
    """SPEC §6.3: older agents send no lens; unknown fields in it are ignored."""
    base = {"north_deg": 12.5, "mirrored": True, "solved_at": "2026-10-15T20:00:00Z",
            "stars": 40, "rms_deg": 0.3}  # fmt: skip
    assert Orientation.model_validate(base).lens is None
    lens = {"cx": 960.0, "cy": 540.0, "a1": 600.0, "a3": -20.0, "tilt_east_deg": 0.4,
            "tilt_north_deg": -0.2, "width": 1920, "height": 1080, "k5": 1}  # fmt: skip
    parsed = Orientation.model_validate({**base, "lens": lens})
    assert parsed.lens == Lens(cx=960.0, cy=540.0, a1=600.0, a3=-20.0, tilt_east_deg=0.4,
                               tilt_north_deg=-0.2, width=1920, height=1080)  # fmt: skip


def test_status_flat_is_optional() -> None:
    """SPEC §6.3, §4.10: older agents send no flat; source null means none in use."""
    from allskyhub_protocol import Flat, Status

    base: dict[str, Any] = {"mode": "night", "exposure_us": 1, "gain": 1.0, "mean": 0.2,
                            "uptime_s": 1, "time_trusted": True}  # fmt: skip
    assert Status.model_validate(base).flat is None
    flat = {"source": "twilight", "at": "2026-11-14T16:20:00Z", "max_gain": 1.42,
            "reason": None, "zones": 23}  # fmt: skip
    parsed = Status.model_validate({**base, "flat": flat}).flat
    assert parsed == Flat(source="twilight", at=datetime(2026, 11, 14, 16, 20, tzinfo=UTC),
                          max_gain=1.42)  # fmt: skip
    none = Flat.model_validate({"source": None, "reason": "Flat ungleichmäßig"})
    assert (none.source, none.at, none.max_gain) == (None, None, None)
    with pytest.raises(ValidationError):
        Flat.model_validate({"source": "dome"})


def test_event_label_and_night_deleted() -> None:
    """SPEC §6.3, §6.4 Labels, §6.5 label_event."""
    from allskyhub_protocol import EventLabel, NightDeleted

    at = "2026-10-13T20:00:00Z"
    base = {"night_id": "20261012", "event_id": "meteor-20261012T214512Z", "at": at}
    fp = EventLabel.model_validate(base | {"label": "false_positive", "reason": "aircraft"})
    env = Envelope.wrap(fp, ts=fp.at)
    assert parse_envelope(env.model_dump_json()).body == fp
    assert EventLabel.model_validate(base).label is None  # null removes the label
    with pytest.raises(ValidationError):
        EventLabel.model_validate(base | {"label": "confirmed", "reason": "aircraft"})
    with pytest.raises(ValidationError):
        EventLabel.model_validate(base | {"label": "maybe"})
    gone = NightDeleted(night_id="20261001")
    assert parse_envelope(Envelope.wrap(gone, ts=fp.at).model_dump_json()).body == gone
    assert CommandName("label_event") is CommandName.LABEL_EVENT


def test_auto_labels_give_way_to_the_owner() -> None:
    from allskyhub_protocol import EventLabel

    t = datetime(2026, 10, 13, 21, 0, tzinfo=UTC)
    base = {"night_id": "20261013", "event_id": "meteor-20261013T210000Z"}
    owner = EventLabel.model_validate(base | {"label": "confirmed", "at": t})
    auto = EventLabel.model_validate(
        base | {"label": "false_positive", "reason": "aircraft", "auto": True,
                "detail": "DLH4AB 3c6444", "at": t + timedelta(hours=1)}
    )  # fmt: skip
    assert auto.replaces(None)
    assert not auto.replaces(owner)  # never over the owner's label, however new
    assert not auto.replaces(auto)
    named = auto.model_copy(update={"detail": "ISS", "at": t + timedelta(hours=2)})
    assert named.replaces(auto)  # a catalogue name over the trail verdict (SPEC §6.4)
    assert not auto.replaces(named)
    assert owner.replaces(auto)  # the owner always wins, however old
    later = owner.model_copy(update={"at": t + timedelta(minutes=1)})
    assert later.replaces(owner)
    assert not owner.replaces(later)
    with pytest.raises(ValidationError):
        EventLabel.model_validate(base | {"label": "confirmed", "detail": "x", "at": t})


def test_aircraft_message() -> None:
    from allskyhub_protocol import Envelope

    env = Envelope.model_validate({
        "v": 1, "type": "aircraft", "id": "a1", "ts": "2026-10-13T21:00:00Z",
        "body": {"at": "2026-10-13T21:00:00Z", "aircraft": [
            {"hex": "3c6444", "flight": "DLH4AB", "lat": 50.0, "lon": 11.5,
             "alt_m": 10668, "track_deg": 271.5, "speed_kn": 450, "seen_s": 0.4},
            {"hex": "4b1805", "lat": 48.3, "lon": 1.2, "seen_s": 12},
        ]},
    })  # fmt: skip
    assert env.body.TYPE == "aircraft"
    with pytest.raises(ValidationError):
        Envelope.model_validate({
            "v": 1, "type": "aircraft", "id": "a2", "ts": "2026-10-13T21:00:00Z",
            "body": {"at": "2026-10-13T21:00:00Z",
                     "aircraft": [{"hex": "3C6444", "lat": 0, "lon": 0, "seen_s": 0}]},
        })  # fmt: skip


def test_key_list() -> None:
    """SPEC §8 Key revocation."""
    from allskyhub_protocol.updates import KeyList

    ok = KeyList.model_validate({
        "serial": 1, "issued_at": "2026-10-13T18:00:00Z", "revoked": ["ab" * 32],
        "added": ["MCowBQYDK2VwAyEABmUx6fwER9WNLm4toRtyvjdO4Iilv1KEKA4WRW/G61U="],
    })  # fmt: skip
    assert ok.serial == 1
    for bad in ({"revoked": ["AB" * 32]}, {"added": ["MFkwEwYHKoZIzj0CAQYI"]}, {"serial": 0}):
        with pytest.raises(ValidationError):
            KeyList.model_validate({"serial": 1, "issued_at": "2026-10-13T18:00:00Z"} | bad)


def test_status_carries_the_camera_check() -> None:
    # SPEC §6.3: optional, so older agents and hubs keep working.
    from allskyhub_protocol import CheckItem, CheckState, Status

    base = {"mode": "day", "exposure_us": 1000, "gain": 0, "mean": 0.3, "uptime_s": 5,
            "time_trusted": True}  # fmt: skip
    assert Status.model_validate(base).checks is None
    st = Status.model_validate(base | {"checks": [
        {"id": "mask", "state": "warn", "detail": "Himmelsmaske noch nicht gelernt."},
        {"id": "future_check", "state": "ok", "detail": "x", "extra": 1},
    ]})  # fmt: skip
    assert st.checks is not None
    assert st.checks[0] == CheckItem(id="mask", state=CheckState.WARN,
                                     detail="Himmelsmaske noch nicht gelernt.")  # fmt: skip
    assert st.checks[1].id == "future_check"


def test_sky_brightness_map_has_48_cells_within_the_range() -> None:
    """SPEC §6.3 `brightness_map`: 48 cells, each 14.00..23.00 or null."""
    from allskyhub_protocol import SkyMetrics

    at = "2026-11-21T22:00:00+00:00"
    cells: list[float | None] = [21.3] * 47 + [None]
    m = SkyMetrics.model_validate(
        {
            "at": at,
            "night_id": "20261121",
            "brightness_map": cells,
            "brightness_map_flat": "twilight",
        }
    )
    assert m.brightness_map == cells
    assert SkyMetrics.model_validate({"at": at, "night_id": "20261121"}).brightness_map is None
    for bad in ([21.0] * 24, [13.0] * 48):
        with pytest.raises(ValidationError):
            SkyMetrics.model_validate({"at": at, "night_id": "20261121", "brightness_map": bad})


def test_settings_keep_bools_inside_an_envelope() -> None:
    """SPEC §6.3: a bool setting is a JSON bool on the wire. In the union `str | int | ...`
    pydantic serialised True inside an envelope as 1 (bool is an int), and the hub's
    settings page showed the switch as off (2026-11-24)."""
    settings = DeviceSettings.model_validate(
        {"timezone": "UTC", "camera": "x", "day_delay_s": 1, "night_delay_s": 0,
         "moon_mode": True, "keep_days": 14, "jpeg_quality": 90.5, "language": "de"}
    )  # fmt: skip
    status = Status(
        mode=Mode.NIGHT, exposure_us=1, gain=0.0, mean=0.1, settings=settings,
        cpu_temp_c=None, disk_free_pct=50.0, uptime_s=1, time_trusted=True,
    )  # fmt: skip
    raw = Envelope.wrap(status, ts=datetime(2026, 11, 24, tzinfo=UTC)).model_dump_json()
    sent = json.loads(raw)["body"]["settings"]
    assert sent["moon_mode"] is True
    assert sent["keep_days"] == 14
    assert sent["jpeg_quality"] == 90.5
    assert sent["language"] == "de"
    back = parse_envelope(raw).body
    assert isinstance(back, Status)
    assert back.settings is not None
    assert back.settings.model_extra == {
        "moon_mode": True, "keep_days": 14, "jpeg_quality": 90.5, "language": "de"
    }  # fmt: skip
    args = SetSettingsArgs.model_validate({"moon_mode": False})
    command = Command(name=CommandName.SET_SETTINGS, args=args.model_dump(mode="json"))
    assert (
        json.loads(Envelope.wrap(command, ts=TS).model_dump_json())["body"]["args"]["moon_mode"]
        is False
    )


def test_status_system_is_optional_and_never_refused() -> None:
    """SPEC §6.3 `system`: old agents send none; odd values are cut or dropped, never a
    refused status (deployed cameras keep working)."""
    base: dict[str, Any] = {
        "mode": "night", "exposure_us": 1, "gain": 0.0, "mean": 0.1, "uptime_s": 1,
        "time_trusted": True,
    }  # fmt: skip
    assert Status.model_validate(base).system is None
    status = Status.model_validate(
        {**base, "system": {"os": "Debian GNU/Linux 13 (trixie)", "kernel": "6.12.47",
                            "packages": {"openssl": "3.5.1-1+deb13u1"}, "new": 1}}
    )  # fmt: skip
    assert status.system is not None
    assert status.system.packages == {"openssl": "3.5.1-1+deb13u1"}
    odd = Status.model_validate(
        {**base, "system": {"os": "x" * 500, "kernel": 5,
                            "packages": {"a": "1", "b": 2, **{f"p{i}": "1" for i in range(60)}}}}
    )  # fmt: skip
    assert odd.system is not None
    assert odd.system.os == "x" * SYSTEM_TEXT_MAX
    assert odd.system.kernel is None
    assert "b" not in odd.system.packages
    assert len(odd.system.packages) == SYSTEM_PACKAGES_MAX
    assert "openssl" in SYSTEM_PACKAGES


def test_status_memory_is_optional_and_never_refused() -> None:
    """SPEC §6.3 `memory`: old agents send none; an odd value is dropped."""
    base: dict[str, Any] = {
        "mode": "night", "exposure_us": 1, "gain": 0.0, "mean": 0.1, "uptime_s": 1,
        "time_trusted": True,
    }  # fmt: skip
    assert Status.model_validate(base).memory is None
    status = Status.model_validate(
        {**base, "memory": {"total": 2_000_000_000, "available": 300_000_000,
                            "swap_total": 512_000_000, "swap_used": 100_000_000}}
    )  # fmt: skip
    assert status.memory is not None
    assert status.memory.swap_used == 100_000_000
    assert Status.model_validate({**base, "memory": {"total": -1}}).memory is None
    assert Status.model_validate({**base, "memory": "x"}).memory is None


def test_observatory_mount_is_optional() -> None:
    """SPEC §6.3 `observatory.mount` (roadmap R5): older agents send none, and a hub
    without it ignores the field."""
    from allskyhub_protocol import Observatory, ObservatoryMount

    at = "2026-12-04T21:00:00+00:00"
    old = Observatory.model_validate({"at": at, "connected": True})
    assert old.mount is None
    new = Observatory.model_validate(
        {"source": "alpaca", "at": at, "connected": True,
         "mount": {"ra_deg": 83.82, "dec_deg": -5.39, "at": at}}
    )  # fmt: skip
    assert new.mount == ObservatoryMount.model_validate(
        {"ra_deg": 83.82, "dec_deg": -5.39, "at": at}
    )
    for bad in ({"ra_deg": 360, "dec_deg": 0}, {"ra_deg": 0, "dec_deg": -91}):
        with pytest.raises(ValidationError):
            ObservatoryMount.model_validate({**bad, "at": at})


def test_sky_log() -> None:
    """SPEC §6.3 sky_log: a past night's measurements, at most 200 a message."""
    from allskyhub_protocol import MAX_SKY_LOG_SAMPLES, SkyLog, SkyMetrics

    at = datetime(2026, 9, 1, 21, 0, tzinfo=UTC)
    sample = SkyMetrics(at=at, night_id="20260901", cloud_cover=0.1, sqm_mag=21.3, stars=400)
    log = SkyLog(night_id="20260901", samples=[sample])
    env = parse_envelope(Envelope.wrap(log, ts=at).model_dump_json())
    assert env.type == "sky_log"
    assert env.body == log
    with pytest.raises(ValidationError):
        SkyLog(night_id="20260901", samples=[])
    with pytest.raises(ValidationError):
        SkyLog(night_id="20260901", samples=[sample] * (MAX_SKY_LOG_SAMPLES + 1))
    # A sample with every map still leaves the largest message far below the hub's limit.
    cells: list[float | None] = [0.123] * 24
    bright: list[float | None] = [21.34] * 48
    full = SkyMetrics(at=at, night_id="20260901", cloud_cover=0.123, sqm_mag=21.34, stars=400,
                      hfr=2.34, cloud_map=cells, brightness_map=bright,
                      brightness_map_flat="twilight", transparency_map=cells,
                      transparency=0.123)  # fmt: skip
    big = SkyLog(night_id="20260901", samples=[full] * MAX_SKY_LOG_SAMPLES)
    assert len(Envelope.wrap(big, ts=at).model_dump_json()) < 256_000


def test_night_estimate() -> None:
    """SPEC §6.3 night_estimate: estimated clear hours of a past night, or null."""
    from allskyhub_protocol import NightEstimate

    at = datetime(2026, 9, 1, 21, 0, tzinfo=UTC)
    estimate = NightEstimate(night_id="20260301", clear_hours=5.5, method="stars-1")
    env = parse_envelope(Envelope.wrap(estimate, ts=at).model_dump_json())
    assert env.type == "night_estimate"
    assert env.body == estimate
    assert NightEstimate(night_id="20260301", method="stars-1").clear_hours is None
    for bad in (-0.1, 24.1):
        with pytest.raises(ValidationError):
            NightEstimate(night_id="20260301", clear_hours=bad, method="stars-1")
    for method in ("", "Stars 1", "x" * 33):
        with pytest.raises(ValidationError):
            NightEstimate(night_id="20260301", clear_hours=1.0, method=method)


@pytest.mark.parametrize(
    "odd",
    [
        {"address": "203.0.113.9", "port": 8080},
        {"address": "javascript:x", "port": 8080},
        {"address": "192.168.1.20", "port": 0},
        "192.168.1.20",
    ],
)
def test_an_odd_local_ui_is_dropped_not_refused(odd: object) -> None:
    """SPEC §6.3 local_ui: the status stays good, deployed cameras keep working."""
    base = {"mode": "day", "exposure_us": 1, "gain": 0, "mean": 0, "uptime_s": 1,
            "time_trusted": True}  # fmt: skip
    assert Status.model_validate(base).local_ui is None
    assert Status.model_validate({**base, "local_ui": odd}).local_ui is None
    good = Status.model_validate({**base, "local_ui": {"address": "192.168.1.20", "port": 8443,
                                                       "https": True}})  # fmt: skip
    assert good.local_ui is not None
    assert good.local_ui.port == 8443
