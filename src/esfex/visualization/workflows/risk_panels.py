# -*- coding: utf-8 -*-
"""Analytical panels for the Risk & Resilience workbench.

Seven independent panels, each a QWidget that receives a shared
``RiskWorkbenchState`` and can be visited in any order.

Panels:
  1. SiteScreeningPanel    — node detection + ThinkHazard! screening
  2. HazardDataPanel       — unified hazard data acquisition (all types)
  3. FragilityLibraryPanel  — editable curve browser with live CDF preview
  4. RiskDashboardPanel     — composite risk: CVaR tuning, EAL, sensitivity
  5. ClimateDemandsPanel    — SSP pathways, demand HDD/CDD adjustment
  6. ScenarioTreePanel      — browse/edit scenario tree, probability management
  7. ExportApplyPanel       — summary dashboard, export (CSV/JSON/YAML), apply
"""

from __future__ import annotations

import csv
import io
import json
import logging
from typing import TYPE_CHECKING, Any

import numpy as np
from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from esfex.models.hazard_assessment import DEFAULT_RETURN_PERIODS
from esfex.visualization.i18n import tr
from esfex.visualization.workflows.risk_charts import (
    component_label,
    damage_state_label,
    hazard_label,
)

if TYPE_CHECKING:
    from esfex.visualization.workflows.risk_wizard import RiskWorkbenchState

logger = logging.getLogger(__name__)


# =====================================================================
# Theme-aware style helpers
# =====================================================================


def _action_btn_style() -> str:
    from esfex.visualization.theme import current_theme
    c = current_theme().colors
    return (
        f"background-color: {c.accent_primary}; color: white; "
        "font-weight: bold; padding: 6px 12px; border-radius: 3px;"
    )


def _success_btn_style() -> str:
    from esfex.visualization.theme import current_theme
    c = current_theme().colors
    return (
        f"background-color: {c.accent_secondary}; color: white; "
        "font-weight: bold; padding: 6px 12px; border-radius: 3px;"
    )


def _danger_btn_style() -> str:
    from esfex.visualization.theme import current_theme
    c = current_theme().colors
    return (
        f"background-color: {c.danger}; color: white; "
        "font-weight: bold; padding: 6px 12px; border-radius: 3px;"
    )


def _warning_btn_style() -> str:
    from esfex.visualization.theme import current_theme
    c = current_theme().colors
    return (
        f"background-color: {c.status_warning}; color: white; "
        "font-weight: bold; padding: 6px 12px; border-radius: 3px;"
    )


def _mono_text_style() -> str:
    from esfex.visualization.theme import current_theme
    t = current_theme().typography
    return f"font-family: {t.family_mono}; font-size: {t.size_code}pt;"


def _secondary_text_style() -> str:
    from esfex.visualization.theme import current_theme
    c = current_theme().colors
    t = current_theme().typography
    return f"color: {c.text_secondary}; font-size: {t.size_small}px;"


# Hazard types supported by the fetcher registry
_HAZARD_TYPES = [
    "earthquake", "cyclone", "flood", "tsunami",
    "wildfire", "volcanic", "sea_level_rise",
]

# Unit of each hazard's intensity measure (wildfire: annual burn probability)
_IM_UNITS = {
    "earthquake": "g", "cyclone": "m/s", "flood": "m",
    "tsunami": "m", "wildfire": "1/yr", "volcanic": "mm",
    "sea_level_rise": "m",
}

# Return periods offered (years), all asked by default
_RETURN_PERIODS = list(DEFAULT_RETURN_PERIODS)

# Climate of the flood and coastal flooding maps ("": historical baseline)
_HAZARD_SSPS = ["", "SSP1-2.6", "SSP2-4.5", "SSP3-7.0", "SSP5-8.5"]
_HAZARD_YEARS = [2030, 2050, 2080]


def _fetched_by_default(state) -> list[str]:
    """Hazards a fetch asks for unless the user picks: volcanic only with
    the user's ash rasters (without them it is not assessed)."""
    return [h for h in _HAZARD_TYPES
            if h != "volcanic" or getattr(state, "ash_rasters", None)]


def _fetcher_and_kwargs(state, hazard_type: str):
    """The fetcher of a hazard and the arguments of its fetch, from the
    Workbench's choices: the user's rasters, the GEM licence, the climate
    of the flood maps."""
    from esfex.models.hazard_assessment import create_fetcher

    if hazard_type == "earthquake" and state.pga_rasters:
        return (create_fetcher("earthquake", source="user_raster"),
                {"pga_rasters": dict(state.pga_rasters)})
    kwargs: dict[str, Any] = {}
    if hazard_type == "earthquake":
        kwargs["accept_licence"] = state.gem_licence_accepted
    elif hazard_type == "volcanic":
        kwargs["ash_rasters"] = dict(state.ash_rasters)
    elif hazard_type in ("flood", "sea_level_rise") and state.hazard_ssp:
        kwargs.update(ssp=state.hazard_ssp, year=state.hazard_year)
    return create_fetcher(hazard_type, source=""), kwargs


def _confirm_gem_licence(parent, state, hazards) -> bool:
    """Before the first download of the GEM seismic hazard map, show its
    licence and ask the user to accept it. False when the user declines."""
    if ("earthquake" not in hazards or state.pga_rasters
            or state.gem_licence_accepted):
        return True
    from esfex.models.hazard_assessment import SeismicFetcher

    if not SeismicFetcher().licence_needed():
        return True
    reply = QMessageBox.question(
        parent, tr("risk_panels.gem_licence_title"),
        tr("risk_panels.gem_licence_msg"))
    if reply == QMessageBox.StandardButton.Yes:
        state.gem_licence_accepted = True
        return True
    return False


def _guess_return_period(path: str, default: int) -> int:
    """Return period read from a raster's file name (its last number), or
    ``default``."""
    import re
    from pathlib import Path

    numbers = [int(n) for n in re.findall(r"\d+", Path(path).stem)
               if 0 < int(n) <= 100000]
    return numbers[-1] if numbers else default


def _warn_hazards_without_data(parent, failed: dict[str, str]) -> None:
    """Tell the user which hazards no data could be fetched for, with the
    error of each. A hazard without data is not a hazard of zero intensity."""
    if not failed:
        return
    QMessageBox.warning(
        parent, tr("risk_panels.hazards_no_data_title"),
        tr("risk_panels.hazards_no_data_msg", hazards="\n".join(
            f"• {hazard_label(hazard)}: {msg}" for hazard, msg in failed.items())),
    )


def _node_label(idx) -> str:
    return tr("risk_panels.node_n", n=idx)


def _hazard_unit_label(hazard_type: str, unit: str) -> str:
    """Heatmap column label: hazard name with its IM unit."""
    return tr("risk_panels.hazard_with_unit", hazard=hazard_label(hazard_type),
              unit=unit)


def _colon(name: str) -> str:
    """Field label for a symbol or acronym (``"LOLP"`` → "LOLP:", French "LOLP :")."""
    return tr("risk_panels.label_colon", label=name)


def _report_line(label: str, value, indent: int = 2, width: int = 22) -> str:
    """One aligned ``label   value`` line of a plain-text report."""
    return " " * indent + f"{label:<{width}} {value}"


# RiskConfig combination methods and risk measures, in combo order
_METHODS = ("independent", "copula", "mcda")
_MEASURES = ("expected", "cvar", "minimax_regret")


def _method_label(method: str) -> str:
    """Display name of a risk.combination_method value."""
    return {
        "independent": tr("risk_panels.method_independent"),
        "copula": tr("risk_panels.method_copula"),
        "mcda": "MCDA",
    }.get(method, method)


def _measure_label(measure: str) -> str:
    """Display name of a risk.risk_measure value."""
    return {
        "expected": tr("risk_panels.measure_expected"),
        "cvar": "CVaR",
        "minimax_regret": tr("risk_panels.measure_minimax_regret"),
    }.get(measure, measure)


# Sensitivity-sweep parameter names (from the risk model) → translation keys
_SWEEP_PARAM_KEYS = {
    "Fragility \u03b2 (\u00d70.7 \u2013 \u00d71.3)": "risk_panels.sweep_fragility_beta",
    "Hazard IM (\u00d70.8 \u2013 \u00d71.2)": "risk_panels.sweep_hazard_im",
    "Combination Method": "risk_panels.sweep_combination_method",
}


def update_resilience_metrics(state):
    """Recompute the system metrics of the workbench state (RISK-22-24).

    The hazard scenarios against the hourly demand of the first year and
    the rated capacity of the elements; stored in
    ``state.resilience_metrics`` and returned (``None`` on failure).
    """
    from esfex.models.hazard_assessment import ResilienceAnalyzer

    demand = state.hourly_demand_mw
    try:
        metrics = ResilienceAnalyzer().compute_metrics(
            state.hazard_scenarios,
            demand if demand is not None else [],
            state.element_capacity_mw,
        )
    except Exception:
        logger.warning("Resilience metrics failed", exc_info=True)
        metrics = None
    state.resilience_metrics = metrics
    return metrics


def apply_technology_risk_coefficients(state, config, assessment) -> int:
    """Give each candidate technology of *config* one risk coefficient per node.

    For every system of the workbench state found in ``config.systems``,
    each technology and battery technology gets ``risk_coefficient`` =
    ``[ρ_0, …, ρ_{N-1}]`` in node order: ``1 − U`` of its component type
    (``technology_component_type``) at the node's centroid (RISK-17b),
    whether or not an element of that type sits there. A node without a
    centroid or without hazard data keeps 1.0. Returns the number of
    technologies written.
    """
    from esfex.visualization.workflows.risk_wizard import (
        technology_component_type,
    )

    def intensities_at(coord_idx):
        return {
            hmap.hazard_type: hmap.node_intensities[coord_idx]
            for hmap in state.hazard_maps
            if coord_idx is not None and coord_idx in hmap.node_intensities
        }

    written = 0
    for sys_name, nodes in (state.system_nodes or {}).items():
        sys_cfg = (getattr(config, "systems", None) or {}).get(sys_name)
        if sys_cfg is None or not nodes:
            continue
        n_nodes = max(li for li, _ in nodes) + 1
        at_node = [{} for _ in range(n_nodes)]
        for li, gi in nodes:
            at_node[li] = intensities_at(state.system_node_coord.get(gi))
        for techs in (sys_cfg.technologies or {}, sys_cfg.battery_technologies or {}):
            for tech in techs.values():
                component = technology_component_type(tech)
                tech.risk_coefficient = [
                    assessment.risk_coefficient_at(ims, component) if ims else 1.0
                    for ims in at_node
                ]
                written += 1
    return written


# =====================================================================
# Background Workers
# =====================================================================


class _HazardFetchWorker(QThread):
    """Run hazard fetching in a background thread."""

    progress = Signal(int, str)
    finished = Signal(object)  # HazardIntensityMap or None
    error = Signal(str)

    def __init__(self, fetcher, coordinates, return_periods, kwargs=None,
                 parent=None):
        super().__init__(parent)
        self._fetcher = fetcher
        self._coordinates = coordinates
        self._return_periods = return_periods
        self._kwargs = kwargs or {}

    def run(self):
        try:
            result = self._fetcher.fetch(
                self._coordinates,
                self._return_periods,
                on_progress=lambda pct, msg: self.progress.emit(pct, msg),
                **self._kwargs,
            )
            self.finished.emit(result)
        except Exception as e:
            logger.exception("Hazard fetch failed")
            self.error.emit(str(e))


class _RiskAssessmentWorker(QThread):
    """Run composite risk assessment in background."""

    finished = Signal(list)  # list[NodeRiskProfile]
    error = Signal(str)

    def __init__(self, assessment, hazard_maps, node_components,
                 component_values, node_coordinates=None, parent=None):
        super().__init__(parent)
        self._assessment = assessment
        self._hazard_maps = hazard_maps
        self._node_components = node_components
        self._component_values = component_values
        self._node_coordinates = node_coordinates

    def run(self):
        try:
            profiles = self._assessment.assess(
                self._hazard_maps,
                self._node_components,
                self._component_values,
                self._node_coordinates,
            )
            self.finished.emit(profiles)
        except Exception as e:
            logger.exception("Risk assessment failed")
            self.error.emit(str(e))


class _ScenarioWorker(QThread):
    """Generate hazard scenarios in background."""

    finished = Signal(list)  # list[dict]
    error = Signal(str)

    def __init__(self, generator, risk_profiles, generator_map,
                 battery_map, capacities=None, parent=None):
        super().__init__(parent)
        self._generator = generator
        self._risk_profiles = risk_profiles
        self._generator_map = generator_map
        self._battery_map = battery_map
        self._capacities = capacities

    def run(self):
        try:
            scenarios = self._generator.generate_hazard_scenarios(
                self._risk_profiles,
                self._generator_map,
                self._battery_map,
                self._capacities,
            )
            self.finished.emit(scenarios)
        except Exception as e:
            logger.exception("Scenario generation failed")
            self.error.emit(str(e))


# =====================================================================
# Hazard data panel (once the 'Site & Screening' step)
# =====================================================================


class SiteScreeningPanel(QWidget):
    """Node detection and ThinkHazard! rapid multi-hazard screening."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._state: RiskWorkbenchState | None = None
        self._worker: _HazardFetchWorker | None = None
        self._build_ui()

    def set_state(self, state: RiskWorkbenchState) -> None:
        self._state = state
        # Auto-refresh screening when hazard data changes
        state.hazard_data_changed.connect(self._on_hazard_data_changed)

    def _on_hazard_data_changed(self):
        """Auto-update screening view when hazard maps change."""
        if not self._state:
            return
        real_maps = [h for h in self._state.hazard_maps
                     if h.hazard_type != "screening"]
        if real_maps:
            self._update_screening_from_hazard_maps(real_maps)

    def _build_ui(self):
        layout = QVBoxLayout(self)

        layout.addWidget(QLabel(tr("risk_panels.site_intro")))

        # Node list
        grp_nodes = QGroupBox(tr("risk_panels.detected_nodes"))
        nl = QVBoxLayout(grp_nodes)
        self._node_list = QListWidget()
        nl.addWidget(self._node_list)
        layout.addWidget(grp_nodes)

        # Screening controls
        row = QHBoxLayout()
        self._btn_screen = QPushButton(tr("risk_panels.run_screening"))
        self._btn_screen.setStyleSheet(_action_btn_style())
        self._btn_screen.clicked.connect(self._run_screening)
        row.addWidget(self._btn_screen)

        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setVisible(False)
        row.addWidget(self._progress)
        row.addStretch()
        layout.addLayout(row)

        # Results chart
        from esfex.visualization.workflows.risk_charts import HazardScreeningChart
        self._chart = HazardScreeningChart()
        layout.addWidget(self._chart, 1)

    def on_enter(self):
        """Refresh node list from shared state."""
        self._node_list.clear()
        if not self._state:
            return
        for i, (lat, lon) in enumerate(self._state.node_coordinates):
            self._node_list.addItem(tr(
                "risk_panels.node_coords", n=i, lat=f"{lat:.4f}", lon=f"{lon:.4f}"))

    def _run_screening(self):
        """Derive screening view from existing hazard_maps in shared state.

        If no hazard data has been fetched yet, prompts the user to
        go to the Hazard Data tab first.  This ensures the screening
        view is always consistent with the data used in risk assessment.
        """
        if not self._state or not self._state.node_coordinates:
            QMessageBox.warning(self, tr("risk_panels.no_nodes_title"),
                                tr("risk_panels.no_nodes_load_system"))
            return

        # Use hazard maps already fetched (single source of truth)
        real_maps = [h for h in self._state.hazard_maps
                     if h.hazard_type != "screening"]
        if not real_maps:
            QMessageBox.information(
                self, tr("risk_panels.no_hazard_data_title"),
                tr("risk_panels.no_hazard_data_msg"),
            )
            return

        self._update_screening_from_hazard_maps(real_maps)

    def _update_screening_from_hazard_maps(
        self, hazard_maps: list,
    ):
        """Show real IM values from fetched hazard data.

        Displays the same raw intensity measures used by the risk
        assessment — no intermediate classification or scoring.
        Each column is normalized independently for color mapping
        since hazard types have different physical units.
        """
        n_nodes = len(self._state.node_coordinates)
        node_labels = [_node_label(i) for i in range(n_nodes)]

        hazard_levels: dict[str, list[float]] = {}
        for haz_type in _HAZARD_TYPES:
            hmap = next(
                (h for h in hazard_maps if h.hazard_type == haz_type), None
            )
            unit = _IM_UNITS.get(haz_type, "")
            label = _hazard_unit_label(haz_type, unit)
            values = []
            for idx in range(n_nodes):
                rp_ims = hmap.node_intensities.get(idx) if hmap else None
                # No data is an empty cell, not an intensity of zero
                values.append(max(rp_ims.values()) if rp_ims else float("nan"))
            hazard_levels[label] = values

        self._chart.update_chart(
            node_labels, hazard_levels,
            title=tr("risk_panels.him_max_rp"),
            normalize_columns=True,
            colorbar_label=tr("risk_panels.relative_intensity_per_type"),
        )

    def _on_worker_error(self, msg):
        self._progress.setVisible(False)
        self._btn_screen.setEnabled(True)
        QMessageBox.critical(self, tr("risk_panels.screening_error"), msg)


# =====================================================================
# Panel 2: Hazard Data Manager
# =====================================================================


class HazardDataPanel(QWidget):
    """Unified hazard data acquisition for all hazard types.

    Merges the previous separate seismic/cyclone/flood steps into a single
    panel with hazard type selector, source picker, return period config,
    results table, and chart sub-tabs.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._state: RiskWorkbenchState | None = None
        self._worker: _HazardFetchWorker | None = None
        self._build_ui()

    def set_state(self, state: RiskWorkbenchState) -> None:
        self._state = state
        self._show_rasters()

    def _show_rasters(self) -> None:
        """Say which return periods the user's rasters hold."""
        def periods(rasters):
            return (", ".join(str(rp) for rp in sorted(rasters))
                    if rasters else tr("risk_panels.rasters_none"))
        state = self._state
        self._lbl_rasters.setText(tr(
            "risk_panels.rasters_summary",
            pga=periods(state.pga_rasters if state else {}),
            ash=periods(state.ash_rasters if state else {})))

    def _choose_rasters(self, kind: str, default_rp: int) -> None:
        """Pick GeoTIFFs, one per return period, for ``kind``
        (``pga_rasters`` or ``ash_rasters``)."""
        if not self._state:
            return
        paths, _ = QFileDialog.getOpenFileNames(
            self, tr("risk_panels.choose_rasters_title"), "",
            tr("risk_panels.geotiff_filter"))
        if not paths:
            return
        rasters: dict[int, str] = {}
        for path in paths:
            from pathlib import Path
            rp, ok = QInputDialog.getInt(
                self, tr("risk_panels.raster_rp_title"),
                tr("risk_panels.raster_rp_msg", file=Path(path).name),
                _guess_return_period(path, default_rp), 1, 100000)
            if not ok:
                return
            rasters[rp] = path
        setattr(self._state, kind, rasters)
        if kind == "ash_rasters":
            self._hazard_checks["volcanic"].setChecked(True)
        self._show_rasters()

    def _clear_rasters(self) -> None:
        if not self._state:
            return
        self._state.pga_rasters = {}
        self._state.ash_rasters = {}
        self._hazard_checks["volcanic"].setChecked(False)
        self._show_rasters()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr("risk_panels.hazard_data_intro")))

        splitter = QSplitter(Qt.Orientation.Horizontal)

        # ── Left: Controls ──
        left = QWidget()
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 0, 0)

        # Hazard types (multi-select)
        grp_hazards = QGroupBox(tr("risk_panels.hazard_types"))
        haz_lay = QVBoxLayout(grp_hazards)
        self._hazard_checks: dict[str, QCheckBox] = {}
        for haz in _HAZARD_TYPES:
            cb = QCheckBox(hazard_label(haz))
            # volcanic needs the user's ash rasters
            cb.setChecked(haz != "volcanic")
            self._hazard_checks[haz] = cb
            haz_lay.addWidget(cb)
        sel_row = QHBoxLayout()
        btn_sel_all = QPushButton(tr("risk_panels.all"))
        btn_sel_all.clicked.connect(
            lambda: [cb.setChecked(True) for cb in self._hazard_checks.values()]
        )
        sel_row.addWidget(btn_sel_all)
        btn_clear = QPushButton(tr("risk_panels.clear"))
        btn_clear.clicked.connect(
            lambda: [cb.setChecked(False) for cb in self._hazard_checks.values()]
        )
        sel_row.addWidget(btn_clear)
        sel_row.addStretch()
        haz_lay.addLayout(sel_row)
        left_lay.addWidget(grp_hazards)

        # Return periods
        grp_rp = QGroupBox(tr("risk_panels.return_periods_years"))
        rp_lay = QVBoxLayout(grp_rp)
        self._rp_checks: dict[int, QCheckBox] = {}
        for rp in _RETURN_PERIODS:
            cb = QCheckBox(str(rp))
            cb.setChecked(True)
            self._rp_checks[rp] = cb
            rp_lay.addWidget(cb)
        left_lay.addWidget(grp_rp)

        # Climate of the flood and coastal flooding maps
        grp_climate = QGroupBox(tr("risk_panels.flood_climate"))
        climate_lay = QFormLayout(grp_climate)
        self._combo_hazard_ssp = QComboBox()
        for ssp in _HAZARD_SSPS:
            self._combo_hazard_ssp.addItem(
                ssp or tr("risk_panels.historical_baseline"), ssp)
        self._combo_hazard_year = QComboBox()
        for year in _HAZARD_YEARS:
            self._combo_hazard_year.addItem(str(year), year)
        self._combo_hazard_year.setCurrentIndex(_HAZARD_YEARS.index(2050))
        self._combo_hazard_ssp.currentIndexChanged.connect(
            lambda _i: self._combo_hazard_year.setEnabled(
                bool(self._combo_hazard_ssp.currentData())))
        self._combo_hazard_year.setEnabled(False)
        climate_lay.addRow(tr("risk_panels.climate_scenario"), self._combo_hazard_ssp)
        climate_lay.addRow(tr("risk_panels.climate_year"), self._combo_hazard_year)
        left_lay.addWidget(grp_climate)

        # The user's rasters: seismic PGA and volcanic ash, one per period
        grp_rasters = QGroupBox(tr("risk_panels.user_rasters"))
        rasters_lay = QVBoxLayout(grp_rasters)
        rasters_row = QHBoxLayout()
        btn_pga = QPushButton(tr("risk_panels.pga_rasters"))
        btn_pga.clicked.connect(lambda: self._choose_rasters("pga_rasters", 475))
        rasters_row.addWidget(btn_pga)
        btn_ash = QPushButton(tr("risk_panels.ash_rasters"))
        btn_ash.clicked.connect(lambda: self._choose_rasters("ash_rasters", 100))
        rasters_row.addWidget(btn_ash)
        btn_clear_rasters = QPushButton(tr("risk_panels.clear_rasters"))
        btn_clear_rasters.clicked.connect(self._clear_rasters)
        rasters_row.addWidget(btn_clear_rasters)
        rasters_lay.addLayout(rasters_row)
        self._lbl_rasters = QLabel("")
        self._lbl_rasters.setWordWrap(True)
        rasters_lay.addWidget(self._lbl_rasters)
        left_lay.addWidget(grp_rasters)

        # Fetch button + progress
        self._btn_fetch = QPushButton(tr("risk_panels.fetch_selected"))
        self._btn_fetch.setStyleSheet(_action_btn_style())
        self._btn_fetch.clicked.connect(self._run_fetch)
        left_lay.addWidget(self._btn_fetch)

        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setVisible(False)
        left_lay.addWidget(self._progress)

        self._lbl_status = QLabel("")
        left_lay.addWidget(self._lbl_status)

        # Results table
        grp_results = QGroupBox(tr("risk_panels.fetched_hazard_data"))
        res_lay = QVBoxLayout(grp_results)
        self._results_table = QTableWidget()
        self._results_table.setColumnCount(4)
        self._results_table.setHorizontalHeaderLabels([
            tr("risk_panels.col_hazard"), tr("risk_panels.col_source"),
            "IM", tr("risk_panels.col_nodes"),
        ])
        self._results_table.horizontalHeader().setStretchLastSection(True)
        res_lay.addWidget(self._results_table)
        left_lay.addWidget(grp_results, 1)

        splitter.addWidget(left)

        # ── Right: Charts ──
        self._chart_tabs = QTabWidget()

        from esfex.visualization.workflows.risk_charts import (
            IMExceedanceChart,
            HazardScreeningChart,
        )

        # Tab 1: IM Exceedance with hazard selector
        exc_widget = QWidget()
        exc_lay = QVBoxLayout(exc_widget)
        exc_lay.setContentsMargins(0, 0, 0, 0)
        self._combo_exc_hazard = QComboBox()
        self._combo_exc_hazard.addItem(tr("risk_panels.no_data_item"))
        self._combo_exc_hazard.currentIndexChanged.connect(
            self._on_exceedance_hazard_changed
        )
        exc_lay.addWidget(self._combo_exc_hazard)
        self._exceedance_chart = IMExceedanceChart()
        exc_lay.addWidget(self._exceedance_chart, 1)
        self._chart_tabs.addTab(exc_widget, tr("risk_panels.tab_im_exceedance"))

        # Tab 2: Node Comparison (all-hazard heatmap)
        self._node_chart = HazardScreeningChart()
        self._chart_tabs.addTab(self._node_chart, tr("risk_panels.tab_node_comparison"))

        splitter.addWidget(self._chart_tabs)
        splitter.setSizes([400, 600])
        layout.addWidget(splitter, 1)

    def on_enter(self):
        """Refresh results table and charts from shared state."""
        self._refresh_results_table()
        self._sync_exceedance_combo()
        self._update_node_comparison()

    def _get_selected_hazard_types(self) -> list[str]:
        """Return list of checked hazard types."""
        return [h for h, cb in self._hazard_checks.items() if cb.isChecked()]

    def _get_selected_return_periods(self) -> list[int]:
        return [rp for rp, cb in self._rp_checks.items() if cb.isChecked()]

    def _run_fetch(self):
        """Start batch fetch for all selected hazard types."""
        if not self._state or not self._state.node_coordinates:
            QMessageBox.warning(self, tr("risk_panels.no_nodes_title"),
                                tr("risk_panels.no_node_coords_available"))
            return

        selected = self._get_selected_hazard_types()
        if not selected:
            QMessageBox.warning(self, tr("risk_panels.no_hazards_title"),
                                tr("risk_panels.no_hazards_msg"))
            return

        return_periods = self._get_selected_return_periods()
        if not return_periods:
            QMessageBox.warning(self, tr("risk_panels.no_rp_title"),
                                tr("risk_panels.no_rp_msg"))
            return

        self._state.hazard_ssp = self._combo_hazard_ssp.currentData() or ""
        self._state.hazard_year = int(self._combo_hazard_year.currentData())
        self._fetch_failed: dict[str, str] = {}
        # hazards left out before fetching (the GEM licence declined)
        self._fetch_skipped: dict[str, str] = {}
        if not _confirm_gem_licence(self, self._state, selected):
            selected = [h for h in selected if h != "earthquake"]
            self._fetch_skipped["earthquake"] = tr("risk_panels.gem_licence_declined")
            if not selected:
                _warn_hazards_without_data(self, self._fetch_skipped)
                return

        self._fetch_queue = list(selected)
        self._fetch_rps = return_periods
        self._fetch_total = len(selected)
        self._fetch_done_count = 0

        self._progress.setRange(0, self._fetch_total * 100)
        self._progress.setValue(0)
        self._progress.setVisible(True)
        self._btn_fetch.setEnabled(False)

        self._fetch_next()

    def _fetch_next(self):
        """Pop next hazard from queue and start worker."""
        if not self._fetch_queue:
            # All done
            self._progress.setVisible(False)
            self._btn_fetch.setEnabled(True)
            self._lbl_status.setText(tr(
                "risk_panels.fetch_completed",
                done=self._fetch_done_count - len(self._fetch_failed),
                total=self._fetch_total,
            ))
            self._sync_exceedance_combo()
            self._update_node_comparison()
            _warn_hazards_without_data(self, {
                **getattr(self, "_fetch_skipped", {}), **self._fetch_failed})
            return

        hazard_type = self._fetch_queue.pop(0)
        self._fetch_current = hazard_type
        self._lbl_status.setText(tr(
            "risk_panels.fetching_hazard", hazard=hazard_label(hazard_type),
            n=self._fetch_done_count + 1, total=self._fetch_total,
        ))

        fetcher, kwargs = _fetcher_and_kwargs(self._state, hazard_type)
        self._worker = _HazardFetchWorker(
            fetcher, self._state.node_coordinates, self._fetch_rps, kwargs,
        )
        self._worker.progress.connect(self._on_batch_progress)
        self._worker.finished.connect(self._on_batch_fetch_done)
        self._worker.error.connect(self._on_batch_error)
        self._worker.start()

    def _on_batch_progress(self, pct, msg):
        offset = self._fetch_done_count * 100
        self._progress.setValue(offset + pct)
        self._lbl_status.setText(msg)

    def _on_batch_fetch_done(self, result):
        self._fetch_done_count += 1

        if result and self._state:
            # Replace existing map of same type, or append
            new_maps = [h for h in self._state.hazard_maps
                        if h.hazard_type != result.hazard_type]
            new_maps.append(result)
            self._state.hazard_maps = new_maps
            self._state.hazard_data_changed.emit()
            self._refresh_results_table()

        self._fetch_next()

    def _on_batch_error(self, msg):
        self._fetch_done_count += 1
        self._fetch_failed[self._fetch_current] = msg
        logger.warning("Hazard fetch failed (continuing batch): %s", msg)
        self._lbl_status.setText(tr("risk_panels.fetch_warning_continuing", msg=msg))
        self._fetch_next()

    def _refresh_results_table(self):
        if not self._state:
            return
        maps = self._state.hazard_maps
        self._results_table.setRowCount(len(maps))
        for r, hmap in enumerate(maps):
            self._results_table.setItem(r, 0, QTableWidgetItem(
                hazard_label(hmap.hazard_type)))
            self._results_table.setItem(r, 1, QTableWidgetItem(hmap.source))
            self._results_table.setItem(r, 2, QTableWidgetItem(
                f"{hmap.intensity_measure} ({hmap.units})"))
            # "187 / 194" when the source gave no data for some locations
            with_data = len(hmap.node_intensities)
            asked = len(self._state.node_coordinates)
            self._results_table.setItem(r, 3, QTableWidgetItem(
                str(with_data) if with_data >= asked else f"{with_data} / {asked}"))

    # ------------------------------------------------------------------
    # Chart updates
    # ------------------------------------------------------------------

    def _sync_exceedance_combo(self):
        """Rebuild the hazard-type combo box for the exceedance chart."""
        self._combo_exc_hazard.blockSignals(True)
        self._combo_exc_hazard.clear()
        if not self._state:
            self._combo_exc_hazard.addItem(tr("risk_panels.no_data_item"))
            self._combo_exc_hazard.blockSignals(False)
            return
        added = False
        for hmap in self._state.hazard_maps:
            if hmap.hazard_type == "screening":
                continue
            label = hazard_label(hmap.hazard_type)
            self._combo_exc_hazard.addItem(label, hmap.hazard_type)
            added = True
        if not added:
            self._combo_exc_hazard.addItem(tr("risk_panels.no_data_item"))
        self._combo_exc_hazard.blockSignals(False)
        # Draw the first entry
        self._on_exceedance_hazard_changed(0)

    def _on_exceedance_hazard_changed(self, _index: int):
        """Redraw exceedance chart for the selected hazard type."""
        haz_type = self._combo_exc_hazard.currentData()
        if not haz_type or not self._state:
            self._exceedance_chart.update_chart({})
            return
        hmap = next(
            (h for h in self._state.hazard_maps if h.hazard_type == haz_type),
            None,
        )
        if not hmap:
            self._exceedance_chart.update_chart({})
            return
        node_curves: dict[str, dict[int, float]] = {}
        for idx, rp_im in hmap.node_intensities.items():
            node_curves[_node_label(idx)] = rp_im
        units = getattr(hmap, "units", "")
        self._exceedance_chart.update_chart(node_curves, hmap.hazard_type, units)

    def _update_node_comparison(self):
        """Rebuild Node Comparison heatmap from ALL fetched hazard maps.

        Rows = nodes, columns = hazard types.
        Shows raw intensity measure values with their physical units.
        Each column is independently normalized for color mapping since
        hazard types have incomparable units (g, m/s, m, mm, index).
        Cell annotations show the actual IM values.
        """
        if not self._state:
            return
        maps = [h for h in self._state.hazard_maps if h.hazard_type != "screening"]
        if not maps:
            return

        all_nodes: set[int] = set()
        for hmap in maps:
            all_nodes.update(hmap.node_intensities.keys())
        sorted_nodes = sorted(all_nodes)
        node_labels = [_node_label(idx) for idx in sorted_nodes]

        hazard_levels: dict[str, list[float]] = {}
        for hmap in maps:
            rps = getattr(hmap, "return_periods", [])
            ref_rp = max(rps) if rps else 0
            unit = _IM_UNITS.get(hmap.hazard_type, hmap.units)
            label = _hazard_unit_label(hmap.hazard_type, unit)
            values = []
            for ni in sorted_nodes:
                ni_data = hmap.node_intensities.get(ni, {})
                values.append(ni_data.get(ref_rp, float("nan")))
            hazard_levels[label] = values

        self._node_chart.update_chart(
            node_labels, hazard_levels,
            title=tr("risk_panels.him_by_node_max_rp"),
            normalize_columns=True,
            colorbar_label=tr("risk_panels.relative_intensity_per_type"),
        )


# =====================================================================
# Panel 3: Fragility Library Editor
# =====================================================================


def _fragility_intro_text() -> str:
    """The library editor's intro, with the built-in curves counted and their
    main sources named from the library itself (a hard-coded "49 curves"
    went stale as the library grew)."""
    from collections import Counter

    from esfex.models.hazard_assessment import FragilityLibrary
    curves = FragilityLibrary().get_all_curves()
    sources = Counter(c.source for c in curves
                      if c.source and c.source != "expert-judgment")
    names = ", ".join(s for s, _ in sources.most_common(3))
    return tr("risk_panels.fragility_intro", count=len(curves), sources=names)


class FragilityLibraryPanel(QWidget):
    """Editable fragility curve browser with live CDF preview.

    Exposes the full FragilityLibrary with parameter editing, curve
    overlay, add/remove/clone, and import/export CSV.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._state: RiskWorkbenchState | None = None
        self._build_ui()

    def set_state(self, state: RiskWorkbenchState) -> None:
        self._state = state

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(_fragility_intro_text()))

        splitter = QSplitter(Qt.Orientation.Horizontal)

        # ── Left: Filters + Table + Buttons ──
        left = QWidget()
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 0, 0)

        # Filters
        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel(tr("risk_panels.component_label")))
        self._combo_comp = QComboBox()
        self._combo_comp.addItem(tr("risk_panels.all"))
        self._combo_comp.currentIndexChanged.connect(self._refresh_table)
        filter_row.addWidget(self._combo_comp)

        filter_row.addWidget(QLabel(tr("risk_panels.hazard_label")))
        self._combo_haz = QComboBox()
        self._combo_haz.addItem(tr("risk_panels.all"))
        self._combo_haz.currentIndexChanged.connect(self._refresh_table)
        filter_row.addWidget(self._combo_haz)
        filter_row.addStretch()
        left_lay.addLayout(filter_row)

        # Curve table
        self._table = QTableWidget()
        self._table.setColumnCount(6)
        self._table.setHorizontalHeaderLabels([
            tr("risk_panels.col_component"), tr("risk_panels.col_hazard"),
            tr("risk_panels.col_damage_state"), tr("risk_panels.col_theta_median"),
            "\u03b2", tr("risk_panels.col_source"),
        ])
        self._table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch
        )
        self._table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows
        )
        self._table.currentCellChanged.connect(self._on_selection_changed)
        self._table.cellChanged.connect(self._on_cell_edited)
        left_lay.addWidget(self._table, 1)

        # Buttons
        btn_row = QHBoxLayout()
        btn_add = QPushButton(tr("risk_panels.add_curve"))
        btn_add.clicked.connect(self._add_curve)
        btn_row.addWidget(btn_add)

        btn_remove = QPushButton(tr("common.remove"))
        btn_remove.clicked.connect(self._remove_curve)
        btn_row.addWidget(btn_remove)

        btn_clone = QPushButton(tr("risk_panels.clone"))
        btn_clone.clicked.connect(self._clone_curve)
        btn_row.addWidget(btn_clone)

        btn_reset = QPushButton(tr("risk_panels.reset_defaults"))
        btn_reset.clicked.connect(self._reset_defaults)
        btn_row.addWidget(btn_reset)

        btn_row.addStretch()

        btn_export = QPushButton(tr("risk_panels.export_csv"))
        btn_export.clicked.connect(self._export_csv)
        btn_row.addWidget(btn_export)

        btn_import = QPushButton(tr("risk_panels.import_csv"))
        btn_import.clicked.connect(self._import_csv)
        btn_row.addWidget(btn_import)

        left_lay.addLayout(btn_row)
        splitter.addWidget(left)

        # ── Right: Chart + IM evaluator ──
        right = QWidget()
        right_lay = QVBoxLayout(right)
        right_lay.setContentsMargins(0, 0, 0, 0)

        from esfex.visualization.workflows.risk_charts import (
            FragilityCurveChart, HazardScreeningChart,
        )
        self._chart_stack = QTabWidget()
        self._overview_chart = HazardScreeningChart()
        self._chart_stack.addTab(self._overview_chart, tr("risk_panels.tab_overview"))
        self._chart = FragilityCurveChart()
        self._chart_stack.addTab(self._chart, tr("risk_panels.tab_curves"))
        right_lay.addWidget(self._chart_stack, 1)

        # IM value evaluator
        eval_row = QHBoxLayout()
        eval_row.addWidget(QLabel(tr("risk_panels.evaluate_at_im")))
        self._spin_im = QDoubleSpinBox()
        self._spin_im.setRange(0.01, 100.0)
        self._spin_im.setValue(1.0)
        self._spin_im.setSingleStep(0.1)
        self._spin_im.setDecimals(2)
        self._spin_im.valueChanged.connect(self._evaluate_im)
        eval_row.addWidget(self._spin_im)
        self._lbl_prob = QLabel(tr("risk_panels.p_damage_none"))
        self._lbl_prob.setStyleSheet("font-weight: bold;")
        eval_row.addWidget(self._lbl_prob)
        eval_row.addStretch()
        right_lay.addLayout(eval_row)

        splitter.addWidget(right)
        splitter.setSizes([500, 500])
        layout.addWidget(splitter, 1)

    def on_enter(self):
        """Populate filters and table from fragility library."""
        if not self._state:
            return
        lib = self._state.fragility_library

        # Populate filter combos
        self._combo_comp.blockSignals(True)
        self._combo_comp.clear()
        self._combo_comp.addItem(tr("risk_panels.all"))
        for ct in sorted(lib.component_types):
            self._combo_comp.addItem(component_label(ct), ct)
        self._combo_comp.blockSignals(False)

        self._combo_haz.blockSignals(True)
        self._combo_haz.clear()
        self._combo_haz.addItem(tr("risk_panels.all"))
        for ht in sorted(lib.hazard_types):
            self._combo_haz.addItem(hazard_label(ht), ht)
        self._combo_haz.blockSignals(False)

        self._refresh_table()

    def _get_filter_comp(self) -> str:
        data = self._combo_comp.currentData()
        return data if data else ""

    def _get_filter_haz(self) -> str:
        data = self._combo_haz.currentData()
        return data if data else ""

    def _refresh_table(self):
        if not self._state:
            return
        lib = self._state.fragility_library
        all_curves = lib.get_all_curves()

        comp_filter = self._get_filter_comp()
        haz_filter = self._get_filter_haz()

        filtered = all_curves
        if comp_filter:
            filtered = [c for c in filtered if c.component_type == comp_filter]
        if haz_filter:
            filtered = [c for c in filtered if c.hazard_type == haz_filter]

        self._table.blockSignals(True)
        self._table.setRowCount(len(filtered))
        for r, curve in enumerate(filtered):
            self._table.setItem(r, 0, QTableWidgetItem(
                component_label(curve.component_type)))
            self._table.setItem(r, 1, QTableWidgetItem(
                hazard_label(curve.hazard_type)))
            self._table.setItem(r, 2, QTableWidgetItem(
                damage_state_label(curve.damage_state)))

            # Editable median
            item_med = QTableWidgetItem(f"{curve.im_median:.3f}")
            item_med.setFlags(item_med.flags() | Qt.ItemFlag.ItemIsEditable)
            self._table.setItem(r, 3, item_med)

            # Editable beta
            item_beta = QTableWidgetItem(f"{curve.beta:.3f}")
            item_beta.setFlags(item_beta.flags() | Qt.ItemFlag.ItemIsEditable)
            self._table.setItem(r, 4, item_beta)

            self._table.setItem(r, 5, QTableWidgetItem(curve.source))

        self._table.blockSignals(False)
        self._filtered_curves = filtered
        # Clear selection so the overview chart is shown
        self._table.clearSelection()
        self._table.setCurrentCell(-1, -1)
        self._show_overview_chart()

    def _on_selection_changed(self, row, col, prev_row, prev_col):
        self._update_chart_for_selection()

    def _on_cell_edited(self, row, col):
        """Apply in-place edits of theta/beta back to the library."""
        if not self._state or row < 0 or row >= len(self._filtered_curves):
            return
        curve = self._filtered_curves[row]
        try:
            if col == 3:  # theta
                new_val = float(self._table.item(row, col).text())
                if new_val > 0:
                    curve.im_median = new_val
            elif col == 4:  # beta
                new_val = float(self._table.item(row, col).text())
                if 0 < new_val <= 2.0:
                    curve.beta = new_val
        except (ValueError, AttributeError):
            return

        self._state.fragility_changed.emit()
        self._update_chart_for_selection()

    def _update_chart_for_selection(self):
        """Update chart based on current filters and selection.

        If no row is selected (or first enter), shows an overview of all
        'complete' damage curves for the current filter, giving a
        comparative view across components and hazards.

        If a specific row is selected, shows all damage states for
        that component/hazard combination.
        """
        if not self._state:
            self._chart.update_chart([])
            return

        lib = self._state.fragility_library
        row = self._table.currentRow()

        # Specific row selected → show all damage states for that combination
        if row >= 0 and row < len(self._filtered_curves):
            curve = self._filtered_curves[row]
            related = lib.get_curves(curve.component_type, curve.hazard_type)
            ds_colors = {
                "slight": "#27ae60", "moderate": "#f1c40f",
                "extensive": "#e67e22", "complete": "#e74c3c",
            }
            chart_data = []
            for c in related:
                chart_data.append({
                    "label": f"{damage_state_label(c.damage_state)} "
                             f"(\u03b8={c.im_median:.2f}, \u03b2={c.beta:.2f})",
                    "im_median": c.im_median,
                    "beta": c.beta,
                    "beta_epistemic": c.beta_epistemic,
                    "color": ds_colors.get(c.damage_state, "#7f8c8d"),
                })
            title = (
                f"{component_label(curve.component_type)} — "
                f"{hazard_label(curve.hazard_type)}"
            )
            self._chart.update_chart(chart_data, title=title)
            self._chart_stack.setCurrentWidget(self._chart)
            self._evaluate_im()
            return

        # No selection → overview heatmap
        self._show_overview_chart()

    def _show_overview_chart(self):
        """Show heatmap of median IM for complete damage (component × hazard).

        Each cell shows the im_median value at which P(complete)=50%.
        Lower values mean more fragile. Cells are normalized per column
        (per hazard) since IM units differ across hazard types.
        """
        if not self._state:
            return
        lib = self._state.fragility_library

        comp_filter = self._get_filter_comp()
        haz_filter = self._get_filter_haz()

        comp_types = sorted(lib.component_types)
        haz_types = sorted(lib.hazard_types)
        if comp_filter:
            comp_types = [comp_filter]
        if haz_filter:
            haz_types = [haz_filter]

        comp_labels = [component_label(c) for c in comp_types]

        hazard_values: dict[str, list[float]] = {}
        for haz in haz_types:
            unit = _IM_UNITS.get(haz, "")
            label = _hazard_unit_label(haz, unit)
            values = []
            for comp in comp_types:
                p = lib.get_complete_damage_probability
                curves = lib.get_curves(comp, haz)
                complete = [c for c in curves if c.damage_state == "complete"]
                if complete:
                    values.append(complete[0].im_median)
                else:
                    values.append(0.0)
            hazard_values[label] = values

        # Invert values: fragility_score = 1 - (im / max_im_in_column)
        # so that more fragile components (lower im_median) get higher scores
        # and appear as more intense colors.
        inverted: dict[str, list[float]] = {}
        for label, values in hazard_values.items():
            col_max = max(values) if values else 1.0
            if col_max > 0:
                inverted[label] = [
                    round(1.0 - v / col_max, 3) if v > 0 else 0.0
                    for v in values
                ]
            else:
                inverted[label] = values

        self._overview_chart.update_chart(
            comp_labels, inverted,
            title=tr("risk_panels.component_fragility_title"),
            colorbar_label=tr("risk_panels.fragility_colorbar"),
        )
        self._chart_stack.setCurrentWidget(self._overview_chart)

    def _evaluate_im(self):
        """Evaluate P(damage) at the current IM spinbox value."""
        if not self._filtered_curves:
            self._lbl_prob.setText(tr("risk_panels.p_damage_none"))
            return
        row = self._table.currentRow()
        if row < 0 or row >= len(self._filtered_curves):
            return
        curve = self._filtered_curves[row]
        im = self._spin_im.value()
        prob = curve.evaluate(im)
        self._lbl_prob.setText(
            tr("risk_panels.p_damage_at_im", state=damage_state_label(curve.damage_state),
               im=f"{im:.2f}", prob=f"{prob:.4f}")
        )

    def _add_curve(self):
        """Add a new default curve to the library."""
        if not self._state:
            return
        from esfex.models.hazard_assessment import FragilityCurve
        new_curve = FragilityCurve(
            component_type="solar_pv",
            hazard_type="earthquake",
            damage_state="complete",
            im_median=1.0,
            beta=0.5,
            source="user",
        )
        lib = self._state.fragility_library
        key = (new_curve.component_type, new_curve.hazard_type)
        if key not in lib._curves:
            lib._curves[key] = []
        lib._curves[key].append(new_curve)
        self._state.fragility_changed.emit()
        self._refresh_table()

    def _remove_curve(self):
        """Remove selected curve from library."""
        row = self._table.currentRow()
        if row < 0 or row >= len(self._filtered_curves) or not self._state:
            return
        curve = self._filtered_curves[row]
        lib = self._state.fragility_library
        key = (curve.component_type, curve.hazard_type)
        curves_list = lib._curves.get(key, [])
        if curve in curves_list:
            curves_list.remove(curve)
        self._state.fragility_changed.emit()
        self._refresh_table()

    def _clone_curve(self):
        """Clone selected curve with editable parameters."""
        row = self._table.currentRow()
        if row < 0 or row >= len(self._filtered_curves) or not self._state:
            return
        from esfex.models.hazard_assessment import FragilityCurve
        src = self._filtered_curves[row]
        clone = FragilityCurve(
            component_type=src.component_type,
            hazard_type=src.hazard_type,
            damage_state=src.damage_state,
            im_median=src.im_median * 1.1,
            beta=src.beta,
            source="user (cloned)",
        )
        lib = self._state.fragility_library
        key = (clone.component_type, clone.hazard_type)
        if key not in lib._curves:
            lib._curves[key] = []
        lib._curves[key].append(clone)
        self._state.fragility_changed.emit()
        self._refresh_table()

    def _reset_defaults(self):
        """Reset library to built-in defaults."""
        if not self._state:
            return
        reply = QMessageBox.question(
            self, tr("risk_panels.reset_library_title"),
            tr("risk_panels.reset_library_msg"),
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        from esfex.models.hazard_assessment import FragilityLibrary
        self._state.fragility_library = FragilityLibrary()
        self._state.fragility_changed.emit()
        self._refresh_table()

    def _export_csv(self):
        if not self._state:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, tr("risk_panels.export_fragility_title"), "fragility_library.csv",
            tr("risk_panels.filter_csv"))
        if not path:
            return
        lib = self._state.fragility_library
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["component_type", "hazard_type", "damage_state",
                        "im_median", "beta", "source"])
            for curve in lib.get_all_curves():
                w.writerow([curve.component_type, curve.hazard_type,
                            curve.damage_state, curve.im_median,
                            curve.beta, curve.source])

    def _import_csv(self):
        if not self._state:
            return
        path, _ = QFileDialog.getOpenFileName(
            self, tr("risk_panels.import_fragility_title"), "",
            tr("risk_panels.filter_csv"))
        if not path:
            return
        from esfex.models.hazard_assessment import FragilityCurve
        lib = self._state.fragility_library
        try:
            with open(path, newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    curve = FragilityCurve(
                        component_type=row["component_type"],
                        hazard_type=row["hazard_type"],
                        damage_state=row["damage_state"],
                        im_median=float(row["im_median"]),
                        beta=float(row["beta"]),
                        source=row.get("source", "imported"),
                    )
                    key = (curve.component_type, curve.hazard_type)
                    if key not in lib._curves:
                        lib._curves[key] = []
                    lib._curves[key].append(curve)
            self._state.fragility_changed.emit()
            self._refresh_table()
        except Exception as e:
            QMessageBox.critical(self, tr("risk_panels.import_error"), str(e))


# =====================================================================
# Panel 4: Risk Dashboard (analytical core)
# =====================================================================


class RiskDashboardPanel(QWidget):
    """Composite risk assessment with CVaR tuning, EAL table, sensitivity.

    This is the analytical core of the workbench: combines hazard data
    with fragility curves to compute per-node risk profiles, then offers
    parameter tuning (combination method, CVaR α/λ) with live feedback.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._state: RiskWorkbenchState | None = None
        self._worker: _RiskAssessmentWorker | None = None
        self._build_ui()

    @staticmethod
    def _select_data(combo: QComboBox, value: str) -> None:
        """Select the item whose data is *value* (the first item if none)."""
        idx = combo.findData(value)
        combo.setCurrentIndex(idx if idx >= 0 else 0)

    def set_state(self, state: RiskWorkbenchState) -> None:
        self._state = state
        state.scenarios_changed.connect(self._on_scenarios_changed)
        # Show the state's settings (the project's saved risk.* values).
        self._select_data(self._combo_method, state.combination_method)
        self._select_data(self._combo_measure, state.risk_measure)
        self._spin_alpha.setValue(state.cvar_alpha)
        self._spin_lambda.setValue(state.cvar_lambda)

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr("risk_panels.dashboard_intro")))

        # ── Top controls row ──
        controls = QHBoxLayout()

        # Item data = RiskConfig value
        controls.addWidget(QLabel(tr("risk_panels.combination_label")))
        self._combo_method = QComboBox()
        for method in _METHODS:
            self._combo_method.addItem(_method_label(method), method)
        controls.addWidget(self._combo_method)

        controls.addWidget(QLabel(tr("risk_panels.risk_measure_label")))
        self._combo_measure = QComboBox()
        for measure in _MEASURES:
            self._combo_measure.addItem(_measure_label(measure), measure)
        controls.addWidget(self._combo_measure)

        controls.addWidget(QLabel(_colon("CVaR \u03b1")))
        self._spin_alpha = QDoubleSpinBox()
        # risk.cvar_alpha is in (0, 1): a saved 0.5 or 0.995 used to be
        # clamped to 0.80–0.99 here and saved back changed
        self._spin_alpha.setDecimals(3)
        self._spin_alpha.setRange(0.001, 0.999)
        self._spin_alpha.setValue(0.95)
        self._spin_alpha.setSingleStep(0.01)
        controls.addWidget(self._spin_alpha)

        controls.addWidget(QLabel(_colon("CVaR \u03bb")))
        self._spin_lambda = QDoubleSpinBox()
        self._spin_lambda.setRange(0.0, 1.0)
        self._spin_lambda.setValue(0.5)
        self._spin_lambda.setSingleStep(0.05)
        self._spin_lambda.setDecimals(2)
        controls.addWidget(self._spin_lambda)

        self._btn_assess = QPushButton(tr("risk_panels.assess_risk"))
        self._btn_assess.setStyleSheet(_danger_btn_style())
        self._btn_assess.clicked.connect(self._run_assessment)
        controls.addWidget(self._btn_assess)

        self._progress = QProgressBar()
        self._progress.setRange(0, 0)
        self._progress.setVisible(False)
        controls.addWidget(self._progress)

        controls.addStretch()
        layout.addLayout(controls)

        # ── Main area: splitter ──
        splitter = QSplitter(Qt.Orientation.Horizontal)

        # Left: Node selection + risk table
        left_widget = QWidget()
        left_lay = QVBoxLayout(left_widget)
        left_lay.setContentsMargins(0, 0, 0, 0)

        # Node selection checkboxes
        grp_nodes = QGroupBox(tr("risk_panels.nodes_to_analyze"))
        node_lay = QVBoxLayout(grp_nodes)
        node_btn_row = QHBoxLayout()
        btn_all = QPushButton(tr("risk_panels.all"))
        btn_all.clicked.connect(self._select_all_nodes)
        node_btn_row.addWidget(btn_all)
        btn_none = QPushButton(tr("risk_panels.none"))
        btn_none.clicked.connect(self._select_no_nodes)
        node_btn_row.addWidget(btn_none)
        node_btn_row.addStretch()
        node_lay.addLayout(node_btn_row)

        self._node_scroll = QScrollArea()
        self._node_scroll.setWidgetResizable(True)
        self._node_scroll.setMaximumHeight(150)
        self._node_check_container = QWidget()
        self._node_check_layout = QVBoxLayout(self._node_check_container)
        self._node_check_layout.setContentsMargins(2, 2, 2, 2)
        self._node_check_layout.setSpacing(2)
        self._node_checks: dict[int, QCheckBox] = {}
        self._node_scroll.setWidget(self._node_check_container)
        node_lay.addWidget(self._node_scroll)
        left_lay.addWidget(grp_nodes)

        # Risk results table
        self._risk_table = QTableWidget()
        self._risk_table.setColumnCount(5)
        self._risk_table.setHorizontalHeaderLabels([
            tr("risk_panels.col_node"), tr("risk_panels.col_composite_risk"),
            tr("risk_panels.col_eal_usd_yr"), tr("risk_panels.col_dominant_hazard"),
            tr("risk_panels.col_alarp_class"),
        ])
        self._risk_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch
        )
        self._risk_table.currentCellChanged.connect(self._on_node_selected)
        left_lay.addWidget(self._risk_table, 1)

        splitter.addWidget(left_widget)

        # Right: Chart tabs
        self._chart_tabs = QTabWidget()

        from esfex.visualization.workflows.risk_charts import (
            RiskHeatmapChart,
            EALBarChart,
            SensitivityTornadoChart,
            ScenarioDropChart,
            IMExceedanceChart,
            HazardScreeningChart,
        )
        self._heatmap = RiskHeatmapChart()
        self._chart_tabs.addTab(self._heatmap, tr("risk_panels.tab_failure_probability"))

        self._eal_chart = EALBarChart()
        self._chart_tabs.addTab(self._eal_chart, tr("risk_panels.tab_eal_by_node"))

        # IM Exceedance with hazard selector
        exc_widget = QWidget()
        exc_lay = QVBoxLayout(exc_widget)
        exc_lay.setContentsMargins(0, 0, 0, 0)
        self._combo_exc_hazard = QComboBox()
        self._combo_exc_hazard.addItem(tr("risk_panels.no_data_item"))
        self._combo_exc_hazard.currentIndexChanged.connect(
            self._on_exceedance_hazard_changed
        )
        exc_lay.addWidget(self._combo_exc_hazard)
        self._exceedance_chart = IMExceedanceChart()
        exc_lay.addWidget(self._exceedance_chart, 1)
        self._chart_tabs.addTab(exc_widget, tr("risk_panels.tab_im_exceedance"))

        # Hazard IM comparison heatmap
        self._im_heatmap = HazardScreeningChart()
        self._chart_tabs.addTab(self._im_heatmap, tr("risk_panels.tab_hazard_ims"))

        self._tornado = SensitivityTornadoChart()
        self._chart_tabs.addTab(self._tornado, tr("risk_panels.tab_sensitivity"))

        self._resilience_chart = ScenarioDropChart()
        self._chart_tabs.addTab(self._resilience_chart,
                                tr("risk_panels.tab_resilience"))


        # Node detail text
        self._detail_text = QTextEdit()
        self._detail_text.setReadOnly(True)
        self._detail_text.setStyleSheet(_mono_text_style())
        self._chart_tabs.addTab(self._detail_text, tr("risk_panels.tab_node_detail"))
        self._chart_tabs.currentChanged.connect(self._on_chart_tab_changed)

        splitter.addWidget(self._chart_tabs)
        splitter.setSizes([400, 600])
        layout.addWidget(splitter, 1)

    def _on_chart_tab_changed(self, index: int):
        """Force redraw of matplotlib charts when their tab becomes visible."""
        widget = self._chart_tabs.widget(index)
        if widget and hasattr(widget, "draw"):
            widget.draw()

    def _populate_node_checks(self):
        """Build node checkboxes from shared state."""
        # Clear existing
        for cb in self._node_checks.values():
            self._node_check_layout.removeWidget(cb)
            cb.deleteLater()
        self._node_checks.clear()

        if not self._state:
            return
        for idx in range(len(self._state.node_coordinates)):
            name = self._state.node_names.get(idx, _node_label(idx))
            enabled = self._state.node_enabled.get(idx, True)
            cb = QCheckBox(name)
            cb.setChecked(enabled)
            cb.stateChanged.connect(
                lambda state, i=idx: self._on_node_check_changed(i, state)
            )
            self._node_check_layout.addWidget(cb)
            self._node_checks[idx] = cb

    def _on_node_check_changed(self, node_idx: int, state: int):
        if self._state:
            self._state.node_enabled[node_idx] = bool(state)

    def _select_all_nodes(self):
        for cb in self._node_checks.values():
            cb.setChecked(True)

    def _select_no_nodes(self):
        for cb in self._node_checks.values():
            cb.setChecked(False)

    def _get_enabled_node_indices(self) -> set[int]:
        """Return set of coord indices whose system node is enabled."""
        if not self._state:
            return set()
        enabled_sys_nodes = {
            sn for sn, enabled in self._state.node_enabled.items()
            if enabled
        }
        c2n = getattr(self._state, "coord_to_system_node", {})
        return {
            ci for ci, sn in c2n.items() if sn in enabled_sys_nodes
        }

    def on_enter(self):
        """Refresh node checkboxes and risk profiles if they exist."""
        self._populate_node_checks()
        if self._state and self._state.risk_profiles:
            self._populate_results(self._state.risk_profiles)

    def _run_assessment(self):
        if not self._state:
            return
        if not self._state.node_coordinates:
            QMessageBox.warning(self, tr("risk_panels.no_nodes_title"),
                                tr("risk_panels.no_node_coords_detected"))
            return

        # Update state parameters from controls
        self._state.combination_method = (
            self._combo_method.currentData() or "independent")
        self._state.risk_measure = self._combo_measure.currentData() or "expected"
        self._state.cvar_alpha = self._spin_alpha.value()
        self._state.cvar_lambda = self._spin_lambda.value()

        # Auto-fetch any missing hazard data before running assessment
        fetched_types = {
            h.hazard_type for h in self._state.hazard_maps
            if h.hazard_type != "screening"
        }
        missing = set(_fetched_by_default(self._state)) - fetched_types
        self._autofetch_failed: dict[str, str] = {}
        if not _confirm_gem_licence(self, self._state, missing):
            missing.discard("earthquake")
            self._autofetch_failed["earthquake"] = tr(
                "risk_panels.gem_licence_declined")

        if missing:
            logger.info(
                "Auto-fetching %d missing hazard types: %s",
                len(missing), ", ".join(sorted(missing)),
            )
            self._autofetch_queue = sorted(missing)
            self._autofetch_rps = list(_RETURN_PERIODS)
            self._autofetch_done = 0
            self._autofetch_total = len(missing)
            self._progress.setRange(0, self._autofetch_total * 100)
            self._progress.setValue(0)
            self._progress.setVisible(True)
            self._btn_assess.setEnabled(False)
            self._autofetch_next()
            return

        _warn_hazards_without_data(self, self._autofetch_failed)
        self._execute_assessment()

    def _autofetch_next(self):
        """Fetch next missing hazard type, then continue to assessment."""
        if not self._autofetch_queue:
            _warn_hazards_without_data(self, self._autofetch_failed)
            self._execute_assessment()
            return

        hazard_type = self._autofetch_queue.pop(0)
        self._autofetch_current = hazard_type

        fetcher, kwargs = _fetcher_and_kwargs(self._state, hazard_type)
        self._worker = _HazardFetchWorker(
            fetcher, self._state.node_coordinates, self._autofetch_rps, kwargs,
        )
        self._worker.progress.connect(
            lambda pct, msg: (
                self._progress.setValue(self._autofetch_done * 100 + pct),
            )
        )
        self._worker.finished.connect(self._on_autofetch_done)
        self._worker.error.connect(self._on_autofetch_error)
        self._worker.start()

    def _on_autofetch_done(self, result):
        self._autofetch_done += 1
        if result and self._state:
            new_maps = [h for h in self._state.hazard_maps
                        if h.hazard_type != result.hazard_type]
            new_maps.append(result)
            self._state.hazard_maps = new_maps
            self._state.hazard_data_changed.emit()
        self._autofetch_next()

    def _on_autofetch_error(self, msg):
        self._autofetch_done += 1
        self._autofetch_failed[self._autofetch_current] = msg
        logger.warning("Auto-fetch failed (continuing): %s", msg)
        self._autofetch_next()

    def _execute_assessment(self):
        """Run the composite risk assessment with all available hazard data."""
        if not self._state:
            return

        # Filter to enabled nodes only
        enabled = self._get_enabled_node_indices()
        if not enabled:
            QMessageBox.warning(self, tr("risk_panels.no_nodes_selected_title"),
                                tr("risk_panels.no_nodes_selected_msg"))
            self._progress.setVisible(False)
            self._btn_assess.setEnabled(True)
            return

        # Build node_components from real system data, filtered
        all_components = self._state.node_components
        if not all_components:
            n_nodes = len(self._state.node_coordinates)
            all_components = {i: ["substation"] for i in range(n_nodes)}
        node_components = {
            idx: comps for idx, comps in all_components.items()
            if idx in enabled
        }

        # Build node_coordinates dict for assess(), filtered
        node_coords = {
            i: coord for i, coord in enumerate(self._state.node_coordinates)
            if i in enabled
        }

        from esfex.models.hazard_assessment import CompositeRiskAssessment
        assessment = CompositeRiskAssessment(
            fragility_library=self._state.fragility_library,
            combination_method=self._state.combination_method,
            risk_measure=self._state.risk_measure,
            cvar_alpha=self._state.cvar_alpha,
            cvar_lambda=self._state.cvar_lambda,
            restoration_days=self._state.restoration_days,
        )
        self._assessment = assessment
        self._node_components = node_components

        self._progress.setRange(0, 100)
        self._progress.setVisible(True)
        self._btn_assess.setEnabled(False)

        comp_values = self._state.component_values or {}
        comp_values_filtered = {
            idx: v for idx, v in comp_values.items() if idx in enabled
        } or None

        self._worker = _RiskAssessmentWorker(
            assessment,
            self._state.hazard_maps,
            node_components,
            comp_values_filtered,
            node_coords,
        )
        self._worker.finished.connect(self._on_assessment_done)
        self._worker.error.connect(self._on_assessment_error)
        self._worker.start()

    def _on_assessment_done(self, profiles):
        self._progress.setVisible(False)
        self._btn_assess.setEnabled(True)
        if not self._state:
            return

        self._state.risk_profiles = profiles
        self._state.risk_assessed.emit()
        self._populate_results(profiles)

        # Sensitivity sweep → tornado chart
        try:
            if hasattr(self, "_assessment") and self._assessment and self._state.hazard_maps:
                sweep = self._assessment.sensitivity_sweep(
                    self._state.hazard_maps,
                    getattr(self, "_node_components", {}),
                    self._state.component_values or None,
                )
                self._tornado.update_chart(
                    [tr(_SWEEP_PARAM_KEYS[n]) if n in _SWEEP_PARAM_KEYS else n
                     for n in sweep["param_names"]],
                    sweep["low_values"],
                    sweep["high_values"],
                    sweep["base_value"],
                )
        except Exception:
            logger.debug("Sensitivity sweep failed", exc_info=True)

        # Auto-generate hazard scenarios if none exist (for the metrics)
        if not self._state.hazard_scenarios and profiles:
            try:
                from esfex.models.hazard_assessment import ScenarioGenerator
                gen = ScenarioGenerator(
                    self._state.fragility_library,
                    restoration_days=self._state.restoration_days,
                )
                auto_scenarios = gen.generate_hazard_scenarios(
                    profiles,
                    self._state.generator_map,
                    self._state.battery_map,
                    self._state.element_capacity_mw,
                )
                self._state.hazard_scenarios = auto_scenarios
                self._state.scenarios_changed.emit()
                logger.info(
                    "Auto-generated %d hazard scenarios for resilience",
                    len(auto_scenarios),
                )
            except Exception:
                logger.debug("Auto scenario generation failed", exc_info=True)

        # System metrics (LOLE, LOLP, EENS; Λ and E per scenario)
        self._on_scenarios_changed()

        # Update IM exceedance and hazard IM heatmap from fetched data
        self._update_im_charts()

    def _on_scenarios_changed(self):
        """Recompute LOLE, LOLP, EENS and each scenario's Λ and E."""
        if not self._state:
            return
        metrics = update_resilience_metrics(self._state)
        self._resilience_chart.update_chart(metrics)

    def _on_exceedance_hazard_changed(self, _index: int):
        """Redraw exceedance chart, aggregated to system nodes (max IM per RP)."""
        haz_type = self._combo_exc_hazard.currentData()
        if not haz_type or not self._state:
            self._exceedance_chart.update_chart({})
            return
        hmap = next(
            (h for h in self._state.hazard_maps if h.hazard_type == haz_type),
            None,
        )
        if not hmap:
            self._exceedance_chart.update_chart({})
            return

        c2n = getattr(self._state, "coord_to_system_node", {})
        sys_names = getattr(self._state, "system_node_names", {})

        from collections import defaultdict
        sys_rp_ims: dict[int, dict[int, float]] = defaultdict(dict)
        for coord_idx, rp_im in hmap.node_intensities.items():
            sn = c2n.get(coord_idx, coord_idx)
            for rp, im in rp_im.items():
                sys_rp_ims[sn][rp] = max(sys_rp_ims[sn].get(rp, 0.0), im)

        node_curves: dict[str, dict[int, float]] = {}
        for sn in sorted(sys_rp_ims.keys()):
            label = sys_names.get(sn, _node_label(sn))
            node_curves[label] = sys_rp_ims[sn]

        units = getattr(hmap, "units", "")
        self._exceedance_chart.update_chart(node_curves, hmap.hazard_type, units)

    def _update_im_charts(self):
        """Refresh IM exceedance combo and hazard IM heatmap."""
        if not self._state:
            return

        # Rebuild exceedance hazard combo
        maps = [h for h in self._state.hazard_maps if h.hazard_type != "screening"]
        self._combo_exc_hazard.blockSignals(True)
        self._combo_exc_hazard.clear()
        for hmap in maps:
            label = hazard_label(hmap.hazard_type)
            self._combo_exc_hazard.addItem(label, hmap.hazard_type)
        if not maps:
            self._combo_exc_hazard.addItem(tr("risk_panels.no_data_item"))
        self._combo_exc_hazard.blockSignals(False)
        if maps:
            self._on_exceedance_hazard_changed(0)

        # Hazard IM heatmap — aggregated to system nodes
        if not maps:
            return
        c2n = getattr(self._state, "coord_to_system_node", {})
        sys_names = getattr(self._state, "system_node_names", {})

        from collections import defaultdict
        sys_node_coords: dict[int, list[int]] = defaultdict(list)
        all_coord_idxs: set[int] = set()
        for hmap in maps:
            all_coord_idxs.update(hmap.node_intensities.keys())
        for ci in all_coord_idxs:
            sn = c2n.get(ci, ci)
            sys_node_coords[sn].append(ci)

        sorted_sys_nodes = sorted(sys_node_coords.keys())
        node_labels = [sys_names.get(n, _node_label(n)) for n in sorted_sys_nodes]

        hazard_levels: dict[str, list[float]] = {}
        for hmap in maps:
            rps = getattr(hmap, "return_periods", [])
            ref_rp = max(rps) if rps else 0
            unit = _IM_UNITS.get(hmap.hazard_type, hmap.units)
            label = _hazard_unit_label(hmap.hazard_type, unit)
            values = []
            for sn in sorted_sys_nodes:
                ims = [hmap.node_intensities[ci][ref_rp]
                       for ci in sys_node_coords[sn]
                       if ref_rp in hmap.node_intensities.get(ci, {})]
                values.append(max(ims) if ims else float("nan"))
            hazard_levels[label] = values

        self._im_heatmap.update_chart(
            node_labels, hazard_levels,
            title=tr("risk_panels.him_max_rp"),
            normalize_columns=True,
            colorbar_label=tr("risk_panels.relative_intensity_per_type"),
        )

    def _on_assessment_error(self, msg):
        self._progress.setVisible(False)
        self._btn_assess.setEnabled(True)
        QMessageBox.critical(self, tr("risk_panels.assessment_error"), msg)

    def _populate_results(self, profiles):
        """Fill risk table and charts from per-element risk profiles.

        Charts are aggregated to system nodes (not per-element) for
        readability.  The table shows per-system-node aggregated values:
        max composite risk, sum EAL, dominant hazard.
        """
        from PySide6.QtGui import QBrush, QColor
        from collections import defaultdict

        # Evaluate risk criteria (ISO 31000 §6.5 ALARP)
        from esfex.models.hazard_assessment import evaluate_risk_criteria
        evaluations = evaluate_risk_criteria(profiles)
        if self._state:
            self._state.risk_evaluations = evaluations
        eval_map = {e.node_index: e for e in evaluations}

        _EVAL_COLORS = {
            "negligible": "#27ae60",
            "tolerable_low": "#f1c40f",
            "tolerable_high": "#e67e22",
            "intolerable": "#e74c3c",
        }

        # Aggregate per-element profiles to system nodes
        c2n = getattr(self._state, "coord_to_system_node", {})
        sys_names = getattr(self._state, "system_node_names", {})

        node_profiles: dict[int, list] = defaultdict(list)
        for p in profiles:
            sys_node = c2n.get(p.node_index, p.node_index)
            node_profiles[sys_node].append(p)

        sorted_sys_nodes = sorted(node_profiles.keys())
        self._aggregated_node_profiles = []  # for Node Detail drill-down

        self._risk_table.setRowCount(len(sorted_sys_nodes))
        for r, sys_node in enumerate(sorted_sys_nodes):
            plist = node_profiles[sys_node]
            # Aggregated metrics
            max_risk = max(p.composite_risk for p in plist)
            total_eal = sum(p.expected_annual_loss for p in plist)
            # Dominant hazard: from the highest-risk element
            dominant_profile = max(plist, key=lambda p: p.composite_risk)
            dominant_haz = dominant_profile.dominant_hazard
            # ALARP: worst classification across elements at this node
            worst_ev = None
            _ALARP_ORDER = ["negligible", "tolerable_low", "tolerable_high", "intolerable"]
            for p in plist:
                ev = eval_map.get(p.node_index)
                if ev and (worst_ev is None or
                           _ALARP_ORDER.index(ev.classification) >
                           _ALARP_ORDER.index(worst_ev.classification)):
                    worst_ev = ev

            node_name = sys_names.get(sys_node, _node_label(sys_node))
            self._risk_table.setItem(r, 0, QTableWidgetItem(node_name))
            self._risk_table.setItem(r, 1, QTableWidgetItem(f"{max_risk:.4f}"))
            self._risk_table.setItem(r, 2, QTableWidgetItem(f"${total_eal:,.0f}"))
            self._risk_table.setItem(r, 3, QTableWidgetItem(
                hazard_label(dominant_haz)))
            cls_label = "—"
            if worst_ev:
                cls_label = {
                    "negligible": tr("risk_panels.alarp_negligible"),
                    "tolerable_low": tr("risk_panels.alarp_tolerable_low"),
                    "tolerable_high": tr("risk_panels.alarp_tolerable_high"),
                    "intolerable": tr("risk_panels.alarp_intolerable"),
                }.get(worst_ev.classification,
                      worst_ev.classification.replace("_", " ").title())
            self._risk_table.setItem(r, 4, QTableWidgetItem(cls_label))

            if worst_ev:
                color = QColor(_EVAL_COLORS.get(worst_ev.classification, "#7f8c8d"))
                color.setAlpha(60)
                brush = QBrush(color)
                for c in range(self._risk_table.columnCount()):
                    item = self._risk_table.item(r, c)
                    if item:
                        item.setBackground(brush)

            self._aggregated_node_profiles.append((sys_node, plist))

        # Charts use system node labels
        node_labels = [sys_names.get(n, _node_label(n)) for n in sorted_sys_nodes]

        # Heatmap: max failure probability per hazard per system node
        all_hazards = set()
        for p in profiles:
            for comp_probs in p.component_failure_probs.values():
                all_hazards.update(comp_probs.keys())
        if not all_hazards:
            all_hazards = set(_HAZARD_TYPES[:4])
        hazard_list = sorted(all_hazards)

        matrix = np.zeros((len(sorted_sys_nodes), len(hazard_list)))
        for i, sys_node in enumerate(sorted_sys_nodes):
            for p in node_profiles[sys_node]:
                for comp_probs in p.component_failure_probs.values():
                    for j, haz in enumerate(hazard_list):
                        matrix[i, j] = max(matrix[i, j], comp_probs.get(haz, 0.0))

        self._heatmap.update_chart(node_labels, hazard_list, matrix)

        # EAL chart: sum EAL per system node, split by hazard
        eal_by_hazard: dict[str, list[float]] = {h: [] for h in hazard_list}
        for sys_node in sorted_sys_nodes:
            plist = node_profiles[sys_node]
            node_eal = sum(p.expected_annual_loss for p in plist)
            # Distribute proportionally to max hazard prob
            total_prob = 0.0
            haz_probs: dict[str, float] = {}
            for haz in hazard_list:
                hp = 0.0
                for p in plist:
                    for comp_probs in p.component_failure_probs.values():
                        hp = max(hp, comp_probs.get(haz, 0.0))
                haz_probs[haz] = hp
                total_prob += hp
            for haz in hazard_list:
                share = (haz_probs[haz] / total_prob * node_eal) if total_prob > 0 else 0
                eal_by_hazard[haz].append(share)

        self._eal_chart.update_chart(node_labels, eal_by_hazard)

        # Auto-select first row
        if sorted_sys_nodes:
            self._risk_table.selectRow(0)
            self._on_node_selected(0, 0, -1, -1)

    def _on_node_selected(self, row, col, prev_row, prev_col):
        """Show detailed per-element breakdown for the selected system node."""
        if not hasattr(self, "_aggregated_node_profiles"):
            return
        if row < 0 or row >= len(self._aggregated_node_profiles):
            return

        sys_node, plist = self._aggregated_node_profiles[row]
        sys_name = ""
        if self._state:
            sys_name = self._state.system_node_names.get(sys_node, _node_label(sys_node))

        lines = [
            tr("risk_panels.detail_header", name=sys_name, count=len(plist)),
            "=" * 60,
        ]

        # Aggregated summary
        max_risk = max(p.composite_risk for p in plist)
        total_eal = sum(p.expected_annual_loss for p in plist)
        lines.append(_report_line(tr("risk_panels.detail_max_composite_risk"),
                                  f"{max_risk:.4f}", indent=0, width=21))
        lines.append(_report_line(tr("risk_panels.detail_total_eal"),
                                  tr("risk_panels.usd_per_year", value=f"{total_eal:,.0f}"),
                                  indent=0, width=21))
        lines.append("")

        # Per-element detail
        for p in plist:
            lat, lon = p.coordinates
            lines.append(tr("risk_panels.detail_location",
                            lat=f"{lat:.4f}", lon=f"{lon:.4f}"))
            lines.append(_report_line(tr("risk_panels.detail_composite_risk"),
                                      f"{p.composite_risk:.4f}", width=19))
            lines.append(_report_line(
                _colon("EAL"), tr("risk_panels.usd_per_year",
                           value=f"{p.expected_annual_loss:,.0f}"), width=19))
            lines.append(_report_line(tr("risk_panels.detail_dominant_hazard"),
                                      hazard_label(p.dominant_hazard), width=19))

            lines.append("  " + tr("risk_panels.detail_hazard_intensities"))
            for haz, rp_im in p.hazard_intensities.items():
                for rp, im in sorted(rp_im.items()):
                    lines.append("    " + tr("risk_panels.detail_rp_im",
                                                   hazard=hazard_label(haz), rp=rp,
                                                   im=f"{im:.3f}"))

            lines.append("  " + tr("risk_panels.detail_failure_probabilities"))
            for comp, probs in p.component_failure_probs.items():
                for haz, prob in probs.items():
                    lines.append(f"    {component_label(comp)}/{hazard_label(haz)}: "
                                 f"P={prob:.4f}")
            lines.append("")

        self._detail_text.setText("\n".join(lines))


# =====================================================================
# Panel 5: Climate & Demand
# =====================================================================


class ClimateDemandsPanel(QWidget):
    """SSP pathway configuration and temperature-dependent demand adjustment."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._state: RiskWorkbenchState | None = None
        self._build_ui()

    def set_state(self, state: RiskWorkbenchState) -> None:
        self._state = state

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr("risk_panels.climate_intro")))

        splitter = QSplitter(Qt.Orientation.Horizontal)

        # ── Left: Controls ──
        left = QWidget()
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 0, 0)

        # SSP pathway checkboxes
        grp_ssp = QGroupBox(tr("risk_panels.ssp_pathways"))
        ssp_lay = QVBoxLayout(grp_ssp)
        self._ssp_checks: dict[str, QCheckBox] = {}
        for ssp in ["SSP1-2.6", "SSP2-4.5", "SSP3-7.0", "SSP5-8.5"]:
            cb = QCheckBox(ssp)
            cb.setChecked(ssp in ("SSP2-4.5", "SSP5-8.5"))
            self._ssp_checks[ssp] = cb
            ssp_lay.addWidget(cb)
        left_lay.addWidget(grp_ssp)

        # Year horizons
        grp_year = QGroupBox(tr("risk_panels.year_horizons"))
        year_lay = QVBoxLayout(grp_year)
        self._year_checks: dict[int, QCheckBox] = {}
        for yr in [2030, 2040, 2050, 2060, 2080, 2100]:
            cb = QCheckBox(str(yr))
            cb.setChecked(yr in (2030, 2050))
            self._year_checks[yr] = cb
            year_lay.addWidget(cb)
        left_lay.addWidget(grp_year)

        # Demand parameters
        grp_demand = QGroupBox(tr("risk_panels.demand_parameters"))
        demand_form = QFormLayout(grp_demand)

        self._spin_base_temp = QDoubleSpinBox()
        self._spin_base_temp.setRange(10.0, 30.0)
        self._spin_base_temp.setValue(24.0)   # RiskConfig defaults
        self._spin_base_temp.setSuffix(" \u00b0C")
        demand_form.addRow(tr("risk_panels.base_temperature"), self._spin_base_temp)

        self._spin_heat = QDoubleSpinBox()
        self._spin_heat.setRange(0.0, 20.0)
        self._spin_heat.setValue(0.5)
        self._spin_heat.setDecimals(1)
        self._spin_heat.setSuffix(" %/\u00b0C")
        demand_form.addRow(tr("risk_panels.heating_sensitivity"), self._spin_heat)

        self._spin_cool = QDoubleSpinBox()
        self._spin_cool.setRange(0.0, 20.0)
        self._spin_cool.setValue(2.5)
        self._spin_cool.setDecimals(1)
        self._spin_cool.setSuffix(" %/\u00b0C")
        demand_form.addRow(tr("risk_panels.cooling_sensitivity"), self._spin_cool)

        left_lay.addWidget(grp_demand)

        lbl_info = QLabel(tr("risk_panels.demand_sensitivity_info"))
        lbl_info.setWordWrap(True)
        lbl_info.setStyleSheet(_secondary_text_style())
        left_lay.addWidget(lbl_info)

        # Generate button
        self._btn_generate = QPushButton(tr("risk_panels.generate_climate"))
        self._btn_generate.setStyleSheet(_success_btn_style())
        self._btn_generate.clicked.connect(self._generate_scenarios)
        left_lay.addWidget(self._btn_generate)

        self._lbl_status = QLabel("")
        left_lay.addWidget(self._lbl_status)
        left_lay.addStretch()

        splitter.addWidget(left)

        # ── Right: Charts ──
        self._chart_tabs = QTabWidget()

        from esfex.visualization.workflows.risk_charts import (
            ClimateScenarioChart,
            DemandAdjustmentChart,
        )
        self._climate_chart = ClimateScenarioChart()
        self._chart_tabs.addTab(self._climate_chart, tr("risk_panels.tab_dt_ghi_wind"))

        self._demand_chart = DemandAdjustmentChart()
        self._chart_tabs.addTab(self._demand_chart, tr("risk_panels.tab_demand_adjustment"))

        splitter.addWidget(self._chart_tabs)
        splitter.setSizes([350, 650])
        layout.addWidget(splitter, 1)

    def on_enter(self):
        """Load existing climate scenarios if available."""
        pass

    def _generate_scenarios(self):
        if not self._state:
            return

        ssp_selected = [ssp for ssp, cb in self._ssp_checks.items() if cb.isChecked()]
        if not ssp_selected:
            QMessageBox.warning(self, tr("risk_panels.no_ssp_title"),
                                tr("risk_panels.no_ssp_msg"))
            return

        year_selected = [yr for yr, cb in self._year_checks.items() if cb.isChecked()]

        from esfex.models.hazard_assessment import ScenarioGenerator
        gen = ScenarioGenerator(self._state.fragility_library)
        scenarios = gen.generate_climate_scenarios(
            ssp_pathways=ssp_selected,
            year_horizons=year_selected,
        )

        self._state.climate_scenarios = scenarios
        self._state.scenarios_changed.emit()

        self._lbl_status.setText(tr("risk_panels.climate_generated", count=len(scenarios)))

        # Update climate chart
        self._climate_chart.update_chart(scenarios)

        # Update demand chart (compute demand multipliers from temperature deltas)
        base_temp = self._spin_base_temp.value()
        alpha_heat = self._spin_heat.value()
        alpha_cool = self._spin_cool.value()

        ssp_demands: dict[str, dict[int, float]] = {}
        for sc in scenarios:
            temp_delta = sc.get("temperature_delta", {})
            if temp_delta:
                demand_mult: dict[int, float] = {}
                for yr, dt in temp_delta.items():
                    # dt > 0 → warming → more cooling demand
                    # dt < 0 → cooling → more heating demand (rare in projections)
                    cooling_increase = (alpha_cool / 100.0) * max(0.0, dt)
                    heating_increase = (alpha_heat / 100.0) * max(0.0, -dt)
                    mult = 1.0 + cooling_increase + heating_increase
                    demand_mult[yr] = round(mult, 4)
                # Store in scenario dict (previously lost)
                sc["demand_scale"] = demand_mult
                ssp_demands[sc.get("name", "")] = demand_mult

        self._demand_chart.update_chart(ssp_demands)


# =====================================================================
# Panel 6: Scenario Tree
# =====================================================================


class ScenarioTreePanel(QWidget):
    """Browse, edit, and generate hazard + climate scenarios."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._state: RiskWorkbenchState | None = None
        self._worker: _ScenarioWorker | None = None
        self._build_ui()

    def set_state(self, state: RiskWorkbenchState) -> None:
        self._state = state

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr("risk_panels.scenario_tree_intro")))

        # ── Top controls ──
        controls = QHBoxLayout()

        controls.addWidget(QLabel(tr("risk_panels.max_total_label")))
        self._spin_max = QSpinBox()
        self._spin_max.setRange(5, 100)
        self._spin_max.setValue(20)
        controls.addWidget(self._spin_max)

        self._btn_generate = QPushButton(tr("risk_panels.generate_scenarios"))
        self._btn_generate.setStyleSheet(_warning_btn_style())
        self._btn_generate.clicked.connect(self._generate_scenarios)
        controls.addWidget(self._btn_generate)

        self._btn_reduce = QPushButton(tr("risk_panels.reduce_tree"))
        self._btn_reduce.clicked.connect(self._reduce_tree)
        controls.addWidget(self._btn_reduce)

        self._progress = QProgressBar()
        self._progress.setRange(0, 0)
        self._progress.setVisible(False)
        controls.addWidget(self._progress)

        controls.addStretch()
        layout.addLayout(controls)

        # ── Main: Splitter (table + charts) ──
        splitter = QSplitter(Qt.Orientation.Horizontal)

        # Left: Scenario table
        left = QWidget()
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 0, 0)

        self._scenario_table = QTableWidget()
        self._scenario_table.setColumnCount(7)
        self._scenario_table.setHorizontalHeaderLabels([
            tr("risk_panels.col_name"), tr("risk_panels.col_type"),
            tr("risk_panels.col_probability"), tr("risk_panels.col_hazard"),
            tr("risk_panels.col_nodes"), tr("risk_panels.col_max_damage"),
            tr("risk_panels.col_recovery_h"),
        ])
        self._scenario_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch
        )
        self._scenario_table.cellChanged.connect(self._on_prob_edited)
        left_lay.addWidget(self._scenario_table, 1)

        # Table buttons
        btn_row = QHBoxLayout()
        btn_add = QPushButton(tr("risk_panels.add_scenario"))
        btn_add.clicked.connect(self._add_manual_scenario)
        btn_row.addWidget(btn_add)
        btn_del = QPushButton(tr("risk_panels.delete_selected"))
        btn_del.clicked.connect(self._delete_scenario)
        btn_row.addWidget(btn_del)
        btn_row.addStretch()
        self._lbl_no_event = QLabel(tr("risk_panels.no_event_probability", value="1.0000"))
        self._lbl_no_event.setToolTip(tr("risk_panels.no_event_probability_tip"))
        self._lbl_no_event.setStyleSheet("font-weight: bold;")
        btn_row.addWidget(self._lbl_no_event)
        left_lay.addLayout(btn_row)

        splitter.addWidget(left)

        # Right: Charts
        self._chart_tabs = QTabWidget()

        from esfex.visualization.workflows.risk_charts import (
            ScenarioTreeChart,
            ProbabilityPieChart,
        )
        self._tree_chart = ScenarioTreeChart()
        self._chart_tabs.addTab(self._tree_chart, tr("risk_panels.tab_scenario_tree"))

        self._pie_chart = ProbabilityPieChart()
        self._chart_tabs.addTab(self._pie_chart, tr("risk_panels.tab_probabilities"))

        splitter.addWidget(self._chart_tabs)
        splitter.setSizes([500, 500])
        layout.addWidget(splitter, 1)

    def on_enter(self):
        """Refresh scenario table from state."""
        self._refresh_table()

    def _generate_scenarios(self):
        if not self._state:
            return
        if not self._state.risk_profiles:
            QMessageBox.warning(self, tr("risk_panels.no_risk_profiles_title"),
                                tr("risk_panels.no_risk_profiles_msg"))
            return

        # Use real generator/battery maps from system extraction
        generator_map = self._state.generator_map
        battery_map = self._state.battery_map
        if not generator_map:
            # Fallback: one generic generator per node
            n_nodes = len(self._state.node_coordinates)
            generator_map = {f"gen_{i}": (i, "solar_pv") for i in range(n_nodes)}
            battery_map = {}

        from esfex.models.hazard_assessment import ScenarioGenerator
        gen = ScenarioGenerator(
            self._state.fragility_library,
            restoration_days=self._state.restoration_days,
        )

        self._progress.setVisible(True)
        self._btn_generate.setEnabled(False)

        self._worker = _ScenarioWorker(
            gen, self._state.risk_profiles,
            generator_map, battery_map, self._state.element_capacity_mw,
        )
        self._worker.finished.connect(self._on_scenarios_done)
        self._worker.error.connect(self._on_scenario_error)
        self._worker.start()

    def _on_scenarios_done(self, scenarios):
        self._progress.setVisible(False)
        self._btn_generate.setEnabled(True)
        if not self._state:
            return

        self._state.hazard_scenarios = scenarios
        self._state.scenarios_changed.emit()
        self._refresh_table()
        self._update_charts()

    def _on_scenario_error(self, msg):
        self._progress.setVisible(False)
        self._btn_generate.setEnabled(True)
        QMessageBox.critical(self, tr("risk_panels.scenario_error"), msg)

    def _reduce_tree(self):
        """Keep the most probable hazard events up to the limit."""
        if not self._state:
            return
        from esfex.models.hazard_assessment import ScenarioGenerator
        gen = ScenarioGenerator(self._state.fragility_library)
        climate, hazard = gen.build_scenario_tree(
            self._state.climate_scenarios,
            self._state.hazard_scenarios,
            max_scenarios=self._spin_max.value(),
        )
        self._state.climate_scenarios = climate
        self._state.hazard_scenarios = hazard
        self._state.scenarios_changed.emit()
        self._refresh_table()
        self._update_charts()

    def _refresh_table(self):
        if not self._state:
            return

        all_scenarios = []
        for sc in self._state.climate_scenarios:
            all_scenarios.append(("climate", sc))
        for sc in self._state.hazard_scenarios:
            all_scenarios.append(("hazard", sc))

        self._scenario_table.blockSignals(True)
        self._scenario_table.setRowCount(len(all_scenarios))

        for r, (stype, sc) in enumerate(all_scenarios):
            self._scenario_table.setItem(r, 0, QTableWidgetItem(sc.get("name", "")))
            self._scenario_table.setItem(r, 1, QTableWidgetItem(
                tr("risk_panels.scenario_type_climate") if stype == "climate"
                else tr("risk_panels.scenario_type_hazard")))

            # Editable probability
            prob_item = QTableWidgetItem(f"{sc.get('probability', 0):.6f}")
            prob_item.setFlags(prob_item.flags() | Qt.ItemFlag.ItemIsEditable)
            self._scenario_table.setItem(r, 2, prob_item)

            haz = sc.get("hazard_type")
            self._scenario_table.setItem(r, 3, QTableWidgetItem(
                hazard_label(haz) if haz else sc.get("ssp_pathway", "")))
            nodes = sc.get("affected_nodes", [])
            self._scenario_table.setItem(r, 4, QTableWidgetItem(
                str(len(nodes)) if nodes else tr("risk_panels.all_nodes_cell")))
            dmg = sc.get("damage_fraction", {})
            max_dmg = max(dmg.values()) if dmg else 0.0
            self._scenario_table.setItem(r, 5, QTableWidgetItem(f"{max_dmg:.2%}"))
            # Editable recovery (hours) of a hazard scenario
            rec = sc.get("recovery_hours", "")
            rec_item = QTableWidgetItem(
                f"{float(rec):.1f}" if isinstance(rec, (int, float)) else "")
            if stype == "hazard":
                rec_item.setFlags(rec_item.flags() | Qt.ItemFlag.ItemIsEditable)
            else:
                rec_item.setFlags(rec_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self._scenario_table.setItem(r, 6, rec_item)

        self._scenario_table.blockSignals(False)
        self._all_scenarios = all_scenarios
        self._update_no_event()

    def _on_prob_edited(self, row, col):
        """Probability (column 2) or recovery hours (column 6) typed in."""
        if col not in (2, 6) or not self._state:
            return
        if row >= len(self._all_scenarios):
            return
        try:
            value = float(self._scenario_table.item(row, col).text())
        except (ValueError, AttributeError):
            return
        stype, sc = self._all_scenarios[row]
        if col == 2:
            sc["probability"] = max(0.0, min(1.0, value))
        elif stype == "hazard":
            sc["recovery_hours"] = max(0.0, min(8760.0, value))
        self._update_no_event()
        self._state.scenarios_changed.emit()

    def _update_no_event(self):
        """Probability of a year without any event (RISK-24): shown, and
        given to the baseline entry when the list has one."""
        if not self._state:
            return
        from esfex.models.hazard_assessment import (
            BASELINE_SCENARIO,
            no_event_probability,
        )
        p0 = no_event_probability(self._state.hazard_scenarios)
        for sc in self._state.hazard_scenarios:
            if sc.get("name") == BASELINE_SCENARIO:
                sc["probability"] = round(p0, 6)
        self._lbl_no_event.setText(
            tr("risk_panels.no_event_probability", value=f"{p0:.4f}"))

    def _add_manual_scenario(self):
        """Add a manually-defined scenario.

        Its recovery is the restoration of a generation facility after
        complete damage, 65 days (Hazus 6.1 Table 8-27); the user can type
        other hours in the table.
        """
        if not self._state:
            return
        from esfex.models.hazard_assessment import MANUAL_SCENARIO_RECOVERY_HOURS
        n = len(self._state.hazard_scenarios)
        self._state.hazard_scenarios.append({
            "name": f"manual_scenario_{n}",
            "probability": 0.01,
            "hazard_type": "earthquake",
            "affected_nodes": [],
            "damage_fraction": {},
            "recovery_hours": MANUAL_SCENARIO_RECOVERY_HOURS,
            "intensity_measure": 0.0,
            "description": "Manually created scenario",
        })
        self._state.scenarios_changed.emit()
        self._refresh_table()

    def _delete_scenario(self):
        """Delete selected scenario."""
        row = self._scenario_table.currentRow()
        if row < 0 or row >= len(self._all_scenarios) or not self._state:
            return
        stype, sc = self._all_scenarios[row]
        if stype == "hazard":
            if sc in self._state.hazard_scenarios:
                self._state.hazard_scenarios.remove(sc)
        else:
            if sc in self._state.climate_scenarios:
                self._state.climate_scenarios.remove(sc)
        self._state.scenarios_changed.emit()
        self._refresh_table()
        self._update_charts()

    def _update_charts(self):
        if not self._state:
            return
        self._tree_chart.update_chart(
            self._state.climate_scenarios,
            self._state.hazard_scenarios,
        )
        # Pie chart
        all_sc = self._state.climate_scenarios + self._state.hazard_scenarios
        names = [sc.get("name", "?") for sc in all_sc]
        probs = [sc.get("probability", 0) for sc in all_sc]
        self._pie_chart.update_chart(names, probs)


# =====================================================================
# Panel 7: Export & Apply
# =====================================================================


class ExportApplyPanel(QWidget):
    """Summary dashboard, configuration export, and apply to model."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._state: RiskWorkbenchState | None = None
        self._map_widget = None
        self._model = None
        self._all_states: dict = {}
        self._config_provider = None
        self._build_ui()

    def set_state(self, state: RiskWorkbenchState) -> None:
        self._state = state

    def set_context(self, map_widget, model, all_states, config_provider=None):
        self._map_widget = map_widget
        self._model = model
        self._all_states = all_states
        self._config_provider = config_provider

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr("risk_panels.export_intro")))

        # Summary text
        self._summary = QTextEdit()
        self._summary.setReadOnly(True)
        self._summary.setStyleSheet(_mono_text_style())
        layout.addWidget(self._summary, 1)

        # Buttons
        btn_row = QHBoxLayout()

        btn_csv = QPushButton(tr("risk_panels.export_eal_csv"))
        btn_csv.clicked.connect(self._export_csv)
        btn_row.addWidget(btn_csv)

        btn_json = QPushButton(tr("risk_panels.export_state_json"))
        btn_json.clicked.connect(self._export_json)
        btn_row.addWidget(btn_json)

        btn_yaml = QPushButton(tr("risk_panels.export_config_yaml"))
        btn_yaml.clicked.connect(self._export_yaml)
        btn_row.addWidget(btn_yaml)

        btn_report = QPushButton(tr("risk_panels.iso_report_html"))
        btn_report.setStyleSheet(_action_btn_style())
        btn_report.clicked.connect(self._export_iso_report)
        btn_row.addWidget(btn_report)

        btn_row.addStretch()
        layout.addLayout(btn_row)

    def on_enter(self):
        """Refresh summary."""
        self._generate_summary()

    def _generate_summary(self):
        if not self._state:
            return
        s = self._state
        line = _report_line

        def usd_yr(v):
            return tr("risk_panels.usd_per_year", value=f"{v:,.0f}")

        lines = [
            "=" * 60,
            "  " + tr("risk_panels.sum_title"),
            "=" * 60,
            "",
            tr("risk_panels.sum_section_site"),
            line(tr("risk_panels.sum_nodes_detected"), len(s.node_coordinates)),
            line(tr("risk_panels.sum_hazard_maps"), len(s.hazard_maps)),
            "",
            tr("risk_panels.sum_section_params"),
            line(tr("risk_panels.sum_combination_method"),
                 _method_label(s.combination_method)),
            line(tr("risk_panels.sum_risk_measure"),
                 _measure_label(s.risk_measure)),
            line(_colon("CVaR \u03b1"), f"{s.cvar_alpha:.2f}"),
            line(_colon("CVaR \u03bb"), f"{s.cvar_lambda:.2f}"),
            "",
            tr("risk_panels.sum_section_fragility"),
            line(tr("risk_panels.sum_total_curves"), len(s.fragility_library.get_all_curves())),
            line(tr("risk_panels.sum_component_types"), len(s.fragility_library.component_types)),
            line(tr("risk_panels.sum_hazard_types"), len(s.fragility_library.hazard_types)),
            "",
            tr("risk_panels.sum_section_profiles"),
            line(tr("risk_panels.sum_assessed_nodes"), len(s.risk_profiles)),
        ]

        if s.risk_profiles:
            risks = [p.composite_risk for p in s.risk_profiles]
            eals = [p.expected_annual_loss for p in s.risk_profiles]
            lines.extend([
                line(tr("risk_panels.sum_risk_range"), f"{min(risks):.4f} — {max(risks):.4f}"),
                line(tr("risk_panels.sum_total_eal"), usd_yr(sum(eals))),
                line(tr("risk_panels.sum_mean_eal"), usd_yr(np.mean(eals))),
            ])

        lines.extend([
            "",
            tr("risk_panels.sum_section_scenarios"),
            line(tr("risk_panels.sum_climate_scenarios"), len(s.climate_scenarios)),
            line(tr("risk_panels.sum_hazard_scenarios"), len(s.hazard_scenarios)),
        ])

        if s.climate_scenarios:
            names = [sc.get("name", "") for sc in s.climate_scenarios]
            lines.append(line(tr("risk_panels.sum_ssp_pathways"), ", ".join(names)))

        if s.hazard_scenarios:
            from esfex.models.hazard_assessment import no_event_probability
            lines.append(line(tr("risk_panels.sum_no_event_probability"),
                              f"{no_event_probability(s.hazard_scenarios):.4f}"))

        # Risk evaluation
        evaluations = getattr(s, "risk_evaluations", [])
        if evaluations:
            intolerable = sum(1 for e in evaluations if getattr(e, "action_required", False))
            lines.extend([
                "",
                tr("risk_panels.sum_section_evaluation"),
                line(tr("risk_panels.sum_nodes_evaluated"), len(evaluations)),
                line(tr("risk_panels.sum_intolerable_nodes"), intolerable),
            ])

        # System metrics (recomputed: the scenarios may have been edited)
        rm = update_resilience_metrics(s) if s.hazard_scenarios else None
        if rm:
            lines.extend([
                "",
                tr("risk_panels.sum_section_resilience"),
                tr("risk_panels.sum_demand_year")
                if s.hourly_demand_mw is not None
                else tr("risk_panels.sum_no_demand"),
                tr("risk_panels.sum_nameplate_note"),
                line(tr("risk_panels.sum_annual_demand"),
                     tr("risk_panels.mwh_per_year", value=f"{rm.annual_demand_mwh:,.0f}")),
                line(tr("risk_panels.sum_peak_demand"), f"{rm.peak_demand_mw:,.1f} MW"),
                line(tr("risk_panels.sum_intact_capacity"),
                     f"{rm.intact_capacity_mw:,.1f} MW"),
                line(_colon("LOLE"), tr("risk_panels.hours_per_year",
                                        value=f"{rm.lole_hours:,.3f}")),
                line(_colon("LOLP"), f"{rm.lolp:.6f}"),
                line(_colon("EENS"), tr("risk_panels.mwh_per_year", value=f"{rm.eens_mwh:,.1f}")),
            ])
            if rm.scenarios:
                lines.append("")
                lines.append(tr("risk_panels.sum_scenario_header"))
                for sc in rm.scenarios:
                    lines.append(tr(
                        "risk_panels.sum_scenario_row", name=sc.name,
                        prob=f"{sc.probability:.6f}", drop=f"{sc.drop_mw:,.1f}",
                        share=f"{100 * sc.drop_share:.1f}",
                        hours=f"{sc.duration_hours:,.1f}"))

        self._summary.setText("\n".join(lines))

    def _export_csv(self):
        if not self._state or not self._state.risk_profiles:
            QMessageBox.warning(self, tr("risk_panels.no_data_title"),
                                tr("risk_panels.run_assessment_first"))
            return
        path, _ = QFileDialog.getSaveFileName(
            self, tr("risk_panels.export_eal_title"), "risk_eal.csv",
            tr("risk_panels.filter_csv"))
        if not path:
            return
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["node", "composite_risk", "eal_usd_yr",
                         "dominant_hazard", "lat", "lon"])
            for p in self._state.risk_profiles:
                lat, lon = p.coordinates
                w.writerow([p.node_index, f"{p.composite_risk:.4f}",
                            f"{p.expected_annual_loss:.0f}",
                            p.dominant_hazard, lat, lon])

    def _export_json(self):
        if not self._state:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, tr("risk_panels.export_state_title"), "risk_state.json",
            tr("risk_panels.filter_json"))
        if not path:
            return
        s = self._state
        data = {
            "node_coordinates": s.node_coordinates,
            "combination_method": s.combination_method,
            "risk_measure": s.risk_measure,
            "cvar_alpha": s.cvar_alpha,
            "cvar_lambda": s.cvar_lambda,
            "climate_scenarios": s.climate_scenarios,
            "hazard_scenarios": s.hazard_scenarios,
            "risk_profiles": [
                {
                    "node_index": p.node_index,
                    "composite_risk": p.composite_risk,
                    "expected_annual_loss": p.expected_annual_loss,
                    "dominant_hazard": p.dominant_hazard,
                }
                for p in s.risk_profiles
            ],
            "fragility_curves": [
                {
                    "component_type": c.component_type,
                    "hazard_type": c.hazard_type,
                    "damage_state": c.damage_state,
                    "im_median": c.im_median,
                    "beta": c.beta,
                    "source": c.source,
                }
                for c in s.fragility_library.get_all_curves()
            ],
        }
        metrics = update_resilience_metrics(s) if s.hazard_scenarios else None
        if metrics is not None:
            import dataclasses
            data["resilience_metrics"] = dataclasses.asdict(metrics)
        with open(path, "w") as f:
            json.dump(data, f, indent=2, default=str)

    def _export_yaml(self):
        if not self._state:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, tr("risk_panels.export_yaml_title"), "risk_config.yaml",
            tr("risk_panels.filter_yaml"))
        if not path:
            return
        s = self._state
        # Build YAML-compatible dict
        config = {
            "risk": {
                "enabled": True,
                "risk_measure": s.risk_measure,
                "cvar_alpha": s.cvar_alpha,
                "cvar_lambda": s.cvar_lambda,
                "combination_method": s.combination_method,
                "climate_scenarios": s.climate_scenarios,
                "hazard_scenarios": s.hazard_scenarios,
            }
        }
        try:
            import yaml
            with open(path, "w") as f:
                yaml.dump(config, f, default_flow_style=False, sort_keys=False)
        except ImportError:
            # Fallback to JSON
            with open(path, "w") as f:
                json.dump(config, f, indent=2, default=str)

    def _apply(self):
        """Apply risk configuration to the GUI model."""
        logger.info(
            "Apply called: state=%s, model=%s, all_states=%d",
            self._state is not None, self._model is not None,
            len(self._all_states),
        )
        if not self._state:
            QMessageBox.warning(self, tr("common.apply"),
                                tr("risk_panels.apply_no_state"))
            return
        if not self._model:
            QMessageBox.warning(self, tr("common.apply"),
                                tr("risk_panels.apply_no_model"))
            return

        s = self._state
        gs = self._model.global_settings

        gs.risk_enabled = True
        gs.risk_measure = s.risk_measure
        gs.risk_cvar_alpha = s.cvar_alpha
        gs.risk_cvar_lambda = s.cvar_lambda
        gs.risk_combination_method = s.combination_method

        # Persist climate and hazard scenarios
        gs.risk_climate_scenarios = list(s.climate_scenarios)
        gs.risk_hazard_scenarios = list(s.hazard_scenarios)

        from esfex.models.hazard_assessment import CompositeRiskAssessment
        assessment = CompositeRiskAssessment(
            s.fragility_library, s.combination_method,
            s.risk_measure, s.cvar_alpha, s.cvar_lambda,
            restoration_days=s.restoration_days,
        )

        # Candidate technologies: one coefficient per node of each system,
        # written into the loaded configuration's technologies, which the
        # project file saves (RISK-17b at each node's centroid)
        config = self._config_provider() if self._config_provider else None
        n_techs = 0
        if config is not None and s.hazard_maps:
            n_techs = apply_technology_risk_coefficients(s, config, assessment)

        # Compute and persist per-element risk coefficients
        if s.risk_profiles and (s.generator_map or s.battery_map):
            gen_coeffs, bat_coeffs = assessment.compute_risk_coefficients(
                s.risk_profiles, s.generator_map, s.battery_map,
            )
            gs.risk_coefficients = {**gen_coeffs, **bat_coeffs}

            # Write coefficients to individual generator/battery instances
            for sys_state in self._all_states.values():
                for inst_id, gen_inst in getattr(sys_state, "generators", {}).items():
                    if inst_id in gen_coeffs:
                        gen_inst.risk_coefficient = gen_coeffs[inst_id]
                for inst_id, bat_inst in getattr(sys_state, "batteries", {}).items():
                    if inst_id in bat_coeffs:
                        bat_inst.risk_coefficient = bat_coeffs[inst_id]

            logger.info(
                "Applied risk coefficients: %d generators, %d batteries, "
                "%d technologies",
                len(gen_coeffs), len(bat_coeffs), n_techs,
            )
        else:
            gs.risk_coefficients = {}

        self._model.globalSettingsUpdated.emit()

        # Pass risk data to the ResultsPanel for map rendering
        if self._map_widget and s.risk_profiles:
            all_coeffs = gs.risk_coefficients or {}
            risk_data = []
            for p in s.risk_profiles:
                lat, lon = p.coordinates
                if lat == 0 and lon == 0:
                    continue
                elements_here = []
                for gk, (ni, ct) in s.generator_map.items():
                    if ni == p.node_index:
                        elements_here.append(gk)
                for bk, (ni, ct) in s.battery_map.items():
                    if ni == p.node_index:
                        elements_here.append(bk)
                coeffs = [all_coeffs.get(e, 1.0) for e in elements_here]
                avg_coeff = sum(coeffs) / len(coeffs) if coeffs else 1.0
                risk_data.append({
                    "lat": lat, "lng": lon,
                    "risk_coefficient": avg_coeff,
                    "eal": p.expected_annual_loss,
                    "composite_risk": p.composite_risk,
                    "dominant_hazard": p.dominant_hazard,
                    "label": f"({lat:.3f}, {lon:.3f})",
                    "elements": ", ".join(elements_here[:4]),
                })

            # Find ResultsPanel via map_widget parent chain
            widget = self._map_widget
            while widget:
                results_panel = getattr(widget, "_results_panel", None)
                if results_panel and hasattr(results_panel, "set_risk_data"):
                    results_panel.set_risk_data(risk_data)
                    logger.info("Risk data sent to ResultsPanel (%d locations)", len(risk_data))
                    break
                widget = widget.parent() if hasattr(widget, "parent") else None

        n_coeffs = len(gs.risk_coefficients) if hasattr(gs, "risk_coefficients") else 0
        QMessageBox.information(
            self, tr("risk_panels.applied_title"),
            tr("risk_panels.applied_msg", n_coeffs=n_coeffs, n_techs=n_techs,
               n_climate=len(s.climate_scenarios), n_hazard=len(s.hazard_scenarios),
               measure=_measure_label(s.risk_measure)),
        )

    def _export_iso_report(self):
        """Generate ISO 31000-compliant HTML report."""
        if not self._state:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, tr("risk_panels.save_iso_report_title"), "risk_report.html",
            tr("risk_panels.filter_html"))
        if not path:
            return

        s = self._state
        state_dict = {
            "node_coordinates": s.node_coordinates,
            "hazard_maps": s.hazard_maps,
            "combination_method": s.combination_method,
            "risk_measure": s.risk_measure,
            "cvar_alpha": s.cvar_alpha,
            "cvar_lambda": s.cvar_lambda,
            "risk_profiles": [
                {
                    "node_index": p.node_index,
                    "composite_risk": p.composite_risk,
                    "expected_annual_loss": p.expected_annual_loss,
                    "dominant_hazard": p.dominant_hazard,
                }
                for p in s.risk_profiles
            ],
            "climate_scenarios": s.climate_scenarios,
            "hazard_scenarios": s.hazard_scenarios,
            "fragility_library": s.fragility_library,
        }

        from esfex.models.hazard_assessment import ISOReportGenerator
        gen = ISOReportGenerator()
        html = gen.generate_html(
            state_dict=state_dict,
            risk_evaluations=getattr(s, "risk_evaluations", None),
            resilience_metrics=(
                update_resilience_metrics(s) if s.hazard_scenarios else None),
            mc_result=getattr(s, "mc_result", None),
        )
        with open(path, "w", encoding="utf-8") as f:
            f.write(html)
        QMessageBox.information(
            self, tr("risk_panels.report_generated_title"),
            tr("risk_panels.report_saved_msg", path=path),
        )


# =====================================================================
# WIZARD STEP 1: Hazard Assessment (combines Site & HazardData)
# =====================================================================


class HazardAssessmentPanel(QWidget):
    """Step 1: Fetch multi-hazard intensity data for all system nodes.

    Single unified panel for hazard data acquisition. Shows detected
    nodes, fetches all 7 hazard types from public APIs, and displays
    results (IM exceedance curves and node comparison heatmap).
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._state = None
        self._build_ui()

    def set_state(self, state):
        self._state = state
        self._hazard_panel.set_state(state)

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self._hazard_panel = HazardDataPanel()
        layout.addWidget(self._hazard_panel, 1)

    def on_enter(self):
        if hasattr(self._hazard_panel, "on_enter"):
            self._hazard_panel.on_enter()


# =====================================================================
# WIZARD STEP 2: Risk Analysis (combines Dashboard + Fragility)
# =====================================================================


class RiskAnalysisPanel(QWidget):
    """Step 2: Run composite risk assessment and compute risk coefficients.

    The Risk Dashboard is the main view. The Fragility Library editor
    is available as a secondary tab for advanced users who need to
    review or modify fragility curve parameters.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._state = None
        self._build_ui()

    def set_state(self, state):
        self._state = state
        self._dashboard.set_state(state)
        self._fragility.set_state(state)

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr("risk_panels.step_risk_intro")))

        self._tabs = QTabWidget()
        self._tabs.currentChanged.connect(self._on_inner_tab_changed)

        self._dashboard = RiskDashboardPanel()
        self._tabs.addTab(self._dashboard, tr("risk_panels.tab_risk_dashboard"))

        self._fragility = FragilityLibraryPanel()
        self._tabs.addTab(self._fragility, tr("risk_panels.tab_fragility_library"))

        layout.addWidget(self._tabs, 1)

    def _on_inner_tab_changed(self, index: int):
        """Call on_enter for the inner panel that just became active."""
        widget = self._tabs.widget(index)
        if widget and hasattr(widget, "on_enter"):
            widget.on_enter()

    def on_enter(self):
        if hasattr(self._dashboard, "on_enter"):
            self._dashboard.on_enter()


# =====================================================================
# WIZARD STEP 3: Scenarios (combines Climate & ScenarioTree)
# =====================================================================


class ScenariosPanel(QWidget):
    """Step 3: Configure climate and hazard scenarios.

    Climate scenarios define SSP pathways with temperature, GHI, and
    wind speed deltas. Hazard scenarios define discrete disaster events
    with per-element damage fractions. Both feed the resilience metrics
    and the exports; the optimization does not read them (risk reaches
    it only through each element's risk coefficient).
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._state = None
        self._build_ui()

    def set_state(self, state):
        self._state = state
        self._climate.set_state(state)
        self._scenarios.set_state(state)

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr("risk_panels.step_scenarios_intro")))

        self._tabs = QTabWidget()
        self._tabs.currentChanged.connect(self._on_inner_tab_changed)

        self._climate = ClimateDemandsPanel()
        self._tabs.addTab(self._climate, tr("risk_panels.tab_climate_demand"))

        self._scenarios = ScenarioTreePanel()
        self._tabs.addTab(self._scenarios, tr("risk_panels.tab_hazard_scenarios"))

        layout.addWidget(self._tabs, 1)

    def _on_inner_tab_changed(self, index: int):
        widget = self._tabs.widget(index)
        if widget and hasattr(widget, "on_enter"):
            widget.on_enter()

    def on_enter(self):
        if hasattr(self._climate, "on_enter"):
            self._climate.on_enter()


# =====================================================================
# WIZARD STEP 4: Results & Export (wraps ExportApply)
# =====================================================================


class ResultsExportPanel(QWidget):
    """Step 4: Review results summary and export in multiple formats.

    Provides a complete summary of the risk analysis, export options
    (CSV, JSON, YAML, ISO 31000 HTML report), and the Apply action
    that writes risk coefficients and scenarios to the system config.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._state = None
        self._build_ui()

    def set_state(self, state):
        self._state = state
        self._export_panel.set_state(state)

    def set_context(self, map_widget, model, all_states, config_provider=None):
        self._export_panel.set_context(map_widget, model, all_states,
                                       config_provider)

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr("risk_panels.step_results_intro")))

        self._export_panel = ExportApplyPanel()
        layout.addWidget(self._export_panel, 1)

    def on_enter(self):
        if hasattr(self._export_panel, "on_enter"):
            self._export_panel.on_enter()

    def _apply(self):
        """Delegate to the inner export panel."""
        if hasattr(self._export_panel, "_apply"):
            self._export_panel._apply()
