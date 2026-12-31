"""The converters inside a node are part of the plan.

The AC and the DC bus of an HVDC terminal sit in one node, as do the two
sides of a frequency converter between grids. The master, whose network had
one bus per node, left those converters out: a node could take from a DC line
more than its terminal passes, and two grids that met in a node were one. It
now plans on the dispatch's buses, where only a converter with both ends on
the same bus joins nothing.
"""

import sys
from types import SimpleNamespace

import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_runner import _make_esfex_config, _make_generator  # noqa: E402
from test_zones import _make_system_config  # noqa: E402

from esfex.bridge.adapters import master_converter_index  # noqa: E402
from esfex.bridge.converters import converter_ends  # noqa: E402
from esfex.config.schema import (  # noqa: E402
    ACDCConverterConfig,
    BusConfig,
    PenaltiesConfig,
    TemporalConfig,
    TransmissionLineGeo,
)
from esfex.runner import Orchestrator  # noqa: E402


def _bus(bus_id, node, current="AC", demand_fraction=0.0):
    return BusConfig(bus_id=bus_id, parent_node=node, current_type=current,
                     demand_fraction=demand_fraction)


def _conv(name, from_bus, to_bus, from_node, to_node, rated, **kw):
    return ACDCConverterConfig(
        name=name, from_node=from_node, to_node=to_node, from_bus=from_bus, to_bus=to_bus,
        rated_power_mva=rated, efficiency_rectify=1.0, efficiency_invert=1.0,
        standby_losses_mw=0.0, **kw)


# Two nodes: an AC bus and the DC bus of an HVDC terminal in each, a DC line
# between the DC buses
_BUSES = [_bus("ac0", 0, demand_fraction=1.0), _bus("dc0", 0, "DC"),
          _bus("dc1", 1, "DC"), _bus("ac1", 1, demand_fraction=1.0)]


def _converters():
    return [_conv("terminal 0", 0, 1, 0, 0, 100.0),
            _conv("terminal 1", 3, 2, 1, 1, 100.0),
            # From the AC bus of node 0 to the DC bus of node 1, built by the master
            _conv("between nodes", 0, 2, 0, 1, 1.0, invest_cost=1000.0,
                  invest_max_power=100.0)]


def test_converter_ends_are_its_buses_or_its_nodes():
    assert converter_ends(SimpleNamespace(from_bus=4, to_bus=7, from_node=0, to_node=1)) == (4, 7)
    assert converter_ends(SimpleNamespace(from_bus=None, to_bus=None,
                                          from_node=0, to_node=1)) == (0, 1)


def test_a_converter_from_a_bus_to_itself_joins_nothing():
    system = _make_system_config(num_nodes=2, buses=_BUSES)
    system = system.model_copy(update={
        "acdc_converters": [_conv("itself", 0, 0, 0, 0, 5.0), *_converters()]})
    for merged in Orchestrator._merge_systems(_make_esfex_config(system))[:2]:
        assert master_converter_index(merged.acdc_converters) == [1, 2, 3]
    assert master_converter_index([]) == []


@pytest.mark.julia
def test_the_master_serves_demand_through_converters_between_nodes(tmp_path):
    """Gas at node 0, 50 MW of load at node 1, a 10 MW DC line between the
    terminals and a 1 MW converter from node 0 to node 1 that the master may
    build, whose power leaves node 1's DC bus by its terminal. The master builds the 39 MW the converter between the nodes lacks, the
    dispatch's converter of the same index gets them and nothing is shed."""
    demand = tmp_path / "demand.csv"
    load = np.zeros((8760, 2))
    load[:, 1] = 50.0
    np.savetxt(demand, load, delimiter=",")
    gas = _make_generator("Gas", "Non-renewable", "Gas", [200.0, 0.0],
                          degradation_rate=[0.0] * 2, min_power=[0.0] * 2,
                          invest_max_power=[0.0] * 2, fuel_cost=[20.0] * 2,
                          bus_id_per_node={0: "ac0"})
    system = _make_system_config(num_nodes=2, generators={"gas": gas}, buses=_BUSES)
    nodes = system.nodes.model_copy(update={
        "nodes_connections": [0.0, 10.0, 10.0, 0.0], "transference_invest_max": [0.0, 0.0],
        "reserve_static": [0.0, 0.0], "reserve_dynamic": [0.0, 0.0]})
    line = TransmissionLineGeo(line_id="dc", from_node=0, to_node=1, from_bus=1, to_bus=2,
                               capacity_mw=10.0, reactance_pu=0.05)
    system = system.model_copy(update={
        "demand_path": str(demand), "nodes": nodes, "acdc_converters": _converters(),
        "transmission_lines_geo": [line], "reserve_static_default_ratio": 0.0,
        "penalties": PenaltiesConfig(loss_of_load=10000.0)})
    cfg = _make_esfex_config(
        system, simulation_mode="development",
        temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720, overlap_hours=0))
    orch = Orchestrator(cfg, output_dir=tmp_path / "out")
    result = orch.run(years=1, keep_arrays=True)[0]

    built = {k: v for k, v in result.investments.items() if k.startswith("converter_investment_")}
    assert built == {"converter_investment_acdc_2": pytest.approx(39.0, abs=0.5)}
    assert [c.rated_power_mva for c in orch.primary_system.acdc_converters] == pytest.approx(
        [100.0, 100.0, 1.0 + built["converter_investment_acdc_2"]])
    assert float(np.nansum(result.load_shed_array)) < 1.0
