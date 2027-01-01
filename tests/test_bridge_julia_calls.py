"""How the bridge reaches Julia for a dispatch window.

A window needs Julia functions and types by name. Each name is evaluated
once per run (``jl_once``) and values cross in whole arrays, with no data
written into Julia code.
"""

import sys
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_battery_soc_carryover import _system  # noqa: E402


def _window(boundary):
    from esfex.bridge.adapters import PowerSystemAdapter

    ps = PowerSystemAdapter(
        config=_system("bus_2"), demand=np.full((4, 2), 30.0), hours=4,
        num_nodes=2, year=2025, base_year=2025, mode="economic_dispatch",
        boundary_conditions=boundary,
    )
    ps.build_model()
    assert ps.solve() == 1
    return ps.get_solution_values()


@pytest.mark.julia
def test_a_later_window_evaluates_no_julia_code():
    from esfex.bridge.julia_setup import get_julia

    soc = np.zeros((1, 3))
    soc[0, 2] = 12.0
    boundary = {"battery_soc": soc, "gen_output_prev": np.full((1, 3), 5.0)}
    first = _window(boundary)

    jl = get_julia()
    seval = type(jl).seval
    evaluated = []

    def spy(self, code, *args, **kwargs):
        evaluated.append(code)
        return seval(self, code, *args, **kwargs)

    with patch.object(type(jl), "seval", spy):
        second = _window(boundary)
    assert evaluated == []
    np.testing.assert_allclose(second["bat_soc"], first["bat_soc"])


@pytest.mark.julia
def test_a_unit_by_bus_matrix_crosses_with_every_entry():
    from esfex.bridge.adapters import _UNIT_BUS_DICT
    from esfex.bridge.converters import py_to_julia_matrix
    from esfex.bridge.julia_setup import get_julia, jl_once

    a = np.array([[0.0, 1.5, -2.0], [7.0, 0.0, 3.25]])
    d = jl_once(get_julia(), _UNIT_BUS_DICT)(py_to_julia_matrix(a))
    assert sorted(d.keys()) == [1, 2]
    for g in range(2):
        assert sorted(d[g + 1].keys()) == [1, 2, 3]  # zeros included
        for b in range(3):
            assert d[g + 1][b + 1] == a[g, b]


@pytest.mark.julia
def test_reserve_requirement_keeps_the_nodes_that_have_one():
    from esfex.bridge.adapters import _build_reserve_requirement_dict

    d = _build_reserve_requirement_dict([0.0, 5.0, "x", 2.5, -1.0])
    assert {int(k): float(v) for k, v in d.items()} == {2: 5.0, 4: 2.5}
    assert len(_build_reserve_requirement_dict([])) == 0
    assert len(_build_reserve_requirement_dict([0.0, 0.0])) == 0


@pytest.mark.julia
def test_reactive_limits_by_generator_position():
    from esfex.bridge.adapters import _build_gen_q_limits, _build_gen_q_limits_min

    sysc = SimpleNamespace(generators={
        "a": SimpleNamespace(q_max_mvar=[], q_min_mvar=[]),
        "b": SimpleNamespace(q_max_mvar=[30, 12.5], q_min_mvar=[-10, 0]),
    })
    q_max, q_min = _build_gen_q_limits(sysc), _build_gen_q_limits_min(sysc)
    assert [int(k) for k in q_max.keys()] == [2]
    assert list(q_max[2]) == [30.0, 12.5]
    assert list(q_min[2]) == [-10.0, 0.0]
    empty = SimpleNamespace(generators={"a": SimpleNamespace(q_max_mvar=[], q_min_mvar=[])})
    assert len(_build_gen_q_limits(empty)) == 0


@pytest.mark.julia
def test_nested_lists_cross_as_vectors_of_vectors():
    from esfex.bridge.adapters import _py_nested_list_to_julia_vec_vec
    from esfex.bridge.julia_setup import get_julia

    jl = get_julia()
    ints = _py_nested_list_to_julia_vec_vec(jl, [[1, 2, 3], [], [7]], "Int")
    assert str(jl.typeof(ints)) == "Vector{Vector{Int64}}"
    assert [list(v) for v in ints] == [[1, 2, 3], [], [7]]
    floats = _py_nested_list_to_julia_vec_vec(jl, [[0.25, 0.75]], "Float64")
    assert str(jl.typeof(floats)) == "Vector{Vector{Float64}}"
    assert [list(v) for v in floats] == [[0.25, 0.75]]
