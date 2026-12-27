"""The country choice of the Grid Builder's region step.

It takes the region and the waters of ``esfex grid fetch --country``; a drawn
or imported polygon stays exact.
"""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6.QtWidgets")
gpd = pytest.importorskip("geopandas")

from PySide6.QtCore import QObject, Qt, QThread, Signal  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402
from shapely.geometry import MultiPolygon, box  # noqa: E402

from esfex.api import grid as api  # noqa: E402
from esfex.visualization.i18n import init_i18n  # noqa: E402
from esfex.visualization.workflows import grid_mapping_fetchers as fetchers  # noqa: E402
from esfex.visualization.workflows import grid_mapping_geofabrik as geofabrik  # noqa: E402
from esfex.visualization.workflows._domain_definition import (  # noqa: E402
    DomainDefinitionWidget,
)
from esfex.visualization.workflows.geo_domain import CountryArea  # noqa: E402

_DRAWN = [[5.0, 50.0], [6.0, 50.0], [5.5, 51.0], [5.0, 50.0]]  # (lng, lat)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def world(monkeypatch):
    """Two countries side by side: Testland has an island."""
    gdf = gpd.GeoDataFrame({
        "ISO_A3": ["XTL", "XNX"], "ADM0_A3": ["XTL", "XNX"], "ISO_A2": ["XT", "XN"],
        "NAME": ["Testland", "Next"], "NAME_EN": ["Testland", "Next"],
        "NAME_ES": ["Pruebalandia", "Ásteria"],
        "geometry": [MultiPolygon([box(10, 1, 11, 2), box(10, 2.5, 10.2, 2.7)]),
                     box(11, 1, 12, 2)]}, crs="EPSG:4326")
    calls = SimpleNamespace(n=0, gui=[], error=None, hold=None)

    def read(data_dir=None):
        calls.n += 1
        calls.gui.append(QThread.currentThread() is QApplication.instance().thread())
        if calls.hold is not None:
            calls.hold.wait(10)
        if calls.error:
            raise OSError(calls.error)
        return gdf
    monkeypatch.setattr(api, "_natural_earth_countries", read)
    return calls


class _Bridge(QObject):
    domainPolygonDrawn = Signal(str)  # noqa: N815
    modeReset = Signal()  # noqa: N815
    elementPlaced = Signal(str, float, float)  # noqa: N815


class _Map(QObject):
    def __init__(self):
        super().__init__()
        self.bridge, self.shown, self.assets = _Bridge(), None, {}

    def enable_domain_polygon_draw(self):
        pass

    def show_domain_polygon(self, coords):
        self.shown = coords

    def add_geo_asset(self, asset_id, geojson, *_):
        self.assets[asset_id] = json.loads(geojson)

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *a, **k: None


def _until(cond, ms=5000):
    for _ in range(ms // 10):
        if cond():
            return
        QTest.qWait(10)
    raise AssertionError("timed out")


def _idle(ctl):
    _until(lambda: not ctl._workers and not ctl._loading and not ctl._listing)


def _widget(assets=None):
    return DomainDefinitionWidget(_Map(), lambda: assets or {}, countries=True)


def _choose(w, text):
    ctl = w._country_ctl
    ctl._combo.needed.emit()
    _idle(ctl)
    ctl._combo.setEditText(text)
    assert ctl._btn.isEnabled()
    ctl._btn.click()
    _idle(ctl)


def _draw(w):
    w._map_widget.bridge.domainPolygonDrawn.emit(
        json.dumps({"geometry": {"coordinates": [_DRAWN]}}))


def test_only_the_grid_builder_offers_countries(app):
    assert DomainDefinitionWidget(_Map())._country_ctl is None


def test_the_list_is_read_in_a_thread_when_first_used(app, world):
    init_i18n("es")
    w = _widget()
    w.show()
    QTest.qWait(30)
    combo = w._country_ctl._combo
    assert world.n == 0 and combo.count() == 0
    combo.needed.emit()
    _idle(w._country_ctl)
    # In the language of the Studio and in its order, accents aside
    assert [combo.itemText(i) for i in range(2)] == ["Ásteria (XNX)", "Pruebalandia (XTL)"]
    assert world.gui == [False]
    combo.needed.emit()
    assert world.n == 1
    # A search finds any part of the name or the code
    combo.completer().setCompletionPrefix("landia")
    assert combo.completer().currentCompletion() == "Pruebalandia (XTL)"
    assert not w._country_ctl._btn.isEnabled()


@pytest.mark.parametrize("text", ["Testland (XTL)", "testland", "xtl"])
def test_a_country_is_the_region_of_the_cli_with_its_waters(app, world, text):
    w = _widget()
    changed = []
    w.domainChanged.connect(lambda: changed.append(1))
    _choose(w, text)
    region = api.region_from_country("XTL")
    assert w.get_polygon() == region.rings == w._map_widget.shown
    assert w.get_bounds() == region.bounds and changed == [1]
    assert isinstance(w.get_area(), CountryArea)
    assert w.get_area().bounds == region.area.bounds
    assert w._status.text().startswith("Testland (XTL), with its waters")
    assert not any(world.gui[:-1])     # the last read is this test's own


def test_a_polygon_after_a_country_is_exact(app, world):
    w = _widget()
    _choose(w, "XTL")
    _draw(w)
    assert w.get_area() is None and w.get_polygon()[0] == (50.0, 5.0)


def test_a_polygon_drawn_while_a_country_loads_wins(app, world):
    w = _widget()
    ctl = w._country_ctl
    ctl._combo.needed.emit()
    _idle(ctl)
    world.hold = threading.Event()
    ctl._combo.setEditText("XTL")
    ctl._btn.click()
    assert not ctl._btn.isEnabled()
    _draw(w)
    world.hold.set()
    _until(lambda: not ctl._workers)
    assert w.get_area() is None and w.get_polygon()[0] == (50.0, 5.0)


def test_offline_the_domain_stays_and_the_next_use_tries_again(app, world):
    w = _widget()
    _draw(w)
    ctl = w._country_ctl
    world.error = "no network"
    ctl._combo.needed.emit()
    _idle(ctl)
    assert "no network" in ctl._note.text() and not ctl._note.isHidden()
    assert w.is_defined()
    world.error = None
    _choose(w, "XTL")
    assert w.get_area() is not None and ctl._note.isHidden()


def _kept_region():
    """The region `grid fetch --country` keeps, after a save and a load."""
    import yaml
    gj = yaml.safe_load(yaml.safe_dump(api.region_from_country("XTL").to_geojson()))
    return SimpleNamespace(name="Testland", geojson_data=gj)


def test_the_country_kept_in_a_project_is_chosen_again(app, world):
    w = _widget({"grid_region_S": _kept_region()})
    w.refresh_assets()
    w._geo_ctl._btn.click()
    _idle(w._country_ctl)
    assert w.get_area() is not None and len(w.get_polygon()) == 2


def test_an_outline_changed_since_is_a_polygon(app, world):
    asset = _kept_region()
    asset.geojson_data["features"][0]["geometry"]["coordinates"][0][0][1][0] -= 0.1
    w = _widget({"grid_region_S": asset})
    w.refresh_assets()
    w._geo_ctl._btn.click()
    _idle(w._country_ctl)
    assert w.is_defined() and w.get_area() is None


def test_a_kept_country_is_its_outline_offline(app, world):
    asset = _kept_region()
    world.error = "no network"
    w = _widget({"grid_region_S": asset})
    w.refresh_assets()
    w._geo_ctl._btn.click()
    _idle(w._country_ctl)
    assert w.is_defined() and w.get_area() is None
    assert "no network" in w._country_ctl._note.text()


# ── The step and the wizard ──


def _wizard(map_widget=None):
    from esfex.visualization.data.gui_model import GuiModel
    from esfex.visualization.workflows.grid_mapping_wizard import GridMappingWizard
    return GridMappingWizard(map_widget, GuiModel())


def _sources(monkeypatch):
    """Fetchers that give fixed plants and note what they are asked for."""
    asked = {}

    def plant(src, name, lat, lng):
        return fetchers.GridFeature(source=src, feature_type="generator", name=name,
                                    latitude=lat, longitude=lng, capacity_mw=100.0,
                                    fuel="Coal")

    def source(name, feats):
        class Source(QThread):
            progress = Signal(int, str)
            finished = Signal(list)
            error = Signal(str)

            def __init__(self, bounds, **k):
                super().__init__()
                asked[name] = (bounds, k.get("polygon"), k.get("area"))

            def _fetch(self):
                return list(feats)

            def run(self):
                self.finished.emit(self._fetch())
        return Source

    monkeypatch.setattr(geofabrik, "make_osm_fetcher", source("osm", [
        plant("osm", "Inland", 1.5, 10.5), plant("osm", "Quay", 1.5, 9.97),
        plant("osm", "Next door", 1.5, 11.01)]))
    monkeypatch.setattr(fetchers, "WRIGridFetcher", source("wri", []))
    monkeypatch.setattr(fetchers, "GEMGridFetcher", source("gem", [
        plant("gem", "Offshore", 1.5, 9.0), plant("gem", "Their quay", 1.5, 12.02)]))
    return asked


def _fetch(step):
    done = []
    step.fetchFinished.connect(lambda: done.append(1))
    step._btn_fetch.click()
    _until(lambda: done)
    return {f.name for f in step.get_features()}


def test_the_step_fetches_what_the_cli_fetches(app, world, monkeypatch, tmp_path):
    asked = _sources(monkeypatch)
    proj = api.open_project(tmp_path / "p", create=True)
    api.fetch(proj, "S", api.region_from_country("XTL"))
    of_cli = {f.name for f in api.load_features(proj.features_path("S"))}
    cli_asked = {k: (b, p) for k, (b, p, _a) in asked.items()}

    wiz = _wizard()
    step = wiz._step_source_fetch
    _choose(step._domain, "XTL")
    assert _fetch(step) == of_cli == {"Inland", "Quay", "Offshore"}
    assert {k: (b, p) for k, (b, p, _a) in asked.items()} == cli_asked
    assert asked["osm"][2] is step._domain.get_area()

    # The choice is still there after going on and back
    wiz._go_next()
    assert wiz._current_step == 1
    wiz._go_back()
    assert step._domain.get_area() is not None
    assert _fetch(step) == of_cli

    # A polygon of the same outline is exact
    step._domain._set_domain(step.get_polygon(), source="Asset")
    assert _fetch(step) == {"Inland"}
    assert asked["osm"][2] is None and asked["gem"][0] == step.get_bounds()
    wiz.reject()


def test_nodes_are_placed_by_hand_in_a_country_of_islands(app, world):
    """One node added by row, and its territory: both took a single ring."""
    wiz = _wizard(_Map())
    _choose(wiz._step_source_fetch._domain, "XTL")
    step = wiz._step_build
    step.set_inputs([], wiz._step_source_fetch.get_config(),
                    wiz._step_source_fetch.get_bounds(),
                    wiz._step_source_fetch.get_polygon())
    step._chk_auto_nodes.setChecked(False)
    n = len(step._model.state.nodes)
    step._add_node_by_row()
    node = step._model.state.nodes[n]
    assert 1 <= node.centroid_lat <= 2 and 10 <= node.centroid_lng <= 11
    assert wiz._map_widget.assets["voronoi_cells"]["features"]
    wiz.reject()


def test_enter_in_the_box_presses_no_other_button(app, world):
    wiz = _wizard(_Map())
    wiz.show()
    domain = wiz._step_source_fetch._domain
    ctl = domain._country_ctl
    ctl._combo.needed.emit()
    _idle(ctl)
    ctl._combo.setEditText("Test")
    QTest.keyClick(ctl._combo.lineEdit(), Qt.Key.Key_Return)
    assert not domain._awaiting and not ctl._loading and wiz.isVisible()
    ctl._combo.setEditText("testland")
    QTest.keyClick(ctl._combo.lineEdit(), Qt.Key.Key_Return)
    _idle(ctl)
    assert domain.get_area() is not None and not domain._awaiting
    wiz.reject()


def test_closing_the_wizard_stops_the_thread(app, world):
    wiz = _wizard(_Map())
    ctl = wiz._step_source_fetch._domain._country_ctl
    world.hold = threading.Event()
    ctl._combo.needed.emit()
    worker = ctl._workers[0]
    threading.Timer(0.2, world.hold.set).start()
    wiz.reject()
    assert worker.isFinished() and not ctl._workers
