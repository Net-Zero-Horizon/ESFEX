"""The window of File > Import from Another Tool, PyPSA network.

It shows what the network holds and puts every friction point between
PyPSA and ESFEX in front of the user as a choice, filled with the
starting options of :func:`esfex.io.pypsa_import.inspect_pypsa`; the
user's choices become a :class:`~esfex.io.pypsa_import.PypsaImportOptions`
(:meth:`PypsaImportDialog.options`). "Preview" translates without writing
and shows the report; "Import" accepts the dialog.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from esfex.io.pypsa_import import PypsaImportOptions
from esfex.visualization.i18n import tr

_T = "pypsa_import."
UNIT_TYPES = ("Renewable", "Non-renewable")


def _spin(lo: float, hi: float, value: float, decimals: int = 2, step: float = 0.01,
          suffix: str = "") -> QDoubleSpinBox:
    w = QDoubleSpinBox()
    w.setRange(lo, hi)
    w.setDecimals(decimals)
    w.setSingleStep(step)
    w.setValue(float(value))
    if suffix:
        w.setSuffix(suffix)
    return w


def _ispin(lo: int, hi: int, value: int) -> QSpinBox:
    w = QSpinBox()
    w.setRange(lo, hi)
    w.setValue(int(value))
    return w


def _combo(items: list[tuple[str, str]], current) -> QComboBox:
    """A combo of (data, text) items, set at *current* data."""
    w = QComboBox()
    for data, text in items:
        w.addItem(text, data)
    i = w.findData(current)
    w.setCurrentIndex(max(0, i))
    return w


def report_text(report) -> str:
    """The report of an import as plain text (the preview and Details)."""
    lines = [f"{k}: {v}" for k, v in report.created.items() if v]
    for title, notes in ((tr(_T + "skipped"), report.not_imported),
                         (tr(_T + "approx"), report.approximated)):
        if notes:
            lines += ["", title]
            lines += [f"  {x.component} {x.name}: {x.message}" if x.name
                      else f"  {x.component}: {x.message}" for x in notes]
    lines += ["", tr(_T + "settings")]
    lines += [f"  {d['key']} = {d['value']}" for d in report.settings]
    return "\n".join(lines)


class PypsaImportDialog(QDialog):
    """Options of a PyPSA import, network by network."""

    preview_requested = Signal()

    def __init__(self, inspection: dict, source: str, dest: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr(_T + "title"))
        self.resize(820, 680)
        self._ins = inspection
        self._source = source
        opt = PypsaImportOptions.from_dict(inspection.get("options") or {})
        self._opt0 = opt

        root = QVBoxLayout(self)
        summary = QLabel(self._summary())
        summary.setWordWrap(True)
        summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        root.addWidget(summary)

        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)
        self.tabs.addTab(self._costs_tab(opt), tr(_T + "tab_costs"))
        self.tabs.addTab(self._policies_tab(opt), tr(_T + "tab_policies"))
        self.tabs.addTab(self._time_tab(opt), tr(_T + "tab_time"))
        self.tabs.addTab(self._units_tab(opt), tr(_T + "tab_units"))
        self.tabs.addTab(self._storage_tab(opt), tr(_T + "tab_storage"))
        self.tabs.addTab(self._network_tab(opt), tr(_T + "tab_network"))
        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setPlaceholderText(tr(_T + "preview_empty"))
        self._preview_index = self.tabs.addTab(self.preview, tr(_T + "tab_preview"))

        form = QFormLayout()
        self.system = QLineEdit(inspection.get("name") or Path(source).stem)
        form.addRow(tr(_T + "system"), self.system)
        row = QHBoxLayout()
        self.dest = QLineEdit(dest)
        browse = QPushButton(tr(_T + "browse"))
        browse.clicked.connect(self._browse)
        row.addWidget(self.dest, 1)
        row.addWidget(browse)
        form.addRow(tr(_T + "dest"), row)
        root.addLayout(form)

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
        step = ins.get("step_hours")
        text = tr(_T + "summary", name=ins.get("name") or Path(self._source).name,
                  snapshots=ins.get("snapshots", 0), step=step if step else "?",
                  start=ins.get("start") or "?", buses=ins.get("electric_buses", 0))
        comps = ", ".join(f"{k} {v['electric']}" for k, v in (ins.get("components") or {}).items())
        if comps:
            text += "\n" + comps
        other = ins.get("other_buses") or {}
        if other:
            text += "\n" + tr(_T + "summary_other",
                              items=", ".join(f"{k} ({v})" for k, v in other.items()))
        if ins.get("solved"):
            text += "\n" + tr(_T + "summary_solved")
        return text

    def _tip(self, widget: QWidget, key: str) -> QWidget:
        widget.setToolTip(tr(_T + key + "_tip"))
        return widget

    @staticmethod
    def _page(form: QFormLayout) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.addLayout(form)
        lay.addStretch(1)
        return page

    # -- tabs ----------------------------------------------------------

    def _costs_tab(self, o: PypsaImportOptions) -> QWidget:
        f = QFormLayout()
        self.non_fuel = self._tip(QCheckBox(tr(_T + "non_fuel_om_adder")), "non_fuel_om_adder")
        self.non_fuel.setChecked(o.non_fuel_om_adder)
        f.addRow(self.non_fuel)
        self.co2_price = self._tip(_spin(0, 1e5, o.co2_price, 2, 1.0), "co2_price")
        f.addRow(tr(_T + "co2_price"), self.co2_price)

        net_rate = self._ins.get("discount_rate")
        self.rate_network = self._tip(QCheckBox(
            tr(_T + "rate_network", rate=f"{net_rate:g}") if net_rate is not None
            else tr(_T + "rate_network_none")), "discount_rate")
        self.rate_network.setChecked(net_rate is not None and o.discount_rate is None)
        self.rate_network.setEnabled(net_rate is not None)
        self.rate = _spin(0, 0.99, o.discount_rate if o.discount_rate is not None
                          else (net_rate if net_rate is not None else 0.05), 4, 0.005)
        self.rate.setEnabled(not self.rate_network.isChecked())
        self.rate_network.toggled.connect(lambda on: self.rate.setEnabled(not on))
        row = QHBoxLayout()
        row.addWidget(self.rate_network)
        row.addWidget(self.rate)
        f.addRow(tr(_T + "discount_rate"), row)

        self.life_gen = self._tip(_ispin(1, 200, o.lifetime_generation), "lifetime")
        self.life_sto = self._tip(_ispin(1, 200, o.lifetime_storage), "lifetime")
        self.life_conv = self._tip(_ispin(1, 200, o.lifetime_converter), "lifetime")
        f.addRow(tr(_T + "lifetime_generation"), self.life_gen)
        f.addRow(tr(_T + "lifetime_storage"), self.life_sto)
        f.addRow(tr(_T + "lifetime_converter"), self.life_conv)
        self.curtail = self._tip(_spin(0, 1e5, o.curtailment_cost, 2, 1.0), "curtailment_cost")
        f.addRow(tr(_T + "curtailment_cost"), self.curtail)

        shed = self._ins.get("load_shedding") or {}
        self.shed_network = self._tip(QCheckBox(
            tr(_T + "shed_network", cost=f"{shed['cost']:g}") if shed
            else tr(_T + "shed_network_none")), "load_shedding_cost")
        self.shed_network.setChecked(bool(shed) and o.load_shedding_cost is None)
        self.shed_network.setEnabled(bool(shed))
        self.shed = _spin(1, 1e7, o.load_shedding_cost if o.load_shedding_cost is not None
                          else (shed.get("cost") or 50000.0), 0, 1000.0)
        self.shed.setEnabled(not self.shed_network.isChecked())
        self.shed_network.toggled.connect(lambda on: self.shed.setEnabled(not on))
        row = QHBoxLayout()
        row.addWidget(self.shed_network)
        row.addWidget(self.shed)
        f.addRow(tr(_T + "load_shedding_cost"), row)

        self.corridor = self._tip(_combo([(k, tr(_T + f"corridor_{k}")) for k in
                                          ("cheapest", "mean", "dearest")], o.corridor_cost),
                                  "corridor_cost")
        f.addRow(tr(_T + "corridor_cost"), self.corridor)
        return self._page(f)

    def _policies_tab(self, o: PypsaImportOptions) -> QWidget:
        f = QFormLayout()
        self.target = self._tip(_spin(0, 1, o.target_re_penetration), "target_re")
        self.min_inc = self._tip(_spin(0, 1, o.min_annual_increment, 3, 0.005), "target_re")
        self.max_inc = self._tip(_spin(0, 1, o.max_annual_increment, 3, 0.005), "target_re")
        f.addRow(tr(_T + "target_re"), self.target)
        f.addRow(tr(_T + "min_inc"), self.min_inc)
        f.addRow(tr(_T + "max_inc"), self.max_inc)
        self.no_budget = self._tip(QCheckBox(tr(_T + "no_budget")), "budget")
        self.no_budget.setChecked(o.max_annual_investment is None)
        self.budget = _spin(0, 1e14, o.max_annual_investment or 20e9, 0, 1e9)
        self.budget.setEnabled(not self.no_budget.isChecked())
        self.no_budget.toggled.connect(lambda on: self.budget.setEnabled(not on))
        row = QHBoxLayout()
        row.addWidget(self.budget, 1)
        row.addWidget(self.no_budget)
        f.addRow(tr(_T + "budget"), row)
        self.no_margin = self._tip(QCheckBox(tr(_T + "no_margin")), "reserve_margin")
        self.no_margin.setChecked(o.reserve_margin is None)
        self.margin = self._tip(_spin(1, 5, o.reserve_margin or 1.15), "reserve_margin")
        self.margin.setEnabled(not self.no_margin.isChecked())
        self.no_margin.toggled.connect(lambda on: self.margin.setEnabled(not on))
        row = QHBoxLayout()
        row.addWidget(self.margin, 1)
        row.addWidget(self.no_margin)
        f.addRow(tr(_T + "reserve_margin"), row)
        self.curt_cap = self._tip(_spin(0, 1, o.max_curtailment_ratio), "max_curtailment_ratio")
        f.addRow(tr(_T + "max_curtailment_ratio"), self.curt_cap)
        self.static = self._tip(_spin(0, 1, o.reserve_static_ratio), "reserve_static")
        f.addRow(tr(_T + "reserve_static"), self.static)

        limit = self._ins.get("co2_limit")
        net_text = (tr(_T + "co2_network", value=f"{limit:.6g}") if limit is not None
                    else tr(_T + "co2_network_none"))
        self.co2_cap = self._tip(_combo([("network", net_text), ("off", tr(_T + "co2_off")),
                                         ("value", tr(_T + "co2_value"))], o.co2_cap), "co2_cap")
        self.co2_value = _spin(0, 1e12, o.co2_cap_value if o.co2_cap_value is not None
                               else (limit or 0.0), 0, 1000.0)
        self.co2_value.setEnabled(o.co2_cap == "value")
        self.co2_cap.currentIndexChanged.connect(
            lambda _i: self.co2_value.setEnabled(self.co2_cap.currentData() == "value"))
        f.addRow(tr(_T + "co2_cap"), self.co2_cap)
        f.addRow(tr(_T + "co2_cap_value"), self.co2_value)
        self.co2_violation = _spin(0, 1e6, o.co2_violation_price, 2, 10.0)
        f.addRow(tr(_T + "co2_violation"), self.co2_violation)
        self.inertia = self._tip(_combo([("off", tr(_T + "inertia_off")),
                                         ("typical", tr(_T + "inertia_typical"))], o.inertia),
                                 "inertia")
        f.addRow(tr(_T + "inertia"), self.inertia)
        return self._page(f)

    def _time_tab(self, o: PypsaImportOptions) -> QWidget:
        f = QFormLayout()
        step = self._ins.get("step_hours") or 1
        self.resolution = self._tip(_combo([("network", tr(_T + "res_network", step=step)),
                                            ("hourly", tr(_T + "res_hourly"))], o.resolution),
                                    "resolution")
        f.addRow(tr(_T + "resolution"), self.resolution)
        periods = self._ins.get("investment_periods") or []
        self.period = _combo([(p, str(p)) for p in periods] or [(None, "—")], o.investment_period)
        self.period.setEnabled(bool(periods))
        f.addRow(tr(_T + "period"), self._tip(self.period, "period"))
        scenarios = self._ins.get("scenarios") or []
        self.scenario = _combo([(s, s) for s in scenarios] or [(None, "—")], o.scenario)
        self.scenario.setEnabled(bool(scenarios))
        f.addRow(tr(_T + "scenario"), self._tip(self.scenario, "period"))
        note = QLabel(tr(_T + "one_year"))
        note.setWordWrap(True)
        f.addRow(note)
        return self._page(f)

    def _units_tab(self, o: PypsaImportOptions) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.addWidget(QLabel(tr(_T + "carriers")))
        rows = self._ins.get("carriers") or []
        self.carriers = QTableWidget(len(rows), 5)
        self.carriers.setToolTip(tr(_T + "carriers_tip"))
        self.carriers.setHorizontalHeaderLabels([
            tr(_T + "col_carrier"), tr(_T + "col_co2"), tr(_T + "col_units"),
            tr(_T + "col_type"), tr(_T + "col_fuel")])
        self.carriers.verticalHeader().setVisible(False)
        self.carriers.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        for i, c in enumerate(rows):
            spec = (o.carriers or {}).get(c["carrier"], c)
            for j, text in enumerate((c["carrier"], f"{c['co2_emissions']:g}", str(c["units"]))):
                item = QTableWidgetItem(text)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.carriers.setItem(i, j, item)
            kind = _combo([(t, tr(_T + ("type_re" if t == "Renewable" else "type_nre")))
                           for t in UNIT_TYPES], spec["type"])
            self.carriers.setCellWidget(i, 3, kind)
            self.carriers.setItem(i, 4, QTableWidgetItem(str(spec["fuel"])))
        lay.addWidget(self.carriers, 1)

        f = QFormLayout()
        self.existing = self._tip(_combo([(k, tr(_T + f"ex_{k}")) for k in
                                          ("p_nom_min", "p_nom", "p_nom_opt")],
                                         o.existing_capacity), "existing")
        f.addRow(tr(_T + "existing"), self.existing)
        self.age = self._tip(_combo([("build_year", tr(_T + "age_build")),
                                     ("zero", tr(_T + "age_zero"))], o.initial_age), "initial_age")
        f.addRow(tr(_T + "initial_age"), self.age)
        self.unlimited = self._tip(_spin(0.1, 100, o.unlimited_factor, 2, 0.1), "unlimited")
        f.addRow(tr(_T + "unlimited"), self.unlimited)
        self.uc = self._tip(_combo([(k, tr(_T + f"uc_{k}")) for k in ("auto", "on", "off")],
                                   o.unit_commitment), "uc")
        f.addRow(tr(_T + "uc"), self.uc)
        lay.addLayout(f)
        return page

    def _storage_tab(self, o: PypsaImportOptions) -> QWidget:
        f = QFormLayout()
        self.pumped = self._tip(_combo([("battery", tr(_T + "ph_battery")),
                                        ("reservoir", tr(_T + "ph_reservoir"))], o.pumped_hydro),
                                "pumped_hydro")
        f.addRow(tr(_T + "pumped_hydro"), self.pumped)
        self.dod = self._tip(_spin(0.01, 1, o.max_dod), "max_dod")
        f.addRow(tr(_T + "max_dod"), self.dod)
        return self._page(f)

    def _network_tab(self, o: PypsaImportOptions) -> QWidget:
        f = QFormLayout()
        self.losses = self._tip(_combo([("quadratic", tr(_T + "losses_quadratic")),
                                        ("pwl", tr(_T + "losses_pwl")),
                                        ("none", tr(_T + "losses_none"))], o.losses), "losses")
        f.addRow(tr(_T + "losses"), self.losses)
        self.rating = self._tip(_combo([("s_max_pu", tr(_T + "rating_smax")),
                                        ("s_nom", tr(_T + "rating_snom"))], o.line_rating),
                                "line_rating")
        f.addRow(tr(_T + "line_rating"), self.rating)
        self.zones = self._tip(_ispin(0, 10000, o.investment_zones), "zones")
        f.addRow(tr(_T + "zones"), self.zones)
        return self._page(f)

    # -- result --------------------------------------------------------

    def options(self) -> PypsaImportOptions:
        """The user's choices."""
        carriers = {}
        for i in range(self.carriers.rowCount()):
            fuel = (self.carriers.item(i, 4).text() if self.carriers.item(i, 4) else "").strip()
            carriers[self.carriers.item(i, 0).text()] = {
                "type": self.carriers.cellWidget(i, 3).currentData(),
                "fuel": fuel or self.carriers.item(i, 0).text() or "unknown"}
        return PypsaImportOptions.from_dict({
            "non_fuel_om_adder": self.non_fuel.isChecked(),
            "co2_price": self.co2_price.value(),
            "discount_rate": None if self.rate_network.isChecked() else self.rate.value(),
            "lifetime_generation": self.life_gen.value(),
            "lifetime_storage": self.life_sto.value(),
            "lifetime_converter": self.life_conv.value(),
            "curtailment_cost": self.curtail.value(),
            "load_shedding_cost": None if self.shed_network.isChecked() else self.shed.value(),
            "corridor_cost": self.corridor.currentData(),
            "target_re_penetration": self.target.value(),
            "min_annual_increment": self.min_inc.value(),
            "max_annual_increment": self.max_inc.value(),
            "max_annual_investment": None if self.no_budget.isChecked() else self.budget.value(),
            "reserve_margin": None if self.no_margin.isChecked() else self.margin.value(),
            "max_curtailment_ratio": self.curt_cap.value(),
            "reserve_static_ratio": self.static.value(),
            "co2_cap": self.co2_cap.currentData(),
            "co2_cap_value": self.co2_value.value() if self.co2_cap.currentData() == "value" else None,
            "co2_violation_price": self.co2_violation.value(),
            "inertia": self.inertia.currentData(),
            "resolution": self.resolution.currentData(),
            "investment_period": self.period.currentData(),
            "scenario": self.scenario.currentData(),
            "carriers": carriers,
            "existing_capacity": self.existing.currentData(),
            "initial_age": self.age.currentData(),
            "unlimited_factor": self.unlimited.value(),
            "unit_commitment": self.uc.currentData(),
            "pumped_hydro": self.pumped.currentData(),
            "max_dod": self.dod.value(),
            "losses": self.losses.currentData(),
            "line_rating": self.rating.currentData(),
            "investment_zones": self.zones.value(),
        })

    def system_name(self) -> str:
        return self.system.text().strip()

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


__all__ = ["PypsaImportDialog", "report_text"]
