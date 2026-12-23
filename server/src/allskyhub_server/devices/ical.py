"""An iCalendar file (RFC 5545) with whole-day and timed events, for calendars to subscribe to."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass


@dataclass(frozen=True)
class Entry:
    uid: str  # the same at every fetch, so that a calendar changes the event, not adds one
    title: str
    text: str
    start: dt.datetime | dt.date  # a date: the whole day
    end: dt.datetime | None = None


def _text(value: str) -> str:
    value = value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    return value.replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", "")


def _fold(line: str) -> str:
    """At most 75 bytes a line; the rest goes on after a line break and a space."""
    out: list[str] = []
    part, size = "", 0
    for char in line:
        width = len(char.encode())
        if size + width > 75:
            out.append(part)
            part, size = " ", 1
        part += char
        size += width
    return "\r\n".join([*out, part])


def _utc(t: dt.datetime) -> str:
    return t.astimezone(dt.UTC).strftime("%Y%m%dT%H%M%SZ")


def build(name: str, url: str, entries: list[Entry], now: dt.datetime, hours: int) -> str:
    """The calendar ``name``; clients are asked to fetch it again every ``hours``."""
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//allskyhub//sky calendar//DE",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_text(name)}",
        f"REFRESH-INTERVAL;VALUE=DURATION:PT{hours}H",
        f"X-PUBLISHED-TTL:PT{hours}H",
    ]
    for e in entries:
        lines += ["BEGIN:VEVENT", f"UID:{e.uid}", f"DTSTAMP:{_utc(now)}"]
        if isinstance(e.start, dt.datetime):
            end = e.end if e.end and e.end > e.start else e.start + dt.timedelta(minutes=30)
            lines += [f"DTSTART:{_utc(e.start)}", f"DTEND:{_utc(end)}"]
        else:
            after = e.start + dt.timedelta(days=1)
            lines += [f"DTSTART;VALUE=DATE:{e.start:%Y%m%d}", f"DTEND;VALUE=DATE:{after:%Y%m%d}"]
        lines += [
            f"SUMMARY:{_text(e.title)}",
            f"DESCRIPTION:{_text(e.text)}",
            f"URL:{url}",
            "TRANSP:TRANSPARENT",  # does not make anyone busy
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"
