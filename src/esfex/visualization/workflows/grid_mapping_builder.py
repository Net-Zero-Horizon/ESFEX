"""Build GUI network elements from normalized grid features.

Takes a list of :class:`GridFeature` (produced by the fetchers after
deduplication) and creates buses, generators, batteries, transmission
lines, transformers, and converters in the active
:class:`GuiSystemState`.

Reuses helpers from :mod:`esfex.visualization.data.geo_asset_parser`.
"""

from __future__ import annotations

import dataclasses
import datetime
import logging
import math
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from esfex.visualization.data.gui_model import GuiModel, GuiSystemState

from esfex.visualization.data.geo_asset_parser import (
    ParseResult,
    _compute_node_centroids,
    _ensure_bus_at,
    _find_nearest_bus,
    _find_nearest_node_idx,
    _haversine_km,
    _make_instance_id,
    _normalize_voltage_kv,
    _unique_unit_key,
    frequencies_differ,
)
from esfex.visualization.data.gui_model import (
    EndpointRef,
    GeoPoint,
    GuiACDCConverter,
    GuiBatteryInstance,
    GuiFrequencyConverter,
    GuiFuel,
    GuiGeneratorInstance,
    GuiTechnology,
    GuiTransformer,
    GuiTransmissionLine,
    VisualStyle,
    is_dc,
)
from esfex.visualization.i18n import tr as _tr  # ``tr`` names transformers here
from esfex.visualization.workflows.grid_mapping_fetchers import (
    GridFeature,
    split_multi_voltage_lines,
    stated_frequencies_hz,
    stated_frequency_hz,
)
from esfex.visualization.workflows.grid_mapping_quality import (
    estimate_battery_efficiencies,
    estimate_dc_line_capacity_mw,
    estimate_generator_defaults,
    estimate_line_capacity_mw,
    estimate_line_pu_params,
    estimate_transformer_impedance_pu,
    estimate_transformer_losses_fraction,
    estimate_transformer_mva,
    infer_frequency_hz,
    system_base_mva,
)

logger = logging.getLogger(__name__)


# ── Fuel / technology normalization and defaults ─────────────────────

# Maps lowercased, whitespace-stripped fuel name variants to a canonical
# key used for deduplication and default-property lookup.
_FUEL_ALIASES: dict[str, str] = {
    "solar": "sun", "solarpv": "sun", "pv": "sun", "photovoltaic": "sun",
    "sun": "sun",
    "wind": "wind", "eolica": "wind", "eolico": "wind",
    "hydro": "water", "hydroelectric": "water", "hydropower": "water",
    "water": "water",
    "naturalgas": "naturalgas", "gas": "naturalgas", "ng": "naturalgas",
    "gasnatural": "naturalgas",
    # ── Liquid fossil fuels ──
    # "diesel" = reciprocating engines (small/fast).
    # "fuel_oil" = steam-cycle plants burning HFO/heavy oil (large, slow,
    # behaves like coal in commitment terms). Splitting them lets the
    # defaults table give very different min_up / ramp values.
    "diesel": "diesel", "gasoil": "diesel", "dieselengine": "diesel",
    "oil": "fuel_oil", "fueloil": "fuel_oil", "hfo": "fuel_oil",
    "heavyfueloil": "fuel_oil", "residualfueloil": "fuel_oil",
    "petroleum": "fuel_oil", "crude": "fuel_oil", "bunker": "fuel_oil",
    "mazut": "fuel_oil", "steamoil": "fuel_oil",
    "coal": "coal", "carbon": "coal", "petcoke": "coal",
    "nuclear": "nuclear", "uranium": "nuclear",
    "biomass": "biomass", "biomasa": "biomass",
    "biogas": "biogas",
    "waste": "waste", "residuos": "waste",
    "geothermal": "geothermal", "geotermica": "geothermal",
    "otec": "otec",
    "other": "other", "otro": "other", "otros": "other",
    "none": "none",
}


def _normalize_fuel_key(name: str) -> str:
    """Reduce any fuel name variant to a canonical key for deduplication."""
    s = name.lower().strip().replace("_", "").replace("-", "").replace(" ", "")
    return _FUEL_ALIASES.get(s, s)


# Canonical fuel key → GuiFuel constructor kwargs.
# Renewables use unit=None / energy_content=None (always present, zero cost).
_FUEL_DEFAULTS: dict[str, dict] = {
    "sun":        {"fuel_id": "Sun",         "name": "Sun",         "unit": None,   "emission_factor": 0.0,   "energy_content": None,    "price_base": 0.0},
    "wind":       {"fuel_id": "Wind",        "name": "Wind",        "unit": None,   "emission_factor": 0.0,   "energy_content": None,    "price_base": 0.0},
    "water":      {"fuel_id": "Water",       "name": "Water",       "unit": None,   "emission_factor": 0.0,   "energy_content": None,    "price_base": 0.0},
    "geothermal": {"fuel_id": "Geothermal",  "name": "Geothermal",  "unit": None,   "emission_factor": 0.0,   "energy_content": None,    "price_base": 0.0},
    "otec":       {"fuel_id": "OTEC",        "name": "OTEC",        "unit": None,   "emission_factor": 0.0,   "energy_content": None,    "price_base": 0.0},
    "naturalgas": {"fuel_id": "Natural_gas", "name": "Natural Gas", "unit": "MMBTU","emission_factor": 0.202, "energy_content": 0.293,   "price_base": 4.0},
    "coal":       {"fuel_id": "Coal",        "name": "Coal",        "unit": "kTon", "emission_factor": 0.341, "energy_content": 8.14,    "price_base": 60.0},
    "diesel":     {"fuel_id": "Diesel",      "name": "Diesel",      "unit": "kTon", "emission_factor": 0.267, "energy_content": 11.63,   "price_base": 600.0},
    "fuel_oil":   {"fuel_id": "Fuel_oil",    "name": "Fuel Oil",    "unit": "kTon", "emission_factor": 0.279, "energy_content": 11.30,   "price_base": 450.0},
    "nuclear":    {"fuel_id": "Nuclear",     "name": "Nuclear",     "unit": "kgU",  "emission_factor": 0.0,   "energy_content": 45000.0, "price_base": 0.006},
    "biomass":    {"fuel_id": "Biomass",     "name": "Biomass",     "unit": "kTon", "emission_factor": 0.0,   "energy_content": 4.5,     "price_base": 40.0},
    "biogas":     {"fuel_id": "Biogas",      "name": "Biogas",      "unit": "Nm3",  "emission_factor": 0.0,   "energy_content": 0.006,   "price_base": 0.3},
    "waste":      {"fuel_id": "Waste",       "name": "Waste",       "unit": "kTon", "emission_factor": 0.33,  "energy_content": 3.0,     "price_base": -20.0},
    "other":      {"fuel_id": "Other",       "name": "Other",       "unit": "MWh",  "emission_factor": 0.5,   "energy_content": 1.0,     "price_base": 50.0},
}

# Canonical fuel key → GuiTechnology constructor kwargs.
# invest_cost / invest_max_power left at 0 (user must configure manually).
_TECH_DEFAULTS: dict[str, dict] = {
    "sun":        {"name": "Solar PV",          "category": "Renewable",     "eff_at_rated": 1.0,  "eff_at_min": 1.0,  "life_time": 25},
    "wind":       {"name": "Wind Turbine",      "category": "Renewable",     "eff_at_rated": 1.0,  "eff_at_min": 1.0,  "life_time": 25},
    "water":      {"name": "Hydroelectric",     "category": "Renewable",     "eff_at_rated": 0.90, "eff_at_min": 0.85, "life_time": 50},
    "geothermal": {"name": "Geothermal",        "category": "Renewable",     "eff_at_rated": 0.90, "eff_at_min": 0.85, "life_time": 30},
    "naturalgas": {"name": "Gas Turbine",       "category": "Non-renewable", "eff_at_rated": 0.45, "eff_at_min": 0.30, "life_time": 30},
    "coal":       {"name": "Coal Plant",        "category": "Non-renewable", "eff_at_rated": 0.38, "eff_at_min": 0.28, "life_time": 40},
    "diesel":     {"name": "Diesel Generator",  "category": "Non-renewable", "eff_at_rated": 0.40, "eff_at_min": 0.25, "life_time": 25},
    "fuel_oil":   {"name": "Fuel-Oil Steam",    "category": "Non-renewable", "eff_at_rated": 0.34, "eff_at_min": 0.28, "life_time": 35},
    "nuclear":    {"name": "Nuclear Plant",     "category": "Non-renewable", "eff_at_rated": 0.33, "eff_at_min": 0.33, "life_time": 60},
    "biomass":    {"name": "Biomass Plant",     "category": "Non-renewable", "eff_at_rated": 0.30, "eff_at_min": 0.20, "life_time": 25},
    "biogas":     {"name": "Biogas Generator",  "category": "Non-renewable", "eff_at_rated": 0.35, "eff_at_min": 0.25, "life_time": 20},
    "waste":      {"name": "Waste-to-Energy",   "category": "Non-renewable", "eff_at_rated": 0.25, "eff_at_min": 0.18, "life_time": 25},
    "other":      {"name": "Other Generator",   "category": "Non-renewable", "eff_at_rated": 0.35, "eff_at_min": 0.25, "life_time": 25},
}

# Technology catalog keyed by the powerplantmatching-style technology label.
# Each entry binds a distinct generation technology to its canonical fuel and
# realistic round-trip efficiencies, so the builder no longer collapses every
# generator of a fuel into one technology (e.g. CCGT vs OCGT, steam turbine vs
# reciprocating engine, run-of-river vs reservoir).
#   tech_key -> {name, category, fuel(canonical key), eff_at_rated, eff_at_min, life_time}
_TECH_CATALOG: dict[str, dict] = {
    "PV":            {"name": "Solar PV",                "category": "Renewable",     "fuel": "sun",        "eff_at_rated": 1.00, "eff_at_min": 1.00, "life_time": 25},
    "Onshore Wind":  {"name": "Onshore Wind",            "category": "Renewable",     "fuel": "wind",       "eff_at_rated": 1.00, "eff_at_min": 1.00, "life_time": 25},
    "Offshore Wind": {"name": "Offshore Wind",           "category": "Renewable",     "fuel": "wind",       "eff_at_rated": 1.00, "eff_at_min": 1.00, "life_time": 27},
    "Run-Of-River":  {"name": "Run-of-River Hydro",      "category": "Renewable",     "fuel": "water",      "eff_at_rated": 0.90, "eff_at_min": 0.85, "life_time": 60},
    "Reservoir":     {"name": "Reservoir Hydro",         "category": "Renewable",     "fuel": "water",      "eff_at_rated": 0.90, "eff_at_min": 0.85, "life_time": 60},
    "Pumped Storage":{"name": "Pumped-Storage Hydro",    "category": "Renewable",     "fuel": "water",      "eff_at_rated": 0.80, "eff_at_min": 0.75, "life_time": 60},
    "Geothermal":    {"name": "Geothermal",              "category": "Renewable",     "fuel": "geothermal", "eff_at_rated": 0.90, "eff_at_min": 0.85, "life_time": 30},
    "CCGT":          {"name": "CCGT",                    "category": "Non-renewable", "fuel": "naturalgas", "eff_at_rated": 0.58, "eff_at_min": 0.45, "life_time": 30},
    "OCGT":          {"name": "OCGT",                    "category": "Non-renewable", "fuel": "naturalgas", "eff_at_rated": 0.40, "eff_at_min": 0.28, "life_time": 25},
    "Coal ST":       {"name": "Coal Steam Turbine",      "category": "Non-renewable", "fuel": "coal",       "eff_at_rated": 0.40, "eff_at_min": 0.30, "life_time": 40},
    "Oil ST":        {"name": "Fuel-Oil Steam Turbine",  "category": "Non-renewable", "fuel": "fuel_oil",   "eff_at_rated": 0.35, "eff_at_min": 0.28, "life_time": 35},
    "Combustion Engine": {"name": "Diesel Engine",       "category": "Non-renewable", "fuel": "diesel",     "eff_at_rated": 0.42, "eff_at_min": 0.30, "life_time": 25},
    "Nuclear":       {"name": "Nuclear",                 "category": "Non-renewable", "fuel": "nuclear",    "eff_at_rated": 0.33, "eff_at_min": 0.33, "life_time": 60},
    "Biomass ST":    {"name": "Biomass Steam Turbine",   "category": "Non-renewable", "fuel": "biomass",    "eff_at_rated": 0.30, "eff_at_min": 0.20, "life_time": 25},
    "Biogas Engine": {"name": "Biogas Engine",           "category": "Non-renewable", "fuel": "biogas",     "eff_at_rated": 0.40, "eff_at_min": 0.30, "life_time": 20},
    "Waste-to-Energy": {"name": "Waste-to-Energy",       "category": "Non-renewable", "fuel": "waste",      "eff_at_rated": 0.25, "eff_at_min": 0.18, "life_time": 25},
    "Other":         {"name": "Other Generator",         "category": "Non-renewable", "fuel": "other",      "eff_at_rated": 0.35, "eff_at_min": 0.25, "life_time": 25},
}

# Capacity (MW) below which an unlabelled gas plant is assumed to be an open-
# cycle peaker rather than a combined-cycle plant (powerplantmatching heuristic).
_OCGT_MAX_MW = 100.0

# Tight cap (km) for snapping a transmission-line endpoint to a bus. A real
# endpoint sits on the substation it terminates at or on a shared junction
# node, so a small tolerance captures the true topology; the old 5 km Bus snap
# over-reached and collapsed whole short lines onto a single bus (dropped as
# self-loops). Applied only after merge + split have captured the real
# connections, so tightening removes the over-reach without fragmenting. (#16)
_LINE_ENDPOINT_SNAP_CAP_KM = 0.5

# Faithful mode: line endpoints only share a bus when they are the SAME OSM
# node (coincident within this tiny tolerance, ~OSM coordinate precision).
# Everything else becomes its own bus and is merged later by clustering.
_FAITHFUL_JUNCTION_SNAP_KM = 0.05

# Faithful mode: buses within this distance and at the same voltage are the
# same physical station and are clustered into one. A "same station" radius,
# not a reach distance — exposed in the GUI with this sensible default so the
# user can widen it if large substations still fragment, or tighten it if two
# distinct stations merge.
_FAITHFUL_STATION_CLUSTER_KM = 1.0


def classify_technology(
    canonical_fuel: str,
    gen_type: str = "",
    tech_hint: str = "",
    capacity_mw: float = 0.0,
) -> str:
    """Map a generator to a powerplantmatching-style technology label.

    Uses the canonical fuel plus any technology hint string (from GEM's
    Technology column / OSM generator:method) and a capacity heuristic to
    distinguish technologies that share a fuel (CCGT vs OCGT, steam turbine vs
    reciprocating engine, hydro sub-types). Always returns a key present in
    ``_TECH_CATALOG``.
    """
    t = (tech_hint or "").lower()
    if canonical_fuel == "sun":
        return "PV"
    if canonical_fuel == "wind":
        return "Offshore Wind" if "offshore" in t else "Onshore Wind"
    if canonical_fuel == "water":
        if "pump" in t:
            return "Pumped Storage"
        if "run" in t or "ror" in t:
            return "Run-Of-River"
        return "Reservoir"
    if canonical_fuel == "naturalgas":
        if "ocgt" in t or "open" in t or "peak" in t:
            return "OCGT"
        if "ccgt" in t or "combined" in t:
            return "CCGT"
        return "OCGT" if (0 < capacity_mw < _OCGT_MAX_MW) else "CCGT"
    if canonical_fuel == "coal":
        return "Coal ST"
    if canonical_fuel == "fuel_oil":
        return "Oil ST"
    if canonical_fuel == "diesel":
        # Large/steam-tagged oil units are steam turbines, not engines.
        if "steam" in t or "boiler" in t:
            return "Oil ST"
        return "Combustion Engine"
    if canonical_fuel == "nuclear":
        return "Nuclear"
    if canonical_fuel == "biomass":
        return "Biomass ST"
    if canonical_fuel == "biogas":
        return "Biogas Engine"
    if canonical_fuel == "waste":
        return "Waste-to-Energy"
    if canonical_fuel == "geothermal":
        return "Geothermal"
    return "Other"


def _find_existing_fuel(state: GuiSystemState, canonical_key: str) -> str | None:
    """Find an existing fuel whose normalized name matches *canonical_key*."""
    for fid, fuel in state.fuels.items():
        if _normalize_fuel_key(fid) == canonical_key:
            return fid
        if _normalize_fuel_key(fuel.name) == canonical_key:
            return fid
    return None


def _find_existing_technology(
    state: GuiSystemState, fuel_id: str, canonical_key: str,
) -> str | None:
    """Find an existing technology that matches the given fuel.

    Search priority:
    1. Exact ``tech.fuel == fuel_id``
    2. Normalized ``tech.fuel`` matches *canonical_key*
    """
    for tid, tech in state.technologies.items():
        if tech.fuel == fuel_id:
            return tid
    for tid, tech in state.technologies.items():
        if tech.fuel and _normalize_fuel_key(tech.fuel) == canonical_key:
            return tid
    return None


def _find_tech_by_name(state: GuiSystemState, name: str) -> str | None:
    """Find an existing technology by its display name."""
    for tid, tech in state.technologies.items():
        if tech.name == name:
            return tid
    return None


def _gen_raw_fuel(g) -> str:
    """The generator's fuel, routing undetected fuels to the 'Other' bucket."""
    return g.fuel if (g.fuel and g.fuel not in ("None", "none")) else "Other"


def _create_fuels_and_technologies(
    model: GuiModel,
    generators: list[GridFeature],
    result: ParseResult,
) -> tuple[dict[str, str], dict[tuple[str, str], str]]:
    """Auto-create fuels and per-technology generation technologies.

    Each generator is classified into a powerplantmatching-style technology
    (CCGT/OCGT, coal/oil steam turbine, combustion engine, hydro sub-types, …)
    via :func:`classify_technology`, so generators sharing a fuel still map to
    distinct technologies with realistic efficiencies — instead of collapsing
    every generator of a fuel into one technology.

    Returns ``(fuel_remap, tech_remap)`` where:
    - ``fuel_remap[raw_fuel]`` = canonical ``fuel_id``
    - ``tech_remap[(tech_key, fuel_id)]`` = ``tech_id``

    Every generator is guaranteed both a fuel and a technology.
    """
    state = model.state
    fuel_remap: dict[str, str] = {}
    tech_remap: dict[tuple[str, str], str] = {}

    # ── Pass 1: ensure a fuel exists for every raw fuel ──────────────
    for raw_fuel in sorted({_gen_raw_fuel(g) for g in generators}):
        canonical = _normalize_fuel_key(raw_fuel)
        fuel_id = _find_existing_fuel(state, canonical)
        if fuel_id:
            logger.debug("Fuel '%s' → existing '%s'", raw_fuel, fuel_id)
        elif canonical in _FUEL_DEFAULTS:
            d = _FUEL_DEFAULTS[canonical]
            fuel_id = d["fuel_id"]
            model.add_fuel(
                fuel_id, d["name"], unit=d.get("unit"),
                emission_factor=d.get("emission_factor", 0.0),
                energy_content=d.get("energy_content"),
                price_base=d.get("price_base", 0.0),
            )
            result.fuels_created += 1
            logger.info("Created fuel '%s' from '%s'", fuel_id, raw_fuel)
        else:
            # Unknown fuel: keep its name but give it the catalog "Other"
            # numeric defaults so it is solvable (non-zero energy/price).
            fuel_id = raw_fuel.replace(" ", "_")
            od = _FUEL_DEFAULTS["other"]
            model.add_fuel(
                fuel_id, raw_fuel, unit=od["unit"],
                emission_factor=od["emission_factor"],
                energy_content=od["energy_content"],
                price_base=od["price_base"],
            )
            result.fuels_created += 1
            logger.info("Created generic fuel '%s' from '%s'", fuel_id, raw_fuel)
        fuel_remap[raw_fuel] = fuel_id

    # ── Pass 2: ensure a technology exists per (tech_key, fuel) ───────
    for g in generators:
        raw_fuel = _gen_raw_fuel(g)
        fuel_id = fuel_remap[raw_fuel]
        canonical = _normalize_fuel_key(raw_fuel)
        tech_key = classify_technology(
            canonical, g.gen_type, g.technology, g.capacity_mw)
        key = (tech_key, fuel_id)
        if key in tech_remap:
            continue

        spec = _TECH_CATALOG.get(tech_key, _TECH_CATALOG["Other"])
        # A generic "Other" tech on an unknown fuel should name and reference
        # that fuel, not the catalog 'Other' fuel.
        if tech_key == "Other" and canonical not in _FUEL_DEFAULTS:
            fuel_name = (state.fuels[fuel_id].name
                         if fuel_id in state.fuels else fuel_id)
            tech_name = f"{fuel_name} Generator"
        else:
            tech_name = spec["name"]

        tech_id = _find_tech_by_name(state, tech_name)
        if tech_id:
            if state.technologies[tech_id].fuel != fuel_id:
                model.update_technology(tech_id, fuel=fuel_id)
        else:
            tech_id = model.add_technology(
                name=tech_name, category=spec["category"], fuel=fuel_id,
                life_time=spec.get("life_time", 25),
                eff_at_rated=spec.get("eff_at_rated", 0.35),
                eff_at_min=spec.get("eff_at_min", 0.25),
            )
            result.technologies_created += 1
            logger.info("Created technology '%s' (%s/%s)",
                        tech_id, tech_key, fuel_id)
        tech_remap[key] = tech_id

    return fuel_remap, tech_remap


# ── Public entry point ───────────────────────────────────────────────


def _enforce_min_voltage(state, min_voltage_kv: float, result,
                         exempt: set | frozenset = frozenset()) -> dict:
    """Collapse the sub-``min_voltage_kv`` (distribution) layer into the
    transmission network so the built model only contains buses at or above
    the voltage floor.

    The fetch-time voltage filter only drops features whose voltage is *known*
    and below the floor. A substation tagged with its secondary voltage, or
    an untagged bus that takes a low voltage during the build, still gives
    buses below it (e.g. the 13.8 kV side of a 110/13.8 kV substation). Left
    in place, demand and generation sit on those distribution buses, which
    the model has no network for.

    For every bus below the floor this:

    * relocates its generators / batteries to the nearest bus at or above the
      floor (their real point of connection to the transmission network), and
    * drops the bus and every line / transformer incident to it.

    Nothing is discarded — generation is preserved (relocated); only the
    distribution *topology* is removed. Demand is (re)distributed onto the
    surviving buses by the later role/demand phase.

    Buses in ``exempt`` (isolated systems with no HV layer, such as an
    island's MV grid) are kept: moving their generation to the nearest HV bus
    would join them to a grid they are not part of.
    """
    if not min_voltage_kv or min_voltage_kv <= 0:
        return {}
    low = {bid for bid, b in state.buses.items()
           if 0 < (b.voltage_kv or 0) < min_voltage_kv and bid not in exempt}
    if not low:
        return {}
    hv = [(b.latitude, b.longitude, bid, b.parent_node)
          for bid, b in state.buses.items()
          if (b.voltage_kv or 0) >= min_voltage_kv]
    if not hv:
        result.warnings.append(_tr(
            "grid_builder.report_min_voltage_no_bus",
            kv=f"{min_voltage_kv:g}"))
        return {}

    def _nearest_hv(lat, lng):
        best_id, best_node, best_d = None, 0, float("inf")
        for blat, blng, bid, bnode in hv:
            d = _haversine_km(lat, lng, blat, blng)
            if d < best_d:
                best_id, best_node, best_d = bid, bnode, d
        return best_id, best_node

    moved_gen = moved_bat = 0
    for g in state.generators.values():
        if getattr(g, "bus", None) in low:
            tid, tnode = _nearest_hv(g.latitude, g.longitude)
            if tid is not None:
                g.bus, g.node = tid, tnode
                moved_gen += 1
    for bt in state.batteries.values():
        if getattr(bt, "bus", None) in low:
            tid, tnode = _nearest_hv(bt.latitude, bt.longitude)
            if tid is not None:
                bt.bus, bt.node = tid, tnode
                moved_bat += 1

    n_lines0, n_tr0 = len(state.transmission_lines), len(state.transformers)
    state.transmission_lines = [
        ln for ln in state.transmission_lines
        if ln.from_bus not in low and ln.to_bus not in low
    ]
    state.transformers = [
        tr for tr in state.transformers
        if tr.from_bus not in low and tr.to_bus not in low
    ]
    for bid in low:
        state.buses.pop(bid, None)

    return {
        "buses_removed": len(low),
        "generators_moved": moved_gen,
        "batteries_moved": moved_bat,
        "lines_removed": n_lines0 - len(state.transmission_lines),
        "transformers_removed": n_tr0 - len(state.transformers),
    }


def build_grid_from_features(
    model: GuiModel,
    features: list[GridFeature],
    bus_strategy: str = "per_voltage",
    snap_threshold_km: float = 5.0,
    target_node: int | None = None,
    station_radius_km: float = _FAITHFUL_STATION_CLUSTER_KM,
    min_capacity_mw: float = 0.0,
    min_voltage_kv: float = 0.0,
) -> ParseResult:
    """Create GUI elements from fetched grid features.

    Parameters
    ----------
    model : GuiModel
        The active GUI model (mutations will be signalled).
    features : list[GridFeature]
        Normalized, de-duplicated features from the fetchers.
    bus_strategy : str
        ``"per_voltage"`` — create one bus per voltage level at each
        substation (with auto-transformers between levels).
        ``"per_substation"`` — one bus at the highest voltage.
    snap_threshold_km : float
        Distance threshold for snapping new elements to existing buses.
    target_node : int | None
        Force all elements onto this node (``None`` = auto-nearest).

    Returns
    -------
    ParseResult
        Summary counts of created elements.
    """
    state = model.state
    result = ParseResult()
    centroids = _compute_node_centroids(state)

    # Only include features the user toggled on
    active = [f for f in features if f.include]

    # Separate by type
    substations = [f for f in active if f.feature_type == "substation"]
    generators = [f for f in active if f.feature_type == "generator"]
    batteries = [f for f in active if f.feature_type == "battery"]

    # Enforce the "Min gen capacity" filter as a firm contract on the built
    # network. The fetch-time filter keeps generators of unknown capacity
    # (capacity_mw == 0, common in OSM); those would otherwise enter the model
    # at 0 MW and violate the minimum. When the minimum is > 0, drop every
    # generator that cannot be shown to meet it (including unknown = 0 MW).
    # A minimum of 0 means "include all" (the documented behaviour).
    if min_capacity_mw > 0:
        n_before = len(generators)
        generators = [
            g for g in generators if float(g.capacity_mw or 0.0) >= min_capacity_mw
        ]
        n_dropped = n_before - len(generators)
        if n_dropped:
            result.warnings.append(_tr(
                "grid_builder.report_min_gen_dropped", count=n_dropped,
                mw=f"{min_capacity_mw:g}"))
    lines = [f for f in active if f.feature_type == "line"]
    # A way tagged with several voltages carries a circuit set at each (Puerto
    # Rico: 18 ways of 115 and 230 kV): one line per voltage, with its share
    # of the circuits, as PyPSA-Eur's OSM cleaning splits them. It used to be
    # one line at the highest voltage, and the other level lost its circuits.
    n_ways = len(lines)
    lines = split_multi_voltage_lines(lines, min_voltage_kv)
    n_split = sum(1 for f in active if f.feature_type == "line"
                  and f.source == "osm"
                  and ";" in str((f.raw_tags or {}).get("voltage", "")))
    if n_split:
        result.warnings.append(_tr(
            "grid_builder.report_lines_multi_voltage", count=n_split,
            lines=len(lines) - n_ways + n_split))
    # The network is built from the lines whose voltage the data states. A
    # line without one is left out, as PyPSA-Eur and PyPSA-Earth do: it has no
    # level to be built at. These are the OSM ways without a voltage tag,
    # mostly distribution. Given a voltage by inference, lines without one
    # became a medium-voltage mesh in parallel with the transmission grid
    # (Cuba: 9,950 circuit-km at 33 kV).
    unstated = [f for f in lines if not (f.voltage_kv and f.voltage_kv > 0)]
    if unstated:
        lines = [f for f in lines if f.voltage_kv and f.voltage_kv > 0]
        result.warnings.append(_tr(
            "grid_builder.report_lines_without_voltage", count=len(unstated),
            km=f"{sum(_feature_length_km(f) for f in unstated):,.0f}"))
    transformers = [f for f in active if f.feature_type == "transformer"]
    converters = [f for f in active if f.feature_type == "converter"]
    fuel_entries = [f for f in active if f.feature_type == "fuel_entry"]
    fuel_storages = [f for f in active if f.feature_type == "fuel_storage"]

    # Station tags the lines contradict, and levels no line carries, are
    # corrected before any bus exists (see _reconcile_station_voltages).
    data_levels = {round(v, 2) for f in active
                   if f.feature_type in ("line", "substation", "transformer")
                   for v in _tag_levels(f)}
    substations = _reconcile_station_voltages(
        substations, lines, station_radius_km, result.voltage_decisions,
        data_levels)
    transformers = _reconcile_station_voltages(
        transformers, lines, station_radius_km, result.voltage_decisions,
        data_levels)
    mv_level_kv = _country_mv_level(active)

    # ── Phase 1: Substations → Buses ──────────────────────────────
    # Maps osm_id → list of bus_ids created for that substation
    substation_buses: dict[str, list[str]] = {}
    # (name, bus ids) of every substation, for Phase 8.3
    substation_groups: list[tuple[str, list[str]]] = []

    # A substation joins an existing bus only at the same station (within
    # station_radius_km): with the general snap (5 km) distinct substations of
    # one voltage merged, and the lines of the one absorbed lost their end (an
    # untagged line between two 69 kV substations 4 km apart then took the
    # default medium voltage, with a transformer at the other end).
    substation_snap_km = min(snap_threshold_km, station_radius_km)
    # A substation's bus carries the frequency its data states, or none
    # (0): the network it joins gives it one later. A station whose data
    # states two (the two sides of a frequency converter, or a railway
    # converter beside the public grid) has its buses at each.
    two_frequency_stations: list[str] = []
    for sub in substations:
        try:
            freqs = stated_frequencies_hz(sub) or [0.0]
            if len(freqs) > 1:
                two_frequency_stations.append(
                    f"{sub.name or sub.osm_id} ("
                    + "/".join(f"{f:g}" for f in freqs) + " Hz)")
            buses_created = []
            for f in freqs:
                buses_created += [b for b in _create_buses_from_substation(
                    state, dataclasses.replace(sub, frequency_hz=f),
                    bus_strategy, substation_snap_km,
                    result, centroids, target_node,
                ) if b not in buses_created]
            if sub.osm_id:
                substation_buses[sub.osm_id] = buses_created
            substation_groups.append((sub.name or "", buses_created))
            result.substation_bus_ids.update(buses_created)
        except Exception as exc:
            result.warnings.append(_tr("grid_builder.report_error_substation",
                                       name=sub.name, error=exc))

    # ── Phase 1.5: Auto-create fuels & technologies ────────────────
    fuel_remap, tech_remap = _create_fuels_and_technologies(
        model, generators, result,
    )

    # ── Phase 2: Generators → GuiGeneratorInstance ─────────────────

    for gen in generators:
        try:
            _create_generator(
                state, gen, snap_threshold_km,
                result, centroids, target_node,
                fuel_remap, tech_remap,
            )
        except Exception as exc:
            result.warnings.append(_tr("grid_builder.report_error_generator",
                                       name=gen.name, error=exc))

    # ── Phase 3: Batteries → GuiBatteryInstance ────────────────────

    for bat in batteries:
        try:
            _create_battery(
                state, bat, snap_threshold_km,
                result, centroids, target_node,
            )
        except Exception as exc:
            result.warnings.append(_tr("grid_builder.report_error_battery",
                                       name=bat.name, error=exc))

    # ── Phase 4: Lines → GuiTransmissionLine ──────────────────────
    # Capture real topology first (#16): split any line where a substation
    # bus sits ON it (an OSM way passing through a station without a node
    # there). This connects mid-line substations from the real geometry, so
    # the network no longer fragments into pieces the auto-connect would have
    # to bridge with fabricated straight lines.
    try:
        from esfex.visualization.workflows.grid_mapping_topology import (
            merge_contiguous_line_segments,
            split_lines_at_substations,
        )
        # 1) Merge OSM's fragmented segments into whole lines, so short
        #    segments don't collapse onto a single bus (→ self-loop → dropped),
        #    which was silently deleting real connectivity.
        n_segments = len(lines)
        lines = merge_contiguous_line_segments(lines)
        if len(lines) != n_segments:
            result.warnings.append(_tr(
                "grid_builder.report_topology_merged", segments=n_segments,
                lines=len(lines)))
        # 2) Split the merged lines where a substation sits on them.
        sub_buses = [
            (bid, b.latitude, b.longitude, b.voltage_kv, b.frequency_hz or 0.0)
            for bid, b in state.buses.items()
        ]
        n_before_split = len(lines)
        lines = split_lines_at_substations(lines, sub_buses)
        if len(lines) != n_before_split:
            result.warnings.append(_tr(
                "grid_builder.report_topology_split", before=n_before_split,
                after=len(lines)))
    except Exception as exc:
        logger.warning("Line topology pre-processing skipped (non-fatal): %s", exc)

    # Line endpoints snap with a TIGHT tolerance, independent of the general
    # substation Bus snap. With merge (whole lines) + split (substations on
    # lines) already done, the real connections are captured, so a line
    # endpoint only connects to a bus it genuinely sits on (a substation
    # termination or an exact junction) — otherwise it becomes its own bus.
    # The previous 5 km snap collapsed any line spanning <5 km near a single
    # bus onto that bus (from_bus == to_bus → dropped), silently deleting real
    # lines. (#16)
    # A tiny snap so each line endpoint becomes its own bus (only
    # EXACTLY-coincident OSM junction nodes share); a later clustering pass
    # merges the ones that are the same physical station. This removes the
    # magic "reach" distance entirely — connectivity comes from coincidence,
    # not from how far a line is allowed to reach for a bus.
    line_snap_km = _FAITHFUL_JUNCTION_SNAP_KM
    for line in lines:
        try:
            _create_line(
                state, line, line_snap_km,
                result, centroids, target_node,
            )
        except Exception as exc:
            result.warnings.append(_tr("grid_builder.report_error_line",
                                       name=line.name, error=exc))

    # ── Phase 5: Transformers → GuiTransformer ─────────────────────

    for tr in transformers:
        try:
            _create_transformer(
                state, tr, snap_threshold_km,
                result, centroids, target_node,
            )
        except Exception as exc:
            result.warnings.append(_tr("grid_builder.report_error_transformer",
                                       name=tr.name, error=exc))

    # ── Phase 6: Converters → GuiACDCConverter ─────────────────────
    # A converter joins the DC bus of a station to its AC bus, so it is
    # placed with the DC lines (see _connect_dc_terminals, once the buses of
    # each station are one): a converter station where a DC line ends gives
    # that converter its name and its rating. One no DC line reaches (a
    # back-to-back station, for instance) has no DC side in the data and is
    # left out, as PyPSA-Earth builds converters from the lines alone; the
    # back-to-back stations come from the bundled register
    # (_place_registered_stations).

    dc_station_converters: list[GridFeature] = []
    lone_converters: list[str] = []
    for conv in converters:
        if any(is_dc(b) and _haversine_km(
                conv.latitude, conv.longitude, b.latitude, b.longitude)
                <= station_radius_km for b in state.buses.values()):
            dc_station_converters.append(conv)
        else:
            lone_converters.append(conv.name)
    if lone_converters:
        result.warnings.append(_tr(
            "grid_builder.report_converters_without_dc_line",
            count=len(lone_converters), names="; ".join(lone_converters[:20])
            + (" …" if len(lone_converters) > 20 else "")))

    # ── Phase 7: Fuel Entries → GuiFuelEntryPoint ─────────────────

    for fe in fuel_entries:
        try:
            _create_fuel_entry(
                model, fe, snap_threshold_km,
                result, centroids, target_node,
            )
        except Exception as exc:
            result.warnings.append(_tr("grid_builder.report_error_fuel_entry",
                                       name=fe.name, error=exc))

    # ── Phase 8: Fuel Storage → GuiFuelStorage ────────────────────

    for fs in fuel_storages:
        try:
            _create_fuel_storage(
                model, fs, snap_threshold_km,
                result, centroids, target_node,
            )
        except Exception as exc:
            result.warnings.append(_tr("grid_builder.report_error_fuel_storage",
                                       name=fs.name, error=exc))

    # Substations without a voltage tag, which Phase 8.3 may join to a bus
    # of any voltage (propagation gives them one first)
    untagged_subs = {bid for bid in result.substation_bus_ids
                     if bid in state.buses and (state.buses[bid].voltage_kv or 0) <= 0}

    # ── Phase 8.4: Propagate voltage to untagged buses ────────────────────
    # Must run BEFORE the voltage floor: an untagged bus that inherits its real
    # (e.g. 66 kV) level from its neighbours is then correctly dropped by the
    # floor, whereas the old 220 kV default survived it and corrupted the
    # network's capacity/impedance.
    try:
        vc = _propagate_voltage(model.state, mv_level_kv,
                                result.voltage_decisions)
        if vc:
            result.warnings.append(_tr(
                "grid_builder.report_voltage_inference_assigned", count=vc))
    except Exception as exc:
        result.warnings.append(_tr(
            "grid_builder.report_voltage_inference_error", error=exc))
    # Isolated systems (an island's grid) have no HV layer above them for the
    # floor to collapse them into; they stay.
    floor_exempt = {d["id"] for d in result.voltage_decisions
                    if d.get("rule") == "isolated_mv"}

    # ── Phase 8.5: Enforce the voltage floor (transmission-only model) ──
    # Drop the distribution layer that leaked in below ``min_voltage_kv``
    # (unknown-voltage features that were assigned a low voltage during the
    # build), relocating any generation on it to the nearest bus at/above the
    # floor. Runs before role/demand so load is distributed only on the
    # surviving transmission buses. Honours the fetch scope — it does not
    # fabricate connectivity.
    if min_voltage_kv and min_voltage_kv > 0:
        mv = _enforce_min_voltage(model.state, min_voltage_kv, result,
                                  exempt=floor_exempt)
        if mv.get("buses_removed"):
            result.warnings.append(_tr(
                "grid_builder.report_voltage_floor_collapsed",
                kv=f"{min_voltage_kv:g}", buses=mv["buses_removed"],
                generators=mv["generators_moved"],
                batteries=mv["batteries_moved"], lines=mv["lines_removed"],
                transformers=mv["transformers_removed"]))

    # ── Phase 9: Fuel/tech catalog + supply consistency ───────────
    # Backstop: even if a generator was created with a fuel that didn't
    # go through _create_fuels_and_technologies (e.g. a manual edit),
    # ensure every gen.fuel exists in the catalog and is supplied.
    #
    # NOTE: the built network is exactly the OSM topology (substations + real
    # line traces). We do NOT fabricate connectivity — no per-node star-coupling
    # "hub", no synthetic reserves. Turning the faithful grid into a solvable
    # model is a separate, explicit step performed later.
    try:
        from esfex.visualization.workflows.grid_mapping_quality import (
            repair_fuel_consistency,
        )
        fc = repair_fuel_consistency(model.state)
        result.fuels_created += fc.get("fuels_added", 0)
        result.technologies_created += fc.get("techs_added", 0)
    except Exception as exc:
        result.warnings.append(_tr(
            "grid_builder.report_fuel_consistency_error", error=exc))

    # ── Topology finalize: cluster same-station buses ─────────────────────
    # Merge buses that are the same physical node (coincident junctions, a line
    # endpoint sitting on a substation, duplicate substation buses) so the real
    # topology is connected — without ever snapping a line to a far bus.
    try:
        from esfex.visualization.workflows.grid_mapping_topology import (
            cluster_nearby_buses,
        )
        cl = cluster_nearby_buses(
            model.state, tol_m=station_radius_km * 1000.0)
        if cl.get("merged"):
            result.warnings.append(_tr(
                "grid_builder.report_topology_clustered", buses=cl["merged"],
                selfloops=cl.get("selfloops_dropped", 0)))
    except Exception as exc:
        result.warnings.append(_tr(
            "grid_builder.report_bus_clustering_error", error=exc))

    # The ends of each direct-current link reach the AC network through a
    # converter: without it the link carries nothing. Done before the
    # substations without lines are joined, so that the converter follows the
    # AC bus of its station to where the lines are. A bus of a station with
    # two frequencies is told by its network's.
    try:
        _propagate_stated_frequency(model.state)
        registered = _rate_registered_dc_links(
            model.state, result, station_radius_km)
        if registered:
            result.warnings.append(_tr(
                "grid_builder.report_dc_links_registered",
                count=len(registered), names="; ".join(registered[:20])
                + (" …" if len(registered) > 20 else "")))
        connected, loose = _connect_dc_terminals(
            model.state, result, station_radius_km, dc_station_converters)
        if connected:
            result.warnings.append(_tr(
                "grid_builder.report_dc_terminals_connected",
                count=len(connected), names="; ".join(connected[:20])
                + (" …" if len(connected) > 20 else "")))
        if loose:
            result.warnings.append(_tr(
                "grid_builder.report_dc_terminals_loose", count=len(loose),
                km=f"{station_radius_km:g}", names="; ".join(loose[:20])
                + (" …" if len(loose) > 20 else "")))
    except Exception as exc:
        result.warnings.append(_tr(
            "grid_builder.report_dc_terminals_error", error=exc))

    # Substations the data gives no line. A substation shares a bus only
    # within the station radius (Phase 1), and lines reach it through the
    # clustering above, so one whose lines OSM does not map would stay an
    # island and be dropped with its generation. It joins the nearest substation with lines within the general
    # snap, as every substation did before, and the report names it.
    try:
        joined = _join_lineless_substations(
            state, result, substation_groups, snap_threshold_km, untagged_subs)
        if joined:
            result.warnings.append(_tr(
                "grid_builder.report_substations_joined", count=len(joined),
                names=", ".join(joined[:20]) + (" …" if len(joined) > 20 else "")))
    except Exception as exc:
        result.warnings.append(_tr(
            "grid_builder.report_substations_joined_error", error=exc))

    # A line end whose lines all ran inside its station (busbar or gantry
    # spans mapped as lines) is left with nothing once the station's buses are
    # one bus. Dropped here, it gets no transformer from the next step and no
    # share of demand.
    try:
        stray = _unused_buses(model.state) - result.substation_bus_ids
        for bid in stray:
            model.state.buses.pop(bid, None)
        if stray:
            logger.info("Grid build: dropped %d line-end bus(es) left without "
                        "a line inside their station", len(stray))
    except Exception as exc:
        result.warnings.append(_tr(
            "grid_builder.report_bus_clustering_error", error=exc))

    # The buses without a stated frequency take that of their network now,
    # so that the transformers below join buses of one frequency only
    try:
        _propagate_stated_frequency(model.state)
    except Exception as exc:
        result.warnings.append(_tr(
            "grid_builder.report_frequency_error", error=exc))

    # Tie co-located voltage levels with a transformer. This is NOT the
    # star-coupling fabrication (which reaches across a whole node): it only
    # connects buses of DIFFERENT voltage that sit at the SAME station
    # (within station_radius_km) — i.e. the transformer that physically
    # exists there. Without it a substation's 66/220 kV buses stay
    # electrically separate, fragmenting the real OSM grid by voltage level.
    try:
        vt = _connect_colocated_voltage_levels(
            model.state, result, station_radius_km, stations=substations,
        )
        if vt:
            result.warnings.append(_tr(
                "grid_builder.report_voltage_coupling_inserted", count=vt))
    except Exception as exc:
        result.warnings.append(_tr(
            "grid_builder.report_voltage_coupling_error", error=exc))

    # ── Generation islands ────────────────────────────────────────────────
    # A plant whose connection line OSM does not map stays on a bus of its
    # own (or on a substation without lines) that no line reaches, and the
    # isolated-component clean-up would take it away. Its units join the
    # nearest bus of a component with lines, as a substation without lines
    # does (Phase 8.3); the report names each with the distance.
    try:
        with_bus = {b.parent_node for b in model.state.buses.values()}
        joined = _join_generation_islands(model.state)
        result.emptied_nodes |= with_bus - {
            b.parent_node for b in model.state.buses.values()}
        if joined:
            result.warnings.append(_tr(
                "grid_builder.report_generation_islands_joined", count=len(joined),
                names="; ".join(joined[:20]) + (" …" if len(joined) > 20 else "")))
    except Exception as exc:
        result.warnings.append(_tr(
            "grid_builder.report_generation_islands_error", error=exc))

    # ── Frequency consistency ─────────────────────────────────────────────
    # Every bus must carry a mains frequency. OSM states it on a part of the
    # elements; the rest take that of their network, and the 50/60 Hz map's
    # only where the data states none. What the data states is kept: a branch
    # joining two frequencies is named, not resolved by overwriting one side.
    try:
        from_map, conflicts = _repair_frequency_consistency(model.state)
        if from_map:
            result.warnings.append(_tr(
                "grid_builder.report_frequency_from_map", count=from_map))
        if conflicts:
            result.warnings.append(_tr(
                "grid_builder.report_frequency_conflicts", count=len(conflicts),
                names="; ".join(conflicts[:20])
                + (" …" if len(conflicts) > 20 else "")))
        if two_frequency_stations:
            result.warnings.append(_tr(
                "grid_builder.report_two_frequency_stations",
                count=len(two_frequency_stations),
                names="; ".join(two_frequency_stations[:20])
                + (" …" if len(two_frequency_stations) > 20 else "")))
    except Exception as exc:
        result.warnings.append(_tr(
            "grid_builder.report_frequency_error", error=exc))

    # ── Back-to-back stations ─────────────────────────────────────────────
    # Once every bus has its frequency: the stations of the bundled register
    # that join two of them take their frequency converter, and its other
    # back-to-back stations at buses of the network are named.
    try:
        placed, named = _place_registered_stations(
            model.state, result, station_radius_km, snap_threshold_km)
        if placed:
            result.warnings.append(_tr(
                "grid_builder.report_registered_stations_placed",
                count=len(placed), names="; ".join(placed[:20])
                + (" …" if len(placed) > 20 else "")))
        if named:
            result.warnings.append(_tr(
                "grid_builder.report_registered_stations_named",
                count=len(named), km=f"{snap_threshold_km:g}",
                names="; ".join(named[:20])
                + (" …" if len(named) > 20 else "")))
    except Exception as exc:
        result.warnings.append(_tr(
            "grid_builder.report_registered_stations_error", error=exc))

    return result


def _converter_rating_mw(feature) -> float:
    """The rating the data states for a converter feature, 0 when none.

    An OSM feature is read from its ``rating`` tag: a fetch stored by an
    earlier version carries 100 MW for a converter without one.
    """
    if feature is None:
        return 0.0
    tags = getattr(feature, "raw_tags", None) or {}
    if "power" in tags:
        from esfex.visualization.workflows.grid_mapping_fetchers import (
            _parse_capacity_tag,
        )
        return float(_parse_capacity_tag(str(tags.get("rating", ""))) or 0.0)
    return float(getattr(feature, "capacity_mw", 0.0) or 0.0)


def _rate_registered_dc_links(state, result, station_radius_km: float) -> list[str]:
    """Give the HVDC links of the bundled register their rated power.

    A built link is a registered one when its two ends lie within
    ``station_radius_km`` of the two converter stations of that link and of
    no other. The register states the power of the link as a whole. The
    lines the data draws for it, whatever their circuits, poles and parts,
    keep their proportions and are scaled so that together they carry that
    power from end to end, no two buses being joined by more than it. A link
    with a line whose rating the data states is left alone.

    Returns one text per link rated.
    """
    from collections import defaultdict

    import networkx as nx

    from esfex.utils.infrastructure_register import registered_links

    buses = state.buses
    pairs: dict[frozenset, list] = defaultdict(list)
    for ln in state.transmission_lines:
        if (not getattr(ln, "decorative", False) and ln.from_bus != ln.to_bus
                and ln.from_bus in buses and ln.to_bus in buses
                and is_dc(buses[ln.from_bus]) and is_dc(buses[ln.to_bus])):
            pairs[frozenset((ln.from_bus, ln.to_bus))].append(ln)
    net = nx.Graph()
    for pair, lines in pairs.items():
        net.add_edge(*sorted(pair), capacity=sum(
            float(ln.capacity_mw or 0.0) for ln in lines))

    def near(bid, station) -> bool:
        b = buses[bid]
        return _haversine_km(b.latitude, b.longitude, *station) <= station_radius_km

    rated: list[str] = []
    for part in list(nx.connected_components(net)):
        ends = sorted(bid for bid in part if net.degree(bid) == 1)
        if len(ends) != 2:
            continue
        a, b = ends
        found = [link for link in registered_links()
                 if (near(a, link.stations[0]) and near(b, link.stations[1]))
                 or (near(b, link.stations[0]) and near(a, link.stations[1]))]
        if len(found) != 1:
            continue
        link = found[0]
        edges = [frozenset(e) for e in net.subgraph(part).edges]
        if any(ln.line_id in result.rated_line_ids
               for e in edges for ln in pairs[e]):
            continue
        carried = nx.maximum_flow_value(net.subgraph(part), a, b)
        if carried <= 0:
            continue
        for e in edges:
            total = net.edges[tuple(e)]["capacity"]
            if total <= 0:
                continue
            k = min(link.rated_mw / carried, link.rated_mw / total)
            for ln in pairs[e]:
                ln.capacity_mw = float(ln.capacity_mw or 0.0) * k
        rated.append(f"{link.name}: {link.rated_mw:,.0f} MW ({link.asset_id})")
    return rated


def _place_registered_stations(state, result, station_radius_km: float,
                               reach_km: float) -> tuple[list[str], list[str]]:
    """Place the frequency converter stations of the bundled register, and
    name its other back-to-back stations at buses of the network.

    A back-to-back station has no DC line in the data, so it gets no
    converter with the DC links, and PyPSA-Eur and PyPSA-Earth build none.
    One that joins two frequencies (Sakuma, Japan: 50 and 60 Hz) has its two
    sides on buses the build keeps apart, and takes a frequency converter of
    the station's rated power between them. On each side that is the AC bus
    of the side's frequency whose voltage is closest to the one the register
    states for the side (the nearest on a tie, or when it states none),
    among those within ``station_radius_km`` of the station or, when the
    station has none of that frequency, within ``reach_km``. Only a bus with
    a line, a transformer or a unit on it counts: Sakuma's own 60 Hz bus has
    none, its 60 Hz lines ending at a switching station 1.1 km from it.

    A station at buses of the network is named instead, with its ratings,
    the frequencies of its sides and the AC buses at it, when its two sides
    are of one frequency, when its sources state more than one rating, or
    when the network has no bus of one of its frequencies in reach. Of a
    station of one frequency the data do not say which lines and
    transformers belong to each side: at Châteauguay, Canada, the line to
    New York is drawn into the 735 kV yard of Québec's network.

    Returns ``(placed, named)``, one text per station.
    """
    from esfex.utils.infrastructure_register import registered_stations

    buses = state.buses
    unused = _unused_buses(state)
    ac = [(bid, b) for bid, b in buses.items()
          if bid not in unused and not is_dc(b) and (b.voltage_kv or 0) > 0]
    joined = {frozenset((c.from_bus, c.to_bus)) for c in state.freq_converters}

    def label(bid) -> str:
        b = buses[bid]
        hz = f", {float(b.frequency_hz):g} Hz" if (b.frequency_hz or 0) > 0 else ""
        return f"{b.name or bid} ({float(b.voltage_kv):g} kV{hz})"

    placed: list[str] = []
    named: list[str] = []
    for station in registered_stations():
        near = sorted(
            (d, bid) for bid, b in ac
            if (d := _haversine_km(*station.place, b.latitude, b.longitude))
            <= max(station_radius_km, reach_km))
        at_station = [bid for d, bid in near if d <= station_radius_km]
        if not at_station:
            continue

        def side(hz: float, kv: float, near=near):
            for reach in (station_radius_km, reach_km):
                hits = [(abs(float(buses[bid].voltage_kv) - kv) if kv > 0 else 0.0,
                         d, bid)
                        for d, bid in near
                        if d <= reach
                        and abs(float(buses[bid].frequency_hz or 0) - hz) <= 0.5]
                if hits:
                    return min(hits)[2]
            return None

        ends = [None, None]
        if station.joins_two_frequencies and station.rated_mw > 0:
            ends = [side(hz, kv) for hz, kv in zip(
                station.frequency_hz, station.voltage_kv)]
        if None in ends:
            mw = " / ".join(f"{r:,.0f}" for r in station.ratings_mw)
            hz = "/".join(f"{f:g}" for f in dict.fromkeys(station.frequency_hz)
                          if f > 0)
            stated = ", ".join(
                text for text in (f"{mw} MW" if mw else "", f"{hz} Hz" if hz else "")
                if text)
            named.append(
                station.name + (f": {stated}" if stated else "") + "; "
                + ", ".join(label(bid) for bid in at_station[:6])
                + (" …" if len(at_station) > 6 else "")
                + f" ({station.asset_id})")
            continue
        if frozenset(ends) in joined:
            continue
        a, b = ends
        state.freq_converters.append(GuiFrequencyConverter(
            name=station.name, from_bus=a, to_bus=b,
            from_node=buses[a].parent_node, to_node=buses[b].parent_node,
            from_frequency_hz=station.frequency_hz[0],
            to_frequency_hz=station.frequency_hz[1],
            rated_power_mva=station.rated_mw,
            latitude=station.place[0], longitude=station.place[1],
        ))
        joined.add(frozenset(ends))
        result.freq_converters_added += 1
        placed.append(f"{station.name}: {station.rated_mw:,.0f} MW, {label(a)} ↔ "
                      f"{label(b)} ({station.asset_id})")
    return placed, named


def _connect_dc_terminals(state, result, station_radius_km: float,
                          stations: list = ()) -> tuple[list[str], list[str]]:
    """Join each end of a direct-current link to the AC network with a
    converter.

    A DC line or cable runs between two converter stations. PyPSA-Earth adds
    a converter between the DC bus of a station and the AC bus of the
    closest voltage there (``get_converters``), and keeps each chain of DC
    lines as one link between its end points (``simplify_links``). The same
    here: a DC bus that DC lines reach from one side only is an end of the
    link, and takes a converter to the AC bus of the closest voltage within
    ``station_radius_km`` (the nearest on a tie). A DC bus two lines meet at
    is a point the link passes, a cable landing for instance, and takes
    none, whatever AC substation lies beside it.

    At a station whose AC buses state two frequencies, a link whose other
    ends run at one of them takes the bus of the other: that is what the
    station is for (Shin-Shinano, Japan, reached from the 60 Hz side at Hida;
    Foz do Iguaçu, Brazil, whose link sends Itaipu's 50 Hz generation to the
    60 Hz grid). An end whose frequency the data does not state has that of
    the 50/60 Hz map.

    The converter is rated as the DC lines it serves, so that the link is
    limited by its lines alone, unless a converter of the data (``stations``,
    the ``power=converter`` features at DC line ends) within the station
    radius states a rating; that feature also names it. An end with a
    converter already is left alone.

    Returns ``(connected, loose)``: one text per converter added, and one per
    end without an AC bus in its station, which stays unconnected.
    """
    from collections import defaultdict

    buses = state.buses
    neighbours: dict = defaultdict(set)
    line_mw: dict = defaultdict(float)
    for ln in state.transmission_lines:
        if getattr(ln, "decorative", False):
            continue
        a, b = buses.get(ln.from_bus), buses.get(ln.to_bus)
        if a is None or b is None or a is b or not (is_dc(a) and is_dc(b)):
            continue
        neighbours[ln.from_bus].add(ln.to_bus)
        neighbours[ln.to_bus].add(ln.from_bus)
        for bid in (ln.from_bus, ln.to_bus):
            line_mw[bid] += float(ln.capacity_mw or 0.0)
    served = {bid for c in state.acdc_converters for bid in (c.from_bus, c.to_bus)}
    ac = [(bid, b) for bid, b in buses.items()
          if not is_dc(b) and (b.voltage_kv or 0) > 0]

    # The AC buses in the station of each end of a link, and the frequencies
    # they state
    near: dict = {}
    for bid in sorted(neighbours):
        if len(neighbours[bid]) != 1:
            continue
        b = buses[bid]
        near[bid] = [(d, oid) for oid, o in ac
                     if (d := _haversine_km(b.latitude, b.longitude,
                                            o.latitude, o.longitude))
                     <= station_radius_km]
    stated = {bid: {float(buses[oid].frequency_hz) for _, oid in hits
                    if (buses[oid].frequency_hz or 0) > 0}
              for bid, hits in near.items()}

    def other_ends(start) -> set:
        """The ends of the link *start* belongs to, but for *start*."""
        seen, stack = {start}, [start]
        while stack:
            for y in neighbours[stack.pop()] - seen:
                seen.add(y)
                stack.append(y)
        return (seen & near.keys()) - {start}

    connected: list[str] = []
    loose: list[str] = []
    for bid, hits in near.items():
        if bid in served:
            continue
        b = buses[bid]
        hz = ""
        if len(stated[bid]) == 2:
            far = {f for e in other_ends(bid) if len(stated[e]) < 2
                   for f in (stated[e] or {infer_frequency_hz(
                       buses[e].latitude, buses[e].longitude)})}
            across = stated[bid] - far
            if len(across) == 1:
                hits = [(d, oid) for d, oid in hits
                        if buses[oid].frequency_hz in across]
                hz = f"{min(across):g} Hz, "
        best = min(((abs(float(buses[oid].voltage_kv) - float(b.voltage_kv or 0)), d, oid)
                    for d, oid in hits), default=None)
        label = f"{b.name or bid} ({float(b.voltage_kv or 0):g} kV)"
        if best is None:
            loose.append(label)
            continue
        _, dist, oid = best
        o = buses[oid]
        feature = min(
            (f for f in stations if _haversine_km(
                b.latitude, b.longitude, f.latitude, f.longitude)
             <= station_radius_km),
            key=lambda f: _haversine_km(
                b.latitude, b.longitude, f.latitude, f.longitude),
            default=None)
        rated = _converter_rating_mw(feature) or line_mw[bid]
        state.acdc_converters.append(GuiACDCConverter(
            name=(getattr(feature, "name", "") or f"Converter {b.name or bid}"),
            from_bus=oid, to_bus=bid,
            from_node=o.parent_node, to_node=b.parent_node,
            from_voltage_kv=float(o.voltage_kv),
            dc_voltage_kv=float(b.voltage_kv or 0.0),
            rated_power_mva=rated,
            latitude=b.latitude, longitude=b.longitude,
        ))
        result.acdc_converters_added += 1
        connected.append(
            f"{label} → {o.name or oid} ({float(o.voltage_kv):g} kV, {hz}"
            f"{rated:,.0f} MW)")
    return connected, loose


def _join_lineless_substations(state, result, groups, snap_km: float,
                               untagged: set = frozenset()) -> list[str]:
    """Join each substation that no line or transformer to another bus
    reaches to the nearest substation bus a line reaches, within
    ``snap_km``: of its voltage (within 10 %), or of any voltage when the
    data gives it none (``untagged``), and never of another known
    frequency. Its generators, batteries,
    transformers and converters move to that bus, and a transformer left
    inside the bus is dropped. A converter station whose AC lines the data
    does not join to the rest (Imabetsu, Japan: the station's own busbars
    only) takes its DC link with it to the bus where the lines arrive.
    Returns one "name → bus (km)" entry per substation joined.
    """
    from esfex.visualization.data.geo_asset_parser import _haversine_km

    buses = state.buses
    reached: set = set()
    for br in state.transmission_lines:
        if not getattr(br, "decorative", False):
            reached.update((getattr(br, "from_bus", None), getattr(br, "to_bus", None)))
    targets = [bid for bid in result.substation_bus_ids
               if bid in reached and bid in buses]
    if not targets:
        return []
    remap: dict[str, str] = {}
    joined: list[str] = []
    for name, bids in groups:
        own = [b for b in dict.fromkeys(bids) if b in buses]
        if not own or any(b in reached or b in remap for b in own):
            continue
        # A transformer to a bus outside the substation connects it too
        mine = set(own)
        if any((tr.from_bus in mine) != (tr.to_bus in mine)
               for tr in state.transformers):
            continue
        hits = []
        for bid in own:
            b = buses[bid]
            best = None
            for tid in targets:
                t = buses[tid]
                if bid not in untagged and b.voltage_kv > 0 and t.voltage_kv > 0 and not (
                        0.9 <= t.voltage_kv / b.voltage_kv <= 1.1):
                    continue
                if frequencies_differ(b.frequency_hz, t.frequency_hz):
                    continue
                d = _haversine_km(b.latitude, b.longitude, t.latitude, t.longitude)
                if d <= snap_km and (best is None or d < best[0]):
                    best = (d, tid)
            if best is not None:
                remap[bid] = best[1]
                hits.append(best)
        if hits:
            d, tid = min(hits)
            joined.append(f"{name or own[0]} → {buses[tid].name or tid} ({d:.1f} km)")
    if not remap:
        return []
    for tr in state.transformers:
        tr.from_bus = remap.get(tr.from_bus, tr.from_bus)
        tr.to_bus = remap.get(tr.to_bus, tr.to_bus)
        tr.from_node = buses[tr.from_bus].parent_node
        tr.to_node = buses[tr.to_bus].parent_node
    state.transformers = [tr for tr in state.transformers if tr.from_bus != tr.to_bus]
    for name in ("acdc_converters", "freq_converters"):
        convs = getattr(state, name, None) or []
        for c in convs:
            c.from_bus = remap.get(c.from_bus, c.from_bus)
            c.to_bus = remap.get(c.to_bus, c.to_bus)
        if convs:
            setattr(state, name, [c for c in convs if c.from_bus != c.to_bus])
    for coll in ("generators", "batteries", "electrolyzers"):
        for obj in (getattr(state, coll, None) or {}).values():
            if getattr(obj, "bus", None) in remap:
                obj.bus = remap[obj.bus]
                if hasattr(obj, "node"):
                    obj.node = buses[obj.bus].parent_node
    for old in remap:
        buses.pop(old, None)
    return joined


def _join_generation_islands(state) -> list[str]:
    """Move the units of each generation island to the network.

    A generation island is a connected component (lines, transformers,
    converters) with no transmission line whose buses carry only generators,
    batteries or electrolyzers. Its units go to the nearest bus of a
    component with lines, at any distance, and its buses and transformers
    are removed; no line is added. The plant exists and the data lacks its
    connection: PyPSA-Eur and PyPSA-Earth likewise give every plant to the
    nearest bus of the network, with no distance bound inside the country.
    Returns one text per island, ``"name (MW) → bus (km)"``.
    """
    from collections import defaultdict

    from esfex.visualization.data.geo_asset_parser import _haversine_km

    buses = state.buses
    adj: dict = defaultdict(set)
    line_buses: set = set()
    for ln in state.transmission_lines:
        if getattr(ln, "decorative", False):
            continue
        line_buses.update((ln.from_bus, ln.to_bus))
    for br in (list(state.transmission_lines) + list(state.transformers)
               + list(getattr(state, "acdc_converters", None) or [])
               + list(getattr(state, "freq_converters", None) or [])):
        if getattr(br, "decorative", False):
            continue
        u, v = br.from_bus, br.to_bus
        if u in buses and v in buses and u != v:
            adj[u].add(v)
            adj[v].add(u)
    comp_of: dict = {}
    comps: list = []
    for b in buses:
        if b in comp_of:
            continue
        stack, members = [b], []
        while stack:
            x = stack.pop()
            if x in comp_of:
                continue
            comp_of[x] = len(comps)
            members.append(x)
            stack.extend(adj[x])
        comps.append(members)
    grid_comps = {comp_of[x] for x in line_buses if x in comp_of}
    # A unit connects to an AC bus: a DC bus is a point of a link
    grid = [b for b in buses if comp_of[b] in grid_comps and not is_dc(buses[b])]
    if not grid:
        return []

    units = [(coll, u) for coll in ("generators", "batteries", "electrolyzers")
             for u in (getattr(state, coll, None) or {}).values()]
    on_bus: dict = defaultdict(list)
    for coll, u in units:
        if getattr(u, "bus", None) in buses:
            on_bus[u.bus].append((coll, u))
    converters = {b for c in (list(getattr(state, "acdc_converters", None) or [])
                              + list(getattr(state, "freq_converters", None) or []))
                  for b in (c.from_bus, c.to_bus)}

    def mw(u):
        return float(getattr(u, "rated_power", 0) or 0) * int(getattr(u, "num_units", 1) or 1)

    joined: list[str] = []
    remove: set = set()
    for members in comps:
        mem = set(members)
        if mem & line_buses or mem & converters:
            continue
        here = [cu for b in members for cu in on_bus.get(b, [])]
        if not here:
            continue
        best = None
        for bid in members:
            b = buses[bid]
            for tid in grid:
                t = buses[tid]
                d = _haversine_km(b.latitude, b.longitude, t.latitude, t.longitude)
                if best is None or d < best[0]:
                    best = (d, tid)
        gens = [u for coll, u in here if coll == "generators"]
        first = (gens or [u for _, u in here])[0]
        label = getattr(first, "name", "") or getattr(first, "instance_id", "")
        if len(here) > 1:
            label += f" and {len(here) - 1} more"
        total = sum(mw(u) for _, u in here)
        dist, tid = best
        joined.append(
            f"{label} ({total:,.1f} MW) → {buses[tid].name or tid} ({dist:.1f} km)")
        target = buses[tid]
        for _, u in here:
            u.bus = tid
            if hasattr(u, "node"):
                u.node = target.parent_node
        remove |= mem
    if remove:
        state.transformers = [t for t in state.transformers
                              if t.from_bus not in remove and t.to_bus not in remove]
        state.transmission_lines = [ln for ln in state.transmission_lines
                                    if ln.from_bus not in remove and ln.to_bus not in remove]
        for bid in remove:
            buses.pop(bid, None)
    return joined


def _unused_buses(state) -> set:
    """The buses no line, transformer or converter touches and that carry no
    generator, battery or electrolyzer."""
    touched: set = set()
    for br in (list(state.transmission_lines) + list(state.transformers)
               + list(getattr(state, "acdc_converters", None) or [])
               + list(getattr(state, "freq_converters", None) or [])):
        if not getattr(br, "decorative", False):
            touched.update((getattr(br, "from_bus", None), getattr(br, "to_bus", None)))
    for coll in ("generators", "batteries", "electrolyzers"):
        touched.update(getattr(u, "bus", None)
                       for u in (getattr(state, coll, None) or {}).values())
    return {bid for bid in state.buses if bid not in touched}


def _ac_branches(state):
    """Adjacency of the AC buses through lines and transformers (converters
    are not branches: they join the networks of two frequencies), and the
    branches as ``(bus_a, bus_b, branch)``."""
    from collections import defaultdict

    buses = state.buses
    adj: dict[str, set[str]] = defaultdict(set)
    edges = []
    for br in list(state.transmission_lines) + list(state.transformers):
        if getattr(br, "decorative", False):
            continue
        a, b = br.from_bus, br.to_bus
        if (a in buses and b in buses and a != b
                and not is_dc(buses[a]) and not is_dc(buses[b])):
            adj[a].add(b)
            adj[b].add(a)
            edges.append((a, b, br))
    return adj, edges


def _propagate_stated_frequency(state) -> int:
    """Give each AC bus whose frequency is unknown (0) that of the nearest
    bus, in branches, whose frequency is known. Returns the number given."""
    from collections import deque

    buses = state.buses
    adj, _ = _ac_branches(state)
    queue = deque(bid for bid, b in buses.items()
                  if (b.frequency_hz or 0) > 0 and not is_dc(b))
    given = 0
    while queue:
        x = queue.popleft()
        for y in adj[x]:
            if not (buses[y].frequency_hz or 0) > 0:
                buses[y].frequency_hz = buses[x].frequency_hz
                queue.append(y)
                given += 1
    return given


def _repair_frequency_consistency(state) -> tuple[int, list[str]]:
    """Give every bus a mains frequency, keeping the one its data states.

    A synchronous area runs at one frequency; the 50 Hz and 60 Hz sides of a
    country meet only through converters. OSM states ``frequency`` on a part
    of the elements (about a third of Japan's buses). A bus whose frequency
    the data does not state takes that of the nearest bus, in branches,
    whose frequency it does, through AC lines and transformers. An area
    where the data states none takes the frequency of the 50/60 Hz map at
    most of its buses (a bus on its own, that at its place).

    A frequency the data states is never overwritten. Setting each area to
    its majority frequency turned Japan's west to 50 Hz, overwriting 1,914
    buses tagged 60 Hz, because a few branches join the two sides. A line or
    transformer between buses of two frequencies (an OSM tag error, or a
    converter the data does not show) is kept as the data gives it and
    named in the report.

    Generators, batteries and lines take the frequency of their bus.
    Returns ``(from_map, conflicts)``: the number of buses whose frequency
    came from the map, and one entry per branch joining two frequencies.
    """
    from collections import Counter

    buses = state.buses
    _propagate_stated_frequency(state)
    adj, edges = _ac_branches(state)

    # An AC area without any stated frequency: the map's, by majority
    from_map = 0
    seen: set[str] = set()
    for seed, bus in buses.items():
        if seed in seen or is_dc(bus) or (bus.frequency_hz or 0) > 0:
            continue
        comp, stack = [], [seed]
        while stack:
            x = stack.pop()
            if x in seen:
                continue
            seen.add(x)
            comp.append(x)
            stack.extend(adj[x] - seen)
        freq = Counter(
            infer_frequency_hz(buses[b].latitude, buses[b].longitude)
            for b in comp).most_common(1)[0][0]
        for b in comp:
            buses[b].frequency_hz = freq
        from_map += len(comp)
    # A direct-current bus carries the frequency of its place
    for bus in buses.values():
        if not (bus.frequency_hz or 0) > 0:
            bus.frequency_hz = infer_frequency_hz(bus.latitude, bus.longitude)

    conflicts = []
    for a, b, br in edges:
        fa, fb = buses[a].frequency_hz, buses[b].frequency_hz
        if frequencies_differ(fa, fb):
            label = getattr(br, "name", "") or getattr(br, "line_id", "")
            conflicts.append(
                f"{label} ({buses[a].name or a} {fa:g} Hz – "
                f"{buses[b].name or b} {fb:g} Hz)")

    # Equipment runs at the frequency of the bus it connects to, and a line
    # at that of its first bus
    for ln in state.transmission_lines:
        b = buses.get(ln.from_bus) or buses.get(ln.to_bus)
        if b is not None and b.frequency_hz and (
                getattr(ln, "current_type", "AC") != "DC"
                or not (ln.frequency_hz or 0) > 0):
            ln.frequency_hz = b.frequency_hz
    for gen in state.generators.values():
        b = buses.get(gen.bus)
        if b is not None and b.frequency_hz:
            gen.frequency_hz = b.frequency_hz
    for bat in state.batteries.values():
        b = buses.get(bat.bus)
        if b is not None and b.frequency_hz:
            bat.frequency_hz = b.frequency_hz
    return from_map, conflicts


def _feature_length_km(feature: GridFeature) -> float:
    """Length of a line feature along its geometry, in km."""
    coords = feature.line_coords or []
    return sum(_haversine_km(coords[i][0], coords[i][1],
                             coords[i + 1][0], coords[i + 1][1])
               for i in range(len(coords) - 1))


def _line_pu_params(voltage_kv: float, length_km: float,
                    num_circuits: int = 1,
                    base_mva: float = 100.0) -> tuple[float, float, float]:
    """(R, X, B) p.u. on the system base *base_mva* of a line of
    *num_circuits* circuits in parallel: the standard line type of its
    voltage, series values divided by N and the shunt one multiplied by N."""
    r_pu, x_pu, b_pu = estimate_line_pu_params(voltage_kv, length_km, base_mva)
    n = max(1, int(num_circuits or 1))
    return r_pu / n, x_pu / n, b_pu * n


# ── Voltage levels the data itself uses ──────────────────────────────

# Two tagged levels this close are one level (rounding, 230 vs 220 aside).
_SAME_LEVEL_RATIO = 1.02
# A station's HV level no line carries is snapped to a line level this close.
_OFF_STANDARD_RATIO = 1.30
# A station's tag is overruled by its lines only when this many agree.
_MIN_CONSENSUS_LINES = 2


def _tag_levels(feat: GridFeature) -> list[float]:
    """Every voltage level a feature's ``voltage`` tag lists (kV)."""
    from esfex.visualization.workflows.grid_mapping_fetchers import (
        _parse_voltage_tag,
    )
    raw = (getattr(feat, "raw_tags", None) or {}).get("voltage", "")
    levels = _parse_voltage_tag(str(raw)) if raw else []
    if not levels:
        levels = [v for v in (feat.voltage_kv, feat.voltage_kv_secondary)
                  if (v or 0) > 0]
    return levels


_NAME_KV = re.compile(
    r"((?:\d+(?:[.,]\d+)?\s*/\s*)*\d+(?:[.,]\d+)?)\s*kV\b", re.IGNORECASE)


def _name_levels(name: str) -> list[float]:
    """Voltage levels a feature's name states, e.g. "Taguasco 13.8 kV" →
    [13.8], "Sub 220/110 kV" → [220, 110]."""
    out = []
    for m in _NAME_KV.finditer(name or ""):
        for part in m.group(1).split("/"):
            try:
                v = float(part.strip().replace(",", "."))
            except ValueError:
                continue
            if v > 0:
                out.append(v)
    return out


def _same_level(a: float, b: float, ratio: float = _SAME_LEVEL_RATIO) -> bool:
    return a > 0 and b > 0 and max(a, b) / min(a, b) <= ratio


def _country_mv_level(features) -> float:
    """The standard medium-voltage level the fetched data uses most (lines,
    stations, transformers), or 0 when it tags none."""
    from collections import Counter

    from esfex.visualization.workflows.grid_mapping_fetchers import _MV_CEILING_KV
    from esfex.visualization.workflows.voltage_standards import is_standard_kv
    counts: Counter = Counter()
    for f in features:
        if f.feature_type in ("line", "substation", "transformer"):
            for v in _tag_levels(f):
                if 10.0 <= v < _MV_CEILING_KV and is_standard_kv(v):
                    counts[round(v, 1)] += 1
    return counts.most_common(1)[0][0] if counts else 0.0


def _resolve_uncarried_level(st, v: float, others, carried,
                             data_levels) -> tuple[str, float, str]:
    """Resolve a station's HV level ``v`` that no line in the data carries.

    In order:

    1. **name_level**: the station's name states another level ("Taguasco
       13.8 kV" tagged 138 kV): the tag is mistyped, the name wins;
    2. a name that repeats the tag ("Ciudad Libertad 138 kV") means an HV
       level was intended, so no decimal slip: go to 4;
    3. **decimal_slip**: ``v`` / 10 (or × 10) is a standard nominal voltage
       the data uses, and the station is tagged ``distribution`` /
       ``minor_distribution`` or ``v`` itself is not a standard voltage;
    4. **off_standard_level**: the nearest level the lines carry, within
       30 %.

    Returns ``(rule, kv, detail)``, with an empty rule when nothing applies.
    """
    from esfex.visualization.workflows.voltage_standards import is_standard_kv

    names = _name_levels(st.name)
    named = [n for n in names if not _same_level(n, v)
             and not any(_same_level(n, x) for x in others)]
    if named:
        n = min(named, key=lambda x: abs(math.log(x / v)))
        return ("name_level", n,
                _tr("grid_builder.voltage_detail_name_level", kv=f"{n:g}"))
    corroborated = any(_same_level(n, v) for n in names)
    role = (getattr(st, "raw_tags", None) or {}).get("substation", "")
    mv_role = role in ("distribution", "minor_distribution")
    if not corroborated and (mv_role or not is_standard_kv(v)):
        for w in (v / 10.0, v * 10.0):
            if is_standard_kv(w) and any(_same_level(w, d) for d in data_levels):
                detail = (
                    _tr("grid_builder.voltage_detail_decimal_slip_role",
                        kv=f"{w:g}", role=role) if mv_role
                    else _tr("grid_builder.voltage_detail_decimal_slip_off_standard",
                             kv=f"{w:g}", tagged=f"{v:g}"))
                return ("decimal_slip", round(w, 3), detail)
    best = min(carried, key=lambda c: abs(math.log(c / v)))
    if max(best, v) / min(best, v) <= _OFF_STANDARD_RATIO:
        return ("off_standard_level", best,
                _tr("grid_builder.voltage_detail_off_standard_level",
                    levels=", ".join(f"{c:g}"
                                     for c in sorted(carried, reverse=True))))
    return "", v, ""


def _reconcile_station_voltages(stations, lines, station_radius_km: float,
                                decisions: list,
                                data_levels: set[float] | None = None) -> list:
    """Make substations' and transformers' HV levels agree with the lines.

    Lines are the most numerous and most consistently tagged OSM power
    features, so where a station's tag disagrees with them the lines win:

    * **line consensus**: a station tagged with one HV level whose own lines
      (at least two whose end lies within ``station_radius_km`` and nearer to
      it than to any other station) all carry another single level, none of
      them its own, takes the lines' level;
    * **level no line carries** (e.g. 132 or 138 kV in a 220/110 kV
      country): see :func:`_resolve_uncarried_level`; ``data_levels`` are the
      levels tagged anywhere in the data (default: the lines' and stations').

    Medium voltage (below 60 kV) is left as tagged: generator terminals and
    distribution levels legitimately have no lines in a transmission fetch.
    Returns the station list with corrected copies; inputs are not mutated.
    Each correction is appended to ``decisions``.
    """
    import dataclasses
    from collections import defaultdict

    from esfex.visualization.workflows.grid_mapping_fetchers import _MV_CEILING_KV

    line_levels: list[list[float]] = []
    line_ends: list[tuple] = []
    carried: set[float] = set()
    for ln in lines:
        lv = [round(v, 1) for v in _tag_levels(ln) if v >= _MV_CEILING_KV]
        if lv:
            line_levels.append(lv)
            coords = ln.line_coords or []
            line_ends.append((coords[0], coords[-1]) if coords else ())
            carried.update(lv)
    if not carried:
        return list(stations)
    if data_levels is None:
        data_levels = {round(v, 2) for f in list(lines) + list(stations)
                       for v in _tag_levels(f)}

    # Each line end belongs to the nearest station within the radius, so a
    # 110 kV station does not borrow the 220 kV lines of the station next door.
    cell = max(station_radius_km, 0.1) / 111.0
    grid: dict[tuple[int, int], list[int]] = defaultdict(list)
    for si, st in enumerate(stations):
        grid[(int(st.latitude // cell), int(st.longitude // cell))].append(si)
    lines_of: dict[int, set[int]] = defaultdict(set)
    for k, pair in enumerate(line_ends):
        for la, lo in pair:
            ci, cj = int(la // cell), int(lo // cell)
            best, best_d = None, station_radius_km
            for di in (-1, 0, 1):
                for dj in (-1, 0, 1):
                    for si in grid.get((ci + di, cj + dj), ()):
                        d = _haversine_km(la, lo, stations[si].latitude,
                                          stations[si].longitude)
                        if d <= best_d:
                            best, best_d = si, d
            if best is not None:
                lines_of[best].add(k)

    out = []
    for si, st in enumerate(stations):
        levels = [v for v in (st.voltage_kv, st.voltage_kv_secondary)
                  if (v or 0) > 0]
        new_levels = list(levels)
        for i, v in enumerate(levels):
            if v < _MV_CEILING_KV:
                continue
            rule, nv, detail = "", v, ""
            # Line consensus: only for a station tagged with this one level.
            if len(levels) == 1:
                ks = lines_of.get(si, set())
                sets = {tuple(sorted(line_levels[k])) for k in ks}
                if (len(ks) >= _MIN_CONSENSUS_LINES and len(sets) == 1
                        and len(next(iter(sets))) == 1):
                    w = next(iter(sets))[0]
                    if not _same_level(v, w, 1.10):
                        rule, nv = "line_consensus", w
                        detail = _tr(
                            "grid_builder.voltage_detail_line_consensus",
                            count=len(ks), kv=f"{w:g}")
            if not rule and not any(_same_level(v, c) for c in carried):
                others = [x for j, x in enumerate(levels) if j != i]
                rule, nv, detail = _resolve_uncarried_level(
                    st, v, others, carried, data_levels)
            if rule:
                new_levels[i] = nv
                decisions.append({
                    "element": st.feature_type, "id": st.osm_id or st.name,
                    "name": st.name, "lat": st.latitude, "lng": st.longitude,
                    "kv": nv, "was": v, "rule": rule, "detail": detail})
        if new_levels != levels:
            hi = max(new_levels)
            lo = min(new_levels) if len(new_levels) > 1 else 0.0
            st = dataclasses.replace(
                st, voltage_kv=hi,
                voltage_kv_secondary=0.0 if _same_level(hi, lo) else lo)
        out.append(st)
    return out


def _propagate_voltage(state, mv_level_kv: float = 0.0,
                       decisions: list | None = None) -> int:
    """Infer the voltage of the buses OSM left untagged from the lines on
    them, instead of defaulting every unknown to 220 kV.

    OSM carries a ``voltage`` tag on a minority of substation polygons, and
    a bus made for a plant or a transformer side has none. Every line the
    builder creates states its voltage (one without is not built), runs at
    that voltage and ends on buses of it, so an untagged bus takes the
    voltage of the lines on it.

    A bus no line reaches gets medium voltage (``mv_level_kv``, the
    country's most common standard MV level, else the standard default for
    its frequency: 33 kV at 50 Hz, 34.5 kV at 60 Hz). Where its whole
    component (transformers, converters) knows no voltage at all, those
    buses are recorded with rule ``isolated_mv`` so the voltage floor keeps
    them.

    ``decisions`` collects one dict per bus whose voltage was assigned.
    Returns the number of buses whose voltage was assigned.
    """
    from collections import defaultdict

    from esfex.visualization.workflows.voltage_standards import mv_default_kv

    buses = state.buses
    notes = decisions if decisions is not None else []
    inc: dict[str, list] = defaultdict(list)
    for ln in state.transmission_lines:
        if getattr(ln, "decorative", False):
            continue
        if ln.from_bus in buses:
            inc[ln.from_bus].append(ln)
        if ln.to_bus in buses:
            inc[ln.to_bus].append(ln)

    nodes = getattr(state, "nodes", None) or []

    def _note(bid, kv, rule, detail=""):
        b = buses[bid]
        pn = b.parent_node
        node = (nodes[pn].name if isinstance(pn, int) and 0 <= pn < len(nodes)
                else "")
        notes.append({"element": "bus", "id": bid, "name": b.name,
                      "node": node, "lat": b.latitude, "lng": b.longitude,
                      "kv": kv, "was": 0.0, "rule": rule, "detail": detail})

    # An untagged bus takes the highest voltage among the lines on it.
    changed = 0
    inferred: set = set()
    for _ in range(len(buses) + 1):
        progressed = False
        for bid, b in buses.items():
            if (b.voltage_kv or 0) > 0:
                continue
            nv = [ln.voltage_kv for ln in inc.get(bid, ())
                  if (ln.voltage_kv or 0) > 0]
            if nv:
                b.voltage_kv = max(nv)
                inferred.add(bid)
                _note(bid, b.voltage_kv, "inferred_from_lines")
                changed += 1
                progressed = True
        if not progressed:
            break

    # Buses no line reaches → medium voltage. Components over every
    # branch kind tell an isolated system from distribution under a known grid.
    unknown = [bid for bid, b in buses.items() if (b.voltage_kv or 0) <= 0]
    if unknown:
        adj: dict[str, set] = defaultdict(set)
        for br in (list(state.transmission_lines) + list(state.transformers)
                   + list(getattr(state, "acdc_converters", []) or [])
                   + list(getattr(state, "freq_converters", []) or [])):
            if getattr(br, "decorative", False):
                continue
            u, v = getattr(br, "from_bus", None), getattr(br, "to_bus", None)
            if u in buses and v in buses and u != v:
                adj[u].add(v)
                adj[v].add(u)
        seen: set = set()
        for start in unknown:
            if start in seen:
                continue
            comp, stack = [], [start]
            while stack:
                x = stack.pop()
                if x in seen:
                    continue
                seen.add(x)
                comp.append(x)
                stack.extend(adj[x] - seen)
            isolated = all((buses[x].voltage_kv or 0) <= 0 for x in comp)
            for x in comp:
                b = buses[x]
                if (b.voltage_kv or 0) > 0:
                    continue
                # The frequency picks the medium-voltage default; a bus whose
                # frequency is not known yet takes the map's
                kv = mv_level_kv or mv_default_kv(
                    b.frequency_hz or infer_frequency_hz(b.latitude, b.longitude))
                b.voltage_kv = kv
                _note(x, kv, "isolated_mv" if isolated else "unreached_mv",
                      _tr("grid_builder.voltage_detail_component",
                          count=len(comp)))
                changed += 1

    # An untagged bus whose lines run at several voltages gets a bus per level
    changed += _split_buses_by_line_voltage(state, inc, inferred, _note)

    # Transformer and converter ratings follow the buses they now sit on.
    for tr in state.transformers:
        for side, attr in (("from_bus", "from_voltage_kv"),
                           ("to_bus", "to_voltage_kv")):
            b = buses.get(getattr(tr, side, None))
            if b is not None and (getattr(tr, attr, 0) or 0) <= 0:
                setattr(tr, attr, b.voltage_kv)
    for cv in getattr(state, "acdc_converters", []) or []:
        ac, dc = buses.get(cv.from_bus), buses.get(cv.to_bus)
        if ac is not None and (cv.from_voltage_kv or 0) <= 0:
            cv.from_voltage_kv = ac.voltage_kv
        if (cv.dc_voltage_kv or 0) <= 0:
            cv.dc_voltage_kv = (dc.voltage_kv if dc is not None
                                else cv.from_voltage_kv)
    return changed


def _split_buses_by_line_voltage(state, inc, inferred, note) -> int:
    """Give each voltage of the lines on an untagged bus a bus of its own.

    A line endpoint snaps to a bus of its own voltage or to one OSM left
    untagged, so an untagged substation (Boca de Jaruco) collects its 220 kV
    and its 110 kV lines on one bus, and a chain of untagged buses between a
    220 and a 110 kV line (TE Nuevitas) ends with a bus whose lines run at
    two voltages. The bus took the highest one, which left the other lines
    joining two voltages with no transformer. Each other voltage now gets a
    bus at the same place, in the same node, and its lines move onto it;
    _connect_colocated_voltage_levels then adds the substation's transformer
    between the levels. Returns the number of buses added.
    """
    import dataclasses

    from esfex.visualization.data.gui_model import EndpointRef

    buses = state.buses
    added = 0
    for bid in sorted(inferred):
        b = buses.get(bid)
        if b is None:
            continue
        by_v: dict[float, list] = {}
        for ln in inc.get(bid, ()):
            v = float(ln.voltage_kv or 0)
            if v > 0 and v != float(b.voltage_kv or 0):
                by_v.setdefault(v, []).append(ln)
        for v, lines in sorted(by_v.items(), reverse=True):
            nid = f"bus_{state._next_bus_id}"
            while nid in buses:
                state._next_bus_id += 1
                nid = f"bus_{state._next_bus_id}"
            state._next_bus_id += 1
            buses[nid] = dataclasses.replace(
                b, bus_id=nid, name=f"{b.name} {v:g} kV" if b.name else nid,
                voltage_kv=v, role="connection", demand_fraction=0.0,
                style=dataclasses.replace(b.style))
            for ln in lines:
                for end, ep in (("from_bus", "from_endpoint"), ("to_bus", "to_endpoint")):
                    if getattr(ln, end) == bid:
                        setattr(ln, end, nid)
                        ref = getattr(ln, ep, None)
                        if ref is not None and ref.element_type == "bus" \
                                and ref.element_id == bid:
                            setattr(ln, ep, EndpointRef("bus", nid))
            note(nid, v, "split_by_line_voltage", b.name or bid)
            added += 1
    return added


# ── Phase 1: Substation → Buses ──────────────────────────────────────


def _create_buses_from_substation(
    state: GuiSystemState,
    sub: GridFeature,
    bus_strategy: str,
    snap_km: float,
    result: ParseResult,
    centroids: dict,
    force_node: int | None,
) -> list[str]:
    """Create bus(es) from a substation feature. Returns list of bus_ids."""
    bus_ids: list[str] = []

    if bus_strategy == "per_voltage" and sub.voltage_kv_secondary > 0:
        # Multi-voltage substation: create one bus per voltage + transformer
        v_high = sub.voltage_kv
        v_low = sub.voltage_kv_secondary

        # High-voltage bus
        props_hv = {
            "voltage_kv": v_high,
            "frequency_hz": sub.frequency_hz,
            "bus_name": f"{sub.name} {v_high:.0f}kV",
        }
        node_idx, bus_hv = _ensure_bus_at(
            state, sub.latitude, sub.longitude,
            f"{sub.name} {v_high:.0f}kV",
            snap_km, result, props=props_hv,
            centroids=centroids, force_node=force_node, infer_frequency=False, dc=False,
        )
        bus_ids.append(bus_hv)

        # Low-voltage bus (slightly offset for visual distinction)
        offset = 0.0005  # ~55 m
        props_lv = {
            "voltage_kv": v_low,
            "frequency_hz": sub.frequency_hz,
            "bus_name": f"{sub.name} {v_low:.0f}kV",
        }
        node_idx_lv, bus_lv = _ensure_bus_at(
            state, sub.latitude + offset, sub.longitude + offset,
            f"{sub.name} {v_low:.0f}kV",
            snap_km * 0.5, result, props=props_lv,
            centroids=centroids, force_node=force_node, infer_frequency=False, dc=False,
        )
        bus_ids.append(bus_lv)

        if bus_hv == bus_lv:
            # Snap collapsed both voltage levels onto a single bus —
            # don't create a transformer to itself.
            return bus_ids

        # Auto-create transformer between the two buses. Size to a realistic
        # bank rating for the HV level — a flat 100 MVA throttles inter-level
        # transfer and starves load in a transmission-only (>=110 kV) model.
        auto_mva = estimate_transformer_mva(v_high)
        ratio = (v_high / v_low) if v_low > 0 else 2.0
        state.transformers.append(GuiTransformer(
            name=f"{sub.name} TR {v_high:.0f}/{v_low:.0f}kV",
            from_bus=bus_hv,
            to_bus=bus_lv,
            from_node=node_idx,
            to_node=node_idx_lv,
            from_voltage_kv=v_high,
            to_voltage_kv=v_low,
            rated_power_mva=auto_mva,
            impedance_pu=estimate_transformer_impedance_pu(
                auto_mva, ratio, system_base_mva(state)),
            losses_fraction=estimate_transformer_losses_fraction(auto_mva),
            latitude=sub.latitude + offset * 0.5,
            longitude=sub.longitude + offset * 0.5,
        ))
        result.transformers_added += 1

    else:
        # Single bus (per_substation or single-voltage). 0 = unknown voltage
        # (OSM often omits it on substation polygons); _propagate_voltage
        # infers it from the connected lines instead of defaulting to 220 kV.
        v = sub.voltage_kv if sub.voltage_kv > 0 else 0.0
        props = {
            "voltage_kv": v,
            "frequency_hz": sub.frequency_hz,
            "bus_name": sub.name or f"Substation Bus",
        }
        _, bus_id = _ensure_bus_at(
            state, sub.latitude, sub.longitude,
            sub.name or "Substation",
            snap_km, result, props=props,
            centroids=centroids, force_node=force_node, infer_frequency=False, dc=False,
        )
        bus_ids.append(bus_id)

    return bus_ids


# ── Phase 2: Generator ───────────────────────────────────────────────


def _create_generator(
    state: GuiSystemState,
    gen: GridFeature,
    snap_km: float,
    result: ParseResult,
    centroids: dict,
    force_node: int | None,
    fuel_remap: dict[str, str] | None = None,
    tech_remap: dict[str, str | None] | None = None,
) -> None:
    """Create a generator instance from a GridFeature."""
    node_idx, bus_id = _ensure_bus_at(
        state, gen.latitude, gen.longitude,
        f"{gen.name} Bus",
        snap_km, result,
        centroids=centroids, force_node=force_node, infer_frequency=False, dc=False,
    )

    # Map fuel to canonical fuel_id and resolve the classified technology.
    # A generator with no detected fuel is routed through the catalog "Other"
    # entry (created in _create_fuels_and_technologies) so it gets a real fuel
    # AND technology instead of a dangling reference with technology_id=None.
    raw_fuel = _gen_raw_fuel(gen)
    mapped_fuel = (fuel_remap or {}).get(raw_fuel, raw_fuel) or "Other"
    tech_key = classify_technology(
        _normalize_fuel_key(raw_fuel), gen.gen_type, gen.technology,
        gen.capacity_mw)
    mapped_tech = (tech_remap or {}).get((tech_key, mapped_fuel))
    if mapped_tech is None:
        # Last-resort: reuse any technology already bound to the mapped fuel.
        mapped_tech = _find_existing_technology(
            state, mapped_fuel, _normalize_fuel_key(mapped_fuel))

    # Determine unit_key from mapped fuel
    fuel_key = mapped_fuel.lower().replace(" ", "_") if mapped_fuel else "gen_mapped"
    unit_key = _unique_unit_key(fuel_key, node_idx, state.generators)
    inst_id = _make_instance_id("gen", unit_key, node_idx, state.generators)

    # Age from the commissioning year if available; a plant still to be
    # commissioned enters service in its year
    initial_age = in_service_year = 0
    if gen.commissioning_year:
        initial_age = datetime.date.today().year - int(gen.commissioning_year)
        if initial_age < 0:
            initial_age, in_service_year = 0, int(gen.commissioning_year)

    # Pull in operating defaults by canonical fuel; never override
    # explicit values from the source.
    #   - min_power: kept as fraction of rated (schema + Julia expect
    #     a fraction; multiplying by rated produces MW absolute, which
    #     Julia then re-multiplies by rated giving an impossible floor
    #     and forcing gen_status=0 in UC mode → silent 70% load shed).
    #   - ramp_up / ramp_down: kept as fraction/hour (Julia semantics).
    #   - start_up_cost: scaled to absolute $ per cold start (schema
    #     expects $/node).
    gen_defaults = estimate_generator_defaults(
        _normalize_fuel_key(mapped_fuel)
    )
    rp = float(gen.capacity_mw or 0)
    min_power_frac = gen_defaults.get("min_power_frac", 0.0)
    start_up_cost = rp * gen_defaults.get("start_up_cost_per_mw", 0.0)

    state.generators[inst_id] = GuiGeneratorInstance(
        instance_id=inst_id,
        unit_key=unit_key,
        name=gen.name,
        gen_type=gen.gen_type or "Non-renewable",
        fuel=mapped_fuel,
        technology_id=mapped_tech,
        source=getattr(gen, "source", "") or "",
        bus=bus_id,
        node=node_idx,
        rated_power=rp,
        initial_age=initial_age,
        in_service_year=in_service_year,
        latitude=gen.latitude,
        longitude=gen.longitude,
        eff_at_rated=gen_defaults.get("eff_at_rated", 0.35),
        eff_at_min=gen_defaults.get("eff_at_min", 0.25),
        min_power=min_power_frac,
        ramp_up=gen_defaults.get("ramp_up_frac", 1.0),
        ramp_down=gen_defaults.get("ramp_down_frac", 1.0),
        min_up=int(gen_defaults.get("min_up_h", 0)),
        min_down=int(gen_defaults.get("min_down_h", 0)),
        start_up_cost=start_up_cost,
        inertia=gen_defaults.get("inertia_s", 0.0),
        life_time=int(gen_defaults.get("life_time_yr", 25)),
        degradation_rate=gen_defaults.get("degradation_rate", 0.0),
    )
    result.generators_added += 1


# ── Phase 3: Battery ─────────────────────────────────────────────────


def _create_battery(
    state: GuiSystemState,
    bat: GridFeature,
    snap_km: float,
    result: ParseResult,
    centroids: dict,
    force_node: int | None,
) -> None:
    """Create a battery instance from a GridFeature."""
    node_idx, bus_id = _ensure_bus_at(
        state, bat.latitude, bat.longitude,
        f"{bat.name} Bus",
        snap_km, result,
        centroids=centroids, force_node=force_node, infer_frequency=False, dc=False,
    )

    unit_key = _unique_unit_key("bat_mapped", node_idx, state.batteries)
    inst_id = _make_instance_id("bat", unit_key, node_idx, state.batteries)

    # Use explicit energy capacity if available, else default 4h duration
    energy = bat.energy_mwh if bat.energy_mwh > 0 else bat.capacity_mw * 4

    eff_chg, eff_dis = estimate_battery_efficiencies(bat.fuel)

    state.batteries[inst_id] = GuiBatteryInstance(
        instance_id=inst_id,
        unit_key=unit_key,
        name=bat.name,
        bus=bus_id,
        node=node_idx,
        rated_power=bat.capacity_mw,
        capacity=energy,
        efficiency_charge=eff_chg,
        efficiency_discharge=eff_dis,
        latitude=bat.latitude,
        longitude=bat.longitude,
    )
    result.batteries_added += 1


# ── Phase 4: Line ────────────────────────────────────────────────────


def _create_line(
    state: GuiSystemState,
    line: GridFeature,
    snap_km: float,
    result: ParseResult,
    centroids: dict,
    force_node: int | None,
) -> str | None:
    """Create a transmission line from a GridFeature; returns its id, or
    ``None`` when no line was created."""
    if not line.line_coords or len(line.line_coords) < 2:
        result.warnings.append(_tr("grid_builder.report_line_no_geometry",
                                   name=line.name))
        return None

    lat1, lng1 = line.line_coords[0]
    lat2, lng2 = line.line_coords[-1]

    # A bus has a single voltage, so a line ends on buses of its own voltage
    # (different voltages need a transformer). The voltage is the one the
    # data states; a line without one is not built
    # (see build_grid_from_features).
    if not (line.voltage_kv and line.voltage_kv > 0):
        return None
    v_line = float(line.voltage_kv)

    # The frequency the data states (0 = unknown, and for direct current)
    line_hz = 0.0 if is_dc(line) else stated_frequency_hz(line)
    line_props: dict = {
        "frequency_hz": line_hz,
        "current_type": line.current_type,
        "voltage_kv": v_line,
    }
    from_idx, from_bus = _ensure_bus_at(
        state, lat1, lng1, f"{line.name} Start",
        snap_km, result, props=line_props,
        centroids=centroids, force_node=force_node, infer_frequency=False, dc=is_dc(line),
    )
    to_idx, to_bus = _ensure_bus_at(
        state, lat2, lng2, f"{line.name} End",
        snap_km, result, props=line_props,
        centroids=centroids, force_node=force_node, infer_frequency=False, dc=is_dc(line),
    )

    if from_bus == to_bus:
        result.warnings.append(_tr("grid_builder.report_line_same_bus",
                                   name=line.name, bus=from_bus))
        return None

    # Intermediate waypoints (skip first and last, those are endpoints)
    waypoints = []
    if len(line.line_coords) > 2:
        for lat, lng in line.line_coords[1:-1]:
            waypoints.append(GeoPoint(lat, lng))

    lid = f"line_{state._next_line_id}"
    state._next_line_id += 1

    # Effective capacity: explicit OSM rating if present, else the thermal
    # rating of the nearest standard line type (consistent with the impedance
    # derived from the same type, with the N-1 security derate applied). A
    # direct-current line has its own estimate: the AC one tripled it.
    if line.capacity_mw > 0:
        effective_cap = line.capacity_mw * max(1, line.num_circuits)
    elif is_dc(line):
        effective_cap = estimate_dc_line_capacity_mw(
            v_line, line.num_circuits)
    else:
        effective_cap = estimate_line_capacity_mw(
            v_line, line.num_circuits)

    # Geometric length, and impedance and susceptance from the voltage
    length_km: float | None = _feature_length_km(line) or None
    if length_km:
        r_pu, x_pu, b_pu = _line_pu_params(
            v_line, length_km, line.num_circuits, system_base_mva(state))
    else:
        r_pu = x_pu = b_pu = None  # type: ignore[assignment]

    state.transmission_lines.append(GuiTransmissionLine(
        line_id=lid,
        from_bus=from_bus,
        to_bus=to_bus,
        from_node=from_idx,
        to_node=to_idx,
        capacity_mw=effective_cap,
        voltage_kv=v_line,
        waypoints=waypoints,
        from_endpoint=EndpointRef("bus", from_bus),
        to_endpoint=EndpointRef("bus", to_bus),
        num_circuits=line.num_circuits,
        # Without a frequency tag, that of the bus the line starts at (or
        # of its network, given in _repair_frequency_consistency).
        frequency_hz=(line_hz if line_hz > 0
                      else state.buses[from_bus].frequency_hz),
        current_type=line.current_type,
        length_km=length_km,
        resistance_pu=r_pu,
        reactance_pu=x_pu,
        susceptance_pu=b_pu,
    ))
    result.lines_added += 1
    if line.capacity_mw > 0:
        result.rated_line_ids.add(lid)
    return lid


# Two buses of different voltage this close are one substation: the
# transformer between their levels is inferred. Two substations farther apart
# are separate sites (San Pedro de Macorís: the 230 kV Quisqueya yard and a
# 138 kV substation 620 m away have no transformer between them).
_SAME_SITE_KM = 0.3

# Values of OSM's ``substation`` tag of the stations that do not transform
# between two levels of the grid: a converter station, a switching station, a
# railway's feeding station.
_STATIONS_WITHOUT_TRANSFORMER = frozenset({"converter", "switching", "traction"})


def _connect_colocated_voltage_levels(
    state: GuiSystemState, result: ParseResult, radius_km: float,
    same_site_km: float = _SAME_SITE_KM, stations=(),
) -> int:
    """Tie the voltage levels of one substation with an auto-transformer.

    Voltage-aware line endpoints (#18) can leave a substation with a separate
    bus per voltage level — correct, but electrically disconnected. Adjacent
    levels (sorted high→low) of AC buses in the same node get a transformer,
    unless one already bridges them there, in three cases (a DC bus takes
    none: a converter joins it to the AC side, see
    :func:`_connect_dc_terminals`):

    * **Same site.** The two buses lie within ``same_site_km`` of each other:
      they are one substation, and its transformer physically exists.
    * **Same station.** The same substation of the data (``stations``, the
      substation features) is the nearest to both, within ``radius_km``, and
      its tag gives the higher level or one above. In a large yard the
      lower-voltage lines end up to 1 km from the centre OSM gives for it: a
      Korean 345 kV station tagged with that level alone kept its 154 kV
      lines apart from it. As a line end belongs to its nearest station in
      :func:`_reconcile_station_voltages`. A 345 kV line that ends beside a
      station tagged 154 kV says nothing of a transformer there, nor does
      one of :data:`_STATIONS_WITHOUT_TRANSFORMER`.
    * **Needed.** The two buses lie within ``radius_km`` (chained) and their
      levels are not connected at all through the rest of the network: without
      the transformer one of them would be an island.

    Two different-voltage substations farther apart than ``same_site_km``
    whose levels the network already connects elsewhere are separate sites
    (each has its own substation in the data) and get none: a transformer
    there would open a path the real grid does not have.
    """
    if not state.buses:
        return 0

    # Network connectivity over every branch, kept up to date as
    # transformers are added
    net = {bid: bid for bid in state.buses}

    def _root(x):
        while net[x] != x:
            net[x] = net[net[x]]
            x = net[x]
        return x

    def _join(u, v):
        if u in net and v in net:
            net[_root(u)] = _root(v)

    for br in (list(state.transmission_lines) + list(state.transformers)
               + list(getattr(state, "acdc_converters", None) or [])
               + list(getattr(state, "freq_converters", None) or [])):
        if not getattr(br, "decorative", False):
            _join(getattr(br, "from_bus", None), getattr(br, "to_bus", None))

    per_node: dict[int, list[str]] = {}
    for bid, b in state.buses.items():
        if (b.voltage_kv or 0) > 0 and not is_dc(b):
            per_node.setdefault(int(b.parent_node), []).append(bid)
    # A transformer joins buses of one frequency: a node holding two (the
    # sides of a frequency converter) is two groups, and its buses of
    # unknown frequency a third
    by_node: dict = {}
    for node, bids in per_node.items():
        freqs = {float(state.buses[b].frequency_hz or 0.0) for b in bids}
        if len(freqs - {0.0}) <= 1:
            by_node[node] = bids
            continue
        for f in freqs:
            by_node[(node, f)] = [
                b for b in bids if float(state.buses[b].frequency_hz or 0.0) == f]

    def _dist(a, b):
        ba, bb = state.buses[a], state.buses[b]
        return _haversine_km(ba.latitude, ba.longitude, bb.latitude, bb.longitude)

    def _near_pairs(bids, km):
        """Index pairs of ``bids`` that may lie within ``km``: a KD-tree over
        the buses' points on the sphere (the radius ``_haversine_km`` uses)
        finds those whose chord is within the chord of ``km``, with a margin
        so that rounding drops none. The chord grows with the great-circle
        distance, so no pair within ``km`` is missed, and only these pairs
        are measured instead of every pair of the node's buses."""
        if len(bids) < 2:
            return []
        import numpy as np
        from scipy.spatial import cKDTree

        r = 6371.0
        lat = np.radians([state.buses[b].latitude for b in bids])
        lng = np.radians([state.buses[b].longitude for b in bids])
        pts = r * np.column_stack(
            (np.cos(lat) * np.cos(lng), np.cos(lat) * np.sin(lng), np.sin(lat)))
        chord = 2 * r * math.sin(min(km / (2 * r), math.pi / 2))
        return cKDTree(pts).query_pairs(
            chord * (1 + 1e-6) + 1e-9, output_type="ndarray").tolist()

    def _clusters(bids, km):
        parent = {bid: bid for bid in bids}

        def _find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        # The same rule as measuring every pair: buses within ``km`` of each
        # other, chained
        for i, j in _near_pairs(bids, km):
            if _dist(bids[i], bids[j]) <= km:
                parent[_find(bids[i])] = _find(bids[j])
        out: dict[str, list[str]] = {}
        for bid in bids:
            out.setdefault(_find(bid), []).append(bid)
        return list(out.values())

    added = 0

    def _add(node, bus_hi, bus_lo, v_hi, v_lo):
        nonlocal added
        node = int(state.buses[bus_hi].parent_node)
        auto_mva = estimate_transformer_mva(v_hi)
        ratio = v_hi / v_lo if v_lo > 0 else 2.0
        bh = state.buses[bus_hi]
        state.transformers.append(GuiTransformer(
            name=f"Auto TR {v_hi:.0f}/{v_lo:.0f}kV",
            from_bus=bus_hi, to_bus=bus_lo,
            from_node=node, to_node=node,
            from_voltage_kv=v_hi, to_voltage_kv=v_lo,
            rated_power_mva=auto_mva,
            impedance_pu=estimate_transformer_impedance_pu(
                auto_mva, ratio, system_base_mva(state)),
            losses_fraction=estimate_transformer_losses_fraction(auto_mva),
            latitude=bh.latitude, longitude=bh.longitude,
        ))
        _join(bus_hi, bus_lo)
        added += 1

    def _level_pairs(members):
        """Adjacent voltage levels of ``members`` and, for each, the closest
        pair of buses at those levels: ``[(v_hi, v_lo, bus_hi, bus_lo, km)]``."""
        by_v: dict[float, list[str]] = {}
        for bid in members:
            by_v.setdefault(_normalize_voltage_kv(state.buses[bid].voltage_kv), []).append(bid)
        volts = sorted(by_v, reverse=True)
        out = []
        for k in range(len(volts) - 1):
            v_hi, v_lo = volts[k], volts[k + 1]
            d, bh, bl = min((_dist(h, l), h, l) for h in by_v[v_hi] for l in by_v[v_lo])
            out.append((v_hi, v_lo, bh, bl, d))
        return out

    def _by_station(bids):
        """The buses of each substation of the data: those it is the nearest
        one to, within ``radius_km``, up to the highest level of its tag."""
        out: dict[int, list[str]] = {}
        for bid in bids:
            b = state.buses[bid]
            d, k = min(((_haversine_km(b.latitude, b.longitude, st.latitude, st.longitude), k)
                        for k, st in stations_near(b)), default=(math.inf, -1))
            if d <= radius_km and b.voltage_kv <= _SAME_LEVEL_RATIO * tops[k]:
                out.setdefault(k, []).append(bid)
        return [m for m in out.values() if len(m) > 1]

    # 0: a station that says nothing of its levels, or has no transformer
    tops = [0.0 if (st.raw_tags or {}).get("substation") in _STATIONS_WITHOUT_TRANSFORMER
            else max(st.voltage_kv or 0.0, st.voltage_kv_secondary or 0.0) for st in stations]

    cell = max(radius_km, 0.1) / 111.0
    station_cells: dict[tuple[int, int], list] = {}
    for k, st in enumerate(stations):
        station_cells.setdefault(
            (int(st.latitude // cell), int(st.longitude // cell)), []).append((k, st))

    def stations_near(b):
        # A degree of longitude is shorter than one of latitude
        reach = math.ceil(1.0 / max(math.cos(math.radians(b.latitude)), 0.05))
        ci, cj = int(b.latitude // cell), int(b.longitude // cell)
        for di in (-1, 0, 1):
            for dj in range(-reach, reach + 1):
                yield from station_cells.get((ci + di, cj + dj), ())

    # Every site's own transformers first: whether two levels are connected
    # elsewhere depends on them
    rules = (("site", lambda bids: _clusters(bids, same_site_km)),
             ("station", _by_station),
             ("needed", lambda bids: _clusters(bids, radius_km)))
    for rule, groups_of in rules:
        for node, bids in by_node.items():
            for members in groups_of(bids):
                mset = set(members)
                bridged = {
                    frozenset((
                        _normalize_voltage_kv(state.buses[tr.from_bus].voltage_kv),
                        _normalize_voltage_kv(state.buses[tr.to_bus].voltage_kv)))
                    for tr in state.transformers
                    if tr.from_bus in mset and tr.to_bus in mset}
                for v_hi, v_lo, bh, bl, d in _level_pairs(members):
                    if frozenset((v_hi, v_lo)) in bridged:
                        continue
                    if (rule == "station" or (rule == "site" and d <= same_site_km)
                            or (rule == "needed" and _root(bh) != _root(bl))):
                        _add(node, bh, bl, v_hi, v_lo)
                        bridged.add(frozenset((v_hi, v_lo)))

    if added:
        result.transformers_added += added
    return added


# ── Phase 5: Transformer ────────────────────────────────────────────


def _create_transformer(
    state: GuiSystemState,
    tr: GridFeature,
    snap_km: float,
    result: ParseResult,
    centroids: dict,
    force_node: int | None,
) -> None:
    """Create a transformer from a GridFeature."""
    # 0 = unknown: the bus takes its level from its lines (_propagate_voltage).
    v_high = tr.voltage_kv if tr.voltage_kv > 0 else 0.0
    v_low = tr.voltage_kv_secondary if tr.voltage_kv_secondary > 0 else 0.0

    # HV side bus
    props_hv = {"voltage_kv": v_high}
    node_idx, from_bus = _ensure_bus_at(
        state, tr.latitude, tr.longitude,
        f"{tr.name} HV",
        snap_km, result, props=props_hv,
        centroids=centroids, force_node=force_node, infer_frequency=False, dc=False,
    )

    # LV side bus (slight offset)
    offset = 0.0003
    props_lv = {"voltage_kv": v_low}
    _, to_bus = _ensure_bus_at(
        state, tr.latitude + offset, tr.longitude + offset,
        f"{tr.name} LV",
        snap_km * 0.5, result, props=props_lv,
        centroids=centroids, force_node=force_node, infer_frequency=False, dc=False,
    )

    if from_bus == to_bus:
        # Both sides snapped to the same existing bus (typically when a
        # side's voltage is unknown, so its snap is voltage-agnostic and
        # finds the other side's bus). A transformer with both terminals
        # on the same bus is electrically meaningless.
        key = ("grid_builder.report_transformer_selfloop_untagged"
               if v_high <= 0 or v_low <= 0
               else "grid_builder.report_transformer_selfloop")
        result.warnings.append(_tr(key, name=tr.name, bus=from_bus))
        return

    cap = tr.capacity_mw if tr.capacity_mw > 0 else 100.0
    ratio = (v_high / v_low) if v_low > 0 else 2.0
    z_pu = estimate_transformer_impedance_pu(cap, ratio, system_base_mva(state))
    losses = estimate_transformer_losses_fraction(cap)

    state.transformers.append(GuiTransformer(
        name=tr.name,
        from_bus=from_bus,
        to_bus=to_bus,
        from_voltage_kv=v_high,
        to_voltage_kv=v_low,
        rated_power_mva=cap,
        impedance_pu=z_pu,
        losses_fraction=losses,
        latitude=tr.latitude,
        longitude=tr.longitude,
    ))
    result.transformers_added += 1


# ── Phase 7: Fuel Entry ────────────────────────────────────────────


def _create_fuel_entry(
    model: GuiModel,
    fe: GridFeature,
    snap_km: float,
    result: ParseResult,
    centroids: dict,
    force_node: int | None,
) -> None:
    """Create a fuel entry point from a GridFeature."""
    state = model.state
    node_idx = _find_nearest_node_idx(
        state, fe.latitude, fe.longitude, centroids,
    ) if force_node is None else force_node

    # Map fuel name using normalization
    fuel = fe.fuel or ""
    canonical = _normalize_fuel_key(fuel) if fuel else ""
    if canonical and canonical != "none":
        existing = _find_existing_fuel(state, canonical)
        if existing:
            fuel = existing
        elif canonical in _FUEL_DEFAULTS:
            fuel = _FUEL_DEFAULTS[canonical]["fuel_id"]

    fuels = [fuel] if fuel else []
    model.add_fuel_entry(
        name=fe.name, fuels=fuels,
        node=node_idx, lat=fe.latitude, lng=fe.longitude,
    )
    result.fuel_entries_added += 1


# ── Phase 8: Fuel Storage ──────────────────────────────────────────


def _create_fuel_storage(
    model: GuiModel,
    fs: GridFeature,
    snap_km: float,
    result: ParseResult,
    centroids: dict,
    force_node: int | None,
) -> None:
    """Create a fuel storage from a GridFeature."""
    state = model.state
    node_idx = _find_nearest_node_idx(
        state, fs.latitude, fs.longitude, centroids,
    ) if force_node is None else force_node

    # Map fuel name using normalization
    fuel = fs.fuel or ""
    canonical = _normalize_fuel_key(fuel) if fuel else ""
    if canonical and canonical != "none":
        existing = _find_existing_fuel(state, canonical)
        if existing:
            fuel = existing
        elif canonical in _FUEL_DEFAULTS:
            fuel = _FUEL_DEFAULTS[canonical]["fuel_id"]

    model.add_fuel_storage(
        name=fs.name, fuel=fuel,
        node=node_idx, latitude=fs.latitude, longitude=fs.longitude,
    )
    result.fuel_storages_added += 1
