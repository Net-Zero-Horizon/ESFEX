"""A run keeps in memory one year's hourly results, not every year's.

Each dispatched year is written to the results file as it ends and nothing
in the run reads it again, yet the list ``run()`` returns held every year's
hourly arrays until the run was over: the memory of a run grew with each
year it dispatched. ``run()`` now drops a year's hourly results once the
year is in the file and returns its totals and decisions;
``keep_arrays=True`` keeps them, as the one-year ``solve_dispatch`` does.
"""

import sys
from dataclasses import fields

import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_runner import _make_esfex_config, _make_generator  # noqa: E402
from test_zones import _make_system_config  # noqa: E402

from esfex.config.schema import MasterProblemConfig, PenaltiesConfig, TemporalConfig  # noqa: E402
from esfex.runner import YEAR_TOTALS, Orchestrator, YearResults  # noqa: E402

SCALARS = (bool, int, float, str, np.generic)


def _full_year() -> YearResults:
    """A year with every field set: a scalar where the field is one, and
    something that holds an array everywhere else."""
    values = {}
    for f in fields(YearResults):
        kind = str(f.type)
        if "ndarray" in kind:
            values[f.name] = np.ones((2, 3))
        elif "list" in kind:
            values[f.name] = [np.ones(3)]
        elif "dict" in kind:
            values[f.name] = {"a": np.ones(3)}
        elif "bool" in kind:
            values[f.name] = True
        elif "str" in kind:
            values[f.name] = "results.h5"
        elif "int" in kind:
            values[f.name] = 2025
        else:
            assert "float" in kind, f"{f.name}: {kind}"
            values[f.name] = 1.5
    return YearResults(**values)


def test_release_keeps_the_totals_and_decisions_and_drops_the_rest():
    yr = _full_year()
    yr.arrays_released = False
    yr.emissions = np.float64(3.0)
    kept = {name: getattr(yr, name) for name in YEAR_TOTALS}

    yr.release_arrays()

    assert yr.arrays_released
    for f in fields(YearResults):
        value = getattr(yr, f.name)
        if f.name in YEAR_TOTALS:
            assert value is kept[f.name]
        else:
            # Anything that is not a scalar is gone, whatever its field: a
            # field added later is released without being listed anywhere
            assert value is None or isinstance(value, SCALARS), f.name
    assert yr.gen_output is None and yr.power_flow is None
    assert yr.n1_binding_contingencies is None
    assert (yr.year, yr.objective, yr.feasible, yr.emissions) == (2025, 1.5, True, 3.0)
    assert yr.results_file == "results.h5"


def test_the_fields_that_stay_are_fields_of_a_year():
    assert YEAR_TOTALS <= {f.name for f in fields(YearResults)}


def _two_year_case(tmp_path):
    demand = tmp_path / "demand.csv"
    np.savetxt(demand, np.full(8760, 50.0))
    gas = _make_generator("Gas", "Non-renewable", "Gas", [100.0], fuel_cost=[50.0])
    sysc = _make_system_config(num_nodes=1, coords=[(21.0, -80.0)], generators={"gas": gas})
    sysc = sysc.model_copy(update={"demand_path": str(demand),
                                   "penalties": PenaltiesConfig(loss_of_load=10000.0)})
    return _make_esfex_config(
        sysc, simulation_mode="development",
        temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720,
                                overlap_hours=0),
        master_problem=MasterProblemConfig())


@pytest.mark.julia
def test_a_run_returns_each_year_without_its_hourly_results(tmp_path):
    import h5py

    orch = Orchestrator(_two_year_case(tmp_path), output_dir=tmp_path / "out")
    seen = {"post_year": []}
    call_hook = orch._pm.call_hook

    def hook(name, **kw):
        if name == "post_year":
            seen["post_year"].append(kw["result"].gen_output is not None)
        elif name == "post_simulation":
            seen["post_simulation"] = [r.arrays_released for r in kw["results"]]
        return call_hook(name, **kw)

    orch._pm.call_hook = hook
    results = orch.run(years=2)

    assert [r.arrays_released for r in results] == [True, True]
    # A year's hook still sees the year whole; the run's hook gets what
    # run() returns
    assert seen == {"post_year": [True, True], "post_simulation": [True, True]}
    for r in results:
        assert r.gen_output is None and r.prices is None and r.demand is None
        assert r.feasible and r.objective > 0 and r.total_generation > 0
        assert r.cost_breakdown
        # ... and the hourly results are where the year says they are
        with h5py.File(r.results_file, "r") as f:
            gen = f[f"detailed_results/year_{r.year}_threshold_0/generation"]
            assert sum(float(np.sum(ds[()])) for ds in gen.values()) > 0
    assert len({r.results_file for r in results}) == 1


@pytest.mark.julia
def test_keep_arrays_returns_the_hourly_results(tmp_path):
    results = Orchestrator(_two_year_case(tmp_path),
                           output_dir=tmp_path / "out").run(years=2, keep_arrays=True)

    assert [r.arrays_released for r in results] == [False, False]
    for r in results:
        assert r.gen_output is not None and r.gen_output.sum() > 0
        assert r.demand is not None and r.results_file


@pytest.mark.julia
def test_the_one_year_dispatch_returns_its_hourly_results(tmp_path):
    from esfex.visualization.scripting_api import ESFEXAPI

    res = ESFEXAPI.solve_dispatch(_two_year_case(tmp_path), output_dir=tmp_path / "out")

    assert not res.arrays_released
    assert res.gen_output is not None and res.gen_output.sum() > 0
