"""Unit profiles ``[hours × nodes]`` that are the same at every node.

A unit's profile file (availability, inflow) has one column per node, or a
single column that holds wherever the unit stands. A single column is kept
once: the array a reader returns repeats it along the nodes without copying
it (a read-only ``numpy.broadcast_to`` view), so it indexes and slices as
``[hours × nodes]`` and takes the memory of one column. A unit present at
many nodes, or a system with many nodes and one unit per node, would
otherwise hold nodes × hours values per unit for hours values of content.

An operation that builds a new array from such a view (a window that wraps
around, an average over the hours) would lay it out in full.
:func:`columnwise` applies it to the single column instead. The Julia side
keeps the column the same way (``UnitProfile``).
"""

from __future__ import annotations

from typing import Callable, Optional

import numpy as np


def uniform_profile(column: np.ndarray, num_nodes: int) -> np.ndarray:
    """``[hours × num_nodes]`` with *column* (``hours`` values) at every node,
    read-only, in the memory of the column."""
    col = np.asarray(column, dtype=float).reshape(-1, 1)
    return np.broadcast_to(col, (col.shape[0], int(num_nodes)))


def uniform_column(profile) -> Optional[np.ndarray]:
    """The column ``[hours × 1]`` of a profile built by
    :func:`uniform_profile` (or with a single column), else None.

    Such a view has no step along its nodes (``strides[1] == 0``): all its
    columns are one. Rows cut from it (``profile[a:b]``) keep that.
    """
    if not isinstance(profile, np.ndarray) or profile.ndim != 2 or profile.shape[1] == 0:
        return None
    if profile.shape[1] == 1 or profile.strides[1] == 0:
        return profile[:, :1]
    return None


def columnwise(profile: np.ndarray, fn: Callable[[np.ndarray], np.ndarray]) -> np.ndarray:
    """``fn(profile)`` for an *fn* that treats every column alike (cut, roll or
    average the hours, clip the values). A profile with one column for every
    node comes back as one: *fn* sees the column ``[hours × 1]``.
    """
    col = uniform_column(profile)
    if col is None or profile.shape[1] == 1:
        return fn(profile)
    return uniform_profile(fn(col), profile.shape[1])


def with_nodes(profile: np.ndarray, num_nodes: int, columns: Callable[[np.ndarray], np.ndarray]) -> np.ndarray:
    """*profile* on another node set of *num_nodes* nodes: still one column
    when it has one for every node, else ``columns(profile)``."""
    col = uniform_column(profile)
    if col is None or profile.shape[1] == 1:
        return columns(profile)
    return uniform_profile(col, num_nodes)
