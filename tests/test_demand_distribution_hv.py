"""Which buses of a node take its demand: the delivery bus of each of its
substations, whatever role the last save left on them.

``repair_bus_roles_and_demand`` runs on every save. It used to give the
``load`` role by a rule of its own (voltage below 100 kV, or a transformer's
low side) and the demand split took only the ``load``/``mixed`` buses, so a
network built from 110 kV up and saved offered a few of its substations
(finding 11 b of the Japan-Korea case: 196 of Korea's 1,280 buses).
"""
from __future__ import annotations

from types import SimpleNamespace as NS

import pytest


@pytest.fixture(scope="module")
def _dist_buses():
    pytest.importorskip("PySide6.QtWidgets")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from esfex.visualization.workflows.grid_mapping_steps import (
        GridMappingDemandStep,
    )
    return GridMappingDemandStep._distribution_buses


def _bus(bid, node, role):
    return NS(bus_id=bid, parent_node=node, role=role,
              latitude=1.0, longitude=1.0, voltage_kv=220.0)


def _state(*buses):
    return NS(buses={b.bus_id: b for b in buses})


class TestDistributionBuses:
    def test_the_role_of_a_bus_does_not_choose_it(self, _dist_buses):
        st = _state(_bus("b1", 0, "load"), _bus("b2", 0, "mixed"),
                    _bus("b3", 0, "connection"))
        assert {b.bus_id for b in _dist_buses(st, 0)} == {"b1", "b2", "b3"}

    def test_a_role_the_user_chose_is_obeyed(self, _dist_buses):
        buses = [_bus("b1", 0, "load"), _bus("b2", 0, "connection"),
                 _bus("b3", 0, "load")]
        buses[1].role_user_set = True
        buses[2].voltage_kv, buses[2].role_user_set = 500.0, True
        # b2 is off by choice, b3 on though its station has a lower level
        assert {b.bus_id for b in _dist_buses(_state(*buses), 0)} == {"b1", "b3"}

    def test_single_busbar_node_not_eligible(self, _dist_buses):
        st = _state(_bus("b1", 0, "connection"), _bus("bx", 1, "load"))
        assert len(_dist_buses(st, 0)) < 2  # nothing to split

    def test_only_this_node_buses_considered(self, _dist_buses):
        st = _state(_bus("b1", 0, "connection"), _bus("b2", 0, "connection"),
                    _bus("z1", 1, "load"), _bus("z2", 1, "load"))
        got = {b.bus_id for b in _dist_buses(st, 0)}
        assert got == {"b1", "b2"}


@pytest.fixture(scope="module")
def _demand_step_cls():
    pytest.importorskip("PySide6.QtWidgets")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from esfex.visualization.workflows.grid_mapping_steps import (
        GridMappingDemandStep,
    )
    return GridMappingDemandStep


class TestSpatialDistributionSingleBusNodes:
    """After the PyPSA-style node-mesh reduction every node is a single bus, so
    the transport split has nothing to divide. The distribution must NOT skip
    them silently — that left ``_assignments`` empty, disabled Apply, and
    dropped ALL per-node forecast demand."""

    def _load_bus(self, bid, node, lat, lon):
        return NS(bus_id=bid, name=bid, parent_node=node, role="load",
                  latitude=lat, longitude=lon, voltage_kv=275.0,
                  demand_fraction=1.0)

    def _run(self, cls, buses, nodes, res):
        state = NS(buses={b.bus_id: b for b in buses}, transformers=[])
        flags = {"apply_enabled": None}
        stub = NS(
            _forecast_result=res,
            _model=NS(state=state),
            _nodes_in_scope=lambda: nodes,
            _distribution_buses=cls._distribution_buses,
            _assignments=[],
            _render_assignments_table=lambda: None,
            _lbl_bld_status=NS(setText=lambda *a, **k: None),
            _progress=NS(setValue=lambda *a, **k: None),
            _btn_apply=NS(setEnabled=lambda v: flags.__setitem__(
                "apply_enabled", v)),
        )
        cls._distribute_by_spatial_demand(stub)
        return stub, flags

    def test_single_bus_nodes_get_full_fraction_and_enable_apply(
            self, _demand_step_cls):
        cls = _demand_step_cls
        buses = [self._load_bus("node_0", 0, 35.0, 139.0),
                 self._load_bus("node_1", 1, 36.0, 140.0)]
        nodes = [NS(index=0, name="N0", centroid_lat=35.0, centroid_lng=139.0),
                 NS(index=1, name="N1", centroid_lat=36.0, centroid_lng=140.0)]
        res = NS(cell_lats=[35.0, 36.0], cell_lons=[139.0, 140.0],
                 cell_annual_mwh=[100.0, 200.0], cell_nodes=[0, 1])

        stub, flags = self._run(cls, buses, nodes, res)

        # One assignment per single-bus node, each carrying all its demand.
        assert len(stub._assignments) == 2
        assert all(a["new_fraction"] == 1.0 for a in stub._assignments)
        assert {a["bus_id"] for a in stub._assignments} == {"node_0", "node_1"}
        # Apply is enabled so the per-node forecast demand is actually written.
        assert flags["apply_enabled"] is True


class TestDemandAtTheDeliveryLevel:
    """Finding 23 of the Caribbean case: a 230 kV line that only crosses a
    node left a bus there, and the split, weighting buses by voltage, gave it
    up to 62 % of the node's demand."""

    @staticmethod
    def _bus(bid, kv, lat, lon=-66.0):
        return NS(bus_id=bid, name=bid, parent_node=0, role="load",
                  latitude=lat, longitude=lon, voltage_kv=kv, demand_fraction=0.0)

    def _state(self):
        buses = [self._bus("t230", 230.0, 18.40),      # line passing through
                 self._bus("d38a", 38.0, 18.41),
                 self._bus("d38b", 38.0, 18.43),
                 self._bus("g13", 13.8, 18.42)]        # generator terminal
        lines = [NS(line_id="l1", from_bus="t230", to_bus="x1"),
                 NS(line_id="l2", from_bus="d38a", to_bus="d38b")]
        gens = {"g": NS(bus="g13"), "far": NS(bus="x1")}
        buses.append(NS(bus_id="x1", name="x1", parent_node=1, role="connection",
                        latitude=19.0, longitude=-66.0, voltage_kv=230.0,
                        demand_fraction=0.0))
        lines.append(NS(line_id="l3", from_bus="t230", to_bus="d38a"))
        return NS(buses={b.bus_id: b for b in buses}, transformers=[],
                  transmission_lines=lines, generators=gens, batteries={})

    def test_each_substation_delivers_at_its_lowest_level(self):
        # Two substations 0.05 degrees apart: 230/38 kV, and a 115 kV one
        # whose transformer is below the network's lowest voltage
        from esfex.visualization.workflows.grid_mapping_quality import delivery_buses
        buses = [self._bus("s230", 230.0, 18.400), self._bus("s38", 38.0, 18.402),
                 self._bus("r115", 115.0, 18.45), self._bus("g13", 13.8, 18.47)]
        lines = [NS(line_id="l1", from_bus="s230", to_bus="x1"),
                 NS(line_id="l2", from_bus="s38", to_bus="x2"),
                 NS(line_id="l3", from_bus="r115", to_bus="x3")]
        st = NS(buses={b.bus_id: b for b in buses}, transmission_lines=lines,
                transformers=[NS(from_bus="s230", to_bus="s38")],
                generators={"g": NS(bus="g13")}, batteries={})
        got = delivery_buses(st, buses)
        assert sorted(b.bus_id for b in got) == ["r115", "s38"]

    def test_a_reduced_node_is_one_substation(self):
        # The buses of a reduced node share its position: a level that only
        # crosses it (finding 23) and the end of a distribution feeder
        # (Caguas, Puerto Rico) take no demand
        from esfex.visualization.workflows.grid_mapping_quality import delivery_buses
        buses = [self._bus("n230", 230.0, 18.4), self._bus("n115", 115.0, 18.4),
                 self._bus("n38", 38.0, 18.4), self._bus("n13", 13.2, 18.4)]
        lines = [NS(line_id=f"l{b.bus_id}", from_bus=b.bus_id, to_bus="x")
                 for b in buses]
        st = NS(buses={b.bus_id: b for b in buses}, transmission_lines=lines,
                transformers=[NS(from_bus="n115", to_bus="n38")],
                generators={}, batteries={})
        got = delivery_buses(st, buses)
        assert [b.bus_id for b in got] == ["n38"]

    def test_the_split_gives_the_other_buses_nothing(self, _demand_step_cls):
        cls = _demand_step_cls
        st = self._state()
        st.transformers = [NS(from_bus="t230", to_bus="d38a")]
        st.buses["t230"].demand_fraction = 0.6    # a split made before
        stub = NS(
            _forecast_result=NS(cell_lats=[18.40, 18.43], cell_lons=[-66.0, -66.0],
                                cell_annual_mwh=[100.0, 100.0], cell_nodes=[0, 0]),
            _model=NS(state=st),
            _nodes_in_scope=lambda: [NS(index=0, name="N0", centroid_lat=18.42,
                                        centroid_lng=-66.0)],
            _distribution_buses=cls._distribution_buses,
            _assignments=[],
            _render_assignments_table=lambda: None,
            _lbl_bld_status=NS(setText=lambda *a, **k: None),
            _progress=NS(setValue=lambda *a, **k: None),
            _btn_apply=NS(setEnabled=lambda v: None),
        )
        cls._distribute_by_spatial_demand(stub)
        share = {a["bus_id"]: a["new_fraction"] for a in stub._assignments}
        assert share["t230"] == 0.0 and share["g13"] == 0.0
        assert share["d38a"] + share["d38b"] == pytest.approx(1.0)
        assert share["d38a"] > 0 and share["d38b"] > 0


class TestOneRuleFromBuildToForecast:
    """The equal split of a build, the roles a save writes and the spatial
    split choose the same buses."""

    def _state(self):
        from esfex.visualization.data.gui_model import (
            GuiBus,
            GuiNode,
            GuiSystemState,
            GuiTransformer,
            GuiTransmissionLine,
        )

        # Node 0: a 345/154 kV substation, two 154 kV substations whose
        # transformer is below the network's floor, and one below 100 kV
        spec = [("a345", 345.0, 37.00), ("a154", 154.0, 37.00), ("b154", 154.0, 37.10),
                ("c154", 154.0, 37.20), ("d66", 66.0, 37.30)]
        buses = {i: GuiBus(bus_id=i, name=i, parent_node=0, voltage_kv=kv,
                           latitude=la, longitude=127.0) for i, kv, la in spec}
        lines = [GuiTransmissionLine(line_id=f"{a}-{b}", from_bus=a, to_bus=b,
                                     from_node=0, to_node=0, voltage_kv=154.0)
                 for a, b in (("a154", "b154"), ("b154", "c154"), ("c154", "d66"))]
        return GuiSystemState(
            name="S", buses=buses, transmission_lines=lines,
            nodes=[GuiNode(index=0, name="N0", centroid_lat=37.1, centroid_lng=127.0)],
            transformers=[GuiTransformer(name="T", from_bus="a345", to_bus="a154",
                                         rated_power_mva=500.0)])

    def test_every_substation_keeps_its_demand_through_a_save(self):
        from esfex.visualization.workflows.grid_demand import (
            distribution_buses,
            spatial_assignments,
        )
        from esfex.visualization.workflows.grid_mapping_quality import repair_bus_roles_and_demand

        st = self._state()
        deliver = {"a154", "b154", "c154", "d66"}
        repair_bus_roles_and_demand(st)
        assert {b.bus_id: b.demand_fraction for b in st.buses.values()
                if b.demand_fraction} == dict.fromkeys(deliver, 0.25)
        assert {i for i, b in st.buses.items() if b.role == "load"} == deliver
        assert {b.bus_id for b in distribution_buses(st, 0)} == deliver

        res = NS(cell_lats=[37.0, 37.1, 37.2], cell_lons=[127.0] * 3,
                 cell_annual_mwh=[100.0, 300.0, 600.0], cell_nodes=[0, 0, 0])
        got = {a["bus_id"]: a["new_fraction"]
               for a in spatial_assignments(st, st.nodes, res)[0]}
        assert {k: v for k, v in got.items() if v} == pytest.approx(
            {"a154": 0.1, "b154": 0.3, "c154": 0.6})
        for bid, f in got.items():
            st.buses[bid].demand_fraction = f
        repair_bus_roles_and_demand(st)          # the save after the forecast
        assert {i: b.demand_fraction for i, b in st.buses.items()} == got
        # A bus the forecast gave nothing is still offered to the next one
        assert st.buses["d66"].role == "connection"
        assert {b.bus_id for b in distribution_buses(st, 0)} == deliver

    def test_new_shares_replace_those_of_buses_no_longer_offered(self):
        from esfex.visualization.data.gui_model import GuiModel
        from esfex.visualization.workflows.grid_demand import store_demand

        model = GuiModel()
        model.state = self._state()
        old = model.state.buses["a345"]
        old.role, old.demand_fraction = "load", 1.0
        store_demand(model, model.state.nodes, [],
                     [{"bus_id": "b154", "new_fraction": 0.4},
                      {"bus_id": "c154", "new_fraction": 0.6}])
        assert {i: b.demand_fraction for i, b in model.state.buses.items()
                if b.demand_fraction} == {"b154": 0.4, "c154": 0.6}
