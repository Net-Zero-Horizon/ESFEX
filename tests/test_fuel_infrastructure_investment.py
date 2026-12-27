"""Each fuel tank and route is expanded at its own cost and within its own limit.

The model had one set of numbers per fuel, those of its first facility and
route; the cost and the limit typed in the Studio reached nothing; and a tank
or a route without any was expanded for free.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_lead_time import _config, _every_kind  # noqa: E402

from esfex.config.schema import FuelInfrastructureConfig  # noqa: E402
from esfex.utils.fuel_infrastructure import fuel_infrastructure_by_fuel  # noqa: E402


def _tank(node, capacity=10.0, **more):
    return {"node": node, "fuels": ["Gas"], "fuel_params": {"Gas": {"capacity": capacity}}, **more}


def _route(i, j, capacity=8.0):
    return {"from_node": i, "to_node": j, "distance_km": 50.0,
            "fuel_params": {"Gas": {"capacity": capacity}}}


def _gas(storage=None, pipelines=None, nodes=3, routes=()):
    return fuel_infrastructure_by_fuel(
        {"storage_facilities": storage or {}, "transport_pipelines": pipelines or {}},
        nodes, routes)["Gas"]


def _built(sites):
    return [(s["cost"], s["room"]) for s in sites]


def test_a_tank_has_its_own_cost_and_limit():
    gas = _gas({
        "a": _tank(0, investment_cost=20.0, expansion_limit=2.0),
        "b": _tank(1, investment_cost=1000.0, invest_max_capacity=5.0, lifetime=15, lead_time=2),
        "c": _tank(2)})
    assert _built(gas["storage"]) == [(20.0, 20.0), (1000.0, 5.0), (0.0, 0.0)]
    assert (gas["storage"][1]["lifetime"], gas["storage"][1]["lead_time"]) == (15.0, 2)
    # A cost without a limit takes the documented one; a limit of 0 is one
    assert _built(_gas({"a": _tank(0, investment_cost=20.0),
                        "b": _tank(1, investment_cost=20.0, expansion_limit=0.0)}
                       )["storage"]) == [(20.0, 10.0), (20.0, 0.0), (0.0, 0.0)]
    # The fuel's own values win over the facility's
    both = _tank(0, investment_cost=20.0, invest_max_capacity=5.0)
    both["fuel_params"]["Gas"].update(investment_cost=30.0, expansion_limit=3.0)
    assert _built(_gas({"a": both})["storage"])[0] == (30.0, 30.0)


def test_two_tanks_at_a_node_share_one_room():
    gas = _gas({"a": _tank(0, investment_cost=10.0, invest_max_capacity=30.0, lead_time=1),
                "b": _tank(0, investment_cost=20.0, invest_max_capacity=10.0),
                "c": _tank(0)})
    assert gas["storage"][0] == dict(cost=12.5, room=40.0, lifetime=30.0, lead_time=1)


def test_a_route_takes_the_pipeline_between_its_nodes():
    routes = [_route(0, 1), _route(1, 0), _route(1, 2), _route(0, 2)]
    pipes = {"p": {"from_node": 0, "to_node": 1, "fuels": ["Gas"], "investment_cost": 4.0,
                   "invest_max_capacity": 100.0},
             "q": {"from_node": 2, "to_node": 1, "fuel": "Gas", "investment_cost": 6.0}}
    assert _built(_gas(pipelines=pipes, routes=routes)["transport"]) == [
        (4.0, 100.0), (4.0, 100.0), (6.0, 4.0), (0.0, 0.0)]
    # One that names no nodes stands for every route without its own
    pipes["all"] = {"fuel": "Gas", "investment_cost": 9.0, "expansion_limit": 1.0}
    assert _built(_gas(pipelines=pipes, routes=routes)["transport"])[-1] == (9.0, 8.0)


def test_systems_merged_keep_their_own(tmp_path):
    from esfex.runner import Orchestrator

    def system(name, cost):
        s = _every_kind(fuel_infrastructure=FuelInfrastructureConfig(
            storage_facilities={"t": {k: v for k, v in _tank(0, investment_cost=cost).items()
                                      if k != "node"}},
            transport_pipelines={"p": {"fuel": "Gas", "investment_cost": cost}}),
            fuel_transport_routes=[_route(0, 1)])
        return s.model_copy(update=dict(name=name))

    cfg = _config([], system("A", 5.0), system("B", 7.0))
    merged = Orchestrator(cfg, output_dir=tmp_path)._merge_systems(cfg)[0]
    gas = fuel_infrastructure_by_fuel(merged.fuel_infrastructure.model_dump(), merged.num_nodes,
                                      merged.fuel_transport_routes)["Gas"]
    assert _built(gas["storage"]) == [(5.0, 10.0), (0.0, 0.0), (7.0, 10.0), (0.0, 0.0)]
    assert _built(gas["transport"]) == [(5.0, 4.0), (7.0, 4.0)]


class TestStudio:
    """The cost and limit of the investment portfolio are the tank's."""

    @staticmethod
    def _saved(states, cfg, path):
        from esfex.config import load_config
        from esfex.visualization.data.serializer import config_to_global_settings, gui_state_to_yaml

        gui_state_to_yaml(states, cfg, path, global_settings=config_to_global_settings(cfg))
        return load_config(path)

    @staticmethod
    def _entry(states):
        return [(e.node_data[0].invest_cost, e.node_data[0].invest_max)
                for e in states["A"].investment_portfolio.values()
                if e.technology_type == "fuel_storage"]

    def test_what_is_typed_is_built(self, tmp_path):
        from esfex.visualization.data.gui_model import GuiInvestmentEntry, GuiInvestmentNodeData
        from esfex.visualization.data.serializer import config_to_gui_states

        cfg = _config([], _every_kind(fuel_infrastructure=FuelInfrastructureConfig(
            storage_facilities={"t": _tank(1)})), None)
        states = config_to_gui_states(cfg)
        assert self._entry(states) == []
        # A row per node: the tank's is the one that counts
        states["A"].investment_portfolio["new"] = GuiInvestmentEntry(
            entry_id="new", name="Tank", technology_type="fuel_storage", target_key="t",
            node_data=[GuiInvestmentNodeData(node_index=0),
                       GuiInvestmentNodeData(node_index=1, invest_cost=1000.0, invest_max=5.0)])
        cfg = self._saved(states, cfg, tmp_path / "a.yaml")
        assert _built(self._model(cfg)["Gas"]["storage"]) == [(0.0, 0.0), (1000.0, 5.0)]
        # Read back, and taken out again
        states = config_to_gui_states(cfg)
        assert self._entry(states) == [(1000.0, 5.0)]
        states["A"].investment_portfolio.clear()
        cfg = self._saved(states, cfg, tmp_path / "b.yaml")
        assert _built(self._model(cfg)["Gas"]["storage"]) == [(0.0, 0.0)] * 2

    @staticmethod
    def _model(cfg):
        s = cfg.systems["A"]
        return fuel_infrastructure_by_fuel(s.fuel_infrastructure.model_dump(), s.num_nodes,
                                           s.fuel_transport_routes)

    @pytest.mark.parametrize("fuels,entry", [
        (["Gas"], [(9.0, 20.0)]),            # the portfolio's
        (["Gas", "Oil"], []),                # the limit is a share of each fuel's tank
    ])
    def test_a_file_keeps_its_meaning(self, tmp_path, fuels, entry):
        from esfex.visualization.data.serializer import config_to_gui_states

        tank = {"node": 0, "fuels": fuels, "investment_cost": 9.0, "expansion_limit": 2.0,
                "lifetime": 12, "fuel_params": {f: {"capacity": 10.0 * (i + 1)}
                                                for i, f in enumerate(fuels)}}
        cfg = _config([], _every_kind(fuel_infrastructure=FuelInfrastructureConfig(
            storage_facilities={"t": tank})), None)
        states = config_to_gui_states(cfg)
        assert self._entry(states) == entry
        again = self._saved(states, cfg, tmp_path / "a.yaml")
        assert {f: e["storage"] for f, e in self._model(again).items()} == \
            {f: e["storage"] for f, e in self._model(cfg).items()}

    def test_projects_of_earlier_versions(self):
        from esfex.visualization.data.serializer import config_to_gui_states

        cfg = _config([], _every_kind(fuel_infrastructure=FuelInfrastructureConfig(
            storage_facilities={"t": _tank(0, invest_cost=1000.0, invest_max_capacity=5.0)})), None)
        assert self._entry(config_to_gui_states(cfg)) == [(1000.0, 5.0)]
        assert _built(self._model(cfg)["Gas"]["storage"])[0] == (1000.0, 5.0)


@pytest.mark.julia
def test_julia_gets_each_tank_and_route():
    from esfex.bridge.adapters import PrimaryEnergyAdapter

    infra = {"storage_facilities": {
                 "a": _tank(0, investment_cost=20.0, expansion_limit=2.0),
                 "b": _tank(1, investment_cost=1000.0, invest_max_capacity=5.0, lead_time=2)},
             "transport_pipelines": {"p": {"fuel": "Gas", "investment_cost": 4.0}}}
    pe = PrimaryEnergyAdapter(
        fuels_config={"Gas": {"unit": "t", "max_availability": [0.0] * 2, "import_cost": [0.0] * 2,
                              "storage_capacity": [10.0] * 2, "initial_storage_level": [0.5] * 2}},
        fuels_definition={"Gas": {"price_base": 1.0, "energy_content": 10.0}},
        infrastructure_config=infra, non_electric_demand={}, transport_distances=[],
        transport_routes=[_route(0, 1)], generators=[], year=2025, base_year=2025, hours=24, num_nodes=2, penalties_config={})
    gas = pe._create_julia_input().infrastructure["Gas"]
    assert [(s.cost, s.room, s.lifetime, int(s.lead_time)) for s in gas.storage] == [
        (20.0, 20.0, 30.0, 0), (1000.0, 5.0, 30.0, 2)]
    assert [(s.cost, s.room, s.lifetime) for s in gas.transport] == [(4.0, 4.0, 20.0)]
    assert np.isclose(gas.storage_efficiency, 1.0)
