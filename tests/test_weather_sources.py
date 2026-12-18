"""Every weather source reaches windrex and solarex by the name each knows.

ESFEX, like solarex, calls ERA5 through atlite ``era5_atlite``; windrex
calls it ``era5``, and takes any name it does not know for Open-Meteo.
With ``era5_atlite`` chosen, wind profiles used to come from Open-Meteo
while solar ones came from ERA5.
"""

from __future__ import annotations

import types
from pathlib import Path

import numpy as np
import pytest

from esfex.plugins.availability_generator.sources import (
    SOURCES,
    solarex_source,
    windrex_source,
)

CF = np.full(8760, 0.3)


def test_each_package_gets_its_own_name():
    assert [windrex_source(s) for s in SOURCES] == ["open_meteo", "nasa_power", "era5"]
    assert [solarex_source(s) for s in SOURCES] == list(SOURCES)
    for bad in ("era5", "openmeteo", ""):
        with pytest.raises(ValueError):
            windrex_source(bad)


def test_the_translated_names_reach_the_packages_era5_branches(monkeypatch):
    """The contract with the packages: these names take their ERA5 path."""
    import solarex.core.capacity_factor as scf
    import windrex
    import windrex.data.era5 as wera5

    calls = []
    monkeypatch.setattr(wera5, "compute_era5_wind_cf",
                        lambda *a, **k: calls.append("wind") or CF)
    monkeypatch.setattr(scf, "_compute_atlite", lambda *a, **k: calls.append("solar") or CF)
    windrex.compute_wind_hourly_cf(18.0, -77.0, 2023, windrex_source("era5_atlite"))
    scf.compute_solar_hourly_cf(18.0, -77.0, 2023, solarex_source("era5_atlite"))
    assert calls == ["wind", "solar"]


def _config():
    node = types.SimpleNamespace(latitude=18.0, longitude=-77.0)
    gens = {g: types.SimpleNamespace(fuel=fuel, type="Renewable", rated_power=[50.0])
            for g, fuel in (("wind_a", "Wind"), ("pv_a", "Solar"))}
    system = types.SimpleNamespace(generators=gens,
                                   nodes=types.SimpleNamespace(node_coordinates=[node]))
    return types.SimpleNamespace(systems={"s": system})


def test_the_availability_generator_asks_each_package_for_era5(monkeypatch, tmp_path):
    import esfex.plugins.availability_generator.generator as gen

    asked = {}
    monkeypatch.setattr(gen, "compute_wind_hourly_cf",
                        lambda lat, lon, y, src, **k: asked.setdefault("wind", src) and CF)
    monkeypatch.setattr(gen, "compute_solar_hourly_cf",
                        lambda lat, lon, y, src, **k: asked.setdefault("solar", src) and CF)
    gen.generate_availability_profiles(_config(), [2023], Path(tmp_path),
                                       data_source="era5_atlite", model_clock="UTC")
    assert asked == {"wind": "era5", "solar": "era5_atlite"}
    with pytest.raises(ValueError):
        gen.generate_availability_profiles(_config(), [2023], Path(tmp_path),
                                           data_source="era5")


def test_the_grid_builder_asks_windrex_for_era5(monkeypatch):
    import windrex

    import esfex.plugins.availability_generator.grid_builder_hook as gbh

    asked = []
    monkeypatch.setattr(windrex, "compute_wind_hourly_cf",
                        lambda lat, lon, y, src, **k: asked.append(src) or CF)
    unit = types.SimpleNamespace(latitude=18.0, longitude=-77.0, rated_power=20.0)
    gbh._fetch_one_weather_cf("wind", unit, 2023, "era5_atlite")
    assert asked == ["era5"]
