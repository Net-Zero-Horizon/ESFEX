"""The initial RE share counts the renewables the first year has in service.

It took every configured renewable unit at its rated power: one past its
``life_time``, which the master and the dispatch retire, still counted, and a
unit counted the power it had when new. The share is year 0 of the RE target
path and the anchor of the first year's growth cap, so both stood too high.
"""

import sys

import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_runner import _make_esfex_config, _make_generator  # noqa: E402
from test_zones import _make_system_config, _make_technology  # noqa: E402

from esfex.config.schema import MasterProblemConfig, PenaltiesConfig, TemporalConfig  # noqa: E402
from esfex.runner import Orchestrator  # noqa: E402

DEMAND = np.full((24, 1), 80.0)


def _hydro(age, degradation=0.0, power=(40.0,), **kw):
    n = len(power)
    kw = {"life_time": [25] * n, "initial_age": [age] * n, **kw}
    return _make_generator("Old hydro", "Renewable", "Water", list(power),
                           degradation_rate=[degradation] * n, **kw)


def _orchestrator(tmp_path, hydro, nodes=1, **update):
    gas = _make_generator("Gas", "Non-renewable", "Gas", [150.0] * nodes,
                          degradation_rate=[0.0] * nodes)
    sysc = _make_system_config(num_nodes=nodes,
                               coords=[(21.0, -80.0 + i) for i in range(nodes)],
                               generators={"gas": gas, "hydro": hydro})
    return Orchestrator(_make_esfex_config(sysc.model_copy(update=update)),
                        output_dir=tmp_path)


def test_a_unit_past_its_lifetime_does_not_count(tmp_path):
    # 40 MW without a profile against 80 MW of demand
    share = lambda age: _orchestrator(tmp_path / str(age), _hydro(age)) \
        ._calculate_initial_re_penetration(DEMAND)  # noqa: E731
    assert share(24) == pytest.approx(0.5)
    # Its age reaches its lifetime: the first year has nothing of it
    assert share(25) == 0.0
    assert share(30) == 0.0


def test_a_unit_counts_the_power_its_age_leaves(tmp_path):
    orch = _orchestrator(tmp_path, _hydro(10, degradation=0.01))
    assert orch._calculate_initial_re_penetration(DEMAND) == pytest.approx(0.5 * 0.99 ** 10)


def test_life_extension_does_not_bring_it_back(tmp_path):
    """A unit the master may keep past its lifetime is in service only as
    far as the master pays for it: a decision of the plan, not what the
    system starts with (the master's own count of the existing renewables
    leaves it out too)."""
    orch = _orchestrator(tmp_path, _hydro(30), life_extension=True)
    assert orch._calculate_initial_re_penetration(DEMAND) == 0.0


def test_each_node_by_its_own_age(tmp_path):
    hydro = _hydro(0, power=(40.0, 40.0), initial_age=[30, 10])
    orch = _orchestrator(tmp_path, hydro, nodes=2)
    (_, power), = orch._existing_renewables(2)
    assert power == [0.0, 40.0]
    # No power at a node past the unit's own list (a development zone)
    (_, power), = orch._existing_renewables(3)
    assert power == [0.0, 40.0, 0.0]
    demand = np.full((24, 2), 80.0)
    assert orch._calculate_initial_re_penetration(demand) == pytest.approx(0.25)
    assert sum(orch._calculate_per_system_initial_re(demand).values()) == pytest.approx(0.25)


@pytest.mark.julia
def test_the_first_years_growth_cap_starts_from_what_is_in_service(tmp_path):
    """80 MW of demand, 40 MW of hydro past its lifetime, a target of 60 %
    in both years and a share that may grow 10 points a year. The share started at 50 %
    with the retired hydro in it, so the first year could reach 60 % and the
    master built 48 MW of wind; from 0 % it may reach 10 %: 8 MW."""
    demand = tmp_path / "demand.csv"
    np.savetxt(demand, np.full(8760, 80.0))
    gas = _make_generator("Gas", "Non-renewable", "Gas", [150.0], life_time=[40],
                          degradation_rate=[0.0], fuel_cost=[50.0])
    wind = _make_technology("wind_new", "Wind", 1, invest_cost=900000.0,
                            invest_max_power=500.0)
    sysc = _make_system_config(num_nodes=1, coords=[(21.0, -80.0)],
                               generators={"gas": gas, "hydro": _hydro(30)},
                               technologies={"wind_new": wind})
    sysc = sysc.model_copy(update={
        "demand_path": str(demand),
        "target_re_penetration_by_year": {2025: 0.6, 2026: 0.6},
        "min_annual_increment": 0.01, "max_annual_increment": 0.10,
        "penalties": PenaltiesConfig(loss_of_load=10000.0)})
    cfg = _make_esfex_config(
        sysc, simulation_mode="development",
        temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720,
                                overlap_hours=0),
        master_problem=MasterProblemConfig())
    orch = Orchestrator(cfg, output_dir=tmp_path / "out")
    orch.run(years=2, master_only=True)
    plan = orch.master_solution
    y1, y2 = sorted(plan["investments"])
    assert plan["re_targets"][y1] == pytest.approx(0.10)
    assert plan["re_targets"][y2] == pytest.approx(0.20)
    built = float(np.sum([np.sum(v) for k, v in plan["investments"][y1].items()
                          if k.startswith("tech_investment_power")]))
    assert built == pytest.approx(8.0, abs=0.01)
