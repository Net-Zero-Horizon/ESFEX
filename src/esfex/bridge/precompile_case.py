"""A small case that is planned and dispatched while Julia compiles ESFEX.

Julia compiles a function the first time it runs with its argument types,
and keeps in a package's cache the code compiled while the package is
compiled. ESFEX's Julia package runs an example of its own then
(``julia/src/precompile_workload.jl``), without Python. The code between
Python and Julia (the conversion of the arguments and of the results) is
compiled only when the calls come from Python, so the package's extension
for PythonCall (``julia/ext/ESFEXPythonCallExt.jl``) runs this case, through
the same :class:`~esfex.runner.Orchestrator` as a run.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path
from typing import Any

# Solves of the dispatch: the year's schedule and the first two windows
SOLVES = 3


class _Done(BaseException):
    """The case has run what it had to; not an ``Exception``, which the run
    could take for a window that failed."""


def example_config(folder: Path) -> Any:
    """Three nodes with a bus each, in a ring of lines that the plan loads to
    their limits, with a gas unit, a solar unit, a reservoir unit, a battery,
    an outage and candidates of generation, storage and transfer. *folder*
    takes the demand and the profiles."""
    import numpy as np

    from esfex.config.schema import (
        BatteryConfig,
        BatteryTechnologyConfig,
        BusConfig,
        ESFEXConfig,
        GeneratorConfig,
        GeoCoordinate,
        MasterProblemConfig,
        MetaNetworkConfig,
        NodeConfig,
        SolverConfig,
        SystemConfig,
        TechnologyConfig,
        TemporalConfig,
        TransmissionLineGeo,
    )

    n = 3
    hour = np.arange(8760) % 24
    day = 0.7 + 0.3 * np.sin(np.pi * hour / 24)
    files = {
        "demand": day[:, None] * np.array([20.0, 50.0, 30.0]),
        "sun": np.clip(np.sin(2 * np.pi * (hour - 6) / 24), 0.0, None)[:, None],
        "inflow": np.full((8760, 1), 5.0),
    }
    for name, values in files.items():
        np.savetxt(folder / f"{name}.csv", values, delimiter=",", fmt="%.4f")

    unit = dict(
        life_time=[25] * n, initial_age=[5] * n, degradation_rate=[0.005] * n,
        decommissioning_cost=[1000.0] * n, min_power=[0.0] * n,
        min_up=[0] * n, min_down=[0] * n, ramp_up=[1.0] * n, ramp_down=[1.0] * n,
        eff_at_rated=[0.45] * n, eff_at_min=[0.4] * n, inertia=[3.0] * n,
        start_up_cost=[0.0] * n, fixed_cost=[1.0e4] * n,
        maintenance_cost=[2.0] * n, invest_cost=[1.0e6] * n)
    generators = {
        "gas": GeneratorConfig(**{
            **unit, "name": "Gas", "type": "Non-renewable", "fuel": "Gas",
            "rated_power": [120.0, 0.0, 0.0], "fuel_cost": [50.0] * n,
            "min_power": [0.2] * n, "reservable": True}),
        "pv": GeneratorConfig(**{
            **unit, "name": "PV", "type": "Renewable", "fuel": "Sun",
            "rated_power": [0.0, 30.0, 0.0], "fuel_cost": [0.0] * n,
            "availability_file": str(folder / "sun.csv")}),
        "hydro": GeneratorConfig(**{
            **unit, "name": "Hydro", "type": "Renewable", "fuel": "Water",
            "rated_power": [0.0, 0.0, 20.0], "fuel_cost": [0.0] * n,
            "reservoir_capacity": [0.0, 0.0, 200.0],
            "reservoir_initial_level": [0.0, 0.0, 0.5],
            "reservoir_min_level": [0.0] * n,
            "reservoir_max_level": [0.0, 0.0, 1.0],
            "reservoir_turbine_efficiency": [1.0] * n,
            "reservoir_evaporation_rate": [0.0] * n,
            "reservoir_pump_capacity": [0.0] * n,
            "reservoir_pump_efficiency": [0.0] * n,
            "reservoir_inflow_file": str(folder / "inflow.csv")}),
    }
    battery = BatteryConfig(**{
        **unit, "name": "Battery", "rated_power": [0.0, 10.0, 0.0],
        "fuel_cost": [0.0] * n, "invest_max_power": [0.0] * n,
        "efficiency_charge": [0.95] * n, "efficiency_discharge": [0.95] * n,
        "soc_initial": [0.5] * n, "max_DoD": [0.9] * n,
        "capacity": [0.0, 40.0, 0.0], "MaxChargePower": [0.0, 10.0, 0.0],
        "MaxDischargePower": [0.0, 10.0, 0.0]})
    candidate = dict(
        invest_max_power=[100.0] * n, eff_at_rated=[0.45] * n,
        degradation_rate=[0.005] * n, lifetime=25, min_output=[0.0] * n,
        ramp_up=[1.0] * n, ramp_down=[1.0] * n, fixed_cost=[1.0e4] * n,
        maintenance_cost=[2.0] * n, inertia=[0.0] * n, start_up_cost=[0.0] * n,
        eff_at_min=[0.4] * n, decommissioning_cost=[1000.0] * n)
    technologies = {
        "pv_new": TechnologyConfig(**{
            **candidate, "name": "New PV", "type": "Renewable", "fuel": "Sun",
            "invest_cost": [8.0e5] * n, "fuel_cost": [0.0] * n,
            "availability_file": str(folder / "sun.csv")}),
        "gas_new": TechnologyConfig(**{
            **candidate, "name": "New gas", "type": "Non-renewable",
            "fuel": "Gas", "invest_cost": [6.0e5] * n,
            "fuel_cost": [40.0] * n, "reservable": True}),
    }
    storage = BatteryTechnologyConfig(
        name="Storage", invest_cost_power=[2.0e5] * n,
        invest_cost_energy=[1.5e5] * n, invest_max_power=[100.0] * n,
        invest_max_capacity=[400.0] * n, efficiency_charge=[0.95] * n,
        efficiency_discharge=[0.95] * n, degradation_rate=[0.01] * n,
        lifetime=15, soc_initial=[0.5] * n, max_DoD=[0.9] * n,
        maintenance_cost=[0.0] * n, inertia=[0.0] * n,
        throughput_degradation_cost=[0.0] * n,
        decommissioning_cost=[500.0] * n)
    system = SystemConfig(
        name="Example",
        nodes=NodeConfig(
            num_nodes=n,
            nodes_connections=[0.0, 25.0, 25.0, 25.0, 0.0, 25.0, 25.0, 25.0, 0.0],
            node_coordinates=[GeoCoordinate(latitude=float(k), longitude=0.0)
                              for k in range(n)],
            reserve_static=[5.0] * n, reserve_dynamic=[5.0] * n,
            reserve_duration=[2] * n,
            transference_invest_cost=[1.0e5] * n,
            transference_invest_max=[50.0] * n),
        buses=[BusConfig(bus_id=f"bus_{k}", parent_node=k, role="mixed")
               for k in range(n)],
        transmission_lines_geo=[
            TransmissionLineGeo(
                line_id=f"line_{a}_{b}", from_node=a, to_node=b, from_bus=a,
                to_bus=b, capacity_mw=25.0, voltage_kv=220.0, length_km=100.0,
                reactance_pu=0.05, resistance_pu=0.005)
            for a, b in ((0, 1), (1, 2), (0, 2))],
        outage_schedule=[dict(element_type="generator", element_id="gas",
                              start_hour=24, end_hour=48, availability=0.5)],
        generators=generators, batteries={"battery": battery},
        technologies=technologies, battery_technologies={"storage": storage},
        demand_path=str(folder / "demand.csv"),
        target_re_penetration=0.5, initial_re_penetration=0.2,
        power_flow_mode="dcopf")
    return ESFEXConfig(
        meta_network=MetaNetworkConfig(systems=[system.name]),
        systems={system.name: system},
        simulation_mode="development",
        temporal=TemporalConfig(resolution_hours=6, rolling_horizon_hours=48,
                                overlap_hours=24),
        master_problem=MasterProblemConfig(representative_days=5, critical_days=3),
        solver=SolverConfig(name="highs", threads=1, verbose=False))


def run_example(folder: Path) -> int:
    """Plan the example and dispatch its first year up to :data:`SOLVES`
    solves, writing to *folder*. Returns the solves done."""
    from esfex.runner import Orchestrator

    class FirstWindows(Orchestrator):
        solves = 0

        def _solve_window(self, *args, **kwargs):
            result = super()._solve_window(*args, **kwargs)
            self.solves += 1
            if self.solves == SOLVES:
                raise _Done
            return result

    run = FirstWindows(example_config(folder), output_dir=folder / "out")
    with contextlib.suppress(_Done):
        run.run(years=2)
    return run.solves


def run(module: Any) -> int:
    """Run the example in the Julia that is compiling ESFEX's extension for
    PythonCall. *module* is the extension, which stands in for Julia's
    ``Main``: while a package is compiled, code can be evaluated only in the
    package."""
    from esfex.bridge import julia_setup

    julia_setup._julia_instance = module
    julia_setup._esfex_module = module.ESFEX
    with tempfile.TemporaryDirectory() as folder, open(os.devnull, "w") as null, \
            contextlib.redirect_stdout(null), contextlib.redirect_stderr(null):
        return run_example(Path(folder))
