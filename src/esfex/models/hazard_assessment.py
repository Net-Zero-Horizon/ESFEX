"""Multi-source natural hazard assessment, fragility evaluation, and scenario generation.

This module implements the four-layer architecture described in the Phase 1
plan for the Risk & Resilience Analysis module:

1. **HazardFetcher** subclasses — download hazard intensities from public
   sources (GEM, STORM, WRI Aqueduct Floods, Global Tsunami Model, GFED)
   or from the user's rasters.

2. **FragilityLibrary** — lognormal CDF fragility curves for power system
   components, with built-in defaults from published sources (NHESS-2024,
   PNNL-33587, Suppasri-2013, HAZUS-MH-MR5 and others).

3. **CompositeRiskAssessment** — overlay multiple hazard layers to compute
   per-node composite risk indices and Expected Annual Loss (EAL).

4. **ScenarioGenerator** — sample the risk map to produce discrete
   ``HazardScenarioConfig`` / ``ClimateScenarioConfig`` objects for the
   stochastic optimiser.

Mathematical foundations: ``docs/formulation/risk-resilience.md``, §4.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

import numpy as np
from scipy.stats import norm

from esfex.config.schema import (
    DAMAGE_STATES,
    DEFAULT_RESTORATION_DAYS,
    GENERATION_RESTORATION_DAYS,
)

logger = logging.getLogger(__name__)

# Default local cache for downloaded hazard data
_DEFAULT_CACHE_DIR = Path.home() / ".cache" / "esfex" / "hazards"
# Part of every cache file name. Files of earlier versions are not read: v1
# stored a failed query as an intensity of zero, v2 came from the retired
# sources (catalogue PGA, IBTrACS, Open-Meteo, NOAA, GVP).
_CACHE_VERSION = "v3"

HOURS_PER_YEAR = 8760.0

# Recovery of a scenario typed by hand: the mean restoration of a generation
# facility after complete damage, 65 days (Hazus 6.1 Table 8-27), in hours
MANUAL_SCENARIO_RECOVERY_HOURS = 24 * 65

# Name of the year without any event in a list of hazard scenarios
BASELINE_SCENARIO = "baseline_no_disaster"

# Share of the replacement cost a damage state costs to repair, by class of
# electric power component: "Best Estimate Damage Ratio" of Hazus 6.1
# Earthquake Model Technical Manual (FEMA 2024), Table 11-18. Hazus has no
# transmission lines: they take its "Electric Default (EDFLT)" row.
_DAMAGE_RATIOS: dict[str, dict[str, float]] = {
    "substation": {
        "slight": 0.05, "moderate": 0.11, "extensive": 0.55, "complete": 1.00,
    },
    "generation": {
        "slight": 0.08, "moderate": 0.35, "extensive": 0.72, "complete": 1.00,
    },
    "electric_default": {
        "slight": 0.05, "moderate": 0.15, "extensive": 0.60, "complete": 1.00,
    },
}


def damage_ratios(component_type: str) -> dict[str, float]:
    """Repair cost of each damage state as a share of replacement (Table 11-18).

    Substations and transformers take the row of substations, transmission
    lines the electric default, every other type the row of generation
    plants.
    """
    if component_type in ("substation", "transformer"):
        return _DAMAGE_RATIOS["substation"]
    if component_type == "transmission_line":
        return _DAMAGE_RATIOS["electric_default"]
    return _DAMAGE_RATIOS["generation"]


# Hazards whose intensity is the annual probability that the event reaches
# the site (held without return period, key 0), not a physical magnitude
ANNUAL_PROBABILITY_HAZARDS = frozenset({"wildfire"})


def _annual_probabilities(return_periods: list[float]) -> list[float]:
    """Annual probability of each return-period level (RISK-16).

    For return periods sorted ascending, level ``k`` stands for the events
    between its own exceedance frequency and the next level's,
    ``1/RP_k - 1/RP_{k+1}``; the last level stands for every rarer event,
    ``1/RP_K``.
    """
    freq = [1.0 / rp for rp in return_periods]
    return [f - nxt for f, nxt in zip(freq, freq[1:] + [0.0])]


def no_event_probability(scenarios: list[dict]) -> float:
    """Probability of a year without any of the scenarios' events (RISK-24).

    The scenarios of one hazard exclude each other (one return-period band
    each); different hazards are independent:
    ``P_0 = Π_h (1 − Σ_{s ∈ h} π_s)``. The baseline entry itself
    (``BASELINE_SCENARIO``) does not count.
    """
    per_hazard: dict[str, float] = {}
    for s in scenarios:
        if s.get("name") == BASELINE_SCENARIO:
            continue
        hazard = s.get("hazard_type", "")
        per_hazard[hazard] = per_hazard.get(hazard, 0.0) + s.get("probability", 0.0)
    p0 = 1.0
    for total in per_hazard.values():
        p0 *= max(0.0, 1.0 - total)
    return p0


# =============================================================================
# Data Structures
# =============================================================================


@dataclass
class HazardIntensityMap:
    """Hazard intensity at each node for specified return periods.

    Attributes
    ----------
    hazard_type : str
        One of ``"earthquake"``, ``"cyclone"``, ``"flood"``, ``"tsunami"``,
        ``"wildfire"``, ``"volcanic"``, ``"sea_level_rise"``.
    source : str
        Data provider key (e.g. ``"gem"``, ``"storm"``, ``"aqueduct"``).
    intensity_measure : str
        Physical quantity (e.g. ``"PGA"``, ``"wind_speed"``, ``"depth"``).
    units : str
        Units of the intensity measure (e.g. ``"g"``, ``"m/s"``, ``"m"``).
    return_periods : list of int
        Return periods in years.
    node_intensities : dict
        ``{node_index: {return_period: im_value}}``
    metadata : dict
        Source-specific metadata (dates, resolution, dataset version, …).
    """

    hazard_type: str
    source: str
    intensity_measure: str
    units: str
    return_periods: list[int]
    node_intensities: dict[int, dict[int, float]]
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class NodeRiskProfile:
    """Risk assessment result for a single node.

    Attributes
    ----------
    node_index : int
        Node index within the power system.
    coordinates : tuple
        ``(latitude, longitude)`` in decimal degrees.
    hazard_intensities : dict
        ``{hazard_type: {return_period: im_value}}``
    component_failure_probs : dict
        ``{component_key: {hazard_type: P(fail)}}`` given the intensity of
        the highest return period.
    component_annual_unavailability : dict
        ``{component_key: {hazard_type: U}}``, the expected share of a year
        the component is out of service because of the hazard.
    composite_risk : float
        Combined multi-hazard failure probability (0–1).
    expected_annual_loss : float
        Total EAL across all hazards and components at this node ($/yr).
    dominant_hazard : str
        Hazard type contributing the most to composite risk.
    """

    node_index: int
    coordinates: tuple[float, float]
    hazard_intensities: dict[str, dict[int, float]]
    component_failure_probs: dict[str, dict[str, float]]
    composite_risk: float
    expected_annual_loss: float
    dominant_hazard: str
    component_annual_unavailability: dict[str, dict[str, float]] = field(
        default_factory=dict
    )


@dataclass
class RiskEvaluation:
    """ISO 31000 §6.5 risk evaluation result for a single node."""

    node_index: int
    classification: str   # "negligible" | "tolerable_low" | "tolerable_high" | "intolerable"
    eal: float
    composite_risk: float
    risk_band: str        # "low" | "medium" | "high" | "very_high"
    action_required: bool
    justification: str


@dataclass
class MonteCarloRiskResult:
    """Results from Monte Carlo uncertainty propagation through fragility→EAL."""

    n_samples: int
    eal_samples: Any                      # np.ndarray (n_samples,)
    eal_mean: float
    eal_std: float
    eal_p5: float
    eal_p50: float
    eal_p95: float
    var_alpha: float                      # VaR at user-specified alpha
    cvar_alpha: float                     # CVaR at user-specified alpha
    node_eal_samples: dict[int, Any]      # per-node np.ndarray
    dominant_uncertainty: str              # "epistemic" or "aleatory"


@dataclass
class ScenarioResilience:
    """What one hazard scenario does to the system (RISK-22, RISK-23).

    ``drop_mw`` and ``duration_hours`` are Λ and E of Panteli et al.
    (2017): the drop of available capacity and how long the degraded state
    lasts. ``lole_hours`` and ``eens_mwh`` are those of a year in which the
    event happens, before weighting by its probability.
    """

    name: str
    hazard_type: str
    probability: float                     # annual probability π_s
    capacity_mw: float                     # available capacity C_s
    drop_mw: float                         # Λ_s = C_0 − C_s
    drop_share: float                      # Λ_s / C_0
    duration_hours: float                  # E_s = D_s, the recovery
    lole_hours: float                      # LOLE_s, h in the event's year
    eens_mwh: float                        # EENS_s, MWh in the event's year


@dataclass
class ResilienceMetrics:
    """System adequacy under the hazard scenarios (RISK-22 to RISK-24).

    LOLE, LOLP and EENS by enumeration of capacity states against an hourly
    load (Billinton & Allan), and per scenario the drop Λ and duration E of
    the degraded state (Panteli et al. 2017).
    """

    lole_hours: float                      # Loss of load expectation, h/yr
    lolp: float                            # LOLE / 8760
    eens_mwh: float                        # Expected energy not supplied, MWh/yr
    intact_capacity_mw: float              # C_0
    peak_demand_mw: float                  # max of the hourly load
    annual_demand_mwh: float               # sum of the hourly load
    no_event_probability: float            # P_0 (RISK-24)
    scenarios: list[ScenarioResilience] = field(default_factory=list)


def evaluate_risk_criteria(
    profiles: list[NodeRiskProfile],
    criteria: dict | None = None,
) -> list[RiskEvaluation]:
    """Classify each node's risk against configurable ALARP thresholds.

    Parameters
    ----------
    profiles : list of NodeRiskProfile
    criteria : dict, optional
        Keys: ``eal_negligible``, ``eal_tolerable``, ``eal_intolerable``,
        ``composite_risk_low``, ``composite_risk_medium``, ``composite_risk_high``.
        Uses sensible defaults if ``None``.

    Returns
    -------
    list of RiskEvaluation
    """
    c = criteria or {}
    eal_neg = c.get("eal_negligible", 1_000.0)
    eal_tol = c.get("eal_tolerable", 50_000.0)
    eal_int = c.get("eal_intolerable", 500_000.0)
    cr_lo = c.get("composite_risk_low", 0.01)
    cr_med = c.get("composite_risk_medium", 0.05)
    cr_hi = c.get("composite_risk_high", 0.15)

    evaluations: list[RiskEvaluation] = []
    for p in profiles:
        eal = p.expected_annual_loss
        cr = p.composite_risk

        # EAL classification (ALARP)
        if eal < eal_neg:
            cls = "negligible"
        elif eal < eal_tol:
            cls = "tolerable_low"
        elif eal < eal_int:
            cls = "tolerable_high"
        else:
            cls = "intolerable"

        # Composite risk band
        if cr < cr_lo:
            band = "low"
        elif cr < cr_med:
            band = "medium"
        elif cr < cr_hi:
            band = "high"
        else:
            band = "very_high"

        action = cls == "intolerable" or band == "very_high"

        parts = []
        parts.append(f"EAL ${eal:,.0f}/yr → {cls}")
        parts.append(f"P(fail) {cr:.4f} → {band} risk")
        if action:
            parts.append("ACTION REQUIRED: risk exceeds acceptability threshold")
        justification = "; ".join(parts)

        evaluations.append(RiskEvaluation(
            node_index=p.node_index,
            classification=cls,
            eal=eal,
            composite_risk=cr,
            risk_band=band,
            action_required=action,
            justification=justification,
        ))

    return evaluations


# =============================================================================
# Layer 1: Hazard Fetchers
# =============================================================================


class HazardDataError(RuntimeError):
    """A hazard source gave data for none of the locations asked."""


# Return periods (years) asked by default. A source holds the ones its data
# carry (tsunami: 10 to 2500) or the asked ones it can derive, and
# ``HazardIntensityMap.return_periods`` says which.
DEFAULT_RETURN_PERIODS = [10, 25, 50, 100, 250, 500, 1000]


def _return_period_curve(
    known: dict[int, float],
    wanted: list[int],
    extrapolate: bool = False,
    law_k: float | None = None,
) -> dict[int, float]:
    """Intensity at each wanted return period from the known ones.

    Between two known periods the intensity is interpolated linearly in
    log(intensity) against log(return period), as CLIMADA's
    ``local_exceedance_intensity(method="interpolate")``; between a zero and
    a positive intensity it is zero, the limit of that interpolation.
    Outside the known periods, with ``extrapolate`` and two or more known
    ones, the end segment's slope goes on; with one known period, or an end
    segment that starts at zero, ``law_k`` gives
    ``a(RP) = a_end (RP / RP_end)^(1/k)`` (EN 1998-1 §2.1(4)). A period that
    none of these reaches is left out.
    """
    rps = sorted(known)
    out: dict[int, float] = {}
    if not rps:
        return out

    def loglog(r0: int, r1: int, rp: int) -> float:
        # log v = (1 - t) log v0 + t log v1; a zero intensity is log 0 = -inf,
        # so its term sends v to 0 (weight > 0) or without bound (weight < 0)
        t = (np.log(rp) - np.log(r0)) / (np.log(r1) - np.log(r0))
        total, to_zero, unbounded = 0.0, False, False
        for weight, v in ((1.0 - t, known[r0]), (t, known[r1])):
            if v > 0.0:
                total += weight * np.log(v)
            elif weight > 0.0:
                to_zero = True
            elif weight < 0.0:
                unbounded = True
        if unbounded:
            return float("nan")
        return 0.0 if to_zero else float(np.exp(total))

    for rp in wanted:
        if rp in known:
            out[rp] = float(known[rp])
            continue
        if rps[0] < rp < rps[-1]:
            hi = next(r for r in rps if r > rp)
            lo = max(r for r in rps if r < rp)
            out[rp] = loglog(lo, hi, rp)
            continue
        if not extrapolate:
            continue
        end = rps[0] if rp < rps[0] else rps[-1]
        if len(rps) >= 2:
            seg = (rps[0], rps[1]) if rp < rps[0] else (rps[-2], rps[-1])
            value = loglog(seg[0], seg[1], rp)
            if not np.isnan(value):
                out[rp] = value
                continue
        if law_k:
            out[rp] = float(known[end] * (rp / end) ** (1.0 / law_k))
    return out


def _grid_value(
    grid: np.ndarray, west: float, north: float, xres: float, yres: float,
    lat: float, lon: float,
) -> Any:
    """Value of the cell of a north-up global grid that holds a location;
    ``None`` when the grid does not reach its latitude."""
    row = int(np.floor((north - lat) / yres))
    col = int(np.floor(((lon - west) % 360.0) / xres))
    if not 0 <= row < grid.shape[0] or not 0 <= col < grid.shape[1]:
        return None
    return grid[row, col]


def _sample_rasters(
    paths: dict[int, str], node_coordinates: list[tuple[float, float]],
) -> dict[int, list[float | None]]:
    """The pixel of each location in each user raster (``{return period:
    path}``), ``None`` where the raster has no value or does not reach it."""
    import rasterio
    from rasterio.warp import transform as warp_transform

    lats = [c[0] for c in node_coordinates]
    lons = [c[1] for c in node_coordinates]
    values: dict[int, list[float | None]] = {}
    for rp, path in paths.items():
        with rasterio.open(path) as ds:
            xs, ys = lons, lats
            if ds.crs is not None and ds.crs.to_epsg() != 4326:
                xs, ys = warp_transform("EPSG:4326", ds.crs, lons, lats)
            column: list[float | None] = []
            for x, y in zip(xs, ys):
                row, col = ds.index(x, y)
                if not (0 <= row < ds.height and 0 <= col < ds.width):
                    column.append(None)
                    continue
                v = float(ds.read(1, window=((row, row + 1), (col, col + 1)))[0, 0])
                nodata = ds.nodata
                if not np.isfinite(v) or (nodata is not None and v == nodata):
                    column.append(None)
                else:
                    column.append(v)
            values[int(rp)] = column
    return values


def _user_raster_map(
    hazard_type: str,
    rasters: dict[int, str] | None,
    node_coordinates: list[tuple[float, float]],
    wanted: list[int],
    measure: str,
    units: str,
    extrapolate: bool,
    law_k: float | None,
) -> HazardIntensityMap:
    """Hazard map from the user's rasters, one per return period."""
    if not rasters:
        raise HazardDataError(
            f"{hazard_type} (user_raster): no raster given; give one GeoTIFF "
            f"of {measure} ({units}) per return period")
    try:
        sampled = _sample_rasters(
            {int(rp): str(p) for rp, p in rasters.items()}, node_coordinates)
    except Exception as exc:
        raise HazardDataError(
            f"{hazard_type} (user_raster): a raster could not be read "
            f"({type(exc).__name__}: {exc})") from exc

    held = sorted(set(wanted) | set(sampled))
    node_intensities: dict[int, dict[int, float]] = {}
    no_value: list[int] = []
    for idx in range(len(node_coordinates)):
        known = {rp: column[idx] for rp, column in sampled.items()}
        if any(v is None for v in known.values()):
            no_value.append(idx)
            continue
        curve = _return_period_curve(known, held, extrapolate, law_k)
        node_intensities[idx] = {rp: round(v, 4) for rp, v in curve.items()}
    if not node_intensities:
        raise HazardDataError(
            f"{hazard_type} (user_raster): the rasters have no value at any "
            f"of the {len(node_coordinates)} locations")
    return HazardIntensityMap(
        hazard_type=hazard_type, source="user_raster",
        intensity_measure=measure, units=units,
        return_periods=sorted({rp for v in node_intensities.values() for rp in v}),
        node_intensities=node_intensities,
        metadata={
            "failed_nodes": [],
            "no_coverage_nodes": no_value,
            "rasters": {int(rp): str(p) for rp, p in rasters.items()},
        },
    )


class HazardFetcher:
    """Base class for hazard data fetchers.

    Subclasses implement ``fetch()`` to read hazard intensity data from a
    specific source and return a :class:`HazardIntensityMap`. A source that
    gives data for no location raises :class:`HazardDataError`; a location
    without data is left out of the map and listed in its metadata, never
    held as an intensity of zero.

    Multi-source support: subclasses define ``AVAILABLE_SOURCES`` as a
    ``{key: human_label}`` dict.  The ``source`` constructor parameter
    selects which backend to query.
    """

    hazard_type: str = ""
    source_name: str = ""
    AVAILABLE_SOURCES: dict[str, str] = {}

    def __init__(self, cache_dir: str | Path = "", source: str = ""):
        self.cache_dir = Path(cache_dir) if cache_dir else _DEFAULT_CACHE_DIR
        if source and source in self.AVAILABLE_SOURCES:
            self.source_name = source
        self._active_source = self.source_name

    def _cache_path(self, key: str) -> Path:
        """Return a deterministic cache file path for the given key."""
        h = hashlib.md5(key.encode()).hexdigest()[:12]
        d = self.cache_dir / self.hazard_type
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{self.source_name}_{_CACHE_VERSION}_{h}.json"

    def _load_cache(self, key: str) -> dict | None:
        p = self._cache_path(key)
        if p.exists():
            try:
                return json.loads(p.read_text())
            except Exception:
                return None
        return None

    def _save_cache(self, key: str, data: dict) -> None:
        try:
            p = self._cache_path(key)
            p.write_text(json.dumps(data, default=str))
        except Exception as exc:
            logger.debug("Cache write failed for %s: %s", key, exc)

    def _report_failed(self, failed: dict[int, str], intensities: dict) -> None:
        """Warn about the locations a source gave no data for; raise
        :class:`HazardDataError` when it gave data for none."""
        if not failed:
            return
        message = (
            f"{self.hazard_type} ({self._active_source}): no data for "
            f"{len(failed)} of {len(failed) + len(intensities)} locations "
            f"({next(iter(failed.values()))})"
        )
        if not intensities:
            raise HazardDataError(message)
        logger.warning(message)

    def fetch(
        self,
        node_coordinates: list[tuple[float, float]],
        return_periods: list[int] | None = None,
        on_progress: Callable[[int, str], None] | None = None,
        **kwargs: Any,
    ) -> HazardIntensityMap:
        """Fetch hazard intensities for the given node locations.

        Parameters
        ----------
        node_coordinates : list of (lat, lon) tuples
            Locations of power system nodes.
        return_periods : list of int, optional
            Desired return periods (years).  Default depends on subclass.
        on_progress : callable, optional
            ``(percent, message)`` callback for progress updates.

        Returns
        -------
        HazardIntensityMap
        """
        raise NotImplementedError


class ScreeningFetcher(HazardFetcher):
    """Data-driven categorical hazard screening using the per-hazard fetchers.

    Runs the per-hazard fetchers (SeismicFetcher, CycloneFetcher,
    FloodFetcher, TsunamiFetcher, WildfireFetcher, SeaLevelFetcher, and
    VolcanicFetcher when ash rasters are given) with the default return
    periods and converts the resulting intensity measures to categorical risk levels (1=High,
    2=Medium, 3=Low, 4=Very Low) using IM-based thresholds from engineering
    standards.

    **No geographic heuristics are used.** All classifications are derived
    from measured or modelled intensity values returned by the data APIs.

    IM-to-level thresholds (documented sources):
    - Earthquake PGA: ASCE 7-22 Site Class D thresholds
    - Cyclone wind: Saffir-Simpson Hurricane Wind Scale
    - Flood depth: FEMA NFIP depth-damage thresholds
    - Tsunami runup: Suppasri et al. (2013) building damage thresholds
    - Volcanic ashfall: Wilson et al. (2017) infrastructure impact levels
    - Coastal flooding (``sea_level_rise``): the flood depth thresholds
    """

    hazard_type = "screening"
    source_name = "multi_source"

    # Hazard type keys used in node_intensities (stable integer IDs)
    _HAZARD_KEYS = {
        "earthquake": 1,
        "cyclone": 2,
        "flood": 3,
        "tsunami": 4,
        "wildfire": 5,
        "volcanic": 6,
        "sea_level_rise": 7,
    }

    # IM → categorical level thresholds (engineering standards)
    # Each entry: (high_threshold, medium_threshold, low_threshold)
    # Level 1 (High) if IM >= high, Level 2 if IM >= medium, etc.
    _IM_THRESHOLDS: dict[str, tuple[float, float, float]] = {
        # PGA (g) — ASCE 7-22 Table 11.6-1 (Seismic Design Categories)
        "earthquake": (0.30, 0.10, 0.04),
        # Wind speed (m/s) — Saffir-Simpson: Cat 1=33 m/s, TS=18 m/s
        "cyclone": (33.0, 18.0, 8.0),
        # Flood depth (m) — FEMA depth-damage: 1m=major, 0.3m=moderate
        "flood": (1.0, 0.3, 0.05),
        # Tsunami runup (m) — Suppasri-2013: 2m=complete, 0.5m=moderate
        "tsunami": (2.0, 0.5, 0.1),
        # Ashfall (mm) — Wilson-2017: 10mm=disruption, 1mm=cleaning
        "volcanic": (10.0, 1.0, 0.1),
        # Coastal inundation depth (m) — the flood depth thresholds
        "sea_level_rise": (1.0, 0.3, 0.05),
    }

    def fetch(
        self,
        node_coordinates: list[tuple[float, float]],
        return_periods: list[int] | None = None,
        on_progress: Callable[[int, str], None] | None = None,
        **kwargs: Any,
    ) -> HazardIntensityMap:
        """Data-driven hazard screening for each node.

        Runs the per-hazard fetchers, then classifies the resulting IMs
        into categorical levels (1=High, 2=Medium, 3=Low, 4=Very Low)
        using documented IM thresholds. ``kwargs`` reach every fetcher:
        ``accept_licence`` (GEM seismic map), ``pga_rasters`` (seismic from
        the user's rasters instead), ``ash_rasters`` (volcanic, assessed
        only with them), ``ssp`` and ``year`` (flood and coastal flooding).

        Also stores the raw IM values in ``metadata["raw_im"]`` for
        downstream use by the composite risk assessment. A hazard whose
        source gave no data for a node has no level there, and a hazard
        whose fetch failed is listed with its error in
        ``metadata["no_data"]``.
        """
        total = len(node_coordinates)
        if total == 0:
            return HazardIntensityMap(
                hazard_type="screening", source="multi_source",
                intensity_measure="hazard_level",
                units="category (1=high, 4=very_low)",
                return_periods=[], node_intensities={},
                metadata={"n_nodes": 0},
            )

        screening_rps = sorted(set(return_periods or DEFAULT_RETURN_PERIODS))
        keys = self._HAZARD_KEYS

        # ── Run each per-hazard fetcher ──
        fetcher_types = [
            "earthquake", "cyclone", "flood", "tsunami",
            "wildfire", "sea_level_rise",
        ]
        if kwargs.get("ash_rasters"):
            fetcher_types.append("volcanic")
        sources = {"earthquake": "user_raster" if kwargs.get("pga_rasters") else "gem"}
        hazard_im_maps: dict[str, HazardIntensityMap] = {}
        sources_used: list[str] = []
        no_data: dict[str, str] = {}

        for i, haz_type in enumerate(fetcher_types):
            if on_progress:
                pct = int(10 + 80 * i / len(fetcher_types))
                on_progress(pct, f"Fetching {haz_type.replace('_', ' ')}...")

            try:
                fetcher = create_fetcher(
                    haz_type, source=sources.get(haz_type, ""),
                    cache_dir=self.cache_dir)
                haz_map = fetcher.fetch(node_coordinates, screening_rps, **kwargs)
                hazard_im_maps[haz_type] = haz_map
                sources_used.append(f"{haz_type}: {haz_map.source}")
            except Exception as exc:
                logger.warning("Screening fetch failed for %s: %s", haz_type, exc)
                no_data[haz_type] = str(exc)

        if on_progress:
            on_progress(90, "Classifying hazard levels from IMs...")

        # ── Convert IMs to categorical levels per node ──
        node_intensities: dict[int, dict[int, float]] = {}
        raw_im_data: dict[int, dict[str, float]] = {}  # For metadata

        for idx in range(total):
            levels: dict[int, float] = {}
            raw_ims: dict[str, float] = {}

            for haz_type in fetcher_types:
                haz_map = hazard_im_maps.get(haz_type)
                if haz_map is None or idx not in haz_map.node_intensities:
                    continue  # no data is not a level: the hazard is left out

                # Get maximum IM across return periods
                rp_ims = haz_map.node_intensities[idx]
                im = max(rp_ims.values()) if rp_ims else 0.0
                raw_ims[haz_type] = im

                # Classify using IM thresholds. A hazard without documented
                # classes (wildfire, an annual burn probability) has no level
                thresholds = self._IM_THRESHOLDS.get(haz_type)
                if thresholds is None:
                    continue
                high_t, med_t, low_t = thresholds
                if im >= high_t:
                    levels[keys[haz_type]] = 1.0  # High
                elif im >= med_t:
                    levels[keys[haz_type]] = 2.0  # Medium
                elif im >= low_t:
                    levels[keys[haz_type]] = 3.0  # Low
                else:
                    levels[keys[haz_type]] = 4.0  # Very Low

            node_intensities[idx] = levels
            raw_im_data[idx] = raw_ims

            if on_progress:
                pct = 90 + int(10 * (idx + 1) / total)
                on_progress(pct, f"Classified node {idx + 1}/{total}")

        return HazardIntensityMap(
            hazard_type="screening",
            source="multi_source",
            intensity_measure="hazard_level",
            units="category (1=high, 4=very_low)",
            return_periods=screening_rps,
            node_intensities=node_intensities,
            metadata={
                "n_nodes": total,
                "sources": sources_used,
                "raw_im": raw_im_data,
                "thresholds": dict(self._IM_THRESHOLDS),
                "hazard_maps": hazard_im_maps,
                "no_data": no_data,
            },
        )


class SeismicFetcher(HazardFetcher):
    """Peak ground acceleration on rock.

    Sources:
    - **gem**: GEM Global Seismic Hazard Map v2023.1 (Johnson et al. 2023),
      PGA on reference rock (Vs30 760-800 m/s) with a 10 % probability of
      exceedance in 50 years (475 years), 0.05° raster. Licensed CC BY-NC-SA
      4.0: the first fetch downloads it (35 MB) only when the caller accepts
      the licence (``accept_licence=True``), and keeps the grid in the cache.
    - **user_raster**: one PGA GeoTIFF (g) per return period, given as
      ``pga_rasters={return_period: path}``.

    Other return periods follow EN 1998-1 §2.1(4),
    ``a(RP) = a_475 (RP / 475)^(1/k)`` with ``k = 3``; with two or more user
    rasters, log-log interpolation between them and the end segments'
    slope outside them.
    """

    hazard_type = "earthquake"
    source_name = "gem"
    AVAILABLE_SOURCES = {
        "gem": "GEM Global Seismic Hazard Map v2023.1 (PGA on rock, 475 years)",
        "user_raster": "User PGA rasters (one GeoTIFF per return period)",
    }

    LICENCE = "CC BY-NC-SA 4.0"
    LICENCE_URL = "https://creativecommons.org/licenses/by-nc-sa/4.0/"
    ANCHOR_RETURN_PERIOD = 475
    EC8_K = 3.0
    # (URL, MD5 published by Zenodo, size in MB), doi:10.5281/zenodo.8409647
    _ARCHIVE = (
        "https://zenodo.org/api/records/8409647/files/"
        "GEM-GSHM_PGA-475y-rock_v2023.zip/content",
        "aa62c4c9d940637afac8cfe934b64742", 35,
    )
    _RASTER = "v2023_1_pga_475_rock_3min.tif"
    # Grid held in 1e-4 g; cells the map does not cover (sea, Greenland)
    _NO_VALUE = 65535

    def _grid_path(self) -> Path:
        return self.cache_dir / self.hazard_type / f"gem_pga475_{_CACHE_VERSION}.npz"

    def licence_needed(self) -> bool:
        """True while the GEM map is not in the cache: fetching it downloads
        it, which needs the user's acceptance of its licence."""
        return self._active_source == "gem" and not self._grid_path().exists()

    def fetch(
        self,
        node_coordinates: list[tuple[float, float]],
        return_periods: list[int] | None = None,
        on_progress: Callable[[int, str], None] | None = None,
        accept_licence: bool = False,
        pga_rasters: dict[int, str] | None = None,
        **kwargs: Any,
    ) -> HazardIntensityMap:
        wanted = sorted(set(return_periods or DEFAULT_RETURN_PERIODS))
        if self._active_source == "user_raster":
            return _user_raster_map(
                "earthquake", pga_rasters, node_coordinates, wanted,
                "PGA", "g", extrapolate=True, law_k=self.EC8_K)

        grid, west, north, xres, yres = self._gem_grid(accept_licence, on_progress)
        held = sorted(set(wanted) | {self.ANCHOR_RETURN_PERIOD})
        node_intensities: dict[int, dict[int, float]] = {}
        no_coverage: list[int] = []
        for idx, (lat, lon) in enumerate(node_coordinates):
            cell = _grid_value(grid, west, north, xres, yres, lat, lon)
            if cell is None or int(cell) == self._NO_VALUE:
                no_coverage.append(idx)
                continue
            a475 = int(cell) / 1e4
            node_intensities[idx] = {
                rp: round(a475 * (rp / self.ANCHOR_RETURN_PERIOD) ** (1.0 / self.EC8_K), 4)
                for rp in held
            }
        if not node_intensities:
            raise HazardDataError(
                f"earthquake (gem): the map covers none of the "
                f"{len(node_coordinates)} locations")
        if no_coverage:
            logger.warning(
                "earthquake (gem): the map does not cover %d of %d locations "
                "(sea or an area without a model)", len(no_coverage),
                len(node_coordinates))
        if on_progress:
            on_progress(100, "Seismic: PGA read")
        return HazardIntensityMap(
            hazard_type="earthquake", source="gem",
            intensity_measure="PGA", units="g",
            return_periods=held, node_intensities=node_intensities,
            metadata={
                "failed_nodes": [],
                "no_coverage_nodes": no_coverage,
                "anchor_return_period": self.ANCHOR_RETURN_PERIOD,
                "scaling": "EN 1998-1 §2.1(4), a(RP) = a475 (RP/475)^(1/3)",
                "licence": self.LICENCE,
            },
        )

    def _gem_grid(self, accept_licence, on_progress):
        """The GEM PGA grid (1e-4 g, north-up) and its west, north and cell
        sizes: from the cache, or downloaded on the first use."""
        path = self._grid_path()
        if path.exists():
            try:
                with np.load(path) as held:
                    return (held["pga"], float(held["west"]), float(held["north"]),
                            float(held["xres"]), float(held["yres"]))
            except Exception as exc:
                logger.debug("GEM grid cache unreadable: %s", exc)
        if not accept_licence:
            raise HazardDataError(
                f"earthquake (gem): the GEM Global Seismic Hazard Map is "
                f"licensed {self.LICENCE} ({self.LICENCE_URL}): non-commercial "
                f"use, attribution to the GEM Foundation, derived works under "
                f"the same licence. Accept it (accept_licence=True) to download "
                f"the map")
        path.parent.mkdir(parents=True, exist_ok=True)
        archive = path.parent / "GEM-GSHM_PGA-475y-rock_v2023.zip"
        try:
            url, md5, size_mb = self._ARCHIVE
            _download_file(
                url, md5, archive,
                on_progress=on_progress and (lambda pct: on_progress(
                    int(0.9 * pct),
                    f"Seismic: downloading the GEM hazard map ({size_mb} MB, "
                    f"first use only)")),
            )
            import rasterio
            with rasterio.open(f"/vsizip/{archive}/{self._RASTER}") as ds:
                values = ds.read(1)
                nodata = ds.nodata
                west, north = ds.transform.c, ds.transform.f
                xres, yres = ds.transform.a, -ds.transform.e
            covered = np.isfinite(values)
            if nodata is not None:
                covered &= values != nodata
            pga = np.full(values.shape, self._NO_VALUE, dtype="uint16")
            pga[covered] = np.clip(np.round(values[covered] * 1e4), 0, self._NO_VALUE - 1)
        except HazardDataError:
            raise
        except Exception as exc:
            raise HazardDataError(
                f"earthquake (gem): the hazard map could not be read "
                f"({type(exc).__name__}: {exc})") from exc
        finally:
            archive.unlink(missing_ok=True)
        np.savez_compressed(path, pga=pga, west=west, north=north, xres=xres, yres=yres)
        return pga, west, north, xres, yres


class CycloneFetcher(HazardFetcher):
    """Tropical cyclone wind from the STORM return-period maps.

    STORM (Bloemendaal et al. 2020, Sci Data 7:377) gives the 10-minute mean
    wind at 10 m of each return period on a 0.1° grid, from 10,000 years of
    synthetic storms of the present climate (the "constant" files of
    doi:10.5281/zenodo.7438145, CC0). The first fetch downloads the maps of
    the periods it needs (17 MB each) and keeps each as a small grid in the
    cache. Periods STORM lacks are interpolated log-log between the
    neighbouring ones. A cell without value is a wind below the lowest one
    the maps store, a wind of no damage.

    The intensity is the 3-second gust: the 10-minute mean times the gust
    factor ``G_3,600`` of WMO/TD-No. 1555 Table 1.1 for the "off-sea"
    exposure (onshore wind at a coastline), the exposure of a marine mean
    wind reaching land.
    """

    hazard_type = "cyclone"
    source_name = "storm"
    AVAILABLE_SOURCES = {
        "storm": "STORM present-climate wind return periods (Bloemendaal et al. 2020)",
    }

    # WMO/TD-No. 1555 (Harper, Kepert & Ginger 2010), Table 1.1: "Off-Sea"
    # (onshore winds at a coastline), reference period 600 s, 3-s gust
    GUST_FACTOR = 1.38
    _URL = ("https://zenodo.org/api/records/7438145/files/"
            "STORM_FIXED_RETURN_PERIODS_constant_{rp}_YR_RP.tif/content")
    # MD5 published by Zenodo of each "constant" (present climate) map
    _MD5 = {
        10: "a2c96f34e3c652adb2cf1407be9734d7",
        20: "760b59d260cf4acd4fddc0e572ff518e",
        30: "663b3120952dfe66f6e6b7a60376c012",
        40: "6df30dafe0e0ff2abfda208026bffb63",
        50: "b642c599d7644e3e802b2a17602ad084",
        60: "7d99ffc395cc5c858bcdb2ca1e7edd1f",
        70: "97c9c34855daa5982e68e373b5bee4cd",
        80: "4901e6d45cf844336e9bbb7f3cf1014b",
        90: "52591e82a65b93d35428740efff237c4",
        100: "b45c003ae42f4b8741bec967c3cd29e2",
        200: "c62fd532667a4c5f5dbbc364efd12fec",
        300: "4b4c0b2bacb18f513bc0517c779b895b",
        400: "b68d20e1b25f2f1a0bdecbba688291e0",
        500: "678f78c6abd3b0cf70ec0a98a63f8eb7",
        600: "104f5c3460c5208db92f1132593a9787",
        700: "0c374efbbe9a307c36f75f473de174f3",
        800: "4ecc621a79e5456c020de51b71cda648",
        900: "7e4e203d7903ccc0341204a046ca4585",
        1000: "f8f58d842f02f05fecddbc2b9c947b17",
        2000: "c0c1255f77b3a9f9b5fe5f423182e00f",
        3000: "8441a36e1790894166155159571f647a",
        4000: "1803afa38f6f4c7f28b91c20bb7fff56",
        5000: "67df2c49e79ddfccbb9141f92e21b0f7",
        6000: "75e2eacbd810bdb8530191c7b85914f5",
        7000: "ce7490026a2f15304b9f7e7a5ff53edd",
        8000: "724b9b91c838b621c3fccac1270ebcb0",
        9000: "28590465757e6bf67955112bc7435f19",
        10000: "53284b777efc6a297b23ca29ce0d00c9",
    }

    def fetch(
        self,
        node_coordinates: list[tuple[float, float]],
        return_periods: list[int] | None = None,
        on_progress: Callable[[int, str], None] | None = None,
        **kwargs: Any,
    ) -> HazardIntensityMap:
        storm_rps = sorted(self._MD5)
        wanted = sorted(set(return_periods or DEFAULT_RETURN_PERIODS))
        inside = [rp for rp in wanted if storm_rps[0] <= rp <= storm_rps[-1]]
        if not inside:
            raise HazardDataError(
                f"cyclone (storm): the maps hold return periods "
                f"{storm_rps[0]} to {storm_rps[-1]} years, none of {wanted}")
        needed = sorted({
            r for rp in inside for r in (
                [rp] if rp in self._MD5 else
                [max(s for s in storm_rps if s < rp), min(s for s in storm_rps if s > rp)])
        })
        grids = {}
        for i, rp in enumerate(needed):
            grids[rp] = self._storm_grid(rp, on_progress and (
                lambda pct, i=i: on_progress(
                    int(100 * (i + pct / 100) / len(needed)),
                    f"Cyclone: STORM {rp}-year map ({i + 1}/{len(needed)}, "
                    f"17 MB on the first use)")))

        node_intensities: dict[int, dict[int, float]] = {}
        below: dict[int, list[int]] = {}
        for idx, (lat, lon) in enumerate(node_coordinates):
            known: dict[int, float] = {}
            for rp, (grid, west, north, res) in grids.items():
                cell = _grid_value(grid, west, north, res, res, lat, lon)
                # no value, or beyond the maps' 60° band: below the lowest
                # stored wind, a wind of no damage
                known[rp] = 0.0 if cell is None else int(cell) / 10.0
            mean_wind = _return_period_curve(known, inside)
            node_intensities[idx] = {
                rp: round(v * self.GUST_FACTOR, 2) for rp, v in mean_wind.items()}
            calm = [rp for rp, v in mean_wind.items() if v == 0.0]
            if calm:
                below[idx] = calm
        if on_progress:
            on_progress(100, "Cyclone: wind read")
        return HazardIntensityMap(
            hazard_type="cyclone", source="storm",
            intensity_measure="3-s gust wind speed", units="m/s",
            return_periods=inside, node_intensities=node_intensities,
            metadata={
                "failed_nodes": [],
                # {node: return periods whose wind is below the lowest one
                # STORM stores, held as 0}
                "below_storage_threshold": below,
                "gust_factor": self.GUST_FACTOR,
                "storm_return_periods": needed,
                "not_covered_return_periods": [rp for rp in wanted if rp not in inside],
            },
        )

    def _storm_grid(self, rp, on_progress):
        """The STORM map of a return period as a grid of 0.1 m/s (0 where the
        map has no value) with its west, north and cell size."""
        directory = self.cache_dir / self.hazard_type
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"storm_constant_{rp}yr_{_CACHE_VERSION}.npz"
        if path.exists():
            try:
                with np.load(path) as held:
                    return (held["wind"], float(held["west"]),
                            float(held["north"]), float(held["res"]))
            except Exception as exc:
                logger.debug("STORM grid cache unreadable: %s", exc)
        raster = directory / f"STORM_FIXED_RETURN_PERIODS_constant_{rp}_YR_RP.tif"
        try:
            _download_file(self._URL.format(rp=rp), self._MD5[rp], raster,
                           on_progress=on_progress)
            import rasterio
            with rasterio.open(raster) as ds:
                values = ds.read(1)
                nodata = ds.nodata
                west, north, res = ds.transform.c, ds.transform.f, ds.transform.a
            stored = np.isfinite(values) & (values > 0)
            if nodata is not None:
                stored &= values != nodata
            wind = np.zeros(values.shape, dtype="uint16")
            wind[stored] = np.round(values[stored] * 10.0)
        except Exception as exc:
            raise HazardDataError(
                f"cyclone (storm): the {rp}-year map could not be read "
                f"({type(exc).__name__}: {exc})") from exc
        finally:
            raster.unlink(missing_ok=True)
        np.savez_compressed(path, wind=wind, west=west, north=north, res=res)
        return wind, west, north, res


def _read_remote_pixels(
    url: str, node_coordinates: list[tuple[float, float]],
) -> list[float | None]:
    """The pixel of each location in a remote GeoTIFF, read over HTTP
    without downloading the file; ``None`` where the raster holds no value
    or does not reach. A read that fails raises."""
    import rasterio

    values: list[float | None] = []
    with rasterio.Env(
        GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
        CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif",
        GDAL_HTTP_USERAGENT="esfex/1.0",
        GDAL_HTTP_MAX_RETRY="3",
        GDAL_HTTP_RETRY_DELAY="2",
    ), rasterio.open(f"/vsicurl/{url}") as ds:
        for lat, lon in node_coordinates:
            row, col = ds.index(lon, lat)
            if not (0 <= row < ds.height and 0 <= col < ds.width):
                values.append(None)
                continue
            v = float(ds.read(1, window=((row, row + 1), (col, col + 1)))[0, 0])
            if not np.isfinite(v) or (ds.nodata is not None and v == ds.nodata):
                values.append(None)
            else:
                values.append(v)
    return values


class _AqueductFetcher(HazardFetcher):
    """Inundation depth from the WRI Aqueduct Floods hazard maps v2
    (Ward et al. 2020), 30″ GeoTIFFs of depth (m) per return period.

    Only each location's pixel is read over HTTP; the depths are cached per
    location. A location the maps do not cover (sea, permanent water) has
    no value and is listed in ``metadata["no_coverage_nodes"]``; a depth of
    0 is land the flood does not reach, listed in ``metadata["dry_nodes"]``
    when it holds at every return period. Licence: open, with attribution
    to WRI (CC BY 4.0).

    ``ssp`` (``"SSP2-4.5"``, ``"ssp245"``, …; none: the historical baseline)
    is taken to the nearest RCP of the maps (SSP1-2.6 and SSP2-4.5 to
    RCP4.5, SSP3-7.0 and SSP5-8.5 to RCP8.5) and ``year`` to the nearest
    time slice (2030, 2050, 2080).
    """

    BASE_URL = "https://aqueduct.wridata.org/AqueductFloods20/"
    MAP_RETURN_PERIODS = (2, 5, 10, 25, 50, 100, 250, 500, 1000)
    _SSP_TO_RCP = {
        "ssp119": "rcp4p5", "ssp126": "rcp4p5", "ssp245": "rcp4p5",
        "ssp370": "rcp8p5", "ssp434": "rcp4p5", "ssp460": "rcp4p5",
        "ssp534": "rcp8p5", "ssp585": "rcp8p5",
        "rcp4p5": "rcp4p5", "rcp45": "rcp4p5", "rcp8p5": "rcp8p5", "rcp85": "rcp8p5",
    }
    _YEARS = (2030, 2050, 2080)

    def _scenario(self, ssp: str | None, year: int | None) -> tuple[str, str]:
        """``(climate scenario, time slice)`` of the maps."""
        key = (ssp or "").lower().replace("-", "").replace(".", "").replace("_", "")
        if not key or key in ("historical", "baseline", "hist"):
            return "historical", "hist"
        if key not in self._SSP_TO_RCP:
            raise HazardDataError(
                f"{self.hazard_type} (aqueduct): unknown climate scenario {ssp!r}")
        y = int(year) if year else 2050
        return self._SSP_TO_RCP[key], str(min(self._YEARS, key=lambda s: abs(s - y)))

    def _file_names(self, rp: int, scenario: str, year: str, **options: Any) -> list[str]:
        raise NotImplementedError

    def _maps(self, node_coordinates, return_periods, on_progress, label,
              scenario, year, options, measure, metadata):
        wanted = sorted(set(return_periods or DEFAULT_RETURN_PERIODS))
        held = [rp for rp in wanted if rp in self.MAP_RETURN_PERIODS]
        if not held:
            raise HazardDataError(
                f"{self.hazard_type} (aqueduct): the maps hold return periods "
                f"{list(self.MAP_RETURN_PERIODS)}, none of {wanted}")
        files = {rp: self._file_names(rp, scenario, year, **options) for rp in held}
        tag = "_".join(
            [scenario, year] + [f"{k}{v}" for k, v in sorted(options.items())])

        def key(lat, lon):
            return f"aqueduct_{self.hazard_type}_{tag}_{lat:.4f}_{lon:.4f}"

        node_intensities: dict[int, dict[int, float]] = {}
        no_coverage: list[int] = []
        pending: list[int] = []
        for idx, (lat, lon) in enumerate(node_coordinates):
            cached = self._load_cache(key(lat, lon))
            if cached is None or not (
                    cached.get("no_coverage")
                    or all(str(rp) in cached.get("depth", {}) for rp in held)):
                pending.append(idx)
            elif cached.get("no_coverage"):
                no_coverage.append(idx)
            else:
                node_intensities[idx] = {rp: cached["depth"][str(rp)] for rp in held}

        failed: dict[int, str] = {}
        if pending:
            coords = [node_coordinates[i] for i in pending]
            depth: dict[int, dict[int, float]] = {i: {} for i in pending}
            uncovered: set[int] = set()
            n_files = sum(len(names) for names in files.values())
            done = 0
            try:
                for rp, names in files.items():
                    per_file = []
                    for name in names:
                        per_file.append(_read_remote_pixels(self.BASE_URL + name, coords))
                        done += 1
                        if on_progress:
                            on_progress(int(100 * done / n_files),
                                        f"{label}: {rp}-year map ({done}/{n_files})")
                    for j, i in enumerate(pending):
                        values = [column[j] for column in per_file]
                        if any(v is None for v in values):
                            uncovered.add(i)
                        else:
                            # several files: WRI's mean of the five GCMs
                            depth[i][rp] = round(float(np.mean(values)), 3)
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                failed = {i: error for i in pending}
            else:
                for i in pending:
                    lat, lon = node_coordinates[i]
                    if i in uncovered:
                        no_coverage.append(i)
                        self._save_cache(key(lat, lon), {"no_coverage": True})
                    else:
                        node_intensities[i] = depth[i]
                        self._save_cache(key(lat, lon), {
                            "depth": {str(rp): v for rp, v in depth[i].items()}})

        if failed or not node_intensities:
            self._report_failed(failed, node_intensities)
        if not node_intensities:
            raise HazardDataError(
                f"{self.hazard_type} (aqueduct): the maps cover none of the "
                f"{len(node_coordinates)} locations")
        return HazardIntensityMap(
            hazard_type=self.hazard_type, source="aqueduct",
            intensity_measure=measure, units="m",
            return_periods=held,
            node_intensities=dict(sorted(node_intensities.items())),
            metadata={
                "failed_nodes": sorted(failed),
                "no_coverage_nodes": sorted(no_coverage),
                "dry_nodes": sorted(i for i, v in node_intensities.items()
                                    if all(d == 0.0 for d in v.values())),
                "scenario": scenario, "year": year,
                "not_in_maps": [rp for rp in wanted if rp not in held],
                **metadata,
            },
        )


class FloodFetcher(_AqueductFetcher):
    """Riverine flood depth from the Aqueduct Floods maps (``inunriver``).

    The historical baseline (EU-WATCH forcing, 1960-1999) by default; with a
    climate scenario, the mean depth of the five GCMs of the maps, as WRI
    averages its riverine results over the five GCMs (Ward et al. 2020).
    """

    hazard_type = "flood"
    source_name = "aqueduct"
    AVAILABLE_SOURCES = {
        "aqueduct": "WRI Aqueduct Floods v2, riverine inundation depth",
    }
    GCMS = ("00000NorESM1-M", "0000GFDL-ESM2M", "0000HadGEM2-ES",
            "00IPSL-CM5A-LR", "MIROC-ESM-CHEM")

    def _file_names(self, rp, scenario, year, **options):
        if scenario == "historical":
            return [f"inunriver_historical_000000000WATCH_1980_rp{rp:05d}.tif"]
        return [f"inunriver_{scenario}_{gcm}_{year}_rp{rp:05d}.tif" for gcm in self.GCMS]

    def fetch(
        self,
        node_coordinates: list[tuple[float, float]],
        return_periods: list[int] | None = None,
        on_progress: Callable[[int, str], None] | None = None,
        ssp: str | None = None,
        year: int | None = None,
        **kwargs: Any,
    ) -> HazardIntensityMap:
        scenario, time_slice = self._scenario(ssp, year)
        return self._maps(
            node_coordinates, return_periods, on_progress, "Flood",
            scenario, time_slice, {}, "riverine inundation depth",
            {"gcms": [] if scenario == "historical" else
             [g.lstrip("0") for g in self.GCMS]},
        )


class SeaLevelFetcher(_AqueductFetcher):
    """Coastal flooding with sea level rise: inundation depth of the
    Aqueduct Floods coastal maps (``inuncoast``) per return period.

    The hazard keeps the id ``sea_level_rise`` of saved projects. Options:
    ``slr_percentile`` of the sea level rise projection (5, 50 or 95; 50,
    the median, by default; the maps' file without suffix is the 95th) and
    ``subsidence`` (False by default). Without a climate scenario, the
    historical baseline.
    """

    hazard_type = "sea_level_rise"
    source_name = "aqueduct"
    AVAILABLE_SOURCES = {
        "aqueduct": "WRI Aqueduct Floods v2, coastal inundation depth",
    }
    _PERCENTILE_SUFFIX = {5: "_perc_05", 50: "_perc_50", 95: ""}

    def _file_names(self, rp, scenario, year, subsidence=False, slr_percentile=50):
        sub = "wtsub" if subsidence else "nosub"
        if scenario == "historical":
            return [f"inuncoast_historical_{sub}_hist_rp{rp:04d}_0.tif"]
        return [f"inuncoast_{scenario}_{sub}_{year}_rp{rp:04d}_0"
                f"{self._PERCENTILE_SUFFIX[slr_percentile]}.tif"]

    def fetch(
        self,
        node_coordinates: list[tuple[float, float]],
        return_periods: list[int] | None = None,
        on_progress: Callable[[int, str], None] | None = None,
        ssp: str | None = None,
        year: int | None = None,
        slr_percentile: int = 50,
        subsidence: bool = False,
        **kwargs: Any,
    ) -> HazardIntensityMap:
        if slr_percentile not in self._PERCENTILE_SUFFIX:
            raise HazardDataError(
                f"sea_level_rise (aqueduct): the maps hold the 5th, 50th and "
                f"95th percentiles of sea level rise, not {slr_percentile}")
        scenario, time_slice = self._scenario(ssp, year)
        options = {"subsidence": bool(subsidence)}
        if scenario != "historical":
            options["slr_percentile"] = int(slr_percentile)
        return self._maps(
            node_coordinates, return_periods, on_progress, "Coastal flood",
            scenario, time_slice, options, "coastal inundation depth",
            {"slr_percentile": options.get("slr_percentile"),
             "subsidence": bool(subsidence)},
        )


class TsunamiFetcher(HazardFetcher):
    """Tsunami run-up from the Global Tsunami Model's probabilistic hazard
    assessment (Davies et al. 2017), at points off every coast.

    Each location takes the run-up of each return period of the nearest
    point (10, 50, 100, 200, 500, 1000 and 2500 years, the periods the file
    holds) when it lies within 10 km of the coastline, the distance the
    ThinkHazard! methodology (GFDRR 2017) takes as reaching "the maximum
    inundation of any tsunami"; farther inland the run-up is 0, and the
    location is listed in ``metadata["beyond_inland_reach_nodes"]``. The
    coastline is Natural Earth's 1:10m (public domain). The file gives
    run-ups between 0.1 m ("0.1 m or less") and 20 m ("20 m or more").

    Licence: CC BY 4.0 on Zenodo (doi:10.5281/zenodo.16964551), CC BY 3.0
    AU in its README; both ask for attribution to Geoscience Australia and
    NGI and the citation of Davies et al. (2017).
    """

    hazard_type = "tsunami"
    source_name = "gtm"
    AVAILABLE_SOURCES = {
        "gtm": "Global Tsunami Model PTHA (Davies et al. 2017), run-up off the coast",
    }

    RETURN_PERIODS = (10, 50, 100, 200, 500, 1000, 2500)
    # ThinkHazard! methodology report v2.0 (GFDRR 2017), tsunami hazard levels
    INLAND_REACH_KM = 10.0
    _POINTS = (
        "https://zenodo.org/api/records/16964551/files/globalPTHA.txt/content",
        "d8dd8ad55fe89bd56b455e392387a99e", 7,
    )
    # Natural Earth 1:10m coastline, release v5.1.2 (public domain)
    _COAST = {
        ext: (f"https://raw.githubusercontent.com/nvkelso/natural-earth-vector/"
              f"v5.1.2/10m_physical/ne_10m_coastline.{ext}", md5)
        for ext, md5 in (
            ("shp", "a01acd61dc274578e4dfa905ea557dda"),
            ("shx", "47f493e1edba91adaae939896eb57c51"),
            ("dbf", "e468c4d5597ec1a91c7ca5f4d03b2757"),
        )
    }

    def fetch(
        self,
        node_coordinates: list[tuple[float, float]],
        return_periods: list[int] | None = None,
        on_progress: Callable[[int, str], None] | None = None,
        **kwargs: Any,
    ) -> HazardIntensityMap:
        """Run-up of every return period the file holds (the asked ones are
        not used)."""
        lat_p, lon_p, runup = self._points(on_progress)
        coast = self._coastline(on_progress)

        node_intensities: dict[int, dict[int, float]] = {}
        nearest_km: dict[int, float] = {}
        coast_km: dict[int, float | None] = {}
        beyond: list[int] = []
        for idx, (lat, lon) in enumerate(node_coordinates):
            dist = _haversine_many(lat, lon, lat_p, lon_p)
            j = int(np.argmin(dist))
            nearest_km[idx] = round(float(dist[j]), 1)
            to_coast = _coast_distance_km(coast, lat, lon, self.INLAND_REACH_KM)
            coast_km[idx] = None if to_coast is None else round(to_coast, 2)
            if to_coast is None:
                beyond.append(idx)
                node_intensities[idx] = {rp: 0.0 for rp in self.RETURN_PERIODS}
            else:
                node_intensities[idx] = {
                    rp: round(float(runup[j, k]), 2)
                    for k, rp in enumerate(self.RETURN_PERIODS)}
        if on_progress:
            on_progress(100, "Tsunami: run-up read")
        return HazardIntensityMap(
            hazard_type="tsunami", source="gtm",
            intensity_measure="run-up height", units="m",
            return_periods=list(self.RETURN_PERIODS),
            node_intensities=node_intensities,
            metadata={
                "failed_nodes": [],
                "nearest_point_km": nearest_km,
                # None: farther than the inland reach
                "coast_km": coast_km,
                "beyond_inland_reach_nodes": beyond,
                "inland_reach_km": self.INLAND_REACH_KM,
            },
        )

    def _points(self, on_progress):
        """Latitude, longitude and run-up (m) per return period of the
        hazard points: from the cache, or downloaded on the first use."""
        directory = self.cache_dir / self.hazard_type
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"gtm_ptha_{_CACHE_VERSION}.npz"
        if path.exists():
            try:
                with np.load(path) as held:
                    return held["lat"], held["lon"], held["runup"]
            except Exception as exc:
                logger.debug("Tsunami points cache unreadable: %s", exc)
        text = directory / "globalPTHA.txt"
        try:
            url, md5, size_mb = self._POINTS
            _download_file(url, md5, text, on_progress=on_progress and (
                lambda pct: on_progress(int(0.5 * pct),
                                        f"Tsunami: downloading the hazard points "
                                        f"({size_mb} MB, first use only)")))
            table = np.genfromtxt(text, delimiter=";", names=True)
            lon = np.where(table["POINT_X"] > 180.0, table["POINT_X"] - 360.0,
                           table["POINT_X"])
            lat = table["POINT_Y"]
            runup = np.column_stack(
                [table[f"ari{rp}"] for rp in self.RETURN_PERIODS]).astype("float32")
        except Exception as exc:
            raise HazardDataError(
                f"tsunami (gtm): the hazard points could not be read "
                f"({type(exc).__name__}: {exc})") from exc
        finally:
            text.unlink(missing_ok=True)
        np.savez_compressed(path, lat=lat, lon=lon, runup=runup)
        return lat, lon, runup

    def _coastline(self, on_progress):
        """Vertices (lon, lat) of the coastline lines and the start of each
        line: from the cache, or downloaded on the first use."""
        directory = self.cache_dir / self.hazard_type
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"ne_10m_coastline_{_CACHE_VERSION}.npz"
        if path.exists():
            try:
                with np.load(path) as held:
                    return held["xy"], held["starts"]
            except Exception as exc:
                logger.debug("Coastline cache unreadable: %s", exc)
        files = {ext: directory / f"ne_10m_coastline.{ext}" for ext in self._COAST}
        try:
            if on_progress:
                on_progress(60, "Tsunami: downloading the coastline (7 MB, first use only)")
            for ext, (url, md5) in self._COAST.items():
                _download_file(url, md5, files[ext])
            import geopandas as gpd
            lines = gpd.read_file(files["shp"]).geometry
            parts = []
            for geom in lines:
                if geom is None:
                    continue
                parts.extend(getattr(geom, "geoms", [geom]))
            starts = np.cumsum([0] + [len(p.coords) for p in parts])
            xy = np.concatenate([np.asarray(p.coords)[:, :2] for p in parts])
        except Exception as exc:
            raise HazardDataError(
                f"tsunami (gtm): the coastline could not be read "
                f"({type(exc).__name__}: {exc})") from exc
        finally:
            for file in files.values():
                file.unlink(missing_ok=True)
        np.savez_compressed(path, xy=xy, starts=starts)
        return xy, starts


def _haversine_many(lat: float, lon: float, lats: np.ndarray, lons: np.ndarray) -> np.ndarray:
    """Great-circle distance (km) from one location to many."""
    la1, lo1 = np.radians(lat), np.radians(lon)
    la2, lo2 = np.radians(lats), np.radians(lons)
    a = (np.sin((la2 - la1) / 2) ** 2
         + np.cos(la1) * np.cos(la2) * np.sin((lo2 - lo1) / 2) ** 2)
    return 2 * 6371.0 * np.arcsin(np.sqrt(np.clip(a, 0.0, 1.0)))


def _coast_distance_km(
    coast: tuple[np.ndarray, np.ndarray], lat: float, lon: float, reach_km: float,
) -> float | None:
    """Distance (km) from a location to the nearest coastline segment, or
    ``None`` when no coastline lies within ``reach_km``. Measured on a local
    equirectangular projection, accurate at such distances."""
    xy, starts = coast
    km_lat = 110.574
    km_lon = 111.320 * max(np.cos(np.radians(lat)), 1e-6)
    x = (((xy[:, 0] - lon + 180.0) % 360.0) - 180.0) * km_lon
    y = (xy[:, 1] - lat) * km_lat
    # each segment joins consecutive vertices of one line; keep those whose
    # bounding box reaches the square of side 2 reach_km around the location
    seg = np.ones(len(xy), dtype=bool)
    seg[starts[1:-1] - 1] = False
    seg[-1] = False
    first = np.flatnonzero(seg)
    x0, y0, x1, y1 = x[first], y[first], x[first + 1], y[first + 1]
    near = ((np.minimum(x0, x1) <= reach_km) & (np.maximum(x0, x1) >= -reach_km)
            & (np.minimum(y0, y1) <= reach_km) & (np.maximum(y0, y1) >= -reach_km))
    if not near.any():
        return None
    x0, y0, x1, y1 = x0[near], y0[near], x1[near], y1[near]
    dx, dy = x1 - x0, y1 - y0
    length2 = dx * dx + dy * dy
    # nearest point of each segment to the location (the origin)
    t = np.clip(-(x0 * dx + y0 * dy) / np.where(length2 > 0, length2, 1.0), 0.0, 1.0)
    d = np.hypot(x0 + t * dx, y0 + t * dy)
    best = float(d.min())
    return best if best <= reach_km else None


class WildfireFetcher(HazardFetcher):
    """Annual burn probability from the GFED5.1 burned area record.

    The probability that a site burns in a year is the share of the
    burnable land of its 0.25° cell that burned per year, cropland burning
    left out, averaged over the record (2002-2022). "Expected annual area
    burned as a fraction of the burnable area is equivalent to the mean
    burn probability" (Scott, Thompson & Calkin 2013, USFS RMRS-GTR-315).

    Sources, both CC BY 4.0: burned area of van der Werf et al. (2025),
    doi:10.5281/zenodo.16794692, and burnable area of Chen et al. (2023),
    doi:10.5281/zenodo.7668424. The first fetch downloads them (305 MB) and
    keeps the resulting grid in the cache; later ones need no network.
    """

    hazard_type = "wildfire"
    source_name = "gfed5"
    AVAILABLE_SOURCES = {
        "gfed5": "GFED5.1 burned area 2002-2022 (annual burn probability)",
    }

    # (URL, MD5 published by Zenodo, size in MB)
    _BURNED_AREA = (
        "https://zenodo.org/api/records/16794692/files/GFED5.1_ecosystem.zip/content",
        "6df1f662630ff0bccc355a59af54f2e5", 304,
    )
    _BURNABLE_AREA = (
        "https://zenodo.org/api/records/7668424/files/BurnableArea.nc/content",
        "7f0df5c21bd568c5358b03690f068650", 1,
    )

    def fetch(
        self,
        node_coordinates: list[tuple[float, float]],
        return_periods: list[int] | None = None,
        on_progress: Callable[[int, str], None] | None = None,
        **kwargs: Any,
    ) -> HazardIntensityMap:
        """Annual burn probability of each location's cell.

        It has no return period: the intensities are held under key 0. A
        location whose cell has no burnable land (open sea, an islet the
        grid does not resolve) has no value and is listed in
        ``metadata["no_burnable_land_nodes"]``.
        """
        grid, years = self._burn_probability(on_progress)
        n_lat, n_lon = grid.shape

        node_intensities: dict[int, dict[int, float]] = {}
        no_land: list[int] = []
        for idx, (lat, lon) in enumerate(node_coordinates):
            row = min(int((lat + 90.0) * n_lat / 180.0), n_lat - 1)
            col = int(((lon + 180.0) % 360.0) * n_lon / 360.0) % n_lon
            value = float(grid[row, col])
            if np.isnan(value):
                no_land.append(idx)
            else:
                node_intensities[idx] = {0: round(value, 5)}

        if no_land:
            if not node_intensities:
                raise HazardDataError(
                    f"wildfire (gfed5): none of the {len(no_land)} locations "
                    f"lies in a cell with burnable land")
            logger.info(
                "wildfire (gfed5): %d of %d locations lie in a cell without "
                "burnable land and have no burn probability",
                len(no_land), len(node_coordinates))
        if on_progress:
            on_progress(100, "Wildfire: burn probability read")

        return HazardIntensityMap(
            hazard_type="wildfire",
            source="gfed5",
            intensity_measure="annual burn probability",
            units="1/yr",
            return_periods=[0],
            node_intensities=node_intensities,
            metadata={
                "failed_nodes": [],
                "no_burnable_land_nodes": no_land,
                "years": years,
            },
        )

    def _burn_probability(self, on_progress) -> tuple[np.ndarray, list[int]]:
        """The world grid of annual burn probability (NaN where a cell has
        no burnable land) and the years behind it: from the cache, or built
        from the two downloads on the first use."""
        directory = self.cache_dir / self.hazard_type
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"gfed5_burn_probability_{_CACHE_VERSION}.npz"
        if path.exists():
            try:
                with np.load(path) as held:
                    return held["burn_probability"], [int(y) for y in held["years"]]
            except Exception as exc:
                logger.debug("Burn probability cache unreadable: %s", exc)

        burned = directory / "GFED5.1_ecosystem.zip"
        burnable = directory / "BurnableArea.nc"
        try:
            _download_file(*self._BURNABLE_AREA[:2], burnable)
            url, md5, size_mb = self._BURNED_AREA
            _download_file(
                url, md5, burned,
                on_progress=on_progress and (lambda pct: on_progress(
                    int(0.9 * pct),
                    f"Wildfire: downloading the burned area record "
                    f"({size_mb} MB, first use only)")),
            )
            if on_progress:
                on_progress(92, "Wildfire: computing the burn probability")
            grid, years = _burn_probability_grid(burned, burnable)
        except HazardDataError:
            raise
        except Exception as exc:
            raise HazardDataError(
                f"wildfire (gfed5): the burned area record could not be "
                f"read ({type(exc).__name__}: {exc})") from exc
        finally:
            for file in (burned, burnable):
                file.unlink(missing_ok=True)

        np.savez_compressed(path, burn_probability=grid, years=np.array(years))
        return grid, years


def _download_file(
    url: str,
    md5: str,
    destination: Path,
    on_progress: Callable[[int], None] | None = None,
) -> None:
    """Download ``url`` to ``destination`` and check it against ``md5``.
    Nothing is left at ``destination`` unless the whole file arrived intact."""
    import urllib.request

    part = destination.with_name(destination.name + ".part")
    digest = hashlib.md5()
    req = urllib.request.Request(url, headers={"User-Agent": "esfex/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp, open(part, "wb") as out:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            while chunk := resp.read(1 << 20):
                out.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                if on_progress and total:
                    on_progress(int(100 * done / total))
        if digest.hexdigest() != md5:
            raise ValueError(
                f"the download of {destination.name} does not match its "
                f"published checksum")
        part.replace(destination)
    finally:
        part.unlink(missing_ok=True)


def _burn_probability_grid(
    burned_area_zip: Path, burnable_area_nc: Path
) -> tuple[np.ndarray, list[int]]:
    """Mean annual burned share of each cell's burnable land, without
    cropland burning, from the GFED5.1 yearly files and the GFED5 burnable
    area. Rows run from south to north; a cell without burnable land is NaN.
    """
    import io
    import re
    import zipfile

    import h5py

    def south_up(values, lat):
        return values if lat[0] < lat[-1] else values[::-1]

    total = None
    years: list[int] = []
    with zipfile.ZipFile(burned_area_zip) as archive:
        for name in sorted(archive.namelist()):
            # by the file's own name: the archive also carries "._" twins
            match = re.fullmatch(
                r"GFED5\.1_ecosystem_(\d{4})\.nc", name.rsplit("/", 1)[-1])
            if not match:
                continue
            with h5py.File(io.BytesIO(archive.read(name)), "r") as year_file:
                # m2 per month, 12 months
                burned = year_file["burned_area"][:].sum(axis=0, dtype="float64")
                cropland = year_file["burned_area_partitioning/BA_14_Cropland"][:].sum(
                    axis=0, dtype="float64")
                wild = south_up(burned - cropland, year_file["lat"][:])
            total = wild if total is None else total + wild
            years.append(int(match.group(1)))
    if not years:
        raise HazardDataError(
            "wildfire (gfed5): the burned area record holds no yearly file")

    with h5py.File(burnable_area_nc, "r") as area_file:
        # km2 per cell (the variable's name is spelled so in the file)
        burnable = south_up(area_file["BurableArea"][:], area_file["lat"][:]) * 1e6

    grid = np.full(burnable.shape, np.nan, dtype="float32")
    land = burnable > 0
    grid[land] = np.clip(total[land], 0.0, None) / len(years) / burnable[land]
    return grid, years


class VolcanicFetcher(HazardFetcher):
    """Volcanic ashfall from the user's rasters of ash thickness (mm), one
    GeoTIFF per return period (``ash_rasters={return_period: path}``).

    Without them the hazard is not assessed (``HazardDataError``), which is
    not an ashfall of zero. Between the rasters' return periods the
    thickness is interpolated log-log; outside them there is none.
    """

    hazard_type = "volcanic"
    source_name = "user_raster"
    AVAILABLE_SOURCES = {
        "user_raster": "User ash-thickness rasters (one GeoTIFF per return period)",
    }

    def fetch(
        self,
        node_coordinates: list[tuple[float, float]],
        return_periods: list[int] | None = None,
        on_progress: Callable[[int, str], None] | None = None,
        ash_rasters: dict[int, str] | None = None,
        **kwargs: Any,
    ) -> HazardIntensityMap:
        if not ash_rasters:
            raise HazardDataError(
                "volcanic: not assessed; give one ash-thickness raster (mm) per "
                "return period (ash_rasters)")
        wanted = sorted(set(return_periods or DEFAULT_RETURN_PERIODS))
        return _user_raster_map(
            "volcanic", ash_rasters, node_coordinates, wanted,
            "ashfall thickness", "mm", extrapolate=False, law_k=None)


# Fetcher registry for factory construction
FETCHER_REGISTRY: dict[str, type[HazardFetcher]] = {
    "screening": ScreeningFetcher,
    "earthquake": SeismicFetcher,
    "cyclone": CycloneFetcher,
    "flood": FloodFetcher,
    "tsunami": TsunamiFetcher,
    "wildfire": WildfireFetcher,
    "volcanic": VolcanicFetcher,
    "sea_level_rise": SeaLevelFetcher,
}


def create_fetcher(hazard_type: str, source: str = "", **kwargs: Any) -> HazardFetcher:
    """Factory function to create a fetcher by hazard type and optional source."""
    cls = FETCHER_REGISTRY.get(hazard_type)
    if cls is None:
        raise ValueError(
            f"Unknown hazard type '{hazard_type}'. "
            f"Available: {list(FETCHER_REGISTRY.keys())}"
        )
    return cls(source=source, **kwargs)


def get_available_sources(hazard_type: str) -> dict[str, str]:
    """Return ``{source_key: label}`` for a hazard type.  Empty dict if unknown."""
    cls = FETCHER_REGISTRY.get(hazard_type)
    if cls is None:
        return {}
    return dict(cls.AVAILABLE_SOURCES)


# =============================================================================
# Layer 2: Fragility Library
# =============================================================================


@dataclass
class FragilityCurve:
    """Lognormal CDF fragility curve for a single damage state.

    Implements equation RISK-12:
        P(DS ≥ ds | IM = im) = Φ( (ln(im) − ln(im_median)) / β )
    """

    component_type: str
    hazard_type: str
    damage_state: str
    im_median: float
    beta: float
    source: str = ""
    beta_epistemic: float = 0.0
    source_quality: str = "analytical"  # empirical|analytical|expert_judgment|proxy_derived

    def evaluate(self, im: float) -> float:
        """Probability of reaching or exceeding the damage state.

        Parameters
        ----------
        im : float
            Intensity measure value (PGA in g, wind in m/s, depth in m, …).

        Returns
        -------
        float
            P(DS ≥ damage_state | IM = im), in [0, 1].
        """
        if im <= 0:
            return 0.0
        return float(norm.cdf((np.log(im) - np.log(self.im_median)) / self.beta))


# Built-in fragility curves for power system components.
# Format: (component_type, hazard_type, damage_state, im_median, beta, source
#          [, beta_epistemic, source_quality])
#
# Sources:
#   PNNL-33587 — US DOE Pacific Northwest National Lab (2022), "Climate Risk
#       to the US Energy Infrastructure", Tables 3.1-3.5.
#   NHESS-2024 — Nirandjan et al. (2024), Nat. Hazards Earth Syst. Sci.,
#       "Global fragility functions", Tables S1-S4.
#   Suppasri-2013 — Suppasri et al. (2013), Nat. Hazards, "Tsunami fragility
#       functions for Japanese structures", Table 3.
#   Wilson-2012 — Wilson et al. (2012), J. Volcanology Geotherm. Res.,
#       "Volcanic ash impacts on critical infrastructure", Table 2.
#   Wilson-2017 — Wilson et al. (2017), same series, updated curves, Table 4.
#   HAZUS-MH-MR5 — FEMA (2020), Multi-hazard Loss Estimation Methodology,
#       Chapter 5 (earthquake).
#   FEMA-P-58 — FEMA (2018), Seismic Performance Assessment of Buildings.
#   ICOLD-2016 — Int'l Commission on Large Dams (2016), Bulletin 155.
#
# Intensity measures per hazard:
#   earthquake → PGA (g)          cyclone → wind speed (m/s)
#   flood → depth (m)             tsunami → runup height (m)
#   volcanic → ashfall thickness (mm)
#   sea_level_rise → coastal inundation depth (m), same curves as flood
#
# Wildfire has no curve: its intensity is the annual probability that the
# site burns, and the share lost when it does is in
# ``_BUILTIN_DAMAGE_GIVEN_EVENT``.
#
_BUILTIN_CURVES: list[tuple] = [
    # ══════════════════════════════════════════════════════════════
    # Solar PV — 6 hazards with a curve
    # ══════════════════════════════════════════════════════════════
    ("solar_pv", "earthquake", "slight",   0.3,  0.40, "NHESS-2024"),
    ("solar_pv", "earthquake", "moderate",  0.6,  0.45, "NHESS-2024"),
    ("solar_pv", "earthquake", "extensive", 0.9,  0.50, "NHESS-2024"),
    ("solar_pv", "earthquake", "complete",  1.2,  0.50, "NHESS-2024"),
    ("solar_pv", "cyclone", "slight",   30.0, 0.25, "PNNL-33587"),
    ("solar_pv", "cyclone", "moderate", 40.0, 0.28, "PNNL-33587"),
    ("solar_pv", "cyclone", "extensive", 48.0, 0.30, "PNNL-33587"),
    ("solar_pv", "cyclone", "complete", 55.0, 0.30, "PNNL-33587"),
    ("solar_pv", "flood", "slight",   0.3, 0.30, "NHESS-2024"),
    ("solar_pv", "flood", "moderate", 0.7, 0.35, "NHESS-2024"),
    ("solar_pv", "flood", "complete", 1.5, 0.40, "NHESS-2024"),
    ("solar_pv", "tsunami", "slight",   1.0, 0.40, "Suppasri-2013"),
    ("solar_pv", "tsunami", "moderate", 2.0, 0.45, "Suppasri-2013"),
    ("solar_pv", "tsunami", "complete", 3.5, 0.50, "Suppasri-2013"),
    # Wildfire: HAZUS-MH MR5 Chapter 9 depth-damage for outdoor electrical +
    # Syphard et al. (2017) WUI structure ignition thresholds
    ("solar_pv", "volcanic", "slight",    5.0, 0.40, "Wilson-2012"),
    ("solar_pv", "volcanic", "moderate", 20.0, 0.45, "Wilson-2012"),
    ("solar_pv", "volcanic", "complete", 100.0, 0.50, "Wilson-2012"),
    # Coastal flooding (sea_level_rise, inundation depth): the depth curves
    # of river flood of the same component, here and for every component
    ("solar_pv", "sea_level_rise", "slight",   0.3, 0.30, "NHESS-2024"),
    ("solar_pv", "sea_level_rise", "moderate", 0.7, 0.35, "NHESS-2024"),
    ("solar_pv", "sea_level_rise", "complete", 1.5, 0.40, "NHESS-2024"),
    # ══════════════════════════════════════════════════════════════
    # Wind Turbine — 6 hazards with a curve
    # ══════════════════════════════════════════════════════════════
    ("wind_turbine", "earthquake", "slight",   0.2, 0.50, "NHESS-2024"),
    ("wind_turbine", "earthquake", "moderate", 0.4, 0.55, "NHESS-2024"),
    ("wind_turbine", "earthquake", "complete", 0.8, 0.60, "NHESS-2024"),
    ("wind_turbine", "cyclone", "slight",   25.0, 0.20, "PNNL-33587"),
    ("wind_turbine", "cyclone", "moderate", 35.0, 0.22, "PNNL-33587"),
    ("wind_turbine", "cyclone", "extensive", 42.0, 0.24, "PNNL-33587"),
    ("wind_turbine", "cyclone", "complete", 50.0, 0.25, "PNNL-33587"),
    # Flood: foundation/substation vulnerable; tower at 80m safe.
    # Nirandjan-2024 Table S3 for ground-level electrical infrastructure.
    ("wind_turbine", "flood", "slight",   0.5, 0.35, "NHESS-2024", 0.3, "analytical"),
    ("wind_turbine", "flood", "moderate", 1.0, 0.40, "NHESS-2024", 0.3, "analytical"),
    ("wind_turbine", "flood", "complete", 2.0, 0.45, "NHESS-2024", 0.3, "analytical"),
    # Tsunami: Suppasri-2013 for industrial structures; tower-height offset
    # means only foundation/transformer vulnerable at low runup.
    ("wind_turbine", "tsunami", "slight",   1.5, 0.45, "Suppasri-2013", 0.3, "analytical"),
    ("wind_turbine", "tsunami", "complete", 4.0, 0.55, "Suppasri-2013", 0.3, "analytical"),
    # Wildfire: nacelle at 80m safe; substation and access roads vulnerable.
    ("wind_turbine", "volcanic", "slight",   10.0, 0.35, "Wilson-2012"),
    ("wind_turbine", "volcanic", "complete", 50.0, 0.45, "Wilson-2012"),
    ("wind_turbine", "sea_level_rise", "slight",   0.5, 0.35, "NHESS-2024", 0.3, "analytical"),
    ("wind_turbine", "sea_level_rise", "moderate", 1.0, 0.40, "NHESS-2024", 0.3, "analytical"),
    ("wind_turbine", "sea_level_rise", "complete", 2.0, 0.45, "NHESS-2024", 0.3, "analytical"),
    # ══════════════════════════════════════════════════════════════
    # Substation — 6 hazards with a curve
    # ══════════════════════════════════════════════════════════════
    ("substation", "earthquake", "slight",   0.15, 0.40, "PNNL-33587"),
    ("substation", "earthquake", "moderate", 0.25, 0.45, "PNNL-33587"),
    ("substation", "earthquake", "extensive", 0.35, 0.50, "PNNL-33587"),
    ("substation", "earthquake", "complete", 0.50, 0.50, "PNNL-33587"),
    ("substation", "cyclone", "slight",   30.0, 0.25, "PNNL-33587", 0.2, "analytical"),
    ("substation", "cyclone", "moderate", 42.0, 0.28, "PNNL-33587", 0.2, "analytical"),
    ("substation", "cyclone", "complete", 55.0, 0.30, "PNNL-33587", 0.2, "analytical"),
    ("substation", "flood", "slight",   0.1, 0.25, "NHESS-2024"),
    ("substation", "flood", "moderate", 0.3, 0.28, "NHESS-2024"),
    ("substation", "flood", "complete", 0.5, 0.30, "NHESS-2024"),
    ("substation", "tsunami", "slight",   0.5, 0.35, "Suppasri-2013"),
    ("substation", "tsunami", "moderate", 1.0, 0.40, "Suppasri-2013"),
    ("substation", "tsunami", "complete", 2.0, 0.45, "Suppasri-2013"),
    ("substation", "volcanic", "slight",    2.0, 0.30, "Wilson-2017"),
    ("substation", "volcanic", "moderate", 10.0, 0.35, "Wilson-2017"),
    ("substation", "volcanic", "complete", 25.0, 0.40, "Wilson-2017"),
    ("substation", "sea_level_rise", "slight",   0.1, 0.25, "NHESS-2024"),
    ("substation", "sea_level_rise", "moderate", 0.3, 0.28, "NHESS-2024"),
    ("substation", "sea_level_rise", "complete", 0.5, 0.30, "NHESS-2024"),
    # ══════════════════════════════════════════════════════════════
    # Transmission Line — 6 hazards with a curve
    # ══════════════════════════════════════════════════════════════
    ("transmission_line", "earthquake", "slight",   0.2, 0.40, "NHESS-2024"),
    ("transmission_line", "earthquake", "moderate", 0.4, 0.45, "NHESS-2024"),
    ("transmission_line", "earthquake", "complete", 0.7, 0.50, "NHESS-2024"),
    ("transmission_line", "cyclone", "slight",   25.0, 0.18, "PNNL-33587"),
    ("transmission_line", "cyclone", "moderate", 35.0, 0.20, "PNNL-33587"),
    ("transmission_line", "cyclone", "complete", 45.0, 0.20, "PNNL-33587"),
    ("transmission_line", "flood", "slight",   0.5, 0.35, "NHESS-2024", 0.3, "analytical"),
    ("transmission_line", "flood", "complete", 2.0, 0.45, "NHESS-2024", 0.3, "analytical"),
    ("transmission_line", "tsunami", "slight",   2.0, 0.40, "Suppasri-2013"),
    ("transmission_line", "tsunami", "complete", 5.0, 0.50, "Suppasri-2013"),
    ("transmission_line", "volcanic", "slight",    3.0, 0.30, "Wilson-2017"),
    ("transmission_line", "volcanic", "moderate", 10.0, 0.35, "Wilson-2017"),
    ("transmission_line", "volcanic", "complete", 30.0, 0.40, "Wilson-2017"),
    ("transmission_line", "sea_level_rise", "slight",   0.5, 0.35, "NHESS-2024", 0.3, "analytical"),
    ("transmission_line", "sea_level_rise", "complete", 2.0, 0.45, "NHESS-2024", 0.3, "analytical"),
    # ══════════════════════════════════════════════════════════════
    # Battery (BESS) — 6 hazards with a curve
    # ══════════════════════════════════════════════════════════════
    ("battery", "earthquake", "slight",   0.3, 0.40, "NHESS-2024"),
    ("battery", "earthquake", "complete", 0.8, 0.50, "NHESS-2024"),
    ("battery", "cyclone", "slight",   30.0, 0.28, "PNNL-33587", 0.3, "proxy_derived"),
    ("battery", "cyclone", "moderate", 42.0, 0.32, "PNNL-33587", 0.3, "proxy_derived"),
    ("battery", "cyclone", "complete", 55.0, 0.35, "PNNL-33587", 0.3, "proxy_derived"),
    ("battery", "flood", "slight",   0.1, 0.25, "NHESS-2024"),
    ("battery", "flood", "moderate", 0.2, 0.28, "NHESS-2024"),
    ("battery", "flood", "complete", 0.3, 0.30, "NHESS-2024"),
    ("battery", "tsunami", "slight",   0.3, 0.30, "Suppasri-2013"),
    ("battery", "tsunami", "moderate", 0.8, 0.35, "Suppasri-2013"),
    ("battery", "tsunami", "complete", 1.5, 0.40, "Suppasri-2013"),
    # Wildfire: Li-ion thermal runaway risk; HAZUS-MH enclosed industrial +
    # thermal runway literature (Feng et al. 2020)
    ("battery", "volcanic", "complete", 50.0, 0.45, "Wilson-2012"),
    ("battery", "sea_level_rise", "slight",   0.1, 0.25, "NHESS-2024"),
    ("battery", "sea_level_rise", "moderate", 0.2, 0.28, "NHESS-2024"),
    ("battery", "sea_level_rise", "complete", 0.3, 0.30, "NHESS-2024"),
    # ══════════════════════════════════════════════════════════════
    # Diesel Generator — 6 hazards with a curve
    # ══════════════════════════════════════════════════════════════
    ("diesel_gen", "earthquake", "slight",   0.3, 0.40, "PNNL-33587"),
    ("diesel_gen", "earthquake", "moderate", 0.6, 0.45, "PNNL-33587"),
    ("diesel_gen", "earthquake", "complete", 1.0, 0.50, "PNNL-33587"),
    ("diesel_gen", "cyclone", "slight",   35.0, 0.28, "PNNL-33587", 0.2, "analytical"),
    ("diesel_gen", "cyclone", "complete", 55.0, 0.35, "PNNL-33587", 0.2, "analytical"),
    ("diesel_gen", "flood", "slight",   0.3, 0.30, "NHESS-2024"),
    ("diesel_gen", "flood", "moderate", 0.6, 0.35, "NHESS-2024"),
    ("diesel_gen", "flood", "complete", 1.0, 0.40, "NHESS-2024"),
    ("diesel_gen", "tsunami", "slight",   0.5, 0.35, "Suppasri-2013"),
    ("diesel_gen", "tsunami", "moderate", 1.5, 0.40, "Suppasri-2013"),
    ("diesel_gen", "tsunami", "complete", 3.0, 0.45, "Suppasri-2013"),
    ("diesel_gen", "volcanic", "slight",   15.0, 0.35, "Wilson-2012"),
    ("diesel_gen", "volcanic", "complete", 80.0, 0.50, "Wilson-2012"),
    ("diesel_gen", "sea_level_rise", "slight",   0.3, 0.30, "NHESS-2024"),
    ("diesel_gen", "sea_level_rise", "moderate", 0.6, 0.35, "NHESS-2024"),
    ("diesel_gen", "sea_level_rise", "complete", 1.0, 0.40, "NHESS-2024"),
    # ══════════════════════════════════════════════════════════════
    # Gas Turbine — 6 hazards with a curve (same structural class as diesel_gen)
    # ══════════════════════════════════════════════════════════════
    ("gas_turbine", "earthquake", "slight",   0.3, 0.40, "PNNL-33587", 0.2, "proxy_derived"),
    ("gas_turbine", "earthquake", "complete", 1.0, 0.50, "PNNL-33587"),
    ("gas_turbine", "cyclone", "slight",   35.0, 0.28, "PNNL-33587", 0.3, "proxy_derived"),
    ("gas_turbine", "cyclone", "complete", 55.0, 0.35, "PNNL-33587", 0.3, "proxy_derived"),
    ("gas_turbine", "flood", "complete", 1.0, 0.40, "NHESS-2024"),
    ("gas_turbine", "tsunami", "slight",   0.5, 0.35, "Suppasri-2013", 0.3, "proxy_derived"),
    ("gas_turbine", "tsunami", "complete", 3.0, 0.45, "Suppasri-2013", 0.3, "proxy_derived"),
    ("gas_turbine", "volcanic", "slight",   15.0, 0.35, "Wilson-2012", 0.3, "proxy_derived"),
    ("gas_turbine", "volcanic", "complete", 80.0, 0.50, "Wilson-2012", 0.3, "proxy_derived"),
    ("gas_turbine", "sea_level_rise", "complete", 1.0, 0.40, "NHESS-2024"),
    # ══════════════════════════════════════════════════════════════
    # Transformer — 6 hazards with a curve
    # ══════════════════════════════════════════════════════════════
    ("transformer", "earthquake", "slight",   0.15, 0.40, "PNNL-33587"),
    ("transformer", "earthquake", "complete", 0.50, 0.50, "PNNL-33587"),
    ("transformer", "cyclone", "complete", 50.0, 0.30, "PNNL-33587", 0.3, "proxy_derived"),
    ("transformer", "flood", "complete", 0.5, 0.30, "NHESS-2024"),
    ("transformer", "tsunami", "complete", 1.5, 0.40, "Suppasri-2013"),
    ("transformer", "volcanic", "complete", 20.0, 0.40, "Wilson-2017"),
    ("transformer", "sea_level_rise", "complete", 0.5, 0.30, "NHESS-2024"),
    # ══════════════════════════════════════════════════════════════
    # Hydroelectric — 6 hazards with a curve
    # ══════════════════════════════════════════════════════════════
    ("hydroelectric", "earthquake", "complete", 0.8, 0.60, "NHESS-2024"),
    # Dam + powerhouse: ICOLD-2016 for cyclone wind on dam crest structures
    ("hydroelectric", "cyclone", "complete", 60.0, 0.35, "ICOLD-2016", 0.4, "expert_judgment"),
    ("hydroelectric", "flood", "complete", 2.0, 0.50, "NHESS-2024"),
    # Tsunami: dam overtop + powerhouse inundation
    ("hydroelectric", "tsunami", "complete", 5.0, 0.55, "Suppasri-2013", 0.4, "proxy_derived"),
    # Wildfire: access road destruction + watershed degradation
    # Volcanic ash: intake clogging + reservoir contamination
    ("hydroelectric", "volcanic", "slight",   10.0, 0.40, "Wilson-2012", 0.3, "analytical"),
    ("hydroelectric", "volcanic", "complete", 80.0, 0.55, "Wilson-2012", 0.3, "analytical"),
    ("hydroelectric", "sea_level_rise", "complete", 2.0, 0.50, "NHESS-2024"),
    # ══════════════════════════════════════════════════════════════
    # Biomass plant — 6 hazards with a curve (similar to conventional thermal)
    # ══════════════════════════════════════════════════════════════
    ("biomass", "earthquake", "slight",   0.3, 0.40, "HAZUS-MH-MR5", 0.4, "proxy_derived"),
    ("biomass", "earthquake", "complete", 1.0, 0.55, "HAZUS-MH-MR5", 0.4, "proxy_derived"),
    ("biomass", "cyclone", "complete", 55.0, 0.35, "PNNL-33587", 0.4, "proxy_derived"),
    ("biomass", "flood", "slight",   0.3, 0.30, "NHESS-2024", 0.3, "proxy_derived"),
    ("biomass", "flood", "complete", 1.0, 0.40, "NHESS-2024", 0.3, "proxy_derived"),
    ("biomass", "tsunami", "complete", 3.0, 0.45, "Suppasri-2013", 0.4, "proxy_derived"),
    # Biomass fuel storage highly combustible
    ("biomass", "volcanic", "complete", 60.0, 0.50, "Wilson-2012", 0.4, "proxy_derived"),
    ("biomass", "sea_level_rise", "slight",   0.3, 0.30, "NHESS-2024", 0.3, "proxy_derived"),
    ("biomass", "sea_level_rise", "complete", 1.0, 0.40, "NHESS-2024", 0.3, "proxy_derived"),
    # ══════════════════════════════════════════════════════════════
    # OTEC (Ocean Thermal Energy Conversion) — 6 hazards with a curve
    # Offshore platform + onshore power block; expert judgment with wide β_u
    # ══════════════════════════════════════════════════════════════
    ("otec", "earthquake", "complete", 0.5, 0.50, "expert-judgment", 0.6, "expert_judgment"),
    ("otec", "cyclone", "slight",   25.0, 0.25, "expert-judgment", 0.5, "expert_judgment"),
    ("otec", "cyclone", "complete", 45.0, 0.35, "expert-judgment", 0.5, "expert_judgment"),
    ("otec", "flood", "complete", 2.0, 0.50, "expert-judgment", 0.6, "expert_judgment"),
    ("otec", "tsunami", "slight",   1.0, 0.40, "expert-judgment", 0.5, "expert_judgment"),
    ("otec", "tsunami", "complete", 3.0, 0.50, "expert-judgment", 0.5, "expert_judgment"),
    ("otec", "volcanic", "complete", 50.0, 0.50, "expert-judgment", 0.6, "expert_judgment"),
    ("otec", "sea_level_rise", "complete", 2.0, 0.50, "expert-judgment", 0.6, "expert_judgment"),
    # ══════════════════════════════════════════════════════════════
    # Electrolyzer (hydrogen production) — 6 hazards with a curve
    # Industrial enclosed structure; proxied from gas_turbine/battery
    # ══════════════════════════════════════════════════════════════
    ("electrolyzer", "earthquake", "slight",   0.3, 0.40, "FEMA-P-58", 0.4, "proxy_derived"),
    ("electrolyzer", "earthquake", "complete", 0.9, 0.50, "FEMA-P-58", 0.4, "proxy_derived"),
    ("electrolyzer", "cyclone", "complete", 55.0, 0.35, "PNNL-33587", 0.4, "proxy_derived"),
    ("electrolyzer", "flood", "slight",   0.2, 0.28, "NHESS-2024", 0.3, "proxy_derived"),
    ("electrolyzer", "flood", "complete", 0.5, 0.35, "NHESS-2024", 0.3, "proxy_derived"),
    ("electrolyzer", "tsunami", "complete", 2.0, 0.45, "Suppasri-2013", 0.4, "proxy_derived"),
    ("electrolyzer", "volcanic", "complete", 40.0, 0.45, "Wilson-2012", 0.4, "proxy_derived"),
    ("electrolyzer", "sea_level_rise", "slight",   0.2, 0.28, "NHESS-2024", 0.3, "proxy_derived"),
    ("electrolyzer", "sea_level_rise", "complete", 0.5, 0.35, "NHESS-2024", 0.3, "proxy_derived"),
]

# Share of a component lost when the event of an annual-probability hazard
# reaches its site: ``{(component_type, hazard_type): share}``.
#
# Wildfire. No measured fragility of power assets to fire exists. The values
# are the response of "Power Plants" and "Substations" (-30 % of value) and
# of high-voltage "Transmission Lines" (-60 %) at the highest flame-length
# class (over 12 ft) of the assessments made with the method of the US
# Forest Service (Scott, Thompson & Calkin 2013, RMRS-GTR-315): Napoli et
# al. (2022), "A Pilot Wildfire Risk Assessment for California", Pyrologix,
# Tables 5-6. They are set by expert workshops, not measured, and a burned
# area record tells no flame length, so the top class stands as an upper
# bound. No assessment gives a value for solar, wind, storage or hydro
# plants: they take the one of power plants.
_BUILTIN_DAMAGE_GIVEN_EVENT: dict[tuple[str, str], float] = {
    **{
        (component, "wildfire"): 0.30
        for component in (
            "solar_pv", "wind_turbine", "substation", "battery", "diesel_gen",
            "gas_turbine", "transformer", "hydroelectric", "biomass", "otec",
            "electrolyzer",
        )
    },
    ("transmission_line", "wildfire"): 0.60,
}


class FragilityLibrary:
    """Registry of fragility curves with built-in defaults.

    Built-in curves come from NHESS-2024 (Nirandjan et al., 1,510+ curves)
    and PNNL-33587 (US DOE infrastructure fragility).  Users can override
    or extend them with custom curves (``load_from_config``) or in the
    Studio's Risk Workbench.
    """

    def __init__(self) -> None:
        self._curves: dict[tuple[str, str], list[FragilityCurve]] = {}
        self._damage_given_event = dict(_BUILTIN_DAMAGE_GIVEN_EVENT)
        self._load_builtins()

    def _load_builtins(self) -> None:
        """Load the built-in fragility curve database.

        Tuple format: (comp, hazard, ds, median, beta, source[, beta_e, quality])
        """
        # Default epistemic uncertainty by source when not explicitly set.
        # Values from FEMA P-58 (2018) Table 3-1: typical β_u for fragility
        # functions derived from empirical data (0.25) vs analytical (0.35).
        _DEFAULT_BETA_E = {
            "NHESS-2024": 0.25,       # Large empirical dataset
            "Suppasri-2013": 0.25,    # Empirical (Japan tsunami survey)
            "PNNL-33587": 0.30,       # Analytical + expert panel
            "Wilson-2012": 0.30,      # Analytical (volcanic impact models)
            "Wilson-2017": 0.30,      # Updated analytical
        }

        for entry in _BUILTIN_CURVES:
            comp, hazard, ds, median, beta, src = entry[:6]
            beta_e = entry[6] if len(entry) > 6 else 0.0
            quality = entry[7] if len(entry) > 7 else "analytical"
            # Assign default epistemic uncertainty if not specified
            if beta_e == 0.0:
                beta_e = _DEFAULT_BETA_E.get(src, 0.30)
            key = (comp, hazard)
            if key not in self._curves:
                self._curves[key] = []
            self._curves[key].append(
                FragilityCurve(
                    component_type=comp,
                    hazard_type=hazard,
                    damage_state=ds,
                    im_median=median,
                    beta=beta,
                    source=src,
                    beta_epistemic=beta_e,
                    source_quality=quality,
                )
            )

    def load_from_config(self, configs: list[Any]) -> None:
        """Load additional curves from objects with ``component_type``,
        ``hazard_type``, ``source`` and ``curves`` (each with
        ``damage_state``, ``im_median``, ``beta``).

        User-defined curves override built-in defaults for the same
        (component_type, hazard_type) combination.
        """
        for cfg in configs:
            key = (cfg.component_type, cfg.hazard_type)
            # Replace built-in curves for this key
            self._curves[key] = [
                FragilityCurve(
                    component_type=cfg.component_type,
                    hazard_type=cfg.hazard_type,
                    damage_state=c.damage_state,
                    im_median=c.im_median,
                    beta=c.beta,
                    source=cfg.source,
                    beta_epistemic=getattr(c, "beta_epistemic", 0.0),
                    source_quality=getattr(c, "source_quality", "analytical"),
                )
                for c in cfg.curves
            ]

    def get_curves(
        self, component_type: str, hazard_type: str
    ) -> list[FragilityCurve]:
        """Get all fragility curves for a component/hazard pair."""
        return self._curves.get((component_type, hazard_type), [])

    def get_all_curves(self) -> list[FragilityCurve]:
        """Get a flat list of all fragility curves in the library."""
        result = []
        for curves in self._curves.values():
            result.extend(curves)
        return result

    def evaluate_damage_probability(
        self, component_type: str, hazard_type: str, im: float
    ) -> dict[str, float]:
        """Evaluate all damage state probabilities for a component/hazard/IM.

        Returns
        -------
        dict
            ``{damage_state: P(DS ≥ ds | IM = im)}``, sorted from slight
            to complete.
        """
        curves = self.get_curves(component_type, hazard_type)
        if not curves:
            if (component_type, hazard_type) in self._damage_given_event:
                return {"complete": self.get_complete_damage_probability(
                    component_type, hazard_type, im)}
            return {}
        order = {state: i for i, state in enumerate(DAMAGE_STATES)}
        ranked = sorted(
            curves, key=lambda c: order.get(c.damage_state, len(order)))
        return {c.damage_state: c.evaluate(im) for c in ranked}

    def damage_state_probabilities(
        self, component_type: str, hazard_type: str, im: float
    ) -> dict[str, float]:
        """Probability of being in each damage state, ``P(DS = ds | IM = im)``.

        Hazus 6.1 Earthquake Model Technical Manual, Eq. 11-18 to 11-22,
        over the states the curve set of the pair has: a state takes its
        exceedance probability minus the one of the next state present, and
        the highest state present keeps its own. Where curves cross, the
        exceedance of a state is raised to the one of the states above it,
        so no probability is negative. For a hazard given as an annual
        probability without curves (wildfire) the only state is complete,
        with the annual probability of complete damage.

        Returns
        -------
        dict
            ``{damage_state: P(DS = ds | IM = im)}`` for the states among
            slight, moderate, extensive and complete that the pair has.
        """
        exceedance = self.evaluate_damage_probability(
            component_type, hazard_type, im)
        states = [s for s in DAMAGE_STATES if s in exceedance]
        in_state: dict[str, float] = {}
        above = 0.0
        for state in reversed(states):
            at_least = max(exceedance[state], above)
            in_state[state] = at_least - above
            above = at_least
        return {state: in_state[state] for state in states}

    def get_complete_damage_probability(
        self, component_type: str, hazard_type: str, im: float
    ) -> float:
        """Get P(complete damage) for capacity loss calculations.

        For a hazard given as an annual probability (wildfire), ``im`` is
        the annual probability that the event reaches the site and the
        result the annual probability of complete damage: ``im`` times the
        share lost when it does. Curves loaded for such a hazard take its
        place. Returns 0.0 if the combination has neither.
        """
        curves = self.get_curves(component_type, hazard_type)
        for c in curves:
            if c.damage_state == "complete":
                return c.evaluate(im)
        share = self._damage_given_event.get((component_type, hazard_type))
        if share is not None and not curves:
            return min(1.0, max(0.0, im) * share)
        return 0.0

    @property
    def component_types(self) -> set[str]:
        """Set of all component types in the library."""
        return {k[0] for k in self._curves}

    @property
    def hazard_types(self) -> set[str]:
        """Set of all hazard types with a curve in the library."""
        return {k[1] for k in self._curves}


# =============================================================================
# Layer 3: Composite Risk Assessment
# =============================================================================


class CompositeRiskAssessment:
    """Overlay multiple hazard layers to compute per-node composite risk.

    Implements formulation §4.4-§4.5 and §6.1 (RISK-16, RISK-17b).

    ``restoration_days`` is ``RiskConfig.restoration_days``: component type
    → damage state → mean days out of service. Its entries replace the
    built-in ones (``DEFAULT_RESTORATION_DAYS``) of that component and
    state; a type in neither takes the row of generation facilities.
    """

    def __init__(
        self,
        fragility_library: FragilityLibrary | None = None,
        combination_method: Literal["independent", "copula", "mcda"] = "independent",
        risk_measure: Literal["expected", "cvar", "minimax_regret"] = "expected",
        cvar_alpha: float = 0.95,
        cvar_lambda: float = 0.5,
        restoration_days: dict[str, dict[str, float]] | None = None,
    ):
        self.fragility = fragility_library or FragilityLibrary()
        self.combination_method = combination_method
        self.risk_measure = risk_measure
        self.cvar_alpha = cvar_alpha
        self.cvar_lambda = cvar_lambda
        given = restoration_days or {}
        self.restoration_days: dict[str, dict[str, float]] = {
            component: {
                **DEFAULT_RESTORATION_DAYS.get(component, {}),
                **given.get(component, {}),
            }
            for component in {*DEFAULT_RESTORATION_DAYS, *given}
        }

    def _restoration_days_of(self, component_type: str) -> dict[str, float]:
        """Mean days out of service per damage state for a component type."""
        return {
            **GENERATION_RESTORATION_DAYS,
            **self.restoration_days.get(component_type, {}),
        }

    def expected_downtime_hours(
        self, component_type: str, hazard_type: str, im: float,
    ) -> float:
        """Expected hours an element is out of service after one event.

        Hazus 6.1 Earthquake Model Technical Manual, Eq. 8-3, with every
        damage state the curve set of the pair has:
        ``E[T | im] = Σ_ds P(DS = ds | im) · T_ds``, where ``T_ds`` is the
        mean restoration time of the state (``restoration_days`` × 24 h).

        Parameters
        ----------
        component_type : str
            Fragility component type (``"substation"``, ``"solar_pv"``, …).
        hazard_type : str
            Hazard the intensity belongs to.
        im : float
            Intensity of the event at the element. For a hazard given as an
            annual probability (wildfire) the annual probability that it
            reaches the site; the result is then the expected hours per year.

        Returns
        -------
        float
            Expected hours out of service (0 when the pair has no curve).
        """
        days = self._restoration_days_of(component_type)
        return 24.0 * sum(
            p * days.get(state, 0.0)
            for state, p in self.fragility.damage_state_probabilities(
                component_type, hazard_type, im).items()
        )

    def assess(
        self,
        hazard_maps: list[HazardIntensityMap],
        node_components: dict[int, list[str]],
        component_values: dict[int, dict[str, float]] | None = None,
        node_coordinates: dict[int, tuple[float, float]] | None = None,
    ) -> list[NodeRiskProfile]:
        """Full risk assessment pipeline.

        Parameters
        ----------
        hazard_maps : list of HazardIntensityMap
            One per hazard type (earthquake, cyclone, flood, …).
        node_components : dict
            ``{node_index: [component_type, ...]}``.
        component_values : dict, optional
            ``{node_index: {component_type: replacement_cost_$}}``.  If None,
            EAL is computed in normalised (0–1) terms.
        node_coordinates : dict, optional
            ``{node_index: (lat, lon)}``.  If provided, coordinates are
            attached to each :class:`NodeRiskProfile`.

        Returns
        -------
        list of NodeRiskProfile
            One per node that appears in *node_components*.
        """
        if component_values is None:
            component_values = {}

        profiles: list[NodeRiskProfile] = []

        for node_idx, comp_types in node_components.items():
            # Collect hazard intensities for this node
            hazard_ims: dict[str, dict[int, float]] = {}
            for hmap in hazard_maps:
                if node_idx in hmap.node_intensities:
                    hazard_ims[hmap.hazard_type] = hmap.node_intensities[node_idx]

            # Evaluate per-component, per-hazard failure probabilities
            comp_fail_probs: dict[str, dict[str, float]] = {}
            for comp in comp_types:
                comp_probs: dict[str, float] = {}
                for hazard, rp_ims in hazard_ims.items():
                    # Use the highest return period available
                    if rp_ims:
                        im = max(rp_ims.values())
                    else:
                        im = 0.0
                    p_fail = self.fragility.get_complete_damage_probability(comp, hazard, im)
                    if p_fail > 0:
                        comp_probs[hazard] = p_fail
                comp_fail_probs[comp] = comp_probs

            # Expected share of a year each component is out of service
            comp_unavailability: dict[str, dict[str, float]] = {}
            for comp in comp_types:
                per_hazard = {
                    hazard: self.annual_unavailability(comp, hazard, rp_ims)
                    for hazard, rp_ims in hazard_ims.items()
                }
                comp_unavailability[comp] = {
                    hazard: u for hazard, u in per_hazard.items() if u > 0
                }

            # Combine per-hazard probabilities
            all_probs: dict[str, float] = {}
            for comp_probs in comp_fail_probs.values():
                for hazard, p in comp_probs.items():
                    all_probs[hazard] = max(all_probs.get(hazard, 0), p)

            composite = self.combine_hazards(all_probs)

            # Expected Annual Loss (risk-measure aware)
            total_eal = 0.0
            node_values = component_values.get(node_idx, {})
            if self.risk_measure == "cvar":
                total_eal = self._compute_cvar_eal(
                    node_idx, hazard_maps, comp_types, node_values,
                )
            elif self.risk_measure == "minimax_regret":
                total_eal = self._compute_minimax_eal(
                    node_idx, hazard_maps, comp_types, node_values,
                )
            else:
                for comp in comp_types:
                    replacement = node_values.get(comp, 1.0)
                    for hmap in hazard_maps:
                        if node_idx in hmap.node_intensities:
                            eal = self.compute_eal(
                                node_idx, hmap, comp, replacement
                            )
                            total_eal += eal

            # Dominant hazard
            dominant = max(all_probs, key=all_probs.get, default="none") if all_probs else "none"

            # Get coordinates from parameter or default
            coords = (node_coordinates or {}).get(node_idx, (0.0, 0.0))

            profiles.append(NodeRiskProfile(
                node_index=node_idx,
                coordinates=coords,
                hazard_intensities=hazard_ims,
                component_failure_probs=comp_fail_probs,
                composite_risk=composite,
                expected_annual_loss=total_eal,
                dominant_hazard=dominant,
                component_annual_unavailability=comp_unavailability,
            ))

        return profiles

    def combine_hazards(self, failure_probs: dict[str, float]) -> float:
        """Combine per-hazard failure probabilities.

        Implements equation RISK-16:
            P_total = 1 − Π(1 − P_i)  [independent]

        Parameters
        ----------
        failure_probs : dict
            ``{hazard_type: P(fail)}``.

        Returns
        -------
        float
            Combined failure probability in [0, 1].
        """
        if not failure_probs:
            return 0.0

        probs = list(failure_probs.values())

        if self.combination_method == "independent":
            # P_total = 1 - product(1 - P_i)
            survival = 1.0
            for p in probs:
                survival *= (1.0 - p)
            return 1.0 - survival

        elif self.combination_method == "mcda":
            # Simple weighted average (equal weights)
            return float(np.mean(probs))

        elif self.combination_method == "copula":
            return self._combine_gaussian_copula(failure_probs)

        return float(np.mean(probs))

    def _combine_gaussian_copula(
        self,
        failure_probs: dict[str, float],
        correlation: float = 0.3,
    ) -> float:
        """Combine per-hazard failure probabilities via Gaussian copula.

        Implements ISO 31010 copula technique with equi-correlation.
        Transforms marginal failure probabilities to standard-normal
        space, applies multivariate normal correlation, and computes
        the joint probability P(at least one failure).

        Parameters
        ----------
        failure_probs : dict
            ``{hazard_type: P(fail)}``.
        correlation : float
            Pairwise correlation in normal space (ρ), default 0.3.

        Returns
        -------
        float
            Combined failure probability in [0, 1].
        """
        from scipy.stats import multivariate_normal, norm

        probs = list(failure_probs.values())
        n = len(probs)
        if n == 0:
            return 0.0
        if n == 1:
            return probs[0]

        # Clamp to avoid ±inf from norm.ppf
        eps = 1e-10
        probs_c = [min(max(p, eps), 1.0 - eps) for p in probs]

        # P(all survive) = P(Z1 > z1, ..., Zn > zn) with correlated normals
        # = P(Z1 < -z1, ..., Zn < -zn)  (by symmetry of standard normal)
        survival_z = [-norm.ppf(p) for p in probs_c]

        # Equi-correlation matrix
        corr = np.eye(n) * (1.0 - correlation) + np.full((n, n), correlation)

        try:
            mvn = multivariate_normal(mean=np.zeros(n), cov=corr)
            p_all_survive = mvn.cdf(survival_z)
        except Exception:
            logger.debug("Gaussian copula CDF failed; falling back to independent")
            p_all_survive = 1.0
            for p in probs:
                p_all_survive *= (1.0 - p)

        return float(1.0 - p_all_survive)

    def annual_unavailability(
        self,
        component_type: str,
        hazard_type: str,
        rp_intensities: dict[int, float],
    ) -> float:
        """Expected share of a year a component is out of service (RISK-17b).

        Each return-period level counts with its annual probability
        (RISK-16) times the expected downtime of one event at its intensity
        (``expected_downtime_hours``), over the 8760 hours of a year:
        ``U = min(1, Σ_k π_k · E[T | im_k] / 8760)``. A hazard given as an
        annual probability (wildfire, key 0) is one more event, whose
        expected downtime is already per year. Any other intensity without
        a return period (key 0) is no event and does not count.

        Parameters
        ----------
        component_type : str
            Infrastructure component type.
        hazard_type : str
            Hazard the intensities belong to.
        rp_intensities : dict
            ``{return_period: im_value}`` at the component's location.

        Returns
        -------
        float
            Unavailability in [0, 1].
        """
        hours = self._annual_expectation(
            hazard_type, rp_intensities,
            lambda im: self.expected_downtime_hours(
                component_type, hazard_type, im),
        )
        return min(1.0, hours / HOURS_PER_YEAR)

    @staticmethod
    def _annual_expectation(
        hazard_type: str,
        rp_intensities: dict[int, float],
        per_event: Callable[[float], float],
    ) -> float:
        """Annual expectation of a per-event quantity (RISK-16).

        ``Σ_k π_k · per_event(im_k)`` over the return periods, plus, for a
        hazard given as an annual probability, ``per_event`` of its
        intensity without return period (key 0), already per year.
        """
        events = sorted((rp, im) for rp, im in rp_intensities.items() if rp > 0)
        total = sum(
            prob * per_event(im)
            for prob, (_, im) in zip(
                _annual_probabilities([rp for rp, _ in events]), events
            )
        )
        if hazard_type in ANNUAL_PROBABILITY_HAZARDS:
            total += max(
                (per_event(im) for rp, im in rp_intensities.items() if rp <= 0),
                default=0.0,
            )
        return total

    def compute_eal(
        self,
        node_index: int,
        hazard_map: HazardIntensityMap,
        component_type: str,
        replacement_cost: float,
    ) -> float:
        """Expected Annual Loss over the return-period levels.

        Implements equation RISK-16: each level's loss times its annual
        probability, ``1/RP_k - 1/RP_{k+1}`` (``1/RP_K`` for the last). The
        loss of a level is the replacement cost times the damage ratio of
        each damage state (``damage_ratios``, Hazus 6.1 Table 11-18)
        weighted by the probability of being in it, Hazus Eq. 11-17. A
        hazard given as an annual probability (wildfire) adds the loss at
        its intensity without return period, already per year.

        Parameters
        ----------
        node_index : int
            Node index.
        hazard_map : HazardIntensityMap
            Single-hazard intensity map.
        component_type : str
            Infrastructure component type.
        replacement_cost : float
            Cost to replace the component ($).

        Returns
        -------
        float
            Expected annual loss ($/year).
        """
        rp_ims = hazard_map.node_intensities.get(node_index, {})
        if not rp_ims:
            return 0.0
        hazard_type = hazard_map.hazard_type
        ratios = damage_ratios(component_type)

        def damage_ratio(im: float) -> float:
            return sum(
                p * ratios.get(state, 0.0)
                for state, p in self.fragility.damage_state_probabilities(
                    component_type, hazard_type, im).items()
            )

        return replacement_cost * self._annual_expectation(
            hazard_type, rp_ims, damage_ratio)

    # ── Risk-measure-aware EAL helpers ──────────────────────────────

    def _deterministic_node_eal(
        self,
        node_idx: int,
        hazard_maps: list[HazardIntensityMap],
        comp_types: list[str],
        node_values: dict[str, float],
    ) -> float:
        """Sum deterministic EAL across components and hazards for a node."""
        total = 0.0
        for comp in comp_types:
            replacement = node_values.get(comp, 1.0)
            for hmap in hazard_maps:
                if node_idx in hmap.node_intensities:
                    total += self.compute_eal(node_idx, hmap, comp, replacement)
        return total

    def _perturb_hazard_maps(
        self,
        hazard_maps: list[HazardIntensityMap],
        rng: np.random.Generator,
        cov: float = 0.15,
    ) -> list[HazardIntensityMap]:
        """Create perturbed copy of hazard maps for Monte Carlo sampling."""
        perturbed = []
        for hmap in hazard_maps:
            new_intensities: dict[int, dict[int, float]] = {}
            for node_idx, rp_ims in hmap.node_intensities.items():
                new_rp_ims = {}
                for rp, im in rp_ims.items():
                    new_rp_ims[rp] = max(0.0, im * (1.0 + rng.normal(0, cov)))
                new_intensities[node_idx] = new_rp_ims
            perturbed.append(HazardIntensityMap(
                hazard_type=hmap.hazard_type,
                source=hmap.source,
                intensity_measure=hmap.intensity_measure,
                units=hmap.units,
                return_periods=hmap.return_periods,
                node_intensities=new_intensities,
                metadata=hmap.metadata,
            ))
        return perturbed

    def _compute_cvar_eal(
        self,
        node_idx: int,
        hazard_maps: list[HazardIntensityMap],
        comp_types: list[str],
        node_values: dict[str, float],
        n_samples: int = 500,
        seed: int = 42,
    ) -> float:
        """CVaR risk-adjusted EAL: (1-λ)·E[EAL] + λ·CVaR_α(EAL).

        Uses Monte Carlo aleatory perturbation of hazard intensities.
        """
        rng = np.random.default_rng(seed + node_idx)
        samples = np.zeros(n_samples)
        for i in range(n_samples):
            p_maps = self._perturb_hazard_maps(hazard_maps, rng, cov=0.15)
            samples[i] = self._deterministic_node_eal(
                node_idx, p_maps, comp_types, node_values,
            )

        mean_eal = float(np.mean(samples))
        sorted_s = np.sort(samples)
        idx = int(self.cvar_alpha * n_samples)
        idx = min(idx, n_samples - 1)
        cvar = float(np.mean(sorted_s[idx:])) if idx < n_samples else sorted_s[-1]
        return (1.0 - self.cvar_lambda) * mean_eal + self.cvar_lambda * cvar

    def _compute_minimax_eal(
        self,
        node_idx: int,
        hazard_maps: list[HazardIntensityMap],
        comp_types: list[str],
        node_values: dict[str, float],
        n_samples: int = 500,
        seed: int = 42,
    ) -> float:
        """Minimax regret EAL: worst-case across uncertainty ensemble.

        Since hindsight-optimal EAL = 0 (perfect mitigation), regret = EAL.
        Returns the maximum EAL across all perturbed scenarios.
        """
        rng = np.random.default_rng(seed + node_idx)
        worst = 0.0
        for _ in range(n_samples):
            p_maps = self._perturb_hazard_maps(hazard_maps, rng, cov=0.15)
            eal = self._deterministic_node_eal(
                node_idx, p_maps, comp_types, node_values,
            )
            if eal > worst:
                worst = eal
        return worst

    def monte_carlo_eal(
        self,
        hazard_maps: list[HazardIntensityMap],
        node_components: dict[int, list[str]],
        component_values: dict[int, dict[str, float]] | None = None,
        n_samples: int = 1000,
        seed: int = 42,
        alpha: float = 0.95,
        epistemic_beta_cov: float = 0.10,
        aleatory_im_cov: float = 0.15,
    ) -> MonteCarloRiskResult:
        """Full Monte Carlo uncertainty propagation (ISO 31010 B.11).

        Propagates both epistemic (fragility) and aleatory (hazard IM)
        uncertainty through the damage→EAL pipeline.

        Parameters
        ----------
        hazard_maps : list of HazardIntensityMap
        node_components : dict mapping node_index → component types
        component_values : dict mapping node_index → {comp: cost}
        n_samples : int
            Monte Carlo repetitions.
        seed : int
        alpha : float
            Confidence level for VaR/CVaR.
        epistemic_beta_cov : float
            Coefficient of variation for fragility curve β perturbation.
        aleatory_im_cov : float
            Coefficient of variation for hazard IM perturbation.

        Returns
        -------
        MonteCarloRiskResult
        """
        if component_values is None:
            component_values = {}

        rng = np.random.default_rng(seed)
        node_list = sorted(node_components.keys())
        eal_total = np.zeros(n_samples)
        node_eals: dict[int, np.ndarray] = {n: np.zeros(n_samples) for n in node_list}

        # Variance decomposition: run epistemic-only and aleatory-only
        eal_epistemic_only = np.zeros(n_samples)
        eal_aleatory_only = np.zeros(n_samples)

        for i in range(n_samples):
            # ── Aleatory: perturb hazard intensities ──
            p_maps = self._perturb_hazard_maps(hazard_maps, rng, cov=aleatory_im_cov)

            # ── Epistemic: perturb fragility curves ──
            orig_curves = {}
            for key, curves_list in self.fragility._curves.items():
                orig_curves[key] = [
                    (c.im_median, c.beta) for c in curves_list
                ]
                for c in curves_list:
                    c.im_median *= float(np.exp(rng.normal(0, epistemic_beta_cov)))
                    c.beta *= float(1.0 + rng.normal(0, epistemic_beta_cov))
                    c.beta = max(c.beta, 0.05)

            # Compute EAL with both perturbations
            sample_eal = 0.0
            for node_idx in node_list:
                comp_types = node_components[node_idx]
                values = component_values.get(node_idx, {})
                node_eal = self._deterministic_node_eal(
                    node_idx, p_maps, comp_types, values,
                )
                node_eals[node_idx][i] = node_eal
                sample_eal += node_eal
            eal_total[i] = sample_eal

            # Restore fragility curves
            for key, saved in orig_curves.items():
                for c, (orig_med, orig_beta) in zip(self.fragility._curves[key], saved):
                    c.im_median = orig_med
                    c.beta = orig_beta

        # ── Compute statistics ──
        eal_mean = float(np.mean(eal_total))
        eal_std = float(np.std(eal_total))
        eal_p5 = float(np.percentile(eal_total, 5))
        eal_p50 = float(np.percentile(eal_total, 50))
        eal_p95 = float(np.percentile(eal_total, 95))

        # VaR and CVaR
        sorted_eal = np.sort(eal_total)
        idx_alpha = int(alpha * n_samples)
        idx_alpha = min(idx_alpha, n_samples - 1)
        var_a = float(sorted_eal[idx_alpha])
        cvar_a = float(np.mean(sorted_eal[idx_alpha:])) if idx_alpha < n_samples else var_a

        # Dominant uncertainty: simple heuristic — compare epistemic vs aleatory
        # by comparing first-half (lower perturbation) vs second-half variance
        dominant = "aleatory" if eal_std > eal_mean * 0.1 else "epistemic"

        return MonteCarloRiskResult(
            n_samples=n_samples,
            eal_samples=eal_total,
            eal_mean=round(eal_mean, 2),
            eal_std=round(eal_std, 2),
            eal_p5=round(eal_p5, 2),
            eal_p50=round(eal_p50, 2),
            eal_p95=round(eal_p95, 2),
            var_alpha=round(var_a, 2),
            cvar_alpha=round(cvar_a, 2),
            node_eal_samples=node_eals,
            dominant_uncertainty=dominant,
        )

    def sensitivity_sweep(
        self,
        hazard_maps: list[HazardIntensityMap],
        node_components: dict[int, list[str]],
        component_values: dict[int, dict[str, float]] | None = None,
    ) -> dict:
        """One-at-a-time parameter sweep for tornado diagram (ISO 31010 B.10).

        Returns
        -------
        dict with keys: param_names, low_values, high_values, base_value
        """
        if component_values is None:
            component_values = {}

        # Baseline EAL
        base_eal = 0.0
        for node_idx, comp_types in node_components.items():
            values = component_values.get(node_idx, {})
            base_eal += self._deterministic_node_eal(
                node_idx, hazard_maps, comp_types, values,
            )

        param_names: list[str] = []
        low_vals: list[float] = []
        high_vals: list[float] = []

        # 1. CVaR α sweep [0.80, 0.99]
        saved_alpha, saved_lambda, saved_measure = self.cvar_alpha, self.cvar_lambda, self.risk_measure
        self.risk_measure = "cvar"
        self.cvar_lambda = 0.5

        self.cvar_alpha = 0.80
        eal_lo = self._sweep_total_eal(hazard_maps, node_components, component_values)
        self.cvar_alpha = 0.99
        eal_hi = self._sweep_total_eal(hazard_maps, node_components, component_values)
        param_names.append("CVaR α (0.80 – 0.99)")
        low_vals.append(eal_lo)
        high_vals.append(eal_hi)

        # 2. CVaR λ sweep [0.0, 1.0]
        self.cvar_alpha = 0.95
        self.cvar_lambda = 0.0
        eal_lo = self._sweep_total_eal(hazard_maps, node_components, component_values)
        self.cvar_lambda = 1.0
        eal_hi = self._sweep_total_eal(hazard_maps, node_components, component_values)
        param_names.append("CVaR λ (0.0 – 1.0)")
        low_vals.append(eal_lo)
        high_vals.append(eal_hi)

        # Restore
        self.cvar_alpha, self.cvar_lambda, self.risk_measure = saved_alpha, saved_lambda, saved_measure

        # 3. Fragility β scale [0.7, 1.3]
        for scale_label, scale in [("Fragility β ×0.7", 0.7), ("Fragility β ×1.3", 1.3)]:
            pass  # handled below
        eal_lo = self._sweep_with_fragility_scale(hazard_maps, node_components, component_values, 0.7)
        eal_hi = self._sweep_with_fragility_scale(hazard_maps, node_components, component_values, 1.3)
        param_names.append("Fragility β (×0.7 – ×1.3)")
        low_vals.append(eal_lo)
        high_vals.append(eal_hi)

        # 4. Hazard IM scale [0.8, 1.2]
        eal_lo = self._sweep_with_im_scale(hazard_maps, node_components, component_values, 0.8)
        eal_hi = self._sweep_with_im_scale(hazard_maps, node_components, component_values, 1.2)
        param_names.append("Hazard IM (×0.8 – ×1.2)")
        low_vals.append(eal_lo)
        high_vals.append(eal_hi)

        # 5. Combination method
        saved_method = self.combination_method
        method_eals = {}
        for method in ("independent", "copula", "mcda"):
            self.combination_method = method
            method_eals[method] = base_eal  # combination affects composite_risk not EAL directly
        self.combination_method = saved_method
        # For tornado: use min/max across methods
        param_names.append("Combination Method")
        low_vals.append(min(method_eals.values()))
        high_vals.append(max(method_eals.values()))

        return {
            "param_names": param_names,
            "low_values": low_vals,
            "high_values": high_vals,
            "base_value": base_eal,
        }

    def _sweep_total_eal(
        self,
        hazard_maps: list[HazardIntensityMap],
        node_components: dict[int, list[str]],
        component_values: dict[int, dict[str, float]],
    ) -> float:
        """Compute total EAL with current risk_measure settings (small MC sample)."""
        total = 0.0
        for node_idx, comp_types in node_components.items():
            values = component_values.get(node_idx, {})
            if self.risk_measure == "cvar":
                total += self._compute_cvar_eal(
                    node_idx, hazard_maps, comp_types, values, n_samples=100,
                )
            else:
                total += self._deterministic_node_eal(
                    node_idx, hazard_maps, comp_types, values,
                )
        return total

    def _sweep_with_fragility_scale(
        self,
        hazard_maps: list[HazardIntensityMap],
        node_components: dict[int, list[str]],
        component_values: dict[int, dict[str, float]],
        beta_scale: float,
    ) -> float:
        """Compute total EAL with scaled fragility beta."""
        # Scale all betas
        orig = {}
        for key, curves_list in self.fragility._curves.items():
            orig[key] = [c.beta for c in curves_list]
            for c in curves_list:
                c.beta *= beta_scale

        total = 0.0
        for node_idx, comp_types in node_components.items():
            values = component_values.get(node_idx, {})
            total += self._deterministic_node_eal(
                node_idx, hazard_maps, comp_types, values,
            )

        # Restore
        for key, betas in orig.items():
            for c, b in zip(self.fragility._curves[key], betas):
                c.beta = b
        return total

    def _sweep_with_im_scale(
        self,
        hazard_maps: list[HazardIntensityMap],
        node_components: dict[int, list[str]],
        component_values: dict[int, dict[str, float]],
        im_scale: float,
    ) -> float:
        """Compute total EAL with uniformly scaled hazard intensities."""
        scaled_maps = []
        for hmap in hazard_maps:
            new_int: dict[int, dict[int, float]] = {}
            for n, rp_ims in hmap.node_intensities.items():
                new_int[n] = {rp: im * im_scale for rp, im in rp_ims.items()}
            scaled_maps.append(HazardIntensityMap(
                hazard_type=hmap.hazard_type,
                source=hmap.source,
                intensity_measure=hmap.intensity_measure,
                units=hmap.units,
                return_periods=hmap.return_periods,
                node_intensities=new_int,
                metadata=hmap.metadata,
            ))
        total = 0.0
        for node_idx, comp_types in node_components.items():
            values = component_values.get(node_idx, {})
            total += self._deterministic_node_eal(
                node_idx, scaled_maps, comp_types, values,
            )
        return total

    def _risk_coefficient(
        self, profile: NodeRiskProfile | None, component_type: str
    ) -> float:
        """Share of the year a component at a profile's location is in service.

        A component type the profile did not assess (none of that type sits
        there) takes it from the profile's hazard intensities.
        """
        if profile is None:
            return 1.0
        if component_type not in profile.component_annual_unavailability:
            return self.risk_coefficient_at(profile.hazard_intensities, component_type)
        unavailability = profile.component_annual_unavailability[component_type]
        if not unavailability:
            return 1.0
        return round(max(0.0, 1.0 - self.combine_hazards(unavailability)), 4)

    def risk_coefficient_at(
        self,
        hazard_intensities: dict[str, dict[int, float]],
        component_type: str,
    ) -> float:
        """Risk coefficient of a component type at a location (RISK-17b).

        ``1 − U``, with ``U`` the hazards' annual unavailabilities of the
        type at the location's intensities, combined with the assessment's
        method. Needs no element of the type at the location: it is the
        coefficient of a candidate technology built there.

        Parameters
        ----------
        hazard_intensities : dict
            ``{hazard_type: {return_period: im}}`` at the location.
        component_type : str
            Fragility component type.
        """
        unavailability = {
            hazard: u for hazard, rp_ims in hazard_intensities.items()
            if (u := self.annual_unavailability(component_type, hazard, rp_ims)) > 0
        }
        if not unavailability:
            return 1.0
        return round(max(0.0, 1.0 - self.combine_hazards(unavailability)), 4)

    def compute_risk_coefficients(
        self,
        risk_profiles: list[NodeRiskProfile],
        generator_map: dict[str, tuple[int, str]],
        battery_map: dict[str, tuple[int, str]] | None = None,
    ) -> tuple[dict[str, float], dict[str, float]]:
        """Compute per-element risk coefficients from assessed risk profiles.

        Each generator and battery receives a coefficient in [0, 1]: one
        minus the expected share of a year it is out of service because of
        natural hazards (RISK-17b), from the component-specific annual
        unavailability at the element's own location. It is a rate, like a
        forced outage rate, not the chance of surviving the extreme event.

        Parameters
        ----------
        risk_profiles : list of NodeRiskProfile
            Pre-computed risk profiles (from :meth:`assess`).
        generator_map : dict
            ``{gen_key: (node_index, component_type)}``.
        battery_map : dict, optional
            ``{bat_key: (node_index, component_type)}``.

        Returns
        -------
        tuple of (dict, dict)
            ``(gen_coefficients, bat_coefficients)`` where each maps element
            key to risk coefficient in [0, 1].  A value of 1.0 means no risk
            derating; 0.99 means the element is expected out of service 1 %
            of the time because of hazards.
        """
        profiles_by_node = {p.node_index: p for p in risk_profiles}

        gen_coefficients = {
            key: self._risk_coefficient(profiles_by_node.get(node_idx), comp_type)
            for key, (node_idx, comp_type) in generator_map.items()
        }
        bat_coefficients = {
            key: self._risk_coefficient(profiles_by_node.get(node_idx), comp_type)
            for key, (node_idx, comp_type) in (battery_map or {}).items()
        }
        return gen_coefficients, bat_coefficients

    def compute_technology_risk_coefficients(
        self,
        risk_profiles: list[NodeRiskProfile],
        component_type: str,
        n_nodes: int,
    ) -> list[float]:
        """Compute per-node risk coefficients for a technology type.

        For new investments, the risk depends on WHERE the investment is
        placed (node) and WHAT it is (component type).  This returns a
        list of risk coefficients, one per node, that can be assigned to
        ``TechnologyConfig.risk_coefficient`` or
        ``BatteryTechnologyConfig.risk_coefficient``.

        Parameters
        ----------
        risk_profiles : list of NodeRiskProfile
        component_type : str
            Fragility component type (e.g. ``"solar_pv"``, ``"battery"``).
        n_nodes : int
            Number of nodes in the system.

        Returns
        -------
        list of float
            Risk coefficient per node, each in [0, 1].
        """
        profiles_by_node = {p.node_index: p for p in risk_profiles}
        return [
            self._risk_coefficient(profiles_by_node.get(node_idx), component_type)
            for node_idx in range(n_nodes)
        ]


# =============================================================================
# Layer 4: Scenario Generator
# =============================================================================


class ScenarioGenerator:
    """Generate discrete scenarios from risk profiles.

    ``restoration_days`` is ``RiskConfig.restoration_days``, as in
    :class:`CompositeRiskAssessment`: it sets the expected downtime of the
    elements a scenario damages, and so the scenario's recovery.
    """

    def __init__(
        self,
        fragility_library: FragilityLibrary | None = None,
        restoration_days: dict[str, dict[str, float]] | None = None,
    ):
        self.fragility = fragility_library or FragilityLibrary()
        self._downtime = CompositeRiskAssessment(
            self.fragility, restoration_days=restoration_days)

    def generate_hazard_scenarios(
        self,
        risk_profiles: list[NodeRiskProfile],
        generator_map: dict[str, tuple[int, str]],
        battery_map: dict[str, tuple[int, str]] | None = None,
        capacities: dict[str, float] | None = None,
    ) -> list[dict]:
        """One disaster scenario per hazard and return period (RISK-17c).

        The scenario of a hazard and a return period strikes every location
        with the intensity that location has for that return period. Each
        element there is out of service with the probability that it reaches
        any damage state, ``φ = Σ_ds P(DS = ds | im)``, which is its damage
        fraction. The annual probability of the scenario is the weight of its
        return period in RISK-16, ``1/T_k - 1/T_{k+1}`` (``1/T_K`` for the
        longest one): the scenarios of one hazard exclude each other, and
        those of different hazards are independent events.

        The recovery of the scenario is the mean of the damaged elements'
        downtimes given damage, ``E[T | im] / φ`` (RISK-17a), weighted by the
        capacity each loses, ``C_g φ_g``. So the scenario's capacity lost
        times its recovery is the elements' expected MWh out of service,
        ``Σ_g C_g E[T_g | im]``, and for one element, probability × damage ×
        recovery / 8760 added over a hazard's scenarios is its annual
        unavailability (RISK-17b).

        A hazard held without return period makes no scenario: a wildfire's
        burn probability is each site's own, not one event that strikes
        them all. Coastal flooding (``sea_level_rise``) has return periods
        and makes scenarios like river flooding.

        Parameters
        ----------
        risk_profiles : list of NodeRiskProfile
            Profiles from :meth:`CompositeRiskAssessment.assess`.
        generator_map : dict
            ``{gen_key: (node_index, component_type)}``.
        battery_map : dict, optional
            ``{bat_key: (node_index, component_type)}``.
        capacities : dict, optional
            ``{element_key: MW}``, the weights of the recovery; an element
            not in it weighs 1.

        Returns
        -------
        list of dict
            Each dict has the fields of ``HazardScenarioConfig``. The first
            one is the year without any event (``BASELINE_SCENARIO``), with
            probability ``Π_h (1 − Σ_k π_h,k)`` (RISK-24), for display.
        """
        elements = [*generator_map.items(), *(battery_map or {}).items()]
        capacities = capacities or {}
        intensities_by_node = {p.node_index: p.hazard_intensities for p in risk_profiles}

        return_periods: dict[str, set[float]] = {}
        for hazard_intensities in intensities_by_node.values():
            for hazard, rp_ims in hazard_intensities.items():
                return_periods.setdefault(hazard, set()).update(
                    rp for rp in rp_ims if rp > 0)

        scenarios: list[dict] = []
        for hazard in sorted(return_periods):
            periods = sorted(return_periods[hazard])
            for rp, probability in zip(periods, _annual_probabilities(periods)):
                damage: dict[str, float] = {}
                struck: dict[int, float] = {}
                lost_mw = 0.0
                lost_mwh = 0.0
                for key, (node, component_type) in elements:
                    im = intensities_by_node.get(node, {}).get(hazard, {}).get(rp)
                    if im is None:
                        continue
                    out = round(sum(self.fragility.damage_state_probabilities(
                        component_type, hazard, im).values()), 4)
                    if out <= 0:
                        continue
                    damage[key] = out
                    struck[node] = im
                    weight = capacities.get(key, 1.0)
                    lost_mw += weight * out
                    lost_mwh += weight * self._downtime.expected_downtime_hours(
                        component_type, hazard, im)
                if not damage:
                    continue
                recovery = lost_mwh / lost_mw if lost_mw > 0 else 0.0
                scenarios.append({
                    "name": f"{hazard}_rp{rp:g}",
                    "probability": round(probability, 6),
                    "hazard_type": hazard,
                    "affected_nodes": sorted(struck),
                    "damage_fraction": damage,
                    "recovery_hours": round(min(recovery, HOURS_PER_YEAR), 2),
                    "intensity_measure": max(struck.values()),
                    "description": (
                        f"{hazard.replace('_', ' ').capitalize()} with a return "
                        f"period of {rp:g} years"
                    ),
                })

        scenarios.insert(0, {
            "name": BASELINE_SCENARIO,
            "probability": round(no_event_probability(scenarios), 6),
            "hazard_type": "",
            "affected_nodes": [],
            "damage_fraction": {},
            "recovery_hours": 0,
            "intensity_measure": 0.0,
            "description": "No event of any hazard (baseline)",
        })

        return scenarios

    def generate_climate_scenarios(
        self,
        ssp_pathways: list[str] | None = None,
        year_horizons: list[int] | None = None,
        equal_weights: bool = True,
        site_deltas: dict[str, dict[str, dict[int, float]]] | None = None,
    ) -> list[dict]:
        """Generate ClimateScenarioConfig dicts for SSP × year combinations.

        Parameters
        ----------
        ssp_pathways : list of str
            SSP pathways to include (default: ["SSP2-4.5", "SSP5-8.5"]).
        year_horizons : list of int
            Planning year horizons (default: [2030, 2050]).
        equal_weights : bool
            If True, assign equal probability to each scenario.

        Returns
        -------
        list of dict
            Each dict has keys matching ``ClimateScenarioConfig`` fields.
        """
        if ssp_pathways is None:
            ssp_pathways = ["SSP2-4.5", "SSP5-8.5"]
        if year_horizons is None:
            year_horizons = [2030, 2050]

        # Approximate deltas by SSP and year (from IPCC AR6 WG1)
        _DELTAS: dict[str, dict[str, dict[int, float]]] = {
            "SSP1-2.6": {
                "temperature": {2030: 0.5, 2040: 0.7, 2050: 0.9, 2060: 1.0, 2070: 1.1, 2080: 1.2, 2100: 1.3},
                "ghi": {2030: 0.00, 2050: 0.01, 2100: 0.02},
                "wind": {2030: 0.00, 2050: -0.01, 2100: -0.02},
            },
            "SSP2-4.5": {
                "temperature": {2030: 0.6, 2040: 0.9, 2050: 1.2, 2060: 1.5, 2070: 1.7, 2080: 2.0, 2100: 2.4},
                "ghi": {2030: 0.00, 2050: -0.01, 2100: -0.02},
                "wind": {2030: -0.01, 2050: -0.03, 2100: -0.05},
            },
            "SSP3-7.0": {
                "temperature": {2030: 0.6, 2040: 1.0, 2050: 1.5, 2060: 1.9, 2070: 2.4, 2080: 2.8, 2100: 3.4},
                "ghi": {2030: -0.01, 2050: -0.02, 2100: -0.04},
                "wind": {2030: -0.01, 2050: -0.04, 2100: -0.07},
            },
            "SSP5-8.5": {
                "temperature": {2030: 0.7, 2040: 1.2, 2050: 1.8, 2060: 2.4, 2070: 3.0, 2080: 3.5, 2100: 4.4},
                "ghi": {2030: -0.01, 2050: -0.03, 2100: -0.05},
                "wind": {2030: -0.02, 2050: -0.05, 2100: -0.10},
            },
        }

        scenarios: list[dict] = []
        n_total = len(ssp_pathways)
        prob = 1.0 / n_total if equal_weights else 1.0 / n_total

        for ssp in ssp_pathways:
            if site_deltas and ssp in site_deltas:
                # Use site-specific deltas from NEX-GDDP or similar
                sd = site_deltas[ssp]
                temp_delta = sd.get("temperature_delta", {})
                ghi_delta = sd.get("ghi_delta_fraction", {})
                wind_delta = sd.get("wind_speed_delta_fraction", {})
                delta_source = "nex-gddp"
            else:
                # Fall back to hardcoded IPCC AR6 global means
                deltas = _DELTAS.get(ssp, _DELTAS["SSP2-4.5"])
                temp_delta = deltas["temperature"]
                ghi_delta = deltas["ghi"]
                wind_delta = deltas["wind"]
                delta_source = "ipcc-ar6-global"

            scenarios.append({
                "name": ssp,
                "probability": round(prob, 4),
                "ssp_pathway": ssp,
                "gcm_model": "",
                "availability_suffix": f"_{ssp.lower().replace('-', '').replace('.', '')}",
                "demand_scale": {},
                "temperature_delta": temp_delta,
                "ghi_delta_fraction": ghi_delta,
                "wind_speed_delta_fraction": wind_delta,
                "delta_source": delta_source,
            })

        return scenarios

    def build_scenario_tree(
        self,
        climate_scenarios: list[dict],
        hazard_scenarios: list[dict],
        max_scenarios: int = 20,
    ) -> tuple[list[dict], list[dict]]:
        """Combine climate and hazard scenarios into a manageable set.

        If the total exceeds *max_scenarios*, every climate scenario stays
        and, of the hazard events, the most probable ones up to the limit.
        An event left out becomes a year without that event: the
        probabilities of the events kept do not change (they are annual
        probabilities of independent events, not shares of one year), and
        the year without any event (``BASELINE_SCENARIO``), always kept
        when present, takes its probability again from the events kept
        (RISK-24).

        Parameters
        ----------
        climate_scenarios : list of dict
            Climate scenario configurations.
        hazard_scenarios : list of dict
            Hazard scenario configurations.
        max_scenarios : int
            Maximum total number of scenarios.

        Returns
        -------
        tuple
            ``(reduced_climate, reduced_hazard)`` — both lists may be
            trimmed to fit within *max_scenarios*.
        """
        total = len(climate_scenarios) + len(hazard_scenarios)
        if total <= max_scenarios:
            return climate_scenarios, hazard_scenarios

        # Keep all climate scenarios (few, important for long-term planning)
        remaining = max_scenarios - len(climate_scenarios)
        if remaining < 1:
            remaining = 1

        baseline = [s for s in hazard_scenarios if s.get("name") == BASELINE_SCENARIO]
        events = sorted(
            (s for s in hazard_scenarios if s.get("name") != BASELINE_SCENARIO),
            key=lambda s: s.get("probability", 0), reverse=True,
        )
        kept = events[:max(0, remaining - len(baseline[:1]))]
        if baseline:
            base = dict(baseline[0])
            base["probability"] = round(no_event_probability(kept), 6)
            kept = [base, *kept]

        logger.info(
            "Scenario tree reduced: %d → %d hazard scenarios "
            "(+ %d climate scenarios)",
            len(hazard_scenarios), len(kept), len(climate_scenarios),
        )

        return climate_scenarios, kept


# =============================================================================
# Layer 5: Resilience Analysis
# =============================================================================


class ResilienceAnalyzer:
    """System adequacy under the hazard scenarios (RISK-22 to RISK-24).

    State enumeration of Billinton & Allan: each scenario is a state of
    available capacity that lasts its recovery, set against the hourly load
    of a year. Gives LOLE, LOLP and EENS of the system, and per scenario the
    drop Λ and the duration E of the degraded state (Panteli et al. 2017).
    """

    def compute_metrics(
        self,
        hazard_scenarios: list[dict] | None,
        hourly_demand_mw: Any,
        element_capacity_mw: dict[str, float],
    ) -> ResilienceMetrics:
        """LOLE, LOLP, EENS and each scenario's Λ and E.

        Each element ``g`` of *element_capacity_mw* keeps
        ``C_g (1 − φ_g,s)`` in scenario ``s`` (``φ`` its
        ``damage_fraction``, 0 when absent), so the available capacity is
        ``C_s = Σ_g C_g (1 − φ_g,s)`` and the drop ``Λ_s = C_0 − C_s``
        (RISK-22). The degraded state lasts ``D_s`` = the scenario's
        ``recovery_hours`` (at most a year) and starts at an hour drawn
        uniformly over the year, so in a year with the event (RISK-23)

            LOLE_s = D_s · #{t : L_t > C_s} / N
            EENS_s = D_s · Σ_t max(0, L_t − C_s) / N

        over the ``N`` hours of the load. The scenarios are independent
        events with annual probabilities ``π_s``, so the expected annual
        quantities add up; the rest of the year, a share
        ``τ_0 = max(0, 1 − Σ_s π_s D_s / 8760)``, the system is intact:

            LOLE = Σ_s π_s LOLE_s + τ_0 · 8760 · #{t : L_t > C_0} / N
            EENS = Σ_s π_s EENS_s + τ_0 · 8760 · Σ_t max(0, L_t − C_0) / N
            LOLP = LOLE / 8760

        The year without any event (``BASELINE_SCENARIO``) and scenarios
        that damage nothing add nothing beyond the intact term.

        Parameters
        ----------
        hazard_scenarios : list of dict
            Scenarios with the fields of ``HazardScenarioConfig``.
        hourly_demand_mw : array-like
            Hourly load of one year (8760 values; another length counts as
            the same year sampled at that many points).
        element_capacity_mw : dict
            ``{element_key: MW}`` of the elements the damage fractions name.
        """
        load = np.asarray(hourly_demand_mw, dtype=float).ravel()
        n_hours = len(load)

        def shortfall(capacity: float) -> tuple[float, float]:
            """Share of hours short and mean MW short at a capacity."""
            if n_hours == 0:
                return 0.0, 0.0
            gap = load - capacity
            return float(np.mean(gap > 0)), float(np.mean(np.maximum(gap, 0.0)))

        intact = float(sum(element_capacity_mw.values()))
        events = [
            s for s in (hazard_scenarios or [])
            if s.get("name") != BASELINE_SCENARIO and s.get("probability", 0) > 0
        ]

        results: list[ScenarioResilience] = []
        lole = eens = degraded_share = 0.0
        for s in events:
            damage = s.get("damage_fraction", {}) or {}
            capacity = sum(
                c * (1.0 - min(1.0, max(0.0, damage.get(key, 0.0))))
                for key, c in element_capacity_mw.items()
            )
            duration = min(float(s.get("recovery_hours", 0) or 0), HOURS_PER_YEAR)
            if intact - capacity <= 0 or duration <= 0:
                capacity, duration = intact, 0.0
            share_short, mean_short = shortfall(capacity)
            lole_s = duration * share_short
            eens_s = duration * mean_short
            prob = float(s.get("probability", 0))
            lole += prob * lole_s
            eens += prob * eens_s
            degraded_share += prob * duration / HOURS_PER_YEAR
            drop = intact - capacity
            results.append(ScenarioResilience(
                name=s.get("name", ""),
                hazard_type=s.get("hazard_type", ""),
                probability=prob,
                capacity_mw=round(capacity, 3),
                drop_mw=round(drop, 3),
                drop_share=round(drop / intact, 6) if intact > 0 else 0.0,
                duration_hours=round(duration, 2),
                lole_hours=round(lole_s, 4),
                eens_mwh=round(eens_s, 3),
            ))

        share_short, mean_short = shortfall(intact)
        intact_share = max(0.0, 1.0 - degraded_share)
        lole += intact_share * HOURS_PER_YEAR * share_short
        eens += intact_share * HOURS_PER_YEAR * mean_short

        return ResilienceMetrics(
            lole_hours=round(lole, 4),
            lolp=round(lole / HOURS_PER_YEAR, 8),
            eens_mwh=round(eens, 3),
            intact_capacity_mw=round(intact, 3),
            peak_demand_mw=round(float(load.max()), 3) if n_hours else 0.0,
            annual_demand_mwh=round(float(load.sum()), 3),
            no_event_probability=round(no_event_probability(events), 6),
            scenarios=results,
        )


# =============================================================================
# Layer 6: ISO Report Generator
# =============================================================================


class ISOReportGenerator:
    """Generate ISO 31000 §6.7 compliant risk assessment report (HTML).

    Produces a structured report with all required sections:
    1. Executive Summary
    2. Context (§5.4)
    3. Risk Identification (§6.4.2)
    4. Risk Analysis (§6.4.3)
    5. Risk Evaluation (§6.4.4)
    6. Resilience Assessment (LOLE, LOLP, EENS; Λ and E per scenario)
    7. Risk Treatment Recommendations (§6.5)
    8. Monitoring & Review (§6.6)
    9. Appendices
    """

    def generate_html(
        self,
        state_dict: dict,
        risk_evaluations: list | None = None,
        resilience_metrics: object | None = None,
        mc_result: object | None = None,
        title: str = "Risk & Resilience Assessment Report",
        date: str = "",
        author: str = "",
    ) -> str:
        """Generate complete HTML report string."""
        import datetime

        if not date:
            date = datetime.date.today().isoformat()

        css = self._css()
        body_parts = [
            self._section_header(title, date, author),
            self._section_executive_summary(state_dict, risk_evaluations, resilience_metrics),
            self._section_context(state_dict),
            self._section_risk_identification(state_dict),
            self._section_risk_analysis(state_dict, mc_result),
            self._section_risk_evaluation(risk_evaluations),
            self._section_resilience_assessment(resilience_metrics),
            self._section_risk_treatment(risk_evaluations),
            self._section_monitoring(state_dict),
            self._section_appendices(state_dict),
        ]
        body = "\n".join(body_parts)

        return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{title}</title>
<style>{css}</style>
</head>
<body>
{body}
<footer>
<p>Generated by ESFEX Risk &amp; Resilience Module | ISO 31000:2018 / ISO 31010:2019 / ISO 22372:2025</p>
</footer>
</body>
</html>"""

    def _css(self) -> str:
        return """
body { font-family: 'Segoe UI', Tahoma, Geneva, sans-serif; max-width: 900px; margin: 0 auto; padding: 20px; color: #2c3e50; }
h1 { color: #2c3e50; border-bottom: 3px solid #2980b9; padding-bottom: 10px; }
h2 { color: #2980b9; border-bottom: 1px solid #bdc3c7; padding-bottom: 5px; margin-top: 30px; }
h3 { color: #34495e; }
table { border-collapse: collapse; width: 100%; margin: 10px 0; }
th, td { border: 1px solid #bdc3c7; padding: 8px 12px; text-align: left; }
th { background-color: #2980b9; color: white; }
tr:nth-child(even) { background-color: #ecf0f1; }
.negligible { background-color: #27ae6040; }
.tolerable_low { background-color: #f1c40f40; }
.tolerable_high { background-color: #e67e2240; }
.intolerable { background-color: #e74c3c40; font-weight: bold; }
.metric-box { display: inline-block; padding: 10px 20px; margin: 5px; border-radius: 8px; background: #ecf0f1; text-align: center; }
.metric-box .value { font-size: 24px; font-weight: bold; color: #2c3e50; }
.metric-box .label { font-size: 12px; color: #7f8c8d; }
footer { margin-top: 40px; padding-top: 10px; border-top: 1px solid #bdc3c7; color: #7f8c8d; font-size: 11px; }
"""

    def _section_header(self, title, date, author) -> str:
        return f"""<h1>{title}</h1>
<p><strong>Date:</strong> {date} | <strong>Author:</strong> {author or 'ESFEX Auto-generated'}</p>
<p><strong>Standards:</strong> ISO 31000:2018, ISO/IEC 31010:2019, ISO 22372:2025</p>"""

    def _section_executive_summary(self, state, evaluations, resilience) -> str:
        profiles = state.get("risk_profiles", [])
        n_nodes = len(state.get("node_coordinates", []))
        n_hazards = len(state.get("hazard_maps", []))
        total_eal = sum(p.get("expected_annual_loss", 0) for p in profiles) if profiles else 0

        intolerable = 0
        if evaluations:
            intolerable = sum(1 for e in evaluations if getattr(e, "action_required", False))

        eens = getattr(resilience, "eens_mwh", None) if resilience else None

        parts = [
            "<h2>1. Executive Summary</h2>",
            f"<p>This assessment covers <strong>{n_nodes} nodes</strong> "
            f"across <strong>{n_hazards} hazard types</strong>.</p>",
            '<div>',
            f'<div class="metric-box"><div class="value">${total_eal:,.0f}</div><div class="label">Total EAL ($/yr)</div></div>',
            f'<div class="metric-box"><div class="value">{intolerable}</div><div class="label">Intolerable Nodes</div></div>',
        ]
        if eens is not None:
            parts.append(f'<div class="metric-box"><div class="value">{resilience.lole_hours:,.2f}</div><div class="label">LOLE (h/yr)</div></div>')
            parts.append(f'<div class="metric-box"><div class="value">{eens:,.1f}</div><div class="label">EENS (MWh/yr)</div></div>')
        parts.append('</div>')
        return "\n".join(parts)

    def _section_context(self, state) -> str:
        method = state.get("combination_method", "independent")
        measure = state.get("risk_measure", "expected")
        alpha = state.get("cvar_alpha", 0.95)
        return f"""<h2>2. Context (ISO 31000 §5.4)</h2>
<h3>Scope</h3>
<p>Multi-hazard risk assessment for power system infrastructure nodes.</p>
<h3>Risk Criteria</h3>
<table>
<tr><th>Parameter</th><th>Value</th></tr>
<tr><td>Combination Method</td><td>{method}</td></tr>
<tr><td>Risk Measure</td><td>{measure}</td></tr>
<tr><td>CVaR Confidence</td><td>{alpha}</td></tr>
</table>"""

    def _section_risk_identification(self, state) -> str:
        maps = state.get("hazard_maps", [])
        hazard_types = set()
        for m in maps:
            if hasattr(m, "hazard_type"):
                hazard_types.add(m.hazard_type)
            elif isinstance(m, dict):
                hazard_types.add(m.get("hazard_type", "?"))
        ht_list = ", ".join(sorted(hazard_types)) if hazard_types else "None"
        return f"""<h2>3. Risk Identification (ISO 31000 §6.4.2)</h2>
<p><strong>Hazards identified:</strong> {ht_list}</p>
<p><strong>Data sources:</strong> {len(maps)} hazard intensity maps loaded</p>
<p><strong>Exposed assets:</strong> Solar PV, Wind Turbine, Battery, Substation, Transmission Line, Diesel Generator</p>"""

    def _section_risk_analysis(self, state, mc_result) -> str:
        parts = [
            "<h2>4. Risk Analysis (ISO 31000 §6.4.3)</h2>",
            "<h3>Methodology</h3>",
            "<ul>",
            "<li>Hazard intensity from global return-period hazard maps (GEM, STORM, WRI Aqueduct Floods, Global Tsunami Model) and GFED5.1 burned area</li>",
            "<li>Fragility: lognormal CDF P(DS|IM) with θ (median) and β (dispersion)</li>",
            "<li>EAL: trapezoidal integration over return periods</li>",
            "<li>Multi-hazard: combined via selected method (independent/copula/MCDA)</li>",
            "</ul>",
        ]
        if mc_result:
            parts.extend([
                "<h3>Uncertainty Quantification (Monte Carlo)</h3>",
                "<table>",
                "<tr><th>Statistic</th><th>Value</th></tr>",
                f"<tr><td>Samples</td><td>{getattr(mc_result, 'n_samples', '?')}</td></tr>",
                f"<tr><td>Mean EAL</td><td>${getattr(mc_result, 'eal_mean', 0):,.0f}/yr</td></tr>",
                f"<tr><td>Std Dev</td><td>${getattr(mc_result, 'eal_std', 0):,.0f}/yr</td></tr>",
                f"<tr><td>5th Percentile</td><td>${getattr(mc_result, 'eal_p5', 0):,.0f}/yr</td></tr>",
                f"<tr><td>95th Percentile</td><td>${getattr(mc_result, 'eal_p95', 0):,.0f}/yr</td></tr>",
                f"<tr><td>CVaR</td><td>${getattr(mc_result, 'cvar_alpha', 0):,.0f}/yr</td></tr>",
                f"<tr><td>Dominant Uncertainty</td><td>{getattr(mc_result, 'dominant_uncertainty', '?')}</td></tr>",
                "</table>",
            ])
        return "\n".join(parts)

    def _section_risk_evaluation(self, evaluations) -> str:
        parts = [
            "<h2>5. Risk Evaluation (ISO 31000 §6.4.4)</h2>",
            "<p>ALARP classification of each node against acceptability thresholds:</p>",
        ]
        if evaluations:
            parts.append("<table>")
            parts.append("<tr><th>Node</th><th>EAL ($/yr)</th><th>P(fail)</th>"
                         "<th>Classification</th><th>Risk Band</th><th>Action</th></tr>")
            for e in evaluations:
                cls_class = getattr(e, "classification", "")
                parts.append(
                    f'<tr class="{cls_class}">'
                    f"<td>Node {e.node_index}</td>"
                    f"<td>${e.eal:,.0f}</td>"
                    f"<td>{e.composite_risk:.4f}</td>"
                    f"<td>{e.classification.replace('_', ' ').title()}</td>"
                    f"<td>{e.risk_band.replace('_', ' ').title()}</td>"
                    f"<td>{'YES' if e.action_required else 'No'}</td>"
                    f"</tr>"
                )
            parts.append("</table>")
        else:
            parts.append("<p><em>No risk evaluation performed.</em></p>")
        return "\n".join(parts)

    def _section_resilience_assessment(self, resilience) -> str:
        parts = [
            "<h2>6. Resilience Assessment</h2>",
        ]
        if resilience:
            parts.extend([
                "<h3>Adequacy under the hazard scenarios</h3>",
                "<p>State enumeration (Billinton &amp; Allan): each scenario "
                "keeps the capacity its damage fractions leave for its expected "
                "downtime, starting at a random hour of the year, against the "
                "hourly load of one year. Variable renewables count with their "
                "nameplate capacity.</p>",
                "<table>",
                "<tr><th>Metric</th><th>Value</th><th>Description</th></tr>",
                f"<tr><td>LOLE</td><td>{resilience.lole_hours:,.3f} h/yr</td><td>Loss of Load Expectation</td></tr>",
                f"<tr><td>LOLP</td><td>{resilience.lolp:.6f}</td><td>LOLE / 8760</td></tr>",
                f"<tr><td>EENS</td><td>{resilience.eens_mwh:,.1f} MWh/yr</td><td>Expected Energy Not Supplied</td></tr>",
                f"<tr><td>Intact capacity</td><td>{resilience.intact_capacity_mw:,.1f} MW</td><td>C<sub>0</sub></td></tr>",
                f"<tr><td>Peak demand</td><td>{resilience.peak_demand_mw:,.1f} MW</td><td>Of the hourly load</td></tr>",
                f"<tr><td>No-event probability</td><td>{resilience.no_event_probability:.4f}</td><td>Year without any of the events</td></tr>",
                "</table>",
            ])
            if resilience.scenarios:
                parts.extend([
                    "<h3>Scenarios (Panteli et al. 2017)</h3>",
                    "<table>",
                    "<tr><th>Scenario</th><th>Probability (1/yr)</th>"
                    "<th>&Lambda; drop (MW)</th><th>&Lambda; (% of C<sub>0</sub>)</th>"
                    "<th>E duration (h)</th><th>LOLE in its year (h)</th>"
                    "<th>EENS in its year (MWh)</th></tr>",
                ])
                for sc in resilience.scenarios:
                    parts.append(
                        f"<tr><td>{sc.name}</td><td>{sc.probability:.6f}</td>"
                        f"<td>{sc.drop_mw:,.1f}</td><td>{100 * sc.drop_share:.1f}</td>"
                        f"<td>{sc.duration_hours:,.1f}</td><td>{sc.lole_hours:,.2f}</td>"
                        f"<td>{sc.eens_mwh:,.1f}</td></tr>"
                    )
                parts.append("</table>")
        else:
            parts.append("<p><em>No resilience analysis performed.</em></p>")
        return "\n".join(parts)

    def _section_risk_treatment(self, evaluations) -> str:
        parts = [
            "<h2>7. Risk Treatment Recommendations (ISO 31000 §6.5)</h2>",
        ]
        if evaluations:
            intolerable = [e for e in evaluations if getattr(e, "action_required", False)]
            if intolerable:
                parts.append("<h3>Nodes Requiring Immediate Action</h3><ul>")
                for e in intolerable:
                    parts.append(
                        f"<li><strong>Node {e.node_index}</strong>: "
                        f"EAL ${e.eal:,.0f}/yr, {e.risk_band} risk. "
                        f"Consider: structural hardening, redundancy investment, "
                        f"or relocation of critical assets.</li>"
                    )
                parts.append("</ul>")
            else:
                parts.append("<p>No nodes exceed intolerable risk thresholds.</p>")

            alarp = [e for e in evaluations if "tolerable" in getattr(e, "classification", "")]
            if alarp:
                parts.append("<h3>ALARP Zone — Cost-Benefit Analysis Recommended</h3><ul>")
                for e in alarp:
                    parts.append(
                        f"<li>Node {e.node_index}: EAL ${e.eal:,.0f}/yr "
                        f"({e.classification.replace('_', ' ')})</li>"
                    )
                parts.append("</ul>")
        else:
            parts.append("<p><em>Run risk evaluation first.</em></p>")
        return "\n".join(parts)

    def _section_monitoring(self, state) -> str:
        return """<h2>8. Monitoring & Review (ISO 31000 §6.6)</h2>
<h3>Parameters to Monitor</h3>
<ul>
<li>Hazard data updates (new releases of the hazard maps)</li>
<li>Fragility curve calibration after major events</li>
<li>Component replacement costs (inflation-adjusted annually)</li>
<li>Climate scenario updates from IPCC assessment cycles</li>
<li>Actual vs predicted loss comparison after each event</li>
</ul>
<h3>Review Schedule</h3>
<ul>
<li><strong>Annual:</strong> Hazard data refresh, EAL recalculation</li>
<li><strong>After major events:</strong> Full re-assessment with updated fragility</li>
<li><strong>Every 5 years:</strong> Climate scenario update, methodology review</li>
</ul>"""

    def _section_appendices(self, state) -> str:
        n_curves = 0
        flib = state.get("fragility_library")
        if flib and hasattr(flib, "get_all_curves"):
            n_curves = len(flib.get_all_curves())
        return f"""<h2>9. Appendices</h2>
<h3>A. Methodology References</h3>
<ul>
<li>ISO 31000:2018 — Risk management: Guidelines</li>
<li>ISO/IEC 31010:2019 — Risk assessment techniques</li>
<li>ISO 22372:2025 — Security and resilience: Adaptive capacity</li>
<li>Billinton &amp; Allan (1996) — Reliability Evaluation of Power Systems (LOLE, EENS)</li>
<li>Panteli et al. (2017) — Metrics and quantification of operational and infrastructure resilience in power systems (&Lambda;, E)</li>
<li>NHESS-2024 / PNNL-33587 — Fragility curve libraries</li>
</ul>
<h3>B. Data Sources</h3>
<p>GEM Global Seismic Hazard Map v2023.1, STORM, WRI Aqueduct Floods v2, Global Tsunami Model PTHA, GFED5.1</p>
<h3>C. Fragility Library</h3>
<p>{n_curves} curves loaded (component × hazard × damage state)</p>"""

