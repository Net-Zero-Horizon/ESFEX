"""Each system of a merged multi-system run keeps its own penalties and fuels.

The merge has one ``penalties`` and one ``fuels`` block. It took the highest
penalty of the systems for all of them, and the last system's price, energy
content and emission factor of each fuel: with 20 and 7 $/t of CO2, both
systems paid 20; one that buys LNG by the MMBtu got the price of a tonne.
"""

import sys

import numpy as np
import pytest

sys.path.insert(0, "tests")
from test_runner import _make_esfex_config, _make_generator, _make_system_config  # noqa: E402

from esfex.config.schema import (  # noqa: E402
    FuelConfig,
    MasterProblemConfig,
    MetaNetworkConfig,
    PenaltiesConfig,
    PrimaryEnergySourceConfig,
    SystemLinkConfig,
    TechnologyConfig,
    TemporalConfig,
)
from esfex.runner import Orchestrator  # noqa: E402

PENALTIES = {
    "A": dict(loss_of_load=1000.0, co2_cost=20.0, curtailment_cost=2.0,
              fre_penetration_loss=300.0, loss_of_fuel_supply=4000.0,
              max_curtailment_ratio=1.0, investment_budget_violation=30.0),
    "B": dict(loss_of_load=5000.0, co2_cost=7.0, curtailment_cost=9.0,
              fre_penetration_loss=150.0, loss_of_fuel_supply=2000.0),
}
# The same plant burning the same gas, bought by the MMBtu and by the tonne
FUELS = {
    "A": dict(unit="MMBtu", energy_content=0.25, price_base=10.0, emission_factor=0.18,
              price_growth_rate=0.05),
    "B": dict(unit="ton", energy_content=13.6, price_base=700.0, emission_factor=0.202,
              price_growth_rate=0.0),
}


def _system(name, tmp_path=None, supply=True):
    """One node: gas for most of the load, PV that spills at noon, some load
    that nothing covers in the evening, and PV and gas as candidates."""
    pv = _make_generator("PV", "Renewable", "Sun", [90.0], degradation_rate=[0.0],
                         fuel_cost=[0.0], fixed_cost=[0.0], maintenance_cost=[0.0])
    gas = _make_generator("Gas", "Non-renewable", "Gas", [75.0], degradation_rate=[0.0],
                          fuel_cost=[30.0], fixed_cost=[0.0], maintenance_cost=[0.0])
    s = _make_system_config(num_nodes=1, name=name, generators={"pv": pv, "gas": gas})
    update = {
        "target_re_penetration": 0.9,
        "penalties": PenaltiesConfig(**PENALTIES[name]),
        "fuels": {"Gas": FuelConfig(name="Gas", **FUELS[name]),
                  "Sun": FuelConfig(name="Sun", emission_factor=0.0, price_base=0.0)},
        "technologies": {"new_pv": TechnologyConfig(
            name="New PV", type="Renewable", fuel="Sun", lifetime=25, eff_at_rated=[1.0], invest_cost=[4e5],
            invest_max_power=[20.0], fuel_cost=[0.0], fixed_cost=[0.0],
            maintenance_cost=[0.0], degradation_rate=[0.0], rated_power=[1.0]),
            "new_gas": TechnologyConfig(
            name="New gas", type="Non-renewable", fuel="Gas", lifetime=25, eff_at_rated=[0.5],
            invest_cost=[2e5], invest_max_power=[25.0], fuel_cost=[30.0], fixed_cost=[0.0],
            maintenance_cost=[0.0], degradation_rate=[0.0], rated_power=[0.0])},
    }
    if supply:
        update["primary_energy_sources"] = {"Gas": PrimaryEnergySourceConfig(
            name="Gas", unit=FUELS[name]["unit"], max_availability=[1e9], import_cost=[0.0],
            storage_capacity=[0.0], initial_storage_level=[0.0])}
    if tmp_path is not None:
        h = np.arange(8760) % 24
        path = tmp_path / f"{name}.csv"
        np.savetxt(path, np.where((h >= 18) & (h < 21), 240.0, 70.0))
        update["demand_path"] = str(path)
    return s.model_copy(update=update)


def _config(*names, tmp_path=None, links=(), **kw):
    systems = {n: _system(n, tmp_path) for n in names}
    return _make_esfex_config(systems[names[0]], systems=systems,
                              meta_network=MetaNetworkConfig(systems=list(names),
                                                             systems_links=list(links)), **kw)


def test_the_merge_keeps_what_differs_per_node():
    master, op, _ = Orchestrator._merge_systems(_config("A", "B"))
    for merged in (master, op):
        own = merged.own_values()
        assert own["penalties"] == {
            "loss_of_load": [1000.0, 5000.0], "ev_loss": [1000.0, 5000.0],
            "co2_cost": [20.0, 7.0],
            "curtailment_cost": [2.0, 9.0], "fre_penetration_loss": [300.0, 150.0],
            "loss_of_fuel_supply": [4000.0, 2000.0], "max_curtailment_ratio": [1.0, 0.05]}
        assert own["fuels"] == {
            "price_base": {"Gas": [10.0, 700.0]}, "price_growth_rate": {"Gas": [0.05, 0.0]},
            "emission_factor": {"Gas": [0.18, 0.202]}, "energy_content": {"Gas": [0.25, 13.6]}}
        assert merged.fuels_at(0)["Gas"].unit == "MMBtu"
        assert merged.fuels_at(1)["Gas"].unit == "ton"
        # One budget for the merged master, at the highest of the prices
        assert merged.penalties.investment_budget_violation == 30.0
        # Not written with the configuration
        assert "merged_systems" not in merged.model_dump()


def test_systems_that_agree_have_nothing_of_their_own():
    a = _system("A")
    cfg = _make_esfex_config(a, systems={"A": a, "B": a.model_copy(update={"name": "B"})},
                             meta_network=MetaNetworkConfig(systems=["A", "B"]))
    master, _, _ = Orchestrator._merge_systems(cfg)
    assert master.own_values() == {"penalties": {}, "fuels": {}}
    # One system: no merge, its own blocks
    master, _, _ = Orchestrator._merge_systems(_config("A"))
    assert master.own_values() == {"penalties": {}, "fuels": {}}
    assert master.fuels_at(0)["Gas"].price_base == 10.0


def test_the_merge_says_which_settings_are_shared(caplog):
    cfg = _config("A", "B")
    cfg.systems["B"].discount_rate = 0.11
    Orchestrator._merge_systems(cfg)
    said = [r.message for r in caplog.records if "one value of these settings" in r.message]
    assert len(said) == 1 and said[0].endswith("differently: discount_rate (of 'A')")
    caplog.clear()
    Orchestrator._merge_systems(_config("A", "B"))
    assert not [r for r in caplog.records if "one value of these settings" in r.message]


def test_a_fuel_route_joins_systems_with_the_same_unit():
    link = SystemLinkConfig(systems=["A", "B"], link_type="fuel_route", fuel="Gas",
                            connections=[[0, 0]], existing_capacity_MW=[5.0],
                            max_investment_MW=[0.0], investment_cost_per_MW=[0.0],
                            distance_km=[100.0], cost_per_mw_km=[0.0])
    with pytest.raises(ValueError, match="Gas is measured in 'MMBtu' in A and in 'ton' in B"):
        Orchestrator._merge_systems(_config("A", "B", links=[link]))


def _run(tmp_path, *names):
    """The master's objective and each year's result."""
    from unittest.mock import patch

    from esfex.bridge.adapters import MasterProblemAdapter

    objective = []
    solve = MasterProblemAdapter.solve

    def recording_solve(self):
        status = solve(self)
        objective.append(self.get_solution_values()["objective"])
        return status

    cfg = _config(*names, tmp_path=tmp_path, simulation_mode="development",
                  temporal=TemporalConfig(resolution_hours=3, rolling_horizon_hours=720,
                                          overlap_hours=0),
                  master_problem=MasterProblemConfig(representative_days=2))
    with patch.object(MasterProblemAdapter, "solve", recording_solve):
        results = Orchestrator(cfg, output_dir=tmp_path / "-".join(names)).run(years=2)
    return objective, results


@pytest.mark.julia
def test_two_systems_without_a_link_cost_what_they_cost_apart(tmp_path):
    """The master's objective and every cost of the dispatch, with different
    penalties and different fuels, are the sums of the two separate runs."""
    joint, together = _run(tmp_path, "A", "B")
    apart = [_run(tmp_path, n) for n in "AB"]
    assert len(joint) == 1 and min(o for o, _ in apart) > [0]
    assert joint[0] == pytest.approx(sum(o[0] for o, _ in apart), rel=1e-6)
    for y, res in enumerate(together):
        costs = [r[y].cost_breakdown for _, r in apart]
        # Every price that differs is paid in both systems
        for name in ("load_shedding_cost", "co2_emission_cost", "curtailment_cost",
                     "pe_supply_cost"):
            assert min(c[name] for c in costs) > 0, name
        for name, value in res.cost_breakdown.items():
            assert value == pytest.approx(sum(c.get(name, 0.0) for c in costs),
                                          rel=1e-6, abs=1e-3), name
