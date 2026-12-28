"""
line_limits.jl - Line limits of the master problem, on demand

A master writes two limits per branch (lines and transformers) and step of
every day of its years, and few of them hold a flow back: none in a 26-year
plan of a 136-node network with 266 branches, whose 1.3 million limit rows
kept the solver busy for two thirds of its time. The master is solved without
the limits of the branches Kirchhoff's voltage law ties, the flows of the
solution are checked against them, the branches that pass one get their limits
for all their steps, and the master is solved again until none does
(`optimize_line_limits!`), as PowerModels' `solve_opf_branch_power_cuts!` and
as the SCOPF's contingencies here (`optimize_contingencies!`).
"""

"""
    WaitingLimit

The two limits of a branch at one step, `|flow| ≤ capacity × factor`, not in
the model yet.
"""
struct WaitingLimit
    flow::VariableRef
    capacity::Union{Float64, AffExpr}   # MW; with what the plan builds on the branch
    factor::Float64                     # scheduled derating of the step
    step::Int
    day::Int                            # position of its day in `LineLimits.suffixes`
end

"""
    LineLimits

The line limits of a model that wait for a flow to pass them
(`model.ext[:line_limits]`): by branch, its steps in every day of the plan.
A model without the entry writes every limit when it is built.
"""
mutable struct LineLimits
    steps::Dict{Int, Vector{WaitingLimit}}
    suffixes::Vector{String}    # name suffix of each day (`name_suffix`)
    written::Int                # branches whose limits went into the model
    rounds::Int                 # solves that found a branch over its limit
end

LineLimits() = LineLimits(Dict{Int, Vector{WaitingLimit}}(), String[], 0, 0)

"""
    line_limit_waits(transmission, ℓ, factor) -> Bool

Whether the limit of branch `ℓ` at a step with outage factor `factor` can wait
for a flow to pass it: the branch exists (0.1 MW or more), is not a DC line and
is in service, so that Kirchhoff's voltage law sets its flow from the
injections (`branches_in_service`). A candidate corridor and a DC line are
links: nothing but the limit holds their flow, and the limit of a candidate is
what makes the plan build it. A branch out of service carries nothing because
its limit is 0. Those limits are written with the model.
"""
line_limit_waits(transmission::TransmissionDC, ℓ::Int, factor::Real) =
    transmission.line_capacities[ℓ] >= BRANCH_MIN_MW && !transmission.controlled[ℓ] &&
    factor > 0

# The two limits of a branch at a step: `line_cap_pos_*` and `line_cap_neg_*`
function write_line_limit!(model, flow, capacity, factor, ℓ::Int, t::Int, sfx::AbstractString)
    limit_above!(model, flow, capacity * factor, () -> "line_cap_pos_l$(ℓ)_t$(t)$(sfx)")
    limit_below!(model, flow, -capacity * factor, () -> "line_cap_neg_l$(ℓ)_t$(t)$(sfx)")
    return
end

# How far a flow may pass its limit (MW, and relative to it), as a
# post-contingency flow (`CONTINGENCY_TOL_MW`)
const LINE_LIMIT_TOL_MW = 1e-4
const LINE_LIMIT_RTOL = 1e-6

"""
    lines_over_limit(limits) -> (Vector{Int}, Float64)

The branches whose flow in the solution passes a limit that waits, and the
highest flow among them relative to its limit.
"""
function lines_over_limit(limits::LineLimits)
    found = Int[]
    worst = 0.0
    for (ℓ, steps) in limits.steps
        over = false
        for s in steps
            cap = (s.capacity isa AffExpr ? value(s.capacity) : s.capacity) * s.factor
            f = abs(value(s.flow))
            f > cap * (1 + LINE_LIMIT_RTOL) + LINE_LIMIT_TOL_MW || continue
            over = true
            worst = max(worst, f / cap)
        end
        over && push!(found, ℓ)
    end
    return sort!(found), worst
end

"""
    detach_solver!(model)

Empty the solver of `model`, which takes the whole model again at the next
solve. A solver that holds a model takes new rows one at a time: HiGHS was
still adding 145 thousand limit rows to a plan of 3.6 million rows after 230 s,
and takes the plan in one piece in seconds. A model in direct mode has no copy
to pass again and keeps its solver.
"""
function detach_solver!(model)
    JuMP.mode(model) == JuMP.DIRECT || MOI.Utilities.reset_optimizer(model)
    return
end

"""
    add_line_limits!(model, limits, lines)

Write the limits of the branches `lines` for all their steps; they no longer
wait.
"""
function add_line_limits!(model, limits::LineLimits, lines)
    detach_solver!(model)
    for ℓ in lines
        for s in pop!(limits.steps, ℓ)
            write_line_limit!(model, s.flow, s.capacity, s.factor, ℓ, s.step, limits.suffixes[s.day])
        end
        limits.written += 1
    end
    return
end

"""
    write_waiting_line_limits!(model)

Write every line limit that waits. The model is then the one with all its
limits, as a file of it must be for whoever solves that file
(`MasterProblemAdapter.write_lp`), and its next solve finds none to add.
"""
function write_waiting_line_limits!(model)
    limits = get(model.ext, :line_limits, nothing)
    limits isa LineLimits && !isempty(limits.steps) &&
        add_line_limits!(model, limits, sort!(collect(keys(limits.steps))))
    return
end

"""
    optimize_line_limits!(solve!, model)

Run `solve!()`, then write the limits of the branches whose flow passes one
that waits, for all their steps, and solve again until no flow does. The
result is the optimum of the model with every limit: one left out holds at the
solution, and its dual is 0. A model without waiting limits is solved once.
Limits written stay for the next solve.

Every round is a whole solve: the solver starts again from the model
(`detach_solver!`). A solve whose point is no answer (`has_dispatch`) says
nothing about the flows and is returned as it is. With integers each round
solves the MIP to its gap.
"""
function optimize_line_limits!(solve!, model)
    solve!()
    limits = get(model.ext, :line_limits, nothing)
    limits isa LineLimits || return
    while has_values(model) && has_dispatch(termination_status(model), primal_status(model))
        found, worst = lines_over_limit(limits)     # read before the model changes
        isempty(found) && break
        limits.rounds += 1
        add_line_limits!(model, limits, found)
        @info "Line limits: solve $(limits.rounds), $(length(found)) branch(es) over their " *
              "limit (up to $(round(100 * worst; digits = 1)) % of it); the model holds the " *
              "limits of $(limits.written) of $(limits.written + length(limits.steps)) " *
              "branches now and is solved again" _group = :line_limits
        solve!()
    end
    return
end
