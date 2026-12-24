"""Primary energy across rolling-horizon windows and with the electrolyzers.

- Fuel shipped in a window's committed steps that arrives after the commit
  point was paid and never delivered: the next window started from the tank
  levels only, so a route-fed node was short at the start of every window.
- Each window counted its supply periods from its own first step, with a
  whole quota for each: windows that keep a number of steps that is not a
  multiple of the period (48 h keeping 42, 24 h periods) took a period's
  quota twice.
- The dispatch electrolyzers' hydrogen never reached the primary-energy
  ``Hydrogen`` tank (they were a plain load); a hydrogen-fuelled unit ran on
  fuel supply or shortfall instead.
- Fuel left in the tanks at a window's end was worth its price, so buying it
  to store it cost nothing and what was bought was the solver's choice.
"""

import sys
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

sys.path.insert(0, "tests")


def _route_adapter(offset, init_levels=None, arrivals=None):
    """48 steps, node 1 supplies, node 2 (no tank) has 10/day of demand and
    is fed over a 100 km route with 1 day of transit."""
    from esfex.bridge.adapters import PrimaryEnergyAdapter

    return PrimaryEnergyAdapter(
        year=2025, base_year=2025, hours=48, num_nodes=2,
        fuels_config={"Gas": {
            "max_availability": [87600.0, 0.0], "storage_capacity": [100.0, 0.0],
            "initial_storage_level": [0.0, 0.0], "import_cost": [0.0, 0.0],
            "transport_transit_days_per_100km": 1.0}},
        non_electric_demand={"Industrial_Gas": {"fuel": "Gas", "demand": [0.0, 3650.0]}},
        infrastructure_config={}, transport_distances=[[0.0, 100.0], [100.0, 0.0]],
        generators=[],
        fuels_definition={"Gas": {"price_base": 10.0, "energy_content": 10.0}},
        penalties_config={"loss_of_fuel_supply": 1000.0, "non_electric_demand_loss": 300.0},
        primary_energy_resolution=24, mode="economic_dispatch",
        transport_routes=[{"route_id": "r", "from_node": 0, "to_node": 1,
                           "distance_km": 100.0, "fuel_params": {"Gas": {"capacity": 50.0}}}],
        year_hour_offset=offset, initial_storage_levels=init_levels,
        scheduled_arrivals=arrivals,
    )


def _solve_block(adapter):
    """Build the adapter's block in its own model and minimise its cost."""
    from esfex.bridge.julia_setup import get_julia

    jl = get_julia()
    jl.seval("using JuMP")
    model = jl.seval("""let m = ESFEX.solver_model(ESFEX.create_optimizer(solver_name = "highs"))
        JuMP.set_silent(m); m end""")
    adapter.create_variables(model)
    jl._pe_m = model
    jl._pe_terms = adapter.get_objective_terms()
    jl.seval("JuMP.@objective(_pe_m, Min, sum(values(_pe_terms))); JuMP.optimize!(_pe_m)")
    assert str(jl.seval("JuMP.termination_status(_pe_m)")) == "OPTIMAL"


@pytest.mark.julia
def test_fuel_in_transit_reaches_the_next_window():
    """Default rolling horizon (48 h window, 24 h kept) and 1 day of transit:
    day 1's shipment is on the road at the commit point and reaches the next
    window; node 2 was short on the first day of every window."""
    from esfex.bridge.julia_setup import get_julia

    jl = get_julia()
    levels, arrivals, short_day1 = None, None, []
    for w in range(4):
        pe = _route_adapter(24 * w, levels, arrivals)
        _solve_block(pe)
        jl._pe_vars = pe._jl_vars
        short_day1.append(float(jl.seval(
            'JuMP.value(_pe_vars.ne_demand_shortfall_periodic[("Gas", "Industrial")][2, 1])')))
        levels = pe.get_final_storage_levels(step=24)
        arrivals = pe.get_in_transit_arrivals(step=24)
        # 10 units reach node 2's tank during the next day
        assert arrivals["Gas"].shape == (2, 24)
        assert arrivals["Gas"].sum() == pytest.approx(10.0, abs=1e-6)
    assert short_day1[0] == pytest.approx(10.0, abs=1e-6)   # nothing on the way yet
    assert short_day1[1:] == pytest.approx([0.0] * 3, abs=1e-6)


@pytest.mark.julia
def test_a_window_that_starts_inside_a_period_shares_its_quota():
    """48 h windows keeping 42 h, 24 h periods. Node 2 wants 100 a day over a
    route of 24 a day: each calendar day ships 24, whichever of its steps a
    window ships them in. The second day's 24 could leave by step 42 and the
    next window, which starts there, shipped another 24 from step 43 on."""
    from esfex.bridge.adapters import PrimaryEnergyAdapter
    from esfex.runner import _merge_pe_windows

    keep, windows = 42, []
    levels = arrivals = quota = None
    for w in range(4):
        pe = PrimaryEnergyAdapter(
            year=2025, base_year=2025, hours=48, num_nodes=2,
            fuels_config={"Gas": {
                "max_availability": [87600.0, 0.0], "storage_capacity": [1000.0, 0.0],
                "initial_storage_level": [0.5, 0.0], "import_cost": [0.0, 0.0]}},
            non_electric_demand={"Industrial_Gas": {"fuel": "Gas", "demand": [0.0, 36500.0]}},
            infrastructure_config={}, transport_distances=[[0.0, 100.0], [100.0, 0.0]],
            generators=[],
            fuels_definition={"Gas": {"price_base": 10.0, "energy_content": 10.0}},
            penalties_config={"loss_of_fuel_supply": 1000.0, "non_electric_demand_loss": 300.0},
            primary_energy_resolution=24, mode="economic_dispatch",
            transport_routes=[{"route_id": "r", "from_node": 0, "to_node": 1,
                               "distance_km": 100.0, "fuel_params": {"Gas": {"capacity": 24.0}}}],
            year_hour_offset=keep * w, initial_storage_levels=levels,
            scheduled_arrivals=arrivals, period_quota_carry=quota,
        )
        _solve_block(pe)
        windows.append((pe.get_results(keep_steps=keep), 48, keep))
        levels = pe.get_final_storage_levels(step=keep)
        arrivals = pe.get_in_transit_arrivals(step=keep)
        quota = pe.get_period_quota_carry(step=keep)
        if w < 3:
            # The next window starts inside a day: what the route has left of it
            assert quota["transport"]["Gas"].shape == (1,)
    assert quota == {}      # 4 x 42 steps end with a day
    merged = _merge_pe_windows(windows, 24)
    np.testing.assert_allclose(merged["transport_flows"]["Gas"], np.full((1, 7), 24.0), atol=1e-6)
    np.testing.assert_allclose(merged["total_ne_demand_satisfied"]["Gas"], np.full(7, 24.0),
                               atol=1e-6)


def test_runner_hands_fuel_in_transit_to_the_next_window(tmp_path):
    """_solve_window passes the previous window's fuel in transit and the
    quota left of the supply period in progress to the
    primary-energy block and stores what is in transit at the commit point."""
    from esfex.config.schema import PrimaryEnergySourceConfig
    from esfex.runner import Orchestrator, SimulationState
    from test_runner import _make_esfex_config, _make_system_config  # noqa: E402

    two = [0.0, 0.0]
    sys_cfg = _make_system_config().model_copy(update={"primary_energy_sources": {
        "Gas": PrimaryEnergySourceConfig(
            name="Gas", unit="t", max_availability=[100.0, 0.0], import_cost=two,
            storage_capacity=two, initial_storage_level=two,
            transport_cost=0.0, transport_losses=0.0)}})
    orch = Orchestrator(_make_esfex_config(sys_cfg), output_dir=tmp_path)
    orch._availability_cache, orch._inflow_cache = {}, {}
    orch.state = SimulationState(year=2025, base_year=2025, units_config={})
    orch._gen_names, orch._bat_names = [], []
    ps = MagicMock()
    ps.solve.return_value = 1
    ps.get_solution_values.return_value = {"objective": 0.0, "status": "OPTIMAL"}
    pe = MagicMock()
    pe.get_results.return_value = None
    pe.get_final_storage_levels.return_value = {"Gas": {0: 1.0, 1: 0.0}}
    in_transit = {"Gas": np.ones((2, 3))}
    pe.get_in_transit_arrivals.return_value = in_transit
    quota = {"supply": {"Gas": np.array([-1.0, 0.0])}}
    pe.get_period_quota_carry.return_value = quota
    earlier = {"Gas": np.full((2, 5), 2.0)}
    earlier_quota = {"supply": {"Gas": np.array([3.0, 0.0])}}
    with patch("esfex.runner.PowerSystemAdapter", return_value=ps), \
            patch("esfex.runner.PrimaryEnergyAdapter", return_value=pe) as pe_cls:
        res = orch._solve_window(
            year=2025, window=1, demand=np.ones((6, 2)), hours=6, num_nodes=2,
            boundary_conditions={"pe_in_transit": earlier,
                                 "pe_period_quota": earlier_quota}, keep_hours=4)
    assert pe_cls.call_args.kwargs["scheduled_arrivals"] is earlier
    assert pe_cls.call_args.kwargs["period_quota_carry"] is earlier_quota
    assert pe_cls.call_args.kwargs["keep_steps"] == 4
    pe.get_period_quota_carry.assert_called_once_with(step=4)
    assert res["boundary_conditions"]["pe_period_quota"] is quota
    pe.get_in_transit_arrivals.assert_called_once_with(step=4)
    pe.get_final_storage_levels.assert_called_once_with(step=4)
    assert res["boundary_conditions"]["pe_in_transit"] is in_transit


@pytest.mark.julia
@pytest.mark.parametrize("supply, end_level", [(300.0, 250.0), (200.0, 90.0)])
def test_a_year_buys_the_fuel_it_burns(tmp_path, supply, end_level):
    """Four days in 48 h windows that keep 42: the tank is back at its initial
    level at the end, a fuel with a source and a tank but no user is not
    bought, and the reported cost is that of the fuel burnt. With less supply
    than use the tank gives the rest, no load is shed and the price of the
    missing stock is not in the results."""
    from test_results_hdf5_fixes import _rolling_orch
    from test_runner import _make_generator, _make_system_config

    from esfex.config.schema import FuelConfig, PrimaryEnergySourceConfig

    def source(name, per_day, tank):
        return PrimaryEnergySourceConfig(
            name=name, unit="t", max_availability=[365.0 * per_day, 0.0],
            import_cost=[0.0, 0.0], storage_capacity=[tank, 0.0],
            initial_storage_level=[0.5, 0.0], min_storage_level=0.0)

    hours = 96
    orch = _rolling_orch(tmp_path, hours=hours)
    gas = _make_generator("Gas", "Non-renewable", "Gas", [100.0, 0.0])
    sysc = _make_system_config(generators={"gas": gas}).model_copy(update={
        "primary_energy_sources": {"Gas": source("Gas", supply, 500.0),
                                   "Idle": source("Idle", 40.0, 100.0)},
        "fuels": {f: FuelConfig(name=f, unit="t", emission_factor=0.2, energy_content=10.0,
                                price_base=30.0) for f in ("Gas", "Idle")}})
    orch.config.systems[sysc.name] = sysc
    orch.primary_system = sysc
    orch.config.enable_primary_energy = True
    orch._availability_cache, orch._inflow_cache = {}, {}
    orch._gen_names, orch._bat_names, orch._num_nodes = [], [], 2
    t = orch.config.temporal
    t.rolling_horizon_hours, t.overlap_hours, t.primary_energy_resolution = 48, 6, 24
    # 45 MW at 4.5 MWh per unit: 240 units a day
    demand = np.column_stack([np.full(hours, 45.0), np.zeros(hours)])
    yr = orch._run_operational_dispatch(
        year=2025, year_idx=0, num_years=1, demand=demand, hours=hours,
        num_nodes=2, units_config=orch._gather_units())
    pe, costs = yr.primary_energy, yr.cost_breakdown
    burnt = 4 * 240.0
    bought = np.sum(pe["total_fuel_supply"]["Gas"])
    level = np.sum(pe["final_storage_levels"]["Gas"])
    assert yr.load_shed == pytest.approx(0.0, abs=1e-6)
    assert level == pytest.approx(end_level, abs=1e-3)
    assert bought == pytest.approx(burnt + level - 250.0, abs=1e-3)
    assert np.sum(pe["total_fuel_supply"]["Idle"]) == pytest.approx(0.0, abs=1e-6)
    assert np.sum(pe["final_storage_levels"]["Idle"]) == pytest.approx(50.0, abs=1e-6)
    assert costs["pe_supply_cost"] == pytest.approx(30.0 * burnt, rel=1e-6)
    parts = sum(v for k, v in costs.items() if k not in (
        "total", "v2g_compensation", "pe_electrolyzer_cost", "operating_budget_excess"))
    assert yr.objective == pytest.approx(parts, rel=1e-6)


@pytest.mark.julia
def test_electrolyzer_hydrogen_feeds_the_hydrogen_tank():
    """Step 1: sun for the load and a 50 MW electrolyzer. Step 2: no sun, a
    hydrogen turbine serves the 5 MW load on the electrolyzer's hydrogen,
    with no hydrogen supply and no shortfall (coupled by the adapter)."""
    from types import SimpleNamespace

    from esfex.bridge.julia_setup import get_julia

    jl = get_julia()
    jl.seval("using JuMP")
    ps_model, ps_vars, ps_input = jl.seval("""
        let H = 2, z = [0.0]
            gen(name, type, fuel, rated, avail) = GeneratorConfig(
                name, type, fuel, [rated], z, [0.5], [0.4], [1.0], [1.0], z, z, z,
                z, z, z, z, z, avail, false, [30.0], z, z, z, 50.0, "AC",
                z, z, z, z, zeros(H, 1), z, z, z, z, false, z, z, z)
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            elz = ElectrolyzerConfig([50.0], [0.65], [0.65], 50.0, [0.0], [0.0],
                                     z, z, z, [1.0e-9], 0.0, [20.0])
            input = PowerSystemInput(
                name = "h2", year = 2025, network = net,
                generators = [gen("PV", "Renewable", "Sun", 60.0, reshape([1.0, 0.0], H, 1)),
                              gen("H2GT", "Non-renewable", "Hydrogen", 10.0, ones(H, 1))],
                batteries = BatteryConfig[], demand = fill(5.0, H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                electrolyzers = [elz],
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            (model, vars, input)
        end""")
    from esfex.bridge.adapters import PrimaryEnergyAdapter

    pe = PrimaryEnergyAdapter(
        year=2025, base_year=2025, hours=2, num_nodes=1,
        fuels_config={"Hydrogen": {
            "max_availability": [0.0], "storage_capacity": [10.0],
            "initial_storage_level": [0.0], "import_cost": [0.0]}},
        non_electric_demand={}, infrastructure_config={}, transport_distances=[[0.0]],
        generators=[{"name": "PV", "fuel": "Sun"},
                    {"name": "H2GT", "fuel": "Hydrogen", "eff_at_rated": [0.5]}],
        fuels_definition={"Hydrogen": {"price_base": 0.0, "energy_content": 33.3}},
        penalties_config={"loss_of_fuel_supply": 1000.0, "non_electric_demand_loss": 300.0},
        mode="economic_dispatch",
    )
    pe.create_variables(ps_model)
    pe.integrate_with_power_system(SimpleNamespace(
        _jl_vars=ps_vars, _jl_input=ps_input, esfex_config=None))
    jl._m, jl._v, jl._pe = ps_model, ps_vars, pe._jl_vars
    jl.seval("JuMP.optimize!(_m)")
    assert str(jl.seval("JuMP.termination_status(_m)")) == "OPTIMAL"
    assert float(jl.seval("JuMP.value(_v.gen_output[2, 1, 2])")) == pytest.approx(5.0, abs=1e-6)
    assert float(jl.seval("sum(JuMP.value.(_v.load_shed))")) == pytest.approx(0.0, abs=1e-6)
    assert float(jl.seval(
        'sum(JuMP.value.(_pe.fuel_loss_of_supply_hourly["Hydrogen"]))')) == pytest.approx(0.0, abs=1e-6)
    assert float(jl.seval(
        'sum(JuMP.value.(_pe.fuel_excess_supply_periodic["Hydrogen"]))')) == pytest.approx(0.0, abs=1e-6)
