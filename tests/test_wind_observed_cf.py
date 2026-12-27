"""A wind farm's observed capacity factor corrects its weather profile.

Reanalysis wind misses the speed-up on the ridges and capes where wind farms
stand (finding 7 of the Caribbean case: two Jamaican farms got 7.7 % and
3.5-11 % against about 30 % produced). The availability generator takes the
observed annual capacity factor of a wind generator and multiplies the hourly
wind speed by the one factor that gives it over the generated years. The
Studio's dialog also listed one row per node (``wind_n0``) and asked the
generator for those names, so it generated nothing; it lists one row per unit.
"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest
import typer

from esfex.plugins.availability_generator import generator as G
from esfex.plugins.availability_generator.cli_commands import parse_annual_cf
from esfex.plugins.availability_generator.sources import SOURCES
from windrex.core.capacity_factor import _resolve_power_curve, _wind_speed_to_hourly_cf

CURVE = _resolve_power_curve(None, None, 3.0, None)


def to_cf(ws):
    return _wind_speed_to_hourly_cf(ws, *CURVE)


def _speeds(mean, seed):
    """A calm site's hourly wind (Weibull, k = 2), below 11 m/s."""
    rng = np.random.default_rng(seed)
    return np.minimum(mean / 0.886 * rng.weibull(2.0, 8760), 11.0)


def _config(rated=(50.0,), fuel="Wind", name="farm"):
    coords = [SimpleNamespace(latitude=18.0, longitude=-77.5 - i) for i in range(len(rated))]
    gen = SimpleNamespace(fuel=fuel, type="Renewable", rated_power=list(rated))
    system = SimpleNamespace(generators={name: gen},
                             nodes=SimpleNamespace(node_coordinates=coords))
    return SimpleNamespace(systems={"Island": system})


@pytest.fixture
def weather(monkeypatch):
    """Hub-height wind by (longitude, year), no download."""
    means = {}

    def fake(lat, lon, year, data_source, hub_height):
        return _speeds(means.get((lon, year), 3.2), seed=int(year * 10 - lon))

    monkeypatch.setattr(G, "_hub_wind_speeds", fake)
    monkeypatch.setattr(G, "compute_wind_hourly_cf",
                        lambda lat, lon, year, *a, **k: to_cf(fake(lat, lon, year, "", 80)))
    return means


def _generate(tmp_path, cfg, years, **kw):
    out = G.generate_availability_profiles(cfg, years, tmp_path, model_clock="UTC", **kw)
    (path,) = out.values()
    data = np.loadtxt(path, delimiter=",")
    return data.reshape(len(years) * 8760, -1)


def test_the_profile_has_the_observed_capacity_factor(tmp_path, weather):
    plain = _generate(tmp_path / "a", _config(), [2023])[:, 0]
    fixed = _generate(tmp_path / "b", _config(), [2023], annual_cf={"farm": 0.30})[:, 0]
    assert plain.mean() < 0.10
    assert fixed.mean() == pytest.approx(0.30, abs=1e-6)
    # Faster wind every hour: no hour loses output, the calm hours stay calm
    assert (fixed >= plain - 1e-12).all()
    assert fixed.max() <= 1.0


def test_the_factor_is_fitted_over_all_the_years(tmp_path, weather):
    weather[(-77.5, 2022)] = 2.6
    weather[(-77.5, 2023)] = 3.8
    cf = _generate(tmp_path, _config(), [2022, 2023], annual_cf={"Island/farm": 0.30})[:, 0]
    assert cf.mean() == pytest.approx(0.30, abs=1e-6)
    # Each year keeps its own weather: the windier year gives more
    assert cf[:8760].mean() < 0.30 < cf[8760:].mean()


def test_each_node_is_calibrated_on_its_own_weather(tmp_path, weather):
    weather[(-77.5, 2023)] = 2.5
    weather[(-78.5, 2023)] = 4.5
    cf = _generate(tmp_path, _config(rated=(30.0, 20.0)), [2023], annual_cf={"farm": 0.25})
    assert cf.mean(axis=0) == pytest.approx([0.25, 0.25], abs=1e-6)


def test_without_an_observed_capacity_factor_the_profile_is_the_weathers(tmp_path, weather):
    other = _generate(tmp_path / "a", _config(), [2023], annual_cf={"another_farm": 0.3})
    plain = _generate(tmp_path / "b", _config(), [2023])
    np.testing.assert_array_equal(other, plain)


@pytest.mark.parametrize("source", SOURCES)
def test_the_wind_speeds_come_from_the_chosen_source(tmp_path, monkeypatch, source):
    asked = []

    def fetch(lat, lon, year, hub_height, source):
        asked.append((source, hub_height))
        return _speeds(3.2, seed=1)

    monkeypatch.setattr(G, "fetch_wind", fetch)
    monkeypatch.setattr(G, "download_shared", lambda *a: None)
    cf = _generate(tmp_path, _config(), [2023], data_source=source, annual_cf={"farm": 0.3},
                   wind_params={"hub_height": 90})
    assert asked == [(source, 90)]
    assert cf.mean() == pytest.approx(0.3, abs=1e-3)


@pytest.mark.parametrize("value", [0.0, 1.0, 1.3])
def test_a_capacity_factor_outside_0_1_is_refused(tmp_path, weather, value):
    with pytest.raises(ValueError, match="between 0 and 1"):
        G.generate_availability_profiles(_config(), [2023], tmp_path, model_clock="UTC",
                                         annual_cf={"farm": value})


def test_a_capacity_factor_no_factor_reaches_stops_with_a_message():
    with pytest.raises(ValueError, match="no factor on the wind speeds"):
        G.wind_speed_factor(np.zeros(8760), 0.3, to_cf)


def test_the_smallest_factor_is_taken():
    # A steady 10 m/s: x0.9 or so gives half output; past the cut-out speed
    # (x2.5) output falls to zero again, so a later factor would also do
    k = G.wind_speed_factor(np.full(100, 10.0), 0.5, to_cf)
    assert 10.0 * k < 13.0
    assert to_cf(np.full(1, 10.0 * k))[0] == pytest.approx(0.5, abs=1e-6)


def test_the_cli_reads_key_value_pairs():
    assert parse_annual_cf("farm_a=0.30, farm_b=0.275") == {"farm_a": 0.30, "farm_b": 0.275}
    for bad in ("farm_a", "farm_a=x", "farm_a=1.2", "=0.3"):
        with pytest.raises(typer.BadParameter):
            parse_annual_cf(bad)


def test_the_dialog_lists_one_row_per_unit(qapp):
    from PySide6.QtWidgets import QWidget

    from esfex.plugins.availability_generator.gui_dialog import AvailabilityDialog
    from esfex.visualization.data.gui_model import GuiGeneratorInstance, GuiSystemState

    def unit(key, node, fuel="Wind"):
        return GuiGeneratorInstance(instance_id=f"{key}_n{node}", unit_key=key, name=key,
                                    gen_type="Renewable", fuel=fuel, node=node, rated_power=10.0)

    state = GuiSystemState(name="Island", generators={
        g.instance_id: g for g in (unit("farm", 0), unit("farm", 2), unit("pv", 1, "Solar"))})
    parent = QWidget()
    parent._all_states = {"Island": state}
    dlg = AvailabilityDialog(parent)
    table = dlg._gen_table
    rows = {table.item(r, 1).text(): (table.item(r, 4).text(), table.cellWidget(r, 5))
            for r in range(table.rowCount())}
    assert {k: v[0] for k, v in rows.items()} == {"farm": "0, 2", "pv": "1"}
    assert rows["farm"][1].isEnabled() and not rows["pv"][1].isEnabled()
