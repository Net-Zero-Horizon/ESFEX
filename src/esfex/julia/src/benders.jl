"""
benders.jl - Benders decomposition of the master problem

Splits the monolithic capacity expansion problem (`create_master_problem`)
into:
- Master: the investment decisions, one recourse variable θ[y, d] per day of
  each year and each day's share of the year's annual rows
  (`create_benders_master`)
- Subproblems: one LP per day of each year, the day's block of the
  monolithic master (`add_year_days!`) with its part of the year's annual
  rows (the curtailment limit, the CO2 budget, the RE target and growth
  cap), on copies of the master's capacities in service that year
  (`create_benders_day_subproblem`)

Every subproblem is built once. Each iteration:
1. solve the master → plan, θ; lower bound = its objective
2. the point x* the days are solved at: the master's plan or, once there
   is an upper bound, a plan inside the level set of the master, the plans
   it prices at most BENDERS_LEVEL of the way from the lower bound to the
   upper one (`benders_level_point!`)
3. fix every day's copies to x* and solve the day → Q_y,d; upper bound =
   first-stage cost(x*) + Σ_y discount_y × Σ_d Q_y,d
4. one cut per day from the duals π of the fixed copies:
   θ[y, d] ≥ Q_y,d + Σ_c π_c × (x_c − x*_c)
5. stop when (upper − lower) / |upper| < tolerance

The loop is the regularised Benders decomposition of Pecci and Jenkins
(2025, "Regularized Benders decomposition for high performance capacity
expansion models", as in MacroEnergySolvers.jl): subproblems that are always
feasible, one cut per subproblem and iteration, and the level-set point.
The days are subproblems of their own as GenX's subperiods are (Jacobson et
al. 2024, "A computationally efficient Benders decomposition for energy
systems planning problems with detailed operations and time-coupling
constraints"): what couples the days of a year, its annual rows, the master
shares out among them (`add_benders_day_shares!`, their budgeting
variables). Nothing else joins two days: storage, fuel tanks and reservoirs
close their balance within the day, as in the monolithic master.

A subproblem is feasible at every plan: what a plan cannot meet is priced, as
in the monolithic master (load shed, RE shortfall, curtailment above the
annual limit, CO2 above the budget).
"""

# =============================================================================
# Constants
# =============================================================================

# Level-set regularisation: the subproblems are solved at a plan the master
# prices at most this share of the way from the lower bound to the upper one
const BENDERS_LEVEL = 0.5

# Per solver: the parameters of an interior point without crossover. Its
# solution of a problem without objective is a point inside the feasible
# set, not a vertex of it (`benders_level_point!`)
const BENDERS_INTERIOR_PARAMS = Dict{String, Vector{Pair{String, Any}}}(
    "HiGHS" => ["solver" => "ipx", "run_crossover" => "off"],
    "Gurobi" => ["Method" => 2, "Crossover" => 0],
)

# Largest size ($) a row of the Benders master is written at
# (`benders_row_unit`)
const BENDERS_ROW_SIZE = 1.0e6

"""
    benders_row_unit(size) -> Float64

\$ per unit of a row of the Benders master that holds costs of the order of
`size` \$ (a cut, the level row): 1 up to `BENDERS_ROW_SIZE`, and above it
what brings the row down to that size. In double precision a row of 10¹⁰ \$
leaves a rounding residual of 10⁻⁵, above the 10⁻⁷ that HiGHS asks of a row
when the objective is zero (the level problem, `benders_level_point!`), and
the solve ends without a status; at 10⁶ the residual is 10⁻⁹. A row is not
divided by more than that needs: HiGHS drops the coefficients that fall
below 10⁻⁹.
"""
benders_row_unit(size::Real) = max(abs(size) / BENDERS_ROW_SIZE, 1.0)

# Time limit (s) of a master solve, below `solver.time_limit`: a master that
# reaches it without a plan is solved again with `solver.time_limit`, and so
# are the later ones
const BENDERS_MASTER_TIME_LIMIT = 600.0

# Least battery-technology power (MW) the subproblems see at every site where
# one can be built (`benders_copy_floor`), so that their duals price a
# battery there; the energy is this × the technology's minimum duration
const BENDERS_BATTERY_FLOOR = 1e-4

# =============================================================================
# Types
# =============================================================================

"""
A master quantity a subproblem reads: `copy`, the variable that stands
for it in the subproblem, is fixed at each solve to the plan's value of
`master`, the master's variable, and to `floor` at least
(`fix_benders_copies!`). `key` says what it is: a capacity state of the year
(`add_capacity_states!`: `(:tech, y, t, s)`, `(:bat_tech_power, y, bt, s)`,
`(:bat_tech_energy, y, bt, s)`, `(:transfer, y, i, j)`, `(:reservoir, y, g, b)`,
`(:converter, y, kind, c)`, `(:fuel, y, k)`), the life-extended MW of an
existing unit (`(:gen_life, y, g, b)`, `(:bat_life, y, bi, b)`), system
`s`'s renewable generation over its demand in year `y`
(`(:re_ratio, y, s)`, growth cap only) or the day's share of annual row
`row` of system or budget group `i` (`(:day_share, row, y, i)`,
`add_benders_day_shares!`).
"""
struct BendersCopy
    key::Tuple
    copy::VariableRef
    master::VariableRef
    floor::Float64
end

"""
The subproblem of days of one year (`create_benders_subproblem`; of one
day in the decomposition, `create_benders_day_subproblem`): its `model`,
what the log calls it (`label`), the year's input (its fuel prices,
`year_master_input`), the master's variables with the year's `copies` in
their place (`vars`), the optimizer each solve sends the model to, and each
system's renewable and total generation over its days (MWh/year).
"""
struct BendersSubproblem
    model::Model
    label::String
    year_idx::Int
    input::MasterProblemInput
    vars::MasterProblemVariables
    copies::Vector{BendersCopy}
    optimizer::Any
    add_bridges::Bool
    re_energy::Vector{AffExpr}
    re_generation::Vector{AffExpr}
end

"""A Benders optimality cut: `θ ≥ intercept + Σ gradient × master variable`."""
struct BendersCut
    intercept::Float64
    gradient::Vector{Tuple{VariableRef, Float64}}
end

"""
    benders_copy_floor(input, key) -> Float64

Least value a subproblem fixes the copy of `key` at:
`BENDERS_BATTERY_FLOOR` MW for the power of a battery technology at a site,
that × its minimum duration (at least 1 h) for its energy, none for a day's
share of an annual row (it takes either sign) and 0 for anything else. With no battery at a site, its charge, discharge and level are all
fixed at 0 and the price of its stored energy is free: the solver may then
value a MW of power alone at the value of lost load in every step, a valid
but useless cut (Cuba: the master moved a battery it had already paid for to
such a bus each iteration and the lower bound never moved). With a sliver of
battery the level is free to move and the duals price power and energy as
the battery can use them. A battery never raises a day's cost, and this one
changes it by at most its tiny energy.
"""
function benders_copy_floor(input::MasterProblemInput, key::Tuple)
    key[1] === :day_share && return -Inf
    key[1] === :bat_tech_power && return BENDERS_BATTERY_FLOOR
    key[1] === :bat_tech_energy || return 0.0
    return BENDERS_BATTERY_FLOOR *
           max(input.battery_technologies[key[3]].min_duration_hours, 1.0)
end

# =============================================================================
# The growth cap's shares
# =============================================================================

"""
    benders_re_capped(input, s) -> Bool

Whether system `s`'s RE growth cap is active (its `max_re_increment` < 1,
`master_systems`): each year's renewable generation of the system (over its
demand, `re_energy_ratio`) is then a master variable, which the next year's
cap is measured from (`create_benders_subproblem`).
"""
benders_re_capped(input::MasterProblemInput, s::Int) =
    master_systems(input)[s].max_re_increment < 1.0

"""
    benders_year_demand(input, y_idx, days; weights) -> Vector{Float64}

Demand of each system (`master_systems`) over year `y_idx`'s days (first
steps `days`, each standing for `weights` days of the year), scaled to the
year (MWh/year), as the monolithic master sums it for the RE target
(`add_day_re!`).
"""
function benders_year_demand(input::MasterProblemInput, y_idx::Int, days::Vector{Int};
        weights::Vector{Float64} = benders_day_weights(input, length(days)))
    timesteps_per_day = 24 ÷ input.temporal_resolution_hours
    out = zeros(length(master_systems(input)))
    for (k, start_hour) in enumerate(days)
        end_hour = min(start_hour + timesteps_per_day - 1, size(input.base_demand, 1))
        end_hour >= start_hour || continue
        out .+= benders_day_scale(input, weights[k]) .*
                system_day_demand(input, y_idx, start_hour, end_hour - start_hour + 1)
    end
    return out
end

"""
    benders_re_share_years(input, rep_days_by_year) -> Set{Tuple{Int,Int}}

`(system, year)` whose renewable generation the next year's growth cap is
measured from: with a growth cap, every year but the last in which the
system has demand. The master's `re_energy_ratio` of the other pairs is
fixed to 0.
"""
function benders_re_share_years(input::MasterProblemInput,
                                rep_days_by_year::Dict{Int, Vector{Int}})
    out = Set{Tuple{Int,Int}}()
    capped = [benders_re_capped(input, s) for s in eachindex(master_systems(input))]
    any(capped) || return out
    num_years = length(input.years)
    for y_idx in 1:(num_years - 1)
        days = get(rep_days_by_year, y_idx, Int[])
        # Only whether the system has demand: any weights do
        demand = benders_year_demand(input, y_idx, days; weights = ones(length(days)))
        for s in eachindex(demand)
            demand[s] > 0 && capped[s] && push!(out, (s, y_idx))
        end
    end
    return out
end

# =============================================================================
# Benders Master Problem (investment only)
# =============================================================================

"""
    benders_day_plan(input) -> (days_by_year, weights, num_rep)

The days the subproblems model, as the monolithic master has them
(`master_day_plan`): the first step of each day of each year (the same days
of the year for every year: the representative days, then the critical
days), the days of the year each stands for, and the number of
representative days among them.
"""
function benders_day_plan(input::MasterProblemInput)
    offsets, weights, num_rep = master_day_plan(input)
    days = Dict{Int, Vector{Int}}(y_idx => master_rep_days(input, y_idx; offsets)
                                  for y_idx in eachindex(input.years))
    return days, weights, num_rep
end

"""
    benders_rep_days(input) -> Dict{Int, Vector{Int}}

First step of each day of each year the subproblems model
(`benders_day_plan`).
"""
benders_rep_days(input::MasterProblemInput) = first(benders_day_plan(input))

"""
    benders_day_weights(input, ndays) -> Vector{Float64}

Days of the year each of the `ndays` days of a subproblem stands for
(`master_day_plan`); the year's days shared equally when `ndays` is not the
number of days of the plan (a subproblem built for other days).
"""
function benders_day_weights(input::MasterProblemInput, ndays::Integer)
    weights = master_day_plan(input)[2]
    length(weights) == ndays && return weights
    return fill(master_fuel_day_scale(input, ndays), ndays)
end

"""
    benders_day_scale(input, weight) -> Float64

Factor from a day's per-step quantities to the year: the step length times
the days of the year the day stands for (`weight`).
"""
benders_day_scale(input::MasterProblemInput, weight::Real) =
    max(1.0, input.temporal_resolution_hours) * weight

"""
    benders_cap_exemption(input, targets, rep_days_by_year, weights) -> Dict{Int, Vector{Float64}}

Each year's `re_cap_exemption` over its days (each standing for `weights`
days of the year), as the monolithic master computes it: the share of the
existing renewables' energy a subproblem may curtail beyond the curtailment
limit.
"""
function benders_cap_exemption(input::MasterProblemInput,
                               targets::Dict{Tuple{Int,Int}, Float64},
                               rep_days_by_year::Dict{Int, Vector{Int}},
                               weights::Vector{Float64})
    timesteps_per_day = 24 ÷ input.temporal_resolution_hours
    out = Dict{Int, Vector{Float64}}()
    prev_floor = nothing
    for y_idx in sort(collect(keys(rep_days_by_year)))
        days = rep_days_by_year[y_idx]
        isempty(days) && continue
        periods = [(h, min(h + timesteps_per_day - 1, size(input.base_demand, 1)) - h + 1,
                    benders_day_scale(input, weights[k])) for (k, h) in enumerate(days)]
        out[y_idx], prev_floor = re_cap_exemption(input, targets, y_idx, periods, prev_floor)
    end
    return out
end

"""
    create_benders_master(input; day_plan=benders_day_plan(input))

Investment-only master: the variables, capacity states
(`add_capacity_states!`), investment constraints and objective of the
monolithic master (`create_master_problem` without its representative days),
plus one recourse variable `theta[(y, d)]` per day `d` of each year `y`
(`day_plan`), that day's operating cost scaled to the year, and each day's
share of the year's annual rows (`add_benders_day_shares!`). Returns
`(model, vars, targets, theta, inv_cost_expr, shares)`.

It has no constraint of its own linking investment to the renewable energy
or to storage: the day subproblems hold the RE target, the growth cap, the
curtailment limit and the CO2 budget (`create_benders_subproblem`),
and the cuts carry the value of every capacity. With a growth cap, the
renewable generation over demand `re_energy_ratio[(σ, y)]` of a year the
next year's cap is measured from (`benders_re_share_years`) is a master
variable the subproblems copy; the others are fixed to 0.
"""
function create_benders_master(
    input::MasterProblemInput;
    day_plan = benders_day_plan(input)
)
    rep_days_by_year, day_weights = day_plan
    model = solver_model(create_optimizer(
        solver_name=input.solver_name,
        threads=input.threads,
        time_limit=capped_time_limit(input.time_limit, BENDERS_MASTER_TIME_LIMIT),
        gap=input.gap,
        verbose=input.verbose,
        solver_options=input.solver_options
    ))

    # Presolve helps with initial model reduction
    if lowercase(input.solver_name) == "highs" && !haskey(input.solver_options, "presolve")
        set_attribute(model, "presolve", "on")
    end

    targets = calculate_target_ratios(input)
    vars = build_master_variables!(model, input)
    # The capacity in service per year, which the day subproblems copy
    add_capacity_states!(model, vars, input)

    # The investment constraints of the monolithic master
    add_investment_constraints!(model, vars, input)
    # Investment budget only: the operation lives in the subproblems (the
    # Python adapter solves the monolithic master for budget_scope: total)
    budget_counts_operation(input) &&
        @warn "Benders: the annual budget covers the investment only (budget_scope: total is ignored)"
    add_budget_constraints!(model, vars, input)
    add_retirement_cascade_constraints!(model, vars, input)
    add_capacity_adequacy_constraints!(model, vars, input)

    # NOTE: NO add_representative_days_validation! — this is the decomposed
    # part; the RE target, growth cap, curtailment limit and CO2 budget are
    # in the subproblems
    share_years = benders_re_share_years(input, rep_days_by_year)
    for (key, v) in vars.re_energy_ratio
        key in share_years || fix(v, 0.0; force = true)
    end

    # θ[y, d]: the day's operating cost scaled to the year ($, not discounted)
    num_years = length(input.years)
    theta = Dict{Tuple{Int,Int}, VariableRef}()
    for y_idx in 1:num_years, d in eachindex(get(rep_days_by_year, y_idx, Int[]))
        theta[(y_idx, d)] = @variable(model, lower_bound = 0,
                                      base_name = "theta_y$(y_idx)_d$(d)")
    end
    shares = add_benders_day_shares!(model, input, targets, share_years, rep_days_by_year,
                                     day_weights)

    # Objective as build_master_objective!, with θ for the operating cost
    inv_cost_expr = build_investment_cost_expression(vars, input)
    total_cost = copy(inv_cost_expr)
    for y_idx in 1:num_years
        discount_factor = 1.0 / ((1.0 + input.discount_rate)^(y_idx - 1))
        add_to_expression!(total_cost, build_annual_asset_cost(vars, input, y_idx),
                           discount_factor)
        for d in eachindex(get(rep_days_by_year, y_idx, Int[]))
            add_to_expression!(total_cost, theta[(y_idx, d)], discount_factor)
        end
    end
    add_to_expression!(total_cost, master_slack_cost(vars, input))
    @objective(model, Min, total_cost)

    return model, vars, targets, theta, inv_cost_expr, shares
end

# GWh per unit of a day's share of an annual energy row (`add_benders_day_shares!`)
const BENDERS_SHARE_UNIT = 1.0e3

"""
    benders_has_renewables(input, s, y_idx) -> Bool

Whether system `s` has renewable generation to measure its curtailment limit
on in year `y_idx` (`add_curtailment_limit!`): a renewable generator in
service that year at one of its buses, or a renewable candidate technology.
"""
function benders_has_renewables(input::MasterProblemInput, s::Int, y_idx::Int)
    any(is_renewable_unit, input.technologies) && return true
    sr = master_systems(input)[s]
    buses = sr.first_bus:(sr.first_bus + sr.num_buses - 1)
    return any(is_renewable_unit(gen) && any(b -> generator_in_year(input, g, b, y_idx), buses)
               for (g, gen) in enumerate(input.generators))
end

"""
    add_benders_day_shares!(master, input, targets, share_years, days_by_year, weights)
        -> Dict{Tuple{Symbol,Int,Int,Int}, VariableRef}

The master's shares of the annual rows: for each annual row of a year with
more than one day, one variable per day, by `(row, i, year, day)`. A day
subproblem holds its own part of the row plus its share
(`create_benders_subproblem`), and the rows of the year's days add up
to the annual row of the monolithic master, whatever the shares:

- `:re_target`, `:re_cap`, `:re_share` (`i` a system, the rows of
  `add_benders_re_rows!`: where it has a required share, a growth cap, and a
  year the next one's cap is measured from) and `:curtailment` (`i` a
  system with a curtailment limit and renewables, `add_curtailment_limit!`):
  the energy the day takes from the year's other days (GWh/year,
  `day_share_{row}_s{σ}_y{y}_d{d}`), which adds up to zero over the days
  (`day_share_{row}_s{σ}_y{y}`). An RE row is shared among the days in
  which the system has demand, as only those have it.
- `:co2` (`i` a budget group, `add_co2_budget_constraints!`): the fraction
  of the group's budget the day may emit
  (`day_share_co2_{group}_y{y}_d{d}`, not negative), which adds up to one
  (`day_share_co2_{group}_y{y}`).

They are GenX's budgeting variables: an energy share has no bounds, as there
(`vESRbudget`), and a day gains nothing from a share its own row cannot use,
since what a day lacks is priced alike in every day of the year.
"""
function add_benders_day_shares!(master::Model, input::MasterProblemInput,
                                 targets::Dict{Tuple{Int,Int}, Float64},
                                 share_years::Set{Tuple{Int,Int}},
                                 days_by_year::Dict{Int, Vector{Int}},
                                 weights::Vector{Float64})
    shares = Dict{Tuple{Symbol,Int,Int,Int}, VariableRef}()
    systems = master_systems(input)
    for y in sort!(collect(keys(days_by_year)))
        days = days_by_year[y]
        length(days) > 1 || continue
        # Each system's demand over each day, scaled to the year (MWh/year)
        demand = [benders_year_demand(input, y, [start]; weights = [weights[d]])
                  for (d, start) in enumerate(days)]
        function share!(kind::Symbol, s::Int, among)
            moved = VariableRef[]
            for d in among
                v = @variable(master, base_name = "day_share_$(kind)_s$(s)_y$(y)_d$(d)")
                shares[(kind, s, y, d)] = v
                push!(moved, v)
            end
            isempty(moved) || @constraint(master, sum(moved) == 0.0,
                base_name = "day_share_$(kind)_s$(s)_y$(y)")
        end
        for s in eachindex(systems)
            with_demand = [d for d in eachindex(days) if demand[d][s] > 0]
            capped = benders_re_capped(input, s)
            re_required_share(input, targets, s, y) > 0 && share!(:re_target, s, with_demand)
            capped && share!(:re_cap, s, with_demand)
            capped && (s, y) in share_years && share!(:re_share, s, with_demand)
            curtailment_ratio(input, systems[s]) < 1.0 &&
                benders_has_renewables(input, s, y) &&
                share!(:curtailment, s, eachindex(days))
        end
        for (k, grp) in enumerate(input.co2_budget_groups)
            has_co2_budget(grp) || continue
            parts = VariableRef[]
            for d in eachindex(days)
                v = @variable(master, lower_bound = 0.0,
                              base_name = "day_share_co2_$(grp.name)_y$(y)_d$(d)")
                shares[(:co2, k, y, d)] = v
                push!(parts, v)
            end
            @constraint(master, sum(parts) == 1.0,
                        base_name = "day_share_co2_$(grp.name)_y$(y)")
        end
    end
    return shares
end

# =============================================================================
# Benders Subproblem
# =============================================================================

"""
    benders_subproblem_optimizer(input; time_limit=300.0)

Optimizer of the Benders subproblems: the configured solver with the
master's `solver_options`, so a commercial solver also solves the large
operational LPs. HiGHS runs single-threaded, which avoids its intermittent
OTHER_ERROR of multi-threaded runs on these LPs, and with its presolve,
unless the options set `threads` or `presolve`. At most `time_limit`
seconds (and the input's, when it sets one: `capped_time_limit`).
"""
function benders_subproblem_optimizer(input::MasterProblemInput; time_limit::Float64 = 300.0)
    limit = capped_time_limit(input.time_limit, time_limit)
    highs = lowercase(input.solver_name) == "highs"
    # HiGHS: one thread and its presolve, unless the options say otherwise
    options = highs ? merge(Dict{String, Any}("presolve" => "on"), input.solver_options) :
                      input.solver_options
    return create_optimizer(solver_name = input.solver_name,
                            threads = highs ? 1 : input.threads,
                            time_limit = limit, gap = input.gap, verbose = false,
                            solver_options = options)
end

"""
    create_benders_subproblem(input, year_idx, days, master_vars, targets;
                              re_cap_exempt=Float64[], share_years=Set(),
                              weights=benders_day_weights(input, length(days)),
                              num_rep=length(days), day_offset=0,
                              day_share=nothing) -> BendersSubproblem

The subproblem of days of year `year_idx`: their block of the monolithic
master (`add_representative_days_validation!`) in a model of its own. The
days (first steps `days`, each standing for `weights` days of the year, the
first `num_rep` representative and the rest critical: `benders_day_plan`;
numbered from `day_offset + 1` in the names) are built by `add_year_days!`
and the annual rows by the monolithic master's own functions: the
curtailment limit with its priced excess (`add_curtailment_limit!`), the CO2
budgets (`add_co2_budget_constraints!`) and the RE target and growth cap
(`add_benders_re_rows!`). `input` is the year's (`year_master_input`),
`re_cap_exempt` its `re_cap_exemption`.

With all the year's days these are the year's annual rows. The
decomposition builds one subproblem per day (`create_benders_day_subproblem`):
each annual row then holds the day's part of it and, when the year has
other days, the day's share of the year's, the master variable
`day_share(row, i)` (`add_benders_day_shares!`; nothing for a row the
master does not share out), so that the rows of the year's days add up to
the annual row.

What those builders read of the master is a copy variable here
(`BendersCopy`), which each solve fixes to the plan's value
(`fix_benders_copies!`): the year's capacity states (`add_capacity_states!`:
candidate technologies and battery technologies per site, corridors,
reservoirs, converters, fuel builds), its life-extended MW of existing
generators and batteries and, with a growth cap, the master's renewable
generation over demand of the year and of the year before (`share_years`).
The builders get them as the master's variables: `master_vars` with the
copies in the place of that year's states, life extensions and ratios. A
subproblem is so the monolithic master's days by construction, and the
dual of each fixed copy is the days' marginal cost of that master variable
(`benders_subproblem_cut`). The objective is the days' operating cost,
scaled to the year and not discounted.
"""
function create_benders_subproblem(
    input::MasterProblemInput,
    year_idx::Int,
    days::Vector{Int},
    master_vars::MasterProblemVariables,
    targets::Dict{Tuple{Int,Int}, Float64};
    re_cap_exempt::Vector{Float64} = Float64[],
    share_years::Set{Tuple{Int,Int}} = Set{Tuple{Int,Int}}(),
    weights::Vector{Float64} = benders_day_weights(input, length(days)),
    num_rep::Int = length(days),
    day_offset::Int = 0,
    day_share = nothing
)::BendersSubproblem
    bridges = needs_bridges(input.solver_name)
    label = length(days) == 1 ? "year $(year_idx), day $(day_offset + 1)" :
                                "year $(year_idx)"
    # Each day had at most 300 s
    optimizer = benders_subproblem_optimizer(input;
        time_limit = 300.0 * max(length(days), 1))
    model = solver_model(optimizer; add_bridges = bridges)
    copies = BendersCopy[]
    function copy!(key::Tuple, master::VariableRef)
        c = @variable(model, base_name = "copy_" * name(master))
        push!(copies, BendersCopy(key, c, master, benders_copy_floor(input, key)))
        return c
    end

    # The year's capacity states, in the order the master made them (a
    # state without investment variable is the constant 0)
    state = Dict{Tuple, AffExpr}()
    held = Tuple{Int, Tuple, VariableRef}[]
    for (key, expr) in master_vars.capacity_state
        key[2] == year_idx || continue
        if isempty(expr.terms)
            state[key] = copy(expr)
        else
            v = only(keys(expr.terms))
            push!(held, (index(v).value, key, v))
        end
    end
    for (_, key, v) in sort!(held; by = first)
        state[key] = AffExpr(0.0, copy!(key, v) => 1.0)
    end
    # Life-extended MW of the existing units
    life(by_unit, kind) = Dict{Int, Vector{Union{VariableRef, Nothing}}}(
        i => Union{VariableRef, Nothing}[
            v === nothing ? nothing : copy!((kind, year_idx, i, b), v)
            for (b, v) in enumerate(by_unit[i])]
        for i in sort!(collect(keys(by_unit))))
    gen_life = life(master_vars.gen_life_extension[year_idx], :gen_life)
    bat_life = life(master_vars.bat_life_extension[year_idx], :bat_life)
    # The master's renewable generation over demand the growth cap reads
    ratio = Dict{Tuple{Int,Int}, Union{VariableRef, AffExpr}}()
    for y in (year_idx - 1, year_idx), s in eachindex(master_systems(input))
        (s, y) in share_years || continue
        ratio[(s, y)] = copy!((:re_ratio, y, s), master_vars.re_energy_ratio[(s, y)])
    end
    vars = with_fields(master_vars;
        gen_life_extension = Dict(year_idx => gen_life),
        bat_life_extension = Dict(year_idx => bat_life),
        re_energy_ratio = ratio,
        operational_subproblems = empty(master_vars.operational_subproblems),
        operational_costs = Dict{Int, Vector{AffExpr}}(),
        slack_re_target = empty(master_vars.slack_re_target),
        slack_capacity = empty(master_vars.slack_capacity),
        slack_budget = empty(master_vars.slack_budget),
        co2_budget_violation = empty(master_vars.co2_budget_violation),
        capacity_state = state)

    year = add_year_days!(model, vars, input, year_idx, days, weights, num_rep,
                          re_cap_exempt; day_offset)
    cost = AffExpr(0.0)
    for day_cost in vars.operational_costs[year_idx]
        add_to_expression!(cost, day_cost)
    end
    # A subproblem of some of the year's days: each annual row holds these
    # days' part of it and their share of the year's, a copy of the master's
    # variable `day_share(row, i)` (nothing where the master shares none)
    function share(kind::Symbol, i::Int)
        moved = day_share === nothing ? nothing : day_share(kind, i)
        return moved === nothing ? nothing : copy!((:day_share, kind, year_idx, i), moved)
    end
    add_to_expression!(cost,
        add_curtailment_limit!(model, input, year.curtailment, year_idx;
                               share = s -> share(:curtailment, s)))
    add_to_expression!(cost,
        add_co2_budget_constraints!(model, vars, input, year_idx, year.co2;
                                    share = k -> share(:co2, k)))
    add_to_expression!(cost,
        add_benders_re_rows!(model, vars, input, year_idx, targets, year, share_years))
    # The annual RE rows, in MWh/year (the target) and in GWh/year
    # (`RE_CAP_ROW_UNIT`: the cap, whose share is an allowance, and the
    # share the next year's cap is measured from)
    for s in eachindex(master_systems(input)), (kind, row_name, coef) in (
            (:re_target, "re_target_s$(s)_y$(year_idx)", BENDERS_SHARE_UNIT),
            (:re_cap, "re_max_increment_s$(s)_y$(year_idx)", -BENDERS_SHARE_UNIT / RE_CAP_ROW_UNIT),
            (:re_share, "re_share_s$(s)_y$(year_idx)", BENDERS_SHARE_UNIT / RE_CAP_ROW_UNIT))
        row = constraint_by_name(model, row_name)
        moved = share(kind, s)
        (row === nothing) == (moved === nothing) || day_share === nothing || error(
            "Benders: row $(row_name) of $(label) and the master's share of it " *
            "do not match")
        (row === nothing || moved === nothing) && continue
        set_normalized_coefficient(row, moved, coef)
    end
    @objective(model, Min, cost)
    return BendersSubproblem(model, label, year_idx, input, vars, copies, optimizer,
                                 bridges, year.re_energy, year.re_generation)
end

"""
    add_benders_re_rows!(model, vars, input, y_idx, targets, year, share_years) -> AffExpr

The annual RE rows of a subproblem, as the monolithic master has them
(`add_re_target_constraints!`), for each system with demand: its RE target
or floor (`add_re_target_row!`) and, with a growth cap (`benders_re_capped`),
the cap on its renewable generation over the year before
(`add_re_growth_cap!`). The monolithic master measures the cap from the
renewable generation of the year before, which is in another subproblem
here: the allowance is `D_σ × ρ_σ,y-1`, with `ρ_σ,y-1` the copy of the
master's renewable generation over demand of that year (`re_energy_ratio`;
`re_share_anchor` in year 1 and after a year without demand), and a year the
next one is measured from (`share_years`) holds the master's ratio down to
what it generates:

    E_σ + under ≥ ρ_σ,y × D_σ                           (re_share_s{σ}_y{y})

in GWh like the cap's row (`RE_CAP_ROW_UNIT`), on the year's renewable
generation as the cap holds it (`re_cap_held_energy`), with `under` at
`re_cap_penalty`. The master's `ρ_σ,y` thus never exceeds the year's actual
ratio without paying at least as much as the room it gives the next year's
cap is worth (that room's own price is `re_cap_penalty`), and is no higher
than the actual one at the optimum, so the cap is never looser than the
monolithic one and both have the same optimum. `year` is what
`add_year_days!` returned. Returns the slacks' cost.
"""
function add_benders_re_rows!(model::Model, vars::MasterProblemVariables,
                              input::MasterProblemInput, y_idx::Int,
                              targets::Dict{Tuple{Int,Int}, Float64}, year,
                              share_years::Set{Tuple{Int,Int}})
    cost = AffExpr(0.0)
    unit = RE_CAP_ROW_UNIT
    for (s, system) in enumerate(master_systems(input))
        demand = year.re_demand[s]
        demand > 0 || continue
        add_to_expression!(cost, add_re_target_row!(model, vars, input, s, y_idx, targets,
            year.re_energy[s], year.re_generation[s]))
        benders_re_capped(input, s) || continue
        allowance = (s, y_idx - 1) in share_years ?
            demand * vars.re_energy_ratio[(s, y_idx - 1)] :
            re_cap_prev_allowance(re_share_anchor(input, s), demand)
        add_to_expression!(cost, add_re_growth_cap!(model, input, s, y_idx,
            year.re_energy[s], demand, allowance))
        (s, y_idx) in share_years || continue
        under = @variable(model, lower_bound = 0,
            base_name = "re_share_short_s$(s)_y$(y_idx)")
        @constraint(model,
            re_cap_held_energy(model, 0, s, y_idx) / unit + under >=
                (demand / unit) * vars.re_energy_ratio[(s, y_idx)],
            base_name = "re_share_s$(s)_y$(y_idx)")
        add_to_expression!(cost, re_cap_penalty(input, system.first_bus) * unit, under)
    end
    return cost
end

"""
    fix_benders_copies!(sp, at)

Fix each copy of subproblem `sp` to `at(copy)`, the value a plan gives
the master variable the `BendersCopy` stands for, and to its floor at least
(`benders_copy_floor`).
"""
function fix_benders_copies!(sp::BendersSubproblem, at::Function)
    for c in sp.copies
        fix(c.copy, max(at(c), c.floor); force = true)
    end
    return sp
end

# Per solver: the parameters of a second attempt at a subproblem whose
# solve ended `retry_worthy`. HiGHS: its serial dual simplex from scratch, on
# an objective scaled down, as HiGHS 1.16 asks when it ends "Dual simplex
# ratio test failed due to excessive dual values" (a day of a lossless
# network: costs of 2e9), and without the simplex's own scaling. Gurobi: as
# for a dispatch window.
const BENDERS_RETRY_PARAMS = Dict{String, Vector{Pair{String, Any}}}(
    "Gurobi" => ["BarHomogeneous" => 1],
    "HiGHS" => ["solver" => "simplex", "simplex_strategy" => 1,
                "simplex_scale_strategy" => 0, "user_objective_scale" => -11],
)
benders_retry_params(model) = get(BENDERS_RETRY_PARAMS, JuMP.solver_name(model), nothing)

"""
    solve_benders_subproblem!(sp) -> Bool

Solve subproblem `sp` at the values its copies are fixed to
(`fix_benders_copies!`), from scratch: the model is sent to a new optimizer
(`benders_subproblem_optimizer`). A solve started from the solution of the
plan before is no faster than one with the solver's presolve (Cuba, a year
of 259 thousand rows, HiGHS: 8 to 26 s from the earlier basis and one
failure, 9 to 13 s from scratch). True when it solved and holds duals.

It is solved as a dispatch window is (`optimize_retrying!`): a solve that
ends `retry_worthy` is tried once more with the solver's
`BENDERS_RETRY_PARAMS`, and with quadratic line losses each of their solves
is. Of the hundreds of solves of a run, one may end without a status where
the same LP solves on a second attempt; left alone, the loss loop kept the
solve before it, whose losses missed those of its flows by up to 92 %, and
the year's cost and cut were those of another loss model (two buses, three
years: the run then stopped 10⁻⁵ short of the monolithic optimum).
"""
function solve_benders_subproblem!(sp::BendersSubproblem)::Bool
    model = sp.model
    set_optimizer(model, sp.optimizer; add_bridges = sp.add_bridges)
    optimize_retrying!(model, benders_retry_params(model),
                       "Benders subproblem of $(sp.label)")
    return termination_status(model) in (MOI.OPTIMAL, MOI.LOCALLY_SOLVED) &&
           has_duals(model)
end

"""
    release_benders_subproblem!(sp)

Free the solver's copy of subproblem `sp` once its solution is read:
the model stays for the next solve, which sends it to a new optimizer
(`solve_benders_subproblem!`). Without it every year keeps a solved LP in
the solver's memory between two iterations.
"""
function release_benders_subproblem!(sp::BendersSubproblem)
    MOI.Utilities.state(backend(sp.model)) == MOI.Utilities.NO_OPTIMIZER && return sp
    MOI.empty!(unsafe_backend(sp.model))
    MOI.Utilities.drop_optimizer(sp.model)
    return sp
end

# =============================================================================
# Cuts
# =============================================================================

"""
    benders_subproblem_cut(sp) -> BendersCut

The optimality cut of solved subproblem `sp`. With `Q` its cost at
the values `x̂` its copies are fixed to and `π_c` the dual of each fixed
copy (the subproblem's marginal cost of the master variable it stands for),

    θ ≥ Q + Σ_c π_c × (x_c − x̂_c)

bounds its cost at every plan `x`: the cost is a convex function of
the copies, which only enter the subproblem's rows linearly.
"""
function benders_subproblem_cut(sp::BendersSubproblem)::BendersCut
    intercept = objective_value(sp.model)
    gradient = Tuple{VariableRef, Float64}[]
    for c in sp.copies
        π = reduced_cost(c.copy)
        abs(π) > 1e-10 || continue
        intercept -= π * fix_value(c.copy)
        push!(gradient, (c.master, π))
    end
    return BendersCut(intercept, gradient)
end

"""
    add_optimality_cut!(master, theta, cut, name; size=abs(cut.intercept)) -> ConstraintRef

Add `cut` (`benders_subproblem_cut`) on the subproblem's recourse variable `theta` to
the Benders master, as row `name`, written in `benders_row_unit` of `size`,
the largest of its terms (\$).
"""
function add_optimality_cut!(master::Model, theta::VariableRef, cut::BendersCut,
                             name::String; size::Real = abs(cut.intercept))
    unit = benders_row_unit(size)
    expr = AffExpr(cut.intercept / unit)
    for (v, π) in cut.gradient
        add_to_expression!(expr, π / unit, v)
    end
    return @constraint(master, theta / unit >= expr, base_name = name)
end

# =============================================================================
# The day subproblems
# =============================================================================

"""
    benders_setup(input) -> NamedTuple

The Benders master and what the day subproblems are built from: the
`master` with its variables `vars`, RE `targets`, recourse variables `theta`
and day `shares` (`create_benders_master`), the day plan (`days_by_year`,
`weights`, `num_rep`: `benders_day_plan`), each year's `cap_exempt`
(`benders_cap_exemption`), the `share_years` (`benders_re_share_years`) and
the subproblems to build, `units`, as `(year, day)`.

Every process that builds day subproblems builds the master the same way,
so that a master variable has the same index in all of them: what the
processes tell each other of a plan and of a cut goes by that index.
"""
function benders_setup(input::MasterProblemInput)
    days_by_year, weights, num_rep = benders_day_plan(input)
    master, vars, targets, theta, inv_cost_expr, shares =
        create_benders_master(input; day_plan = (days_by_year, weights))
    cap_exempt = benders_cap_exemption(input, targets, days_by_year, weights)
    share_years = benders_re_share_years(input, days_by_year)
    units = sort!(collect(keys(theta)))
    return (; master, vars, targets, theta, inv_cost_expr, shares, days_by_year, weights,
            num_rep, cap_exempt, share_years, units)
end

"""
    create_benders_day_subproblem(input, setup, y, d) -> BendersSubproblem

The subproblem of day `d` of year `y` (`benders_setup`): the year's
subproblem (`create_benders_subproblem`) with that day alone and, in a
year of several days, the master's share of each annual row
(`add_benders_day_shares!`).
"""
function create_benders_day_subproblem(input::MasterProblemInput, setup, y::Int, d::Int)
    days = setup.days_by_year[y]
    return create_benders_subproblem(year_master_input(input, y), y, [days[d]],
        setup.vars, setup.targets;
        re_cap_exempt = get(setup.cap_exempt, y, Float64[]),
        share_years = setup.share_years,
        weights = [setup.weights[d]], num_rep = d <= setup.num_rep ? 1 : 0,
        day_offset = d - 1,
        day_share = length(days) > 1 ?
            ((kind, i) -> get(setup.shares, (kind, i, y, d), nothing)) : nothing)
end

"""
    evaluate_benders_day!(sp, values; record_operation=false, debug_lp="") -> NamedTuple

Solve day subproblem `sp` at the master values `values` (by variable index)
and return what the loop reads of it, in plain values (they travel between
processes):

- `solved`, and the solver's `status` when it did not;
- `cost`, the day's operating cost scaled to the year (\$), and its `terms`
  (`benders_cost_terms`);
- the cut `θ ≥ intercept + Σ coefficient × master variable`
  (`benders_subproblem_cut`), its `gradient` by master variable index;
- `re`, each system's renewable and total generation (MWh/year);
- `excess`, what each system curtails above the day's part of its annual
  limit, as `(system, year, ratio, excess MWh/year, renewable MWh/year,
  price)` (`add_curtailment_limit!`);
- `operation`, with `record_operation`, the existing units' operation in the
  day (`add_unit_day_operation!`): the energy, operating cost, fuel cost
  and fuel growth of a `UnitOperation`;
- `seconds`, the time it took.

A subproblem that does not solve is written to `debug_lp` when a path is
given.
"""
function evaluate_benders_day!(sp::BendersSubproblem, values::Vector{Float64};
                               record_operation::Bool = false, debug_lp::String = "")
    t0 = time()
    model = sp.model
    fix_benders_copies!(sp, c -> values[index(c.master).value])
    if !solve_benders_subproblem!(sp)
        status = string(termination_status(model))
        if !isempty(debug_lp)
            try
                write_to_file(model, debug_lp)
            catch
                debug_lp = ""
            end
        end
        release_benders_subproblem!(sp)
        return (; solved = false, status, cost = 0.0, terms = Dict{String, Float64}(),
                intercept = 0.0, gradient = Tuple{Int, Float64}[],
                re = Tuple{Float64, Float64}[],
                excess = Tuple{String, Int, Float64, Float64, Float64, Float64}[],
                operation = nothing, debug_lp, seconds = time() - t0)
    end
    cut = benders_subproblem_cut(sp)
    operation = nothing
    if record_operation
        op = UnitOperation(1.0, sp.input.discount_rate)
        startup = get(model.ext, :master_startup, nothing)
        for d in get(model.ext, :master_days, Any[])
            add_unit_day_operation!(op, d.ps_vars, d.input, sp.year_idx, d.hours, d.scale,
                startup === nothing ? nothing : get(startup, d.ps_vars, nothing))
        end
        operation = (; op.energy, op.operating_cost, op.fuel_cost, op.fuel_growth)
    end
    out = (; solved = true, status = "", cost = objective_value(model),
           terms = benders_cost_terms(model), intercept = cut.intercept,
           gradient = [(index(v).value, π) for (v, π) in cut.gradient],
           re = [(value(sp.re_energy[s]), value(sp.re_generation[s]))
                 for s in eachindex(sp.re_energy)],
           excess = [(e.system, e.year, e.ratio, value(e.excess), value(e.re) * e.smax,
                      e.price)
                     for e in get(model.ext, :curtailment_excess, CurtailmentExcess[])],
           operation, debug_lp = "", seconds = time() - t0)
    release_benders_subproblem!(sp)
    return out
end

# Where the LP of a day subproblem that fails at iteration `iter` is written
# (debug runs, the first five iterations); empty: nowhere
benders_day_debug_lp(dir::String, y::Int, d::Int, iter::Int) =
    isempty(dir) || iter > 5 ? "" :
        joinpath(dir, "benders_sp_failed_y$(y)_d$(d)_iter$(iter).lp")

"""
    benders_days_here(input, setup; units=setup.units, record_operation, debug_lp_dir)
        -> (evaluate, link, close)

The day subproblems `units` of `setup` (all of them, or a worker process's
share: `benders_days_in_processes`) in this process, solved one after
another: `evaluate(values, iter)` solves every day at the master values
`values` (by variable index) and returns `Dict((year, day) =>
evaluate_benders_day!'s)`, `link` are the indices of the master variables
the days read, and `close()` ends them.
"""
function benders_days_here(input::MasterProblemInput, setup;
                           units::Vector{Tuple{Int, Int}} = setup.units,
                           record_operation::Bool, debug_lp_dir::String)
    subproblems = [u => create_benders_day_subproblem(input, setup, u...) for u in units]
    evaluate(values, iter) = Dict(
        u => evaluate_benders_day!(sp, values; record_operation,
                 debug_lp = benders_day_debug_lp(debug_lp_dir, u..., iter))
        for (u, sp) in subproblems)
    link = unique!([index(c.master).value for (_, sp) in subproblems for c in sp.copies])
    return evaluate, link, () -> nothing
end

"""
    benders_year_excess(raw) -> Vector{CurtailmentExcessEntry}

What the years curtail above their annual limits in the day subproblems of
an iteration, from the days' `excess` (`evaluate_benders_day!`): the days'
excess and renewable generation of a system and year added up, for those
whose excess passes the limit's tolerance (`curtailment_tolerance`), as
`curtailment_excess` gives them for a monolithic master.
"""
function benders_year_excess(raw::AbstractVector)
    order = Tuple{String, Int}[]
    sums = Dict{Tuple{String, Int}, Tuple{Float64, Float64, Float64, Float64}}()
    for (system, year, ratio, excess, re, price) in raw
        key = (system, year)
        haskey(sums, key) || push!(order, key)
        z, e, _, _ = get(sums, key, (0.0, 0.0, ratio, price))
        sums[key] = (z + excess, e + re, ratio, price)
    end
    out = CurtailmentExcessEntry[]
    for key in order
        z, e, ratio, price = sums[key]
        z > curtailment_tolerance(e) || continue
        push!(out, (scenario = 0, system = key[1], year = key[2], ratio = ratio,
                    excess_mwh = z, re_mwh = e, price = price))
    end
    return out
end

# =============================================================================
# The loop's log and plan recovery
# =============================================================================

# Cost term of a subproblem variable, from its name without the indices,
# year, day and system (`benders_cost_terms`)
const BENDERS_TERM_LABELS = Dict(
    "gen" => "generators", "gseg" => "generators", "tech_out" => "technologies",
    "tech_seg" => "technologies", "ll" => "load shed", "lol" => "load shed",
    "slack_re" => "RE target shortfall", "slack_re_cap" => "RE growth cap excess",
    "re_share_short" => "renewable generation below the master's",
    "curt" => "curtailment", "rs_loss" => "reserve shortfall",
    "rd_loss" => "reserve shortfall", "inertia_loss" => "inertia shortfall",
    "co2_budget_violation" => "CO2 budget violation",
    "curtailment_excess" => "curtailment above the limit",
    "copy_cap_tech" => "technologies",
    "bat_ch" => "batteries", "bat_dch" => "batteries",
    "bat_tech_ch" => "batteries", "bat_tech_dis" => "batteries")

function benders_term_label(v::VariableRef)
    n = replace(name(v), r"\[.*$" => "", r"^op_y\d+_d\d+_" => "", r"_y\d+_d\d+" => "",
                r"_s\d+_y\d+" => "", r"_y\d+" => "", r"(_[A-Za-z]*\d+)+$" => "")
    for p in ("lol", "tech_seg", "co2_budget_violation")
        startswith(n, p) && (n = p)
    end
    return get(BENDERS_TERM_LABELS, n, isempty(n) ? "other" : n)
end

"""
    benders_cost_terms(model) -> Dict{String, Float64}

A solved subproblem's objective split by kind of cost (generators, load
shed, RE target shortfall, …, `BENDERS_TERM_LABELS`; others by variable
name), for the iteration log. `"technologies"` includes the curtailment
cost of the candidates (their curtailment at full output, a term of the
copy of their capacity, less their output's credit for it); `"curtailment"`
is that of the existing units.
"""
function benders_cost_terms(model::Model)
    obj = objective_function(model)
    out = Dict{String, Float64}()
    obj isa AffExpr || return out
    iszero(obj.constant) || (out["technologies"] = obj.constant)
    for (v, c) in obj.terms
        x = c * value(v)
        iszero(x) && continue
        k = benders_term_label(v)
        out[k] = get(out, k, 0.0) + x
    end
    return out
end

"""Termination statuses of a solver stopped by a resource limit."""
const LIMIT_STATUSES = (MOI.TIME_LIMIT, MOI.NODE_LIMIT, MOI.ITERATION_LIMIT,
                        MOI.SOLUTION_LIMIT, MOI.OBJECTIVE_LIMIT, MOI.OTHER_LIMIT,
                        MOI.MEMORY_LIMIT)

"""
    limit_with_feasible_point(model) -> Bool

True when the solver stopped `model` at a resource limit (`LIMIT_STATUSES`)
and holds a feasible primal point: a valid plan, not proven optimal.
"""
limit_with_feasible_point(model::Model) =
    termination_status(model) in LIMIT_STATUSES &&
    primal_status(model) == MOI.FEASIBLE_POINT

"""
    limited_master_lower_bound(model, lb_history) -> Float64

Lower bound of a Benders iteration whose master stopped at a limit: its
objective is no bound. A proven bound is used: the objective of a feasible
dual point (an LP, by weak duality) or the solver's MIP bound
(`objective_bound`, for a master with integer variables); else, and when
it is lower, the previous iteration's lower bound (the master only gains
cuts, so it stays valid); else `-Inf`.
"""
function limited_master_lower_bound(model::Model, lb_history::Vector{Float64})
    previous = isempty(lb_history) ? -Inf : lb_history[end]
    bound = try
        if dual_status(model) == MOI.FEASIBLE_POINT
            dual_objective_value(model)
        elseif num_constraints(model, VariableRef, MOI.Integer) +
               num_constraints(model, VariableRef, MOI.ZeroOne) > 0
            objective_bound(model)
        else
            -Inf
        end
    catch
        -Inf
    end
    return isfinite(bound) ? max(bound, previous) : previous
end

"""
    log_benders_years(diag, theta, year_costs, discount, base_year)

Log an iteration's years: at INFO each one with a subproblem that failed
and why, and the operating cost of the others by term (discounted, \$); at
DEBUG each year's θ, cost and terms. `diag` holds each year's outcome, its
days added up: `(:optimal | :failed, cost by term, the days that failed and
why)`; `theta` and `year_costs` the year's recourse in the master's plan and
its operating cost.
"""
function log_benders_years(diag::AbstractDict, theta::AbstractDict,
                           year_costs::Vector{Float64}, discount::Function, base_year::Int)
    years = sort(collect(keys(diag)))
    kind(y) = diag[y][1]
    label(y) = "y$(y) ($(base_year + y - 1))"
    failed = filter(y -> kind(y) === :failed, years)
    isempty(failed) || @info "  Years: $(length(failed)) of $(length(years)) failed: " *
        join(("$(label(y)) $(diag[y][3])" for y in failed), ", ")
    total = Dict{String, Float64}()
    fmt(terms) = join(("$(k) $(round(v, sigdigits = 4))"
                       for (k, v) in sort(collect(terms); by = kv -> -abs(kv[2]))
                       if abs(v) > 1e-9), ", ")
    for y in years
        mergewith!(+, total, Dict(k => discount(y) * v for (k, v) in diag[y][2]))
    end
    isempty(total) || @info "  Operating cost by term (discounted \$): " * fmt(total)
    for y in years
        @debug "    $(label(y)): θ=$(round(get(theta, y, 0.0), sigdigits = 4)), " *
               "Q=$(round(year_costs[y], sigdigits = 4)), " *
               "disc=$(round(discount(y), sigdigits = 4)), $(kind(y)); $(fmt(diag[y][2]))"
    end
    return nothing
end

"""
    log_benders_plan(vars, input)

Log at DEBUG what the solved master builds each year: MW of each
technology, MW / MWh of battery technologies, the budget slack and the RE
shares the subproblems copy.
"""
function log_benders_plan(vars::MasterProblemVariables, input::MasterProblemInput)
    r(x) = round(x, sigdigits = 4)
    total(d, i) = haskey(d, i) ? sum(value(v) for v in d[i] if v !== nothing; init = 0.0) : 0.0
    for y in sort(collect(keys(vars.tech_investment)))
        builds = ["$(t.name) $(r(total(vars.tech_investment[y], i))) MW"
                  for (i, t) in enumerate(input.technologies)]
        for (i, bt) in enumerate(input.battery_technologies)
            push!(builds, "$(bt.name) $(r(total(vars.bat_tech_power_investment[y], i))) MW / " *
                          "$(r(total(vars.bat_tech_capacity_investment[y], i))) MWh")
        end
        # The constraint holds capex − slack ≤ budget, in M$ (BUDGET_ROW_UNIT)
        slack = haskey(vars.slack_budget, y) ? value(vars.slack_budget[y]) : 0.0
        cref = haskey(vars.slack_budget, y) ?
            constraint_by_name(owner_model(vars.slack_budget[y]), "budget_y$(y)") : nothing
        capex = cref === nothing ? "" :
            ", capex $(r((value(cref) + slack) * BUDGET_ROW_UNIT))"
        slack *= BUDGET_ROW_UNIT
        shares = ["$(r(value(v)))" for ((s, yy), v) in vars.re_energy_ratio
                  if yy == y && !is_fixed(v)]
        @debug "    plan y$(y): " * join(builds, ", ") * capex * " (budget " *
               "$(r(input.max_annual_investment)), slack $(r(slack)))" *
               (isempty(shares) ? "" : ", RE generation / demand " * join(shares, "/"))
    end
    return nothing
end

"""
    recover_benders_plan!(model, values, optimizer) -> Bool

Solve the Benders master `model` with the variables of `values` fixed to
them, to extract a plan solved earlier: `values` holds what the year
subproblems read of it (the masters of their copies), and the master gives
the rest at its least cost. The cuts and the master's constraints hold the
plan to the solver's tolerances only: Cuba's master, fixed to the plan of
iteration 10 after 35, was infeasible in presolve and the run aborted with
no plan. If it does not solve, the variables are held within a relative
1e-6 of `values` instead. True when the master then holds a plan.
"""
function recover_benders_plan!(model::Model, values::AbstractDict{VariableRef, Float64},
                               optimizer)
    target(v, x) = is_integer(v) || is_binary(v) ? round(x) : x
    for (v, x) in values
        fix(v, target(v, x); force = true)
    end
    set_optimizer(model, optimizer)
    optimize!(model)
    primal_status(model) == MOI.FEASIBLE_POINT && return true
    @warn "Benders: the master fixed to the best plan is $(termination_status(model)); " *
          "solving it within 1e-6 of the plan."
    for (v, x) in values
        x = target(v, x)
        d = 1e-6 * max(1.0, abs(x))
        unfix(v)
        set_lower_bound(v, x - d)
        set_upper_bound(v, x + d)
    end
    set_optimizer(model, optimizer)
    optimize!(model)
    return primal_status(model) == MOI.FEASIBLE_POINT
end

"""
    benders_level_point!(master, optimizer, level) -> Union{Nothing, Dict{VariableRef, Float64}}

A plan inside the level set of the Benders master `master`: the values of
its variables at a point that meets its rows and cuts and that it prices
(its objective, the recourse variables included) at `level` at most. The
level row (`benders_level`) is added, the objective set to zero and the
problem solved by an interior point without crossover
(`BENDERS_INTERIOR_PARAMS`; another solver's own method otherwise), which
ends at a point inside the set and not at a vertex of it; row and objective
are then put back, so the master holds no solution afterwards. `nothing`
when the solve gives no point.

A master plan is a vertex of the cuts found so far, and those of
successive iterations swing between plans that build far too little and far
too much where one cut promises the most; a point inside the level set is
close to every plan that may still be optimal, and a cut there bounds them
all (Pecci and Jenkins 2025).
"""
function benders_level_point!(master::Model, optimizer, level::Float64)
    objective = objective_function(master)
    unit = benders_row_unit(level)
    row = @constraint(master, objective / unit <= level / unit, base_name = "benders_level")
    @objective(master, Min, 0)
    point = nothing
    try
        set_optimizer(master, optimizer)
        for (name, val) in get(BENDERS_INTERIOR_PARAMS, JuMP.solver_name(master),
                               Pair{String, Any}[])
            set_attribute(master, name, val)
        end
        optimize!(master)
        if termination_status(master) in (MOI.OPTIMAL, MOI.LOCALLY_SOLVED) &&
           primal_status(master) == MOI.FEASIBLE_POINT
            point = Dict{VariableRef, Float64}(v => value(v)
                                               for v in all_variables(master))
        end
    finally
        delete(master, row)
        @objective(master, Min, objective)
    end
    return point
end

# =============================================================================
# Main Benders Decomposition Loop
# =============================================================================

"""
    benders_process_count(processes, days) -> Int

How many processes hold the `days` day subproblems of a run asked for
`processes`: that many, as many as the machine has CPU threads
(`Sys.CPU_THREADS`) when it is 0, and never more than one per day. 1 means
the run's own process.
"""
function benders_process_count(processes::Int, days::Int)::Int
    processes >= 0 || error("Benders: processes must be 0 (as many as CPU threads) " *
                            "or more, not $(processes)")
    return min(processes == 0 ? Sys.CPU_THREADS : processes, days)
end

"""
    run_benders_decomposition(input; kwargs...)

Run Benders decomposition to solve the master problem.
Separates investment (master) from operational (subproblems) decisions.

Each day of each year has its own recourse variable and its own subproblem
(`create_benders_day_subproblem`), built once and solved at every plan,
which gives the day one cut per iteration; the master shares the year's
annual rows out among its days (`add_benders_day_shares!`). Once there is
an upper bound, the days are solved at a plan inside the level set of the
master (`benders_level_point!`) instead of at the master's own plan. The
returned plan and operating costs are those of the iteration with the best
upper bound; when that iteration solved a point inside the level set, the
master gives the rest of the plan (what the days do not read, and their
shares of the annual rows) at its least cost, and `objective` is that
plan's cost. What the plan curtails above an annual curtailment limit is
warned about as for the monolithic master (`warn_curtailment_excess`).

# Arguments
- `input::MasterProblemInput`: Problem specification
- `max_iterations::Int=50`: Maximum iterations
- `tolerance::Float64=1e-4`: Relative gap tolerance for convergence
- `verbose_benders::Bool=true`: Log iteration progress
- `record_unit_operation::Bool=false`: keep each existing unit's operation in
  the best iteration's subproblems in `solution.unit_operation`, for
  `calculate_unit_npv`
- `debug_lp_dir::String=""`: directory where the master and subproblem LPs
  that fail in the first five iterations are written
  (`benders_master_failed_iter*.lp`, `benders_sp_failed_y*_d*_iter*.lp`);
  empty (the default) writes none
- `processes::Int=1`: the processes that hold and solve the day subproblems.
  1: this one, a day after another. More: that many worker processes of
  this machine, each with its share of the days, solved at the same time
  (`benders_days_in_processes`; at most one per day subproblem); the master
  stays in this process. 0: as many as the machine has CPU threads
  (`Sys.CPU_THREADS`), the default of a run from the configuration
  (`master_problem.benders_processes`)

# Returns
- `BendersResult`: Solution with convergence history
"""
function run_benders_decomposition(
    input::MasterProblemInput;
    max_iterations::Int = 50,
    tolerance::Float64 = 1e-4,
    verbose_benders::Bool = true,
    record_unit_operation::Bool = false,
    debug_lp_dir::String = "",
    processes::Int = 1
)::BendersResult
    slow = construction_times(input)
    isempty(slow) || error(
        "lead_time: the Benders master does not model construction times " *
        "($(join(first.(slow), ", "))); solve the monolithic master")
    isempty(input.node_data.penalties) || error(
        "penalties that differ between systems " *
        "($(join(sort!(string.(collect(keys(input.node_data.penalties)))), ", "))): the Benders " *
        "master prices every system alike; solve the monolithic master")
    isempty(input.network.interfaces) || error(
        "transmission interfaces: the Benders master does not model them; " *
        "solve the monolithic master")
    start_time = time()
    num_years = length(input.years)
    discount(y) = 1.0 / ((1.0 + input.discount_rate)^(y - 1))

    # =========================================================================
    # Step 0: The days, the Benders master and the day subproblems
    # =========================================================================
    @info "Benders: Creating investment master problem..."
    # The days of the monolithic master: the representative days, then the
    # critical days, with the days of the year each stands for
    setup = benders_setup(input)
    warn_fewer_rep_days(input, setup.num_rep)
    master_model, vars, theta = setup.master, setup.vars, setup.theta
    inv_cost_expr = setup.inv_cost_expr
    units = setup.units
    # Each system's demand per year, for the share of it the renewables reach
    year_demand = Dict{Int, Vector{Float64}}(
        y => benders_year_demand(input, y, days; weights = setup.weights)
        for (y, days) in setup.days_by_year)

    # One subproblem per day, built once: each with its year's fuel prices
    # (`fuel_price_growth`), as the monolithic master's days of that year
    # have them
    workers = benders_process_count(processes, length(units))
    @info "Benders: Creating $(length(units)) day subproblem(s)" *
          (workers > 1 ? " in $(workers) processes..." : "...")
    evaluate, link, close_days = workers > 1 ?
        benders_days_in_processes(input, setup, workers;
            record_operation = record_unit_operation, debug_lp_dir) :
        benders_days_here(input, setup;
            record_operation = record_unit_operation, debug_lp_dir)
    try

    # The master variable of index `i`, and a plan as the vector of every
    # master variable's value by index: what the days are given
    variable(i::Int) = VariableRef(master_model, MOI.VariableIndex(i))
    master_variables = all_variables(master_model)
    last_index = maximum(v -> index(v).value, master_variables)
    function plan_vector(point::AbstractDict)
        out = zeros(last_index)
        for v in master_variables
            out[index(v).value] = point[v]
        end
        return out
    end

    # =========================================================================
    # Step 1: Benders iteration loop
    # =========================================================================
    lb_history = Float64[]
    ub_history = Float64[]
    best_ub = Inf
    # The iteration with the best upper bound: its master values (θ aside)
    # and operating costs are what the run returns
    best_iter = 0
    best_values = Dict{VariableRef, Float64}()
    best_year_ops = zeros(num_years)
    year_operational_costs = zeros(num_years)
    # The existing units' operation in the best iteration's subproblems
    new_op() = record_unit_operation ? UnitOperation(1.0, input.discount_rate) : nothing
    iter_op = new_op()
    best_op = iter_op
    # Each system's renewable and total generation per year in the subproblems
    new_re() = Dict{Tuple{Int,Int}, Tuple{Float64, Float64}}()
    iter_re = new_re()
    best_re = iter_re
    # What the years curtail above their annual limits
    iter_excess = CurtailmentExcessEntry[]
    best_excess = iter_excess
    # What the day subproblems read of the master, their shares of the annual
    # rows aside: the days' cost of a plan depends on these values and on the
    # shares, and the master sets the shares again for a plan it is held to
    # (`best_solution`)
    share_vars = Set(Base.values(setup.shares))
    link_vars = [v for v in (variable(i) for i in link) if !(v in share_vars)]
    # Level-set regularisation: once an iteration has given an upper bound,
    # the subproblems are solved at a plan inside the master's level set
    # (`benders_level_point!`), whose cuts are as valid; with integer master
    # variables, at the master's plan.
    continuous_master = num_constraints(master_model, VariableRef, MOI.Integer) +
                        num_constraints(master_model, VariableRef, MOI.ZeroOne) == 0
    best_at_master = true
    best_loaded = true
    # Converged at a point inside the level set: solve the master's plan
    # once more, so that the plan returned is one the master chose
    confirming = false

    # Create optimizer factory for resetting between iterations
    new_master_optimizer(limit) = create_optimizer(
        solver_name=input.solver_name,
        threads=input.threads,
        time_limit=limit,
        gap=input.gap,
        verbose=input.verbose,
        solver_options=input.solver_options
    )
    master_optimizer = new_master_optimizer(
        capped_time_limit(input.time_limit, BENDERS_MASTER_TIME_LIMIT))
    # A master solve, from scratch (the LP is re-sent from JuMP's cache: HiGHS
    # kept internal state of the solve before the cuts were added), and as a
    # monolithic master is solved: once more with the solver's retry
    # parameters when it ends `retry_worthy` (`optimize_retrying!`)
    function solve_master!()
        set_optimizer(master_model, master_optimizer)
        optimize_retrying!(master_model, numerical_retry_params(master_model),
                           "Benders master")
    end
    # The master's recourse of a plan, discounted
    recourse(at) = sum(discount(y) * at(t) for ((y, _), t) in theta; init = 0.0)

    # The best iteration's plan and its cost: the master as solved if that
    # is the last solve, otherwise re-solved with what the days read of it
    # fixed to the best values (`recover_benders_plan!`). The master then
    # gives the rest of the plan at its least cost: a point inside the level
    # set also holds slack it does not need (adequacy, budget), which its
    # upper bound counted, so the plan costs that bound at most.
    # With record_unit_operation, the plan's unit operation and asset costs
    unit_ops(op) = op === nothing ? UnitOperation[] :
        [add_unit_asset_costs!(op, vars, input, nothing)]
    function best_solution(last_solved_iter; status = MOI.OPTIMAL)
        if best_iter == 0
            @warn "Benders: no iteration solved every day subproblem; " *
                  "returning the last master solution."
            solve_master!()
            has_values(master_model) || error("Benders: the master has no plan to " *
                "return: $(termination_status(master_model)).")
            warn_curtailment_excess(iter_excess)
            return extract_master_solution_from_benders(master_model, vars, input,
                                                        year_operational_costs;
                                                        unit_operation = unit_ops(iter_op),
                                                        re_energy = iter_re,
                                                        re_demand = year_demand), iter_excess, best_ub
        end
        objective = best_ub
        if best_iter != last_solved_iter || !best_loaded
            recover_benders_plan!(master_model, best_values, master_optimizer) ||
                error("Benders: the plan of iteration $(best_iter) (the best upper " *
                      "bound) could not be recovered from the master: " *
                      "$(termination_status(master_model)).")
            first_stage = objective_value(master_model) - recourse(value)
            objective = min(best_ub, first_stage +
                sum(discount(y) * best_year_ops[y] for y in 1:num_years; init = 0.0))
        end
        warn_curtailment_excess(best_excess)
        return extract_master_solution_from_benders(master_model, vars, input, best_year_ops;
                                                    objective, status,
                                                    unit_operation = unit_ops(best_op),
                                                    re_energy = best_re,
                                                    re_demand = year_demand), best_excess, objective
    end
    excess_mwh(entries) = sum(e.excess_mwh for e in entries; init = 0.0)

    iterations = 0
    master_status = MOI.OPTIMIZE_NOT_CALLED
    for iter in 1:max_iterations
        # ----- Solve master -----
        t_master = time()
        solve_master!()
        master_status = termination_status(master_model)
        master_solved = master_status == MOI.OPTIMAL || master_status == MOI.LOCALLY_SOLVED
        if !master_solved && master_status in LIMIT_STATUSES &&
           !limit_with_feasible_point(master_model) &&
           (!has_time_limit(input.time_limit) ||
            input.time_limit > BENDERS_MASTER_TIME_LIMIT)
            # The cuts make the master larger every iteration
            limit_text = has_time_limit(input.time_limit) ?
                "$(input.time_limit) s" : "0 = no limit"
            @warn "Benders: the master stopped at $(master_status) at iteration " *
                  "$(iter) without a plan; solving it again, and the next ones, " *
                  "with solver.time_limit ($(limit_text))."
            master_optimizer = new_master_optimizer(input.time_limit)
            solve_master!()
            master_status = termination_status(master_model)
            master_solved = master_status == MOI.OPTIMAL || master_status == MOI.LOCALLY_SOLVED
        end
        if !master_solved && limit_with_feasible_point(master_model)
            # A master stopped at a limit (time, iterations…) still holds a
            # feasible plan: evaluate it, but its objective is no lower bound
            @warn "Benders: the master stopped at $(master_status) at iteration " *
                  "$(iter) with a feasible plan; using it (the lower bound is the " *
                  "solver's bound or the previous one). Raise solver.time_limit " *
                  "to solve it to optimality."
        elseif !master_solved
            @warn "Benders: Master solve failed at iteration $(iter): $(master_status)"
            if !isempty(debug_lp_dir) && iter <= 5
                lp = joinpath(debug_lp_dir, "benders_master_failed_iter$(iter).lp")
                try
                    write_to_file(master_model, lp)
                    @info "  Debug LP written to $(lp)"
                catch; end
            end
            break
        end
        iterations = iter
        t_master = time() - t_master

        lb = master_solved ? objective_value(master_model) :
             limited_master_lower_bound(master_model, lb_history)
        push!(lb_history, lb)

        # ----- The master's plan -----
        point = Dict{VariableRef, Float64}(v => value(v) for v in master_variables)
        # Each year's recourse in the plan: the sum of its days'
        theta_plan = Dict{Int, Float64}()
        for ((y, _), t) in theta
            theta_plan[y] = get(theta_plan, y, 0.0) + point[t]
        end
        if verbose_benders
            @info "Benders iteration $(iter): LB = $(round(lb, digits=2)), " *
                  "inv_cost = $(round(value(inv_cost_expr), digits=0)), " *
                  "Σθ(\$) = $(round(sum(Base.values(theta_plan); init = 0.0), sigdigits=6))"
            log_benders_plan(vars, input)
        end

        # ----- The point the subproblems are solved at -----
        at_master = true
        # Whether the master still holds the solution `point` was read from
        loaded = true
        t_level = time()
        if isfinite(best_ub) && continuous_master && !confirming
            inside = benders_level_point!(master_model, master_optimizer,
                                          lb + BENDERS_LEVEL * (best_ub - lb))
            loaded = false
            if inside === nothing
                @warn "Benders: no plan found inside the level set at iteration " *
                      "$(iter); solving the days at the master's plan."
            else
                point = inside
                at_master = false
            end
        end
        t_level = time() - t_level
        val = v -> point[v]

        # ----- Solve the subproblem of each day -----
        t_days = time()
        outcomes = evaluate(plan_vector(point), iter)
        t_days = time() - t_days
        total_operational_cost = 0.0
        year_operational_costs = zeros(num_years)
        all_subproblems_solved = true
        iter_op = new_op()
        iter_re = new_re()
        raw_excess = Tuple{String, Int, Float64, Float64, Float64, Float64}[]
        # Each year's outcome for the log: (:optimal | :failed, cost by
        # term, the days that failed and why)
        year_terms = Dict{Int, Dict{String, Float64}}()
        year_failed = Dict{Int, Vector{String}}()
        for (y, d) in units
            o = outcomes[(y, d)]
            if !o.solved
                all_subproblems_solved = false
                push!(get!(() -> String[], year_failed, y), "day $(d) $(o.status)")
                @warn "Benders: Subproblem of year $(y), day $(d) failed after retry: " *
                      "$(o.status)"
                isempty(o.debug_lp) || @info "  Debug LP written to $(o.debug_lp)"
                continue
            end
            year_operational_costs[y] += o.cost
            total_operational_cost += discount(y) * o.cost
            mergewith!(+, get!(() -> Dict{String, Float64}(), year_terms, y), o.terms)
            for (s, (energy, generation)) in enumerate(o.re)
                before = get(iter_re, (s, y), (0.0, 0.0))
                iter_re[(s, y)] = (before[1] + energy, before[2] + generation)
            end
            append!(raw_excess, o.excess)
            if iter_op !== nothing && o.operation !== nothing
                mergewith!(+, iter_op.energy, o.operation.energy)
                mergewith!(+, iter_op.operating_cost, o.operation.operating_cost)
                mergewith!(+, iter_op.fuel_cost, o.operation.fuel_cost)
                merge!(iter_op.fuel_growth, o.operation.fuel_growth)
            end
        end
        iter_excess = benders_year_excess(raw_excess)
        year_diag = Dict{Int, Any}(
            y => haskey(year_failed, y) ?
                (:failed, Dict{String, Float64}(), join(year_failed[y], ", ")) :
                (:optimal, get(year_terms, y, Dict{String, Float64}()), "")
            for y in unique!(first.(units)))

        # ----- Compute upper bound -----
        # UB = first-stage cost (investment + life ext + decomm + slack) + actual operational cost
        # The master objective includes θ × discount, so subtract that; both
        # at the point solved
        master_first_stage = value(val, objective_function(master_model)) - recourse(val)
        ub = master_first_stage + total_operational_cost
        # Only an iteration whose subproblems all solved gives an upper bound
        # (the master's plan confirming a converged point is taken when it
        # is within the tolerance too)
        if all_subproblems_solved &&
           (ub < best_ub || (confirming && ub - lb <= tolerance * max(abs(ub), 1e-10)))
            best_ub = ub
            best_iter = iter
            best_year_ops = copy(year_operational_costs)
            best_op = iter_op
            best_re = iter_re
            best_excess = iter_excess
            best_values = Dict{VariableRef, Float64}(v => point[v] for v in link_vars)
            best_at_master = at_master
            best_loaded = loaded
        end
        push!(ub_history, best_ub)

        # ----- Check convergence -----
        # The bounds have met when the upper one is within the tolerance of
        # the lower one, or below it: a point inside the level set holds
        # the master's rows to the interior point's tolerance only, and the
        # cost of its plan may come out that much too low (a one-bus case:
        # 10⁻⁶ below the optimum, and the gap in absolute value never
        # closed). MacroEnergySolvers.jl ends on a negative gap as well.
        gap = isfinite(best_ub) ? (best_ub - lb) / max(abs(best_ub), 1e-10) : Inf
        if verbose_benders
            @info "  UB = $(round(best_ub, digits=2)), gap = $(round(gap*100, digits=4))%, " *
                  "first_stage = $(round(master_first_stage, digits=0)), " *
                  "total_ops = $(round(total_operational_cost, digits=0))" *
                  (at_master ? "" : " (solved inside the level set)")
            log_benders_years(year_diag, theta_plan,
                              year_operational_costs, discount, input.base_year)
            seconds = [o.seconds for o in Base.values(outcomes)]
            @debug "    seconds: master $(round(t_master, digits=1)), level set " *
                   "$(round(t_level, digits=1)), days $(round(t_days, digits=1)) " *
                   "(their solves $(round(sum(seconds; init = 0.0), digits=1)), the " *
                   "slowest $(round(maximum(seconds; init = 0.0), digits=1)))"
        end

        if gap < tolerance && !best_at_master && !confirming && iter < max_iterations
            confirming = true
        elseif gap < tolerance
            @info "Benders: Converged in $(iter) iterations (gap = $(round(abs(gap)*100, digits=4))%)"
            -gap > tolerance &&
                @warn "Benders: the lower bound passes the cost of the best plan by " *
                      "$(round(-gap * 100, sigdigits = 3)) %, more than the tolerance: " *
                      "that plan was solved at a point inside the level set, which " *
                      "holds the master's rows to the solver's tolerance only, and " *
                      "the master's own plan did not confirm it."
            solution, excess, objective = best_solution(iter)
            return BendersResult(
                solution, objective, iter, abs(gap),
                lb_history, ub_history,
                time() - start_time, true, excess_mwh(excess)
            )
        end

        # ----- Add cuts -----
        # One per day that solved, in the size of the day's cost
        n_cuts = 0
        for (y, d) in units
            o = outcomes[(y, d)]
            o.solved || continue
            cut = BendersCut(o.intercept, [(variable(i), π) for (i, π) in o.gradient])
            add_optimality_cut!(master_model, theta[(y, d)], cut,
                                "benders_cut_y$(y)_d$(d)_iter$(iter)";
                                size = max(abs(o.intercept), abs(o.cost)))
            n_cuts += 1
        end
        if verbose_benders
            @info "  Added $(n_cuts) cuts"
        end
    end

    # If the loop broke before any successful master solve, no lower bound was
    # ever established. Surface a clear, actionable error instead of crashing on
    # an empty lb_history (BoundsError).
    if isempty(lb_history)
        error(
            "Benders master problem was infeasible/unsolved on the first " *
            "iteration; no lower bound was established. This usually means the " *
            "investment master is over-constrained — e.g. an RE-penetration " *
            "target the candidate technologies cannot meet, or too tight an " *
            "investment budget. Set ESFEX_BENDERS_DEBUG_LP=1 to write the " *
            "master LP (benders_master_failed_iter1.lp) to the run's logs folder."
        )
    end

    # Reached max iterations (or a master solve failed) without convergence.
    # Cuts were added after the last solve, so the best iteration's plan is
    # always re-solved with its values fixed. The plan is the best found, not
    # one proven optimal: its status says why the loop stopped
    stop_status = iterations == max_iterations ? MOI.ITERATION_LIMIT : master_status
    solution, excess, objective = best_solution(-1; status = stop_status)
    final_gap = isfinite(objective) ?
        abs(objective - lb_history[end]) / max(abs(objective), 1e-10) : Inf
    @warn (iterations == max_iterations ?
           "Benders: Max iterations ($(max_iterations)) reached. " :
           "Benders: Stopped after $(iterations) iterations without converging. ") *
          "Final gap = $(round(final_gap * 100, digits=4))%"
    return BendersResult(
        solution, objective, iterations, final_gap,
        lb_history, ub_history,
        time() - start_time, false, excess_mwh(excess)
    )

    finally
        close_days()
    end
end

# =============================================================================
# Solution Extraction
# =============================================================================

"""
    extract_master_solution_from_benders(model, vars, input, year_operational_costs;
                                         objective=nothing, status=nothing,
                                         unit_operation=UnitOperation[], re_energy=nothing,
                                         re_demand=nothing)

Extract a MasterProblemResult from the Benders master solution.
Reuses the logic from extract_master_solution but provides operational costs
from subproblem solves instead of embedded variables, and `objective` (the
plan's upper bound) instead of the master's objective when given.
`status` is the status of the Benders run when it is not that of the
master's last solve (a plan the loop did not prove optimal).
`unit_operation` is the existing units' operation in the plan's subproblems,
`re_energy` each system's renewable and total generation per year in them
(the achieved RE share, `master_re_shares`), and `re_demand` each system's
demand per year (the renewable share of demand, `benders_re_demand_shares`).
"""
function extract_master_solution_from_benders(
    model::Model,
    vars::MasterProblemVariables,
    input::MasterProblemInput,
    year_operational_costs::Vector{Float64};
    objective::Union{Nothing, Float64} = nothing,
    status::Union{Nothing, MOI.TerminationStatusCode} = nothing,
    unit_operation::Vector{UnitOperation} = UnitOperation[],
    re_energy::Union{Nothing, AbstractDict} = nothing,
    re_demand::Union{Nothing, AbstractDict} = nothing
)::MasterProblemResult
    # Use existing extraction (it handles investment vars, cumulative caps, etc.)
    result = extract_master_solution(model, vars, input)
    measured = re_energy !== nothing && !isempty(re_energy)
    re_by_year, re_by_system = measured ? master_re_shares(input, re_energy) :
        (result.re_penetration_by_year, result.re_penetration_by_system)
    re_demand_share = measured && re_demand !== nothing ?
        benders_re_demand_shares(vars, input, re_energy, re_demand) :
        result.re_demand_share_by_system

    # The master's own result with what the subproblems give instead: every
    # other field stays (listing them one by one dropped the fields added
    # since, the money counted against the budget among them)
    return with_fields(result;
        status = status === nothing ? result.status : status,
        objective = objective === nothing ? result.objective : objective,
        total_operational_cost_by_year = year_operational_costs,
        re_penetration_by_year = re_by_year,
        re_penetration_by_system = re_by_system,
        unit_operation = unit_operation,
        re_demand_share_by_system = re_demand_share)
end

"""
    benders_re_demand_shares(vars, input, re_energy, re_demand) -> Dict{String, Vector{Float64}}

Each system's renewable generation over its demand per year in the plan's
subproblems, by system name: what the monolithic master reports from its
`re_energy_ratio` (`master_re_demand_shares`), for the same systems and
years. The Benders master holds that ratio only for the years a later year
of its horizon is measured from, so its own value is 0 in the last year,
the one a myopic run measures its next year from.
"""
function benders_re_demand_shares(vars::MasterProblemVariables, input::MasterProblemInput,
                                  re_energy::AbstractDict, re_demand::AbstractDict)
    systems = master_systems(input)
    num_years = length(input.years)
    out = Dict{String, Vector{Float64}}(sr.name => zeros(num_years) for sr in systems)
    for (s, y) in keys(vars.re_energy_ratio)
        1 <= s <= length(systems) && 1 <= y <= num_years || continue
        demand = get(re_demand, y, Float64[])
        s <= length(demand) && demand[s] > 0 || continue
        out[systems[s].name][y] = first(get(re_energy, (s, y), (0.0, 0.0))) / demand[s]
    end
    return out
end
