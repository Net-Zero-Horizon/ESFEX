"""Benders through the runner plans like the monolithic master.

The runner's debug LP export raised for Benders (no single model), a one-node
one-step day broke the subproblem's curtailment expression, and the
subproblems capped renewable output at the master's RE ratio, so with a 0 %
target no renewable could be used and none was built.

The Benders master has neither TSAM periods, user investment constraints nor
the years' operating cost (``budget_scope: total``); with any of them, the
runner solves the monolithic master instead (Benders used to drop the user
constraints silently).

``master_problem.benders_processes`` is the number of processes that solve the
day subproblems (0, the default: as many as CPU threads). The tests here ask
for one, except the one that deals the days out between two.
"""

import logging
import sys

import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_runner import _make_esfex_config, _make_generator  # noqa: E402
from test_zones import _make_system_config, _make_technology  # noqa: E402

from esfex.config.schema import (  # noqa: E402
    ConstraintTerm, CustomConstraintConfig, MasterProblemConfig, PenaltiesConfig, TemporalConfig,
)

FALLBACK = "Benders decomposition does not support"


def _solar_built(tmp_path, method, *, cap=None, use_tsam=False, max_inc=1.0, years=1,
                 planning_mode="perfect_foresight", processes=1, **sys_update):
    """MW of solar built in the first year, or in each year when ``years`` > 1."""
    from esfex.runner import Orchestrator

    demand = tmp_path / f"demand_{method}.csv"
    np.savetxt(demand, np.full(8760 * years, 60.0))
    diesel = _make_generator("Diesel", "Non-renewable", "Diesel", [100.0], degradation_rate=[0.0],
                             fuel_cost=[200.0], min_power=[0.0])
    solar = _make_technology("solar_new", "Sun", 1, tech_type="Renewable",
                             invest_cost=20000.0, invest_max_power=50.0)
    sysc = _make_system_config(num_nodes=1, coords=[(21.0, -80.0)],
                               generators={"diesel": diesel}, technologies={"solar_new": solar})
    # max_inc: the RE growth cap (1.0 = off; the default 0.10 caps solar
    # at 10 % of the load in year 1)
    update = {"demand_path": str(demand), "penalties": PenaltiesConfig(loss_of_load=10000.0),
              "max_annual_increment": max_inc, **sys_update}
    if cap is not None:
        # At most `cap` MW of solar may be built
        update["custom_constraints"] = [CustomConstraintConfig(
            name="solar_cap", target="investment", sense="<=", rhs=cap,
            terms=[ConstraintTerm(variable="tech_investment",
                                  index=["all", "solar_new", "all"])])]
    sysc = sysc.model_copy(update=update)
    cfg = _make_esfex_config(
        sysc, simulation_mode="development",
        temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720, overlap_hours=0),
        master_problem=MasterProblemConfig(solver_method=method, use_tsam=use_tsam,
                                           tsam_num_periods=2, planning_mode=planning_mode,
                                           benders_processes=processes))
    tag = (f"{method}_{cap}_{use_tsam}_{max_inc}_{years}_{planning_mode}_{processes}_"
           f"{'_'.join(map(str, sys_update.values()))}")
    results = Orchestrator(cfg, output_dir=tmp_path / tag).run(years=years)
    built = [r.investments.get("tech_investment_power_0_0", 0.0) for r in results]
    return built[0] if years == 1 else built


@pytest.mark.julia
def test_benders_builds_what_the_monolithic_master_builds(tmp_path, caplog):
    mono = _solar_built(tmp_path, "monolithic")
    assert mono == pytest.approx(50.0, abs=1e-3)
    with caplog.at_level(logging.WARNING):
        assert _solar_built(tmp_path, "benders") == pytest.approx(mono, abs=0.5)
    assert not any(FALLBACK in r.getMessage() for r in caplog.records)


@pytest.mark.julia
def test_benders_days_in_two_processes_build_the_same(tmp_path, caplog):
    """``benders_processes: 2``: the run starts two worker processes, which
    share the days out and answer every plan, and builds what the monolithic
    master builds."""
    mono = _solar_built(tmp_path, "monolithic", max_inc=0.10)
    with caplog.at_level(logging.INFO):
        built = _solar_built(tmp_path, "benders", max_inc=0.10, processes=2)
    assert built == pytest.approx(mono, abs=0.05)
    log = "\n".join(r.getMessage() for r in caplog.records)
    assert "processes=2" in log
    assert "day subproblem(s) in 2 processes, ready in" in log


def test_benders_processes_default_to_automatic():
    assert MasterProblemConfig().benders_processes == 0
    assert MasterProblemConfig(benders_processes=6).benders_processes == 6
    with pytest.raises(ValueError):
        MasterProblemConfig(benders_processes=-1)


@pytest.mark.julia
def test_benders_holds_the_re_growth_cap_like_the_monolithic_master(tmp_path):
    """No renewables to start with and at most +10 points a year: both
    masters build 6 MW of solar (10 % of the 60 MW load), not 50 MW."""
    mono = _solar_built(tmp_path, "monolithic", max_inc=0.10)
    assert mono == pytest.approx(6.0, abs=1e-3)
    assert _solar_built(tmp_path, "benders", max_inc=0.10) == pytest.approx(mono, abs=0.05)


@pytest.mark.julia
def test_myopic_benders_measures_the_growth_cap_from_the_year_before(tmp_path):
    """Year by year, each master's cap starts from the renewable share of
    demand the year before reached. A Benders master reported 0 for its last
    year, the only one of a myopic master: every year's cap was then 10 % of
    the load, and after the 6 MW of the first year it built 0.03 MW a year
    (the monolithic master 6.03 and 6.06 MW)."""
    kw = dict(max_inc=0.10, years=3, planning_mode="myopic")
    mono = _solar_built(tmp_path, "monolithic", **kw)
    # About 6 MW a year: 10 % of the 60 MW load more each year
    assert all(5.9 < mw < 6.2 for mw in mono)
    assert _solar_built(tmp_path, "benders", **kw) == pytest.approx(mono, abs=0.05)


@pytest.mark.julia
def test_benders_keeps_user_investment_constraints(tmp_path, caplog):
    """With a user investment constraint, Benders hands over to the
    monolithic master, which applies it (Benders ignored it and built the
    full 50 MW)."""
    with caplog.at_level(logging.WARNING):
        built = _solar_built(tmp_path, "benders", cap=20.0)
    assert built == pytest.approx(20.0, abs=1e-3)
    assert any(FALLBACK in r.getMessage() and "custom_constraints" in r.getMessage()
               for r in caplog.records)


@pytest.mark.julia
def test_benders_with_tsam_solves_the_monolithic_master(tmp_path, caplog):
    mono = _solar_built(tmp_path, "monolithic", use_tsam=True)
    with caplog.at_level(logging.WARNING):
        assert _solar_built(tmp_path, "benders", use_tsam=True) == pytest.approx(mono, abs=1e-6)
    assert any(FALLBACK in r.getMessage() and "use_tsam" in r.getMessage()
               for r in caplog.records)


@pytest.mark.julia
def test_benders_with_total_budget_solves_the_monolithic_master(tmp_path, caplog):
    """budget_scope total puts the year's operating cost in the budget row,
    which the Benders master does not have: the monolithic master is solved
    (and plans as it does without Benders)."""
    mono = _solar_built(tmp_path, "monolithic", budget_scope="total")
    with caplog.at_level(logging.WARNING):
        assert _solar_built(tmp_path, "benders", budget_scope="total") == \
            pytest.approx(mono, abs=1e-6)
    assert any(FALLBACK in r.getMessage() and "budget_scope" in r.getMessage()
               for r in caplog.records)
