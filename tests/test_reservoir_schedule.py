"""Reservoirs in rolling windows follow the year's mid-term schedule.

A window of two days cannot see the dry season. Each window used to keep
its reservoirs cyclic: the level at the end of the window within
``soc_end_tolerance`` of the level at its start. The band applied at the
end of the look-ahead while the next window starts at the last kept step,
so the level drifted; it was relative, so a reservoir that started a
window empty ended it empty; and no water was carried from the wet season
to the dry one.

Before the windows of a year the year is now solved once as a linear
program on daily steps (Dispa-SET's mid-term scheduling), and each window
ends at or above the level that schedule has at the window's last step.
The step of that run is the user's (``temporal.mid_term_resolution_hours``).
"""

import logging
import sys
from unittest.mock import patch

import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_runner import (  # noqa: E402
    _create_orchestrator,
    _make_esfex_config,
    _make_generator,
    _make_system_config,
)

from esfex import runner  # noqa: E402
from esfex.runner import Orchestrator, SimulationState, schedule_level_at  # noqa: E402


# ---------------------------------------------------------------------------
# The schedule between its points
# ---------------------------------------------------------------------------

def test_schedule_level_is_linear_between_its_points():
    # One unit at one bus: the level at the start of three days and at the
    # end of the third
    levels = np.array([[[100.0, 40.0, 0.0, 60.0]]])
    assert schedule_level_at(levels, 24, 0).tolist() == [[100.0]]
    assert schedule_level_at(levels, 24, 24).tolist() == [[40.0]]
    assert schedule_level_at(levels, 24, 12).tolist() == [[70.0]]
    assert schedule_level_at(levels, 24, 66).tolist() == [[45.0]]
    assert schedule_level_at(levels, 24, 72).tolist() == [[60.0]]
    # Outside the schedule: its first and last level
    assert schedule_level_at(levels, 24, 500).tolist() == [[60.0]]
    assert schedule_level_at(levels, 24, -5).tolist() == [[100.0]]


def test_schedule_level_keeps_the_unit_and_bus_axes():
    levels = np.arange(2 * 3 * 5, dtype=float).reshape(2, 3, 5)
    at = schedule_level_at(levels, 6, 9)
    assert at.shape == (2, 3)
    np.testing.assert_allclose(at, 0.5 * (levels[..., 1] + levels[..., 2]))


# ---------------------------------------------------------------------------
# The year's dispatch: one mid-term run, then a level for every window
# ---------------------------------------------------------------------------

def _system(reservoir=True):
    # Units at their rated power: no ageing
    new = dict(initial_age=[0, 0], degradation_rate=[0.0, 0.0])
    gens = {
        "gas": _make_generator("Gas", "Non-renewable", "Gas", [100.0, 0.0], **new),
        "peaker": _make_generator("Peaker", "Non-renewable", "Diesel", [200.0, 0.0],
                                  fuel_cost=[300.0, 300.0], **new),
    }
    if reservoir:
        gens["hydro"] = _make_generator(
            "Hydro", "Renewable", "Water", [60.0, 0.0], **new,
            fuel_cost=[0.0, 0.0], start_up_cost=[0.0, 0.0],
            reservoir_capacity=[2000.0, 0.0], reservoir_initial_level=[0.0, 0.0],
            reservoir_min_level=[0.0, 0.0], reservoir_max_level=[1.0, 1.0],
            reservoir_turbine_efficiency=[1.0, 1.0], reservoir_spillage_allowed=True,
        )
    return _make_system_config(generators=gens)


def _orch(tmp_path, hours=96, window=48, overlap=24, reservoir=True, rolling=True):
    orch = _create_orchestrator(config=_make_esfex_config(_system(reservoir)),
                                tmp_path=tmp_path)
    t = orch.config.temporal
    t.use_rolling_horizon = rolling
    t.rolling_horizon_hours, t.overlap_hours = window, overlap
    orch.state = SimulationState(year=2025, base_year=2025, units_config={})
    orch._sector_shares = {}
    orch._total_hours = hours
    orch._rooftop_generation = None
    orch._ev_charging_profiles = None
    orch._v2g_availability_profiles = None
    orch._progress = None
    orch._bus_to_node = None
    return orch


# Unit × bus × (days + 1): the hydro unit's level at the start of each of
# four days and at the end of the fourth
SCHEDULE = np.zeros((3, 2, 5))
SCHEDULE[2, 0] = [0.0, 900.0, 1800.0, 1000.0, 0.0]


def _run_mocked(orch, hours=96, mid_term=SCHEDULE, re_energy=None, used=(), **dispatch):
    """The year's dispatch with ``_solve_window`` replaced: the mid-term run
    gives the levels *mid_term* (None: it does not solve) and, per system
    with a growth cap, the renewable energy *re_energy* of each of its
    steps; the windows' committed steps use *used* MWh of renewable energy,
    one value per window."""
    calls = []
    use = list(used)

    def fake_solve(**kw):
        calls.append(kw)
        if kw.get("mid_term_step_hours") is not None:
            return None if mid_term is None else {
                "reservoir_level": mid_term, "objective": 0.0, "re_cap_profile": re_energy}
        return {"objective": 0.0, "boundary_conditions": {},
                "re_cap_values": [(use.pop(0), 0.0)] if use else None}

    ramp = np.linspace(10.0, 105.0, hours)
    demand = np.column_stack([ramp, 0.0 * ramp])
    with patch.object(orch, "_solve_window", side_effect=fake_solve), \
            patch.object(orch, "_compute_derived_metrics"):
        orch._run_operational_dispatch(
            year=2025, year_idx=0, num_years=1,
            demand=demand, hours=hours, num_nodes=2, **dispatch,
        )
    # A window's target is its own: the state carried on does not hold it
    assert "reservoir_level_end_min" not in orch.state.boundary_conditions
    return calls, demand


def test_year_is_scheduled_once_on_daily_steps(tmp_path):
    calls, demand = _run_mocked(_orch(tmp_path))
    mid = [c for c in calls if c.get("mid_term_step_hours") is not None]
    assert len(mid) == 1 and calls[0] is mid[0]
    m = mid[0]
    assert m["mid_term_step_hours"] == 24
    assert m["hours"] == 4 and m["keep_hours"] == 4 and m["start_hour"] == 0
    # The demand of each day is its mean: the energy is the year's
    np.testing.assert_allclose(m["demand"], demand.reshape(4, 24, 2).mean(axis=1))
    # The year as one window: cyclic, with no schedule of its own
    assert m["boundary_conditions"]["battery_soc_end_cyclic"] is True
    assert "reservoir_level_end_min" not in m["boundary_conditions"]


def test_each_window_ends_at_the_level_of_its_last_step(tmp_path):
    calls, _ = _run_mocked(_orch(tmp_path))
    windows = [c for c in calls if c.get("mid_term_step_hours") is None]
    # 48 h windows that keep 24 h: they end at hours 48, 72 and 96, the
    # look-ahead included
    assert [c["start_hour"] + c["hours"] for c in windows] == [48, 72, 96]
    got = [c["boundary_conditions"]["reservoir_level_end_min"] for c in windows]
    assert [g[2, 0] for g in got] == [1800.0, 1000.0, 0.0]
    assert all(g.shape == (3, 2) for g in got)


def test_window_end_between_two_days_is_interpolated(tmp_path):
    # 36 h windows that keep 24 h end at hours 36, 60, 84 and 96
    calls, _ = _run_mocked(_orch(tmp_path, window=36, overlap=12))
    windows = [c for c in calls if c.get("mid_term_step_hours") is None]
    assert [c["start_hour"] + c["hours"] for c in windows] == [36, 60, 84, 96]
    got = [c["boundary_conditions"]["reservoir_level_end_min"][2, 0] for c in windows]
    assert got == pytest.approx([1350.0, 1400.0, 500.0, 0.0])


@pytest.mark.parametrize("configured, dispatch_step, step, steps", [
    (24, 1, 24, 4),     # the default: daily means
    (1, 1, 1, 96),      # hourly: the run sees the peaks within a day
    (12, 1, 12, 8),
    (24, 6, 24, 4),     # counted in whole steps of the dispatch
    (1, 6, 6, 16),      # never below the dispatch's own step
    (8, 6, 6, 16),      # rounded to whole steps of the dispatch
    (500, 1, 48, 2),    # a horizon shorter than two steps keeps two
])
def test_mid_term_run_takes_the_configured_step(tmp_path, configured, dispatch_step,
                                                step, steps):
    orch = _orch(tmp_path)
    orch.config.temporal.resolution_hours = dispatch_step
    orch.config.temporal.mid_term_resolution_hours = configured
    # The hydro unit's level rises 10 MWh-eq every hour
    levels = np.zeros((3, 2, steps + 1))
    levels[2, 0] = 10.0 * step * np.arange(steps + 1)
    calls, demand = _run_mocked(orch, mid_term=levels)

    mid = [c for c in calls if c.get("mid_term_step_hours") is not None]
    assert len(mid) == 1
    assert mid[0]["mid_term_step_hours"] == step
    assert mid[0]["hours"] == steps and mid[0]["keep_hours"] == steps
    np.testing.assert_allclose(mid[0]["demand"],
                               demand.reshape(steps, 96 // steps, 2).mean(axis=1))
    # Whatever the step, each window ends at the level of its last hour:
    # 48 h windows that keep 24 h end at hours 48, 72 and 96
    windows = [c for c in calls if c.get("mid_term_step_hours") is None]
    got = [c["boundary_conditions"]["reservoir_level_end_min"][2, 0] for c in windows]
    assert got == pytest.approx([480.0, 720.0, 960.0])


def test_mid_term_step_is_daily_unless_set():
    from pydantic import ValidationError

    from esfex.config.schema import TemporalConfig

    assert TemporalConfig().mid_term_resolution_hours == 24
    assert TemporalConfig(mid_term_resolution_hours=1).mid_term_resolution_hours == 1
    with pytest.raises(ValidationError):
        TemporalConfig(mid_term_resolution_hours=0)


def test_no_schedule_without_a_reservoir(tmp_path):
    calls, _ = _run_mocked(_orch(tmp_path, reservoir=False))
    assert all(c.get("mid_term_step_hours") is None for c in calls)
    assert all("reservoir_level_end_min" not in c["boundary_conditions"] for c in calls)


def test_the_windows_of_the_mid_term_run():
    from esfex.runner import mid_term_ranges

    # 48 h windows that keep 24 h, on daily steps: two days each
    windows = [(0, 48), (24, 72), (48, 96)]
    assert mid_term_ranges(windows, 24, 4) == [(0, 1), (1, 2), (2, 3)]
    # On the dispatch's own step: the windows' steps
    assert mid_term_ranges(windows, 1, 96) == [(0, 47), (24, 71), (48, 95)]
    # An end inside a step of the schedule takes the step
    assert mid_term_ranges([(0, 36), (24, 60)], 24, 3) == [(0, 1), (1, 2)]
    # Windows inside one step of the schedule: the step, once
    assert mid_term_ranges([(0, 12), (6, 18), (12, 24)], 24, 1) == [(0, 0)]
    assert mid_term_ranges([], 24, 4) == []


def test_a_growth_cap_is_scheduled_without_a_reservoir(tmp_path):
    """A year with a growth cap of the renewable share has its mid-term run
    too: it holds the cap as the year's energy and the RE target over the
    steps of each window, and each window may use what is left of the
    year's energy less what the run uses after it."""
    from esfex.runner import RECap

    cap = RECap("s", [0, 1], 0.5, 0.4, "plan")
    energy = [np.array([100.0, 400.0, 900.0, 500.0])]       # of each day
    # No reservoir: the run has no levels
    calls, demand = _run_mocked(_orch(tmp_path, reservoir=False), mid_term=np.zeros(0),
                                re_energy=energy, used=[150.0, 300.0, 1000.0], re_caps=[cap])
    allowance = 0.5 * demand.sum()
    mid, *windows = calls
    assert mid["mid_term_step_hours"] == 24
    assert mid["re_cap"] == [([0, 1], pytest.approx(allowance))]
    assert mid["re_target_ranges"] == [(0, 1), (1, 2), (2, 3)]
    assert all(c.get("mid_term_step_hours") is None for c in windows)
    assert all(c.get("re_target_ranges") is None for c in windows)
    assert all("reservoir_level_end_min" not in c["boundary_conditions"] for c in windows)
    # The first day and its look-ahead: the days after them have 1,800 and
    # 1,400 MWh in the schedule. The first day used 150 MWh
    assert windows[0]["re_cap"] == [
        ([0, 1], pytest.approx(allowance - 1800.0), pytest.approx(allowance - 1400.0))]
    assert windows[1]["re_cap"] == [
        ([0, 1], pytest.approx(allowance - 150.0 - 1400.0),
         pytest.approx(allowance - 150.0 - 500.0))]
    # The last window keeps all its steps: what is left, and no second limit
    assert windows[2]["re_cap"] == [([0, 1], pytest.approx(allowance - 450.0), None)]


def test_a_schedule_without_the_caps_energy_leaves_the_windows_their_order(tmp_path, caplog):
    from esfex.runner import RECap

    cap = RECap("s", [0, 1], 0.5, 0.4, "plan")
    with caplog.at_level(logging.WARNING, logger="esfex.runner"):
        calls, demand = _run_mocked(_orch(tmp_path), used=[150.0, 300.0, 1000.0],
                                    re_caps=[cap])
    allowance = 0.5 * demand.sum()
    windows = [c for c in calls if c.get("mid_term_step_hours") is None]
    # The reservoir levels are followed; of the cap, all that is left
    assert [c["boundary_conditions"]["reservoir_level_end_min"][2, 0] for c in windows] == \
        [1800.0, 1000.0, 0.0]
    assert [c["re_cap"][0][1] for c in windows] == pytest.approx(
        [allowance, allowance - 150.0, allowance - 450.0])
    assert any("mid-term schedule is incomplete" in r.message
               and "in their order" in r.message for r in caplog.records)


def test_no_schedule_for_a_year_solved_as_one_window(tmp_path):
    calls, _ = _run_mocked(_orch(tmp_path, rolling=False))
    assert len(calls) == 1 and calls[0].get("mid_term_step_hours") is None
    assert "reservoir_level_end_min" not in calls[0]["boundary_conditions"]


def test_a_schedule_that_does_not_solve_leaves_the_windows_cyclic(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger="esfex.runner"):
        calls, _ = _run_mocked(_orch(tmp_path), mid_term=None)
    windows = [c for c in calls if c.get("mid_term_step_hours") is None]
    assert len(windows) == 3
    assert all("reservoir_level_end_min" not in c["boundary_conditions"] for c in windows)
    assert any("mid-term schedule did not solve" in r.message for r in caplog.records)


def test_units_built_by_the_master_count_as_reservoirs(tmp_path):
    orch = _orch(tmp_path, reservoir=False)
    assert not orch._has_reservoir(2025, None)
    assert not orch._has_reservoir(2025, {"gas": {"reservoir_capacity": [0.0, 0.0]}})
    assert orch._has_reservoir(2025, {"new": {"reservoir_capacity": [0.0, 500.0]}})
    assert _orch(tmp_path)._has_reservoir(2025, None)


# ---------------------------------------------------------------------------
# End to end: the water of the wet days reaches the dry ones
# ---------------------------------------------------------------------------

def _run_year(tmp_path, scheduled, mode="dcopf", solver="highs", **dispatch):
    """Four days: two wet ones with a load the gas unit covers, then two dry
    ones with a load 40 MW above it. Rolling windows of 24 h that keep 12."""
    hours = 96
    orch = _orch(tmp_path, hours=hours, window=24, overlap=12)
    orch.primary_system.power_flow_mode = mode
    orch.config.solver.name = solver
    if solver == "ipopt":
        orch.config.solver.gap = 1e-6       # its convergence tolerance
    inflow = np.zeros((hours, 2))
    inflow[:48, 0] = 40.0
    # The merged system names its units "<system>__<key>"
    hydro = next(k for k in orch.primary_system.generators if k.endswith("hydro"))
    orch._availability_cache, orch._inflow_cache = {}, {hydro: inflow}
    orch._gen_names, orch._bat_names = [], []
    orch._num_nodes = 2
    demand = np.zeros((hours, 2))
    demand[:48, 0], demand[48:, 0] = 90.0, 140.0
    kwargs = dict(year=2025, year_idx=0, num_years=1, demand=demand, hours=hours,
                  num_nodes=2, units_config=orch._gather_units(), **dispatch)
    if scheduled:
        return orch._run_operational_dispatch(**kwargs)
    with patch.object(orch, "_mid_term_schedule", return_value=None):
        return orch._run_operational_dispatch(**kwargs)


@pytest.mark.julia
def test_windows_keep_the_water_the_dry_days_need(tmp_path):
    yr = _run_year(tmp_path, scheduled=True)
    gen = np.asarray(yr.gen_output)          # gas, peaker, hydro × node × hour
    assert gen.shape[-1] == 96
    # The wet days' inflow (40 MW-eq for 48 h) is kept and covers the 40 MW
    # the gas unit lacks on the dry days: the peaker stays off
    assert gen[2, :, :48].sum() == pytest.approx(0.0, abs=1e-4)
    assert gen[2, :, 48:].sum() == pytest.approx(40.0 * 48, rel=1e-6)
    assert gen[1].sum() == pytest.approx(0.0, abs=1e-4)
    level = np.asarray(yr.reservoir_level)[2, 0]
    assert level.max() == pytest.approx(40.0 * 48, rel=1e-6)
    assert yr.cost_breakdown.get("soc_violation_cost", 0.0) == pytest.approx(0.0, abs=1e-6)


@pytest.mark.julia
def test_the_schedule_and_the_windows_hold_the_growth_cap(tmp_path, caplog):
    """A growth cap of 10 % of the demand on the renewable share: the hydro
    unit may turbine 1,104 of the 1,920 MWh of inflow. The year's schedule
    and the windows, which look 12 h ahead, keep within it, and the peaker
    covers what the dry days lack. The windows leave for the steps after
    them the energy the schedule uses there: none of the cap's energy goes
    to the wet days, where it would save the gas unit's fuel, and all of it
    to the dry ones, where it saves the peaker's. (Shared among the windows
    by what each can use, the last window of the wet days turbined a fifth
    of it against the gas unit.)"""
    from esfex.runner import RECap

    demand = 90.0 * 48 + 140.0 * 48
    with caplog.at_level(logging.WARNING):
        yr = _run_year(tmp_path, scheduled=True,
                       re_caps=[RECap("s", [0, 1], 0.10, 0.0, "plan")])
    assert not [r for r in caplog.records if "schedule" in r.getMessage().lower()]
    gen = np.asarray(yr.gen_output)
    assert gen[2].sum() == pytest.approx(0.10 * demand, rel=1e-6)
    assert gen[2, :, :48].sum() == pytest.approx(0.0, abs=1e-4)
    assert gen[1, :, :48].sum() == pytest.approx(0.0, abs=1e-4)
    assert gen[1].sum() == pytest.approx(40.0 * 48 - 0.10 * demand, rel=1e-6)
    assert yr.load_shed == pytest.approx(0.0, abs=1e-4)
    assert yr.re_growth_cap == {"s": pytest.approx(
        {"cap": 0.10, "anchor": 0.0, "share": 0.10, "over": 0.0}, abs=1e-6)}
    assert yr.cost_breakdown.get("re_growth_cap_cost", 0.0) == pytest.approx(0.0, abs=1e-6)


@pytest.mark.julia
def test_without_the_schedule_the_dry_days_run_on_the_peaker(tmp_path):
    """What the schedule replaces: each window ends near the level it started
    at, so the inflow is turbined as it comes (or stays in the reservoir)
    and the dry days run on the peaker."""
    yr = _run_year(tmp_path, scheduled=False)
    gen = np.asarray(yr.gen_output)
    assert gen[2, :, 48:].sum() < 0.1 * 40.0 * 48
    assert gen[1].sum() > 0.9 * 40.0 * 48
    assert yr.objective > 1.5 * _run_year(tmp_path, scheduled=True).objective


@pytest.mark.julia
@pytest.mark.parametrize("mode, solver", [("acopf_soc", "clarabel"), ("acopf_polar", "ipopt")])
def test_the_schedule_is_a_linear_program_in_the_ac_modes(tmp_path, mode, solver):
    """The mid-term run of an AC-OPF system takes the DC flow and an LP
    solver; the windows keep their formulation and follow its levels."""
    built = []
    adapter = runner.PowerSystemAdapter

    def recorded(**kw):
        built.append((kw["run_mode"], kw["system_config"].power_flow_mode,
                      kw["config"].solver.name))
        return adapter(**kw)

    with patch.object(runner, "PowerSystemAdapter", recorded):
        yr = _run_year(tmp_path, scheduled=True, mode=mode, solver=solver)
    assert built[0] == ("mid_term_scheduling", "dcopf", "highs")
    assert len(built) > 2
    assert {b[1:] for b in built[1:]} == {(mode, solver)}

    gen = np.asarray(yr.gen_output)
    assert gen[2, :, :48].sum() == pytest.approx(0.0, abs=1.0)
    assert gen[2, :, 48:].sum() == pytest.approx(40.0 * 48, rel=1e-3)
    assert yr.load_shed == pytest.approx(0.0, abs=1e-2)


def test_a_cascade_keeps_its_link_when_a_run_renames_its_units():
    """A run of several nodes names each unit after its system; the name of
    the reservoir a unit discharges into stayed as written and matched none."""
    system = _system()
    upper = system.generators["hydro"].model_copy(
        update={"name": "Upper", "cascade_downstream": "Hydro"})
    system = system.model_copy(
        update={"generators": {**system.generators, "upper": upper}})
    for merged in Orchestrator._merge_systems(_make_esfex_config(system))[:2]:
        gens = {k.split("__")[-1]: g for k, g in merged.generators.items()}
        assert gens["upper"].cascade_downstream == gens["hydro"].name
        assert gens["hydro"].cascade_downstream == ""
