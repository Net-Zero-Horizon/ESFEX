"""Availability below AVAILABILITY_FLOOR reaches the models as 0: such tiny
coefficients made HiGHS's barrier stall on a representative-day master."""

import numpy as np

from esfex.bridge.converters import (
    AVAILABILITY_FLOOR,
    _storage_availability_matrix,
    availability_for_julia,
)


def test_values_below_the_floor_become_zero():
    a = np.array([[0.0, 1.4e-4], [AVAILABILITY_FLOOR, 0.5], [9.9e-4, 1.0]])
    out = availability_for_julia(a)
    assert out.tolist() == [[0.0, 0.0], [AVAILABILITY_FLOOR, 0.5], [0.0, 1.0]]
    assert a[0, 1] == 1.4e-4          # the input is not changed


def test_a_storage_profile_is_floored_too():
    out = _storage_availability_matrix(np.array([[5e-4], [0.8]]), 1, None)
    assert out.tolist() == [[0.0], [0.8]]


def test_no_storage_profile_stays_empty():
    assert _storage_availability_matrix(None, 3, None).shape == (0, 3)
