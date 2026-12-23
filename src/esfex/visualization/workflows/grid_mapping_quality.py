"""Completeness predicates and physical-default heuristics for Grid Builder.

Two responsibilities:

* :func:`is_feature_complete` — decides whether a fetched
  :class:`GridFeature` carries enough information to be turned into a
  meaningful network element. Used to drive the optional
  *Skip incomplete* toggle in :class:`GridMappingBuildStep`.
* The ``estimate_*`` helpers — fill in physically-reasonable defaults
  (R/X/B per-unit, transformer impedance, battery efficiency by
  chemistry) for fields that the source databases routinely lack.

Heuristics are deliberately rough; they are calibrated to typical AC
transmission practice (50/60 Hz, overhead lines) rather than any
specific utility's spec. The point is to replace zero-defaults with
values that won't blow up downstream load-flow / dispatch.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from esfex.visualization.workflows.grid_mapping_fetchers import (
        GridFeature,
    )


# ── Completeness ─────────────────────────────────────────────────────


def is_feature_complete(f: "GridFeature") -> bool:
    """Return True if *f* carries enough info to model a useful element.

    The criteria are intentionally lenient — we only reject features
    that would produce an element with all-zero physics. Borderline
    cases (capacity from heuristic, voltage from substation type) are
    accepted; the heuristics module fills the rest.
    """
    t = f.feature_type
    # TOPOLOGY elements (lines, transformers, converters, substations) define
    # the network graph. They are NEVER dropped for a missing voltage — OSM
    # very often omits the voltage tag, and dropping these for that reason
    # deletes the grid's edges/nodes, fragmenting the network so badly it can
    # only be "reconnected" by fabricating artificial lines. Voltage is
    # inferred / defaulted during the build instead. Only a missing GEOMETRY
    # (a line that cannot be drawn at all) makes a topology element unusable.
    if t == "line":
        return len(f.line_coords) >= 2  # geometry only; voltage inferred
    if t in ("transformer", "converter", "substation"):
        return True  # keep — voltage inferred/defaulted during build
    # NON-topology elements are attached to a bus and do not affect
    # connectivity, so dropping a genuinely-empty one is safe.
    if t == "generator":
        # Need positive capacity AND some idea of fuel/type
        return f.capacity_mw > 0 and bool(f.fuel or f.gen_type)
    if t == "battery":
        # Need either power or energy capacity
        return f.capacity_mw > 0 or f.energy_mwh > 0
    if t in ("fuel_entry", "fuel_storage"):
        # These come from OSM tagging; presence of a name is the floor
        return bool(f.name)
    # Unknown type — don't filter
    return True


# ── Physical defaults ────────────────────────────────────────────────


# Typical per-km positive-sequence parameters for overhead AC lines, by
# voltage class. Values are order-of-magnitude figures from utility
# planning handbooks; calibrated for ACSR conductors and standard
# tower geometry. (R, X) in ohm/km, B in microsiemens/km.
# Canonical overhead AC standard line types per nominal voltage level. A
# feature's line is mapped to the type with the *closest* nominal voltage
# (PyPSA-Earth's approach); the per-km impedance AND the thermal current rating
# come from the same row so capacity and impedance stay mutually consistent.
#
# The EHV rows model the LARGE bundled conductors real transmission lines use
# (e.g. 490–810 mm² Al/St, 2–4 sub-conductors per phase), NOT the modest
# Al/St 240/40 the earlier table assumed. A single 240 mm² 2-bundle rates a
# 500 kV circuit at ~1.8 GW, roughly half of what an actual 500 kV circuit
# carries (~3–3.5 GW); on a load-heavy grid (e.g. Tokyo, ~35 GW into a mesh
# whose min-cut was thereby ~2× under-rated) this alone forced massive spurious
# load shed, while low-load grids (Cuba) never noticed. i_nom is the per-circuit
# thermal ampacity; capacity scales with num_circuits.
#   (V_nom_kV, r_ohm/km, x_ohm/km, c_nF/km, i_nom_kA per circuit)
_STD_LINE_TYPES: list[tuple[float, float, float, float, float]] = [
    (33.0,  0.200, 0.390, 8.6,  0.45),
    (66.0,  0.120, 0.390, 8.9,  0.65),
    (110.0, 0.075, 0.375, 9.3,  1.00),
    (132.0, 0.070, 0.365, 9.4,  1.05),
    (220.0, 0.045, 0.300, 12.8, 2.00),   # 2-bundle 490/65 220
    (300.0, 0.030, 0.263, 13.4, 2.80),   # 3-bundle 490/65 300
    (380.0, 0.022, 0.245, 14.0, 3.60),   # 4-bundle 490/65 380
    (500.0, 0.016, 0.268, 13.2, 4.30),   # 4-bundle 810/70 500
    (750.0, 0.011, 0.274, 13.3, 5.80),   # 6-bundle 810/70 750
]

# Thermal-rating margin applied to the ampacity. This is NOT an N-1 derate —
# N-1 security is a separate, optional constraint (see N1SecurityConfig); baking
# a 30 % contingency derate into every line's base rating double-counts it and
# starves the plain UC. 0.9 keeps only a modest thermal headroom.
_LINE_SECURITY_FACTOR = 0.9
_OMEGA_50HZ = 2.0 * 3.141592653589793 * 50.0  # rad/s, for shunt susceptance


def _nearest_std_line_type(
    voltage_kv: float,
) -> tuple[float, float, float, float, float]:
    """Standard line type whose nominal voltage is closest to *voltage_kv*."""
    v = voltage_kv if voltage_kv and voltage_kv > 0 else 110.0
    return min(_STD_LINE_TYPES, key=lambda t: abs(t[0] - v))


def estimate_line_rxb_per_km(
    voltage_kv: float,
) -> tuple[float, float, float]:
    """Return (R, X, B) per km for an overhead AC line at *voltage_kv*.

    R, X in ohm/km, B in microsiemens/km, taken from the nearest standard
    line type. Shunt susceptance B = omega * C is derived from the type's
    per-km capacitance at 50 Hz.
    """
    _v, r, x, c_nf, _i = _nearest_std_line_type(voltage_kv)
    b_uS_km = _OMEGA_50HZ * c_nf * 1e-3  # omega * C(nF) -> microsiemens/km
    return (r, x, b_uS_km)


def estimate_line_capacity_mw(
    voltage_kv: float,
    num_circuits: int = 1,
) -> float:
    """Thermal capacity (MW) from the nearest standard line type.

    Apparent power per circuit S = sqrt(3) * V * I_nom (MVA), derated by the
    N-1 security factor and scaled by the number of parallel circuits. This
    replaces the previous voltage-step lookup so capacity is consistent with
    the impedance taken from the same line type.
    """
    v_nom, _r, _x, _c, i_nom = _nearest_std_line_type(voltage_kv)
    v = voltage_kv if voltage_kv and voltage_kv > 0 else v_nom
    s_per_circuit = (3.0 ** 0.5) * v * i_nom  # MVA (MW at unity power factor)
    return s_per_circuit * _LINE_SECURITY_FACTOR * max(1, num_circuits)


# Current rating (kA) of a direct-current circuit: that of PyPSA's
# "HVDC XLPE 1000" line type, the one PyPSA-Earth gives every DC line.
_DC_LINE_I_NOM_KA = 1.638


def estimate_dc_line_capacity_mw(
    voltage_kv: float,
    num_circuits: int = 1,
) -> float:
    """Capacity (MW) of a direct-current line without a rating in the data.

    ``V × I_nom`` per circuit, times the circuits: how PyPSA-Earth rates a
    DC line (``_set_lines_s_nom_from_linetypes``: ``i_nom × v_nom ×
    num_parallel``, with no factor of √3), with the current of the only DC
    line type it uses. The estimate of an AC line of the same voltage gave
    Japan's four links 10,288 MW for the 3,200 MW they are built for; this
    one gives 3,522 MW.
    """
    v = float(voltage_kv or 0.0)
    if v <= 0:
        return 0.0
    return v * _DC_LINE_I_NOM_KA * max(1, num_circuits)


def system_base_mva(state) -> float:
    """The system's per-unit power base ``ac_power_flow.base_mva`` (100 MVA
    when unset), on which every estimated line and transformer impedance is
    expressed."""
    return float(getattr(getattr(state, "ac_power_flow", None), "base_mva", 0.0)
                 or 100.0)


def estimate_line_pu_params(
    voltage_kv: float,
    length_km: float,
    base_mva: float = 100.0,
) -> tuple[float, float, float]:
    """Per-unit (R, X, B) for a line of given V/length on *base_mva* base.

    ``Z_base = V^2 / S_base`` (ohm). Series R/X are divided; shunt
    susceptance is multiplied by ``Z_base``. Returns (r_pu, x_pu, b_pu).
    Returns zeros if ``voltage_kv`` ≤ 0 or ``length_km`` ≤ 0.
    """
    if voltage_kv <= 0 or length_km <= 0:
        return (0.0, 0.0, 0.0)
    r_km, x_km, b_uS_km = estimate_line_rxb_per_km(voltage_kv)
    z_base = (voltage_kv ** 2) / base_mva  # ohm (line-line, 3φ)
    r_pu = (r_km * length_km) / z_base
    x_pu = (x_km * length_km) / z_base
    # B in pu: b_S = b_uS * 1e-6 ; multiply by Z_base to get pu
    b_pu = (b_uS_km * 1e-6 * length_km) * z_base
    return (r_pu, x_pu, b_pu)


def estimate_transformer_mva(v_high_kv: float) -> float:
    """Typical substation transformer / autotransformer bank rating by the
    high-side voltage.

    A flat 100 MVA default throttles inter-voltage-level power transfer in a
    transmission-only model: every step-down/interconnection caps at 100 MVA,
    so bulk power injected on the HV backbone cannot reach load at other
    levels (the binding constraint in a >=110 kV network). These are
    order-of-magnitude ratings for the whole transformer BANK at a substation
    (a major node runs several units in parallel), sized so the step-down
    capacity is consistent with the line capacity feeding it — otherwise the
    transformers, not the lines, silently become the delivery bottleneck.
    """
    if v_high_kv >= 500:
        return 2000.0
    if v_high_kv >= 275:
        return 1200.0
    if v_high_kv >= 220:
        return 800.0
    if v_high_kv >= 154:
        return 500.0
    if v_high_kv >= 110:
        return 300.0
    return 150.0


def estimate_transformer_impedance_pu(
    rated_mva: float,
    ratio: float = 2.0,
    system_base_mva: float = 100.0,
) -> float:
    """Typical short-circuit impedance referred to the system base.

    A transformer's impedance is near-constant on its *own* rating:
    about 6 % below 10 MVA (distribution units) and 10 % from 10 MVA up.
    On the system base ``S_base`` it is ``z_own × S_base / S_rated`` for
    every size, so a small unit couples its buses weakly and a large one
    tightly.  (Units under 100 MVA used to get a flat 0.06 / 0.10 p.u.
    whatever their rating and the system base.)

    The result is floored at 0.005 p.u. to avoid unphysically rigid
    coupling on very large units.  An unknown rating (``rated_mva <= 0``)
    gives 0.10 p.u.  ``ratio`` is reserved for future autotransformer
    refinement (typical ~8 %, GSU ~14 %, etc.).
    """
    del ratio  # reserved
    if rated_mva <= 0:
        return 0.10
    z_own = 0.06 if rated_mva < 10.0 else 0.10
    return max(0.005, z_own * system_base_mva / rated_mva)


def estimate_transformer_losses_fraction(rated_mva: float) -> float:
    """Total losses (load + no-load) as fraction of rated power.

    Modern power transformers: ~0.3–0.7 %. Smaller units leak more.
    """
    if rated_mva <= 0:
        return 0.005
    if rated_mva < 10.0:
        return 0.008
    if rated_mva < 100.0:
        return 0.005
    return 0.004


def estimate_battery_efficiencies(
    fuel_or_chemistry: str,
) -> tuple[float, float]:
    """Return (charge_eff, discharge_eff) by chemistry hint.

    Recognises common labels: lithium / li-ion, lead-acid, flow,
    sodium-sulfur, pumped-hydro. Falls back to li-ion-like values.
    """
    s = (fuel_or_chemistry or "").lower().replace("-", "").replace("_", "")
    if "pumped" in s or "phs" in s:
        return (0.85, 0.90)        # round-trip ~76 %
    if "lead" in s:
        return (0.85, 0.85)        # ~72 %
    if "flow" in s or "vrfb" in s or "vanadium" in s:
        return (0.80, 0.85)        # ~68 %
    if "sodium" in s or "nas" in s:
        return (0.85, 0.90)        # ~76 %
    # Default: lithium-ion-class
    return (0.95, 0.95)            # ~90 %


# ── Generator defaults by fuel ───────────────────────────────────────


# Per-fuel operating defaults.  Sources: NREL ATB 2024, IEA WEO 2023,
# EIA Form-860 / 923 statistics for US fleet, EPRI dynamics database
# for inertia.  These are *fleet averages* meant to give a usable
# starting point for screening studies; project-specific values from
# the source database always take precedence.
#
# Field meanings (consumed by ``GuiGeneratorInstance``):
#   eff_at_rated   – LHV electrical efficiency at full load
#   eff_at_min     – ditto at min_power
#   min_power_frac – min_power / rated_power (technical minimum)
#   ramp_up_frac   – fraction of rated_power per HOUR (matches Julia
#                    solver semantics).  CCGT/diesel/hydro can ramp
#                    full capacity in <1 h so they're effectively
#                    unconstrained at typical hourly resolution.
#   ramp_down_frac – idem
#   min_up_h       – minimum on-time after start (hours)
#   min_down_h     – minimum off-time after shutdown (hours)
#   start_up_cost_per_mw – $ per MW of capacity per cold start
#   inertia_s      – synchronous inertia constant H (seconds)
#   life_time_yr   – book life (years)
#   degradation_rate – annual capacity degradation (fraction)
_GEN_DEFAULTS_BY_FUEL: dict[str, dict] = {
    # key matches _FUEL_ALIASES canonical keys in grid_mapping_builder
    "sun": {
        "eff_at_rated": 1.0, "eff_at_min": 1.0,
        "min_power_frac": 0.0, "ramp_up_frac": 1.0, "ramp_down_frac": 1.0,
        "min_up_h": 0, "min_down_h": 0,
        "start_up_cost_per_mw": 0.0, "inertia_s": 0.0,
        "life_time_yr": 25, "degradation_rate": 0.005,
    },
    "wind": {
        "eff_at_rated": 1.0, "eff_at_min": 1.0,
        "min_power_frac": 0.0, "ramp_up_frac": 1.0, "ramp_down_frac": 1.0,
        "min_up_h": 0, "min_down_h": 0,
        "start_up_cost_per_mw": 0.0, "inertia_s": 0.0,
        "life_time_yr": 25, "degradation_rate": 0.003,
    },
    "water": {
        "eff_at_rated": 0.90, "eff_at_min": 0.85,
        "min_power_frac": 0.10, "ramp_up_frac": 1.0, "ramp_down_frac": 1.0,
        "min_up_h": 1, "min_down_h": 1,
        "start_up_cost_per_mw": 0.0, "inertia_s": 3.0,
        "life_time_yr": 50, "degradation_rate": 0.002,
    },
    "geothermal": {
        "eff_at_rated": 0.15, "eff_at_min": 0.12,
        "min_power_frac": 0.50, "ramp_up_frac": 0.40, "ramp_down_frac": 0.40,
        "min_up_h": 24, "min_down_h": 24,
        "start_up_cost_per_mw": 80.0, "inertia_s": 4.0,
        "life_time_yr": 30, "degradation_rate": 0.005,
    },
    # CCGT (combined cycle, default for "naturalgas" — most common)
    "naturalgas": {
        "eff_at_rated": 0.55, "eff_at_min": 0.40,
        "min_power_frac": 0.40, "ramp_up_frac": 1.0, "ramp_down_frac": 1.0,
        "min_up_h": 4, "min_down_h": 2,
        "start_up_cost_per_mw": 60.0, "inertia_s": 5.0,
        "life_time_yr": 30, "degradation_rate": 0.005,
    },
    "coal": {
        "eff_at_rated": 0.38, "eff_at_min": 0.30,
        "min_power_frac": 0.40, "ramp_up_frac": 0.60, "ramp_down_frac": 0.60,
        "min_up_h": 8, "min_down_h": 8,
        "start_up_cost_per_mw": 90.0, "inertia_s": 6.0,
        "life_time_yr": 40, "degradation_rate": 0.005,
    },
    # Reciprocating diesel engines: small, fast, no real commitment cost.
    "diesel": {
        "eff_at_rated": 0.42, "eff_at_min": 0.32,
        "min_power_frac": 0.30, "ramp_up_frac": 1.0, "ramp_down_frac": 1.0,
        "min_up_h": 0, "min_down_h": 0,
        "start_up_cost_per_mw": 30.0, "inertia_s": 2.0,
        "life_time_yr": 25, "degradation_rate": 0.010,
    },
    # Steam-cycle plants burning HFO / heavy fuel oil (large central
    # stations like Cuba's Termoeléctricas). Closer to coal behaviour
    # than to diesel engines: long start-up, high min, slow ramps.
    "fuel_oil": {
        "eff_at_rated": 0.34, "eff_at_min": 0.28,
        "min_power_frac": 0.40, "ramp_up_frac": 0.50, "ramp_down_frac": 0.50,
        "min_up_h": 6, "min_down_h": 6,
        "start_up_cost_per_mw": 80.0, "inertia_s": 5.5,
        "life_time_yr": 35, "degradation_rate": 0.006,
    },
    "nuclear": {
        "eff_at_rated": 0.33, "eff_at_min": 0.30,
        "min_power_frac": 0.50, "ramp_up_frac": 0.30, "ramp_down_frac": 0.30,
        "min_up_h": 168, "min_down_h": 168,
        "start_up_cost_per_mw": 250.0, "inertia_s": 6.0,
        "life_time_yr": 60, "degradation_rate": 0.002,
    },
    "biomass": {
        "eff_at_rated": 0.28, "eff_at_min": 0.22,
        "min_power_frac": 0.40, "ramp_up_frac": 0.50, "ramp_down_frac": 0.50,
        "min_up_h": 6, "min_down_h": 4,
        "start_up_cost_per_mw": 70.0, "inertia_s": 5.0,
        "life_time_yr": 30, "degradation_rate": 0.008,
    },
    "biogas": {
        "eff_at_rated": 0.38, "eff_at_min": 0.30,
        "min_power_frac": 0.30, "ramp_up_frac": 1.0, "ramp_down_frac": 1.0,
        "min_up_h": 1, "min_down_h": 1,
        "start_up_cost_per_mw": 30.0, "inertia_s": 3.0,
        "life_time_yr": 25, "degradation_rate": 0.008,
    },
    "waste": {
        "eff_at_rated": 0.25, "eff_at_min": 0.20,
        "min_power_frac": 0.50, "ramp_up_frac": 0.40, "ramp_down_frac": 0.40,
        "min_up_h": 12, "min_down_h": 12,
        "start_up_cost_per_mw": 80.0, "inertia_s": 5.0,
        "life_time_yr": 25, "degradation_rate": 0.008,
    },
    "otec": {
        "eff_at_rated": 0.05, "eff_at_min": 0.04,
        "min_power_frac": 0.30, "ramp_up_frac": 1.0, "ramp_down_frac": 1.0,
        "min_up_h": 2, "min_down_h": 2,
        "start_up_cost_per_mw": 40.0, "inertia_s": 2.0,
        "life_time_yr": 30, "degradation_rate": 0.005,
    },
}


def estimate_generator_defaults(canonical_fuel: str) -> dict:
    """Return a kwargs dict with sensible defaults for a generator.

    Returns the full operating profile for the canonical fuel (efficiencies,
    min power fraction, ramp rates, on/off times, start-up cost, inertia,
    lifetime, degradation). Callers should apply these only when the
    source data lacks an explicit value.
    """
    return _GEN_DEFAULTS_BY_FUEL.get(canonical_fuel, {})


# ── Frequency inference ─────────────────────────────────────────────


def _box(la_min: float, la_max: float,
         lo_min: float, lo_max: float) -> list[tuple[float, float]]:
    """A lat/lng bounding box as a polygon."""
    return [(la_min, lo_min), (la_min, lo_max), (la_max, lo_max), (la_max, lo_min)]


# Mains-frequency regions, as (Hz, polygon of (lat, lng) vertices). The FIRST
# region containing a point decides; anywhere outside all of them is 50 Hz
# (the world default: Europe, Africa, India, China, Australia, most of Asia).
# Polygons are coarse country outlines that follow the borders where a 60 Hz
# country meets a 50 Hz one; 50 Hz entries carve exceptions (islands,
# neighbours) out of the 60 Hz areas listed after them.
# Source: World map of mains electricity systems.
_FREQUENCY_REGIONS: list[tuple[float, list[tuple[float, float]]]] = [
    # ── 50 Hz exceptions inside the 60 Hz areas below ──
    # Greenland (west of it, Baffin Bay / Nares Strait, is Canada).
    (50.0, [(59.0, -43.0), (59.5, -49.0), (64.0, -56.0), (70.0, -61.0),
            (75.0, -68.0), (76.5, -74.0), (78.0, -73.5), (80.0, -68.5),
            (81.5, -63.5), (82.3, -61.3), (84.0, -60.0), (84.0, -10.0),
            (59.0, -10.0)]),
    # Saint Pierre and Miquelon.
    (50.0, _box(46.7, 47.2, -56.5, -56.1)),
    # Jamaica.
    (50.0, _box(17.6, 18.6, -78.5, -76.1)),
    # Lesser Antilles: Guadeloupe, Dominica, Martinique, Saint Lucia,
    # Saint Vincent & the Grenadines and Grenada; Barbados.
    (50.0, _box(15.8, 16.55, -61.85, -61.0)),
    (50.0, _box(15.15, 15.7, -61.5, -61.2)),
    (50.0, _box(14.35, 14.9, -61.25, -60.8)),
    (50.0, _box(13.65, 14.15, -61.1, -60.85)),
    (50.0, _box(11.95, 13.4, -61.85, -61.1)),
    (50.0, _box(13.0, 13.4, -59.7, -59.4)),
    # Curaçao and Bonaire (Aruba, to the west, is 60 Hz).
    (50.0, _box(11.95, 12.45, -69.2, -68.15)),
    # French Guiana (between 60 Hz Suriname and Brazil).
    (50.0, _box(2.1, 6.0, -54.0, -51.65)),
    # Bahrain (inside the Saudi Arabia outline).
    (50.0, _box(25.75, 26.35, 50.35, 50.85)),
    # ── 60 Hz ──
    # North America: USA (incl. Alaska, Hawaii), Canada, Mexico, Bermuda.
    (60.0, _box(14.5, 84.0, -169.0, -52.0)),
    (60.0, _box(51.0, 56.0, -180.0, -169.0)),   # Aleutians
    (60.0, _box(51.0, 53.5, 172.0, 180.0)),     # Aleutians (west of 180°)
    # Central America & the Caribbean (Cuba, Panama, Costa Rica, Honduras...).
    (60.0, _box(7.0, 23.5, -93.0, -59.0)),
    # South America: Colombia, Venezuela, Ecuador (incl. Galápagos), Peru,
    # Brazil, Guyana, Suriname. The southern edge follows Brazil's borders
    # with Uruguay, Argentina, Paraguay and Bolivia, then Peru's with
    # Bolivia and Chile; Bolivia, Paraguay, Chile, Argentina and Uruguay
    # are 50 Hz.
    (60.0, [(13.5, -82.0), (11.5, -60.0), (9.0, -57.0), (7.0, -52.0),
            (3.0, -32.0), (-8.0, -32.0), (-20.0, -28.0), (-34.2, -52.8),
            (-33.75, -53.4), (-32.56, -53.38), (-31.87, -54.16),
            (-30.9, -55.53), (-30.38, -56.45), (-30.18, -57.6),
            (-29.75, -57.09), (-28.66, -56.0), (-27.6, -54.67),
            (-27.15, -53.85), (-26.25, -53.65), (-25.6, -53.85),
            (-25.59, -54.59), (-24.07, -54.27), (-22.54, -55.73),
            (-22.1, -56.52), (-22.08, -57.98), (-20.17, -58.15),
            (-19.3, -58.0), (-19.0, -57.68), (-17.9, -57.5),
            (-16.3, -58.3), (-15.5, -60.2), (-13.5, -61.9), (-12.5, -63.5),
            (-10.8, -65.35), (-9.7, -65.4), (-9.9, -66.6), (-11.0, -68.75),
            (-10.95, -69.57), (-12.5, -68.7), (-14.3, -69.2),
            (-15.5, -69.4), (-16.56, -69.04), (-17.3, -69.6),
            (-17.5, -69.5), (-18.35, -70.38), (-18.35, -82.0),
            (-5.0, -82.0), (-2.0, -92.5), (2.0, -92.5), (2.0, -82.0)]),
    # Saudi Arabia (its neighbours — Jordan, Iraq, Kuwait, Qatar, UAE, Oman,
    # Yemen — and Egypt / Sudan / Eritrea across the Red Sea are 50 Hz).
    (60.0, [(29.36, 34.95), (29.19, 36.07), (29.9, 37.5), (31.5, 37.0),
            (32.23, 39.3), (31.0, 41.5), (29.1, 44.7), (29.06, 46.42),
            (28.53, 48.43), (27.8, 49.7), (26.5, 50.35), (25.0, 50.6),
            (24.75, 50.8), (24.6, 51.3), (24.25, 51.58), (22.93, 52.58),
            (22.7, 55.2), (19.0, 52.0), (18.6, 49.1), (17.0, 47.6),
            (17.0, 47.0), (17.3, 46.4), (17.4, 44.2), (16.4, 42.78),
            (16.4, 41.6), (18.0, 40.2), (22.0, 38.0), (26.0, 35.8),
            (27.9, 34.6), (28.5, 34.75)]),
    # Korea.
    (60.0, _box(33.0, 39.0, 124.0, 132.0)),
    # Philippines (Sabah, Malaysia, to the south-west is 50 Hz).
    (60.0, [(21.5, 116.5), (21.5, 127.0), (6.5, 127.0), (4.5, 125.8),
            (4.5, 119.3), (7.6, 117.6), (7.6, 116.0)]),
    # Taiwan with Penghu; Kinmen and Matsu off the (50 Hz) Fujian coast.
    (60.0, [(24.0, 119.2), (25.0, 120.5), (25.45, 121.4), (25.7, 122.2),
            (24.0, 122.5), (21.8, 121.9), (21.8, 120.7), (23.0, 119.2)]),
    (60.0, _box(24.38, 24.55, 118.21, 118.5)),
    (60.0, _box(25.93, 26.4, 119.88, 120.52)),
    # Japan WEST of the Fossa Magna (60 Hz half): Kyushu, Shikoku, Chugoku,
    # Kansai, Chubu, Hokuriku and Okinawa, bounded by the Itoigawa (Niigata)
    # – Fuji River (Shizuoka) line. East of it — Kanto (Tokyo), Tohoku,
    # Hokkaido — is 50 Hz (the world default, so no region needed).
    (60.0, [(37.0, 137.85), (38.0, 137.6), (38.0, 135.0), (35.5, 130.5),
            (34.0, 129.0), (33.0, 128.0), (30.0, 127.0), (24.0, 122.5),
            (23.8, 125.0), (25.5, 131.8), (28.0, 131.5), (31.5, 132.3),
            (32.0, 133.5), (33.0, 136.0), (34.3, 138.4), (35.12, 138.63)]),
    # Liberia (Sierra Leone, Guinea and Côte d'Ivoire around it are 50 Hz).
    (60.0, [(6.95, -11.55), (7.6, -10.6), (8.4, -10.3), (8.55, -9.5),
            (7.75, -9.2), (7.45, -8.5), (6.6, -8.4), (5.8, -7.6),
            (4.35, -7.5), (4.0, -7.7), (6.5, -12.0)]),
    # US Pacific territories and freely associated states: Guam & Northern
    # Marianas, Palau, Micronesia, Marshall Islands, American Samoa.
    (60.0, _box(13.0, 20.7, 144.5, 146.2)),
    (60.0, _box(2.8, 8.3, 131.0, 134.8)),
    (60.0, _box(0.8, 10.2, 137.5, 163.2)),
    (60.0, _box(4.5, 14.8, 160.7, 172.2)),
    (60.0, _box(-14.6, -11.0, -171.2, -168.1)),
    # French Polynesia.
    (60.0, _box(-28.0, -7.8, -155.0, -134.0)),
]


def _in_polygon(lat: float, lng: float,
                poly: list[tuple[float, float]]) -> bool:
    """Even-odd ray casting test of (lat, lng) against a (lat, lng) polygon
    (planar, fine for country-scale outlines away from the poles and 180°)."""
    inside = False
    j = len(poly) - 1
    for i in range(len(poly)):
        yi, xi = poly[i]
        yj, xj = poly[j]
        if (yi > lat) != (yj > lat):
            x_cross = xi + (lat - yi) * (xj - xi) / (yj - yi)
            if lng < x_cross:
                inside = not inside
        j = i
    return inside


def infer_frequency_hz(lat: float, lng: float) -> float:
    """Return the standard mains frequency (50 or 60 Hz) for a location.

    Looks the point up in coarse country outlines of the (relatively few)
    60 Hz countries, with the 50 Hz islands and neighbours inside those
    outlines checked first; everywhere else defaults to 50 Hz, the world
    standard. Japan straddles both: WEST of the Fossa Magna (Itoigawa –
    Fuji River) is 60 Hz (Osaka, Nagoya, Kyushu), EAST is 50 Hz
    (Tokyo/Kanto, Tohoku, Hokkaido). Verified against OSM: Kanto power
    infrastructure carries ``frequency=50``.
    """
    for hz, poly in _FREQUENCY_REGIONS:
        if _in_polygon(lat, lng, poly):
            return hz
    return 50.0


# ── Node operating defaults (reserves / losses) ────────────────────

# ── Retroactive realistic-defaults application ─────────────────────


def apply_realistic_generator_defaults(
    state, force: bool = False,
) -> dict[str, int]:
    """Re-apply per-fuel defaults to generators already in *state*.

    Used by the auto-fix tool to repair YAMLs created before the default
    table existed (or with bad legacy values like min_power = rated_power
    on a thermal plant). For each generator we leave any value the user
    *plausibly* set on purpose, and only fix obviously degenerate ones:

    * ``min_power == rated_power`` on a unit whose technology has a
      published technical minimum below 100 % (e.g. a 500 MW CCGT being
      forced to operate at 100 % always).
    * ``min_power == 0`` on a unit whose technology requires a non-zero
      technical minimum (a 500 MW coal plant cannot turn down to 0 MW
      while staying online).
    * ``ramp_up == 0`` or ``ramp_down == 0`` (a unit that physically
      cannot change output between time steps would be infeasible).
    * ``min_up == 0`` and ``min_down == 0`` on units whose technology has
      published commitment constraints (e.g. nuclear: 168 h on/off).
    * ``inertia == 0`` on a synchronous machine.

    With ``force=True``, all of the above fields are reset from the
    defaults regardless of current value (useful as an "apply realistic
    defaults" button on the auto-fix dialog).

    Returns a dict with counts per field that was touched.
    """
    counts = {
        "min_power": 0, "ramp_up": 0, "ramp_down": 0,
        "min_up": 0, "min_down": 0,
        "inertia": 0, "start_up_cost": 0,
        "eff_at_rated": 0, "eff_at_min": 0,
    }
    if not state.generators:
        return counts

    # Lazy import to avoid the QApplication cost during pure data tests.
    from esfex.visualization.workflows.grid_mapping_builder import (
        _normalize_fuel_key,
    )

    for gid, gen in state.generators.items():
        canonical = _normalize_fuel_key(gen.fuel) if gen.fuel else ""
        d = _GEN_DEFAULTS_BY_FUEL.get(canonical)
        if not d:
            continue
        rp = float(getattr(gen, "rated_power", 0) or 0)
        if rp <= 0:
            continue

        # NOTE: min_power on the schema / Julia model is a *fraction* of
        # rated, not MW absolute. Storing MW here caused 70% UC-mode load
        # shed on cuba.yaml because Julia re-multiplies by rated and gets
        # an impossible floor.
        target_min_frac = d.get("min_power_frac", 0.0)
        target_ru = d.get("ramp_up_frac", 0.0)
        target_rd = d.get("ramp_down_frac", 0.0)
        target_mup = int(d.get("min_up_h", 0))
        target_mdn = int(d.get("min_down_h", 0))
        target_inertia = d.get("inertia_s", 0.0)
        target_su = rp * d.get("start_up_cost_per_mw", 0.0)
        target_e_rated = d.get("eff_at_rated", 0.35)
        target_e_min = d.get("eff_at_min", 0.25)

        # min_power (as a fraction 0–1): fix if 0 and the tech requires
        # a non-zero technical minimum, OR if the unit is forced to run
        # at 100 % (cur_min == 1.0) while the tech can turn down lower.
        cur_min = float(getattr(gen, "min_power", 0) or 0)
        bad_min = (
            (cur_min == 0 and target_min_frac > 0)
            or (cur_min >= 1.0 - 1e-6 and target_min_frac < 1.0)
        )
        if force or bad_min:
            gen.min_power = target_min_frac
            counts["min_power"] += 1

        # ramp rates: a literal 0 is infeasible (the unit can't move).
        cur_ru = float(getattr(gen, "ramp_up", 0) or 0)
        if force or (cur_ru == 0 and target_ru > 0):
            gen.ramp_up = target_ru
            counts["ramp_up"] += 1
        cur_rd = float(getattr(gen, "ramp_down", 0) or 0)
        if force or (cur_rd == 0 and target_rd > 0):
            gen.ramp_down = target_rd
            counts["ramp_down"] += 1

        # commitment constraints: only fix if BOTH are zero AND the
        # tech has non-trivial defaults (don't touch peakers / VRE).
        cur_mup = int(getattr(gen, "min_up", 0) or 0)
        cur_mdn = int(getattr(gen, "min_down", 0) or 0)
        if force or (cur_mup == 0 and cur_mdn == 0
                     and (target_mup > 0 or target_mdn > 0)):
            gen.min_up = target_mup
            gen.min_down = target_mdn
            counts["min_up"] += 1
            counts["min_down"] += 1

        # inertia: 0 on a synchronous machine is wrong (but VRE has 0).
        cur_h = float(getattr(gen, "inertia", 0) or 0)
        if force or (cur_h == 0 and target_inertia > 0):
            gen.inertia = target_inertia
            counts["inertia"] += 1

        # start-up cost: 0 with a non-VRE tech is unrealistic
        cur_su = float(getattr(gen, "start_up_cost", 0) or 0)
        if force or (cur_su == 0 and target_su > 0):
            gen.start_up_cost = target_su
            counts["start_up_cost"] += 1

        # efficiencies: only fix if both are at the GuiGeneratorInstance
        # defaults (0.35 / 0.25), which is the smell of "never set".
        if force or (
            abs(getattr(gen, "eff_at_rated", 0) - 0.35) < 1e-6
            and abs(getattr(gen, "eff_at_min", 0) - 0.25) < 1e-6
        ):
            gen.eff_at_rated = target_e_rated
            gen.eff_at_min = target_e_min
            counts["eff_at_rated"] += 1
            counts["eff_at_min"] += 1

    return counts


def repair_fuel_consistency(state) -> dict[str, int]:
    """Make the fuel catalog and supply network consistent with generators.

    Three repairs, applied in order:

    1. **Catalog**: every distinct ``gen.fuel`` referenced by a generator
       must exist in ``state.fuels``. If missing and we have defaults
       for the canonical key in ``_FUEL_DEFAULTS``, create it; otherwise
       create a minimal generic entry.
    2. **Technologies**: every fuel in the catalog needs at least one
       technology in ``state.technologies`` so the GUI element tree
       stays browsable. Created from ``_TECH_DEFAULTS`` when available.
    3. **Supply**: every non-renewable fuel referenced by a generator
       must be supplied by at least one ``fuel_entry_point``. The fix
       attaches the fuel to an existing entry point if one exists,
       otherwise creates a single new entry on the largest-demand node.

    Returns counts of items created so the caller can summarise the fix.
    """
    from esfex.visualization.data.gui_model import (
        FuelEntryParams, GeoPoint, GuiFuel, GuiFuelEntryPoint, GuiTechnology,
        RENEWABLE_FUELS,
    )
    from esfex.visualization.workflows.grid_mapping_builder import (
        _FUEL_DEFAULTS, _TECH_DEFAULTS, _normalize_fuel_key,
    )

    counts = {"fuels_added": 0, "techs_added": 0, "fuel_entries_updated": 0}

    if not state.generators:
        return counts

    # ── 1. Catalog: register missing fuels ───────────────────────────
    catalog_keys: dict[str, str] = {}  # canonical_key → fuel_id
    for fid, fuel in state.fuels.items():
        catalog_keys[_normalize_fuel_key(fid)] = fid
        if fuel.name:
            catalog_keys.setdefault(_normalize_fuel_key(fuel.name), fid)

    referenced: dict[str, str] = {}  # canonical → original gen.fuel string
    for gen in state.generators.values():
        if gen.fuel and gen.fuel != "None":
            referenced.setdefault(_normalize_fuel_key(gen.fuel), gen.fuel)

    for canonical, raw in referenced.items():
        if canonical in catalog_keys:
            continue
        if canonical in _FUEL_DEFAULTS:
            d = _FUEL_DEFAULTS[canonical]
            fuel_id = d["fuel_id"]
            state.fuels[fuel_id] = GuiFuel(
                fuel_id=fuel_id, name=d["name"],
                unit=d.get("unit"),
                emission_factor=d.get("emission_factor", 0.0),
                energy_content=d.get("energy_content"),
                price_base=d.get("price_base", 0.0),
            )
        else:
            fuel_id = raw.replace(" ", "_")
            state.fuels[fuel_id] = GuiFuel(fuel_id=fuel_id, name=raw)
        catalog_keys[canonical] = fuel_id
        counts["fuels_added"] += 1

    # ── 2. Technologies: ensure each catalog fuel has one ────────────
    tech_fuel_keys: set[str] = set()
    for tech in state.technologies.values():
        if tech.fuel:
            tech_fuel_keys.add(_normalize_fuel_key(tech.fuel))

    for canonical, fuel_id in catalog_keys.items():
        if canonical in tech_fuel_keys or canonical not in _TECH_DEFAULTS:
            continue
        tdef = _TECH_DEFAULTS[canonical]
        # Pick a unique tech_id
        base = tdef["name"].replace(" ", "_")
        tech_id = base
        n = 1
        while tech_id in state.technologies:
            tech_id = f"{base}_{n}"
            n += 1
        state.technologies[tech_id] = GuiTechnology(
            tech_id=tech_id,
            name=tdef["name"],
            category=tdef["category"],
            fuel=fuel_id,
            life_time=tdef.get("life_time", 25),
            eff_at_rated=tdef.get("eff_at_rated", 0.35),
            eff_at_min=tdef.get("eff_at_min", 0.25),
        )
        tech_fuel_keys.add(canonical)
        counts["techs_added"] += 1

    # ── 3. Supply: ensure every non-renewable fuel has an entry ──────
    # Build per-fuel index of which fuel_entry_points already supply it
    supplied: set[str] = set()
    for fe in state.fuel_entry_points:
        for f in fe.fuels:
            supplied.add(_normalize_fuel_key(f))

    needed_for_supply: list[str] = []  # fuel_id values, deduplicated
    for canonical, fuel_id in catalog_keys.items():
        if canonical in supplied:
            continue
        # Skip renewables — they don't need a supply chain
        fuel_obj = state.fuels.get(fuel_id)
        names = {fuel_id}
        if fuel_obj and fuel_obj.name:
            names.add(fuel_obj.name)
        if any(n in RENEWABLE_FUELS for n in names) or canonical in (
            "sun", "wind", "water", "geothermal", "otec", "none"
        ):
            continue
        # Only add supply if some generator actually references it
        if canonical in referenced:
            needed_for_supply.append(fuel_id)

    if needed_for_supply:
        # Attach to existing entry, or create one on the largest node
        if state.fuel_entry_points:
            entry = state.fuel_entry_points[0]
        else:
            # Pick the node with the highest demand (or first node)
            target_node = 0
            best_demand = -1.0
            target_lat, target_lng = 0.0, 0.0
            for node in state.nodes:
                d = float(getattr(node.demand, "peak_mw", 0) or 0)
                if d > best_demand:
                    best_demand = d
                    target_node = node.index
                    target_lat = node.centroid_lat
                    target_lng = node.centroid_lng
            coord = GeoPoint(target_lat, target_lng)
            entry = GuiFuelEntryPoint(
                name="Auto Fuel Import",
                fuels=[],
                node=target_node,
                coordinate=coord,
            )
            state.fuel_entry_points.append(entry)
        for fid in needed_for_supply:
            if fid not in entry.fuels:
                entry.fuels.append(fid)
                entry.fuel_params.setdefault(fid, FuelEntryParams())
                counts["fuel_entries_updated"] += 1

    return counts


def _delivery_level(buses: list, on_lines: set, supply: set, stations: set) -> list:
    """The buses at the lowest voltage among those that carry lines or host
    no generation and, where any does, end a transformer (see
    :func:`delivery_buses`)."""
    from esfex.visualization.workflows.grid_mapping_fetchers import _normalize_voltage_kv

    eligible = [b for b in buses if (b.voltage_kv or 0) > 0
                and (b.bus_id in on_lines or b.bus_id not in supply)]
    if not eligible:
        return []
    eligible = [b for b in eligible if b.bus_id in stations] or eligible
    v_min = min(_normalize_voltage_kv(b.voltage_kv) for b in eligible)
    return [b for b in eligible if _normalize_voltage_kv(b.voltage_kv) == v_min]


def _delivery_sets(state) -> tuple[set, set, set]:
    """The buses at a line end, those that host supply, and those that end a
    transformer."""
    on_lines = {bid for ln in (getattr(state, "transmission_lines", None) or [])
                if not getattr(ln, "decorative", False)
                for bid in (ln.from_bus, ln.to_bus)}
    supply = {getattr(u, "bus", None)
              for name in ("generators", "batteries", "electrolyzers")
              for u in (getattr(state, name, None) or {}).values()}
    stations = {bid for tr in (getattr(state, "transformers", None) or [])
                for bid in (tr.from_bus, tr.to_bus)}
    return on_lines, supply, stations


def _ac_buses(buses: list) -> list:
    """The AC buses, or all of them when there is none: a DC bus is a point
    of a link and takes no demand while the node has an AC bus."""
    from esfex.visualization.data.gui_model import is_dc
    return [b for b in buses if not is_dc(b)] or list(buses)


def delivery_buses(state, buses: list) -> list:
    """The buses of one node that take its demand when its places are not
    told apart.

    Demand is delivered at the lowest voltage level of the node's
    substations: the lowest voltage among its buses that carry lines or host
    no generation (a generator terminal behind its step-up transformer is
    not a delivery point) and end a transformer. A 230 kV line that only
    crosses a node leaves a bus there, but no load is connected to it
    (finding 23 of the Caribbean case: Puerto Rico had up to 62 % of a
    node's demand on such a bus). A distribution line that ends in the node
    away from its substations leaves a bus at the bottom voltage, but it
    is one feeder, not the node's supply: Puerto Rico's Caguas had its
    127 MW peak on a 13.2 kV bus fed by two 9 MW lines, beside its 38 kV
    bus behind a 900 MVA 115/38 kV transformer. A node without a transformer
    delivers at the lowest voltage of those buses. A DC bus is a point of a
    link and takes no demand while the node has an AC bus. Returns ``buses``
    itself when none qualifies.
    """
    buses = _ac_buses(buses)
    return _delivery_level(buses, *_delivery_sets(state)) or buses


def substation_delivery_buses(state, buses: list, sets=None) -> list:
    """The delivery buses of each substation among *buses*, one node's.

    Every substation of the network supplies the places nearest to it, at
    the lowest voltage the network keeps there: ``substation_lv`` of
    PyPSA-Eur and PyPSA-Earth. A network built from 110 kV up holds many
    substations whose transformer to distribution is below its lowest
    voltage; they deliver demand as those with a transformer do.

    A substation is the buses that transformers join, or that share a
    position; the rule of :func:`delivery_buses` applies within each. The
    buses of a node reduced to one bus per voltage level share its position,
    so there it is the rule of the node. *sets* is ``_delivery_sets(state)``,
    for a caller that asks for many nodes.
    """
    buses = _ac_buses(buses)
    sets = sets or _delivery_sets(state)
    root = {b.bus_id: b.bus_id for b in buses}

    def find(x):
        while root[x] != x:
            root[x] = root[root[x]]
            x = root[x]
        return x

    for tr in (getattr(state, "transformers", None) or []):
        if tr.from_bus in root and tr.to_bus in root:
            root[find(tr.from_bus)] = find(tr.to_bus)
    at: dict = {}
    for b in buses:
        first = at.setdefault((b.latitude, b.longitude), b.bus_id)
        root[find(b.bus_id)] = find(first)
    sites: dict[str, list] = {}
    for b in buses:
        sites.setdefault(find(b.bus_id), []).append(b)
    return [b for site in sites.values()
            for b in _delivery_level(site, *sets)] or buses


def node_delivery_points(state) -> dict[int, list[tuple[float, float]]]:
    """Per node index, where its network delivers demand: the positions of
    the delivery buses of its substations
    (:func:`substation_delivery_buses`), one per site."""
    by_node: dict[int, list] = {}
    for b in (getattr(state, "buses", None) or {}).values():
        by_node.setdefault(b.parent_node, []).append(b)
    sets = _delivery_sets(state)
    out: dict[int, list[tuple[float, float]]] = {}
    for ni, buses in by_node.items():
        out[ni] = sorted({(float(b.latitude), float(b.longitude))
                          for b in substation_delivery_buses(state, buses, sets)
                          if b.latitude or b.longitude})
    return out


def demand_anchors(state) -> list[tuple[float, float, int]]:
    """Where the network delivers demand: ``(lat, lng, node index)`` of each
    delivery point.

    Demand goes to the substation it is nearest to and a node takes what its
    substations take, the order of PyPSA-Eur and PyPSA-Earth. The points of
    a node are those its reduction kept (``GuiNode.delivery_points``), or
    else the positions of its delivery buses (:func:`node_delivery_points`).
    A node without a bus has none: the dispatch could not serve its demand.
    """
    live = node_delivery_points(state)
    out: list[tuple[float, float, int]] = []
    for nd in (getattr(state, "nodes", None) or []):
        if nd.index not in live:
            continue
        pts = (list(getattr(nd, "delivery_points", None) or [])
               or live[nd.index]
               or [(nd.centroid_lat, nd.centroid_lng)])
        out.extend((float(la), float(lo), nd.index) for la, lo in pts)
    return out


def repair_bus_roles_and_demand(state) -> dict[str, int]:
    """Assign bus roles + demand_fraction based on physical topology.

    Rationale: with the legacy default ``role="load", demand_fraction=1.0``
    on every bus, the operational LP fragments node demand equally across
    *all* buses in the node — including HV transmission junctions that
    physically have no consumers attached. The bus-balance constraints
    then force phantom demand at those junctions, requiring transit
    through internal lines that often have no capacity for it. The model
    becomes spuriously infeasible.

    Physical heuristic (PowerFactory / ETAP convention):

    * **mixed** — bus with supply-side equipment (generator, battery,
      electrolyzer) that also takes demand: a node without a ``load`` bus
      puts its demand there.
    * **load** — bus is a feeder terminal: low-voltage (< ``HV_THRESHOLD``)
      OR is the *to_bus* of a step-down transformer. Hosts demand only.
    * **connection** — junction that takes no demand: a transmission bus
      without equipment, or a bus whose generator or battery is its only
      use (``BusConfig``: a connection bus connects generators, batteries,
      transformers or lines; a mixed bus has generation and demand).

    After role assignment the function redistributes ``demand_fraction``
    across each node's ``load`` + ``mixed`` buses, weighted by the
    rated_power_mva of any step-down transformer ending at that bus
    (its rough downstream capacity) or equally if no such transformer
    is found.

    Buses whose role the user picked in the bus form
    (``role_user_set``) keep that role: they are never re-classified or
    promoted, a user ``connection`` bus never receives demand, and a user
    ``mixed`` bus counts as a demand carrier like a ``load`` bus.

    Returns counts of buses whose role / demand changed.
    """
    HV_THRESHOLD_KV = 100.0  # Above this, presume transmission-only by default

    counts = {
        "buses_role_changed": 0,
        "buses_demand_changed": 0,
        "nodes_redistributed": 0,
        "nodes_without_demand_bus": 0,
    }
    if not state.buses:
        return counts
    roles_before = {bid: b.role for bid, b in state.buses.items()}

    def _fixed(b) -> bool:
        return bool(getattr(b, "role_user_set", False))

    # Index supply-equipment buses
    supply_buses: set[str] = set()
    for gen in state.generators.values():
        if gen.bus:
            supply_buses.add(gen.bus)
    for bat in state.batteries.values():
        if bat.bus:
            supply_buses.add(bat.bus)
    for el in state.electrolyzers.values():
        if el.bus:
            supply_buses.add(el.bus)
    for fe in state.fuel_entry_points:
        # FE is anchored at a node, but if any storage/route lands at a
        # specific bus we'd index it; for now node-level entry points
        # don't pin a bus.
        pass

    # Index transformer endpoints. The `to_bus` end is the downstream
    # (LV) side and is where feeders / loads typically hang.
    transformer_to_bus_capacity: dict[str, float] = {}
    transformer_from_bus: set[str] = set()
    for tr in state.transformers:
        if tr.from_bus:
            transformer_from_bus.add(tr.from_bus)
        if tr.to_bus:
            cap = float(getattr(tr, "rated_power_mva", 0) or 0)
            transformer_to_bus_capacity[tr.to_bus] = (
                transformer_to_bus_capacity.get(tr.to_bus, 0) + cap
            )

    # Index buses that are endpoints of real transmission lines
    transmission_endpoints: set[str] = set()
    for ln in state.transmission_lines:
        if ln.from_bus:
            transmission_endpoints.add(ln.from_bus)
        if ln.to_bus:
            transmission_endpoints.add(ln.to_bus)

    # Buses per node — a node with a single bus MUST host its demand on that
    # bus (it is the node's only possible demand sink), so it can never be a
    # pure HV "connection". This is exactly the case after the L2+
    # equivalent-network reduction (one node bus carrying all gen+demand):
    # without this guard those HV node buses are demoted to "connection" and
    # the node's demand is silently dropped.
    from collections import Counter as _Counter
    _buses_per_node = _Counter(b.parent_node for b in state.buses.values())

    # ── Phase 1: assign role per bus ──
    new_roles: dict[str, str] = {}
    for bid, bus in state.buses.items():
        if _fixed(bus):
            new_roles[bid] = bus.role
            continue
        v = float(bus.voltage_kv or 0)
        has_supply = bid in supply_buses
        is_xfm_to = bid in transformer_to_bus_capacity
        is_xfm_from = bid in transformer_from_bus

        if has_supply:
            # Bus hosts generation / storage: a demand carrier only when the
            # node has no load bus (Phase 3); without demand it ends as a
            # connection bus (Phase 4).
            role = "mixed"
        elif _buses_per_node.get(bus.parent_node, 0) <= 1:
            # Sole bus of its node — the only demand sink, so it must carry
            # load regardless of voltage or transformer topology.
            role = "load"
        elif is_xfm_to and v <= HV_THRESHOLD_KV:
            # Down-stream side of a step-down transformer, LV side.
            # Feeders attach here → load.
            role = "load"
        elif v < HV_THRESHOLD_KV and not is_xfm_from:
            # Low-voltage, not a primary side → likely distribution feeder.
            role = "load"
        else:
            # HV junction or pure transit node.
            role = "connection"

        new_roles[bid] = role

    # ── Phase 2: apply role changes (preserve existing demand_fraction) ──
    # IMPORTANT: do NOT reset demand_fraction here.  A non-trivial
    # existing distribution (e.g. ``bus_14=0.7, bus_17=0.2, bus_18=0.1``)
    # encodes Grid Builder / GIS knowledge about feeder sizes that
    # equal-split would destroy.  Phase 3 only touches nodes whose
    # current demand_fraction sum does not reconcile to 1.0.
    for bid, bus in state.buses.items():
        bus.role = new_roles[bid]
        # A user "connection" bus carries no demand (schema invariant).
        if _fixed(bus) and bus.role == "connection" and bus.demand_fraction != 0.0:
            bus.demand_fraction = 0.0
            counts["buses_demand_changed"] += 1

    # ── Phase 3: validate / repair demand_fraction per node ──
    from collections import defaultdict
    buses_by_node: dict[int, list] = defaultdict(list)
    for bid, bus in state.buses.items():
        buses_by_node[bus.parent_node].append(bus)

    SUM_TOL = 0.01  # accept node distributions summing to 1 ± 1 %

    for node_idx, bs in buses_by_node.items():
        # If a valid demand distribution already exists (sum of ALL buses ≈
        # 1.0), it came from the demand-distribution step or the Grid Builder
        # and must be preserved verbatim. Redistributing it here is actively
        # harmful when every bus shares parent_node 0 (Grid Builder networks):
        # the per-node split is then GLOBAL, so it drains demand out of
        # electrically-isolated micro-grids (a wind/hydro island with its own
        # local load) onto the main grid, turning that island into a
        # gen-with-no-demand "surplus" component on every save/load. Only
        # ensure demand-bearing buses keep a demand-eligible role so the solver
        # and the topology audit still count them.
        total_df = sum(b.demand_fraction for b in bs)
        if total_df > 0 and abs(total_df - 1.0) <= SUM_TOL:
            for b in bs:
                if (b.demand_fraction > 0 and b.role not in ("load", "mixed")
                        and not _fixed(b)):
                    b.role = "mixed" if b.bus_id in supply_buses else "load"
            continue

        # Demand only goes to true load buses (feeders / distribution
        # terminals). "mixed" buses host equipment too but their primary
        # role in the planning model is supply, so we exclude them from
        # the demand split — otherwise an HV bus where Termoeléctrica
        # connects would soak up most of the node's residential load
        # despite physically being a generation point.
        # A "mixed" role the user chose is a deliberate demand carrier.
        loads = [b for b in bs
                 if b.role == "load" or (b.role == "mixed" and _fixed(b))]
        if not loads:
            # No load bus → fall back to "mixed" buses.
            loads = [b for b in bs if b.role == "mixed"]
        if not loads:
            # Still nothing — promote the first reasonable bus to load
            # (never one whose role the user fixed).
            free = [b for b in bs if not _fixed(b)]
            fallback = next((b for b in free if b.voltage_kv > 0), None)
            if fallback is None and free:
                fallback = free[0]
            if fallback is None:
                counts["nodes_without_demand_bus"] += 1
                logger.warning(
                    "Node %s: every bus has a user-set 'connection' role, so "
                    "its demand has no bus to go to. Set one bus to 'load' "
                    "or 'mixed'.", node_idx,
                )
                continue
            if fallback is not None:
                # Clear stale fractions on other buses of the node.
                for b in bs:
                    if b is not fallback and b.demand_fraction != 0.0:
                        b.demand_fraction = 0.0
                        counts["buses_demand_changed"] += 1
                fallback.role = "load"
                if abs(fallback.demand_fraction - 1.0) > 1e-9:
                    fallback.demand_fraction = 1.0
                    counts["buses_demand_changed"] += 1
                counts["nodes_redistributed"] += 1
            continue

        # If the existing distribution is plausible (sum ≈ 1.0 and all
        # demand falls on load buses), preserve it — the source carries
        # information about feeder weights that equal-split would erase.
        sum_load_df = sum(b.demand_fraction for b in loads)
        # Stale demand on buses outside the chosen demand-carrier set:
        # cleared here so the load split is the only contribution to the
        # node KCL. Using `loads` as the source of truth covers both
        # branches above — when `loads` is the fallback list of `mixed`
        # buses, those `mixed` are inside `loads` and survive; when true
        # `load` buses exist, any `mixed` with residual df from the
        # importer is treated as stale (mixed buses host generation, not
        # demand — see rationale above).
        loads_ids = {b.bus_id for b in loads}
        non_load_with_df = [b for b in bs
                            if b.bus_id not in loads_ids
                            and b.demand_fraction > 0.0]
        for b in non_load_with_df:
            b.demand_fraction = 0.0
            counts["buses_demand_changed"] += 1

        if abs(sum_load_df - 1.0) <= SUM_TOL and sum_load_df > 0:
            # Distribution already valid — leave it intact.
            continue

        # Otherwise, repair: equal split as a last-resort prior when
        # the Grid Builder hasn't supplied feeder weights.  Real
        # consumer-population weights would require population/GIS
        # data unavailable at planning resolution. Only the node's
        # delivery level takes it (delivery_buses).
        deliver = {b.bus_id for b in delivery_buses(state, loads)}
        for b in loads:
            if b.bus_id not in deliver and b.demand_fraction != 0.0:
                b.demand_fraction = 0.0
                counts["buses_demand_changed"] += 1
        loads = [b for b in loads if b.bus_id in deliver]
        equal_share = 1.0 / len(loads)
        for b in loads:
            if abs(b.demand_fraction - equal_share) > 1e-9:
                b.demand_fraction = equal_share
                counts["buses_demand_changed"] += 1
        counts["nodes_redistributed"] += 1

    # ── Phase 4: a supply bus that takes no demand is a connection bus ──
    # (finding 28 of the Caribbean case: Jamaica's 138 kV buses of Old
    # Harbour and Parnassus, set to "connection" with their plants on them,
    # were saved as "mixed", which offers them to the demand distribution.)
    for b in state.buses.values():
        if b.role == "mixed" and not _fixed(b) and not b.demand_fraction > 0:
            b.role = "connection"
            b.demand_fraction = 0.0

    counts["buses_role_changed"] = sum(
        b.role != roles_before[bid] for bid, b in state.buses.items())
    return counts
