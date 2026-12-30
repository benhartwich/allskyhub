"""What a wide picture of the night sky can show: clusters, nebulae and galaxies large and
bright enough for an all-sky camera, and the stars with names people know. Places are
J2000 in degrees and rounded; the sizes are those of the bright part.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache

from allskyhub_sky import objects

MAX_MAG = 6.6  # Messier objects fainter than that do not show


@dataclass(frozen=True)
class Candidate:
    key: str
    name_de: str
    name_en: str
    radec: tuple[float, float]
    kind: str  # as in objects.SkyObject
    size_deg: float
    # A dim nebula in the Milky Way: what stands out there may be the stars alone. Named
    # only where it would count as clear, and then as faint.
    doubtful: bool = False


@dataclass(frozen=True)
class Star:
    key: str
    name_de: str
    name_en: str
    radec: tuple[float, float]


def _c(
    key: str,
    de: str,
    en: str,
    ra: float,
    dec: float,
    kind: str,
    size: float,
    doubtful: bool = False,
) -> Candidate:
    return Candidate(key, de, en, (ra, dec), kind, size, doubtful)


# Beyond Messier's list.
EXTRA = (
    _c("Mel25", "Hyaden", "Hyades", 66.75, 15.87, "oc", 5.0),
    _c("Mel20", "Alpha-Persei-Haufen", "Alpha Persei Cluster", 51.6, 48.9, "oc", 4.0),
    _c("Mel111", "Coma-Haufen", "Coma Star Cluster", 186.3, 26.1, "oc", 4.5),
    _c("NGC869", "h und χ Persei", "Double Cluster", 35.1, 57.14, "oc", 1.0),
    _c("NGC457", "Eulenhaufen", "Owl Cluster", 19.9, 58.29, "oc", 0.4),
    _c("NGC752", "NGC 752", "NGC 752", 29.4, 37.8, "oc", 1.2),
    _c("NGC2244", "Rosettennebel", "Rosette Nebula", 97.98, 4.94, "sfr", 1.0, True),
    _c("NGC2264", "Weihnachtsbaum-Haufen", "Christmas Tree Cluster", 100.24, 9.9, "oc", 0.6),
    _c("NGC1499", "Kaliforniennebel", "California Nebula", 60.2, 36.4, "sfr", 2.0, True),
    _c("NGC7000", "Nordamerikanebel", "North America Nebula", 314.7, 44.3, "sfr", 2.0, True),
    _c("IC1396", "IC 1396", "IC 1396", 324.7, 57.5, "sfr", 2.2, True),
    _c("IC1805", "Herznebel", "Heart Nebula", 38.2, 61.45, "sfr", 1.6, True),
    _c("IC1848", "Seelennebel", "Soul Nebula", 42.8, 60.4, "sfr", 1.4, True),
    _c("Cr399", "Kleiderbügel", "Coathanger", 291.35, 20.1, "pos", 1.4),
    _c("IC4665", "IC 4665", "IC 4665", 266.55, 5.65, "oc", 1.1),
    _c("NGC6633", "NGC 6633", "NGC 6633", 276.8, 6.6, "oc", 0.6),
)
# Their size in degrees where it matters; the others are small.
_SIZES = {
    "M31": 1.6, "M33": 0.7, "M45": 1.6, "M44": 1.4, "M42": 0.9, "M24": 1.6, "M8": 0.9,
    "M7": 1.2, "M6": 0.6, "M39": 0.6, "M34": 0.5, "M35": 0.5, "M47": 0.5, "M41": 0.6,
    "M25": 0.6, "M23": 0.5, "M48": 0.8, "M46": 0.4, "M16": 0.5, "M17": 0.4,
}  # fmt: skip

STARS = (
    Star("sirius", "Sirius", "Sirius", (101.287, -16.716)),
    Star("arcturus", "Arktur", "Arcturus", (213.915, 19.182)),
    Star("vega", "Wega", "Vega", (279.235, 38.784)),
    Star("capella", "Kapella", "Capella", (79.172, 45.998)),
    Star("rigel", "Rigel", "Rigel", (78.634, -8.202)),
    Star("procyon", "Prokyon", "Procyon", (114.825, 5.225)),
    Star("betelgeuse", "Beteigeuze", "Betelgeuse", (88.793, 7.407)),
    Star("altair", "Altair", "Altair", (297.696, 8.868)),
    Star("aldebaran", "Aldebaran", "Aldebaran", (68.980, 16.509)),
    Star("antares", "Antares", "Antares", (247.352, -26.432)),
    Star("spica", "Spica", "Spica", (201.298, -11.161)),
    Star("pollux", "Pollux", "Pollux", (116.329, 28.026)),
    Star("castor", "Kastor", "Castor", (113.650, 31.888)),
    Star("fomalhaut", "Fomalhaut", "Fomalhaut", (344.413, -29.622)),
    Star("deneb", "Deneb", "Deneb", (310.358, 45.280)),
    Star("regulus", "Regulus", "Regulus", (152.093, 11.967)),
    Star("alnath", "Elnath", "Elnath", (81.573, 28.608)),
    Star("polaris", "Polarstern", "Polaris", (37.955, 89.264)),
    Star("mirfak", "Mirfak", "Mirfak", (51.081, 49.861)),
    Star("algol", "Algol", "Algol", (47.042, 40.956)),
    Star("alpheratz", "Alpheratz", "Alpheratz", (2.097, 29.090)),
    Star("mirach", "Mirach", "Mirach", (17.433, 35.621)),
    Star("hamal", "Hamal", "Hamal", (31.793, 23.462)),
    Star("schedar", "Schedir", "Schedar", (10.127, 56.537)),
    Star("scheat", "Scheat", "Scheat", (345.944, 28.083)),
    Star("dubhe", "Dubhe", "Dubhe", (165.932, 61.751)),
    Star("alkaid", "Alkaid", "Alkaid", (206.885, 49.313)),
    Star("kochab", "Kochab", "Kochab", (222.676, 74.156)),
    Star("denebola", "Denebola", "Denebola", (177.265, 14.572)),
    Star("rasalhague", "Rasalhague", "Rasalhague", (263.734, 12.560)),
    Star("alphecca", "Gemma", "Alphecca", (233.672, 26.715)),
)


@cache
def candidates() -> tuple[Candidate, ...]:
    """Everything that can show, the planets aside."""
    english = {o.key: o.label for o in objects.catalogue(english=True)}
    out: list[Candidate] = []
    for obj in objects.catalogue():
        if obj.kind == "planet" or obj.mag is None or obj.mag > MAX_MAG:
            continue
        where = objects.radec(obj.key, objects.J2000)
        if where is not None:
            size = _SIZES.get(obj.key, 0.3)
            out.append(Candidate(obj.key, obj.label, english[obj.key], where, obj.kind, size))
    return (*out, *EXTRA)


def candidate(key: str) -> Candidate | None:
    return next((c for c in candidates() if c.key == key), None)
