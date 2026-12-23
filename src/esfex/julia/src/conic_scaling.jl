"""
Conic Scaling
=============

The layer between a model and Clarabel, which takes a problem as it comes: no
presolve, and an equilibration that does not see how large the values are.
"""

"""
    ScaledConic(optimizer, column_unit)

`optimizer` (conic: vector affine rows, scalar affine objective) solving the
model it is given in units of its own:

- each variable in units of `column_unit(name)`;
- the objective divided by its largest coefficient;
- a row with one variable as a bound of it, only the tightest of each side, and
  a variable whose bounds coincide as a constant.

Values and duals come back in the model's units, those of the rows turned into
bounds included. A dispatch of Cuba with fuel tanks (contents up to 6e4 t, costs
in \$) ended DUAL_INFEASIBLE in Clarabel's first iteration without it.
"""
mutable struct ScaledConic{O <: MOI.AbstractOptimizer, U} <: MOI.AbstractOptimizer
    inner::O
    column_unit::U
    # The model, as given: rows of the constraints by index, and the objective
    rows::Vector{MOI.VectorAffineFunction{Float64}}
    cost::Vector{Float64}               # minimised
    cost_scale::Float64
    # Of each variable: its unit, its place in `inner` (0: a constant), its
    # bounds (values, and the row each comes from)
    unit::Vector{Float64}
    place::Vector{MOI.VariableIndex}
    lo::Vector{Float64}
    hi::Vector{Float64}
    lo_row::Vector{Int}
    hi_row::Vector{Int}
    # Of each row: its constraint in `inner`, or `nothing`, and for a bound
    # the variable it bounds (0 otherwise)
    kept::Vector{Union{Nothing, MOI.ConstraintIndex}}
    bounds::Vector{Int}
    # The rows of `inner` with the bounds (all lower ones, then the upper)
    bound_block::Union{Nothing, MOI.ConstraintIndex}
    bound_place::Dict{Tuple{Int, Bool}, Int}
    # Duals of the rows, computed once per solve
    duals::Union{Nothing, Vector{Vector{Float64}}}
end

ScaledConic(inner, column_unit) = ScaledConic(
    inner, column_unit, MOI.VectorAffineFunction{Float64}[], Float64[], 1.0,
    Float64[], MOI.VariableIndex[], Float64[], Float64[], Int[], Int[],
    Union{Nothing, MOI.ConstraintIndex}[], Int[], nothing,
    Dict{Tuple{Int, Bool}, Int}(), nothing)

const _Affine = MOI.VectorAffineFunction{Float64}
const _Cost = MOI.ObjectiveFunction{MOI.ScalarAffineFunction{Float64}}
const _LinearSet = Union{MOI.Zeros, MOI.Nonnegatives, MOI.Nonpositives}

MOI.is_empty(o::ScaledConic) = isempty(o.unit) && MOI.is_empty(o.inner)
function MOI.empty!(o::ScaledConic)
    foreach(empty!, (o.rows, o.cost, o.unit, o.place, o.lo, o.hi, o.lo_row, o.hi_row,
                     o.kept, o.bounds, o.bound_place))
    o.bound_block, o.duals, o.cost_scale = nothing, nothing, 1.0
    return MOI.empty!(o.inner)
end

MOI.supports(::ScaledConic, ::Union{MOI.ObjectiveSense, _Cost}) = true
MOI.supports(o::ScaledConic, a::MOI.AbstractOptimizerAttribute) = MOI.supports(o.inner, a)
MOI.supports(::ScaledConic, ::MOI.VariableName, ::Type{MOI.VariableIndex}) = true
MOI.supports_constraint(o::ScaledConic, ::Type{_Affine}, S::Type{<:MOI.AbstractVectorSet}) =
    MOI.supports_constraint(o.inner, _Affine, S)

MOI.get(o::ScaledConic, a::MOI.AbstractOptimizerAttribute) = MOI.get(o.inner, a)
MOI.set(o::ScaledConic, a::MOI.AbstractOptimizerAttribute, v) = MOI.set(o.inner, a, v)
MOI.get(o::ScaledConic, a::MOI.AbstractModelAttribute) = MOI.get(o.inner, a)
MOI.get(o::ScaledConic, a::Union{MOI.ObjectiveValue, MOI.DualObjectiveValue}) =
    MOI.get(o.inner, a) * o.cost_scale

function MOI.optimize!(o::ScaledConic)
    o.duals = nothing
    return MOI.optimize!(o.inner)
end

function MOI.copy_to(o::ScaledConic, src::MOI.ModelLike)
    MOI.empty!(o)
    map = MOI.Utilities.IndexMap()
    xs = MOI.get(src, MOI.ListOfVariableIndices())
    n = length(xs)
    for (j, x) in enumerate(xs)
        map[x] = MOI.VariableIndex(j)
        push!(o.unit, o.column_unit(MOI.get(src, MOI.VariableName(), x)))
    end
    append!(o.lo, fill(-Inf, n)); append!(o.hi, fill(Inf, n))
    append!(o.lo_row, zeros(Int, n)); append!(o.hi_row, zeros(Int, n))

    sets = MOI.AbstractVectorSet[]
    for (F, S) in MOI.get(src, MOI.ListOfConstraintTypesPresent())
        MOI.supports_constraint(o, F, S) || throw(MOI.UnsupportedConstraint{F, S}())
        for c in MOI.get(src, MOI.ListOfConstraintIndices{F, S}())
            f = MOI.Utilities.map_indices(map, MOI.get(src, MOI.ConstraintFunction(), c))
            push!(o.rows, MOI.Utilities.canonical(f))
            push!(sets, MOI.get(src, MOI.ConstraintSet(), c))
            map[c] = MOI.ConstraintIndex{F, S}(length(o.rows))
        end
    end
    for (r, set) in enumerate(sets)
        push!(o.bounds, _absorb_bound!(o, r, set))
    end

    # The variables that are left, in their units
    model = MOI.Utilities.UniversalFallback(MOI.Utilities.Model{Float64}())
    for j in 1:n
        constant = o.hi[j] - o.lo[j] <= 1e-9
        push!(o.place, constant ? MOI.VariableIndex(0) : MOI.add_variable(model))
    end

    # The rows that are left, without the constants
    for (r, set) in enumerate(sets)
        push!(o.kept, nothing)
        o.bounds[r] == 0 || continue
        f = o.rows[r]
        terms = MOI.VectorAffineTerm{Float64}[]
        constants = copy(f.constants)
        for t in f.terms
            j, a = t.scalar_term.variable.value, t.scalar_term.coefficient
            if o.place[j].value == 0
                constants[t.output_index] += a * o.hi[j]
            else
                push!(terms, MOI.VectorAffineTerm(t.output_index,
                      MOI.ScalarAffineTerm(a * o.unit[j], o.place[j])))
            end
        end
        # Nothing but constants, and it holds: no row
        if isempty(terms) && set isa _LinearSet
            tol = 1e-6 * max(1.0, maximum(abs, f.constants; init = 0.0))
            all(b -> set isa MOI.Zeros ? abs(b) <= tol :
                     set isa MOI.Nonnegatives ? b >= -tol : b <= tol, constants) && continue
        end
        o.kept[r] = MOI.add_constraint(model, MOI.VectorAffineFunction(terms, constants), set)
    end

    # The bounds: x - lo ≥ 0, hi - x ≥ 0
    terms, constants = MOI.VectorAffineTerm{Float64}[], Float64[]
    for (upper, bound) in ((false, o.lo), (true, o.hi)), j in 1:n
        (isfinite(bound[j]) && o.place[j].value != 0) || continue
        push!(constants, upper ? bound[j] : -bound[j])
        o.bound_place[(j, upper)] = length(constants)
        push!(terms, MOI.VectorAffineTerm(length(constants),
              MOI.ScalarAffineTerm(upper ? -o.unit[j] : o.unit[j], o.place[j])))
    end
    isempty(constants) || (o.bound_block = MOI.add_constraint(
        model, MOI.VectorAffineFunction(terms, constants), MOI.Nonnegatives(length(constants))))

    # The objective, over its largest coefficient
    sense = MOI.get(src, MOI.ObjectiveSense())
    MOI.set(model, MOI.ObjectiveSense(), sense)
    flip = sense == MOI.MAX_SENSE ? -1.0 : 1.0
    append!(o.cost, zeros(n))
    if sense != MOI.FEASIBILITY_SENSE
        f = MOI.Utilities.canonical(MOI.Utilities.map_indices(map, MOI.get(src, _Cost())))
        o.cost_scale = maximum(t -> abs(t.coefficient), f.terms; init = 0.0)
        o.cost_scale > 0 || (o.cost_scale = 1.0)
        constant, terms = f.constant, MOI.ScalarAffineTerm{Float64}[]
        for t in f.terms
            j = t.variable.value
            o.cost[j] = flip * t.coefficient
            if o.place[j].value == 0
                constant += t.coefficient * o.hi[j]
            else
                push!(terms, MOI.ScalarAffineTerm(
                    t.coefficient * o.unit[j] / o.cost_scale, o.place[j]))
            end
        end
        MOI.set(model, _Cost(), MOI.ScalarAffineFunction(terms, constant / o.cost_scale))
    end

    inner = MOI.copy_to(o.inner, model)
    for j in 1:n
        o.place[j].value == 0 || (o.place[j] = inner[o.place[j]])
    end
    for r in eachindex(o.kept)
        o.kept[r] === nothing || (o.kept[r] = inner[o.kept[r]])
    end
    o.bound_block === nothing || (o.bound_block = inner[o.bound_block])
    return map
end

# Take row `r` as a bound of its only variable, which is returned; 0 when it is
# no bound, or one that contradicts another (the solver reports it)
function _absorb_bound!(o::ScaledConic, r::Int, set)
    f = o.rows[r]
    (set isa _LinearSet && MOI.dimension(set) == 1 && length(f.terms) == 1) || return 0
    t = f.terms[1].scalar_term
    j, a = t.variable.value, t.coefficient
    b = -f.constants[1] / a
    if set isa MOI.Zeros
        o.lo[j] - 1e-9 <= b <= o.hi[j] + 1e-9 || return 0
        o.lo[j] = o.hi[j] = b
        o.lo_row[j] = o.hi_row[j] = r
    elseif (set isa MOI.Nonnegatives) == (a > 0)
        b <= o.hi[j] || return 0
        b > o.lo[j] && ((o.lo[j], o.lo_row[j]) = (b, r))
    else
        b >= o.lo[j] || return 0
        b < o.hi[j] && ((o.hi[j], o.hi_row[j]) = (b, r))
    end
    return j
end

function MOI.get(o::ScaledConic, a::MOI.VariablePrimal, x::MOI.VariableIndex)
    j = x.value
    o.place[j].value == 0 && return o.hi[j]
    return MOI.get(o.inner, a, o.place[j]) * o.unit[j]
end

MOI.get(o::ScaledConic, a::MOI.ConstraintPrimal, c::MOI.ConstraintIndex{_Affine}) =
    MOI.Utilities.eval_variables(x -> MOI.get(o, MOI.VariablePrimal(a.result_index), x),
                                 o.rows[c.value])

function MOI.get(o::ScaledConic, a::MOI.ConstraintDual, c::MOI.ConstraintIndex{_Affine})
    o.duals === nothing && (o.duals = _row_duals(o, a))
    return o.duals[c.value]
end

function _row_duals(o::ScaledConic, a::MOI.ConstraintDual)
    duals = [zeros(length(f.constants)) for f in o.rows]
    # Of a constant, what the other rows leave of its cost: the multiplier of
    # the bound that holds it
    left = copy(o.cost)
    for (r, c) in enumerate(o.kept)
        c === nothing && continue
        duals[r] = MOI.get(o.inner, a, c) .* o.cost_scale
        for t in o.rows[r].terms
            left[t.scalar_term.variable.value] -=
                t.scalar_term.coefficient * duals[r][t.output_index]
        end
    end
    z = o.bound_block === nothing ? Float64[] : MOI.get(o.inner, a, o.bound_block) .* o.cost_scale
    slope(r) = o.rows[r].terms[1].scalar_term.coefficient
    for j in eachindex(o.unit)
        if o.place[j].value == 0
            r = left[j] > 0 ? o.lo_row[j] : o.hi_row[j]
            duals[r][1] = left[j] / slope(r)
        else
            for (upper, r) in ((false, o.lo_row[j]), (true, o.hi_row[j]))
                k = get(o.bound_place, (j, upper), 0)
                k == 0 || (duals[r][1] = (upper ? -z[k] : z[k]) / slope(r))
            end
        end
    end
    return duals
end

# Units of the dispatch's columns: the fuel block's in thousands
_dispatch_column_unit(name::AbstractString) =
    startswith(name, "hr_") || startswith(name, "pp_") || startswith(name, "pe_") ? 1e3 : 1.0

"""
    mode_solver_options(input) -> Dict{String, Any}

The case's solver options, over those the AC mode needs of its solver:
Clarabel solves the semidefinite relaxation (`acopf_sdp`) with ten times its
default static regularization. With the default, the factorization of its last
iterations lost the digits it needed: a 48 h window of Cuba ended
NUMERICAL_ERROR at a gap of 6e-5, and with 1e-7 goes down to 1e-6.
"""
function mode_solver_options(input::PowerSystemInput)
    input.power_flow_mode == "acopf_sdp" && lowercase(input.solver_name) == "clarabel" ||
        return input.solver_options
    return merge(Dict{String, Any}("static_regularization_constant" => 1e-7), input.solver_options)
end
