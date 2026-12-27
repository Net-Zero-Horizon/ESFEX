"""Orchestrator for availability profile generation.

Scans an ESFEX config for renewable generators, computes hourly capacity
factor time series using weather data, and saves CSV files on the model
clock (see :mod:`esfex.utils.model_clock`).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Optional, Union

import numpy as np

from solarex import compute_solar_hourly_cf
from solarex.core.panel import check_tracking, panel_orientation
from windrex import compute_wind_hourly_cf, fetch_wind

from esfex.plugins.availability_generator.sources import check_source, download_shared
from esfex.utils.model_clock import (
    ModelClock,
    resolve_model_clock,
    weather_to_model_clock,
)

logger = logging.getLogger(__name__)

_HOURS_PER_YEAR = 8760
_SOLAR_FUEL_HINTS = {"solar", "pv", "fotovoltaic", "photovoltaic", "sun"}
_WIND_FUEL_HINTS = {"wind", "eolic", "eólic", "turbine", "aerogenerador"}


def _guess_profile_type(fuel: str) -> str:
    """Guess 'Solar' or 'Wind' from fuel name; return '' if unknown."""
    lower = fuel.lower()
    for hint in _SOLAR_FUEL_HINTS:
        if hint in lower:
            return "Solar"
    for hint in _WIND_FUEL_HINTS:
        if hint in lower:
            return "Wind"
    return ""


def config_model_clock(config: Any) -> ModelClock:
    """The model clock for *config*: ``temporal.model_clock`` as set, or for
    ``auto`` the zone with the most nodes among the simulated systems' node
    coordinates (demand is not read here)."""
    setting = getattr(getattr(config, "temporal", None), "model_clock", "auto")
    coords: list[tuple[float, float]] = []
    names = list(getattr(getattr(config, "meta_network", None), "systems", [])
                 or config.systems)
    for name in names:
        system = config.systems.get(name)
        c = _get_node_coordinates(system) if system is not None else None
        coords.extend(c or [])
    return resolve_model_clock(setting, coords)


def solar_site_cf(lat: float, lon: float, year: int, data_source: str,
                  tilt: Optional[float] = None, azimuth: Optional[float] = None,
                  **panel) -> np.ndarray:
    """Hourly capacity factor of a panel at one place, in the source's own time.
    Tilt and azimuth left as None each take their own default: solarex's
    function leaves an azimuth given without a tilt aside."""
    tilt, azimuth = panel_orientation(lat, tilt, azimuth)
    return compute_solar_hourly_cf(lat, lon, year, data_source,
                                   tilt=tilt, azimuth=azimuth, **panel)


def _hub_wind_speeds(lat: float, lon: float, year: int, data_source: str,
                     hub_height: int) -> Optional[np.ndarray]:
    """Hourly wind speed at hub height (m/s) of one year, 8760 values, or
    None when the weather service has none."""
    from windrex.core.capacity_factor import normalize_to_8760

    ws = fetch_wind(lat, lon, year, hub_height, data_source)
    if ws is None:
        return None
    return normalize_to_8760(np.nan_to_num(np.asarray(ws, dtype=float)))


def wind_speed_factor(speeds: np.ndarray, annual_cf: float,
                      to_cf: Callable[[np.ndarray], np.ndarray]) -> float:
    """The factor on the hourly wind speeds that gives the capacity factor
    *annual_cf* over the whole series.

    Reanalysis averages the wind over cells of tens of kilometres and misses
    the speed-up on the ridges and capes where wind farms stand: at real farms it can give a quarter of the output they
    produce. As in the calibration of Renewables.ninja (Staffell and
    Pfenninger, 2016), the correction is made on the wind speeds, so the
    hourly shape is kept and no hour goes above full output. It is one
    factor, the speed-up of the site, not Renewables.ninja's scale and
    offset (scale 0.6·ε + 0.2, ε the ratio of observed to simulated
    output): that scale was fitted in Europe, where the reanalysis
    overestimates the output, and where the reanalysis gives a quarter of
    the output it makes the profile all-or-nothing. The smallest factor
    that reaches the capacity factor is used: beyond the turbine's cut-out
    speed a larger factor gives less output. Raises ``ValueError`` when no
    factor reaches it.
    """
    if not 0.0 < annual_cf < 1.0:
        raise ValueError(f"an observed capacity factor is between 0 and 1, got {annual_cf}")
    mean = lambda k: float(np.mean(to_cf(k * speeds)))  # noqa: E731
    grid = np.arange(0.05, 10.0 + 1e-9, 0.05)
    reached = next((k for k in grid if mean(k) >= annual_cf), None)
    if reached is None:
        best = max(grid, key=mean)
        raise ValueError(
            f"no factor on the wind speeds gives a capacity factor of "
            f"{annual_cf:.3f}: the highest is {mean(best):.3f} (x{best:.2f})")
    lo, hi = max(reached - 0.05, 0.0), reached
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        lo, hi = (mid, hi) if mean(mid) < annual_cf else (lo, mid)
    return hi


def _calibrated_wind_cfs(lat: float, lon: float, years: list[int], data_source: str,
                         wind_params: dict, annual_cf: float,
                         label: str) -> list[np.ndarray]:
    """One hourly capacity factor series per year at one site, whose mean
    over all the years is the observed *annual_cf* (:func:`wind_speed_factor`).
    """
    from windrex.core.capacity_factor import _resolve_power_curve, _wind_speed_to_hourly_cf

    pc_ws, pc_mw, rated = _resolve_power_curve(
        wind_params.get("wind_speeds"), wind_params.get("power_curve"),
        wind_params.get("rated_power_mw", 3.0), wind_params.get("turbine_key"))
    hub = wind_params.get("hub_height", 80)
    speeds = []
    for year in years:
        ws = _hub_wind_speeds(lat, lon, year, data_source, hub)
        if ws is None:
            raise ValueError(f"{label}: no wind data at ({lat:.4f}, {lon:.4f}) for {year}")
        speeds.append(ws)
    to_cf = lambda ws: _wind_speed_to_hourly_cf(ws, pc_ws, pc_mw, rated)  # noqa: E731
    k = wind_speed_factor(np.concatenate(speeds), annual_cf, to_cf)
    cfs = [to_cf(k * ws) for ws in speeds]
    logger.info("%s: the wind speed x%.2f gives the observed capacity factor %.3f "
                "(%.3f from the weather data)", label, k, annual_cf,
                float(np.mean([to_cf(ws).mean() for ws in speeds])))
    return cfs


def _annual_cf_of(annual_cf: Optional[dict[str, float]], sys_name: str,
                  gen_key: str) -> Optional[float]:
    if not annual_cf:
        return None
    value = annual_cf.get(f"{sys_name}/{gen_key}", annual_cf.get(gen_key))
    return None if value is None else float(value)


def generate_availability_profiles(
    config: Any,
    years: list[int],
    output_dir: Path,
    data_source: str = "open_meteo",
    solar_params: Optional[dict] = None,
    wind_params: Optional[dict] = None,
    generator_filter: Optional[list[str]] = None,
    profile_type_map: Optional[dict[str, str]] = None,
    progress_callback: Optional[Callable[[int, str], None]] = None,
    model_clock: Optional[Union[ModelClock, str]] = None,
    annual_cf: Optional[dict[str, float]] = None,
) -> dict[str, Path]:
    """Generate hourly availability CSVs for all renewable generators.

    The weather comes in UTC (NASA POWER: local solar time); each series is
    moved onto the model clock before it is saved. The year wraps.

    Parameters
    ----------
    config : ESFEXConfig
        Loaded ESFEX configuration.
    years : list[int]
        Calendar years to generate profiles for.
    output_dir : Path
        Directory where CSV files are saved.
    data_source : str
        Weather data: one of :data:`sources.SOURCES`.
    solar_params : dict or None
        Solar PV parameters: efficiency, gamma_pmax, t_noct, tilt, azimuth,
        tracking.
    wind_params : dict or None
        Wind parameters: turbine_key, hub_height, wind_speeds, power_curve,
        rated_power_mw.
    generator_filter : list[str] or None
        If given, only process these generator keys.
    profile_type_map : dict[str, str] or None
        Explicit mapping of ``"system_name/gen_key"`` to ``"Solar"`` or
        ``"Wind"``.  When provided (GUI mode), overrides fuel-name heuristics.
        When *None* (CLI mode), profile type is guessed from the fuel name.
    progress_callback : callable or None
        ``callback(percent, message)`` for progress updates.
    model_clock : ModelClock, str or None
        Clock of the saved series. None: :func:`config_model_clock`. Record
        the clock used in the case (``update_config_yaml(..., model_clock=)``).
    annual_cf : dict or None
        Observed annual capacity factor of wind generators, keyed by
        ``"system_name/gen_key"`` or ``gen_key``. The hourly wind speed at
        each of the generator's nodes is multiplied by the one factor that
        gives this capacity factor over the *years* (:func:`wind_speed_factor`).

    Returns
    -------
    dict[str, Path]
        Mapping of ``"system_name/gen_key"`` to output CSV file path.
    """
    check_source(data_source)
    output_dir.mkdir(parents=True, exist_ok=True)
    solar_params = solar_params or {}
    check_tracking(solar_params.get("tracking", "none"))
    wind_params = wind_params or {}

    # Collect all renewable generators across systems
    tasks = _collect_tasks(config, generator_filter, profile_type_map)

    if not tasks:
        _progress(progress_callback, 100, "No renewable generators found.")
        return {}

    calibrated = {(s, g): _annual_cf_of(annual_cf, s, g)
                  for s, g, _, _, pt in tasks if pt == "Wind"}
    calibrated = {k: v for k, v in calibrated.items() if v is not None}
    for (s, g), value in calibrated.items():
        if not 0.0 < value < 1.0:
            raise ValueError(f"{s}/{g}: an observed capacity factor is between 0 "
                             f"and 1, got {value}")

    if model_clock is None:
        clock = config_model_clock(config)
    elif isinstance(model_clock, ModelClock):
        clock = model_clock
    else:
        clock = resolve_model_clock(model_clock)
    logger.info("Availability profiles on the model clock: %s", clock.label)

    for sys_name in dict.fromkeys(t[0] for t in tasks):
        places = {kind: [xy for s, _, gen, coords, pt in tasks if (s, pt) == (sys_name, kind)
                         for xy, power in zip(coords, gen.rated_power) if power > 0]
                  for kind in ("Solar", "Wind")}
        for year in years:
            download_shared(data_source, year, places["Solar"], places["Wind"])

    total_steps = len(tasks) * len(years)
    step = 0
    result_map: dict[str, Path] = {}

    for sys_name, gen_key, gen, coords, profile_type in tasks:
        num_nodes = len(gen.rated_power)
        year_profiles: list[np.ndarray] = []

        target = calibrated.get((sys_name, gen_key))
        if target is not None:
            # The factor is fitted on all the years at once: an observed
            # capacity factor is a long-run mean, and each year keeps its
            # own weather.
            step += len(years)
            per_node: list[list[np.ndarray]] = []
            for node_idx in range(num_nodes):
                if gen.rated_power[node_idx] <= 0:
                    per_node.append([np.ones(_HOURS_PER_YEAR)] * len(years))
                    continue
                lat, lon = coords[node_idx]
                _progress(progress_callback, int(100 * step / total_steps),
                          f"Fetching {data_source} wind for {gen_key} node {node_idx} "
                          f"({lat:.2f}, {lon:.2f}), {len(years)} year(s)...")
                cfs = _calibrated_wind_cfs(lat, lon, years, data_source, wind_params,
                                           target, f"{sys_name}/{gen_key} node {node_idx}")
                per_node.append([weather_to_model_clock(cf, data_source, lon, clock, y)
                                 for cf, y in zip(cfs, years)])
            year_profiles = [np.column_stack([cfs[i] for cfs in per_node])
                             for i in range(len(years))]

        for year in (years if target is None else []):
            step += 1
            pct = int(100 * step / total_steps)

            # Build per-node CF for this year
            node_cfs: list[np.ndarray] = []

            for node_idx in range(num_nodes):
                # Skip nodes without capacity (new capacity is built from
                # technologies, which have their own profiles)
                if gen.rated_power[node_idx] <= 0:
                    node_cfs.append(np.ones(_HOURS_PER_YEAR))
                    continue

                lat, lon = coords[node_idx]

                _progress(
                    progress_callback, pct,
                    f"Fetching {data_source} data for {gen_key} "
                    f"node {node_idx} ({lat:.2f}, {lon:.2f}) year {year}...",
                )

                if profile_type == "Solar":
                    cf = solar_site_cf(
                        lat, lon, year, data_source,
                        efficiency=solar_params.get("efficiency", 0.20),
                        gamma_pmax=solar_params.get("gamma_pmax", -0.40),
                        t_noct=solar_params.get("t_noct", 45.0),
                        tilt=solar_params.get("tilt"),
                        azimuth=solar_params.get("azimuth"),
                        tracking=solar_params.get("tracking", "none"),
                    )
                elif profile_type == "Wind":
                    cf = compute_wind_hourly_cf(
                        lat, lon, year, data_source,
                        wind_speeds=wind_params.get("wind_speeds"),
                        power_curve=wind_params.get("power_curve"),
                        rated_power_mw=wind_params.get("rated_power_mw", 3.0),
                        hub_height=wind_params.get("hub_height", 80),
                        turbine_key=wind_params.get("turbine_key"),
                    )
                else:
                    cf = np.ones(_HOURS_PER_YEAR)

                node_cfs.append(weather_to_model_clock(
                    cf, data_source, lon, clock, year))

            # Stack nodes into (8760, num_nodes) array
            year_array = np.column_stack(node_cfs)
            year_profiles.append(year_array)

        # Concatenate years vertically: (8760*Y, num_nodes)
        full_profile = np.vstack(year_profiles)

        # Save CSV
        csv_name = f"{gen_key}_availability.csv"
        if len(config.systems) > 1:
            sys_dir = output_dir / sys_name
            sys_dir.mkdir(parents=True, exist_ok=True)
            csv_path = sys_dir / csv_name
        else:
            csv_path = output_dir / csv_name

        np.savetxt(csv_path, full_profile, delimiter=",", fmt="%.6f")

        map_key = f"{sys_name}/{gen_key}"
        result_map[map_key] = csv_path
        logger.info(
            "Saved %s: shape %s, mean CF %.3f",
            csv_path, full_profile.shape, float(full_profile.mean()),
        )

    _progress(progress_callback, 100, f"Done. Generated {len(result_map)} profile(s).")
    return result_map


def _collect_tasks(
    config: Any,
    generator_filter: Optional[list[str]],
    profile_type_map: Optional[dict[str, str]] = None,
) -> list[tuple[str, str, Any, list[tuple[float, float]], str]]:
    """Scan config for renewable generators with node coordinates.

    Returns list of ``(system_name, gen_key, gen_config, node_coords,
    profile_type)`` where *profile_type* is ``"Solar"`` or ``"Wind"``.
    """
    tasks = []

    for sys_name, system in config.systems.items():
        # Get node coordinates
        node_coords = _get_node_coordinates(system)
        if node_coords is None:
            logger.warning(
                "System '%s': no node_coordinates set, skipping. "
                "Please add node_coordinates to the config or place "
                "nodes on the map in the Studio.",
                sys_name,
            )
            continue

        for gen_key, gen in system.generators.items():
            if generator_filter and gen_key not in generator_filter:
                continue

            # Only renewable generators
            if gen.type != "Renewable":
                continue

            # Determine profile type
            full_key = f"{sys_name}/{gen_key}"
            if profile_type_map and full_key in profile_type_map:
                # Explicit mapping from GUI
                pt = profile_type_map[full_key]
            else:
                # CLI fallback: guess from fuel name
                pt = _guess_profile_type(gen.fuel)

            if pt not in ("Solar", "Wind"):
                logger.info(
                    "System '%s' gen '%s': fuel '%s' not recognized as "
                    "Solar or Wind, skipping.",
                    sys_name, gen_key, gen.fuel,
                )
                continue

            num_nodes = len(gen.rated_power)
            if len(node_coords) < num_nodes:
                logger.warning(
                    "System '%s' gen '%s': %d nodes but only %d coordinates, "
                    "skipping.",
                    sys_name, gen_key, num_nodes, len(node_coords),
                )
                continue

            tasks.append((sys_name, gen_key, gen, node_coords[:num_nodes], pt))

    return tasks


def _get_node_coordinates(system: Any) -> Optional[list[tuple[float, float]]]:
    """Extract (lat, lon) pairs from system's node_coordinates."""
    coords = getattr(system.nodes, "node_coordinates", None)
    if coords is None:
        return None
    return [(c.latitude, c.longitude) for c in coords]


def _progress(
    callback: Optional[Callable[[int, str], None]],
    pct: int,
    msg: str,
) -> None:
    """Emit progress if callback is set."""
    if callback is not None:
        callback(pct, msg)


def update_config_yaml(
    config_path: Path,
    gen_file_map: dict[str, Path],
    model_clock: Optional[Union[ModelClock, str]] = None,
) -> None:
    """Patch a YAML config file to set availability_file paths.

    Parameters
    ----------
    config_path : Path
        Path to the ESFEX YAML configuration file.
    gen_file_map : dict[str, Path]
        Mapping of ``"system_name/gen_key"`` to CSV file path.
    model_clock : ModelClock, str or None
        When given, recorded as ``temporal.model_clock`` (the clock the
        profiles are on).
    """
    clock_zone = (model_clock.zone if isinstance(model_clock, ModelClock)
                  else model_clock)
    try:
        from ruamel.yaml import YAML
        # `typ='safe'` refuses `!!python/object` and other tags that
        # would otherwise instantiate arbitrary objects from the YAML —
        # i.e. RCE on `yaml.load(config_path)` against a malicious file.
        # `preserve_quotes` is incompatible with the safe loader, but we
        # only need it for nicer round-trip on dump; correctness wins.
        yaml = YAML(typ='safe')
    except ImportError:
        import yaml as pyyaml  # type: ignore[no-redef]
        logger.warning(
            "ruamel.yaml not installed; using PyYAML (comments may be lost)."
        )

        text = config_path.read_text(encoding="utf-8")
        data = pyyaml.safe_load(text)

        for full_key, csv_path in gen_file_map.items():
            sys_name, gen_key = full_key.split("/", 1)
            rel_path = _relative_path(config_path, csv_path)
            systems = data.get("systems", {})
            sys_block = systems.get(sys_name, {})
            gens = sys_block.get("generators", {})
            gen_block = gens.get(gen_key, {})
            gen_block["Availability"] = str(rel_path)
        if clock_zone:
            if data.get("temporal") is None:
                data["temporal"] = {}
            data["temporal"]["model_clock"] = clock_zone

        with config_path.open("w", encoding="utf-8") as f:
            pyyaml.dump(data, f, default_flow_style=False, allow_unicode=True)
        return

    # ruamel.yaml path
    data = yaml.load(config_path)

    for full_key, csv_path in gen_file_map.items():
        sys_name, gen_key = full_key.split("/", 1)
        rel_path = _relative_path(config_path, csv_path)
        try:
            data["systems"][sys_name]["generators"][gen_key]["Availability"] = str(
                rel_path
            )
        except (KeyError, TypeError):
            logger.warning("Could not update path for %s in YAML.", full_key)
    if clock_zone:
        if data.get("temporal") is None:
            data["temporal"] = {}
        data["temporal"]["model_clock"] = clock_zone

    yaml.dump(data, config_path)
    logger.info("Updated %s with availability file paths.", config_path)


def _relative_path(config_path: Path, csv_path: Path) -> Path:
    """Compute relative path from config directory to CSV file."""
    try:
        return csv_path.resolve().relative_to(config_path.parent.resolve())
    except ValueError:
        return csv_path.resolve()
