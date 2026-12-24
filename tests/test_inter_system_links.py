"""What an inter-system link carries into the merged network.

Its investment cost and limit were written into its two end nodes, so the
nodes' own lines cost what the link did and its limit was theirs. A link of
0 MW never reached the master, which could not build it. Two links between
the same nodes counted as the larger one in the master. Its current type and
its bus were lost.
"""

import sys

import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_runner import _make_esfex_config, _make_generator, _make_system_config  # noqa: E402

from esfex.config.schema import (  # noqa: E402
    BusConfig,
    MasterProblemConfig,
    MetaNetworkConfig,
    PenaltiesConfig,
    SystemLinkConfig,
    TemporalConfig,
    TransmissionLineGeo,
)
from esfex.investment_zones import network_islands  # noqa: E402
from esfex.runner import Orchestrator, _link_investment  # noqa: E402


def _link(**kw):
    d = dict(systems=["A", "B"], connections=[[0, 0]], existing_capacity_MW=[0.0],
             max_investment_MW=[80.0], investment_cost_per_MW=[1.5e6],
             distance_km=[200.0], cost_per_mw_km=[0.0])
    return SystemLinkConfig(**{**d, **kw})


def _system(name, gens=None, **update):
    s = _make_system_config(num_nodes=2, generators=gens or {}, name=name)
    return s.model_copy(update={
        "nodes": s.nodes.model_copy(update={
            "nodes_connections": [0.0, 200.0, 200.0, 0.0],
            "transference_invest_cost": [1e5, 1e5],
            "transference_invest_max": [5000.0, 5000.0]}),
        "fuel_transport_distances": [[0.0, 40.0], [40.0, 0.0]],
        "penalties": PenaltiesConfig(loss_of_load=10000.0), **update})


def _config(links, a=None, b=None, **kw):
    a, b = a or _system("A"), b or _system("B")
    return _make_esfex_config(a, systems={"A": a, "B": b}, meta_network=MetaNetworkConfig(
        systems=["A", "B"], systems_links=links), **kw)


def _lines(system):
    return {(ln.from_node, ln.to_node, ln.current_type): ln.capacity_mw
            for ln in system.transmission_lines_geo}


def test_a_link_has_its_own_cost_and_limit():
    master, _, _ = Orchestrator._merge_systems(_config([_link()]))
    # A0 = 0, B0 = 2: the nodes' own lines keep the nodes' values
    assert master.nodes.transference_invest_cost == [1e5] * 4
    assert master.nodes.transference_invest_max == [5000.0] * 4
    assert master.nodes._corridor_invest == {(0, 2): (1.5e6, 80.0, 0)}
    # They survive the copies a run makes of its master
    assert master.model_copy(deep=True).nodes._corridor_invest == {(0, 2): (1.5e6, 80.0, 0)}


def test_a_link_of_0_mw_is_a_candidate_of_the_master():
    master, _, _ = Orchestrator._merge_systems(_config([_link()]))
    assert _lines(master) == {(0, 1, "AC"): 200.0, (0, 2, "AC"): 0.0, (2, 3, "AC"): 200.0}
    # Not one that cannot grow, whatever its nodes allow
    master, _, _ = Orchestrator._merge_systems(_config([_link(max_investment_MW=[0.0])]))
    assert set(_lines(master)) == {(0, 1, "AC"), (2, 3, "AC")}


def test_links_between_the_same_nodes_add_up(caplog):
    links = [_link(existing_capacity_MW=[300.0]),
             _link(existing_capacity_MW=[100.0], investment_cost_per_MW=[2e6],
                   max_investment_MW=[20.0], current_type=["DC"], resistance_pu=[0.01])]
    with caplog.at_level("WARNING"):
        master, op, _ = Orchestrator._merge_systems(_config(links))
    assert master.nodes._corridor_invest == {(0, 2): (2e6, 100.0, 0)}
    assert "different investment costs" in caplog.text
    # The master holds the 400 MW of the dispatch, the DC ones apart
    lines = _lines(master)
    assert lines[(0, 2, "AC")] == pytest.approx(300.0)
    assert lines[(0, 2, "DC")] == pytest.approx(100.0)
    assert master.nodes.nodes_connections[2] == 400.0
    dc = next(ln for ln in master.transmission_lines_geo if ln.current_type == "DC")
    assert dc.resistance_pu == pytest.approx(0.01)
    assert sum(ln.capacity_mw for ln in op.transmission_lines_geo
               if (ln.from_node, ln.to_node) == (0, 2)) == 400.0
    # The cost of a link that cannot grow does not count
    assert _link_investment([_link(), _link(max_investment_MW=[0.0], investment_cost_per_MW=[9e6])],
                            {"A": 0, "B": 2}) == {(0, 2): (1.5e6, 80.0, 0)}


def test_a_link_that_grows_at_no_cost_is_named(caplog):
    with caplog.at_level("WARNING"):
        _link_investment([_link(investment_cost_per_MW=[0.0])], {"A": 0, "B": 2})
    assert "at no cost" in caplog.text


def test_a_link_keeps_its_electrical_data():
    link = _link(existing_capacity_MW=[100.0], current_type=["DC"], frequency_hz=[0.0],
                 voltage_kv=[400.0], num_circuits=[2], line_type=["submarine"])
    master, op, _ = Orchestrator._merge_systems(_config([link]))
    line = op.transmission_lines_geo[0]
    assert (line.current_type, line.voltage_kv, line.num_circuits, line.line_type) == (
        "DC", 400.0, 2, "submarine")
    # A DC link joins no synchronous areas
    assert network_islands(master) == [[0, 1], [2, 3]]
    # Without them (the Studio writes 0 or "" for a blank field): the defaults
    link = _link(voltage_kv=[0.0], line_type=[""], frequency_hz=[0.0])
    line = Orchestrator._merge_systems(_config([link]))[1].transmission_lines_geo[0]
    assert (line.current_type, line.voltage_kv, line.line_type, line.frequency_hz) == (
        "AC", None, None, 50.0)


def _buses(name):
    return [BusConfig(bus_id=f"{name}66", parent_node=0, voltage_kv=66.0),
            BusConfig(bus_id=f"{name}500", parent_node=0, voltage_kv=500.0),
            BusConfig(bus_id=f"{name}1", parent_node=1, voltage_kv=66.0)]


@pytest.mark.parametrize("ref, bus, warns", [
    ({"element_type": "bus", "element_id": "A500"}, 1, False),
    ({"element_type": "node", "element_id": "0"}, 0, False),
    ({"element_type": "bus", "element_id": "gone"}, 0, True),
    # A bus of another node than the connection's
    ({"element_type": "bus", "element_id": "A1"}, 0, True),
])
def test_a_link_joins_the_bus_its_endpoint_names(caplog, ref, bus, warns):
    a, b = _system("A", buses=_buses("A")), _system("B", buses=_buses("B"))
    link = _link(endpoints=[[ref, {"element_type": "bus", "element_id": "B500"}]])
    with caplog.at_level("WARNING"):
        _, op, _ = Orchestrator._merge_systems(_config([link], a, b))
    line = op.transmission_lines_geo[0]
    assert (line.from_bus, line.to_bus) == (bus, 4)
    assert ("has no bus" in caplog.text) is warns


def test_the_reduction_leaves_a_dc_line_alone():
    from esfex.topology import reduce_network

    def line(k, i, j, **kw):
        return TransmissionLineGeo(line_id=k, from_node=0, to_node=0, from_bus=i, to_bus=j,
                                   capacity_mw=100.0, reactance_pu=0.1, **kw)

    # 0 –AC– 1 –DC– 2 –AC– 3, with 1 and 2 plain connection buses, and an AC
    # line beside the DC one
    buses = [BusConfig(bus_id=str(i), parent_node=0,
                       role="connection" if i in (1, 2) else "mixed",
                       demand_fraction=0.0 if i in (1, 2) else 0.5) for i in range(4)]
    s = _make_system_config(num_nodes=1, generators={})
    s = s.model_copy(update={"buses": buses, "transmission_lines_geo": [
        line("a", 0, 1), line("dc", 1, 2, current_type="DC"), line("ac", 1, 2), line("b", 2, 3)]})
    reduced, _ = reduce_network(s)
    assert len(reduced.buses) == 4
    (dc,) = [ln for ln in reduced.transmission_lines_geo if ln.current_type == "DC"]
    assert (dc.line_id, dc.from_bus, dc.to_bus, dc.capacity_mw) == ("dc", 1, 2, 100.0)
    assert len(reduced.transmission_lines_geo) == 4


@pytest.mark.julia
@pytest.mark.parametrize("mode", ["perfect_foresight", "myopic"])
def test_the_master_builds_a_link_of_0_mw_up_to_its_limit(tmp_path, mode):
    """A has the cheap plant, B 100 MW of load and a dear one. The link pays
    for itself in weeks: it is built to its own 80 MW, not to the 5000 MW of
    its nodes, and the dispatch carries them."""
    np.savetxt(tmp_path / "a.csv", np.zeros((8760, 2)), delimiter=",")
    np.savetxt(tmp_path / "b.csv", np.tile([100.0, 0.0], (8760, 1)), delimiter=",")

    def gen(name, cost):
        return {name.lower(): _make_generator(
            name, "Non-renewable", "Gas", [300.0, 0.0], degradation_rate=[0.0, 0.0],
            min_power=[0.0, 0.0], fuel_cost=[cost, cost])}

    a = _system("A", gen("Cheap", 10.0), demand_path=str(tmp_path / "a.csv"))
    b = _system("B", gen("Dear", 200.0), demand_path=str(tmp_path / "b.csv"))
    cfg = _config(
        [_link(current_type=["DC"], investment_cost_per_MW=[1e5], resistance_pu=[0.0])], a, b,
        simulation_mode="development",
        master_problem=MasterProblemConfig(planning_mode=mode, representative_days=1),
        temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720, overlap_hours=0))
    orch = Orchestrator(cfg, output_dir=tmp_path / "out")
    results = orch.run(years=2, keep_arrays=True)
    assert orch.primary_system.transmission_lines_geo[0].capacity_mw == pytest.approx(80.0, abs=0.1)
    for res in results:
        gen_mw = np.nansum(res.gen_output, axis=(1, 2)) / res.gen_output.shape[2]
        assert gen_mw == pytest.approx([80.0, 20.0], abs=0.2)
