"""
limit_bounds.jl - A limit on one variable: its bound, or a row

`limit_above!` and `limit_below!` write `x ≤ limit` and `x ≥ limit` for the
builders of the dispatch and of the master. In a model that asks for it
(`limits_as_bounds`: the dispatch) a limit that holds no variable (a
rating, a demand, a level) becomes a bound of `x`; one that holds a
variable (a capacity the master builds) is a row, and so is every limit of
the master's models.
"""

"""
    limits_as_bounds(model) -> Bool

Whether `model` takes a limit on one variable as a bound and leaves out the
ramp rows that limit nothing (`ramp_can_limit`): `model.ext[:limits_as_bounds]`,
which the dispatch sets (`create_power_system`). A dispatch window is built
and solved hundreds of times a year, and most of its rows were of this
kind. The master's models (monolithic and Benders) keep the rows: they are
built once, HiGHS's presolve turns those rows into bounds in seconds (the
presolved model is as large either way), and the master's binding report
reads their duals.
"""
limits_as_bounds(model) = get(model.ext, :limits_as_bounds, false)::Bool

"""
    constant_limit(limit) -> Union{Float64, Nothing}

The value of `limit` when it holds no variable (a number, or an expression
whose coefficients are all zero), `nothing` when it holds one.
"""
constant_limit(limit::Real) = Float64(limit)
constant_limit(limit::JuMP.GenericAffExpr) =
    all(iszero, values(limit.terms)) ? Float64(limit.constant) : nothing
constant_limit(limit) = nothing

# The value a bound of `x` takes from `limit`, `nothing` when it has to be a row
function bound_value(model, x, limit)
    limits_as_bounds(model) && x isa VariableRef || return nothing
    c = constant_limit(limit)
    (c === nothing || !isfinite(c) || JuMP.is_fixed(x)) && return nothing
    return c
end

"""
    limit_above!(model, x, limit, name)
    limit_below!(model, x, limit, name)

`x ≤ limit` (`x ≥ limit`); `name()` gives the row's name.

In a model that takes limits as bounds ([`limits_as_bounds`](@ref)) a limit
that holds no variable is a bound of `x`, not a row: a row with one variable
is a bound the solver has to find again. The bound is only tightened, so
several limits on one variable leave the tightest. The row is written, as
in any other model, when the limit holds a variable (a capacity that is
built), when `x` is not a variable or is fixed, when the limit is not
finite (JuMP refuses the row, as it did) and when it lies beyond the bound
`x` has on its other side (the row made that model infeasible, and still
does). Returns the row, or `nothing` for a bound.
"""
function limit_above!(model, x, limit, name)
    c = bound_value(model, x, limit)
    if c === nothing || (JuMP.has_lower_bound(x) && c < JuMP.lower_bound(x))
        return @constraint(model, x <= limit, base_name = name())
    end
    JuMP.has_upper_bound(x) && JuMP.upper_bound(x) <= c || JuMP.set_upper_bound(x, c)
    return nothing
end

function limit_below!(model, x, limit, name)
    c = bound_value(model, x, limit)
    if c === nothing || (JuMP.has_upper_bound(x) && c > JuMP.upper_bound(x))
        return @constraint(model, x >= limit, base_name = name())
    end
    JuMP.has_lower_bound(x) && JuMP.lower_bound(x) >= c || JuMP.set_lower_bound(x, c)
    return nothing
end
