"""
battery_reserve.jl - Stored energy behind a battery's reserve, on demand

A reservable battery holds upward reserve within its power and within the
energy it stores (`BackedReserve`). The energy takes two variables and three
rows per battery, bus and step, a third of the rows of a dispatch window of a
136-node network, and holds the reserve back in few steps. An economic
dispatch window is built counting the power alone and solved; the solution is
checked against the energy, and the variables and rows of the batteries of
each reserve row it leaves short go into the model, which is solved again,
until none is short (`optimize_on_demand!`).

Unit commitment and the master have every row from the start, as a second
solve costs more than the rows left out save: three windows of unit commitment
took 15.1 s on average with a second MIP and 12.3 s with all the rows, and the
26-year plan of that network takes 189 work units of Gurobi's interior point
without them and 258 with them.
"""

"""
    WaitingReserve

A reserve row that counts the batteries `units` (each with the share of it
the row reads) by their power alone, `power − discharge + charge`; `sign` is
the sign their reserve has in the row's left side.
"""
struct WaitingReserve
    row::ConstraintRef
    sign::Float64
    units::Vector{Tuple{BackedReserve, Float64}}
end

"""
    BatteryReserves

The reserve rows of a model that wait for the energy of their batteries
(`model.ext[:battery_reserves]`). A model without the entry (unit commitment,
the AC formulations, the master) writes every battery's rows when it is built.
"""
struct BatteryReserves
    waiting::Vector{WaitingReserve}
end

BatteryReserves() = BatteryReserves(WaitingReserve[])

waiting_reserves(model) = get(model.ext, :battery_reserves, nothing)

"""
    hold_reserve!(model, unit) -> (r, c)

The variables of a battery's reserve, written with their rows the first time
a reserve row asks for them.
"""
function hold_reserve!(model, u::BackedReserve)
    u.held === nothing || return u.held
    r = @variable(model, lower_bound = 0, base_name = u.names[1])
    c = @variable(model, lower_bound = 0, base_name = u.names[2])
    @constraint(model, r + u.discharge <= u.power, base_name = u.names[3])
    @constraint(model, c <= u.charge, base_name = u.names[4])
    @constraint(model, u.e_r * r + u.e_c * c <= u.level, base_name = u.names[5])
    return u.held = (r, c)
end

"""
    add_battery_reserve!(expr, model, units, unit, share)

Add `share` of the reserve of `unit` to the reserve row being written in
`expr`: by its power alone where the row waits (`unit` joins `units`), and
within its stored energy otherwise.
"""
function add_battery_reserve!(expr::AffExpr, model, units, u::BackedReserve, share::Float64 = 1.0)
    if waiting_reserves(model) === nothing
        r, c = hold_reserve!(model, u)
        add_to_expression!(expr, share, r)
        add_to_expression!(expr, share, c)
    else
        add_to_expression!(expr, share, u.power)
        add_to_expression!(expr, -share, u.discharge)
        add_to_expression!(expr, share, u.charge)
        push!(units, (u, share))
    end
    return
end

# The reserve row `row` waits for the energy of its batteries
function wait_for_energy!(model, row, sign, units)
    isempty(units) || push!(waiting_reserves(model).waiting, WaitingReserve(row, sign, units))
    return
end

# The most reserve a battery can hold in the solution `solved` (MW)
function reserve_with_energy(u::BackedReserve, solved)
    add = max(0.0, solved(u.power) - solved(u.discharge))
    cut = max(0.0, solved(u.charge))
    level = max(0.0, solved(u.level))
    # The one that takes less energy per MW first
    first, e1, second, e2 = u.e_c <= u.e_r ? (cut, u.e_c, add, u.e_r) : (add, u.e_r, cut, u.e_c)
    first = min(first, level / e1)
    return first + min(second, (level - e1 * first) / e2)
end

# How far a reserve row may be short (MW, and relative to what its batteries hold)
const RESERVE_TOL_MW = 1e-4
const RESERVE_RTOL = 1e-6

# How much of the reserve the row needs its batteries do not have (MW)
function reserve_short(w::WaitingReserve, solved)
    counted, backed = 0.0, 0.0
    for (u, share) in w.units
        counted += share * (solved(u.power) - solved(u.discharge) + solved(u.charge))
        backed += share * reserve_with_energy(u, solved)
    end
    tol = RESERVE_TOL_MW + RESERVE_RTOL * counted
    counted - backed > tol || return 0.0
    # What the row holds beyond what it needs
    room = w.sign * (solved(constraint_object(w.row).func) - normalized_rhs(w.row))
    short = counted - backed - max(0.0, room)
    return short > tol ? short : 0.0
end

"""
    rows_short_of_energy(reserves, solved) -> (Vector{Int}, Float64)

Which of the reserve rows that wait (their places in `reserves.waiting`) need
more than their batteries can hold with the energy they store in the solution
`solved` (`SolvedValues`), and the largest shortfall (MW).
"""
function rows_short_of_energy(reserves::BatteryReserves, solved)
    rows, worst = Int[], 0.0
    for (k, w) in enumerate(reserves.waiting)
        short = reserve_short(w, solved)
        short > 0 || continue
        push!(rows, k)
        worst = max(worst, short)
    end
    return rows, worst
end

# What the name of a reserve row whose batteries are held within their energy
# adds to that of the row it was written for
const STORED_ROW = "_stored"

"""
    write_battery_reserves!(model, reserves, rows = eachindex(reserves.waiting))

Hold the batteries of the waiting reserve rows `rows` within their stored
energy: the variables and rows of each battery (`hold_reserve!`), and the
reserve row again, with `r + c` in the place of `power − discharge + charge`
(the row's name and `_stored`). These rows wait no more.

The row that counts the power stays, although the new one is at least as
tight: the model only gains rows and variables without a cost, so the basis
of its last solution is still dual feasible and the solver's dual simplex goes
on from it. A changed row takes that away: with the coefficients changed in
place, and the energy of every step written, 16 of 100 windows of a 136-node
network took from 6 to 335 s with Gurobi, and they take from 2.5 to 4.3 s.
"""
function write_battery_reserves!(model, reserves::BatteryReserves,
                                 rows = collect(eachindex(reserves.waiting)))
    for w in view(reserves.waiting, rows)
        now = constraint_object(w.row)
        stored = copy(now.func)
        counted = Set{VariableRef}()
        for (u, share) in w.units
            r, c = hold_reserve!(model, u)
            k = w.sign * share
            add_to_expression!(stored, k, r)
            add_to_expression!(stored, k, c)
            add_to_expression!(stored, -k, u.power)
            add_to_expression!(stored, k, u.discharge)
            add_to_expression!(stored, -k, u.charge)
            for part in (u.power, u.discharge, u.charge)
                part isa AffExpr && union!(counted, keys(part.terms))
            end
        end
        # A term that leaves the row leaves no rounding behind
        filter!(((v, a),) -> !(v in counted) ||
                    abs(a) > 1e-12 * abs(get(now.func.terms, v, 0.0)), stored.terms)
        @constraint(model, stored in now.set, base_name = name(w.row) * STORED_ROW)
    end
    deleteat!(reserves.waiting, rows)
    return
end

# The reserve rows of a copy of `model` that wait, over the copy's columns
function copy_battery_reserves!(new_model, model, reference_map)
    reserves = waiting_reserves(model)
    reserves === nothing && return
    mapped = IdDict{BackedReserve, BackedReserve}()
    over(x::Float64) = x
    over(e::AffExpr) = AffExpr(e.constant, (reference_map[v] => a for (v, a) in e.terms)...)
    unit(u) = get!(mapped, u) do
        BackedReserve(over(u.power), over(u.discharge), over(u.charge), over(u.level), u.e_r, u.e_c,
            u.names, u.held === nothing ? nothing : map(v -> reference_map[v], u.held))
    end
    new_model.ext[:battery_reserves] = BatteryReserves(
        [WaitingReserve(reference_map[w.row], w.sign, [(unit(u), share) for (u, share) in w.units])
         for w in reserves.waiting])
    return
end
