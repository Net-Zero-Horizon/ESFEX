"""Investment zones of the master problem.

The master decides each candidate technology and battery technology once
per node with room for it. An investment zone groups nodes whose candidates
are decided together instead: one build per candidate and zone, shared
among the zone's nodes by their build limits, with the zone's limit the sum
of its nodes' and its profile and costs their capacity-weighted means
(``candidate_sites`` in ``master_problem.jl``; the rule by which PyPSA
aggregates the generators of a cluster of buses). The network itself is
not aggregated: every node keeps its lines and receives its share.

A zone stays inside one synchronous area of the network
(:func:`network_islands`), as the clusters of PyPSA-Eur stay inside one
``sub_network``.
"""

from __future__ import annotations


def network_islands(system) -> list[list[int]]:
    """The synchronous areas of ``system``'s network, each the sorted list
    of its nodes (0-based), in the order of their first nodes.

    Two nodes are in one area when a path of AC lines, transformers or
    positive entries of the node adjacency matrix joins them. DC lines and
    converters carry power between areas without joining them (PyPSA's
    ``sub_network``: the buses joined by passive branches).
    """
    n = int(system.num_nodes)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def join(i: int, j: int) -> None:
        if 0 <= i < n and 0 <= j < n:
            a, b = find(i), find(j)
            if a != b:
                parent[max(a, b)] = min(a, b)

    adjacency = list(getattr(system.nodes, "nodes_connections", None) or [])
    if len(adjacency) == n * n:
        for i in range(n):
            for j in range(i + 1, n):
                if adjacency[i * n + j] > 0 or adjacency[j * n + i] > 0:
                    join(i, j)
    for line in getattr(system, "transmission_lines_geo", None) or []:
        if getattr(line, "current_type", "AC") != "AC":
            continue
        capacity = getattr(line, "capacity_mw", None)
        if capacity is None or capacity > 0:
            join(int(line.from_node), int(line.to_node))
    for transformer in getattr(system, "transformers", None) or []:
        join(int(transformer.from_node), int(transformer.to_node))

    islands: dict[int, list[int]] = {}
    for node in range(n):
        islands.setdefault(find(node), []).append(node)
    return [islands[root] for root in sorted(islands)]
