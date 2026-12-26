"""The bundled infrastructure database (``assets/infrastructure``).

A register of HVDC links, their converter stations and back-to-back
stations whose values come from primary sources. The Grid Builder reads the
rating of the HVDC links it builds from it (OpenStreetMap seldom states
one), and the back-to-back stations, which have no DC line for it to build
them from.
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


@dataclass(frozen=True)
class RegisteredStation:
    """A back-to-back station or a variable-frequency transformer: its
    ``(lat, lon)``, the ratings its sources state for the whole station
    today (one when they agree), and the mains frequency (Hz) and the
    voltage (kV) of each of its two sides, 0 where the register states none
    or more than one."""

    asset_id: str
    name: str
    place: tuple[float, float]
    ratings_mw: tuple[float, ...]
    frequency_hz: tuple[float, float]
    voltage_kv: tuple[float, float]

    @property
    def rated_mw(self) -> float:
        """The rating of the whole station, 0 unless its sources agree on
        one."""
        return self.ratings_mw[0] if len(self.ratings_mw) == 1 else 0.0

    @property
    def joins_two_frequencies(self) -> bool:
        a, b = self.frequency_hz
        return a > 0 and b > 0 and abs(a - b) > 0.5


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
        status = _status(facts[aid, "status"])
        if len(ratings) != 1 or status == "decommissioned":
            continue
        out.append(RegisteredLink(
            aid, r["name"], ratings.pop(),
            tuple((float(e["lat"]), float(e["lon"])) for e in ends)))
    return tuple(out)


def _status(facts: list[dict]) -> str:
    """The latest status of the asset as a whole, "" when none is stated."""
    latest = max((f for f in facts
                  if not any(f[k] for k in _PARTIAL if k != "valid_to")),
                 key=lambda f: f["valid_from"], default=None)
    return latest["value"] if latest else ""


@lru_cache(maxsize=1)
def registered_stations() -> tuple[RegisteredStation, ...]:
    """The back-to-back stations and variable-frequency transformers of the
    register that have coordinates and are in service: left out are those
    whose latest status is planned, under construction or decommissioned.
    One without a status fact is taken as in service."""
    facts: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in _rows("facts.csv"):
        facts[r["asset_id"], r["parameter"]].append(r)

    def side(aid: str, parameter: str, which: str) -> float:
        stated = {float(f["value"]) for f in facts[aid, parameter]
                  if f["side"] == which
                  and not any(f[k] for k in _PARTIAL if k != "side")}
        return stated.pop() if len(stated) == 1 else 0.0

    out = []
    for r in _rows("assets.csv"):
        aid = r["asset_id"]
        if (r["asset_type"] not in ("back_to_back_station",
                                    "variable_frequency_transformer")
                or not (r["lat"] and r["lon"])
                or _status(facts[aid, "status"]) not in ("", "in_service")):
            continue
        ratings = {float(f["value"]) for f in facts[aid, "rated_power"]
                   if not any(f[k] for k in _PARTIAL)}
        out.append(RegisteredStation(
            aid, r["name"], (float(r["lat"]), float(r["lon"])),
            tuple(sorted(ratings)),
            (side(aid, "frequency", "a"), side(aid, "frequency", "b")),
            (side(aid, "ac_voltage", "a"), side(aid, "ac_voltage", "b"))))
    return tuple(out)
