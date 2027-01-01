"""OSeMOSYS models as ESFEX projects: ``esfex.io.osemosys_import`` and the
``esfex import osemosys`` command, on small models written here with otoole."""

from __future__ import annotations

import json
import math
from importlib.resources import files
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml
from typer.testing import CliRunner

otoole = pytest.importorskip("otoole")

from esfex.io.osemosys_import import (  # noqa: E402
    OsemosysImportError,
    OsemosysImportOptions,
    _spread,
    _tranches,
    import_osemosys,
    inspect_osemosys,
    load_options,
    read_model,
)

PJ = 1e9 / 3600.0          # MWh per PJ
R = "R1"
HOURS = 8760


# ── Models ─────────────────────────────────────────────────────────────


def _write(path: Path, sets: dict, params: dict, fmt: str = "datafile") -> Path:
    """A model as otoole writes it: every parameter with OSeMOSYS's default."""
    from otoole.convert import write

    cfg_path = Path(str(files("otoole") / "preprocess" / "config.yaml"))
    cfg = yaml.safe_load(cfg_path.read_text())
    inputs, defaults = {}, {}
    for name, spec in cfg.items():
        if spec["type"] == "set":
            inputs[name] = pd.DataFrame({"VALUE": list(sets.get(name, []))})
        elif spec["type"] == "param":
            idx = spec["indices"]
            rows = [(*k, v) for k, v in params.get(name, {}).items()]
            inputs[name] = pd.DataFrame(rows, columns=[*idx, "VALUE"]).set_index(idx)
            defaults[name] = spec.get("default", 0)
    write(str(cfg_path), fmt, str(path), inputs, defaults)
    return path


def _timeslices():
    """2 seasons x 2 day types (5 + 2 days) x 2 brackets (14 h day, 10 h night)."""
    ts, ys, conv, weight = [], {}, {}, {}
    for s in (1, 2):
        for d, dshare in ((1, 5 / 7), (2, 2 / 7)):
            for h, hshare in ((1, 14 / 24), (2, 10 / 24)):
                t = f"S{s}{'WE'[d - 1]}{'DN'[h - 1]}"
                ts.append(t)
                ys[t] = 0.5 * dshare * hshare
                conv[t] = (s, d, h)
                weight[t] = ys[t] * (1.25 if h == 1 else 0.75) * (1.1 if s == 2 else 1.0) \
                    * (0.9 if d == 2 else 1.0)
    total = sum(weight.values())
    return ts, ys, conv, {t: w / total for t, w in weight.items()}


def _structure(p: dict, years, ts, ys, conv) -> None:
    for t in ts:
        s, d, h = conv[t]
        p["Conversionls"][(t, s)] = 1
        p["Conversionld"][(t, d)] = 1
        p["Conversionlh"][(t, h)] = 1
    for y in years:
        for t in ts:
            p["YearSplit"][(t, y)] = ys[t]
        p["DaySplit"][(1, y)] = 14 / 8760
        p["DaySplit"][(2, y)] = 10 / 8760
        for s in (1, 2):
            p["DaysInDayType"][(s, 1, y)] = 5
            p["DaysInDayType"][(s, 2, y)] = 2


def _params() -> dict:
    from collections import defaultdict

    return defaultdict(dict)


def _two_nodes(years=(2030, 2031, 2032), battery=True):
    """Two electricity nodes joined by a line working both ways; gas with its
    supply, wind, solar and a battery."""
    years = list(years)
    ts, ys, conv, prof = _timeslices()
    techs = ["NGSUP", "CCGT_A", "OCGT_B", "WIND_A", "SOLAR_B", "TRN_AB"]
    techs += ["BAT_B"] if battery else []
    sets = {"REGION": [R], "YEAR": years, "TIMESLICE": ts, "FUEL": ["ELA", "ELB", "NG"],
            "TECHNOLOGY": techs, "MODE_OF_OPERATION": [1, 2], "EMISSION": ["CO2"],
            "SEASON": [1, 2], "DAYTYPE": [1, 2], "DAILYTIMEBRACKET": [1, 2],
            "STORAGE": ["BATSTO"] if battery else []}
    p = _params()
    p["DiscountRate"][(R,)] = 0.05
    _structure(p, years, ts, ys, conv)
    for k, y in enumerate(years):
        for t in ts:
            for f in ("ELA", "ELB"):
                p["SpecifiedDemandProfile"][(R, f, t, y)] = prof[t]
            day = conv[t][2] == 1
            s1 = conv[t][0] == 1
            p["CapacityFactor"][(R, "WIND_A", t, y)] = (0.35 if day else 0.45) if s1 \
                else (0.25 if day else 0.30)
            p["CapacityFactor"][(R, "SOLAR_B", t, y)] = (0.40 if s1 else 0.50) if day else 0.0
        p["SpecifiedAnnualDemand"][(R, "ELA", y)] = 10.0 * 1.05 ** k
        p["SpecifiedAnnualDemand"][(R, "ELB", y)] = 6.0 * 1.08 ** k
        p["EmissionsPenalty"][(R, "CO2", y)] = 30.0 + 5 * k
        p["OutputActivityRatio"][(R, "NGSUP", "NG", 1, y)] = 1
        p["VariableCost"][(R, "NGSUP", 1, y)] = 6.0 * 1.02 ** k
        p["EmissionActivityRatio"][(R, "NGSUP", "CO2", 1, y)] = 0.0561
        p["InputActivityRatio"][(R, "CCGT_A", "NG", 1, y)] = 1 / 0.55
        p["OutputActivityRatio"][(R, "CCGT_A", "ELA", 1, y)] = 1
        p["CapitalCost"][(R, "CCGT_A", y)] = 900
        p["FixedCost"][(R, "CCGT_A", y)] = 20
        p["VariableCost"][(R, "CCGT_A", 1, y)] = 2
        p["ResidualCapacity"][(R, "CCGT_A", y)] = 0.4 if k < 2 else 0.25
        p["InputActivityRatio"][(R, "OCGT_B", "NG", 1, y)] = 1 / 0.35
        p["OutputActivityRatio"][(R, "OCGT_B", "ELB", 1, y)] = 1
        p["CapitalCost"][(R, "OCGT_B", y)] = 500
        p["FixedCost"][(R, "OCGT_B", y)] = 10
        p["VariableCost"][(R, "OCGT_B", 1, y)] = 3
        p["OutputActivityRatio"][(R, "WIND_A", "ELA", 1, y)] = 1
        p["CapitalCost"][(R, "WIND_A", y)] = 1300
        p["FixedCost"][(R, "WIND_A", y)] = 35
        p["RETagTechnology"][(R, "WIND_A", y)] = 1
        p["OutputActivityRatio"][(R, "SOLAR_B", "ELB", 1, y)] = 1
        p["CapitalCost"][(R, "SOLAR_B", y)] = 700 - 50 * k
        p["FixedCost"][(R, "SOLAR_B", y)] = 12
        p["RETagTechnology"][(R, "SOLAR_B", y)] = 1
        p["TotalAnnualMaxCapacity"][(R, "SOLAR_B", y)] = 2.0
        p["InputActivityRatio"][(R, "TRN_AB", "ELA", 1, y)] = 1
        p["OutputActivityRatio"][(R, "TRN_AB", "ELB", 1, y)] = 0.97
        p["InputActivityRatio"][(R, "TRN_AB", "ELB", 2, y)] = 1
        p["OutputActivityRatio"][(R, "TRN_AB", "ELA", 2, y)] = 0.97
        p["ResidualCapacity"][(R, "TRN_AB", y)] = 0.3
        p["CapitalCost"][(R, "TRN_AB", y)] = 400
        if battery:
            p["InputActivityRatio"][(R, "BAT_B", "ELB", 1, y)] = 1 / 0.95
            p["OutputActivityRatio"][(R, "BAT_B", "ELB", 2, y)] = 0.95
            p["CapitalCost"][(R, "BAT_B", y)] = 300
            p["CapitalCostStorage"][(R, "BATSTO", y)] = 55000
            p["MinStorageCharge"][(R, "BATSTO", y)] = 0.1
            p["ResidualStorageCapacity"][(R, "BATSTO", y)] = 0
    for t in techs:
        p["CapacityToActivityUnit"][(R, t)] = 31.536
    for t, life in (("NGSUP", 50), ("CCGT_A", 30), ("OCGT_B", 25), ("WIND_A", 25),
                    ("SOLAR_B", 25), ("TRN_AB", 40), ("BAT_B", 15)):
        if t in techs:
            p["OperationalLife"][(R, t)] = life
    if battery:
        p["TechnologyToStorage"][(R, "BAT_B", "BATSTO", 1)] = 1
        p["TechnologyFromStorage"][(R, "BAT_B", "BATSTO", 2)] = 1
        p["OperationalLifeStorage"][(R, "BATSTO")] = 15
    return sets, p


def _staged():
    """One region: high voltage, a one-way distribution stage (95 %) and the
    demand after it; gas before the stage, rooftop solar after it."""
    years = [2030, 2031]
    ts, ys, conv, prof = _timeslices()
    sets = {"REGION": [R], "YEAR": years, "TIMESLICE": ts, "FUEL": ["ELC_HV", "ELC_LV", "NG"],
            "TECHNOLOGY": ["NGSUP", "GAS", "DIST", "ROOFPV"], "MODE_OF_OPERATION": [1],
            "SEASON": [1, 2], "DAYTYPE": [1, 2], "DAILYTIMEBRACKET": [1, 2]}
    p = _params()
    _structure(p, years, ts, ys, conv)
    for y in years:
        for t in ts:
            p["SpecifiedDemandProfile"][(R, "ELC_LV", t, y)] = prof[t]
            p["CapacityFactor"][(R, "ROOFPV", t, y)] = 0.5 if conv[t][2] == 1 else 0.0
        p["SpecifiedAnnualDemand"][(R, "ELC_LV", y)] = 5.0
        p["OutputActivityRatio"][(R, "NGSUP", "NG", 1, y)] = 1
        p["VariableCost"][(R, "NGSUP", 1, y)] = 6.0
        p["InputActivityRatio"][(R, "GAS", "NG", 1, y)] = 2
        p["OutputActivityRatio"][(R, "GAS", "ELC_HV", 1, y)] = 1
        p["ResidualCapacity"][(R, "GAS", y)] = 0.3
        p["InputActivityRatio"][(R, "DIST", "ELC_HV", 1, y)] = 1
        p["OutputActivityRatio"][(R, "DIST", "ELC_LV", 1, y)] = 0.95
        p["OutputActivityRatio"][(R, "ROOFPV", "ELC_LV", 1, y)] = 1
        p["CapitalCost"][(R, "ROOFPV", y)] = 900
    for t in sets["TECHNOLOGY"]:
        p["CapacityToActivityUnit"][(R, t)] = 31.536
        p["OperationalLife"][(R, t)] = 30
    return sets, p


def _two_regions():
    """Two regions with a gas plant and a demand each, trading electricity."""
    years = [2030, 2031]
    ts, ys, conv, prof = _timeslices()
    sets = {"REGION": ["R1", "R2"], "YEAR": years, "TIMESLICE": ts, "FUEL": ["ELC", "NG"],
            "TECHNOLOGY": ["NGSUP", "GAS"], "MODE_OF_OPERATION": [1],
            "SEASON": [1, 2], "DAYTYPE": [1, 2], "DAILYTIMEBRACKET": [1, 2]}
    p = _params()
    _structure(p, years, ts, ys, conv)
    for r, demand in (("R1", 4.0), ("R2", 2.0)):
        p["DiscountRate"][(r,)] = 0.05
        for y in years:
            for t in ts:
                p["SpecifiedDemandProfile"][(r, "ELC", t, y)] = prof[t]
            p["SpecifiedAnnualDemand"][(r, "ELC", y)] = demand
            p["OutputActivityRatio"][(r, "NGSUP", "NG", 1, y)] = 1
            p["VariableCost"][(r, "NGSUP", 1, y)] = 6.0
            p["InputActivityRatio"][(r, "GAS", "NG", 1, y)] = 2
            p["OutputActivityRatio"][(r, "GAS", "ELC", 1, y)] = 1
            p["ResidualCapacity"][(r, "GAS", y)] = 0.3
        for t in sets["TECHNOLOGY"]:
            p["CapacityToActivityUnit"][(r, t)] = 31.536
            p["OperationalLife"][(r, t)] = 30
    for y in years:   # otoole's standard configuration: no partner region
        p["TradeRoute"][("R1", "ELC", y)] = 1
    return sets, p


def _project(path: Path, tmp_path: Path):
    """The configuration of the project at *path*, extracted, and its folder."""
    from esfex.visualization.data.project_bundle import import_project

    cfg = import_project(path, tmp_path / "extracted")
    return yaml.safe_load(cfg.read_text()), cfg.parent


def _imported(tmp_path: Path, model=None, **options):
    """Report, configuration and folder of a model imported with *options*."""
    sets, p = model if model is not None else _two_nodes()
    tmp_path.mkdir(parents=True, exist_ok=True)
    src = _write(tmp_path / "model.txt", sets, p)
    rep = import_osemosys(src, tmp_path / "p.esfexp", options=options)
    cfg, root = _project(tmp_path / "p.esfexp", tmp_path)
    return rep, cfg, root


@pytest.fixture(scope="module")
def two_nodes(tmp_path_factory):
    return _imported(tmp_path_factory.mktemp("two_nodes"))


def _notes(rep, kind, code):
    return [x for x in getattr(rep, kind) if x.code == code]


def _node(cfg, system, name):
    return cfg["systems"][system]["nodes"]["node_names"].index(name)


# ── Rules ──────────────────────────────────────────────────────────────


def test_a_capacity_trajectory_is_steps_in_service_without_a_gap():
    assert _tranches(np.array([400.0, 400.0, 250.0])) == [(250.0, 1, 3), (150.0, 1, 2)]
    assert _tranches(np.array([0.0, 100.0, 100.0])) == [(100.0, 2, 3)]
    assert _tranches(np.zeros(3)) == []


def test_days_are_shared_among_day_types_by_their_share():
    kinds = _spread(14, np.array([5.0, 2.0]))
    assert kinds.count(0) == 10 and kinds.count(1) == 4
    assert all(kinds[i] + kinds[i + 1] < 2 for i in range(len(kinds) - 1))


def test_the_model_is_read_with_osemosys_defaults(tmp_path):
    d = read_model(_write(tmp_path / "m.txt", *_two_nodes()))
    assert d.years() == [2030, 2031, 2032]
    assert d.members("TECHNOLOGY")[:2] == ["NGSUP", "CCGT_A"]
    assert d.default("DiscountRate") == pytest.approx(0.05)
    with pytest.raises(OsemosysImportError) as err:
        read_model(tmp_path / "nothing.txt")
    assert err.value.code == "missing_file"


def test_reading_a_model_does_not_flood_the_log(tmp_path, caplog):
    import logging

    src = _write(tmp_path / "m.txt", *_two_nodes())
    with caplog.at_level(logging.DEBUG):
        caplog.clear()                      # only what reading the model logs
        logging.getLogger().info("before")
        read_model(src)
        logging.getLogger().info("after")
    assert [r.getMessage() for r in caplog.records] == ["before", "after"]


def test_the_inspection_names_the_roles_and_frictions(tmp_path):
    ins = inspect_osemosys(_write(tmp_path / "m.txt", *_two_nodes())).to_dict()
    assert ins["electricity_fuels"] == {R: ["ELA", "ELB"]}
    roles = {t["technology"]: t["role"] for t in ins["technologies"]}
    assert roles == {"NGSUP": "supply", "CCGT_A": "generator", "OCGT_B": "generator",
                     "WIND_A": "generator", "SOLAR_B": "generator", "TRN_AB": "line",
                     "BAT_B": "storage"}
    opt = ins["options"]
    assert opt["energy_unit"] == "PJ" and opt["co2_emission"] == "CO2"
    assert opt["first_year"] == 2030 and opt["last_year"] == 2032
    assert opt["technologies"]["CCGT_A"] == {"type": "Non-renewable", "fuel": "NG"}
    assert opt["technologies"]["WIND_A"] == {"type": "Renewable", "fuel": "Wind"}
    assert opt["electric_links"] == {"TRN_AB": "line"}
    assert ins["storages"][0]["kind"] == "battery"
    ng = next(f for f in ins["fuels"] if f["fuel"] == "NG")
    assert ng["price_first_year"] == pytest.approx(6e6 / PJ)
    assert ng["co2_t_per_mwh"] == pytest.approx(0.0561e6 / PJ)
    points = {f["point"] for f in ins["frictions"]}
    assert {3, 4, 5, 6, 11, 12, 16, 23, 29}.issubset(points)
    # Options given are kept
    ins = inspect_osemosys(tmp_path / "m.txt", options={"energy_unit": "TWh"}).to_dict()
    assert ins["options"]["energy_unit"] == "TWh"


def test_the_hours_follow_the_seasons_days_and_brackets(two_nodes):
    rep, cfg, root = two_nodes
    assert rep.timeslices == "structure" and rep.hours == 3 * HOURS
    demand = np.loadtxt(next(root.rglob("ELA.csv")), delimiter=",")
    assert demand.shape == (3 * HOURS,)
    assert demand[:HOURS].sum() == pytest.approx(10.0 * PJ, rel=1e-6)
    assert demand[HOURS:2 * HOURS].sum() == pytest.approx(10.5 * PJ, rel=1e-6)
    day = demand[:24]
    assert np.allclose(day[:14], day[0]) and np.allclose(day[14:], day[14])
    assert day[0] / day[14] == pytest.approx(1.25 / 0.75, rel=1e-5)   # CSV: 6 digits
    # Season 2, a weekday: 1.1 times season 1's, less its one extra day (183 vs 182)
    assert demand[4380] / demand[0] == pytest.approx(1.1, rel=0.01)
    weekend = np.isclose(demand[:4380], demand[0] * 0.9) | np.isclose(demand[:4380],
                                                                      demand[14] * 0.9)
    assert abs(weekend.sum() - 2 / 7 * 4380) <= 24


def test_a_line_working_both_ways_is_a_link_with_its_loss(two_nodes):
    rep, cfg, _ = two_nodes
    s = cfg["systems"][R]
    assert s["nodes"]["node_names"] == ["ELA", "ELB"]
    conv = s["acdc_converters"]
    assert len(conv) == 2
    assert conv[0]["efficiency_rectify"] == pytest.approx(math.sqrt(0.97))
    assert s["nodes"]["nodes_connections"] == [0.0, 300.0, 300.0, 0.0]
    assert s["nodes"]["transference_invest_cost"] == pytest.approx([4e5, 4e5])
    assert rep.created["dc_links"] == 1 and rep.created["expandable_branches"] == 1


def test_an_ac_line_carries_its_loss_as_resistance(tmp_path):
    rep, cfg, _ = _imported(tmp_path, line_model="ac")
    assert rep.created["lines"] == 1 and rep.created["dc_links"] == 0
    s = cfg["systems"][R]
    assert not s.get("acdc_converters")


def test_existing_units_are_the_steps_of_residual_capacity(two_nodes):
    _, cfg, _ = two_nodes
    gens = cfg["systems"][R]["generators"]
    a = _node(cfg, R, "ELA")
    big, small = gens["CCGT_A_1"], gens["CCGT_A_2"]
    assert big["rated_power"][a] == pytest.approx(250.0) and big["life_time"][a] == 30
    assert small["rated_power"][a] == pytest.approx(150.0) and small["life_time"][a] == 2
    assert big["fuel"] == "NG"
    assert big["eff_at_rated"][a] == pytest.approx(0.55, rel=1e-5)
    assert big["fuel_cost"][a] == pytest.approx(6e6 / PJ / 0.55, rel=1e-5)
    assert big["maintenance_cost"][a] == pytest.approx(2e6 / PJ)
    assert big["fixed_cost"][a] == pytest.approx(20000.0)


def test_one_unit_stands_for_the_trajectory_when_asked(tmp_path):
    rep, cfg, _ = _imported(tmp_path, residual_capacity="one_unit")
    gens = cfg["systems"][R]["generators"]
    assert list(gens) == ["CCGT_A"]
    assert _notes(rep, "approximated", "residual_one_unit")


def test_a_unit_built_later_enters_service_in_its_year(tmp_path):
    sets, p = _two_nodes()
    for k, y in enumerate((2030, 2031, 2032)):
        p["ResidualCapacity"][(R, "OCGT_B", y)] = 0.0 if k == 0 else 0.1
    rep, cfg, _ = _imported(tmp_path, (sets, p))
    s = cfg["systems"][R]
    assert s["generators"]["OCGT_B"]["rated_power"][_node(cfg, R, "ELB")] == pytest.approx(100)
    assert s["generators"]["OCGT_B"]["in_service_year"][_node(cfg, R, "ELB")] == 2031
    assert not s.get("outage_schedule")


def test_candidates_take_their_costs_and_limits(two_nodes, tmp_path):
    rep, cfg, _ = two_nodes
    techs = cfg["systems"][R]["technologies"]
    b = _node(cfg, R, "ELB")
    assert techs["SOLAR_B"]["invest_cost"][b] == pytest.approx(700e3)
    assert techs["SOLAR_B"]["invest_max_power"][b] == pytest.approx(2000.0)
    assert techs["SOLAR_B"]["type"] == "Renewable" and techs["SOLAR_B"]["fuel"] == "Sun"
    assert {n.name for n in _notes(rep, "approximated", "unlimited")} >= {"WIND_A", "CCGT_A"}
    _, cfg, _ = _imported(tmp_path, yearly_costs="mean")
    assert cfg["systems"][R]["technologies"]["SOLAR_B"]["invest_cost"][b] == pytest.approx(650e3)


def test_the_fuel_price_and_co2_come_from_its_supply(two_nodes, tmp_path):
    _, cfg, _ = two_nodes
    ng = cfg["systems"][R]["fuels"]["NG"]
    assert ng["emission_factor"] == pytest.approx(0.0561e6 / PJ)
    assert ng["price_growth_rate"] == pytest.approx(0.02)
    _, cfg, _ = _imported(tmp_path, price_growth="none", fuel_prices={"NG": 30.0})
    s = cfg["systems"][R]
    assert s["fuels"]["NG"]["price_growth_rate"] == 0.0
    a = _node(cfg, R, "ELA")
    assert s["generators"]["CCGT_A_1"]["fuel_cost"][a] == pytest.approx(30.0 / 0.55, rel=1e-5)


def test_electric_storage_is_a_battery_technology(two_nodes):
    _, cfg, _ = two_nodes
    bat = cfg["systems"][R]["battery_technologies"]["BATSTO"]
    b = _node(cfg, R, "ELB")
    assert bat["invest_cost_energy"][b] == pytest.approx(55000e6 / PJ)
    assert bat["invest_cost_power"][b] == pytest.approx(300e3 / 0.95)
    assert bat["efficiency_charge"][b] == pytest.approx(0.95, rel=1e-5)
    assert bat["efficiency_discharge"][b] == pytest.approx(0.95)
    assert bat["max_DoD"][b] == pytest.approx(0.9)


def test_a_models_reserve_margin_switches_the_adequacy_rule_on(tmp_path):
    sets, p = _two_nodes(battery=False)
    for k, y in enumerate((2030, 2031, 2032)):
        p.setdefault("ReserveMarginTagFuel", {})[(R, "ELA", y)] = 1
        p.setdefault("ReserveMargin", {})[(R, y)] = 1.1 + 0.05 * k
    for choice, margin in (("largest", 1.2), ("first", 1.1)):
        rep, cfg, _ = _imported(tmp_path / choice, model=(sets, p), reserve_margin=choice)
        s = cfg["systems"][R]
        assert s["planning_reserve"] is True
        assert s["reserve_margin"] == pytest.approx(margin)


def test_policies_are_written(two_nodes, tmp_path):
    rep, cfg, _ = two_nodes
    s = cfg["systems"][R]
    assert s["penalties"]["CO2_cost"] == pytest.approx(30.0)
    assert s["discount_rate"] == pytest.approx(0.05)
    # The model has no reserve margin: the project has no adequacy rule
    assert s["planning_reserve"] is False
    assert s["co2_budget"]["enabled"] is False
    assert _notes(rep, "approximated", "co2_price_path")
    sets, p = _two_nodes()
    for k, y in enumerate((2030, 2031, 2032)):
        p["AnnualEmissionLimit"][(R, "CO2", y)] = 0.3 - 0.05 * k
        p["REMinProductionTarget"][(R, y)] = 0.2 * k
    rep, cfg, _ = _imported(tmp_path / "a", (sets, p))
    s = cfg["systems"][R]
    assert s["co2_budget"]["enabled"] is True
    assert s["co2_budget"]["annual_budget"] == pytest.approx(0.2e6)
    assert s["target_re_penetration"] == pytest.approx(0.4)
    # Each year of the model keeps its own target (0 in 2030: none)
    assert s["target_re_penetration_by_year"] == pytest.approx({2031: 0.2, 2032: 0.4})
    assert _notes(rep, "approximated", "co2_soft")
    _, cfg, _ = _imported(tmp_path / "b", (sets, p), co2_cap="first",
                          target_re_penetration=0.0)
    s = cfg["systems"][R]
    assert s["co2_budget"]["annual_budget"] == pytest.approx(0.3e6)
    assert s["target_re_penetration"] == 0.0
    assert not s.get("target_re_penetration_by_year")


def test_yearly_investment_limits_are_custom_constraints(tmp_path):
    sets, p = _two_nodes()
    for y in (2030, 2031, 2032):
        p["TotalAnnualMaxCapacityInvestment"][(R, "WIND_A", y)] = 0.2
    p["TotalAnnualMinCapacity"][(R, "SOLAR_B", 2032)] = 0.5
    rep, cfg, _ = _imported(tmp_path / "a", (sets, p))
    rows = {c["name"]: c for c in cfg["systems"][R]["custom_constraints"]}
    wind = rows["osemosys_max_invest_WIND_A_2031"]
    assert wind["sense"] == "<=" and wind["rhs"] == pytest.approx(200.0)
    assert wind["terms"][0]["index"] == [2031, "WIND_A", "all"]
    solar = rows["osemosys_min_capacity_SOLAR_B_2032"]
    assert solar["sense"] == ">=" and solar["rhs"] == pytest.approx(500.0)
    assert [t["index"][0] for t in solar["terms"]] == [2030, 2031, 2032]
    techs = cfg["systems"][R]["technologies"]
    assert techs["WIND_A"]["invest_max_power"][_node(cfg, R, "ELA")] == pytest.approx(600.0)
    rep, cfg, _ = _imported(tmp_path / "b", (sets, p), investment_limits="off")
    assert not cfg["systems"][R].get("custom_constraints")
    assert _notes(rep, "not_imported", "investment_limits")


def test_a_loss_stage_joins_its_fuels_into_one_node(tmp_path):
    rep, cfg, root = _imported(tmp_path / "a", _staged())
    s = cfg["systems"][R]
    assert s["nodes"]["node_names"] == ["ELC_HV"]
    demand = np.loadtxt(next(root.rglob("ELC_HV.csv")), delimiter=",")
    assert demand[:HOURS].sum() == pytest.approx(5.0 * PJ / 0.95, rel=1e-6)
    assert _notes(rep, "approximated", "loss_stage")
    assert [n.name for n in _notes(rep, "approximated", "downstream_plant")] == ["ROOFPV"]
    assert "ROOFPV" in s["technologies"]
    rep, cfg, _ = _imported(tmp_path / "b", _staged(), downstream_plants="skip")
    assert "ROOFPV" not in cfg["systems"][R].get("technologies", {})


def test_regions_are_systems_joined_by_their_trade(tmp_path):
    rep, cfg, _ = _imported(tmp_path / "a", _two_regions())
    assert rep.systems == ["R1", "R2"]
    assert cfg["meta_network"]["systems"] == ["R1", "R2"]
    assert len(cfg["meta_network"]["systems_links"]) == 1
    assert rep.created["inter_system_links"] == 1
    rep, cfg, _ = _imported(tmp_path / "b", _two_regions(), regions="one_system")
    (name,) = rep.systems
    assert cfg["systems"][name]["nodes"]["node_names"] == ["R1_ELC", "R2_ELC"]
    assert rep.created["dc_links"] == 1
    assert _notes(rep, "approximated", "trade_route")


def test_a_datafile_and_a_csv_folder_read_alike(tmp_path):
    sets, p = _two_nodes()
    a = import_osemosys(_write(tmp_path / "m.txt", sets, p), dry_run=True)
    b = import_osemosys(_write(tmp_path / "csv", sets, p, fmt="csv"), dry_run=True)
    assert a.created == b.created and a.created["generators"] == 2


def test_an_hour_map_and_a_demand_profile_keep_each_timeslice_s_energy(tmp_path):
    ts = _timeslices()[0]
    hours = np.repeat(np.arange(len(ts)), HOURS // len(ts))
    (tmp_path / "map.csv").write_text("timeslice\n" + "\n".join(ts[i] for i in hours) + "\n")
    shape = 1.0 + 0.5 * np.sin(np.arange(HOURS) * 2 * np.pi / 24)
    pd.DataFrame({"ELA": shape}).to_csv(tmp_path / "shape.csv", index=False)
    rep, _, root = _imported(tmp_path, timeslices="hour_map",
                             hour_map=str(tmp_path / "map.csv"),
                             demand_profiles=str(tmp_path / "shape.csv"))
    assert rep.timeslices == "hour_map"
    demand = np.loadtxt(next(root.rglob("ELA.csv")), delimiter=",")
    assert demand[:HOURS].sum() == pytest.approx(10.0 * PJ, rel=1e-6)
    assert np.ptp(demand[:24]) > 0                       # the shape, not flat


def test_the_project_loads_and_a_dry_run_writes_nothing(two_nodes, tmp_path):
    from esfex.config.loader import load_config

    rep, cfg, root = two_nodes
    conf = load_config(str(root / "config.yaml"))
    assert list(conf.systems) == [R]
    assert rep.run.endswith("--years 3") and rep.date_start == "01/01/2030 00:00"
    sets, p = _two_nodes()
    dry = import_osemosys(_write(tmp_path / "m.txt", sets, p), tmp_path / "d.esfexp",
                          dry_run=True)
    assert dry.dest == "" and not (tmp_path / "d.esfexp").exists()


def test_options_reject_unknown_keys_and_values(tmp_path):
    for bad in ({"nonsense": 1}, {"line_model": "cubic"}, {"co2_cap": "value"},
                {"timeslices": "hour_map"}, {"technologies": {"X": {"type": "x"}}},
                {"season_starts": {"1": "31/02"}}, {"first_year": 2035, "last_year": 2030}):
        with pytest.raises(OsemosysImportError) as err:
            OsemosysImportOptions.from_dict(bad)
        assert err.value.code == "bad_options", bad
    f = tmp_path / "o.yaml"
    f.write_text("line_model: ac\nload_shedding_cost: 9000\nseason_starts: {1: 01/12, 2: 01/06}\n")
    opt = load_options(f)
    assert opt.line_model == "ac" and opt.load_shedding_cost == 9000
    assert opt.season_starts == {"1": "01/12", "2": "01/06"}       # seasons are names
    src = _write(tmp_path / "m.txt", *_two_nodes())
    with pytest.raises(OsemosysImportError) as err:
        import_osemosys(src, dry_run=True, options={"first_year": 2020})
    assert err.value.code == "bad_options"


def test_the_command_imports_and_inspects(tmp_path):
    from esfex.cli import app

    src = _write(tmp_path / "m.txt", *_two_nodes())
    res = CliRunner().invoke(app, ["import", "osemosys", str(src), "--inspect", "--json"])
    assert res.exit_code == 0, res.output
    doc = json.loads(res.stdout)
    assert doc["schema"] == "esfex.import-osemosys/1" and doc["ok"] is True
    assert doc["options"]["energy_unit"] == "PJ"
    (tmp_path / "o.yaml").write_text("line_model: ac\n")
    res = CliRunner().invoke(app, ["import", "osemosys", str(src), "-o",
                                   str(tmp_path / "p.esfexp"), "--options",
                                   str(tmp_path / "o.yaml"), "--json"])
    assert res.exit_code == 0, res.output
    doc = json.loads(res.stdout)
    assert doc["created"]["lines"] == 1 and doc["run"].endswith("--years 3")
    assert (tmp_path / "p.esfexp").is_file()
    res = CliRunner().invoke(app, ["import", "osemosys", str(src), "--json"])
    assert res.exit_code == 1
    assert json.loads(res.stdout)["errors"][0]["code"] == "missing_dest"
    res = CliRunner().invoke(app, ["import", "osemosys", str(tmp_path / "none.txt"),
                                   "-o", str(tmp_path / "q.esfexp"), "--json"])
    assert res.exit_code == 1
    assert json.loads(res.stdout)["errors"][0]["code"] == "missing_file"


# ── The Studio's window ────────────────────────────────────────────────


def test_the_window_starts_from_the_models_options(qapp, tmp_path):
    from esfex.visualization.panels.osemosys_import_dialog import (
        OsemosysImportDialog,
        report_text,
    )

    src = _write(tmp_path / "m.txt", *_two_nodes())
    ins = inspect_osemosys(src).to_dict()
    dlg = OsemosysImportDialog(ins, str(src), str(tmp_path / "m.esfexp"))
    assert dlg.options().to_dict() == ins["options"]
    dlg.line_model.setCurrentIndex(dlg.line_model.findData("ac"))
    dlg.no_budget.setChecked(True)
    opt = dlg.options()
    assert opt.line_model == "ac" and opt.max_annual_investment is None
    text = report_text(import_osemosys(src, options=opt, dry_run=True))
    assert "--years 3" in text


def test_generators_declare_reserve_by_their_class(tmp_path):
    """Every imported generator was written reservable, wind and solar
    included (tests/test_reservable_declaration.py)."""
    from esfex.config.schema import default_reservable

    sets, p = _two_nodes()
    for y in (2030, 2031, 2032):
        p["ResidualCapacity"][(R, "WIND_A", y)] = 0.2
        p["ResidualCapacity"][(R, "SOLAR_B", y)] = 0.1
    _, cfg, _ = _imported(tmp_path, (sets, p))
    gens = cfg["systems"][R]["generators"]
    declared = {k: g["reservable"] for k, g in gens.items()}
    assert declared == {k: default_reservable(g["type"], g["fuel"]) for k, g in gens.items()}
    assert declared["WIND_A"] is False and declared["SOLAR_B"] is False
    assert any(declared.values())
