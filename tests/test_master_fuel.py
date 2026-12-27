"""The master builds fuel infrastructure and electrolyzers; the dispatch uses them (#89).

The master had no fuel model, so fuel storage and routes were built by each
dispatch window on its own, electrolyzers could not be built at all, and the
stochastic fuel and electrolyzer multipliers had nothing to scale.
"""

import sys

import h5py
import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_runner import _create_orchestrator, _make_esfex_config, _make_generator  # noqa: E402
from test_zones import _make_system_config  # noqa: E402

from esfex.config.schema import (  # noqa: E402
    ElectrolyzerConfig,
    FuelConfig,
    MasterProblemConfig,
    NonElectricDemandConfig,
    PenaltiesConfig,
    PrimaryEnergySourceConfig,
    ScenarioMultipliers,
    StochasticScenarioConfig,
    TemporalConfig,
)


class _FakeMaster:
    def __init__(self, by_year):
        self.by_year = by_year

    def fuel_capacities_by_year(self, result):
        return self.by_year


def _electrolyzer(rated, invest_max, invest_cost=1000.0):
    return ElectrolyzerConfig(
        name="elz", life_time=[20],
        rated_power=[rated], ramp_up=[0.0], ramp_down=[0.0],
        eff_at_rated=[0.65], eff_at_min=[0.65], fixed_cost=[0.0],
        variable_cost=[1.0], invest_cost=[invest_cost], invest_max_power=[invest_max])


def test_master_builds_reach_the_dispatch(tmp_path):
    """Each year's dispatch gets the fuel storage, routes and electrolyzer
    power the master built and that is in service that year."""
    orch = _create_orchestrator(tmp_path=tmp_path)
    from esfex.runner import SimulationState
    orch.state = SimulationState(year=2025, base_year=2025, units_config={})
    orch.primary_system = orch.primary_system.model_copy(
        update={"electrolyzers": {"elz": _electrolyzer(5.0, 50.0)}})
    master = _FakeMaster({
        1: {"storage": {"Gas": {0: 30.0}}, "electrolyzer": {"elz": [10.0]}},
        2: {"storage": {"Gas": {0: 30.0}}, "transport": {"Gas": {1: 7.0}},
            "electrolyzer": {"elz": [10.0]}},
    })
    orch._store_master_fuel(master, {}, [2025, 2026])
    assert orch._dispatch_pe_capacities(2025) == {"storage": {"Gas": {0: 30.0}}, "transport": {}}
    assert orch._dispatch_pe_capacities(2026)["transport"] == {"Gas": {1: 7.0}}
    assert orch.state.primary_energy_capacities["transport"] == {"Gas": {1: 7.0}}
    assert orch._dispatch_system(2026).electrolyzers["elz"].rated_power == [15.0]
    # Without builds the dispatch builds nothing either
    assert orch._dispatch_pe_capacities(2030) == {"storage": {}, "transport": {}}
    assert orch._dispatch_system(2030) is orch.primary_system

    # Myopic: a year adds its builds to what earlier years built
    orch._store_master_fuel(_FakeMaster({1: {"storage": {"Gas": {0: 5.0}},
                                             "electrolyzer": {"elz": [1.0]}}}),
                            {}, [2027], carried=orch._master_fuel_by_year[2026])
    assert orch._master_fuel_by_year[2027]["storage"] == {"Gas": {0: 35.0}}
    assert orch._master_fuel_by_year[2027]["electrolyzer"] == {"elz": [11.0]}
    # ... and the next year's master sees them as existing, with less room
    sys_y = orch._system_with_electrolyzers(orch.primary_system, {"elz": [11.0]},
                                            {"elz": [11.0]})
    assert sys_y.electrolyzers["elz"].rated_power == [16.0]
    assert sys_y.electrolyzers["elz"].invest_max_power == [39.0]


def test_myopic_electrolyzer_builds_retire_after_their_life_time():
    """Perfect foresight retires an electrolyzer build after life_time;
    myopic carried it for ever. The build limit still counts it."""
    from esfex.runner import Orchestrator

    sysc = _make_system_config(num_nodes=1, coords=[(21.0, -80.0)]).model_copy(update={
        "electrolyzers": {"elz": _electrolyzer(5.0, 50.0).model_copy(
            update={"life_time": [2]})}})
    builds = {"elz": {0: [10.0], 1: [4.0]}}
    live, used = Orchestrator._myopic_electrolyzers(builds, sysc, 1)
    assert live == {"elz": [14.0]} and used == {"elz": [14.0]}
    live, used = Orchestrator._myopic_electrolyzers(builds, sysc, 2)
    assert live == {"elz": [4.0]} and used == {"elz": [14.0]}       # year-0 build retired
    live, _ = Orchestrator._myopic_electrolyzers(builds, sysc, 3)
    assert live == {"elz": [0.0]}
    sys_y = Orchestrator._system_with_electrolyzers(sysc, {"elz": [4.0]}, {"elz": [14.0]})
    assert sys_y.electrolyzers["elz"].rated_power == [9.0]
    assert sys_y.electrolyzers["elz"].invest_max_power == [36.0]


def _hydrogen_plan(tmp_path, tag, scenarios=None, myopic=False, years=1, elz=None):
    """One node: 60 MW of load on diesel, 876 t/yr of hydrogen demand that
    only an electrolyzer (none installed, up to 50 MW) can make."""
    from esfex.runner import Orchestrator

    demand = tmp_path / "demand.csv"
    np.savetxt(demand, np.full(8760, 60.0))
    diesel = _make_generator("Diesel", "Non-renewable", "Diesel", [150.0],
                             degradation_rate=[0.0], fuel_cost=[80.0],
                             invest_max_power=[0.0])
    src = dict(unit="t", import_cost=[0.0], storage_capacity=[0.0],
               initial_storage_level=[0.0],
               transport_cost=0.0, transport_losses=0.0)
    sysc = _make_system_config(num_nodes=1, coords=[(21.0, -80.0)],
                               generators={"diesel": diesel})
    sysc = sysc.model_copy(update={
        "demand_path": str(demand),
        "fuels": {
            "Diesel": FuelConfig(name="Diesel", unit="t", emission_factor=0.0,
                                 energy_content=10.0, price_base=200.0),
            "Hydrogen": FuelConfig(name="Hydrogen", unit="t", emission_factor=0.0,
                                   energy_content=33.3, price_base=0.0),
        },
        "primary_energy_sources": {
            "Diesel": PrimaryEnergySourceConfig(name="Diesel", max_availability=[1e9], **src),
            "Hydrogen": PrimaryEnergySourceConfig(name="Hydrogen", max_availability=[0.0], **src),
        },
        "non_electric_demand": {
            "Industrial_Hydrogen": NonElectricDemandConfig(fuel="Hydrogen", unit="t",
                                                           demand=[876]),
        },
        "electrolyzers": {"elz": elz or _electrolyzer(0.0, 50.0)},
        "penalties": PenaltiesConfig(loss_of_load=10000.0, loss_of_fuel_supply=1e5,
                                     non_electric_demand_loss=1e5),
        "stochastic_scenarios": scenarios or []})
    cfg = _make_esfex_config(
        sysc, simulation_mode="development",
        temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720, overlap_hours=0),
        master_problem=MasterProblemConfig(
            stochastic=bool(scenarios),
            planning_mode="myopic" if myopic else "perfect_foresight"))
    cfg = cfg.model_copy(update={"enable_primary_energy": True})
    orch = Orchestrator(cfg, output_dir=tmp_path / tag)
    results = orch.run(years=years, keep_arrays=True)
    return orch, results


@pytest.mark.julia
def test_master_builds_the_electrolyzer_the_dispatch_runs(tmp_path):
    orch, results = _hydrogen_plan(tmp_path, "base")
    year = results[0].year
    built = orch._master_fuel_by_year[year]["electrolyzer"]["elz"][0]
    # 0.1 t/h of hydrogen at 13 kg/MWh
    assert built == pytest.approx(0.1 / (13.0 / 1000), rel=1e-3)
    # The dispatch runs it: hydrogen made, none short
    assert results[0].electrolyzer_h2 is not None
    assert float(np.sum(results[0].electrolyzer_power)) > 0
    pe = results[0].primary_energy or {}
    assert sum(float(np.sum(v)) for v in (pe.get("total_loss_of_supply") or {}).values()) \
        == pytest.approx(0.0, abs=1e-3)
    # The build is reported with the year
    keys = []
    with h5py.File(orch._hdf5_path, "r") as f:
        f.visit(keys.append)
    assert any(k.endswith("master_fuel_capacity/electrolyzer/elz") for k in keys)


@pytest.mark.julia
def test_myopic_master_builds_the_electrolyzer(tmp_path):
    orch, results = _hydrogen_plan(tmp_path, "myopic", myopic=True)
    built = orch._master_fuel_by_year[results[0].year]["electrolyzer"]["elz"][0]
    assert built == pytest.approx(0.1 / (13.0 / 1000), rel=1e-3)


@pytest.mark.julia
def test_myopic_electrolyzer_retires_like_perfect_foresight(tmp_path):
    """A one-year electrolyzer built in year 1 is gone in year 2: the
    myopic master must rebuild it. The limit is on the power in service, so
    the retired build frees its room (it used to keep it)."""
    need = 0.1 / (13.0 / 1000)
    elz = _electrolyzer(0.0, 15.0).model_copy(update={"life_time": [1]})
    orch, results = _hydrogen_plan(tmp_path, "myopic_life", myopic=True, years=2, elz=elz)
    y1, y2 = (r.year for r in results)
    caps = orch._master_fuel_by_year
    assert caps[y1]["electrolyzer"]["elz"][0] == pytest.approx(need, rel=1e-3)
    # Year 2 rebuilds the whole need, not only the 15 MW limit − the year-1 build
    assert caps[y2]["electrolyzer"]["elz"][0] == pytest.approx(need, rel=1e-3)


@pytest.mark.julia
def test_electrolyzer_invest_multiplier_reaches_the_plan(tmp_path):
    scenario = [StochasticScenarioConfig(
        name="dear", probability=1.0,
        multipliers=ScenarioMultipliers(electrolyzer_invest_cost=1e9))]
    orch, _ = _hydrogen_plan(tmp_path, "dear", scenario)
    caps = next(iter(orch._master_fuel_by_year.values()))
    assert sum(caps.get("electrolyzer", {}).get("elz", [0.0])) == pytest.approx(0.0, abs=1e-6)



# ---------------------------------------------------------------------------
# Fuel data with primary energy off
# ---------------------------------------------------------------------------

def _config_with_fuel_data(**system):
    src = dict(unit="t", import_cost=[0.0], storage_capacity=[0.0],
               initial_storage_level=[0.0], transport_cost=0.0, transport_losses=0.0)
    sysc = _make_system_config(num_nodes=1, coords=[(21.0, -80.0)])
    sysc = sysc.model_copy(update=system or {"primary_energy_sources": {
        "Diesel": PrimaryEnergySourceConfig(name="Diesel", max_availability=[5000.0], **src)}})
    return _make_esfex_config(sysc)


def test_fuel_data_with_primary_energy_off_are_reported():
    """A fuel with 5,000 t a year and ``enable_primary_energy: false``: the
    run burns it without limit, and nothing said so."""
    from esfex.config.schema import unused_fuel_data

    cfg = _config_with_fuel_data().model_copy(update={"enable_primary_energy": False})
    (name,) = cfg.meta_network.systems
    assert unused_fuel_data(cfg) == [(name, 1, 0)]
    # On: the data are used
    assert unused_fuel_data(cfg.model_copy(update={"enable_primary_energy": True})) == []
    # Off without fuel data: nothing to say
    plain = _make_esfex_config(_make_system_config(num_nodes=1, coords=[(21.0, -80.0)]))
    assert unused_fuel_data(plain.model_copy(update={"enable_primary_energy": False})) == []


def test_entry_points_alone_count_as_fuel_data():
    from esfex.config.schema import FuelEntryPointConfig, unused_fuel_data

    port = FuelEntryPointConfig(name="Port", fuel="Diesel", node=0,
                                coordinate={"latitude": 21.0, "longitude": -80.0},
                                max_import_rate=10.0)
    cfg = _config_with_fuel_data(fuel_entry_points=[port]).model_copy(
        update={"enable_primary_energy": False})
    assert [(s, e) for _, s, e in unused_fuel_data(cfg)] == [(0, 1)]


def test_loader_warns_of_fuel_data_with_primary_energy_off(tmp_path, caplog):
    import logging

    import yaml

    from esfex.config.loader import load_config

    cfg = _config_with_fuel_data().model_copy(update={"enable_primary_energy": False})
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump(cfg.model_dump(mode="json", by_alias=True)))
    with caplog.at_level(logging.WARNING, logger="esfex.config.loader"):
        load_config(path)
    (name,) = cfg.meta_network.systems
    assert (f"enable_primary_energy is false: the fuel data of {name} (1 fuel source(s), "
            "0 entry point(s)) are not used") in caplog.text
    caplog.clear()
    on = cfg.model_copy(update={"enable_primary_energy": True})
    path.write_text(yaml.safe_dump(on.model_dump(mode="json", by_alias=True)))
    with caplog.at_level(logging.WARNING, logger="esfex.config.loader"):
        load_config(path)
    assert "enable_primary_energy is false" not in caplog.text
