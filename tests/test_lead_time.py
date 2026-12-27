"""Construction time of what the master builds (lead_time).

What the master built was in service in the year it decided it, and paid in
full that year. With a lead_time it enters that many years after the
decision, and its cost is spent over the years of its construction.
"""

import logging
import os
import sys
from unittest.mock import patch

import h5py
import numpy as np
import pytest
import yaml

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, "tests")
from test_inter_system_links import _config, _link  # noqa: E402
from test_inter_system_links import _system as _two_nodes  # noqa: E402
from test_master_fuel import _electrolyzer, _hydrogen_plan  # noqa: E402
from test_runner import _make_esfex_config, _make_generator  # noqa: E402
from test_zones import (  # noqa: E402
    _make_battery_technology,
    _make_system_config,
    _make_technology,
)

from esfex.config.schema import (  # noqa: E402
    ACDCConverterConfig,
    DCPowerFlowConfig,
    FrequencyConverterConfig,
    FuelInfrastructureConfig,
    MasterProblemConfig,
    NodeConfig,
    PenaltiesConfig,
    PrimaryEnergySourceConfig,
    TemporalConfig,
    TransmissionLineGeo,
)
from esfex.models import financial_analysis as fa  # noqa: E402
from esfex.runner import Orchestrator, _link_investment, budget_left  # noqa: E402


def _tech(name="Gas CC", lead=0, **update):
    tech = _make_technology(name, "Gas", 1, tech_type="Non-renewable", invest_cost=1000.0,
                            invest_max_power=50.0)
    return tech.model_copy(update=dict(lead_time=lead, degradation_rate=[0.0],
                                       fuel_cost=[20.0], inertia=[6.0], **update))


def _system(techs, bat_techs=None, **update):
    sysc = _make_system_config(
        num_nodes=1, coords=[(21.0, -80.0)], technologies=techs,
        battery_technologies=bat_techs or {},
        generators={"oil": _make_generator("Oil", "Non-renewable", "Oil", [100.0],
                                           fuel_cost=[200.0], degradation_rate=[0.0])})
    return sysc.model_copy(update=update)


def _orchestrator(tmp_path, sysc, mode="development", **kw):
    return Orchestrator(_make_esfex_config(sysc, simulation_mode=mode, **kw),
                        output_dir=tmp_path)


# ── Configuration ─────────────────────────────────────────────────────


def test_whole_years_from_zero():
    fields = _make_technology("T", "Gas", 1).model_dump()
    bat = _make_battery_technology("B", 1).model_dump()
    assert fields["lead_time"] == bat["lead_time"] == 0
    for cls, values in ((type(_make_technology("T", "Gas", 1)), fields),
                        (type(_make_battery_technology("B", 1)), bat)):
        assert cls(**{**values, "lead_time": 3}).lead_time == 3
        for bad in (-1, 1.5):
            with pytest.raises(ValueError, match="lead_time"):
                cls(**{**values, "lead_time": bad})


@pytest.mark.parametrize("resolution,mode,first", [
    (8760, "perfect_foresight", 2028), (5 * 8760, "perfect_foresight", 2030),
    (5 * 8760, "myopic", 2028)])
def test_the_run_says_when_each_candidate_can_enter(tmp_path, caplog, resolution, mode, first):
    """Three years of construction: the fourth year of the run or, with
    builds only at the starts of five-year periods, the next start. A myopic
    run builds in every year."""
    li = _make_battery_technology("Li", 1).model_copy(update=dict(lead_time=20))
    orch = _orchestrator(tmp_path, _system({"gas": _tech(lead=3), "now": _tech("Now")},
                                           {"li": li}),
                         temporal=TemporalConfig(investment_resolution=resolution),
                         master_problem=MasterProblemConfig(planning_mode=mode))
    with caplog.at_level(logging.INFO):
        orch._check_lead_times(list(range(2025, 2035)))
    assert f"Gas CC 3 year(s), in service from {first}" in caplog.text
    assert "Now" not in caplog.text
    (warning,) = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert "Li cannot enter service by 2034" in warning and "Gas CC" not in warning


def test_not_modelled_in_benders(tmp_path):
    kw = {"master_problem": MasterProblemConfig(solver_method="benders")}
    years = [2025, 2026]
    with pytest.raises(ValueError, match="Benders"):
        _orchestrator(tmp_path / "a", _system({"gas": _tech(lead=1)}), **kw)._check_lead_times(years)
    _orchestrator(tmp_path / "b", _system({"gas": _tech()}), **kw)._check_lead_times(years)
    # No master in a dispatch of what exists
    _orchestrator(tmp_path / "c", _system({"gas": _tech(lead=1)}), "economic_dispatch",
                  **kw)._check_lead_times(years)


def test_each_system_of_a_run_keeps_its_own(tmp_path):
    from esfex.config.schema import MetaNetworkConfig

    li = _make_battery_technology("Li", 1).model_copy(update=dict(lead_time=2))
    cfg = _make_esfex_config(_system({"gas": _tech(lead=4)}))
    cfg = cfg.model_copy(update=dict(
        systems={"A": _system({"gas": _tech(lead=4)}).model_copy(update=dict(name="A")),
                 "B": _system({"gas": _tech(lead=1)}, {"li": li}).model_copy(
                     update=dict(name="B"))},
        meta_network=MetaNetworkConfig(systems=["A", "B"])))
    merged = Orchestrator(cfg, output_dir=tmp_path).master_system
    assert sorted((t.name, t.lead_time) for t in [
        *merged.technologies.values(), *merged.battery_technologies.values()]) == \
        [("A/Gas CC", 4), ("B/Gas CC", 1), ("B/Li", 2)]


# ── Lines, links, converters, reservoirs, electrolyzers and fuels ─────


STORE = {"node": 0, "fuels": ["Hydrogen"], "lead_time": 1, "fuel_params": {
    "Hydrogen": {"capacity": 50.0, "investment_cost": 9.0, "expansion_limit": 2.0,
                 "lead_time": 3}}}
PIPE = {"from_node": 0, "to_node": 1, "lead_time": 2, "investment_cost": 3.0,
        "fuel_params": {"Hydrogen": {"capacity": 5.0}, "Gas": {"expansion_limit": 0.0}}}
ROUTES = [{"route_id": f"pipe_{i}", "from_node": i, "to_node": 1 - i, "distance_km": 10.0,
           "fuel_params": {"Hydrogen": {"capacity": 5.0}}} for i in (0, 1)]


def _converter(lead=0, room=50.0, cls=ACDCConverterConfig, name="HVDC"):
    return cls(name=name, from_node=0, to_node=1, lead_time=lead, invest_max_power=room)


def _nodes(lead, room=(100.0, 100.0)):
    return NodeConfig(nodes_connections=[0.0, 10.0, 10.0, 0.0], transference_lead_time=lead,
                      transference_invest_cost=[1e5, 1e5], transference_invest_max=list(room))


def test_every_other_investment_takes_whole_years_from_zero():
    assert _nodes([]).transference_lead_time == [0, 0]
    hydro = _make_generator("Hydro", "Renewable", "Water", [1.0])
    elz = _electrolyzer(0.0, 1.0)
    for make, get in (
            (lambda v: _nodes([v, 0]), lambda x: x.transference_lead_time[0]),
            (lambda v: _link(lead_time=[v]), lambda x: x.lead_time[0]),
            (_converter, lambda x: x.lead_time),
            (lambda v: _converter(v, cls=FrequencyConverterConfig), lambda x: x.lead_time),
            (lambda v: type(hydro)(**{**hydro.model_dump(by_alias=True),
                                      "reservoir_lead_time": v}),
             lambda x: x.reservoir_lead_time),
            (lambda v: type(elz)(**{**elz.model_dump(), "lead_time": v}), lambda x: x.lead_time),
            (lambda v: FuelInfrastructureConfig(storage_facilities={
                "tank": {"fuel_params": {"Gas": {"lead_time": v}}}}),
             lambda x: x.storage_facilities["tank"]["fuel_params"]["Gas"]["lead_time"]),
            (lambda v: FuelInfrastructureConfig(transport_pipelines={"pipe": {"lead_time": v}}),
             lambda x: x.transport_pipelines["pipe"]["lead_time"])):
        assert get(make(3)) == 3
        for bad in (-1, 1.5):
            with pytest.raises(ValueError, match="lead_time"):
                make(bad)


def _every_kind(**update):
    hydro = _make_generator("Hydro", "Renewable", "Water", [50.0, 0.0]).model_copy(update=dict(
        reservoir_capacity=[10.0, 0.0], reservoir_invest_max=[90.0, 0.0],
        reservoir_lead_time=4))
    elz = _electrolyzer(0.0, 20.0).model_copy(update=dict(lead_time=1))
    s = _two_nodes("A", {"hydro": hydro})
    return s.model_copy(update={**dict(
        nodes=_nodes([1, 3]), electrolyzers={"elz": elz},
        acdc_converters=[_converter(2), _converter(5, room=0.0, name="Fixed")],
        freq_converters=[_converter(6, cls=FrequencyConverterConfig, name="FC")],
        fuel_infrastructure=FuelInfrastructureConfig(
            storage_facilities={"tank": STORE}, transport_pipelines={"pipe": PIPE}),
        fuel_transport_routes=ROUTES), **update})


def test_the_run_names_all_it_takes_years_to_build(tmp_path):
    src = PrimaryEnergySourceConfig(name="Hydrogen", unit="t", max_availability=[0.0] * 2,
                                    import_cost=[0.0] * 2, storage_capacity=[0.0] * 2,
                                    initial_storage_level=[0.0] * 2)
    cfg = _config([_link(lead_time=[2]), _link(connections=[[1, 1]], max_investment_MW=[0.0],
                                               lead_time=[9])],
                  _every_kind(primary_energy_sources={"Hydrogen": src}), None)
    got = Orchestrator(cfg.model_copy(update=dict(enable_primary_energy=True)),
                       output_dir=tmp_path / "a")._construction_times()
    assert got == [
        ("lines of 1 node(s)", 1), ("lines of 1 node(s)", 3), ("link A_n0-B_n0", 2),
        ("HVDC", 2), ("FC", 6), ("reservoir of A/Hydro", 4), ("electrolyzer elz", 1),
        ("storage of Hydrogen", 3), ("routes of Hydrogen", 2)]
    # Fuels and electrolyzers are built only with primary energy
    off = Orchestrator(cfg.model_copy(update=dict(enable_primary_energy=False)),
                       output_dir=tmp_path / "b")._construction_times()
    assert off == got[:6]


def test_a_line_that_takes_years_is_refused_there(tmp_path):
    sysc = _two_nodes("A").model_copy(update=dict(nodes=_nodes([0, 2])))
    kw = dict(simulation_mode="development",
              master_problem=MasterProblemConfig(solver_method="benders"))
    with pytest.raises(ValueError, match="lines of 1 node"):
        Orchestrator(_make_esfex_config(sysc, **kw),
                     output_dir=tmp_path / "a")._check_lead_times([2025, 2026])
    # Nothing to build there: the time means nothing
    still = sysc.model_copy(update=dict(nodes=_nodes([0, 2], (0.0, 0.0))))
    Orchestrator(_make_esfex_config(still, **kw),
                 output_dir=tmp_path / "b")._check_lead_times([2025, 2026])


def test_a_pair_takes_the_longest_of_the_links_that_can_grow(tmp_path):
    offsets = {"A": 0, "B": 2}
    links = [_link(lead_time=[1]), _link(lead_time=[4]),
             _link(lead_time=[8], max_investment_MW=[0.0]), _link()]
    assert _link_investment(links, offsets) == {(0, 2): (1.5e6, 240.0, 4)}
    # The merged nodes keep their own, one after the other
    a = _two_nodes("A").model_copy(update=dict(nodes=_nodes([1, 3])))
    master = Orchestrator._merge_systems(_config(links, a))[0]
    assert master.nodes.transference_lead_time == [1, 3, 0, 0]


def test_a_zone_connection_takes_the_time_of_its_node():
    from test_zones import DevelopmentZoneConfig, GeoCoordinate

    from esfex.zones import expand_config_with_zones

    ring = [(22.9, -82.1), (22.9, -81.9), (23.1, -81.9), (23.1, -82.1)]
    zone = DevelopmentZoneConfig(name="Z", technology="Solar", polygon=[
        GeoCoordinate(latitude=a, longitude=b) for a, b in ring])
    sysc = _make_system_config(zones=[zone])
    sysc = sysc.model_copy(update=dict(nodes=sysc.nodes.model_copy(
        update=dict(transference_lead_time=[2, 1]))))
    assert expand_config_with_zones(sysc)[0].nodes.transference_lead_time == [2, 1, 0]


# ── A myopic run ──────────────────────────────────────────────────────


def test_what_a_year_leaves_of_its_budget():
    assert budget_left(None, 5.0) == float("inf")
    assert budget_left(1e9, 4e8) == pytest.approx(6e8)
    # Spent in full, as far as a solver tells, or over it
    assert budget_left(1e9, 1e9 - 100.0) == budget_left(1e9, 2e9) == budget_left(0.0, 0.0) == 0.0


@pytest.mark.parametrize("budget,left", [
    (100.0, [[], [90.0], [90.0, 95.0], [60.0, 95.0, 0.0]]), (None, [None] * 4)])
def test_each_year_gets_what_the_years_before_left(tmp_path, budget, left):
    """A stand-in master: the third year spends all of its own budget and 30
    of the year two before."""
    spent = {2025: {1: 10.0}, 2026: {1: 5.0}, 2027: {1: 100.0, 0: 0.0, -1: 30.0},
             2028: {1: 0.0}}
    seen = []

    class FakeMaster:
        def __init__(self, **kwargs):
            seen.append(kwargs)

        def build_model(self, **_):
            pass

        def solve(self):
            return 1

        def get_solution_values(self):
            year = seen[-1]["years"][0]
            n_gen = len(seen[-1]["system_config"].generators)
            return {"solution": {year: {}}, "re_penetration_by_year": [0.0],
                    "cumulative_gen_capacity": {1: {g + 1: np.zeros(1) for g in range(n_gen)}},
                    "budget_spent": {} if budget is None else spent[year]}

    orch = _orchestrator(tmp_path, _system({"gas": _tech(lead=2)}, max_annual_investment=budget),
                         master_problem=MasterProblemConfig(planning_mode="myopic"))
    orch._availability_cache = {}
    demand = np.full((4 * 8760, 1), 10.0)
    with patch("esfex.bridge.adapters.MasterProblemAdapter", FakeMaster):
        orch._solve_master_problem_myopic(years_range=[2025, 2026, 2027, 2028], demand=demand,
                                          hours=8760, num_nodes=1, total_demand=demand)
    assert [k["years_before"] for k in seen] == [0, 1, 2, 3]
    assert [k["max_annual_investment"] for k in seen] == [budget] * 4
    assert [k["budget_left_before"] for k in seen] == left


# ── What a build costs each year ──────────────────────────────────────


def test_outlay_years():
    assert list(fa.outlay_years(2028, 0)) == [2028]
    assert list(fa.outlay_years(2028, 1)) == [2027]
    assert list(fa.outlay_years(2028, 3)) == [2025, 2026, 2027]


def _results_file(path, leads=(2, 1)):
    """Two systems of one node: A builds 10 MW of gas for 2027, B a battery
    of 5 MW / 20 MWh for 2027 and 2 MW of solar at once in 2026."""
    with h5py.File(path, "w") as f:
        f.attrs["temporal_resolution_hours"] = 1
        f.create_dataset("summary_results/year", data=[2025, 2026, 2027])
        f.attrs["subsystem_names"] = ["A", "B"]
        f.attrs["subsystem_offsets"] = [0, 1]
        f.attrs["subsystem_node_counts"] = [1, 1]
        sc = f.create_group("system_configuration")
        techs = sc.create_group("technologies")
        techs.attrs["num_technologies"] = 2
        techs.create_group("technology_0").attrs.update(
            name="A/Gas", type="Non-renewable", fuel="Gas", invest_cost="[100.0, 0.0]",
            lead_time=leads[0])
        # Written before the attribute existed
        techs.create_group("technology_1").attrs.update(
            name="B/Solar", type="Renewable", fuel="Sun", invest_cost="[0.0, 30.0]")
        bts = sc.create_group("battery_technologies")
        bts.attrs["num_battery_technologies"] = 1
        bts.create_group("battery_technology_0").attrs.update(
            name="B/Li", invest_cost_power="[0.0, 20.0]", invest_cost_energy="[0.0, 5.0]",
            lead_time=leads[1])
        builds = {2025: {}, 2026: {"tech_investment_power_1_1": 2.0},
                  2027: {"tech_investment_power_0_0": 10.0,
                         "bat_tech_investment_power_0_1": 5.0,
                         "bat_tech_investment_capacity_0_1": 20.0}}
        for year, attrs in builds.items():
            y = f.create_group(f"detailed_results/year_{year}_threshold_0")
            y.attrs["year"] = year
            y.create_dataset("generation/A - coal", data=np.ones((2, 24)))
            y.create_dataset("demand", data=np.ones((2, 24)))
            for name, value in attrs.items():
                y.attrs[f"investment_{name}"] = value
    return path


GAS, LI, SOLAR = 10 * 100.0, 5 * 20.0 + 20 * 5.0, 2 * 30.0


@pytest.mark.parametrize("leads,spent", [
    ((2, 1), {2025: (GAS / 2, 0.0), 2026: (GAS / 2, LI + SOLAR), 2027: (0.0, 0.0)}),
    ((0, 0), {2025: (0.0, 0.0), 2026: (0.0, SOLAR), 2027: (GAS, LI)})])
def test_every_report_spends_it_while_it_is_built(tmp_path, leads, spent):
    pytest.importorskip("PySide6")
    from esfex.visualization.panels import results_charts as rc
    from esfex.visualization.panels.dashboard_loader import DashboardLoader

    path = _results_file(tmp_path / "res.h5", leads)
    total = {y: sum(v) for y, v in spent.items()}
    sf = fa.compute_system_financials(path)
    np.testing.assert_allclose(sf.cash_flows["capex"], list(total.values()))
    assert sf.investment_capex == pytest.approx(GAS + LI + SOLAR)

    loader = DashboardLoader({}, {})
    chart = rc.SystemMetricsEvolutionChart
    with h5py.File(path, "r") as f:
        techs, bat_techs = rc._load_tech_configs(f, ""), rc._load_bat_tech_configs(f, "")
        for year, (a, b) in spent.items():
            key = f"year_{year}_threshold_0"
            for prefix, usd in (("", a + b), ("systems/A", a), ("systems/B", b)):
                comp = loader._per_system_cost(f, prefix, year)
                assert comp["investment_cost"] == pytest.approx(usd), (prefix, year)
                m = chart._extract_metrics(
                    chart, rc._open_scenario(f, prefix, key), key, f, 1, [], [], techs,
                    bat_techs, base_prefix=prefix)
                assert m["inv_cost"] == pytest.approx(usd / 1e6), (prefix, year)


# ── A run ─────────────────────────────────────────────────────────────


@pytest.mark.julia
@pytest.mark.parametrize("mode", ["perfect_foresight", "myopic"])
def test_a_technology_serves_from_the_year_it_is_finished(tmp_path, caplog, mode):
    """50 MW for three years from 2025: dear oil until the cheap gas the
    master orders at once is built, a year later."""
    demand = tmp_path / "demand.csv"
    np.savetxt(demand, np.full(3 * 8760, 50.0))
    sysc = _system({"gas": _tech(lead=1), "late": _tech("Late", lead=5)},
                   demand_path=str(demand), penalties=PenaltiesConfig(loss_of_load=10000.0),
                   max_annual_investment=50000.0)
    orch = _orchestrator(tmp_path / "out", sysc,
                         master_problem=MasterProblemConfig(planning_mode=mode),
                         temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720,
                                                 overlap_hours=0))
    with caplog.at_level(logging.INFO):
        results = orch.run(years=3, start_year=2025, keep_arrays=True)
    assert "Gas CC 1 year(s), in service from 2026" in caplog.text
    names = list(orch._gen_names)
    for r, oil in zip(results, (50.0, 0.0, 0.0)):
        out = r.gen_output[names.index("Oil")].sum(axis=0)
        assert float(np.mean(out)) == pytest.approx(oil, abs=1e-3)
        assert float(np.max(r.load_shed_array)) == pytest.approx(0.0, abs=1e-3)
    (path,) = (tmp_path / "out").rglob("*.h5")
    with h5py.File(path, "r") as f:
        techs = f["system_configuration/technologies"]
        assert {g.attrs["name"]: int(g.attrs["lead_time"]) for g in techs.values()} == \
            {"Gas CC": 1, "Late": 5}
        built = [f[f"detailed_results/year_{y}_threshold_0"].attrs.get(
            "investment_tech_investment_power_0_0", 0.0) for y in (2025, 2026, 2027)]
    assert built == pytest.approx([0.0, 50.0, 0.0], abs=1e-4)
    # Paid in 2025, all of the year's budget
    sf = fa.compute_system_financials(path)
    np.testing.assert_allclose(sf.cash_flows["capex"], [50000.0, 0.0, 0.0], atol=0.5)


@pytest.mark.julia
def test_a_myopic_plan_pays_with_what_the_years_of_the_works_left(tmp_path):
    """30 M$ a year. 2026 takes the 20 MW there can be of a plant of one year
    of works: 20 M$ of 2025. A plant of two years serves the rest in 2027:
    0.5 M$/MW of 2025, where 10 are left, pay for 20 MW. Stopped before 2027
    and resumed, the plan is the same."""
    demand = tmp_path / "demand.csv"
    np.savetxt(demand, np.full(8760, 50.0))
    small = _tech("Small", lead=1, invest_cost=[1e6], invest_max_power=[20.0])
    big = _tech("Big", lead=2, invest_cost=[1e6])
    sysc = _system({"small": small, "big": big}, demand_path=str(demand),
                   penalties=PenaltiesConfig(loss_of_load=10000.0), max_annual_investment=30e6)

    def orch():
        return _orchestrator(
            tmp_path / "out", sysc,
            master_problem=MasterProblemConfig(planning_mode="myopic", representative_days=1),
            temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720,
                                    overlap_hours=0))

    first, report = orch(), Orchestrator._report_myopic_year_cost

    def stop_in_2027(self, year, *args):
        if year == 2027:
            raise KeyboardInterrupt
        return report(self, year, *args)

    with patch.object(Orchestrator, "_report_myopic_year_cost", stop_in_2027):
        with pytest.raises(KeyboardInterrupt):
            first.run(years=3, start_year=2025)
    second = orch()
    second.run(resume_from=first._hdf5_path)
    plan = second._master_plan[0]
    assert [plan[y].get("tech_investment_power_0_0", 0.0) for y in (2025, 2026, 2027)] == \
        pytest.approx([0.0, 20.0, 0.0], abs=1e-3)
    assert [plan[y].get("tech_investment_power_1_0", 0.0) for y in (2025, 2026, 2027)] == \
        pytest.approx([0.0, 0.0, 20.0], abs=1e-3)
    sf = fa.compute_system_financials(second._hdf5_path)
    np.testing.assert_allclose(sf.cash_flows["capex"], [30e6, 10e6, 0.0], atol=1e3)


@pytest.mark.julia
def test_julia_gets_every_construction_time():
    from esfex.bridge import converters as cv
    from esfex.utils.fuel_infrastructure import fuel_infrastructure_by_fuel

    sysc = _every_kind()
    nodes = sysc.nodes.model_copy(deep=True)
    nodes._corridor_invest = {(0, 1): (2.0, 30.0, 6)}
    net = cv.convert_network_config(nodes, DCPowerFlowConfig(),
                                    acdc_converters=sysc.acdc_converters,
                                    freq_converters=sysc.freq_converters)
    assert list(net.transference_lead_time) == [1, 3]
    assert [int(v) for v in net.corridor_lead_time.values()] == [6]
    assert [int(c.lead_time) for c in net.acdc_converters] == [2, 5]
    assert [int(c.lead_time) for c in net.freq_converters] == [6]
    gen = cv.convert_generator_config(sysc.generators["hydro"], np.ones((24, 2)))
    assert int(gen.reservoir_lead_time) == 4
    # Of the fuel, or else of the facility or route
    fuels = fuel_infrastructure_by_fuel(sysc.fuel_infrastructure.model_dump(), 2,
                                        sysc.fuel_transport_routes)
    assert fuels["Hydrogen"]["storage"][0] == dict(cost=9.0, room=100.0, lifetime=30.0,
                                                   lead_time=3)
    assert [(p["lead_time"], p["room"]) for p in fuels["Hydrogen"]["transport"]] == [(2, 2.5)] * 2


@pytest.mark.julia
@pytest.mark.parametrize("what,mode", [
    ("link", "perfect_foresight"), ("line", "perfect_foresight"), ("line", "myopic")])
def test_a_line_carries_from_the_year_it_is_finished(tmp_path, caplog, what, mode):
    """Cheap power at one end and 100 MW of load at the other, with a dear
    plant: the 80 MW that join them, ordered at once, take a year."""
    def gen(name, power, cost):
        return {name.lower(): _make_generator(
            name, "Non-renewable", "Gas", power, degradation_rate=[0.0, 0.0],
            min_power=[0.0, 0.0], fuel_cost=[cost, cost])}

    np.savetxt(tmp_path / "zero.csv", np.zeros((8760, 2)), delimiter=",")
    np.savetxt(tmp_path / "load.csv", np.tile([0.0, 100.0], (8760, 1)), delimiter=",")
    kw = dict(simulation_mode="development",
              master_problem=MasterProblemConfig(representative_days=1, planning_mode=mode),
              temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720,
                                      overlap_hours=0))
    if what == "link":
        a = _two_nodes("A", gen("Cheap", [300.0, 0.0], 10.0),
                       demand_path=str(tmp_path / "zero.csv"))
        b = _two_nodes("B", gen("Dear", [0.0, 300.0], 200.0),
                       demand_path=str(tmp_path / "load.csv"))
        cfg = _config([_link(connections=[[0, 1]], current_type=["DC"], resistance_pu=[0.0],
                             investment_cost_per_MW=[1e5], lead_time=[1])], a, b, **kw)
    else:
        nodes = _nodes([0, 1], (80.0, 80.0)).model_copy(
            update=dict(nodes_connections=[0.0] * 4))
        cfg = _make_esfex_config(_two_nodes(
            "A", {**gen("Cheap", [300.0, 0.0], 10.0), **gen("Dear", [0.0, 300.0], 200.0)},
            nodes=nodes, demand_path=str(tmp_path / "load.csv"),
            transmission_lines_geo=[TransmissionLineGeo(
                from_node=0, to_node=1, from_bus=0, to_bus=1, capacity_mw=0.0,
                reactance_pu=0.01, resistance_pu=0.0)]), **kw)
    orch = Orchestrator(cfg, output_dir=tmp_path / "out")
    with caplog.at_level(logging.INFO):
        results = orch.run(years=2, start_year=2025, keep_arrays=True)
    name = {"link": "link A_n0-B_n1", "line": "lines of 1 node(s)"}[what]
    assert f"{name} 1 year(s), in service from 2026" in caplog.text
    names = list(orch._gen_names)
    cheap = next(i for i, n in enumerate(names) if n.endswith("Cheap"))
    for r, mw in zip(results, (0.0, 80.0)):
        assert float(np.nansum(r.gen_output[cheap])) / r.gen_output.shape[2] == \
            pytest.approx(mw, abs=0.2)
        assert float(np.max(r.load_shed_array)) == pytest.approx(0.0, abs=1e-3)


@pytest.mark.julia
@pytest.mark.parametrize("myopic", [False, True])
def test_an_electrolyzer_runs_from_the_year_it_is_finished(tmp_path, myopic):
    elz = _electrolyzer(0.0, 50.0).model_copy(update=dict(lead_time=1))
    orch, results = _hydrogen_plan(tmp_path, "lead", myopic=myopic, years=2, elz=elz)
    first, second = (r.year for r in results)
    caps = orch._master_fuel_by_year
    assert not np.any(caps.get(first, {}).get("electrolyzer", {}).get("elz", [0.0]))
    assert caps[second]["electrolyzer"]["elz"][0] == pytest.approx(0.1 / (13.0 / 1000), rel=1e-3)
    made = [0.0 if r.electrolyzer_power is None else float(np.sum(r.electrolyzer_power))
            for r in results]
    assert made[0] == 0.0 < made[1]


# ── Studio ────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("qapp")
class TestStudio:
    def test_a_project_keeps_it(self, tmp_path):
        from esfex.config import load_config
        from esfex.visualization.data.serializer import (
            config_to_global_settings,
            config_to_gui_states,
            gui_state_to_yaml,
        )

        def resave(cfg, edit=lambda state: None):
            states = config_to_gui_states(cfg)
            edit(*states.values())
            out = tmp_path / "s.yaml"
            gui_state_to_yaml(states, cfg, out, global_settings=config_to_global_settings(cfg))
            (saved,) = load_config(out).systems.values()
            return load_config(out), {k: t.lead_time for k, t in
                                      [*saved.technologies.items(),
                                       *saved.battery_technologies.items()]}

        li = _make_battery_technology("Li", 1).model_copy(update=dict(lead_time=2))
        cfg, leads = resave(_make_esfex_config(
            _system({"gas": _tech(lead=4), "now": _tech("Now")}, {"li": li})))
        assert leads == {"gas": 4, "now": 0, "li": 2}

        def edit(state):
            for tech in state.technologies.values():
                tech.lead_time = {"Gas CC": 0, "Now": 3, "Li": 1}[tech.name]

        assert resave(cfg, edit)[1] == {"gas": 0, "now": 3, "li": 1}

    def test_a_catalog_entry_finds_its_candidate_by_name(self):
        from esfex.visualization.data.serializer import config_to_gui_states

        sysc = _system({"gas": _tech(lead=4)})
        raw = yaml.safe_load(yaml.safe_dump(sysc.model_dump(mode="json", by_alias=True)))
        raw["_technologies"] = {"tech_0": {"name": "gas cc", "category": "Non-renewable"},
                                "tech_1": {"name": "Other", "category": "Non-renewable"}}
        (state,) = config_to_gui_states(
            _make_esfex_config(type(sysc)(**raw))).values()
        assert {t.name: (t.tech_key, t.lead_time) for t in state.technologies.values()} == \
            {"gas cc": ("gas", 4), "Other": ("", 0)}

    def test_the_form_edits_it_for_what_the_master_can_build(self):
        from esfex.visualization.data.gui_model import GuiModel
        from esfex.visualization.panels.technology_form import TechnologyForm

        model = GuiModel()
        gas = model.add_technology("Gas CC", "Non-renewable", tech_key="gas")
        li = model.add_technology("Li", "Storage", battery_tech_key="li", lead_time=2)
        other = model.add_technology("Other", "Renewable")
        form = TechnologyForm(model)

        def shown(*ids):
            (form.load_element if len(ids) == 1 else form.load_elements)(
                ids[0] if len(ids) == 1 else list(ids))
            return form._ops_layout.isRowVisible(form._lead_time)

        assert shown(gas) and shown(li) and not shown(other) and not shown(gas, other)
        form.load_element(gas)
        form._lead_time.setValue(3)
        form._on_changed()
        techs = model.state.technologies
        assert [techs[i].lead_time for i in (gas, li, other)] == [3, 2, 0]
        # Editing another field of two that differ keeps each one's
        form.load_elements([gas, li])
        form._degradation_rate.setValue(0.01)
        form._on_changed()
        assert [techs[i].lead_time for i in (gas, li)] == [3, 2]
        assert techs[li].degradation_rate == pytest.approx(0.01)

    def _saved(self, cfg, tmp_path, edit=lambda states, links: None):
        from esfex.config import load_config
        from esfex.visualization.data.serializer import (
            config_to_global_settings,
            config_to_gui_states,
            config_to_inter_system_links,
            gui_state_to_yaml,
        )

        states, links = config_to_gui_states(cfg), config_to_inter_system_links(cfg)
        edit(states, links)
        out = tmp_path / "s.yaml"
        gui_state_to_yaml(states, cfg, out, global_settings=config_to_global_settings(cfg),
                          inter_system_links=links)
        return load_config(out)

    @staticmethod
    def _leads(cfg):
        a = cfg.systems["A"]
        infra = a.fuel_infrastructure
        return dict(
            nodes=a.nodes.transference_lead_time, hydro=a.generators["hydro"].reservoir_lead_time,
            acdc=[c.lead_time for c in a.acdc_converters],
            freq=[c.lead_time for c in a.freq_converters], elz=a.electrolyzers["elz"].lead_time,
            links=[t for lk in cfg.meta_network.systems_links for t in lk.lead_time],
            fuels=[infra.storage_facilities["tank"]["fuel_params"]["Hydrogen"]["lead_time"],
                   *(p["lead_time"] for p in infra.transport_pipelines.values())])

    def test_a_project_keeps_those_of_every_investment(self, tmp_path):
        cfg = self._saved(_config([_link(lead_time=[2])], _every_kind()), tmp_path)
        want = dict(nodes=[1, 3], hydro=4, acdc=[2, 5], freq=[6], elz=1, links=[2], fuels=[3, 2])
        assert self._leads(cfg) == want
        # The tank's cost and limit too, as the portfolio's one pair
        tank = cfg.systems["A"].fuel_infrastructure.storage_facilities["tank"]
        assert (tank["investment_cost"], tank["invest_max_capacity"]) == (9.0, 100.0)

        def edit(states, links):
            state = states["A"]
            state.nodes[0].transference_lead_time = 7
            next(iter(state.generators.values())).reservoir_lead_time = 0
            state.acdc_converters[0].lead_time = 0
            state.freq_converters[0].lead_time = 1
            next(iter(state.electrolyzers.values())).lead_time = 5
            links[0].lead_time = 3
            state.fuel_storages["tank"].fuel_params["Hydrogen"].capacity = 70.0

        again = self._saved(cfg, tmp_path, edit)
        assert self._leads(again) == {**want, **dict(nodes=[7, 3], hydro=0, acdc=[0, 5], freq=[1],
                                                     elz=5, links=[3])}
        tank = again.systems["A"].fuel_infrastructure.storage_facilities["tank"]
        assert tank["fuel_params"]["Hydrogen"]["capacity"] == 70.0

    def test_the_forms_edit_them(self):
        from esfex.visualization.data.gui_model import GuiInterSystemLink, GuiModel
        from esfex.visualization.panels.acdc_converter_form import ACDCConverterForm
        from esfex.visualization.panels.electrolyzer_form import ElectrolyzerForm
        from esfex.visualization.panels.freq_converter_form import FreqConverterForm
        from esfex.visualization.panels.generator_form import GeneratorForm
        from esfex.visualization.panels.inter_system_link_form import InterSystemLinkForm
        from esfex.visualization.panels.node_form import NodeForm

        model = GuiModel()
        model.add_node("N")
        state = model.state
        hydro = model.add_generator_instance("hydro", "Hydro", "Renewable", "Water")
        elz = model.add_electrolyzer_instance("elz", "Elz")
        model.add_acdc_converter("C", 0, 0)
        model.add_freq_converter("F", 0, 0)
        model.inter_system_links.append(GuiInterSystemLink(
            link_id="islink_0", link_type="transmission", from_system="A", to_system="B",
            from_node=0, to_node=0))
        for form, eid, attr, widget, obj in (
                (NodeForm, "0", "transference_lead_time", "_lead_time", state.nodes[0]),
                (GeneratorForm, hydro, "reservoir_lead_time", "_reservoir_lead_time",
                 state.generators[hydro]),
                (ElectrolyzerForm, elz, "lead_time", "_lead_time", state.electrolyzers[elz]),
                (ACDCConverterForm, "0", "lead_time", "_lead_time", state.acdc_converters[0]),
                (FreqConverterForm, "0", "lead_time", "_lead_time", state.freq_converters[0]),
                (InterSystemLinkForm, "islink_0", "lead_time", "_lead_time",
                 model.inter_system_links[0])):
            setattr(obj, attr, 2)
            f = form(model)
            f.load_element(eid)
            spin = getattr(f, widget)
            assert spin.value() == 2, form.__name__
            spin.setValue(4)
            f._on_changed()
            assert getattr(obj, attr) == 4, form.__name__
