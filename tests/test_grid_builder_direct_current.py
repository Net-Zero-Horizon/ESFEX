"""Direct current in the Grid Builder.

OSM tags a DC line or cable ``frequency=0``. The Grid Builder read direct
current from ``line=dc`` only, so Japan's four DC links (Hokkaido–Honshu,
Hokuto–Imabetsu, Kii Channel, Hida–Shinano) were built as AC lines: they
ended on AC buses of a near voltage, took invented 250/66 kV transformers at
their cable landings and tied Hokkaido to Honshu as one synchronous area.

Direct current is now read as PyPSA-Earth and PyPSA-Eur read it, and built
as PyPSA-Earth builds it: DC buses apart from the AC ones, a converter
between the DC bus of a station and its AC bus of the closest voltage, and
each chain of DC lines as one link between its end points.
"""

import pytest

pytest.importorskip("PySide6")

from esfex.visualization.data import validation  # noqa: E402
from esfex.visualization.data.gui_model import (  # noqa: E402
    GuiACDCConverter,
    GuiBus,
    GuiGeneratorInstance,
    GuiModel,
    GuiNode,
    GuiSystemState,
    GuiTransmissionLine,
    is_dc,
)
from esfex.visualization.workflows import grid_mapping_builder as gmb  # noqa: E402
from esfex.visualization.workflows.grid_mapping_fetchers import (  # noqa: E402
    GridFeature,
    OSMGridFetcher,
)
from esfex.visualization.workflows.grid_mapping_quality import (  # noqa: E402
    delivery_buses,
    estimate_dc_line_capacity_mw,
    estimate_line_capacity_mw,
)

# ── Reading the data ──────────────────────────────────────────────────


def _element(**tags):
    return OSMGridFetcher((0.0, 0.0, 1.0, 1.0))._process_element(
        tags=tags, lat=0.5, lng=0.5, osm_id="way/1")


class TestDirectCurrentTags:
    @pytest.mark.parametrize("tags,current", [
        ({"frequency": "0"}, "DC"),
        ({"frequency": "0.0"}, "DC"),
        ({"frequency": "0;50"}, "DC"),          # the first value counts
        ({"line": "dc"}, "DC"),                 # the older way to tag it
        ({"frequency": "50"}, "AC"),
        ({"frequency": "50;0"}, "AC"),
        ({"frequency": "16.7"}, "AC"),
        ({"frequency": "unknown"}, "AC"),
        ({}, "AC"),
    ])
    def test_frequency_zero_is_direct_current(self, tags, current):
        feat = _element(power="line", voltage="250000", **tags)
        assert feat.current_type == current

    def test_a_cable_is_read_the_same_way(self):
        feat = _element(power="cable", voltage="250000", frequency="0")
        assert feat.current_type == "DC"

    def test_a_dc_circuit_has_two_conductors(self):
        dc = _element(power="line", voltage="250000", frequency="0", cables="4")
        ac = _element(power="line", voltage="250000", frequency="50", cables="6")
        assert (dc.num_circuits, ac.num_circuits) == (2, 2)

    def test_a_converter_without_a_rating_has_none(self):
        # It carried 100 MW, a number the data does not give
        assert _element(power="converter").capacity_mw == 0.0
        assert _element(power="converter", rating="300 MW").capacity_mw == 300.0


# ── Building ──────────────────────────────────────────────────────────


def _feat(ftype, name, lat, lng, **kw) -> GridFeature:
    return GridFeature(source="osm", feature_type=ftype, name=name,
                       latitude=lat, longitude=lng, **kw)


def _sub(name, lat, lng, kv):
    return _feat("substation", name, lat, lng, voltage_kv=kv,
                 raw_tags={"voltage": str(int(kv * 1000))}, osm_id=f"sub/{name}")


def _line(name, a, b, kv, dc=False, circuits=1):
    tags = {"voltage": str(int(kv * 1000)), "frequency": "0" if dc else "50"}
    return _feat("line", name, (a[0] + b[0]) / 2, (a[1] + b[1]) / 2,
                 voltage_kv=kv, raw_tags=tags, line_coords=[a, b],
                 num_circuits=circuits, current_type="DC" if dc else "AC",
                 frequency_hz=0.0 if dc else 50.0, osm_id=f"way/{name}")


def _model(nodes):
    m = GuiModel()
    m._undo_suspended = True
    while m.state.nodes:
        m.remove_node(len(m.state.nodes) - 1)
    for name, la, lo in nodes:
        m.update_node(m.add_node(name), centroid_lat=la, centroid_lng=lo)
    return m


# A link like Hokkaido–Honshu: an overhead line from the southern station to
# a cable landing, a submarine cable, and an overhead line to the northern
# station. The cable has two circuits, so the three parts stay three lines.
SOUTH_END, LANDING_S = (40.802, 141.200), (41.465, 140.890)
LANDING_N, NORTH_END = (41.765, 140.859), (41.931, 140.661)


def _link_features():
    return [
        # South: a 275 kV station 220 m from the DC end, with its line
        _sub("South", 40.800, 141.200, 275.0),
        _sub("South far", 40.500, 141.200, 275.0),
        _line("S", (40.800, 141.200), (40.500, 141.200), 275.0),
        # North: a 66 kV station 110 m from the DC end and a 187 kV one 440 m
        # from it, each with its line
        _sub("North 66", 41.930, 140.661, 66.0),
        _sub("North 66 far", 41.900, 140.300, 66.0),
        _line("N66", (41.930, 140.661), (41.900, 140.300), 66.0),
        _sub("North 187", 41.935, 140.661, 187.0),
        _sub("North 187 far", 42.200, 140.661, 187.0),
        _line("N187", (41.935, 140.661), (42.200, 140.661), 187.0),
        # A 66 kV station beside the southern cable landing, with its line
        _sub("Landing 66", 41.4651, 140.8901, 66.0),
        _sub("Landing 66 far", 41.300, 140.900, 66.0),
        _line("L66", (41.4651, 140.8901), (41.300, 140.900), 66.0),
        # The link
        _line("DC south", SOUTH_END, LANDING_S, 250.0, dc=True),
        _line("DC cable", LANDING_S, LANDING_N, 250.0, dc=True, circuits=2),
        _line("DC north", LANDING_N, NORTH_END, 250.0, dc=True),
        # A plant at the landing
        _feat("generator", "Plant", 41.466, 140.891, capacity_mw=40.0,
              fuel="Oil", gen_type="Thermal", osm_id="g1"),
    ]


@pytest.fixture
def _empty_register(monkeypatch):
    """The link of these tests runs where Hokkaido–Honshu does; without the
    register its lines keep their estimate."""
    from esfex.utils import infrastructure_register
    monkeypatch.setattr(infrastructure_register, "registered_links", lambda: ())


def _built_link():
    m = _model([("North", 41.93, 140.66), ("Mid", 41.45, 140.90),
                ("South", 40.80, 141.20)])
    res = gmb.build_grid_from_features(m, _link_features(), station_radius_km=1.0)
    return m.state, res


class TestRegisteredLinks:
    """Finding 8 of the Japan–Korea case: the bundled database holds the
    rated power of the HVDC links, and the build estimated it from the
    voltage (819 MW for Hokkaido–Honshu, which is 600 MW)."""

    NODES = [("North", 41.93, 140.66), ("Mid", 41.45, 140.90),
             ("South", 40.80, 141.20)]

    def _build(self, feats):
        m = _model(self.NODES)
        res = gmb.build_grid_from_features(m, feats, station_radius_km=1.0)
        return m.state, res

    @staticmethod
    def _dc(st):
        return [ln for ln in st.transmission_lines if is_dc(ln)]

    def test_the_link_has_its_rated_power_whatever_its_circuits(self):
        # One circuit, two in the cable, one again: 600 MW, not 600 each
        st, res = self._build(_link_features())
        assert [ln.capacity_mw for ln in self._dc(st)] == [pytest.approx(600.0)] * 3
        assert [c.rated_power_mva for c in st.acdc_converters] == [
            pytest.approx(600.0)] * 2
        assert any("600 MW (jp-hokkaido-honshu-hvdc)" in w for w in res.warnings)
        validation.reduce_to_node_mesh(st)
        assert [ln.capacity_mw for ln in self._dc(st)] == [pytest.approx(600.0)]

    def test_two_cables_laid_apart_share_it(self):
        # Two cables by routes of their own between the two landings, and
        # overhead parts that carry more than both
        feats = [f for f in _link_features() if f.name != "DC cable"]
        for f in feats:
            if f.name in ("DC south", "DC north"):
                f.num_circuits = 4
        for i, lng in enumerate((140.80, 140.95)):
            mid = (41.6, lng)
            feats += [_line(f"DC {i} a", LANDING_S, mid, 250.0, dc=True, circuits=2),
                      _line(f"DC {i} b", mid, LANDING_N, 250.0, dc=True)]
        st, _ = self._build(feats)
        ends = {c.to_bus for c in st.acdc_converters}
        by_part = {True: [], False: []}
        for ln in self._dc(st):
            by_part[bool({ln.from_bus, ln.to_bus} & ends)].append(ln.capacity_mw)
        # Each cable's 300 MW is that of its smaller part
        assert by_part[True] == [pytest.approx(600.0)] * 2
        assert sorted(by_part[False]) == [pytest.approx(300.0)] * 2 + [
            pytest.approx(600.0)] * 2

    def test_a_rating_the_data_states_wins(self):
        feats = _link_features()
        next(f for f in feats if f.name == "DC cable").capacity_mw = 250.0
        st, _ = self._build(feats)
        assert sorted(ln.capacity_mw for ln in self._dc(st)) == [
            pytest.approx(409.5), pytest.approx(409.5), pytest.approx(500.0)]

    def test_a_link_with_one_end_elsewhere_is_another_link(self):
        feats = [f for f in _link_features() if f.name != "DC south"]
        st, res = self._build(feats)
        assert {round(ln.capacity_mw, 1) for ln in self._dc(st)} == {409.5, 819.0}
        assert not any("jp-hokkaido" in w for w in res.warnings)


def test_the_register_gives_one_rating_for_the_whole_link():
    from esfex.utils.infrastructure_register import registered_links
    mw = {link.asset_id: link.rated_mw for link in registered_links()}
    # neither a pole (450, 700), nor a design not built (2,800), nor the
    # second pole under construction
    assert mw["jp-hida-shinano-hvdc"] == 900.0
    assert mw["jp-kii-channel-hvdc"] == 1400.0
    assert mw["jp-new-hokkaido-honshu-hvdc"] == 300.0
    # sources that disagree, several terminals, out of service
    assert not {"gb-western-link", "cn-kunliulong", "se-gotland-1"} & mw.keys()


@pytest.mark.usefixtures("_empty_register")
class TestDirectCurrentLink:
    def test_dc_lines_end_on_dc_buses(self):
        st, _ = _built_link()
        dc_lines = [ln for ln in st.transmission_lines if is_dc(ln)]
        assert len(dc_lines) == 3
        for ln in st.transmission_lines:
            ends = {is_dc(st.buses[ln.from_bus]), is_dc(st.buses[ln.to_bus])}
            assert ends == {is_dc(ln)}
        # two ends and two landings
        assert sum(is_dc(b) for b in st.buses.values()) == 4

    def test_each_end_takes_a_converter_to_the_closest_voltage(self):
        st, res = _built_link()
        ends = {(st.buses[c.from_bus].name, st.buses[c.from_bus].voltage_kv,
                 is_dc(st.buses[c.to_bus])) for c in st.acdc_converters}
        # North: the 187 kV station, not the nearer 66 kV one
        assert ends == {("South", 275.0, True), ("North 187", 187.0, True)}
        assert any(w.startswith("Direct current: 2 converter(s)")
                   for w in res.warnings)

    def test_a_cable_landing_takes_no_converter_and_no_transformer(self):
        st, _ = _built_link()
        dc = {bid for bid, b in st.buses.items() if is_dc(b)}
        assert not any(t.from_bus in dc or t.to_bus in dc for t in st.transformers)
        with_converter = {c.to_bus for c in st.acdc_converters}
        landings = dc - with_converter
        assert len(landings) == 2
        # the 66 kV station 15 m from the southern landing stays apart
        assert all(st.buses[b].voltage_kv == 250.0 for b in landings)

    def test_the_converter_is_rated_as_the_lines_it_serves(self):
        st, _ = _built_link()
        one = estimate_dc_line_capacity_mw(250.0, 1)
        assert [c.rated_power_mva for c in st.acdc_converters] == [
            pytest.approx(one)] * 2

    def test_a_dc_line_without_a_rating_takes_the_dc_estimate(self):
        # V × 1.638 kA per circuit (PyPSA-Earth's DC line type), not the
        # estimate of an AC line of its voltage, three times as much
        assert estimate_dc_line_capacity_mw(250.0, 1) == pytest.approx(409.5)
        assert estimate_dc_line_capacity_mw(250.0, 2) == pytest.approx(819.0)
        assert estimate_dc_line_capacity_mw(500.0, 2) == pytest.approx(1638.0)
        assert estimate_dc_line_capacity_mw(0.0, 2) == 0.0
        assert estimate_line_capacity_mw(250.0, 1) > 1.8 * 409.5
        st, _ = _built_link()
        for ln in st.transmission_lines:
            if is_dc(ln):
                assert ln.capacity_mw == pytest.approx(
                    409.5 * ln.num_circuits)

    def test_a_rated_dc_line_keeps_its_rating(self):
        m = _model([("North", 41.93, 140.66), ("Mid", 41.45, 140.90),
                    ("South", 40.80, 141.20)])
        feats = _link_features()
        for f in feats:
            if f.feature_type == "line" and f.current_type == "DC":
                f.capacity_mw = 300.0
        gmb.build_grid_from_features(m, feats, station_radius_km=1.0)
        dc = [ln for ln in m.state.transmission_lines if is_dc(ln)]
        assert dc and all(
            ln.capacity_mw == pytest.approx(300.0 * ln.num_circuits) for ln in dc)

    def test_a_rating_in_the_data_wins(self):
        m = _model([("North", 41.93, 140.66), ("Mid", 41.45, 140.90),
                    ("South", 40.80, 141.20)])
        station = _feat("converter", "Hakodate", 41.9312, 140.6612,
                        raw_tags={"power": "converter", "rating": "300 MW"},
                        capacity_mw=300.0, osm_id="way/c")
        gmb.build_grid_from_features(m, _link_features() + [station],
                                     station_radius_km=1.0)
        by_name = {c.name: c.rated_power_mva for c in m.state.acdc_converters}
        assert by_name["Hakodate"] == 300.0 and len(by_name) == 2

    def test_no_unit_sits_on_a_dc_bus(self):
        st, _ = _built_link()
        (g,) = st.generators.values()
        assert st.buses[g.bus].name == "Landing 66"

    def test_the_converter_follows_a_station_without_lines(self):
        # Imabetsu: the converter station's own busbars are all the data
        # gives it; the 275 kV line arrives at a station 2 km away
        m = _model([("A", 41.0, 140.5), ("B", 41.5, 140.5)])
        feats = [
            _sub("South", 41.000, 140.500, 275.0),
            _sub("South far", 40.700, 140.500, 275.0),
            _line("S", (41.000, 140.500), (40.700, 140.500), 275.0),
            _sub("Converter station", 41.5005, 140.500, 275.0),
            _sub("Rail", 41.520, 140.500, 275.0),
            _sub("Rail far", 41.800, 140.500, 275.0),
            _line("R", (41.520, 140.500), (41.800, 140.500), 275.0),
            _line("DC", (41.001, 140.500), (41.500, 140.500), 250.0, dc=True),
        ]
        gmb.build_grid_from_features(m, feats, station_radius_km=1.0)
        st = m.state
        assert {st.buses[c.from_bus].name for c in st.acdc_converters} == {
            "South", "Rail"}
        assert "Converter station" not in {b.name for b in st.buses.values()}

    @pytest.mark.parametrize("far_hz,expected", [
        ("60", 50.0), ("50", 60.0), (None, 60.0)])
    def test_a_station_with_two_frequencies_gives_the_other_one(self, far_hz, expected):
        # Shin-Shinano, Japan: 50 and 60 Hz buses of one voltage in one
        # station. The link's far end tells which side it is for; an end
        # that states no frequency has the map's (Hokkaido, 50 Hz)
        def ac(name, a, b, hz):
            f = _line(name, a, b, 275.0)
            f.frequency_hz = float(hz or 0)
            f.raw_tags = {"voltage": "275000", **({"frequency": hz} if hz else {})}
            return f

        for near_60 in (0.001, 0.004):      # whichever bus is the nearer one
            m = _model([("Far", 43.0, 143.0), ("Station", 43.5, 143.0)])
            feats = [
                ac("F", (43.000, 143.0), (42.700, 143.0), far_hz),
                ac("S50", (43.505 - near_60, 143.0), (43.505, 143.5), "50"),
                ac("S60", (43.500 + near_60, 143.0), (43.520, 142.5), "60"),
                _line("DC", (43.001, 143.0), (43.500, 143.0), 250.0, dc=True),
            ]
            res = gmb.build_grid_from_features(m, feats, station_radius_km=1.0)
            st = m.state
            assert len(st.acdc_converters) == 2
            (bus,) = [st.buses[c.from_bus] for c in st.acdc_converters
                      if st.buses[c.from_bus].latitude > 43.2]
            assert bus.frequency_hz == expected
            assert any(f"(275 kV, {expected:g} Hz, " in w for w in res.warnings)

    def test_a_converter_no_dc_line_reaches_is_left_out_and_named(self):
        # A back-to-back station: the data gives it no DC side
        m = _model([("A", 41.0, 140.5), ("B", 41.5, 140.5)])
        feats = [
            _sub("South", 41.000, 140.500, 275.0),
            _sub("South far", 40.700, 140.500, 275.0),
            _line("S", (41.000, 140.500), (40.700, 140.500), 275.0),
            _feat("converter", "Back to back", 41.0005, 140.500,
                  raw_tags={"power": "converter", "frequency": "50;60"},
                  osm_id="way/b2b"),
        ]
        res = gmb.build_grid_from_features(m, feats, station_radius_km=1.0)
        assert m.state.acdc_converters == []
        assert not any(is_dc(b) for b in m.state.buses.values())
        assert any("1 converter(s) of the data have no DC line" in w
                   and "Back to back" in w for w in res.warnings)

    def test_an_end_without_an_ac_bus_in_its_station_is_reported(self):
        m = _model([("A", 41.0, 140.5), ("B", 41.5, 140.5)])
        feats = [
            _sub("South", 41.000, 140.500, 275.0),
            _sub("South far", 40.700, 140.500, 275.0),
            _line("S", (41.000, 140.500), (40.700, 140.500), 275.0),
            _line("DC", (41.001, 140.500), (41.500, 140.500), 250.0, dc=True),
        ]
        res = gmb.build_grid_from_features(m, feats, station_radius_km=1.0)
        assert len(m.state.acdc_converters) == 1
        assert any("1 end(s) of DC links have no AC bus within 1 km" in w
                   for w in res.warnings)


# ── Reducing ──────────────────────────────────────────────────────────


class TestDirectCurrentReduction:
    @pytest.mark.usefixtures("_empty_register")
    def test_the_chain_is_one_link_between_its_ends(self):
        st, _ = _built_link()
        full = sum(float(ln.length_km) for ln in st.transmission_lines if is_dc(ln))
        validation.reduce_to_node_mesh(st)
        node = {n.index: n.name for n in st.nodes}
        (link,) = [ln for ln in st.transmission_lines if is_dc(ln)]
        a, b = st.buses[link.from_bus], st.buses[link.to_bus]
        assert is_dc(a) and is_dc(b)
        assert {node[a.parent_node], node[b.parent_node]} == {"North", "South"}
        # the smallest capacity and circuit count of its parts, their length
        assert link.capacity_mw == pytest.approx(estimate_dc_line_capacity_mw(250.0, 1))
        assert link.num_circuits == 1
        assert link.length_km == pytest.approx(full)
        assert len(link.waypoints) == 4          # the landings stay on the map

    def test_the_landing_node_keeps_no_dc_bus(self):
        st, _ = _built_link()
        validation.reduce_to_node_mesh(st)
        node = {n.index: n.name for n in st.nodes}
        dc = [b for b in st.buses.values() if is_dc(b)]
        assert sorted(node[b.parent_node] for b in dc) == ["North", "South"]
        assert {b.name for b in dc} == {"North (250 kV DC)", "South (250 kV DC)"}

    def test_converters_join_the_two_sides_and_nothing_else_does(self):
        st, _ = _built_link()
        validation.reduce_to_node_mesh(st)
        dc = {bid for bid, b in st.buses.items() if is_dc(b)}
        assert len(st.acdc_converters) == 2
        for c in st.acdc_converters:
            assert c.from_bus not in dc and c.to_bus in dc
        assert {st.buses[c.from_bus].voltage_kv for c in st.acdc_converters} == {
            275.0, 187.0}
        assert not any(t.from_bus in dc or t.to_bus in dc for t in st.transformers)
        for ln in st.transmission_lines:
            assert (ln.from_bus in dc) == (ln.to_bus in dc) == is_dc(ln)

    def test_demand_stays_on_the_ac_side(self):
        st, _ = _built_link()
        validation.reduce_to_node_mesh(st)
        for b in st.buses.values():
            if is_dc(b):
                assert b.demand_fraction == 0.0 and b.role == "connection"
        by_node: dict = {}
        for b in st.buses.values():
            by_node[b.parent_node] = by_node.get(b.parent_node, 0.0) + b.demand_fraction
        assert all(v == pytest.approx(1.0) for v in by_node.values())

    def test_two_links_of_one_node_stay_two_dc_buses(self):
        # Hokuto holds an end of both northern links
        nodes = [GuiNode(index=0, name="Hub"), GuiNode(index=1, name="East"),
                 GuiNode(index=2, name="West")]

        def bus(bid, node, kv, dc=False, lat=41.0, lng=140.0):
            return GuiBus(bus_id=bid, name=bid, parent_node=node, voltage_kv=kv,
                          current_type="DC" if dc else "AC", frequency_hz=50.0,
                          latitude=lat, longitude=lng)

        def line(lid, fb, tb, kv, dc=False, cap=300.0):
            return GuiTransmissionLine(
                line_id=lid, from_bus=fb, to_bus=tb, capacity_mw=cap, voltage_kv=kv,
                reactance_pu=0.05, resistance_pu=0.005, length_km=50.0,
                current_type="DC" if dc else "AC")

        st = GuiSystemState()
        st.nodes = nodes
        st.buses = {b.bus_id: b for b in [
            bus("h", 0, 275.0), bus("h1", 0, 250.0, dc=True),
            bus("h2", 0, 250.0, dc=True, lat=41.01),
            bus("e", 1, 275.0, lng=141.0), bus("e1", 1, 250.0, dc=True, lng=141.0),
            bus("w", 2, 275.0, lng=139.0), bus("w1", 2, 250.0, dc=True, lng=139.0),
        ]}
        st.transmission_lines = [
            line("ac1", "h", "e", 275.0), line("ac2", "h", "w", 275.0),
            line("d1", "h1", "e1", 250.0, dc=True, cap=600.0),
            line("d2", "h2", "w1", 250.0, dc=True, cap=300.0),
        ]
        st.acdc_converters = [
            GuiACDCConverter(name=n, from_bus=a, to_bus=d, rated_power_mva=mw)
            for n, a, d, mw in [("c1", "h", "h1", 600.0), ("c2", "e", "e1", 600.0),
                                ("c3", "h", "h2", 300.0), ("c4", "w", "w1", 300.0)]]
        st.generators, st.batteries = {}, {}
        validation.reduce_to_node_mesh(st)
        hub_dc = sorted(b.name for b in st.buses.values()
                        if is_dc(b) and b.parent_node == 0)
        assert hub_dc == ["Hub (250 kV DC 1)", "Hub (250 kV DC 2)"]
        caps = sorted(ln.capacity_mw for ln in st.transmission_lines if is_dc(ln))
        assert caps == [300.0, 600.0]
        assert len(st.acdc_converters) == 4


# ── Units and demand ──────────────────────────────────────────────────


def test_a_unit_of_a_dropped_component_goes_to_an_ac_bus():
    def bus(bid, node, lat, dc=False):
        return GuiBus(bus_id=bid, name=bid, parent_node=node, voltage_kv=250.0,
                      current_type="DC" if dc else "AC", latitude=lat, longitude=140.0)

    st = GuiSystemState()
    st.nodes = [GuiNode(index=i, name=f"N{i}") for i in range(3)]
    st.buses = {b.bus_id: b for b in [
        bus("a1", 0, 41.0), bus("a2", 0, 40.5),
        bus("d1", 0, 41.0, dc=True), bus("d2", 1, 42.0, dc=True),
        bus("x", 2, 42.01),
    ]}
    st.transmission_lines = [
        GuiTransmissionLine(line_id="ac", from_bus="a1", to_bus="a2", capacity_mw=100.0),
        GuiTransmissionLine(line_id="dc", from_bus="d1", to_bus="d2",
                            capacity_mw=100.0, current_type="DC"),
    ]
    st.acdc_converters = [GuiACDCConverter(name="c", from_bus="a1", to_bus="d1")]
    st.generators = {"g": GuiGeneratorInstance(
        instance_id="g", unit_key="uk", name="g", gen_type="Thermal",
        fuel="Diesel", bus="x", node=2, rated_power=20.0)}
    st.batteries = {}
    validation.drop_isolated_components(st, min_buses=2, keep_largest=True)
    # d2 is 1 km away, a1 111 km
    assert st.generators["g"].bus == "a1"


def test_a_dc_bus_takes_no_demand():
    ac = GuiBus(bus_id="a", parent_node=0, voltage_kv=275.0)
    dc = GuiBus(bus_id="d", parent_node=0, voltage_kv=250.0, current_type="DC")
    st = GuiSystemState()
    st.buses = {"a": ac, "d": dc}
    st.transmission_lines, st.transformers = [], []
    st.generators, st.batteries = {}, {}
    assert delivery_buses(st, [dc, ac]) == [ac]
