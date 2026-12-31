"""A unit's ``risk_coefficient`` counts in its availability, in every hour.

The coefficient is the share of the year a unit is expected in service
despite the natural hazards. It entered the plan only through the capacity
adequacy rule (off by default) and never the dispatch, so a hazard changed
neither. It is now a factor on the availability of every unit, existing or
candidate, in the plan and in the dispatch, and the adequacy rule reads it
there instead of applying it apart.
"""

import sys

import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_runner import (  # noqa: E402
    _create_orchestrator,
    _make_esfex_config,
    _make_generator,
    _make_system_config,
)
from test_zones import _make_battery_technology, _make_technology  # noqa: E402

from esfex.bridge.converters import _share_per_bus, share_in_service  # noqa: E402
from esfex.config.schema import (  # noqa: E402
    BatteryConfig,
    MasterProblemConfig,
    PenaltiesConfig,
    TemporalConfig,
)
from esfex.utils.profiles import uniform_profile  # noqa: E402


def _battery(risk, power=(10.0, 10.0), **update):
    n = len(power)
    fields = dict(
        name="Li", type="Storage", fuel="None", rated_power=list(power),
        capacity=[4.0 * p for p in power], MaxChargePower=list(power),
        MaxDischargePower=list(power), life_time=[15] * n, initial_age=[0] * n,
        degradation_rate=[0.0] * n, efficiency_charge=[0.95] * n,
        efficiency_discharge=[0.95] * n, soc_initial=[0.5] * n, max_DoD=[0.9] * n,
        invest_cost=[0.0] * n, invest_max_power=[0.0] * n, inertia=[0.0] * n,
        maintenance_cost=[0.0] * n, decommissioning_cost=[0.0] * n, risk_coefficient=risk)
    return BatteryConfig(**{**fields, **update})


# ── the share per node and bus ──────────────────────────────────────────────

def test_the_share_of_a_unit_per_node():
    # One value holds at every node; no value is no risk
    assert share_in_service([0.9], [1.0, 2.0, 3.0], 3) == [0.9, 0.9, 0.9]
    assert share_in_service([], [1.0, 1.0], 2) == [1.0, 1.0]
    assert share_in_service([0.9, 0.8], [1.0, 1.0, 1.0], 3) == [0.9, 0.8, 1.0]
    # The Studio writes 0 at the nodes where a unit has no capacity
    assert share_in_service([0.9, 0.0], [5.0, 0.0], 2) == [0.9, 1.0]
    assert share_in_service([0.9, 0.0], np.array([5.0, 0.0]), 2) == [0.9, 1.0]


def test_the_share_follows_the_capacity_to_its_bus():
    assert _share_per_bus([0.9, 0.8], None) == [0.9, 0.8]
    assert _share_per_bus([0.9, 0.8], [0, 1, 1]) == [0.9, 0.8, 0.8]
    # Node 0's capacity is anchored at a bus of node 1, where the unit has none
    assert _share_per_bus([0.9, 1.0], [0, 1, 1], {0: 2}) == [0.9, 1.0, 0.9]


# ── what the dispatch gets ──────────────────────────────────────────────────

def _dispatch_input(cfg, cache=None, units_config=None, hours=4):
    from esfex.bridge.adapters import PowerSystemAdapter

    ps = PowerSystemAdapter(
        config=cfg, demand=np.full((hours, 2), 10.0), hours=hours, num_nodes=2,
        year=2025, base_year=2025, mode="economic_dispatch",
        availability_cache=cache or {}, units_config=units_config or {}, start_hour=0)
    ps._jl_input = ps._create_input()
    return ps._jl_input


@pytest.mark.julia
def test_the_dispatch_gets_every_unit_at_its_share():
    from esfex.bridge.converters import battery_availability_key
    from esfex.bridge.julia_setup import get_julia

    sun = uniform_profile(np.full(8760, 0.5), 2)
    gens = {
        # Two units share one profile: each has its own coefficient
        "pv_a": _make_generator("A", "Renewable", "Sun", [50.0, 80.0],
                                risk_coefficient=[0.9, 0.8]),
        "pv_b": _make_generator("B", "Renewable", "Sun", [50.0, 80.0]),
        # No profile; min_power at its rating
        "gas": _make_generator("Gas", "Non-renewable", "Gas", [100.0, 0.0],
                               min_power=[1.0, 0.0], risk_coefficient=[0.75, 0.0]),
    }
    bats = {"li": _battery([0.6]),
            "profile": _battery([0.6, 0.5], availability_file="bat.csv")}
    cfg = _make_esfex_config(_make_system_config(generators=gens, batteries=bats))
    inp = _dispatch_input(cfg, {"pv_a": sun, "pv_b": sun,
                                battery_availability_key("profile"): sun})
    a, b, gas = (np.asarray(g.availability) for g in inp.generators)
    np.testing.assert_allclose(a, np.tile([0.45, 0.40], (4, 1)))
    np.testing.assert_array_equal(b, 0.5)
    np.testing.assert_allclose(gas, np.tile([0.75, 1.0], (gas.shape[0], 1)))
    # The units out of service have no minimum output either
    np.testing.assert_allclose(inp.generators[2].min_power, [0.75, 0.0])

    power = get_julia().seval(
        "b -> [ESFEX.storage_availability(b.availability, 1, k) for k in 1:2]")
    np.testing.assert_allclose(power(inp.batteries[0]), [0.6, 0.6])      # no profile
    np.testing.assert_allclose(power(inp.batteries[1]), [0.3, 0.25])


@pytest.mark.julia
def test_the_dispatch_gets_built_technologies_at_their_share():
    from esfex.bridge.julia_setup import get_julia

    cfg = _make_esfex_config(_make_system_config())
    units = {
        "inv_wind": {"type": "Renewable", "fuel": "Wind", "rated_power": [40.0, 0.0],
                     "Availability": "wind.csv", "risk_coefficient": [0.9, 0.0]},
        "inv_li": {"_type": "battery", "type": "Storage", "capacity": [40.0, 0.0],
                   "MaxChargePower": [10.0, 0.0], "risk_coefficient": [0.8, 0.0]},
    }
    inp = _dispatch_input(cfg, {"wind.csv": uniform_profile(np.full(8760, 0.5), 2)}, units)
    wind = [g for g in inp.generators if str(g.fuel) == "Wind"]
    assert len(wind) == 1
    np.testing.assert_allclose(np.asarray(wind[0].availability)[:, 0], 0.45)
    (li,) = inp.batteries
    assert get_julia().seval("b -> ESFEX.storage_availability(b.availability, 3, 1)")(li) == \
        pytest.approx(0.8)


@pytest.mark.julia
def test_candidates_get_their_share():
    from esfex.bridge.converters import (
        convert_battery_technology_config,
        convert_technology_config,
    )
    from esfex.bridge.julia_setup import get_julia

    pv = _make_technology("PV", "Sun", 2).model_copy(update={"risk_coefficient": [0.9, 0.8]})
    jl = convert_technology_config(pv, uniform_profile(np.full(24, 0.5), 2), bus_to_node=[0, 1, 1])
    np.testing.assert_allclose(np.asarray(jl.availability), np.tile([0.45, 0.4, 0.4], (24, 1)))
    li = _make_battery_technology("Li", 2).model_copy(update={"risk_coefficient": [0.9, 0.8]})
    jl = convert_battery_technology_config(li, bus_to_node=[0, 1, 1])
    at = get_julia().seval(
        "b -> [ESFEX.storage_availability(b.availability, 1, k) for k in 1:3]")
    np.testing.assert_allclose(at(jl), [0.9, 0.8, 0.8])


# ── the runs ────────────────────────────────────────────────────────────────

def _run(tmp_path, name, demand_mw, generators, technologies=None, mode="economic_dispatch",
         unit_commitment=False, **switches):
    from test_zones import _make_system_config as _with_technologies

    from esfex.runner import Orchestrator

    demand = tmp_path / "demand.csv"
    np.savetxt(demand, np.full(8760, demand_mw))
    sysc = _with_technologies(num_nodes=1, coords=[(21.0, -80.0)], generators=generators,
                              technologies=technologies or {})
    sysc = sysc.model_copy(update={"demand_path": str(demand),
                                   "penalties": PenaltiesConfig(loss_of_load=10000.0),
                                   **switches})
    cfg = _make_esfex_config(
        sysc, simulation_mode=mode, unit_commitment=unit_commitment,
        temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720, overlap_hours=0),
        master_problem=MasterProblemConfig(representative_days=1))
    (result,) = Orchestrator(cfg, output_dir=tmp_path / name).run(years=1, keep_arrays=True)
    return result


@pytest.mark.julia
@pytest.mark.parametrize("unit_commitment", [False, True])
def test_the_dispatch_holds_a_unit_to_its_share(tmp_path, unit_commitment):
    """100 MW in service 80 % of the time against 90 MW: 80 MW are served. The
    unit runs at its rating only (min_power 1), which its units out of service
    must not turn into a unit that can never run."""
    gas = _make_generator("Gas", "Non-renewable", "Gas", [100.0], min_power=[1.0],
                          degradation_rate=[0.0], initial_age=[0], risk_coefficient=[0.8])
    r = _run(tmp_path, f"uc{unit_commitment}", 90.0, {"gas": gas},
             unit_commitment=unit_commitment)
    np.testing.assert_allclose(np.asarray(r.gen_output).sum(axis=(0, 1)), 80.0, atol=1e-4)
    np.testing.assert_allclose(np.asarray(r.load_shed_array).sum(axis=0), 10.0, atol=1e-4)


@pytest.mark.julia
@pytest.mark.parametrize("rule", [False, True])
def test_the_plan_builds_for_the_share_in_service(tmp_path, rule):
    """80 MW of load on a technology in service 80 % of the time take 100 MW.
    The adequacy rule, with a margin of 1, asks the same 100 MW: with the
    coefficient applied twice it would ask 125."""
    gas = _make_technology("Gas", "Gas", 1, tech_type="Non-renewable", invest_cost=50000.0)
    gas = gas.model_copy(update={"risk_coefficient": [0.8], "degradation_rate": [0.0]})
    r = _run(tmp_path, f"rule{rule}", 80.0, {}, {"gas": gas}, mode="development",
             planning_reserve=rule, reserve_margin=1.0, operating_reserve=False)
    assert r.investments["tech_investment_power_0_0"] == pytest.approx(100.0, abs=1e-3)
    # The dispatch serves the load with what the plan built
    assert float(np.max(r.load_shed_array)) == pytest.approx(0.0, abs=1e-3)


def test_the_renewable_share_counts_the_share_in_service(tmp_path):
    """The initial renewable share and what a year's fleet can deliver."""
    gens = {"solar": _make_generator("Solar", "Renewable", "Sun", [100.0, 100.0],
                                     degradation_rate=[0.0, 0.0],
                                     risk_coefficient=[0.5, 1.0])}
    orch = _create_orchestrator(_make_esfex_config(_make_system_config(generators=gens)), tmp_path)
    orch._availability_cache = {k: np.full((8760, 2), 0.5) for k in orch.primary_system.generators}
    demand = np.full((8760, 2), 100.0)
    assert orch._calculate_initial_re_penetration(demand) == pytest.approx(0.375)
    fleet = {k: {"type": "Renewable", "rated_power": [100.0, 100.0], "risk_coefficient": [0.5, 1.0]}
             for k in orch.primary_system.generators}
    assert orch._estimate_achievable_re(fleet, demand) == pytest.approx(0.375)
    ((_, _, _, capacity),) = orch._master_re_profiles_with_capacity(1)
    assert capacity == pytest.approx(150.0)
