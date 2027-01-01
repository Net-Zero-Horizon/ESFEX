"""A transformer whose ends sit in two nodes joins them: ``nodes_connections``,
the MW between each pair of nodes, counts it beside the lines."""

from esfex.visualization.data import serializer
from esfex.visualization.data.gui_model import (
    GuiBus,
    GuiNode,
    GuiSystemState,
    GuiTransformer,
    GuiTransmissionLine,
)


def test_nodes_connections_sum_transformers_between_nodes():
    state = GuiSystemState(
        nodes=[GuiNode(index=0, name="A"), GuiNode(index=1, name="B")],
        buses={
            "a220": GuiBus(bus_id="a220", parent_node=0, voltage_kv=220.0),
            "a110": GuiBus(bus_id="a110", parent_node=0, voltage_kv=110.0),
            "b110": GuiBus(bus_id="b110", parent_node=1, voltage_kv=110.0),
        },
        transmission_lines=[GuiTransmissionLine(line_id="l0", from_bus="a110", to_bus="b110",
                                                capacity_mw=1200.0, voltage_kv=110.0)],
        transformers=[
            # Crosses from node A's 220 kV bus to node B's 110 kV bus
            GuiTransformer(name="T1", from_bus="a220", to_bus="b110", rated_power_mva=3000.0),
            # Inside node A: no inter-node capacity
            GuiTransformer(name="T2", from_bus="a220", to_bus="a110", rated_power_mva=500.0),
        ],
    )
    sys_dict: dict = {}
    serializer._apply_gui_state_to_dict(state, sys_dict)
    assert sys_dict["nodes"]["nodes_connections"] == [0.0, 4200.0, 4200.0, 0.0]
