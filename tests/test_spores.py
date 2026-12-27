"""SPORES: the scores' loop of Lombardi et al. (2020; 2023) and the equity
of each alternative's builds (Sasse and Trutnevyte 2019).

The SPORES objectives that maximised a distance from the cost-optimal plan
(an unbounded LP) and minimised the largest share of a technology or node
(min-max objectives no MGA work uses, which HiGHS did not solve on the
Cuba master) are gone.
"""

import math
import sys

import h5py
import pytest
from pydantic import ValidationError

sys.path.insert(0, "tests")
from test_myopic_master_history import _system  # noqa: E402
from test_runner import _make_esfex_config  # noqa: E402

from esfex.bridge.adapters import MGAAdapter  # noqa: E402
from esfex.config.schema import (  # noqa: E402
    MasterProblemConfig,
    MGAConfig,
    SporesObjective,
    TemporalConfig,
)
from esfex.runner import Orchestrator, gini_coefficient  # noqa: E402


def test_gini_of_equal_and_concentrated_builds():
    assert gini_coefficient([5, 5, 5, 5]) == 0.0
    # one of four holds everything
    assert gini_coefficient([0, 0, 0, 8]) == pytest.approx(0.75)
    assert gini_coefficient([1, 2, 3, 4]) == pytest.approx(0.25)
    assert math.isnan(gini_coefficient([0, 0]))


def test_gini_among_nodes_weighs_each_by_its_demand():
    # builds in proportion to demand: equitable
    assert gini_coefficient([10, 30], [1, 3]) == pytest.approx(0.0)
    # all of it where there is no demand
    assert gini_coefficient([0, 7], [1, 0]) == pytest.approx(1.0)
    # the same builds, unequal against unequal demands
    assert gini_coefficient([10, 10], [1, 3]) == pytest.approx(0.25)


def test_the_removed_objectives_are_refused():
    assert [o.value for o in SporesObjective] == [
        "capacity_scores", "min_total_build", "hsj_diversity"]
    for gone in ("max_tech_equity", "max_regional_equity", "evolutionary_dist"):
        with pytest.raises(ValidationError):
            MGAConfig(enabled=True, method="spores", objectives=[gone])
    with pytest.raises(ValidationError):
        MGAConfig(enabled=True, method="spores", objectives=["capacity_scores"],
                  scoring_algorithm="random")


def test_requested_alternatives_count_the_scores_loop():
    cfg = MGAConfig(enabled=True, method="spores", num_alternatives=4,
                    objectives=["capacity_scores", "min_total_build"])
    assert MGAAdapter(None, cfg).requested_alternatives() == 5
    cfg = MGAConfig(enabled=True, method="spores", num_alternatives=4,
                    objectives=["min_total_build", "hsj_diversity"])
    assert MGAAdapter(None, cfg).requested_alternatives() == 2


@pytest.mark.julia
def test_spores_run_writes_its_alternatives_and_their_equity(tmp_path):
    cfg = _make_esfex_config(
        _system("Island", tmp_path), simulation_mode="development",
        temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720,
                                overlap_hours=0),
        master_problem=MasterProblemConfig(
            planning_mode="perfect_foresight",
            mga=MGAConfig(enabled=True, method="spores", num_alternatives=2,
                          objectives=["capacity_scores", "min_total_build"],
                          scoring_algorithm="evolving_average",
                          slack_fraction=0.05)))
    Orchestrator(cfg, output_dir=tmp_path / "out").run(years=1, master_only=True)
    (path,) = (tmp_path / "out").glob("*.h5")
    with h5py.File(path, "r") as f:
        mga = f["mga"]
        assert int(mga.attrs["requested_alternatives"]) == 3
        assert list(mga.attrs["failures"]) == []
        objectives = [mga[f"alternative_{k}"].attrs["objective"]
                      for k in range(int(mga.attrs["num_alternatives"]))]
        assert objectives == ["cost_optimal", "capacity_scores",
                              "capacity_scores", "min_total_build"]
        for k in range(4):
            alt = mga[f"alternative_{k}"]
            built = (alt["tech_investment"][:].sum()
                     + alt["bat_tech_power_investment"][:].sum())
            for key in ("gini_nodes", "gini_technologies"):
                value = float(alt.attrs[key])
                assert (math.isnan(value) if built <= 0 else 0.0 <= value <= 1.0)
