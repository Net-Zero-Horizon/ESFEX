"""
primary_energy.jl - Primary Energy Supply Chain Model

Models primary energy flows (fuels) with multi-scale temporal resolution
and integration with the electrical system, considering non-electric demands.

Temporal Scales:
- Primary Period: supply limits and fuel shipments (configurable, 24 h default)
- Hourly (time step): the fuel tanks and every use of fuel

Each node has one tank, balanced per time step:
    level[t+1] = level[t] + (local supply_t + arrivals_t) * efficiency
                 - drawn_t - departures_t
    drawn_t + shortfall_t >= fuel for power_t + non-electric consumption_t
A period's route shipment leaves its origin evenly over the period's steps
and arrives at the destination after the route's transit delay, net of
transport losses; fuel still in transit when a rolling-horizon window's
committed steps end arrives in the next window (`in_transit_arrivals`).
Local supply per step is free within the period's limit. The `Hydrogen` tank
also receives the hydrogen of the dispatch electrolyzers at its node.

Fuel storage and transport capacity are not decided here: the master problem
builds them (`master_fuel.jl`, which reuses these builders for each
representative day) and the dispatch sees them as existing capacity.

Constants:
- KG_PER_TONNE: electrolyzer output (kg) → hydrogen tank units (t)
"""

using JuMP: @variable, @constraint, @expression, @objective, Model, AffExpr
using JuMP: value, VariableRef, add_to_expression!, lower_bound, upper_bound

# Electrolyzer hydrogen (kg, `electrolyzer_h2_per_mwh`) enters the Hydrogen
# tank in tonnes
const KG_PER_TONNE = 1000.0

# The fuel whose tank receives the electrolyzers' hydrogen
const HYDROGEN_FUEL = "Hydrogen"

# =============================================================================
# Temporal Period Mapping
# =============================================================================

"""
    TemporalMapping

Internal struct to hold temporal period mappings.
"""
struct TemporalMapping
    # Number of periods at each scale
    num_primary_periods::Int
    num_investment_periods::Int

    # Period indices
    primary_period_indices::Vector{Int}
    investment_period_indices::Vector{Int}

    # Mappings
    hour_to_primary_period::Dict{Int, Int}
    primary_to_investment_period::Dict{Int, Int}
    hours_in_primary_period::Dict{Int, Vector{Int}}
    primary_periods_in_investment_period::Dict{Int, Vector{Int}}
end

"""
    create_temporal_mapping(hours, primary_resolution, investment_resolution; offset = 0)

Create temporal period mappings for multi-scale optimization.

The primary periods are those of the calendar: `offset` is the number of
steps of the period in progress that came before the window's first step, so
the window's first period holds only the rest of it (`primary_resolution -
offset` steps). A rolling-horizon window that starts inside a period then
shares that period with the window before it (see `period_quota_carry`).
The last period ends with the window.
"""
function create_temporal_mapping(
    hours::Int,
    primary_resolution::Int,
    investment_resolution::Int;
    offset::Int = 0
)::TemporalMapping
    # Primary periods
    period_length = primary_resolution > 0 ? primary_resolution : hours

    hour_to_primary_period = Dict{Int, Int}()
    hours_in_primary_period = Dict{Int, Vector{Int}}()

    num_primary_periods = 0
    start_h = 1
    len = period_length - mod(offset, period_length)
    while start_h <= hours
        end_h = min(hours, start_h + len - 1)
        num_primary_periods += 1
        hours_in_primary_period[num_primary_periods] = collect(start_h:end_h)
        for h in start_h:end_h
            hour_to_primary_period[h] = num_primary_periods
        end
        start_h = end_h + 1
        len = period_length
    end
    primary_period_indices = collect(1:num_primary_periods)

    # Investment periods (typically spans entire simulation)
    inv_period_length = min(investment_resolution, hours)
    if inv_period_length <= 0
        inv_period_length = hours
    end

    num_investment_periods = cld(hours, inv_period_length)
    investment_period_indices = collect(1:num_investment_periods)

    primary_to_investment_period = Dict{Int, Int}()
    primary_periods_in_investment_period = Dict{Int, Vector{Int}}()

    for inv_p in 1:num_investment_periods
        primary_periods_in_investment_period[inv_p] = Int[]
        start_hour_inv = (inv_p - 1) * inv_period_length + 1
        end_hour_inv = min(hours, inv_p * inv_period_length)

        for p in primary_period_indices
            if !isempty(hours_in_primary_period[p])
                first_hour_p = hours_in_primary_period[p][1]
                if first_hour_p >= start_hour_inv && first_hour_p <= end_hour_inv
                    primary_to_investment_period[p] = inv_p
                    push!(primary_periods_in_investment_period[inv_p], p)
                end
            end
        end
    end

    return TemporalMapping(
        num_primary_periods,
        num_investment_periods,
        primary_period_indices,
        investment_period_indices,
        hour_to_primary_period,
        primary_to_investment_period,
        hours_in_primary_period,
        primary_periods_in_investment_period
    )
end

# =============================================================================
# Input Data Preparation
# =============================================================================

"""
    _cumulative_capacity(input, kind, fuel, idx) -> Float64

Capacity built in earlier windows: `input.cumulative_capacities[kind][fuel][idx]`
with `kind` "storage" (idx = node) or "transport" (idx = route), 0 if absent.
"""
function _cumulative_capacity(input::PrimaryEnergyInput, kind::String, fuel::String, idx::Int)
    by_fuel = get(input.cumulative_capacities, kind, nothing)
    by_fuel isa AbstractDict || return 0.0
    by_idx = get(by_fuel, fuel, nothing)
    by_idx isa AbstractDict || return 0.0
    return Float64(get(by_idx, idx, 0.0))
end

"""
    _window_start_hour(input) -> Int

Absolute horizon hour at which the window starts: hour 0 is Jan 1 of
`base_year` and every modelled year is 8760 h long.
"""
_window_start_hour(input::PrimaryEnergyInput) =
    (input.year - input.base_year) * HOURS_STD_YEAR + input.year_hour_offset

"""
    _transit_steps(fuel, route, step_hours) -> Int

Transit delay of `route` for `fuel`, in time steps of `step_hours` hours
(`transport_transit_days_per_100km` × distance / 100, rounded).
"""
function _transit_steps(fuel::FuelConfig, route::TransportRoute, step_hours::Int)
    days = fuel.transport_transit_days_per_100km * route.distance_km / 100.0
    return max(0, round(Int, days * 24.0 / max(step_hours, 1)))
end

"""
    _delivered_fraction(fparams, route) -> Float64

Share of a shipment that reaches the destination (transport losses per 100 km).
"""
_delivered_fraction(fparams::FuelRouteParams, route::TransportRoute) =
    max(0.0, 1.0 - fparams.transport_losses * route.distance_km / 100.0)

"""
    _storage_efficiency(input, fuel_name) -> Float64

Efficiency applied to a tank's inflows (`storage_efficiency` of the fuel's
infrastructure, 1 when the fuel has none). Every unit bought or shipped to a
node enters its tank, so a default below 1 lost that share of all fuel (the
0.8 it was cost a fifth of every fuel the user gave no efficiency).
"""
function _storage_efficiency(input::PrimaryEnergyInput, fuel_name::String)
    haskey(input.infrastructure, fuel_name) &&
        return input.infrastructure[fuel_name].storage_efficiency
    return 1.0
end

"""
    _period_offset(input) -> Int

Steps of the calendar's primary period in progress that came before the
window's first step (0 when the window starts with a period). The periods
count from the start of the year.
"""
function _period_offset(input::PrimaryEnergyInput)
    len = input.primary_energy_resolution
    len > 0 || return 0
    return mod(input.year_hour_offset ÷ max(input.step_hours, 1), len)
end

"""
    _supply_quota(input, fuel, n, steps) -> Float64

Fuel the source at node `n` can supply over the window's `steps`: the annual
availability for their share of the year, reduced inside a source disruption.
"""
function _supply_quota(input::PrimaryEnergyInput, fuel::FuelConfig, n::Int, steps)
    hours_in_p = length(steps)
    step_h = max(input.step_hours, 1)
    # The annual availability is for the whole year: a window gets the share
    # of the year its steps cover (not the whole of it each window)
    fraction = hours_in_p * step_h / Float64(hours_in_year(input.year))
    # Source disruption: scale availability by the fraction of these steps'
    # hours that fall inside the disruption window (reduced to
    # disruption_availability there). Step s covers the absolute hours
    # [window_hour0 + (s-1)*step_h, window_hour0 + s*step_h), hour 0 being
    # Jan 1 of base_year.
    disruption_mult = 1.0
    if fuel.disruption_end_hour > fuel.disruption_start_hour && hours_in_p > 0
        window_hour0 = _window_start_hour(input)
        n_cut = sum(steps) do s
            h0 = window_hour0 + (s - 1) * step_h
            max(0, min(h0 + step_h, fuel.disruption_end_hour) -
                   max(h0, fuel.disruption_start_hour))
        end
        frac_cut = n_cut / (hours_in_p * step_h)
        disruption_mult = (1.0 - frac_cut) +
            frac_cut * fuel.disruption_availability
    end
    return fuel.max_availability[n] * fraction * disruption_mult
end

"""
    _quota_carry(input, kind, fuel_name, idx) -> Float64

Quota of the window's first period carried from the window before it
(`input.period_quota_carry`): `kind` "supply" (idx = node) or "transport"
(idx = route). 0 without one, and when the window starts with a period.
"""
function _quota_carry(input::PrimaryEnergyInput, kind::String, fuel_name::AbstractString, idx::Int)
    input.period_quota_carry === nothing && return 0.0
    _period_offset(input) == 0 && return 0.0
    by_fuel = get(input.period_quota_carry, kind, nothing)
    by_fuel === nothing && return 0.0
    carried = get(by_fuel, fuel_name, nothing)
    (carried === nothing || idx > length(carried)) && return 0.0
    return carried[idx]
end

"""
    _route_availability(route_masks, route, steps) -> Float64

Mean availability of `route` over `steps` (its scheduled outages; 1 without).
"""
function _route_availability(route_masks, route::TransportRoute, steps)
    rmask = get(route_masks, route.route_id, nothing)
    rmask === nothing && return 1.0
    inside = [t for t in steps if t <= length(rmask)]
    isempty(inside) && return 1.0
    return sum(rmask[t] for t in inside) / length(inside)
end

"""
    fuel_prices(input) -> Dict{String, Vector{Float64}}

Price of each fuel at each node in the input's year ([`fuel_price`](@ref)).
"""
fuel_prices(input::PrimaryEnergyInput) = Dict{String, Vector{Float64}}(
    fuel.name => [fuel_price(input, fuel, n) for n in 1:input.num_nodes] for fuel in input.fuels)

"""
    prepare_fuel_data(input, temporal)

Prepare fuel supply limits and demand requirements per period.
"""
function prepare_fuel_data(input::PrimaryEnergyInput, temporal::TemporalMapping)
    years_diff = input.year - input.base_year

    # The year's fuel prices, per node
    adjusted_prices = fuel_prices(input)

    # Max supply per period: the quota of the period's steps in the window.
    # A first period that began in the window before this one also gets the
    # quota that window left of it (negative when it used this part's too).
    max_supply_periodic = Dict{String, Dict{Int, Dict{Int, Float64}}}()
    for fuel in input.fuels
        max_supply_periodic[fuel.name] = Dict{Int, Dict{Int, Float64}}()
        for n in 1:input.num_nodes
            max_supply_periodic[fuel.name][n] = Dict{Int, Float64}()
            for p in temporal.primary_period_indices
                quota = _supply_quota(input, fuel, n, temporal.hours_in_primary_period[p])
                if p == 1
                    carried = _quota_carry(input, "supply", fuel.name, n)
                    carried == 0 || (quota = max(0.0, quota + carried))
                end
                max_supply_periodic[fuel.name][n][p] = quota
            end
        end
    end

    # Non-electric demand per period
    ne_demand_periodic = Dict{Tuple{String, String}, Dict{Int, Dict{Int, Float64}}}()
    for ne_config in input.non_electric_demand
        key = (ne_config.fuel, ne_config.sector)
        ne_demand_periodic[key] = Dict{Int, Dict{Int, Float64}}()

        growth_factor = (1 + ne_config.growth_rate)^years_diff

        for n in 1:input.num_nodes
            ne_demand_periodic[key][n] = Dict{Int, Float64}()
            annual_demand = ne_config.annual_demand[n] * growth_factor

            if annual_demand > 1e-6
                for p in temporal.primary_period_indices
                    steps_in_p = temporal.hours_in_primary_period[p]
                    if isempty(steps_in_p)
                        continue
                    end

                    # Month of the period's mid-point, in hours of the year
                    year_h = Float64(hours_in_year(input.year))
                    mid_hour = input.year_hour_offset + (mean(steps_in_p) - 1) * input.step_hours
                    month_idx = clamp(floor(Int, mid_hour / (year_h / 12)) + 1, 1, 12)
                    # Monthly factors relative to their mean (shares summing to 1
                    # and multipliers averaging 1 both keep the annual total)
                    sf = ne_config.seasonal_factors
                    sf_mean = isempty(sf) ? 0.0 : mean(sf)
                    seasonal_factor = sf_mean > 0 ? sf[month_idx] / sf_mean : 1.0

                    # Scale demand to this period's share of the year
                    fraction_of_year = length(steps_in_p) * input.step_hours / year_h
                    ne_demand_periodic[key][n][p] = annual_demand * seasonal_factor * fraction_of_year
                end
            end
        end
    end

    return adjusted_prices, max_supply_periodic, ne_demand_periodic
end


"""
    scheduled_arrival(input, fuel_name, n, t) -> Float64

Fuel shipped in an earlier window that reaches node `n` at step `t`
(`input.scheduled_arrivals`), 0 without one. The amount is given, not
chosen, so it is the only fuel that may overflow
(`fuel_arrival_overflow_hourly`).
"""
function scheduled_arrival(input::PrimaryEnergyInput, fuel_name::AbstractString, n::Int, t::Int)
    input.scheduled_arrivals === nothing && return 0.0
    due = get(input.scheduled_arrivals, fuel_name, nothing)
    (due === nothing || n > size(due, 1) || t > size(due, 2)) && return 0.0
    return Float64(due[n, t])
end

# A unit of fuel missing at a node costs at least this many times the
# dearest unit bought: the shortfall must never be a cheaper fuel than the
# real one
const FUEL_SHORTAGE_PRICE_FACTOR = 10.0

"""
    fuel_shortage_penalty(input, fuel, price, n=1)

Price of a unit of `fuel` missing at node `n` (`fuel_loss_of_supply_hourly`):
its system's `loss_of_fuel_supply`, or `FUEL_SHORTAGE_PRICE_FACTOR` × the
dearest unit bought (the year's `price` plus the fuel's largest import cost)
when that is higher. The fuel a
unit burns is covered by what is drawn from the tank plus this shortfall, so
below the fuel price the shortfall was a cheaper fuel: units ran on it instead
of buying fuel.
"""
function fuel_shortage_penalty(input::PrimaryEnergyInput, fuel::FuelConfig, price::Float64,
                               n::Int = 1)
    bought = price + maximum(fuel.import_cost; init = 0.0)
    return max(node_penalty(input, :loss_of_fuel_supply, input.loss_of_fuel_supply_penalty, n),
               FUEL_SHORTAGE_PRICE_FACTOR * bought)
end

# $/MWh of fuel that stands for the price of a free fuel in the end levels of
# its tanks, so that they too decide what is bought; the size of the costs
# PyPSA-Eur adds to separate equal solutions (`noisy_costs`)
const FREE_FUEL_END_PRICE = 0.01

"""
    end_level_prices(fuel, price) -> (short, over)

Prices of a unit of `fuel` a tank is below (`short`) and above (`over`) its
initial level at the end of a dispatch window, on top of the stock's value in
`pe_supply_cost` (`add_tank_end_levels!`). `short` is the dearest unit bought
(the year's `price` plus the fuel's largest import cost), so refilling pays
wherever fuel can be had; `over` is the `price` the stock was credited, so
fuel above the level is worth nothing.
"""
function end_level_prices(fuel::FuelConfig, price::Float64)
    free = FREE_FUEL_END_PRICE * (fuel.energy_content > 0 ? fuel.energy_content : 1.0)
    return (short = max(price + maximum(fuel.import_cost; init = 0.0), free),
            over = max(price, free))
end

# A sector's demand for a fuel below this (fuel units in a period) is none
const NE_DEMAND_MIN = 1e-6

"""
    ne_required(ne_demand, key, n, p) -> Float64

Non-electric demand of `key = (fuel, sector)` at node `n` in primary period
`p` (`prepare_fuel_data`), 0 where there is none.
"""
function ne_required(ne_demand::AbstractDict, key, n::Int, p::Int)
    haskey(ne_demand, key) || return 0.0
    by_period = get(ne_demand[key], n, nothing)
    by_period === nothing && return 0.0
    required = get(by_period, p, 0.0)
    return required > NE_DEMAND_MIN ? required : 0.0
end

# =============================================================================
# Nodes a fuel reaches
# =============================================================================

"""
    pe_node_roles(input, ne_demand, generator_nodes; candidates = false) -> PENodeRoles

What each node does with each fuel in a dispatch window or a day of the
master. A node `reach`es a fuel when it has a tank of it (configured or built
earlier) or a level carried over from the previous window, an end of one of
the fuel's routes, fuel of it in transit to it, a coupled unit that burns it
(`generator_nodes`: unit index => the nodes where it can burn it) or
non-electric demand for it. The master (`candidates`) counts a tank it may
build as one; route capacity it builds only on the routes. Elsewhere the fuel can be neither stored, shipped nor used, so
every variable of it there is 0 at the optimum. Of the nodes it reaches, it
`holds` some only with a tank or a carried-over level (`initial_storage_level`
is a share of the configured tank: without one it is no level), and it is
`use`d only by a unit or a non-electric demand there: a
node that only passes the fuel on needs neither a level nor a shortfall. On
Cuba (136 nodes, 5 fuels) most pairs of fuel and node are such. Hydrogen
keeps every role at every node: the electrolyzers' output fills its tank at
their node.
"""
function pe_node_roles(input::PrimaryEnergyInput, ne_demand, generator_nodes::AbstractDict;
                       candidates::Bool = false)
    n_nodes = input.num_nodes
    reach, holds, uses = (Dict{String, Vector{Bool}}() for _ in 1:3)
    for fuel in input.fuels
        name = fuel.name
        if name == HYDROGEN_FUEL
            for d in (reach, holds, uses)
                d[name] = fill(true, n_nodes)
            end
            continue
        end
        h, u, r = (fill(false, n_nodes) for _ in 1:3)
        mark!(flags, n) = (1 <= n <= n_nodes) && (flags[n] = true)
        initial = input.initial_storage_levels === nothing ? nothing :
                  get(input.initial_storage_levels, name, nothing)
        for n in 1:n_nodes
            if fuel.storage_capacity[n] > 0 ||
               _cumulative_capacity(input, "storage", name, n) > 0 ||
               (candidates && master_fuel_storage_limit(input, name, n) > 0) ||
               (initial !== nothing && n <= length(initial) && initial[n] > 0)
                mark!(h, n)
            end
        end
        for (g, fuel_info) in input.generator_fuel_map
            first(fuel_info) == name || continue
            foreach(n -> mark!(u, n), get(generator_nodes, g, Int[]))
        end
        for ((f, _), by_node) in ne_demand
            f == name || continue
            for (n, by_period) in by_node
                any(>(1e-6), values(by_period)) && mark!(u, n)
            end
        end
        r .= h .| u
        for route in input.transport_routes
            haskey(route.fuel_params, name) || continue
            mark!(r, route.from_node)
            mark!(r, route.to_node)
        end
        sched = input.scheduled_arrivals === nothing ? nothing :
                get(input.scheduled_arrivals, name, nothing)
        if sched !== nothing
            for n in 1:min(n_nodes, size(sched, 1))
                any(>(0), view(sched, n, :)) && mark!(r, n)
            end
        end
        reach[name], holds[name], uses[name] = r, h, u
    end
    return PENodeRoles(reach, holds, uses)
end

"""
    pe_generator_nodes(ps_vars, bus_to_node) -> Dict{Int, Vector{Int}}

Nodes of each dispatch unit's buses (`bus_to_node` empty: bus = node), the
nodes at which `couple_primary_energy_to_power_system!` couples it.
"""
function pe_generator_nodes(ps_vars, bus_to_node::AbstractVector{<:Integer})
    node_of(b) = isempty(bus_to_node) ? b : bus_to_node[b]
    return Dict{Int, Vector{Int}}(
        g => unique!([node_of(b) for b in buses])
        for (g, buses) in enumerate(ps_vars.buses_of_gen))
end

"""
    _node_variables(model, flags, unused, n_nodes, n_cols, base_name)

A [node, column] matrix of nonnegative variables: one per entry at the nodes
`flags` marks, the fixed-zero `unused` at the others (`flags` = nothing:
every node).
"""
function _node_variables(model::Model, flags, unused, n_nodes::Int, n_cols::Int,
                         base_name::String)
    flags === nothing && return @variable(model, [n=1:n_nodes, c=1:n_cols],
                                          lower_bound = 0, base_name = base_name)
    M = fill(unused, n_nodes, n_cols)
    for n in 1:n_nodes
        flags[n] || continue
        for c in 1:n_cols
            M[n, c] = @variable(model, lower_bound = 0, base_name = "$(base_name)[$(n),$(c)]")
        end
    end
    return M
end

# A variable's value, 0 for the fixed-zero stand-in (not asked of the solver)
_pe_value(vars, v) = v === vars.unused ? 0.0 : value(v)

# Node flags of one role and fuel (nothing: every node)
_role(nodes, role::Symbol, fuel_name) =
    nodes === nothing ? nothing : getfield(nodes, role)[fuel_name]
_has(nodes, role::Symbol, fuel_name, n) =
    nodes === nothing || getfield(nodes, role)[fuel_name][n]

# =============================================================================
# Variable Creation
# =============================================================================

"""
    build_primary_energy_variables!(model, input, temporal, ne_demand; nodes=nothing,
                                    generator_nodes=nothing)

Create all primary energy decision variables. A variable exists only where
it can be non-zero:
- a fuel's route flow on the routes that carry it (`route.fuel_params`), a
  `DenseAxisArray` `[route, period]`; a fuel no route carries has none;
- a sector's consumption of a fuel and its shortfall at the nodes and periods
  with that demand (`ne_required(ne_demand, ...) > 0`), `SparseAxisArray`s
  `[node, period]` and `[node, hour]`; a fuel and sector without demand have
  none.

With `nodes` (see `pe_node_roles`), a fuel's other variables exist only where
a node needs them: its flows at the nodes it reaches, its level where it is
held, its shortfall where it is used, and a unit's fuel at the unit's nodes
(`generator_nodes`).
One variable fixed at 0 (`vars.unused`) stands for the rest, one per model
(the master's days share it).
"""
function build_primary_energy_variables!(
    model::Model,
    input::PrimaryEnergyInput,
    temporal::TemporalMapping,
    ne_demand::AbstractDict;
    nodes::Union{Nothing, PENodeRoles} = nothing,
    generator_nodes = nothing
)::PrimaryEnergyVariables
    unused = nothing
    if nodes !== nothing
        unused = get!(model.ext, :pe_unused) do
            v = @variable(model, base_name = "pe_unused")
            fix(v, 0.0)
            v
        end
    end
    n_nodes = input.num_nodes
    n_hours = input.hours
    n_primary = temporal.num_primary_periods
    n_invest = temporal.num_investment_periods

    fuel_names = [f.name for f in input.fuels]

    # Collect sectors
    sectors = Set{String}()
    for ne in input.non_electric_demand
        push!(sectors, ne.sector)
    end

    # Fuel storage and transport are built by the master problem only
    # (master_fuel.jl); a window sees them as existing capacity
    # (cumulative_capacities) or, in the master's own day model, as capacity
    # expressions (add_primary_energy_constraints!). The dispatch builds none.
    transport_inv = Dict{String, Matrix{VariableRef}}()
    storage_inv = Dict{String, Matrix{VariableRef}}()

    # =========================================================================
    # Primary Period Variables
    # =========================================================================

    fuel_supply_pp = Dict{String, Matrix{VariableRef}}()
    fuel_transport_pp = Dict{String, JuMP.Containers.DenseAxisArray}()
    ne_consumption_pp = Dict{Tuple{String, String}, JuMP.Containers.SparseAxisArray}()
    ne_short_pp = Dict{Tuple{String, String}, JuMP.Containers.SparseAxisArray}()
    # (fuel, sector) => the (node, period) pairs with demand
    ne_demanded = Dict{Tuple{String, String}, Function}()
    excess_supply_pp = Dict{String, Matrix{VariableRef}}()
    transport_step = Dict{String, Dict{Int, Vector{VariableRef}}}()

    for fuel_name in fuel_names
        reach = _role(nodes, :reach, fuel_name)
        # Fuel supply [node, period]
        fuel_supply_pp[fuel_name] = _node_variables(model, reach, unused,
            n_nodes, n_primary, "pp_supply_$(fuel_name)")

        # Fuel transport [route, period] on the routes that carry the fuel,
        # and what each step of the period ships [route => step] (they add
        # up to the period's): one variable per period in each of its steps'
        # tank balances made the barrier's factor dense
        carried = [r for (r, route) in enumerate(input.transport_routes)
                   if haskey(route.fuel_params, fuel_name)]
        if !isempty(carried)
            fuel_transport_pp[fuel_name] = @variable(model,
                [r=carried, p=1:n_primary],
                lower_bound = 0,
                base_name = "pp_transport_$(fuel_name)"
            )
            steps = Dict{Int, Vector{VariableRef}}()
            for r in carried
                steps[r] = @variable(model, [t=1:n_hours], lower_bound = 0,
                                     base_name = "hr_transport_$(fuel_name)_r$(r)")
            end
            transport_step[fuel_name] = steps
        end

        # Excess supply [node, period] - Enabled to match Python legacy
        # Slack variable to allow exceeding max_supply_periodic if needed for feasibility
        # This allows importing more fuel than the periodic limit when necessary (with high cost penalty)
        excess_supply_pp[fuel_name] = _node_variables(model, reach, unused,
            n_nodes, n_primary, "pp_excess_supply_$(fuel_name)")

        # Non-electric consumption per sector and its shortfall, where the
        # sector demands the fuel
        for sector in sectors
            key = (fuel_name, sector)
            demanded(n, p) = ne_required(ne_demand, key, n, p) > 0
            any(demanded(n, p) for n in 1:n_nodes, p in 1:n_primary) || continue
            ne_demanded[key] = demanded
            ne_consumption_pp[key] = variables_where(demanded, model, n_nodes, n_primary,
                                                     "pp_ne_$(fuel_name)_$(sector)")
            ne_short_pp[key] = variables_where(demanded, model, n_nodes, n_primary,
                                               "pp_ne_short_$(fuel_name)_$(sector)")
        end
    end

    # =========================================================================
    # Hourly Operational Variables
    # =========================================================================

    storage_level_hr = Dict{String, Matrix{VariableRef}}()
    storage_in_hr = Dict{String, Matrix{VariableRef}}()
    storage_out_hr = Dict{String, Matrix{VariableRef}}()
    fuel_for_power_hr = Dict{Int, Matrix{VariableRef}}()
    ne_consumption_hr = Dict{Tuple{String, String}, JuMP.Containers.SparseAxisArray}()
    loss_supply_hr = Dict{String, Matrix{VariableRef}}()
    arrival_overflow_hr = Dict{String, JuMP.Containers.SparseAxisArray}()

    for fuel_name in fuel_names
        reach = _role(nodes, :reach, fuel_name)
        # Storage level (includes hour T+1 for final state), where it is held
        storage_level_hr[fuel_name] = _node_variables(model, _role(nodes, :holds, fuel_name),
            unused, n_nodes, n_hours + 1, "hr_storage_$(fuel_name)")

        # Local supply into the tank / fuel drawn for consumption [node, hour]
        storage_in_hr[fuel_name] = _node_variables(model, reach, unused,
            n_nodes, n_hours, "hr_storage_in_$(fuel_name)")

        storage_out_hr[fuel_name] = _node_variables(model, reach, unused,
            n_nodes, n_hours, "hr_storage_out_$(fuel_name)")

        # Consumption the tank cannot cover (fuel shortfall) [node, hour],
        # where the fuel is used
        loss_supply_hr[fuel_name] = _node_variables(model, _role(nodes, :uses, fuel_name),
            unused, n_nodes, n_hours, "hr_loss_supply_$(fuel_name)")

        # Fuel of an earlier window's shipment that does not enter the tank:
        # only where one arrives
        if any(scheduled_arrival(input, fuel_name, n, t) > 0 for n in 1:n_nodes, t in 1:n_hours)
            arrival_overflow_hr[fuel_name] = variables_where(
                (n, t) -> scheduled_arrival(input, fuel_name, n, t) > 0,
                model, n_nodes, n_hours, "hr_arrival_overflow_$(fuel_name)")
        end

        # Hourly NE consumption per sector, in the periods with that demand
        for sector in sectors
            key = (fuel_name, sector)
            haskey(ne_demanded, key) || continue
            in_period = ne_demanded[key]
            ne_consumption_hr[key] = variables_where(
                (n, t) -> in_period(n, temporal.hour_to_primary_period[t]),
                model, n_nodes, n_hours, "hr_ne_$(fuel_name)_$(sector)")
        end
    end

    # Fuel for power generation [gen_idx, node, hour]: with `nodes`, only at
    # the unit's nodes
    for (gen_idx, fuel_info) in input.generator_fuel_map
        at = nothing
        if nodes !== nothing
            at = fill(false, n_nodes)
            for n in get(generator_nodes, gen_idx, Int[])
                1 <= n <= n_nodes && (at[n] = true)
            end
        end
        fuel_for_power_hr[gen_idx] = _node_variables(model, at, unused,
            n_nodes, n_hours, "hr_fuel_power_gen$(gen_idx)")
    end

    return PrimaryEnergyVariables(
        transport_inv,
        storage_inv,
        fuel_supply_pp,
        fuel_transport_pp,
        ne_consumption_pp,
        excess_supply_pp,
        storage_level_hr,
        storage_in_hr,
        storage_out_hr,
        fuel_for_power_hr,
        ne_consumption_hr,
        loss_supply_hr,
        arrival_overflow_hr,
        ne_short_pp,
        transport_step,
        Dict{String, Dict{Int, VariableRef}}(),   # add_tank_end_levels!
        Dict{String, Dict{Int, VariableRef}}(),
        nodes,
        unused
    )
end

# =============================================================================
# Constraints
# =============================================================================

"""
    add_primary_energy_constraints!(model, vars, input, temporal, adjusted_prices,
                                    max_supply, ne_demand; outage_masks,
                                    storage_extra=nothing, transport_extra=nothing,
                                    cyclic=false, nodes=nothing)

Add all primary energy constraints to the model.

With `nodes` (see `pe_node_roles`), a fuel gets constraints only where a node
needs them: its balance where it reaches, its level limits where it is held,
its coverage where it is used; its variables elsewhere are the fixed-zero
`vars.unused`.

`outage_masks` holds the scheduled interruptions of the window, as
availability factors in [0, 1] per step (1 = no outage):
- `"fuel_storage"` => fuel => [node × step]: the tank's contents are locked
  in proportion to the outage (frozen at a full outage, so the node's fuel
  only passes through), and its minimum levels do not apply;
- `"fuel_route"` => route_id => [step]: the route's capacity in a period is
  scaled by the period's mean factor (shipments are per period).

Tank and route capacities are the configured ones plus what earlier windows
or years built (`input.cumulative_capacities`). The master's day model adds
its own builds through `storage_extra(fuel, node)` and
`transport_extra(fuel, route)`, which return expressions of its investment
variables (`master_fuel.jl`). `cyclic=true` ends each tank at its starting
level instead of fixing the starting level (a representative day).
"""
function add_primary_energy_constraints!(
    model::Model,
    vars::PrimaryEnergyVariables,
    input::PrimaryEnergyInput,
    temporal::TemporalMapping,
    adjusted_prices::Dict{String, Vector{Float64}},
    max_supply::Dict{String, Dict{Int, Dict{Int, Float64}}},
    ne_demand::Dict{Tuple{String, String}, Dict{Int, Dict{Int, Float64}}};
    outage_masks::Dict{String, Any} = Dict{String, Any}(),
    storage_extra = nothing,
    transport_extra = nothing,
    cyclic::Bool = false,
    nodes::Union{Nothing, PENodeRoles} = nothing
)
    n_nodes = input.num_nodes
    n_hours = input.hours
    reaches(fuel_name, n) = _has(nodes, :reach, fuel_name, n)
    holds(fuel_name, n) = _has(nodes, :holds, fuel_name, n)
    uses(fuel_name, n) = _has(nodes, :uses, fuel_name, n)

    # Scheduled outages (1.0 = available)
    tank_masks = get(outage_masks, "fuel_storage", Dict{String, Matrix{Float64}}())
    route_masks = get(outage_masks, "fuel_route", Dict{String, Vector{Float64}}())
    function tank_avail(fuel_name, n, t)
        mask = get(tank_masks, fuel_name, nothing)
        (mask === nothing || n > size(mask, 1) || t > size(mask, 2)) && return 1.0
        return mask[n, t]
    end

    fuel_names = [f.name for f in input.fuels]
    fuel_by_name = Dict(f.name => f for f in input.fuels)

    sectors = Set{String}()
    for ne in input.non_electric_demand
        push!(sectors, ne.sector)
    end

    # =========================================================================
    # II. Primary Period Constraints (supply limits, NE demand, shipments)
    # =========================================================================

    for p in temporal.primary_period_indices
        inv_p = get(temporal.primary_to_investment_period, p, 1)
        days_in_p = length(temporal.hours_in_primary_period[p]) * input.step_hours / 24.0

        for fuel_name in fuel_names
            for n in 1:n_nodes
                reaches(fuel_name, n) || continue
                # Supply limit (with excess slack)
                max_sup = get(get(max_supply[fuel_name], n, Dict()), p, Inf)
                @constraint(model,
                    vars.fuel_supply_periodic[fuel_name][n, p] <=
                    max_sup + vars.fuel_excess_supply_periodic[fuel_name][n, p],
                    base_name = "pp_max_supply_$(fuel_name)_$(n)_$(p)"
                )

                # NE demand satisfaction
                for sector in sectors
                    key = (fuel_name, sector)
                    required = ne_required(ne_demand, key, n, p)
                    required > 0 || continue
                    @constraint(model,
                        vars.non_electric_consumption_periodic[key][n, p] <= required,
                        base_name = "pp_ne_max_$(fuel_name)_$(sector)_$(n)_$(p)"
                    )
                    # Each sector's unmet demand has its own slack, priced at
                    # non_electric_demand_loss (one shared fuel slack used to
                    # cover every sector at once).
                    @constraint(model,
                        vars.non_electric_consumption_periodic[key][n, p] +
                        vars.ne_demand_shortfall_periodic[key][n, p] >= required,
                        base_name = "pp_ne_satisfy_$(fuel_name)_$(sector)_$(n)_$(p)"
                    )
                end
            end

            # Transport capacity constraints (route-based, units/day)
            for (r, route) in enumerate(input.transport_routes)
                if !haskey(route.fuel_params, fuel_name)
                    continue
                end
                fparams = route.fuel_params[fuel_name]
                base_daily_cap = fparams.capacity

                # Look up cumulative capacity using route index
                cumul_cap = _cumulative_capacity(input, "transport", fuel_name, r)
                inv_cap = transport_extra === nothing ? 0.0 : transport_extra(fuel_name, r)

                total_daily_cap = base_daily_cap + cumul_cap + inv_cap

                # Scheduled route outage: the period's mean availability
                avail = _route_availability(route_masks, route,
                                            temporal.hours_in_primary_period[p])
                period_cap = total_daily_cap * days_in_p * avail
                # A first period that began in the window before this one:
                # plus the capacity that window left of it
                if p == 1 && period_cap isa Real
                    carried = _quota_carry(input, "transport", fuel_name, r)
                    carried == 0 || (period_cap = max(0.0, period_cap + carried))
                end

                @constraint(model,
                    vars.fuel_transport_periodic[fuel_name][r, p] <= period_cap,
                    base_name = "pp_transport_cap_$(fuel_name)_r$(r)_$(p)"
                )
            end
        end
    end

    # =========================================================================
    # III. Shipments per time step
    # =========================================================================
    # Each step ships its own quantity on a route (fuel_transport_step); a
    # period's steps add up to the period's route flow, which carries the
    # route's capacity and cost. A step's shipment leaves the origin tank in
    # that step and reaches the destination tank transit-delay steps later,
    # net of the transport losses. (A period's flow used to leave evenly over
    # its steps: a flat delivery even to nodes without a tank, and one
    # variable in all its steps' balances, which made the barrier slow.) Fuel shipped in an earlier window and still in transit
    # arrives as scheduled (input.scheduled_arrivals); fuel this window ships
    # in its committed steps but delivers later is carried to the next window
    # by in_transit_arrivals.

    steps_in_period = Dict(p => length(temporal.hours_in_primary_period[p])
                           for p in temporal.primary_period_indices)
    arrivals = Dict{String, Matrix{AffExpr}}()
    departures = Dict{String, Matrix{AffExpr}}()
    for fuel_name in fuel_names
        fuel = fuel_by_name[fuel_name]
        arr = [AffExpr(0.0) for _ in 1:n_nodes, _ in 1:n_hours]
        dep = [AffExpr(0.0) for _ in 1:n_nodes, _ in 1:n_hours]
        if haskey(vars.fuel_transport_periodic, fuel_name)
            flow = vars.fuel_transport_periodic[fuel_name]
            for (r, route) in enumerate(input.transport_routes)
                haskey(route.fuel_params, fuel_name) || continue
                ship = vars.fuel_transport_step[fuel_name][r]
                fparams = route.fuel_params[fuel_name]
                delivered = _delivered_fraction(fparams, route)
                delay = _transit_steps(fuel, route, input.step_hours)
                from_ok = 1 <= route.from_node <= n_nodes
                to_ok = 1 <= route.to_node <= n_nodes
                for p in temporal.primary_period_indices
                    @constraint(model,
                        sum(ship[t] for t in temporal.hours_in_primary_period[p]; init = AffExpr(0.0)) ==
                        flow[r, p],
                        base_name = "pp_transport_steps_$(fuel_name)_r$(r)_$(p)")
                end
                for t in 1:n_hours
                    from_ok && add_to_expression!(dep[route.from_node, t], ship[t])
                    s = t - delay
                    if to_ok && s >= 1
                        add_to_expression!(arr[route.to_node, t], delivered, ship[s])
                    end
                end
            end
        end
        # A scheduled arrival is given, not chosen: what the tank cannot
        # take of it overflows (the only fuel that may leave the balance)
        overflow = get(vars.fuel_arrival_overflow_hourly, fuel_name, nothing)
        for n in 1:n_nodes, t in 1:n_hours
            due = scheduled_arrival(input, fuel_name, n, t)
            due == 0 && continue
            add_to_expression!(arr[n, t], due)
            (overflow === nothing || !haskey(overflow, (n, t))) && continue
            add_to_expression!(arr[n, t], -1.0, overflow[n, t])
            @constraint(model, overflow[n, t] <= due,
                base_name = "hr_arrival_overflow_max_$(fuel_name)_$(n)_$(t)")
        end
        arrivals[fuel_name] = arr
        departures[fuel_name] = dep
    end

    # =========================================================================
    # IV. Hourly Operational Constraints (the tanks)
    # =========================================================================

    # (configured, built earlier, total) tank capacity at node n
    function tank_capacity(fuel, fuel_name, n, inv_p)
        base_cap = fuel.storage_capacity[n]
        cumul_cap = _cumulative_capacity(input, "storage", fuel_name, n)
        inv_cap = storage_extra === nothing ? 0.0 : storage_extra(fuel_name, n)
        return base_cap, cumul_cap, base_cap + cumul_cap + inv_cap
    end

    for fuel_name in fuel_names
        fuel = fuel_by_name[fuel_name]
        for n in 1:n_nodes
            holds(fuel_name, n) || continue
            if cyclic
                lvl = vars.fuel_storage_level_hourly[fuel_name]
                @constraint(model, lvl[n, 1] == lvl[n, n_hours + 1],
                    base_name = "hr_storage_cyclic_$(fuel_name)_$(n)")
                continue
            end
            initial_level = if input.initial_storage_levels !== nothing &&
                               haskey(input.initial_storage_levels, fuel_name) &&
                               n <= length(input.initial_storage_levels[fuel_name])
                input.initial_storage_levels[fuel_name][n]
            else
                fuel.initial_storage_level[n] * fuel.storage_capacity[n]
            end
            @constraint(model,
                vars.fuel_storage_level_hourly[fuel_name][n, 1] == initial_level,
                base_name = "hr_storage_initial_$(fuel_name)_$(n)"
            )
        end
    end

    # Tank balances of the Hydrogen fuel, for the electrolyzer coupling
    h2_balance = Matrix{Any}(nothing, n_nodes, n_hours)

    for t in 1:n_hours
        p = temporal.hour_to_primary_period[t]
        inv_p = get(temporal.primary_to_investment_period, p, 1)

        for fuel_name in fuel_names
            fuel = fuel_by_name[fuel_name]
            storage_eff = _storage_efficiency(input, fuel_name)

            for n in 1:n_nodes
                reaches(fuel_name, n) || continue
                # Tank balance:
                #   level[t+1] = level[t] + (local supply + arrivals [+ H2]) * eff
                #                - drawn - departures
                # The Hydrogen tank also receives the dispatch electrolyzers'
                # output, added by couple_primary_energy_to_power_system!.
                inflow = AffExpr(0.0)
                add_to_expression!(inflow, vars.fuel_storage_in_hourly[fuel_name][n, t])
                add_to_expression!(inflow, arrivals[fuel_name][n, t])
                balance = @constraint(model,
                    vars.fuel_storage_level_hourly[fuel_name][n, t+1] ==
                    vars.fuel_storage_level_hourly[fuel_name][n, t] +
                    storage_eff * inflow -
                    vars.fuel_storage_out_hourly[fuel_name][n, t] -
                    departures[fuel_name][n, t],
                    base_name = "hr_storage_balance_$(fuel_name)_$(n)_$(t)"
                )
                fuel_name == HYDROGEN_FUEL && (h2_balance[n, t] = balance)

                base_cap, cumul_cap, total_cap = tank_capacity(fuel, fuel_name, n, inv_p)

                # Max dispatch rate: a fraction of the tank capacity per hour,
                # so per step × step_hours. Only where there is a tank: a node
                # without one draws whatever it holds.
                if haskey(input.infrastructure, fuel_name) && (base_cap > 0 || cumul_cap > 0)
                    infra = input.infrastructure[fuel_name]
                    if infra.max_hourly_dispatch_rate >= 0
                        @constraint(model,
                            vars.fuel_storage_out_hourly[fuel_name][n, t] <=
                            infra.max_hourly_dispatch_rate * input.step_hours * total_cap,
                            base_name = "hr_storage_dispatch_rate_$(fuel_name)_$(n)_$(t)"
                        )
                    end
                end

                # Minimum storage level (after each step; the initial level is
                # given). Not while the tank is out of service.
                if fuel.min_storage_level > 0 && base_cap > 0 && tank_avail(fuel_name, n, t) >= 1.0
                    @constraint(model,
                        vars.fuel_storage_level_hourly[fuel_name][n, t+1] >=
                        fuel.min_storage_level * base_cap,
                        base_name = "hr_storage_min_$(fuel_name)_$(n)_$(t)"
                    )
                end

                # Maximum storage level. A node without any tank capacity
                # holds nothing: its fuel passes through within the step (it
                # used to be unbounded, a free buffer within the window).
                # Where the fuel is not held its level is the fixed 0.
                if holds(fuel_name, n)
                    @constraint(model,
                        vars.fuel_storage_level_hourly[fuel_name][n, t+1] <= total_cap,
                        base_name = "hr_storage_max_$(fuel_name)_$(n)_$(t)"
                    )
                end

                # Coverage only where the fuel is used: elsewhere
                # nothing burns it (no unit, no non-electric demand)
                uses(fuel_name, n) || continue

                # Fuel needed for power + NE consumption <= drawn + shortfall
                fuel_for_power = AffExpr(0.0)
                for (gen_idx, fuel_info) in input.generator_fuel_map
                    gen_fuel_name, _, _, _ = fuel_info
                    if gen_fuel_name == fuel_name
                        add_to_expression!(fuel_for_power,
                            vars.fuel_for_power_hourly[gen_idx][n, t])
                    end
                end

                # NE consumption of the sectors that demand the fuel here
                ne_hourly = AffExpr(0.0)
                for sector in sectors
                    key = (fuel_name, sector)
                    ne_required(ne_demand, key, n, p) > 0 || continue
                    add_to_expression!(ne_hourly,
                        vars.non_electric_consumption_hourly[key][n, t])
                end

                # Hourly NE demand limit per sector: each hour's NE consumption
                # cannot exceed periodic_demand / hours_in_period
                n_hours_in_p = steps_in_period[p]
                for sector in sectors
                    key = (fuel_name, sector)
                    required_periodic = ne_required(ne_demand, key, n, p)
                    required_periodic > 0 || continue
                    @constraint(model,
                        vars.non_electric_consumption_hourly[key][n, t] <=
                        required_periodic / n_hours_in_p,
                        base_name = "hr_ne_limit_$(fuel_name)_$(sector)_$(n)_$(t)"
                    )
                end

                # An equality: fuel drawn is fuel used, none leaves unused
                @constraint(model,
                    vars.fuel_storage_out_hourly[fuel_name][n, t] +
                    vars.fuel_loss_of_supply_hourly[fuel_name][n, t] ==
                    fuel_for_power + ne_hourly,
                    base_name = "hr_demand_coverage_$(fuel_name)_$(n)_$(t)"
                )
            end
        end
    end

    # =========================================================================
    # V. Period ↔ step links
    # =========================================================================

    for p in temporal.primary_period_indices
        hours_in_p = temporal.hours_in_primary_period[p]
        if isempty(hours_in_p)
            continue
        end
        last_hour = hours_in_p[end]
        inv_p = get(temporal.primary_to_investment_period, p, 1)

        for fuel_name in fuel_names
            fuel = fuel_by_name[fuel_name]
            for n in 1:n_nodes
                reaches(fuel_name, n) || continue
                # The period's local supply is delivered over its steps
                storage_in_sum = AffExpr(0.0)
                for t in hours_in_p
                    add_to_expression!(storage_in_sum,
                        vars.fuel_storage_in_hourly[fuel_name][n, t])
                end
                @constraint(model,
                    storage_in_sum == vars.fuel_supply_periodic[fuel_name][n, p],
                    base_name = "link_supply_storage_in_$(fuel_name)_$(n)_$(p)"
                )

                # Minimum storage level at the period's end (on the total
                # capacity), unless the tank is out of service then
                if fuel.min_storage_level > 0 && tank_avail(fuel_name, n, last_hour) >= 1.0
                    base_cap, cumul_cap, total_cap = tank_capacity(fuel, fuel_name, n, inv_p)
                    if base_cap > 0 || cumul_cap > 0
                        @constraint(model,
                            vars.fuel_storage_level_hourly[fuel_name][n, last_hour + 1] >=
                            fuel.min_storage_level * total_cap,
                            base_name = "hr_storage_min_final_$(fuel_name)_$(n)_$(p)"
                        )
                    end
                end
            end

            # Hourly NE consumption adds up to the period's
            for sector in sectors
                key = (fuel_name, sector)
                for n in 1:n_nodes
                    ne_required(ne_demand, key, n, p) > 0 || continue
                    hourly_sum = AffExpr(0.0)
                    for t in hours_in_p
                        add_to_expression!(hourly_sum,
                            vars.non_electric_consumption_hourly[key][n, t])
                    end
                    @constraint(model,
                        hourly_sum == vars.non_electric_consumption_periodic[key][n, p],
                        base_name = "link_ne_$(fuel_name)_$(sector)_$(n)_$(p)"
                    )
                end
            end
        end

        # Development run (input.mode is the run's simulation_mode, not the
        # dispatch formulation): the window ends with every tank at least
        # 10 % full (no cyclic storage condition).
        if p == temporal.primary_period_indices[end] && input.mode == "development" && !cyclic
            for fuel_name in fuel_names
                haskey(input.infrastructure, fuel_name) || continue
                fuel = fuel_by_name[fuel_name]
                for n in 1:n_nodes
                    holds(fuel_name, n) || continue
                    # Configured tanks and those the master built
                    base_cap, cumul_cap, total_cap = tank_capacity(fuel, fuel_name, n, inv_p)
                    if (base_cap > 0 || cumul_cap > 0) && tank_avail(fuel_name, n, last_hour) >= 1.0
                        min_fill = 0.1
                        @constraint(model,
                            vars.fuel_storage_level_hourly[fuel_name][n, last_hour + 1] >=
                            min_fill * total_cap,
                            base_name = "hr_storage_min_last_$(fuel_name)_$(n)"
                        )
                    end
                end
            end
        end
    end

    # =========================================================================
    # VI. Scheduled tank outages
    # =========================================================================
    # Over each run of steps with availability a_t < 1, starting at step s,
    # the share (1 − a_t) of the level at s is locked in the tank and only
    # a_t of its capacity is usable:
    #   (1 − a_t) L_s ≤ level[t+1] ≤ (1 − a_t) L_s + a_t × capacity
    # A full outage freezes the level; the node's fuel then only passes through.
    for (fuel_name, mask) in tank_masks
        haskey(fuel_by_name, fuel_name) || continue
        fuel = fuel_by_name[fuel_name]
        level = vars.fuel_storage_level_hourly[fuel_name]
        for n in 1:min(n_nodes, size(mask, 1))
            holds(fuel_name, n) || continue
            start = 0
            for t in 1:min(n_hours, size(mask, 2))
                a = mask[n, t]
                if a >= 1.0
                    start = 0
                    continue
                end
                start == 0 && (start = t)
                inv_p = get(temporal.primary_to_investment_period,
                            temporal.hour_to_primary_period[t], 1)
                _, _, total_cap = tank_capacity(fuel, fuel_name, n, inv_p)
                @constraint(model, level[n, t+1] >= (1.0 - a) * level[n, start],
                    base_name = "hr_storage_outage_lo_$(fuel_name)_$(n)_$(t)")
                @constraint(model, level[n, t+1] <= (1.0 - a) * level[n, start] + a * total_cap,
                    base_name = "hr_storage_outage_hi_$(fuel_name)_$(n)_$(t)")
            end
        end
    end

    # A representative day ends at the level it starts with instead
    cyclic || add_tank_end_levels!(model, vars, input,
        (fuel_name, n) -> tank_capacity(fuel_by_name[fuel_name], fuel_name, n, 1)[3]; nodes)

    if HYDROGEN_FUEL in fuel_names
        model.ext[:pe_hydrogen_balance] = (h2_balance, _storage_efficiency(input, HYDROGEN_FUEL))
    end
    # For period_quota_carry: the routes' capacity depends on their outages
    model.ext[:pe_route_masks] = route_masks
end

"""
    add_tank_end_levels!(model, vars, input, total_capacity; nodes = nothing)

End levels of a dispatch window's tanks. Each tank goes back to its configured
initial level (`initial_storage_level` × configured capacity, at most
`total_capacity(fuel_name, n)`), at the last step the window commits
(`input.keep_steps`) and at its last step; `fuel_end_short` is the larger of
the two shortfalls, `fuel_end_over` what the tank holds above the level at the
last step, both priced by `end_level_prices`. Without the committed step's
row, a window could leave the refill to its look-ahead, which the next window
decides again.

The end stock has the fuel's price in `pe_supply_cost`, and where the fuel
has no import cost, buying it to store it cost nothing: what was bought was
the solver's choice. The `Hydrogen` tank has no end level: electrolyzers fill
it, and its stock keeps its full value.
"""
function add_tank_end_levels!(model::Model, vars::PrimaryEnergyVariables,
                              input::PrimaryEnergyInput, total_capacity;
                              nodes::Union{Nothing, PENodeRoles} = nothing)
    last_step = input.hours
    keep = 0 < input.keep_steps < last_step ? input.keep_steps : last_step
    for fuel in input.fuels
        name = fuel.name
        name == HYDROGEN_FUEL && continue
        level = vars.fuel_storage_level_hourly[name]
        short = Dict{Int, VariableRef}()
        over = Dict{Int, VariableRef}()
        for n in 1:input.num_nodes
            _has(nodes, :holds, name, n) || continue
            capacity = total_capacity(name, n)
            capacity > 0 || continue
            target = min(fuel.initial_storage_level[n] * fuel.storage_capacity[n], capacity)
            if target > 0
                short[n] = @variable(model, lower_bound = 0,
                                     base_name = "hr_storage_end_short_$(name)[$(n)]")
                for t in unique((keep, last_step))
                    @constraint(model, level[n, t+1] + short[n] >= target,
                                base_name = "hr_storage_end_$(name)_$(n)_$(t)")
                end
            end
            if target < capacity
                over[n] = @variable(model, lower_bound = 0,
                                    base_name = "hr_storage_end_over_$(name)[$(n)]")
                @constraint(model, level[n, last_step+1] - over[n] <= target,
                            base_name = "hr_storage_end_over_$(name)_$(n)")
            end
        end
        vars.fuel_end_short[name] = short
        vars.fuel_end_over[name] = over
    end
    return nothing
end

# =============================================================================
# Objective Terms
# =============================================================================

"""
    get_primary_energy_objective_terms(vars, input, temporal, adjusted_prices)

Build a granular decomposition of the primary-energy objective contribution
keyed by category symbol. The caller (`integrate_with_power_system`) sums
the dict's values into the PowerSystem objective AND merges the dict into
`model.ext[:cost_expressions]` so each sub-cost lands in CostBreakdown.

Buckets:
  :pe_investment_cost     — always 0: fuel storage and transport are built by the master (master_fuel.jl)
  :pe_supply_cost         — base_price + import_cost × periodic supply, plus the tank drawdown (start − end level) at base_price
  :pe_loss_cost           — fuel shortfall (hourly) and unmet non-electric demand penalties
  :pe_excess_cost         — excess-supply penalty
  :pe_transport_cost      — route transport cost × periodic flow
  :pe_end_level_cost      — tanks below or above their initial level at the
                            window's end (`end_level_prices`). It steers what a
                            window buys and is no spending: the reported costs
                            and objective leave it out
"""
function get_primary_energy_objective_terms(
    vars::PrimaryEnergyVariables,
    input::PrimaryEnergyInput,
    temporal::TemporalMapping,
    adjusted_prices::Dict{String, Vector{Float64}}
)::Dict{Symbol, AffExpr}
    pe_investment_cost     = AffExpr(0.0)
    pe_supply_cost         = AffExpr(0.0)
    pe_loss_cost           = AffExpr(0.0)
    pe_excess_cost         = AffExpr(0.0)
    pe_transport_cost      = AffExpr(0.0)

    fuel_names = [f.name for f in input.fuels]
    fuel_by_name = Dict(f.name => f for f in input.fuels)
    n_nodes = input.num_nodes

    loss_penalty(n) = node_penalty(input, :loss_of_fuel_supply, input.loss_of_fuel_supply_penalty, n)
    reaches(fuel_name, n) = _has(vars.nodes, :reach, fuel_name, n)

    # =========================================================================
    # Operational Costs (Primary Period)
    # =========================================================================

    for p in temporal.primary_period_indices
        for fuel_name in fuel_names
            fuel = fuel_by_name[fuel_name]

            for n in 1:n_nodes
                reaches(fuel_name, n) || continue
                # Supply cost
                import_cost = fuel.import_cost[n]
                add_to_expression!(pe_supply_cost,
                    vars.fuel_supply_periodic[fuel_name][n, p],
                    adjusted_prices[fuel_name][n] + import_cost)

                # Excess supply penalty
                add_to_expression!(pe_excess_cost,
                    vars.fuel_excess_supply_periodic[fuel_name][n, p],
                    loss_penalty(n))
            end

            # Transport cost (route-based, outside node loop to avoid counting N times)
            for (r, route) in enumerate(input.transport_routes)
                if !haskey(route.fuel_params, fuel_name)
                    continue
                end
                fparams = route.fuel_params[fuel_name]
                add_to_expression!(pe_transport_cost,
                    vars.fuel_transport_periodic[fuel_name][r, p],
                    fparams.transport_cost * route.distance_km)
            end
        end
    end

    # Fuel drawn from the tanks is valued at the fuel price too (stock at the
    # window's start minus at its end), so burning stored fuel is not free.
    # What a tank holds above its initial level gives this value back below.
    # With that, the fuel cost is the price of what is used whether it was
    # bought now or before; the dispatch drops the coupled units' fuel_cost.
    for fuel_name in fuel_names
        haskey(vars.fuel_storage_level_hourly, fuel_name) || continue
        level = vars.fuel_storage_level_hourly[fuel_name]
        for n in 1:n_nodes
            reaches(fuel_name, n) || continue
            price = adjusted_prices[fuel_name][n]
            add_to_expression!(pe_supply_cost, level[n, 1], price)
            add_to_expression!(pe_supply_cost, level[n, size(level, 2)], -price)
        end
    end

    # =========================================================================
    # Hourly Loss Penalties
    # =========================================================================

    for fuel_name in fuel_names
        for n in 1:n_nodes
            reaches(fuel_name, n) || continue
            shortage = fuel_shortage_penalty(input, fuel_by_name[fuel_name],
                                             adjusted_prices[fuel_name][n], n)
            for t in 1:input.hours
                add_to_expression!(pe_loss_cost,
                    vars.fuel_loss_of_supply_hourly[fuel_name][n, t],
                    shortage)
            end
        end
    end
    for short in values(vars.ne_demand_shortfall_periodic), ((n, _), v) in short.data
        add_to_expression!(pe_loss_cost, v, node_penalty(input, :non_electric_demand_loss,
                                                         input.non_electric_demand_loss_penalty, n))
    end

    pe_end_level_cost = AffExpr(0.0)
    for fuel_name in fuel_names
        for (by_node, end_) in ((vars.fuel_end_short, :short), (vars.fuel_end_over, :over)),
            (n, v) in get(by_node, fuel_name, Dict{Int, VariableRef}())

            prices = end_level_prices(fuel_by_name[fuel_name], adjusted_prices[fuel_name][n])
            add_to_expression!(pe_end_level_cost, v, prices[end_])
        end
    end

    return Dict{Symbol, AffExpr}(
        :pe_investment_cost     => pe_investment_cost,
        :pe_supply_cost         => pe_supply_cost,
        :pe_loss_cost           => pe_loss_cost,
        :pe_excess_cost         => pe_excess_cost,
        :pe_transport_cost      => pe_transport_cost,
        :pe_end_level_cost      => pe_end_level_cost,
    )
end

# =============================================================================
# Integration with PowerSystem
# =============================================================================

"""
    couple_primary_energy_to_power_system!(model, pe_vars, ps_vars, input;
        bus_to_node, resolution_hours, generators, electrolyzers)

Add coupling constraints between primary energy and power system.

- A fuel-mapped unit's output at a node, summed over the node's buses, is
  limited by the fuel it burns there:
  `Σ_b gen_output[g,b,t] × resolution_hours ≤ fuel_for_power[g][node,t] × MWhe/unit`.
- The dispatch electrolyzers' hydrogen (`electrolyzers`, the
  PowerSystemInput's) flows into the `Hydrogen` tank of their node, in tonnes:
  `electrolyzer_power × resolution_hours × electrolyzer_h2_per_mwh / 1000`.
"""
function couple_primary_energy_to_power_system!(
    model::Model,
    pe_vars::PrimaryEnergyVariables,
    ps_vars::PowerSystemVariables,
    input::PrimaryEnergyInput;
    bus_to_node::Vector{Int} = Int[],
    resolution_hours::Float64 = 1.0,
    generators = nothing,
    electrolyzers = nothing
)
    NUMERICAL_TOLERANCE = 1e-6
    n_nodes = input.num_nodes
    n_hours = input.hours

    # The fuel a coupled unit burns is bought here (fuel supply × price), so
    # the dispatch must not also charge the unit's fuel_cost per MWh: drop it
    # from the objective and the breakdown. Units with a cost curve keep their
    # curve (it is a bid, not only fuel). `generators` = the PowerSystemInput's.
    objective = generators === nothing ? nothing : objective_function(model)
    ce = get(model.ext, :cost_expressions, nothing)

    # If bus_to_node is empty, assume identity mapping (bus == node)
    use_b2n = !isempty(bus_to_node)
    node_of(b) = use_b2n ? bus_to_node[b] : b

    n_coupling_constraints = 0

    # @debug not @info: this function runs once per window — under
    # rolling horizon that's 60+ windows × 25 years of identical setup
    # noise. Visible in verbose/debug log levels.
    @debug "PE Coupling: $(length(input.generator_fuel_map)) fuel-mapped generators, " *
          "$(length(ps_vars.buses_of_gen)) PS generators, " *
          "use_b2n=$use_b2n, n_nodes=$n_nodes, n_hours=$n_hours, resolution=$resolution_hours h"

    for (gen_idx, fuel_info) in input.generator_fuel_map
        fuel_name, mwhe_per_unit, _, _ = fuel_info

        # Skip generators with near-zero conversion
        if mwhe_per_unit <= NUMERICAL_TOLERANCE
            continue
        end

        # Skip generators not present in power system
        if gen_idx > length(ps_vars.buses_of_gen)
            # @debug not @info: this fires once per generator inside
            # a coupling loop — N gens × W windows × Y years of noise
            # otherwise. Aggregate stats are reported once below.
            @debug "PE Coupling: gen $gen_idx ($fuel_name) skipped: gen_idx > n_ps_gen ($(length(ps_vars.buses_of_gen)))"
            continue
        end
        haskey(pe_vars.fuel_for_power_hourly, gen_idx) || continue

        # The unit's buses grouped by node: the node's fuel covers the output
        # at all of them together (one constraint per bus let each bus burn
        # the same fuel again).
        buses_by_node = Dict{Int, Vector{Int}}()
        for b in ps_vars.buses_of_gen[gen_idx]
            node = node_of(b)
            1 <= node <= n_nodes || continue
            push!(get!(buses_by_node, node, Int[]), b)
        end

        for (node, buses) in buses_by_node
            pe_vars.fuel_for_power_hourly[gen_idx][node, 1] === pe_vars.unused &&
                error("PE coupling: unit $gen_idx has buses at node $node, but its fuel " *
                      "was not modelled there (generator_nodes out of date)")
            for t in 1:n_hours
                # gen_output is in MW; a step spans resolution_hours, so the
                # energy is gen_output × resolution_hours (MWh) and the fuel it
                # needs is energy / mwhe_per_unit (fuel_for_power, units/step).
                output = AffExpr(0.0)
                for b in buses
                    add_to_expression!(output, resolution_hours, ps_vars.gen_output[gen_idx, b, t])
                end
                # An equality: no fuel is burnt without its electricity
                @constraint(model,
                    output == pe_vars.fuel_for_power_hourly[gen_idx][node, t] * mwhe_per_unit,
                    base_name = "pe_coupling_gen$(gen_idx)_n$(node)_$(t)"
                )
                n_coupling_constraints += 1
            end

            objective === nothing && continue
            for b in buses
                haskey(ps_vars.gen_seg_output, (gen_idx, b)) && continue
                fc = generators[gen_idx].fuel_cost[b]
                fc != 0 || continue
                for t in 1:n_hours
                    v = ps_vars.gen_output[gen_idx, b, t]
                    set_objective_coefficient(model, v,
                        coefficient(objective, v) - resolution_hours * fc)
                    ce === nothing || add_to_expression!(ce[:fuel_cost], -fc, v)
                end
            end
        end
    end

    couple_electrolyzers_to_hydrogen_tank!(model, ps_vars, input, electrolyzers;
        node_of = node_of, resolution_hours = resolution_hours)

    # @debug not @info: per-window setup noise (see comment above).
    @debug "PE Coupling: Created $n_coupling_constraints constraints (resolution=$(resolution_hours)h)"
end

"""
    couple_electrolyzers_to_hydrogen_tank!(model, ps_vars, input, electrolyzers;
        node_of, resolution_hours)

Add each dispatch electrolyzer's hydrogen to the inflow of the `Hydrogen`
tank at its node (the balance built by `add_primary_energy_constraints!`,
scaled by the tank's storage efficiency like every inflow). Without a
`Hydrogen` fuel in the primary-energy model the electrolyzers stay a plain
load, as in a run without primary energy.

The electrolyzers' cost charged by the dispatch (`electrolyzer_cost`) is then
also reported as `pe_electrolyzer_cost` (the same money, not charged again).
"""
function couple_electrolyzers_to_hydrogen_tank!(model::Model, ps_vars::PowerSystemVariables,
                                                input::PrimaryEnergyInput, electrolyzers;
                                                node_of = identity,
                                                resolution_hours::Float64 = 1.0)
    (electrolyzers === nothing || isempty(electrolyzers)) && return
    ps_vars.electrolyzer_power === nothing && return
    h2 = get(model.ext, :pe_hydrogen_balance, nothing)
    if h2 === nothing
        @debug "PE Coupling: no $(HYDROGEN_FUEL) fuel; electrolyzer hydrogen is not stored"
        return
    end
    balance, eff = h2
    ce = get(model.ext, :cost_expressions, nothing)
    if ce !== nothing && haskey(ce, :electrolyzer_cost)
        # Breakdown only: :electrolyzer_cost is an energy term (× step length
        # at extraction), the PE entries are not.
        ce[:pe_electrolyzer_cost] = resolution_hours * ce[:electrolyzer_cost]
    end
    n_hours = min(input.hours, size(ps_vars.electrolyzer_power, 3))
    for (e, ec) in enumerate(electrolyzers), b in 1:size(ps_vars.electrolyzer_power, 2)
        node = node_of(b)
        1 <= node <= size(balance, 1) || continue
        # t of hydrogen per MW of electrolyzer power in one step
        t_per_mw = resolution_hours * electrolyzer_h2_per_mwh(ec, b) / KG_PER_TONNE
        t_per_mw > 0 || continue
        for t in 1:n_hours
            con = balance[node, t]
            con === nothing && continue
            # balance: level[t+1] − level[t] − eff × inflow + … == 0
            set_normalized_coefficient(con, ps_vars.electrolyzer_power[e, b, t], -eff * t_per_mw)
        end
    end
end

"""
    final_storage_levels(vars, k) -> Dict{String, Vector{Float64}}

Tank level of each fuel at each node after the window's first `k` steps
(where the next window of a rolling horizon starts).
"""
function final_storage_levels(vars::PrimaryEnergyVariables, k::Int)
    out = Dict{String, Vector{Float64}}()
    for (fuel_name, level) in vars.fuel_storage_level_hourly
        t = clamp(k, 0, size(level, 2) - 1) + 1
        out[fuel_name] = [_pe_value(vars, level[n, t]) for n in 1:size(level, 1)]
    end
    return out
end

"""
    in_transit_arrivals(vars, input, temporal, k) -> Dict{String, Matrix{Float64}}

Fuel still on its way after the window's first `k` steps (a rolling horizon's
committed part): shipments that left in steps 1..k and arrive after step k,
and scheduled arrivals of this window due after step k. Returns
fuel => [node, s], the quantity reaching the node's tank in step s of a window
that starts after step k (net of transport losses), for the next window's
`scheduled_arrivals`. Fuels with nothing in transit are left out.
"""
function in_transit_arrivals(vars::PrimaryEnergyVariables, input::PrimaryEnergyInput,
                             temporal::TemporalMapping, k::Int)
    n_nodes = input.num_nodes
    k = clamp(k, 0, input.hours)
    out = Dict{String, Matrix{Float64}}()
    for fuel in input.fuels
        name = fuel.name
        pending = Dict{Tuple{Int, Int}, Float64}()   # (node, step after k) => quantity
        if haskey(vars.fuel_transport_periodic, name)
            for (r, route) in enumerate(input.transport_routes)
                haskey(route.fuel_params, name) || continue
                1 <= route.to_node <= n_nodes || continue
                ship = vars.fuel_transport_step[name][r]
                delivered = _delivered_fraction(route.fuel_params[name], route)
                delay = _transit_steps(fuel, route, input.step_hours)
                for t in max(1, k - delay + 1):k     # left by step k, arrives after it
                    q = value(ship[t]) * delivered
                    q > 1e-9 || continue
                    key = (route.to_node, t + delay - k)
                    pending[key] = get(pending, key, 0.0) + q
                end
            end
        end
        sched = input.scheduled_arrivals === nothing ? nothing :
                get(input.scheduled_arrivals, name, nothing)
        if sched !== nothing
            for n in 1:min(n_nodes, size(sched, 1)), t in (k + 1):size(sched, 2)
                sched[n, t] > 0 || continue
                key = (n, t - k)
                pending[key] = get(pending, key, 0.0) + sched[n, t]
            end
        end
        isempty(pending) && continue
        mat = zeros(n_nodes, maximum(last, keys(pending)))
        for ((n, s), q) in pending
            mat[n, s] += q
        end
        out[name] = mat
    end
    return out
end

"""
    period_quota_carry(model, vars, input, temporal, k) -> Dict{String, Dict{String, Vector{Float64}}}

Quota of the primary period in progress after the window's first `k` steps (a
rolling horizon's committed part), for the next window's `period_quota_carry`:

- `"supply"` => fuel => [node]: what the source could supply in the period's
  steps up to `k`, less what was bought in them;
- `"transport"` => fuel => [route]: the route's capacity over those steps,
  less what it shipped in them.

A period's quantity may be taken in any of its steps, so a window may use in
its committed steps the quota of the period's later ones: the carried value is
then negative and the next window, which starts inside that period, has that
much less for the rest of it. Without this each window would start a period
of its own with a whole quota. Empty when step `k` ends a period: the next
window starts a new one.
"""
function period_quota_carry(model::Model, vars::PrimaryEnergyVariables,
                            input::PrimaryEnergyInput, temporal::TemporalMapping, k::Int)
    out = Dict{String, Dict{String, Vector{Float64}}}()
    k = clamp(k, 0, input.hours)
    len = input.primary_energy_resolution
    (k == 0 || len <= 0) && return out
    mod(_period_offset(input) + k, len) == 0 && return out

    p = temporal.hour_to_primary_period[k]
    steps = [t for t in temporal.hours_in_primary_period[p] if t <= k]
    # The window's first period has what the window before it left, too
    carried(kind, fuel_name, idx) = p == 1 ? _quota_carry(input, kind, fuel_name, idx) : 0.0
    route_masks = get(model.ext, :pe_route_masks, Dict{String, Vector{Float64}}())
    days = length(steps) * input.step_hours / 24.0

    supply = Dict{String, Vector{Float64}}()
    transport = Dict{String, Vector{Float64}}()
    for fuel in input.fuels
        name = fuel.name
        if haskey(vars.fuel_storage_in_hourly, name)
            bought = vars.fuel_storage_in_hourly[name]
            left = map(1:input.num_nodes) do n
                quota = _supply_quota(input, fuel, n, steps) + carried("supply", name, n)
                isfinite(quota) || return 0.0     # no limit: nothing to carry
                quota - sum(_pe_value(vars, bought[n, t]) for t in steps)
            end
            any(!=(0), left) && (supply[name] = left)
        end
        if haskey(vars.fuel_transport_step, name)
            left = zeros(length(input.transport_routes))
            for (r, route) in enumerate(input.transport_routes)
                haskey(route.fuel_params, name) || continue
                daily_cap = route.fuel_params[name].capacity +
                            _cumulative_capacity(input, "transport", name, r)
                isfinite(daily_cap) || continue
                ship = vars.fuel_transport_step[name][r]
                left[r] = daily_cap * days * _route_availability(route_masks, route, steps) +
                          carried("transport", name, r) - sum(value(ship[t]) for t in steps)
            end
            any(!=(0), left) && (transport[name] = left)
        end
    end
    isempty(supply) || (out["supply"] = supply)
    isempty(transport) || (out["transport"] = transport)
    return out
end

# =============================================================================
# Solution Extraction
# =============================================================================

"""
    extract_primary_energy_solution(model, vars, input, temporal; adjusted_prices, keep)

Extract solution values from the primary energy model.

The cost totals cover the first `keep` steps (default: all): a rolling-horizon
window keeps only those, so a period's purchases and shipments count for what
entered the tanks and left on the routes in them.
"""
function extract_primary_energy_solution(
    model::Model,
    vars::PrimaryEnergyVariables,
    input::PrimaryEnergyInput,
    temporal::TemporalMapping;
    adjusted_prices::Dict{String, Vector{Float64}} = fuel_prices(input),
    keep::Int = input.hours
)::PrimaryEnergyResult
    fuel_names = [f.name for f in input.fuels]
    n_nodes = input.num_nodes
    n_primary = temporal.num_primary_periods
    n_invest = temporal.num_investment_periods

    # Investment results
    n_routes = length(input.transport_routes)
    transport_inv = Dict{String, Matrix{Float64}}()
    storage_inv = Dict{String, Matrix{Float64}}()

    for fuel_name in fuel_names
        if haskey(vars.transport_capacity_investment, fuel_name)
            transport_inv[fuel_name] = Matrix{Float64}(undef, n_invest, n_routes)
            for inv_p in 1:n_invest
                for r in 1:n_routes
                    transport_inv[fuel_name][inv_p, r] =
                        value(vars.transport_capacity_investment[fuel_name][inv_p, r])
                end
            end
        end

        if haskey(vars.storage_capacity_investment, fuel_name)
            storage_inv[fuel_name] = Matrix{Float64}(undef, n_invest, n_nodes)
            for inv_p in 1:n_invest
                for n in 1:n_nodes
                    storage_inv[fuel_name][inv_p, n] =
                        value(vars.storage_capacity_investment[fuel_name][inv_p, n])
                end
            end
        end
    end

    # Periodic aggregates
    total_supply = Dict{String, Vector{Float64}}()
    total_ne_satisfied = Dict{String, Vector{Float64}}()
    total_loss = Dict{String, Vector{Float64}}()
    total_overflow = Dict{String, Vector{Float64}}()

    for fuel_name in fuel_names
        total_supply[fuel_name] = zeros(n_primary)
        total_ne_satisfied[fuel_name] = zeros(n_primary)
        total_loss[fuel_name] = zeros(n_primary)
        # Overflow of scheduled arrivals, only for the fuels that had any
        if haskey(vars.fuel_arrival_overflow_hourly, fuel_name)
            total_overflow[fuel_name] = zeros(n_primary)
            for ((_, t), v) in vars.fuel_arrival_overflow_hourly[fuel_name].data
                total_overflow[fuel_name][temporal.hour_to_primary_period[t]] += value(v)
            end
        end

        for p in 1:n_primary
            for n in 1:n_nodes
                total_supply[fuel_name][p] +=
                    _pe_value(vars, vars.fuel_supply_periodic[fuel_name][n, p])
            end
            # Hourly fuel shortfall aggregated into primary periods
            if haskey(vars.fuel_loss_of_supply_hourly, fuel_name)
                hours_in_p = temporal.hours_in_primary_period[p]
                for t in hours_in_p, n in 1:n_nodes
                    total_loss[fuel_name][p] +=
                        _pe_value(vars, vars.fuel_loss_of_supply_hourly[fuel_name][n, t])
                end
            end
        end

        # Aggregate non-electric consumption across sectors for this fuel
        for ((f, sector), ne_var) in vars.non_electric_consumption_periodic
            f == fuel_name || continue
            for ((_, p), v) in ne_var.data
                total_ne_satisfied[fuel_name][p] += value(v)
            end
        end
    end

    # Final tank levels for carry-over
    final_storage = Dict{String, Vector{Float64}}()
    for fuel_name in fuel_names
        level = vars.fuel_storage_level_hourly[fuel_name]
        final_storage[fuel_name] = [_pe_value(vars, level[n, end]) for n in 1:n_nodes]
    end

    # Per-route transport flows
    transport_flows = Dict{String, Matrix{Float64}}()
    for fuel_name in fuel_names
        n_routes > 0 || continue
        # Every route, with 0 on those that do not carry the fuel
        transport_flows[fuel_name] = zeros(n_routes, n_primary)
        haskey(vars.fuel_transport_periodic, fuel_name) || continue
        flow = vars.fuel_transport_periodic[fuel_name]
        for r in axes(flow, 1), p in 1:n_primary
            transport_flows[fuel_name][r, p] = value(flow[r, p])
        end
    end

    # Calculate actual costs from solved variables
    total_fuel_cost = 0.0
    total_transport_cost = 0.0
    total_loss_penalty = 0.0

    for fuel in input.fuels
        fuel_name = fuel.name
        price = adjusted_prices[fuel_name]

        # Fuel supply cost
        if haskey(vars.fuel_storage_in_hourly, fuel_name)
            for t in 1:min(keep, input.hours), n in 1:n_nodes
                total_fuel_cost += _pe_value(vars, vars.fuel_storage_in_hourly[fuel_name][n, t]) * price[n]
            end
        end

        # Transport cost (route-based)
        if haskey(vars.fuel_transport_step, fuel_name)
            for (r, route) in enumerate(input.transport_routes)
                haskey(route.fuel_params, fuel_name) || continue
                ship = vars.fuel_transport_step[fuel_name][r]
                shipped = sum(value(ship[t]) for t in 1:min(keep, input.hours); init = 0.0)
                if shipped > 1e-6
                    fparams = route.fuel_params[fuel_name]
                    total_transport_cost += shipped * fparams.transport_cost * route.distance_km
                end
            end
        end

        # Fuel shortfall penalty (hourly)
        if haskey(vars.fuel_loss_of_supply_hourly, fuel_name)
            shortage = [fuel_shortage_penalty(input, fuel, price[n], n) for n in 1:n_nodes]
            for t in 1:min(keep, input.hours), n in 1:n_nodes
                total_loss_penalty += _pe_value(vars, vars.fuel_loss_of_supply_hourly[fuel_name][n, t]) *
                    shortage[n]
            end
        end
    end

    return PrimaryEnergyResult(
        transport_inv,
        storage_inv,
        total_supply,
        total_ne_satisfied,
        total_loss,
        total_overflow,
        final_storage,
        transport_flows,
        total_fuel_cost,
        total_transport_cost,
        total_loss_penalty
    )
end

"""
    extract_hourly_results(vars, input, temporal)

Extract hourly operational results from the solved primary energy model.
Mirrors Python legacy `get_hourly_results()` (primary_energy.py line 1263).

Returns Dict with:
- "fuel_for_power_hourly" → Dict{Int, Matrix{Float64}} (gen_idx → [node, hour])
- "non_electric_consumption_hourly" → Dict{String, Dict{String, Matrix{Float64}}} (fuel → sector → [node, hour])
- "fuel_supply_periodic" → Dict{String, Matrix{Float64}} (fuel → [node, period])
- "fuel_storage_level_hourly" → Dict{String, Matrix{Float64}} (fuel → [node, hour+1])
- "step_series" → the quantities of `PrimaryEnergyResult` per step instead of
  per period, so a rolling horizon can keep a window's committed steps:
  "total_fuel_supply", "total_ne_demand_satisfied", "total_loss_of_supply" and
  "total_arrival_overflow" (fuel → [hour], summed over nodes), and
  "transport_flows" (fuel → [route, hour])
"""
function extract_hourly_results(
    vars::PrimaryEnergyVariables,
    input::PrimaryEnergyInput,
    temporal::TemporalMapping
)::Dict{String, Any}
    n_nodes = input.num_nodes
    hours = input.hours
    n_primary = temporal.num_primary_periods
    results = Dict{String, Any}()

    # fuel_for_power_hourly: gen_idx → [node, hour] values
    fuel_power = Dict{Int, Matrix{Float64}}()
    for (gen_idx, mat) in vars.fuel_for_power_hourly
        fuel_power[gen_idx] = Matrix{Float64}(undef, n_nodes, hours)
        for n in 1:n_nodes, t in 1:hours
            fuel_power[gen_idx][n, t] = _pe_value(vars, mat[n, t])
        end
    end
    results["fuel_for_power_hourly"] = fuel_power

    # non_electric_consumption_hourly: fuel → sector → [node, hour]
    ne_hourly = Dict{String, Dict{String, Matrix{Float64}}}()
    for ((fuel_id, sector), mat) in vars.non_electric_consumption_hourly
        if !haskey(ne_hourly, fuel_id)
            ne_hourly[fuel_id] = Dict{String, Matrix{Float64}}()
        end
        ne_hourly[fuel_id][sector] = node_hour_values(mat, n_nodes, hours)
    end
    results["non_electric_consumption_hourly"] = ne_hourly

    # fuel_supply_periodic: fuel → [node, period]
    supply_periodic = Dict{String, Matrix{Float64}}()
    for (fuel_name, mat) in vars.fuel_supply_periodic
        supply_periodic[fuel_name] = Matrix{Float64}(undef, n_nodes, n_primary)
        for n in 1:n_nodes, p in 1:n_primary
            supply_periodic[fuel_name][n, p] = _pe_value(vars, mat[n, p])
        end
    end
    results["fuel_supply_periodic"] = supply_periodic

    # fuel_storage_level_hourly: fuel → [node, hour+1]
    storage_hourly = Dict{String, Matrix{Float64}}()
    for (fuel_name, mat) in vars.fuel_storage_level_hourly
        n_steps = hours + 1  # hour 0 (initial) through hour H
        storage_hourly[fuel_name] = Matrix{Float64}(undef, n_nodes, n_steps)
        for n in 1:n_nodes, t in 1:n_steps
            storage_hourly[fuel_name][n, t] = _pe_value(vars, mat[n, t])
        end
    end
    results["fuel_storage_level_hourly"] = storage_hourly

    # The period quantities, step by step
    n_routes = length(input.transport_routes)
    supply_step = Dict{String, Vector{Float64}}()
    ne_step = Dict{String, Vector{Float64}}()
    loss_step = Dict{String, Vector{Float64}}()
    overflow_step = Dict{String, Vector{Float64}}()
    flow_step = Dict{String, Matrix{Float64}}()
    for fuel in input.fuels
        name = fuel.name
        supply_step[name] = [sum(_pe_value(vars, vars.fuel_storage_in_hourly[name][n, t])
                                 for n in 1:n_nodes) for t in 1:hours]
        loss_step[name] = [sum(_pe_value(vars, vars.fuel_loss_of_supply_hourly[name][n, t])
                               for n in 1:n_nodes) for t in 1:hours]
        ne_step[name] = zeros(hours)
        for ((f, _), ne_var) in vars.non_electric_consumption_hourly
            f == name || continue
            for ((_, t), v) in ne_var.data
                ne_step[name][t] += value(v)
            end
        end
        if haskey(vars.fuel_arrival_overflow_hourly, name)
            overflow_step[name] = zeros(hours)
            for ((_, t), v) in vars.fuel_arrival_overflow_hourly[name].data
                overflow_step[name][t] += value(v)
            end
        end
        if n_routes > 0
            # Every route, with 0 on those that do not carry the fuel
            flow_step[name] = zeros(n_routes, hours)
            for (r, ship) in get(vars.fuel_transport_step, name, Dict{Int, Vector{VariableRef}}())
                flow_step[name][r, :] = [value(ship[t]) for t in 1:hours]
            end
        end
    end
    results["step_series"] = Dict{String, Any}(
        "total_fuel_supply" => supply_step,
        "total_ne_demand_satisfied" => ne_step,
        "total_loss_of_supply" => loss_step,
        "total_arrival_overflow" => overflow_step,
        "transport_flows" => flow_step,
    )

    return results
end

# =============================================================================
# Main API
# =============================================================================

"""
    create_primary_energy_model(model, input; outage_masks, storage_extra=nothing,
        transport_extra=nothing, cyclic=false, generator_nodes=nothing)

Create the primary energy optimization model components.

# Arguments
- `model::Model`: JuMP model to add variables and constraints to
- `input::PrimaryEnergyInput`: Primary energy configuration
- `outage_masks`: scheduled tank and route outages of the window (see
  `add_primary_energy_constraints!`); empty = none
- `storage_extra`, `transport_extra`, `cyclic`: see `add_primary_energy_constraints!`
- `generator_nodes`: the nodes at which each fuel-coupled unit burns its fuel
  (a dispatch window: `pe_generator_nodes`; the master's day:
  `master_fuel_unit_nodes`). Given, each node gets only what it does with each
  fuel (`pe_node_roles`)

# Returns
- `vars::PrimaryEnergyVariables`: Variable container
- `temporal::TemporalMapping`: Temporal period mapping
"""
function create_primary_energy_model(
    model::Model,
    input::PrimaryEnergyInput;
    outage_masks::Dict{String, Any} = Dict{String, Any}(),
    storage_extra = nothing,
    transport_extra = nothing,
    cyclic::Bool = false,
    generator_nodes = nothing
)
    # Create temporal mapping. A dispatch window's periods are those of the
    # calendar; a cyclic block (a representative day of the master) stands
    # for no particular hours of the year.
    temporal = create_temporal_mapping(
        input.hours,
        input.primary_energy_resolution,
        input.investment_resolution;
        offset = cyclic ? 0 : _period_offset(input)
    )

    # Prepare input data
    adjusted_prices, max_supply, ne_demand = prepare_fuel_data(input, temporal)

    # What each node does with each fuel
    nodes = generator_nodes === nothing ? nothing :
            pe_node_roles(input, ne_demand, generator_nodes;
                          candidates = storage_extra !== nothing)

    # Create variables
    vars = build_primary_energy_variables!(model, input, temporal, ne_demand;
        nodes, generator_nodes)

    # Add constraints
    add_primary_energy_constraints!(model, vars, input, temporal,
        adjusted_prices, max_supply, ne_demand;
        outage_masks, storage_extra, transport_extra, cyclic, nodes)

    return vars, temporal, adjusted_prices
end
