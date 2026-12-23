"""Demand goes to the nearest point where the network delivers it.

PyPSA-Eur and PyPSA-Earth give each substation the area nearer to it than to
any other, and each node the areas of the substations it takes in. The Grid
Builder places the nodes first, so the forecast gave each place to the
nearest node centre: a node took people a substation of another node was
nearer to. The forecast now splits by delivery points, which a node reduced
to one bus keeps from the substations it absorbed.
"""

from __future__ import annotations

from types import SimpleNamespace as NS

import pytest
import yaml

pytest.importorskip("PySide6")

from esfex.visualization.data import validation  # noqa: E402
from esfex.visualization.data.gui_model import (  # noqa: E402
    GuiBus,
    GuiNode,
    GuiSystemState,
    GuiTransformer,
    GuiTransmissionLine,
)
from esfex.visualization.workflows import grid_demand  # noqa: E402
from esfex.visualization.workflows import grid_mapping_quality as Q  # noqa: E402
from tests.test_equipment_bus_roundtrip import _default_config  # noqa: E402


def _bus(bid, node, kv, lat, lon=-80.0, df=0.0):
    return GuiBus(bus_id=bid, name=bid, parent_node=node, voltage_kv=kv,
                  role="load" if df else "connection", demand_fraction=df,
                  frequency_hz=60.0, latitude=lat, longitude=lon)


def _line(lid, fb, tb, kv):
    return GuiTransmissionLine(line_id=lid, from_bus=fb, to_bus=tb,
                               capacity_mw=300.0, voltage_kv=kv,
                               reactance_pu=0.05, resistance_pu=0.005)


def _tr(name, fb, tb):
    return GuiTransformer(name=name, from_bus=fb, to_bus=tb,
                          rated_power_mva=200.0, impedance_pu=0.1)


def _two_substation_state():
    """Node 0 has two 220/110 kV substations 0.2 degrees apart, node 1 one;
    node 2 has no bus."""
    buses = [
        _bus("a220", 0, 220.0, 21.0), _bus("a110", 0, 110.0, 21.0, df=0.5),
        _bus("c220", 0, 220.0, 21.2), _bus("c110", 0, 110.0, 21.2, df=0.5),
        _bus("b220", 1, 220.0, 22.0), _bus("b110", 1, 110.0, 22.0, df=1.0),
    ]
    st = GuiSystemState()
    st.nodes = [GuiNode(index=0, name="A", centroid_lat=21.1, centroid_lng=-80.0),
                GuiNode(index=1, name="B", centroid_lat=22.0, centroid_lng=-80.0),
                GuiNode(index=2, name="Empty", centroid_lat=21.6, centroid_lng=-80.0)]
    st.buses = {b.bus_id: b for b in buses}
    st.transmission_lines = [_line("ac", "a220", "c220", 220.0),
                             _line("cb", "c220", "b220", 220.0),
                             _line("lv", "a110", "c110", 110.0)]
    st.transformers = [_tr("TA", "a220", "a110"), _tr("TC", "c220", "c110"),
                       _tr("TB", "b220", "b110")]
    st.generators, st.batteries = {}, {}
    return st


class TestDeliveryPoints:
    def test_the_delivery_buses_of_a_network_are_its_points(self):
        st = _two_substation_state()
        assert Q.demand_anchors(st) == [
            (21.0, -80.0, 0), (21.2, -80.0, 0), (22.0, -80.0, 1)]

    def test_a_node_without_a_bus_has_none(self):
        assert 2 not in {a[2] for a in Q.demand_anchors(_two_substation_state())}

    def test_a_fragment_without_a_plant_takes_no_demand(self):
        """OSM leaves fragments joined to nothing: their places go to the
        substations of a grid with plants, and a separate grid with a plant
        of its own keeps them."""
        from types import SimpleNamespace as NS
        st = _two_substation_state()
        for b in (_bus("f1", 0, 110.0, 21.4), _bus("f2", 0, 110.0, 21.5),
                  _bus("i1", 1, 110.0, 22.4), _bus("i2", 1, 110.0, 22.5),
                  _bus("e1", 2, 110.0, 21.6), _bus("e2", 2, 110.0, 21.7)):
            st.buses[b.bus_id] = b
        st.transmission_lines += [_line("f", "f1", "f2", 110.0),
                                  _line("i", "i1", "i2", 110.0),
                                  _line("e", "e1", "e2", 110.0)]
        everything = {(b.latitude, b.parent_node) for b in st.buses.values()}

        # No plant in the network yet: nothing tells the fragments apart
        assert {(a[0], a[2]) for a in Q.demand_anchors(st)} == everything

        st.generators = {"g": NS(bus="b220"), "island": NS(bus="i1")}
        assert {(a[0], a[2]) for a in Q.demand_anchors(st)} == {
            (21.0, 0), (21.2, 0), (22.0, 1), (22.4, 1), (22.5, 1)}
        assert {b.bus_id for b in grid_demand.distribution_buses(st, 0)} == {
            "a110", "c110"}
        # A battery is a plant too, and a role the user picked is obeyed
        st.batteries = {"b": NS(bus="e2")}
        st.buses["f1"].role, st.buses["f1"].role_user_set = "load", True
        assert {(a[0], a[2]) for a in Q.demand_anchors(st)} == everything - {
            (21.5, 0)}

        # Saving leaves the shares of a node alone, plant or not: the lines of
        # a project being drawn may be missing
        for b in st.buses.values():
            b.demand_fraction = 0.0
        Q.repair_bus_roles_and_demand(st)
        assert st.buses["f2"].demand_fraction > 0

    def test_the_reduction_keeps_the_points_of_the_substations(self):
        st = _two_substation_state()
        validation.reduce_to_node_mesh(st)
        # One 110 kV bus is left in node 0, where two substations delivered
        assert sum(1 for b in st.buses.values()
                   if b.parent_node == 0 and b.voltage_kv == 110.0) == 1
        assert st.nodes[0].delivery_points == [(21.0, -80.0), (21.2, -80.0)]
        assert st.nodes[1].delivery_points == [(22.0, -80.0)]
        assert st.nodes[2].delivery_points == []
        assert Q.demand_anchors(st) == [
            (21.0, -80.0, 0), (21.2, -80.0, 0), (22.0, -80.0, 1)]

    def test_a_substation_without_a_transformer_in_the_network_delivers(self):
        """A network built from 110 kV up: the substations at 110 kV have
        their transformer below the network, and a 220 kV one has it at
        66 kV. Only the one 220/110 kV station used to deliver, and Seoul
        kept 1 point of its 110 substations."""
        st = _two_substation_state()
        st.buses["d110"] = _bus("d110", 0, 110.0, 21.3)
        st.buses["e220"] = _bus("e220", 0, 220.0, 21.4)
        st.transformers = [t for t in st.transformers if t.name != "TC"]
        st.transmission_lines += [_line("cd", "c110", "d110", 110.0),
                                  _line("ce", "c220", "e220", 220.0)]
        points = Q.node_delivery_points(st)
        # c220 and c110 share a position: one substation, one point
        assert points[0] == [(21.0, -80.0), (21.2, -80.0), (21.3, -80.0),
                             (21.4, -80.0)]
        validation.reduce_to_node_mesh(st)
        assert st.nodes[0].delivery_points == points[0]

    def test_the_voltage_floor_does_not_move_the_points(self):
        """The same network with its 66 kV level and without it."""
        def points(floor):
            st = _two_substation_state()
            low = {"a110": 66.0, "c110": 66.0, "b110": 66.0}
            for bid, kv in low.items():
                st.buses[bid].voltage_kv = kv
            st.transmission_lines[-1].voltage_kv = 66.0
            if floor > 66.0:
                for bid in low:
                    del st.buses[bid]
                st.transformers = []
                st.transmission_lines = st.transmission_lines[:-1]
            return Q.demand_anchors(st)
        assert points(110.0) == points(0.0)

    def test_a_second_reduction_keeps_the_first_points(self):
        st = _two_substation_state()
        validation.reduce_to_node_mesh(st)
        validation.reduce_to_node_mesh(st)
        assert st.nodes[0].delivery_points == [(21.0, -80.0), (21.2, -80.0)]

    def test_the_points_are_saved_with_the_project(self, tmp_path):
        from esfex.config.loader import load_config
        from esfex.visualization.data.serializer import (
            config_to_gui_states,
            gui_state_to_yaml,
        )
        name = "Points"
        state = GuiSystemState(name=name, buses={
            "bus_0": _bus("bus_0", 0, 110.0, 21.1, df=1.0)},
            nodes=[GuiNode(index=0, name="N", centroid_lat=21.1,
                           centroid_lng=-80.0)])
        state.nodes[0].delivery_points = [(21.0, -80.0), (21.2, -80.0)]
        out = tmp_path / "points.yaml"
        gui_state_to_yaml({name: state}, base_config=_default_config(name),
                          output_path=out)
        data = yaml.safe_load(out.read_text())
        assert data["systems"][name]["_gui_layout"]["delivery_points"] == {
            "0": [[21.0, -80.0], [21.2, -80.0]]}
        again = config_to_gui_states(load_config(out), base_dir=str(tmp_path))[name]
        assert again.nodes[0].delivery_points == [(21.0, -80.0), (21.2, -80.0)]


class TestForecastInputs:
    def test_the_forecast_splits_by_the_delivery_points(self):
        st = _two_substation_state()
        validation.reduce_to_node_mesh(st)
        _, proxy, _, _ = grid_demand.forecast_inputs(
            st, st.nodes, (20.0, -81.0, 23.0, -79.0), None, {"iso3": "CUB"},
            {}, {}, grid_demand.DemandSettings())
        assert list(zip(proxy.anchor_lats, proxy.anchor_nodes)) == [
            (21.0, 0), (21.2, 0), (22.0, 1)]

    def test_a_single_node_forecast_has_none(self):
        st = _two_substation_state()
        _, proxy, _, _ = grid_demand.forecast_inputs(
            st, st.nodes[:1], (20.0, -81.0, 23.0, -79.0), None, {"iso3": "CUB"},
            {}, {}, grid_demand.DemandSettings(), single_node=True)
        assert proxy.anchor_lats == []


class TestSplitAmongBuses:
    @staticmethod
    def _result(lats, mwh):
        return NS(cell_lats=lats, cell_lons=[-80.0] * len(lats),
                  cell_annual_mwh=mwh, cell_nodes=[0] * len(lats))

    def test_each_part_goes_to_the_nearest_delivery_bus(self):
        st = _two_substation_state()
        out, n_multi, _ = grid_demand.spatial_assignments(
            st, st.nodes[:1], self._result([20.95, 21.05, 21.3], [100.0, 50.0, 50.0]))
        share = {a["bus_id"]: a["new_fraction"] for a in out}
        assert n_multi == 1
        # The two parts nearer to substation A, the third to C; no capacity
        # limit moves demand from one to the other
        assert share["a110"] == pytest.approx(0.75)
        assert share["c110"] == pytest.approx(0.25)
        assert share["a220"] == 0.0 and share["c220"] == 0.0

    def test_buses_at_one_position_share_as_before(self):
        # The two sides of a converter in a reduced node are drawn together
        st = _two_substation_state()
        for bid in ("a110", "c110"):
            st.buses[bid].latitude = 21.1
        st.buses["a110"].demand_fraction = 0.8
        st.buses["c110"].demand_fraction = 0.2
        out, _, _ = grid_demand.spatial_assignments(
            st, st.nodes[:1], self._result([20.95, 21.3], [100.0, 100.0]))
        share = {a["bus_id"]: a["new_fraction"] for a in out}
        assert share["a110"] == pytest.approx(0.8)
        assert share["c110"] == pytest.approx(0.2)
