"""The LP mode of the sensitivity analysis: HiGHS reads the master's LP file
and the module names its groups and indicators by the master's own names
(``esfex.sensitivity.lp_model``).

``_MASTER_LP`` is written the way JuMP writes the master: its names
(``tech_inv_y1_t2[1]`` becomes ``tech_inv_y1_t2_1_``), numbers with an
exponent, rows without a name as ``c1``. The last test builds a master and
reads the file it writes, so the names here cannot drift from the master's.
"""

import math
import sys

import numpy as np
import pytest

from esfex.sensitivity.engine import (
    KPI_NAMES,
    SensitivityEngine,
    SensitivityParameter,
    get_lp_parameters,
)
from esfex.sensitivity.lp_model import LP_KPI_NAMES, LPModel, read_lp_file

# One node, one hour, costs x 1e-5. Solar (t1, up to 80 MW) needs 0.1 MW of
# corridor per MW; gas (t2) counts against the CO2 budget; a battery needs
# 2 MWh per MW; t3 costs nothing. Per MW served: solar 3.2, gas 5, battery 6,
# load shed 10.
_MASTER_LP = """minimize
obj: 3.0e-5 tech_inv_y1_t1_1_ + 5.0e-5 tech_inv_y1_t2_1_ + 4.0e-5 bat_tech_pow_inv_y1_bt1_1_
 + 1.0e-5 bat_tech_cap_inv_y1_bt1_1_ + 2.0e-5 trans_inv_y1_1_2 + 0.0001 op_y1_d1_ll_1,1_
subject to
c1: 1 tech_inv_y1_t1_1_ + 1 tech_inv_y1_t2_1_ + 1 bat_tech_pow_inv_y1_bt1_1_ + 1 op_y1_d1_ll_1,1_ >= 100
c2: 1 trans_inv_y1_1_2 - 0.1 tech_inv_y1_t1_1_ >= 0
bat_tech_min_dur_bt1_n1_y1: 1 bat_tech_cap_inv_y1_bt1_1_ - 2 bat_tech_pow_inv_y1_bt1_1_ >= 0
budget_y1: 3.0e-5 tech_inv_y1_t1_1_ + 5.0e-5 tech_inv_y1_t2_1_ + 4.0e-5 bat_tech_pow_inv_y1_bt1_1_
 + 1.0e-5 bat_tech_cap_inv_y1_bt1_1_ + 2.0e-5 trans_inv_y1_1_2 <= 1.0e-2
co2_budget_y1_island: 0.5 tech_inv_y1_t2_1_ <= 50
re_target_s1_y1: 0.2 tech_inv_y1_t1_1_ - 0.8 tech_inv_y1_t2_1_ + 1 tech_inv_y1_t3_1_ >= 0
max_curtailment_s1_y1: 0.05 tech_inv_y1_t3_1_ <= 0
Bounds
0 <= tech_inv_y1_t1_1_ <= 80
0 <= tech_inv_y1_t2_1_ <= 100
0 <= tech_inv_y1_t3_1_ <= 10
0 <= bat_tech_pow_inv_y1_bt1_1_ <= 30
End
"""


@pytest.fixture
def lp_file(tmp_path):
    path = tmp_path / "master_problem_debug.lp"
    path.write_text(_MASTER_LP)
    return path


def _kpis(cost, gen, bat, shed):
    return {"total_cost": pytest.approx(cost * 1e-5, rel=1e-9),
            "inv_gen_total": pytest.approx(gen, abs=1e-7),
            "inv_bat_total": pytest.approx(bat, abs=1e-7),
            "load_shedding": pytest.approx(shed, abs=1e-7)}


def test_the_groups_are_those_of_the_master_names(lp_file):
    model = read_lp_file(lp_file)
    names = model.variable_names
    groups = {g: [names[i] for i in cols] for g, cols in model.objective_groups().items()}
    assert groups == {
        "inv_tech_1": ["tech_inv_y1_t1_1_"],
        "inv_tech_2": ["tech_inv_y1_t2_1_"],        # t3 has no cost to multiply
        "inv_bat_pow_1": ["bat_tech_pow_inv_y1_bt1_1_"],
        "inv_bat_cap_1": ["bat_tech_cap_inv_y1_bt1_1_"],
        "inv_trans": ["trans_inv_y1_1_2"],
        "op_load_shedding": ["op_y1_d1_ll_1,1_"],
    }
    rows = model.constraint_names
    # The renewable target and the curtailment limit have a zero right side
    assert {g: [rows[i] for i in r] for g, r in model.rhs_groups().items()} == {
        "cost_budget": ["budget_y1"], "co2_budget": ["co2_budget_y1_island"]}
    assert (model.n_vars, model.n_constraints) == (7, 7)


def test_numbers_with_an_exponent_are_read(lp_file):
    # 80 MW of solar with its 8 MW of corridor and 20 MW of gas
    assert read_lp_file(lp_file).solve() == _kpis(3.2 * 80 + 5 * 20, 100.0, 0.0, 0.0)


def test_a_multiplier_changes_its_group_and_only_while_given(lp_file):
    model = read_lp_file(lp_file)
    base = _kpis(356.0, 100.0, 0.0, 0.0)
    assert model.solve() == base
    # Gas twice as dear: the battery (6 per MW) takes its 20 MW
    assert model.solve({"inv_tech_2": 2.0}) == _kpis(256.0 + 6 * 20, 80.0, 20.0, 0.0)
    # Load shed at a tenth of its price is the cheapest of all
    assert model.solve({"op_load_shedding": 0.1}) == _kpis(100.0, 0.0, 0.0, 100.0)
    # A fifth of the budget buys 62.5 MW of solar; the rest is shed
    assert model.solve(rhs_multipliers={"cost_budget": 0.2}) == _kpis(
        200.0 + 10 * 37.5, 62.5, 0.0, 37.5)
    # A tenth of the CO2 budget leaves 10 MW of gas
    assert model.solve(rhs_multipliers={"co2_budget": 0.1}) == _kpis(
        256.0 + 5 * 10 + 6 * 10, 90.0, 10.0, 0.0)
    assert model.solve({"inv_tech_2": 2.0}, {"co2_budget": 0.1}) == _kpis(
        256.0 + 6 * 20, 80.0, 20.0, 0.0)
    assert model.solve() == base


def test_no_optimal_solution_gives_no_indicator(lp_file):
    model = read_lp_file(lp_file)
    kpis = model.solve(rhs_multipliers={"co2_budget": -1.0})    # 0.5 gas <= -50
    assert set(kpis) == set(LP_KPI_NAMES)
    assert kpis["total_cost"] == math.inf
    assert all(math.isnan(v) for k, v in kpis.items() if k != "total_cost")
    assert model.solve() == _kpis(356.0, 100.0, 0.0, 0.0)


def test_a_group_the_file_does_not_have_is_an_error(lp_file):
    model = read_lp_file(lp_file)
    for multipliers in ({"obj_multipliers": {"re_target": 1.1}},
                        {"obj_multipliers": {"op_ll": 2.0}},
                        {"rhs_multipliers": {"inv_tech_1": 2.0}},
                        {"rhs_multipliers": {"demand": 1.2}}):
        with pytest.raises(ValueError, match="has no group"):
            model.solve(**multipliers)


def test_a_file_that_is_not_there_or_not_a_model(tmp_path):
    with pytest.raises(FileNotFoundError):
        LPModel(tmp_path / "missing.lp")
    bad = tmp_path / "bad.lp"
    bad.write_text("this is not a model\n")
    with pytest.raises(ValueError, match="could not read"):
        LPModel(bad)


def test_the_parameters_offered_are_the_groups_of_the_file(lp_file):
    params = get_lp_parameters(str(lp_file))
    assert [(p.key, p.category) for p in params] == [
        ("inv_bat_cap_1", "objective"), ("inv_bat_pow_1", "objective"),
        ("inv_tech_1", "objective"), ("inv_tech_2", "objective"),
        ("inv_trans", "objective"), ("op_load_shedding", "objective"),
        ("co2_budget", "rhs"), ("cost_budget", "rhs")]
    assert params[2].name == "Inv Tech 1"
    assert {(p.lower_bound, p.upper_bound) for p in params if p.category == "objective"} == {
        (0.5, 2.0)}
    assert {(p.lower_bound, p.upper_bound) for p in params if p.category == "rhs"} == {
        (0.8, 1.5)}


def test_the_analysis_solves_the_file_for_every_sample(lp_file):
    params = [p for p in get_lp_parameters(str(lp_file))
              if p.key in ("inv_tech_2", "inv_bat_pow_1", "co2_budget")]
    engine = SensitivityEngine(mode="lp", parameters=params, n_base_samples=16)
    assert engine.kpi_names == list(LP_KPI_NAMES)
    calls = []
    result = engine.run_lp_analysis(str(lp_file), progress_callback=lambda *a: calls.append(a))
    n_eval = 16 * (3 + 2)
    assert result.n_evaluations == n_eval and len(calls) == n_eval + 1
    assert result.kpi_names == list(LP_KPI_NAMES)
    assert all(n == 0 for n in result.n_failed.values())
    # The last 20 MW go to gas or to the battery, whichever is cheaper, so the
    # cost follows both prices; the CO2 budget never binds (20 MW of gas
    # emit 10 against at least 40). Only that is checked: with 16 samples
    # the size of an index is noise (gas from 0.56 to 1.15 in 20 samplings).
    cost = dict(zip((p.key for p in params), result.ST["total_cost"]))
    assert cost["inv_tech_2"] > 0.0 and cost["inv_bat_pow_1"] > 0.0
    assert cost["co2_budget"] == pytest.approx(0.0, abs=1e-12)
    # Nothing in these ranges sheds load
    assert np.all(result.ST["load_shedding"] == 0.0)


def test_the_analysis_refuses_what_the_file_cannot_give(lp_file):
    params = get_lp_parameters(str(lp_file))[:1]
    assert "curtailment" in KPI_NAMES and "curtailment" not in LP_KPI_NAMES
    engine = SensitivityEngine(mode="lp", parameters=params, kpi_names=["curtailment"],
                               n_base_samples=4)
    with pytest.raises(ValueError, match="does not give curtailment"):
        engine.run_lp_analysis(str(lp_file))
    for key, category in (("op_ll", "objective"), ("re_target", "rhs"), ("demand", "rhs")):
        ghost = SensitivityParameter(name="Ghost", key=key, category=category)
        engine = SensitivityEngine(mode="lp", parameters=[ghost], n_base_samples=4)
        with pytest.raises(ValueError, match="no group for Ghost"):
            engine.run_lp_analysis(str(lp_file))


def test_the_dialog_offers_the_lp_mode_its_own_indicators(qapp, tmp_path):
    from esfex.visualization.panels.sensitivity_dialog import SensitivityDialog

    dialog = SensitivityDialog(str(tmp_path / "config.yaml"), str(tmp_path))
    dialog._mode_combo.setCurrentIndex(0)                      # LP
    assert not dialog._kpi_checks["curtailment"].isEnabled()
    assert dialog._get_selected_kpis() == list(LP_KPI_NAMES)
    dialog._mode_combo.setCurrentIndex(1)                      # config
    assert dialog._kpi_checks["curtailment"].isEnabled()
    assert dialog._get_selected_kpis() == list(KPI_NAMES)


@pytest.mark.parametrize("files, picked", [
    (["benders_master_failed_iter3.lp", "master_problem_debug.lp"], "master_problem_debug.lp"),
    (["window_infeasible_y2025_w4.lp", "mid_term_infeasible_y2025.lp"], None),
    ([], None),
])
def test_the_dialog_takes_only_the_masters_file(qapp, tmp_path, files, picked):
    """The first LP file of logs/ by name was taken: a failed Benders model
    before the master's, a window that is not optimal when it was alone."""
    from esfex.visualization.i18n import tr
    from esfex.visualization.panels.sensitivity_dialog import SensitivityDialog

    (tmp_path / "logs").mkdir()
    for name in files:
        (tmp_path / "logs" / name).write_text("minimize\nobj: x\nEnd\n")
    dialog = SensitivityDialog(str(tmp_path / "config.yaml"), str(tmp_path))
    if picked:
        assert dialog._lp_path == str(tmp_path / "logs" / picked)
        assert dialog._lp_label.text() == picked
    else:
        assert dialog._lp_path == ""
        assert dialog._lp_label.text() == tr("sensitivity.no_master_lp")


@pytest.mark.julia
def test_the_file_of_a_master_has_every_group(tmp_path):
    """The names the module looks for are those the master writes, and HiGHS
    reads the file as the model the master solves. Without line losses: with
    them the master's solve goes on from the model it wrote."""
    sys.path.insert(0, "tests")
    from test_runner import _make_esfex_config
    from test_zones import _make_battery_technology, _make_system_config, _make_technology

    from esfex.bridge.adapters import MasterProblemAdapter
    from esfex.bridge.julia_setup import get_julia

    sysc = _make_system_config(
        num_nodes=2, coords=[(21.0, -80.0), (21.5, -79.5)],
        technologies={"pv": _make_technology("pv", "Solar", 2)},
        battery_technologies={"li": _make_battery_technology("li", 2)})
    nodes = sysc.nodes.model_copy(update={
        "nodes_connections": [0.0, 50.0, 50.0, 0.0],
        "transference_invest_max": [100.0, 100.0],
        "transference_invest_cost": [1000.0, 1000.0]})
    sysc = sysc.model_copy(update={
        "nodes": nodes,
        "dc_power_flow": sysc.dc_power_flow.model_copy(update={"loss_model": "none"})})
    master = MasterProblemAdapter(config=_make_esfex_config(sysc), years=[2025],
                                  base_year=2025, demand=np.full((8760, 2), 30.0))
    master.build_model(use_representative_days=True)
    lp = tmp_path / "master_problem_debug.lp"
    rows = get_julia().seval(
        'm -> count(c -> startswith(ESFEX.JuMP.name(c), "line_cap_"), '
        'ESFEX.JuMP.all_constraints(m; include_variable_in_set_constraints = false))')
    # The limits of the existing line wait for a flow to pass them; the file
    # holds them, for whoever solves it
    assert rows(master._jl_model) == 0
    master.write_lp(str(lp))
    assert rows(master._jl_model) > 0
    assert "line_cap_pos_l1_t1_" in lp.read_text()
    assert master.solve() == 1

    model = read_lp_file(lp)
    assert set(model.objective_groups()) == {
        "inv_tech_1", "inv_bat_pow_1", "inv_bat_cap_1", "inv_trans", "op_load_shedding"}
    assert set(model.rhs_groups()) == {"cost_budget", "co2_budget"}
    # Every load-shedding variable of the master is found by its name
    shed = get_julia().seval(
        'm -> count(v -> occursin("_ll[", JuMP.name(v)), JuMP.all_variables(m))')
    assert len(model.objective_groups()["op_load_shedding"]) == shed(master._jl_model) > 0
    kpis = model.solve()
    assert kpis["total_cost"] == pytest.approx(master.get_objective_value(), rel=1e-6)
    assert kpis["inv_gen_total"] > 0.0


@pytest.mark.julia
@pytest.mark.parametrize("mode, suffix", [("dcopf", ".lp"), ("acopf_soc", ".mof.json")])
def test_a_dispatch_window_is_written_in_a_format_that_holds_it(tmp_path, mode, suffix):
    """A window of a conic relaxation could not be written: the LP format
    holds no cone. It is written as MathOptFormat, which JuMP reads back."""
    sys.path.insert(0, "tests")
    from test_runner import _make_esfex_config, _make_generator
    from test_zones import _make_system_config

    from esfex.bridge.adapters import PowerSystemAdapter
    from esfex.bridge.julia_setup import get_julia
    from esfex.config.schema import BusConfig, SolverConfig, TransmissionLineGeo

    # Two nodes and a line: the SOC relaxation holds the line's cone
    gas = _make_generator("Gas", "Non-renewable", "Gas", [60.0, 0.0],
                          degradation_rate=[0.0, 0.0], fuel_cost=[50.0, 50.0],
                          start_up_cost=[0.0, 0.0], initial_age=[0, 0],
                          invest_max_power=[0.0, 0.0])
    sysc = _make_system_config(num_nodes=2, coords=[(23.0, -82.0), (23.1, -81.9)],
                               generators={"gas": gas})
    sysc = sysc.model_copy(update={
        "power_flow_mode": mode,
        "buses": [BusConfig(bus_id="b0", parent_node=0), BusConfig(bus_id="b1", parent_node=1)],
        "transmission_lines_geo": [TransmissionLineGeo(
            line_id="L", from_node=0, to_node=1, from_bus=0, to_bus=1, capacity_mw=200.0,
            reactance_pu=0.2, resistance_pu=0.1)]})
    cfg = _make_esfex_config(sysc, solver=SolverConfig(name="clarabel" if mode != "dcopf" else "highs"))
    ps = PowerSystemAdapter(config=cfg, demand=np.full((2, 2), 10.0), hours=2, num_nodes=2,
                            year=2025, base_year=2025, mode="economic_dispatch")
    ps.build_model()
    written = ps.write_lp(str(tmp_path / "window_infeasible_y2025_w1.lp"))
    assert written == str(tmp_path / ("window_infeasible_y2025_w1" + suffix))
    back = get_julia().seval("ESFEX.JuMP.read_from_file")(written)
    assert get_julia().seval("ESFEX.JuMP.num_variables")(back) > 0
