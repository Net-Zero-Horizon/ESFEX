"""The master plans on the buses of the dispatch.

Its network had one bus per node: the transformers and converters inside a
node were lost, and the lines of several voltages between two nodes were one.
It planned to serve load through a node whose transformer passes less, and two
grids of different frequency that met in a node were one grid.
"""

import sys

import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_runner import _make_esfex_config, _make_generator  # noqa: E402
from test_zones import _make_system_config, _make_technology  # noqa: E402

from esfex.bridge.converters import convert_network_config, py_to_julia_profile  # noqa: E402
from esfex.config.schema import (  # noqa: E402
    BusConfig,
    DCPowerFlowConfig,
    FrequencyConverterConfig,
    MasterProblemConfig,
    PenaltiesConfig,
    TemporalConfig,
    TransformerConfig,
    TransmissionLineGeo,
)
from esfex.runner import Orchestrator, plan_network  # noqa: E402


def _line(line_id, a, b, mw, nodes):
    return TransmissionLineGeo(line_id=line_id, from_node=nodes[a], to_node=nodes[b], from_bus=a,
                               to_bus=b, capacity_mw=mw, reactance_pu=0.05)


def _bus(k, node, share=0.0, **kw):
    return BusConfig(bus_id=f"b{k}", parent_node=node, demand_fraction=share, **kw)


# Gas in node 0, two buses joined by *something* in node 1, load in node 2
_NODES = [0, 1, 1, 2]
_INSIDE = {
    "transformers": TransformerConfig(
        name="T", from_node=1, to_node=1, from_bus=1, to_bus=2, from_voltage_kv=220,
        to_voltage_kv=110, rated_power_mva=10.0, losses_fraction=0.0),
    "freq_converters": FrequencyConverterConfig(
        name="F", from_node=1, to_node=1, from_bus=1, to_bus=2, from_frequency_hz=60.0,
        to_frequency_hz=50.0, rated_power_mva=10.0, efficiency_a_to_b=1.0,
        efficiency_b_to_a=1.0, standby_losses_mw=0.0),
}


@pytest.mark.julia
@pytest.mark.parametrize("kind", list(_INSIDE))
@pytest.mark.parametrize("mode", ["perfect_foresight", "myopic", "benders"])
def test_what_joins_the_buses_of_a_node_limits_the_plan(tmp_path, kind, mode):
    """50 MW of load reach the cheap gas through 10 MW inside node 1. The plan
    used to build nothing and the dispatch shed 40 MW; it builds 40 MW beside
    the load."""
    load = np.zeros((8760, 3))
    load[:, 2] = 50.0
    np.savetxt(tmp_path / "load.csv", load, delimiter=",")
    gas = _make_generator("Gas", "Non-renewable", "Gas", [200.0, 0.0, 0.0],
                          degradation_rate=[0.0] * 3, min_power=[0.0] * 3,
                          invest_max_power=[0.0] * 3, fuel_cost=[20.0] * 3)
    new = _make_technology("new", "Gas", 3, tech_type="Non-renewable", invest_cost=1e5,
                           invest_max_power=0.0)
    new = new.model_copy(update={"invest_max_power": [0.0, 0.0, 500.0], "fuel_cost": [100.0] * 3,
                                 "min_power": [0.0] * 3,
                                 "degradation_rate": [0.0] * 3})
    system = _make_system_config(
        num_nodes=3, generators={"gas": gas}, technologies={"new": new},
        buses=[_bus(0, 0, 1.0), _bus(1, 1, 1.0), _bus(2, 1), _bus(3, 2, 1.0)])
    nodes = system.nodes.model_copy(update={
        "nodes_connections": [0.0, 200.0, 0.0, 200.0, 0.0, 200.0, 0.0, 200.0, 0.0],
        "transference_invest_max": [0.0] * 3, "reserve_static": [0.0] * 3,
        "reserve_dynamic": [0.0] * 3})
    system = system.model_copy(update={
        "demand_path": str(tmp_path / "load.csv"), "nodes": nodes,
        "transmission_lines_geo": [_line("L01", 0, 1, 200.0, _NODES),
                                   _line("L12", 2, 3, 200.0, _NODES)],
        kind: [_INSIDE[kind]], "reserve_static_default_ratio": 0.0,
        "penalties": PenaltiesConfig(loss_of_load=10000.0)})
    cfg = _make_esfex_config(
        system, simulation_mode="development",
        master_problem=(MasterProblemConfig(solver_method="benders", benders_processes=1)
                        if mode == "benders" else MasterProblemConfig(planning_mode=mode)),
        temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720, overlap_hours=0))
    results = Orchestrator(cfg, output_dir=tmp_path / "out").run(years=2, keep_arrays=True)
    built = sum(v for r in results for k, v in r.investments.items()
                if k.startswith("tech_investment_power_"))
    assert built == pytest.approx(40.0, rel=0.02)
    for r in results:
        assert float(np.nansum(r.load_shed_array)) < 1.0


def test_the_plan_keeps_the_network_of_the_first_year():
    system = _make_system_config(num_nodes=2, buses=[_bus(0, 0, 1.0), _bus(1, 1, 1.0)])
    system = system.model_copy(update={
        "transmission_lines_geo": [_line("L", 0, 1, 100.0, [0, 1])]})
    plan = plan_network(system)
    assert plan.transmission_lines_geo == system.transmission_lines_geo
    assert plan.generators is system.generators
    system.transmission_lines_geo[0].capacity_mw = 150.0
    system.nodes.nodes_connections = [1.0] * 4
    assert plan.transmission_lines_geo[0].capacity_mw == 100.0
    assert plan.nodes.nodes_connections != system.nodes.nodes_connections


def _jl(value, expression):
    from esfex.bridge.julia_setup import get_julia

    jl = get_julia()
    return jl.seval(f"x -> {expression}")(value)


@pytest.mark.julia
def test_a_link_has_its_terms_on_every_pair_of_buses_it_joins():
    """Two links between the same two nodes, at two voltages: both have the
    link's cost and limit, not the nodes'."""
    buses = [_bus(0, 0, 1.0), _bus(1, 0), _bus(2, 1, 1.0), _bus(3, 1)]
    nodes = _make_system_config(num_nodes=2).nodes
    nodes._corridor_invest = {(0, 1): (1.5e6, 80.0, 3)}
    net = convert_network_config(
        nodes, DCPowerFlowConfig(), buses=buses,
        transmission_lines_geo=[_line("a", 0, 2, 10.0, [0, 0, 1, 1]),
                                _line("b", 3, 1, 10.0, [0, 0, 1, 1]),
                                _line("in", 0, 1, 10.0, [0, 0, 1, 1])])
    assert _jl(net, "x.corridor_invest == Dict((1, 3) => (1.5e6, 80.0), (2, 4) => (1.5e6, 80.0))")
    assert _jl(net, "x.corridor_lead_time == Dict((1, 3) => 3, (2, 4) => 3)")


@pytest.mark.julia
def test_a_repeated_profile_crosses_once():
    rng = np.random.default_rng(0)
    a, b = rng.random(8760), rng.random(8760)
    profile = np.column_stack([a, b, a, a, b])
    jl = py_to_julia_profile(profile)
    assert _jl(jl, "size(x.data, 2)") == 2 and _jl(jl, "size(x)") == (8760, 5)
    assert np.array_equal(np.asarray(_jl(jl, "Matrix(x)")), profile)
    assert np.array_equal(np.asarray(_jl(jl, "Matrix(x[10:20, :])")), profile[9:20])
    assert np.array_equal(np.asarray(_jl(jl, "Matrix(x[:, [5, 1]])")), profile[:, [4, 0]])
    # A short one is not worth the search
    assert _jl(py_to_julia_profile(profile[:24]), "size(x.data, 2)") == 5
