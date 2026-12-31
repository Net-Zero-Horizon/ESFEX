"""Myopic masters follow the perfect-foresight RE trajectory.

Each one-year master used its year's initial share (last year's outcome) as
the target, so TARGET_RE_PENETRATION never entered a myopic run.
"""

import sys
from unittest.mock import patch

import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_runner import (  # noqa: E402
    _create_orchestrator, _make_esfex_config, _make_generator, _make_system_config)

from esfex.config.schema import MasterProblemConfig  # noqa: E402
from esfex.runner import (  # noqa: E402
    re_declared_targets,
    re_target_positions,
)
from esfex.runner import re_target_trajectory as _trajectory  # noqa: E402


def re_target_trajectory(initial, target, num_years, min_inc, max_inc):
    """The myopic path to one target, in the last year."""
    return _trajectory(initial, {num_years: target} if target > 0 else {},
                       num_years, min_inc, max_inc)

from esfex.utils.temporal import HOURS_STD_YEAR  # noqa: E402


def test_trajectory_is_linear_with_clamped_steps():
    # The initial share is year 0, as the minimum-increment floor and the
    # growth cap count it: year 1 is already one step along the path
    assert re_target_trajectory(0.1, 0.5, 5, 0.0, 1.0) == pytest.approx(
        [0.18, 0.26, 0.34, 0.42, 0.5])
    # Steps of 0.15 clamped to 0.05: the path ends below the target
    assert re_target_trajectory(0.0, 0.6, 4, 0.01, 0.05) == pytest.approx(
        [0.05, 0.10, 0.15, 0.20])
    # A step below the minimum is raised to it, up to the target: this path
    # went on to 55 %
    assert re_target_trajectory(0.4, 0.48, 3, 0.05, 1.0) == pytest.approx(
        [0.45, 0.48, 0.48])
    assert re_target_trajectory(0.3, 0.8, 1, 0.0, 1.0) == pytest.approx([0.8])


def test_no_target_and_no_minimum_increment_ask_nothing():
    """Without a target and without a minimum increment the path is 0 (the
    master builds no RE row): the clamped steps held every year at the
    initial share."""
    assert re_target_trajectory(0.3, 0.0, 4, 0.0, 1.0) == [0.0] * 4
    # A minimum increment asks for its floor without a target
    assert re_target_trajectory(0.3, 0.0, 2, 0.01, 1.0) == pytest.approx([0.31, 0.32])
    # A target below the initial share asks for no more than itself
    assert re_target_trajectory(0.3, 0.2, 2, 0.0, 1.0) == pytest.approx([0.2, 0.2])


def test_year_one_target_is_not_below_the_increment_floor():
    """The floor of RE-3 asks year y for initial + y × minimum increment.
    The path started at the initial share in year 1, one step behind the
    floor, so year 1's target asked for no growth while the floor did."""
    path = re_target_trajectory(0.05, 0.8, 25, 0.01, 0.10)
    assert all(p >= 0.05 + (y + 1) * 0.01 - 1e-12 for y, p in enumerate(path))
    assert path[-1] == pytest.approx(0.8)


def test_path_between_declared_years():
    """A myopic path joins the initial share and each declared year by
    straight lines, and asks nothing after the last one."""
    years = list(range(2025, 2033))
    targets = re_target_positions(1.0, {2027: 0.4, 2031: 0.8, 2020: 0.2}, years)
    # The year before the plan is left out; target_re_penetration is not used
    assert targets == {3: 0.4, 7: 0.8}
    assert _trajectory(0.1, targets, 8, 0.0, 1.0) == pytest.approx(
        [0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.0])
    # A year after the plan sets the line the plan's years follow
    assert _trajectory(0.0, re_target_positions(1.0, {2034: 1.0}, years), 4, 0.0, 1.0
                       ) == pytest.approx([0.1, 0.2, 0.3, 0.4])
    # A minimum increment keeps its floor after the last declared year
    assert _trajectory(0.1, {1: 0.5}, 3, 0.05, 1.0) == pytest.approx([0.5, 0.2, 0.25])


def test_declared_years_only_under_perfect_foresight():
    years = list(range(2025, 2031))
    # target_re_penetration: the last year
    assert re_target_positions(0.8, {}, years) == {6: 0.8}
    assert re_target_positions(0.0, {}, years) == {}
    assert re_declared_targets(0.1, {6: 0.8}, 6, 0.0, 1.0) == [0.0] * 5 + [0.8]
    assert re_declared_targets(0.1, {3: 0.4, 6: 0.8}, 6, 0.0, 1.0) == [
        0.0, 0.0, 0.4, 0.0, 0.0, 0.8]
    # Never above what the maximum increment reaches from the initial share
    assert re_declared_targets(0.1, {3: 0.4, 6: 0.8}, 6, 0.0, 0.05) == pytest.approx(
        [0.0, 0.0, 0.25, 0.0, 0.0, 0.4])
    # The floor of a minimum increment is asked for every year
    assert re_declared_targets(0.1, {2: 0.4}, 3, 0.05, 1.0) == pytest.approx([0.15, 0.4, 0.25])
    assert re_declared_targets(0.9, {}, 3, 0.05, 1.0) == pytest.approx([0.95, 1.0, 1.0])


def test_the_minimum_increment_stops_at_the_highest_target():
    """From 28 % to a target of 30 % in 26 years, the default point a year
    asked for 54 % in the last one, in both planning modes."""
    for path in (re_declared_targets, _trajectory):
        asked = path(0.28, {26: 0.30}, 26, 0.01, 0.10)
        assert asked[:2] == pytest.approx([0.29, 0.30])
        assert asked[2:] == pytest.approx([0.30] * 24)
        # The highest of several, before and after its year; one after the
        # plan counts
        assert path(0.1, {1: 0.4, 3: 0.2}, 5, 0.1, 1.0)[-1] == pytest.approx(0.4)
        assert path(0.1, {9: 0.4}, 5, 0.1, 1.0)[-1] == pytest.approx(0.4)
        # Without a target it goes on to 100 %
        assert path(0.1, {}, 5, 0.2, 1.0) == pytest.approx([0.3, 0.5, 0.7, 0.9, 1.0])


@pytest.mark.julia
def test_declared_targets_match_the_julia_master():
    from esfex.bridge.julia_setup import get_esfex_module

    ESFEX = get_esfex_module()
    for init, target, years, lo, hi in [(0.1, 0.9, 6, 0.01, 0.10),
                                        (0.0, 0.3, 4, 0.12, 1.0),
                                        (0.4, 0.3, 3, 0.05, 1.0),
                                        (0.8, 0.0, 4, 0.10, 1.0),
                                        (0.2, 0.5, 3, 0.0, 1.0)]:
        system = ESFEX.SystemNodeRange("s", 1, 1, init, target, lo, hi)
        jl = [float(ESFEX.declared_re_target(y, years, system)) for y in range(1, years + 1)]
        assert re_declared_targets(init, re_target_positions(target, {}, list(range(years))),
                                   years, lo, hi) == pytest.approx(jl)


def test_each_myopic_year_gets_its_trajectory_target(tmp_path):
    # Gas only: a renewable without a profile would count at full capacity
    gas = _make_generator("Gas", "Non-renewable", "Gas", [100.0, 50.0])
    sysc = _make_system_config(generators={"gas": gas}).model_copy(update={
        "target_re_penetration": 0.6, "min_annual_increment": 0.0,
        "max_annual_increment": 1.0})
    cfg = _make_esfex_config(sysc, master_problem=MasterProblemConfig(
        planning_mode="myopic"))
    orch = _create_orchestrator(cfg, tmp_path=tmp_path)
    orch._availability_cache = {}
    captured = []

    class FakeMaster:
        def __init__(self, **kwargs):
            captured.append(kwargs)

        def build_model(self, **_):
            pass

        def solve(self):
            return 1

        def get_solution_values(self):
            return {"solution": {}, "re_penetration_by_year": [0.0]}

    demand = np.full((4 * HOURS_STD_YEAR, 2), 10.0)
    with patch("esfex.bridge.adapters.MasterProblemAdapter", FakeMaster):
        orch._solve_master_problem_myopic(
            years_range=[2025, 2026, 2027, 2028], demand=demand[:HOURS_STD_YEAR],
            hours=HOURS_STD_YEAR, num_nodes=2, total_demand=demand)
    # No renewables: initial share 0 (year 0), linear to 0.6 over four years
    assert [c["re_target_override"] for c in captured] == [
        {(1, 1): pytest.approx(v)} for v in (0.15, 0.30, 0.45, 0.6)]
    # Each one-year master reads its own year's block of multi-year profiles
    assert [c["profile_start_hour"] for c in captured] == [
        k * HOURS_STD_YEAR for k in range(4)]


def test_trajectory_never_asks_for_more_than_100_percent():
    # The minimum step pushed the path past 100 %
    assert re_target_trajectory(0.6, 1.0, 3, 0.3, 1.0) == pytest.approx([0.9, 1.0, 1.0])


def _gas_only_myopic(tmp_path, solve_status, re_achieved=1.0748):
    """Four myopic years on a stand-in master; returns the run's result and
    the keyword arguments each year's master got."""
    gas = _make_generator("Gas", "Non-renewable", "Gas", [100.0, 50.0])
    sysc = _make_system_config(generators={"gas": gas}).model_copy(update={
        "target_re_penetration": 0.6, "min_annual_increment": 0.01,
        "max_annual_increment": 0.10})
    cfg = _make_esfex_config(sysc, master_problem=MasterProblemConfig(
        planning_mode="myopic"))
    orch = _create_orchestrator(cfg, tmp_path=tmp_path)
    orch._availability_cache = {}
    captured = []

    class FakeMaster:
        _last_status = "INFEASIBLE_OR_UNBOUNDED"

        def __init__(self, **kwargs):
            captured.append(kwargs)

        def build_model(self, **_):
            pass

        def solve(self):
            return solve_status(len(captured))

        def get_solution_values(self):
            # Renewables charging storage: the achieved share passes 100 %.
            # Over generation (losses included) the share is lower than over
            # demand
            return {"solution": {}, "re_penetration_by_year": np.array([re_achieved - 0.04]),
                    "re_demand_share_by_system": {"global": [re_achieved]}}

        def conflict(self):
            return ["re_min_increment_s1_y1 : re_ratio_s1_y1 >= 1.08", "re_ratio_s1_y1 <= 1"]

    demand = np.full((4 * HOURS_STD_YEAR, 2), 10.0)
    with patch("esfex.bridge.adapters.MasterProblemAdapter", FakeMaster):
        out = orch._solve_master_problem_myopic(
            years_range=[2025, 2026, 2027, 2028], demand=demand[:HOURS_STD_YEAR],
            hours=HOURS_STD_YEAR, num_nodes=2, total_demand=demand)
    return out, captured


def test_the_share_reached_does_not_move_the_target(tmp_path):
    """Each year's RE-3 floor started at the share reached the year before. Above
    100 % (Cuba: 107 % in 2027) the next master had to reach 108 % with a
    share capped at 1, and every later year was infeasible in presolve."""
    out, captured = _gas_only_myopic(tmp_path, lambda _: 1)
    assert out[0] is not None and len(captured) == 4
    # No renewables: from 0 to 60 %, at most 10 points a year
    assert [c["re_target_override"] for c in captured] == [
        {(1, 1): pytest.approx(v)} for v in (0.1, 0.2, 0.3, 0.4)]
    assert [c["initial_re_penetration"] for c in captured] == [0.0] * 4


def test_max_increment_is_measured_from_the_share_achieved(tmp_path):
    """The maximum increment capped only a credited share, never the
    renewable energy: each myopic year now caps the growth over the share
    the year before achieved (year 1: the initial share), clamped to 1. The
    share is renewable generation over demand, the cap's base, not over
    total generation."""
    out, captured = _gas_only_myopic(tmp_path, lambda _: 1, re_achieved=0.34)
    assert out[0] is not None
    assert [c["re_share_anchor"] for c in captured] == [
        pytest.approx([0.0]), pytest.approx([0.34]), pytest.approx([0.34]),
        pytest.approx([0.34])]
    (tmp_path / "over").mkdir()
    _, captured = _gas_only_myopic(tmp_path / "over", lambda _: 1)
    assert [c["re_share_anchor"] for c in captured][1:] == [[1.0]] * 3


def _wind_island_myopic(tmp_path, max_inc):
    """Two myopic years of an island with cheap wind; returns each year's
    solve status and achieved RE share."""
    from test_myopic_master_history import _system
    from test_zones import _make_technology

    from esfex.bridge.adapters import MasterProblemAdapter
    from esfex.config.schema import TemporalConfig

    wind = _make_technology("Wind", "Wind", 1, invest_cost=300000.0)
    sysc = _system("Island", tmp_path)
    sysc = sysc.model_copy(update={
        "technologies": {**sysc.technologies, "wind": wind},
        "target_re_penetration": 0.2, "min_annual_increment": 0.01,
        "max_annual_increment": max_inc})
    cfg = _make_esfex_config(
        sysc, simulation_mode="development",
        temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720, overlap_hours=0),
        master_problem=MasterProblemConfig(planning_mode="myopic"))
    statuses, shares = [], []
    solve = MasterProblemAdapter.solve

    def recording_solve(self):
        statuses.append(solve(self))
        if statuses[-1] == 1:
            shares.append(float(np.atleast_1d(
                self.get_solution_values()["re_penetration_by_year"])[0]))
        return statuses[-1]

    orch = _create_orchestrator(cfg, tmp_path=tmp_path / "out")
    with patch.object(MasterProblemAdapter, "solve", recording_solve):
        orch.run(years=2, master_only=True)
    assert orch.master_solution is not None
    return statuses, shares


@pytest.mark.julia
def test_myopic_year_after_a_fully_renewable_year_is_optimal(tmp_path):
    """Year 1 covers the whole load with cheap wind (achieved share 100 %).
    Year 2's minimum increment was anchored there and asked for 101 % of a
    share capped at 100 %: the master was infeasible."""
    statuses, shares = _wind_island_myopic(tmp_path, 1.0)
    assert statuses == [1, 1]
    assert shares[0] >= 0.99                       # wind serves all the load


@pytest.mark.julia
def test_myopic_years_grow_at_most_the_max_increment(tmp_path):
    """With cheap wind the first one-year master went from 0 % to 100 %
    renewable: max_annual_increment bounded only a credited share. Each
    year now grows at most 10 points over the share achieved the year
    before."""
    statuses, shares = _wind_island_myopic(tmp_path, 0.10)
    assert statuses == [1, 1]
    assert shares[0] <= 0.10 + 1e-6
    assert shares[1] <= shares[0] + 0.10 + 1e-6
    assert shares[1] > 0.15                        # cheap wind still grows


def test_a_year_that_is_not_optimal_stops_the_run(tmp_path, caplog):
    """The run used to log the failure and go on: later years planned from
    a fleet without that year's builds and the dispatch ran on the stale
    plan. It now stops, saying why."""
    caplog.set_level("ERROR", logger="esfex.runner")
    out, captured = _gas_only_myopic(tmp_path, lambda n: 1 if n < 2 else -1)
    assert out == (None, None, None, None)
    assert len(captured) == 2                      # no year after the failure
    text = caplog.text
    assert "Myopic year 2026" in text and "INFEASIBLE_OR_UNBOUNDED" in text
    assert "years 2025-2025 were planned" in text
    assert "re_ratio_s1_y1 <= 1" in text


def _foresight_targets(tmp_path, achieved, **system):
    """The yearly RE targets a perfect-foresight master hands to the
    dispatch, on a stand-in master whose plan reached ``achieved``."""
    from unittest.mock import MagicMock

    gas = _make_generator("Gas", "Non-renewable", "Gas", [100.0, 50.0])
    sysc = _make_system_config(generators={"gas": gas}).model_copy(update=system)
    orch = _create_orchestrator(
        _make_esfex_config(sysc, master_problem=MasterProblemConfig()), tmp_path=tmp_path)
    orch._availability_cache = {}
    master = MagicMock()
    master.npv_retirement = False
    master.solver_method = "highs"
    master.loss_totals = None
    master.solve.return_value = 1
    master.get_solution_values.return_value = {
        "solution": {}, "re_penetration_by_year": list(achieved)}
    years = [2025, 2026, 2027, 2028]
    demand = np.full((len(years) * HOURS_STD_YEAR, 2), 10.0)
    with patch("esfex.runner.MasterProblemAdapter", return_value=master), \
            patch.object(orch, "_record_master_diagnostics"), \
            patch.object(orch, "_store_master_fuel"), \
            patch.object(orch, "_record_npv_retirements"):
        out = orch._solve_master_problem_foresight(
            years, demand[:HOURS_STD_YEAR], HOURS_STD_YEAR, 2, total_demand=demand)
    return out[3]


@pytest.mark.julia
def test_foresight_hands_the_dispatch_its_target_not_the_share_the_plan_reached(tmp_path):
    """The dispatch got the RE share the master's plan reached on its own
    days as its target, in perfect foresight only: a target even without
    one, and never the configured target. Only the declared years ask."""
    achieved = [0.44, 0.45, 0.46, 0.47]
    assert _foresight_targets(
        tmp_path, achieved, target_re_penetration=0.6, min_annual_increment=0.0,
        max_annual_increment=1.0) == {2025: 0.0, 2026: 0.0, 2027: 0.0, 2028: 0.6}
    # The declared years in place of the last one
    assert _foresight_targets(
        tmp_path, achieved, target_re_penetration=0.6, min_annual_increment=0.0,
        max_annual_increment=1.0, target_re_penetration_by_year={2026: 0.2, 2027: 0.5}) == {
            2025: 0.0, 2026: 0.2, 2027: 0.5, 2028: 0.0}
    # Without a target the dispatch gets none, whatever the plan reached
    assert _foresight_targets(
        tmp_path, achieved, target_re_penetration=0.0, min_annual_increment=0.0,
        max_annual_increment=1.0) == dict.fromkeys(range(2025, 2029), 0.0)


def test_targets_outside_the_plan_are_told(tmp_path, caplog):
    caplog.set_level("WARNING", logger="esfex.runner")
    asked = _foresight_targets(tmp_path, [0.4] * 4, min_annual_increment=0.0,
                               target_re_penetration_by_year={2040: 0.7, 2050: 1.0})
    assert asked == dict.fromkeys(range(2025, 2029), 0.0)
    # The run reads the systems of its configuration
    orch = _create_orchestrator(_make_esfex_config(
        _make_system_config().model_copy(
            update={"target_re_penetration_by_year": {2040: 0.7, 2050: 1.0}})),
        tmp_path=tmp_path)
    caplog.clear()
    orch._warn_re_targets_outside_plan([2025, 2026])
    assert "names 2040, 2050, outside the planned years 2025-2026" in caplog.text
    caplog.clear()
    orch._warn_re_targets_outside_plan(list(range(2025, 2041)))
    assert not caplog.records


def test_one_rule_hands_the_targets_to_the_dispatch():
    from esfex.runner import dispatch_re_targets

    # Every system's target when each system has its own path
    assert dispatch_re_targets([2030, 2031], [[0.2, 0.3], [0.5, 0.6]]) == {
        2030: [0.2, 0.5], 2031: [0.3, 0.6]}
