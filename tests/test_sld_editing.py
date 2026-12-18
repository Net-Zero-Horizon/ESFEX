"""Editing in the single-line diagram: units on bars (GIS <-> SLD, stage 1).

A click on a bar in a placing mode hangs a new generator, battery or
electrolyzer on that bar, with the bar's node and coordinates and no chain
of LV bus and transformer. "Move to another bus" connects a unit to another
bar. Deleting a bar that carries elements first asks, with the elements
counted by kind, in the tree, the map and the SLD alike. These tests drive
the model and the main window's handlers on a stand-in window; the page's
side is in ``test_sld_editing_page.py``.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QMessageBox

from esfex.visualization.data.gui_model import (
    EndpointRef, GuiBus, GuiModel, GuiNode, GuiTransformer, GuiTransmissionLine,
)


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _model(qapp) -> GuiModel:
    """Two nodes; node 0 has a 220/110 kV substation (a1, a2) and node 1 a
    bar b1 far away. A line joins a1 and b1."""
    m = GuiModel()
    st = m.state
    st.nodes = [GuiNode(index=0, name="N0"), GuiNode(index=1, name="N1")]
    st.buses = {
        "a1": GuiBus(bus_id="a1", parent_node=0, voltage_kv=220.0, name="A 220",
                     latitude=22.0, longitude=-80.0),
        "a2": GuiBus(bus_id="a2", parent_node=0, voltage_kv=110.0, name="A 110",
                     latitude=22.0, longitude=-80.0),
        "b1": GuiBus(bus_id="b1", parent_node=1, voltage_kv=220.0, name="B 220",
                     latitude=23.0, longitude=-79.0),
    }
    st.transformers = [GuiTransformer(name="TA", from_bus="a1", to_bus="a2",
                                      rated_power_mva=100.0)]
    st.transmission_lines = [GuiTransmissionLine(
        line_id="L1", from_bus="a1", to_bus="b1", capacity_mw=200.0)]
    return m


class _Window:
    """The main window's SLD and delete handlers on a bare model."""

    from esfex.visualization.main_window import MainWindow as _MW

    _SLD_PLACE_MODES = _MW._SLD_PLACE_MODES
    _create_element_for_mode = _MW._create_element_for_mode
    _on_sld_place_on_bus = _MW._on_sld_place_on_bus
    _on_sld_unit_moved = _MW._on_sld_unit_moved
    _on_sld_context_action = _MW._on_sld_context_action
    _on_marker_context_action = _MW._on_marker_context_action
    _on_tree_duplicate_requested = _MW._on_tree_duplicate_requested
    _on_tree_delete_requested = _MW._on_tree_delete_requested
    _on_tree_batch_delete = _MW._on_tree_batch_delete
    _confirm_bus_delete = _MW._confirm_bus_delete
    _element_still_exists = _MW._element_still_exists
    _unique_name = staticmethod(_MW._unique_name)

    def __init__(self, model):
        self.model = model
        self.calls = []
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
        return 0

    def _rebuild_sld(self, keep_view=False):
        self.calls.append(("rebuild", keep_view))

    def _on_element_selected(self, t, i):
        self.calls.append(("selected", t, i))


@pytest.fixture
def ask(monkeypatch):
    """Record the confirmation dialogs and answer them with ``ask.answer``."""
    import esfex.visualization.main_window as mw

    class _Ask:
        answer = QMessageBox.No
        texts: list[str] = []

        @classmethod
        def question(cls, _parent, _title, text, *_a, **_k):
            cls.texts.append(text)
            return cls.answer

    _Ask.texts = []
    monkeypatch.setattr(mw.QMessageBox, "question", _Ask.question)
    return _Ask


# ── Placing a unit on a bar ──────────────────────────────────────────

@pytest.mark.parametrize("mode, store, etype", [
    ("add_generator", "generators", "generator"),
    ("add_battery", "batteries", "battery"),
    ("add_electrolyzer", "electrolyzers", "electrolyzer"),
])
def test_place_hangs_unit_on_the_bar(qapp, mode, store, etype):
    m = _model(qapp)
    w = _Window(m)
    n_buses, n_tr = len(m.state.buses), len(m.state.transformers)
    w._on_sld_place_on_bus(mode, "b1")
    units = getattr(m.state, store)
    assert len(units) == 1
    eid, unit = next(iter(units.items()))
    # On the bar picked, its node and place; no LV bus or transformer made.
    assert unit.bus == "b1" and unit.node == 1
    assert (unit.latitude, unit.longitude) == (23.0, -79.0)
    assert len(m.state.buses) == n_buses and len(m.state.transformers) == n_tr
    # Drawn joined to its bar on the map, by a wire line the solver ignores.
    wires = [ln for ln in m.state.transmission_lines
             if ln.from_endpoint and ln.from_endpoint.element_id == eid]
    assert len(wires) == 1 and wires[0].decorative
    assert wires[0].from_bus == wires[0].to_bus == "b1"
    # The diagram is redrawn at its zoom, then the unit selected in it.
    assert ("rebuild", True) in w.calls
    assert ("selected", etype, eid) in w.calls and ("sld_select", etype, eid) in w.calls


def test_place_ignores_other_modes_and_unknown_bars(qapp):
    m = _model(qapp)
    w = _Window(m)
    w._on_sld_place_on_bus("add_transformer", "a1")
    w._on_sld_place_on_bus("add_generator", "nope")
    assert not m.state.generators and not w.calls


# ── Moving a unit to another bar ─────────────────────────────────────

def test_move_takes_wire_and_lines_with_the_unit(qapp):
    m = _model(qapp)
    w = _Window(m)
    w._on_sld_place_on_bus("add_generator", "a2")
    gid = next(iter(m.state.generators))
    # A real line drawn from the unit to another substation.
    m.state.transmission_lines.append(GuiTransmissionLine(
        line_id="LG", from_bus="a2", to_bus="b1", capacity_mw=50.0,
        from_endpoint=EndpointRef("generator", gid), to_endpoint=EndpointRef("bus", "b1")))
    m._last_checkpoint = 0.0
    w.calls.clear()

    w._on_sld_unit_moved("generator", gid, "a1")
    g = m.state.generators[gid]
    assert g.bus == "a1" and g.node == 0
    assert (g.latitude, g.longitude) == (22.0, -80.0)     # keeps its own place
    wire = next(ln for ln in m.state.transmission_lines if ln.decorative)
    assert wire.from_bus == wire.to_bus == "a1" and wire.to_endpoint.element_id == "a1"
    lg = next(ln for ln in m.state.transmission_lines if ln.line_id == "LG")
    assert (lg.from_bus, lg.to_bus) == ("a1", "b1")
    assert ("rebuild", True) in w.calls and ("panel", "generator", gid) in w.calls

    m.undo()
    assert m.state.generators[gid].bus == "a2"


def test_move_to_its_own_bar_changes_nothing(qapp):
    m = _model(qapp)
    w = _Window(m)
    w._on_sld_place_on_bus("add_battery", "a2")
    bid = next(iter(m.state.batteries))
    w.calls.clear()
    w._on_sld_unit_moved("battery", bid, "a2")
    assert not w.calls and m.state.batteries[bid].bus == "a2"


# ── Right-click menu ─────────────────────────────────────────────────

def test_duplicate_in_the_sld_stays_on_the_bar(qapp):
    m = _model(qapp)
    w = _Window(m)
    w._on_sld_place_on_bus("add_generator", "b1")
    gid = next(iter(m.state.generators))
    w._on_sld_context_action("duplicate", "generator", gid)
    clone = next(g for k, g in m.state.generators.items() if k != gid)
    assert clone.bus == "b1" and clone.node == 1
    assert (clone.latitude, clone.longitude) == (23.0, -79.0)
    assert any(ln.decorative and ln.from_endpoint.element_id == clone.instance_id
               for ln in m.state.transmission_lines)
    # On the map a duplicate is left loose, to be placed (unchanged).
    w._on_marker_context_action("duplicate", "generator", gid)
    loose = [g for g in m.state.generators.values() if not g.bus]
    assert len(loose) == 1


def test_duplicate_bus_in_the_sld_stays_in_the_substation(qapp):
    m = _model(qapp)
    w = _Window(m)
    w._on_sld_context_action("duplicate", "bus", "a2")
    new = [b for k, b in m.state.buses.items() if k not in ("a1", "a2", "b1")]
    assert len(new) == 1
    assert (new[0].latitude, new[0].longitude) == (22.0, -80.0)


def test_duplicate_is_one_undo_step(qapp):
    m = _model(qapp)
    w = _Window(m)
    w._on_sld_place_on_bus("add_generator", "b1")
    gid = next(iter(m.state.generators))
    m._last_checkpoint = 0.0
    w._on_sld_context_action("duplicate", "generator", gid)
    assert len(m.state.generators) == 2
    m.undo()
    assert list(m.state.generators) == [gid]


def test_delete_from_the_sld_menu(qapp, ask):
    m = _model(qapp)
    w = _Window(m)
    w._on_sld_place_on_bus("add_electrolyzer", "a1")
    eid = next(iter(m.state.electrolyzers))
    w._on_sld_context_action("delete", "electrolyzer", eid)
    assert not m.state.electrolyzers and not ask.texts


# ── Deleting a bar that carries elements ─────────────────────────────

def test_bus_dependents_counts_elements_not_wires(qapp):
    m = _model(qapp)
    w = _Window(m)
    for mode in ("add_generator", "add_generator", "add_battery", "add_electrolyzer"):
        w._on_sld_place_on_bus(mode, "a1")
    assert m.bus_dependents(["a1"]) == {
        "generators": 2, "batteries": 1, "electrolyzers": 1,
        "lines": 1, "transformers": 1,
    }
    m.state.buses["z"] = GuiBus(bus_id="z", parent_node=0, voltage_kv=11.0)
    assert m.bus_dependents(["z"]) == {}


def test_bare_bus_is_deleted_without_asking(qapp, ask):
    m = _model(qapp)
    w = _Window(m)
    m.state.buses["z"] = GuiBus(bus_id="z", parent_node=0, voltage_kv=11.0)
    w._on_tree_delete_requested("bus", "z")
    assert "z" not in m.state.buses and not ask.texts


def test_bus_with_elements_asks_with_the_count(qapp, ask):
    m = _model(qapp)
    w = _Window(m)
    w._on_sld_place_on_bus("add_generator", "b1")
    ask.answer = QMessageBox.No
    w._on_tree_delete_requested("bus", "b1")
    assert "b1" in m.state.buses and len(m.state.generators) == 1
    assert len(ask.texts) == 1
    text = ask.texts[0]
    assert "B 220" in text and ": 1" in text            # 1 generator, 1 line

    ask.answer = QMessageBox.Yes
    m._last_checkpoint = 0.0       # a user acts after the 300 ms undo grouping
    w._on_tree_delete_requested("bus", "b1")
    assert "b1" not in m.state.buses and not m.state.generators
    m.undo()                                           # Ctrl+Z brings it all back
    assert "b1" in m.state.buses and len(m.state.generators) == 1


def test_batch_delete_asks_once_for_all_its_buses(qapp, ask):
    m = _model(qapp)
    w = _Window(m)
    ask.answer = QMessageBox.No
    w._on_tree_batch_delete([("bus", "a1"), ("bus", "a2")])
    assert {"a1", "a2"} <= set(m.state.buses) and len(ask.texts) == 1
    ask.answer = QMessageBox.Yes
    w._on_tree_batch_delete([("bus", "a1"), ("bus", "a2")])
    assert not {"a1", "a2"} & set(m.state.buses) and len(ask.texts) == 2


# ── Toolbar ──────────────────────────────────────────────────────────

def test_sld_keeps_only_its_placing_modes(qapp):
    from esfex.visualization.main_window import MainWindow
    from esfex.visualization.panels.toolbar import EditorToolbar

    tb = EditorToolbar()
    try:
        tb.setDrawingActionsEnabled(False, keep=MainWindow._SLD_PLACE_MODES)
        on = {name for name in ("add_generator", "add_battery", "add_electrolyzer",
                                "add_line", "add_transformer", "add_bus",
                                "add_fuel_entry", "add_fuel_route")
              if getattr(tb, f"_act_{name}").isEnabled()}
        assert on == {"add_generator", "add_battery", "add_electrolyzer"}
        tb.setDrawingActionsEnabled(True)
        assert tb._act_add_line.isEnabled()
    finally:
        tb.deleteLater()
