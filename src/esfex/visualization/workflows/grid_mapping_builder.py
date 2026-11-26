"""Build GUI network elements from normalized grid features.

Takes a list of :class:`GridFeature` (produced by the fetchers after
deduplication) and creates buses, generators, batteries, transmission
lines, transformers, and converters in the active
:class:`GuiSystemState`.

Reuses helpers from :mod:`esfex.visualization.data.geo_asset_parser`.
"""

from __future__ import annotations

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
)
from esfex.visualization.data.gui_model import (
    EndpointRef,
    GeoPoint,
    GuiACDCConverter,
    GuiBatteryInstance,
    GuiBus,
    GuiFuel,
    GuiGeneratorInstance,
    GuiTechnology,
    GuiTransformer,
    GuiTransmissionLine,
    VisualStyle,
)
from esfex.visualization.i18n import tr as _tr  # ``tr`` names transformers here
from esfex.visualization.workflows.grid_mapping_fetchers import GridFeature
from esfex.visualization.workflows.grid_mapping_quality import (
    estimate_battery_efficiencies,
    estimate_generator_defaults,
    estimate_line_capacity_mw,
    estimate_line_pu_params,
    estimate_transformer_impedance_pu,
    estimate_transformer_losses_fraction,
    estimate_transformer_mva,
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

# GridFinder (ML-predicted) lines are only KEPT where OSM has no line (the
# source dedup drops overlaps), so they exist purely to bridge gaps OSM left.
# Unlike OSM lines — which must snap tightly to stay geometrically faithful —
# a predicted bridge is only useful if it actually attaches to the real buses
# near its endpoints, so it gets a deliberately generous endpoint snap. This
# never loosens OSM snapping; it applies only to `source == "gridfinder"` lines.
_GRIDFINDER_SNAP_KM = 2.0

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
    and below the floor; features that arrive with unknown voltage (very
    common for OSM ways / GridFinder segments) pass through and are then
    assigned a low voltage during the build, so distribution buses (e.g.
    6.6 / 22 / 33 kV) leak in below a 66 kV floor. Left in place, demand and
    generation sit on those distribution buses and bulk power is forced
    through sparse, OSM-under-represented distribution traces — mixing two
    fundamentally different network models and producing phantom congestion.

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
    reconnect_max_km: float = 0.0,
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
    for sub in substations:
        try:
            buses_created = _create_buses_from_substation(
                state, sub, bus_strategy, substation_snap_km,
                result, centroids, target_node,
            )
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
            (bid, b.latitude, b.longitude, b.voltage_kv)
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

    for conv in converters:
        try:
            _create_converter(
                state, conv, snap_threshold_km,
                result, centroids, target_node,
            )
        except Exception as exc:
            result.warnings.append(_tr("grid_builder.report_error_converter",
                                       name=conv.name, error=exc))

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

    # ── Phase 8.4: Propagate voltage to untagged buses/lines ──────────────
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

    # Tie co-located voltage levels with a transformer. This is NOT the
    # star-coupling fabrication (which reaches across a whole node): it only
    # connects buses of DIFFERENT voltage that sit at the SAME station
    # (within station_radius_km) — i.e. the transformer that physically
    # exists there. Without it a substation's 66/220 kV buses stay
    # electrically separate, fragmenting the real OSM grid by voltage level.
    try:
        vt = _connect_colocated_voltage_levels(
            model.state, result, station_radius_km,
        )
        if vt:
            result.warnings.append(_tr(
                "grid_builder.report_voltage_coupling_inserted", count=vt))
    except Exception as exc:
        result.warnings.append(_tr(
            "grid_builder.report_voltage_coupling_error", error=exc))

    # Distribution lines OSM does not tag form a level of their own that no
    # transformer in the data joins to the grid of its node; the node's
    # demand then went to that level and could not be fed (Dominican
    # Republic: 31 % of demand unserved). A transformer joins them per node.
    try:
        tied = _tie_fragments_to_grid(
            model.state, result,
            {d["id"] for d in result.voltage_decisions
             if d.get("rule") == "unreached_mv"})
        if tied:
            result.warnings.append(_tr(
                "grid_builder.report_fragments_tied", count=len(tied),
                names=", ".join(tied[:20]) + (" …" if len(tied) > 20 else "")))
    except Exception as exc:
        result.warnings.append(_tr(
            "grid_builder.report_voltage_coupling_error", error=exc))

    # Bounded reconnection of isolated components (opt-in). A substation
    # within reconnect_max_km of the backbone is physically tied to it — the
    # OSM data just lacks the final span — so connect it instead of leaving
    # the demand behind it unservable. Remote components stay isolated.
    if reconnect_max_km and reconnect_max_km > 0:
        try:
            rc = _reconnect_isolated_bounded(
                model.state, result,
                max_km=reconnect_max_km,
                snap_km=station_radius_km,
            )
            if rc.get("tapped") or rc.get("linked"):
                result.warnings.append(_tr(
                    "grid_builder.report_reconnected",
                    km=f"{reconnect_max_km:.0f}", tapped=rc["tapped"],
                    linked=rc["linked"]))
        except Exception as exc:
            result.warnings.append(_tr(
                "grid_builder.report_reconnection_error", error=exc))

        # Absorb whatever remains dysfunctional (gen XOR demand) into the
        # connected grid: move its gen/demand to the nearest kept bus and
        # delete the dead island. Functional islands (gen+demand) are kept.
        try:
            ab = _absorb_dysfunctional_islands(model.state, result)
            if ab.get("islands_absorbed"):
                result.warnings.append(_tr(
                    "grid_builder.report_islands_absorbed",
                    islands=ab["islands_absorbed"], generators=ab["gens_moved"],
                    demand=ab["demand_moved"], buses=ab["buses_removed"]))
        except Exception as exc:
            result.warnings.append(_tr(
                "grid_builder.report_island_absorption_error", error=exc))

    # ── Generation islands ────────────────────────────────────────────────
    # A plant whose connection line OSM does not map stays on a bus of its
    # own (or on a substation without lines) that no line reaches, and the
    # isolated-component clean-up drops it with its generation. Within
    # _GENERATION_ISLAND_REACH_KM of the network its units join the nearest
    # bus of a component with lines, as a substation without lines does
    # (Phase 8.3); the report names each.
    try:
        joined, far = _join_generation_islands(model.state)
        if joined:
            result.warnings.append(_tr(
                "grid_builder.report_generation_islands_joined", count=len(joined),
                km=f"{_GENERATION_ISLAND_REACH_KM:g}",
                names="; ".join(joined[:20]) + (" …" if len(joined) > 20 else "")))
        if far:
            result.warnings.append(_tr(
                "grid_builder.report_generation_islands_far", count=len(far),
                km=f"{_GENERATION_ISLAND_REACH_KM:g}",
                names="; ".join(far[:20]) + (" …" if len(far) > 20 else "")))
    except Exception as exc:
        result.warnings.append(_tr(
            "grid_builder.report_generation_islands_error", error=exc))

    # ── Frequency consistency ─────────────────────────────────────────────
    # Every bus must carry a valid mains frequency. OSM tags it on only a
    # fraction of elements (~23% in Japan), and line-endpoint / junction buses
    # are created without one, so much of the network relies on the geographic
    # 50/60 Hz inference. A stray None/0 Hz bus — or a bus left on the wrong
    # frequency — forms its own synchronous island the DC-OPF cannot feed
    # across, stranding generation from demand (the root cause of Japan's ~76 %
    # spurious load shed: Kanto is 50 Hz but untagged buses were inferred at
    # 60 Hz). Backfill from location, then align each generator/battery to the
    # bus it physically connects to.
    try:
        n_freq = _repair_frequency_consistency(model.state)
        if n_freq:
            result.warnings.append(_tr(
                "grid_builder.report_frequency_unified", count=n_freq))
    except Exception as exc:
        result.warnings.append(_tr(
            "grid_builder.report_frequency_error", error=exc))

    return result


def _join_lineless_substations(state, result, groups, snap_km: float,
                               untagged: set = frozenset()) -> list[str]:
    """Join each substation that no line, converter or transformer to another
    bus reaches to the nearest substation bus a line reaches, within
    ``snap_km``: of its voltage (within 10 %), or of any voltage when the
    data gives it none (``untagged``). Its generators, batteries and
    transformers move to that bus, and a transformer left inside the bus is
    dropped. Returns one "name → bus (km)" entry per substation joined.
    """
    from esfex.visualization.data.geo_asset_parser import _haversine_km

    buses = state.buses
    reached: set = set()
    for br in (list(state.transmission_lines)
               + list(getattr(state, "acdc_converters", None) or [])
               + list(getattr(state, "freq_converters", None) or [])):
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
    for coll in ("generators", "batteries", "electrolyzers"):
        for obj in (getattr(state, coll, None) or {}).values():
            if getattr(obj, "bus", None) in remap:
                obj.bus = remap[obj.bus]
                if hasattr(obj, "node"):
                    obj.node = buses[obj.bus].parent_node
    for old in remap:
        buses.pop(old, None)
    return joined


# How far a plant that no line reaches may be from the network to join it
# (_join_generation_islands). Plants whose connection OSM does not map sit a
# few km from the nearest substation with lines; one farther away is more
# likely misplaced by its source, or across the sea.
_GENERATION_ISLAND_REACH_KM = 10.0


def _join_generation_islands(state, reach_km: float = None):
    """Move the units of each generation island to the network.

    A generation island is a connected component (lines, transformers,
    converters) with no transmission line whose buses carry only generators,
    batteries or electrolyzers. Its units go to the nearest bus of a
    component with lines when that bus is within *reach_km*
    (``_GENERATION_ISLAND_REACH_KM``), and its buses and transformers are
    removed; no line is added. Returns ``(joined, far)``: one text per island,
    ``"name (MW) → bus (km)"``, for those joined and those out of reach.
    """
    from collections import defaultdict

    from esfex.visualization.data.geo_asset_parser import _haversine_km

    reach_km = _GENERATION_ISLAND_REACH_KM if reach_km is None else reach_km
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
    grid = [b for b in buses if comp_of[b] in grid_comps]
    if not grid:
        return [], []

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

    joined, far = [], []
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
        text = f"{label} ({total:,.1f} MW) → {buses[tid].name or tid} ({dist:.1f} km)"
        if dist > reach_km:
            far.append(text)
            continue
        joined.append(text)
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
    return joined, far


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


def _repair_frequency_consistency(state) -> int:
    """Give every bus a valid mains frequency, uniform per AC-connected area.

    A synchronous (AC-connected) area runs at a single frequency; the 50 Hz
    and 60 Hz halves of a country are joined only through frequency/HVDC
    converters. OSM tags ``frequency`` on a minority of elements and
    line-endpoint buses are created without one, so raw values are a patchwork
    of OSM tags, geographic inference, and ``None``. Left alone, a stray bus on
    the wrong frequency is its own island the DC-OPF cannot feed across.

    This backfills missing values from location, then sets every bus in an
    AC-connected component (lines + transformers, NOT converters — those
    legitimately bridge frequencies) to that component's majority frequency,
    and aligns each generator/battery to its bus. Returns the number of buses
    whose frequency was changed.
    """
    from collections import Counter, defaultdict

    from esfex.visualization.workflows.grid_mapping_quality import (
        infer_frequency_hz,
    )

    buses = state.buses
    # 1. Backfill missing/invalid frequencies from geography.
    for bus in buses.values():
        if not bus.frequency_hz or bus.frequency_hz <= 0:
            bus.frequency_hz = infer_frequency_hz(bus.latitude, bus.longitude)

    # 2. AC adjacency (lines + transformers; converters intentionally excluded).
    adj: dict[str, set[str]] = defaultdict(set)
    for ln in state.transmission_lines:
        if getattr(ln, "decorative", False):
            continue
        a, b = ln.from_bus, ln.to_bus
        if a in buses and b in buses and a != b:
            adj[a].add(b)
            adj[b].add(a)
    for tr in state.transformers:
        a, b = tr.from_bus, tr.to_bus
        if a in buses and b in buses and a != b:
            adj[a].add(b)
            adj[b].add(a)

    # 3. Per AC-connected component, unify to the majority frequency.
    seen: set[str] = set()
    changed = 0
    for seed in buses:
        if seed in seen:
            continue
        comp = []
        stack = [seed]
        while stack:
            x = stack.pop()
            if x in seen:
                continue
            seen.add(x)
            comp.append(x)
            stack.extend(n for n in adj[x] if n not in seen)
        freq = Counter(buses[b].frequency_hz for b in comp).most_common(1)[0][0]
        for b in comp:
            if buses[b].frequency_hz != freq:
                buses[b].frequency_hz = freq
                changed += 1

    # 4. Equipment runs at the frequency of the bus it connects to, and an AC
    #    line at the frequency of its area.
    for ln in state.transmission_lines:
        b = buses.get(ln.from_bus) or buses.get(ln.to_bus)
        if (b is not None and b.frequency_hz
                and getattr(ln, "current_type", "AC") != "DC"):
            ln.frequency_hz = b.frequency_hz
    for gen in state.generators.values():
        b = buses.get(gen.bus)
        if b is not None and b.frequency_hz:
            gen.frequency_hz = b.frequency_hz
    for bat in state.batteries.values():
        b = buses.get(bat.bus)
        if b is not None and b.frequency_hz:
            bat.frequency_hz = b.frequency_hz
    return changed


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


# A component of buses that knows no voltage is an isolated system (an
# island's grid, kept below the voltage floor) only this far from every bus
# of known voltage. Nearer, it is distribution under the grid whose lines OSM
# does not tag: Caribbean builds from 13 kV had 128 (Dominican Republic) to
# 381 (Cuba) such components, none of them on the mainland farther than
# 30 km from the tagged grid, while Isla de la Juventud lies 79-102 km off.
_ISOLATED_SYSTEM_KM = 50.0


def _near_any(buses, others, km: float) -> bool:
    """Whether a bus of ``buses`` lies within ``km`` of a bus of ``others``."""
    # A degree of latitude is 111 km: pairs farther apart in latitude are
    # skipped without the haversine
    dlat = km / 111.0
    for a in buses:
        for o in others:
            if (abs(a.latitude - o.latitude) <= dlat and _haversine_km(
                    a.latitude, a.longitude, o.latitude, o.longitude) <= km):
                return True
    return False


def _propagate_voltage(state, mv_level_kv: float = 0.0,
                       decisions: list | None = None) -> int:
    """Infer voltage for buses/lines OSM left untagged, from their tagged
    neighbours — instead of defaulting every unknown to 220 kV.

    OSM carries a ``voltage`` tag on only ~half of the lines in a dense region
    (54 % of the Tokyo fetch had none) and on a minority of substation
    polygons. Defaulting the rest to a mid value floods the transmission model
    with spurious 220 kV buses — a level TEPCO does not even use — whose
    capacity AND impedance (both derived from voltage) are wrong, so the
    network can carry only a fraction of its load. A line runs at a single
    voltage and terminates on same-voltage buses, so an untagged bus takes the
    voltage of the lines on it; the value then flows along untagged lines to
    the next bus (a fixed-point relaxation). Every line whose voltage is
    resolved has its rating and impedance recomputed to match.

    A bus no tagged line reaches gets medium voltage (``mv_level_kv``, the
    country's most common standard MV level, else the standard default for
    its frequency: 33 kV at 50 Hz, 34.5 kV at 60 Hz):
    OSM tags nearly every transmission line (94 % in Cuba), so what stays
    untagged and unreached is distribution, or an insular grid such as an
    island's. Where its whole component (lines, transformers, converters)
    knows no voltage at all and lies farther than ``_ISOLATED_SYSTEM_KM``
    from every bus of known voltage, it is an isolated system; those buses
    are recorded with rule ``isolated_mv`` so the voltage floor keeps them.
    A component that knows no voltage nearer the grid is distribution under
    it whose lines OSM does not tag (``unreached_mv``): the floor decides
    whether it stays, and ``_tie_fragments_to_grid`` joins what stays to
    the grid of its nodes.

    ``decisions`` collects one dict per bus whose voltage was assigned.
    Returns the number of buses + lines whose voltage was assigned.
    """
    from collections import defaultdict

    from esfex.visualization.workflows.grid_mapping_quality import (
        estimate_line_capacity_mw,
    )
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

    # Fixed-point relaxation: an untagged bus takes the highest voltage among
    # the elements it touches (line's own voltage, else the neighbour bus).
    changed = 0
    inferred: set = set()
    for _ in range(len(buses) + 1):
        progressed = False
        for bid, b in buses.items():
            if (b.voltage_kv or 0) > 0:
                continue
            nv = []
            for ln in inc.get(bid, ()):
                other = ln.to_bus if ln.from_bus == bid else ln.from_bus
                v = (ln.voltage_kv or 0) or (
                    buses[other].voltage_kv if other in buses else 0)
                if v and v > 0:
                    nv.append(v)
            if nv:
                b.voltage_kv = max(nv)
                inferred.add(bid)
                _note(bid, b.voltage_kv, "inferred_from_lines")
                changed += 1
                progressed = True
        if not progressed:
            break

    # Buses no tagged line reaches → medium voltage. Components over every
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
        # Buses of known voltage, for the distance of a component to the grid
        known = [b for b in buses.values() if (b.voltage_kv or 0) > 0]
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
            # A bus with no line (a plant whose connection is not mapped)
            # stays isolated: the generation-island step places it
            isolated = (all((buses[x].voltage_kv or 0) <= 0 for x in comp)
                        and not (any(inc.get(x) for x in comp) and _near_any(
                            [buses[x] for x in comp], known, _ISOLATED_SYSTEM_KM)))
            for x in comp:
                b = buses[x]
                if (b.voltage_kv or 0) > 0:
                    continue
                kv = mv_level_kv or mv_default_kv(b.frequency_hz)
                b.voltage_kv = kv
                _note(x, kv, "isolated_mv" if isolated else "unreached_mv",
                      _tr("grid_builder.voltage_detail_component",
                          count=len(comp)))
                changed += 1

    # Resolve untagged line voltages from their endpoints and recompute the
    # rating + impedance from the now-known level.
    for ln in state.transmission_lines:
        if getattr(ln, "decorative", False) or (ln.voltage_kv or 0) > 0:
            continue
        ev = [buses[e].voltage_kv for e in (ln.from_bus, ln.to_bus)
              if e in buses and (buses[e].voltage_kv or 0) > 0]
        v = max(ev) if ev else (mv_level_kv or mv_default_kv(
            getattr(ln, "frequency_hz", 50) or 50))
        ln.voltage_kv = v
        ln.capacity_mw = estimate_line_capacity_mw(
            v, getattr(ln, "num_circuits", 1) or 1)
        if getattr(ln, "length_km", None):
            ln.resistance_pu, ln.reactance_pu, ln.susceptance_pu = _line_pu_params(
                v, ln.length_km, getattr(ln, "num_circuits", 1),
                system_base_mva(state))
        changed += 1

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
            centroids=centroids, force_node=force_node,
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
            centroids=centroids, force_node=force_node,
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
            centroids=centroids, force_node=force_node,
        )
        bus_ids.append(bus_id)

    return bus_ids


# ── Phase 2: Generator ───────────────────────────────────────────────


def _ensure_generator_stepup(
    state: GuiSystemState,
    gen: GridFeature,
    node_idx: int,
    gen_bus_id: str,
    result: ParseResult,
) -> None:
    """Ensure a generator step-up (GSU) transformer to the node's HV backbone.

    A real power plant connects at generator/MV voltage and steps up to the
    transmission backbone through ONE dedicated transformer.  Without it the
    generator is electrically stranded on whatever bus it snapped to, with
    only a long zig-zag path (or none) to the transmission lines that carry
    inter-node power — the operational DC-OPF then cannot dispatch the plant
    and the node sheds at VOLL despite having generation.

    This finds the node's highest-voltage bus nearest the plant (the
    transmission backbone connection point) and, if the generator snapped to
    a strictly lower-voltage bus with no transformer already bridging the
    two, creates the missing GSU transformer (1 hop).
    """
    gen_bus = state.buses.get(gen_bus_id)
    if gen_bus is None:
        return
    gen_v = gen_bus.voltage_kv or 0.0

    # Highest-voltage bus in this node, nearest to the plant.
    hv_bus_id = None
    hv_v = gen_v
    hv_d = float("inf")
    for bid, bus in state.buses.items():
        if bus.parent_node != node_idx or bid == gen_bus_id:
            continue
        bv = bus.voltage_kv or 0.0
        if bv <= gen_v:
            continue  # not a step-up target
        d = _haversine_km(gen.latitude, gen.longitude,
                           bus.latitude, bus.longitude)
        # Prefer the highest voltage; break ties by proximity.
        if bv > hv_v or (bv == hv_v and d < hv_d):
            hv_v, hv_d, hv_bus_id = bv, d, bid

    if hv_bus_id is None:
        return  # generator already on the node's top voltage level

    # Skip if a transformer already bridges these two buses.
    for tr in state.transformers:
        if {tr.from_bus, tr.to_bus} == {gen_bus_id, hv_bus_id}:
            return

    mva = max(float(gen.capacity_mw or 0.0), 100.0)
    v_lo = gen_v if gen_v > 0 else 34.5
    v_hi = hv_v
    ratio = (v_hi / v_lo) if v_lo > 0 else 2.0
    state.transformers.append(GuiTransformer(
        name=f"{gen.name} GSU {v_hi:.0f}/{v_lo:.0f}kV",
        from_bus=hv_bus_id,
        to_bus=gen_bus_id,
        from_node=node_idx,
        to_node=node_idx,
        from_voltage_kv=v_hi,
        to_voltage_kv=v_lo,
        rated_power_mva=mva,
        impedance_pu=estimate_transformer_impedance_pu(
            mva, ratio, system_base_mva(state)),
        losses_fraction=estimate_transformer_losses_fraction(mva),
        latitude=gen.latitude,
        longitude=gen.longitude,
    ))
    result.transformers_added += 1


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
        centroids=centroids, force_node=force_node,
    )
    # NOTE: the generator step-up to the transmission backbone is created
    # in Phase 11 (`repair_generator_backbone_connectivity`), NOT here —
    # Phase 2 runs before lines (Phase 4) exist, so the true backbone
    # (inter-node line endpoints) is unknown at this point.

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

    # Compute initial age from commissioning year if available
    initial_age = 0
    if gen.commissioning_year:
        initial_age = max(0, datetime.date.today().year - gen.commissioning_year)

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
        centroids=centroids, force_node=force_node,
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
) -> None:
    """Create a transmission line from a GridFeature."""
    if not line.line_coords or len(line.line_coords) < 2:
        result.warnings.append(_tr("grid_builder.report_line_no_geometry",
                                   name=line.name))
        return

    lat1, lng1 = line.line_coords[0]
    lat2, lng2 = line.line_coords[-1]

    # The line's voltage. A bus has a SINGLE voltage, so a line must terminate
    # on a bus of its OWN voltage (different voltages require a transformer).
    # OSM frequently omits the line voltage; a line still has one, so for a
    # voltage-less line infer ONE voltage from its endpoints — the higher of the
    # two nearest substation voltages (the lower end steps down through a
    # transformer) — and snap BOTH ends to it. This applies the same-voltage
    # rule to voltage-less lines too, instead of letting them span e.g. 110 kV
    # to 220 kV (which used to attach a line straight across both levels). (#18)
    # A GridFinder bridge only helps if its endpoints reach the real buses near
    # them, so it uses a generous dedicated snap; OSM lines keep the tight snap.
    endpoint_snap = (_GRIDFINDER_SNAP_KM
                     if getattr(line, "source", "") == "gridfinder"
                     else snap_km)

    v_line = float(line.voltage_kv) if (line.voltage_kv and line.voltage_kv > 0) else 0.0
    if v_line <= 0:
        from esfex.visualization.data.geo_asset_parser import _find_nearest_bus
        ends: list[float] = []
        for la, lo in ((lat1, lng1), (lat2, lng2)):
            nb, nd = _find_nearest_bus(la, lo, state, _snap_km=endpoint_snap, voltage_kv=0.0)
            if nb is not None and nd < endpoint_snap and (state.buses[nb].voltage_kv or 0) > 0:
                ends.append(float(state.buses[nb].voltage_kv))
        if ends:
            # A predicted bridge operates at the LOWER connected level (the step
            # up/down is a transformer, not the line); take the min so it doesn't
            # inherit an inflated transmission rating from a higher-voltage end.
            v_line = min(ends) if getattr(line, "source", "") == "gridfinder" else max(ends)

    line_props: dict = {
        "frequency_hz": line.frequency_hz,
        "current_type": line.current_type,
    }
    if v_line > 0:
        line_props["voltage_kv"] = v_line
    from_idx, from_bus = _ensure_bus_at(
        state, lat1, lng1, f"{line.name} Start",
        endpoint_snap, result, props=line_props,
        centroids=centroids, force_node=force_node,
    )
    to_idx, to_bus = _ensure_bus_at(
        state, lat2, lng2, f"{line.name} End",
        endpoint_snap, result, props=line_props,
        centroids=centroids, force_node=force_node,
    )

    if from_bus == to_bus:
        result.warnings.append(_tr("grid_builder.report_line_same_bus",
                                   name=line.name, bus=from_bus))
        return

    # Intermediate waypoints (skip first and last, those are endpoints)
    waypoints = []
    if len(line.line_coords) > 2:
        for lat, lng in line.line_coords[1:-1]:
            waypoints.append(GeoPoint(lat, lng))

    lid = f"line_{state._next_line_id}"
    state._next_line_id += 1

    v = v_line if v_line > 0 else None

    # Effective capacity: explicit OSM rating if present, else the thermal
    # rating of the nearest standard line type (consistent with the impedance
    # derived from the same type, with the N-1 security derate applied).
    if line.capacity_mw > 0:
        effective_cap = line.capacity_mw * max(1, line.num_circuits)
    else:
        effective_cap = estimate_line_capacity_mw(
            v_line, line.num_circuits)

    # Geometric length always; impedance/susceptance once the voltage is
    # known. A line without one gets them when _propagate_voltage infers its
    # voltage from its neighbours (it needs the length for that).
    coords = line.line_coords
    length_km: float | None = sum(
        _haversine_km(coords[i][0], coords[i][1],
                      coords[i + 1][0], coords[i + 1][1])
        for i in range(len(coords) - 1)
    ) or None
    if v and v > 0 and length_km:
        r_pu, x_pu, b_pu = _line_pu_params(v, length_km, line.num_circuits,
                                           system_base_mva(state))
    else:
        r_pu = x_pu = b_pu = None  # type: ignore[assignment]

    state.transmission_lines.append(GuiTransmissionLine(
        line_id=lid,
        from_bus=from_bus,
        to_bus=to_bus,
        from_node=from_idx,
        to_node=to_idx,
        capacity_mw=effective_cap,
        voltage_kv=v,
        waypoints=waypoints,
        from_endpoint=EndpointRef("bus", from_bus),
        to_endpoint=EndpointRef("bus", to_bus),
        num_circuits=line.num_circuits,
        # An untagged line runs at the frequency of the bus it starts at.
        frequency_hz=(line.frequency_hz if line.frequency_hz > 0
                      else state.buses[from_bus].frequency_hz),
        current_type=line.current_type,
        length_km=length_km,
        resistance_pu=r_pu,
        reactance_pu=x_pu,
        susceptance_pu=b_pu,
    ))
    result.lines_added += 1


def _reconnect_isolated_bounded(
    state: GuiSystemState, result: ParseResult,
    max_km: float, snap_km: float,
) -> dict[str, int]:
    """Bounded reconnection of electrically isolated components.

    A substation within ``max_km`` of the backbone is physically tied to it —
    OSM merely lacks the final span — so this connects it rather than leaving
    the demand behind it unservable. Two strategies per isolated component,
    tightest connection first:

    * **tap (C)** — a same-voltage main LINE passes within ``snap_km`` of an
      island bus: split that line at the projection point and connect there.
      The substation genuinely sits on the line; the build just failed to split
      it. No fabricated geometry.
    * **link (B)** — otherwise connect the island's nearest bus to the nearest
      same-voltage main bus with a real-length line (length/impedance/capacity
      derived from the geometry and voltage).

    Components whose closest connection exceeds ``max_km`` are left isolated —
    genuine islands / real OSM gaps — and remain flagged by the topology audit.
    Iterates so a component that reconnects can carry others into the backbone.
    Returns counts of tapped / linked connections.
    """
    from collections import defaultdict

    from esfex.visualization.data.gui_model import (
        EndpointRef, GuiTransmissionLine,
    )
    from esfex.visualization.workflows.grid_mapping_quality import (
        estimate_line_capacity_mw, estimate_line_pu_params,
    )
    from esfex.visualization.workflows.grid_mapping_steps import (
        _BusNN, _build_bus_adjacency, _find_connected_components, _haversine_km,
    )

    counts = {"tapped": 0, "linked": 0}
    _V_TOL = 0.10  # buses within 10 % kV are the "same" voltage level

    def _new_id(prefix: str, existing: set) -> str:
        n = 0
        while f"{prefix}{n}" in existing:
            n += 1
        return f"{prefix}{n}"

    def _seg_proj(plat, plng, alat, alng, blat, blng):
        """Great-circle-ish projection of P onto segment A-B in local metres;
        returns (dist_m, qlat, qlng)."""
        kx = 111_000.0 * math.cos(math.radians(plat))
        ax, ay = (alng - plng) * kx, (alat - plat) * 111_000.0
        bx, by = (blng - plng) * kx, (blat - plat) * 111_000.0
        dx, dy = bx - ax, by - ay
        denom = dx * dx + dy * dy
        t = 0.0 if denom < 1e-9 else max(0.0, min(1.0, -(ax * dx + ay * dy) / denom))
        qx, qy = ax + t * dx, ay + t * dy
        dist = math.hypot(qx, qy)
        return dist, plat + qy / 111_000.0, plng + qx / kx

    def _add_line(from_bus, to_bus, v, length_km, existing_ids, tag):
        r_pu, x_pu, b_pu = estimate_line_pu_params(
            v, length_km, system_base_mva(state))
        fb, tb = state.buses[from_bus], state.buses[to_bus]
        lid = _new_id("reconnect_", existing_ids)
        existing_ids.add(lid)
        state.transmission_lines.append(GuiTransmissionLine(
            line_id=lid, from_bus=from_bus, to_bus=to_bus,
            capacity_mw=estimate_line_capacity_mw(v),
            voltage_kv=v, length_km=length_km,
            reactance_pu=x_pu, resistance_pu=r_pu, susceptance_pu=b_pu,
            waypoints=[GeoPoint(fb.latitude, fb.longitude),
                       GeoPoint(tb.latitude, tb.longitude)],
            from_endpoint=EndpointRef("bus", from_bus),
            to_endpoint=EndpointRef("bus", to_bus),
            frequency_hz=fb.frequency_hz, current_type=fb.current_type,
        ))

    for _round in range(30):
        adj = _build_bus_adjacency(state)
        comps = _find_connected_components(adj)
        if len(comps) <= 1:
            break
        main = max(comps, key=len)
        line_ids = {ln.line_id for ln in state.transmission_lines}
        bus_ids = set(state.buses)

        # Per-voltage nearest-bus index over the current main component.
        by_v: dict[int, list[str]] = defaultdict(list)
        for b in main:
            bb = state.buses.get(b)
            if bb and (bb.latitude or bb.longitude):
                by_v[round(bb.voltage_kv)].append(b)
        nn_by_v = {v: _BusNN(state, ids) for v, ids in by_v.items()}
        # Main-component line segments per voltage, for tapping.
        segs_by_v: dict[int, list] = defaultdict(list)
        for ln in state.transmission_lines:
            if ln.from_bus in main and ln.to_bus in main and ln.from_bus != ln.to_bus:
                a, b = state.buses.get(ln.from_bus), state.buses.get(ln.to_bus)
                if a and b and (a.latitude or a.longitude) and (b.latitude or b.longitude):
                    segs_by_v[round((ln.voltage_kv or a.voltage_kv) or 0)].append((ln, a, b))

        made = 0
        for comp in comps:
            if comp is main:
                continue
            # Best link (B) and best tap (C) for this component.
            best_link = None   # (dist_km, pid, tid, v)
            best_tap = None    # (dist_m, pid, ln, qlat, qlng, v)
            for pid in comp:
                p = state.buses.get(pid)
                if not p or (p.latitude == 0.0 and p.longitude == 0.0):
                    continue
                pv = round(p.voltage_kv)
                nn = nn_by_v.get(pv)
                if nn is not None:
                    tid, dkm = nn.nearest(p.latitude, p.longitude)
                    if tid and dkm <= max_km and (best_link is None or dkm < best_link[0]):
                        best_link = (dkm, pid, tid, p.voltage_kv)
                for ln, a, b in segs_by_v.get(pv, ()):  # tap candidates
                    dist_m, qlat, qlng = _seg_proj(
                        p.latitude, p.longitude,
                        a.latitude, a.longitude, b.latitude, b.longitude)
                    if dist_m <= snap_km * 1000 and (best_tap is None or dist_m < best_tap[0]):
                        best_tap = (dist_m, pid, ln, qlat, qlng, p.voltage_kv)

            # Prefer a tap when a line is closer than the best bus link.
            if best_tap is not None and (
                best_link is None or best_tap[0] / 1000.0 <= best_link[0]):
                dist_m, pid, ln, qlat, qlng, v = best_tap
                # Split ``ln`` at the projection Q: new junction bus J,
                # ln → (from..J), new line (J..to), and pid → J.
                jid = _new_id("junction_", bus_ids)
                bus_ids.add(jid)
                state.buses[jid] = GuiBus(
                    bus_id=jid, name=jid.replace("_", " ").title(),
                    parent_node=state.buses[ln.from_bus].parent_node,
                    voltage_kv=v, latitude=qlat, longitude=qlng, role="connection",
                    frequency_hz=state.buses[ln.from_bus].frequency_hz)
                orig_to = ln.to_bus
                half = (ln.length_km or _haversine_km(
                    state.buses[ln.from_bus].latitude, state.buses[ln.from_bus].longitude,
                    state.buses[orig_to].latitude, state.buses[orig_to].longitude)) / 2.0
                ln.to_bus = jid
                ln.to_endpoint = EndpointRef("bus", jid)
                _add_line(jid, orig_to, v, half, line_ids, "tap-half")
                _add_line(pid, jid, v, max(dist_m / 1000.0, 0.02), line_ids, "tap-stub")
                counts["tapped"] += 1
                made += 1
            elif best_link is not None:
                dkm, pid, tid, v = best_link
                _add_line(pid, tid, v, max(dkm, 0.02), line_ids, "link")
                counts["linked"] += 1
                made += 1

        if made == 0:
            break

    return counts


def _absorb_dysfunctional_islands(
    state: GuiSystemState, result: ParseResult,
) -> dict[str, int]:
    """Absorb dysfunctional isolated islands into the connected grid (PyPSA-style).

    After bounded reconnection, the components that remain isolated split into:

    * **functional** — contain BOTH generation and demand: a self-sufficient
      subsystem (e.g. an isolated island grid). Kept as-is.
    * **dysfunctional** — contain generation XOR demand (or neither): a data
      artefact (remote OSM fragment). Its generation can never dispatch and its
      demand can never be served, yet both are real quantities — a ≥20 MW plant
      and the summed demand of many such fragments move the regional balance.

    So, rather than drop them, this **moves** each dysfunctional island's
    generators / batteries / electrolyzers and its demand_fraction to the
    nearest bus of a KEPT component (main + functional islands), then deletes the
    island's now-empty buses and lines. Energy and capacity are preserved; the
    dead topology is removed. Mirrors PyPSA's assign-to-nearest-retained-bus.
    """
    from esfex.visualization.workflows.grid_mapping_steps import (
        _BusNN, _build_bus_adjacency, _find_connected_components,
    )

    counts = {"gens_moved": 0, "demand_moved": 0,
              "buses_removed": 0, "islands_absorbed": 0}

    # Demand is assigned in a LATER Grid Builder step (demand distribution),
    # not during the build. Before that, every bus reads demand_fraction == 0,
    # so the "gen XOR demand" test below would condemn EVERY real islanded
    # subsystem — Hokkaido, Shikoku, Okinawa (each a genuine synchronous area
    # tied to Honshu only by HVDC, which is excluded from AC adjacency) — as a
    # dead OSM fragment and delete it, relocating its generation to the mainland.
    # The next step then assigns demand to those now-empty island nodes, which
    # can neither import nor self-generate → they shed at VOLL (Japan's ~25 %
    # spurious load shed). Absorption is only meaningful once demand exists, so
    # skip it entirely while the model is still demand-less: keep the faithful
    # topology; the islands stay as isolated subsystems that balance locally.
    has_demand = any(
        (b.demand_fraction or 0.0) > 0.0 and b.role in ("load", "mixed")
        for b in state.buses.values()
    )
    if not has_demand:
        return counts

    adj = _build_bus_adjacency(state)
    comps = _find_connected_components(adj)
    if len(comps) <= 1:
        return counts
    main = max(comps, key=len)

    def _has_gen(comp):
        return any(g.bus in comp for g in state.generators.values())

    def _has_demand(comp):
        return any(
            (state.buses[b].demand_fraction or 0.0) > 0.0
            and state.buses[b].role in ("load", "mixed")
            for b in comp
        )

    kept: set[str] = set()
    dysfunctional: list[set] = []
    for comp in comps:
        if comp is main or (_has_gen(comp) and _has_demand(comp)):
            kept |= comp
        else:
            dysfunctional.append(comp)
    if not dysfunctional or not kept:
        return counts

    nn = _BusNN(state, kept)

    def _nearest_kept(bid):
        b = state.buses.get(bid)
        if not b or (b.latitude == 0.0 and b.longitude == 0.0):
            return None
        tid, _ = nn.nearest(b.latitude, b.longitude)
        return tid

    remove: set[str] = set()
    for comp in dysfunctional:
        remove |= comp
        counts["islands_absorbed"] += 1
        # Move supply equipment to the nearest kept bus.
        for g in state.generators.values():
            if g.bus in comp:
                tgt = _nearest_kept(g.bus)
                if tgt:
                    g.bus = tgt
                    counts["gens_moved"] += 1
        for bat in state.batteries.values():
            if bat.bus in comp:
                tgt = _nearest_kept(bat.bus)
                if tgt:
                    bat.bus = tgt
        for el in state.electrolyzers.values():
            if getattr(el, "bus", None) in comp:
                tgt = _nearest_kept(el.bus)
                if tgt:
                    el.bus = tgt
        # Move demand to the nearest kept bus (make it a load bus if needed).
        for bid in comp:
            bus = state.buses.get(bid)
            if bus and (bus.demand_fraction or 0.0) > 0.0:
                tgt = _nearest_kept(bid)
                if tgt:
                    tb = state.buses[tgt]
                    if tb.role not in ("load", "mixed"):
                        tb.role = "load"
                    tb.demand_fraction = (tb.demand_fraction or 0.0) + bus.demand_fraction
                    counts["demand_moved"] += 1

    # Delete the absorbed islands' buses and any element referencing them.
    state.transmission_lines[:] = [
        ln for ln in state.transmission_lines
        if ln.from_bus not in remove and ln.to_bus not in remove
    ]
    state.transformers[:] = [
        t for t in state.transformers
        if t.from_bus not in remove and t.to_bus not in remove
    ]
    state.acdc_converters[:] = [
        c for c in state.acdc_converters
        if c.from_bus not in remove and c.to_bus not in remove
    ]
    if hasattr(state, "freq_converters"):
        state.freq_converters[:] = [
            c for c in state.freq_converters
            if c.from_bus not in remove and c.to_bus not in remove
        ]
    for bid in remove:
        state.buses.pop(bid, None)
    counts["buses_removed"] = len(remove)
    return counts


# Two buses of different voltage this close are one substation: the
# transformer between their levels is inferred. Two substations farther apart
# are separate sites (San Pedro de Macorís: the 230 kV Quisqueya yard and a
# 138 kV substation 620 m away have no transformer between them).
_SAME_SITE_KM = 0.3


def _connect_colocated_voltage_levels(
    state: GuiSystemState, result: ParseResult, radius_km: float,
    same_site_km: float = _SAME_SITE_KM,
) -> int:
    """Tie the voltage levels of one substation with an auto-transformer.

    Voltage-aware line endpoints (#18) can leave a substation with a separate
    bus per voltage level — correct, but electrically disconnected. Adjacent
    levels (sorted high→low) of buses in the same node get a transformer,
    unless one already bridges them there, in two cases:

    * **Same site.** The two buses lie within ``same_site_km`` of each other:
      they are one substation, and its transformer physically exists.
    * **Needed.** The two buses lie within ``radius_km`` (chained) and their
      levels are not connected at all through the rest of the network: without
      the transformer one of them would be an island.

    Two different-voltage substations farther apart than ``same_site_km``
    whose levels the network already connects elsewhere are separate sites
    and get none: a transformer there would open a path the real grid does
    not have.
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

    by_node: dict[int, list[str]] = {}
    for bid, b in state.buses.items():
        if (b.voltage_kv or 0) > 0:
            by_node.setdefault(int(b.parent_node), []).append(bid)

    def _dist(a, b):
        ba, bb = state.buses[a], state.buses[b]
        return _haversine_km(ba.latitude, ba.longitude, bb.latitude, bb.longitude)

    def _clusters(bids, km):
        parent = {bid: bid for bid in bids}

        def _find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for i in range(len(bids)):
            for j in range(i + 1, len(bids)):
                if _dist(bids[i], bids[j]) <= km:
                    parent[_find(bids[i])] = _find(bids[j])
        out: dict[str, list[str]] = {}
        for bid in bids:
            out.setdefault(_find(bid), []).append(bid)
        return list(out.values())

    added = 0

    def _add(node, bus_hi, bus_lo, v_hi, v_lo):
        nonlocal added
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

    # Every site's own transformers first: whether two levels are connected
    # elsewhere depends on them
    for rule_km in (same_site_km, radius_km):
        for node, bids in by_node.items():
            for members in _clusters(bids, rule_km):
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
                    same_site = rule_km == same_site_km and d <= same_site_km
                    needed = rule_km == radius_km and _root(bh) != _root(bl)
                    if same_site or needed:
                        _add(node, bh, bl, v_hi, v_lo)
                        bridged.add(frozenset((v_hi, v_lo)))

    if added:
        result.transformers_added += added
    return added


def _tie_fragments_to_grid(state: GuiSystemState, result: ParseResult,
                           fragment: set) -> list[str]:
    """Join each node's level of untagged distribution to the node's grid.

    ``fragment`` holds the buses given medium voltage because no line of
    known voltage reaches them although the grid is near (rule
    ``unreached_mv`` of ``_propagate_voltage``). Such a level reaches the
    grid, if at all, at a few places, and an equivalent network keeps it as a
    level of its own in every node it crosses. In each node that also holds
    buses of known voltage and where no transformer of the data joins the
    two, a transformer joins the fragment bus and the node's bus of the
    nearest level that are closest to each other: distribution is fed from
    the grid of its area, so the node's demand on that level can be served.
    Only buses on lines count: a plant whose connection is not mapped is
    the generation-island step's. It stands for every substation of the
    node that feeds that level, so it
    is rated at least at the lines that reach the node's grid buses: a
    standard bank (150 MVA at 69 kV) left 322 of the 544 MW of a node of
    Santo Domingo unserved. A node with fragment buses only gets none.
    Returns the names of the nodes that got one.
    """
    B = state.buses
    frag = {bid for bid in fragment if bid in B}
    if not frag:
        return []
    on_lines = {bid for ln in state.transmission_lines
                if not getattr(ln, "decorative", False)
                for bid in (ln.from_bus, ln.to_bus)}
    by_node: dict[int, tuple[list, list]] = {}
    for bid, b in B.items():
        if (b.voltage_kv or 0) <= 0:
            continue
        f, g = by_node.setdefault(int(b.parent_node), ([], []))
        if bid not in frag:
            g.append(bid)
        elif bid in on_lines:
            f.append(bid)
    joined = {frozenset((tr.from_bus, tr.to_bus)) for tr in state.transformers}
    nodes = getattr(state, "nodes", None) or []
    tied: list[str] = []
    for node, (f, g) in sorted(by_node.items()):
        if not f or not g:
            continue
        if any(frozenset((x, y)) in joined for x in f for y in g):
            continue
        v_lo = _normalize_voltage_kv(B[f[0]].voltage_kv)
        grid = [y for y in g if y in on_lines] or g
        # The grid level nearest the fragment's, the lower one on a tie
        v_hi = min({_normalize_voltage_kv(B[y].voltage_kv) for y in grid},
                   key=lambda v: (abs(v - v_lo), v))
        if v_hi == v_lo:
            continue
        d, bh, bl = min(
            (_haversine_km(B[y].latitude, B[y].longitude,
                           B[x].latitude, B[x].longitude), y, x)
            for y in grid if _normalize_voltage_kv(B[y].voltage_kv) == v_hi
            for x in f)
        hi, lo = (bh, bl) if v_hi > v_lo else (bl, bh)
        v_a, v_b = max(v_hi, v_lo), min(v_hi, v_lo)
        gset = set(g)
        reach = sum(float(ln.capacity_mw or 0) for ln in state.transmission_lines
                    if not getattr(ln, "decorative", False)
                    and (ln.from_bus in gset or ln.to_bus in gset))
        mva = max(estimate_transformer_mva(v_a), reach)
        state.transformers.append(GuiTransformer(
            name=f"Auto TR {v_a:.0f}/{v_b:.0f}kV",
            from_bus=hi, to_bus=lo, from_node=node, to_node=node,
            from_voltage_kv=v_a, to_voltage_kv=v_b,
            rated_power_mva=mva,
            impedance_pu=estimate_transformer_impedance_pu(
                mva, v_a / v_b if v_b > 0 else 2.0, system_base_mva(state)),
            losses_fraction=estimate_transformer_losses_fraction(mva),
            latitude=B[hi].latitude, longitude=B[hi].longitude,
        ))
        result.transformers_added += 1
        tied.append(nodes[node].name if 0 <= node < len(nodes) else str(node))
    return tied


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
        centroids=centroids, force_node=force_node,
    )

    # LV side bus (slight offset)
    offset = 0.0003
    props_lv = {"voltage_kv": v_low}
    _, to_bus = _ensure_bus_at(
        state, tr.latitude + offset, tr.longitude + offset,
        f"{tr.name} LV",
        snap_km * 0.5, result, props=props_lv,
        centroids=centroids, force_node=force_node,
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


# ── Phase 6: Converter ──────────────────────────────────────────────


def _create_converter(
    state: GuiSystemState,
    conv: GridFeature,
    snap_km: float,
    result: ParseResult,
    centroids: dict,
    force_node: int | None,
) -> None:
    """Create an AC/DC converter from a GridFeature."""
    v = conv.voltage_kv if conv.voltage_kv > 0 else 0.0   # 0: inferred later

    # AC side bus
    props_ac = {"voltage_kv": v, "current_type": "AC"}
    node_idx, ac_bus = _ensure_bus_at(
        state, conv.latitude, conv.longitude,
        f"{conv.name} AC",
        snap_km, result, props=props_ac,
        centroids=centroids, force_node=force_node,
    )

    # DC side bus (slight offset)
    offset = 0.0003
    props_dc = {"voltage_kv": v, "current_type": "DC"}
    _, dc_bus = _ensure_bus_at(
        state, conv.latitude + offset, conv.longitude + offset,
        f"{conv.name} DC",
        snap_km * 0.5, result, props=props_dc,
        centroids=centroids, force_node=force_node,
    )

    if ac_bus == dc_bus:
        result.warnings.append(_tr("grid_builder.report_converter_selfloop",
                                   name=conv.name, bus=ac_bus))
        return

    cap = conv.capacity_mw if conv.capacity_mw > 0 else 100.0

    state.acdc_converters.append(GuiACDCConverter(
        name=conv.name,
        from_bus=ac_bus,
        to_bus=dc_bus,
        from_voltage_kv=v,
        dc_voltage_kv=v,
        rated_power_mva=cap,
        latitude=conv.latitude,
        longitude=conv.longitude,
    ))
    result.acdc_converters_added += 1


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
