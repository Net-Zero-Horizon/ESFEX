"""A run that asks for MGA alternatives and gets none ends with an error.

When the solver did not solve the first alternative, the run warned, kept the
cost-optimal plan and ended as a success: a 26-year run ended so after 37
hours, with none of its 10 alternatives. The results now say how many were
asked for and which were not solved, and a run without any is aborted, with
the cost-optimal plan written.
"""

import sys

import h5py
import pytest

sys.path.insert(0, "tests")
from test_myopic_master_history import _system  # noqa: E402
from test_runner import _make_esfex_config  # noqa: E402

from esfex.bridge.adapters import MGAAdapter  # noqa: E402
from esfex.config.schema import MasterProblemConfig, MGAConfig, TemporalConfig  # noqa: E402
from esfex.runner import Orchestrator, RunAbortedError  # noqa: E402


def _orchestrator(tmp_path):
    cfg = _make_esfex_config(
        _system("Island", tmp_path), simulation_mode="development",
        temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720,
                                overlap_hours=0),
        master_problem=MasterProblemConfig(
            planning_mode="perfect_foresight",
            mga=MGAConfig(enabled=True, num_alternatives=2, slack_fraction=0.05)))
    return Orchestrator(cfg, output_dir=tmp_path / "out")


def _mga_attrs(tmp_path):
    (path,) = (tmp_path / "out").glob("*.h5")
    with h5py.File(path, "r") as f:
        attrs = f["mga"].attrs
        return (int(attrs["num_alternatives"]), int(attrs["requested_alternatives"]),
                [str(x) for x in attrs["failures"]])


@pytest.mark.julia
def test_results_say_how_many_alternatives_were_asked_for(tmp_path):
    orch = _orchestrator(tmp_path)
    orch.run(years=1, master_only=True)
    assert _mga_attrs(tmp_path) == (3, 2, [])


@pytest.mark.julia
def test_a_run_without_any_alternative_is_aborted(tmp_path, monkeypatch):
    run = MGAAdapter.run

    def only_the_optimum(self, *args, **kwargs):
        result = run(self, *args, **kwargs)
        result["alternatives"] = result["alternatives"][:1]
        result["num_alternatives"] = 1
        result["failures"] = ["alternative 1 of 2: OTHER_ERROR (kHighsModelStatusUnknown)"]
        return result

    monkeypatch.setattr(MGAAdapter, "run", only_the_optimum)
    orch = _orchestrator(tmp_path)
    with pytest.raises(RunAbortedError, match=(
            r"MGA: none of the 2 alternatives asked for was solved "
            r"\(alternative 1 of 2: OTHER_ERROR \(kHighsModelStatusUnknown\)\)")):
        orch.run(years=1, master_only=True)
    # the cost-optimal plan and what failed are in the results
    assert _mga_attrs(tmp_path) == (
        1, 2, ["alternative 1 of 2: OTHER_ERROR (kHighsModelStatusUnknown)"])


@pytest.mark.julia
def test_some_alternatives_are_enough(tmp_path, monkeypatch):
    run = MGAAdapter.run

    def one_missing(self, *args, **kwargs):
        result = run(self, *args, **kwargs)
        result["alternatives"] = result["alternatives"][:2]
        result["num_alternatives"] = 2
        result["failures"] = ["alternative 2 of 2: OTHER_ERROR"]
        return result

    monkeypatch.setattr(MGAAdapter, "run", one_missing)
    orch = _orchestrator(tmp_path)
    orch.run(years=1, master_only=True)
    assert _mga_attrs(tmp_path) == (2, 2, ["alternative 2 of 2: OTHER_ERROR"])


@pytest.mark.julia
@pytest.mark.parametrize("cap", [None, 0.0])
def test_alternatives_keep_the_user_investment_constraints(tmp_path, cap):
    """MGA built its master without the user's investment constraints, so
    its cost-optimal plan and alternatives ignored them."""
    from esfex.config.schema import ConstraintTerm, CustomConstraintConfig

    system = _system("Island", tmp_path)
    if cap is not None:
        system = system.model_copy(update={"custom_constraints": [
            CustomConstraintConfig(
                name="no_gas", target="investment", sense="<=", rhs=cap,
                terms=[ConstraintTerm(variable="tech_investment",
                                      index=["all", "gas_new", "all"])])]})
    cfg = _make_esfex_config(
        system, simulation_mode="development",
        temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720,
                                overlap_hours=0),
        master_problem=MasterProblemConfig(
            planning_mode="perfect_foresight",
            mga=MGAConfig(enabled=True, num_alternatives=1, slack_fraction=0.05)))
    Orchestrator(cfg, output_dir=tmp_path / "out").run(years=1, master_only=True)
    (path,) = (tmp_path / "out").glob("*.h5")
    with h5py.File(path, "r") as f:
        gas = [float(f[f"mga/alternative_{k}/tech_investment"][:].sum())
               for k in range(int(f["mga"].attrs["num_alternatives"]))]
    if cap is None:
        assert gas[0] > 1.0  # the case builds gas when nothing forbids it
    else:
        assert max(gas) <= 1e-6
