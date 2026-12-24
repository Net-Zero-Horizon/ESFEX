"""Dialog for the limits on the flow of a group of lines and transformers.

Each group names its branches and the direction in which each one counts, and
has a limit (MW) in its own direction and, if it differs, one in the opposite
direction. A single line with a limit per direction is a group of one line.
"""

from __future__ import annotations

import copy

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QCompleter,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from esfex.visualization.data.gui_model import GuiSystemState, GuiTransmissionInterface
from esfex.visualization.data.validation import interface_branches
from esfex.visualization.i18n import tr


def _limit_box(value: float) -> QDoubleSpinBox:
    box = QDoubleSpinBox()
    box.setRange(0.0, 1e7)
    box.setDecimals(1)
    box.setSuffix(" MW")
    box.setValue(value)
    return box


class _InterfaceEditor(QDialog):
    """One group: its name, its limits and its branches with their direction."""

    def __init__(self, interface: GuiTransmissionInterface | None, branches: dict,
                 nodes: list[str], taken: set[str], parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("transmission_interfaces.edit_title"))
        self.resize(640, 460)
        self._branches, self._nodes, self._taken = branches, nodes, taken
        interface = interface or GuiTransmissionInterface()

        layout = QVBoxLayout(self)
        form = QFormLayout()
        self._name = QLineEdit(interface.name)
        form.addRow(tr("transmission_interfaces.name"), self._name)
        self._limit = _limit_box(interface.limit_mw)
        form.addRow(tr("transmission_interfaces.limit"), self._limit)
        reverse = interface.reverse_limit_mw
        self._same = QCheckBox(tr("transmission_interfaces.same"))
        self._reverse = _limit_box(interface.limit_mw if reverse is None else reverse)
        self._same.toggled.connect(self._reverse.setDisabled)
        self._same.setChecked(reverse is None)
        row = QHBoxLayout()
        row.addWidget(self._reverse, 1)
        row.addWidget(self._same)
        form.addRow(tr("transmission_interfaces.reverse"), row)
        layout.addLayout(form)

        self._choice = QComboBox()
        self._choice.setEditable(True)
        self._choice.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        for key in branches:
            self._choice.addItem(self._label(key), key)
        self._choice.setCurrentIndex(-1)
        self._choice.lineEdit().setPlaceholderText(tr("transmission_interfaces.search"))
        completer = QCompleter(self._choice.model(), self)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self._choice.setCompleter(completer)
        b_add = QPushButton(tr("transmission_interfaces.add"))
        b_add.setAutoDefault(False)
        b_add.clicked.connect(self._add_chosen)
        pick = QHBoxLayout()
        pick.addWidget(self._choice, 1)
        pick.addWidget(b_add)
        layout.addLayout(pick)

        self._table = QTableWidget(0, 2)
        self._table.setHorizontalHeaderLabels([
            tr("transmission_interfaces.branch"), tr("transmission_interfaces.direction")])
        self._table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        layout.addWidget(self._table, 1)
        for kind, members in (("line", interface.lines), ("transformer", interface.transformers)):
            for name, sign in members.items():
                self._add_member((kind, name), sign)

        b_del = QPushButton(tr("transmission_interfaces.remove"))
        b_del.setAutoDefault(False)
        b_del.clicked.connect(lambda: self._table.removeRow(self._table.currentRow()))
        below = QHBoxLayout()
        below.addWidget(b_del)
        below.addStretch()
        layout.addLayout(below)

        bb = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._check)
        bb.rejected.connect(self.reject)
        layout.addWidget(bb)

    def _node(self, i: int) -> str:
        return self._nodes[i] if 0 <= i < len(self._nodes) else str(i)

    def _label(self, key) -> str:
        a, b, mw = self._branches[key]
        return f"{key[1]}: {self._node(a)} → {self._node(b)}, {mw:,.0f} MW"

    def _add_member(self, key, sign: int = 1):
        if key not in self._branches or key in self._members():
            return
        a, b, _ = self._branches[key]
        r = self._table.rowCount()
        self._table.insertRow(r)
        item = QTableWidgetItem(self._label(key))
        item.setData(Qt.ItemDataRole.UserRole, key)
        self._table.setItem(r, 0, item)
        direction = QComboBox()
        direction.addItem(f"{self._node(a)} → {self._node(b)}", 1)
        direction.addItem(f"{self._node(b)} → {self._node(a)}", -1)
        direction.setCurrentIndex(0 if sign > 0 else 1)
        self._table.setCellWidget(r, 1, direction)

    def _add_chosen(self):
        i = self._choice.findText(self._choice.currentText())
        if i >= 0:
            self._add_member(tuple(self._choice.itemData(i)))

    def _members(self) -> dict:
        return {tuple(self._table.item(r, 0).data(Qt.ItemDataRole.UserRole)):
                self._table.cellWidget(r, 1).currentData()
                for r in range(self._table.rowCount())}

    def problem(self) -> str | None:
        """Why this group cannot be used, or None."""
        name = self._name.text().strip()
        if not name or name in self._taken:
            return tr("transmission_interfaces.bad_name")
        members = self._members()
        if not members:
            return tr("transmission_interfaces.empty")
        sense: dict = {}
        for key, sign in members.items():
            a, b, _ = self._branches[key]
            if a != b and sense.setdefault((min(a, b), max(a, b)),
                                           sign if a < b else -sign) != (sign if a < b else -sign):
                return tr("transmission_interfaces.opposite",
                          a=self._node(a), b=self._node(b))
        return None

    def _check(self):
        problem = self.problem()
        if problem:
            QMessageBox.warning(self, self.windowTitle(), problem)
        else:
            self.accept()

    def get(self) -> GuiTransmissionInterface:
        members = self._members()
        return GuiTransmissionInterface(
            name=self._name.text().strip(),
            lines={name: s for (kind, name), s in members.items() if kind == "line"},
            transformers={name: s for (kind, name), s in members.items()
                          if kind == "transformer"},
            limit_mw=self._limit.value(),
            reverse_limit_mw=None if self._same.isChecked() else self._reverse.value(),
        )


class TransmissionInterfacesDialog(QDialog):
    """The groups of the current system."""

    def __init__(self, state: GuiSystemState, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("transmission_interfaces.title"))
        self.resize(640, 380)
        self._items = copy.deepcopy(state.transmission_interfaces)
        self._branches = interface_branches(state)
        self._nodes = [n.name or str(n.index) for n in state.nodes]

        layout = QVBoxLayout(self)
        intro = QLabel(tr("transmission_interfaces.intro"))
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self._table = QTableWidget(0, 4)
        self._table.setHorizontalHeaderLabels([
            tr("transmission_interfaces.name"), tr("transmission_interfaces.branches"),
            tr("transmission_interfaces.limit"), tr("transmission_interfaces.reverse")])
        self._table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._table.doubleClicked.connect(lambda *_: self._edit())
        layout.addWidget(self._table, 1)

        btns = QHBoxLayout()
        for key, slot in (("add", self._add), ("edit", self._edit), ("remove", self._remove)):
            button = QPushButton(tr(f"transmission_interfaces.{key}"))
            button.clicked.connect(slot)
            btns.addWidget(button)
        btns.addStretch()
        layout.addLayout(btns)

        bb = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        layout.addWidget(bb)
        self._refresh()

    def _refresh(self):
        self._table.setRowCount(len(self._items))
        for r, it in enumerate(self._items):
            reverse = it.limit_mw if it.reverse_limit_mw is None else it.reverse_limit_mw
            for c, text in enumerate((it.name, ", ".join([*it.lines, *it.transformers]),
                                      f"{it.limit_mw:,.1f} MW", f"{reverse:,.1f} MW")):
                self._table.setItem(r, c, QTableWidgetItem(text))

    def _editor(self, r: int | None) -> _InterfaceEditor:
        taken = {it.name for k, it in enumerate(self._items) if k != r}
        return _InterfaceEditor(None if r is None else self._items[r], self._branches,
                                self._nodes, taken, self)

    def _add(self):
        ed = self._editor(None)
        if ed.exec() == QDialog.DialogCode.Accepted:
            self._items.append(ed.get())
            self._refresh()

    def _edit(self):
        r = self._table.currentRow()
        if r < 0:
            return
        ed = self._editor(r)
        if ed.exec() == QDialog.DialogCode.Accepted:
            self._items[r] = ed.get()
            self._refresh()

    def _remove(self):
        r = self._table.currentRow()
        if r >= 0:
            del self._items[r]
            self._refresh()

    def result_interfaces(self) -> list[GuiTransmissionInterface]:
        return self._items
