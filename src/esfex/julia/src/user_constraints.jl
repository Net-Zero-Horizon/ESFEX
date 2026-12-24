# user_constraints.jl
#
# Additive, user-defined constraints applied at the end of a model build.
# Two front doors share this one mechanism:
#   * Declarative config constraints  -> the built-in "linear" hook below.
#   * Plugin Julia overlays           -> call `register_constraint_hook!` at
#     include time to add their own constraint `type`s.
#
# A "spec" is a Dict coming from the Python side, e.g. for the linear hook:
#   Dict("name"=>"cap_coal", "type"=>"linear", "sense"=>"<=", "rhs"=>500.0,
#        "terms"=>[Dict("variable"=>"gen_output","index"=>[3,-1],"coefficient"=>1.0)])
# Index entries are 1-based; a `-1` means "sum over that axis" (e.g. all hours).

const CONSTRAINT_HOOKS = Dict{String,Function}()

"""
    register_constraint_hook!(type, fn)

Register a constraint hook. `fn` is called as `fn(model, vars, input, spec)` for
each user constraint whose `spec["type"] == type`.
"""
register_constraint_hook!(t::AbstractString, fn::Function) =
    (CONSTRAINT_HOOKS[String(t)] = fn)

"Remove all registered hooks (used by tests)."
clear_constraint_hooks!() = empty!(CONSTRAINT_HOOKS)

"""
    apply_user_constraints!(model, vars, input, specs)

Apply each spec by dispatching on `spec["type"]` to a registered hook. No-op
when `specs` is `nothing`/empty, so models without user constraints are
unchanged.
"""
function apply_user_constraints!(model::Model, vars, input, specs)
    (specs === nothing) && return
    for spec in specs
        t = String(get(spec, "type", "linear"))
        if !haskey(CONSTRAINT_HOOKS, t)
            nm = get(spec, "name", "?")
            error("Unknown custom constraint type '$t' (constraint '$nm'). " *
                  "Registered types: $(sort(collect(keys(CONSTRAINT_HOOKS))))")
        end
        CONSTRAINT_HOOKS[t](model, vars, input, spec)
    end
    return
end

# ── Built-in "linear" hook ────────────────────────────────────────────────

function _linear_constraint_hook!(model::Model, vars, input, spec)
    name = String(get(spec, "name", "user_constraint"))
    terms = get(spec, "terms", nothing)
    (terms === nothing || isempty(terms)) &&
        error("Linear custom constraint '$name' has no terms.")

    expr = AffExpr(0.0)
    for term in terms
        var = String(term["variable"])
        idx = Int[Int(i) for i in term["index"]]
        coeff = Float64(get(term, "coefficient", 1.0))
        add_to_expression!(expr, coeff, resolve_term(vars, input, var, idx, name))
    end

    rhs = Float64(spec["rhs"])
    sense = String(spec["sense"])
    _check_lead_times(vars, input, name, terms, expr, sense, rhs)
    # Its own family in the master's binding report (master_diagnostics)
    push!(get!(() -> Set{String}(), model.ext, :user_constraint_names), name)
    if sense == "<="
        @constraint(model, expr <= rhs, base_name = name)
    elseif sense == ">="
        @constraint(model, expr >= rhs, base_name = name)
    elseif sense == "==" || sense == "="
        @constraint(model, expr == rhs, base_name = name)
    else
        error("Invalid sense '$sense' in custom constraint '$name' (use <=, >=, ==).")
    end
    return
end

# The dispatch has no construction times
_check_lead_times(vars, input, name, terms, expr, sense, rhs) = nothing

"""
    _check_lead_times(vars::MasterProblemVariables, input, name, terms, expr, sense, rhs)

Stop with the reason when the constraint asks for a build in years its
technologies or corridors cannot enter service yet (`lead_time`): no variable
is left in it and 0 does not meet it, so the master would only come out
infeasible.
"""
function _check_lead_times(vars::MasterProblemVariables, input, name::String, terms,
                           expr::AffExpr, sense::String, rhs::Float64)
    isempty(expr.terms) || return nothing
    met = sense == "<=" ? 0.0 <= rhs : sense == ">=" ? 0.0 >= rhs : rhs == 0.0
    met && return nothing
    num_years = length(input.years)
    ypp = vars.years_per_inv_period
    late = String[]
    for term in terms
        variable, idx = String(term["variable"]), Int.(term["index"])
        yr = idx[1]
        # What the term names, with its construction time
        named = if variable == "transfer_investment"
            [("line between buses $i and $j", corridor_lead_time(input.network, i, j))
             for (i, j, _) in corridor_rooms(input)
             if all(b -> b == -1 || b in (i, j), idx[2:3])]
        else
            techs = variable == "tech_investment" ? input.technologies :
                    input.battery_technologies
            [(techs[t].name, techs[t].lead_time) for t in eachindex(techs)
             if idx[2] in (-1, t)]
        end
        for (what, lead) in named
            lead > 0 || continue
            starts = build_starts(input, lead, ypp, num_years)
            (yr == -1 ? isempty(starts) :
             yr <= num_years && is_inv_period_start(yr, ypp) && !(yr in starts)) || continue
            push!(late, "$what (lead_time $lead) " *
                (!isempty(starts) ? "from $(input.years[first(starts)]) on" :
                 num_years == 1 ? "from $(input.years[1] + lead - input.years_before) on" :
                 "not within the horizon"))
        end
    end
    isempty(late) && return nothing
    error("Custom constraint '$name' cannot be met: it asks for a build that cannot be in " *
          "service in the years it names. What it names can enter service: " *
          join(unique(late), "; ") * ".")
end

# ── Variable resolvers (the documented "decision-variable registry") ──────
# Each returns an AffExpr (a sum of the referenced JuMP variables), expanding
# any `-1` index into a sum over that axis (and summing over a generator's /
# battery's active buses, which are an internal detail).

_hours(input) = 1:input.temporal.hours

function _hour_range(h::Int, input)
    h == -1 ? _hours(input) : (h:h)
end

"""
    resolve_term(vars::PowerSystemVariables, input, variable, idx, cname)

Operational decision variables. Supported `variable` names and their `idx`:
  * "gen_output"   [generator, hour]   (summed over the generator's buses)
  * "load_shed"    [node, hour]
  * "curtailment"  [node, hour]
  * "bat_charge" / "bat_discharge" / "bat_soc"  [battery, hour]
  * "power_flow"   [from_node, to_node, hour]
Use `-1` for a hour/generator index to sum over that axis.
"""
function resolve_term(vars::PowerSystemVariables, input, variable::String,
                      idx::Vector{Int}, cname::String)
    e = AffExpr(0.0)
    if variable == "gen_output"
        g, h = idx[1], idx[2]
        for bus in vars.buses_of_gen[g], hh in _hour_range(h, input)
            add_to_expression!(e, 1.0, vars.gen_output[g, bus, hh])
        end
    elseif variable in ("bat_charge", "bat_discharge", "bat_soc")
        arr = getfield(vars, Symbol(variable))
        bi, h = idx[1], idx[2]
        for bus in vars.buses_of_bat[bi], hh in _hour_range(h, input)
            add_to_expression!(e, 1.0, arr[bi, bus, hh])
        end
    elseif variable == "load_shed"
        n, h = idx[1], idx[2]
        for hh in _hour_range(h, input)
            add_to_expression!(e, 1.0, vars.load_shed[n, hh])
        end
    elseif variable == "curtailment"
        # A node with no variable renewable has no curtailment (zero)
        n, h = idx[1], idx[2]
        for hh in _hour_range(h, input)
            add_to_expression!(e, 1.0, node_hour_term(vars.curtailment, n, hh))
        end
    elseif variable == "power_flow"
        # All parallel branches of the pair, signed for from → to
        from, to, h = idx[1], idx[2], idx[3]
        key = from < to ? (from, to) : (to, from)
        haskey(vars.pair_lines, key) || error("Custom constraint '$cname': " *
            "no line between buses $from and $to for power_flow.")
        for hh in _hour_range(h, input)
            add_to_expression!(e, pair_flow(vars, from, to, hh))
        end
    else
        error("Unsupported operational variable '$variable' in custom " *
              "constraint '$cname'. Supported: gen_output, load_shed, " *
              "curtailment, bat_charge, bat_discharge, bat_soc, power_flow.")
    end
    return e
end

"""
    resolve_term(vars::MasterProblemVariables, input, variable, idx, cname)

Investment decision variables:
  * "tech_investment"            [year, tech, bus]
  * "bat_tech_power_investment"  [year, battery tech, bus]
  * "bat_tech_capacity_investment"  [year, battery tech, bus]
  * "transfer_investment"        [year, from_bus, to_bus]
The year is that of entry into service; a technology or corridor has no
variable in a year its `lead_time` rules out (`build_starts`), and counts as
0 there.
Buses of the master network (one per node when the systems are merged). Use
`-1` for year/tech/bus to sum over that axis. A corridor has one investment
variable, whichever order its two buses are given in; with one bus left at
`-1` the term covers every corridor at the other, with both every corridor,
each once. A technology is built per site
(`candidate_sites`): its build at a bus is the bus's share of its site's
build, 0 at a bus where it cannot be built.
"""
function resolve_term(vars::MasterProblemVariables, input, variable::String,
                      idx::Vector{Int}, cname::String)
    e = AffExpr(0.0)
    if variable in ("tech_investment", "bat_tech_power_investment",
                    "bat_tech_capacity_investment")
        nested = getfield(vars, Symbol(variable))  # Dict{year}{tech} -> Vector{site}
        all_sites = variable == "tech_investment" ? vars.tech_sites : vars.bat_tech_sites
        yr, tech, bus = idx[1], idx[2], idx[3]
        n_buses = input.network.num_buses
        bus == -1 || 1 <= bus <= n_buses ||
            error("Custom constraint '$cname': bus $bus of '$variable' is not one of " *
                  "the $n_buses buses of the master network.")
        years = yr == -1 ? collect(keys(nested)) : [yr]
        for y in years
            haskey(nested, y) || continue
            techs = tech == -1 ? collect(keys(nested[y])) : [tech]
            for t in techs
                haskey(nested[y], t) || continue
                vec = nested[y][t]
                sites = all_sites[t]
                if bus == -1
                    for x in vec
                        add_to_expression!(e, 1.0, x)
                    end
                elseif sites.site_of_bus[bus] != 0
                    add_to_expression!(e, sites.share_of_bus[bus], vec[sites.site_of_bus[bus]])
                end
            end
        end
    elseif variable == "transfer_investment"
        nested = vars.transfer_investment  # Dict{year}{(from,to)} -> VariableRef
        yr, from, to = idx[1], idx[2], idx[3]
        years = yr == -1 ? collect(keys(nested)) : [yr]
        for y in years
            haskey(nested, y) || continue
            for (pair, ref) in nested[y]
                (from == -1 || from in pair) || continue
                (to == -1 || to in pair) || continue
                (from == to && from != -1) && continue
                add_to_expression!(e, 1.0, ref)
            end
        end
    else
        error("Unsupported investment variable '$variable' in custom " *
              "constraint '$cname'. Supported: tech_investment, " *
              "bat_tech_power_investment, bat_tech_capacity_investment, " *
              "transfer_investment.")
    end
    return e
end

# Register the built-in declarative hook.
register_constraint_hook!("linear", _linear_constraint_hook!)
