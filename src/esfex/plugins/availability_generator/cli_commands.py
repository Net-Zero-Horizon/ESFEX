"""CLI sub-commands for the availability_generator plugin.

Registered as ``esfex availability_generator generate ...``.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

import typer

logger = logging.getLogger(__name__)

app = typer.Typer(
    name="availability_generator",
    help="Generate hourly availability profiles for renewable generators from weather data.",
)


@app.command("generate")
def generate(
    config: Path = typer.Option(
        ..., "--config", "-c", exists=True, help="Path to ESFEX YAML config.",
    ),
    output: Optional[Path] = typer.Option(
        None, "--output", "-o", help="Output directory (default: ./availability/).",
    ),
    data_source: str = typer.Option(
        "open_meteo", "--source", "-s",
        help="Weather source: open_meteo (best match: ERA5 up to 2016, ECMWF "
        "IFS from 2017), era5 (ERA5 from Open-Meteo), nasa_power (MERRA-2), "
        "era5_atlite (ERA5 from Copernicus, needs an account).",
    ),
    years_str: Optional[str] = typer.Option(
        None, "--years", "-y",
        help="Comma-separated years (e.g. 2020,2021). Default: the year of the "
        "config's date_start.",
    ),
    generators_str: Optional[str] = typer.Option(
        None, "--generators", "-g",
        help="Comma-separated generator keys to process. Default: all renewable.",
    ),
    update_config: bool = typer.Option(
        False, "--update-config",
        help="Update the YAML config with generated availability_file paths.",
    ),
    # Solar parameters
    tilt: Optional[float] = typer.Option(
        None, "--tilt", min=0.0, max=90.0,
        help="Panel tilt in degrees (default: optimal for the latitude). Used "
        "with --tracking none and vertical.",
    ),
    azimuth: Optional[float] = typer.Option(
        None, "--azimuth", min=0.0, max=360.0,
        help="Panel azimuth in degrees, 180 = south (default: towards the "
        "equator); with --tracking horizontal, the direction of the axis.",
    ),
    tracking: str = typer.Option(
        "none", "--tracking",
        help="Tracking mode: none, horizontal (turns about a horizontal axis), "
        "vertical (turns about a vertical axis), dual.",
    ),
    efficiency: float = typer.Option(
        0.20, "--efficiency", help="Module STC efficiency (0-1).",
    ),
    # Wind parameters
    turbine: Optional[str] = typer.Option(
        None, "--turbine", help="Turbine key from atlite database.",
    ),
    hub_height: int = typer.Option(
        80, "--hub-height", help="Hub height in meters.",
    ),
    annual_cf_str: Optional[str] = typer.Option(
        None, "--annual-cf",
        help="Observed annual capacity factor of wind generators, KEY=VALUE "
        "comma-separated (e.g. farm_a=0.30,farm_b=0.28): the hourly wind speed "
        "is multiplied by the one factor that gives it over the years.",
    ),
) -> None:
    """Generate hourly availability CSV profiles for renewable generators."""
    from solarex.core.panel import TRACKING, uses_azimuth, uses_tilt

    from esfex.config.loader import load_config

    from .sources import SOURCES

    if data_source not in SOURCES:
        raise typer.BadParameter(f"--source is one of: {', '.join(SOURCES)}")
    if tracking not in TRACKING:
        raise typer.BadParameter(f"--tracking is one of: {', '.join(TRACKING)}")
    if tilt is not None and not uses_tilt(tracking):
        raise typer.BadParameter(f"--tilt has no effect with --tracking {tracking}")
    if azimuth is not None and not uses_azimuth(tracking):
        raise typer.BadParameter(f"--azimuth has no effect with --tracking {tracking}")

    typer.echo(f"Loading config: {config}")
    cfg = load_config(config)

    # Resolve output directory
    out_dir = output or (config.parent / "availability")

    # Resolve years
    if years_str:
        years = [int(y.strip()) for y in years_str.split(",")]
    else:
        years = _default_years(cfg)

    # Resolve generator filter
    gen_filter = None
    if generators_str:
        gen_filter = [g.strip() for g in generators_str.split(",")]

    annual_cf = parse_annual_cf(annual_cf_str) if annual_cf_str else None

    # Build parameter dicts
    solar_params = {
        "efficiency": efficiency,
        "gamma_pmax": -0.40,
        "t_noct": 45.0,
        "tilt": tilt,
        "azimuth": azimuth,
        "tracking": tracking,
    }
    wind_params = {
        "turbine_key": turbine,
        "hub_height": hub_height,
    }

    typer.echo(
        f"Generating profiles for {len(years)} year(s) "
        f"using {data_source}..."
    )

    from .generator import (
        config_model_clock,
        generate_availability_profiles,
        update_config_yaml,
    )

    clock = config_model_clock(cfg)
    typer.echo(f"Model clock: {clock.label}")

    def progress_cb(pct: int, msg: str) -> None:
        typer.echo(f"  [{pct:3d}%] {msg}")

    result_map = generate_availability_profiles(
        config=cfg,
        years=years,
        output_dir=out_dir,
        data_source=data_source,
        solar_params=solar_params,
        wind_params=wind_params,
        generator_filter=gen_filter,
        progress_callback=progress_cb,
        model_clock=clock,
        annual_cf=annual_cf,
    )

    if not result_map:
        typer.echo("No profiles generated (no renewable generators with coordinates found).")
        raise typer.Exit(1)

    typer.echo(f"\nGenerated {len(result_map)} availability profile(s):")
    for key, path in sorted(result_map.items()):
        typer.echo(f"  {key} -> {path}")

    if update_config:
        update_config_yaml(config, result_map, model_clock=clock)
        typer.echo(f"\nUpdated config: {config} (temporal.model_clock: {clock.zone})")
    elif cfg.temporal.model_clock != clock.zone:
        typer.echo(
            f"\nThe profiles are on {clock.label}: set temporal.model_clock: "
            f"{clock.zone} in {config} (or pass --update-config).")


def parse_annual_cf(text: str) -> dict[str, float]:
    """``"farm_a=0.30,farm_b=0.28"`` -> ``{"farm_a": 0.30, "farm_b": 0.28}``."""
    out: dict[str, float] = {}
    for item in filter(None, (part.strip() for part in text.split(","))):
        key, sep, value = item.partition("=")
        try:
            number = float(value)
        except ValueError:
            number = None
        if not sep or not key.strip() or number is None:
            raise typer.BadParameter(
                f"{item!r}: write KEY=VALUE, e.g. farm_a=0.30", param_hint="--annual-cf")
        if not 0.0 < number < 1.0:
            raise typer.BadParameter(
                f"{item!r}: a capacity factor is between 0 and 1", param_hint="--annual-cf")
        out[key.strip()] = number
    return out


def _default_years(cfg) -> list[int]:
    """The year of the config's ``date_start`` (``DD/MM/YYYY HH:MM``), or
    2020 when it is missing or unreadable."""
    from esfex.utils.temporal import parse_date_start

    try:
        return [parse_date_start(cfg.date_start).year]
    except (AttributeError, TypeError, ValueError):
        return [2020]
