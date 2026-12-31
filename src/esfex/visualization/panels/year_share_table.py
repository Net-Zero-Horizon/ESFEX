"""Table of calendar years with a share from 0 to 1 each."""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QDoubleSpinBox,
    QHeaderView,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from esfex.visualization.i18n import tr

#: Rows shown before the table scrolls.
_VISIBLE_ROWS = 8
#: Years between a new row and the last one.
_STEP = 5


class YearShareTable(QWidget):
    """Edits ``{year: share}``: a row for each year, with a button that takes
    it away, and one that adds a row. No text to parse: a year is four digits
    and is there once, a share is from 0 to 1."""

    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        # What the first row takes: the first year of the run and a share
        self.first_year = 2025
        self.first_share = 1.0
        # A box losing the focus as its row goes ends its edit: not an edit
        self._filling = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self._table = QTableWidget(0, 3)
        self._table.setHorizontalHeaderLabels(
            [tr("year_share_table.year"), tr("year_share_table.share"), ""])
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self._table.verticalHeader().hide()
        layout.addWidget(self._table)
        self._add = QPushButton(tr("common.add"))
        self._add.clicked.connect(self._on_add)
        layout.addWidget(self._add)
        self.set_values({})

    # ── Values ──────────────────────────────────────────────────────

    def set_values(self, by_year: dict[int, float]) -> None:
        """Show the years in order; ``changed`` is not emitted."""
        self._filling = True
        self._table.setRowCount(0)
        self._filling = False
        for row, (year, share) in enumerate(sorted(by_year.items())):
            self._table.insertRow(row)
            self._table.setCellWidget(row, 0, self._year_box(int(year)))
            self._table.setCellWidget(row, 1, self._share_box(float(share)))
            remove = QToolButton()
            remove.setText("×")
            remove.setToolTip(tr("common.remove"))
            remove.setAccessibleName(tr("common.remove"))
            remove.clicked.connect(lambda _=False, b=remove: self._on_remove(b))
            self._table.setCellWidget(row, 2, remove)
        rows = self._table.rowCount()
        self._table.setVisible(rows > 0)
        if rows:
            self._table.resizeRowsToContents()
            shown = sum(self._table.rowHeight(r) for r in range(min(rows, _VISIBLE_ROWS)))
            self._table.setFixedHeight(
                shown + self._table.horizontalHeader().sizeHint().height()
                + 2 * self._table.frameWidth())

    def values(self) -> dict[int, float]:
        """``{year: share}`` in the order of the years."""
        by_year = {}
        for row in range(self._table.rowCount()):
            year, share = (self._table.cellWidget(row, c) for c in (0, 1))
            exact = share.property("exact")
            by_year[year.property("year")] = (
                exact if round(exact, share.decimals()) == share.value() else share.value())
        return dict(sorted(by_year.items()))

    def _year_box(self, year: int) -> QSpinBox:
        box = QSpinBox()
        box.setRange(1000, 9999)
        box.setValue(year)
        box.setProperty("year", year)       # the last one accepted
        box.editingFinished.connect(lambda: self._on_year(box))
        return box

    def _share_box(self, share: float) -> QDoubleSpinBox:
        box = QDoubleSpinBox()
        box.setRange(0, 1)
        box.setDecimals(3)
        box.setSingleStep(0.05)
        box.setValue(share)
        # A share with more digits than the box shows keeps them until edited
        box.setProperty("exact", share)
        box.editingFinished.connect(self._on_share)
        return box

    # ── Edits ───────────────────────────────────────────────────────

    def _on_share(self) -> None:
        if not self._filling:
            self.changed.emit()

    def _on_year(self, box: QSpinBox) -> None:
        if self._filling:
            return
        year, former = box.value(), box.property("year")
        if year == former:
            return
        if year in self.values():
            box.setValue(former)
            QToolTip.showText(box.mapToGlobal(box.rect().bottomLeft()),
                              tr("year_share_table.taken", year=year), box)
            return
        box.setProperty("year", year)
        self.changed.emit()

    def _on_add(self) -> None:
        by_year = self.values()
        last = max(by_year, default=None)
        year = min((self.first_year if last is None else last) + _STEP, 9999)
        if year in by_year:
            return
        by_year[year] = self.first_share if last is None else by_year[last]
        self.set_values(by_year)
        self.changed.emit()
        row = list(self.values()).index(year)
        box = self._table.cellWidget(row, 0)
        self._table.scrollToBottom()
        box.setFocus()
        box.selectAll()

    def _on_remove(self, button: QToolButton) -> None:
        for row in range(self._table.rowCount()):
            if self._table.cellWidget(row, 2) is button:
                by_year = self.values()
                del by_year[self._table.cellWidget(row, 0).property("year")]
                self.set_values(by_year)
                self.changed.emit()
                return
