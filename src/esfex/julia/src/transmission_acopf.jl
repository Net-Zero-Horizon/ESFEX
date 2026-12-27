"""
transmission_acopf.jl - AC Optimal Power Flow Formulations

Implements multiple ACOPF formulations as JuMP constraints, integrated into
the ESFEX operational dispatch model. The user selects one via power_flow_mode:

  - "acopf_soc"   : Second-Order Cone relaxation (W-space)  — convex, conic solver
  - "acopf_qc"    : Quadratic Convex relaxation (W-space + McCormick) — convex, conic solver
  - "acopf_sdp"   : Semidefinite Programming relaxation — convex, Clarabel/SCS
  - "acopf_polar"  : Polar NLP (exact, V-θ) — nonlinear, Ipopt
  - "acopf_rect"   : Rectangular NLP (exact, e-f) — nonlinear, Ipopt

All formulations share the same KCL structure (active + reactive power balance)
and differ only in how voltage-power flow relationships are modeled.

Reference:
  - Jabr (2006): Radial distribution load flow using conic programming
  - Coffrin et al. (2015): The QC relaxation
  - Bai et al. (2008): SDP relaxation of OPF
  - Jabr (2012), Molzahn et al. (2013): its chordal decomposition
  - Gan and Low (2014): voltages and currents in place of voltages
  - Cain et al. (2012): History of optimal power flow
"""

using JuMP: @variable, @constraint, @expression, Model, AffExpr, VariableRef
using JuMP: add_to_expression!, SecondOrderCone, RotatedSecondOrderCone, PSDCone
using JuMP: fix, value, has_values, set_objective_coefficient, set_start_value
using JuMP: all_variables, all_constraints, constraint_object, name
using JuMP: is_fixed, fix_value, has_lower_bound, has_upper_bound, lower_bound, upper_bound
using JuMP: set_lower_bound, set_upper_bound, set_optimizer, set_optimize_hook, copy_model
using JuMP: list_of_constraint_types, optimize!, termination_status, objective_function
using JuMP: @objective
import MathOptInterface as MOI

# =============================================================================
# Formulation Types (dispatch pattern)
# =============================================================================

abstract type ACOPFFormulation end
struct SOCFormulation     <: ACOPFFormulation end
struct QCFormulation      <: ACOPFFormulation end
struct SDPFormulation     <: ACOPFFormulation end
struct PolarNLPFormulation  <: ACOPFFormulation end
struct RectNLPFormulation   <: ACOPFFormulation end

function parse_acopf_formulation(mode::String)::ACOPFFormulation
    mode == "acopf_soc"   && return SOCFormulation()
    mode == "acopf_qc"    && return QCFormulation()
    mode == "acopf_sdp"   && return SDPFormulation()
    mode == "acopf_polar" && return PolarNLPFormulation()
    mode == "acopf_rect"  && return RectNLPFormulation()
    error("Unknown ACOPF formulation: $mode. " *
          "Valid: acopf_soc, acopf_qc, acopf_sdp, acopf_polar, acopf_rect")
end

# =============================================================================
# Network Data for ACOPF
# =============================================================================

"""
    ACOPFBranch

Precomputed admittance parameters for a single branch (line or transformer).

The 4-terminal admittance model:
    S_from = V_i × I_from*  where  I_from = Y_ff × V_i + Y_ft × V_j
    S_to   = V_j × I_to*    where  I_to   = Y_tf × V_i + Y_tt × V_j

In W-space:
    P_from = g_ff × w_ii + g_ft × wr + b_ft × wi
    Q_from = -b_ff × w_ii - b_ft × wr + g_ft × wi
    P_to   = g_tt × w_jj + g_tf × wr - b_tf × wi
    Q_to   = -b_tt × w_jj - b_tf × wr - g_tf × wi
"""
struct ACOPFBranch
    from_bus::Int
    to_bus::Int
    # From-side self admittance: Y_ff = (g_s + jb_s)/t² + j×b_sh/(2t²)
    g_ff::Float64
    b_ff::Float64
    # From→to mutual admittance: Y_ft = -(g_s + jb_s)/t
    g_ft::Float64
    b_ft::Float64
    # To-side self admittance: Y_tt = g_s + jb_s + j×b_sh/2
    g_tt::Float64
    b_tt::Float64
    # To→from mutual admittance: Y_tf = -(g_s + jb_s)/t
    g_tf::Float64
    b_tf::Float64
    # Thermal limit (MVA apparent power)
    capacity_mva::Float64
    # Tap ratio (1.0 for lines)
    tap::Float64
    # line_id (lines) or name (transformers), for scheduled-outage masks
    id::String
end

"""
    ACOPFDCLine

A DC line of an ACOPF network: a flow its converters set, within its rating
(`limit` [step], MW, scheduled outages included), from `from_bus` to
`to_bus`, with a loss of `r f²` MW, half at each end. It ties no voltages and
exchanges no reactive power. `listed` is its position in the DC formulation's
list of branches.
"""
struct ACOPFDCLine
    from_bus::Int
    to_bus::Int
    r::Float64                 # MW lost per MW² carried
    limit::Vector{Float64}
    listed::Int
end

"""
    ACOPFNetwork

Precomputed network data for ACOPF formulations.
"""
struct ACOPFNetwork
    num_buses::Int
    branches::Vector{ACOPFBranch}
    # Index: for each bus, list of (branch_index, is_from_side) tuples
    bus_branches::Vector{Vector{Tuple{Int, Bool}}}
    slack_bus::Int
    base_mva::Float64
    v_min::Float64          # per-unit min voltage
    v_max::Float64          # per-unit max voltage
    max_angle_diff_rad::Float64
    # Y-bus matrix (for NLP bus-injection form and SDP)
    ybus::Matrix{ComplexF64}
    # Thermal limit [branch, step] in p.u., scheduled outages included: 0
    # while the branch is out of service (open: it carries nothing and ties no
    # voltages, as in the DC flow)
    limit_pu::Matrix{Float64}
    # Position of each branch in the DC formulation's list (`TransmissionDC`:
    # lines, then transformers, without self-loops), and the buses of each
    # entry of that list, lower first
    listed::Vector{Int}
    ends::Vector{Tuple{Int, Int}}
    dc_lines::Vector{ACOPFDCLine}
end

in_service(net::ACOPFNetwork, l::Int, t::Int) = net.limit_pu[l, t] > 0

"""
    ACOPFNetwork(network::NetworkConfig, input::PowerSystemInput)

Build ACOPF network data from the system configuration. A line or transformer
below `BRANCH_MIN_MW` is not in it, as it carries nothing in the DC flow: a
line without a capacity, or a candidate the master has not built, would
otherwise tie its two ends with no limit.
"""
function ACOPFNetwork(network::NetworkConfig, input::PowerSystemInput)
    n_bus = network.num_buses
    branches = ACOPFBranch[]
    listed = Int[]
    ends = Tuple{Int, Int}[]
    dc_lines = ACOPFDCLine[]

    # Minimum reactance to prevent extreme admittances from very short
    # lines/bus-ties. With x_min=0.01: max |b| = 100 p.u. per branch.
    # Ipopt handles these fine; conic solvers (SCS/Clarabel) struggle
    # with the resulting coefficient ranges but we now use NLP form.
    x_min_pu = input.acopf_min_reactance_pu

    # Process transmission lines
    line_data = network_lines(network)
    for line in line_data
        i, j = line.from_node, line.to_node
        i == j && continue  # skip self-loops
        push!(ends, minmax(i, j))
        line.capacity_mw >= BRANCH_MIN_MW || continue
        if is_dc_line(line)
            push!(dc_lines, ACOPFDCLine(i, j, line.resistance_pu / network.s_base,
                [line.capacity_mw * max(branch_outage_factor(input, line.line_id, t), 0.0)
                 for t in 1:size(input.demand, 1)], length(ends)))
            continue
        end

        r = line.resistance_pu
        x = line.reactance_pu
        b_sh = line.susceptance_pu

        if abs(x) < 1e-12 && abs(r) < 1e-12
            continue
        end

        # Clamp small reactances to prevent numerical issues
        if abs(x) < x_min_pu
            x = sign(x) == 0 ? x_min_pu : copysign(x_min_pu, x)
        end

        y_s = 1.0 / complex(r, x)
        g_s = real(y_s)
        b_s = imag(y_s)

        # Line (tap = 1): Y_ff = y_s + j*b_sh/2, Y_ft = -y_s
        push!(branches, ACOPFBranch(
            i, j,
            g_s, b_s + b_sh/2,          # g_ff, b_ff
            -g_s, -b_s,                  # g_ft, b_ft
            g_s, b_s + b_sh/2,           # g_tt, b_tt
            -g_s, -b_s,                  # g_tf, b_tf
            line.capacity_mw,            # capacity_mva (use MW ≈ MVA for consistency)
            1.0,                         # tap
            line.line_id
        ))
        push!(listed, length(ends))
    end

    # Process transformers
    tap_limits = (input.acopf_tap_ratio_min, input.acopf_tap_ratio_max)
    for trafo in network.transformers
        i, j = trafo.from_node, trafo.to_node
        i == j || push!(ends, minmax(i, j))
        trafo.rated_power_mva >= BRANCH_MIN_MW || continue
        r = trafo.resistance_pu
        x = trafo.reactance_pu
        t = offnominal_tap(trafo, tap_limits)

        if abs(x) < 1e-12
            x = trafo.impedance_pu * 0.99
        end

        y_s = 1.0 / complex(r, x)
        g_s = real(y_s)
        b_s = imag(y_s)

        push!(branches, ACOPFBranch(
            i, j,
            g_s / t^2, b_s / t^2,       # g_ff, b_ff
            -g_s / t, -b_s / t,          # g_ft, b_ft
            g_s, b_s,                     # g_tt, b_tt
            -g_s / t, -b_s / t,          # g_tf, b_tf
            trafo.rated_power_mva,       # capacity_mva
            t,                           # tap
            trafo.name
        ))
        push!(listed, i == j ? 0 : length(ends))
    end

    # Build bus → branch index
    bus_branches = [Tuple{Int,Bool}[] for _ in 1:n_bus]
    for (l, br) in enumerate(branches)
        push!(bus_branches[br.from_bus], (l, true))
        push!(bus_branches[br.to_bus], (l, false))
    end

    # Build Y-bus from existing function (for NLP and SDP)
    ybus = build_ybus(filter(l -> l.capacity_mw >= BRANCH_MIN_MW, line_data),
                      filter(tr -> tr.rated_power_mva >= BRANCH_MIN_MW, network.transformers),
                      n_bus; tap_limits)

    # Read ACOPF parameters from input
    base_mva = input.acopf_base_mva
    v_min = input.acopf_v_min
    v_max = input.acopf_v_max

    limit_pu = [br.capacity_mva * max(branch_outage_factor(input, br.id, t), 0.0) / base_mva
                for br in branches, t in 1:size(input.demand, 1)]

    return ACOPFNetwork(
        n_bus, branches, bus_branches,
        network.slack_bus, base_mva, v_min, v_max,
        network.max_angle_diff_rad, ybus, limit_pu, listed, ends, dc_lines
    )
end

# =============================================================================
# ACOPF Variables Container
# =============================================================================

"""
    ACOPFVariables

Container for ACOPF-specific decision variables. Only the fields relevant
to the selected formulation are populated; others are `nothing`.
"""
mutable struct ACOPFVariables
    formulation::String

    # W-space variables (SOC / QC / SDP)
    w::Union{Matrix{VariableRef}, Nothing}               # V² diagonal [bus, hour]
    wr::Union{Matrix{VariableRef}, Nothing}               # Re(V_i⋅V_j*) [branch, hour]
    wi::Union{Matrix{VariableRef}, Nothing}               # Im(V_i⋅V_j*) [branch, hour]

    # Polar NLP variables
    vm::Union{Matrix{VariableRef}, Nothing}               # |V| [bus, hour]
    va::Union{Matrix{VariableRef}, Nothing}               # θ   [bus, hour]

    # Rectangular NLP variables
    vr::Union{Matrix{VariableRef}, Nothing}               # e = V cos θ [bus, hour]
    vi_rect::Union{Matrix{VariableRef}, Nothing}          # f = V sin θ [bus, hour]

    # Reactive generation (all formulations) — SparseAxisArray [gen, bus, hour]
    q_gen::Any

    # Reactive power balance constraint refs (for dual extraction)
    q_balance_constraints::Union{Dict{Tuple{Int,Int}, Any}, Nothing}

    # Net active injection [bus, hour] in MW (exact formulations): the DC
    # dispatch that Ipopt starts from balances it with DC flows
    injection::Union{Matrix{AffExpr}, Nothing}

    # The branches, for the flows of the solved model
    net::Union{ACOPFNetwork, Nothing}

    # Flow and loss of the DC lines [line, step] in MW
    dc_flow::Union{Matrix{VariableRef}, Nothing}
    dc_loss::Union{Matrix{VariableRef}, Nothing}
end

function ACOPFVariables(formulation::String)
    return ACOPFVariables(
        formulation,
        nothing, nothing, nothing,    # w, wr, wi
        nothing, nothing,             # vm, va
        nothing, nothing,             # vr, vi_rect
        nothing,                      # q_gen
        Dict{Tuple{Int,Int}, Any}(),  # q_balance_constraints
        nothing,                      # injection
        nothing,                      # net
        nothing, nothing              # dc_flow, dc_loss
    )
end

# =============================================================================
# Variable Construction (per formulation)
# =============================================================================

"""
    build_acopf_variables!(model, net, vars, input, formulation) → ACOPFVariables

Create ACOPF decision variables appropriate for the selected formulation.
"""
function build_acopf_variables!(model::Model, net::ACOPFNetwork,
                                 vars::PowerSystemVariables,
                                 input::PowerSystemInput,
                                 formulation::ACOPFFormulation)
    n_bus = net.num_buses
    n_br = length(net.branches)
    hours = size(input.demand, 1)
    av = ACOPFVariables(input.power_flow_mode)
    av.net = net

    # --- Reactive generation variables (shared across all formulations) ---
    # Sparse: only for gen-bus pairs with capacity
    q_gen_pairs = Tuple{Int,Int,Int}[]
    for g in 1:length(input.generators)
        for i in vars.buses_of_gen[g]
            for t in 1:hours
                push!(q_gen_pairs, (g, i, t))
            end
        end
    end

    if !isempty(q_gen_pairs)
        av.q_gen = @variable(model, [idx in q_gen_pairs],
            base_name = "q_gen",
            lower_bound = _q_min_gen(input, idx[1], idx[2]),
            upper_bound = _q_max_gen(input, idx[1], idx[2])
        )
    else
        av.q_gen = nothing
    end

    # --- Formulation-specific voltage variables ---
    _build_voltage_variables!(model, net, av, input, hours, formulation)

    isempty(net.dc_lines) || _build_dc_lines!(model, net, av, hours, formulation)

    return av
end

"""
    _build_dc_lines!(model, net, av, hours, formulation)

Flow `f` and loss `p = r f²` (MW) of the DC lines (`ACOPFDCLine`): an
equality in the exact formulations, `p ≥ r f²` as a cone in the relaxations,
where `p` is at most the loss at the rating.
"""
function _build_dc_lines!(model, net, av, hours, formulation)
    exact = formulation isa Union{PolarNLPFormulation, RectNLPFormulation}
    lines = net.dc_lines
    av.dc_flow = [@variable(model, lower_bound = -d.limit[t], upper_bound = d.limit[t],
                            base_name = "dc_line_flow_$(k)_$(t)")
                  for (k, d) in enumerate(lines), t in 1:hours]
    av.dc_loss = [@variable(model, lower_bound = 0, upper_bound = d.r * d.limit[t]^2,
                            base_name = "dc_line_loss_$(k)_$(t)")
                  for (k, d) in enumerate(lines), t in 1:hours]
    for (k, d) in enumerate(lines), t in 1:hours
        d.r * d.limit[t] > 0 || continue
        f, p = av.dc_flow[k, t], av.dc_loss[k, t]
        # In units of the rating: MW² beside MW spreads the coefficients
        F = d.limit[t]
        if exact
            @constraint(model, p / (d.r * F^2) == (f / F)^2,
                        base_name = "dc_line_loss_def_$(k)_$(t)")
        else
            @constraint(model, [0.5, p / (d.r * F^2), f / F] in RotatedSecondOrderCone(),
                        base_name = "dc_line_loss_def_$(k)_$(t)")
        end
    end
end

"""
    _angle_references(net) -> Vector{Int}

The lowest bus of every island of the AC network without the slack bus. The
angles of an island joined to the rest by DC lines or converters alone need a
reference of their own.
"""
_angle_references(net::ACOPFNetwork) =
    [first(island) for island in ybus_islands(net.ybus) if !(net.slack_bus in island)]

# Q limit helpers
# Note: rated_power is per-bus (not per-node) when num_buses > num_nodes.
# Always index by bus, not by bus_to_node[bus].
function _q_max_gen(input::PowerSystemInput, g::Int, bus::Int)
    if haskey(input.gen_q_limits, g)
        node = input.network.bus_to_node[bus]
        if node <= length(input.gen_q_limits[g])
            return input.gen_q_limits[g][node]
        end
    end
    # Estimate from power factor: Q_max = P × tan(acos(pf))
    rated = bus <= length(input.generators[g].rated_power) ?
        input.generators[g].rated_power[bus] : 0.0
    pf = input.acopf_default_power_factor
    return rated * tan(acos(clamp(pf, 0.1, 1.0)))
end

function _q_min_gen(input::PowerSystemInput, g::Int, bus::Int)
    if haskey(input.gen_q_limits_min, g)
        node = input.network.bus_to_node[bus]
        if node <= length(input.gen_q_limits_min[g])
            return input.gen_q_limits_min[g][node]
        end
    end
    # Default: can absorb up to ratio × Q_max
    return -input.acopf_q_min_ratio * _q_max_gen(input, g, bus)
end

# ---------------------------------------------------------------------------
# SOC / QC variables: W-space
# ---------------------------------------------------------------------------
function _build_voltage_variables!(model, net, av, input, hours,
                                    ::Union{SOCFormulation, QCFormulation})
    n_bus = net.num_buses
    n_br = length(net.branches)

    # w[i,t] = V_i² (voltage magnitude squared)
    av.w = @variable(model, [i=1:n_bus, t=1:hours],
        lower_bound = net.v_min^2,
        upper_bound = net.v_max^2,
        base_name = "w")

    # Fix slack bus voltage to 1.0 p.u.
    for t in 1:hours
        fix(av.w[net.slack_bus, t], 1.0; force=true)
    end

    # wr[l,t] = V_i × V_j × cos(θ_i - θ_j)  for branch l
    wr_lb = -net.v_max^2  # Minimum possible (cos = -1)
    wr_ub = net.v_max^2   # Maximum possible (cos = 1)
    av.wr = @variable(model, [l=1:n_br, t=1:hours],
        lower_bound = wr_lb,
        upper_bound = wr_ub,
        base_name = "wr")

    # wi[l,t] = V_i × V_j × sin(θ_i - θ_j)  for branch l
    av.wi = @variable(model, [l=1:n_br, t=1:hours],
        lower_bound = -net.v_max^2,
        upper_bound = net.v_max^2,
        base_name = "wi")

    # Flat voltage start: V=1 p.u., θ=0 → w=1, wr=1, wi=0
    for i in 1:n_bus, t in 1:hours
        set_start_value(av.w[i, t], 1.0)
    end
    for l in 1:n_br, t in 1:hours
        set_start_value(av.wr[l, t], 1.0)
        set_start_value(av.wi[l, t], 0.0)
    end
end

# ---------------------------------------------------------------------------
# SDP variables: W-space, one entry per bus pair
# ---------------------------------------------------------------------------
function _build_voltage_variables!(model, net, av, input, hours, ::SDPFormulation)
    # w[i,t] = V_i² (voltage magnitude squared)
    av.w = @variable(model, [i=1:net.num_buses, t=1:hours],
        lower_bound = net.v_min^2,
        upper_bound = net.v_max^2,
        base_name = "w")
    for t in 1:hours
        fix(av.w[net.slack_bus, t], 1.0; force=true)
    end

    # wr + j wi [l,t] = V_i × V_j* of branch l: an entry of the voltage matrix,
    # the same one for the branches in parallel. SDP-1 bounds it: |W_ij| ≤ v_max²
    n_br = length(net.branches)
    av.wr = Matrix{VariableRef}(undef, n_br, hours)
    av.wi = Matrix{VariableRef}(undef, n_br, hours)
    first_of = _pair_branches(net)
    for (l, br) in enumerate(net.branches), t in 1:hours
        i, j = br.from_bus, br.to_bus
        f = i == j ? l : first_of[minmax(i, j)]
        if i == j                       # both ends at one bus: V_i V_i*
            av.wr[l, t] = av.w[i, t]
            av.wi[l, t] = @variable(model, base_name = "wi[$l,$t]")
            fix(av.wi[l, t], 0.0)
        elseif f == l
            av.wr[l, t] = @variable(model, base_name = "wr[$l,$t]")
            av.wi[l, t] = @variable(model, base_name = "wi[$l,$t]")
        else
            av.wr[l, t] = av.wr[f, t]
            if net.branches[f].from_bus == i
                av.wi[l, t] = av.wi[f, t]
            else                        # drawn the other way: W_ji = W_ij*
                av.wi[l, t] = @variable(model, base_name = "wi[$l,$t]")
                @constraint(model, av.wi[l, t] == -av.wi[f, t],
                            base_name = "wi_reversed_$(l)_$(t)")
            end
        end
    end
end

# The first branch of each pair of buses (lower, higher) joined by any
function _pair_branches(net::ACOPFNetwork)
    first_of = Dict{Tuple{Int, Int}, Int}()
    for (l, br) in enumerate(net.branches)
        br.from_bus == br.to_bus && continue
        get!(first_of, minmax(br.from_bus, br.to_bus), l)
    end
    return first_of
end

# ---------------------------------------------------------------------------
# Polar NLP variables: V, θ
# ---------------------------------------------------------------------------
function _build_voltage_variables!(model, net, av, input, hours, ::PolarNLPFormulation)
    n_bus = net.num_buses

    av.vm = @variable(model, [i=1:n_bus, t=1:hours],
        lower_bound = net.v_min,
        upper_bound = net.v_max,
        base_name = "vm")

    av.va = @variable(model, [i=1:n_bus, t=1:hours],
        lower_bound = -π, upper_bound = π,
        base_name = "va")

    # Fix slack bus
    for t in 1:hours
        fix(av.vm[net.slack_bus, t], 1.0; force=true)
        fix(av.va[net.slack_bus, t], 0.0; force=true)
        for i in _angle_references(net)
            fix(av.va[i, t], 0.0; force=true)
        end
    end

    # Flat voltage start: V=1, θ=0
    for i in 1:n_bus, t in 1:hours
        set_start_value(av.vm[i, t], 1.0)
        set_start_value(av.va[i, t], 0.0)
    end
end

# ---------------------------------------------------------------------------
# Rectangular NLP variables: e, f
# ---------------------------------------------------------------------------
function _build_voltage_variables!(model, net, av, input, hours, ::RectNLPFormulation)
    n_bus = net.num_buses

    # e = V cos θ,  f = V sin θ
    av.vr = @variable(model, [i=1:n_bus, t=1:hours],
        lower_bound = -net.v_max,
        upper_bound = net.v_max,
        base_name = "vr")

    av.vi_rect = @variable(model, [i=1:n_bus, t=1:hours],
        lower_bound = -net.v_max,
        upper_bound = net.v_max,
        base_name = "vi_rect")

    # Fix slack bus: V = 1.0, θ = 0 → e = 1.0, f = 0.0
    for t in 1:hours
        fix(av.vr[net.slack_bus, t], 1.0; force=true)
        fix(av.vi_rect[net.slack_bus, t], 0.0; force=true)
        for i in _angle_references(net)
            fix(av.vi_rect[i, t], 0.0; force=true)
            set_lower_bound(av.vr[i, t], 0.0)
        end
    end

    # Set flat voltage starting point: e = 1.0, f = 0.0 (V=1, θ=0)
    # Critical for convergence — without this, Ipopt often finds
    # LOCALLY_INFEASIBLE because the default start (0,0) violates
    # the voltage magnitude lower bound.
    for i in 1:n_bus
        for t in 1:hours
            set_start_value(av.vr[i, t], 1.0)
            set_start_value(av.vi_rect[i, t], 0.0)
        end
    end

    # Voltage magnitude bounds: v_min² ≤ e² + f² ≤ v_max²
    for i in 1:n_bus
        i == net.slack_bus && continue
        for t in 1:hours
            @constraint(model,
                av.vr[i,t]^2 + av.vi_rect[i,t]^2 >= net.v_min^2,
                base_name = "vm_lb_$(i)_$(t)")
            @constraint(model,
                av.vr[i,t]^2 + av.vi_rect[i,t]^2 <= net.v_max^2,
                base_name = "vm_ub_$(i)_$(t)")
        end
    end
end

# =============================================================================
# Voltage Linking Constraints (formulation-specific)
# =============================================================================

"""
    add_acopf_voltage_constraints!(model, net, av, hours, formulation)

Add formulation-specific constraints that link voltage variables to power flow.
"""
function add_acopf_voltage_constraints!(model, net, av, hours, ::SOCFormulation)
    # SOC relaxation: wr² + wi² ≤ w_i × w_j (per branch).
    # Use JuMP's canonical RotatedSecondOrderCone set — Clarabel, SCS, Mosek
    # and Gurobi accept it natively (HiGHS does not), and MOI's bridge layer
    # expands it to the equivalent quadratic inequality for Ipopt/NLP.
    # The cone {(t, u, x) : 2·t·u ≥ ‖x‖², t ≥ 0, u ≥ 0} with t=w_i/2,
    # u=w_j, x=[wr, wi] gives exactly 2·(w_i/2)·w_j = w_i·w_j ≥ wr² + wi².
    for (l, br) in enumerate(net.branches)
        i, j = br.from_bus, br.to_bus
        for t in 1:hours
            in_service(net, l, t) || continue
            @constraint(model,
                [0.5 * av.w[i,t], av.w[j,t], av.wr[l,t], av.wi[l,t]]
                    in RotatedSecondOrderCone(),
                base_name = "soc_$(l)_$(t)")
        end
    end
end

function add_acopf_voltage_constraints!(model, net, av, hours, ::QCFormulation)
    # QC = SOC + McCormick envelopes + trigonometric bounds
    n_br = length(net.branches)

    # First add SOC constraints
    add_acopf_voltage_constraints!(model, net, av, hours, SOCFormulation())

    # McCormick envelopes for wr = V_i × V_j × cos(θ_ij)
    # Using bounds: v_min ≤ V_i ≤ v_max, -θ_max ≤ θ_ij ≤ θ_max
    θ_max = net.max_angle_diff_rad
    cos_lb = cos(θ_max)  # cos is even, min at ±θ_max
    cos_ub = 1.0

    for (l, br) in enumerate(net.branches)
        i, j = br.from_bus, br.to_bus
        v_lo = net.v_min
        v_hi = net.v_max

        for t in 1:hours
            in_service(net, l, t) || continue
            # Tighter bounds on wr using cos bounds:
            # wr = V_i × V_j × cos(θ_ij)
            # wr_lb = v_lo² × cos_lb  (both V at min, cos at min)
            # wr_ub = v_hi² × cos_ub  (both V at max, cos at max)
            wr_lb_tight = v_lo * v_lo * cos_lb
            wr_ub_tight = v_hi * v_hi * cos_ub

            @constraint(model, av.wr[l,t] >= wr_lb_tight,
                base_name = "qc_wr_lb_$(l)_$(t)")
            @constraint(model, av.wr[l,t] <= wr_ub_tight,
                base_name = "qc_wr_ub_$(l)_$(t)")

            # McCormick envelopes for wr ≈ √(w_i) × √(w_j) × cos(θ_ij)
            # Convex envelope: wr ≥ v_lo² × cos_lb when both V at lower bound
            # These are implied by the tighter bounds above for SOC

            # Tighter bounds on wi using sin bounds:
            # wi = V_i × V_j × sin(θ_ij)
            # |sin(θ_ij)| ≤ sin(θ_max) for |θ_ij| ≤ θ_max
            sin_max = sin(θ_max)
            wi_bound = v_hi * v_hi * sin_max

            @constraint(model, av.wi[l,t] >= -wi_bound,
                base_name = "qc_wi_lb_$(l)_$(t)")
            @constraint(model, av.wi[l,t] <= wi_bound,
                base_name = "qc_wi_ub_$(l)_$(t)")

            # Convex envelope for cos:
            # wr ≥ (w_i + w_j)/2 × cos_lb  (when V_i = V_j)
            @constraint(model,
                av.wr[l,t] >= 0.5 * (av.w[i,t] + av.w[j,t]) * cos_lb,
                base_name = "qc_cos_env_$(l)_$(t)")

            # Angle difference limits via wi and wr relationship:
            # |tan(θ_ij)| ≤ tan(θ_max)  →  |wi| ≤ tan(θ_max) × wr
            if θ_max < π/2
                tan_max = tan(θ_max)
                @constraint(model,
                    av.wi[l,t] <= tan_max * av.wr[l,t],
                    base_name = "qc_angle_ub_$(l)_$(t)")
                @constraint(model,
                    av.wi[l,t] >= -tan_max * av.wr[l,t],
                    base_name = "qc_angle_lb_$(l)_$(t)")
            end
        end
    end
end

"""
    chordal_cliques(n, pairs) -> Vector{Vector{Int}}

The maximal cliques of a chordal extension of the graph with vertices `1:n`
and edges `pairs`: vertices are eliminated by minimum degree, and each one
forms a clique with the neighbours it has left, which become adjacent to one
another. Vertices without edges have none.
"""
function chordal_cliques(n::Int, pairs)
    adjacent = [Set{Int}() for _ in 1:n]
    for (i, j) in pairs
        push!(adjacent[i], j)
        push!(adjacent[j], i)
    end
    cliques = Vector{Int}[]
    holding = [Int[] for _ in 1:n]      # the cliques found so far with each vertex
    left = Set(i for i in 1:n if !isempty(adjacent[i]))
    while !isempty(left)
        v = argmin(i -> (length(adjacent[i]), i), left)
        delete!(left, v)
        rest = adjacent[v]
        for i in rest
            union!(adjacent[i], rest)
            delete!(adjacent[i], i)
            delete!(adjacent[i], v)
        end
        clique = sort!([v; collect(rest)])
        any(k -> issubset(clique, cliques[k]), holding[v]) && continue
        push!(cliques, clique)
        foreach(i -> push!(holding[i], length(cliques)), clique)
    end
    return cliques
end

"""
    clique_currents(buses, admittance) -> Vector{Vector{Tuple{Int, Float64}}}

The quantities SDP-1 is written in for a clique, each as `(position in buses,
coefficient)` of its voltages: the voltage of the first bus, and then for each
other the current `|y| (V_i - V_j)` toward the bus of the clique its strongest
branch joins it to (`admittance` by pair of buses; 1 for a pair without one).
"""
function clique_currents(buses, admittance)
    y(i, j) = get(admittance, minmax(buses[i], buses[j]), 1.0)
    placed = [1]
    rows = [[(1, 1.0)]]
    while length(placed) < length(buses)
        (s, i, j) = maximum((y(i, j), i, j) for i in eachindex(buses) if !(i in placed)
                            for j in placed)
        push!(rows, [(i, s), (j, -s)])
        push!(placed, i)
    end
    return rows
end

function add_acopf_voltage_constraints!(model, net, av, hours, ::SDPFormulation)
    # W ⪰ 0 on the voltage matrix, clique by clique (SDP-1): the entries that
    # no branch uses only have to exist, and they do when the submatrix of each
    # clique of a chordal extension of the network is positive semidefinite
    # (Grone et al. 1984; Jabr 2012). A single matrix over all the buses has
    # n² of them per step, and a PSD cone whose cost grows with n⁶.
    first_of = _pair_branches(net)
    cliques = chordal_cliques(net.num_buses, keys(first_of))
    admittance = Dict{Tuple{Int, Int}, Float64}()
    for br in net.branches
        pair = minmax(br.from_bus, br.to_bus)
        admittance[pair] = get(admittance, pair, 0.0) + hypot(br.g_ft, br.b_ft)
    end
    # The products of a clique's voltages differ by the square of a voltage
    # drop, 1e-6 beside 1: its matrix is as good as singular everywhere, and
    # Clarabel stopped far from the optimum. T W Tᴴ, the products of one
    # voltage and the currents, is semidefinite when W is, and its entries are
    # of one size (the branch flow model of Gan and Low 2014).
    rows = [clique_currents(buses, admittance) for buses in cliques]
    for t in 1:hours
        added = Dict{Tuple{Int, Int}, NTuple{2, VariableRef}}()
        # Re and Im of W_ij: columns and the sign of Im
        function entry(i, j)
            pair = minmax(i, j)
            l = get(first_of, pair, 0)
            wr, wi = l > 0 ? (av.wr[l, t], av.wi[l, t]) :
                get!(added, pair) do
                    (@variable(model, base_name = "wr_fill[$(pair[1]),$(pair[2]),$t]"),
                     @variable(model, base_name = "wi_fill[$(pair[1]),$(pair[2]),$t]"))
                end
            from = l > 0 ? net.branches[l].from_bus : pair[1]
            return wr, wi, i == from ? 1.0 : -1.0
        end
        for (c, buses) in enumerate(cliques)
            if length(buses) == 2
                # A 2×2 matrix is a second-order cone: |W_ij|² ≤ w_i w_j
                i, j = buses
                l = first_of[(i, j)]
                @constraint(model,
                    [0.5 * av.w[i,t], av.w[j,t], av.wr[l,t], av.wi[l,t]]
                        in RotatedSecondOrderCone(),
                    base_name = "soc_$(l)_$(t)")
                continue
            end
            n = length(buses)
            Re = [AffExpr(0.0) for _ in 1:n, _ in 1:n]
            Im = [AffExpr(0.0) for _ in 1:n, _ in 1:n]
            for p in 1:n, q in 1:n, (i, a) in rows[c][p], (j, b) in rows[c][q]
                if i == j
                    add_to_expression!(Re[p, q], a * b, av.w[buses[i], t])
                else
                    wr, wi, sign = entry(buses[i], buses[j])
                    add_to_expression!(Re[p, q], a * b, wr)
                    p == q || add_to_expression!(Im[p, q], a * b * sign, wi)
                end
            end
            @constraint(model, Symmetric([Re -Im; Im Re]) in PSDCone(),
                        base_name = "psd_$(c)_$(t)")
        end
    end
end

function add_acopf_voltage_constraints!(model, net, av, hours, ::PolarNLPFormulation)
    # Polar NLP: angle difference limits (the only linking constraint;
    # power flow is directly expressed in terms of V, θ in the KCL)
    if net.max_angle_diff_rad < π
        for (l, br) in enumerate(net.branches)
            for t in 1:hours
                in_service(net, l, t) || continue
                @constraint(model,
                    av.va[br.from_bus, t] - av.va[br.to_bus, t] <=
                    net.max_angle_diff_rad,
                    base_name = "angle_ub_$(l)_$(t)")
                @constraint(model,
                    av.va[br.from_bus, t] - av.va[br.to_bus, t] >=
                    -net.max_angle_diff_rad,
                    base_name = "angle_lb_$(l)_$(t)")
            end
        end
    end
end

function add_acopf_voltage_constraints!(model, net, av, hours, ::RectNLPFormulation)
    # Rectangular NLP: angle limits expressed as linear constraints on e, f
    # tan(-θ_max) ≤ f_i/e_i - f_j/e_j ... too complex. Use direct form:
    # |θ_ij| ≤ θ_max  →  |atan2(fi*ej - ei*fj, ei*ej + fi*fj)| ≤ θ_max
    # Linearized: (fi*ej - ei*fj) ≤ tan(θ_max) × (ei*ej + fi*fj)
    if net.max_angle_diff_rad < π
        tan_max = tan(net.max_angle_diff_rad)
        for (l, br) in enumerate(net.branches)
            i, j = br.from_bus, br.to_bus
            for t in 1:hours
                in_service(net, l, t) || continue
                # wi_ij = fi*ej - ei*fj (cross product ~ sin(θ_ij) × Vi × Vj)
                wi_expr = av.vi_rect[i,t] * av.vr[j,t] - av.vr[i,t] * av.vi_rect[j,t]
                # wr_ij = ei*ej + fi*fj (dot product ~ cos(θ_ij) × Vi × Vj)
                wr_expr = av.vr[i,t] * av.vr[j,t] + av.vi_rect[i,t] * av.vi_rect[j,t]

                @constraint(model,
                    wi_expr <= tan_max * wr_expr,
                    base_name = "angle_ub_rect_$(l)_$(t)")
                @constraint(model,
                    wi_expr >= -tan_max * wr_expr,
                    base_name = "angle_lb_rect_$(l)_$(t)")
            end
        end
    end
end

# =============================================================================
# Power Flow Expressions (per formulation)
# =============================================================================

# Helper: build P_from, Q_from, P_to, Q_to expressions for a branch at hour t

# --- W-space (SOC / QC / SDP) — affine expressions in w, wr, wi ---
function _branch_flow_expressions(net::ACOPFNetwork, av::ACOPFVariables,
                                   l::Int, t::Int,
                                   ::Union{SOCFormulation, QCFormulation, SDPFormulation})
    br = net.branches[l]
    i, j = br.from_bus, br.to_bus

    # AffExpr via JuMP operator overloading (Float64 * VariableRef)
    return _w_space_flows(br, av.w[i, t], av.w[j, t], av.wr[l, t], av.wi[l, t])
end

# --- Polar NLP ---
function _branch_flow_expressions(net::ACOPFNetwork, av::ACOPFVariables,
                                   l::Int, t::Int, ::PolarNLPFormulation)
    br = net.branches[l]
    i, j = br.from_bus, br.to_bus

    # Use precomputed admittance coefficients with polar variables
    # P_from = g_ff × V_i² + V_i × V_j × (g_ft × cos(θ_ij) + b_ft × sin(θ_ij))
    # Note: g_ft is negative (-g_s/t), b_ft is negative (-b_s/t)
    Vi, Vj = av.vm[i, t], av.vm[j, t]
    θ_ij = av.va[i, t] - av.va[j, t]

    p_from = br.g_ff * Vi^2 + Vi * Vj * (br.g_ft * cos(θ_ij) + br.b_ft * sin(θ_ij))
    q_from = -br.b_ff * Vi^2 + Vi * Vj * (-br.b_ft * cos(θ_ij) + br.g_ft * sin(θ_ij))
    p_to   = br.g_tt * Vj^2 + Vi * Vj * (br.g_tf * cos(θ_ij) - br.b_tf * sin(θ_ij))
    q_to   = -br.b_tt * Vj^2 + Vi * Vj * (-br.b_tf * cos(θ_ij) - br.g_tf * sin(θ_ij))

    return p_from, q_from, p_to, q_to
end

# --- Rectangular NLP ---
function _branch_flow_expressions(net::ACOPFNetwork, av::ACOPFVariables,
                                   l::Int, t::Int, ::RectNLPFormulation)
    br = net.branches[l]
    i, j = br.from_bus, br.to_bus

    # W-space products in terms of e, f:
    # w_ii = e_i² + f_i²
    # wr_ij = e_i×e_j + f_i×f_j
    # wi_ij = f_i×e_j - e_i×f_j
    ei, fi = av.vr[i, t], av.vi_rect[i, t]
    ej, fj = av.vr[j, t], av.vi_rect[j, t]

    w_ii  = ei^2 + fi^2
    w_jj  = ej^2 + fj^2
    wr_ij = ei * ej + fi * fj
    wi_ij = fi * ej - ei * fj

    p_from = br.g_ff * w_ii  + br.g_ft * wr_ij + br.b_ft * wi_ij
    q_from = -br.b_ff * w_ii - br.b_ft * wr_ij + br.g_ft * wi_ij
    p_to   = br.g_tt * w_jj  + br.g_tf * wr_ij - br.b_tf * wi_ij
    q_to   = -br.b_tt * w_jj - br.b_tf * wr_ij - br.g_tf * wi_ij

    return p_from, q_from, p_to, q_to
end

# =============================================================================
# Power Balance (KCL) — Shared across all formulations
# =============================================================================

"""
    add_acopf_power_balance!(model, net, vars, av, input, formulation;
                             extra_injections_fn=nothing)

Add active and reactive power balance constraints at each bus.
The active KCL mirrors the DC KCL in transmission_dc.jl (same injection terms).
The reactive KCL is new and enforces Q balance with estimated reactive load.
"""
function add_acopf_power_balance!(model::Model, net::ACOPFNetwork,
                                   vars::PowerSystemVariables,
                                   av::ACOPFVariables,
                                   input::PowerSystemInput,
                                   formulation::ACOPFFormulation;
                                   extra_injections_fn = nothing)
    n_bus = net.num_buses
    hours = size(input.demand, 1)
    base_mva = net.base_mva

    # Initialize balance constraint storage
    vars.balance_constraints = Dict{Tuple{Int,Int}, Any}()
    av.q_balance_constraints = Dict{Tuple{Int,Int}, Any}()

    # Reactive load estimation: Q_load = P_load × tan(acos(pf_load))
    pf_load = input.acopf_load_power_factor
    q_factor = tan(acos(clamp(pf_load, 0.1, 1.0)))

    # Reactive power slack variables at each bus (absorbs Q mismatch).
    # In SOC/QC/SDP relaxations, exact Q balance is often infeasible because
    # the relaxed voltage products don't correspond to a physical solution.
    # A small penalty makes the problem feasible while keeping Q close to balanced.
    q_slack_pos = @variable(model, [i=1:n_bus, t=1:hours],
        lower_bound=0, base_name="q_slack_pos")
    q_slack_neg = @variable(model, [i=1:n_bus, t=1:hours],
        lower_bound=0, base_name="q_slack_neg")
    # Penalty: small enough to not distort P dispatch, large enough to discourage abuse
    q_penalty = input.acopf_q_slack_penalty
    for i in 1:n_bus, t in 1:hours
        set_objective_coefficient(model, q_slack_pos[i, t], q_penalty)
        set_objective_coefficient(model, q_slack_neg[i, t], q_penalty)
    end

    shift_net = demand_shift_net(vars)
    exact = formulation isa Union{PolarNLPFormulation, RectNLPFormulation}
    exact && (av.injection = Matrix{AffExpr}(undef, n_bus, hours))

    for t in 1:hours
        for i in 1:n_bus
            # Node index and demand fraction (used by EV and other node-level vars)
            ni = input.network.bus_to_node[i]
            bus_df = input.network.buses[i].demand_fraction

            # ============================================================
            # Active power injection (identical to DC KCL)
            # ============================================================

            # Generator output
            gen_sum = @expression(model,
                sum(vars.gen_output[g, i, t] for g in vars.gens_at_bus[i];
                    init=AffExpr(0.0)))

            # Battery
            bat_discharge = @expression(model,
                sum(vars.bat_discharge[b, i, t] for b in vars.bats_at_bus[i];
                    init=AffExpr(0.0)))
            bat_charge_sum = @expression(model,
                sum(vars.bat_charge[b, i, t] for b in vars.bats_at_bus[i];
                    init=AffExpr(0.0)))

            # EV (node-level variables scaled by demand_fraction)
            ev_v2g_term = vars.ev_v2g !== nothing ? vars.ev_v2g[ni, t] * bus_df : AffExpr(0.0)
            ev_charging_term = vars.ev_charging !== nothing ? vars.ev_charging[ni, t] * bus_df : AffExpr(0.0)

            # Electrolyzer
            electrolyzer_term = vars.electrolyzer_power !== nothing ?
                electrolyzer_load(vars, i, t) : AffExpr(0.0)

            # ACDC converters
            acdc_term = AffExpr(0.0)
            if vars.acdc_rectify !== nothing && vars.acdc_invert !== nothing
                for (c_idx, conv) in enumerate(input.network.acdc_converters)
                    if conv.from_node == i
                        add_to_expression!(acdc_term, -1.0, vars.acdc_rectify[c_idx, t])
                        add_to_expression!(acdc_term, conv.efficiency_invert, vars.acdc_invert[c_idx, t])
                    elseif conv.to_node == i
                        add_to_expression!(acdc_term, conv.efficiency_rectify, vars.acdc_rectify[c_idx, t])
                        add_to_expression!(acdc_term, -1.0, vars.acdc_invert[c_idx, t])
                    end
                end
            end

            # Frequency converters
            freq_term = AffExpr(0.0)
            if vars.freq_flow_a_to_b !== nothing && vars.freq_flow_b_to_a !== nothing
                for (c_idx, conv) in enumerate(input.network.freq_converters)
                    if conv.from_node == i
                        add_to_expression!(freq_term, -1.0, vars.freq_flow_a_to_b[c_idx, t])
                        add_to_expression!(freq_term, conv.efficiency_b_to_a, vars.freq_flow_b_to_a[c_idx, t])
                    elseif conv.to_node == i
                        add_to_expression!(freq_term, conv.efficiency_a_to_b, vars.freq_flow_a_to_b[c_idx, t])
                        add_to_expression!(freq_term, -1.0, vars.freq_flow_b_to_a[c_idx, t])
                    end
                end
            end

            # Bus demand
            bus_demand = input.demand[t, input.network.bus_to_node[i]] *
                         input.network.buses[i].demand_fraction

            # Reservoir pump
            reservoir_pump_term = AffExpr(0.0)
            if vars.reservoir_pump !== nothing
                for g in vars.gens_at_bus[i]
                    gen = input.generators[g]
                    # Reservoir arrays are per bus (expanded by the adapter).
                    if gen.reservoir_capacity[i] > 0 && gen.reservoir_pump_capacity[i] > 0
                        add_to_expression!(reservoir_pump_term, vars.reservoir_pump[g, i, t])
                    end
                end
            end

            # Rooftop solar
            rooftop_gen_term = if hasproperty(input, :rooftop_generation) && input.rooftop_generation !== nothing
                input.rooftop_generation[t, ni] * bus_df
            else
                0.0
            end
            rooftop_curt_term = vars.rooftop_curtailment !== nothing ?
                vars.rooftop_curtailment[ni, t] * bus_df : AffExpr(0.0)

            # Extra injections (master problem)
            extra_term = extra_injections_fn !== nothing ?
                extra_injections_fn(i, t) : AffExpr(0.0)

            # DC lines: what each takes from the bus, its half of the loss included
            dc_term = AffExpr(0.0)
            for (k, d) in enumerate(net.dc_lines)
                i == d.from_bus || i == d.to_bus || continue
                add_to_expression!(dc_term, i == d.from_bus ? -1.0 : 1.0, av.dc_flow[k, t])
                add_to_expression!(dc_term, -0.5, av.dc_loss[k, t])
            end

            # Demand moved into this step by demand shifting (net, may be < 0)
            shift_term = haskey(shift_net, (ni, t)) ? shift_net[(ni, t)] * bus_df : AffExpr(0.0)

            # Net active injection (same as DC KCL).  load_shed is per-bus (B2).
            net_inj_p = @expression(model,
                gen_sum + bat_discharge + ev_v2g_term + vars.load_shed[i, t] +
                rooftop_gen_term + acdc_term + freq_term + extra_term + dc_term -
                bus_demand - shift_term - electrolyzer_term - bat_charge_sum - reservoir_pump_term -
                ev_charging_term - rooftop_curt_term
            )
            exact && (av.injection[i, t] = net_inj_p)

            # ============================================================
            # Active power flow sum (formulation-specific)
            # ============================================================
            # KCL in MW: net_inj_MW = base_mva × Σ P_flow_pu(branches)
            # Both sides in MW keeps coefficient ratios manageable for
            # conic solvers (avoids the tiny inv_base = 0.01 factor that
            # created 260,000:1 ratios with summed admittances).

            p_terms = Any[]
            q_terms = Any[]
            for (l, is_from) in net.bus_branches[i]
                in_service(net, l, t) || continue
                pf, qf, pt, qt = _branch_flow_expressions(net, av, l, t, formulation)
                if is_from
                    push!(p_terms, pf)
                    push!(q_terms, qf)
                else
                    push!(p_terms, pt)
                    push!(q_terms, qt)
                end
            end

            p_flow_sum = isempty(p_terms) ? AffExpr(0.0) : sum(p_terms)
            q_flow_sum = isempty(q_terms) ? AffExpr(0.0) : sum(q_terms)

            # Active power balance: injection_MW = base_mva × flow_pu
            con_p = @constraint(model, net_inj_p == base_mva * p_flow_sum,
                base_name = "kcl_p_$(i)_$(t)")
            vars.balance_constraints[(i, t)] = con_p

            # ============================================================
            # Reactive power balance (new for ACOPF)
            # ============================================================
            # Also in MW(Ar) to keep well-scaled
            q_load_mvar = bus_demand * q_factor

            # Reactive generation (in MVAr, same units as q_gen bounds)
            q_gen_sum = AffExpr(0.0)
            if av.q_gen !== nothing
                for g in vars.gens_at_bus[i]
                    add_to_expression!(q_gen_sum, 1.0, av.q_gen[(g, i, t)])
                end
            end

            # Reactive converter injection (ACDC converters with Q capability)
            q_conv_term = AffExpr(0.0)
            # (Future extension: add Q variables for converters)

            # Reactive power balance: Q_gen - Q_load + Q_slack = base_mva × Q_flow_pu (all MVAr)
            con_q = @constraint(model,
                q_gen_sum + q_conv_term - q_load_mvar +
                q_slack_pos[i, t] - q_slack_neg[i, t] == base_mva * q_flow_sum,
                base_name = "kcl_q_$(i)_$(t)")
            av.q_balance_constraints[(i, t)] = con_q

            # (Rooftop curtailment limit is now per-node, added below)
        end

        # ── Per-node constraints (outside bus loop) ──
        n_node = input.network.num_nodes
        for ni in 1:n_node
            if vars.rooftop_curtailment !== nothing && hasproperty(input, :rooftop_generation) && input.rooftop_generation !== nothing
                @constraint(model,
                    vars.rooftop_curtailment[ni, t] <= input.rooftop_generation[t, ni],
                    base_name = "rooftop_curt_ub_n$(ni)_$(t)")
            end

        end

        # load_shed cap: unserved demand can never exceed the demand actually
        # sitting on this bus.
        #
        # load_shed enters the KCL above on the SUPPLY side, so any bound
        # looser than the bus's own demand lets the solver use it as a virtual
        # generator: shed more than the bus consumes and export the surplus
        # over the network, inflating the shed metric and displacing real
        # dispatch. The previous per-node ``<= 2.0 * node_demand`` permitted
        # exactly that, up to one extra times the node's demand; the DC path
        # (transmission_dc.jl) had no bound at all — Japan: 1 504 MW "shed" at
        # a 33 MW bus, and 66 % of the reported load shedding was artefact.
        # Bounding each bus by its own demand is the definition of unserved
        # demand, is tighter than the per-node sum it replaces, and subsumes
        # the zero-demand case (connection buses get the bound at 0).
        n_bus_ac = input.network.num_buses
        for b in 1:n_bus_ac
            ni = input.network.bus_to_node[b]
            bus_role = input.network.buses[b].role
            is_load_bus = bus_role == "load" || bus_role == "mixed"
            bus_df = is_load_bus ? input.network.buses[b].demand_fraction : 0.0
            bus_demand_t = input.demand[t, ni] * bus_df
            @constraint(model,
                vars.load_shed[b, t] <= max(bus_demand_t, 0.0),
                base_name = "max_load_shed_acopf_b$(b)_t$(t)")
        end
    end
end

# =============================================================================
# Apparent Power Line Limits
# =============================================================================

"""
    add_acopf_line_limits!(model, net, av, vars, input, formulation)

Apparent power (MVA) limits of the branches, |S_from| ≤ S_max and
|S_to| ≤ S_max, scaled by scheduled outages.

- Polar, Rectangular: the quadratic rows P² + Q² ≤ S_max² (Ipopt does not
  take cones over nonlinear expressions).
- SOC, QC, SDP: second-order cones, added only where the solution passes
  the limit (`optimize_thermal_limits!`).
"""
function add_acopf_line_limits!(model::Model, net::ACOPFNetwork,
                                 av::ACOPFVariables,
                                 vars::PowerSystemVariables,
                                 input::PowerSystemInput,
                                 formulation::Union{PolarNLPFormulation, RectNLPFormulation})
    for l in eachindex(net.branches), t in axes(net.limit_pu, 2)
        cap_pu = net.limit_pu[l, t]
        0 < cap_pu < Inf || continue
        p_from, q_from, p_to, q_to = _branch_flow_expressions(net, av, l, t, formulation)
        @constraint(model, p_from^2 + q_from^2 <= cap_pu^2,
                    base_name = "sline_from_$(l)_$(t)")
        @constraint(model, p_to^2 + q_to^2 <= cap_pu^2,
                    base_name = "sline_to_$(l)_$(t)")
    end
end

function add_acopf_line_limits!(model::Model, net::ACOPFNetwork,
                                 av::ACOPFVariables,
                                 vars::PowerSystemVariables,
                                 input::PowerSystemInput,
                                 formulation::Union{SOCFormulation, QCFormulation, SDPFormulation})
    register_thermal_limits!(model, ThermalLimits(net, av.w, av.wr, av.wi,
                                                  Set{Tuple{Int, Int}}()))
end

"""
    ThermalLimits

The branch limits of a relaxation (`model.ext[:thermal_limits]`): the network
with each limit, the columns the flows are computed from, and the
(branch, step) pairs whose cones the model already holds.
"""
struct ThermalLimits
    net::ACOPFNetwork
    w::Matrix{VariableRef}
    wr::Matrix{VariableRef}
    wi::Matrix{VariableRef}
    active::Set{Tuple{Int, Int}}
end

function register_thermal_limits!(model, limits::ThermalLimits)
    model.ext[:thermal_limits] = limits
    set_optimize_hook(model, optimize_thermal_limits!)
    return limits
end

# The limits of a copy of `model`, over the copy's columns: the copy checks
# them for its own solution
function copy_thermal_limits!(new_model, model, reference_map)
    limits = get(model.ext, :thermal_limits, nothing)
    limits === nothing && return
    here(M) = VariableRef[reference_map[x] for x in M]
    register_thermal_limits!(new_model, ThermalLimits(
        limits.net, here(limits.w), here(limits.wr), here(limits.wi), copy(limits.active)))
    return
end

# P and Q at both ends (p.u.) of branch `br`, from W-space columns or values
function _w_space_flows(br::ACOPFBranch, w_i, w_j, wr, wi)
    return (br.g_ff * w_i + br.g_ft * wr + br.b_ft * wi,
            -br.b_ff * w_i - br.b_ft * wr + br.g_ft * wi,
            br.g_tt * w_j + br.g_tf * wr - br.b_tf * wi,
            -br.b_tt * w_j - br.b_tf * wr - br.g_tf * wi)
end

# How far a flow may pass its limit (p.u., and relative to the limit)
const THERMAL_LIMIT_TOL_PU = 1e-6
const THERMAL_LIMIT_RTOL = 1e-6

# The (branch, step) pairs of the solved model whose flow passes a limit the
# model does not hold yet
function violated_thermal_limits(limits::ThermalLimits)
    net = limits.net
    w, wr, wi = value.(limits.w), value.(limits.wr), value.(limits.wi)
    over = Tuple{Int, Int}[]
    for (l, br) in enumerate(net.branches), t in axes(net.limit_pu, 2)
        cap = net.limit_pu[l, t]
        (0 < cap < Inf && !((l, t) in limits.active)) || continue
        pf, qf, pt, qt = _w_space_flows(br, w[br.from_bus, t], w[br.to_bus, t],
                                        wr[l, t], wi[l, t])
        max(hypot(pf, qf), hypot(pt, qt)) > cap * (1 + THERMAL_LIMIT_RTOL) + THERMAL_LIMIT_TOL_PU &&
            push!(over, (l, t))
    end
    return over
end

"""
    optimize_thermal_limits!(model; kwargs...)

The optimize hook of the relaxations (SOC, QC, SDP): solve without the branch
limits, add the cones of those the solution passes, and solve again until it
passes none, as PowerModels' `solve_opf_branch_power_cuts!`. The result is the
optimum of the model with every limit: one left out holds at the solution.
Limits added in one solve stay for the next.

Most limits of a real network never bind (none in the windows of Cuba
tried), and tens of thousands of slack cones made Gurobi's barrier break
down in its first iterations in one window out of five, whatever the scale of
the model.

Under `optimize_dispatch!` each solve that ends `retry_worthy` is solved once
more with the solver's retry parameters.
"""
function optimize_thermal_limits!(model; kwargs...)
    sync_highs_threads!(model)
    limits = get(model.ext, :thermal_limits, nothing)
    retry = get(model.ext, :solve_retry, nothing)
    resolve!() = optimize!(model; ignore_optimize_hook = true, kwargs...)
    rounds = 0
    while true
        solve_retrying!(resolve!, model, retry)
        (limits isa ThermalLimits && has_values(model)) || break
        over = violated_thermal_limits(limits)     # read before the model changes
        isempty(over) && break
        rounds += 1
        net = limits.net
        for (l, t) in over
            br, cap = net.branches[l], net.limit_pu[l, t]
            pf, qf, pt, qt = _w_space_flows(br, limits.w[br.from_bus, t], limits.w[br.to_bus, t],
                                            limits.wr[l, t], limits.wi[l, t])
            @constraint(model, [cap, pf, qf] in SecondOrderCone(),
                        base_name = "sline_from_$(l)_$(t)")
            @constraint(model, [cap, pt, qt] in SecondOrderCone(),
                        base_name = "sline_to_$(l)_$(t)")
            push!(limits.active, (l, t))
        end
        @debug "Branch limits: round $(rounds), $(length(over)) passed, " *
               "$(length(limits.active)) in the model"
    end
    return
end

# =============================================================================
# Start of the Exact Formulations
# =============================================================================

"""
    ACOPFStart

What `optimize_from_dc!` needs of an exact formulation
(`model.ext[:acopf_start]`).
"""
struct ACOPFStart
    net::ACOPFNetwork
    av::ACOPFVariables
    threads::Int
    time_limit::Float64
end

"""
    optimize_from_dc!(model; kwargs...)

The optimize hook of the exact formulations (polar, rectangular): solve the DC
dispatch of the same model with HiGHS, and start the nonlinear solver from it.

Ipopt starts from the values it is given, 0 where there are none. A tank or a
reservoir that opens the window with 60,000 units and starts at 0 leaves that
error in its first balance, and Ipopt took most of its iterations to close
it, with steps of 1e-6: 1,219 of them (1,794 s) in a 48 h window of Cuba,
against 53 (83 s) from the DC dispatch, with the same optimum.
"""
function optimize_from_dc!(model; kwargs...)
    start = get(model.ext, :acopf_start, nothing)
    if start isa ACOPFStart
        single_rows_to_bounds!(model)
        start_from_dc!(model, start)
    end
    return optimize!(model; ignore_optimize_hook = true, kwargs...)
end

"""
    single_rows_to_bounds!(model) -> Int

Turn each linear row with one variable (`x ≤ 0` at night, `x == initial`)
into a bound of the variable, and return how many. An LP solver's presolve
does it; Ipopt has none, and a pair of rows without room between them leaves
its interior empty, while a variable whose bounds coincide is a constant to
it. Rows read back by name or for their dual (`kcl_*`, N-1) stay, and so does
a row that contradicts a bound: the solver reports it.
"""
function single_rows_to_bounds!(model)
    moved = 0
    for S in (MOI.EqualTo{Float64}, MOI.LessThan{Float64}, MOI.GreaterThan{Float64})
        done = ConstraintRef[]
        for c in all_constraints(model, AffExpr, S)
            o = constraint_object(c)
            length(o.func.terms) == 1 || continue
            (x, a) = first(o.func.terms)
            a == 0 && continue
            n = name(c)
            (startswith(n, "kcl_") || occursin("n1_", n)) && continue
            b = (MOI.constant(o.set) - o.func.constant) / a
            lo = is_fixed(x) ? fix_value(x) : has_lower_bound(x) ? lower_bound(x) : -Inf
            hi = is_fixed(x) ? fix_value(x) : has_upper_bound(x) ? upper_bound(x) : Inf
            from_above = S == MOI.LessThan{Float64} ? a > 0 : a < 0
            new_lo = S == MOI.EqualTo{Float64} || !from_above ? max(lo, b) : lo
            new_hi = S == MOI.EqualTo{Float64} || from_above ? min(hi, b) : hi
            new_lo <= new_hi || continue
            if !is_fixed(x)
                if new_hi - new_lo <= 1e-9
                    fix(x, new_hi; force = true)
                else
                    new_lo > lo && set_lower_bound(x, new_lo)
                    new_hi < hi && set_upper_bound(x, new_hi)
                end
            end
            push!(done, c)
        end
        isempty(done) || JuMP.delete(model, [done...])
        moved += length(done)
    end
    return moved
end

"""
    start_from_dc!(model, start::ACOPFStart) -> Bool

Give every variable of `model` its value in the DC dispatch, and the voltages
1 p.u. with the DC angles. The DC dispatch is the model's own linear part
(units, storage, fuel, user constraints, objective) with the AC flow replaced
by lossless DC flows on the same branches. `false` (with a warning, and the
start left flat) when it does not solve.
"""
function start_from_dc!(model, start::ACOPFStart)
    net, av = start.net, start.av
    solved = dc_start_dispatch(model, start)
    if solved === nothing
        @warn "AC-OPF: the DC dispatch to start from did not solve; starting from " *
              "V = 1 p.u. and everything else at 0"
        return false
    end
    values, angles = solved
    for (x, v) in values
        set_start_value(x, v)
    end
    for i in 1:net.num_buses, t in axes(angles, 2)
        if av.vm !== nothing
            is_fixed(av.vm[i, t]) || set_start_value(av.vm[i, t], 1.0)
            is_fixed(av.va[i, t]) || set_start_value(av.va[i, t], angles[i, t])
        else
            is_fixed(av.vr[i, t]) || set_start_value(av.vr[i, t], cos(angles[i, t]))
            is_fixed(av.vi_rect[i, t]) || set_start_value(av.vi_rect[i, t], sin(angles[i, t]))
        end
    end
    return true
end

_is_linear(c::ConstraintRef) = _is_linear(typeof(c.index))
_is_linear(::Type{<:MOI.ConstraintIndex{F}}) where {F} =
    F in (MOI.VariableIndex, MOI.ScalarAffineFunction{Float64})

# (value of each variable, angles [bus, step]) of the DC dispatch, or `nothing`
function dc_start_dispatch(model, start::ACOPFStart)
    net, av = start.net, start.av
    hours = size(net.limit_pu, 2)
    # copy_model warns about every entry of `ext` it cannot copy
    saved = copy(model.ext)
    empty!(model.ext)
    lp, refs = try
        copy_model(model; filter_constraints = _is_linear)
    finally
        merge!(model.ext, saved)
    end
    set_optimizer(lp, create_optimizer(solver_name = "highs", threads = start.threads,
                                       time_limit = start.time_limit, verbose = false);
                  add_bridges = false)
    set_optimize_hook(lp, optimize_synced!)

    lines = [(br.from_bus, br.to_bus) for br in net.branches]
    # Series reactance back from the mutual admittance, -y/tap
    x_pu = [imag(-1 / (complex(br.g_ft, br.b_ft) * br.tap)) for br in net.branches]
    n_br = length(lines)
    flow = @variable(lp, [l = 1:n_br, t = 1:hours], base_name = "dc_flow")
    patterns = BitVector[]
    cycles = Vector{Vector{Tuple{Int, Int}}}[]
    step_pattern = zeros(Int, hours)
    for t in 1:hours
        on = BitVector(in_service(net, l, t) for l in 1:n_br)
        k = findfirst(==(on), patterns)
        if k === nothing
            push!(patterns, on)
            push!(cycles, kvl_cycle_basis(net.num_buses, lines, on))
            k = length(patterns)
        end
        step_pattern[t] = k
        for l in 1:n_br
            cap = net.limit_pu[l, t] * net.base_mva
            cap == 0 && (fix(flow[l, t], 0.0); continue)
            isfinite(cap) && (set_lower_bound(flow[l, t], -cap); set_upper_bound(flow[l, t], cap))
        end
        for i in 1:net.num_buses
            out = AffExpr(0.0)
            for (l, is_from) in net.bus_branches[i]
                add_to_expression!(out, is_from ? 1.0 : -1.0, flow[l, t])
            end
            inj = av.injection[i, t]
            here = AffExpr(inj.constant)
            for (x, a) in inj.terms
                add_to_expression!(here, a, refs[x])
            end
            @constraint(lp, here == out, base_name = "dc_balance_$(i)_$(t)")
        end
        for (c, cycle) in enumerate(cycles[k])
            @constraint(lp, sum(s * x_pu[l] * flow[l, t] for (l, s) in cycle) == 0,
                        base_name = "dc_kvl_$(c)_$(t)")
        end
    end
    optimize!(lp)
    termination_status(lp) == MOI.OPTIMAL && has_values(lp) || return nothing

    values = [(x, value(refs[x])) for x in all_variables(model)]
    flows = [Float64[value(flow[l, t]) for t in 1:hours] for l in 1:n_br]
    angles = dc_voltage_angles(
        DCAngleNetwork(lines, net.base_mva ./ x_pu, net.slack_bus, patterns, step_pattern),
        flows, net.num_buses)
    return values, angles
end

# =============================================================================
# Main Entry Point
# =============================================================================

"""
    setup_acopf!(model, vars, input; extra_injections_fn=nothing) → ACOPFVariables

Main entry point: sets up all ACOPF constraints for the selected formulation.
Called from create_power_system() in power_system.jl when power_flow_mode
starts with "acopf_".

Returns ACOPFVariables for result extraction.
"""
function setup_acopf!(model::Model, vars::PowerSystemVariables,
                       input::PowerSystemInput;
                       extra_injections_fn = nothing)
    formulation = parse_acopf_formulation(input.power_flow_mode)
    hours = size(input.demand, 1)

    # Validate solver compatibility
    _validate_solver_for_formulation(model, formulation)

    # Build network data
    net = ACOPFNetwork(input.network, input)

    # Create formulation-specific variables
    av = build_acopf_variables!(model, net, vars, input, formulation)

    # Add converter variables/constraints (shared with DC path)
    add_converter_constraints!(model, vars, input)

    # Add voltage linking constraints
    add_acopf_voltage_constraints!(model, net, av, hours, formulation)

    # Add power balance (KCL) — active + reactive
    add_acopf_power_balance!(model, net, vars, av, input, formulation;
                              extra_injections_fn=extra_injections_fn)

    # Add apparent power line limits
    add_acopf_line_limits!(model, net, av, vars, input, formulation)

    # Limits on the active power of a group of branches
    if !isempty(input.network.interfaces)
        flow = acopf_branch_flows(net, av, formulation)
        add_interface_constraints!(model, input.network, (ℓ, t) -> flow[ℓ][t], hours)
    end

    if formulation isa Union{PolarNLPFormulation, RectNLPFormulation}
        model.ext[:acopf_start] = ACOPFStart(net, av, input.threads, input.time_limit)
        set_optimize_hook(model, optimize_from_dc!)
    end

    return av
end

# =============================================================================
# Solver Validation
# =============================================================================

function _validate_solver_for_formulation(model, ::Union{SOCFormulation, QCFormulation})
    # SOC/QC require SOCP support — Clarabel, SCS, Gurobi, CPLEX, Xpress, Mosek
    # (not HiGHS: it rejects second-order cone constraints)
    # No easy way to check at model creation time; solver will error if unsupported
end

function _validate_solver_for_formulation(model, ::SDPFormulation)
    @info "SDP formulation requires a solver with semidefinite cones (Clarabel, SCS). " *
          "Set solver_name accordingly."
end

function _validate_solver_for_formulation(model, ::Union{PolarNLPFormulation, RectNLPFormulation})
    @info "NLP formulation requires a nonlinear solver (Ipopt). " *
          "Set solver_name='ipopt' in the configuration."
end

# =============================================================================
# Solution Extraction Helpers
# =============================================================================

"""
    extract_acopf_voltages(av::ACOPFVariables, n_bus, hours) → (vm, va)

Extract voltage magnitude and angle from the solved ACOPF model.
Returns matrices [bus × hour]. `va` is `nothing` in the W-space relaxations
(SOC, QC, SDP), which do not determine the angles: the products they hold
need not come from one set of bus voltages in a meshed network.
"""
function extract_acopf_voltages(av::ACOPFVariables, n_bus::Int, hours::Int)
    vm_result = ones(n_bus, hours)
    va_result = zeros(n_bus, hours)

    if av.vm !== nothing
        # Polar formulation
        for i in 1:n_bus, t in 1:hours
            vm_result[i, t] = value(av.vm[i, t])
            va_result[i, t] = value(av.va[i, t])
        end
    elseif av.vr !== nothing
        # Rectangular formulation
        for i in 1:n_bus, t in 1:hours
            e = value(av.vr[i, t])
            f = value(av.vi_rect[i, t])
            vm_result[i, t] = sqrt(e^2 + f^2)
            va_result[i, t] = atan(f, e)
        end
    elseif av.w !== nothing
        # W-space formulation (SOC/QC/SDP)
        for i in 1:n_bus, t in 1:hours
            w_val = value(av.w[i, t])
            vm_result[i, t] = sqrt(max(w_val, 0.0))
        end
        va_result = nothing
    end

    return vm_result, va_result
end

"""
    acopf_branch_flows(net, av, formulation) -> Vector{Vector}

Active flow (MW) of every branch of the model, one expression per step, in
the order and the direction of `extract_acopf_flows`; 0 out of service.
"""
function acopf_branch_flows(net::ACOPFNetwork, av::ACOPFVariables, formulation)
    hours = size(net.limit_pu, 2)
    flow = [Vector{Any}(fill(0.0, hours)) for _ in net.ends]
    for (l, br) in enumerate(net.branches)
        ℓ = net.listed[l]
        ℓ == 0 && continue                       # both ends at the same bus
        for t in 1:hours
            in_service(net, l, t) || continue
            p_from, _, p_to, _ = _branch_flow_expressions(net, av, l, t, formulation)
            flow[ℓ][t] = (br.from_bus < br.to_bus ? 0.5 : -0.5) * net.base_mva * (p_from - p_to)
        end
    end
    for (k, d) in enumerate(net.dc_lines)
        flow[d.listed] = (d.from_bus < d.to_bus ? 1.0 : -1.0) .* av.dc_flow[k, :]
    end
    return flow
end

"""
    extract_acopf_flows(av::ACOPFVariables) → (lines, flow, loss)

Active flow and loss (MW) of every branch of the solved ACOPF model, each a
vector per branch with one value per step, in the DC formulation's order and
direction: lines, then transformers, from the lower bus of `lines[ℓ]` to the
higher. The flow is the one in the middle of the branch, `(P_from - P_to)/2`:
with half of the loss `P_from + P_to` at each end, as the DC loss model has
it, it gives the power that leaves each bus.
"""
function extract_acopf_flows(av::ACOPFVariables)
    net = av.net
    hours = size(net.limit_pu, 2)
    flow = [zeros(hours) for _ in net.ends]
    loss = [zeros(hours) for _ in net.ends]
    # Voltage products V_i V_j* at the solution, whatever the variables are
    V = av.vm !== nothing ? value.(av.vm) .* cis.(value.(av.va)) :
        av.vr !== nothing ? complex.(value.(av.vr), value.(av.vi_rect)) : nothing
    w, wr, wi = V === nothing ? (value.(av.w), value.(av.wr), value.(av.wi)) :
                (abs2.(V), nothing, nothing)
    for (l, br) in enumerate(net.branches)
        ℓ = net.listed[l]
        ℓ == 0 && continue                       # both ends at the same bus
        i, j = br.from_bus, br.to_bus
        for t in 1:hours
            in_service(net, l, t) || continue
            w_ij = V === nothing ? complex(wr[l, t], wi[l, t]) : V[i, t] * conj(V[j, t])
            p_from, _, p_to, _ = _w_space_flows(br, w[i, t], w[j, t], real(w_ij), imag(w_ij))
            flow[ℓ][t] = (i < j ? 1 : -1) * 0.5 * (p_from - p_to) * net.base_mva
            loss[ℓ][t] = (p_from + p_to) * net.base_mva
        end
    end
    for (k, d) in enumerate(net.dc_lines)
        flow[d.listed] = (d.from_bus < d.to_bus ? 1 : -1) .* value.(av.dc_flow[k, :])
        loss[d.listed] = value.(av.dc_loss[k, :])
    end
    return net.ends, flow, loss
end

"""
    extract_acopf_reactive_gen(av::ACOPFVariables, n_gen, n_bus, hours) → Array{Float64,3}

Extract reactive generation Q_gen[gen, bus, hour] from solved model.
"""
function extract_acopf_reactive_gen(av::ACOPFVariables,
                                     n_gen::Int, n_bus::Int, hours::Int)
    result = zeros(n_gen, n_bus, hours)
    if av.q_gen !== nothing
        # av.q_gen is a JuMP DenseAxisArray declared as
        #   @variable(model, [idx in q_gen_pairs], ...)
        # where each q_gen_pairs[k] is a Tuple{Int,Int,Int} = (gen, bus, hour).
        # So the single-axis key carries the tuple in key.I[1].
        for key in keys(av.q_gen)
            g, i, t = key.I[1]
            result[g, i, t] = value(av.q_gen[key])
        end
    end
    return result
end
