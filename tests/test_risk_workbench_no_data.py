"""A hazard without data in the Risk & Resilience Workbench is said to the
user and drawn as missing: it is never a hazard of zero intensity."""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from esfex.models.hazard_assessment import HazardIntensityMap  # noqa: E402


def _map(hazard, node_intensities):
    return HazardIntensityMap(
        hazard_type=hazard, source="test", intensity_measure="x", units="u",
        return_periods=[100], node_intensities=node_intensities)


@pytest.fixture
def warnings_shown(monkeypatch):
    from esfex.visualization.workflows import risk_panels

    shown: list[tuple[str, str]] = []
    monkeypatch.setattr(risk_panels.QMessageBox, "warning", staticmethod(
        lambda parent, title, text, *a, **k: shown.append((title, text))))
    return shown


def test_assessment_names_the_hazards_without_data(qapp, warnings_shown, monkeypatch):
    """The assessment's own fetch says which hazards gave no data, with the
    error of each, and then runs without them."""
    from esfex.visualization.workflows.risk_panels import RiskDashboardPanel
    from esfex.visualization.workflows.risk_wizard import RiskWorkbenchState

    panel = RiskDashboardPanel()
    try:
        panel.set_state(RiskWorkbenchState())
        ran: list[int] = []
        monkeypatch.setattr(panel, "_execute_assessment",
                            lambda: ran.append(len(warnings_shown)))
        panel._autofetch_queue = []
        panel._autofetch_failed = {}
        panel._autofetch_done = 0
        panel._autofetch_current = "wildfire"

        panel._on_autofetch_error("wildfire (gfed5): no data for 2 of 2 locations")

        assert len(warnings_shown) == 1
        title, text = warnings_shown[0]
        assert "Wildfire" in text
        assert "wildfire (gfed5): no data for 2 of 2 locations" in text
        assert ran == [1]  # the assessment ran, after the warning
    finally:
        panel.deleteLater()


def test_assessment_with_all_the_data_warns_of_nothing(qapp, warnings_shown, monkeypatch):
    from esfex.visualization.workflows.risk_panels import RiskDashboardPanel
    from esfex.visualization.workflows.risk_wizard import RiskWorkbenchState

    panel = RiskDashboardPanel()
    try:
        panel.set_state(RiskWorkbenchState())
        ran: list[bool] = []
        monkeypatch.setattr(panel, "_execute_assessment", lambda: ran.append(True))
        panel._autofetch_queue = []
        panel._autofetch_failed = {}
        panel._autofetch_done = 0
        panel._on_autofetch_done(_map("flood", {0: {100: 0.2}}))
        assert warnings_shown == [] and ran == [True]
    finally:
        panel.deleteLater()


def test_hazard_data_panel_counts_what_was_fetched(qapp, warnings_shown):
    """The status counts the hazards that gave data, the table says for how
    many locations, and the hazards without data are named."""
    from esfex.visualization.workflows.risk_panels import HazardDataPanel
    from esfex.visualization.workflows.risk_wizard import RiskWorkbenchState

    panel = HazardDataPanel()
    try:
        state = RiskWorkbenchState()
        state.node_coordinates = [(20.0, -76.0), (21.0, -77.0), (22.0, -78.0)]
        panel.set_state(state)
        panel._fetch_queue = []
        panel._fetch_total = 2
        panel._fetch_done_count = 0
        panel._fetch_failed = {}
        panel._fetch_current = "tsunami"

        # one hazard answers for two of the three locations, the other fails
        state.hazard_maps = [_map("flood", {0: {100: 0.2}, 2: {100: 0.0}})]
        panel._refresh_results_table()
        assert panel._results_table.item(0, 3).text() == "2 / 3"

        panel._fetch_done_count = 1
        panel._on_batch_error("HTTP Error 503: Service Unavailable")

        assert "1/2" in panel._lbl_status.text()
        assert len(warnings_shown) == 1
        assert "Tsunami" in warnings_shown[0][1]
        assert "HTTP Error 503" in warnings_shown[0][1]
    finally:
        panel.deleteLater()


def test_heatmap_draws_a_missing_value_as_a_dash(qapp):
    """NaN is 'no data': the cell is left empty and marked, the column's
    colour scale comes from the values that exist."""
    from esfex.visualization.workflows.risk_charts import HazardScreeningChart

    chart = HazardScreeningChart()
    try:
        nan = float("nan")
        chart.update_chart(
            ["Node 0", "Node 1"],
            {"Flood (m)": [0.2, nan], "Wildfire (1/yr)": [nan, nan]},
            normalize_columns=True)
        ax = chart.fig.axes[0]
        assert [t.get_text() for t in ax.texts] == ["0.2", "–", "–", "–"]
        shown = ax.images[0].get_array()
        assert shown[0, 0] == 1.0
        assert bool(shown.mask[1, 0]) and bool(shown.mask[0, 1])

        # the plain (not normalised) drawing takes missing values too
        chart.update_chart(["Node 0", "Node 1"], {"Flood (m)": [0.2, nan]})
        assert [t.get_text() for t in chart.fig.axes[0].texts] == ["0.2", "–"]
    finally:
        chart.deleteLater()
