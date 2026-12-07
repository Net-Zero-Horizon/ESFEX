"""Investment zones: the synchronous areas a zone must stay inside.

The model side (one site per candidate and zone, shares by build limit, the
zone's limit and capacity-weighted data) is tested in
``src/esfex/julia/test/runtests.jl`` ("investment zones: the candidates of
several nodes decided together").
"""

from types import SimpleNamespace

from esfex.investment_zones import network_islands


def _system(n, *, adjacency=None, lines=(), transformers=()):
    return SimpleNamespace(
        num_nodes=n,
        nodes=SimpleNamespace(nodes_connections=adjacency or []),
        transmission_lines_geo=[
            SimpleNamespace(from_node=i, to_node=j, capacity_mw=cap, current_type=kind)
            for i, j, cap, kind in lines],
        transformers=[SimpleNamespace(from_node=i, to_node=j) for i, j in transformers])


def test_islands_follow_ac_lines_and_transformers():
    system = _system(6, lines=[(0, 1, 100.0, "AC"), (3, 4, None, "AC")],
                     transformers=[(1, 2)])
    assert network_islands(system) == [[0, 1, 2], [3, 4], [5]]


def test_dc_lines_and_lines_without_capacity_do_not_join_areas():
    system = _system(4, lines=[(0, 1, 100.0, "DC"), (1, 2, 0.0, "AC"), (2, 3, 50.0, "AC")])
    assert network_islands(system) == [[0], [1], [2, 3]]


def test_islands_follow_the_adjacency_matrix():
    # 3 nodes, 0-2 joined in one direction of the matrix only
    adjacency = [0.0, 0.0, 30.0,
                 0.0, 0.0, 0.0,
                 0.0, 0.0, 0.0]
    assert network_islands(_system(3, adjacency=adjacency)) == [[0, 2], [1]]
    # A matrix of another size is not a node adjacency: every node alone
    assert network_islands(_system(3, adjacency=[1.0, 1.0])) == [[0], [1], [2]]
