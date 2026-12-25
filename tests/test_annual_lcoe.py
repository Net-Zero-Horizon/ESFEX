"""The LCOE of the results is a cost of the year, investment included.

The results file called ``lcoe`` an hourly operating cost with no
investment (a solar plant the master had just built: O&M alone), charged a
battery its bought energy twice over its losses, and next to it wrote a
VALLCOE of fixed weights on that number. The financial analysis charged each
technology its whole overnight cost, whatever part of its life the horizon
covers. Both now take the annuities the master charges.
"""

import logging
import os
import sys
from types import SimpleNamespace

import h5py
import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, "tests")
from test_lead_time import _orchestrator, _system, _tech  # noqa: E402
from test_runner import _create_orchestrator, _make_esfex_config  # noqa: E402
from test_zones import _make_battery_technology, _make_system_config, _make_technology  # noqa: E402

from esfex.bridge.adapters import MasterProblemAdapter  # noqa: E402
from esfex.config.schema import MasterProblemConfig, PenaltiesConfig, TemporalConfig  # noqa: E402
from esfex.models import financial_analysis as fa  # noqa: E402
from esfex.runner import Orchestrator, YearResults  # noqa: E402

YEAR = 8760


def _crf(rate, life):
    return rate * (1 + rate) ** life / ((1 + rate) ** life - 1)


# ── The annuity of a build ────────────────────────────────────────────


def test_annuity_factor_is_the_masters():
    assert fa.annuity_factor(0.05, 20) == pytest.approx(0.0802426)
    assert fa.annuity_factor(0.0, 20) == pytest.approx(1 / 20)
    # Without a positive life, the master's 40 years
    assert fa.annuity_factor(0.05, 0) == pytest.approx(_crf(0.05, 40))
    # Two years of works: half of it carries one year of interest, half two
    assert fa.annuity_factor(0.05, 20, 2) == pytest.approx(
        _crf(0.05, 20) * (1.05 + 1.05 ** 2) / 2)


def test_a_build_pays_while_it_is_in_service():
    assert [fa.within_life(2027, 3, y) for y in range(2026, 2031)] == [
        False, True, True, True, False]
    two = [(2025, 100.0, 2.0, 0), (2026, 50.0, 10.0, 0)]
    a, b = 100 * _crf(0.05, 2), 50 * _crf(0.05, 10)
    np.testing.assert_allclose(fa._annuities(two, [2025, 2026, 2027], 0.05), [a, a + b, b])
    # An unknown life leaves the years of the build without a figure
    np.testing.assert_array_equal(
        np.isnan(fa._annuities([(2026, 1.0, None, 0)], [2025, 2026], 0.05)), [False, True])


# ── The runner's figures ──────────────────────────────────────────────


def _unit(**kw):
    return SimpleNamespace(**{**dict(
        name="Gas", type="Non-renewable", rated_power=[10.0], fuel_cost=[1.0],
        fixed_cost=[8760.0], maintenance_cost=[0.5], start_up_cost=[0.0]), **kw})


def _bess(**kw):
    return SimpleNamespace(**{**dict(
        name="Li", type="Storage", MaxDischargePower=[5.0], fixed_cost=[8760.0],
        maintenance_cost=[0.5], efficiency_charge=[0.9], efficiency_discharge=[0.9]), **kw})


def _orch(tmp_path, generators=None, batteries=None):
    orch = _create_orchestrator(tmp_path=tmp_path)
    orch._num_nodes = 1
    orch.primary_system = SimpleNamespace(generators=generators or {},
                                          batteries=batteries or {})
    orch._gen_names = [g.name for g in (generators or {}).values()]
    orch._gen_num_units = [[1]] * len(orch._gen_names)
    orch._current_units_config = {}
    return orch


def _results(**kw):
    return YearResults(year=2025, objective=0.0, solve_time=0.0, feasible=True,
                       **{k: np.asarray(v, dtype=float) for k, v in kw.items()})


def test_what_exists_has_its_operating_cost_of_the_year(tmp_path):
    """Starts and fixed O&M count over the energy of the year, not hour by
    hour; a plant that delivers nothing has no LCOE."""
    orch = _orch(tmp_path, {"g": _unit(start_up_cost=[90.0]), "off": _unit(name="Off")})
    res = _results(gen_output=[[[2.0, 10.0]], [[0.0, 0.0]]],
                   gen_startup=[[[1.0, 0.0]], [[0.0, 0.0]]], prices=[[10.0, 20.0]])
    orch._compute_derived_metrics(res)
    # 10 MW × 8760 $/MW·yr over 2 h = 20 $, spread over 12 MWh
    np.testing.assert_allclose(res.operating_cost[0, 0], [1.5 + 20 / 12 + 45.0, 1.5 + 20 / 12])
    assert res.lcoe.shape == (2, 1)
    assert res.lcoe[0, 0] == pytest.approx(1.5 + (20 + 90) / 12)
    assert np.isnan(res.lcoe[1, 0])
    assert not hasattr(res, "vallcoe")


def test_a_plant_that_pumps_pays_what_it_pumps(tmp_path):
    orch = _orch(tmp_path, {"g": _unit(name="Hydro", fuel_cost=[0.0], fixed_cost=[0.0])})
    res = _results(gen_output=[[[0.0, 4.0]]], reservoir_pump=[[[5.0, 0.0]]],
                   prices=[[8.0, 20.0]])
    orch._compute_derived_metrics(res)
    assert res.lcoe[0, 0] == pytest.approx(0.5 + 5 * 8 / 4)
    np.testing.assert_allclose(res.operating_cost[0, 0], [0.0, 0.5])


def test_a_battery_pays_the_energy_it_buys_once(tmp_path):
    """10 MWh bought at 8 $ for 8.1 delivered: the losses are already in what
    it bought (it was divided by the round-trip efficiency too)."""
    orch = _orch(tmp_path, batteries={"b": _bess()})
    res = _results(bat_charge=[[[10.0, 0.0]]], bat_discharge=[[[0.0, 8.1]]],
                   prices=[[8.0, 100.0]])
    orch._compute_derived_metrics(res)
    fixed = 5.0 * 8760.0 * 2 / YEAR
    assert res.bat_lcoe.shape == (1, 1)
    assert res.bat_lcoe[0, 0] == pytest.approx((80 + 0.5 * 18.1 + fixed) / 8.1)
    # Without prices what it paid is not known
    res = _results(bat_charge=[[[10.0, 0.0]]], bat_discharge=[[[0.0, 8.1]]])
    orch._compute_derived_metrics(res)
    assert np.isnan(res.bat_lcoe[0, 0])


def test_failed_windows_leave_the_years_figures_whole(tmp_path):
    """Hourly outputs are NaN at the steps of a failed window; the LCOE is
    that of the steps that were dispatched."""
    orch = _orch(tmp_path, {"g": _unit()})
    full = _results(gen_output=[[[5.0, 5.0]]], prices=[[10.0, 20.0]])
    orch._compute_derived_metrics(full)
    part = _results(gen_output=[[[5.0, np.nan, 5.0]]], prices=[[10.0, np.nan, 20.0]])
    part.dispatched_mask = np.array([True, False, True])
    orch._compute_derived_metrics(part)
    np.testing.assert_allclose(part.lcoe, full.lcoe)
    np.testing.assert_allclose(part.operating_cost[0, 0], [3.5, np.nan, 3.5])


def _built(tmp_path, buses=None):
    """Gas (life 3, two years of works at node 1) and batteries (life 15) of
    a master of two nodes."""
    gas = _make_technology("Gas CC", "Gas", 2, tech_type="Non-renewable").model_copy(update=dict(
        invest_cost=[1000.0, 2000.0], lifetime=3, lead_time=2, fixed_cost=[0.0, 8760.0],
        maintenance_cost=[1.0, 2.0], fuel_cost=[10.0, 20.0]))
    li = _make_battery_technology("Li", 2).model_copy(update=dict(
        invest_cost_power=[100.0, 200.0], invest_cost_energy=[10.0, 20.0]))
    sysc = _make_system_config(num_nodes=2, technologies={"gas": gas},
                               battery_technologies={"li": li}, generators={}, batteries={})
    orch = Orchestrator(_make_esfex_config(sysc), output_dir=tmp_path)
    orch._num_nodes = 2
    if buses:
        orch.primary_system = orch.primary_system.model_copy(update={
            "buses": [SimpleNamespace(parent_node=n, demand_fraction=f) for n, f in buses]})
    return orch


BUILDS = {2025: {"tech_investment_power_0_0": 4.0, "tech_investment_power_0_1": 10.0},
          2027: {"tech_investment_power_0_1": 5.0, "bat_tech_investment_power_0_1": 3.0,
                 "bat_tech_investment_capacity_0_1": 12.0}}


def test_the_annuities_of_what_is_in_service(tmp_path):
    orch = _built(tmp_path)
    rate = orch.primary_system.discount_rate
    (gas,), (li,) = orch.primary_system.technologies, orch.primary_system.battery_technologies
    f = _crf(rate, 3) * ((1 + rate) + (1 + rate) ** 2) / 2
    g = _crf(rate, 15)
    for year, at0, at1, bat in ((2025, 4000 * f, 20000 * f, 0.0),
                                (2027, 4000 * f, 30000 * f, (600 + 240) * g),
                                (2028, 0.0, 10000 * f, (600 + 240) * g)):
        out = orch._investment_annuities({y: b for y, b in BUILDS.items() if y <= year}, year)
        np.testing.assert_allclose(out[f"inv_{gas}"], [at0, at1])
        np.testing.assert_allclose(out.get(f"inv_{li}", [0.0, 0.0]), [0.0, bat])


@pytest.mark.parametrize("buses", [None, [(0, 1.0), (1, 0.25), (1, 0.75)]])
def test_what_the_master_built_is_read_per_node(tmp_path, buses):
    """A built unit's lists follow the buses: node 1 has the second and third
    ones. Its capacity factor and costs took the second bus for the node."""
    orch = _built(tmp_path, buses)
    caps = {"tech": {1: np.array([4.0, 10.0])}, "bat_tech_power": {1: np.array([0.0, 3.0])},
            "bat_tech_capacity": {1: np.array([0.0, 12.0])},
            "bat_tech_power_rated": {1: np.array([0.0, 6.0])}}
    orch._current_units_config = units = orch._build_config_from_cumulative({}, caps)
    orch._rebuild_unit_names(units)
    (gas,), (li,) = orch.primary_system.technologies, orch.primary_system.battery_technologies
    orch._unit_annuities = {f"inv_{gas}": np.array([0.0, YEAR * 7.0]),
                            f"inv_{li}": np.array([0.0, YEAR * 9.0])}
    res = _results(gen_output=[[[0.0, 4.0], [5.0, 5.0]]], prices=[[1.0, 1.0], [8.0, 40.0]],
                   bat_charge=[[[0.0, 0.0], [2.0, 0.0]]], bat_discharge=[[[0.0, 0.0], [0.0, 1.5]]])
    orch._compute_derived_metrics(res)
    np.testing.assert_allclose(res.capacity_factor[0], [[0.0, 1.0], [0.5, 0.5]])
    # Fuel, O&M, 10 MW of fixed O&M (10 $/h) and 7 $/h of annuity over 5 MW
    np.testing.assert_allclose(res.operating_cost[0], [[0.0, 11.0], [24.0, 24.0]])
    np.testing.assert_allclose(res.lcoe[0], [11.0, 24.0 + 7.0 / 5])
    np.testing.assert_allclose(res.bat_capacity_factor[0], [[0.0, 0.0], [0.0, 0.25]])
    assert np.isnan(res.bat_lcoe[0, 0])
    assert res.bat_lcoe[0, 1] == pytest.approx((16.0 + 2 * 9.0) / 1.5)


def test_the_results_file_names_each_thing_for_what_it_is(tmp_path):
    orch = _built(tmp_path)
    orch._bus_to_node = None
    orch._current_units_config = units = orch._build_config_from_cumulative({}, {
        "tech": {1: np.array([4.0, 10.0])}, "bat_tech_power": {1: np.array([0.0, 3.0])},
        "bat_tech_capacity": {1: np.array([0.0, 12.0])}})
    orch._rebuild_unit_names(units)
    res = _results(gen_output=[[[0.0, 4.0], [5.0, 5.0]]], prices=[[1.0, 1.0], [8.0, 40.0]],
                   bat_charge=[[[0.0, 0.0], [2.0, 0.0]]], bat_discharge=[[[0.0, 0.0], [0.0, 1.5]]])
    orch._compute_derived_metrics(res)
    path = tmp_path / "out.h5"
    orch._initialize_hdf5(path, num_nodes=2, num_years=1, start_year=2025, end_year=2025)
    orch._append_year_to_hdf5(path, res)
    with h5py.File(path, "r") as f:
        y = f["detailed_results/year_2025_threshold_0"]
        assert not [k for k in y if "vallcoe" in k]
        (gas,), (li,) = y["lcoe"], y["battery_lcoe"]
        assert y["lcoe"][gas].shape == y["battery_lcoe"][li].shape == (2,)
        assert y["operating_cost"][gas].shape == (2, 2)
        np.testing.assert_allclose(y["lcoe"][gas], res.lcoe[0])
        conf = f["system_configuration"]
        assert conf.attrs["discount_rate"] == orch.primary_system.discount_rate
        assert conf["technologies/technology_0"].attrs["lifetime"] == 3
        assert conf["battery_technologies/battery_technology_0"].attrs["lifetime"] == 15


# ── The financial analysis ────────────────────────────────────────────


def _file(path, *, lifetimes=True):
    """Three years of two days. Solar: 10 MW of 2026 at 1 M$/MW (25 years,
    one of works); Li: 5 MW / 20 MWh of 2025 (2 years: retired in 2027) that buys 8 MWh a
    step at 10 $ for 6 at 60; gas of the config, on two nodes."""
    H = 48
    with h5py.File(path, "w") as f:
        f.attrs["temporal_resolution_hours"] = 1
        f.attrs["num_nodes"] = 2
        f.create_dataset("summary_results/year", data=[2025, 2026, 2027])
        sc = f.create_group("system_configuration")
        gens = sc.create_group("generators")
        gens.attrs["num_generators"] = 1
        gens.create_group("generator_0").attrs.update(
            name="Gas", fuel="Gas", type="Non-renewable", fuel_cost=30.0, fixed_cost=8760.0,
            maintenance_cost=1.0, start_up_cost="[96.0, 0.0]", rated_power="[20.0, 40.0]")
        tech = sc.create_group("technologies")
        tech.attrs["num_technologies"] = 1
        solar = tech.create_group("technology_0").attrs
        solar.update(name="Solar", fuel="Sun", type="Renewable", invest_cost="[1e6, 1e6]",
                     lead_time=1, fuel_cost="[0.0]", fixed_cost="[0.0]", maintenance_cost="[0.0]")
        bts = sc.create_group("battery_technologies")
        bts.attrs["num_battery_technologies"] = 1
        li = bts.create_group("battery_technology_0").attrs
        li.update(name="Li", invest_cost_power="[1e5, 1e5]", invest_cost_energy="[1e4, 1e4]",
                  lead_time=0, maintenance_cost="[0.5]", fixed_cost="[0.0]")
        if lifetimes:
            solar["lifetime"], li["lifetime"] = 25, 2
        day = np.tile(np.r_[np.zeros(12), np.ones(12)], 2)
        for year in (2025, 2026, 2027):
            y = f.create_group(f"detailed_results/year_{year}_threshold_0")
            y.attrs["year"] = year
            y.create_dataset("nodal_electricity_prices",
                             data=np.tile(np.where(day > 0, 10.0, 60.0), (2, 1)))
            gas = y.create_dataset("generation/Gas", data=np.full((2, H), 15.0))
            gas.attrs["rated_power"] = np.array([20.0, 40.0])
            start = y.create_dataset("gen_startup/Gas", data=np.zeros((2, H)))
            start[0, 0] = 2.0
            start.attrs["num_units"] = np.array([2, 4])
            if year > 2025:
                pv = y.create_dataset("generation/Investment Solar", data=[6.0 * day, 0.0 * day])
                pv.attrs["rated_power"] = np.array([10.0, 0.0])
            if year < 2027:
                for key, data in (("charge", 8.0 * day), ("discharge", 6.0 * (1 - day))):
                    ds = y.create_dataset(f"battery_{key}/Investment Li", data=[data, 0.0 * day])
                ds.attrs["rated_power"] = np.array([8.0, 0.0])
        root = f["detailed_results"]
        root["year_2026_threshold_0"].attrs["investment_tech_investment_power_0_0"] = 10.0
        root["year_2025_threshold_0"].attrs.update({
            "investment_bat_tech_investment_power_0_0": 5.0,
            "investment_bat_tech_investment_capacity_0_0": 20.0})
    return path


ASSUMED = fa.FinancialAssumptions(discount_rate=0.05, insurance_rate=0.0)
SHARE = 48 / YEAR
SOLAR = 1e7 * _crf(0.05, 25) * 1.05 * SHARE / 144   # over 2 × 12 h × 6 MW
LI = (7e5 * _crf(0.05, 2) * SHARE + 24 * 80 + 0.5 * 24 * 14) / 144
GAS = 31.0 + (60 * 48 + 96) / (30 * 48)             # 60 MW in service, two starts of a half


def test_each_technology_pays_its_annuities(tmp_path):
    tf = fa.compute_technology_financials(_file(tmp_path / "r.h5"), ASSUMED)
    solar, li, gas = tf["Investment Solar"], tf["Investment Li"], tf["Gas"]
    np.testing.assert_allclose(solar.annual_lcoe, [np.nan, SOLAR, SOLAR])
    assert solar.lcoe == pytest.approx(SOLAR)
    np.testing.assert_allclose(li.annual_lcoe, [LI, LI, np.nan])
    assert li.lcoe == li.lcos == pytest.approx(LI)
    np.testing.assert_allclose(gas.annual_lcoe, [GAS] * 3)
    assert gas.startup_cost_total == pytest.approx(3 * 96.0)
    assert solar.capex_total == 1e7 and li.capex_total == pytest.approx(7e5)
    # Over the MW in service of every node, in the simulated hours
    assert gas.capacity_factor == pytest.approx(30 / 60)
    assert solar.capacity_factor == pytest.approx(0.3)
    assert li.capacity_factor == pytest.approx(6 / 8 / 2)
    assert [t.installed_mw for t in (gas, solar, li)] == [60.0, 10.0, 8.0]


def test_the_system_pays_them_too(tmp_path):
    sf = fa.compute_system_financials(_file(tmp_path / "r.h5"), ASSUMED)
    d = 1.05 ** -np.arange(3)
    gen = np.array([1440.0, 1584.0, 1584.0])
    solar, li = np.array([0, 144.0, 144.0]), np.array([144.0, 144.0, 0])
    bought = 24 * 80
    cost = 1440 * GAS + solar * SOLAR + li * LI - np.array([1, 1, 0]) * bought
    assert sf.lcoe_system == pytest.approx((cost @ d) / (gen @ d))
    assert sf.investment_lcoe == pytest.approx(
        ((solar * SOLAR + li * LI) @ d) / ((solar + li) @ d))
    # The cash flow keeps the outlay
    assert sf.investment_capex == pytest.approx(1e7 + 7e5)


def test_a_file_without_lifetimes_says_so(tmp_path, caplog):
    path = _file(tmp_path / "old.h5", lifetimes=False)
    with caplog.at_level(logging.WARNING):
        tf = fa.compute_technology_financials(path, ASSUMED)
        sf = fa.compute_system_financials(path, ASSUMED)
    (warning,) = [r.message for r in caplog.records if "lifetimes" in r.message]
    assert "lifetimes={technology name: years}" in warning
    assert np.isnan([tf["Investment Solar"].lcoe, sf.lcoe_system, sf.investment_lcoe]).all()
    assert tf["Gas"].lcoe == pytest.approx(GAS)
    given = {"Solar": 25, "Li": 2}
    tf = fa.compute_technology_financials(path, ASSUMED, lifetimes=given)
    assert tf["Investment Solar"].lcoe == pytest.approx(SOLAR)
    whole = fa.compute_system_financials(_file(tmp_path / "new.h5"), ASSUMED)
    assert fa.compute_system_financials(path, ASSUMED, lifetimes=given).lcoe_system == \
        pytest.approx(whole.lcoe_system)


# ── The charts ────────────────────────────────────────────────────────


def _charts_file(path, hourly=False):
    """The file above with the runner's ``lcoe``; *hourly*: an older file,
    whose ``lcoe`` is an hourly operating cost."""
    _file(path)
    with h5py.File(path, "a") as f:
        for name, y in f["detailed_results"].items():
            for group, prefix in (("generation", ""), ("battery_discharge", "battery_")):
                for unit in y.get(group, {}):
                    value = [40.0, 70.0] if unit == "Gas" else [90.0, np.nan]
                    if hourly:
                        value = np.full((2, 48), 1.0)
                    y.create_dataset(f"{prefix}lcoe/{unit}", data=value)
            for unit, e in (("Gas", 1440.0), ("Investment Solar", 144.0)):
                if unit in y["generation"]:
                    y.create_group(f"technology_selling_prices/{unit}").attrs.update(
                        total_revenue=80.0 * e, total_generation=e, average_selling_price=80.0,
                        technology_type="x")
                    y[f"technology_selling_prices/{unit}"].create_dataset(
                        "prices_weights", data=np.zeros((1, 3)))
    return path


def test_the_performance_chart_weights_by_energy(tmp_path):
    pytest.importorskip("PySide6")
    from esfex.visualization.panels import results_charts as rc

    chart = rc.CFLcoeChart
    fake = SimpleNamespace(_build_gen_to_tech=chart._build_gen_to_tech,
                           _resolve_tech=chart._resolve_tech)
    years = [2025, 2026, 2027]
    out = chart._build_payload(fake, _charts_file(tmp_path / "r.h5"), years)
    cf = {(p["tech"], p["year"]): p["cf"] for p in out["cf_points"]}
    # Of every hour, not of those with sun
    assert cf[("Solar", 2026)] == pytest.approx(30.0) and cf[("Gas", 2025)] == pytest.approx(50.0)
    assert cf[("Li", 2025)] == pytest.approx(37.5)
    lcoe = {(p["tech"], p["year"]): p["lcoe"] for p in out["lcoe_points"]}
    assert lcoe[("Gas", 2025)] == pytest.approx(55.0) and lcoe[("Solar", 2027)] == pytest.approx(90.0)
    assert not [k for k in out if "vallcoe" in k]
    # An older file has no LCOE to show
    out = chart._build_payload(fake, _charts_file(tmp_path / "old.h5", hourly=True), years)
    assert out["cf_points"] and out["lcoe_points"] == []


def test_the_margin_is_against_the_lcoe(tmp_path):
    pytest.importorskip("PySide6")
    from esfex.visualization.panels import results_charts as rc

    chart = rc.RevenueProfitabilityChart
    fake = SimpleNamespace(_walk_selling_prices=chart._walk_selling_prices)
    for name, hourly, lcoe, margin in (("r.h5", False, 90.0, -12.5), ("old.h5", True, None, None)):
        out = chart._build_payload(fake, _charts_file(tmp_path / name, hourly), [2025])
        solar = [s for s in out["summary"] if s["lcoe"] == lcoe]
        assert solar and any(s["margin_pct"] == (margin and pytest.approx(margin)) for s in solar)


# ── A run ─────────────────────────────────────────────────────────────


@pytest.mark.julia
@pytest.mark.parametrize("mode", ["perfect_foresight", "myopic"])
def test_a_run_reports_what_its_master_charges(tmp_path, mode):
    """Gas and batteries the master builds, with a year of works for the gas:
    the annuities behind the LCOE of the file are the master's, and the
    financial analysis reads the same LCOE from it."""
    demand = tmp_path / "demand.csv"
    np.savetxt(demand, np.tile(np.r_[np.full(12, 30.0), np.full(12, 60.0)], 3 * 365))
    li = _make_battery_technology("Li", 1).model_copy(update=dict(
        invest_cost_power=[100.0], invest_cost_energy=[100.0], lifetime=2,
        degradation_rate=[0.0], maintenance_cost=[0.5]))
    sysc = _system({"gas": _tech(lead=1)}, {"li": li}, demand_path=str(demand),
                   penalties=PenaltiesConfig(loss_of_load=10000.0))
    orch = _orchestrator(tmp_path / "out", sysc,
                         master_problem=MasterProblemConfig(planning_mode=mode,
                                                            representative_days=1),
                         temporal=TemporalConfig(resolution_hours=12, rolling_horizon_hours=720,
                                                 overlap_hours=0))
    charged, solved = {}, []
    of_year, convert = Orchestrator._investment_annuities, MasterProblemAdapter._convert_single_result

    def in_the_report(self, builds, year):
        out = of_year(self, builds, year)
        charged[year] = sum(float(a.sum()) for a in out.values())
        return out

    def in_the_master(self, jl_result):
        out = convert(self, jl_result)
        solved.append(out["annuity_streams"])
        return out

    with pytest.MonkeyPatch.context() as m:
        m.setattr(Orchestrator, "_investment_annuities", in_the_report)
        m.setattr(MasterProblemAdapter, "_convert_single_result", in_the_master)
        results = orch.run(years=3, start_year=2025, keep_arrays=True)
    # Each stream: the year it enters in (of its master, from 1), its life
    # and its annuity; a myopic plan solves one master per year
    streams = [(2025 + (i if mode == "myopic" else y - 1), life, usd)
               for i, one in enumerate(solved) for y, life, usd in one]
    assert len(solved) == (3 if mode == "myopic" else 1) and charged[2026] > 0
    for year, usd in charged.items():
        assert usd == pytest.approx(sum(a for y, life, a in streams
                                        if fa.within_life(y, life, year)), rel=1e-4, abs=0.1), year
    (path,) = (tmp_path / "out").rglob("*.h5")
    rate = orch.primary_system.discount_rate
    tf = fa.compute_technology_financials(path, fa.FinancialAssumptions(discount_rate=rate))
    seen = 0
    with h5py.File(path, "r") as f:
        for i, r in enumerate(results):
            y = f[f"detailed_results/year_{r.year}_threshold_0"]
            for group in ("lcoe", "battery_lcoe"):
                for unit, ds in y.get(group, {}).items():
                    if np.isfinite(ds[0]):
                        seen += 1
                        assert ds[0] == pytest.approx(tf[unit].annual_lcoe[i], rel=1e-6), unit
    assert seen >= 4
