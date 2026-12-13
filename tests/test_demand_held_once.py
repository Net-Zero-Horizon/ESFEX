"""A run holds the demand once.

The base demand, the EV demand and their total were three arrays
[hours × nodes] for the whole run. Without EVs the EV demand is zero and the
total is the base demand: one array of content was held three times.
"""

import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, "tests")
from test_runner import _make_esfex_config, _make_system_config  # noqa: E402

from esfex.config.schema import (  # noqa: E402
    DevelopmentZoneConfig,
    GeoCoordinate,
    TemporalConfig,
)
from esfex.runner import Orchestrator, demand_with_nodes, zero_demand  # noqa: E402

H = 8760


class _AtMaster(Exception):
    pass


def _owner(arr):
    """The array that holds *arr*'s values."""
    while isinstance(arr.base, np.ndarray):
        arr = arr.base
    return arr


def _run_to_master(tmp_path, monkeypatch, ev=None, **update):
    """The run's demand when the master starts: the orchestrator and the
    horizon demand the master is given."""
    demand = tmp_path / "demand.csv"
    np.savetxt(demand, np.full(H, 50.0))
    sysc = _make_system_config(num_nodes=1).model_copy(
        update={"demand_path": str(demand), **update})
    cfg = _make_esfex_config(sysc, simulation_mode="development",
                             temporal=TemporalConfig(resolution_hours=1))
    orch = Orchestrator(cfg, output_dir=tmp_path / "out")
    seen = {}

    def master(self, years_range, demand, hours, num_nodes, ev_demand=None, total_demand=None):
        seen["total"] = total_demand
        raise _AtMaster

    if ev is not None:
        monkeypatch.setattr(Orchestrator, "_generate_ev_demand", ev)
    monkeypatch.setattr(Orchestrator, "_solve_master_problem", master)
    with pytest.raises(_AtMaster):
        orch.run(years=2)
    return orch, seen["total"]


def test_zero_demand_is_one_value():
    z = zero_demand(H, 136)
    assert z.shape == (H, 136) and not z.any()
    assert _owner(z).nbytes == 8
    assert not z.flags.writeable


def test_more_nodes_without_demand():
    d = np.arange(6.0).reshape(3, 2)
    wide = demand_with_nodes(d, 2)
    assert wide.tolist() == [[0, 1, 0, 0], [2, 3, 0, 0], [4, 5, 0, 0]]
    z = demand_with_nodes(zero_demand(3, 2), 2)
    assert z.shape == (3, 4) and _owner(z).nbytes == 8


def test_without_evs_the_demand_is_one_array(tmp_path, monkeypatch):
    orch, total = _run_to_master(tmp_path, monkeypatch)
    assert total.shape == (2 * H, 1) and float(total.mean()) == pytest.approx(50.0)
    # The total is the base demand itself, and the EV demand holds nothing
    assert _owner(total) is _owner(orch._base_demand)
    assert orch._ev_demand.shape == total.shape and not orch._ev_demand.any()
    assert _owner(orch._ev_demand).nbytes == 8


def test_zone_nodes_keep_the_demand_one_array(tmp_path, monkeypatch):
    zone = DevelopmentZoneConfig(name="z", technology="Solar", polygon=[
        GeoCoordinate(latitude=21.0, longitude=-80.0),
        GeoCoordinate(latitude=21.0, longitude=-79.9),
        GeoCoordinate(latitude=21.1, longitude=-80.0)])
    orch, total = _run_to_master(tmp_path, monkeypatch, development_zones=[zone])
    assert total.shape == (2 * H, 2)
    assert float(total[:, 0].mean()) == pytest.approx(50.0) and not total[:, 1].any()
    assert _owner(total) is _owner(orch._base_demand)
    assert orch._ev_demand.shape == total.shape
    assert _owner(orch._ev_demand).nbytes == 8


def test_ev_demand_is_kept_and_the_master_plans_with_it(tmp_path, monkeypatch):
    from esfex.config.schema import EVCategoryConfig

    def ev(self, num_nodes, total_hours, **kw):
        return (np.full((total_hours, num_nodes), 10.0),
                pd.DataFrame({"Node_1_car": np.full(total_hours, 10.0)}), pd.DataFrame())

    orch, total = _run_to_master(
        tmp_path, monkeypatch, ev=ev,
        ev_categories={"car": EVCategoryConfig(
            battery_capacity=60.0, charging_power=7.0, v2g_power=7.0,
            v2g_participation=0.2, efficiency_charge=0.9,
            efficiency_discharge=0.9, min_soc=0.2)},
        ev_quantity={"car": [1000]})
    assert float(total.mean()) == pytest.approx(60.0)
    assert float(orch._base_demand.mean()) == pytest.approx(50.0)
    assert float(orch._ev_demand.mean()) == pytest.approx(10.0)


def test_ev_demand_without_ev_optimization_is_added(tmp_path, monkeypatch):
    # An EV demand without the dispatch's EV model (no charging profiles)
    def ev(self, num_nodes, total_hours, **kw):
        return np.full((total_hours, num_nodes), 10.0), None, None

    orch, total = _run_to_master(tmp_path, monkeypatch, ev=ev)
    assert float(total.mean()) == pytest.approx(60.0)
    assert _owner(total) is not _owner(orch._base_demand)
    assert float(orch._base_demand.mean()) == pytest.approx(50.0)


def test_the_masters_demand_is_released_after_the_master(tmp_path, monkeypatch):
    """With EVs the master plans with base + EV, an array of its own that
    the dispatch does not read: it lived until the run ended."""
    import weakref

    from esfex.config.schema import EVCategoryConfig

    def ev(self, num_nodes, total_hours, **kw):
        return (np.full((total_hours, num_nodes), 10.0),
                pd.DataFrame({"Node_1_car": np.full(total_hours, 10.0)}), pd.DataFrame())

    demand = tmp_path / "demand.csv"
    np.savetxt(demand, np.full(H, 50.0))
    sysc = _make_system_config(num_nodes=1).model_copy(update={
        "demand_path": str(demand),
        "ev_categories": {"car": EVCategoryConfig(
            battery_capacity=60.0, charging_power=7.0, v2g_power=7.0,
            v2g_participation=0.2, efficiency_charge=0.9,
            efficiency_discharge=0.9, min_soc=0.2)},
        "ev_quantity": {"car": [1000]}})
    cfg = _make_esfex_config(sysc, simulation_mode="development",
                             temporal=TemporalConfig(resolution_hours=1))
    orch = Orchestrator(cfg, output_dir=tmp_path / "out")
    seen = {}
    year_demand = Orchestrator._extract_year_demand

    def master(self, years_range, demand, hours, num_nodes, ev_demand=None, total_demand=None):
        seen["master"] = weakref.ref(_owner(total_demand))
        return {}, {}, {}, {}

    def dispatch_year(self, full_demand, year_idx, hours_per_year=H):
        if "master" in seen:      # the first year's dispatch
            seen["alive"] = seen["master"]() is not None
            raise _AtMaster
        return year_demand(self, full_demand, year_idx, hours_per_year)

    monkeypatch.setattr(Orchestrator, "_generate_ev_demand", ev)
    monkeypatch.setattr(Orchestrator, "_solve_master_problem", master)
    monkeypatch.setattr(Orchestrator, "_extract_year_demand", dispatch_year)
    with pytest.raises(_AtMaster):
        orch.run(years=1)
    assert seen["alive"] is False
