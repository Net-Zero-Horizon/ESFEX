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
from test_runner import (  # noqa: E402
    _make_esfex_config,
    _make_generator,
)
from test_runner import (
    _make_system_config as _runner_system,
)
from test_zones import _make_system_config, _make_technology  # noqa: E402

from esfex.config.schema import (  # noqa: E402
    MasterProblemConfig,
    MetaNetworkConfig,
    PenaltiesConfig,
    TemporalConfig,
)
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


# ---------------------------------------------------------------------------
# What a node sends to the others counts; a reservoir counts its water
# ---------------------------------------------------------------------------

def test_a_nodes_surplus_serves_the_rest_of_the_system(tmp_path):
    """60 MW of hydro at a node of 20 MW of demand, in a system of 80 MW.
    Each node's renewables counted up to its own demand: 20 MW, 25 %."""
    orch = _orchestrator(tmp_path, _hydro(0, power=(60.0, 0.0)), nodes=2)
    demand = np.tile([20.0, 60.0], (24, 1))
    assert orch._calculate_initial_re_penetration(demand) == pytest.approx(0.75)
    # The excess over the demand of the whole system, hour by hour, is lost
    demand[:12] = [10.0, 20.0]
    assert orch._calculate_initial_re_penetration(demand) == pytest.approx(
        (30.0 + 60.0) / (30.0 + 80.0))
    # The share the dispatch's target is capped at counts the same way
    units = {k: {"type": g.type, "rated_power": list(g.rated_power)}
             for k, g in orch.primary_system.generators.items()}
    assert orch._estimate_achievable_re(units, demand) == pytest.approx(90.0 / 110.0)


def _two_systems(tmp_path, power, **kw):
    systems = {}
    for name, mw in power.items():
        s = _make_system_config(num_nodes=1, coords=[(21.0, -80.0)],
                                generators={"hydro": _hydro(0, power=(mw,), **kw)})
        systems[name] = s.model_copy(update={"name": name})
    cfg = _make_esfex_config(next(iter(systems.values())), systems=systems,
                             meta_network=MetaNetworkConfig(systems=list(systems)))
    return Orchestrator(cfg, output_dir=tmp_path)


def test_a_systems_surplus_is_not_the_other_systems_share(tmp_path):
    orch = _two_systems(tmp_path, {"A": 60.0, "B": 0.0})
    demand = np.tile([20.0, 60.0], (24, 1))
    assert orch._calculate_per_system_initial_re(demand) == {"A": 1.0, "B": 0.0}
    # The run's share: the systems' energy over all the demand
    assert orch._calculate_initial_re_penetration(demand) == pytest.approx(0.25)


def _reservoir(power, **kw):
    return _hydro(0, power=power,
                  reservoir_capacity=[1000.0 * (p > 0) for p in power],
                  reservoir_turbine_efficiency=[0.8] * len(power), **kw)


def test_a_reservoir_counts_the_energy_of_its_water(tmp_path):
    """50 MW with an inflow of 10 MW-eq and a turbine of 80 %: 8 MW, not 50."""
    orch = _orchestrator(tmp_path, _reservoir((50.0,)))
    key = next(k for k in orch.primary_system.generators if k.endswith("hydro"))
    # The reservoir moves the water of the first hours to the others
    orch._inflow_cache = {key: np.repeat([[40.0], [0.0]], [6, 18], axis=0)}
    assert orch._calculate_initial_re_penetration(DEMAND) == pytest.approx(8.0 / 80.0)
    # More water than the turbines take in the year: their power
    orch._inflow_cache = {key: np.full((24, 1), 100.0)}
    assert orch._calculate_initial_re_penetration(DEMAND) == pytest.approx(50.0 / 80.0)
    # Without an inflow the model gives it none
    orch._inflow_cache = {}
    assert orch._calculate_initial_re_penetration(DEMAND) == 0.0


@pytest.mark.parametrize("two_systems", [False, True])
def test_a_reservoir_counts_the_water_of_those_above_it(tmp_path, two_systems):
    """The upper reservoir discharges into the lower one. The merge of a run
    renamed the units and not the name the upper one discharges into, so the
    lower one got no water from it, in the model either."""
    nodes = 1 if two_systems else 2
    gens = {
        "up": _reservoir((50.0,) + (0.0,) * (nodes - 1), cascade_downstream="Lower")
        .model_copy(update={"name": "Upper"}),
        "low": _reservoir((0.0,) * (nodes - 1) + (50.0,)).model_copy(update={"name": "Lower"})}
    system = _make_system_config(num_nodes=nodes, generators=gens,
                                 coords=[(21.0, -80.0 + i) for i in range(nodes)])
    a = system.model_copy(update={"name": "A"})
    systems = {"A": a, "B": system.model_copy(update={"name": "B"})} if two_systems else {"A": a}
    orch = Orchestrator(_make_esfex_config(
        a, systems=systems, meta_network=MetaNetworkConfig(systems=list(systems))),
        output_dir=tmp_path)
    merged = orch.primary_system.generators
    for key, gen in merged.items():
        if key.endswith("up"):
            assert gen.cascade_downstream == merged[key[:-2] + "low"].name
    orch._inflow_cache = {k: np.full((24, 2), 10.0) for k in merged if k.endswith("up")}
    # The same water passes both turbines of each system
    assert list(orch._reservoir_energy(24, 2).values()) == pytest.approx(
        [10.0 * 24 * 0.8] * 2 * len(systems))


@pytest.mark.julia
def test_the_growth_cap_leaves_the_existing_renewables_running(tmp_path):
    """The hydro of a node serves another. With the share of 25 % its own
    demand gave it, a cap of one point a year held the first year to 26 %
    and curtailed hydro the system already had."""
    demand = tmp_path / "demand.csv"
    np.savetxt(demand, np.tile([20.0, 60.0], (8760, 1)), delimiter=",")
    gas = _make_generator("Gas", "Non-renewable", "Gas", [150.0, 150.0],
                          life_time=[40, 40], degradation_rate=[0.0, 0.0],
                          fuel_cost=[50.0, 50.0])
    base = _runner_system(num_nodes=2, generators={
        "gas": gas, "hydro": _hydro(0, power=(60.0, 0.0), fuel_cost=[0.0, 0.0])})
    sysc = base.model_copy(update={
        "demand_path": str(demand), "target_re_penetration": 0.0,
        "min_annual_increment": 0.0, "max_annual_increment": 0.01,
        "penalties": PenaltiesConfig(loss_of_load=10000.0)})
    cfg = _make_esfex_config(
        sysc, simulation_mode="development",
        temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720,
                                overlap_hours=0),
        master_problem=MasterProblemConfig())
    orch = Orchestrator(cfg, output_dir=tmp_path / "out")
    orch.run(years=1, master_only=True)
    shares, = orch._plan_re_share.values()
    assert shares[2024] == pytest.approx(0.75)        # the initial share
    assert shares[2025] == pytest.approx(0.75, abs=0.005)
