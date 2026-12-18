"""Investment zones: how the configuration gives them and the synchronous
areas a zone must stay inside.

The model side (one site per candidate and zone, shares by build limit, the
zone's limit and capacity-weighted data) is tested in
``src/esfex/julia/test/runtests.jl`` ("investment zones: the candidates of
several nodes decided together").
"""

import sys
from types import SimpleNamespace

import numpy as np
import pytest
from pydantic import ValidationError

from esfex.config.schema import MasterProblemConfig
from esfex.investment_zones import (
    check_zones,
    kmeans_zones,
    master_investment_zones,
    network_islands,
    share_zones,
    system_zone_nodes,
)

sys.path.insert(0, "tests")
from test_zones import _make_system_config  # noqa: E402


def _system(n, *, adjacency=None, lines=(), transformers=()):
    return SimpleNamespace(
        num_nodes=n,
        nodes=SimpleNamespace(nodes_connections=adjacency or []),
        transmission_lines_geo=[
            SimpleNamespace(from_node=i, to_node=j, capacity_mw=cap, current_type=kind)
            for i, j, cap, kind in lines],
        transformers=[SimpleNamespace(from_node=i, to_node=j) for i, j in transformers])


def test_islands_follow_ac_lines_and_transformers():
    system = _system(6, lines=[(0, 1, 100.0, "AC"), (3, 4, None, "AC")],
                     transformers=[(1, 2)])
    assert network_islands(system) == [[0, 1, 2], [3, 4], [5]]


def test_dc_lines_and_lines_without_capacity_do_not_join_areas():
    system = _system(4, lines=[(0, 1, 100.0, "DC"), (1, 2, 0.0, "AC"), (2, 3, 50.0, "AC")])
    assert network_islands(system) == [[0], [1], [2, 3]]


def test_a_dc_line_in_the_adjacency_matrix_does_not_join_areas():
    """The matrix holds the MW of every line, DC ones too (as the Studio
    saves it): a pair joined by a line takes its area from the line."""
    lines = [(0, 1, 100.0, "AC"), (2, 3, 100.0, "AC"), (1, 2, 300.0, "DC"), (3, 4, 0.0, "AC")]
    adjacency = [0.0] * 36
    for i, j, cap, _ in lines:
        adjacency[i * 6 + j] = adjacency[j * 6 + i] = cap
    # The matrix's own connection of node 5, with no line (a zone's node)
    adjacency[4 * 6 + 5] = adjacency[5 * 6 + 4] = 0.001
    # A line without capacity whose pair the matrix gives MW still joins nothing
    adjacency[3 * 6 + 4] = adjacency[4 * 6 + 3] = 20.0
    system = _system(6, adjacency=adjacency, lines=lines)
    assert network_islands(system) == [[0, 1], [2, 3], [4, 5]]


def test_islands_follow_the_adjacency_matrix():
    # 3 nodes, 0-2 joined in one direction of the matrix only
    adjacency = [0.0, 0.0, 30.0,
                 0.0, 0.0, 0.0,
                 0.0, 0.0, 0.0]
    assert network_islands(_system(3, adjacency=adjacency)) == [[0, 2], [1]]
    # A matrix of another size is not a node adjacency: every node alone
    assert network_islands(_system(3, adjacency=[1.0, 1.0])) == [[0], [1], [2]]


def test_zones_are_shared_among_areas_by_weight():
    # 12 zones over areas holding 90, 8 and 2 % of the demand: at least one
    # each, the rest where the squared distance to the shares is least
    assert share_zones([90.0, 8.0, 2.0], [132, 3, 1], 12) == [10, 1, 1]
    assert share_zones([50.0, 50.0], [10, 10], 5) == [3, 2]
    # Fewer zones than areas: one each; more than nodes: one per node
    assert share_zones([90.0, 8.0, 2.0], [132, 3, 1], 1) == [1, 1, 1]
    assert share_zones([1.0, 1.0], [2, 3], 10) == [2, 3]
    # An area never gets more zones than nodes
    assert share_zones([99.0, 1.0], [2, 10], 6) == [2, 4]
    # No weight at all: equal shares
    assert share_zones([0.0, 0.0], [5, 5], 4) == [2, 2]


def test_kmeans_zones_group_near_nodes_inside_their_area():
    # Two clumps of three nodes in area A, far apart; area B has one node
    coordinates = [(0.0, 0.0), (0.1, 0.0), (0.0, 0.1),
                   (5.0, 5.0), (5.1, 5.0), (5.0, 5.1), (0.05, 0.05)]
    weights = [1.0] * 7
    areas = [[0, 1, 2, 3, 4, 5], [6]]
    # 3 zones: two for A (its clumps), B's single node stays alone
    assert kmeans_zones(coordinates, weights, areas, 3) == [[0, 1, 2], [3, 4, 5]]
    # One zone per area: A whole; B has one node, no zone
    assert kmeans_zones(coordinates, weights, areas, 1) == [[0, 1, 2, 3, 4, 5]]
    # As many zones as nodes: nobody shares
    assert kmeans_zones(coordinates, weights, areas, 7) == []
    # The same input gives the same zones
    assert kmeans_zones(coordinates, weights, areas, 4) == \
        kmeans_zones(coordinates, weights, areas, 4)


def test_check_zones_rejects_what_cannot_share_a_build():
    areas = [[0, 1, 2], [3, 4]]
    names = ["A", "B", "C", "D", "E"]
    assert check_zones([[2, 0], [3, 4], [1]], areas, names) == [[0, 2], [3, 4]]
    with pytest.raises(ValueError, match="not a node"):
        check_zones([[0, 7]], areas, names)
    with pytest.raises(ValueError, match=r"node B \(1\) is already in zone 1"):
        check_zones([[0, 1], [1, 2]], areas, names)
    with pytest.raises(ValueError, match=r"nodes A \(0\) and D \(3\) are not in one"):
        check_zones([[0, 3]], areas, names)


# Two clumps of three nodes joined in one area (0-5) and an island (6, 7)
_COORDS = [(0.0, 0.0), (0.1, 0.0), (0.0, 0.1), (5.0, 5.0), (5.1, 5.0), (5.0, 5.1),
           (9.0, 9.0), (9.1, 9.0)]
_NAMES = ["a", "b", "c", "d", "e", "f", "g", "h"]
_ISLANDS = [[0, 1, 2, 3, 4, 5], [6, 7]]


def test_a_number_of_zones_is_formed_in_every_system_without_lists():
    systems = [("S", 0, 8, None)]
    weights = [1.0] * 8
    # 3 zones: the island takes one, the large area's two clumps the others
    assert master_investment_zones(_ISLANDS, systems, _NAMES, _COORDS, weights, 3) == \
        [[0, 1, 2], [3, 4, 5], [6, 7]]
    # 1 = one zone per synchronous area, and that needs no coordinates
    assert master_investment_zones(_ISLANDS, systems, _NAMES, None, weights, 1) == _ISLANDS
    # 0 = every node alone
    assert master_investment_zones(_ISLANDS, systems, _NAMES, _COORDS, weights, 0) == []
    # Splitting an area needs its nodes' coordinates
    with pytest.raises(ValueError, match="needs the coordinates of its nodes"):
        master_investment_zones(_ISLANDS, systems, _NAMES, None, weights, 3)


def test_a_systems_own_lists_take_the_place_of_the_automatic_zones():
    # Two systems of four nodes: A (0-3, one area) lists its zones by index
    # and by name; B (4-7, areas 4-5 and 6-7) gets the automatic ones
    islands = [[0, 1, 2, 3], [4, 5], [6, 7]]
    systems = [("A", 0, 4, [[0, "c"]]), ("B", 4, 4, None)]
    zones = master_investment_zones(islands, systems, _NAMES, _COORDS, [1.0] * 8, 2)
    assert zones == [[0, 2], [4, 5], [6, 7]]
    # Without the number only the lists form zones; an empty list forms none
    assert master_investment_zones(islands, systems, _NAMES, _COORDS, [1.0] * 8, 0) == [[0, 2]]
    assert master_investment_zones(islands, [("A", 0, 4, []), ("B", 4, 4, None)],
                                   _NAMES, _COORDS, [1.0] * 8, 0) == []
    # A list of system B counts its nodes from the system's first one
    assert master_investment_zones(islands, [("A", 0, 4, None), ("B", 4, 4, [[0, 1]])],
                                   _NAMES, _COORDS, [1.0] * 8, 0) == [[4, 5]]
    # A zone written across two areas names the system and the nodes
    with pytest.raises(ValueError, match=r"systems\.B\.investment_zones: investment zone 1: "
                                         r"nodes e \(4\) and g \(6\) are not in one"):
        master_investment_zones(islands, [("A", 0, 4, None), ("B", 4, 4, [[0, 2]])],
                                _NAMES, _COORDS, [1.0] * 8, 0)


def test_a_systems_lists_name_its_nodes_once():
    names = ["a", "b", "c", "a"]
    assert system_zone_nodes([[0, "b"], ["c", 3]], 4, names) == [[0, 1], [2, 3]]
    with pytest.raises(ValueError, match="zone 1: node 4 is not one of the system's 4 nodes"):
        system_zone_nodes([[0, 4]], 4, names)
    with pytest.raises(ValueError, match="zone 1: 'x' is not a node name"):
        system_zone_nodes([["x", 0]], 4, names)
    with pytest.raises(ValueError, match="zone 1: 2 nodes of the system are named 'a'"):
        system_zone_nodes([["a", 1]], 4, names)
    with pytest.raises(ValueError, match="zone 2: node 'b' is already in zone 1"):
        system_zone_nodes([[0, 1], ["b", 2]], 4, names)


def test_the_configuration_takes_both_forms():
    assert MasterProblemConfig().investment_zones == 0
    assert MasterProblemConfig(investment_zones=12).investment_zones == 12
    with pytest.raises(ValidationError):
        MasterProblemConfig(investment_zones=-1)
    system = _make_system_config(num_nodes=2)
    assert system.investment_zones is None
    data = system.model_dump(by_alias=True)
    assert system.model_validate({**data, "investment_zones": [[0, 1]]}
                                 ).investment_zones == [[0, 1]]
    with pytest.raises(ValidationError, match="investment_zones: investment zone 1: node 2 "
                                              "is not one of the system's 2 nodes"):
        system.model_validate({**data, "investment_zones": [[0, 2]]})


def _orchestrator(n_zones, lists=None, coordinates=_COORDS):
    from esfex.runner import Orchestrator

    orch = object.__new__(Orchestrator)
    orch.config = SimpleNamespace(
        master_problem=SimpleNamespace(investment_zones=n_zones),
        systems={"S": SimpleNamespace(investment_zones=lists)})
    orch.master_system = _system(8, lines=[(i, i + 1, 100.0, "AC") for i in range(5)]
                                 + [(6, 7, 100.0, "AC")])
    orch.master_system.nodes.node_names = list(_NAMES)
    orch.master_system.nodes.node_coordinates = (
        [SimpleNamespace(longitude=x, latitude=y) for x, y in coordinates]
        if coordinates else None)
    orch._system_names = ["S"]
    orch._system_node_offsets = {"S": 0}
    return orch


def test_the_run_forms_the_zones_on_the_masters_network():
    demand = np.ones((24, 8))
    assert _orchestrator(0)._investment_zones(demand) == []
    assert _orchestrator(3)._investment_zones(demand) == [[0, 1, 2], [3, 4, 5], [6, 7]]
    assert _orchestrator(1, coordinates=None)._investment_zones(demand) == _ISLANDS
    assert _orchestrator(3, lists=[["a", "b"]])._investment_zones(demand) == [[0, 1]]
    # Formed once: the later years of a run plan with the same zones
    orch = _orchestrator(3)
    first = orch._investment_zones(demand)
    assert orch._investment_zones(np.zeros((24, 8))) is first
    with pytest.raises(ValueError, match=r"systems\.S\.investment_zones: .* not in one"):
        _orchestrator(0, lists=[[0, 6]])._investment_zones(demand)
    # The virtual node of a development zone (the last node here) joins no
    # zone: the island's other node is then alone
    orch = _orchestrator(1, coordinates=None)
    orch._zone_mappings = [object()]
    assert orch._investment_zones(demand) == [[0, 1, 2, 3, 4, 5]]


@pytest.mark.julia
def test_every_master_gets_the_zones(tmp_path):
    """The perfect-foresight master and each myopic master receive the zones
    the configuration asks for: here the two joined nodes of the test system
    as one zone."""
    from test_master_critical_days import _orch, _year
    from test_master_rep_days_once import _run_foresight, _run_myopic

    demand, _, _ = _year()
    two_years = np.vstack([demand, demand])
    assert _run_foresight(_orch(tmp_path, investment_zones=1), two_years,
                          [2025, 2026])["investment_zones"] == [[0, 1]]
    assert _run_foresight(_orch(tmp_path), two_years, [2025, 2026])["investment_zones"] == []
    captured = _run_myopic(_orch(tmp_path, investment_zones=1, planning_mode="myopic"),
                           two_years, [2025, 2026])
    assert [kw["investment_zones"] for kw in captured] == [[[0, 1]]] * 2


def test_the_studio_keeps_both_forms():
    from test_runner import _make_esfex_config
    from test_runner import _make_system_config as runner_system

    from esfex.visualization.data.gui_model import GuiSystemState
    from esfex.visualization.data.serializer import (
        _apply_gui_state_to_dict,
        config_to_global_settings,
        config_to_gui_states,
        global_settings_to_config_dict,
    )

    system = runner_system().model_copy(update={"investment_zones": [[0, 1]]})
    cfg = _make_esfex_config(system, master_problem=MasterProblemConfig(investment_zones=7))
    g = config_to_global_settings(cfg)
    assert g.mp_investment_zones == 7
    out: dict = {}
    global_settings_to_config_dict(g, out)
    assert out["master_problem"]["investment_zones"] == 7
    # The lists become a zone per node and are written back by node name
    state = next(iter(config_to_gui_states(cfg).values()))
    assert state.investment_zones_mode == "manual"
    assert [n.investment_zone for n in state.nodes] == [1, 1]
    sys_dict: dict = {}
    _apply_gui_state_to_dict(state, sys_dict)
    assert sys_dict["investment_zones"] == [[n.name for n in state.nodes]]
    # A system without lists of its own writes none
    sys_dict = {}
    _apply_gui_state_to_dict(GuiSystemState(name="S"), sys_dict)
    assert "investment_zones" not in sys_dict
