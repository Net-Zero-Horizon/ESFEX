"""The Studio reads and writes each node's transmission investment.

``nodes.transference_invest_cost`` and ``transference_invest_max`` hold one
value per node. The Studio read them as the diagonal of a node matrix
(``[i * n + i]``), so every node but the first showed 0, and it never wrote
them: a project kept the values of its file whatever the node form or the
portfolio's Transmission entry said. The node form is now their only
editor, and saving writes them from the nodes.
"""

import sys

import pytest

sys.path.insert(0, "tests")
from test_runner import _make_esfex_config  # noqa: E402
from test_zones import _make_system_config  # noqa: E402

from esfex.config.loader import load_config  # noqa: E402
from esfex.visualization.data.gui_model import GuiNode  # noqa: E402
from esfex.visualization.data.serializer import (  # noqa: E402
    config_to_gui_states,
    gui_state_to_yaml,
)

COST = [700.0, 800.0, 1400.0]
ROOM = [1500.0, 1200.0, 1080.0]


def _config():
    system = _make_system_config(num_nodes=3, coords=[(23.0, -82.0), (22.0, -79.0),
                                                      (21.0, -77.0)])
    nodes = system.nodes.model_copy(update={
        "nodes_connections": [0.0, 100.0, 0.0, 100.0, 0.0, 50.0, 0.0, 50.0, 0.0],
        "transference_invest_cost": list(COST), "transference_invest_max": list(ROOM)})
    return _make_esfex_config(system.model_copy(update={"nodes": nodes}))


def _saved(states, cfg, tmp_path):
    out = tmp_path / "saved" / "config.yaml"
    out.parent.mkdir()
    gui_state_to_yaml(states, cfg, out)
    return next(iter(load_config(out).systems.values())).nodes


def test_each_node_shows_its_own_values():
    states = config_to_gui_states(_config())
    (state,) = states.values()
    assert [(nd.transference_invest_cost, nd.transference_invest_max)
            for nd in state.nodes] == list(zip(COST, ROOM))
    # The portfolio holds no Transmission entry: the node form edits it
    assert not [e for e in state.investment_portfolio.values()
                if e.technology_type == "transmission"]


def test_saving_writes_the_nodes_values(tmp_path):
    cfg = _config()
    states = config_to_gui_states(cfg)
    (state,) = states.values()
    state.nodes[1].transference_invest_cost = 999.0
    state.nodes[2].transference_invest_max = 7.0
    nodes = _saved(states, cfg, tmp_path)
    assert nodes.transference_invest_cost == pytest.approx([700.0, 999.0, 1400.0])
    assert nodes.transference_invest_max == pytest.approx([1500.0, 1200.0, 7.0])


def test_a_new_node_gets_its_own_values(tmp_path):
    cfg = _config()
    states = config_to_gui_states(cfg)
    (state,) = states.values()
    state.nodes.append(GuiNode(index=3, name="New", centroid_lat=20.0, centroid_lng=-76.0,
                               transference_invest_cost=500.0, transference_invest_max=300.0))
    nodes = _saved(states, cfg, tmp_path)
    assert nodes.transference_invest_cost == pytest.approx(COST + [500.0])
    assert nodes.transference_invest_max == pytest.approx(ROOM + [300.0])


def test_the_portfolio_offers_no_transmission_type():
    from esfex.visualization.panels.investment_form import _TECHNOLOGY_TYPE_KEYS

    assert "transmission" not in {key for key, _ in _TECHNOLOGY_TYPE_KEYS}
