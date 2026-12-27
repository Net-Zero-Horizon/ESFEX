"""What a generator declares in ``reservable``.

Every generator the Grid Builder, the importers or the Studio created
declared ``reservable: true``, solar and wind included: the data model's
default was true and nothing set it by class. The model never gives reserve
to a variable renewable, so no result depended on the value, but the project
file declared the opposite of what the unit is. A generator created without
the flag now declares what its class is (``default_reservable``): false for
sun, wind and ocean, true for every other unit. A file's own value is kept.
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
        config_to_global_settings, config_to_gui_states, gui_state_to_yaml,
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
    out = tmp_path / "resaved.yaml"
    gui_state_to_yaml(states, cfg, out, global_settings=config_to_global_settings(cfg))
    gens = yaml.safe_load(out.read_text(encoding="utf-8"))["systems"]["island"]["generators"]
    assert {k: g["reservable"] for k, g in gens.items()} == {
        "solar": True, "diesel": True,
        "pv_new": False, "wind_new": False, "hydro_new": True, "gas_new": True}
    again = load_config(out).systems["island"].generators
    assert again["pv_new"].reservable is False and again["gas_new"].reservable is True
