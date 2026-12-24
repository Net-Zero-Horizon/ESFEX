"""The wind and solar wizards from their controls to the development zones and
the profiles of the units, with windrex's and solarex's own analyses.

The packages' analyses and ESFEX's steps had drifted apart: the wind one ended
in an error and the solar one brought no map, and no test ran a wizard.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtWidgets")

HOURS = np.arange(8760)
STAMPS = list(pd.date_range("2022-01-01", periods=8760, freq="h").strftime("%Y-%m-%dT%H:%M"))
BOUNDS = (18.0, -77.5, 18.6, -76.5)
TRIANGLE = [(18.0, -77.5), (18.6, -77.5), (18.0, -76.5)]


class _Map:
    """Takes any call of the map and keeps its name."""

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        return lambda *a, **k: self.calls.append(name)


@pytest.fixture
def weather(monkeypatch):
    """A windier and sunnier north, asked for by ``(kind, source)``."""
    import solarex.data.lulc
    import solarex.data.sources
    import solarex.data.terrain
    import windrex.data.lulc
    import windrex.data.sources
    import windrex.data.terrain

    asked = set()

    def wind(lat, lon, year, hub_height, source, return_direction=False):
        asked.add(("wind", source, hub_height))
        speed = 6.0 + 10 * (lat - 18.0) + np.sin(HOURS / 24 * 2 * np.pi)
        return (speed, np.full(8760, 90.0), STAMPS) if return_direction else speed

    def solar(lat, lon, year, source):
        asked.add(("solar", source))
        day = np.clip(np.sin((HOURS % 24 - 11) / 12 * np.pi), 0, 1)     # UTC
        return day * (700 + 300 * (lat - 18.0)), np.full(8760, 25.0), STAMPS

    monkeypatch.setattr(windrex.data.sources, "fetch_wind", wind)
    monkeypatch.setattr(solarex.data.sources, "fetch_solar", solar)
    for package in (windrex, solarex):
        monkeypatch.setattr(package.data.terrain, "fetch_terrain",
                            lambda pts, *a, **k: ([10.0] * len(pts), [1.0] * len(pts)))
        monkeypatch.setattr(package.data.lulc, "fetch_land_cover",
                            lambda pts, *a, **k: ([0.7] * len(pts), [0.5] * len(pts)))
    return asked


def _wizard(kind, monkeypatch):
    if kind == "wind":
        from esfex.visualization.workflows import wind_steps as steps
        from esfex.visualization.workflows.wind_wizard import WindWizard as Wizard
        loader = steps._TurbineLoaderThread
    else:
        from esfex.visualization.workflows import solar_pv_steps as steps
        from esfex.visualization.workflows.solar_pv_wizard import SolarPVWizard as Wizard
        loader = steps._ModuleLoaderThread
    from PySide6.QtWidgets import QMessageBox

    from esfex.visualization.workflows import _qt_adapters as qa

    monkeypatch.setattr(loader, "start", loader.run)              # without threads
    monkeypatch.setattr(qa._AnalysisThread, "start", qa._AnalysisThread.run)
    monkeypatch.setattr(QMessageBox, "critical", lambda *a: pytest.fail(a[-1]))
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: pytest.fail(a[-1]))
    wizard = Wizard(_Map())
    monkeypatch.setattr(wizard._step_domain, "get_bounds", lambda: BOUNDS)
    monkeypatch.setattr(wizard._step_domain, "is_valid", lambda: True)
    return wizard


@pytest.mark.usefixtures("qapp")
@pytest.mark.parametrize("source", ["open_meteo", "era5"])
@pytest.mark.parametrize("kind", ["wind", "solar"])
def test_a_wizard_runs_from_the_domain_to_the_profiles(
        kind, source, weather, monkeypatch, tmp_path):
    wizard = _wizard(kind, monkeypatch)
    config, results = wizard._step_config, wizard._step_results
    combo = config._combo_data_source
    assert [combo.itemData(i) for i in range(combo.count())] == [
        "open_meteo", "era5", "nasa_power", "era5_atlite"]
    combo.setCurrentIndex(combo.findData(source))
    config._spin_grid_res.setValue(0.2)
    config._spin_min_cf.setValue(0.05)
    # Each installation brings its capacity density, which can be changed
    usual = []
    for installation in (1, 0):
        config._combo_install.setCurrentIndex(installation)
        usual.append(config._spin_density.value())
    assert usual == ([2.0, 3.0] if kind == "wind" else [30.0, 5.1])
    config._spin_density.setValue(4.0)
    if kind == "wind":
        config._spin_hub_height.setValue(110)

    cells = {}
    for name, polygon in (("box", None), ("triangle", TRIANGLE)):
        monkeypatch.setattr(wizard._step_domain, "get_polygon", lambda p=polygon: p)
        wizard._step_analysis._run_analysis()
        summary = wizard._step_analysis.get_summary()
        cells[name] = summary.total_cells
        assert len(summary.results_gdf) == len(summary.hourly_data) == summary.total_cells
    assert 0 < cells["triangle"] < cells["box"]
    assert weather == {("wind", source, 110) if kind == "wind" else ("solar", source)}
    best = summary.results_gdf.loc[summary.results_gdf["mcda_score"].idxmax()]
    assert best.geometry.y == pytest.approx(summary.results_gdf.geometry.y.max())

    wizard._current_step = 1
    wizard._go_next()                                             # to the results
    results._show_results_on_map()
    added = []
    monkeypatch.setattr(results, "_model", SimpleNamespace(
        state=SimpleNamespace(nodes=[]), add_zone=lambda **k: added.append(k)))
    results._generate_zones()
    zones = results._zones_gdf
    assert len(zones) and any(c.startswith("show_") for c in wizard._map_widget.calls)
    # Half of the land is suitable, at 4 MW/km²; the system gets that limit
    assert (zones["area_km2"] > 0).all()
    np.testing.assert_allclose(zones["total_capacity_mw"], 4.0 * 0.5 * zones["area_km2"])
    assert [z["max_capacity_mw"] for z in added] == list(zones["total_capacity_mw"])
    wizard._go_next()                                             # to the refinement

    if kind == "wind":
        from esfex.visualization.workflows.wind_advanced_steps import (
            _WindProfileWorker as Worker,
        )
    else:
        from esfex.visualization.workflows.solar_pv_advanced_steps import (
            _SolarProfileWorker as Worker,
        )
    lat, lon = min(summary.hourly_data)
    unit = {"lat": lat, "lon": lon, "node": 0, "instance_id": "u_0"}
    profiles = []
    for name, hourly in (("cell", summary.hourly_data), ("own", {})):
        worker = Worker({"u": [unit]}, hourly, config.get_config(), str(tmp_path / name), 2022)
        worker.error.connect(pytest.fail)
        worker.run()
        profiles.append(np.loadtxt(tmp_path / name / "u_availability.csv", delimiter=","))
    # A unit's profile is that of its cell, from the analysis or downloaded.
    np.testing.assert_allclose(*profiles, atol=1e-6)
    cell = summary.results_gdf[(summary.results_gdf.geometry.y == lat)
                               & (summary.results_gdf.geometry.x == lon)]
    assert profiles[0].mean() == pytest.approx(cell["capacity_factor"].iloc[0], abs=1e-3)


def test_a_failed_analysis_says_why(qapp, monkeypatch):
    import windrex
    from windrex import MCDAConfig, WindConfig

    from esfex.visualization.workflows._qt_adapters import QtWindAnalyzer

    def fail(self, on_progress=None):
        raise RuntimeError("no weather")

    monkeypatch.setattr(windrex.WindAnalyzer, "run", fail)
    thread = QtWindAnalyzer(BOUNDS, WindConfig(), MCDAConfig())
    done, failed = [], []
    thread.finished.connect(done.append)
    thread.error.connect(failed.append)
    thread.run()
    assert failed == ["no weather"] and not done
