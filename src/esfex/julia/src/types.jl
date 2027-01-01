"""
types.jl - Core type definitions for ESFEX optimization models

Defines Julia structs that mirror the Python Pydantic models for
seamless data transfer between Python and Julia.

All vectors are indexed per-node unless otherwise specified.
Matrices are indexed as [time, node] (Julia column-major order).
"""

# UNIT CONVENTION: monetary values are in USD ($/MWh, $/MW, $/t, $), as in
# PyPSA; the Python bridge passes the user's values unchanged.
# Physical units: MW (power), MWh (energy), tonnes (CO2), km, etc.

# Note: JuMP and MOI are imported from the parent module (ESFEX.jl)
# These will be available when types.jl is included from ESFEX.jl

"""Hours in every modelled year. Leap years are modelled as 8760 h too."""
const HOURS_STD_YEAR = 8760

"""Hours of a modelled year: always `HOURS_STD_YEAR`. Demand and profiles come
in 8760-h blocks (Feb 29 is dropped on input), so a leap year is not longer."""
hours_in_year(year::Int) = HOURS_STD_YEAR

# =============================================================================
# Configuration Structs (Input)
# =============================================================================

"""
    TransmissionLineData

Per-line transmission data for enhanced DC/AC power flow.

# Fields
- `line_id::String`: Unique line identifier (e.g., "line_0")
- `from_node::Int`: Source node (1-indexed)
- `to_node::Int`: Destination node (1-indexed)
- `capacity_mw::Float64`: Thermal capacity of the whole line, all circuits together (MW)
- `reactance_pu::Float64`: Series reactance of the whole line in p.u. (on system base)
- `resistance_pu::Float64`: Series resistance of the whole line in p.u. (for AC PF / losses)
- `susceptance_pu::Float64`: Shunt charging susceptance of the whole line in p.u. (for AC PF)
- `length_km::Float64`: Line length (km)
- `voltage_kv::Float64`: Rated voltage (kV)
- `num_circuits::Int`: Number of parallel circuits. Descriptive: the values
  above already include all circuits, so the model does not rescale them.
- `frequency_hz::Float64`, `current_type::String`: "AC" or "DC"
- `flow_cost::Float64`: Cost per MWh carried in either direction (solver cost
  units/MWh; 0 = free). Inter-system links of a merged run get
  `distance_km × cost_per_mw_km`. Optional (12-argument constructor = 0).
"""
struct TransmissionLineData
    line_id::String
    from_node::Int
    to_node::Int
    capacity_mw::Float64
    reactance_pu::Float64
    resistance_pu::Float64
    susceptance_pu::Float64
    length_km::Float64
    voltage_kv::Float64
    num_circuits::Int
    frequency_hz::Float64
    current_type::String  # "AC" or "DC"
    flow_cost::Float64    # cost per MWh carried, either direction (0 = free)
end

TransmissionLineData(line_id, from_node, to_node, capacity_mw, reactance_pu,
                     resistance_pu, susceptance_pu, length_km, voltage_kv,
                     num_circuits, frequency_hz, current_type) =
    TransmissionLineData(line_id, from_node, to_node, capacity_mw, reactance_pu,
                         resistance_pu, susceptance_pu, length_km, voltage_kv,
                         num_circuits, frequency_hz, current_type, 0.0)

"""
    is_dc_line(line::TransmissionLineData) -> Bool

Whether the line is DC. Its converters set its flow, so in every formulation
it carries what its capacity allows, less its losses, and Kirchhoff's voltage
law does not tie it to the AC network (PyPSA's `Link`).
"""
is_dc_line(line::TransmissionLineData) = line.current_type == "DC"

"""
    BusData

Electrical bus within a geographic node.

# Fields
- `bus_id::Int`: Bus position index (1-indexed)
- `parent_node::Int`: Parent geographic node (1-indexed)
- `voltage_kv::Float64`: Nominal voltage (kV)
- `frequency_hz::Float64`: Nominal frequency (Hz)
- `current_type::String`: "AC" or "DC"
- `bus_type::String`: "PQ", "PV", or "slack" (AC power flow classification)
- `role::String`: "connection", "load", or "mixed" — semantic purpose of the bus.
  Connection buses do not carry demand and are skipped from load_shed/reserve
  variable creation; their KCL only enforces flow balance.
- `demand_fraction::Float64`: Fraction of parent node's demand served by this bus
"""
struct BusData
    bus_id::Int
    parent_node::Int
    voltage_kv::Float64
    frequency_hz::Float64
    current_type::String
    bus_type::String
    role::String
    demand_fraction::Float64
end

"""
    TransformerData

Transformer branch connecting two buses at different voltage levels.

In DC power flow: modeled as a branch with series reactance.
In AC power flow: full model with tap ratio, resistance, and reactance.

# Fields
- `name::String`: Transformer identifier
- `from_node::Int`: Primary (HV) bus (1-indexed)
- `to_node::Int`: Secondary (LV) bus (1-indexed)
- `from_voltage_kv::Float64`: Primary voltage (kV)
- `to_voltage_kv::Float64`: Secondary voltage (kV)
- `rated_power_mva::Float64`: Rated apparent power (MVA)
- `impedance_pu::Float64`: Series impedance magnitude (p.u. on transformer base)
- `resistance_pu::Float64`: Series resistance (p.u.), derived from losses
- `reactance_pu::Float64`: Series reactance (p.u.), sqrt(z² - r²)
- `tap_ratio::Float64`: Off-nominal tap ratio: from_voltage / to_voltage over the same
  ratio of its two buses (1 where they agree)
- `losses_fraction::Float64`: Active power losses as fraction of rated
"""
struct TransformerData
    name::String
    from_node::Int
    to_node::Int
    from_voltage_kv::Float64
    to_voltage_kv::Float64
    rated_power_mva::Float64
    impedance_pu::Float64
    resistance_pu::Float64
    reactance_pu::Float64
    tap_ratio::Float64
    losses_fraction::Float64
end

"""
    ACDCConverterData

AC/DC converter (rectifier/inverter) branch connecting AC and DC buses.

In DC power flow: bidirectional power transfer with directional efficiencies.
from_node = AC side, to_node = DC side.

# Fields
- `name::String`: Converter identifier
- `converter_type::String`: "VSC" (Voltage Source Converter) or "LCC" (Line Commutated)
- `from_node::Int`: AC-side bus (1-indexed)
- `to_node::Int`: DC-side bus (1-indexed)
- `from_voltage_kv::Float64`: AC-side voltage (kV)
- `dc_voltage_kv::Float64`: DC-side voltage (kV)
- `rated_power_mva::Float64`: Rated apparent power (MVA)
- `min_power_mva::Float64`: Minimum operating power (MVA)
- `efficiency_rectify::Float64`: AC→DC efficiency (0-1)
- `efficiency_invert::Float64`: DC→AC efficiency (0-1)
- `standby_losses_mw::Float64`: Standby power losses (MW)
- `reactive_power_min_mvar::Float64`: Min reactive power (MVAr, negative = absorb)
- `reactive_power_max_mvar::Float64`: Max reactive power (MVAr)
- `power_factor::Float64`: Power factor
- `impedance_pu::Float64`: Series impedance (p.u.)
- `resistance_pu::Float64`: Series resistance (p.u.)
- `invest_cost::Float64`: Investment cost (\$/MW)
- `fixed_cost::Float64`: Fixed O&M cost (\$/MW/year)
- `variable_cost::Float64`: Variable cost (\$/MWh)
- `invest_max_power::Float64`: Maximum investment capacity (MW)
- `life_time::Int`: Economic lifetime (years)
- `initial_age::Int`: Initial age (years)
- `degradation_rate::Float64`: Annual degradation rate
- `lead_time::Int`: years of construction before a build enters service, as
  in `TechnologyConfig`
"""
struct ACDCConverterData
    name::String
    converter_type::String
    from_node::Int
    to_node::Int
    from_voltage_kv::Float64
    dc_voltage_kv::Float64
    rated_power_mva::Float64
    min_power_mva::Float64
    efficiency_rectify::Float64
    efficiency_invert::Float64
    standby_losses_mw::Float64
    reactive_power_min_mvar::Float64
    reactive_power_max_mvar::Float64
    power_factor::Float64
    impedance_pu::Float64
    resistance_pu::Float64
    invest_cost::Float64
    fixed_cost::Float64
    variable_cost::Float64
    invest_max_power::Float64
    life_time::Int
    initial_age::Int
    degradation_rate::Float64
    lead_time::Int  # years of construction before a build enters service
end

# Without a construction time
ACDCConverterData(args::Vararg{Any, 23}) = ACDCConverterData(args..., 0)

"""
    FrequencyConverterData

Frequency converter branch connecting buses at different frequencies.

Bidirectional power transfer with directional efficiencies.
from_node = frequency A side, to_node = frequency B side.

# Fields
- `name::String`: Converter identifier
- `from_node::Int`: Frequency-A bus (1-indexed)
- `to_node::Int`: Frequency-B bus (1-indexed)
- `from_frequency_hz::Float64`: Frequency on from_node side (Hz)
- `to_frequency_hz::Float64`: Frequency on to_node side (Hz)
- `rated_power_mva::Float64`: Rated apparent power (MVA)
- `min_power_mva::Float64`: Minimum operating power (MVA)
- `efficiency_a_to_b::Float64`: A→B efficiency (0-1)
- `efficiency_b_to_a::Float64`: B→A efficiency (0-1)
- `standby_losses_mw::Float64`: Standby power losses (MW)
- `reactive_power_min_mvar::Float64`: Min reactive power (MVAr)
- `reactive_power_max_mvar::Float64`: Max reactive power (MVAr)
- `impedance_pu::Float64`: Series impedance (p.u.)
- `resistance_pu::Float64`: Series resistance (p.u.)
- `invest_cost::Float64`: Investment cost (\$/MW)
- `fixed_cost::Float64`: Fixed O&M cost (\$/MW/year)
- `variable_cost::Float64`: Variable cost (\$/MWh)
- `invest_max_power::Float64`: Maximum investment capacity (MW)
- `life_time::Int`: Economic lifetime (years)
- `initial_age::Int`: Initial age (years)
- `degradation_rate::Float64`: Annual degradation rate
- `lead_time::Int`: years of construction before a build enters service, as
  in `TechnologyConfig`
"""
struct FrequencyConverterData
    name::String
    from_node::Int
    to_node::Int
    from_frequency_hz::Float64
    to_frequency_hz::Float64
    rated_power_mva::Float64
    min_power_mva::Float64
    efficiency_a_to_b::Float64
    efficiency_b_to_a::Float64
    standby_losses_mw::Float64
    reactive_power_min_mvar::Float64
    reactive_power_max_mvar::Float64
    impedance_pu::Float64
    resistance_pu::Float64
    invest_cost::Float64
    fixed_cost::Float64
    variable_cost::Float64
    invest_max_power::Float64
    life_time::Int
    initial_age::Int
    degradation_rate::Float64
    lead_time::Int  # years of construction before a build enters service
end

# Without a construction time
FrequencyConverterData(args::Vararg{Any, 21}) = FrequencyConverterData(args..., 0)

"""
    TransmissionInterface

A group of branches whose flows together stay within a limit in each
direction, as an operator limits the exchange between two areas
(`add_interface_constraints!`).

# Fields
- `name::String`
- `lines::Vector{Tuple{Int,Int}}`: `(k, direction)` of its lines, `k` in
  `NetworkConfig.transmission_lines`. `direction` 1 counts the flow of the
  line from `from_node` to `to_node`, -1 the opposite one
- `transformers::Vector{Tuple{Int,Int}}`: the same for its transformers, `k`
  in `NetworkConfig.transformers`
- `limit::Float64`, `reverse_limit::Float64`: MW in the group's direction
  and against it
"""
struct TransmissionInterface
    name::String
    lines::Vector{Tuple{Int, Int}}
    transformers::Vector{Tuple{Int, Int}}
    limit::Float64
    reverse_limit::Float64
end

"""
    NetworkConfig

Network configuration for DC power flow modeling.

# Fields
- `num_nodes::Int`: Number of geographic nodes in the network
- `num_buses::Int`: Number of electrical buses (>= num_nodes)
- `buses::Vector{BusData}`: Bus definitions (one or more per node)
- `bus_to_node::Vector{Int}`: Mapping from bus index to parent node index (1-indexed)
- `connections::Matrix{Float64}`: Adjacency matrix with line capacities (MW)
- `distances::Matrix{Float64}`: Distance matrix (km)
- `s_base::Float64`: System power base (MVA) of the per-unit line data (`ac_power_flow.base_mva`)
- `reactance_per_km::Float64`: Line reactance per km (Ω/km)
- `voltage_level_kv::Float64`: Nominal voltage level (kV)
- `max_angle_diff_rad::Float64`: Maximum voltage angle difference (radians)
- `slack_bus::Int`: Slack bus index (1-indexed in Julia)
- `transference_invest_cost::Vector{Float64}`: Transmission investment cost per node (\$/MW)
- `transference_invest_max::Vector{Float64}`: Maximum transmission investment per node (MW)
- `transmission_lines::Vector{TransmissionLineData}`: Per-line data (empty = legacy adjacency mode)
- `transformers::Vector{TransformerData}`: Transformer branches (empty = none)
- `acdc_converters::Vector{ACDCConverterData}`: AC/DC converter branches (empty = none)
- `freq_converters::Vector{FrequencyConverterData}`: Frequency converter branches (empty = none)
- `default_r_to_x_ratio::Float64`: R/X of a line without a resistance
- `corridor_invest::Dict{Tuple{Int,Int},Tuple{Float64,Float64}}`: investment
  cost (\$/MW) and MW it may gain over the horizon of each corridor (buses
  low→high) with values of its own, an inter-system link. Every other
  corridor takes those of its two ends (`transference_invest_*`). Optional.
- `transference_lead_time::Vector{Int}`: years of construction of the
  transmission investment per bus, the longer of a corridor's two ends
  (`corridor_lead_time`); empty = 0 everywhere. Optional.
- `corridor_lead_time::Dict{Tuple{Int,Int},Int}`: the construction time of the
  corridors of `corridor_invest` that have one. Optional.
- `interfaces::Vector{TransmissionInterface}`: limits on the flow of groups
  of its lines and transformers. Optional.
"""
struct NetworkConfig
    num_nodes::Int
    num_buses::Int
    buses::Vector{BusData}
    bus_to_node::Vector{Int}
    connections::Matrix{Float64}
    distances::Matrix{Float64}
    s_base::Float64
    reactance_per_km::Float64
    voltage_level_kv::Float64
    max_angle_diff_rad::Float64
    slack_bus::Int
    transference_invest_cost::Vector{Float64}
    transference_invest_max::Vector{Float64}
    transmission_lines::Vector{TransmissionLineData}
    transformers::Vector{TransformerData}
    acdc_converters::Vector{ACDCConverterData}
    freq_converters::Vector{FrequencyConverterData}
    default_r_to_x_ratio::Float64       # Default R/X ratio when resistance not specified (0.1)
    corridor_invest::Dict{Tuple{Int,Int},Tuple{Float64,Float64}}
    transference_lead_time::Vector{Int}
    corridor_lead_time::Dict{Tuple{Int,Int},Int}
    interfaces::Vector{TransmissionInterface}
end

# Without interfaces, and without construction times
NetworkConfig(args::Vararg{Any, 21}) = NetworkConfig(args..., TransmissionInterface[])
NetworkConfig(args::Vararg{Any, 19}) =
    NetworkConfig(args..., Int[], Dict{Tuple{Int,Int},Int}())

NetworkConfig(num_nodes, num_buses, buses, bus_to_node, connections, distances, s_base,
              reactance_per_km, voltage_level_kv, max_angle_diff_rad, slack_bus,
              transference_invest_cost, transference_invest_max, transmission_lines,
              transformers, acdc_converters, freq_converters, default_r_to_x_ratio) =
    NetworkConfig(num_nodes, num_buses, buses, bus_to_node, connections, distances, s_base,
                  reactance_per_km, voltage_level_kv, max_angle_diff_rad, slack_bus,
                  transference_invest_cost, transference_invest_max, transmission_lines,
                  transformers, acdc_converters, freq_converters, default_r_to_x_ratio,
                  Dict{Tuple{Int,Int},Tuple{Float64,Float64}}())

"""
    UnitProfile <: AbstractMatrix{Float64}

Hourly profile of a unit, `[step × bus]`: its availability, its reservoir
inflow. It reads as a matrix (`profile[t, b]`, `size(profile)`,
`profile[:, b]`).

A profile that is the same at every bus (a profile file with one column)
holds that column once and answers it for any bus. A unit present at many
buses, or one unit per bus in a system with many buses, would otherwise
carry buses × steps values per unit for steps values of content.

An availability also holds the unit's share in service at each bus (its
`risk_coefficient`, [`in_service`](@ref)), and answers its values × that
share.

- `UnitProfile(matrix)`: one column per bus, as given. A matrix converts to
  this where a profile is expected (the fields of `GeneratorConfig`,
  `BatteryConfig`, `TechnologyConfig`, `BatteryTechnologyConfig`).
- `UnitProfile(column, buses)`: `column` (`[step × 1]`) at each of `buses` buses.

Selecting rows (`profile[rows, :]`) or columns (`profile[:, cols]`) gives a
`UnitProfile` that still holds a single column once.
"""
struct UnitProfile <: AbstractMatrix{Float64}
    # [step × bus]; [step × 1]: the same at every bus; or the distinct columns,
    # each bus's in `column`
    data::Matrix{Float64}
    buses::Int
    share::Vector{Float64}  # factor on every step per bus; empty: 1 at every bus
    column::Vector{Int}     # the column of `data` of each bus; empty: its own, or the only one

    function UnitProfile(data::Matrix{Float64}, buses::Int, share::Vector{Float64} = Float64[],
                         column::Vector{Int} = Int[])
        isempty(column) || (length(column) == buses && all(c -> 1 <= c <= size(data, 2), column)) ||
            throw(DimensionMismatch("a unit profile names one of its columns per bus"))
        !isempty(column) || size(data, 2) == buses || size(data, 2) == 1 ||
            throw(DimensionMismatch("a unit profile has one column or one per bus: " *
                                    "$(size(data, 2)) columns for $(buses) buses"))
        isempty(share) || length(share) == buses ||
            throw(DimensionMismatch("a unit profile has one share per bus: " *
                                    "$(length(share)) shares for $(buses) buses"))
        return new(data, buses, share, column)
    end
end

UnitProfile(data::AbstractMatrix{<:Real}, buses::Integer) =
    UnitProfile(convert(Matrix{Float64}, data), Int(buses))
UnitProfile(data::AbstractMatrix{<:Real}) = UnitProfile(data, size(data, 2))
UnitProfile(profile::UnitProfile) = profile

# A matrix where a profile is expected (a struct's field) is a profile with
# one column per bus
Base.convert(::Type{UnitProfile}, profile::UnitProfile) = profile
Base.convert(::Type{UnitProfile}, data::AbstractMatrix{<:Real}) = UnitProfile(data)

"""
    is_uniform(profile::UnitProfile) -> Bool

Whether `profile` holds one column for every bus.
"""
is_uniform(profile::UnitProfile) = size(profile.data, 2) == 1 && profile.buses != 1

# The column of `data` that bus `b` reads
Base.@propagate_inbounds data_column(profile::UnitProfile, b::Int) =
    size(profile.data, 2) == 1 ? 1 : isempty(profile.column) ? b : profile.column[b]

Base.size(profile::UnitProfile) = (size(profile.data, 1), profile.buses)

Base.@propagate_inbounds function Base.getindex(profile::UnitProfile, t::Int, b::Int)
    @boundscheck checkbounds(profile, t, b)
    v = @inbounds profile.data[t, data_column(profile, b)]
    return isempty(profile.share) ? v : v * @inbounds profile.share[b]
end

Base.getindex(profile::UnitProfile, rows::AbstractVector{<:Integer}, ::Colon) =
    UnitProfile(profile.data[rows, :], profile.buses, profile.share, profile.column)

function Base.getindex(profile::UnitProfile, ::Colon, cols::AbstractVector{<:Integer})
    checkbounds(profile, :, cols)
    share = isempty(profile.share) ? profile.share : profile.share[cols]
    is_uniform(profile) && return UnitProfile(profile.data, length(cols), share)
    isempty(profile.column) || return UnitProfile(profile.data, length(cols), share, profile.column[cols])
    return UnitProfile(profile.data[:, cols], length(cols), share)
end

"""
    in_service(profile::UnitProfile, share) -> UnitProfile

The availability `profile` of a unit whose expected share in service at bus
`b` is `share[b]` (its `risk_coefficient`): every step × that share. The
values of `profile` are not copied.
"""
in_service(profile::UnitProfile, share::Vector{Float64}) =
    all(==(1.0), share) ? profile :
    UnitProfile(profile.data, profile.buses, share, profile.column)

"""
    share_in_service(availability, b) -> Float64

Availability at bus `b`, in every step, of a unit without a profile (an
`availability` of 0 rows): its share in service ([`in_service`](@ref)), 1.0
without one.
"""
share_in_service(::AbstractMatrix, b::Int) = 1.0
share_in_service(availability::UnitProfile, b::Int) =
    isempty(availability.share) ? 1.0 : availability.share[b]


"""
    GeneratorConfig

Generator/technology configuration.

# Fields
- `name::String`: Generator name/identifier
- `type::String`: Technology type ("Renewable", "Non-renewable", "Storage")
- `fuel::String`: Fuel type (e.g., "Solar", "Wind", "Gas", "Diesel")
- `rated_power::Vector{Float64}`: Rated power per node (MW)
- `min_power::Vector{Float64}`: Minimum power as fraction of rated (per node)
- `efficiency_rated::Vector{Float64}`: Efficiency at rated power
- `efficiency_min::Vector{Float64}`: Efficiency at minimum power
- `ramp_up::Vector{Float64}`: Ramp up limit per node (fraction of capacity per hour; a step of resolution_hours may move ramp × resolution_hours, capped at 1; <= 0 = no limit)
- `ramp_down::Vector{Float64}`: Ramp down limit per node (fraction of capacity per hour; a step of resolution_hours may move ramp × resolution_hours, capped at 1; <= 0 = no limit)
- `min_up_time::Vector{Float64}`: Minimum up time per node (hours)
- `min_down_time::Vector{Float64}`: Minimum down time per node (hours)
- `start_up_cost::Vector{Float64}`: Startup cost per node (\$/start)
- `fuel_cost::Vector{Float64}`: Variable fuel cost per node (\$/MWh)
- `fixed_cost::Vector{Float64}`: Fixed O&M cost per node (\$/MW/year of power in service)
- `maintenance_cost::Vector{Float64}`: Maintenance cost per node (\$/MWh)
- `inertia::Vector{Float64}`: Inertia constant H per node (seconds)
- `invest_cost::Vector{Float64}`: Investment cost per node (\$/MW); prices the master's life extension
- `availability::UnitProfile`: Availability [hours × nodes] (a matrix converts)
- `reservable::Bool`: Whether this generator can provide reserves
- `life_time::Vector{Float64}`: Economic lifetime per node (years)
- `initial_age::Vector{Float64}`: Age in the first year per node (years;
    negative: years until the unit enters service)
- `degradation_rate::Vector{Float64}`: Annual degradation rate per node
- `decommissioning_cost::Vector{Float64}`: Decommissioning cost per node (\$/MW)
- `frequency_hz::Float64`: Operating frequency (Hz), default 50.0
- `current_type::String`: Current type ("AC", "DC", or "AC_DC")
- `reservoir_capacity::Vector{Float64}`: Reservoir capacity per node (MWh-eq), 0 = no reservoir
- `reservoir_initial_level::Vector{Float64}`: Reservoir level fraction (0-1) at the start of a dispatched year (the master closes each day at a level of its choice)
- `reservoir_min_level::Vector{Float64}`: Minimum reservoir level fraction (0-1)
- `reservoir_max_level::Vector{Float64}`: Maximum reservoir level fraction (0-1)
- `reservoir_inflow::UnitProfile`: Inflow time series [hours × nodes] (MW-eq; a matrix converts)
- `reservoir_turbine_efficiency::Vector{Float64}`: Water→electricity efficiency (0-1)
- `reservoir_evaporation_rate::Vector{Float64}`: Per-hour evaporation fraction
- `reservoir_pump_capacity::Vector{Float64}`: Pump-back capacity per node (MW), 0 = no pumping
- `reservoir_pump_efficiency::Vector{Float64}`: Pump-back efficiency (0-1)
- `reservoir_spillage_allowed::Bool`: Whether reservoir spillage is permitted
- `reservoir_invest_cost::Vector{Float64}`: Reservoir expansion cost per node (\$/MWh)
- `reservoir_invest_max::Vector{Float64}`: Max reservoir expansion per node (MWh)
- `reservoir_lead_time::Int`: years of construction of a reservoir expansion
  before it enters service, as `lead_time` in `TechnologyConfig`
- `num_units::Vector{Int}`: Identical units the capacity at each bus is made of
  (clustered unit commitment: `min_power`, start-ups and min up/down apply per
  unit of `rated_power / num_units`; `start_up_cost` is per start of all of
  them). Fewer than 1 counts as 1, see [`units_of`](@ref).
"""
struct GeneratorConfig
    name::String
    type::String
    fuel::String
    rated_power::Vector{Float64}
    min_power::Vector{Float64}
    efficiency_rated::Vector{Float64}
    efficiency_min::Vector{Float64}
    ramp_up::Vector{Float64}
    ramp_down::Vector{Float64}
    min_up_time::Vector{Float64}
    min_down_time::Vector{Float64}
    start_up_cost::Vector{Float64}
    fuel_cost::Vector{Float64}
    fixed_cost::Vector{Float64}
    maintenance_cost::Vector{Float64}
    inertia::Vector{Float64}
    invest_cost::Vector{Float64}
    availability::UnitProfile
    reservable::Bool
    life_time::Vector{Float64}
    initial_age::Vector{Float64}
    degradation_rate::Vector{Float64}
    decommissioning_cost::Vector{Float64}
    frequency_hz::Float64
    current_type::String
    # Reservoir hydroelectric (optional — zeros = no reservoir)
    reservoir_capacity::Vector{Float64}
    reservoir_initial_level::Vector{Float64}
    reservoir_min_level::Vector{Float64}
    reservoir_max_level::Vector{Float64}
    reservoir_inflow::UnitProfile
    reservoir_turbine_efficiency::Vector{Float64}
    reservoir_evaporation_rate::Vector{Float64}
    reservoir_pump_capacity::Vector{Float64}
    reservoir_pump_efficiency::Vector{Float64}
    reservoir_spillage_allowed::Bool
    reservoir_invest_cost::Vector{Float64}
    reservoir_invest_max::Vector{Float64}
    risk_coefficient::Vector{Float64}     # Expected share in service per node (0-1), already in `availability`
    # Mandatory minimum release (MW-eq) per node — ecological / minimum
    # environmental flow. Default 0 is neutral. (Minimum stable generation is
    # already handled by the existing `min_power` field.)
    reservoir_min_release::Vector{Float64}
    # Hydraulic cascade. Water released by this reservoir (turbined + spilled)
    # becomes inflow to the reservoir named `cascade_downstream` after
    # `cascade_delay_hours` of travel time. Empty name = terminal reservoir
    # (its release leaves the modelled system). Plant-level (scalar), since the
    # cascade topology links whole hydro plants, not individual nodes.
    cascade_downstream::String
    cascade_delay_hours::Int
    # Head dependence (per node). Power-availability factor at the MINIMUM
    # reservoir level, in (0,1]. 1.0 = no head effect (nameplate power at any
    # level). Below 1.0, available turbine power scales linearly from
    # head_min_factor*rated at the minimum level up to rated at the maximum
    # level — a depleted reservoir means low head means less peak power.
    reservoir_head_min_factor::Vector{Float64}
    # Clustered unit commitment: identical units per bus (1 = one unit)
    num_units::Vector{Int}
    # Years of construction of a reservoir expansion
    reservoir_lead_time::Int
end

# Backward-compatible constructors. The struct grew over time, so older call
# sites pass fewer positional arguments and the newer fields take neutral
# defaults: reservoir_min_release = zeros, cascade_downstream = "" (terminal),
# cascade_delay_hours = 0, reservoir_head_min_factor = ones (no head effect),
# num_units = ones (one unit per bus), reservoir_lead_time = 0.
# Dispatch is by argument count (38 / 39 / 41 / 42 / 43 / full 44).

# 43-arg: through num_units (no construction time).
GeneratorConfig(args::Vararg{Any, 43}) = GeneratorConfig(args..., 0)

# 38-arg: through risk_coefficient.
function GeneratorConfig(
    name, type, fuel, rated_power, min_power, efficiency_rated, efficiency_min,
    ramp_up, ramp_down, min_up_time, min_down_time, start_up_cost, fuel_cost,
    fixed_cost, maintenance_cost, inertia, invest_cost, availability,
    reservable, life_time, initial_age, degradation_rate, decommissioning_cost,
    frequency_hz, current_type, reservoir_capacity, reservoir_initial_level,
    reservoir_min_level, reservoir_max_level, reservoir_inflow,
    reservoir_turbine_efficiency, reservoir_evaporation_rate,
    reservoir_pump_capacity, reservoir_pump_efficiency, reservoir_spillage_allowed,
    reservoir_invest_cost, reservoir_invest_max, risk_coefficient,
)
    n = length(rated_power)
    return GeneratorConfig(
        name, type, fuel, rated_power, min_power, efficiency_rated, efficiency_min,
        ramp_up, ramp_down, min_up_time, min_down_time, start_up_cost, fuel_cost,
        fixed_cost, maintenance_cost, inertia, invest_cost, availability,
        reservable, life_time, initial_age, degradation_rate, decommissioning_cost,
        frequency_hz, current_type, reservoir_capacity, reservoir_initial_level,
        reservoir_min_level, reservoir_max_level, reservoir_inflow,
        reservoir_turbine_efficiency, reservoir_evaporation_rate,
        reservoir_pump_capacity, reservoir_pump_efficiency, reservoir_spillage_allowed,
        reservoir_invest_cost, reservoir_invest_max, risk_coefficient,
        zeros(Float64, n), "", 0, ones(Float64, n),  # min_release, cascade_*, head_min_factor
        ones(Int, n),  # num_units
    )
end

# 39-arg: through reservoir_min_release (cascade + head default to none).
function GeneratorConfig(
    name, type, fuel, rated_power, min_power, efficiency_rated, efficiency_min,
    ramp_up, ramp_down, min_up_time, min_down_time, start_up_cost, fuel_cost,
    fixed_cost, maintenance_cost, inertia, invest_cost, availability,
    reservable, life_time, initial_age, degradation_rate, decommissioning_cost,
    frequency_hz, current_type, reservoir_capacity, reservoir_initial_level,
    reservoir_min_level, reservoir_max_level, reservoir_inflow,
    reservoir_turbine_efficiency, reservoir_evaporation_rate,
    reservoir_pump_capacity, reservoir_pump_efficiency, reservoir_spillage_allowed,
    reservoir_invest_cost, reservoir_invest_max, risk_coefficient,
    reservoir_min_release,
)
    n = length(rated_power)
    return GeneratorConfig(
        name, type, fuel, rated_power, min_power, efficiency_rated, efficiency_min,
        ramp_up, ramp_down, min_up_time, min_down_time, start_up_cost, fuel_cost,
        fixed_cost, maintenance_cost, inertia, invest_cost, availability,
        reservable, life_time, initial_age, degradation_rate, decommissioning_cost,
        frequency_hz, current_type, reservoir_capacity, reservoir_initial_level,
        reservoir_min_level, reservoir_max_level, reservoir_inflow,
        reservoir_turbine_efficiency, reservoir_evaporation_rate,
        reservoir_pump_capacity, reservoir_pump_efficiency, reservoir_spillage_allowed,
        reservoir_invest_cost, reservoir_invest_max, risk_coefficient,
        reservoir_min_release, "", 0, ones(Float64, n),  # cascade_*, head_min_factor
        ones(Int, n),  # num_units
    )
end

# 41-arg: through cascade_delay_hours (head defaults to no effect).
function GeneratorConfig(
    name, type, fuel, rated_power, min_power, efficiency_rated, efficiency_min,
    ramp_up, ramp_down, min_up_time, min_down_time, start_up_cost, fuel_cost,
    fixed_cost, maintenance_cost, inertia, invest_cost, availability,
    reservable, life_time, initial_age, degradation_rate, decommissioning_cost,
    frequency_hz, current_type, reservoir_capacity, reservoir_initial_level,
    reservoir_min_level, reservoir_max_level, reservoir_inflow,
    reservoir_turbine_efficiency, reservoir_evaporation_rate,
    reservoir_pump_capacity, reservoir_pump_efficiency, reservoir_spillage_allowed,
    reservoir_invest_cost, reservoir_invest_max, risk_coefficient,
    reservoir_min_release, cascade_downstream, cascade_delay_hours,
)
    n = length(rated_power)
    return GeneratorConfig(
        name, type, fuel, rated_power, min_power, efficiency_rated, efficiency_min,
        ramp_up, ramp_down, min_up_time, min_down_time, start_up_cost, fuel_cost,
        fixed_cost, maintenance_cost, inertia, invest_cost, availability,
        reservable, life_time, initial_age, degradation_rate, decommissioning_cost,
        frequency_hz, current_type, reservoir_capacity, reservoir_initial_level,
        reservoir_min_level, reservoir_max_level, reservoir_inflow,
        reservoir_turbine_efficiency, reservoir_evaporation_rate,
        reservoir_pump_capacity, reservoir_pump_efficiency, reservoir_spillage_allowed,
        reservoir_invest_cost, reservoir_invest_max, risk_coefficient,
        reservoir_min_release, cascade_downstream, cascade_delay_hours,
        ones(Float64, n),  # reservoir_head_min_factor
        ones(Int, n),  # num_units
    )
end

# 42-arg: through reservoir_head_min_factor (one unit per bus).
function GeneratorConfig(
    name, type, fuel, rated_power, min_power, efficiency_rated, efficiency_min,
    ramp_up, ramp_down, min_up_time, min_down_time, start_up_cost, fuel_cost,
    fixed_cost, maintenance_cost, inertia, invest_cost, availability,
    reservable, life_time, initial_age, degradation_rate, decommissioning_cost,
    frequency_hz, current_type, reservoir_capacity, reservoir_initial_level,
    reservoir_min_level, reservoir_max_level, reservoir_inflow,
    reservoir_turbine_efficiency, reservoir_evaporation_rate,
    reservoir_pump_capacity, reservoir_pump_efficiency, reservoir_spillage_allowed,
    reservoir_invest_cost, reservoir_invest_max, risk_coefficient,
    reservoir_min_release, cascade_downstream, cascade_delay_hours,
    reservoir_head_min_factor,
)
    return GeneratorConfig(
        name, type, fuel, rated_power, min_power, efficiency_rated, efficiency_min,
        ramp_up, ramp_down, min_up_time, min_down_time, start_up_cost, fuel_cost,
        fixed_cost, maintenance_cost, inertia, invest_cost, availability,
        reservable, life_time, initial_age, degradation_rate, decommissioning_cost,
        frequency_hz, current_type, reservoir_capacity, reservoir_initial_level,
        reservoir_min_level, reservoir_max_level, reservoir_inflow,
        reservoir_turbine_efficiency, reservoir_evaporation_rate,
        reservoir_pump_capacity, reservoir_pump_efficiency, reservoir_spillage_allowed,
        reservoir_invest_cost, reservoir_invest_max, risk_coefficient,
        reservoir_min_release, cascade_downstream, cascade_delay_hours,
        reservoir_head_min_factor, ones(Int, length(rated_power)),
    )
end

"""
    units_of(gen, b) -> Int

Identical units generator `gen` has at bus `b` (clustered unit commitment):
`gen.num_units[b]`, at least 1, and 1 where the vector is shorter.
"""
units_of(gen, b::Int) = length(gen.num_units) >= b ? max(1, gen.num_units[b]) : 1

# Fuels of variable renewables (spaces, '_' and '-' removed, lower case):
# weather and ocean resources, and no fuel at all. Water / hydro is variable
# only without a reservoir (run of river).
const VARIABLE_RENEWABLE_FUELS = Set(["sun", "solar", "pv", "solarpv", "photovoltaic",
    "wind", "windonshore", "windoffshore", "onshorewind", "offshorewind",
    "otec", "wave", "tidal", "none", ""])
const HYDRO_FUELS = Set(["water", "hydro", "runofriver"])

"""
    is_variable_renewable(unit, b) -> Bool

Whether generator or technology `unit` is a variable renewable at bus `b`:
type `"Renewable"` and a fuel-less resource whose output follows its
availability profile — sun, wind, ocean (OTEC, wave, tidal), no fuel
(`"None"` or empty), or water / hydro without a reservoir at `b`.

A variable renewable is not committed (no on/off status or start-ups in
unit commitment), holds no reserve, is not counted in generation N-1
and is what curtailment measures. Every other unit, renewable or not
(biomass, biogas, geothermal, reservoir hydro, thermal), is dispatchable:
it holds reserve when `reservable`, and it is committed in unit commitment
unless it is hydro (see [`is_committed`](@ref)). The renewable-energy
share still counts every `"Renewable"` unit.
Mirrored in Python by `esfex.config.schema.is_variable_renewable`.
"""
function is_variable_renewable(unit, b::Int)
    unit.type == "Renewable" || return false
    fuel = fuel_key(unit)
    fuel in VARIABLE_RENEWABLE_FUELS && return true
    fuel in HYDRO_FUELS || return false
    hasproperty(unit, :reservoir_capacity) || return true
    res = unit.reservoir_capacity
    return !(b <= length(res) && res[b] > 0)
end

"""
    fuel_key(unit) -> String

The fuel of `unit` as the fuel sets above spell it: lower case, without
spaces, `_` or `-`.
"""
fuel_key(unit) = replace(lowercase(strip(unit.fuel)), r"[\s_\-]" => "")

"""
    is_committed(unit, b) -> Bool

Whether generator `unit` is committed in unit commitment at bus `b`: it has
an on/off status (`gen_status`), start-ups, a minimum stable output
(`min_power`) and minimum up and down times. Every dispatchable unit is
([`is_variable_renewable`](@ref) is false), but hydro.

Reservoir hydro is dispatchable: it holds reserve and counts in generation
N-1, as a unit that is always online. It has no on/off decision, as in
GenX and PyPSA-Eur, which commit thermal units only: a hydro unit starts
and stops in minutes and its water has no marginal cost, so its status
was a tie the branch and bound could not close (one 48-hour dispatch
went from 37 s to 590 s with nine such units). The
flow it must release at least is the reservoir's `reservoir_min_release`,
met by generating or spilling (GenX's minimum flow), not `min_power`.
Mirrored in Python by `esfex.config.schema.is_committed_unit`.
"""
is_committed(unit, b::Int) =
    !is_variable_renewable(unit, b) && !(fuel_key(unit) in HYDRO_FUELS)

"""
    committed_buses(gen, buses) -> Vector{Int}

The buses of `buses` where generator `gen` is committed in unit commitment
(has `gen_status` / `gen_startup`), see [`is_committed`](@ref).
"""
committed_buses(gen, buses) = [b for b in buses if is_committed(gen, b)]

"""
    BatteryConfig

Battery/storage configuration.

# Fields
- `name::String`: Battery name/identifier
- `capacity::Vector{Float64}`: Energy capacity per node (MWh)
- `max_charge_power::Vector{Float64}`: Maximum charge power per node (MW)
- `max_discharge_power::Vector{Float64}`: Maximum discharge power per node (MW)
- `charge_efficiency::Vector{Float64}`: Charging efficiency (0-1)
- `discharge_efficiency::Vector{Float64}`: Discharging efficiency (0-1)
- `soc_min::Vector{Float64}`: Minimum SOC as fraction (0-1)
- `soc_max::Vector{Float64}`: Maximum SOC as fraction (0-1)
- `soc_initial::Vector{Float64}`: SOC as fraction (0-1) at the start of a dispatched year (the master closes each day at a level of its choice)
- `self_discharge::Vector{Float64}`: Self-discharge rate per hour
- `invest_cost_power::Vector{Float64}`: Power investment cost (\$/MW); prices the master's life extension
- `invest_max_power::Vector{Float64}`: Power (MW) > 0 places the battery at a bus in the master's representative days
- `life_time::Vector{Float64}`: Economic lifetime per node (years)
- `initial_age::Vector{Float64}`: Age in the first year per node (years;
    negative: years until the unit enters service)
- `decommissioning_cost::Vector{Float64}`: Decommissioning cost per node (\$/MW)
- `min_duration_hours::Float64`: Minimum energy-to-power ratio (hours)
- `max_duration_hours::Float64`: Maximum energy-to-power ratio (hours)
- `maintenance_cost::Vector{Float64}`: Maintenance cost per node (\$/MWh throughput)
- `inertia::Vector{Float64}`: Inertia constant per node (seconds) - for synthetic inertia contribution
- `spillage::Bool`: Whether spillage is allowed for this battery (release energy without grid injection)
- `current_type::String`: Current type ("AC" or "DC")
- `degradation_rate::Vector{Float64}`: Age-based capacity degradation rate per node
- `throughput_degradation_cost::Vector{Float64}`: Cycling wear cost per MWh discharged
- `risk_coefficient::Vector{Float64}`: Expected share in service per node (0-1), already in `availability`
- `ramp_up::Vector{Float64}`: Fraction of the rated charge/discharge power by
  which charging or discharging may rise per hour (× the step length; 0 = no limit)
- `ramp_down::Vector{Float64}`: Same for a fall in charging or discharging power
- `fixed_cost::Vector{Float64}`: Fixed O&M per MW of discharge power per year
- `reservable::Bool`: Whether the battery's headroom counts towards reserves
- `availability::UnitProfile`: Factor on the charge and discharge power
  limits, `[step × bus]`; a 0-row matrix means fully available
- `inter_period_linking::Bool`: With the master's `tsam_inter_period_linking`,
  whether its level runs through the days of the year (true) or each TSAM
  period closes on itself
"""
struct BatteryConfig
    name::String
    capacity::Vector{Float64}
    max_charge_power::Vector{Float64}
    max_discharge_power::Vector{Float64}
    charge_efficiency::Vector{Float64}
    discharge_efficiency::Vector{Float64}
    soc_min::Vector{Float64}
    soc_max::Vector{Float64}
    soc_initial::Vector{Float64}
    self_discharge::Vector{Float64}
    invest_cost_power::Vector{Float64}
    invest_max_power::Vector{Float64}
    life_time::Vector{Float64}
    initial_age::Vector{Float64}
    decommissioning_cost::Vector{Float64}
    min_duration_hours::Float64
    max_duration_hours::Float64
    maintenance_cost::Vector{Float64}  # Matches Python legacy batteries[bat]['maintenance_cost'][node]
    inertia::Vector{Float64}  # Matches Python legacy batteries[bat]['inertia'][node]
    spillage::Bool  # Matches Python legacy batteries[bat].get('spillage', False)
    current_type::String  # "AC" or "DC"
    degradation_rate::Vector{Float64}  # Age-based capacity degradation rate per node
    throughput_degradation_cost::Vector{Float64}  # $/MWh discharged — cycling wear cost
    risk_coefficient::Vector{Float64}  # Expected share in service per node (0-1), already in `availability`
    ramp_up::Vector{Float64}       # fraction of rated power per hour, 0 = no limit
    ramp_down::Vector{Float64}
    fixed_cost::Vector{Float64}    # per MW of discharge power per year
    reservable::Bool
    availability::UnitProfile  # [step × bus]; 0 rows = always 1.0
    inter_period_linking::Bool  # its level links the TSAM periods
end

# Without inter_period_linking: linked
BatteryConfig(args::Vararg{Any, 29}) = BatteryConfig(args..., true)

# Without the operating fields added later: no ramp limit, no fixed cost,
# reservable, fully available.
function BatteryConfig(
    name, capacity, max_charge_power, max_discharge_power, charge_efficiency,
    discharge_efficiency, soc_min, soc_max, soc_initial, self_discharge,
    invest_cost_power, invest_max_power,
    life_time, initial_age, decommissioning_cost, min_duration_hours,
    max_duration_hours, maintenance_cost, inertia, spillage, current_type,
    degradation_rate, throughput_degradation_cost, risk_coefficient,
)
    n = length(capacity)
    return BatteryConfig(
        name, capacity, max_charge_power, max_discharge_power, charge_efficiency,
        discharge_efficiency, soc_min, soc_max, soc_initial, self_discharge,
        invest_cost_power, invest_max_power,
        life_time, initial_age, decommissioning_cost, min_duration_hours,
        max_duration_hours, maintenance_cost, inertia, spillage, current_type,
        degradation_rate, throughput_degradation_cost, risk_coefficient,
        zeros(Float64, n), zeros(Float64, n), zeros(Float64, n), true,
        zeros(Float64, 0, n),
    )
end

"""
    is_renewable_unit(unit) -> Bool

The one rule for what counts as renewable generation in an RE share
(dispatch result and target, master, Benders, stochastic, MGA, runner,
HDF5): a generator or candidate technology of type "Renewable" (wind, solar,
hydro, biomass… as the case declares them). Battery discharge never counts,
as renewable or as generation: a battery may charge from fossil units. The
RE share is renewable generation over total generation (all generators and
technologies) and, for a system linked to others, what it takes from them
less what it sends (`system_net_imports`). 100 % means no fossil generation
in a system on its own.
"""
is_renewable_unit(unit) = unit.type == "Renewable"

"""
    storage_availability(availability, t, b) -> Float64

Factor on a battery's (or battery technology's) charge and discharge power
at step `t` and bus `b`: `availability[t, b]`, or its share in service (1.0
without hazard risk) when the unit has no profile (0-row matrix).
"""
storage_availability(availability::AbstractMatrix, t::Int, b::Int) =
    size(availability, 1) == 0 ? share_in_service(availability, b) : availability[t, b]

"""
    storage_ramp_limit(ramp, tres, power) -> Union{Nothing, Any}

Largest change of a battery's charge or of its discharge power over one step
of `tres` hours: `min(1, ramp × tres) × power`, or `nothing` (no limit) when
`ramp ≤ 0` or `ramp × tres ≥ 1`, since charge and discharge each stay within
`[0, power]` anyway.
"""
function storage_ramp_limit(ramp::Real, tres::Real, power)
    (ramp <= 0 || ramp * tres >= 1) && return nothing
    return ramp * tres * power
end

# =============================================================================
# Candidate Technology Structs (for per-technology investment in MasterProblem)
# =============================================================================

"""
    TechnologyConfig

Candidate generation technology for new investment.
Unlike GeneratorConfig (existing physical units), technologies define
what CAN be built. The master problem creates investment variables per-technology,
not per-generator.

# Fields
- `name::String`: Technology name (e.g., "Solar PV", "Wind")
- `type::String`: "Renewable" or "Non-renewable"
- `fuel::String`: Fuel type (e.g., "Solar", "Wind", "Gas")
- `invest_cost::Vector{Float64}`: Investment cost per bus (\$/MW)
- `invest_max::Vector{Float64}`: Maximum investment per bus (MW)
- `availability::UnitProfile`: Availability [hours × buses] (a matrix converts)
- `lead_time::Int`: whole years of construction before a build enters service
  (0 = in the year it is decided): the earliest year it can enter
  (`build_starts`), the years its cost is spent in (`outlay_years`) and the
  interest on that money (`construction_interest_factor`)
- Other fields mirror GeneratorConfig for operational dispatch
"""
struct TechnologyConfig
    name::String
    type::String
    fuel::String
    invest_cost::Vector{Float64}
    invest_max::Vector{Float64}
    availability::UnitProfile
    eff_at_rated::Vector{Float64}
    eff_at_min::Vector{Float64}
    ramp_up::Vector{Float64}
    ramp_down::Vector{Float64}
    min_up_time::Vector{Float64}
    min_down_time::Vector{Float64}
    min_power::Vector{Float64}
    fuel_cost::Vector{Float64}
    fixed_cost::Vector{Float64}    # per MW of power in service per year
    maintenance_cost::Vector{Float64}
    start_up_cost::Vector{Float64}
    inertia::Vector{Float64}
    life_time::Vector{Float64}
    degradation_rate::Vector{Float64}
    decommissioning_cost::Vector{Float64}
    frequency_hz::Float64
    current_type::String
    reservable::Bool
    risk_coefficient::Vector{Float64}  # Expected share in service per node (0-1), already in `availability`
    lead_time::Int  # years of construction before a build enters service
end

# Without a construction time
TechnologyConfig(args::Vararg{Any, 25}) = TechnologyConfig(args..., 0)

"""
    BatteryTechnologyConfig

Candidate battery/storage technology for new investment.

# Fields
- `name::String`: Technology name (e.g., "Lithium-Ion")
- Investment: cost and max per bus for power (MW) and capacity (MWh)
- Duration: min/max energy-to-power ratio
- Performance: charge/discharge efficiency, degradation
- `lead_time::Int`: whole years of construction before a build enters
  service, as in `TechnologyConfig`
"""
struct BatteryTechnologyConfig
    name::String
    invest_cost_power::Vector{Float64}
    invest_cost_capacity::Vector{Float64}
    invest_max_power::Vector{Float64}
    invest_max_capacity::Vector{Float64}
    min_duration_hours::Float64
    max_duration_hours::Float64
    charge_efficiency::Vector{Float64}
    discharge_efficiency::Vector{Float64}
    degradation_rate::Vector{Float64}
    life_time::Vector{Float64}
    soc_initial::Vector{Float64}
    soc_min::Vector{Float64}
    soc_max::Vector{Float64}
    maintenance_cost::Vector{Float64}
    inertia::Vector{Float64}
    throughput_degradation_cost::Vector{Float64}
    spillage::Bool
    current_type::String
    decommissioning_cost::Vector{Float64}
    risk_coefficient::Vector{Float64}  # Expected share in service per node (0-1), already in `availability`
    # Operating fields of the batteries it builds (see BatteryConfig)
    ramp_up::Vector{Float64}
    ramp_down::Vector{Float64}
    fixed_cost::Vector{Float64}    # per MW of power built per year
    reservable::Bool
    availability::UnitProfile  # [step × bus]; 0 rows = always 1.0
    inter_period_linking::Bool  # its level links the TSAM periods
    lead_time::Int  # years of construction before a build enters service
end

# Without a construction time
BatteryTechnologyConfig(args::Vararg{Any, 27}) = BatteryTechnologyConfig(args..., 0)

# Without inter_period_linking: linked
BatteryTechnologyConfig(args::Vararg{Any, 26}) = BatteryTechnologyConfig(args..., true)

# Without the operating fields added later (see BatteryConfig)
function BatteryTechnologyConfig(
    name, invest_cost_power, invest_cost_capacity, invest_max_power,
    invest_max_capacity, min_duration_hours, max_duration_hours,
    charge_efficiency, discharge_efficiency, degradation_rate, life_time,
    soc_initial, soc_min, soc_max, maintenance_cost, inertia,
    throughput_degradation_cost, spillage, current_type, decommissioning_cost,
    risk_coefficient,
)
    n = length(invest_cost_power)
    return BatteryTechnologyConfig(
        name, invest_cost_power, invest_cost_capacity, invest_max_power,
        invest_max_capacity, min_duration_hours, max_duration_hours,
        charge_efficiency, discharge_efficiency, degradation_rate, life_time,
        soc_initial, soc_min, soc_max, maintenance_cost, inertia,
        throughput_degradation_cost, spillage, current_type, decommissioning_cost,
        risk_coefficient,
        zeros(Float64, n), zeros(Float64, n), zeros(Float64, n), true,
        zeros(Float64, 0, n),
    )
end

"""
    TemporalConfig

Temporal configuration for simulation.

# Fields
- `hours::Int`: Total simulation hours
- `resolution_hours::Int`: Time step resolution (hours)
- `rolling_horizon_hours::Int`: Rolling horizon window size (hours)
- `overlap_hours::Int`: Overlap between windows (hours)
- `investment_resolution::Int`: Investment decision resolution (hours)
- `primary_energy_resolution::Int`: Primary energy model resolution (hours)
- `battery_soc_resolution::Int`: Points per day for battery SOC upscaling (Python: 6)
- `ev_resolution::Int`: Points per day for EV upscaling (Python: 6)
- `reserve_resolution::Int`: Blocks per day for reserve upscaling (Python: 4)
"""
struct TemporalConfig
    hours::Int
    resolution_hours::Int
    rolling_horizon_hours::Int
    overlap_hours::Int
    investment_resolution::Int
    primary_energy_resolution::Int
    battery_soc_resolution::Int
    ev_resolution::Int
    reserve_resolution::Int
end

"""
    PenaltyConfig

Penalty costs for constraint violations.

# Fields
- `loss_of_load::Float64`: Value of lost load (\$/MWh)
- `curtailment::Float64`: Curtailment penalty (\$/MWh)
- `loss_of_reserve_static::Float64`: Static reserve shortage penalty (\$/MW)
- `loss_of_reserve_dynamic::Float64`: Dynamic reserve shortage penalty (\$/MW)
- `co2_cost::Float64`: CO2 emission cost (\$/tonne)
"""
struct PenaltyConfig
    loss_of_load::Float64
    curtailment::Float64
    loss_of_reserve_static::Float64
    loss_of_reserve_dynamic::Float64
    co2_cost::Float64
end

"""
    TargetConfig

System targets and constraints.

# Fields
- `re_penetration_target::Float64`: RE share target (fraction 0-1 of the total generation, and of the net imports from other systems, that is renewable, `is_renewable_unit`)
- `co2_budget::Float64`: CO2 budget (tonnes)
- `inertia_limit::Float64`: Minimum system inertia (MWs)
"""
struct TargetConfig
    re_penetration_target::Float64
    co2_budget::Float64
    inertia_limit::Float64
end

"""
    SolverSettings

Solver configuration.

# Fields
- `threads::Int`: Number of solver threads
- `time_limit::Float64`: Maximum solve time (seconds)
- `gap::Float64`: MIP optimality gap tolerance
- `verbose::Bool`: Enable solver output
"""
struct SolverSettings
    threads::Int
    time_limit::Float64
    gap::Float64
    verbose::Bool
end

# =============================================================================
# Electric Vehicle Types (must be before PowerSystemInput)
# =============================================================================

"""
    EVConfig

Configuration for electric vehicle fleet at a node.

# Fields
- `num_vehicles::Vector{Float64}`: Number of vehicles per node
- `battery_capacity_kwh::Float64`: Battery capacity per vehicle (kWh)
- `max_charge_power_kw::Float64`: Maximum charging power per vehicle (kW)
- `max_discharge_power_kw::Float64`: Maximum V2G discharge power per vehicle (kW)
- `charge_efficiency::Float64`: Charging efficiency (0-1)
- `discharge_efficiency::Float64`: V2G discharge efficiency (0-1)
- `min_soc::Float64`: Minimum SOC fraction (0-1)
- `max_soc::Float64`: Maximum SOC fraction (0-1)
- `target_soc::Float64`: Target SOC at end of day (0-1)
- `availability_profile::Matrix{Float64}`: Fraction of vehicles available [hour, node]
- `driving_consumption_profile::Matrix{Float64}`: Driving energy drawn from the fleet battery [hour, node] (MWh)
- `v2g_compensation::Float64`: Payment to owners for V2G energy (\$/MWh); reported, not part of the system cost
- `loss_penalty::Float64`: Penalty for driving energy the fleet cannot supply (\$/MWh)
- `initial_soc::Vector{Float64}`: Initial SOC per node (MWh)
"""
struct EVConfig
    num_vehicles::Vector{Float64}
    battery_capacity_kwh::Float64
    max_charge_power_kw::Float64
    max_discharge_power_kw::Float64
    charge_efficiency::Float64
    discharge_efficiency::Float64
    min_soc::Float64
    max_soc::Float64
    target_soc::Float64
    availability_profile::Matrix{Float64}
    driving_consumption_profile::Matrix{Float64}
    v2g_compensation::Float64
    loss_penalty::Float64
    initial_soc::Vector{Float64}  # Initial SOC per node (MWh)
end

"""
    EVVariables

Container for EV decision variables.
"""
mutable struct EVVariables
    # Charging power (node × hour)
    charging::Matrix{VariableRef}
    # V2G discharge power (node × hour)
    v2g::Matrix{VariableRef}
    # State of charge (node × hour+1)
    soc::Matrix{VariableRef}
    # SOC loss/violation (node × hour)
    loss::Matrix{VariableRef}
end

"""
    EVResult

Solution output from EV model.
"""
struct EVResult
    charging::Matrix{Float64}
    v2g::Matrix{Float64}
    soc::Matrix{Float64}
    loss::Matrix{Float64}
    total_charging::Float64
    total_v2g::Float64
    total_loss::Float64
end

# =============================================================================
# Electrolyzer Types (must be before PowerSystemInput)
# =============================================================================

"""
    ElectrolyzerConfig

Configuration for electrolyzer/hydrogen production system.

# Fields
- `rated_power::Vector{Float64}`: Existing rated power per node (MW)
- `eff_at_rated::Vector{Float64}`: Efficiency at rated power (kWh_e/kg_H2)
- `eff_at_min::Vector{Float64}`: Efficiency at minimum power
- `energy_per_kg_h2::Float64`: Specific energy consumption (kWh/kg H2)
- `ramp_up::Vector{Float64}`: Ramp up rate (fraction/hour)
- `ramp_down::Vector{Float64}`: Ramp down rate (fraction/hour)
- `invest_cost::Vector{Float64}`: Investment cost (\$/MW)
- `invest_max_power::Vector{Float64}`: Maximum investment per node (MW)
- `fixed_cost::Vector{Float64}`: Fixed O&M cost (\$/MW·year of rated power)
- `variable_cost::Vector{Float64}`: Variable cost (\$/MWh)
- `water_cost::Float64`: Water cost (\$/kg H2)
- `life_time::Vector{Float64}`: Economic lifetime per node (years)
- `lead_time::Int`: years of construction before a build enters service, as
  in `TechnologyConfig`
"""
struct ElectrolyzerConfig
    rated_power::Vector{Float64}
    eff_at_rated::Vector{Float64}
    eff_at_min::Vector{Float64}
    energy_per_kg_h2::Float64
    ramp_up::Vector{Float64}
    ramp_down::Vector{Float64}
    invest_cost::Vector{Float64}
    invest_max_power::Vector{Float64}
    fixed_cost::Vector{Float64}
    variable_cost::Vector{Float64}
    water_cost::Float64
    life_time::Vector{Float64}
    lead_time::Int  # years of construction before a build enters service
end

# Without a construction time
ElectrolyzerConfig(args::Vararg{Any, 12}) = ElectrolyzerConfig(args..., 0)

"""
    electrolyzer_h2_per_mwh(ec::ElectrolyzerConfig, i::Int) -> Float64

Hydrogen produced per MWh drawn at index `i` (kg/MWh):
1000 × mean(eff_at_rated, eff_at_min) / energy_per_kg_h2. Shared by the
primary-energy hydrogen balance and the dispatch results.
"""
function electrolyzer_h2_per_mwh(ec::ElectrolyzerConfig, i::Int)
    ec.energy_per_kg_h2 > 0 || return 0.0
    avg_eff = (ec.eff_at_rated[i] + ec.eff_at_min[i]) / 2.0
    return 1000.0 * avg_eff / ec.energy_per_kg_h2
end

"""
    ElectrolyzerVariables

Container for electrolyzer decision variables.
"""
mutable struct ElectrolyzerVariables
    # Investment (node)
    investment::Vector{VariableRef}
    # Operational (node × hour)
    power::Matrix{VariableRef}
    h2_production::Matrix{VariableRef}
end

"""
    ElectrolyzerResult

Solution output from the electrolyzer model.
"""
struct ElectrolyzerResult
    # Investment decisions (MW per node)
    investment::Vector{Float64}
    # Operational results (node × hour)
    power::Matrix{Float64}
    h2_production::Matrix{Float64}
    # Totals
    total_investment::Float64
    total_h2_produced::Float64
    total_power_consumed::Float64
end

# =============================================================================
# PowerSystem Input (Complete Configuration)
# =============================================================================

"""
    PowerSystemInput

Complete input configuration for the PowerSystem optimization model.

This struct contains all configuration needed to build and solve the
operational dispatch or unit commitment problem.

# Fields
## System Identification
- `name::String`: System name/identifier
- `year::Int`: Simulation year
- `base_year::Int`: Base year for calculations

## Network
- `network::NetworkConfig`: Network topology and parameters

## Units
- `generators::Vector{GeneratorConfig}`: Generator configurations
- `batteries::Vector{BatteryConfig}`: Battery configurations

## Demand
- `demand::Matrix{Float64}`: Demand matrix [hours × nodes] (MW)
- `sectoral_demand::Dict{String, Matrix{Float64}}`: Demand by sector

## Temporal
- `temporal::TemporalConfig`: Time configuration

## Penalties
- `penalties::PenaltyConfig`: Penalty costs for violations

## Targets
- `targets::TargetConfig`: System targets (RE penetration, CO2, etc.)

## Mode
- `mode::String`: Operation mode ("development", "unit_commitment", "economic_dispatch")

## Solver
- `solver::SolverSettings`: Solver configuration

## Optional: CO2 factors by fuel
- `fuel_co2::Dict{String, Float64}`: CO2 emission factors (tonnes per MWh of fuel; divided by each unit's rated efficiency)
"""

# =============================================================================
# Cost Curve (Bidding/Offer Curve) Segment
# =============================================================================

"""
    CostSegment

A single segment in a piecewise-linear (PWL) cost/bidding curve.

- `fraction`: Fraction of total capacity (Pmax) covered by this segment (0-1).
              All segments for a generator must sum to 1.0.
- `marginal_cost`: Marginal cost for energy dispatched in this segment (dollars/MWh).
"""
struct CostSegment
    fraction::Float64
    marginal_cost::Float64
end

"""
    CO2BudgetGroup

An annual CO2 budget over a set of nodes. A merged multi-system run has one
per system, so each system is held to its own budget and pays its own
violation penalty.

# Fields
- `name::String`: System name (used in the constraint name).
- `nodes::Vector{Int}`: 1-indexed nodes whose generators count against the budget.
- `budget::Float64`: Annual budget (t CO2). `Inf` or `<= 0` = no budget.
- `violation_penalty::Float64`: Cost per tonne over budget (\$/t).
"""
struct CO2BudgetGroup
    name::String
    nodes::Vector{Int}
    budget::Float64
    violation_penalty::Float64
end

"""
    NodeData

What each system of a merged run sets for itself, as values per node: its
penalties and prices (`penalties`, by their name in the configuration, e.g.
`:co2_cost`) and the data of its fuels (`fuels[:price_base]["LNG"]`; also
`:price_growth_rate` and `:emission_factor`). Only what differs between the
systems is here: the rest is the input's one value ([`node_penalty`](@ref),
[`node_fuel`](@ref)).
"""
struct NodeData
    penalties::Dict{Symbol, Vector{Float64}}
    fuels::Dict{Symbol, Dict{String, Vector{Float64}}}
end
NodeData() = NodeData(Dict{Symbol, Vector{Float64}}(), Dict{Symbol, Dict{String, Vector{Float64}}}())

"""
    node_penalty(input, name, value, n) -> Float64

Penalty or price `name` (`NodeData`) at node `n`; `value`, the input's own,
where every system has the same.
"""
function node_penalty(input, name::Symbol, value::Real, n::Int)::Float64
    own = get(input.node_data.penalties, name, nothing)
    return own === nothing ? value : own[n]
end

"""
    area_penalty(input, name, value, nodes) -> Float64

Price of a shortfall that several `nodes` share: the highest of theirs.
"""
area_penalty(input, name::Symbol, value::Real, nodes) =
    maximum(node_penalty(input, name, value, n) for n in nodes)

"""
    node_fuel(data::NodeData, field, fuel, value, n) -> Float64

`field` of `fuel` at node `n`; `value` where every system has the same.
"""
function node_fuel(data::NodeData, field::Symbol, fuel::AbstractString, value::Real, n::Int)::Float64
    by_fuel = get(data.fuels, field, nothing)
    own = by_fuel === nothing ? nothing : get(by_fuel, fuel, nothing)
    return own === nothing ? value : own[n]
end

"""
    scale_node_penalties(data::NodeData, factors) -> NodeData

`data` with each penalty of `factors` (`name => factor`) multiplied, as a
stochastic scenario does with the input's own.
"""
scale_node_penalties(data::NodeData, factors) = NodeData(
    Dict{Symbol, Vector{Float64}}(k => v .* get(factors, k, 1.0) for (k, v) in data.penalties),
    data.fuels)

struct PowerSystemInput
    # System identification
    name::String
    year::Int
    base_year::Int

    # Network
    network::NetworkConfig

    # Units
    generators::Vector{GeneratorConfig}
    batteries::Vector{BatteryConfig}

    # Demand (hours × nodes)
    demand::Matrix{Float64}
    sectoral_demand::Dict{String, Matrix{Float64}}

    # Temporal
    temporal::TemporalConfig

    # Penalties (expanded for clarity)
    loss_of_load_penalty::Float64
    loss_of_reserve_static::Float64
    loss_of_reserve_dynamic::Float64
    co2_cost::Float64
    curtailment_cost::Float64           # $/MWh — penalty for spilled RE energy

    # Targets
    re_penetration_target::Float64
    co2_budget::Float64
    inertia_limit::Float64

    # Mode
    mode::String

    # Solver settings
    solver_name::String
    threads::Int
    time_limit::Float64
    gap::Float64
    verbose::Bool
    solver_options::Dict{String, Any}

    # Optional CO2 factors
    fuel_co2::Dict{String, Float64}

    # EV configuration (optional)
    ev_config::Union{EVConfig, Nothing}

    # Electrolyzers (each one per-bus arrays); empty = none
    electrolyzers::Vector{ElectrolyzerConfig}

    # Sectoral load criticality weights for load shedding penalty
    sectoral_criticality::Dict{String, Float64}

    # Demand shifting of flexible sectors: how far (hours) and how much
    # (fraction of the sector's demand per step) demand can move.
    # Sectors absent from these dicts are not shifted.
    sectoral_delay_tolerance::Dict{String, Int}
    sectoral_flexibility_ratio::Dict{String, Float64}

    # Hourly inertia limit vector (if empty, use scalar inertia_limit)
    inertia_limit_hourly::Vector{Float64}

    # Inertia penalty for loss of inertia
    loss_of_inertia_penalty::Float64

    # N-1 Security parameters (matches Python legacy power_system.py lines 55-61)
    n1_security_enabled::Bool
    n1_transmission_enabled::Bool
    n1_generation_enabled::Bool
    n1_transmission_reserve_factor::Float64  # Fraction of capacity usable under N-1 (e.g., 0.7)
    n1_generation_reserve_type::String  # "largest_unit" or "percentage"
    n1_generation_reserve_percentage::Float64  # Used if reserve_type == "percentage"
    n1_scopf_enabled::Bool                    # Use SCOPF instead of preventive N-1
    n1_corrective_enabled::Bool               # Allow corrective actions (battery response)

    # Rooftop solar generation (hours × nodes) - optional
    rooftop_generation::Union{Matrix{Float64}, Nothing}

    # Units online in the steps before a rolling window, [gen × bus × step],
    # the last one just before the window. No steps = every unit off.
    generator_status_before::Array{Float64, 3}

    # Last-timestep generator output from previous rolling window (MW).
    # Empty Dict = no boundary; ramp constraint at t=1 is then relaxed
    # (preserves legacy behaviour). Populated when present:
    # Dict{gen_idx => Dict{bus_idx => MW}}.
    generator_output_prev::Dict{Int, Dict{Int, Float64}}

    # Last-timestep reservoir level from previous rolling window (MWh-eq).
    # Empty Dict = no boundary; reservoir uses configured initial fraction.
    # Populated when present: Dict{gen_idx => Dict{bus_idx => MWh}}.
    reservoir_level_prev::Dict{Int, Dict{Int, Float64}}
    # Lowest reservoir level at the end of this window (MWh-eq), from the
    # year's mid-term schedule: Dict{gen_idx => Dict{bus_idx => MWh}}. Soft:
    # the shortfall is priced. `nothing` = no schedule, the reservoir is
    # cyclic within the window (end level within soc_end_tolerance of its start).
    reservoir_level_end_min::Union{Nothing, Dict{Int, Dict{Int, Float64}}}
    # Battery SOC at the start of this window from the previous one (MWh).
    # Empty = no boundary; batteries use soc_initial × capacity.
    # Dict{bat_idx => Dict{bus_idx => MWh}}.
    battery_soc_prev::Dict{Int, Dict{Int, Float64}}
    # Battery discharge and charge power at the last step of the previous
    # window (MW), for the ramp limits at t=1. Empty = no boundary.
    battery_discharge_prev::Dict{Int, Dict{Int, Float64}}
    battery_charge_prev::Dict{Int, Dict{Int, Float64}}

    # Electricity price vector (hourly) - for spillage cost calculation
    # Matches Python legacy self.electricity_price[t] (line 1763)
    electricity_price::Vector{Float64}

    # Penalty coefficients from config (instead of deriving from VOLL)
    fre_penetration_penalty::Float64
    rooftop_curtailment_penalty::Float64
    co2_budget_violation_penalty::Float64

    # Reserve requirements per bus from config
    reserve_static_requirement::Dict{Int, Float64}
    reserve_dynamic_requirement::Dict{Int, Float64}
    # Hours for which the reserve a battery holds at each node must have
    # stored energy behind it (`reserve_duration`); a node without an entry,
    # 1 hour; 0, no energy required (`battery_upward_reserve!`)
    reserve_duration::Dict{Int, Float64}

    # Configurable parameters (previously hardcoded)
    soc_end_tolerance::Float64              # Battery end-of-horizon SOC tolerance (±fraction)
    cyclic_end_soc::Bool                    # If true, force end-of-window SOC == initial (cyclic)
    bat_soc_end_min::Dict{Int, Dict{Int, Float64}}  # Soft floor on end-of-window SOC (MWh) [battery][bus]; empty = none
    bat_soc_end_min_cyclic::Bool            # Soft floor = the window's own initial SOC (single-window year)
    bat_soc_end_penalty::Float64            # Cost per MWh below the floor; <= 0 → 10% of VOLL per time step
    min_cycling_ratio::Float64              # Min battery cycling as fraction of capacity
    min_cycling_period_days::Float64        # Period for min cycling calculation (days)
    reserve_static_default_ratio::Float64   # Default static reserve as fraction of demand
    demand_shift_cost_rate::Float64         # Cost rate per hour of shift distance
    dynamic_reserve_contribution::Float64   # Fraction of rated_power for dynamic reserve

    # Hours in this year (always 8760: leap years are modelled as 8760 h)
    hours_per_year::Int

    # Losses of the lines in the DC power flow: "none", "linear", "pwl" or
    # "quadratic" (line_losses.jl)
    loss_model::String
    # Error tolerance (MW) of the segments of the "pwl" model
    pwl_loss_tolerance_mw::Float64

    # Bidding/offer cost curves: gen_index => Dict{bus_index => Vector{CostSegment}}
    # Only populated for generators whose curve changes their price (several
    # blocks, or one block priced away from fuel_cost); a single block prices
    # the output at its own marginal cost. Empty otherwise → zero overhead.
    gen_cost_curves::Dict{Int, Dict{Int, Vector{CostSegment}}}
    bat_cost_curves::Dict{Int, Dict{Int, Vector{CostSegment}}}

    # ACOPF configuration
    # Power flow mode: "dcopf", "dcopf_ac_verify", "acopf_soc", "acopf_qc",
    #                  "acopf_sdp", "acopf_polar", "acopf_rect"
    power_flow_mode::String
    acopf_base_mva::Float64            # Base MVA for ACOPF (100.0)
    acopf_v_min::Float64               # Min voltage p.u. (0.9)
    acopf_v_max::Float64               # Max voltage p.u. (1.1)
    acopf_default_power_factor::Float64 # Default PF for Q limit estimation (0.85)
    acopf_load_power_factor::Float64   # Load PF for reactive demand (0.9)
    acopf_q_slack_penalty::Float64     # Q slack penalty $/MVAr (100.0)
    acopf_min_reactance_pu::Float64    # Min reactance clamp (0.01)
    acopf_tap_ratio_min::Float64       # Tap ratio lower bound (0.5)
    acopf_tap_ratio_max::Float64       # Tap ratio upper bound (2.0)
    acopf_q_min_ratio::Float64         # Q_min = -ratio × Q_max (0.5)
    # Reactive power limits: gen_idx → Vector{Float64} per node (MVAr)
    gen_q_limits::Dict{Int, Vector{Float64}}      # Q_max per gen
    gen_q_limits_min::Dict{Int, Vector{Float64}}   # Q_min per gen

    # Deterministic scheduled interruptions (Capa 1). Keyed by element category:
    #  - position-indexed elements (e.g. "battery") ⇒ [n_elements × hours] Matrix
    #  - id-addressed elements (e.g. "line", multi-stage filtered) ⇒
    #    Dict{String, Vector{Float64}} (element_id → hourly factor)
    # Values are in [0,1] (1.0 = no outage). Empty/missing ⇒ no masking (identical
    # model). Generators fold their outage into `availability` instead.
    outage_masks::Dict{String, Any}

    # Per-system CO2 budgets of a merged multi-system run. Empty = one budget
    # over all nodes from `co2_budget` / `co2_budget_violation_penalty`.
    co2_budget_groups::Vector{CO2BudgetGroup}

    # RE target of each system of a merged multi-system run, in the order of
    # `co2_budget_groups` (which holds each system's nodes): one target row
    # per system, as in the master. Empty = `re_penetration_target` over all
    # nodes.
    re_penetration_targets::Vector{Float64}

    # First and last step of each stretch the RE target is held over
    # (`add_renewable_constraint!`). Empty = the whole model, as a dispatch
    # window. The year's mid-term run holds it over the steps of each
    # rolling window, look-ahead included, as the windows will
    re_target_ranges::Vector{Tuple{Int, Int}}

    # What each system of a merged run sets for itself, per node
    node_data::NodeData
end

# Constructor with sensible defaults
function PowerSystemInput(;
    name::String,
    year::Int,
    base_year::Int = year,
    network::NetworkConfig,
    generators::Vector{GeneratorConfig},
    batteries::Vector{BatteryConfig},
    demand::Matrix{Float64},
    sectoral_demand::Dict{String, Matrix{Float64}} = Dict{String, Matrix{Float64}}(),
    temporal::TemporalConfig,
    loss_of_load_penalty::Float64 = 1.0e4,
    loss_of_reserve_static::Float64 = 1.0e4,
    loss_of_reserve_dynamic::Float64 = 1.0e4,
    co2_cost::Float64 = 0.0,
    curtailment_cost::Float64 = 20.0,   # \$/MWh
    re_penetration_target::Float64 = 0.0,
    co2_budget::Float64 = Inf,
    inertia_limit::Float64 = 0.0,
    mode::String = "economic_dispatch",
    solver_name::String = "highs",
    threads::Int = 4,
    time_limit::Float64 = 3600.0,
    gap::Float64 = 0.01,
    verbose::Bool = false,
    solver_options::Dict{String, Any} = Dict{String, Any}(),
    fuel_co2::Dict{String, Float64} = Dict{String, Float64}(),
    ev_config::Union{EVConfig, Nothing} = nothing,
    electrolyzers::Vector{ElectrolyzerConfig} = ElectrolyzerConfig[],
    # Single-electrolyzer form, kept for older callers; appended to `electrolyzers`.
    electrolyzer_config::Union{ElectrolyzerConfig, Nothing} = nothing,
    sectoral_criticality::Dict{String, Float64} = Dict{String, Float64}(),
    sectoral_delay_tolerance::Dict{String, Int} = Dict{String, Int}(),
    sectoral_flexibility_ratio::Dict{String, Float64} = Dict{String, Float64}(),
    inertia_limit_hourly::Vector{Float64} = Float64[],
    loss_of_inertia_penalty::Float64 = 1.0e6,
    # N-1 Security parameters (matches Python legacy power_system.py lines 55-61)
    n1_security_enabled::Bool = false,
    n1_transmission_enabled::Bool = false,
    n1_generation_enabled::Bool = false,
    n1_transmission_reserve_factor::Float64 = 0.7,
    n1_generation_reserve_type::String = "largest_unit",
    n1_generation_reserve_percentage::Float64 = 0.15,
    n1_scopf_enabled::Bool = false,
    n1_corrective_enabled::Bool = false,
    # Rooftop solar generation
    rooftop_generation::Union{Matrix{Float64}, Nothing} = nothing,
    # Units online in the steps before the window [gen × bus × step]
    generator_status_before::Array{Float64, 3} = zeros(0, 0, 0),
    # Last-timestep gen_output from previous window (for t=1 ramp continuity).
    # Empty = no boundary; preserves legacy behaviour (no t=1 ramp).
    generator_output_prev::Dict{Int, Dict{Int, Float64}} = Dict{Int, Dict{Int, Float64}}(),
    # Last-timestep reservoir level from previous window (MWh-eq).
    # Empty = no boundary; reservoir uses configured initial fraction.
    reservoir_level_prev::Dict{Int, Dict{Int, Float64}} = Dict{Int, Dict{Int, Float64}}(),
    # Mid-term schedule's level at the end of this window (MWh-eq), a soft
    # minimum. nothing = no schedule: cyclic within the window.
    reservoir_level_end_min::Union{Nothing, Dict{Int, Dict{Int, Float64}}} = nothing,
    # Battery SOC carried from the previous window (MWh). Empty = soc_initial.
    battery_soc_prev::Dict{Int, Dict{Int, Float64}} = Dict{Int, Dict{Int, Float64}}(),
    # Battery discharge / charge (MW) at the previous window's last step
    battery_discharge_prev::Dict{Int, Dict{Int, Float64}} = Dict{Int, Dict{Int, Float64}}(),
    battery_charge_prev::Dict{Int, Dict{Int, Float64}} = Dict{Int, Dict{Int, Float64}}(),
    # Electricity price vector (hourly) - matches Python legacy self.electricity_price
    electricity_price::Vector{Float64} = Float64[],
    # Penalty coefficients from config (instead of deriving from VOLL)
    fre_penetration_penalty::Float64 = 0.0,       # 0 = DEFAULT_RE_SHORTFALL_PENALTY
    rooftop_curtailment_penalty::Float64 = 5.0,
    co2_budget_violation_penalty::Float64 = 500.0,
    # Reserve requirements per bus from config
    reserve_static_requirement::Dict{Int, Float64} = Dict{Int, Float64}(),
    reserve_dynamic_requirement::Dict{Int, Float64} = Dict{Int, Float64}(),
    reserve_duration::Dict{Int, Float64} = Dict{Int, Float64}(),
    # Configurable parameters (previously hardcoded)
    soc_end_tolerance::Float64 = 0.05,
    cyclic_end_soc::Bool = true,
    bat_soc_end_min::Dict{Int, Dict{Int, Float64}} = Dict{Int, Dict{Int, Float64}}(),
    bat_soc_end_min_cyclic::Bool = false,
    bat_soc_end_penalty::Float64 = 0.0,
    min_cycling_ratio::Float64 = 0.8,
    min_cycling_period_days::Float64 = 7.0,
    reserve_static_default_ratio::Float64 = 0.15,
    demand_shift_cost_rate::Float64 = 0.1,
    dynamic_reserve_contribution::Float64 = 0.5,
    hours_per_year::Int = hours_in_year(year),
    # Losses of the lines (line_losses.jl)
    loss_model::String = "quadratic",
    pwl_loss_tolerance_mw::Float64 = 0.01,
    # Bidding/offer cost curves (empty = all generators use flat fuel_cost)
    gen_cost_curves::Dict{Int, Dict{Int, Vector{CostSegment}}} = Dict{Int, Dict{Int, Vector{CostSegment}}}(),
    bat_cost_curves::Dict{Int, Dict{Int, Vector{CostSegment}}} = Dict{Int, Dict{Int, Vector{CostSegment}}}(),
    # ACOPF configuration
    power_flow_mode::String = "dcopf",
    acopf_base_mva::Float64 = 100.0,
    acopf_v_min::Float64 = 0.90,
    acopf_v_max::Float64 = 1.10,
    acopf_default_power_factor::Float64 = 0.85,
    acopf_load_power_factor::Float64 = 0.9,
    acopf_q_slack_penalty::Float64 = 100.0,
    acopf_min_reactance_pu::Float64 = 0.01,
    acopf_tap_ratio_min::Float64 = 0.5,
    acopf_tap_ratio_max::Float64 = 2.0,
    acopf_q_min_ratio::Float64 = 0.5,
    gen_q_limits::Dict{Int, Vector{Float64}} = Dict{Int, Vector{Float64}}(),
    gen_q_limits_min::Dict{Int, Vector{Float64}} = Dict{Int, Vector{Float64}}(),
    outage_masks::Dict{String, Any} = Dict{String, Any}(),
    co2_budget_groups::Vector{CO2BudgetGroup} = CO2BudgetGroup[],
    re_penetration_targets::Vector{Float64} = Float64[],
    re_target_ranges::Vector{Tuple{Int, Int}} = Tuple{Int, Int}[],
    node_data::NodeData = NodeData()
)
    return PowerSystemInput(
        name, year, base_year,
        network, generators, batteries,
        demand, sectoral_demand,
        temporal,
        loss_of_load_penalty,
        loss_of_reserve_static, loss_of_reserve_dynamic,
        co2_cost,
        curtailment_cost,
        re_penetration_target, co2_budget, inertia_limit,
        mode,
        solver_name, threads, time_limit, gap, verbose, solver_options,
        fuel_co2,
        ev_config,
        electrolyzer_config === nothing ? electrolyzers : vcat(electrolyzers, [electrolyzer_config]),
        sectoral_criticality,
        sectoral_delay_tolerance,
        sectoral_flexibility_ratio,
        inertia_limit_hourly,
        loss_of_inertia_penalty,
        n1_security_enabled,
        n1_transmission_enabled,
        n1_generation_enabled,
        n1_transmission_reserve_factor,
        n1_generation_reserve_type,
        n1_generation_reserve_percentage,
        n1_scopf_enabled,
        n1_corrective_enabled,
        rooftop_generation,
        generator_status_before,
        generator_output_prev,
        reservoir_level_prev,
        reservoir_level_end_min,
        battery_soc_prev,
        battery_discharge_prev,
        battery_charge_prev,
        electricity_price,
        fre_penetration_penalty,
        rooftop_curtailment_penalty,
        co2_budget_violation_penalty,
        reserve_static_requirement,
        reserve_dynamic_requirement,
        reserve_duration,
        soc_end_tolerance,
        cyclic_end_soc,
        bat_soc_end_min,
        bat_soc_end_min_cyclic,
        bat_soc_end_penalty,
        min_cycling_ratio,
        min_cycling_period_days,
        reserve_static_default_ratio,
        demand_shift_cost_rate,
        dynamic_reserve_contribution,
        hours_per_year,
        loss_model,
        pwl_loss_tolerance_mw,
        gen_cost_curves,
        bat_cost_curves,
        power_flow_mode,
        acopf_base_mva,
        acopf_v_min,
        acopf_v_max,
        acopf_default_power_factor,
        acopf_load_power_factor,
        acopf_q_slack_penalty,
        acopf_min_reactance_pu,
        acopf_tap_ratio_min,
        acopf_tap_ratio_max,
        acopf_q_min_ratio,
        gen_q_limits,
        gen_q_limits_min,
        outage_masks,
        co2_budget_groups,
        re_penetration_targets,
        re_target_ranges,
        node_data
    )
end

# =============================================================================
# PowerSystem Variables (Decision Variables Container)
# =============================================================================

"""
    LossStep

One lossy branch at one step of the DC power flow (`line_losses.jl`): the
branch `line`, its flow `pf`, the coefficient of its loss (`r` in 1/MW; the
fraction of the flow in the linear model) and its `capacity`, with what
investment can add (MW). Its loss is the variable `ploss` in the `"pwl"` and
`"linear"` models; in `"quadratic"` it is in the bus `balances` of its ends,
the one the flow leaves and the one it reaches, linearised at the flow `at`.
"""
mutable struct LossStep
    const line::Int
    const pf::VariableRef
    const coef::Float64
    const capacity::Float64
    const ploss::Union{VariableRef, Nothing}
    const balances::Tuple{ConstraintRef, ConstraintRef}
    at::Float64
end

"""
    DCAngleNetwork

The branches of a DC flow that are in service at each step. The DC flow has
no angle variables (Kirchhoff's voltage law is written on cycles, see
`add_dc_constraints!`), so the bus voltage angles of a solved model are
computed from its flows over these branches (`dc_voltage_angles`).
"""
struct DCAngleNetwork
    lines::Vector{Tuple{Int, Int}}     # (from_bus, to_bus) per branch
    susceptance::Vector{Float64}       # MW per radian, per branch
    slack::Int                         # slack bus: the angle reference of its island
    patterns::Vector{BitVector}        # branches in service, one per distinct set
    step_pattern::Vector{Int}          # index into `patterns` of each step
end

"""
    BackedReserve

The upward reserve of one battery, or candidate battery site, at one step:

    c ≤ charge
    r + discharge ≤ power
    e_r · r + e_c · c ≤ level

with `r` the discharge it can add, `c` the charge it can cut and `level` the
stored energy above its lowest allowed one. `held` is `(r, c)` once they are
in the model.
"""
mutable struct BackedReserve
    power::Union{Float64, AffExpr}
    discharge::AffExpr
    charge::AffExpr
    level::AffExpr
    e_r::Float64
    e_c::Float64
    names::NTuple{5, String}    # r, c, and the rows of the power, the cut and the energy
    held::Union{Nothing, Tuple{VariableRef, VariableRef}}
end

"""
Load shedding [bus × step] of a master's day: a variable at the buses with
demand, 0.0 at the others, which have nothing to shed.
"""
const ShedMatrix = Matrix{Union{VariableRef, Float64}}

"""
    PowerSystemVariables

Container for all JuMP decision variables in the PowerSystem model.

Variables are organized by category. Optional variables (unit commitment,
EVs, reservoirs, ...) are `nothing` when not applicable. The dispatch has no
investment variables: the master's builds reach it as existing capacity.

# Variable Dimensions
- Generation: [generator, node, hour]
- Storage: [battery, node, hour]
- Network: [node, hour] or Dict{(from, to), Vector}
"""
mutable struct PowerSystemVariables
    # Generation (gen × bus × hour) — SparseAxisArray (only active gen-bus pairs)
    gen_output::Any
    gen_status::Any      # Nothing in non-UC mode
    gen_startup::Any     # Nothing in non-UC mode
    gen_shutdown::Any    # Nothing in non-UC mode

    # Curtailment (node × hour) - spilled renewable energy per node; a
    # SparseAxisArray with variables only at nodes with a variable renewable
    # (`curtailment_variables`)
    curtailment::Any

    # RE target shortfall (MWh): the slack of each of the dispatch's RE
    # target rows (`add_renewable_constraint!`), group index => one variable
    # per stretch of steps the target is held over (see `re_target_groups`,
    # `re_target_periods`: one, the whole window, unless the input names
    # others); nothing without a target
    re_target_shortfall::Union{Dict{Int, Vector{VariableRef}}, Nothing}

    # CO2 emissions (node × hour): expressions of the output
    # (`add_co2_emissions_definition!`), not variables
    co2_emissions::Union{Matrix{AffExpr}, Nothing}

    # Storage (bat × node × hour) — SparseAxisArray (only active bat-bus pairs)
    bat_charge::Any
    bat_discharge::Any
    bat_soc::Any
    bat_spillage::Any            # Nothing if not needed

    # Transmission: (from_bus, to_bus) pair → indices into power_flow_by_line
    # of every branch (line or transformer) between the pair, so parallel
    # branches are summed wherever a pair flow is meant (see `pair_flow`)
    pair_lines::Dict{Tuple{Int,Int}, Vector{Int}}
    # Per physical line flow variables (line_index → hour vector) — for parallel lines
    power_flow_by_line::Union{Vector{Vector{VariableRef}}, Nothing}
    # The DC flow's branches in service, for the bus voltage angles of a
    # solved model (`add_dc_constraints!` sets it; nothing without a DC flow)
    angle_network::Union{DCAngleNetwork, Nothing}

    # Reserves (node × hour). SparseAxisArrays: only where a node requires
    # the reserve (`static_reserve_variables`, `dynamic_reserve_variables`)
    reserve_static::Any
    reserve_dynamic::Any
    reserve_static_loss::Any
    reserve_dynamic_loss::Any

    # Load shedding (bus × hour)
    load_shed::Union{Matrix{VariableRef}, ShedMatrix}

    # EV variables (node × hour) - optional
    ev_charging::Union{Array{VariableRef, 2}, Nothing}
    ev_v2g::Union{Array{VariableRef, 2}, Nothing}
    ev_soc::Union{Array{VariableRef, 2}, Nothing}  # node × (hour+1)
    ev_loss::Union{Array{VariableRef, 2}, Nothing}

    # Electrolyzer power (electrolyzer × bus × hour) - optional
    electrolyzer_power::Union{Array{VariableRef, 3}, Nothing}

    # Inertia (hour) - optional
    loss_of_inertia::Union{Vector{VariableRef}, Nothing}

    # Constraint references (for dual extraction)
    balance_constraints::Union{Dict{Tuple{Int,Int}, Any}, Nothing}

    # Sectoral load shedding (sector -> node × hour)
    loss_of_load_sectoral::Union{Dict{String, Matrix{VariableRef}}, Dict{String, ShedMatrix}, Nothing}

    # CO2 budget violation slack (t), one per budget group with a budget
    # (group index => variable; see `co2_budget_groups`)
    co2_budget_violation::Union{Dict{Int, VariableRef}, Nothing}

    # Rooftop solar curtailment (node × hour)
    rooftop_curtailment::Union{Array{VariableRef, 2}, Nothing}

    # Demand shifting variables - sparse t-to-t_dest pairs (P3)
    # sector → Dict{(bus, t, t_dest) => VariableRef}
    # Matches Python legacy flexible_demand_shifted[sector][node][t][t_dest]
    demand_shift::Union{Dict{String, Dict{Tuple{Int,Int,Int}, VariableRef}}, Nothing}

    # AC/DC converter variables (converter × hour)
    acdc_rectify::Union{Matrix{VariableRef}, Nothing}   # AC→DC power per converter per hour
    acdc_invert::Union{Matrix{VariableRef}, Nothing}    # DC→AC power per converter per hour

    # Frequency converter variables (converter × hour)
    freq_flow_a_to_b::Union{Matrix{VariableRef}, Nothing}  # A→B power per converter per hour
    freq_flow_b_to_a::Union{Matrix{VariableRef}, Nothing}  # B→A power per converter per hour

    # Reservoir hydroelectric variables (gen × node × hour) — SparseAxisArray
    reservoir_level::Any         # Water level (MWh-eq), dim3 = hours+1
    reservoir_spillage::Any      # Overflow (MW-eq)
    reservoir_pump::Any          # Pump-back power consumed (MW)

    # Sparse lookup maps for gen/bat active bus pairs
    buses_of_gen::Vector{Vector{Int}}   # gen_idx → [active bus indices]
    gens_at_bus::Vector{Vector{Int}}    # bus_idx → [gen indices with capacity here]
    buses_of_bat::Vector{Vector{Int}}   # bat_idx → [active bus indices]
    bats_at_bus::Vector{Vector{Int}}    # bus_idx → [bat indices with capacity here]

    # Segment output variables for PWL cost curves (bidding curves)
    # Only populated for units with a curve (generators: one segment or more;
    # batteries: more than one); empty otherwise.
    # (gen/bat_idx, bus) → Matrix{VariableRef} [segment × hour]
    gen_seg_output::Dict{Tuple{Int,Int}, Any}
    bat_seg_discharge::Dict{Tuple{Int,Int}, Any}

    # ACOPF variables (nothing when using DCOPF)
    acopf_vars::Any  # Union{ACOPFVariables, Nothing}

    # Losses per line and hour of the DC power flow (`loss_value`), nothing for
    # a line without; nothing when the flow is lossless or not DC
    line_losses::Union{Vector{Union{Nothing, Vector{LossStep}}}, Nothing}

    # The reserve a battery holds by discharging, with stored energy behind
    # it (`battery_upward_reserve!`):
    # (bat, bus) → the lowest state of charge allowed, one value for every
    # step or one per step 1..hours+1 (`add_battery_constraints!`)
    bat_soc_floor::Dict{Tuple{Int,Int}, Any}
    # (bat, bus, step) → its upward reserve, where a reserve rule asked for it
    bat_reserve::Dict{Tuple{Int,Int,Int}, BackedReserve}
end

# Constructor with optional fields defaulting to nothing
function PowerSystemVariables(
    gen_output, gen_status, gen_startup, gen_shutdown,
    curtailment,
    bat_charge, bat_discharge, bat_soc,
    pair_lines,
    reserve_static, reserve_dynamic, reserve_static_loss, reserve_dynamic_loss,
    load_shed,
    buses_of_gen, gens_at_bus, buses_of_bat, bats_at_bus;
    power_flow_by_line = nothing,
    re_target_shortfall = nothing,
    co2_emissions = nothing,
    bat_spillage = nothing,
    ev_charging = nothing,
    ev_v2g = nothing,
    ev_soc = nothing,
    ev_loss = nothing,
    electrolyzer_power = nothing,
    loss_of_inertia = nothing,
    balance_constraints = nothing,
    loss_of_load_sectoral = nothing,
    co2_budget_violation = nothing,
    rooftop_curtailment = nothing,
    demand_shift = nothing,
    acdc_rectify = nothing,
    acdc_invert = nothing,
    freq_flow_a_to_b = nothing,
    freq_flow_b_to_a = nothing,
    reservoir_level = nothing,
    reservoir_spillage = nothing,
    reservoir_pump = nothing,
    gen_seg_output = Dict{Tuple{Int,Int}, Any}(),
    bat_seg_discharge = Dict{Tuple{Int,Int}, Any}(),
    acopf_vars = nothing,
    line_losses = nothing,
    bat_soc_floor = Dict{Tuple{Int,Int}, Any}(),
    bat_reserve = Dict{Tuple{Int,Int,Int}, BackedReserve}()
)
    return PowerSystemVariables(
        gen_output, gen_status, gen_startup, gen_shutdown,
        curtailment, re_target_shortfall, co2_emissions,
        bat_charge, bat_discharge, bat_soc, bat_spillage,
        pair_lines, power_flow_by_line, nothing,
        reserve_static, reserve_dynamic, reserve_static_loss, reserve_dynamic_loss,
        load_shed,
        ev_charging, ev_v2g, ev_soc, ev_loss,
        electrolyzer_power,
        loss_of_inertia,
        balance_constraints,
        loss_of_load_sectoral,
        co2_budget_violation,
        rooftop_curtailment,
        demand_shift,
        acdc_rectify,
        acdc_invert,
        freq_flow_a_to_b,
        freq_flow_b_to_a,
        reservoir_level,
        reservoir_spillage,
        reservoir_pump,
        buses_of_gen,
        gens_at_bus,
        buses_of_bat,
        bats_at_bus,
        gen_seg_output,
        bat_seg_discharge,
        acopf_vars,
        line_losses,
        bat_soc_floor,
        bat_reserve
    )
end

# =============================================================================
# PowerSystem Result (Solution Output)
# =============================================================================

"""
    CostBreakdown

Granular decomposition of the operational cost from `build_objective!`.
Energy-based costs are already scaled by `temporal_resolution_hours`.
"""
struct CostBreakdown
    fuel_cost::Float64
    fixed_om_cost::Float64
    maintenance_cost::Float64
    startup_cost::Float64
    battery_maintenance_cost::Float64
    battery_degradation_cost::Float64
    load_shedding_cost::Float64
    curtailment_cost::Float64
    reserve_static_cost::Float64
    reserve_dynamic_cost::Float64
    co2_emission_cost::Float64
    fre_penetration_cost::Float64
    inertia_cost::Float64
    soc_violation_cost::Float64
    v2g_compensation::Float64
    electrolyzer_cost::Float64
    converter_cost::Float64
    spillage_cost::Float64
    reservoir_spillage_cost::Float64
    demand_shift_cost::Float64
    rooftop_curtailment_cost::Float64
    # PrimaryEnergy sub-costs (merged into cost_expressions by
    # PrimaryEnergyAdapter.integrate_with_power_system).
    pe_supply_cost::Float64
    pe_loss_cost::Float64
    pe_excess_cost::Float64
    pe_transport_cost::Float64
    pe_investment_cost::Float64
    # The electrolyzers' cost (electrolyzer_cost) when their hydrogen fills the
    # primary-energy Hydrogen tank; a view of it, not an extra cost.
    pe_electrolyzer_cost::Float64
    # N-1 SCOPF reliability-shortfall penalty.
    n1_security_shortfall_cost::Float64
    # Flow cost of lines with a flow_cost (inter-system links, × |flow|).
    line_flow_cost::Float64
    # Operating budget (add_operating_budget!): the spending above the
    # window's budget (money, not a cost of its own: it is already in the
    # fuel, maintenance and fixed O&M) and its penalty (a cost).
    operating_budget_excess::Float64
    operating_budget_penalty::Float64
    # Renewable energy above what the window may use of the RE growth cap
    # (add_window_re_cap!), at its price.
    re_growth_cap_cost::Float64
    total::Float64
end


"""
    PowerSystemResult

Solution output from the PowerSystem optimization model: all solution values
and metrics (the dispatch makes no investment decisions).
"""
struct PowerSystemResult
    # Solve status
    status::MOI.TerminationStatusCode
    objective::Float64
    solve_time::Float64

    # Generation (gen × node × hour)
    gen_output::Array{Float64, 3}
    gen_status::Union{Array{Float64, 3}, Nothing}
    gen_startup::Union{Array{Float64, 3}, Nothing}
    gen_shutdown::Union{Array{Float64, 3}, Nothing}

    # Curtailment (node × hour) - spilled renewable energy
    curtailment::Array{Float64, 2}
    total_curtailment::Float64

    # Storage
    bat_charge::Array{Float64, 3}
    bat_discharge::Array{Float64, 3}
    bat_soc::Array{Float64, 3}

    # Transmission
    power_flow::Dict{Tuple{Int,Int}, Vector{Float64}}
    power_flow_by_line::Union{Vector{Vector{Float64}}, Nothing}  # Per physical line flows
    voltage_angle::Union{Matrix{Float64}, Nothing}
    # ACOPF AC-specific outputs (filled when power_flow_mode is acopf_*).
    # Default to nothing for DC runs.
    voltage_magnitude::Union{Matrix{Float64}, Nothing}              # [bus × hour] in p.u.
    reactive_generation::Union{Array{Float64, 3}, Nothing}          # [gen × bus × hour] in MVAr

    # Reserves (node × hour)
    reserve_static::Matrix{Float64}
    reserve_dynamic::Matrix{Float64}
    reserve_static_loss::Matrix{Float64}
    reserve_dynamic_loss::Matrix{Float64}

    # Load shedding (node × hour)
    load_shed::Matrix{Float64}

    # CO2 emission rate, tCO2/h (bus × step); × resolution_hours for tonnes
    co2_emissions::Matrix{Float64}

    # Dual prices (node × hour)
    energy_prices::Matrix{Float64}

    # System metrics: energy totals in MWh and total_co2 in tCO2 over the
    # window (step rates × resolution_hours)
    total_generation::Float64
    total_demand::Float64
    total_losses::Float64
    re_penetration::Float64      # renewable over total generation (is_renewable_unit), committed steps
    total_co2::Float64
    load_shed_total::Float64

    # Battery spillage (bat × node × hour)
    bat_spillage::Union{Array{Float64, 3}, Nothing}

    # EV variables (node × hour)
    ev_charging::Union{Matrix{Float64}, Nothing}
    ev_v2g::Union{Matrix{Float64}, Nothing}
    ev_soc::Union{Matrix{Float64}, Nothing}
    ev_loss::Union{Matrix{Float64}, Nothing}

    # System-wide variables
    loss_of_inertia::Union{Vector{Float64}, Nothing}

    # Reservoir hydroelectric results (gen × node × hour)
    reservoir_level::Union{Array{Float64, 3}, Nothing}
    reservoir_spillage::Union{Array{Float64, 3}, Nothing}
    reservoir_pump::Union{Array{Float64, 3}, Nothing}

    # N-1 security results
    n1_gen_reserve_duals::Union{Vector{Float64}, Nothing}       # [hour] — dual of gen N-1 reserve
    n1_trans_reserve_duals::Union{Dict{Tuple{Int,Int,Int}, Vector{Float64}}, Nothing}  # (line,outage,dir) → [hour]
    n1_binding_contingencies::Union{Vector{String}, Nothing}    # names of binding contingencies
    n1_security_cost::Float64                                   # incremental cost of N-1 constraints

    # Granular cost decomposition (populated after solve)
    cost_breakdown::Union{CostBreakdown, Nothing}

    # Electrolyzers (electrolyzer × bus × hour): power drawn (MW) and
    # hydrogen produced (kg/h, see electrolyzer_h2_per_mwh)
    electrolyzer_power::Union{Array{Float64, 3}, Nothing}
    electrolyzer_h2::Union{Array{Float64, 3}, Nothing}

    # Line losses of the DC loss model (bus × hour, MW): half of each line's
    # loss at each of its two end buses, as the bus balances take it.
    # Nothing without a loss model (lossless DC, ACOPF)
    line_losses::Union{Matrix{Float64}, Nothing}
end


# =============================================================================
# Primary Energy Types
# =============================================================================

"""
    FuelConfig

Configuration for a primary energy fuel/source.

# Fields
- `name::String`: Fuel identifier (e.g., "Gas", "Diesel", "Hydrogen")
- `price_base::Float64`: Base price (\$/unit)
- `price_growth_rate::Float64`: Annual price growth rate
- `energy_content::Float64`: Energy content (MWh_th/physical unit)
- `emission_factor::Float64`: CO2 emissions (tonnes/MWh_th)
- `max_availability::Vector{Float64}`: Max annual availability per node (units/year)
- `storage_capacity::Vector{Float64}`: Storage capacity per node (units)
- `initial_storage_level::Vector{Float64}`: Initial storage as fraction (0-1)
- `min_storage_level::Float64`: Minimum storage level fraction
- `import_cost::Vector{Float64}`: Import cost per node (\$/unit)
- `transport_cost::Float64`, `transport_losses::Float64`: Transport cost
  (\$/unit/km) and losses (%/100km) for the routes the legacy
  distance-matrix `PrimaryEnergyInput` constructor creates. Runs pass routes
  (`TransportRoute`), whose own `FuelRouteParams` carry cost and losses.
"""
struct FuelConfig
    name::String
    price_base::Float64
    price_growth_rate::Float64
    energy_content::Float64
    emission_factor::Float64
    max_availability::Vector{Float64}
    storage_capacity::Vector{Float64}
    initial_storage_level::Vector{Float64}
    min_storage_level::Float64
    import_cost::Vector{Float64}
    transport_cost::Float64
    transport_losses::Float64
    # Source -> plant-tank replenishment lead time, in days per 100 km of route
    # distance (symmetric with transport_losses). 0 = instantaneous (the prior
    # behaviour). The per-route delay in time steps is derived from this and
    # the route's distance; shipments reach the destination tank that much later.
    transport_transit_days_per_100km::Float64
    # Source disruption: during the hour window [disruption_start_hour,
    # disruption_end_hour) the source's availability is scaled to
    # disruption_availability (0 = full cut, 1 = none). end <= start disables it.
    # Hours are absolute horizon hours (hour 0 = Jan 1 of base_year, 8760 h
    # per modelled year), like scheduled outage windows.
    # Lets a supply cut (terminal down for N days) be configured; combined with
    # the transit lead time and a finite tank it reproduces supply stress.
    disruption_start_hour::Int
    disruption_end_hour::Int
    disruption_availability::Float64
end

"""
    fuel_price_factor(growth_rate, year, base_year) -> Float64

Factor by which a fuel's price has grown from `base_year` (the year its
`price_base` is given for, the run's first planning year) to `year`:
(1 + `growth_rate`)^(`year` − `base_year`). The fuel balance (primary
energy) and the units' `fuel_cost` derived from the fuels block both use it.
"""
fuel_price_factor(growth_rate::Real, year::Integer, base_year::Integer) =
    (1.0 + growth_rate)^(year - base_year)

# Backward-compatible constructors. Older call sites pass fewer positional args;
# the newer fields take neutral defaults (transit = 0 instantaneous; no
# disruption). Dispatch is by argument count (12 / 13 / full 16).

# 12-arg: through transport_losses.
function FuelConfig(
    name, price_base, price_growth_rate, energy_content, emission_factor,
    max_availability, storage_capacity, initial_storage_level, min_storage_level,
    import_cost, transport_cost, transport_losses,
)
    return FuelConfig(
        name, price_base, price_growth_rate, energy_content, emission_factor,
        max_availability, storage_capacity, initial_storage_level, min_storage_level,
        import_cost, transport_cost, transport_losses, 0.0, 0, 0, 1.0,
    )
end

# 13-arg: through transport_transit_days_per_100km (no disruption).
function FuelConfig(
    name, price_base, price_growth_rate, energy_content, emission_factor,
    max_availability, storage_capacity, initial_storage_level, min_storage_level,
    import_cost, transport_cost, transport_losses, transport_transit_days_per_100km,
)
    return FuelConfig(
        name, price_base, price_growth_rate, energy_content, emission_factor,
        max_availability, storage_capacity, initial_storage_level, min_storage_level,
        import_cost, transport_cost, transport_losses, transport_transit_days_per_100km,
        0, 0, 1.0,
    )
end

"""
    FuelInvestment

What the master may build of a fuel at one node's tank or on one route.

# Fields
- `cost::Float64`: storage: \$ per unit; route: \$ per unit/day and km
- `room::Float64`: the most it may add over the whole run (units, units/day);
  0 = the tank or the route stays as it is
- `lifetime::Float64`: years of annuities
- `lead_time::Int`: years of construction before a build enters service, as
  `lead_time` in `TechnologyConfig`
"""
struct FuelInvestment
    cost::Float64
    room::Float64
    lifetime::Float64
    lead_time::Int
end

"""
    FuelInfrastructureConfig

Fuel transport and storage infrastructure of one fuel.

# Fields
- `transport_capacity::Float64`: Daily transport capacity (units/day)
- `storage_efficiency::Float64`: Storage round-trip efficiency
- `max_hourly_dispatch_rate::Float64`: Max hourly dispatch as fraction of capacity (-1.0 = no limit)
- `storage::Vector{FuelInvestment}`: what the master may build per node
- `transport::Vector{FuelInvestment}`: what the master may build per route of
  `PrimaryEnergyInput.transport_routes`

A node or a route past the end of its vector cannot be expanded.
"""
struct FuelInfrastructureConfig
    transport_capacity::Float64
    storage_efficiency::Float64
    max_hourly_dispatch_rate::Float64  # -1.0 means no limit
    storage::Vector{FuelInvestment}
    transport::Vector{FuelInvestment}
end

# One row per node or route: cost, room, lifetime, lead time (the Python bridge)
function FuelInfrastructureConfig(transport_capacity, storage_efficiency, max_hourly_dispatch_rate,
                                  storage::AbstractMatrix{<:Real}, transport::AbstractMatrix{<:Real})
    sites(table) = [FuelInvestment(row[1], row[2], row[3], Int(row[4])) for row in eachrow(table)]
    return FuelInfrastructureConfig(transport_capacity, storage_efficiency,
                                    max_hourly_dispatch_rate, sites(storage), sites(transport))
end

# Nothing to build
FuelInfrastructureConfig(transport_capacity, storage_efficiency, max_hourly_dispatch_rate) =
    FuelInfrastructureConfig(transport_capacity, storage_efficiency, max_hourly_dispatch_rate,
                             FuelInvestment[], FuelInvestment[])

"""
    FuelRouteParams

Per-fuel transport parameters for a specific route.

# Fields
- `capacity::Float64`: Daily transport capacity for this fuel on this route (units/day)
- `transport_cost::Float64`: Transport cost per unit per km (\$/unit/km)
- `transport_losses::Float64`: Loss fraction per 100 km
"""
struct FuelRouteParams
    capacity::Float64
    transport_cost::Float64
    transport_losses::Float64
end

"""
    TransportRoute

A unidirectional fuel transport route between two nodes.

# Fields
- `route_id::String`: Unique route identifier
- `from_node::Int`: Origin node (1-indexed)
- `to_node::Int`: Destination node (1-indexed)
- `distance_km::Float64`: Route distance in km
- `fuel_params::Dict{String, FuelRouteParams}`: Per-fuel parameters on this route
"""
struct TransportRoute
    route_id::String
    from_node::Int
    to_node::Int
    distance_km::Float64
    fuel_params::Dict{String, FuelRouteParams}
end

"""
    NonElectricDemandConfig

Configuration for non-electric fuel demand by sector.

# Fields
- `sector::String`: Sector name (e.g., "Industrial", "Transport", "Residential")
- `fuel::String`: Fuel type
- `annual_demand::Vector{Float64}`: Annual demand per node (units/year)
- `growth_rate::Float64`: Annual growth rate
- `seasonal_factors::Vector{Float64}`: Monthly seasonal factors (12 values, sum to 1)
"""
struct NonElectricDemandConfig
    sector::String
    fuel::String
    annual_demand::Vector{Float64}
    growth_rate::Float64
    seasonal_factors::Vector{Float64}
end

"""
    PrimaryEnergyInput

Complete input for the Primary Energy optimization model.

# Fields
- `year::Int`: Simulation year
- `base_year::Int`: Base year for growth calculations
- `num_nodes::Int`: Number of nodes
- `hours::Int`: Total simulation hours
- `fuels::Vector{FuelConfig}`: Fuel configurations
- `infrastructure::Dict{String, FuelInfrastructureConfig}`: Infrastructure per fuel
- `non_electric_demand::Vector{NonElectricDemandConfig}`: Non-electric demands
- `transport_routes::Vector{TransportRoute}`: Fuel transport routes with per-fuel parameters
- `generator_fuel_map::Dict{Int, Tuple{String, Float64, Float64, Float64}}`:
    Generator to fuel mapping {gen_idx => (fuel_id, MWhe/unit, MWhth/unit, efficiency)}
- `primary_energy_resolution::Int`: Resolution for planning (hours)
- `investment_resolution::Int`: Resolution for investment decisions (hours)
- `discount_rate::Float64`: Discount rate for annualization
- `loss_of_fuel_supply_penalty::Float64`: Penalty for fuel shortfall (\$/unit)
- `mode::String`: The run's simulation mode ("development", "economic_dispatch",
    "unit_commitment"; "master" for a representative day of the master), not
    the dispatch formulation: a development run's windows get "development",
    which ends each window with its tanks at least 10 % full
- `cumulative_capacities::Dict`: Fuel storage/transport capacity built by the
    master: {"storage"|"transport" => {fuel => {node or route => capacity}}}
- `initial_storage_levels::Union{Dict{String, Vector{Float64}}, Nothing}`: Initial storage levels
- `generator_rated_power::Dict{Int, Vector{Float64}}`: Rated power per node for each gen in fuel map
    Used to skip zero-capacity nodes in PE coupling
- `scheduled_arrivals::Union{Nothing, Dict{String, Matrix{Float64}}}`: fuel
    shipped in an earlier window that is still in transit at this window's
    start: fuel => [node, step], arriving at the destination tank in that
    step (net of transport losses; `in_transit_arrivals` builds it)
- `period_quota_carry::Union{Nothing, Dict{String, Dict{String, Vector{Float64}}}}`:
    quota of the primary period in progress at this window's start, left by
    the window before it: "supply" => fuel => [node], "transport" => fuel =>
    [route] (`period_quota_carry` builds it); added to the first period's
    supply limit and route capacity when the window starts inside a period
"""
struct PrimaryEnergyInput
    year::Int
    base_year::Int
    num_nodes::Int
    hours::Int
    fuels::Vector{FuelConfig}
    infrastructure::Dict{String, FuelInfrastructureConfig}
    non_electric_demand::Vector{NonElectricDemandConfig}
    transport_routes::Vector{TransportRoute}
    generator_fuel_map::Dict{Int, Tuple{String, Float64, Float64, Float64}}
    primary_energy_resolution::Int
    investment_resolution::Int
    discount_rate::Float64
    loss_of_fuel_supply_penalty::Float64
    mode::String
    cumulative_capacities::Dict{String, Any}
    initial_storage_levels::Union{Dict{String, Vector{Float64}}, Nothing}
    # Rated power per node for generators in fuel map, used to skip zero-capacity
    # nodes in PE coupling
    generator_rated_power::Dict{Int, Vector{Float64}}
    # Penalty per unit of non-electric fuel demand left unmet (per sector)
    non_electric_demand_loss_penalty::Float64
    # Length of a time step (h) and the window's first hour within the year:
    # place each period in its month and prorate annual quantities
    step_hours::Int
    year_hour_offset::Int
    # Fuel still in transit from earlier windows: fuel => [node, step] arrivals
    scheduled_arrivals::Union{Nothing, Dict{String, Matrix{Float64}}}
    # Quota of the period in progress left by the window before this one:
    # "supply" => fuel => [node], "transport" => fuel => [route]
    period_quota_carry::Union{Nothing, Dict{String, Dict{String, Vector{Float64}}}}
    # Steps the window commits, the rest being solved again by the next
    # window (0 = all)
    keep_steps::Int
    # What each system of a merged run sets for itself, per node
    node_data::NodeData
end

"""
    fuel_price(input::PrimaryEnergyInput, fuel::FuelConfig, n) -> Float64

Price of a unit of `fuel` at node `n` in the input's year: the `price_base`
of the node's system grown at its `price_growth_rate`.
"""
fuel_price(input::PrimaryEnergyInput, fuel::FuelConfig, n::Int, year::Int = input.year) =
    node_fuel(input.node_data, :price_base, fuel.name, fuel.price_base, n) *
    fuel_price_factor(fuel_price_growth(input, fuel, n), year, input.base_year)

fuel_price_growth(input::PrimaryEnergyInput, fuel::FuelConfig, n::Int) =
    node_fuel(input.node_data, :price_growth_rate, fuel.name, fuel.price_growth_rate, n)

# Every system with the same prices and penalties.
PrimaryEnergyInput(args::Vararg{Any, 23}) = PrimaryEnergyInput(args..., NodeData())

# Without the committed steps: all of them.
PrimaryEnergyInput(args::Vararg{Any, 22}) = PrimaryEnergyInput(args..., 0)

# Without a carried quota: the window's first period has its own quota only.
PrimaryEnergyInput(args::Vararg{Any, 21}) = PrimaryEnergyInput(args..., nothing)

# Without scheduled arrivals: no fuel in transit at the window's start.
PrimaryEnergyInput(args::Vararg{Any, 20}) = PrimaryEnergyInput(args..., nothing)

# Without the last four fields: unmet non-electric demand at the fuel-supply
# penalty, 1 h steps, window at the start of the year.
function PrimaryEnergyInput(
    year::Int, base_year::Int, num_nodes::Int, hours::Int,
    fuels::Vector{FuelConfig},
    infrastructure::Dict{String, FuelInfrastructureConfig},
    non_electric_demand::Vector{NonElectricDemandConfig},
    transport_routes::Vector{TransportRoute},
    generator_fuel_map::Dict{Int, Tuple{String, Float64, Float64, Float64}},
    primary_energy_resolution::Int, investment_resolution::Int,
    discount_rate::Float64, loss_of_fuel_supply_penalty::Float64,
    mode::String,
    cumulative_capacities::Dict{String, Any},
    initial_storage_levels::Union{Dict{String, Vector{Float64}}, Nothing},
    generator_rated_power::Dict{Int, Vector{Float64}}
)
    return PrimaryEnergyInput(
        year, base_year, num_nodes, hours, fuels, infrastructure, non_electric_demand,
        transport_routes, generator_fuel_map, primary_energy_resolution,
        investment_resolution, discount_rate, loss_of_fuel_supply_penalty,
        mode, cumulative_capacities, initial_storage_levels,
        generator_rated_power, loss_of_fuel_supply_penalty, 1, 0
    )
end

"""
    _auto_routes_from_distances(dist, n, fuels, infrastructure)

Generate transport routes from a legacy distance matrix, using global FuelConfig defaults.
Each non-zero distance entry (i,j) with j>i generates two unidirectional routes.
"""
function _auto_routes_from_distances(
    dist::Matrix{Float64}, n::Int,
    fuels::Vector{FuelConfig},
    infrastructure::Dict{String, FuelInfrastructureConfig}
)
    routes = TransportRoute[]
    for i in 1:n
        for j in (i+1):n
            if dist[i, j] > 0
                fparams = Dict{String, FuelRouteParams}()
                for f in fuels
                    if haskey(infrastructure, f.name)
                        inf = infrastructure[f.name]
                        fparams[f.name] = FuelRouteParams(
                            inf.transport_capacity,
                            f.transport_cost,
                            f.transport_losses
                        )
                    end
                end
                push!(routes, TransportRoute("auto_$(i)_$(j)", i, j, dist[i, j], fparams))
                push!(routes, TransportRoute("auto_$(j)_$(i)", j, i, dist[i, j], fparams))
            end
        end
    end
    return routes
end

# Backward-compatible constructor: accepts distance matrix, auto-generates routes
function PrimaryEnergyInput(
    year::Int, base_year::Int, num_nodes::Int, hours::Int,
    fuels::Vector{FuelConfig},
    infrastructure::Dict{String, FuelInfrastructureConfig},
    non_electric_demand::Vector{NonElectricDemandConfig},
    transport_distances::Matrix{Float64},  # OLD field type
    generator_fuel_map::Dict{Int, Tuple{String, Float64, Float64, Float64}},
    primary_energy_resolution::Int,
    investment_resolution::Int,
    discount_rate::Float64,
    loss_of_fuel_supply_penalty::Float64,
    mode::String,
    cumulative_capacities::Dict{String, Any},
    initial_storage_levels::Union{Dict{String, Vector{Float64}}, Nothing},
    generator_rated_power::Dict{Int, Vector{Float64}}
)
    routes = _auto_routes_from_distances(transport_distances, num_nodes, fuels, infrastructure)
    return PrimaryEnergyInput(
        year, base_year, num_nodes, hours, fuels, infrastructure, non_electric_demand,
        routes,
        generator_fuel_map, primary_energy_resolution, investment_resolution,
        discount_rate, loss_of_fuel_supply_penalty, mode,
        cumulative_capacities, initial_storage_levels, generator_rated_power,
        loss_of_fuel_supply_penalty, 1, 0
    )
end

"""
    PENodeRoles

What each node does with each fuel in a dispatch window (`pe_node_roles`),
fuel => one flag per node:
- `reach`: it holds, receives or uses the fuel (elsewhere the fuel can be
  neither stored, shipped nor used);
- `holds`: it can store some (a tank, or a starting level);
- `uses`: a coupled unit or a non-electric demand burns it there.
"""
struct PENodeRoles
    reach::Dict{String, Vector{Bool}}
    holds::Dict{String, Vector{Bool}}
    uses::Dict{String, Vector{Bool}}
end

"""
    PrimaryEnergyVariables

Container for primary energy decision variables organized by temporal scale.

# Investment Scale
- `transport_capacity_investment`: New transport capacity [fuel, inv_period, route]
- `storage_capacity_investment`: New storage capacity [fuel, inv_period, node]

# Primary Period Scale (planning resolution: supply limits and shipments)
- `fuel_supply_periodic`: Local fuel supply [fuel, node, period]
- `fuel_excess_supply_periodic`: Supply above the period's limit (penalised) [fuel, node, period]
- `fuel_transport_periodic`: Fuel shipped on each route that carries it
  [fuel, route, period]
- `non_electric_consumption_periodic`: NE consumption [fuel, sector, node, period]
- `ne_demand_shortfall_periodic`: Unmet NE demand [fuel, sector, node, period]

The non-electric variables exist where the sector demands the fuel (node and
period), a route flow on the routes that carry the fuel
(`build_primary_energy_variables!`).

# Hourly Operational Scale (the only fuel storage layer)
- `fuel_storage_level_hourly`: Tank level [fuel, node, hour+1]
- `fuel_storage_in_hourly`: Local supply delivered into the tank [fuel, node, hour]
- `fuel_storage_out_hourly`: Fuel drawn from the tank for consumption [fuel, node, hour]
- `fuel_for_power_hourly`: Fuel for power generation [gen_idx, node, hour]
- `non_electric_consumption_hourly`: Hourly NE consumption [fuel, sector, node, hour]
- `fuel_loss_of_supply_hourly`: Consumption not covered by the tank [fuel, node, hour]
- `fuel_arrival_overflow_hourly`: Fuel of an earlier window's shipment that does not
  enter the tank, at the nodes and steps with a scheduled arrival [fuel, node, hour]
- `fuel_transport_step`: Fuel each route ships in each step [fuel => route => step];
  a period's steps add up to `fuel_transport_periodic`

# What each node does with each fuel
- `nodes`: the nodes each fuel reaches, is stored at and is used at
  (`PENodeRoles`); `nothing` = every node does everything
- `unused`: the one variable, fixed at 0, that stands in the matrices for
  every entry a node does not need (`nothing` without `nodes`)
"""
mutable struct PrimaryEnergyVariables
    # Investment scale
    transport_capacity_investment::Dict{String, Matrix{VariableRef}}  # fuel => [inv_p, route]
    storage_capacity_investment::Dict{String, Matrix{VariableRef}}  # fuel => [inv_p, node]

    # Primary period scale
    fuel_supply_periodic::Dict{String, Matrix{VariableRef}}  # fuel => [node, period]
    fuel_transport_periodic::Dict{String, JuMP.Containers.DenseAxisArray}  # fuel => [route, period]
    non_electric_consumption_periodic::Dict{Tuple{String, String}, JuMP.Containers.SparseAxisArray}  # (fuel, sector) => [node, period]
    fuel_excess_supply_periodic::Dict{String, Matrix{VariableRef}}  # fuel => [node, period]

    # Hourly operational scale
    fuel_storage_level_hourly::Dict{String, Matrix{VariableRef}}  # fuel => [node, hour+1]
    fuel_storage_in_hourly::Dict{String, Matrix{VariableRef}}  # fuel => [node, hour]
    fuel_storage_out_hourly::Dict{String, Matrix{VariableRef}}  # fuel => [node, hour]
    fuel_for_power_hourly::Dict{Int, Matrix{VariableRef}}  # gen_idx => [node, hour]
    non_electric_consumption_hourly::Dict{Tuple{String, String}, JuMP.Containers.SparseAxisArray}  # (fuel, sector) => [node, hour]
    fuel_loss_of_supply_hourly::Dict{String, Matrix{VariableRef}}  # fuel => [node, hour]
    fuel_arrival_overflow_hourly::Dict{String, JuMP.Containers.SparseAxisArray}  # fuel => [node, hour]

    # Unmet non-electric demand per sector
    ne_demand_shortfall_periodic::Dict{Tuple{String, String}, JuMP.Containers.SparseAxisArray}  # (fuel, sector) => [node, period]

    # Shipments per step
    fuel_transport_step::Dict{String, Dict{Int, Vector{VariableRef}}}  # fuel => route => [step]

    # A dispatch window's tanks below and above their initial level at its
    # end (add_tank_end_levels!): fuel => node => variable
    fuel_end_short::Dict{String, Dict{Int, VariableRef}}
    fuel_end_over::Dict{String, Dict{Int, VariableRef}}

    # What each node does with each fuel, and the fixed-zero stand-in
    nodes::Union{Nothing, PENodeRoles}
    unused::Union{Nothing, VariableRef}
end


"""
    PrimaryEnergyResult

Solution output from the Primary Energy model.
"""
struct PrimaryEnergyResult
    # Investment results
    transport_investments::Dict{String, Matrix{Float64}}
    storage_investments::Dict{String, Matrix{Float64}}

    # Periodic aggregates
    total_fuel_supply::Dict{String, Vector{Float64}}  # fuel => [period]
    total_ne_demand_satisfied::Dict{String, Vector{Float64}}  # fuel => [period]
    total_loss_of_supply::Dict{String, Vector{Float64}}  # fuel => [period]
    total_arrival_overflow::Dict{String, Vector{Float64}}  # fuel => [period]

    # Final storage levels for carry-over
    final_storage_levels::Dict{String, Vector{Float64}}  # fuel => [node]

    # Per-route transport flows
    transport_flows::Dict{String, Matrix{Float64}}  # fuel => [route × period]

    # Cost breakdown
    total_fuel_cost::Float64
    total_transport_cost::Float64
    total_loss_penalty::Float64
end

# =============================================================================
# Master Problem Types
# =============================================================================

# ── M2 (#89): fuel block of the master ──────────────────────────────────────
"""
    MasterFuelInput

Primary energy as the master problem sees it (`master_fuel.jl`).

- `pe`: the system's `PrimaryEnergyInput` (fuels, tanks, routes, fuel
  infrastructure, non-electric demand, penalties). Its `generator_fuel_map`
  holds the master's generators under their index and candidate technology
  `tc` under `length(generators) + tc`, like the dispatch's virtual
  generators. `cumulative_capacities` is what earlier master years built
  (myopic runs); `base_year` is the run's first year (fuel price growth,
  disruption hours). The year, length and offset are set per day.
- `electrolyzers`: per master bus, as the dispatch maps them.
"""
struct MasterFuelInput
    pe::PrimaryEnergyInput
    electrolyzers::Vector{ElectrolyzerConfig}
end

"""
    MasterFuelVariables

Fuel infrastructure the master builds, per investment-period start year:
`storage[y][fuel][node]` (fuel units), `transport[y][fuel][route]` (units/day,
indexed like `pe.transport_routes`) and `electrolyzer[y][e][bus]` (MW). A
node, route or bus has a variable where there is room to build
(`master_fuel_keys`).
"""
struct MasterFuelVariables
    storage::Dict{Int, Dict{String, Dict{Int, VariableRef}}}
    transport::Dict{Int, Dict{String, Dict{Int, VariableRef}}}
    electrolyzer::Dict{Int, Dict{Int, Dict{Int, VariableRef}}}
end
# ── end M2 ───────────────────────────────────────────────────────────────────

"""
    MasterProblemInput

Input configuration for the Master Problem (capacity expansion planning).

# Fields
## Planning Horizon
- `years::Vector{Int}`: Years in the planning horizon
- `base_year::Int`: Base year for discount calculations

## System Configuration
- `system_name::String`: System identifier
- `network::NetworkConfig`: Network configuration
- `generators::Vector{GeneratorConfig}`: Generator configurations
- `batteries::Vector{BatteryConfig}`: Battery configurations

## Demand and Profiles
- `base_demand::Matrix{Float64}`: Base demand [hour, node]
- `demand_growth::Float64`: Extra annual growth applied on top of each year's slice of `base_demand` (default 0)

## Economic Parameters
- `discount_rate::Float64`: Discount rate for NPV calculations
- `max_annual_investment::Float64`: Maximum annual investment budget (\$);
  `Inf` = no budget (`has_budget`: no row, no slack)
- `budget_total::Bool`: The budget also covers each budget year's operating
  cost (`budget_scope: total`, `budget_operating_cost`), not only its
  overnight investment
- `budget_slack_penalty::Float64`: Price of each \$ over that budget
  (`penalties.investment_budget_violation`)

## Targets
- `target_re_penetration::Float64`: Target RE penetration (final year)
- `initial_re_penetration::Float64`: Initial RE penetration (first year)
- `min_re_increment`, `max_re_increment`: RE-3 bounds. The minimum sets a
  floor `initial + y × min` on the share, up to the target
  (`re_increment_floor`); the maximum
  caps the growth of the renewable generation as a share of demand over the
  previous year's (`add_re_growth_cap!`). With `system_node_ranges`, each
  system's own target and increments (`SystemNodeRange`) replace these three
- `re_share_anchor::Vector{Float64}`: renewable generation over demand per
  system the year before the first modelled year (a myopic year: what the
  year before achieved, `re_demand_share_by_system`); empty = each system's
  initial share (`re_share_anchor`)

## Scheduled outages
- `gen_outage_factors`, `bat_outage_factors`: the `outage_schedule` windows
  of the generators (`(g, node)`, node 0 = the whole unit) and batteries
  (`(bi, 0)`) as an availability factor per master step (the index of a
  row of `base_demand`), as the dispatch folds them into availability
  (`master_outage_factor`)

## Fuel price growth
- `fuel_price_growth::Dict{String,Float64}`: annual `price_growth_rate` of
  each fuel of the `fuels` block (fuel name → rate); a generator or candidate
  technology burning one of them pays its `fuel_cost` ×
  `fuel_price_factor(rate, year, fuel_price_base_year)` (`year_master_input`)
- `fuel_price_base_year::Int`: the year the fuel prices are given for, the
  run's first planning year (a myopic year's master keeps the run's)

## Years planned before
- `years_before::Int`: years of the run before the first modelled one (a
  myopic year; 0 in perfect foresight). What takes `lead_time` years to build
  can enter service in the first modelled year when that is not longer than
  these years, in which it is paid (`build_starts`, `outlay_years`)
- `budget_left_before::Vector{Float64}`: what each of those years left of
  `max_annual_investment` (\$, in order; `budget_left`); empty = all of it

## Transmission built earlier
- `transfer_built::Dict{Tuple{Int,Int},Float64}`: MW each corridor `(i, j)`
  (master buses, either order) gained in earlier years of a myopic run; the
  year's master may add at most `transference_invest_max` minus it
  (`corridor_invest_room`). Empty in perfect foresight.
- `investment_zones::Vector{Vector{Int}}`: investment zones, each the nodes
  (1-based, of the master's network) whose candidates the master decides
  together, as one site per candidate (`candidate_sites`). A node in no
  zone decides its candidates alone. Empty = every node alone.

## Penalties
- `loss_of_load_penalty::Float64`: VOLL (cost per MWh not served); also prices
  the capacity adequacy slack (`adequacy_slack_penalty`) and the renewable
  energy above the RE growth cap (`re_cap_penalty`)
- `fre_penetration_loss_penalty::Float64`: cost per MWh of renewable energy
  missing from a system's annual RE target (`add_re_target_constraints!`)

## Operational Settings
- `temporal_resolution_hours::Int`: Hours per timestep (for aggregation)
- `representative_days_per_year::Int`: Number of representative days
- `min_day_separation::Int`: Minimum days between representative days
- `rep_day_offsets::Vector{Int}`: first step of each representative day
  within a year (0-based), the same calendar days for every year
  (`master_rep_days`); empty = chosen from the horizon-mean demand and
  renewable availability (`master_rep_day_offsets`)
- `critical_days::Int`: critical days (lowest renewable supply against
  demand, `critical_day_plan`) the master chooses itself, besides the
  representative days, when `rep_day_offsets` is empty; 0 = none
- `critical_day_offsets::Vector{Int}`: first step of each critical day within
  a year (0-based), modelled with the representative days (`master_day_plan`)
- `rep_day_weights::Vector{Float64}`: days of the year each representative
  day and then each critical day stands for (`representative_day_weights`);
  empty = the year's days shared equally by the representative days
- `storage_firm_hours::Float64`: hours a battery must sustain its output to
  count as firm in the capacity adequacy constraint, which credits it
  min(power, usable energy / hours) (`master_storage_firm_hours`); ≤ 0 =
  derived from the data (`critical_day_plan`)
- `planning_reserve::Bool`: whether the master has the capacity adequacy
  rule (`add_capacity_adequacy_constraints!`, with `reserve_margin`); `false`,
  the default = no adequacy row and no shortfall variable

## Life Extension
- `extendable_generators::Vector{Bool}`, `extendable_batteries::Vector{Bool}`:
  whether the master may keep each existing generator / battery in service
  past its `life_time` (`may_extend_life`). A unit without it retires at its
  `life_time` and has no life-extension variable. Empty = no unit
- `life_extension_cost_factor::Float64`: Fraction of investment cost for annual extension
- `decommissioning_cost_factor::Float64`: Fraction of investment cost for decommissioning

## NPV-based retirement
- `base_lcoe::Float64`: revenue per MWh generated in a generator's NPV
- `npv_annual_return_rate::Float64`: a battery's yearly revenue in its NPV,
  as a fraction of its power investment cost
- `npv_retired_units::Vector{RetiredUnit}`: units the NPV iteration retired
  (`retire_units`), decommissioned in the first year

## CO2 budget, start-ups
- `co2_budget_groups::Vector{CO2BudgetGroup}`: Annual CO2 budget per system
  with its own violation penalty (empty = none)
- `unit_commitment::Bool`: The dispatch commits units; the master then has
  LP-relaxed commitment and start-up costs

## Solver
- `threads::Int`: Solver threads
- `time_limit::Float64`: Solver time limit
- `gap::Float64`: MIP gap tolerance
- `verbose::Bool`: Verbose output
"""

"""
    RetiredUnit

An existing unit the NPV iteration retired for the whole horizon
(`retire_units`): `unit_type` "generator" or "battery", its index and the bus
(master location) where it is retired, and the MW it pays decommissioning on
in the first modelled year (0 when that was paid in an earlier myopic year).
"""
struct RetiredUnit
    unit_type::String
    unit_idx::Int
    bus::Int
    decommissioned_mw::Float64
end

"""
    SystemNodeRange

The buses of one system of a merged run, for its own RE constraints, and
its own RE policy, as the system's configuration sets it: the target of the
last year (`target_re_penetration`) and the least and most its share may
grow a year (`min_annual_increment`, `max_annual_increment`). A policy field
that is NaN (the four-argument constructor) takes the master input's value
(`master_systems`). `extra_buses` are its buses out of the range: those of
its development zones, which come after the buses of every system.
"""
struct SystemNodeRange
    name::String
    first_bus::Int      # 1-indexed
    num_buses::Int
    initial_re::Float64  # Per-system initial RE penetration
    target_re::Float64          # NaN: the input's target_re_penetration
    min_re_increment::Float64   # NaN: the input's min_re_increment
    max_re_increment::Float64   # NaN: the input's max_re_increment
    extra_buses::Vector{Int}
end
SystemNodeRange(name, first_bus, num_buses, initial_re, target_re, min_re_increment,
                max_re_increment) =
    SystemNodeRange(name, first_bus, num_buses, initial_re, target_re, min_re_increment,
                    max_re_increment, Int[])
SystemNodeRange(name, first_bus, num_buses, initial_re) =
    SystemNodeRange(name, first_bus, num_buses, initial_re, NaN, NaN, NaN)

"""
    system_buses(system::SystemNodeRange) -> Vector{Int}

The buses of a system: its range and its `extra_buses`.
"""
system_buses(system::SystemNodeRange) =
    [system.first_bus:(system.first_bus + system.num_buses - 1); system.extra_buses]

struct MasterProblemInput
    # Planning horizon
    years::Vector{Int}
    base_year::Int

    # System configuration
    system_name::String
    network::NetworkConfig
    generators::Vector{GeneratorConfig}
    batteries::Vector{BatteryConfig}

    # Candidate technologies for investment (separate from existing units)
    technologies::Vector{TechnologyConfig}
    battery_technologies::Vector{BatteryTechnologyConfig}

    # Demand
    base_demand::Matrix{Float64}
    demand_growth::Float64

    # Economic
    discount_rate::Float64
    max_annual_investment::Float64
    budget_total::Bool
    budget_slack_penalty::Float64

    # Targets
    target_re_penetration::Float64
    initial_re_penetration::Float64

    # RE increment bounds (annual min/max change in RE ratio)
    min_re_increment::Float64
    max_re_increment::Float64

    # Per-system node ranges for per-system RE constraints
    # Empty = single global system (backward compat)
    system_node_ranges::Vector{SystemNodeRange}

    # Penalties (from config, not hardcoded)
    loss_of_load_penalty::Float64       # $/MW not supplied (config: Loss_of_load)
    fre_penetration_loss_penalty::Float64  # $/MWh RE shortfall (config: FRE_penetration_loss)
    max_curtailment_ratio::Float64      # Max curtailment as fraction of RE generation (0.05 = 5%)
    curtailment_cost::Float64           # $/MWh penalty for curtailed RE energy

    # Operational
    temporal_resolution_hours::Int
    representative_days_per_year::Int
    min_day_separation::Int
    investment_resolution_hours::Int

    # TSAM configuration
    use_tsam::Bool
    tsam_period_start_hours::Vector{Vector{Int}}     # [year_idx] => [period start hours]
    tsam_period_weights::Vector{Vector{Float64}}      # [year_idx] => [weight per period]
    # [year_idx] => the period (1..K) of each day of the year, in calendar
    # order: the inter-day storage state runs through it (Kotzur et al.
    # 2018); each period's count equals its weight (tsam_day_map)
    tsam_day_period::Vector{Vector{Int}}
    tsam_inter_period_linking::Bool

    # Life extension: the existing units the master may keep past their
    # lifetime (one flag per generator / battery; empty = none) and its cost
    extendable_generators::Vector{Bool}
    extendable_batteries::Vector{Bool}
    life_extension_cost_factor::Float64
    decommissioning_cost_factor::Float64

    # Sectoral demand for operational subproblems (M2)
    # sector_name => Matrix{Float64} (hours × nodes) - full annual demand per sector
    sectoral_demand::Dict{String, Matrix{Float64}}
    # sector_name => criticality weight (higher = more expensive to shed)
    sectoral_criticality::Dict{String, Float64}

    # Configurable parameters (previously hardcoded)
    reserve_margin::Float64             # Capacity adequacy reserve margin (e.g. 1.15 = 15% margin)
    # NPV-based retirement (calculate_unit_npv, solve_with_npv_iteration)
    npv_annual_return_rate::Float64     # Battery NPV revenue per year as a fraction of its power investment cost
    base_lcoe::Float64                  # Revenue per MWh a generator produces in the NPV ($/MWh)

    # Hours per year (indexed by year_idx; always 8760, leap years included)
    hours_per_year::Vector{Int}

    # Reserve parameters (for operational constraints in master)
    reserve_static_default_ratio::Float64   # Default static reserve as fraction of demand
    reserve_static_requirement::Dict{Int, Float64}  # Per-bus static reserve (MW)
    reserve_dynamic_requirement::Dict{Int, Float64}  # Per-bus dynamic reserve (MW)
    reserve_duration::Dict{Int, Float64}    # Per-node hours of stored energy behind a battery's reserve (no entry: 1)
    dynamic_reserve_contribution::Float64   # Fraction of rated_power for dynamic reserve
    loss_of_reserve_static::Float64         # Penalty $/MW for unmet static reserve
    loss_of_reserve_dynamic::Float64        # Penalty $/MW for unmet dynamic reserve

    # Inertia parameters
    inertia_limit::Float64                  # System inertia requirement (MWs)
    loss_of_inertia_penalty::Float64        # Penalty $/MWs for inertia shortfall

    # CO2
    fuel_co2::Dict{String, Float64}        # Fuel → CO2 factor (t/MWh_fuel)
    co2_cost::Float64                       # $/t CO2

    # Transmission line data (for DC power flow in master)
    transmission_lines::Vector{Tuple{Int,Int}}      # (from_bus, to_bus) per physical line
    transmission_reactances::Vector{Float64}        # Per-line reactance (pu)
    transmission_capacities::Vector{Float64}        # Per-line MW capacity
    transmission_resistances::Vector{Float64}       # Per-line resistance (pu) for the losses
    loss_model::String                               # "none", "linear", "pwl" or "quadratic" (line_losses.jl)
    pwl_loss_tolerance_mw::Float64                   # Error tolerance (MW) of the "pwl" segments

    # Solver
    solver_name::String
    threads::Int
    time_limit::Float64
    gap::Float64
    verbose::Bool
    solver_options::Dict{String, Any}

    # Bidding/offer cost curves for generators and candidate technologies
    gen_cost_curves::Dict{Int, Dict{Int, Vector{CostSegment}}}
    tech_cost_curves::Dict{Int, Dict{Int, Vector{CostSegment}}}
    bat_cost_curves::Dict{Int, Dict{Int, Vector{CostSegment}}}

    # RE targets (system, year) that replace the RE-1 trajectory: a myopic
    # run solves one year at a time, so its year's target comes from the
    # whole horizon's trajectory. Empty = RE-1.
    re_target_override::Dict{Tuple{Int,Int}, Float64}

    # --- CO2 budget, start-ups (as in the dispatch) ---
    # Annual CO2 budgets, one per system (empty = no budget). Each pays its
    # own violation penalty, as the dispatch's `co2_budget_groups`.
    co2_budget_groups::Vector{CO2BudgetGroup}
    # The dispatch commits units (unit commitment): the master's day
    # operation then has LP-relaxed commitment and start-up costs.
    unit_commitment::Bool
    # --- end ---
    # M2 (#89): fuel balance, fuel infrastructure and electrolyzers; nothing
    # when primary energy is off (master_fuel.jl)
    primary_energy::Union{Nothing, MasterFuelInput}
    # Units the NPV iteration retired (retire_units): their capacity is
    # already 0 in `generators` / `batteries`; this charges their
    # decommissioning in the first year (build_annual_asset_cost)
    npv_retired_units::Vector{RetiredUnit}
    # Renewable generation over demand per system the year before the first
    # modelled year, from which year 1's growth cap is measured
    # (re_share_anchor); a myopic year passes what the previous year
    # achieved. Empty = each system's initial share.
    re_share_anchor::Vector{Float64}
    # First step (0-based, within a year) of each representative day, the
    # same for every year (master_rep_days); empty = chosen from the
    # horizon-mean demand and renewable availability (master_rep_day_offsets)
    rep_day_offsets::Vector{Int}
    # Critical days (lowest renewable supply against demand) modelled with
    # the representative days, the days of the year each modelled day stands
    # for, and the hours a battery must sustain to count as firm
    # (master_day_plan, master_storage_firm_hours)
    critical_days::Int
    critical_day_offsets::Vector{Int}
    rep_day_weights::Vector{Float64}
    storage_firm_hours::Float64
    # Scheduled outages (outage_schedule) as availability factors per master
    # step (index = step, as rows of `base_demand`): `(generator, node)` →
    # factor, node 0 for all of the unit's buses; `(battery, 0)` → factor.
    # Empty = no outage (master_outage_factor).
    gen_outage_factors::Dict{Tuple{Int,Int}, Vector{Float64}}
    bat_outage_factors::Dict{Tuple{Int,Int}, Vector{Float64}}
    # Fuel price growth of the fuels block (year_master_input)
    fuel_price_growth::Dict{String, Float64}
    fuel_price_base_year::Int
    # MW each transmission corridor (bus pair) gained in earlier years of a
    # myopic run, taken off its transference_invest_max (corridor_invest_room)
    transfer_built::Dict{Tuple{Int,Int}, Float64}
    # Investment zones: sets of nodes whose candidates are decided together
    # (candidate_sites)
    investment_zones::Vector{Vector{Int}}
    # Solver options that solve the master when those of `solver_options` do
    # not decide it (`optimize_falling_back!`); empty = the status stands.
    # Set when the LP method of `solver_options` is ESFEX's, not the user's
    method_fallback::Dict{String, Any}
    # Years of the run planned before `years[1]` (a myopic year: those of the
    # masters before it), in which what takes years to build (`lead_time`)
    # may have been under construction (build_starts), and what each of them,
    # in order, left of max_annual_investment ($, budget_left)
    years_before::Int
    budget_left_before::Vector{Float64}

    # What each system of a merged run sets for itself, per node
    node_data::NodeData

    # The master requires firm capacity for each node's peak × reserve_margin
    # (add_capacity_adequacy_constraints!). false: no adequacy rows, no
    # shortfall variables (the system's `planning_reserve`)
    planning_reserve::Bool
end

# Constructor with defaults
function MasterProblemInput(;
    years::Vector{Int},
    base_year::Int = years[1],
    system_name::String = "primary",
    network::NetworkConfig,
    generators::Vector{GeneratorConfig},
    batteries::Vector{BatteryConfig},
    technologies::Vector{TechnologyConfig} = TechnologyConfig[],
    battery_technologies::Vector{BatteryTechnologyConfig} = BatteryTechnologyConfig[],
    base_demand::Matrix{Float64},
    demand_growth::Float64 = 0.0,
    discount_rate::Float64 = 0.05,
    max_annual_investment::Float64 = 1.0e10,
    budget_total::Bool = false,
    budget_slack_penalty::Float64 = 10.0,
    target_re_penetration::Float64 = 1.0,
    initial_re_penetration::Float64 = 0.0,
    min_re_increment::Float64 = 0.0,
    max_re_increment::Float64 = 1.0,
    system_node_ranges::Vector{SystemNodeRange} = SystemNodeRange[],
    loss_of_load_penalty::Float64 = 1.0e7,
    fre_penetration_loss_penalty::Float64 = 100.0,
    max_curtailment_ratio::Float64 = 0.05,
    curtailment_cost::Float64 = 20.0,
    temporal_resolution_hours::Int = 1,
    representative_days_per_year::Int = 2,
    min_day_separation::Int = 30,
    investment_resolution_hours::Int = 8760,
    use_tsam::Bool = false,
    tsam_period_start_hours::Vector{Vector{Int}} = Vector{Int}[],
    tsam_period_weights::Vector{Vector{Float64}} = Vector{Float64}[],
    tsam_day_period::Vector{Vector{Int}} = Vector{Int}[],
    tsam_inter_period_linking::Bool = true,
    extendable_generators::Vector{Bool} = Bool[],
    extendable_batteries::Vector{Bool} = Bool[],
    life_extension_cost_factor::Float64 = 0.05,
    decommissioning_cost_factor::Float64 = 0.10,
    sectoral_demand::Dict{String, Matrix{Float64}} = Dict{String, Matrix{Float64}}(),
    sectoral_criticality::Dict{String, Float64} = Dict{String, Float64}(),
    reserve_margin::Float64 = 1.15,
    npv_annual_return_rate::Float64 = 0.15,
    base_lcoe::Float64 = 93.0,
    hours_per_year::Vector{Int} = [hours_in_year(y) for y in years],
    reserve_static_default_ratio::Float64 = 0.15,
    reserve_static_requirement::Dict{Int, Float64} = Dict{Int, Float64}(),
    reserve_dynamic_requirement::Dict{Int, Float64} = Dict{Int, Float64}(),
    reserve_duration::Dict{Int, Float64} = Dict{Int, Float64}(),
    dynamic_reserve_contribution::Float64 = 0.5,
    loss_of_reserve_static::Float64 = 1.0e4,
    loss_of_reserve_dynamic::Float64 = 1.0e4,
    inertia_limit::Float64 = 0.0,
    loss_of_inertia_penalty::Float64 = 1.0e4,
    fuel_co2::Dict{String, Float64} = Dict{String, Float64}(),
    co2_cost::Float64 = 0.0,
    transmission_lines::Vector{Tuple{Int,Int}} = Tuple{Int,Int}[],
    transmission_reactances::Vector{Float64} = Float64[],
    transmission_capacities::Vector{Float64} = Float64[],
    transmission_resistances::Vector{Float64} = Float64[],
    loss_model::String = "quadratic",
    pwl_loss_tolerance_mw::Float64 = 0.01,
    solver_name::String = "highs",
    threads::Int = 4,
    time_limit::Float64 = 3600.0,
    gap::Float64 = 0.01,
    verbose::Bool = false,
    solver_options::Dict{String, Any} = Dict{String, Any}(),
    gen_cost_curves::Dict{Int, Dict{Int, Vector{CostSegment}}} = Dict{Int, Dict{Int, Vector{CostSegment}}}(),
    tech_cost_curves::Dict{Int, Dict{Int, Vector{CostSegment}}} = Dict{Int, Dict{Int, Vector{CostSegment}}}(),
    bat_cost_curves::Dict{Int, Dict{Int, Vector{CostSegment}}} = Dict{Int, Dict{Int, Vector{CostSegment}}}(),
    re_target_override::Dict{Tuple{Int,Int}, Float64} = Dict{Tuple{Int,Int}, Float64}(),
    co2_budget_groups::Vector{CO2BudgetGroup} = CO2BudgetGroup[],
    unit_commitment::Bool = false,
    primary_energy::Union{Nothing, MasterFuelInput} = nothing,
    npv_retired_units::Vector{RetiredUnit} = RetiredUnit[],
    re_share_anchor::Vector{Float64} = Float64[],
    rep_day_offsets::Vector{Int} = Int[],
    critical_days::Int = 0,
    critical_day_offsets::Vector{Int} = Int[],
    rep_day_weights::Vector{Float64} = Float64[],
    storage_firm_hours::Float64 = 0.0,
    gen_outage_factors::Dict{Tuple{Int,Int}, Vector{Float64}} = Dict{Tuple{Int,Int}, Vector{Float64}}(),
    bat_outage_factors::Dict{Tuple{Int,Int}, Vector{Float64}} = Dict{Tuple{Int,Int}, Vector{Float64}}(),
    fuel_price_growth::Dict{String, Float64} = Dict{String, Float64}(),
    fuel_price_base_year::Int = years[1],
    transfer_built::Dict{Tuple{Int,Int}, Float64} = Dict{Tuple{Int,Int}, Float64}(),
    investment_zones::Vector{Vector{Int}} = Vector{Int}[],
    method_fallback::Dict{String, Any} = Dict{String, Any}(),
    years_before::Int = 0,
    budget_left_before::Vector{Float64} = Float64[],
    node_data::NodeData = NodeData(),
    planning_reserve::Bool = false
)
    return MasterProblemInput(
        years, base_year,
        system_name, network, generators, batteries,
        technologies, battery_technologies,
        base_demand, demand_growth,
        discount_rate, max_annual_investment, budget_total, budget_slack_penalty,
        target_re_penetration, initial_re_penetration,
        min_re_increment, max_re_increment,
        system_node_ranges,
        loss_of_load_penalty, fre_penetration_loss_penalty,
        max_curtailment_ratio, curtailment_cost,
        temporal_resolution_hours, representative_days_per_year, min_day_separation,
        investment_resolution_hours,
        use_tsam, tsam_period_start_hours, tsam_period_weights,
        tsam_day_period, tsam_inter_period_linking,
        extendable_generators, extendable_batteries,
        life_extension_cost_factor, decommissioning_cost_factor,
        sectoral_demand, sectoral_criticality,
        reserve_margin, npv_annual_return_rate,
        base_lcoe,
        hours_per_year,
        reserve_static_default_ratio,
        reserve_static_requirement, reserve_dynamic_requirement,
        reserve_duration,
        dynamic_reserve_contribution,
        loss_of_reserve_static, loss_of_reserve_dynamic,
        inertia_limit, loss_of_inertia_penalty,
        fuel_co2, co2_cost,
        transmission_lines, transmission_reactances, transmission_capacities,
        transmission_resistances, loss_model, pwl_loss_tolerance_mw,
        solver_name, threads, time_limit, gap, verbose, solver_options,
        gen_cost_curves, tech_cost_curves, bat_cost_curves,
        re_target_override,
        co2_budget_groups, unit_commitment,
        primary_energy, npv_retired_units, re_share_anchor, rep_day_offsets,
        critical_days, critical_day_offsets, rep_day_weights, storage_firm_hours,
        gen_outage_factors, bat_outage_factors,
        fuel_price_growth, fuel_price_base_year, transfer_built, investment_zones,
        method_fallback, years_before, budget_left_before, node_data,
        planning_reserve
    )
end

"""
    CandidateSite

Where the master decides a candidate technology or battery technology: a
node that may build it, or the nodes of an investment zone that may. The
master holds one build, one capacity and one dispatch variable per site, and
each of the site's buses takes a fixed share of them (`candidate_sites`).

# Fields
- `node`: the site's first node, its label in variable and constraint names
- `nodes`: the site's nodes, in order (one, or those of its zone)
- `buses`: the buses that take a share of the site's build and output
- `shares`: the share of each of `buses`; they sum to 1
- `bus_nodes`: the node of each of `buses`
"""
struct CandidateSite
    node::Int
    nodes::Vector{Int}
    buses::Vector{Int}
    shares::Vector{Float64}
    bus_nodes::Vector{Int}
end

"""
    CandidateSites

The sites of one candidate technology or battery technology, in the order
of their first nodes, indexed and iterated like a vector of `CandidateSite`.

# Fields
- `list`: the sites
- `site_of_bus`: per bus, the index of the site it belongs to; 0 for a bus
  that takes no share of the candidate
- `share_of_bus`: per bus, its share of that site; 0.0 outside every site
"""
struct CandidateSites
    list::Vector{CandidateSite}
    site_of_bus::Vector{Int}
    share_of_bus::Vector{Float64}
end

Base.length(s::CandidateSites) = length(s.list)
Base.getindex(s::CandidateSites, i::Int) = s.list[i]
Base.iterate(s::CandidateSites, state...) = iterate(s.list, state...)
Base.eachindex(s::CandidateSites) = eachindex(s.list)
Base.keys(s::CandidateSites) = keys(s.list)
Base.isempty(s::CandidateSites) = isempty(s.list)
Base.eltype(::Type{CandidateSites}) = CandidateSite

"""
    MasterProblemVariables

Container for Master Problem decision variables.

# Investment Variables
- `tech_investment`: Technology capacity investment (MW), indexed
  [year of entry into service][technology][site] with the sites of
  `tech_sites[technology]`; no entry for a technology in a year its
  `lead_time` rules out (`build_starts`)
- `bat_tech_power_investment`: Battery technology power investment (MW),
  indexed [year][battery technology][site] with the sites of
  `bat_tech_sites[battery technology]`
- `bat_tech_capacity_investment`: Battery technology energy investment (MWh),
  indexed the same way
- `transfer_investment`: Transmission line investment (MW)
- `tech_sites`, `bat_tech_sites`: the sites of each candidate technology and
  battery technology (`CandidateSites`)

# Life Extension Variables (indexed by [year, unit, node])
- `gen_life_extension`: MW of a generator kept past its lifetime (continuous, `nothing` within it)
- `bat_life_extension`: MW of discharge power of a battery kept past its lifetime (same)

# RE Tracking (indexed by [(system, year)])
- `re_energy_ratio`: a system's renewable generation in a year over its
  demand (`define_re_share!`; in the Benders master the value it gives the
  representative days), the link from one year to the next year's growth
  cap (`add_re_growth_cap!`). NOT the RE share, which is renewable over
  total generation and net imports (`master_re_shares`); no upper bound

# Operational Variables (per representative day)
- `operational_subproblems`: Dict mapping (year, day) to PowerSystem models

# Slack Variables
- `slack_re_target`: renewable energy missing from the RE target (MWh/year)
  per (scenario, system, year), scenario 0 when deterministic; created with
  the representative days (`add_re_target_constraints!`). The renewable
  energy over the growth cap (`add_re_growth_cap!`, GWh/year) is in
  `model.ext[:re_cap_slack]`, keyed the same way.
- `slack_capacity`: Capacity adequacy shortfall (MW) per year per node
- `slack_budget`: Investment over the annual budget per year (M\$,
  `BUDGET_ROW_UNIT`)

# Capacity in service
- `capacity_state`: per year, the capacity built and still in service of each
  candidate unit, corridor, reservoir, converter and fuel build, as a state
  variable defined by one equality on the investment variables
  (`add_capacity_states!`); the hourly rows use it instead of the investment
  sum. Empty in the Benders master, which has no hourly rows.
"""
mutable struct MasterProblemVariables
    # Technology investment variables: Dict{year, Dict{tech_idx, Vector{VariableRef}}} (per site)
    tech_investment::Dict{Int, Dict{Int, Vector{VariableRef}}}
    bat_tech_power_investment::Dict{Int, Dict{Int, Vector{VariableRef}}}
    bat_tech_capacity_investment::Dict{Int, Dict{Int, Vector{VariableRef}}}
    transfer_investment::Dict{Int, Dict{Tuple{Int,Int}, VariableRef}}

    # Life extension: Dict{year, Dict{unit_idx, Vector{Union{VariableRef, Nothing}}}}
    gen_life_extension::Dict{Int, Dict{Int, Vector{Union{VariableRef, Nothing}}}}
    bat_life_extension::Dict{Int, Dict{Int, Vector{Union{VariableRef, Nothing}}}}

    # RE penetration per (system_idx, year_idx)
    # (a variable in the Benders master, an expression of the representative
    # days elsewhere: define_re_share!)
    re_energy_ratio::Dict{Tuple{Int,Int}, Union{VariableRef, AffExpr}}

    # Operational subproblems: (year_idx, day_idx) => (model, vars)
    operational_subproblems::Dict{Tuple{Int,Int}, Tuple{Model, PowerSystemVariables}}

    # Operational costs per year and day
    operational_costs::Dict{Int, Vector{AffExpr}}

    # Slack variables
    slack_re_target::Dict{Tuple{Int,Int,Int}, VariableRef}  # (scenario, system, year)
    slack_capacity::Dict{Tuple{Int,Int}, VariableRef}  # (year, node) => slack
    slack_budget::Dict{Int, VariableRef}

    # Inter-period SOC linking (TSAM, Kotzur et al. 2018): year_idx =>
    # (bat_idx, node_idx, day) => the inter-day state, the SOC (MWh) at the
    # start of day `day` (0-based, 0..D-1) of the year; year-cyclic
    inter_period_soc::Dict{Int, Dict{Tuple{Int,Int,Int}, VariableRef}}

    # The same state for the candidate battery technologies: year_idx =>
    # (bat_tech_idx, site_idx, day), the site as in bat_tech_sites
    inter_period_bat_tech_soc::Dict{Int, Dict{Tuple{Int,Int,Int}, VariableRef}}

    # Inter-period reservoir-level linking (TSAM seasonal hydro): year_idx =>
    # (gen_idx, node_idx, day) => the reservoir energy (MWh-eq) at the start
    # of each day of the year, the same inter-day state as inter_period_soc,
    # so water can be carried across seasons (filled in spring and drawn down
    # in summer) instead of being cyclic within each period.
    inter_period_reservoir::Dict{Int, Dict{Tuple{Int,Int,Int}, VariableRef}}

    # Reservoir capacity investment: year => gen_idx => Vector{VariableRef} (per node, MWh)
    reservoir_investment::Dict{Int, Dict{Int, Vector{VariableRef}}}

    # Investment period grouping: how many years per investment period
    # (derived from investment_resolution_hours ÷ 8760)
    years_per_inv_period::Int

    # Converter investment: period-start year => ("acdc" | "freq", converter idx) => MW
    converter_investment::Dict{Int, Dict{Tuple{String,Int}, VariableRef}}
    # CO2 budget violation (t): (scenario idx, 0 = deterministic; year; group) => slack
    co2_budget_violation::Dict{Tuple{Int,Int,Int}, VariableRef}
    # M2 (#89): fuel storage/transport and electrolyzer builds (nothing
    # without primary energy)
    fuel::Union{Nothing, MasterFuelVariables}
    # Capacity in service per year: key (see `add_capacity_states!`) =>
    # state variable, or 0 when nothing can be built
    capacity_state::Dict{Tuple, AffExpr}
    # Sites of each candidate technology and battery technology
    tech_sites::Vector{CandidateSites}
    bat_tech_sites::Vector{CandidateSites}
end

"""
    UnitOperation

What the solved master did with each existing unit in one scenario (one
entry, probability 1, for a deterministic master), read by
`calculate_unit_npv`. Keys are `(kind, unit index, bus, year index)` with
kind `:gen` or `:bat`; values are per modelled year, undiscounted, in the
master's cost unit:
- `energy`: MWh the generator produced, its representative days (or TSAM
  periods) scaled to the year as the master scales their cost;
- `operating_cost`: what the master charges the unit for that operation:
  fuel (`fuel_cost`, its offer curve, or with primary energy on the fuel it
  burns at the fuel's price), maintenance,
  CO2 price, LP-relaxed start-ups; for a battery maintenance on charge and
  discharge and its throughput (or offer-curve) cost;
- `asset_cost`: its share of `build_annual_asset_cost`: fixed O&M on the
  capacity in service, life extension and decommissioning;
- `fuel_cost`: the fuel part of a generator's `operating_cost`, and
  `fuel_growth` its yearly growth factor in the master (the
  `price_growth_rate` of the fuel it burns, from the fuels block or the
  primary-energy tank, × a scenario's `fuel_price_growth`), for the
  years past the modelled ones (`calculate_unit_npv`'s `extra_years`).
`discount_rate` is the scenario's (base rate × its multiplier),
`multipliers` its `ScenarioMultipliers` (`nothing` when deterministic).
"""
struct UnitOperation
    probability::Float64
    discount_rate::Float64
    energy::Dict{Tuple{Symbol,Int,Int,Int}, Float64}
    operating_cost::Dict{Tuple{Symbol,Int,Int,Int}, Float64}
    asset_cost::Dict{Tuple{Symbol,Int,Int,Int}, Float64}
    fuel_cost::Dict{Tuple{Symbol,Int,Int,Int}, Float64}
    fuel_growth::Dict{Tuple{Symbol,Int,Int,Int}, Float64}
    multipliers::Any
end

UnitOperation(probability::Float64, discount_rate::Float64; multipliers = nothing) =
    UnitOperation(probability, discount_rate,
        (Dict{Tuple{Symbol,Int,Int,Int}, Float64}() for _ in 1:5)..., multipliers)

"""
    MasterProblemResult

Solution output from the Master Problem.

# Fields
- `status`: Solver termination status
- `objective`: Total NPV cost (\$)
- `solve_time`: Solve time (seconds)

## Investment Decisions
- `tech_investment`: Technology investments [year, tech, node] (MW)
- `bat_tech_power_investment`: Battery technology power investments [year, bat_tech, node] (MW)
- `bat_tech_capacity_investment`: Battery technology energy investments [year, bat_tech, node] (MWh)
- `transfer_investment`: Transmission investments [year, (i,j)] (MW)

## Life Decisions
- `gen_life_extension`: [year, gen, node] share of the generator in service:
    1.0 within its original `life_time` (and before it enters service, when
    nothing is retired); past it, the life-extended MW over
    the (degraded) capacity the master could keep (0.0 = retired). Not MW: the
    capacity is in `cumulative_gen_capacity`
- `bat_life_extension`: the same share for batteries [year, bat, node]
    (life-extended MW over the degraded discharge power)

## Summary Metrics
- `total_investment_by_year`: overnight cost spent in each year (\$,
    undiscounted): what the annual budget limits. A build is paid in the year
    it enters service, one with a `lead_time` in equal parts over the years
    before it (`outlay_years`)
- `total_investment_before`: the same for each of the `years_before` the
    first modelled year, in order (a myopic year's builds with a `lead_time`)
- `budget_spent`: what counts against the annual budget per year index
    (\$, with `budget_scope: total` the year's operating cost too), 0 the year
    before the first modelled one, -1 the one before it; empty without a
    budget. The myopic runner hands what is left to the next years
    (`budget_left_before`)
- `budget_investment`: the investment in `budget_spent`, the capital paid
    in each of those years (\$). With `budget_scope: total` the dispatch of a
    year operates on what it leaves of the budget
- `total_operational_cost_by_year`: Operating cost per year (\$, undiscounted):
    the representative days' (or TSAM periods') cost scaled to the year,
    CO2-budget violations included; the expected value over the scenarios in
    a stochastic master; the subproblems' cost in Benders. The annual asset
    costs (fixed O&M, life extension, decommissioning) are not included
- `re_penetration_by_year`: Achieved RE share per year: the renewable
    generation of the representative days (or TSAM periods) over their total
    generation (`is_renewable_unit`), both scaled to the year (all systems
    together; the expected value in a stochastic master)
- `re_penetration_by_system`: the same per system
- `re_demand_share_by_system`: each system's renewable generation over its
    demand per year (`re_energy_ratio`), the share the growth cap is
    measured on (`add_re_growth_cap!`): the myopic runner measures the next
    year's cap from it
- `cumulative_capacity_by_year`: Cumulative capacity by technology and year

## Units' operation
- `unit_operation`: each existing unit's generation and costs per year and
    scenario (`UnitOperation`), for `calculate_unit_npv`; empty unless the
    result was extracted with `unit_operation = true`

## Investment annuities
- `annuity_cost_by_year`: the investment annuities paid in each year (\$,
    undiscounted): every build in service that year pays
    `capital_recovery_factor` × its overnight cost, what the objective
    charges (base costs and discount rate in a stochastic master)
- `annuity_streams`: `(build year index, life in years, annuity per year)`
    of the builds, summed per build year and life: a stream is paid in the
    `annuity_years` of its build year and life (the myopic runner adds the
    streams of earlier years to each year's reported cost)
"""
struct MasterProblemResult
    # Status
    status::MOI.TerminationStatusCode
    objective::Float64
    solve_time::Float64

    # Technology investment decisions (per-technology, not per-generator)
    tech_investment::Dict{Int, Dict{Int, Vector{Float64}}}           # year => tech_idx => [per-bus MW]
    bat_tech_power_investment::Dict{Int, Dict{Int, Vector{Float64}}} # year => bat_tech_idx => [per-bus MW]
    bat_tech_capacity_investment::Dict{Int, Dict{Int, Vector{Float64}}} # year => bat_tech_idx => [per-bus MWh]
    transfer_investment::Dict{Int, Dict{Tuple{Int,Int}, Float64}}

    # Life decisions (per existing unit)
    gen_life_extension::Dict{Int, Dict{Int, Vector{Float64}}}
    bat_life_extension::Dict{Int, Dict{Int, Vector{Float64}}}

    # Summary
    total_investment_by_year::Vector{Float64}
    total_operational_cost_by_year::Vector{Float64}
    re_penetration_by_year::Vector{Float64}
    re_penetration_by_system::Dict{String, Vector{Float64}}  # system_name => [per-year RE]

    # Cumulative capacities for existing units (year => unit_idx => [per-bus])
    cumulative_gen_capacity::Dict{Int, Dict{Int, Vector{Float64}}}
    cumulative_bat_capacity::Dict{Int, Dict{Int, Vector{Float64}}}
    cumulative_bat_power::Dict{Int, Dict{Int, Vector{Float64}}}

    # Cumulative capacities for technology investments (year => tech_idx => [per-bus])
    cumulative_tech_capacity::Dict{Int, Dict{Int, Vector{Float64}}}
    cumulative_bat_tech_power::Dict{Int, Dict{Int, Vector{Float64}}}
    cumulative_bat_tech_capacity::Dict{Int, Dict{Int, Vector{Float64}}}

    # Reservoir capacity investment: year => gen => nodes (MWh)
    reservoir_investment::Dict{Int, Dict{Int, Vector{Float64}}}

    # Converter investment: year => ("acdc" | "freq", converter idx) => MW built that year
    converter_investment::Dict{Int, Dict{Tuple{String,Int}, Float64}}
    # M2 (#89): fuel infrastructure and electrolyzers built by the master
    # (extract_master_fuel_solution); empty without primary energy
    fuel_investment::Dict{String, Any}
    # Each existing unit's operation and costs in the solved plan, for the
    # NPV (extract_master_solution(...; unit_operation = true)); empty
    # unless asked for
    unit_operation::Vector{UnitOperation}
    # Investment annuities paid per year (undiscounted)
    annuity_cost_by_year::Vector{Float64}
    # The annuity streams behind them: (build year, life in years, annuity
    # per year), summed over the builds of a year with the same life
    annuity_streams::Vector{Tuple{Int, Float64, Float64}}
    # Renewable generation over demand per system and year (re_energy_ratio)
    re_demand_share_by_system::Dict{String, Vector{Float64}}
    # Overnight cost spent in the years of the run before the first modelled
    # one, in order (input.years_before)
    total_investment_before::Vector{Float64}
    # Money counted against the annual budget per year, 0 and below = the
    # years before the first modelled one (add_budget_constraints!)
    budget_spent::Dict{Int, Float64}
    # The investment in it: the capital paid in each of those years
    budget_investment::Dict{Int, Float64}
end

# Without the fuel builds (no primary energy)
MasterProblemResult(args::Vararg{Any, 21}) =
    MasterProblemResult(args..., Dict{String, Any}())
# Without the units' operation
MasterProblemResult(args::Vararg{Any, 22}) =
    MasterProblemResult(args..., UnitOperation[])
# Without the annuities
MasterProblemResult(args::Vararg{Any, 23}) =
    MasterProblemResult(args..., Float64[])
# Without the annuity streams
MasterProblemResult(args::Vararg{Any, 24}) =
    MasterProblemResult(args..., Tuple{Int, Float64, Float64}[])
# Without the renewable share of demand
MasterProblemResult(args::Vararg{Any, 25}) =
    MasterProblemResult(args..., Dict{String, Vector{Float64}}())
# Without the money of the years before
MasterProblemResult(args::Vararg{Any, 26}) =
    MasterProblemResult(args..., Float64[], Dict{Int, Float64}())
# Without the investment of each year's budget
MasterProblemResult(args::Vararg{Any, 28}) =
    MasterProblemResult(args..., Dict{Int, Float64}())

"""
    BendersResult

Output of the Benders decomposition solver for the master problem.

# Fields
- `solution`: the recovered `MasterProblemResult`
- `objective`: best upper bound found (total NPV cost, \$)
- `iterations`: number of Benders iterations performed
- `gap`: final relative optimality gap (UB - LB) / |UB|
- `lb_history`: lower bound per iteration (master objective)
- `ub_history`: upper bound per iteration (investment + subproblem cost)
- `solve_time`: total wall-clock time (seconds)
- `converged`: the gap closed within the tolerance. Otherwise the loop
  stopped before (`benders_max_iterations`, or a master it could not solve)
  and `solution` is the best plan found, `gap` away from the lower bound at
  most; `solution.status` says why it stopped (`ITERATION_LIMIT`, or the
  master's status)
- `curtailment_excess_mwh`: MWh/year the plan's years curtail above their
  annual curtailment limits, summed over systems and years (the monolithic
  master's `curtailment_excess_mwh`); 0 within them
"""
struct BendersResult
    solution::MasterProblemResult
    objective::Float64
    iterations::Int
    gap::Float64
    lb_history::Vector{Float64}
    ub_history::Vector{Float64}
    solve_time::Float64
    converged::Bool
    curtailment_excess_mwh::Float64
end

# =============================================================================
# Stochastic Programming Types
# =============================================================================

"""
    ScenarioMultipliers

Cost and parameter multipliers for a stochastic scenario (all 1.0 by default).

# Fields
- `invest_cost_renewables::Float64`: Investment cost of renewable technologies
- `invest_cost_conventional::Float64`: Investment cost of non-renewable technologies
- `fuel_cost::Float64`: Fuel cost of generators (incl. PWL fuel curves) and technologies,
  and the fuel prices of the master fuel balance
- `maintenance_cost::Float64`: Maintenance cost of generators, batteries and technologies
- `invest_cost_storage::Float64`: Battery technology investment (power and energy)
- `invest_cost_transmission::Float64`: Transmission investment cost
- `discount_rate::Float64`: Scenario discount rate = base rate × multiplier
- `demand_growth::Float64`: Annual demand factor, demand × m^(year_idx − 1)
- `fuel_price_growth::Float64`: Annual fuel price factor, fuel × m^(year_idx − 1)
- `carbon_price::Float64`: CO2 cost
- `gen_fixed_cost::Float64`: Fixed O&M (\$/MW/year) of generators, technologies,
  batteries and battery technologies
- `gen_decommissioning_cost::Float64`: Decommissioning cost of existing generators
- `bat_decommissioning_cost::Float64`: Decommissioning cost of existing batteries
- `bat_invest_cost_power::Float64`: Battery technology power investment (× `invest_cost_storage`)
- `bat_invest_cost_capacity::Float64`: Battery technology energy investment (× `invest_cost_storage`)
- `penalty_loss_of_load::Float64`: Loss-of-load penalty (sectoral penalties included)
- `penalty_loss_of_reserve::Float64`: Static and dynamic reserve shortfall penalties
- `penalty_curtailment::Float64`: Curtailment cost
- `penalty_fre_penetration::Float64`: RE-penetration shortfall penalty
- `gen_start_up_cost::Float64`: Generator start-up cost (LP start-ups of the master)
- `bat_maintenance_cost::Float64`: Battery maintenance only (× `maintenance_cost`)
- `transmission_cost_per_mw_km::Float64`: Flow cost of lines with a per-MW·km
  cost (inter-system links, the lines' `flow_cost`)
- `converter_invest_cost::Float64`: AC/DC and frequency converter investment
- `converter_variable_cost::Float64`: AC/DC and frequency converter variable cost
- `penalty_co2_budget_violation::Float64`: CO2 budget violation penalty
- `fuel_import_cost`: per-node fuel import cost
- `penalty_loss_of_fuel_supply`: fuel shortfall and excess-supply penalty
- `fuel_storage_invest_cost`: fuel storage investment cost
- `fuel_transport_cost`: fuel route transport cost and route investment cost
- `electrolyzer_invest_cost`, `electrolyzer_fixed_cost`,
  `electrolyzer_variable_cost`, `electrolyzer_water_cost`: electrolyzer costs
"""
Base.@kwdef struct ScenarioMultipliers
    invest_cost_renewables::Float64 = 1.0
    invest_cost_conventional::Float64 = 1.0
    fuel_cost::Float64 = 1.0
    maintenance_cost::Float64 = 1.0
    invest_cost_storage::Float64 = 1.0
    invest_cost_transmission::Float64 = 1.0
    discount_rate::Float64 = 1.0
    demand_growth::Float64 = 1.0
    fuel_price_growth::Float64 = 1.0
    carbon_price::Float64 = 1.0
    gen_fixed_cost::Float64 = 1.0
    gen_decommissioning_cost::Float64 = 1.0
    bat_decommissioning_cost::Float64 = 1.0
    bat_invest_cost_power::Float64 = 1.0
    bat_invest_cost_capacity::Float64 = 1.0
    penalty_loss_of_load::Float64 = 1.0
    penalty_loss_of_reserve::Float64 = 1.0
    penalty_curtailment::Float64 = 1.0
    penalty_fre_penetration::Float64 = 1.0
    # --- Start-ups, battery maintenance, MW·km flows, converters, CO2 budget ---
    gen_start_up_cost::Float64 = 1.0
    bat_maintenance_cost::Float64 = 1.0
    transmission_cost_per_mw_km::Float64 = 1.0
    converter_invest_cost::Float64 = 1.0
    converter_variable_cost::Float64 = 1.0
    penalty_co2_budget_violation::Float64 = 1.0
    # --- end ---
    # ── M2 (#89): fuel chain and electrolyzers (master_fuel.jl) ──
    fuel_import_cost::Float64 = 1.0
    penalty_loss_of_fuel_supply::Float64 = 1.0
    fuel_storage_invest_cost::Float64 = 1.0
    fuel_transport_cost::Float64 = 1.0
    electrolyzer_invest_cost::Float64 = 1.0
    electrolyzer_fixed_cost::Float64 = 1.0
    electrolyzer_variable_cost::Float64 = 1.0
    electrolyzer_water_cost::Float64 = 1.0
    # ── end M2 ──
end

# The original ten positional multipliers; the others stay at 1.0
ScenarioMultipliers(invest_cost_renewables, invest_cost_conventional, fuel_cost,
                    maintenance_cost, invest_cost_storage, invest_cost_transmission,
                    discount_rate, demand_growth, fuel_price_growth, carbon_price) =
    ScenarioMultipliers(; invest_cost_renewables, invest_cost_conventional, fuel_cost,
                        maintenance_cost, invest_cost_storage, invest_cost_transmission,
                        discount_rate, demand_growth, fuel_price_growth, carbon_price)

"""
    Scenario

Stochastic scenario definition.

# Fields
- `name::String`: Scenario identifier
- `probability::Float64`: Probability weight (0-1, sum to 1)
- `multipliers::ScenarioMultipliers`: Cost/parameter multipliers
"""
struct Scenario
    name::String
    probability::Float64
    multipliers::ScenarioMultipliers
end

"""
    StochasticMasterInput

Input for stochastic Master Problem with multiple scenarios.

Extends MasterProblemInput with scenario information.
"""
struct StochasticMasterInput
    base_input::MasterProblemInput
    scenarios::Vector{Scenario}
    use_stochastic::Bool
end

# =============================================================================
# NPV Calculation Types
# =============================================================================

"""
    UnitNPV

NPV calculation result for a single unit.

# Fields
- `unit_type::String`: "generator" or "battery"
- `unit_idx::Int`: Unit index
- `node::Int`: Bus index (the master's location of the unit)
- `system::String`: System name (for multi-system)
- `npv::Float64`: Net present value
- `remaining_lifetime::Float64`: Modelled years the unit is in service in the plan
- `recommend_retirement::Bool`: NPV below the threshold: retire it
"""
struct UnitNPV
    unit_type::String
    unit_idx::Int
    node::Int
    system::String
    npv::Float64
    remaining_lifetime::Float64
    recommend_retirement::Bool
end

"""
    NPVIterationResult

Result from NPV-based iterative retirement analysis.

# Fields
- `iterations::Int`: Number of master solves
- `converged::Bool`: The last solve left no unit below the threshold
- `final_result::MasterProblemResult`: Final solution
- `forced_retirements::Vector{UnitNPV}`: Units forced to retire
- `npv_history::Vector{Dict{String, Float64}}`: per master solve, the NPV of
  every unit evaluated (`"generator_g_bus"`, `"battery_b_bus"`)
"""
struct NPVIterationResult
    iterations::Int
    converged::Bool
    final_result::MasterProblemResult
    forced_retirements::Vector{UnitNPV}
    npv_history::Vector{Dict{String, Float64}}
end

# =============================================================================
# MGA/SPORES Types
# =============================================================================

"""
    MGAResult

Result container for MGA/SPORES (Modeling to Generate Alternatives /
Spatially-explicit Practically Optimal REsultS).

Contains multiple near-optimal alternatives with diverse investment patterns.

# Fields
- `alternatives::Vector{MasterProblemResult}`: All solutions (index 1 = cost-optimal)
- `num_alternatives::Int`: Total number of alternatives (including cost-optimal)
- `slack_fraction::Float64`: Near-optimal slack parameter ε
- `optimal_cost::Float64`: Cost-optimal objective value C*
- `alternative_costs::Vector{Float64}`: Actual cost of each alternative
- `diversity_objectives::Vector{Float64}`: Diversity objective for alternatives 2..K
- `failures::Vector{String}`: One line per alternative asked for that the solver
  did not solve (which one, and the status of its solve); empty when all are there
"""
struct MGAResult
    alternatives::Vector{MasterProblemResult}
    num_alternatives::Int
    slack_fraction::Float64
    optimal_cost::Float64
    alternative_costs::Vector{Float64}
    diversity_objectives::Vector{Float64}
    # Tag for each non-optimal alternative naming the SPORES objective
    # that produced it (e.g. "hsj_diversity", "min_total_build",
    # "capacity_scores"). For the classical MGA loop every entry is
    # "hsj_diversity"; for SPORES runs each entry matches one of the
    # SporesObjective values in the Python schema. Length matches
    # ``diversity_objectives``; empty for back-compat with old result
    # files that predate the SPORES roadmap.
    objective_labels::Vector{String}
    failures::Vector{String}
end

# Without failures
MGAResult(alternatives::Vector{MasterProblemResult}, num_alternatives::Int,
          slack_fraction::Float64, optimal_cost::Float64,
          alternative_costs::Vector{Float64}, diversity_objectives::Vector{Float64},
          objective_labels::Vector{String}) =
    MGAResult(alternatives, num_alternatives, slack_fraction, optimal_cost,
              alternative_costs, diversity_objectives, objective_labels, String[])

# Convenience constructor for back-compat with sites that don't pass
# labels (e.g., old test fixtures): defaults the labels to all
# "hsj_diversity", which is what every pre-SPORES caller did.
function MGAResult(
    alternatives::Vector{MasterProblemResult},
    num_alternatives::Int,
    slack_fraction::Float64,
    optimal_cost::Float64,
    alternative_costs::Vector{Float64},
    diversity_objectives::Vector{Float64},
)
    labels = fill("hsj_diversity", length(diversity_objectives))
    return MGAResult(alternatives, num_alternatives, slack_fraction,
                     optimal_cost, alternative_costs,
                     diversity_objectives, labels)
end

