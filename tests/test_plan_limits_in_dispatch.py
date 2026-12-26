"""The plan's annual budget and RE growth cap hold in the dispatch too.

Two limits of the master did not reach the dispatch of the years it planned:

- with ``budget_scope: total`` the master keeps each year's investment plus
  operation within ``max_annual_investment``, but the dispatch had no budget
  unless ``max_annual_operating_cost`` was set, one value for every year. The
  dispatch of a year now operates on what the capital the plan pays that year
  leaves of the budget, at the master's price of a $ over it;
- ``max_annual_increment`` capped the growth of the renewable share of demand
  in the master only. The dispatch of a year now holds its renewable
  generation within the share its previous year reached plus the increment,
  and curtails the rest.
"""

import logging
import sys

import h5py
import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_runner import _make_esfex_config, _make_generator  # noqa: E402
from test_zones import _make_system_config, _make_technology  # noqa: E402

from esfex.config.schema import (  # noqa: E402
    MasterProblemConfig,
    OutageWindow,
    PenaltiesConfig,
    TemporalConfig,
)
from esfex.runner import RECap, YearRECap, window_share  # noqa: E402

LOAD = 60.0        # MW
DIESEL = 200.0     # $/MWh
VOLL = 10000.0     # $/MWh
YEAR_MWH = LOAD * 8760


# ---------------------------------------------------------------------------
# Sharing a year's allowance among its windows
# ---------------------------------------------------------------------------

def test_window_share():
    assert window_share(100.0, 5.0, 10.0) == pytest.approx(50.0)
    # The rest of the year holds none: all that is left; nothing left: none
    assert window_share(30.0, 0.0, 0.0) == pytest.approx(30.0)
    assert window_share(-5.0, 4.0, 8.0) == 0.0


def _year_cap(share, demand, available, nodes=(0,), step_hours=1.0):
    cap = RECap("s", list(nodes), share, share - 0.1, "dispatch")
    return YearRECap.of(cap, np.asarray(demand, float), np.asarray(available, float),
                        step_hours)


def test_year_cap_is_a_share_of_the_demand():
    # 4 steps of 2 h, 10 MW of load: 80 MWh, of which 40 % may be renewable
    yc = _year_cap(0.4, [[10.0]] * 4, [[20.0], [0.0], [20.0], [5.0]], step_hours=2.0)
    assert yc.demand == pytest.approx(80.0)
    assert yc.allowance == pytest.approx(32.0) and yc.left == pytest.approx(32.0)
    # Usable per step: the lower of what is available and the load
    assert yc.usable_from == pytest.approx([50.0, 30.0, 30.0, 10.0, 0.0])


def test_windows_share_the_cap_by_the_renewable_energy_they_can_use():
    """A sunny half and a dull half: the cap's energy goes where the
    renewable energy is, not in equal parts with the demand."""
    yc = _year_cap(0.4, [[10.0]] * 4, [[10.0], [10.0], [2.0], [2.0]])
    assert yc.allowance == pytest.approx(16.0)
    first = yc.window(0, 2)
    assert first == pytest.approx(16.0 * 20.0 / 24.0)
    yc.take(first, 0.0)
    # The last window gets all that is left
    assert yc.window(2, 4) == pytest.approx(16.0 - first)
    yc.take(4.0, 0.0)
    assert yc.reached == pytest.approx((first + 4.0) / 40.0)


def test_a_cap_that_does_not_bind_in_the_year_binds_in_no_window():
    """The year's renewables can give 35 % and the cap allows 40 %: every
    window may use all it can, the sunny ones too."""
    available = [[6.0], [6.0], [2.25], [2.25], [2.25], [2.25]]
    yc = _year_cap(0.4, [[10.0]] * 6, available)
    for start in range(0, 6, 2):
        usable = sum(a[0] for a in available[start:start + 2])
        share = yc.window(start, start + 2)
        assert share >= usable - 1e-9
        yc.take(usable, 0.0)
    assert yc.reached == pytest.approx(0.35)
    # In equal parts with the demand the first window would get 8 MWh
    # of the 12 MWh it can use
    assert window_share(yc.allowance, 20.0, 60.0) == pytest.approx(8.0)


def test_look_ahead_steps_get_the_share_of_the_next_windows():
    """A window that commits two steps and looks two ahead: the look-ahead
    may use what the next window would get if this one uses its share."""
    yc = _year_cap(0.4, [[10.0]] * 6, [[10.0], [10.0], [2.0], [2.0], [6.0], [6.0]])
    assert yc.allowance == pytest.approx(24.0)
    first = yc.window(0, 2)
    assert first == pytest.approx(24.0 * 20.0 / 36.0)
    assert yc.ahead(0, 2, 4) == pytest.approx((24.0 - first) * 4.0 / 16.0)
    # The window used less: the next one and its look-ahead get more
    yc.take(first - 3.0, 0.0)
    second = yc.window(2, 4)
    assert second == pytest.approx((24.0 - first + 3.0) * 4.0 / 16.0)
    assert yc.ahead(2, 4, 6) == pytest.approx(24.0 - first + 3.0 - second)
    # No look-ahead steps, or steps past the end of the year: no limit
    assert yc.ahead(4, 6, 6) is None
    assert yc.ahead(4, 6, 8) is None
    assert yc.ahead(2, 4, 9) == pytest.approx(yc.ahead(2, 4, 6))


def test_what_a_window_leaves_goes_to_the_next_ones_and_the_excess_is_not_taken_twice():
    yc = _year_cap(0.5, [[10.0]] * 4, [[10.0]] * 4)
    assert yc.window(0, 2) == pytest.approx(10.0)
    yc.take(4.0, 0.0)                      # used less than its 10 MWh
    assert yc.window(2, 4) == pytest.approx(16.0)
    # 3 MWh above the share that could not be curtailed: paid there, and
    # the year's count has them
    yc.take(19.0, 3.0)
    assert yc.left == pytest.approx(0.0)
    assert yc.used == pytest.approx(23.0) and yc.over == pytest.approx(3.0)


def test_a_cap_of_some_nodes_counts_their_demand_and_renewables():
    demand = [[10.0, 30.0]] * 2
    available = [[8.0, 0.0], [20.0, 0.0]]
    yc = _year_cap(0.5, demand, available, nodes=(0,))
    assert yc.demand == pytest.approx(20.0)
    assert yc.usable_from == pytest.approx([18.0, 10.0, 0.0])


# ---------------------------------------------------------------------------
# What the runner keeps of the plan
# ---------------------------------------------------------------------------

def _orchestrator(tmp_path, **sys_update):
    from esfex.runner import Orchestrator

    sysc = _make_system_config(num_nodes=1, coords=[(21.0, -80.0)])
    sysc = sysc.model_copy(update=sys_update)
    return Orchestrator(_make_esfex_config(sysc, simulation_mode="development"),
                        output_dir=tmp_path)


def test_plan_limits_of_a_perfect_foresight_master(tmp_path):
    orch = _orchestrator(tmp_path)
    orch._record_plan_limits(
        {"budget_investment": {1: 5.0, 2: 7.0, 3: 0.0},
         "re_demand_share_by_system": {"global": [0.2, 0.3, 0.35]}},
        [2030, 2031, 2032], anchors={"global": 0.12})
    assert orch._plan_budget_investment == {2030: 5.0, 2031: 7.0, 2032: 0.0}
    assert orch._plan_re_share == {"global": {2029: 0.12, 2030: 0.2, 2031: 0.3, 2032: 0.35}}


def test_plan_limits_of_myopic_masters_add_up(tmp_path):
    """The master of the third year pays works in the two years before:
    their capital joins what those years' own masters paid."""
    orch = _orchestrator(tmp_path)
    years = [2030, 2031, 2032]
    orch._record_plan_limits({}, years, anchors={"global": 0.1})
    orch._record_plan_limits({"budget_investment": {1: 4.0},
                              "re_demand_share_by_system": {"global": [0.2]}}, years, first=0)
    orch._record_plan_limits({"budget_investment": {1: 1.0, 0: 2.0},
                              "re_demand_share_by_system": {"global": [0.3]}}, years, first=1)
    orch._record_plan_limits({"budget_investment": {1: 0.0, 0: 3.0, -1: 3.0, -2: 9.0},
                              "re_demand_share_by_system": {"global": [0.4]}}, years, first=2)
    # -2 is the year before the run's first: no dispatch year
    assert orch._plan_budget_investment == {2030: 9.0, 2031: 4.0, 2032: 0.0}
    assert orch._plan_re_share["global"] == {2029: 0.1, 2030: 0.2, 2031: 0.3, 2032: 0.4}


def test_operating_budget_of_a_dispatch_year(tmp_path):
    kw = dict(max_annual_investment=10e6, budget_scope="total",
              penalties=PenaltiesConfig(investment_budget_violation=25.0))
    orch = _orchestrator(tmp_path, **kw)
    orch._plan_budget_investment = {2030: 4e6, 2031: 12e6}
    assert orch._dispatch_operating_budget(2030) == (6e6, 25.0, "max_annual_investment")
    # The plan itself went over the budget: nothing is left to operate on
    assert orch._dispatch_operating_budget(2031) == (0.0, 25.0, "max_annual_investment")
    # A year the plan has no budget row for
    assert orch._dispatch_operating_budget(2032) is None

    # A budget of the investment alone says nothing of the operation
    inv = _orchestrator(tmp_path, max_annual_investment=10e6, budget_scope="investment")
    inv._plan_budget_investment = {2030: 4e6}
    assert inv._dispatch_operating_budget(2030) is None
    # No budget
    free = _orchestrator(tmp_path, max_annual_investment=None, budget_scope="total")
    free._plan_budget_investment = {2030: 4e6}
    assert free._dispatch_operating_budget(2030) is None
    # The dispatch's own budget rules where the user sets it
    own = _orchestrator(tmp_path, max_annual_operating_cost=3e6, **kw)
    own._plan_budget_investment = {2030: 4e6}
    assert own._dispatch_operating_budget(2030) == (3e6, None, "max_annual_operating_cost")


def test_growth_cap_is_measured_from_the_dispatch_of_the_year_before(tmp_path):
    orch = _orchestrator(tmp_path, max_annual_increment=0.10)
    systems = [(orch.system_name, [0])]
    assert orch._dispatch_re_caps(2030, systems) == []          # no plan
    orch._plan_re_share = {"global": {2029: 0.12, 2030: 0.22, 2031: 0.32}}
    # The first year: from the initial share, the master's own anchor
    (cap,) = orch._dispatch_re_caps(2030, systems)
    assert (cap.anchor, cap.anchor_from) == (0.12, "plan")
    assert cap.share == pytest.approx(0.22) and cap.nodes == [0]
    # The dispatch of 2030 reached less than the plan: 2031 starts there
    orch._dispatch_re_share = {2030: {orch.system_name: 0.15}}
    (cap,) = orch._dispatch_re_caps(2031, systems)
    assert (cap.anchor, cap.anchor_from) == (0.15, "dispatch")
    assert cap.share == pytest.approx(0.25)
    # 2031 was not dispatched: 2032 starts from the plan's 2031
    (cap,) = orch._dispatch_re_caps(2032, systems)
    assert (cap.anchor, cap.anchor_from) == (0.32, "plan")
    # Nothing to measure it from
    assert orch._dispatch_re_caps(2034, systems) == []


def test_no_growth_cap_without_an_increment_or_a_master(tmp_path):
    off = _orchestrator(tmp_path, max_annual_increment=1.0)
    off._plan_re_share = {"global": {2029: 0.12}}
    assert off._dispatch_re_caps(2030, [(off.system_name, [0])]) == []
    ops = _orchestrator(tmp_path, max_annual_increment=0.10)
    ops._plan_re_share = {"global": {2029: 0.12}}
    ops.config = ops.config.model_copy(update={"simulation_mode": "economic_dispatch"})
    assert ops._dispatch_re_caps(2030, [(ops.system_name, [0])]) == []


def test_checkpoint_carries_the_plan_limits(tmp_path):
    from esfex.io.checkpoint import decode, encode

    orch = _orchestrator(tmp_path)
    orch._master_plan = ({}, {}, {}, {})
    orch._plan_budget_investment = {2030: 4e6}
    orch._plan_re_share = {"global": {2029: 0.12, 2030: 0.2}}
    orch._dispatch_re_share = {2030: {"TestSystem": 0.18}}
    state = decode(encode(orch._dispatch_checkpoint_state()))
    back = _orchestrator(tmp_path)
    back._restore_master_plan(state)
    assert back._plan_budget_investment == {2030: 4e6}
    assert back._plan_re_share == {"global": {2029: 0.12, 2030: 0.2}}
    assert state["dispatch_re_share"] == {2030: {"TestSystem": 0.18}}


# ---------------------------------------------------------------------------
# Runs: a master and the dispatch of its years
# ---------------------------------------------------------------------------

NO_OTHER_COST = dict(degradation_rate=[0.0], maintenance_cost=[0.0], fixed_cost=[0.0],
                     start_up_cost=[0.0])


def _run(tmp_path, tag, *, years=1, generators=None, outages=(), planning_mode="perfect_foresight",
         solar_max=50.0, **sys_update):
    """A development run of one node with 60 MW of load, diesel at
    200 $/MWh and up to 50 MW of solar to build at 20 000 $/MW; fuel is the
    only operating cost."""
    from esfex.runner import Orchestrator

    demand = tmp_path / f"demand_{tag}.csv"
    np.savetxt(demand, np.full(8760 * years, LOAD))
    diesel = _make_generator("Diesel", "Non-renewable", "Diesel", [100.0],
                             fuel_cost=[DIESEL], min_power=[0.0], **NO_OTHER_COST)
    solar = _make_technology("solar_new", "Sun", 1, tech_type="Renewable",
                             invest_cost=20000.0, invest_max_power=solar_max)
    solar = solar.model_copy(update={"maintenance_cost": [0.0], "fixed_cost": [0.0],
                                     "degradation_rate": [0.0]})
    sysc = _make_system_config(num_nodes=1, coords=[(21.0, -80.0)],
                               generators={"diesel": diesel, **(generators or {})},
                               technologies={"solar_new": solar})
    update = {"demand_path": str(demand), "outage_schedule": list(outages),
              "penalties": PenaltiesConfig(loss_of_load=VOLL), **sys_update}
    sysc = sysc.model_copy(update=update)
    cfg = _make_esfex_config(
        sysc, simulation_mode="development",
        temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720, overlap_hours=0),
        master_problem=MasterProblemConfig(planning_mode=planning_mode))
    out = tmp_path / tag
    orch = Orchestrator(cfg, output_dir=out)
    return orch.run(years=years), out, orch


BUDGET = dict(max_annual_investment=10e6, budget_scope="total", max_annual_increment=1.0,
              target_re_penetration=0.0)
BUILT = 50.0 * 20000.0                   # the 50 MW of solar: 1 M$
FUEL = (LOAD - 50.0) * 8760 * DIESEL     # diesel for the other 10 MW: 17.52 M$


@pytest.mark.julia
def test_dispatch_operates_on_what_the_plan_leaves_of_the_budget(tmp_path, caplog):
    """A 10 M$ budget for investment and operation: the plan pays 1 M$ of
    solar, so the dispatch has 9 M$ for a year that needs 17.52 M$ of diesel.
    At the master's 10 $ per $ over the budget a MWh of diesel costs 2200 $,
    less than the load shed: the load is served and the excess reported."""
    with caplog.at_level(logging.INFO):
        (res,), out, orch = _run(tmp_path, "soft", **BUDGET)
    assert res.investments["tech_investment_power_0_0"] == pytest.approx(50.0, abs=1e-3)
    assert orch._plan_budget_investment == pytest.approx({res.year: BUILT}, rel=1e-6)
    assert res.operating_budget == pytest.approx(10e6 - BUILT, rel=1e-6)
    cb = res.cost_breakdown
    assert res.load_shed == pytest.approx(0.0, abs=1e-3)
    assert cb["fuel_cost"] == pytest.approx(FUEL, rel=1e-6)
    assert cb["operating_budget_excess"] == pytest.approx(FUEL - (10e6 - BUILT), rel=1e-6)
    assert cb["operating_budget_penalty"] == pytest.approx(
        10.0 * cb["operating_budget_excess"], rel=1e-9)
    log = "\n".join(r.getMessage() for r in caplog.records)
    assert "operating budget of the dispatch 9.0 M$" in log
    assert "above what the plan's investment left of max_annual_investment (9.000 M$)" in log
    with h5py.File(next(out.glob("*.h5")), "r") as f:
        attrs = f[f"detailed_results/year_{res.year}_threshold_0"].attrs
        assert attrs["operating_budget"] == pytest.approx(10e6 - BUILT, rel=1e-6)


@pytest.mark.julia
def test_a_dear_excess_turns_into_unserved_energy_as_in_the_plan(tmp_path):
    """At 100 $ per $ over the budget a MWh of diesel above it costs
    20 200 $, more than the load shed at 10 000 $: the dispatch burns the
    9 M$ of diesel the plan left and sheds the rest."""
    (res,), _, _ = _run(tmp_path, "hard", **BUDGET, penalties=PenaltiesConfig(
        loss_of_load=VOLL, investment_budget_violation=100.0))
    cb = res.cost_breakdown
    assert res.operating_budget == pytest.approx(10e6 - BUILT, rel=1e-6)
    assert cb["fuel_cost"] == pytest.approx(10e6 - BUILT, rel=1e-6)
    assert cb["operating_budget_excess"] == pytest.approx(0.0, abs=1.0)
    assert res.load_shed == pytest.approx((FUEL - (10e6 - BUILT)) / DIESEL, rel=1e-6)


@pytest.mark.julia
def test_the_dispatch_budget_of_the_user_rules(tmp_path):
    (res,), _, _ = _run(tmp_path, "own", **BUDGET, max_annual_operating_cost=5e6)
    assert res.operating_budget == 5e6
    assert res.cost_breakdown["fuel_cost"] == pytest.approx(5e6, rel=1e-6)
    assert res.cost_breakdown["operating_budget_excess"] == pytest.approx(0.0, abs=1.0)


@pytest.mark.julia
def test_a_budget_of_the_investment_alone_stays_out_of_the_dispatch(tmp_path):
    (res,), out, _ = _run(tmp_path, "inv", **{**BUDGET, "budget_scope": "investment"})
    assert res.operating_budget is None
    assert res.cost_breakdown["fuel_cost"] == pytest.approx(FUEL, rel=1e-6)
    assert res.cost_breakdown.get("operating_budget_penalty", 0.0) == 0.0
    assert res.re_growth_cap is None
    with h5py.File(next(out.glob("*.h5")), "r") as f:
        attrs = f[f"detailed_results/year_{res.year}_threshold_0"].attrs
        assert "operating_budget" not in attrs and "re_growth_cap" not in attrs


def _existing_solar():
    return _make_generator("Solar", "Renewable", "Sun", [30.0], fuel_cost=[0.0],
                           min_power=[0.0], **NO_OTHER_COST)


# 30 MW of solar that is 80 % out of service during the first year
FIRST_YEAR_OUT = [OutageWindow(element_type="generator", element_id="solar",
                               start_hour=0, end_hour=8760, availability=0.2)]


@pytest.mark.julia
@pytest.mark.parametrize("planning_mode", ["perfect_foresight", "myopic"])
def test_dispatch_holds_the_growth_cap_of_the_renewable_share(tmp_path, planning_mode, caplog):
    """30 MW of solar for a load of 60 MW, 80 % of it out during the first
    year: 10 % of the demand then, 50 % from the second year on, and 3 MW
    more that the master builds. With at most 10 points more a year the
    first year may reach 20 % and reaches the 15 % it has; the second starts
    from those 15 %, not from the plan's 20 %, and the dispatch uses 25 % and
    then 35 %, curtailing the rest. It used 55 % from the second year on."""
    with caplog.at_level(logging.INFO):
        results, out, orch = _run(
            tmp_path, f"cap_{planning_mode}", years=3, planning_mode=planning_mode,
            generators={"solar": _existing_solar()}, outages=FIRST_YEAR_OUT, solar_max=3.0,
            max_annual_increment=0.10, min_annual_increment=0.0, target_re_penetration=1.0)
    first = results[0].year
    reached = [0.15, 0.25, 0.35]
    for k, res in enumerate(results):
        (cap,) = res.re_growth_cap.values()
        assert cap["anchor"] == pytest.approx(([0.10] + reached)[k], abs=1e-4)
        assert cap["cap"] == pytest.approx(cap["anchor"] + 0.10)
        assert cap["share"] == pytest.approx(reached[k], abs=1e-4)
        assert cap["over"] == pytest.approx(0.0, abs=1e-6)
        assert res.load_shed == pytest.approx(0.0, abs=1e-3)
        cb = res.cost_breakdown
        assert cb["re_growth_cap_cost"] == pytest.approx(0.0, abs=1e-6)
        # The year's RE target is not above the cap: no shortfall is paid
        assert cb["fre_penetration_cost"] == pytest.approx(0.0, abs=1e-3)
        assert res.master_re_target <= cap["cap"] + 1e-9
    assert orch._dispatch_re_share == {
        first + k: {orch.system_name: pytest.approx(s, abs=1e-4)}
        for k, s in enumerate(reached)}
    log = "\n".join(r.getMessage() for r in caplog.records)
    assert (f"Year {first + 1} RE growth cap: renewable generation at most 25.0% of demand "
            "(15.0% the year before, in the dispatch, + 10.0%); the dispatch reached 25.0%") in log
    # The plan's path asks 30 % of the second year: the dispatch is asked
    # the 25 % its cap allows
    assert (f"Year {first + 1} RE target capped: 30.0% → 25.0% "
            "(growth cap of the renewable share, max_annual_increment)") in log
    with h5py.File(next(out.glob("*.h5")), "r") as f:
        attrs = f[f"detailed_results/year_{first + 2}_threshold_0"].attrs
        assert list(attrs["re_growth_cap_systems"]) == [orch.system_name.encode()] or \
            list(attrs["re_growth_cap_systems"]) == [orch.system_name]
        assert attrs["re_growth_cap"] == pytest.approx([0.35], abs=1e-4)
        assert attrs["re_growth_cap_anchor"] == pytest.approx([0.25], abs=1e-4)
        assert attrs["re_demand_share"] == pytest.approx([0.35], abs=1e-4)
        assert attrs["re_growth_cap_over"] == pytest.approx([0.0], abs=1e-6)


@pytest.mark.julia
def test_each_system_holds_its_own_growth_cap(tmp_path):
    """Two systems of one node and 100 MW of load each, in one run: A has
    40 MW of PV, half of it out during the first year, B has 80 MW. A's
    second year is held at the 20 % of its first plus 10 points, though it
    has 40 %; B, under its own cap of 90 %, uses its 80 %. The windows look
    10 days ahead."""
    from test_multi_system_re_target import _system

    from esfex.config.schema import MetaNetworkConfig

    a = _system("A", 40.0, tmp_path).model_copy(update={"outage_schedule": [OutageWindow(
        element_type="generator", element_id="pv", start_hour=0, end_hour=8760,
        availability=0.5)]})
    b = _system("B", 80.0, tmp_path)
    for name in ("A", "B"):
        np.savetxt(tmp_path / f"{name}.csv", np.full(2 * 8760, 100.0))
    cfg = _make_esfex_config(
        a, systems={"A": a, "B": b}, meta_network=MetaNetworkConfig(systems=["A", "B"]),
        simulation_mode="development",
        temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720,
                                overlap_hours=240),
        master_problem=MasterProblemConfig())
    from esfex.runner import Orchestrator
    first, second = Orchestrator(cfg, output_dir=tmp_path / "out").run(years=2)
    assert first.re_growth_cap["A"] == pytest.approx(
        {"cap": 0.30, "anchor": 0.20, "share": 0.20, "over": 0.0}, abs=1e-4)
    assert second.re_growth_cap["A"] == pytest.approx(
        {"cap": 0.30, "anchor": 0.20, "share": 0.30, "over": 0.0}, abs=1e-4)
    for res in (first, second):
        assert res.re_growth_cap["B"] == pytest.approx(
            {"cap": 0.90, "anchor": 0.80, "share": 0.80, "over": 0.0}, abs=1e-4)
        assert res.load_shed == pytest.approx(0.0, abs=1e-3)
        assert res.cost_breakdown.get("re_growth_cap_cost", 0.0) == pytest.approx(0.0, abs=1e-6)
    # A's target of the second year is the 30 % its cap allows, B's the
    # 80 % it can deliver
    assert second.master_re_target_by_system == pytest.approx({"A": 0.30, "B": 0.80}, abs=1e-4)
    assert second.re_penetration == pytest.approx(0.55, abs=1e-4)
    assert second.cost_breakdown.get("fre_penetration_cost", 0.0) == pytest.approx(0.0, abs=1e-2)


@pytest.mark.julia
def test_no_growth_cap_leaves_the_dispatch_alone(tmp_path):
    results, _, _ = _run(
        tmp_path, "nocap", years=2, generators={"solar": _existing_solar()},
        outages=FIRST_YEAR_OUT, max_annual_increment=1.0, min_annual_increment=0.0,
        target_re_penetration=0.0)
    assert all(r.re_growth_cap is None for r in results)
    # The second year uses its 30 MW, and what the master built
    assert results[1].re_penetration >= 0.5 - 1e-6
