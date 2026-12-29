"""
battery_reserve.jl - Stored energy behind a battery's reserve, on demand

A reservable battery holds upward reserve within its power and within the
energy it stores (`BackedReserve`). The energy takes two variables and three
rows per battery, bus and step, a third of the rows of a dispatch window of a
136-node network, and holds the reserve back in few steps. The model is built
counting the power alone and solved; the solution is checked against the
energy and, if it leaves a reserve row short, the variables and rows of every
battery go into the model, which is solved once more (`optimize_on_demand!`).

All of them go at once, not those of the short rows or days: with only the
40 days of 208 that fell short written, the 26-year plan of that network fell
short in another one, and the third solve cost more than the rows left out
had saved.
Unit commitment has every row from the start: three of its windows took 15.1 s
on average with a second MIP and 12.3 s with all the rows.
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
the AC formulations, the days of Benders) writes every battery's rows when it
is built.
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
    rows_short_of_energy(reserves, solved) -> (Int, Float64)

How many of the reserve rows that wait need more than their batteries can hold
with the energy they store in the solution `solved` (`SolvedValues`), and the
largest shortfall (MW).
"""
function rows_short_of_energy(reserves::BatteryReserves, solved)
    rows, worst = 0, 0.0
    for w in reserves.waiting
        short = reserve_short(w, solved)
        short > 0 || continue
        rows += 1
        worst = max(worst, short)
    end
    return rows, worst
end

"""
    write_battery_reserves!(model, reserves)

Count the batteries of every reserve row that waits within their stored
energy: in each row, `r + c` takes the place of `power − discharge + charge`.
None waits after it.
"""
function write_battery_reserves!(model, reserves::BatteryReserves)
    for w in reserves.waiting
        change = AffExpr(0.0)       # of the row's left side
        for (u, share) in w.units
            r, c = hold_reserve!(model, u)
            k = w.sign * share
            add_to_expression!(change, k, r)
            add_to_expression!(change, k, c)
            add_to_expression!(change, -k, u.power)
            add_to_expression!(change, k, u.discharge)
            add_to_expression!(change, -k, u.charge)
        end
        now = constraint_object(w.row).func.terms
        for (v, d) in change.terms
            a = get(now, v, 0.0)
            new = a + d
            # A term that leaves the row leaves no rounding behind
            abs(new) <= 1e-12 * max(abs(a), abs(d)) && (new = 0.0)
            set_normalized_coefficient(w.row, v, new)
        end
        change.constant == 0 ||
            set_normalized_rhs(w.row, normalized_rhs(w.row) - change.constant)
    end
    empty!(reserves.waiting)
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
