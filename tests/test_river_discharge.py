"""Hydro availability of the Grid Builder follows the plant's river.

The profile of every hydro unit came from one curve drawn from the latitude:
north of 10° N it peaked in late May and bottomed in November, in the Alps as
in the Caribbean, where the wet season runs from May to October. With weather
data the season now comes from the daily discharge of the plant's river in the
weather year (GloFAS through Open-Meteo's Flood API); without it the unit
gets its annual capacity factor, flat.

The discharge is that of the grid cell the plant is in, the nearest cell, as
atlite reads GloFAS. A cell with no flow in the year leaves the plant without
a profile, as a wind or solar unit without weather data.

Nothing here reaches the network: ``requests.get`` or the cell download is
replaced, and the cache is a temporary directory.
"""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import numpy as np
import pytest

import esfex.plugins.availability_generator.grid_builder_hook as gbh
import esfex.plugins.availability_generator.open_meteo_weather as om
import esfex.plugins.availability_generator.river_discharge as rd
from esfex.plugins.availability_generator.synthetic_cf import (
    HYDRO_ANNUAL_CF,
    compute_synthetic_cf,
)
from esfex.utils.model_clock import ModelClock

UTC = ModelClock("UTC", 0.0)


@pytest.fixture(autouse=True)
def _isolated_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("ESFEX_WEATHER_CACHE", str(tmp_path / "weather"))


class _Resp:
    def __init__(self, status, payload=None):
        self.status_code = status
        self._payload = payload or {}
        self.headers = {}

    def json(self):
        return self._payload


def _days(year):
    day = dt.date(year, 1, 1)
    while day.year == year:
        yield day
        day += dt.timedelta(days=1)


def _payload(year, flow_of_day):
    """A Flood API answer: one value per day of *year* (None = no data)."""
    days = list(_days(year))
    return {"daily": {"time": [d.isoformat() for d in days],
                      "river_discharge": [flow_of_day(d) for d in days]}}


def _wet_from(first_month, last_month, wet=30.0, dry=3.0):
    """Daily flow (365 values) of a river with one wet season."""
    return np.asarray([wet if first_month <= d.month <= last_month else dry
                       for d in _days(2023)])


def _monthly_mean(hourly):
    edges = np.cumsum([0, 31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]) * 24
    return np.asarray([hourly[a:b].mean() for a, b in zip(edges[:-1], edges[1:])])


def _hydro(lat, lon, rated=50.0):
    return SimpleNamespace(latitude=lat, longitude=lon, fuel="Hydro",
                           rated_power=rated, availability_file=None)


# ── The cell and the download ───────────────────────────────────────


@pytest.mark.parametrize("site, cell", [
    ((22.08, -80.06), (22.075, -80.075)),      # Hanabanilla
    ((46.8249, 9.4251), (46.825, 9.425)),      # Alpine Rhine
    ((-3.82, -49.62), (-3.825, -49.625)),      # south of the equator
    ((0.01, 0.01), (0.025, 0.025)),
])
def test_site_maps_to_the_centre_of_its_discharge_cell(site, cell):
    assert rd.discharge_cell(*site) == cell


def test_discharge_is_downloaded_once_and_cached(tmp_path, monkeypatch):
    import requests
    calls = []

    def get(url, params=None, timeout=None):
        calls.append((url, params))
        return _Resp(200, _payload(2023, lambda d: 10.0 + d.month))

    monkeypatch.setattr(requests, "get", get)
    lim = om.MinuteRateLimiter()
    daily = rd.fetch_cell_discharge(22.075, -80.075, 2023, lim, tmp_path)
    assert daily.shape == (365,)
    assert daily[0] == 11.0 and daily[-1] == 22.0
    url, params = calls[0]
    assert url == rd.FLOOD_URL
    assert params["daily"] == "river_discharge"
    assert (params["start_date"], params["end_date"]) == ("2023-01-01", "2023-12-31")

    monkeypatch.setattr(requests, "get",
                        lambda *a, **k: pytest.fail("should hit the cache"))
    again = rd.fetch_cell_discharge(22.075, -80.075, 2023, lim, tmp_path)
    np.testing.assert_array_equal(again, daily)


def test_leap_day_is_left_out(tmp_path, monkeypatch):
    import requests
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp(200, _payload(
        2024, lambda d: 999.0 if (d.month, d.day) == (2, 29) else 5.0)))
    daily = rd.fetch_cell_discharge(18.475, -70.325, 2024,
                                    om.MinuteRateLimiter(), tmp_path)
    assert daily.shape == (365,)
    assert daily.max() == 5.0


def test_year_before_the_record_is_no_data(tmp_path, monkeypatch):
    """The service answers a year before its record with empty days: that is
    no data, and nothing is cached for it."""
    import requests
    monkeypatch.setattr(requests, "get",
                        lambda *a, **k: _Resp(200, _payload(1990, lambda d: None)))
    with pytest.raises(RuntimeError, match="no river discharge"):
        rd.fetch_cell_discharge(22.075, -80.075, 1990,
                                om.MinuteRateLimiter(), tmp_path)
    assert not list(tmp_path.glob("discharge_1990_*"))


def test_year_with_missing_days_is_no_data(tmp_path, monkeypatch):
    import requests
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp(200, _payload(
        2023, lambda d: None if d.month == 12 else 5.0)))
    with pytest.raises(RuntimeError, match="no river discharge"):
        rd.fetch_cell_discharge(22.075, -80.075, 2023,
                                om.MinuteRateLimiter(), tmp_path)


def test_discharge_request_is_billed_like_a_year_of_weather():
    # More than two weeks of data count as several calls, whatever the variable
    assert rd.year_request_cost(2023) == pytest.approx(365 / 14)
    assert rd.year_request_cost(2024) == pytest.approx(366 / 14)


# ── From discharge to capacity factor ───────────────────────────────


def test_profile_keeps_the_annual_factor_and_takes_the_river_season():
    cf = rd.discharge_cf(_wet_from(5, 10), HYDRO_ANNUAL_CF)
    assert cf.shape == (8760,)
    assert cf.mean() == pytest.approx(HYDRO_ANNUAL_CF, abs=1e-9)
    assert cf.min() >= 0.0 and cf.max() <= 1.0
    monthly = _monthly_mean(cf)
    assert monthly[4:10].min() > 3 * monthly[[0, 1, 2, 3, 10, 11]].max()
    # flat within each day
    np.testing.assert_array_equal(cf.reshape(365, 24).std(axis=1), np.zeros(365))


def test_flow_above_the_rated_flow_is_spilled_and_the_energy_kept():
    """A flashy river: scaling the flow to the annual factor and then cutting
    at rated power would lose the energy above the cut. The rated flow is the
    one that keeps the annual factor after the cut."""
    flow = np.full(365, 1.0)
    flow[100:130] = 200.0
    cf = rd.discharge_cf(flow, 0.45)
    assert cf.max() == pytest.approx(1.0)
    assert cf.mean() == pytest.approx(0.45, abs=1e-9)
    assert np.unique(np.round(cf, 9)).size == 2    # floods at rated power, the rest equal


def test_river_that_runs_part_of_the_year_gives_rated_power_on_those_days():
    flow = np.zeros(365)
    flow[150:223] = 4.0          # 73 days = 20 % of the year
    cf = rd.discharge_cf(flow, 0.45)
    assert cf.mean() == pytest.approx(0.20)
    assert cf.reshape(365, 24)[150:223].min() == 1.0


def test_steady_river_gives_a_flat_profile():
    np.testing.assert_allclose(rd.discharge_cf(np.full(365, 7.0), 0.45), 0.45)


@pytest.mark.parametrize("flow", [np.zeros(365), np.array([]),
                                  np.r_[np.full(364, 2.0), np.nan]])
def test_river_without_flow_has_no_profile(flow):
    with pytest.raises(ValueError):
        rd.discharge_cf(flow, 0.45)


# ── The Grid Builder's availability step ────────────────────────────


def _serve(monkeypatch, flows):
    """Replace the cell download: ``flows`` maps a cell to its daily flow."""
    calls = []

    def fake(lat, lon, year, limiter, cache_dir, stop):
        calls.append((lat, lon, year))
        flow = flows[(lat, lon)]
        if isinstance(flow, Exception):
            raise flow
        return flow

    monkeypatch.setattr(rd, "fetch_cell_discharge", fake)
    return calls


def test_same_latitude_opposite_seasons(tmp_path, monkeypatch):
    """Two plants on one parallel, one in a basin that is wet from May to
    October and one in a basin that is wet from November to April: each takes
    the season of its own river. The curve by latitude gave both the same."""
    gens = {"summer": _hydro(22.08, -80.06), "winter": _hydro(22.08, 30.02)}
    calls = _serve(monkeypatch, {
        (22.075, -80.075): _wet_from(5, 10),
        (22.075, 30.025): np.where(_wet_from(5, 10) > 3.0, 3.0, 30.0),
    })
    written = gbh.generate_for_grid_build(
        SimpleNamespace(generators=gens), tmp_path, use_weather_data=True,
        weather_year=2023, model_clock=UTC)
    assert sorted(written) == ["summer", "winter"]
    assert sorted(calls) == [(22.075, -80.075, 2023), (22.075, 30.025, 2023)]
    summer = _monthly_mean(np.loadtxt(written["summer"]))
    winter = _monthly_mean(np.loadtxt(written["winter"]))
    assert summer[6] > 3 * summer[0]
    assert winter[0] > 3 * winter[6]
    for gid in ("summer", "winter"):
        assert np.loadtxt(written[gid]).mean() == pytest.approx(HYDRO_ANNUAL_CF, abs=1e-5)


def test_plant_takes_the_discharge_of_its_own_cell(tmp_path, monkeypatch):
    """The Tucuruí dam: its coordinates fall in the cell beside the one the
    grid routes the Tocantins through. The plant's own cell is the one read,
    and no other (a mapping without that cell would raise KeyError)."""
    own = (-3.825, -49.625)
    calls = _serve(monkeypatch, {own: _wet_from(1, 5)})
    gens = {"tucurui": _hydro(-3.8317, -49.6467, 8370.0)}
    written = gbh.generate_for_grid_build(
        SimpleNamespace(generators=gens), tmp_path, use_weather_data=True,
        weather_year=2010, model_clock=UTC)
    assert calls == [(*own, 2010)]
    monthly = _monthly_mean(np.loadtxt(written["tucurui"]))
    assert monthly[:5].min() > 3 * monthly[5:].max()


def test_units_of_one_cell_share_one_request(tmp_path, monkeypatch):
    gens = {"u1": _hydro(18.4801, -70.3299, 26.0),
            "u2": _hydro(18.4899, -70.3201, 26.0),     # same 0.05° cell
            "far": _hydro(19.3250, -70.7250, 48.0)}
    calls = _serve(monkeypatch, {(18.475, -70.325): _wet_from(5, 11),
                                 (19.325, -70.725): _wet_from(9, 12)})
    written = gbh.generate_for_grid_build(
        SimpleNamespace(generators=gens), tmp_path, use_weather_data=True,
        model_clock=UTC)
    assert len(calls) == 2 and len(written) == 3
    np.testing.assert_array_equal(np.loadtxt(written["u1"]), np.loadtxt(written["u2"]))


def test_hydro_profile_is_on_the_model_clock(tmp_path, monkeypatch):
    """The discharge days are UTC days: on a clock five hours behind, the
    first wet day starts at 19:00 of the day before."""
    flow = np.full(365, 1.0)
    flow[180:] = 50.0
    _serve(monkeypatch, {(22.075, -80.075): flow})
    gens = {"h": _hydro(22.08, -80.06)}
    state = SimpleNamespace(generators=gens)
    utc = np.loadtxt(gbh.generate_for_grid_build(
        state, tmp_path / "utc", use_weather_data=True, model_clock=UTC)["h"])
    local = np.loadtxt(gbh.generate_for_grid_build(
        state, tmp_path / "local", use_weather_data=True,
        model_clock=ModelClock("UTC-05:00", -5.0))["h"])
    step_utc = int(np.argmax(utc == utc.max()))
    step_local = int(np.argmax(local == local.max()))
    assert step_utc == 180 * 24
    assert step_local == 180 * 24 - 5


def test_hydro_without_discharge_gets_no_profile(tmp_path, monkeypatch):
    """As for wind and solar: no data, no fabricated profile. The other
    units of the build are written."""
    gens = {"dry": _hydro(22.08, -80.06), "ok": _hydro(18.48, -70.33),
            "gas": SimpleNamespace(latitude=22.0, longitude=-80.0, fuel="Gas",
                                   rated_power=100.0, availability_file=None)}
    _serve(monkeypatch, {
        (22.075, -80.075): RuntimeError("Open-Meteo has no river discharge"),
        (18.475, -70.325): _wet_from(5, 10),
    })
    written = gbh.generate_for_grid_build(
        SimpleNamespace(generators=gens), tmp_path, use_weather_data=True,
        model_clock=UTC)
    assert sorted(written) == ["gas", "ok"]
    assert gens["dry"].availability_file is None
    assert not (tmp_path / "dry_availability.csv").exists()


def test_cell_dry_all_year_leaves_the_plant_without_a_profile(
        tmp_path, monkeypatch, caplog):
    """The plant's cell is not always the river's: in an arid basin the cell
    beside a large river can have no flow at all. No season can be read from
    it, so the plant gets no profile and the build names it."""
    gens = {"arid": _hydro(36.016, -114.737, 2080.0), "ok": _hydro(18.48, -70.33)}
    _serve(monkeypatch, {
        rd.discharge_cell(36.016, -114.737): np.zeros(365),
        (18.475, -70.325): _wet_from(5, 10),
    })
    with caplog.at_level("WARNING"):
        written = gbh.generate_for_grid_build(
            SimpleNamespace(generators=gens), tmp_path, use_weather_data=True,
            model_clock=UTC)
    assert sorted(written) == ["ok"]
    assert gens["arid"].availability_file is None
    assert any("without an availability profile" in r.getMessage()
               and "arid" in r.getMessage() for r in caplog.records)


def test_quota_exhausted_stops_the_discharge_requests(tmp_path, monkeypatch):
    monkeypatch.setenv("ESFEX_AVAILABILITY_WORKERS", "1")   # deterministic order
    calls = []

    def fake(lat, lon, year, limiter, cache_dir, stop):
        if stop.is_set():
            return None
        calls.append((lat, lon))
        raise om.OpenMeteoQuotaExhausted("Hourly API request limit exceeded.")

    monkeypatch.setattr(rd, "fetch_cell_discharge", fake)
    gens = {f"h{i}": _hydro(18.0 + i, -70.0) for i in range(5)}
    written = gbh.generate_for_grid_build(
        SimpleNamespace(generators=gens), tmp_path, use_weather_data=True,
        model_clock=UTC)
    assert written == {}
    assert len(calls) == 1


def test_discharge_comes_from_open_meteo_whatever_the_weather_backend(
        tmp_path, monkeypatch):
    calls = _serve(monkeypatch, {(22.075, -80.075): _wet_from(5, 10)})
    gens = {"h": _hydro(22.08, -80.06)}
    written = gbh.generate_for_grid_build(
        SimpleNamespace(generators=gens), tmp_path, use_weather_data=True,
        weather_source="nasa_power", model_clock=UTC)
    assert len(calls) == 1 and "h" in written


@pytest.mark.parametrize("lat", [46.8, 22.1, 5.0, -3.8, -41.0])
def test_without_weather_data_hydro_is_its_flat_annual_factor(tmp_path, monkeypatch, lat):
    """No river data, no season: the same flat factor at every latitude, as
    wind and solar get in that mode. No request is made."""
    monkeypatch.setattr(rd, "fetch_cell_discharge",
                        lambda *a, **k: pytest.fail("no download without weather data"))
    gens = {"h": _hydro(lat, 10.0)}
    written = gbh.generate_for_grid_build(
        SimpleNamespace(generators=gens), tmp_path, use_weather_data=False)
    cf = np.loadtxt(written["h"])
    assert cf.shape == (8760,)
    np.testing.assert_allclose(cf, HYDRO_ANNUAL_CF)


def test_synthetic_hydro_is_flat():
    np.testing.assert_allclose(compute_synthetic_cf("water"), HYDRO_ANNUAL_CF)


def test_hydro_fuels_are_the_hydro_kind():
    from esfex.visualization.workflows.grid_mapping_builder import _normalize_fuel_key
    for fuel in ("Hydro", "hydro", "Water"):
        assert gbh._profile_kind(_normalize_fuel_key(fuel)) == "hydro"
    assert gbh._profile_kind(_normalize_fuel_key("Gas")) == "synthetic"
