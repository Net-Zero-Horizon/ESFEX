"""``master_problem.solver_options`` override ``solver.options`` in the masters.

The masters used to share ``solver.options`` with the dispatch, so a setting
meant for the large master LP (barrier without crossover) also applied to
every small dispatch window.

A HiGHS monolithic master whose configuration sets no LP method is solved by
interior point on the augmented system, without crossover
(``HIGHS_MASTER_METHOD``).
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_runner import _make_generator, _make_node_config  # noqa: E402

from esfex.bridge.adapters import (  # noqa: E402
    HIGHS_MASTER_METHOD, master_default_method, master_solver_options,
)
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
    assert master_solver_options(_config({"Presolve": 2}, {})) == {"Presolve": 2}
    assert master_solver_options(_config({}, {})) == {}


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


def test_benders_and_other_solvers_keep_their_own_method():
    benders = _config({"presolve": "on"}, {}, "highs", solver_method="benders")
    assert master_default_method(benders) == {}
    assert master_solver_options(benders) == {"presolve": "on"}
    for solver in ("gurobi", "cplex", "scip"):
        assert master_default_method(_config({}, {}, solver)) == {}
        assert master_solver_options(_config({}, {}, solver)) == {}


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
def test_master_input_carries_the_merged_options():
    from esfex.bridge.adapters import MasterProblemAdapter

    cfg = _config({"presolve": "on", "random_seed": 1}, {"random_seed": 7}, "highs")
    master = MasterProblemAdapter(config=cfg, years=[2025], base_year=2025,
                                  demand=np.full((24, 1), 30.0))
    opts = dict(master._create_input().solver_options)
    assert opts == {"presolve": "on", "random_seed": 7, **IPM}
