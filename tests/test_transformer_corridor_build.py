"""Transmission built on a pair of buses joined by transformers only.

Every bus takes its node's ``transference_invest_max``, so the master offers
transmission investment on a pair of buses joined by a transformer and no
line, charges it at the node's ``transference_invest_cost`` and counts what
it builds on the transformer's limit. The runner handed the master's builds
to lines only: the dispatch kept the transformer's rating and shed the load
the master had planned to serve through it.

The master also built its network only when the system had line data, so in
a system whose only branches are transformers every bus was an island in the
plan.
"""

import sys
from types import SimpleNamespace

import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_runner import _make_esfex_config, _make_generator  # noqa: E402
from test_zones import _make_system_config  # noqa: E402

from esfex.bridge.converters import transformer_bus_pairs  # noqa: E402
from esfex.config.schema import (  # noqa: E402
    BusConfig,
    PenaltiesConfig,
    TemporalConfig,
    TransformerConfig,
    TransmissionLineGeo,
)
from esfex.runner import Orchestrator, add_corridor_builds, transformers_by_pair  # noqa: E402


def _trafo(name, from_bus, to_bus, mva, node=0, to_node=None):
    return TransformerConfig(
        name=name, from_node=node, to_node=node if to_node is None else to_node,
        from_bus=from_bus, to_bus=to_bus, from_voltage_kv=220.0, to_voltage_kv=110.0,
        rated_power_mva=mva, losses_fraction=0.0)


def _line(line_id, from_bus, to_bus, mw):
    return TransmissionLineGeo(line_id=line_id, from_node=0, to_node=0, from_bus=from_bus,
                               to_bus=to_bus, capacity_mw=mw, reactance_pu=0.05)


def _buses(nodes):
    return [BusConfig(bus_id=f"b{i}", parent_node=n, demand_fraction=0.0)
            for i, n in enumerate(nodes)]


def test_transformer_bus_pairs_are_the_ends_the_models_receive():
    buses = _buses([0, 0, 0])
    # Its buses; its nodes when it names no bus
    assert transformer_bus_pairs([_trafo("T", 1, 2, 10.0)], None, buses) == [(1, 2)]
    by_node = TransformerConfig(name="T", from_node=0, to_node=1, from_voltage_kv=220.0,
                                to_voltage_kv=110.0, rated_power_mva=10.0)
    assert transformer_bus_pairs([by_node], None, None, 2) == [(0, 1)]
    # Both ends on bus 0 and a wire line from the transformer to bus b2:
    # b2 is its distribution side
    wire = TransmissionLineGeo(
        line_id="w", from_node=0, to_node=0, from_endpoint_type="transformer",
        from_endpoint_id="0", to_endpoint_type="bus", to_endpoint_id="b2")
    assert transformer_bus_pairs([_trafo("T", 0, 0, 10.0)], [wire], buses) == [(0, 2)]


def test_transformers_are_grouped_by_bus_pair_or_by_node_pair():
    t01, t10, t22 = _trafo("A", 0, 1, 10.0), _trafo("B", 1, 0, 30.0), _trafo("C", 2, 2, 5.0)
    system = SimpleNamespace(buses=_buses([0, 1, 1]), num_nodes=2, transmission_lines_geo=[], transmission_interfaces=[],
                             transformers=[t01, t10, t22])
    # Either way round is the same pair; one from a bus to itself joins nothing
    assert transformers_by_pair(system) == {(0, 1): [t01, t10]}
    assert transformers_by_pair(system, by_node=True) == {(0, 1): [t01, t10]}
    inside = SimpleNamespace(buses=_buses([0, 0]), num_nodes=1, transmission_lines_geo=[], transmission_interfaces=[],
                             transformers=[t01])
    assert transformers_by_pair(inside) == {(0, 1): [t01]}
    assert transformers_by_pair(inside, by_node=True) == {}       # both ends in node 0


def test_corridor_build_raises_the_transformers_of_a_pair_without_a_line():
    line = SimpleNamespace(from_bus=0, to_bus=1, capacity_mw=100.0)
    beside = _trafo("beside the line", 0, 1, 50.0)
    small, large = _trafo("T1", 1, 2, 10.0), _trafo("T2", 2, 1, 30.0)
    system = SimpleNamespace(buses=_buses([0, 0, 0]), num_nodes=1,
                             transmission_lines_geo=[line], transmission_interfaces=[],
                             transformers=[beside, small, large],
                             nodes=SimpleNamespace(nodes_connections=[0.0]))
    add_corridor_builds(system, {(0, 1): 10.0, (1, 2): 40.0})
    # A pair with a line: the line takes the build, the transformer nothing
    assert line.capacity_mw == pytest.approx(110.0)
    assert beside.rated_power_mva == pytest.approx(50.0)
    # A pair with transformers only: they share it by rating
    assert [small.rated_power_mva, large.rated_power_mva] == pytest.approx([20.0, 60.0])
    # Both buses in one node: the node matrix has nothing to gain
    assert system.nodes.nodes_connections == [0.0]


def _orchestrator(master, operational, num_nodes):
    orch = Orchestrator.__new__(Orchestrator)
    orch.master_system = master
    orch.primary_system = operational
    orch._num_nodes = num_nodes
    return orch


def test_dispatch_network_gets_the_build_on_a_transformer_of_a_bus_level_master():
    system = _make_system_config(num_nodes=1, coords=[(21.0, -80.0)], buses=_buses([0, 0, 0]))
    system = system.model_copy(update={
        "transmission_lines_geo": [_line("L01", 0, 1, 200.0)],
        "transformers": [_trafo("T1", 1, 2, 10.0)]})
    orch = _orchestrator(system, system, 1)
    orch._apply_transfer_investments({"transfer_investment_1_2": 70.0,
                                      "transfer_investment_2_1": 70.0,
                                      "transfer_investment_0_1": 5.0})
    assert system.transformers[0].rated_power_mva == pytest.approx(80.0)
    assert system.transmission_lines_geo[0].capacity_mw == pytest.approx(205.0)


def test_dispatch_network_gets_the_build_on_a_transformer_between_two_nodes():
    """A node-level master indexes nodes: with no line between the two nodes,
    the build goes to the transformer that joins them."""
    operational = _make_system_config(num_nodes=2, buses=_buses([0, 1]))
    operational = operational.model_copy(update={
        "transformers": [_trafo("T1", 0, 1, 10.0, node=0, to_node=1)]})
    master = operational.model_copy(update={"buses": []})
    orch = _orchestrator(master, operational, 2)
    orch._apply_transfer_investments({"transfer_investment_0_1": 25.0})
    assert operational.transformers[0].rated_power_mva == pytest.approx(35.0)
    conn = np.array(operational.nodes.nodes_connections).reshape(2, 2)
    assert conn[0, 1] == conn[1, 0] == 25.0


def _plan_and_dispatch(tmp_path, buses, lines, transformers):
    """Master and dispatch of one year: a cheap 200 MW unit at ``b0``, 80 MW
    of demand at the bus that takes it, 200 MW of transmission investment
    at the node."""
    demand = tmp_path / "demand.csv"
    np.savetxt(demand, np.full(8760, 80.0))
    gas = _make_generator("Gas", "Non-renewable", "Gas", [200.0], degradation_rate=[0.0],
                          fuel_cost=[20.0], invest_max_power=[0.0], bus_id_per_node={0: "b0"})
    system = _make_system_config(num_nodes=1, coords=[(21.0, -80.0)],
                                 generators={"gas": gas}, buses=buses)
    nodes = system.nodes.model_copy(update={"transference_invest_max": [200.0],
                                            "transference_invest_cost": [1000.0]})
    system = system.model_copy(update={
        "demand_path": str(demand), "nodes": nodes,
        "transmission_lines_geo": lines, "transformers": transformers,
        "penalties": PenaltiesConfig(loss_of_load=10000.0)})
    cfg = _make_esfex_config(
        system, simulation_mode="development",
        temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720, overlap_hours=0))
    orch = Orchestrator(cfg, output_dir=tmp_path / "out")
    return orch, orch.run(years=1, keep_arrays=True)[0]


def _bus(bus_id, kv, demand_fraction=0.0):
    return BusConfig(bus_id=bus_id, parent_node=0, demand_fraction=demand_fraction,
                     voltage_kv=kv)


@pytest.mark.julia
def test_master_build_on_a_transformer_reaches_the_dispatch(tmp_path):
    """End to end: a cheap unit at b0, a 200 MW line to b1 and a 10 MVA
    transformer from b1 to b2, where the 80 MW of demand are. The master
    builds the 70 MW the transformer lacks on the pair b1-b2, and the
    dispatch serves the demand through a transformer of 80 MVA."""
    orch, result = _plan_and_dispatch(
        tmp_path, [_bus("b0", 220.0), _bus("b1", 220.0), _bus("b2", 110.0, 1.0)],
        [_line("L01", 0, 1, 200.0)], [_trafo("T1", 1, 2, 10.0)])

    built = result.investments.get("transfer_investment_1_2", 0.0)
    assert built == pytest.approx(70.0, abs=0.1)
    assert result.investments.get("transfer_investment_0_1", 0.0) == pytest.approx(0.0, abs=1e-6)
    assert orch.primary_system.transformers[0].rated_power_mva == pytest.approx(10.0 + built)
    assert orch.primary_system.transmission_lines_geo[0].capacity_mw == pytest.approx(200.0)
    assert float(np.asarray(result.load_shed_array).sum()) == pytest.approx(0.0, abs=1e-3)


@pytest.mark.julia
def test_master_plans_through_a_transformer_in_a_system_without_lines(tmp_path):
    """End to end: the unit's bus and the demand's bus are joined by a
    10 MVA transformer and the system has no line. The master built its
    network only with line data: it saw two islands, shed all the demand
    and built nothing, while the dispatch passed 10 MW through the
    transformer. It plans on the dispatch's network: it builds the 70 MW
    the transformer lacks, and nothing is shed."""
    orch, result = _plan_and_dispatch(
        tmp_path, [_bus("b0", 220.0), _bus("b1", 110.0, 1.0)], [],
        [_trafo("T1", 0, 1, 10.0)])

    built = result.investments.get("transfer_investment_0_1", 0.0)
    assert built == pytest.approx(70.0, abs=0.1)
    assert orch.primary_system.transformers[0].rated_power_mva == pytest.approx(10.0 + built)
    assert float(np.asarray(result.load_shed_array).sum()) == pytest.approx(0.0, abs=1e-3)
