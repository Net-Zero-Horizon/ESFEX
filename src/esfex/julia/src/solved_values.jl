"""
A model's solution read from its solver once, and values kept by variable.

`value(x)` asks the solver for one number through JuMP and MathOptInterface,
with their checks on every call. The extraction of a dispatch window reads
each variable once for its arrays and again for each cost it is part of, so
the numbers are read from the solver in one call and looked up by the
variable's index.
"""

using JuMP: Model, VariableRef, ConstraintRef, ScalarShape, backend, dual, index, optimizer_index,
            owner_model, primal_status

"""
    SolvedValues(model)

The value of every variable of the solved `model`, read from the solver in
one call. `values(v)` is `value(v)` for a variable `v` of the model, and
`values(ex)` the value of an expression of its variables (or of a number),
as `value(values, ex)` gives it.

Take it from a model that holds a solution (`has_values`). It keeps the
numbers of the solve it was taken after: take another after another solve.
"""
struct SolvedValues <: Function
    model::Model
    by_index::Vector{Float64}
end

function SolvedValues(model::Model)
    solver = backend(model)
    indices = convert(Vector{MOI.VariableIndex}, MOI.get(solver, MOI.ListOfVariableIndices()))
    return SolvedValues(model, _by_index(indices, _primal_values(model, solver, indices)))
end

# Gurobi.jl asks Gurobi for the numbers of variables and rows one by one: 12 ms
# for the 45,000 variables of a dispatch window, and 8 s for the duals and
# values of the 3.9 million rows of a plan. Gurobi gives a whole attribute in
# one call; the functions below read it where the solver is Gurobi itself,
# with no bridges over it
_is_gurobi(solver) = solver isa MOI.Utilities.CachingOptimizer &&
    nameof(parentmodule(typeof(solver.optimizer))) == :Gurobi

# `n` numbers of an attribute; `nothing` if Gurobi does not give them
function _gurobi_numbers(solver, attribute::String, n::Int)
    read = Vector{Float64}(undef, n)
    status = parentmodule(typeof(solver)).GRBgetdblattrarray(solver, attribute, 0, n, read)
    return status == 0 ? read : nothing
end

# The values of the variables `indices`
function _primal_values(model::Model, solver, indices::Vector{MOI.VariableIndex})
    if _is_gurobi(solver) && primal_status(model) == MOI.FEASIBLE_POINT
        read = Base.invokelatest(_gurobi_values, solver.optimizer,
                                 [optimizer_index(VariableRef(model, i)) for i in indices])
        read === nothing || return read
    end
    return convert(Vector{Float64}, MOI.get(solver, MOI.VariablePrimal(), indices))
end

function _gurobi_values(solver, columns::Vector{MOI.VariableIndex})
    read = _gurobi_numbers(solver, "X", MOI.get(solver, MOI.NumberOfVariables()))
    read === nothing && return nothing
    return _in_order(read, parentmodule(typeof(solver)).c_column, solver, columns)
end

_in_order(read::Vector{Float64}, column::F, solver::S, columns) where {F, S} =
    Float64[read[column(solver, x) + 1] for x in columns]

# The solver's type is not known where it is asked: the numbers are laid out
# by index behind this call, where their types are
function _by_index(indices::Vector{MOI.VariableIndex}, read::Vector{Float64})
    by_index = fill(NaN, maximum(i -> i.value, indices; init = 0))
    for (i, x) in zip(indices, read)
        by_index[i.value] = x
    end
    return by_index
end

function (s::SolvedValues)(v::VariableRef)
    owner_model(v) === s.model || error("SolvedValues: $(v) is a variable of another model")
    return s.by_index[index(v).value]
end

(s::SolvedValues)(ex) = value(s, ex)

"""
    ByVariable{T}()

A `T` for some of the variables of one model, kept by the variable's index:
`m[v] = x`, `get(m, v, default)` and `haskey(m, v)` as a
`Dict{VariableRef, T}` has them, without hashing the variable at every
look-up.
"""
struct ByVariable{T}
    values::Vector{T}
    held::Vector{Bool}
    ByVariable{T}() where {T} = new{T}(T[], Bool[])
end

function Base.setindex!(m::ByVariable, x, v::VariableRef)
    i = index(v).value
    n = length(m.held)
    if i > n
        resize!(m.values, i)
        resize!(m.held, i)
        for k in (n + 1):i
            m.held[k] = false
        end
    end
    m.values[i] = x
    m.held[i] = true
    return m
end

Base.haskey(m::ByVariable, v::VariableRef) =
    (i = index(v).value; i <= length(m.held) && m.held[i])

Base.get(m::ByVariable, v::VariableRef, default) = haskey(m, v) ? m.values[index(v).value] : default

Base.length(m::ByVariable) = count(m.held)

# A row of one function in one set, whose dual is one number
const ScalarRow = ConstraintRef{Model, <:MOI.ConstraintIndex, ScalarShape}

"""
    row_duals(rows) -> Vector{Float64}

`dual(row)` of each of the `rows` of a solved model, read from the solver in
one call per kind of row (its function and set). A row that is not a scalar
row of one model's solver (a legacy nonlinear row) is asked on its own.
"""
function row_duals(rows::AbstractVector)
    out = Vector{Float64}(undef, length(rows))
    kinds = Dict{Any, Vector{Int}}()
    for (k, row) in enumerate(rows)
        if row isa ScalarRow
            push!(get!(kinds, (owner_model(row), typeof(index(row))), Int[]), k)
        else
            out[k] = dual(row)
        end
    end
    for ((model, kind), ks) in kinds
        out[ks] = _row_duals(backend(model), kind[index(rows[k]) for k in ks])
    end
    return out
end

_row_duals(solver, indices::Vector{<:MOI.ConstraintIndex}) =
    _row_solution(solver, indices; values = false)[1]

const LinearRow = MOI.ConstraintIndex{MOI.ScalarAffineFunction{Float64}}

"""
    _row_solution(solver, indices; duals = true, values = true) -> (duals, values)

The dual of each of the rows `indices` (of one function and set) and the
value of its function in the solved model `solver` holds; an empty vector for
the one not asked for.
"""
function _row_solution(solver, indices::Vector{<:MOI.ConstraintIndex};
                       duals::Bool = true, values::Bool = true)
    if _is_gurobi(solver) && eltype(indices) <: LinearRow &&
       (!duals || MOI.get(solver, MOI.DualStatus()) == MOI.FEASIBLE_POINT) &&
       (!values || MOI.get(solver, MOI.PrimalStatus()) == MOI.FEASIBLE_POINT)
        read = Base.invokelatest(_gurobi_row_solution, solver, indices, duals, values)
        read === nothing || return read
    end
    all_of(attr) = convert(Vector{Float64}, MOI.get(solver, attr, indices))
    return (duals ? all_of(MOI.ConstraintDual()) : Float64[],
            values ? all_of(MOI.ConstraintPrimal()) : Float64[])
end

# `nothing` if Gurobi does not give the numbers, or if Gurobi.jl no longer
# keeps a row's place as it does
function _gurobi_row_solution(solver, indices, duals::Bool, values::Bool)
    optimizer = solver.optimizer
    gurobi = parentmodule(typeof(optimizer))
    isdefined(gurobi, :_info) && isdefined(gurobi, :_ConstraintInfo) &&
        hasfield(gurobi._ConstraintInfo, :row) || return nothing
    n = Ref{Cint}()
    gurobi.GRBgetintattr(optimizer, "NumConstrs", n) == 0 || return nothing
    numbers = [_gurobi_numbers(optimizer, a, Int(n[])) for a in
               (duals ? values ? ("Pi", "RHS", "Slack") : ("Pi",) : ("RHS", "Slack"))]
    any(isnothing, numbers) && return nothing
    row = _row_places(gurobi._info, optimizer, solver.model_to_optimizer_map, indices)
    dual, value = Float64[], Float64[]
    if duals
        # The duals of a maximisation have the other sign in MathOptInterface
        sign = MOI.get(solver, MOI.ObjectiveSense()) == MOI.MIN_SENSE ? 1.0 : -1.0
        dual = sign .* numbers[1][row]
    end
    if values
        value = numbers[end - 1][row] .- numbers[end][row]
    end
    return dual, value
end

_row_places(info::F, optimizer::S, place, indices) where {F, S} =
    Int[info(optimizer, place[c]).row for c in indices]
