"""A test's widgets end with the test.

Forms built without a parent and kept alive by their model's signals
outlived their tests; PySide deleted them only when Python shut down, and
with PySide6 6.12 that deletion crashed the test process after the summary
(exit code 139 on every CI runner). conftest now deletes, after each test,
the parentless widgets the test opened, and keeps those open before it.
"""

import pytest

pytest.importorskip("PySide6")

import shiboken6  # noqa: E402
from conftest import _open_widgets, delete_widgets_opened_since  # noqa: E402


def test_a_widget_the_test_opened_is_deleted_and_an_older_one_kept(qapp):
    from PySide6.QtCore import QObject, Signal
    from PySide6.QtWidgets import QComboBox, QWidget

    class Model(QObject):
        changed = Signal()

    older = QWidget()
    before = set(_open_widgets())
    model = Model()
    form = QWidget()
    QComboBox(form)
    model.changed.connect(form.update)      # the model keeps the form alive

    delete_widgets_opened_since(before)

    assert not shiboken6.isValid(form)
    assert shiboken6.isValid(older)
