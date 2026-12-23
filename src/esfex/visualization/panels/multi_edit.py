"""Utility helpers for multi-element editing with mixed-value display."""

from __future__ import annotations

from typing import Any, Sequence

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QCheckBox, QComboBox, QDoubleSpinBox, QLineEdit, QSpinBox

from esfex.visualization.i18n import tr


_MIXED = object()  # Sentinel indicating values differ across elements


def collect_attr(instances: Sequence, attr: str) -> Any:
    """Return the common value if all instances share it, else ``_MIXED``."""
    vals: set = set()
    for inst in instances:
        v = getattr(inst, attr, None)
        # Convert unhashable types
        if isinstance(v, list):
            v = tuple(v)
        elif isinstance(v, dict):
            v = tuple(sorted(v.items()))
        vals.add(v)
    if len(vals) == 1:
        v = vals.pop()
        # Convert back
        if isinstance(v, tuple):
            # Check if it was a dict
            try:
                return dict(v)
            except (TypeError, ValueError):
                return list(v)
        return v
    return _MIXED


def is_mixed(val: Any) -> bool:
    """Check if a value is the _MIXED sentinel."""
    return val is _MIXED


# ── Combo boxes with internal values ──────────────────────────────


def add_choices(combo: QComboBox, choices) -> None:
    """Add ``(value, label)`` items: *label* is shown, *value* kept as item data."""
    for value, label in choices:
        combo.addItem(label, value)


def combo_value(combo: QComboBox) -> Any:
    """Internal value of the current item: its item data, else its text."""
    data = combo.currentData()
    return combo.currentText() if data is None else data


def find_value(combo: QComboBox, value: Any) -> int:
    """Index of the item whose data (or, failing that, text) is *value*."""
    if value is None:
        return -1
    idx = combo.findData(value)
    return idx if idx >= 0 else combo.findText(str(value))


def select_value(combo: QComboBox, value: Any) -> bool:
    """Select the item for *value* (see :func:`find_value`); False if absent."""
    idx = find_value(combo, value)
    if idx >= 0:
        combo.setCurrentIndex(idx)
    return idx >= 0


# A unit's life extension (None = the system's setting) and its combo value
LIFE_EXTENSION_KEYS = {None: "system", True: "on", False: "off"}
LIFE_EXTENSION_VALUES = {key: value for value, key in LIFE_EXTENSION_KEYS.items()}


def life_extension_combo(tooltip: str) -> QComboBox:
    """Combo for a unit's life extension: as the system, yes or no."""
    combo = QComboBox()
    add_choices(combo, [(key, tr(f"life_extension.{key}"))
                        for key in LIFE_EXTENSION_KEYS.values()])
    combo.setToolTip(tooltip)
    return combo


def load_life_extension(combo: QComboBox, instances: Sequence) -> None:
    """Show the instances' common life-extension setting, or the mixed state."""
    value = collect_attr(instances, "life_extension")
    set_widget_value(combo, value if is_mixed(value) else LIFE_EXTENSION_KEYS[value])


def store_life_extension(combo: QComboBox, instances: Sequence) -> None:
    """Write the combo's setting to the instances unless it shows mixed values."""
    if widget_is_mixed(combo):
        return
    value = LIFE_EXTENSION_VALUES[combo.currentData()]
    for inst in instances:
        inst.life_extension = value


# ── Check boxes ───────────────────────────────────────────────────


def load_flag(box: QCheckBox, instances: Sequence, attr: str) -> None:
    """Show the instances' common flag, or the partial state if they differ."""
    flags = {bool(getattr(inst, attr)) for inst in instances}
    box.setTristate(len(flags) > 1)
    box.setCheckState(Qt.PartiallyChecked if len(flags) > 1
                      else Qt.Checked if flags.pop() else Qt.Unchecked)


def store_flag(box: QCheckBox, instances: Sequence, attr: str) -> None:
    """Write the flag to the instances unless the box shows mixed values."""
    if box.checkState() == Qt.PartiallyChecked:
        return
    box.setTristate(False)
    for inst in instances:
        setattr(inst, attr, box.isChecked())


# ── Widget setters ────────────────────────────────────────────────


def set_widget_value(widget, val: Any) -> None:
    """Set *widget* to *val*, or to the mixed state if ``val is _MIXED``."""
    if val is _MIXED:
        set_mixed(widget)
        return

    if isinstance(widget, QLineEdit):
        widget.setPlaceholderText("")
        widget.setText(val if isinstance(val, str) else str(val))
    elif isinstance(widget, (QDoubleSpinBox, QSpinBox)):
        _clear_mixed_spinbox(widget)
        if val is not None:
            widget.setValue(val)
        else:
            widget.setValue(widget.minimum())
    elif isinstance(widget, QComboBox):
        _clear_mixed_combo(widget)
        select_value(widget, val)


def set_mixed(widget) -> None:
    """Put *widget* into 'mixed values' display state."""
    if isinstance(widget, QLineEdit):
        widget.clear()
        widget.setPlaceholderText(tr("multi_edit.mixed_values"))
    elif isinstance(widget, (QDoubleSpinBox, QSpinBox)):
        if widget.property("_real_min") is None:
            widget.setProperty("_real_min", widget.minimum())
        widget.setSpecialValueText(tr("multi_edit.mixed"))
        real_min = widget.property("_real_min")
        widget.setMinimum(real_min - 1)
        widget.setValue(widget.minimum())
    elif isinstance(widget, QComboBox):
        if not widget.property("_has_mixed"):
            widget.blockSignals(True)
            widget.insertItem(0, tr("multi_edit.mixed"))
            widget.setProperty("_has_mixed", True)
            widget.blockSignals(False)
        widget.blockSignals(True)
        widget.setCurrentIndex(0)
        widget.blockSignals(False)


def _clear_mixed_spinbox(sb) -> None:
    """Restore spinbox from mixed state if needed."""
    real_min = sb.property("_real_min")
    if real_min is not None:
        sb.setMinimum(real_min)
        sb.setProperty("_real_min", None)
        sb.setSpecialValueText("")


def _clear_mixed_combo(cb) -> None:
    """Remove the '-- mixed --' placeholder item from a combo box."""
    if cb.property("_has_mixed"):
        cb.blockSignals(True)
        cb.removeItem(0)
        cb.setProperty("_has_mixed", False)
        cb.blockSignals(False)


# ── Widget query ──────────────────────────────────────────────────


def widget_is_mixed(widget) -> bool:
    """Return True if *widget* is currently showing the mixed-values state."""
    if isinstance(widget, QLineEdit):
        return (
            widget.text() == ""
            and widget.placeholderText() == tr("multi_edit.mixed_values")
        )
    if isinstance(widget, (QDoubleSpinBox, QSpinBox)):
        return (
            widget.property("_real_min") is not None
            and widget.value() == widget.minimum()
        )
    if isinstance(widget, QComboBox):
        return (
            bool(widget.property("_has_mixed"))
            and widget.currentIndex() == 0
        )
    return False
