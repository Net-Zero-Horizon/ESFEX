"""ESFEX's solar profiles use solarex's panel on every path, at the right hour.

Open-Meteo and NASA POWER give the radiation on the horizontal plane; the tilt,
azimuth and tracking of the panel used to be ignored with both. Open-Meteo and
ERA5 stamp a radiation mean with the end of its hour, so their solar profiles
came one hour late.
"""

from __future__ import annotations

import os
import re
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pvlib  # noqa: E402
from solarex.core.panel import panel_cf  # noqa: E402

from esfex.plugins.availability_generator.generator import solar_site_cf  # noqa: E402
from esfex.utils.model_clock import (  # noqa: E402
    ModelClock,
    nominal_zone,
    weather_to_model_clock,
)

LAT, LON = 35.0, 137.0


def _clear_sky(lat, lon, year, zone, ends):
    """``(ghi, temperature)`` of a cloudless year, hourly means in *zone*
    stamped with the end or the start of their hour."""
    hours = pd.date_range(f"{year}-01-01", f"{year}-12-31 23:00", freq="h", tz=zone)
    first = hours[0] - pd.Timedelta(hours=1 if ends else 0)
    fine = pd.date_range(first + pd.Timedelta(minutes=5), periods=6 * len(hours),
                         freq="10min")
    sun = pvlib.solarposition.get_solarposition(fine, lat, lon)
    ghi = pvlib.clearsky.haurwitz(sun["apparent_zenith"])["ghi"].to_numpy()
    return ghi.reshape(-1, 6).mean(axis=1), np.full(len(hours), 15.0)


def _weather(source, lat=LAT, lon=LON, year=2023):
    ends = source != "nasa_power"
    return _clear_sky(lat, lon, year, "UTC" if ends else nominal_zone(lon), ends)


def _day_centre(cf):
    day = cf.reshape(365, 24).mean(axis=0)
    return float((day * (np.arange(24) + 0.5)).sum() / day.sum())


# ── Hour ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("lon", [-79.5, 0.0, 137.0, 178.0])
def test_the_day_is_centred_on_solar_noon_with_each_source(lon):
    clock = ModelClock.from_zone(nominal_zone(lon))
    noon = 12.0 - (lon - 15.0 * round(lon / 15.0)) / 15.0
    on_clock = {}
    for source in ("open_meteo", "nasa_power"):
        cf = panel_cf(*_weather(source, lon=lon), LAT, lon, 2023, source)
        on_clock[source] = weather_to_model_clock(cf, source, lon, clock, 2023)
        assert _day_centre(on_clock[source]) == pytest.approx(noon, abs=0.05)
    # The same weather, whichever way it is stamped. The year's ends differ:
    # a UTC year is not a year of the clock.
    a, b = (on_clock[s][24:-24] for s in ("open_meteo", "nasa_power"))
    np.testing.assert_allclose(a, b, atol=1e-3)


# ── Every path ──────────────────────────────────────────────────────────


@pytest.fixture
def clear_sky_sources(monkeypatch):
    """solarex's downloads answer with a cloudless year."""
    import solarex.data.nasa_power as nasa
    import solarex.data.open_meteo as om

    def answer(source):
        def fetch(lat, lon, year):
            ghi, temp = _weather(source, lat, lon, year)
            stamps = [t.strftime("%Y-%m-%dT%H:%M") for t in
                      pd.date_range(f"{year}-01-01", periods=len(ghi), freq="h")]
            return ghi, temp, stamps
        return fetch

    monkeypatch.setattr(om, "fetch_open_meteo_solar", answer("open_meteo"))
    monkeypatch.setattr(nasa, "fetch_nasa_power_solar", answer("nasa_power"))


def test_each_angle_left_out_takes_its_own_default(clear_sky_sources):
    """An azimuth without a tilt used to be left aside by solarex's function."""
    def annual(**k):
        return solar_site_cf(LAT, LON, 2023, "open_meteo", **k).mean()

    assert annual() == annual(azimuth=180.0) > annual(azimuth=90.0) > annual(azimuth=0.0)
    assert annual(tilt=0.0) < annual()


@pytest.mark.parametrize("source", ["open_meteo", "nasa_power"])
def test_the_generator_uses_the_panel_with_each_source(clear_sky_sources, tmp_path, source):
    from esfex.plugins.availability_generator.generator import (
        generate_availability_profiles,
    )

    node = SimpleNamespace(latitude=LAT, longitude=LON)
    cfg = SimpleNamespace(systems={"s": SimpleNamespace(
        generators={"pv": SimpleNamespace(fuel="Solar", type="Renewable",
                                          rated_power=[50.0])},
        nodes=SimpleNamespace(node_coordinates=[node]))})
    saved = {}
    for name, params in (("default", None),
                         ("steep", {"tilt": 60.0, "azimuth": 150.0}),
                         ("dual", {"tracking": "dual"})):
        out = generate_availability_profiles(
            cfg, [2023], tmp_path / name, source, solar_params=params,
            model_clock="Asia/Tokyo")
        saved[name] = np.loadtxt(out["s/pv"])
        want = weather_to_model_clock(
            solar_site_cf(LAT, LON, 2023, source, **(params or {})),
            source, LON, "Asia/Tokyo", 2023)
        np.testing.assert_allclose(saved[name], want, atol=1e-6)
    assert _day_centre(saved["default"]) == pytest.approx(12 - 2 / 15, abs=0.05)
    assert saved["dual"].mean() > saved["default"].mean() > saved["steep"].mean()
    with pytest.raises(ValueError, match="tracking"):
        generate_availability_profiles(cfg, [2023], tmp_path, source,
                                       solar_params={"tracking": "both"})


def test_the_grid_builder_uses_the_same_factor(clear_sky_sources):
    from esfex.plugins.availability_generator import grid_builder_hook as gbh
    from esfex.plugins.availability_generator import open_meteo_weather as om

    ghi, temp = _weather("open_meteo")
    cell = om.solar_cf({"shortwave_radiation": ghi, "temperature_2m": temp},
                       LAT, LON, 2023)
    unit = SimpleNamespace(latitude=LAT, longitude=LON, rated_power=10.0)
    np.testing.assert_allclose(
        gbh._fetch_one_weather_cf("solar", unit, 2023, "open_meteo"), cell)


# ── Solar PV workflow ───────────────────────────────────────────────────


def _workflow_config(**k):
    from solarex.config import SolarConfig

    return SolarConfig(year=2023, grid_resolution=1.0, **k)


@pytest.mark.parametrize("source", ["open_meteo", "nasa_power"])
def test_the_workflow_analysis_and_profiles_use_the_panel(
        clear_sky_sources, monkeypatch, tmp_path, source):
    pytest.importorskip("PySide6")
    from solarex import MCDAConfig, SolarPVAnalyzer

    from esfex.visualization.workflows.geo_domain import domain_shapely
    from esfex.visualization.workflows.solar_pv_advanced_steps import (
        _SolarProfileWorker,
    )

    cfg = _workflow_config(orientation="custom", tilt=50.0, azimuth=200.0,
                           data_source=source)
    analyzer = SolarPVAnalyzer(
        (34.0, 136.0, 36.0, 138.0), cfg, MCDAConfig(),
        polygon=domain_shapely([(34.0, 136.0), (36.0, 136.0), (34.0, 138.0)]))
    cells = {(c["lat"], c["lon"]): c["capacity_factor"]
             for c in analyzer._compute_capacity_factors(lambda *a: None)}
    lat, lon = min(cells)
    want = solar_site_cf(lat, lon, 2023, source, tilt=50.0, azimuth=200.0)
    assert cells[lat, lon] == pytest.approx(want.mean())
    assert (lat + 1.0, lon + 1.0) not in cells and len(cells) >= 1   # out of the polygon

    # The profile of a unit: from the analysis's cell, and from its own download
    unit = {"lat": lat, "lon": lon, "node": 0,
            "instance_id": "u_0"}
    for name, hourly in (("cell", analyzer._hourly_data), ("own", {})):
        worker = _SolarProfileWorker({"u": [unit]}, hourly, cfg, str(tmp_path / name),
                                     2023, model_clock=ModelClock.from_zone("Asia/Tokyo"))
        errors = []
        worker.error.connect(errors.append)
        worker.run()
        assert not errors
        np.testing.assert_allclose(
            np.loadtxt(tmp_path / name / "u_availability.csv", delimiter=","),
            weather_to_model_clock(want, source, lon, "Asia/Tokyo", 2023), atol=1e-6)


# ── Controls ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("tracking,tilt,azimuth", [
    ("none", True, True), ("horizontal", False, True),
    ("vertical", True, False), ("dual", False, False)])
def test_controls_are_enabled_where_they_have_an_effect(
        monkeypatch, tracking, tilt, azimuth):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    from esfex.plugins.availability_generator.gui_dialog import AvailabilityDialog
    from esfex.visualization.workflows.solar_pv_steps import (
        _TRACKING_BY_INDEX,
        SolarPVConfigStep,
        _ModuleLoaderThread,
    )

    monkeypatch.setattr(_ModuleLoaderThread, "start", lambda self: None)
    dialog, step = AvailabilityDialog(), SolarPVConfigStep()
    try:
        dialog._tracking.setCurrentIndex(dialog._tracking.findData(tracking))
        step._combo_tracking.setCurrentIndex(_TRACKING_BY_INDEX.index(tracking))
        pairs = ((dialog._tilt_combo, dialog._tilt_value, dialog._azimuth),
                 (step._combo_orient, step._spin_tilt, step._spin_azimuth))
        for combo, tilt_box, azimuth_box in pairs:
            combo.setCurrentIndex(0)
            assert not tilt_box.isEnabled() and not azimuth_box.isEnabled()
            combo.setCurrentIndex(1)
            assert (tilt_box.isEnabled(), azimuth_box.isEnabled()) == (tilt, azimuth)
        assert step.get_config().tracking == tracking
    finally:
        for w in (dialog, step):
            getattr(w, "deleteLater", lambda: None)()
        app.processEvents()


@pytest.mark.parametrize("args,message", [
    (["--tracking", "both"], "--tracking"),
    (["--tracking", "dual", "--tilt", "20"], "--tilt"),
    (["--tracking", "vertical", "--azimuth", "90"], "--azimuth")])
def test_the_command_refuses_an_option_without_effect(tmp_path, args, message):
    from typer.testing import CliRunner

    from esfex.plugins.availability_generator.cli_commands import app

    config = tmp_path / "case.yaml"
    config.write_text("systems: {}\n")
    result = CliRunner().invoke(app, ["--config", str(config), *args])
    assert result.exit_code == 2
    # Without the colour codes, which Typer writes on GitHub's runners and
    # which split the name of the option
    assert message in re.sub(r"\x1b\[[0-9;]*m", "", result.output)
