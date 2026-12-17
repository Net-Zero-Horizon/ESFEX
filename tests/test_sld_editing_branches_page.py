"""Editing in the single-line diagram, the page's side (GIS <-> SLD,
stages 2 to 4): bars, transformers and converters inside a substation,
lines between substations, a new substation.

In a transformer or converter mode the first bar clicked highlights the
bars of its substation that can be the other end (AC bars for a
transformer, the other current type for an AC/DC converter); the second
click asks Python for the element. In the bar mode a click in a substation
asks for a bar there, and a click outside every substation of the whole
system's view for a new substation (shown afterwards, centred if outside
the view). A transformer's right-click menu offers "Move end"
for each end, naming its bar, and then only the other suitable bars of
that end's substation can be picked. In the line mode the first bar
highlights the bars of the other substations at its voltage and current
type; a line's ends move to a bar of their own substation at the level of
the other end. The diagram sent after an edit keeps
the open substation even when a new bar renames it. The page is loaded in
an offscreen QtWebEngine view, in a subprocess, with a stand-in bridge that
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

    # Substation A: two 220, a 110 and a 66 kV AC bars and a 320 kV DC bar,
    # a transformer a1 -> a2. Substation B, 100 km away: one 220 kV bar with
    # a generator. A line joins a1 and b1.
    def bus(bid, kv, name, lon=-80.0, dc=False):
        return GuiBus(bus_id=bid, parent_node=0, voltage_kv=kv, name=name,
                      current_type="DC" if dc else "AC",
                      latitude=22.0, longitude=lon)

    def state(extra_bar=False):
        st = GuiSystemState()
        st.nodes = [GuiNode(index=0, name="N")]
        st.buses = {
            "a1": bus("a1", 220, "A 220"), "a2": bus("a2", 110, "A 110"),
            "a5": bus("a5", 220, "A 220 II"),
            "a4": bus("a4", 66, "A 66"), "a3": bus("a3", 320, "A DC", dc=True),
            "b1": bus("b1", 220, "B 220", lon=-79.0),
        }
        if extra_bar:            # sorts first: the substation's key changes
            st.buses["a0"] = bus("a0", 33, "A 33")
        st.transformers = [GuiTransformer(name="TA", from_bus="a1", to_bus="a2",
                                          rated_power_mva=100.0)]
        st.transmission_lines = [GuiTransmissionLine(
            line_id="L1", from_bus="a1", to_bus="b1", capacity_mw=200.0, voltage_kv=220.0)]
        st.generators = {
            "g2": GuiGeneratorInstance(instance_id="g2", unit_key="u2", name="G2",
                                       gen_type="Non-renewable", fuel="Gas", bus="b1",
                                       rated_power=50.0),
        }
        return json.dumps(build_elk_graph(st))

    data, data2 = state(), state(extra_bar=True)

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
        on_add_bar: function(b) { __calls.push(['add_bar', b]); },
        on_new_substation: function() { __calls.push(['new_site']); },
        on_connect_bars: function(m, a, b) { __calls.push(['connect', m, a, b]); },
        on_branch_end_moved: function(t, i, a, b) { __calls.push(['end', t, i, a, b]); },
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
    window.__itemEnd = function(i) {
        document.querySelector('#sld-ctx-menu [data-action="move-end"][data-end="' + i + '"]')
            .dispatchEvent(new MouseEvent('click', {bubbles: true}));
    };
    window.__esc = function() {
        document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape'}));
    };
    // A click on empty diagram space at diagram point (x, y).
    window.__bg = function(x, y) {
        var t = d3.zoomTransform(svg.node()), r = svg.node().getBoundingClientRect();
        var p = t.apply([x, y]);
        svg.node().dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true,
            clientX: r.left + p[0], clientY: r.top + p[1]}));
    };
    window.__frameA = function() {
        var g = currentData.nodeGroups.filter(function(g) {
            return g.busIds.indexOf('bus_a1') >= 0; })[0];
        return _frames.filter(function(f) { return f.key === _groupKey(g); })[0];
    };
    window.__marked = function(cls) {
        var keys = [];
        document.querySelectorAll('.bus-bar.' + cls).forEach(function(g) {
            Object.keys(elementRegistry).forEach(function(k) {
                if (elementRegistry[k].group.node() === g) keys.push(k);
            });
        });
        return keys.sort();
    };
    window.__state = function() {
        var menu = document.getElementById('sld-ctx-menu');
        var hint = document.getElementById('sld-hint');
        var ends = [];
        menu.querySelectorAll('[data-action="move-end"]').forEach(function(it) {
            ends.push({shown: it.style.display !== 'none', text: it.textContent,
                       disabled: it.classList.contains('ctx-disabled')});
        });
        var mv = menu.querySelector('[data-action="move"]');
        return {
            calls: __calls.slice(), menu: menu.style.display, ends: ends,
            moveShown: mv.style.display !== 'none',
            hint: hint.style.display === 'block' ? hint.textContent : '',
            moving: !!_moving, linking: !!_linking,
            targets: __marked('sld-target'), sources: __marked('sld-source'),
            site: _site ? _site.name : null, siteKey: _site ? _site.key : null,
            bars: Object.keys(busLayout).sort(),
            types: Object.keys(busLayout).sort().map(function(b) {
                return busLayout[b].currentType; }),
        };
    };
    """

    def probe(tag):
        js("JSON.stringify(window.__state())",
           lambda r: (out.__setitem__(tag, json.loads(r)), nxt()))

    def step(code, tag, ms=150):
        steps.append(lambda: (js(code), QTimer.singleShot(ms, lambda: probe(tag))))

    # Transformer: first bar, a bar of another substation, a new first bar.
    step("setEditMode('add_transformer'); __click('bus:a1');", "link1")
    step("__click('bus:b1');", "link_other_site")
    step("__click('bus:a2');", "link_restart")
    step("__click('bus:a1');", "linked")
    # AC/DC converter: only the DC bar can be the other end.
    step("__calls.length = 0; setEditMode('add_acdc_converter'); __click('bus:a1');", "acdc")
    step("__click('bus:a3');", "acdc_done")
    # Escape ends a half-made link, then the mode.
    step("__calls.length = 0; __click('bus:a2'); __esc();", "esc1")
    step("__esc();", "esc2")
    # Bar: a click in substation A's frame, outside any frame, on a bar.
    step("__calls.length = 0; setEditMode('add_bus');"
         "var f = __frameA(); __bg(f.x + 4, f.y + f.h - 4);", "bar_frame")
    step("__calls.length = 0; var f = __frameA();"
         "window.__outside = _frameAt(f.x - 6, f.y + f.h / 2);"
         "__bg(f.x - 6, f.y + f.h / 2);", "bar_outside")
    step("__calls.length = 0; __click('bus:b1');", "bar_on_bar")
    # Edges select their element as the Studio names it.
    step("setEditMode('select'); __calls.length = 0;"
         "__click('transformer:0'); __click('line:L1');", "edge_select")
    # Move end.
    step("__calls.length = 0; __ctx('transformer:0');", "edge_menu")
    step("__itemEnd(0);", "end_moving")
    step("__click('bus:a2');", "end_other")
    step("__click('bus:a4');", "end_moved")
    step("__calls.length = 0; __ctx('generator:g2');", "unit_menu")
    step("document.dispatchEvent(new MouseEvent('mousedown', {bubbles: true}));"
         "__calls.length = 0; __ctx('line:L1');", "line_menu")
    step("__itemEnd(0);", "line_end_moving")
    step("__click('bus:a5');", "line_end_moved")
    # Line: a bar, then a bar of another substation at its level.
    step("__calls.length = 0; setEditMode('add_line'); __click('bus:a1');", "line1")
    step("__click('bus:a5');", "line_same_site")
    step("__click('bus:a2');", "line_no_target")
    step("__click('bus:b1');", "line_restart")
    step("__click('bus:a1');", "line_done")
    step("__calls.length = 0; __esc();", "line_off")
    # A new substation is brought into view at the same zoom.
    step("setEditMode('select'); var bl = busLayout['bus_b1'];"
         "var cx = bl.x + bl.w / 2, cy = bl.y + bl.h / 2;"
         "svg.call(zoomBehavior.transform,"
         "  d3.zoomIdentity.translate(-400 - 2 * cx, -400 - 2 * cy).scale(2));"
         "window.__pre = d3.zoomTransform(svg.node()).apply([cx, cy]);"
         "revealElement('bus', 'b1');"
         "var t = d3.zoomTransform(svg.node());"
         "window.__rev = {k: t.k, pre: __pre, p: t.apply([cx, cy]),"
         "  w: svg.node().clientWidth, h: svg.node().clientHeight, sel: selectedKey};"
         "fitView(false);", "reveal")
    # A new bar renames substation A: the open view follows it.
    step("document.dispatchEvent(new MouseEvent('mousedown', {bubbles: true}));"
         "openSite(_groupKey(currentData.nodeGroups.filter(function(g) {"
         "  return g.busIds.indexOf('bus_a1') >= 0; })[0]));", "before")
    # Inside an open substation, a click outside it makes no new one.
    step("setEditMode('add_bus'); __calls.length = 0; __bg(-5000, -5000);"
         "setEditMode('select');", "site_outside")
    step("updateGraph(" + json.dumps(data2) + ");", "after", ms=400)

    def nxt():
        if steps:
            steps.pop(0)()
        else:
            js("JSON.stringify([window.__outside, window.__rev])",
               lambda r: (out.__setitem__("outside_frame", json.loads(r)[0]),
                          out.__setitem__("revealed", json.loads(r)[1]),
                          print("RESULT " + json.dumps(out)), app.quit()))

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


def test_bars_know_their_current_type(result):
    r = result["link1"]
    assert dict(zip(r["bars"], r["types"])) == {
        "bus_a1": "AC", "bus_a2": "AC", "bus_a3": "DC", "bus_a4": "AC", "bus_a5": "AC",
        "bus_b1": "AC"}


def test_transformer_first_bar_highlights_the_ac_bars_of_its_substation(result):
    r = result["link1"]
    assert r["calls"] == [] and r["linking"]
    assert r["sources"] == ["bus:a1"]
    assert r["targets"] == ["bus:a2", "bus:a4", "bus:a5"]   # not the DC bar, not B
    assert r["hint"].startswith("Click the other bus")


def test_a_bar_alone_in_its_substation_has_no_other_end(result):
    r = result["link_other_site"]
    assert r["sources"] == ["bus:b1"] and r["targets"] == []
    assert r["hint"].startswith("No other bus of this substation")
    r = result["link_restart"]
    assert r["sources"] == ["bus:a2"] and r["targets"] == ["bus:a1", "bus:a4", "bus:a5"]


def test_the_second_bar_asks_for_the_transformer(result):
    r = result["linked"]
    assert r["calls"] == [["connect", "add_transformer", "a2", "a1"]]
    assert not r["linking"] and r["targets"] == [] and r["sources"] == []
    assert r["hint"].startswith("Click a bus, then another bus of the same substation")


def test_acdc_converter_takes_the_dc_bar(result):
    assert result["acdc"]["targets"] == ["bus:a3"]
    assert result["acdc_done"]["calls"] == [["connect", "add_acdc_converter", "a1", "a3"]]


def test_escape_ends_the_link_then_the_mode(result):
    r = result["esc1"]
    assert r["calls"] == [] and not r["linking"] and r["targets"] == []
    assert result["esc2"]["calls"] == [["reset"]]


def test_bar_mode_adds_to_the_substation_clicked(result):
    (call,) = result["bar_frame"]["calls"]
    assert call[0] == "add_bar" and call[1] in {"a1", "a2", "a3", "a4", "a5"}
    assert result["outside_frame"] is None
    assert result["bar_on_bar"]["calls"] == [["add_bar", "b1"]]


def test_bar_mode_outside_the_substations_asks_for_a_new_one(result):
    assert result["bar_outside"]["calls"] == [["new_site"]]
    assert result["site_outside"]["calls"] == []       # not from an open substation


def test_a_new_substation_is_brought_into_view_at_the_same_zoom(result):
    r = result["revealed"]
    assert r["pre"][0] < 0 and r["pre"][1] < 0           # it was out of view
    assert r["k"] == 2
    assert 0 <= r["p"][0] <= r["w"] and 0 <= r["p"][1] <= r["h"]
    assert r["sel"] == "bus:b1"


def test_edges_select_their_element(result):
    assert result["edge_select"]["calls"] == [
        ["select", "transformer", "0"], ["select", "line", "L1"]]


def test_branch_menu_offers_moving_each_end(result):
    r = result["edge_menu"]
    assert r["menu"] == "block" and not r["moveShown"]
    assert r["ends"] == [
        {"shown": True, "text": "Move end «A 220»", "disabled": False},
        {"shown": True, "text": "Move end «A 110»", "disabled": False},
    ]


def test_moving_an_end_takes_only_a_suitable_bar_of_its_substation(result):
    r = result["end_moving"]
    assert r["moving"] and r["targets"] == ["bus:a4", "bus:a5"]   # not the other end, not DC
    assert r["hint"].startswith("Click the new bus for this end")
    assert result["end_other"]["calls"] == [] and result["end_other"]["moving"]
    r = result["end_moved"]
    assert r["calls"] == [["end", "transformer", "0", "a1", "a4"]] and not r["moving"]


def test_units_have_no_end_items(result):
    r = result["unit_menu"]
    assert r["menu"] == "block" and r["moveShown"]
    assert not any(e["shown"] for e in r["ends"])


def test_a_line_end_moves_to_a_bar_of_its_substation_at_the_other_ends_level(result):
    r = result["line_menu"]
    assert r["menu"] == "block" and not r["moveShown"]
    assert r["ends"] == [
        {"shown": True, "text": "Move end «A 220»", "disabled": False},
        {"shown": True, "text": "Move end «B 220»", "disabled": True},   # alone in B
    ]
    r = result["line_end_moving"]
    assert r["moving"] and r["targets"] == ["bus:a5"]    # 220 kV, not 110/66/DC
    assert result["line_end_moved"]["calls"] == [["end", "line", "L1", "a1", "a5"]]


def test_line_mode_highlights_the_other_substations_bars_at_its_level(result):
    r = result["line1"]
    assert r["calls"] == [] and r["sources"] == ["bus:a1"]
    assert r["targets"] == ["bus:b1"]                     # not A's own 220 kV bar
    assert r["hint"].startswith("Click the other bus")
    r = result["line_same_site"]                          # a5: starts again from it
    assert r["calls"] == [] and r["sources"] == ["bus:a5"] and r["targets"] == ["bus:b1"]
    r = result["line_restart"]
    assert r["sources"] == ["bus:b1"] and r["targets"] == ["bus:a1", "bus:a5"]
    assert result["line_done"]["calls"] == [["connect", "add_line", "b1", "a1"]]
    r = result["line_no_target"]
    assert r["sources"] == ["bus:a2"] and r["targets"] == []
    assert r["hint"].startswith("No bus of another substation shown has this voltage")
    assert result["line_off"]["calls"] == [["reset"]]


def test_the_open_substation_follows_a_new_bar(result):
    before, after = result["before"], result["after"]
    assert before["site"] and after["site"] == before["site"]
    assert after["siteKey"] != before["siteKey"]       # renamed by the new bar
    assert "bus_a0" in after["bars"]
