"""A window on a whole unit is saved once, not once per node.

The interruptions calendar shows one row per unit and node, so loading a
project spreads a window on a whole generator or battery over every row of
the unit, and saving wrote one window per node: a project grew at each load
(Cuba: 61 windows, 691 after one load). A battery window cuts the whole
battery and overlapping windows multiply, so a 50 % derate of a battery at
three nodes became 0.5³ = 12.5 % after a load and a save. Identical windows
on the instances of a unit are now written once, without a node.
"""

import sys

import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_runner import _make_esfex_config  # noqa: E402
from test_zones import _make_battery, _make_generator, _make_system_config  # noqa: E402

from esfex.bridge.converters import unit_outage_factors  # noqa: E402
from esfex.config.schema import OutageWindow  # noqa: E402
from esfex.visualization.data.gui_model import GuiOutageWindow  # noqa: E402
from esfex.visualization.data.serializer import (  # noqa: E402
    _apply_gui_state_to_dict,
    config_to_gui_states,
)

COORDS = [(23.0, -82.0), (22.0, -79.0), (21.0, -77.0)]


def _system(schedule):
    # "solo" has power at node 1 only: one calendar row
    solo = _make_generator("solo", "Diesel", 3, gen_type="Non-renewable").model_copy(
        update={"rated_power": [0.0, 50.0, 0.0]})
    system = _make_system_config(
        num_nodes=3, coords=COORDS,
        generators={"gas": _make_generator("gas", "Gas", 3, gen_type="Non-renewable"),
                    "solo": solo},
        batteries={"bat": _make_battery("bat", 3)})
    return system.model_copy(update={"outage_schedule": schedule})


def _window(kind, unit, start=0, end=24, availability=0.0, node=None, **kw):
    return OutageWindow(element_type=kind, element_id=unit, start_hour=start,
                        end_hour=end, availability=availability, node=node, **kw)


def _state(schedule):
    (state,) = config_to_gui_states(_make_esfex_config(_system(schedule))).values()
    return state


def _saved(state):
    out: dict = {}
    _apply_gui_state_to_dict(state, out)
    return [OutageWindow(**d) for d in out.get("outage_schedule", [])]


def _rows(windows):
    return [(w.element_type, w.element_id, w.node, w.start_hour) for w in windows]


def test_a_battery_derate_is_cut_once():
    schedule = [_window("battery", "bat", availability=0.5)]
    saved = _saved(_state(schedule))
    assert _rows(saved) == [("battery", "bat", None, 0)]
    factor = unit_outage_factors(saved, "battery", ["bat"], 0, 4, by_node=False)
    np.testing.assert_allclose(factor[(1, 0)], 0.5)


def test_whole_unit_windows_keep_their_number_through_loads():
    schedule = [_window("generator", "gas", start=24 * k, end=24 * k + 12, label="Overhaul")
                for k in range(3)] + [_window("battery", "bat", start=100, end=200)]
    state = _state(schedule)
    # The calendar shows them on every row of the unit
    assert len(state.outage_schedule) == 3 * 3 + 3
    saved = _saved(state)
    assert _rows(saved) == _rows(schedule)
    # Loaded and saved again: still the same windows
    assert _rows(_saved(_state(saved))) == _rows(schedule)


def test_a_window_on_some_nodes_of_a_generator_keeps_its_nodes():
    schedule = [_window("generator", "gas", node=0), _window("generator", "gas", node=2)]
    assert _rows(_saved(_state(schedule))) == [
        ("generator", "gas", 0, 0), ("generator", "gas", 2, 0)]


def test_the_same_window_on_every_row_is_one_unit_window():
    state = _state([])
    rows = sorted(iid for iid, g in state.generators.items() if g.unit_key == "gas")
    assert len(rows) == 3
    state.outage_schedule = [GuiOutageWindow(element_type="generator", element_id=iid,
                                             start_hour=10, end_hour=20) for iid in rows]
    assert _rows(_saved(state)) == [("generator", "gas", None, 10)]


def test_a_window_drawn_twice_on_one_row_stays_twice():
    state = _state([])
    rows = sorted(iid for iid, g in state.generators.items() if g.unit_key == "gas")
    twice = [rows[0], rows[0], rows[1], rows[2]]
    state.outage_schedule = [GuiOutageWindow(element_type="generator", element_id=iid,
                                             start_hour=10, end_hour=20, availability=0.5)
                             for iid in twice]
    node0 = state.generators[rows[0]].node
    # One window on the unit, the second one on its row's node
    assert _rows(_saved(state)) == [("generator", "gas", None, 10),
                                    ("generator", "gas", node0, 10)]


@pytest.mark.parametrize("availability", [0.0, 0.3])
def test_a_battery_window_on_some_rows_is_written_once(availability):
    state = _state([])
    rows = sorted(iid for iid, b in state.batteries.items() if b.unit_key == "bat")
    state.outage_schedule = [GuiOutageWindow(element_type="battery", element_id=iid,
                                             start_hour=5, end_hour=9,
                                             availability=availability)
                             for iid in rows[:2]]
    saved = _saved(state)
    assert _rows(saved) == [("battery", "bat", None, 5)]
    assert saved[0].availability == availability


def test_windows_that_differ_are_not_joined():
    schedule = [_window("generator", "gas", availability=0.0),
                _window("generator", "gas", availability=0.5),
                _window("generator", "gas", label="Other note"),
                _window("generator", "gas", recurring=True)]
    saved = _saved(_state(schedule))
    assert [(w.node, w.availability, w.label, w.recurring) for w in saved] == [
        (None, 0.0, "", False), (None, 0.5, "", False),
        (None, 0.0, "Other note", False), (None, 0.0, "", True)]


def test_a_unit_with_one_row_keeps_the_node_of_its_window():
    state = _state([_window("generator", "solo", node=1)])
    assert [g.node for g in state.generators.values() if g.unit_key == "solo"] == [1]
    assert _rows(_saved(state)) == [("generator", "solo", 1, 0)]
