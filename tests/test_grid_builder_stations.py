"""Back-to-back stations in the Grid Builder.

A back-to-back station has no DC line in OpenStreetMap, so the build gave it
no converter: Japan came out without its three 50/60 Hz stations
(Shin-Shinano, Sakuma, Higashi-Shimizu). The bundled register holds those
stations with their rated power and the frequency and voltage of each side.
One that joins two frequencies is placed from it; one between two networks
of one frequency is named in the build report, the data not telling its two
sides apart.
"""

import pytest

pytest.importorskip("PySide6")

from esfex.utils import infrastructure_register  # noqa: E402
from esfex.utils.infrastructure_register import RegisteredStation  # noqa: E402
from esfex.visualization.data import validation  # noqa: E402
from esfex.visualization.data.gui_model import GuiModel  # noqa: E402
from esfex.visualization.workflows import grid_mapping_builder as gmb  # noqa: E402
from esfex.visualization.workflows.grid_mapping_fetchers import GridFeature  # noqa: E402

PLACE = (35.000, 138.000)


def _feat(ftype, name, lat, lng, **kw) -> GridFeature:
    return GridFeature(source="osm", feature_type=ftype, name=name,
                       latitude=lat, longitude=lng, **kw)


def _sub(name, lat, lng, kv, hz="50"):
    return _feat("substation", name, lat, lng, voltage_kv=kv,
                 raw_tags={"power": "substation", "voltage": str(int(kv * 1000)),
                           "frequency": hz},
                 frequency_hz=float(hz.split(";")[0]),
                 osm_id=f"sub/{name}")


def _line(name, a, b, kv, hz):
    return _feat("line", name, (a[0] + b[0]) / 2, (a[1] + b[1]) / 2,
                 voltage_kv=kv, line_coords=[a, b], num_circuits=1,
                 raw_tags={"power": "line", "voltage": str(int(kv * 1000)),
                           "frequency": f"{hz:g}"},
                 current_type="AC", frequency_hz=float(hz), osm_id=f"way/{name}")


def _station(ratings=(300.0,), hz=(50.0, 60.0), kv=(275.0, 275.0)):
    return RegisteredStation("xx-test-fc", "Test Frequency Converter", PLACE,
                             tuple(ratings), hz, kv)


def _build(feats, station, monkeypatch, reduce=False):
    monkeypatch.setattr(infrastructure_register, "registered_stations",
                        lambda: (station,))
    m = GuiModel()
    m._undo_suspended = True
    while m.state.nodes:
        m.remove_node(len(m.state.nodes) - 1)
    for name, la, lo in (("East", 35.0, 138.4), ("West", 35.0, 137.6)):
        m.update_node(m.add_node(name), centroid_lat=la, centroid_lng=lo)
    res = gmb.build_grid_from_features(m, feats, station_radius_km=1.0)
    if reduce:
        validation.reduce_to_node_mesh(m.state)
    return m.state, res


def _two_networks(west_end=(35.000, 138.000), west_kv=275.0):
    """A 50 Hz network to the east of the station and a 60 Hz one to the
    west, each a line from a substation of its own. The station states both
    frequencies, as Sakuma's does; the 60 Hz line ends at ``west_end``."""
    feats = [
        _sub("Converter station", *PLACE, 275.0, hz="50;60"),
        _sub("East far", 35.000, 138.400, 275.0, hz="50"),
        _line("E", PLACE, (35.000, 138.400), 275.0, 50),
        _sub("West far", 35.000, 137.600, west_kv, hz="60"),
        _line("W", west_end, (35.000, 137.600), west_kv, 60),
    ]
    if west_end != PLACE:
        feats.append(_sub("West yard", *west_end, west_kv, hz="60"))
    return feats


def _side(st, conv):
    a, b = st.buses[conv.from_bus], st.buses[conv.to_bus]
    return (a.frequency_hz, a.voltage_kv), (b.frequency_hz, b.voltage_kv)


class TestFrequencyConverterStations:
    def test_a_station_of_two_frequencies_takes_its_converter(self, monkeypatch):
        st, res = _build(_two_networks(), _station(), monkeypatch)
        (conv,) = st.freq_converters
        assert conv.name == "Test Frequency Converter"
        assert conv.rated_power_mva == pytest.approx(300.0)
        assert (conv.from_frequency_hz, conv.to_frequency_hz) == (50.0, 60.0)
        assert _side(st, conv) == ((50.0, 275.0), (60.0, 275.0))
        assert (conv.latitude, conv.longitude) == PLACE
        assert res.freq_converters_added == 1
        assert any("300 MW" in w and "(xx-test-fc)" in w for w in res.warnings)

    def test_the_two_networks_are_one_through_it(self, monkeypatch):
        """Without the converter the smaller network is an island."""
        st, _ = _build(_two_networks(), _station(), monkeypatch)
        import networkx as nx
        g = nx.Graph()
        g.add_nodes_from(st.buses)
        for br in (list(st.transmission_lines) + list(st.transformers)
                   + list(st.freq_converters)):
            g.add_edge(br.from_bus, br.to_bus)
        assert nx.number_connected_components(g) == 1

    def test_a_side_whose_lines_end_beside_the_station_is_reached(self, monkeypatch):
        """Sakuma: the 60 Hz lines end at a switching station 1.1 km away,
        and the station's own 60 Hz bus has nothing on it. The converter ends
        where the lines do, not at a bus the network does not reach."""
        yard = (35.000, 137.9879)          # 1.1 km west of the station
        st, _ = _build(_two_networks(west_end=yard), _station(), monkeypatch)
        empty = [bid for bid, b in st.buses.items()
                 if b.frequency_hz == 60.0
                 and gmb._haversine_km(*PLACE, b.latitude, b.longitude) < 0.5]
        assert empty and set(empty) <= gmb._unused_buses(st)
        (conv,) = st.freq_converters
        assert _side(st, conv) == ((50.0, 275.0), (60.0, 275.0))
        assert st.buses[conv.to_bus].name == "West yard"

    def test_no_bus_of_a_frequency_within_reach_names_the_station(self, monkeypatch):
        far = (35.000, 137.900)            # 9 km west: beyond the 5 km reach
        st, res = _build(_two_networks(west_end=far), _station(), monkeypatch)
        assert st.freq_converters == []
        assert res.freq_converters_added == 0
        assert any("are not placed" in w and "(xx-test-fc)" in w
                   for w in res.warnings)

    def test_each_side_is_the_bus_of_its_registered_voltage(self, monkeypatch):
        """Higashi-Shimizu: 275 kV at 60 Hz, 154 kV at 50 Hz, the station
        tagged 275 kV at both frequencies."""
        feats = [
            _sub("Converter station", *PLACE, 275.0, hz="50;60"),
            _sub("East far", 35.000, 138.400, 154.0, hz="50"),
            _line("E", (35.001, 138.000), (35.000, 138.400), 154.0, 50),
            _sub("West far", 35.000, 137.600, 275.0, hz="60"),
            _line("W", PLACE, (35.000, 137.600), 275.0, 60),
        ]
        station = _station(hz=(60.0, 50.0), kv=(275.0, 154.0))
        st, _ = _build(feats, station, monkeypatch)
        (conv,) = st.freq_converters
        assert (conv.from_frequency_hz, conv.to_frequency_hz) == (60.0, 50.0)
        assert _side(st, conv) == ((60.0, 275.0), (50.0, 154.0))

    def test_sources_that_disagree_on_the_rating_name_the_station(self, monkeypatch):
        st, res = _build(_two_networks(), _station(ratings=(500.0, 550.0)),
                         monkeypatch)
        assert st.freq_converters == []
        assert any("500 / 550 MW, 50/60 Hz" in w for w in res.warnings)

    def test_the_converter_survives_the_reduction_to_nodes(self, monkeypatch):
        st, _ = _build(_two_networks(), _station(), monkeypatch, reduce=True)
        (conv,) = st.freq_converters
        assert conv.from_bus != conv.to_bus
        assert {st.buses[conv.from_bus].frequency_hz,
                st.buses[conv.to_bus].frequency_hz} == {50.0, 60.0}


class TestStationsOfOneFrequency:
    def _features(self):
        return [
            _sub("Tie station", *PLACE, 230.0, hz="60"),
            _sub("East far", 35.000, 138.400, 230.0, hz="60"),
            _line("E", PLACE, (35.000, 138.400), 230.0, 60),
            _sub("West far", 35.000, 137.600, 230.0, hz="60"),
            _line("W", PLACE, (35.000, 137.600), 230.0, 60),
        ]

    def test_it_is_named_with_its_rating_and_its_buses(self, monkeypatch):
        station = _station(ratings=(200.0,), hz=(60.0, 60.0), kv=(230.0, 230.0))
        st, res = _build(self._features(), station, monkeypatch)
        assert st.freq_converters == []
        (named,) = [w for w in res.warnings if "(xx-test-fc)" in w]
        assert "are not placed" in named
        assert "Test Frequency Converter: 200 MW, 60 Hz; Tie station (230 kV, 60 Hz)" in named

    def test_one_whose_frequencies_the_register_does_not_state(self, monkeypatch):
        station = _station(ratings=(), hz=(0.0, 0.0), kv=(0.0, 0.0))
        _, res = _build(self._features(), station, monkeypatch)
        (named,) = [w for w in res.warnings if "(xx-test-fc)" in w]
        assert "Test Frequency Converter; Tie station (230 kV, 60 Hz)" in named

    def test_a_station_away_from_the_network_is_not_mentioned(self, monkeypatch):
        station = RegisteredStation("xx-far", "Far station", (36.0, 139.0),
                                    (200.0,), (60.0, 60.0), (230.0, 230.0))
        _, res = _build(self._features(), station, monkeypatch)
        assert not any("xx-far" in w for w in res.warnings)


def test_the_register_gives_the_stations_in_service():
    from esfex.utils.infrastructure_register import registered_stations
    stations = {s.asset_id: s for s in registered_stations()}
    shinano = stations["jp-shin-shinano-fc"]
    assert shinano.rated_mw == 600.0            # both units, not one (300)
    assert shinano.frequency_hz == (50.0, 60.0)
    assert shinano.voltage_kv == (275.0, 275.0)
    assert shinano.joins_two_frequencies
    # no status fact: in service
    assert stations["jp-sakuma-fc"].rated_mw == 300.0
    # today's unit, neither its first stage (100) nor the expansion (900)
    shimizu = stations["jp-higashi-shimizu-fc"]
    assert (shimizu.rated_mw, shimizu.frequency_hz, shimizu.voltage_kv) == (
        300.0, (60.0, 50.0), (275.0, 154.0))
    # sources that disagree
    assert stations["uy-melo"].ratings_mw == (500.0, 550.0)
    assert stations["uy-melo"].rated_mw == 0.0
    # one frequency on both sides
    assert not stations["us-miles-city"].joins_two_frequencies
    # decommissioned, under construction without coordinates
    assert not {"jp-minami-fukumitsu-btb", "jp-shin-sakuma-fc",
                "de-etzenricht-b2b"} & stations.keys()
