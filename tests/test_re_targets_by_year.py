"""Renewable targets by year (``target_re_penetration_by_year``): in the
YAML and in the Studio. What each year is asked for is in
``test_myopic_re_target.py``."""

from __future__ import annotations

from pathlib import Path

import h5py
import pytest
import yaml

from esfex.config.loader import load_config
from esfex.config.unknown_keys import find_unknown_keys

FIXTURE = Path(__file__).parent / "fixtures" / "studio_export_island.yaml"


def _project(tmp_path: Path, **keys) -> Path:
    raw = yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))
    raw["systems"]["island"].update(keys)
    p = tmp_path / "cfg.yaml"
    p.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    return p


def test_the_yaml_names_years_with_their_share(tmp_path):
    path = _project(tmp_path, target_re_penetration_by_year={2030: 0.4, 2050: 1})
    assert find_unknown_keys(yaml.safe_load(path.read_text(encoding="utf-8"))) == []
    assert load_config(path).systems["island"].target_re_penetration_by_year == {
        2030: 0.4, 2050: 1.0}


def test_the_studio_keeps_the_years_of_a_project(tmp_path):
    from esfex.visualization.data.serializer import config_to_gui_states, gui_state_to_yaml

    for by_year in ({2030: 0.4, 2050: 1.0}, {}):
        cfg = load_config(_project(tmp_path, target_re_penetration_by_year=by_year))
        states = config_to_gui_states(cfg)
        assert states["island"].settings.target_re_penetration_by_year == by_year
        out = tmp_path / "out.yaml"
        gui_state_to_yaml(states, cfg, out)
        saved = yaml.safe_load(out.read_text(encoding="utf-8"))["systems"]["island"]
        assert saved.get("target_re_penetration_by_year", {}) == by_year
        # Taken away in the Studio, it does not come back from the file
        states["island"].settings.target_re_penetration_by_year = {}
        gui_state_to_yaml(states, cfg, out)
        saved = yaml.safe_load(out.read_text(encoding="utf-8"))["systems"]["island"]
        assert "target_re_penetration_by_year" not in saved


def test_years_and_shares_as_text():
    from esfex.visualization.panels.system_form import format_year_shares, parse_year_shares

    assert format_year_shares({2050: 1.0, 2030: 0.4}) == "2030: 0.4, 2050: 1"
    assert parse_year_shares("2030: 0.4, 2050: 1") == {2030: 0.4, 2050: 1.0}
    assert parse_year_shares(" 2030:.4 ; 2050 : 1.0;") == {2030: 0.4, 2050: 1.0}
    assert parse_year_shares("  ") == {}
    for wrong in ("2030", "2030: 40", "2030: -0.1", "30: 0.4", "2030: x", "0.4: 2030"):
        assert parse_year_shares(wrong) is None


def test_system_form_edits_the_years(qapp):
    from esfex.visualization.data.gui_model import GuiModel
    from esfex.visualization.panels.system_form import SystemForm

    model = GuiModel()
    settings = model.state.settings
    form = SystemForm(model)
    form.load_element()
    assert form._target_re_years.text() == "" and form._target_re.isEnabled()
    form._target_re_years.setText("2050: 1, 2030: .4")
    form._target_re_years.editingFinished.emit()
    assert settings.target_re_penetration_by_year == {2030: 0.4, 2050: 1.0}
    # The last-year target is not used now, and shows it
    assert form._target_re_years.text() == "2030: 0.4, 2050: 1"
    assert not form._target_re.isEnabled()
    # What is not years and shares goes back to the last valid text
    form._target_re_years.setText("2030: 40 %")
    form._target_re_years.editingFinished.emit()
    assert settings.target_re_penetration_by_year == {2030: 0.4, 2050: 1.0}
    assert form._target_re_years.text() == "2030: 0.4, 2050: 1"
    form._target_re_years.setText("")
    form._target_re_years.editingFinished.emit()
    assert settings.target_re_penetration_by_year == {} and form._target_re.isEnabled()


@pytest.mark.julia
def test_the_dispatch_of_a_year_without_a_target_has_none(tmp_path):
    """30 MW of solar for 60 MW of load, a target of 90 % in the second of
    three years: only that year's dispatch has a target."""
    from test_plan_limits_in_dispatch import _existing_solar, _run

    results, out, _ = _run(
        tmp_path, "one_year", years=3, planning_mode="perfect_foresight",
        generators={"solar": _existing_solar()}, max_annual_increment=1.0,
        min_annual_increment=0.0, target_re_penetration=1.0,
        target_re_penetration_by_year={2026: 0.9})
    assert [r.year for r in results] == [2025, 2026, 2027]
    assert results[0].master_re_target == results[2].master_re_target == 0.0
    assert results[1].master_re_target > 0.5
    paid = [r.cost_breakdown["fre_penetration_cost"] for r in results]
    assert paid[0] == paid[2] == 0.0
    with h5py.File(next(out.glob("*.h5")), "r") as f:
        for r in results:
            attrs = f[f"detailed_results/year_{r.year}_threshold_0"].attrs
            assert attrs["master_re_target"] == pytest.approx(r.master_re_target)
