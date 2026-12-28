"""How the flows of a solved window cross from Julia to Python.

A window has a vector of flows for every line and for every pair of buses.
They cross in one matrix each, and the arrays are its rows: the same numbers,
pairs and order as the vectors give one by one.
"""

import sys

import numpy as np
import pytest

from esfex.bridge.converters import (
    convert_index_julia_to_py,
    julia_pair_vectors_to_py,
    julia_to_py_array,
    julia_vectors_to_py,
)

sys.path.insert(0, "tests")
from test_battery_soc_carryover import _system  # noqa: E402


def test_python_vectors_are_converted_one_by_one():
    got = julia_vectors_to_py([[1.0, 2.0], [3.0]])
    assert [a.tolist() for a in got] == [[1.0, 2.0], [3.0]]
    assert julia_vectors_to_py([]) == []
    pairs = julia_pair_vectors_to_py({(1, 2): [1.0, 2.0], (3, 1): [4.0, 5.0]})
    assert list(pairs) == [(0, 1), (2, 0)]
    assert pairs[(2, 0)].tolist() == [4.0, 5.0]
    assert julia_pair_vectors_to_py({}) == {}


@pytest.mark.julia
def test_vectors_of_one_length_cross_as_the_rows_of_one_matrix():
    from esfex.bridge.julia_setup import get_julia

    jl = get_julia()
    vectors = jl.seval("[[1.5, 2.5, 3.5], [4.0, -5.0, 6.0], [0.0, 0.1, 0.2], [7.0, NaN, 9.0]]")
    got = julia_vectors_to_py(vectors)
    one_by_one = [julia_to_py_array(v) for v in vectors]
    assert len(got) == len(one_by_one) == 4
    for a, b in zip(got, one_by_one):
        assert a.dtype == b.dtype and a.shape == b.shape == (3,)
        assert np.array_equal(a, b, equal_nan=True)
    # One matrix: the arrays are rows of the same block of memory
    assert all(a.base is got[0].base and a.base is not None for a in got)
    assert julia_vectors_to_py(jl.seval("Vector{Float64}[]")) == []
    assert [a.tolist() for a in julia_vectors_to_py(jl.seval("[[1.0]]"))] == [[1.0]]


@pytest.mark.julia
def test_vectors_of_other_lengths_cross_one_by_one():
    from esfex.bridge.julia_setup import get_julia

    jl = get_julia()
    got = julia_vectors_to_py(jl.seval("[[1.0, 2.0], [3.0], Float64[]]"))
    assert [a.tolist() for a in got] == [[1.0, 2.0], [3.0], []]
    pairs = julia_pair_vectors_to_py(jl.seval("Dict((1, 2) => [1.0, 2.0], (2, 3) => [3.0])"))
    assert {k: v.tolist() for k, v in pairs.items()} == {(0, 1): [1.0, 2.0], (1, 2): [3.0]}


@pytest.mark.julia
def test_flows_by_pair_keep_their_pairs_and_their_order():
    from esfex.bridge.julia_setup import get_julia

    jl = get_julia()
    flows = jl.seval(
        "Dict((i, j) => [10.0 * i + j, -1.0 * i, 0.5 * j] for i in 1:7 for j in 1:7 if i != j)")
    got = julia_pair_vectors_to_py(flows)
    one_by_one = {
        (convert_index_julia_to_py(key[0]), convert_index_julia_to_py(key[1])):
        julia_to_py_array(value) for key, value in flows.items()}
    assert list(got) == list(one_by_one) and len(got) == 42
    for pair, values in one_by_one.items():
        assert all(type(i) is int for i in pair)
        assert got[pair].dtype == values.dtype and np.array_equal(got[pair], values)
    assert julia_pair_vectors_to_py(jl.seval("Dict{Tuple{Int,Int}, Vector{Float64}}()")) == {}


@pytest.mark.julia
def test_a_solved_window_gives_the_flows_its_vectors_hold():
    from esfex.bridge.adapters import PowerSystemAdapter
    from esfex.bridge.julia_setup import get_esfex_module

    ps = PowerSystemAdapter(
        config=_system("bus_2"), demand=np.full((4, 2), 30.0), hours=4,
        num_nodes=2, year=2025, base_year=2025, mode="economic_dispatch")
    ps.build_model()
    assert ps.solve() == 1
    result = ps.get_solution_values()
    jl_result = get_esfex_module().extract_solution(ps._jl_model, ps._jl_vars, ps._jl_input)

    by_line = [julia_to_py_array(v) for v in jl_result.power_flow_by_line]
    assert len(result["power_flow_by_line"]) == len(by_line) > 0
    for got, values in zip(result["power_flow_by_line"], by_line):
        assert got.shape == values.shape == (4,) and np.array_equal(got, values)
    by_pair = {(int(key[0]) - 1, int(key[1]) - 1): julia_to_py_array(value)
               for key, value in jl_result.power_flow.items()}
    assert list(result["power_flow"]) == list(by_pair) and by_pair
    for pair, values in by_pair.items():
        assert np.array_equal(result["power_flow"][pair], values)
