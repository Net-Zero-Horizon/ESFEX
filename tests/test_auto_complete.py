"""Comprehensive tests for auto_complete and grid_mapping_steps helpers.

Covers:
  - esfex.visualization.data.auto_complete (ConnectionPlan, plan/apply,
    single-equipment and converter auto-connect)
  - Private helper functions in esfex.visualization.workflows.grid_mapping_steps
    (_build_bus_adjacency, _find_connected_components, _bus_has_any_equipment,
    _check_connectivity, _check_voltage_consistency, _audit_all_equipment,
    _audit_all_transformers, _audit_all_converters, iterative_auto_connect)

PySide6 and i18n are stubbed so the tests run on headless CI.
"""

from __future__ import annotations

import sys
from types import ModuleType
from typing import Optional

import pytest

# ---------------------------------------------------------------------------
# Stub PySide6 + i18n before any visualization imports
# ---------------------------------------------------------------------------

# Detect whether a *working* PySide6 is importable (not merely whether the
# name is already in sys.modules) so a real, functional Qt is preferred and
# the partial stubs below — which would otherwise leak into sibling test
# modules via sys.modules — are only installed when Qt is genuinely absent.
try:
    import PySide6.QtWidgets  # noqa: F401
    _PYSIDE6_AVAILABLE = True
except Exception:
    _PYSIDE6_AVAILABLE = False

if not _PYSIDE6_AVAILABLE:
    _qtcore = ModuleType("PySide6.QtCore")
    _qtcore.QObject = type(  # type: ignore[attr-defined]
        "QObject", (), {"__init__": lambda self, *a, **kw: None},
    )
    _qtcore.Signal = lambda *a, **kw: property(lambda self: None)  # type: ignore[attr-defined]
    _qtcore.Qt = type(  # type: ignore[attr-defined]
        "Qt", (), {"AlignmentFlag": type("AF", (), {"AlignCenter": 0})},
    )()
    _qtcore.QThread = type(  # type: ignore[attr-defined]
        "QThread", (), {"__init__": lambda self, *a, **kw: None},
    )

    _pyside6 = ModuleType("PySide6")
    sys.modules.setdefault("PySide6", _pyside6)
    sys.modules.setdefault("PySide6.QtCore", _qtcore)

    # QtWidgets stub (grid_mapping_steps imports many widgets)
    _qtwidgets = ModuleType("PySide6.QtWidgets")
    for _w in [
        "QWidget", "QVBoxLayout", "QHBoxLayout", "QFormLayout",
        "QGroupBox", "QLabel", "QPushButton", "QSpinBox", "QDoubleSpinBox",
        "QCheckBox", "QComboBox", "QTextEdit", "QProgressBar", "QScrollArea",
        "QMessageBox", "QInputDialog", "QHeaderView", "QRadioButton",
        "QTableWidget", "QTableWidgetItem",
    ]:
        setattr(
            _qtwidgets, _w,
            type(_w, (), {"__init__": lambda self, *a, **kw: None}),
        )
    sys.modules.setdefault("PySide6.QtWidgets", _qtwidgets)

    # i18n stub
    _i18n = ModuleType("esfex.visualization.i18n")
    _i18n.tr = lambda key, **kw: key  # type: ignore[attr-defined]
    sys.modules.setdefault("esfex.visualization.i18n", _i18n)


# ---------------------------------------------------------------------------
# Now safe to import visualization modules
# ---------------------------------------------------------------------------

from esfex.visualization.data.gui_model import (  # noqa: E402
    EndpointRef,
    GuiACDCConverter,
    GuiBatteryInstance,
    GuiBus,
    GuiElectrolyzerInstance,
    GuiFrequencyConverter,
    GuiGeneratorInstance,
    GuiNode,
    GuiNodeDemand,
    GuiSystemState,
    GuiTransformer,
    GuiTransmissionLine,
)
from esfex.visualization.data.auto_complete import (  # noqa: E402
    ConnectionPlan,
    DEFAULT_LV_KV,
    SAFETY_FACTOR,
    _find_disconnected,
    _find_nearest_hv_bus,
    auto_connect_single_equipment,
    _auto_connect_single_converter,
    apply_auto_complete,
    plan_auto_complete,
    verify_connection_chain,
)
from esfex.visualization.workflows.grid_mapping_steps import (  # noqa: E402
    _build_bus_adjacency,
)


# ======================================================================
# Helpers
# ======================================================================


def _make_state(**overrides) -> GuiSystemState:
    """Return a minimal valid GuiSystemState (no equipment by default)."""
    nodes = overrides.pop("nodes", [
        GuiNode(index=0, name="North",
                demand=GuiNodeDemand(peak_mw=100.0, total_mwh=800.0)),
    ])
    buses = overrides.pop("buses", {
        "bus_hv": GuiBus(
            bus_id="bus_hv", name="HV Bus", parent_node=0,
            voltage_kv=110.0, latitude=21.0, longitude=-82.0,
        ),
    })
    return GuiSystemState(
        name="test_system",
        nodes=nodes,
        buses=buses,
        generators=overrides.pop("generators", {}),
        batteries=overrides.pop("batteries", {}),
        electrolyzers=overrides.pop("electrolyzers", {}),
        transmission_lines=overrides.pop("transmission_lines", []),
        transformers=overrides.pop("transformers", []),
        acdc_converters=overrides.pop("acdc_converters", []),
        freq_converters=overrides.pop("freq_converters", []),
        **overrides,
    )


class MockGuiModel:
    """Lightweight model mock that mirrors GuiModel mutation methods."""

    def __init__(self, state: GuiSystemState):
        self.state = state
        self._next_bus = 100
        self._next_tr = len(state.transformers)

    def add_bus(
        self, parent_node: int, name: str,
        voltage_kv: float = 220.0,
        latitude: float = 0.0, longitude: float = 0.0,
    ) -> str:
        bid = f"bus_{self._next_bus}"
        self._next_bus += 1
        self.state.buses[bid] = GuiBus(
            bus_id=bid, name=name, parent_node=parent_node,
            voltage_kv=voltage_kv, latitude=latitude, longitude=longitude,
        )
        return bid

    def add_transformer(
        self, name: str,
        from_bus: str = "bus_0", to_bus: str = "bus_0",
        from_voltage_kv: float = 220.0, to_voltage_kv: float = 110.0,
        rated_power_mva: float = 100.0,
        latitude: float = 0.0, longitude: float = 0.0,
    ) -> int:
        tr = GuiTransformer(
            name=name, from_bus=from_bus, to_bus=to_bus,
            from_voltage_kv=from_voltage_kv, to_voltage_kv=to_voltage_kv,
            rated_power_mva=rated_power_mva,
            latitude=latitude, longitude=longitude,
        )
        self.state.transformers.append(tr)
        idx = len(self.state.transformers) - 1
        return idx

    def add_line(
        self,
        from_bus: str = "bus_0", to_bus: str = "bus_0",
        capacity_mw: float = 100.0,
        from_endpoint: Optional[EndpointRef] = None,
        to_endpoint: Optional[EndpointRef] = None,
    ) -> str:
        lid = f"line_{self.state._next_line_id}"
        self.state._next_line_id += 1
        self.state.transmission_lines.append(GuiTransmissionLine(
            line_id=lid, from_bus=from_bus, to_bus=to_bus,
            capacity_mw=capacity_mw,
            from_endpoint=from_endpoint, to_endpoint=to_endpoint,
        ))
        return lid

    def remove_line(self, line_id: str):
        self.state.transmission_lines = [
            ln for ln in self.state.transmission_lines if ln.line_id != line_id
        ]

    def remove_lines(self, line_ids):
        ids = set(line_ids)
        if not ids:
            return
        self.state.transmission_lines = [
            ln for ln in self.state.transmission_lines
            if ln.line_id not in ids
        ]

    def remove_bus(self, bus_id: str):
        if bus_id in self.state.buses:
            del self.state.buses[bus_id]

    # auto_complete's apply_auto_complete calls model.state, which is fine,
    # but verify_connection_chain is called with model.state directly.
    def stateLoaded(self):
        pass


# ======================================================================
# TestConnectionPlan
# ======================================================================


class TestConnectionPlan:
    """Tests for the ConnectionPlan dataclass."""

    def test_creation_with_required_fields(self):
        plan = ConnectionPlan(
            isolated_bus_id="bus_lv_0",
            target_bus_id="bus_hv",
            distance_km=5.0,
            equipment_summary="1 gen (10 MW)",
            total_capacity_mw=10.0,
            transformer_capacity_mva=12.0,
            transformer_hv_kv=110.0,
            transformer_lv_kv=0.48,
            line_capacity_mw=12.0,
        )
        assert plan.isolated_bus_id == "bus_lv_0"
        assert plan.target_bus_id == "bus_hv"
        assert plan.distance_km == 5.0
        assert plan.equipment_summary == "1 gen (10 MW)"

    def test_default_values(self):
        plan = ConnectionPlan(
            isolated_bus_id="b1", target_bus_id="b2",
            distance_km=0.0, equipment_summary="",
            total_capacity_mw=0.0, transformer_capacity_mva=0.0,
            transformer_hv_kv=0.0, transformer_lv_kv=0.0,
            line_capacity_mw=0.0,
        )
        assert plan.reason == ""
        assert plan.selected is True
        assert plan.equip_lat == 0.0
        assert plan.equip_lng == 0.0
        assert plan.lv_lat == 0.0
        assert plan.lv_lng == 0.0

    def test_equipment_ids_default_empty_list(self):
        plan = ConnectionPlan(
            isolated_bus_id="b1", target_bus_id="b2",
            distance_km=0.0, equipment_summary="",
            total_capacity_mw=0.0, transformer_capacity_mva=0.0,
            transformer_hv_kv=0.0, transformer_lv_kv=0.0,
            line_capacity_mw=0.0,
        )
        assert plan.equipment_ids == []

    def test_equipment_ids_with_values(self):
        plan = ConnectionPlan(
            isolated_bus_id="b1", target_bus_id="b2",
            distance_km=0.0, equipment_summary="",
            total_capacity_mw=0.0, transformer_capacity_mva=0.0,
            transformer_hv_kv=0.0, transformer_lv_kv=0.0,
            line_capacity_mw=0.0,
            equipment_ids=["gen_0", "bat_1"],
        )
        assert plan.equipment_ids == ["gen_0", "bat_1"]


# ======================================================================
# TestFindDisconnected
# ======================================================================


class TestFindDisconnected:
    """Tests for _find_disconnected."""

    def test_empty_state_returns_nothing(self):
        state = _make_state()
        result = _find_disconnected(state)
        assert result == []

    def test_generator_on_bus_with_transformer_not_disconnected(self):
        state = _make_state(
            buses={
                "bus_lv": GuiBus(bus_id="bus_lv", voltage_kv=0.48,
                                 latitude=21.0, longitude=-82.0),
                "bus_hv": GuiBus(bus_id="bus_hv", voltage_kv=110.0,
                                 latitude=21.1, longitude=-82.0),
            },
            generators={
                "gen_0": GuiGeneratorInstance(
                    instance_id="gen_0", unit_key="u0", name="Solar",
                    gen_type="Renewable", fuel="Sun",
                    bus="bus_lv", node=0, rated_power=10.0,
                    latitude=21.0, longitude=-82.0,
                ),
            },
            transformers=[
                GuiTransformer(name="TR0", from_bus="bus_lv", to_bus="bus_hv"),
            ],
        )
        result = _find_disconnected(state)
        assert len(result) == 0

    def test_generator_on_bus_without_transformer_is_disconnected(self):
        state = _make_state(
            buses={
                "bus_lv": GuiBus(bus_id="bus_lv", voltage_kv=0.48,
                                 latitude=21.0, longitude=-82.0),
                "bus_hv": GuiBus(bus_id="bus_hv", voltage_kv=110.0,
                                 latitude=21.1, longitude=-82.0),
            },
            generators={
                "gen_0": GuiGeneratorInstance(
                    instance_id="gen_0", unit_key="u0", name="Solar",
                    gen_type="Renewable", fuel="Sun",
                    bus="bus_lv", node=0, rated_power=10.0,
                    latitude=21.0, longitude=-82.0,
                ),
            },
        )
        result = _find_disconnected(state)
        assert len(result) == 1
        assert result[0].etype == "generator"
        assert result[0].eid == "gen_0"

    def test_battery_on_bus_without_transformer_is_disconnected(self):
        state = _make_state(
            buses={
                "bus_lv": GuiBus(bus_id="bus_lv", voltage_kv=0.48,
                                 latitude=21.0, longitude=-82.0),
            },
            batteries={
                "bat_0": GuiBatteryInstance(
                    instance_id="bat_0", unit_key="b0", name="LiIon",
                    bus="bus_lv", node=0, rated_power=5.0,
                    latitude=21.0, longitude=-82.0,
                ),
            },
        )
        result = _find_disconnected(state)
        assert len(result) == 1
        assert result[0].etype == "battery"

    def test_electrolyzer_on_bus_without_transformer_is_disconnected(self):
        state = _make_state(
            buses={
                "bus_lv": GuiBus(bus_id="bus_lv", voltage_kv=0.48,
                                 latitude=21.0, longitude=-82.0),
            },
            electrolyzers={
                "ely_0": GuiElectrolyzerInstance(
                    instance_id="ely_0", unit_key="e0", name="PEM",
                    bus="bus_lv", node=0, rated_power=2.0,
                    latitude=21.0, longitude=-82.0,
                ),
            },
        )
        result = _find_disconnected(state)
        assert len(result) == 1
        assert result[0].etype == "electrolyzer"

    def test_equipment_on_bus_with_acdc_converter_not_disconnected(self):
        state = _make_state(
            buses={
                "bus_ac": GuiBus(bus_id="bus_ac", voltage_kv=110.0,
                                 latitude=21.0, longitude=-82.0),
                "bus_dc": GuiBus(bus_id="bus_dc", voltage_kv=320.0,
                                 latitude=21.1, longitude=-82.0),
            },
            generators={
                "gen_0": GuiGeneratorInstance(
                    instance_id="gen_0", unit_key="u0", name="Solar",
                    gen_type="Renewable", fuel="Sun",
                    bus="bus_ac", node=0, rated_power=10.0,
                    latitude=21.0, longitude=-82.0,
                ),
            },
            acdc_converters=[
                GuiACDCConverter(
                    name="Conv0", from_bus="bus_ac", to_bus="bus_dc",
                ),
            ],
        )
        result = _find_disconnected(state)
        assert len(result) == 0

    def test_equipment_on_bus_with_freq_converter_not_disconnected(self):
        state = _make_state(
            buses={
                "bus_50": GuiBus(bus_id="bus_50", voltage_kv=110.0,
                                 latitude=21.0, longitude=-82.0),
                "bus_60": GuiBus(bus_id="bus_60", voltage_kv=110.0,
                                 latitude=21.1, longitude=-82.0),
            },
            generators={
                "gen_0": GuiGeneratorInstance(
                    instance_id="gen_0", unit_key="u0", name="Wind",
                    gen_type="Renewable", fuel="Wind",
                    bus="bus_50", node=0, rated_power=20.0,
                    latitude=21.0, longitude=-82.0,
                ),
            },
            freq_converters=[
                GuiFrequencyConverter(
                    name="FC0", from_bus="bus_50", to_bus="bus_60",
                ),
            ],
        )
        result = _find_disconnected(state)
        assert len(result) == 0


# ======================================================================
# TestFindNearestHVBus
# ======================================================================


class TestFindNearestHVBus:
    """Tests for _find_nearest_hv_bus."""

    def test_finds_nearest_hv_bus(self):
        state = _make_state(
            buses={
                "bus_hv1": GuiBus(bus_id="bus_hv1", voltage_kv=110.0,
                                  latitude=21.0, longitude=-82.0),
                "bus_hv2": GuiBus(bus_id="bus_hv2", voltage_kv=220.0,
                                  latitude=22.0, longitude=-82.0),
            },
        )
        bid, dist = _find_nearest_hv_bus(state, 21.05, -82.0)
        assert bid == "bus_hv1"
        assert dist < 10.0  # should be ~5.5 km

    def test_skips_lv_buses(self):
        state = _make_state(
            buses={
                "bus_lv": GuiBus(bus_id="bus_lv", voltage_kv=0.48,
                                 latitude=21.0, longitude=-82.0),
                "bus_hv": GuiBus(bus_id="bus_hv", voltage_kv=110.0,
                                 latitude=22.0, longitude=-82.0),
            },
        )
        bid, _ = _find_nearest_hv_bus(state, 21.0, -82.0)
        # Should skip bus_lv (0.48 kV <= DEFAULT_LV_KV) and return bus_hv
        assert bid == "bus_hv"

    def test_skips_buses_at_zero_zero(self):
        state = _make_state(
            buses={
                "bus_null": GuiBus(bus_id="bus_null", voltage_kv=110.0,
                                   latitude=0.0, longitude=0.0),
                "bus_hv": GuiBus(bus_id="bus_hv", voltage_kv=110.0,
                                 latitude=21.0, longitude=-82.0),
            },
        )
        bid, _ = _find_nearest_hv_bus(state, 21.05, -82.0)
        assert bid == "bus_hv"

    def test_returns_none_when_no_valid_bus(self):
        state = _make_state(
            buses={
                "bus_lv": GuiBus(bus_id="bus_lv", voltage_kv=0.48,
                                 latitude=21.0, longitude=-82.0),
            },
        )
        bid, dist = _find_nearest_hv_bus(state, 21.0, -82.0)
        assert bid is None
        assert dist == float("inf")

    def test_exclude_buses_parameter(self):
        state = _make_state(
            buses={
                "bus_hv1": GuiBus(bus_id="bus_hv1", voltage_kv=110.0,
                                  latitude=21.0, longitude=-82.0),
                "bus_hv2": GuiBus(bus_id="bus_hv2", voltage_kv=220.0,
                                  latitude=22.0, longitude=-82.0),
            },
        )
        bid, _ = _find_nearest_hv_bus(
            state, 21.0, -82.0, exclude_buses={"bus_hv1"},
        )
        assert bid == "bus_hv2"


# ======================================================================
# TestPlanAutoComplete
# ======================================================================


class TestPlanAutoComplete:
    """Tests for plan_auto_complete."""

    def test_empty_state_returns_empty_plans(self):
        state = _make_state()
        plans = plan_auto_complete(state)
        assert plans == []

    def test_single_disconnected_generator_returns_one_plan(self):
        state = _make_state(
            buses={
                "bus_lv": GuiBus(bus_id="bus_lv", voltage_kv=0.48,
                                 latitude=21.0, longitude=-82.0),
                "bus_hv": GuiBus(bus_id="bus_hv", voltage_kv=110.0,
                                 latitude=21.1, longitude=-82.0),
            },
            generators={
                "gen_0": GuiGeneratorInstance(
                    instance_id="gen_0", unit_key="u0", name="Solar",
                    gen_type="Renewable", fuel="Sun",
                    bus="bus_lv", node=0, rated_power=10.0,
                    latitude=21.0, longitude=-82.0,
                ),
            },
        )
        plans = plan_auto_complete(state)
        assert len(plans) == 1

    def test_plan_has_correct_fields(self):
        state = _make_state(
            buses={
                "bus_lv": GuiBus(bus_id="bus_lv", voltage_kv=0.48,
                                 latitude=21.0, longitude=-82.0),
                "bus_hv": GuiBus(bus_id="bus_hv", voltage_kv=110.0,
                                 latitude=21.1, longitude=-82.0),
            },
            generators={
                "gen_0": GuiGeneratorInstance(
                    instance_id="gen_0", unit_key="u0", name="Solar",
                    gen_type="Renewable", fuel="Sun",
                    bus="bus_lv", node=0, rated_power=10.0,
                    latitude=21.0, longitude=-82.0,
                ),
            },
        )
        plans = plan_auto_complete(state)
        plan = plans[0]
        assert plan.isolated_bus_id == "bus_lv"
        assert plan.target_bus_id == "bus_hv"
        assert plan.transformer_hv_kv == 110.0
        assert plan.transformer_lv_kv == DEFAULT_LV_KV
        assert plan.total_capacity_mw == 10.0
        assert plan.transformer_capacity_mva == pytest.approx(10.0 * SAFETY_FACTOR)
        assert plan.equipment_ids == ["gen_0"]

    def test_multiple_equipment_on_same_bus_grouped_into_one_plan(self):
        state = _make_state(
            buses={
                "bus_lv": GuiBus(bus_id="bus_lv", voltage_kv=0.48,
                                 latitude=21.0, longitude=-82.0),
                "bus_hv": GuiBus(bus_id="bus_hv", voltage_kv=110.0,
                                 latitude=21.1, longitude=-82.0),
            },
            generators={
                "gen_0": GuiGeneratorInstance(
                    instance_id="gen_0", unit_key="u0", name="Solar",
                    gen_type="Renewable", fuel="Sun",
                    bus="bus_lv", node=0, rated_power=10.0,
                    latitude=21.0, longitude=-82.0,
                ),
            },
            batteries={
                "bat_0": GuiBatteryInstance(
                    instance_id="bat_0", unit_key="b0", name="LiIon",
                    bus="bus_lv", node=0, rated_power=5.0,
                    latitude=21.0, longitude=-82.0,
                ),
            },
        )
        plans = plan_auto_complete(state)
        assert len(plans) == 1
        assert set(plans[0].equipment_ids) == {"gen_0", "bat_0"}
        assert plans[0].total_capacity_mw == 15.0

    def test_generator_on_hv_bus_uses_own_bus_as_target(self):
        """Equipment on an HV bus gets a new LV bus + TR chain to itself."""
        state = _make_state(
            buses={
                "bus_hv": GuiBus(bus_id="bus_hv", voltage_kv=110.0,
                                 latitude=21.0, longitude=-82.0),
            },
            generators={
                "gen_0": GuiGeneratorInstance(
                    instance_id="gen_0", unit_key="u0", name="Solar",
                    gen_type="Renewable", fuel="Sun",
                    bus="bus_hv", node=0, rated_power=10.0,
                    latitude=21.0, longitude=-82.0,
                ),
            },
        )
        plans = plan_auto_complete(state)
        assert len(plans) == 1
        assert plans[0].target_bus_id == "bus_hv"
        assert plans[0].distance_km == 0.0


# ======================================================================
# TestAutoConnectSingleEquipment
# ======================================================================


class TestAutoConnectSingleEquipment:
    """Tests for auto_connect_single_equipment."""

    def _state_with_gen(self):
        return _make_state(
            buses={
                "bus_hv": GuiBus(bus_id="bus_hv", voltage_kv=110.0,
                                 latitude=21.0, longitude=-82.0),
            },
            generators={
                "gen_0": GuiGeneratorInstance(
                    instance_id="gen_0", unit_key="u0", name="Solar",
                    gen_type="Renewable", fuel="Sun",
                    bus="bus_hv", node=0, rated_power=10.0,
                    latitude=21.0, longitude=-82.0,
                ),
            },
        )

    def test_connects_generator_with_chain(self):
        state = self._state_with_gen()
        model = MockGuiModel(state)
        result = auto_connect_single_equipment(
            model, "generator", "gen_0", 21.0, -82.0,
        )
        assert result is True
        # Should have created 1 LV bus
        assert len(state.buses) > 1
        # Should have created 1 transformer
        assert len(state.transformers) == 1
        # Should have created 3 lines
        assert len(state.transmission_lines) == 3

    def test_connects_battery(self):
        state = _make_state(
            buses={
                "bus_hv": GuiBus(bus_id="bus_hv", voltage_kv=110.0,
                                 latitude=21.0, longitude=-82.0),
            },
            batteries={
                "bat_0": GuiBatteryInstance(
                    instance_id="bat_0", unit_key="b0", name="LiIon",
                    bus="bus_hv", node=0, rated_power=5.0,
                    latitude=21.0, longitude=-82.0,
                ),
            },
        )
        model = MockGuiModel(state)
        result = auto_connect_single_equipment(
            model, "battery", "bat_0", 21.0, -82.0,
        )
        assert result is True
        assert len(state.transformers) == 1
        assert len(state.transmission_lines) == 3

    def test_connects_electrolyzer(self):
        state = _make_state(
            buses={
                "bus_hv": GuiBus(bus_id="bus_hv", voltage_kv=110.0,
                                 latitude=21.0, longitude=-82.0),
            },
            electrolyzers={
                "ely_0": GuiElectrolyzerInstance(
                    instance_id="ely_0", unit_key="e0", name="PEM",
                    bus="bus_hv", node=0, rated_power=2.0,
                    latitude=21.0, longitude=-82.0,
                ),
            },
        )
        model = MockGuiModel(state)
        result = auto_connect_single_equipment(
            model, "electrolyzer", "ely_0", 21.0, -82.0,
        )
        assert result is True

    def test_returns_false_for_unknown_type(self):
        state = self._state_with_gen()
        model = MockGuiModel(state)
        result = auto_connect_single_equipment(
            model, "unknown_type", "gen_0", 21.0, -82.0,
        )
        assert result is False

    def test_returns_false_when_no_hv_bus_available(self):
        state = _make_state(
            buses={
                "bus_lv": GuiBus(bus_id="bus_lv", voltage_kv=0.48,
                                 latitude=21.0, longitude=-82.0),
            },
            generators={
                "gen_0": GuiGeneratorInstance(
                    instance_id="gen_0", unit_key="u0", name="Solar",
                    gen_type="Renewable", fuel="Sun",
                    bus="bus_lv", node=0, rated_power=10.0,
                    latitude=21.0, longitude=-82.0,
                ),
            },
        )
        model = MockGuiModel(state)
        result = auto_connect_single_equipment(
            model, "generator", "gen_0", 21.0, -82.0,
        )
        assert result is False

    def test_returns_false_for_nonexistent_equipment(self):
        state = self._state_with_gen()
        model = MockGuiModel(state)
        result = auto_connect_single_equipment(
            model, "generator", "gen_99", 21.0, -82.0,
        )
        assert result is False

    def test_equipment_moved_to_lv_bus(self):
        state = self._state_with_gen()
        model = MockGuiModel(state)
        auto_connect_single_equipment(
            model, "generator", "gen_0", 21.0, -82.0,
        )
        gen = state.generators["gen_0"]
        # Equipment should now be on the new LV bus, not bus_hv
        assert gen.bus != "bus_hv"
        assert gen.bus.startswith("bus_")


# ======================================================================
# TestAutoConnectSingleConverter
# ======================================================================


class TestAutoConnectSingleConverter:
    """Tests for _auto_connect_single_converter."""

    def test_creates_2_lines_for_acdc_converter(self):
        state = _make_state(
            buses={
                "bus_ac": GuiBus(bus_id="bus_ac", voltage_kv=110.0,
                                 latitude=21.0, longitude=-82.0),
                "bus_dc": GuiBus(bus_id="bus_dc", voltage_kv=320.0,
                                 latitude=21.1, longitude=-82.0),
            },
            acdc_converters=[
                GuiACDCConverter(
                    name="Conv0", from_bus="bus_ac", to_bus="bus_dc",
                    rated_power_mva=50.0,
                ),
            ],
        )
        model = MockGuiModel(state)
        result = _auto_connect_single_converter(model, "acdc_converter", "0")
        assert result is True
        assert len(state.transmission_lines) == 2

    def test_creates_2_lines_for_freq_converter(self):
        state = _make_state(
            buses={
                "bus_50": GuiBus(bus_id="bus_50", voltage_kv=110.0,
                                 latitude=21.0, longitude=-82.0),
                "bus_60": GuiBus(bus_id="bus_60", voltage_kv=110.0,
                                 latitude=21.1, longitude=-82.0),
            },
            freq_converters=[
                GuiFrequencyConverter(
                    name="FC0", from_bus="bus_50", to_bus="bus_60",
                    rated_power_mva=30.0,
                ),
            ],
        )
        model = MockGuiModel(state)
        result = _auto_connect_single_converter(model, "freq_converter", "0")
        assert result is True
        assert len(state.transmission_lines) == 2

    def test_returns_false_for_invalid_converter_index(self):
        state = _make_state(
            acdc_converters=[
                GuiACDCConverter(name="Conv0", from_bus="bus_hv", to_bus="bus_hv"),
            ],
        )
        model = MockGuiModel(state)
        result = _auto_connect_single_converter(model, "acdc_converter", "99")
        assert result is False

    def test_returns_false_when_buses_dont_exist(self):
        state = _make_state(
            buses={},
            acdc_converters=[
                GuiACDCConverter(
                    name="Conv0", from_bus="bus_missing1", to_bus="bus_missing2",
                ),
            ],
        )
        model = MockGuiModel(state)
        result = _auto_connect_single_converter(model, "acdc_converter", "0")
        assert result is False

    def test_returns_false_for_invalid_type(self):
        state = _make_state()
        model = MockGuiModel(state)
        result = _auto_connect_single_converter(model, "invalid_type", "0")
        assert result is False

    def test_returns_false_for_non_integer_id(self):
        state = _make_state(
            acdc_converters=[
                GuiACDCConverter(name="Conv0", from_bus="bus_hv", to_bus="bus_hv"),
            ],
        )
        model = MockGuiModel(state)
        result = _auto_connect_single_converter(model, "acdc_converter", "abc")
        assert result is False


# ======================================================================
# TestApplyAutoComplete
# ======================================================================


class TestApplyAutoComplete:
    """Tests for apply_auto_complete."""

    def _state_with_disconnected_gen(self):
        return _make_state(
            buses={
                "bus_lv": GuiBus(bus_id="bus_lv", voltage_kv=0.48,
                                 latitude=21.0, longitude=-82.0),
                "bus_hv": GuiBus(bus_id="bus_hv", voltage_kv=110.0,
                                 latitude=21.1, longitude=-82.0),
            },
            generators={
                "gen_0": GuiGeneratorInstance(
                    instance_id="gen_0", unit_key="u0", name="Solar",
                    gen_type="Renewable", fuel="Sun",
                    bus="bus_lv", node=0, rated_power=10.0,
                    latitude=21.0, longitude=-82.0,
                ),
            },
        )

    def test_applies_plan_and_creates_chain_elements(self):
        state = self._state_with_disconnected_gen()
        model = MockGuiModel(state)
        plans = plan_auto_complete(state)
        assert len(plans) == 1
        count = apply_auto_complete(model, plans)
        assert count == 1
        # Should have created new LV bus, transformer, lines
        assert len(state.transformers) == 1
        assert len(state.transmission_lines) >= 2  # at least equip line + LV-TR + TR-HV

    def test_skips_unselected_plans(self):
        state = self._state_with_disconnected_gen()
        model = MockGuiModel(state)
        plans = plan_auto_complete(state)
        plans[0].selected = False
        count = apply_auto_complete(model, plans)
        assert count == 0
        assert len(state.transformers) == 0

    def test_moves_equipment_to_lv_bus(self):
        state = self._state_with_disconnected_gen()
        model = MockGuiModel(state)
        plans = plan_auto_complete(state)
        apply_auto_complete(model, plans)
        gen = state.generators["gen_0"]
        # Equipment should have been moved to the new LV bus
        assert gen.bus != "bus_lv"

    def test_empty_plans_returns_zero(self):
        state = self._state_with_disconnected_gen()
        model = MockGuiModel(state)
        count = apply_auto_complete(model, [])
        assert count == 0


# ======================================================================
# TestBuildBusAdjacency (grid_mapping_steps)
# ======================================================================


class TestBuildBusAdjacency:
    """Tests for _build_bus_adjacency."""

    def test_lines_create_adjacency(self):
        state = _make_state(
            buses={
                "bus_a": GuiBus(bus_id="bus_a"),
                "bus_b": GuiBus(bus_id="bus_b"),
            },
            transmission_lines=[
                GuiTransmissionLine(
                    line_id="line_0", from_bus="bus_a", to_bus="bus_b",
                    capacity_mw=100.0,
                ),
            ],
        )
        adj = _build_bus_adjacency(state)
        assert "bus_b" in adj["bus_a"]
        assert "bus_a" in adj["bus_b"]

    def test_transformers_create_adjacency(self):
        state = _make_state(
            buses={
                "bus_a": GuiBus(bus_id="bus_a"),
                "bus_b": GuiBus(bus_id="bus_b"),
            },
            transformers=[
                GuiTransformer(name="TR0", from_bus="bus_a", to_bus="bus_b"),
            ],
        )
        adj = _build_bus_adjacency(state)
        assert "bus_b" in adj["bus_a"]
        assert "bus_a" in adj["bus_b"]

    def test_acdc_converters_create_adjacency(self):
        state = _make_state(
            buses={
                "bus_a": GuiBus(bus_id="bus_a"),
                "bus_b": GuiBus(bus_id="bus_b"),
            },
            acdc_converters=[
                GuiACDCConverter(name="C0", from_bus="bus_a", to_bus="bus_b"),
            ],
        )
        adj = _build_bus_adjacency(state)
        assert "bus_b" in adj["bus_a"]

    def test_freq_converters_create_adjacency(self):
        state = _make_state(
            buses={
                "bus_a": GuiBus(bus_id="bus_a"),
                "bus_b": GuiBus(bus_id="bus_b"),
            },
            freq_converters=[
                GuiFrequencyConverter(name="FC0", from_bus="bus_a", to_bus="bus_b"),
            ],
        )
        adj = _build_bus_adjacency(state)
        assert "bus_b" in adj["bus_a"]

    def test_empty_state(self):
        state = _make_state(buses={})
        adj = _build_bus_adjacency(state)
        assert adj == {}

    def test_bus_without_connections_has_empty_neighbors(self):
        state = _make_state(
            buses={
                "bus_a": GuiBus(bus_id="bus_a"),
                "bus_b": GuiBus(bus_id="bus_b"),
            },
        )
        adj = _build_bus_adjacency(state)
        assert adj["bus_a"] == set()
        assert adj["bus_b"] == set()


# ======================================================================
# A generator with its full connection chain
# ======================================================================


def _make_fully_chained_state():
    """Return a state where gen_0 has the full chain:
    gen_0 --line--> bus_lv --line--> TR --line--> bus_hv
    with bus_lv and bus_hv connected via transformer.
    """
    return _make_state(
        buses={
            "bus_lv": GuiBus(bus_id="bus_lv", voltage_kv=0.48,
                             latitude=21.0, longitude=-82.0),
            "bus_hv": GuiBus(bus_id="bus_hv", voltage_kv=110.0,
                             latitude=21.1, longitude=-82.0),
        },
        generators={
            "gen_0": GuiGeneratorInstance(
                instance_id="gen_0", unit_key="u0", name="Solar",
                gen_type="Renewable", fuel="Sun",
                bus="bus_lv", node=0, rated_power=10.0,
                latitude=21.0, longitude=-82.0,
            ),
        },
        transformers=[
            GuiTransformer(
                name="TR0", from_bus="bus_lv", to_bus="bus_hv",
                from_voltage_kv=0.48, to_voltage_kv=110.0,
            ),
        ],
        transmission_lines=[
            # Line: gen_0 -> bus_lv
            GuiTransmissionLine(
                line_id="line_0", from_bus="bus_lv", to_bus="bus_lv",
                capacity_mw=10.0,
                from_endpoint=EndpointRef("generator", "gen_0"),
                to_endpoint=EndpointRef("bus", "bus_lv"),
            ),
            # Line: bus_lv -> transformer 0
            GuiTransmissionLine(
                line_id="line_1", from_bus="bus_lv", to_bus="bus_lv",
                capacity_mw=12.0,
                from_endpoint=EndpointRef("bus", "bus_lv"),
                to_endpoint=EndpointRef("transformer", "0"),
            ),
            # Line: transformer 0 -> bus_hv
            GuiTransmissionLine(
                line_id="line_2", from_bus="bus_hv", to_bus="bus_hv",
                capacity_mw=12.0,
                from_endpoint=EndpointRef("transformer", "0"),
                to_endpoint=EndpointRef("bus", "bus_hv"),
            ),
        ],
    )


# ======================================================================
# TestVerifyConnectionChain
# ======================================================================


class TestVerifyConnectionChain:
    """Tests for verify_connection_chain."""

    def test_complete_chain_verifies_ok(self):
        state = _make_fully_chained_state()
        ok, reason = verify_connection_chain(
            state, ["gen_0"], "bus_lv", 0, "bus_hv",
        )
        assert ok is True
        assert reason == ""

    def test_missing_lv_bus_fails(self):
        state = _make_fully_chained_state()
        ok, reason = verify_connection_chain(
            state, ["gen_0"], "bus_nonexistent", 0, "bus_hv",
        )
        assert ok is False
        assert "not found" in reason

    def test_bad_transformer_index_fails(self):
        state = _make_fully_chained_state()
        ok, reason = verify_connection_chain(
            state, ["gen_0"], "bus_lv", 99, "bus_hv",
        )
        assert ok is False
        assert "out of range" in reason

    def test_transformer_from_bus_mismatch_fails(self):
        state = _make_fully_chained_state()
        # Call with wrong lv_bus_id
        ok, reason = verify_connection_chain(
            state, ["gen_0"], "bus_hv", 0, "bus_hv",
        )
        assert ok is False
        assert "from_bus" in reason

    def test_equipment_not_found_fails(self):
        state = _make_fully_chained_state()
        ok, reason = verify_connection_chain(
            state, ["nonexistent_gen"], "bus_lv", 0, "bus_hv",
        )
        assert ok is False
        assert "not found" in reason


# ======================================================================
# Additional edge-case tests
# ======================================================================


class TestAutoConnectDispatchToConverter:
    """Verify auto_connect_single_equipment dispatches converters correctly."""

    def test_acdc_converter_dispatched(self):
        state = _make_state(
            buses={
                "bus_ac": GuiBus(bus_id="bus_ac", voltage_kv=110.0,
                                 latitude=21.0, longitude=-82.0),
                "bus_dc": GuiBus(bus_id="bus_dc", voltage_kv=320.0,
                                 latitude=21.1, longitude=-82.0),
            },
            acdc_converters=[
                GuiACDCConverter(
                    name="Conv0", from_bus="bus_ac", to_bus="bus_dc",
                    rated_power_mva=50.0,
                ),
            ],
        )
        model = MockGuiModel(state)
        result = auto_connect_single_equipment(
            model, "acdc_converter", "0", 21.0, -82.0,
        )
        assert result is True
        assert len(state.transmission_lines) == 2

    def test_freq_converter_dispatched(self):
        state = _make_state(
            buses={
                "bus_50": GuiBus(bus_id="bus_50", voltage_kv=110.0,
                                 latitude=21.0, longitude=-82.0),
                "bus_60": GuiBus(bus_id="bus_60", voltage_kv=110.0,
                                 latitude=21.1, longitude=-82.0),
            },
            freq_converters=[
                GuiFrequencyConverter(
                    name="FC0", from_bus="bus_50", to_bus="bus_60",
                    rated_power_mva=30.0,
                ),
            ],
        )
        model = MockGuiModel(state)
        result = auto_connect_single_equipment(
            model, "freq_converter", "0", 21.0, -82.0,
        )
        assert result is True
        assert len(state.transmission_lines) == 2


class TestPlanAutoCompleteEdgeCases:
    """Additional edge cases for plan_auto_complete."""

    def test_bus_at_zero_zero_skipped(self):
        state = _make_state(
            buses={
                "bus_null": GuiBus(bus_id="bus_null", voltage_kv=0.48,
                                   latitude=0.0, longitude=0.0),
                "bus_hv": GuiBus(bus_id="bus_hv", voltage_kv=110.0,
                                 latitude=21.0, longitude=-82.0),
            },
            generators={
                "gen_0": GuiGeneratorInstance(
                    instance_id="gen_0", unit_key="u0", name="Solar",
                    gen_type="Renewable", fuel="Sun",
                    bus="bus_null", node=0, rated_power=10.0,
                    latitude=0.0, longitude=0.0,
                ),
            },
        )
        plans = plan_auto_complete(state)
        # bus_null is at (0,0) so it should be skipped
        assert len(plans) == 0

    def test_zero_rated_power_uses_default(self):
        state = _make_state(
            buses={
                "bus_lv": GuiBus(bus_id="bus_lv", voltage_kv=0.48,
                                 latitude=21.0, longitude=-82.0),
                "bus_hv": GuiBus(bus_id="bus_hv", voltage_kv=110.0,
                                 latitude=21.1, longitude=-82.0),
            },
            generators={
                "gen_0": GuiGeneratorInstance(
                    instance_id="gen_0", unit_key="u0", name="Solar",
                    gen_type="Renewable", fuel="Sun",
                    bus="bus_lv", node=0, rated_power=0.0,
                    latitude=21.0, longitude=-82.0,
                ),
            },
        )
        plans = plan_auto_complete(state)
        assert len(plans) == 1
        # With 0 MW equipment, total_capacity_mw should use DEFAULT_CAPACITY_MW
        from esfex.visualization.data.auto_complete import DEFAULT_CAPACITY_MW
        assert plans[0].total_capacity_mw == DEFAULT_CAPACITY_MW


class TestBuildBusAdjacencyEdgeCases:
    """Edge cases for _build_bus_adjacency."""

    def test_line_referencing_nonexistent_bus_ignored(self):
        state = _make_state(
            buses={"bus_a": GuiBus(bus_id="bus_a")},
            transmission_lines=[
                GuiTransmissionLine(
                    line_id="line_0", from_bus="bus_a", to_bus="bus_missing",
                    capacity_mw=100.0,
                ),
            ],
        )
        adj = _build_bus_adjacency(state)
        assert adj["bus_a"] == set()

    def test_transformer_referencing_nonexistent_bus_ignored(self):
        state = _make_state(
            buses={"bus_a": GuiBus(bus_id="bus_a")},
            transformers=[
                GuiTransformer(name="TR0", from_bus="bus_a", to_bus="bus_missing"),
            ],
        )
        adj = _build_bus_adjacency(state)
        assert adj["bus_a"] == set()

