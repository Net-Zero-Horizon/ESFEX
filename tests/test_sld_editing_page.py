"""Editing in the single-line diagram, the page's side (GIS <-> SLD, stage 1).

In a placing mode a click on a bar asks Python for a unit on it; the
right-click menu of a unit or a bar sends the map's actions; "Move to
another bus" lets only the other bars of the unit's substation be picked;
Escape leaves the mode; and the diagram sent after an edit is redrawn at
the same zoom in the same open substation. The page is loaded in an
offscreen QtWebEngine view, in a subprocess, with a stand-in bridge that
records the calls (as ``test_sld_drilldown.py``).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap

import pytest

pytest.importorskip("PySide6.QtWebEngineWidgets")

_SCRIPT = textwrap.dedent(r'''
    import json
    from pathlib import Path
    from PySide6.QtCore import QTimer, QUrl
    from PySide6.QtWidgets import QApplication
    from PySide6.QtWebEngineWidgets import QWebEngineView

    from esfex.visualization.data.gui_model import (
        GuiBus, GuiGeneratorInstance, GuiNode, GuiSystemState, GuiTransformer,
        GuiTransmissionLine,
    )
    from esfex.visualization.sld.graph_builder import build_elk_graph
    import esfex.visualization as vis_pkg

    # Substation A: 220/110 kV (a1, a2), a generator on a2. Substation B,
    # 100 km away: one 220 kV bar with a generator. A line joins a1 and b1.
    def state(extra_gen=False):
        st = GuiSystemState()
        st.nodes = [GuiNode(index=0, name="N")]
        st.buses = {
            "a1": GuiBus(bus_id="a1", parent_node=0, voltage_kv=220, name="A 220",
                         latitude=22.0, longitude=-80.0),
            "a2": GuiBus(bus_id="a2", parent_node=0, voltage_kv=110, name="A 110",
                         latitude=22.0, longitude=-80.0),
            "b1": GuiBus(bus_id="b1", parent_node=0, voltage_kv=220, name="B 220",
                         latitude=22.0, longitude=-79.0),
        }
        st.transformers = [GuiTransformer(name="TA", from_bus="a1", to_bus="a2",
                                          rated_power_mva=100.0)]
        st.transmission_lines = [GuiTransmissionLine(
            line_id="L1", from_bus="a1", to_bus="b1", capacity_mw=200.0, voltage_kv=220.0)]
        st.generators = {
            "g1": GuiGeneratorInstance(instance_id="g1", unit_key="u1", name="G1",
                                       gen_type="Non-renewable", fuel="Gas", bus="a2",
                                       rated_power=50.0),
            "g2": GuiGeneratorInstance(instance_id="g2", unit_key="u2", name="G2",
                                       gen_type="Non-renewable", fuel="Gas", bus="b1",
                                       rated_power=50.0),
        }
        if extra_gen:
            st.generators["g3"] = GuiGeneratorInstance(
                instance_id="g3", unit_key="u3", name="G3", gen_type="Renewable",
                fuel="None", bus="a2", rated_power=10.0)
        return json.dumps(build_elk_graph(st))

    data, data2 = state(), state(extra_gen=True)

    app = QApplication([])
    from esfex.visualization import i18n, web_i18n
    i18n.init_i18n("en")
    web_i18n.install()
    view = QWebEngineView()
    view.resize(1200, 800)
    view.show()
    page = view.page()
    out = {}
    steps = []

    def js(code, cb=None):
        page.runJavaScript(code, cb or (lambda _r: None))

    HELPERS = r"""
    window.__calls = [];
    sldBridge = {
        on_place_on_bus: function(m, b) { __calls.push(['place', m, b]); },
        on_equipment_moved: function(t, i, b) { __calls.push(['move', t, i, b]); },
        on_context_action: function(a, t, i) { __calls.push(['ctx', a, t, i]); },
        on_mode_reset: function() { __calls.push(['reset']); setEditMode('select'); },
        on_element_selected: function(t, i) { __calls.push(['select', t, i]); },
        on_element_deselected: function() {},
        on_element_hovered: function() {},
        on_sld_ready: function() {},
    };
    window.__el = function(key) { return elementRegistry[key].group.node(); };
    window.__click = function(key) {
        __el(key).dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true}));
    };
    window.__ctx = function(key) {
        __el(key).dispatchEvent(new MouseEvent('contextmenu',
            {bubbles: true, cancelable: true, clientX: 300, clientY: 300}));
    };
    window.__item = function(action) {
        document.querySelector('#sld-ctx-menu [data-action="' + action + '"]')
            .dispatchEvent(new MouseEvent('click', {bubbles: true}));
    };
    window.__esc = function() {
        document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape'}));
    };
    window.__state = function() {
        var menu = document.getElementById('sld-ctx-menu');
        var mv = menu.querySelector('[data-action="move"]');
        var hint = document.getElementById('sld-hint');
        var t = d3.zoomTransform(svg.node());
        var targets = [];
        document.querySelectorAll('.bus-bar.sld-target').forEach(function(g) {
            Object.keys(elementRegistry).forEach(function(k) {
                if (elementRegistry[k].group.node() === g) targets.push(k);
            });
        });
        return {
            calls: __calls.slice(), menu: menu.style.display,
            moveShown: mv.style.display !== 'none',
            moveDisabled: mv.classList.contains('ctx-disabled'),
            hint: hint.style.display === 'block' ? hint.textContent : '',
            moving: !!_moving, targets: targets.sort(),
            placing: svg.classed('sld-placing'),
            site: _site ? _site.name : null, k: t.k, x: t.x, y: t.y,
            g3: !!elementRegistry['generator:g3'],
            selected: selectedKey,
        };
    };
    """

    def probe(tag):
        js("JSON.stringify(window.__state())",
           lambda r: (out.__setitem__(tag, json.loads(r)), nxt()))

    def step(code, tag, ms=150):
        steps.append(lambda: (js(code), QTimer.singleShot(ms, lambda: probe(tag))))

    step("setEditMode('add_generator'); __click('bus:a1');", "place")
    step("setEditMode('select'); __calls.length = 0; __click('bus:a1');", "select")
    step("__calls.length = 0; __ctx('generator:g1');", "menu_g1")
    step("__item('move');", "moving")
    step("__click('bus:b1');", "other_site")
    step("__click('bus:a1');", "moved")
    step("__calls.length = 0; __ctx('generator:g2');", "menu_g2")
    step("__item('delete');", "deleted")
    step("__calls.length = 0; __ctx('bus:b1');", "menu_bus")
    step("__item('duplicate');", "dup_bus")
    step("__calls.length = 0; setEditMode('add_battery'); __esc();", "escape")
    # After an edit: same substation, same zoom, same selection.
    step("openSite(_groupKey(currentData.nodeGroups.filter(function(g) {"
         "  return g.busIds.indexOf('bus_a2') >= 0; })[0]));"
         "svg.call(zoomBehavior.transform, d3.zoomIdentity.translate(40, 30)"
         "  .scale(d3.zoomTransform(svg.node()).k * 1.5));"
         "highlightElement('generator', 'g1');", "before")
    step("updateGraph(" + json.dumps(data2) + ");", "after", ms=400)

    def nxt():
        if steps:
            steps.pop(0)()
        else:
            print("RESULT " + json.dumps(out))
            app.quit()

    def ready():
        js("diagramBounds !== null && document.querySelectorAll('.bus-bar').length > 0",
           lambda ok: (js(HELPERS), nxt()) if ok else QTimer.singleShot(200, ready))

    view.loadFinished.connect(lambda _ok: (js("layoutAndRender(" + json.dumps(data) + ")"),
                                           QTimer.singleShot(300, ready)))
    view.load(QUrl.fromLocalFile(str(Path(vis_pkg.__file__).parent / "resources" / "sld.html")))
    QTimer.singleShot(60000, app.quit)
    app.exec()
''')


@pytest.fixture(scope="module")
def result():
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    proc = subprocess.run([sys.executable, "-c", _SCRIPT], capture_output=True,
                          text=True, timeout=120, env=env)
    lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT ")]
    if not lines:
        pytest.skip("offscreen QtWebEngine unavailable: " + (proc.stderr or "")[-400:])
    return json.loads(lines[-1][len("RESULT "):])


def test_click_on_a_bar_places_in_a_placing_mode(result):
    r = result["place"]
    assert r["calls"] == [["place", "add_generator", "a1"]]
    assert r["placing"] and r["hint"].startswith("Click a bus to connect a generator")
    # In Select the same click selects the bar.
    assert result["select"]["calls"] == [["select", "bus", "a1"]]
    assert not result["select"]["placing"] and result["select"]["hint"] == ""


def test_move_picks_only_bars_of_the_same_substation(result):
    assert result["menu_g1"]["menu"] == "block"
    assert result["menu_g1"]["moveShown"] and not result["menu_g1"]["moveDisabled"]
    r = result["moving"]
    assert r["moving"] and r["menu"] == "none"
    assert r["targets"] == ["bus:a1"]                 # a2 is its own bar, b1 elsewhere
    assert r["hint"].startswith("Click another bus of the same substation")
    # A bar of another substation is not taken; the move waits.
    assert result["other_site"]["moving"] and result["other_site"]["calls"] == []
    r = result["moved"]
    assert r["calls"] == [["move", "generator", "g1", "a1"]]
    assert not r["moving"] and r["targets"] == [] and r["hint"] == ""


def test_menu_sends_the_maps_actions(result):
    # Alone on its substation's only bar: the move is offered but greyed.
    assert result["menu_g2"]["moveShown"] and result["menu_g2"]["moveDisabled"]
    assert result["deleted"]["calls"] == [["ctx", "delete", "generator", "g2"]]
    # A bar has the map's menu, without the move.
    assert result["menu_bus"]["menu"] == "block" and not result["menu_bus"]["moveShown"]
    assert result["dup_bus"]["calls"] == [["ctx", "duplicate", "bus", "b1"]]


def test_escape_leaves_the_mode(result):
    r = result["escape"]
    assert r["calls"] == [["reset"]] and not r["placing"] and r["hint"] == ""


def test_edit_keeps_zoom_substation_and_selection(result):
    before, after = result["before"], result["after"]
    assert before["site"] and after["site"] == before["site"]
    assert after["g3"]                                 # the new unit is drawn
    assert (after["k"], after["x"], after["y"]) == pytest.approx(
        (before["k"], before["x"], before["y"]))
    assert after["selected"] == "generator:g1"
