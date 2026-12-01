"""Background data fetchers for the Grid Builder workflow.

Three data sources:
  1. OpenStreetMap (Overpass API) — substations, generators, lines, transformers,
     converters, storage
  2. WRI Global Power Plant Database — power plants with capacity / fuel
  3. GridFinder — predicted transmission / distribution line routes

Each fetcher is a QThread with progress / finished / error signals and returns
a list of :class:`GridFeature` in a normalized intermediate format.
"""

from __future__ import annotations

import io
import logging
import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from PySide6.QtCore import QThread, Signal

from esfex.visualization.i18n import tr

logger = logging.getLogger(__name__)

# Voltage tag parsing (see _parse_voltage_tag).
_VOLT_CIRCUITS = re.compile(r"\b\d+\s*[x×*]\s*(?=\d)", re.IGNORECASE)
# One decimal only ("13,8 kV"): "33,11 kV" is a list of 33 and 11 kV.
_VOLT_DECIMAL_COMMA = re.compile(r"(\d),(\d)(?=\s*k?v\b)", re.IGNORECASE)
_VOLT_TOKEN = re.compile(r"(\d+(?:\.\d+)?)|(?<=[\d\s])(kv|v)\b", re.IGNORECASE)

# Upper bound of medium voltage (IEC: distribution up to 36 kV; 52 kV
# equipment). Levels below it are distribution, at or above it sub-transmission.
_MV_CEILING_KV = 60.0

# ── Normalized intermediate format ───────────────────────────────────

_RENEWABLE_SOURCES = frozenset({
    "solar", "wind", "hydro", "tidal", "wave", "geothermal", "biomass",
    "biogas", "waste",
})


@dataclass
class GridFeature:
    """A single grid element normalized from any source."""

    source: str                     # "osm", "wri", "gem", "gridfinder"
    feature_type: str               # "substation", "generator", "line",
                                    # "transformer", "battery", "converter"
    name: str
    latitude: float
    longitude: float
    # Electrical
    voltage_kv: float = 0.0
    voltage_kv_secondary: float = 0.0   # multi-voltage substations
    capacity_mw: float = 0.0
    # 0 = unknown (GridFinder lines, WRI/GEM plants): the builder takes the
    # mains frequency of the location (infer_frequency_hz) instead
    frequency_hz: float = 0.0
    current_type: str = "AC"             # "AC" or "DC"
    # Generator-specific
    fuel: str = ""
    gen_type: str = ""                   # "Renewable" / "Non-renewable"
    # Battery-specific (energy capacity in MWh, 0 = unknown → builder defaults)
    energy_mwh: float = 0.0
    # Line geometry  [(lat, lng), ...]
    line_coords: list[tuple[float, float]] = field(default_factory=list)
    num_circuits: int = 1
    # Enrichment fields (from any source)
    operator: str = ""                   # plant owner/operator
    commissioning_year: int = 0          # year commissioned (0 = unknown)
    technology: str = ""                 # e.g. "CCGT", "Onshore", "Offshore"
    # Raw data for debugging
    raw_tags: dict[str, Any] = field(default_factory=dict)
    osm_id: str = ""
    # User toggle in review step
    include: bool = True


# ── Voltage floor report ─────────────────────────────────────────────

# A level below the floor is pointed out when it holds at least this share
# of the line length, or of the substations, of the levels kept.
FLOOR_NOTICE_SHARE = 0.10


def voltage_level_summary(features, min_voltage_kv: float) -> list[dict]:
    """What the voltage floor keeps and leaves out, per stated voltage.

    One row per voltage the lines and substations of *features* state
    (a substation counts at its primary, highest, voltage), highest first:
    ``kv``, ``lines``, ``line_km`` (route length), ``substations``, ``kept``
    (at or above the floor) and ``notice`` (left out, and at least
    :data:`FLOOR_NOTICE_SHARE` of the line length or of the substations of
    the levels kept). The floor differs between systems: a level that is
    distribution in one is the grid of another, so the report shows what a
    floor leaves out before the network is built without it.
    """
    rows: dict[float, dict] = {}
    for f in features:
        if f.feature_type not in ("line", "substation"):
            continue
        kv = round(float(f.voltage_kv or 0.0), 1)
        if kv <= 0:
            continue
        row = rows.setdefault(kv, {"kv": kv, "lines": 0, "line_km": 0.0,
                                   "substations": 0})
        if f.feature_type == "substation":
            row["substations"] += 1
            continue
        row["lines"] += 1
        coords = f.line_coords or []
        for (la1, lo1), (la2, lo2) in zip(coords, coords[1:]):
            p1, p2 = math.radians(la1), math.radians(la2)
            h = (math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2)
                 * math.sin(math.radians(lo2 - lo1) / 2) ** 2)
            row["line_km"] += 12742.0 * math.asin(math.sqrt(h))
    out = sorted(rows.values(), key=lambda r: -r["kv"])
    for row in out:
        row["kept"] = row["kv"] >= min_voltage_kv
        row["line_km"] = round(row["line_km"], 1)
    kept_km = sum(r["line_km"] for r in out if r["kept"])
    kept_subs = sum(r["substations"] for r in out if r["kept"])
    for row in out:
        row["notice"] = (not row["kept"]) and (
            row["line_km"] >= FLOOR_NOTICE_SHARE * kept_km > 0
            or row["substations"] >= FLOOR_NOTICE_SHARE * kept_subs > 0)
    return out


# ── Voltage / tag helpers ────────────────────────────────────────────


def _normalize_voltage_kv(value: float) -> float:
    """Values > 1200 are assumed Volts and divided by 1000."""
    return value / 1000.0 if value > 1200 else value


def _parse_voltage_tag(raw: str) -> list[float]:
    """Parse an OSM ``voltage`` tag that may be semicolon-separated.

    Returns the distinct voltages in kV, highest first.
    E.g. ``"220000;110000"`` → ``[220.0, 110.0]``.

    Mappers also write units and other separators, which PyPSA-Eur's and
    PyPSA-Earth's OSM cleaning accept too: ``"110 kV"``, ``"220/110 kV"``
    (the unit applies to the whole list), ``"13,8 kV"``, ``"220000/110000"``,
    ``"2x220000"`` (circuits × voltage). A number without a unit is in volts
    above 1 200, else kV. Words (``"medium"``, ``"high"``) give nothing: the
    builder infers the level instead of taking a fixed number for them.
    """
    s = _VOLT_DECIMAL_COMMA.sub(r"\1.\2", _VOLT_CIRCUITS.sub("", str(raw or "")))
    voltages: list[float] = []
    pending: list[float] = []
    for num, unit in _VOLT_TOKEN.findall(s):
        if num:
            pending.append(float(num))
        elif pending:
            scale = 1.0 if unit.lower() == "kv" else 0.001
            voltages += [x * scale for x in pending]
            pending = []
    voltages += [_normalize_voltage_kv(x) for x in pending]
    out: list[float] = []
    for v in sorted((round(v, 3) for v in voltages if v > 0), reverse=True):
        if not out or v != out[-1]:
            out.append(v)
    return out


def _parse_year_tag(raw: str) -> int:
    """Extract a 4-digit year from a date string like '2015', '2015-03-01'.

    Returns 0 if unparseable.
    """
    if not raw:
        return 0
    raw = raw.strip()
    # Try to extract a 4-digit year
    m = re.search(r"(\d{4})", raw)
    if m:
        year = int(m.group(1))
        if 1900 <= year <= 2100:
            return year
    return 0


def _parse_energy_tag(raw: str) -> float:
    """Parse energy capacity tags. Returns MWh.

    Handles patterns like ``"100 MWh"``, ``"50000 kWh"``, ``"200 Wh"``.
    """
    raw = raw.strip()
    if not raw:
        return 0.0
    low = raw.lower()
    multiplier = 1.0
    for suffix, mult in [("mwh", 1.0), ("kwh", 0.001), ("wh", 1e-6)]:
        if low.endswith(suffix):
            multiplier = mult
            raw = raw[: -len(suffix)].strip()
            break
    try:
        return float(raw) * multiplier
    except ValueError:
        return 0.0


def _parse_capacity_tag(raw: str) -> float:
    """Parse ``generator:output:electricity`` or similar capacity tags.

    Handles patterns like ``"50 MW"``, ``"120 kW"``, ``"200000 W"``, ``"50"``.
    Returns MW.
    """
    raw = raw.strip()
    if not raw:
        return 0.0
    # Remove known unit suffixes
    low = raw.lower()
    multiplier = 1.0
    for suffix, mult in [("mw", 1.0), ("kw", 0.001), (" w", 1e-6),
                          ("mva", 1.0), ("kva", 0.001)]:
        if low.endswith(suffix):
            multiplier = mult
            raw = raw[: -len(suffix)].strip()
            break
    try:
        return float(raw) * multiplier
    except ValueError:
        return 0.0


# ── OSM fuel / source mapping ───────────────────────────────────────

_OSM_SOURCE_TO_FUEL: dict[str, tuple[str, str]] = {
    # (ESFEX fuel, gen_type)
    "solar": ("Solar", "Renewable"),
    "solar_photovoltaic": ("Solar", "Renewable"),
    "solar_thermal": ("Solar", "Renewable"),
    "photovoltaic": ("Solar", "Renewable"),
    "wind": ("Wind", "Renewable"),
    "hydro": ("Water", "Renewable"),
    "water": ("Water", "Renewable"),
    "tidal": ("Water", "Renewable"),
    "wave": ("Water", "Renewable"),
    "geothermal": ("Geothermal", "Renewable"),
    "biomass": ("Biomass", "Renewable"),
    "wood": ("Biomass", "Renewable"),
    "wood_pellets": ("Biomass", "Renewable"),
    "wood_chips": ("Biomass", "Renewable"),
    "biofuel": ("Biomass", "Renewable"),
    "biogas": ("Biogas", "Renewable"),
    "landfill_gas": ("Biogas", "Renewable"),
    "sewage_gas": ("Biogas", "Renewable"),
    "waste": ("Waste", "Renewable"),
    "gas": ("Natural Gas", "Non-renewable"),
    "natural_gas": ("Natural Gas", "Non-renewable"),
    "lng": ("Natural Gas", "Non-renewable"),
    "cng": ("Natural Gas", "Non-renewable"),
    "coal": ("Coal", "Non-renewable"),
    "lignite": ("Coal", "Non-renewable"),
    "brown_coal": ("Coal", "Non-renewable"),
    "oil": ("Diesel", "Non-renewable"),
    "fuel_oil": ("Fuel_oil", "Non-renewable"),
    "heavy_oil": ("Fuel_oil", "Non-renewable"),
    "petroleum": ("Diesel", "Non-renewable"),
    "diesel": ("Diesel", "Non-renewable"),
    "gasoline": ("Diesel", "Non-renewable"),
    "nuclear": ("Nuclear", "Non-renewable"),
    "battery": ("None", "Storage"),
}

# Fallback when ``generator:source`` is missing/unknown but the build method
# is unambiguous about the energy source.
_OSM_METHOD_TO_FUEL: dict[str, tuple[str, str]] = {
    "photovoltaic": ("Solar", "Renewable"),
    "wind_turbine": ("Wind", "Renewable"),
    "fission": ("Nuclear", "Non-renewable"),
    "water-turbine": ("Water", "Renewable"),
    "water-storage": ("Water", "Renewable"),
    "water-pumped-storage": ("Water", "Renewable"),
    "run-of-the-river": ("Water", "Renewable"),
    "anaerobic_digestion": ("Biogas", "Renewable"),
}

_OSM_CONTENT_TO_FUEL: dict[str, str] = {
    "oil": "Diesel", "petroleum": "Diesel", "diesel": "Diesel",
    "fuel_oil": "Diesel", "gasoline": "Diesel", "crude": "Diesel",
    "kerosene": "Diesel", "jet_fuel": "Diesel", "naphtha": "Diesel",
    "bitumen": "Diesel", "bunker": "Diesel",
    "gas": "Natural Gas", "natural_gas": "Natural Gas",
    "lng": "Natural Gas", "lpg": "Natural Gas", "cng": "Natural Gas",
    "propane": "Natural Gas", "butane": "Natural Gas",
    "coal": "Coal",
}


# ── Fuel cargo disambiguation ─────────────────────────────────────

_FUEL_CARGO_KEYWORDS = frozenset({
    "oil", "fuel", "lpg", "lng", "liquid_bulk",
    "petroleum", "crude", "diesel", "gasoline",
    "natural_gas", "cng",
})


def _is_fuel_cargo(cargo: str) -> bool:
    """Return True if the OSM ``cargo`` tag indicates fuel-related goods."""
    if not cargo:
        return False
    c = cargo.lower()
    return any(kw in c for kw in _FUEL_CARGO_KEYWORDS)


def _fuel_from_cargo(cargo: str) -> str:
    """Infer a ESFEX fuel name from an OSM ``cargo`` tag value."""
    c = cargo.lower()
    if any(k in c for k in ("lng", "natural_gas", "cng", "lpg")):
        return "Natural Gas"
    if "coal" in c:
        return "Coal"
    return "Diesel"


def _detect_fuel_from_tags(tags: dict[str, str]) -> str:
    """Detect fuel type from OSM tags (content, product, substance)."""
    for key in ("content", "product", "substance"):
        raw = tags.get(key, "").lower().strip()
        if raw:
            for fragment, fuel in _OSM_CONTENT_TO_FUEL.items():
                if fragment in raw:
                    return fuel
    return ""


# ── WRI fuel mapping ────────────────────────────────────────────────

_WRI_FUEL_MAP: dict[str, tuple[str, str]] = {
    "Solar": ("Solar", "Renewable"),
    "Wind": ("Wind", "Renewable"),
    "Hydro": ("Water", "Renewable"),
    "Gas": ("Natural Gas", "Non-renewable"),
    "Oil": ("Diesel", "Non-renewable"),
    "Coal": ("Coal", "Non-renewable"),
    "Nuclear": ("Nuclear", "Non-renewable"),
    "Biomass": ("Biomass", "Renewable"),
    "Geothermal": ("Geothermal", "Renewable"),
    "Wave and Tidal": ("Water", "Renewable"),
    "Petcoke": ("Coal", "Non-renewable"),
    "Cogeneration": ("Natural Gas", "Non-renewable"),
    "Storage": ("None", "Storage"),
    "Waste": ("Waste", "Renewable"),
    "Other": ("Other", "Non-renewable"),
}


# ── Fuel refinement (broad → specific) ──────────────────────────────


def _refine_fuel(
    fuel: str,
    gen_type: str,
    *,
    technology: str = "",
    method: str = "",
    fuels_detail: str = "",
    capacity_mw: float = 0.0,
    commissioning_year: int = 0,
) -> tuple[str, str]:
    """Refine a coarse (fuel, gen_type) using extra plant hints.

    The upstream maps (OSM source, WRI primary_fuel, GEM Type) collapse
    distinct technologies into one bucket — most importantly:
      • "oil"/"Oil" hides the split between reciprocating diesel engines
        (small, fast, peakers) and HFO steam plants (large, slow, like
        coal in commitment behaviour).
      • "oil/gas" or "Cogeneration" lumps gas turbines / CCGT with
        oil-fired steam.

    This function inspects the technology / method strings and applies
    a capacity+age heuristic to recover the right canonical fuel.
    Returns ``(fuel, gen_type)`` — possibly unchanged.
    """
    t = (technology or "").lower()
    m = (method or "").lower()
    fd = (fuels_detail or "").lower()
    combined = f"{t} {m} {fd}"

    # Hints that point to steam-cycle (HFO / fuel-oil / mazut)
    is_steam = any(k in combined for k in (
        "steam", "boiler", "st ", "steam_turbine", "steamturbine",
    )) or t.strip() == "st"
    # Hints that point to reciprocating engines (diesel)
    is_ice = any(k in combined for k in (
        "reciprocat", "engine", "ice ", "diesel", "internal_combustion",
    )) or t.strip() in ("ice", "ic")
    # Hints that point to gas turbines
    is_gas_turbine = any(k in combined for k in (
        "ccgt", "ocgt", "combined_cycle", "combined cycle",
        "gas_turbine", "gas turbine", "gt ", "cc ",
    )) or t.strip() in ("gt", "cc", "ccgt", "ocgt")
    # Hints that point to oil fuel specifically
    mentions_oil = any(k in combined for k in (
        "oil", "fuel_oil", "fueloil", "hfo", "mazut", "bunker",
        "heavy", "residual", "petroleum",
    ))
    mentions_gas = "gas" in combined or "lng" in combined

    # ── Diesel bucket: split engines vs HFO steam ────────────────────
    # The "Diesel" label from upstream maps already implies a liquid
    # hydrocarbon; the question is engine vs steam-cycle.
    if fuel == "Diesel":
        if is_steam:
            return ("Fuel Oil", "Non-renewable")
        if is_ice:
            return ("Diesel", "Non-renewable")
        # No explicit tech — use capacity + age heuristic.
        # HFO steam plants are typically >=50 MW and pre-2005;
        # diesel engine farms are smaller (<50 MW) or newer.
        if capacity_mw >= 50.0 and (
            commissioning_year == 0 or commissioning_year <= 2005
        ):
            return ("Fuel Oil", "Non-renewable")
        return (fuel, gen_type)

    # ── Natural Gas bucket: split CCGT/OCGT vs oil-fired steam ──────
    if fuel == "Natural Gas":
        if is_steam and mentions_oil and not mentions_gas:
            return ("Fuel Oil", "Non-renewable")
        if is_steam and not is_gas_turbine and mentions_oil:
            return ("Fuel Oil", "Non-renewable")
        return (fuel, gen_type)

    return (fuel, gen_type)


# ── Distance helper ──────────────────────────────────────────────────


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2
         + math.cos(math.radians(lat1))
         * math.cos(math.radians(lat2))
         * math.sin(dlon / 2) ** 2)
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


# ── Point-in-polygon ────────────────────────────────────────────────


def _point_in_polygon(
    lat: float, lng: float, polygon: list[tuple[float, float]],
) -> bool:
    """Ray-casting point-in-polygon test.

    *polygon* is a list of ``(lat, lng)`` vertices (closed or open ring).
    """
    n = len(polygon)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        yi, xi = polygon[i]
        yj, xj = polygon[j]
        if ((yi > lat) != (yj > lat)) and (
            lng < (xj - xi) * (lat - yi) / (yj - yi) + xi
        ):
            inside = not inside
        j = i
    return inside


def _line_intersects_polygon(
    line_coords: list[tuple[float, float]],
    polygon: list[tuple[float, float]],
) -> bool:
    """Return True if any vertex of the line lies inside the polygon."""
    for lat, lng in line_coords:
        if _point_in_polygon(lat, lng, polygon):
            return True
    return False


def filter_features_by_polygon(
    features: list[GridFeature],
    polygon,
) -> list[GridFeature]:
    """Keep only features whose location falls inside *polygon*.

    *polygon* is a single ring ``[(lat, lng), ...]`` or a multi-ring
    ``[[(lat, lng), ...], ...]`` (an archipelago such as Japan). A feature is
    kept when it falls inside **any** ring — otherwise disjoint islands would be
    clipped away. For point features (substations, generators, etc.) the
    centroid must lie inside; for line features, at least one vertex must.
    """
    from esfex.visualization.workflows.geo_domain import as_rings

    rings = as_rings(polygon)
    if not rings:
        return features  # no polygon → keep all

    filtered: list[GridFeature] = []
    for f in features:
        if f.feature_type in ("line", "road") and f.line_coords:
            if any(_line_intersects_polygon(f.line_coords, r) for r in rings):
                filtered.append(f)
        else:
            if any(_point_in_polygon(f.latitude, f.longitude, r)
                   for r in rings):
                filtered.append(f)
    return filtered


# ── Deduplication ────────────────────────────────────────────────────


def _merge_attrs(primary: GridFeature, secondary: GridFeature) -> None:
    """Fill empty fields of *primary* with values from *secondary*.

    Never overwrites a non-empty value on the primary. ``raw_tags`` are
    union-merged (primary wins on key collisions).
    """
    # Numeric: zero counts as missing
    if primary.voltage_kv == 0 and secondary.voltage_kv > 0:
        primary.voltage_kv = secondary.voltage_kv
    if (primary.voltage_kv_secondary == 0
            and secondary.voltage_kv_secondary > 0):
        primary.voltage_kv_secondary = secondary.voltage_kv_secondary
    if primary.capacity_mw == 0 and secondary.capacity_mw > 0:
        primary.capacity_mw = secondary.capacity_mw
    if primary.energy_mwh == 0 and secondary.energy_mwh > 0:
        primary.energy_mwh = secondary.energy_mwh
    if primary.num_circuits <= 1 and secondary.num_circuits > 1:
        primary.num_circuits = secondary.num_circuits
    if primary.commissioning_year == 0 and secondary.commissioning_year > 0:
        primary.commissioning_year = secondary.commissioning_year
    # String: empty counts as missing; preserve generic placeholders
    if not primary.fuel and secondary.fuel:
        primary.fuel = secondary.fuel
        if not primary.gen_type and secondary.gen_type:
            primary.gen_type = secondary.gen_type
    if not primary.gen_type and secondary.gen_type:
        primary.gen_type = secondary.gen_type
    if not primary.operator and secondary.operator:
        primary.operator = secondary.operator
    if not primary.technology and secondary.technology:
        primary.technology = secondary.technology
    if not primary.name or primary.name.startswith(
        ("Parsed", "Generator", "GEM", "Substation", "Line", "Transformer")
    ):
        if secondary.name and not secondary.name.startswith(
            ("Parsed", "Generator", "GEM", "Substation", "Line", "Transformer")
        ):
            primary.name = secondary.name
    # Geometry: prefer the one that actually has coordinates
    if not primary.line_coords and secondary.line_coords:
        primary.line_coords = secondary.line_coords
    # raw_tags: union, primary wins
    for k, v in secondary.raw_tags.items():
        if k not in primary.raw_tags or not primary.raw_tags[k]:
            primary.raw_tags[k] = v


def _line_endpoints_match(
    a: GridFeature, b: GridFeature, proximity_km: float,
) -> bool:
    """True if line endpoints of *a* and *b* coincide (either direction)."""
    if not a.line_coords or not b.line_coords:
        return False
    a_s = a.line_coords[0]
    a_e = a.line_coords[-1] if len(a.line_coords) > 1 else a_s
    b_s = b.line_coords[0]
    b_e = b.line_coords[-1] if len(b.line_coords) > 1 else b_s
    fwd = (
        _haversine_km(a_s[0], a_s[1], b_s[0], b_s[1]) < proximity_km
        and _haversine_km(a_e[0], a_e[1], b_e[0], b_e[1]) < proximity_km
    )
    rev = (
        _haversine_km(a_s[0], a_s[1], b_e[0], b_e[1]) < proximity_km
        and _haversine_km(a_e[0], a_e[1], b_s[0], b_s[1]) < proximity_km
    )
    return fwd or rev


def _norm_fuel(fuel: str) -> str:
    """Normalise a fuel label for cross-source comparison."""
    s = (fuel or "").strip().lower().replace("_", " ")
    if "gas" in s:
        return "gas"
    if s in ("sun", "solar", "pv", "photovoltaic"):
        return "solar"
    if s in ("water", "hydro", "hydroelectric"):
        return "hydro"
    if "oil" in s or "diesel" in s:
        return "oil"
    return s


# Plausibility ceiling for a SINGLE generator/plant record, in MW, keyed by the
# normalised fuel (_norm_fuel). Seeded from the largest operating plant of each
# type in the GEM Global Integrated Power database (Feb 2025) with a ~20% margin
# so a record at the current world record is never clipped (e.g. hydropower's
# Three Gorges, 22.5 GW). Used as the fallback when no GEM entry is available to
# cross-check an OSM capacity against (see _generator_gap_fill): a record above
# its fuel's ceiling is a data error, such as an OSM plant polygon tagged
# 24.9 GW for a ~5 GW gas station. User-overridable via ``max_plant_mw``.
_MAX_PLANT_MW_BY_FUEL: dict[str, float] = {
    "hydro":      27000.0,   # GEM max 22500 (Three Gorges)
    "nuclear":     8300.0,   # GEM max 6944
    "gas":         8200.0,   # GEM max 6803 (oil/gas)
    "oil":         8200.0,
    "coal":        7700.0,   # GEM max 6446
    "solar":       4800.0,   # GEM max 4000
    "wind":        3600.0,   # GEM max 3000
    "biomass":     3100.0,   # GEM max 2580 (bioenergy)
    "biogas":      3100.0,
    "waste":       3100.0,
    "geothermal":   500.0,   # GEM max 362
}
# Unknown fuel: use the global maximum so an unrecognised type is never clipped.
_MAX_PLANT_MW_DEFAULT = 27000.0


def _max_plant_mw(fuel: str, overrides: dict | None = None) -> float:
    """Plausibility ceiling (MW) for a single plant of *fuel*."""
    key = _norm_fuel(fuel)
    if overrides and key in overrides:
        return float(overrides[key])
    return _MAX_PLANT_MW_BY_FUEL.get(key, _MAX_PLANT_MW_DEFAULT)


def _bucket_index(items, cell_km):
    """Grid-bucket point features so neighbour queries scan a 3×3 cell block
    (~O(n)) instead of every pair. Returns (buckets, cell_lat, cell_lon)."""
    from collections import defaultdict
    if not items:
        return {}, 1.0, 1.0
    mean_lat = sum(f.latitude for f in items) / len(items)
    cl = max(cell_km / 111.0, 1e-9)
    co = max(cell_km / (111.0 * max(math.cos(math.radians(mean_lat)), 0.01)), 1e-9)
    buckets: dict = defaultdict(list)
    for i, f in enumerate(items):
        buckets[(int(f.latitude // cl), int(f.longitude // co))].append(i)
    return buckets, cl, co


def _neighbors(f, items, buckets, cl, co, radius_km):
    ci, cj = int(f.latitude // cl), int(f.longitude // co)
    out = []
    for di in (-1, 0, 1):
        for dj in (-1, 0, 1):
            for j in buckets.get((ci + di, cj + dj), ()):
                g = items[j]
                if g is f:
                    continue
                if _haversine_km(f.latitude, f.longitude, g.latitude, g.longitude) <= radius_km:
                    out.append(g)
    return out


def _drop_plant_aggregates(gens, cluster_km=1.0, tol=0.15):
    """Remove the double count between an OSM plant polygon and its unit nodes.

    OSM maps a station as BOTH a ``power=plant`` polygon (carrying the plant
    total in ``plant:output:electricity``) AND the individual ``power=generator``
    unit nodes inside it — counting both doubles the capacity (e.g. Shin-Oita:
    a 2825 MW plant polygon on its 1215+690+920 MW units). Each plant polygon
    and its enclosed units are the SAME plant, so keep only the larger total and
    drop the other; genuine multi-unit plants (units with no overlapping
    polygon) are untouched. Only OSM carries these tags, so it runs per source
    on OSM. Falls back to a sum-based check for sources without power tags."""
    from collections import defaultdict

    def _power(g):
        return (g.raw_tags or {}).get("power", "")

    osm = [g for g in gens if g.source == "osm"]
    plants = [g for g in osm if _power(g) == "plant"]
    units = [g for g in osm if _power(g) == "generator"]
    drop_ids: set = set()

    if plants:
        pbuckets, pcl, pco = _bucket_index(plants, cluster_km)
        units_by_plant: dict = defaultdict(list)
        for u in units:
            ci, cj = int(u.latitude // pcl), int(u.longitude // pco)
            best, bd = None, cluster_km
            for di in (-1, 0, 1):
                for dj in (-1, 0, 1):
                    for j in pbuckets.get((ci + di, cj + dj), ()):
                        d = _haversine_km(u.latitude, u.longitude,
                                          plants[j].latitude, plants[j].longitude)
                        if d <= bd:
                            best, bd = j, d
            if best is not None:
                units_by_plant[best].append(u)
        for pi, p in enumerate(plants):
            us = units_by_plant.get(pi, [])
            if not us:
                continue
            if (p.capacity_mw or 0.0) > 0:
                # The plant polygon's ``plant:output:electricity`` is the
                # authoritative CURRENT output — it reflects what the mapper
                # considers the plant to produce, so it excludes units that are
                # under construction or decommissioning (e.g. Shimane: the
                # polygon is 820 MW = the one operating unit, while the unit
                # nodes list 460+820+1373 MW incl. the retiring #1 and the
                # under-construction #3). Keep the polygon, drop the units.
                for u in us:
                    drop_ids.add(id(u))
            else:
                # Bare polygon (no capacity tag) — the units carry the data.
                drop_ids.add(id(p))

    # Fallback: within a source, drop a feature whose capacity ≈ the sum of its
    # co-located siblings (a plain aggregate not tagged power=plant).
    tagged = {id(g) for g in plants} | {id(g) for g in units}
    by_src = defaultdict(list)
    for g in gens:
        if id(g) not in drop_ids and id(g) not in tagged:
            by_src[g.source].append(g)
    for items in by_src.values():
        buckets, cl, co = _bucket_index(items, cluster_km)
        for a in items:
            ac = a.capacity_mw or 0.0
            if ac <= 0 or id(a) in drop_ids:
                continue
            neigh = [g for g in _neighbors(a, items, buckets, cl, co, cluster_km)
                     if id(g) not in drop_ids]
            if len(neigh) < 2:
                continue
            s = sum(g.capacity_mw or 0.0 for g in neigh)
            if ac >= max((g.capacity_mw or 0.0) for g in neigh) and s > 0 \
                    and abs(ac - s) / max(ac, s) <= tol:
                drop_ids.add(id(a))
    return [g for g in gens if id(g) not in drop_ids]


# Fossil fuels (as _norm_fuel names them) one plant may burn in turn: a
# source that lists a plant converted to gas, or a dual-fuel one, by another
# of them than OSM does is still listing the same plant
_FOSSIL_NORM_FUELS = frozenset({"gas", "oil", "coal"})


def _generator_gap_fill(gens, gap_km, same_fuel=True, cross_fuel_km=0.5):
    """OSM-authoritative generator merge. OSM generators are the source of
    truth and are ALL kept (never merged among themselves, so a real 5×100 MW
    multi-unit plant survives intact). A generator from another source is kept
    ONLY where OSM is silent — no OSM generator (of the same fuel, if
    ``same_fuel``) within ``gap_km``. This drops the cross-source duplicates
    (the same plant listed by OSM and GEM/WRI) while keeping the plants OSM
    genuinely lacks (typically new renewables).

    An OSM generator only *covers* (blocks) another source's generator if it
    carries a real capacity: at least 2 MW, an absolute floor (not a fraction
    of the other's MW, which would double-count plants OSM merely under-tags).
    OSM frequently maps a plant as a bare location marker with no capacity tag
    (e.g. Genkai nuclear at 1 MW while GEM has its true 2×1180 MW); such a
    marker is authoritative on location but not on size, so the capacitated
    GEM/WRI entry is kept instead of being dropped and then filtered out for
    having no MW.

    With ``same_fuel``, an OSM fossil plant (gas, oil, coal) also covers
    another source's fossil plant of another of these fuels within
    ``cross_fuel_km``: GEM lists the units of Puerto Rico's Costa Sur as
    natural gas (85 + 85 + 410 + 410 MW) 100 m from OSM's 990 MW fuel-oil
    plant. Distinct plants of different fuels stand farther apart (the
    Sultana del Este barge, 529 m from San Pedro Vapor)."""
    osm = [g for g in gens if g.source == "osm"]
    if not osm:
        return list(gens)
    buckets, cl, co = _bucket_index(osm, gap_km)
    kept = list(osm)
    for g in gens:
        if g.source == "osm":
            continue
        # An OSM generator must carry a real (non-marker) capacity to be
        # authoritative on this plant's size. OSM tags untagged plants as 0/1 MW
        # (a bare location marker); below this floor it does not cover a
        # capacitated GEM/WRI entry, so the true capacity is kept. Using an
        # ABSOLUTE floor (not a fraction of the other's MW) avoids double-
        # counting when OSM merely under-tags a plant's capacity.
        cap_floor = 2.0
        covered = False
        ci, cj = int(g.latitude // cl), int(g.longitude // co)
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for j in buckets.get((ci + di, cj + dj), ()):
                    o = osm[j]
                    reach = gap_km
                    if same_fuel and _norm_fuel(o.fuel) != _norm_fuel(g.fuel):
                        if not (_norm_fuel(o.fuel) in _FOSSIL_NORM_FUELS
                                and _norm_fuel(g.fuel) in _FOSSIL_NORM_FUELS):
                            continue
                        reach = min(cross_fuel_km, gap_km)
                    if (o.capacity_mw or 0.0) < cap_floor:
                        continue
                    if _haversine_km(g.latitude, g.longitude, o.latitude, o.longitude) <= reach:
                        covered = True
                        break
                if covered:
                    break
            if covered:
                break
        if not covered:
            kept.append(g)
    # NOTE: a cross-source capacity "correction" (overwriting an OSM plant total
    # with the covering GEM/WRI value) was tried and REMOVED: GEM/WRI are
    # unit/phase-level and often incomplete, so a single covering row (e.g. one
    # 167 MW block of the 5040 MW Futtsu station) is NOT a plant total — using
    # it collapsed correct OSM plant capacities. Gross OSM tag errors are caught
    # instead by the plausibility ceiling in _cap_implausible_capacity, which
    # never touches an already-plausible value.
    return kept


def _cap_implausible_capacity(gens, overrides=None):
    """Fallback plausibility guard for generator capacity.

    Caps any generator whose capacity exceeds the world-record ceiling for its
    fuel (:data:`_MAX_PLANT_MW_BY_FUEL`). This catches residual over-counts that
    no GEM/WRI entry was available to cross-check (see :func:`_generator_gap_fill`)
    — e.g. an OSM-only build, or a plant GEM lacks. Runs after the OSM↔GEM
    reconciliation, so any record already corrected against GEM is within bounds
    and untouched. ``overrides`` lets the caller replace a per-fuel ceiling."""
    for g in gens:
        cap = g.capacity_mw or 0.0
        if cap <= 0:
            continue
        ceil = _max_plant_mw(g.fuel, overrides)
        if cap > ceil:
            logger.warning(
                "Generator '%s' (%s): capacity %.0f MW exceeds the plausible "
                "maximum %.0f MW for its fuel — capping (no GEM entry to "
                "cross-check against).",
                g.name or g.osm_id, g.fuel, cap, ceil,
            )
            g.capacity_mw = ceil
    return gens


def deduplicate_features(
    features: list[GridFeature],
    proximity_km: float = 1.0,
    capacity_tolerance: float = 0.20,
    progress: "Callable[[str], None] | None" = None,
    gen_gap_km: float = 2.0,
) -> list[GridFeature]:
    """Remove duplicate features across sources, merging metadata.

    ``progress`` is an optional ``callback(message)`` invoked before each
    per-category pass, so callers can surface a live status as the merge runs.

    Rules:
      - Generators: match by proximity + similar capacity (±tolerance).
        Keep highest-priority source; **fill empty fields from losers**.
      - Lines: prefer OSM (real geometry); GridFinder lines only kept
        where no OSM line covers the same route. Surviving OSM line
        absorbs voltage/capacity/operator from any matching GridFinder
        ghost.
      - Substations & transformers: cross-source proximity merge so a
        substation seen in two fetchers (rare today, but the API is
        ready) gets unified attributes.
      - Other types: returned as-is.
    """
    # Source priority: osm (best location) > gem (newest) > wri (oldest)
    _SRC_PRIO = {"osm": 0, "gem": 1, "wri": 2, "gridfinder": 3}

    def _proximity_dedup(
        items: list[GridFeature],
        prox_km: float,
        capacity_check: bool,
    ) -> list[GridFeature]:
        """Greedy proximity merge for point-like features.

        Spatially bucketed so the cost is ~O(n) instead of O(n^2): each item is
        only compared against others in its own and adjacent grid cells. Without
        this, a dense cluster (e.g. thousands of co-located OSM generators)
        froze the GUI for minutes."""
        import math
        from collections import defaultdict

        n = len(items)
        if n <= 1:
            return list(items)
        items.sort(key=lambda f: _SRC_PRIO.get(f.source, 9))

        # Cell size ~prox_km in both axes (longitude scaled by cos(lat) so a
        # 3x3 neighbourhood is guaranteed to contain every point within prox).
        mean_lat = sum(f.latitude for f in items) / n
        cell_lat = max(prox_km / 111.0, 1e-9)
        cell_lon = max(prox_km / (111.0 * max(math.cos(math.radians(mean_lat)),
                                              0.01)), 1e-9)
        cells = [
            (int(f.latitude // cell_lat), int(f.longitude // cell_lon))
            for f in items
        ]
        buckets: dict[tuple[int, int], list[int]] = defaultdict(list)
        for idx, c in enumerate(cells):
            buckets[c].append(idx)

        kept: list[GridFeature] = []
        used = [False] * n
        for i, a in enumerate(items):
            if used[i]:
                continue
            ci, cj = cells[i]
            for di in (-1, 0, 1):
                for dj in (-1, 0, 1):
                    for j in buckets.get((ci + di, cj + dj), ()):
                        if j <= i or used[j]:
                            continue
                        b = items[j]
                        if _haversine_km(a.latitude, a.longitude,
                                         b.latitude, b.longitude) > prox_km:
                            continue
                        if capacity_check:
                            max_cap = max(a.capacity_mw, b.capacity_mw, 0.001)
                            if (abs(a.capacity_mw - b.capacity_mw) / max_cap
                                    > capacity_tolerance):
                                continue
                        used[j] = True
                        _merge_attrs(a, b)
            kept.append(a)
        return kept

    # Separate by type
    generators = [f for f in features if f.feature_type == "generator"]
    batteries = [f for f in features if f.feature_type == "battery"]
    substations = [f for f in features if f.feature_type == "substation"]
    transformers = [f for f in features if f.feature_type == "transformer"]
    lines = [f for f in features if f.feature_type == "line"]
    others = [f for f in features
              if f.feature_type not in (
                  "generator", "battery", "substation",
                  "transformer", "line",
              )]

    def _emit(items: list, msg: str) -> None:
        # Only announce categories that actually have work, so empty stages
        # don't flash past meaninglessly.
        if progress is not None and items:
            progress(msg)

    _emit(generators, tr("grid_builder.progress_merging_generators",
                         count=len(generators)))
    # OSM-authoritative: drop within-source plant aggregates, then keep every
    # OSM generator and add another source's generator only where OSM has none
    # nearby. Never merges co-located units, so real multi-unit plants survive.
    kept_gens = _cap_implausible_capacity(
        _generator_gap_fill(
            _drop_plant_aggregates(generators), gen_gap_km,
        )
    )
    _emit(batteries, tr("grid_builder.progress_merging_batteries",
                        count=len(batteries)))
    kept_bats = _proximity_dedup(
        batteries, proximity_km, capacity_check=True,
    )
    # For static infrastructure, capacity is rarely populated; rely
    # on proximity alone.
    _emit(substations, tr("grid_builder.progress_merging_substations",
                          count=len(substations)))
    kept_subs = _proximity_dedup(
        substations, proximity_km, capacity_check=False,
    )
    _emit(transformers, tr("grid_builder.progress_merging_transformers",
                           count=len(transformers)))
    kept_trs = _proximity_dedup(
        transformers, proximity_km * 0.5, capacity_check=False,
    )

    # --- Line dedup with cross-source enrichment ---
    _emit(lines, tr("grid_builder.progress_matching_lines", count=len(lines)))
    osm_lines = [l for l in lines if l.source == "osm"]
    gf_lines = [l for l in lines if l.source == "gridfinder"]
    kept_lines: list[GridFeature] = list(osm_lines)

    # Whichever GridFinder line shares endpoints with an OSM line is
    # treated as the same physical asset; its non-empty attrs are
    # merged into the OSM record (e.g. voltage when OSM lacks it).
    for gf in gf_lines:
        merged = False
        for osm_l in osm_lines:
            if _line_endpoints_match(osm_l, gf, proximity_km):
                _merge_attrs(osm_l, gf)
                merged = True
                break
        if not merged:
            kept_lines.append(gf)

    return (
        others + kept_gens + kept_bats + kept_subs + kept_trs + kept_lines
    )


class FetchFinalizeWorker(QThread):
    """Off-thread aggregation of fetched features: polygon clip + dedup + count.

    The OSM/GEM/WRI fetchers already run on their own threads, but the
    post-fetch ``filter_features_by_polygon`` + ``deduplicate_features`` used to
    run on the GUI thread — a hard freeze on country-scale feature sets (these
    receive *no* GIL time slices because they ARE the main thread). This moves
    them off the main thread; the step touches Qt widgets only in the
    ``finished`` callback.
    """

    progress = Signal(str)                     # human-readable stage message
    finished = Signal(object, object, object)  # (features, counts, timings)

    def __init__(self, features: list, polygon: list, parent=None):
        super().__init__(parent)
        self._features = features
        self._polygon = polygon

    def run(self):
        import time as _time

        timings: dict[str, float] = {}
        feats = self._features

        if feats and self._polygon:
            self.progress.emit(tr("grid_builder.progress_clipping",
                                  count=len(feats)))
            t0 = _time.perf_counter()
            before = len(feats)
            feats = filter_features_by_polygon(feats, self._polygon)
            timings["polygon_filter"] = _time.perf_counter() - t0
            logger.info("Polygon filter: %d → %d features", before, len(feats))

        if feats:
            t0 = _time.perf_counter()
            feats = deduplicate_features(
                feats, progress=lambda msg: self.progress.emit(msg))
            timings["deduplicate"] = _time.perf_counter() - t0

        self.progress.emit(tr("grid_builder.progress_summarizing"))
        counts: dict[str, int] = {}
        for f in feats:
            counts[f.feature_type] = counts.get(f.feature_type, 0) + 1

        self.finished.emit(feats, counts, timings)


def _overpass_error_snippet(text: str) -> str:
    """Pull the human-readable message out of an Overpass HTML error page."""
    if not text:
        return ""
    marker = text.find("Error</strong>:")
    if marker != -1:
        start = marker + len("Error</strong>:")
        return " ".join(text[start:start + 200].split())
    return " ".join(text[:160].split())


# =====================================================================
# OSM Fetcher
# =====================================================================


class _OverpassTileTooDense(RuntimeError):
    """A tile persistently hit the server-side [timeout], meaning the query
    covers too large or dense an area to finish in one shot. The caller
    subdivides the tile into quadrants and retries each — a smaller query
    completes under the limit. Distinct from a transient dispatcher/mirror
    error (which is retried at the same size)."""


class OSMGridFetcher(QThread):
    """Fetch power infrastructure from OpenStreetMap via the Overpass API.

    Returns substations, generators, lines, transformers, converters, and
    storage as normalized :class:`GridFeature` objects.
    """

    progress = Signal(int, str)
    finished = Signal(object)      # list[GridFeature]
    error = Signal(str)

    def __init__(
        self,
        bounds: tuple[float, float, float, float],
        min_voltage_kv: float = 66.0,
        min_capacity_mw: float = 1.0,
        element_types: set[str] | None = None,
        parent=None,
        polygon=None,
    ):
        super().__init__(parent)
        self.south, self.west, self.north, self.east = bounds
        # Domain ring(s). Used to skip tiles that fall entirely outside the
        # study region: for an archipelago the bounding box spans huge tracts
        # of open ocean between islands (Japan: 24-45°N × 123-154°E), and
        # querying those empty tiles multiplied the fetch time ~6× and hammered
        # the Overpass servers into 500/502 errors. May be a single ring or a
        # multi-ring (archipelago) domain; ``None`` keeps every tile.
        self._polygon = polygon
        self.min_voltage_kv = min_voltage_kv
        self.min_capacity_mw = min_capacity_mw
        self.element_types = element_types or {
            "substation", "generator", "line", "transformer",
            "storage", "converter",
        }
        # Major roads (for fuel routing) are fetched in a separate best-effort
        # pass, never bundled with the electrical query — see _build_query.
        self._wants_roads = bool(
            {"fuel_entry", "fuel_storage"} & self.element_types
        )
        self._cancelled = False
        # Set by _fetch: how many Overpass tiles failed / were queried. Lets
        # the caller warn on partial coverage instead of treating an
        # incomplete fetch as a clean success.
        self.failed_tile_count = 0
        self.total_tile_count = 0
        # Best-effort road pass: how many road sub-queries failed. Reported
        # separately — missing roads degrade fuel routing but never the grid.
        self.road_query_failures = 0

    def cancel(self):
        self._cancelled = True

    def run(self):
        try:
            features = self._fetch()
            if self._cancelled:
                return
            self.finished.emit(features)
        except Exception as exc:
            logger.exception("OSMGridFetcher error")
            self.error.emit(str(exc))

    # ── Query ────────────────────────────────────────────────────

    def _fetch(self) -> list[GridFeature]:
        import time

        import overpy
        import requests

        self.progress.emit(5, tr("grid_builder.progress_overpass_connecting"))
        api = overpy.Overpass(url=self._OVERPASS_ENDPOINTS[0])
        # Overpass rejects urllib's default User-Agent with HTTP 406, so bypass
        # overpy's urlopen-based transport and POST via requests with an
        # identifying UA; parse_json still does the heavy lifting.
        headers = {
            "User-Agent": (
                "esfex-gridbuilder/1.0 "
                "(+https://github.com/; contact: manuel.sotocalvo@gmail.com)"
            ),
        }

        tiles = self._tile_bboxes()
        n_tiles = len(tiles)
        if n_tiles > 1:
            self.progress.emit(
                10, tr("grid_builder.progress_overpass_tiles", count=n_tiles))

        features: list[GridFeature] = []
        seen_ids: set[str] = set()
        last_tile_error: Exception | None = None
        total_est = n_tiles
        done = 0
        subdivided = 0

        def _quadrants(ts, tw, tn, te):
            mlat = 0.5 * (ts + tn)
            mlon = 0.5 * (tw + te)
            return [
                (ts, tw, mlat, mlon), (ts, mlon, mlat, te),
                (mlat, tw, tn, mlon), (mlat, mlon, tn, te),
            ]

        # Adaptive tile queue. Tiles start at _MAX_TILE_DEG; any tile that
        # persistently times out server-side is split into four quadrants and
        # re-queued (down to _MIN_TILE_DEG), so dense metros subdivide
        # themselves instead of silently returning a fraction of the grid.
        # ``total_est`` grows as tiles subdivide so the progress bar keeps a
        # sensible denominator. Returns the tiles that failed this pass, or
        # None if the fetch was cancelled.
        def _merge_result(result):
            """Merge one tile's parsed elements into ``features``, de-duped by
            osm_id. Called only from the main thread — no lock needed. A way
            straddling a tile boundary comes back from every tile holding it;
            the first copy wins."""
            for node in result.nodes:
                feat = self._process_element(
                    tags=node.tags,
                    lat=float(node.lat), lng=float(node.lon),
                    osm_id=f"node/{node.id}",
                )
                if feat and feat.osm_id not in seen_ids:
                    seen_ids.add(feat.osm_id)
                    features.append(feat)
            for way in result.ways:
                feat = self._process_way(way)
                if feat and feat.osm_id not in seen_ids:
                    seen_ids.add(feat.osm_id)
                    features.append(feat)
            # Multipolygon substations / plants come back as relations with a
            # centroid (``out center``); process them as point features.
            for rel in getattr(result, "relations", []) or []:
                clat = getattr(rel, "center_lat", None)
                clon = getattr(rel, "center_lon", None)
                if clat is None or clon is None:
                    continue
                feat = self._process_element(
                    tags=rel.tags,
                    lat=float(clat), lng=float(clon),
                    osm_id=f"relation/{rel.id}",
                )
                if feat and feat.osm_id not in seen_ids:
                    seen_ids.add(feat.osm_id)
                    features.append(feat)

        def _fetch_one(tile, mirror_offset):
            """Worker: query one tile on a chosen mirror. Never raises — returns
            ``(kind, payload)`` where kind is ok/dense/failed/cancelled.

            Successful (non-empty) tiles are cached to disk so a re-run — the
            common case when a country-scale fetch is partially rate-limited —
            only re-queries the tiles that actually failed, instead of hammering
            the whole region again."""
            ts, tw, tn, te = tile
            cpath = self._tile_cache_path(tile)
            if cpath is not None and cpath.exists():
                try:
                    return ("ok", api.parse_json(cpath.read_bytes()))
                except Exception:
                    pass  # corrupt/partial cache → re-fetch
            query = self._build_query(f"{ts},{tw},{tn},{te}")
            try:
                result, raw = self._post_query(
                    api, headers, query, time, requests, mirror_offset)
            except _OverpassTileTooDense as exc:
                return ("dense", exc)
            except RuntimeError as exc:
                return ("failed", exc)
            if result is None:
                return ("cancelled", None)
            # Cache only non-empty results: an empty tile might be a genuine
            # ocean gap OR a load-shed empty, so don't pin it permanently.
            n_elem = (len(result.nodes) + len(result.ways)
                      + len(getattr(result, "relations", []) or []))
            if cpath is not None and raw and n_elem > 0:
                try:
                    cpath.parent.mkdir(parents=True, exist_ok=True)
                    cpath.write_bytes(raw)
                except Exception:
                    pass
            return ("ok", result)

        def _run_queue(queue):
            # Fetch tiles concurrently, spreading them across the Overpass
            # mirrors (one worker per endpoint) so a whole region isn't fetched
            # one blocking request at a time. Density subdivisions collected in
            # a wave are processed in the next wave. Merging stays on this
            # thread, so ``features``/``seen_ids`` need no lock.
            nonlocal done, subdivided, last_tile_error, total_est
            from concurrent.futures import ThreadPoolExecutor, as_completed
            # Keep concurrency low: 2 in-flight requests spread across mirrors
            # is gentle enough that a country-scale fetch doesn't trip the
            # Overpass per-IP rate limiter into 429/500/502 storms.
            n_workers = min(len(self._OVERPASS_ENDPOINTS), 2)
            pass_failed: list[tuple[float, float, float, float]] = []
            while queue and not self._cancelled:
                wave, queue = queue, []
                with ThreadPoolExecutor(max_workers=n_workers) as ex:
                    futs = {
                        ex.submit(_fetch_one, tile, i % n_workers): tile
                        for i, tile in enumerate(wave)
                    }
                    for fut in as_completed(futs):
                        if self._cancelled:
                            break
                        tile = futs[fut]
                        ts, tw, tn, te = tile
                        kind, payload = fut.result()
                        done += 1
                        base = 15 + int(70 * done / max(total_est, 1))
                        self.progress.emit(
                            min(base, 85),
                            tr("grid_builder.progress_overpass_tile",
                               done=done, total=total_est)
                            if total_est > 1
                            else tr("grid_builder.progress_overpass_query"),
                        )
                        if kind == "ok":
                            _merge_result(payload)
                        elif kind == "dense":
                            # Too much data for one query: split into quadrants
                            # for the next wave, unless already at the floor.
                            if max(tn - ts, te - tw) > self._MIN_TILE_DEG * 1.5:
                                queue.extend(_quadrants(ts, tw, tn, te))
                                total_est += 4
                                subdivided += 1
                                logger.info(
                                    "OSM tile %.2f,%.2f,%.2f,%.2f too dense; "
                                    "subdividing into 4 (%s)",
                                    ts, tw, tn, te, payload,
                                )
                            else:
                                pass_failed.append(tile)
                                last_tile_error = payload
                                logger.warning(
                                    "OSM tile %.2f,%.2f,%.2f,%.2f still times "
                                    "out at the resolution floor: %s",
                                    ts, tw, tn, te, payload,
                                )
                        elif kind == "failed":
                            pass_failed.append(tile)
                            last_tile_error = payload
                            logger.warning(
                                "OSM tile %.2f,%.2f,%.2f,%.2f failed: %s",
                                ts, tw, tn, te, payload,
                            )
                        elif kind == "cancelled":
                            self._cancelled = True
                            break
            if self._cancelled:
                return None
            return pass_failed

        failed = _run_queue(list(tiles))
        if failed is None:
            return []

        # Retry pass: a single tile usually fails to a transient Overpass load
        # spike, not a real gap. Pause to let the server recover, then re-query
        # each failed tile SUBDIVIDED (a smaller query is far more likely to get
        # through under load). Only tiles that fail this second pass are
        # reported as genuinely missing.
        if failed and not self._cancelled:
            self.progress.emit(
                86, tr("grid_builder.progress_overpass_retry", count=len(failed)))
            logger.warning(
                "Retrying %d failed OSM tile(s) after a %ds recovery pause...",
                len(failed), self._RETRY_PAUSE_S,
            )
            time.sleep(self._RETRY_PAUSE_S)
            retry_queue: list[tuple[float, float, float, float]] = []
            for (ts, tw, tn, te) in failed:
                if max(tn - ts, te - tw) > self._MIN_TILE_DEG * 1.5:
                    retry_queue.extend(_quadrants(ts, tw, tn, te))
                    total_est += 4
                else:
                    retry_queue.append((ts, tw, tn, te))
            retried = _run_queue(retry_queue)
            if retried is None:
                return []
            failed = retried

        # Record incompleteness so the caller/UI can warn the user: partial OSM
        # coverage is the difference between a functional network and hundreds
        # of stranded generators, so it must never pass as a clean success.
        failed_tiles = len(failed)
        self.failed_tile_count = failed_tiles
        self.total_tile_count = done

        # If nothing came back at all, surface the error; partial coverage is OK.
        if failed_tiles and not features:
            raise RuntimeError(
                f"All Overpass tile(s) failed; last error: {last_tile_error}"
            )
        if failed_tiles:
            logger.warning(
                "%d OSM tile(s) still failed after retry; returning INCOMPLETE "
                "results (missing infrastructure may leave generators stranded)",
                failed_tiles,
            )
        if subdivided:
            logger.info(
                "%d dense OSM tile(s) were subdivided to fit the Overpass "
                "timeout", subdivided,
            )

        self.progress.emit(90, tr("grid_builder.progress_filtering_voltage",
                                  kv=f"{self.min_voltage_kv:g}"))
        features = self._apply_filters(features)

        # Best-effort fuel-routing roads: a SEPARATE, bounded pass that runs
        # only AFTER the electrical grid is complete, and only over the tiles
        # that actually contain fuel infrastructure. Each is a single
        # short-timeout shot (no retry, no subdivision) under a hard wall-clock
        # budget, so heavy road geometry can never block or dominate the build
        # the way an inline per-tile road query did. Missing roads only degrade
        # fuel routing — never the grid.
        if self._wants_roads and not self._cancelled:
            features = features + self._fetch_fuel_roads(
                tiles, features, api, headers, time, requests)

        if failed_tiles:
            self.progress.emit(
                100, tr("grid_builder.progress_osm_incomplete",
                        count=len(features), failed=failed_tiles))
        else:
            self.progress.emit(100, tr("grid_builder.progress_osm_found",
                                       count=len(features)))
        return features

    # ── Tiling + query helpers ───────────────────────────────────

    # Max degrees of latitude/longitude per Overpass tile. A single query
    # over a very large or dense region (e.g. all of Japan) blows past the
    # server-side [timeout:180]; Overpass then returns HTTP 200 with an empty
    # body and a "runtime error ... timed out" remark, which previously parsed
    # as a silent empty success. Splitting the bbox into tiles keeps each
    # query well under that limit.
    #
    # 1.0deg (~110km) is the starting grid: verified to return the full line
    # set on dense regions (e.g. Kyushu, 1218 power lines) where the old 5deg
    # tile timed out and returned ~2% of the data. Any tile that STILL times
    # out (dense metros like Kanto) is subdivided into quadrants down to
    # _MIN_TILE_DEG, so density is handled adaptively rather than by dropping
    # data silently.
    _MAX_TILE_DEG = 1.0
    _MIN_TILE_DEG = 0.25

    # Seconds to wait before the retry pass, so a transient Overpass load spike
    # (the usual cause of a lone failed tile) has time to clear.
    _RETRY_PAUSE_S = 20

    # Overpass mirrors, tried in rotation across retries. The main instance
    # returns HTTP 400 dispatcher timeouts under heavy load; rotating to a
    # mirror sidesteps a single overloaded server.
    _OVERPASS_ENDPOINTS = (
        "https://overpass-api.de/api/interpreter",
        "https://overpass.kumi.systems/api/interpreter",
        "https://overpass.osm.ch/api/interpreter",
    )

    def _tile_bboxes(self) -> list[tuple[float, float, float, float]]:
        """Split the region into a grid of sub-bboxes no larger than
        ``_MAX_TILE_DEG`` per side. Small regions yield a single tile, so the
        common case is unchanged."""
        import math

        s, w, n, e = self.south, self.west, self.north, self.east
        n_lat = max(1, math.ceil((n - s) / self._MAX_TILE_DEG))
        n_lon = max(1, math.ceil((e - w) / self._MAX_TILE_DEG))
        d_lat = (n - s) / n_lat
        d_lon = (e - w) / n_lon
        tiles: list[tuple[float, float, float, float]] = []
        for i in range(n_lat):
            for j in range(n_lon):
                tiles.append(
                    (
                        s + i * d_lat,
                        w + j * d_lon,
                        s + (i + 1) * d_lat,
                        w + (j + 1) * d_lon,
                    )
                )

        # Drop tiles that don't touch the study domain — for an archipelago the
        # bounding box is mostly open ocean, and querying those empty tiles is
        # what turned a ~2 h fetch into 12 h of Overpass 500/502 errors.
        tiles = self._tiles_in_domain(tiles)
        return tiles

    def _tiles_in_domain(self, tiles):
        """Keep only tiles that intersect the domain polygon (single- or
        multi-ring). Falls back to all tiles if shapely / the polygon is
        unavailable, so a drawn-bbox domain is unaffected."""
        if not self._polygon:
            return tiles
        try:
            from shapely.geometry import MultiPolygon, Polygon, box

            from esfex.visualization.workflows.geo_domain import as_rings
            rings = as_rings(self._polygon)
            if not rings:
                return tiles
            polys = [Polygon([(lng, lat) for (lat, lng) in r]) for r in rings]
            dom = polys[0] if len(polys) == 1 else MultiPolygon(polys)
            if not dom.is_valid:
                dom = dom.buffer(0)
            # tile = (s, w, n, e); shapely box takes (minx, miny, maxx, maxy)
            # in (lng, lat) order.
            kept = [t for t in tiles
                    if box(t[1], t[0], t[3], t[2]).intersects(dom)]
            if kept:
                dropped = len(tiles) - len(kept)
                if dropped:
                    logger.info(
                        "OSM tiling: skipped %d/%d ocean tile(s) outside the "
                        "domain (archipelago bounding box).", dropped, len(tiles))
                return kept
        except Exception as exc:  # never fail the fetch over the optimisation
            logger.debug("tile-in-domain filter skipped: %s", exc)
        return tiles

    def _tile_cache_path(self, tile, roads: bool = False):
        """Disk path for a tile's cached Overpass JSON, keyed by its bbox and
        the requested element types (the query depends on both). ``None`` if a
        cache location can't be resolved. A stale entry (> 30 days) is ignored
        so infrastructure edits eventually flow through. ``roads=True`` keys the
        separate major-road query so it never collides with the power tile."""
        try:
            import hashlib
            import time as _time

            from esfex.paths import OSM_TILE_CACHE_DIR
            ts, tw, tn, te = tile
            et = "roads" if roads else ",".join(sorted(self.element_types))
            h = hashlib.md5(
                f"{ts:.4f}_{tw:.4f}_{tn:.4f}_{te:.4f}|{et}".encode()
            ).hexdigest()[:16]
            prefix = "road" if roads else "tile"
            path = OSM_TILE_CACHE_DIR / f"{prefix}_{ts:.3f}_{tw:.3f}_{h}.json"
            if path.exists() and (_time.time() - path.stat().st_mtime) > 30 * 86400:
                try:
                    path.unlink()
                except Exception:
                    pass
            return path
        except Exception:
            return None

    # Wall-clock ceiling for the whole best-effort road pass. Roads are
    # auxiliary (fuel routing only); they must never dominate a build, so once
    # this budget is spent the pass stops and returns whatever it gathered.
    _ROAD_PASS_BUDGET_S = 240.0
    # Per-request client timeout for a single road tile. Paired with the low
    # server-side [timeout] in the roads_only query, a dense tile fails fast
    # and is skipped instead of blocking.
    _ROAD_REQ_TIMEOUT_S = 45

    def _roads_from_result(self, result) -> list:
        """Extract road GridFeatures from one parsed road query result."""
        feats: list = []
        for way in getattr(result, "ways", []) or []:
            try:
                f = self._process_way(way)
            except Exception:
                continue
            if f is not None and f.feature_type == "road":
                feats.append(f)
        return feats

    def _road_fetch_tile(self, tile, api, headers, requests) -> list:
        """One best-effort major-road query for a single tile.

        Returns a list of road GridFeatures (possibly empty). Never raises,
        never retries, never subdivides: a dense/failed road tile is simply
        skipped (counted in ``road_query_failures``). Serves and populates the
        separate ``roads=True`` tile cache so re-runs don't refetch."""
        ts, tw, tn, te = tile
        cpath = self._tile_cache_path(tile, roads=True)
        if cpath is not None and cpath.exists():
            try:
                return self._roads_from_result(
                    api.parse_json(cpath.read_bytes()))
            except Exception:
                pass  # corrupt cache → refetch
        query = self._build_query(f"{ts},{tw},{tn},{te}", roads_only=True)
        try:
            resp = requests.post(
                self._OVERPASS_ENDPOINTS[0],
                data=query.encode("utf-8"),
                headers=headers,
                timeout=self._ROAD_REQ_TIMEOUT_S,
            )
        except Exception:
            self.road_query_failures += 1
            return []
        sniff = resp.content[:2048] + resp.content[-2048:]
        if (resp.status_code != 200
                or b"runtime error" in sniff or b"timed out" in sniff):
            # Non-200, or a server-side [timeout] on a too-dense road tile —
            # skip it (best-effort), don't burn time subdividing or retrying.
            self.road_query_failures += 1
            return []
        try:
            result = api.parse_json(resp.content)
        except Exception:
            self.road_query_failures += 1
            return []
        if cpath is not None and resp.content:
            try:
                cpath.parent.mkdir(parents=True, exist_ok=True)
                cpath.write_bytes(resp.content)
            except Exception:
                pass
        return self._roads_from_result(result)

    def _fetch_fuel_roads(self, tiles, features, api, headers, time,
                          requests) -> list:
        """Best-effort road pass for fuel routing, run after the grid is built.

        Queries roads ONLY over the tiles that actually contain fuel
        infrastructure (fuel entries/storages) — typically a handful of coastal
        industrial tiles, not the whole country — each as a single short shot,
        under ``_ROAD_PASS_BUDGET_S``. Returns the merged road GridFeatures."""
        fuel = [f for f in features
                if f.feature_type in ("fuel_entry", "fuel_storage")]
        if not fuel:
            return []
        # Tiles containing at least one fuel feature.
        road_tiles: list = []
        for tile in tiles:
            ts, tw, tn, te = tile
            if any(ts <= f.latitude <= tn and tw <= f.longitude <= te
                   for f in fuel):
                road_tiles.append(tile)
        if not road_tiles:
            return []

        self.progress.emit(
            92, tr("grid_builder.progress_roads", count=len(road_tiles)))
        out: list = []
        seen: set = set()
        t0 = time.time()
        for k, tile in enumerate(road_tiles):
            if self._cancelled or (time.time() - t0) > self._ROAD_PASS_BUDGET_S:
                logger.info(
                    "Road pass stopped early (%d/%d tiles) — budget/cancel; "
                    "fuel routing may be partial.", k, len(road_tiles))
                break
            for rf in self._road_fetch_tile(tile, api, headers, requests):
                if rf.osm_id not in seen:
                    seen.add(rf.osm_id)
                    out.append(rf)
            self.progress.emit(
                min(92 + int(6 * (k + 1) / len(road_tiles)), 98),
                tr("grid_builder.progress_roads_tile", done=k + 1,
                   total=len(road_tiles)),
            )
        return out

    def _build_query(self, bbox: str, roads_only: bool = False) -> str:
        """Assemble the Overpass QL query for one bbox tile.

        Only what the builder actually consumes is requested. Point-like
        elements (substations, generators, transformers, …) are used by their
        centroid alone, so they are emitted with ``out center`` — no member
        nodes are fetched. Only power lines/cables (and, for fuel routing,
        major roads) need their full vertex geometry, emitted with
        ``out geom``. This drops the blanket ``>; out skel qt;`` recursion,
        which used to pull every polygon vertex of every substation just to
        average it back into a point — the dominant per-tile cost.

        The major-road query (``roads_only=True``) is fetched in a SEPARATE
        request from the electrical grid. Over a 1° tile it pulls a huge amount
        of road geometry and reliably trips the Overpass dispatcher into HTTP
        500/502; bundling it with the power query would drop substations and
        lines whenever the roads failed, leaving an incomplete grid. Roads are
        auxiliary (fuel-routing only), so they are fetched best-effort and their
        failure never poisons the electrical fetch.
        """
        if roads_only:
            # Only the major arteries used for fuel trucking. Including
            # "secondary" pulls an order of magnitude more road geometry and
            # reliably times out the Overpass dispatcher in dense regions. A low
            # server-side [timeout] makes a too-dense road tile fail fast so the
            # best-effort pass skips it instead of blocking (roads are auxiliary).
            return (
                "[out:json][timeout:25];\n"
                f'(\n  way["highway"~"motorway|trunk|primary"]({bbox});\n)->.ln;\n'
                ".ln out geom;"
            )

        # Point-like features: centroid is all the builder uses.
        pt: list[str] = []
        # Linear features: full geometry is needed (line traces / road routing).
        ln: list[str] = []

        if "substation" in self.element_types:
            pt += [
                f'node["power"="substation"]({bbox});',
                f'way["power"="substation"]({bbox});',
                f'relation["power"="substation"]({bbox});',
            ]
        if "generator" in self.element_types:
            # Utility-scale supply only. Rooftop PV is mapped as vast numbers
            # of power=generator nodes and is discarded downstream anyway
            # (_is_rooftop_solar), so exclude roof-mounted units at the source
            # instead of fetching and dropping them — the single biggest source
            # of unnecessary Overpass volume in densely-mapped regions. The
            # ``!=`` filters still pass any generator lacking the tag, so no
            # real plant or wind turbine is lost. ``power=plant`` is only ever
            # an area (way/relation), so the node variant is dropped.
            _no_roof = '["generator:place"!="roof"]["location"!="roof"]'
            pt += [
                f'node["power"="generator"]{_no_roof}({bbox});',
                f'way["power"="generator"]{_no_roof}({bbox});',
                f'way["power"="plant"]({bbox});',
                f'relation["power"="plant"]({bbox});',
            ]
        if "line" in self.element_types:
            ln += [
                f'way["power"="line"]({bbox});',
                f'way["power"="cable"]({bbox});',
            ]
        if "transformer" in self.element_types:
            # Only voltage-tagged (transmission) transformers. Distribution and
            # pole transformers are mapped as a flood of voltage-less
            # power=transformer nodes; without a voltage they default to a
            # spurious 220/110 unit and inject fake buses at random pole
            # locations (see _create_transformer). Requiring [voltage] both cuts
            # the volume and stops them from corrupting the transmission model —
            # transformers between voltage levels are synthesised at substations
            # regardless, so nothing meaningful is lost.
            pt += [
                f'node["power"="transformer"]["voltage"]({bbox});',
                f'way["power"="transformer"]["voltage"]({bbox});',
            ]
        if "converter" in self.element_types:
            pt += [
                f'node["power"="converter"]({bbox});',
                f'way["power"="converter"]({bbox});',
            ]
        if "storage" in self.element_types:
            pt += [
                f'node["power"="storage"]({bbox});',
                f'way["power"="storage"]({bbox});',
            ]
        if "fuel_entry" in self.element_types:
            pt += [
                f'nwr["industrial"="refinery"]({bbox});',
                f'nwr["industrial"="fuel_depot"]({bbox});',
                f'nwr["industrial"="petroleum_terminal"]({bbox});',
                f'nwr["industrial"="oil"]({bbox});',
                f'nwr["man_made"="oil_terminal"]({bbox});',
                f'nwr["landuse"="port"]["cargo"~"oil|fuel|lpg|lng|liquid_bulk|petroleum"]({bbox});',
                f'nwr["harbour"="yes"]["cargo"~"oil|fuel|lpg|lng|liquid_bulk|petroleum"]({bbox});',
            ]
        if "fuel_storage" in self.element_types:
            pt += [
                f'nwr["man_made"="storage_tank"]["content"~"fuel|oil|gas|diesel|lpg|petroleum"]({bbox});',
                f'nwr["industrial"="tank_farm"]({bbox});',
            ]
        # NOTE: major roads for fuel routing are intentionally NOT queried here.
        # They are fetched in a separate best-effort pass (roads_only=True) so a
        # heavy-road HTTP 500 can never drop the electrical grid for this tile.

        blocks = ["[out:json][timeout:90];"]
        if pt:
            blocks.append("(\n" + "\n".join(f"  {p}" for p in pt) + "\n)->.pt;")
        if ln:
            blocks.append("(\n" + "\n".join(f"  {p}" for p in ln) + "\n)->.ln;")
        if pt:
            blocks.append(".pt out center;")
        if ln:
            blocks.append(".ln out geom;")
        return "\n".join(blocks)

    def _post_query(self, api, headers, query, time, requests, mirror_offset=0):
        """POST one Overpass query with retries, rotating mirrors and backing
        off between attempts.

        ``mirror_offset`` picks the starting mirror so that concurrently-fetched
        tiles spread across the Overpass endpoints instead of hammering one.

        Returns the parsed overpy ``Result``, or ``None`` if cancelled. Raises
        ``RuntimeError`` once retries are exhausted, or ``_OverpassTileTooDense``
        when a tile hits the server-side timeout (so the caller can subdivide
        it). Three Overpass quirks are handled explicitly:

        * A server-side timeout comes back as HTTP 200 with a
          ``"runtime error ... timed out"`` remark — a density signal; bail out
          immediately so the tile is subdivided rather than re-run at size.
        * A zero-element HTTP 200 with NO remark is usually a genuinely empty
          tile, but an overloaded dispatcher sheds load the same way. Re-query
          once on a different mirror before trusting the zero.
        * HTTP 400 covers BOTH genuine QL syntax errors (fatal) and transient
          dispatcher/load timeouts under heavy traffic (retryable). Only a
          body that names a ``parse error``/``static error`` is fatal.
        """
        endpoints = self._OVERPASS_ENDPOINTS
        max_retries = 4
        last_error: Exception | None = None
        empty_hits = 0
        for attempt in range(max_retries + 1):
            if self._cancelled:
                return None, None
            url = endpoints[(attempt + mirror_offset) % len(endpoints)]
            try:
                resp = requests.post(
                    url,
                    data=query.encode("utf-8"),
                    headers=headers,
                    timeout=300,
                )
                if resp.status_code == 200:
                    sniff = resp.content[:2048] + resp.content[-2048:]
                    if b"runtime error" in sniff or b"timed out" in sniff:
                        # A server-side [timeout] means this tile covers too
                        # much data to finish in the server-side [timeout] — a
                        # genuine density signal, not a transient blip (those
                        # come back as 429/504/connection errors, handled
                        # separately). Retrying the same-size query on another
                        # mirror just burns another full timeout, so bail out
                        # immediately with a distinct error and let the caller
                        # subdivide the tile.
                        raise _OverpassTileTooDense(
                            "Overpass server-side timeout "
                            "(tile too large or dense)"
                        )
                    else:
                        result = api.parse_json(resp.content)
                        n_elem = (
                            len(result.nodes) + len(result.ways)
                            + len(getattr(result, "relations", []) or [])
                        )
                        # A 200 with zero elements is usually a genuinely empty
                        # tile (ocean/rural), but an overloaded dispatcher also
                        # sheds load by returning an empty 200 with NO remark —
                        # which the timeout sniff above cannot catch. Trusting
                        # that zero silently deletes real grid over a populated
                        # tile (observed: the same box returned 0 then 1176
                        # features seconds apart). Re-query once on a different
                        # mirror; only accept the zero if a second server
                        # confirms it.
                        if n_elem == 0 and empty_hits < 1 and attempt < max_retries:
                            empty_hits += 1
                            last_error = RuntimeError(
                                "Overpass returned 0 elements (possible "
                                "load-shed empty)"
                            )
                            time.sleep(3.0)
                            continue
                        return result, resp.content
                elif resp.status_code == 400:
                    msg = _overpass_error_snippet(resp.text)
                    low = resp.text.lower()
                    if "static error" in low or "parse error" in low:
                        # Genuine query error (e.g. an out-of-range bbox) —
                        # retrying won't help; fail fast with the message.
                        raise RuntimeError(
                            f"Overpass rejected query (400): {msg}"
                        )
                    # Otherwise a transient dispatcher 400: retry on a mirror.
                    last_error = RuntimeError(f"Overpass busy (400): {msg}")
                elif resp.status_code in (429, 504):
                    # Transient dispatcher/load timeout — retry on a mirror.
                    last_error = RuntimeError(
                        f"Overpass busy ({resp.status_code}): "
                        f"{_overpass_error_snippet(resp.text)}"
                    )
                else:
                    last_error = RuntimeError(
                        f"Overpass HTTP {resp.status_code}: {resp.text[:200]}"
                    )
            except requests.RequestException as exc:
                last_error = exc
            if attempt < max_retries:
                time.sleep(min(10 * (attempt + 1), 45))
        raise RuntimeError(
            f"Unable to get any result from the Overpass API after "
            f"{max_retries + 1} attempts: {last_error}"
        )

    # ── Element processing ───────────────────────────────────────

    def _process_element(
        self,
        tags: dict[str, str],
        lat: float,
        lng: float,
        osm_id: str,
        line_coords: list[tuple[float, float]] | None = None,
    ) -> GridFeature | None:
        """Convert a single OSM element (node or way centroid) to GridFeature."""
        power = tags.get("power", "")
        if not power:
            # Check for fuel infrastructure tags
            return self._process_fuel_element(tags, lat, lng, osm_id)

        name = tags.get("name", "")

        # --- Substation ---
        if power == "substation":
            voltages = _parse_voltage_tag(tags.get("voltage", ""))
            v1 = voltages[0] if voltages else 0.0
            v2 = voltages[1] if len(voltages) > 1 else 0.0
            # No ``voltage`` tag → 0 (unknown); the builder infers it from the
            # connected lines (_propagate_voltage). Reading the level off the
            # ``substation`` role (transmission → 220 kV, ...) put the same
            # fixed numbers on every country — an island's MV station became
            # 220 kV — and, being "known", kept the inference from running.
            freq = _parse_frequency(tags.get("frequency", ""), lat, lng)
            operator = tags.get("operator", "")
            feat_name = name
            if not feat_name and operator:
                feat_name = f"{operator} Substation"
            return GridFeature(
                source="osm",
                feature_type="substation",
                name=feat_name or f"Substation {osm_id}",
                latitude=lat, longitude=lng,
                voltage_kv=v1,
                voltage_kv_secondary=v2,
                frequency_hz=freq,
                operator=operator,
                raw_tags=dict(tags),
                osm_id=osm_id,
            )

        # --- Generator / Plant ---
        if power in ("generator", "plant"):
            src = tags.get("generator:source", tags.get("plant:source", ""))
            fuel, gen_type = _OSM_SOURCE_TO_FUEL.get(
                src.lower().split(";")[0].strip(),
                ("Other", "Non-renewable"),
            )
            # Source missing/unknown → fall back to the (unambiguous) method.
            if fuel == "Other":
                method = tags.get("generator:method",
                                  tags.get("plant:method", ""))
                fuel, gen_type = _OSM_METHOD_TO_FUEL.get(
                    method.lower().split(";")[0].strip(),
                    (fuel, gen_type),
                )
            # Try multiple capacity tags in priority order
            capacity_mw = 0.0
            for cap_tag in (
                "generator:output:electricity",
                "plant:output:electricity",
                "capacity",
                "power_rating",
            ):
                cap_raw = tags.get(cap_tag, "")
                if cap_raw:
                    capacity_mw = _parse_capacity_tag(cap_raw)
                    if capacity_mw > 0:
                        break
            # Operator / owner
            operator = tags.get("operator", tags.get("owner", ""))
            # Commissioning date
            comm_year = _parse_year_tag(tags.get(
                "start_date", tags.get("commissioning_date", ""),
            ))
            # Technology / method hints (OSM uses generator:method,
            # plant:method, generator:type for steam/ICE/CCGT info)
            osm_method = tags.get(
                "generator:method", tags.get("plant:method", ""),
            )
            osm_tech = tags.get(
                "generator:type", tags.get("plant:type", ""),
            )
            # Refine using technology + capacity + age
            fuel, gen_type = _refine_fuel(
                fuel, gen_type,
                technology=osm_tech,
                method=osm_method,
                fuels_detail=src,
                capacity_mw=capacity_mw,
                commissioning_year=comm_year,
            )
            # Enrich name: use operator if name is generic
            feat_name = name
            if not feat_name or feat_name.startswith("Generator"):
                if operator:
                    feat_name = f"{operator} {fuel} Plant"
            return GridFeature(
                source="osm",
                feature_type="generator",
                name=feat_name or f"Generator {osm_id}",
                latitude=lat, longitude=lng,
                capacity_mw=capacity_mw,
                fuel=fuel,
                gen_type=gen_type,
                operator=operator,
                commissioning_year=comm_year,
                raw_tags=dict(tags),
                osm_id=osm_id,
            )

        # --- Line / Cable ---
        if power in ("line", "cable"):
            voltages = _parse_voltage_tag(tags.get("voltage", ""))
            v = voltages[0] if voltages else 0.0
            freq = _parse_frequency(tags.get("frequency", ""), lat, lng)
            current_type = "DC" if "dc" in tags.get("line", "").lower() else "AC"
            # Number of circuits. Prefer OSM's explicit ``circuits`` tag.
            # Otherwise derive it from ``cables`` (physical conductors): a
            # 3-phase AC circuit uses 3 cables, a DC bipole 2 — so cables=3→1
            # circuit, 6→2, etc. Reading ``cables`` directly as the circuit
            # count tripled the thermal capacity of every single-circuit line.
            num_circuits = 1
            circ_tag = tags.get("circuits", "")
            if circ_tag:
                try:
                    num_circuits = max(1, int(circ_tag.split(";")[0].strip()))
                except ValueError:
                    num_circuits = 1
            elif tags.get("cables", ""):
                try:
                    cables = int(tags["cables"].split(";")[0].strip())
                    per_circuit = 2 if current_type == "DC" else 3
                    num_circuits = max(1, round(cables / per_circuit))
                except ValueError:
                    num_circuits = 1
            # Try to extract explicit capacity from OSM tags
            cap_mw = 0.0
            for cap_tag in ("capacity", "rating"):
                cap_raw = tags.get(cap_tag, "")
                if cap_raw:
                    cap_mw = _parse_capacity_tag(cap_raw)
                    if cap_mw > 0:
                        break
            operator = tags.get("operator", "")
            feat_name = name or (f"{operator} Line" if operator else f"Line {osm_id}")
            return GridFeature(
                source="osm",
                feature_type="line",
                name=feat_name,
                latitude=lat, longitude=lng,
                voltage_kv=v,
                capacity_mw=cap_mw,
                frequency_hz=freq,
                current_type=current_type,
                num_circuits=num_circuits,
                operator=operator,
                line_coords=line_coords or [],
                raw_tags=dict(tags),
                osm_id=osm_id,
            )

        # --- Transformer ---
        if power == "transformer":
            voltages = _parse_voltage_tag(tags.get("voltage", ""))
            # Unknown sides stay 0 for the builder to infer; a fixed 220/110
            # gave a 34.5 kV unit a 110 kV secondary above its primary.
            v1 = voltages[0] if voltages else 0.0
            v2 = voltages[1] if len(voltages) > 1 else 0.0
            cap_raw = tags.get("rating", tags.get("transformer:output", ""))
            capacity = _parse_capacity_tag(cap_raw)
            operator = tags.get("operator", "")
            feat_name = name
            if not feat_name and operator:
                feat_name = f"{operator} Transformer"
            return GridFeature(
                source="osm",
                feature_type="transformer",
                name=feat_name or f"Transformer {osm_id}",
                latitude=lat, longitude=lng,
                voltage_kv=v1,
                voltage_kv_secondary=v2,
                capacity_mw=capacity if capacity > 0 else 100.0,
                operator=operator,
                raw_tags=dict(tags),
                osm_id=osm_id,
            )

        # --- Converter ---
        if power == "converter":
            voltages = _parse_voltage_tag(tags.get("voltage", ""))
            v = voltages[0] if voltages else 0.0       # unknown: inferred later
            cap_raw = tags.get("rating", "")
            capacity = _parse_capacity_tag(cap_raw)
            operator = tags.get("operator", "")
            return GridFeature(
                source="osm",
                feature_type="converter",
                name=name or (f"{operator} Converter" if operator else f"Converter {osm_id}"),
                latitude=lat, longitude=lng,
                voltage_kv=v,
                capacity_mw=capacity if capacity > 0 else 100.0,
                current_type="AC_DC",
                operator=operator,
                raw_tags=dict(tags),
                osm_id=osm_id,
            )

        # --- Storage ---
        if power == "storage":
            cap_raw = tags.get("storage:output:electricity", "")
            capacity = _parse_capacity_tag(cap_raw)
            # Try alternative capacity tags
            if capacity == 0:
                for alt_tag in ("capacity", "rating", "power_rating"):
                    alt_raw = tags.get(alt_tag, "")
                    if alt_raw:
                        capacity = _parse_capacity_tag(alt_raw)
                        if capacity > 0:
                            break
            # Energy capacity (MWh)
            energy_mwh = 0.0
            for e_tag in ("storage:capacity:energy", "capacity:energy",
                          "battery:capacity"):
                e_raw = tags.get(e_tag, "")
                if e_raw:
                    energy_mwh = _parse_energy_tag(e_raw)
                    if energy_mwh > 0:
                        break
            operator = tags.get("operator", "")
            return GridFeature(
                source="osm",
                feature_type="battery",
                name=name or (f"{operator} Storage" if operator else f"Storage {osm_id}"),
                latitude=lat, longitude=lng,
                capacity_mw=capacity,
                energy_mwh=energy_mwh,
                fuel="None",
                gen_type="Storage",
                operator=operator,
                raw_tags=dict(tags),
                osm_id=osm_id,
            )

        return None

    def _process_way(self, way) -> GridFeature | None:
        """Process an OSM way — extract geometry for lines, centroid for areas."""
        tags = way.tags
        power = tags.get("power", "")
        highway = tags.get("highway", "")
        industrial = tags.get("industrial", "")
        man_made = tags.get("man_made", "")
        landuse = tags.get("landuse", "")

        has_relevant_tag = (
            power
            or industrial in ("refinery", "fuel_depot", "tank_farm",
                              "petroleum_terminal", "oil")
            or man_made in ("storage_tank", "oil_terminal")
            or (landuse == "port" and _is_fuel_cargo(tags.get("cargo", "")))
            or (tags.get("harbour") == "yes"
                and _is_fuel_cargo(tags.get("cargo", "")))
            or highway in ("motorway", "trunk", "primary", "secondary")
        )
        if not has_relevant_tag:
            return None

        # Resolve coordinates from whichever output form Overpass returned:
        #   out geom   -> attributes['geometry'] (full vertex list; power lines)
        #   out center -> center_lat/lon (single centroid; point features)
        #   >; (legacy) -> resolved way.nodes
        coords: list[tuple[float, float]] = []
        geom = (getattr(way, "attributes", None) or {}).get("geometry")
        if geom:
            for g in geom:
                try:
                    coords.append((float(g["lat"]), float(g["lon"])))
                except (KeyError, TypeError, ValueError):
                    continue
        elif getattr(way, "center_lat", None) is not None:
            coords.append((float(way.center_lat), float(way.center_lon)))
        else:
            try:
                for node in way.get_nodes(resolve_missing=False):
                    coords.append((float(node.lat), float(node.lon)))
            except Exception:
                pass

        if not coords:
            return None

        return self._build_feature(tags, coords, f"way/{way.id}")

    def _build_feature(
        self,
        tags: dict[str, str],
        coords: list[tuple[float, float]],
        osm_id: str,
    ) -> GridFeature | None:
        """Build a GridFeature from resolved tags + geometry vertices.

        ``coords`` is the ordered list of ``(lat, lng)`` vertices (a single
        pair for a point/centroid, the full trace for a line). Shared by the
        Overpass way path (:meth:`_process_way`) and the Geofabrik/PBF path so
        both go through identical classification and geometry handling."""
        if not coords:
            return None
        power = tags.get("power", "")
        highway = tags.get("highway", "")
        lat = sum(c[0] for c in coords) / len(coords)
        lng = sum(c[1] for c in coords) / len(coords)

        # Road → special handling (line_coords for graph, include=False)
        if highway in ("motorway", "trunk", "primary", "secondary"):
            return GridFeature(
                source="osm", feature_type="road",
                name=tags.get("name", tags.get("ref", "")),
                latitude=lat, longitude=lng,
                line_coords=coords,
                include=False,  # Not shown in review or built
                raw_tags=dict(tags), osm_id=osm_id,
            )

        line_coords = coords if power in ("line", "cable") else None

        if power:
            return self._process_element(
                tags=tags, lat=lat, lng=lng,
                osm_id=osm_id, line_coords=line_coords,
            )

        # Non-power geometry (fuel infrastructure area)
        return self._process_fuel_element(tags, lat, lng, osm_id)

    def _process_fuel_element(
        self,
        tags: dict[str, str],
        lat: float,
        lng: float,
        osm_id: str,
    ) -> GridFeature | None:
        """Process non-power elements: fuel infrastructure."""
        name = tags.get("name", "")
        industrial = tags.get("industrial", "")
        man_made = tags.get("man_made", "")
        landuse = tags.get("landuse", "")

        # Fuel entry points: refineries, depots, terminals, oil facilities
        if industrial in ("refinery", "fuel_depot", "petroleum_terminal", "oil"):
            fuel = _detect_fuel_from_tags(tags)
            if not fuel and industrial == "refinery":
                fuel = "Diesel"
            return GridFeature(
                source="osm", feature_type="fuel_entry",
                name=name or f"Fuel Entry {osm_id}",
                latitude=lat, longitude=lng,
                fuel=fuel or "Diesel",
                raw_tags=dict(tags), osm_id=osm_id,
            )

        if man_made == "oil_terminal":
            fuel = _detect_fuel_from_tags(tags) or "Diesel"
            return GridFeature(
                source="osm", feature_type="fuel_entry",
                name=name or f"Oil Terminal {osm_id}",
                latitude=lat, longitude=lng,
                fuel=fuel,
                raw_tags=dict(tags), osm_id=osm_id,
            )

        # Ports/harbours: only accept if cargo tag confirms fuel-related goods
        if landuse == "port" and _is_fuel_cargo(tags.get("cargo", "")):
            fuel = _detect_fuel_from_tags(tags)
            if not fuel:
                fuel = _fuel_from_cargo(tags.get("cargo", ""))
            return GridFeature(
                source="osm", feature_type="fuel_entry",
                name=name or f"Fuel Port {osm_id}",
                latitude=lat, longitude=lng,
                fuel=fuel,
                raw_tags=dict(tags), osm_id=osm_id,
            )

        if tags.get("harbour") == "yes" and _is_fuel_cargo(tags.get("cargo", "")):
            fuel = _detect_fuel_from_tags(tags)
            if not fuel:
                fuel = _fuel_from_cargo(tags.get("cargo", ""))
            return GridFeature(
                source="osm", feature_type="fuel_entry",
                name=name or f"Fuel Harbour {osm_id}",
                latitude=lat, longitude=lng,
                fuel=fuel,
                raw_tags=dict(tags), osm_id=osm_id,
            )

        # Fuel storage: storage tanks, tank farms
        if man_made == "storage_tank" or industrial == "tank_farm":
            content = tags.get("content", "").lower()
            if any(k in content for k in ("fuel", "oil", "gas", "diesel", "lpg", "petroleum")) or industrial == "tank_farm":
                fuel = _detect_fuel_from_tags(tags)
                return GridFeature(
                    source="osm", feature_type="fuel_storage",
                    name=name or f"Fuel Storage {osm_id}",
                    latitude=lat, longitude=lng,
                    fuel=fuel,
                    raw_tags=dict(tags), osm_id=osm_id,
                )

        return None

    # ── Filters ──────────────────────────────────────────────────

    # Hard ceiling on features handed to the GUI. Dense countries (e.g. Japan)
    # map hundreds of thousands of rooftop PV panels; even after dropping them,
    # cap the rest so the single-threaded GUI/dedup never chokes.
    _MAX_GUI_FEATURES = 25000

    @staticmethod
    def _is_rooftop_solar(f: GridFeature) -> bool:
        """A ``power=generator`` point tagged solar with no usable capacity is
        a rooftop PV install — irrelevant to a transmission model and mapped in
        the hundreds of thousands across dense countries. Utility solar
        (``power=plant`` or capacity-tagged) is kept."""
        tags = getattr(f, "raw_tags", None) or {}
        if tags.get("power") == "plant":
            return False
        src = (tags.get("generator:source")
               or tags.get("plant:source")
               or f.fuel or "").lower()
        if "solar" not in src:
            return False
        return not (f.capacity_mw and f.capacity_mw > 0)

    def _apply_filters(self, features: list[GridFeature]) -> list[GridFeature]:
        """Apply voltage/capacity filters, drop rooftop PV, and cap the total.

        ``voltage_levels`` keeps what the voltage floor leaves out, per level
        (:func:`voltage_level_summary`).
        """
        self.voltage_levels = voltage_level_summary(features, self.min_voltage_kv)
        filtered: list[GridFeature] = []
        for f in features:
            # Voltage filter: applies to substations, lines, transformers
            if f.feature_type in ("substation", "line", "transformer"):
                if f.voltage_kv > 0 and f.voltage_kv < self.min_voltage_kv:
                    continue
                # A substation without a voltage tag is kept even when OSM
                # calls it "distribution": that tag is no voltage (Jamaica: 11
                # JPS 69 and 138 kV substations carry it). The build gives it
                # the voltage of its lines and drops it below the floor. A
                # "minor_distribution" one is a pole-mounted transformer.
                if (f.feature_type == "substation" and f.voltage_kv <= 0
                        and self.min_voltage_kv > _MV_CEILING_KV
                        and (f.raw_tags or {}).get("substation") == "minor_distribution"):
                    continue
            # Capacity filter + rooftop-PV drop: applies to generators
            if f.feature_type == "generator":
                if self._is_rooftop_solar(f):
                    continue
                if f.capacity_mw > 0 and f.capacity_mw < self.min_capacity_mw:
                    continue
            filtered.append(f)
        return self._cap_features(filtered)

    def _cap_features(self, features: list[GridFeature]) -> list[GridFeature]:
        """Keep all network infrastructure; if the total still exceeds
        ``_MAX_GUI_FEATURES``, keep only the largest generators so the GUI
        stays responsive. Logs what was dropped instead of silently truncating."""
        if len(features) <= self._MAX_GUI_FEATURES:
            return features
        infra = [f for f in features if f.feature_type != "generator"]
        gens = [f for f in features if f.feature_type == "generator"]
        budget = max(0, self._MAX_GUI_FEATURES - len(infra))
        gens.sort(key=lambda g: g.capacity_mw, reverse=True)
        kept = infra + gens[:budget]
        logger.warning(
            "OSM features capped %d -> %d (dropped %d low-priority generators; "
            "raise min_voltage/min_capacity or select a smaller region)",
            len(features), len(kept), len(features) - len(kept),
        )
        return kept


def _parse_frequency(raw: str, lat: float = 0.0, lng: float = 0.0) -> float:
    """Parse OSM frequency tag.

    Returns Hz from the OSM tag if present and valid; otherwise infers
    from the (lat, lng) using the global 50/60 Hz map. Hard fallback
    is 50 Hz (the world default).
    """
    def _from_geography() -> float:
        try:
            from esfex.visualization.workflows.grid_mapping_quality import (
                infer_frequency_hz,
            )
            return infer_frequency_hz(lat, lng)
        except Exception:
            return 50.0

    if not raw:
        return _from_geography()
    try:
        v = float(raw.split(";")[0].strip())
        return v if v > 0 else _from_geography()
    except ValueError:
        return _from_geography()


def _http_get_with_retry(
    url: str,
    *,
    timeout: int = 60,
    max_retries: int = 3,
    backoff_base: float = 2.0,
    headers: dict | None = None,
    params: dict | None = None,
    cancelled_cb=None,
):
    """GET *url* with exponential backoff on transient errors.

    Retries on connection resets, SSL handshake failures, timeouts and
    5xx responses. Returns the final ``requests.Response`` (status 200)
    or raises the last exception. ``params`` are passed as the query string.
    """
    import time
    import requests

    hdrs = {
        "User-Agent": (
            "esfex-gridbuilder/1.0 "
            "(+https://github.com/; contact: manuel.sotocalvo@gmail.com)"
        ),
    }
    if headers:
        hdrs.update(headers)

    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        if cancelled_cb is not None and cancelled_cb():
            raise RuntimeError("cancelled")
        try:
            resp = requests.get(url, timeout=timeout, headers=hdrs, params=params)
            if resp.status_code == 200:
                return resp
            if 500 <= resp.status_code < 600:
                last_exc = RuntimeError(
                    f"HTTP {resp.status_code} from {url}"
                )
            else:
                resp.raise_for_status()
                return resp
        except (requests.ConnectionError, requests.Timeout) as exc:
            last_exc = exc
            logger.warning(
                "GET %s attempt %d/%d failed: %s",
                url, attempt + 1, max_retries + 1, exc,
            )
        if attempt < max_retries:
            wait = backoff_base ** attempt
            time.sleep(wait)
    raise RuntimeError(
        f"Failed to download {url} after {max_retries + 1} attempts: "
        f"{last_exc}"
    )


# =====================================================================
# WRI Global Power Plant Database Fetcher
# =====================================================================


class WRIGridFetcher(QThread):
    """Fetch power plants from the WRI Global Power Plant Database.

    Downloads the CSV from GitHub and filters by bounding box.
    """

    progress = Signal(int, str)
    finished = Signal(object)      # list[GridFeature]
    error = Signal(str)

    _CSV_URL = (
        "https://raw.githubusercontent.com/wri/global-power-plant-database"
        "/master/output_database/global_power_plant_database.csv"
    )

    def __init__(
        self,
        bounds: tuple[float, float, float, float],
        min_capacity_mw: float = 1.0,
        parent=None,
    ):
        super().__init__(parent)
        self.south, self.west, self.north, self.east = bounds
        self.min_capacity_mw = min_capacity_mw
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def run(self):
        try:
            features = self._fetch()
            if self._cancelled:
                return
            self.finished.emit(features)
        except Exception as exc:
            logger.exception("WRIGridFetcher error")
            self.error.emit(str(exc))

    def _fetch(self) -> list[GridFeature]:
        import pandas as pd

        self.progress.emit(10, tr("grid_builder.progress_wri_download"))
        resp = _http_get_with_retry(
            self._CSV_URL, timeout=60,
            cancelled_cb=lambda: self._cancelled,
        )

        if self._cancelled:
            return []

        self.progress.emit(40, tr("grid_builder.progress_parsing_csv"))
        df = pd.read_csv(io.StringIO(resp.text), low_memory=False)

        # Filter by bbox
        mask = (
            (df["latitude"] >= self.south)
            & (df["latitude"] <= self.north)
            & (df["longitude"] >= self.west)
            & (df["longitude"] <= self.east)
        )
        df = df[mask]

        if self._cancelled:
            return []

        self.progress.emit(60, tr("grid_builder.progress_wri_processing",
                                  count=len(df)))

        # Capacity filter
        if "capacity_mw" in df.columns:
            df = df[df["capacity_mw"] >= self.min_capacity_mw]

        features: list[GridFeature] = []
        for _, row in df.iterrows():
            if self._cancelled:
                return []
            primary_fuel = str(row.get("primary_fuel", "Other"))
            fuel, gen_type = _WRI_FUEL_MAP.get(
                primary_fuel, ("Other", "Non-renewable")
            )
            # WRI lacks a Technology column, but other_fuel{1..3} carries
            # secondary fuel hints we can feed into refinement together
            # with capacity / age.
            other_fuels = " ".join(
                str(row.get(c, "")) for c in
                ("other_fuel1", "other_fuel2", "other_fuel3")
            ).lower()
            # Storage detection
            ftype = "battery" if gen_type == "Storage" else "generator"

            name = str(row.get("name", ""))
            cap = float(row.get("capacity_mw", 0.0))
            owner = str(row.get("owner", ""))
            if owner == "nan":
                owner = ""
            # Parse commissioning year
            comm_year_raw = row.get("commissioning_year", "")
            comm_year = 0
            try:
                cy = float(comm_year_raw)
                if 1900 <= cy <= 2100:
                    comm_year = int(cy)
            except (ValueError, TypeError):
                pass
            # Refine using secondary fuel hints + capacity + age
            fuel, gen_type = _refine_fuel(
                fuel, gen_type,
                fuels_detail=f"{primary_fuel} {other_fuels}",
                capacity_mw=cap,
                commissioning_year=comm_year,
            )
            # Enrich name with owner if unnamed
            feat_name = name
            if (not feat_name or feat_name == "nan") and owner:
                feat_name = f"{owner} {fuel} Plant"

            features.append(GridFeature(
                source="wri",
                feature_type=ftype,
                name=feat_name or f"WRI Plant {row.get('gppd_idnr', '')}",
                latitude=float(row["latitude"]),
                longitude=float(row["longitude"]),
                capacity_mw=cap,
                fuel=fuel,
                gen_type=gen_type,
                operator=owner,
                commissioning_year=comm_year,
                raw_tags={
                    "gppd_idnr": str(row.get("gppd_idnr", "")),
                    "country": str(row.get("country_long", "")),
                    "primary_fuel": primary_fuel,
                    "owner": owner,
                    "commissioning_year": str(comm_year) if comm_year else "",
                },
            ))

        self.progress.emit(100, tr("grid_builder.progress_wri_found",
                                   count=len(features)))
        return features


# =====================================================================
# GEM Global Power Plant Fetcher
# =====================================================================

# GEM "Status" values to keep: only the fleet that physically exists and
# operates today. announced / pre-construction / construction plants are not
# built yet; cancelled / shelved never will be; retired / mothballed are not
# generating. Excluding them stops phantom capacity (e.g. the 1 GW Ishikari
# offshore wind still under construction) inflating the built network. A blank
# / unknown status is kept, to avoid over-filtering sparse rows.
_GEM_KEEP_STATUS: frozenset = frozenset({"operating"})


def _gem_status(value) -> str:
    """Normalised GEM status: lower-case, '' for blank / missing (NaN)."""
    if value is None or (isinstance(value, float) and value != value):
        return ""
    st = str(value).strip().lower()
    return "" if st in ("nan", "none") else st


def _gem_status_kept(value) -> bool:
    """Operating plants and rows with a blank status are kept."""
    st = _gem_status(value)
    return not st or st in _GEM_KEEP_STATUS


_GEM_TYPE_TO_FUEL: dict[str, tuple[str, str]] = {
    # (ESFEX fuel, gen_type)  —  keyed by GEM "Type" column (lowercase)
    "coal": ("Coal", "Non-renewable"),
    "oil/gas": ("Natural Gas", "Non-renewable"),
    "nuclear": ("Nuclear", "Non-renewable"),
    "hydropower": ("Water", "Renewable"),
    "wind": ("Wind", "Renewable"),
    "solar": ("Solar", "Renewable"),
    "geothermal": ("Geothermal", "Renewable"),
    "bioenergy": ("Biomass", "Renewable"),
}


class GEMGridFetcher(QThread):
    """Fetch power plants from the GEM Global Integrated Power database.

    Downloads the Feb 2025 Excel file from GitHub (open-energy-transition/
    gem_per_country) and filters by bounding box.  More recent than WRI
    (2021) with similar global coverage.
    """

    progress = Signal(int, str)
    finished = Signal(object)      # list[GridFeature]
    error = Signal(str)

    _XLSX_URL = (
        "https://open-energy-transition.github.io/"
        "global_energy_monitor_power_tracker/"
        "Global-Integrated-Power-February-2025-update-II.xlsx"
    )
    _SHEET_NAME = "Power facilities"

    def __init__(
        self,
        bounds: tuple[float, float, float, float],
        min_capacity_mw: float = 1.0,
        parent=None,
    ):
        super().__init__(parent)
        self.south, self.west, self.north, self.east = bounds
        self.min_capacity_mw = min_capacity_mw
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def run(self):
        try:
            features = self._fetch()
            if self._cancelled:
                return
            self.finished.emit(features)
        except Exception as exc:
            logger.exception("GEMGridFetcher error")
            self.error.emit(str(exc))

    def _fetch(self) -> list[GridFeature]:
        import pandas as pd

        self.progress.emit(10, tr("grid_builder.progress_gem_download"))
        resp = _http_get_with_retry(
            self._XLSX_URL, timeout=180,
            cancelled_cb=lambda: self._cancelled,
        )

        if self._cancelled:
            return []

        self.progress.emit(40, tr("grid_builder.progress_parsing_excel"))
        df = pd.read_excel(
            io.BytesIO(resp.content),
            engine="openpyxl",
            sheet_name=self._SHEET_NAME,
        )

        if self._cancelled:
            return []

        # Status is filtered per row below (operating + blank kept, the
        # rest counted as skipped), not here: an earlier filter dropped the
        # blank-status rows the per-row check means to keep.

        # --- Coordinates ---
        df = df.dropna(subset=["Latitude", "Longitude"])

        # Filter by bounding box
        mask = (
            (df["Latitude"] >= self.south)
            & (df["Latitude"] <= self.north)
            & (df["Longitude"] >= self.west)
            & (df["Longitude"] <= self.east)
        )
        df = df[mask]

        if self._cancelled:
            return []

        self.progress.emit(60, tr("grid_builder.progress_gem_processing",
                                  count=len(df)))

        # Capacity filter
        if "Capacity (MW)" in df.columns:
            df["Capacity (MW)"] = pd.to_numeric(
                df["Capacity (MW)"], errors="coerce",
            ).fillna(0)
            df = df[df["Capacity (MW)"] >= self.min_capacity_mw]

        features: list[GridFeature] = []
        skipped_status = 0
        for _, row in df.iterrows():
            if self._cancelled:
                return []

            # Keep only the operating fleet (see _GEM_KEEP_STATUS). A blank
            # status is kept; anything else that isn't "operating" is skipped.
            if not _gem_status_kept(row.get("Status")):
                skipped_status += 1
                continue

            gem_type = str(row.get("Type", "")).lower().strip()
            fuel, gen_type = _GEM_TYPE_TO_FUEL.get(
                gem_type, ("Other", "Non-renewable"),
            )

            name = str(row.get("Plant / Project name", ""))
            cap = float(row.get("Capacity (MW)", 0.0))
            lat = float(row["Latitude"])
            lng = float(row["Longitude"])

            raw_tags: dict[str, str] = {"gem_type": gem_type}
            status = _gem_status(row.get("Status"))
            if status:
                raw_tags["status"] = status
            country = str(row.get("Country/area", ""))
            if country:
                raw_tags["country"] = country

            # Extract owner/operator
            owner = ""
            for owner_col in ("Owner", "Parent company"):
                val = str(row.get(owner_col, ""))
                if val and val != "nan":
                    owner = val
                    raw_tags["owner"] = val
                    break

            # Commissioning year
            comm_year = 0
            for date_col in (
                "Commercial operation date",
                "Operating year",
                "Year of completion",
            ):
                val = row.get(date_col, "")
                if val is not None and str(val) != "nan":
                    comm_year = _parse_year_tag(str(val))
                    if comm_year:
                        raw_tags["commissioning_year"] = str(comm_year)
                        break

            # Technology sub-type (e.g. "CCGT", "Onshore", "Offshore")
            tech_str = ""
            for tech_col in ("Technology(ies)", "Technology", "Subtype"):
                val = str(row.get(tech_col, ""))
                if val and val != "nan":
                    tech_str = val
                    raw_tags["technology"] = val
                    break

            # Refine fuel for oil/gas split — first pick the broad
            # bucket from Fuel(s), then let _refine_fuel apply the
            # technology-aware split (CCGT vs ST, ICE vs steam).
            fuel_detail = str(row.get("Fuel(s)", "")).lower()
            if gem_type == "oil/gas":
                if "oil" in fuel_detail or "diesel" in fuel_detail:
                    fuel = "Diesel"
                elif "gas" in fuel_detail:
                    fuel = "Natural Gas"
                elif "coal" in fuel_detail:
                    fuel = "Coal"
            fuel, gen_type = _refine_fuel(
                fuel, gen_type,
                technology=tech_str,
                fuels_detail=fuel_detail,
                capacity_mw=cap,
                commissioning_year=comm_year,
            )

            feat_name = name
            if (not feat_name or feat_name == "nan") and owner:
                feat_name = f"{owner} {fuel} Plant"

            features.append(GridFeature(
                source="gem",
                feature_type="generator",
                name=feat_name or "GEM Plant",
                latitude=lat,
                longitude=lng,
                capacity_mw=cap,
                fuel=fuel,
                gen_type=gen_type,
                operator=owner,
                commissioning_year=comm_year,
                technology=tech_str,
                raw_tags=raw_tags,
            ))

        if skipped_status:
            done_msg = tr("grid_builder.progress_gem_found_skipped",
                          count=len(features), skipped=skipped_status)
        else:
            done_msg = tr("grid_builder.progress_gem_found",
                          count=len(features))
        self.progress.emit(100, done_msg)
        return features


# =====================================================================
# GridFinder Fetcher
# =====================================================================


class GridFinderFetcher(QThread):
    """Fetch predicted grid line routes from the GridFinder dataset.

    Downloads GeoJSON from Zenodo and clips to bounding box.
    """

    progress = Signal(int, str)
    finished = Signal(object)      # list[GridFeature]
    error = Signal(str)

    # GridFinder as an ArcGIS Feature Service (ESMAP / energydata.info) — lets us
    # query by bounding box instead of downloading the 724 MB global grid.gpkg.
    # The layer has only `source` metadata (openstreetmap | gridfinder); we keep
    # only the ML-predicted ("gridfinder") lines, since OSM lines already come
    # from our own Overpass fetch. Voltage/capacity are derived downstream by the
    # builder's Phase-4 metadata inference (voltage from the buses each line
    # connects, capacity + impedance from that voltage and the route length).
    _FEATURE_SERVER = (
        "https://services.arcgis.com/iQ1dY19aHwbSDYIF/arcgis/rest/services/"
        "grid_data/FeatureServer/0/query"
    )
    _PAGE = 2000

    def __init__(
        self,
        bounds: tuple[float, float, float, float],
        parent=None,
    ):
        super().__init__(parent)
        self.south, self.west, self.north, self.east = bounds
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def run(self):
        try:
            features = self._fetch()
            if self._cancelled:
                return
            self.finished.emit(features)
        except Exception as exc:
            logger.exception("GridFinderFetcher error")
            self.error.emit(str(exc))

    def _fetch(self) -> list[GridFeature]:
        """Query the GridFinder Feature Service for the ML-predicted lines that
        intersect the bounding box (paginated), returning them as line
        ``GridFeature``s with geometry only — the builder derives their
        electrical metadata from the network they connect."""
        self.progress.emit(5, tr("grid_builder.progress_gridfinder_query"))

        base = {
            "where": "source='gridfinder'",   # predicted only; OSM copies dropped
            "geometry": f"{self.west},{self.south},{self.east},{self.north}",
            "geometryType": "esriGeometryEnvelope",
            "inSR": "4326", "outSR": "4326",
            "spatialRel": "esriSpatialRelIntersects",
            "outFields": "source", "returnGeometry": "true",
            "f": "geojson", "resultRecordCount": self._PAGE,
        }
        features: list[GridFeature] = []
        offset = 0
        while True:
            if self._cancelled:
                return []
            resp = _http_get_with_retry(
                self._FEATURE_SERVER, timeout=90,
                params={**base, "resultOffset": offset},
                cancelled_cb=lambda: self._cancelled,
            )
            try:
                gj = resp.json()
            except ValueError:
                logger.warning("GridFinder: non-JSON response from Feature Service")
                break
            page = gj.get("features", [])
            if not page:
                break
            features.extend(self._parse_geojson(gj))
            offset += len(page)
            self.progress.emit(
                min(90, 10 + offset // 100),
                tr("grid_builder.progress_gridfinder_page",
                   count=len(features)))
            # Last page: fewer than a full page AND server didn't flag more.
            if (len(page) < self._PAGE
                    and not gj.get("properties", {}).get("exceededTransferLimit")):
                break

        self.progress.emit(
            100, tr("grid_builder.progress_gridfinder_done",
                    count=len(features)))
        return features

    def _parse_geojson(self, geojson: dict) -> list[GridFeature]:
        """Parse GeoJSON FeatureCollection of LineStrings."""
        features: list[GridFeature] = []
        raw_features = geojson.get("features", [])

        for i, feat in enumerate(raw_features):
            if self._cancelled:
                return []
            geom = feat.get("geometry", {})
            gtype = geom.get("type", "")
            coords_raw = geom.get("coordinates", [])

            if gtype == "MultiLineString":
                # Process each segment
                for segment in coords_raw:
                    gf = self._line_from_coords(segment, i, feat)
                    if gf:
                        features.append(gf)
            elif gtype == "LineString":
                gf = self._line_from_coords(coords_raw, i, feat)
                if gf:
                    features.append(gf)

        return features

    def _parse_gpkg(self, raw_bytes: bytes) -> list[GridFeature]:
        """Parse GeoPackage using geopandas (if available)."""
        try:
            import tempfile

            import geopandas as gpd
            from shapely.geometry import box

            with tempfile.NamedTemporaryFile(suffix=".gpkg", delete=False) as tmp:
                tmp.write(raw_bytes)
                tmp_path = tmp.name

            gdf = gpd.read_file(tmp_path)

            # Clip to bbox
            bbox = box(self.west, self.south, self.east, self.north)
            gdf = gdf[gdf.intersects(bbox)]

            features: list[GridFeature] = []
            for idx, row in gdf.iterrows():
                if self._cancelled:
                    return []
                geom = row.geometry
                if geom is None:
                    continue
                if geom.geom_type == "LineString":
                    coords = [(c[1], c[0]) for c in geom.coords]
                    if self._in_bbox(coords):
                        lat = sum(c[0] for c in coords) / len(coords)
                        lng = sum(c[1] for c in coords) / len(coords)
                        features.append(GridFeature(
                            source="gridfinder",
                            feature_type="line",
                            name=f"GridFinder Line {idx}",
                            latitude=lat, longitude=lng,
                            line_coords=coords,
                        ))
                elif geom.geom_type == "MultiLineString":
                    for line in geom.geoms:
                        coords = [(c[1], c[0]) for c in line.coords]
                        if self._in_bbox(coords):
                            lat = sum(c[0] for c in coords) / len(coords)
                            lng = sum(c[1] for c in coords) / len(coords)
                            features.append(GridFeature(
                                source="gridfinder",
                                feature_type="line",
                                name=f"GridFinder Line {idx}",
                                latitude=lat, longitude=lng,
                                line_coords=coords,
                            ))

            return features

        except ImportError:
            logger.warning("geopandas not available — cannot parse GPKG")
            return []
        except Exception as exc:
            logger.warning("GridFinder GPKG parse error: %s", exc)
            return []

    def _line_from_coords(
        self, coords_raw: list, index: int, feat: dict,
    ) -> GridFeature | None:
        """Create a GridFeature line from GeoJSON coordinate array."""
        if len(coords_raw) < 2:
            return None
        # GeoJSON is [lng, lat]
        coords = [(c[1], c[0]) for c in coords_raw]
        if not self._in_bbox(coords):
            return None
        lat = sum(c[0] for c in coords) / len(coords)
        lng = sum(c[1] for c in coords) / len(coords)
        return GridFeature(
            source="gridfinder",
            feature_type="line",
            name=f"GridFinder Line {index}",
            latitude=lat, longitude=lng,
            line_coords=coords,
            raw_tags=feat.get("properties", {}),
        )

    def _in_bbox(self, coords: list[tuple[float, float]]) -> bool:
        """Check if any coordinate in the list falls within the bounding box."""
        for lat, lng in coords:
            if (self.south <= lat <= self.north
                    and self.west <= lng <= self.east):
                return True
        return False
