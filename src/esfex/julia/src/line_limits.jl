"""
line_limits.jl - Line limits of the master problem, on demand

A master writes two limits per branch (lines and transformers) and step of
every day of its years, and few of them hold a flow back: none in a 26-year
plan of a 136-node network with 266 branches, whose 1.3 million limit rows
kept the solver busy for two thirds of its time. The master is solved without
the limits of the branches Kirchhoff's voltage law ties, the flows of the
solution are checked against them, the branches that pass one get their limits
for all their steps, and the master is solved again until none does
(`optimize_on_demand!`), as PowerModels' `solve_opf_branch_power_cuts!` and
as the SCOPF's contingencies here (`optimize_contingencies!`).

Every round is a whole solve of the plan, even for one small line. A plan of
two days with the same years (`congested_branches`) loads the branches in
nearly the same order as the plan of all its days, and tells before the first
solve which ones to give their limits (`write_expected_limits!`).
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
    written::Vector{Int}        # branches whose limits went into the model
    rounds::Int                 # solves that found a branch over its limit
    # The branches to write before the first solve (`write_expected_limits!`)
    expected::Union{Nothing, Function}
end

LineLimits() = LineLimits(Dict{Int, Vector{WaitingLimit}}(), String[], Int[], 0, nothing)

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
    lines_over_limit(limits, solved) -> (Vector{Int}, Float64)

The branches whose flow in the solution `solved` (`SolvedValues`) passes a
limit that waits, and the highest flow among them relative to its limit.
"""
function lines_over_limit(limits::LineLimits, solved)
    found = Int[]
    worst = 0.0
    for (ℓ, steps) in limits.steps
        over = false
        for s in steps
            cap = solved(s.capacity) * s.factor
            f = abs(solved(s.flow))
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
        push!(limits.written, ℓ)
    end
    return
end

# The branches that get their limits before the first solve: those over their
# limit in the plan of two days and the most loaded ones after them. The level
# of the loads depends on the days (the most loaded line of an hourly plan of
# 15 days, at 134 % of its limit, is at 48 % of it in two days), their order
# hardly does
const EXPECTED_BRANCHES = 15

# Fewest days a year for a plan of two days before the plan: of four, it is half
const EXPECTED_MIN_DAYS = 5

"""
    branch_loads(limits, solved) -> Vector{Tuple{Float64, Int}}

The highest flow of each branch whose limit waits, relative to its limit, in
the solution `solved` (`SolvedValues`), the most loaded first.
"""
function branch_loads(limits::LineLimits, solved)
    loads = [(maximum(abs(solved(s.flow)) / (solved(s.capacity) * s.factor) for s in steps), ℓ)
             for (ℓ, steps) in limits.steps]
    return sort!(loads; by = ((load, ℓ),) -> (-load, ℓ))
end

"""
    expected_branches(loads) -> Vector{Int}

The branches of `loads` (`branch_loads`) over their limit and the
`EXPECTED_BRANCHES` most loaded after them.
"""
function expected_branches(loads)
    over = count(>(1 + LINE_LIMIT_RTOL), first.(loads))
    return last.(loads[1:min(over + EXPECTED_BRANCHES, end)])
end

"""
    write_expected_limits!(model, limits)

Before the first solve of `model`, write the limits of the branches its plan
of two days loads most (`limits.expected`, set by `expect_congestion!`). It is
only a guess: the solve still checks the flows of every branch that waits.
"""
function write_expected_limits!(model, limits::LineLimits)
    expected, limits.expected = limits.expected, nothing
    # Nothing to tell apart in a small network
    (expected === nothing || length(limits.steps) <= EXPECTED_BRANCHES) && return
    lines = filter(ℓ -> haskey(limits.steps, ℓ), expected())
    isempty(lines) || add_line_limits!(model, limits, lines)
    return
end

"""
    carry_line_limits!(model, before)

Start the master `model` with the line limits a solved master of the same
network ended with, in place of a plan of two days: a round of the retirement
by net present value builds the plan again without some units. `before` is that
master or its branches with limits.
"""
function carry_line_limits!(model, before::Vector{Int})
    limits = get(model.ext, :line_limits, nothing)
    limits isa LineLimits || return
    limits.expected = nothing
    lines = filter(ℓ -> haskey(limits.steps, ℓ), before)
    isempty(lines) || add_line_limits!(model, limits, lines)
    return
end

function carry_line_limits!(model, before::Model)
    solved = get(before.ext, :line_limits, nothing)
    solved isa LineLimits && carry_line_limits!(model, solved.written)
    return
end

"""
    write_waiting_rows!(model)

Write every line limit and every battery's reserve that waits. The model is
then the one with all its rows, as a file of it must be for whoever solves
that file (`write_lp` of the adapters), and its next solve finds none to add.
"""
function write_waiting_rows!(model)
    limits = get(model.ext, :line_limits, nothing)
    limits isa LineLimits && !isempty(limits.steps) &&
        add_line_limits!(model, limits, sort!(collect(keys(limits.steps))))
    reserves = waiting_reserves(model)
    reserves === nothing || write_battery_reserves!(model, reserves)
    return
end

"""
    optimize_on_demand!(solve!, model)

Run `solve!()`, in a master with the limits of the branches expected to need
them (`write_expected_limits!`), then write what waits and the solution does
not respect, and solve again until it respects everything: in a master, the
limits of the branches whose flow passes one, for all their steps
(`lines_over_limit`); in an economic dispatch, the energy behind the
batteries' reserve, in the rows that lack it (`rows_short_of_energy`).
The result is the optimum of the model with every row: one left out holds at
the solution, and its dual is 0. A model where nothing waits is solved once.
Rows written stay for the next solve.

Every round is a whole solve, and with integers each one solves the MIP to
its gap. The master's solver starts again from the model
(`detach_solver!`); a dispatch window's takes the few new rows and goes on
from its last solution where its method can. A solve whose point is no answer
(`has_dispatch`) says nothing about the rows and is returned as it is.
"""
function optimize_on_demand!(solve!, model)
    limits = get(model.ext, :line_limits, nothing)
    limits === nothing || write_expected_limits!(model, limits)
    solve!()
    reserves = waiting_reserves(model)
    limits === nothing && reserves === nothing && return
    solves = 1
    while (limits !== nothing && !isempty(limits.steps)) ||
          (reserves !== nothing && !isempty(reserves.waiting))
        has_values(model) && has_dispatch(termination_status(model), primal_status(model)) || break
        solved = SolvedValues(model)        # read before the model changes
        lines, worst = limits === nothing ? (Int[], 0.0) : lines_over_limit(limits, solved)
        rows, short = reserves === nothing ? (Int[], 0.0) : rows_short_of_energy(reserves, solved)
        isempty(lines) && isempty(rows) && break
        limits === nothing || detach_solver!(model)
        if !isempty(lines)
            limits.rounds += 1
            add_line_limits!(model, limits, lines)
            @info "Line limits: solve $(solves), $(length(lines)) branch(es) over their " *
                  "limit (up to $(round(100 * worst; digits = 1)) % of it); the model holds the " *
                  "limits of $(length(limits.written)) of " *
                  "$(length(limits.written) + length(limits.steps)) " *
                  "branches now and is solved again" _group = :line_limits
        end
        if !isempty(rows)
            waiting = length(reserves.waiting)
            write_battery_reserves!(model, reserves, rows)
            @debug "Battery reserve: solve $(solves), $(length(rows)) of $(waiting) reserve row(s) " *
                   "without the stored energy they need (up to $(round(short; digits = 1)) MW); " *
                   "the model holds the energy of their batteries now and is solved again"
        end
        solve!()
        solves += 1
    end
    return
end
