"""Step widgets for the Grid Builder wizard.

Each step is a QWidget displayed in the wizard's QStackedWidget.
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from esfex.visualization.i18n import tr
from esfex.visualization.ui_scale import scale_qss_fonts

if TYPE_CHECKING:
    from esfex.visualization.data.gui_model import GuiNodeDemand, GuiSystemState

logger = logging.getLogger(__name__)


# MW of generator capacity to require per kV of the network's minimum voltage.
# Generation interconnects at a voltage matched to its size — sub-MW rooftop PV
# on LV feeders, tens of MW at 66–132 kV sub-transmission, hundreds of MW at
# 220–500 kV. Modelling a distribution-scale plant (e.g. a 1.7 MW solar farm)
# as a node on a ≥110 kV transmission grid it never physically touches just
# creates a stranded island, so the capacity floor tracks the voltage floor.
# 0.3 MW/kV anchors 110 kV → ~33 MW / 220 kV → ~66 MW, deliberately on the low
# side so real transmission plants are never excluded.
_MIN_CAPACITY_MW_PER_KV = 0.3


def suggested_min_capacity_mw(min_voltage_kv: float) -> float:
    """Generator capacity floor proportional to the network's minimum voltage.

    See :data:`_MIN_CAPACITY_MW_PER_KV`. Returns a tidy rounded value (whole MW
    below 10 MW, nearest 5 MW above) so the spin box shows an intentional
    number rather than e.g. 19.8 MW.
    """
    if min_voltage_kv <= 0:
        return 1.0
    raw = _MIN_CAPACITY_MW_PER_KV * float(min_voltage_kv)
    if raw < 10:
        return max(1.0, round(raw))
    return round(raw / 5.0) * 5.0


# =====================================================================
# Step 1: Region & Fetch (combined domain + sources + fetch)
# =====================================================================


# Display label of each fetched feature type (the fetch summary).
_FEATURE_TYPE_KEYS = {
    "substation": "grid_builder.type_substations",
    "generator": "grid_builder.type_generators",
    "battery": "grid_builder.type_batteries",
    "line": "grid_builder.type_lines",
    "transformer": "grid_builder.type_transformers",
    "converter": "grid_builder.type_converters",
    "fuel_entry": "grid_builder.type_fuel_entries",
    "fuel_storage": "grid_builder.type_fuel_storage",
    "road": "grid_builder.type_roads",
}


class GridMappingSourceFetchStep(QWidget):
    """Define region, configure data sources, and fetch in one step."""

    fetchFinished = Signal()  # all fetchers done

    def __init__(self, map_widget=None, parent=None, geo_assets_provider=None):
        super().__init__(parent)
        self._map_widget = map_widget
        self._geo_assets_provider = geo_assets_provider
        self._features: list = []
        self._fetchers: list = []
        self._finalize_worker = None
        self._fetch_t0: float = 0.0
        self._pending: int = 0
        self._errors: list[str] = []
        self._polygon: list[tuple[float, float]] = []
        self._bounds: Optional[tuple[float, float, float, float]] = None

        outer_layout = QVBoxLayout(self)
        outer_layout.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)

        scroll_content = QWidget()
        layout = QVBoxLayout(scroll_content)

        # Wrapped, like every long text here: an unwrapped label sets the
        # page's minimum width, and the page then ran past the wizard.
        intro = QLabel(tr("grid_builder.b_step_1_region_fetch_b"))
        intro.setWordWrap(True)
        layout.addWidget(intro)

        # ── Region ──
        region_group = QGroupBox(tr("grid_builder.region"))
        region_lay = QVBoxLayout(region_group)
        region_hint = QLabel(tr("grid_builder.define_the_extraction_area_draw_a"))
        region_hint.setWordWrap(True)
        region_lay.addWidget(region_hint)
        # Standard two-column domain selector: draw a polygon OR apply a GeoAsset.
        from esfex.visualization.workflows._domain_definition import (
            DomainDefinitionWidget,
        )
        self._domain = DomainDefinitionWidget(
            self._map_widget, self._geo_assets_provider
        )
        self._domain.domainChanged.connect(self._on_domain_changed)
        region_lay.addWidget(self._domain)

        layout.addWidget(region_group)

        # ── Data Sources ──
        # Two columns (a single row overflowed the wizard in longer
        # languages): all three are enabled by default because combining them
        # (OSM topology + plant databases) gives the most complete network
        # in general.
        src_group = QGroupBox(tr("grid_builder.data_sources"))
        src_lay = QGridLayout(src_group)

        self._chk_osm = QCheckBox(tr("grid_builder.openstreetmap_overpass_api"))
        self._chk_osm.setChecked(True)
        self._chk_osm.setToolTip(
            tr("grid_builder.substations_generators_transmission_lines_transf")
        )
        src_lay.addWidget(self._chk_osm, 0, 0)

        self._chk_wri = QCheckBox(tr("grid_builder.wri_global_power_plant_database"))
        self._chk_wri.setChecked(True)
        self._chk_wri.setToolTip(
            tr("grid_builder.30_000_power_plants_worldwide_with")
        )
        src_lay.addWidget(self._chk_wri, 0, 1)

        self._chk_gem = QCheckBox(tr("grid_builder.gem_global_power_plants_2025"))
        self._chk_gem.setChecked(True)
        self._chk_gem.setToolTip(
            tr("grid_builder.global_energy_monitor_power_plant_database")
        )
        src_lay.addWidget(self._chk_gem, 1, 0)

        layout.addWidget(src_group)

        # ── Settings: Filters | Bus strategy, then Element types (2 cols) ──
        # Two columns: four side by side overflowed the wizard in longer
        # languages (834 px in Spanish).
        settings_group = QGroupBox(tr("grid_builder.settings"))
        settings_grid = QGridLayout(settings_group)
        for c in range(2):
            settings_grid.setColumnStretch(c, 1)

        _hdr_style = "font-weight: bold; padding-bottom: 2px;"

        # Column 1 — Filters
        col_filters_hdr = QLabel(tr("grid_builder.filters"))
        col_filters_hdr.setStyleSheet(_hdr_style)
        settings_grid.addWidget(col_filters_hdr, 0, 0)

        filter_widget = QWidget()
        filter_form = QFormLayout(filter_widget)
        filter_form.setContentsMargins(0, 0, 0, 0)

        # Decimal: standard levels such as 13.8 and 34.5 kV are not whole
        # numbers, so a whole-kV field could not sit just at or above them.
        self._spin_min_voltage = QDoubleSpinBox()
        self._spin_min_voltage.setRange(10.0, 750.0)
        self._spin_min_voltage.setDecimals(1)
        # The floor differs between systems: 30 kV keeps the subtransmission
        # that is the grid of small systems (Puerto Rico's 38 kV, Japan's
        # 33 kV) and leaves distribution out. The fetch summary lists what the
        # floor leaves out, per level, so a raised floor shows its cost.
        self._spin_min_voltage.setValue(30.0)
        self._spin_min_voltage.setSuffix(" kV")
        self._spin_min_voltage.setToolTip(
            tr("grid_builder.minimum_voltage_for_substations_and_lines")
        )
        filter_form.addRow(tr("grid_builder.min_voltage_label"), self._spin_min_voltage)

        self._spin_min_capacity = QDoubleSpinBox()
        self._spin_min_capacity.setRange(0.0, 10000.0)
        # Default scales with the minimum voltage: a distribution-scale plant on
        # a transmission grid it never touches only produces a stranded island.
        self._spin_min_capacity.setValue(
            suggested_min_capacity_mw(self._spin_min_voltage.value())
        )
        self._spin_min_capacity.setDecimals(1)
        self._spin_min_capacity.setSuffix(" MW")
        self._spin_min_capacity.setToolTip(
            tr("grid_builder.minimum_generator_capacity_set_to_0")
        )
        filter_form.addRow(tr("grid_builder.min_gen_capacity_label"), self._spin_min_capacity)

        # Keep the capacity floor proportional to the voltage floor until the
        # user overrides it by hand: raising Min voltage (a more transmission-
        # focused grid) auto-raises the suggested Min gen capacity, but a manual
        # edit pins the value and stops the auto-tracking.
        self._min_cap_user_edited = False
        self._spin_min_capacity.valueChanged.connect(self._on_min_cap_edited)
        self._spin_min_voltage.valueChanged.connect(self._on_min_voltage_changed)
        settings_grid.addWidget(filter_widget, 1, 0)

        # Rows 2–3 — Element Types (4+4 split)
        col_elem_hdr = QLabel(tr("grid_builder.element_types"))
        col_elem_hdr.setStyleSheet(_hdr_style)
        settings_grid.addWidget(col_elem_hdr, 2, 0, 1, 2)

        self._chk_substations = QCheckBox(tr("grid_builder.substations_buses"))
        self._chk_substations.setChecked(True)
        self._chk_generators = QCheckBox(tr("grid_builder.generators"))
        self._chk_generators.setChecked(True)
        self._chk_lines = QCheckBox(tr("grid_builder.transmission_lines"))
        self._chk_lines.setChecked(True)
        self._chk_transformers = QCheckBox(tr("grid_builder.transformers"))
        self._chk_transformers.setChecked(True)
        self._chk_storage = QCheckBox(tr("grid_builder.energy_storage"))
        self._chk_storage.setChecked(True)
        self._chk_converters = QCheckBox(tr("grid_builder.ac_dc_converters"))
        self._chk_converters.setChecked(True)
        self._chk_fuel_entry = QCheckBox(tr("grid_builder.fuel_entry_points"))
        self._chk_fuel_entry.setChecked(False)
        self._chk_fuel_storage = QCheckBox(tr("grid_builder.fuel_storage"))
        self._chk_fuel_storage.setChecked(False)

        _elem_checks = [
            self._chk_substations, self._chk_generators,
            self._chk_lines, self._chk_transformers,
            self._chk_storage, self._chk_converters,
            self._chk_fuel_entry, self._chk_fuel_storage,
        ]
        elem_a = QVBoxLayout()
        elem_a.setContentsMargins(0, 0, 0, 0)
        elem_b = QVBoxLayout()
        elem_b.setContentsMargins(0, 0, 0, 0)
        for chk in _elem_checks[:4]:
            elem_a.addWidget(chk)
        for chk in _elem_checks[4:]:
            elem_b.addWidget(chk)
        elem_a_widget = QWidget()
        elem_a_widget.setLayout(elem_a)
        elem_b_widget = QWidget()
        elem_b_widget.setLayout(elem_b)
        settings_grid.addWidget(elem_a_widget, 3, 0)
        settings_grid.addWidget(elem_b_widget, 3, 1)

        # Column 2 — Bus Creation Strategy
        col_bus_hdr = QLabel(tr("grid_builder.bus_creation_strategy"))
        col_bus_hdr.setStyleSheet(_hdr_style)
        settings_grid.addWidget(col_bus_hdr, 0, 1)

        bus_widget = QWidget()
        bus_lay = QVBoxLayout(bus_widget)
        bus_lay.setContentsMargins(0, 0, 0, 0)
        self._radio_per_voltage = QRadioButton(tr("grid_builder.one_bus_per_voltage_level"))
        self._radio_per_voltage.setToolTip(
            tr("grid_builder.recommended_separate_bus_per_voltage_level")
        )
        self._radio_per_voltage.setChecked(True)
        bus_lay.addWidget(self._radio_per_voltage)

        self._radio_per_substation = QRadioButton(tr("grid_builder.one_bus_per_substation"))
        bus_lay.addWidget(self._radio_per_substation)
        bus_lay.addStretch()
        settings_grid.addWidget(bus_widget, 1, 1)

        # Top-aligned content rows
        settings_grid.setRowStretch(4, 1)

        layout.addWidget(settings_group)

        # ── Fetch Button ──
        self._btn_fetch = QPushButton(tr("grid_builder.fetch_data"))
        self._btn_fetch.setStyleSheet(
            scale_qss_fonts("font-size: 11px; font-weight: bold; padding: 4px 8px;")
        )
        self._btn_fetch.setEnabled(False)
        self._btn_fetch.clicked.connect(self._do_fetch)
        layout.addWidget(self._btn_fetch)

        # ── Progress ──
        self._progress_group = QGroupBox(tr("grid_builder.download_progress"))
        self._progress_layout = QVBoxLayout(self._progress_group)
        self._progress_group.setVisible(False)

        # OSM
        self._lbl_osm = QLabel(tr("grid_builder.openstreetmap"))
        self._bar_osm = QProgressBar()
        self._bar_osm.setRange(0, 100)
        self._status_osm = QLabel("")
        self._progress_layout.addWidget(self._lbl_osm)
        self._progress_layout.addWidget(self._bar_osm)
        self._progress_layout.addWidget(self._status_osm)

        # WRI
        self._lbl_wri = QLabel(tr("grid_builder.wri_power_plants"))
        self._bar_wri = QProgressBar()
        self._bar_wri.setRange(0, 100)
        self._status_wri = QLabel("")
        self._progress_layout.addWidget(self._lbl_wri)
        self._progress_layout.addWidget(self._bar_wri)
        self._progress_layout.addWidget(self._status_wri)

        # GEM
        self._lbl_gem = QLabel(tr("grid_builder.gem_power_plants"))
        self._bar_gem = QProgressBar()
        self._bar_gem.setRange(0, 100)
        self._status_gem = QLabel("")
        self._progress_layout.addWidget(self._lbl_gem)
        self._progress_layout.addWidget(self._bar_gem)
        self._progress_layout.addWidget(self._status_gem)

        layout.addWidget(self._progress_group)

        # ── Summary ──
        self._summary_label = QLabel("")
        self._summary_label.setStyleSheet("font-weight: bold; padding: 8px;")
        self._summary_label.setWordWrap(True)
        layout.addWidget(self._summary_label)

        # ── Error log ──
        self._error_text = QTextEdit()
        self._error_text.setReadOnly(True)
        self._error_text.setMaximumHeight(100)
        self._error_text.setVisible(False)
        layout.addWidget(self._error_text)

        layout.addStretch()
        scroll.setWidget(scroll_content)
        outer_layout.addWidget(scroll)

    # ------------------------------------------------------------------
    # Region (domain) — driven by the shared DomainDefinitionWidget
    # ------------------------------------------------------------------

    def _on_domain_changed(self):
        """The shared widget set a new domain (drawn polygon or GeoAsset)."""
        self._polygon = self._domain.get_polygon()
        self._bounds = self._domain.get_bounds()
        self._btn_fetch.setEnabled(self._bounds is not None)

    def _on_min_cap_edited(self, _value):
        """User changed the capacity floor by hand → stop auto-tracking voltage.

        Only fires for real user edits: the programmatic updates in
        :meth:`_on_min_voltage_changed` block signals, so they don't trip this.
        """
        self._min_cap_user_edited = True

    def _on_min_voltage_changed(self, kv: float):
        """Track the capacity floor to the voltage floor unless pinned."""
        if self._min_cap_user_edited:
            return
        blocked = self._spin_min_capacity.blockSignals(True)
        self._spin_min_capacity.setValue(suggested_min_capacity_mw(kv))
        self._spin_min_capacity.blockSignals(blocked)

    # ------------------------------------------------------------------
    # Public API (called by wizard)
    # ------------------------------------------------------------------

    def get_polygon(self) -> list[tuple[float, float]]:
        return self._polygon

    def get_bounds(self) -> Optional[tuple[float, float, float, float]]:
        return self._bounds

    def get_config(self) -> dict:
        element_types = set()
        if self._chk_substations.isChecked():
            element_types.add("substation")
        if self._chk_generators.isChecked():
            element_types.add("generator")
        if self._chk_lines.isChecked():
            element_types.add("line")
        if self._chk_transformers.isChecked():
            element_types.add("transformer")
        if self._chk_storage.isChecked():
            element_types.add("storage")
        if self._chk_converters.isChecked():
            element_types.add("converter")
        if self._chk_fuel_entry.isChecked():
            element_types.add("fuel_entry")
        if self._chk_fuel_storage.isChecked():
            element_types.add("fuel_storage")

        return {
            "sources": {
                "osm": self._chk_osm.isChecked(),
                "wri": self._chk_wri.isChecked(),
                "gem": self._chk_gem.isChecked(),
            },
            "min_voltage_kv": self._spin_min_voltage.value(),
            "min_capacity_mw": self._spin_min_capacity.value(),
            "element_types": element_types,
            "bus_strategy": (
                "per_voltage" if self._radio_per_voltage.isChecked()
                else "per_substation"
            ),
        }

    def get_features(self) -> list:
        return self._features

    def is_valid(self) -> bool:
        cfg = self.get_config()
        has_sources = any(cfg["sources"].values())
        if not has_sources:
            return False
        # Valid once fetch has completed with results
        return len(self._features) > 0

    def cancel_all(self):
        # Stop *and wait* — a fetcher QThread destroyed while still
        # running aborts the process. stop_thread cancels cooperatively,
        # then waits (terminating only as a last resort on teardown).
        from esfex.visualization.workflows._wizard_utils import stop_thread
        for f in self._fetchers:
            stop_thread(f)
        if self._finalize_worker is not None:
            stop_thread(self._finalize_worker)
            self._finalize_worker = None

    # ------------------------------------------------------------------
    # Fetch logic
    # ------------------------------------------------------------------

    def _do_fetch(self):
        if not self._bounds:
            return
        config = self.get_config()
        if not any(config["sources"].values()):
            self._summary_label.setText(tr("grid_builder.no_sources_selected"))
            return

        import time
        self._fetch_t0 = time.perf_counter()
        self._btn_fetch.setEnabled(False)
        self._btn_fetch.setText(tr("grid_builder.fetching"))
        self._progress_group.setVisible(True)
        self._summary_label.setText("")
        self._error_text.setVisible(False)
        # Stop any fetchers still running from a previous click before we
        # drop our references to them (reassigning the list would orphan a
        # running QThread → "Destroyed while thread is still running").
        self.cancel_all()
        self._features = []
        self._errors = []
        self._pending = 0
        self._fetchers = []

        self._start_fetch(self._bounds, config, self._polygon)

    def _start_fetch(self, bounds, config, polygon):
        from esfex.visualization.workflows.grid_mapping_fetchers import (
            GEMGridFetcher,
            WRIGridFetcher,
        )

        sources = config["sources"]
        min_v = config["min_voltage_kv"]
        min_cap = config["min_capacity_mw"]
        etypes = config["element_types"]

        # Reset progress bars
        for bar in (self._bar_osm, self._bar_wri, self._bar_gem):
            bar.setValue(0)
        for lbl in (self._status_osm, self._status_wri, self._status_gem):
            lbl.setText("")

        # Hide unused sources
        osm_on = sources.get("osm", False)
        wri_on = sources.get("wri", False)
        gem_on = sources.get("gem", False)

        self._lbl_osm.setVisible(osm_on)
        self._bar_osm.setVisible(osm_on)
        self._status_osm.setVisible(osm_on)

        self._lbl_wri.setVisible(wri_on)
        self._bar_wri.setVisible(wri_on)
        self._status_wri.setVisible(wri_on)

        self._lbl_gem.setVisible(gem_on)
        self._bar_gem.setVisible(gem_on)
        self._status_gem.setVisible(gem_on)

        if osm_on:
            self._pending += 1
            from esfex.visualization.workflows.grid_mapping_geofabrik import (
                make_osm_fetcher,
            )
            # Country-scale domains use a local Geofabrik extract (reliable,
            # reproducible, no Overpass rate-limits); small bboxes use Overpass.
            fetcher = make_osm_fetcher(
                bounds, min_voltage_kv=min_v, min_capacity_mw=min_cap,
                element_types=etypes, polygon=polygon,
            )
            self._osm_fetcher = fetcher
            fetcher.progress.connect(
                lambda pct, msg: self._on_progress("osm", pct, msg)
            )
            fetcher.finished.connect(
                lambda feats: self._on_finished("osm", feats)
            )
            fetcher.error.connect(
                lambda err: self._on_error("osm", err)
            )
            self._fetchers.append(fetcher)
            fetcher.start()

        if wri_on:
            self._pending += 1
            fetcher = WRIGridFetcher(
                bounds, min_capacity_mw=min_cap,
            )
            fetcher.progress.connect(
                lambda pct, msg: self._on_progress("wri", pct, msg)
            )
            fetcher.finished.connect(
                lambda feats: self._on_finished("wri", feats)
            )
            fetcher.error.connect(
                lambda err: self._on_error("wri", err)
            )
            self._fetchers.append(fetcher)
            fetcher.start()

        if gem_on:
            self._pending += 1
            fetcher = GEMGridFetcher(
                bounds, min_capacity_mw=min_cap,
            )
            fetcher.progress.connect(
                lambda pct, msg: self._on_progress("gem", pct, msg)
            )
            fetcher.finished.connect(
                lambda feats: self._on_finished("gem", feats)
            )
            fetcher.error.connect(
                lambda err: self._on_error("gem", err)
            )
            self._fetchers.append(fetcher)
            fetcher.start()

        if self._pending == 0:
            self._summary_label.setText(tr("grid_builder.no_sources_selected"))
            self.fetchFinished.emit()

    def _on_progress(self, source: str, pct: int, msg: str):
        bar, status = self._get_widgets(source)
        if bar:
            bar.setValue(pct)
        if status:
            status.setText(msg)

    def _on_finished(self, source: str, features: list):
        if features:
            self._features.extend(features)
        self._pending -= 1
        if self._pending <= 0:
            self._finalize()

    def _on_error(self, source: str, error_msg: str):
        self._errors.append(f"{source.upper()}: {error_msg}")
        bar, status = self._get_widgets(source)
        if status:
            status.setText(tr("grid_builder.error_msg", error=error_msg))
            status.setStyleSheet("color: red;")
        self._pending -= 1
        if self._pending <= 0:
            self._finalize()

    def _get_widgets(self, source: str):
        if source == "osm":
            return self._bar_osm, self._status_osm
        if source == "wri":
            return self._bar_wri, self._status_wri
        if source == "gem":
            return self._bar_gem, self._status_gem
        return None, None

    def _finalize(self):
        # Polygon clip + dedup over country-scale feature sets would freeze the
        # GUI thread, so run them in a worker (the fetchers already are). The UI
        # is only touched back in _on_finalize_done.
        import time
        from esfex.visualization.workflows.grid_mapping_fetchers import (
            FetchFinalizeWorker,
        )

        self._fetch_elapsed = time.perf_counter() - (self._fetch_t0 or
                                                      time.perf_counter())
        self._summary_label.setText(tr("grid_builder.processing_results"))
        worker = FetchFinalizeWorker(self._features, self._polygon, self)
        worker.progress.connect(self._on_finalize_progress)
        worker.finished.connect(self._on_finalize_done)
        self._finalize_worker = worker
        worker.start()

    def _on_finalize_progress(self, message: str):
        self._summary_label.setText(message)

    def _on_finalize_done(self, features: list, counts: dict, timings: dict):
        self._features = features
        self._finalize_worker = None

        parts = []
        for ftype in ["substation", "generator", "battery", "line",
                       "transformer", "converter", "fuel_entry",
                       "fuel_storage", "road"]:
            c = counts.get(ftype, 0)
            if c:
                parts.append(tr("grid_builder.type_count",
                                type=tr(_FEATURE_TYPE_KEYS[ftype]), count=c))

        elapsed = getattr(self, "_fetch_elapsed", 0.0)
        logger.info(
            "Grid fetch timing: fetch+parse=%.1fs, polygon_filter=%.1fs, "
            "deduplicate=%.1fs", elapsed,
            timings.get("polygon_filter", 0.0), timings.get("deduplicate", 0.0))

        if parts:
            text = tr("grid_builder.features_found", count=len(self._features),
                      parts=", ".join(parts), seconds=f"{elapsed:.0f}")
            # What the voltage floor left out, per level
            levels = getattr(getattr(self, "_osm_fetcher", None),
                             "voltage_levels", None) or []
            below = [r for r in levels if not r["kept"]]
            if below:
                text += "\n" + tr(
                    "grid_builder.floor_left_out",
                    kv=f"{self._spin_min_voltage.value():g}",
                    levels="; ".join(
                        tr("grid_builder.floor_level", kv=f"{r['kv']:g}",
                           km=f"{r['line_km']:,.0f}", subs=r["substations"])
                        for r in below))
            for r in below:
                if r["notice"]:
                    text += "\n" + tr("grid_builder.floor_notice",
                                       kv=f"{r['kv']:g}")
            self._summary_label.setText(text)
        else:
            self._summary_label.setText(
                tr("grid_builder.no_features_found_in_the_selected")
            )

        if self._errors:
            self._error_text.setVisible(True)
            self._error_text.setPlainText("\n".join(self._errors))

        self._btn_fetch.setText(tr("grid_builder.re_fetch_data"))
        self._btn_fetch.setEnabled(True)

        self.fetchFinished.emit()


# =====================================================================
# Step 3: Review & Edit (was Step 4)
# =====================================================================


class GridMappingReviewStep(QWidget):
    """Review fetched features and toggle inclusion."""

    def __init__(self, map_widget=None, parent=None):
        super().__init__(parent)
        self._map_widget = map_widget
        self._features: list = []

        layout = QVBoxLayout(self)

        layout.addWidget(QLabel(
            tr("grid_builder.b_step_3_review_edit_b")
        ))

        # ── Quick filters ──
        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel(tr("grid_builder.filter_by_type")))

        self._filter_combo = QComboBox()
        self._filter_combo.addItems([tr(f"grid_builder.{k}") for k in (
            "filter_all_types", "type_substations", "type_generators",
            "type_batteries", "type_lines", "type_transformers",
            "type_converters", "type_fuel_entries", "type_fuel_storage")])
        self._filter_combo.currentIndexChanged.connect(self._apply_table_filter)
        filter_row.addWidget(self._filter_combo)

        filter_row.addStretch()

        self._btn_select_all = QPushButton(tr("grid_builder.select_all"))
        self._btn_select_all.clicked.connect(lambda: self._set_all_checked(True))
        filter_row.addWidget(self._btn_select_all)

        self._btn_deselect_all = QPushButton(tr("grid_builder.deselect_all"))
        self._btn_deselect_all.clicked.connect(lambda: self._set_all_checked(False))
        filter_row.addWidget(self._btn_deselect_all)

        layout.addLayout(filter_row)

        # ── Feature table ──
        self._table = QTableWidget()
        self._table.setColumnCount(7)
        self._table.setHorizontalHeaderLabels([tr(f"grid_builder.{k}") for k in (
            "col_include", "col_source", "col_type", "col_name",
            "col_voltage_kv", "col_capacity_mw", "col_fuel")])
        self._table.horizontalHeader().setSectionResizeMode(
            3, QHeaderView.ResizeMode.Stretch
        )
        self._table.verticalHeader().setVisible(False)
        layout.addWidget(self._table)

        # Summary
        self._summary_label = QLabel("")
        self._summary_label.setStyleSheet("font-weight: bold; padding: 4px;")
        layout.addWidget(self._summary_label)

    def set_features(self, features: list):
        """Populate the table with fetched features."""
        self._features = features
        self._populate_table()
        self._update_summary()

    def _populate_table(self):
        self._table.setRowCount(len(self._features))

        for row, feat in enumerate(self._features):
            # Hide road features (auxiliary data for routing)
            if feat.feature_type == "road":
                self._table.setRowHidden(row, True)
                continue

            # Include checkbox
            chk_item = QTableWidgetItem()
            chk_item.setFlags(
                Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled
            )
            chk_item.setCheckState(
                Qt.CheckState.Checked if feat.include else Qt.CheckState.Unchecked
            )
            self._table.setItem(row, 0, chk_item)

            # Source (read-only)
            src_item = QTableWidgetItem(feat.source.upper())
            src_item.setFlags(src_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self._table.setItem(row, 1, src_item)

            # Type (read-only)
            type_item = QTableWidgetItem(feat.feature_type)
            type_item.setFlags(type_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self._table.setItem(row, 2, type_item)

            # Name (editable)
            self._table.setItem(row, 3, QTableWidgetItem(feat.name))

            # Voltage (editable)
            v_str = f"{feat.voltage_kv:.0f}" if feat.voltage_kv > 0 else ""
            if feat.voltage_kv_secondary > 0:
                v_str += f" / {feat.voltage_kv_secondary:.0f}"
            self._table.setItem(row, 4, QTableWidgetItem(v_str))

            # Capacity (editable)
            c_str = f"{feat.capacity_mw:.1f}" if feat.capacity_mw > 0 else ""
            self._table.setItem(row, 5, QTableWidgetItem(c_str))

            # Fuel (editable)
            self._table.setItem(row, 6, QTableWidgetItem(feat.fuel))

        self._table.setColumnWidth(0, 60)
        self._table.setColumnWidth(1, 70)
        self._table.setColumnWidth(2, 100)
        self._table.setColumnWidth(4, 90)
        self._table.setColumnWidth(5, 90)
        self._table.setColumnWidth(6, 100)

        # Track checkbox changes
        self._table.itemChanged.connect(self._on_item_changed)

    def _on_item_changed(self, item: QTableWidgetItem):
        row = item.row()
        col = item.column()
        if not (0 <= row < len(self._features)):
            return
        feat = self._features[row]
        if col == 0:
            feat.include = (item.checkState() == Qt.CheckState.Checked)
            self._update_summary()
        elif col == 3:  # Name
            feat.name = item.text()
        elif col == 4:  # Voltage
            self._parse_voltage_cell(feat, item.text())
        elif col == 5:  # Capacity
            try:
                feat.capacity_mw = float(item.text()) if item.text() else 0.0
            except ValueError:
                pass
        elif col == 6:  # Fuel
            feat.fuel = item.text()

    @staticmethod
    def _parse_voltage_cell(feat, text: str):
        """Parse voltage text like '220', '220 / 110', or '220/110'."""
        text = text.strip()
        if "/" in text:
            parts = text.split("/")
            try:
                feat.voltage_kv = float(parts[0].strip())
            except ValueError:
                pass
            try:
                feat.voltage_kv_secondary = float(parts[1].strip())
            except ValueError:
                pass
        else:
            try:
                feat.voltage_kv = float(text) if text else 0.0
                feat.voltage_kv_secondary = 0.0
            except ValueError:
                pass

    def _set_all_checked(self, checked: bool):
        self._table.itemChanged.disconnect(self._on_item_changed)
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        for row in range(self._table.rowCount()):
            if not self._table.isRowHidden(row):
                item = self._table.item(row, 0)
                if item:
                    item.setCheckState(state)
                    if row < len(self._features):
                        self._features[row].include = checked
        self._table.itemChanged.connect(self._on_item_changed)
        self._update_summary()

    def _apply_table_filter(self, index: int):
        type_map = {
            0: None,  # All
            1: "substation",
            2: "generator",
            3: "battery",
            4: "line",
            5: "transformer",
            6: "converter",
            7: "fuel_entry",
            8: "fuel_storage",
        }
        filter_type = type_map.get(index)

        for row in range(self._table.rowCount()):
            if filter_type is None:
                self._table.setRowHidden(row, False)
            else:
                if row < len(self._features):
                    self._table.setRowHidden(
                        row, self._features[row].feature_type != filter_type
                    )

    def _update_summary(self):
        total = len(self._features)
        selected = sum(1 for f in self._features if f.include)
        self._summary_label.setText(
            tr("grid_builder.features_selected", selected=selected, total=total)
        )

    def get_features(self) -> list:
        """Return features with updated include flags."""
        return self._features

    def is_valid(self) -> bool:
        return any(f.include for f in self._features)


# =====================================================================
# Step 4: Build Network (was Step 5)
# =====================================================================

# Node-placement criteria; the label and description are translated where
# they are shown (``grid_builder.criterion_<key>_label`` / ``_desc``).
_CRITERIA = [{"key": "infrastructure"}, {"key": "demand"}, {"key": "regional"}]


def _criterion_label(key: str) -> str:
    return tr(f"grid_builder.criterion_{key}_label")


def _criterion_desc(key: str) -> str:
    return tr(f"grid_builder.criterion_{key}_desc")


class GridMappingBuildStep(QWidget):
    """Configure node placement, build and simplify the network."""

    buildFinished = Signal()

    def __init__(
        self, model=None, all_states=None,
        switch_system_fn=None, create_system_fn=None, parent=None,
        map_widget=None,
    ):
        super().__init__(parent)
        self._model = model
        self._all_states = all_states if all_states is not None else {}
        self._switch_system_fn = switch_system_fn
        self._create_system_fn = create_system_fn
        self._map_widget = map_widget
        self._built = False
        self._connected = False
        self._clustering_worker = None
        # Manual node definition (map-click centroid picking + editable table)
        self._awaiting_centroid = False   # True while a map click should drop a node
        self._table_updating = False      # guard against itemChanged feedback loops
        self._polygon = []
        # Snapshots of each target system's state taken right before its
        # first build. Lets us restore the baseline if the user goes
        # Back and re-builds — otherwise build_grid_from_features would
        # append on top of an already-built state and duplicate elements.
        self._pre_build_snapshots: dict[str, "GuiSystemState"] = {}

        outer_layout = QVBoxLayout(self)
        outer_layout.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)

        scroll_content = QWidget()
        layout = QVBoxLayout(scroll_content)

        # Wrapped: unwrapped, this long intro set the page's minimum width,
        # wider than the wizard, and everything (the build progress bar
        # most visibly) ran past the window's edge.
        intro = QLabel(tr("grid_builder.b_step_2_build_connect_b"))
        intro.setWordWrap(True)
        layout.addWidget(intro)

        # ── Target System ────────────────────────────────────────────
        sys_group = QGroupBox(tr("grid_builder.target_system"))
        sys_lay = QHBoxLayout(sys_group)

        self._combo_system = QComboBox()
        self._combo_system.setMinimumWidth(200)
        self._combo_system.setToolTip(
            tr("grid_builder.choose_which_system_to_assign_the")
        )
        sys_lay.addWidget(self._combo_system)

        self._btn_new_system = QPushButton(tr("grid_builder.new_system"))
        self._btn_new_system.clicked.connect(self._on_new_system)
        sys_lay.addWidget(self._btn_new_system)

        # Keep the combo + button left-justified instead of stretching the
        # combo across the whole window.
        sys_lay.addStretch(1)

        layout.addWidget(sys_group)

        # ── Node Placement ───────────────────────────────────────────
        node_group = QGroupBox(tr("grid_builder.node_placement_optional"))
        node_lay = QVBoxLayout(node_group)

        self._chk_auto_nodes = QCheckBox(
            tr("grid_builder.automatically_create_nodes_from_spatial_clusteri")
        )
        self._chk_auto_nodes.setChecked(True)
        self._chk_auto_nodes.toggled.connect(self._on_auto_nodes_toggled)
        node_lay.addWidget(self._chk_auto_nodes)

        # Wrap the two-column body in a single widget so we can
        # enable/disable the entire block when ``_chk_auto_nodes`` is
        # toggled without having to track each child individually.
        self._node_options_widget = QWidget()
        node_cols = QHBoxLayout(self._node_options_widget)
        node_cols.setContentsMargins(0, 0, 0, 0)

        _hdr_style = "font-weight: bold;"

        # ─ Left column ──────────────────────────────────────────────
        node_left = QVBoxLayout()
        node_left_hdr = QLabel(tr("grid_builder.cluster_size"))
        node_left_hdr.setStyleSheet(_hdr_style)
        node_left.addWidget(node_left_hdr)

        node_form = QFormLayout()
        node_form.setContentsMargins(0, 0, 0, 0)
        # Ceilings are generous for country-scale builds (a national transmission
        # model can warrant hundreds–thousands of nodes; PyPSA-Eur clusters up to
        # ~1000+ buses per country). The clustering is bounded by the actual
        # feature count anyway (max_k = min(max_k, n-1)), so a high ceiling never
        # invents nodes — it just removes the arbitrary 100/200 UI limit.
        self._spin_min_nodes = QSpinBox()
        self._spin_min_nodes.setRange(1, 5000)
        self._spin_min_nodes.setValue(2)
        self._spin_min_nodes.setToolTip(tr("grid_builder.minimum_number_of_nodes_to_create"))
        node_form.addRow(tr("grid_builder.min_nodes_label"), self._spin_min_nodes)

        self._spin_max_nodes = QSpinBox()
        self._spin_max_nodes.setRange(1, 5000)
        self._spin_max_nodes.setValue(20)
        self._spin_max_nodes.setToolTip(tr("grid_builder.maximum_number_of_nodes_to_create"))
        node_form.addRow(tr("grid_builder.max_nodes_label"), self._spin_max_nodes)
        node_left.addLayout(node_form)
        node_left.addStretch()

        # ─ Right column ─────────────────────────────────────────────
        node_right = QVBoxLayout()
        node_right_hdr = QLabel(tr("grid_builder.clustering_criteria_select_one_or_more"))
        node_right_hdr.setStyleSheet(_hdr_style)
        node_right.addWidget(node_right_hdr)

        # Create description label first (toggled signal fires during init)
        self._lbl_criterion_info = QLabel(_criterion_desc(_CRITERIA[0]["key"]))
        self._chk_criteria: dict[str, QCheckBox] = {}
        for crit in _CRITERIA:
            chk = QCheckBox(_criterion_label(crit["key"]))
            chk.setToolTip(_criterion_desc(crit["key"]))
            chk.toggled.connect(self._on_criterion_toggled)
            self._chk_criteria[crit["key"]] = chk
            node_right.addWidget(chk)
        # Default: infrastructure checked
        self._chk_criteria["infrastructure"].setChecked(True)
        self._lbl_criterion_info.setWordWrap(True)
        self._lbl_criterion_info.setStyleSheet(
            scale_qss_fonts("color: #888; font-size: 11px; padding: 4px 0;")
        )
        node_right.addWidget(self._lbl_criterion_info)
        node_right.addStretch()

        # Narrow the left ("Cluster size") column from an even 50/50 split to
        # ~40/60 so the criteria column sits closer — roughly halving the gap
        # between the two columns while leaving the right column enough width
        # for the word-wrapped criterion description.
        node_cols.addLayout(node_left, 2)
        node_cols.addLayout(node_right, 3)
        node_lay.addWidget(self._node_options_widget)

        # ── Manual node definition (shown when auto-create is OFF) ────
        # A node is a POINT (centroid); its territory is the Voronoi cell
        # drawn live on the map. Buses snap to the nearest node centroid,
        # so the visible cells match where elements actually land.
        self._manual_nodes_widget = QWidget()
        man_lay = QVBoxLayout(self._manual_nodes_widget)
        man_lay.setContentsMargins(0, 0, 0, 0)
        man_lay.addWidget(QLabel(
            tr("grid_builder.define_nodes_by_clicking_the_map")
        ))
        self._node_table = QTableWidget(0, 3)
        self._node_table.setHorizontalHeaderLabels(
            [tr("grid_builder.col_name"), tr("grid_builder.col_lat"),
             tr("grid_builder.col_lng")])
        self._node_table.horizontalHeader().setStretchLastSection(True)
        self._node_table.setMaximumHeight(180)
        self._node_table.itemChanged.connect(self._on_node_table_changed)
        man_lay.addWidget(self._node_table)
        man_btns = QHBoxLayout()
        self._btn_add_node_map = QPushButton(tr("grid_builder.add_node_click_map"))
        self._btn_add_node_map.setToolTip(tr("grid_builder.add_node_click_map_tip"))
        self._btn_add_node_map.clicked.connect(self._add_node_by_map)
        self._btn_add_node_map.setEnabled(self._map_widget is not None)
        man_btns.addWidget(self._btn_add_node_map)
        self._btn_add_node_row = QPushButton(tr("grid_builder.add_node_row"))
        self._btn_add_node_row.setToolTip(tr("grid_builder.add_node_row_tip"))
        self._btn_add_node_row.clicked.connect(self._add_node_by_row)
        man_btns.addWidget(self._btn_add_node_row)
        self._btn_del_node = QPushButton(tr("grid_builder.delete_selected"))
        self._btn_del_node.clicked.connect(self._delete_selected_node)
        man_btns.addWidget(self._btn_del_node)
        man_btns.addStretch()
        man_lay.addLayout(man_btns)
        self._manual_nodes_widget.setVisible(False)
        node_lay.addWidget(self._manual_nodes_widget)

        # Clustering progress bar — full width below the two columns
        self._cluster_progress = QProgressBar()
        self._cluster_progress.setRange(0, 100)
        self._cluster_progress.setValue(0)
        self._cluster_progress.setVisible(False)
        self._cluster_progress.setTextVisible(True)
        node_lay.addWidget(self._cluster_progress)

        self._lbl_cluster_status = QLabel("")
        self._lbl_cluster_status.setWordWrap(True)
        node_lay.addWidget(self._lbl_cluster_status)

        layout.addWidget(node_group)

        # ── Build Network ────────────────────────────────────────────
        build_group = QGroupBox(tr("grid_builder.build_network"))
        build_lay = QVBoxLayout(build_group)
        build_lay.addWidget(QLabel(
            tr("grid_builder.create_buses_generators_lines_transformers_and")
        ))

        # Single-column body: build / simplify options. The old left column of
        # auto-connect numeric parameters (max iterations, voltage mismatch
        # ratio, LV bus voltage, max interconnection distance) was retired with
        # the fabricating pipeline — faithful import does not use any of them.
        build_right = QVBoxLayout()

        # Availability profiles: synthetic by default (instant);
        # weather-data only on demand (slow but realistic for wind/solar).
        avail_box = QHBoxLayout()
        self._chk_gen_availability = QCheckBox(
            tr("grid_builder.generate_availability_profiles")
        )
        self._chk_gen_availability.setChecked(True)
        self._chk_gen_availability.setToolTip(
            tr("grid_builder.after_building_write_a_per_generator")
        )
        avail_box.addWidget(self._chk_gen_availability)
        avail_box.addStretch()
        build_right.addLayout(avail_box)

        # Faithful import is now the ONLY build mode (#16): the built network
        # is always the real OSM topology — substations and the actual line
        # traces — with no fabricated connectivity (no bus-role inference, no
        # node star-coupling, no generator step-up chains, no long bridges).
        # The legacy fabricating pipeline produced geographically distorted
        # networks and has been retired, so there is no longer a toggle.

        # Station merge radius (#16): the ONE meaningful tolerance in faithful
        # mode. Buses of the same voltage within this distance are the same
        # physical station and are clustered into one. It is a "same station"
        # radius, NOT a reach distance — the default connects each line endpoint
        # to its substation without inventing links. Widen it if large
        # substations still fragment; tighten it if two distinct stations merge.
        radius_row = QHBoxLayout()
        radius_row.setContentsMargins(0, 0, 0, 0)
        radius_row.addWidget(QLabel(tr("grid_builder.station_merge_radius")))
        self._spin_station_radius = QDoubleSpinBox()
        self._spin_station_radius.setRange(0.05, 5.0)
        self._spin_station_radius.setValue(1.0)
        self._spin_station_radius.setSingleStep(0.25)
        self._spin_station_radius.setDecimals(2)
        self._spin_station_radius.setSuffix(" km")
        self._spin_station_radius.setToolTip(
            tr("grid_builder.faithful_import_only_buses_of_the")
        )
        radius_row.addWidget(self._spin_station_radius)
        radius_row.addStretch(1)
        build_right.addLayout(radius_row)

        # Simplification level (was a separate step; now implicit so the
        # GUI only ever paints the final, simplified state once).
        simp_form = QFormLayout()
        simp_form.setContentsMargins(0, 0, 0, 0)
        self._combo_simplify = QComboBox()
        # apply_simplification_level runs the same equivalent-network
        # reduction for every level >= 2, so only three levels are offered.
        for value, key in [
            (0, "grid_builder.simplify_level_0"),
            (1, "grid_builder.simplify_level_1"),
            (2, "grid_builder.simplify_level_2"),
        ]:
            self._combo_simplify.addItem(tr(key), value)
        self._combo_simplify.setCurrentIndex(0)
        # Compute the natural pixel width of the widest item and force
        # the combo to at least that wide. setMinimumContentsLength
        # only affects the popup view, not the visible widget — which
        # is what was being elided when the QFormLayout constrained it.
        _fm = self._combo_simplify.fontMetrics()
        _max_text_w = max(
            _fm.horizontalAdvance(self._combo_simplify.itemText(i))
            for i in range(self._combo_simplify.count())
        )
        # +50 px for the dropdown arrow + paddings + safety margin,
        # then scale to 75% of that (text gets elided gracefully on
        # the longest item when the column is tight, but the natural
        # column width stays compact).
        self._combo_simplify.setMinimumWidth(int((_max_text_w + 50) * 0.75))
        self._combo_simplify.setToolTip(
            tr("grid_builder.simplification_applied_after_build_auto_connect")
        )
        simp_form.addRow(tr("grid_builder.simplification_level_label"), self._combo_simplify)

        # Drop tiny isolated subgraphs (single-bus substations from OSM
        # that no line joins to the grid). The largest component is always
        # kept — this only removes debris.
        self._spin_min_component = QSpinBox()
        self._spin_min_component.setRange(1, 50)
        self._spin_min_component.setValue(2)
        self._spin_min_component.setSuffix(" bus(es)")
        self._spin_min_component.setToolTip(
            tr("grid_builder.drop_isolated_subgraphs_smaller_than_this")
        )
        simp_form.addRow(tr("grid_builder.drop_isolated_label"), self._spin_min_component)
        build_right.addLayout(simp_form)
        build_right.addStretch()

        build_lay.addLayout(build_right)

        self._btn_build = QPushButton(tr("grid_builder.build_network"))
        self._btn_build.setStyleSheet(
            scale_qss_fonts("font-size: 11px; font-weight: bold; padding: 4px 8px;")
        )
        self._btn_build.clicked.connect(self._do_build)
        build_lay.addWidget(self._btn_build)
        self._lbl_build_status = QLabel("")
        self._lbl_build_status.setWordWrap(True)
        build_lay.addWidget(self._lbl_build_status)
        layout.addWidget(build_group)

        # ── Result log ───────────────────────────────────────────────
        self._result_text = QTextEdit()
        self._result_text.setReadOnly(True)
        self._result_text.setMinimumHeight(150)
        layout.addWidget(self._result_text, 1)

        scroll.setWidget(scroll_content)
        outer_layout.addWidget(scroll)

        # Receive map clicks for manual centroid placement. The same
        # ``elementPlaced`` signal MainWindow listens to is shared; our handler
        # is gated by ``_awaiting_centroid`` so it only fires when the user
        # pressed "Add node (click map)" here, and MainWindow's own handler
        # no-ops because its ``_pick_centroid_node`` is None.
        if self._map_widget is not None:
            self._map_widget.bridge.elementPlaced.connect(
                self._on_map_centroid_picked
            )
            self._map_widget.bridge.modeReset.connect(
                self._on_centroid_pick_cancelled
            )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_inputs(
        self,
        features: list,
        config: dict,
        bounds: Optional[tuple[float, float, float, float]] = None,
        polygon: Optional[list[tuple[float, float]]] = None,
    ):
        """Store inputs for when the user clicks Build."""
        # If features/config changed (new fetch from Step 1), drop any
        # baseline snapshots taken for previous inputs — those baselines
        # are no longer the right "before build" state.
        if (getattr(self, "_features", None) is not features
                or getattr(self, "_config", None) is not config):
            self._pre_build_snapshots = {}
        self._features = features
        self._config = config
        self._bounds = bounds
        self._polygon = polygon
        self._built = False
        self._connected = False
        self._btn_build.setEnabled(True)
        self._lbl_build_status.setText("")
        self._lbl_cluster_status.setText("")
        self._cluster_progress.setValue(0)
        self._cluster_progress.setVisible(False)
        self._result_text.clear()
        self._refresh_system_combo()
        if not self._chk_auto_nodes.isChecked():
            self._refresh_node_table()
            self._redraw_voronoi()

    def is_valid(self) -> bool:
        return self._built

    # ------------------------------------------------------------------
    # UI Callbacks
    # ------------------------------------------------------------------

    def _refresh_system_combo(self):
        """Populate the system combo with current system names."""
        self._combo_system.blockSignals(True)
        self._combo_system.clear()
        for name in self._all_states:
            self._combo_system.addItem(name)
        # Select the currently active system
        current = self._model.state.name if self._model else ""
        idx = self._combo_system.findText(current)
        if idx >= 0:
            self._combo_system.setCurrentIndex(idx)
        self._combo_system.blockSignals(False)

    def _on_new_system(self):
        """Create a new system and add it to the combo."""
        from PySide6.QtWidgets import QInputDialog

        name, ok = QInputDialog.getText(
            self, tr("grid_builder.new_system_title"),
            tr("grid_builder.new_system_prompt"),
        )
        if not ok or not name.strip():
            return
        name = name.strip()

        if name in self._all_states:
            QMessageBox.warning(
                self, tr("grid_builder.duplicate_name_title"),
                tr("grid_builder.duplicate_name_msg", name=name),
            )
            return

        # Use the MainWindow callback to properly create the system
        # (adds to _all_states, element tree, switches, updates toolbar)
        if self._create_system_fn:
            ok = self._create_system_fn(name)
            if not ok:
                return
        else:
            # Fallback: create directly (tree won't be updated)
            from esfex.visualization.data.gui_model import GuiSystemState
            self._all_states[name] = GuiSystemState(name=name)
            if self._switch_system_fn:
                self._switch_system_fn(name)

        self._refresh_system_combo()
        self._combo_system.setCurrentText(name)

    def _switch_to_selected_system(self):
        """Switch the model to the system selected in the combo."""
        name = self._combo_system.currentText()
        if not name:
            return
        if self._switch_system_fn and name != self._model.state.name:
            self._switch_system_fn(name)

    def _snapshot_or_restore_baseline(self):
        """Ensure each build starts from the same pre-build baseline.

        First time Build runs for a given target system, snapshot the
        current state. On subsequent re-builds (user pressed Back and
        returned), restore the snapshot so we don't duplicate elements
        on top of the prior build's output.
        """
        import copy
        name = self._model.state.name
        if not name:
            return
        if name in self._pre_build_snapshots:
            # Restore: re-build starts from the original baseline
            baseline = copy.deepcopy(self._pre_build_snapshots[name])
            self._model.load_state(baseline)
            if name in self._all_states:
                self._all_states[name] = self._model.state
        else:
            # First build for this system — capture baseline
            self._pre_build_snapshots[name] = copy.deepcopy(self._model.state)

    def _on_auto_nodes_toggled(self, checked: bool):
        # Disabling the container greys out every child (form labels,
        # spin boxes, criteria checkboxes, criterion info label) in
        # one shot — no per-widget tracking needed.
        self._node_options_widget.setEnabled(checked)
        # Manual node definition is the inverse: the table + map-click tools
        # appear only when auto-create is OFF (this IS the "nodes pre-exist"
        # path that _do_build builds on).
        self._manual_nodes_widget.setVisible(not checked)
        if not checked:
            self._refresh_node_table()
            self._redraw_voronoi()
        else:
            self._clear_voronoi()

    def _on_criterion_toggled(self, _checked: bool = False):
        # Update description to show info about all checked criteria
        checked = [
            crit for crit in _CRITERIA
            if self._chk_criteria[crit["key"]].isChecked()
        ]
        if checked:
            descs = [_criterion_desc(c["key"]) for c in checked]
            self._lbl_criterion_info.setText(" | ".join(descs))
        else:
            self._lbl_criterion_info.setText(
                tr("grid_builder.select_at_least_one_criterion")
            )

    # ------------------------------------------------------------------
    # Manual node definition (point centroid + live Voronoi territory)
    # ------------------------------------------------------------------

    def showEvent(self, event):
        super().showEvent(event)
        if not self._chk_auto_nodes.isChecked():
            self._refresh_node_table()
            self._redraw_voronoi()

    def _refresh_node_table(self):
        """Rebuild the node table from the current system state."""
        if self._model is None:
            return
        self._table_updating = True
        try:
            nodes = list(self._model.state.nodes)
            self._node_table.setRowCount(len(nodes))
            for i, node in enumerate(nodes):
                self._node_table.setItem(i, 0, QTableWidgetItem(node.name))
                self._node_table.setItem(
                    i, 1, QTableWidgetItem(f"{node.centroid_lat:.5f}"))
                self._node_table.setItem(
                    i, 2, QTableWidgetItem(f"{node.centroid_lng:.5f}"))
        finally:
            self._table_updating = False

    def _on_node_table_changed(self, item):
        if self._table_updating or self._model is None:
            return
        row = item.row()
        if row >= len(self._model.state.nodes):
            return
        col = item.column()
        text = item.text().strip()
        if col == 0:
            self._model.update_node(row, name=text or f"Node {row}")
        else:
            try:
                val = float(text)
            except ValueError:
                self._refresh_node_table()   # revert to stored value
                return
            key = "centroid_lat" if col == 1 else "centroid_lng"
            self._model.update_node(row, **{key: val})
        self._redraw_voronoi()

    def _add_node_by_row(self):
        if self._model is None:
            return
        # Seed the centroid at the domain centre so it's immediately valid;
        # the user refines lat/lng in the table or by dragging on the map.
        if self._polygon:
            lat = sum(p[0] for p in self._polygon) / len(self._polygon)
            lng = sum(p[1] for p in self._polygon) / len(self._polygon)
        else:
            lat, lng = 0.0, 0.0
        idx = self._model.add_node()
        self._model.update_node(idx, centroid_lat=lat, centroid_lng=lng)
        self._refresh_node_table()
        self._redraw_voronoi()

    def _delete_selected_node(self):
        if self._model is None:
            return
        row = self._node_table.currentRow()
        if row < 0 or row >= len(self._model.state.nodes):
            return
        self._model.remove_node(row)
        self._refresh_node_table()
        self._redraw_voronoi()

    def _add_node_by_map(self):
        if self._map_widget is None:
            return
        self._awaiting_centroid = True
        self._lbl_cluster_status.setText(
            tr("grid_builder.click_on_the_map_to_place")
        )
        self._map_widget.set_mode("pick_centroid")

    def _on_map_centroid_picked(self, mode: str, lat: float, lng: float):
        # Only our own "Add node (click map)" requests act; MainWindow's
        # handler ignores these because its _pick_centroid_node is None.
        if mode != "pick_centroid" or not self._awaiting_centroid:
            return
        self._awaiting_centroid = False
        if self._model is not None:
            idx = self._model.add_node()
            self._model.update_node(idx, centroid_lat=lat, centroid_lng=lng)
            self._refresh_node_table()
            self._redraw_voronoi()
        self._lbl_cluster_status.setText("")
        # Back to navigation so later clicks don't keep dropping nodes.
        try:
            self._map_widget.set_mode("select")
        except Exception:
            pass

    def _on_centroid_pick_cancelled(self):
        if self._awaiting_centroid:
            self._awaiting_centroid = False
            self._lbl_cluster_status.setText("")

    def _redraw_voronoi(self):
        """Draw each node's Voronoi territory clipped to the domain polygon."""
        if self._map_widget is None or self._chk_auto_nodes.isChecked():
            return
        import json

        from esfex.visualization.workflows.voronoi_cells import (
            compute_voronoi_cells,
        )

        nodes = list(self._model.state.nodes) if self._model else []
        centroids = [(n.centroid_lat, n.centroid_lng) for n in nodes]
        if not centroids or len(self._polygon) < 3:
            self._clear_voronoi()
            return
        cells = compute_voronoi_cells(centroids, self._polygon)
        features = []
        for node, ring in zip(nodes, cells):
            if len(ring) < 3:
                continue
            coords = [[lng, lat] for lat, lng in ring]  # GeoJSON is [lng, lat]
            coords.append(coords[0])                     # close the ring
            features.append({
                "type": "Feature",
                "properties": {"name": node.name},
                "geometry": {"type": "Polygon", "coordinates": [coords]},
            })
        if not features:
            self._clear_voronoi()
            return
        fc = {"type": "FeatureCollection", "features": features}
        self._map_widget.add_geo_asset(
            "voronoi_cells", json.dumps(fc), "Node territories", "#3498db"
        )

    def _clear_voronoi(self):
        if self._map_widget is not None:
            try:
                self._map_widget.remove_geo_asset("voronoi_cells")
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Build
    # ------------------------------------------------------------------

    def _do_build(self):
        if self._built:
            return

        # Validate system selection
        if not self._combo_system.currentText():
            QMessageBox.warning(
                self, tr("grid_builder.no_system_title"),
                tr("grid_builder.no_system_msg"),
            )
            return

        self._btn_build.setEnabled(False)

        # Switch to the selected system before building
        self._switch_to_selected_system()

        # Snapshot baseline (or restore it on re-build). Without this,
        # going Back to Step 1 and clicking Build again would append on
        # top of the previously-built state and duplicate everything.
        self._snapshot_or_restore_baseline()

        if self._chk_auto_nodes.isChecked():
            self._start_clustering()
        else:
            # Build directly — nodes must pre-exist
            if not self._model.state.nodes:
                QMessageBox.warning(
                    self, tr("grid_builder.no_nodes_title"),
                    tr("grid_builder.no_nodes_msg"),
                )
                self._btn_build.setEnabled(True)
                return
            # Drop the territory overlay before drawing the real network.
            self._clear_voronoi()
            self._start_build(None)  # manual nodes — keep existing nodes

    def _start_clustering(self):
        from esfex.visualization.workflows.grid_mapping_clustering import (
            NodeClusteringWorker,
        )

        # Gather checked criteria
        selected = [
            key for key, chk in self._chk_criteria.items()
            if chk.isChecked()
        ]
        if not selected:
            QMessageBox.warning(
                self, tr("grid_builder.no_criterion_title"),
                tr("grid_builder.no_criterion_msg"),
            )
            self._btn_build.setEnabled(True)
            return

        self._lbl_cluster_status.setText(tr("grid_builder.running_node_clustering"))
        self._cluster_progress.setValue(0)
        self._cluster_progress.setVisible(True)

        # Stop a previous clustering run before replacing the reference —
        # otherwise the old QThread is dropped while still running.
        from esfex.visualization.workflows._wizard_utils import stop_thread
        stop_thread(getattr(self, "_clustering_worker", None))

        worker = NodeClusteringWorker(
            features=self._features,
            criteria=selected,
            min_nodes=self._spin_min_nodes.value(),
            max_nodes=self._spin_max_nodes.value(),
            bounds=self._bounds,
            polygon=self._polygon,
        )
        worker.progress.connect(self._on_clustering_progress)
        worker.finished.connect(self._on_clustering_done)
        worker.error.connect(self._on_clustering_error)
        self._clustering_worker = worker
        worker.start()

    def cancel_all(self):
        """Stop the clustering worker (called on wizard close/cancel).

        Without this the ``NodeClusteringWorker`` QThread can be destroyed
        while still running — the crash seen on large regions (e.g. a
        whole country) where clustering is still busy at teardown.
        """
        from esfex.visualization.workflows._wizard_utils import stop_thread
        stop_thread(getattr(self, "_clustering_worker", None))

    def _on_clustering_progress(self, pct: int, msg: str):
        self._cluster_progress.setValue(pct)
        self._lbl_cluster_status.setText(msg)

    def _on_clustering_done(self, result):
        # Naming finished. Hand the heavy node-creation + build off to a worker
        # thread so the GUI stays responsive (large systems used to freeze the
        # Studio for tens of minutes here).
        self._cluster_progress.setValue(100)
        self._lbl_cluster_status.setText(
            tr("grid_builder.clustering_done", count=result.n_clusters,
               criterion=" + ".join(
                   tr(f"grid_builder.cluster_criterion_{c}")
                   for c in result.criterion_used.split("+") if c))
        )
        self._start_build(result.node_positions)

    def _on_clustering_error(self, error_msg: str):
        self._cluster_progress.setVisible(False)
        self._lbl_cluster_status.setText(
            tr("grid_builder.clustering_error", error=error_msg))
        self._btn_build.setEnabled(True)

    def _start_build(self, node_positions):
        """Start the build pipeline on a background worker.

        ``node_positions`` is the auto-clustering result, or ``None`` to build
        on the user's existing (manual) nodes. Widget values are captured here
        on the main thread; the worker never touches a Qt widget.
        """
        from esfex.visualization.workflows.grid_mapping_build_worker import (
            BuildParams,
            GridBuildWorker,
        )

        self._lbl_build_status.setText(tr("grid_builder.building_network"))
        from esfex.visualization.workflows._wizard_utils import project_data_dir
        params = BuildParams(
            node_positions=node_positions,
            n_clusters=len(node_positions) if node_positions else 0,
            criterion_used="",
            features=self._features,
            config=self._config,
            station_radius_km=self._spin_station_radius.value(),
            simplify_level=self._combo_simplify.currentData() or 0,
            min_component=self._spin_min_component.value(),
            gen_availability=self._chk_gen_availability.isChecked(),
            use_weather=True,  # weather-based CF is now the default behaviour
            data_dir=project_data_dir(self),
        )

        # Block per-element signals so the thousands of created elements don't
        # each render synchronously; the worker mutates state and we repaint
        # once via stateLoaded when it finishes.
        self._model.blockSignals(True)

        # Indeterminate progress + repurpose the Build button as Cancel.
        self._cluster_progress.setRange(0, 0)
        self._cluster_progress.setVisible(True)
        self._btn_build.setText(tr("grid_builder.cancel"))
        try:
            self._btn_build.clicked.disconnect()
        except (RuntimeError, TypeError):
            pass
        self._btn_build.clicked.connect(self._on_build_cancel)
        self._btn_build.setEnabled(True)

        self._build_worker = GridBuildWorker(self._model, params, self)
        self._build_worker.progress.connect(self._on_build_progress)
        self._build_worker.finished.connect(self._on_build_done)
        self._build_worker.error.connect(self._on_build_error)
        self._build_worker.start()

    def _on_build_progress(self, text: str):
        self._lbl_build_status.setText(text)

    def _on_build_cancel(self):
        worker = getattr(self, "_build_worker", None)
        if worker is not None and worker.isRunning():
            self._lbl_build_status.setText(tr("grid_builder.cancelling"))
            self._btn_build.setEnabled(False)
            worker.cancel()

    def _restore_build_button(self):
        self._cluster_progress.setRange(0, 100)
        self._cluster_progress.setVisible(False)
        self._btn_build.setText(tr("grid_builder.build_network"))
        try:
            self._btn_build.clicked.disconnect()
        except (RuntimeError, TypeError):
            pass
        self._btn_build.clicked.connect(self._do_build)
        self._btn_build.setEnabled(True)

    def _on_build_done(self, res: dict):
        # Back on the main thread: unblock signals and repaint once.
        self._model.blockSignals(False)
        self._build_worker = None
        self._phase_timings = res.get("phase_timings", [])
        self._model.stateLoaded.emit()

        # Assemble the result text.
        def _header(key):
            return f"\u2500\u2500 {tr(key)} \u2500\u2500\n"

        sections = []
        if res.get("build_summary"):
            sections.append(res["build_summary"])
        if res.get("inference_summary"):
            sections.append(_header("grid_builder.report_section_inference")
                            + res["inference_summary"])
        if res.get("simplify_summary"):
            sections.append(_header("grid_builder.report_section_simplification")
                            + res["simplify_summary"])
        if res.get("island_summary"):
            sections.append(_header("grid_builder.report_section_cleanup")
                            + res["island_summary"])
        if self._phase_timings:
            total_s = sum(dt for _, dt in self._phase_timings)
            timing_lines = ["  " + tr("grid_builder.report_timing_line",
                                      label=label, seconds=f"{dt:.1f}")
                            for label, dt in self._phase_timings]
            timing_lines.append("  " + tr("grid_builder.report_timing_total",
                                          seconds=f"{total_s:.1f}"))
            sections.append(_header("grid_builder.report_section_timing")
                            + "\n".join(timing_lines))
        self._result_text.setPlainText("\n\n".join(sections))

        if res.get("cancelled"):
            self._lbl_build_status.setText(tr("grid_builder.build_cancelled_partial_network_shown"))
        else:
            level = res.get("simplify_level", 0)
            head = (tr("grid_builder.report_built_simplified", level=level)
                    if level > 0 else tr("grid_builder.report_built_cleanup"))
            self._lbl_build_status.setText(head)

        self._built = True
        self._connected = True
        self._restore_build_button()
        self.buildFinished.emit()

    def _on_build_error(self, msg: str):
        self._model.blockSignals(False)
        self._build_worker = None
        # Show whatever partial network was built before the failure.
        try:
            self._model.stateLoaded.emit()
        except Exception:
            pass
        self._lbl_build_status.setText(tr("grid_builder.error_msg", error=msg))
        self._restore_build_button()


# =====================================================================
# Bus graph helpers
# =====================================================================


def _build_bus_adjacency(state) -> dict[str, set[str]]:
    """Build an undirected bus adjacency graph from ALL connection types."""
    adj: dict[str, set[str]] = {bid: set() for bid in state.buses}
    for ln in state.transmission_lines:
        if ln.from_bus in adj and ln.to_bus in adj:
            adj[ln.from_bus].add(ln.to_bus)
            adj[ln.to_bus].add(ln.from_bus)
    for tr in state.transformers:
        if tr.from_bus in adj and tr.to_bus in adj:
            adj[tr.from_bus].add(tr.to_bus)
            adj[tr.to_bus].add(tr.from_bus)
    for c in state.acdc_converters:
        if c.from_bus in adj and c.to_bus in adj:
            adj[c.from_bus].add(c.to_bus)
            adj[c.to_bus].add(c.from_bus)
    for c in state.freq_converters:
        if c.from_bus in adj and c.to_bus in adj:
            adj[c.from_bus].add(c.to_bus)
            adj[c.to_bus].add(c.from_bus)
    return adj


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Haversine distance in km."""
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2
         + math.cos(math.radians(lat1))
         * math.cos(math.radians(lat2))
         * math.sin(dlon / 2) ** 2)
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


# =====================================================================
# Step 6: Demand Forecast & Distribution (integrated)
# =====================================================================


# The demand step's logic lives in grid_demand; these names stay importable
# from here
from esfex.visualization.workflows.grid_demand import (  # noqa: E402,F401
    _forecast_on_model_clock,
    forecast_node_demands,
    write_forecast_demand_csvs,
)


class GridMappingDemandStep(QWidget):
    """Forecast demand per node and distribute among busbars.

    Integrates ML-based demand forecasting into the grid-mapping wizard,
    reusing domain bounds from Step 1 and node positions from Step 3.

    Sub-sections:
      1. Demand Forecast — auto-detect country, fetch WB/ERA5, run ML
      2. Forecast Results — per-node peak/GWh/LF table
      3. Bus Distribution — building footprints → demand fractions
    """

    # Carries a no-arg callable from a worker thread to the GUI thread. Worker
    # threads (country detection, World Bank fetch, demand forecast) must never
    # touch Qt widgets directly; they emit their UI updates through this signal,
    # which Qt delivers as a queued call on the main thread.
    _ui_call = Signal(object)
    # True while Apply Demand Fractions runs (the wizard holds its navigation).
    busyChanged = Signal(bool)

    def __init__(self, model=None, all_states=None, map_widget=None,
                 parent=None):
        super().__init__(parent)
        self._ui_call.connect(self._on_ui_call)
        self._apply_cancel = None   # threading.Event of a running apply
        self._model = model
        self._all_states = all_states or {}
        self._map_widget = map_widget
        self._bounds: tuple[float, float, float, float] | None = None
        self._buildings_gdf = None
        self._classified_gdf = None
        self._targets: list[dict] = []
        self._assignments: list[dict] = []
        self._fetcher = None
        self._wb_data: dict = {}
        self._era5_data: dict = {}
        self._fetched_key = None  # inputs the cached WB/ERA5 data belong to
        self._forecast_result = None
        self._forecast_result_raw = None   # uncorrected demand_multi_year copy
        self._forecast_nodes: list = []
        self._forecast_worker = None
        # User-supplied observed hourly demand per node index (validation).
        self._observed: dict[int, "GuiNodeDemand"] = {}
        # When set (single-node mode, launched from the node panel) the whole
        # step — forecast, validation, distribution — is scoped to this node.
        self._target_node: int | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)

        scroll_content = QWidget()
        layout = QVBoxLayout(scroll_content)

        _hdr = QLabel(
            tr("grid_builder.b_step_6_demand_forecast_distribution")
        )
        _hdr.setWordWrap(True)
        layout.addWidget(_hdr)

        # ==============================================================
        # Section 1: Demand Forecast Configuration
        # ==============================================================
        forecast_group = QGroupBox(tr("grid_builder.1_demand_forecast"))
        fg = QVBoxLayout(forecast_group)

        # Country + base config (2 columns). Tighter columns: half the default
        # 6 px horizontal gap between columns.
        config_grid = QGridLayout()
        config_grid.setHorizontalSpacing(3)

        config_grid.addWidget(QLabel(tr("grid_builder.country")), 0, 0)
        self._combo_country = QComboBox()
        self._combo_country.setEditable(True)
        self._combo_country.setMinimumWidth(180)
        config_grid.addWidget(self._combo_country, 0, 1)

        self._btn_detect_country = QPushButton(tr("grid_builder.auto_detect"))
        self._btn_detect_country.setToolTip(
            tr("grid_builder.detect_country_from_polygon_centroid_via")
        )
        self._btn_detect_country.clicked.connect(self._detect_country)
        config_grid.addWidget(self._btn_detect_country, 0, 2)

        config_grid.addWidget(QLabel(tr("grid_builder.base_year")), 1, 0)
        self._spin_base_year = QSpinBox()
        self._spin_base_year.setRange(2000, 2100)
        self._spin_base_year.setValue(2025)
        config_grid.addWidget(self._spin_base_year, 1, 1)

        config_grid.addWidget(QLabel(tr("grid_builder.horizon_years")), 2, 0)
        self._spin_horizon = QSpinBox()
        self._spin_horizon.setRange(1, 50)
        self._spin_horizon.setValue(25)
        config_grid.addWidget(self._spin_horizon, 2, 1)

        config_grid.addWidget(QLabel(tr("grid_builder.ml_engine")), 3, 0)
        self._combo_engine = QComboBox()
        self._combo_engine.addItem(tr("grid_builder.engine_auto"), "auto")
        self._combo_engine.addItem("XGBoost", "xgboost")
        self._combo_engine.addItem(tr("grid_builder.engine_archetype"), "archetype")
        config_grid.addWidget(self._combo_engine, 3, 1)

        config_grid.addWidget(QLabel(tr("grid_builder.national_demand_gwh")), 4, 0)
        self._spin_national_gwh = QDoubleSpinBox()
        self._spin_national_gwh.setRange(0.0, 9_999_999.0)
        self._spin_national_gwh.setDecimals(1)
        self._spin_national_gwh.setValue(0.0)
        self._spin_national_gwh.setSpecialValueText(tr("grid_builder.auto_estimate"))
        self._spin_national_gwh.setToolTip(
            tr("grid_builder.override_total_national_demand_0_auto")
        )
        config_grid.addWidget(self._spin_national_gwh, 4, 1)

        fg.addLayout(config_grid)

        # GDP scenario + elasticity (collapsible row). GDP growth is no longer
        # a fixed user rate — it follows the gridded SSP GDP trajectory (real,
        # non-linear, per node). The user picks the SSP scenario instead.
        growth_row = QHBoxLayout()
        # Tighter inter-column gap so the three label+widget pairs (GDP /
        # Elasticity / Efficiency) fit within the default window width even on
        # HiDPI screens where the proportional fonts make each pair wider.
        growth_row.setSpacing(3)
        growth_row.addWidget(QLabel(tr("grid_builder.gdp_scenario")))
        self._combo_gdp_ssp = QComboBox()
        for ssp in ["SSP1", "SSP2", "SSP3", "SSP4", "SSP5"]:
            self._combo_gdp_ssp.addItem(ssp, ssp)
        self._combo_gdp_ssp.setCurrentIndex(1)   # SSP2
        self._combo_gdp_ssp.setToolTip(
            tr("grid_builder.shared_socioeconomic_pathway_for_the_gdp")
        )
        growth_row.addWidget(self._combo_gdp_ssp)

        growth_row.addWidget(QLabel(tr("grid_builder.elasticity")))
        self._spin_elasticity = QDoubleSpinBox()
        self._spin_elasticity.setRange(0.0, 2.0)
        self._spin_elasticity.setDecimals(2)
        self._spin_elasticity.setSingleStep(0.05)
        self._spin_elasticity.setValue(0.80)
        growth_row.addWidget(self._spin_elasticity)

        growth_row.addWidget(QLabel(tr("grid_builder.efficiency")))
        self._spin_efficiency = QDoubleSpinBox()
        self._spin_efficiency.setRange(0.0, 0.05)
        self._spin_efficiency.setDecimals(3)
        self._spin_efficiency.setSingleStep(0.001)
        self._spin_efficiency.setValue(0.005)
        self._spin_efficiency.setSuffix(" /yr")
        growth_row.addWidget(self._spin_efficiency)
        growth_row.addStretch()
        fg.addLayout(growth_row)

        # One button: fetch World Bank + ERA5 inputs, then run the forecast.
        btn_row = QHBoxLayout()
        self._btn_fetch_forecast = QPushButton(tr("grid_builder.fetch_and_forecast"))
        self._btn_fetch_forecast.setToolTip(tr("grid_builder.fetch_and_forecast_tip"))
        self._btn_fetch_forecast.setStyleSheet(
            scale_qss_fonts("font-size: 11px; font-weight: bold; padding: 4px 12px;")
        )
        self._btn_fetch_forecast.clicked.connect(self._fetch_and_forecast)
        btn_row.addWidget(self._btn_fetch_forecast)

        self._forecast_progress = QProgressBar()
        self._forecast_progress.setRange(0, 100)
        btn_row.addWidget(self._forecast_progress, 1)
        fg.addLayout(btn_row)

        self._lbl_forecast_status = QLabel("")
        self._lbl_forecast_status.setWordWrap(True)
        fg.addWidget(self._lbl_forecast_status)

        layout.addWidget(forecast_group)

        # ==============================================================
        # Section 2: Forecast Results
        # ==============================================================
        results_group = QGroupBox(tr("grid_builder.2_forecast_results"))
        rg = QVBoxLayout(results_group)

        self._forecast_table = QTableWidget(0, 4)
        self._forecast_table.setHorizontalHeaderLabels([tr(f"grid_builder.{k}") for k in (
            "col_node", "col_peak_mw", "col_annual_gwh", "col_load_factor")])
        self._forecast_table.horizontalHeader().setStretchLastSection(True)
        self._forecast_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers,
        )
        self._forecast_table.setMinimumHeight(100)
        rg.addWidget(self._forecast_table)

        self._lbl_forecast_summary = QLabel("")
        self._lbl_forecast_summary.setWordWrap(True)
        rg.addWidget(self._lbl_forecast_summary)

        self._btn_view_demand = QPushButton(tr("grid_builder.view_demand"))
        self._btn_view_demand.clicked.connect(self._on_view_demand)
        self._btn_view_demand.setEnabled(False)
        rg.addWidget(self._btn_view_demand)

        layout.addWidget(results_group)

        # ==============================================================
        # Section 2b: Validate against observed demand (optional)
        # ==============================================================
        val_group = QGroupBox(tr("grid_builder.2b_validate_against_observed_demand_optional"))
        vg = QVBoxLayout(val_group)
        _val_intro = QLabel(
            tr("grid_builder.import_your_own_observed_hourly_demand")
        )
        _val_intro.setWordWrap(True)
        vg.addWidget(_val_intro)

        imp_row = QHBoxLayout()
        imp_row.addWidget(QLabel(tr("grid_builder.node")))
        self._combo_obs_node = QComboBox()
        imp_row.addWidget(self._combo_obs_node, 1)
        self._btn_load_observed = QPushButton(tr("grid_builder.load_observed_csv"))
        self._btn_load_observed.setToolTip(tr("grid_builder.load_observed_csv_tip"))
        self._btn_load_observed.clicked.connect(self._load_observed_csv)
        self._btn_load_observed.setEnabled(False)
        imp_row.addWidget(self._btn_load_observed)
        self._btn_clear_observed = QPushButton(tr("grid_builder.clear_all"))
        self._btn_clear_observed.clicked.connect(self._clear_observed)
        imp_row.addWidget(self._btn_clear_observed)
        vg.addLayout(imp_row)

        self._obs_metrics_table = QTableWidget(0, 6)
        self._obs_metrics_table.setHorizontalHeaderLabels([tr(f"grid_builder.{k}") for k in (
            "col_node", "col_mape", "col_rmse_mw", "col_peak_err",
            "col_energy_err", "col_corr")])
        self._obs_metrics_table.horizontalHeader().setStretchLastSection(True)
        self._obs_metrics_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers)
        self._obs_metrics_table.setMinimumHeight(90)
        vg.addWidget(self._obs_metrics_table)

        val_btns = QHBoxLayout()
        self._btn_overlay_observed = QPushButton(tr("grid_builder.overlay"))
        self._btn_overlay_observed.setToolTip(
            tr("grid_builder.open_the_chart_with_the_observed"))
        self._btn_overlay_observed.clicked.connect(self._on_view_demand)
        self._btn_overlay_observed.setEnabled(False)
        val_btns.addWidget(self._btn_overlay_observed)
        self._chk_apply_correction = QCheckBox(tr("grid_builder.apply_month_hour_correction"))
        self._chk_apply_correction.setToolTip(
            tr("grid_builder.scale_the_forecast_so_the_base")
        )
        self._chk_apply_correction.toggled.connect(
            self._on_apply_correction_toggled)
        self._chk_apply_correction.setEnabled(False)
        val_btns.addWidget(self._chk_apply_correction)
        val_btns.addStretch()
        vg.addLayout(val_btns)

        self._lbl_validation_status = QLabel("")
        self._lbl_validation_status.setWordWrap(True)
        self._lbl_validation_status.setStyleSheet(scale_qss_fonts("color: #888; font-size: 11px;"))
        vg.addWidget(self._lbl_validation_status)

        layout.addWidget(val_group)

        # ==============================================================
        # Section 3: Bus Distribution (existing logic preserved)
        # ==============================================================
        dist_group = QGroupBox(
            tr("grid_builder.3_bus_distribution_spatial_demand_or")
        )
        self._dist_group = dist_group   # toggled in single-node mode
        dg = QVBoxLayout(dist_group)
        _dist_intro = QLabel(
            tr("grid_builder.distribute_each_node_s_forecast_demand")
        )
        # Without word-wrap this long line demands ~1233 px on a single row,
        # which forced the whole scroll panel (and every section above it) to
        # that width and produced a permanent horizontal scrollbar.
        _dist_intro.setWordWrap(True)
        dg.addWidget(_dist_intro)

        # ── Distribution method (one combo → one button) ──
        # 'Spatial demand' (recommended: the forecast's own per-cell demand) or a
        # 'Building footprint proxy' (pick which footprint database to download).
        method_row = QHBoxLayout()
        method_row.addWidget(QLabel(tr("grid_builder.distribution_method")))
        self._combo_bld_source = QComboBox()
        self._combo_bld_source.addItem(tr("grid_builder.method_spatial_demand"), "spatial")
        self._combo_bld_source.insertSeparator(self._combo_bld_source.count())
        # A non-selectable group header, then the footprint-proxy databases.
        self._combo_bld_source.addItem(tr("grid_builder.method_footprint_proxy"), None)
        _hdr_item = self._combo_bld_source.model().item(
            self._combo_bld_source.count() - 1)
        if _hdr_item is not None:
            _hdr_item.setEnabled(False)
        # Microsoft ML is spatially tiled (fast); Overture scans the whole global
        # dataset (slow) — kept as an option.
        self._combo_bld_source.addItem("Microsoft ML", "microsoft")
        self._combo_bld_source.addItem("Overture Maps", "overture")
        self._combo_bld_source.addItem("Google Open Buildings", "google")
        self._combo_bld_source.setCurrentIndex(0)  # Spatial demand (default)
        self._combo_bld_source.currentIndexChanged.connect(
            self._on_dist_method_changed)
        method_row.addWidget(self._combo_bld_source, 1)
        dg.addLayout(method_row)

        # Footprint-proxy options (classification rules + fallback), shown only
        # when a footprint database is the chosen method.
        self._footprint_opts = QWidget()
        _fo = QVBoxLayout(self._footprint_opts)
        _fo.setContentsMargins(0, 0, 0, 0)

        # Classification rules table
        self._rules_table = QTableWidget(0, 4)
        self._rules_table.setHorizontalHeaderLabels([tr(f"grid_builder.{k}") for k in (
            "col_type_name", "col_area_min", "col_area_max", "col_weight_m2")])
        self._rules_table.horizontalHeader().setStretchLastSection(True)
        self._rules_table.setMinimumHeight(100)
        _fo.addWidget(self._rules_table)

        rules_btn_row = QHBoxLayout()
        self._btn_add_rule = QPushButton(tr("grid_builder.add_rule"))
        self._btn_add_rule.clicked.connect(self._add_empty_rule)
        rules_btn_row.addWidget(self._btn_add_rule)
        self._btn_remove_rule = QPushButton(tr("grid_builder.remove_rule"))
        self._btn_remove_rule.clicked.connect(self._remove_selected_rule)
        rules_btn_row.addWidget(self._btn_remove_rule)
        rules_btn_row.addStretch()
        _fo.addLayout(rules_btn_row)

        # Fallback weight
        fallback_row = QHBoxLayout()
        fallback_row.addWidget(QLabel(tr("grid_builder.fallback_weight_m")))
        self._spin_fallback = QDoubleSpinBox()
        self._spin_fallback.setRange(0.0, 1.0)
        self._spin_fallback.setDecimals(4)
        self._spin_fallback.setSingleStep(0.01)
        self._spin_fallback.setValue(0.03)
        fallback_row.addWidget(self._spin_fallback)
        fallback_row.addStretch()
        _fo.addLayout(fallback_row)

        # Spatial demand runs by itself once the forecast is done (it takes
        # about a second); only a footprint database, which downloads the
        # buildings first, has a button and a progress bar of its own.
        dist_btn_row = QHBoxLayout()
        self._btn_fetch_bld = QPushButton(
            tr("grid_builder.distribute_by_spatial_demand"))
        self._btn_fetch_bld.setStyleSheet(
            scale_qss_fonts("font-size: 11px; font-weight: bold; padding: 4px 8px;")
        )
        self._btn_fetch_bld.setEnabled(False)
        self._btn_fetch_bld.clicked.connect(self._on_distribute)
        dist_btn_row.addWidget(self._btn_fetch_bld)
        self._bld_progress = QProgressBar()
        self._bld_progress.setRange(0, 100)
        dist_btn_row.addWidget(self._bld_progress, 1)
        _fo.addLayout(dist_btn_row)

        self._footprint_opts.setVisible(False)  # spatial is the default method
        dg.addWidget(self._footprint_opts)

        self._lbl_bld_status = QLabel("")
        self._lbl_bld_status.setWordWrap(True)
        dg.addWidget(self._lbl_bld_status)

        # Results table (bus fractions)
        self._results_table = QTableWidget(0, 5)
        self._results_table.setHorizontalHeaderLabels([tr(f"grid_builder.{k}") for k in (
            "col_node", "col_bus", "col_buildings", "col_old_fraction",
            "col_new_fraction")])
        self._results_table.horizontalHeader().setStretchLastSection(True)
        self._results_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers,
        )
        self._results_table.setMinimumHeight(120)
        dg.addWidget(self._results_table)

        # Apply button
        apply_row = QHBoxLayout()
        self._btn_apply = QPushButton(tr("grid_builder.apply_demand_fractions"))
        self._btn_apply.setStyleSheet(
            scale_qss_fonts("font-weight: bold; font-size: 11px; padding: 4px 16px;")
        )
        self._btn_apply.setEnabled(False)
        self._btn_apply.clicked.connect(self._apply_all)
        apply_row.addWidget(self._btn_apply)
        # Writing every node's multi-year demand takes a while (~45 s for
        # 136 nodes x 25 years): its own bar, beside its own button.
        self._apply_progress = QProgressBar()
        self._apply_progress.setRange(0, 100)
        self._apply_progress.setValue(0)
        apply_row.addWidget(self._apply_progress, 1)
        dg.addLayout(apply_row)

        self._lbl_apply_status = QLabel("")
        self._lbl_apply_status.setWordWrap(True)
        dg.addWidget(self._lbl_apply_status)

        layout.addWidget(dist_group)

        # Aliases for compatibility
        self._progress = self._bld_progress
        self._lbl_status = self._lbl_bld_status
        self._btn_run = self._btn_fetch_bld

        # Populate default rules
        self._load_default_rules()

        scroll.setWidget(scroll_content)
        outer.addWidget(scroll)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def _nodes_in_scope(self):
        """Nodes this step operates on: the single target node when scoped
        (node-panel mode), otherwise every node in the active system."""
        state = self._model.state if self._model else None
        if state is None:
            return []
        if self._target_node is not None:
            node = self._model.get_node(self._target_node)
            return [node] if node is not None else []
        return list(state.nodes)

    def set_single_node(self, model, node_index: int):
        """Scope the whole step to one node (launched from its attributes panel).

        Derives a study region from the node's own electrical infrastructure:
        the bounding box of its load/mixed buses (padded), or — when the node
        has no buses yet — a box around its centroid. Hides the bus-distribution
        section when the node has fewer than two demand-carrying buses.
        """
        self._target_node = node_index
        node = model.get_node(node_index)
        buses = [
            b for b in model.state.buses.values()
            if b.parent_node == node_index and b.role in ("load", "mixed")
            and (b.latitude or b.longitude)
        ] if node is not None else []
        if buses:
            lats = [b.latitude for b in buses]
            lons = [b.longitude for b in buses]
            s, w, n, e = min(lats), min(lons), max(lats), max(lons)
            # Pad to a minimum span so the density model has ≥1 grid cell.
            pad_lat = max(0.05, (0.3 - (n - s)) / 2.0)
            pad_lon = max(0.05, (0.3 - (e - w)) / 2.0)
            bounds = (s - pad_lat, w - pad_lon, n + pad_lat, e + pad_lon)
        elif node is not None:
            r = 0.25
            bounds = (node.centroid_lat - r, node.centroid_lng - r,
                      node.centroid_lat + r, node.centroid_lng + r)
        else:
            bounds = None
        # Adaptive infrastructure filter: distribution only makes sense with ≥2
        # demand-carrying buses to split between.
        load_buses = [
            b for b in model.state.buses.values()
            if b.parent_node == node_index and b.role in ("load", "mixed")
        ] if node is not None else []
        self._dist_group.setVisible(len(load_buses) >= 2)
        self.set_inputs(bounds, model, self._all_states)

    def set_inputs(self, bounds, model, all_states, polygon=None):
        """Called by wizard when navigating to this step."""
        self._model = model
        self._all_states = all_states
        self._bounds = bounds
        # The study-domain ring(s) — clips the demand-density cell grid to the
        # country so neighbouring nations' population doesn't leak into border
        # nodes. May be a single ring or a multi-ring (archipelago) domain.
        self._polygon = polygon or []
        self._buildings_gdf = None
        self._classified_gdf = None
        self._assignments.clear()
        self._forecast_result = None
        self._wb_data.clear()
        self._era5_data.clear()
        self._fetched_key = None

        # Reset UI
        self._forecast_progress.setValue(0)
        self._lbl_forecast_status.setText("")
        self._forecast_table.setRowCount(0)
        self._lbl_forecast_summary.setText("")
        self._bld_progress.setValue(0)
        self._lbl_bld_status.setText("")
        self._lbl_apply_status.setText("")
        self._results_table.setRowCount(0)
        self._btn_fetch_forecast.setEnabled(True)
        self._btn_fetch_bld.setEnabled(False)
        self._btn_apply.setEnabled(False)

        # Auto-detect eligible nodes for bus distribution
        self._detect_eligible_nodes()
        # Reflect the selected method's precondition on the Distribute button
        # (spatial stays disabled until a forecast; a footprint proxy is
        # runnable once bounds exist).
        self._update_distribute_enabled()

        # Auto-detect country from polygon centroid
        if bounds is not None:
            self._detect_country()

    def is_valid(self) -> bool:
        return True  # Step is optional

    # ==================================================================
    # Section 1: Demand Forecast
    # ==================================================================

    def _detect_country(self):
        """Detect the region's countries offline, with a Nominatim fallback.

        Tests the grid node coordinates (or a sample of the region's bounding
        box) against the bundled country polygons, so a region spanning several
        countries surfaces all of them and territories (Puerto Rico, ...) are
        not folded into their sovereign state. Nominatim is only used when the
        offline lookup finds nothing.
        """
        if self._bounds is None:
            return

        self._btn_detect_country.setEnabled(False)
        self._lbl_forecast_status.setText(tr("grid_builder.detecting_country"))

        # Prefer the actual node coordinates; fall back to a bbox sample.
        points: list[tuple[float, float]] = []
        if self._model is not None:
            for nd in self._nodes_in_scope():
                lat = getattr(nd, "centroid_lat", None)
                lng = getattr(nd, "centroid_lng", None)
                if lat is not None and lng is not None and (lat or lng):
                    points.append((lat, lng))
        bounds = self._bounds

        import threading

        def _populate(countries: list[dict]):
            self._combo_country.blockSignals(True)
            self._combo_country.clear()
            for c in countries:
                self._combo_country.addItem(
                    f"{c['name']} ({c['iso3']})", c)
            self._combo_country.blockSignals(False)
            if len(countries) == 1:
                c = countries[0]
                self._lbl_forecast_status.setText(
                    tr("grid_builder.country_detected", name=c["name"],
                       iso3=c["iso3"]))
            else:
                self._lbl_forecast_status.setText(
                    tr("grid_builder.countries_detected", count=len(countries)))
            self._btn_detect_country.setEnabled(True)

        def _do_detect():
            try:
                from esfex.visualization.workflows.grid_demand import detect_country
                countries = detect_country(bounds, points)
                if not countries:
                    raise RuntimeError("no country found")
                self._ui_call.emit(lambda c=countries: _populate(c))
            except Exception as exc:
                self._ui_call.emit(lambda e=exc: (
                    self._lbl_forecast_status.setText(
                        tr("grid_builder.country_detection_failed", error=e)),
                    self._btn_detect_country.setEnabled(True),
                ))

        threading.Thread(target=_do_detect, daemon=True).start()

    def _fetch_inputs_key(self):
        """Identify the inputs a fetch depends on (country, domain centre,
        weather year), or None when no country / bounds are set."""
        country_data = self._combo_country.currentData()
        if not country_data or not self._bounds:
            return None
        south, west, north, east = self._bounds
        weather_year = self._demand_settings().weather_year
        return (country_data.get("iso2", ""),
                round((south + north) / 2.0, 4), round((west + east) / 2.0, 4),
                weather_year)

    def _fetch_and_forecast(self):
        """Fetch the World Bank + ERA5 inputs, then run the forecast.

        The fetch is skipped when the data already on hand was fetched for
        the same country, domain and weather year, so re-running the forecast
        after tweaking its parameters doesn't hit the network again.
        """
        key = self._fetch_inputs_key()
        if key is not None and key == self._fetched_key \
                and self._wb_data and self._era5_data:
            self._run_forecast()
            return
        self._fetch_wb_era5(on_done=self._run_forecast)

    def _fetch_wb_era5(self, on_done=None):
        """Fetch World Bank indicators + ERA5 temperature in background,
        then call ``on_done`` on the GUI thread if the fetch succeeded."""
        country_data = self._combo_country.currentData()
        if not country_data:
            self._lbl_forecast_status.setText(
                tr("grid_builder.select_a_country_first")
            )
            return

        iso2 = country_data.get("iso2", "")
        fetch_key = self._fetch_inputs_key()

        self._btn_fetch_forecast.setEnabled(False)
        self._forecast_progress.setValue(5)
        self._lbl_forecast_status.setText(tr("grid_builder.fetching_world_bank_data"))

        # Read on the GUI thread, used by the fetch thread
        weather_year = self._demand_settings().weather_year
        bounds = self._bounds

        # Fetch WB + ERA5 in background
        import threading

        def _do_fetch():
            try:
                from esfex.visualization.workflows.grid_demand import (
                    fetch_era5_temperature,
                    fetch_world_bank,
                )

                wb = fetch_world_bank(iso2)
                self._wb_data = wb
                self._ui_call.emit(lambda wb=wb: (
                    self._forecast_progress.setValue(40),
                    self._lbl_forecast_status.setText(
                        tr("grid_builder.wb_fetching_era5",
                           gdp=f"{wb.get('gdp_per_capita', 0):,.0f}",
                           pop=f"{wb.get('population', 0):,.0f}")
                    ),
                ))

                # ERA5 via Open-Meteo, kept in UTC as fetched; the forecast
                # puts it on each node's local time
                self._era5_data = fetch_era5_temperature(bounds, weather_year)
                temp = self._era5_data["temperature_utc"]
                self._fetched_key = fetch_key

                def _fetched(wb=wb, temp=temp, weather_year=weather_year):
                    self._forecast_progress.setValue(60)
                    self._lbl_forecast_status.setText(
                        tr("grid_builder.wb_era5_done",
                           gdp=f"{wb.get('gdp_per_capita', 0):,.0f}",
                           pop=f"{wb.get('population', 0):,.0f}",
                           kwh=f"{wb.get('electric_consumption_kwh_capita', 0):,.0f}",
                           hours=len(temp), year=weather_year)
                    )
                    if on_done is not None:
                        on_done()  # keeps the button busy until it finishes
                    else:
                        self._btn_fetch_forecast.setEnabled(True)
                self._ui_call.emit(_fetched)

            except Exception as exc:
                self._ui_call.emit(lambda e=exc: (
                    self._lbl_forecast_status.setText(
                        tr("grid_builder.fetch_error", error=e)),
                    self._btn_fetch_forecast.setEnabled(True),
                    self._forecast_progress.setValue(0),
                ))

        threading.Thread(target=_do_fetch, daemon=True).start()

    def _on_ui_call(self, fn):
        """Run a worker-thread-supplied callable on the GUI thread.

        Connected to ``_ui_call``; because the widget lives on the main thread,
        emits from a worker thread are delivered here as a queued call, so the
        wrapped widget updates execute safely on the GUI thread.
        """
        try:
            fn()
        except Exception:
            logger.exception("Deferred GUI update failed")

    def _demand_settings(self):
        """The forecast settings on the step's controls."""
        from esfex.visualization.workflows.grid_demand import DemandSettings
        return DemandSettings(
            base_year=self._spin_base_year.value(),
            horizon=self._spin_horizon.value(),
            national_gwh=self._spin_national_gwh.value(),
            elasticity=self._spin_elasticity.value(),
            efficiency=self._spin_efficiency.value(),
            engine=self._combo_engine.currentData() or "auto",
            ssp=self._combo_gdp_ssp.currentData() or "SSP2",
        )

    def _run_forecast(self):
        """Run ML demand forecast using collected data."""
        from esfex.visualization.workflows.demand_estimation_analysis import (
            DemandProfileBuilder,
        )
        from esfex.visualization.workflows.grid_demand import forecast_inputs

        self._btn_fetch_forecast.setEnabled(False)
        self._forecast_progress.setValue(65)
        self._lbl_forecast_status.setText(tr("grid_builder.running_demand_forecast"))

        state = self._model.state if self._model else None
        if state is None:
            self._lbl_forecast_status.setText(tr("grid_builder.no_active_system"))
            self._btn_fetch_forecast.setEnabled(True)
            return

        nodes = self._nodes_in_scope()
        num_nodes = len(nodes)
        if num_nodes == 0:
            self._lbl_forecast_status.setText(tr("grid_builder.no_nodes_in_system"))
            self._btn_fetch_forecast.setEnabled(True)
            return

        cfg, proxy, macro, meteo = forecast_inputs(
            state, nodes, self._bounds, getattr(self, "_polygon", None) or [],
            self._combo_country.currentData() or {}, self._wb_data,
            self._era5_data, self._demand_settings(),
            single_node=self._target_node is not None)

        # Run in thread
        import threading

        def _do_forecast():
            # Heavy compute runs here; every widget update is marshalled to the
            # GUI thread via _ui_call (touching widgets here would crash Qt).
            try:
                builder = DemandProfileBuilder(cfg)
                result = builder.build(
                    proxy, macro, meteo,
                    progress_callback=lambda p, m: self._ui_call.emit(
                        lambda p=p, m=m: (
                            self._forecast_progress.setValue(65 + int(p * 0.30)),
                            self._lbl_forecast_status.setText(m),
                        )
                    ),
                )
                self._ui_call.emit(
                    lambda: self._populate_forecast_results(
                        result, nodes, num_nodes)
                )
            except Exception as exc:
                logger.exception("Demand forecast failed")
                self._ui_call.emit(lambda e=exc: (
                    self._lbl_forecast_status.setText(
                        tr("grid_builder.forecast_error", error=e)),
                    self._forecast_progress.setValue(0),
                ))
            self._ui_call.emit(lambda: self._btn_fetch_forecast.setEnabled(True))

        threading.Thread(target=_do_forecast, daemon=True).start()

    def _populate_forecast_results(self, result, nodes, num_nodes):
        """Render the forecast table + summary on the GUI thread."""
        import numpy as np
        self._forecast_result = result
        # Cache the uncorrected multi-year series so the observed-data
        # correction can be toggled on/off reversibly.
        _my = getattr(result, "demand_multi_year", None)
        self._forecast_result_raw = (
            np.array(_my, dtype=float).copy() if _my is not None else None
        )
        self._forecast_progress.setValue(95)

        self._forecast_table.setRowCount(num_nodes)
        for i, node in enumerate(nodes):
            peak = result.peak_mw[i] if i < len(result.peak_mw) else 0
            gwh = result.annual_gwh[i] if i < len(result.annual_gwh) else 0
            lf = result.load_factor[i] if i < len(result.load_factor) else 0
            self._forecast_table.setItem(i, 0, QTableWidgetItem(node.name))
            self._forecast_table.setItem(i, 1, QTableWidgetItem(f"{peak:.1f}"))
            self._forecast_table.setItem(i, 2, QTableWidgetItem(f"{gwh:.1f}"))
            self._forecast_table.setItem(i, 3, QTableWidgetItem(f"{lf:.3f}"))

        self._lbl_forecast_summary.setText(
            GridMappingDemandStep._system_total_text(result)
        )
        self._lbl_forecast_summary.setStyleSheet("color: #27ae60; padding: 4px;")
        self._forecast_progress.setValue(100)
        self._lbl_forecast_status.setText(tr("grid_builder.forecast_complete"))
        missing = self._density_model_missing_text(result)
        if missing:
            self._lbl_forecast_summary.setText(
                self._lbl_forecast_summary.text() + "<br>" + missing)
            self._lbl_forecast_summary.setStyleSheet("color: #d35400; padding: 4px;")

        # Remember the forecast nodes so the demand visualizer can read the
        # per-node hourly series straight from the result.
        self._forecast_nodes = list(nodes)
        self._btn_view_demand.setEnabled(True)

        # Observed-demand validation: refresh the node picker, reset the
        # correction toggle (a fresh forecast), and re-score any observed
        # series the user already loaded.
        self._refresh_obs_node_combo()
        self._btn_load_observed.setEnabled(True)
        self._chk_apply_correction.blockSignals(True)
        self._chk_apply_correction.setChecked(False)
        self._chk_apply_correction.blockSignals(False)
        self._refresh_validation()

        # Enable bus distribution for the selected method now that a forecast
        # exists (spatial becomes runnable; a footprint proxy already was), and
        # split by spatial demand right away: the user only reviews and applies.
        self._update_distribute_enabled()
        self._btn_apply.setEnabled(True)
        if self._combo_bld_source.currentData() == "spatial":
            self._distribute_by_spatial_demand()

    @staticmethod
    def _system_total_text(result) -> str:
        """The forecast's system-total line (peak, energy, load factor)."""
        return tr("grid_builder.forecast_system_total",
                  peak=f"{result.total_peak_mw:.1f}",
                  annual=f"{result.total_annual_gwh:.1f}",
                  lf=f"{result.total_load_factor:.3f}",
                  source=result.demand_source)

    @staticmethod
    def _density_model_missing_text(result):
        """What the forecast lacks for want of data, else '': the density
        model (no spatial cells, a trend instead of the model's pattern) or
        population / GDP rasters that could not be downloaded."""
        from esfex.visualization.workflows.grid_demand import density_model_missing
        missing = density_model_missing(result)
        if missing is None:
            return ""
        kind, what = missing
        if kind == "model":
            return tr("grid_builder.forecast_without_density_model",
                      source=getattr(result, "demand_source", "?"), path=what)
        return tr("grid_builder.forecast_data_download_failed", files=what)

    def _on_view_demand(self):
        """Open the demand visualizer with every forecasted node's series."""
        result = self._forecast_result
        if result is None:
            return
        import numpy as np

        from esfex.visualization.data.gui_model import GuiNodeDemand
        from esfex.visualization.panels.demand_visualizer import (
            DemandVisualizerDialog,
        )

        series = getattr(result, "demand_multi_year", None)
        if series is None:
            series = getattr(result, "demand", None)
        if series is None:
            return
        series = np.asarray(series)
        ncols = series.shape[1] if series.ndim > 1 else 1

        entries: list = []
        for i, node in enumerate(self._forecast_nodes):
            if i >= ncols:
                break
            col = series[:, i] if series.ndim > 1 else series
            data = [float(x) for x in col]
            fc = GuiNodeDemand(
                data=data, num_hours=len(data),
                peak_mw=float(max(data, default=0.0)),
                total_mwh=float(sum(data)))
            obs = self._observed.get(i)
            # 3-tuple (name, forecast, observed) when an observed series exists
            # for this node so the visualizer can overlay it.
            entries.append((node.name, fc, obs) if obs is not None
                           else (node.name, fc))
        if entries:
            try:
                start_year = int(self._spin_base_year.value())
            except Exception:
                start_year = 2025
            DemandVisualizerDialog(
                entries, self, start_year=start_year).exec()

    # ==================================================================
    # Observed-demand validation & post-hoc correction
    # ==================================================================

    def _refresh_obs_node_combo(self):
        self._combo_obs_node.blockSignals(True)
        self._combo_obs_node.clear()
        for i, node in enumerate(self._forecast_nodes):
            tag = " ✓" if i in self._observed else ""
            self._combo_obs_node.addItem(f"{node.name}{tag}", i)
        self._combo_obs_node.blockSignals(False)

    def _load_observed_csv(self):
        if not self._forecast_nodes:
            return
        idx = self._combo_obs_node.currentData()
        if idx is None:
            return
        from PySide6.QtWidgets import QFileDialog
        path, _ = QFileDialog.getOpenFileName(
            self, tr("grid_builder.load_observed_title"), "",
            tr("grid_builder.demand_file_filter"))
        if not path:
            return
        try:
            import pandas as pd
            if path.lower().endswith((".xlsx", ".xls")):
                df = pd.read_excel(path, header=None)
            else:
                df = pd.read_csv(path, header=None)
            series = df.iloc[:, 0].astype(float)   # one series = selected node
            data = [float(x) for x in series.tolist()]
        except Exception as exc:
            QMessageBox.warning(self, tr("grid_builder.load_failed_title"),
                                tr("grid_builder.load_failed_msg", error=exc))
            return
        from esfex.visualization.data.gui_model import GuiNodeDemand
        self._observed[idx] = GuiNodeDemand(
            csv_path=path, data=data, num_hours=len(data),
            peak_mw=float(max(data, default=0.0)),
            total_mwh=float(sum(data)))
        self._refresh_obs_node_combo()
        pos = self._combo_obs_node.findData(idx)
        if pos >= 0:
            self._combo_obs_node.setCurrentIndex(pos)
        self._refresh_validation()

    def _clear_observed(self):
        self._observed.clear()
        if self._chk_apply_correction.isChecked():
            self._chk_apply_correction.setChecked(False)  # restores raw
        self._refresh_obs_node_combo()
        self._refresh_validation()

    def _forecast_dims(self):
        """Return (raw_multi_year, n_per_year, base_year, resolution_hours)."""
        my = self._forecast_result_raw
        if my is None:
            return None, 0, 2025, 1.0
        cfg = getattr(self._forecast_result, "config", None)
        years = getattr(cfg, "simulation_years", 0) or 1
        try:
            base_year = int(self._spin_base_year.value())
        except Exception:
            base_year = getattr(cfg, "base_year", 2025)
        res = getattr(self._forecast_result, "resolution_hours", 1.0) or 1.0
        n = my.shape[0] // years if my.ndim > 1 else len(my) // years
        return my, max(int(n), 1), base_year, float(res)

    def _refresh_validation(self):
        """Recompute per-node metrics and enable/disable the controls."""
        from esfex.visualization.workflows.metrics_validation import (
            forecast_metrics,
        )
        has_obs = bool(self._observed) and self._forecast_result_raw is not None
        self._btn_overlay_observed.setEnabled(has_obs)
        self._chk_apply_correction.setEnabled(has_obs)
        rows = sorted(self._observed.keys())
        self._obs_metrics_table.setRowCount(len(rows))
        if not has_obs:
            self._lbl_validation_status.setText("")
            return
        raw, n_per_year, base_year, res = self._forecast_dims()
        for r, idx in enumerate(rows):
            name = (self._forecast_nodes[idx].name
                    if idx < len(self._forecast_nodes) else f"node_{idx}")
            obs = self._observed[idx].data or []
            fc = raw[:n_per_year, idx] if raw.ndim > 1 else raw[:n_per_year]
            m = forecast_metrics(obs, fc)
            vals = [name,
                    f"{m.get('mape', float('nan')):.1f}",
                    f"{m.get('rmse', float('nan')):.1f}",
                    f"{m.get('peak_err', float('nan')):+.1f}",
                    f"{m.get('energy_err', float('nan')):+.1f}",
                    f"{m.get('corr', float('nan')):.2f}"]
            for c, v in enumerate(vals):
                self._obs_metrics_table.setItem(r, c, QTableWidgetItem(str(v)))
        self._lbl_validation_status.setText(
            tr("grid_builder.observed_nodes", count=len(rows)))

    def _on_apply_correction_toggled(self, checked: bool):
        if self._forecast_result is None or self._forecast_result_raw is None:
            return
        raw = self._forecast_result_raw
        if not checked:
            self._forecast_result.demand_multi_year = raw.copy()
            self._recompute_node_stats(raw)
            self._lbl_validation_status.setText(tr("grid_builder.correction_off_raw_forecast"))
            return
        from esfex.visualization.workflows.metrics_validation import (
            apply_factors, month_hour_factors,
        )
        _, n_per_year, base_year, res = self._forecast_dims()
        corrected = raw.copy()
        ncols = raw.shape[1] if raw.ndim > 1 else 1
        n_applied = 0
        for idx, obs_demand in self._observed.items():
            if idx >= ncols:
                continue
            obs = obs_demand.data or []
            fc_base = raw[:n_per_year, idx] if raw.ndim > 1 else raw[:n_per_year]
            factors = month_hour_factors(obs, fc_base, base_year, res)
            col = raw[:, idx] if raw.ndim > 1 else raw
            new_col = apply_factors(col, factors, base_year, n_per_year, res)
            if raw.ndim > 1:
                corrected[:, idx] = new_col
            else:
                corrected = new_col
            n_applied += 1
        self._forecast_result.demand_multi_year = corrected
        self._recompute_node_stats(corrected)
        self._lbl_validation_status.setText(
            tr("grid_builder.correction_applied", count=n_applied))

    def _recompute_node_stats(self, multi_year):
        """Refresh per-node peak/GWh/LF + the results table + system total."""
        import numpy as np
        result = self._forecast_result
        if result is None or multi_year is None:
            return
        my = np.asarray(multi_year)
        _, n_per_year, _, _ = self._forecast_dims()
        ncols = my.shape[1] if my.ndim > 1 else 1
        peaks, gwhs, lfs = [], [], []
        for i in range(ncols):
            base = my[:n_per_year, i] if my.ndim > 1 else my[:n_per_year]
            peak = float(base.max()) if base.size else 0.0
            gwh = float(base.sum()) / 1000.0
            lf = float(base.mean() / peak) if peak > 0 else 0.0
            peaks.append(peak)
            gwhs.append(gwh)
            lfs.append(lf)
            if i < self._forecast_table.rowCount():
                self._forecast_table.setItem(i, 1, QTableWidgetItem(f"{peak:.1f}"))
                self._forecast_table.setItem(i, 2, QTableWidgetItem(f"{gwh:.1f}"))
                self._forecast_table.setItem(i, 3, QTableWidgetItem(f"{lf:.3f}"))
        result.peak_mw = peaks
        result.annual_gwh = gwhs
        result.load_factor = lfs
        result.total_peak_mw = float(sum(peaks))
        result.total_annual_gwh = float(sum(gwhs))
        if my.ndim > 1 and n_per_year > 0:
            sys_base = my[:n_per_year, :].sum(axis=1)
            sp = float(sys_base.max()) if sys_base.size else 0.0
            result.total_load_factor = (
                float(sys_base.mean() / sp) if sp > 0 else 0.0)
        self._lbl_forecast_summary.setText(
            GridMappingDemandStep._system_total_text(result))

    # ==================================================================
    # Section 2: Eligible nodes detection (for bus distribution)
    # ==================================================================

    @staticmethod
    def _distribution_buses(state, node_index):
        """Busbars eligible to receive a demand split for one node
        (``grid_demand.distribution_buses``)."""
        from esfex.visualization.workflows.grid_demand import distribution_buses
        return distribution_buses(state, node_index)

    def _detect_eligible_nodes(self):
        """Find all nodes with >= 2 busbars to split demand across.

        Prefers load/mixed buses; for HV-only nodes (all ``connection`` after
        role-repair) falls back to every busbar so distribution still works.
        """
        self._targets.clear()
        self._all_eligible: list[dict] = []

        state = self._model.state if self._model else None
        if state is None:
            return

        for node in self._nodes_in_scope():
            buses = self._distribution_buses(state, node.index)
            if len(buses) >= 2:
                self._all_eligible.append({
                    "node_index": node.index,
                    "node_name": node.name,
                    "peak_mw": node.demand.peak_mw if node.demand else 0.0,
                    "buses": buses,
                })
                self._targets.append(self._all_eligible[-1])

    # ==================================================================
    # Section 3: Bus Distribution (preserved from original)
    # ==================================================================

    def _update_distribute_enabled(self):
        """Enable the single Distribute button when the *selected* method can run.

        The methods have different preconditions — spatial demand needs a
        completed forecast (it splits the forecast's per-cell demand), a
        footprint proxy only needs the domain bounds (it can run before a
        forecast). The unified button must reflect whichever method the combo
        currently selects, so this is re-evaluated on method change, on forecast
        completion and on reset. (Before the two buttons were merged, the spatial
        button was always enabled and the footprint button gated on bounds; the
        merge collapsed both onto a single ``has_eligible`` gate, which left the
        button dead for spatial when no footprint targets were detected.)"""
        method = self._combo_bld_source.currentData()
        if method == "spatial":
            ok = self._forecast_result is not None
        elif method in ("microsoft", "overture", "google"):
            ok = self._bounds is not None
        else:  # the disabled 'Building footprint proxy' header
            ok = False
        self._btn_fetch_bld.setEnabled(ok)

    def _on_dist_method_changed(self, *_):
        """Show the footprint-proxy options only for a footprint database; snap
        off the non-selectable group header."""
        data = self._combo_bld_source.currentData()
        if data is None:  # landed on the disabled 'Building footprint proxy' header
            self._combo_bld_source.setCurrentIndex(0)  # back to Spatial demand
            return
        self._footprint_opts.setVisible(data != "spatial")
        self._update_distribute_enabled()
        if data == "spatial" and self._forecast_result is not None:
            self._distribute_by_spatial_demand()

    def _on_distribute(self):
        """Run the distribution method selected in the combo."""
        method = self._combo_bld_source.currentData()
        if method == "spatial":
            self._distribute_by_spatial_demand()
        elif method in ("microsoft", "overture", "google"):
            self._fetch_buildings()  # reads the source from the same combo

    def _fetch_buildings(self):
        if self._bounds is None:
            self._lbl_bld_status.setText(tr("grid_builder.no_domain_bounds_available"))
            return

        from esfex.visualization.workflows.data_fetchers import (
            BuildingFetcher,
        )

        source = self._combo_bld_source.currentData()
        self._btn_fetch_bld.setEnabled(False)
        self._lbl_bld_status.setText(tr("grid_builder.fetching_building_footprints"))
        self._bld_progress.setValue(0)

        from esfex.visualization.workflows._wizard_utils import stop_thread
        stop_thread(getattr(self, "_fetcher", None))
        self._fetcher = BuildingFetcher(source, self._bounds)
        self._fetcher.progress.connect(self._on_bld_progress)
        self._fetcher.finished.connect(self._on_bld_finished)
        self._fetcher.error.connect(self._on_bld_error)
        self._fetcher.start()

    def _on_bld_progress(self, pct, msg):
        self._bld_progress.setValue(pct)
        self._lbl_bld_status.setText(msg)

    def _on_bld_finished(self, gdf):
        self._buildings_gdf = gdf
        n = len(gdf) if gdf is not None else 0
        self._lbl_bld_status.setText(
            tr("grid_builder.buildings_loaded", count=f"{n:,}")
        )
        self._bld_progress.setValue(50)
        if n > 0:
            self._run_classify_and_distribute()
        else:
            self._btn_fetch_bld.setEnabled(True)

    def _on_bld_error(self, msg):
        self._btn_fetch_bld.setEnabled(True)
        self._lbl_bld_status.setText(tr("grid_builder.error_msg", error=msg))
        self._bld_progress.setValue(0)

    def _load_default_rules(self):
        """Populate rules table with the default classification rules."""
        from esfex.visualization.workflows.demand_analysis import (
            DEFAULT_RULES,
        )
        self._rules_table.setRowCount(len(DEFAULT_RULES))
        for row, rule in enumerate(DEFAULT_RULES):
            self._rules_table.setItem(
                row, 0, QTableWidgetItem(rule.name))
            self._rules_table.setItem(
                row, 1, QTableWidgetItem(str(rule.area_min_m2)))
            area_max_str = (
                "\u221e" if rule.area_max_m2 == math.inf
                else str(rule.area_max_m2)
            )
            self._rules_table.setItem(
                row, 2, QTableWidgetItem(area_max_str))
            self._rules_table.setItem(
                row, 3, QTableWidgetItem(str(rule.weight_per_m2)))

    def _get_rules(self):
        from esfex.visualization.workflows.demand_analysis import (
            BuildingTypeRule,
        )
        rules = []
        for row in range(self._rules_table.rowCount()):
            name = self._rules_table.item(row, 0)
            area_min = self._rules_table.item(row, 1)
            area_max = self._rules_table.item(row, 2)
            weight = self._rules_table.item(row, 3)
            if name is None:
                continue
            area_max_val = math.inf
            if area_max and area_max.text() not in ("\u221e", "inf", ""):
                try:
                    area_max_val = float(area_max.text())
                except ValueError:
                    area_max_val = math.inf
            rules.append(BuildingTypeRule(
                name=name.text(),
                area_min_m2=float(area_min.text()) if area_min else 0.0,
                area_max_m2=area_max_val,
                weight_per_m2=float(weight.text()) if weight else 0.05,
            ))
        return rules

    def _add_empty_rule(self):
        row = self._rules_table.rowCount()
        self._rules_table.insertRow(row)
        self._rules_table.setItem(row, 0, QTableWidgetItem("New Type"))
        self._rules_table.setItem(row, 1, QTableWidgetItem("0"))
        self._rules_table.setItem(row, 2, QTableWidgetItem("\u221e"))
        self._rules_table.setItem(row, 3, QTableWidgetItem("0.05"))

    def _remove_selected_rule(self):
        row = self._rules_table.currentRow()
        if row >= 0:
            self._rules_table.removeRow(row)

    def _run_classify_and_distribute(self):
        """Classify buildings and assign each to its nearest bus.

        The work runs in a background ``ClassifyDistributeWorker`` so the window
        stays responsive even for whole-country footprint sets (the previous
        synchronous version froze the UI on hundreds of thousands of buildings).
        """
        if self._buildings_gdf is None or self._buildings_gdf.empty:
            self._lbl_status.setText(tr("grid_builder.no_buildings_loaded"))
            return

        from esfex.visualization.workflows.demand_analysis import (
            ClassifyDistributeWorker,
        )

        self._btn_run.setEnabled(False)
        self._btn_apply.setEnabled(False)
        self._results_table.setRowCount(0)
        self._assignments.clear()
        self._progress.setValue(10)
        self._lbl_status.setText(tr("grid_builder.classifying_buildings"))

        rules = self._get_rules()
        fallback = self._spin_fallback.value()
        from esfex.visualization.workflows._wizard_utils import stop_thread
        stop_thread(getattr(self, "_classify_worker", None))
        # Every bus of the state decides which node a building belongs to,
        # so a node's split counts only its own buildings.
        state = self._model.state if self._model else None
        reference = [
            (b.latitude, b.longitude, (None, b.parent_node))
            for b in (state.buses.values() if state is not None else [])
        ]
        self._classify_worker = ClassifyDistributeWorker(
            self._buildings_gdf, rules, fallback, list(self._targets),
            reference_buses=reference or None,
        )
        self._classify_worker.progress.connect(self._on_classify_dist_progress)
        self._classify_worker.finished.connect(self._on_classify_dist_done)
        self._classify_worker.error.connect(self._on_classify_dist_error)
        self._classify_worker.start()

    def _on_classify_dist_progress(self, pct, msg):
        self._progress.setValue(pct)
        if msg:
            self._lbl_status.setText(msg)

    def _on_classify_dist_error(self, msg):
        self._lbl_status.setText(tr("grid_builder.classification_failed", error=msg))
        self._progress.setValue(0)
        self._btn_run.setEnabled(True)

    def _on_classify_dist_done(self, assignments, summary):
        """Render assignments + classification summary on the GUI thread."""
        self._assignments = list(assignments)

        cls_lines = []
        for _, r in summary.iterrows():
            cls_lines.append(
                tr("grid_builder.building_class_line", type=r["building_type"],
                   count=f"{int(r['count']):,}",
                   area=f"{r['total_area_m2']:,.0f}",
                   weight=f"{r['total_weight']:.1f}")
            )

        self._render_assignments_table()

        self._progress.setValue(100)
        total_bld = int(summary["count"].sum()) if not summary.empty else 0
        total_w = summary["total_weight"].sum() if not summary.empty else 0.0
        self._lbl_status.setText(
            tr("grid_builder.classified_buildings", count=f"{total_bld:,}",
               classes="; ".join(cls_lines), weight=f"{total_w:.1f}",
               buses=len(self._assignments))
        )
        self._btn_run.setEnabled(True)
        self._btn_apply.setEnabled(len(self._assignments) > 0)

    def _render_assignments_table(self):
        """Render ``self._assignments`` into the bus-fraction results table.
        The 3rd column shows the per-bus building count or demand cell count."""
        rows = self._assignments
        self._results_table.setRowCount(len(rows))
        for row_idx, a in enumerate(rows):
            self._results_table.setItem(row_idx, 0, QTableWidgetItem(a["node_name"]))
            self._results_table.setItem(
                row_idx, 1, QTableWidgetItem(f"{a['bus_id']} ({a['bus_name']})"))
            self._results_table.setItem(
                row_idx, 2, QTableWidgetItem(f"{a.get('building_count', 0):,}"))
            self._results_table.setItem(
                row_idx, 3, QTableWidgetItem(f"{a['old_fraction']:.4f}"))
            self._results_table.setItem(
                row_idx, 4, QTableWidgetItem(f"{a['new_fraction']:.4f}"))

    def _distribute_by_spatial_demand(self):
        """Distribute each node's demand among its buses using the density
        model's spatial demand: each part of a cell goes to the nearest
        delivery bus of its node (``grid_demand.spatial_assignments``), the
        rule the forecast gave the node its demand by. Produces the same
        ``self._assignments`` the Apply step consumes."""
        from esfex.visualization.workflows.grid_demand import spatial_assignments
        res = getattr(self, "_forecast_result", None)
        if res is None or not getattr(res, "cell_annual_mwh", None):
            self._lbl_bld_status.setText(
                GridMappingDemandStep._density_model_missing_text(res)
                or tr("grid_builder.run_the_demand_forecast_auto_xgboost"))
            return
        state = self._model.state if self._model else None
        nodes = self._nodes_in_scope() if state else []
        if not nodes:
            self._lbl_bld_status.setText(tr("grid_builder.no_nodes_in_the_active_system"))
            return
        self._assignments, n_nodes, n_single = spatial_assignments(state, nodes, res)

        self._render_assignments_table()
        self._progress.setValue(100)
        # Apply must also be enabled when only single-bus nodes exist (a fully
        # reduced grid) or a forecast is present, so per-node demand still writes.
        self._btn_apply.setEnabled(
            len(self._assignments) > 0 or self._forecast_result is not None)
        self._lbl_bld_status.setText(
            tr("grid_builder.demand_distribution_done",
               fractions=len(self._assignments), multi=n_nodes,
               single=n_single, cells=len(res.cell_lats)))

    def _apply_all(self):
        """Apply forecast demand to nodes + bus fractions to model.

        Writing each node's hourly series to CSV is the slow part (~45 s for
        136 nodes x 25 years): it runs on a worker thread with its progress on
        the bar beside the button, and the GUI stays responsive. The model is
        changed on the GUI thread only, once the files are written. It ran
        entirely on the GUI thread, which froze the wizard with no sign of
        progress.
        """
        if not self._model or self._apply_cancel is not None:
            return
        import threading

        # Apply forecast demand to nodes (if forecast was run). Each node's
        # hourly series is written to a CSV and a full GuiNodeDemand is stored
        # (csv_path + data + stats), so the serializer emits ``demand_paths``
        # and the runner finds the files.
        job = None
        if self._forecast_result is not None:
            # Output dir: the project's folder if it has one (same convention
            # as the availability profiles), else the working directory.
            from esfex.visualization.workflows._wizard_utils import (
                project_data_dir,
            )
            data_dir = project_data_dir(self)
            out_dir = (Path(data_dir) if data_dir else Path.cwd()) / "demand"
            # The forecast is in local time: save it on the model clock (the
            # one the weather availability already used, else the standard
            # time of the zone with most forecast demand) and record it.
            from esfex.visualization.workflows.grid_demand import demand_model_clock
            nodes = self._nodes_in_scope()
            clock = demand_model_clock(self._model.global_settings, nodes,
                                       self._forecast_result)
            job = (nodes, self._forecast_result, out_dir, clock)

        cancel = threading.Event()
        self._apply_cancel = cancel
        self._set_applying(True)
        if job is None:
            self._finish_apply(None, [], cancel)
            return

        nodes, result, out_dir, clock = job
        # The file names carry the system: every system of the project
        # writes to the same folder.
        system = getattr(self._model.state, "name", "") or ""

        def _progress(done, total):
            self._ui_call.emit(lambda d=done, t=total: (
                self._apply_progress.setValue(int(95 * d / max(t, 1))),
                self._lbl_apply_status.setText(
                    tr("grid_builder.apply_progress_demand", done=d, total=t)),
            ))

        def _do_apply():
            try:
                demands = forecast_node_demands(
                    nodes, result, out_dir, model_clock=clock,
                    progress=_progress, cancelled=cancel.is_set,
                    system=system)
            except Exception as exc:
                logger.exception("Applying the demand forecast failed")
                self._ui_call.emit(lambda e=exc: self._fail_apply(e, cancel))
                return
            self._ui_call.emit(
                lambda: self._finish_apply(nodes, demands, cancel))

        threading.Thread(target=_do_apply, daemon=True).start()

    def _set_applying(self, busy: bool):
        """Hold the step's actions (and, via busyChanged, the wizard's
        navigation) while an apply runs."""
        btns = [b for b in (self._btn_apply, self._btn_fetch_bld,
                            getattr(self, "_btn_fetch_forecast", None))
                if b is not None]
        if busy:
            # Restored as they were: a button that was off stays off.
            self._apply_held = [(b, b.isEnabled()) for b in btns]
            for b in btns:
                b.setEnabled(False)
        else:
            for b, was in getattr(self, "_apply_held", []):
                b.setEnabled(was)
            self._apply_held = []
        if busy:
            self._apply_progress.setValue(0)
            self._lbl_apply_status.setStyleSheet("padding: 4px;")
            self._lbl_apply_status.setText(
                tr("grid_builder.apply_progress_start"))
        self.busyChanged.emit(busy)

    def _fail_apply(self, exc, cancel):
        if cancel is not self._apply_cancel:
            return
        self._apply_cancel = None
        self._set_applying(False)
        self._apply_progress.setValue(0)
        self._lbl_apply_status.setText(tr("grid_builder.apply_error", error=exc))
        self._lbl_apply_status.setStyleSheet(
            "color: #c0392b; font-weight: bold; padding: 4px;")

    def _finish_apply(self, nodes, demands, cancel):
        """Store the written demand and the bus fractions (GUI thread)."""
        if cancel is not self._apply_cancel or cancel.is_set():
            return
        self._apply_cancel = None
        from esfex.visualization.workflows.grid_demand import store_demand
        applied_demand, applied_fracs = store_demand(
            self._model, nodes or [], demands, self._assignments)

        self._set_applying(False)
        self._btn_apply.setEnabled(False)
        self._apply_progress.setValue(100)
        if applied_demand and applied_fracs:
            text = tr("grid_builder.apply_done_both", nodes=applied_demand,
                      buses=applied_fracs)
        elif applied_demand:
            text = tr("grid_builder.apply_done_demand", nodes=applied_demand)
        elif applied_fracs:
            text = tr("grid_builder.apply_done_fractions", buses=applied_fracs)
        else:
            text = tr("grid_builder.apply_nothing")
        self._lbl_apply_status.setText(text)
        self._lbl_apply_status.setStyleSheet(
            "color: #27ae60; font-weight: bold; padding: 4px;"
        )

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def cleanup_map(self):
        """Remove demand cluster overlays from the map."""
        if self._map_widget:
            try:
                self._map_widget.clear_demand_clusters()
            except Exception:
                pass

    def cancel_all(self):
        """Stop the building-fetch and classify/distribute workers.

        Invoked by ``cleanup_wizard`` on close so neither QThread is
        destroyed while still running.
        """
        from esfex.visualization.workflows._wizard_utils import stop_thread
        stop_thread(getattr(self, "_fetcher", None))
        stop_thread(getattr(self, "_classify_worker", None))
        # An apply in progress stops after its current node; nothing of it is
        # stored on the model.
        if getattr(self, "_apply_cancel", None) is not None:
            self._apply_cancel.set()
            self._apply_cancel = None
