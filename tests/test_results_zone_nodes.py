"""The Studio's view of one system of a joint run has its development zones.

The nodes of the zones come after those of every system. The view took the
run of nodes that starts at the system's first one, so what was generated,
built and paid in a zone was missing from its system.
"""

import h5py
import numpy as np
import pytest

from esfex.visualization.panels import results_charts as rc
from esfex.visualization.panels.dashboard_loader import DashboardLoader

H = 24
YEAR = "year_2025_threshold_0"


def _file(path, zone_systems=(1, 0)):
    """A (nodes 0-1) and B (node 2), a zone of B (node 3) and one of A (node
    4). Row n of every array holds n + 1."""
    with h5py.File(path, "w") as f:
        f.attrs["temporal_resolution_hours"] = 1
        f.attrs["num_nodes"] = 5
        f.attrs["subsystem_names"] = ["A", "B"]
        f.attrs["subsystem_offsets"] = [0, 2]
        f.attrs["subsystem_node_counts"] = [2, 1]
        if zone_systems:
            f.attrs["zone_node_subsystem"] = list(zone_systems)
        cfg = f.create_group("system_configuration")
        cfg.create_dataset("nodes/name", data=[b"a0", b"a1", b"b0", b"zone_b", b"zone_a"])
        g = cfg.create_group("generators")
        g.attrs["num_generators"] = 1
        g.create_group("generator_0").attrs.update(
            name="A/gas", fuel_cost="[1.0, 1.0, 9.0, 9.0, 10.0]",
            rated_power="[10.0, 20.0, 0.0, 0.0, 40.0]", fixed_cost="[0.0, 0.0, 0.0, 0.0, 0.0]")
        rows = np.repeat(np.arange(1.0, 6.0)[:, None], H, axis=1)
        y = f.create_group(f"detailed_results/{YEAR}")
        y.attrs["year"] = 2025
        y.create_dataset("generation/A - gas", data=rows * [[1], [1], [0], [0], [1]])
        status = np.zeros((5, H))
        status[4, 3:6] = 1
        y.create_dataset("gen_status/A - gas", data=status)
        y.create_dataset("nodal_electricity_prices", data=rows)
        y.create_dataset("loss_load", data=rows)
        y.create_dataset("CO2_emissions", data=rows)
        y.create_dataset("power_flow", data=rows[:, None, :] * 10 + rows[None])
        y.create_dataset("rooftop_solar_generation", data=rows.T)
        for node in range(5):
            y.attrs[f"investment_tech_investment_power_0_{node}"] = float(10 ** node)
        f.create_dataset("summary_results/year", data=[2025])
    return path


def test_a_system_has_its_nodes_and_those_of_its_zones(tmp_path):
    with h5py.File(_file(tmp_path / "r.h5")) as f:
        assert rc._system_nodes(f, "") is None
        assert rc._system_nodes(f, "systems/A").tolist() == [0, 1, 4]
        assert rc._system_nodes(f, "systems/B").tolist() == [2, 3]
        sc = rc._open_scenario(f, "systems/A", YEAR)
        assert sc["generation"]["A - gas"].shape == (3, H)
        assert sc["generation"]["A - gas"][:][:, 0].tolist() == [1, 2, 5]
        assert sc["loss_load"][:][:, 0].tolist() == [1, 2, 5]
        assert sc["electricity_prices"][:][0] == pytest.approx(8 / 3)
        flow = sc["power_flow"]
        assert flow.shape == flow[:].shape == (3, 3, H)
        assert flow[:][:, :, 0].tolist() == [[11, 12, 15], [21, 22, 25], [51, 52, 55]]
        names = rc._open_system_config(f, "systems/A")["nodes"]["name"][:]
        assert names.tolist() == [b"a0", b"a1", b"zone_a"]
        summary = rc._open_summary_results(f, "systems/A")
        assert summary["loss_of_load"][:].tolist() == [8 * H]
        assert summary["co2_emissions"][:].tolist() == [8 * H]
        # The systems add up to the whole run
        whole = f[f"detailed_results/{YEAR}/loss_load"][:].sum()
        assert sum(rc._open_scenario(f, f"systems/{s}", YEAR)["loss_load"][:].sum()
                   for s in "AB") == whole


def test_costs_and_builds_of_a_zone_are_its_systems(tmp_path):
    with h5py.File(_file(tmp_path / "r.h5")) as f:
        loader = DashboardLoader({}, {})
        # 1 and 2 MW at 1 $/MWh, 5 MW in the zone at its own 10 $/MWh
        assert loader._per_system_cost(f, "systems/A", 2025)["fuel_cost"] == pytest.approx(
            (1 + 2 + 5 * 10) * H)
        assert loader._investment_mw(f, "systems/A", 2025) == pytest.approx(1 + 10 + 10000)
        assert loader._investment_mw(f, "systems/B", 2025) == pytest.approx(100 + 1000)
        sc = rc._open_scenario(f, "systems/A", YEAR)
        assert rc._gen_capacity_in_service(f, "systems/A", sc) == pytest.approx(70.0)


def test_labels_keep_the_node_of_the_run(tmp_path):
    path = _file(tmp_path / "r.h5")
    heatmap = rc.UCCommitmentHeatmapChart._build_payload(
        None, path, [2025], base_prefix="systems/A")
    assert heatmap["units"] == ["A - gas @ n4"]
    prices = rc.UCLMPByNodeChart._build_payload(None, path, [2025], base_prefix="systems/A")
    assert prices["nodes"] == ["a0", "a1", "zone_a"]


def test_a_file_that_does_not_say_whose_the_zones_are(tmp_path):
    """Files written before: each system's own nodes, as they were."""
    with h5py.File(_file(tmp_path / "r.h5", zone_systems=())) as f:
        assert rc._system_nodes(f, "systems/A").tolist() == [0, 1]
        sc = rc._open_scenario(f, "systems/A", YEAR)
        assert sc["generation"]["A - gas"][:][:, 0].tolist() == [1, 2]


def test_a_run_of_one_system_shows_the_whole_file(tmp_path, qapp):
    """The names of its units carry no system prefix. The results window
    opened the view of the system, which picks the units by that prefix:
    it showed no generation."""
    from esfex.visualization.panels.results_dialog import ResultsDialog

    path = tmp_path / "one.h5"
    with h5py.File(_file(path), "r+") as f:
        assert rc._system_prefixes(f) == {"A": "systems/A", "B": "systems/B"}
        f.attrs["subsystem_names"] = ["A"]
        f.attrs["subsystem_offsets"] = [0]
        f.attrs["subsystem_node_counts"] = [4]
        f.attrs["zone_node_subsystem"] = [0]
        assert rc._system_prefixes(f) == {"A": ""}
        # A file that has a copy of its own per system keeps its view
        f.create_group("systems/A")
        assert rc._system_prefixes(f) == {"A": "systems/A"}
        del f["systems"]
        del f.attrs["subsystem_names"]
        assert rc._system_prefixes(f) == {}
        f.attrs["subsystem_names"] = ["A"]
    dialog = ResultsDialog(str(tmp_path), None)
    assert dialog._base_prefix == {"A": "", "Global": ""}
    dialog.close()
    dialog.deleteLater()


def test_a_system_does_not_show_figures_of_the_whole_run(tmp_path, qapp):
    """The metrics chart gave each system of a joint run the renewable share
    and the income of the whole run, and the whole cost over its own
    generation; the generation chart, the target of the whole run; and the
    dashboard's cost line, the whole cost."""
    from esfex.visualization.panels.dashboard_loader import DashboardLoader

    path = _file(tmp_path / "r.h5")
    with h5py.File(path, "r+") as f:
        cfg = f["system_configuration/generators"]
        cfg.attrs["num_generators"] = 2
        cfg["generator_0"].attrs["type"] = "Non-renewable"
        # A name that does not say what it is: its declared type does
        cfg.create_group("generator_1").attrs.update(
            name="B/unit", type="Renewable", fuel_cost="[0.0, 0.0, 2.0, 2.0, 0.0]")
        y = f[f"detailed_results/{YEAR}"]
        y.create_dataset("generation/B - unit", data=np.repeat(
            [[0.0], [0.0], [3.0], [4.0], [0.0]], H, axis=1))
        y.attrs.update(
            total_cost=1e6, renewable_penetration=0.4, total_generation=1e5,
            co2_emissions=7.0, master_re_target=0.25,
            master_re_target_systems=np.array(["A", "B"], dtype="S"),
            master_re_target_by_system=[0.0, 0.8])
        for unit, usd in (("A - gas", 500.0), ("B - unit", 30.0)):
            y.create_group(f"technology_selling_prices/{unit}").attrs["total_revenue"] = usd
            y.create_dataset(f"technology_selling_prices/{unit}/prices_weights", data=[[1.0, 1.0]])
        f.create_dataset("summary_results/total_cost", data=[1e6])
        f.create_dataset("summary_results/renewable_penetration", data=[0.4])

    chart = rc.SystemMetricsEvolutionChart
    prefixes = {"Global": "", "A": "systems/A", "B": "systems/B"}
    got, target, income = {}, {}, {}
    with h5py.File(path) as f:
        for name, bp in prefixes.items():
            sc = rc._open_scenario(f, bp, YEAR)
            m = chart._extract_metrics(chart, sc, YEAR, f, 1, rc._load_gen_configs(f, bp),
                                       [], [], [], base_prefix=bp)
            got[name] = (m["re_pen"], m["lcoe_sys"])
            target[name] = sc.attrs["master_re_target"]
            income[name] = sum(a["total_revenue"] for _, a in
                               chart._walk_selling(sc["technology_selling_prices"]))
            assert ("total_cost" in sc.attrs) == (name == "Global")
    # A burns at 1, 1 and 10 $/MWh in its nodes 0, 1 and 4; B at 2
    assert got["A"] == pytest.approx((0.0, (1 + 2 + 5 * 10) / 8))
    assert got["B"] == pytest.approx((100.0, 2.0))
    assert got["Global"] == pytest.approx((40.0, 1e6 / (15 * H)))
    assert target == pytest.approx({"Global": 0.25, "A": 0.0, "B": 0.8})
    assert income == {"Global": 530.0, "A": 500.0, "B": 30.0}

    loader = DashboardLoader(dict.fromkeys(prefixes, path), prefixes)
    line = {s: loader.get_overview(s, None)["trajectory"]["cost_musd"] for s in prefixes}
    with h5py.File(path) as f:
        own = {s: loader._per_system_cost(f, prefixes[s], 2025)["total"] / 1e6 for s in "AB"}
    assert line == {"Global": [1.0], "A": [pytest.approx(own["A"])],
                    "B": [pytest.approx(own["B"])]}
    assert own["B"] == pytest.approx(7 * 2 * H / 1e6)
