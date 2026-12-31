"""Node↔bus array mapping and result-array orientation.

Regression guards for two bugs that together made a correct network shed
34 % of its load and rendered the Result Viewer nonsensical:

1. The bus/node mapping was applied only when ``num_buses > num_nodes``. A
   reduced network (``reduce_to_node_mesh`` + ``drop_isolated_components``) has
   FEWER buses than nodes, so the mapping was skipped and node-indexed arrays
   were consumed positionally as bus-indexed ones — 70 % of 330 GW landed on
   the wrong bus, and bus-level results were exported as if node-level.

2. ``demand`` is persisted ``(hours, nodes)`` while every other per-node array
   is ``(nodes, hours)``. Summing the wrong axis turned the demand series into
   one value per NODE — the Net Load Heatmap then invented days (296 nodes → 13
   "days" for a 24 h run) and the dispatch chart drew a meaningless demand line.
"""

import os
from dataclasses import dataclass

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from esfex.bridge.converters import (
    expand_node_to_bus_array,
    node_bus_mapping_required,
)


@dataclass
class _Bus:
    parent_node: int


def _buses(nodes):
    return [_Bus(parent_node=n) for n in nodes]


# ── 1. mapping predicate ──────────────────────────────────────────────


def test_identity_bus_list_needs_no_mapping():
    """One bus per node, in node order → arrays already align."""
    assert node_bus_mapping_required(_buses(range(5)), 5) is False


def test_fewer_buses_than_nodes_needs_mapping():
    """The regression: a reduced network drops buses, so nodes outnumber
    buses and every array past the first gap would otherwise shift."""
    # nodes 0..5, but node 2 lost its bus
    buses = _buses([0, 1, 3, 4, 5])
    assert node_bus_mapping_required(buses, 6) is True


def test_more_buses_than_nodes_needs_mapping():
    assert node_bus_mapping_required(_buses([0, 0, 1, 1]), 2) is True


def test_reordered_bus_list_needs_mapping():
    """Same count, but not in node order — positional use would scramble."""
    assert node_bus_mapping_required(_buses([1, 0, 2]), 3) is True


def test_no_buses_needs_no_mapping():
    assert node_bus_mapping_required([], 4) is False


# ── 2. capacity placement with fewer buses than nodes ─────────────────


def test_capacity_lands_on_the_mapped_bus_not_the_node_index():
    """Node 4's capacity must reach the bus that belongs to node 4, not the
    bus that happens to sit at position 4."""
    # 6 nodes, node 2 has no bus → bus positions 0..4 ↔ nodes 0,1,3,4,5
    bus_to_node = [0, 1, 3, 4, 5]
    node_array = [0.0] * 6
    node_array[4] = 500.0                     # 500 MW at node 4
    bus_per_node = {4: 3}                     # node 4 → bus position 3

    out = expand_node_to_bus_array(
        node_array, bus_to_node, "capacity", bus_per_node=bus_per_node)

    assert len(out) == len(bus_to_node)
    assert out[3] == 500.0                    # correct bus
    assert out[4] == 0.0                      # NOT the positional index
    assert sum(out) == 500.0                  # nothing duplicated or lost


def test_capacity_without_explicit_bus_falls_back_to_the_nodes_own_bus():
    bus_to_node = [0, 1, 3, 4, 5]
    node_array = [0.0] * 6
    node_array[5] = 250.0

    out = expand_node_to_bus_array(node_array, bus_to_node, "capacity")

    assert out[4] == 250.0                    # bus position of node 5
    assert sum(out) == 250.0


def test_capacity_on_a_node_with_no_bus_is_dropped_not_misplaced():
    """A node the reduction left bus-less has nowhere to put its capacity;
    it must be dropped, never silently relocated to another node's bus."""
    bus_to_node = [0, 1, 3]
    node_array = [0.0, 0.0, 900.0, 0.0]       # node 2 has no bus
    out = expand_node_to_bus_array(node_array, bus_to_node, "capacity")
    assert sum(out) == 0.0


# ── 3. demand orientation in the Result Viewer ────────────────────────


def test_demand_is_oriented_to_node_hours():
    pytest.importorskip("PySide6")
    from esfex.visualization.panels.results_charts import (
        _demand_node_hours,
        orient_to_node_hours,
    )

    n_hours, n_nodes = 24, 296
    # demand is persisted (hours, nodes) — the opposite of every other array
    demand = np.arange(n_hours * n_nodes, dtype=float).reshape(n_hours, n_nodes)
    sc = {
        "demand": demand,
        "electricity_prices": np.zeros(n_hours),
        "loss_load": np.zeros((n_nodes, n_hours)),
    }

    oriented = _demand_node_hours(sc)
    assert oriented.shape == (n_nodes, n_hours)
    # Summing the node axis must give one value per HOUR, not per node.
    assert oriented.sum(axis=0).shape == (n_hours,)
    np.testing.assert_allclose(oriented.sum(axis=0), demand.sum(axis=1))

    # An array already in (nodes, hours) must be left alone.
    already = np.zeros((n_nodes, n_hours))
    assert orient_to_node_hours(already, n_hours).shape == (n_nodes, n_hours)


def test_missing_demand_returns_none():
    pytest.importorskip("PySide6")
    from esfex.visualization.panels.results_charts import _demand_node_hours

    assert _demand_node_hours({"electricity_prices": np.zeros(24)}) is None


# ── 4. the invariant itself: every node must have a bus ───────────────


def test_dropping_isolated_components_leaves_no_bus_less_node():
    """``drop_isolated_components`` removes buses but never nodes, so the
    Grid Builder must prune the nodes it emptied — otherwise buses < nodes
    and every per-node array is mapped onto the wrong bus downstream."""
    pytest.importorskip("PySide6")
    from esfex.visualization.data.gui_model import (
        EndpointRef, GuiBus, GuiModel, GuiNode, GuiTransmissionLine,
    )
    from esfex.visualization.data.validation import drop_isolated_components

    model = GuiModel()
    st = model.state
    # 3 nodes, one bus each; nodes 0-1 are connected, node 2 is an orphan
    # island (its single bus forms a 1-bus component).
    st.nodes = [GuiNode(index=i, name=f"n{i}", centroid_lat=float(i),
                        centroid_lng=0.0) for i in range(3)]
    for i in range(3):
        st.buses[f"node_{i}"] = GuiBus(
            bus_id=f"node_{i}", name=f"node_{i}", parent_node=i,
            voltage_kv=220.0, role="load", demand_fraction=1.0,
            latitude=float(i), longitude=0.0)
    st.transmission_lines = [GuiTransmissionLine(
        line_id="l0", from_bus="node_0", to_bus="node_1",
        from_node=0, to_node=1, capacity_mw=100.0, voltage_kv=220.0,
        from_endpoint=EndpointRef("bus", "node_0"),
        to_endpoint=EndpointRef("bus", "node_1"))]

    drop_isolated_components(st, min_buses=2, keep_largest=True)
    # The orphan's bus is gone but its node is still there — the violation.
    assert len(st.buses) == 2 and len(st.nodes) == 3

    # What the build worker now does: prune nodes left without a bus.
    orphans = [n.index for n in st.nodes
               if not any(b.parent_node == n.index for b in st.buses.values())]
    assert orphans == [2]
    for idx in sorted(orphans, reverse=True):
        model.remove_node(idx)

    # Invariant restored, and the surviving buses still point at real nodes.
    assert len(st.buses) >= len(st.nodes)
    node_indices = {n.index for n in st.nodes}
    assert node_indices == set(range(len(st.nodes)))
    assert all(b.parent_node in node_indices for b in st.buses.values())


def test_pruning_spares_nodes_that_never_had_a_bus():
    """Only nodes the component drop EMPTIED may be pruned.

    Nodes are created before any equipment is placed on them (the Grid Builder
    lays down the node scaffold first, and a build can legitimately run with no
    features at all). Deleting a node that never carried a bus would silently
    undo the user's work, so the prune keys on 'had a bus and lost it', not on
    'has no bus'."""
    pytest.importorskip("PySide6")
    from esfex.visualization.data.gui_model import (
        EndpointRef, GuiBus, GuiModel, GuiNode, GuiTransmissionLine,
    )
    from esfex.visualization.data.validation import drop_isolated_components

    model = GuiModel()
    st = model.state
    # n0,n1: connected pair. n2: its own 1-bus island (will be emptied).
    # n3: scaffolding — never had a bus at all.
    st.nodes = [GuiNode(index=i, name=f"n{i}", centroid_lat=float(i),
                        centroid_lng=0.0) for i in range(4)]
    for i in range(3):
        st.buses[f"node_{i}"] = GuiBus(
            bus_id=f"node_{i}", name=f"node_{i}", parent_node=i,
            voltage_kv=220.0, role="load", demand_fraction=1.0,
            latitude=float(i), longitude=0.0)
    st.transmission_lines = [GuiTransmissionLine(
        line_id="l0", from_bus="node_0", to_bus="node_1",
        from_node=0, to_node=1, capacity_mw=100.0, voltage_kv=220.0,
        from_endpoint=EndpointRef("bus", "node_0"),
        to_endpoint=EndpointRef("bus", "node_1"))]

    before = {b.parent_node for b in st.buses.values()}
    drop_isolated_components(st, min_buses=2, keep_largest=True)
    after = {b.parent_node for b in st.buses.values()}

    orphans = [n.index for n in st.nodes if n.index in before and n.index not in after]
    assert orphans == [2], "only the node emptied by the drop may be pruned"

    for idx in sorted(orphans, reverse=True):
        model.remove_node(idx)

    # n3 (never had a bus) survives; n2 (emptied) is gone.
    assert [n.name for n in st.nodes] == ["n0", "n1", "n3"]


def test_pruning_keeps_num_nodes_consistent_with_demand_paths():
    """Removing a node must reindex equipment node references too.

    The serializer sizes the system with
    ``num_nodes = max(len(nodes), max(unit.node) + 1)``, so a single generator
    left pointing at a stale (pre-removal) node index re-inflates num_nodes
    past the real node count. The config then contradicts its own
    demand_paths and the run aborts with "demand_paths has N entries but
    system has M nodes"."""
    pytest.importorskip("PySide6")
    from esfex.visualization.data.gui_model import (
        GuiBus, GuiGeneratorInstance, GuiModel, GuiNode,
    )

    model = GuiModel()
    st = model.state
    st.nodes = [GuiNode(index=i, name=f"n{i}", centroid_lat=float(i),
                        centroid_lng=0.0) for i in range(4)]
    for i in range(4):
        st.buses[f"node_{i}"] = GuiBus(
            bus_id=f"node_{i}", name=f"node_{i}", parent_node=i,
            voltage_kv=220.0, role="load", demand_fraction=1.0,
            latitude=float(i), longitude=0.0)
    # A generator on the LAST node — the one whose index shifts on removal.
    st.generators["g"] = GuiGeneratorInstance(
        instance_id="g", unit_key="u", name="G", fuel="Gas",
        gen_type="Non-renewable", node=3, rated_power=100.0, bus="node_3",
        latitude=3.0, longitude=0.0)

    model.remove_node(1)          # prune a middle node

    assert len(st.nodes) == 3
    # The generator followed its node down to index 2 — not left at 3.
    assert st.generators["g"].node == 2
    assert st.buses["node_3"].parent_node == 2

    # What the serializer would compute for num_nodes.
    n = max([len(st.nodes)] + [u.node + 1 for u in st.generators.values()])
    assert n == len(st.nodes), (
        f"num_nodes would be {n} for {len(st.nodes)} real nodes — stale "
        f"equipment node reference re-inflates the system size"
    )


def test_pruning_keeps_branch_node_indices_consistent():
    """Removing a node must not leave branches wired to the wrong node pair.

    ``from_node``/``to_node`` on a line are deprecated mirrors of its buses.
    They do not follow an index shift, and the serializer builds the node
    adjacency matrix — the topology the whole model rests on — from them.
    After the Grid Builder pruned 7 bus-less nodes, 614 of one case's 673 lines
    pointed at the wrong node pair (a 16 km line joining the two ends of the country).
    """
    pytest.importorskip("PySide6")
    from esfex.visualization.data.gui_model import (
        EndpointRef, GuiBus, GuiModel, GuiNode, GuiTransmissionLine,
    )

    model = GuiModel()
    st = model.state
    st.nodes = [GuiNode(index=i, name=f"n{i}", centroid_lat=float(i),
                        centroid_lng=0.0) for i in range(4)]
    for i in range(4):
        st.buses[f"node_{i}"] = GuiBus(
            bus_id=f"node_{i}", name=f"node_{i}", parent_node=i,
            voltage_kv=220.0, role="load", demand_fraction=1.0,
            latitude=float(i), longitude=0.0)
    # A line between the two HIGHEST nodes — both indices shift on removal.
    st.transmission_lines = [GuiTransmissionLine(
        line_id="l", from_bus="node_2", to_bus="node_3",
        from_node=2, to_node=3, capacity_mw=100.0, voltage_kv=220.0,
        from_endpoint=EndpointRef("bus", "node_2"),
        to_endpoint=EndpointRef("bus", "node_3"))]

    model.remove_node(0)

    ln = st.transmission_lines[0]
    # The buses followed the shift; the line's mirrors must follow them.
    assert st.buses["node_2"].parent_node == 1
    assert st.buses["node_3"].parent_node == 2
    assert (ln.from_node, ln.to_node) == (1, 2), (
        f"line still points at nodes {(ln.from_node, ln.to_node)} after the "
        f"shift — the adjacency matrix would wire the wrong node pair"
    )


# ── 5. the reduction must preserve converters (and the boundaries they mark) ──


def _reduction_fixture():
    """One node holding a back-to-back frequency converter: a 50 Hz side and a
    60 Hz side, ~33 m apart,
    plus a neighbouring node on each side."""
    from esfex.visualization.data.gui_model import (
        EndpointRef, GuiBus, GuiFrequencyConverter, GuiModel, GuiNode,
        GuiTransmissionLine,
    )
    m = GuiModel()
    st = m.state
    st.nodes = [GuiNode(index=i, name=f"n{i}", centroid_lat=35.0 + i,
                        centroid_lng=138.0) for i in range(3)]

    def bus(bid, node, lat, lng, hz):
        st.buses[bid] = GuiBus(bus_id=bid, name=bid, parent_node=node,
                               voltage_kv=500.0, frequency_hz=hz, role="load",
                               demand_fraction=1.0, latitude=lat, longitude=lng)

    bus("east", 0, 36.0, 138.5, 50.0)              # neighbour, 50 Hz
    bus("fc_e", 1, 35.5, 138.0, 50.0)              # converter station, 50 Hz side
    bus("fc_w", 1, 35.5003, 138.0003, 60.0)        # ...60 Hz side, ~33 m away
    bus("west", 2, 35.0, 137.5, 60.0)              # neighbour, 60 Hz

    def line(lid, a, b):
        return GuiTransmissionLine(
            line_id=lid, from_bus=a, to_bus=b, capacity_mw=1000.0,
            voltage_kv=500.0, reactance_pu=0.01,
            from_endpoint=EndpointRef("bus", a),
            to_endpoint=EndpointRef("bus", b))
    st.transmission_lines = [line("l_e", "east", "fc_e"),
                             line("l_w", "fc_w", "west")]
    st.freq_converters = [GuiFrequencyConverter(
        name="FC", from_bus="fc_e", to_bus="fc_w", rated_power_mva=300.0,
        from_frequency_hz=50.0, to_frequency_hz=60.0)]
    return m, st


def test_reduction_preserves_a_back_to_back_converter():
    """A back-to-back converter has both ends in the same node by
    construction (~33 m apart). Collapsing the node to one bus turned it into
    a self-loop and deleted it — with it went the 50/60 Hz boundary, so
    the DC-OPF could move unlimited power across an interface that is really
    a few back-to-back stations."""
    pytest.importorskip("PySide6")
    from esfex.visualization.data.validation import reduce_to_node_mesh

    m, st = _reduction_fixture()
    assert len(st.freq_converters) == 1
    reduce_to_node_mesh(st)

    assert len(st.freq_converters) == 1, "the converter was dropped by the reduction"
    fc = st.freq_converters[0]
    assert fc.from_bus != fc.to_bus, "converter collapsed into a self-loop"
    assert fc.from_bus in st.buses and fc.to_bus in st.buses

    # The node that holds it kept BOTH sides — buses may exceed nodes.
    assert len(st.buses) == 4 and len(st.nodes) == 3
    freqs = {st.buses[fc.from_bus].frequency_hz, st.buses[fc.to_bus].frequency_hz}
    assert freqs == {50.0, 60.0}, f"frequency boundary lost: {freqs}"


def test_reduction_keeps_one_bus_per_node_without_converters():
    """Nodes with no internal converter and one frequency still collapse to a
    single bus, and each node's demand share still sums to 1. (A node holding
    two frequencies keeps a bus for each, see
    test_node_mesh_voltage_levels.)"""
    pytest.importorskip("PySide6")
    from esfex.visualization.data.validation import reduce_to_node_mesh

    m, st = _reduction_fixture()
    st.freq_converters = []                      # no converter anywhere
    for bid in ("fc_w", "west"):                 # one frequency everywhere
        st.buses[bid].frequency_hz = 50.0
    reduce_to_node_mesh(st)

    assert len(st.buses) == 3, "one bus per node expected without converters"
    assert all(b.demand_fraction == pytest.approx(1.0) for b in st.buses.values())


def test_split_node_shares_its_demand_between_the_two_sides():
    """A split node must not duplicate or lose load: its groups' demand
    fractions sum to 1."""
    pytest.importorskip("PySide6")
    from collections import defaultdict
    from esfex.visualization.data.validation import reduce_to_node_mesh

    m, st = _reduction_fixture()
    reduce_to_node_mesh(st)

    per_node = defaultdict(float)
    for b in st.buses.values():
        per_node[b.parent_node] += b.demand_fraction
    for node, share in per_node.items():
        assert share == pytest.approx(1.0), (
            f"node {node} carries {share} of its own demand")


def test_a_build_keeps_the_plants_of_what_it_drops():
    """The reduced build keeps every plant: one alone in a node goes to the
    nearest bus and its node is pruned; one on a 69 kV piece that lies inside
    a single node (and so becomes a bus without lines) goes to the nearest bus
    the network keeps."""
    pytest.importorskip("PySide6")
    from esfex.visualization.data.gui_model import GuiModel
    from esfex.visualization.workflows.grid_mapping_build_worker import (
        BuildParams,
        GridBuildWorker,
    )
    from esfex.visualization.workflows.grid_mapping_fetchers import GridFeature

    def feat(ftype, name, lat=0.0, lng=0.0, **kw):
        return GridFeature(source="osm", feature_type=ftype, name=name,
                           latitude=lat, longitude=lng, **kw)

    a, b = (18.0, -77.0), (18.0, -76.5)          # the network: A-B at 138 kV
    c, d = (18.30, -76.02), (18.30, -75.98)      # a 69 kV piece inside node East
    feats = [
        feat("substation", "A", *a, voltage_kv=138.0, frequency_hz=50.0),
        feat("substation", "B", *b, voltage_kv=138.0, frequency_hz=50.0),
        feat("line", "A-B", voltage_kv=138.0, line_coords=[a, b]),
        feat("substation", "C", *c, voltage_kv=69.0, frequency_hz=50.0),
        feat("substation", "D", *d, voltage_kv=69.0, frequency_hz=50.0),
        feat("line", "C-D", voltage_kv=69.0, line_coords=[c, d]),
        feat("generator", "Bay", c[0] + 0.0001, c[1], capacity_mw=300.0,
             fuel="oil", frequency_hz=50.0),
        feat("generator", "Hill", 18.6, -77.0, capacity_mw=90.0, fuel="hydro",
             gen_type="Renewable", frequency_hz=50.0),
    ]
    model = GuiModel()
    params = BuildParams(
        node_positions=[(a[0], a[1], "West"), (b[0], b[1], "Mid"),
                        (18.30, -76.0, "East"), (18.6, -77.0, "North")],
        n_clusters=4, criterion_used="test", features=feats,
        config={"bus_strategy": "per_voltage", "snap_threshold_km": 5.0},
        station_radius_km=1.0, simplify_level=2, min_component=2,
        gen_availability=False, use_weather=False, cfg_path=None,
    )
    model.blockSignals(True)
    out = GridBuildWorker(model, params)._run()
    model.blockSignals(False)

    st = model.state
    assert [n.name for n in st.nodes] == ["West", "Mid"]
    by_name = {g.name: g for g in st.generators.values()}
    assert sum(g.rated_power for g in by_name.values()) == pytest.approx(390.0)
    assert st.nodes[st.buses[by_name["Bay"].bus].parent_node].name == "Mid"
    assert st.nodes[st.buses[by_name["Hill"].bus].parent_node].name == "West"
    assert all(g.node == st.buses[g.bus].parent_node for g in by_name.values())
    assert "Bay (300.0 MW)" in out["island_summary"]
