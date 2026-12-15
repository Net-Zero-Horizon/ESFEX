"""``max_annual_investment: null`` switches the master's annual investment
budget off: no budget row and no slack are built (Julia ``has_budget``),
instead of a row whose bound is a huge number."""

import logging
import sys
from types import SimpleNamespace

import pytest
import yaml

from esfex.config.schema import SystemConfig
from esfex.runner import _merged_investment_budget


def test_null_is_no_budget_and_the_default_stays():
    sys.path.insert(0, "tests")
    from test_serializer_cov import _minimal_config

    field = SystemConfig.model_fields["max_annual_investment"]
    assert field.default == 20e9
    assert "null: no budget" in field.description
    raw = _minimal_config().systems["Sys"].model_dump()
    raw["max_annual_investment"] = None
    assert SystemConfig.model_validate(raw).max_annual_investment is None


def test_merged_systems_sum_their_budgets_or_have_none(caplog):
    sys_ = lambda name, b: SimpleNamespace(name=name, max_annual_investment=b)  # noqa: E731
    assert _merged_investment_budget([sys_("A", 1e9), sys_("B", 2e9)]) == 3e9
    assert _merged_investment_budget([sys_("A", None), sys_("B", None)]) is None
    with caplog.at_level(logging.WARNING, logger="esfex.runner"):
        assert _merged_investment_budget([sys_("A", None), sys_("B", 2e9)]) is None
    msg = " ".join(r.getMessage() for r in caplog.records)
    assert "null (no budget) for A" in msg and "budgets of B are not" in msg


def test_studio_saves_and_reloads_no_budget(tmp_path):
    sys.path.insert(0, "tests")
    from test_serializer_cov import _minimal_config

    from esfex.config.loader import load_config
    from esfex.visualization.data import serializer

    cfg = _minimal_config()
    out = tmp_path / "p.yaml"
    states = serializer.config_to_gui_states(cfg)
    states["Sys"].settings.max_annual_investment = None
    serializer.gui_state_to_yaml(states, cfg, out)
    # Written as null (left out, the default budget would apply)
    assert yaml.safe_load(out.read_text())["systems"]["Sys"]["max_annual_investment"] is None
    cfg2 = load_config(out)
    assert cfg2.systems["Sys"].max_annual_investment is None
    assert serializer.config_to_gui_states(cfg2)["Sys"].settings.max_annual_investment is None


def test_studio_form_shows_no_budget_as_off(qapp):
    from esfex.visualization.data.gui_model import GuiModel
    from esfex.visualization.panels.system_form import SystemForm

    model = GuiModel()
    model.state.settings.max_annual_investment = None
    form = SystemForm(model)
    form.load_element()
    spin = form._max_annual_investment
    assert spin.value() == 0.0 and spin.text() == spin.specialValueText() != ""
    # A budget typed in, then 0 again (Off): no budget
    spin.setValue(5e8)
    form._on_changed()
    assert model.state.settings.max_annual_investment == 5e8
    spin.setValue(0.0)
    form._on_changed()
    assert model.state.settings.max_annual_investment is None


@pytest.mark.julia
def test_master_without_a_budget_builds_no_budget_row(tmp_path):
    sys.path.insert(0, "tests")
    from test_myopic_master_history import _system
    from test_runner import _make_esfex_config

    from esfex.config.schema import TemporalConfig
    from esfex.io.master_diagnostics import read_master_diagnostics
    from esfex.runner import Orchestrator

    plans = {}
    for label, budget in (("huge", 1e15), ("none", None)):
        sysc = _system("Island", tmp_path).model_copy(update={"max_annual_investment": budget})
        cfg = _make_esfex_config(
            sysc, simulation_mode="development",
            temporal=TemporalConfig(resolution_hours=24, rolling_horizon_hours=720,
                                    overlap_hours=0))
        orch = Orchestrator(cfg, output_dir=tmp_path / label)
        orch.run(years=2, master_only=True)
        plans[label] = orch.master_solution["investments"]
        fam = {r["family"]: r for g in read_master_diagnostics(orch._hdf5_path).values()
               for r in g["binding"]}
        if budget is None:
            assert fam.get("budget", {}).get("count_total", 0) == 0
        else:
            assert fam["budget"]["count_total"] >= 1
    # The plan of a budget that never binds
    assert sorted(plans["none"]) == sorted(plans["huge"])
    for year, inv in plans["huge"].items():
        for key, mw in inv.items():
            assert plans["none"][year][key] == pytest.approx(mw, rel=1e-6, abs=1e-3), (year, key)
