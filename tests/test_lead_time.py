"""Construction time of the technologies the master builds (lead_time).

A technology was in service in the year the master decided it, and paid in
full that year. With a lead_time it enters that many years after the
decision, and its cost is spent over the years of its construction.
"""

import logging
import os
import sys

import h5py
import numpy as np
import pytest
import yaml

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, "tests")
from test_runner import _make_esfex_config, _make_generator  # noqa: E402
from test_zones import (  # noqa: E402
    _make_battery_technology,
    _make_system_config,
    _make_technology,
)

from esfex.config.schema import (  # noqa: E402
    MasterProblemConfig,
    PenaltiesConfig,
    TemporalConfig,
)
from esfex.models import financial_analysis as fa  # noqa: E402
from esfex.runner import Orchestrator  # noqa: E402


def _tech(name="Gas CC", lead=0, **update):
    tech = _make_technology(name, "Gas", 1, tech_type="Non-renewable", invest_cost=1000.0,
                            invest_max_power=50.0)
    return tech.model_copy(update=dict(lead_time=lead, degradation_rate=[0.0],
                                       fuel_cost=[20.0], inertia=[6.0], **update))


def _system(techs, bat_techs=None, **update):
    sysc = _make_system_config(
        num_nodes=1, coords=[(21.0, -80.0)], technologies=techs,
        battery_technologies=bat_techs or {},
        generators={"oil": _make_generator("Oil", "Non-renewable", "Oil", [100.0],
                                           fuel_cost=[200.0], degradation_rate=[0.0])})
    return sysc.model_copy(update=update)


def _orchestrator(tmp_path, sysc, mode="development", **kw):
    return Orchestrator(_make_esfex_config(sysc, simulation_mode=mode, **kw),
                        output_dir=tmp_path)


# ── Configuration ─────────────────────────────────────────────────────


def test_whole_years_from_zero():
    fields = _make_technology("T", "Gas", 1).model_dump()
    bat = _make_battery_technology("B", 1).model_dump()
    assert fields["lead_time"] == bat["lead_time"] == 0
    for cls, values in ((type(_make_technology("T", "Gas", 1)), fields),
                        (type(_make_battery_technology("B", 1)), bat)):
        assert cls(**{**values, "lead_time": 3}).lead_time == 3
        for bad in (-1, 1.5):
            with pytest.raises(ValueError, match="lead_time"):
                cls(**{**values, "lead_time": bad})


@pytest.mark.parametrize("resolution,first", [(8760, 2028), (5 * 8760, 2030)])
def test_the_run_says_when_each_candidate_can_enter(tmp_path, caplog, resolution, first):
    """Three years of construction: the fourth year of the run or, with
    builds only at the starts of five-year periods, the next start."""
    li = _make_battery_technology("Li", 1).model_copy(update=dict(lead_time=20))
    orch = _orchestrator(tmp_path, _system({"gas": _tech(lead=3), "now": _tech("Now")},
                                           {"li": li}),
                         temporal=TemporalConfig(investment_resolution=resolution))
    with caplog.at_level(logging.INFO):
        orch._check_lead_times(list(range(2025, 2035)))
    assert f"Gas CC 3 year(s), in service from {first}" in caplog.text
    assert "Now" not in caplog.text
    (warning,) = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert "Li cannot enter service by 2034" in warning and "Gas CC" not in warning


@pytest.mark.parametrize("option,value,match", [
    ("solver_method", "benders", "Benders"), ("planning_mode", "myopic", "myopic")])
def test_not_modelled_in_benders_nor_myopic(tmp_path, option, value, match):
    kw = {"master_problem": MasterProblemConfig(**{option: value})}
    years = [2025, 2026]
    with pytest.raises(ValueError, match=match):
        _orchestrator(tmp_path / "a", _system({"gas": _tech(lead=1)}), **kw)._check_lead_times(years)
    _orchestrator(tmp_path / "b", _system({"gas": _tech()}), **kw)._check_lead_times(years)
    # No master in a dispatch of what exists
    _orchestrator(tmp_path / "c", _system({"gas": _tech(lead=1)}), "economic_dispatch",
                  **kw)._check_lead_times(years)


def test_each_system_of_a_run_keeps_its_own(tmp_path):
    from esfex.config.schema import MetaNetworkConfig

    li = _make_battery_technology("Li", 1).model_copy(update=dict(lead_time=2))
    cfg = _make_esfex_config(_system({"gas": _tech(lead=4)}))
    cfg = cfg.model_copy(update=dict(
        systems={"A": _system({"gas": _tech(lead=4)}).model_copy(update=dict(name="A")),
                 "B": _system({"gas": _tech(lead=1)}, {"li": li}).model_copy(
                     update=dict(name="B"))},
        meta_network=MetaNetworkConfig(systems=["A", "B"])))
    merged = Orchestrator(cfg, output_dir=tmp_path).master_system
    assert sorted((t.name, t.lead_time) for t in [
        *merged.technologies.values(), *merged.battery_technologies.values()]) == \
        [("A/Gas CC", 4), ("B/Gas CC", 1), ("B/Li", 2)]


# ── What a build costs each year ──────────────────────────────────────


def test_outlay_years():
    assert list(fa.outlay_years(2028, 0)) == [2028]
    assert list(fa.outlay_years(2028, 1)) == [2027]
    assert list(fa.outlay_years(2028, 3)) == [2025, 2026, 2027]


def _results_file(path, leads=(2, 1)):
    """Two systems of one node: A builds 10 MW of gas for 2027, B a battery
    of 5 MW / 20 MWh for 2027 and 2 MW of solar at once in 2026."""
    with h5py.File(path, "w") as f:
        f.attrs["temporal_resolution_hours"] = 1
        f.create_dataset("summary_results/year", data=[2025, 2026, 2027])
        f.attrs["subsystem_names"] = ["A", "B"]
        f.attrs["subsystem_offsets"] = [0, 1]
        f.attrs["subsystem_node_counts"] = [1, 1]
        sc = f.create_group("system_configuration")
        techs = sc.create_group("technologies")
        techs.attrs["num_technologies"] = 2
        techs.create_group("technology_0").attrs.update(
            name="A/Gas", type="Non-renewable", fuel="Gas", invest_cost="[100.0, 0.0]",
            lead_time=leads[0])
        # Written before the attribute existed
        techs.create_group("technology_1").attrs.update(
            name="B/Solar", type="Renewable", fuel="Sun", invest_cost="[0.0, 30.0]")
        bts = sc.create_group("battery_technologies")
        bts.attrs["num_battery_technologies"] = 1
        bts.create_group("battery_technology_0").attrs.update(
            name="B/Li", invest_cost_power="[0.0, 20.0]", invest_cost_energy="[0.0, 5.0]",
            lead_time=leads[1])
        builds = {2025: {}, 2026: {"tech_investment_power_1_1": 2.0},
                  2027: {"tech_investment_power_0_0": 10.0,
                         "bat_tech_investment_power_0_1": 5.0,
                         "bat_tech_investment_capacity_0_1": 20.0}}
        for year, attrs in builds.items():
            y = f.create_group(f"detailed_results/year_{year}_threshold_0")
            y.attrs["year"] = year
            y.create_dataset("generation/A - coal", data=np.ones((2, 24)))
            y.create_dataset("demand", data=np.ones((2, 24)))
            for name, value in attrs.items():
                y.attrs[f"investment_{name}"] = value
    return path


GAS, LI, SOLAR = 10 * 100.0, 5 * 20.0 + 20 * 5.0, 2 * 30.0


@pytest.mark.parametrize("leads,spent", [
    ((2, 1), {2025: (GAS / 2, 0.0), 2026: (GAS / 2, LI + SOLAR), 2027: (0.0, 0.0)}),
    ((0, 0), {2025: (0.0, 0.0), 2026: (0.0, SOLAR), 2027: (GAS, LI)})])
def test_every_report_spends_it_while_it_is_built(tmp_path, leads, spent):
    pytest.importorskip("PySide6")
    from esfex.visualization.panels import results_charts as rc
    from esfex.visualization.panels.dashboard_loader import DashboardLoader

    path = _results_file(tmp_path / "res.h5", leads)
    total = {y: sum(v) for y, v in spent.items()}
    sf = fa.compute_system_financials(path)
    np.testing.assert_allclose(sf.cash_flows["capex"], list(total.values()))
    assert sf.investment_capex == pytest.approx(GAS + LI + SOLAR)

    loader = DashboardLoader({}, {})
    chart = rc.SystemMetricsEvolutionChart
    with h5py.File(path, "r") as f:
        techs, bat_techs = rc._load_tech_configs(f, ""), rc._load_bat_tech_configs(f, "")
        for year, (a, b) in spent.items():
            key = f"year_{year}_threshold_0"
            for prefix, usd in (("", a + b), ("systems/A", a), ("systems/B", b)):
                comp = loader._per_system_cost(f, prefix, year)
                assert comp["investment_cost"] == pytest.approx(usd), (prefix, year)
                m = chart._extract_metrics(
                    chart, rc._open_scenario(f, prefix, key), key, f, 1, [], [], techs,
                    bat_techs, base_prefix=prefix)
                assert m["inv_cost"] == pytest.approx(usd / 1e6), (prefix, year)


# ── A run ─────────────────────────────────────────────────────────────


@pytest.mark.julia
def test_a_technology_serves_from_the_year_it_is_finished(tmp_path, caplog):
    """50 MW for three years from 2025: dear oil until the cheap gas the
    master orders at once is built, a year later."""
    demand = tmp_path / "demand.csv"
    np.savetxt(demand, np.full(3 * 8760, 50.0))
    sysc = _system({"gas": _tech(lead=1), "late": _tech("Late", lead=5)},
                   demand_path=str(demand), penalties=PenaltiesConfig(loss_of_load=10000.0),
                   max_annual_investment=50000.0)
    orch = _orchestrator(tmp_path / "out", sysc, master_problem=MasterProblemConfig(),
                         temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720,
                                                 overlap_hours=0))
    with caplog.at_level(logging.INFO):
        results = orch.run(years=3, start_year=2025, keep_arrays=True)
    assert "Gas CC 1 year(s), in service from 2026" in caplog.text
    names = list(orch._gen_names)
    for r, oil in zip(results, (50.0, 0.0, 0.0)):
        out = r.gen_output[names.index("Oil")].sum(axis=0)
        assert float(np.mean(out)) == pytest.approx(oil, abs=1e-3)
        assert float(np.max(r.load_shed_array)) == pytest.approx(0.0, abs=1e-3)
    (path,) = (tmp_path / "out").rglob("*.h5")
    with h5py.File(path, "r") as f:
        techs = f["system_configuration/technologies"]
        assert {g.attrs["name"]: int(g.attrs["lead_time"]) for g in techs.values()} == \
            {"Gas CC": 1, "Late": 5}
        built = [f[f"detailed_results/year_{y}_threshold_0"].attrs.get(
            "investment_tech_investment_power_0_0", 0.0) for y in (2025, 2026, 2027)]
    assert built == pytest.approx([0.0, 50.0, 0.0], abs=1e-4)
    # Paid in 2025, all of the year's budget
    sf = fa.compute_system_financials(path)
    np.testing.assert_allclose(sf.cash_flows["capex"], [50000.0, 0.0, 0.0], atol=0.5)


# ── Studio ────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("qapp")
class TestStudio:
    def test_a_project_keeps_it(self, tmp_path):
        from esfex.config import load_config
        from esfex.visualization.data.serializer import (
            config_to_global_settings,
            config_to_gui_states,
            gui_state_to_yaml,
        )

        def resave(cfg, edit=lambda state: None):
            states = config_to_gui_states(cfg)
            edit(*states.values())
            out = tmp_path / "s.yaml"
            gui_state_to_yaml(states, cfg, out, global_settings=config_to_global_settings(cfg))
            (saved,) = load_config(out).systems.values()
            return load_config(out), {k: t.lead_time for k, t in
                                      [*saved.technologies.items(),
                                       *saved.battery_technologies.items()]}

        li = _make_battery_technology("Li", 1).model_copy(update=dict(lead_time=2))
        cfg, leads = resave(_make_esfex_config(
            _system({"gas": _tech(lead=4), "now": _tech("Now")}, {"li": li})))
        assert leads == {"gas": 4, "now": 0, "li": 2}

        def edit(state):
            for tech in state.technologies.values():
                tech.lead_time = {"Gas CC": 0, "Now": 3, "Li": 1}[tech.name]

        assert resave(cfg, edit)[1] == {"gas": 0, "now": 3, "li": 1}

    def test_a_catalog_entry_finds_its_candidate_by_name(self):
        from esfex.visualization.data.serializer import config_to_gui_states

        sysc = _system({"gas": _tech(lead=4)})
        raw = yaml.safe_load(yaml.safe_dump(sysc.model_dump(mode="json", by_alias=True)))
        raw["_technologies"] = {"tech_0": {"name": "gas cc", "category": "Non-renewable"},
                                "tech_1": {"name": "Other", "category": "Non-renewable"}}
        (state,) = config_to_gui_states(
            _make_esfex_config(type(sysc)(**raw))).values()
        assert {t.name: (t.tech_key, t.lead_time) for t in state.technologies.values()} == \
            {"gas cc": ("gas", 4), "Other": ("", 0)}

    def test_the_form_edits_it_for_what_the_master_can_build(self):
        from esfex.visualization.data.gui_model import GuiModel
        from esfex.visualization.panels.technology_form import TechnologyForm

        model = GuiModel()
        gas = model.add_technology("Gas CC", "Non-renewable", tech_key="gas")
        li = model.add_technology("Li", "Storage", battery_tech_key="li", lead_time=2)
        other = model.add_technology("Other", "Renewable")
        form = TechnologyForm(model)

        def shown(*ids):
            (form.load_element if len(ids) == 1 else form.load_elements)(
                ids[0] if len(ids) == 1 else list(ids))
            return form._ops_layout.isRowVisible(form._lead_time)

        assert shown(gas) and shown(li) and not shown(other) and not shown(gas, other)
        form.load_element(gas)
        form._lead_time.setValue(3)
        form._on_changed()
        techs = model.state.technologies
        assert [techs[i].lead_time for i in (gas, li, other)] == [3, 2, 0]
        # Editing another field of two that differ keeps each one's
        form.load_elements([gas, li])
        form._degradation_rate.setValue(0.01)
        form._on_changed()
        assert [techs[i].lead_time for i in (gas, li)] == [3, 2]
        assert techs[li].degradation_rate == pytest.approx(0.01)
