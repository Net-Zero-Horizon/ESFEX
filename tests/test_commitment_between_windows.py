"""Minimum up and down times across rolling windows.

A window was given only which units were on in the step before it, not for how
long: what was left of a minimum up or down time was forgotten at every
window's start, so a reactor with 72 h of minimum down time could start again
the next day. The window now gets the commitment of the steps before, as many
as the longest minimum time, from as many windows as they span.
"""

import sys

import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_runner import _make_esfex_config, _make_generator  # noqa: E402
from test_zones import _make_system_config  # noqa: E402

from esfex.config.schema import PenaltiesConfig, TemporalConfig  # noqa: E402
from esfex.runner import (  # noqa: E402
    Orchestrator,
    _commitment_steps,
    _status_before_next_window,
)


def test_steps_of_commitment_a_window_needs():
    units = {"a": {"min_up": [8, 0], "min_down": [4, 5]}, "b": {"min_up": [0]}, "bess": {}}
    assert _commitment_steps(units, 1) == 8
    assert _commitment_steps(units, 3) == 3     # 8 h: three steps of 3 h
    assert _commitment_steps({"bess": {}}, 1) == 1
    assert _commitment_steps({}, 1) == 1
    gen = _make_generator("G", "Non-renewable", "Gas", [100.0], min_up=[4], min_down=[72])
    assert _commitment_steps({"g": gen}, 1) == 72


def test_the_steps_before_a_window_span_several_windows():
    first = _status_before_next_window(None, np.ones((1, 2, 2)) * 0.9999999, 4)
    # Without a window before, the units were off
    assert first.tolist() == [[[0, 1, 1]] * 2]
    second = _status_before_next_window(first, np.zeros((1, 2, 2)), 4)
    assert second.tolist() == [[[1, 1, 0, 0]] * 2]
    assert _status_before_next_window(second, np.full((1, 2, 2), 3.0), 1).tolist() == [[[3]] * 2]


STEP = 3
DAYS = 8


def _run(tmp_path, load, **base):
    """Status of a cheap 'Base' unit and output of a dear 'Gas' one over eight
    days of 3-h steps, in windows of a day with a day of look-ahead."""
    path = tmp_path / "demand.csv"
    np.savetxt(path, np.repeat(np.resize(load, 8760 // STEP), STEP))
    gens = {
        "base": _make_generator("Base", "Non-renewable", "Uranium", [100.0], fuel_cost=[5.0],
                                min_power=[0.5], degradation_rate=[0.0], **base),
        "gas": _make_generator("Gas", "Non-renewable", "Gas", [200.0], fuel_cost=[100.0],
                               min_power=[0.0], degradation_rate=[0.0]),
    }
    system = _make_system_config(num_nodes=1, generators=gens).model_copy(update=dict(
        demand_path=str(path), penalties=PenaltiesConfig(loss_of_load=10000.0)))
    cfg = _make_esfex_config(
        system, simulation_mode="unit_commitment", unit_commitment_hours=24 * DAYS,
        temporal=TemporalConfig(resolution_hours=STEP, rolling_horizon_hours=48,
                                overlap_hours=24))
    orch = Orchestrator(cfg, output_dir=tmp_path / "out")
    (res,) = orch.run(years=1, start_year=2025, keep_arrays=True)
    assert res.feasible and not res.failed_windows
    names = list(orch._gen_names)
    on = np.rint(res.gen_status[names.index("Base")].sum(axis=0)).astype(int)
    assert float(np.max(res.load_shed_array)) == pytest.approx(0.0, abs=1e-4)
    return on


@pytest.mark.julia
def test_a_unit_stays_off_for_its_minimum_down_time(tmp_path):
    # Below its minimum output in one step of the second day: it has to stop
    load = np.full(8 * DAYS, 90.0)
    load[14] = 30.0
    on = _run(tmp_path, load, min_down=[72])
    off = np.flatnonzero(on == 0)
    assert 14 in off
    assert len(off) == 72 // STEP                       # not a step more, nor less
    assert np.array_equal(off, np.arange(off[0], off[0] + 72 // STEP))


@pytest.mark.julia
def test_a_unit_stays_on_for_its_minimum_up_time(tmp_path):
    # The base unit is the dear one here: only a peak that the other cannot
    # cover starts it, in the last step of the second day
    load = np.full(8 * DAYS, 150.0)
    load[15] = 250.0
    on = _run(tmp_path, load, min_up=[60], start_up_cost=[10.0], maintenance_cost=[500.0])
    steps = np.flatnonzero(on)
    assert 15 in steps
    assert len(steps) == 60 // STEP
    assert np.array_equal(steps, np.arange(steps[0], steps[0] + 60 // STEP))
