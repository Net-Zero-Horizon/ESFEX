"""A battery holds reserve only with stored energy behind it.

A reservable battery held as reserve its free power (rating - discharge +
charge), whatever it stored: an empty battery "held" its whole rating, and
the dispatch reported that reserve as held. ``reserve_duration`` (hours per
node, in the YAML and in the Studio's node form) reached no model. It is now
the time for which the reserve a battery holds by discharging must have
stored energy behind it, in the dispatch and in the master; 0 keeps the
power-only rule. The rule itself is in the Julia tests ("a battery holds
reserve within its stored energy").
"""

from __future__ import annotations

import sys

import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_reserves_per_system import LOAD, RATIO, _run, _system  # noqa: E402
from test_runner import _make_esfex_config, _make_node_config, _make_system_config  # noqa: E402
from test_zones import _make_battery  # noqa: E402

from esfex.config.schema import NodeConfig  # noqa: E402

POWER = 20.0     # MW of the battery
STORED = 5.0     # MWh it holds: it is full
ETA = 0.95


def _battery():
    """A 20 MW battery of 5 MWh, full: it cannot store more."""
    return _make_battery("bess", 1).model_copy(update={
        "rated_power": [POWER], "MaxChargePower": [POWER], "MaxDischargePower": [POWER],
        "capacity": [STORED], "soc_initial": [1.0], "max_DoD": [1.0],
        "degradation_rate": [0.0], "fixed_cost": [0.0], "maintenance_cost": [0.0],
        "efficiency_charge": [ETA], "efficiency_discharge": [ETA], "reservable": True})


def _island(tmp_path, duration):
    """One node: 50 MW of load on a 50 MW unit (no headroom), the battery,
    and a static reserve of 20 % of the load."""
    s = _system("S", [LOAD], tmp_path).model_copy(update={"batteries": {"bess": _battery()}})
    # None: no value reaches the models, which then read one hour
    hours = [] if duration is None else [duration]
    return s.model_copy(update={"nodes": s.nodes.model_copy(update={"reserve_duration": hours})})


def test_reserve_duration_is_one_hour_by_default():
    assert NodeConfig.model_fields["reserve_duration"].annotation == list[int]
    assert _make_node_config(3).model_copy(update={"reserve_duration": []}).reserve_duration == []
    nodes = NodeConfig(nodes_connections=[0.0] * 9)
    assert nodes.reserve_duration == [1, 1, 1]


@pytest.mark.julia
def test_reserve_duration_reaches_julia_with_its_zeros():
    from types import SimpleNamespace

    from esfex.bridge.adapters import _build_reserve_duration_dict

    def as_dict(values):
        d = _build_reserve_duration_dict(SimpleNamespace(nodes=SimpleNamespace(reserve_duration=values)))
        return {int(k): float(v) for k, v in d.items()}

    # 0 asks for no energy: it must not be dropped, as a zero requirement is
    assert as_dict([1, 0, 4, "x", -2]) == {1: 1.0, 2: 0.0, 3: 4.0, 5: 0.0}
    assert as_dict([]) == {}
    assert as_dict(None) == {}


@pytest.mark.julia
def test_master_input_carries_the_reserve_duration():
    from esfex.bridge.adapters import MasterProblemAdapter

    nodes = _make_node_config(2).model_copy(update={"reserve_duration": [0, 3]})
    base = _make_system_config(num_nodes=2).model_copy(update={"nodes": nodes})
    master = MasterProblemAdapter(config=base, years=[2025], base_year=2025,
                                  demand=np.ones((24, 2)))
    assert {int(k): float(v) for k, v in master._create_input().reserve_duration.items()} == {
        1: 0.0, 2: 3.0}


@pytest.mark.julia
@pytest.mark.parametrize("duration, sustained", [
    (None, STORED * ETA),        # one hour without a value: 4.75 MW
    (1, STORED * ETA),
    (2, STORED * ETA / 2),       # two hours: 2.375 MW
    (0, POWER),                  # power alone, as before
])
def test_dispatch_holds_the_reserve_the_battery_can_sustain(tmp_path, duration, sustained):
    required = RATIO * LOAD
    res = _run(_make_esfex_config(_island(tmp_path, duration)), tmp_path)
    # The steps inside the first window (30 steps of a day each): at a
    # window's end the battery may spend what it stores
    inside = slice(0, 20)
    short = np.asarray(res.loss_of_reserve_static)[..., inside]
    held = np.asarray(res.reserve_static)[..., inside]
    assert np.allclose(np.asarray(res.load_shed_array)[..., inside], 0.0, atol=1e-3)
    assert np.allclose(short, max(required - sustained, 0.0), atol=1e-3)
    assert np.allclose(held, min(required, sustained), atol=1e-3)
