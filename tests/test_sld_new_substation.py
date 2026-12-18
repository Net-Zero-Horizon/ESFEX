"""A new substation from the single-line diagram (GIS <-> SLD, stage 4).

In the diagram's bar mode a click outside every substation hands over to
the map, which takes one click for the new substation's place; a bus is
made there (in the nearest node, at the map's default voltage) and the
diagram comes back with that bus selected and its form open. Esc on the
map goes back to the diagram without one; choosing another tool on the
map ends the pick. These tests drive a real main window (the page's side
is in ``test_sld_editing_branches_page.py``); HOME and the preferences
are pointed at a tmp folder.
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("PySide6.QtWebEngineWidgets")


@pytest.fixture
def window(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    for var in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(var, str(h / var.lower()))
    from esfex.visualization import preferences as prefs

    monkeypatch.setattr(prefs, "_PREFS_DIR", h / ".config" / "esfex")
    monkeypatch.setattr(prefs, "_PREFS_FILE", h / ".config" / "esfex" / "preferences.json")

    from PySide6.QtCore import QCoreApplication, QEvent

    from esfex.visualization.app import _get_or_create_app
    from esfex.visualization.main_window import MainWindow

    _get_or_create_app()
    w = MainWindow()
    w._ensure_system_exists()
    m = w.model
    if not m.state.nodes:
        m.add_node("N0")
    m.add_bus(parent_node=0, name="A 220", voltage_kv=220.0, latitude=22.0, longitude=-80.0)
    w.revealed = []
    w.sld_widget.reveal_element = lambda t, i: w.revealed.append((t, i))
    w._view_tab_bar.setCurrentIndex(1)                     # the diagram
    try:
        yield w
    finally:
        w._modified = False
        w._project_load_pending = False
        w.close()
        w.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QCoreApplication.processEvents()


def _new_buses(w, before):
    return [b for b in w.model.state.buses if b not in before]


def test_a_click_outside_the_substations_hands_over_to_the_map(window):
    w = window
    assert w._view_stack.currentIndex() == 1
    w.toolbar._act_add_bus.trigger()
    w.sld_widget.bridge.on_new_substation()
    assert w._view_stack.currentIndex() == 0 and w._sld_new_site_pick
    assert w.toolbar._act_select.isChecked()


def test_the_map_click_makes_the_bus_and_the_diagram_comes_back(window):
    w = window
    before = set(w.model.state.buses)
    w.sld_widget.bridge.on_new_substation()
    w._on_element_placed("pick_substation", 21.5, -79.5)
    (bid,) = _new_buses(w, before)
    bus = w.model.state.buses[bid]
    assert (bus.latitude, bus.longitude) == (21.5, -79.5)
    assert bus.parent_node == 0
    assert w._view_stack.currentIndex() == 1 and not w._sld_new_site_pick
    assert w.revealed == [("bus", bid)]
    assert not w._sld_dirty                         # drawn on the way back
    # One undo step removes it.
    w.model._last_checkpoint = 0.0
    w._on_undo()
    assert bid not in w.model.state.buses


def test_escape_on_the_map_goes_back_without_a_substation(window):
    w = window
    before = set(w.model.state.buses)
    w.sld_widget.bridge.on_new_substation()
    w._on_mode_reset_from_js()                      # Esc on the map
    assert w._view_stack.currentIndex() == 1 and not w._sld_new_site_pick
    assert _new_buses(w, before) == [] and w.revealed == []


def test_another_tool_on_the_map_ends_the_pick(window):
    w = window
    before = set(w.model.state.buses)
    w.sld_widget.bridge.on_new_substation()
    w.toolbar._act_add_line.trigger()
    assert not w._sld_new_site_pick
    w._on_element_placed("pick_substation", 21.5, -79.5)   # a late click
    assert _new_buses(w, before) == []
    assert w._view_stack.currentIndex() == 0
    # Esc there stays on the map.
    w._on_mode_reset_from_js()
    assert w._view_stack.currentIndex() == 0
