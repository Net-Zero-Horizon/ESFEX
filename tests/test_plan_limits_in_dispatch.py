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
from esfex.runner import RECap, YearRECap, YearStock, window_share  # noqa: E402

LOAD = 60.0        # MW
DIESEL = 200.0     # $/MWh
VOLL = 10000.0     # $/MWh
YEAR_MWH = LOAD * 8760


# ---------------------------------------------------------------------------
# A year's allowance among its windows
# ---------------------------------------------------------------------------

def test_window_share():
    assert window_share(100.0, 5.0, 10.0) == pytest.approx(50.0)
    # The rest of the year holds none: all that is left; nothing left: none
    assert window_share(30.0, 0.0, 0.0) == pytest.approx(30.0)
    assert window_share(-5.0, 4.0, 8.0) == 0.0


def _year_cap(share, demand, nodes=(0,), step_hours=1.0):
    cap = RECap("s", list(nodes), share, share - 0.1, "dispatch")
    return YearRECap.of(cap, np.asarray(demand, float), step_hours)


def test_year_cap_is_a_share_of_the_demand():
    # 4 steps of 2 h, 10 MW of load: 80 MWh, of which 40 % may be renewable
    yc = _year_cap(0.4, [[10.0]] * 4, step_hours=2.0)
    assert yc.demand == pytest.approx(80.0)
    assert yc.allowance == pytest.approx(32.0) and yc.left == pytest.approx(32.0)
    # No schedule yet: nothing is kept for later steps
    assert yc.reserved_from == pytest.approx([0.0] * 5)


def test_a_cap_of_some_nodes_counts_their_demand():
    yc = _year_cap(0.5, [[10.0, 30.0]] * 2, nodes=(0,))
    assert yc.demand == pytest.approx(20.0)
    assert yc.allowance == pytest.approx(10.0)


def test_a_window_ends_with_what_the_schedule_keeps_for_the_rest_of_the_year():
    """Six steps of 10 MW and a cap of 24 MWh. The year's schedule, on
    steps as long as two of the dispatch, uses 12, 2 and 8 MWh: 2 MWh of
    the cap are not in it."""
    yc = _year_cap(0.4, [[10.0]] * 6)
    yc.follow([12.0, 2.0, 8.0], 2)
    assert yc.reserved_from == pytest.approx([22.0, 16.0, 10.0, 9.0, 8.0, 4.0, 0.0])
    # A window of the first two steps: the 12 MWh the schedule has there
    # and the 2 MWh it leaves unused
    assert yc.window(2) == pytest.approx(14.0)
    # Looking two steps ahead, those steps' 2 MWh too; an end inside a step
    # of the schedule takes its energy in proportion
    assert yc.window(4) == pytest.approx(16.0)
    assert yc.window(3) == pytest.approx(15.0)
    # The first two steps used 13 MWh: the next window, which looks to the
    # end of the fourth step, has what is left less the last step's 8 MWh
    yc.take(13.0, 0.0)
    assert yc.window(4) == pytest.approx(3.0)
    # The last window, and an end past the year's: all that is left
    assert yc.window(6) == pytest.approx(11.0)
    assert yc.window(9) == pytest.approx(11.0)


def test_a_cap_out_of_the_years_reach_limits_no_window():
    """Days of sun with storage use far more renewable energy than the load
    takes at the hours of sun. Steps of 12 h, 60 MW of load: a sunny day
    uses 1,440 MWh (720 at once, 720 through storage), a dull one 360 MWh,
    62.5 % of the demand over the four days; the cap allows 70 %. The
    year's schedule has those days, and every window, a day that looks a
    day ahead, may use all it can."""
    yc = _year_cap(0.7, [[60.0]] * 8, step_hours=12.0)
    use = [1440.0, 360.0, 1440.0, 360.0]
    yc.follow(use, 2)
    for day, energy in enumerate(use):
        ahead = use[day + 1] if day + 1 < len(use) else 0.0
        assert yc.window(min(2 * day + 4, 8)) >= energy + ahead - 1e-9
        yc.take(energy, 0.0)
    assert yc.reached == pytest.approx(0.625)
    # In proportion to the lower of the available power and the load, step
    # by step (720 MWh on a sunny day, 360 on a dull one), the first day
    # got 4,032 x 720 / 2,160 = 1,344 MWh of the 1,440 MWh it uses


def test_what_a_window_leaves_goes_to_the_next_ones_and_the_excess_is_not_taken_twice():
    yc = _year_cap(0.5, [[10.0]] * 4)              # 20 MWh
    yc.follow([4.0, 16.0], 2)
    assert yc.window(2) == pytest.approx(4.0)
    yc.take(1.0, 0.0)                              # used less than its 4 MWh
    assert yc.window(4) == pytest.approx(19.0)
    # 3 MWh above it that could not be curtailed: paid there, and the
    # year's count has them
    yc.take(22.0, 3.0)
    assert yc.left == pytest.approx(0.0)
    assert yc.used == pytest.approx(23.0) and yc.over == pytest.approx(3.0)
    assert yc.window(4) == 0.0


def test_without_a_schedule_the_windows_take_the_allowance_in_their_order():
    yc = _year_cap(0.5, [[10.0]] * 4)              # 20 MWh
    assert yc.window(2) == pytest.approx(20.0)
    yc.take(15.0, 0.0)
    assert yc.window(4) == pytest.approx(5.0)
    yc.take(7.0, 0.0)
    assert yc.window(4) == 0.0                     # never negative


def test_a_schedule_of_another_length_is_filled_or_cut():
    yc = _year_cap(0.5, [[10.0]] * 5)
    yc.follow([6.0, 6.0], 2)                       # four of the five steps
    assert yc.reserved_from == pytest.approx([12.0, 9.0, 6.0, 3.0, 0.0, 0.0])
    yc.follow([6.0, 6.0, 6.0], 2)                  # a step more than the year
    assert yc.reserved_from == pytest.approx([15.0, 12.0, 9.0, 6.0, 3.0, 0.0])


def test_a_years_budget_goes_where_its_schedule_spends_it():
    """A year of four steps and 100 $. Its schedule spends 10, 50, 0 and
    30 $: 10 $ are not in it."""
    budget = YearStock.over_steps(100.0, 4)
    assert budget.window(2) == pytest.approx(100.0)    # no schedule: all of it
    budget.follow([10.0, 50.0, 0.0, 30.0], 1)
    assert budget.reserved_from == pytest.approx([90.0, 80.0, 30.0, 30.0, 0.0])
    # The first step: its 10 $ and the 10 $ the schedule leaves unspent
    assert budget.window(1) == pytest.approx(20.0)
    budget.take(12.0)
    assert budget.window(2) == pytest.approx(58.0)
    # 5 $ above that, paid as excess: the steps after it keep their money
    budget.take(63.0, 5.0)
    assert budget.left == pytest.approx(30.0)
    assert budget.window(3) == 0.0 and budget.window(4) == pytest.approx(30.0)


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


HALF_YEAR = 182 * 24                     # hours the unit that costs nothing is out


def _half_a_year_on_diesel(tmp_path, tag, **sys_update):
    """The year of ``_run`` with the 50 MW of solar built and 60 MW that
    cost nothing, out of service during the first 182 days: the year burns
    diesel for 10 MW in them, 8.736 M$, and none afterwards. Windows of 30
    days."""
    free = _make_generator("Free", "Non-renewable", "Diesel", [60.0], fuel_cost=[0.0],
                           min_power=[0.0], **NO_OTHER_COST)
    return _run(tmp_path, tag, generators={"free": free}, outages=[OutageWindow(
        element_type="generator", element_id="free", start_hour=0, end_hour=HALF_YEAR,
        availability=0.0)], **BUDGET, **sys_update)


@pytest.mark.julia
def test_the_windows_take_the_budget_where_the_year_spends_it(tmp_path, caplog):
    """An operating budget of 9 M$ for a year that needs 8.736 M$ of diesel,
    all of it in its first half. The year's mid-term run spends it there,
    and each window may spend what the run does not spend after it: no load
    is shed. Shared by demand, a window of 30 days of the first half had
    0.74 M$ for 1.44 M$ of diesel."""
    with caplog.at_level(logging.WARNING):
        (res,), _, _ = _half_a_year_on_diesel(tmp_path, "sched", max_annual_operating_cost=9e6)
    assert not [r for r in caplog.records if "schedule" in r.getMessage().lower()]
    need = (LOAD - 50.0) * HALF_YEAR * DIESEL
    assert res.investments["tech_investment_power_0_0"] == pytest.approx(50.0, abs=1e-3)
    assert res.operating_budget == 9e6
    assert res.load_shed == pytest.approx(0.0, abs=1e-3)
    assert res.cost_breakdown["fuel_cost"] == pytest.approx(need, rel=1e-6)
    assert res.cost_breakdown["operating_budget_excess"] == pytest.approx(0.0, abs=1.0)


@pytest.mark.julia
def test_a_budget_below_the_years_need_is_spent_in_full(tmp_path):
    """The same year with 6 M$: all of it is spent on diesel and the rest
    of the first half's load is shed."""
    (res,), _, _ = _half_a_year_on_diesel(tmp_path, "tight", max_annual_operating_cost=6e6)
    need = (LOAD - 50.0) * HALF_YEAR * DIESEL
    assert res.cost_breakdown["fuel_cost"] == pytest.approx(6e6, rel=1e-6)
    assert res.cost_breakdown["operating_budget_excess"] == pytest.approx(0.0, abs=1.0)
    assert res.load_shed == pytest.approx((need - 6e6) / DIESEL, rel=1e-6)


@pytest.mark.julia
def test_without_the_years_schedule_the_windows_share_the_budget_by_demand(
        tmp_path, monkeypatch, caplog):
    """The mid-term run does not solve: each window gets what is left of
    the budget in proportion to its demand, the first half sheds load and
    the second leaves money unspent. The log says so."""
    from esfex.runner import Orchestrator

    monkeypatch.setattr(Orchestrator, "_mid_term_schedule", lambda self, **kw: None)
    with caplog.at_level(logging.WARNING):
        (res,), _, _ = _half_a_year_on_diesel(tmp_path, "split", max_annual_operating_cost=9e6)
    log = "\n".join(r.getMessage() for r in caplog.records)
    assert "the mid-term schedule did not solve" in log
    assert "The windows share the operating budget by their demand." in log
    need = (LOAD - 50.0) * HALF_YEAR * DIESEL
    assert res.cost_breakdown["fuel_cost"] < 0.8 * need
    assert res.load_shed == pytest.approx(
        (need - res.cost_breakdown["fuel_cost"]) / DIESEL, rel=1e-6)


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
            max_annual_increment=0.10, min_annual_increment=0.0,
            target_re_penetration_by_year={2025: 1.0, 2026: 1.0, 2027: 1.0})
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
    # The plan asks 30 % of the second year, what its increments reach: the
    # dispatch is asked the 25 % its cap allows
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


def _sun_and_storage_year(tmp_path, tag, **dispatch):
    """Eight days of 60 MW of load, hour by hour: 120 MW of solar with sun
    from 6 h to 18 h, in full on the even days and a quarter on the odd
    ones, a battery of 60 MW that holds a night's load, and diesel. Windows
    of a day that look a day ahead. A sunny day uses its 1,440 MWh of solar,
    half of them through the battery, a dull one its 360 MWh: 62.5 % of the
    demand."""
    import test_runner
    from test_zones import _make_battery

    from esfex.runner import SimulationState

    hours = 8 * 24
    new = dict(initial_age=[0, 0], degradation_rate=[0.0, 0.0])
    gens = {
        "solar": _make_generator("Solar", "Renewable", "Sun", [120.0, 0.0], **new,
                                 fuel_cost=[0.0, 0.0], start_up_cost=[0.0, 0.0]),
        "diesel": _make_generator("Diesel", "Non-renewable", "Diesel", [200.0, 0.0], **new,
                                  fuel_cost=[300.0, 300.0], start_up_cost=[0.0, 0.0]),
    }
    battery = _make_battery("Store", 2).model_copy(update=dict(
        rated_power=[60.0, 0.0], MaxChargePower=[60.0, 0.0], MaxDischargePower=[60.0, 0.0],
        capacity=[1440.0, 0.0], soc_initial=[0.0, 0.0], max_DoD=[1.0, 1.0],
        efficiency_charge=[1.0, 1.0], efficiency_discharge=[1.0, 1.0],
        maintenance_cost=[0.0, 0.0], **new))
    sysc = test_runner._make_system_config(generators=gens, batteries={"store": battery})
    orch = test_runner._create_orchestrator(config=_make_esfex_config(sysc),
                                            tmp_path=tmp_path / tag)
    t = orch.config.temporal
    t.use_rolling_horizon = True
    t.rolling_horizon_hours, t.overlap_hours = 48, 24
    orch.state = SimulationState(year=2025, base_year=2025, units_config={})
    orch._sector_shares = {}
    orch._total_hours = hours
    orch._rooftop_generation = None
    orch._ev_charging_profiles = None
    orch._v2g_availability_profiles = None
    orch._progress = None
    orch._bus_to_node = None
    sun = np.zeros((hours, 2))
    for day in range(8):
        sun[24 * day + 6:24 * day + 18, 0] = 1.0 if day % 2 == 0 else 0.25
    solar = next(k for k in orch.primary_system.generators if k.endswith("solar"))
    orch._availability_cache, orch._inflow_cache = {solar: sun}, {}
    orch._gen_names, orch._bat_names = [], []
    orch._num_nodes = 2
    demand = np.zeros((hours, 2))
    demand[:, 0] = LOAD
    return orch._run_operational_dispatch(
        year=2025, year_idx=0, num_years=1, demand=demand, hours=hours, num_nodes=2,
        units_config=orch._gather_units(), **dispatch)


@pytest.mark.julia
def test_a_cap_out_of_the_years_reach_leaves_the_dispatch_alone(tmp_path, caplog):
    """A cap of 70 % of the demand on a year whose renewables reach 62.5 %:
    the year is dispatched as without the cap. Shared among the windows by
    the lower of the available power and the load at each step, which
    leaves the storage out, the cap held each sunny day at 1,344 MWh of its
    1,440 MWh, and the year ended under a cap it could not reach."""
    demand = LOAD * 8 * 24
    free = _sun_and_storage_year(tmp_path, "free")
    with caplog.at_level(logging.WARNING):
        capped = _sun_and_storage_year(
            tmp_path, "capped", re_caps=[RECap("s", [0, 1], 0.70, 0.60, "plan")])
    assert not [r for r in caplog.records if "schedule" in r.getMessage().lower()]
    by_day = [np.asarray(r.gen_output).sum(axis=1).reshape(2, 8, 24).sum(axis=2)
              for r in (free, capped)]                 # unit × day
    # The case: the sunny days use more than the old share of the cap
    assert by_day[0][0, ::2] == pytest.approx([1440.0] * 4, rel=1e-6)
    assert by_day[0][0, 1::2] == pytest.approx([360.0] * 4, rel=1e-6)
    assert 0.70 * demand * 720.0 / (4 * 720.0 + 4 * 360.0) < 1440.0
    # The same days with the cap
    np.testing.assert_allclose(by_day[1], by_day[0], rtol=1e-6, atol=1e-4)
    assert capped.objective == pytest.approx(free.objective, rel=1e-9)
    assert capped.load_shed == pytest.approx(0.0, abs=1e-4)
    assert free.re_growth_cap is None
    assert capped.re_growth_cap == {"s": pytest.approx(
        {"cap": 0.70, "anchor": 0.60, "share": 0.625, "over": 0.0}, abs=1e-6)}
    assert capped.cost_breakdown.get("re_growth_cap_cost", 0.0) == pytest.approx(0.0, abs=1e-6)


@pytest.mark.julia
def test_a_cap_within_the_years_reach_is_used_in_full(tmp_path):
    """The same year under a cap of 50 % of the demand: its renewable
    generation is the cap's energy, no load is shed, and no day uses more
    than it has."""
    demand = LOAD * 8 * 24
    capped = _sun_and_storage_year(
        tmp_path, "half", re_caps=[RECap("s", [0, 1], 0.50, 0.40, "plan")])
    solar = np.asarray(capped.gen_output)[0].sum(axis=0).reshape(8, 24).sum(axis=1)
    assert solar.sum() == pytest.approx(0.50 * demand, rel=1e-6)
    assert (solar[::2] <= 1440.0 + 1e-4).all() and (solar[1::2] <= 360.0 + 1e-4).all()
    assert capped.load_shed == pytest.approx(0.0, abs=1e-4)
    assert capped.re_growth_cap == {"s": pytest.approx(
        {"cap": 0.50, "anchor": 0.40, "share": 0.50, "over": 0.0}, abs=1e-6)}
    assert capped.cost_breakdown.get("re_growth_cap_cost", 0.0) == pytest.approx(0.0, abs=1e-6)


@pytest.mark.julia
def test_no_growth_cap_leaves_the_dispatch_alone(tmp_path):
    results, _, _ = _run(
        tmp_path, "nocap", years=2, generators={"solar": _existing_solar()},
        outages=FIRST_YEAR_OUT, max_annual_increment=1.0, min_annual_increment=0.0,
        target_re_penetration=0.0)
    assert all(r.re_growth_cap is None for r in results)
    # The second year uses its 30 MW, and what the master built
    assert results[1].re_penetration >= 0.5 - 1e-6
