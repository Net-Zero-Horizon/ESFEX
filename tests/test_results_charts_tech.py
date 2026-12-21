"""Technology grouping in the results charts.

Regression guard: Grid Builder systems declare generators by ``fuel``/``type``
with NO ``TechnologyConfig`` catalog. The catalog-based resolver must then fall
back to the generator's own fuel so each generator groups by its real
technology (Solar, Wind, Coal, Nuclear, …) instead of collapsing into a single
``thermal``/``Other`` bucket.
"""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

from esfex.visualization.panels import results_charts as rc


def _gen(name, fuel, gtype):
    return {"name": name, "fuel": fuel, "type": gtype, "technology": "tech_x"}


# A Grid-Builder-style fleet: real fuels, non-English names, empty tech catalog.
FLEET = [
    _gen("Hokkaido/泊発電所", "Nuclear", "Non-renewable"),
    _gen("Hokkaido/苫東厚真火力発電所", "Coal", "Non-renewable"),
    _gen("Hokkaido/石狩湾新港発電所", "Natural_gas", "Non-renewable"),
    _gen("Hokkaido/京極発電所", "Water", "Renewable"),
    _gen("Hokkaido/森地熱発電所", "Geothermal", "Renewable"),
    _gen("Hokkaido/Setana wind farm", "Wind", "Renewable"),
    _gen("Hokkaido/Tomatoh Solar", "Sun", "Renewable"),
    _gen("Hokkaido/知内発電所", "Fuel_oil", "Non-renewable"),
    _gen("Hokkaido/紋別バイオマス", "Biomass", "Renewable"),
    _gen("Hokkaido/pumped hydro", "Other", "Storage"),
]


def test_fuel_fallback_groups_by_real_technology():
    """With no technology catalog, generators resolve via their fuel."""
    gtm = rc._build_gen_tech_map(FLEET, [])  # empty tech_configs
    assert gtm, "map must not be empty when generators carry a fuel"

    expected = {
        "Hokkaido/泊発電所": ("Nuclear", "thermal"),
        "Hokkaido/苫東厚真火力発電所": ("Coal", "thermal"),
        "Hokkaido/石狩湾新港発電所": ("Gas", "thermal"),
        "Hokkaido/京極発電所": ("Hydro", "renewable"),
        "Hokkaido/森地熱発電所": ("Geothermal", "renewable"),
        "Hokkaido/Setana wind farm": ("Wind", "renewable"),
        "Hokkaido/Tomatoh Solar": ("Solar", "renewable"),
        "Hokkaido/知内発電所": ("Fuel oil", "thermal"),
        "Hokkaido/紋別バイオマス": ("Biomass", "renewable"),
        "Hokkaido/pumped hydro": ("Storage", "storage_discharge"),
    }
    for name, (label, cat) in expected.items():
        info = rc._resolve_gen_tech(name, gtm)
        assert info is not None, f"{name} unresolved"
        assert info["label"] == label, f"{name}: {info['label']} != {label}"
        assert info["category"] == cat, f"{name}: {info['category']} != {cat}"


def test_no_generator_collapses_to_other():
    """None of a real, fuel-tagged fleet should land in the 'Other' bucket."""
    gtm = rc._build_gen_tech_map(FLEET, [])
    labels = {rc._resolve_gen_tech(g["name"], gtm)["label"] for g in FLEET}
    assert "Other" not in labels


def test_real_technology_catalog_still_wins():
    """When a TechnologyConfig catalog resolves the generator, it is used
    verbatim — the fuel fallback only applies to unmapped generators."""
    gens = [{"name": "Cuba/WT1", "fuel": "Wind", "type": "Renewable",
             "technology": "tech_wind"}]
    techs = [{"key": "Cuba__tech_wind", "name": "Cuba/Wind Turbine",
              "color": "#123456", "type": "renewable"}]
    gtm = rc._build_gen_tech_map(gens, techs)
    info = rc._resolve_gen_tech("Cuba/WT1", gtm)
    assert info["label"] == "Wind Turbine"   # from catalog, not the fuel bucket
    assert info["color"] == "#123456"


def test_fuel_tech_info_helper():
    info = rc._fuel_tech_info({"name": "x", "fuel": "Coal", "type": "Non-renewable"})
    assert info["label"] == "Coal"
    assert info["category"] == "thermal"
    assert info["color"]  # a colour was assigned


def test_orient_to_node_hours_handles_transposed_demand():
    """``demand`` is stored (hours, nodes) while per-node result arrays are
    (nodes, hours). The orientation helper must normalise both to
    (nodes, hours) so a run with more nodes than hours (all of Japan: 72
    nodes > 24 h) reports the true load-shed share (69%) and not 184%.
    """
    import numpy as np

    n_hours = 24
    # Japan-scale: 72 nodes, 24 hours — the case that broke.
    demand = np.arange(n_hours * 72, dtype=float).reshape(n_hours, 72)  # (24,72)
    loss = np.arange(72 * n_hours, dtype=float).reshape(72, n_hours)    # (72,24)

    od = rc.orient_to_node_hours(demand, n_hours)
    ol = rc.orient_to_node_hours(loss, n_hours)
    assert od.shape == (72, n_hours)   # transposed
    assert ol.shape == (72, n_hours)   # already (nodes, hours) — unchanged
    # Per-hour sum is length n_hours (not truncated to the first 24 nodes).
    assert od.sum(axis=0).shape == (n_hours,)
    assert od.sum() == demand.sum()    # total invariant under transpose

    # Tokyo-scale: 5 nodes < 24 hours — both layouts already correct.
    d5 = np.zeros((n_hours, 5))
    assert rc.orient_to_node_hours(d5, n_hours).shape == (5, n_hours)
    l5 = np.zeros((5, n_hours))
    assert rc.orient_to_node_hours(l5, n_hours).shape == (5, n_hours)

    # No hour count known → passthrough (no guessing).
    assert rc.orient_to_node_hours(demand, None).shape == (n_hours, 72)


# ── A year whose dispatch window failed ──────────────────────────────
# The runner keeps every step of the year and writes NaN at the steps of
# a failed window; the charts' numbers are those of the dispatched steps.

_H = 48
_FAILED = slice(24, 36)          # 12 failed steps, 36 dispatched


def _failed_window_file(path):
    """One system, one node: coal 40 MW (full), gas 25 of 30 MW (the
    partial unit, committed from hour 4), a battery, load shed, rising
    prices; every hourly dataset is NaN at the failed steps."""
    import h5py
    import numpy as np

    def series(v):
        a = np.full((1, _H), float(v))
        a[:, _FAILED] = np.nan
        return a

    with h5py.File(path, "w") as f:
        f.attrs["temporal_resolution_hours"] = 1
        f.attrs["simulation_mode"] = "unit_commitment"
        f.create_dataset("summary_results/year", data=[2025])
        sc = f.create_group("system_configuration")
        sc.create_dataset("nodes/name", data=np.array([b"n0"]))
        gens = sc.create_group("generators")
        gens.attrs["num_generators"] = 2
        for i, (name, fuel, cost, rated) in enumerate((
                ("coal", "Coal", 50.0, 40.0), ("gas", "Gas", 80.0, 30.0))):
            gens.create_group(f"generator_{i}").attrs.update(
                name=name, fuel=fuel, fuel_cost=cost, maintenance_cost=0.0,
                rated_power=rated)
        y = f.create_group("detailed_results/year_2025_threshold_0")
        y.attrs["year"] = 2025
        y.create_dataset("generation/coal", data=series(40.0))
        y.create_dataset("generation/gas", data=series(25.0))
        status = np.r_[np.zeros(4), np.ones(_H - 4)][None, :]
        status[:, _FAILED] = np.nan
        for name in ("coal", "gas"):
            y.create_dataset(f"gen_status/{name}", data=status)
        y.create_dataset("demand", data=np.full((1, _H), 75.0))
        y.create_dataset("loss_load", data=series(0.5))
        y.create_dataset("curtailment", data=series(3.0))
        prices = np.arange(_H, dtype=float)
        prices[_FAILED] = np.nan
        y.create_dataset("electricity_prices", data=prices)
        y.create_dataset("nodal_electricity_prices", data=prices[None, :])
        y.create_dataset("CO2_emissions", data=series(2.0))
        y.create_dataset("battery_soc/bess", data=series(20.0))
        y.create_dataset("battery_charge/bess", data=series(1.0))
        y.create_dataset("battery_discharge/bess", data=series(2.0))
        pf = np.zeros((1, 1, _H))
        pf[..., _FAILED] = np.nan
        y.create_dataset("power_flow", data=pf)
    return path


def _dispatched_prices():
    import numpy as np
    p = np.arange(_H, dtype=float)
    return np.delete(p, np.arange(_H)[_FAILED])


def test_aggregate_skips_failed_steps():
    import numpy as np
    data = np.ones(_H)
    data[_FAILED] = np.nan
    assert rc._aggregate(data, "yearly")[0] == pytest.approx(36.0)
    daily = rc._aggregate(data, "daily")
    # Day 2 holds steps 24-47: 12 failed, 12 dispatched
    assert daily.tolist() == pytest.approx([24.0, 12.0])
    whole_day = np.ones(_H)
    whole_day[24:] = np.nan
    daily = rc._aggregate(whole_day, "daily")
    assert daily[0] == pytest.approx(24.0) and np.isnan(daily[1])


def test_payload_json_writes_nan_as_null():
    import json
    out = rc._payload_json({"a": [1.0, float("nan")], "b": {"c": float("inf")}})
    assert "NaN" not in out and "Infinity" not in out
    assert json.loads(out) == {"a": [1.0, None], "b": {"c": None}}


def test_uc_charts_count_the_dispatched_steps(tmp_path):
    import json

    import numpy as np
    path = _failed_window_file(tmp_path / "res.h5")

    shed = rc.UCLoadShedCurtailmentChart._build_payload(None, path, [2025])
    assert shed["load_shed_total_mwh"] == pytest.approx(0.5 * 36)
    assert shed["curtailment_total_mwh"] == pytest.approx(3.0 * 36)
    assert shed["load_shed_max_mw"] == pytest.approx(0.5)

    soc = rc.UCStorageSOCChart._build_payload(None, path, [2025])
    tot = soc["totals"]["bess"]
    assert tot["discharge_mwh"] == pytest.approx(2.0 * 36)
    assert tot["charge_mwh"] == pytest.approx(1.0 * 36)
    assert tot["capacity_mwh"] == pytest.approx(20.0)

    price = rc.UCPriceDurationChart._build_payload(None, path, [2025])
    ok = _dispatched_prices()
    assert price["mean"] == pytest.approx(ok.mean())
    assert price["voll_estimate"] == pytest.approx(ok.max())
    assert price["p95"] == pytest.approx(np.percentile(ok, 95))

    lmp = rc.UCLMPByNodeChart._build_payload(None, path, [2025])
    assert lmp["mean_by_node"] == pytest.approx([ok.mean()])

    marg = rc.UCMarginalTechChart._build_payload(None, path, [2025])
    # Gas is marginal while committed (hours 4-47) and dispatched
    assert marg["hours_marginal"]["Gas"] == 44 - 12
    assert sum(marg["hours_marginal"].values()) == 36
    assert marg["marginal_idx"][30] is None

    heat = rc.UCCommitmentHeatmapChart._build_payload(None, path, [2025])
    assert heat["status"][0][30] is None and heat["status"][0][5] == 1

    nl = rc.UCNetLoadDurationChart._build_payload(None, path, [2025])
    assert nl["peak_demand_mw"] == pytest.approx(75.0)

    ramps = rc.UCRampDistributionChart._build_payload(None, path, [2025])
    flex = rc.FlexReliabilityChart._build_payload_uc(None, path, "")
    assert flex["totals_mwh"]["loss_load"] == pytest.approx(0.5 * 36)
    assert len(flex["x_pct"]) == len(flex["ramp_sorted_mw_h"])

    # Every payload reaches the page as strict JSON
    for payload in (shed, soc, price, lmp, marg, heat, nl, ramps, flex):
        json.loads(rc._payload_json(payload),
                   parse_constant=lambda c: pytest.fail(f"{c} in payload"))


def test_planning_readers_skip_failed_steps(tmp_path):
    import h5py
    path = _failed_window_file(tmp_path / "res.h5")
    sc_key = "year_2025_threshold_0"
    with h5py.File(path, "r") as f:
        m = rc.SystemMetricsEvolutionChart._extract_metrics(
            rc.SystemMetricsEvolutionChart, f["detailed_results"][sc_key],
            sc_key, f, 1, rc._load_gen_configs(f), rc._load_bat_configs(f),
            rc._load_tech_configs(f), rc._load_bat_tech_configs(f))
    assert m["ens"] == pytest.approx(0.5 * 36)
    assert m["lolp"] == pytest.approx(1.0)          # every dispatched step
    assert m["peak_uns"] == pytest.approx(0.5)
    assert m["curtailment"] == pytest.approx(3.0 * 36 / 1e3)
    assert m["co2_total"] == pytest.approx(2.0 * 36 / 1e6)
    assert m["storage_cap"] == pytest.approx(20.0)
    for v in m.values():
        assert v == v, m                              # no NaN

    # Net load = demand − solar, NaN at the failed steps
    with h5py.File(path, "a") as f:
        f["detailed_results"][sc_key]["generation/solar"] = (
            f["detailed_results"][sc_key]["generation/coal"][()] * 0.0)
    flex = rc.FlexReliabilityChart._build_payload_planning(
        rc.FlexReliabilityChart, path, "")
    assert flex["ens_year_mwh"] == pytest.approx([0.5 * 36])
    # Ramps of the dispatched steps only, none across the gap
    assert flex["ramp_curves_mw_h"][0] == pytest.approx([0.0] * 34)

    cf = rc.CarbonPenaltyChart._build_payload(rc.CarbonPenaltyChart, path, [2025])
    assert cf["co2_mt"] == pytest.approx([2.0 * 36 / 1e6])
    assert cf["loss_load_mwh"] == pytest.approx([0.5 * 36])
