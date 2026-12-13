"""River discharge for the hydro availability of the Grid Builder.

The output of a hydro plant follows the flow of its river, and the flow
follows the climate of its basin: snowmelt, monsoon, winter rain, two wet
seasons. No curve drawn from the latitude gives that. The daily discharge is
read from the GloFAS reanalysis of the Copernicus Emergency Management
Service, through Open-Meteo's Flood API, for the same weather year as the
wind and solar profiles.

The discharge is that of the 0.05° cell the plant's coordinates fall in, the
nearest cell, as atlite reads GloFAS. That cell is not always the one the
model routes the river through: beside a large river it may hold a tributary
or the runoff of the cell alone. In a humid basin such a cell has the
seasons of the river (against two years of official monthly energy of a
fleet of 21 hydro plants, the plant's cell and the largest of its eight
neighbours gave the same correlation), and only the shape of the year is
taken from it: the profile is scaled to the plant's annual capacity factor. In an arid basin it can be dry: a cell with no flow in the year
leaves the plant without a profile, which the build reports.

Requests go through the pacing and the disk cache of
:mod:`open_meteo_weather`.
"""

from __future__ import annotations

import logging
import math
import os
import threading
from pathlib import Path
from typing import Callable, Optional

import numpy as np

from esfex.plugins.availability_generator import open_meteo_weather as om

logger = logging.getLogger(__name__)

FLOOD_URL = "https://flood-api.open-meteo.com/v1/flood"

# Grid of GloFAS version 4
CELL_DEG = 0.05

_HOURS_PER_DAY = 24
_DAYS_PER_YEAR = 365

def discharge_cell(lat: float, lon: float) -> tuple[float, float]:
    """Centre of the GloFAS cell a site is in: the cell whose discharge the
    site takes."""
    def centre(x: float) -> float:
        return round((math.floor(x / CELL_DEG) + 0.5) * CELL_DEG, 3)
    return centre(lat), centre(lon)


def _cache_path(cache_dir: Path, lat: float, lon: float, year: int) -> Path:
    return cache_dir / f"discharge_{year}_{lat:+08.3f}_{lon:+09.3f}.npy"


def is_cached(lat: float, lon: float, year: int,
              cache_dir: Optional[Path] = None) -> bool:
    """Whether the discharge of the cell ``(lat, lon)`` in *year* is on disk."""
    cache_dir = cache_dir or om.default_cache_dir()
    return _cache_path(cache_dir, lat, lon, year).exists()


def year_request_cost(year: int) -> float:
    """Billed calls of one cell that is not on disk: a year of daily values."""
    days = 366 if (year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)) else 365
    return om.request_cost(days, 1)


def fetch_cell_discharge(
    lat: float,
    lon: float,
    year: int,
    limiter: om.MinuteRateLimiter,
    cache_dir: Optional[Path] = None,
    stop: Optional[threading.Event] = None,
    sleep: Optional[Callable[[float], None]] = None,
) -> Optional[np.ndarray]:
    """Daily river discharge (m³/s) of one cell and year, 365 values (29
    February left out), from the disk cache or Open-Meteo's Flood API.
    Returns None if ``stop`` is set before a download succeeds.

    Raises RuntimeError when the service has no discharge for that year at
    the cell (it answers with empty days before its record starts), and what
    :func:`open_meteo_weather.paced_get` raises.
    """
    cache_dir = cache_dir or om.default_cache_dir()
    path = _cache_path(cache_dir, lat, lon, year)
    if path.exists():
        try:
            daily = np.load(path)
            if daily.shape == (_DAYS_PER_YEAR,):
                return daily
        except Exception:
            logger.debug("Unreadable discharge cache %s — re-downloading", path)

    params = {
        "latitude": round(lat, 4),
        "longitude": round(lon, 4),
        "start_date": f"{year}-01-01",
        "end_date": f"{year}-12-31",
        "daily": "river_discharge",
    }
    body = om.paced_get(FLOOD_URL, params, year_request_cost(year), limiter, stop, sleep)
    if body is None:
        return None
    days = body.get("daily", {})
    values = [v for day, v in zip(days.get("time", []), days.get("river_discharge", []))
              if not str(day).endswith("-02-29")]
    if len(values) != _DAYS_PER_YEAR or any(v is None for v in values):
        raise RuntimeError(
            f"Open-Meteo has no river discharge for {year} at "
            f"({lat:.3f}, {lon:.3f})")
    daily = np.asarray(values, dtype=np.float64)
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp.npy")
        np.save(tmp, daily)
        os.replace(tmp, path)
    except Exception as exc:
        logger.debug("Could not cache discharge at %s: %s", path, exc)
    return daily


def discharge_cf(daily: np.ndarray, annual_cf: float) -> np.ndarray:
    """Hourly capacity factor of a river plant from its daily discharge.

    The output follows the flow, flat within each day, up to rated power:
    flow above the rated flow is spilled. The rated flow is the one that
    makes the year's mean equal ``annual_cf``, so the plant keeps its annual
    energy and only the season comes from the river. A river that runs on
    fewer days than ``annual_cf`` of the year gives rated power on those
    days and no more.

    Raises ValueError for a series with no flow.
    """
    flow = np.asarray(daily, dtype=float)
    if flow.size == 0 or not np.all(np.isfinite(flow)):
        raise ValueError("river discharge has gaps")
    flow = np.clip(flow, 0.0, None)
    if flow.max() <= 0.0:
        raise ValueError("river discharge is zero all year")
    target = min(max(float(annual_cf), 0.0), 1.0)

    # mean(min(1, flow / rated)) rises as the rated flow falls: bisection on
    # its inverse between "nothing" and "every day with flow at rated power"
    low, high = 0.0, 1.0 / flow[flow > 0.0].min()
    if np.minimum(1.0, high * flow).mean() <= target:
        scale = high
    else:
        for _ in range(60):
            scale = 0.5 * (low + high)
            if np.minimum(1.0, scale * flow).mean() < target:
                low = scale
            else:
                high = scale
        scale = 0.5 * (low + high)
    return np.repeat(np.minimum(1.0, scale * flow), _HOURS_PER_DAY)
