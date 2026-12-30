"""Names over the Milky Way picture and the list below it (SPEC §5.2 "What it shows"): turns
what the stacker found (``LinearNight.sights``) into circles and labels that do not cover
each other, in the reader's language."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from allskyhub_server.models import LinearNight
from allskyhub_sky import constellations, deepsky, describe
from allskyhub_sky.objects import PLANETS, PLANETS_EN

SIDE = 1000  # the drawing's own units
FIND_PX, STAR_PX, CON_PX = 15.0, 12.0, 11.0
CHAR = 0.58  # a letter's mean width, in font sizes


@dataclass(frozen=True)
class Ring:
    x: float
    y: float
    r: float
    faint: bool


@dataclass(frozen=True)
class Text:
    x: float
    y: float
    size: float
    text: str
    css: str
    anchor: str  # start, middle or end: larger letters grow away from the point


@dataclass(frozen=True)
class Find:
    name: str
    kind: str
    text: str
    clear: bool


@dataclass(frozen=True)
class Drawing:
    side: int
    # Pieces of the constellations' lines: x, y, x, y.
    lines: list[tuple[float, float, float, float]] = field(
        default_factory=lambda: list[tuple[float, float, float, float]]()
    )
    rings: list[Ring] = field(default_factory=lambda: list[Ring]())
    labels: list[Text] = field(default_factory=lambda: list[Text]())
    finds: list[Find] = field(default_factory=lambda: list[Find]())

    @property
    def path(self) -> str:
        """The lines for an SVG path."""
        return "".join(f"M{a} {b}L{c} {d}" for a, b, c, d in self.lines)


_Box = tuple[float, float, float, float]
_SIDES = ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1))


class _Placer:
    """Puts each text beside its point where nothing else is yet, inside the round sky."""

    def __init__(self) -> None:
        self.taken: list[_Box] = []

    def free(self, box: _Box) -> bool:
        x0, y0, x1, y1 = box
        half = SIDE / 2
        if any(math.hypot(x - half, y - half) > half * 0.985 for x in (x0, x1) for y in (y0, y1)):
            return False
        return not any(x0 < b[2] and b[0] < x1 and y0 < b[3] and b[1] < y1 for b in self.taken)

    def put(self, x: float, y: float, away: float, size: float, text: str, css: str) -> Text | None:
        w, h = len(text) * size * CHAR, size * 1.25
        for stretch in (1.0, 1.7, 2.6):
            for sx, sy in _SIDES:
                cx = x + sx * (away * stretch + w / 2)
                cy = y + sy * (away * stretch + h / 2)
                box = (cx - w / 2 - 2, cy - h / 2, cx + w / 2 + 2, cy + h / 2)
                if self.free(box):
                    self.taken.append(box)
                    edge = cx - sx * w / 2
                    anchor = {1: "start", 0: "middle", -1: "end"}[sx]
                    return Text(round(edge, 1), round(cy, 1), size, text, css, anchor)
        return None


def _known(key: str, english: bool) -> tuple[str, str] | None:
    """A find's name and kind."""
    if key in PLANETS:
        return (PLANETS_EN if english else PLANETS)[key], "planet"
    found = deepsky.candidate(key)
    if found is None:
        return None
    return (found.name_en if english else found.name_de), found.kind


async def of_night(
    db: AsyncSession, device_id: str, night_id: str, *, english: bool
) -> Drawing | None:
    """The drawing for a night's picture, None when nothing was named in it."""
    stacked = await db.get(LinearNight, (device_id, night_id))
    if stacked is None or stacked.sights is None:
        return None
    return drawing(stacked.sights, english=english)


def _objects(sights: dict[str, Any], english: bool) -> list[tuple[dict[str, Any], Find]]:
    """The finds this version knows, the clear ones first."""
    known: list[tuple[dict[str, Any], Find]] = []
    for obj in sorted(sights["objects"], key=lambda o: not o["clear"]):
        found = _known(obj["key"], english)
        if found is not None:
            name, kind = found
            text = describe.text(obj["key"], kind, None, english)
            label = describe.kind_label(kind, english)
            known.append((obj, Find(name, label, text, bool(obj["clear"]))))
    return known


def finds(sights: dict[str, Any], *, english: bool) -> list[Find]:
    return [find for _, find in _objects(sights, english)]


def drawing(sights: dict[str, Any], *, english: bool) -> Drawing:
    placer = _Placer()
    rings: list[Ring] = []
    labels: list[Text | None] = []
    listed: list[Find] = []
    named: list[tuple[Ring, str]] = []
    # The clear ones first, in the list and for the best places.
    for obj, find in _objects(sights, english):
        x, y, r = (round(float(v) * SIDE, 1) for v in (*obj["at"], obj["r"]))
        ring = Ring(x, y, r, not obj["clear"])
        rings.append(ring)
        placer.taken.append((x - r * 0.8, y - r * 0.8, x + r * 0.8, y + r * 0.8))
        named.append((ring, find.name))
        listed.append(find)
    for ring, name in named:
        css = "sight-name faint" if ring.faint else "sight-name"
        labels.append(placer.put(ring.x, ring.y, ring.r + 7, FIND_PX, name, css))
    stars = {s.key: s.name_en if english else s.name_de for s in deepsky.STARS}
    for star in sights["stars"]:
        if star["key"] in stars:
            x, y = (float(v) * SIDE for v in star["at"])
            labels.append(placer.put(x, y, 8, STAR_PX, stars[star["key"]], "sight-star"))
    names = constellations(latin=english)
    lines: list[tuple[float, float, float, float]] = []
    for key, pieces in sights["lines"].items():
        ends: list[tuple[float, float]] = []
        for x0, y0, x1, y1 in pieces:
            a, b = (x0 * SIDE, y0 * SIDE), (x1 * SIDE, y1 * SIDE)
            ends += [a, b]
            length = math.dist(a, b)
            if length < 14:
                continue
            gap = 5 / length  # the stars themselves stay free
            dx, dy = (b[0] - a[0]) * gap, (b[1] - a[1]) * gap
            ends_at = (a[0] + dx, a[1] + dy, b[0] - dx, b[1] - dy)
            px0, py0, px1, py1 = (round(v, 1) for v in ends_at)
            lines.append((px0, py0, px1, py1))
        if ends and key in names:
            mx = sum(e[0] for e in ends) / len(ends)
            my = sum(e[1] for e in ends) / len(ends)
            labels.append(placer.put(mx, my, 4, CON_PX, names[key][0].upper(), "sight-con"))
    return Drawing(SIDE, lines, rings, [t for t in labels if t is not None], listed)
