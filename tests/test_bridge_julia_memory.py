"""The bridge keeps no solved model alive in Julia.

A model the bridge parked in a global of Julia's ``Main`` (``jl._mp_model =
model``, to call JuMP on it by name) stayed alive after its adapter was
gone, with its solver's memory: the solved master of a development run
through the whole dispatch that follows (half of the process's memory after
a 6-year master of a 136-bus system).
"""

import gc
import sys

import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_runner import _make_esfex_config, _make_generator  # noqa: E402
from test_zones import _make_system_config  # noqa: E402

from esfex.config.schema import MasterProblemConfig, PenaltiesConfig, TemporalConfig  # noqa: E402
from esfex.runner import Orchestrator  # noqa: E402


def _models_in_main(jl):
    """The globals of Julia's Main that are JuMP models, by identity."""
    jl.seval("using JuMP")
    return {str(n): int(i) for n, i in jl.seval("""
        [(string(n), objectid(getfield(Main, n))) for n in names(Main; all = true)
         if isdefined(Main, n) && getfield(Main, n) isa JuMP.AbstractModel]""")}


@pytest.mark.julia
def test_a_development_run_leaves_no_model_in_julia(tmp_path):
    from esfex.bridge import adapters
    from esfex.bridge.julia_setup import get_julia

    jl = get_julia()
    before = _models_in_main(jl)
    masters, windows = [], []
    solve_master = adapters.MasterProblemAdapter._solve_once
    solve_window = adapters.PowerSystemAdapter.solve

    def master_solve(self):
        status = solve_master(self)
        masters.append(jl.seval("WeakRef")(self._jl_model))
        return status

    def window_solve(self, *a, **k):
        status = solve_window(self, *a, **k)
        windows.append(jl.seval("WeakRef")(self._jl_model))
        return status

    demand = tmp_path / "demand.csv"
    np.savetxt(demand, np.full(8760, 50.0))
    gas = _make_generator("Gas", "Non-renewable", "Gas", [100.0], fuel_cost=[50.0])
    sysc = _make_system_config(num_nodes=1, coords=[(21.0, -80.0)], generators={"gas": gas})
    sysc = sysc.model_copy(update={"demand_path": str(demand),
                                   "penalties": PenaltiesConfig(loss_of_load=10000.0)})
    cfg = _make_esfex_config(
        sysc, simulation_mode="development",
        temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720,
                                overlap_hours=0),
        master_problem=MasterProblemConfig())
    orch = Orchestrator(cfg, output_dir=tmp_path / "out")
    adapters.MasterProblemAdapter._solve_once = master_solve
    adapters.PowerSystemAdapter.solve = window_solve
    try:
        results = orch.run(years=1)
    finally:
        adapters.MasterProblemAdapter._solve_once = solve_master
        adapters.PowerSystemAdapter.solve = solve_window
    assert len(results) == 1 and len(masters) == 1 and len(windows) >= 2

    # No global of Main was bound to a model by the run
    assert _models_in_main(jl) == before
    # With the run's objects still here, Julia can collect every model
    gc.collect()
    jl.seval("GC.gc(true); GC.gc(true)")
    alive = jl.seval("refs -> count(r -> r.value !== nothing, refs)")
    assert int(alive(masters)) == 0
    assert int(alive(windows)) == 0
    assert orch is not None
