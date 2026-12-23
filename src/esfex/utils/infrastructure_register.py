"""The bundled infrastructure database (``assets/infrastructure``).

A register of HVDC links, their converter stations and back-to-back
stations whose values come from primary sources. The Grid Builder reads the
rating of the HVDC links it builds from it: OpenStreetMap seldom states one.
"""

from __future__ import annotations

import csv
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

_DIR = Path(__file__).resolve().parents[1] / "assets" / "infrastructure"

# A fact with one of these holds for a part of the asset (a pole, a stage, one
# direction) or for a past period, not for the whole asset today
_PARTIAL = ("side", "pole", "stage", "direction", "segment", "measure", "valid_to")


@dataclass(frozen=True)
class RegisteredLink:
    """A point-to-point HVDC link: its rating as a whole, all poles and
    circuits together, and the ``(lat, lon)`` of its two converter
    stations."""

    asset_id: str
    name: str
    rated_mw: float
    stations: tuple[tuple[float, float], tuple[float, float]]


def _rows(name: str) -> list[dict]:
    with open(_DIR / name, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


@lru_cache(maxsize=1)
def registered_links() -> tuple[RegisteredLink, ...]:
    """The links of the register whose rating and place it settles: two
    converter stations with coordinates, and one rating for the whole link
    today. Left out are the links whose sources state different ratings, the
    multi-terminal ones (a rating of the whole says nothing about one
    section) and the decommissioned."""
    assets = {r["asset_id"]: r for r in _rows("assets.csv")}
    stations: dict[str, list[dict]] = defaultdict(list)
    for r in assets.values():
        if r["asset_type"] == "hvdc_converter_station" and r["parent_id"]:
            stations[r["parent_id"]].append(r)
    facts: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in _rows("facts.csv"):
        facts[r["asset_id"], r["parameter"]].append(r)

    out = []
    for aid, r in assets.items():
        ends = stations[aid]
        if (r["asset_type"] != "hvdc_link" or len(ends) != 2
                or not all(e["lat"] and e["lon"] for e in ends)
                or any(f["value"] == "multi_terminal"
                       for f in facts[aid, "topology"])):
            continue
        ratings = {float(f["value"]) for f in facts[aid, "rated_power"]
                   if not any(f[k] for k in _PARTIAL)}
        status = max((f for f in facts[aid, "status"]
                      if not any(f[k] for k in _PARTIAL if k != "valid_to")),
                     key=lambda f: f["valid_from"], default=None)
        if len(ratings) != 1 or (status and status["value"] == "decommissioned"):
            continue
        out.append(RegisteredLink(
            aid, r["name"], ratings.pop(),
            tuple((float(e["lat"]), float(e["lon"])) for e in ends)))
    return tuple(out)
