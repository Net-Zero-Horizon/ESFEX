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


def _form(by_year=None):
    from esfex.visualization.data.gui_model import GuiModel
    from esfex.visualization.panels.system_form import SystemForm

    model = GuiModel()
    model.global_settings.date_start = "01/01/2025 00:00"
    settings = model.state.settings
    settings.target_re_penetration = 0.8
    settings.target_re_penetration_by_year = dict(by_year or {})
    form = SystemForm(model)
    form.load_element()
    return form, settings


def _cell(form, row, column):
    return form._target_re_years._table.cellWidget(row, column)


def _type(box, value):
    box.setValue(value)
    box.editingFinished.emit()


def test_system_form_edits_the_years(qapp):
    form, settings = _form()
    table = form._target_re_years._table
    assert table.isHidden() and form._target_re.isEnabled()
    # The first row: five years into the run, with the last year's target
    form._target_re_years._add.click()
    assert settings.target_re_penetration_by_year == {2030: 0.8}
    # The last-year target is not used now, and shows it
    assert not table.isHidden() and not form._target_re.isEnabled()
    _type(_cell(form, 0, 1), 0.4)
    form._target_re_years._add.click()
    assert settings.target_re_penetration_by_year == {2030: 0.4, 2035: 0.4}
    _type(_cell(form, 1, 0), 2050)
    _type(_cell(form, 1, 1), 1.0)
    assert settings.target_re_penetration_by_year == {2030: 0.4, 2050: 1.0}
    _cell(form, 0, 2).click()
    assert settings.target_re_penetration_by_year == {2050: 1.0}
    assert _cell(form, 0, 0).value() == 2050
    _cell(form, 0, 2).click()
    assert settings.target_re_penetration_by_year == {}
    assert table.isHidden() and form._target_re.isEnabled()


def test_a_year_is_in_the_table_once_and_a_share_is_a_fraction(qapp):
    form, settings = _form({2050: 1.0, 2030: 0.4})
    assert [_cell(form, r, 0).value() for r in (0, 1)] == [2030, 2050]
    _type(_cell(form, 0, 0), 2050)
    assert _cell(form, 0, 0).value() == 2030
    assert settings.target_re_penetration_by_year == {2030: 0.4, 2050: 1.0}
    _type(_cell(form, 0, 1), 40)
    assert settings.target_re_penetration_by_year == {2030: 1.0, 2050: 1.0}


def test_other_edits_of_the_form_keep_the_targets(qapp):
    """A share with more digits than its box shows is not rounded."""
    by_year = {2030: 0.123456, 2050: 2 / 3}
    form, settings = _form(by_year)
    form._discount_rate.setValue(0.07)
    form._discount_rate.editingFinished.emit()
    assert settings.discount_rate == 0.07
    assert settings.target_re_penetration_by_year == by_year
    _type(_cell(form, 0, 1), 0.2)
    assert settings.target_re_penetration_by_year == {2030: 0.2, 2050: 2 / 3}


def test_showing_another_system_is_not_an_edit(qapp):
    form, settings = _form({2030: 0.4, 2050: 1.0})
    form.show()
    qapp.processEvents()
    _cell(form, 0, 0).setFocus()
    _cell(form, 0, 0).setValue(2040)            # typed, not finished
    form._target_re_years.set_values({2035: 0.5})
    qapp.processEvents()
    assert form._target_re_years.values() == {2035: 0.5}
    assert settings.target_re_penetration_by_year == {2030: 0.4, 2050: 1.0}
    form.close()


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
