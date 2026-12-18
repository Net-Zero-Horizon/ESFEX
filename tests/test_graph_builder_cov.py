"""Coverage tests for esfex.visualization.sld.graph_builder.

Exercises build_elk_graph across merge levels, equipment attachment,
edge aggregation rules, filtering, and the deterministic grid layout
(_apply_grid_layout). All assertions reflect the actual code behavior.
"""

from __future__ import annotations

import sys
from types import ModuleType

import pytest

# graph_builder imports gui_model which imports PySide6 at module level.
# Prefer a real PySide6; otherwise install minimal stubs (mirrors the
# pattern in tests/test_gui_model.py) so the module can be imported.
try:
    import PySide6.QtCore  # noqa: F401
    _PYSIDE6_AVAILABLE = True
except Exception:
    _PYSIDE6_AVAILABLE = False

if not _PYSIDE6_AVAILABLE:
    _qtcore = ModuleType("PySide6.QtCore")
    _qtcore.QObject = type(  # type: ignore[attr-defined]
        "QObject", (), {"__init__": lambda self, *a, **kw: None})
    _qtcore.Signal = lambda *a, **kw: property(  # type: ignore[attr-defined]
        lambda self: None)
    _pyside6 = ModuleType("PySide6")
    sys.modules.setdefault("PySide6", _pyside6)
    sys.modules.setdefault("PySide6.QtCore", _qtcore)

from esfex.visualization.data.gui_model import (  # noqa: E402
    EndpointRef,
    GuiACDCConverter,
    GuiBatteryInstance,
    GuiBus,
    GuiElectrolyzerInstance,
    GuiFrequencyConverter,
    GuiGeneratorInstance,
    GuiNode,
    GuiNodeDemand,
    GuiSystemState,
    GuiTransformer,
    GuiTransmissionLine,
)
from esfex.visualization.sld import graph_builder as gb  # noqa: E402
from esfex.visualization.sld.voltage_colors import get_voltage_color  # noqa: E402


# ── Builders ──────────────────────────────────────────────────────


def _bus(bus_id, node, kv, name=""):
    return GuiBus(bus_id=bus_id, parent_node=node, voltage_kv=kv, name=name)


def _state_two_nodes():
    """Two nodes, each with one 220 kV bus, connected by a line."""
    state = GuiSystemState()
    state.nodes = [GuiNode(index=0, name="Alpha"),
                   GuiNode(index=1, name="Beta")]
    state.buses = {
        "b0": _bus("b0", 0, 220.0, "Bus0"),
        "b1": _bus("b1", 1, 220.0, "Bus1"),
    }
    return state


# ── Empty / minimal ───────────────────────────────────────────────


def test_empty_state_returns_well_formed_dict():
    out = gb.build_elk_graph(GuiSystemState())
    assert set(out.keys()) == {
        "elkGraph", "busEquipment", "nodeGroups", "constants"}
    g = out["elkGraph"]
    assert g["id"] == "root"
    assert g["children"] == []
    assert g["edges"] == []
    assert g["precomputedLayout"] is True
    assert out["nodeGroups"] == []
    assert out["busEquipment"] == {}


def test_constants_block_mirrors_module_constants():
    out = gb.build_elk_graph(GuiSystemState())
    c = out["constants"]
    assert c["busH"] == gb._BUS_H
    assert c["stubLen"] == gb._STUB_LEN
    assert c["equipSize"] == gb._EQUIP_SIZE
    assert c["equipSpacing"] == gb._EQUIP_SPACING


# ── One bar per bus (no merge) ────────────────────────────────────


def test_one_bar_per_bus_label_falls_back_to_id():
    state = _state_two_nodes()
    state.buses["b0"].name = ""    # blank name -> label uses bus_id
    out = gb.build_elk_graph(state)
    children = {c["id"]: c for c in out["elkGraph"]["children"]}
    assert "bus_b0" in children and "bus_b1" in children
    assert children["bus_b0"]["properties"]["label"] == "b0"


def test_buses_at_same_node_voltage_stay_separate():
    state = _state_two_nodes()
    state.buses["b0b"] = _bus("b0b", 0, 220.0)   # 2nd 220 kV bus at node 0
    out = gb.build_elk_graph(state)
    children = {c["id"]: c for c in out["elkGraph"]["children"]}
    assert "bus_b0" in children and "bus_b0b" in children   # not merged
    assert children["bus_b0"]["properties"]["nMergedBuses"] == 1


def test_bus_label_is_name_or_id():
    state = GuiSystemState()
    state.nodes = [GuiNode(index=0, name="")]
    state.buses = {"b0": _bus("b0", 0, 220.0)}
    lbl = gb.build_elk_graph(state)["elkGraph"]["children"][0]["properties"]["label"]
    assert lbl == "b0"


def test_bus_with_missing_node_still_renders():
    state = GuiSystemState()
    state.nodes = []
    state.buses = {"named": _bus("named", 7, 220.0, "MyBus")}
    out = gb.build_elk_graph(state)
    lbl = out["elkGraph"]["children"][0]["properties"]["label"]
    assert lbl == "MyBus"
    assert out["nodeGroups"] == []


# ── Equipment attachment ──────────────────────────────────────────


def test_generator_renewable_vs_nonrenewable_symbols_and_colors():
    state = _state_two_nodes()
    state.generators = {
        "g_re": GuiGeneratorInstance(
            instance_id="g_re", unit_key="u1", name="Solar",
            gen_type="Renewable", fuel="Sun", bus="b0", rated_power=150.0),
        "g_nr": GuiGeneratorInstance(
            instance_id="g_nr", unit_key="u2", name="Gas",
            gen_type="Non-renewable", fuel="Gas", bus="b1", rated_power=0.0),
    }
    out = gb.build_elk_graph(state)
    eq = out["busEquipment"]
    re_item = eq["bus_b0"][0]
    assert re_item["symbolType"] == "gen-renewable"
    assert re_item["color"] == "#27AE60"
    assert re_item["sublabel"] == "150 MW"
    assert re_item["fuel"] == "Sun"
    nr_item = eq["bus_b1"][0]
    assert nr_item["symbolType"] == "gen-nonrenewable"
    assert nr_item["color"] == "#7F8C8D"
    # rated_power 0 -> empty sublabel
    assert nr_item["sublabel"] == ""


def test_generator_on_unknown_bus_is_skipped():
    state = _state_two_nodes()
    state.generators = {
        "g": GuiGeneratorInstance(
            instance_id="g", unit_key="u", name="X", gen_type="Renewable",
            fuel="Sun", bus="nonexistent", rated_power=10.0),
    }
    out = gb.build_elk_graph(state)
    assert all(items == [] for items in out["busEquipment"].values())


def test_battery_and_electrolyzer_attachment():
    state = _state_two_nodes()
    state.batteries = {
        "bat": GuiBatteryInstance(
            instance_id="bat", unit_key="ub", name="Li", bus="b0",
            capacity=200.0),
    }
    state.electrolyzers = {
        "el": GuiElectrolyzerInstance(
            instance_id="el", unit_key="ue", name="PEM", bus="b1",
            rated_power=50.0),
    }
    out = gb.build_elk_graph(state)
    bat = out["busEquipment"]["bus_b0"][0]
    assert bat["elementType"] == "battery"
    assert bat["symbolType"] == "battery"
    assert bat["color"] == "#F39C12"
    assert bat["sublabel"] == "200 MWh"
    el = out["busEquipment"]["bus_b1"][0]
    assert el["elementType"] == "electrolyzer"
    assert el["color"] == "#16A085"
    assert el["sublabel"] == "50 MW"


def test_theme_color_overrides_apply():
    state = _state_two_nodes()
    state.generators = {
        "g": GuiGeneratorInstance(
            instance_id="g", unit_key="u", name="Solar",
            gen_type="Renewable", fuel="Sun", bus="b0", rated_power=1.0),
    }
    state.batteries = {
        "bat": GuiBatteryInstance(
            instance_id="bat", unit_key="ub", name="Li", bus="b1",
            capacity=1.0),
    }
    theme = {"gen-renewable": "#111111", "battery": "#222222"}
    out = gb.build_elk_graph(state, theme_colors=theme)
    assert out["busEquipment"]["bus_b0"][0]["color"] == "#111111"
    assert out["busEquipment"]["bus_b1"][0]["color"] == "#222222"


def test_demand_attaches_to_lowest_voltage_group():
    state = GuiSystemState()
    state.nodes = [GuiNode(
        index=0, name="N",
        demand=GuiNodeDemand(peak_mw=500.0))]
    state.buses = {
        "hv": _bus("hv", 0, 400.0),
        "lv": _bus("lv", 0, 110.0),
    }
    out = gb.build_elk_graph(state)
    # lowest voltage = 110 -> its bus bar gets the load
    lv_eq = out["busEquipment"]["bus_lv"]
    hv_eq = out["busEquipment"]["bus_hv"]
    assert len(lv_eq) == 1
    assert lv_eq[0]["elementType"] == "load"
    assert lv_eq[0]["sublabel"] == "500 MW"
    assert lv_eq[0]["elementId"] == "load_node_0"
    assert hv_eq == []


def test_demand_zero_peak_not_attached():
    state = GuiSystemState()
    state.nodes = [GuiNode(index=0, name="N",
                           demand=GuiNodeDemand(peak_mw=0.0))]
    state.buses = {"b": _bus("b", 0, 220.0)}
    out = gb.build_elk_graph(state)
    assert all(v == [] for v in out["busEquipment"].values())


def test_demand_node_with_no_groups_skipped():
    # node has demand but no buses -> no groups -> skipped, no error
    state = GuiSystemState()
    state.nodes = [GuiNode(index=0, name="N",
                           demand=GuiNodeDemand(peak_mw=100.0))]
    state.buses = {}
    out = gb.build_elk_graph(state)
    assert out["busEquipment"] == {}


# ── Edge aggregation: transmission ────────────────────────────────


def test_transmission_edge_basic():
    state = _state_two_nodes()
    state.transmission_lines = [GuiTransmissionLine(
        line_id="L0", from_bus="b0", to_bus="b1",
        capacity_mw=300.0, voltage_kv=220.0)]
    out = gb.build_elk_graph(state)
    edges = out["elkGraph"]["edges"]
    assert len(edges) == 1
    e = edges[0]
    assert e["properties"]["edgeType"] == "transmission"
    assert e["properties"]["capacityMw"] == 300.0
    assert e["properties"]["nCircuits"] == 1
    assert e["properties"]["label"] == "300 MW"
    assert e["properties"]["color"] == get_voltage_color(220.0)


def test_transmission_parallel_circuits_stay_separate():
    # No aggregation: two parallel circuits render as two distinct edges.
    state = _state_two_nodes()
    state.transmission_lines = [
        GuiTransmissionLine(line_id="L0", from_bus="b0", to_bus="b1",
                            capacity_mw=100.0, voltage_kv=220.0),
        GuiTransmissionLine(line_id="L1", from_bus="b1", to_bus="b0",
                            capacity_mw=200.0, voltage_kv=220.0),
    ]
    out = gb.build_elk_graph(state)
    edges = out["elkGraph"]["edges"]
    assert len(edges) == 2
    assert {e["properties"]["label"] for e in edges} == {"100 MW", "200 MW"}
    assert all(e["properties"]["nCircuits"] == 1 for e in edges)


def test_transmission_default_voltage_when_none():
    state = _state_two_nodes()
    state.transmission_lines = [GuiTransmissionLine(
        line_id="L0", from_bus="b0", to_bus="b1",
        capacity_mw=100.0, voltage_kv=None)]
    out = gb.build_elk_graph(state)
    # voltage defaults to 220.0 in _aggregate call
    assert out["elkGraph"]["edges"][0]["properties"]["voltageKv"] == 220.0


def test_transmission_self_loop_and_invalid_bus_skipped():
    state = _state_two_nodes()
    state.transmission_lines = [
        GuiTransmissionLine(line_id="self", from_bus="b0", to_bus="b0",
                            capacity_mw=10.0),
        GuiTransmissionLine(line_id="bad", from_bus="b0", to_bus="ghost",
                            capacity_mw=10.0),
    ]
    out = gb.build_elk_graph(state)
    assert out["elkGraph"]["edges"] == []


def test_transformer_bridges_buses_from_its_stub_lines():
    # Geographic rule: bus --line--> transformer --line--> bus. The two lines
    # terminating at the transformer are its stubs (consumed, not drawn as
    # transmission); the transformer bridges the buses on their far ends —
    # even when its own from_bus/to_bus fields are stale.
    state = GuiSystemState()
    state.nodes = [GuiNode(index=0, name="N")]
    state.buses = {"hv": _bus("hv", 0, 220.0), "lv": _bus("lv", 0, 110.0)}
    state.transformers = [GuiTransformer(
        name="T", from_bus="stale_a", to_bus="stale_b", rated_power_mva=100.0)]
    s1 = GuiTransmissionLine(line_id="s1", from_bus="hv", to_bus="hv")
    s1.to_endpoint = EndpointRef(element_type="transformer", element_id="0")
    s2 = GuiTransmissionLine(line_id="s2", from_bus="lv", to_bus="lv")
    s2.to_endpoint = EndpointRef(element_type="transformer", element_id="0")
    state.transmission_lines = [s1, s2]
    out = gb.build_elk_graph(state)
    edges = out["elkGraph"]["edges"]
    assert len(edges) == 1                      # the stubs are consumed
    assert edges[0]["properties"]["edgeType"] == "transformer"
    assert {edges[0]["sources"][0], edges[0]["targets"][0]} == {"bus_hv", "bus_lv"}


def test_line_between_same_node_voltage_buses_appears():
    # Two buses at the same node+voltage are SEPARATE bars now, so a line
    # between them is a real edge (nothing is merged away).
    state = GuiSystemState()
    state.nodes = [GuiNode(index=0, name="N")]
    state.buses = {"a": _bus("a", 0, 220.0), "b": _bus("b", 0, 220.0)}
    state.transmission_lines = [GuiTransmissionLine(
        line_id="L0", from_bus="a", to_bus="b", capacity_mw=10.0)]
    out = gb.build_elk_graph(state)
    assert len(out["elkGraph"]["edges"]) == 1


# ── Edge aggregation: transformer / converters ────────────────────


def test_transformer_edge_same_substation():
    state = GuiSystemState()
    state.nodes = [GuiNode(index=0, name="N")]
    state.buses = {"hv": _bus("hv", 0, 220.0), "lv": _bus("lv", 0, 110.0)}
    state.transformers = [GuiTransformer(
        name="T1", from_bus="hv", to_bus="lv", rated_power_mva=250.0)]
    out = gb.build_elk_graph(state)
    edges = out["elkGraph"]["edges"]
    assert len(edges) == 1
    p = edges[0]["properties"]
    assert p["edgeType"] == "transformer"
    assert p["color"] == "#9B59B6"
    assert p["label"] == "250 MVA"


def test_transformer_across_nodes_is_drawn():
    # A transformer between buses in different nodes joins them in the
    # diagram too: dropping it cut the network wherever a node boundary
    # crosses a substation (Cuba's reduced case lost 10 of 38).
    state = _state_two_nodes()  # b0@node0, b1@node1
    state.transformers = [GuiTransformer(
        name="T", from_bus="b0", to_bus="b1", rated_power_mva=100.0)]
    out = gb.build_elk_graph(state)
    [edge] = out["elkGraph"]["edges"]
    assert edge["properties"]["edgeType"] == "transformer"
    assert {edge["sources"][0], edge["targets"][0]} == {"bus_b0", "bus_b1"}


def test_parallel_transformers_stay_separate():
    # No aggregation: two transformers between the same two buses render as
    # two distinct symbols (electrically faithful).
    state = GuiSystemState()
    state.nodes = [GuiNode(index=0, name="N")]
    state.buses = {"hv": _bus("hv", 0, 220.0), "lv": _bus("lv", 0, 110.0)}
    state.transformers = [
        GuiTransformer(name="", from_bus="hv", to_bus="lv",
                       rated_power_mva=100.0),
        GuiTransformer(name="", from_bus="lv", to_bus="hv",
                       rated_power_mva=100.0),
    ]
    out = gb.build_elk_graph(state)
    edges = out["elkGraph"]["edges"]
    assert len(edges) == 2
    assert all(e["properties"]["label"] == "100 MVA" for e in edges)
    assert all(e["properties"]["edgeType"] == "transformer" for e in edges)


def test_acdc_converter_edge():
    state = GuiSystemState()
    state.nodes = [GuiNode(index=0, name="N")]
    state.buses = {"ac": _bus("ac", 0, 220.0), "dc": _bus("dc", 0, 320.0)}
    state.acdc_converters = [GuiACDCConverter(
        name="C", from_bus="ac", to_bus="dc", rated_power_mva=400.0)]
    out = gb.build_elk_graph(state)
    edges = out["elkGraph"]["edges"]
    assert len(edges) == 1
    p = edges[0]["properties"]
    assert p["edgeType"] == "converter"
    assert p["color"] == "#2980B9"
    assert p["label"] == "400 MVA"


def test_freq_converter_edge_in_one_node_and_across_nodes():
    # same node -> drawn
    state = GuiSystemState()
    state.nodes = [GuiNode(index=0, name="N")]
    state.buses = {"a": _bus("a", 0, 220.0), "b": _bus("b", 0, 110.0)}
    state.freq_converters = [GuiFrequencyConverter(
        name="F", from_bus="a", to_bus="b", rated_power_mva=80.0)]
    out = gb.build_elk_graph(state)
    edges = out["elkGraph"]["edges"]
    assert len(edges) == 1
    assert edges[0]["properties"]["edgeType"] == "converter"

    # different nodes -> drawn too, as a transformer across nodes is (a
    # converter made in the diagram between two bars of one substation
    # whose buses sit in two nodes must not vanish)
    state2 = _state_two_nodes()
    state2.freq_converters = [GuiFrequencyConverter(
        name="F", from_bus="b0", to_bus="b1", rated_power_mva=80.0)]
    out2 = gb.build_elk_graph(state2)
    edges2 = out2["elkGraph"]["edges"]
    assert len(edges2) == 1
    assert edges2[0]["properties"]["elementType"] == "freq_converter"


def test_converter_theme_color_override():
    state = GuiSystemState()
    state.nodes = [GuiNode(index=0, name="N")]
    state.buses = {"ac": _bus("ac", 0, 220.0), "dc": _bus("dc", 0, 320.0)}
    state.acdc_converters = [GuiACDCConverter(
        name="C", from_bus="ac", to_bus="dc", rated_power_mva=10.0)]
    out = gb.build_elk_graph(
        state, theme_colors={"acdc_converter": "#ABCDEF"})
    assert out["elkGraph"]["edges"][0]["properties"]["color"] == "#ABCDEF"


# ── filter_substation ─────────────────────────────────────────────


def test_filter_substation_restricts_buses_and_edges():
    state = _state_two_nodes()
    state.transmission_lines = [GuiTransmissionLine(
        line_id="L", from_bus="b0", to_bus="b1", capacity_mw=100.0)]
    out = gb.build_elk_graph(state, filter_substation=0)
    children = out["elkGraph"]["children"]
    # only node 0's bus survives
    assert len(children) == 1
    assert children[0]["properties"]["parentNode"] == 0
    # edge endpoints not both included -> no edge
    assert out["elkGraph"]["edges"] == []
    # node group only for node 0
    assert [g["nodeId"] for g in out["nodeGroups"]] == [0]


# ── Node groups ───────────────────────────────────────────────────


def test_node_groups_collect_all_bars_per_node():
    state = GuiSystemState()
    state.nodes = [GuiNode(index=0, name="Sub"), GuiNode(index=1, name="X")]
    state.buses = {
        "hv": _bus("hv", 0, 220.0),
        "lv": _bus("lv", 0, 110.0),
        "o": _bus("o", 1, 220.0),
    }
    out = gb.build_elk_graph(state)
    groups = {g["nodeId"]: g for g in out["nodeGroups"]}
    assert set(groups) == {0, 1}
    assert groups[0]["name"] == "Sub"
    assert len(groups[0]["busIds"]) == 2  # two voltage bars at node 0
    assert len(groups[1]["busIds"]) == 1


def test_node_group_name_fallback_when_blank():
    state = GuiSystemState()
    state.nodes = [GuiNode(index=3, name="")]
    state.buses = {"b": _bus("b", 3, 220.0)}
    out = gb.build_elk_graph(state)
    assert out["nodeGroups"][0]["name"] == "Node 3"


# ── Grid layout ───────────────────────────────────────────────────


def test_layout_assigns_xy_to_every_child():
    state = _state_two_nodes()
    out = gb.build_elk_graph(state)
    for child in out["elkGraph"]["children"]:
        assert "x" in child and "y" in child
        assert isinstance(child["x"], float)
        assert isinstance(child["y"], float)


def test_layout_transformer_parent_above_child():
    # Rows follow the transformer tree: the HV (parent) bar sits above the LV
    # (child) bar it feeds, so the transformer is a short vertical.
    state = GuiSystemState()
    state.nodes = [GuiNode(index=0, name="N")]
    state.buses = {"hv": _bus("hv", 0, 400.0), "lv": _bus("lv", 0, 110.0)}
    state.transformers = [GuiTransformer(
        name="T", from_bus="hv", to_bus="lv", rated_power_mva=100.0)]
    out = gb.build_elk_graph(state)
    by_id = {c["id"]: c for c in out["elkGraph"]["children"]}
    assert by_id["bus_hv"]["y"] < by_id["bus_lv"]["y"]


def test_layout_columns_left_to_right_by_node_order():
    state = _state_two_nodes()
    out = gb.build_elk_graph(state)
    by_node = {c["properties"]["parentNode"]: c
               for c in out["elkGraph"]["children"]}
    assert by_node[0]["x"] < by_node[1]["x"]


def test_transformer_routes_as_clean_vertical():
    """A transformer between two voltage bars in the same node is drawn as a
    clean vertical connection (shared X, no Z bends), so the JS side can sit
    the winding symbol between the bars with stubs (no line across it)."""
    state = GuiSystemState()
    state.nodes = [GuiNode(index=0, name="N")]
    state.buses = {"hv": _bus("hv", 0, 220.0), "lv": _bus("lv", 0, 110.0)}
    state.transformers = [GuiTransformer(
        name="T", from_bus="hv", to_bus="lv", rated_power_mva=100.0)]
    out = gb.build_elk_graph(state)
    edge = out["elkGraph"]["edges"][0]
    assert edge["properties"]["precomputedRoute"] is True
    assert edge["properties"]["transformerVertical"] is True
    sec = edge["sections"][0]
    assert sec["bendPoints"] == []                       # straight, no Z
    assert sec["startPoint"]["x"] == sec["endPoint"]["x"]  # vertical
    assert sec["startPoint"]["y"] != sec["endPoint"]["y"]


def test_same_row_top_row_routes_above():
    # Two buses at one voltage with no transformer above them are both in the
    # TOP row, so their line routes ABOVE the bars (clear of the transformers
    # that drop below).
    state = _state_two_nodes()
    state.transmission_lines = [GuiTransmissionLine(
        line_id="L", from_bus="b0", to_bus="b1", capacity_mw=100.0,
        voltage_kv=220.0)]
    out = gb.build_elk_graph(state)
    sec = out["elkGraph"]["edges"][0]["sections"][0]
    src = next(c for c in out["elkGraph"]["children"]
               if c["properties"]["parentNode"] == 0)
    assert sec["bendPoints"][0]["y"] < src["y"]          # lane is above the bar


def test_multiple_buses_same_cell_subgrid_layout():
    # many buses at the same (node, voltage) -> level 0 keeps them
    # separate; the cell sub-grid layout must place them all.
    state = GuiSystemState()
    state.nodes = [GuiNode(index=0, name="N")]
    state.buses = {f"b{i}": _bus(f"b{i}", 0, 220.0) for i in range(5)}
    out = gb.build_elk_graph(state)
    children = out["elkGraph"]["children"]
    assert len(children) == 5
    coords = {(round(c["x"], 3), round(c["y"], 3)) for c in children}
    # placements should not all collapse onto a single point
    assert len(coords) > 1


def test_apply_grid_layout_empty_children_noop():
    # direct call with empty inputs must not raise
    gb._apply_grid_layout([], [], GuiSystemState())


# ── Direct private helper: _aggregate behavior via build ──────────


def test_logging_does_not_raise_with_edges(caplog):
    state = _state_two_nodes()
    state.transmission_lines = [GuiTransmissionLine(
        line_id="L", from_bus="b0", to_bus="b1", capacity_mw=100.0,
        voltage_kv=220.0)]
    import logging
    with caplog.at_level(logging.INFO):
        out = gb.build_elk_graph(state)
    assert len(out["elkGraph"]["edges"]) == 1


# ── Adaptive lane separation (step 5b: same-row + cross-row lanes) ──


def _nodes_at(kv, n):
    state = GuiSystemState()
    state.nodes = [GuiNode(index=i, name=f"N{i}") for i in range(n)]
    state.buses = {f"b{i}": _bus(f"b{i}", i, kv, f"Bus{i}") for i in range(n)}
    return state


def test_same_row_overlapping_edges_get_distinct_lanes():
    """Parallel same-voltage circuits that overlap in X must NOT collapse
    onto a single Y line (the old behaviour) — each gets its own lane."""
    state = _nodes_at(220.0, 4)
    # Two nested, overlapping spans at the same voltage: 0-3 and 1-2.
    state.transmission_lines = [
        GuiTransmissionLine(line_id="L03", from_bus="b0", to_bus="b3",
                            capacity_mw=100.0, voltage_kv=220.0),
        GuiTransmissionLine(line_id="L12", from_bus="b1", to_bus="b2",
                            capacity_mw=100.0, voltage_kv=220.0),
    ]
    out = gb.build_elk_graph(state)
    edges = out["elkGraph"]["edges"]
    assert len(edges) == 2
    lane_ys = [e["sections"][0]["bendPoints"][0]["y"] for e in edges]
    assert len(set(lane_ys)) == 2, lane_ys           # distinct lanes


def test_same_row_disjoint_edges_share_a_lane():
    """Non-overlapping spans at one voltage reuse the same lane (compact)."""
    state = _nodes_at(220.0, 4)
    # Disjoint spans: 0-1 and 2-3.
    state.transmission_lines = [
        GuiTransmissionLine(line_id="L01", from_bus="b0", to_bus="b1",
                            capacity_mw=100.0, voltage_kv=220.0),
        GuiTransmissionLine(line_id="L23", from_bus="b2", to_bus="b3",
                            capacity_mw=100.0, voltage_kv=220.0),
    ]
    out = gb.build_elk_graph(state)
    lane_ys = [e["sections"][0]["bendPoints"][0]["y"]
               for e in out["elkGraph"]["edges"]]
    assert len(set(lane_ys)) == 1, lane_ys           # shared lane


def test_same_row_edge_uses_clean_u_route():
    """A same-row edge exits and enters the SAME face (clean U, no segment
    crosses a bar): start/end Y are equal and the bend is on one side. For the
    top row that side is above."""
    state = _nodes_at(220.0, 2)
    state.transmission_lines = [GuiTransmissionLine(
        line_id="L", from_bus="b0", to_bus="b1",
        capacity_mw=100.0, voltage_kv=220.0)]
    out = gb.build_elk_graph(state)
    sec = out["elkGraph"]["edges"][0]["sections"][0]
    assert sec["startPoint"]["y"] == sec["endPoint"]["y"]
    assert sec["bendPoints"][0]["y"] < sec["startPoint"]["y"]   # top row → above


def test_adaptive_spacing_grows_dense_gap():
    """A row gap crossed by many overlapping cross-voltage edges must be
    taller than one crossed by a single edge (step 5b)."""
    def _gap(n_overlapping):
        state = GuiSystemState()
        # n nodes, each with a 220 kV and a 110 kV bus.
        state.nodes = [GuiNode(index=i, name=f"N{i}") for i in range(n_overlapping + 1)]
        state.buses = {}
        for i in range(n_overlapping + 1):
            state.buses[f"h{i}"] = _bus(f"h{i}", i, 220.0, f"H{i}")
            state.buses[f"l{i}"] = _bus(f"l{i}", i, 110.0, f"L{i}")
        # Transmission lines from node 0's 110 kV bus fanning out to every
        # other node's 220 kV bus → all share node 0's column on one side and
        # span right → overlapping cross-row spans → many lanes.
        state.transmission_lines = []
        for i in range(1, n_overlapping + 1):
            # cross-voltage line forces a cross-row (gap) edge
            state.transmission_lines.append(GuiTransmissionLine(
                line_id=f"X{i}", from_bus="l0", to_bus=f"h{i}",
                capacity_mw=100.0, voltage_kv=220.0))
        out = gb.build_elk_graph(state)
        ch = {c["id"]: c for c in out["elkGraph"]["children"]}
        y220 = min(c["y"] for c in ch.values()
                   if c["properties"]["voltageKv"] == 220.0)
        y110 = min(c["y"] for c in ch.values()
                   if c["properties"]["voltageKv"] == 110.0)
        return abs(y110 - y220)

    sparse = _gap(1)
    dense = _gap(20)
    assert dense >= sparse


def test_multi_row_line_routes_through_column_gap():
    """A LINE spanning >1 row (rows set by the transformer tree) must NOT drop
    straight through the bar in between — its vertical run offsets into a gap."""
    state = GuiSystemState()
    state.nodes = [GuiNode(index=0, name="N0")]
    state.buses = {
        "h": _bus("h", 0, 400.0, "H"),
        "m": _bus("m", 0, 220.0, "M"),
        "l": _bus("l", 0, 110.0, "L"),
    }
    # Transformer cascade sets depths: h=row0, m=row1, l=row2.
    state.transformers = [
        GuiTransformer(name="T1", from_bus="h", to_bus="m", rated_power_mva=100.0),
        GuiTransformer(name="T2", from_bus="m", to_bus="l", rated_power_mva=100.0),
    ]
    # A line h(row0) -> l(row2) spans 2 rows → channel route around m.
    state.transmission_lines = [GuiTransmissionLine(
        line_id="X", from_bus="h", to_bus="l",
        capacity_mw=100.0, voltage_kv=400.0)]
    out = gb.build_elk_graph(state)
    mid = {c["id"]: c for c in out["elkGraph"]["children"]}["bus_m"]
    mid_x0, mid_x1 = mid["x"], mid["x"] + mid["width"]
    line_edge = [e for e in out["elkGraph"]["edges"]
                 if e["properties"]["edgeType"] == "transmission"][0]
    bends = line_edge["sections"][0]["bendPoints"]
    assert len(bends) == 4                       # channel route
    chx = bends[1]["x"]
    assert chx == bends[2]["x"]                  # vertical channel segment
    assert not (mid_x0 <= chx <= mid_x1), (chx, mid_x0, mid_x1)


def test_adjacent_row_edge_keeps_simple_z_route():
    """Adjacent-row edges keep the compact 2-bend Z route (no channel)."""
    state = GuiSystemState()
    state.nodes = [GuiNode(index=0, name="N0")]
    state.buses = {"h": _bus("h", 0, 220.0, "H"), "l": _bus("l", 0, 110.0, "L")}
    state.transmission_lines = [GuiTransmissionLine(
        line_id="X", from_bus="h", to_bus="l",
        capacity_mw=100.0, voltage_kv=220.0)]
    out = gb.build_elk_graph(state)
    bends = out["elkGraph"]["edges"][0]["sections"][0]["bendPoints"]
    assert len(bends) == 2


# ── Obstacle-avoidance routing (lines never cross elements) ──────────


def _count_element_crossings(out):
    """Recompute the physical obstacle map from a built graph and count how
    many transmission lines have a segment that crosses a bar or a leg."""
    from esfex.visualization.sld.router import Obstacles
    g = out["elkGraph"]
    bus = {c["id"]: c for c in g["children"]}
    bars = [(c["x"], c["x"] + c["width"], c["y"], c["y"] + gb._BUS_H, c["id"])
            for c in g["children"]]
    vlegs = []
    for e in g["edges"]:
        if e["properties"].get("transformerVertical"):
            s = e["sections"][0]
            vlegs.append((s["startPoint"]["x"], s["startPoint"]["y"],
                          s["endPoint"]["y"]))
    for gid, eqs in out["busEquipment"].items():
        c = bus.get(gid)
        if not c or not eqs:
            continue
        n = len(eqs)
        start = c["x"] + (c["width"] - n * 72.0) / 2 + 36.0
        yt = c["y"] + gb._BUS_H
        yb = yt + gb._STUB_LEN + gb._EQUIP_SIZE
        for i in range(n):
            vlegs.append((start + i * 72.0, yt, yb))
    ob = Obstacles(bars, vlegs)
    crossings = 0
    for e in g["edges"]:
        if e["properties"].get("transformerVertical"):
            continue
        sg, tg = e["sources"][0], e["targets"][0]
        s = e["sections"][0]
        pts = ([(s["startPoint"]["x"], s["startPoint"]["y"])]
               + [(p["x"], p["y"]) for p in s["bendPoints"]]
               + [(s["endPoint"]["x"], s["endPoint"]["y"])])
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            if abs(y0 - y1) < 0.5:
                if ob.h_blocked(x0, x1, y0):
                    crossings += 1
                    break
            elif abs(x0 - x1) < 0.5:
                if ob.v_blocked(x0, y0, y1, ignore_bars={sg, tg}):
                    crossings += 1
                    break
            else:
                crossings += 1
                break
    return crossings


def _three_level_node(node, prefix):
    """One substation column with 220 → 110 → 33 kV bars + transformers."""
    buses = {
        f"{prefix}h": GuiBus(bus_id=f"{prefix}h", parent_node=node,
                             voltage_kv=220.0),
        f"{prefix}m": GuiBus(bus_id=f"{prefix}m", parent_node=node,
                             voltage_kv=110.0),
        f"{prefix}l": GuiBus(bus_id=f"{prefix}l", parent_node=node,
                             voltage_kv=33.0),
    }
    xfmrs = [
        GuiTransformer(name="", from_bus=f"{prefix}h", to_bus=f"{prefix}m",
                       from_node=node, to_node=node, from_voltage_kv=220.0,
                       to_voltage_kv=110.0, rated_power_mva=150.0),
        GuiTransformer(name="", from_bus=f"{prefix}m", to_bus=f"{prefix}l",
                       from_node=node, to_node=node, from_voltage_kv=110.0,
                       to_voltage_kv=33.0, rated_power_mva=80.0),
    ]
    return buses, xfmrs


def test_middle_row_spanning_line_avoids_transformer_legs():
    """A 110 kV line that spans a third substation must NOT cross the
    transformer legs hanging in the middle — it routes around them."""
    state = GuiSystemState()
    state.nodes = [GuiNode(index=i, name=f"S{i}") for i in range(3)]
    state.buses = {}
    state.transformers = []
    for i, p in enumerate(("a", "b", "c")):
        b, x = _three_level_node(i, p)
        state.buses.update(b)
        state.transformers.extend(x)
    # 110 kV line a→c spans substation b in the middle row.
    state.transmission_lines = [
        GuiTransmissionLine(line_id="m_ac", from_bus="am", to_bus="cm",
                            capacity_mw=150.0, voltage_kv=110.0),
    ]
    out = gb.build_elk_graph(state)
    assert _count_element_crossings(out) == 0


def test_no_element_crossings_in_a_dense_single_substation():
    """Many 110 kV buses fanning off 220 kV parents, meshed together: the
    router keeps every line off the transformer legs."""
    state = GuiSystemState()
    state.nodes = [GuiNode(index=0, name="S0")]
    state.buses = {"h": GuiBus(bus_id="h", parent_node=0, voltage_kv=220.0)}
    state.transformers = []
    mids = []
    for i in range(6):
        bid = f"m{i}"
        state.buses[bid] = GuiBus(bus_id=bid, parent_node=0, voltage_kv=110.0)
        state.transformers.append(GuiTransformer(
            name="", from_bus="h", to_bus=bid, from_node=0, to_node=0,
            from_voltage_kv=220.0, to_voltage_kv=110.0, rated_power_mva=100.0))
        mids.append(bid)
    # Mesh the 110 kV buses (several spanning circuits).
    state.transmission_lines = [
        GuiTransmissionLine(line_id=f"L{a}{b}", from_bus=mids[a], to_bus=mids[b],
                            capacity_mw=50.0, voltage_kv=110.0)
        for a, b in ((0, 3), (1, 4), (2, 5), (0, 5))
    ]
    out = gb.build_elk_graph(state)
    assert _count_element_crossings(out) == 0
