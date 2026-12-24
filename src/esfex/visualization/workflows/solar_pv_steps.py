"""Step widgets for the Solar PV Potential Assessment wizard.

Each step is a QWidget displayed in the wizard's QStackedWidget.
"""

from __future__ import annotations

import json
import math
from typing import Optional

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
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from esfex.plugins.availability_generator.sources import SOURCES, source_label
from esfex.visualization.i18n import tr
from solarex.config import (
    CAPACITY_DENSITY,
    CriterionConfig,
    DEFAULT_LULC_SCORES,
    MCDAConfig,
    ModuleSpec,
)
from solarex.config import SolarConfig as SolarPVConfig
from solarex.core.panel import uses_azimuth, uses_tilt
from solarex.data.module_db import load_module_database

#: Order of the tracking control's items
_TRACKING_BY_INDEX = ("none", "horizontal", "vertical", "dual")


class _ModuleLoaderThread(QThread):
    """Load CEC module database on background thread to avoid blocking the UI."""

    finished = Signal(list)
    error = Signal(str)

    def run(self):
        try:
            modules = load_module_database()
            self.finished.emit(modules)
        except Exception as exc:
            self.error.emit(str(exc))


# =====================================================================
# Step 1: Domain Definition
# =====================================================================


class SolarPVDomainStep(QWidget):
    """Define the geographic bounding box for solar PV assessment."""

    domainChanged = Signal()

    def __init__(self, map_widget, parent=None, geo_assets_provider=None):
        super().__init__(parent)
        self._map_widget = map_widget

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr("wizard_solar_pv.domain_desc")))

        # Standard two-column domain selector: draw a polygon OR apply a GeoAsset.
        from esfex.visualization.workflows._domain_definition import (
            DomainDefinitionWidget,
        )
        self._domain = DomainDefinitionWidget(map_widget, geo_assets_provider)
        self._domain.domainChanged.connect(self.domainChanged)
        layout.addWidget(self._domain)
        layout.addStretch()

    def get_bounds(self) -> tuple[float, float, float, float]:
        return self._domain.get_bounds()  # type: ignore[return-value]

    def get_polygon(self) -> list[tuple[float, float]]:
        return self._domain.get_polygon()

    def is_valid(self) -> bool:
        if not self._domain.is_defined():
            QMessageBox.warning(
                self,
                tr("wizard_solar_pv.domain_required_title"),
                tr("wizard_solar_pv.domain_required_msg"),
            )
            return False
        return True


# =====================================================================
# Step 2: Solar PV Configuration (Module Database + Parameters)
# =====================================================================


class SolarPVConfigStep(QWidget):
    """Configure PV module (from CEC database) and assessment parameters."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._modules: list[ModuleSpec] = []
        self._filtered_modules: list[ModuleSpec] = []
        self._selected_module: ModuleSpec | None = None

        layout = QVBoxLayout(self)

        # -- Module Selection --
        mod_group = QGroupBox(tr("wizard_solar_pv.group_module_sel"))
        mod_lay = QVBoxLayout(mod_group)

        # Filter bar row 1: Manufacturer + Technology
        filter_row1 = QHBoxLayout()

        filter_row1.addWidget(QLabel(tr("wizard_solar_pv.manufacturer")))
        self._combo_manufacturer = QComboBox()
        self._combo_manufacturer.addItem(tr("wizard_solar_pv.all_items"), "")
        self._combo_manufacturer.currentIndexChanged.connect(self._apply_filter)
        filter_row1.addWidget(self._combo_manufacturer)

        filter_row1.addWidget(QLabel(tr("wizard_solar_pv.technology")))
        self._combo_technology = QComboBox()
        # Item data is the technology name used by the CEC module database.
        self._combo_technology.addItem(tr("wizard_solar_pv.all_items"), "")
        for _tech in ("Mono-c-Si", "Multi-c-Si", "CdTe", "CIGS", "a-Si"):
            self._combo_technology.addItem(_tech, _tech)
        self._combo_technology.addItem(tr("wizard_solar_pv.tech_thin_film"), "Thin Film")
        self._combo_technology.currentIndexChanged.connect(self._apply_filter)
        filter_row1.addWidget(self._combo_technology)

        mod_lay.addLayout(filter_row1)

        # Filter bar row 2: Power range + Bifacial
        filter_row2 = QHBoxLayout()

        filter_row2.addWidget(QLabel(tr("wizard_solar_pv.min_power")))
        self._spin_min_power = QDoubleSpinBox()
        self._spin_min_power.setRange(0, 700)
        self._spin_min_power.setValue(0)
        self._spin_min_power.setSuffix(" W")
        self._spin_min_power.setDecimals(0)
        self._spin_min_power.valueChanged.connect(self._apply_filter)
        filter_row2.addWidget(self._spin_min_power)

        filter_row2.addWidget(QLabel(tr("wizard_solar_pv.max_power")))
        self._spin_max_power = QDoubleSpinBox()
        self._spin_max_power.setRange(0, 700)
        self._spin_max_power.setValue(700)
        self._spin_max_power.setSuffix(" W")
        self._spin_max_power.setDecimals(0)
        self._spin_max_power.valueChanged.connect(self._apply_filter)
        filter_row2.addWidget(self._spin_max_power)

        self._chk_bifacial = QCheckBox(tr("wizard_solar_pv.bifacial_only"))
        self._chk_bifacial.toggled.connect(self._apply_filter)
        filter_row2.addWidget(self._chk_bifacial)

        mod_lay.addLayout(filter_row2)

        # Module table
        self._mod_table = QTableWidget(0, 7)
        self._mod_table.setHorizontalHeaderLabels([
            tr("wizard_solar_pv.col_manufacturer"), tr("wizard_solar_pv.col_model"),
            tr("wizard_solar_pv.col_technology"), tr("wizard_solar_pv.col_stc"),
            tr("wizard_solar_pv.col_eff"), tr("wizard_solar_pv.col_area"),
            tr("wizard_solar_pv.col_bifacial"),
        ])
        header = self._mod_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(6, QHeaderView.ResizeMode.ResizeToContents)
        self._mod_table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows,
        )
        self._mod_table.setSelectionMode(
            QTableWidget.SelectionMode.SingleSelection,
        )
        self._mod_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers,
        )
        self._mod_table.currentCellChanged.connect(self._on_module_selected)
        mod_lay.addWidget(self._mod_table)

        # Module details panel
        self._details_label = QLabel(tr("wizard_solar_pv.select_module"))
        self._details_label.setWordWrap(True)
        self._details_label.setStyleSheet(
            "background-color: #2c2c2c; color: #e0e0e0; "
            "padding: 8px; border-radius: 4px;"
        )
        self._details_label.setMinimumHeight(80)
        mod_lay.addWidget(self._details_label)

        layout.addWidget(mod_group)

        # -- Orientation & Tracking --
        orient_group = QGroupBox(tr("wizard_solar_pv.group_orientation"))
        orient_form = QFormLayout(orient_group)

        self._combo_orient = QComboBox()
        self._combo_orient.addItems([
            tr("wizard_solar_pv.orient_latitude"),
            tr("wizard_solar_pv.orient_custom"),
        ])
        self._combo_orient.currentIndexChanged.connect(self._on_orient_changed)
        orient_form.addRow(tr("wizard_solar_pv.orientation"), self._combo_orient)

        self._spin_tilt = QDoubleSpinBox()
        self._spin_tilt.setRange(0, 90)
        self._spin_tilt.setValue(20)
        self._spin_tilt.setSuffix("\u00b0")
        self._spin_tilt.setEnabled(False)
        orient_form.addRow(tr("wizard_solar_pv.tilt"), self._spin_tilt)

        self._spin_azimuth = QDoubleSpinBox()
        self._spin_azimuth.setRange(0, 360)
        self._spin_azimuth.setValue(180)
        self._spin_azimuth.setSuffix("\u00b0")
        self._spin_azimuth.setEnabled(False)
        orient_form.addRow(tr("wizard_solar_pv.azimuth"), self._spin_azimuth)

        self._combo_tracking = QComboBox()
        self._combo_tracking.addItems([
            tr("wizard_solar_pv.tracking_none"),
            tr("wizard_solar_pv.tracking_h1"),
            tr("wizard_solar_pv.tracking_v1"),
            tr("wizard_solar_pv.tracking_dual"),
        ])
        self._combo_tracking.currentIndexChanged.connect(self._on_orient_changed)
        orient_form.addRow(tr("wizard_solar_pv.tracking"), self._combo_tracking)

        layout.addWidget(orient_group)

        # -- Analysis Parameters --
        analysis_group = QGroupBox(tr("wizard_solar_pv.group_analysis_params"))
        analysis_form = QFormLayout(analysis_group)

        self._spin_year = QSpinBox()
        self._spin_year.setRange(1979, 2023)
        self._spin_year.setValue(2022)
        analysis_form.addRow(tr("wizard_solar_pv.analysis_year"), self._spin_year)

        self._spin_grid_res = QDoubleSpinBox()
        self._spin_grid_res.setRange(0.05, 2.0)
        self._spin_grid_res.setValue(0.25)
        self._spin_grid_res.setDecimals(2)
        self._spin_grid_res.setSuffix(" \u00b0")
        analysis_form.addRow(tr("wizard_solar_pv.grid_res"), self._spin_grid_res)

        self._combo_install = QComboBox()
        self._combo_install.addItems([
            tr("wizard_solar_pv.install_ground"),
            tr("wizard_solar_pv.install_floating"),
        ])
        analysis_form.addRow(
            tr("wizard_solar_pv.installation_type"), self._combo_install
        )

        self._combo_data_source = QComboBox()
        for name in SOURCES:
            self._combo_data_source.addItem(source_label(name), name)
        self._combo_data_source.setToolTip(tr("weather_sources.tip"))
        analysis_form.addRow(tr("wizard_common.data_source"), self._combo_data_source)

        self._spin_workers = QSpinBox()
        self._spin_workers.setRange(0, 64)
        self._spin_workers.setValue(0)
        self._spin_workers.setSpecialValueText(tr("wizard_solar_pv.workers_auto"))
        self._spin_workers.setToolTip(tr("wizard_solar_pv.workers_tip"))
        analysis_form.addRow(tr("wizard_solar_pv.parallel_workers"), self._spin_workers)

        layout.addWidget(analysis_group)

        # -- Zone Criteria --
        zone_group = QGroupBox(tr("wizard_solar_pv.group_zone_criteria"))
        zone_form = QFormLayout(zone_group)

        self._spin_min_cf = QDoubleSpinBox()
        self._spin_min_cf.setRange(0.05, 0.80)
        self._spin_min_cf.setValue(0.15)
        self._spin_min_cf.setDecimals(2)
        self._spin_min_cf.setSingleStep(0.05)
        zone_form.addRow(tr("wizard_solar_pv.min_cf"), self._spin_min_cf)

        self._spin_buffer = QDoubleSpinBox()
        self._spin_buffer.setRange(1, 100)
        self._spin_buffer.setValue(5)
        self._spin_buffer.setDecimals(1)
        self._spin_buffer.setSuffix(" km")
        zone_form.addRow(tr("wizard_solar_pv.zone_buffer"), self._spin_buffer)

        self._spin_density = QDoubleSpinBox()
        self._spin_density.setRange(0.1, 200.0)
        self._spin_density.setDecimals(1)
        self._spin_density.setSuffix(" MW/km\u00b2")
        self._spin_density.setToolTip(tr("wizard_solar_pv.capacity_density_tip"))
        zone_form.addRow(tr("wizard_solar_pv.capacity_density"), self._spin_density)
        self._combo_install.currentIndexChanged.connect(self._default_density)
        self._default_density()

        layout.addWidget(zone_group)

        # Load module database (background thread)
        self._load_database()

    # ------------------------------------------------------------------
    # Database loading
    # ------------------------------------------------------------------

    def _load_database(self):
        """Load CEC module database on a background thread."""
        self._loader_thread = _ModuleLoaderThread(self)
        self._loader_thread.finished.connect(self._on_modules_loaded)
        self._loader_thread.error.connect(self._on_modules_error)
        self._loader_thread.start()

    def _on_modules_loaded(self, modules):
        """Populate table once module data arrives from background thread."""
        self._modules = modules
        self._populate_manufacturers()
        self._apply_filter()
        if self._mod_table.rowCount() > 0:
            self._mod_table.selectRow(0)

    def _on_modules_error(self, msg):
        """Handle module loading failure."""
        QMessageBox.warning(
            self,
            tr("wizard_solar_pv.module_db_title"),
            tr("wizard_solar_pv.module_db_msg", e=msg),
        )

    def _populate_manufacturers(self):
        """Populate manufacturer filter combo from loaded modules."""
        manufacturers = sorted(
            {m.manufacturer for m in self._modules if m.manufacturer},
        )
        current = self._combo_manufacturer.currentData()
        self._combo_manufacturer.blockSignals(True)
        self._combo_manufacturer.clear()
        self._combo_manufacturer.addItem(tr("wizard_solar_pv.all_items"), "")
        for m in manufacturers:
            self._combo_manufacturer.addItem(m, m)
        idx = self._combo_manufacturer.findData(current)
        if idx >= 0:
            self._combo_manufacturer.setCurrentIndex(idx)
        self._combo_manufacturer.blockSignals(False)

    # ------------------------------------------------------------------
    # Filtering
    # ------------------------------------------------------------------

    def _apply_filter(self):
        """Filter module table based on manufacturer, technology, power, bifacial."""
        mfr = self._combo_manufacturer.currentData() or ""
        tech = self._combo_technology.currentData() or ""
        min_w = self._spin_min_power.value()
        max_w = self._spin_max_power.value()
        bifacial_only = self._chk_bifacial.isChecked()

        self._filtered_modules = [
            m for m in self._modules
            if (not mfr or m.manufacturer == mfr)
            and (not tech or m.technology == tech)
            and min_w <= m.stc_power_w <= max_w
            and (not bifacial_only or m.bifacial)
        ]

        # Limit display to 500 for performance (21k modules is too many rows)
        display = self._filtered_modules[:500]

        self._mod_table.setRowCount(len(display))
        for row, m in enumerate(display):
            self._mod_table.setItem(row, 0, QTableWidgetItem(m.manufacturer))
            self._mod_table.setItem(row, 1, QTableWidgetItem(m.name))
            self._mod_table.setItem(row, 2, QTableWidgetItem(m.technology))
            self._mod_table.setItem(
                row, 3, QTableWidgetItem(f"{m.stc_power_w:.0f}"),
            )
            self._mod_table.setItem(
                row, 4, QTableWidgetItem(f"{m.efficiency*100:.1f}"),
            )
            self._mod_table.setItem(
                row, 5,
                QTableWidgetItem(
                    f"{m.area_m2:.2f}" if m.area_m2 > 0 else "\u2014"
                ),
            )
            self._mod_table.setItem(
                row, 6, QTableWidgetItem("\u2713" if m.bifacial else ""),
            )

        # Show count info
        total = len(self._filtered_modules)
        shown = len(display)
        if total > shown:
            self._details_label.setText(
                tr("wizard_solar_pv.showing_modules", shown=shown, total=total)
            )
        elif display:
            self._mod_table.selectRow(0)

    # ------------------------------------------------------------------
    # Selection
    # ------------------------------------------------------------------

    def _on_module_selected(
        self, row: int, _col: int, _prev_row: int, _prev_col: int
    ):
        if row < 0 or row >= len(self._filtered_modules):
            self._selected_module = None
            self._details_label.setText(tr("wizard_solar_pv.select_module_short"))
            return

        m = self._filtered_modules[row]
        self._selected_module = m

        # Build details text
        lines = [
            f"<b>{m.manufacturer} {m.name}</b>",
            (tr("wizard_solar_pv.detail_rated_stc_ptc",
                stc=f"{m.stc_power_w:.0f}", ptc=f"{m.ptc_power_w:.0f}")
             if m.ptc_power_w > 0 else
             tr("wizard_solar_pv.detail_rated_stc", stc=f"{m.stc_power_w:.0f}")),
            tr("wizard_solar_pv.detail_tech_bifacial" if m.bifacial
               else "wizard_solar_pv.detail_tech_monofacial", tech=m.technology),
        ]

        if m.area_m2 > 0:
            lines.append(tr(
                "wizard_solar_pv.detail_area_eff",
                area=f"{m.area_m2:.2f}", eff=f"{m.efficiency*100:.1f}",
            ))

        if m.length_m > 0 and m.width_m > 0:
            lines.append(tr(
                "wizard_solar_pv.detail_dimensions",
                length=f"{m.length_m:.2f}", width=f"{m.width_m:.2f}", cells=m.n_cells,
            ))

        lines.append("")
        lines.append(tr("wizard_solar_pv.detail_electrical"))
        lines.append(
            f"  Voc: {m.v_oc:.1f} V | Vmp: {m.v_mp:.1f} V"
        )
        lines.append(
            f"  Isc: {m.i_sc:.2f} A | Imp: {m.i_mp:.2f} A"
        )

        lines.append("")
        lines.append(tr("wizard_solar_pv.detail_temp_coeffs"))
        lines.append(tr(
            "wizard_solar_pv.detail_temp_power",
            gamma=f"{m.gamma_pmax:.2f}", noct=f"{m.t_noct:.0f}",
        ))

        self._details_label.setText("<br>".join(lines))

    # ------------------------------------------------------------------
    # Orientation
    # ------------------------------------------------------------------

    def _on_orient_changed(self, _index: int = 0):
        """Tilt and azimuth can be edited where the tracking mode uses them."""
        custom = self._combo_orient.currentIndex() == 1
        tracking = _TRACKING_BY_INDEX[self._combo_tracking.currentIndex()]
        self._spin_tilt.setEnabled(custom and uses_tilt(tracking))
        self._spin_azimuth.setEnabled(custom and uses_azimuth(tracking))

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def _installation(self) -> str:
        return ("ground", "floating")[self._combo_install.currentIndex()]

    def _default_density(self):
        """The capacity density usual for the installation chosen."""
        self._spin_density.setValue(CAPACITY_DENSITY[self._installation()])

    def get_config(self) -> SolarPVConfig:
        m = self._selected_module

        return SolarPVConfig(
            module_key=m.key if m else "",
            module_efficiency=m.efficiency if m else 0.20,
            module_gamma_pmax=m.gamma_pmax if m else -0.40,
            module_stc_w=m.stc_power_w if m else 400.0,
            module_t_noct=m.t_noct if m else 45.0,
            orientation="latitude_optimal" if self._combo_orient.currentIndex() == 0 else "custom",
            tilt=self._spin_tilt.value(),
            azimuth=self._spin_azimuth.value(),
            tracking=_TRACKING_BY_INDEX[self._combo_tracking.currentIndex()],
            installation=self._installation(),
            year=self._spin_year.value(),
            grid_resolution=self._spin_grid_res.value(),
            min_capacity_factor=self._spin_min_cf.value(),
            zone_buffer_km=self._spin_buffer.value(),
            module_capacity_kw=m.stc_power_w / 1000.0 if m else 0.4,
            data_source=self._combo_data_source.currentData(),
            parallel_workers=self._spin_workers.value(),
            capacity_density=self._spin_density.value(),
        )

    def get_module_spec(self) -> ModuleSpec | None:
        """Return the currently selected module spec."""
        return self._selected_module

    def is_valid(self) -> bool:
        if self._selected_module is None:
            QMessageBox.warning(
                self,
                tr("wizard_solar_pv.module_required_title"),
                tr("wizard_solar_pv.module_required_msg"),
            )
            return False
        return True


# =====================================================================
# Step 3: MCDA Criteria Configuration
# =====================================================================

# (criterion, translation key of its label, direction, default weight)
_CRITERIA_DEFS = [
    ("capacity_factor", "wizard_solar_pv.crit_capacity_factor", "maximize", 0.40),
    ("slope", "wizard_solar_pv.crit_slope", "minimize", 0.20),
    ("elevation", "wizard_solar_pv.crit_elevation", "minimize", 0.05),
    ("lulc_score", "wizard_solar_pv.crit_lulc", "maximize", 0.20),
    ("dist_grid_km", "wizard_solar_pv.crit_dist_grid", "minimize", 0.15),
]

# ESA WorldCover class code -> translation key of its name
_LULC_CLASS_NAMES = {
    10: "wizard_solar_pv.lulc_tree_cover",
    20: "wizard_solar_pv.lulc_shrubland",
    30: "wizard_solar_pv.lulc_grassland",
    40: "wizard_solar_pv.lulc_cropland",
    50: "wizard_solar_pv.lulc_built_up",
    60: "wizard_solar_pv.lulc_bare",
    70: "wizard_solar_pv.lulc_snow_ice",
    80: "wizard_solar_pv.lulc_water",
    90: "wizard_solar_pv.lulc_wetland",
    95: "wizard_solar_pv.lulc_mangroves",
}


class SolarPVCriteriaStep(QWidget):
    """Configure MCDA criteria and weighting method for solar PV."""

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)

        layout.addWidget(
            QLabel(tr("wizard_solar_pv.criteria_desc"))
        )

        # Weighting method
        method_group = QGroupBox(tr("wizard_solar_pv.group_weighting"))
        method_form = QFormLayout(method_group)

        self._combo_method = QComboBox()
        self._combo_method.addItems([
            tr("wizard_solar_pv.method_manual"),
            tr("wizard_solar_pv.method_entropy"),
            tr("wizard_solar_pv.method_pca"),
        ])
        self._combo_method.currentIndexChanged.connect(self._on_method_changed)
        method_form.addRow(
            tr("wizard_solar_pv.weighting_method"), self._combo_method
        )

        self._method_info = QLabel(tr("wizard_solar_pv.method_manual_desc"))
        self._method_info.setWordWrap(True)
        self._method_info.setStyleSheet("color: #888; font-style: italic;")
        method_form.addRow(self._method_info)

        layout.addWidget(method_group)

        # Criteria table
        criteria_group = QGroupBox(tr("wizard_solar_pv.group_criteria"))
        criteria_lay = QVBoxLayout(criteria_group)

        self._criteria_table = QTableWidget(len(_CRITERIA_DEFS), 4)
        self._criteria_table.setHorizontalHeaderLabels([
            tr("wizard_solar_pv.col_enabled"), tr("wizard_solar_pv.col_criterion"),
            tr("wizard_solar_pv.col_direction"), tr("wizard_solar_pv.col_weight"),
        ])
        crit_header = self._criteria_table.horizontalHeader()
        crit_header.setSectionResizeMode(
            0, QHeaderView.ResizeMode.ResizeToContents
        )
        crit_header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        crit_header.setSectionResizeMode(
            2, QHeaderView.ResizeMode.ResizeToContents
        )
        crit_header.setSectionResizeMode(
            3, QHeaderView.ResizeMode.ResizeToContents
        )

        for row, (key, label, direction, default_weight) in enumerate(
            _CRITERIA_DEFS
        ):
            chk = QCheckBox()
            chk.setChecked(True)
            self._criteria_table.setCellWidget(row, 0, chk)

            item = QTableWidgetItem(tr(label))
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self._criteria_table.setItem(row, 1, item)

            item_dir = QTableWidgetItem(tr(f"wizard_solar_pv.dir_{direction}"))
            item_dir.setFlags(item_dir.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self._criteria_table.setItem(row, 2, item_dir)

            weight_spin = QDoubleSpinBox()
            weight_spin.setRange(0.0, 1.0)
            weight_spin.setDecimals(2)
            weight_spin.setSingleStep(0.05)
            weight_spin.setValue(default_weight)
            self._criteria_table.setCellWidget(row, 3, weight_spin)

        criteria_lay.addWidget(self._criteria_table)
        layout.addWidget(criteria_group)

        # LULC scoring table (collapsible)
        self._lulc_check = QCheckBox(tr("wizard_solar_pv.customize_lulc"))
        self._lulc_check.toggled.connect(self._toggle_lulc)
        layout.addWidget(self._lulc_check)

        self._lulc_group = QGroupBox(tr("wizard_solar_pv.group_lulc_scores"))
        lulc_lay = QVBoxLayout(self._lulc_group)

        self._lulc_table = QTableWidget(len(_LULC_CLASS_NAMES), 3)
        self._lulc_table.setHorizontalHeaderLabels([
            tr("wizard_solar_pv.col_code"), tr("wizard_solar_pv.col_land_cover"),
            tr("wizard_solar_pv.col_suitability"),
        ])
        lulc_header = self._lulc_table.horizontalHeader()
        lulc_header.setSectionResizeMode(
            0, QHeaderView.ResizeMode.ResizeToContents
        )
        lulc_header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        lulc_header.setSectionResizeMode(
            2, QHeaderView.ResizeMode.ResizeToContents
        )

        for row, (code, name) in enumerate(_LULC_CLASS_NAMES.items()):
            code_item = QTableWidgetItem(str(code))
            code_item.setFlags(code_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self._lulc_table.setItem(row, 0, code_item)

            name_item = QTableWidgetItem(tr(name))
            name_item.setFlags(name_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self._lulc_table.setItem(row, 1, name_item)

            score_spin = QDoubleSpinBox()
            score_spin.setRange(0.0, 1.0)
            score_spin.setDecimals(2)
            score_spin.setSingleStep(0.1)
            score_spin.setValue(DEFAULT_LULC_SCORES.get(code, 0.5))
            self._lulc_table.setCellWidget(row, 2, score_spin)

        lulc_lay.addWidget(self._lulc_table)
        self._lulc_group.setVisible(False)
        layout.addWidget(self._lulc_group)

        layout.addStretch()

    def _on_method_changed(self, index: int):
        descriptions = [
            tr("wizard_solar_pv.method_manual_desc"),
            tr("wizard_solar_pv.method_entropy_desc"),
            tr("wizard_solar_pv.method_pca_desc"),
        ]
        self._method_info.setText(descriptions[index])

        is_manual = (index == 0)
        for row in range(self._criteria_table.rowCount()):
            spin = self._criteria_table.cellWidget(row, 3)
            if isinstance(spin, QDoubleSpinBox):
                spin.setEnabled(is_manual)

    def _toggle_lulc(self, checked: bool):
        self._lulc_group.setVisible(checked)

    def get_config(self) -> MCDAConfig:
        method_map = {0: "manual", 1: "entropy", 2: "pca"}
        method = method_map.get(self._combo_method.currentIndex(), "manual")

        criteria: dict[str, CriterionConfig] = {}
        for row, (key, _, direction, _) in enumerate(_CRITERIA_DEFS):
            chk = self._criteria_table.cellWidget(row, 0)
            spin = self._criteria_table.cellWidget(row, 3)
            criteria[key] = CriterionConfig(
                enabled=chk.isChecked() if isinstance(chk, QCheckBox) else True,
                weight=spin.value() if isinstance(spin, QDoubleSpinBox) else 0.2,
                direction=direction,
            )

        lulc_scores = dict(DEFAULT_LULC_SCORES)
        if self._lulc_check.isChecked():
            codes = list(_LULC_CLASS_NAMES.keys())
            for row, code in enumerate(codes):
                spin = self._lulc_table.cellWidget(row, 2)
                if isinstance(spin, QDoubleSpinBox):
                    lulc_scores[code] = spin.value()

        return MCDAConfig(
            method=method,
            criteria=criteria,
            lulc_scores=lulc_scores,
        )

    def is_valid(self) -> bool:
        any_enabled = False
        for row in range(self._criteria_table.rowCount()):
            chk = self._criteria_table.cellWidget(row, 0)
            if isinstance(chk, QCheckBox) and chk.isChecked():
                any_enabled = True
                break
        if not any_enabled:
            QMessageBox.warning(
                self,
                tr("wizard_solar_pv.no_criteria_title"),
                tr("wizard_solar_pv.no_criteria_msg"),
            )
            return False
        return True


# =====================================================================
# Step 4: Analysis
# =====================================================================


class SolarPVAnalysisStep(QWidget):
    """Run solar PV resource assessment in background."""

    analysisFinished = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._analyzer = None
        self._summary = None

        layout = QVBoxLayout(self)

        # Input summary
        self._summary_label = QLabel(tr("wizard_solar_pv.config_summary"))
        self._summary_label.setWordWrap(True)
        layout.addWidget(self._summary_label)

        # Run button
        btn_row = QHBoxLayout()
        self._btn_run = QPushButton(tr("wizard_solar_pv.run_analysis"))
        self._btn_run.clicked.connect(self._run_analysis)
        self._btn_run.setEnabled(False)
        btn_row.addWidget(self._btn_run)

        self._btn_cancel = QPushButton(tr("wizard_solar_pv.cancel_analysis"))
        self._btn_cancel.clicked.connect(self._cancel_analysis)
        self._btn_cancel.setEnabled(False)
        btn_row.addWidget(self._btn_cancel)

        layout.addLayout(btn_row)

        # Progress
        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        layout.addWidget(self._progress)

        # Log
        self._log = QTextEdit()
        self._log.setReadOnly(True)
        self._log.setMaximumHeight(200)
        layout.addWidget(self._log)

        layout.addStretch()

    def set_inputs(
        self,
        bounds: tuple[float, float, float, float],
        solar_config: SolarPVConfig,
        mcda_config: MCDAConfig,
        transmission_lines: list | None = None,
        polygon: list | None = None,
    ):
        self._bounds = bounds
        self._solar_config = solar_config
        self._mcda_config = mcda_config
        self._transmission_lines = transmission_lines or []
        self._polygon = polygon or []

        s, w, n, e = bounds
        enabled_criteria = [
            name for name, c in mcda_config.criteria.items() if c.enabled
        ]

        if solar_config.orientation == "custom":
            orient_desc = tr(
                "wizard_solar_pv.orient_custom_desc",
                tilt=solar_config.tilt, azimuth=solar_config.azimuth,
            )
        elif solar_config.orientation == "latitude_optimal":
            orient_desc = tr("wizard_solar_pv.orient_latitude")
        else:
            orient_desc = solar_config.orientation

        tracking_labels = {
            "none": tr("wizard_solar_pv.tracking_none"),
            "horizontal": tr("wizard_solar_pv.tracking_h1"),
            "vertical": tr("wizard_solar_pv.tracking_v1"),
            "dual": tr("wizard_solar_pv.tracking_dual"),
        }
        install_labels = {
            "ground": tr("wizard_solar_pv.install_ground"),
            "floating": tr("wizard_solar_pv.install_floating"),
        }
        method_labels = {
            "manual": tr("wizard_solar_pv.method_manual"),
            "entropy": tr("wizard_solar_pv.method_entropy"),
            "pca": tr("wizard_solar_pv.method_pca"),
        }
        module_name = (
            solar_config.module_key.split("__")[-1].replace("_", " ")
            if solar_config.module_key else tr("wizard_solar_pv.not_available")
        )
        self._summary_label.setText(tr(
            "wizard_solar_pv.run_summary",
            south=f"{s:.4f}", west=f"{w:.4f}", north=f"{n:.4f}", east=f"{e:.4f}",
            module=module_name,
            eff=f"{solar_config.module_efficiency*100:.1f}",
            orientation=orient_desc,
            tracking=tracking_labels.get(solar_config.tracking, solar_config.tracking),
            year=solar_config.year, grid=solar_config.grid_resolution,
            type=install_labels.get(solar_config.installation, solar_config.installation),
            source=source_label(solar_config.data_source),
            method=method_labels.get(mcda_config.method, mcda_config.method),
            criteria=", ".join(enabled_criteria),
        ))
        self._btn_run.setEnabled(True)
        self._summary = None

    def set_input_provider(self, fn):
        """Provide a callable returning the set_inputs() args tuple.

        When the analysis shares a step with its input siblings (consolidated
        two-column layout), the provider is invoked at Run time so the analysis
        always uses the live sibling values instead of a stale push.
        """
        self._input_provider = fn

    def _run_analysis(self):
        provider = getattr(self, "_input_provider", None)
        if provider is not None:
            args = provider()
            if not args or args[0] is None:
                QMessageBox.warning(
                    self,
                    tr("wizard_solar_pv.domain_required_title"),
                    tr("wizard_solar_pv.domain_required_msg"),
                )
                return
            self.set_inputs(*args)
        # Only the Copernicus source needs CDS API credentials
        if self._solar_config.data_source == "era5_atlite":
            from pathlib import Path as _Path
            cdsapirc = _Path.home() / ".cdsapirc"
            if not cdsapirc.exists():
                QMessageBox.critical(
                    self,
                    tr("wizard_solar_pv.cds_api_title"),
                    tr("wizard_solar_pv.cds_api_msg"),
                )
                return

        from esfex.visualization.workflows._qt_adapters import QtSolarPVAnalyzer

        self._btn_run.setEnabled(False)
        self._btn_cancel.setEnabled(True)
        self._progress.setValue(0)
        self._log.clear()

        self._analyzer = QtSolarPVAnalyzer(
            self._bounds,
            self._solar_config,
            self._mcda_config,
            self._transmission_lines,
            polygon=getattr(self, "_polygon", None),
        )
        self._analyzer.progress.connect(self._on_progress)
        self._analyzer.finished.connect(self._on_finished)
        self._analyzer.error.connect(self._on_error)
        self._analyzer.start()

    def _cancel_analysis(self):
        if self._analyzer:
            self._analyzer.cancel()
        self._btn_run.setEnabled(True)
        self._btn_cancel.setEnabled(False)
        self._log.append(tr("wizard_solar_pv.analysis_cancelled"))

    def _on_progress(self, pct: int, msg: str):
        self._progress.setValue(pct)
        self._log.append(msg)

    def _on_finished(self, summary):
        self._summary = summary
        self._progress.setValue(100)
        self._btn_cancel.setEnabled(False)
        self._log.append(tr(
            "wizard_solar_pv.analysis_complete",
            total=summary.total_cells, feasible=summary.feasible_cells,
            cf_min=f"{summary.cf_min:.3f}", cf_max=f"{summary.cf_max:.3f}",
            ghi=f"{summary.ghi_avg:.0f}",
            mcda_min=f"{summary.mcda_score_min:.3f}",
            mcda_max=f"{summary.mcda_score_max:.3f}",
        ))
        if summary.computed_weights:
            self._log.append(tr("wizard_solar_pv.computed_weights"))
            for name, w in summary.computed_weights.items():
                self._log.append(f"  {name}: {w:.3f}")
        self.analysisFinished.emit()

    def _on_error(self, msg: str):
        self._progress.setValue(0)
        self._btn_run.setEnabled(True)
        self._btn_cancel.setEnabled(False)
        self._log.append(tr("wizard_solar_pv.analysis_error", msg=msg))
        QMessageBox.critical(
            self, tr("wizard_solar_pv.analysis_error_title"), msg
        )

    def get_summary(self):
        return self._summary

    def is_valid(self) -> bool:
        return self._summary is not None


# =====================================================================
# Step 5: Results & Development Zones
# =====================================================================


class SolarPVResultsStep(QWidget):
    """Display solar PV assessment results and generate development zones."""

    def __init__(self, map_widget, model=None, parent=None):
        super().__init__(parent)
        self._map_widget = map_widget
        self._model = model
        self._summary = None
        self._solar_config = None
        self._zones_gdf = None

        layout = QVBoxLayout(self)

        # Summary stats
        stats_group = QGroupBox(tr("wizard_solar_pv.group_summary"))
        stats_form = QFormLayout(stats_group)

        self._lbl_total = QLabel("\u2014")
        self._lbl_feasible = QLabel("\u2014")
        self._lbl_cf_min = QLabel("\u2014")
        self._lbl_cf_avg = QLabel("\u2014")
        self._lbl_cf_max = QLabel("\u2014")
        self._lbl_ghi = QLabel("\u2014")
        self._lbl_mcda_range = QLabel("\u2014")
        self._lbl_capacity = QLabel("\u2014")

        stats_form.addRow(tr("wizard_solar_pv.total_cells"), self._lbl_total)
        stats_form.addRow(
            tr("wizard_solar_pv.feasible_cells"), self._lbl_feasible
        )
        stats_form.addRow(tr("wizard_solar_pv.min_cf"), self._lbl_cf_min)
        stats_form.addRow(tr("wizard_solar_pv.avg_cf"), self._lbl_cf_avg)
        stats_form.addRow(tr("wizard_solar_pv.max_cf"), self._lbl_cf_max)
        stats_form.addRow(tr("wizard_solar_pv.avg_ghi"), self._lbl_ghi)
        stats_form.addRow(
            tr("wizard_solar_pv.mcda_range"), self._lbl_mcda_range
        )
        stats_form.addRow(
            tr("wizard_solar_pv.total_installable"), self._lbl_capacity
        )

        layout.addWidget(stats_group)

        # Computed weights
        self._weights_group = QGroupBox(tr("wizard_solar_pv.group_weights"))
        self._weights_lay = QVBoxLayout(self._weights_group)
        self._weights_label = QLabel("")
        self._weights_label.setWordWrap(True)
        self._weights_lay.addWidget(self._weights_label)
        self._weights_group.setVisible(False)
        layout.addWidget(self._weights_group)

        # Map actions
        map_group = QGroupBox(tr("wizard_solar_pv.group_map_viz"))
        map_lay = QHBoxLayout(map_group)

        self._btn_show_results = QPushButton(
            tr("wizard_solar_pv.show_results")
        )
        self._btn_show_results.clicked.connect(self._show_results_on_map)
        self._btn_show_results.setEnabled(False)
        map_lay.addWidget(self._btn_show_results)

        self._btn_clear_results = QPushButton(
            tr("wizard_solar_pv.clear_results")
        )
        self._btn_clear_results.clicked.connect(self._clear_results)
        self._btn_clear_results.setEnabled(False)
        map_lay.addWidget(self._btn_clear_results)

        layout.addWidget(map_group)

        # Development zones
        zones_group = QGroupBox(tr("wizard_solar_pv.group_dev_zones"))
        zones_lay = QVBoxLayout(zones_group)

        self._btn_gen_zones = QPushButton(tr("wizard_solar_pv.gen_zones"))
        self._btn_gen_zones.clicked.connect(self._generate_zones)
        self._btn_gen_zones.setEnabled(False)
        zones_lay.addWidget(self._btn_gen_zones)

        self._zones_info = QTextEdit()
        self._zones_info.setReadOnly(True)
        self._zones_info.setMaximumHeight(120)
        zones_lay.addWidget(self._zones_info)

        layout.addWidget(zones_group)

        # Export
        export_group = QGroupBox(tr("wizard_solar_pv.group_export"))
        export_lay = QHBoxLayout(export_group)

        self._btn_export_csv = QPushButton(
            tr("wizard_solar_pv.export_results_csv")
        )
        self._btn_export_csv.clicked.connect(self._export_csv)
        self._btn_export_csv.setEnabled(False)
        export_lay.addWidget(self._btn_export_csv)

        self._btn_export_zones = QPushButton(
            tr("wizard_solar_pv.export_zones_geojson")
        )
        self._btn_export_zones.clicked.connect(self._export_zones_geojson)
        self._btn_export_zones.setEnabled(False)
        export_lay.addWidget(self._btn_export_zones)

        layout.addWidget(export_group)

        layout.addStretch()

    def set_results(self, summary, solar_config: SolarPVConfig):
        self._summary = summary
        self._solar_config = solar_config

        self._lbl_total.setText(str(summary.total_cells))
        self._lbl_feasible.setText(str(summary.feasible_cells))

        if summary.total_cells > 0:
            self._lbl_cf_min.setText(
                f"{summary.cf_min:.3f} ({summary.cf_min*100:.1f}%)"
            )
            self._lbl_cf_avg.setText(
                f"{summary.cf_avg:.3f} ({summary.cf_avg*100:.1f}%)"
            )
            self._lbl_cf_max.setText(
                f"{summary.cf_max:.3f} ({summary.cf_max*100:.1f}%)"
            )
            self._lbl_ghi.setText(
                tr("wizard_solar_pv.ghi_value", v=f"{summary.ghi_avg:.0f}")
            )
            self._lbl_mcda_range.setText(
                f"{summary.mcda_score_min:.3f} \u2013 "
                f"{summary.mcda_score_max:.3f}"
            )
            self._lbl_capacity.setText(
                f"{summary.total_capacity_mw:.1f} MW"
            )
        else:
            for lbl in (
                self._lbl_cf_min, self._lbl_cf_avg, self._lbl_cf_max,
                self._lbl_ghi, self._lbl_mcda_range, self._lbl_capacity,
            ):
                lbl.setText(tr("wizard_solar_pv.not_available"))

        # Show computed weights
        if summary.computed_weights:
            lines = []
            for name, w in summary.computed_weights.items():
                bar = "\u2588" * int(w * 20)
                lines.append(f"<b>{name}:</b> {w:.3f} {bar}")
            self._weights_label.setText("<br>".join(lines))
            self._weights_group.setVisible(True)

        self._btn_show_results.setEnabled(
            summary.results_gdf is not None
        )
        self._btn_clear_results.setEnabled(True)
        self._btn_gen_zones.setEnabled(summary.feasible_cells > 0)
        self._btn_gen_zones.setText(
            tr("wizard_solar_pv.gen_zones")
        )
        self._btn_export_csv.setEnabled(
            summary.results_gdf is not None
        )

    def _show_results_on_map(self):
        if self._summary is None or self._summary.results_gdf is None:
            return
        gdf = self._summary.results_gdf.copy()
        geojson_str = gdf.to_json()
        self._map_widget.show_solar_pv_results(geojson_str)

    def _clear_results(self):
        self._map_widget.clear_solar_pv_results()
        self._map_widget.clear_solar_pv_dev_zones()
        self._map_widget.clear_solar_pv_domain()

    def _generate_zones(self):
        if self._summary is None or self._summary.results_gdf is None:
            return
        if self._solar_config is None:
            return

        from solarex.regional.zones import (
            generate_development_zones as generate_solar_pv_development_zones,
        )

        gdf = self._summary.results_gdf
        feasible = gdf[
            gdf["capacity_factor"] >= self._solar_config.min_capacity_factor
        ]
        if feasible.empty:
            self._zones_info.setText(tr("wizard_solar_pv.no_feasible_msg"))
            return

        min_mcda = float(feasible["mcda_score"].quantile(0.5))

        self._zones_gdf = generate_solar_pv_development_zones(
            self._summary.results_gdf,
            min_cf=self._solar_config.min_capacity_factor,
            min_mcda_score=min_mcda,
            buffer_km=self._solar_config.zone_buffer_km,
            grid_resolution_deg=self._solar_config.grid_resolution,
            installation_type=self._solar_config.installation,
            capacity_density=self._solar_config.capacity_density,
        )

        if self._zones_gdf.empty:
            self._zones_info.setText(tr("wizard_solar_pv.no_zones_msg"))
            self._btn_export_zones.setEnabled(False)
            return

        # Display zone info
        lines = [tr("wizard_solar_pv.zones_generated", n=len(self._zones_gdf))]
        for _, zone in self._zones_gdf.iterrows():
            lines.append(tr(
                "wizard_solar_pv.zone_detail",
                id=zone["zone_id"], area=f"{zone['area_km2']:.1f}",
                suitable=f"{zone['suitable_km2']:.1f}",
                sites=zone["num_sites"], cf=f"{zone['avg_cf']:.3f}",
                mcda=f"{zone['avg_mcda']:.3f}",
                capacity=f"{zone['total_capacity_mw']:.1f}",
            ))
        self._zones_info.setText("\n".join(lines))

        self._btn_export_zones.setEnabled(True)

        # Auto-show on map and add to system
        self._show_zones_on_map()
        if self._model is not None:
            self._add_zones_to_system()

    def _show_zones_on_map(self):
        if self._zones_gdf is None or self._zones_gdf.empty:
            return
        geojson_str = self._zones_gdf.to_json()
        self._map_widget.show_solar_pv_dev_zones(geojson_str)

    def _add_zones_to_system(self):
        """Convert generated zones into GuiDevelopmentZone elements."""
        if (
            self._zones_gdf is None
            or self._zones_gdf.empty
            or self._model is None
        ):
            return

        from esfex.visualization.data.gui_model import GeoPoint

        node_idx = (
            self._model.state.nodes[0].index
            if self._model.state.nodes
            else 0
        )

        added = 0
        for _, row in self._zones_gdf.iterrows():
            geom = row.geometry
            if geom.geom_type == "Polygon":
                coords = list(geom.exterior.coords)
            elif geom.geom_type == "MultiPolygon":
                largest = max(geom.geoms, key=lambda g: g.area)
                coords = list(largest.exterior.coords)
            else:
                continue

            polygon = [GeoPoint(lat=c[1], lng=c[0]) for c in coords]
            zone_id = row.get("zone_id", f"solar_pv_zone_{added}")
            cap_mw = row.get("total_capacity_mw", None)

            try:
                self._model.add_zone(
                    name=zone_id,
                    technology="Solar",
                    polygon=polygon,
                    max_capacity_mw=cap_mw if cap_mw else None,
                    node=node_idx,
                )
                added += 1
            except Exception as exc:
                self._zones_info.append(
                    tr("wizard_solar_pv.zone_add_error", zone=zone_id, e=exc)
                )

        # Clear temporary overlay since real zones are now in the model
        self._map_widget.clear_solar_pv_dev_zones()

        if added > 0:
            self._zones_info.append(tr("wizard_solar_pv.zones_added", n=added))
            self._btn_gen_zones.setEnabled(False)
            self._btn_gen_zones.setText(
                tr("wizard_solar_pv.zones_added_short", n=added))

    def _export_csv(self):
        if self._summary is None or self._summary.results_gdf is None:
            return
        path, _ = QFileDialog.getSaveFileName(
            self,
            tr("wizard_solar_pv.export_solar_title"),
            "solar_pv_results.csv",
            tr("wizard_solar_pv.csv_files_filter"),
        )
        if path:
            df = self._summary.results_gdf.drop(
                columns=["geometry"]
            ).copy()
            df.to_csv(path, index=False)
            QMessageBox.information(
                self, tr("wizard_solar_pv.export_title"),
                tr("wizard_solar_pv.export_msg", path=path),
            )

    def _export_zones_geojson(self):
        if self._zones_gdf is None or self._zones_gdf.empty:
            return
        path, _ = QFileDialog.getSaveFileName(
            self,
            tr("wizard_solar_pv.export_dev_zones_title"),
            "solar_pv_dev_zones.geojson",
            tr("wizard_solar_pv.geojson_files_filter"),
        )
        if path:
            self._zones_gdf.to_file(path, driver="GeoJSON")
            QMessageBox.information(
                self, tr("wizard_solar_pv.export_title"),
                tr("wizard_solar_pv.export_zones_msg", path=path),
            )

    def is_valid(self) -> bool:
        return self._summary is not None
