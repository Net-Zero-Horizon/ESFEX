"""Life extension of existing units is a choice, off unless it is made.

The master used to create a life-extension variable, and one row per time
step, for every existing generator and battery past its lifetime; a case that
does not extend lives had to price the extension out. The system has a switch
(``life_extension``) and each generator and battery its own setting, which
overrides the system's. These tests cover the configuration and the Studio;
the master's side is in the Julia tests and in test_life_extension_cost.py
and test_dispatch_end_of_life.py.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from esfex.config.loader import load_config
from esfex.config.schema import BatteryConfig, GeneratorConfig, SystemConfig
from esfex.config.unknown_keys import find_unknown_keys

FIXTURE = Path(__file__).parent / "fixtures" / "studio_export_island.yaml"


def _project(tmp_path: Path, system=None, diesel=None, bess=None) -> Path:
    """The island fixture with the given life-extension settings."""
    raw = yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))
    island = raw["systems"]["island"]
    for holder, value in ((island, system), (island["generators"]["diesel"], diesel),
                          (island["batteries"]["bess"], bess)):
        if value is not None:
            holder["life_extension"] = value
    p = tmp_path / "cfg.yaml"
    p.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    return p


def test_schema_defaults():
    assert SystemConfig.model_fields["life_extension"].default is False
    assert GeneratorConfig.model_fields["life_extension"].default is None
    assert BatteryConfig.model_fields["life_extension"].default is None


def test_a_file_without_the_switch_loads_with_life_extension_off(tmp_path):
    island = load_config(_project(tmp_path)).systems["island"]
    assert island.life_extension is False
    assert island.generators["diesel"].life_extension is None
    assert island.batteries["bess"].life_extension is None


def test_studio_keeps_the_settings_on_save(tmp_path):
    pytest.importorskip("PySide6")
    from esfex.visualization.data.serializer import (
        config_to_global_settings, config_to_gui_states, gui_state_to_yaml,
    )

    cfg = load_config(_project(tmp_path, system=True, diesel=False, bess=True))
    states = config_to_gui_states(cfg, base_dir=FIXTURE.parent)
    out = tmp_path / "resaved.yaml"
    gui_state_to_yaml(states, cfg, out, global_settings=config_to_global_settings(cfg))
    saved = yaml.safe_load(out.read_text(encoding="utf-8"))
    island = saved["systems"]["island"]
    assert island["life_extension"] is True
    assert island["generators"]["diesel"]["life_extension"] is False
    assert island["batteries"]["bess"]["life_extension"] is True
    # A unit that follows the system writes nothing
    assert "life_extension" not in island["generators"]["solar"]
    assert find_unknown_keys(saved) == []
    again = load_config(out).systems["island"]
    assert again.life_extension is True
    assert again.generators["diesel"].life_extension is False
    assert again.generators["solar"].life_extension is None
    assert again.batteries["bess"].life_extension is True


def test_system_form_edits_the_switch(qapp):
    from esfex.visualization.data.gui_model import GuiModel
    from esfex.visualization.panels.system_form import SystemForm

    model = GuiModel()
    assert model.state.settings.life_extension is False
    form = SystemForm(model)
    form.load_element()
    assert not form._life_extension.isChecked()
    form._life_extension.setChecked(True)   # toggled -> _on_changed
    assert model.state.settings.life_extension is True


@pytest.mark.parametrize("kind", ["generator", "battery"])
def test_unit_form_edits_its_own_setting(qapp, kind):
    from esfex.visualization.data.gui_model import GuiModel

    model = GuiModel()
    model.add_node(name="N0")
    if kind == "generator":
        from esfex.visualization.panels.generator_form import GeneratorForm
        ids = [model.add_generator_instance(unit_key=f"u{i}", name=f"G{i}",
                                            gen_type="Non-renewable", fuel="Gas", node=0,
                                            rated_power=1.0) for i in range(2)]
        form, units = GeneratorForm(model), model.state.generators
    else:
        from esfex.visualization.panels.battery_form import BatteryForm
        ids = [model.add_battery_instance(unit_key=f"b{i}", name=f"B{i}", node=0)
               for i in range(2)]
        form, units = BatteryForm(model), model.state.batteries
    a, b = ids
    combo = form._life_extension

    # One unit: as the system until the user chooses
    form.load_element(a)
    assert combo.currentData() == "system" and units[a].life_extension is None
    combo.setCurrentIndex(combo.findData("on"))
    assert units[a].life_extension is True and units[b].life_extension is None
    form.load_element(b)                     # not sticky across units
    assert combo.currentData() == "system"

    # Several units with different settings: mixed, and left alone
    form.load_elements([a, b])
    assert combo.currentData() is None       # the "mixed" placeholder
    form._on_changed()
    assert (units[a].life_extension, units[b].life_extension) == (True, None)
    # Choosing a value sets it on all of them
    combo.setCurrentIndex(combo.findData("off"))
    assert (units[a].life_extension, units[b].life_extension) == (False, False)
    form.load_element(a)
    assert combo.currentData() == "off"
    combo.setCurrentIndex(combo.findData("system"))
    assert units[a].life_extension is None
