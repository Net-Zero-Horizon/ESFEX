"""Synthetic capacity-factor profiles for non-weather generators.

Targets generator types whose availability is not driven by site-specific
meteorology (thermal, geothermal, biomass, hydro fallback).  Profiles are
parametric — calibrated to industry-standard yearly capacity factors with
the availability outside planned maintenance for thermal units (the
maintenance goes to the interruptions calendar, see ``maintenance.py``)
and an analytical seasonal pattern for hydro.

All functions return a 1-D numpy array of length ``hours`` (default 8760).
Values are bounded in ``[0, 1]`` so the array can be used directly by the
solver as a per-hour derating factor.
"""

from __future__ import annotations

import logging
import math
from typing import Iterable

import numpy as np

logger = logging.getLogger(__name__)

_HOURS_PER_YEAR = 8760


# ── Reference annual availability + planned outage windows ──────────
# Sources: NREL ATB 2024, IEA WEO 2023, EIA EIB-411 forced/planned
# outage statistics. ``annual_cf`` is the long-run mean availability;
# ``maint_weeks`` is the typical planned-outage time per year.
_THERMAL_DEFAULTS: dict[str, dict] = {
    # canonical fuel key (matching grid_mapping_builder._FUEL_ALIASES)
    "naturalgas":  {"annual_cf": 0.92, "maint_weeks": 3},
    "coal":        {"annual_cf": 0.85, "maint_weeks": 4},
    "diesel":      {"annual_cf": 0.90, "maint_weeks": 2},
    "fuel_oil":    {"annual_cf": 0.85, "maint_weeks": 4},
    "nuclear":     {"annual_cf": 0.93, "maint_weeks": 4},
    "geothermal":  {"annual_cf": 0.95, "maint_weeks": 2},
    "biomass":     {"annual_cf": 0.85, "maint_weeks": 3},
    "biogas":      {"annual_cf": 0.85, "maint_weeks": 3},
    "waste":       {"annual_cf": 0.83, "maint_weeks": 3},
}


def thermal_outage_split(
    canonical_fuel: str,
    annual_cf: float | None = None,
    maint_weeks: float | None = None,
) -> tuple[float, float]:
    """``(availability outside maintenance, maintenance weeks)`` of a unit.

    Their year mean is ``annual_cf``: a unit out ``w`` weeks a year is
    available ``annual_cf / (1 - w·168/8760)`` the rest of the time. When
    ``annual_cf`` leaves no room for the weeks (above ``1 - w·168/8760``),
    the maintenance is shortened to ``(1 - annual_cf)·8760/168`` weeks and
    the unit is fully available outside it: the mean is the calibrated
    figure. Defaults come from the fuel family (``_THERMAL_DEFAULTS``).
    """
    defaults = _THERMAL_DEFAULTS.get(
        canonical_fuel,
        {"annual_cf": 0.85, "maint_weeks": 3},
    )
    af = annual_cf if annual_cf is not None else defaults["annual_cf"]
    mw = maint_weeks if maint_weeks is not None else defaults["maint_weeks"]
    af = max(0.0, min(1.0, af))
    out_frac = max(0.0, mw) * 168 / _HOURS_PER_YEAR
    if out_frac >= 1.0 - af:
        short = (1.0 - af) * _HOURS_PER_YEAR / 168
        if mw > 0 and short < mw:
            logger.info(
                "%s: a mean availability of %.3f leaves room for %.2f weeks of "
                "maintenance, not %g: maintenance shortened", canonical_fuel,
                af, short, mw)
        return 1.0, short
    return af / (1.0 - out_frac), mw


def compute_thermal_cf(
    canonical_fuel: str,
    hours: int = _HOURS_PER_YEAR,
    annual_cf: float | None = None,
    maint_weeks: float | None = None,
) -> np.ndarray:
    """Availability profile of a thermal / firm-baseload unit outside its
    planned maintenance: flat, at the availability that, with the
    maintenance weeks out, gives the year mean ``annual_cf``
    (:func:`thermal_outage_split`). The maintenance itself is a window of
    the system's interruptions calendar, placed for the whole fleet by
    :func:`~esfex.plugins.availability_generator.maintenance.schedule_state_maintenance`.
    """
    avail, _ = thermal_outage_split(canonical_fuel, annual_cf, maint_weeks)
    return np.full(hours, avail, dtype=float)


def compute_hydro_cf(
    lat: float,
    hours: int = _HOURS_PER_YEAR,
    annual_cf: float = 0.45,
) -> np.ndarray:
    """Seasonal hydrograph for run-of-river hydro.

    Proxy: northern hemisphere peaks in late spring (snowmelt + spring
    rain), troughs in late summer/early autumn.  Southern hemisphere
    is phase-flipped.  Tropical sites (|lat| < 10°) use a softer
    bimodal pattern (wet/dry seasons).  Final profile is rescaled so
    its annual mean equals ``annual_cf``.
    """
    t = np.arange(hours, dtype=float) / hours  # 0..1 over the year
    if abs(lat) < 10:
        # Two wet seasons (April-May, October-November)
        shape = (
            0.5 + 0.4 * np.sin(2 * math.pi * (t - 0.30))
            + 0.3 * np.sin(4 * math.pi * (t - 0.05))
        )
    else:
        # Single peak in late spring; sign of latitude flips season
        peak_t = 0.40 if lat >= 0 else 0.90
        shape = 0.6 + 0.5 * np.cos(2 * math.pi * (t - peak_t))
    shape = np.clip(shape, 0.05, 1.5)
    # Rescale to match requested annual mean
    if shape.mean() > 0:
        shape *= annual_cf / shape.mean()
    return np.clip(shape, 0.0, 1.0)


def compute_constant_cf(
    annual_cf: float,
    hours: int = _HOURS_PER_YEAR,
) -> np.ndarray:
    """Flat profile (used as ultimate fallback)."""
    return np.full(hours, max(0.0, min(1.0, annual_cf)), dtype=float)


# ── Top-level dispatcher ────────────────────────────────────────────


# Map canonical fuel keys (from grid_mapping_builder._FUEL_ALIASES) to
# the synthetic-profile family they belong to.
SYNTHETIC_FUELS = frozenset({
    "naturalgas", "coal", "diesel", "fuel_oil", "nuclear",
    "geothermal", "biomass", "biogas", "waste",
    "water",  # hydro
    "other",  # last-resort
})


def is_synthetic_fuel(canonical_fuel: str) -> bool:
    return canonical_fuel in SYNTHETIC_FUELS


def compute_synthetic_cf(
    canonical_fuel: str,
    lat: float = 0.0,
    hours: int = _HOURS_PER_YEAR,
) -> np.ndarray:
    """Dispatch to the right synthetic profile by fuel type."""
    f = (canonical_fuel or "").lower()
    if f == "water":
        return compute_hydro_cf(lat, hours=hours)
    if f in _THERMAL_DEFAULTS:
        return compute_thermal_cf(f, hours=hours)
    if f == "other":
        return compute_constant_cf(0.85, hours=hours)
    # Unknown: conservative flat 0.9
    return compute_constant_cf(0.90, hours=hours)
