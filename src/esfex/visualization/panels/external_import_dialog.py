"""The window of File > Import from Another Tool.

The user picks the tool the model comes from and the model's file (a CSV
folder by one of its files); "Next" accepts, and the main window then
reads the model and opens that tool's import window
(:mod:`~esfex.visualization.panels.pypsa_import_dialog`,
:mod:`~esfex.visualization.panels.osemosys_import_dialog`).
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from esfex.visualization.i18n import tr

_T = "external_import."

# Each tool: its key, the label of the list and the file picker's filter
TOOLS = (
    ("pypsa", _T + "tool_pypsa", "messages.filter_pypsa"),
    ("osemosys", _T + "tool_osemosys", "messages.filter_osemosys"),
)


class ExternalImportDialog(QDialog):
    """The tool and the model's file; :meth:`tool` and :meth:`source` once
    accepted."""

    def __init__(self, parent=None, tool: str = "", source: str = ""):
        super().__init__(parent)
        self.setWindowTitle(tr(_T + "title"))
        self.setMinimumWidth(520)

        self.tool_combo = QComboBox()
        for key, label, _ in TOOLS:
            self.tool_combo.addItem(tr(label), key)
        index = self.tool_combo.findData(tool)
        self.tool_combo.setCurrentIndex(max(index, 0))

        self.path = QLineEdit(source)
        self.path.setToolTip(tr(_T + "model_tip"))
        self.path.textChanged.connect(self._update)
        browse = QPushButton(tr("common.browse"))
        browse.clicked.connect(self._browse)
        row = QHBoxLayout()
        row.addWidget(self.path, 1)
        row.addWidget(browse)

        form = QFormLayout()
        form.addRow(tr(_T + "tool"), self.tool_combo)
        form.addRow(tr(_T + "model"), row)

        self.next_button = QPushButton(tr(_T + "next"))
        self.next_button.setDefault(True)
        self.next_button.clicked.connect(self.accept)
        cancel = QPushButton(tr("common.cancel"))
        cancel.clicked.connect(self.reject)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(cancel)
        buttons.addWidget(self.next_button)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addStretch(1)
        layout.addLayout(buttons)
        self._update()

    def tool(self) -> str:
        """The chosen tool's key: ``pypsa`` or ``osemosys``."""
        return self.tool_combo.currentData()

    def source(self) -> str:
        """The model's file or folder."""
        return self.path.text().strip()

    def _update(self) -> None:
        src = self.source()
        self.next_button.setEnabled(bool(src) and Path(src).exists())

    def _browse(self) -> None:
        filt = next(f for key, _, f in TOOLS if key == self.tool())
        start = str(Path(self.source()).parent) if self.source() else ""
        path, _ = QFileDialog.getOpenFileName(self, tr(_T + "title"), start, tr(filt))
        if path:
            self.path.setText(path)
