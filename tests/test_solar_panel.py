"""The PV panel is the same with every weather source, and at the right hour.

Open-Meteo and NASA POWER give the radiation on the horizontal plane; the tilt,
azimuth and tracking of the panel used to be ignored with both. Open-Meteo and
ERA5 stamp a radiation mean with the end of its hour, so their solar profiles
came one hour late.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pvlib = pytest.importorskip("pvlib")
pytest.importorskip("solarex")

from solarex.core.capacity_factor import _irradiance_to_hourly_cf  # noqa: E402

from esfex.plugins.availability_generator import solar_panel as sp  # noqa: E402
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


# ── Orientation ─────────────────────────────────────────────────────────


def test_default_tilt_is_atlites_rule():
    orientation = pytest.importorskip("atlite.pv.orientation")
    xr = pytest.importorskip("xarray")
    lats = np.array([-60.0, -33.0, -10.0, 0.0, 22.5, 25.0, 25.5, 43.0, 50.0, 51.0])
    rule = orientation.make_latitude_optimal()(
        None, xr.DataArray(np.radians(lats), dims="y", coords={"y": lats}), None)
    np.testing.assert_allclose([sp.default_tilt(v) for v in lats],
                               np.degrees(rule["slope"].values), atol=1e-9)
    np.testing.assert_allclose([sp.panel_orientation(v)[1] for v in lats],
                               np.degrees(rule["azimuth"].values))


def test_each_angle_is_as_given_or_its_default():
    assert sp.panel_orientation(20.0) == (pytest.approx(17.4), 180.0)
    assert sp.panel_orientation(-20.0) == (pytest.approx(17.4), 0.0)
    assert sp.panel_orientation(20.0, tilt=0.0) == (0.0, 180.0)
    assert sp.panel_orientation(20.0, azimuth=90.0) == (pytest.approx(17.4), 90.0)


# ── Irradiance on the panel ─────────────────────────────────────────────


@pytest.mark.parametrize("source", ["open_meteo", "nasa_power"])
def test_a_flat_panel_gets_the_horizontal_radiation(source):
    ghi, temp = _weather(source)
    cf = sp.panel_cf(ghi, temp, LAT, LON, 2023, source, tilt=0.0)
    if source == "open_meteo":
        ghi = np.roll(ghi, -1)
    np.testing.assert_allclose(
        cf, _irradiance_to_hourly_cf(ghi, temp, 0.20, -0.40, 45.0), atol=1e-9)


def test_the_hourly_plane_follows_the_sun_inside_the_hour():
    """Hourly means taken to the panel with the mid-hour sun, against the mean
    of the same split and transposition every ten minutes."""
    ghi, _ = _weather("nasa_power")
    zone = nominal_zone(LON)
    mid = pd.date_range("2023-01-01 00:30", periods=8760, freq="h", tz=zone)
    fine = pd.date_range("2023-01-01 00:05", periods=6 * 8760, freq="10min", tz=zone)
    sun = pvlib.solarposition.get_solarposition(fine, LAT, LON)
    ghi_fine = pvlib.clearsky.haurwitz(sun["apparent_zenith"])["ghi"].to_numpy()
    hourly = sp.plane_irradiance(ghi, LAT, LON, mid, 27.0, 180.0)
    means = sp.plane_irradiance(ghi_fine, LAT, LON, fine, 27.0, 180.0)
    means = means.reshape(-1, 6).mean(axis=1)
    assert hourly.sum() == pytest.approx(means.sum(), rel=0.01)
    noon = np.arange(8760) % 24 == 12
    np.testing.assert_allclose(hourly[noon], means[noon], rtol=0.02)


@pytest.mark.parametrize("source", ["open_meteo", "nasa_power"])
def test_orientation_and_tracking_change_the_factor(source):
    ghi, temp = _weather(source)

    def annual(**k):
        return sp.panel_cf(ghi, temp, LAT, LON, 2023, source, **k).mean()

    flat, default = annual(tilt=0.0), annual()
    north, east = annual(azimuth=0.0), annual(azimuth=90.0)
    assert north < east < default and default > 1.05 * flat
    one_axis, vertical, dual = (annual(tracking=t)
                                for t in ("horizontal", "vertical", "dual"))
    assert default < one_axis < dual and default < vertical < dual
    # An axis along the parallel follows the sun's height, not its course.
    assert annual(tracking="horizontal", azimuth=90.0) < one_axis


def test_the_southern_hemisphere_faces_north():
    ghi, temp = _weather("open_meteo", lat=-LAT)
    default = sp.panel_cf(ghi, temp, -LAT, LON, 2023, "open_meteo")
    south = sp.panel_cf(ghi, temp, -LAT, LON, 2023, "open_meteo", azimuth=180.0)
    assert default.mean() > 1.2 * south.mean()


def test_unknown_names_are_refused():
    with pytest.raises(ValueError, match="tracking"):
        sp.panel_cf(np.zeros(8760), np.zeros(8760), 0, 0, 2023, "open_meteo",
                    tracking="tilted")
    with pytest.raises(ValueError, match="source"):
        sp.solar_hourly_cf(0, 0, 2023, "era5")


# ── Hour ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("lon", [-79.5, 0.0, 137.0, 178.0])
def test_the_day_is_centred_on_solar_noon_with_each_source(lon):
    clock = ModelClock.from_zone(nominal_zone(lon))
    noon = 12.0 - (lon - 15.0 * round(lon / 15.0)) / 15.0
    on_clock = {}
    for source in ("open_meteo", "nasa_power"):
        cf = sp.panel_cf(*_weather(source, lon=lon), LAT, lon, 2023, source)
        on_clock[source] = weather_to_model_clock(cf, source, lon, clock, 2023)
        assert _day_centre(on_clock[source]) == pytest.approx(noon, abs=0.05)
    # The same weather, whichever way it is stamped. The year's ends differ:
    # a UTC year is not a year of the clock.
    a, b = (on_clock[s][24:-24] for s in ("open_meteo", "nasa_power"))
    np.testing.assert_allclose(a, b, atol=1e-3)


@pytest.mark.parametrize("year,hours", [(2023, 8760), (2024, 8784)])
def test_the_ends_of_the_year_and_the_leap_day(year, hours):
    """Radiation stamped ``k`` fills hour ``k - 1``; temperature stays."""
    ghi = np.zeros(hours)
    ghi[0], ghi[59 * 24], ghi[-1] = 100.0, 200.0, 300.0
    cf = sp.panel_cf(ghi, np.full(hours, 25.0), 0.0, 180.0, year, "open_meteo",
                     tilt=0.0, gamma_pmax=0.0)
    assert len(cf) == 8760
    at = {int(k): round(float(cf[k]), 6) for k in np.flatnonzero(cf)}
    assert at == {8759: 0.1, 59 * 24 - 1: 0.2, 8758: 0.3}

    cold = np.full(hours, 25.0)
    cold[12] = -15.0
    ghi = np.zeros(hours)
    ghi[13] = 500.0
    cf = sp.panel_cf(ghi, cold, 0.0, 0.0, year, "open_meteo", tilt=0.0)
    assert cf[12] == pytest.approx(
        _irradiance_to_hourly_cf([500.0], [-15.0], 0.20, -0.40, 45.0)[0])


def test_hours_left_out_by_the_source_stay_empty():
    """NASA POWER's fetch leaves out the hours without data."""
    ghi, temp = _weather("nasa_power")
    stamps = [t.strftime("%Y-%m-%dT%H:%M")
              for t in pd.date_range("2023-01-01", periods=8760, freq="h")]
    whole = sp.panel_cf(ghi, temp, LAT, LON, 2023, "nasa_power", stamps=stamps)
    keep = np.ones(8760, bool)
    keep[1000:1030] = False
    cf = sp.panel_cf(ghi[keep], temp[keep], LAT, LON, 2023, "nasa_power",
                     stamps=[s for s, k in zip(stamps, keep) if k])
    assert not cf[1000:1030].any()
    np.testing.assert_allclose(cf[keep], whole[keep])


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


def test_a_failed_download_is_all_zeros(monkeypatch):
    import solarex.data.open_meteo as om

    monkeypatch.setattr(om, "fetch_open_meteo_solar", lambda *a: None)
    cf = sp.solar_hourly_cf(LAT, LON, 2023, "open_meteo")
    assert cf.shape == (8760,) and not cf.any()


@pytest.mark.parametrize("given,passed", [
    ({}, (pytest.approx(0.76 * 35 + 0.31), 0.0, "none")),
    ({"tilt": 10.0, "azimuth": 45.0, "tracking": "vertical"}, (10.0, 45.0, "vertical")),
])
def test_era5_gets_the_panel_and_moves_one_hour(monkeypatch, given, passed):
    import solarex

    asked = []

    def era5(lat, lon, year, source, tilt, azimuth, tracking, **module):
        asked.append((source, tilt, azimuth, tracking))
        return np.arange(8760.0)

    monkeypatch.setattr(solarex, "compute_solar_hourly_cf", era5)
    cf = sp.solar_hourly_cf(-LAT, LON, 2023, "era5_atlite", **given)
    assert asked == [("era5_atlite", *passed)]
    assert cf[0] == 1.0 and cf[-1] == 0.0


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
            sp.solar_hourly_cf(LAT, LON, 2023, source, **(params or {})),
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
    np.testing.assert_allclose(
        gbh._compute_cf("solar", "Solar", unit, use_weather_data=True,
                        weather_year=2023, weather_source="open_meteo"), cell)


# ── Solar PV workflow ───────────────────────────────────────────────────


def _workflow_config(**k):
    from solarex.config import SolarConfig

    return SolarConfig(year=2023, grid_resolution=1.0, **k)


@pytest.mark.parametrize("source", ["open_meteo", "nasa_power"])
def test_the_workflow_analysis_and_profiles_use_the_panel(
        clear_sky_sources, monkeypatch, tmp_path, source):
    pytest.importorskip("PySide6")
    from solarex.config import MCDAConfig

    from esfex.visualization.workflows.solar_pv_advanced_steps import (
        _SolarProfileWorker,
    )
    from esfex.visualization.workflows.solar_pv_analyzer import (
        PanelAnalyzer,
        panel_params,
    )

    cfg = _workflow_config(orientation="custom", tilt=50.0, azimuth=200.0,
                           data_source=source)
    analyzer = PanelAnalyzer((34.0, 136.0, 36.0, 138.0), cfg, MCDAConfig(),
                             polygon=[(34.0, 136.0), (36.0, 136.0), (34.0, 138.0)])
    mean_cf, _, lats, lons = analyzer._compute_capacity_factors(lambda *a: None)
    want = sp.solar_hourly_cf(lats[0], lons[0], 2023, source, tilt=50.0, azimuth=200.0)
    assert mean_cf[0, 0] == pytest.approx(want.mean())
    assert np.isnan(mean_cf[1, 1]) and mean_cf.shape == (2, 2)   # out of the polygon

    # The profile of a unit: from the analysis's cell, and from its own download
    unit = {"lat": float(lats[0]), "lon": float(lons[0]), "node": 0,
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
            weather_to_model_clock(want, source, lons[0], "Asia/Tokyo", 2023), atol=1e-6)
    assert panel_params(_workflow_config())["tilt"] is None


def test_the_workflow_gives_atlite_the_default_orientation():
    pytest.importorskip("PySide6")
    from solarex.config import MCDAConfig

    from esfex.visualization.workflows.solar_pv_analyzer import PanelAnalyzer

    cfg = PanelAnalyzer((-36.0, 136.0, -34.0, 138.0),
                        _workflow_config(data_source="era5_atlite"),
                        MCDAConfig()).solar_config
    assert (cfg.orientation, cfg.azimuth) == ("custom", 0.0)
    assert cfg.tilt == pytest.approx(sp.default_tilt(-35.0))


def test_the_workflow_starts_its_analysis_with_a_polygon():
    """The step gives the polygon of the domain to the analysis thread."""
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    from esfex.visualization.workflows import solar_pv_analyzer as spa

    app = QApplication.instance() or QApplication([])
    assert app is not None
    thread = spa.QtPanelAnalyzer((0, 0, 1, 1), _workflow_config(), None, None,
                                 polygon=[(0, 0), (1, 0), (1, 1)])
    done, failed = [], []
    thread.finished.connect(done.append)
    thread.error.connect(failed.append)
    seen = {}

    class Fake:
        def __init__(self, *a, polygon=None):
            seen["polygon"] = polygon

        def run(self, on_progress):
            on_progress(50, "half")
            return "summary"

    original, spa.PanelAnalyzer = spa.PanelAnalyzer, Fake
    try:
        thread.run()
    finally:
        spa.PanelAnalyzer = original
    assert done == ["summary"] and not failed
    assert seen["polygon"] == [(0, 0), (1, 0), (1, 1)]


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
    assert message in result.output


@pytest.mark.usefixtures("qapp")
def test_the_wind_analysis_starts_and_stays_in_its_domain(monkeypatch):
    """Run passed the drawn polygon to an analyzer that did not take one."""
    import windrex.data.lulc
    import windrex.data.open_meteo
    import windrex.data.terrain
    from windrex.config import MCDAConfig, WindConfig

    from esfex.visualization.workflows._qt_adapters import QtWindAnalyzer

    monkeypatch.setattr(windrex.data.open_meteo, "fetch_open_meteo_wind",
                        lambda *_: (np.full(24, 8.0), None, None))
    monkeypatch.setattr(windrex.data.terrain, "fetch_terrain",
                        lambda pts, *_: ([0.0] * len(pts), [0.0] * len(pts)))
    monkeypatch.setattr(windrex.data.lulc, "fetch_lulc", lambda pts, *_: [0.5] * len(pts))
    seen, failed = [], []
    for polygon in (None, [(0.0, 0.0), (0.0, 1.0), (1.0, 0.0)]):
        thread = QtWindAnalyzer((0.0, 0.0, 1.0, 1.0), WindConfig(grid_resolution=0.25),
                                MCDAConfig(), polygon=polygon)
        thread.finished.connect(seen.append)
        thread.error.connect(failed.append)
        thread.run()
    assert not failed
    whole, triangle = (len(s.suitability_scores) for s in seen)
    assert 0 < triangle < whole
