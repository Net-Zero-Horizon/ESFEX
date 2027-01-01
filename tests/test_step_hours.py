"""The same year in steps of one and of two hours gives the same energy,
income and hours in the results file and in the Studio."""

from types import SimpleNamespace

import h5py
import numpy as np
import pytest

from esfex.runner import YearResults
from tests.test_runner import _create_orchestrator

YEAR = "year_2025_threshold_0"


def _file(path, tres, *, units=True):
    """A year whose pairs of hours are equal, in steps of *tres* hours."""
    rng = np.random.default_rng(3)
    steps = 8760 // tres

    def series(low, high, nodes=2):
        return np.repeat(rng.uniform(low, high, (nodes, 4380)), 2 // tres, axis=1)

    with h5py.File(path, "w") as f:
        f.attrs["temporal_resolution_hours"] = tres
        f.attrs["num_nodes"] = 2
        f.attrs["subsystem_names"] = ["A", "B"]
        f.attrs["subsystem_offsets"] = [0, 1]
        f.attrs["subsystem_node_counts"] = [1, 1]
        gens = f.create_group("system_configuration/generators")
        gens.attrs["num_generators"] = 2
        y = f.create_group(f"detailed_results/{YEAR}")
        y.attrs.update(year=2025, total_cost=1e6, co2_emissions=1.0)
        prices = series(1, 90)
        y.create_dataset("nodal_electricity_prices", data=prices)
        y.create_dataset("electricity_prices", data=prices.mean(axis=0))
        for i, (unit, kind) in enumerate((("A - gas", "Non-renewable"), ("B - solar", "Renewable"))):
            out = series(0, 50) * [[i == 0], [i == 1]]
            gens.create_group(f"generator_{i}").attrs.update(
                name=unit.replace(" - ", "/"), type=kind, fuel_cost="[30.0, 0.0]",
                rated_power="[50.0, 50.0]")
            y.create_dataset(f"generation/{unit}", data=out)
            y.create_dataset(f"gen_status/{unit}", data=(out > 0).astype(float))
            sales = y.create_group(f"technology_selling_prices/{unit}")
            hours = tres if units else 1
            sales.attrs.update(
                total_generation=out.sum() * hours, total_revenue=(out * prices).sum() * hours,
                average_selling_price=(out * prices).sum() / out.sum(), technology_type=kind)
            if units:
                sales.attrs["units"] = "MWh, $, $/MWh"
            sales.create_dataset("prices_weights", data=np.ones((1, 3)))
        for name, high in (("demand", 60), ("loss_load", 2), ("curtailment", 3), ("CO2_emissions", 4)):
            y.create_dataset(name, data=series(0, high))
        y.create_dataset("power_flow", data=np.zeros((2, 2, steps)))
        for name in ("battery_charge", "battery_discharge", "battery_soc"):
            y.create_dataset(f"{name}/A - bat", data=series(0, 9) * [[1], [0]])
        f.create_dataset("summary_results/year", data=[2025])
    return path


def _numbers(value, where=""):
    """Every number of a payload but those of the series with a value per step."""
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _numbers(v, f"{where}.{k}")
    elif isinstance(value, list):
        if len(value) < 1000:
            for i, v in enumerate(value):
                yield from _numbers(v, f"{where}[{i}]")
    elif isinstance(value, (int, float)):
        yield where, value


@pytest.fixture(scope="module")
def files(tmp_path_factory):
    d = tmp_path_factory.mktemp("steps")
    return _file(d / "one.h5", 1), _file(d / "two.h5", 2), _file(d / "old.h5", 2, units=False)


@pytest.mark.parametrize("system", ["", "systems/A"])
@pytest.mark.parametrize("name", [
    "GenerationMixChart", "RevenueProfitabilityChart", "CashFlowChart",
    "BatteryHeatmapChart", "BatteryOperationChart", "UCLoadShedCurtailmentChart",
    "UCMarginalTechChart", "UCPriceDurationChart", "UCNetLoadDurationChart"])
def test_a_chart_does_not_depend_on_the_step(files, qapp, name, system):
    pytest.importorskip("PySide6.QtWebEngineWidgets")
    from esfex.visualization.panels import results_charts as rc

    chart = getattr(rc, name)
    fake = chart.__new__(chart)
    fake.__dict__.update(_sigma=0.0, _colormap="viridis", _resolution="monthly", _voll=1e4, _discount_rate=0.05)
    one, two, old = (chart._build_payload(fake, p, [2025], base_prefix=system) for p in files)
    assert "error" not in one
    expected = dict(_numbers(one))
    assert any(v for v in expected.values())
    for other in (two, old):
        got = dict(_numbers(other))
        assert got.keys() == expected.keys()
        for key, v in expected.items():
            assert got[key] == pytest.approx(v, rel=2e-2, abs=1e-6), key
    if "hours" in one:
        assert two["hours"] == one["hours"][::2]


@pytest.mark.parametrize("system", ["", "systems/A"])
def test_the_dashboard_and_the_map_do_not_depend_on_the_step(files, qapp, system):
    from esfex.visualization.panels.dashboard_loader import DashboardLoader
    from esfex.visualization.panels.results_charts import _open_scenario
    from esfex.visualization.panels.results_panel import ResultsPanel

    def read(path):
        loader = DashboardLoader({"x": path}, {"x": system})
        found = dict(_numbers({k: loader.get_overview("x", None)[k] for k in ("mix", "trajectory")}))
        hours = loader.get_year_detail("x", 2025)["dispatch"]["hours"]
        with h5py.File(path) as f:
            sc = _open_scenario(f, system, YEAR)
            for key, how in (("generation", "sum_gens_hours"), ("loss_load", "sum_hours")):
                total = ResultsPanel._extract_node_values(None, sc, key, how, f, 2025)
                found[key] = float(total.sum())
        return found, hours[-1]

    (one, last), (two, last_two), _ = map(read, files)
    assert two == pytest.approx(one)
    assert (last, last_two) == (8759, 8758)
    with h5py.File(files[0]) as f:
        mwh = f[f"detailed_results/{YEAR}/generation/A - gas"][:].sum()
    assert mwh / 1000 in [pytest.approx(v) for v in one.values()]


@pytest.mark.parametrize("step", [1, 2])
def test_sales_are_in_mwh_and_dollars(tmp_path, step):
    orch = _create_orchestrator(tmp_path=tmp_path)
    orch.config.temporal.resolution_hours = step
    orch._num_nodes, orch._gen_names, orch._current_units_config = 1, ["Gas"], {}
    gas = SimpleNamespace(
        name="Gas", type="Non-renewable", rated_power=[10.0], fuel_cost=[1.0], fixed_cost=[0.0],
        maintenance_cost=[0.0], start_up_cost=[0.0], ramp_up=[1.0])
    orch.primary_system = SimpleNamespace(generators={"g": gas}, batteries={})
    res = YearResults(
        year=2025, objective=0.0, solve_time=0.0, feasible=True,
        gen_output=np.array([[np.repeat([3.0, 5.0], 2 // step)]]),
        prices=np.array([np.repeat([10.0, 20.0], 2 // step)]))
    orch._compute_derived_metrics(res)
    sales = res.technology_selling_prices["Gas"]
    assert sales["total_generation"] == pytest.approx(16.0)
    assert sales["total_revenue"] == pytest.approx(2 * (30.0 + 100.0))
    assert sales["average_selling_price"] == pytest.approx(130.0 / 8)
