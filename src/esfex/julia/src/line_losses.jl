"""
line_losses.jl - Losses of the lines and transformers in the DC power flow

A branch that carries `f` MW loses `r f²` MW, with `r = R_pu / S_base` (1/MW),
half of it at each end (the bus balances of `add_dc_constraints!`). The
equality is not convex, so no LP holds it. `loss_model` says how the models
write it:

- `"quadratic"`: linearised around the flows of the last solve, in the
  balances of the two ends (no variable, no row of its own), and solved again
  until it holds: successive linear programming, as system operators update
  the losses of their DC market models (`optimize_line_losses!`).
- `"pwl"`: the secants of the curve as lower bounds of the loss, one solve,
  as PyPSA's `transmission_losses` (`add_loss_envelope!`). A line may lose
  more than the loss of its flow where that saves cost.
- `"linear"`: a constant fraction of the flow, written as `"pwl"` with one
  segment.
- `"none"`: no losses.
"""

const LOSS_MODELS = ("none", "linear", "pwl", "quadratic")

# Secants of the "pwl" model, as in PyPSA's `define_secant_loss_constraints`:
# its default relative error and its most segments per line
const PWL_LOSS_RTOL = 0.1
const PWL_LOSS_MAX_SEGMENTS = 20

# The "quadratic" model has converged when the losses of its last solve miss
# `r f²` of the flows by at most this share of them, all lines and steps
# summed, or by this many MW per line and step (lines that carry nothing)
const LOSS_MISMATCH_RTOL = 5e-3
const LOSS_MISMATCH_ATOL = 1e-4
const LOSS_MAX_SOLVES = 20
# Losses that hold with flows at their step limits are the optimum within
# those limits. They are taken once the cost of the last `LOSS_COST_SOLVES`
# solves stays within `LOSS_COST_RTOL` of their mean (`static_cost`)
const LOSS_COST_RTOL = 1e-4
const LOSS_COST_SOLVES = 5
# Step limits of the flows (`StepLimits`): the first one is `LOSS_STEP` of the
# line's largest flow, at least `LOSS_STEP_FLOOR` of its capacity
const LOSS_STEP = 0.5
const LOSS_STEP_FLOOR = 0.05
const LOSS_STEP_HITS = 3

# A physical branch has R well under 1 p.u.: guard against bad data
const MAX_LOSS_RESISTANCE = 50.0

"""
    LineLosses

The lossy line-steps of a model (`LossStep`, in `model.ext[:line_losses]`),
its loss model and how the last `optimize!` ended: `solves` and, for
`"quadratic"`, whether it `converged`. `bounds` keeps the limits each flow had
before the step limits.
"""
mutable struct LineLosses
    model::String
    steps::Vector{LossStep}
    bounds::Vector{Tuple{Float64, Float64}}
    solves::Int
    converged::Bool
end

"""
    line_losses!(model, loss_model) -> LineLosses

The model's lossy line-steps, created on first use. With `"quadratic"` every
`optimize!` of the model is `optimize_line_losses!` from then on.
"""
function line_losses!(model, loss_model::AbstractString)
    return get!(model.ext, :line_losses) do
        loss_model == "quadratic" && set_optimize_hook(model, optimize_line_losses!)
        LineLosses(loss_model, LossStep[], Tuple{Float64, Float64}[], 0, true)
    end::LineLosses
end

"""
    line_loss(loss_model, coef, flow) -> Float64

Loss (MW) of a branch that carries `flow` MW: `coef × flow²`, or
`coef × |flow|` in the linear model.
"""
line_loss(loss_model::AbstractString, coef::Real, flow::Real) =
    loss_model == "linear" ? coef * abs(flow) : coef * flow^2

"""
    loss_breakpoints(r, f_max, tolerance_mw, max_segments) -> Vector{Float64}

Breakpoints `0 = p_0 < p_1 < … < p_K = f_max` (MW) of the secants of the loss
curve `r × p²` (`r` in 1/MW) that keep each secant within `tolerance_mw` of the
curve, or within `PWL_LOSS_RTOL` of it once that is wider, as PyPSA places
them (`define_secant_loss_constraints`). A secant over `[a, b]` lies at most
`r (b - a)² / 4` above the curve, so the first `p_1 = 2 √(tolerance_mw / r)`;
then `p_k = p_{k-1} × max(k / (k - 1), 1 + 2 (rtol + √(rtol + rtol²)))`: equal
widths at the absolute tolerance first, then widths growing with the flow at
the relative one. A line whose capacity is below `p_1` has one segment. At
most `max_segments`: the last one then reaches `f_max` (wider than the
tolerance). Without a limit (`f_max = Inf`) the last secant goes on.
"""
function loss_breakpoints(r::Float64, f_max::Float64, tolerance_mw::Float64,
                          max_segments::Int)
    p1 = 2 * sqrt(tolerance_mw / r)
    step_rtol = 1 + 2 * (PWL_LOSS_RTOL + sqrt(PWL_LOSS_RTOL + PWL_LOSS_RTOL^2))
    bp = [0.0]
    factor = 1.0      # p_k / p_1
    k = 1
    while factor * p1 < f_max && length(bp) < max_segments
        push!(bp, factor * p1)
        k += 1
        factor *= max(k / (k - 1), step_rtol)
    end
    isfinite(f_max) && push!(bp, f_max)
    return bp
end

"""
    loss_value(step::LossStep, val = value) -> Float64

Loss (MW) of a branch at one step in the solution of its model: with
`"quadratic"`, that of the tangent the balances of the last solve hold.
`val` gives a variable's value.
"""
loss_value(s::LossStep, val::F = value) where {F} =
    s.ploss === nothing ? s.coef * s.at * (2 * val(s.pf) - s.at) : val(s.ploss)

"""
    add_loss_envelope!(model, loss_model, pf, coef, f_max, tolerance_mw, id) -> VariableRef

The loss (MW) of a branch at one step in `"pwl"` and `"linear"`: a variable
`ploss_<id>` above every secant of its curve, for either direction of the
flow `pf`, and below the loss at full flow, as PyPSA writes it. `f_max` is the
most the branch can carry, what investment can add included (`Inf` without a
limit). It equals the highest secant wherever losing energy costs,
and can lie above it elsewhere: at a bus with a negative price the loss saves
cost. PyPSA accepts that excess (Neumann, Hagenmeyer & Brown, 2022, sec. 4.4);
`line_loss_totals` measures it.
"""
function add_loss_envelope!(model, loss_model, pf, coef, f_max, tolerance_mw, id)
    ploss = @variable(model, lower_bound = 0.0, base_name = "ploss_$(id)")
    isfinite(f_max) && set_upper_bound(ploss, line_loss(loss_model, coef, f_max))
    secants = if loss_model == "linear"
        [(coef, 0.0)]
    else
        bp = loss_breakpoints(coef, f_max, tolerance_mw, PWL_LOSS_MAX_SEGMENTS)
        [(coef * (a + b), coef * a * b) for (a, b) in zip(bp[1:end-1], bp[2:end])]
    end
    for (k, (slope, offset)) in enumerate(secants)
        @constraint(model, ploss - slope * pf >= -offset, base_name = "loss_secant_pos_$(id)_k$(k)")
        @constraint(model, ploss + slope * pf >= -offset, base_name = "loss_secant_neg_$(id)_k$(k)")
    end
    return ploss
end

# Put in the balances the tangent of `r f²` at each flow of `flows`:
# `r f₀ (2 f - f₀)`, half of it leaving each end. A balance reads
# `injection - flows out - losses/2 = 0`, so the coefficient of the flow goes
# from -1 to -1 - r f₀ where it leaves and from 1 to 1 - r f₀ where it
# arrives. Only values of the matrix change, none appears in it: HiGHS takes
# 70 s to insert 97,000 of them one by one (a year of one case at 24 h steps).
function linearise_losses!(losses::LineLosses, flows::Vector{Float64})
    steps = losses.steps
    rows = [c for s in steps for c in s.balances]
    slopes = [out - s.coef * f for (s, f) in zip(steps, flows) for out in (-1.0, 1.0)]
    set_normalized_coefficient(rows, [s.pf for s in steps for _ in 1:2], slopes)
    # The constants `r f₀²/2` go to the right-hand sides
    change = Dict{eltype(rows), Float64}()
    for (s, f) in zip(steps, flows)
        for c in s.balances
            change[c] = get(change, c, 0.0) - s.coef * (f^2 - s.at^2) / 2
        end
        s.at = f
    end
    balances = collect(keys(change))
    set_normalized_rhs(balances, [normalized_rhs(c) + change[c] for c in balances])
    return
end

# Each flow within `steps` MW of `flows`, and within the limits it had
function limit_flows!(losses::LineLosses, flows::Vector{Float64}, steps::Vector{Float64})
    if isempty(losses.bounds)
        append!(losses.bounds,
                [(has_lower_bound(s.pf) ? lower_bound(s.pf) : -Inf,
                  has_upper_bound(s.pf) ? upper_bound(s.pf) : Inf) for s in losses.steps])
    end
    for (s, (lo, up), f, d) in zip(losses.steps, losses.bounds, flows, steps)
        # (a flow a solver's tolerance beyond its limit stays at the limit)
        lo, up = max(lo, min(f - d, up)), min(up, max(f + d, lo))
        isfinite(lo) ? set_lower_bound(s.pf, lo) :
            has_lower_bound(s.pf) && delete_lower_bound(s.pf)
        isfinite(up) ? set_upper_bound(s.pf, up) :
            has_upper_bound(s.pf) && delete_upper_bound(s.pf)
    end
    return
end

"""
    StepLimits

How far each flow may go from the last one (`limit`, MW), its last `move` and
how many times running it has reached the limit in that direction (`hits`).
"""
struct StepLimits
    limit::Vector{Float64}
    move::Vector{Float64}
    hits::Vector{Int}
end

function StepLimits(losses::LineLosses, flows::Vector{Float64})
    largest = Dict{Int, Float64}()
    for (s, f) in zip(losses.steps, flows)
        largest[s.line] = max(abs(f), get(largest, s.line, LOSS_STEP_FLOOR * s.capacity))
    end
    return StepLimits([LOSS_STEP * largest[s.line] for s in losses.steps], copy(flows),
                      zeros(Int, length(flows)))
end

# The limits after the flows have moved by `move` (`optimize_line_losses!`)
function update_steps!(steps::StepLimits, move::Vector{Float64})
    for k in eachindex(move)
        turned = move[k] * steps.move[k] < 0
        reached = abs(move[k]) >= 0.999 * steps.limit[k]
        steps.hits[k] = !reached || turned ? Int(reached) : steps.hits[k] + 1
        if turned
            # A line that investment can expand without end starts without limit
            steps.limit[k] = (isfinite(steps.limit[k]) ? steps.limit[k] : abs(move[k])) / 2
        elseif steps.hits[k] >= LOSS_STEP_HITS
            steps.limit[k] *= 2
            steps.hits[k] = 0
        end
        steps.move[k] = move[k]
    end
    return
end

"""
    static_cost(costs, gaps) -> Bool

Whether the cost has stopped moving: the costs of the last $(LOSS_COST_SOLVES) solves lie
within $(100 * LOSS_COST_RTOL) % of their mean, the static objective test of FICO's Xpress SLP for a
solution with active step bounds and its default count of iterations. Solves
that stop at a gap (`gaps`, a MIP's) do not tell costs closer than it apart,
so the largest of theirs is the tolerance where it is wider.
"""
function static_cost(costs::Vector{Float64}, gaps::Vector{Float64})
    length(costs) >= LOSS_COST_SOLVES || return false
    last = costs[end - LOSS_COST_SOLVES + 1:end]
    tolerance = max(LOSS_COST_RTOL, maximum(gaps[end - LOSS_COST_SOLVES + 1:end]))
    return maximum(last) - minimum(last) <= tolerance * abs(sum(last) / length(last))
end

# What the losses lack after the last of `LOSS_MAX_SOLVES` solves
function unconverged_losses(settled::Bool, held::Int, costs::Vector{Float64}, mismatch::Float64)
    settled || return "they still miss those of the flows by $(round(100 * mismatch; digits = 2)) %"
    last = costs[end - LOSS_COST_SOLVES + 1:end]
    mean = abs(sum(last) / length(last))
    moved = mean > 0 ? (maximum(last) - minimum(last)) / mean : 0.0
    return "$(held) flows are still at their step limit and the cost has moved by " *
           "$(round(100 * moved; digits = 3)) % over the last $(LOSS_COST_SOLVES)"
end

# The gap a MIP's solve ended at (0 for a model without integers)
function solve_gap(model)
    num_constraints(model, VariableRef, MOI.ZeroOne) +
        num_constraints(model, VariableRef, MOI.Integer) > 0 || return 0.0
    gap = try relative_gap(model) catch; 0.0 end
    return isfinite(gap) ? max(gap, 0.0) : 0.0
end

"""
    optimize_line_losses!(model; kwargs...)

Optimize hook of a model with quadratic line losses (`line_losses!`): solves
it by successive linear programming, so that every line loses `r f²` of its
flow.

1. Solve without losses.
2. Put in the balances of its two ends the loss of each line-step linearised
   at the flow `f₀` just found, `r f₀ (2 f - f₀)`, and solve again.
3. Repeat until the losses miss `r f²` of the new flows by at most
   $(100 * LOSS_MISMATCH_RTOL) % of them in total, or $(LOSS_MISMATCH_ATOL) MW per line and step
   (the miss of a line-step is `r (f - f₀)²`), and no flow is at its step
   limit or the cost has stopped moving (`static_cost`).

This is the update of the losses of a DC-OPF in Eldridge, O'Neill & Castillo
("Marginal Loss Calculations for the DCOPF", FERC and Sandia, 2016, sec. 5).
A tangent is linear in the flow: no line can lose more than its flow does,
whatever energy is worth at its ends, and the marginal losses are those of
the flow, so the duals price them.

A linear loss is indifferent to how parallel paths share a flow that a
quadratic one splits, and successive solutions can jump between two of them:
those authors saw their update cycle on some networks. Each flow therefore
stays within a limit of the last one, with the rule of FICO's Xpress SLP for
its step bounds: halved when the flow turns back, doubled once it has
reached the limit $(LOSS_STEP_HITS) times running in the same direction. It starts at half
of the line's largest flow (Campaigne et al., "Testing Step-size Limits for
Solving the Linearized Current Voltage AC Optimal Power Flow", FERC, 2013,
found half of a variable's largest value best), at least $(100 * LOSS_STEP_FLOOR) % of the line's
capacity: the lines of a real network may run at a tenth of theirs, and half of a capacity they
never use limits nothing.

A flow at its step limit would have gone further: the solve is the optimum
within the limits, which may not be that of the model, however well its
losses hold. Xpress SLP calls it a practical solution and takes it once the
objective is static; so does this loop. Stopping on the losses alone left a
48 h window of one case 0.17 % above its optimum at the third solve, with
38 of 4,512 flows at their limits; the sixth solve is at the optimum.

Every `optimize!` starts again from the lossless model, so a model solved
again after a change (Benders, MGA, retirement by net present value) gives
what a new one would. A MIP is solved in the same way, each solve to its gap.
Every solve is one of the SCOPF's with its contingencies
(`optimize_contingencies!`) and one of the master's with its line limits
(`optimize_on_demand!`), and under `optimize_master!` or
`optimize_dispatch!` one that stalls is retried (`solve_retrying!`).

A solve without a solution is tried once more without the step limits; the
model has none when that has none either. A solve that ends in an error, or
short of optimal in a master or a dispatch window, gives way to the solve
before it, with a warning.
"""
function optimize_line_losses!(model; kwargs...)
    sync_highs_threads!(model)
    successive_losses(model) || return optimize_synced!(model; kwargs...)
    losses = model.ext[:line_losses]::LineLosses
    retrying = haskey(model.ext, :solve_retry)
    retry = get(model.ext, :solve_retry, nothing)
    function solve!()
        losses.solves += 1
        solve_retrying!(model, retry) do
            optimize_on_demand!(model) do
                optimize_contingencies!(() -> optimize_like_first!(model; kwargs...), model; kwargs...)
            end
        end
    end
    infeasible() = termination_status(model) in (MOI.INFEASIBLE, MOI.INFEASIBLE_OR_UNBOUNDED)
    r = [s.coef for s in losses.steps]
    flows = zeros(length(r))
    free = fill(Inf, length(r))
    limits = nothing        # `StepLimits`, from the first flows on
    before = nothing        # the linearisation before the last one, and its mismatch
    mismatch = NaN
    costs, gaps = Float64[], Float64[]      # of each solve
    held = 0                # flows at their step limit in the last solve
    settled = false         # whether its losses are those of its flows
    losses.solves, losses.converged = 0, false
    linearise_losses!(losses, flows)
    limit_flows!(losses, flows, free)
    for h in 0:LOSS_MAX_SOLVES - 1
        steps = h == 0 ? free : copy(limits.limit)
        if h > 0
            linearise_losses!(losses, flows)
            limit_flows!(losses, flows, steps)
        end
        solve!()
        if h > 0 && infeasible()
            steps = free
            limit_flows!(losses, flows, steps)
            solve!()
            infeasible() && return
        end
        status = termination_status(model)
        found = has_values(model) && has_dispatch(status, primal_status(model))
        if before === nothing
            found || return
        elseif !found || (retrying && status == MOI.LOCALLY_SOLVED)
            linearise_losses!(losses, before.flows)
            limit_flows!(losses, before.flows, before.steps)
            solve!()
            @warn "Line losses: solve $(h + 1) ended $(status); keeping the solve before it " *
                  "($(termination_status(model))), whose losses miss those of its flows by " *
                  "$(round(100 * before.mismatch; digits = 2)) %"
            return
        end
        new = [value(s.pf) for s in losses.steps]
        total = sum(r .* new .^ 2)
        missed = sum(r .* (new .- flows) .^ 2)
        mismatch = missed / max(total, LOSS_MISMATCH_ATOL * length(r))
        push!(costs, objective_value(model))
        push!(gaps, solve_gap(model))
        # A flow without a step to take is held by its own limits
        held = count(k -> steps[k] > 0 && abs(new[k] - flows[k]) >= 0.999 * steps[k],
                     eachindex(new))
        @debug "Line losses: solve $(h + 1), $(round(total; digits = 2)) MW·step lost, " *
               "mismatch $(round(100 * mismatch; digits = 3)) %, $(held) flows at their " *
               "step limit, cost $(costs[end])"
        settled = missed <= max(LOSS_MISMATCH_RTOL * total, LOSS_MISMATCH_ATOL * length(r))
        if settled && (held == 0 || static_cost(costs, gaps))
            losses.converged = true
            return
        end
        if h == 0
            limits = StepLimits(losses, new)
        else
            before = (; flows, steps, mismatch)
            update_steps!(limits, new .- flows)
        end
        flows = new
    end
    @warn "Line losses: after $(LOSS_MAX_SOLVES) solves " *
          unconverged_losses(settled, held, costs, mismatch)
    return
end

# Whether each `optimize!` of `model` solves it several times for its losses
function successive_losses(model)
    losses = get(model.ext, :line_losses, nothing)
    return losses isa LineLosses && losses.model == "quadratic" && !isempty(losses.steps)
end

"""
    copy_line_losses!(new_model, model, reference_map)

The lossy line-steps of a copy of `model`, over the copy's variables and rows,
with the optimize hook of their loss model.
"""
function copy_line_losses!(new_model, model, reference_map)
    losses = get(model.ext, :line_losses, nothing)
    losses === nothing && return
    copied = line_losses!(new_model, losses.model)
    append!(copied.steps,
            [LossStep(s.line, reference_map[s.pf], s.coef, s.capacity,
                      s.ploss === nothing ? nothing : reference_map[s.ploss],
                      map(c -> reference_map[c], s.balances), s.at)
             for s in losses.steps])
    append!(copied.bounds, losses.bounds)
    return
end

"""
    line_loss_totals(model) -> Union{Nothing, Dict{String, Float64}}

What the lines of a solved model lose and what the loss model's curve
(`line_loss`) gives for their flows, summed over lines and steps:
`lost` and `of_flows` (MW·step), and `solves`, the solves of its last
`optimize!`. `nothing` for a model without losses or without a solution.
"""
function line_loss_totals(model)
    losses = get(model.ext, :line_losses, nothing)
    (losses isa LineLosses && !isempty(losses.steps) && has_values(model)) || return nothing
    return Dict{String, Float64}(
        "lost" => sum(loss_value(s) for s in losses.steps),
        "of_flows" => sum(line_loss(losses.model, s.coef, value(s.pf)) for s in losses.steps),
        "solves" => max(losses.solves, 1))
end
