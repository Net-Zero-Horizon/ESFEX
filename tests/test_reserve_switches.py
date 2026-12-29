"""Each reserve of a system has its switch.

A system has two reserves: the operating reserve (the static and dynamic
requirements of its nodes, in the dispatch and in the master's days) and the
master's capacity reserve (capacity adequacy: firm capacity for each node's
peak × ``reserve_margin``). The system has one switch for each,
``operating_reserve``, on by default, and ``planning_reserve``, off by
default, in the YAML and in the Studio. The master's side of
``planning_reserve`` is in the Julia tests ("capacity adequacy: off without
the planning reserve").
"""

from __future__ import annotations

import logging
from pathlib import Path

import numpy as np
import pytest
import yaml

from esfex.config.loader import load_config
from esfex.config.schema import SystemConfig
from esfex.config.unknown_keys import find_unknown_keys
from test_reserves_per_system import LOAD, RATIO, _run, _system
from test_runner import _make_esfex_config, _make_node_config, _make_system_config

FIXTURE = Path(__file__).parent / "fixtures" / "studio_export_island.yaml"
SWITCHES = ("operating_reserve", "planning_reserve")
DEFAULTS = {"operating_reserve": True, "planning_reserve": False}


def _project(tmp_path: Path, **switches) -> Path:
    """The island fixture with the given reserve switches."""
    raw = yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))
    raw["systems"]["island"].update(switches)
    p = tmp_path / "cfg.yaml"
    p.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    return p


def test_only_the_operating_reserve_is_on_by_default(tmp_path):
    for key in SWITCHES:
        assert SystemConfig.model_fields[key].default is DEFAULTS[key]
    island = load_config(_project(tmp_path)).systems["island"]
    assert island.operating_reserve is True
    assert island.planning_reserve is False


@pytest.mark.parametrize("key", SWITCHES)
def test_the_yaml_switches_one_reserve(tmp_path, key):
    path = _project(tmp_path, **{key: not DEFAULTS[key]})
    assert find_unknown_keys(yaml.safe_load(path.read_text(encoding="utf-8"))) == []
    island = load_config(path).systems["island"]
    assert getattr(island, key) is not DEFAULTS[key]
    other = SWITCHES[1 - SWITCHES.index(key)]
    assert getattr(island, other) is DEFAULTS[other]


def test_no_requirement_reaches_the_models_with_the_operating_reserve_off():
    from esfex.bridge.adapters import _operating_reserve

    nodes = _make_node_config(2).model_copy(update={
        "reserve_static": [10.0, 0.0], "reserve_dynamic": [0.0, 5.0]})
    on = _make_system_config(num_nodes=2).model_copy(update={
        "nodes": nodes, "reserve_static_default_ratio": 0.2})
    assert _operating_reserve(on) == (0.2, [10.0, 0.0], [0.0, 5.0])
    off = on.model_copy(update={"operating_reserve": False})
    assert _operating_reserve(off) == (0.0, [], [])


@pytest.mark.julia
def test_dispatch_holds_no_reserve_with_the_operating_reserve_off(tmp_path):
    # A 50 MW unit for 50 MW of load: no headroom. With the reserve on, the
    # whole requirement (20 % of the load) is short at every step.
    on = _system("S", [LOAD], tmp_path)
    res = _run(_make_esfex_config(on), tmp_path / "on")
    short = np.asarray(res.loss_of_reserve_static)
    assert float(np.nansum(short)) == pytest.approx(RATIO * LOAD * short.shape[1], rel=1e-6)
    unheld = res.cost_breakdown["reserve_static_cost"]
    assert unheld > 0.0

    off = on.model_copy(update={"operating_reserve": False})
    res0 = _run(_make_esfex_config(off), tmp_path / "off")
    assert float(np.nansum(res0.loss_of_reserve_static)) == pytest.approx(0.0, abs=1e-9)
    assert float(np.nansum(res0.reserve_static)) == pytest.approx(0.0, abs=1e-9)
    assert float(np.nansum(res0.load_shed_array)) == pytest.approx(0.0, abs=1e-6)
    assert res0.cost_breakdown["reserve_static_cost"] == pytest.approx(0.0, abs=1e-9)
    # The only difference in the cost is the unheld reserve
    assert res0.objective == pytest.approx(res.objective - unheld, rel=1e-6)


@pytest.mark.julia
def test_dispatch_ignores_the_nodes_own_requirements_too(tmp_path):
    # A requirement given in MW at the node (static and dynamic)
    on = _system("S", [LOAD], tmp_path)
    nodes = on.nodes.model_copy(update={"reserve_static": [8.0], "reserve_dynamic": [4.0]})
    on = on.model_copy(update={"nodes": nodes})
    res = _run(_make_esfex_config(on), tmp_path / "on")
    steps = np.asarray(res.loss_of_reserve_static).shape[1]
    assert float(np.nansum(res.loss_of_reserve_static)) == pytest.approx(8.0 * steps, rel=1e-6)
    assert float(np.nansum(res.loss_of_reserve_dynamic)) == pytest.approx(4.0 * steps, rel=1e-6)
    off = on.model_copy(update={"operating_reserve": False})
    res0 = _run(_make_esfex_config(off), tmp_path / "off")
    assert float(np.nansum(res0.loss_of_reserve_static)) == pytest.approx(0.0, abs=1e-9)
    assert float(np.nansum(res0.loss_of_reserve_dynamic)) == pytest.approx(0.0, abs=1e-9)


@pytest.mark.julia
def test_master_input_carries_both_switches():
    from esfex.bridge.adapters import MasterProblemAdapter

    nodes = _make_node_config(1).model_copy(update={
        "reserve_static": [10.0], "reserve_dynamic": [5.0]})
    base = _make_system_config(num_nodes=1).model_copy(update={
        "nodes": nodes, "reserve_static_default_ratio": 0.2})

    def master_input(**switches):
        master = MasterProblemAdapter(config=base.model_copy(update=switches), years=[2025],
                                      base_year=2025, demand=np.ones((24, 1)))
        return master._create_input()

    assert master_input().planning_reserve is False       # the default
    on = master_input(planning_reserve=True)
    assert on.planning_reserve is True
    assert on.reserve_static_default_ratio == 0.2
    assert dict(on.reserve_static_requirement) == {1: 10.0}
    assert dict(on.reserve_dynamic_requirement) == {1: 5.0}

    no_plan = master_input(planning_reserve=False)
    assert no_plan.planning_reserve is False
    assert no_plan.reserve_static_default_ratio == 0.2      # the other reserve stays
    assert dict(no_plan.reserve_static_requirement) == {1: 10.0}

    no_operating = master_input(operating_reserve=False, planning_reserve=True)
    assert no_operating.planning_reserve is True
    assert no_operating.reserve_static_default_ratio == 0.0
    assert len(no_operating.reserve_static_requirement) == 0
    assert len(no_operating.reserve_dynamic_requirement) == 0


def test_merged_run_takes_the_switches_of_its_first_system(caplog):
    from esfex.runner import _BASE_SCALARS, _warn_shared_settings

    for key in SWITCHES:
        assert key in _BASE_SCALARS
    a = _make_system_config(num_nodes=1, name="A")
    b = _make_system_config(num_nodes=1, name="B").model_copy(update={
        "operating_reserve": False, "planning_reserve": True})
    with caplog.at_level(logging.WARNING, logger="esfex.runner"):
        _warn_shared_settings(["A", "B"], [a, b])
    msg = " ".join(r.getMessage() for r in caplog.records)
    assert "operating_reserve (of 'A')" in msg
    assert "planning_reserve (of 'A')" in msg


def test_studio_keeps_the_switches_on_save(tmp_path):
    pytest.importorskip("PySide6")
    from esfex.visualization.data.serializer import (
        config_to_global_settings, config_to_gui_states, gui_state_to_yaml,
    )

    def resave(name, **switches):
        cfg = load_config(_project(tmp_path, **switches))
        states = config_to_gui_states(cfg, base_dir=FIXTURE.parent)
        out = tmp_path / name
        gui_state_to_yaml(states, cfg, out, global_settings=config_to_global_settings(cfg))
        saved = yaml.safe_load(out.read_text(encoding="utf-8"))
        assert find_unknown_keys(saved) == []
        return saved["systems"]["island"], load_config(out).systems["island"]

    saved, again = resave("default.yaml")
    assert saved["operating_reserve"] is True and saved["planning_reserve"] is False
    saved, again = resave("on.yaml", planning_reserve=True)
    assert saved["operating_reserve"] is True and saved["planning_reserve"] is True
    assert again.operating_reserve is True and again.planning_reserve is True
    saved, again = resave("off.yaml", operating_reserve=False, planning_reserve=False)
    assert saved["operating_reserve"] is False and saved["planning_reserve"] is False
    assert again.operating_reserve is False and again.planning_reserve is False


def test_system_form_edits_both_switches(qapp):
    from esfex.visualization.data.gui_model import GuiModel
    from esfex.visualization.panels.system_form import SystemForm

    model = GuiModel()
    settings = model.state.settings
    assert settings.operating_reserve is True and settings.planning_reserve is False
    form = SystemForm(model)
    form.load_element()
    assert form._operating_reserve.isChecked() and not form._planning_reserve.isChecked()
    form._operating_reserve.setChecked(False)   # toggled -> _on_changed
    assert settings.operating_reserve is False and settings.planning_reserve is False
    form._planning_reserve.setChecked(True)
    assert settings.planning_reserve is True
    # A project saved with a reserve off shows it off
    settings.operating_reserve, settings.planning_reserve = True, False
    form.load_element()
    assert form._operating_reserve.isChecked() and not form._planning_reserve.isChecked()


@pytest.mark.julia
def test_plan_builds_capacity_for_the_margin_only_with_the_planning_reserve(tmp_path, caplog):
    """80 MW all year, 100 MW of cheap oil and a gas plant with dear fuel:
    the days need nothing new. A margin of 1.5 asks 120 MW of firm capacity,
    so with the planning reserve the master builds 20 MW of the gas plant;
    by default it builds none, and the run says the margin is not read."""
    import h5py

    from esfex.config.schema import MasterProblemConfig, PenaltiesConfig, TemporalConfig
    from esfex.runner import Orchestrator
    from test_lead_time import _system as _plan_system
    from test_lead_time import _tech
    from test_runner import _make_generator

    demand = tmp_path / "demand.csv"
    np.savetxt(demand, np.full(8760, 80.0))
    oil = _make_generator("Oil", "Non-renewable", "Oil", [100.0], fuel_cost=[20.0],
                          degradation_rate=[0.0])

    def built(name, **switches):
        dear = _tech().model_copy(update={"fuel_cost": [200.0]})
        sysc = _plan_system({"gas": dear}, generators={"oil": oil},
                            demand_path=str(demand), reserve_margin=1.5,
                            penalties=PenaltiesConfig(loss_of_load=10000.0), **switches)
        cfg = _make_esfex_config(
            sysc, simulation_mode="development",
            master_problem=MasterProblemConfig(representative_days=1),
            temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720,
                                    overlap_hours=0))
        (result,) = Orchestrator(cfg, output_dir=tmp_path / name).run(
            years=1, start_year=2025, keep_arrays=True)
        assert float(np.max(result.load_shed_array)) == pytest.approx(0.0, abs=1e-3)
        (path,) = (tmp_path / name).rglob("*.h5")
        with h5py.File(path, "r") as f:
            return float(f["detailed_results/year_2025_threshold_0"].attrs.get(
                "investment_tech_investment_power_0_0", 0.0))

    def unread():
        said = [r.getMessage() for r in caplog.records if "the plan does not read" in r.getMessage()]
        caplog.clear()
        return said

    with caplog.at_level(logging.WARNING, logger="esfex.runner"):
        assert built("on", planning_reserve=True) == pytest.approx(20.0, abs=1e-4)
        assert unread() == []
        assert built("default") == pytest.approx(0.0, abs=1e-4)
        (said,) = unread()
        assert "reserve_margin" in said and "planning_reserve: true" in said


def test_the_run_names_the_settings_only_the_rule_reads(caplog):
    from types import SimpleNamespace

    from test_runner import _make_generator

    from esfex.runner import _warn_adequacy_off

    def said(master=None, risk=(0.8, 1.0), **update):
        # A is at node 0 only: the Studio writes 0 where a unit is not
        gens = {"a": _make_generator("A", "Non-renewable", "Oil", [10.0, 0.0],
                                     risk_coefficient=[risk[0], 0.0]),
                "b": _make_generator("B", "Non-renewable", "Oil", [0.0, 10.0],
                                     risk_coefficient=[0.0, risk[1]])}
        base = _make_system_config(num_nodes=2, name="S", generators=gens)
        s = SystemConfig(**{**{k: getattr(base, k) for k in base.model_fields_set}, **update})
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="esfex.runner"):
            _warn_adequacy_off({"S": s}, master or SimpleNamespace(storage_firm_hours=None))
        return " ".join(r.getMessage() for r in caplog.records)

    assert said(risk=(1.0, 1.0)) == ""
    assert "risk_coefficient (1 units below 1)" in said()
    assert "risk_coefficient (2 units below 1)" in said(risk=(0.8, 0.9))
    assert "reserve_margin" not in said()
    assert "reserve_margin, risk_coefficient" in said(reserve_margin=1.2)
    # Declared off: the margin is known not to be read
    assert "reserve_margin" not in said(reserve_margin=1.2, planning_reserve=False)
    assert "storage_firm_hours" in said(SimpleNamespace(storage_firm_hours=6.0))
    assert said(reserve_margin=1.2, planning_reserve=True) == ""
