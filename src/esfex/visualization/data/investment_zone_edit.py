"""A system's own investment zones as Studio edits them.

The configuration gives a system's zones as lists of its nodes
(``investment_zones``, :mod:`esfex.investment_zones`). Studio holds the same
thing as one number per node (``GuiNode.investment_zone``: 0 = the node
decides alone, k = it belongs to zone k) and one mode per system
(``GuiSystemState.investment_zones_mode``):

- ``ZONES_AUTO``: no lists of its own; the system takes the zones
  ``master_problem.investment_zones`` forms.
- ``ZONES_NONE``: an empty list; every node decides alone.
- ``ZONES_MANUAL``: the lists the nodes' numbers give.

The zones are numbered 1..n without gaps, in the order of the lists. The
numbers of the nodes stay as they are while the system is in another mode,
so that going back to ``ZONES_MANUAL`` finds them again; only that mode
writes them.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Optional, Sequence

from esfex.investment_zones import network_islands, system_zone_nodes

ZONES_AUTO = "auto"
ZONES_NONE = "none"
ZONES_MANUAL = "manual"
ZONE_MODES = (ZONES_AUTO, ZONES_NONE, ZONES_MANUAL)

#: ``zone`` of :func:`assign_zone` for a zone that does not exist yet
NEW_ZONE = -1


def renumber_zones(nodes: Sequence) -> None:
    """Number the zones of ``nodes`` 1..n in the order of their numbers, so
    that a zone left without nodes leaves no gap."""
    used = sorted({int(n.investment_zone) for n in nodes if n.investment_zone > 0})
    number = {old: k + 1 for k, old in enumerate(used)}
    for node in nodes:
        node.investment_zone = number.get(int(node.investment_zone), 0)


def assign_zone(nodes: Sequence, targets: Sequence[int], zone: int) -> None:
    """Put the nodes at positions ``targets`` in ``zone``: 0 = each decides
    alone, a zone's number, or ``NEW_ZONE`` for one more zone. The zones are
    renumbered afterwards (:func:`renumber_zones`)."""
    if zone == NEW_ZONE:
        zone = max((int(n.investment_zone) for n in nodes), default=0) + 1
    for index in targets:
        if 0 <= index < len(nodes):
            nodes[index].investment_zone = max(int(zone), 0)
    renumber_zones(nodes)


def load_zone_lists(nodes: Sequence, lists: Optional[Sequence[Sequence]]) -> str:
    """Set each node's zone from a system's ``investment_zones`` lists and
    return the system's mode. Lists that do not name the system's nodes, or
    name one twice, leave every node alone."""
    for node in nodes:
        node.investment_zone = 0
    if lists is None:
        return ZONES_AUTO
    try:
        zones = system_zone_nodes(lists, len(nodes), [n.name for n in nodes])
    except ValueError:
        zones = []
    for number, zone in enumerate(zones, start=1):
        for index in zone:
            nodes[index].investment_zone = number
    renumber_zones(nodes)
    return ZONES_MANUAL if any(n.investment_zone > 0 for n in nodes) else ZONES_NONE


def zone_lists(nodes: Sequence, mode: str) -> Optional[list[list]]:
    """A system's ``investment_zones`` for the configuration: None in
    ``ZONES_AUTO`` (the key is left out), ``[]`` in ``ZONES_NONE``, and in
    ``ZONES_MANUAL`` one list per zone, in the order of their numbers. A
    node is written by its name, or by its index (0-based) when it has no
    name or shares it with another node of the system."""
    if mode == ZONES_AUTO:
        return None
    if mode != ZONES_MANUAL:
        return []
    names = [n.name for n in nodes]
    zones: dict[int, list] = {}
    for index, node in enumerate(nodes):
        if node.investment_zone > 0:
            by_name = bool(node.name) and names.count(node.name) == 1
            zones.setdefault(int(node.investment_zone), []).append(
                node.name if by_name else index)
    return [zones[number] for number in sorted(zones)]


def node_adjacency(state, n: Optional[int] = None) -> list[float]:
    """The node adjacency matrix the configuration holds for ``state``
    (``nodes.nodes_connections``, row-major, ``n`` nodes: the state's own
    unless given): the MW of the lines and the MVA of the transformers
    between each pair of nodes, parallel ones added.

    Each end's node comes from its bus (``parent_node`` is kept in step when
    nodes are removed); the branch's own ``from_node``/``to_node`` are
    deprecated mirrors that go stale on any index shift.
    """
    n = len(state.nodes) if n is None else n
    parent = {bus_id: int(bus.parent_node) for bus_id, bus in state.buses.items()}
    connections = [0.0] * (n * n)
    for line in state.transmission_lines:
        i = parent.get(line.from_bus, line.from_node)
        j = parent.get(line.to_bus, line.to_node)
        if 0 <= i < n and 0 <= j < n:
            connections[i * n + j] += line.capacity_mw
            connections[j * n + i] += line.capacity_mw
    for transformer in state.transformers:
        i = parent.get(transformer.from_bus, transformer.from_node)
        j = parent.get(transformer.to_bus, transformer.to_node)
        if i != j and 0 <= i < n and 0 <= j < n:
            connections[i * n + j] += transformer.rated_power_mva
            connections[j * n + i] += transformer.rated_power_mva
    return connections


def node_areas(state) -> list[int]:
    """The synchronous area of each node of ``state``, as a number from 0:
    the areas the run finds in the configuration Studio saves
    (:func:`esfex.investment_zones.network_islands`)."""
    n = len(state.nodes)
    parent = {bus_id: int(bus.parent_node) for bus_id, bus in state.buses.items()}

    def ends(branch) -> SimpleNamespace:
        return SimpleNamespace(
            from_node=parent.get(branch.from_bus, branch.from_node),
            to_node=parent.get(branch.to_bus, branch.to_node),
            current_type=getattr(branch, "current_type", "AC"),
            capacity_mw=getattr(branch, "capacity_mw", None))

    islands = network_islands(SimpleNamespace(
        num_nodes=n,
        nodes=SimpleNamespace(nodes_connections=node_adjacency(state)),
        transmission_lines_geo=[ends(line) for line in state.transmission_lines],
        transformers=[ends(t) for t in state.transformers]))
    area = [0] * n
    for number, island in enumerate(islands):
        for node in island:
            area[node] = number
    return area


def zone_choices(state, targets: Sequence[int]) -> Optional[list[int]]:
    """The zones the nodes at positions ``targets`` can join: those whose
    nodes all lie in the targets' synchronous area. None when the targets
    lie in several areas, so that no zone, old or new, can hold them all."""
    areas = node_areas(state)
    own = {areas[i] for i in targets if 0 <= i < len(areas)}
    if len(own) != 1:
        return None
    area = next(iter(own))
    members: dict[int, set[int]] = {}
    for index, node in enumerate(state.nodes):
        if node.investment_zone > 0:
            members.setdefault(int(node.investment_zone), set()).add(areas[index])
    return [zone for zone in sorted(members) if members[zone] == {area}]


def split_zones(state) -> list[tuple[int, list[int]]]:
    """The zones of ``state`` that lie in more than one synchronous area:
    ``(zone, nodes)`` with the nodes (positions) outside the area of the
    zone's first node."""
    areas = node_areas(state)
    members: dict[int, list[int]] = {}
    for index, node in enumerate(state.nodes):
        if node.investment_zone > 0:
            members.setdefault(int(node.investment_zone), []).append(index)
    out = []
    for zone in sorted(members):
        first = areas[members[zone][0]]
        outside = [i for i in members[zone] if areas[i] != first]
        if outside:
            out.append((zone, outside))
    return out
