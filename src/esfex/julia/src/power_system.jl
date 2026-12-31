"""
power_system.jl - PowerSystem optimization model

Implements the operational dispatch and unit commitment optimization
using JuMP. This is the core optimization model that handles:
- Generator dispatch and commitment
- Battery storage operation
- Transmission constraints (via TransmissionDC)
- Reserve requirements
- Renewable penetration targets
"""

# Note: JuMP, HiGHS, etc. are imported from the parent module (ESFEX.jl)
using JuMP: @variable, @constraint, @objective, @expression, Model
using JuMP: value, dual, has_values, has_duals, AffExpr, VariableRef
using JuMP: objective_value, termination_status, solve_time, optimizer_with_attributes
using JuMP: add_to_expression!, constraint_object

"""
    optimize_dispatch!(model; retry = DISPATCH_RETRY_PARAMS[solver], label = "Dispatch")

Solve a dispatch window as `optimize_master!` solves a master
(`optimize_retrying!`): a solve that ends `NUMERICAL_ERROR`,
`LOCALLY_SOLVED` (Gurobi's `SUBOPTIMAL`) or `OTHER_ERROR` (HiGHS's "no
progress") is solved once more with the solver's dispatch retry parameters
(Gurobi's homogeneous barrier, HiGHS's dual simplex), each solve of
quadratic line losses too (`optimize_line_losses!`). A window still
`LOCALLY_SOLVED` keeps its feasible point (the Python adapter warns, naming
the window: `label`).
"""
optimize_dispatch!(model::Model; retry = dispatch_retry_params(model),
                   label::AbstractString = "Dispatch") =
    optimize_retrying!(model, retry, label)

# =============================================================================
# CO2 intensity
# =============================================================================

rated_efficiency(gen::GeneratorConfig, b::Int) = gen.efficiency_rated[b]
rated_efficiency(tech::TechnologyConfig, b::Int) = tech.eff_at_rated[b]

"""
    co2_per_mwh(input, unit, b)

Tonnes of CO2 per MWh of electricity from `unit` (generator or technology) at
bus `b`: the emission factor its system gives the fuel, per MWh of fuel
(`fuels.*.emission_factor`), over the unit's efficiency at rated power there.
Without an efficiency (≤ 0) the factor is taken as per MWh of electricity.
0 for fuels without a factor.
"""
function co2_per_mwh(input, unit, b::Int)
    ef = node_fuel(input.node_data, :emission_factor, unit.fuel,
                   get(input.fuel_co2, unit.fuel, 0.0), input.network.bus_to_node[b])
    ef == 0.0 && return 0.0
    eff = rated_efficiency(unit, b)
    return eff > 0 ? ef / eff : ef
end

# =============================================================================
# Temporal Upscaling Utilities
# =============================================================================

"""
    compute_upscaling_indices(hours, points_per_day)

Compute upscaled time indices for reduced-resolution variables.
Returns (indices, time_map) where:
- indices: Vector of hour indices where upscaled variables are defined
- time_map: Dict mapping each hour to its closest upscaled index
"""
function compute_upscaling_indices(hours::Int, points_per_day::Int)
    if points_per_day <= 0 || points_per_day >= 24
        # No upscaling - use all hours
        indices = collect(0:hours)
        time_map = Dict(h => h + 1 for h in 0:hours)
        return indices, time_map
    end

    # Calculate indices at regular intervals within each day
    interval = 24 ÷ points_per_day
    indices = Int[]

    num_days = (hours + 23) ÷ 24
    for day in 0:(num_days - 1)
        for point in 0:(points_per_day - 1)
            hour = day * 24 + point * interval
            if hour <= hours
                push!(indices, hour)
            end
        end
    end

    # Ensure final hour is included
    if hours ∉ indices
        push!(indices, hours)
    end

    # Create mapping from each hour to closest upscaled index
    time_map = Dict{Int, Int}()
    for h in 0:hours
        closest_idx = argmin(abs.(indices .- h))
        time_map[h] = closest_idx
    end

    return indices, time_map
end

"""
    create_power_system(input::PowerSystemInput)

Create and return a JuMP model with variables for the power system optimization.

Returns a tuple (model, vars) where:
- model: JuMP Model ready for optimization
- vars: PowerSystemVariables containing all decision variables

With `battery_reserve_on_demand` (default) an economic dispatch counts the
batteries' reserve by their power, and within their stored energy when a solve
lacks it (`battery_reserve.jl`); `false` writes the energy with the model. The
optimum is the same.
"""
function create_power_system(input::PowerSystemInput; custom_constraints=nothing,
                             battery_reserve_on_demand::Bool = true)

    t_total = time()
    t0 = time()

    # Create model with configured optimizer
    optimizer = create_optimizer(
        solver_name=input.solver_name,
        threads=input.threads,
        time_limit=input.time_limit,
        gap=input.gap,
        verbose=input.verbose,
        solver_options=mode_solver_options(input)
    )
    model = solver_model(optimizer;
                         add_bridges = needs_bridges(input.solver_name, input.power_flow_mode))
    # A limit on one variable is its bound, and a ramp that limits nothing
    # has no row (`limits_as_bounds`)
    model.ext[:limits_as_bounds] = true
    # The energy behind the batteries' reserve waits for a solution to lack it
    # (battery_reserve.jl). Unit commitment has them from the start: a second
    # MIP takes longer than the rows it leaves out. The AC formulations have
    # solve loops of their own
    battery_reserve_on_demand && input.mode != "unit_commitment" &&
        !needs_bridges(input.solver_name, input.power_flow_mode) &&
        (model.ext[:battery_reserves] = BatteryReserves())
    t_optimizer = time() - t0

    # Build variables
    t0 = time()
    vars = build_variables!(model, input)
    t_variables = time() - t0

    # Build objective
    t0 = time()
    build_objective!(model, vars, input)
    t_objective = time() - t0

    # Build core constraints
    t0 = time()
    add_generator_constraints!(model, vars, input)
    t_gen_con = time() - t0

    t0 = time()
    add_battery_constraints!(model, vars, input)
    t_bat_con = time() - t0

    t0 = time()
    add_reservoir_constraints!(model, vars, input)
    t_reservoir = time() - t0

    t0 = time()
    add_reserve_constraints!(model, vars, input)
    t_reserve = time() - t0

    # EV fleet constraints (SOC dynamics, charge/V2G limits, shared chargers)
    t0 = time()
    add_ev_constraints!(model, vars, input)
    t_ev = time() - t0

    # Electrolyzer power limits (rated power, ramp)
    add_electrolyzer_dispatch_constraints!(model, vars, input)

    # Add inertia constraints (if configured)
    t0 = time()
    add_inertia_constraints!(model, vars, input)
    t_inertia = time() - t0

    # Add curtailment definition (available_renewable - used_renewable)
    t0 = time()
    add_curtailment_constraints!(model, vars, input)
    t_curtailment = time() - t0

    # Add policy constraints. The RE target of a system of several counts what
    # it takes from the others: its row waits for the flows
    t0 = time()
    several_systems = length(re_target_groups(input)) > 1
    several_systems || add_renewable_constraint!(model, vars, input)
    add_co2_emissions_definition!(model, vars, input)  # CO2 emissions per node and step (expressions)
    add_co2_constraint!(model, vars, input)
    t_policy = time() - t0

    # Add power flow constraints based on selected mode
    # NOTE: For multi-node, KCL handles power balance
    # (including transmission flows, curtailment, and reserves)
    t0 = time()
    pf_mode = input.power_flow_mode
    is_acopf = startswith(pf_mode, "acopf_")

    t_transmission_build = 0.0
    if input.network.num_buses > 1
        if is_acopf
            # ACOPF formulations: SOC, QC, SDP, Polar NLP, Rectangular NLP
            # Losses are inherent in the AC formulation (no PWL needed).
            # Converter constraints are added inside setup_acopf!.
            acopf_vars = setup_acopf!(model, vars, input)
            vars.acopf_vars = acopf_vars
        else
            # DCOPF path (default): "dcopf" or "dcopf_ac_verify"
            t_tb = time()
            transmission = TransmissionDC(input.network; loss_model = input.loss_model,
                                          loss_tolerance_mw = input.pwl_loss_tolerance_mw)
            t_transmission_build = time() - t_tb
            # Add converter variables/constraints BEFORE DC constraints
            # so KCL can reference converter flow variables
            add_converter_constraints!(model, vars, input)
            add_dc_constraints!(model, transmission, vars, input)
            add_line_capacity_constraints!(model, transmission, vars, input)
        end
    else
        # For single-bus, add simple power balance
        add_converter_constraints!(model, vars, input)
        add_demand_constraints!(model, vars, input)
    end
    several_systems && add_renewable_constraint!(model, vars, input)
    t_power_flow = time() - t0

    # Converter variables exist now (every power-flow path above creates them)
    charge_converter_costs!(model, vars, input)

    # Add sectoral demand constraints (B8: sum sectoral LOL == total LOL, criticality ordering)
    t0 = time()
    add_sectoral_demand_constraints!(model, vars, input)
    t_sectoral = time() - t0

    # Add N-1 security constraints
    t0 = time()
    if input.n1_scopf_enabled
        add_scopf_constraints!(model, vars, input)
    else
        add_n1_security_constraints!(model, vars, input)
    end
    t_n1 = time() - t0

    # Per-MWh flow cost of lines that carry one (inter-system links)
    add_line_flow_costs!(model, vars, input)

    # User-defined constraints (declarative config + plugin overlays). Additive,
    # applied after all base constraints; no-op when none are supplied.
    apply_user_constraints!(model, vars, input, custom_constraints)

    t_build_total = time() - t_total

    # Build-timing / size diagnostics at @debug level (quiet by default;
    # enable with JULIA_DEBUG=ESFEX).
    n_vars = num_variables(model)
    n_cons = num_constraints(model; count_variable_in_set_constraints=false)
    @debug "PowerSystem build complete" n_buses=input.network.num_buses hours=input.temporal.hours n_variables=n_vars n_constraints=n_cons t_build=round(t_build_total, digits=2) t_variables=round(t_variables, digits=2) t_objective=round(t_objective, digits=2) t_gen_constraints=round(t_gen_con, digits=2) t_power_flow=round(t_power_flow, digits=2) t_n1=round(t_n1, digits=2)

    return model, vars
end

"""
    build_variables!(model, input::PowerSystemInput) -> PowerSystemVariables

Create all decision variables for the power system model.
"""
function build_variables!(model, input::PowerSystemInput)
    n_gen = length(input.generators)
    n_bat = length(input.batteries)
    n_bus = input.network.num_buses
    b2n = input.network.bus_to_node
    n_node = input.network.num_nodes
    hours = input.temporal.hours
    is_uc = input.mode == "unit_commitment"

    # =========================================================================
    # Pre-compute sparse lookup maps: which (gen, bus) and (bat, bus) pairs
    # have capacity in this year. A unit outside its lifetime (retired, or
    # not in service yet) has no variable and no row, as in the master's days
    # (generator_in_year): its reservoir would keep filling with no way out.
    # =========================================================================
    buses_of_gen = [Int[] for _ in 1:n_gen]
    gens_at_bus = [Int[] for _ in 1:n_bus]
    for g in 1:n_gen
        gen = input.generators[g]
        for b in 1:n_bus
            if gen.rated_power[b] > 0 && in_lifetime(unit_age_in_year(gen, b, input)...)
                push!(buses_of_gen[g], b)
                push!(gens_at_bus[b], g)
            end
        end
    end

    buses_of_bat = [Int[] for _ in 1:n_bat]
    bats_at_bus = [Int[] for _ in 1:n_bus]
    for bi in 1:n_bat
        bat = input.batteries[bi]
        for b in 1:n_bus
            has_cap = bat.max_charge_power[b] > 0 ||
                      bat.max_discharge_power[b] > 0 ||
                      bat.capacity[b] > 0
            if has_cap && in_lifetime(unit_age_in_year(bat, b, input)...)
                push!(buses_of_bat[bi], b)
                push!(bats_at_bus[b], bi)
            end
        end
    end

    # Generator output — SparseAxisArray (only active gen-bus pairs)
    gen_output = @variable(model, [g=1:n_gen, b=buses_of_gen[g], t=1:hours], lower_bound=0, base_name="gen")

    # Curtailment per node (node × hour) - spilled renewable energy, only at
    # the nodes that have a variable renewable to spill
    curtailment = curtailment_variables(model, input.generators, gens_at_bus, b2n,
                                        n_node, hours, "curtailment")

    # RE target shortfall (MWh over the window): the slack of each RE target
    # row (`add_renewable_constraint!`), one variable per system with a
    # target, and none without one. A single system keeps the plain name.
    # The year's mid-term run has a row, and a slack, per rolling window
    # (`re_target_periods`): the first keeps the name
    re_target_shortfall = nothing
    re_groups = re_target_groups(input)
    re_periods = re_target_periods(input)
    for (k, grp) in enumerate(re_groups)
        grp.target > 0 || continue
        re_target_shortfall === nothing &&
            (re_target_shortfall = Dict{Int, Vector{VariableRef}}())
        name = length(re_groups) == 1 ? "re_target_shortfall" :
               "re_target_shortfall[$(grp.name)]"
        re_target_shortfall[k] = [
            @variable(model, lower_bound = 0, base_name = p == 1 ? name : "$(name)_p$(p)")
            for p in eachindex(re_periods)]
    end


    # Generator status and startup variables — SparseAxisArray
    # Matches Python legacy (power_system.py lines 1184-1190)
    gen_startup = nothing
    gen_shutdown = nothing

    if is_uc
        # Unit commitment mode: gen_status is Binary, gen_startup is Continuous [0,1].
        # Only committed units have them (is_committed): a variable
        # renewable or a hydro unit has no on/off decision.
        committed = [committed_buses(input.generators[g], buses_of_gen[g]) for g in 1:n_gen]
        gen_status = @variable(model, [g=1:n_gen, b=committed[g], t=1:hours], Bin, base_name="gen_status")
        gen_startup = @variable(model, [g=1:n_gen, b=committed[g], t=1:hours], lower_bound=0, upper_bound=1, base_name="gen_startup")
        # Clustered unit commitment: a plant of N > 1 identical units commits
        # an integer number of them (0..N) and starts up to N in a step
        for g in 1:n_gen, b in committed[g]
            N = units_of(input.generators[g], b)
            N > 1 || continue
            for t in 1:hours
                v = gen_status[g, b, t]
                unset_binary(v)
                set_integer(v)
                set_lower_bound(v, 0)
                set_upper_bound(v, N)
                set_upper_bound(gen_startup[g, b, t], N)
            end
        end
        # gen_shutdown stays nothing (matches Python which has no shutdown variable)
    else
        # Economic dispatch: gen_status is implicitly 1 for
        # every (g,b,t). We do NOT create the variable — that would inject
        # millions of trivial fixed-bound variables that survive presolve and
        # bloat the LP. Downstream code must check `is_uc` before referencing
        # gen_status, or use `nothing` as a sentinel.
        gen_status = nothing
    end

    # CO2 emissions (node × hour): an expression of the output, filled by
    # add_co2_emissions_definition! (no variable, as PyPSA and GenX)
    co2_emissions = [AffExpr(0.0) for _ in 1:n_node, _ in 1:hours]

    # Battery variables — SparseAxisArray (only active bat-bus pairs)
    bat_charge = @variable(model, [bi=1:n_bat, b=buses_of_bat[bi], t=1:hours], lower_bound=0, base_name="bat_charge")
    bat_discharge = @variable(model, [bi=1:n_bat, b=buses_of_bat[bi], t=1:hours], lower_bound=0, base_name="bat_discharge")
    # bat_soc has hours+1 elements: index 1 = initial state, indices 2:(hours+1) = state after each hour
    bat_soc = @variable(model, [bi=1:n_bat, b=buses_of_bat[bi], t=1:(hours+1)], lower_bound=0, base_name="bat_soc")

    # Battery spillage variables — SparseAxisArray for batteries that allow spillage
    bat_spillage = nothing
    has_any_spillage = n_bat > 0 && any(bat.spillage for bat in input.batteries)
    if has_any_spillage
        # Create spillage variables only for batteries that allow it, at active buses
        bat_spillage_var = Array{Union{VariableRef, Nothing}, 3}(nothing, n_bat, n_bus, hours)
        for bi in 1:n_bat
            if input.batteries[bi].spillage
                for b in buses_of_bat[bi], t in 1:hours
                    bat_spillage_var[bi, b, t] = @variable(model, lower_bound=0,
                        base_name="bat_spillage_$(bi)_$(b)_$(t)")
                end
            end
        end
        bat_spillage = bat_spillage_var
    end

    # Transmission: flow variables are created per line in TransmissionDC,
    # which also fills the bus pair → lines map
    pair_lines = Dict{Tuple{Int,Int}, Vector{Int}}()

    # Reserve variables (node × hour) — aggregated at geographic node level,
    # only where a node requires the reserve
    reserve_static, reserve_static_loss = static_reserve_variables(
        model, input.reserve_static_requirement, input.reserve_static_default_ratio,
        input.demand, n_node, hours, "reserve_static")
    reserve_dynamic, reserve_dynamic_loss = dynamic_reserve_variables(
        model, input.reserve_dynamic_requirement, n_node, hours, "reserve_dynamic")

    # Load shedding (bus × hour).
    #
    # NOTE: load_shed is per-BUS, not per-node.  A per-node load_shed
    # combined with the bus-level KCL `+ load_shed_n * bus_df_b` acts
    # as a free slack at every load bus: the per-bus dual (LMP) at any
    # load bus collapses to 0 because the LP can absorb 1 MW of demand
    # there by adding ~1/bus_df units to the node variable, distributing
    # the cost across all sibling buses simultaneously.  With LMP = 0
    # at load buses, generators with any positive marginal cost cannot
    # profitably dispatch even when shed at the node level costs VOLL.
    # Declaring shed per-bus gives each load bus its own price signal
    # so generation→demand routing is incentivised.
    @variable(model, load_shed[1:n_bus, 1:hours] >= 0)

    # Sectoral load shedding (sector -> bus × hour)
    # Created for each sector in sectoral_demand if available
    loss_of_load_sectoral = nothing
    if !isempty(input.sectoral_demand)
        loss_of_load_sectoral = Dict{String, Matrix{VariableRef}}()
        for sector in keys(input.sectoral_demand)
            loss_of_load_sectoral[sector] = @variable(model, [1:n_node, 1:hours],
                lower_bound=0, base_name="lol_$(sector)")
        end
    end
    # Flexible demand is shifted (below), not curtailed: cutting demand is
    # sectoral load shedding, priced by criticality.

    # Demand shifting: shift[(node, t, t_dest)] MW of a flexible sector's demand
    # moved from step t to t_dest, at most delay_tolerance hours away. A shift
    # never crosses the end of the committed part of a rolling window (the last
    # hours - overlap steps), or demand pushed into the overlap would be lost
    # when the next window restarts from the original profile.
    demand_shift = nothing
    tres_shift = input.temporal.resolution_hours > 0 ? input.temporal.resolution_hours : 1
    committed = max(1, hours - input.temporal.overlap_hours ÷ tres_shift)
    for (sector, ratio) in input.sectoral_flexibility_ratio
        (ratio > 0 && haskey(input.sectoral_demand, sector)) || continue
        delay = get(input.sectoral_delay_tolerance, sector, 0) ÷ tres_shift
        delay > 0 || continue
        demand_shift === nothing && (demand_shift = Dict{String, Dict{Tuple{Int,Int,Int}, VariableRef}}())
        sector_vars = Dict{Tuple{Int,Int,Int}, VariableRef}()
        for ni in 1:n_node, t in 1:hours
            for t_dest in max(1, t - delay):min(hours, t + delay)
                (t_dest == t || (t <= committed) != (t_dest <= committed)) && continue
                sector_vars[(ni, t, t_dest)] = @variable(model, lower_bound=0,
                    base_name="shift_$(sector)_$(ni)_$(t)_$(t_dest)")
            end
        end
        demand_shift[sector] = sector_vars
    end

    # EV variables (optional, only if ev_config is provided)
    # Node-level (not bus-level) to reduce variable count for large networks.
    # In power balance, scaled by bus demand_fraction (same as load_shed, reserves).
    ev_charging = nothing
    ev_v2g = nothing
    ev_soc = nothing
    ev_loss = nothing
    if input.ev_config !== nothing
        @variable(model, ev_charging_var[1:n_node, 1:hours] >= 0)
        @variable(model, ev_v2g_var[1:n_node, 1:hours] >= 0)
        @variable(model, ev_soc_var[1:n_node, 1:(hours+1)] >= 0)
        @variable(model, ev_loss_var[1:n_node, 1:hours] >= 0)
        ev_charging = ev_charging_var
        ev_v2g = ev_v2g_var
        ev_soc = ev_soc_var
        ev_loss = ev_loss_var
    end

    # Electrolyzer power variable (optional)
    electrolyzer_power = nothing
    if !isempty(input.electrolyzers)
        @variable(model,
            electrolyzer_power_var[1:length(input.electrolyzers), 1:n_bus, 1:hours] >= 0)
        electrolyzer_power = electrolyzer_power_var
    end

    # Loss of inertia variable (for inertia constraint)
    loss_of_inertia = nothing
    if input.inertia_limit > 0 || !isempty(input.inertia_limit_hourly)
        @variable(model, loss_of_inertia_var[1:hours] >= 0)
        loss_of_inertia = loss_of_inertia_var
    end

    # CO2 budget violation slack: one variable (t over budget) per budget
    # group that has a budget. A single group keeps the plain name.
    co2_budget_violation = nothing
    co2_groups = co2_budget_groups(input)
    for (k, grp) in enumerate(co2_groups)
        has_co2_budget(grp) || continue
        co2_budget_violation === nothing && (co2_budget_violation = Dict{Int, VariableRef}())
        co2_budget_violation[k] = @variable(model, lower_bound = 0,
            base_name = length(co2_groups) == 1 ? "co2_budget_violation_var" :
                        "co2_budget_violation_var[$(grp.name)]")
    end

    # Rooftop solar curtailment (node × hour)
    rooftop_curtailment = nothing
    if input.rooftop_generation !== nothing
        @variable(model, rooftop_curtailment_var[1:n_node, 1:hours] >= 0)
        rooftop_curtailment = rooftop_curtailment_var
    end

    # Constraint references for dual extraction (populated by add_demand_constraints!)
    balance_constraints = Dict{Tuple{Int,Int}, Any}()

    reservoir_level, reservoir_spillage, reservoir_pump =
        reservoir_variables(model, input.generators, buses_of_gen, hours, "res")

    # =========================================================================
    # Segment variables for PWL (bidding curve) cost decomposition
    # Created for every generator and battery with a cost curve: a single
    # segment prices the output (discharge) at its own marginal cost, not at
    # fuel_cost (throughput_degradation_cost).
    # =========================================================================
    gen_seg_output = Dict{Tuple{Int,Int}, Any}()
    # A curve at a bus where the unit has no output variable (no capacity
    # there) is skipped, as in the master.
    for (g, bus_curves) in input.gen_cost_curves
        for (b, segs) in bus_curves
            if !isempty(segs) && b in buses_of_gen[g]
                n_seg = length(segs)
                sv = @variable(model, [k=1:n_seg, t=1:hours],
                               lower_bound=0, base_name="gseg_$(g)_$(b)")
                gen_seg_output[(g, b)] = sv
                # Link: gen_output[g,b,t] = sum of segment outputs
                for t in 1:hours
                    @constraint(model, gen_output[g, b, t] ==
                        sum(sv[k, t] for k in 1:n_seg),
                        base_name = "gseg_sum_g$(g)_b$(b)_t$(t)")
                end
            end
        end
    end

    bat_seg_discharge = Dict{Tuple{Int,Int}, Any}()
    for (bi, bus_curves) in input.bat_cost_curves
        for (b, segs) in bus_curves
            if !isempty(segs) && b in buses_of_bat[bi]
                n_seg = length(segs)
                sv = @variable(model, [k=1:n_seg, t=1:hours],
                               lower_bound=0, base_name="bseg_$(bi)_$(b)")
                bat_seg_discharge[(bi, b)] = sv
                # Link: bat_discharge[bi,b,t] = sum of segment outputs
                for t in 1:hours
                    @constraint(model, bat_discharge[bi, b, t] ==
                        sum(sv[k, t] for k in 1:n_seg),
                        base_name = "bseg_sum_bi$(bi)_b$(b)_t$(t)")
                end
            end
        end
    end

    return PowerSystemVariables(
        gen_output, gen_status, gen_startup, gen_shutdown,
        curtailment,
        bat_charge, bat_discharge, bat_soc,
        pair_lines,
        reserve_static, reserve_dynamic, reserve_static_loss, reserve_dynamic_loss,
        load_shed,
        buses_of_gen, gens_at_bus, buses_of_bat, bats_at_bus;
        re_target_shortfall = re_target_shortfall,
        co2_emissions = co2_emissions,
        bat_spillage = bat_spillage,
        ev_charging = ev_charging,
        ev_v2g = ev_v2g,
        ev_soc = ev_soc,
        ev_loss = ev_loss,
        electrolyzer_power = electrolyzer_power,
        loss_of_inertia = loss_of_inertia,
        balance_constraints = balance_constraints,
        loss_of_load_sectoral = loss_of_load_sectoral,
        co2_budget_violation = co2_budget_violation,
        rooftop_curtailment = rooftop_curtailment,
        demand_shift = demand_shift,
        reservoir_level = reservoir_level,
        reservoir_spillage = reservoir_spillage,
        reservoir_pump = reservoir_pump,
        gen_seg_output = gen_seg_output,
        bat_seg_discharge = bat_seg_discharge
    )
end

"""
    build_objective!(model, vars::PowerSystemVariables, input::PowerSystemInput)

Build the objective function: minimize total system cost.

Cost components:
1. Operational costs: fuel and maintenance per MWh; fixed O&M per MW·year
   of the capacity in service, prorated to the window
2. Startup costs (unit commitment mode)
3. Penalty costs: load shedding, curtailment, reserve shortage
4. CO2 costs

The dispatch builds nothing: in development runs the master's builds reach it
as existing capacity.
"""
function build_objective!(model, vars::PowerSystemVariables, input::PowerSystemInput)
    n_gen = length(input.generators)
    n_bat = length(input.batteries)
    n_bus = input.network.num_buses
    hours = input.temporal.hours

    # Temporal resolution: each timestep represents this many hours of energy.
    # All energy-based costs ($/MWh × MW × timesteps) must scale by this factor
    # to convert from per-timestep power to actual energy (MWh).
    temporal_resolution_hours = input.temporal.resolution_hours > 0 ? input.temporal.resolution_hours : 1

    # ==========================================================================
    # Operational Costs
    # ==========================================================================

    # Fuel costs ($/MWh × MWh) — sparse iteration over active (gen, bus) pairs
    # When a generator has a bidding curve, the cost is applied per segment
    # (PWL) instead of fuel_cost. Generators without one use the original path.
    fuel_cost = AffExpr(0.0)
    for g in 1:n_gen
        for b in vars.buses_of_gen[g]
            if haskey(vars.gen_seg_output, (g, b))
                # Bidding-curve (PWL) cost
                segs = input.gen_cost_curves[g][b]
                seg_vars = vars.gen_seg_output[(g, b)]
                for k in 1:length(segs), t in 1:hours
                    add_to_expression!(fuel_cost,
                        segs[k].marginal_cost, seg_vars[k, t])
                end
            else
                # Flat cost (original path — zero overhead)
                for t in 1:hours
                    add_to_expression!(fuel_cost,
                        input.generators[g].fuel_cost[b], vars.gen_output[g, b, t])
                end
            end
        end
    end

    # Maintenance costs ($/MWh × MWh) — sparse iteration
    maintenance_cost = AffExpr(0.0)
    for g in 1:n_gen
        for b in vars.buses_of_gen[g], t in 1:hours
            add_to_expression!(maintenance_cost,
                input.generators[g].maintenance_cost[b], vars.gen_output[g, b, t])
        end
    end

    # ==========================================================================
    # Battery Maintenance Cost
    # Cost = (charge + discharge) * maintenance_cost for each battery
    # ==========================================================================
    # Battery maintenance cost — sparse iteration over active (bat, bus) pairs
    battery_maintenance_cost = AffExpr(0.0)
    for bi in 1:n_bat
        for b in vars.buses_of_bat[bi], t in 1:hours
            mc = input.batteries[bi].maintenance_cost[b]
            add_to_expression!(battery_maintenance_cost, mc, vars.bat_charge[bi, b, t])
            add_to_expression!(battery_maintenance_cost, mc, vars.bat_discharge[bi, b, t])
        end
    end

    # ==========================================================================
    # Battery Throughput Degradation Cost
    # Cost = discharge * throughput_degradation_cost for each battery
    # ==========================================================================
    # Battery throughput degradation cost — sparse iteration
    # When a battery has a discharge cost curve, apply it per segment.
    battery_throughput_degradation_cost = AffExpr(0.0)
    for bi in 1:n_bat
        for b in vars.buses_of_bat[bi]
            if haskey(vars.bat_seg_discharge, (bi, b))
                segs = input.bat_cost_curves[bi][b]
                seg_vars = vars.bat_seg_discharge[(bi, b)]
                for k in 1:length(segs), t in 1:hours
                    add_to_expression!(battery_throughput_degradation_cost,
                        segs[k].marginal_cost, seg_vars[k, t])
                end
            else
                for t in 1:hours
                    add_to_expression!(battery_throughput_degradation_cost,
                        input.batteries[bi].throughput_degradation_cost[b],
                        vars.bat_discharge[bi, b, t])
                end
            end
        end
    end

    # ==========================================================================
    # Startup Costs (UC mode only)
    # ==========================================================================
    startup_cost = AffExpr(0.0)
    if vars.gen_startup !== nothing
        for g in 1:n_gen
            gen = input.generators[g]
            for b in committed_buses(gen, vars.buses_of_gen[g]), t in 1:hours
                # start_up_cost starts the whole plant: one of its N units
                # costs start_up_cost / N
                add_to_expression!(startup_cost,
                    gen.start_up_cost[b] / units_of(gen, b), vars.gen_startup[g, b, t])
            end
        end
    end

    # ==========================================================================
    # Penalty Costs
    # ==========================================================================

    # Load shedding penalty (VOLL × MWh) — node-level
    #
    # With a sectoral decomposition, the sectors' shed is priced at
    # VOLL × criticality below (e.g. medium=10, high=100,
    # critical=1000); only the unclassified remainder
    # (load_shed − Σ sectoral shed, see add_sectoral_demand_constraints!)
    # is priced here, at VOLL × the node's demand-weighted mean criticality
    # (sector_remainder_multiplier). Pricing all of load_shed here would
    # double-count every sectoral MWh.
    n_node = input.network.num_nodes
    has_sectoral = vars.loss_of_load_sectoral !== nothing &&
                   !isempty(vars.loss_of_load_sectoral)
    voll_at = [node_penalty(input, :loss_of_load, input.loss_of_load_penalty, n) for n in 1:n_node]
    load_shed_cost = AffExpr(0.0)
    for b in 1:n_bus, t in 1:hours
        add_to_expression!(load_shed_cost, voll_at[input.network.bus_to_node[b]], vars.load_shed[b, t])
    end
    if has_sectoral
        sectors = collect(keys(vars.loss_of_load_sectoral))
        buses_of_node = [Int[] for _ in 1:n_node]
        for b in 1:n_bus
            push!(buses_of_node[input.network.bus_to_node[b]], b)
        end
        for n in 1:n_node, t in 1:hours
            voll = voll_at[n]
            m = sector_remainder_multiplier(sectors, input.sectoral_criticality,
                                            s -> _sectoral_demand_at(input, s, t, n))
            for b in buses_of_node[n]
                add_to_expression!(load_shed_cost, voll * (m - 1.0), vars.load_shed[b, t])
            end
            for lol_vars in values(vars.loss_of_load_sectoral)
                add_to_expression!(load_shed_cost, -voll * m, lol_vars[n, t])
            end
        end
    end


    # Curtailment penalty in the objective.
    #
    # Original design (left as comment for context): "Curtailment has zero
    # penalty in the objective. Limiting curtailment is handled by the
    # max_curtailment_ratio constraint in the master problem." That constraint
    # is added per-rep-day (master_problem.jl:2160) but empirically does not
    # bind for the full-year operational LP — runs from late 2042 onwards show
    # 40–65% annual curtailment vs the configured 5% ratio, despite every day
    # having an identical solar profile (so master and operational should
    # agree). Until that disconnect is root-caused, expose the configured
    # `curtailment_cost` ($/MWh) directly in the operational
    # objective so the LP and the master (via NPV) trade curtailment against
    # storage capex on an explicit economic basis.
    # Priced per node, at its system's price: curtailment and the static and
    # dynamic reserve shortfalls
    function node_cost(A, name, price)
        cost = AffExpr(0.0)
        for n in 1:n_node
            c = node_penalty(input, name, price, n)
            for t in 1:hours
                add_to_expression!(cost, c, node_hour_term(A, n, t))
            end
        end
        return cost
    end
    curtailment_cost = node_cost(vars.curtailment, :curtailment_cost, input.curtailment_cost)
    reserve_static_cost = node_cost(vars.reserve_static_loss, :loss_of_reserve_static,
                                    input.loss_of_reserve_static)
    reserve_dynamic_cost = node_cost(vars.reserve_dynamic_loss, :loss_of_reserve_dynamic,
                                     input.loss_of_reserve_dynamic)

    # ==========================================================================
    # CO2 Costs
    # ==========================================================================
    co2_cost_expr = AffExpr(0.0)
    if input.co2_cost > 0   # the highest of a merged run's systems
        # CO2 cost based on fuel type and emissions — sparse iteration
        for g in 1:n_gen, b in vars.buses_of_gen[g]
            coeff = node_penalty(input, :co2_cost, input.co2_cost, input.network.bus_to_node[b]) *
                    co2_per_mwh(input, input.generators[g], b)
            coeff == 0.0 && continue
            for t in 1:hours
                add_to_expression!(co2_cost_expr, coeff, vars.gen_output[g, b, t])
            end
        end
    end

    # ==========================================================================
    # Inertia Loss Penalty
    # ==========================================================================
    inertia_cost = AffExpr(0.0)
    if vars.loss_of_inertia !== nothing
        inertia_cost = @expression(model,
            input.loss_of_inertia_penalty * sum(vars.loss_of_inertia[t] for t in 1:hours)
        )
    end

    # ==========================================================================
    # EV Loss Penalty (for not meeting target SOC)
    # ==========================================================================
    ev_loss_cost = AffExpr(0.0)
    if vars.ev_loss !== nothing && input.ev_config !== nothing
        for n in 1:n_node
            c = node_penalty(input, :ev_loss, input.ev_config.loss_penalty, n)
            for t in 1:hours
                add_to_expression!(ev_loss_cost, c, vars.ev_loss[n, t])
            end
        end
    end

    # ==========================================================================
    # RE Target Shortfall Penalty
    # The slack of the RE target row (`add_renewable_constraint!`), charged
    # at the configured per-MWh penalty (as the master charges its own).
    # ==========================================================================
    # The shortfall is in MWh over the window, not per step, but this cost
    # sits with the energy costs that are multiplied by the step length:
    # divide it back out (as the CO2 budget violation below).
    fre_penetration_cost = AffExpr(0.0)
    if vars.re_target_shortfall !== nothing
        # The configured penalty, or the default (a penalty derived from the
        # price of unserved load reached 1e9 and broke the simplex). The
        # run says once when the default applies, not every window.
        # Each system pays its own.
        groups = re_target_groups(input)
        for (k, shorts) in vars.re_target_shortfall
            price = re_shortfall_penalty(area_penalty(input, :fre_penetration_loss,
                                                      input.fre_penetration_penalty, groups[k].nodes))
            for short in shorts
                add_to_expression!(fre_penetration_cost, price / temporal_resolution_hours, short)
            end
        end
    end

    # ==========================================================================
    # End-level shortfalls: the batteries' year-end SOC floor (BAT-5) and the
    # reservoirs' end target, added where their rows are built
    # ==========================================================================
    soc_violation_cost = AffExpr(0.0)

    # ==========================================================================
    # V2G Compensation
    # Payment to EV owners for V2G energy. It is a transfer between agents,
    # not a system cost: the benefit of V2G is already the generation it
    # displaces in the power balance. Reported only, never in the objective.
    # ==========================================================================
    v2g_compensation = AffExpr(0.0)
    if vars.ev_v2g !== nothing && input.ev_config !== nothing
        has_elec_price_v2g = !isempty(input.electricity_price) && length(input.electricity_price) >= hours
        if has_elec_price_v2g
            # Time-varying V2G compensation using electricity price (matches Python legacy)
            for n in 1:n_node, t in 1:hours
                add_to_expression!(v2g_compensation, input.electricity_price[t], vars.ev_v2g[n, t])
            end
        elseif input.ev_config.v2g_compensation > 0
            # Fallback to constant compensation
            v2g_compensation = @expression(model,
                input.ev_config.v2g_compensation * sum(vars.ev_v2g[n, t]
                    for n in 1:n_node, t in 1:hours)
            )
        end
    end

    # ==========================================================================
    # Sectoral Load Shedding Penalties
    # Weighted by sector criticality (higher criticality = higher penalty)
    # ==========================================================================
    sectoral_load_shed_cost = AffExpr(0.0)
    if vars.loss_of_load_sectoral !== nothing && !isempty(vars.loss_of_load_sectoral)
        for (sector, lol_vars) in vars.loss_of_load_sectoral
            # Get criticality weight for this sector (default 1.0)
            criticality = get(input.sectoral_criticality, sector, 1.0)
            for n in 1:n_node, t in 1:hours
                add_to_expression!(sectoral_load_shed_cost, lol_vars[n, t], voll_at[n] * criticality)
            end
        end
    end

    # ==========================================================================
    # CO2 Budget Violation Penalty
    # Penalty for exceeding CO2 budget - default 500 per tonne
    # ==========================================================================
    # The violation is in tonnes, not per step, but this cost sits with the
    # energy costs that are multiplied by the step length: divide it back out.
    # Each budget group pays its own penalty.
    co2_budget_violation_cost = AffExpr(0.0)
    if vars.co2_budget_violation !== nothing
        co2_groups = co2_budget_groups(input)
        for (k, viol) in vars.co2_budget_violation
            add_to_expression!(co2_budget_violation_cost,
                co2_groups[k].violation_penalty / temporal_resolution_hours, viol)
        end
    end

    # ==========================================================================
    # Rooftop Solar Curtailment Penalty
    # Penalty for curtailing rooftop solar
    # ==========================================================================
    rooftop_curtailment_cost = AffExpr(0.0)
    if vars.rooftop_curtailment !== nothing
        # Use config-based rooftop curtailment penalty (default 5.0)
        for n in 1:n_node
            c = node_penalty(input, :rooftop_curtailment, input.rooftop_curtailment_penalty, n)
            for t in 1:hours
                add_to_expression!(rooftop_curtailment_cost, c, vars.rooftop_curtailment[n, t])
            end
        end
    end

    # ==========================================================================
    # Battery Spillage Cost
    # Cost of spilling energy without grid injection - opportunity cost
    # Matches Python: bat_spillage * electricity_price[t]
    # ==========================================================================
    spillage_cost = AffExpr(0.0)
    if vars.bat_spillage !== nothing
        # Check if electricity_price is available; if not, use fallback
        has_elec_price = !isempty(input.electricity_price) && length(input.electricity_price) >= hours

        for bi in 1:n_bat
            if input.batteries[bi].spillage
                for b in vars.buses_of_bat[bi], t in 1:hours
                    if vars.bat_spillage[bi, b, t] !== nothing
                        # Use time-varying electricity price if available (matches Python line 1763)
                        price_t = has_elec_price ? input.electricity_price[t] :
                            0.01 * voll_at[input.network.bus_to_node[b]]
                        add_to_expression!(spillage_cost,
                            vars.bat_spillage[bi, b, t], price_t)
                    end
                end
            end
        end
    end

    # Converter variable costs are charged by charge_converter_costs! once
    # add_converter_constraints! has created the converter variables (after
    # this function); building them here gave an empty expression.

    # ==========================================================================
    # Electrolyzer Costs (A4 fix: was computed but not added to objective)
    # Variable cost on power consumption
    # ==========================================================================
    electrolyzer_cost = AffExpr(0.0)
    # Fixed O&M ($/MW·year × rated power, the master's builds included): an
    # annual cost, prorated to the window below like the generators'
    electrolyzer_fixed_cost = AffExpr(0.0)
    if vars.electrolyzer_power !== nothing
        for (e, config) in enumerate(input.electrolyzers)
            for b in 1:n_bus, t in 1:hours
                if length(config.variable_cost) >= b
                    add_to_expression!(electrolyzer_cost, config.variable_cost[b],
                                       vars.electrolyzer_power[e, b, t])
                end
                # Water cost ($/kg H2) on the hydrogen produced (#89)
                if config.water_cost != 0 && length(config.eff_at_rated) >= b
                    add_to_expression!(electrolyzer_cost,
                        config.water_cost * electrolyzer_h2_per_mwh(config, b),
                        vars.electrolyzer_power[e, b, t])
                end
            end
            for b in 1:n_bus
                if length(config.rated_power) >= b && length(config.fixed_cost) >= b
                    add_to_expression!(electrolyzer_fixed_cost,
                                       config.rated_power[b] * config.fixed_cost[b])
                end
            end
        end
    end

    # ==========================================================================
    # Demand Shifting Cost: demand_shift_cost_rate per MWh and per hour moved
    # (an energy cost, so the MW variable is multiplied by Δt with the others)
    # ==========================================================================
    demand_shift_cost = AffExpr(0.0)
    if vars.demand_shift !== nothing && !isempty(vars.demand_shift)
        for (sector, shift_vars) in vars.demand_shift
            for ((b, t, t_dest), var) in shift_vars
                add_to_expression!(demand_shift_cost, var,
                    abs(t - t_dest) * temporal_resolution_hours * input.demand_shift_cost_rate)
            end
        end
    end

    # ==========================================================================
    # Reservoir Spillage Cost (opportunity cost of wasted water)
    # ==========================================================================
    reservoir_spillage_cost = AffExpr(0.0)
    if vars.reservoir_spillage !== nothing
        has_elec_price_res = !isempty(input.electricity_price) && length(input.electricity_price) >= hours
        for g in 1:n_gen
            gen = input.generators[g]
            if any(gen.reservoir_capacity .> 0) && gen.reservoir_spillage_allowed
                for b in vars.buses_of_gen[g], t in 1:hours
                    if gen.reservoir_capacity[b] > 0
                        price_t = has_elec_price_res ? input.electricity_price[t] :
                            0.01 * voll_at[input.network.bus_to_node[b]]
                        add_to_expression!(reservoir_spillage_cost,
                            vars.reservoir_spillage[g, b, t], price_t)
                    end
                end
            end
        end
    end

    # Fixed O&M of generators and batteries ($/MW/year × power in service):
    # an annual cost, prorated to the window below like the other
    # non-energy costs
    fixed_om_cost = fixed_om_annual_cost(vars, input)

    # ==========================================================================
    # Total Objective
    # Each timestep represents temporal_resolution_hours hours of energy.
    # Energy-based costs ($/MWh × MW) must be scaled by this factor.
    # Non-energy costs (annual $/MW, retirement) are NOT scaled.
    # ==========================================================================
    energy_costs = (
        fuel_cost + maintenance_cost +
        battery_maintenance_cost + battery_throughput_degradation_cost +
        load_shed_cost + curtailment_cost +
        reserve_static_cost + reserve_dynamic_cost +
        co2_cost_expr +
        inertia_cost + ev_loss_cost + fre_penetration_cost +
        soc_violation_cost +
        sectoral_load_shed_cost +
        co2_budget_violation_cost + rooftop_curtailment_cost + spillage_cost +
        electrolyzer_cost +
        demand_shift_cost +
        reservoir_spillage_cost
    )
    # Scale non-energy (one-shot annual) costs by the window's fraction
    # of the year, so that summing operational rolling-window objectives
    # across the year recovers the full annual cost exactly once.
    # Without this scaling each of ~61 windows adds the full non-energy
    # cost block, inflating reported objectives by ~50–60×.
    # For master typical-day dispatch (own objective), this code path is
    # not hit so master's investment costing is unaffected.
    annual_hours = Float64(input.hours_per_year)
    window_real_hours = Float64(hours * temporal_resolution_hours)
    non_energy_window_fraction = annual_hours > 0 ?
        window_real_hours / annual_hours : 1.0
    non_energy_costs = fixed_om_cost + electrolyzer_fixed_cost
    # Start-ups are events inside the window: charged in full, neither per
    # MWh nor prorated (they were prorated × window/year like the annual costs)
    @objective(model, Min,
        temporal_resolution_hours * energy_costs +
        non_energy_window_fraction * non_energy_costs +
        startup_cost
    )

    # Store individual cost expressions for granular extraction after solve.
    # Energy-based costs will be scaled by temporal_resolution_hours at extraction time.
    model.ext[:cost_expressions] = Dict{Symbol, Any}(
        :fuel_cost => fuel_cost,
        # Window share of the annual fixed O&M (not per step: not × tres)
        :fixed_om_cost => non_energy_window_fraction * fixed_om_cost,
        :maintenance_cost => maintenance_cost,
        :startup_cost => startup_cost,
        :battery_maintenance_cost => battery_maintenance_cost,
        :battery_degradation_cost => battery_throughput_degradation_cost,
        :load_shedding_cost => load_shed_cost + sectoral_load_shed_cost,
        :curtailment_cost => curtailment_cost + rooftop_curtailment_cost,
        :reserve_static_cost => reserve_static_cost,
        :reserve_dynamic_cost => reserve_dynamic_cost,
        :co2_emission_cost => co2_cost_expr + co2_budget_violation_cost,
        :fre_penetration_cost => fre_penetration_cost,
        :inertia_cost => inertia_cost + ev_loss_cost,
        :soc_violation_cost => soc_violation_cost,
        :v2g_compensation => v2g_compensation,
        # An energy term (× step length at extraction): the window's share of
        # the annual fixed cost is divided by it to come out unscaled
        :electrolyzer_cost => electrolyzer_cost +
            (non_energy_window_fraction / temporal_resolution_hours) * electrolyzer_fixed_cost,
        :converter_cost => AffExpr(0.0),   # set by charge_converter_costs!
        :spillage_cost => spillage_cost,
        :reservoir_spillage_cost => reservoir_spillage_cost,
        :demand_shift_cost => demand_shift_cost,
        :rooftop_curtailment_cost => rooftop_curtailment_cost,
        # Added by add_n1_security_constraints!, which runs after this.
        :n1_security_shortfall_cost => AffExpr(0.0),
    )
    model.ext[:temporal_resolution_hours] = temporal_resolution_hours
end

"""
    name_suffix(input) -> String

What the names of the rows and variables a shared builder adds end in:
`input.name_suffix` when the input has one (a master's representative day
or period, `_y{y}_d{d}`, so that the master's binding report can tell its
year and each day's rows have their own names), else nothing (the
dispatch).
"""
name_suffix(input) = hasproperty(input, :name_suffix) ? String(input.name_suffix) : ""

"""
    add_demand_constraints!(model, vars::PowerSystemVariables, input::PowerSystemInput)

Add power balance (demand satisfaction) constraints at each node.
Stores constraint references in vars.balance_constraints for dual extraction.

Matches legacy PowerSystem.py power balance:
  inflow + gen_output + bat_discharge == outflow + demand + bat_charge + reserves + curtailment

For single-node systems, adds full power balance directly.
For multi-node systems, the KCL in add_dc_constraints! handles the balance including
transmission flows, so we skip the simple balance here.
"""
function add_demand_constraints!(model, vars::PowerSystemVariables, input;
    extra_injections_fn::Union{Nothing, Function} = nothing)
    sfx = name_suffix(input)
    n_gen = length(input.generators)
    n_bat = length(input.batteries)
    n_bus = input.network.num_buses
    hours = input.temporal.hours

    # Callers (create_power_system, master_problem.jl) choose DCOPF
    # (add_dc_constraints!) vs copper-plate balance; this function MUST add
    # balance constraints unconditionally.

    shift_net = demand_shift_net(vars)

    for t in 1:hours
        for b in 1:n_bus
            # Total generation at bus — sparse: only generators with capacity at this bus
            total_gen = @expression(model,
                sum(vars.gen_output[g, b, t] for g in vars.gens_at_bus[b]; init=AffExpr(0.0))
            )

            # Battery discharge and charge — sparse: only batteries at this bus
            bat_discharge = @expression(model,
                sum(vars.bat_discharge[bi, b, t] for bi in vars.bats_at_bus[b]; init=AffExpr(0.0))
            )

            bat_charge_sum = @expression(model,
                sum(vars.bat_charge[bi, b, t] for bi in vars.bats_at_bus[b]; init=AffExpr(0.0))
            )

            # Node index and demand fraction for node-level variable scaling.
            # Connection buses (role="connection") carry no demand: bus_df is
            # forced to 0 so all demand-side terms (load_shed, reserves, EV,
            # rooftop, demand) drop out of the bus-level KCL.
            ni = input.network.bus_to_node[b]
            bus_role = input.network.buses[b].role
            is_load_bus = bus_role == "load" || bus_role == "mixed"
            bus_df = is_load_bus ? input.network.buses[b].demand_fraction : 0.0

            # EV V2G (supply side) and charging (demand side)
            # Node-level variables scaled by demand_fraction (same as load_shed, reserves)
            ev_v2g_term = if vars.ev_v2g !== nothing
                vars.ev_v2g[ni, t] * bus_df
            else
                AffExpr(0.0)
            end

            ev_charging_term = if vars.ev_charging !== nothing
                vars.ev_charging[ni, t] * bus_df
            else
                AffExpr(0.0)
            end

            # Electrolyzer power (demand side)
            electrolyzer_term = if vars.electrolyzer_power !== nothing
                electrolyzer_load(vars, b, t)
            else
                AffExpr(0.0)
            end

            # Reservoir pump power (demand side — pumping consumes electricity)
            reservoir_pump_term = AffExpr(0.0)
            if vars.reservoir_pump !== nothing
                for g in vars.gens_at_bus[b]
                    gen = input.generators[g]
                    if gen.reservoir_capacity[b] > 0 && gen.reservoir_pump_capacity[b] > 0
                        add_to_expression!(reservoir_pump_term, vars.reservoir_pump[g, b, t])
                    end
                end
            end

            # Bus demand from parent node scaled by demand_fraction
            bus_demand = input.demand[t, ni] * bus_df

            # Rooftop solar generation (indexed per node, scaled by demand_fraction)
            rooftop_gen_term = if hasproperty(input, :rooftop_generation) && input.rooftop_generation !== nothing
                input.rooftop_generation[t, ni] * bus_df
            else
                0.0
            end

            # Rooftop curtailment term (node-level, scaled by demand_fraction)
            rooftop_curt_term = if vars.rooftop_curtailment !== nothing
                vars.rooftop_curtailment[ni, t] * bus_df
            else
                AffExpr(0.0)
            end

            # Extra injection terms from caller (master: tech_output, bat_tech, sectoral_lol)
            extra_term = if extra_injections_fn !== nothing
                extra_injections_fn(b, t)
            else
                AffExpr(0.0)
            end

            # Demand moved into this step by demand shifting (net, may be < 0)
            shift_term = haskey(shift_net, (ni, t)) ? shift_net[(ni, t)] * bus_df : AffExpr(0.0)

            # Power balance (node-level vars scaled by demand_fraction for bus-level KCL):
            # LHS: gen_output + bat_discharge + EV_V2G + load_shed + rooftop_gen + extra
            # RHS: bus_demand + shifted demand + electrolyzer + bat_charge + EV_charging + rooftop_curtailment
            # Reserves are headroom, not energy: they are held in
            # add_reserve_constraints! and do not enter the balance.
            con = @constraint(model,
                total_gen + bat_discharge + ev_v2g_term + vars.load_shed[b, t] + rooftop_gen_term + extra_term ==
                bus_demand + shift_term + electrolyzer_term + bat_charge_sum + reservoir_pump_term +
                ev_charging_term + rooftop_curt_term,
                base_name = "balance_b$(b)_t$(t)$(sfx)"
            )

            # Store constraint reference for dual extraction
            if vars.balance_constraints !== nothing
                vars.balance_constraints[(b, t)] = con
            end
        end

        # ── Per-node constraints (outside bus loop) ──
        n_node = input.network.num_nodes
        for ni in 1:n_node
            # Rooftop curtailment cannot exceed available rooftop generation at node
            if vars.rooftop_curtailment !== nothing && hasproperty(input, :rooftop_generation) && input.rooftop_generation !== nothing
                limit_above!(model, vars.rooftop_curtailment[ni, t], input.rooftop_generation[t, ni],
                             () -> "rooftop_curt_limit_n$(ni)_t$(t)$(sfx)")
            end
        end

        # Per-bus cap: load_shed is UNSERVED DEMAND, so it can never exceed
        # the demand actually sitting at that bus.
        #
        # It enters the power balance above on the SUPPLY side, so leaving it
        # unbounded turns it into virtual generation: the solver "sheds" far
        # more than a bus consumes and exports the surplus over the network.
        # In one case 1 504 MW were shed at a 33 MW bus, and 66 % of the reported
        # load shedding was this artefact rather than real unserved load.
        # Relaxing the VOLL penalty is not a substitute for the bound — an
        # expensive virtual generator is still a virtual generator, and it
        # both inflates the shed metric and displaces real dispatch.
        # The zero-demand case (a bus with no load) is this same bound at 0.
        for b in 1:n_bus
            ni = input.network.bus_to_node[b]
            bus_role = input.network.buses[b].role
            is_load_bus = bus_role == "load" || bus_role == "mixed"
            bus_df = is_load_bus ? input.network.buses[b].demand_fraction : 0.0
            bus_demand_t = input.demand[t, ni] * bus_df
            shed = vars.load_shed[b, t]
            shed isa VariableRef && limit_above!(model, shed, max(bus_demand_t, 0.0),
                                                 () -> "max_load_shed_b$(b)_t$(t)$(sfx)")
        end
    end
end

"""
    add_generator_constraints!(model, vars::PowerSystemVariables, input::PowerSystemInput)

Add generator operational constraints: capacity, ramps, min up/down times.

- Every generator: gen_output <= rated * availability
- Unit commitment, every committed unit ([`is_committed`](@ref): not a
  variable renewable, not hydro): gen_output <= M * gen_status,
  gen_output >= min_power * rated * gen_status, start-ups, min up/down
- Ramps, of the committed units while they stay on
  ([`add_generator_ramp_constraints!`](@ref))
- Curtailment is NOT part of generator capacity constraints (it's per-node, defined separately)

Unit commitment with `num_units = N > 1` at a bus (clustered units):
`gen_status` counts the units online (integer 0..N), each of `rated / N`:
- min_power × rated/N × status <= gen_output <= rated/N × status
- gen_output <= rated × availability, and status <= ceil(N × availability):
  availability is the share of the plant's units available, so a derated
  plant commits only the units it still has
- startup >= status[t] − status[t−1] (units started)
- min up: Σ startup over the last min_up steps <= status[t]
- min down: Σ shutdown over the last min_down steps <= N − status[t], with
  shutdown = startup − (status[t] − status[t−1])
With N = 1 the binary formulation is unchanged.
"""
function add_generator_constraints!(model, vars::PowerSystemVariables, input;
    capacity_override::Union{Dict{Tuple{Int,Int}, Any}, Nothing} = nothing)
    sfx = name_suffix(input)
    n_gen = length(input.generators)
    n_bus = input.network.num_buses
    hours = input.temporal.hours
    tres = input.temporal.resolution_hours > 0 ? input.temporal.resolution_hours : 1
    # UC mode is identified by gen_startup being present (gen_status always exists)
    is_uc = vars.gen_startup !== nothing
    # Big-M for on/off constraints. It only needs to force gen_output→0 when the
    # unit is off (status=0); when on it must be ≥ the unit's own capacity so it
    # never caps output below the (already-present) `gen_output ≤ capacity`
    # bound. max-demand is NOT a valid ceiling: aggregated generators routinely
    # exceed the biggest node's demand (e.g. all of a node's gas collapsed onto
    # one bus → 46 GW while peak nodal demand is ~12 GW), and a max-demand big-M
    # then clamps them, stranding the surplus and shedding load at VoLL. Use a
    # per-generator big-M sized to each unit's capacity.
    _demand_M = max(maximum(input.demand) * 1.1, 1e4)

    for g in 1:n_gen
        gen = input.generators[g]

        for b in vars.buses_of_gen[g]
            rated = gen.rated_power[b]
            # Committed in this unit-commitment dispatch (is_committed): not
            # a variable renewable, whose output only follows its
            # availability, and not hydro
            committed = capacity_override === nothing && is_uc &&
                        is_committed(gen, b)

            # When capacity_override provided (master problem), use precomputed capacity
            # and skip degradation
            if capacity_override !== nothing && haskey(capacity_override, (g, b))
                total_capacity = capacity_override[(g, b)]
            else
                # Age-based degradation and end of life
                rated = generator_power_in_service(gen, b, input)
                total_capacity = rated
            end

            # Segment upper bounds for PWL cost decomposition
            if haskey(vars.gen_seg_output, (g, b))
                segs = input.gen_cost_curves[g][b]
                seg_vars = vars.gen_seg_output[(g, b)]
                for k in 1:length(segs), t in 1:hours
                    seg_cap = segs[k].fraction * total_capacity
                    # availability caps every generator: 1.0 by default, the
                    # capacity factor for renewables, and <1 during a scheduled
                    # outage (deterministic interruptions). No-op when 1.0, so
                    # dispatchable units are unaffected unless an outage applies.
                    avail = gen.availability[t, b]
                    limit_above!(model, seg_vars[k, t], seg_cap * avail,
                                 () -> "gseg_cap_g$(g)_b$(b)_k$(k)_t$(t)$(sfx)")
                end
            end

            # Per-generator big-M: ≥ this unit's own capacity so the on/off
            # constraint below only zeroes output when off — never clamps a
            # large aggregated unit below its rated power.
            M_gb = max(_demand_M, gen.rated_power[b] * 1.1)

            # Clustered unit commitment: N identical units of rated / N each
            N = units_of(gen, b)
            clustered = N > 1 && committed

            for t in 1:hours
                # availability caps every generator (see segment note above):
                # default 1.0, CF for renewables, <1 under a scheduled outage.
                avail = gen.availability[t, b]
                limit_above!(model, vars.gen_output[g, b, t], total_capacity * avail,
                             () -> "gen_max_g$(g)_b$(b)_t$(t)$(sfx)")

                # gen_status big-M only for a committed unit (UC dispatch, not
                # the master). In economic dispatch there is no gen_status: the
                # big-M would be redundant with `gen_output <= total_capacity`
                # and only pollute the LP matrix with a coefficient of M (~1e4).
                if clustered
                    # Each online unit gives at most rated / N, and only
                    # the units still available can be committed
                    @constraint(model,
                        vars.gen_output[g, b, t] <= (rated / N) * vars.gen_status[g, b, t],
                        base_name = "gen_online_max_g$(g)_b$(b)_t$(t)$(sfx)")
                    n_avail = units_available(N, avail)
                    n_avail < N && @constraint(model,
                        vars.gen_status[g, b, t] <= n_avail,
                        base_name = "units_available_g$(g)_b$(b)_t$(t)$(sfx)")
                elseif committed
                    @constraint(model,
                        vars.gen_output[g, b, t] <= M_gb * vars.gen_status[g, b, t],
                        base_name = "gen_online_max_g$(g)_b$(b)_t$(t)$(sfx)"
                    )
                end

                if committed
                    # Minimum stable output of each online unit
                    min_out = gen.min_power[b] * rated
                    clustered && (min_out /= N)
                    @constraint(model,
                        vars.gen_output[g, b, t] >= min_out * vars.gen_status[g, b, t],
                        base_name = "gen_min_stable_g$(g)_b$(b)_t$(t)$(sfx)"
                    )
                end
            end

            add_generator_ramp_constraints!(model, vars, input, g, b, total_capacity,
                                            committed && rated > 0 ? N : 0, tres)

            # Unit commitment logic (only in operational dispatch, not master)
            if clustered && rated > 0
                add_clustered_commitment!(model, vars, input, g, b, N, tres)
            elseif committed && rated > 0
                # min_up / min_down are in hours; the constraints count time
                # steps. Round up so a step longer than the minimum still
                # enforces at least one step (8 h at 6-h steps → 2 steps).
                min_up = ceil(Int, gen.min_up_time[b] / tres)
                min_down = ceil(Int, gen.min_down_time[b] / tres)
                before = units_before(input, g, b, 1)
                up_left, down_left = commitment_left(gen, b, 1, before, min_up, min_down, hours)

                for t in 1:hours
                    prev_status = t > 1 ? vars.gen_status[g, b, t-1] : last(before)

                    @constraint(model,
                        vars.gen_startup[g, b, t] >= vars.gen_status[g, b, t] - prev_status,
                        base_name = "startup_detect_g$(g)_b$(b)_t$(t)$(sfx)"
                    )

                    # What is left of the minimum times of the windows before
                    up_left[t] > 0 && @constraint(model,
                        vars.gen_status[g, b, t] >= up_left[t],
                        base_name = "min_up_seam_g$(g)_b$(b)_t$(t)$(sfx)")
                    down_left[t] > 0 && @constraint(model,
                        vars.gen_status[g, b, t] <= 1 - down_left[t],
                        base_name = "min_down_seam_g$(g)_b$(b)_t$(t)$(sfx)")

                    for τ in max(1, t - min_up + 1):t
                        τ_prev = τ > 1 ? vars.gen_status[g, b, τ-1] : last(before)
                        @constraint(model,
                            vars.gen_status[g, b, t] >= vars.gen_status[g, b, τ] - τ_prev,
                            base_name = "min_up_g$(g)_b$(b)_t$(t)_tau$(τ)$(sfx)"
                        )
                    end

                    for τ in max(1, t - min_down + 1):t
                        τ_prev = τ > 1 ? vars.gen_status[g, b, τ-1] : last(before)
                        @constraint(model,
                            1 - vars.gen_status[g, b, t] >= τ_prev - vars.gen_status[g, b, τ],
                            base_name = "min_down_g$(g)_b$(b)_t$(t)_tau$(τ)$(sfx)"
                        )
                    end
                end
            end
        end
    end

end

"""
    units_before(input, g, b, N) -> Vector{Float64}

Units of generator `g` at bus `b` online in the steps before the window, the
last one just before it, as whole numbers up to `N`. Without a previous
window (the first of a year, or after one that did not solve) the units are
off: `[0.0]`.
"""
function units_before(input, g::Int, b::Int, N::Int)
    status = input.generator_status_before
    isempty(status) && return [0.0]
    return [clamp(round(u), 0.0, Float64(N)) for u in @view status[g, b, :]]
end

"""
    commitment_left(gen, b, N, before, min_up, min_down, hours) -> (up, down)

Units that must stay online (`up[t]`) and offline (`down[t]`) in each step of
the window because they started, or stopped, less than `min_up` (`min_down`)
steps ago in the windows before, as PyPSA's `must_stay_up` and
`must_stay_down`. `before` is [`units_before`](@ref).

A unit that an outage leaves without the power to run is off, and what was
left of its minimum up time ends there.
"""
function commitment_left(gen, b::Int, N::Int, before::Vector{Float64},
                         min_up::Int, min_down::Int, hours::Int)
    n = length(before)          # before[n] is step 0, before[i] step i − n
    # Of the units that joined a state since step t − minimum + 1, those that
    # are still in it (`units[i]` units are, in step i − n)
    function held(units, minimum, t)
        h = 0.0
        for i in max(2, n + t - minimum + 1):n
            h = min(h + max(0.0, units[i] - units[i-1]), units[i])
        end
        return h
    end
    off = N .- before
    up, down = zeros(hours), zeros(hours)
    able = Float64(N)
    for t in 1:hours
        able = min(able, units_able(gen, b, N, t))
        up[t] = min(held(before, min_up, t), able)
        down[t] = held(off, min_down, t)
    end
    return up, down
end

"""
    units_able(gen, b, N, t) -> Int

Units of `N` that can be online in step `t`: those available
([`units_available`](@ref)), each at its minimum output.
"""
function units_able(gen, b::Int, N::Int, t::Int)
    avail, pmin = gen.availability[t, b], gen.min_power[b]
    n = units_available(N, avail)
    return pmin > 0 ? min(n, floor(Int, N * avail / pmin + 1e-6)) : n
end

"""
    availability_drop(avail, t) -> Float64

Share of a unit's capacity lost from step `t − 1` to step `t` (`avail(t)`:
its availability), 0 when it does not fall. What a unit gives up because it
is no longer available is not a ramp: the ramp-down rows leave it free, so a
scheduled outage never asks for a ramp the unit cannot make.
"""
availability_drop(avail, t::Int) = max(0.0, avail(t - 1) - avail(t))

"""
    add_generator_ramp_constraints!(model, vars, input, g, b, capacity, units, tres)

Ramp limits (GEN-3) of generator `g` at bus `b`, from the previous window's
last step (`generator_output_prev`, none in the first window of a year) on.
Rates are fractions of `capacity` per hour, so a step of `tres` hours moves up
to `R = min(1, ramp × tres)` of it. A rate <= 0 means no limit: a literal zero
would hold the unit at its first output for the whole year.

`units = 0` (economic dispatch, the master, units that are not committed):

    p[t] − p[t−1] ≤ R_up C
    p[t−1] − p[t] ≤ R_down C + C × availability_drop

With commitment the `units` of `c = C / units` each follow the ramp only while
they stay on (`u` online, `v` started, `w = v − (u[t] − u[t−1])` stopped), as
in GenX. A unit starts at up to `S = max(min_power, R)` of its rating and
stops from up to that level:

    p[t] − p[t−1] ≤ c (R_up (u[t] − v[t]) + S_up v[t] − min_power w[t])
    p[t−1] − p[t] ≤ c (R_down (u[t] − v[t]) + S_down w[t] − min_power v[t])
                    + C × availability_drop

Where a step's ramp covers the whole rating (`R = 1`) nothing is left to
limit, the output being between 0 and `C × availability`: the row is the
first form, without what the unit loses, and the dispatch does not write it
(`limits_as_bounds`; at 2-hour steps that is every ramp row of a plant that
crosses its range in two hours or less). One case keeps its row there: the
ramp down from a previous window that left the unit above `C` (the capacity
fell between two years), which holds the first step up.
"""
function add_generator_ramp_constraints!(model, vars, input, g::Int, b::Int, capacity,
                                         units::Int, tres)
    sfx = name_suffix(input)
    gen = input.generators[g]
    avail(t) = gen.availability[t, b]
    p(t) = vars.gen_output[g, b, t]
    prev = get(get(input.generator_output_prev, g, Dict{Int,Float64}()), b, NaN)
    u0 = units == 0 ? 0.0 : last(units_before(input, g, b, units))
    u(t) = t == 0 ? u0 : vars.gen_status[g, b, t]
    lean = limits_as_bounds(model)
    for t in (isnan(prev) ? 2 : 1):input.temporal.hours,
        (rate, up) in ((gen.ramp_up[b], true), (gen.ramp_down[b], false))

        rate > 0 || continue
        R = min(1.0, rate * tres)
        lean && !ramp_can_limit(R, up, t == 1 ? prev : NaN, capacity, avail(max(t - 1, 1)),
                                avail(t)) && continue
        name = up ? "ramp_up" : "ramp_down"
        before = t == 1 ? prev : p(t - 1)
        change = up ? p(t) - before : before - p(t)
        limit = R * capacity
        if units > 0 && R < 1
            pmin = gen.min_power[b]
            S = max(pmin, R)
            v = vars.gen_startup[g, b, t]
            w = v - (u(t) - u(t - 1))
            limit = (capacity / units) *
                (R * (u(t) - v) + (up ? S * v - pmin * w : S * w - pmin * v))
        end
        if !up && R < 1
            lost = t == 1 ? max(0.0, prev - capacity * avail(1)) :
                capacity * availability_drop(avail, t)
            limit += lost
        end
        @constraint(model, change <= limit,
            base_name = t == 1 ? "$(name)_seam_g$(g)_b$(b)$(sfx)" :
                                 "$(name)_g$(g)_b$(b)_t$(t)$(sfx)")
    end
end

"""
    ramp_can_limit(R, up, prev, capacity, avail_before, avail) -> Bool

Whether a ramp row of share `R` of `capacity` can limit anything. With
`R < 1` it can. With `R = 1` the row is `change ≤ capacity` and the outputs
it relates lie between 0 and `capacity × availability`, so it cannot,
unless an availability is above 1 or, at the seam with the previous window
(`prev`: its last output, `NaN` away from the seam), the ramp down starts
above a `capacity` that is a number.
"""
function ramp_can_limit(R, up::Bool, prev, capacity, avail_before, avail)
    R < 1 && return true
    (avail > 1 || avail_before > 1) && return true
    isnan(prev) && return false
    up && return prev < 0
    c = constant_limit(capacity)
    return c === nothing || prev > c
end

"""
    units_available(N, avail) -> Int

Units of an `N`-unit plant that can be committed in a step with
availability `avail` (the share of the plant available): `ceil(N × avail)`,
so 1.2 units' worth lets two units run, sharing the 1.2 units of power.
"""
units_available(N::Int, avail::Real) = clamp(ceil(Int, N * avail - 1e-6), 0, N)

"""
    add_clustered_commitment!(model, vars, input, g, b, N, tres)

Start-up and minimum up/down time constraints of generator `g` at bus `b`
made of `N > 1` identical units (`gen_status` = units online, integer):

    startup[t] ≥ status[t] − status[t−1]
    up[t] + Σ_{τ=t−MU+1..t} startup[τ] ≤ status[t]                (MU ≥ 2)
    down[t] + Σ_{τ=t−MD+1..t} (startup[τ] − status[τ] + status[τ−1]) ≤ N − status[t]  (MD ≥ 2)

with MU / MD the minimum up / down times in steps, status[0] the units
online at the end of the previous window (at most `N`), τ ≥ 1 and `up` /
`down` those the windows before started or stopped less than MU / MD steps
ago ([`commitment_left`](@ref)). A unit started in
the last MU steps is still online; a unit shut down in the last MD steps
cannot be online again. `startup` only has a lower bound: a larger value
costs more and tightens both sums, so it equals the units started.
"""
function add_clustered_commitment!(model, vars, input, g::Int, b::Int, N::Int, tres)
    sfx = name_suffix(input)
    gen = input.generators[g]
    hours = input.temporal.hours
    min_up = ceil(Int, gen.min_up_time[b] / tres)
    min_down = ceil(Int, gen.min_down_time[b] / tres)
    u = t -> vars.gen_status[g, b, t]
    su = t -> vars.gen_startup[g, b, t]
    before = units_before(input, g, b, N)
    up_left, down_left = commitment_left(gen, b, N, before, min_up, min_down, hours)
    prev(t) = t > 1 ? u(t - 1) : last(before)

    for t in 1:hours
        @constraint(model, su(t) >= u(t) - prev(t),
            base_name = "startup_detect_g$(g)_b$(b)_t$(t)$(sfx)")
    end
    if min_up > 1
        for t in 1:hours
            started = AffExpr(up_left[t])
            for τ in max(1, t - min_up + 1):t
                add_to_expression!(started, su(τ))
            end
            @constraint(model, started <= u(t), base_name = "min_up_g$(g)_b$(b)_t$(t)$(sfx)")
        end
    end
    if min_down > 1
        for t in 1:hours
            stopped = AffExpr(down_left[t])
            for τ in max(1, t - min_down + 1):t
                add_to_expression!(stopped, su(τ))
                add_to_expression!(stopped, -1.0, u(τ))
                add_to_expression!(stopped, prev(τ))
            end
            @constraint(model, stopped <= N - u(t), base_name = "min_down_g$(g)_b$(b)_t$(t)$(sfx)")
        end
    end
end

"""
    online_capacity(model, vars, input, g, b, t, p_gb)

Power generator `g` at bus `b` can give in step `t` with the units it has
online (unit commitment), `p_gb` being its power in service:
`p_gb × availability × status` for a single unit; for `N > 1` units the
lesser of `p_gb / N × units online` and `p_gb × availability`, a variable
(made once per step and kept in `model.ext`) bounded by both. A unit that
is not committed (hydro, see [`is_committed`](@ref)) is always online:
`p_gb × availability`.
"""
function online_capacity(model, vars, input, g::Int, b::Int, t::Int, p_gb)
    gen = input.generators[g]
    cap_t = p_gb * gen.availability[t, b]
    is_committed(gen, b) || return cap_t
    N = units_of(gen, b)
    N == 1 && return cap_t * vars.gen_status[g, b, t]
    cache = get!(model.ext, :gen_online_capacity) do
        Dict{NTuple{3, Int}, VariableRef}()
    end
    return get!(cache, (g, b, t)) do
        c = @variable(model, lower_bound = 0, upper_bound = cap_t,
                      base_name = "gen_online_cap_g$(g)_b$(b)_t$(t)")
        @constraint(model, c <= (p_gb / N) * vars.gen_status[g, b, t],
                    base_name = "gen_online_cap_max_g$(g)_b$(b)_t$(t)")
        c
    end
end

"""
    in_lifetime(age, life) -> Bool

Whether an existing unit of that age is in service: from the year it enters
(age 0) until its `life_time`. The age of a unit that enters service later in
the horizon (`in_service_year`) is negative until then: it is not built yet
and has no capacity, as a PyPSA component before its `build_year`.
"""
in_lifetime(age::Real, life::Real)::Bool = 0 <= age < life

"""
    unit_age_in_year(unit, b, input) -> (age, life)

Age of an existing generator or battery at bus `b` in the dispatch's year
(`initial_age` + years since the base year; negative before it enters
service) and its `life_time` (Inf when the unit has none at that bus).
"""
function unit_age_in_year(unit, b::Int, input)
    base_age = length(unit.initial_age) >= b ? unit.initial_age[b] : 0.0
    age = base_age + max(0.0, Float64(input.year - input.base_year))
    life = length(unit.life_time) >= b ? unit.life_time[b] : Inf
    return age, life
end

"""
    generator_power_in_service(gen, b, input) -> Float64

Power (MW) of existing generator `gen` at bus `b` in the dispatch's year:
zero before the unit enters service and once it is past its `life_time`
(age = `initial_age` + years since the base year, `in_lifetime`; with or
without degradation, as in the master), and otherwise shrunk by `(1 − degradation_rate)^age`. After a master run the
dispatch receives the master's capacity (retirement and life extension
included) as `rated_power` with no degradation and no end of life, so it is
used as is.
"""
function generator_power_in_service(gen, b::Int, input)
    rated = gen.rated_power[b]
    rated > 0 || return rated
    age, life = unit_age_in_year(gen, b, input)
    in_lifetime(age, life) || return 0.0
    if length(gen.degradation_rate) >= b && gen.degradation_rate[b] > 0
        return rated * (1 - gen.degradation_rate[b])^age
    end
    return rated
end

"""
    fixed_om_annual_cost(vars, input) -> AffExpr

Fixed O&M (\$/year) of the capacity in service in the dispatch's year:
`fixed_cost` (\$/MW·year) × the generators' power in service
([`generator_power_in_service`](@ref)) and × the batteries' rated discharge
power while within their lifetime. Charged whether or not the units run; the objective prorates it
to the window.
"""
function fixed_om_annual_cost(vars, input)
    cost = AffExpr(0.0)
    for (g, gen) in enumerate(input.generators), b in vars.buses_of_gen[g]
        fc = gen.fixed_cost[b]
        fc > 0 || continue
        add_to_expression!(cost, fc * generator_power_in_service(gen, b, input))
    end
    for (bi, bat) in enumerate(input.batteries), b in vars.buses_of_bat[bi]
        fc = bat.fixed_cost[b]
        # Rated (not degraded) power; nothing outside its lifetime
        (fc > 0 && battery_power_limits(bat, b, input)[3] > 0) || continue
        add_to_expression!(cost, fc * bat.max_discharge_power[b])
    end
    return cost
end

"""
    battery_power_limits(bat, b, input) -> (capacity, max_charge, max_discharge)

Energy capacity (MWh) and charge / discharge power (MW) of battery `bat` at
bus `b` in the dispatch's year: zero before the battery enters service and
once it is past its `life_time` (age = `initial_age` + years since the base
year, `in_lifetime`; with or without degradation, as in the master), and
otherwise shrunk by
`(1 − degradation_rate)^age`. After a master run a battery the master keeps
past its lifetime arrives with the kept capacity and no end of life.
Energy with neither charge nor discharge power is no storage: the capacity
is zero there too, so the SOC floor, minimum cycling and end-of-window
conditions never ask an idle battery for anything.
"""
function battery_power_limits(bat, b::Int, input)
    capacity = bat.capacity[b]
    max_charge = bat.max_charge_power[b]
    max_discharge = bat.max_discharge_power[b]
    max_charge <= 0 && max_discharge <= 0 && return 0.0, 0.0, 0.0
    age, life = unit_age_in_year(bat, b, input)
    in_lifetime(age, life) || return 0.0, 0.0, 0.0
    if length(bat.degradation_rate) >= b && bat.degradation_rate[b] > 0
        f = (1 - bat.degradation_rate[b])^age
        return capacity * f, max_charge * f, max_discharge * f
    end
    return capacity, max_charge, max_discharge
end

"""
    battery_charge_ratio(bat, b) -> Float64

Charge power per MW of discharge power of battery `bat` at bus `b`:
`max_charge_power / max_discharge_power` (1.0 without discharge power).
Degradation and life extension scale both ratings alike
([`battery_power_limits`](@ref), the runner's life extension), so a master
that holds a battery's discharge power in service (degraded, life-extended)
holds `battery_charge_ratio` × that as its charge power.
"""
function battery_charge_ratio(bat, b::Int)::Float64
    dis = bat.max_discharge_power[b]
    dis > 0 || return 1.0
    return max(bat.max_charge_power[b], 0.0) / dis
end

"""
    add_shared_power_limit!(model, charge, discharge, charge_ratio, discharge_limit;
                            base_name) -> ConstraintRef

Charge and discharge of a storage unit pass through the same converter, so
at one step

    charge / charge_ratio + discharge <= discharge_limit

in MW of discharge power: what the converter spends charging it cannot spend
discharging. `charge_ratio` is the charge power per MW of discharge power
([`battery_charge_ratio`](@ref)); `discharge_limit` the discharge power
available at the step (a number, or an expression of a master's capacities).

This is the tightest linear form of "charge or discharge" (the convex hull
of the two modes) and GenX's limit for storage with symmetric charge and
discharge (`vP + vCHARGE <= eTotalCap`). It holds at any step length: a unit
that charges for part of the step and discharges for the rest meets it, and
so does a group of units of which some charge while others discharge. Both
flows in one step remain possible within it, and the model uses them where
the nodal price is negative (a surplus curtailed at a cost): the round-trip
losses then dispose of energy for less than the curtailment cost. Without
the row a unit did both at full power, which no converter does.

A battery keeps the limit of each flow beside this row, in the dispatch and
in a master day: a row with one variable and a number becomes a bound of
that variable in the solver's presolve, and without those bounds HiGHS's
dual simplex took several times longer on the mid-term schedule of a
136-bus system. Where the power is itself a variable (the battery
technologies a master builds) the row alone holds both limits.
"""
function add_shared_power_limit!(model, charge, discharge, charge_ratio::Real,
                                 discharge_limit; base_name::String)
    return @constraint(model, charge / charge_ratio + discharge <= discharge_limit,
                       base_name = base_name)
end

"""
    add_storage_ramp_constraints!(model, power, rated, prev, ramp_up, ramp_down,
                                  tres, hours, avail; name, suffix="")

Ramp limits of one power flow of a battery (its charge or its discharge) at
one bus: from one step to the next it may rise by at most
`storage_ramp_limit(ramp_up, tres, rated)` and fall by at most
`storage_ramp_limit(ramp_down, tres, rated)`, plus what its availability
`avail(t)` takes away ([`availability_drop`](@ref)). `power(t)` is the flow at
step `t`; `prev` its value at the previous window's last step (NaN: no limit at
t = 1); `rated` its rated power (a number, or an expression of the master's
capacities). The rows are `{name}_ramp_{up|down}_t{t}{suffix}`, and
`{name}_ramp_{up|down}_seam{suffix}` at t = 1.
"""
function add_storage_ramp_constraints!(model, power::Function, rated, prev::Float64,
                                       ramp_up::Real, ramp_down::Real, tres::Real,
                                       hours::Int, avail::Function;
                                       name::String, suffix::String = "")
    for (ramp, sgn, dir) in ((ramp_up, 1.0, "up"), (ramp_down, -1.0, "down"))
        coef = storage_ramp_limit(ramp, tres, 1.0)
        coef === nothing && continue
        if !isnan(prev)
            lost = dir == "down" ? max(0.0, prev - rated * avail(1)) : 0.0
            @constraint(model, sgn * (power(1) - prev) <= coef * rated + lost,
                        base_name = "$(name)_ramp_$(dir)_seam$(suffix)")
        end
        for t in 2:hours
            share = dir == "down" ? coef + availability_drop(avail, t) : coef
            @constraint(model, sgn * (power(t) - power(t-1)) <= share * rated,
                        base_name = "$(name)_ramp_$(dir)_t$(t)$(suffix)")
        end
    end
    return nothing
end

"""
    add_battery_constraints!(model, vars::PowerSystemVariables, input::PowerSystemInput)

Add battery storage constraints: SOC dynamics, charge/discharge limits
(× availability and scheduled outages) and the converter they share
([`add_shared_power_limit!`](@ref)), ramp limits. With
`capacity_override_power` (a master: the discharge power in service per
(battery, bus)) the charge power is that × [`battery_charge_ratio`](@ref).
"""
function add_battery_constraints!(model, vars::PowerSystemVariables, input;
    capacity_override_power::Union{Dict{Tuple{Int,Int}, Any}, Nothing} = nothing,
    capacity_override_energy::Union{Dict{Tuple{Int,Int}, Any}, Nothing} = nothing,
    initial_soc_overrides::Union{Nothing, Dict{Tuple{Int,Int}, Any}} = nothing,
    final_soc_targets::Union{Nothing, Dict{Tuple{Int,Int}, Any}} = nothing)
    sfx = name_suffix(input)
    n_bat = length(input.batteries)
    if n_bat == 0
        return  # No batteries to constrain
    end

    n_bus = input.network.num_buses
    hours = input.temporal.hours
    tres = input.temporal.resolution_hours > 0 ? input.temporal.resolution_hours : 1
    has_override = capacity_override_power !== nothing

    # Deterministic scheduled outages: [n_bat × hours] capacity mask (1.0 = none).
    # Lightweight NamedTuple inputs (master-problem representative days) omit the
    # field entirely — no outages there, so fall back to nothing.
    bat_outage = hasproperty(input, :outage_masks) ?
        get(input.outage_masks, "battery", nothing) : nothing

    for bi in 1:n_bat
        bat = input.batteries[bi]

        for b in vars.buses_of_bat[bi]
            # When capacity overrides provided (master problem), use precomputed capacity
            # and skip degradation, investment logic, spillage, min cycling.
            # The SOC stays between soc_min and soc_max of the energy in
            # service, as in the dispatch (max_DoD).
            # The override is the discharge power; the charge power goes with
            # it at the battery's own MaxChargePower / MaxDischargePower
            if has_override && haskey(capacity_override_power, (bi, b))
                effective_max_discharge = capacity_override_power[(bi, b)]
                charge_ratio = battery_charge_ratio(bat, b)
                effective_max_charge = effective_max_discharge * charge_ratio
                effective_capacity = capacity_override_energy[(bi, b)]

                η_charge = bat.charge_efficiency[b]
                η_discharge = bat.discharge_efficiency[b]
                # Guard against zero efficiency (e.g. virtual batteries with sparse config)
                if η_discharge <= 0.0
                    η_discharge = 1.0
                end
                if η_charge <= 0.0
                    η_charge = 1.0
                end

                soc_min_b = bat.soc_min[b]
                soc_max_b = max(b <= length(bat.soc_max) ? bat.soc_max[b] : 1.0, soc_min_b)
                # The level a reserve's energy counts from (battery_upward_reserve!)
                vars.bat_soc_floor[(bi, b)] = soc_min_b * effective_capacity
                # A period linked to the others starts at the level handed in.
                # The rest close on themselves (below) at the level that
                # suits each: soc_initial is the dispatch's
                if initial_soc_overrides !== nothing && haskey(initial_soc_overrides, (bi, b))
                    @constraint(model,
                        vars.bat_soc[bi, b, 1] == initial_soc_overrides[(bi, b)],
                        base_name = "bat_soc_initial_$(bi)_$(b)$(sfx)")
                end

                for t in 1:hours
                    avail = storage_availability(bat.availability, t, b)
                    limit_above!(model, vars.bat_charge[bi, b, t], effective_max_charge * avail,
                                 () -> "bat_charge_max_bi$(bi)_b$(b)_t$(t)$(sfx)")
                    limit_above!(model, vars.bat_discharge[bi, b, t], effective_max_discharge * avail,
                                 () -> "bat_discharge_max_bi$(bi)_b$(b)_t$(t)$(sfx)")
                    # One converter for both flows, as in the dispatch
                    # (BAT-6); each flow's own limit above stays
                    if charge_ratio > 0 && avail > 0
                        add_shared_power_limit!(model, vars.bat_charge[bi, b, t],
                            vars.bat_discharge[bi, b, t], charge_ratio,
                            effective_max_discharge * avail;
                            base_name = "bat_power_bi$(bi)_b$(b)_t$(t)$(sfx)")
                    end
                    limit_above!(model, vars.bat_soc[bi, b, t+1], soc_max_b * effective_capacity,
                                 () -> "bat_soc_max_bi$(bi)_b$(b)_t$(t)$(sfx)")
                    soc_min_b > 0 && limit_below!(model,
                        vars.bat_soc[bi, b, t+1], soc_min_b * effective_capacity,
                        () -> "bat_soc_min_bi$(bi)_b$(b)_t$(t)$(sfx)")

                    # SOC dynamics (simplified: no self-discharge, no spillage in master LP)
                    # bat_charge/bat_discharge are in MW; multiply by tres to get MWh per timestep
                    @constraint(model,
                        vars.bat_soc[bi, b, t+1] == vars.bat_soc[bi, b, t] +
                        η_charge * vars.bat_charge[bi, b, t] * tres -
                        vars.bat_discharge[bi, b, t] * tres / η_discharge,
                        base_name = "bat_soc_dyn_bi$(bi)_b$(b)_t$(t)$(sfx)")
                end
                # Ramp limits, as in the dispatch (each day starts fresh)
                add_storage_ramp_constraints!(model, t -> vars.bat_charge[bi, b, t],
                    effective_max_charge, NaN, bat.ramp_up[b], bat.ramp_down[b], tres, hours,
                    t -> storage_availability(bat.availability, t, b);
                    name = "bat_charge_bi$(bi)_b$(b)", suffix = sfx)
                add_storage_ramp_constraints!(model, t -> vars.bat_discharge[bi, b, t],
                    effective_max_discharge, NaN, bat.ramp_up[b], bat.ramp_down[b], tres, hours,
                    t -> storage_availability(bat.availability, t, b);
                    name = "bat_discharge_bi$(bi)_b$(b)", suffix = sfx)

                # Segment upper bounds for PWL discharge cost decomposition
                if haskey(vars.bat_seg_discharge, (bi, b))
                    segs = input.bat_cost_curves[bi][b]
                    seg_vars = vars.bat_seg_discharge[(bi, b)]
                    for k in 1:length(segs), t in 1:hours
                        limit_above!(model, seg_vars[k, t], segs[k].fraction * effective_max_discharge,
                                     () -> "bseg_cap_bi$(bi)_b$(b)_k$(k)_t$(t)$(sfx)")
                    end
                end

                # End of the period: TSAM linking target or cyclic
                if final_soc_targets !== nothing && haskey(final_soc_targets, (bi, b))
                    @constraint(model,
                        vars.bat_soc[bi, b, hours+1] == final_soc_targets[(bi, b)],
                        base_name = "bat_soc_link_$(bi)_$(b)$(sfx)")
                else
                    # The period ends at the level it starts with
                    @constraint(model,
                        vars.bat_soc[bi, b, hours+1] == vars.bat_soc[bi, b, 1],
                        base_name = "bat_soc_cyclic_$(bi)_$(b)$(sfx)")
                end
            else
                # === Standard operational dispatch path ===
                # Age-based degradation: age advances with simulation year
                capacity, max_charge, max_discharge = battery_power_limits(bat, b, input)

                η_charge = bat.charge_efficiency[b]
                η_discharge = bat.discharge_efficiency[b]
                # Guard against zero efficiency (e.g. virtual batteries with sparse config)
                if η_discharge <= 0.0
                    η_discharge = 1.0
                end
                if η_charge <= 0.0
                    η_charge = 1.0
                end
                self_discharge = bat.self_discharge[b]
                # The SOC limits of the energy in service (soc_max never below
                # soc_min), as in the master's path above
                soc_min_b = bat.soc_min[b]
                soc_max_b = max(b <= length(bat.soc_max) ? bat.soc_max[b] : 1.0, soc_min_b)
                # The initial SOC within them: soc_initial = 0 with soc_min > 0
                # (max_DoD < 1) would conflict with the floor and with the end
                # condition (soc[end] ≈ soc_init), one above soc_max with the
                # upper limit
                soc_init = clamp(bat.soc_initial[b], soc_min_b, soc_max_b) * capacity
                # Rolling horizon: start from the energy the previous window
                # left (MWh), kept within this window's SOC limits, so the
                # upper limit can always be met (with no charge the SOC only
                # falls). Carrying energy rather than a fraction keeps it
                # exact when the capacity is degraded.
                prev_soc = hasproperty(input, :battery_soc_prev) ?
                    get(get(input.battery_soc_prev, bi, Dict{Int,Float64}()), b, NaN) : NaN
                if !isnan(prev_soc)
                    soc_init = clamp(prev_soc, soc_min_b * capacity, soc_max_b * capacity)
                end

                @constraint(model,
                    vars.bat_soc[bi, b, 1] == soc_init,
                    base_name = "bat_soc_initial_$(bi)_$(b)$(sfx)"
                )

                # Scheduled outage × availability profile, per step
                omask = [(bat_outage === nothing ? 1.0 : bat_outage[bi, t]) *
                         storage_availability(bat.availability, t, b) for t in 1:hours]
                charge_limit = max_charge .* omask
                # SOC floor per step. Self-discharge drains the battery while
                # it cannot charge (an outage, no availability), so after
                # such steps the floor is what full charging can hold:
                # floor[t+1] = min(soc_min·cap, (1 − sd)·floor[t] + η·limit[t]·Δt).
                # A battery that can charge at least its self-discharge keeps
                # the plain soc_min·cap floor.
                soc_floor = Vector{Float64}(undef, hours + 1)
                soc_floor[1] = soc_min_b * capacity
                for t in 1:hours
                    soc_floor[t+1] = min(soc_min_b * capacity,
                        (1 - self_discharge) * soc_floor[t] + η_charge * charge_limit[t] * tres)
                end
                # The level a reserve's energy counts from (battery_upward_reserve!)
                vars.bat_soc_floor[(bi, b)] = soc_floor

                for t in 1:hours
                    limit_above!(model, vars.bat_charge[bi, b, t], charge_limit[t],
                                 () -> "bat_charge_max_bi$(bi)_b$(b)_t$(t)$(sfx)")
                    limit_above!(model, vars.bat_discharge[bi, b, t], max_discharge * omask[t],
                                 () -> "bat_discharge_max_bi$(bi)_b$(b)_t$(t)$(sfx)")
                    # One converter for both flows (BAT-6); each flow's
                    # own limit above stays (add_shared_power_limit!)
                    if max_charge > 0 && max_discharge > 0 && omask[t] > 0
                        add_shared_power_limit!(model, vars.bat_charge[bi, b, t],
                            vars.bat_discharge[bi, b, t], max_charge / max_discharge,
                            max_discharge * omask[t];
                            base_name = "bat_power_bi$(bi)_b$(b)_t$(t)$(sfx)")
                    end

                    # SOC limits (BAT-4): the upper one firm, as in the
                    # master, PyPSA and GenX
                    limit_below!(model, vars.bat_soc[bi, b, t+1], soc_floor[t+1],
                                 () -> "bat_soc_min_bi$(bi)_b$(b)_t$(t)$(sfx)")
                    limit_above!(model, vars.bat_soc[bi, b, t+1], soc_max_b * capacity,
                                 () -> "bat_soc_max_bi$(bi)_b$(b)_t$(t)$(sfx)")

                    # SOC dynamics
                    # bat_charge/bat_discharge are in MW; multiply by tres to get MWh per timestep
                    spillage_term = if vars.bat_spillage !== nothing && bat.spillage && vars.bat_spillage[bi, b, t] !== nothing
                        vars.bat_spillage[bi, b, t] * tres
                    else
                        0.0
                    end
                    @constraint(model,
                        vars.bat_soc[bi, b, t+1] == vars.bat_soc[bi, b, t] * (1 - self_discharge) +
                        η_charge * vars.bat_charge[bi, b, t] * tres -
                        vars.bat_discharge[bi, b, t] * tres / η_discharge -
                        spillage_term,
                        base_name = "bat_soc_dyn_bi$(bi)_b$(b)_t$(t)$(sfx)"
                    )

                    # Spillage power limit
                    if vars.bat_spillage !== nothing && bat.spillage && vars.bat_spillage[bi, b, t] !== nothing
                        limit_above!(model, vars.bat_spillage[bi, b, t], max_discharge,
                                     () -> "bat_spill_max_bi$(bi)_b$(b)_t$(t)$(sfx)")
                    end
                end

                # Ramp limits on charge and discharge; at t=1 from the
                # previous window's last step (rolling-horizon seam)
                prev_of(d) = hasproperty(input, d) ?
                    get(get(getproperty(input, d), bi, Dict{Int,Float64}()), b, NaN) : NaN
                add_storage_ramp_constraints!(model, t -> vars.bat_charge[bi, b, t],
                    max_charge, prev_of(:battery_charge_prev),
                    bat.ramp_up[b], bat.ramp_down[b], tres, hours, t -> omask[t];
                    name = "bat_charge_bi$(bi)_b$(b)", suffix = sfx)
                add_storage_ramp_constraints!(model, t -> vars.bat_discharge[bi, b, t],
                    max_discharge, prev_of(:battery_discharge_prev),
                    bat.ramp_up[b], bat.ramp_down[b], tres, hours, t -> omask[t];
                    name = "bat_discharge_bi$(bi)_b$(b)", suffix = sfx)

                # Segment upper bounds for PWL discharge cost decomposition
                if haskey(vars.bat_seg_discharge, (bi, b))
                    segs = input.bat_cost_curves[bi][b]
                    seg_vars = vars.bat_seg_discharge[(bi, b)]
                    for k in 1:length(segs), t in 1:hours
                        limit_above!(model, seg_vars[k, t], segs[k].fraction * max_discharge,
                                     () -> "bseg_cap_bi$(bi)_b$(b)_k$(k)_t$(t)$(sfx)")
                    end
                end

                # End-of-horizon SOC constraints.
                # When `cyclic_end_soc` is true (single full-year solve), force
                # SOC[end] ≈ SOC[start] for energy conservation.  In rolling
                # windows the runner sets it false and chains SOC across
                # windows via boundary_conditions; in that case we only enforce
                # soc_min/soc_max bounds, letting SOC drift freely.
                if input.cyclic_end_soc
                    initial_soc_energy = soc_init
                    soc_tol = input.soc_end_tolerance
                    # At most the SOC that charging at every step can reach
                    # (less than the start when self-discharge outruns the
                    # charge power, e.g. through a long outage)
                    reach = soc_init
                    for t in 1:hours
                        reach = min(soc_max_b * capacity,
                            (1 - self_discharge) * reach + η_charge * charge_limit[t] * tres)
                    end
                    @constraint(model,
                        vars.bat_soc[bi, b, hours+1] >=
                            min(initial_soc_energy * (1.0 - soc_tol), reach),
                        base_name = "bat_soc_end_lower_$(bi)_$(b)$(sfx)"
                    )
                    @constraint(model,
                        vars.bat_soc[bi, b, hours+1] <= initial_soc_energy * (1.0 + soc_tol),
                        base_name = "bat_soc_end_upper_$(bi)_$(b)$(sfx)"
                    )
                elseif hasproperty(input, :bat_soc_end_min)
                    # Soft end-of-year floor (last rolling window, or the single
                    # window of a year): the battery may not finish the year with
                    # less energy than it started with. The shortfall is priced
                    # below load shedding, so it is refilled from generation but
                    # never by shedding load, and a short last window that cannot
                    # refill stays feasible.
                    end_floor = if haskey(input.bat_soc_end_min, bi) && haskey(input.bat_soc_end_min[bi], b)
                        input.bat_soc_end_min[bi][b]
                    elseif input.bat_soc_end_min_cyclic
                        soc_init
                    else
                        0.0
                    end
                    if end_floor > 0
                        shortfall = @variable(model, lower_bound = 0.0,
                            base_name = "bat_soc_end_short_$(bi)_$(b)$(sfx)")
                        @constraint(model,
                            vars.bat_soc[bi, b, hours+1] + shortfall >=
                            end_floor * (1.0 - input.soc_end_tolerance),
                            base_name = "bat_soc_end_floor_$(bi)_$(b)$(sfx)")
                        penalty = input.bat_soc_end_penalty > 0 ? input.bat_soc_end_penalty :
                            0.1 * node_penalty(input, :loss_of_load, input.loss_of_load_penalty,
                                               input.network.bus_to_node[b]) / tres
                        JuMP.set_objective_coefficient(model, shortfall, penalty)
                        # In the breakdown with the other SOC penalties (an
                        # energy entry there, × step length at extraction)
                        add_to_expression!(model.ext[:cost_expressions][:soc_violation_cost],
                                           penalty / tres, shortfall)
                    end
                end

                # Minimum cycling: charge at least min_cycling_ratio × capacity
                # per min_cycling_period_days.
                # bat_charge is in MW; sum(bat_charge) gives MW-timesteps.
                # min_cycling expressed in MW-timesteps: ratio * capacity_MWh * (timesteps/24) / period
                # The tres factor cancels: energy = sum(bat_charge)*tres, days = timesteps*tres/24
                # It never makes a window infeasible: the requirement is at
                # most what the battery can charge in the window (none when it
                # cannot charge at all), and a shortfall (ramp limits, ...) is
                # priced at 10 % of VOLL per MWh, below load shedding.
                days = hours / 24.0
                min_cycling = min(
                    input.min_cycling_ratio * capacity * days / input.min_cycling_period_days,
                    sum(charge_limit))
                if min_cycling > 0 && capacity > 0
                    shortfall = @variable(model, lower_bound = 0.0,
                        base_name = "bat_min_cycling_short_$(bi)_$(b)$(sfx)")
                    @constraint(model,
                        sum(vars.bat_charge[bi, b, t] for t in 1:hours) + shortfall >= min_cycling,
                        base_name = "bat_min_cycling_$(bi)_$(b)$(sfx)"
                    )
                    JuMP.set_objective_coefficient(model, shortfall,
                        0.1 * tres * node_penalty(input, :loss_of_load, input.loss_of_load_penalty,
                                                  input.network.bus_to_node[b]))
                end
            end
        end
    end

end

"""
    curtailment_variables(model, generators, gens_at_bus, bus_to_node, n_node, hours, base)

The curtailment `[n, t]` of each node with a variable renewable unit at one
of its buses: the only nodes with anything to spill
(`add_curtailment_constraints!`). As PyPSA and GenX create a variable only
for the assets it applies to, the other nodes have none. A
`SparseAxisArray` named `base`; `node_hour_values` reads it as a node × hour
matrix.
"""
function curtailment_variables(model, generators, gens_at_bus, b2n, n_node::Int,
                               hours::Int, base::AbstractString)
    spills = falses(n_node)
    for (b, gs) in enumerate(gens_at_bus), g in gs
        is_variable_renewable(generators[g], b) && (spills[b2n[b]] = true)
    end
    return @variable(model, [n = 1:n_node, t = 1:hours; spills[n]],
                     lower_bound = 0, base_name = base)
end

"""
    static_reserve_variables(model, requirement, ratio, demand, n_node, hours, base)
        -> (held, loss)

The static reserve held `[n, t]` and its shortfall where a node has a static
reserve requirement: its own (`reserve_static_requirement[n] > 0`) or,
without one, `reserve_static_default_ratio` of its demand in the step
(`ratio > 0` and `demand[t, n] > 0`). Elsewhere both are zero
(`add_reserve_constraints!` holds `requirement × share` at a node), so they
are not created: a system that requires no static reserve has no variable
and no row of it. `SparseAxisArray`s named `base` and `base_loss`.
"""
function static_reserve_variables(model, requirement::AbstractDict, ratio::Real,
                                  demand::AbstractMatrix, n_node::Int, hours::Int,
                                  base::AbstractString)
    holds(n, t) = haskey(requirement, n) ? requirement[n] > 0 :
        (ratio > 0 && demand[t, n] > 0)
    return variables_where(holds, model, n_node, hours, base),
           variables_where(holds, model, n_node, hours, "$(base)_loss")
end

"""
    variables_where(holds, model, n_first, n_second, base) -> SparseAxisArray

A non-negative variable `base[i,j]` for each `(i, j)` of `1:n_first ×
1:n_second` with `holds(i, j)`. The columns come in the order of a dense
array (the first index fastest): where `holds` is true everywhere, the model
is the one that array gives.
"""
function variables_where(holds, model, n_first::Int, n_second::Int, base::AbstractString)
    made = Dict{Tuple{Int,Int}, VariableRef}()
    for j in 1:n_second, i in 1:n_first
        holds(i, j) || continue
        made[(i, j)] = @variable(model, lower_bound = 0, base_name = "$(base)[$(i),$(j)]")
    end
    return JuMP.Containers.@container(
        [i = 1:n_first, j = 1:n_second; haskey(made, (i, j))], made[(i, j)])
end

"""
    dynamic_reserve_variables(model, requirement, n_node, hours, base) -> (held, loss)

The dynamic reserve held `[n, t]` and its shortfall at the nodes with a
dynamic reserve requirement (`reserve_dynamic_requirement[n] > 0`): elsewhere
both are zero (`add_reserve_constraints!` holds `requirement × share` at a
node), so they are not created. `SparseAxisArray`s named `base` and
`base_loss`.
"""
function dynamic_reserve_variables(model, requirement::AbstractDict, n_node::Int,
                                   hours::Int, base::AbstractString)
    holds = [get(requirement, n, 0.0) > 0 for n in 1:n_node]
    held = @variable(model, [n = 1:n_node, t = 1:hours; holds[n]],
                     lower_bound = 0, base_name = base)
    loss = @variable(model, [n = 1:n_node, t = 1:hours; holds[n]],
                     lower_bound = 0, base_name = "$(base)_loss")
    return held, loss
end

"""
    node_hour_values(A, n_node, hours) -> Matrix{Float64}

Values of a node × hour container as a dense matrix: a `SparseAxisArray`
(`curtailment_variables`, `static_reserve_variables`,
`dynamic_reserve_variables`) has zeros where it has no variable.
"""
function node_hour_values(A, n_node::Int, hours::Int, val::F = value) where {F}
    A isa JuMP.Containers.SparseAxisArray || return val.(A)
    out = zeros(n_node, hours)
    for ((n, t), v) in A.data
        out[n, t] = val(v)
    end
    return out
end

"""
    node_hour_term(A, n, t)

The variable of a node × hour `SparseAxisArray` at `(n, t)`, or `0.0` where
it has none (a node that cannot curtail or requires no reserve), to add to
an expression.
"""
node_hour_term(A, n::Int, t::Int) = get(A.data, (n, t), 0.0)

"""
    reservoir_variables(model, generators, buses_of_gen, hours, base) -> (level, spillage, pump)

The water level, spillage and pump-back of the reservoirs, or three `nothing`
when no generator has a reservoir. A variable exists only where it can be
non-zero, as PyPSA creates a storage unit's spill only where it has inflow:
the level at each (generator, bus) with `reservoir_capacity > 0`, its
spillage where the generator may spill, its pumping where the bus has pump
capacity. They are indexed `[g, b, t]`; the level has `hours + 1` steps (the
start of each hour, and the end of the last). The names are `base` with
`_level`, `_spill` and `_pump`.
"""
function reservoir_variables(model, generators, buses_of_gen, hours::Int, base::AbstractString)
    n_gen = length(generators)
    has_reservoir(g, b) = generators[g].reservoir_capacity[b] > 0
    any(has_reservoir(g, b) for g in 1:n_gen for b in buses_of_gen[g]) ||
        return nothing, nothing, nothing
    level = @variable(model,
        [g = 1:n_gen, b = buses_of_gen[g], t = 1:(hours + 1); has_reservoir(g, b)],
        lower_bound = 0, base_name = "$(base)_level")
    spillage = @variable(model,
        [g = 1:n_gen, b = buses_of_gen[g], t = 1:hours;
         has_reservoir(g, b) && generators[g].reservoir_spillage_allowed],
        lower_bound = 0, base_name = "$(base)_spill")
    pump = @variable(model,
        [g = 1:n_gen, b = buses_of_gen[g], t = 1:hours;
         has_reservoir(g, b) && generators[g].reservoir_pump_capacity[b] > 0],
        lower_bound = 0, base_name = "$(base)_pump")
    return level, spillage, pump
end

"""
    add_reservoir_constraints!(model, vars::PowerSystemVariables, input::PowerSystemInput)

Add reservoir hydroelectric constraints: water level dynamics, spillage, pump-back.

For generators with `reservoir_capacity[n] > 0` (the only ones with reservoir
variables, `reservoir_variables`), tracks water level (MWh-equivalent) with:
- Inflows (exogenous water input)
- Turbine output (gen_output / turbine_efficiency drains water)
- Pump-back (refills reservoir, consumes electricity)
- Spillage (uncontrolled overflow)
- Evaporation (fractional loss per hour)

The flows are rates (MW-eq) and the level an energy (MWh-eq): each step moves
the level by the flows × the step's hours.

End level: pinned by the TSAM seasonal linking when the caller hands targets
in; at or above the year's mid-term schedule in a rolling window
(`input.reservoir_level_end_min`, soft: the shortfall is priced as the
batteries' year-end floor); a representative day of the master
(`close_day = true`) ends at the level it starts with, which the model
chooses; otherwise cyclic (within `soc_end_tolerance` of the start level).
"""
function add_reservoir_constraints!(model, vars::PowerSystemVariables, input;
    # TSAM seasonal hydro linking: when present, the reservoir starts a period
    # at the level handed in (initial_reservoir_overrides[(g,b)]) and ends it
    # exactly at the expression handed in (final_reservoir_targets[(g,b)]),
    # the period's start and end in the master's seasonal storage
    # (add_tsam_periods_validation!), instead of being cyclic within the period.
    initial_reservoir_overrides::Union{Nothing, Dict{Tuple{Int,Int}, Any}} = nothing,
    final_reservoir_targets::Union{Nothing, Dict{Tuple{Int,Int}, Any}} = nothing,
    # Total reservoir capacity (MWh) per (g, b) where the caller adds its own
    # builds (the master's reservoir investment).
    capacity_override::Union{Nothing, Dict{Tuple{Int,Int}, Any}} = nothing,
    # A representative day of the master or of Benders: it closes on itself
    # at the level that suits it (reservoir_initial_level is the dispatch's).
    close_day::Bool = false)
    sfx = name_suffix(input)
    if vars.reservoir_level === nothing
        return  # No reservoir generators
    end

    n_gen = length(input.generators)
    n_bus = input.network.num_buses
    hours = input.temporal.hours
    # Hours per step: the level is in MWh-eq, the flows in MW-eq
    tres = input.temporal.resolution_hours > 0 ? input.temporal.resolution_hours : 1

    # --- Hydraulic cascade topology ---------------------------------------
    # Resolve each reservoir's `cascade_downstream` name to a generator index
    # and record, per downstream reservoir, which upstream units feed it and
    # with what travel delay. The released water (turbined + spilled, summed
    # over the upstream's reservoir nodes) is injected into the downstream
    # reservoir's primary node. cascade_feeders[gd] = [(gu, delay), ...],
    # the delay in steps (`cascade_delay_hours` rounded to whole steps).
    name_to_gen = Dict{String, Int}()
    for g in 1:n_gen
        name_to_gen[input.generators[g].name] = g
    end
    primary_res_bus = Dict{Int, Int}()
    for g in 1:n_gen
        for b in vars.buses_of_gen[g]
            if input.generators[g].reservoir_capacity[b] > 0
                primary_res_bus[g] = b
                break
            end
        end
    end
    cascade_feeders = Dict{Int, Vector{Tuple{Int,Int}}}()
    for gu in 1:n_gen
        genu = input.generators[gu]
        isempty(genu.cascade_downstream) && continue
        gd = get(name_to_gen, genu.cascade_downstream, 0)
        gd == 0 && continue
        # Both ends must actually be reservoirs to form a water link.
        (haskey(primary_res_bus, gu) && haskey(primary_res_bus, gd)) || continue
        gd == gu && continue  # guard against a self-referential loop
        push!(get!(cascade_feeders, gd, Tuple{Int,Int}[]),
              (gu, max(0, round(Int, genu.cascade_delay_hours / tres))))
    end

    for g in 1:n_gen
        gen = input.generators[g]

        for b in vars.buses_of_gen[g]
            res_cap = gen.reservoir_capacity[b]
            res_cap > 0 || continue  # no reservoir here, and no reservoir variables

            # Reservoir parameters
            initial_level_frac = gen.reservoir_initial_level[b]
            min_level_frac = gen.reservoir_min_level[b]
            max_level_frac = gen.reservoir_max_level[b]
            η_turbine = gen.reservoir_turbine_efficiency[b]
            evap_rate = gen.reservoir_evaporation_rate[b]
            # Share of the level left after a step (the rate is per hour)
            keep_step = (1 - evap_rate)^tres
            pump_cap = gen.reservoir_pump_capacity[b]
            η_pump = gen.reservoir_pump_efficiency[b]
            min_release_b = b <= length(gen.reservoir_min_release) ?
                gen.reservoir_min_release[b] : 0.0
            head_min_factor_b = b <= length(gen.reservoir_head_min_factor) ?
                gen.reservoir_head_min_factor[b] : 1.0
            rated_b = gen.rated_power[b]

            # In-service reservoir capacity: the existing one, or the caller's
            # existing + built expression (master, Benders). The level bounds,
            # the initial level and the head fraction all use it. (The
            # dispatch receives the master's builds as existing capacity.)
            total_res_cap = capacity_override !== nothing && haskey(capacity_override, (g, b)) ?
                capacity_override[(g, b)] : res_cap
            # Usable storage span, the head fraction's denominator. With built
            # capacity as a decision the fraction (level - min·cap)/((max -
            # min)·cap) is not linear, so the span stays at the existing
            # capacity: exact without builds; for an enlarged reservoir it is
            # exact at the minimum level (fraction 0) and overstates the head
            # above it (the fraction passes 1 before the top, where `rated`
            # binds anyway).
            head_span = (max_level_frac - min_level_frac) * res_cap

            # Initial level. Precedence: TSAM seasonal start level >
            # free (a day closed on itself) > rolling-horizon seam value >
            # configured initial fraction.
            seasonal_init = initial_reservoir_overrides === nothing ? nothing :
                get(initial_reservoir_overrides, (g, b), nothing)
            prev_level = get(get(input.reservoir_level_prev, g, Dict{Int,Float64}()), b, NaN)
            initial_level_energy = isnan(prev_level) ? initial_level_frac * total_res_cap : prev_level
            if seasonal_init !== nothing
                @constraint(model,
                    vars.reservoir_level[g, b, 1] == seasonal_init,
                    base_name = "res_initial_g$(g)_b$(b)$(sfx)")
            elseif !close_day
                @constraint(model,
                    vars.reservoir_level[g, b, 1] == initial_level_energy,
                    base_name = "res_initial_g$(g)_b$(b)$(sfx)")
            end

            for t in 1:hours
                # Level bounds
                limit_below!(model, vars.reservoir_level[g, b, t+1], min_level_frac * total_res_cap,
                             () -> "res_min_level_g$(g)_b$(b)_t$(t)$(sfx)")
                limit_above!(model, vars.reservoir_level[g, b, t+1], max_level_frac * total_res_cap,
                             () -> "res_max_level_g$(g)_b$(b)_t$(t)$(sfx)")

                # Inflow (MW-eq for this hour)
                inflow_t = t <= size(gen.reservoir_inflow, 1) ? gen.reservoir_inflow[t, b] : 0.0

                # Pump term (a pump variable only where there is pump capacity)
                pump_term = if pump_cap > 0
                    limit_above!(model, vars.reservoir_pump[g, b, t], pump_cap,
                                 () -> "res_pump_limit_g$(g)_b$(b)_t$(t)$(sfx)")
                    vars.reservoir_pump[g, b, t] * η_pump
                else
                    AffExpr(0.0)
                end

                # Spillage term (a spillage variable only where spilling is allowed)
                spillage_term = gen.reservoir_spillage_allowed ?
                    vars.reservoir_spillage[g, b, t] : AffExpr(0.0)

                # Cascade inflow: water released by upstream reservoirs that
                # feed this one arrives (turbined + spilled) after their travel
                # delay. Only injected at the downstream reservoir's primary
                # node. Releases scheduled before the period start (t-delay < 1)
                # are outside this window and not carried in (a small edge
                # approximation; inter-period in-transit water is not tracked).
                cascade_in = AffExpr(0.0)
                if get(primary_res_bus, g, 0) == b && haskey(cascade_feeders, g)
                    for (gu, delay) in cascade_feeders[g]
                        τ = t - delay
                        τ >= 1 || continue
                        genu = input.generators[gu]
                        for bu in vars.buses_of_gen[gu]
                            genu.reservoir_capacity[bu] > 0 || continue
                            η_u = genu.reservoir_turbine_efficiency[bu]
                            add_to_expression!(cascade_in,
                                vars.gen_output[gu, bu, τ] / η_u)
                            genu.reservoir_spillage_allowed &&
                                add_to_expression!(cascade_in,
                                    vars.reservoir_spillage[gu, bu, τ])
                        end
                    end
                end

                # Water level dynamics over a step of tres hours (level in
                # MWh-eq, flows in MW-eq):
                # level[t+1] = level[t] * (1 - evap)^tres
                #     + tres * (inflow + cascade - output/η_turbine + pump*η_pump - spillage)
                @constraint(model,
                    vars.reservoir_level[g, b, t+1] ==
                    vars.reservoir_level[g, b, t] * keep_step +
                    tres * (inflow_t +
                            cascade_in -
                            vars.gen_output[g, b, t] / η_turbine +
                            pump_term -
                            spillage_term),
                    base_name = "res_dynamics_g$(g)_b$(b)_t$(t)$(sfx)")

                # Minimum environmental / ecological release: the water leaving
                # the reservoir (turbined + spilled) must meet the mandatory
                # downstream flow. Met by generating and/or spilling.
                if min_release_b > 0
                    @constraint(model,
                        vars.gen_output[g, b, t] / η_turbine + spillage_term >=
                        min_release_b,
                        base_name = "res_min_release_g$(g)_b$(b)_t$(t)$(sfx)")
                end

                # Head dependence: a low reservoir means low head means reduced
                # peak turbine power. The available power scales linearly with
                # the fill level, from head_min_factor*rated at the minimum
                # level up to rated at the maximum. Evaluated at the start-of-
                # step level — linear in level, so the model stays an LP.
                #   gen <= rated*(hmf + (1-hmf)*(level - min*cap)/span)
                if head_min_factor_b < 1.0 && rated_b > 0 && head_span > 0
                    @constraint(model,
                        vars.gen_output[g, b, t] <=
                        rated_b * head_min_factor_b +
                        rated_b * (1.0 - head_min_factor_b) *
                        (vars.reservoir_level[g, b, t] - min_level_frac * total_res_cap) /
                        head_span,
                        base_name = "res_head_limit_g$(g)_b$(b)_t$(t)$(sfx)")
                end
            end

            # End level. With TSAM seasonal linking the period end is pinned to
            # the target handed in (start + the period's change: water carries over).
            # A rolling window ends at or above the level the year's mid-term
            # schedule has at that hour (Dispa-SET's mid-term scheduling): a
            # soft minimum, its shortfall priced as the batteries' year-end
            # floor, below load shedding. Otherwise the reservoir is cyclic
            # within the period (end ≈ start).
            seasonal_final = final_reservoir_targets === nothing ? nothing :
                get(final_reservoir_targets, (g, b), nothing)
            # (the master's and Benders' day inputs are NamedTuples without
            # the field: no schedule there)
            scheduled = hasproperty(input, :reservoir_level_end_min) ?
                input.reservoir_level_end_min : nothing
            if seasonal_final !== nothing
                @constraint(model,
                    vars.reservoir_level[g, b, hours+1] == seasonal_final,
                    base_name = "res_end_seasonal_g$(g)_b$(b)$(sfx)")
            elseif close_day
                @constraint(model,
                    vars.reservoir_level[g, b, hours+1] == vars.reservoir_level[g, b, 1],
                    base_name = "res_cyclic_g$(g)_b$(b)$(sfx)")
            elseif scheduled !== nothing
                # Never above what the reservoir holds
                target = min(get(get(scheduled, g, Dict{Int,Float64}()), b, 0.0),
                             max_level_frac * res_cap)
                if target > 0
                    shortfall = @variable(model, lower_bound = 0.0,
                        base_name = "res_end_short_g$(g)_b$(b)$(sfx)")
                    @constraint(model,
                        vars.reservoir_level[g, b, hours+1] + shortfall >= target,
                        base_name = "res_end_target_g$(g)_b$(b)$(sfx)")
                    penalty = input.bat_soc_end_penalty > 0 ? input.bat_soc_end_penalty :
                        0.1 * node_penalty(input, :loss_of_load, input.loss_of_load_penalty,
                                           input.network.bus_to_node[b]) / tres
                    JuMP.set_objective_coefficient(model, shortfall, penalty)
                    # In the breakdown with the other end-level penalties (an
                    # energy entry there, × step length at extraction)
                    add_to_expression!(model.ext[:cost_expressions][:soc_violation_cost],
                                       penalty / tres, shortfall)
                end
            else
                soc_tol = input.soc_end_tolerance
                @constraint(model,
                    vars.reservoir_level[g, b, hours+1] >= initial_level_energy * (1.0 - soc_tol),
                    base_name = "res_end_lower_g$(g)_b$(b)$(sfx)")
                @constraint(model,
                    vars.reservoir_level[g, b, hours+1] <= initial_level_energy * (1.0 + soc_tol),
                    base_name = "res_end_upper_g$(g)_b$(b)$(sfx)")
            end
        end
    end
end

"""
    add_reserve_constraints!(model, vars::PowerSystemVariables, input::PowerSystemInput)

Add the static (spinning) and dynamic (frequency response) reserve
requirements, one per system (`reserve_node_groups`). Each node keeps its own
requirement (`reserve_static_requirement[n]`, or
`reserve_static_default_ratio` × its demand; `reserve_dynamic_requirement[n]`)
and its own held/shortfall variables, but the system's requirements are held
in the pooled headroom of every reservable generator and battery of the
system, wherever it sits:

    Σ_{n∈S} (reserve_static[n,t] + reserve_dynamic[n,t]) ≤ Σ_{n∈S} headroom[n,t]
    Σ_{n∈S} reserve_dynamic[n,t] ≤ Σ_{n∈S} dynamic_capability[n,t]

Reserve is headroom: static and dynamic reserve share it (a MW of headroom
counts once). In unit commitment only committed generators hold headroom. A
battery holds the charge it can cut and the discharge it can add within its
power and its stored energy for `reserve_duration` hours
(`battery_upward_reserve!`). Dynamic reserve is further limited to
`dynamic_reserve_contribution` of the rated power that can respond.

Each node's held reserve is the same share of its requirement across the
system (`reserve_static[n,t] = σ[S,t] × requirement[n,t]`, likewise for the
dynamic reserve), so a system shortfall is reported at every node in
proportion to its requirement rather than at an arbitrary node.

A reserve exists only where it is required: a node without a static
requirement in a step (no requirement of its own, and a zero default ratio
or no demand) has no static reserve variable or row there, as a node
without a dynamic requirement has no dynamic reserve. A system that requires
neither in a step has no share and no headroom row for it.

In the master (`capacity_override`), a generator's headroom is its capacity
in service × availability − output, as in the dispatch. `extra_headroom(b, t)`
adds the headroom and dynamic capability of further units at bus `b`
(the master's candidate technologies, see `master_unit_reserve_terms`) as a
tuple `(headroom, dynamic)` of expressions, or `nothing`.

Returns `Dict((k, t) => (headroom constraint, dynamic constraint or nothing))`
over system `k` of `reserve_node_groups(input)` and step `t`, for the systems
and steps that require a reserve.
"""
function add_reserve_constraints!(model, vars::PowerSystemVariables, input;
    capacity_override::Union{Dict{Tuple{Int,Int}, Any}, Nothing} = nothing,
    battery_capacity_override::Union{Dict{Tuple{Int,Int}, Any}, Nothing} = nothing,
    demand_scale::Float64 = 1.0,
    extra_headroom::Union{Function, Nothing} = nothing)
    sfx = name_suffix(input)
    n_bus = input.network.num_buses
    n_node = input.network.num_nodes
    b2n = input.network.bus_to_node
    hours = input.temporal.hours

    # Build node-to-buses mapping
    node_buses = [Int[] for _ in 1:n_node]
    for b in 1:n_bus
        push!(node_buses[b2n[b]], b)
    end

    # Reservable batteries and their discharge power (see battery_reserve_power)
    n_bat = length(input.batteries)
    bats_at_bus = [Int[] for _ in 1:n_bus]
    for bi in 1:n_bat
        input.batteries[bi].reservable || continue
        for b in vars.buses_of_bat[bi]
            push!(bats_at_bus[b], bi)
        end
    end
    bat_power = battery_reserve_power(vars, input, battery_capacity_override)

    # Spinning reserve: in unit commitment an offline unit holds no headroom.
    spinning = capacity_override === nothing && vars.gen_status !== nothing &&
        vars.gen_startup !== nothing

    # Dispatchable units hold reserve (a variable renewable, never)
    reservable(gen, b) = gen.reservable && !is_variable_renewable(gen, b)
    req_dynamic = [get(input.reserve_dynamic_requirement, ni, 0.0) for ni in 1:n_node]
    groups = reserve_node_groups(input)

    req_static = zeros(n_node)
    refs = Dict{Tuple{Int,Int}, Tuple{Any, Any}}()
    for t in 1:hours
        # Per-node requirements: what the node needs held, and its shortfall
        for ni in 1:n_node
            node_demand = input.demand[t, ni] * demand_scale
            req_static[ni] = haskey(input.reserve_static_requirement, ni) ?
                input.reserve_static_requirement[ni] : input.reserve_static_default_ratio * max(node_demand, 0.0)

            # Static reserve exists only where the node requires it
            # (`static_reserve_variables`): elsewhere it is zero
            if haskey(vars.reserve_static.data, (ni, t))
                @constraint(model,
                    vars.reserve_static[ni, t] + vars.reserve_static_loss[ni, t] >= req_static[ni],
                    base_name = "reserve_static_$(ni)_$(t)$(sfx)"
                )
            elseif req_static[ni] > 0
                error("Static reserve is required at node $(ni), step $(t), where the " *
                      "model has no variable for it (`static_reserve_variables`).")
            end
            if req_dynamic[ni] > 0
                @constraint(model,
                    vars.reserve_dynamic[ni, t] + vars.reserve_dynamic_loss[ni, t] >= req_dynamic[ni],
                    base_name = "reserve_dynamic_req_$(ni)_$(t)$(sfx)")
            end
        end

        # Per-system: the share of the requirement held, and the pooled headroom
        for (k, nodes) in enumerate(groups)
            static_nodes = [ni for ni in nodes if haskey(vars.reserve_static.data, (ni, t))]
            has_dynamic = any(req_dynamic[ni] > 0 for ni in nodes)
            # A system that requires no reserve in the step holds none: the
            # headroom row would only say that its units stay within their
            # capacity, which their own rows already do
            isempty(static_nodes) && !has_dynamic && continue

            if !isempty(static_nodes)
                share = @variable(model, lower_bound = 0, upper_bound = 1,
                                  base_name = "reserve_static_share_s$(k)_t$(t)$(sfx)")
                for ni in static_nodes
                    @constraint(model, vars.reserve_static[ni, t] == req_static[ni] * share,
                        base_name = "reserve_static_held_$(ni)_$(t)$(sfx)")
                end
            end
            # Dynamic reserve exists only at the nodes that require it
            # (`dynamic_reserve_variables`): elsewhere it is zero
            if has_dynamic
                share_dynamic = @variable(model, lower_bound = 0, upper_bound = 1,
                                          base_name = "reserve_dynamic_share_s$(k)_t$(t)$(sfx)")
                for ni in nodes
                    req_dynamic[ni] > 0 || continue
                    @constraint(model, vars.reserve_dynamic[ni, t] == req_dynamic[ni] * share_dynamic,
                        base_name = "reserve_dynamic_held_$(ni)_$(t)$(sfx)")
                end
            end

            # Free headroom of reservable dispatchable generators and batteries
            available_reserve = AffExpr(0.0)
            backed = Tuple{BackedReserve, Float64}[]
            held = AffExpr(0.0)
            for ni in nodes
                add_to_expression!(held, node_hour_term(vars.reserve_static, ni, t))
                add_to_expression!(held, node_hour_term(vars.reserve_dynamic, ni, t))
                for b in node_buses[ni]
                    for g in vars.gens_at_bus[b]
                        gen = input.generators[g]
                        reservable(gen, b) || continue
                        if capacity_override !== nothing && haskey(capacity_override, (g, b))
                            add_to_expression!(available_reserve, capacity_override[(g, b)],
                                               gen.availability[t, b])
                            add_to_expression!(available_reserve, -1.0, vars.gen_output[g, b, t])
                        elseif (p_gb = generator_power_in_service(gen, b, input)) > 0
                            cap_t = p_gb * gen.availability[t, b]
                            if spinning
                                add_to_expression!(available_reserve,
                                    online_capacity(model, vars, input, g, b, t, p_gb))
                            else
                                add_to_expression!(available_reserve, cap_t)
                            end
                            add_to_expression!(available_reserve, -1.0, vars.gen_output[g, b, t])
                        end
                    end
                    # Battery contribution: the charge that can be cut and the
                    # discharge it can add, within its power and its stored
                    # energy (battery_upward_reserve!)
                    for bi in bats_at_bus[b]
                        p = bat_power(bi, b, t)
                        p === nothing && continue
                        battery_upward_reserve!(available_reserve, backed, model, vars, input, bi, b, t, p)
                    end
                    if extra_headroom !== nothing
                        extra = extra_headroom(b, t)
                        extra === nothing || add_to_expression!(available_reserve, extra[1])
                    end
                end
            end

            # Static and dynamic reserve are held in the same free headroom
            c_headroom = @constraint(model, held <= available_reserve,
                base_name = "reserve_headroom_s$(k)_t$(t)$(sfx)")
            wait_for_energy!(model, c_headroom, -1.0, backed)
            refs[(k, t)] = (c_headroom, nothing)

            # Dynamic reserve: limited to the share of rated power that can respond
            has_dynamic || continue
            available_dynamic = AffExpr(0.0)
            held_dynamic = AffExpr(0.0)
            for ni in nodes
                add_to_expression!(held_dynamic, node_hour_term(vars.reserve_dynamic, ni, t))
                for b in node_buses[ni]
                    for g in vars.gens_at_bus[b]
                        gen = input.generators[g]
                        reservable(gen, b) || continue
                        if capacity_override !== nothing && haskey(capacity_override, (g, b))
                            add_to_expression!(available_dynamic,
                                capacity_override[(g, b)], input.dynamic_reserve_contribution)
                        elseif (p_gb = generator_power_in_service(gen, b, input)) > 0
                            if spinning && is_committed(gen, b)
                                # each online unit responds with its share
                                add_to_expression!(available_dynamic,
                                    input.dynamic_reserve_contribution * p_gb / units_of(gen, b),
                                    vars.gen_status[g, b, t])
                            else
                                add_to_expression!(available_dynamic, input.dynamic_reserve_contribution, p_gb)
                            end
                        end
                    end
                    # Batteries contribute their discharge power to dynamic reserve
                    for bi in bats_at_bus[b]
                        p = bat_power(bi, b, t)
                        p === nothing && continue
                        add_to_expression!(available_dynamic,
                            input.dynamic_reserve_contribution, p)
                    end
                    if extra_headroom !== nothing
                        extra = extra_headroom(b, t)
                        extra === nothing || add_to_expression!(available_dynamic, extra[2])
                    end
                end
            end
            c_dynamic = @constraint(model, held_dynamic <= available_dynamic,
                base_name = "reserve_dynamic_avail_s$(k)_t$(t)$(sfx)")
            refs[(k, t)] = (c_headroom, c_dynamic)
        end
    end
    return refs
end

"""
    reserve_node_groups(input) -> Vector{Vector{Int}}

The nodes of each system, over which `add_reserve_constraints!` pools the
reserve headroom: `input.reserve_node_groups` when the input sets it,
otherwise the systems of `input.co2_budget_groups` (one per original system
in a merged multi-system run; see `system_node_groups`), otherwise one group
with every node.
"""
function reserve_node_groups(input)
    hasproperty(input, :reserve_node_groups) && return input.reserve_node_groups
    n_node = input.network.num_nodes
    hasproperty(input, :co2_budget_groups) || return [collect(1:n_node)]
    return system_node_groups(input.co2_budget_groups, n_node)
end

"""
    system_node_groups(groups, n_node) -> Vector{Vector{Int}}

The node sets of the per-system `groups` (`CO2BudgetGroup`s: a merged run has
one per original system, its contiguous nodes plus its zone nodes). Nodes no
group lists form one extra group; with no groups every node is one system.
"""
function system_node_groups(groups::AbstractVector, n_node::Integer)
    isempty(groups) && return [collect(1:n_node)]
    seen = falses(n_node)
    out = Vector{Int}[]
    for grp in groups
        nodes = [n for n in grp.nodes if 1 <= n <= n_node && !seen[n]]
        seen[nodes] .= true
        isempty(nodes) || push!(out, nodes)
    end
    rest = findall(!, seen)
    isempty(rest) || push!(out, rest)
    return out
end

"""
    reserve_duration_at(input, node) -> Float64

Hours for which the reserve a battery holds at `node` must have stored energy
behind it (`reserve_duration`): 1 for a node the input gives no value, or
when the input has none; 0 asks for no energy.
"""
function reserve_duration_at(input, node::Int)::Float64
    hasproperty(input, :reserve_duration) || return 1.0
    return max(0.0, Float64(get(input.reserve_duration, node, 1.0)))
end

"""
    battery_reserve_energy(τ, Δt, η_c, η_d) -> (per MW of discharge added, per MW of charge cut)

The stored energy (MWh) a battery needs behind each MW of upward reserve it
holds for `τ` hours in a step of `Δt` hours: `τ / η_d` for the discharge it
adds; for the charge it cuts, the charge that does not arrive during the
step, `η_c · min(τ, Δt)`, plus, for the hours past the step, the discharge
that replaces it, `max(τ − Δt, 0) / η_d`.
"""
battery_reserve_energy(τ::Real, Δt::Real, η_c::Real, η_d::Real) =
    (τ / η_d, η_c * min(τ, Δt) + max(τ - Δt, 0.0) / η_d)

"""
    battery_upward_reserve!(out, backed, model, vars, input, bi, b, t, p)

Add to the reserve row `out` the upward reserve battery `bi` at bus `b` can
hold at step `t`, with `p` its discharge power then (`battery_reserve_power`):
the charge it can cut, `c`, plus the discharge it can add, `r`,

    c[t] + r[t]
    c[t] ≤ charge[t]
    r[t] + discharge[t] ≤ p
    r[t] · τ / η_d + c[t] · (η_c · min(τ, Δt) + max(τ − Δt, 0) / η_d) ≤ soc[t+1] − floor[t+1]

with `τ` the hours the reserve must be sustained at the battery's node
(`reserve_duration_at`), `η_c` and `η_d` the charge and discharge
efficiencies, `Δt` the step and `soc[t+1]` the state of charge the step's
schedule ends at, above its lowest allowed level `floor` (`vars.bat_soc_floor`,
written by `add_battery_constraints!`). The energy row is what the reserve
takes from that level when it is called for `τ` hours: the discharge added,
the charge that no longer arrives during the step and, past the step, where
no charge is known to be cut, the discharge that replaces it
(`battery_reserve_energy`). So with `τ ≤ Δt` a battery that only charges
holds the whole charge it can cut whatever it stores, one that discharges
holds what its level after the step's discharge sustains, and charging and
discharging in the same step adds no reserve. With `τ = 0` the reserve is
power alone, `p − discharge[t] + charge[t]`, and no variable is created.

`r[t]` and `c[t]` (`bat_reserve[bi,b,t]`, `bat_reserve_cut[bi,b,t]`) and their
rows (`bat_reserve_power_…`, `bat_reserve_cut_…`, `bat_reserve_energy_…`) are
the battery's `BackedReserve`, one per step in `vars.bat_reserve`: the
operating reserve and the generation N-1 of a step read the same variables.
In a model that writes them on demand (`battery_reserve.jl`) the row counts
the battery's power alone until a solution lacks the energy, and the battery
joins the row's `backed` units (`wait_for_energy!`).
"""
function battery_upward_reserve!(out::AffExpr, backed, model, vars::PowerSystemVariables, input,
                                 bi::Int, b::Int, t::Int, p)
    tau = reserve_duration_at(input, input.network.bus_to_node[b])
    if tau <= 0
        add_to_expression!(out, p)
        add_to_expression!(out, -1.0, vars.bat_discharge[bi, b, t])
        add_to_expression!(out, 1.0, vars.bat_charge[bi, b, t])
        return
    end
    unit = get!(vars.bat_reserve, (bi, b, t)) do
        haskey(vars.bat_soc_floor, (bi, b)) ||
            error("Battery $(bi) at bus $(b) holds reserve, but its lowest state of charge " *
                  "is not known: `add_battery_constraints!` must run before the reserve rules.")
        floor = vars.bat_soc_floor[(bi, b)]
        floor_end = floor isa AbstractVector ? floor[t + 1] : floor
        sfx = name_suffix(input)
        bat = input.batteries[bi]
        η_d = bat.discharge_efficiency[b] > 0 ? bat.discharge_efficiency[b] : 1.0
        η_c = bat.charge_efficiency[b] > 0 ? bat.charge_efficiency[b] : 1.0
        tres = input.temporal.resolution_hours > 0 ? input.temporal.resolution_hours : 1
        tag = "bi$(bi)_b$(b)_t$(t)$(sfx)"
        e_r, e_c = battery_reserve_energy(tau, tres, η_c, η_d)
        BackedReserve(p isa Real ? Float64(p) : 1.0 * p, 1.0 * vars.bat_discharge[bi, b, t],
            1.0 * vars.bat_charge[bi, b, t], vars.bat_soc[bi, b, t+1] - floor_end, e_r, e_c,
            ("bat_reserve[$(bi),$(b),$(t)]$(sfx)", "bat_reserve_cut[$(bi),$(b),$(t)]$(sfx)",
             "bat_reserve_power_$(tag)", "bat_reserve_cut_$(tag)", "bat_reserve_energy_$(tag)"), nothing)
    end
    add_battery_reserve!(out, model, backed, unit)
    return
end

"""
    battery_reserve_power(vars, input, capacity_override=nothing) -> Function

`(bi, b, t) -> discharge power` that battery `bi` at bus `b` can offer as
headroom at step `t` (`nothing` when it has none): its discharge power
(`battery_power_limits`, or `capacity_override[(bi, b)]` in the master) ×
its availability × its scheduled-outage factor.
"""
function battery_reserve_power(vars, input,
                               capacity_override::Union{Dict{Tuple{Int,Int}, Any}, Nothing} = nothing)
    outage = hasproperty(input, :outage_masks) ?
        get(input.outage_masks, "battery", nothing) : nothing
    base = Dict{Tuple{Int,Int}, Any}()
    for (bi, bat) in enumerate(input.batteries), b in vars.buses_of_bat[bi]
        if capacity_override !== nothing && haskey(capacity_override, (bi, b))
            base[(bi, b)] = capacity_override[(bi, b)]
        else
            p = battery_power_limits(bat, b, input)[3]
            p > 0 && (base[(bi, b)] = p)
        end
    end
    return (bi, b, t) -> begin
        p = get(base, (bi, b), nothing)
        p === nothing && return nothing
        f = storage_availability(input.batteries[bi].availability, t, b) *
            (outage === nothing ? 1.0 : outage[bi, t])
        return p * f
    end
end

"""
    add_inertia_constraints!(model, vars::PowerSystemVariables, input::PowerSystemInput)

Add system inertia constraints to ensure frequency stability.

Matches legacy PowerSystem.py inertia constraint:
  conventional_inertia + storage_inertia + loss_of_inertia >= INERTIA_LIMIT

Inertia is provided by:
- Conventional (non-renewable) generators: rated_power * inertia constant * gen_status
- Storage systems (batteries): (charge + discharge power) * inertia constant
"""
function add_inertia_constraints!(model, vars::PowerSystemVariables, input)
    sfx = name_suffix(input)
    # Skip if no inertia constraint
    if vars.loss_of_inertia === nothing
        return
    end

    n_gen = length(input.generators)
    n_bat = length(input.batteries)
    n_bus = input.network.num_buses
    hours = input.temporal.hours

    for t in 1:hours
        inertia_limit = if !isempty(input.inertia_limit_hourly) && t <= length(input.inertia_limit_hourly)
            input.inertia_limit_hourly[t]
        else
            input.inertia_limit
        end

        if inertia_limit <= 0
            continue
        end

        conv_inertia = AffExpr(0.0)
        for g in 1:n_gen
            gen = input.generators[g]
            for b in vars.buses_of_gen[g]
                inertia_const = gen.inertia[b]
                if inertia_const > 0
                    add_to_expression!(conv_inertia, vars.gen_output[g, b, t] * inertia_const)
                end
            end
        end

        storage_inertia = AffExpr(0.0)
        for bi in 1:n_bat
            bat = input.batteries[bi]
            for b in vars.buses_of_bat[bi]
                bat_inertia_const = bat.inertia[b]
                add_to_expression!(storage_inertia,
                    (vars.bat_charge[bi, b, t] + vars.bat_discharge[bi, b, t]) * bat_inertia_const)
            end
        end

        # Inertia constraint: conv_inertia + storage_inertia + loss_of_inertia >= inertia_limit
        @constraint(model,
            conv_inertia + storage_inertia + vars.loss_of_inertia[t] >= inertia_limit,
            base_name = "inertia_$(t)$(sfx)"
        )
    end
end

const DEFAULT_RE_SHORTFALL_PENALTY = 100.0   # $/MWh

"""
    re_shortfall_penalty(penalty) -> Float64

Price of a MWh of renewable energy missing from an RE target: the configured
penalty (`penalties.fre_penetration_loss`), or `DEFAULT_RE_SHORTFALL_PENALTY`
when it is not positive. One rule for the dispatch and the master.
"""
re_shortfall_penalty(penalty::Real) =
    penalty > 0 ? Float64(penalty) : DEFAULT_RE_SHORTFALL_PENALTY

"""
    add_renewable_constraint!(model, vars::PowerSystemVariables, input::PowerSystemInput)

Add the renewable energy penetration target over the window, one row per
system with a target (`re_target_groups`: one system, or each system of a
merged multi-system run with its own target, as in the master):

  system_RE + shortfall >= target * (system_generation + net_imports)

over the generators at the system's nodes, with what the system takes from
the others less what it sends them (`system_net_imports`; 0 for a system on
its own). With `input.re_target_ranges`
there is a row, with its own shortfall, over each of those stretches of
steps instead (`re_target_periods`; they may overlap): the year's mid-term
run, whose model is the whole year, holds the target over the steps of each
rolling window, look-ahead included, as the windows will. So what the
windows take from its schedule (the reservoir levels, the energy of the RE
growth cap) leaves no window less renewable energy than its own target row
asks for. The RE share is renewable
generation over total generation and net imports (`is_renewable_unit`, as
every RE share of the model): at a 100 % target no fossil unit of a system on
its own runs. On its own generation alone, a system came closer to its target
by importing, whatever the import was made from. Battery discharge is
neither: batteries may charge from fossil sources, so crediting discharge
would let storage game the target. The shortfall (`vars.re_target_shortfall`,
MWh over the window) is a penalised slack so the target can never make the
LP infeasible: one variable per row, as the master's and as the CO2
budget's. A slack per node and step in one row left the solver free to place
the shortfall in any step, so a rolling window counted all of it or none of
it by the step it fell in.

A merged run had one row for the whole network with the first system's
target: the other systems' targets were not asked of the dispatch, and the
first system's could be met with any system's renewables.
"""
function add_renewable_constraint!(model, vars::PowerSystemVariables, input)
    vars.re_target_shortfall === nothing && return
    groups = re_target_groups(input)
    # Without per-system targets the single target covers every bus
    per_system = length(groups) > 1

    n_gen = length(input.generators)
    hours = input.temporal.hours
    b2n = input.network.bus_to_node
    tres = input.temporal.resolution_hours > 0 ? input.temporal.resolution_hours : 1

    periods = re_target_periods(input)
    system_of = zeros(Int, input.network.num_buses)
    for (k, grp) in enumerate(groups), b in eachindex(system_of)
        b2n[b] in grp.nodes && (system_of[b] = k)
    end
    imports = per_system ?
        [system_net_imports(vars, system_of, length(groups), steps) for steps in periods] : []
    for (k, grp) in enumerate(groups)
        haskey(vars.re_target_shortfall, k) || continue
        in_group = Set(grp.nodes)
        name = per_system ? "re_penetration_target[$(grp.name)]" : "re_penetration_target"

        for (p, steps) in enumerate(periods)
            # The system's RE and total generation over the period (MWh)
            total_re = AffExpr(0.0)
            total_gen = AffExpr(0.0)
            for g in 1:n_gen
                renewable = is_renewable_unit(input.generators[g])
                for b in vars.buses_of_gen[g]
                    per_system && !(b2n[b] in in_group) && continue
                    for t in steps
                        add_to_expression!(total_gen, tres, vars.gen_output[g, b, t])
                        renewable && add_to_expression!(total_re, tres, vars.gen_output[g, b, t])
                    end
                end
            end

            # NOTE: Battery discharge does NOT count toward RE — batteries may charge
            # from fossil sources, so counting discharge as RE would game the constraint.

            supply = per_system ? total_gen + tres * imports[p][k] : total_gen
            @constraint(model,
                total_re + vars.re_target_shortfall[k][p] >= grp.target * supply,
                base_name = p == 1 ? name : "$(name)_p$(p)")
        end
    end
end

"""
    re_target_periods(input) -> Vector{UnitRange{Int}}

The steps of each stretch the RE target is held over: the whole model, or
those of `input.re_target_ranges` (first and last step, kept within the
model's steps; empty ones are left out).
"""
function re_target_periods(input)
    hours = input.temporal.hours
    ranges = hasproperty(input, :re_target_ranges) ? input.re_target_ranges : ()
    periods = [max(Int(a), 1):min(Int(b), hours) for (a, b) in ranges]
    filter!(!isempty, periods)
    return isempty(periods) ? [1:hours] : periods
end

"""
    re_target_groups(input) -> Vector{NamedTuple}

The systems the dispatch's RE target holds for, each `(name, nodes, target)`:
the systems of a merged multi-system run when the input has a target for each
(`re_penetration_targets`, in the order of `co2_budget_groups`, which holds
each system's nodes), otherwise one system over all nodes with
`re_penetration_target`.
"""
function re_target_groups(input::PowerSystemInput)
    targets = input.re_penetration_targets
    isempty(targets) && return [(name = input.name,
        nodes = collect(1:input.network.num_nodes), target = input.re_penetration_target)]
    systems = input.co2_budget_groups
    length(targets) == length(systems) || error(
        "re_penetration_targets has $(length(targets)) values for " *
        "$(length(systems)) systems (co2_budget_groups)")
    return [(name = grp.name, nodes = grp.nodes, target = targets[k])
            for (k, grp) in enumerate(systems)]
end

"""
    co2_budget_groups(input::PowerSystemInput) -> Vector{CO2BudgetGroup}

The CO2 budgets of the dispatch: the per-system groups of a merged
multi-system run, or one group over all nodes built from `co2_budget` and
`co2_budget_violation_penalty`.
"""
function co2_budget_groups(input::PowerSystemInput)
    isempty(input.co2_budget_groups) || return input.co2_budget_groups
    return [CO2BudgetGroup(input.name, collect(1:input.network.num_nodes),
                           input.co2_budget, input.co2_budget_violation_penalty)]
end

has_co2_budget(grp::CO2BudgetGroup) = !isinf(grp.budget) && grp.budget > 0

"""
    add_co2_constraint!(model, vars::PowerSystemVariables, input::PowerSystemInput)

Add one CO2 emissions budget constraint per budget group (one per system in
a merged multi-system run), each with its own violation slack:

  sum(CO2 of the group's generators) <= budget × window fraction + violation

The violation variables are penalized in the objective at each group's own
penalty.
"""
function add_co2_constraint!(model, vars::PowerSystemVariables, input::PowerSystemInput)
    groups = co2_budget_groups(input)
    any(has_co2_budget, groups) || return
    # Without per-system groups the single budget covers every bus.
    per_system = !isempty(input.co2_budget_groups)

    n_gen = length(input.generators)
    hours = input.temporal.hours
    b2n = input.network.bus_to_node

    tres = input.temporal.resolution_hours > 0 ? input.temporal.resolution_hours : 1

    # Scale CO2 budget by window fraction (matches Python legacy: budget * hours * tres / year_hours)
    window_fraction = hours * tres / Float64(input.hours_per_year)

    for (k, grp) in enumerate(groups)
        has_co2_budget(grp) || continue
        in_group = Set(grp.nodes)

        # Group CO2 emissions (t): output (MW) × step length (h) × intensity (t/MWh_e)
        total_co2 = AffExpr(0.0)
        for g in 1:n_gen, b in vars.buses_of_gen[g]
            per_system && !(b2n[b] in in_group) && continue
            co2_factor = co2_per_mwh(input, input.generators[g], b)
            co2_factor == 0.0 && continue
            for t in 1:hours
                add_to_expression!(total_co2, co2_factor * tres, vars.gen_output[g, b, t])
            end
        end

        scaled_budget = grp.budget * window_fraction
        cname = length(groups) == 1 ? "CO2_budget_constraint" : "CO2_budget_constraint[$(grp.name)]"
        if vars.co2_budget_violation !== nothing && haskey(vars.co2_budget_violation, k)
            @constraint(model, total_co2 <= scaled_budget + vars.co2_budget_violation[k],
                       base_name = cname)
        else
            # Fallback to hard constraint if no violation variable
            @constraint(model, total_co2 <= scaled_budget, base_name = cname)
        end
    end
end

"""
    add_co2_emissions_definition!(model, vars::PowerSystemVariables, input::PowerSystemInput)

Fill the CO2 emission rate (tCO2/h) at each node and step; the tonnes
emitted in step t are `CO2_emissions[node, t] × resolution_hours`. It is an
expression of the output, as in PyPSA and GenX, not a variable with a
defining row:

  CO2_emissions[node, t] = sum(gen_output[g, b, t] * co2_per_mwh(g, b) for g, b at node)
"""
function add_co2_emissions_definition!(model, vars::PowerSystemVariables, input::PowerSystemInput)
    n_gen = length(input.generators)
    n_bus = input.network.num_buses
    n_node = input.network.num_nodes
    b2n = input.network.bus_to_node
    hours = input.temporal.hours

    # Build node-to-buses mapping
    node_buses = [Int[] for _ in 1:n_node]
    for b in 1:n_bus
        push!(node_buses[b2n[b]], b)
    end

    for ni in 1:n_node, t in 1:hours
        co2_expr = vars.co2_emissions[ni, t]
        for b in node_buses[ni]
            for g in vars.gens_at_bus[b]
                co2_factor = co2_per_mwh(input, input.generators[g], b)
                co2_factor == 0.0 && continue
                add_to_expression!(co2_expr, co2_factor, vars.gen_output[g, b, t])
            end
        end
    end
end

"""
    add_curtailment_constraints!(model, vars::PowerSystemVariables, input::PowerSystemInput)

Define curtailment as the difference between available and used renewable
generation, at the nodes with a variable renewable (the others have no
curtailment variable, `curtailment_variables`):

  curtailment[node, t] == available_renewable_gen - used_renewable_gen

With the output and the curtailment non-negative, the curtailment cannot
exceed what is available, so that needs no row of its own.
"""
function add_curtailment_constraints!(model, vars::PowerSystemVariables, input;
    capacity_override::Union{Dict{Tuple{Int,Int}, Any}, Nothing} = nothing)
    sfx = name_suffix(input)
    n_gen = length(input.generators)
    n_bus = input.network.num_buses
    n_node = input.network.num_nodes
    b2n = input.network.bus_to_node
    hours = input.temporal.hours

    # Build node-to-buses mapping
    node_buses = [Int[] for _ in 1:n_node]
    for b in 1:n_bus
        push!(node_buses[b2n[b]], b)
    end

    for t in 1:hours
        for ni in 1:n_node
            haskey(vars.curtailment.data, (ni, t)) || continue
            available_renewable = AffExpr(0.0)
            used_renewable = AffExpr(0.0)

            for b in node_buses[ni]
                for g in vars.gens_at_bus[b]
                    gen = input.generators[g]
                    # Only variable renewables are curtailed: a dispatchable
                    # unit (reservoir hydro, biomass, ...) that runs below
                    # its availability is not spilling anything.
                    if is_variable_renewable(gen, b)
                        avail = gen.availability[t, b]
                        if capacity_override !== nothing && haskey(capacity_override, (g, b))
                            add_to_expression!(available_renewable,
                                capacity_override[(g, b)] * avail)
                        else
                            # Power in service: a unit past its lifetime
                            # has nothing to curtail
                            add_to_expression!(available_renewable,
                                generator_power_in_service(gen, b, input) * avail)
                        end
                        add_to_expression!(used_renewable, 1.0, vars.gen_output[g, b, t])
                    end
                end
            end

            @constraint(model,
                vars.curtailment[ni, t] == available_renewable - used_renewable,
                base_name = "curtailment_def_n$(ni)_t$(t)$(sfx)")
        end
    end
end

# =============================================================================
# N-1 Security Constraints
# Matches Python legacy power_system.py lines 5415-5516
# =============================================================================

"""
    identify_n1_critical_elements(input::PowerSystemInput)

Identify critical elements for N-1 security analysis.

Returns:
    Dict with:
    - 'lines': Vector of (i, j, capacity) tuples for critical transmission lines
    - 'generators': Dict{Int, Dict} with largest generator per node

Matches Python legacy _identify_n1_critical_elements (lines 480-526).
"""
function identify_n1_critical_elements(input::PowerSystemInput)
    n_bus = input.network.num_buses
    n_gen = length(input.generators)

    critical_elements = Dict{String, Any}(
        "lines" => Vector{Tuple{Int,Int,Float64}}(),
        "generators" => Dict{Int, Dict{String, Any}}()
    )

    # Identify critical transmission lines (bus×bus connections)
    for i in 1:n_bus
        for j in (i+1):n_bus
            capacity = get(input.network.connections, (i, j), 0.0)
            if capacity > 0
                push!(critical_elements["lines"], (i, j, capacity))
            end
        end
    end

    # Identify largest generator at each bus
    for b in 1:n_bus
        bus_generators = Tuple{Int, Float64}[]
        for g in 1:n_gen
            gen = input.generators[g]
            if gen.rated_power[b] > 0
                push!(bus_generators, (g, gen.rated_power[b]))
            end
        end

        if !isempty(bus_generators)
            largest_capacity, largest_idx = findmax(x -> x[2], bus_generators)
            g_idx, cap = bus_generators[largest_idx]
            critical_elements["generators"][b] = Dict{String, Any}(
                "gen_idx" => g_idx,
                "name" => input.generators[g_idx].name,
                "capacity" => cap
            )
        end
    end

    return critical_elements
end

"""
    add_n1_security_constraints!(model, vars::PowerSystemVariables, input::PowerSystemInput)

Preventive N-1 security: the system must survive the loss of its largest
element without re-dispatch.

1. Generation N-1, per system (`reserve_node_groups`: one per original system
   of a merged run): the headroom of the system's other reservable units
   (online ones in unit commitment) and batteries must cover the output of
   the system's largest unit (`n1_generation_reserve_type = "largest_unit"`)
   or `n1_generation_reserve_percentage` × the system's demand of each step
   (`"percentage"`).
2. Transmission N-1: each line carries at most `n1_transmission_reserve_factor`
   of its capacity, leaving room for post-contingency redistribution.

Both are soft: shortfalls are priced at `loss_of_reserve_static`.
"""
function add_n1_security_constraints!(model, vars::PowerSystemVariables, input::PowerSystemInput)
    input.n1_security_enabled || return
    n1_cost = AffExpr(0.0)
    if input.n1_generation_enabled
        _add_gen_n1!(model, vars, input, n1_cost; corrective = false,
                     cname = "n1_gen_reserve_system")
    end
    if input.n1_transmission_enabled
        _add_line_n1_reserve!(model, vars, input, n1_cost)
    end
    _charge_n1_shortfall!(model, n1_cost, input)
end

"""
    _n1_largest_unit(input, in_system=b -> true) -> (g, b)

Generator and bus of the largest unit by rated power among the buses
`in_system(b)` accepts, or (0, 0) if none.
"""
function _n1_largest_unit(input::PowerSystemInput, in_system::Function = b -> true)
    best = (0, 0)
    best_cap = 0.0
    for (g, gen) in enumerate(input.generators), b in eachindex(gen.rated_power)
        in_system(b) || continue
        p_gb = generator_power_in_service(gen, b, input)
        if p_gb > best_cap
            best_cap = p_gb
            best = (g, b)
        end
    end
    return best
end

"""
    _add_gen_n1!(model, vars, input, n1_cost; corrective, cname)

Generation N-1, per system S of `reserve_node_groups(input)` (one per
original system of a merged run): if the system's largest unit (g*, b*)
trips, the rest of that system must replace its output. For each step

    cover_{S,t} + shortfall_{S,t} ≥ gen_output[g*, b*, t]

(constraint `\$(cname)_t\$(t)` with one system, `\$(cname)_s\$(k)_t\$(t)`
for system k of several). With `n1_generation_reserve_type = "percentage"`
the requirement is instead `n1_generation_reserve_percentage × Σ_{n∈S}
demand[t, n]` and no unit is excluded from the cover.

with cover_{S,t}, over the buses of S only, the batteries' headroom
(discharge power × availability − discharge + charge; reservable batteries
only when preventive) plus,
per non-renewable unit other than (g*, b*), its headroom
(available capacity, × status in unit commitment, − output):
- preventive (`corrective = false`): reservable units only, full headroom
  (spinning reserve, the RES-3 rule);
- corrective: every non-renewable unit, re-dispatched within one step of its
  ramp limit (`ramp_up × Δt` of rated power; no limit when the ramp is 0).

The shortfall is priced at `loss_of_reserve_static` through `n1_cost`.
"""
function _add_gen_n1!(model, vars::PowerSystemVariables, input::PowerSystemInput,
                      n1_cost::AffExpr; corrective::Bool, cname::String)
    pct = input.n1_generation_reserve_type == "percentage"
    pct && input.n1_generation_reserve_percentage <= 0 && return
    groups = reserve_node_groups(input)
    b2n = input.network.bus_to_node
    for (k, nodes) in enumerate(groups)
        in_system = b -> b2n[b] in nodes
        prefix = length(groups) == 1 ? cname : "$(cname)_s$(k)"
        if pct
            g_star, b_star = 0, 0
        else
            g_star, b_star = _n1_largest_unit(input, in_system)
            (g_star == 0 || !(b_star in vars.buses_of_gen[g_star])) && continue
        end
        _add_system_gen_n1!(model, vars, input, n1_cost, in_system, nodes,
                            g_star, b_star; corrective, cname = prefix)
    end
end

# Generation N-1 of one system (buses `in_system`, nodes `nodes`); the largest
# unit (g_star, b_star), or (0, 0) for the percentage requirement
function _add_system_gen_n1!(model, vars::PowerSystemVariables, input::PowerSystemInput,
                             n1_cost::AffExpr, in_system::Function, nodes,
                             g_star::Int, b_star::Int; corrective::Bool, cname::String)
    pct = g_star == 0
    spinning = vars.gen_status !== nothing && vars.gen_startup !== nothing
    tres = input.temporal.resolution_hours > 0 ? input.temporal.resolution_hours : 1
    bat_power = battery_reserve_power(vars, input)
    for t in 1:input.temporal.hours
        cover = AffExpr(0.0)
        backed = Tuple{BackedReserve, Float64}[]
        for (g, gen) in enumerate(input.generators)
            corrective || gen.reservable || continue
            for b in vars.buses_of_gen[g]
                in_system(b) || continue
                is_variable_renewable(gen, b) && continue
                p_gb = generator_power_in_service(gen, b, input)
                ((g, b) == (g_star, b_star) || p_gb <= 0) && continue
                headroom = AffExpr(0.0)
                cap_t = p_gb * gen.availability[t, b]
                if spinning
                    add_to_expression!(headroom,
                        online_capacity(model, vars, input, g, b, t, p_gb))
                else
                    add_to_expression!(headroom, cap_t)
                end
                add_to_expression!(headroom, -1.0, vars.gen_output[g, b, t])
                ramp = corrective && gen.ramp_up[b] > 0 ? gen.ramp_up[b] * tres : Inf
                if ramp < 1
                    response = @variable(model, lower_bound = 0,
                        upper_bound = p_gb * ramp,
                        base_name = "$(cname)_response_g$(g)_b$(b)_t$(t)")
                    @constraint(model, response <= headroom,
                                base_name = "$(cname)_response_max_g$(g)_b$(b)_t$(t)")
                    add_to_expression!(cover, response)
                else
                    add_to_expression!(cover, headroom)
                end
            end
        end
        for bi in eachindex(input.batteries), b in vars.buses_of_bat[bi]
            corrective || input.batteries[bi].reservable || continue
            in_system(b) || continue
            p = bat_power(bi, b, t)
            p === nothing && continue
            battery_upward_reserve!(cover, backed, model, vars, input, bi, b, t, p)
        end
        short = @variable(model, lower_bound = 0, base_name = "$(cname)_shortfall_t$(t)")
        need = pct ?
            input.n1_generation_reserve_percentage * sum(input.demand[t, n] for n in nodes) :
            vars.gen_output[g_star, b_star, t]
        row = @constraint(model, cover + short >= need, base_name = "$(cname)_t$(t)")
        wait_for_energy!(model, row, 1.0, backed)
        add_to_expression!(n1_cost, area_penalty(input, :loss_of_reserve_static,
                                                 input.loss_of_reserve_static, nodes), short)
    end
end

"""
    _line_flows(vars, input) -> Vector{Union{Nothing, Tuple{Vector{VariableRef}, Float64}}}

For each entry of `input.network.transmission_lines`: its own flow variables
(`power_flow_by_line`, one per physical line) and the sign that turns them into
its from→to direction (TransmissionDC stores lines low→high bus and skips
self-loops), or `nothing` for a self-loop or a run without DC flows.
"""
function _line_flows(vars::PowerSystemVariables, input::PowerSystemInput)
    lines = input.network.transmission_lines
    out = Vector{Union{Nothing, Tuple{Vector{VariableRef}, Float64}}}(nothing, length(lines))
    vars.power_flow_by_line === nothing && return out
    idx = 0
    for (k, line) in enumerate(lines)
        line.from_node == line.to_node && continue
        idx += 1
        idx <= length(vars.power_flow_by_line) || break
        out[k] = (vars.power_flow_by_line[idx], line.from_node < line.to_node ? 1.0 : -1.0)
    end
    return out
end

"""
    _add_line_n1_reserve!(model, vars, input, n1_cost)

Preventive transmission N-1: each line (all of its circuits together)
carries at most `n1_transmission_reserve_factor` × its capacity;
the excess is a priced slack (`n1_trans_over_l*_t*`).
"""
function _add_line_n1_reserve!(model, vars::PowerSystemVariables, input::PowerSystemInput,
                               n1_cost::AffExpr)
    factor = input.n1_transmission_reserve_factor
    for (k, lf) in enumerate(_line_flows(vars, input))
        lf === nothing && continue
        pf, _ = lf
        line = input.network.transmission_lines[k]
        usable = line.capacity_mw * factor
        usable > 0 || continue
        for t in 1:input.temporal.hours
            over = @variable(model, lower_bound = 0, base_name = "n1_trans_over_l$(k)_t$(t)")
            @constraint(model, pf[t] <= usable + over, base_name = "n1_trans_reserve_l$(k)_t$(t)_pos")
            @constraint(model, pf[t] >= -usable - over, base_name = "n1_trans_reserve_l$(k)_t$(t)_neg")
            add_to_expression!(n1_cost, input.loss_of_reserve_static, over)
        end
    end
end

"""
    charge_converter_costs!(model, vars, input)

Add the converters' variable cost (`add_converter_objective_terms`, an energy
cost × step length) to the objective and to the `converter_cost` breakdown.
Called after `add_converter_constraints!`: `build_objective!` runs before the
converter variables exist.
"""
function charge_converter_costs!(model, vars::PowerSystemVariables, input::PowerSystemInput)
    cost = add_converter_objective_terms(vars, input)
    (isempty(cost.terms) && cost.constant == 0) && return
    tres = input.temporal.resolution_hours > 0 ? input.temporal.resolution_hours : 1
    @objective(model, Min, objective_function(model) + tres * cost)
    model.ext[:cost_expressions][:converter_cost] = cost
end

"""
    add_line_flow_costs!(model, vars, input)

Charge each line with a `flow_cost` for the energy it carries in either
direction: `|f_l,t| ≤ a_l,t` (`line_flow_abs_l*_t*_pos/neg`) and
`Δt × flow_cost_l × a_l,t` in the objective and in the `line_flow_cost`
breakdown. Lines without a cost get no variables. Needs per-line DC flows; no
effect in ACOPF or single-bus runs.
"""
function add_line_flow_costs!(model, vars::PowerSystemVariables, input::PowerSystemInput)
    lines = input.network.transmission_lines
    any(l -> l.flow_cost > 0, lines) || return
    cost = AffExpr(0.0)
    for (k, lf) in enumerate(_line_flows(vars, input))
        c = lines[k].flow_cost
        (lf === nothing || c <= 0) && continue
        pf, _ = lf
        for t in 1:input.temporal.hours
            a = @variable(model, lower_bound = 0, base_name = "line_flow_abs_l$(k)_t$(t)")
            @constraint(model, a >= pf[t], base_name = "line_flow_abs_l$(k)_t$(t)_pos")
            @constraint(model, a >= -pf[t], base_name = "line_flow_abs_l$(k)_t$(t)_neg")
            add_to_expression!(cost, c, a)
        end
    end
    isempty(cost.terms) && return
    tres = input.temporal.resolution_hours > 0 ? input.temporal.resolution_hours : 1
    @objective(model, Min, objective_function(model) + tres * cost)
    model.ext[:cost_expressions][:line_flow_cost] = cost
end

"""
    _charge_n1_shortfall!(model, n1_cost, input)

The objective is built before the N-1 constraints: add their priced slacks
to it (an energy cost, scaled by the step length as in build_objective!) and
to the cost breakdown.
"""
function _charge_n1_shortfall!(model, n1_cost::AffExpr, input::PowerSystemInput)
    tres = input.temporal.resolution_hours > 0 ? input.temporal.resolution_hours : 1
    @objective(model, Min, objective_function(model) + tres * n1_cost)
    model.ext[:cost_expressions][:n1_security_shortfall_cost] = n1_cost
end

# =============================================================================
# SCOPF (Security-Constrained OPF)
# =============================================================================

"""
    outage_factors(net::DCAngleNetwork, in_service, n_bus) -> Matrix{Float64}

Outage distribution factors of a DC flow's branches (lines, then
transformers, as in `power_flow_by_line`) with those `in_service` under
Kirchhoff's voltage law: `[l, k]` is the change of the flow of branch l per
MW that branch k carried before it trips, both in their stored direction.

With `M[l, k] = b_l (e_l' B⁻¹ e_k)`, the flow on l of 1 MW sent between the
ends of k (`e` a branch's two ends, B the susceptance matrix, one grounded
bus per island), `LODF[l, k] = M[l, k] / (1 - M[k, k])`.

- A branch in no cycle (a radial line, the only transformer of a substation)
  is the only way between its two sides: nothing can take its flow and its
  column is 0. The cycles tell it, not a small `1 - M[k, k]`, which rounding
  leaves anywhere near 0.
- A branch outside the law (a DC line) leaves its flow to the AC branches
  between its two ends, `M[k, k] = 0`; its column is 0 when none joins them.
  Its row is 0: it follows no other branch.
"""
function outage_factors(net::DCAngleNetwork, in_service::AbstractVector{Bool}, n_bus::Int)
    n = length(net.lines)
    B = zeros(n_bus, n_bus)
    for (ℓ, (i, j)) in enumerate(net.lines)
        in_service[ℓ] || continue
        b = net.susceptance[ℓ]
        B[i, i] += b
        B[j, j] += b
        B[i, j] -= b
        B[j, i] -= b
    end
    island = zeros(Int, n_bus)
    X = zeros(n_bus, n_bus)             # B⁻¹ of each island, 0 at its grounded bus
    for (a, buses) in enumerate(ybus_islands(B))
        island[buses] .= a
        free = buses[2:end]
        isempty(free) || (X[free, free] = inv(cholesky(Symmetric(B[free, free]))))
    end
    meshed = falses(n)
    for cycle in kvl_cycle_basis(n_bus, net.lines, in_service), (ℓ, _) in cycle
        meshed[ℓ] = true
    end

    lodf = zeros(n, n)
    for (k, (ik, jk)) in enumerate(net.lines)
        lodf[k, k] = -1.0               # the tripped branch carries nothing
        (in_service[k] ? meshed[k] : island[ik] == island[jk]) || continue
        sent(l) = ((il, jl) = net.lines[l];
                   net.susceptance[l] * (X[il, ik] - X[il, jk] - X[jl, ik] + X[jl, jk]))
        left = in_service[k] ? 1.0 - sent(k) : 1.0
        for l in 1:n
            (l != k && in_service[l]) && (lodf[l, k] = sent(l) / left)
        end
    end
    return lodf
end

"""
    add_scopf_constraints!(model, vars::PowerSystemVariables, input::PowerSystemInput)

Security-constrained OPF (`n1_scopf_enabled`):
1. Transmission: for every outage of branch k (a line or a transformer),
   every other branch l stays within its capacity after the flow of k
   redistributes through the LODF:
   |f_l + LODF[l,k] f_k| ≤ cap_l,t + over_l,t (`scopf_line*_outage*_t*_pos/neg`).
   The model is built without these rows: its solve adds the ones the
   solution passes (`optimize_contingencies!`).
2. Generation: preventive N-1 (`scopf_n1_gen_reserve_t*`, as in
   add_n1_security_constraints!) or, with `n1_corrective_enabled`, corrective
   re-dispatch within ramp limits (`n1_corrective_gen_t*`).

All are soft: overloads and shortfalls are priced at `loss_of_reserve_static`.
"""
function add_scopf_constraints!(model, vars::PowerSystemVariables, input::PowerSystemInput)
    input.n1_security_enabled || return
    n1_cost = AffExpr(0.0)

    if input.n1_transmission_enabled && vars.angle_network !== nothing
        model.ext[:contingency_limits] = contingency_limits(vars, input, n1_cost)
    end

    if input.n1_generation_enabled
        if input.n1_corrective_enabled
            _add_gen_n1!(model, vars, input, n1_cost; corrective = true,
                         cname = "n1_corrective_gen")
        else
            _add_gen_n1!(model, vars, input, n1_cost; corrective = false,
                         cname = "scopf_n1_gen_reserve")
        end
    end
    _charge_n1_shortfall!(model, n1_cost, input)
end

"""
    sector_remainder_multiplier(sectors, criticality, demand_of) -> Float64

VOLL multiplier of the unclassified remainder of a node's demand (the node's
demand minus its sectors' demand) in one step: the sectors' criticality
multipliers weighted by their demand there, `Σ_s κ_s d_s / Σ_s d_s`
(`demand_of(sector)` gives d_s); 1 where no sector has demand. Shared by the
dispatch and the master's representative days.
"""
function sector_remainder_multiplier(sectors, criticality, demand_of)
    num = 0.0
    den = 0.0
    for s in sectors
        d = max(0.0, demand_of(s))
        num += get(criticality, s, 1.0) * d
        den += d
    end
    return den > 0 ? num / den : 1.0
end

"""
    _sectoral_demand_at(input, sector, t, ni) -> Float64

Demand of `sector` at node `ni` and step `t` (MW, >= 0); 0 when the sector's
array does not cover that node or step.
"""
function _sectoral_demand_at(input, sector, t, ni)
    arr = get(input.sectoral_demand, sector, nothing)
    arr === nothing && return 0.0
    (t <= size(arr, 1) && ni <= size(arr, 2)) || return 0.0
    return max(0.0, arr[t, ni])
end

# Export the new constraint functions
export add_renewable_constraint!, add_co2_constraint!, add_co2_emissions_definition!, add_curtailment_constraints!
export add_n1_security_constraints!, identify_n1_critical_elements
export add_scopf_constraints!

"""
    add_sectoral_demand_constraints!(model, vars::PowerSystemVariables, input::PowerSystemInput)

Add sectoral load shedding constraints, per node and step:
1. Each sector sheds at most its own demand: lol_sector <= sectoral_demand[sector].
2. The node's shed splits into the sectors' shed plus an unclassified
   remainder: load_shed - sum(lol_sector) in [0, max(0, demand - sum(sectoral_demand))].

The remainder covers node demand that no sector accounts for (sectoral data
missing for a node, or not matching the demand passed in), so the split is
always feasible. The objective prices each sector's shed at
VOLL x criticality and the remainder at VOLL x the demand-weighted mean of the
node's sector criticalities in that step (`sector_remainder_multiplier`; 1
where no sector has demand). With the per-sector caps, the cheapest sector can
no longer absorb all shed: dearer sectors are shed only once the cheaper ones
are fully shed.
"""
function add_sectoral_demand_constraints!(model, vars::PowerSystemVariables, input::PowerSystemInput)
    if vars.loss_of_load_sectoral === nothing || isempty(vars.loss_of_load_sectoral)
        return
    end

    n_node = input.network.num_nodes
    n_bus = input.network.num_buses
    hours = input.temporal.hours
    sectors = collect(keys(vars.loss_of_load_sectoral))

    # Buses per node (load_shed is now per-bus; sectoral lol stays per-node).
    buses_of_node = [Int[] for _ in 1:n_node]
    for b in 1:n_bus
        push!(buses_of_node[input.network.bus_to_node[b]], b)
    end

    for ni in 1:n_node, t in 1:hours
        # 1. Each sector sheds at most its own demand. Without this cap the
        # whole shed went to the sector with the lowest criticality, so all
        # unserved energy was priced at the cheapest multiplier.
        sector_lol_sum = AffExpr(0.0)
        sector_demand_sum = 0.0
        for sector in sectors
            lol = vars.loss_of_load_sectoral[sector][ni, t]
            add_to_expression!(sector_lol_sum, 1.0, lol)
            sec_dem = _sectoral_demand_at(input, sector, t, ni)
            sector_demand_sum += sec_dem
            @constraint(model, lol <= sec_dem,
                base_name = "sectoral_lol_cap_$(sector)_$(ni)_$(t)")
        end
        node_load_shed = AffExpr(0.0)
        for b in buses_of_node[ni]
            add_to_expression!(node_load_shed, 1.0, vars.load_shed[b, t])
        end

        # 2. The node's shed = sectoral shed + an unclassified remainder,
        # bounded by the demand no sector accounts for. Sectoral data can
        # miss a node (e.g. the Grid Builder split demand across new buses
        # without rebuilding the sector shares); the remainder keeps the
        # split feasible there instead of forcing load_shed = 0.
        residual_cap = max(0.0, input.demand[t, ni] - sector_demand_sum)
        @constraint(model, node_load_shed - sector_lol_sum >= 0.0,
            base_name = "sectoral_lol_sum_$(ni)_$(t)")
        @constraint(model, node_load_shed - sector_lol_sum <= residual_cap,
            base_name = "sectoral_lol_residual_$(ni)_$(t)")
    end

    # B13: Demand shifting: what leaves a step is at most flexibility_ratio of
    # the sector's demand there.
    if vars.demand_shift !== nothing
        for (sector, shift_vars) in vars.demand_shift
            ratio = input.sectoral_flexibility_ratio[sector]
            out = Dict{Tuple{Int,Int}, AffExpr}()
            for ((ni, t, _), var) in shift_vars
                add_to_expression!(get!(out, (ni, t), AffExpr(0.0)), var)
            end
            for ((ni, t), expr) in out
                sec_dem = max(0.0, input.sectoral_demand[sector][t, ni])
                @constraint(model, expr <= ratio * sec_dem,
                    base_name = "demand_shift_out_cap_$(sector)_$(ni)_$(t)")
            end
        end
    end
end

"""
    demand_shift_net(vars) -> Dict{Tuple{Int,Int}, AffExpr}

Net demand moved into each (node, step) by demand shifting: shifts in minus
shifts out, summed over flexible sectors. Added to the demand side of the bus
balances, scaled by the bus's demand_fraction like the other node-level terms.
"""
function demand_shift_net(vars)
    net = Dict{Tuple{Int,Int}, AffExpr}()
    vars.demand_shift === nothing && return net
    for shift_vars in values(vars.demand_shift), ((ni, t, t_dest), var) in shift_vars
        add_to_expression!(get!(net, (ni, t_dest), AffExpr(0.0)), var)
        add_to_expression!(get!(net, (ni, t), AffExpr(0.0)), -1.0, var)
    end
    return net
end

"""
Price of each \$ a dispatch window spends above an operating budget the
user sets (`max_annual_operating_cost`, `add_operating_budget!`): 1000 \$ per
\$. Above the budget a MWh from a unit
with variable cost c costs c × 1001, so shedding the load (at VOLL) is
cheaper for every unit with c > VOLL / 1001, i.e. above 1 \$/MWh at a VOLL of
1000 \$/MWh: fuel the budget cannot pay for becomes unserved energy, as a
fuel shortage would. A ratio, independent of the money unit; any higher
would only widen the objective's coefficient range. A budget the master's
plan leaves (`budget_scope: total`) has the master's price instead
(`penalties.investment_budget_violation`).
"""
const OPERATING_BUDGET_PENALTY = 1000.0

"""
The dispatch's operating spending for the operating budget: the money it
pays, as entries of `model.ext[:cost_expressions]` (with `true` for a
per-step energy cost, × step length): the generators' fuel, maintenance and
start-ups, the batteries' maintenance, the window's share of the fixed O&M,
the electrolyzers' cost, converter and line-flow costs and, with primary
energy, the fuel bought and its transport (a fuel-coupled unit pays its
fuel there, not in `fuel_cost`). The master's `budget_scope: total` budget
counts the same categories (`day_operating_spend`). Modelling penalties
(unserved energy, reserve, inertia, N-1, curtailment, RE shortfall, SOC,
spillage, fuel shortfall), battery degradation and the CO2 price (a
transfer to the state) are not spending.
"""
const OPERATING_BUDGET_COSTS = ((:fuel_cost, true), (:maintenance_cost, true),
                                (:startup_cost, false), (:battery_maintenance_cost, true),
                                (:fixed_om_cost, false), (:electrolyzer_cost, true),
                                (:converter_cost, true), (:line_flow_cost, true),
                                (:pe_supply_cost, false), (:pe_transport_cost, false))

"""
    add_operating_budget!(model, budget; committed=nothing,
                          penalty=OPERATING_BUDGET_PENALTY) -> VariableRef

COST-1: the window's operating spending (`OPERATING_BUDGET_COSTS`) stays
within `budget` (solver cost units), plus the excess
`operating_budget_excess`, priced at `penalty` per unit.
With `committed` (a [`CommittedSteps`](@ref)) the spending is that of the
window's committed steps only: the runner gives each window its part of
what is left of the year's budget and carries what the committed steps
spent. Without it the row covers all the steps: the year's mid-term run
holds the year's budget so, and its spending step by step
(`operating_spend_profile`) says what part each window gets. The year's
budget is `max_annual_operating_cost`, or what the
master's plan leaves of `max_annual_investment` when that budget covers the
operation too (`budget_scope: total`), then at the master's price of a \$
over it. Call it once the objective is complete (after the
primary-energy coupling). The excess and its penalty go to the cost
breakdown (`operating_budget_excess`, `operating_budget_penalty`).
"""
function add_operating_budget!(model, budget::Real; committed = nothing,
                               penalty::Real = OPERATING_BUDGET_PENALTY)
    ce = model.ext[:cost_expressions]
    tres = get(model.ext, :temporal_resolution_hours, 1.0)
    spend = AffExpr(0.0)
    for (sym, is_energy) in OPERATING_BUDGET_COSTS
        ex = get(ce, sym, nothing)
        ex === nothing && continue
        share = Float64(is_energy ? tres : 1.0)
        committed === nothing ? add_to_expression!(spend, ex, share) :
            add_committed_expression!(spend, committed, ex, share)
    end
    # The spending of every step, for the year's mid-term run
    # (`operating_spend_profile`)
    committed === nothing && (model.ext[:operating_budget_spend] = spend)
    # Named as a variable of step 1, so a committed valuation (CommittedSteps)
    # counts it in full: it is the excess of the committed steps
    excess = @variable(model, lower_bound = 0.0, base_name = "operating_budget_excess_t1")
    @constraint(model, spend - excess <= max(Float64(budget), 0.0),
        base_name = "operating_budget")
    price = max(Float64(penalty), 0.0)
    add_to_objective!(model, price, excess)
    ce[:operating_budget_excess] = 1.0 * excess
    ce[:operating_budget_penalty] = price * excess
    return excess
end

# Add `price` times the new variable `v` to the objective of `model`. A linear
# objective gains the term where the model holds it: one of a dispatch window
# has tens of thousands, and reading it and setting it again copies them all
function add_to_objective!(model, price::Float64, v::VariableRef)
    objective_function_type(model) == AffExpr ? set_objective_coefficient(model, v, price) :
        set_objective_function(model, objective_function(model) + price * v)
    return
end

"""
    operating_spend_profile(model, vars) -> Vector{Float64}

The operating spending (`OPERATING_BUDGET_COSTS`) of each step of the solved
model, whose `add_operating_budget!` row covers all its steps: what the
year's mid-term run spends step by step, from which the windows take their
part of the year's budget. Empty without the row.
"""
function operating_spend_profile(model, vars::PowerSystemVariables)
    spend = get(model.ext, :operating_budget_spend, nothing)
    spend === nothing && return Float64[]
    return step_values(vars, size(vars.load_shed, 2), spend)
end

"""
    window_re_cap_penalty(input, nodes) -> Float64

Price of a MWh of renewable energy a system (`nodes`) uses above what a
window may use of its growth cap (`add_window_re_cap!`): the value of lost
load there and at least the RE shortfall price, the master's
`re_cap_penalty`.
"""
window_re_cap_penalty(input::PowerSystemInput, nodes) =
    max(area_penalty(input, :loss_of_load, input.loss_of_load_penalty, nodes),
        re_shortfall_penalty(area_penalty(input, :fre_penetration_loss,
                                          input.fre_penetration_penalty, nodes)))

"""
    add_window_re_cap!(model, vars, input, caps; keep=nothing) -> Vector

The dispatch's RE-2: the growth cap of the renewable share
(`max_annual_increment`) in a dispatch window. For each system of `caps`,
`(nodes, allowance)` with its nodes and the renewable energy the window's
first `keep` steps may use there (MWh; all the steps by default: the
committed ones), the renewable generation (`is_renewable_unit`) of those
steps stays within it:

    Σ renewable output × step hours ≤ allowance + over        (re_growth_cap)

With a third value, `(nodes, allowance, window)`, all the window's steps,
the look-ahead after `keep` included, stay within `window` MWh by a second
row (`re_growth_cap_ahead`, with a slack of its own), so the window does
not count on renewable energy the next one will not have, and may use in
its look-ahead what its committed steps leave (`Inf`: no such row).

The master holds each system's renewable generation of a year within the
share of demand of the year before plus the increment (`add_re_growth_cap!`).
In the dispatch the year's allowance is a stock the windows draw from, as
the water of a reservoir: the year's mid-term run, which holds the cap over
the whole year, gives the energy it keeps for the steps after each one, and
the runner hands the window what is left of the year's less what the run
keeps for after its committed steps (`allowance`) and for after its last
step (`window`). So the window ends with at least the allowance the
schedule keeps for the rest of the year, as a reservoir ends at or above
its scheduled level. What the rows leave out is curtailed, at
`curtailment_cost` as any curtailment. `over` (MWh, `re_growth_cap_over…`)
is priced at `window_re_cap_penalty`, as the master's: a last resort where
renewable output cannot be curtailed. Call it once the objective is
complete. The rows' energy and slack are kept in `model.ext[:re_growth_cap]`
(`window_re_cap_values`, `window_re_cap_profile`), and the slack's cost
goes to the cost breakdown (`re_growth_cap_cost`).
"""
function add_window_re_cap!(model, vars::PowerSystemVariables, input::PowerSystemInput,
                            caps; keep::Union{Nothing, Integer} = nothing)
    hours = input.temporal.hours
    steps = keep === nothing ? hours : clamp(Int(keep), 1, hours)
    tres = input.temporal.resolution_hours > 0 ? input.temporal.resolution_hours : 1
    b2n = input.network.bus_to_node
    rows = NamedTuple{(:energy, :over, :steps, :tres),
                      Tuple{AffExpr, VariableRef, Vector{Vector{VariableRef}}, Float64}}[]
    cost = AffExpr(0.0)
    function price_over!(price, v)
        add_to_expression!(cost, price, v)
        add_to_objective!(model, price, v)
    end
    for (k, cap) in enumerate(caps)
        inside = Set{Int}(Int(n) for n in cap[1])
        price = window_re_cap_penalty(input, inside)
        # The renewable output of the system at each step, and its energy (MWh)
        output = [VariableRef[] for _ in 1:hours]
        for (g, gen) in enumerate(input.generators)
            is_renewable_unit(gen) || continue
            for b in vars.buses_of_gen[g]
                b2n[b] in inside || continue
                for t in 1:hours
                    push!(output[t], vars.gen_output[g, b, t])
                end
            end
        end
        function energy_of(last_step)
            ex = AffExpr(0.0)
            for t in 1:last_step, v in output[t]
                add_to_expression!(ex, tres, v)
            end
            return ex
        end
        energy = energy_of(steps)
        # A slack is named as a variable of the first step of its row, so a
        # committed valuation (CommittedSteps) counts that of the committed
        # steps in full and leaves out that of the look-ahead
        over = @variable(model, lower_bound = 0.0, base_name = "re_growth_cap_over_s$(k)_t1")
        @constraint(model, energy - over <= max(Float64(cap[2]), 0.0),
            base_name = "re_growth_cap_s$(k)")
        price_over!(price, over)
        push!(rows, (energy = energy, over = over, steps = output, tres = Float64(tres)))
        window = length(cap) >= 3 ? Float64(cap[3]) : Inf
        if steps < hours && isfinite(window)
            over_ahead = @variable(model, lower_bound = 0.0,
                base_name = "re_growth_cap_over_s$(k)_t$(steps + 1)")
            # What the committed steps are over is not counted twice
            @constraint(model, energy_of(hours) - over - over_ahead <= max(window, 0.0),
                base_name = "re_growth_cap_ahead_s$(k)")
            price_over!(price, over_ahead)
        end
    end
    model.ext[:cost_expressions][:re_growth_cap_cost] = cost
    model.ext[:re_growth_cap] = rows
    return rows
end

"""
    window_re_cap_values(model; val = value) -> Vector{Tuple{Float64, Float64}}

Per system of `add_window_re_cap!`, in its order: the renewable energy of
the steps the first row holds (the committed ones) and the part of it above
their allowance (MWh), in the solved model. Empty without the rows. `val`
gives a variable's value (a [`SolvedValues`](@ref) has them all from one
read).
"""
window_re_cap_values(model; val = value) =
    [(val === value ? value(row.energy) : value(val, row.energy), val(row.over))
     for row in get(model.ext, :re_growth_cap, ())]

"""
    window_re_cap_profile(model) -> Vector{Vector{Float64}}

Per system of `add_window_re_cap!`, in its order: the renewable energy of
each step (MWh), in the solved model. The year's mid-term run gives the
windows their part of the cap with it. Empty without the rows.
"""
function window_re_cap_profile(model)
    rows = get(model.ext, :re_growth_cap, ())
    isempty(rows) && return Vector{Float64}[]
    val = SolvedValues(model)
    return [Float64[row.tres * sum(val, step; init = 0.0) for step in row.steps] for row in rows]
end

"""
    add_electrolyzer_dispatch_constraints!(model, vars::PowerSystemVariables, input::PowerSystemInput)

Bound each electrolyzer's consumption by its rated power per bus, times its
scheduled-outage availability (`outage_masks["electrolyzer"]`, electrolyzer ×
step, whole unit), and apply its ramp rates (fraction of rated power per
hour, scaled to the time step; <= 0 = no limit; an outage is not a ramp,
[`availability_drop`](@ref)). The dispatch has no
electrolyzer investment variable, so a bus without rated power gets no
electrolyzer load.
"""
function add_electrolyzer_dispatch_constraints!(model, vars::PowerSystemVariables, input::PowerSystemInput)
    vars.electrolyzer_power === nothing && return
    hours = input.temporal.hours
    tres = input.temporal.resolution_hours > 0 ? input.temporal.resolution_hours : 1
    outage = get(input.outage_masks, "electrolyzer", nothing)
    avail(e, t) = (outage === nothing || e > size(outage, 1) || t > size(outage, 2)) ?
        1.0 : outage[e, t]
    for (e, config) in enumerate(input.electrolyzers)
        sfx = e == 1 ? "" : "_e$(e)"  # names unchanged for the first one
        for b in 1:size(vars.electrolyzer_power, 2)
            rated = b <= length(config.rated_power) ? config.rated_power[b] : 0.0
            for t in 1:hours
                limit_above!(model, vars.electrolyzer_power[e, b, t], rated * avail(e, t),
                             () -> "electrolyzer_max$(sfx)_b$(b)_t$(t)")
            end
            rated > 0 || continue
            ramp_up = b <= length(config.ramp_up) ? config.ramp_up[b] : 0.0
            ramp_down = b <= length(config.ramp_down) ? config.ramp_down[b] : 0.0
            up_limit = rated * min(1.0, ramp_up * tres)
            down_limit = rated * min(1.0, ramp_down * tres)
            for t in 2:hours
                ramp_up > 0 && @constraint(model,
                    vars.electrolyzer_power[e, b, t] - vars.electrolyzer_power[e, b, t-1] <= up_limit,
                    base_name = "electrolyzer_ramp_up$(sfx)_b$(b)_t$(t)")
                ramp_down > 0 && @constraint(model,
                    vars.electrolyzer_power[e, b, t-1] - vars.electrolyzer_power[e, b, t] <=
                        down_limit + rated * availability_drop(τ -> avail(e, τ), t),
                    base_name = "electrolyzer_ramp_down$(sfx)_b$(b)_t$(t)")
            end
        end
    end
end

"""
    electrolyzer_load(vars, b, t) -> AffExpr

Total electrolyzer power drawn at bus `b` in step `t` (all electrolyzers).
"""
function electrolyzer_load(vars, b::Int, t::Int)
    load = AffExpr(0.0)
    for e in axes(vars.electrolyzer_power, 1)
        add_to_expression!(load, vars.electrolyzer_power[e, b, t])
    end
    return load
end

"""
    add_ev_constraints!(model, vars::PowerSystemVariables, input::PowerSystemInput)

Add EV fleet constraints: SOC dynamics, charging/V2G limits, shared chargers.

- SOC dynamics: SOC[t+1] = SOC[t] + charging*η_c - V2G/η_d - (driving - loss)
- Unserved driving energy: 0 <= loss <= driving, penalised in the objective
- Charging/V2G power limits
- Charging and V2G share the fleet's chargers (`add_shared_power_limit!`)

Driving energy leaves the fleet battery, so the grid must supply it (plus
losses) and the same energy cannot be sold back through V2G.
"""
function add_ev_constraints!(model, vars::PowerSystemVariables, input::PowerSystemInput)
    if input.ev_config === nothing || vars.ev_charging === nothing
        return
    end

    ev = input.ev_config
    n_node = input.network.num_nodes
    hours = input.temporal.hours
    tres = input.temporal.resolution_hours > 0 ? input.temporal.resolution_hours : 1

    for ni in 1:n_node
        # Skip nodes with no EV fleet
        if ni > length(ev.num_vehicles) || ev.num_vehicles[ni] <= 0
            for t in 1:hours
                @constraint(model, vars.ev_charging[ni, t] <= 0, base_name = "ev_zero_charge_n$(ni)_$(t)")
                @constraint(model, vars.ev_v2g[ni, t] <= 0, base_name = "ev_zero_v2g_n$(ni)_$(t)")
                @constraint(model, vars.ev_soc[ni, t+1] <= 0, base_name = "ev_zero_soc_n$(ni)_$(t)")
                @constraint(model, vars.ev_loss[ni, t] <= 0, base_name = "ev_zero_loss_n$(ni)_$(t)")
            end
            @constraint(model, vars.ev_soc[ni, 1] == 0, base_name = "ev_soc_initial_n$(ni)")
            continue
        end

        # Initial SOC (node-level, no bus_df scaling needed)
        if length(ev.initial_soc) >= ni
            @constraint(model, vars.ev_soc[ni, 1] == ev.initial_soc[ni],
                base_name = "ev_soc_initial_n$(ni)")
        else
            default_soc = ev.target_soc * ev.battery_capacity_kwh * ev.num_vehicles[ni] / 1000.0
            @constraint(model, vars.ev_soc[ni, 1] == default_soc,
                base_name = "ev_soc_initial_n$(ni)")
        end

        for t in 1:hours
            # SOC dynamics (MWh): driving draws on the battery; the part the
            # fleet cannot supply is unserved driving (ev_loss). Powers are MW
            # over a step of tres hours.
            ev_demand = ev.driving_consumption_profile[t, ni]
            @constraint(model,
                vars.ev_soc[ni, t+1] == vars.ev_soc[ni, t]
                    + tres * (vars.ev_charging[ni, t] * ev.charge_efficiency
                              - vars.ev_v2g[ni, t] / ev.discharge_efficiency
                              - (ev_demand - vars.ev_loss[ni, t])),
                base_name = "ev_soc_dynamics_n$(ni)_$(t)")
            limit_above!(model, vars.ev_loss[ni, t], ev_demand, () -> "ev_loss_max_n$(ni)_$(t)")

            # Charging power limit
            max_charge = ev.max_charge_power_kw * ev.num_vehicles[ni] / 1000.0
            max_charge = max(max_charge, ev_demand * 2.0)
            limit_above!(model, vars.ev_charging[ni, t], max_charge,
                         () -> "ev_max_charge_n$(ni)_$(t)")

            # V2G discharge limit
            avail = size(ev.availability_profile, 1) >= t && size(ev.availability_profile, 2) >= ni ?
                ev.availability_profile[t, ni] : 1.0
            v2g_cap = ev.max_discharge_power_kw * ev.num_vehicles[ni] / 1000.0 * avail
            limit_above!(model, vars.ev_v2g[ni, t], v2g_cap, () -> "ev_max_v2g_n$(ni)_$(t)")

            # SOC bounds
            total_capacity_mwh = ev.battery_capacity_kwh * ev.num_vehicles[ni] / 1000.0
            limit_below!(model, vars.ev_soc[ni, t+1], ev.min_soc * total_capacity_mwh,
                         () -> "ev_soc_min_n$(ni)_$(t)")
            limit_above!(model, vars.ev_soc[ni, t+1], ev.max_soc * total_capacity_mwh,
                         () -> "ev_soc_max_n$(ni)_$(t)")

            # A vehicle that charges does not discharge: charging and V2G
            # share the fleet's chargers (EV-6)
            if max_charge > 0 && v2g_cap > 0
                add_shared_power_limit!(model, vars.ev_charging[ni, t], vars.ev_v2g[ni, t],
                    max_charge / v2g_cap, v2g_cap; base_name = "ev_power_n$(ni)_$(t)")
            end
        end

        # Cyclic SOC constraint: EV fleet must return to initial SOC at end of window
        @constraint(model, vars.ev_soc[ni, hours+1] == vars.ev_soc[ni, 1],
            base_name = "ev_soc_cyclic_n$(ni)")
    end
end

"""
    _copy_with_optimizer(model, input, what) -> Union{Tuple{Model, ReferenceMap}, Nothing}

`copy_model` of a built model with a fresh optimizer configured like the
original (log off). `nothing` (with a warning naming `what`) when the copy or
the optimizer fails.

`copy_model` warns (harmlessly) that it cannot copy the entries stashed in
`model.ext` (cost_expressions, temporal_resolution_hours); they are only read
on the original, so `ext` is emptied across the copy and restored.
"""
function _copy_with_optimizer(model, input::PowerSystemInput, what::String)
    saved_ext = copy(model.ext)
    empty!(model.ext)
    copied = try
        copy_model(model)
    catch e
        @warn "$(what): copy_model failed" exception=e
        nothing
    finally
        merge!(model.ext, saved_ext)
    end
    copied === nothing && return nothing
    new_model, reference_map = copied
    optimizer = try
        create_optimizer(
            solver_name=input.solver_name,
            threads=input.threads,
            time_limit=input.time_limit,
            gap=input.gap,
            verbose=false,
            solver_options=mode_solver_options(input),
        )
    catch e
        @warn "$(what): create_optimizer failed" exception=e
        return nothing
    end
    set_optimizer(new_model, optimizer;
                  add_bridges = needs_bridges(input.solver_name, input.power_flow_mode))
    set_optimize_hook(new_model, optimize_synced!)
    copy_thermal_limits!(new_model, model, reference_map)
    copy_contingency_limits!(new_model, model, reference_map)
    copy_battery_reserves!(new_model, model, reference_map)
    return new_model, reference_map
end

"""
    compute_n1_security_cost!(model, input::PowerSystemInput) -> Float64

Cost of N-1 security in a solved window: the objective with the N-1
constraints minus the objective of the same model solved without them
(`n1_security.compute_security_cost`). The model is copied (with everything
added to it after `create_power_system`, such as the primary-energy block and
user constraints) and the copy is re-solved with the N-1 shortfall and
overload slacks free of charge, which makes every N-1 constraint inactive
(all of them are soft). The original model and its solution are untouched.

Stores the value in `model.ext[:n1_security_cost]` and returns it, in
solver cost units; it also keeps the re-solve's solution
(`model.ext[:n1_security_resolve]`) so that `extract_solution` of a
rolling-horizon window values both solves over the committed steps only
([`n1_security_cost`](@ref)). Returns 0.0 when N-1 is off, the model has no
solution, or the re-solve fails (with a warning). Both solves stop at the
solver's gap, so in a MIP the difference is exact only up to that gap.
"""
function compute_n1_security_cost!(model, input::PowerSystemInput)
    model.ext[:n1_security_cost] = 0.0
    delete!(model.ext, :n1_security_resolve)
    input.n1_security_enabled || return 0.0
    has_values(model) || return 0.0
    ce = get(model.ext, :cost_expressions, Dict{Symbol, Any}())
    n1_cost = get(ce, :n1_security_shortfall_cost, nothing)
    (n1_cost === nothing || isempty(n1_cost.terms)) && return 0.0

    copied = _copy_with_optimizer(model, input, "N-1 security cost")
    copied === nothing && return 0.0
    new_model, reference_map = copied
    delete!(new_model.ext, :contingency_limits)     # without N-1 no limit is added
    # Without N-1 the flows are others, and so are their losses
    copy_line_losses!(new_model, model, reference_map)
    tres = input.temporal.resolution_hours > 0 ? input.temporal.resolution_hours : 1
    free = AffExpr(0.0)        # the N-1 penalty terms, in the original's variables
    for (v, c) in n1_cost.terms
        add_to_expression!(free, tres * c, v)
    end
    free_copy = AffExpr(0.0)
    for (v, c) in free.terms
        add_to_expression!(free_copy, c, reference_map[v])
    end
    @objective(new_model, Min, objective_function(new_model) - free_copy)
    try
        optimize!(new_model)
    catch e
        @warn "N-1 security cost: re-solve without N-1 threw" exception=e
        return 0.0
    end
    if !has_values(new_model)
        @warn "N-1 security cost: re-solve without N-1 found no solution " *
              "($(termination_status(new_model))); n1_security_cost left at 0"
        return 0.0
    end
    cost = objective_value(model) - end_level_cost(model) -
           (objective_value(new_model) - end_level_cost(model; val = v -> value(reference_map[v])))
    model.ext[:n1_security_cost] = cost
    model.ext[:n1_security_resolve] = (
        values = Dict{VariableRef, Float64}(v => value(reference_map[v])
                                            for v in all_variables(model)),
        free = free)
    return cost
end

"""
    end_level_cost(model; val = value) -> Float64

What the fuel tanks' end levels add to the solved window's objective
(`:pe_end_level_cost`, 0 without primary energy). It is no spending, so the
reported objective leaves it out; `val` gives a variable's value.
"""
function end_level_cost(model; val = value)
    ex = get(get(model.ext, :cost_expressions, Dict{Symbol, Any}()), :pe_end_level_cost, nothing)
    ex === nothing && return 0.0
    return sum(c * val(v) for (v, c) in ex.terms; init = 0.0)
end

"""
    n1_security_cost(model, committed = nothing) -> Float64

The window's cost of N-1 security computed by
[`compute_n1_security_cost!`](@ref) (0.0 when it did not run). With
`committed` (a [`CommittedSteps`](@ref)), the objectives with and without
N-1 are both valued over the committed steps, as `extract_solution` values
the window's objective, instead of the whole window.
"""
function n1_security_cost(model, committed = nothing; val = value)
    cost = Float64(get(model.ext, :n1_security_cost, 0.0))
    resolve = get(model.ext, :n1_security_resolve, nothing)
    (committed === nothing || resolve === nothing) && return cost
    obj = objective_function(model)
    without = committed_value(committed, obj - resolve.free;
                              val = v -> resolve.values[v])
    return committed_value(committed, obj; val = val) - without
end

"""
    tangent_lp(model, input) -> Union{Tuple{Model, ReferenceMap}, Nothing}

The solved LP that prices a solved conic model (the SOC and QC relaxations of
the AC-OPF): `model` with each second-order cone replaced by its tangent plane
at the solution, `t*⋅t - x*⋅x ≥ 0`. Every point of the cone is on that side of
the plane (the cone is its own dual), so the LP is a relaxation, and at the
solution the plane holds with the multipliers of the cone: the LP has the same
optimum, and its duals are duals of the conic model.

`nothing` (with a warning) when the LP does not solve, and for a model that has
other constraints than linear rows and second-order cones, or integers.
"""
function tangent_lp(model, input::PowerSystemInput)
    types = list_of_constraint_types(model)
    cone(S) = S <: MOI.SecondOrderCone || S <: MOI.RotatedSecondOrderCone
    any(((F, S),) -> cone(S), types) || return nothing
    all(((F, S),) -> cone(S) || (F in (VariableRef, AffExpr) &&
                                 !(S in (MOI.Integer, MOI.ZeroOne))), types) || return nothing

    saved_ext = copy(model.ext)     # see _copy_with_optimizer
    empty!(model.ext)
    lp, refs = try
        copy_model(model; filter_constraints = _is_linear)
    finally
        merge!(model.ext, saved_ext)
    end
    for (F, S) in types
        cone(S) || continue
        for c in all_constraints(model, F, S)
            f = constraint_object(c).func
            x = value.(f)
            # (t, x) with t ≥ |x|; rotated: (t, u, x) with 2tu ≥ |x|²
            y = S <: MOI.RotatedSecondOrderCone ? [x[2]; x[1]; -x[3:end]] : [x[1]; -x[2:end]]
            plane = AffExpr(0.0)
            for (e, a) in zip(f, y)
                plane.constant += a * e.constant
                for (v, k) in e.terms
                    add_to_expression!(plane, a * k, refs[v])
                end
            end
            @constraint(lp, plane >= 0, base_name = "tangent")
        end
    end
    set_optimizer(lp, create_optimizer(solver_name = input.solver_name, threads = input.threads,
                                       time_limit = input.time_limit, gap = input.gap,
                                       verbose = false, solver_options = input.solver_options);
                  add_bridges = needs_bridges(input.solver_name))
    set_optimize_hook(lp, optimize_synced!)
    optimize!(lp)
    if !has_duals(lp)
        @warn "Prices: the LP of the relaxation's tangent planes ended " *
              "$(termination_status(lp)); no prices for this window"
        return nothing
    end
    return lp, refs
end

"""
    price_model(model, input) -> Union{Function, Nothing}

What gives the dual of a row of a solved `model`: the model itself, or, when
its solver has no duals for a conic problem (Gurobi), its [`tangent_lp`](@ref).
`nothing` when neither does (a MIP), and for the year's mid-term schedule,
whose prices nothing reads.
"""
function price_model(model, input::PowerSystemInput)
    has_duals(model) && return dual
    input.mode == "mid_term_scheduling" && return nothing
    found = tangent_lp(model, input)
    found === nothing && return nothing
    refs = found[2]
    return con -> dual(refs[con])
end

# Prices [bus × hour] ($/MWh): the duals of the balance rows. The objective is
# scaled by the hours of a step, and so are they. The duals of the model
# itself (`dual`) are read from the solver in one call (`row_duals`)
function balance_prices(dual_of, vars::PowerSystemVariables, input::PowerSystemInput;
                        con_of = identity)
    prices = zeros(input.network.num_buses, input.temporal.hours)
    vars.balance_constraints === nothing && return prices
    tres = max(1.0, Float64(input.temporal.resolution_hours))
    at = collect(keys(vars.balance_constraints))
    rows = [con_of(vars.balance_constraints[bt]) for bt in at]
    duals = dual_of === dual ? row_duals(rows) : map(dual_of, rows)
    for (k, (b, t)) in enumerate(at)
        prices[b, t] = duals[k] / tres
    end
    return prices
end

"""
    recover_uc_duals_via_copy(model, vars::PowerSystemVariables, input::PowerSystemInput) -> Union{Matrix{Float64}, Nothing}

Recover locational marginal prices from a UC (MIP) solution without
mutating the original model.

Modifying the solved model itself (unsetting the binaries) discards its
solution, so the rounded commitment could not be read back and
``extract_solution`` failed afterwards (``OptimizeNotCalled``). This
takes a fresh ``copy_model`` of the MIP, attaches a clean
optimizer, fixes ``gen_status`` to the rounded MIP values on the copy,
solves it as an LP, and reads the balance-constraint duals there.

Returns the recovered price matrix ``[n_bus × hours]`` in USD/MWh, or
``nothing`` if recovery isn't applicable (model isn't UC, has no
solution, or the LP re-solve failed). The caller is responsible for
overriding ``result.prices`` with the returned matrix.

Cost: ~1× MIP memory during the LP solve (the copy lives only inside
this call), plus the time of the LP itself — typically a fraction of
the MIP solve since the integers are fixed.
"""
function recover_uc_duals_via_copy(
    model, vars::PowerSystemVariables, input::PowerSystemInput,
)
    if vars.gen_status === nothing
        # Not UC — the original LP path already populated prices.
        return nothing
    end
    if !has_values(model)
        return nothing
    end

    n_gen = length(input.generators)
    n_bus = input.network.num_buses
    hours = input.temporal.hours

    # Snapshot the optimal commitment values from the MIP BEFORE the
    # copy so we read from the still-solved original. Rounding scrubs
    # solver floating-point noise (``0.0 ± 1e-9``) that would otherwise
    # make ``fix`` reject the value as infeasible.
    status_vals = Array{Float64}(undef, n_gen, n_bus, hours)
    fill!(status_vals, 0.0)
    for g in 1:n_gen
        for b in committed_buses(input.generators[g], vars.buses_of_gen[g]), t in 1:hours
            status_vals[g, b, t] = round(value(vars.gen_status[g, b, t]))
        end
    end

    # Clone the model + attach a fresh optimizer built with the same
    # config the MIP used. The ``ReferenceMap`` translates the original
    # variable / constraint handles into their copies — both ``gen_status``
    # (for fix) and ``balance_constraints`` (for dual lookup) live on the
    # original.
    conv_on = get(model.ext, :converter_commitment, VariableRef[])
    conv_vals = [round(value(v)) for v in conv_on]

    copied = _copy_with_optimizer(model, input, "UC dual recovery (copy)")
    copied === nothing && return nothing
    new_model, reference_map = copied
    for (v, val) in zip(conv_on, conv_vals)
        new_v = reference_map[v]
        is_binary(new_v) && unset_binary(new_v)
        fix(new_v, val; force=true)
    end

    # On the copy: relax ``gen_status`` to continuous and pin to MIP
    # incumbent values. The original model is untouched.
    for g in 1:n_gen
        for b in committed_buses(input.generators[g], vars.buses_of_gen[g]), t in 1:hours
            new_v = reference_map[vars.gen_status[g, b, t]]
            if is_binary(new_v)
                unset_binary(new_v)
            end
            # clustered units (integer units online)
            is_integer(new_v) && unset_integer(new_v)
            fix(new_v, status_vals[g, b, t]; force=true)
        end
    end

    try
        optimize!(new_model)
    catch e
        @warn "UC dual recovery (copy): LP re-solve threw" exception=e
        return nothing
    end

    # An AC relaxation is still conic with the commitment fixed
    priced = price_model(new_model, input)
    if priced === nothing
        @warn "UC dual recovery (copy): LP duals not available after re-solve"
        return nothing
    end
    prices = balance_prices(priced, vars, input; con_of = con -> reference_map[con])

    @info "UC dual recovery (copy): recovered LMPs for $(n_bus)×$(hours) cells"
    return prices
end

"""
    extract_solution(model, vars::PowerSystemVariables, input::PowerSystemInput;
                     committed = nothing, solution = nothing) -> PowerSystemResult

Extract solution values from solved model.

Returns a PowerSystemResult containing all solution values, metrics, and optional
dual prices (if the model is LP or has been fixed and resolved as LP).

Time-series arrays are per-step rates: MW for power, tCO2/h for
`co2_emissions`. The scalar totals (`total_generation`, `total_demand`,
`total_curtailment`, `load_shed_total` in MWh; `total_co2` in tCO2) are
energy/mass over the window: the rates summed over steps × `resolution_hours`.

With `committed` (a [`CommittedSteps`](@ref) of a rolling-horizon window),
the objective, the scalar totals and the cost breakdown cover only the
window's first `committed.keep` steps; the arrays still span the window.
`solution` is the [`SolvedValues`](@ref) of the solved model when the caller
has read it already.
"""
function extract_solution(model, vars::PowerSystemVariables, input::PowerSystemInput;
                          committed = nothing, solution = nothing)
    status = termination_status(model)
    solved = has_values(model)
    # Every variable's value, read from the solver once
    val = !solved ? value : solution === nothing ? SolvedValues(model) : solution
    obj = !solved ? NaN :
        committed === nothing ? objective_value(model) - end_level_cost(model; val = val) :
        committed_objective(committed, model; val = val)
    solve_t = solve_time(model)

    n_gen = length(input.generators)
    n_bat = length(input.batteries)
    n_bus = input.network.num_buses
    n_node = input.network.num_nodes
    b2n = input.network.bus_to_node
    hours = input.temporal.hours

    # What gives the rows' duals (`price_model`), if anything does
    priced = nothing

    # Extract values (with default for infeasible)
    # SparseAxisArray variables must be manually converted to dense arrays
    if solved
        # Generator output — sparse to dense
        gen_out = zeros(n_gen, n_bus, hours)
        for g in 1:n_gen, b in vars.buses_of_gen[g], t in 1:hours
            gen_out[g, b, t] = val(vars.gen_output[g, b, t])
        end

        # Generator status and startup — sparse to dense. Only committed
        # units have them (0 for a variable renewable: no on/off decision).
        gen_stat = nothing
        if vars.gen_status !== nothing
            gen_stat = zeros(n_gen, n_bus, hours)
            for g in 1:n_gen, b in committed_buses(input.generators[g], vars.buses_of_gen[g]),
                    t in 1:hours
                gen_stat[g, b, t] = val(vars.gen_status[g, b, t])
            end
        end

        gen_start = nothing
        if vars.gen_startup !== nothing
            gen_start = zeros(n_gen, n_bus, hours)
            for g in 1:n_gen, b in committed_buses(input.generators[g], vars.buses_of_gen[g]),
                    t in 1:hours
                gen_start[g, b, t] = val(vars.gen_startup[g, b, t])
            end
        end

        # Generator shutdown — sparse to dense (currently always nothing)
        gen_shut = nothing
        if vars.gen_shutdown !== nothing
            gen_shut = zeros(n_gen, n_bus, hours)
            for g in 1:n_gen, b in vars.buses_of_gen[g], t in 1:hours
                gen_shut[g, b, t] = val(vars.gen_shutdown[g, b, t])
            end
        end

        # Expand node-level results to bus-level for backward compatibility.
        # DISTRIBUTE (not copy) the node value uniformly across the node's
        # buses, so that summing buses back to the node — done both by
        # `total_curt = sum(curt)` below and by the Python
        # `_aggregate_buses_to_nodes(..., "sum")` — recovers the original node
        # value. A plain copy inflates the total by the number of buses per
        # node (e.g. ~40× for a 398-bus / 10-node network).
        buses_per_node = zeros(Int, n_node)
        for b in 1:n_bus
            buses_per_node[b2n[b]] += 1
        end
        curt_node = node_hour_values(vars.curtailment, n_node, hours, val)
        curt = zeros(n_bus, hours)
        for b in 1:n_bus
            curt[b, :] = curt_node[b2n[b], :] ./ max(buses_per_node[b2n[b]], 1)
        end

        # Battery variables — sparse to dense
        if n_bat > 0
            b_charge = zeros(n_bat, n_bus, hours)
            b_discharge = zeros(n_bat, n_bus, hours)
            b_soc = zeros(n_bat, n_bus, hours + 1)
            for bi in 1:n_bat, b in vars.buses_of_bat[bi]
                for t in 1:hours
                    b_charge[bi, b, t] = val(vars.bat_charge[bi, b, t])
                    b_discharge[bi, b, t] = val(vars.bat_discharge[bi, b, t])
                end
                for t in 1:(hours+1)
                    b_soc[bi, b, t] = val(vars.bat_soc[bi, b, t])
                end
            end
        else
            b_charge = zeros(0, n_bus, hours)
            b_discharge = zeros(0, n_bus, hours)
            b_soc = zeros(0, n_bus, hours)
        end

        # load_shed is per-bus natively (B2 refactor); extract directly.
        ls = val.(vars.load_shed)
        # Expand co2, reserves to bus-level (still node-level vars)

        # co2: same distribute-don't-copy treatment as curtailment above —
        # node-level emissions split uniformly across the node's buses so the
        # downstream bus→node sum recovers the true node total (a plain copy
        # would inflate it by buses-per-node).
        co2_node = vars.co2_emissions !== nothing ? val.(vars.co2_emissions) : zeros(n_node, hours)
        co2_em = zeros(n_bus, hours)
        for b in 1:n_bus
            co2_em[b, :] = co2_node[b2n[b], :] ./ max(buses_per_node[b2n[b]], 1)
        end

        v_angle = zeros(n_bus, hours)     # filled from the flows below

        res_static_node = node_hour_values(vars.reserve_static, n_node, hours, val)
        res_dynamic_node = node_hour_values(vars.reserve_dynamic, n_node, hours, val)
        res_static_loss_node = node_hour_values(vars.reserve_static_loss, n_node, hours, val)
        res_dynamic_loss_node = node_hour_values(vars.reserve_dynamic_loss, n_node, hours, val)
        res_static = zeros(n_bus, hours)
        res_dynamic = zeros(n_bus, hours)
        res_static_loss = zeros(n_bus, hours)
        res_dynamic_loss = zeros(n_bus, hours)
        for b in 1:n_bus
            df = input.network.buses[b].demand_fraction
            res_static[b, :] = res_static_node[b2n[b], :] .* df
            res_dynamic[b, :] = res_dynamic_node[b2n[b], :] .* df
            res_static_loss[b, :] = res_static_loss_node[b2n[b], :] .* df
            res_dynamic_loss[b, :] = res_dynamic_loss_node[b2n[b], :] .* df
        end

        # Prices: the duals of the balance rows, NaN when nothing gives them
        # (a MIP; its caller has recover_uc_duals_via_copy).
        # The objective is `temporal_resolution_hours × energy_costs`, so raw duals
        # are scaled by tres.  Divide by tres to get actual $/MWh prices.
        priced = price_model(model, input)
        prices = priced === nothing ? fill(NaN, n_bus, hours) :
                 balance_prices(priced, vars, input)
    else
        gen_out = zeros(n_gen, n_bus, hours)
        gen_stat = nothing
        gen_start = nothing
        gen_shut = nothing
        curt = zeros(n_bus, hours)
        b_charge = zeros(max(1, n_bat), n_bus, hours)
        b_discharge = zeros(max(1, n_bat), n_bus, hours)
        b_soc = zeros(max(1, n_bat), n_bus, hours)
        ls = zeros(n_bus, hours)
        co2_em = zeros(n_bus, hours)
        v_angle = zeros(n_bus, hours)
        res_static = zeros(n_bus, hours)
        res_dynamic = zeros(n_bus, hours)
        res_static_loss = zeros(n_bus, hours)
        res_dynamic_loss = zeros(n_bus, hours)
        prices = zeros(n_bus, hours)
    end

    # Calculate metrics. The arrays are per-step rates (MW, tCO2/h); each
    # step lasts `tres` hours, so energy and mass totals are sum × tres
    # (MWh, tCO2), whatever the temporal resolution.
    tres_tot = Float64(input.temporal.resolution_hours > 0 ? input.temporal.resolution_hours : 1)
    kept = committed === nothing ? (1:hours) : (1:committed.keep)
    total_gen = sum(@view gen_out[:, :, kept]) * tres_tot
    total_demand = sum(@view input.demand[kept, :]) * tres_tot
    total_curt = sum(@view curt[:, kept]) * tres_tot
    total_ls = sum(@view ls[:, kept]) * tres_tot
    # Transmission losses of the DC loss model (0 when lossless; the AC
    # formulations' come with their flows below), per bus:
    # half of each line's loss at each end, as the bus balances take it
    total_losses = 0.0
    bus_losses = nothing
    if vars.line_losses !== nothing && solved
        bus_losses = zeros(n_bus, hours)
        for ((i, j), lines) in vars.pair_lines, ℓ in lines
            vars.line_losses[ℓ] === nothing && continue
            lv = loss_value.(vars.line_losses[ℓ], val)
            @views bus_losses[i, :] .+= 0.5 .* lv
            @views bus_losses[j, :] .+= 0.5 .* lv
        end
        total_losses = sum(@view bus_losses[:, kept]) * tres_tot
    end

    # RE share: renewable over total generation (is_renewable_unit)
    re_gen = 0.0
    for g in 1:n_gen
        if is_renewable_unit(input.generators[g])
            re_gen += sum(@view gen_out[g, :, kept]) * tres_tot
        end
    end
    re_pen = total_gen > 0 ? re_gen / total_gen : 0.0

    # CO2 emissions (using fuel_co2 factors if available)
    total_co2 = 0.0
    for g in 1:n_gen, b in 1:size(gen_out, 2)
        co2_factor = co2_per_mwh(input, input.generators[g], b)
        co2_factor == 0.0 && continue
        total_co2 += sum(@view gen_out[g, b, kept]) * co2_factor * tres_tot
    end

    # Per-line power flow values. The AC formulations have no flow
    # variables: their flows and losses come from the voltages
    pf_by_line = nothing
    pair_lines = vars.pair_lines
    if solved && vars.power_flow_by_line !== nothing
        pf_by_line = [val.(pf_var) for pf_var in vars.power_flow_by_line]
    elseif solved && vars.acopf_vars !== nothing
        ac_lines, pf_by_line, ac_losses = extract_acopf_flows(vars.acopf_vars)
        pair_lines = Dict{Tuple{Int,Int}, Vector{Int}}()
        bus_losses = zeros(n_bus, hours)
        for (ℓ, (i, j)) in enumerate(ac_lines)
            push!(get!(pair_lines, (i, j), Int[]), ℓ)
            @views bus_losses[i, :] .+= 0.5 .* ac_losses[ℓ]
            @views bus_losses[j, :] .+= 0.5 .* ac_losses[ℓ]
        end
        total_losses = sum(@view bus_losses[:, kept]) * tres_tot
    end

    # Bus voltage angles of the DC flow, from its flows (it has no angle
    # variables)
    if pf_by_line !== nothing && vars.angle_network !== nothing
        v_angle = dc_voltage_angles(vars.angle_network, pf_by_line, size(v_angle, 1))
    end

    # Bus-pair flows: sum of every branch between the pair (parallel lines)
    pf = Dict{Tuple{Int,Int}, Vector{Float64}}()
    if pf_by_line !== nothing
        for (key, lines) in pair_lines
            pf[key] = sum(pf_by_line[ℓ] for ℓ in lines)
        end
    end

    # Battery spillage
    spillage_out = nothing
    if solved && vars.bat_spillage !== nothing
        spillage_out = zeros(n_bat, n_bus, hours)
        # A battery has these variables at its own buses only
        for bi in 1:n_bat, b in vars.buses_of_bat[bi], t in 1:hours
            if vars.bat_spillage[bi, b, t] !== nothing
                spillage_out[bi, b, t] = val(vars.bat_spillage[bi, b, t])
            end
        end
    end

    # EV variables
    ev_charge_out = nothing
    ev_v2g_out = nothing
    ev_soc_out = nothing
    ev_loss_out = nothing
    if solved && vars.ev_charging !== nothing
        ev_charge_out = val.(vars.ev_charging)
        ev_v2g_out = val.(vars.ev_v2g)
        # ev_soc has hours+1 columns, take first `hours` for consistency
        ev_soc_full = val.(vars.ev_soc)
        ev_soc_out = ev_soc_full[:, 1:hours]
        ev_loss_out = val.(vars.ev_loss)
    end

    # Loss of inertia
    loi_out = nothing
    if solved && vars.loss_of_inertia !== nothing
        loi_out = val.(vars.loss_of_inertia)
    end

    # Reservoir hydroelectric results — sparse to dense, zero where a
    # (generator, bus) has no such variable (reservoir_variables)
    res_level_out = nothing
    res_spillage_out = nothing
    res_pump_out = nothing
    if solved && vars.reservoir_level !== nothing
        res_level_out = zeros(n_gen, n_bus, hours + 1)
        res_spillage_out = zeros(n_gen, n_bus, hours)
        res_pump_out = zeros(n_gen, n_bus, hours)
        for (out, v) in ((res_level_out, vars.reservoir_level),
                         (res_spillage_out, vars.reservoir_spillage),
                         (res_pump_out, vars.reservoir_pump))
            for (gbt, x) in v.data
                out[gbt...] = val(x)
            end
        end
    end

    # ── N-1 security duals extraction ──
    n1_gen_duals = nothing
    n1_trans_duals = nothing
    n1_binding = nothing
    n1_cost = 0.0

    if priced !== nothing && input.n1_security_enabled
        binding_names = String[]

        # Generation N-1 duals: preventive, SCOPF or corrective constraint
        if input.n1_generation_enabled
            gen_duals = zeros(hours)
            prefix = !input.n1_scopf_enabled ? "n1_gen_reserve_system" :
                     input.n1_corrective_enabled ? "n1_corrective_gen" : "scopf_n1_gen_reserve"
            # One constraint per system (_add_gen_n1!): the step's dual is
            # their sum
            n_sys = length(reserve_node_groups(input))
            for t in 1:hours
                names = n_sys == 1 ? ["$(prefix)_t$(t)"] :
                    ["$(prefix)_s$(k)_t$(t)" for k in 1:n_sys]
                # A row whose batteries' energy was written on demand is
                # there twice (write_battery_reserves!): its dual is the sum
                for cname in names
                    try
                        cons = [con for con in (constraint_by_name(model, cname),
                                                constraint_by_name(model, cname * STORED_ROW))
                                if con !== nothing]
                        if !isempty(cons)
                            d = sum(priced, cons)
                            gen_duals[t] += d
                            if abs(d) > 1e-6 && !(cname in binding_names)
                                push!(binding_names, cname)
                            end
                        end
                    catch
                    end
                end
            end
            if any(abs.(gen_duals) .> 1e-6)
                n1_gen_duals = gen_duals
            end
        end

        # Transmission SCOPF duals (scopf_line*_outage*_t*_pos/neg), by
        # (line, outage, ±1). A limit the solve left out has dual 0.
        limits = get(model.ext, :contingency_limits, nothing)
        if limits isa ContingencyLimits
            trans_duals = Dict{Tuple{Int,Int,Int}, Vector{Float64}}()
            for (l, k, t, dir) in sort!(collect(keys(limits.rows)); by = r -> (r[2], r[1], r[3], r[4]))
                d = priced(limits.rows[(l, k, t, dir)])
                abs(d) > 1e-6 || continue
                if !haskey(trans_duals, (l, k, 1))
                    trans_duals[(l, k, 1)] = zeros(hours)
                    trans_duals[(l, k, -1)] = zeros(hours)
                    push!(binding_names, "scopf_line$(l)_outage$(k)")
                end
                trans_duals[(l, k, dir)][t] = d
            end
            isempty(trans_duals) || (n1_trans_duals = trans_duals)
        end

        n1_binding = isempty(binding_names) ? nothing : binding_names
    end
    # Objective with N-1 minus without, over the committed steps
    # (compute_n1_security_cost!; 0 when not run)
    n1_cost = n1_security_cost(model, committed; val = val)

    # ── Extract granular cost breakdown ──
    cost_bd = nothing
    if solved && haskey(model.ext, :cost_expressions)
        ce = model.ext[:cost_expressions]
        tres = get(model.ext, :temporal_resolution_hours, 1.0)
        _v(sym, is_energy=true) = try
            ex = get(ce, sym, AffExpr(0.0))
            raw = committed === nothing ? val(ex) : committed_value(committed, ex; val = val)
            is_energy ? raw * tres : raw
        catch
            0.0
        end
        cost_bd = CostBreakdown(
            _v(:fuel_cost),
            _v(:fixed_om_cost, false),
            _v(:maintenance_cost),
            _v(:startup_cost, false),
            _v(:battery_maintenance_cost),
            _v(:battery_degradation_cost),
            _v(:load_shedding_cost),
            _v(:curtailment_cost),
            _v(:reserve_static_cost),
            _v(:reserve_dynamic_cost),
            _v(:co2_emission_cost),
            _v(:fre_penetration_cost),
            _v(:inertia_cost),
            _v(:soc_violation_cost),
            _v(:v2g_compensation),
            _v(:electrolyzer_cost),
            _v(:converter_cost),
            _v(:spillage_cost),
            _v(:reservoir_spillage_cost),
            _v(:demand_shift_cost),
            _v(:rooftop_curtailment_cost),
            # PrimaryEnergy sub-costs. NOT scaled by tres — the PE objective
            # is built per-period/per-hour and already in solver units for the window.
            _v(:pe_supply_cost, false),
            _v(:pe_loss_cost, false),
            _v(:pe_excess_cost, false),
            _v(:pe_transport_cost, false),
            _v(:pe_investment_cost, false),
            _v(:pe_electrolyzer_cost, false),
            # N-1 reliability-shortfall: same $/MWh scale as load shed (× tres).
            _v(:n1_security_shortfall_cost),
            _v(:line_flow_cost),
            _v(:operating_budget_excess, false),
            _v(:operating_budget_penalty, false),
            _v(:re_growth_cap_cost, false),
            obj,
        )
    end

    # ACOPF AC-side outputs: filled only when an acopf_* formulation ran;
    # nothing otherwise so DC runs stay zero-cost.
    vm_out = nothing
    qgen_out = nothing
    if vars.acopf_vars !== nothing
        n_bus = input.network.num_buses
        # The AC formulation's own angles (none in the W-space relaxations)
        vm_out, v_angle = extract_acopf_voltages(vars.acopf_vars, n_bus, hours)
        qgen_out = extract_acopf_reactive_gen(vars.acopf_vars, n_gen, n_bus, hours)
    end

    # Electrolyzers: power drawn and hydrogen produced (electrolyzer × bus × hour)
    elz_power_out = nothing
    elz_h2_out = nothing
    if solved && vars.electrolyzer_power !== nothing
        elz_power_out = val.(vars.electrolyzer_power)
        elz_h2_out = zeros(size(elz_power_out))
        for (e, ec) in enumerate(input.electrolyzers), b in 1:size(elz_power_out, 2)
            b <= length(ec.eff_at_rated) || continue
            elz_h2_out[e, b, :] .= elz_power_out[e, b, :] .* electrolyzer_h2_per_mwh(ec, b)
        end
    end

    return PowerSystemResult(
        status, obj, solve_t,
        gen_out, gen_stat, gen_start, gen_shut,
        curt, total_curt,
        b_charge, b_discharge, b_soc,
        pf, pf_by_line, v_angle, vm_out, qgen_out,
        res_static, res_dynamic, res_static_loss, res_dynamic_loss,
        ls, co2_em,
        prices,
        total_gen, total_demand, total_losses,
        re_pen, total_co2, total_ls,
        spillage_out,
        ev_charge_out, ev_v2g_out, ev_soc_out, ev_loss_out,
        loi_out,
        res_level_out, res_spillage_out, res_pump_out,
        n1_gen_duals, n1_trans_duals, n1_binding, n1_cost,
        cost_bd,
        elz_power_out, elz_h2_out,
        bus_losses,
    )
end
