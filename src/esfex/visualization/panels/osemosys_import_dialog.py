"""The window of File > Import from Another Tool, OSeMOSYS model.

It shows what the model holds and puts every friction point between
OSeMOSYS and ESFEX in front of the user as a choice, filled with the
starting options of :func:`esfex.io.osemosys_import.inspect_osemosys`;
the user's choices become an
:class:`~esfex.io.osemosys_import.OsemosysImportOptions`
(:meth:`OsemosysImportDialog.options`). "Preview" translates without
writing and shows the report; "Import" accepts the dialog.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from esfex.io.osemosys_import import (
    CURRENCY_UNITS,
    EMISSION_UNITS,
    ENERGY_UNITS,
    OsemosysImportOptions,
)
from esfex.visualization.i18n import tr
from esfex.visualization.panels.pypsa_import_dialog import _combo, _ispin, _spin
from esfex.visualization.panels.pypsa_import_dialog import report_text as _report_text

_T = "osemosys_import."
UNIT_TYPES = ("Renewable", "Non-renewable")


def report_text(report) -> str:
    """The report of an import as plain text (the preview and Details)."""
    text = _report_text(report)
    if report.run:
        text += "\n\n" + tr(_T + "run_hint", command=report.run)
    return text


def _readonly(text: str) -> QTableWidgetItem:
    item = QTableWidgetItem(text)
    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
    return item


def _table(rows: int, headers: list[str]) -> QTableWidget:
    t = QTableWidget(rows, len(headers))
    t.setHorizontalHeaderLabels(headers)
    t.verticalHeader().setVisible(False)
    t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    return t


class OsemosysImportDialog(QDialog):
    """Options of an OSeMOSYS import."""

    preview_requested = Signal()

    def __init__(self, inspection: dict, source: str, dest: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr(_T + "title"))
        self.resize(880, 720)
        self._ins = inspection
        self._source = source
        opt = OsemosysImportOptions.from_dict(inspection.get("options") or {})
        self._opt0 = opt

        root = QVBoxLayout(self)
        summary = QLabel(self._summary())
        summary.setWordWrap(True)
        summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        root.addWidget(summary)

        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)
        self.tabs.addTab(self._model_tab(opt), tr(_T + "tab_model"))
        self.tabs.addTab(self._time_tab(opt), tr(_T + "tab_time"))
        self.tabs.addTab(self._network_tab(opt), tr(_T + "tab_network"))
        self.tabs.addTab(self._units_tab(opt), tr(_T + "tab_units"))
        self.tabs.addTab(self._costs_tab(opt), tr(_T + "tab_costs"))
        self.tabs.addTab(self._storage_tab(opt), tr(_T + "tab_storage"))
        self.tabs.addTab(self._policies_tab(opt), tr(_T + "tab_policies"))
        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setPlaceholderText(tr(_T + "preview_empty"))
        self._preview_index = self.tabs.addTab(self.preview, tr(_T + "tab_preview"))

        form = QFormLayout()
        self.system = QLineEdit(Path(source).stem)
        self.system.setToolTip(tr(_T + "system_tip"))
        form.addRow(tr(_T + "system"), self.system)
        row = QHBoxLayout()
        self.dest = QLineEdit(dest)
        browse = QPushButton(tr(_T + "browse"))
        browse.clicked.connect(self._browse)
        row.addWidget(self.dest, 1)
        row.addWidget(browse)
        form.addRow(tr(_T + "dest"), row)
        root.addLayout(form)
        self._on_regions()

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.preview_button = QPushButton(tr(_T + "preview"))
        self.preview_button.clicked.connect(self._on_preview)
        self.import_button = QPushButton(tr(_T + "import"))
        self.import_button.setDefault(True)
        self.import_button.clicked.connect(self._on_import)
        cancel = QPushButton(tr(_T + "cancel"))
        cancel.clicked.connect(self.reject)
        for b in (self.preview_button, self.import_button, cancel):
            buttons.addWidget(b)
        root.addLayout(buttons)

    # -- summary -------------------------------------------------------

    def _summary(self) -> str:
        ins = self._ins
        years = ins.get("years") or ["?", "?"]
        text = tr(_T + "summary", name=Path(self._source).name,
                  regions=len(ins.get("regions") or []), first=years[0], last=years[1],
                  timeslices=ins.get("timeslices", 0),
                  structure=tr(_T + f"structure_{ins.get('time_structure') or 'blocks'}"),
                  nodes=len(ins.get("nodes") or []))
        other = sum(1 for t in ins.get("technologies") or []
                    if t["role"] in ("consumer", "supply", "other"))
        if other:
            text += "\n" + tr(_T + "summary_other", count=other)
        return text

    def _tip(self, widget: QWidget, key: str) -> QWidget:
        widget.setToolTip(tr(_T + key + "_tip"))
        return widget

    @staticmethod
    def _page(form: QFormLayout, top: QWidget | None = None) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        if top is not None:
            lay.addWidget(top, 1)
        lay.addLayout(form)
        if top is None:
            lay.addStretch(1)
        return page

    def _choice(self, key: str, values: tuple, current, tip: str | None = None) -> QComboBox:
        return self._tip(_combo([(v, tr(_T + f"{key}_{v}")) for v in values], current),
                         tip or key)

    def _file_row(self, current: str | None, tip: str, yaml: bool = False):
        edit = QLineEdit(current or "")
        edit.setToolTip(tr(_T + tip + "_tip"))
        button = QPushButton(tr(_T + "browse"))

        def pick():
            path, _ = QFileDialog.getOpenFileName(
                self, tr(_T + tip), edit.text(),
                tr(_T + ("filter_yaml" if yaml else "filter_csv")))
            if path:
                edit.setText(path)

        button.clicked.connect(pick)
        row = QHBoxLayout()
        row.addWidget(edit, 1)
        row.addWidget(button)
        return edit, row

    # -- tabs ----------------------------------------------------------

    def _model_tab(self, o: OsemosysImportOptions) -> QWidget:
        f = QFormLayout()
        self.regions = self._choice("regions", ("systems", "one_system"), o.regions)
        self.regions.currentIndexChanged.connect(lambda _i: self._on_regions())
        f.addRow(tr(_T + "regions"), self.regions)
        self.region_list = QListWidget()
        self.region_list.setToolTip(tr(_T + "region_list_tip"))
        chosen = set(o.region_list or self._ins.get("regions") or [])
        for r in self._ins.get("regions") or []:
            item = QListWidgetItem(r)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if r in chosen else Qt.CheckState.Unchecked)
            self.region_list.addItem(item)
        self.region_list.setMaximumHeight(110)
        f.addRow(tr(_T + "region_list"), self.region_list)
        detected = sorted({x for fs in (self._ins.get("electricity_fuels") or {}).values()
                           for x in fs})
        self.elec = self._tip(QLineEdit(", ".join(o.electricity_fuels or detected)),
                              "electricity_fuels")
        f.addRow(tr(_T + "electricity_fuels"), self.elec)
        self.energy_unit = self._tip(_combo([(u, u) for u in ENERGY_UNITS], o.energy_unit),
                                     "energy_unit")
        f.addRow(tr(_T + "energy_unit"), self.energy_unit)
        self.currency_unit = self._tip(_combo([(u, u) for u in CURRENCY_UNITS],
                                              o.currency_unit), "currency_unit")
        f.addRow(tr(_T + "currency_unit"), self.currency_unit)
        self.emission_unit = self._tip(_combo([(u, u) for u in EMISSION_UNITS],
                                              o.emission_unit), "emission_unit")
        f.addRow(tr(_T + "emission_unit"), self.emission_unit)
        ems = self._ins.get("emissions") or []
        self.co2_emission = self._tip(_combo([(None, "—")] + [(e, e) for e in ems],
                                             o.co2_emission), "co2_emission")
        f.addRow(tr(_T + "co2_emission"), self.co2_emission)
        cfg = QLabel(o.config or tr(_T + "config_standard"))
        cfg.setWordWrap(True)
        f.addRow(tr(_T + "config"), cfg)
        return self._page(f)

    def _time_tab(self, o: OsemosysImportOptions) -> QWidget:
        f = QFormLayout()
        self.timeslices = self._choice("timeslices", ("structure", "hour_map"), o.timeslices)
        f.addRow(tr(_T + "timeslices"), self.timeslices)
        self.hour_map, row = self._file_row(o.hour_map, "hour_map")
        f.addRow(tr(_T + "hour_map"), row)
        seasons = self._ins.get("season_names") or []
        self.seasons = _table(len(seasons), [tr(_T + "col_season"), tr(_T + "col_start")])
        self.seasons.setToolTip(tr(_T + "season_starts_tip"))
        for i, s in enumerate(seasons):
            self.seasons.setItem(i, 0, _readonly(s))
            self.seasons.setItem(i, 1, QTableWidgetItem(str((o.season_starts or {}).get(s, ""))))
        self.seasons.setMaximumHeight(130)
        self.seasons.setEnabled(bool(seasons))
        f.addRow(tr(_T + "season_starts"), self.seasons)
        self.demand_profiles, row = self._file_row(o.demand_profiles, "demand_profiles")
        f.addRow(tr(_T + "demand_profiles"), row)
        self.avail_profiles, row = self._file_row(o.availability_profiles,
                                                  "availability_profiles")
        f.addRow(tr(_T + "availability_profiles"), row)
        years = self._ins.get("years") or [2000, 2000]
        self.first_year = self._tip(_ispin(years[0], years[1], o.first_year or years[0]),
                                    "years")
        self.last_year = self._tip(_ispin(years[0], years[1], o.last_year or years[1]), "years")
        row = QHBoxLayout()
        row.addWidget(self.first_year)
        row.addWidget(QLabel("–"))
        row.addWidget(self.last_year)
        row.addStretch(1)
        f.addRow(tr(_T + "years"), row)
        self.missing_years = self._choice("missing_years", ("interpolate", "repeat"),
                                          o.missing_years)
        f.addRow(tr(_T + "missing_years"), self.missing_years)
        self.yearly_costs = self._choice("yearly_costs", ("first", "mean"), o.yearly_costs)
        f.addRow(tr(_T + "yearly_costs"), self.yearly_costs)
        self.price_growth = self._choice("price_growth", ("fitted", "none"), o.price_growth)
        f.addRow(tr(_T + "price_growth"), self.price_growth)
        return self._page(f)

    def _network_tab(self, o: OsemosysImportOptions) -> QWidget:
        rows = [t for t in self._ins.get("technologies") or [] if t["role"] in ("line", "stage")]
        self.links = _table(len(rows), [tr(_T + "col_region"), tr(_T + "col_technology"),
                                        tr(_T + "col_from"), tr(_T + "col_to"),
                                        tr(_T + "col_efficiency"), tr(_T + "col_as")])
        self.links.setToolTip(tr(_T + "links_tip"))
        for i, t in enumerate(rows):
            for j, text in enumerate((t["region"], t["technology"], t.get("input", ""),
                                      t.get("output", ""), f"{t.get('efficiency', 1):.4g}")):
                self.links.setItem(i, j, _readonly(text))
            how = (o.electric_links or {}).get(t["technology"], t["role"])
            self.links.setCellWidget(i, 5, _combo([(k, tr(_T + f"link_{k}"))
                                                   for k in ("line", "stage")], how))
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(QLabel(tr(_T + "links")))
        lay.addWidget(self.links, 1)
        f = QFormLayout()
        self.line_model = self._choice("line_model", ("link", "ac"), o.line_model)
        f.addRow(tr(_T + "line_model"), self.line_model)
        self.line_losses = self._choice("line_losses", ("efficiency", "none"), o.line_losses)
        f.addRow(tr(_T + "line_losses"), self.line_losses)
        self.downstream = self._choice("downstream_plants", ("upstream", "skip"),
                                       o.downstream_plants)
        f.addRow(tr(_T + "downstream_plants"), self.downstream)
        self.coordinates, row = self._file_row(o.coordinates, "coordinates")
        f.addRow(tr(_T + "coordinates"), row)
        self.corridor = self._choice("corridor_cost", ("cheapest", "mean", "dearest"),
                                     o.corridor_cost)
        f.addRow(tr(_T + "corridor_cost"), self.corridor)
        self.zones = self._tip(_ispin(0, 10000, o.investment_zones), "zones")
        f.addRow(tr(_T + "zones"), self.zones)
        return self._page(f, box)

    def _units_tab(self, o: OsemosysImportOptions) -> QWidget:
        rows, seen = [], set()
        for t in self._ins.get("technologies") or []:
            if t["role"] in ("generator", "backstop") and t["technology"] not in seen:
                seen.add(t["technology"])
                rows.append(t)
        self.techs = _table(len(rows), [
            tr(_T + "col_region"), tr(_T + "col_technology"), tr(_T + "col_node"),
            tr(_T + "col_residual"), tr(_T + "col_type"), tr(_T + "col_fuel"),
            tr(_T + "col_backstop")])
        self.techs.setToolTip(tr(_T + "technologies_tip"))
        backstops = set(o.backstop or [])
        for i, t in enumerate(rows):
            name = t["technology"]
            spec = (o.technologies or {}).get(name) or {"type": t.get("type", "Non-renewable"),
                                                       "fuel": t.get("fuel", name)}
            for j, text in enumerate((t["region"], name, t.get("node", ""),
                                      f"{t.get('residual_mw', 0.0):.6g}")):
                self.techs.setItem(i, j, _readonly(text))
            kind = _combo([(k, tr(_T + ("type_re" if k == "Renewable" else "type_nre")))
                           for k in UNIT_TYPES], spec["type"])
            self.techs.setCellWidget(i, 4, kind)
            self.techs.setItem(i, 5, QTableWidgetItem(str(spec["fuel"])))
            check = QTableWidgetItem("")
            check.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            check.setCheckState(Qt.CheckState.Checked if name in backstops
                                else Qt.CheckState.Unchecked)
            if t.get("backstop_like"):
                check.setToolTip(tr(_T + "backstop_like_tip"))
            self.techs.setItem(i, 6, check)
        f = QFormLayout()
        self.residual = self._choice("residual_capacity", ("tranches", "one_unit"),
                                     o.residual_capacity)
        f.addRow(tr(_T + "residual_capacity"), self.residual)
        self.mode = self._choice("mode", ("electric", "first"), o.mode)
        f.addRow(tr(_T + "mode"), self.mode)
        self.af = self._choice("availability_factor", ("multiply", "ignore"),
                               o.availability_factor)
        f.addRow(tr(_T + "availability_factor"), self.af)
        self.accumulated = self._choice("accumulated_demand", ("flat", "skip"),
                                        o.accumulated_demand)
        f.addRow(tr(_T + "accumulated_demand"), self.accumulated)
        self.unlimited = self._tip(_spin(0.1, 100, o.unlimited_factor, 2, 0.1), "unlimited")
        f.addRow(tr(_T + "unlimited"), self.unlimited)
        return self._page(f, self.techs)

    def _costs_tab(self, o: OsemosysImportOptions) -> QWidget:
        rows = self._ins.get("fuels") or []
        self.fuel_table = _table(len(rows), [
            tr(_T + "col_region"), tr(_T + "col_fuel"), tr(_T + "col_model_price"),
            tr(_T + "col_co2"), tr(_T + "col_user_price")])
        self.fuel_table.setToolTip(tr(_T + "fuel_prices_tip"))
        for i, fu in enumerate(rows):
            for j, text in enumerate((fu["region"], fu["fuel"], f"{fu['price_first_year']:.4g}",
                                      f"{fu['co2_t_per_mwh']:.4g}")):
                self.fuel_table.setItem(i, j, _readonly(text))
            user = (o.fuel_prices or {}).get(fu["fuel"])
            self.fuel_table.setItem(i, 4, QTableWidgetItem("" if user is None else f"{user:g}"))
        f = QFormLayout()
        self.fuel_price = self._choice("fuel_price", ("cheapest", "mean", "dearest", "user"),
                                       o.fuel_price)
        f.addRow(tr(_T + "fuel_price"), self.fuel_price)
        self.non_fuel = self._tip(QCheckBox(tr(_T + "non_fuel_om_adder")), "non_fuel_om_adder")
        self.non_fuel.setChecked(o.non_fuel_om_adder)
        f.addRow(self.non_fuel)
        self.shed = self._tip(_spin(1, 1e7, o.load_shedding_cost, 0, 1000.0), "load_shedding")
        f.addRow(tr(_T + "load_shedding"), self.shed)
        self.curtail = self._tip(_spin(0, 1e5, o.curtailment_cost, 2, 1.0), "curtailment_cost")
        f.addRow(tr(_T + "curtailment_cost"), self.curtail)
        rates = self._ins.get("discount_rates") or {}
        model_rate = next(iter(rates.values()), 0.05)
        self.rate_model = self._tip(QCheckBox(tr(_T + "rate_model", rate=", ".join(
            f"{r} {v:g}" for r, v in rates.items()))), "discount_rate")
        self.rate_model.setChecked(o.discount_rate is None)
        self.rate = _spin(0, 0.99, o.discount_rate if o.discount_rate is not None
                          else model_rate, 4, 0.005)
        self.rate.setEnabled(not self.rate_model.isChecked())
        self.rate_model.toggled.connect(lambda on: self.rate.setEnabled(not on))
        row = QHBoxLayout()
        row.addWidget(self.rate_model)
        row.addWidget(self.rate)
        f.addRow(tr(_T + "discount_rate"), row)
        return self._page(f, self.fuel_table)

    def _storage_tab(self, o: OsemosysImportOptions) -> QWidget:
        f = QFormLayout()
        stos = self._ins.get("storages") or []
        text = "\n".join(f"{s['storage']} ({s['region']}): {tr(_T + 'kind_' + s['kind'])}, "
                         f"{', '.join(s['charge'])} / {', '.join(s['discharge'])}"
                         for s in stos) or tr(_T + "no_storage")
        label = QLabel(text)
        label.setWordWrap(True)
        f.addRow(tr(_T + "storages"), label)
        self.water = self._choice("water_storage", ("reservoir", "skip"), o.water_storage)
        f.addRow(tr(_T + "water_storage"), self.water)
        return self._page(f)

    def _policies_tab(self, o: OsemosysImportOptions) -> QWidget:
        f = QFormLayout()
        self.co2_cap = self._choice("co2_cap", ("strictest", "first", "off", "value"), o.co2_cap)
        f.addRow(tr(_T + "co2_cap"), self.co2_cap)
        self.co2_value = _spin(0, 1e12, o.co2_cap_value or 0.0, 0, 1000.0)
        self.co2_value.setEnabled(o.co2_cap == "value")
        self.co2_cap.currentIndexChanged.connect(
            lambda _i: self.co2_value.setEnabled(self.co2_cap.currentData() == "value"))
        f.addRow(tr(_T + "co2_cap_amount"), self.co2_value)
        self.co2_violation = self._tip(_spin(0, 1e6, o.co2_violation_price, 2, 10.0),
                                       "co2_violation")
        f.addRow(tr(_T + "co2_violation"), self.co2_violation)
        self.target = self._tip(_spin(0, 1, o.target_re_penetration or 0.0), "target_re")
        self.min_inc = self._tip(_spin(0, 1, o.min_annual_increment, 3, 0.005), "target_re")
        self.max_inc = self._tip(_spin(0, 1, o.max_annual_increment, 3, 0.005), "target_re")
        f.addRow(tr(_T + "target_re"), self.target)
        f.addRow(tr(_T + "min_inc"), self.min_inc)
        f.addRow(tr(_T + "max_inc"), self.max_inc)
        self.margin = self._choice("reserve_margin", ("largest", "first"), o.reserve_margin)
        f.addRow(tr(_T + "reserve_margin"), self.margin)
        self.inv_limits = self._choice("investment_limits", ("constraints", "off"),
                                       o.investment_limits)
        f.addRow(tr(_T + "investment_limits"), self.inv_limits)
        self.cap_limits = self._choice("capacity_limits", ("model", "off"), o.capacity_limits)
        f.addRow(tr(_T + "capacity_limits"), self.cap_limits)
        self.no_budget = self._tip(QCheckBox(tr(_T + "no_budget")), "budget")
        self.no_budget.setChecked(o.max_annual_investment is None)
        self.budget = _spin(0, 1e14, o.max_annual_investment or 20e9, 0, 1e9)
        self.budget.setEnabled(not self.no_budget.isChecked())
        self.no_budget.toggled.connect(lambda on: self.budget.setEnabled(not on))
        row = QHBoxLayout()
        row.addWidget(self.budget, 1)
        row.addWidget(self.no_budget)
        f.addRow(tr(_T + "budget"), row)
        self.curt_cap = self._tip(_spin(0, 1, o.max_curtailment_ratio), "max_curtailment_ratio")
        f.addRow(tr(_T + "max_curtailment_ratio"), self.curt_cap)
        self.static = self._tip(_spin(0, 1, o.reserve_static_ratio), "reserve_static")
        f.addRow(tr(_T + "reserve_static"), self.static)
        self.inertia = self._choice("inertia", ("off", "typical"), o.inertia)
        f.addRow(tr(_T + "inertia"), self.inertia)
        return self._page(f)

    # -- result --------------------------------------------------------

    def _on_regions(self) -> None:
        self.system.setEnabled(self.regions.currentData() == "one_system")

    def options(self) -> OsemosysImportOptions:
        """The user's choices."""
        regions = [self.region_list.item(i).text() for i in range(self.region_list.count())
                   if self.region_list.item(i).checkState() == Qt.CheckState.Checked]
        all_regions = self._ins.get("regions") or []
        elec = [x.strip() for x in self.elec.text().replace(";", ",").split(",") if x.strip()]
        detected = sorted({x for fs in (self._ins.get("electricity_fuels") or {}).values()
                           for x in fs})
        starts = {}
        for i in range(self.seasons.rowCount()):
            day = (self.seasons.item(i, 1).text() if self.seasons.item(i, 1) else "").strip()
            if day:
                starts[self.seasons.item(i, 0).text()] = day
        links = {self.links.item(i, 1).text(): self.links.cellWidget(i, 5).currentData()
                 for i in range(self.links.rowCount())}
        techs, backstop = {}, []
        for i in range(self.techs.rowCount()):
            name = self.techs.item(i, 1).text()
            fuel = (self.techs.item(i, 5).text() if self.techs.item(i, 5) else "").strip()
            techs[name] = {"type": self.techs.cellWidget(i, 4).currentData(),
                           "fuel": fuel or name}
            if self.techs.item(i, 6).checkState() == Qt.CheckState.Checked:
                backstop.append(name)
        prices = {}
        for i in range(self.fuel_table.rowCount()):
            text = (self.fuel_table.item(i, 4).text() if self.fuel_table.item(i, 4)
                    else "").strip()
            if text:
                prices[self.fuel_table.item(i, 1).text()] = text
        o0 = self._opt0
        return OsemosysImportOptions.from_dict({
            "config": o0.config,
            "regions": self.regions.currentData(),
            "region_list": [] if set(regions) == set(all_regions) else regions,
            "electricity_fuels": [] if sorted(elec) == detected else elec,
            "energy_unit": self.energy_unit.currentData(),
            "currency_unit": self.currency_unit.currentData(),
            "emission_unit": self.emission_unit.currentData(),
            "timeslices": self.timeslices.currentData(),
            "hour_map": self.hour_map.text().strip() or None,
            "season_starts": starts,
            "demand_profiles": self.demand_profiles.text().strip() or None,
            "availability_profiles": self.avail_profiles.text().strip() or None,
            "first_year": self.first_year.value(),
            "last_year": self.last_year.value(),
            "missing_years": self.missing_years.currentData(),
            "yearly_costs": self.yearly_costs.currentData(),
            "price_growth": self.price_growth.currentData(),
            "electric_links": links,
            "line_model": self.line_model.currentData(),
            "line_losses": self.line_losses.currentData(),
            "downstream_plants": self.downstream.currentData(),
            "coordinates": self.coordinates.text().strip() or None,
            "corridor_cost": self.corridor.currentData(),
            "technologies": techs,
            "residual_capacity": self.residual.currentData(),
            "mode": self.mode.currentData(),
            "availability_factor": self.af.currentData(),
            "backstop": backstop,
            "accumulated_demand": self.accumulated.currentData(),
            "unlimited_factor": self.unlimited.value(),
            "fuel_price": self.fuel_price.currentData(),
            "fuel_prices": prices,
            "non_fuel_om_adder": self.non_fuel.isChecked(),
            "load_shedding_cost": self.shed.value(),
            "curtailment_cost": self.curtail.value(),
            "discount_rate": None if self.rate_model.isChecked() else self.rate.value(),
            "water_storage": self.water.currentData(),
            "co2_cap": self.co2_cap.currentData(),
            "co2_cap_value": self.co2_value.value() if self.co2_cap.currentData() == "value"
            else None,
            "co2_violation_price": self.co2_violation.value(),
            "co2_emission": self.co2_emission.currentData(),
            "target_re_penetration": self.target.value(),
            "min_annual_increment": self.min_inc.value(),
            "max_annual_increment": self.max_inc.value(),
            "reserve_margin": self.margin.currentData(),
            "investment_limits": self.inv_limits.currentData(),
            "capacity_limits": self.cap_limits.currentData(),
            "max_annual_investment": None if self.no_budget.isChecked() else self.budget.value(),
            "max_curtailment_ratio": self.curt_cap.value(),
            "reserve_static_ratio": self.static.value(),
            "inertia": self.inertia.currentData(),
            "investment_zones": self.zones.value(),
        })

    def system_name(self) -> str | None:
        if self.regions.currentData() != "one_system":
            return None
        return self.system.text().strip() or None

    def destination(self) -> str:
        return self.dest.text().strip()

    def set_preview(self, text: str) -> None:
        self.preview.setPlainText(text)
        self.tabs.setCurrentIndex(self._preview_index)

    def set_busy(self, busy: bool) -> None:
        for b in (self.preview_button, self.import_button):
            b.setEnabled(not busy)
        if busy:
            self.preview.setPlainText(tr(_T + "preview_running"))
            self.tabs.setCurrentIndex(self._preview_index)

    def _browse(self) -> None:
        from esfex.visualization.data.project_bundle import PROJECT_SUFFIX

        path, _ = QFileDialog.getSaveFileName(
            self, tr(_T + "dest"), self.destination(),
            tr("messages.filter_project", suffix=PROJECT_SUFFIX))
        if path:
            self.dest.setText(path)

    def _on_preview(self) -> None:
        self.preview_requested.emit()

    def _on_import(self) -> None:
        if not self.destination():
            self._browse()
            if not self.destination():
                return
        self.accept()


__all__ = ["OsemosysImportDialog", "report_text"]
