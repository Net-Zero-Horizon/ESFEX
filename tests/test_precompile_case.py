"""The case Julia solves while it compiles the code between Python and Julia."""

import subprocess
import sys

import h5py
import pytest

from esfex.bridge.precompile_case import SOLVES, example_config, run_example


@pytest.mark.julia
def test_the_example_is_planned_and_dispatched(tmp_path):
    assert run_example(tmp_path) == SOLVES
    (results,) = (tmp_path / "out").glob("*.h5")
    with h5py.File(results, "r") as f:
        assert f["system_configuration/transmission_lines"].attrs["num_lines"] == 3


def test_the_example_has_what_its_text_says(tmp_path):
    (system,) = example_config(tmp_path).systems.values()
    assert set(system.generators) == {"gas", "pv", "hydro"}
    assert system.nodes.num_nodes == len(system.buses) == 3
    assert len(system.batteries) == len(system.battery_technologies) == 1
    assert set(system.technologies) == {"pv_new", "gas_new"}
    assert system.outage_schedule and max(system.nodes.transference_invest_max) > 0


@pytest.mark.julia
def test_the_example_works_while_julia_compiles():
    """The extension warns when the example fails, and ESFEX loads: the
    failure would go unseen and every run would compile again. It is run
    here as the extension runs it, with a module in the place of Main."""
    out = subprocess.run([sys.executable, "-c", """
from esfex.bridge.julia_setup import get_julia
jl = get_julia()
module = jl.seval("module Stand; using ESFEX, JuMP; using PythonCall; end; Stand")
from esfex.bridge import precompile_case
print("RESULT", precompile_case.run(module))
"""], capture_output=True, text=True, timeout=600)
    assert f"RESULT {SOLVES}" in out.stdout, out.stderr[-2000:]
