"""A unit profile with one column is kept as one column.

A profile file with a single column holds at every node. It was copied to
every node on reading (hours × nodes values per unit for hours values of
content) and again, in full, into each Julia struct. It is now one column in
Python (a read-only view that reads as ``[hours × nodes]``) and in Julia
(``UnitProfile``).
"""

import numpy as np
import pytest

from esfex.bridge.adapters import PowerSystemAdapter
from esfex.bridge.converters import expand_node_to_bus_matrix
from esfex.io.demand import load_availability_profile, load_inflow_profile
from esfex.runner import (
    _profile_year_block,
    _profiles_with_zone_nodes,
    _system_profile_loader,
)
from esfex.utils.profiles import columnwise, uniform_column, uniform_profile, with_nodes
from esfex.utils.temporal import aggregate_to_resolution

H = 8760


def _is_one_column(profile) -> bool:
    return uniform_column(profile) is not None and profile.strides[1] == 0


def _stored_bytes(profile) -> int:
    """Bytes of the array that owns *profile*'s memory."""
    while isinstance(profile.base, np.ndarray):
        profile = profile.base
    return profile.nbytes


# ── the view ────────────────────────────────────────────────────────────────

def test_uniform_profile_reads_as_a_matrix_in_the_memory_of_a_column():
    col = np.arange(6, dtype=float)
    p = uniform_profile(col, 500)
    assert p.shape == (6, 500)
    np.testing.assert_array_equal(p, np.tile(col[:, None], (1, 500)))
    assert _stored_bytes(p) == col.nbytes
    assert not p.flags.writeable
    with pytest.raises(ValueError):
        p[0, 0] = 1.0


def test_uniform_column_only_for_a_profile_with_one_column():
    p = uniform_profile(np.arange(4.0), 3)
    np.testing.assert_array_equal(uniform_column(p), np.arange(4.0)[:, None])
    # rows cut from it are still one column
    np.testing.assert_array_equal(uniform_column(p[1:3]), [[1.0], [2.0]])
    assert uniform_column(np.ones((4, 1))) is not None
    # a matrix whose columns happen to be equal is not: it holds every column
    assert uniform_column(np.ones((4, 3))) is None
    assert uniform_column(np.ones(4)) is None
    assert uniform_column(None) is None


def test_columnwise_keeps_one_column_and_matches_the_full_matrix():
    col = np.linspace(0.0, 1.0, 12)
    p = uniform_profile(col, 7)
    dense = np.array(p)

    def wrapped_window(a):
        return np.concatenate([a[9:], a[:3]])

    out = columnwise(p, wrapped_window)
    assert _is_one_column(out) and out.shape == (6, 7)
    np.testing.assert_array_equal(out, wrapped_window(dense))
    # a matrix with a column per node goes through as it is
    np.testing.assert_array_equal(columnwise(dense, wrapped_window), wrapped_window(dense))
    assert uniform_column(columnwise(dense, wrapped_window)) is None


def test_with_nodes_widens_one_column_without_laying_it_out():
    p = uniform_profile(np.arange(3.0), 2)
    wide = with_nodes(p, 5, lambda a: pytest.fail("one column needs no layout"))
    assert _is_one_column(wide) and wide.shape == (3, 5)
    dense = np.arange(6.0).reshape(3, 2)
    np.testing.assert_array_equal(
        with_nodes(dense, 3, lambda a: np.hstack([a, a[:, :1]])),
        [[0, 1, 0], [2, 3, 2], [4, 5, 4]])


def test_aggregate_to_resolution_averages_the_column():
    col = np.arange(24, dtype=float)
    p = uniform_profile(col, 9)
    out = aggregate_to_resolution(p, 3)
    assert _is_one_column(out) and out.shape == (8, 9)
    np.testing.assert_allclose(out, aggregate_to_resolution(np.array(p), 3))


# ── the readers ─────────────────────────────────────────────────────────────

def test_one_column_file_is_read_as_one_column(tmp_path):
    f = tmp_path / "pv.csv"
    values = np.linspace(-0.2, 1.3, H)
    np.savetxt(f, values, delimiter=",")
    a = load_availability_profile(f, num_nodes=400)
    assert a.shape == (H, 400)
    assert _is_one_column(a)
    assert _stored_bytes(a) == H * 8         # not 400 columns
    np.testing.assert_allclose(a[:, 0], np.clip(values, 0.0, 1.0))
    np.testing.assert_array_equal(a[:, 399], a[:, 0])


def test_one_column_file_at_the_master_resolution_is_one_column(tmp_path):
    f = tmp_path / "pv.csv"
    values = np.linspace(0.0, 1.0, H)
    np.savetxt(f, values, delimiter=",")
    a = load_availability_profile(f, temporal_resolution_hours=4, num_nodes=50)
    assert a.shape == (H // 4, 50) and _is_one_column(a)
    np.testing.assert_allclose(a[:, 7], values.reshape(-1, 4).mean(axis=1))


def test_file_with_a_column_per_node_is_read_as_given(tmp_path):
    f = tmp_path / "wind.csv"
    values = np.random.default_rng(1).random((H, 3))
    np.savetxt(f, values, delimiter=",")
    a = load_availability_profile(f, num_nodes=3)
    assert uniform_column(a) is None
    np.testing.assert_allclose(a, values)


def test_one_column_inflow_file_is_read_as_one_column(tmp_path):
    f = tmp_path / "inflow.csv"
    values = np.linspace(0.0, 80.0, H)
    np.savetxt(f, values, delimiter=",")
    a = load_inflow_profile(f, num_nodes=30)
    assert a.shape == (H, 30) and _is_one_column(a)
    np.testing.assert_allclose(a[:, 29], values)          # flows are not clipped


# ── the runner ──────────────────────────────────────────────────────────────

def _reader(columns):
    """A profile file of *columns* (hours × k), read like _read_node_profile."""
    columns = np.asarray(columns, dtype=float)

    def read(cnt):
        if columns.shape[1] == cnt:
            return columns.copy()
        if columns.shape[1] == 1:
            return uniform_profile(columns, cnt)
        if columns.shape[1] < cnt:
            pad = np.tile(columns[:, -1:], (1, cnt - columns.shape[1]))
            return np.hstack([columns, pad])
        return columns[:, :cnt].copy()

    return read


def test_loader_keeps_one_column_for_a_single_system():
    col = np.arange(5.0)[:, None]
    load = _system_profile_loader({}, 40, _reader(col), fill=1.0)
    a = load("pv", "pv.csv")
    assert a.shape == (5, 40) and _is_one_column(a)
    np.testing.assert_array_equal(a[:, 39], col[:, 0])
    assert load("pv2", "pv.csv") is a            # one read per file


def test_loader_keeps_one_column_across_systems():
    col = np.arange(5.0)[:, None]
    offsets = {"A": 0, "B": 3}
    load = _system_profile_loader(offsets, 8, _reader(col), fill=1.0)
    a = load("A__pv", "pv.csv")
    b = load("B__pv", "pv.csv")
    assert a is b and a.shape == (5, 8) and _is_one_column(a)
    np.testing.assert_array_equal(a[:, 5], col[:, 0])


def test_loader_places_a_column_per_node_at_each_systems_nodes():
    # 2 columns: system A (2 nodes) reads both, system B (3 nodes) reads them
    # padded with the last one
    cols = np.array([[0.1, 0.2], [0.3, 0.4]])
    offsets = {"A": 0, "B": 2}
    load = _system_profile_loader(offsets, 5, _reader(cols), fill=1.0)
    a = load("A__wind", "w.csv")
    np.testing.assert_array_equal(a, [[0.1, 0.2, 1, 1, 1], [0.3, 0.4, 1, 1, 1]])
    b = load("B__wind", "w.csv")
    assert b is a
    np.testing.assert_array_equal(b, [[0.1, 0.2, 0.1, 0.2, 0.2], [0.3, 0.4, 0.3, 0.4, 0.4]])


def test_loader_lays_out_one_column_when_another_system_reads_several():
    # System A has one node and reads the file's first column; system B reads
    # a column per node: the profile is no longer one column
    cols = np.array([[0.1, 0.2], [0.3, 0.4]])
    offsets = {"A": 0, "B": 1}
    load = _system_profile_loader(offsets, 3, _reader(cols), fill=1.0)
    a = load("A__wind", "w.csv")
    np.testing.assert_array_equal(a[:, 0], [0.1, 0.3])
    b = load("B__wind", "w.csv")
    assert uniform_column(b) is None
    np.testing.assert_array_equal(b, [[0.1, 0.1, 0.2], [0.3, 0.3, 0.4]])
    np.testing.assert_array_equal(a[:, 0], [0.1, 0.3])     # A's own node, unchanged


def test_loader_takes_a_full_width_profile_without_copying_it():
    cols = np.random.default_rng(2).random((4, 3))
    read = _reader(cols)
    given = []

    def tracking(cnt):
        given.append(read(cnt))
        return given[-1]

    a = _system_profile_loader({}, 3, tracking, fill=1.0)("wind", "w.csv")
    assert a is given[0]
    np.testing.assert_array_equal(a, cols)


def test_year_block_of_a_one_column_profile_is_one_column():
    two_years = np.concatenate([np.full(H, 0.25), np.full(H, 0.75)])
    p = uniform_profile(two_years, 60)
    for year, value in ((0, 0.25), (1, 0.75), (2, 0.25)):      # wraps around
        block = _profile_year_block(p, year, H)
        assert block.shape == (H, 60) and _is_one_column(block)
        assert block[0, 59] == value and block[-1, 0] == value
    dense = np.array(p)
    np.testing.assert_array_equal(_profile_year_block(dense, 1, H),
                                  _profile_year_block(p, 1, H))


def test_zone_nodes_take_their_reference_nodes_column_for_every_zone():
    dense = np.array([[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]])
    one = uniform_profile(np.array([0.7, 0.8]), 3)
    other = np.ones((2, 9))                                 # another width: left alone
    cache = {"wind": dense, "wind.csv": dense, "pv": one, "odd": other}
    out = _profiles_with_zone_nodes(cache, 3, [2, 0])       # two zones
    np.testing.assert_array_equal(
        out["wind"], [[0.1, 0.2, 0.3, 0.3, 0.1], [0.4, 0.5, 0.6, 0.6, 0.4]])
    assert out["wind.csv"] is out["wind"]                   # still one profile for both keys
    assert out["pv"].shape == (2, 5) and _is_one_column(out["pv"])
    np.testing.assert_array_equal(out["pv"][:, 4], [0.7, 0.8])
    assert out["odd"] is other


# ── the dispatch window ─────────────────────────────────────────────────────

def _adapter(year, base_year, start_hour, hours):
    ps = PowerSystemAdapter.__new__(PowerSystemAdapter)
    ps.year, ps.base_year, ps.start_hour, ps.hours = year, base_year, start_hour, hours
    return ps


@pytest.mark.parametrize("year,start,hours,res", [
    (2025, 0, 48, 1),
    (2026, 100, 24, 1),          # second year of a two-year profile
    (2026, H - 10, 24, 1),       # wraps around the end of the profile
    (2027, 50, 4, 1),            # past the profile: wraps to its first year
    (2026, 300, 8, 3),           # coarser steps
])
def test_window_of_a_one_column_profile_matches_the_full_matrix(year, start, hours, res):
    col = np.random.default_rng(3).random(2 * H)
    p = uniform_profile(col, 25)
    dense = np.array(p)
    ps = _adapter(year, 2025, start, hours)
    out = ps._slice_availability(p, res)
    assert _is_one_column(out)
    np.testing.assert_allclose(out, ps._slice_availability(dense, res))


# ── nodes to buses ──────────────────────────────────────────────────────────

def test_one_column_for_every_node_is_one_column_for_every_bus():
    p = uniform_profile(np.array([0.2, 0.9]), 3)
    out = expand_node_to_bus_matrix(p, [0, 0, 1, 2, 2], default_value=1.0)
    assert out.shape == (2, 5) and _is_one_column(out)
    np.testing.assert_array_equal(out[:, 4], [0.2, 0.9])
    # a bus of no node gets the default value: no longer one column
    out = expand_node_to_bus_matrix(p, [0, 7], default_value=1.0)
    assert uniform_column(out) is None
    np.testing.assert_array_equal(out, [[0.2, 1.0], [0.9, 1.0]])


# ── across the bridge ───────────────────────────────────────────────────────

def _jl_size(x):
    from esfex.bridge.julia_setup import get_julia
    jl = get_julia()
    return int(jl.size(x, 1)), int(jl.size(x, 2))


@pytest.mark.julia
def test_one_column_profile_crosses_the_bridge_as_one_column():
    from esfex.bridge.converters import py_to_julia_profile

    col = np.linspace(0.0, 1.0, 48)
    jp = py_to_julia_profile(uniform_profile(col, 30))
    assert _jl_size(jp) == (48, 30)
    assert _jl_size(jp.data) == (48, 1)                  # the column, once
    assert float(jp[47, 29]) == 1.0 and float(jp[0, 13]) == 0.0

    dense = np.random.default_rng(0).random((4, 3))
    jd = py_to_julia_profile(dense)
    assert _jl_size(jd) == (4, 3) and _jl_size(jd.data) == (4, 3)
    assert float(jd[2, 1]) == dense[2, 1]


@pytest.mark.julia
def test_generator_struct_holds_one_column_per_profile():
    import sys
    sys.path.insert(0, "tests")
    from test_runner import _make_generator

    from esfex.bridge.converters import convert_generator_config

    gen = _make_generator("PV", "Renewable", "Sun", [50.0, 0.0, 20.0])
    col = np.linspace(0.0, 1.0, 24)
    jl_gen = convert_generator_config(gen, uniform_profile(col, 3))
    assert _jl_size(jl_gen.availability) == (24, 3)
    assert _jl_size(jl_gen.availability.data) == (24, 1)
    assert float(jl_gen.availability[23, 2]) == 1.0
    # no inflow: zeros, one column
    assert _jl_size(jl_gen.reservoir_inflow) == (24, 3)
    assert _jl_size(jl_gen.reservoir_inflow.data) == (24, 1)

    # a unit without a profile is available in full: ones, one column
    jl_gen = convert_generator_config(gen)
    assert _jl_size(jl_gen.availability) == (H, 3)
    assert _jl_size(jl_gen.availability.data) == (H, 1)
    assert float(jl_gen.availability[H - 1, 1]) == 1.0

    # on the buses of the nodes it is still one column
    jl_gen = convert_generator_config(gen, uniform_profile(col, 3), bus_to_node=[0, 0, 1, 2],
                                      bus_per_node={0: 2, 1: 1, 2: 1})
    assert _jl_size(jl_gen.availability) == (24, 4)
    assert _jl_size(jl_gen.availability.data) == (24, 1)

    # a column per node arrives as given
    dense = np.random.default_rng(4).random((24, 3))
    jl_gen = convert_generator_config(gen, dense)
    assert _jl_size(jl_gen.availability.data) == (24, 3)
    assert float(jl_gen.availability[5, 2]) == dense[5, 2]
