"""Hourly capacity factor of a PV panel, the same with every weather source.

Open-Meteo and NASA POWER give the radiation on the horizontal plane. It is
split into its direct and diffuse parts (Erbs), taken to the plane of the panel
(Hay-Davies) with ``pvlib``, and turned into a capacity factor with solarex's
cell temperature model. ERA5 through atlite does its own transposition; it gets
the same tilt, azimuth and tracking.

Model hour ``h`` is the interval from ``h`` to ``h + 1``. Open-Meteo and ERA5
stamp a radiation mean with the *end* of its hour (Open-Meteo: "preceding hour
mean"; atlite's ERA5 module: 13:01 to 14:00 is labelled 14:00), so their
radiation moves one hour earlier here. NASA POWER stamps the start of the hour.
Temperature is a value at the stamp in every source and does not move.
"""

from __future__ import annotations

import logging
from calendar import isleap
from typing import Optional, Sequence

import numpy as np
import pandas as pd

from esfex.plugins.availability_generator.sources import check_source, solarex_source
from esfex.utils.model_clock import weather_source_zone
from esfex.utils.temporal import year_series_8760

logger = logging.getLogger(__name__)

#: Tracking modes, with atlite's meaning: ``horizontal`` turns the panel about a
#: horizontal axis whose direction is the azimuth, ``vertical`` turns a panel of
#: fixed tilt to the sun's azimuth, ``dual`` points it at the sun.
TRACKING = ("none", "horizontal", "vertical", "dual")

#: Sources that stamp a radiation mean with the end of its hour.
_END_STAMPED = ("open_meteo", "era5_atlite")

_ALBEDO = 0.2


def default_tilt(lat: float) -> float:
    """Tilt (degrees) of a panel facing the equator: atlite's
    ``latitude_optimal`` rule."""
    a = abs(lat)
    if a <= 25.0:
        return 0.87 * a
    if a <= 50.0:
        return 0.76 * a + 0.31
    return 40.0


def panel_orientation(
    lat: float, tilt: Optional[float] = None, azimuth: Optional[float] = None,
) -> tuple[float, float]:
    """``(tilt, azimuth)`` in degrees, each one as given or its default:
    :func:`default_tilt` and towards the equator (180 = south)."""
    return (default_tilt(lat) if tilt is None else float(tilt),
            (180.0 if lat >= 0 else 0.0) if azimuth is None else float(azimuth))


def check_tracking(tracking: str) -> str:
    if tracking not in TRACKING:
        raise ValueError(
            f"Unknown tracking mode '{tracking}'. Use one of: {', '.join(TRACKING)}")
    return tracking


def uses_tilt(tracking: str) -> bool:
    """Whether the tracking mode leaves the tilt to the user."""
    return tracking in ("none", "vertical")


def uses_azimuth(tracking: str) -> bool:
    """Whether the tracking mode leaves the azimuth to the user."""
    return tracking in ("none", "horizontal")


def plane_irradiance(
    ghi: np.ndarray, lat: float, lon: float, times: pd.DatetimeIndex,
    tilt: float, azimuth: float, tracking: str = "none",
) -> np.ndarray:
    """Irradiance on the panel (W/m²) from the hourly means of the global
    horizontal irradiance. *times* are the middles of the averaging hours."""
    import pvlib

    sun = pvlib.solarposition.get_solarposition(times, lat, lon)
    zenith, sun_azimuth = sun["zenith"].to_numpy(), sun["azimuth"].to_numpy()
    day = times.dayofyear.to_numpy()
    parts = pvlib.irradiance.erbs(ghi, zenith, day)

    if tracking == "horizontal":
        axis = pvlib.tracking.singleaxis(
            zenith, sun_azimuth, axis_tilt=0, axis_azimuth=azimuth, backtrack=False)
        # No rotation while the sun is down: the panel lies flat.
        tilt = np.nan_to_num(np.asarray(axis["surface_tilt"], dtype=float))
        azimuth = np.nan_to_num(np.asarray(axis["surface_azimuth"], dtype=float))
    elif tracking == "vertical":
        azimuth = sun_azimuth
    elif tracking == "dual":
        tilt, azimuth = np.where(zenith < 90.0, zenith, 0.0), sun_azimuth

    plane = pvlib.irradiance.get_total_irradiance(
        tilt, azimuth, zenith, sun_azimuth,
        dni=parts["dni"], ghi=ghi, dhi=parts["dhi"],
        dni_extra=pvlib.irradiance.get_extra_radiation(day),
        albedo=_ALBEDO, model="haydavies")
    return np.clip(np.nan_to_num(np.asarray(plane["poa_global"], dtype=float)), 0.0, None)


def _full_year(values, stamps: Optional[Sequence[str]], hours: pd.DatetimeIndex,
               missing: float) -> np.ndarray:
    """The series on every hour of its year; hours without data get *missing*.

    With *stamps* each value goes to its own hour (NASA POWER's fetch leaves
    out the hours without data), without them the series starts on 1 January."""
    values = np.asarray(values, dtype=float)
    out = np.full(len(hours), np.nan)
    if stamps is not None and len(stamps) == len(values):
        at = hours.tz_localize(None).get_indexer(
            pd.to_datetime(list(stamps), format="ISO8601"))
        out[at[at >= 0]] = values[at >= 0]
    else:
        n = min(len(values), len(hours))
        out[:n] = values[:n]
    return np.nan_to_num(out, nan=missing)


def panel_cf(
    ghi, temperature, lat: float, lon: float, year: int, data_source: str,
    *,
    stamps: Optional[Sequence[str]] = None,
    tilt: Optional[float] = None,
    azimuth: Optional[float] = None,
    tracking: str = "none",
    efficiency: float = 0.20,
    gamma_pmax: float = -0.40,
    t_noct: float = 45.0,
) -> np.ndarray:
    """Hourly capacity factor (8760 values) of a panel from the horizontal
    irradiance (W/m²) and temperature (°C) of *data_source* for one year.

    The series stays in the source's own time (:func:`weather_source_zone`);
    each value covers the hour that starts at its row.
    """
    from solarex.core.capacity_factor import _irradiance_to_hourly_cf

    check_source(data_source)
    check_tracking(tracking)
    tilt, azimuth = panel_orientation(lat, tilt, azimuth)
    hours = pd.date_range(f"{year}-01-01", periods=8784 if isleap(year) else 8760,
                          freq="h", tz=weather_source_zone(data_source, lon))
    ghi = np.clip(_full_year(ghi, stamps, hours, 0.0), 0.0, None)
    temperature = _full_year(temperature, stamps, hours, 25.0)

    ends = data_source in _END_STAMPED
    half = pd.Timedelta(minutes=30)
    plane = plane_irradiance(ghi, lat, lon, hours - half if ends else hours + half,
                             tilt, azimuth, tracking)
    if ends:
        # The first value belongs to the last hour of the year before; it fills
        # the last hour of this one, whose own value is stamped next year.
        plane = np.roll(plane, -1)
    return year_series_8760(
        _irradiance_to_hourly_cf(plane, temperature, efficiency, gamma_pmax, t_noct),
        year)


def solar_hourly_cf(
    lat: float, lon: float, year: int, data_source: str = "open_meteo",
    *,
    tilt: Optional[float] = None,
    azimuth: Optional[float] = None,
    tracking: str = "none",
    efficiency: float = 0.20,
    gamma_pmax: float = -0.40,
    t_noct: float = 45.0,
) -> np.ndarray:
    """Download one site-year of weather and return the panel's hourly capacity
    factor (see :func:`panel_cf`). All zeros when the download failed."""
    source = solarex_source(data_source)
    check_tracking(tracking)
    module = dict(efficiency=efficiency, gamma_pmax=gamma_pmax, t_noct=t_noct)

    if data_source == "era5_atlite":
        from solarex import compute_solar_hourly_cf

        tilt, azimuth = panel_orientation(lat, tilt, azimuth)
        cf = np.asarray(compute_solar_hourly_cf(
            lat, lon, year, source, tilt=tilt, azimuth=azimuth, tracking=tracking,
            **module), dtype=float)
        # atlite places the sun at the middle of the hour and keeps ERA5's stamp.
        return np.roll(cf, -1)

    if data_source == "nasa_power":
        from solarex.data.nasa_power import fetch_nasa_power_solar as fetch
    else:
        from solarex.data.open_meteo import fetch_open_meteo_solar as fetch
    weather = fetch(lat, lon, year)
    if weather is None:
        logger.warning("No %s solar data for (%.4f, %.4f), year %d: zeros returned.",
                       data_source, lat, lon, year)
        return np.zeros(8760)
    ghi, temperature, stamps = weather
    return panel_cf(ghi, temperature, lat, lon, year, data_source, stamps=stamps,
                    tilt=tilt, azimuth=azimuth, tracking=tracking, **module)
