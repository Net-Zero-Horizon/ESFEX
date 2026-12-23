"""Reusable control: pick a country, with its waters, as a workflow domain.

The countries are Natural Earth's 1:10m ones, those of ``esfex grid fetch
--country``. The file is read (and downloaded the first time) in a thread, and
only once the user opens the list, so a wizard costs nothing offline.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QCompleter,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
)

from esfex.visualization.i18n import get_language, tr


class _CountryWorker(QThread):
    """Runs *job* off the GUI thread."""

    done = Signal(object, object, str)  # (key, result, error)

    def __init__(self, key, job):
        super().__init__()
        self._key, self._job = key, job

    def run(self):
        try:
            result = self._job()
        except Exception as exc:
            self.done.emit(self._key, None, str(exc) or type(exc).__name__)
        else:
            self.done.emit(self._key, result, "")


class _CountryCombo(QComboBox):
    """A searchable list that says when it is first used."""

    needed = Signal()
    entered = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.completer().setFilterMode(Qt.MatchFlag.MatchContains)
        self.completer().setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        # The longest name must not set the width of the page
        self.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(20)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.lineEdit().textEdited.connect(lambda _text: self.needed.emit())

    def showPopup(self):  # noqa: N802
        self.needed.emit()
        if self.count():
            super().showPopup()

    def keyPressEvent(self, event):  # noqa: N802
        # Left to the dialog, Enter would press its default button
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            event.accept()
            self.entered.emit()
            return
        super().keyPressEvent(event)


class CountryDomainControl(QGroupBox):
    """Emits ``picked(region, label, outline)`` with the
    :class:`~esfex.api.grid.Region` of the chosen country, and
    ``failed(label, outline)`` when it could not be loaded. *outline* is the
    one given to :meth:`load`, or ``None``."""

    picked = Signal(object, str, object)
    failed = Signal(str, object)

    def __init__(self, parent=None):
        super().__init__(tr("domain.country_group"), parent)
        self._workers: list[_CountryWorker] = []
        self._listing = False
        self._open_when_listed = False
        self._request = 0      # the last country asked for; earlier ones are dropped
        self._loading = False

        lay = QVBoxLayout(self)
        row = QHBoxLayout()
        self._combo = _CountryCombo()
        self._combo.lineEdit().setPlaceholderText(tr("domain.country_search"))
        self._combo.needed.connect(self._load_list)
        self._combo.entered.connect(self._on_apply)
        self._combo.editTextChanged.connect(self._update_button)
        row.addWidget(self._combo, 1)
        self._btn = QPushButton(tr("common.apply"))
        self._btn.setEnabled(False)
        self._btn.clicked.connect(self._on_apply)
        row.addWidget(self._btn)
        lay.addLayout(row)
        self._note = QLabel("")
        self._note.setWordWrap(True)
        self._note.setVisible(False)
        lay.addWidget(self._note)

    # ── The list ──

    def _load_list(self):
        if self._listing or self._combo.count():
            return
        self._listing = True
        self._open_when_listed = not self._combo.currentText()
        self._say(tr("domain.country_loading_list"))
        lang = get_language()

        def job():
            from esfex.api.grid import countries
            return countries(lang)
        self._start(("list",), job)

    def _fill(self, rows: list):
        typed = self._combo.currentText()
        self._combo.blockSignals(True)
        for r in rows:
            self._combo.addItem(f"{r['name']} ({r['code']})", r["code"])
        self._combo.setCurrentIndex(-1)
        self._combo.setEditText(typed)
        self._combo.blockSignals(False)
        self._update_button()
        if not self._combo.isVisible():
            return
        if typed:
            self._combo.completer().complete()
        elif self._open_when_listed:
            self._combo.showPopup()

    def _chosen(self) -> int:
        """Row of the text in the box: the label, the name or the code."""
        want = self._combo.currentText().strip().casefold()
        if want:
            for i in range(self._combo.count()):
                label, code = self._combo.itemText(i), self._combo.itemData(i)
                name = label[:-len(f" ({code})")]
                if want in (label.casefold(), name.casefold(), code.casefold()):
                    return i
        return -1

    def _update_button(self, *_):
        self._btn.setEnabled(not self._loading and self._chosen() >= 0)

    # ── A country ──

    def _on_apply(self):
        i = self._chosen()
        if i >= 0 and not self._loading:
            self._combo.setCurrentIndex(i)
            self.load(self._combo.itemData(i), self._combo.itemText(i))

    def load(self, code: str, label: str, outline=None):
        """Load the region of a country by code and emit ``picked``."""
        self._request += 1
        self._loading = True
        self._update_button()
        self._say(tr("domain.country_loading").format(name=label))

        def job():
            from esfex.api.grid import region_from_country
            return region_from_country(code)
        self._start(("region", self._request, label, outline), job)

    def drop(self):
        """Forget the country being loaded: another domain was chosen."""
        if self._loading:
            self._request += 1
            self._loading = False
            self._say("")
            self._update_button()

    def stop(self):
        """Stop the threads and wait for them (the wizard closes)."""
        from esfex.visualization.workflows._wizard_utils import stop_thread
        self.drop()
        for w in list(self._workers):
            stop_thread(w)
        self._workers.clear()

    # ── Threads ──

    def _start(self, key, job):
        worker = _CountryWorker(key, job)
        self._workers.append(worker)
        worker.done.connect(self._on_done)
        worker.finished.connect(self._forget_finished)
        worker.start()

    def _forget_finished(self):
        self._workers = [w for w in self._workers if not w.isFinished()]

    def _on_done(self, key, result, error: str):
        if key[0] == "list":
            self._listing = False
            if not self._loading:
                self._say(tr("domain.country_failed").format(error=error) if error else "")
            if not error:
                self._fill(result)
            return
        _, request, label, outline = key
        if request != self._request:
            return
        self._loading = False
        self._update_button()
        if error:
            self._say(tr("domain.country_failed").format(error=error))
            self.failed.emit(label, outline)
        else:
            self._say("")
            self.picked.emit(result, label, outline)

    def _say(self, text: str):
        self._note.setText(text)
        self._note.setVisible(bool(text))
