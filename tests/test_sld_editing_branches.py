"""Editing in the single-line diagram: bars, transformers and converters
inside a substation (GIS <-> SLD, stage 2) and lines between substations
(stage 3).

In the bar mode a click in a substation adds a bar there; in a transformer
or converter mode two bars of one substation are joined (a transformer's
HV end on the higher-voltage bar, an AC/DC converter's from end on the AC
bar); "Move end" reconnects one end of a transformer or converter, and the
transformer form's bus selector goes through the same model method, so
the line drawn from that end to its bus follows. A line joins bars of two
substations, straight on the map with the straight-line length; moving
its end keeps its length and route. These tests drive the
model and the main window's handlers on a stand-in window; the page's side
is in ``test_sld_editing_branches_page.py``.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication

from esfex.visualization.data.gui_model import (
    EndpointRef, GuiACDCConverter, GuiBus, GuiFrequencyConverter, GuiModel,
    GuiNode, GuiTransformer, GuiTransmissionLine,
)
from esfex.visualization.sld.graph_builder import build_elk_graph


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _bus(bid, kv, name, node=0, dc=False, hz=60.0, lat=22.0, lon=-80.0):
    return GuiBus(bus_id=bid, parent_node=node, voltage_kv=kv, name=name,
                  current_type="DC" if dc else "AC", frequency_hz=hz,
                  latitude=lat, longitude=lon)


def _model(qapp) -> GuiModel:
    """Substation A: 220, 110 and 66 kV AC bars and a 320 kV DC bar; a
    transformer TA (a1 -> a2) drawn to its bars by two wire lines, as a
    loaded project has it. Bar b1 far away, in node 1."""
    m = GuiModel()
    st = m.state
    st.nodes = [GuiNode(index=0, name="N0"), GuiNode(index=1, name="N1")]
    st.buses = {
        "a1": _bus("a1", 220.0, "A 220"),
        "a2": _bus("a2", 110.0, "A 110"),
        "a4": _bus("a4", 66.0, "A 66", hz=50.0),
        "a3": _bus("a3", 320.0, "A DC", dc=True),
        "b1": _bus("b1", 220.0, "B 220", node=1, lat=23.0, lon=-79.0),
    }
    st.transformers = [GuiTransformer(name="TA", from_bus="a1", to_bus="a2",
                                      from_voltage_kv=220.0, to_voltage_kv=110.0,
                                      rated_power_mva=100.0)]
    st.transmission_lines = [
        GuiTransmissionLine(line_id="w1", from_bus="a1", to_bus="a1",
                            from_endpoint=EndpointRef("bus", "a1"),
                            to_endpoint=EndpointRef("transformer", "0"),
                            decorative=True),
        GuiTransmissionLine(line_id="w2", from_bus="a2", to_bus="a2",
                            from_endpoint=EndpointRef("transformer", "0"),
                            to_endpoint=EndpointRef("bus", "a2"),
                            decorative=True),
    ]
    st._next_line_id = 10
    st._next_bus_id = 10
    return m


class _Window:
    """The main window's SLD handlers on a bare model."""

    from esfex.visualization.main_window import MainWindow as _MW

    _SLD_PLACE_MODES = _MW._SLD_PLACE_MODES
    _SLD_LINK_MODES = _MW._SLD_LINK_MODES
    _create_element_for_mode = _MW._create_element_for_mode
    _branch_ends = _MW._branch_ends
    _sld_show_new = _MW._sld_show_new
    _on_sld_add_bar = _MW._on_sld_add_bar
    _on_sld_connect_bars = _MW._on_sld_connect_bars
    _on_sld_branch_end_moved = _MW._on_sld_branch_end_moved
    _sld_add_line = _MW._sld_add_line
    _auto_update_line_length = _MW._auto_update_line_length
    _compute_line_length = _MW._compute_line_length
    _build_line_coords = _MW._build_line_coords
    _resolve_endpoint_position = _MW._resolve_endpoint_position
    _haversine_km = staticmethod(_MW._haversine_km)
    _on_sld_context_action = _MW._on_sld_context_action
    _on_marker_context_action = _MW._on_marker_context_action
    _on_tree_duplicate_requested = _MW._on_tree_duplicate_requested
    _on_tree_delete_requested = _MW._on_tree_delete_requested
    _reindex_line_endpoints = _MW._reindex_line_endpoints
    _element_still_exists = _MW._element_still_exists
    _unique_name = staticmethod(_MW._unique_name)

    def __init__(self, model):
        self.model = model
        self.calls = []
        self._line_form = None           # not shown yet
        win = self

        class _Sld:
            def select_element(self, t, i):
                win.calls.append(("sld_select", t, i))

        class _Panel:
            def show_element(self, t, i):
                win.calls.append(("panel", t, i))

            def clear(self):
                pass

        self.sld_widget = _Sld()
        self.properties_panel = _Panel()

    def _nearest_node_to(self, lat, lng):
        return 1                     # never the bars' node: the bars decide

    def _rebuild_sld(self, keep_view=False):
        self.calls.append(("rebuild", keep_view))

    def _on_element_selected(self, t, i):
        self.calls.append(("selected", t, i))


def _wires(st, etype, idx):
    """{line_id: (from_bus, to_bus, bus endpoint id)} of an element's wires."""
    out = {}
    for ln in st.transmission_lines:
        eps = (ln.from_endpoint, ln.to_endpoint)
        if any(ep and ep.element_type == etype and ep.element_id == str(idx) for ep in eps):
            bus_ep = next(ep.element_id for ep in eps if ep and ep.element_type == "bus")
            out[ln.line_id] = (ln.from_bus, ln.to_bus, bus_ep)
    return out


# ── Bars ──

def test_a_new_bar_goes_to_the_substation_clicked(qapp):
    m = _model(qapp)
    w = _Window(m)
    w._on_sld_add_bar("a2")
    new = [b for b in m.state.buses if b not in ("a1", "a2", "a3", "a4", "b1")]
    assert len(new) == 1
    bus = m.state.buses[new[0]]
    # The clicked bar's node and place: the diagram draws it in substation A.
    assert bus.parent_node == 0
    assert (bus.latitude, bus.longitude) == (22.0, -80.0)
    assert bus.frequency_hz == 60.0           # the node's frequency
    assert w.calls == [("rebuild", True), ("selected", "bus", new[0]),
                       ("sld_select", "bus", new[0])]
    out = build_elk_graph(m.state)
    site = next(g for g in out["nodeGroups"] if "bus_a1" in g["busIds"])
    assert f"bus_{new[0]}" in site["busIds"]


def test_an_unknown_anchor_adds_nothing(qapp):
    m = _model(qapp)
    w = _Window(m)
    w._on_sld_add_bar("nope")
    assert len(m.state.buses) == 5 and w.calls == []


# ── Transformers and converters between two bars ──

def test_transformer_hv_end_is_the_higher_voltage_bar(qapp):
    m = _model(qapp)
    w = _Window(m)
    w._on_sld_connect_bars("add_transformer", "a4", "a1")   # LV clicked first
    tr = m.state.transformers[1]
    assert (tr.from_bus, tr.to_bus) == ("a1", "a4")
    assert (tr.from_voltage_kv, tr.to_voltage_kv) == (220.0, 66.0)
    assert (tr.from_node, tr.to_node) == (0, 0)
    assert (tr.latitude, tr.longitude) == (22.0, -80.0)
    # Drawn joined to both bars on the map, as a loaded project draws it.
    wires = _wires(m.state, "transformer", 1)
    assert sorted(wires.values()) == [("a1", "a1", "a1"), ("a4", "a4", "a4")]
    assert all(ln.decorative for ln in m.state.transmission_lines if ln.line_id in wires)
    assert ("selected", "transformer", "1") in w.calls
    # One undo step takes back the transformer and its wires.
    m.undo()
    assert len(m.state.transformers) == 1 and _wires(m.state, "transformer", 1) == {}


def test_acdc_converter_from_end_is_the_ac_bar(qapp):
    m = _model(qapp)
    w = _Window(m)
    w._on_sld_connect_bars("add_acdc_converter", "a3", "a2")  # DC clicked first
    c = m.state.acdc_converters[0]
    assert (c.from_bus, c.to_bus) == ("a2", "a3")
    assert (c.from_voltage_kv, c.dc_voltage_kv) == (110.0, 320.0)
    assert sorted(_wires(m.state, "acdc_converter", 0).values()) == [
        ("a2", "a2", "a2"), ("a3", "a3", "a3")]


def test_acdc_converter_needs_one_dc_bar(qapp):
    m = _model(qapp)
    w = _Window(m)
    w._on_sld_connect_bars("add_acdc_converter", "a1", "a2")
    assert m.state.acdc_converters == [] and w.calls == []


def test_frequency_converter_takes_each_bars_frequency(qapp):
    m = _model(qapp)
    w = _Window(m)
    w._on_sld_connect_bars("add_freq_converter", "a4", "a1")
    c = m.state.freq_converters[0]
    assert (c.from_bus, c.to_bus) == ("a4", "a1")
    assert (c.from_frequency_hz, c.to_frequency_hz) == (50.0, 60.0)


def test_one_bar_twice_or_another_mode_adds_nothing(qapp):
    m = _model(qapp)
    w = _Window(m)
    w._on_sld_connect_bars("add_transformer", "a1", "a1")
    w._on_sld_connect_bars("add_generator", "a1", "a2")
    assert len(m.state.transformers) == 1 and w.calls == []


# ── Moving an end ──

def test_moving_a_transformer_end_moves_its_wire(qapp):
    m = _model(qapp)
    w = _Window(m)
    got = []
    m.transformerUpdated.connect(got.append)
    lines = []
    m.lineUpdated.connect(lines.append)
    w._on_sld_branch_end_moved("transformer", "0", "a2", "a4")
    tr = m.state.transformers[0]
    assert (tr.from_bus, tr.to_bus, tr.to_voltage_kv) == ("a1", "a4", 66.0)
    assert _wires(m.state, "transformer", 0) == {
        "w1": ("a1", "a1", "a1"), "w2": ("a4", "a4", "a4")}
    assert got == [0] and lines == ["w2"]
    assert w.calls == [("rebuild", True), ("panel", "transformer", "0")]
    # The diagram draws it between the new bars.
    out = build_elk_graph(m.state)
    e = next(e for e in out["elkGraph"]["edges"]
             if e["properties"]["elementType"] == "transformer")
    assert {e["sources"][0], e["targets"][0]} == {"bus_a1", "bus_a4"}
    m.undo()
    assert m.state.transformers[0].to_bus == "a2"
    assert _wires(m.state, "transformer", 0)["w2"] == ("a2", "a2", "a2")


def test_moving_an_end_not_on_that_bar_does_nothing(qapp):
    m = _model(qapp)
    w = _Window(m)
    w._on_sld_branch_end_moved("transformer", "0", "a4", "a1")
    assert m.state.transformers[0].to_bus == "a2" and w.calls == []


def test_converter_dc_end_takes_the_dc_voltage(qapp):
    m = _model(qapp)
    st = m.state
    st.buses["a5"] = _bus("a5", 500.0, "A DC2", dc=True)
    st.acdc_converters = [GuiACDCConverter(name="C", from_bus="a1", to_bus="a3",
                                           dc_voltage_kv=320.0)]
    assert m.move_branch_end("acdc_converter", "0", "a3", "a5")
    assert (st.acdc_converters[0].to_bus, st.acdc_converters[0].dc_voltage_kv) == ("a5", 500.0)


def test_frequency_converter_end_takes_the_frequency(qapp):
    m = _model(qapp)
    st = m.state
    st.freq_converters = [GuiFrequencyConverter(name="F", from_bus="a1", to_bus="a2",
                                                from_frequency_hz=60.0,
                                                to_frequency_hz=60.0)]
    assert m.set_branch_bus("freq_converter", 0, "to", "a4")
    assert st.freq_converters[0].to_frequency_hz == 50.0


def test_both_wires_on_one_bar_the_moved_end_takes_its_own(qapp):
    """A transformer with both ends on one bar (being made) has both wires
    there; moving the to end takes the element -> bus wire."""
    m = _model(qapp)
    st = m.state
    st.transformers[0].to_bus = "a1"
    st.transmission_lines[1].from_bus = st.transmission_lines[1].to_bus = "a1"
    st.transmission_lines[1].to_endpoint = EndpointRef("bus", "a1")
    assert m.set_branch_bus("transformer", 0, "to", "a2")
    assert _wires(st, "transformer", 0) == {
        "w1": ("a1", "a1", "a1"), "w2": ("a2", "a2", "a2")}


def test_the_transformer_forms_bus_selector_moves_the_wire(qapp):
    """The form used to change only the transformer's fields: the diagram,
    which draws a transformer from its wires, kept it on the old bar."""
    from esfex.visualization.panels.transformer_form import TransformerForm

    m = _model(qapp)
    form = TransformerForm(m)
    form.load_element("0")
    combo = form._to_bus_combo
    combo.setCurrentIndex(combo.findData("a4"))
    assert m.state.transformers[0].to_bus == "a4"
    assert _wires(m.state, "transformer", 0)["w2"] == ("a4", "a4", "a4")
    assert form._to_kv.value() == 66.0
    form.deleteLater()


def test_opening_the_transformer_form_keeps_each_ends_voltage(qapp):
    """The form took each side's voltage from the lines drawn out of and
    into the transformer, the other way round from how the Studio draws
    them (from bus -> transformer -> to bus): opening it wrote the to bus's
    voltage into ``from_voltage_kv``, which is saved and sets the tap ratio."""
    from esfex.visualization.panels.transformer_form import TransformerForm

    m = _model(qapp)
    w = _Window(m)
    w._on_sld_connect_bars("add_transformer", "a4", "a1")
    form = TransformerForm(m)
    form.load_element("1")
    tr = m.state.transformers[1]
    assert (tr.from_bus, tr.from_voltage_kv, tr.to_voltage_kv) == ("a1", 220.0, 66.0)
    assert (form._from_kv.value(), form._to_kv.value()) == (220.0, 66.0)
    form.deleteLater()


def test_each_side_of_the_branch_forms_lists_its_own_bus(qapp):
    """The forms listed the to bus under the from (HV) side and the
    from bus under the to side: the connections were split by the way the
    lines leave the element, the other way round from how the Studio draws
    them."""
    from esfex.visualization.panels.acdc_converter_form import ACDCConverterForm
    from esfex.visualization.panels.freq_converter_form import FreqConverterForm
    from esfex.visualization.panels.transformer_form import TransformerForm

    m = _model(qapp)
    w = _Window(m)
    w._on_sld_connect_bars("add_acdc_converter", "a1", "a3")
    w._on_sld_connect_bars("add_freq_converter", "a1", "a4")
    for cls, idx, frm, to in ((TransformerForm, "0", "A 220", "A 110"),
                              (ACDCConverterForm, "0", "A 220", "A DC"),
                              (FreqConverterForm, "0", "A 220", "A 66")):
        form = cls(m)
        form.load_element(idx)
        assert frm in form._from_connections_label.text(), cls.__name__
        assert to in form._to_connections_label.text(), cls.__name__
        assert to not in form._from_connections_label.text(), cls.__name__
        form.deleteLater()
    tf = TransformerForm(m)
    tf.load_element("0")
    assert "220" in tf._from_row_label.text() and "110" in tf._to_row_label.text()
    tf.deleteLater()


# ── Right-click menu: duplicate and delete ──

def test_a_duplicate_in_the_diagram_joins_the_same_bars(qapp):
    m = _model(qapp)
    w = _Window(m)
    w._on_sld_context_action("duplicate", "transformer", "0")
    tr = m.state.transformers[1]
    assert (tr.from_bus, tr.to_bus) == ("a1", "a2") and tr.name == "TA (copy)"
    assert sorted(_wires(m.state, "transformer", 1).values()) == [
        ("a1", "a1", "a1"), ("a2", "a2", "a2")]


def test_deleting_a_converter_keeps_the_next_ones_wires(qapp):
    m = _model(qapp)
    w = _Window(m)
    w._on_sld_connect_bars("add_acdc_converter", "a1", "a3")
    w._on_sld_connect_bars("add_acdc_converter", "a2", "a3")
    m._last_checkpoint = 0.0                   # a user acts later
    w._on_tree_delete_requested("acdc_converter", "0")
    assert [c.from_bus for c in m.state.acdc_converters] == ["a2"]
    # The second converter's wires now name index 0.
    assert sorted(_wires(m.state, "acdc_converter", 0).values()) == [
        ("a2", "a2", "a2"), ("a3", "a3", "a3")]
    # Undo brings back both converters with their wires as they were.
    m.undo()
    assert sorted(_wires(m.state, "acdc_converter", 0).values()) == [
        ("a1", "a1", "a1"), ("a3", "a3", "a3")]
    assert sorted(_wires(m.state, "acdc_converter", 1).values()) == [
        ("a2", "a2", "a2"), ("a3", "a3", "a3")]


# ── The diagram's data ──

def test_edges_name_their_element_as_the_studio_does(qapp):
    m = _model(qapp)
    st = m.state
    st.transmission_lines.append(GuiTransmissionLine(
        line_id="L1", from_bus="a1", to_bus="b1", capacity_mw=200.0))
    st.acdc_converters = [GuiACDCConverter(name="C", from_bus="a1", to_bus="a3")]
    st.freq_converters = [GuiFrequencyConverter(name="F", from_bus="a2", to_bus="a4")]
    out = build_elk_graph(st)
    kinds = sorted((e["properties"]["elementType"], e["properties"]["elementId"],
                    e["properties"]["edgeType"]) for e in out["elkGraph"]["edges"])
    assert kinds == [("acdc_converter", "0", "converter"),
                     ("freq_converter", "0", "converter"),
                     ("line", "L1", "transmission"),
                     ("transformer", "0", "transformer")]
    bars = {c["id"]: c["properties"]["currentType"] for c in out["elkGraph"]["children"]}
    assert bars["bus_a3"] == "DC" and bars["bus_a1"] == "AC"


# ── Lines between substations (stage 3) ──

def test_a_line_joins_two_substations_straight(qapp):
    m = _model(qapp)
    w = _Window(m)
    w._on_sld_connect_bars("add_line", "a1", "b1")
    ln = m.state.transmission_lines[-1]
    assert (ln.from_bus, ln.to_bus, ln.from_node, ln.to_node) == ("a1", "b1", 0, 1)
    assert (ln.from_endpoint.element_type, ln.from_endpoint.element_id) == ("bus", "a1")
    assert (ln.to_endpoint.element_type, ln.to_endpoint.element_id) == ("bus", "b1")
    assert ln.capacity_mw == 100.0 and ln.voltage_kv == 220.0 and ln.waypoints == []
    # 1 degree of latitude and of longitude at 22-23 N: about 151 km.
    assert ln.length_km == pytest.approx(150.6, abs=1.0)
    assert not ln.decorative
    assert ("selected", "line", ln.line_id) in w.calls
    out = build_elk_graph(m.state)
    assert any(e["properties"]["elementType"] == "line"
               and e["properties"]["elementId"] == ln.line_id
               for e in out["elkGraph"]["edges"])


def test_moving_a_line_end_keeps_its_length_and_route(qapp):
    from esfex.visualization.data.gui_model import GeoPoint

    m = _model(qapp)
    st = m.state
    st.buses["b2"] = _bus("b2", 220.0, "B 220 II", node=1, lat=23.0, lon=-79.0)
    w = _Window(m)
    w._on_sld_connect_bars("add_line", "a1", "b1")
    ln = st.transmission_lines[-1]
    ln.waypoints = [GeoPoint(22.5, -79.5)]
    ln.length_km = 160.0
    m._last_checkpoint = 0.0
    w.calls.clear()
    w._on_sld_branch_end_moved("line", ln.line_id, "b1", "b2")
    assert (ln.to_bus, ln.to_node) == ("b2", 1)
    assert (ln.to_endpoint.element_type, ln.to_endpoint.element_id) == ("bus", "b2")
    assert ln.length_km == 160.0 and len(ln.waypoints) == 1
    assert w.calls == [("rebuild", True), ("panel", "line", ln.line_id)]
    m.undo()
    assert m.state.transmission_lines[-1].to_bus == "b1"


def test_a_line_duplicate_in_the_diagram_joins_the_same_bars(qapp):
    m = _model(qapp)
    w = _Window(m)
    w._on_sld_connect_bars("add_line", "a1", "b1")
    lid = m.state.transmission_lines[-1].line_id
    w._on_sld_context_action("duplicate", "line", lid)
    dup = m.state.transmission_lines[-1]
    assert dup.line_id != lid and (dup.from_bus, dup.to_bus) == ("a1", "b1")
    assert (dup.from_endpoint.element_id, dup.to_endpoint.element_id) == ("a1", "b1")


def test_the_line_forms_bus_selector_goes_through_the_model(qapp):
    from esfex.visualization.panels.line_form import LineForm

    m = _model(qapp)
    st = m.state
    st.buses["b2"] = _bus("b2", 220.0, "B 220 II", node=1, lat=23.0, lon=-79.0)
    st.transmission_lines.append(GuiTransmissionLine(
        line_id="L1", from_bus="a1", to_bus="b1", capacity_mw=200.0,
        from_endpoint=EndpointRef("bus", "a1"), to_endpoint=EndpointRef("bus", "b1")))
    got = []
    m.lineUpdated.connect(got.append)
    form = LineForm(m)
    form.load_element("L1")
    combo = form._to_bus_combo
    combo.setCurrentIndex(combo.findData("b2"))
    ln = st.transmission_lines[-1]
    assert (ln.to_bus, ln.to_node, ln.to_endpoint.element_id) == ("b2", 1, "b2")
    assert got == ["L1"]
    form.deleteLater()
