"""
contingency_limits.jl - Post-contingency branch limits of the SCOPF, on demand

A network of L branches (lines and transformers) has 2·L·(L-1) limits per
step (branch l after the outage of branch k, in each direction), 3.4 million
in a 48 h window of one case, and few of them bind. The model is solved without them, the flows after every outage
are computed from the solution with the LODF, the limits passed are added,
and the model is solved again until none is (`optimize_contingencies!`), as
PowerModelsSecurityConstrained does in `run_c1_scopf_ptdf_cuts!`.
"""

import MathOptInterface as MOI
using JuMP: ConstraintRef, set_objective_coefficient, primal_status

"""
    ContingencyLimits

The post-contingency limits of a model (`model.ext[:contingency_limits]`):
what each one is made of, and those the model already holds.
"""
struct ContingencyLimits
    lodf::Vector{Matrix{Float64}}           # by set of branches in service: [l, k]; 0 = l has no limit after the outage of k
    step_lodf::Vector{Int}                  # the one of each step
    caps::Matrix{Float64}                   # MW, [l, t]
    flows::Vector{Vector{VariableRef}}      # `power_flow_by_line`
    price::Float64                          # of an overload, per MW and step
    step_cost::Float64                      # the same in the objective (× step length)
    cost::AffExpr                           # Σ price × overload: `n1_security_shortfall_cost`
    over::Dict{Tuple{Int, Int}, VariableRef}            # (l, t) → worst overload of l
    rows::Dict{NTuple{4, Int}, ConstraintRef}           # (l, k, t, ±1) → its row
end

"""
    contingency_limits(vars, input, cost::AffExpr) -> ContingencyLimits

The limits |f_l + LODF[l,k] f_k| ≤ cap_l,t + over_l,t of every pair of
branches with a capacity and a non-negligible LODF, none of them in the model
yet. The branches are those of the DC flow, lines and transformers, numbered
and directed as its flows (`power_flow_by_line`), with the factors
(`outage_factors`) of the ones in service at each step (`angle_network`) and
their capacity after the scheduled derating.
"""
function contingency_limits(vars::PowerSystemVariables, input::PowerSystemInput, cost::AffExpr)
    net = vars.angle_network
    branches = TransmissionDC(input.network)
    hours = input.temporal.hours
    caps = [branches.line_capacities[l] * branch_outage_factor(input, branches.line_ids[l], t)
            for l in eachindex(net.lines), t in 1:hours]
    counts = branches.line_capacities .> 0
    lodf = map(net.patterns) do in_service
        d = outage_factors(net, in_service, input.network.num_buses)
        for k in eachindex(net.lines), l in eachindex(net.lines)
            (l != k && counts[l] && counts[k] && abs(d[l, k]) >= 1e-6) || (d[l, k] = 0.0)
        end
        d
    end
    tres = input.temporal.resolution_hours > 0 ? input.temporal.resolution_hours : 1
    return ContingencyLimits(lodf, net.step_pattern, caps, vars.power_flow_by_line,
        input.loss_of_reserve_static, tres * input.loss_of_reserve_static, cost,
        Dict{Tuple{Int, Int}, VariableRef}(), Dict{NTuple{4, Int}, ConstraintRef}())
end

# How far a post-contingency flow may pass its limit (MW, and relative to it)
const CONTINGENCY_TOL_MW = 1e-4
const CONTINGENCY_RTOL = 1e-6

"""
    violated_contingencies(limits) -> Vector{NTuple{4, Int}}

The limits (l, k, t, ±1) the solution passes and the model does not hold.
"""
function violated_contingencies(limits::ContingencyLimits)
    n, hours = size(limits.caps)
    f = [value(limits.flows[l][t]) for l in 1:n, t in 1:hours]
    room = limits.caps .* (1 + CONTINGENCY_RTOL) .+ CONTINGENCY_TOL_MW
    for (lt, v) in limits.over
        room[lt...] += value(v)
    end
    found = NTuple{4, Int}[]
    for t in 1:hours, k in 1:n
        f[k, t] == 0 && continue
        lodf = limits.lodf[limits.step_lodf[t]]
        for l in 1:n
            d = lodf[l, k]
            d == 0 && continue
            post = f[l, t] + d * f[k, t]
            abs(post) > room[l, t] || continue
            row = (l, k, t, post > 0 ? 1 : -1)
            haskey(limits.rows, row) || push!(found, row)
        end
    end
    return found
end

"""
    add_contingency_limits!(model, limits, which)

Add the limits `which` ((l, k, t, ±1) each) to the model:
`f_l + LODF[l,k] f_k ≤ cap_l,t + over_l,t` (`scopf_line*_outage*_t*_pos`) or
`≥ -cap_l,t - over_l,t` (`..._neg`),
with the branch's overload `over_l,t` (`scopf_over_l*_t*`), one for all the
outages, priced in the objective with the first of them.
"""
function add_contingency_limits!(model, limits::ContingencyLimits, which)
    for (l, k, t, dir) in which
        over = get!(limits.over, (l, t)) do
            v = @variable(model, lower_bound = 0, base_name = "scopf_over_l$(l)_t$(t)")
            set_objective_coefficient(model, v, limits.step_cost)
            add_to_expression!(limits.cost, limits.price, v)
            v
        end
        post = limits.flows[l][t] + limits.lodf[limits.step_lodf[t]][l, k] * limits.flows[k][t]
        row = "scopf_line$(l)_outage$(k)_t$(t)"
        limits.rows[(l, k, t, dir)] = dir > 0 ?
            @constraint(model, post <= limits.caps[l, t] + over, base_name = row * "_pos") :
            @constraint(model, post >= -limits.caps[l, t] - over, base_name = row * "_neg")
    end
    return
end

"""
    has_dispatch(termination, primal) -> Bool

Whether a solve that ended so gives a dispatch, every one the adapter
accepts: a solved model, or the feasible point of a solve stopped at a limit.
A solved model counts whatever its primal status: HiGHS ends `OPTIMAL` with
`INFEASIBLE_POINT` when the unscaled solution misses a row by more than its
tolerance, and leaving there would keep a dispatch with outages unchecked.
"""
has_dispatch(termination, primal) =
    termination in (MOI.OPTIMAL, MOI.ALMOST_OPTIMAL, MOI.LOCALLY_SOLVED) ||
    (termination in (MOI.TIME_LIMIT, MOI.ITERATION_LIMIT, MOI.NODE_LIMIT, MOI.SOLUTION_LIMIT,
                     MOI.OBJECTIVE_LIMIT, MOI.MEMORY_LIMIT, MOI.OTHER_LIMIT) &&
     primal == MOI.FEASIBLE_POINT)

"""
    optimize_contingencies!(solve!, model; kwargs...)

Run `solve!()`, then add the post-contingency limits the solution passes and
solve again until it passes none. The result is the optimum of the model with
every limit: one left out holds at the solution, and its dual is 0. A model
without them is solved once. Limits added stay for the next solve.

It is one solve of the model for whoever repeats solves, the line losses
(`optimize_line_losses!`) and the retry of a solve that stalls
(`solve_retrying!`). A solve whose point is no answer (`has_dispatch`) says
nothing about the flows and is returned as it is. With integers each round
solves the MIP to its gap.
"""
function optimize_contingencies!(solve!, model; kwargs...)
    solve!()
    limits = get(model.ext, :contingency_limits, nothing)
    limits isa ContingencyLimits || return
    rounds = 0
    while has_values(model) && has_dispatch(termination_status(model), primal_status(model))
        found = violated_contingencies(limits)      # read before the model changes
        isempty(found) && break
        rounds += 1
        add_contingency_limits!(model, limits, found)
        @debug "Contingencies: round $(rounds), $(length(found)) limits passed, " *
               "$(length(limits.rows)) in the model"
        optimize_like_first!(model; kwargs...)
    end
    return
end

# The limits of a copy of `model`, over the copy's columns and rows: the copy
# checks them for its own solution. The cost breakdown reads the original.
function copy_contingency_limits!(new_model, model, reference_map)
    limits = get(model.ext, :contingency_limits, nothing)
    limits === nothing && return
    new_model.ext[:contingency_limits] = ContingencyLimits(
        limits.lodf, limits.step_lodf, limits.caps,
        [VariableRef[reference_map[x] for x in pf] for pf in limits.flows], limits.price, limits.step_cost, AffExpr(0.0),
        Dict(lt => reference_map[v] for (lt, v) in limits.over),
        Dict{NTuple{4, Int}, ConstraintRef}(r => reference_map[c] for (r, c) in limits.rows))
    return
end
