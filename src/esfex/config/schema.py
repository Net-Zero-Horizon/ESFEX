"""
Pydantic configuration schema for ESFEX.

Defines strongly-typed dataclass models for all configuration entities:
- ESFEXConfig: Top-level configuration container
- SystemConfig: Per-system (e.g., Mainland, Island) configuration
- GeneratorConfig, BatteryConfig, NodeConfig, FuelConfig, etc.
"""

from __future__ import annotations

from enum import Enum
from pathlib import Path
from typing import Annotated, Any, Literal, Optional, Union

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    PrivateAttr,
    field_validator,
    model_validator,
)

from esfex.config.legacy_keys import rename_legacy_system_keys
from esfex.utils.temporal import HOURS_STD_YEAR


# =============================================================================
# BASE MODELS AND ENUMS
# =============================================================================


class FuelConfig(BaseModel):
    """Fuel definition with physical and economic properties."""

    name: str
    unit: Optional[str] = None  # None for renewable sources
    emission_factor: float = Field(ge=0, description="CO2 emissions (ton/MWh)")
    energy_content: Optional[float] = Field(None, ge=0, description="MWh per unit")
    # May be negative: waste-to-energy fuels carry a tipping fee (the plant is
    # paid to consume them), so the Grid Builder assigns e.g. -20 to "Waste".
    # A ge=0 floor here rejected such configs on load/import.
    price_base: float = Field(description="Base price (USD/unit; may be negative, "
                              "e.g. waste-to-energy tipping fees)")
    price_growth_rate: float = Field(
        default=0,
        description="Annual price growth rate from the first planning year (0.02 = +2 %/year); "
                    "scales the fuel balance price and the fuel_cost of every unit burning "
                    "this fuel")


def fuel_price_factor(fuels: Optional[dict[str, FuelConfig]], fuel: Optional[str],
                      year: int, base_year: int) -> float:
    """Growth of *fuel*'s price from *base_year* (the run's first planning
    year) to *year*: ``(1 + price_growth_rate) ** (year - base_year)`` of
    ``fuels[fuel]``; 1 when *fuels* has no such fuel. Same rule as Julia's
    ``fuel_price_factor`` (primary energy and the master)."""
    entry = (fuels or {}).get(fuel) if fuel else None
    rate = float(entry.price_growth_rate) if entry is not None else 0.0
    return (1.0 + rate) ** (year - base_year) if rate else 1.0


# Fuel data a system of a merged run keeps for itself, and the penalties it
# does not: the inertia shortfall is one for the run, the CO2 budget has its own
# list (``co2_budget_by_system``), and the merged master has one investment
# budget
_NODE_FUEL_FIELDS = ("price_base", "price_growth_rate", "emission_factor", "energy_content")
_SHARED_PENALTIES = ("loss_of_inertia", "co2_budget_violation", "investment_budget_violation")


class PenaltiesConfig(BaseModel):
    """Penalty costs for constraint violations."""

    loss_of_load: float = Field(default=10e6, description="$/MW not supplied")
    loss_of_reserve_static: float = Field(default=100, description="$/MW static reserve deficit")
    loss_of_reserve_dynamic: float = Field(default=100, description="$/MW dynamic reserve deficit")
    loss_of_inertia: float = Field(default=200, description="$/MW-s inertia deficit")
    max_curtailment_ratio: float = Field(default=0.05, ge=0, le=1, description="Annual cap on curtailment, per system, as a fraction of its RE generation over the year (0.05 = 5%); master only, the dispatch prices curtailment")
    curtailment_cost: float = Field(default=20.0, ge=0, description="$/MWh penalty for curtailed RE energy")
    rooftop_curtailment: float = Field(default=5, description="$/MWh rooftop curtailed")
    co2_cost: float = Field(default=10, description="$/tCO2")
    co2_budget_violation: float = Field(default=500, description="$/tCO2 over budget")
    investment_budget_violation: float = Field(default=10, ge=0, description="$ per $ over max_annual_investment in a year, in the master; with budget_scope 'total' (investment + operation) also per $ the year's dispatch spends above what the plan's investment left of it")
    fre_penetration_loss: float = Field(default=100, description="$/MWh RE shortfall")
    ev_loss: Optional[float] = Field(
        default=None,
        description="$/MWh EV driving energy not supplied (default: loss_of_load)",
    )
    loss_of_fuel_supply: float = Field(default=100, description="$/unit fuel deficit (at least 10 × the fuel's price plus its largest import cost) and excess supply")
    non_electric_demand_loss: float = Field(default=100, description="$/unit fuel demand unmet")

    @model_validator(mode="after")
    def _default_ev_loss(self) -> "PenaltiesConfig":
        # Driving energy the fleet cannot supply is unserved demand; a cheap
        # default makes leaving EVs uncharged cheaper than generating.
        if self.ev_loss is None:
            self.ev_loss = self.loss_of_load
        return self


class CO2BudgetConfig(BaseModel):
    """CO2 emissions budget configuration."""

    enabled: bool = True
    annual_budget: float = Field(default=1e6, ge=0, description="tonnes CO2 per year")


class SystemCO2Budget(BaseModel):
    """One system's CO2 budget inside a merged multi-system run.

    Built by the multi-system merge (not a YAML key): each original system
    keeps its own ``co2_budget`` and ``penalties.co2_budget_violation``
    over its own nodes (``first_node`` .. ``first_node + num_nodes - 1``,
    0-indexed in the merged network, plus ``extra_nodes``).
    """

    system: str
    first_node: int = Field(ge=0)
    num_nodes: int = Field(ge=0)
    # Nodes outside the contiguous range that also belong to this system:
    # development-zone nodes, appended after every system's nodes, join the
    # system of the bus they connect to.
    extra_nodes: list[int] = Field(default_factory=list)
    enabled: bool = True
    annual_budget: float = Field(ge=0, description="tonnes CO2 per year")
    violation_penalty: float = Field(description="$/tCO2 over budget")


class MergedSystem(BaseModel):
    """What one system of a merged multi-system run sets for its own nodes.

    Built by the multi-system merge (not a YAML key): the merged
    configuration has one ``penalties`` and one ``fuels`` block, and each
    system keeps its own prices, penalties and fuel data over its nodes
    (``first_node`` .. ``first_node + num_nodes - 1``, 0-indexed in the
    merged network, plus ``extra_nodes``, see ``SystemCO2Budget``).
    """

    system: str
    first_node: int = Field(ge=0)
    num_nodes: int = Field(ge=0)
    extra_nodes: list[int] = Field(default_factory=list)
    penalties: PenaltiesConfig
    fuels: dict[str, FuelConfig]

    @property
    def nodes(self) -> list[int]:
        return [*range(self.first_node, self.first_node + self.num_nodes), *self.extra_nodes]


class CriticalityPenalties(BaseModel):
    """Penalties by load criticality level."""

    critical: float = 1000
    high: float = 100
    medium: float = 10
    low: float = 1


# =============================================================================
# GIS / GEOGRAPHIC CONFIGURATION
# =============================================================================


class GeoCoordinate(BaseModel):
    """Geographic coordinate (WGS84)."""

    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    label: Optional[str] = None
    radius_km: float = Field(default=20.0, ge=0.1, le=500)


class BusConfig(BaseModel):
    """Electrical bus within a node.

    The `role` field declares the electrical purpose of the bus and controls
    how the optimization model treats it:

    - **connection**: Pure junction — only connects generators, batteries,
      transformers, or transmission lines. Does NOT carry demand; no
      load_shed/reserve variables are created. KCL only enforces power
      balance (Σ injections − Σ withdrawals = 0).
    - **load**: Demand-carrying bus (substation feeder). Has
      `demand_fraction > 0`; full KCL with load_shed and reserve terms.
    - **mixed**: Both connection and load (rare — e.g. industrial load
      co-located with its dedicated generator).

    Enforcing roles explicitly prevents spurious demand allocation to
    generator/transformer junction buses, which otherwise creates
    near-degenerate LPs that fail IPM convergence.
    """

    bus_id: Optional[str] = None
    name: str = ""
    parent_node: int = Field(ge=0, default=0)
    voltage_kv: float = Field(gt=0, default=220.0)
    frequency_hz: float = Field(gt=0, default=50.0)
    current_type: Literal["AC", "DC"] = "AC"
    bus_type: Literal["PQ", "PV", "slack"] = "PQ"
    role: Literal["connection", "load", "mixed"] = "load"
    demand_fraction: float = 1.0

    @model_validator(mode="after")
    def _validate_role_consistency(self) -> "BusConfig":
        if self.role == "connection" and self.demand_fraction != 0.0:
            raise ValueError(
                f"Bus {self.bus_id!r}: role='connection' requires demand_fraction=0 "
                f"(got {self.demand_fraction}). Connection buses do not carry load."
            )
        if self.role in ("load", "mixed") and self.demand_fraction < 0:
            raise ValueError(
                f"Bus {self.bus_id!r}: role={self.role!r} requires demand_fraction >= 0 "
                f"(got {self.demand_fraction})."
            )
        return self


class TransmissionLineGeo(BaseModel):
    """Geographic metadata for a transmission line."""

    line_id: Optional[str] = None
    from_node: int = Field(ge=0)
    to_node: int = Field(ge=0)
    from_bus: Optional[int] = None   # Bus index (0-indexed), preferred over from_node
    to_bus: Optional[int] = None     # Bus index (0-indexed), preferred over to_node
    # capacity_mw, reactance_pu, resistance_pu and susceptance_pu are those of
    # the whole line, all its num_circuits circuits together
    capacity_mw: Optional[float] = None
    waypoints: list[GeoCoordinate] = Field(
        default_factory=list,
        description="Intermediate geographic waypoints for line routing",
    )
    voltage_kv: Optional[float] = None
    line_type: Optional[Literal["overhead", "underground", "submarine"]] = None
    # Power flow properties (per-line overrides for global DC power flow defaults)
    length_km: Optional[float] = None
    reactance_pu: Optional[float] = None
    reactance_per_km: Optional[float] = Field(
        default=None, ge=0,
        description="Series reactance of one circuit (ohm/km) used to derive "
                    "reactance_pu from length_km (divided by num_circuits) "
                    "when reactance_pu is not set; "
                    "None or 0 = dc_power_flow.reactance_per_km",
    )
    resistance_pu: Optional[float] = None
    susceptance_pu: Optional[float] = None
    num_circuits: int = Field(
        default=1,
        description="Parallel circuits. Descriptive: capacity_mw and the "
                    "impedances already include every circuit and are not "
                    "rescaled by it",
    )
    # Operating cost of the flow ($ per MWh per km), set on inter-system
    # links: the master and the dispatch charge length_km × cost_per_mw_km × |flow|
    cost_per_mw_km: float = Field(default=0.0, ge=0)

    # Electrical properties
    frequency_hz: float = Field(default=50.0, gt=0, description="Operating frequency (Hz)")
    current_type: Literal["AC", "DC"] = Field(default="AC", description="Current type")

    # GUI endpoint references (preserved for round-trip spatial fidelity)
    from_endpoint_type: Optional[str] = None   # "node", "generator", "battery", etc.
    from_endpoint_id: Optional[str] = None     # element identifier
    to_endpoint_type: Optional[str] = None
    to_endpoint_id: Optional[str] = None


class TransformerConfig(BaseModel):
    """Transformer connecting different voltage levels between two nodes."""

    name: str
    from_node: int = Field(ge=0, description="HV-side node index (0-indexed)")
    to_node: int = Field(ge=0, description="LV-side node index (0-indexed)")
    from_bus: Optional[int] = None   # Bus index (0-indexed), preferred over from_node
    to_bus: Optional[int] = None     # Bus index (0-indexed), preferred over to_node
    from_voltage_kv: float = Field(gt=0)
    to_voltage_kv: float = Field(gt=0)
    rated_power_mva: float = Field(gt=0)
    impedance_pu: float = Field(default=0.1, gt=0)
    resistance_pu: Optional[float] = Field(default=None, description="Series resistance (p.u.), derived from losses if None")
    losses_fraction: float = Field(default=0.005, ge=0, le=1)


class TransmissionInterfaceConfig(BaseModel):
    """A group of lines and transformers whose flows together stay within a
    limit in each direction, as an operator limits the exchange between two
    areas. With one member it limits a line by direction.

    Each member goes with its direction: 1 counts its flow from ``from_bus``
    to ``to_bus`` towards the group's, -1 the opposite one. What the master
    builds on a member raises both limits by as much.
    """

    name: str
    lines: dict[str, Literal[1, -1]] = Field(
        default_factory=dict, description="line_id -> direction")
    transformers: dict[str, Literal[1, -1]] = Field(
        default_factory=dict, description="Transformer name -> direction")
    limit_mw: float = Field(ge=0, description="Limit in the group's direction (MW)")
    reverse_limit_mw: Optional[float] = Field(
        default=None, ge=0, description="Limit against it (MW); None = limit_mw")

    @property
    def reverse_mw(self) -> float:
        return self.limit_mw if self.reverse_limit_mw is None else self.reverse_limit_mw


class ACDCConverterConfig(BaseModel):
    """AC/DC converter (rectifier/inverter) connecting AC and DC buses."""

    name: str
    converter_type: Literal["VSC", "LCC"] = Field(default="VSC", description="VSC or LCC topology")
    from_node: int = Field(ge=0, description="AC-side node index (0-indexed)")
    to_node: int = Field(ge=0, description="DC-side node index (0-indexed)")
    from_bus: Optional[int] = None   # Bus index (0-indexed), preferred over from_node
    to_bus: Optional[int] = None     # Bus index (0-indexed), preferred over to_node
    from_voltage_kv: float = Field(default=220.0, gt=0)
    dc_voltage_kv: float = Field(default=320.0, gt=0)
    rated_power_mva: float = Field(default=100.0, gt=0)
    min_power_mva: float = Field(default=0.0, ge=0)
    efficiency_rectify: float = Field(default=0.98, gt=0, le=1, description="AC→DC efficiency")
    efficiency_invert: float = Field(default=0.98, gt=0, le=1, description="DC→AC efficiency")
    standby_losses_mw: float = Field(default=0.5, ge=0)
    reactive_power_min_mvar: float = Field(default=-50.0, description="Min Q (MVAr)")
    reactive_power_max_mvar: float = Field(default=50.0, description="Max Q (MVAr)")
    power_factor: float = Field(default=1.0, gt=0, le=1)
    impedance_pu: float = Field(default=0.05, gt=0)
    resistance_pu: float = Field(default=0.01, ge=0)
    invest_cost: float = Field(default=0.0, ge=0, description="$/MW")
    fixed_cost: float = Field(default=0.0, ge=0, description="$/MW/year")
    variable_cost: float = Field(default=0.0, ge=0, description="$/MWh")
    invest_max_power: float = Field(default=0.0, ge=0, description="Max investment over the horizon (MW)")
    lead_time: int = Field(
        default=0, ge=0,
        description="Years of construction before what the master builds enters service, "
        "as lead_time of technologies")
    life_time: int = Field(default=30, ge=1)
    initial_age: int = Field(default=0, ge=0)
    degradation_rate: float = Field(default=0.005, ge=0)


class FrequencyConverterConfig(BaseModel):
    """Frequency converter connecting buses at different frequencies."""

    name: str
    from_node: int = Field(ge=0, description="Frequency-A bus (0-indexed)")
    to_node: int = Field(ge=0, description="Frequency-B bus (0-indexed)")
    from_bus: Optional[int] = None   # Bus index (0-indexed), preferred over from_node
    to_bus: Optional[int] = None     # Bus index (0-indexed), preferred over to_node
    from_frequency_hz: float = Field(default=50.0, gt=0)
    to_frequency_hz: float = Field(default=60.0, gt=0)
    rated_power_mva: float = Field(default=100.0, gt=0)
    min_power_mva: float = Field(default=0.0, ge=0)
    efficiency_a_to_b: float = Field(default=0.98, gt=0, le=1)
    efficiency_b_to_a: float = Field(default=0.98, gt=0, le=1)
    standby_losses_mw: float = Field(default=0.5, ge=0)
    reactive_power_min_mvar: float = Field(default=-50.0)
    reactive_power_max_mvar: float = Field(default=50.0)
    impedance_pu: float = Field(default=0.05, gt=0)
    resistance_pu: float = Field(default=0.01, ge=0)
    invest_cost: float = Field(default=0.0, ge=0, description="$/MW")
    fixed_cost: float = Field(default=0.0, ge=0, description="$/MW/year")
    variable_cost: float = Field(default=0.0, ge=0, description="$/MWh")
    invest_max_power: float = Field(default=0.0, ge=0, description="Max investment over the horizon (MW)")
    lead_time: int = Field(
        default=0, ge=0,
        description="Years of construction before what the master builds enters service, "
        "as lead_time of technologies")
    life_time: int = Field(default=30, ge=1)
    initial_age: int = Field(default=0, ge=0)
    degradation_rate: float = Field(default=0.005, ge=0)


class DevelopmentZoneConfig(BaseModel):
    """Geographic zone where a technology can be developed."""

    name: str
    technology: str = Field(description="e.g., Solar, Wind, Battery")
    layer: Literal["electrical", "primary_energy"] = "electrical"
    polygon: list[GeoCoordinate] = Field(
        description="Vertices of the polygon boundary (closed ring)",
    )
    max_capacity_mw: Optional[float] = Field(default=None, ge=0)
    notes: Optional[str] = None

    # Interconnection parameters
    line_cost_per_mw_km: float = Field(
        default=1500.0, ge=0,
        description="Transmission line cost ($/MW/km)",
    )
    transformer_cost_per_mw: float = Field(
        default=50000.0, ge=0,
        description="Step-up transformer cost ($/MW)",
    )
    target_bus: Optional[int] = Field(
        default=None,
        description="Override nearest bus detection (0-indexed bus index)",
    )
    allowed_generators: Optional[list[str]] = Field(
        default=None,
        description="Generator keys allowed in zone (None = match by technology name)",
    )
    allowed_technologies: Optional[dict[str, float]] = Field(
        default=None,
        description=(
            "Technology keys mapped to max investment MW (0 = unlimited). "
            "None = match by zone.technology name/fuel."
        ),
    )
    exclusive: bool = Field(
        default=False,
        description=(
            "If True, matched technologies can ONLY invest at this zone. "
            "invest_max_power at all original nodes is set to 0 after expansion."
        ),
    )


class FuelEntryPointConfig(BaseModel):
    """Geographic entry point where fuel enters the system (port, pipeline terminal)."""

    name: str
    fuel: str = ""
    fuels: list[str] = Field(default_factory=list)
    node: int = Field(ge=0)
    coordinate: GeoCoordinate
    max_import_rate: float = Field(default=0, ge=0, description="Max import rate (units/hour)")
    import_cost: float = Field(default=0, ge=0, description="Import cost ($/unit)")
    fuel_params: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _populate_fuels(self) -> FuelEntryPointConfig:
        """Ensure ``fuels`` is populated from legacy ``fuel`` field."""
        if not self.fuels and self.fuel:
            self.fuels = [self.fuel]
        if not self.fuel and self.fuels:
            self.fuel = self.fuels[0]
        return self


# =============================================================================
# NETWORK CONFIGURATION
# =============================================================================


class NodeConfig(BaseModel):
    """Network topology and reserve requirements."""

    num_nodes: Optional[int] = Field(default=None, description="Number of nodes (auto-inferred if not set)")
    nodes_connections: list[float] = Field(
        description="Flattened NxN adjacency matrix with line capacities (MW)"
    )
    reserve_static: list[float] = Field(default_factory=list, description="Static reserve requirement per node (MW)")
    reserve_dynamic: list[float] = Field(default_factory=list, description="Dynamic reserve requirement per node (MW)")
    reserve_duration: list[int] = Field(
        default_factory=list,
        description="Hours per node for which the reserve a battery at the node holds by "
        "discharging must have stored energy behind it, in the dispatch and in the master. "
        "0: the battery's free power counts whatever it stores. Empty: 1 hour at every node")
    losses: list[float] = Field(default_factory=list, description="Transmission losses per node (fraction)")
    transference_invest_cost: list[float] = Field(default_factory=list, description="Transmission investment cost per node ($/MW); a corridor costs the higher of its two ends")
    transference_invest_max: list[float] = Field(default_factory=list, description="Max transmission investment over the horizon (MW)")
    transference_lead_time: list[NonNegativeInt] = Field(
        default_factory=list,
        description="Years of construction per node before the transmission investment enters "
        "service, as lead_time of technologies; a corridor takes the longer of its two ends")
    # Investment cost ($/MW), limit (MW) and construction time (years) of the
    # node pairs (i < j) that inter-system links join: theirs, not those of
    # the two nodes. Written by the merge of the systems, never read from a
    # file.
    _corridor_invest: dict[tuple[int, int], tuple[float, float, int]] = PrivateAttr(default_factory=dict)

    # GIS metadata (optional, backward-compatible)
    node_coordinates: Optional[list[GeoCoordinate]] = Field(
        default=None, description="Geographic coordinates per node (length = num_nodes)"
    )
    node_names: Optional[list[str]] = Field(
        default=None, description="Human-readable node names"
    )

    @model_validator(mode="after")
    def _set_defaults_from_num_nodes(self) -> "NodeConfig":
        """Auto-fill empty lists with defaults based on num_nodes."""
        import math
        n = self.num_nodes or int(math.sqrt(len(self.nodes_connections)))

        if not self.reserve_static:
            self.reserve_static = [0.0] * n
        if not self.reserve_dynamic:
            self.reserve_dynamic = [0.0] * n
        if not self.reserve_duration:
            self.reserve_duration = [1] * n
        if not self.losses:
            self.losses = [0.0] * n
        if not self.transference_invest_cost:
            self.transference_invest_cost = [0.0] * n
        if not self.transference_invest_max:
            self.transference_invest_max = [0.0] * n
        if not self.transference_lead_time:
            self.transference_lead_time = [0] * n

        if self.num_nodes is None:
            self.num_nodes = n

        return self


class DCPowerFlowConfig(BaseModel):
    """DC power flow model parameters."""

    reactance_per_km: float = Field(default=0.4, description="Line reactance (Ohm/km)")
    voltage_level_kv: float = Field(
        default=220.0,
        description="Nominal voltage (kV), used for lines without voltage_kv",
    )
    # NOTE: DC angle-difference limits were removed — in this DC formulation
    # they impose a non-physical pf ≤ b_line·max_angle throttle.  DC flows are
    # bounded by the explicit thermal pf ≤ line_capacity constraints.
    # max_angle_diff_deg is retained: it IS physically meaningful and
    # load-bearing in the ACOPF formulations (power_flow_mode='acopf_*').
    max_angle_diff_deg: float = Field(default=30.0, ge=0, le=90, description="Max angle diff (deg, ACOPF only)")
    slack_bus: int = Field(default=0, ge=0, description="Slack bus index (0-indexed)")

    # Transmission loss model
    loss_model: Literal["none", "linear", "pwl", "quadratic"] = Field(
        default="quadratic",
        description=(
            "Line losses: quadratic = r·F², linearised around the flows and solved "
            "again until it holds; pwl = r·F² by segments in one solve, as PyPSA "
            "(lines may lose more than that where it saves cost); linear = a "
            "constant fraction of the flow; none = lossless"
        ),
    )
    pwl_loss_tolerance_mw: float = Field(
        default=0.01, gt=0,
        description=(
            "Error tolerance (MW) of the segments of loss_model pwl, in the dispatch, "
            "the master problem and Benders: each line's segments are placed so that "
            "its losses stay within this many MW of r·F² (or within 10 % once "
            "that is wider), as PyPSA places them; a smaller value adds segments"
        ),
    )


class ACPowerFlowConfig(BaseModel):
    """AC power flow configuration.

    When power_flow_mode is 'dcopf_ac_verify', these settings control the
    Newton-Raphson verification step (post-DCOPF, UC mode only).

    When power_flow_mode starts with 'acopf_', base_mva and voltage limits
    are used for the ACOPF optimization formulation.
    """

    enabled: bool = False
    max_iterations: int = Field(default=50, ge=1)
    tolerance: float = Field(default=1e-6, gt=0)
    base_mva: float = Field(default=100.0, gt=0)
    voltage_min_pu: float = Field(default=0.90, gt=0, le=1.0)
    voltage_max_pu: float = Field(default=1.10, ge=1.0)
    check_hours: Literal["all", "peak", "sample"] = "peak"
    sample_count: int = Field(default=24, ge=1)
    # Default power factor for reactive limit estimation when Q limits not specified
    default_power_factor: float = Field(default=0.85, gt=0, le=1.0)
    # Load power factor for reactive demand estimation: Q_load = P_load × tan(acos(pf))
    load_power_factor: float = Field(default=0.9, gt=0, le=1.0)
    # Q slack penalty ($/MVAr) — penalizes reactive power imbalance
    q_slack_penalty: float = Field(default=100.0, ge=0)
    # Minimum reactance (p.u.) to clamp short lines/bus-ties
    min_reactance_pu: float = Field(default=0.01, gt=0)
    # Transformer tap ratio bounds — taps outside [min, max] are reset to 1.0
    tap_ratio_min: float = Field(default=0.5, gt=0)
    tap_ratio_max: float = Field(default=2.0, gt=0)
    # Q_min default ratio: Q_min = -ratio × Q_max (when Q limits not specified)
    q_min_ratio: float = Field(default=0.5, ge=0, le=1.0)


# =============================================================================
# BIDDING / OFFER CURVE CONFIGURATION
# =============================================================================


class CostCurveBlock(BaseModel):
    """A single price block in a stepwise offer curve."""

    fraction: float = Field(ge=0, le=1, description="Fraction of Pmax for this block")
    price: float = Field(ge=0, description="Marginal cost for this block ($/MWh)")


class CostCurveConfig(BaseModel):
    """Bidding/offer curve for a generator or battery at one node.

    All curve types are internally normalised to stepwise blocks by
    :func:`normalize_cost_curve`.
    """

    curve_type: Literal["flat", "linear", "stepwise", "exponential"] = "flat"

    # Flat
    flat_price: Optional[float] = Field(default=None, ge=0)

    # Stepwise
    blocks: Optional[list[CostCurveBlock]] = None

    # Linear: p(P) = price_at_zero + (price_at_max - price_at_zero) * P / Pmax
    price_at_zero: Optional[float] = Field(default=None, ge=0)
    price_at_max: Optional[float] = Field(default=None, ge=0)

    # Exponential: p(P) = base_price * exp(scale_factor * P / Pmax)
    base_price: Optional[float] = Field(default=None, ge=0)
    scale_factor: Optional[float] = Field(default=None, ge=0)

    # Number of linear segments for linear/exponential approximation
    num_segments: int = Field(default=5, ge=2, le=20)


def normalize_cost_curve(
    curve: CostCurveConfig,
    fallback_price: float = 0.0,
) -> list[CostCurveBlock]:
    """Convert any :class:`CostCurveConfig` to a list of stepwise blocks.

    Parameters
    ----------
    curve:
        The curve configuration to normalise.
    fallback_price:
        Scalar fuel_cost used when ``curve_type == "flat"`` and
        ``flat_price`` is not set.

    Returns
    -------
    list[CostCurveBlock]
        Always non-empty, fractions sum to 1.0.
    """
    import math

    ct = curve.curve_type

    if ct == "flat":
        p = curve.flat_price if curve.flat_price is not None else fallback_price
        return [CostCurveBlock(fraction=1.0, price=p)]

    if ct == "stepwise":
        if not curve.blocks:
            return [CostCurveBlock(fraction=1.0, price=fallback_price)]
        # Validate: fractions must sum ~1.0
        total = sum(b.fraction for b in curve.blocks)
        if abs(total - 1.0) > 0.01:
            # Auto-normalise fractions
            blocks = [
                CostCurveBlock(fraction=b.fraction / total, price=b.price)
                for b in curve.blocks
            ]
        else:
            blocks = list(curve.blocks)
        return blocks

    if ct == "linear":
        p0 = curve.price_at_zero if curve.price_at_zero is not None else fallback_price
        p1 = curve.price_at_max if curve.price_at_max is not None else fallback_price
        n = curve.num_segments
        frac = 1.0 / n
        blocks = []
        for k in range(n):
            # Marginal cost = average price over the segment interval
            lo = k / n
            hi = (k + 1) / n
            mid = (lo + hi) / 2
            seg_price = p0 + (p1 - p0) * mid
            blocks.append(CostCurveBlock(fraction=frac, price=round(seg_price, 6)))
        return blocks

    if ct == "exponential":
        bp = curve.base_price if curve.base_price is not None else fallback_price
        sf = curve.scale_factor if curve.scale_factor is not None else 1.0
        n = curve.num_segments
        frac = 1.0 / n
        blocks = []
        for k in range(n):
            lo = k / n
            hi = (k + 1) / n
            mid = (lo + hi) / 2
            seg_price = bp * math.exp(sf * mid)
            blocks.append(CostCurveBlock(fraction=frac, price=round(seg_price, 6)))
        return blocks

    # Fallback
    return [CostCurveBlock(fraction=1.0, price=fallback_price)]


# =============================================================================
# GENERATOR AND STORAGE CONFIGURATION
# =============================================================================


# Accepted spellings of the unit type, lower-cased. Projects saved from a
# non-English Studio (before the type combo was fixed) may hold a localized
# label; hand-written configs often use lower case.
_UNIT_TYPE_ALIASES = {
    "renewable": "Renewable", "renovable": "Renewable",
    "renouvelable": "Renewable", "renovável": "Renewable", "再生可能": "Renewable",
    "non-renewable": "Non-renewable", "non renewable": "Non-renewable",
    "nonrenewable": "Non-renewable", "no renovable": "Non-renewable",
    "non renouvelable": "Non-renewable", "não renovável": "Non-renewable",
    "非再生可能": "Non-renewable",
    "storage": "Storage", "electrolyzer": "Electrolyzer",
}


def file_value(unit, field: str):
    """``unit.field`` as the loaded file wrote it.

    The loader derives some costs of a generator or technology that the file
    leaves at 0 (``fuel_cost`` from the fuels block, the non-fuel O&M adder in
    ``maintenance_cost``); the run uses the derived value. The Studio shows
    and saves the file's, so a saved project keeps following the fuels block.
    """
    file_values = getattr(unit, "_file_values", None) or {}
    return file_values[field] if field in file_values else getattr(unit, field, None)


def canonical_unit_type(value):
    """Map a unit type label to its English literal ("Renewable",
    "Non-renewable", "Storage", "Electrolyzer"); unknown values are
    returned unchanged."""
    if isinstance(value, str):
        return _UNIT_TYPE_ALIASES.get(value.strip().lower(), value)
    return value


# Fuels of variable renewables (spaces, '_' and '-' removed, lower case);
# water / hydro only without a reservoir. Same sets as the Julia model
# (``VARIABLE_RENEWABLE_FUELS`` / ``HYDRO_FUELS`` in types.jl).
VARIABLE_RENEWABLE_FUELS = frozenset({
    "sun", "solar", "pv", "solarpv", "photovoltaic",
    "wind", "windonshore", "windoffshore", "onshorewind", "offshorewind",
    "otec", "wave", "tidal", "none", "",
})
HYDRO_FUELS = frozenset({"water", "hydro", "runofriver"})


def _fuel_key(fuel) -> str:
    """A fuel as the sets above spell it: lower case, without spaces,
    ``_`` or ``-``."""
    return "".join(str(fuel or "").lower().split()).replace("_", "").replace("-", "")


def is_variable_renewable(unit_type, fuel, reservoir_capacity: float = 0.0) -> bool:
    """Whether a unit is a variable renewable at a node: type ``Renewable``
    and a fuel-less resource whose output follows its availability profile
    (sun, wind, ocean, no fuel, or water / hydro without a reservoir there).

    A variable renewable is not committed in unit commitment (no on/off
    status or start-ups), holds no reserve and is what curtailment
    measures; every other unit (biomass, geothermal, reservoir hydro,
    thermal) is dispatchable. Mirrors ``is_variable_renewable`` in the
    Julia model.
    """
    if canonical_unit_type(unit_type) != "Renewable":
        return False
    key = _fuel_key(fuel)
    if key in VARIABLE_RENEWABLE_FUELS:
        return True
    return key in HYDRO_FUELS and not (reservoir_capacity or 0.0) > 0


def default_reservable(unit_type, fuel) -> bool:
    """What a new generator declares in ``reservable``: every unit holds
    reserve except a renewable with nothing to dispatch (sun, wind, ocean,
    no fuel). Hydro is declared reservable: the model gives it reserve at
    the nodes where it has a reservoir (:func:`is_variable_renewable`).
    """
    return not (canonical_unit_type(unit_type) == "Renewable"
                and _fuel_key(fuel) in VARIABLE_RENEWABLE_FUELS)


def is_committed_unit(unit_type, fuel, reservoir_capacity=None) -> bool:
    """Whether a generator is committed in unit commitment at any node
    (on/off status, start-ups, minimum stable output, minimum up and down
    times): it is not a variable renewable at one of them at least
    (``reservoir_capacity`` per node, or none) and it is not hydro.
    Reservoir hydro is dispatchable and holds reserve, with no on/off
    decision, as in GenX and PyPSA-Eur. Mirrors ``is_committed`` in the
    Julia model."""
    if _fuel_key(fuel) in HYDRO_FUELS:
        return False
    res = list(reservoir_capacity or []) or [0.0]
    return any(not is_variable_renewable(unit_type, fuel, r) for r in res)


def unit_ages(unit, start_year: int) -> list[int]:
    """Age (years) of an existing generator or battery at each node in
    *start_year*, the first year of a run: ``start_year - in_service_year``
    where the unit gives the year, negative before it enters service; its
    ``initial_age`` elsewhere."""
    ages = [int(a) for a in unit.initial_age]
    years = list(unit.in_service_year or [])
    if not any(years):
        return ages
    n = max(len(ages), len(years), len(unit.rated_power))
    ages += ages[-1:] * (n - len(ages))
    years += years[-1:] * (n - len(years))
    return [int(start_year) - int(y) if y else a for a, y in zip(ages, years)]


def _check_in_service_year(unit):
    """Validator shared by generators and batteries."""
    if any(y < 0 for y in unit.in_service_year):
        raise ValueError("in_service_year must be a calendar year, or 0 where it is not given")
    if any(a < 0 for a in unit.initial_age) and not any(unit.in_service_year):
        raise ValueError("initial_age cannot be negative; for a unit that enters service "
                         "after the start, give its year in in_service_year")
    return unit


class GeneratorConfig(BaseModel):
    """Generator unit configuration."""

    model_config = ConfigDict(populate_by_name=True)

    # Set by load_config: the file's value of each field it derived
    # (``fuel_cost`` from the fuels block, the non-fuel O&M adder in
    # ``maintenance_cost``), see :func:`file_value`
    _file_values: dict[str, list[float]] = PrivateAttr(default_factory=dict)

    name: str
    type: Literal["Renewable", "Non-renewable", "Storage", "Electrolyzer"]
    fuel: str
    technology: Optional[str] = None
    reservable: bool = True
    life_extension: Optional[bool] = Field(
        default=None,
        description="Whether the master may keep the unit in service past its life_time, "
        "at invest_cost × life_extension_cost_factor per MW per year. False = it retires "
        "at its life_time; not set = the system's life_extension")

    @field_validator("type", mode="before")
    @classmethod
    def _normalize_type(cls, v):
        return canonical_unit_type(v)

    @field_validator("num_units")
    @classmethod
    def _check_num_units(cls, v):
        if any(n < 1 for n in v):
            raise ValueError("num_units must be at least 1 at every node")
        return v

    _in_service = model_validator(mode="after")(_check_in_service_year)

    # Per-node arrays (length = num_nodes)
    life_time: list[int] = Field(description="Lifetime per node (years)")
    initial_age: list[int] = Field(description="Age in the first year per node (years)")
    in_service_year: list[int] = Field(
        default_factory=list,
        description="Calendar year the unit enters (or entered) service per node, on 1 January; "
        "0 or not given = initial_age holds. Before that year the unit does not exist; from it, "
        "its age counts from the year and initial_age is not read. Its investment is not charged")
    degradation_rate: list[float] = Field(description="Degradation rate per node (fraction per year, 0.005 = 0.5 %/yr)")
    decommissioning_cost: list[float] = Field(description="Decommissioning cost per node ($/MW)")
    rated_power: list[float] = Field(description="Installed capacity per node (MW)")
    num_units: list[int] = Field(
        default_factory=lambda: [1],
        description="Identical units the capacity at each node is made of (≥ 1). "
        "Unit commitment commits a whole number of them (each rated_power / num_units "
        "MW, with its own minimum output, start-ups and min up/down times); "
        "1 = the node's capacity is one unit")
    min_power: list[float] = Field(description="Minimum output fraction per node (of each unit's rating in unit commitment)")
    min_up: list[int] = Field(description="Minimum up time per node (hours)")
    min_down: list[int] = Field(description="Minimum down time per node (hours)")
    ramp_up: list[float] = Field(description="Ramp up limit per node (fraction of capacity per hour, scaled to the time step; 0 = no limit)")
    ramp_down: list[float] = Field(description="Ramp down limit per node (fraction of capacity per hour, scaled to the time step; 0 = no limit)")
    eff_at_rated: list[float] = Field(description="Efficiency at rated power per node")
    eff_at_min: list[float] = Field(description="Efficiency at minimum power per node")
    inertia: list[float] = Field(description="Inertia constant H per node (s)")
    droop: list[float] = Field(default_factory=lambda: [0.05], description="Governor droop characteristic per node (pu), e.g. 0.05 = 5%")
    governor_time_const: list[float] = Field(default_factory=lambda: [5.0], description="Governor time constant per node (seconds)")
    start_up_cost: list[float] = Field(description="Startup cost per node ($ per start of the node's whole capacity; one of num_units units costs start_up_cost / num_units)")
    fuel_cost: list[float] = Field(description="Fuel cost per node ($/MWh)")
    fuel_cost_curve: Optional[list[CostCurveConfig]] = Field(
        default=None,
        description="Per-node bidding/offer curve for fuel cost. Overrides flat fuel_cost when present.",
    )
    fixed_cost: list[float] = Field(description="Fixed O&M per node ($/MW of power in service per year, charged whether or not the unit runs)")
    maintenance_cost: list[float] = Field(description="Maintenance cost per node ($/MWh)")
    invest_cost: list[float] = Field(default_factory=lambda: [0.0], description="Investment cost per node ($/MW): prices life extension (× life_extension_cost_factor); 0 = taken from the technology with the same fuel and type")

    # Electrical properties
    frequency_hz: float = Field(default=50.0, gt=0, description="Operating frequency (Hz)")
    current_type: Literal["AC", "DC", "AC_DC"] = Field(default="AC", description="Current type")

    # Reactive power limits for ACOPF (optional, per node)
    # If empty, estimated from power_factor: Q_max = P_rated × tan(acos(pf))
    q_max_mvar: list[float] = Field(default_factory=list, description="Max reactive power per node (MVAr)")
    q_min_mvar: list[float] = Field(default_factory=list, description="Min reactive power per node (MVAr)")
    power_factor: float = Field(default=0.85, gt=0, le=1, description="Power factor for Q limit estimation when q_max/q_min not specified")

    # Availability profile (file path or null for default 1.0)
    availability_file: Optional[str] = Field(None, alias="Availability")

    # Physical bus anchoring. `bus_index` is a single global bus index
    # (legacy / single-bus units). `bus_id_per_node` maps node_idx → the
    # physical bus_id where this unit's capacity at that node connects —
    # required for multi-node fleets (each per-node piece sits at its own
    # real bus). When present it is authoritative; the operational DC-OPF
    # injects each node's capacity at its true physical bus (no node
    # aggregation / placement heuristics).
    bus_index: Optional[int] = Field(None, description="Global 0-based bus index (single-bus units)")
    bus_id_per_node: Optional[dict[int, str]] = Field(
        None, description="node_idx → physical bus_id for this unit's per-node capacity")

    # Reservoir hydroelectric (optional — empty lists = no reservoir)
    reservoir_capacity: list[float] = Field(default_factory=list, description="Reservoir capacity per node (MWh)")
    reservoir_initial_level: list[float] = Field(
        default_factory=list,
        description="Level fraction (0-1) at the start of each dispatched year")
    reservoir_min_level: list[float] = Field(default_factory=list, description="Min level fraction (0-1)")
    reservoir_max_level: list[float] = Field(default_factory=list, description="Max level fraction (0-1)")
    reservoir_inflow_file: Optional[str] = Field(None, description="Inflow time series file (MW-eq)")
    reservoir_turbine_efficiency: list[float] = Field(default_factory=list, description="Turbine efficiency (0-1)")
    reservoir_evaporation_rate: list[float] = Field(default_factory=list, description="Evaporation rate per hour (fraction of the level)")
    reservoir_pump_capacity: list[float] = Field(default_factory=list, description="Pump capacity per node (MW)")
    reservoir_pump_efficiency: list[float] = Field(default_factory=list, description="Pump efficiency (0-1)")
    reservoir_spillage_allowed: bool = Field(True, description="Allow reservoir spillage")
    reservoir_invest_cost: list[float] = Field(default_factory=list, description="Reservoir invest cost ($/MWh)")
    reservoir_invest_max: list[float] = Field(default_factory=list, description="Max reservoir expansion (MWh)")
    reservoir_lead_time: int = Field(
        default=0, ge=0,
        description="Years of construction before a reservoir expansion enters service, "
        "as lead_time of technologies")
    reservoir_min_release: list[float] = Field(
        default_factory=list,
        description="Mandatory minimum reservoir release per node (MW-eq) — "
        "ecological / minimum environmental flow. 0 = none.")

    cascade_downstream: str = Field(
        default="",
        description="Name of the downstream reservoir generator this unit "
        "discharges into (hydraulic cascade). Empty = terminal reservoir.")
    cascade_delay_hours: int = Field(
        default=0,
        ge=0,
        description="Water travel time (hours) before this unit's release "
        "reaches its cascade_downstream reservoir, rounded to whole time steps.")

    reservoir_head_min_factor: list[float] = Field(
        default_factory=list,
        description="Per-node turbine power-availability factor at the minimum "
        "reservoir level (0-1]. 1.0 = no head effect; below 1.0 the available "
        "power scales linearly with the fill level (head dependence).")

    risk_coefficient: list[float] = Field(
        default_factory=lambda: [1.0],
        description="Per-node share of the year the unit is expected in service despite "
        "natural hazards (0-1), from hazard exposure and component fragility. It multiplies "
        "its availability in every hour, in the plan and in the dispatch. "
        "1.0 = no risk; 0.82 = 18% less power.",
    )


class BatteryConfig(BaseModel):
    """Battery/storage unit configuration."""

    model_config = ConfigDict(populate_by_name=True)

    name: str
    type: Literal["Storage"] = "Storage"
    fuel: str = "None"
    technology: Optional[str] = Field(
        default=None,
        description="Battery technology (key or name) whose invest_cost_power prices life "
        "extension where invest_cost is 0 (no match: the system's first battery technology)")
    reservable: bool = Field(default=True, description="Headroom counts towards reserves")
    inter_period_linking: bool = Field(
        default=True,
        description="With master_problem.use_tsam and tsam_inter_period_linking: carry the "
        "battery's level through every day of the year (true), or close each "
        "TSAM period on itself (false), which makes a smaller, faster master")
    life_extension: Optional[bool] = Field(
        default=None,
        description="Whether the master may keep the battery in service past its life_time, "
        "at invest_cost_power × life_extension_cost_factor per MW per year. False = it "
        "retires at its life_time; not set = the system's life_extension")
    spillage: bool = True
    min_duration_hours: Optional[int] = None
    max_duration_hours: Optional[int] = None

    _in_service = model_validator(mode="after")(_check_in_service_year)

    # Per-node arrays
    life_time: list[int]
    initial_age: list[int] = Field(description="Age in the first year per node (years)")
    in_service_year: list[int] = Field(
        default_factory=list,
        description="Calendar year the battery enters (or entered) service per node, on 1 "
        "January; 0 or not given = initial_age holds. Before that year the battery does not "
        "exist; from it, its age counts from the year and initial_age is not read. Its "
        "investment is not charged")
    degradation_rate: list[float]
    decommissioning_cost: list[float]
    rated_power: list[float] = Field(description="Power rating per node (MW)")
    ramp_up: list[float] = Field(
        default_factory=lambda: [0.0],
        description="Ramp up limit per node: how fast charge or discharge power may rise "
        "(fraction of MaxChargePower / MaxDischargePower per hour, scaled to the time step; "
        "0 = no limit)")
    ramp_down: list[float] = Field(
        default_factory=lambda: [0.0],
        description="Ramp down limit per node: how fast charge or discharge power may fall "
        "(fraction of MaxChargePower / MaxDischargePower per hour, scaled to the time step; "
        "0 = no limit)")
    inertia: list[float]
    fixed_cost: list[float] = Field(
        default_factory=lambda: [0.0],
        description="Fixed O&M per node ($/MW of MaxDischargePower per year)")
    maintenance_cost: list[float]
    throughput_degradation_cost: Optional[list[float]] = Field(
        default=None,
        description="Cycling wear cost per MWh discharged, per node ($/MWh). None = 0"
    )
    discharge_cost_curve: Optional[list[CostCurveConfig]] = Field(
        default=None,
        description="Per-node discharge cost curve. Overrides flat throughput_degradation_cost when present.",
    )
    invest_cost: list[float] = Field(default_factory=lambda: [0.0], description="Power investment cost ($/MW): prices life extension; 0 = taken from the battery technology")
    invest_max_power: list[float] = Field(default_factory=lambda: [0.0], description="Power (MW) per node; > 0 places the battery at the node in the master's representative days even without existing power there. New storage is built from battery_technologies")

    # Storage-specific parameters
    efficiency_charge: list[float]
    efficiency_discharge: list[float]
    soc_initial: list[float] = Field(description="SOC fraction per node at the start of each dispatched year")
    max_DoD: list[float] = Field(description="Max depth of discharge per node")
    capacity: list[float] = Field(description="Energy capacity per node (MWh)")
    MaxChargePower: list[float] = Field(description="Max charge power per node (MW)")
    MaxDischargePower: list[float] = Field(description="Max discharge power per node (MW)")

    # Electrical properties
    current_type: Literal["AC", "DC"] = Field(default="DC", description="Current type")

    availability_file: Optional[str] = Field(
        None, alias="Availability",
        description="Availability profile: hourly factor (0-1) on the charge and discharge power")

    # Physical bus anchoring (see GeneratorConfig for semantics).
    bus_index: Optional[int] = Field(None, description="Global 0-based bus index (single-bus units)")
    bus_id_per_node: Optional[dict[int, str]] = Field(
        None, description="node_idx → physical bus_id for this unit's per-node capacity")

    risk_coefficient: list[float] = Field(
        default_factory=lambda: [1.0],
        description="Per-node share of the year the unit is expected in service despite "
        "natural hazards (0-1), from hazard exposure and component fragility. It multiplies "
        "its availability in every hour, in the plan and in the dispatch. "
        "1.0 = no risk; 0.82 = 18% less power.",
    )


class TechnologyConfig(BaseModel):
    """Candidate technology for new generation investment.

    Technologies define what CAN be built (investment candidates).
    Unlike generators (existing physical units), technologies represent
    the option to build new capacity of a given type.
    """

    model_config = ConfigDict(populate_by_name=True)

    # Set by load_config: the file's ``fuel_cost`` when it was derived from
    # the fuels block, see :func:`file_value`
    _file_values: dict[str, list[float]] = PrivateAttr(default_factory=dict)

    name: str
    type: Literal["Renewable", "Non-renewable"]
    fuel: str

    @model_validator(mode="before")
    @classmethod
    def _reservable_by_class(cls, data):
        """Not given, ``reservable`` is what the model gives the units built
        of it: no reserve to a variable renewable (a technology has no
        reservoir, so hydro is one)."""
        if isinstance(data, dict) and "reservable" not in data:
            variable = is_variable_renewable(data.get("type"), data.get("fuel"))
            data = {**data, "reservable": not variable}
        return data

    @field_validator("type", mode="before")
    @classmethod
    def _normalize_type(cls, v):
        return canonical_unit_type(v)

    @field_validator("unit_size")
    @classmethod
    def _check_unit_size(cls, v):
        if any(s < 0 for s in v):
            raise ValueError("unit_size cannot be negative")
        return v

    @field_validator("invest_max_power")
    @classmethod
    def _check_invest_max(cls, v):
        if any(x < 0 for x in v):
            raise ValueError("invest_max_power cannot be negative (0 = no build at the node)")
        return v

    invest_cost: list[float] = Field(description="Investment cost per node ($/MW)")
    invest_max_power: list[float] = Field(description="Max capacity built and in service per node (MW)")
    availability_file: Optional[str] = Field(None, alias="Availability")
    eff_at_rated: list[float] = Field(description="Efficiency at rated power per node")
    degradation_rate: list[float] = Field(description="Degradation rate per node (fraction per year, 0.005 = 0.5 %/yr)")
    lifetime: int = Field(description="Economic lifetime (years)")
    lead_time: int = Field(
        default=0, ge=0,
        description="Years of construction before what the master builds enters service: "
        "it cannot enter before the run's first year + lead_time, its cost is spent in "
        "equal parts over the years before (max_annual_investment) and pays interest at "
        "the discount rate until it enters. 0 = in service in the year it is decided")
    min_output: list[float] = Field(default_factory=lambda: [0.0], description="Min output fraction per node")
    ramp_up: list[float] = Field(default_factory=lambda: [1.0], description="Ramp up limit per node (fraction of capacity per hour, scaled to the time step; 0 = no limit)")
    ramp_down: list[float] = Field(default_factory=lambda: [1.0], description="Ramp down limit per node (fraction of capacity per hour, scaled to the time step; 0 = no limit)")
    fuel_cost: list[float] = Field(default_factory=lambda: [0.0], description=(
        "Fuel cost per node ($/MWh). If all zero and fuel is in fuels, the loader "
        "computes price_base / energy_content / eff_at_rated"))
    fuel_cost_curve: Optional[list[CostCurveConfig]] = Field(
        default=None,
        description="Per-node bidding/offer curve for fuel cost. Overrides flat fuel_cost when present.",
    )
    fixed_cost: list[float] = Field(default_factory=lambda: [0.0], description="Fixed O&M per node ($/MW of power built and in service per year)")
    maintenance_cost: list[float] = Field(default_factory=lambda: [0.0], description="Maintenance cost per node ($/MWh)")
    inertia: list[float] = Field(default_factory=lambda: [0.0], description="Inertia constant H per node (s)")
    droop: list[float] = Field(default_factory=lambda: [0.05], description="Governor droop characteristic per node (pu), e.g. 0.05 = 5%")
    governor_time_const: list[float] = Field(default_factory=lambda: [5.0], description="Governor time constant per node (seconds)")
    start_up_cost: list[float] = Field(default_factory=lambda: [0.0], description="Startup cost per node ($ per start of a built plant; one of its units costs start_up_cost / number of units)")
    unit_size: list[float] = Field(
        default_factory=lambda: [0.0],
        description="Size of one unit per node (MW). The capacity the master builds at a "
        "bus reaches unit commitment as ceil(capacity / unit_size) identical units; "
        "0 = one unit")
    eff_at_min: list[float] = Field(default_factory=lambda: [0.0], description="Efficiency at min power per node")
    min_up: list[int] = Field(default_factory=lambda: [0], description="Min up time per node (hours)")
    min_down: list[int] = Field(default_factory=lambda: [0], description="Min down time per node (hours)")
    frequency_hz: float = Field(default=50.0, gt=0, description="Operating frequency (Hz)")
    current_type: Literal["AC", "DC", "AC_DC"] = Field(default="AC", description="Current type")
    reservable: bool = Field(
        default=True,
        description="The units it builds hold reserve with their headroom. Not given: "
        "false for a variable renewable (sun, wind, ocean, water), true for the others")
    decommissioning_cost: list[float] = Field(default_factory=lambda: [0.0], description="Decommissioning cost ($/MW)")
    risk_coefficient: list[float] = Field(
        default_factory=lambda: [1.0],
        description="Per-node share of the year what is built is expected in service despite "
        "natural hazards (0-1), from the node's hazard intensity and component fragility via "
        "the Risk Workbench. It multiplies its availability in every hour, in the plan and in "
        "the dispatch.",
    )
    color: Optional[str] = Field(default=None, description="Display color hex code (e.g. '#FF0000') for results visualization")


class BatteryTechnologyConfig(BaseModel):
    """Candidate technology for new battery/storage investment."""

    name: str
    invest_cost_power: list[float] = Field(description="Power investment cost per node ($/MW)")
    invest_cost_energy: list[float] = Field(description="Energy investment cost per node ($/MWh)")
    invest_max_power: list[float] = Field(description="Max power built and in service per node (MW)")
    invest_max_capacity: list[float] = Field(description="Max energy built and in service per node (MWh)")

    @field_validator("invest_max_power", "invest_max_capacity")
    @classmethod
    def _check_invest_max(cls, v, info):
        if any(x < 0 for x in v):
            raise ValueError(f"{info.field_name} cannot be negative (0 = no build at the node)")
        return v

    min_duration_hours: float = Field(default=1.0, ge=0, description="Min energy-to-power ratio (hours)")
    max_duration_hours: float = Field(default=24.0, ge=0, description="Max energy-to-power ratio (hours)")
    efficiency_charge: list[float] = Field(description="Charge efficiency per node (0-1)")
    efficiency_discharge: list[float] = Field(description="Discharge efficiency per node (0-1)")
    degradation_rate: list[float] = Field(description="Degradation rate per node (fraction per year, 0.005 = 0.5 %/yr)")
    lifetime: int = Field(description="Economic lifetime (years)")
    lead_time: int = Field(
        default=0, ge=0,
        description="Years of construction before what the master builds enters service: "
        "it cannot enter before the run's first year + lead_time, its cost is spent in "
        "equal parts over the years before (max_annual_investment) and pays interest at "
        "the discount rate until it enters. 0 = in service in the year it is decided")
    soc_initial: list[float] = Field(default_factory=lambda: [0.5], description="SOC fraction per node at the start of each dispatched year")
    max_DoD: list[float] = Field(default_factory=lambda: [0.9], description="Max depth of discharge per node")
    maintenance_cost: list[float] = Field(default_factory=lambda: [0.0], description="Maintenance cost per node ($/MWh)")
    inertia: list[float] = Field(default_factory=lambda: [0.0], description="Inertia constant per node (s)")
    throughput_degradation_cost: list[float] = Field(
        default_factory=lambda: [1.0],
        description="Cycling wear cost ($/MWh discharged)"
    )
    spillage: bool = True
    current_type: Literal["AC", "DC"] = Field(default="DC", description="Current type")
    decommissioning_cost: list[float] = Field(default_factory=lambda: [0.0], description="Decommissioning cost ($/MW)")
    risk_coefficient: list[float] = Field(
        default_factory=lambda: [1.0],
        description="Per-node share of the year what is built is expected in service despite "
        "natural hazards (0-1). It multiplies its availability in every hour, in the plan and "
        "in the dispatch.",
    )
    # Operating fields of the batteries it builds (as in BatteryConfig)
    ramp_up: list[float] = Field(
        default_factory=lambda: [0.0],
        description="Ramp up limit per node: how fast charge or discharge power may rise "
        "(fraction of the power built per hour, scaled to the time step; 0 = no limit)")
    ramp_down: list[float] = Field(
        default_factory=lambda: [0.0],
        description="Ramp down limit per node: how fast charge or discharge power may fall "
        "(fraction of the power built per hour, scaled to the time step; 0 = no limit)")
    fixed_cost: list[float] = Field(
        default_factory=lambda: [0.0],
        description="Fixed O&M per node ($/MW of power built per year)")
    reservable: bool = Field(default=True, description="Headroom counts towards reserves")
    inter_period_linking: bool = Field(
        default=True,
        description="With master_problem.use_tsam and tsam_inter_period_linking: carry the "
        "level of what it builds through every day of the year (true), or close each "
        "TSAM period on itself (false), which makes a smaller, faster master")
    availability_file: Optional[str] = Field(
        None, alias="Availability",
        description="Availability profile: hourly factor (0-1) on the charge and discharge power")
    color: Optional[str] = Field(default=None, description="Display color hex code (e.g. '#FF0000') for results visualization")

    model_config = ConfigDict(populate_by_name=True)


class ElectrolyzerConfig(BaseModel):
    """Electrolyzer configuration for hydrogen production."""

    name: str
    type: Literal["Electrolyzer"] = "Electrolyzer"
    fuel: str = "Hydrogen"

    life_time: list[int]
    rated_power: list[float]
    ramp_up: list[float]
    ramp_down: list[float]
    eff_at_rated: list[float]
    eff_at_min: list[float]
    energy_per_kg_h2: float = Field(default=50.0, description="kWh/kg H2")
    fixed_cost: list[float] = Field(
        description="Fixed O&M per node ($/MW of rated power per year)")
    variable_cost: list[float]
    water_cost: float = Field(default=0.001, description="$/kg H2")
    invest_cost: list[float]
    invest_max_power: list[float]
    lead_time: int = Field(
        default=0, ge=0,
        description="Years of construction before what the master builds enters service, "
        "as lead_time of technologies")


# =============================================================================
# PRIMARY ENERGY CONFIGURATION
# =============================================================================


class PrimaryEnergySourceConfig(BaseModel):
    """Primary energy source (fuel) supply configuration."""

    name: str
    unit: str
    max_availability: list[float] = Field(description="Max availability per node (unit/year)")
    import_cost: list[float] = Field(description="Import cost per node ($/unit)")
    storage_capacity: list[float] = Field(description="Storage capacity per node (units)")
    initial_storage_level: list[float] = Field(description="Storage fraction per node at the start of the run, and the level each dispatch window brings the tank back to")
    min_storage_level: float = Field(default=0.1, ge=0, le=1)
    transport_transit_days_per_100km: float = Field(
        default=0.0, ge=0,
        description="Source->tank replenishment lead time, in days per 100 km "
        "of route distance. 0 = instantaneous transport.")
    disruption_start_hour: int = Field(
        default=0, ge=0,
        description="Supply-disruption window start, absolute horizon hour "
        "(hour 0 = Jan 1 of base_year, 8760 h per year), inclusive.")
    disruption_end_hour: int = Field(
        default=0, ge=0,
        description="Supply-disruption window end, absolute horizon hour "
        "(exclusive). "
        "end <= start disables the disruption.")
    disruption_availability: float = Field(
        default=1.0, ge=0, le=1,
        description="Availability fraction during the disruption window "
        "(0 = full cut, 1 = none).")


class ConversionTechnologyConfig(BaseModel):
    """Fuel-to-electricity conversion technology mapping."""

    fuel: str
    efficiency: Optional[float] = None
    units: dict[str, float] = Field(description="Unit key -> fraction mapping")


class FuelInfrastructureConfig(BaseModel):
    """Fuel infrastructure investment parameters.

    Each facility or route gives, for itself or per fuel in ``fuel_params``,
    ``investment_cost``, the most the master may add (``invest_max_capacity``,
    or ``expansion_limit`` times its capacity), ``lifetime`` and ``lead_time``
    (years of construction before an expansion enters service, 0 by default).
    With neither a cost nor a limit it is not expanded.
    """

    transport_pipelines: dict[str, dict[str, Any]] = {}
    storage_facilities: dict[str, dict[str, Any]] = {}

    @field_validator("transport_pipelines", "storage_facilities")
    @classmethod
    def _lead_time_in_whole_years(cls, v):
        for key, item in v.items():
            for params in (item, *(item.get("fuel_params") or {}).values()):
                lead = params.get("lead_time", 0) if isinstance(params, dict) else 0
                if type(lead) not in (int, float) or lead < 0 or lead != int(lead):
                    raise ValueError(f"{key}: lead_time must be a whole number of years >= 0, "
                                     f"got {lead!r}")
        return v


# =============================================================================
# DEMAND CONFIGURATION
# =============================================================================


class DemandSectorConfig(BaseModel):
    """Electric demand sector configuration."""

    is_flexible: bool = False
    flexibility_ratio: float = Field(default=0.0, ge=0, le=1)
    criticality: Literal["critical", "high", "medium", "low"] = "medium"
    delay_tolerance: int = Field(default=0, ge=0, description="Max delay hours")


class NonElectricDemandConfig(BaseModel):
    """Non-electric fuel demand configuration."""

    fuel: str
    unit: str
    demand: list[int] = Field(description="Annual demand per node (units)")


# =============================================================================
# EV AND ROOFTOP SOLAR CONFIGURATION
# =============================================================================


class EVCategoryConfig(BaseModel):
    """Electric vehicle category configuration."""

    battery_capacity: float = Field(description="kWh")
    charging_power: float = Field(description="kW per vehicle")
    v2g_power: float = Field(description="kW per vehicle for V2G")
    v2g_participation: float = Field(ge=0, le=1)
    efficiency_charge: float = Field(ge=0, le=1)
    efficiency_discharge: float = Field(ge=0, le=1)
    min_soc: float = Field(ge=0, le=1)
    max_adoption: float = Field(default=35.0)
    growth_rate: float = Field(default=0.14)
    mid_point_fraction: float = Field(default=0.5, ge=0, le=1)
    daily_energy_kwh: Optional[float] = Field(
        default=None,
        description="Real daily charging energy per vehicle (kWh/day). The "
        "availability pattern is normalized so its daily integral equals this "
        "value, preventing the pattern from being read as continuous power "
        "draw. If None, defaults to battery_capacity × 0.12 (~12% daily "
        "depth-of-discharge).",
    )


class RooftopSolarConfig(BaseModel):
    """Rooftop solar simulation configuration.

    The runner passes adoption_scenario, weather_variability,
    simulation_seed, performance_ratio, systems_per_node, avg_system_size,
    initial_adoption, max_adoption and adoption_rates to rooftex (unset or
    empty: rooftex defaults), and uses base_year, target_year and
    degradation_rate for the yearly capacity. max_adoption and
    adoption_rates are keyed by adoption scenario ("low", "medium",
    "high"). The cost fields are kept for the GUI and the standalone
    rooftex workflow: rooftop solar is behind the meter, with no investment
    decision in the model to price.
    """

    adoption_scenario: Literal["low", "medium", "high"] = "medium"
    weather_variability: Literal["low", "normal", "high"] = "normal"
    simulation_seed: int = 42
    # Per-node lists; a None entry takes rooftex's default at that node (a
    # merged multi-system run sets it at the nodes of a system that leaves
    # the list unset).
    systems_per_node: Optional[list[Optional[int]]] = None
    avg_system_size: Optional[list[Optional[float]]] = Field(default=None, description="kW per system")
    performance_ratio: float = Field(default=0.75, ge=0, le=1)
    degradation_rate: float = Field(default=0.005, ge=0)
    base_year: int = 2025
    target_year: int = 2050
    initial_adoption: Optional[list[Optional[float]]] = None
    max_adoption: Optional[dict[str, float]] = None
    adoption_rates: Optional[dict[str, float]] = None


# =============================================================================
# STOCHASTIC SCENARIO CONFIGURATION
# =============================================================================


class ScenarioMultipliers(BaseModel):
    """Cost and demand multipliers for stochastic scenarios.

    Every field scales a term of the stochastic master problem (see
    ``scenario_master_input`` and ``build_investment_cost_expression`` in
    ``master_problem.jl``). Keys in :data:`SCENARIO_MULTIPLIER_ALIASES` are
    translated to these fields; any other key is dropped with a warning.
    """

    invest_cost_renewables: float = 1.0
    invest_cost_storage: float = 1.0
    invest_cost_conventional: float = 1.0
    invest_cost_transmission: float = 1.0
    fuel_cost: float = 1.0
    maintenance_cost: float = 1.0
    discount_rate: float = 1.0
    demand_growth: float = 1.0
    fuel_price_growth: float = 1.0
    carbon_price: float = 1.0
    # Fixed O&M ($/MW/year) of generators, candidate technologies, batteries
    # and battery technologies
    gen_fixed_cost: float = 1.0
    # Decommissioning of existing generators / batteries
    gen_decommissioning_cost: float = 1.0
    bat_decommissioning_cost: float = 1.0
    # Battery technology investment, on top of invest_cost_storage
    bat_invest_cost_power: float = 1.0
    bat_invest_cost_capacity: float = 1.0
    # Penalties of the scenario's operation
    penalty_loss_of_load: float = 1.0
    penalty_loss_of_reserve: float = 1.0
    penalty_curtailment: float = 1.0
    penalty_fre_penetration: float = 1.0
    # --- Start-ups, battery maintenance, MW·km flows, converters, CO2 budget ---
    # Start-up cost of generators (LP start-ups of the master; only when the
    # dispatch commits units, master_problem.use_uc_in_dispatch)
    gen_start_up_cost: float = 1.0
    # Maintenance of batteries and battery technologies, × maintenance_cost
    bat_maintenance_cost: float = 1.0
    # Flow cost of inter-system links (distance × cost_per_mw_km × |flow|)
    transmission_cost_per_mw_km: float = 1.0
    # AC/DC and frequency converters: investment / variable cost
    converter_invest_cost: float = 1.0
    converter_variable_cost: float = 1.0
    # Penalty per tonne over each system's CO2 budget
    penalty_co2_budget_violation: float = 1.0
    # --- end ---
    # ── Fuel chain and electrolyzers of the master's fuel block (#89) ──
    # Per-node fuel import cost
    fuel_import_cost: float = 1.0
    # Fuel shortfall and excess-supply penalty (loss_of_fuel_supply)
    penalty_loss_of_fuel_supply: float = 1.0
    # Fuel storage investment
    fuel_storage_invest_cost: float = 1.0
    # Route transport cost per unit·km and route investment
    fuel_transport_cost: float = 1.0
    # Electrolyzer investment, fixed, variable (per MWh) and water (per kg H2) cost
    electrolyzer_invest_cost: float = 1.0
    electrolyzer_fixed_cost: float = 1.0
    electrolyzer_variable_cost: float = 1.0
    electrolyzer_water_cost: float = 1.0
    # ── end fuel block ──

    @model_validator(mode="before")
    @classmethod
    def _translate_keys(cls, data: Any) -> Any:
        if isinstance(data, dict):
            return normalize_scenario_multipliers(data)
        return data


# Keys the Studio offered before its catalog matched the model, mapped to the
# fields they scale. gen_invest_cost scales both technology classes.
SCENARIO_MULTIPLIER_ALIASES: dict[str, tuple[str, ...]] = {
    "gen_invest_cost": ("invest_cost_renewables", "invest_cost_conventional"),
    "gen_fuel_cost": ("fuel_cost",),
    "fuel_price": ("fuel_cost",),
    "gen_maintenance_cost": ("maintenance_cost",),
    "transmission_invest_cost": ("invest_cost_transmission",),
    "fuel_price_growth_rate": ("fuel_price_growth",),
    "penalty_co2_cost": ("carbon_price",),
}


def normalize_scenario_multipliers(raw: dict[str, Any]) -> dict[str, Any]:
    """Map a scenario's multiplier keys onto :class:`ScenarioMultipliers` fields.

    Aliases are translated; when several keys scale the same field their values
    multiply (``gen_invest_cost: 1.1`` with ``invest_cost_renewables: 0.8``
    gives renewables 0.88 and conventional 1.1). Unknown keys are dropped,
    each with a warning.
    """
    import logging

    log = logging.getLogger(__name__)
    fields = ScenarioMultipliers.model_fields
    out: dict[str, Any] = {}
    sources: dict[str, list[str]] = {}
    for key, value in raw.items():
        if key in fields:
            targets: tuple[str, ...] = (key,)
        elif key in SCENARIO_MULTIPLIER_ALIASES:
            targets = SCENARIO_MULTIPLIER_ALIASES[key]
        else:
            log.warning("Stochastic scenario multiplier '%s' ignored: unknown key", key)
            continue
        for field in targets:
            if field in out:
                out[field] = float(out[field]) * float(value)
            else:
                out[field] = value
            sources.setdefault(field, []).append(key)
    for field, keys in sources.items():
        if len(keys) > 1:
            log.warning("Stochastic scenario multipliers %s all scale '%s'; "
                        "using their product %g", ", ".join(keys), field,
                        float(out[field]))
    return out


_FUEL_BLOCK_MULTIPLIERS: tuple[str, ...] = (
    "fuel_import_cost", "penalty_loss_of_fuel_supply", "fuel_storage_invest_cost",
    "fuel_transport_cost", "electrolyzer_invest_cost", "electrolyzer_fixed_cost",
    "electrolyzer_variable_cost", "electrolyzer_water_cost",
)


def ineffective_scenario_multipliers(config: "ESFEXConfig") -> list[tuple[str, str, str]]:
    """Scenario multipliers set (≠ 1) whose term this configuration lacks.

    Only the first system's ``stochastic_scenarios`` reach the master, and
    only with ``master_problem.stochastic``. A key whose term exists only in
    some configurations has no effect without it: ``gen_start_up_cost``
    without ``master_problem.use_uc_in_dispatch`` (no start-ups in the
    master), the fuel-chain and electrolyzer keys with primary energy off,
    and ``transmission_cost_per_mw_km`` with no line or electrical
    inter-system link carrying a per-MW·km cost. Returns ``(scenario, key,
    reason)`` for each one.
    """
    if config.simulation_mode != "development" or not config.master_problem.stochastic:
        return []
    scenarios = config.primary_system.stochastic_scenarios or []
    if not scenarios:
        return []
    systems = [config.systems[n] for n in config.meta_network.systems if n in config.systems]
    pe_on = config.enable_primary_energy and any(
        s.primary_energy_sources or s.fuel_entry_points for s in systems)
    flow_cost = any(
        link.link_type == "transmission" and any(c > 0 for c in link.cost_per_mw_km)
        for link in config.meta_network.systems_links
    ) or any(
        ln.cost_per_mw_km > 0 and (ln.length_km or 0) > 0
        for s in systems for ln in (s.transmission_lines_geo or [])
    )
    missing: dict[str, str] = {}
    if not config.master_problem.use_uc_in_dispatch:
        missing["gen_start_up_cost"] = (
            "the master models start-ups only with master_problem.use_uc_in_dispatch")
    if not pe_on:
        for key in _FUEL_BLOCK_MULTIPLIERS:
            missing[key] = "primary energy is off (no fuel block in the master)"
    if not flow_cost:
        missing["transmission_cost_per_mw_km"] = (
            "no line or electrical inter-system link has a cost_per_mw_km")
    out = []
    for sc in scenarios:
        for key, reason in missing.items():
            if getattr(sc.multipliers, key, 1.0) != 1.0:
                out.append((sc.name, key, reason))
    return out


def unused_fuel_data(config: "ESFEXConfig") -> list[tuple[str, int, int]]:
    """Fuel data that ``enable_primary_energy: false`` leaves out of the run.

    The fuel model of the dispatch and the fuel block of the master need the
    switch and a system with ``primary_energy_sources`` or
    ``fuel_entry_points``. With the switch off, a system that declares them
    runs without fuel availability, import, storage, transport or
    non-electric demand, and its generators pay their own ``fuel_cost``.
    Returns ``(system, fuel sources, entry points)`` for each such system.
    """
    if config.enable_primary_energy:
        return []
    return [(name, len(config.systems[name].primary_energy_sources),
             len(config.systems[name].fuel_entry_points))
            for name in config.meta_network.systems
            if name in config.systems and (
                config.systems[name].primary_energy_sources
                or config.systems[name].fuel_entry_points)]


class StochasticScenarioConfig(BaseModel):
    """Stochastic programming scenario definition."""

    name: str
    probability: float = Field(ge=0, le=1)
    description: str = ""
    multipliers: ScenarioMultipliers = ScenarioMultipliers()


# =============================================================================
# RISK & RESILIENCE CONFIGURATION
# =============================================================================


class ClimateScenarioConfig(BaseModel):
    """Climate projection scenario (SSP pathway).

    Defines how renewable availability and demand change under a specific
    climate projection.  Each scenario carries a probability weight so that
    the stochastic master problem can optimise across multiple futures.
    """

    name: str
    probability: float = Field(ge=0, le=1)
    ssp_pathway: Literal["SSP1-2.6", "SSP2-4.5", "SSP3-7.0", "SSP5-8.5"] = "SSP2-4.5"
    gcm_model: str = Field(default="", description="GCM model name, e.g. 'ACCESS-CM2'")
    availability_suffix: str = Field(
        default="",
        description="Suffix appended to availability profile filenames "
        "(e.g. '_ssp245' → profile_sun_1_ssp245.csv)",
    )
    demand_scale: dict[int, float] = Field(
        default_factory=dict,
        description="Year → demand multiplier (e.g. {2040: 1.05, 2050: 1.12})",
    )
    temperature_delta: dict[int, float] = Field(
        default_factory=dict,
        description="Year → ΔT from baseline in °C (e.g. {2040: 0.8, 2050: 1.5})",
    )
    ghi_delta_fraction: dict[int, float] = Field(
        default_factory=dict,
        description="Year → fractional change in GHI (e.g. {2050: -0.02} = −2%)",
    )
    wind_speed_delta_fraction: dict[int, float] = Field(
        default_factory=dict,
        description="Year → fractional change in wind speed (e.g. {2050: -0.05} = −5%)",
    )


class HazardScenarioConfig(BaseModel):
    """Discrete disaster scenario of the Risk & Resilience Workbench.

    Each scenario describes a single event (e.g. a 500-year tsunami at
    a specific location) together with the damage it inflicts on system
    components and the time required to restore service. ``probability``
    is the event's annual probability; events of different hazards are
    independent, so the probabilities of a list need not add up to 1.
    """

    name: str
    probability: float = Field(ge=0, le=1, description="Annual occurrence probability")
    hazard_type: str = Field(default="", description="earthquake, cyclone, flood, …")
    affected_nodes: list[int] = Field(default_factory=list)
    damage_fraction: dict[str, float] = Field(
        default_factory=dict,
        description="gen_key or bat_key → fraction of capacity lost (0-1)",
    )
    recovery_hours: float = Field(
        default=1560.0, ge=0,
        description="Hours the damaged capacity stays out of service: the "
        "damaged elements' expected downtime (RISK-17c). Default 1560 h = "
        "65 days, the restoration of a generation facility after complete "
        "damage (Hazus 6.1 Table 8-27)",
    )
    intensity_measure: float = Field(
        default=0.0,
        description="Event intensity (PGA in g, wind in m/s, flood depth in m, …)",
    )
    description: str = ""


DAMAGE_STATES: tuple[str, ...] = ("slight", "moderate", "extensive", "complete")

# Mean days to bring an element back into service after each damage state
# (RISK-17b). Hazus 6.1 Earthquake Model Technical Manual (FEMA 2024),
# Table 8-27: the means of "Electric Substations" for substations and
# transformers, and of "Generation Facilities" for every generating, storage
# or conversion component, the default of a type the table does not list.
SUBSTATION_RESTORATION_DAYS: dict[str, float] = {
    "slight": 1.0, "moderate": 3.0, "extensive": 7.0, "complete": 30.0,
}
GENERATION_RESTORATION_DAYS: dict[str, float] = {
    "slight": 0.5, "moderate": 3.6, "extensive": 22.0, "complete": 65.0,
}
# A transmission line takes the repair of a failed transmission support
# structure, N(72 h, 36 h) in Ouyang & Dueñas-Osorio (2014), Struct. Saf.
# 48:15-24. The tower is either failed or not, so every damage state of a
# line takes it.
TRANSMISSION_LINE_RESTORATION_DAYS: dict[str, float] = {
    state: 3.0 for state in DAMAGE_STATES
}
DEFAULT_RESTORATION_DAYS: dict[str, dict[str, float]] = {
    "substation": SUBSTATION_RESTORATION_DAYS,
    "transformer": SUBSTATION_RESTORATION_DAYS,
    "transmission_line": TRANSMISSION_LINE_RESTORATION_DAYS,
    **{
        component: GENERATION_RESTORATION_DAYS
        for component in (
            "solar_pv", "wind_turbine", "battery", "diesel_gen",
            "gas_turbine", "hydroelectric", "biomass", "otec", "electrolyzer",
        )
    },
}


class RiskConfig(BaseModel):
    """Risk & Resilience Analysis configuration.

    Settings of the Studio's Risk & Resilience Workbench (analysis and
    post-processing). The optimisation does not read this block, ``enabled``
    included; risk reaches it only through the per-element
    ``risk_coefficient``.
    """

    enabled: bool = False

    # ── Risk measure for optimisation ──────────────────────────────────
    risk_measure: Literal["expected", "cvar", "minimax_regret"] = Field(
        default="expected",
        description="Objective risk measure: expected (risk-neutral), "
        "cvar (Conditional Value-at-Risk), or minimax_regret",
    )
    cvar_alpha: float = Field(
        default=0.95, gt=0, lt=1,
        description="CVaR confidence level (0.95 → worst 5% of scenarios)",
    )
    cvar_lambda: float = Field(
        default=0.5, ge=0, le=1,
        description="Risk-aversion weight: 0 = risk-neutral, 1 = pure CVaR",
    )

    # ── Climate scenarios ──────────────────────────────────────────────
    climate_scenarios: list[ClimateScenarioConfig] = Field(default_factory=list)

    # ── Hazard scenarios ───────────────────────────────────────────────
    hazard_scenarios: list[HazardScenarioConfig] = Field(default_factory=list)

    # ── Multi-hazard combination ───────────────────────────────────────
    combination_method: Literal["independent", "copula", "mcda"] = Field(
        default="independent",
        description="Method for combining multi-hazard failure probabilities",
    )

    # ── Restoration after damage ───────────────────────────────────────
    restoration_days: dict[str, dict[str, float]] = Field(
        default_factory=lambda: {
            component: dict(days)
            for component, days in DEFAULT_RESTORATION_DAYS.items()
        },
        description="Component type → damage state → mean days out of "
        "service (RISK-17b). Entries replace the built-in values of that "
        "component and state; a type not listed takes the row of "
        "generation facilities (Hazus 6.1 Table 8-27).",
    )

    @field_validator("restoration_days")
    @classmethod
    def _check_restoration_days(
        cls, value: dict[str, dict[str, float]],
    ) -> dict[str, dict[str, float]]:
        for component, days in value.items():
            for state, d in days.items():
                if state not in DAMAGE_STATES:
                    raise ValueError(
                        f"restoration_days[{component!r}]: unknown damage "
                        f"state {state!r}, expected one of {DAMAGE_STATES}"
                    )
                if d < 0:
                    raise ValueError(
                        f"restoration_days[{component!r}][{state!r}] must "
                        f"be >= 0, got {d}"
                    )
        return value

    # ── Temperature-dependent demand ───────────────────────────────────
    demand_base_temperature: float = Field(
        default=24.0,
        description="Base temperature for HDD/CDD calculation (°C). "
        "Default 24°C is appropriate for tropical SIDS; use 18°C for temperate regions.",
    )
    demand_heating_coefficient: float = Field(
        default=0.5, ge=0,
        description="Heating demand sensitivity (%/°C below base temperature). "
        "Refs: Sailor & Munoz (1997). Typical 0.5 for tropical SIDS.",
    )
    demand_cooling_coefficient: float = Field(
        default=2.5, ge=0,
        description="Cooling demand sensitivity (%/°C above base temperature). "
        "Refs: Lam et al. (2018), IRENA (2019). Typical 2-4 for Caribbean.",
    )

    @model_validator(mode="after")
    def _validate_climate_probabilities(self) -> "RiskConfig":
        """Ensure climate scenario probabilities sum to ~1.0 when present."""
        probs = [s.probability for s in self.climate_scenarios]
        if probs and abs(sum(probs) - 1.0) > 0.01:
            raise ValueError(
                f"Climate scenario probabilities must sum to 1.0, "
                f"got {sum(probs):.4f} from {len(probs)} scenarios"
            )
        return self


# =============================================================================
# SOLVER AND TEMPORAL CONFIGURATION
# =============================================================================


class SolverConfig(BaseModel):
    """Optimization solver configuration."""

    name: Literal[
        # LP / MIP solvers
        "highs", "cbc", "glpk", "gurobi", "cplex", "scip", "xpress",
        # Conic / nonlinear solvers required by the ACOPF formulations
        # (acopf_soc, acopf_qc, acopf_sdp need a conic backend;
        # acopf_polar/acopf_rect need Ipopt).
        "clarabel", "scs", "ipopt",
    ] = "highs"
    threads: int = Field(default=4, ge=1)
    time_limit: int = Field(default=10800, ge=0, description="Seconds (0 = unlimited)")
    gap: float = Field(default=0.01, ge=0, le=1, description="MIP optimality gap")
    verbose: bool = False
    options: dict[str, Any] = Field(
        default_factory=dict,
        description="Solver-specific options (e.g. presolve, lp_method)",
    )


class TemporalConfig(BaseModel):
    """Temporal resolution and simulation settings."""

    resolution_hours: int = Field(default=1, ge=1, description="Hourly resolution")
    rolling_horizon_hours: int = Field(default=48, ge=1)
    overlap_hours: int = Field(
        default=24, ge=0,
        description="Look-ahead hours solved but not kept in each window; must be "
                    "< rolling_horizon_hours. Storage needs >= 24 h to see the next "
                    "daily peak.",
    )
    investment_resolution: int = Field(default=HOURS_STD_YEAR, description="Hours per investment period")
    primary_energy_resolution: int = Field(default=24, description="Hours")
    use_rolling_horizon: bool = True
    mid_term_resolution_hours: int = Field(
        default=24, ge=1,
        description="Time step (hours) of the year's mid-term run, which sets the "
                    "reservoir levels the rolling windows follow, the renewable "
                    "energy each may use of a growth cap of the renewable share "
                    "and the money each may spend of an operating budget. "
                    "24 = daily means; "
                    "1 = hourly, so the run sees the peaks within a day, at a longer "
                    "solve. Taken in whole steps of resolution_hours, never below it.",
    )
    model_clock: str = Field(
        default="auto",
        description="Time base of every hourly series (hour 0 = 1 Jan 00:00 on "
                    "this clock; fixed offset, no daylight saving time): 'auto' "
                    "(standard offset of the zone with most demand, set when the "
                    "series are generated), an IANA zone used at its standard "
                    "offset ('America/Havana'), 'UTC' or 'Etc/GMT+5'.",
    )

    @field_validator("model_clock", mode="before")
    @classmethod
    def _check_model_clock(cls, v):
        from esfex.utils.model_clock import normalize_clock_setting
        return normalize_clock_setting(v)

    @model_validator(mode="after")
    def _check_overlap(self):
        if self.use_rolling_horizon and self.overlap_hours >= self.rolling_horizon_hours:
            if "overlap_hours" in self.model_fields_set:
                raise ValueError(
                    f"overlap_hours ({self.overlap_hours}) must be less than "
                    f"rolling_horizon_hours ({self.rolling_horizon_hours})"
                )
            # Default overlap with a short window: keep half the window as look-ahead.
            self.overlap_hours = self.rolling_horizon_hours // 2
        return self


class NetworkReductionConfig(BaseModel):
    """Internal (algebraic) network reduction for DCOPF performance.

    When enabled, the bus-level transmission topology is reduced in-memory
    before model construction via local transformations (parallel line
    merge, leaf pruning of passive stub buses, series collapse of passive
    degree-2 buses).  The original topology is preserved via a
    :class:`ReductionMap` so LP results (flows, angles, prices) are
    expanded back to every original bus and line after solving.

    All transformations preserve DC power flow *exactly*; they are not
    approximations.  Equipment (generators, batteries, transformers,
    converters) and per-node data are untouched.
    """

    enabled: bool = Field(
        default=False,
        description="Enable internal network reduction (Phase 1 + 2a)",
    )
    kron_deg3: bool = Field(
        default=False,
        description=(
            "Phase 2b: star-mesh (Kron) elimination for degree-3 non-protected "
            "junctions.  Keeps line count unchanged per elimination; may reduce "
            "lines further via subsequent parallel merges.  Skipped for degree ≥ 4 "
            "because the mesh size grows quadratically."
        ),
    )


class N1SecurityConfig(BaseModel):
    """N-1 security criteria configuration."""

    # N-1 is opt-in (enabled=False by default).  When enabled it applies to
    # BOTH development and unit_commitment: in development it should shape a
    # reliable investment plan; in unit_commitment it reports the fixed
    # fleet's security deficit.  The constraint is SOFT (penalised
    # shortfall), so including either mode can never make the LP infeasible.
    enabled: bool = False
    apply_to_modes: list[str] = Field(default=["development", "unit_commitment"])

    # Transmission N-1
    transmission_enabled: bool = True
    transmission_reserve_factor: float = Field(default=0.70, ge=0, le=1)
    critical_line_threshold: float = Field(default=0.0, ge=0)

    # Generation N-1
    generation_enabled: bool = True
    generation_reserve_type: Literal["largest_unit", "percentage"] = "largest_unit"
    generation_reserve_percentage: float = Field(default=0.15, ge=0, le=1)

    # SCOPF (Security-Constrained OPF)
    scopf_enabled: bool = Field(
        default=False,
        description=(
            "Use SCOPF instead of preventive N-1 reserves: post-contingency "
            "flow limits (LODF factors) for every outage of a line or a "
            "transformer, added "
            "where the solution passes them (soft, priced at "
            "loss_of_reserve_static)."
        ),
    )

    # Corrective actions
    corrective_enabled: bool = Field(
        default=False,
        description=(
            "Allow corrective post-contingency actions (battery response, "
            "re-dispatch) instead of purely preventive reserves."
        ),
    )

    # Cost of N-1 security: one extra solve per operational window
    compute_security_cost: bool = Field(
        default=False,
        description=(
            "Re-solve each operational window without the N-1 constraints and "
            "store objective(with N-1) - objective(without) as "
            "n1_security_cost. Roughly doubles the solve time. Off: "
            "n1_security_cost stays 0."
        ),
    )

    # N-k depth and analysis options
    contingency_depth: Literal["n1", "n1_1"] = Field(
        default="n1",
        description=(
            "Contingency analysis depth. 'n1' = single element outage, "
            "'n1_1' = sequential double outage (N-1-1)."
        ),
    )
    redistribution_mode: Literal["pro_rata", "droop"] = Field(
        default="pro_rata",
        description=(
            "How generation is redistributed after a contingency. "
            "'pro_rata' distributes proportionally to capacity, "
            "'droop' uses governor droop response characteristics."
        ),
    )
    pi_screening_threshold: float = Field(
        default=0.0,
        ge=0,
        description=(
            "Performance Index threshold for contingency screening. "
            "0 = no screening (analyze all contingencies). Higher values "
            "filter out low-impact contingencies."
        ),
    )
    transformer_contingencies: bool = Field(
        default=False,
        description="Include transformer outages in N-1 contingency analysis.",
    )
    battery_contingencies: bool = Field(
        default=False,
        description=(
            "Include battery/storage outages in N-1 contingency analysis. "
            "Discharging batteries act as generation loss."
        ),
    )


class SporesObjective(str, Enum):
    """Objectives of the alternatives of ``method="spores"``.

    - ``capacity_scores``: SPORES (Lombardi et al. 2020; 2023, as Calliope
      0.7 runs it): ``num_alternatives`` alternatives, each minimising every
      build weighted by a score computed from the plans before it
      (``scoring_algorithm``).
    - ``min_total_build``: one alternative with the fewest MW built.
    - ``hsj_diversity``: one Hop-Skip-Jump alternative, the objective the
      ``mga`` method repeats.
    """

    CAPACITY_SCORES     = "capacity_scores"
    MIN_TOTAL_BUILD     = "min_total_build"
    HSJ_DIVERSITY       = "hsj_diversity"


class MGAConfig(BaseModel):
    """Configuration for near-optimal alternative generation.

    Two methods share most settings (cost slack ε, threshold) but
    differ in *how* alternatives are produced:

    - ``method="mga"`` (default, what the runner does today): one
      objective family — the classical MGA Hop-Skip-Jump diversity
      penalty — applied ``num_alternatives`` times sequentially.
    - ``method="spores"``: the objectives listed in ``objectives`` (see
      :class:`SporesObjective`), in turn: ``capacity_scores`` gives
      ``num_alternatives`` alternatives, each other entry one.
    """

    enabled: bool = Field(
        default=False,
        description="Enable MGA / SPORES to generate diverse near-optimal alternatives",
    )
    method: Literal["mga", "spores"] = Field(
        default="mga",
        description=(
            "Generation method. 'mga' runs the classical Hop-Skip-Jump "
            "loop num_alternatives times. 'spores' solves the objectives "
            "listed in 'objectives' in turn."
        ),
    )
    objectives: list[SporesObjective] = Field(
        default_factory=list,
        description=(
            "Objectives of method='spores', solved in turn under the cost "
            "slack: capacity_scores gives num_alternatives alternatives, "
            "min_total_build and hsj_diversity one each. Only with "
            "method='spores'."
        ),
    )
    num_alternatives: int = Field(
        default=10,
        ge=1,
        le=100,
        description=(
            "Number of alternatives besides the cost-optimal plan: of the "
            "MGA loop, or of the SPORES scores (objective capacity_scores)."
        ),
    )
    slack_fraction: float = Field(
        default=0.05,
        ge=0.0,
        le=0.5,
        description="Near-optimal slack ε (e.g., 0.05 = allow up to 5% cost increase)",
    )
    investment_threshold: float = Field(
        default=0.1,
        ge=0.0,
        description="MW a plan builds for Hop-Skip-Jump to count the build as used",
    )
    scoring_algorithm: Literal["evolving_average", "relative_deployment"] = Field(
        default="evolving_average",
        description=(
            "Scores of the SPORES objective capacity_scores (Lombardi, "
            "Pickering and Pfenninger 2023, as Calliope 0.7 computes them). "
            "'evolving_average': 1 over the relative change of each build "
            "from the mean of the plans before it (the first alternative "
            "weighs 1000 every build over 0.1 times the largest). "
            "'relative_deployment': each alternative adds to a build's score "
            "the share of its limit the last plan built, over 0.1."
        ),
    )

    @model_validator(mode="after")
    def _check_method_consistency(self) -> "MGAConfig":
        """Surface a clear error when the method and objectives disagree.

        We don't auto-coerce: silently ignoring user-provided fields
        masks intent bugs in YAML configs. With method='spores' we
        require a non-empty objective list; with method='mga' we
        complain if the user populated 'objectives' (probably meant to
        switch method)."""
        if not self.enabled:
            return self
        if self.method == "spores" and not self.objectives:
            raise ValueError(
                "MGAConfig: method='spores' requires a non-empty "
                "'objectives' list. Choose at least one of: "
                + ", ".join(o.value for o in SporesObjective)
            )
        if self.method == "mga" and self.objectives:
            raise ValueError(
                "MGAConfig: 'objectives' is only valid with "
                "method='spores'. Either switch method to 'spores' or "
                "remove the 'objectives' entry."
            )
        return self


class MasterProblemConfig(BaseModel):
    """Master problem (capacity expansion) settings."""

    stochastic: bool = False
    representative_days: int = Field(default=5, ge=1)
    min_day_separation: int = Field(default=5, ge=1)
    critical_days: int = Field(
        default=3, ge=0,
        description="Critical days the master models besides the representative days "
        "(or TSAM periods): the days of the horizon with the largest net load (lowest "
        "renewable supply against demand), chosen once for every planning year, each "
        "standing for the days of the year most like it, itself included. 0 disables "
        "them.",
    )
    storage_firm_hours: Optional[float] = Field(
        default=None, gt=0,
        description="Hours a battery must sustain its output to count as firm power in "
        "the master's capacity adequacy constraint: it counts min(power, usable energy / "
        "hours). None derives them from the data: the longest stretch without solar on "
        "the critical days.",
    )
    investment_zones: int = Field(
        default=0, ge=0,
        description="Number of investment zones: groups of nodes whose candidate "
        "technologies and battery technologies the master decides together, one build "
        "per candidate and zone, shared among the zone's nodes by their build limits "
        "(the zone's limit is their sum; its profile and costs their capacity-weighted "
        "means, as PyPSA aggregates the generators of a cluster). The zones are shared "
        "among the synchronous areas of each system by demand, at least one each, and "
        "the nodes of an area are grouped by k-means on their coordinates weighted by "
        "demand (PyPSA-Eur's n_clusters). 0 = every node decides its candidates alone. "
        "A system with its own investment_zones lists keeps those.",
    )

    # Master-problem solver method.
    #   "monolithic" — single model coupling investment + representative-day
    #                  operations (default).
    #   "benders"    — Benders decomposition: investment-only master with one
    #                  recourse variable and one operation subproblem per day
    #                  of each year, solved in benders_processes processes.
    solver_method: Literal["monolithic", "benders"] = Field(
        default="monolithic",
        description="Master-problem solver: 'monolithic' or 'benders'.",
    )
    benders_max_iterations: int = Field(
        default=50, ge=1,
        description="Maximum Benders iterations (benders solver only).",
    )
    benders_tolerance: float = Field(
        default=1e-4, gt=0.0,
        description="Relative optimality-gap tolerance for Benders convergence.",
    )
    benders_processes: int = Field(
        default=0, ge=0,
        description="Processes that hold and solve the day subproblems of Benders "
        "(benders solver only). 0 = automatic: as many as the machine's CPU threads, "
        "at most one per day subproblem (days per year × years). 1 = no extra "
        "process: the days are solved one after another in the run's own process. "
        "A larger number starts that many worker processes on this machine; each "
        "loads ESFEX and holds its share of the day subproblems in memory. A "
        "subproblem is solved with one thread by HiGHS and with solver.threads "
        "threads by another solver.",
    )
    solver_options: dict[str, Any] = Field(
        default_factory=dict,
        description="Solver-specific options for the master problem only, in the "
        "format of solver.options and merged over them (a key here replaces the "
        "same key there). Every master solve uses them (monolithic, TSAM, "
        "stochastic, MGA, myopic, NPV re-solves, Benders master and subproblems); "
        "the dispatch keeps solver.options. With HiGHS and no LP method set "
        "(solver_method, in either), a monolithic master is solved by interior "
        "point on the augmented system, without crossover (solver_method: ipm, "
        "hipo_system: augmented, run_crossover: 'off'), and by the simplex when "
        "that method does not decide it. With Gurobi and no method set, it is "
        "solved by barrier without crossover (method: barrier, crossover: off), "
        "and by Gurobi's own choice when barrier does not decide it.",
    )

    # TSAM (Time-Series Aggregation Method)
    use_tsam: bool = Field(
        default=False,
        description="Enable TSAM clustering for representative period selection. "
        "When true, representative_days is ignored (min_day_separation still spaces "
        "the critical days, which are added to the TSAM periods).",
    )
    tsam_num_periods: int = Field(
        default=10, ge=2, le=365,
        description="Number of representative periods for TSAM clustering.",
    )
    tsam_method: Literal["kmedoids", "kmeans"] = Field(
        default="kmedoids",
        description="Clustering method for TSAM.",
    )
    tsam_inter_period_linking: bool = Field(
        default=True,
        description=(
            "Seasonal storage across the TSAM periods: the SOC of batteries, "
            "existing and candidate, and reservoir levels carried through every "
            "day of the year (Kotzur et al. 2018)."
        ),
    )

    # Operational dispatch mode
    use_uc_in_dispatch: bool = Field(
        default=False,
        description="Use unit commitment (binary gen_status, startup costs, "
        "min up/down times) in operational dispatch windows during "
        "development mode. Slower but more realistic operational costs. "
        "The master problem then models start-ups too (LP relaxation).",
    )

    # Planning mode
    planning_mode: Literal["perfect_foresight", "myopic"] = Field(
        default="perfect_foresight",
        description="Investment planning mode. 'perfect_foresight' solves all years "
        "simultaneously (knows future costs, demand, and targets). 'myopic' solves "
        "year by year sequentially (only uses information available at decision time).",
    )

    # MGA
    mga: MGAConfig = Field(
        default_factory=MGAConfig,
        description="MGA near-optimal alternative generation settings",
    )


# =============================================================================
# SYSTEM CONFIGURATION
# =============================================================================


class ConstraintTerm(BaseModel):
    """One term of a linear custom constraint: coefficient × decision variable.

    ``index`` entries reference the variable's axes (e.g. ``["GasCC", "all"]``
    for ``gen_output`` = generator name + all hours). Use a generator/battery
    name for the unit axis, an integer (1-based) for a numeric axis, or
    ``"all"`` to sum over an axis.
    """

    variable: str
    index: list[Any] = Field(default_factory=list)
    coefficient: float = 1.0


class CustomConstraintConfig(BaseModel):
    """A user-defined optimization constraint.

    ``type="linear"`` (the default) builds ``Σ coeff·var  sense  rhs`` from
    ``terms``; other types are provided by plugin Julia overlays and read
    ``params``. ``target`` routes the constraint to the operational
    (dispatch/UC) or investment (master) model.
    """

    name: str
    type: str = "linear"
    terms: list[ConstraintTerm] = Field(default_factory=list)
    sense: Literal["<=", ">=", "=="] = "<="
    rhs: float = 0.0
    target: Literal["operational", "investment"] = "operational"
    params: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _require_terms_for_linear(self):
        if self.type == "linear" and not self.terms:
            raise ValueError(
                f"linear custom constraint '{self.name}' needs at least one term"
            )
        return self


# Infrastructure element categories that can be scheduled out of service.
# Every type reduces to one of two model primitives at bridge time:
#   - injection/conversion cap  (generator, battery, electrolyzer,
#                                fuel_source, fuel_storage)
#   - branch/transport cap      (line, transformer, acdc_converter,
#                                freq_converter, fuel_route)
OutageElementType = Literal[
    "generator",
    "line",
    "battery",
    "transformer",
    "acdc_converter",
    "freq_converter",
    "electrolyzer",
    "fuel_source",
    "fuel_storage",
    "fuel_route",
]


class OutageWindow(BaseModel):
    """A deterministic, scheduled interruption of one infrastructure element.

    Applies the capacity/availability multiplier ``availability`` to the target
    element over the absolute hour window ``[start_hour, end_hour)`` of the
    simulation horizon (hour 0 = Jan 1 of ``base_year`` at 00:00 on the model
    clock, ``temporal.model_clock``; every
    modelled year is 8760 h, so year ``k`` starts at hour ``k * 8760``). The
    window happens once; with ``recurring`` it repeats every year at the same
    hours of the year. A value of ``0.0`` is a full outage; ``0.5`` a 50 %
    derate. This is the single record
    the interruptions calendar reads and writes; the bridge compiles the whole
    schedule into per-element, per-timestep capacity masks for the Julia model.
    """

    element_type: OutageElementType
    element_id: str = Field(
        description="Target element: unit key (generators, batteries, "
                    "electrolyzers), fuel name (fuel_source, fuel_storage), "
                    "line_id or name (lines, transformers, converters) or "
                    "route_id (fuel routes; route_<i> for a route without one)."
    )
    node: Optional[int] = Field(
        default=None, ge=0,
        description="Generators: only the unit's capacity at this node is cut; "
                    "fuel_storage: only the fuel's tank at this node (None = "
                    "every node). Batteries and electrolyzers are always cut "
                    "as a whole unit.",
    )
    start_hour: int = Field(ge=0, description="Absolute horizon hour, inclusive")
    end_hour: int = Field(gt=0, description="Absolute horizon hour, exclusive")
    availability: float = Field(
        default=0.0, ge=0.0, le=1.0,
        description="Capacity fraction available during the window "
                    "(0 = full cut, 1 = no effect).",
    )
    label: str = Field(default="", description="Optional note shown on the calendar")
    recurring: bool = Field(
        default=False,
        description="Repeat the window every year at the same hours of the year "
                    "(start_hour taken modulo 8760). False: it happens once.",
    )

    @model_validator(mode="after")
    def _check_window(self) -> "OutageWindow":
        if self.end_hour <= self.start_hour:
            raise ValueError(
                f"outage window end_hour ({self.end_hour}) must be greater than "
                f"start_hour ({self.start_hour}) for {self.element_type} "
                f"{self.element_id!r}"
            )
        return self


def re_increment_conflict(min_inc: float, max_inc: float) -> Optional[str]:
    """Why ``min_annual_increment`` > ``max_annual_increment`` is a config
    error, or None when it is not one (a maximum ≥ 1 switches the cap off).

    The master's RE floor then rises faster than the actual share may grow,
    so the floor is missed every year and its shortfall paid; the run is
    not infeasible.
    """
    if max_inc >= 1.0 or min_inc <= max_inc:
        return None
    return (f"min_annual_increment ({min_inc:g}) is greater than "
            f"max_annual_increment ({max_inc:g}): the RE floor rises faster "
            "than the renewable share may grow, so the floor is missed every "
            "year and its shortfall is paid. Set min_annual_increment ≤ "
            "max_annual_increment.")


class SystemConfig(BaseModel):
    """Complete configuration for a single power system."""

    name: str
    demand_path: Optional[str] = None
    demand_paths: Optional[list[str]] = Field(
        default=None,
        description="Per-node demand file paths (one CSV per node). "
                    "Takes precedence over demand_path when set.",
    )
    demand_scale: float = Field(default=1.0, gt=0)

    # System parameters
    life_extension: bool = Field(
        default=False,
        description="Whether the master may keep existing generators and batteries in "
        "service past their life_time (life extension). Off: a unit retires at its "
        "life_time. A unit's own life_extension overrides it")
    life_extension_cost_factor: float = Field(
        default=0.20, ge=0,
        description="Yearly cost of a life-extended MW, as a fraction of the unit's "
        "invest_cost")
    sim_rooftop: bool = Field(default=False, alias="SIM_ROOFTOP")
    target_re_penetration: float = Field(
        default=1.0, ge=0, le=1, alias="TARGET_RE_PENETRATION",
        description="Renewable share of the total generation (and of the net "
                    "imports from other systems) asked for in the "
                    "last planned year (0: none). Not used when "
                    "target_re_penetration_by_year has any year")
    target_re_penetration_by_year: dict[int, Annotated[float, Field(ge=0, le=1)]] = Field(
        default_factory=dict,
        description="Renewable share of the total generation (and of the net "
                    "imports from other systems) asked for in each "
                    "named calendar year, {2030: 0.4, 2050: 1.0}, in place of "
                    "target_re_penetration. The other years have no target; in "
                    "a myopic run they follow the straight line between the "
                    "named years")
    min_annual_increment: float = Field(default=0.01, ge=0, alias="MIN_ANNUAL_INCREMENT")
    max_annual_increment: float = Field(
        default=0.10, ge=0, alias="MAX_ANNUAL_INCREMENT",
        description="Most the renewable share may grow in a year: the upper "
                    "bound on the yearly step of the RE target path, and a cap "
                    "on the renewable generation as a share of demand, in the "
                    "master (each year at most this much above the year "
                    "before) and in the dispatch of the years it plans (above "
                    "the share the dispatch of the year before reached); "
                    "renewable energy above the cap is curtailed. 1 or more: "
                    "no cap")
    max_annual_investment: Optional[float] = Field(
        default=20e9,
        description="Annual investment budget ($/yr): in every master mode "
                    "it limits the overnight cost of the technologies, battery "
                    "technologies, transmission and reservoirs built in each "
                    "investment period (soft: each $ over it costs "
                    "penalties.investment_budget_violation). With "
                    "budget_scope 'total' the year's operating cost counts "
                    "against it too, and the dispatch of the year operates "
                    "on what the plan's investment leaves of it. null: no "
                    "budget (the master builds no budget row). The old key "
                    "max_annual_system_cost (MAX_ANNUAL_SYSTEM_COST) is read "
                    "as this one",
    )
    max_annual_operating_cost: Optional[float] = Field(
        default=None, gt=0,
        description="Annual operating budget of the dispatch ($/yr): fuel, "
                    "maintenance and fixed O&M of each year. The year's "
                    "mid-term run spends it over the whole year and each "
                    "window may spend what is left less what that run spends "
                    "after it (with the fuel supply chain on, the windows "
                    "share it in proportion to their demand); what a "
                    "window leaves unspent stays available to the next ones, "
                    "and spending above it costs 1000 $ per $, so unaffordable "
                    "fuel becomes unserved energy. Unset: no budget of its "
                    "own; with budget_scope 'total' the dispatch then "
                    "operates on what the plan leaves of max_annual_investment",
    )
    budget_scope: Literal["investment", "total"] = Field(
        default="investment",
        description="What max_annual_investment covers in the master: "
                    "'investment' (the overnight investment of each build "
                    "year) or 'total' (that investment plus the money the "
                    "year spends on operation: fuel, maintenance, start-ups, "
                    "fixed O&M, life extension, decommissioning; no modelling "
                    "penalty and no CO2 price). With 'total' the dispatch "
                    "of each year gets as operating budget what the capital "
                    "the plan pays that year leaves of max_annual_investment, "
                    "at penalties.investment_budget_violation per $ above it "
                    "(max_annual_operating_cost, when set, rules instead). "
                    "Benders "
                    "decomposition supports 'investment' only (with 'total' "
                    "the monolithic master is solved)",
    )
    discount_rate: float = Field(default=0.05, ge=0, le=1)
    non_fuel_om_adder: bool = Field(
        default=True,
        description="Add the non-fuel O&M of its fuel family to each gas, fuel oil, "
                    "diesel or biomass generator when the configuration is loaded "
                    "(60, 55, 60 and 20 $/MWh to maintenance_cost; not to a unit with a "
                    "fixed_cost or with a maintenance_cost of at least half of it). Off "
                    "for systems whose costs are already complete, such as an imported "
                    "PyPSA network, where marginal_cost is the full variable cost",
    )
    base_lcoe: float = Field(
        default=93.0, ge=0,
        description="Revenue per MWh an existing generator produces in its NPV "
                    "($/MWh), for the NPV-based retirement (npv_retirement)",
    )
    inertia_limit_threshold: float = Field(default=0.1, ge=0, alias="INERTIA_LIMIT_THRESHOLD")

    # Frequency stability analysis parameters
    load_damping: float = Field(default=0.01, ge=0, description="Load damping coefficient D (pu): fraction of demand that reduces per Hz deviation")
    frequency_nominal: float = Field(default=50.0, gt=0, description="Nominal system frequency (Hz)")
    rocof_limit: float = Field(default=2.0, gt=0, description="Maximum allowable ROCOF before protection trips (Hz/s)")
    frequency_nadir_limit: float = Field(default=49.0, gt=0, description="Minimum allowable frequency before UFLS (Hz)")

    # Configurable optimization parameters (previously hardcoded in Julia)
    soc_end_tolerance: float = Field(default=0.05, ge=0, le=0.5, description="End-level tolerance (fraction): reservoir band of a year solved as one window (rolling windows follow the mid-term schedule); battery year-end floor below the year-start SOC")
    min_cycling_ratio: float = Field(default=0.8, ge=0, le=1, description="Min battery cycling as fraction of capacity")
    min_cycling_period_days: float = Field(default=7.0, gt=0, description="Period for min cycling calculation (days)")
    reserve_static_default_ratio: float = Field(default=0.15, ge=0, le=1, description="Default static reserve as fraction of demand")
    demand_shift_cost_rate: float = Field(default=0.1, ge=0, description="Cost rate per hour of demand shift distance")
    dynamic_reserve_contribution: float = Field(default=0.5, ge=0, le=1, description="Fraction of rated_power for dynamic reserve")
    reserve_margin: float = Field(
        default=1.15, ge=1.0,
        description="Margin of the master's capacity adequacy rule (e.g. 1.15 = 15%); read only "
        "with planning_reserve on")
    operating_reserve: bool = Field(
        default=True,
        description="Hold the operating reserve: the static and dynamic requirements of the "
        "nodes (reserve_static, reserve_dynamic, reserve_static_default_ratio), in the "
        "dispatch and in the master's days. False: the system requires no operating reserve")
    planning_reserve: bool = Field(
        default=False,
        description="Require the master's capacity reserve: firm capacity for each node's "
        "peak × reserve_margin (capacity adequacy), for a plan that must meet an imposed "
        "margin. Off, the master has no adequacy rule: its representative and critical days "
        "decide the capacity")
    npv_annual_return_rate: float = Field(default=0.15, ge=0, le=1, description="An existing battery's yearly revenue in its NPV, as a fraction of its power investment cost (invest_cost × MW), for the NPV-based retirement")
    # NPV-based retirement of existing units (development runs)
    npv_retirement: bool = Field(
        default=False,
        description="Retire the existing generators and batteries whose NPV in the "
                    "master's plan is below npv_retirement_threshold, and re-solve "
                    "the master (every master mode)",
    )
    npv_retirement_max_iterations: int = Field(
        default=5, ge=0,
        description="Most rounds of retirements (each followed by a master re-solve)",
    )
    npv_retirement_threshold: float = Field(
        default=0.0,
        description="A unit whose NPV ($) is below this is retired",
    )

    # Power flow mode selection
    power_flow_mode: Literal[
        "dcopf",           # Pure DC optimal power flow (default)
        "dcopf_ac_verify", # DCOPF + Newton-Raphson AC verification (post-hoc)
        "acopf_soc",       # AC-OPF: Second-Order Cone relaxation (convex, Clarabel/SCS)
        "acopf_qc",        # AC-OPF: Quadratic Convex relaxation (tighter, Clarabel/SCS)
        "acopf_sdp",       # AC-OPF: Semidefinite Programming relaxation (tightest convex, SCS/Mosek)
        "acopf_polar",     # AC-OPF: Polar NLP exact formulation (Ipopt)
        "acopf_rect",      # AC-OPF: Rectangular NLP exact formulation (Ipopt)
    ] = Field(default="dcopf", description="Power flow formulation for operational dispatch")

    # DC power flow
    dc_power_flow: DCPowerFlowConfig = DCPowerFlowConfig()

    # AC power flow configuration (verification and ACOPF parameters)
    ac_power_flow: ACPowerFlowConfig = ACPowerFlowConfig()

    # Network
    nodes: NodeConfig
    buses: list[BusConfig] = []
    fuel_transport_distances: list[list[float]] = []
    fuel_transport_routes: list[dict] = Field(default_factory=list)

    # Fuels and penalties
    fuels: dict[str, FuelConfig] = {}
    penalties: PenaltiesConfig = PenaltiesConfig()
    co2_budget: CO2BudgetConfig = CO2BudgetConfig()
    # Set by the multi-system merge: one budget per original system. When
    # non-empty the dispatch uses these instead of ``co2_budget`` and
    # ``penalties.co2_budget_violation``. Never written to YAML.
    co2_budget_by_system: list[SystemCO2Budget] = Field(
        default_factory=list, exclude=True,
    )
    # Set by the multi-system merge: each system's own penalties and fuels,
    # where ``penalties`` holds the highest of each. Never written to YAML.
    merged_systems: list[MergedSystem] = Field(default_factory=list, exclude=True)
    criticality_penalties: CriticalityPenalties = CriticalityPenalties()

    # Demand
    electric_demand: dict[str, DemandSectorConfig] = {}
    sector_distribution: dict[int, dict[str, float]] = {}
    non_electric_demand: dict[str, NonElectricDemandConfig] = {}

    # Primary energy
    primary_energy_sources: dict[str, PrimaryEnergySourceConfig] = {}
    conversion_technologies: dict[str, ConversionTechnologyConfig] = {}
    non_electric_demand_growth: dict[str, float] = {}
    seasonal_factors: dict[str, dict[str, list[float]]] = {}
    fuel_infrastructure: FuelInfrastructureConfig = FuelInfrastructureConfig()

    # Generators (stored by unit key)
    generators: dict[str, GeneratorConfig] = {}

    # Batteries/storage (stored by unit key)
    batteries: dict[str, BatteryConfig] = {}

    # Candidate technologies for new investment
    technologies: dict[str, TechnologyConfig] = {}

    # User-defined optimization constraints (declarative; see also plugin
    # Julia overlays for arbitrary constraint types).
    custom_constraints: list[CustomConstraintConfig] = Field(default_factory=list)
    battery_technologies: dict[str, BatteryTechnologyConfig] = {}

    # Electrolyzers (stored by unit key)
    electrolyzers: dict[str, ElectrolyzerConfig] = {}

    # EV configuration
    ev_initial_soc: list[float] = Field(default=[], alias="EV_initial_soc")
    ev_categories: dict[str, EVCategoryConfig] = {}
    ev_quantity: dict[str, list[int]] = {}
    base_patterns: dict[str, list[float]] = {}

    # Rooftop solar
    rooftop_solar_config: Optional[RooftopSolarConfig] = None
    # Per node (MW); None = rooftex's potential at that node
    rooftop_max_potential: list[Optional[float]] = []
    rooftop_solar_emission_reduction: float = 0.7

    # Stochastic scenarios
    stochastic_scenarios: list[StochasticScenarioConfig] = []

    # GIS metadata (optional, backward-compatible)
    map_center: Optional[GeoCoordinate] = Field(
        default=None, description="Map center for GUI visualization"
    )
    map_zoom: Optional[int] = Field(
        default=None, ge=1, le=20, description="Default map zoom level"
    )
    transmission_lines_geo: list[TransmissionLineGeo] = Field(
        default_factory=list, description="Geographic line routing metadata"
    )
    transformers: list[TransformerConfig] = Field(
        default_factory=list, description="Transformer definitions"
    )
    transmission_interfaces: list[TransmissionInterfaceConfig] = Field(
        default_factory=list,
        description="Limits on the flow of groups of lines and transformers"
    )
    acdc_converters: list[ACDCConverterConfig] = Field(
        default_factory=list, description="AC/DC converter definitions"
    )
    freq_converters: list[FrequencyConverterConfig] = Field(
        default_factory=list, description="Frequency converter definitions"
    )
    development_zones: list[DevelopmentZoneConfig] = Field(
        default_factory=list, description="Technology development zones"
    )
    investment_zones: Optional[list[list[Union[int, str]]]] = Field(
        default=None,
        description="Investment zones of this system given by hand: each a list of "
        "its nodes (0-based index or node name) whose candidates the master decides "
        "together. A node in no list decides alone, and a zone must lie inside one "
        "synchronous area. Takes the place of the zones master_problem.investment_zones "
        "would form in this system; an empty list = no zones here.",
    )
    fuel_entry_points: list[FuelEntryPointConfig] = Field(
        default_factory=list, description="Fuel import entry points"
    )

    # Deterministic scheduled interruptions (maintenance / forced outages) for
    # any electrical or primary-energy element. Edited via the interruptions
    # calendar; compiled into per-element capacity masks by the bridge.
    outage_schedule: list[OutageWindow] = Field(
        default_factory=list,
        description="Deterministic service interruptions per element/time window",
    )

    # GUI-only: equipment layout offsets for spatial round-trip fidelity
    gui_layout: Optional[dict[str, Any]] = Field(
        default=None, alias="_gui_layout",
        description="Per-instance equipment positions (latitude, longitude)"
    )

    # GUI-only: per-element visual styles (color/size/shape/opacity/width)
    gui_styles: Optional[dict[str, Any]] = Field(
        default=None, alias="_gui_styles",
        description="Per-element visual customization for the map editor"
    )

    # GUI-only: technology definitions for the editor
    gui_technologies: Optional[dict[str, Any]] = Field(
        default=None, alias="_technologies",
        description="Technology definitions for the Studio"
    )

    # GUI-only: explicit equipment→bus assignment, keyed by the canonical
    # element id ("{unit_key}_n{node}"). Generators/batteries/electrolyzers are
    # otherwise serialized node-indexed with no bus reference, so on reload
    # their bus is re-guessed by nearest coordinate — which scrambles the
    # topology of a bus-level network (e.g. from the Grid Builder, where every
    # bus shares node 0). Persisting the exact bus keeps the assignment stable
    # across save/load. Julia ignores this field.
    gui_equipment_buses: Optional[dict[str, dict[str, str]]] = Field(
        default=None, alias="_equipment_buses",
        description="Explicit equipment→bus_id assignment for the Studio"
    )

    model_config = {"populate_by_name": True}

    def fuels_at(self, node: int) -> dict[str, FuelConfig]:
        """The fuels as the system *node* belongs to defines them."""
        for system in self.merged_systems:
            if node in system.nodes:
                return {**self.fuels, **system.fuels}
        return self.fuels

    def own_values(self) -> dict[str, dict]:
        """What the systems of a merged run set differently, per node:
        ``{"penalties": {name: values}, "fuels": {field: {fuel: values}}}``.
        Empty where they agree. A node of no system, or of a system without
        the fuel, takes the merged value."""
        def per_node(merged, own) -> Optional[list[float]]:
            values = [float(merged or 0.0)] * self.num_nodes
            for system in self.merged_systems:
                value = own(system)
                if value is not None:
                    for n in system.nodes:
                        values[n] = float(value)
            return values if len(set(values)) > 1 else None

        penalties = {name: values for name in PenaltiesConfig.model_fields
                     if name not in _SHARED_PENALTIES
                     and (values := per_node(getattr(self.penalties, name),
                                             lambda s: getattr(s.penalties, name)))}
        fuels = {field: by_fuel for field in _NODE_FUEL_FIELDS
                 if (by_fuel := {
                     fuel: values for fuel, merged in self.fuels.items()
                     if (values := per_node(
                         getattr(merged, field),
                         lambda s: getattr(s.fuels[fuel], field) or 0.0
                         if fuel in s.fuels else None))})}
        return {"penalties": penalties, "fuels": fuels}

    @property
    def num_nodes(self) -> int:
        """Get number of nodes from network configuration."""
        return self.nodes.num_nodes

    @property
    def num_buses(self) -> int:
        return len(self.buses) if self.buses else self.num_nodes

    @model_validator(mode="before")
    @classmethod
    def _rename_legacy_keys(cls, data: Any) -> Any:
        """Read the keys older files use for a field under their new name
        (``max_annual_system_cost`` → ``max_annual_investment``)."""
        if isinstance(data, dict):
            return rename_legacy_system_keys(data)
        return data

    @model_validator(mode='after')
    def _ensure_buses(self) -> 'SystemConfig':
        """Auto-create one bus per node if no buses specified."""
        if not self.buses and self.nodes and self.nodes.num_nodes:
            n = self.nodes.num_nodes
            self.buses = [
                BusConfig(
                    bus_id=f"bus_{i}",
                    name=f"Bus {i}",
                    parent_node=i,
                    demand_fraction=1.0,
                )
                for i in range(n)
            ]
        return self

    @model_validator(mode='after')
    def _normalize_demand_fractions(self) -> 'SystemConfig':
        """Each node's demand is split over its buses: fractions must sum to 1.

        The models multiply the node demand by every bus's fraction, so two
        load buses left at the default 1.0 would serve the node's demand
        twice. Rescale nodes whose fractions sum to anything else (the
        Studio already writes normalized fractions).
        """
        if not self.buses:
            return self
        totals: dict[int, float] = {}
        for b in self.buses:
            totals[b.parent_node] = totals.get(b.parent_node, 0.0) + b.demand_fraction
        rescaled = {n: t for n, t in totals.items() if t > 0 and abs(t - 1.0) > 1e-6}
        if not rescaled:
            return self
        for b in self.buses:
            if b.parent_node in rescaled:
                b.demand_fraction = b.demand_fraction / rescaled[b.parent_node]
        import logging
        logging.getLogger(__name__).warning(
            "System %r: bus demand_fraction values of node(s) %s summed to %s; "
            "rescaled to 1 so each node's demand is served once.",
            self.name, sorted(rescaled),
            ", ".join(f"{rescaled[n]:g}" for n in sorted(rescaled)),
        )
        return self

    @model_validator(mode='after')
    def _check_interfaces(self) -> 'SystemConfig':
        """Each interface has its own name and names branches of the system,
        each of them one."""
        if not self.transmission_interfaces:
            return self
        ids = [("line", ln.line_id) for ln in self.transmission_lines_geo or []]
        ids += [("transformer", t.name) for t in self.transformers]
        names = [i.name for i in self.transmission_interfaces]
        for interface in self.transmission_interfaces:
            where = f"transmission interface {interface.name!r}"
            if names.count(interface.name) > 1:
                raise ValueError(f"{where}: two interfaces have this name")
            members = [("line", k) for k in interface.lines]
            members += [("transformer", k) for k in interface.transformers]
            if not members:
                raise ValueError(f"{where}: no lines and no transformers")
            for member in members:
                n = ids.count(member)
                if n != 1:
                    raise ValueError(f"{where}: {n or 'no'} {member[0]}{'s' * (n > 1)} "
                                     f"named {member[1]!r} in system {self.name!r}")
        return self

    @model_validator(mode='after')
    def _warn_re_increments(self) -> 'SystemConfig':
        """Warn when the RE minimum increment exceeds the maximum one."""
        msg = re_increment_conflict(self.min_annual_increment, self.max_annual_increment)
        if msg:
            import logging
            logging.getLogger(__name__).warning("System %r: %s", self.name, msg)
        return self

    @model_validator(mode='after')
    def _resolve_outage_unit_ids(self) -> 'SystemConfig':
        """Point generator / battery outage windows at the unit key.

        The Studio names per-node pieces of a unit ``<unit_key>_n<node>``;
        projects saved before the calendar wrote unit keys hold those ids,
        which no unit matches. Rewrite them to (unit key, node) and warn
        about windows whose element (generator, battery, electrolyzer or
        fuel_storage fuel) does not exist.
        """
        if not self.outage_schedule:
            return self
        import logging
        import re
        # The fuel model's fuels: the primary-energy sources, or, without
        # them, the fuels of the entry points (as the runner builds them).
        if self.primary_energy_sources:
            pe_fuels = set(self.primary_energy_sources)
        else:
            pe_fuels = {f for fe in (self.fuel_entry_points or [])
                        for f in (fe.fuels or ([fe.fuel] if fe.fuel else []))}
        keys = {"generator": set(self.generators), "battery": set(self.batteries),
                "electrolyzer": set(self.electrolyzers or {}),
                "fuel_storage": pe_fuels}
        unknown = []
        for i, ow in enumerate(self.outage_schedule):
            units = keys.get(ow.element_type)
            if units is None or ow.element_id in units:
                continue
            m = re.fullmatch(r"(.+)_n(\d+)", ow.element_id)
            if m and m.group(1) in units:
                self.outage_schedule[i] = ow.model_copy(update={
                    "element_id": m.group(1), "node": int(m.group(2))})
            else:
                unknown.append(f"{ow.element_type} {ow.element_id!r}")
        if unknown:
            logging.getLogger(__name__).warning(
                "System %r: outage window(s) for unknown element(s) %s are ignored.",
                self.name, ", ".join(unknown))
        return self

    @model_validator(mode='after')
    def _validate_unique_bus_ids(self) -> 'SystemConfig':
        """Bus IDs must be unique within a system.

        After config_to_gui_states populates `state.buses` as a dict
        keyed by bus_id, duplicates collapse silently (last wins) — so
        any duplicate in the source yaml causes invisible data loss
        (equipment attached to the dropped bus loses its reference).
        Catch it at load time before the dict shadowing happens.
        """
        seen: dict[str, int] = {}
        for i, b in enumerate(self.buses):
            if b.bus_id is None:
                continue
            if b.bus_id in seen:
                raise ValueError(
                    f"Duplicate bus_id {b.bus_id!r}: appears at positions "
                    f"{seen[b.bus_id]} and {i} in buses list. "
                    "bus_id must be unique within a system."
                )
            seen[b.bus_id] = i
        return self

    @model_validator(mode='after')
    def _validate_investment_zones(self) -> 'SystemConfig':
        """The system's own investment zones name its nodes, each in one
        zone at most. That a zone lies inside one synchronous area is
        checked on the master's network when the run forms the zones."""
        if self.investment_zones is not None:
            from esfex.investment_zones import system_zone_nodes

            try:
                system_zone_nodes(self.investment_zones, self.num_nodes,
                                  list(self.nodes.node_names or []))
            except ValueError as exc:
                raise ValueError(f"investment_zones: {exc}") from None
        return self

    @model_validator(mode='after')
    def _validate_stochastic_probabilities(self) -> 'SystemConfig':
        """Validate that stochastic scenario probabilities sum to ~1.0."""
        if self.stochastic_scenarios:
            total = sum(sc.probability for sc in self.stochastic_scenarios)
            if abs(total - 1.0) > 0.01:
                raise ValueError(
                    f"Stochastic scenario probabilities must sum to 1.0, "
                    f"got {total:.4f} from {len(self.stochastic_scenarios)} scenarios"
                )
        return self


# =============================================================================
# META-NETWORK CONFIGURATION
# =============================================================================


class SystemLinkConfig(BaseModel):
    """Inter-system link configuration.

    ``link_type="transmission"`` (default): each connection becomes an
    electrical line of the merged network. ``link_type="fuel_route"``: each
    connection becomes a pair of primary-energy transport routes (one per
    direction) for ``fuel``; the per-connection lists then mean
    ``existing_capacity_MW`` = route capacity (fuel units/day),
    ``cost_per_mw_km`` = transport cost ($/unit/km), ``loss_factor`` =
    losses per 100 km and ``distance_km`` = route length. Route capacity
    investment follows ``fuel_infrastructure`` of the fuel, so
    ``max_investment_MW``, ``investment_cost_per_MW`` and ``lead_time`` are
    not used.
    """

    systems: list[str] = Field(description="Pair of connected systems")
    connections: list[list[int]] = Field(description="Node pairs [[n1_sys1, n1_sys2], ...]")
    link_type: Literal["transmission", "fuel_route"] = Field(
        default="transmission",
        description="Electrical line(s) or primary-energy fuel route(s)",
    )
    fuel: Optional[str] = Field(
        default=None,
        description="Fuel carried by a fuel_route link (key of primary_energy_sources)",
    )
    existing_capacity_mw: list[float] = Field(alias="existing_capacity_MW")
    max_investment_mw: list[float] = Field(alias="max_investment_MW")
    investment_cost_per_mw: list[float] = Field(alias="investment_cost_per_MW")
    lead_time: list[NonNegativeInt] = Field(
        default_factory=list,
        description="Years of construction per connection before the investment enters "
                    "service, as lead_time of technologies (missing = 0)",
    )
    loss_factor: list[float] = Field(
        default_factory=list,
        description="fuel_route links: losses per 100 km per connection (missing = 0). "
                    "Not used by transmission links (their losses come from resistance_pu)",
    )
    distance_km: list[float]
    cost_per_mw_km: list[float]
    reactance_pu: list[float] = Field(
        default_factory=list,
        description="Series reactance per link (p.u.) for DC-OPF PWL losses",
    )
    resistance_pu: list[float] = Field(
        default_factory=list,
        description="Series resistance per link (p.u.) for DC-OPF PWL losses",
    )
    # Per-link map geometry.
    #   waypoints[i]: list of {"lat": float, "lng": float} dicts for link i
    #   endpoints[i]: [from_endpoint_dict, to_endpoint_dict] where each
    #                 dict is {"element_type": str, "element_id": str}
    waypoints: list[list[dict]] = Field(
        default_factory=list,
        description="GUI-only: per-link waypoints (list of {lat, lng}) for map polyline",
    )
    endpoints: list[list[dict]] = Field(
        default_factory=list,
        description="Per-link [from, to] endpoint refs ({element_type, element_id}). "
                    "A bus of the connection's node is the bus the link joins in the "
                    "dispatch; without one, the node's first bus",
    )
    # Electrical properties of the line each connection becomes. length_km,
    # decorative and style are only kept for the Studio (the length is
    # distance_km)
    voltage_kv: list[float] = Field(default_factory=list)
    line_type: list[str] = Field(default_factory=list)
    length_km: list[float] = Field(default_factory=list)
    reactance_per_km: list[float] = Field(default_factory=list)
    susceptance_pu: list[float] = Field(default_factory=list)
    num_circuits: list[int] = Field(default_factory=list)
    frequency_hz: list[float] = Field(default_factory=list)
    current_type: list[str] = Field(default_factory=list)
    decorative: list[bool] = Field(default_factory=list)
    # Visual style (color/width/opacity) per link
    style: list[dict] = Field(
        default_factory=list,
        description="GUI-only: per-link {color, width, opacity} for the map polyline",
    )

    model_config = {"populate_by_name": True}


class LoggingConfig(BaseModel):
    """Console / file logging configuration for ESFEX.

    ``console_level`` controls how chatty the run console is:

    * ``"basic"`` — milestones only (Year completed, Step N, etc.) plus
      WARNING and above. Designed for the GUI run console to avoid
      flooding the user with per-bus / per-window updates.
    * ``"verbose"`` — every INFO record.
    * ``"debug"`` — every record, including DEBUG.

    The on-disk log file always records DEBUG independent of this
    setting (see :func:`esfex.logging_config.setup_file_logging`).
    """

    console_level: Literal["basic", "verbose", "debug"] = "basic"


class MetaNetworkConfig(BaseModel):
    """Multi-system network configuration."""

    systems: list[str] = Field(description="List of system names to include")
    systems_links: list[SystemLinkConfig] = []


# =============================================================================
# TOP-LEVEL CONFIGURATION
# =============================================================================


class ESFEXConfig(BaseModel):
    """
    Top-level ESFEX configuration.

    Contains all global settings and system definitions.
    """

    # Simulation mode
    simulation_mode: Literal[
        "development",       # Full capacity expansion (master) + operations
        "unit_commitment",   # Skip master, run operations with binary commitment
        "economic_dispatch", # Skip master, run pure LP/conic operations (ACOPF studies)
    ] = "development"
    unit_commitment_hours: int = Field(default=24, ge=1)
    date_start: str = "01/01/2025 00:00"

    # Temporal settings
    temporal: TemporalConfig = TemporalConfig()

    # Solver settings
    solver: SolverConfig = SolverConfig()

    # Internal network reduction (DCOPF speedup, fully reversible)
    network_reduction: NetworkReductionConfig = NetworkReductionConfig()

    # N-1 security
    n1_security: N1SecurityConfig = N1SecurityConfig()

    # Master problem settings
    master_problem: MasterProblemConfig = MasterProblemConfig()

    # Enable primary energy modeling
    enable_primary_energy: bool = True

    # Multi-system network
    meta_network: MetaNetworkConfig

    # System definitions (by name)
    systems: dict[str, SystemConfig]

    # Plugin-specific configuration (keyed by plugin name)
    plugins: dict[str, Any] = Field(default_factory=dict)

    # Risk & Resilience Analysis
    risk: RiskConfig = Field(default_factory=RiskConfig)

    # Console / file logging verbosity
    logging: LoggingConfig = Field(default_factory=LoggingConfig)

    # Set by load_config: dotted paths of the file's keys that nothing reads.
    _unknown_keys: list[str] = PrivateAttr(default_factory=list)

    @property
    def unknown_keys(self) -> list[str]:
        """Keys of the loaded file that ESFEX ignores (misspelt or obsolete),
        as dotted paths such as ``systems.mainland.generators.gas_1.dorop``."""
        return list(self._unknown_keys)

    @model_validator(mode="after")
    def validate_systems_exist(self) -> "ESFEXConfig":
        """Validate that all systems referenced in meta_network exist."""
        for system_name in self.meta_network.systems:
            if system_name not in self.systems:
                raise ValueError(
                    f"System '{system_name}' referenced in meta_network but not defined in systems"
                )
        return self

    @property
    def primary_system(self) -> SystemConfig:
        """Get the first/primary system configuration."""
        first_name = self.meta_network.systems[0]
        return self.systems[first_name]

    def get_system(self, name: str) -> SystemConfig:
        """Get a specific system configuration by name."""
        if name not in self.systems:
            raise KeyError(f"System '{name}' not found. Available: {list(self.systems.keys())}")
        return self.systems[name]
