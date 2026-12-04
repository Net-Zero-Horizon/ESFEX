"""Bounded reconnection: connect near isolated components, leave remote ones."""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

from esfex.bridge.topology_audit import audit_gui_state
from esfex.visualization.data.gui_model import (
    EndpointRef, GuiBus, GuiSystemState, GuiTransmissionLine,
)
from esfex.visualization.workflows.grid_mapping_builder import (
    ParseResult, _reconnect_isolated_bounded,
)


def _bus(bid, lat, lng, v=220.0):
    return GuiBus(bus_id=bid, name=bid, parent_node=0, voltage_kv=v,
                  latitude=lat, longitude=lng)


def _line(lid, a, b):
    return GuiTransmissionLine(line_id=lid, from_bus=a, to_bus=b,
                              capacity_mw=100.0, voltage_kv=220.0,
                              from_endpoint=EndpointRef("bus", a),
                              to_endpoint=EndpointRef("bus", b))


def _km_to_deg(km):
    return km / 111.0


def test_near_island_reconnects_remote_stays():
    # Main backbone: bus_0-bus_1-bus_2 along a line.
    # Near island (bus_3-bus_4) ~2 km from the backbone → should reconnect.
    # Remote island (bus_5-bus_6) ~40 km away → must stay isolated.
    d2 = _km_to_deg(2.0)
    d40 = _km_to_deg(40.0)
    state = GuiSystemState(
        name="R",
        buses={
            "bus_0": _bus("bus_0", 0.0, 0.0),
            "bus_1": _bus("bus_1", 0.0, 0.2),
            "bus_2": _bus("bus_2", 0.0, 0.4),
            "bus_3": _bus("bus_3", d2, 0.2),
            "bus_4": _bus("bus_4", d2, 0.25),
            "bus_5": _bus("bus_5", d40, 0.2),
            "bus_6": _bus("bus_6", d40, 0.25),
        },
        transmission_lines=[
            _line("l0", "bus_0", "bus_1"), _line("l1", "bus_1", "bus_2"),
            _line("l2", "bus_3", "bus_4"),
            _line("l3", "bus_5", "bus_6"),
        ],
    )
    before = audit_gui_state(state)
    assert len(before.components) == 3

    counts = _reconnect_isolated_bounded(
        state, ParseResult(), max_km=8.0, snap_km=0.5)
    assert counts["tapped"] + counts["linked"] >= 1

    after = audit_gui_state(state)
    # near island merged into main; remote island still separate → 2 components
    assert len(after.components) == 2
    main = max(after.components.values(), key=len)
    assert "bus_3" in main and "bus_4" in main   # near island reconnected
    assert "bus_5" not in main and "bus_6" not in main  # remote left isolated


def test_absorb_dysfunctional_keeps_functional():
    """Dysfunctional islands (gen XOR demand) are absorbed into the nearest kept
    bus with their gen/demand preserved; functional islands (gen+demand) stay."""
    from esfex.visualization.data.gui_model import GuiGeneratorInstance
    from esfex.visualization.workflows.grid_mapping_builder import (
        _absorb_dysfunctional_islands,
    )

    def load_bus(bid, lat, lng, dem):
        b = _bus(bid, lat, lng)
        b.role = "load"
        b.demand_fraction = dem
        return b

    d5 = _km_to_deg(5.0)
    state = GuiSystemState(
        name="A",
        buses={
            # main (has gen + demand)
            "bus_0": load_bus("bus_0", 0.0, 0.0, 0.5),
            "bus_1": _bus("bus_1", 0.0, 0.2),
            # deficit island (demand, no gen) — must be absorbed, demand moved
            "bus_2": load_bus("bus_2", d5, 0.1, 0.3),
            "bus_3": load_bus("bus_3", d5, 0.15, 0.1),
            # functional island (gen + demand) — must be kept
            "bus_4": load_bus("bus_4", _km_to_deg(80), 0.1, 0.1),
            "bus_5": _bus("bus_5", _km_to_deg(80), 0.15),
        },
        generators={
            "g_main": GuiGeneratorInstance(
                instance_id="g_main", unit_key="m", name="M", fuel="Gas",
                gen_type="Non-renewable", node=0, rated_power=100.0, bus="bus_1",
                latitude=0.0, longitude=0.2),
            "g_isl": GuiGeneratorInstance(
                instance_id="g_isl", unit_key="i", name="I", fuel="Wind",
                gen_type="Renewable", node=0, rated_power=50.0, bus="bus_5",
                latitude=_km_to_deg(80), longitude=0.15),
        },
        transmission_lines=[
            _line("l0", "bus_0", "bus_1"),
            _line("l2", "bus_2", "bus_3"),   # deficit island
            _line("l4", "bus_4", "bus_5"),   # functional island
        ],
    )
    demand_before = sum(b.demand_fraction for b in state.buses.values())

    counts = _absorb_dysfunctional_islands(state, ParseResult())

    assert counts["islands_absorbed"] == 1          # only the deficit island
    assert counts["demand_moved"] >= 1
    # deficit island buses removed
    assert "bus_2" not in state.buses and "bus_3" not in state.buses
    # functional island kept intact
    assert "bus_4" in state.buses and "bus_5" in state.buses
    assert state.generators["g_isl"].bus == "bus_5"
    # total demand preserved (moved, not dropped)
    demand_after = sum(b.demand_fraction for b in state.buses.values())
    assert abs(demand_after - demand_before) < 1e-9


def test_absorb_skips_when_no_demand_assigned():
    """During the build, demand is not yet assigned, so every component reads
    demand-less. The absorb pass must then be a no-op — otherwise a real
    islanded subsystem with generation but no (yet-assigned) demand (Hokkaido,
    Shikoku, Okinawa) would be condemned as a dead fragment and deleted, its
    generation relocated to the mainland, and its load shed at VOLL once demand
    IS distributed. Keep the faithful topology; islands stay isolated."""
    from esfex.visualization.data.gui_model import GuiGeneratorInstance
    from esfex.visualization.workflows.grid_mapping_builder import (
        _absorb_dysfunctional_islands,
    )

    state = GuiSystemState(
        name="A",
        buses={
            # main component (no demand assigned yet — as during the build)
            "bus_0": _bus("bus_0", 0.0, 0.0),
            "bus_1": _bus("bus_1", 0.0, 0.2),
            # remote island with generation but no demand yet (a real island
            # subsystem, e.g. Hokkaido, before demand distribution)
            "bus_2": _bus("bus_2", _km_to_deg(300), 0.1),
            "bus_3": _bus("bus_3", _km_to_deg(300), 0.15),
        },
        generators={
            "g_isl": GuiGeneratorInstance(
                instance_id="g_isl", unit_key="i", name="I", fuel="Coal",
                gen_type="Non-renewable", node=0, rated_power=500.0,
                bus="bus_2", latitude=_km_to_deg(300), longitude=0.1),
        },
        transmission_lines=[
            _line("l0", "bus_0", "bus_1"),
            _line("l2", "bus_2", "bus_3"),   # the island's internal link
        ],
    )

    counts = _absorb_dysfunctional_islands(state, ParseResult())

    # Nothing absorbed: the island is preserved intact, gen stays put.
    assert counts["islands_absorbed"] == 0
    assert counts["buses_removed"] == 0
    assert "bus_2" in state.buses and "bus_3" in state.buses
    assert state.generators["g_isl"].bus == "bus_2"


def test_reconnect_line_impedance_on_system_base():
    """A reconnection line's impedance is on ac_power_flow.base_mva (it used
    the 100 MVA default whatever the system base)."""
    from esfex.visualization.workflows.grid_mapping_quality import (
        estimate_line_pu_params,
    )
    d3 = _km_to_deg(3.0)
    state = GuiSystemState(
        name="R",
        buses={
            "bus_0": _bus("bus_0", 0.0, 0.0),
            "bus_1": _bus("bus_1", 0.0, 0.2),
            "bus_2": _bus("bus_2", d3, 0.6),
            "bus_3": _bus("bus_3", d3, 0.65),
        },
        transmission_lines=[_line("l0", "bus_0", "bus_1"),
                            _line("l1", "bus_2", "bus_3")],
    )
    state.ac_power_flow.base_mva = 200.0
    counts = _reconnect_isolated_bounded(
        state, ParseResult(), max_km=50.0, snap_km=0.5)
    assert counts["linked"] == 1
    ln = next(ln for ln in state.transmission_lines
              if ln.line_id.startswith("reconnect_"))
    r, x, b = estimate_line_pu_params(220.0, ln.length_km, 200.0)
    assert ln.reactance_pu == pytest.approx(x)
    assert ln.resistance_pu == pytest.approx(r)
    assert ln.susceptance_pu == pytest.approx(b)


def _dc(bus):
    bus.current_type = "DC"
    bus.frequency_hz = 0.0
    return bus


def test_reconnect_never_ends_an_ac_line_on_dc():
    """An island next to a DC link of the main network is neither linked to
    a DC bus nor tapped onto a DC line: the only AC bus of its voltage is
    beyond max_km, so it stays isolated."""
    from esfex.visualization.data.gui_model import GuiACDCConverter
    d1 = _km_to_deg(1.0)
    state = GuiSystemState(
        name="R",
        buses={
            "bus_0": _bus("bus_0", 0.0, 0.0),
            "bus_1": _bus("bus_1", 0.0, 0.2),
            # DC link of the main network, along the island
            "dc_0": _dc(_bus("dc_0", 0.0, 0.2)),
            "dc_1": _dc(_bus("dc_1", 0.0, 0.6)),
            # island 1 km from the DC line and from dc_1, 22 km from bus_1
            "bus_2": _bus("bus_2", d1, 0.6),
            "bus_3": _bus("bus_3", d1, 0.65),
        },
        transmission_lines=[_line("l0", "bus_0", "bus_1"),
                            _line("l1", "bus_2", "bus_3")],
        acdc_converters=[GuiACDCConverter(name="c0", from_bus="bus_1",
                                          to_bus="dc_0")],
    )
    dc_line = _line("dc_l", "dc_0", "dc_1")
    dc_line.current_type = "DC"
    state.transmission_lines.append(dc_line)

    counts = _reconnect_isolated_bounded(
        state, ParseResult(), max_km=8.0, snap_km=2.0)

    assert counts == {"tapped": 0, "linked": 0}
    assert {ln.line_id for ln in state.transmission_lines} == {"l0", "l1", "dc_l"}


def test_reconnect_never_joins_two_frequencies():
    """A 60 Hz island 2 km from a 50 Hz network of its voltage stays apart."""
    d2 = _km_to_deg(2.0)
    island = [_bus("bus_2", d2, 0.2), _bus("bus_3", d2, 0.25)]
    for b in island:
        b.frequency_hz = 60.0
    state = GuiSystemState(
        name="R",
        buses={"bus_0": _bus("bus_0", 0.0, 0.0), "bus_1": _bus("bus_1", 0.0, 0.2),
               "bus_2": island[0], "bus_3": island[1]},
        transmission_lines=[_line("l0", "bus_0", "bus_1"),
                            _line("l1", "bus_2", "bus_3")],
    )

    counts = _reconnect_isolated_bounded(
        state, ParseResult(), max_km=8.0, snap_km=0.5)

    assert counts == {"tapped": 0, "linked": 0}


def test_absorb_moves_demand_to_an_ac_bus_not_a_dc_one():
    """The kept bus nearest to an island with demand only is a DC bus: the
    demand goes to the nearest AC bus instead."""
    from esfex.visualization.data.gui_model import (
        GuiACDCConverter, GuiGeneratorInstance,
    )
    from esfex.visualization.workflows.grid_mapping_builder import (
        _absorb_dysfunctional_islands,
    )
    d5 = _km_to_deg(5.0)
    main_load = _bus("bus_0", 0.0, 0.0)
    main_load.role, main_load.demand_fraction = "load", 0.5
    island = _bus("bus_2", d5, 0.4)
    island.role, island.demand_fraction = "load", 0.2
    state = GuiSystemState(
        name="A",
        buses={"bus_0": main_load, "bus_1": _bus("bus_1", 0.0, 0.1),
               "dc_0": _dc(_bus("dc_0", 0.0, 0.1)),
               "dc_1": _dc(_bus("dc_1", d5, 0.39)),
               "bus_2": island, "bus_3": _bus("bus_3", d5, 0.45)},
        generators={
            "g_main": GuiGeneratorInstance(
                instance_id="g_main", unit_key="m", name="M", fuel="Gas",
                gen_type="Non-renewable", node=0, rated_power=100.0, bus="bus_1",
                latitude=0.0, longitude=0.1)},
        transmission_lines=[_line("l0", "bus_0", "bus_1"),
                            _line("l2", "bus_2", "bus_3")],
        acdc_converters=[GuiACDCConverter(name="c0", from_bus="bus_1",
                                          to_bus="dc_0")],
    )
    dc_line = _line("dc_l", "dc_0", "dc_1")
    dc_line.current_type = "DC"
    state.transmission_lines.append(dc_line)

    counts = _absorb_dysfunctional_islands(state, ParseResult())

    assert counts["islands_absorbed"] == 1
    assert state.buses["dc_1"].demand_fraction in (0.0, None)
    assert state.buses["bus_1"].demand_fraction == pytest.approx(0.2)
