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

# The values of the variables `indices`. Gurobi.jl asks Gurobi for them one by
# one, 12 ms for the 45,000 variables of a dispatch window; Gurobi gives them
# all in one call, and that read takes 4 ms
function _primal_values(model::Model, solver, indices::Vector{MOI.VariableIndex})
    if solver isa MOI.Utilities.CachingOptimizer && primal_status(model) == MOI.FEASIBLE_POINT &&
       nameof(parentmodule(typeof(solver.optimizer))) == :Gurobi     # itself, with no bridges over it
        read = Base.invokelatest(_gurobi_values, solver.optimizer,
                                 [optimizer_index(VariableRef(model, i)) for i in indices])
        read === nothing || return read
    end
    return convert(Vector{Float64}, MOI.get(solver, MOI.VariablePrimal(), indices))
end

# `nothing` if Gurobi does not give them
function _gurobi_values(solver, columns::Vector{MOI.VariableIndex})
    gurobi = parentmodule(typeof(solver))
    read = Vector{Float64}(undef, MOI.get(solver, MOI.NumberOfVariables()))
    gurobi.GRBgetdblattrarray(solver, "X", 0, length(read), read) == 0 || return nothing
    return _in_order(read, gurobi.c_column, solver, columns)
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
    convert(Vector{Float64}, MOI.get(solver, MOI.ConstraintDual(), indices))
