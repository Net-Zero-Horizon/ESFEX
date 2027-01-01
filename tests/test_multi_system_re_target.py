"""Each system of a merged multi-system run keeps its own RE target in the dispatch.

The master has an RE target per system, each on its own path from its own
starting share. The dispatch got one target for the whole network, the first
system's: the other systems' targets were not asked of it, and the first
system's could be met with any system's renewables.
"""

import sys

import h5py
import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_runner import _make_esfex_config, _make_generator, _make_system_config  # noqa: E402
from test_zones import _make_technology, _make_zone  # noqa: E402

from esfex.config.schema import (  # noqa: E402
    MasterProblemConfig,
    MetaNetworkConfig,
    PenaltiesConfig,
    TemporalConfig,
)
from esfex.runner import Orchestrator, _demand_weighted_mean, dispatch_re_targets  # noqa: E402
from esfex.visualization.panels.results_charts import _system_nodes  # noqa: E402

LOAD = 100.0   # MW, both systems
H = 24


def _system(name, pv_mw, tmp_path=None):
    """One node, 100 MW of load, ``pv_mw`` of PV without a profile (full
    output every hour, as the dispatch runs it) and gas."""
    pv = _make_generator("PV", "Renewable", "Sun", [pv_mw], degradation_rate=[0.0],
                         min_power=[0.0], fuel_cost=[0.0], fixed_cost=[0.0],
                         maintenance_cost=[0.0])
    gas = _make_generator("Gas", "Non-renewable", "Gas", [200.0], degradation_rate=[0.0],
                          min_power=[0.0], fuel_cost=[50.0], fixed_cost=[0.0],
                          maintenance_cost=[0.0])
    s = _make_system_config(num_nodes=1, name=name, generators={"pv": pv, "gas": gas})
    update = {
        "target_re_penetration": 0.9,
        "penalties": PenaltiesConfig(loss_of_load=10000.0, co2_cost=0.0,
                                     FRE_penetration_loss=100.0)}
    if tmp_path is not None:
        path = tmp_path / f"{name}.csv"
        np.savetxt(path, np.full(8760, LOAD))
        update["demand_path"] = str(path)
    return s.model_copy(update=update)


def _config(tmp_path=None, **kw):
    a, b = _system("A", 40.0, tmp_path), _system("B", 80.0, tmp_path)
    return _make_esfex_config(a, systems={"A": a, "B": b},
                              meta_network=MetaNetworkConfig(systems=["A", "B"]), **kw)


def test_plan_hands_one_target_per_system():
    # One path: the year's value
    assert dispatch_re_targets([2030, 2031], [[0.2, 0.3]]) == {2030: 0.2, 2031: 0.3}
    # A path per system: every system's value, in the systems' order
    assert dispatch_re_targets([2030, 2031], [[0.2, 0.3], [0.5, 0.6]]) == {
        2030: [0.2, 0.5], 2031: [0.3, 0.6]}


def test_each_system_is_capped_at_what_it_can_deliver(tmp_path):
    orch = Orchestrator(_config(), output_dir=tmp_path)
    orch._availability_cache = {}
    assert orch._dispatch_system_nodes(2025, 2) == [("A", [0]), ("B", [1])]
    units = {k: {"type": g.type, "rated_power": list(g.rated_power)}
             for k, g in orch.primary_system.generators.items()}
    demand = np.full((H, 2), LOAD)
    # 120 MW of PV for 200 MW of load over the network; 40 and 80 for 100 each
    assert orch._estimate_achievable_re(units, demand) == pytest.approx(0.6)
    assert orch._estimate_achievable_re(units, demand, nodes=[0]) == pytest.approx(0.4)
    assert orch._estimate_achievable_re(units, demand, nodes=[1]) == pytest.approx(0.8)


def test_one_system_is_one_group_with_every_node(tmp_path):
    s = _system("A", 40.0)
    s = s.model_copy(update={"nodes": _make_system_config(num_nodes=2).nodes})
    orch = Orchestrator(_make_esfex_config(s), output_dir=tmp_path)
    assert [nodes for _, nodes in orch._dispatch_system_nodes(2025, 2)] == [[0, 1]]


def test_reported_target_weighs_the_systems_by_their_demand():
    demand = np.column_stack([np.full(H, 100.0), np.full(H, 300.0)])
    assert _demand_weighted_mean([0.4, 0.8], [[0], [1]], demand) == pytest.approx(0.7)
    assert _demand_weighted_mean([0.4, 0.8], [[0], [1]], np.zeros((H, 2))) == pytest.approx(0.6)


def _dispatch(targets):
    """The dispatch of the merged run with the year's RE target(s): the
    Julia input and the names and values of its RE rows and slacks."""
    from esfex.bridge.adapters import PowerSystemAdapter
    from esfex.bridge.julia_setup import get_esfex_module, get_julia

    cfg = _config(simulation_mode="development")
    _, op, _ = Orchestrator._merge_systems(cfg)
    ps = PowerSystemAdapter(
        config=cfg, system_config=op, demand=np.full((H, 2), LOAD), hours=H, num_nodes=2,
        year=2025, base_year=2025, mode="economic_dispatch", run_mode="development",
        availability_cache={}, start_hour=0, re_penetration_target=targets)
    jl_input = ps._create_input()
    jl = get_julia()
    jl.seval("using JuMP")
    model, _ = get_esfex_module().create_power_system(jl_input)
    jl.seval("optimize!")(model)
    rows = jl.seval("""m -> sort!([name(c) for c in
        all_constraints(m; include_variable_in_set_constraints = false)
        if startswith(name(c), "re_penetration_target")])""")(model)
    short = jl.seval("""m -> Dict(name(v) => value(v) for v in all_variables(m)
        if startswith(name(v), "re_target_shortfall"))""")(model)
    return jl_input, [str(r) for r in rows], {str(k): float(v) for k, v in short.items()}


@pytest.mark.julia
def test_dispatch_has_one_target_row_per_system():
    # 80 % asked of A (40 MW of PV for 100 MW) and 90 % of B (80 MW): A is
    # 40 MW short and B 10 MW. One network row at A's 80 % asked 160 of the
    # 200 MW: 40 MW short, and B's target was not asked.
    jl_input, rows, short = _dispatch([0.8, 0.9])
    assert list(jl_input.re_penetration_targets) == [0.8, 0.9]
    assert float(jl_input.re_penetration_target) == 0.0
    assert rows == ["re_penetration_target[A]", "re_penetration_target[B]"]
    assert short["re_target_shortfall[A]"] == pytest.approx(40.0 * H, rel=1e-6)
    assert short["re_target_shortfall[B]"] == pytest.approx(10.0 * H, rel=1e-6)


@pytest.mark.julia
def test_one_target_for_the_network_stays_one_row():
    jl_input, rows, short = _dispatch(0.8)
    assert len(jl_input.re_penetration_targets) == 0
    assert float(jl_input.re_penetration_target) == 0.8
    assert rows == ["re_penetration_target"]
    assert short == {"re_target_shortfall": pytest.approx(40.0 * H, rel=1e-6)}


@pytest.mark.julia
def test_development_run_asks_each_system_its_own_target(tmp_path, monkeypatch):
    from esfex.bridge import adapters

    asked = []
    init = adapters.PowerSystemAdapter.__init__

    def spy(self, *args, **kwargs):
        asked.append(kwargs.get("re_penetration_target"))
        init(self, *args, **kwargs)

    monkeypatch.setattr(adapters.PowerSystemAdapter, "__init__", spy)
    cfg = _config(tmp_path, simulation_mode="development",
                  temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720,
                                          overlap_hours=0),
                  master_problem=MasterProblemConfig())
    orch = Orchestrator(cfg, output_dir=tmp_path / "out")
    res = orch.run(years=1)[0]
    # The year's path asks 50 % of A (from 40 %, one step of 10 points) and
    # 90 % of B; each is capped at what its own renewables deliver for its
    # own load, 40 % and 80 %. The whole network got A's 50 %.
    assert asked and all(t == pytest.approx([0.4, 0.8]) for t in asked)
    # Reported for the year: the two, weighted by demand, and each system's
    assert res.master_re_target == pytest.approx(0.6)
    assert res.master_re_target_by_system == pytest.approx({"A": 0.4, "B": 0.8})
    from esfex.api.results import summary
    re = summary(orch._hdf5_path, sections=["re"]).years[0]["re"]
    assert re["target"] == pytest.approx(0.6)
    assert re["target_by_system"] == pytest.approx({"A": 0.4, "B": 0.8})
    assert res.re_penetration == pytest.approx(0.6, abs=1e-6)
    assert res.cost_breakdown.get("fre_penetration_cost", 0.0) == pytest.approx(0.0, abs=1e-3)


@pytest.mark.julia
def test_each_system_keeps_its_own_target_and_increments(tmp_path, monkeypatch):
    """A merged run gave every system the lowest target, the lowest minimum
    and the highest maximum increment of all systems. A asks 50 % from its
    40 %, B 100 % from its 80 % at most 5 points a year."""
    from esfex.bridge import adapters

    ranges = []
    init = adapters.MasterProblemAdapter.__init__

    def spy(self, *args, **kwargs):
        ranges.append(kwargs.get("system_node_ranges"))
        init(self, *args, **kwargs)

    monkeypatch.setattr(adapters.MasterProblemAdapter, "__init__", spy)
    a = _system("A", 40.0, tmp_path).model_copy(update={"target_re_penetration": 0.5})
    b = _system("B", 80.0, tmp_path).model_copy(update={"target_re_penetration": 1.0,
                                                        "max_annual_increment": 0.05})
    cfg = _make_esfex_config(a, systems={"A": a, "B": b},
                             meta_network=MetaNetworkConfig(systems=["A", "B"]),
                             simulation_mode="development",
                             temporal=TemporalConfig(resolution_hours=24,
                                                     rolling_horizon_hours=720, overlap_hours=0),
                             master_problem=MasterProblemConfig())
    orch = Orchestrator(cfg, output_dir=tmp_path / "out")
    orch.run(years=2, master_only=True)
    # The master got each system's own policy
    assert [r[4:7] for r in ranges[0]] == [(0.5, 0.01, 0.10), (1.0, 0.01, 0.05)]
    # The last year asks A for 50 % and B for 90 %, what 5 points a year
    # reach of its 100 %; the first, for the floor of 1 point a year. With
    # the lowest target (50 %) B was asked 82 % in the last year
    targets = orch.master_solution["re_targets"]
    first = min(targets)
    assert targets[first] == pytest.approx([0.41, 0.81])
    assert targets[first + 1] == pytest.approx([0.50, 0.90])
    # The summary table shows a target column per system
    assert [r[0] for r in orch._master_re_ranges] == ["A", "B"]


def _with_a_zone_in_a(tmp_path):
    """A (40 MW of PV for 100 MW of load) must reach 60 % in the last year,
    and new PV can only be built in its development zone, joined to its node;
    B, the last system, has 80 MW of PV and no target."""
    pv = _make_technology("New PV", "Sun", 1, invest_cost=1.0e5, invest_max_power=0.0)
    zone = _make_zone("Z", technology="Solar", target_bus=0, max_capacity_mw=200.0,
                      line_cost_per_mw_km=1.0, transformer_cost_per_mw=1000.0,
                      allowed_technologies={"new_pv": 200.0})
    a = _system("A", 40.0, tmp_path).model_copy(update={
        "target_re_penetration": 0.6, "technologies": {"new_pv": pv},
        "development_zones": [zone]})
    b = _system("B", 80.0, tmp_path).model_copy(update={"target_re_penetration": 0.0,
                                                        "min_annual_increment": 0.0})
    return _make_esfex_config(a, systems={"A": a, "B": b},
                              meta_network=MetaNetworkConfig(systems=["A", "B"]),
                              simulation_mode="development",
                              temporal=TemporalConfig(resolution_hours=24,
                                                      rolling_horizon_hours=720, overlap_hours=0),
                              master_problem=MasterProblemConfig())


@pytest.mark.julia
def test_a_development_zone_counts_for_its_own_system(tmp_path, monkeypatch):
    """The zones' nodes come after every system's, and the master took all
    of them as the last system's: the PV of A's zone counted in B's share,
    and A's target was never met."""
    from esfex.bridge import adapters

    plans = []
    solution = adapters.MasterProblemAdapter._convert_single_result

    def keep(self, *args, **kwargs):
        plans.append(solution(self, *args, **kwargs))
        return plans[-1]

    monkeypatch.setattr(adapters.MasterProblemAdapter, "_convert_single_result", keep)
    orch = Orchestrator(_with_a_zone_in_a(tmp_path), output_dir=tmp_path / "out")
    orch.run(years=2, master_only=True)
    assert [(r[0], r[1], r[2], r[7]) for r in orch._master_re_ranges] == [
        ("A", 1, 1, [3]), ("B", 2, 1, [])]
    # As the dispatch has them
    assert orch._dispatch_system_nodes(2025, orch._num_nodes) == [("A", [0, 2]), ("B", [1])]
    shares = plans[-1]["re_penetration_by_system"]
    assert shares["A"][-1] == pytest.approx(0.6, abs=1e-3)
    assert shares["B"][-1] == pytest.approx(0.8, abs=1e-3)
    # The results of each system have its zones too
    with h5py.File(next((tmp_path / "out").rglob("*.h5"))) as h5:
        assert h5.attrs["zone_node_subsystem"].tolist() == [0]
        assert [_system_nodes(h5, f"systems/{name}").tolist() for name in "AB"] == [[0, 2], [1]]
    mapping = orch._build_system_unit_mapping()
    assert {name: m["nodes"] for name, m in mapping.items()} == {"A": [0, 2], "B": [1]}
    path = tmp_path / "alternatives.h5"
    h5py.File(path, "w").close()
    orch._export_mga_to_hdf5({
        "num_alternatives": 1, "slack_fraction": 0.05, "optimal_cost": 1.0,
        "alternatives": [{"alternative_id": 0, "is_optimal": True, "cost": 1.0,
                          "diversity_objective": None,
                          "solution": {2025: {"tech_investment": {"tech_0_2": 25.0}}}}],
    }, [2025], path)
    with h5py.File(path) as h5:
        a = h5["mga/systems/A"]
        assert a.attrs["nodes"].tolist() == [0, 2]
        assert a["alternative_0/tech_investment"][:].tolist() == [[[0.0, 25.0]]]
