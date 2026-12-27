"""The Workbench's choices of hazard sources: the user's rasters, the GEM
licence and the climate of the Aqueduct maps reach the fetchers."""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")


@pytest.fixture
def state():
    from esfex.visualization.workflows.risk_wizard import RiskWorkbenchState

    return RiskWorkbenchState()


def test_volcanic_is_fetched_only_with_ash_rasters(state):
    from esfex.visualization.workflows.risk_panels import _fetched_by_default

    assert "volcanic" not in _fetched_by_default(state)
    assert "earthquake" in _fetched_by_default(state)
    state.ash_rasters = {100: "ash.tif"}
    assert "volcanic" in _fetched_by_default(state)


def test_fetcher_and_arguments_of_each_hazard(state):
    from esfex.models import hazard_assessment as ha
    from esfex.visualization.workflows.risk_panels import _fetcher_and_kwargs

    fetcher, kwargs = _fetcher_and_kwargs(state, "earthquake")
    assert isinstance(fetcher, ha.SeismicFetcher) and fetcher._active_source == "gem"
    assert kwargs == {"accept_licence": False}

    state.pga_rasters = {475: "pga.tif"}
    fetcher, kwargs = _fetcher_and_kwargs(state, "earthquake")
    assert fetcher._active_source == "user_raster"
    assert kwargs == {"pga_rasters": {475: "pga.tif"}}

    assert _fetcher_and_kwargs(state, "flood")[1] == {}
    state.hazard_ssp, state.hazard_year = "SSP5-8.5", 2080
    assert _fetcher_and_kwargs(state, "flood")[1] == {"ssp": "SSP5-8.5", "year": 2080}
    fetcher, kwargs = _fetcher_and_kwargs(state, "sea_level_rise")
    assert isinstance(fetcher, ha.SeaLevelFetcher) and kwargs["ssp"] == "SSP5-8.5"
    assert _fetcher_and_kwargs(state, "cyclone")[1] == {}

    state.ash_rasters = {100: "ash.tif"}
    assert _fetcher_and_kwargs(state, "volcanic")[1] == {"ash_rasters": {100: "ash.tif"}}


def test_return_period_from_the_file_name():
    from esfex.visualization.workflows.risk_panels import _guess_return_period

    assert _guess_return_period("/data/pga_rp2475.tif", 475) == 2475
    assert _guess_return_period("/data/v2_ash_100yr.tif", 50) == 100
    assert _guess_return_period("/data/pga.tif", 475) == 475


def test_the_gem_licence_is_asked_once(qapp, state, monkeypatch):
    from esfex.models import hazard_assessment as ha
    from esfex.visualization.workflows import risk_panels

    monkeypatch.setattr(ha.SeismicFetcher, "licence_needed", lambda self: True)
    answers = [risk_panels.QMessageBox.StandardButton.No,
               risk_panels.QMessageBox.StandardButton.Yes]
    asked = []

    def question(parent, title, text, *a, **k):
        asked.append(text)
        return answers.pop(0)

    monkeypatch.setattr(risk_panels.QMessageBox, "question", staticmethod(question))

    assert risk_panels._confirm_gem_licence(None, state, ["cyclone"])
    assert asked == []
    assert not risk_panels._confirm_gem_licence(None, state, ["earthquake"])
    assert not state.gem_licence_accepted
    assert risk_panels._confirm_gem_licence(None, state, ["earthquake"])
    assert state.gem_licence_accepted
    assert "CC BY-NC-SA 4.0" in asked[0]
    # accepted: not asked again
    assert risk_panels._confirm_gem_licence(None, state, ["earthquake"])
    assert len(asked) == 2


def test_own_pga_rasters_need_no_licence(qapp, state, monkeypatch):
    from esfex.models import hazard_assessment as ha
    from esfex.visualization.workflows import risk_panels

    monkeypatch.setattr(ha.SeismicFetcher, "licence_needed", lambda self: True)
    monkeypatch.setattr(risk_panels.QMessageBox, "question", staticmethod(
        lambda *a, **k: pytest.fail("asked")))
    state.pga_rasters = {475: "pga.tif"}
    assert risk_panels._confirm_gem_licence(None, state, ["earthquake"])


def test_hazard_data_panel_defaults_and_rasters(qapp, state, monkeypatch):
    from esfex.models.hazard_assessment import DEFAULT_RETURN_PERIODS
    from esfex.visualization.workflows import risk_panels

    panel = risk_panels.HazardDataPanel()
    try:
        panel.set_state(state)
        assert not panel._hazard_checks["volcanic"].isChecked()
        assert panel._get_selected_return_periods() == DEFAULT_RETURN_PERIODS
        assert panel._combo_hazard_ssp.currentData() == ""
        assert not panel._combo_hazard_year.isEnabled()
        panel._combo_hazard_ssp.setCurrentIndex(2)
        assert panel._combo_hazard_year.isEnabled()

        monkeypatch.setattr(risk_panels.QFileDialog, "getOpenFileNames", staticmethod(
            lambda *a, **k: (["/data/ash_100.tif", "/data/ash_1000.tif"], "")))
        monkeypatch.setattr(risk_panels.QInputDialog, "getInt", staticmethod(
            lambda parent, title, text, value, *a, **k: (value, True)))
        panel._choose_rasters("ash_rasters", 100)
        assert state.ash_rasters == {100: "/data/ash_100.tif", 1000: "/data/ash_1000.tif"}
        assert panel._hazard_checks["volcanic"].isChecked()
        assert "100, 1000" in panel._lbl_rasters.text()

        panel._clear_rasters()
        assert state.ash_rasters == {} and state.pga_rasters == {}
        assert not panel._hazard_checks["volcanic"].isChecked()
    finally:
        panel.deleteLater()


def test_a_declined_licence_leaves_the_earthquake_out(qapp, state, monkeypatch):
    from esfex.visualization.workflows import risk_panels

    warned = []
    monkeypatch.setattr(risk_panels, "_confirm_gem_licence", lambda *a: False)
    monkeypatch.setattr(risk_panels, "_warn_hazards_without_data",
                        lambda parent, failed: warned.append(dict(failed)))
    panel = risk_panels.HazardDataPanel()
    try:
        state.node_coordinates = [(0.0, 0.0)]
        panel.set_state(state)
        for haz, cb in panel._hazard_checks.items():
            cb.setChecked(haz == "earthquake")
        panel._run_fetch()
        assert list(warned[0]) == ["earthquake"]

        started = []
        monkeypatch.setattr(panel, "_fetch_next", lambda: started.append(
            list(panel._fetch_queue)))
        panel._hazard_checks["cyclone"].setChecked(True)
        panel._run_fetch()
        assert started == [["cyclone"]]
        assert list(panel._fetch_skipped) == ["earthquake"]
    finally:
        panel.deleteLater()
