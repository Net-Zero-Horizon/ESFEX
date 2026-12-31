"""The master problem's operation on the days it models.

The master plans with a few days per year, each weighted by the days of the
year it stands for. Its operation on them is kept per unit and node, in the
layout of the dispatch's results, in ``master_solution["operation"]`` and
under ``/master`` of the results file.
"""

import sys
from datetime import datetime
from types import SimpleNamespace

import h5py
import numpy as np
import pytest

from esfex.io.master_operation import (
    add_dates,
    add_operation,
    operation_from_julia,
    write_master_operation,
)


def _op(year, scenario_idx=0, start_hour=1, hours=2, nodes=2):
    """A fake ``extract_master_operation`` entry: one day of ``hours`` steps."""
    m = lambda v: np.full((nodes, hours), float(v))  # noqa: E731
    return SimpleNamespace(
        scenario_idx=scenario_idx, year=year,
        days=[SimpleNamespace(start_hour=start_hour, hours=hours, weight=365.0,
                              kind="representative")],
        generation={1: m(10), 2: m(5)}, technology_generation={1: m(3)},
        battery_charge={}, battery_discharge={}, battery_soc={},
        battery_technology_charge={1: m(1)}, battery_technology_discharge={1: m(2)},
        battery_technology_soc={1: m(4)},
        reservoir_level={2: m(100)}, reservoir_spillage={}, reservoir_pump={},
        curtailment=m(0.5), loss_load=m(0), demand=m(19),
    )


def _convert(ops, years=(2030, 2031), scenarios=None):
    return operation_from_julia(
        ops, generators=["Mainland/Gas", "Hydro"], technologies=["Mainland/Solar PV"],
        batteries=[], battery_technologies=["Li-ion"], years=list(years),
        steps_per_year=8760, scenarios=scenarios)


def test_units_take_the_dispatch_dataset_names():
    op = _convert([_op(2031, start_hour=8760 + 25)])
    assert op["days"] == {"year": [2031], "start_step": [24], "steps": [2],
                          "weight": [365.0], "kind": ["representative"]}
    y = op["years"][2031]
    # '/' becomes ' - '; a unit the master builds is 'Investment <technology>'
    assert set(y["generation"]) == {"Mainland - Gas", "Hydro", "Investment Mainland - Solar PV"}
    assert y["generation"]["Investment Mainland - Solar PV"][0, 0] == 3.0
    assert set(y["battery_charge"]) == {"Investment Li-ion"}
    assert set(y["reservoir_level"]) == {"Hydro"}
    assert y["demand"].shape == (2, 2)


def test_stochastic_master_keeps_each_scenario():
    op = _convert([_op(2030, scenario_idx=1), _op(2030, scenario_idx=2)],
                  scenarios=[("low", 0.4), ("high", 0.6)])
    assert "years" not in op
    assert op["scenarios"]["high"]["probability"] == 0.6
    assert set(op["scenarios"]["low"]["years"]) == {2030}
    assert op["days"]["scenario"] == ["low", "high"]


def test_myopic_years_are_kept_one_by_one_with_dates():
    store = {}
    add_operation(store, _convert([_op(2030)], years=[2030]), keep_years=[2030])
    add_operation(store, _convert([_op(2031, start_hour=49)], years=[2031, 2032]),
                  keep_years=[2031])
    assert sorted(store["years"]) == [2030, 2031]
    assert store["days"]["start_step"] == [0, 48]
    add_dates(store, datetime(2019, 1, 1), first_year=2030, step_hours=1)
    # The data's own calendar: the second year starts 8760 h after the first
    assert store["days"]["date"] == ["2019-01-01 00:00", "2020-01-03 00:00"]


def test_dates_skip_february_29():
    # Day 59 of a model year is 1 March, also in a leap year
    store = {"days": {"year": [2024], "start_step": [59]}}
    add_dates(store, datetime(2024, 1, 1), first_year=2024, step_hours=24)
    assert store["days"]["date"] == ["2024-03-01 00:00"]


def test_written_and_replaced_in_the_results_file(tmp_path):
    path = tmp_path / "r.h5"
    h5py.File(path, "w").close()
    store = {}
    add_operation(store, _convert([_op(2030)]))
    add_dates(store, datetime(2030, 1, 1), first_year=2030, step_hours=1)
    write_master_operation(path, store, step_hours=1)
    write_master_operation(path, store, step_hours=1)   # replaces, no error
    with h5py.File(path, "r") as f:
        g = f["master"]
        assert g.attrs["temporal_resolution_hours"] == 1
        assert list(g["days/year"][...]) == [2030]
        assert g["days/kind"][0].decode() == "representative"
        assert g["days/date"][0].decode() == "2030-01-01 00:00"
        y = g["year_2030"]
        assert y["generation/Investment Mainland - Solar PV"].attrs["units"] == "MW"
        assert y["battery_soc/Investment Li-ion"].attrs["units"] == "MWh"
        assert y["loss_load"].shape == (2, 2)
        assert "battery_spillage" not in y


def test_a_later_write_replaces_its_years_and_keeps_the_others(tmp_path):
    # A resumed myopic run writes the years it solved
    path = tmp_path / "r.h5"
    h5py.File(path, "w").close()
    first, later = {}, {}
    add_operation(first, _convert([_op(2030), _op(2031, start_hour=8761)]))
    add_dates(first, datetime(2030, 1, 1), first_year=2030, step_hours=1)
    write_master_operation(path, first, step_hours=1)
    add_operation(later, _convert([_op(2031, start_hour=8761 + 48)]))
    add_dates(later, datetime(2030, 1, 1), first_year=2030, step_hours=1)
    write_master_operation(path, later, step_hours=1)
    with h5py.File(path, "r") as f:
        g = f["master"]
        assert g["days/year"][...].tolist() == [2030, 2031]
        assert g["days/start_step"][...].tolist() == [0, 48]
        assert [d.decode() for d in g["days/date"][...]] == ["2030-01-01 00:00",
                                                            "2031-01-03 00:00"]
        assert {"year_2030", "year_2031"} <= set(g)


def test_nothing_written_without_operation(tmp_path):
    path = tmp_path / "r.h5"
    h5py.File(path, "w").close()
    write_master_operation(path, {}, step_hours=1)
    with h5py.File(path, "r") as f:
        assert "master" not in f


def test_adapter_reports_nothing_without_a_monolithic_model():
    from esfex.bridge.adapters import MasterProblemAdapter

    a = object.__new__(MasterProblemAdapter)
    a._jl_model, a.solver_method = None, "monolithic"
    assert a.master_operation() is None
    a._jl_model, a.solver_method = object(), "benders"
    assert a.master_operation() is None


@pytest.mark.julia
@pytest.mark.parametrize("planning_mode", ["perfect_foresight", "myopic"])
def test_master_only_run_keeps_and_writes_the_operation(tmp_path, planning_mode):
    sys.path.insert(0, "tests")
    from test_myopic_master_history import _system
    from test_runner import _make_esfex_config

    from esfex.config.schema import MasterProblemConfig, TemporalConfig
    from esfex.runner import Orchestrator

    sysc = _system("Island", tmp_path)
    cfg = _make_esfex_config(
        sysc, simulation_mode="development",
        temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720,
                                overlap_hours=0),
        master_problem=MasterProblemConfig(planning_mode=planning_mode))
    orch = Orchestrator(cfg, output_dir=tmp_path / "out")
    orch.run(years=2, master_only=True)
    y1, y2 = sorted(orch.master_solution["investments"])
    op = orch.master_solution["operation"]
    days = op["days"]
    assert sorted(set(days["year"])) == [y1, y2]
    assert len(days["date"]) == len(days["year"])
    for year in (y1, y2):
        rows = [i for i, y in enumerate(days["year"]) if y == year]
        # The days stand for the whole year
        assert sum(days["weight"][i] for i in rows) == pytest.approx(365.0)
        e = op["years"][year]
        steps = sum(days["steps"][i] for i in rows)
        assert e["demand"].shape == (1, steps)
        assert np.allclose(e["demand"], 60.0)
        # One node: every step balances
        supply = (sum(e["generation"].values()) + sum(e["battery_discharge"].values(), 0.0)
                  - sum(e["battery_charge"].values(), 0.0) + e["loss_load"])
        assert np.allclose(supply, e["demand"], atol=1e-4)
        # 50 MW of diesel cannot serve 60 MW alone: the master builds gas
        assert any(name.startswith("Investment") or "built" in name
                   for name, arr in e["generation"].items() if arr.sum() > 1e-6)
    with h5py.File(orch._hdf5_path, "r") as f:
        g = f["master"]
        assert sorted(set(g["days/year"][...].tolist())) == [y1, y2]
        assert set(g[f"year_{y1}"]["generation"]) == set(op["years"][y1]["generation"])
        assert np.allclose(g[f"year_{y2}/demand"][...], op["years"][y2]["demand"])
