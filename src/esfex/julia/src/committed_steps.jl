"""
Committed part of a rolling-horizon window.

A rolling-horizon window solves `hours` steps but keeps only its first `keep`
steps: the overlap tail is solved again by the next window. The year's
totals add up the kept steps of every window, so the window's costs and
energies must be valued over those steps only (prorating the whole window by
`keep / hours` mixed the overlap hours in).
"""

using JuMP: Model, VariableRef, AffExpr, GenericAffExpr, GenericQuadExpr, name, backend,
            objective_function, objective_function_type

"""
    CommittedSteps

Share of each variable's value that belongs to the first `keep` of a
window's `hours` steps:

- a variable of a step: 1 for a kept step, 0 for a step of the overlap tail;
- a state level (`hours + 1` columns: battery SOC, fuel tank, reservoir,
  EV): 1 up to step `keep`, 0 after it; the end-of-window level stands for
  the level after step `keep` (`end_level`), so a start-minus-end valuation
  (fuel drawn from a tank) covers the kept steps;
- a primary-energy period variable that adds up variables of its steps (a
  purchase, a route's flow, a sector's non-electric use): those of its kept
  steps (`kept_steps`), which may hold more or less than their share of the
  period's quantity;
- any other primary-energy period variable (the slacks of a period): the
  kept fraction of the period's steps;
- how far a tank ends from its initial level (`:pe_end_level_cost`): 0, it is
  no spending;
- a variable with no step (investments, budget slacks) and every constant:
  `keep / hours`, as a share of the window.

A variable outside the known containers whose name ends in `_t<step>` (the
N-1 slacks) counts as a variable of that step.
"""
struct CommittedSteps
    keep::Int
    hours::Int
    share::ByVariable{Float64}
    end_level::ByVariable{VariableRef}
    kept_steps::ByVariable{Vector{VariableRef}}
end

# Containers of PowerSystemVariables whose last index is the step.
const _STEP_INDEXED_PS_FIELDS = (
    :gen_output, :gen_status, :gen_startup, :gen_shutdown,
    :curtailment,
    :bat_charge, :bat_discharge, :bat_soc, :bat_spillage,
    :power_flow_by_line,
    :reserve_static, :reserve_dynamic, :reserve_static_loss, :reserve_dynamic_loss,
    :load_shed, :ev_charging, :ev_v2g, :ev_soc, :ev_loss,
    :electrolyzer_power, :loss_of_inertia,
    :loss_of_load_sectoral, :rooftop_curtailment,
    :acdc_rectify, :acdc_invert, :freq_flow_a_to_b, :freq_flow_b_to_a,
    :reservoir_level, :reservoir_spillage, :reservoir_pump,
    :gen_seg_output, :bat_seg_discharge,
)

# Containers of PrimaryEnergyVariables whose last index is the step.
const _STEP_INDEXED_PE_FIELDS = (
    :fuel_storage_level_hourly, :fuel_storage_in_hourly, :fuel_storage_out_hourly,
    :fuel_for_power_hourly, :non_electric_consumption_hourly,
    :fuel_loss_of_supply_hourly, :fuel_arrival_overflow_hourly, :fuel_transport_step,
)

# ... and those whose last index is the primary-energy period.
const _PERIOD_INDEXED_PE_FIELDS = (
    :fuel_supply_periodic, :fuel_transport_periodic,
    :non_electric_consumption_periodic, :fuel_excess_supply_periodic,
    :ne_demand_shortfall_periodic,
)

"""
    period_committed_share(temporal, p, keep) -> Float64

Fraction of primary-energy period `p`'s steps that are among the first `keep`.
"""
function period_committed_share(temporal, p::Int, keep::Int)
    steps = temporal.hours_in_primary_period[p]
    isempty(steps) && return 0.0
    return count(<=(keep), steps) / length(steps)
end

# Call f(last_index, variable) for every variable of a container.
function _each_indexed(f, A)
    A === nothing && return
    if A isa AbstractDict
        foreach(v -> _each_indexed(f, v), values(A))
    elseif A isa JuMP.Containers.SparseAxisArray
        for (k, v) in A.data
            v isa VariableRef && f(last(k), v)
        end
    elseif A isa JuMP.Containers.DenseAxisArray
        for k in keys(A)
            v = A[k]
            v isa VariableRef && f(last(k.I), v)
        end
    elseif A isa AbstractArray
        if all(x -> x === nothing || x isa VariableRef, A)
            for I in CartesianIndices(A)
                v = A[I]
                v isa VariableRef && f(Tuple(I)[end], v)
            end
        else
            foreach(x -> _each_indexed(f, x), A)   # e.g. one vector per line
        end
    end
end

# A step-indexed container: flows (steps 1..hours) or one state series
# (levels 1..hours+1), told apart by its last index.
function _add_step_container!(cs::CommittedSteps, A)
    A === nothing && return
    if A isa AbstractDict || (A isa AbstractArray && !all(x -> x === nothing || x isa VariableRef, A))
        # One series per key / element (each may be a state or a flow)
        foreach(x -> _add_step_container!(cs, x), A isa AbstractDict ? values(A) : A)
        return
    end
    last_step = Ref(typemin(Int))
    _each_indexed((t, _) -> (last_step[] = max(last_step[], t)), A)
    last_step[] == typemin(Int) && return
    is_state = last_step[] == cs.hours + 1
    ends = Dict{Any, VariableRef}()   # level after step `keep`, by series
    if is_state && cs.keep < cs.hours
        _each_indexed_with_key(A) do key, t, v
            t == cs.keep + 1 && (ends[key] = v)
        end
    end
    _each_indexed_with_key(A) do key, t, v
        if is_state && t == cs.hours + 1
            cs.share[v] = 1.0
            haskey(ends, key) && (cs.end_level[v] = ends[key])
        else
            cs.share[v] = t <= cs.keep ? 1.0 : 0.0
        end
    end
end

# Like _each_indexed, also passing the index without its step (the series).
function _each_indexed_with_key(f, A)
    if A isa JuMP.Containers.SparseAxisArray
        for (k, v) in A.data
            v isa VariableRef && f(k[1:end-1], last(k), v)
        end
    elseif A isa JuMP.Containers.DenseAxisArray
        for k in keys(A)
            v = A[k]
            v isa VariableRef && f(k.I[1:end-1], last(k.I), v)
        end
    elseif A isa AbstractArray
        for I in CartesianIndices(A)
            v = A[I]
            v isa VariableRef && f(Tuple(I)[1:end-1], Tuple(I)[end], v)
        end
    end
end

"""
    committed_steps(ps_vars, hours, keep; pe_vars=nothing, pe_temporal=nothing) -> CommittedSteps

Map the variables of a solved window to their share in its first `keep` steps
(see [`CommittedSteps`](@ref)). `ps_vars` may be `nothing` (a primary-energy
block on its own).
"""
function committed_steps(ps_vars::Union{PowerSystemVariables, Nothing}, hours::Int, keep::Int;
                         pe_vars = nothing, pe_temporal = nothing)
    cs = CommittedSteps(clamp(keep, 1, hours), hours,
                        ByVariable{Float64}(), ByVariable{VariableRef}(),
                        ByVariable{Vector{VariableRef}}())
    if ps_vars !== nothing
        for f in _STEP_INDEXED_PS_FIELDS
            _add_step_container!(cs, getfield(ps_vars, f))
        end
    end
    # Shifted demand: (bus, step, destination step) => variable
    if ps_vars !== nothing && ps_vars.demand_shift !== nothing
        for shifts in values(ps_vars.demand_shift), ((_, t, _), v) in shifts
            cs.share[v] = t <= cs.keep ? 1.0 : 0.0
        end
    end
    if pe_vars !== nothing
        for f in _STEP_INDEXED_PE_FIELDS
            _add_step_container!(cs, getfield(pe_vars, f))
        end
        if pe_temporal !== nothing
            for f in _PERIOD_INDEXED_PE_FIELDS
                _each_indexed(getfield(pe_vars, f)) do p, v
                    cs.share[v] = period_committed_share(pe_temporal, p, cs.keep)
                end
            end
            _add_period_sums!(cs, pe_vars, pe_temporal)
        end
        # The end levels of the tanks are no spending (:pe_end_level_cost)
        for f in (:fuel_end_short, :fuel_end_over), by_node in values(getfield(pe_vars, f)),
            v in values(by_node)
            cs.share[v] = 0.0
        end
    end
    return cs
end

# The period variables that add up step variables, in the period the kept
# steps end in: their kept steps' variables.
function _add_period_sums!(cs::CommittedSteps, pe_vars, temporal)
    p = temporal.hour_to_primary_period[cs.keep]
    steps = [t for t in temporal.hours_in_primary_period[p] if t <= cs.keep]
    length(steps) == length(temporal.hours_in_primary_period[p]) && return
    for (fuel, supply) in pe_vars.fuel_supply_periodic
        into = pe_vars.fuel_storage_in_hourly[fuel]
        for n in axes(supply, 1)
            supply[n, p] === pe_vars.unused && continue
            cs.kept_steps[supply[n, p]] = [into[n, t] for t in steps]
        end
    end
    for (fuel, flow) in pe_vars.fuel_transport_periodic, (r, ship) in pe_vars.fuel_transport_step[fuel]
        cs.kept_steps[flow[r, p]] = [ship[t] for t in steps]
    end
    for (key, used) in pe_vars.non_electric_consumption_periodic
        hourly = pe_vars.non_electric_consumption_hourly[key]
        for ((n, q), v) in used.data
            q == p || continue
            cs.kept_steps[v] = [hourly[n, t] for t in steps]
        end
    end
end

function _committed_share(cs::CommittedSteps, v::VariableRef)
    s = get(cs.share, v, nothing)
    s === nothing || return s
    m = match(r"_t(\d+)$", name(v))
    m === nothing && return cs.keep / cs.hours
    return parse(Int, m.captures[1]) <= cs.keep ? 1.0 : 0.0
end

_committed_var_value(cs::CommittedSteps, v::VariableRef, val::F = value) where {F} =
    val(get(cs.end_level, v, v))

"""
    committed_value(cs, ex; val = value) -> Float64

Value of the solved expression `ex` over the committed steps: each term
weighted by its variable's share, constants by `keep / hours`. `val` gives a
variable's value (default: the model's solution, asked one variable at a
time; a [`SolvedValues`](@ref) has them all from one read); another solution
of the same variables, such as a re-solved copy's, can be valued with it.
"""
function committed_value(cs::CommittedSteps, ex::GenericAffExpr; val::F = value) where {F}
    total = ex.constant * cs.keep / cs.hours
    for (v, c) in ex.terms
        total += c * committed_value(cs, v; val = val)
    end
    return total
end

function committed_value(cs::CommittedSteps, ex::GenericQuadExpr; val::F = value) where {F}
    total = committed_value(cs, ex.aff; val = val)
    for (pair, c) in ex.terms
        total += c * _committed_share(cs, pair.a) *
                 _committed_var_value(cs, pair.a, val) * _committed_var_value(cs, pair.b, val)
    end
    return total
end

"""
    committed_objective(cs, model; val = value) -> Float64

The objective of the solved `model` over the committed steps:
`committed_value(cs, objective_function(model); val = val)`. A linear
objective is valued from the terms the solver interface holds, in their
order, without the JuMP expression of them (one dictionary entry per
variable).
"""
function committed_objective(cs::CommittedSteps, model::Model; val::F = value) where {F}
    f = _linear_objective(model)
    f === nothing && return committed_value(cs, objective_function(model); val = val)
    total = f.constant * cs.keep / cs.hours
    for term in f.terms
        iszero(term.coefficient) && continue   # the expression holds no such term
        total += term.coefficient * committed_value(cs, VariableRef(model, term.variable); val = val)
    end
    return total
end

# The objective as the solver interface holds it, when it is linear and no
# variable comes twice in it: the expression JuMP builds from it then has
# its terms one by one, in the same order. `nothing` otherwise
function _linear_objective(model::Model)
    objective_function_type(model) == AffExpr || return nothing
    f = MOI.get(backend(model), MOI.ObjectiveFunction{MOI.ScalarAffineFunction{Float64}}())
    f isa MOI.ScalarAffineFunction{Float64} || return nothing
    return _once_each(f.terms) ? f : nothing
end

function _once_each(terms::Vector{MOI.ScalarAffineTerm{Float64}})
    seen = falses(maximum(t -> t.variable.value, terms; init = 0))
    for t in terms
        seen[t.variable.value] && return false
        seen[t.variable.value] = true
    end
    return true
end

"""
    committed_expression(cs, ex) -> AffExpr

`ex` over the committed steps, as an expression of the model's variables:
each term weighted by its variable's share, a state level at the window's
end replaced by the level after step `keep`, the constant by `keep / hours`.
Its value is `committed_value(cs, ex)`; it lets a constraint cover the
committed steps only (`add_operating_budget!`).
"""
committed_expression(cs::CommittedSteps, ex::GenericAffExpr) =
    add_committed_expression!(AffExpr(0.0), cs, ex)

# Add `factor` times `committed_expression(cs, ex)` to `out`
function add_committed_expression!(out::AffExpr, cs::CommittedSteps, ex::GenericAffExpr,
                                   factor::Float64 = 1.0)
    add_to_expression!(out, factor * ex.constant * cs.keep / cs.hours)
    for (v, c) in ex.terms
        steps = get(cs.kept_steps, v, nothing)
        if steps !== nothing
            foreach(s -> add_to_expression!(out, factor * c, s), steps)
            continue
        end
        s = _committed_share(cs, v)
        s == 0 || add_to_expression!(out, factor * c * s, get(cs.end_level, v, v))
    end
    return out
end

function committed_value(cs::CommittedSteps, v::VariableRef; val::F = value) where {F}
    steps = get(cs.kept_steps, v, nothing)
    steps === nothing || return sum(val(s) for s in steps; init = 0.0)
    return _committed_share(cs, v) * _committed_var_value(cs, v, val)
end

committed_value(cs::CommittedSteps, x::Real; val = value) = Float64(x) * cs.keep / cs.hours

# Any other expression (e.g. nonlinear): the window's share
committed_value(cs::CommittedSteps, ex; val = value) =
    (val === value ? value(ex) : value(val, ex)) * cs.keep / cs.hours

"""
    step_values(ps_vars, hours, ex; val = value) -> Vector{Float64}

Value of the solved expression `ex` at each of a window's `hours` steps:
each term at the step of its variable (a state level after the last step
counts at the last one), a variable with no step and the constant spread
evenly over the steps. The values add up to that of `ex`.
"""
function step_values(ps_vars::PowerSystemVariables, hours::Int, ex::GenericAffExpr;
                     val = value)
    step = Dict{VariableRef, Int}()
    for f in _STEP_INDEXED_PS_FIELDS
        _each_indexed((t, v) -> (step[v] = min(t, hours)), getfield(ps_vars, f))
    end
    if ps_vars.demand_shift !== nothing
        for shifts in values(ps_vars.demand_shift), ((_, t, _), v) in shifts
            step[v] = min(t, hours)
        end
    end
    out = zeros(Float64, hours)
    spread = ex.constant
    for (v, c) in ex.terms
        t = get(step, v, 0)
        if t == 0
            m = match(r"_t(\d+)$", name(v))
            t = m === nothing ? 0 : min(parse(Int, m.captures[1]), hours)
        end
        if t == 0
            spread += c * val(v)
        else
            out[t] += c * val(v)
        end
    end
    return out .+ spread / hours
end
