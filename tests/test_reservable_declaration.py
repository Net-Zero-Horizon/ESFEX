"""What a generator declares in ``reservable``.

Every generator the Grid Builder, the importers or the Studio created
declared ``reservable: true``, solar and wind included: the data model's
default was true and nothing set it by class. The model never gives reserve
to a variable renewable, so no result depended on the value, but the project
file declared the opposite of what the unit is. A generator created without
the flag now declares what its class is (``default_reservable``): false for
sun, wind and ocean, true for every other unit. A file's own value is kept.

The Studio had the "Provides reserves" check box only in the battery form:
a generator's value could be changed only in the YAML. The generator form
has it now. The candidate technologies had both defects too.
"""

import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, "tests")

from esfex.config.loader import load_config  # noqa: E402
from esfex.config.schema import default_reservable, is_variable_renewable  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "studio_export_island.yaml"

# (type, fuel) -> declared reservable when created
CASES = [
    ("Renewable", "Sun", False),
    ("Renewable", "Solar", False),
    ("Renewable", "Solar PV", False),
    ("Renewable", "Wind", False),
    ("Renewable", "Wind offshore", False),
    ("Renewable", "wind_onshore", False),
    ("Renewable", "OTEC", False),
    ("Renewable", "Wave", False),
    ("Renewable", "None", False),
    ("Renewable", "", False),
    ("Renewable", "Water", True),
    ("Renewable", "Hydro", True),
    ("Renewable", "Biomass", True),
    ("Renewable", "Geothermal", True),
    ("Non-renewable", "Gas", True),
    ("Non-renewable", "Uranium", True),
    ("Non-renewable", "Sun", True),
]


@pytest.mark.parametrize("unit_type,fuel,declared", CASES)
def test_default_by_class(unit_type, fuel, declared):
    assert default_reservable(unit_type, fuel) is declared


@pytest.mark.parametrize("unit_type,fuel,declared", CASES)
def test_default_never_declares_reserve_the_model_cannot_give(unit_type, fuel, declared):
    """Not reservable = variable whatever its reservoir. Hydro is the one
    class declared reservable that the model treats as variable, where it
    has no reservoir."""
    if not declared:
        assert is_variable_renewable(unit_type, fuel, 0.0)
        assert is_variable_renewable(unit_type, fuel, 100.0)
    elif is_variable_renewable(unit_type, fuel, 0.0):
        assert fuel in ("Water", "Hydro")
        assert not is_variable_renewable(unit_type, fuel, 100.0)


def _instance(key, gen_type, fuel, **kw):
    from esfex.visualization.data.gui_model import GuiGeneratorInstance

    return GuiGeneratorInstance(instance_id=f"{key}_bus_0", unit_key=key, name=key,
                                gen_type=gen_type, fuel=fuel, **kw)


@pytest.mark.parametrize("unit_type,fuel,declared", CASES)
def test_new_instance_declares_its_class(unit_type, fuel, declared):
    pytest.importorskip("PySide6")
    assert _instance("u", unit_type, fuel).reservable is declared


def test_given_value_is_kept():
    pytest.importorskip("PySide6")
    assert _instance("pv", "Renewable", "Sun", reservable=True).reservable is True
    assert _instance("gas", "Non-renewable", "Gas", reservable=False).reservable is False


def test_generator_added_in_the_studio(qapp):
    """The path of the Studio and of the PyPSA and OSeMOSYS importers."""
    from esfex.visualization.data.gui_model import GuiModel

    model = GuiModel()
    model.add_node("N")
    made = {fuel: model.add_generator_instance(fuel.lower(), fuel, gen_type, fuel)
            for gen_type, fuel in (("Renewable", "Sun"), ("Renewable", "Wind"),
                                   ("Renewable", "Water"), ("Non-renewable", "Gas"))}
    declared = {fuel: model.state.generators[i].reservable for fuel, i in made.items()}
    assert declared == {"Sun": False, "Wind": False, "Water": True, "Gas": True}
    own = model.add_generator_instance("pv2", "PV 2", "Renewable", "Sun", reservable=True)
    assert model.state.generators[own].reservable is True


def test_saved_project_declares_the_class_and_keeps_the_files_value(tmp_path):
    """The fixture is a project of before: its solar unit says ``reservable:
    true``. Saving it again leaves that value alone; the units added now are
    written with their class's value."""
    pytest.importorskip("PySide6")
    from esfex.visualization.data.serializer import (
        config_to_global_settings,
        config_to_gui_states,
        gui_state_to_yaml,
    )

    raw = yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))
    assert raw["systems"]["island"]["generators"]["solar"]["reservable"] is True
    cfg = load_config(FIXTURE)
    states = config_to_gui_states(cfg, base_dir=FIXTURE.parent)
    state = next(iter(states.values()))
    for key, gen_type, fuel in (("pv_new", "Renewable", "Sun"), ("wind_new", "Renewable", "Wind"),
                                ("hydro_new", "Renewable", "Water"),
                                ("gas_new", "Non-renewable", "Gas")):
        inst = _instance(key, gen_type, fuel, rated_power=5.0)
        state.generators[inst.instance_id] = inst
    # What the form sets on a dispatchable unit reaches the file
    off = _instance("gas_off", "Non-renewable", "Gas", rated_power=5.0, reservable=False)
    state.generators[off.instance_id] = off
    out = tmp_path / "resaved.yaml"
    gui_state_to_yaml(states, cfg, out, global_settings=config_to_global_settings(cfg))
    gens = yaml.safe_load(out.read_text(encoding="utf-8"))["systems"]["island"]["generators"]
    assert {k: g["reservable"] for k, g in gens.items()} == {
        "solar": True, "diesel": True,
        "pv_new": False, "wind_new": False, "hydro_new": True, "gas_new": True,
        "gas_off": False}
    again = load_config(out).systems["island"].generators
    assert again["pv_new"].reservable is False and again["gas_new"].reservable is True
    assert again["gas_off"].reservable is False


# ── Studio form ─────────────────────────────────────────────────────────


def test_generator_form_edits_reservable(qapp):
    from PySide6.QtCore import Qt

    from esfex.visualization.data.gui_model import GuiModel
    from esfex.visualization.panels.generator_form import GeneratorForm

    model = GuiModel()
    model.add_node(name="N0")
    pv = model.add_generator_instance("pv", "PV", "Renewable", "Sun")
    gas = model.add_generator_instance("gas", "Gas", "Non-renewable", "Gas")
    gens = model.state.generators
    form = GeneratorForm(model)
    form.load_element(pv)
    assert not form._reservable.isChecked()
    form.load_element(gas)
    assert form._reservable.isChecked()
    form._reservable.setChecked(False)
    assert gens[gas].reservable is False and gens[pv].reservable is False
    form._reservable.setChecked(True)
    assert gens[gas].reservable is True and gens[pv].reservable is False
    # Loading a unit writes nothing
    form.load_element(pv)
    assert [gens[pv].reservable, gens[gas].reservable] == [False, True]

    # Two units that differ keep their values until the box is set
    form.load_elements([pv, gas])
    assert form._reservable.checkState() == Qt.PartiallyChecked
    form._num_units.setValue(2)
    assert [gens[pv].num_units, gens[gas].num_units] == [2, 2]
    assert [gens[pv].reservable, gens[gas].reservable] == [False, True]
    form._reservable.setCheckState(Qt.Unchecked)
    assert [gens[pv].reservable, gens[gas].reservable] == [False, False]
    form._reservable.setCheckState(Qt.Checked)
    assert [gens[pv].reservable, gens[gas].reservable] == [True, True]


# ── Candidate technologies ──────────────────────────────────────────────
# A technology whose file did not say ``reservable`` was reservable, solar and
# wind included, and the technology form could not change it.


def _candidate(name, unit_type, fuel, **kw):
    from esfex.config.schema import TechnologyConfig

    return TechnologyConfig(name=name, type=unit_type, fuel=fuel, lifetime=25,
                            invest_cost=[1.0e6], invest_max_power=[100.0],
                            eff_at_rated=[0.5], degradation_rate=[0.0], **kw)


@pytest.mark.parametrize("unit_type,fuel,declared", CASES)
def test_a_technology_declares_what_the_model_gives_it(unit_type, fuel, declared):
    # A technology has no reservoir: hydro is a variable renewable there
    declared = declared and fuel not in ("Water", "Hydro")
    assert _candidate("T", unit_type, fuel).reservable is declared
    assert _candidate("T", unit_type, fuel).reservable is not is_variable_renewable(unit_type, fuel)
    for given in (True, False):
        assert _candidate("T", unit_type, fuel, reservable=given).reservable is given


def _island(technologies, battery_technologies=None):
    from test_runner import _make_esfex_config, _make_generator
    from test_zones import _make_battery_technology, _make_system_config

    li = _make_battery_technology("Li", 1)
    return _make_esfex_config(_make_system_config(
        num_nodes=1, coords=[(21.0, -80.0)], technologies=technologies,
        battery_technologies={"li": li, **(battery_technologies or {})},
        generators={"gas": _make_generator("Gas", "Non-renewable", "Gas", [100.0])}))


def test_the_studio_keeps_and_edits_the_technologies_declaration(tmp_path, qapp):
    from esfex.visualization.data.serializer import (
        config_to_global_settings,
        config_to_gui_states,
        gui_state_to_yaml,
    )

    def resave(cfg, edit=lambda techs: None):
        states = config_to_gui_states(cfg)
        (state,) = states.values()
        edit({t.name: t for t in state.technologies.values()})
        out = tmp_path / "s.yaml"
        gui_state_to_yaml(states, cfg, out, global_settings=config_to_global_settings(cfg))
        (raw,) = yaml.safe_load(out.read_text(encoding="utf-8"))["systems"].values()
        return load_config(out), {k: t["reservable"] for k, t in
                                  [*raw["technologies"].items(),
                                   *raw["battery_technologies"].items()]}

    cfg, saved = resave(_island({
        "pv": _candidate("PV", "Renewable", "Sun"),
        "gas_new": _candidate("Gas CC", "Non-renewable", "Gas"),
        "old_wind": _candidate("Wind", "Renewable", "Wind", reservable=True)}))
    # The file's own value stays
    assert saved == {"pv": False, "gas_new": True, "old_wind": True, "li": True}

    def edit(techs):
        techs["Gas CC"].reservable = techs["Li"].reservable = techs["Wind"].reservable = False

    assert resave(cfg, edit)[1] == {"pv": False, "gas_new": False, "old_wind": False,
                                    "li": False}


def test_a_technology_and_a_battery_technology_of_one_name_keep_their_own(tmp_path, qapp):
    """One catalog entry stands for both: it shows and writes the battery's."""
    from esfex.visualization.data.serializer import (
        config_to_global_settings,
        config_to_gui_states,
        gui_state_to_yaml,
    )

    cfg = _island({"li": _candidate("Li", "Non-renewable", "Gas", reservable=False)})
    states = config_to_gui_states(cfg)
    out = tmp_path / "s.yaml"
    gui_state_to_yaml(states, cfg, out, global_settings=config_to_global_settings(cfg))
    (system,) = load_config(out).systems.values()
    assert system.technologies["li"].reservable is False
    assert system.battery_technologies["li"].reservable is True


def test_the_technology_form_edits_what_the_master_can_build(qapp):
    from PySide6.QtCore import Qt

    from esfex.visualization.data.gui_model import GuiModel
    from esfex.visualization.panels.technology_form import TechnologyForm

    model = GuiModel()
    gas = model.add_technology("Gas CC", "Non-renewable", tech_key="gas")
    pv = model.add_technology("PV", "Renewable", tech_key="pv", reservable=False)
    li = model.add_technology("Li", "Storage", battery_tech_key="li")
    other = model.add_technology("Other", "Renewable")
    form, techs = TechnologyForm(model), model.state.technologies

    def shown(*ids):
        form.load_element(ids[0]) if len(ids) == 1 else form.load_elements(list(ids))
        return form._ops_layout.isRowVisible(form._reservable)

    assert shown(gas) and shown(li) and shown(gas, pv)
    assert not shown(other) and not shown(gas, other)
    form.load_element(pv)
    assert not form._reservable.isChecked()
    form.load_element(gas)
    assert form._reservable.isChecked()
    form._reservable.setChecked(False)
    assert [techs[i].reservable for i in (gas, pv, li)] == [False, False, True]
    # Two that differ keep their own until the box is set
    form.load_elements([gas, li])
    assert form._reservable.checkState() == Qt.PartiallyChecked
    form._degradation_rate.setValue(0.01)
    form._on_changed()
    assert [techs[i].reservable for i in (gas, li)] == [False, True]
    form._reservable.setCheckState(Qt.Checked)
    assert [techs[i].reservable for i in (gas, li)] == [True, True]
