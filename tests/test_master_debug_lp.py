"""The perfect-foresight master LP is written only when asked for.

Every perfect-foresight build wrote ``<output>/logs/master_problem_debug.lp``
before solving (Cuba: 1.9 GB and ~13 minutes). It is now written only with
``ESFEX_MASTER_DEBUG_LP=1``, and with quadratic line losses it holds the last
LP of the solve, not the lossless one the solve starts from.
"""

import sys

import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_myopic_master_history import _system  # noqa: E402
from test_runner import (  # noqa: E402
    _create_orchestrator,
    _make_esfex_config,
    _make_generator,
    _make_system_config,
)

from esfex.config.schema import (  # noqa: E402
    MasterProblemConfig,
    TemporalConfig,
    TransmissionLineGeo,
)
from esfex.runner import Orchestrator  # noqa: E402


def test_master_lp_path_only_with_the_env_var(tmp_path, monkeypatch):
    orch = _create_orchestrator(_make_esfex_config(), tmp_path=tmp_path)
    monkeypatch.delenv("ESFEX_MASTER_DEBUG_LP", raising=False)
    assert orch._master_debug_lp_path() is None
    monkeypatch.setenv("ESFEX_MASTER_DEBUG_LP", "1")
    assert orch._master_debug_lp_path() == tmp_path / "logs" / "master_problem_debug.lp"
    assert (tmp_path / "logs").is_dir()


@pytest.mark.julia
@pytest.mark.parametrize("flag", [None, "1"])
def test_foresight_master_lp_written_only_on_request(tmp_path, monkeypatch, flag):
    if flag is None:
        monkeypatch.delenv("ESFEX_MASTER_DEBUG_LP", raising=False)
    else:
        monkeypatch.setenv("ESFEX_MASTER_DEBUG_LP", flag)
    cfg = _make_esfex_config(
        _system("Island", tmp_path), simulation_mode="development",
        temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720,
                                overlap_hours=0),
        master_problem=MasterProblemConfig(planning_mode="perfect_foresight"))
    out = tmp_path / "out"
    orch = Orchestrator(cfg, output_dir=out)
    orch.run(years=1, master_only=True)
    assert orch.master_solution is not None
    assert (out / "logs" / "master_problem_debug.lp").exists() == (flag == "1")


@pytest.mark.julia
def test_the_lp_file_holds_the_line_losses_of_the_plan(tmp_path, monkeypatch):
    """Gas at node 0 feeds 60 MW at node 1 over a line of 0.4 pu: the file's
    optimum is the plan's cost, above that of the lossless LP."""
    from esfex.bridge.adapters import MasterProblemAdapter
    from esfex.sensitivity.lp_model import read_lp_file

    costs = []
    solve = MasterProblemAdapter.solve

    def recorded(self):
        status = solve(self)
        costs.append((self.get_objective_value(), self.loss_totals))
        return status

    monkeypatch.setattr(MasterProblemAdapter, "solve", recorded)
    monkeypatch.setenv("ESFEX_MASTER_DEBUG_LP", "1")
    load = np.zeros((8760, 2))
    load[:, 1] = 60.0
    np.savetxt(tmp_path / "d.csv", load, delimiter=",")
    gas = _make_generator("Gas", "Non-renewable", "Gas", [150.0, 0.0], min_power=[0.0, 0.0],
                          degradation_rate=[0.0, 0.0])
    sysc = _make_system_config(num_nodes=2, generators={"gas": gas})
    sysc = sysc.model_copy(update={
        "demand_path": str(tmp_path / "d.csv"),
        "nodes": sysc.nodes.model_copy(update={"nodes_connections": [0.0, 100.0, 100.0, 0.0]}),
        "transmission_lines_geo": [TransmissionLineGeo(
            line_id="L", from_node=0, to_node=1, from_bus=0, to_bus=1, capacity_mw=100.0,
            reactance_pu=0.1, resistance_pu=0.4)]})
    cfg = _make_esfex_config(
        sysc, simulation_mode="development",
        temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720,
                                overlap_hours=0),
        master_problem=MasterProblemConfig(planning_mode="perfect_foresight"))
    Orchestrator(cfg, output_dir=tmp_path / "out").run(years=1, master_only=True)
    ((cost, losses),) = costs
    assert losses["solves"] > 1 and losses["lost"] > 0.0
    kpis = read_lp_file(tmp_path / "out" / "logs" / "master_problem_debug.lp").solve()
    assert kpis["total_cost"] == pytest.approx(cost, rel=1e-6)
