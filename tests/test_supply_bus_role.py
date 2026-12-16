"""A bus whose generator is its only use is a connection bus.

``BusConfig`` defines a ``connection`` bus as a junction that connects
generators, batteries, transformers or lines and takes no demand, and a
``mixed`` bus as one with generation and demand. The role repair run on
every save called each bus with a generator or battery ``mixed``, so a
138 kV plant bus set to ``connection`` by a script came back ``mixed``
(finding 28 of the Caribbean case: Old Harbour and Parnassus, Jamaica), and
the demand distribution offers ``mixed`` buses the node's demand. A supply
bus is now ``mixed`` only when it takes demand.
"""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

from esfex.config.loader import load_config  # noqa: E402
from esfex.config.schema import (  # noqa: E402
    ESFEXConfig,
    MetaNetworkConfig,
    NodeConfig,
    SystemConfig,
)
from esfex.visualization.data.gui_model import (  # noqa: E402
    GuiBus,
    GuiGeneratorInstance,
    GuiSystemState,
    GuiTransformer,
)
from esfex.visualization.data.serializer import (  # noqa: E402
    config_to_gui_states,
    gui_state_to_yaml,
)
from esfex.visualization.workflows.grid_mapping_quality import (  # noqa: E402
    repair_bus_roles_and_demand,
)

NAME = "Island"


def _config():
    return ESFEXConfig(
        meta_network=MetaNetworkConfig(systems=[NAME]),
        systems={NAME: SystemConfig(
            name=NAME, nodes=NodeConfig(num_nodes=1, nodes_connections=[0.0]),
            fuel_transport_distances=[[0.0]], fuels={})},
    )


def _state(plant_role="connection", plant_fraction=0.0, with_load_bus=True):
    """A plant on a 138 kV bus beside the node's 69 kV substation bus."""
    buses = {"plant": GuiBus(bus_id="plant", name="Plant 138 kV", voltage_kv=138.0,
                             role=plant_role, demand_fraction=plant_fraction,
                             latitude=18.0, longitude=-77.0)}
    transformers = []
    if with_load_bus:
        buses["sub"] = GuiBus(bus_id="sub", name="Sub 69 kV", voltage_kv=69.0,
                              role="load", demand_fraction=1.0 - plant_fraction,
                              latitude=18.0, longitude=-77.01)
        transformers = [GuiTransformer(
            name="T", from_bus="plant", to_bus="sub", from_voltage_kv=138.0,
            to_voltage_kv=69.0, rated_power_mva=200.0)]
    gen = GuiGeneratorInstance(
        instance_id="oh_n0", unit_key="oh", name="Old Harbour", gen_type="Non-renewable",
        fuel="Fuel_oil", node=0, rated_power=200.0, bus="plant",
        latitude=18.0, longitude=-77.0)
    return GuiSystemState(name=NAME, buses=buses, generators={"oh_n0": gen},
                          transformers=transformers)


def _roles(state):
    return {bid: (b.role, b.demand_fraction) for bid, b in state.buses.items()}


def _saved_and_reloaded(state, tmp_path, times=1):
    cfg = _config()
    for i in range(times):
        out = tmp_path / f"p{i}.yaml"
        gui_state_to_yaml({NAME: state}, base_config=cfg, output_path=out)
        cfg = load_config(out)
        state = config_to_gui_states(cfg, base_dir=str(tmp_path))[NAME]
    return state


def test_a_plant_bus_set_to_connection_stays_connection(tmp_path):
    state = _saved_and_reloaded(_state(), tmp_path, times=2)
    assert _roles(state) == {"plant": ("connection", 0.0), "sub": ("load", 1.0)}


def test_an_old_mixed_plant_bus_without_demand_is_saved_as_connection(tmp_path):
    state = _saved_and_reloaded(_state(plant_role="mixed"), tmp_path)
    assert _roles(state)["plant"] == ("connection", 0.0)


def test_a_plant_bus_with_demand_is_mixed():
    state = _state(plant_role="connection", plant_fraction=0.0, with_load_bus=False)
    repair_bus_roles_and_demand(state)
    # Only bus of its node: it takes the node's demand
    assert _roles(state) == {"plant": ("mixed", 1.0)}


def test_a_plant_bus_sharing_the_demand_stays_mixed():
    state = _state(plant_role="mixed", plant_fraction=0.3)
    repair_bus_roles_and_demand(state)
    assert _roles(state) == {"plant": ("mixed", 0.3), "sub": ("load", 0.7)}


def test_a_mixed_role_chosen_in_the_bus_form_is_kept():
    state = _state(plant_role="mixed")
    state.buses["plant"].role_user_set = True
    repair_bus_roles_and_demand(state)
    assert _roles(state)["plant"] == ("mixed", 0.0)


def test_the_demand_distribution_does_not_offer_the_plant_bus():
    from esfex.visualization.workflows.demand_distribution_steps import _load_buses_of_node

    state = _state(plant_role="mixed")
    repair_bus_roles_and_demand(state)
    assert [b.bus_id for b in _load_buses_of_node(state, 0)] == ["sub"]
