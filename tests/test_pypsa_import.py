"""PyPSA networks as ESFEX projects: ``esfex.io.pypsa_import`` and the
``esfex import pypsa`` command, on small networks built here."""

from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest
import yaml
from typer.testing import CliRunner

pypsa = pytest.importorskip("pypsa")

from esfex.io.pypsa_import import (  # noqa: E402
    PypsaImportError,
    PypsaImportOptions,
    classify_carrier,
    crf,
    import_pypsa,
    inspect_pypsa,
    load_options,
)

HOURS = 48
RATE = 0.05  # a new project's discount rate


def _toy(hours: int = HOURS) -> "pypsa.Network":
    """Three AC buses in a ring, gas, solar, wind, pumped hydro, a reservoir,
    a battery as a store with two links, an HVDC link and a CO2 cap."""
    n = pypsa.Network(name="Toy")
    n.set_snapshots(pd.date_range("2030-01-01", periods=hours, freq="h"))
    n.add("Carrier", ["AC", "gas", "solar", "onwind", "battery"],
          co2_emissions=[0, 0.2, 0, 0, 0])
    n.add("Bus", ["a", "b", "c"], v_nom=380, x=[10, 11, 12], y=[50, 50.5, 51], carrier="AC")
    n.add("Bus", "a battery", carrier="battery", x=10, y=50)
    t = np.arange(hours)
    for b, base in zip("abc", [400, 300, 200]):
        n.add("Load", f"load {b}", bus=b, p_set=base * (1 + 0.2 * np.sin(2 * np.pi * t / 24)))
    n.add("Line", "ab", bus0="a", bus1="b", x=20, r=2, s_nom=500, s_nom_extendable=True,
          s_nom_min=500, s_nom_max=2000, capital_cost=40, length=100)
    n.add("Line", "bc", bus0="b", bus1="c", x=25, r=2, s_nom=400, s_max_pu=0.7)
    sol = np.clip(np.sin(2 * np.pi * (t % 24 - 6) / 24), 0, None)
    n.add("Generator", "gas a", bus="a", carrier="gas", p_nom=600, marginal_cost=60,
          efficiency=0.5)
    n.add("Generator", "gas c", bus="c", carrier="gas", p_nom_extendable=True,
          capital_cost=5000, marginal_cost=70, efficiency=0.4, lifetime=30)
    for b in "ab":
        n.add("Generator", f"solar {b}", bus=b, carrier="solar", p_nom_extendable=True,
              p_nom_min=50, p_nom_max=1000, p_max_pu=sol, capital_cost=400, lifetime=25)
    n.add("Generator", "wind b", bus="b", carrier="onwind", p_nom=100, p_max_pu=0.4,
          marginal_cost=0.5)
    n.add("StorageUnit", "phs c", bus="c", carrier="PHS", p_nom=100, max_hours=6,
          efficiency_store=0.87, efficiency_dispatch=0.87, cyclic_state_of_charge=True)
    n.add("StorageUnit", "hydro b", bus="b", carrier="hydro", p_nom=80, max_hours=100,
          efficiency_store=0, efficiency_dispatch=0.9, p_min_pu=0, inflow=30.0,
          cyclic_state_of_charge=True)
    n.add("Store", "a battery", bus="a battery", carrier="battery", e_nom_extendable=True,
          e_cyclic=True, capital_cost=100, e_nom_max=5000)
    n.add("Link", "a battery charger", bus0="a", bus1="a battery", efficiency=0.95,
          p_nom_extendable=True, capital_cost=200)
    n.add("Link", "a battery discharger", bus0="a battery", bus1="a", efficiency=0.9,
          p_nom_extendable=True, capital_cost=90)
    n.add("Link", "hvdc ac", bus0="a", bus1="c", p_nom=200, p_min_pu=-1, efficiency=0.98)
    n.add("GlobalConstraint", "CO2Limit", type="primary_energy",
          carrier_attribute="co2_emissions", sense="<=", constant=1000.0)
    return n


def _project(path, tmp_path):
    """The configuration of the project at *path*, extracted."""
    from esfex.visualization.data.project_bundle import import_project

    cfg = import_project(path, tmp_path / "extracted")
    return yaml.safe_load(cfg.read_text()), cfg.parent


@pytest.fixture
def toy(tmp_path):
    n = _toy()
    rep = import_pypsa("toy", tmp_path / "toy.esfexp", network=n)
    cfg, root = _project(tmp_path / "toy.esfexp", tmp_path)
    return n, rep, cfg, root


def _notes(rep, kind, code):
    return [x for x in getattr(rep, kind) if x.code == code]


# ── Rules ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("carrier,co2,expected", [
    ("CCGT", 0.36, ("Non-renewable", "CCGT")),
    ("nuclear", 0.0, ("Non-renewable", "nuclear")),
    ("solar", 0.0, ("Renewable", "Sun")),
    ("solar rooftop", 0.0, ("Renewable", "Sun")),
    ("offwind-ac", 0.0, ("Renewable", "Wind")),
    ("ror", 0.0, ("Renewable", "Water")),
    ("biomass", 0.0, ("Renewable", "biomass")),
])
def test_a_carrier_gives_the_unit_type_and_fuel(carrier, co2, expected):
    assert classify_carrier(carrier, co2) == expected


def test_the_recovery_factor_is_the_masters():
    assert crf(0.05, 20) == pytest.approx(0.05 / (1 - 1.05 ** -20))
    assert crf(0.0, 25) == pytest.approx(1 / 25)


# ── A network ──────────────────────────────────────────────────────────


def test_buses_become_nodes_with_their_demand(toy):
    n, rep, cfg, root = toy
    assert rep.created["nodes"] == 3 and rep.hours == HOURS
    assert rep.date_start == "01/01/2030 00:00"
    demand = np.loadtxt(root / "demand" / "a.csv", delimiter=",")
    assert demand == pytest.approx(n.loads_t.p_set["load a"].to_numpy(), rel=1e-5)


def test_extendable_generators_are_candidates_and_their_minimum_exists(toy):
    n, rep, cfg, root = toy
    sys_ = cfg["systems"]["Toy"]
    solar = sys_["technologies"]["solar"]
    nyears = HOURS / 8760
    cost = 400 / nyears / crf(RATE, 25)
    assert solar["invest_cost"][:2] == pytest.approx([cost, cost])
    assert solar["invest_max_power"] == pytest.approx([950, 950, 0])
    assert solar["fuel"] == "Sun" and solar["lifetime"] == 25
    gas = sys_["technologies"]["gas"]
    assert gas["invest_cost"][2] == pytest.approx(5000 / nyears / crf(RATE, 30))
    # Gas c had no limit: the system's peak demand at full availability
    peak = n.loads_t.p_set.sum(axis=1).max()
    assert gas["invest_max_power"][2] == pytest.approx(peak, rel=1e-6)
    # (and the battery's links: their power has no limit either)
    assert {x.name for x in _notes(rep, "approximated", "unlimited")} == {"gas c", "a battery"}
    # p_nom_min of the solar units is installed capacity
    assert rep.created["generators"] == 4  # gas a, solar a, solar b, wind b


def test_a_store_with_its_two_links_is_a_battery(toy):
    n, rep, cfg, root = toy
    bt = cfg["systems"]["Toy"]["battery_technologies"]["battery"]
    nyears = HOURS / 8760
    power = (200 + 90 / 0.9) / nyears / crf(RATE, 20)
    assert bt["invest_cost_power"][0] == pytest.approx(power)
    assert bt["invest_cost_energy"][0] == pytest.approx(100 / nyears / crf(RATE, 20))
    assert bt["invest_max_capacity"][0] == pytest.approx(5000)
    assert bt["efficiency_charge"][0] == pytest.approx(0.95)
    assert bt["efficiency_discharge"][0] == pytest.approx(0.9)
    # the store's own bus is not reported: it became the battery
    assert not [x for x in rep.not_imported if x.name == "a battery"]


def test_storage_units_are_a_battery_and_a_reservoir(toy):
    n, rep, cfg, root = toy
    assert rep.created["batteries"] == 1 and rep.created["reservoirs"] == 1
    inflow = np.loadtxt(root / "inflow" / "hydro_b.csv", delimiter=",")
    assert inflow == pytest.approx(np.full(HOURS, 30.0))


def test_an_hvdc_link_is_two_converters_and_a_dc_line(toy):
    n, rep, cfg, root = toy
    assert rep.created["dc_links"] == 1
    assert rep.created["buses"] == 3 + 2


def test_an_extendable_hvdc_link_grows_with_its_corridor(tmp_path):
    """The corridor carries the link's cost and limit; its converters are
    as large as the link can become, with no investment of their own (a
    free one is an arbitrary build)."""
    n = _toy()
    n.links.loc["hvdc ac", ["p_nom_extendable", "p_nom_max", "capital_cost"]] = [True, 700, 30]
    rep, _, sys_ = _cfg(tmp_path, n)
    convs = sys_["acdc_converters"]
    assert [c["rated_power_mva"] for c in convs] == pytest.approx([700, 700])
    assert not any(c.get("invest_max_power") for c in convs)
    assert rep.created["expandable_branches"] == 2   # ab and the link
    # (extendable: installed is p_nom_min, 0, as PyPSA ignores p_nom)
    assert sys_["nodes"]["transference_invest_max"][2] == pytest.approx(700)
    assert _notes(rep, "approximated", "one_power")


def test_branches_carry_their_impedance_on_the_system_base(toy):
    n, rep, cfg, root = toy
    lines = cfg["systems"]["Toy"]["transmission_lines_geo"]
    ab, bc = lines[0], lines[1]
    # PyPSA's per unit is on 1 MVA; ESFEX's on base_mva = 100
    assert ab["reactance_pu"] == pytest.approx(20 / 380**2 * 100)
    assert ab["resistance_pu"] == pytest.approx(2 / 380**2 * 100)
    assert ab["capacity_mw"] == pytest.approx(500)
    assert bc["capacity_mw"] == pytest.approx(400 * 0.7)  # s_nom x s_max_pu
    # The corridor b-c cannot grow: c allows no transmission investment
    assert not _notes(rep, "approximated", "expandable_in_esfex")
    nodes = cfg["systems"]["Toy"]["nodes"]
    assert nodes["transference_invest_max"] == pytest.approx([1500, 1500, 0])


def test_a_fixed_branch_between_expandable_nodes_is_named(tmp_path):
    n = _toy()
    n.add("Line", "ca", bus0="c", bus1="a", x=30, s_nom=100, s_nom_extendable=True,
          s_nom_max=600, capital_cost=80)
    rep = import_pypsa("toy", tmp_path / "t.esfexp", network=n)
    # (the HVDC link a-c joins them too)
    assert {x.name for x in _notes(rep, "approximated", "expandable_in_esfex")} == {"bc", "hvdc ac"}
    # A node's cost is that of its cheapest expandable branch; a corridor
    # costs the higher of its ends', which here is each branch's own
    cfg, _ = _project(tmp_path / "t.esfexp", tmp_path)
    unit = 1 / (HOURS / 8760) / crf(RATE, 40)
    assert cfg["systems"]["Toy"]["nodes"]["transference_invest_cost"] == pytest.approx(
        [40 * unit, 40 * unit, 80 * unit])
    assert not _notes(rep, "approximated", "corridor_cost")


def test_the_co2_limit_is_the_budget(toy):
    n, rep, cfg, root = toy
    budget = cfg["systems"]["Toy"]["co2_budget"]
    assert budget["enabled"] is True
    assert budget["annual_budget"] == pytest.approx(1000 / (HOURS / 8760))


def test_no_co2_limit_turns_the_budget_off(tmp_path):
    n = _toy()
    n.remove("GlobalConstraint", "CO2Limit")
    import_pypsa("toy", tmp_path / "t.esfexp", network=n)
    cfg, _ = _project(tmp_path / "t.esfexp", tmp_path)
    assert cfg["systems"]["Toy"]["co2_budget"]["enabled"] is False


def test_the_settings_written_are_named(toy):
    n, rep, cfg, root = toy
    settings = {d["key"].split(".")[-1]: d["value"] for d in rep.settings}
    assert {"target_re_penetration", "max_annual_investment", "planning_reserve",
            "max_curtailment_ratio", "reserve_static_default_ratio", "loss_model"} <= set(settings)
    assert settings["non_fuel_om_adder"] is False
    # PyPSA has no adequacy rule: the project has none unless asked
    assert settings["planning_reserve"] is False and "reserve_margin" not in settings
    assert cfg["systems"]["Toy"]["planning_reserve"] is False
    assert rep.options == PypsaImportOptions().to_dict()


def test_the_project_loads(toy, tmp_path):
    from esfex.config.loader import load_config

    n, rep, cfg, root = toy
    conf = load_config(str(root / "config.yaml"))
    assert list(conf.systems) == ["Toy"]


# ── What is not imported ───────────────────────────────────────────────


def test_sector_components_are_named(tmp_path):
    n = _toy()
    n.add("Bus", "heat a", carrier="heat")
    n.add("Load", "heat demand", bus="heat a", p_set=50)
    n.add("Link", "heat pump", bus0="a", bus1="heat a", efficiency=3, p_nom=100)
    n.add("Link", "chp", bus0="a", bus1="b", bus2="heat a", p_nom=10)
    rep = import_pypsa("toy", tmp_path / "t.esfexp", network=n)
    codes = {(x.name, x.code) for x in rep.not_imported}
    assert {("heat a", "sector_bus"), ("heat demand", "sector_load"),
            ("heat pump", "sector_link"), ("chp", "multi_output_link")} <= codes


def test_inactive_and_negative_sign_generators_are_named(tmp_path):
    n = _toy()
    n.add("Generator", "shed a", bus="a", carrier="load", sign=-1, p_nom=1e6,
          marginal_cost=1e4)
    n.add("Generator", "old gas", bus="a", carrier="gas", p_nom=10, active=False)
    rep = import_pypsa("toy", tmp_path / "t.esfexp", network=n)
    codes = {(x.name, x.code) for x in rep.not_imported}
    assert {("shed a", "sign"), ("old gas", "inactive")} <= codes


def _two_periods():
    n = _toy()
    n.generators.loc[["gas c", "solar a", "solar b"], "build_year"] = 2030
    n.add("Generator", "gas new", bus="b", carrier="gas", p_nom=50, build_year=2035,
          lifetime=30, marginal_cost=50)
    n.add("GlobalConstraint", "CO2 2040", type="primary_energy", investment_period=2040,
          carrier_attribute="co2_emissions", sense="<=", constant=10.0)
    n.set_investment_periods([2030, 2040])
    return n


def test_one_investment_period_is_imported(tmp_path):
    """The period's snapshots and active assets; capital_cost is per year
    in a multi-period network; the project starts in the period's year."""
    n = _two_periods()
    a = import_pypsa("toy", network=n, options={"investment_period": 2030}, dry_run=True)
    b = import_pypsa("toy", tmp_path / "b.esfexp", network=n,
                     options={"investment_period": 2040})
    assert a.hours == b.hours == HOURS
    assert ("gas new", "inactive") in {(x.name, x.code) for x in a.not_imported}
    assert b.created["generators"] == a.created["generators"] + 1
    assert b.date_start == "01/01/2040 00:00"
    assert ("CO2Limit", "co2_horizon") in {(x.name, x.code) for x in b.not_imported}
    cfg, _ = _project(tmp_path / "b.esfexp", tmp_path)
    sys_ = cfg["systems"]["Toy"]
    assert sys_["technologies"]["solar"]["invest_cost"][0] == pytest.approx(400 / crf(RATE, 25))
    # PyPSA spreads a period's limit over its years (here 1) and snapshots
    assert sys_["co2_budget"]["annual_budget"] == pytest.approx(10.0 / (HOURS / 8760))
    with pytest.raises(PypsaImportError) as err:
        import_pypsa("toy", network=n, options={"investment_period": 2050}, dry_run=True)
    assert err.value.code == "bad_options"


@pytest.mark.skipif(not hasattr(pypsa.Network, "set_scenarios"),
                    reason="stochastic scenarios need PyPSA >= 1.0")
def test_one_scenario_is_imported():
    n = _toy()
    n.set_scenarios({"low": 0.5, "high": 0.5})
    ins = inspect_pypsa(network=n)
    assert ins.scenarios == ["low", "high"] and ins.options["scenario"] == "low"
    rep = import_pypsa("toy", network=n, options={"scenario": "high"}, dry_run=True)
    assert rep.created == import_pypsa("toy", network=_toy(), dry_run=True).created


# ── Time ───────────────────────────────────────────────────────────────


def test_weighted_snapshots_repeat_to_hours(tmp_path):
    n = _toy(hours=16)
    n.snapshot_weightings.loc[:, :] = 3.0
    rep = import_pypsa("toy", tmp_path / "t.esfexp", network=n)
    assert rep.hours == 48
    _, root = _project(tmp_path / "t.esfexp", tmp_path)
    d = np.loadtxt(root / "demand" / "a.csv", delimiter=",")
    assert len(d) == 48 and d[0] == d[1] == d[2]


# ── Files and the command ──────────────────────────────────────────────


def test_netcdf_and_csv_folders_read_alike(tmp_path):
    n = _toy()
    ds = n.export_to_netcdf()
    ds.to_netcdf(tmp_path / "toy.nc", engine="h5netcdf")
    n.export_to_csv_folder(str(tmp_path / "toy_csv"))
    a = import_pypsa(tmp_path / "toy.nc", tmp_path / "a.esfexp")
    b = import_pypsa(tmp_path / "toy_csv" / "buses.csv", tmp_path / "b.esfexp")
    assert a.created == b.created and a.system == b.system == "Toy"


def test_a_missing_network_is_an_error(tmp_path):
    with pytest.raises(PypsaImportError) as err:
        import_pypsa(tmp_path / "nothing.nc", tmp_path / "t.esfexp")
    assert err.value.code == "missing_file"


def test_the_command_writes_the_report_as_json(tmp_path):
    from esfex.cli import app

    n = _toy()
    n.export_to_csv_folder(str(tmp_path / "toy_csv"))
    res = CliRunner().invoke(app, ["import", "pypsa", str(tmp_path / "toy_csv"),
                                   "-o", str(tmp_path / "p.esfexp"), "--json"])
    assert res.exit_code == 0, res.output
    doc = json.loads(res.stdout)
    assert doc["ok"] is True and doc["errors"] == []
    assert doc["created"]["nodes"] == 3
    assert (tmp_path / "p.esfexp").is_file()
    res = CliRunner().invoke(app, ["import", "pypsa", str(tmp_path / "none"),
                                   "-o", str(tmp_path / "q.esfexp"), "--json"])
    assert res.exit_code == 1
    doc = json.loads(res.stdout)
    assert doc["ok"] is False and doc["errors"][0]["code"] == "missing_file"



# ── Options: one per friction point ───────────────────────────────────


def _cfg(tmp_path, n=None, **options):
    """The configuration of the toy (or *n*) imported with *options*."""
    rep = import_pypsa("toy", tmp_path / "o.esfexp", network=n or _toy(), options=options)
    cfg, root = _project(tmp_path / "o.esfexp", tmp_path)
    return rep, cfg, cfg["systems"]["Toy"]


def test_options_reject_unknown_keys_and_values(tmp_path):
    for bad in ({"nonsense": 1}, {"losses": "cubic"}, {"reserve_margin": 0.9},
                {"co2_cap": "value"}, {"max_dod": 0}, {"carriers": {"gas": {"type": "x"}}}):
        with pytest.raises(PypsaImportError) as err:
            PypsaImportOptions.from_dict(bad)
        assert err.value.code == "bad_options", bad
    f = tmp_path / "o.yaml"
    f.write_text("co2_price: 80\nlosses: none\n")
    opt = load_options(f)
    assert opt.co2_price == 80 and opt.losses == "none" and opt.reserve_margin is None


def test_the_non_fuel_om_adder_is_the_users(tmp_path):
    from esfex.config.loader import load_config

    for on, maint in ((False, 0.0), (True, 60.0)):
        _, cfg, sys_ = _cfg(tmp_path / str(on), non_fuel_om_adder=on)
        assert sys_["non_fuel_om_adder"] is on
        conf = load_config(str(tmp_path / str(on) / "extracted" / "config.yaml"))
        gas = conf.systems["Toy"].generators["gas_a"]
        assert max(gas.maintenance_cost) == pytest.approx(maint), on


def test_costs_and_policies_are_written(tmp_path):
    rep, cfg, sys_ = _cfg(
        tmp_path, co2_price=30, discount_rate=0.08, curtailment_cost=0,
        load_shedding_cost=9000, target_re_penetration=0, max_annual_investment=None,
        reserve_margin=1.0, max_curtailment_ratio=1.0, reserve_static_ratio=0,
        co2_cap="value", co2_cap_value=5e5, co2_violation_price=100, losses="none",
        investment_zones=4)
    pen = sys_["penalties"]
    assert (pen["CO2_cost"], pen["curtailment_cost"], pen["LOSS_OF_LOAD"]) == (30, 0, 9000)
    assert (pen["max_curtailment_ratio"], pen["CO2_budget_violation"]) == (1.0, 100)
    assert sys_["discount_rate"] == 0.08 and sys_["target_re_penetration"] == 0
    assert sys_["max_annual_investment"] is None
    assert sys_["reserve_margin"] == 1.0 and sys_["reserve_static_default_ratio"] == 0
    assert sys_["planning_reserve"] is True
    assert sys_["co2_budget"] == {**sys_["co2_budget"], "enabled": True, "annual_budget": 5e5}
    # The Studio keeps the loss model it does not edit
    assert sys_["dc_power_flow"]["loss_model"] == "none"
    assert cfg["master_problem"]["investment_zones"] == 4
    solar = sys_["technologies"]["solar"]
    assert solar["invest_cost"][0] == pytest.approx(400 / (HOURS / 8760) / crf(0.08, 25))
    _, _, sys_ = _cfg(tmp_path / "off", co2_cap="off")
    assert sys_["co2_budget"]["enabled"] is False


def test_load_shedding_generators_give_the_cost_of_shedding(tmp_path):
    n = _toy()
    # PyPSA-Eur measures them in kW: sign 1e-3, cost per kWh
    n.add("Generator", ["shed a", "shed b"], bus=["a", "b"], carrier="load", sign=1e-3,
          p_nom=1e9, marginal_cost=100)
    ins = inspect_pypsa(network=n)
    assert ins.load_shedding == {"generators": 2, "cost": pytest.approx(1e5)}
    assert ins.options["load_shedding_cost"] is None
    rep, _, sys_ = _cfg(tmp_path, n)
    assert sys_["penalties"]["LOSS_OF_LOAD"] == pytest.approx(1e5)
    assert {x.name for x in _notes(rep, "not_imported", "load_shedding")} == {"shed a", "shed b"}
    _, _, sys_ = _cfg(tmp_path / "own", _toy(), load_shedding_cost=3000)
    assert sys_["penalties"]["LOSS_OF_LOAD"] == 3000


def test_corridor_cost_is_the_cheapest_mean_or_dearest_branch(tmp_path):
    def line(n):
        n.add("Line", "ca", bus0="c", bus1="a", x=30, s_nom=100, s_nom_extendable=True,
              s_nom_max=600, capital_cost=80)
        return n

    unit = 1 / (HOURS / 8760) / crf(RATE, 40)
    for how, a in (("cheapest", 40), ("mean", 60), ("dearest", 80)):
        _, _, sys_ = _cfg(tmp_path / how, line(_toy()), corridor_cost=how)
        assert sys_["nodes"]["transference_invest_cost"] == pytest.approx(
            [a * unit, 40 * unit, 80 * unit]), how


def test_a_unit_built_later_enters_service_in_its_year(tmp_path):
    """It was imported as new, in service from the first year."""
    n = _toy()
    n.generators.loc["gas a", "build_year"] = 2033
    rep, _, sys_ = _cfg(tmp_path, n)
    gas = sys_["generators"]["gas_a"]
    assert gas["in_service_year"][0] == 2033 and gas["initial_age"][0] == 0
    assert not {x.code for x in rep.approximated if x.name == "gas a"} & {"future_build"}


def test_lifetimes_ages_and_inertia(tmp_path):
    n = _toy()
    n.generators.loc["gas a", "build_year"] = 2010
    n.generators.loc["wind b", "build_year"] = 1990
    rep, _, sys_ = _cfg(tmp_path, n, lifetime_generation=40, inertia="typical")
    gens = sys_["generators"]
    assert gens["gas_a"]["life_time"][0] == 40 and gens["gas_a"]["initial_age"][0] == 20
    assert ("wind b", "past_lifetime") in {(x.name, x.code) for x in rep.approximated}
    assert gens["gas_a"]["inertia"][0] == pytest.approx(5.0)   # natural gas
    assert max(gens["wind_b"]["inertia"]) == 0.0
    assert sys_["inertia_limit_threshold"] > 0
    assert not any(gens["gas_a"].get("in_service_year") or [])
    _, _, sys_ = _cfg(tmp_path / "off", n, initial_age="zero")
    assert max(sys_["generators"]["gas_a"]["initial_age"]) == 0
    assert max(sys_["generators"]["gas_a"]["inertia"]) == 0.0
    assert sys_["inertia_limit_threshold"] == 0


def test_existing_capacity_and_unlimited_bounds(tmp_path):
    n = _toy()
    n.generators.loc["solar a", "p_nom"] = 200
    _, _, sys_ = _cfg(tmp_path, n, existing_capacity="p_nom", unlimited_factor=2)
    assert sys_["generators"]["solar_a"]["rated_power"][0] == pytest.approx(200)
    assert sys_["technologies"]["solar"]["invest_max_power"][0] == pytest.approx(800)
    peak = n.loads_t.p_set.sum(axis=1).max()
    assert sys_["technologies"]["gas"]["invest_max_power"][2] == pytest.approx(2 * peak)
    rep, _, _ = _cfg(tmp_path / "opt", _toy(), existing_capacity="p_nom_opt")
    assert _notes(rep, "approximated", "not_solved")


def test_unit_commitment_follows_committable_units(tmp_path):
    _, cfg, _ = _cfg(tmp_path)
    assert cfg["master_problem"]["use_uc_in_dispatch"] is False
    n = _toy()
    n.generators.loc["gas a", "committable"] = True
    _, cfg, _ = _cfg(tmp_path / "uc", n)
    assert cfg["master_problem"]["use_uc_in_dispatch"] is True
    _, cfg, _ = _cfg(tmp_path / "off", n, unit_commitment="off")
    assert cfg["master_problem"]["use_uc_in_dispatch"] is False


def test_pumped_hydro_depth_of_discharge_and_line_rating(tmp_path):
    rep, _, sys_ = _cfg(tmp_path, pumped_hydro="reservoir", max_dod=0.8, line_rating="s_nom")
    assert rep.created["reservoirs"] == 2 and rep.created["batteries"] == 0
    assert max(sys_["generators"]["phs_c"]["reservoir_pump_capacity"]) == pytest.approx(100)
    assert sys_["battery_technologies"]["battery"]["max_DoD"][0] == pytest.approx(0.8)
    assert sys_["transmission_lines_geo"][1]["capacity_mw"] == pytest.approx(400)


def test_carriers_take_the_users_type_and_fuel(tmp_path):
    rep, _, sys_ = _cfg(tmp_path, carriers={"gas": {"type": "Non-renewable", "fuel": "LNG"}})
    assert sys_["generators"]["gas_a"]["fuel"] == "LNG"
    assert sys_["technologies"]["gas"]["fuel"] == "LNG"
    assert rep.carriers["gas"]["fuel"] == "LNG"


def test_the_network_step_is_the_models(tmp_path):
    n = _toy(hours=16)
    n.snapshot_weightings.loc[:, :] = 3.0
    _, cfg, _ = _cfg(tmp_path, n)
    assert cfg["temporal"]["resolution_hours"] == 3
    _, cfg, _ = _cfg(tmp_path / "h", n, resolution="hourly")
    assert cfg["temporal"]["resolution_hours"] == 1


def test_a_dry_run_writes_nothing(tmp_path):
    rep = import_pypsa("toy", tmp_path / "t.esfexp", network=_toy(), dry_run=True)
    assert rep.created["nodes"] == 3 and rep.dest == ""
    assert not (tmp_path / "t.esfexp").exists()


# ── Inspection ─────────────────────────────────────────────────────────


def test_inspection_names_the_networks_friction_points():
    ins = inspect_pypsa(network=_toy())
    assert ins.electric_buses == 3 and ins.other_buses == {"battery": 1}
    assert ins.co2_limit == pytest.approx(1000 / (HOURS / 8760))
    points = {f["point"] for f in ins.frictions}
    assert {1, 2, 13, 18, 21, 23, 24, 25, 26} <= points
    assert not {6, 15, 16, 19, 22, 27} & points
    gas = next(c for c in ins.carriers if c["carrier"] == "gas")
    assert (gas["type"], gas["fuel"], gas["units"], gas["inertia_s"]) == (
        "Non-renewable", "gas", 2, 5.0)
    # The starting options are valid and import as they are
    opt = PypsaImportOptions.from_dict(ins.options)
    assert opt.co2_cap == "network" and opt.discount_rate == 0.05
    assert import_pypsa("toy", network=_toy(), options=opt, dry_run=True).created["nodes"] == 3


def test_the_command_inspects_and_reads_an_options_file(tmp_path):
    from esfex.cli import app

    n = _toy()
    n.export_to_csv_folder(str(tmp_path / "toy_csv"))
    res = CliRunner().invoke(app, ["import", "pypsa", str(tmp_path / "toy_csv"),
                                   "--inspect", "--json"])
    assert res.exit_code == 0, res.output
    doc = json.loads(res.stdout)
    assert doc["ok"] is True and doc["electric_buses"] == 3
    opts = doc["options"]
    opts["losses"] = "none"
    (tmp_path / "o.json").write_text(json.dumps(opts))
    res = CliRunner().invoke(app, ["import", "pypsa", str(tmp_path / "toy_csv"), "-o",
                                   str(tmp_path / "p.esfexp"), "--options",
                                   str(tmp_path / "o.json"), "--json"])
    assert res.exit_code == 0, res.output
    doc = json.loads(res.stdout)
    assert doc["options"]["losses"] == "none"
    res = CliRunner().invoke(app, ["import", "pypsa", str(tmp_path / "toy_csv"), "--json"])
    assert res.exit_code == 1
    assert json.loads(res.stdout)["errors"][0]["code"] == "missing_dest"


# ── The Studio's window ────────────────────────────────────────────────


def test_the_window_starts_from_the_networks_options(qapp):
    from esfex.visualization.panels.pypsa_import_dialog import PypsaImportDialog, report_text

    ins = inspect_pypsa(network=_toy()).to_dict()
    dlg = PypsaImportDialog(ins, "toy.nc", "toy.esfexp")
    assert dlg.options().to_dict() == ins["options"]
    dlg.losses.setCurrentIndex(dlg.losses.findData("none"))
    dlg.no_budget.setChecked(True)
    assert dlg.no_margin.isChecked() and not dlg.margin.isEnabled()
    opt = dlg.options()
    assert opt.losses == "none" and opt.max_annual_investment is None
    assert opt.reserve_margin is None
    dlg.no_margin.setChecked(False)
    assert dlg.margin.isEnabled() and dlg.options().reserve_margin == pytest.approx(1.15)
    text = report_text(import_pypsa("toy", network=_toy(), options=opt, dry_run=True))
    assert "loss_model = none" in text


def test_generators_declare_reserve_by_their_class(toy):
    """Every imported generator was written reservable, solar and wind
    included (tests/test_reservable_declaration.py)."""
    n, rep, cfg, root = toy
    gens = cfg["systems"]["Toy"]["generators"]
    by_fuel = {}
    for g in gens.values():
        by_fuel.setdefault(g["fuel"], set()).add(g["reservable"])
    assert by_fuel["Sun"] == {False} and by_fuel["Wind"] == {False}
    assert all(flags == {True} for fuel, flags in by_fuel.items() if fuel not in ("Sun", "Wind"))
    assert len(by_fuel) > 2
    # So do the technologies the plan can build (one of each class at least)
    techs = cfg["systems"]["Toy"]["technologies"]
    assert {k: t["reservable"] for k, t in techs.items() if k in ("solar", "gas")} == {
        "solar": False, "gas": True}
