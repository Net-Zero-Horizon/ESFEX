"""OSM ways tagged with several voltages (Caribbean finding 9).

A way that carries two circuit sets on shared towers is tagged with both
voltages, ``voltage=115000;230000`` (Puerto Rico: 18 ways). The Grid Builder
read one voltage per line, the highest, and the first ``circuits`` value, so
the 115 kV circuits were lost. PyPSA-Eur's OSM cleaning splits such a way
into one line per voltage (``clean_osm_data._split_cells``), each with its
share of the circuits (``_clean_lines``); the builder now does the same.
"""

import pytest

pytest.importorskip("PySide6")

from esfex.visualization.data.gui_model import GuiModel  # noqa: E402
from esfex.visualization.workflows import grid_mapping_builder as gmb  # noqa: E402
from esfex.visualization.workflows.grid_mapping_fetchers import (  # noqa: E402
    GridFeature,
    split_multi_voltage_lines,
    voltage_level_summary,
)


def _way(voltage, osm_id="way/7", source="osm", kv=None, dc=False, **tags):
    tags = {"power": "line", "voltage": voltage, **tags}
    return GridFeature(source=source, feature_type="line", name="L",
                       latitude=0.5, longitude=0.5, voltage_kv=kv or 230.0,
                       raw_tags=tags, line_coords=[(0.0, 0.0), (1.0, 1.0)],
                       current_type="DC" if dc else "AC", osm_id=osm_id)


def _split(feat, floor=0.0):
    return [(f.osm_id, f.voltage_kv, f.num_circuits)
            for f in split_multi_voltage_lines([feat], floor)]


class TestSplit:
    def test_one_line_per_voltage_in_tag_order(self):
        assert _split(_way("115000;230000", circuits="1;2")) == [
            ("way/7-1", 115.0, 1), ("way/7-2", 230.0, 2)]

    def test_a_single_circuits_value_is_shared_out(self):
        # PyPSA-Eur: max(1, circuits // voltages)
        assert _split(_way("230000;115000", circuits="4")) == [
            ("way/7-1", 230.0, 2), ("way/7-2", 115.0, 2)]
        assert _split(_way("230000;115000", circuits="1")) == [
            ("way/7-1", 230.0, 1), ("way/7-2", 115.0, 1)]

    def test_cables_give_the_circuits_without_a_circuits_tag(self):
        assert _split(_way("230000;115000", cables="6;3")) == [
            ("way/7-1", 230.0, 2), ("way/7-2", 115.0, 1)]
        assert _split(_way("230000;115000", cables="12")) == [
            ("way/7-1", 230.0, 2), ("way/7-2", 115.0, 2)]
        # Two conductors per DC circuit, as for a way of one voltage
        assert _split(_way("500000;250000", cables="4;2", dc=True)) == [
            ("way/7-1", 500.0, 2), ("way/7-2", 250.0, 1)]

    def test_a_circuits_list_of_another_length_gives_one_each(self):
        assert _split(_way("230000;115000", circuits="1;1;2")) == [
            ("way/7-1", 230.0, 1), ("way/7-2", 115.0, 1)]

    def test_the_same_voltage_twice_is_one_line_with_both_circuits(self):
        # PyPSA-Eur's _aggregate_lines sums them; the old reading kept "1"
        assert _split(_way("110000;110000", circuits="1;1", kv=110.0)) == [
            ("way/7", 110.0, 2)]

    def test_a_rating_per_voltage_goes_with_it_and_one_for_the_way_does_not(self):
        per = split_multi_voltage_lines([_way("230000;115000", rating="300;100")])
        assert [f.capacity_mw for f in per] == [300.0, 100.0]
        whole = _way("230000;115000", rating="400")
        whole.capacity_mw = 400.0
        # The way's rating is not either line's: each is rated by its level
        assert [f.capacity_mw for f in split_multi_voltage_lines([whole])] == [0.0, 0.0]

    def test_a_rating_of_the_same_voltage_twice_stays_per_circuit(self):
        # 2 circuits of 100 MW and 1 of 400 MW: 600 MW over 3 circuits
        [f] = split_multi_voltage_lines([_way("110000;110000", circuits="2;1",
                                              rating="100;400", kv=110.0)])
        assert (f.num_circuits, f.capacity_mw) == (3, 200.0)

    def test_a_frequency_per_voltage_goes_with_it(self):
        # A railway line of 16.7 Hz on the towers of a 50 Hz one
        lines = split_multi_voltage_lines([_way(
            "220000;110000", circuits="1;1", frequency="50;16.7")])
        assert [(f.voltage_kv, f.frequency_hz, f.current_type) for f in lines] == [
            (220.0, 50.0, "AC"), (110.0, 16.7, "AC")]
        dc = split_multi_voltage_lines([_way(
            "500000;220000", cables="2;3", frequency="0;50")])
        assert [(f.voltage_kv, f.frequency_hz, f.current_type, f.num_circuits)
                for f in dc] == [(500.0, 0.0, "DC", 1), (220.0, 50.0, "AC", 1)]

    def test_the_same_voltage_at_two_frequencies_is_two_lines(self):
        lines = split_multi_voltage_lines([_way(
            "110000;110000", circuits="1;1", frequency="50;16.7", kv=110.0)])
        assert [(f.osm_id, f.frequency_hz) for f in lines] == [
            ("way/7-1", 50.0), ("way/7-2", 16.7)]

    def test_a_single_frequency_is_the_whole_ways(self):
        way = _way("230000;115000", frequency="60")
        way.frequency_hz = 60.0
        assert [f.frequency_hz for f in split_multi_voltage_lines([way])] == [60.0, 60.0]

    def test_a_line_below_the_floor_is_left_out(self):
        assert _split(_way("115000;38000", circuits="1;1", kv=115.0), floor=66.0) == [
            ("way/7-1", 115.0, 1)]

    def test_an_unreadable_value_keeps_its_position(self):
        # "medium" gives no voltage; the circuits stay aligned with the tag
        assert _split(_way("medium;115000;230000", circuits="3;1;2")) == [
            ("way/7-2", 115.0, 1), ("way/7-3", 230.0, 2)]

    def test_other_features_pass_unchanged(self):
        one = _way("230000")
        other_source = _way("230000;115000", source="wri")
        sub = GridFeature(source="osm", feature_type="substation", name="S",
                          latitude=0.0, longitude=0.0, voltage_kv=230.0,
                          raw_tags={"voltage": "230000;115000"})
        assert split_multi_voltage_lines([one, other_source, sub]) == [
            one, other_source, sub]

    def test_the_fetch_summary_counts_the_way_at_each_voltage(self):
        rows = voltage_level_summary([_way("230000;115000", circuits="1;1")], 0.0)
        assert [(r["kv"], r["lines"]) for r in rows] == [(230.0, 1), (115.0, 1)]


# ── Building ──────────────────────────────────────────────────────────


def _model(nodes):
    m = GuiModel()
    m._undo_suspended = True
    while m.state.nodes:
        m.remove_node(len(m.state.nodes) - 1)
    for name, la, lo in nodes:
        m.update_node(m.add_node(name), centroid_lat=la, centroid_lng=lo)
    return m


def _sub(name, lat, lng):
    return GridFeature(source="osm", feature_type="substation", name=name,
                       latitude=lat, longitude=lng, voltage_kv=230.0,
                       voltage_kv_secondary=115.0,
                       raw_tags={"voltage": "230000;115000"}, osm_id=f"sub/{name}")


def test_the_build_has_both_circuit_sets():
    a, b = (18.40, -66.10), (18.20, -66.05)
    way = GridFeature(
        source="osm", feature_type="line", name="Shared towers",
        latitude=18.30, longitude=-66.075, voltage_kv=230.0, num_circuits=1,
        raw_tags={"power": "line", "voltage": "230000;115000", "circuits": "1;1"},
        line_coords=[a, b], frequency_hz=60.0, osm_id="way/9")
    m = _model([("North", *a), ("South", *b)])
    res = gmb.build_grid_from_features(
        m, [_sub("North", *a), _sub("South", *b), way], station_radius_km=1.0)
    st = m.state
    levels = sorted(ln.voltage_kv for ln in st.transmission_lines)
    assert levels == [115.0, 230.0]
    for ln in st.transmission_lines:
        assert st.buses[ln.from_bus].voltage_kv == ln.voltage_kv
        assert st.buses[ln.to_bus].voltage_kv == ln.voltage_kv
    assert any("several voltages: 1 ways built as 2 lines" in w for w in res.warnings)
