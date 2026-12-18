"""Studio's editor of a system's own investment zones: one zone per node in
the node form, one mode per system in the system form, and the lists the
configuration holds (``esfex.visualization.data.investment_zone_edit``)."""

from types import SimpleNamespace

import pytest

from esfex.visualization.data.gui_model import GuiModel
from esfex.visualization.data.investment_zone_edit import (
    NEW_ZONE,
    ZONES_AUTO,
    ZONES_MANUAL,
    ZONES_NONE,
    assign_zone,
    load_zone_lists,
    node_areas,
    renumber_zones,
    split_zones,
    zone_choices,
    zone_lists,
)


def _nodes(*names):
    return [SimpleNamespace(name=name, investment_zone=0) for name in names]


def _zones(nodes):
    return [n.investment_zone for n in nodes]


def _two_areas():
    """Nodes alfa-beta joined by a line and gama-delta by another: two
    synchronous areas."""
    model = GuiModel()
    for i, name in enumerate(("alfa", "beta", "gama", "delta")):
        model.add_node(name)
        model.add_bus(parent_node=i)
    model.add_line(0, 1, 100.0)
    model.add_line(2, 3, 100.0)
    return model


def test_zones_are_numbered_without_gaps():
    nodes = _nodes("a", "b", "c", "d")
    for node, zone in zip(nodes, (5, 0, 2, 5)):
        node.investment_zone = zone
    renumber_zones(nodes)
    assert _zones(nodes) == [2, 0, 1, 2]
    # A new zone takes the next number; emptying a zone moves the later ones up
    assign_zone(nodes, [1], NEW_ZONE)
    assert _zones(nodes) == [2, 3, 1, 2]
    assign_zone(nodes, [2], 3)
    assert _zones(nodes) == [1, 2, 2, 1]
    assign_zone(nodes, [0, 3], 0)
    assert _zones(nodes) == [0, 1, 1, 0]


def test_lists_of_the_configuration_become_a_zone_per_node():
    nodes = _nodes("a", "b", "c", "d")
    assert load_zone_lists(nodes, None) == ZONES_AUTO
    assert load_zone_lists(nodes, []) == ZONES_NONE
    assert _zones(nodes) == [0, 0, 0, 0]
    # By name or by index, in the order of the lists
    assert load_zone_lists(nodes, [["d", 1], [0, "c"]]) == ZONES_MANUAL
    assert _zones(nodes) == [2, 1, 2, 1]


def test_zones_are_written_by_node_name():
    nodes = _nodes("a", "b", "c", "d")
    load_zone_lists(nodes, [[3, 1], [0, 2]])
    assert zone_lists(nodes, ZONES_MANUAL) == [["b", "d"], ["a", "c"]]
    # The nodes keep their zones in the other modes; only "manual" writes them
    assert zone_lists(nodes, ZONES_AUTO) is None
    assert zone_lists(nodes, ZONES_NONE) == []
    # A node without a name, or with another node's, goes by its index
    twins = _nodes("a", "x", "x", "")
    for node in twins:
        node.investment_zone = 1
    assert zone_lists(twins, ZONES_MANUAL) == [["a", 1, 2, 3]]
    # What is written reads back as the same zones
    assert load_zone_lists(_nodes("a", "x", "x", ""), [["a", 1, 2, 3]]) == ZONES_MANUAL


def test_a_node_is_offered_the_zones_of_its_synchronous_area(qapp):
    model = _two_areas()
    state = model.state
    assert node_areas(state) == [0, 0, 1, 1]
    model.set_investment_zone([0, 1], NEW_ZONE)
    model.set_investment_zone([2], NEW_ZONE)
    assert _zones(state.nodes) == [1, 1, 2, 0]
    assert zone_choices(state, [3]) == [2]
    assert zone_choices(state, [0]) == [1]
    # Nodes of two areas fit in no zone
    assert zone_choices(state, [1, 2]) is None
    assert split_zones(state) == []
    # A zone left across two areas is found, with the nodes outside its first
    state.nodes[3].investment_zone = 1
    assert split_zones(state) == [(1, [3])]
    assert zone_choices(state, [2]) == [2]


def test_a_dc_line_joins_no_areas(qapp):
    """The Studio saves the DC line's MW in the node adjacency matrix; the
    line itself says it joins no synchronous areas."""
    model = _two_areas()
    model.add_line(1, 2, 300.0)
    assert node_areas(model.state) == [0, 0, 0, 0]
    model.state.transmission_lines[-1].current_type = "DC"
    assert node_areas(model.state) == [0, 0, 1, 1]


def test_assigning_a_zone_is_one_undo_step_and_removing_a_node_renumbers(qapp):
    model = _two_areas()
    model.set_investment_zone([0, 1], NEW_ZONE)
    model.set_investment_zone([2, 3], NEW_ZONE)
    assert _zones(model.state.nodes) == [1, 1, 2, 2]
    model._last_checkpoint = 0.0            # past the 300 ms that group edits
    model.set_investment_zone([0, 1], 0)
    assert _zones(model.state.nodes) == [0, 0, 1, 1]
    assert model.undo()
    assert _zones(model.state.nodes) == [1, 1, 2, 2]
    # Zone 1 loses its nodes with them: zone 2 becomes zone 1
    model.remove_node(1)
    model.remove_node(0)
    assert _zones(model.state.nodes) == [1, 1]


def test_the_system_form_sets_where_the_zones_come_from(qapp):
    from esfex.visualization.data.serializer import _apply_gui_state_to_dict
    from esfex.visualization.panels.system_form import SystemForm

    model = _two_areas()
    model.set_investment_zone([0, 1], NEW_ZONE)
    form = SystemForm(model)
    form.load_element()
    assert form._investment_zones.currentData() == ZONES_AUTO

    def saved():
        out: dict = {}
        _apply_gui_state_to_dict(model.state, out)
        return out.get("investment_zones")

    assert saved() is None
    form._investment_zones.setCurrentIndex(form._investment_zones.findData(ZONES_MANUAL))
    assert model.state.investment_zones_mode == ZONES_MANUAL
    assert saved() == [["alfa", "beta"]]
    form._investment_zones.setCurrentIndex(form._investment_zones.findData(ZONES_NONE))
    assert saved() == []
    # Back to "by hand": the nodes kept their zones
    form._investment_zones.setCurrentIndex(form._investment_zones.findData(ZONES_MANUAL))
    assert saved() == [["alfa", "beta"]]


def test_the_node_form_edits_the_zone_only_by_hand(qapp):
    from esfex.visualization.panels.node_form import NodeForm

    model = _two_areas()
    form = NodeForm(model)
    combo = form._investment_zone

    def items():
        return [combo.itemData(i) for i in range(combo.count())]

    def choose(zone):
        combo.setCurrentIndex(combo.findData(zone))
        combo.activated.emit(combo.currentIndex())

    form.load_element("0")
    assert not combo.isEnabled()
    assert form._investment_zone_hint.text()
    model.state.investment_zones_mode = ZONES_NONE
    form.load_element("0")
    assert not combo.isEnabled()

    model.state.investment_zones_mode = ZONES_MANUAL
    form.load_element("0")
    assert combo.isEnabled() and items() == [0, NEW_ZONE]
    assert combo.currentData() == 0
    choose(NEW_ZONE)
    assert _zones(model.state.nodes) == [1, 0, 0, 0]
    assert items() == [0, 1, NEW_ZONE] and combo.currentData() == 1

    # Several nodes at once: the mixed value changes nothing until a zone is chosen
    form.load_elements(["0", "1"])
    assert items() == [None, 0, 1, NEW_ZONE] and combo.currentData() is None
    choose(None)
    assert _zones(model.state.nodes) == [1, 0, 0, 0]
    choose(1)
    assert _zones(model.state.nodes) == [1, 1, 0, 0]
    assert items() == [0, 1, NEW_ZONE]

    # A node of the other area is not offered zone 1
    form.load_element("2")
    assert items() == [0, NEW_ZONE]
    # Nodes of two areas can only be left alone
    form.load_elements(["1", "2"])
    assert items() == [None, 0, 1]
    assert form._investment_zone_hint.text()
    choose(0)
    assert _zones(model.state.nodes) == [1, 0, 0, 0]


def test_validation_names_a_zone_across_two_areas(qapp):
    from esfex.visualization.data.validation import validate_state

    model = _two_areas()
    state = model.state
    for node, zone in zip(state.nodes, (1, 1, 1, 0)):
        node.investment_zone = zone

    def found():
        return [i for i in validate_state(state, categories={"configuration"})
                if i.element_type == "node"]

    assert found() == []                    # not written, so not checked
    state.investment_zones_mode = ZONES_MANUAL
    issue, = found()
    assert issue.severity == "error" and issue.element_id == "2"
    assert "gama" in issue.message and "alfa" in issue.message
    assert "beta" not in issue.message
    model.add_line(1, 2, 50.0)              # the two areas become one
    assert found() == []


def test_the_run_and_studio_find_the_same_areas(qapp):
    """Studio's areas are those of the configuration it saves."""
    from esfex.investment_zones import network_islands
    from esfex.visualization.data.investment_zone_edit import node_adjacency

    model = _two_areas()
    saved = SimpleNamespace(
        num_nodes=4, nodes=SimpleNamespace(nodes_connections=node_adjacency(model.state)),
        transmission_lines_geo=[], transformers=[])
    assert network_islands(saved) == [[0, 1], [2, 3]]
    assert pytest.approx(node_adjacency(model.state)[1]) == 100.0
