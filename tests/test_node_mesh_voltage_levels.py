"""The node-mesh reduction keeps one bus per node and voltage level.

It collapsed every node to one bus and dropped its transformers, so a
reduced case had no transformer at all: 220 and 110 kV lines met on the same
bus and the single-line diagram showed a network with no voltage levels.
Each node now keeps the levels its lines run at, joined by its own
transformers. A level the data does not connect to the rest (OSM often lacks
the transformer) joins one of the others; one it connects only through other
nodes takes a transformer inside its node.
"""

import math

import pytest

pytest.importorskip("PySide6")

from esfex.visualization.data import validation  # noqa: E402
from esfex.visualization.data.gui_model import (  # noqa: E402
    GuiACDCConverter,
    GuiBus,
    GuiFrequencyConverter,
    GuiGeneratorInstance,
    GuiNode,
    GuiSystemState,
    GuiTransformer,
    GuiTransmissionLine,
)


def _bus(bid, node, kv, df=0.0, lat=21.0):
    return GuiBus(bus_id=bid, name=bid, parent_node=node, voltage_kv=kv,
                  role="load" if df else "connection", demand_fraction=df,
                  frequency_hz=60.0, latitude=lat, longitude=-80.0)


def _line(lid, fb, tb, kv, cap=500.0):
    return GuiTransmissionLine(line_id=lid, from_bus=fb, to_bus=tb, capacity_mw=cap,
                               voltage_kv=kv, reactance_pu=0.05, resistance_pu=0.005)


def _tr(name, fb, tb, mva, z=0.1, losses=0.005):
    return GuiTransformer(name=name, from_bus=fb, to_bus=tb, rated_power_mva=mva,
                          impedance_pu=z, losses_fraction=losses)


def _state(buses, lines, transformers, generators=()):
    nodes = sorted({b.parent_node for b in buses})
    st = GuiSystemState()
    st.nodes = [GuiNode(index=i, name="AB"[i] if i < 2 else f"N{i}") for i in nodes]
    st.buses = {b.bus_id: b for b in buses}
    st.transmission_lines = list(lines)
    st.transformers = list(transformers)
    st.generators = {g.instance_id: g for g in generators}
    st.batteries = {}
    return st


def _lines(st):
    return {frozenset((ln.from_bus, ln.to_bus)): ln for ln in st.transmission_lines
            if not getattr(ln, "decorative", False)}


def _two_level_case():
    """Nodes A and B, each with a 220 and a 110 kV level, lines at both.
    A has two 220/110 kV transformers in parallel and a generator behind a
    13.8 kV step-up transformer; B has one 220/110 kV transformer."""
    buses = [
        _bus("a220", 0, 220.0, df=0.4), _bus("a110", 0, 110.0, df=0.6),
        _bus("a13", 0, 13.8),
        _bus("b220", 1, 220.0, lat=21.5), _bus("b110", 1, 110.0, df=1.0, lat=21.5),
    ]
    lines = [_line("hv", "a220", "b220", 220.0), _line("lv", "a110", "b110", 110.0, cap=150.0)]
    trs = [
        _tr("T1", "a220", "a110", 200.0, z=0.1, losses=0.01),
        _tr("T2", "a110", "a220", 100.0, z=0.2),        # drawn LV → HV
        _tr("GSU", "a110", "a13", 50.0),
        _tr("TB", "b220", "b110", 300.0),
    ]
    gen = GuiGeneratorInstance(instance_id="g", unit_key="uk", name="g", gen_type="Thermal",
                               fuel="Diesel", bus="a13", node=0, rated_power=40.0)
    return _state(buses, lines, trs, [gen])


def test_each_node_keeps_one_bus_per_voltage_level():
    st = _two_level_case()
    n = validation.reduce_to_node_mesh(st)
    assert n == 4
    assert {(b.bus_id, b.voltage_kv) for b in st.buses.values()} == {
        ("node_0", 220.0), ("node_0_b1", 110.0), ("node_1", 220.0), ("node_1_b1", 110.0)}
    # The highest level keeps the node's name; the others say their level
    assert st.buses["node_0"].name == "A"
    assert st.buses["node_0_b1"].name == "A (110 kV)"
    # One equivalent line per level and pair of nodes, never across levels
    assert set(_lines(st)) == {frozenset(("node_0", "node_1")),
                               frozenset(("node_0_b1", "node_1_b1"))}
    assert _lines(st)[frozenset(("node_0_b1", "node_1_b1"))].capacity_mw == 150.0


def test_transformers_between_levels_survive_combined_in_parallel():
    st = _two_level_case()
    validation.reduce_to_node_mesh(st)
    by_ends = {(t.from_bus, t.to_bus): t for t in st.transformers}
    # The generator's step-up transformer is inside the 110 kV level: absorbed
    assert set(by_ends) == {("node_0", "node_0_b1"), ("node_1", "node_1_b1")}
    a = by_ends[("node_0", "node_0_b1")]
    # Oriented HV → LV, whatever way T2 was drawn
    assert (a.from_voltage_kv, a.to_voltage_kv) == (220.0, 110.0)
    assert a.rated_power_mva == 300.0
    assert a.name == "A 220/110 kV"
    # R and X of each, as the bridge derives them, in parallel (X), with the
    # R that loses what the two lose at their flow split
    r1, r2 = 0.01 * 0.1, 0.005 * 0.2
    x1, x2 = math.sqrt(0.1 ** 2 - r1 ** 2), math.sqrt(0.2 ** 2 - r2 ** 2)
    x = 1 / (1 / x1 + 1 / x2)
    r = r1 * (x / x1) ** 2 + r2 * (x / x2) ** 2
    z = math.hypot(r, x)
    assert a.impedance_pu == pytest.approx(z)
    assert a.losses_fraction == pytest.approx(r / z)
    # A single transformer keeps its own name and values
    b = by_ends[("node_1", "node_1_b1")]
    assert (b.name, b.rated_power_mva, b.impedance_pu) == ("TB", 300.0, pytest.approx(0.1))


def test_units_and_demand_stay_on_their_level():
    st = _two_level_case()
    validation.reduce_to_node_mesh(st)
    # A bus at a level without lines (the 13.8 kV terminal) joins the
    # nearest kept level through its transformer: 110 kV, not 220 kV
    assert st.generators["g"].bus == "node_0_b1"
    # The node's demand is split as its buses carried it
    assert st.buses["node_0"].demand_fraction == pytest.approx(0.4)
    assert st.buses["node_0_b1"].demand_fraction == pytest.approx(0.6)
    assert st.buses["node_1"].demand_fraction == pytest.approx(0.0)
    assert st.buses["node_1_b1"].demand_fraction == pytest.approx(1.0)


def test_a_transformer_between_two_nodes_joins_their_levels():
    buses = [_bus("a220", 0, 220.0, df=1.0), _bus("a110", 0, 110.0),
             _bus("b220", 1, 220.0, df=1.0, lat=21.5), _bus("b110", 1, 110.0, lat=21.5)]
    st = _state(buses,
                [_line("hv", "a220", "b220", 220.0), _line("lv", "a110", "b110", 110.0)],
                [_tr("X", "a220", "b110", 400.0)])
    validation.reduce_to_node_mesh(st)
    assert len(st.buses) == 4
    [t] = [t for t in st.transformers if t.from_node != t.to_node]
    assert (t.from_bus, t.to_bus, t.from_node, t.to_node) == ("node_0", "node_1_b1", 0, 1)
    assert t.rated_power_mva == 400.0


def test_a_level_the_data_leaves_unconnected_joins_the_highest():
    """Node A's 110 kV bus has no transformer and its only line goes to a
    110 kV-only node C: kept apart, A's 110 kV level and C would be an island.
    A's levels merge into one bus and no transformer is invented."""
    buses = [_bus("a220", 0, 220.0, df=1.0), _bus("a110", 0, 110.0),
             _bus("b220", 1, 220.0, df=1.0, lat=21.5),
             _bus("c110", 2, 110.0, df=1.0, lat=22.0)]
    st = _state(buses,
                [_line("hv", "a220", "b220", 220.0), _line("lv", "a110", "c110", 110.0)],
                [])
    validation.reduce_to_node_mesh(st)
    assert set(st.buses) == {"node_0", "node_1", "node_2"}
    assert st.buses["node_0"].voltage_kv == 220.0
    assert st.transformers == []
    assert set(_lines(st)) == {frozenset(("node_0", "node_1")),
                               frozenset(("node_0", "node_2"))}


def test_a_level_joined_only_through_another_node_takes_a_transformer():
    """Node A has no 220/110 kV transformer of its own, but its 110 kV level
    reaches B's, which B's transformer joins to the 220 kV network: A keeps
    both levels, and its 110 kV demand was served only through B's lines
    (Sinuijeongbu, South Korea: a 345/154 kV station whose four transformers
    the data lacks). It takes a transformer, rated as PyPSA-Eur rates those
    of a station: the larger sum of line capacity of its two buses."""
    buses = [_bus("a220", 0, 220.0, df=1.0), _bus("a110", 0, 110.0, lat=21.1),
             _bus("b220", 1, 220.0, df=1.0, lat=21.5), _bus("b110", 1, 110.0, lat=21.5),
             _bus("c220", 2, 220.0, lat=22.0)]
    st = _state(buses,
                [_line("hv", "a220", "b220", 220.0), _line("lv", "a110", "b110", 110.0, cap=150.0),
                 _line("hv2", "a220", "c220", 220.0, cap=300.0)],
                [_tr("TB", "b220", "b110", 100.0)])
    added = []
    validation.reduce_to_node_mesh(st, added)
    assert len(st.buses) == 5
    tie, tb = sorted(st.transformers, key=lambda t: t.from_node)
    assert (tie.from_bus, tie.to_bus) == ("node_0", "node_0_b1")
    assert (tie.from_voltage_kv, tie.to_voltage_kv) == (220.0, 110.0)
    assert tie.rated_power_mva == 800.0                 # 500 + 300 at 220 kV
    assert tie.impedance_pu == pytest.approx(0.1 * 100 / 800)
    # B's own transformer is the data's
    assert (tb.from_bus, tb.to_bus, tb.rated_power_mva) == ("node_1", "node_1_b1", 100.0)
    assert added == ["A 220/110 kV (800 MVA, 11.1 km)"]
    # Reduced again, it has its transformer already
    validation.reduce_to_node_mesh(st, added)
    assert len(st.transformers) == 2 and len(added) == 1


def test_a_level_takes_one_transformer_from_the_next_level_above():
    """500, 275 and 154 kV in one node, with a 500/154 kV transformer: only
    the 275 kV level lacks one, and the 154 kV level keeps its own."""
    buses = [_bus("a500", 0, 500.0), _bus("a275", 0, 275.0), _bus("a154", 0, 154.0),
             _bus("b500", 1, 500.0, lat=21.5), _bus("b275", 1, 275.0, lat=21.5),
             _bus("b154", 1, 154.0, df=1.0, lat=21.5)]
    st = _state(buses, [_line(f"L{v}", f"a{v}", f"b{v}", float(v)) for v in (500, 275, 154)],
                [_tr("TA", "a500", "a154", 300.0), _tr("T1", "b500", "b275", 300.0),
                 _tr("T2", "b275", "b154", 300.0)])
    validation.reduce_to_node_mesh(st)
    here = [(t.from_voltage_kv, t.to_voltage_kv) for t in st.transformers if t.from_node == 0]
    assert sorted(here) == [(500.0, 154.0), (500.0, 275.0)]


def test_two_networks_that_meet_in_a_node_take_no_transformer():
    """A converter is what joins the 220 kV network of node A to the 110 kV
    one: a transformer between them would make them one network."""
    buses = [_bus("a220", 0, 220.0), _bus("a110", 0, 110.0),
             _bus("b220", 1, 220.0, df=1.0, lat=21.5), _bus("c110", 2, 110.0, df=1.0, lat=22.0)]
    st = _state(buses, [_line("hv", "a220", "b220", 220.0), _line("lv", "a110", "c110", 110.0)], [])
    st.freq_converters = [GuiFrequencyConverter(name="FC", from_bus="a220", to_bus="a110",
                                                from_node=0, to_node=0)]
    validation.reduce_to_node_mesh(st)
    assert st.transformers == [] and len(st.freq_converters) == 1


def test_a_node_is_drawn_as_one_substation():
    """Every level of a node sits at one point, so the single-line diagram
    draws the node as one substation with its transformers inside. Each
    level kept the mean position of its own buses, kilometres apart, and
    the diagram drew every level as a separate block. The branches keep the
    length between the buses they stand for."""
    from esfex.visualization.sld.graph_builder import build_elk_graph
    from esfex.visualization.workflows.grid_mapping_steps import _haversine_km

    buses = [_bus("a220", 0, 220.0, df=1.0, lat=21.0), _bus("a110", 0, 110.0, lat=21.1),
             _bus("b220", 1, 220.0, df=1.0, lat=21.5), _bus("b110", 1, 110.0, lat=21.8)]
    st = _state(buses,
                [_line("hv", "a220", "b220", 220.0), _line("lv", "a110", "b110", 110.0)],
                [_tr("TA", "a220", "a110", 300.0), _tr("TB", "b220", "b110", 300.0)])
    validation.reduce_to_node_mesh(st)
    for node, top in ((0, "node_0"), (1, "node_1")):
        here = {(b.latitude, b.longitude) for b in st.buses.values() if b.parent_node == node}
        assert here == {(st.buses[top].latitude, st.buses[top].longitude)}
    lv = _lines(st)[frozenset(("node_0_b1", "node_1_b1"))]
    assert lv.length_km == pytest.approx(_haversine_km(21.1, -80.0, 21.8, -80.0))
    groups = build_elk_graph(st)["nodeGroups"]
    assert sorted(len(g["busIds"]) for g in groups) == [2, 2]


def test_a_voltage_only_mismatched_lines_reach_is_not_a_level():
    """A generator terminal wired to its 34.5 kV bus by a "line", and a bus
    tagged 138 kV whose only line is a 110 kV line (an OSM tag error): no
    line runs between two buses of that voltage, so it is not a level. The
    bus joins the level it is wired to, and the reduced network has no line
    between buses of different voltages."""
    buses = [_bus("a34", 0, 34.5, df=1.0), _bus("gen", 0, 3.3),
             _bus("a110", 0, 110.0), _bus("x138", 0, 138.0),
             _bus("b110", 1, 110.0, df=1.0, lat=21.5), _bus("b34", 1, 34.5, lat=21.5)]
    st = _state(buses,
                [_line("gsu", "gen", "a34", 3.3), _line("tag", "a110", "x138", 110.0),
                 _line("lv", "a110", "b110", 110.0), _line("mv", "a34", "b34", 34.5)],
                [_tr("T", "a110", "a34", 100.0)])
    validation.reduce_to_node_mesh(st)
    assert {b.voltage_kv for b in st.buses.values() if b.parent_node == 0} == {110.0, 34.5}
    assert all(st.buses[ln.from_bus].voltage_kv == st.buses[ln.to_bus].voltage_kv
               for ln in _lines(st).values())


def test_a_stray_fragment_does_not_anchor_the_node():
    """Node T holds the main network's 275 and 77 kV levels and a 500 kV
    fragment of two buses that no transformer reaches. The fragment joins the
    nearest anchored level (275 kV); the node was merged into its highest
    level, the fragment, and every 275 kV line left became a 500/275 one."""
    buses = [_bus("t500", 0, 500.0), _bus("u500", 0, 500.0),
             _bus("t275", 0, 275.0), _bus("t77", 0, 77.0, df=1.0),
             _bus("x275", 1, 275.0, df=1.0, lat=21.5), _bus("y275", 1, 275.0, lat=21.5),
             _bus("x77", 1, 77.0, lat=21.5)]
    st = _state(buses,
                [_line("frag", "t500", "u500", 500.0), _line("hv", "t275", "x275", 275.0),
                 _line("hv2", "t275", "y275", 275.0), _line("x", "x275", "y275", 275.0),
                 _line("mv", "t77", "x77", 77.0)],
                [_tr("T", "t275", "t77", 200.0), _tr("X", "x275", "x77", 200.0)])
    validation.reduce_to_node_mesh(st)
    assert sorted(b.voltage_kv for b in st.buses.values() if b.parent_node == 0) == [77.0, 275.0]
    assert all(st.buses[ln.from_bus].voltage_kv == st.buses[ln.to_bus].voltage_kv
               for ln in _lines(st).values())


def test_equivalent_lines_run_at_the_buses_frequency():
    # Finding 21 of the Caribbean case: every equivalent line of a 60 Hz
    # system (Dominican Republic, Puerto Rico) kept the 50 Hz default
    st = _two_level_case()
    validation.reduce_to_node_mesh(st)
    eq = list(_lines(st).values())
    assert eq and {ln.frequency_hz for ln in eq} == {60.0}
    assert {ln.current_type for ln in eq} == {"AC"}


def test_a_node_holding_two_frequencies_keeps_a_bus_for_each():
    # A frequency converter station whose converter the data does not show
    # (or two systems meeting in one cluster) falls in one node: one bus for
    # both joined the 50 Hz and 60 Hz networks (Japan: east and west Honshu
    # through 18 equivalent lines)
    a50, a60 = _bus("a50", 0, 275.0), _bus("a60", 0, 275.0)
    b50, b60 = _bus("b50", 1, 275.0, lat=21.5), _bus("b60", 1, 275.0, lat=21.5)
    for b in (a50, b50):
        b.frequency_hz = 50.0
    st = _state([a50, a60, b50, b60],
                [_line("L50", "a50", "b50", 275.0),
                 _line("L60", "a60", "b60", 275.0)], [])
    validation.reduce_to_node_mesh(st)
    assert sorted(b.frequency_hz for b in st.buses.values()) == [
        50.0, 50.0, 60.0, 60.0]
    hz = {bid: b.frequency_hz for bid, b in st.buses.items()}
    for ln in _lines(st).values():
        assert hz[ln.from_bus] == hz[ln.to_bus] == ln.frequency_hz


def test_a_node_of_two_frequencies_keeps_one_set_of_levels_for_each():
    """Node 97 of Japan at 150 nodes: buses of both frequencies, and its
    60 Hz network in pieces that only meet in other nodes. Each piece was a
    set of buses of its own (eleven, six of them at 154 kV), so transformers
    the data has inside the node reached one piece only."""
    a = [_bus("p275", 0, 275.0), _bus("p154", 0, 154.0, df=0.5), _bus("q154", 0, 154.0, df=0.3),
         _bus("r154", 0, 154.0, df=0.2), _bus("a50", 0, 275.0)]
    b = [_bus("b275", 1, 275.0, lat=21.5), _bus("b154", 1, 154.0, lat=21.5),
         _bus("b50", 1, 275.0, lat=21.5)]
    for x in (a[-1], b[-1]):
        x.frequency_hz = 50.0
    st = _state(a + b, [_line("hv", "p275", "b275", 275.0), _line("q", "q154", "b154", 154.0),
                        _line("r", "r154", "b154", 154.0), _line("L50", "a50", "b50", 275.0)],
                [_tr("TA", "p275", "p154", 400.0), _tr("TB", "b275", "b154", 400.0)])
    validation.reduce_to_node_mesh(st)
    here = [x for x in st.buses.values() if x.parent_node == 0]
    assert sorted((x.voltage_kv, x.frequency_hz) for x in here) == [
        (154.0, 60.0), (275.0, 50.0), (275.0, 60.0)]
    [lv] = [x for x in here if x.voltage_kv == 154.0]
    assert lv.demand_fraction == pytest.approx(1.0)
    assert [t.rated_power_mva for t in st.transformers] == [400.0, 400.0]   # none added


def _strait(link=True, far_node=2):
    """North (nodes 0 and 1) and south (nodes 1 and 2) of a strait: node 1
    holds the shore of both, n1a/n1b and s1, and a fragment f1 beside s1. A
    DC link joins n1a to s2."""
    dc = [_bus("d1", 1, 250.0, lat=21.5), _bus("d2", 2, 250.0, lat=22.0)]
    for b in dc:
        b.current_type = "DC"
    buses = [_bus("n0", 0, 275.0, df=0.3, lat=21.0),
             _bus("n1a", 1, 275.0, df=0.2, lat=21.4), _bus("n1b", 1, 275.0, lat=21.41),
             _bus("s1", 1, 275.0, df=0.1, lat=21.6), _bus("f1", 1, 275.0, lat=21.61),
             _bus("s2", far_node, 275.0, df=0.4, lat=22.0), *dc]
    lines = [_line("N", "n0", "n1a", 275.0), _line("Nb", "n0", "n1b", 275.0),
             _line("S", "s1", "s2", 275.0, cap=6700.0)]
    if link:
        lines.append(_line("DC", "d1", "d2", 250.0, cap=300.0))
        lines[-1].current_type = "DC"
    st = _state(buses, lines, [], [GuiGeneratorInstance(
        "G", unit_key="G", name="G", gen_type="Non-renewable", fuel="Gas", node=1, bus="f1")])
    if link:
        st.acdc_converters = [
            GuiACDCConverter(name=n, from_bus=ac, to_bus=d, from_node=i, to_node=i)
            for n, ac, d, i in (("C1", "n1a", "d1", 1), ("C2", "s2", "d2", far_node))]
    return st


def test_two_networks_a_dc_link_joins_keep_a_bus_each():
    # Japan at 150 nodes: a node took in both shores of the Tsugaru strait
    # and its one bus joined Hokkaido to Honshu by a 6,703 MW AC line, where
    # there are 900 MW of DC
    st = _strait()
    validation.reduce_to_node_mesh(st)
    ac = [b for b in st.buses.values() if b.current_type == "AC"]
    assert sorted(b.parent_node for b in ac) == [0, 1, 1, 2]
    assert len({b.name for b in st.buses.values()}) == len(st.buses)
    by_node = {i: [b.bus_id for b in ac if b.parent_node == i] for i in range(3)}
    of = {frozenset((ln.from_bus, ln.to_bus)): ln.capacity_mw
          for ln in st.transmission_lines if ln.current_type != "DC"}
    north = next(b for b in by_node[1] if frozenset((by_node[0][0], b)) in of)
    south = next(b for b in by_node[1] if b != north)
    assert of == {frozenset((by_node[0][0], north)): 1000.0,
                  frozenset((south, by_node[2][0])): 6700.0}
    # The fragment, with its unit, joins the nearer of the two
    assert st.generators["G"].bus == south
    # The link still joins them, and each keeps its own load
    assert len(st.acdc_converters) == 2
    assert st.buses[north].demand_fraction == pytest.approx(2 / 3)
    assert st.buses[south].demand_fraction == pytest.approx(1 / 3)


@pytest.mark.parametrize("st", [
    pytest.param(_strait(link=False), id="no DC link"),
    pytest.param(_strait(far_node=1), id="one of them inside the node")])
def test_a_network_the_data_does_not_link_joins_the_nodes_bus(st):
    if len({b.parent_node for b in st.buses.values()}) == 2:
        st.nodes = st.nodes[:2]
    validation.reduce_to_node_mesh(st)
    ac = [b for b in st.buses.values() if b.current_type == "AC" and b.parent_node == 1]
    assert len(ac) == 1
