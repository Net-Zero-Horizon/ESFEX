"""The Grid Builder's demand step without its widget.

Country detection, the World Bank and ERA5 inputs, the forecast, the split of
each node's demand among its buses and the apply. ``GridMappingDemandStep``
reads its controls into :class:`DemandSettings` and calls these functions; the
API (``esfex.api.grid``) and the CLI (``esfex grid demand``) call them too.
No function here touches a widget or needs a Qt event loop.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import numpy as np

logger = logging.getLogger(__name__)

_HEADERS = {"User-Agent": "ESFEX-Grid/1.0"}

# World Bank indicators the forecast's macro data reads
WB_INDICATORS = {
    "gdp_per_capita": "NY.GDP.PCAP.CD",
    "population": "SP.POP.TOTL",
    "urbanization_pct": "SP.URB.TOTL.IN.ZS",
    "electricity_access": "EG.ELC.ACCS.ZS",
    "electric_consumption_kwh_capita": "EG.USE.ELEC.KH.PC",
}

# Last year of the ERA5 archive the weather year is clamped to
ERA5_LAST_YEAR = 2025


@dataclass
class DemandSettings:
    """The forecast settings of the demand step (its controls' defaults)."""

    base_year: int = 2025
    horizon: int = 25
    # 0 = estimated by the model; otherwise the base year's national energy
    national_gwh: float = 0.0
    elasticity: float = 0.80
    efficiency: float = 0.005
    engine: str = "auto"            # auto | xgboost | archetype
    ssp: str = "SSP2"

    @property
    def weather_year(self) -> int:
        """The year of ERA5 temperature the forecast uses."""
        return min(self.base_year - 1, ERA5_LAST_YEAR)


# ── Country ────────────────────────────────────────────────────────────


def detect_country(bounds, points=None, online: bool = True) -> list[dict]:
    """The countries of a region, as ``{"iso2", "iso3", "name"}`` dicts.

    Tests *points* (the nodes' centroids; a sample of *bounds* without them)
    against the bundled country polygons, so a region spanning several
    countries gives all of them and a territory (Puerto Rico) is not folded
    into its sovereign state. Nominatim is asked about the centre of *bounds*
    only when the offline lookup finds nothing, and *online*.
    """
    from esfex.visualization.workflows.country_detection import (
        _iso2_to_iso3,
        detect_countries,
        sample_bbox,
    )

    pts = [p for p in (points or []) if p[0] or p[1]] or sample_bbox(bounds, n=8)
    countries = detect_countries(pts)
    if countries or not online:
        return countries
    import requests
    south, west, north, east = bounds
    resp = requests.get(
        "https://nominatim.openstreetmap.org/reverse",
        params={"lat": (south + north) / 2.0, "lon": (west + east) / 2.0,
                "format": "json", "zoom": 3, "accept-language": "en"},
        headers=_HEADERS, timeout=10,
    )
    addr = resp.json().get("address", {})
    cc = addr.get("country_code", "").upper()
    if not cc:
        return []
    return [{"iso2": cc, "iso3": _iso2_to_iso3(cc), "name": addr.get("country", cc)}]


# ── Inputs ─────────────────────────────────────────────────────────────


def fetch_world_bank(iso2: str, retries: int = 3, timeout: float = 30.0) -> dict:
    """The latest value (2015-2025) of each of ``WB_INDICATORS`` for a country.

    An indicator the API does not answer after *retries* attempts is left out
    (with a warning): the forecast then uses its default for it.
    """
    import requests

    wb: dict = {}
    for key, code in WB_INDICATORS.items():
        url = (f"https://api.worldbank.org/v2/country/{iso2}/indicator/{code}"
               "?format=json&per_page=10&date=2015:2025")
        # The World Bank API is often slow to respond; a single 15 s attempt
        # timed out routinely
        for attempt in range(retries):
            try:
                payload = requests.get(url, headers=_HEADERS, timeout=timeout).json()
                if isinstance(payload, list) and len(payload) >= 2 and payload[1]:
                    for entry in payload[1]:
                        if entry.get("value") is not None:
                            wb[key] = entry["value"]
                            break
                break  # a valid (possibly empty) answer
            except Exception as exc:
                if attempt < retries - 1:
                    time.sleep(2 * (attempt + 1))
                    continue
                logger.warning("World Bank fetch failed for %s (indicator %s) "
                               "after %d attempts: %s", key, code, retries, exc)
    return wb


def fetch_era5_temperature(bounds, year: int, timeout: float = 30.0) -> dict:
    """ERA5 hourly 2 m temperature (UTC) of *year* at the centre of *bounds*,
    from Open-Meteo: ``{"temperature_utc", "lat", "lon", "year"}``."""
    import requests

    south, west, north, east = bounds
    lat = (south + north) / 2.0
    lon = (west + east) / 2.0
    url = ("https://archive-api.open-meteo.com/v1/archive"
           f"?latitude={lat}&longitude={lon}"
           f"&start_date={year}-01-01&end_date={year}-12-31"
           "&hourly=temperature_2m&timezone=UTC")
    data = requests.get(url, timeout=timeout).json()
    return {"temperature_utc": data.get("hourly", {}).get("temperature_2m", []),
            "lat": lat, "lon": lon, "year": year}


# ── Forecast ───────────────────────────────────────────────────────────


def forecast_inputs(state, nodes, bounds, polygon, country: dict, wb: dict,
                    era5: dict, settings: DemandSettings,
                    single_node: bool = False):
    """``(config, proxy, macro, meteo)`` of ``DemandProfileBuilder.build``.

    *nodes* are the nodes forecast (all of the system's, or the one of a
    single-node forecast, *single_node*); *bounds* and *polygon* the study
    region, which clips the density model's cells to the country.
    """
    from esfex.visualization.workflows.demand_estimation_analysis import (
        DemandEstimationConfig,
        MacroData,
        ProxyData,
        meteo_from_utc_temperature,
    )

    n = len(nodes)
    iso3 = country.get("iso3", "")
    cfg = DemandEstimationConfig(
        base_year=settings.base_year,
        simulation_years=settings.horizon,
        num_nodes=n,
        national_demand_gwh=settings.national_gwh,
        demand_gdp_elasticity=settings.elasticity,
        efficiency_improvement=settings.efficiency,
        ml_engine=settings.engine,
        force_archetype=(settings.engine == "archetype"),
        # GDP trajectory follows the gridded SSP rasters (not a fixed rate)
        ssp_scenario=settings.ssp,
    )
    # Demand goes to the nearest point where the network delivers it, and a
    # node takes what its delivery points take: a node without a bus takes
    # nothing (it would stay unserved). Before the network is built, and for
    # a single node, each node's centre is its delivery point.
    position = {getattr(nd, "index", i): i for i, nd in enumerate(nodes)}
    anchors = []
    if not single_node:
        from esfex.visualization.workflows.grid_mapping_quality import demand_anchors
        anchors = [(la, lo, position[ni]) for la, lo, ni in demand_anchors(state)
                   if ni in position]
    proxy = ProxyData(
        building_weights=[1.0 / n] * n,
        population_weights=[1.0 / n] * n,
        nightlight_weights=[1.0 / n] * n,
        landuse_weights=[1.0 / n] * n,
        node_residential_fraction=[0.40] * n,
        node_commercial_fraction=[0.35] * n,
        node_industrial_fraction=[0.25] * n,
        node_lats=[nd.centroid_lat for nd in nodes],
        node_lons=[nd.centroid_lng for nd in nodes],
        node_names=[nd.name for nd in nodes],
        bounds=bounds,
        area_polygon=polygon or [],
        anchor_lats=[a[0] for a in anchors],
        anchor_lons=[a[1] for a in anchors],
        anchor_nodes=[a[2] for a in anchors],
    )
    macro = MacroData(
        country_iso=iso3,
        country_name=country.get("name", iso3),
        gdp_per_capita=wb.get("gdp_per_capita", 5000.0),
        population=wb.get("population", 1_000_000.0),
        urbanization_pct=wb.get("urbanization_pct", 50.0),
        electricity_access_pct=wb.get("electricity_access", 95.0),
        electric_consumption_kwh_capita=wb.get("electric_consumption_kwh_capita", 2000.0),
    )
    # Per-year SSP growth rates make the trajectory non-linear; without them
    # the density engine sees a flat population
    try:
        from esfex.models.demand_projection import _ssp_growth_rates
        macro.gdp_growth_by_year = _ssp_growth_rates(settings.ssp, "gdp")
        macro.pop_growth_by_year = _ssp_growth_rates(settings.ssp, "pop")
    except Exception as exc:  # bundled multipliers should always resolve
        logger.warning("SSP growth-rate wiring failed (%s); "
                       "trajectory falls back to scalar rates.", exc)
    # ERA5 is in UTC; the demand models' hours are each node's local time
    meteo = meteo_from_utc_temperature(
        era5.get("temperature_utc", []), era5.get("year", 2024),
        era5.get("lat", 0.0), era5.get("lon", 0.0),
        proxy.node_lats, proxy.node_lons,
    )
    return cfg, proxy, macro, meteo


def run_forecast(state, nodes, bounds, polygon, country: dict, wb: dict,
                 era5: dict, settings: DemandSettings, single_node: bool = False,
                 progress: Optional[Callable[[float, str], None]] = None):
    """The demand forecast of *nodes* (a ``DemandEstimationResult``)."""
    from esfex.visualization.workflows.demand_estimation_analysis import (
        DemandProfileBuilder,
    )

    cfg, proxy, macro, meteo = forecast_inputs(
        state, nodes, bounds, polygon, country, wb, era5, settings, single_node)
    return DemandProfileBuilder(cfg).build(proxy, macro, meteo,
                                           progress_callback=progress)


def density_model_missing(result) -> Optional[tuple[str, str]]:
    """What a forecast lacks for want of data: ``("model", path)`` when the
    density model was not found (no spatial cells, a trend instead of the
    model's pattern), ``("download", file)`` when a population or GDP raster
    could not be downloaded; ``None`` otherwise."""
    if result is None:
        return None
    warnings = [str(w) for w in getattr(result, "warnings", []) or []]
    if not getattr(result, "cell_annual_mwh", None) and any(
            w.startswith("Density model not found") for w in warnings):
        from esfex.paths import BUNDLED_MODELS_DIR
        return ("model", str(BUNDLED_MODELS_DIR))
    failed = [w.split(": ", 1)[1] for w in warnings
              if w.startswith("Data download failed: ")]
    if failed:
        return ("download", failed[0])
    return None


# ── Distribution among buses ───────────────────────────────────────────


def distribution_buses(state, node_index, sets=None):
    """The buses one node's demand is split among: the delivery bus of each
    of its substations (``delivery_buses``, whose *sets* this is), those of
    a fragment without a plant left out while the node has another. The role
    a bus has is no guide, since it follows from the demand put on it; only
    one the user picked in the bus form counts."""
    from esfex.visualization.workflows.grid_mapping_quality import delivery_buses

    return delivery_buses(
        state, [b for b in state.buses.values() if b.parent_node == node_index], sets,
        served=True)


def spatial_assignments(state, nodes, result):
    """Each node's demand split among its buses by the forecast's spatial
    demand: ``(assignments, multi_bus_nodes, single_bus_nodes)``, or ``None``
    when the forecast has no spatial cells (no density model).

    Each of the node's demand points (its parts of the forecast's cells,
    at the centre of their people) goes to the nearest of the node's
    substations, on the bus that delivers for it (``distribution_buses``): in
    a reduced node, the bus that took the substation in
    (``bus_delivery_points``). It is the rule the forecast gave the node its
    demand by, so each substation takes the demand of the places nearest to
    it, reduced or not.
    The node's other buses get a zero share, so its shares still sum to 1.
    An assignment is
    ``{"node_name", "bus_id", "bus_name", "building_count" (MWh/yr served),
    "old_fraction", "new_fraction"}``.
    """
    from esfex.visualization.workflows.grid_mapping_quality import _delivery_sets

    cells = getattr(result, "cell_annual_mwh", None) if result is not None else None
    if not cells:
        return None
    clat = np.asarray(result.cell_lats, dtype=float)
    clon = np.asarray(result.cell_lons, dtype=float)
    cann = np.asarray(result.cell_annual_mwh, dtype=float)
    # A degraded forecast can leave NaN/negative cell demand
    cann[~np.isfinite(cann) | (cann < 0)] = 0.0

    # Each demand point belongs to the node the forecast gave it to (keeping
    # the per-node totals); a result without that list falls back to the
    # nearest node
    owner = getattr(result, "cell_nodes", None)
    if owner is not None and len(owner) == len(clat) and all(
            0 <= int(o) < len(nodes) for o in owner):
        cell_node = np.asarray(owner, dtype=int)
    else:
        nlat = np.array([nd.centroid_lat for nd in nodes], dtype=float)
        nlon = np.array([nd.centroid_lng for nd in nodes], dtype=float)
        mlng0 = 111.320 * math.cos(math.radians(float(np.mean(clat))))
        cx, cy = clon * mlng0, clat * 110.540
        nx, ny = nlon * mlng0, nlat * 110.540
        cell_node = np.array([int(np.argmin((nx - cx[i]) ** 2 + (ny - cy[i]) ** 2))
                              for i in range(len(clat))])

    out: list[dict] = []
    n_multi = n_single = 0
    sets = _delivery_sets(state)
    points = sets[4]
    for ni, nd in enumerate(nodes):
        bs = distribution_buses(state, nd.index, sets)
        if not bs:
            continue
        keep = {b.bus_id for b in bs}
        for b in state.buses.values():
            if b.parent_node == nd.index and b.bus_id not in keep:
                out.append({"node_name": nd.name, "bus_id": b.bus_id,
                            "bus_name": b.name, "building_count": 0,
                            "old_fraction": b.demand_fraction, "new_fraction": 0.0})
        sel = np.where(cell_node == ni)[0]
        if len(bs) < 2:
            # Nothing to split, but the 1.0 share is still emitted: without it
            # a fully reduced grid (one bus per node) would get no demand
            b = bs[0]
            node_mwh = float(np.sum(cann[sel])) if sel.size else 0.0
            out.append({"node_name": nd.name, "bus_id": b.bus_id, "bus_name": b.name,
                        "building_count": int(round(node_mwh)),
                        "old_fraction": b.demand_fraction, "new_fraction": 1.0})
            n_single += 1
            continue
        n_multi += 1
        if sel.size:
            mlng = math.cos(math.radians(float(np.mean(clat[sel]))))
            sites: dict[tuple[float, float], list[int]] = {}
            for j, b in enumerate(bs):
                for at in points.get(b.bus_id) or [(b.latitude, b.longitude)]:
                    sites.setdefault(at, []).append(j)
            slat, slon = np.array(list(sites), dtype=float).T
            d2 = ((clon[sel][:, None] - slon[None, :]) * mlng) ** 2 \
                + (clat[sel][:, None] - slat[None, :]) ** 2
            taken = np.bincount(np.argmin(d2, axis=1), weights=cann[sel],
                                minlength=len(sites))
            # Buses at one position (the sides of a converter in a reduced
            # node) cannot be told apart by distance: they share what the
            # position takes as they shared the node's demand before
            served = np.zeros(len(bs))
            for js, mwh in zip(sites.values(), taken):
                prior = np.array([float(bs[j].demand_fraction or 0.0) for j in js])
                served[js] += mwh * (prior / prior.sum() if prior.sum() > 0
                                     else np.full(len(js), 1.0 / len(js)))
            tot = float(np.sum(served))
        else:
            served, tot = None, 0.0
        for j, b in enumerate(bs):
            d = float(served[j]) if served is not None else 0.0
            out.append({"node_name": nd.name, "bus_id": b.bus_id, "bus_name": b.name,
                        "building_count": int(round(d)),
                        "old_fraction": b.demand_fraction,
                        "new_fraction": (d / tot) if tot > 0 else (1.0 / len(bs))})
    return out, n_multi, n_single


# ── Apply ──────────────────────────────────────────────────────────────


def write_forecast_demand_csvs(nodes, result, out_dir: Path,
                               model_clock=None,
                               start_year: Optional[int] = None,
                               system: str = "") -> int:
    """Persist a demand forecast onto the model's nodes.

    :func:`forecast_node_demands` followed by storing each node's
    :class:`GuiNodeDemand`; see there. Returns the number of nodes that
    received demand.
    """
    demands = forecast_node_demands(nodes, result, out_dir, model_clock,
                                    start_year, system=system)
    for i, demand in demands:
        nodes[i].demand = demand
    return len(demands)


def forecast_node_demands(nodes, result, out_dir: Path, model_clock=None,
                          start_year: Optional[int] = None, progress=None,
                          cancelled=None, system: str = "") -> list:
    """Each node's demand of a forecast, written to CSV; the nodes untouched.

    Writes each node's hourly series (the full multi-year forecast when
    available, otherwise the single representative year — the same choice the
    standalone demand wizard's export makes) to ``out_dir/demand_<node>.csv``,
    or ``out_dir/demand_<system>_<node>.csv`` when *system* (the name of the
    nodes' system) is given: the systems of a project share ``out_dir``, and
    two systems with a node of the same name ("Node 18") would write the same
    file, the second replacing the first's demand. It
    stores a full :class:`GuiNodeDemand` (``csv_path`` + ``data`` + stats)
    on the node. That is what lets the serializer emit the system's
    ``demand_paths`` and the runner load per-node demand. Returns the number of
    nodes that received demand. The series stays in memory even if a file write
    fails.

    The forecast is in each node's local civil time (its hour of day, weekday
    and holidays are local calendar features). With *model_clock* (a
    :class:`~esfex.utils.model_clock.ModelClock`) every node's series is moved
    from its own time zone (from its centroid, DST-aware) onto that clock;
    *start_year* (default: the forecast's base year) is the calendar year of
    the first 8760 h.

    Returns ``[(node index, GuiNodeDemand)]``. It touches no model state, so
    it can run off the GUI thread: *progress* ``(done, total)`` is called
    after each node, and a true *cancelled* ``()`` stops it, returning what
    was done so far.
    """
    from esfex.utils.paths import file_name_part
    from esfex.visualization.data.gui_model import GuiNodeDemand

    tag = file_name_part(system)

    series = getattr(result, "demand_multi_year", None)
    if series is None:
        series = getattr(result, "demand", None)
    if series is None:
        return []

    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass

    if model_clock is not None:
        series = _forecast_on_model_clock(series, nodes, model_clock, result,
                                          start_year)
    peak_list = list(getattr(result, "peak_mw", []) or [])
    ncols = series.shape[1] if series.ndim > 1 else 1
    total = min(ncols, len(nodes))
    used: set[str] = set()
    out: list = []
    for i, node in enumerate(nodes):
        if i >= ncols or (cancelled is not None and cancelled()):
            break
        col = series[:, i] if series.ndim > 1 else series
        safe = file_name_part(node.name or f"node_{i}") or f"node_{i}"
        base, k = safe, 1
        while safe in used:
            safe, k = f"{base}_{k}", k + 1
        used.add(safe)
        data_list = [float(x) for x in col]
        csv_path = None
        try:
            path = out_dir / (f"demand_{tag}_{safe}.csv" if tag
                              else f"demand_{safe}.csv")
            np.savetxt(str(path), col, fmt="%.4f")
            csv_path = str(path)
        except Exception:
            pass  # keep the series in memory even if the write fails
        out.append((i, GuiNodeDemand(
            csv_path=csv_path,
            data=data_list,
            num_hours=len(data_list),
            peak_mw=(peak_list[i] if i < len(peak_list)
                     else float(max(data_list, default=0.0))),
            total_mwh=float(sum(data_list)),
        )))
        if progress is not None:
            progress(len(out), total)
    return out


def _forecast_on_model_clock(series, nodes, clock, result, start_year):
    """The forecast's node columns moved from local time onto *clock*."""
    import datetime

    from esfex.utils.model_clock import local_to_model_clock

    arr = np.asarray(series, dtype=float)
    mat = arr.reshape(-1, 1) if arr.ndim == 1 else arr
    k = min(mat.shape[1], len(nodes))
    if start_year is None:
        start_year = getattr(getattr(result, "config", None), "base_year", None)
    if start_year is None:
        start_year = datetime.date.today().year
    coords = [(float(n.centroid_lat), float(n.centroid_lng)) for n in nodes[:k]]
    try:
        moved = local_to_model_clock(mat[:, :k], coords, clock, int(start_year))
    except ValueError as exc:   # e.g. a resampled (non-hourly) forecast
        logger.warning("Demand left in local time (not on the model clock): %s",
                       exc)
        return series
    out = mat.copy()
    out[:, :k] = moved
    return out[:, 0] if arr.ndim == 1 else out




def demand_model_clock(global_settings, nodes, result):
    """The model clock the forecast is saved on, recorded in *global_settings*:
    the one already set (the weather availability's), else the standard time
    of the zone with most forecast demand."""
    from esfex.utils.model_clock import resolve_for_nodes

    clock = resolve_for_nodes(
        global_settings.model_clock, nodes,
        weights=list(getattr(result, "annual_gwh", []) or []))
    global_settings.model_clock = clock.zone
    return clock


def store_demand(model, nodes, demands, assignments) -> tuple[int, int]:
    """Put written node demand and bus shares on the model.

    *demands* is :func:`forecast_node_demands`' ``[(node index, demand)]``.
    The bus shares go in one batch (one undo step). A ``connection`` bus that
    receives a share is promoted to ``load``; one with a zero share and no
    demand keeps none. The shares of a node are all of its demand, so a bus
    of it that has none here loses the one it had. Returns ``(nodes given
    demand, buses given a share)``.
    """
    for i, demand in demands:
        nodes[i].demand = demand
    state = model.state
    fractions: dict[str, float] = {}
    roles: dict[str, str] = {}
    skipped = 0
    for a in assignments:
        bus_id, new_frac = a["bus_id"], a["new_fraction"]
        bus = state.buses.get(bus_id)
        if bus is not None and bus.role == "connection":
            if new_frac and new_frac > 0:
                roles[bus_id] = "load"
            elif not bus.demand_fraction:
                skipped += 1
                continue
        fractions[bus_id] = new_frac
    shared = {state.buses[a["bus_id"]].parent_node for a in assignments
              if a["bus_id"] in state.buses}
    listed = {a["bus_id"] for a in assignments}
    fractions.update((bid, 0.0) for bid, b in state.buses.items()
                     if b.parent_node in shared and bid not in listed
                     and b.demand_fraction)
    applied = model.set_demand_fractions(fractions, roles) if fractions else 0
    if skipped:
        logger.info("Demand allocation: %d HV connection busbar(s) left "
                    "demand-free (junctions carry no load).", skipped)
    return len(demands), applied


def apply_demand(model, nodes, result, assignments, data_dir,
                 progress=None, cancelled=None) -> tuple[int, int]:
    """Write a forecast's node demand under ``<data_dir>/demand`` on the model
    clock and put it, with the bus shares, on the model (:func:`store_demand`).
    Without a forecast only the shares are applied."""
    demands: list = []
    if result is not None:
        clock = demand_model_clock(model.global_settings, nodes, result)
        out_dir = (Path(data_dir) if data_dir else Path.cwd()) / "demand"
        demands = forecast_node_demands(
            nodes, result, out_dir, model_clock=clock, progress=progress,
            cancelled=cancelled, system=getattr(model.state, "name", "") or "")
    return store_demand(model, nodes, demands, assignments)
