"""Studio save round-trips: deletions persist, Risk Workbench scenarios are
kept, risk defaults match the schema, Grid Builder demand step early returns.
"""

from __future__ import annotations

import copy
import os
from pathlib import Path

import pytest
import yaml

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from esfex.config.loader import load_config  # noqa: E402
from esfex.config.schema import RiskConfig  # noqa: E402
from esfex.visualization.data import serializer as S  # noqa: E402
from esfex.visualization.data.gui_model import GuiGlobalSettings  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "studio_export_island.yaml"


@pytest.fixture(autouse=True)
def _no_user_prefs(tmp_path, monkeypatch):
    # GuiGlobalSettings() reads preferences: keep the real file out of it.
    from esfex.visualization import preferences as prefs

    monkeypatch.setattr(prefs, "_PREFS_DIR", tmp_path / "prefs")
    monkeypatch.setattr(prefs, "_PREFS_FILE", tmp_path / "prefs" / "preferences.json")


def _two_systems(tmp_path) -> Path:
    d = yaml.safe_load(FIXTURE.read_text())
    s2 = copy.deepcopy(d["systems"]["island"])
    s2["name"] = "island2"
    d["systems"]["island2"] = s2
    d["meta_network"]["systems"] = ["island", "island2"]
    d["meta_network"]["systems_links"] = [{
        "systems": ["island", "island2"], "connections": [[0, 1]],
        "existing_capacity_MW": [50.0], "max_investment_MW": [0.0],
        "investment_cost_per_MW": [0.0], "loss_factor": [0.01],
        "distance_km": [30.0], "cost_per_mw_km": [0.0],
        "reactance_pu": [0.05], "resistance_pu": [0.004]}]
    d["systems"]["island"]["stochastic_scenarios"] = [
        {"name": "hi", "probability": 0.5, "multipliers": {"fuel_price": 1.3}},
        {"name": "lo", "probability": 0.5, "multipliers": {"fuel_price": 0.8}}]
    p = tmp_path / "multi.yaml"
    p.write_text(yaml.safe_dump(d, sort_keys=False))
    return p


def _load(path):
    cfg = load_config(path)
    raw = yaml.safe_load(Path(path).read_text())
    return (cfg, S.config_to_gui_states(cfg, base_dir=Path(path).parent),
            S.config_to_global_settings(cfg, raw_dict=raw))


def test_deleting_all_links_and_scenarios_persists(tmp_path):
    cfg, states, gs = _load(_two_systems(tmp_path))
    assert S.config_to_inter_system_links(cfg)
    assert S.config_to_stochastic_scenarios(cfg)
    out = tmp_path / "out.yaml"
    S.gui_state_to_yaml(states, cfg, out, inter_system_links=[],
                        global_settings=gs, stochastic_scenarios=[])
    again = load_config(out)
    assert again.meta_network.systems_links == []
    assert S.config_to_stochastic_scenarios(again) == []
    # Not passing them (None) keeps the loaded ones.
    out2 = tmp_path / "out2.yaml"
    S.gui_state_to_yaml(states, cfg, out2, global_settings=gs)
    kept = load_config(out2)
    assert len(kept.meta_network.systems_links) == 1
    assert len(S.config_to_stochastic_scenarios(kept)) == 2


def test_risk_workbench_scenarios_round_trip(tmp_path):
    cfg, states, gs = _load(FIXTURE)
    gs.risk_climate_scenarios = [{
        "name": "SSP2-4.5", "probability": 0.6, "ssp_pathway": "SSP2-4.5",
        "gcm_model": "", "availability_suffix": "_ssp245", "demand_scale": {},
        "temperature_delta": {2030: 0.6, 2050: 1.2},
        "ghi_delta_fraction": {2050: -0.01},
        "wind_speed_delta_fraction": {2050: -0.03},
        "delta_source": "ipcc-ar6-global",      # workbench-only key: dropped
    }, {"name": "SSP5-8.5", "probability": 0.4, "ssp_pathway": "SSP5-8.5"}]
    gs.risk_hazard_scenarios = [{
        "name": "quake_n0", "probability": 0.01, "hazard_type": "earthquake",
        "affected_nodes": [0], "damage_fraction": {"diesel": 0.4},
        "recovery_hours": 720, "intensity_measure": 0.3, "description": "M7",
    }]
    out = tmp_path / "risk.yaml"
    S.gui_state_to_yaml(states, cfg, out, global_settings=gs)
    again = load_config(out)
    assert again.unknown_keys == []
    assert [c.name for c in again.risk.climate_scenarios] == ["SSP2-4.5", "SSP5-8.5"]
    assert again.risk.climate_scenarios[0].temperature_delta == {2030: 0.6, 2050: 1.2}
    hz = again.risk.hazard_scenarios[0]
    assert (hz.name, hz.damage_fraction, hz.recovery_hours) == (
        "quake_n0", {"diesel": 0.4}, 720)
    gs2 = S.config_to_global_settings(again)
    assert gs2.risk_hazard_scenarios[0]["name"] == "quake_n0"
    assert gs2.risk_climate_scenarios[0]["availability_suffix"] == "_ssp245"


def test_invalid_workbench_scenario_is_skipped_not_fatal(tmp_path):
    cfg, states, gs = _load(FIXTURE)
    gs.risk_hazard_scenarios = [{"name": "bad", "probability": 7.0}]
    out = tmp_path / "risk.yaml"
    S.gui_state_to_yaml(states, cfg, out, global_settings=gs)
    assert load_config(out).risk.hazard_scenarios == []


def test_climate_probabilities_rescaled_so_file_loads(tmp_path):
    # One scenario left after deleting the other: 0.6 alone would make the
    # saved file fail validation (probabilities must sum to 1).
    cfg, states, gs = _load(FIXTURE)
    gs.risk_climate_scenarios = [{"name": "SSP2-4.5", "probability": 0.6}]
    out = tmp_path / "risk.yaml"
    S.gui_state_to_yaml(states, cfg, out, global_settings=gs)
    again = load_config(out)
    assert again.risk.climate_scenarios[0].probability == pytest.approx(1.0)


def test_risk_defaults_match_schema():
    g, r = GuiGlobalSettings(), RiskConfig()
    assert g.risk_base_temperature == r.demand_base_temperature
    assert g.risk_heating_coefficient == r.demand_heating_coefficient
    assert g.risk_cooling_coefficient == r.demand_cooling_coefficient


def test_demand_step_early_return_does_not_shadow_tr():
    """The transformer loop variable ``tr`` shadowed the translation function,
    so the early-return messages raised UnboundLocalError."""
    from types import SimpleNamespace

    from esfex.visualization.workflows.grid_mapping_steps import (
        GridMappingDemandStep,
    )

    shown = []
    fake = SimpleNamespace(
        _forecast_result=None,
        _lbl_bld_status=SimpleNamespace(setText=shown.append))
    GridMappingDemandStep._distribute_by_spatial_demand(fake)
    assert shown and isinstance(shown[0], str)


def test_risk_workbench_opens_with_saved_settings(tmp_path, qapp, monkeypatch):
    """The workbench starts from the project's saved risk.* settings: they
    show in its controls, and Apply then saves them unchanged (it used to
    start from the defaults and overwrite them)."""
    from esfex.visualization.data.gui_model import GuiModel
    from esfex.visualization.workflows import risk_panels
    from esfex.visualization.workflows.risk_wizard import RiskWorkbench

    # Apply ends with a modal confirmation
    monkeypatch.setattr(risk_panels.QMessageBox, "information",
                        staticmethod(lambda *a, **k: None))

    d = yaml.safe_load(FIXTURE.read_text())
    d["risk"].update({
        "risk_measure": "cvar", "cvar_alpha": 0.9, "cvar_lambda": 0.3,
        "combination_method": "copula",
        "climate_scenarios": [{"name": "SSP5-8.5", "probability": 1.0,
                               "ssp_pathway": "SSP5-8.5"}],
        "hazard_scenarios": [{"name": "quake", "probability": 0.01,
                              "hazard_type": "earthquake", "recovery_hours": 720}],
    })
    src = tmp_path / "saved.yaml"
    src.write_text(yaml.safe_dump(d, sort_keys=False))
    cfg, states, gs = _load(src)

    model = GuiModel()
    model.global_settings = gs
    wb = RiskWorkbench(model=model, all_states=states)
    try:
        st = wb._state
        assert (st.risk_measure, st.cvar_alpha, st.cvar_lambda, st.combination_method) == (
            "cvar", 0.9, 0.3, "copula")
        assert [s["name"] for s in st.hazard_scenarios] == ["quake"]
        assert [s["name"] for s in st.climate_scenarios] == ["SSP5-8.5"]
        dash = wb._panels[0]._dashboard
        # the combos show translated labels; their item data is the RiskConfig value
        assert dash._combo_measure.currentData() == "cvar"
        assert dash._combo_method.currentData() == "copula"
        assert dash._spin_alpha.value() == pytest.approx(0.9)
        assert dash._spin_lambda.value() == pytest.approx(0.3)

        wb._panels[2]._apply()
    finally:
        wb.close()
        wb.deleteLater()

    out = tmp_path / "resaved.yaml"
    S.gui_state_to_yaml(states, cfg, out, global_settings=model.global_settings)
    rk = load_config(out).risk
    assert (rk.risk_measure, rk.cvar_alpha, rk.cvar_lambda, rk.combination_method) == (
        "cvar", 0.9, 0.3, "copula")
    assert [s.name for s in rk.hazard_scenarios] == ["quake"]
    assert rk.hazard_scenarios[0].recovery_hours == 720
    assert [s.name for s in rk.climate_scenarios] == ["SSP5-8.5"]


def _island_with_candidates(tmp_path) -> Path:
    """The island fixture with one solar and one battery technology and a
    two-year demand file (year 1: 10 + 5 MW, year 2: 99 + 99 MW)."""
    d = yaml.safe_load(FIXTURE.read_text())
    sys_d = d["systems"]["island"]
    sys_d["technologies"] = {"pv": {
        "name": "PV", "type": "Renewable", "fuel": "Sun",
        "invest_cost": [1e6, 1e6], "invest_max_power": [100.0, 100.0],
        "eff_at_rated": [1.0, 1.0], "degradation_rate": [0.0, 0.0],
        "lifetime": 25}}
    sys_d["battery_technologies"] = {"li": {
        "name": "Li-ion", "invest_cost_power": [1e5, 1e5],
        "invest_cost_energy": [2e5, 2e5], "invest_max_power": [50.0, 50.0],
        "invest_max_capacity": [200.0, 200.0],
        "efficiency_charge": [0.95, 0.95], "efficiency_discharge": [0.95, 0.95],
        "degradation_rate": [0.0, 0.0], "lifetime": 15}}
    demand = tmp_path / "demand.csv"
    rows = ["10,5"] * 8760 + ["99,99"] * 8760
    demand.write_text("\n".join(rows) + "\n")
    sys_d["demand_path"] = str(demand)
    src = tmp_path / "candidates.yaml"
    src.write_text(yaml.safe_dump(d, sort_keys=False))
    return src


def test_risk_apply_gives_candidate_technologies_a_coefficient_per_node(
        tmp_path, qapp, monkeypatch):
    """Apply writes one risk coefficient per node into every candidate
    technology of the configuration (RISK-17b at the node's centroid, with
    no element of the type there), the project file saves them and the
    configuration loads them."""
    from esfex.models.hazard_assessment import HazardIntensityMap
    from esfex.visualization.data.gui_model import GuiModel
    from esfex.visualization.workflows import risk_panels
    from esfex.visualization.workflows.risk_wizard import RiskWorkbench

    monkeypatch.setattr(risk_panels.QMessageBox, "information",
                        staticmethod(lambda *a, **k: None))
    cfg, states, gs = _load(_island_with_candidates(tmp_path))
    model = GuiModel()
    model.global_settings = gs
    wb = RiskWorkbench(model=model, all_states=states, config_provider=lambda: cfg)
    try:
        st = wb._state
        # every node's centroid is a query location
        north, south = (st.system_node_coord[gi] for _, gi in st.system_nodes["island"])
        assert st.node_coordinates[north] == (21.5, -80.0)
        assert st.node_coordinates[south] == (21.0, -80.0)
        # the demand of the metrics is the first year, summed over the nodes
        assert len(st.hourly_demand_mw) == 8760
        assert st.total_demand_mwh == pytest.approx(8760 * 15.0)
        # a strong earthquake at the northern node only
        st.hazard_maps = [HazardIntensityMap(
            "earthquake", "test", "PGA", "g", [100, 475],
            {north: {100: 0.8, 475: 1.5}, south: {100: 0.0, 475: 0.0}})]
        wb._panels[2]._apply()
    finally:
        wb.close()
        wb.deleteLater()

    out = tmp_path / "resaved.yaml"
    S.gui_state_to_yaml(states, cfg, out, global_settings=model.global_settings)
    island = load_config(out).systems["island"]
    pv = island.technologies["pv"].risk_coefficient
    li = island.battery_technologies["li"].risk_coefficient
    assert len(pv) == len(li) == 2
    assert pv[0] < 1.0 and li[0] < 1.0
    assert pv[1] == li[1] == 1.0


def test_risk_dashboard_cvar_alpha_takes_the_schema_range(qapp):
    """risk.cvar_alpha may be any value in (0, 1); the CVaR α spin box only
    took 0.80-0.99, so a saved 0.5 showed (and was saved back) as 0.80."""
    from esfex.visualization.workflows.risk_panels import RiskDashboardPanel
    from esfex.visualization.workflows.risk_wizard import RiskWorkbenchState

    panel = RiskDashboardPanel()
    try:
        for alpha in (0.5, 0.995, 0.05):
            state = RiskWorkbenchState()
            state.cvar_alpha = alpha
            panel.set_state(state)
            assert panel._spin_alpha.value() == pytest.approx(alpha)
        lo, hi = panel._spin_alpha.minimum(), panel._spin_alpha.maximum()
        assert 0.0 < lo and hi < 1.0
    finally:
        panel.deleteLater()

    # Global Settings' α alike (it took 0.01-0.99 in steps of 0.01)
    from esfex.visualization.data.gui_model import GuiModel
    from esfex.visualization.panels.global_settings_form import GlobalSettingsForm

    model = GuiModel()
    model.global_settings.risk_cvar_alpha = 0.995
    form = GlobalSettingsForm(model)
    try:
        form.load_element()
        assert form._risk_cvar_alpha.value() == pytest.approx(0.995)
    finally:
        form.deleteLater()


def test_a_saved_project_keeps_following_the_fuel_price(tmp_path):
    # The loader prices a generator or technology left at fuel_cost 0 from
    # the fuels block (and adds the non-fuel O&M adder): that is for the
    # run. A Studio save writes the file's values, so a later fuel price
    # still reaches them.
    d = yaml.safe_load(FIXTURE.read_text())
    s = d["systems"]["island"]
    s["fuels"] = {"Diesel": {"name": "Diesel", "price_base": 20.0,
                             "energy_content": 10.0, "emission_factor": 0.27}}
    s["technologies"] = {"diesel_new": {
        "name": "Diesel new", "type": "Non-renewable", "fuel": "Diesel",
        "invest_cost": [1.0, 1.0], "invest_max_power": [10.0, 10.0],
        "eff_at_rated": [0.35, 0.35], "degradation_rate": [0.0, 0.0],
        "lifetime": 20}}
    src = tmp_path / "in.yaml"
    src.write_text(yaml.safe_dump(d, sort_keys=False))
    cfg, states, gs = _load(src)
    gen = cfg.systems["island"].generators["diesel"]
    assert gen.fuel_cost[1] > 0 and gen.maintenance_cost[1] > 0  # for the run
    out = tmp_path / "out.yaml"
    S.gui_state_to_yaml(states, cfg, out, global_settings=gs)

    saved = yaml.safe_load(out.read_text())["systems"]["island"]
    assert saved["generators"]["diesel"]["fuel_cost"] == [0.0, 0.0]
    assert saved["generators"]["diesel"]["maintenance_cost"] == [0.0, 0.0]
    assert max(saved["technologies"]["diesel_new"]["fuel_cost"] or [0.0]) == 0.0

    saved_fuels = yaml.safe_load(out.read_text())
    saved_fuels["systems"]["island"]["fuels"]["Diesel"]["price_base"] = 40.0
    out.write_text(yaml.safe_dump(saved_fuels, sort_keys=False))
    again = load_config(out).systems["island"]
    assert again.generators["diesel"].fuel_cost[1] == pytest.approx(2 * gen.fuel_cost[1])
    assert again.technologies["diesel_new"].fuel_cost[0] == pytest.approx(
        2 * cfg.systems["island"].technologies["diesel_new"].fuel_cost[0])
