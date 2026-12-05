"""Simple undo/redo stack using pickle snapshots."""

from __future__ import annotations

import io
import pickle
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from esfex.visualization.data.gui_model import GuiSystemState

_PICKLE_PROTOCOL = pickle.HIGHEST_PROTOCOL

# A list of at least this many floats is an hourly series (a node's demand:
# 8760 values a year). The state replaces such a list whole and never edits
# it in place, so the snapshots share it instead of each holding a copy.
_SHARED_MIN_LEN = 1000


class _Pickler(pickle.Pickler):
    """Pickles the state, leaving each hourly series in ``table``."""

    def __init__(self, f, table: dict, used: set):
        super().__init__(f, _PICKLE_PROTOCOL)
        self._table = table
        self._used = used

    def persistent_id(self, obj):
        if (type(obj) is list and len(obj) >= _SHARED_MIN_LEN
                and type(obj[0]) is float):
            key = id(obj)
            self._table[key] = obj
            self._used.add(key)
            return key
        return None


class _Unpickler(pickle.Unpickler):
    def __init__(self, f, table: dict):
        super().__init__(f)
        self._table = table

    def persistent_load(self, pid):
        return self._table[pid]


class UndoStack:
    """Snapshot-based undo/redo for the GUI state.

    Snapshots are stored as pickle byte blobs — serialization is ~4×
    faster than ``copy.deepcopy`` and deserialization only happens on
    undo/redo (which is infrequent). The hourly series (lists of at least
    ``_SHARED_MIN_LEN`` floats) are not in the blobs: the snapshots share
    them through a table that keeps each one while a snapshot refers to it.
    Copied into every snapshot, the 88 demand series of 219,000 values of a
    Caribbean system took a scripted rebuild to 9.5 GB.
    """

    def __init__(self, max_depth: int = 50):
        # Snapshots as (blob, ids of the series it refers to)
        self._stack: list[tuple[bytes, frozenset]] = []
        self._redo: list[tuple[bytes, frozenset]] = []
        self._max = max_depth
        self._series: dict[int, list] = {}

    def _dump(self, state: "GuiSystemState") -> tuple[bytes, frozenset]:
        buf, used = io.BytesIO(), set()
        _Pickler(buf, self._series, used).dump(state)
        return buf.getvalue(), frozenset(used)

    def _load(self, snap: tuple[bytes, frozenset]) -> "GuiSystemState":
        return _Unpickler(io.BytesIO(snap[0]), self._series).load()

    def _prune(self) -> None:
        """Drop the series no snapshot refers to any more."""
        live = set().union(*(s[1] for s in self._stack), *(s[1] for s in self._redo))
        for key in [k for k in self._series if k not in live]:
            del self._series[key]

    def push(self, state: "GuiSystemState"):
        """Save a snapshot of the current state."""
        self._stack.append(self._dump(state))
        if len(self._stack) > self._max:
            self._stack.pop(0)
        self._redo.clear()
        self._prune()

    def undo(self, current: "GuiSystemState") -> "GuiSystemState | None":
        """Undo to the previous state, returning it (or None if empty)."""
        if not self._stack:
            return None
        self._redo.append(self._dump(current))
        restored = self._load(self._stack.pop())
        self._prune()
        return restored

    def redo(self, current: "GuiSystemState") -> "GuiSystemState | None":
        """Redo to the next state, returning it (or None if empty)."""
        if not self._redo:
            return None
        self._stack.append(self._dump(current))
        restored = self._load(self._redo.pop())
        self._prune()
        return restored

    @property
    def can_undo(self) -> bool:
        return len(self._stack) > 0

    @property
    def can_redo(self) -> bool:
        return len(self._redo) > 0
