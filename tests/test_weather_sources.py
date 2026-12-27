"""Every weather source reaches windrex and solarex by the name chosen.

The three packages give the sources the same names. With ``era5_atlite``, whose
request may wait for hours at Copernicus, all the places of a profile go in one
request for the wind and one for the solar data.
"""

from __future__ import annotations

import re
import types
from pathlib import Path

import numpy as np
import pytest
import solarex.data.sources
import windrex.data.sources

from esfex.plugins.availability_generator import generator as gen
from esfex.plugins.availability_generator import grid_builder_hook as gbh
from esfex.plugins.availability_generator.sources import SOURCES, check_source, source_label

CF = np.full(8760, 0.3)


@pytest.fixture
def downloads(monkeypatch):
    """The shared Copernicus downloads: ``(kind, places, year)`` of each."""
    import solarex.data.era5
    import windrex.data.era5

    seen = []
    for kind, module in (("solar", solarex.data.era5), ("wind", windrex.data.era5)):
        monkeypatch.setattr(module, "download_era5", lambda places, year, *, _k=kind:
                            seen.append((_k, sorted(places), year)))
    return seen


def test_the_packages_know_the_same_sources():
    assert SOURCES == solarex.data.sources.SOURCES == windrex.data.sources.SOURCES
    assert all(check_source(s) == s for s in SOURCES)
    with pytest.raises(ValueError):
        check_source("openmeteo")


def test_every_source_has_a_label_in_every_language():
    import json

    import esfex.visualization.i18n as i18n

    for path in (Path(i18n.__file__).parent / "translations").glob("*.json"):
        labels = json.loads(path.read_text(encoding="utf-8"))["weather_sources"]
        assert set(labels) == {*SOURCES, "tip"}, path.name
    assert source_label("era5") != "weather_sources.era5"


def _config():
    nodes = [types.SimpleNamespace(latitude=18.0 + i, longitude=-77.0) for i in range(3)]
    gens = {g: types.SimpleNamespace(fuel=fuel, type="Renewable", rated_power=power)
            for g, fuel, power in (("wind_a", "Wind", [50.0, 20.0, 0.0]),
                                   ("pv_a", "Solar", [0.0, 0.0, 10.0]))}
    system = types.SimpleNamespace(generators=gens,
                                   nodes=types.SimpleNamespace(node_coordinates=nodes))
    return types.SimpleNamespace(systems={"s": system})


@pytest.mark.parametrize("source", SOURCES)
def test_the_availability_generator_asks_both_packages_for_the_source(
        monkeypatch, downloads, tmp_path, source):
    asked = []
    for kind, name in (("wind", "compute_wind_hourly_cf"), ("solar", "compute_solar_hourly_cf")):
        monkeypatch.setattr(gen, name, lambda lat, lon, y, src, *, _k=kind, **k:
                            asked.append((_k, src, len(downloads))) or CF)
    gen.generate_availability_profiles(_config(), [2022, 2023], tmp_path,
                                       data_source=source, model_clock="UTC")
    shared = [(k, places, y) for y in (2022, 2023) for k, places in (
        ("solar", [(20.0, -77.0)]), ("wind", [(18.0, -77.0), (19.0, -77.0)]))]
    assert downloads == (shared if source == "era5_atlite" else [])
    # Every site is read after the shared downloads.
    assert set(asked) == {("wind", source, len(downloads)), ("solar", source, len(downloads))}


def test_an_unknown_source_is_refused(tmp_path):
    from typer.testing import CliRunner

    from esfex.plugins.availability_generator.cli_commands import app

    with pytest.raises(ValueError, match="open_meteo, era5, nasa_power, era5_atlite"):
        gen.generate_availability_profiles(_config(), [2023], tmp_path, data_source="merra")
    config = tmp_path / "case.yaml"
    config.write_text("systems: {}\n")
    result = CliRunner().invoke(app, ["--config", str(config), "--source", "merra"])
    # Without the colour codes, which Typer writes on GitHub's runners and
    # which split the name of the option
    assert result.exit_code == 2 and "--source" in re.sub(r"\x1b\[[0-9;]*m", "", result.output)


def _unit(lat, lon=-77.0):
    return types.SimpleNamespace(latitude=lat, longitude=lon, rated_power=20.0)


def test_the_grid_builder_downloads_copernicus_data_once(monkeypatch, downloads):
    import solarex
    import windrex

    asked = []
    for kind, package in (("wind", windrex), ("solar", solarex)):
        monkeypatch.setattr(package, f"compute_{kind}_hourly_cf", lambda lat, lon, y, src, *, _k=kind:
                            asked.append((_k, src, len(downloads))) or CF)
    units = [("a", _unit(18.0), "Wind", "wind"), ("b", _unit(19.0), "Wind", "wind"),
             ("c", _unit(18.0), "Solar", "solar")]
    cache = gbh._prefetch_weather_cfs(units, 2023, "era5_atlite", None)
    assert sorted((k, len(p), y) for k, p, y in downloads) == [("solar", 1, 2023), ("wind", 2, 2023)]
    assert sorted(asked) == [("solar", "era5_atlite", 2), ("wind", "era5_atlite", 2),
                             ("wind", "era5_atlite", 2)]
    assert len(cache) == 3


def test_a_failed_copernicus_download_is_not_repeated_at_every_place(monkeypatch, caplog):
    import windrex
    import windrex.data.era5

    def fail(*a):
        raise RuntimeError("no account")

    monkeypatch.setattr(windrex.data.era5, "download_era5", fail)
    monkeypatch.setattr(windrex, "compute_wind_hourly_cf", lambda *a: pytest.fail("asked"))
    assert gbh._prefetch_weather_cfs([("a", _unit(18.0), "Wind", "wind")], 2023,
                                     "era5_atlite", None) == {}
    assert "no account" in caplog.text
