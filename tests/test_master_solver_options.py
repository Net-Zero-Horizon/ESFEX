"""``master_problem.solver_options`` override ``solver.options`` in the masters.

The masters used to share ``solver.options`` with the dispatch, so a setting
meant for the large master LP (barrier without crossover) also applied to
every small dispatch window.

A HiGHS monolithic master whose configuration sets no LP method is solved by
interior point on the augmented system, without crossover
(``HIGHS_MASTER_METHOD``). ESFEX chose that method, so a master it does not
decide is solved again with the simplex (``HIGHS_MASTER_FALLBACK``): the run
used to stop there. A Gurobi one is solved by barrier, without crossover
(``GUROBI_MASTER_METHOD``), and by Gurobi's own choice when barrier does not
decide it.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_runner import _make_generator, _make_node_config  # noqa: E402

from esfex.bridge.adapters import (  # noqa: E402
    GUROBI_MASTER_FALLBACK, GUROBI_MASTER_METHOD, HIGHS_MASTER_FALLBACK,
    HIGHS_MASTER_METHOD, MasterProblemAdapter, master_default_method,
    master_method_fallback, master_solver_options,
)
from esfex.bridge.julia_setup import get_julia  # noqa: E402
from esfex.config.schema import (  # noqa: E402
    ESFEXConfig, MasterProblemConfig, MetaNetworkConfig, SolverConfig, SystemConfig,
)


def _config(solver_options, master_options, solver="gurobi", **master) -> ESFEXConfig:
    system = SystemConfig(
        name="S", nodes=_make_node_config(1),
        generators={"gas": _make_generator("Gas", "Non-renewable", "Gas", [40.0],
                                           fuel_cost=[50.0])})
    return ESFEXConfig(
        meta_network=MetaNetworkConfig(systems=["S"]), systems={"S": system},
        solver=SolverConfig(name=solver, options=solver_options),
        master_problem=MasterProblemConfig(solver_options=master_options, **master))


def test_master_options_are_merged_over_the_solver_options():
    cfg = _config({"Method": 1, "Presolve": 2}, {"Crossover": 0, "Presolve": 0})
    assert master_solver_options(cfg) == {"Method": 1, "Presolve": 0, "Crossover": 0}
    # The dispatch keeps its own
    assert cfg.solver.options == {"Method": 1, "Presolve": 2}


def test_a_master_key_replaces_the_option_however_it_is_written():
    # The Studio saves Gurobi's method as ``Method: 2``; a YAML may say ``method``
    cfg = _config({"Method": 1}, {"method": "barrier"})
    assert master_solver_options(cfg) == {"method": "barrier"}


def test_no_master_options_keep_the_solver_options():
    assert master_solver_options(_config({"Method": 1, "Presolve": 2}, {})) == {
        "Method": 1, "Presolve": 2}
    assert master_solver_options(_config({"emphasis": 2}, {}, "cplex")) == {"emphasis": 2}


IPM = {"solver": "ipm", "hipo_system": "augmented", "run_crossover": "off"}


def test_a_highs_master_with_no_method_set_is_solved_by_interior_point():
    assert HIGHS_MASTER_METHOD == IPM
    assert master_solver_options(_config({}, {}, "highs")) == IPM
    assert master_solver_options(_config({"presolve": "on"}, {"random_seed": 7}, "highs")) == {
        "presolve": "on", "random_seed": 7, **IPM}
    # No solver section is HiGHS
    assert master_solver_options(None) == IPM
    # The dispatch keeps HiGHS's own choice
    cfg = _config({"presolve": "on"}, {}, "highs")
    master_solver_options(cfg)
    assert cfg.solver.options == {"presolve": "on"}


@pytest.mark.parametrize("solver_options, master_options", [
    ({"solver": "simplex"}, {}),
    ({}, {"solver": "simplex"}),
    ({"solver_method": "ipx"}, {}),          # the Studio's key
    ({}, {"solver_method": "pdlp"}),
    ({"solver": "ipm"}, {}),                 # with HiGHS's crossover, as written
    ({"solver": "choose"}, {"solver": "hipo", "run_crossover": "on"}),
])
def test_a_method_in_the_configuration_stands(solver_options, master_options):
    cfg = _config(solver_options, master_options, "highs")
    assert master_default_method(cfg) == {}
    expected = {k: v for k, v in solver_options.items() if v != "choose"} | master_options
    assert master_solver_options(cfg) == expected


def test_choose_sets_no_method():
    # What the Studio writes in every HiGHS project: HiGHS's defaults
    studio = {"presolve": "choose", "solver": "choose", "simplex_strategy": 0,
              "run_crossover": "on", "primal_feasibility_tolerance": 1e-7}
    assert master_solver_options(_config(studio, {}, "highs")) == {
        "presolve": "choose", "simplex_strategy": 0,
        "primal_feasibility_tolerance": 1e-7, **IPM}
    assert master_solver_options(_config({}, {"solver_method": "choose"}, "highs")) == IPM


def test_the_crossover_of_the_master_options_stands():
    # The method and its crossover come together; the master's own options
    # are merged over them
    cfg = _config({"run_crossover": "on"}, {"run_crossover": "choose"}, "highs")
    assert master_solver_options(cfg) == {**IPM, "run_crossover": "choose"}


@pytest.mark.parametrize("solver_options, master_options", [
    ({"hipo_system": "normaleq"}, {}),
    ({}, {"hipo_system": "choose"}),
    ({"hipo_system": "choose"}, {"hipo_system": "normaleq"}),
])
def test_a_newton_system_in_the_configuration_stands(solver_options, master_options):
    cfg = _config(solver_options, master_options, "highs")
    assert master_solver_options(cfg) == {**IPM, **solver_options, **master_options}


BARRIER = {"Method": 2, "Crossover": 0}
GUROBIS_CHOICE = {"Method": -1, "Crossover": -1}


def test_a_gurobi_master_with_no_method_set_is_solved_by_barrier():
    """It took Gurobi's own choice: its barrier shared the threads with the
    simplex, and its crossover could take many times what barrier takes."""
    assert (GUROBI_MASTER_METHOD, GUROBI_MASTER_FALLBACK) == (BARRIER, GUROBIS_CHOICE)
    assert master_solver_options(_config({}, {})) == BARRIER
    cfg = _config({"Presolve": 2}, {"NumericFocus": 1})
    assert master_solver_options(cfg) == {"Presolve": 2, "NumericFocus": 1, **BARRIER}
    assert cfg.solver.options == {"Presolve": 2}          # the dispatch
    # What the Studio writes in every Gurobi project sets no method
    studio = {"Method": -1, "Presolve": -1, "Crossover": -1, "BarConvTol": 1e-8}
    for options in (studio, {"method": "auto", "crossover": "auto", "Presolve": -1,
                             "BarConvTol": 1e-8}):
        cfg = _config(options, {})
        assert master_solver_options(cfg) == {"Presolve": -1, "BarConvTol": 1e-8, **BARRIER}
        assert master_method_fallback(cfg) == GUROBIS_CHOICE
    assert master_solver_options(_config({}, {"method": "auto"})) == BARRIER
    # The crossover of the master's own options stands
    assert master_solver_options(_config({}, {"crossover": "auto"})) == {
        "Method": 2, "crossover": "auto"}


@pytest.mark.parametrize("solver_options, master_options", [
    ({"Method": 1}, {}),
    ({"Method": 0}, {}),                     # the primal simplex, not "unset"
    ({"Method": 2, "Crossover": -1}, {}),    # barrier, with its crossover
    ({}, {"method": "concurrent"}),
    ({"Method": -1}, {"Method": 3}),
])
def test_a_gurobi_method_in_the_configuration_stands(solver_options, master_options):
    cfg = _config(solver_options, master_options)
    assert master_default_method(cfg) == master_method_fallback(cfg) == {}
    expected = {k: v for k, v in solver_options.items() if v != -1 or k != "Method"}
    assert master_solver_options(cfg) == expected | master_options


def test_benders_and_other_solvers_keep_their_own_method():
    benders = _config({"presolve": "on"}, {}, "highs", solver_method="benders")
    assert master_default_method(benders) == {}
    assert master_solver_options(benders) == {"presolve": "on"}
    benders = _config({"Method": -1}, {}, solver_method="benders")
    assert master_solver_options(benders) == {"Method": -1}
    for solver in ("cplex", "scip"):
        assert master_default_method(_config({}, {}, solver)) == {}
        assert master_solver_options(_config({}, {}, solver)) == {}


@pytest.mark.parametrize("solver", ["ipopt", "clarabel", "scs"])
def test_highs_solves_the_master_of_a_run_with_an_ac_solver(solver):
    """The master is a linear program whatever the dispatch is. It went to
    Ipopt, with Ipopt's options."""
    cfg = _config({"mu_strategy": "adaptive"}, {"random_seed": 7}, solver)
    assert master_solver_options(cfg) == {**IPM, "random_seed": 7}
    assert master_method_fallback(cfg) == {"solver": "simplex"}
    master = MasterProblemAdapter(config=cfg, years=[2025], base_year=2025,
                                  demand=np.full((24, 1), 30.0))
    assert master._solver.name == "highs"
    assert master._solver.threads == cfg.solver.threads
    assert cfg.solver.name == solver            # the dispatch keeps it


def test_the_simplex_follows_the_method_the_configuration_did_not_ask_for():
    assert HIGHS_MASTER_FALLBACK == {"solver": "simplex"}
    assert master_method_fallback(_config({}, {}, "highs")) == {"solver": "simplex"}
    assert master_method_fallback(None) == {"solver": "simplex"}
    # What the Studio writes in every HiGHS project sets no method
    studio = {"solver": "choose", "simplex_strategy": 0, "run_crossover": "on"}
    assert master_method_fallback(_config(studio, {}, "highs")) == {"solver": "simplex"}
    # A copy: changing it leaves the constant alone
    master_method_fallback(None)["solver"] = "pdlp"
    assert HIGHS_MASTER_FALLBACK == {"solver": "simplex"}


@pytest.mark.parametrize("solver_options, master_options", [
    ({"solver": "simplex"}, {}),
    ({}, {"solver_method": "ipm"}),          # the same method, asked for
    ({"solver_method": "ipx"}, {}),
    ({"solver": "choose"}, {"solver": "hipo", "run_crossover": "on"}),
])
def test_a_method_of_the_configuration_is_not_followed_by_another(solver_options,
                                                                  master_options):
    assert master_method_fallback(_config(solver_options, master_options, "highs")) == {}


def test_benders_and_other_solvers_have_no_fallback():
    for solver in ("highs", "gurobi"):
        assert master_method_fallback(_config({}, {}, solver, solver_method="benders")) == {}
    for solver in ("cplex", "scip"):
        assert master_method_fallback(_config({}, {}, solver)) == {}


def _benders_adapter(cfg) -> MasterProblemAdapter:
    return MasterProblemAdapter(config=cfg, years=[2025], base_year=2025,
                                demand=np.full((24, 1), 30.0), solver_method="benders")


def test_a_benders_run_that_solves_the_monolithic_master_takes_its_method(caplog):
    """A run that asks for Benders and uses something Benders does not model
    solves the monolithic master. It did so without the monolithic master's
    method and without the simplex after it, because both were decided from
    the configuration's ``solver_method``."""
    cfg = _config({"presolve": "on"}, {}, "highs", solver_method="benders")
    master = _benders_adapter(cfg)
    assert master._solver_options == {"presolve": "on"}
    with caplog.at_level(logging.WARNING):
        master.solve_monolithic_instead(["TSAM periods (use_tsam)"])
    assert master.solver_method == "monolithic"
    assert master._solver_options == {"presolve": "on", **IPM}
    assert master_method_fallback(cfg, master.solver_method) == {"solver": "simplex"}
    assert any("does not support TSAM periods (use_tsam)" in r.getMessage()
               for r in caplog.records)


def test_nothing_unsupported_leaves_benders(caplog):
    master = _benders_adapter(_config({}, {}, "highs", solver_method="benders"))
    with caplog.at_level(logging.WARNING):
        master.solve_monolithic_instead([])
    assert master.solver_method == "benders"
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_alternative_plans_solve_the_monolithic_master_and_say_so(caplog):
    """MGA and SPORES build the monolithic master. With
    ``solver_method: benders`` the run did so without a line in the log."""
    from esfex.bridge.adapters import MGAAdapter
    from esfex.config.schema import MGAConfig

    master = _benders_adapter(_config({}, {}, "highs", solver_method="benders"))
    with caplog.at_level(logging.WARNING):
        MGAAdapter(master, MGAConfig(enabled=True))
    assert master.solver_method == "monolithic"
    assert master._solver_options == IPM
    assert any("does not support alternative plans (mga.enabled" in r.getMessage()
               for r in caplog.records)


@pytest.mark.parametrize("solver, solver_options, after", [
    ("highs", {}, "nor the simplex that follows it"),
    ("highs", {"solver": "simplex"}, None),
    ("gurobi", {"Method": -1}, "nor Gurobi's own choice that follows it"),
    ("gurobi", {"Method": 2}, None),
])
def test_a_master_left_undecided_says_which_methods_solved_it(solver, solver_options,
                                                              after, caplog):
    # The message used to advise solver_method: simplex, which now follows
    # the interior point by itself
    from test_master_limit_status import FakeESFEX, FakeJulia

    master = MasterProblemAdapter(config=_config(solver_options, {}, solver),
                                  years=[2025], base_year=2025,
                                  demand=np.full((24, 1), 30.0))
    master._jl_model = object()
    jl = FakeJulia("OTHER_ERROR", "NO_SOLUTION")
    with patch("esfex.bridge.adapters.get_julia", return_value=jl), \
            patch("esfex.bridge.adapters.get_esfex_module", return_value=FakeESFEX()), \
            caplog.at_level(logging.ERROR, logger="esfex.bridge.adapters"):
        assert master._solve_once() == 0
    msg = " ".join(r.getMessage() for r in caplog.records)
    assert "status=OTHER_ERROR" in msg
    assert ("Neither" in msg) is (after is not None)
    assert after is None or after in msg
    assert "solver_method: simplex" not in msg


def test_master_solver_options_are_a_known_key():
    from esfex.config.unknown_keys import find_unknown_keys
    raw = {"master_problem": {"solver_options": {"Method": 2, "AnyNative": 1}}}
    assert find_unknown_keys(raw) == []


def test_studio_round_trips_the_master_solver_options():
    from esfex.visualization.data.serializer import (
        config_to_global_settings, global_settings_to_config_dict,
    )
    cfg = _config({}, {"Method": 2, "Crossover": 0}, "highs")
    g = config_to_global_settings(cfg)
    assert g.mp_solver_options == {"Method": 2, "Crossover": 0}
    d: dict = {}
    global_settings_to_config_dict(g, d)
    assert d["master_problem"]["solver_options"] == {"Method": 2, "Crossover": 0}
    assert "options" not in d["solver"]


@pytest.mark.julia
def test_the_master_of_a_run_with_ipopt_is_solved_by_highs():
    master = MasterProblemAdapter(
        config=_config({"mu_strategy": "adaptive"}, {}, "ipopt"), years=[2025],
        base_year=2025, demand=np.full((24, 1), 30.0))
    master.build_model()
    assert master.solve() == 1
    solver_name = get_julia().seval("ESFEX.JuMP.solver_name")
    assert str(solver_name(master._jl_model)) == "HiGHS"


@pytest.mark.julia
def test_master_input_carries_the_merged_options():
    cfg = _config({"presolve": "on", "random_seed": 1}, {"random_seed": 7}, "highs")
    master = MasterProblemAdapter(config=cfg, years=[2025], base_year=2025,
                                  demand=np.full((24, 1), 30.0))
    opts = dict(master._create_input().solver_options)
    assert opts == {"presolve": "on", "random_seed": 7, **IPM}


@pytest.mark.julia
@pytest.mark.parametrize("solver_options, fallback", [
    ({}, {"solver": "simplex"}),
    ({"solver": "simplex"}, {}),
])
def test_master_input_carries_the_fallback_of_the_default_method(solver_options, fallback):
    master = MasterProblemAdapter(config=_config(solver_options, {}, "highs"),
                                  years=[2025], base_year=2025,
                                  demand=np.full((24, 1), 30.0))
    assert dict(master._create_input().method_fallback) == fallback


@pytest.mark.julia
@pytest.mark.parametrize("method", [None, "simplex", "ipm", "hipo", "pdlp"])
def test_master_input_carries_the_feasibility_tolerances(method):
    """They were dropped unless the simplex was asked for, and HiGHS stopped
    and checked the solution at its own 1e-7."""
    tolerances = {"primal_feasibility_tolerance": 1e-6, "dual_feasibility_tolerance": 1e-5}
    options = {**tolerances, **({"solver": method} if method else {})}
    master = MasterProblemAdapter(config=_config(options, {}, "highs"),
                                  years=[2025], base_year=2025,
                                  demand=np.full((24, 1), 30.0))
    sent = dict(master._create_input().solver_options)
    assert {k: sent[k] for k in tolerances} == tolerances
