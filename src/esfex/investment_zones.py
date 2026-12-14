"""Investment zones of the master problem.

The master decides each candidate technology and battery technology once
per node with room for it. An investment zone groups nodes whose candidates
are decided together instead: one build per candidate and zone, shared
among the zone's nodes by their build limits, with the zone's limit the sum
of its nodes' and its profile and costs their capacity-weighted means
(``candidate_sites`` in ``master_problem.jl``; the rule by which PyPSA
aggregates the generators of a cluster of buses). The network itself is
not aggregated: every node keeps its lines and receives its share.

A zone stays inside one synchronous area of one system
(:func:`network_islands`), as the clusters of PyPSA-Eur stay inside one
country and ``sub_network``.

The zones come from the configuration in two ways
(:func:`master_investment_zones`): ``master_problem.investment_zones`` is a
number of zones, shared among the areas by demand and formed by k-means on
the nodes' coordinates weighted by demand (PyPSA-Eur's ``n_clusters``); a
system's own ``investment_zones`` are lists of its nodes written by hand
(PyPSA-Eur's custom busmap) and take the place of the automatic zones there.
"""

from __future__ import annotations

from typing import Sequence

import numpy as np


def network_islands(system) -> list[list[int]]:
    """The synchronous areas of ``system``'s network, each the sorted list
    of its nodes (0-based), in the order of their first nodes.

    Two nodes are in one area when a path of AC lines or transformers joins
    them. DC lines and converters carry power between areas without joining
    them (PyPSA's ``sub_network``: the buses joined by passive branches).
    A positive entry of the node adjacency matrix joins a pair of nodes
    only when no line or transformer of the configuration joins that pair:
    the matrix holds the MW of every line, DC ones too, and says nothing of
    their kind (a case given by its nodes alone, or the connection of a
    development zone's node).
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

    # Pairs of nodes some branch joins: their branches decide
    branch_pairs: set[tuple[int, int]] = set()
    for line in getattr(system, "transmission_lines_geo", None) or []:
        i, j = int(line.from_node), int(line.to_node)
        branch_pairs.add((min(i, j), max(i, j)))
        if getattr(line, "current_type", "AC") != "AC":
            continue
        capacity = getattr(line, "capacity_mw", None)
        if capacity is None or capacity > 0:
            join(i, j)
    for transformer in getattr(system, "transformers", None) or []:
        i, j = int(transformer.from_node), int(transformer.to_node)
        branch_pairs.add((min(i, j), max(i, j)))
        join(i, j)
    adjacency = list(getattr(system.nodes, "nodes_connections", None) or [])
    if len(adjacency) == n * n:
        for i in range(n):
            for j in range(i + 1, n):
                if (i, j) in branch_pairs:
                    continue
                if adjacency[i * n + j] > 0 or adjacency[j * n + i] > 0:
                    join(i, j)

    islands: dict[int, list[int]] = {}
    for node in range(n):
        islands.setdefault(find(node), []).append(node)
    return [islands[root] for root in sorted(islands)]


def share_zones(weights: Sequence[float], sizes: Sequence[int], n_zones: int) -> list[int]:
    """How many of ``n_zones`` zones each area gets: whole numbers between 1
    and the area's nodes (``sizes``) that add up to ``n_zones`` and lie as
    close as possible, in squares, to the areas' shares of the weights
    (PyPSA-Eur's ``distribute_n_clusters_to_countries``).

    With fewer zones than areas every area gets one; with more zones than
    nodes, one per node.
    """
    sizes = [int(k) for k in sizes]
    total = float(sum(weights))
    share = [w / total for w in weights] if total > 0 else [1.0 / len(sizes)] * len(sizes)
    n_zones = min(max(int(n_zones), len(sizes)), sum(sizes))
    target = [f * n_zones for f in share]
    counts = [1] * len(sizes)
    # The sum of squares is separable and convex: adding the zones one by
    # one where each raises it least reaches its minimum
    for _ in range(n_zones - len(sizes)):
        open_areas = [a for a in range(len(sizes)) if counts[a] < sizes[a]]
        best = min(open_areas, key=lambda a: (2 * (counts[a] - target[a]) + 1, a))
        counts[best] += 1
    return counts


def kmeans_zones(coordinates: Sequence | None, weights: Sequence[float],
                 areas: Sequence[Sequence[int]], n_zones: int) -> list[list[int]]:
    """``n_zones`` investment zones over the nodes of ``areas``, as PyPSA-Eur
    clusters a network (``n_clusters``, algorithm ``kmeans``).

    Each area (a synchronous area of one system) gets its part of the zones
    by its weight (:func:`share_zones`), and its nodes are grouped by k-means
    on their coordinates, weighted by ``weights`` (the nodes' demand) scaled
    to whole numbers from 1 to 100 as PyPSA-Eur does.

    Args:
        coordinates: Per node, ``(longitude, latitude)``; None, or None for a
            node, where they are not known (an area that must be split then
            raises ``ValueError``).
        weights: Per node, its weight (demand).
        areas: Lists of nodes (0-based); a zone never leaves its area.
        n_zones: Zones in all.

    Returns:
        The zones as sorted lists of nodes, in the order of their first
        nodes. An area with as many zones as nodes gives none: its nodes
        stay alone.
    """
    from sklearn.cluster import KMeans

    w = np.asarray(weights, dtype=float)
    counts = share_zones([float(w[list(a)].sum()) for a in areas],
                         [len(a) for a in areas], n_zones)
    zones: list[list[int]] = []
    for area, k in zip(areas, counts):
        nodes = sorted(int(n) for n in area)
        if k >= len(nodes):
            continue
        if k == 1:
            zones.append(nodes)
            continue
        if coordinates is None or any(coordinates[n] is None for n in nodes):
            raise ValueError(
                f"investment zones: grouping the {len(nodes)} nodes of an area into {k} "
                f"zones needs the coordinates of its nodes (nodes.node_coordinates). Give "
                f"them, ask for one zone per area (master_problem.investment_zones: 1) or "
                f"list the zones of the system (systems.<name>.investment_zones)")
        points = np.asarray([coordinates[n] for n in nodes], dtype=float)
        aw = w[nodes]
        scaled = (np.clip(aw / aw.max() * 100.0, 1.0, None).astype(int)
                  if aw.max() > 0 else np.ones(len(nodes), dtype=int))
        labels = KMeans(n_clusters=k, init="k-means++", n_init=1000, max_iter=30000,
                        tol=1e-6, random_state=0).fit(points, sample_weight=scaled).labels_
        for label in range(k):
            members = [n for n, lab in zip(nodes, labels) if lab == label]
            if len(members) > 1:
                zones.append(members)
    return sorted(zones, key=lambda z: z[0])


def check_zones(zones: Sequence[Sequence[int]], areas: Sequence[Sequence[int]],
                names: Sequence[str] | None = None) -> list[list[int]]:
    """``zones`` as sorted lists of nodes, after checking that every node is
    one of the network's, that no node is in two zones and that each zone
    lies inside one of ``areas`` (the synchronous areas of one system).

    Raises:
        ValueError: naming the zone and the nodes at fault (``names`` gives
            the nodes' names for the message).
    """
    def label(node: int) -> str:
        return f"{names[node]} ({node})" if names and 0 <= node < len(names) else str(node)

    area_of = {int(n): a for a, area in enumerate(areas) for n in area}
    seen: dict[int, int] = {}
    out: list[list[int]] = []
    for z, zone in enumerate(zones):
        nodes = sorted({int(n) for n in zone})
        unknown = [n for n in nodes if n not in area_of]
        if unknown:
            raise ValueError(
                f"investment zone {z + 1}: {', '.join(map(str, unknown))} "
                f"is not a node of the network")
        twice = [n for n in nodes if n in seen]
        if twice:
            raise ValueError(
                f"investment zone {z + 1}: node {label(twice[0])} is already in zone "
                f"{seen[twice[0]] + 1}; a node belongs to one zone at most")
        if len({area_of[n] for n in nodes}) > 1:
            first = area_of[nodes[0]]
            other = next(n for n in nodes if area_of[n] != first)
            raise ValueError(
                f"investment zone {z + 1}: nodes {label(nodes[0])} and {label(other)} are "
                f"not in one synchronous area of one system (no path of AC lines or "
                f"transformers joins them); a zone shares each build among its nodes, "
                f"so it must lie inside one area")
        seen.update({n: z for n in nodes})
        if len(nodes) > 1:
            out.append(nodes)
    return out


def master_investment_zones(
    islands: Sequence[Sequence[int]],
    systems: Sequence[tuple],
    node_names: Sequence[str],
    coordinates: Sequence | None,
    weights: Sequence[float],
    n_zones: int,
) -> list[list[int]]:
    """The investment zones of a master as sorted lists of its nodes (0-based),
    in the order of their first nodes.

    Args:
        islands: The synchronous areas of the master's network
            (:func:`network_islands`).
        systems: Per system, ``(name, first node, nodes, lists)``: its range
            of the master's nodes and its own ``investment_zones`` (lists of
            node indices within the system or node names), None when it has
            none of its own.
        node_names: Per node of the master, its name.
        coordinates: Per node, ``(longitude, latitude)`` or None.
        weights: Per node, its demand.
        n_zones: ``master_problem.investment_zones``: the zones to form in the
            systems without lists of their own; 0 = none.

    Raises:
        ValueError: a list names an unknown node, a node twice, or nodes of
            two synchronous areas; or the automatic zones need coordinates
            that are missing.
    """
    zones: list[list[int]] = []
    automatic: list[list[int]] = []
    for name, first, count, lists in systems:
        own = set(range(first, first + count))
        areas = [sorted(own & set(island)) for island in islands]
        areas = [a for a in areas if a]
        if lists is None:
            if n_zones > 0:
                automatic.extend(areas)
            continue
        try:
            given = [[first + n for n in zone] for zone in system_zone_nodes(
                lists, count, list(node_names[first:first + count]))]
            zones.extend(check_zones(given, areas, node_names))
        except ValueError as exc:
            raise ValueError(f"systems.{name}.investment_zones: {exc}") from None
    if automatic:
        zones.extend(kmeans_zones(coordinates, weights, automatic, n_zones))
    return sorted(zones, key=lambda z: z[0])


def system_zone_nodes(lists: Sequence[Sequence], count: int,
                      names: Sequence[str]) -> list[list[int]]:
    """A system's own ``investment_zones`` as lists of its node indices
    (0-based): each entry is an index or one of the system's node names.

    Raises:
        ValueError: an entry is not a node of the system, a name stands for
            several nodes, or a node is in two zones.
    """
    seen: dict[int, int] = {}
    out: list[list[int]] = []
    for z, zone in enumerate(lists):
        nodes: list[int] = []
        for entry in zone:
            try:
                node = _system_node(entry, count, names)
            except ValueError as exc:
                raise ValueError(f"investment zone {z + 1}: {exc}") from None
            if seen.get(node, z) != z:
                raise ValueError(
                    f"investment zone {z + 1}: node {entry!r} is already in zone "
                    f"{seen[node] + 1}; a node belongs to one zone at most")
            seen[node] = z
            nodes.append(node)
        out.append(nodes)
    return out


def _system_node(entry, count: int, names: Sequence[str]) -> int:
    """The node of a system a zone entry stands for: an index (0-based) or
    one of the system's node names."""
    if isinstance(entry, str):
        matches = [i for i, n in enumerate(names[:count]) if n == entry]
        if len(matches) != 1:
            raise ValueError(
                f"'{entry}' is not a node name of the system" if not matches else
                f"{len(matches)} nodes of the system are named '{entry}'; give its index")
        return matches[0]
    index = int(entry)
    if not 0 <= index < count:
        raise ValueError(f"node {index} is not one of the system's {count} nodes (0-based)")
    return index
