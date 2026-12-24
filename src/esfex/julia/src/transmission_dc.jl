"""
transmission_dc.jl - DC Power Flow using Kirchhoff Formulation

Implements DC power flow constraints based on PyPSA methodology:
- KCL (Kirchhoff's Current Law): bus-level power balance
- KVL (Kirchhoff's Voltage Law): loop flow constraints
- Sparse cycle-based formulation for efficiency
- Per-line impedance data with parallel line support
- Transformer branches with series reactance

Buses are the electrical abstraction; nodes are geographic. Each bus maps to
a parent node via bus_to_node, and carries a demand_fraction of that node's demand.

Reference: "Linear Optimal Power Flow Using Cycle Flows" (Hörsch et al., 2018)
"""

"""
DC Power Flow transmission model using Kirchhoff formulation.

Fields indexed per physical line (supports parallel lines between same bus pair).
Buses are the electrical indexing unit; nodes are geographic.
"""
struct TransmissionDC
    num_buses::Int
    lines::Vector{Tuple{Int, Int}}      # (from_bus, to_bus) per physical line, 1-indexed
    line_reactances::Vector{Float64}    # Per physical line (indexed by position)
    line_capacities::Vector{Float64}    # Per physical line capacity (MW)
    incidence_matrix::Matrix{Float64}   # buses × lines
    max_angle_diff_rad::Float64
    slack_bus::Int
    line_losses::Vector{Float64}        # Per-line series resistance R_pu (loss coefficient)
    pwl_losses::Union{PWLLossSegments, Nothing}  # Loss segments, see with_loss_model (nothing = lossless)
    line_ids::Vector{String}            # line_id per entry in `lines` ("" = transformer/adjacency); id-addresses outage masks
    controlled::Vector{Bool}            # a DC line (`is_dc_line`): its flow is outside Kirchhoff's voltage law
end

"""
    has_dc_network(network) -> Bool

Whether the models join the buses of `network` by its DC network
(`TransmissionDC`): every network of more than one bus, as in the dispatch
(`create_power_system`). Its branches are the lines of the line data, or
the links of the adjacency matrix when there is none, and the
transformers.

The master and Benders' subproblems built it only with line data, so a
network joined by transformers alone was islands in the plan and a DC
network in the dispatch.
"""
has_dc_network(network::NetworkConfig) = network.num_buses > 1

"""
    TransmissionDC(network::NetworkConfig) -> TransmissionDC

Construct TransmissionDC from network configuration.
Its lines are `network_lines(network)`: the line data, or the links of the
adjacency matrix without any.
Transformer branches are appended as additional lines.
All indexing is per bus (electrical), not per node (geographic).
"""
function TransmissionDC(network::NetworkConfig)
    line_data = network_lines(network)
    raw_lines, raw_capacities, raw_reactances = build_from_line_data(line_data)

    # Track which raw transmission lines are valid (non-self-loop)
    lines = Tuple{Int, Int}[]
    capacities = Float64[]
    reactances = Float64[]
    transmission_src_indices = Int[]  # index into line_data

    for (idx, (i, j)) in enumerate(raw_lines)
        if i == j
            continue
        end
        push!(lines, (i, j))
        push!(capacities, raw_capacities[idx])
        push!(reactances, raw_reactances[idx])
        push!(transmission_src_indices, idx)
    end

    n_transmission = length(lines)

    # Append transformer branches (from_node/to_node are bus indices)
    # Skip self-loop transformers (both ends at the same bus)
    trafo_indices = Int[]
    for (ti, trafo) in enumerate(network.transformers)
        i, j = trafo.from_node, trafo.to_node
        if i == j
            continue
        end
        edge = i < j ? (i, j) : (j, i)
        push!(lines, edge)
        push!(reactances, trafo.reactance_pu)
        push!(capacities, trafo.rated_power_mva)
        push!(trafo_indices, ti)
    end

    K = build_incidence_matrix(network.num_buses, lines)

    # Compute per-line loss factors
    losses = Float64[]
    for (idx, (i, j)) in enumerate(lines)
        if idx <= n_transmission
            # Whole-line R, like the reactance in build_from_line_data
            push!(losses, line_data[transmission_src_indices[idx]].resistance_pu)
        else
            # Transformer branch: use actual series resistance (not losses_fraction)
            # resistance_pu is the proper R for conductance g = R/(R²+X²)
            trafo_idx = trafo_indices[idx - n_transmission]
            push!(losses, network.transformers[trafo_idx].resistance_pu)
        end
    end

    # line_id per entry in `lines`, aligned to the same (filtered) order, so
    # deterministic-outage masks can be looked up by id (filtering-safe).
    # Transformer branches and adjacency-derived lines carry no line_id ("").
    line_ids = String[]
    for idx in 1:length(lines)
        if idx <= n_transmission
            push!(line_ids, line_data[transmission_src_indices[idx]].line_id)
        else
            # Transformer branch: use the transformer name so its outage mask
            # (keyed under "transformer") can be looked up on this same flow.
            ti = trafo_indices[idx - n_transmission]
            push!(line_ids, network.transformers[ti].name)
        end
    end

    return TransmissionDC(
        network.num_buses,
        lines,
        reactances,
        capacities,
        K,
        network.max_angle_diff_rad,
        network.slack_bus,
        losses,
        nothing,  # pwl_losses: attached by with_loss_model() after construction
        line_ids,
        [ℓ <= n_transmission && is_dc_line(line_data[transmission_src_indices[ℓ]])
         for ℓ in eachindex(lines)]
    )
end

"""
    with_loss_model(transmission::TransmissionDC, segments::Int, s_base::Float64;
                    tolerance_mw = 0.0) -> TransmissionDC

Attach the configured loss model (`pwl_loss_segments` / `transmission_loss_segments`):
`segments > 0` → PWL quadratic losses (`compute_pwl_loss_segments`): `segments`
equal segments, or, with `tolerance_mw > 0` (`pwl_loss_tolerance_mw`), segments
placed by that error tolerance, at most `segments` of them; `segments < 0` →
linear losses (`linear_loss_segments`), `0` → lossless.
"""
function with_loss_model(t::TransmissionDC, segments::Int, s_base::Float64;
                         tolerance_mw::Float64 = 0.0)
    pwl = segments > 0 ? compute_pwl_loss_segments(t, segments, s_base;
                                                   tolerance_mw = tolerance_mw) :
          segments < 0 ? linear_loss_segments(t) : nothing
    losses = segments == 0 ? zeros(length(t.lines)) : t.line_losses
    return TransmissionDC(t.num_buses, t.lines, t.line_reactances, t.line_capacities,
        t.incidence_matrix, t.max_angle_diff_rad, t.slack_bus, losses, pwl, t.line_ids,
        t.controlled)
end

"""
    linear_loss_segments(transmission::TransmissionDC) -> PWLLossSegments

Linear loss model as a single segment of slope `λ_l = R_pu`: a constant fraction
`λ_l` of the flow is lost whichever way it runs, split between both ends like the
PWL losses. (It used to scale the flow at the lower-index end by `1 - λ_l`, which
created energy whenever the flow ran from that end.)
"""
function linear_loss_segments(transmission::TransmissionDC)
    n_lines = length(transmission.lines)
    λ = [l <= length(transmission.line_losses) ? clamp(transmission.line_losses[l], 0.0, 1.0) : 0.0
         for l in 1:n_lines]
    widths = [[max(transmission.line_capacities[l], 0.0)] for l in 1:n_lines]
    return PWLLossSegments(1, widths, [[λ[l]] for l in 1:n_lines], λ)
end

# Relative error of the loss segments placed by tolerance, as in PyPSA's
# `define_secant_loss_constraints` (its default `rtol`)
const PWL_LOSS_RTOL = 0.1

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
tolerance).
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
    push!(bp, f_max)
    return bp
end

"""
    compute_pwl_loss_segments(transmission::TransmissionDC, num_segments::Int, s_base::Float64;
                              tolerance_mw = 0.0) -> PWLLossSegments

Pre-compute piecewise linear loss segments for all transmission lines.

Approximates quadratic losses `P_loss(f) = g_l × f²_pu × S_base` by secants:
linear segments with increasing marginal slopes, exact at their breakpoints
and above the curve between them. Since power flow `pf` is in MW, we convert
to per-unit: `f_pu = pf / S_base`, giving `P_loss = r × pf²` with
`r = g_l / S_base` (1/MW). Convexity ensures the LP solver fills lower-cost
segments first without binary variables.

For each line `l` with loss coefficient `g_l` (its R in p.u.) and capacity
`f_max` (MW), the segment from breakpoint `a` to `b` has slope `r (a + b)`:
- `tolerance_mw > 0` (`pwl_loss_tolerance_mw`: the dispatch, the master and
  Benders): breakpoints by error tolerance (`loss_breakpoints`), at most
  `num_segments` of them, so many on a heavily rated line and one on a short
  or lightly rated one. Most island lines run below a third of their rating,
  where equal segments lose in proportion to the flow, not to its square
  (+38 % to +126 % with 3 segments on the Caribbean systems' 48-hour
  dispatches, +80 % to +1,000 % with 2 in their masters; +6 % to +36 % at
  0.01 MW, the larger figures on lines that carry almost nothing).
- `tolerance_mw = 0`: `num_segments` equal segments, breakpoints
  `f_k = k × f_max / N`, slopes `g_l × (2k - 1) × Δf / S_base`.

Lines with zero resistance or zero capacity get zero slopes (lossless).
`num_segments` of the result is the most segments of a line.
"""
function compute_pwl_loss_segments(transmission::TransmissionDC, num_segments::Int, s_base::Float64=100.0;
                                   tolerance_mw::Float64 = 0.0)
    if s_base <= 0
        s_base = 100.0
    end
    n_lines = length(transmission.lines)
    widths = Vector{Vector{Float64}}(undef, n_lines)
    slopes = Vector{Vector{Float64}}(undef, n_lines)
    conductances = zeros(n_lines)

    # Defensive clamp on the loss coefficient.  The DC loss coefficient is
    # R_pu (per-unit series resistance); a physical branch has R_pu well
    # under 1.0 p.u.  MAX_G guards against pathological R_pu from bad
    # configs so PWL slopes stay within a solver-friendly range.
    MAX_G = 50.0

    for l in 1:n_lines
        R_l = l <= length(transmission.line_losses) ? transmission.line_losses[l] : 0.0
        f_max = transmission.line_capacities[l]

        if R_l <= 0 || f_max <= 0
            # Lossless line: zero slopes
            conductances[l] = 0.0
            n = tolerance_mw > 0 ? 1 : num_segments
            widths[l] = fill(f_max > 0 ? f_max / n : 1.0, n)
            slopes[l] = zeros(n)
            continue
        end

        # DC power-flow series loss: P_loss_pu ≈ R_pu · P_flow_pu², so the
        # loss coefficient is the per-unit SERIES RESISTANCE R_pu — NOT the
        # admittance conductance G = R/(R²+X²).  Using G overstated losses
        # by ≈1/X² (~400× for a typical 0.05 p.u. branch): the PWL slope
        # g_l·(2k-1)·Δf/S_base reached ~13 MW-loss per MW-flow, making
        # power routing infeasible and forcing ~100% load shed.
        # MAX_G is kept as a defensive clamp against pathological R_pu from
        # bad configs (a physical branch has R_pu well under 1.0 p.u.).
        g_l = min(R_l, MAX_G)
        conductances[l] = g_l

        if tolerance_mw > 0
            r = g_l / s_base
            bp = loss_breakpoints(r, f_max, tolerance_mw, num_segments)
            widths[l] = diff(bp)
            slopes[l] = [r * (bp[k] + bp[k + 1]) for k in 1:length(bp) - 1]
            continue
        end

        Δf = f_max / num_segments
        widths[l] = fill(Δf, num_segments)
        # PWL slope in MW/MW: m_k = g_l × (2k-1) × Δf / S_base
        # The /S_base converts from per-unit loss to MW loss for MW-valued flows.
        slopes[l] = [g_l * (2k - 1) * Δf / s_base for k in 1:num_segments]
    end

    return PWLLossSegments(maximum(length, widths; init = num_segments > 0 ? 1 : 0),
                           widths, slopes, conductances)
end

"""
    build_from_line_data(line_data) -> (lines, capacities, reactances)

Build line list from explicit TransmissionLineData.
Each physical line gets its own entry (supports parallel lines between same node pair).
"""
function build_from_line_data(line_data::Vector{TransmissionLineData})
    lines = Tuple{Int, Int}[]
    capacities = Float64[]
    reactances = Float64[]

    for tl in line_data
        i, j = tl.from_node, tl.to_node
        edge = i < j ? (i, j) : (j, i)
        push!(lines, edge)
        # Whole-line values: they already include all of its circuits
        push!(reactances, tl.reactance_pu)
        push!(capacities, tl.capacity_mw)
    end

    return lines, capacities, reactances
end

"""
    network_lines(network::NetworkConfig) -> Vector{TransmissionLineData}

The lines the power flow of `network` runs on, in every formulation (DC, the
AC ones and the AC verification): its line data or, without any, one line per
link of the adjacency matrix (bus × bus), from the lower bus to the higher,
with the larger of the pair's two capacities.

Such a line has no id, X = reactance_per_km × distance_km / Z_base with
Z_base = voltage_level_kv² / s_base (0.01 p.u. without a distance),
R = X × default_r_to_x_ratio, and no charging.
"""
function network_lines(network::NetworkConfig)
    isempty(network.transmission_lines) || return network.transmission_lines
    lines = TransmissionLineData[]
    z_base = network.voltage_level_kv^2 / network.s_base
    for i in 1:network.num_buses, j in (i + 1):network.num_buses
        cap = max(network.connections[i, j], network.connections[j, i])
        cap > 0 || continue
        km = network.distances[i, j]
        x = km > 0 ? network.reactance_per_km * km / z_base : 0.01
        push!(lines, TransmissionLineData(
            "", i, j, cap, x, x * network.default_r_to_x_ratio, 0.0, km,
            network.voltage_level_kv, 1, 50.0, "AC"))
    end
    return lines
end

"""
    build_incidence_matrix(num_buses, lines) -> Matrix{Float64}

Build bus-line incidence matrix K.
K[i, ℓ] = +1 if line ℓ leaves bus i
K[i, ℓ] = -1 if line ℓ enters bus i
"""
function build_incidence_matrix(num_buses::Int, lines::Vector{Tuple{Int,Int}})
    K = zeros(num_buses, length(lines))

    for (ℓ, (i, j)) in enumerate(lines)
        K[i, ℓ] = +1.0  # Flow leaving bus i
        K[j, ℓ] = -1.0  # Flow entering bus j
    end

    return K
end

"""
    pair_flow(vars, i, j, t) -> AffExpr

Flow from bus `i` to bus `j` at step `t`: the sum over every branch between
the pair (parallel lines and transformers), signed for the `i → j` direction
(branches are stored low → high bus). Zero when no branch joins the pair.
"""
function pair_flow(vars::PowerSystemVariables, i::Int, j::Int, t::Int)
    e = AffExpr(0.0)
    key, sgn = i < j ? ((i, j), 1.0) : ((j, i), -1.0)
    for ℓ in get(vars.pair_lines, key, Int[])
        add_to_expression!(e, sgn, vars.power_flow_by_line[ℓ][t])
    end
    return e
end

# =============================================================================
# Exact PWL losses: no line may lose more than the PWL loss of its net flow
# =============================================================================
#
# The PWL loss of a line-step is `ploss = Σ_k m_k (dp_k + dn_k)` with the flow
# `pf = Σ dp_k − Σ dn_k`. Nothing in an LP stops both directions carrying flow
# at once, or a steep segment filling before a flat one, so whenever energy is
# worth less than nothing somewhere (curtailment has a cost, a curtailment
# limit or an RE target that counts renewable output binds) the solver loses
# energy on the lines on purpose: up to twice the full-flow loss of every lossy
# line, at no cost. Cuba, 2049: 9.3 TWh "lost" (23 % of supply) and no
# curtailment. No LP can forbid it (the set {loss = f(|pf|)} is not convex),
# so each solve is repaired instead (`optimize_exact_losses!`).

"""
    LossBlock

One lossy line at one step, as `add_dc_constraints!` builds it: the loss
constraint `ploss == Σ m_k (dp_k + dn_k)`, the flow and its segments, and the
repair state (`dir` 0 = PWL; ±1 = linearised, flow held in that direction
and `ploss = alpha × |pf|`; `retunes`, times `alpha` was updated;
`releases`, times the direction check released it in this solve, and
`prefer`, the direction it is held in when linearised again, 0 for none).
"""
mutable struct LossBlock
    con::ConstraintRef
    ploss::VariableRef
    pf::VariableRef
    dp::Vector{VariableRef}
    dn::Vector{VariableRef}
    widths::Vector{Float64}
    slopes::Vector{Float64}
    open_last::Bool        # last segment unbounded (expandable line)
    group::Int             # time step (of one add_dc_constraints! call)
    dir::Int
    alpha::Float64
    retunes::Int           # times alpha followed the flow in this solve
    releases::Int          # times released by the direction check in this solve
    prefer::Int            # direction to hold it in when linearised again (0: its flow's)
end

"""
    PWLLossRepair

The lossy line-steps of a model (`model.ext[:pwl_loss_repair]`) and the
number of time-step groups registered so far (one per step of each
`add_dc_constraints!` call: a dispatch window, or one representative day of
a master or Benders subproblem).
"""
mutable struct PWLLossRepair
    blocks::Vector{LossBlock}
    n_groups::Int
end

# A copy (copy_model) gets no registry: the hook then solves it as it stands
JuMP.copy_extension_data(::PWLLossRepair, ::JuMP.AbstractModel, ::JuMP.AbstractModel) = nothing

# Rounds of the repair, the ones that release directions included
const LOSS_REPAIR_MAX_ROUNDS = 8
# The direction check (step 3 of `optimize_exact_losses!`) is off: on Cuba's
# master it took the repair from 3 rounds to 19 and the master 2.5 to 10 times
# longer (a TSAM year from 0.5 h to over 6 h). Tests switch it on.
const LOSS_REPAIR_DIRECTION_CHECK = Ref(false)
const LOSS_REPAIR_TOL_MW = 1e-3      # over-loss (MW) ignored as solver noise
# A line-step released twice by the direction check stays held (no cycling)
const LOSS_REPAIR_MAX_RELEASES = 2
# A held line-step is released when reversing it would save more than this
# share of the objective (first-order: its reduced cost × its first segment)
const LOSS_REPAIR_REVERSE_RTOL = 1e-7
const LOSS_REPAIR_SECANT_RTOL = 0.02 # linearised loss within 2 % of the PWL loss
const LOSS_REPAIR_SECANT_TOL_MW = 0.1 # ... or within 0.1 MW
const LOSS_REPAIR_MAX_RETUNES = 2    # then the line-step keeps its alpha
# A round only to update alphas runs while the linearised losses, together,
# miss the PWL losses of their flows by more than 0.1 % of all line losses
const LOSS_REPAIR_RETUNE_SHARE = 1e-3

# Per solver: the parameter that makes a re-solve ignore the previous basis,
# its value, and the LP method parameter with its simplex values (for which
# the previous basis is the method's own warm start)
const LP_WARM_START_PARAMS = Dict{String, Tuple{String, Any, String, Tuple}}(
    "Gurobi" => ("LPWarmStart", 0, "Method", (0, 1)),
    "CPLEX" => ("CPXPARAM_Advance", 0, "CPXPARAM_LPMethod", (1, 2, 3)),
)

"""
    lp_warm_start_off(solver, attribute) -> Union{Nothing, Pair{String}}

The parameter (and value) that makes `solver` ignore the previous basis when
it re-solves an LP, read from `LP_WARM_START_PARAMS`; `nothing` for other
solvers and when the LP method (`attribute(name)` reads a parameter) is
simplex, whose own warm start that basis is.
"""
function lp_warm_start_off(solver::AbstractString, attribute)
    spec = get(LP_WARM_START_PARAMS, solver, nothing)
    spec === nothing && return nothing
    param, off, method_param, simplex = spec
    attribute(method_param) in simplex && return nothing
    return param => off
end

"""
    optimize_like_first!(model; kwargs...)

Re-solve a model the loss repair has changed with the LP method of its first
solve. Gurobi and CPLEX restart a changed LP from the previous basis with
simplex, whatever method the user set: on a Cuba master that barrier solves
in 2 minutes, that dual/primal simplex ran 47+ minutes. Unless the user chose
simplex, the previous basis is ignored for this solve (`lp_warm_start_off`)
and the parameter is set back afterwards. Other solvers re-solve as they do.
"""
function optimize_like_first!(model; kwargs...)
    # Set on the backend: through JuMP the change would mark the solution
    # just found as out of date (OPTIMIZE_NOT_CALLED)
    param(name) = MOI.RawOptimizerAttribute(name)
    restore = nothing
    try
        off = lp_warm_start_off(solver_name(model), name -> get_attribute(model, name))
        if off !== nothing
            restore = off.first => get_attribute(model, off.first)
            MOI.set(backend(model), param(off.first), off.second)
        end
    catch
        restore = nothing   # a solver version without the parameter
    end
    try
        optimize!(model; ignore_optimize_hook = true, kwargs...)
    finally
        restore === nothing || MOI.set(backend(model), param(restore.first), restore.second)
    end
    return
end

"""
    retry_worthy(model) -> Bool

The solve ended `NUMERICAL_ERROR`; or `LOCALLY_SOLVED`: on an LP, Gurobi's
`SUBOPTIMAL` (the barrier stalled short of its tolerances and returned its
best iterate, neither optimal nor proven so); or `OTHER_ERROR`: HiGHS's
barrier stopped with "no progress" and, with crossover off, returned its
last iterate (model status Unknown), feasible or not. Another solve with
other parameters (`NUMERICAL_RETRY_PARAMS`, `DISPATCH_RETRY_PARAMS`) may
finish them.
"""
function retry_worthy(model)
    return termination_status(model) in
           (MOI.NUMERICAL_ERROR, MOI.LOCALLY_SOLVED, MOI.OTHER_ERROR)
end

# Per solver: the parameters of a second attempt at a master solve that
# ended `retry_worthy`. Gurobi: its own advice, "Consider using the
# homogeneous algorithm (through parameter 'BarHomogeneous')". HiGHS: its
# IPX barrier without crossover. On the Cuba 2027 master (representative
# days, 0.9 M rows) HiPO stopped with "no progress" at 1.5 % above the
# optimum, IPX alone reached it in 24 min, and every variant with crossover
# or simplex failed after 68-112 min (the dual simplex broke down
# numerically).
const NUMERICAL_RETRY_PARAMS = Dict{String, Vector{Pair{String, Any}}}(
    "Gurobi" => ["BarHomogeneous" => 1],
    "HiGHS" => ["solver" => "ipx", "run_crossover" => "off"],
)

# The same for a dispatch window. HiGHS: the dual simplex. On Cuba's
# dispatch windows (48 h, 0.2 M rows) IPX without crossover stalled again in
# each of the 59 windows it retried, while the dual simplex solved in
# 10-16 s each of six windows where HiPO had stopped short, two of them with
# an infeasible last iterate (which leaves the year without dispatch).
const DISPATCH_RETRY_PARAMS = Dict{String, Vector{Pair{String, Any}}}(
    "Gurobi" => ["BarHomogeneous" => 1],
    "HiGHS" => ["solver" => "simplex", "simplex_strategy" => 1],
)

# The model's solver's retry parameters (`nothing` without any)
numerical_retry_params(model) = get(NUMERICAL_RETRY_PARAMS, JuMP.solver_name(model), nothing)
dispatch_retry_params(model) = get(DISPATCH_RETRY_PARAMS, JuMP.solver_name(model), nothing)

"""
    clear_solver_state!(model)

Make the model's next solve start cold: HiGHS forgets its last solution and
basis. HiPO that stops short leaves a basis, and with it HiGHS starts the
dual simplex of the retry from there without presolve: on Cuba's dispatch
windows (0.19 M rows, 0.02 M after presolve) that retry took 90-565 s,
against 5-12 s from cold (16 windows), and made the 5-year run take twice as
long. Other solvers: nothing to do.
"""
function clear_solver_state!(model)
    JuMP.solver_name(model) == "HiGHS" || return
    HiGHS.Highs_clearSolver(JuMP.unsafe_backend(model))
    return
end

"""
    write_debug_model(model, path) -> String

Write `model` to `path` (an `.lp` file) when the LP format holds it, and
otherwise, for a model with cones (the SOC and QC relaxations), a PSD
matrix (SDP) or nonlinear constraints (polar AC), to the same name with
`.mof.json` (MathOptFormat, which holds every constraint JuMP builds and
which `read_from_file` reads back). Returns the path written.
"""
function write_debug_model(model::JuMP.Model, path::AbstractString)
    out = String(path)
    if !lp_format_holds(model)
        out = replace(out, r"\.lp$" => "") * ".mof.json"
    end
    JuMP.write_to_file(model, out)
    return out
end

# Whether the LP file format holds every constraint and the objective of `model`
function lp_format_holds(model::JuMP.Model)
    lp = MOI.FileFormats.Model(format = MOI.FileFormats.FORMAT_LP)
    for (F, S) in JuMP.list_of_constraint_types(model)
        MOI.supports_constraint(lp, JuMP.moi_function_type(F), S) || return false
    end
    G = JuMP.moi_function_type(JuMP.objective_function_type(model))
    return MOI.supports(lp, MOI.ObjectiveFunction{G}())
end


"""
    solve_retrying!(solve!, model, retry; again = solve!, label)

Run `solve!()`. When it ends `retry_worthy` and `retry` holds solver
parameters (`name => value` pairs), set them, run `again()` with a warning
that starts with `label` (the model solved: "Master problem", a dispatch
window), and set them back on the backend afterwards (through JuMP the
change would mark the solution just found as out of date). The second solve
starts cold (`clear_solver_state!`). With no `retry` (`nothing` or empty),
or when the solve already ran with those values, the first solve stands.
"""
function solve_retrying!(solve!, model, retry; again = solve!,
                         label = get(model.ext, :solve_label, "Master problem"))
    solve!()
    (retry !== nothing && !isempty(retry) && retry_worthy(model)) || return
    first = termination_status(model)
    detail = try raw_status(model) catch; "" end
    previous = Pair{String, Any}[name => get_attribute(model, name) for (name, _) in retry]
    # The same parameters would give the same solve
    all(p.second == v for (p, (_, v)) in zip(previous, retry)) && return
    for (name, val) in retry
        set_attribute(model, name, val)
    end
    @warn "$(label): the solve ended $(first)" *
          (isempty(detail) ? "" : " ($(detail))") * "; solving again with " *
          join(("$k = $v" for (k, v) in retry), ", ")
    clear_solver_state!(model)
    try
        again()
    finally
        for (name, val) in previous
            MOI.set(backend(model), MOI.RawOptimizerAttribute(name), val)
        end
    end
    @info "$(label): second solve $(termination_status(model))"
    return
end

"""
    optimize_retrying!(model, retry, label)

Solve a master problem (`optimize_master!`) or a dispatch window
(`optimize_dispatch!`): a solve that ends `retry_worthy` is solved once more
with the solver's `retry` parameters (`solve_retrying!`). With line losses
each solve of the loss repair is retried there (`optimize_exact_losses!`),
and a repair round whose re-solve is still not `OPTIMAL` is undone.
`label` names the model in the warnings.
"""
function optimize_retrying!(model, retry, label::AbstractString)
    reg = get(model.ext, :pwl_loss_repair, nothing)
    if (reg isa PWLLossRepair && !isempty(reg.blocks)) || haskey(model.ext, :thermal_limits)
        # Each solve of the loss repair, or of the branch limits of an AC
        # relaxation (`optimize_thermal_limits!`), is retried there: retrying
        # the whole sequence would solve every round again
        model.ext[:solve_retry] = retry
        model.ext[:solve_label] = label
        try
            optimize!(model)
        finally
            delete!(model.ext, :solve_retry)
            delete!(model.ext, :solve_label)
        end
    else
        solve_retrying!(() -> optimize!(model), model, retry; label = label)
    end
    return
end

"""
    undecided(model) -> Bool

The solve neither solved the problem nor proved it infeasible or unbounded:
it ended in an error (`OTHER_ERROR`: HiGHS's interior point stopped with "no
progress", model status unknown; `NUMERICAL_ERROR`), or could not tell
unbounded from infeasible (`INFEASIBLE_OR_UNBOUNDED`).
"""
undecided(model) = termination_status(model) in
                   (MOI.OTHER_ERROR, MOI.NUMERICAL_ERROR, MOI.INFEASIBLE_OR_UNBOUNDED)

"""
    optimize_falling_back!(model, label)

When `model` carries fallback solver options (`model.ext[:method_fallback]`,
from `MasterProblemInput.method_fallback`: the LP method of its solver
options is ESFEX's choice and not the user's) and its solve ended
`undecided`, solve it again from cold with them, with a warning that starts
with `label`, and set the options back afterwards. With line losses the
whole loss repair is solved again (`optimize_retrying!`).

It is the rule of HiGHS's own solver selection (`solveLpWithSelection`,
HiGHS 1.16.1): "The user didn't ask for IPM, so its failure must not end the
solve", and the simplex follows an interior point that ended in an error,
with an unknown model status or unable to tell unbounded from infeasible.
HiGHS's interior point without crossover stops short on small masters whose
costs span many orders of magnitude (3 of the 249 master solves of this
package's tests under that method: `OTHER_ERROR`; the retry with IPX alone
solves two, the dual simplex the third). A model without fallback options,
or whose solve decided the problem, is left as it is.
"""
function optimize_falling_back!(model, label::AbstractString)
    fallback = get(model.ext, :method_fallback, nothing)
    (fallback === nothing || isempty(fallback) || !undecided(model)) && return
    first = termination_status(model)
    detail = try raw_status(model) catch; "" end
    names = sort!(collect(keys(fallback)))
    previous = Pair{String, Any}[name => get_attribute(model, name) for name in names]
    for name in names
        set_attribute(model, name, fallback[name])
    end
    @warn "$(label): the solve ended $(first)" *
          (isempty(detail) ? "" : " ($(detail))") *
          " without deciding the problem. The configuration sets no LP method, so " *
          "solving again with " * join(("$k = $(fallback[k])" for k in names), ", ")
    clear_solver_state!(model)
    try
        optimize_retrying!(model, nothing, label)
    finally
        for (name, val) in previous
            MOI.set(backend(model), MOI.RawOptimizerAttribute(name), val)
        end
    end
    @info "$(label): solve with the fallback method $(termination_status(model))"
    return
end

"""
    pwl_loss_repair!(model) -> PWLLossRepair

The model's loss registry, created (with `optimize_exact_losses!` as its
optimize hook) on first use.
"""
function pwl_loss_repair!(model)
    reg = get(model.ext, :pwl_loss_repair, nothing)
    reg isa PWLLossRepair && return reg
    reg = PWLLossRepair(LossBlock[], 0)
    model.ext[:pwl_loss_repair] = reg
    set_optimize_hook(model, optimize_exact_losses!)
    return reg
end

"""
    pwl_loss_value(blk::LossBlock, F) -> Float64

PWL loss of a flow of magnitude `F` on the line: its segments filled in
order (the open last segment of an expandable line takes the rest).
"""
function pwl_loss_value(blk::LossBlock, F::Real)
    rem = max(F, 0.0)
    loss = 0.0
    N = length(blk.widths)
    for k in 1:N
        take = (k == N && blk.open_last) ? rem : min(rem, blk.widths[k])
        loss += blk.slopes[k] * take
        rem -= take
        rem <= 0 && break
    end
    return loss
end

# Loss per MW of a linearised block at flow F: the PWL secant (first slope at 0)
loss_secant(blk::LossBlock, F::Real) = F > 1e-6 ? pwl_loss_value(blk, F) / F : blk.slopes[1]

# A linearised block carries its whole flow on the first segment of its
# direction (`ploss = alpha × that segment`)
function set_block_alpha!(blk::LossBlock, alpha::Float64)
    set_normalized_coefficient(blk.con, (blk.dir > 0 ? blk.dp : blk.dn)[1], -alpha)
    blk.alpha = alpha
end

function linearise_block!(blk::LossBlock, dir::Int, alpha::Float64)
    same, opp = dir > 0 ? (blk.dp, blk.dn) : (blk.dn, blk.dp)
    foreach(v -> set_upper_bound(v, 0.0), opp)
    # The other segments would be copies of the first at the same alpha: a
    # degenerate LP the solvers then wander through
    foreach(v -> set_upper_bound(v, 0.0), @view same[2:end])
    if blk.open_last
        has_upper_bound(same[1]) && delete_upper_bound(same[1])
    else
        set_upper_bound(same[1], sum(blk.widths))
    end
    blk.dir = dir
    blk.retunes = 0
    set_block_alpha!(blk, alpha)
end

function restore_block!(blk::LossBlock)
    blk.dir == 0 && return false
    same, opp = blk.dir > 0 ? (blk.dp, blk.dn) : (blk.dn, blk.dp)
    set_normalized_coefficient(blk.con, same[1], -blk.slopes[1])
    N = length(blk.widths)
    for k in 1:N, v in (same[k], opp[k])
        if k < N || !blk.open_last
            set_upper_bound(v, blk.widths[k])
        elseif has_upper_bound(v)
            delete_upper_bound(v)
        end
    end
    blk.dir = 0
    blk.alpha = 0.0
    blk.retunes = 0
    return true
end

# Back to the PWL model as built; true if some block was linearised
restore_pwl_losses!(reg::PWLLossRepair) =
    foldl((changed, b) -> restore_block!(b) | changed, reg.blocks; init = false)

"""
    optimize_exact_losses!(model; kwargs...)

Optimize hook of every model with PWL line losses (set by
`add_dc_constraints!`), so each `optimize!` returns losses that never exceed
the PWL loss of the net flow on any line:

1. Solve with the PWL loss model as built (exact wherever energy has a
   positive value: the LP then fills segments in order, one direction).
2. Each step where some line loses more than the PWL loss of its flow
   `|pf|` is repaired on every lossy line of that step: the flow is held in
   the direction it had and the loss becomes `alpha × |pf|`, with `alpha`
   the PWL secant at that flow (a linear function of the flow, so nothing
   can be lost beyond it). The model is solved again; `alpha` follows the
   new flow until the loss is within 2 % (or 0.1 MW) of the PWL loss, at most
   twice per line-step, and steps that now over-lose are repaired too. A
   round that would only update alphas is skipped when the linearised
   losses together miss the PWL losses of their flows by at most
   $(100 * LOSS_REPAIR_RETUNE_SHARE) % of all line losses.
3. Direction check (`reversible_blocks`), off unless
   `LOSS_REPAIR_DIRECTION_CHECK[]` is set (it multiplies the rounds and the
   solve time of a large master): once the losses are settled, a
   held line-step whose flow sits at zero and whose opposite direction
   would lower the objective (reduced cost of that direction's first
   segment, held at 0) is released back to the PWL model and the repair
   goes on from step 2; if it over-loses again it is held in the direction
   its reduced cost asked for. The direction an over-losing PWL solve
   happens to put on a line was otherwise kept for the whole solve, and the
   end point depended on it (Cuba's one-year master: 4.4 % between two
   Gurobi methods; with the check, 4.3 % lower under barrier).
   A line-step is released at most $(LOSS_REPAIR_MAX_RELEASES) times per
   solve, and the repair runs at most $(LOSS_REPAIR_MAX_ROUNDS) rounds. It
   ends on the round without over-loss of lowest objective: when a later
   round ends higher (or still over-losing), that model is solved again.
   Needs duals: a MIP (unit commitment) skips the check.

Each re-solve of a changed model uses the LP method of the first solve
(`optimize_like_first!`): Gurobi and CPLEX would otherwise restart from the
previous basis with simplex, even under barrier.

The surplus that was lost on the lines is then curtailed (at its cost,
within its limits), stored or not produced. Steps without over-loss keep the
PWL model and its marginal losses. Every call starts again from the PWL
model, so a model re-solved after a change (Benders, MGA, NPV retirement) is
repaired for its new solution. If a repaired solve finds no solution (only
discarding energy on the lines kept the model feasible), the PWL solve is
kept with a warning. A first solve that is not optimal (stopped at a limit,
or a solver without an answer, as HiGHS's "no progress") is returned as it
is, with a warning: its losses mean nothing, and each round re-solves the
whole model. The model stays an LP (or the MIP it was).

The bounds of the solve are recorded in `model.ext[:loss_repair_bounds]`
(`loss_repair_bounds`): the objective of the first (PWL) solve, a lower
bound of the model with exact PWL losses (the PWL model with over-loss
allowed relaxes it), the final objective (a feasible point of it, up to the
2 % tolerance of the linearised losses: an upper bound), their gap, the
repair rounds, the line-steps linearised at the end and the releases.

Under `optimize_master!` or `optimize_dispatch!` (`optimize_retrying!`,
which sets `model.ext[:solve_retry]`), each solve that ends `NUMERICAL_ERROR`,
`LOCALLY_SOLVED` or `OTHER_ERROR` is solved once more with the retry parameters
(`solve_retrying!`), and a repair round whose re-solve is still not
`OPTIMAL` is undone (`undo_loss_round!`): the model of the round before is
solved again and kept, with a warning. The master takes only an optimal
plan, and an interior point short of optimal runs flow both ways on lines
the optimum leaves alone, which the next round would read as over-loss. A
plain `optimize!` neither retries nor undoes a round.
"""
# An optimal solve, whose losses the repair can start from
loss_repair_solved(model) =
    termination_status(model) in (MOI.OPTIMAL, MOI.LOCALLY_SOLVED) &&
    primal_status(model) == MOI.FEASIBLE_POINT

# Re-solves and releases of one repair
mutable struct LossRepairStats
    rounds::Int
    released::Int
end

function optimize_exact_losses!(model; kwargs...)
    sync_highs_threads!(model)
    reg = get(model.ext, :pwl_loss_repair, nothing)
    if !(reg isa PWLLossRepair) || isempty(reg.blocks)
        return optimize_synced!(model; kwargs...)
    end
    delete!(model.ext, :loss_repair_bounds)
    # A master or a dispatch window (`optimize_retrying!` sets the key for
    # the duration of its solve) repairs only from optimal rounds; its value
    # holds the solver parameters for one more attempt at a solve that stalls
    retrying = haskey(model.ext, :solve_retry)
    retry = get(model.ext, :solve_retry, nothing)
    # Each solve of a SCOPF is that of the model with every contingency
    contingencies!(solve!) = optimize_contingencies!(solve!, model; kwargs...)
    resolve!() = contingencies!(() -> optimize_like_first!(model; kwargs...))
    for b in reg.blocks
        b.releases = 0
        b.prefer = 0
    end
    if restore_pwl_losses!(reg)
        solve_retrying!(resolve!, model, retry)
    else
        first!() = optimize!(model; ignore_optimize_hook = true, kwargs...)
        solve_retrying!(() -> contingencies!(first!), model, retry; again = resolve!)
    end
    if has_values(model) && !loss_repair_solved(model)
        # Cuba on HiGHS: "no progress" after 12.8 h (relative primal-dual
        # objective gap 1.0), and its repair started another solve as long
        @warn "Line losses: not repaired, the solve ended " *
              "$(termination_status(model)) ($(primal_status(model)))"
        return
    end
    has_values(model) || return
    lower = objective_value(model)
    stats = LossRepairStats(0, 0)
    repair_losses!(model, reg, resolve!, retry, retrying, stats)
    record_loss_repair_bounds!(model, reg, lower, stats)
    return
end

# The rounds of `optimize_exact_losses!` after its first (PWL) solve
function repair_losses!(model, reg::PWLLossRepair, resolve!, retry, retrying,
                        stats::LossRepairStats)
    repaired = Set{Int}()
    best = nothing      # (objective, state) of the best settled round
    for r in 1:LOSS_REPAIR_MAX_ROUNDS
        has_values(model) || break
        # Read the whole solution before touching the model
        pf = [value(b.pf) for b in reg.blocks]
        F = abs.(pf)
        L = [value(b.ploss) for b in reg.blocks]
        over_groups = Set{Int}()
        retune = Int[]
        over_mw = 0.0
        retune_mw = 0.0
        for (i, b) in enumerate(reg.blocks)
            exact = pwl_loss_value(b, F[i])
            if b.dir == 0
                excess = L[i] - exact
                if excess > LOSS_REPAIR_TOL_MW + 1e-5 * F[i]
                    push!(over_groups, b.group)
                    over_mw += excess
                end
            elseif b.retunes < LOSS_REPAIR_MAX_RETUNES &&
                   abs(L[i] - exact) > max(LOSS_REPAIR_SECANT_TOL_MW,
                                           LOSS_REPAIR_SECANT_RTOL * exact)
                # A flow that keeps moving with alpha (it sits where alpha
                # decides it) keeps the alpha of its second update
                push!(retune, i)
                retune_mw += abs(L[i] - exact)
            end
        end
        settled = isempty(over_groups) &&
                  retune_mw <= LOSS_REPAIR_RETUNE_SHARE * sum(L; init = 0.0)
        release = Int[]
        if settled
            obj = objective_value(model)
            if best === nothing || obj < best[1]
                best = (obj, loss_repair_state(reg))
            end
            # A release needs two more rounds: its solve, and the repair of
            # the steps that over-lose again
            LOSS_REPAIR_DIRECTION_CHECK[] && r + 2 <= LOSS_REPAIR_MAX_ROUNDS &&
                (release = reversible_blocks(model, reg, F, obj))
            isempty(release) && return keep_best_round!(model, best, obj, resolve!, retry)
        elseif r == LOSS_REPAIR_MAX_ROUNDS
            if !isempty(over_groups)
                msg = "Line losses: lines still lose $(round(over_mw; digits = 1)) MW·step " *
                      "beyond the PWL loss of their flows after " *
                      "$(LOSS_REPAIR_MAX_ROUNDS) repair rounds"
                # With a settled round to go back to, the result is repaired
                best === nothing ? @warn(msg) :
                    @debug(msg * "; keeping the best earlier round without over-loss")
            end
            return keep_best_round!(model, best, nothing, resolve!, retry)
        end
        # (block, dir, alpha, retunes) before this round, to undo it
        undo = Tuple{LossBlock, Int, Float64, Int}[]
        if !isempty(release)
            @debug "Line losses: releasing $(length(release)) linearised line-step(s) " *
                   "held at zero flow whose reversal would lower the objective (round $(r))"
            for i in release
                b = reg.blocks[i]
                push!(undo, (b, b.dir, b.alpha, b.retunes))
                b.prefer = -b.dir
                b.releases += 1
                restore_block!(b)
            end
            stats.released += length(release)
        else
            @debug "Line losses: repairing $(length(over_groups)) step(s) losing " *
                   "$(round(over_mw; digits = 1)) MW·step beyond the PWL loss, updating " *
                   "$(length(retune)) linearised loss(es) off by " *
                   "$(round(retune_mw; digits = 1)) MW·step (all lines lose " *
                   "$(round(sum(L; init = 0.0); digits = 1)) MW·step; round $(r))"
            for i in retune
                b = reg.blocks[i]
                push!(undo, (b, b.dir, b.alpha, b.retunes))
                set_block_alpha!(b, loss_secant(b, F[i]))
                b.retunes += 1
            end
            for (i, b) in enumerate(reg.blocks)
                (b.dir == 0 && b.group in over_groups) || continue
                push!(undo, (b, 0, 0.0, 0))
                # Held in the direction of its flow (+ at 0), or, released
                # by the direction check, in the one its reduced cost asked for
                dir = b.prefer != 0 ? b.prefer : (pf[i] < 0 ? -1 : 1)
                linearise_block!(b, dir, loss_secant(b, F[i]))
            end
            union!(repaired, over_groups)
        end
        stats.rounds += 1
        solve_retrying!(resolve!, model, retry)
        if !loss_repair_solved(model)
            @warn "Line losses: the model has no optimal solution once $(length(repaired)) " *
                  "step(s) lose no more than the PWL loss of their flows " *
                  "($(termination_status(model))); keeping the PWL solution, whose " *
                  "lines lose energy beyond their flows' losses"
            restore_pwl_losses!(reg)
            solve_retrying!(resolve!, model, retry)
            return
        end
        if retrying && termination_status(model) != MOI.OPTIMAL
            # A master would end on a status it rejects, and a point short of
            # optimal (Gurobi's barrier stalled: SUBOPTIMAL, LOCALLY_SOLVED)
            # is no ground for another round: an interior point, it runs flow
            # both ways on lines the optimum leaves alone (Cuba 2037: 85
            # steps "over-losing" after a round that only updated alphas; 0
            # at the optimum of the same model). The model of the round
            # before, whose solve was optimal, is solved again. The dispatch
            # does the same (round 39).
            st = termination_status(model)
            undo_loss_round!(undo)
            solve_retrying!(resolve!, model, retry)
            @warn "Line losses: the solve of repair round $(r + 1) ended $(st), not " *
                  "proven optimal; keeping the model of round $(r) (solved again: " *
                  "$(termination_status(model))), whose lines lose " *
                  "$(round(over_mw; digits = 1)) MW·step beyond the PWL loss of their " *
                  "flows and whose linearised losses miss it by " *
                  "$(round(retune_mw; digits = 1)) MW·step"
            return
        end
    end
    return
end

"""
    reversible_blocks(model, reg, F, obj) -> Vector{Int}

The linearised line-steps (indices into `reg.blocks`, `F` their flows)
whose held direction costs the model: the flow sits at zero (within
$(LOSS_REPAIR_TOL_MW) MW) and the first segment of the opposite direction,
held at 0, has a negative reduced cost, worth more than
$(LOSS_REPAIR_REVERSE_RTOL) of the objective `obj` over that segment's width.

At zero flow that segment is exactly the PWL model's first segment in the
other direction (loss slope `m_1`, nothing flowing the held way), so its
reduced cost is the first-order change of the objective of the exact-loss
model when the flow starts to reverse: negative, reversing pays. Each
reduced cost holds for one line moving, the others adjusting (the lines of
a step are tied by KVL); all of them are released at once all the same. On
Cuba's one-year master that settled in a few cycles (2377 releases, then
fewer each cycle) where releasing only the best line of each step moved
~190 per cycle and was still far from it after 30 rounds; in small meshed
cases (300 random 3-4 bus cases) it left 64 of the 97 that ended above the
best direction pattern there, against 50 one line per step at a time.
A held flow above zero is a local optimum of its direction (moving it is
free at the margin) and is not checked; neither is a line-step released
$(LOSS_REPAIR_MAX_RELEASES) times already. Needs the solve's duals (a
barrier without crossover has them): a MIP, or a solve without duals,
checks nothing, with a debug note.
"""
function reversible_blocks(model, reg::PWLLossRepair, F, obj)
    held = [i for (i, b) in enumerate(reg.blocks)
            if b.dir != 0 && b.releases < LOSS_REPAIR_MAX_RELEASES &&
               F[i] <= LOSS_REPAIR_TOL_MW]
    isempty(held) && return Int[]
    if !has_duals(model)
        @debug "Line losses: the solve has no duals (a MIP, or none returned); the " *
               "directions of $(length(held)) linearised line-step(s) at zero flow " *
               "are not checked"
        return Int[]
    end
    tol = max(LOSS_REPAIR_REVERSE_RTOL * abs(obj), 1e-12)
    return filter(held) do i
        b = reg.blocks[i]
        rc = reduced_cost((b.dir > 0 ? b.dn : b.dp)[1])
        -rc * max(b.widths[1], LOSS_REPAIR_TOL_MW) > tol
    end
end

# Every block's (block, dir, alpha, retunes), as `undo_loss_round!` takes it
loss_repair_state(reg::PWLLossRepair) =
    [(b, b.dir, b.alpha, b.retunes) for b in reg.blocks]

# End the repair on the best settled round (`best`: its objective and
# state): the current round is kept when it is settled (`obj`, its
# objective) and no worse; otherwise the best round's model is solved again
function keep_best_round!(model, best, obj, resolve!, retry)
    best === nothing && return
    obj !== nothing && obj <= best[1] + 1e-9 * abs(best[1]) && return
    @debug "Line losses: the repair ends on its best round without over-loss " *
           "(objective $(best[1])$(obj === nothing ? "" : ", not $(obj)")), solved again"
    undo_loss_round!(best[2])
    solve_retrying!(resolve!, model, retry)
    return
end

# Set blocks back to an earlier state (`undo`: block, dir, alpha, retunes),
# the round before (`undo_loss_round!`) or the best round (`keep_best_round!`)
function undo_loss_round!(undo)
    for (b, dir, alpha, retunes) in undo
        if dir == 0
            restore_block!(b)
            continue
        end
        if b.dir != dir
            # Released, or held the other way: back to PWL, then held again
            restore_block!(b)
            linearise_block!(b, dir, alpha)
        elseif b.alpha != alpha
            set_block_alpha!(b, alpha)
        end
        b.retunes = retunes
    end
end

# `model.ext[:loss_repair_bounds]` of a repaired solve (`lower`: the
# objective of its first, PWL, solve)
function record_loss_repair_bounds!(model, reg::PWLLossRepair, lower::Float64,
                                    stats::LossRepairStats)
    final = has_values(model) ? objective_value(model) : NaN
    gap = final == lower ? 0.0 : (final - lower) / max(abs(final), 1e-12)
    linearised = count(b -> b.dir != 0, reg.blocks)
    model.ext[:loss_repair_bounds] = (lower_bound = lower, objective = final, gap = gap,
        rounds = stats.rounds, linearised = linearised, released = stats.released)
    stats.rounds > 0 && @debug "Line losses: PWL solve $(lower) (lower bound), repaired " *
        "$(final): gap $(round(100 * gap; digits = 3)) % after $(stats.rounds) round(s), " *
        "$(linearised) line-step(s) linearised, $(stats.released) released"
    return
end

"""
    loss_repair_bounds(model) -> Union{Nothing, Dict{String, Float64}}

The bounds of the model's last loss-repaired solve (`optimize_exact_losses!`):
`lower_bound`, the objective of the first solve with the PWL loss model
(over-loss allowed: a relaxation of the model whose lines lose exactly the
PWL loss of their net flow, so a lower bound of it); `objective`, the final
objective (losses repaired: an upper bound, within the 2 % tolerance of the
linearised losses); `gap` = (objective − lower_bound) / |objective|;
`rounds` (repair rounds, one re-solve each), `linearised` (line-steps held in a direction at the
end) and `released` (by the direction check). `nothing` for a model without
PWL losses or whose first solve was not optimal. In \$, as the objective.
"""
function loss_repair_bounds(model)
    nt = get(model.ext, :loss_repair_bounds, nothing)
    nt === nothing && return nothing
    return Dict{String, Float64}(string(k) => Float64(v) for (k, v) in pairs(nt))
end

# Kirchhoff's voltage law is scaled as PyPSA scales it: the reactance of the
# branch on a 1 MVA base (its `x_pu_eff`; here reactance_pu / S_base) × 1e5
const KVL_SCALE = 1.0e5

# Reactance (p.u. on S_base) of branch ℓ as the flow uses it: a zero or
# negative one (a virtual or copper-plate branch) counts as 0.01
flow_reactance(t::TransmissionDC, ℓ::Int) =
    t.line_reactances[ℓ] > 0.0 ? t.line_reactances[ℓ] : 0.01

# A branch below this rating (MW) is electrically nothing: it carries no power
# in any formulation, unless investment can expand it
const BRANCH_MIN_MW = 0.1

"""
    branches_in_service(transmission, input, hours, expandable_lines)
        -> (carries, patterns, step_pattern)

The branches Kirchhoff's voltage law applies to. `carries[ℓ]`: branch ℓ can
carry power at all, false for a negligible one (below 0.1 MW, electrically
nothing) that investment cannot expand, whose flow is fixed to 0.
`patterns`: the distinct sets of branches under the law (a BitVector over
the branches), `step_pattern[t]` the one of step `t`.

The law holds on the branches that exist (0.1 MW or more) and are in
service:

- A branch is out of service in the steps where its scheduled outage factor
  is 0: an open branch carries nothing and does not tie its two ends. Left
  in the law with a flow of 0, it stopped every path parallel to it (of two
  circuits between the same buses, one out for maintenance, the other
  carried nothing). A derated branch (factor between 0 and 1) stays in.
- A candidate corridor (below 0.1 MW, expandable by investment) is a link:
  it carries what the master builds on it, outside the law. In the law with
  its reactance, an unbuilt candidate that closes a cycle with existing
  branches held the flows of the path between its two ends to a zero sum,
  as if it were there with no capacity. PyPSA-Eur models candidates as
  links for this reason, and so does the hybrid model of transmission
  expansion (Villasana, Garver and Salon 1985): the existing network obeys
  both laws, the candidates the first one. An existing branch that
  investment reinforces stays in the law with its reactance.
- A DC line (`controlled`) is a link too, built or not: its converters set
  its flow. In the law, an HVDC line beside AC lines carried the share its
  reactance gave it.
"""
function branches_in_service(transmission::TransmissionDC, input, hours::Int,
                             expandable_lines::Set{Int})
    n_line = length(transmission.lines)
    exists = [transmission.line_capacities[ℓ] >= BRANCH_MIN_MW for ℓ in 1:n_line]
    carries = [exists[ℓ] || ℓ in expandable_lines for ℓ in 1:n_line]
    tied = [exists[ℓ] && !transmission.controlled[ℓ] for ℓ in 1:n_line]
    outages = Tuple{Int, Any}[]
    for ℓ in 1:n_line
        tied[ℓ] || continue
        mask = branch_outage_mask(input, transmission.line_ids[ℓ])
        mask === nothing || push!(outages, (ℓ, mask))
    end
    patterns = [BitVector(tied)]
    step_pattern = ones(Int, hours)
    isempty(outages) && return carries, patterns, step_pattern
    pattern_of = Dict(patterns[1] => 1)
    for t in 1:hours
        in_service = BitVector(tied)
        for (ℓ, mask) in outages
            mask[t] > 0 || (in_service[ℓ] = false)
        end
        step_pattern[t] = get!(pattern_of, in_service) do
            push!(patterns, in_service)
            length(patterns)
        end
    end
    return carries, patterns, step_pattern
end

"""
    kvl_cycle_basis(n_bus, lines, in_service) -> Vector{Vector{Tuple{Int, Int}}}

A cycle basis of the graph of the branches `in_service`. Each cycle is a list
of `(branch, sign)`: `+1` when the cycle runs the branch from its first bus
to its second, `-1` the other way.

As PyPSA's `find_cycles`: the first branch of every bus pair makes a simple
graph; its spanning forest (breadth first, one tree per island) leaves out
one branch per independent cycle, which closes the cycle with the tree paths
of its two ends. Every further branch of a bus pair (a parallel line, a
transformer beside a line) is a cycle of two branches with the first one.
"""
function kvl_cycle_basis(n_bus::Int, lines::Vector{Tuple{Int, Int}},
                         in_service::AbstractVector{Bool})
    first_of_pair = Dict{Tuple{Int, Int}, Int}()
    adj = [Tuple{Int, Int}[] for _ in 1:n_bus]      # (neighbour, branch)
    simple = Int[]                                   # branches of the simple graph
    parallel = Vector{Tuple{Int, Int}}[]
    for (ℓ, (i, j)) in enumerate(lines)
        in_service[ℓ] || continue
        r = get!(first_of_pair, minmax(i, j), ℓ)
        if r == ℓ
            push!(adj[i], (j, ℓ))
            push!(adj[j], (i, ℓ))
            push!(simple, ℓ)
        else
            # Out by ℓ from i to j, back by the pair's first branch
            push!(parallel, [(ℓ, 1), (r, lines[r] == (i, j) ? -1 : 1)])
        end
    end

    parent = zeros(Int, n_bus)
    parent_branch = zeros(Int, n_bus)
    depth = fill(-1, n_bus)
    in_tree = falses(length(lines))
    for root in 1:n_bus
        depth[root] >= 0 && continue
        depth[root] = 0
        queue = [root]
        head = 1
        while head <= length(queue)
            u = queue[head]
            head += 1
            for (v, ℓ) in adj[u]
                depth[v] >= 0 && continue
                depth[v] = depth[u] + 1
                parent[v] = u
                parent_branch[v] = ℓ
                in_tree[ℓ] = true
                push!(queue, v)
            end
        end
    end

    # Branch ℓ taken from bus a to bus b
    along(ℓ, a, b) = (ℓ, lines[ℓ] == (a, b) ? 1 : -1)
    cycles = Vector{Tuple{Int, Int}}[]
    for ℓ in simple
        in_tree[ℓ] && continue
        u, v = lines[ℓ]
        # u → v by ℓ, v up to the common ancestor, then down to u
        up = Tuple{Int, Int}[]
        down = Tuple{Int, Int}[]
        a, b = v, u
        while a != b
            if depth[a] >= depth[b]
                push!(up, along(parent_branch[a], a, parent[a]))
                a = parent[a]
            else
                push!(down, along(parent_branch[b], parent[b], b))
                b = parent[b]
            end
        end
        push!(cycles, vcat([(ℓ, 1)], up, reverse(down)))
    end
    return vcat(cycles, parallel)
end

"""
    dc_voltage_angles(net::DCAngleNetwork, flows, n_bus) -> Matrix{Float64}

Bus voltage angles (rad, bus × step) of a solved DC flow; `flows[ℓ]` holds
the MW of branch ℓ at each step. Along a branch in service from bus i to bus
j, `θ_j = θ_i - flow / susceptance`. Every island starts from 0 at its
reference: the slack bus in its island, the lowest-numbered bus in any other
(an isolated bus is an island). Kirchhoff's voltage law makes the angle of a
bus the same along any path, so the spanning tree used does not matter.
"""
function dc_voltage_angles(net::DCAngleNetwork, flows::Vector{Vector{Float64}}, n_bus::Int)
    θ = zeros(n_bus, length(net.step_pattern))
    for (p, in_service) in enumerate(net.patterns)
        steps = findall(==(p), net.step_pattern)
        isempty(steps) && continue
        adj = [Tuple{Int, Int}[] for _ in 1:n_bus]
        for (ℓ, (i, j)) in enumerate(net.lines)
            in_service[ℓ] || continue
            push!(adj[i], (j, ℓ))
            push!(adj[j], (i, ℓ))
        end
        # Spanning forest in visiting order: (bus, parent, branch, sign of
        # the branch's flow in the angle drop from the parent)
        seen = falses(n_bus)
        order = Tuple{Int, Int, Int, Float64}[]
        for root in vcat(net.slack, 1:n_bus)
            seen[root] && continue
            seen[root] = true
            queue = [root]
            head = 1
            while head <= length(queue)
                u = queue[head]
                head += 1
                for (v, ℓ) in adj[u]
                    seen[v] && continue
                    seen[v] = true
                    push!(order, (v, u, ℓ, net.lines[ℓ][1] == u ? -1.0 : 1.0))
                    push!(queue, v)
                end
            end
        end
        for t in steps, (v, u, ℓ, sgn) in order
            θ[v, t] = θ[u, t] + sgn * flows[ℓ][t] / net.susceptance[ℓ]
        end
    end
    return θ
end

"""
    add_dc_constraints!(model, transmission::TransmissionDC, vars, input)

Add DC power flow constraints to JuMP model.
- KCL at each bus (power balance with transmission flows)
- KVL around each independent cycle of the existing branches in service,
  as PyPSA writes it (Hörsch et al. 2018): the model has no voltage angles,
  which `dc_voltage_angles` computes from the flows of a solved model
- A candidate corridor (`expandable_lines`, below 0.1 MW) is a link: KCL
  and its built capacity only

Power flow variables are created per physical line (supports parallel lines).
Bus demand is derived from the parent node's demand scaled by demand_fraction.
"""
function add_dc_constraints!(model, transmission::TransmissionDC,
                             vars::PowerSystemVariables, input;
                             extra_injections_fn::Union{Nothing, Function} = nothing,
                             expandable_lines::Set{Int} = Set{Int}(),
                             expansion_max::AbstractDict{Int, Float64} = Dict{Int, Float64}())
    sfx = name_suffix(input)
    n_bus = transmission.num_buses
    n_line = length(transmission.lines)
    hours = input.temporal.hours
    slack = transmission.slack_bus

    # Create power flow variables per physical line
    pf_by_line = Vector{Vector{VariableRef}}(undef, n_line)
    for (ℓ, (i, j)) in enumerate(transmission.lines)
        pf_by_line[ℓ] = @variable(model, [1:hours], base_name="pf_$(ℓ)_$(i)_$(j)$(sfx)")
    end
    vars.power_flow_by_line = pf_by_line

    # Bus pair → every branch between it (parallel lines, transformers), for
    # pair flows (results, custom constraints) that sum all of them
    for (ℓ, (i, j)) in enumerate(transmission.lines)
        push!(get!(vars.pair_lines, (i, j), Int[]), ℓ)
    end

    n_gen = length(input.generators)
    n_bat = length(input.batteries)
    n_node = input.network.num_nodes
    b2n = input.network.bus_to_node

    # PWL loss model: pre-allocate storage for per-line per-timestep loss variables
    has_pwl = transmission.pwl_losses !== nothing
    pwl = transmission.pwl_losses  # may be nothing
    pwl_loss_by_line = has_pwl ?
        [Vector{VariableRef}(undef, hours) for _ in 1:n_line] : nothing
    vars.line_losses = pwl_loss_by_line

    shift_net = demand_shift_net(vars)

    # Kirchhoff's voltage law holds on the existing branches in service at
    # each step (`branches_in_service`; a candidate corridor is a link), with
    # one cycle basis per distinct set of them
    s_base = input.network.s_base
    carries, patterns, step_pattern =
        branches_in_service(transmission, input, hours, expandable_lines)
    pattern_cycles = [kvl_cycle_basis(n_bus, transmission.lines, p) for p in patterns]
    kvl_x = [KVL_SCALE * flow_reactance(transmission, ℓ) / s_base for ℓ in 1:n_line]
    vars.angle_network = DCAngleNetwork(transmission.lines,
        [s_base / flow_reactance(transmission, ℓ) for ℓ in 1:n_line],
        slack, patterns, step_pattern)

    # Every lossy line-step is registered for the exact-loss repair
    # (`optimize_exact_losses!`), each time step of this call as one group
    loss_repair = has_pwl ? pwl_loss_repair!(model) : nothing
    group0 = has_pwl ? loss_repair.n_groups : 0
    has_pwl && (loss_repair.n_groups += hours)

    for t in 1:hours
        # PWL loss: create direction decomposition + segment variables for each line
        if has_pwl
            for ℓ in 1:n_line
                g_l = pwl.conductances[ℓ]
                cap_ℓ = transmission.line_capacities[ℓ]
                if g_l <= 0 || (cap_ℓ < BRANCH_MIN_MW && !(ℓ in expandable_lines))  # lossless or negligible capacity
                    # Lossless line: loss = 0
                    ploss = @variable(model, lower_bound=0, upper_bound=0,
                        base_name="ploss_$(ℓ)_$(t)$(sfx)")
                    pwl_loss_by_line[ℓ][t] = ploss
                    continue
                end

                # Direction decomposition: pf = f_pos - f_neg
                f_pos = @variable(model, lower_bound=0,
                    base_name="fpos_$(ℓ)_$(t)$(sfx)")
                f_neg = @variable(model, lower_bound=0,
                    base_name="fneg_$(ℓ)_$(t)$(sfx)")
                @constraint(model, pf_by_line[ℓ][t] == f_pos - f_neg,
                            base_name = "loss_split_l$(ℓ)_t$(t)$(sfx)")

                # Incremental segment variables with PWL loss accumulation.
                # Segments span the base capacity; on a line that investment can
                # expand, the last one also spans the MW that can be built
                # (`expansion_max`), or is left open when that has no limit.
                # An open segment in both directions lets f_pos and f_neg grow
                # together: Cuba's masters had one on every line (round 36),
                # and barrier iterates ran to 10⁶ MW and ended NUMERICAL_ERROR.
                loss_expr = AffExpr(0.0)
                fpos_sum = AffExpr(0.0)
                fneg_sum = AffExpr(0.0)
                widths = copy(pwl.segment_widths[ℓ])
                N = length(widths)          # segments of this line
                dps = Vector{VariableRef}(undef, N)
                dns = Vector{VariableRef}(undef, N)
                extra = ℓ in expandable_lines ? get(expansion_max, ℓ, Inf) : 0.0
                open_last = !isfinite(extra)
                open_last || (widths[N] += extra)
                for k in 1:N
                    w = widths[k]
                    m = pwl.slopes[ℓ][k]
                    dp = @variable(model, lower_bound=0,
                        base_name="dp_$(ℓ)_$(k)_$(t)$(sfx)")
                    dn = @variable(model, lower_bound=0,
                        base_name="dn_$(ℓ)_$(k)_$(t)$(sfx)")
                    if k < N || !open_last
                        set_upper_bound(dp, w)
                        set_upper_bound(dn, w)
                    end
                    dps[k] = dp
                    dns[k] = dn
                    add_to_expression!(fpos_sum, dp)
                    add_to_expression!(fneg_sum, dn)
                    add_to_expression!(loss_expr, m, dp)
                    add_to_expression!(loss_expr, m, dn)
                end
                @constraint(model, f_pos == fpos_sum, base_name = "loss_sum_pos_l$(ℓ)_t$(t)$(sfx)")
                @constraint(model, f_neg == fneg_sum, base_name = "loss_sum_neg_l$(ℓ)_t$(t)$(sfx)")

                # Store loss variable for KCL half-loss split
                ploss = @variable(model, lower_bound=0,
                    base_name="ploss_$(ℓ)_$(t)$(sfx)")
                loss_con = @constraint(model, ploss == loss_expr,
                                       base_name = "loss_pwl_l$(ℓ)_t$(t)$(sfx)")
                pwl_loss_by_line[ℓ][t] = ploss
                push!(loss_repair.blocks, LossBlock(loss_con, ploss, pf_by_line[ℓ][t],
                    dps, dns, widths, pwl.slopes[ℓ], open_last,
                    group0 + t, 0, 0.0, 0, 0, 0))
            end
        end

        # 2. KCL at each bus
        for i in 1:n_bus
            # Node index and bus role (drives how demand-side terms are handled)
            ni = b2n[i]
            bus_role = input.network.buses[i].role
            is_load_bus = bus_role == "load" || bus_role == "mixed"
            # Connection buses carry no demand: their KCL is pure flow balance
            # (gen ± bat ± converters + extra = Σ flows). All node-level demand
            # variables (load_shed, EV, rooftop) are skipped because
            # they are scaled by demand_fraction which is 0 for connection buses.
            bus_df = is_load_bus ? input.network.buses[i].demand_fraction : 0.0

            # Generation at bus (sparse: only generators with capacity at this bus)
            gen_sum = @expression(model,
                sum(vars.gen_output[g, i, t] for g in vars.gens_at_bus[i]; init=AffExpr(0.0))
            )

            # Battery discharge and charge separately (sparse: only batteries at this bus)
            bat_discharge = @expression(model,
                sum(vars.bat_discharge[b, i, t] for b in vars.bats_at_bus[i]; init=AffExpr(0.0))
            )

            bat_charge_sum = @expression(model,
                sum(vars.bat_charge[b, i, t] for b in vars.bats_at_bus[i]; init=AffExpr(0.0))
            )

            # EV V2G (supply side) and charging (demand side)
            # Node-level variables scaled by demand_fraction (same as load_shed)
            ev_v2g_term = if vars.ev_v2g !== nothing
                vars.ev_v2g[ni, t] * bus_df
            else
                AffExpr(0.0)
            end

            ev_charging_term = if vars.ev_charging !== nothing
                vars.ev_charging[ni, t] * bus_df
            else
                AffExpr(0.0)
            end

            # Electrolyzer power (demand side)
            electrolyzer_term = if vars.electrolyzer_power !== nothing
                electrolyzer_load(vars, i, t)
            else
                AffExpr(0.0)
            end

            # AC/DC converter injection at bus i (from_node/to_node are bus indices)
            acdc_term = AffExpr(0.0)
            if vars.acdc_rectify !== nothing && vars.acdc_invert !== nothing
                for (c_idx, conv) in enumerate(input.network.acdc_converters)
                    if conv.from_node == i  # AC side: loses rectified, gains inverted
                        add_to_expression!(acdc_term,
                            -1.0, vars.acdc_rectify[c_idx, t])
                        add_to_expression!(acdc_term,
                            conv.efficiency_invert, vars.acdc_invert[c_idx, t])
                    elseif conv.to_node == i  # DC side: gains rectified, loses inverted
                        add_to_expression!(acdc_term,
                            conv.efficiency_rectify, vars.acdc_rectify[c_idx, t])
                        add_to_expression!(acdc_term,
                            -1.0, vars.acdc_invert[c_idx, t])
                    end
                end
            end

            # Frequency converter injection at bus i (from_node/to_node are bus indices)
            freq_term = AffExpr(0.0)
            if vars.freq_flow_a_to_b !== nothing && vars.freq_flow_b_to_a !== nothing
                for (c_idx, conv) in enumerate(input.network.freq_converters)
                    if conv.from_node == i  # A side: loses a→b, gains b→a
                        add_to_expression!(freq_term,
                            -1.0, vars.freq_flow_a_to_b[c_idx, t])
                        add_to_expression!(freq_term,
                            conv.efficiency_b_to_a, vars.freq_flow_b_to_a[c_idx, t])
                    elseif conv.to_node == i  # B side: gains a→b, loses b→a
                        add_to_expression!(freq_term,
                            conv.efficiency_a_to_b, vars.freq_flow_a_to_b[c_idx, t])
                        add_to_expression!(freq_term,
                            -1.0, vars.freq_flow_b_to_a[c_idx, t])
                    end
                end
            end

            # Bus demand from parent node scaled by demand_fraction.
            # Connection buses (bus_df = 0) contribute zero to the demand term.
            bus_demand = input.demand[t, input.network.bus_to_node[i]] * bus_df

            # Cap load shedding at the demand actually sitting on this bus.
            # ``load_shed`` enters the KCL below on the SUPPLY side, so with
            # only its ``>= 0`` declaration it is unbounded above and the
            # solver can use it as a virtual generator: shed far more than a
            # bus consumes and export the surplus over the network. Japan:
            # 1 504 MW "shed" at a 33 MW bus, and 66 % of the reported load
            # shedding was this artefact rather than real unserved load, which
            # also displaced real dispatch. The single-bus balance
            # (``add_demand_constraints!``) and the AC-OPF path both bound it;
            # the DC-OPF path — the default for every UC run — did not.
            # Connection buses (bus_df = 0) get the bound at 0, which is the
            # same rule: nothing to leave unserved where there is no load.
            @constraint(model,
                vars.load_shed[i, t] <= max(bus_demand, 0.0),
                base_name = "max_load_shed_dc_b$(i)_t$(t)$(sfx)")

            # Reservoir pump power (demand side — pumping consumes electricity)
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

            rooftop_gen_term = if hasproperty(input, :rooftop_generation) && input.rooftop_generation !== nothing
                input.rooftop_generation[t, ni] * bus_df
            else
                0.0
            end

            # Rooftop curtailment term (node-level, scaled by demand_fraction)
            rooftop_curt_term = if vars.rooftop_curtailment !== nothing
                vars.rooftop_curtailment[ni, t] * bus_df
            else
                AffExpr(0.0)
            end

            # Extra injection terms from caller (master: tech_output, bat_tech, sectoral_lol)
            extra_term = if extra_injections_fn !== nothing
                extra_injections_fn(i, t)
            else
                AffExpr(0.0)
            end

            # Demand moved into this step by demand shifting (net, may be < 0)
            shift_term = haskey(shift_net, (ni, t)) ? shift_net[(ni, t)] * bus_df : AffExpr(0.0)

            # Net injection: LHS - RHS
            # LHS: gen + bat_discharge + EV_V2G + load_shed + rooftop_gen + converter_injections + extra
            # RHS: bus_demand + shifted demand + electrolyzer + bat_charge + reservoir_pump + EV_charging + rooftop_curt
            # Reserves are headroom (add_reserve_constraints!), not energy, so not in KCL.
            # Node-level variables (load_shed, EV, shifts) scaled by demand_fraction for bus-level KCL
            net_inj = @expression(model,
                gen_sum + bat_discharge + ev_v2g_term + vars.load_shed[i, t] +
                rooftop_gen_term + acdc_term + freq_term + extra_term -
                bus_demand - shift_term - electrolyzer_term - bat_charge_sum - reservoir_pump_term -
                ev_charging_term - rooftop_curt_term
            )

            # Sum of flows using incidence matrix (per physical line)
            # With losses (PWL or linear segments, see with_loss_model):
            #   net_inj = Σ_l (K[i,l] × pf[l,t] + 0.5 × |K[i,l]| × loss[l,t])
            flow_sum = AffExpr(0.0)
            for ℓ in 1:n_line
                coeff = transmission.incidence_matrix[i, ℓ]
                if abs(coeff) < 1e-10
                    continue
                end

                if has_pwl
                    # PWL model: flow + half-loss allocated at each endpoint
                    # Sign: +0.5 because losses INCREASE power extracted from bus
                    # (bus must supply midpoint flow + its half of losses)
                    # net_inj_i = Σ_l [K[i,l]*pf + 0.5*|K[i,l]|*ploss]
                    add_to_expression!(flow_sum, coeff, pf_by_line[ℓ][t])
                    add_to_expression!(flow_sum, 0.5 * abs(coeff), pwl_loss_by_line[ℓ][t])
                else
                    add_to_expression!(flow_sum, coeff, pf_by_line[ℓ][t])
                end
            end

            con = @constraint(model, net_inj == flow_sum, base_name = "kcl_b$(i)_t$(t)$(sfx)")

            # Store constraint reference for dual extraction
            if vars.balance_constraints !== nothing
                vars.balance_constraints[(i, t)] = con
            end

            # (Rooftop curtailment limit and max load shed are now per-node, added below)
        end

        # ── Per-node constraints (outside bus loop) ──
        for ni in 1:n_node
            # Rooftop curtailment cannot exceed available rooftop generation at node
            if vars.rooftop_curtailment !== nothing && hasproperty(input, :rooftop_generation) && input.rooftop_generation !== nothing
                @constraint(model,
                    vars.rooftop_curtailment[ni, t] <= input.rooftop_generation[t, ni],
                    base_name = "rooftop_curt_limit_dc_n$(ni)_t$(t)$(sfx)")
            end

        end

        # NOTE: the per-bus load_shed bound lives in the KCL loop above
        # (``max_load_shed_dc_b*``), where it caps every bus at its OWN
        # demand. The zero-demand case this block used to handle separately
        # is that same bound evaluated at 0, so it is no longer repeated here.

        # 3. Kirchhoff's voltage law: around every cycle of the branches in
        # service, the flows weighted by the reactances add up to zero (the
        # voltage angle is the same along any path between two buses)
        for (c, cycle) in enumerate(pattern_cycles[step_pattern[t]])
            @constraint(model,
                sum(sgn * kvl_x[ℓ] * pf_by_line[ℓ][t] for (ℓ, sgn) in cycle) == 0,
                base_name = "kvl_$(c)_$(t)$(sfx)")
        end
        # A branch of negligible capacity adds rows without meaningful
        # transfer: its flow is fixed to 0, unless investment can expand it
        # (a candidate corridor starts at 0 MW and carries what is built)
        for ℓ in 1:n_line
            carries[ℓ] && continue
            @constraint(model, pf_by_line[ℓ][t] == 0,
                base_name = "flow_zero_$(ℓ)_$(t)$(sfx)")
        end

        # NOTE: the DC model has no limit on the angle difference across a
        # branch. With flow = (S_base / x) Δθ such a limit caps the flow far
        # below the thermal rating of many branches, strands generation and
        # forces load shedding. The flows are limited by the capacities
        # (`add_line_capacity_constraints!`); angle and stability limits
        # belong to the ACOPF formulations (transmission_acopf.jl, gated by
        # max_angle_diff_rad < π).
    end
end

"""
    corridor_capacities(network) -> Dict{Tuple{Int, Int}, Float64}

MW between each pair of buses `(i, j)`, `i < j`, that a branch joins: the sum
of the branches of the network the models use (`TransmissionDC`), its lines
(or the links of the adjacency matrix when there is no line data) and its
transformers. A pair no branch joins has no entry.
"""
function corridor_capacities(network::NetworkConfig)
    capacities = Dict{Tuple{Int, Int}, Float64}()
    has_dc_network(network) || return capacities
    transmission = TransmissionDC(network)
    for (ℓ, (i, j)) in enumerate(transmission.lines)
        pair = minmax(i, j)
        capacities[pair] = get(capacities, pair, 0.0) + transmission.line_capacities[ℓ]
    end
    return capacities
end

"""
    corridor_build_shares(transmission, network) -> Vector{Float64}

Share of the MW built on its corridor that each branch receives. A corridor
is a pair of buses and what the master builds on it is one amount: it is
split among the corridor's lines in proportion to their capacity, equally
when they have none, as the dispatch and the later masters of a myopic run
receive it (`add_corridor_builds` in the runner). Added whole to each line,
a corridor of two parallel lines gained twice the MW it paid for.

A transformer beside a line receives nothing. On a pair of buses joined by
transformers only, they split the build by the same rule: each bus has its
node's transmission investment, so such a pair is a corridor, and the
runner raises the transformers' rating by what is built on it.
"""
function corridor_build_shares(transmission::TransmissionDC, network::NetworkConfig)
    n_branch = length(transmission.lines)
    # Transformer branches come after the lines (`TransmissionDC`)
    n_line = n_branch - count(t -> t.from_node != t.to_node, network.transformers)
    corridors = Dict{Tuple{Int, Int}, Vector{Int}}()
    for (ℓ, (i, j)) in enumerate(transmission.lines)
        push!(get!(corridors, minmax(i, j), Int[]), ℓ)
    end
    shares = zeros(n_branch)
    for branches in values(corridors)
        lines = filter(<=(n_line), branches)
        members = isempty(lines) ? branches : lines
        total = sum(transmission.line_capacities[ℓ] for ℓ in members)
        for ℓ in members
            shares[ℓ] = total > 0 ? transmission.line_capacities[ℓ] / total :
                        1 / length(members)
        end
    end
    return shares
end

"""
    branch_outage_factor(input, id, t) -> Float64

Scheduled-outage capacity factor (1.0 = none) of the line (`line_id`) or
transformer (name) `id` at step `t`, from `input.outage_masks`. Lightweight
NamedTuple inputs (master problem) carry no masks: always 1.0.
"""
function branch_outage_factor(input, id::AbstractString, t::Int)
    mask = branch_outage_mask(input, id)
    return mask === nothing ? 1.0 : mask[t]
end

"""
    branch_outage_mask(input, id)

The scheduled-outage factors of the line or transformer `id` over the steps
(see `branch_outage_factor`), or `nothing` when it has no outage scheduled.
"""
function branch_outage_mask(input, id::AbstractString)
    isempty(id) && return nothing
    masks = hasproperty(input, :outage_masks) ? input.outage_masks : nothing
    masks === nothing && return nothing
    for kind in ("line", "transformer")
        m = get(masks, kind, nothing)
        if m !== nothing && haskey(m, id)
            return m[id]
        end
    end
    return nothing
end

"""
    add_line_capacity_constraints!(model, transmission::TransmissionDC, vars, input)

Add thermal capacity limits for transmission lines (per physical line), scaled
by scheduled outages. The master passes its investment-augmented capacities in
`capacity_override`; the dispatch never builds lines.
"""
function add_line_capacity_constraints!(model, transmission::TransmissionDC,
                                        vars::PowerSystemVariables, input;
                                        capacity_override::Union{Dict{Int, Any}, Nothing} = nothing)
    sfx = name_suffix(input)
    hours = input.temporal.hours
    pf_by_line = vars.power_flow_by_line

    for ℓ in eachindex(transmission.lines)
        # Master: investment-augmented line capacity (AffExpr)
        total_cap = capacity_override !== nothing && haskey(capacity_override, ℓ) ?
            capacity_override[ℓ] : transmission.line_capacities[ℓ]
        for t in 1:hours
            # Bidirectional flow limits per physical line (× outage factor)
            om = branch_outage_factor(input, transmission.line_ids[ℓ], t)
            @constraint(model, pf_by_line[ℓ][t] <= total_cap * om,
                        base_name = "line_cap_pos_l$(ℓ)_t$(t)$(sfx)")
            @constraint(model, pf_by_line[ℓ][t] >= -total_cap * om,
                        base_name = "line_cap_neg_l$(ℓ)_t$(t)$(sfx)")
        end
    end

    # What the master builds on a branch raises the limits of its interfaces
    built = AffExpr[]
    if capacity_override !== nothing && !isempty(input.network.interfaces)
        built = [get(capacity_override, ℓ, transmission.line_capacities[ℓ]) -
                 transmission.line_capacities[ℓ] for ℓ in eachindex(transmission.lines)]
    end
    add_interface_constraints!(model, input.network, (ℓ, t) -> pf_by_line[ℓ][t], hours;
                               built, suffix = sfx)
end

"""
    interface_branches(network, interface) -> Vector{Tuple{Int, Float64}}

`(ℓ, sign)` of the interface's branches: `ℓ` their position in the network
the models build (`TransmissionDC`: lines, then transformers, without those
that join a bus to itself) and `sign` what turns their flow, counted from the
lower bus to the higher, into the interface's direction.
"""
function interface_branches(network::NetworkConfig, interface::TransmissionInterface)
    out = Tuple{Int, Float64}[]
    ℓ = 0
    for (branches, members) in ((network_lines(network), interface.lines),
                                (network.transformers, interface.transformers))
        direction = Dict(members)
        for (k, branch) in enumerate(branches)
            branch.from_node == branch.to_node && continue
            ℓ += 1
            haskey(direction, k) || continue
            push!(out, (ℓ, direction[k] * (branch.from_node < branch.to_node ? 1.0 : -1.0)))
        end
    end
    return out
end

"""
    add_interface_constraints!(model, network, flow, steps; built, suffix)

Keep the flow of each interface of the network (`TransmissionInterface`), the
sum of its branches' flows in its direction, between `-reverse_limit` and
`limit` in every step. `flow(ℓ, t)` is the flow (MW) of branch `ℓ` from its
lower bus to its higher one, and `built[ℓ]` the MW the master builds on it:
both limits grow with those of the interface's branches.
"""
function add_interface_constraints!(model, network::NetworkConfig, flow, steps::Int;
                                    built::Vector{AffExpr} = AffExpr[], suffix::String = "")
    for (k, interface) in enumerate(network.interfaces)
        branches = interface_branches(network, interface)
        isempty(branches) && continue
        room = AffExpr(0.0)
        isempty(built) || foreach(((ℓ, _),) -> add_to_expression!(room, built[ℓ]), branches)
        for t in 1:steps
            total = sum(sign * flow(ℓ, t) for (ℓ, sign) in branches)
            total isa Number && continue        # all out of service
            @constraint(model, total <= interface.limit + room,
                        base_name = "interface_max_i$(k)_t$(t)$(suffix)")
            @constraint(model, total >= -interface.reverse_limit - room,
                        base_name = "interface_min_i$(k)_t$(t)$(suffix)")
        end
    end
end

"""
    add_converter_constraints!(model, vars, input)

Add AC/DC converter and frequency converter variables and capacity constraints.
Variables:
- acdc_rectify[c, t] ≥ 0  (AC→DC power for converter c at hour t)
- acdc_invert[c, t] ≥ 0   (DC→AC power for converter c at hour t)
- freq_flow_a_to_b[c, t] ≥ 0  (A→B power for converter c at hour t)
- freq_flow_b_to_a[c, t] ≥ 0  (B→A power for converter c at hour t)

Constraints:
- Capacity: rectify + invert ≤ rated_power (per converter)
- Capacity: flow_a_to_b + flow_b_to_a ≤ rated_power (per converter)
- Minimum power (`min_power_mva` > 0, unit commitment dispatch only): binary
  `on` per direction and step (`acdc_on_rectify`/`acdc_on_invert`,
  `freq_on_a_to_b`/`freq_on_b_to_a`), at most one direction on, and
  `min_power_mva × on ≤ flow ≤ rated × on` in each direction. Economic
  dispatch and the master (LP) ignore `min_power_mva`.

KCL injection is handled in add_dc_constraints! (reads these variables).

`capacity_override` (master problem) maps `("acdc", c)` / `("freq", c)` to
the converter's capacity (an expression with the master's investment) in
place of `rated_power_mva`.
"""
function add_converter_constraints!(model, vars::PowerSystemVariables,
                                     input;
                                     capacity_override::Union{Nothing, AbstractDict} = nothing)
    sfx = name_suffix(input)
    hours = input.temporal.hours
    network = input.network
    rated(kind, c, conv) = capacity_override === nothing ? conv.rated_power_mva :
        get(capacity_override, (kind, c), conv.rated_power_mva)

    # Deterministic scheduled outages: converters are id-addressed by name
    # (name → hourly capacity factor in [0,1]; 1.0 = none).
    _om = hasproperty(input, :outage_masks) ? input.outage_masks : Dict{String, Any}()
    acdc_masks = get(_om, "acdc_converter", nothing)
    freq_masks = get(_om, "freq_converter", nothing)
    conv_om(masks, nm, t) = (masks === nothing || !haskey(masks, nm)) ? 1.0 : masks[nm][t]
    # Unit commitment dispatch: converters with a minimum power are on/off
    uc = capacity_override === nothing && vars.gen_startup !== nothing

    # --- AC/DC Converters ---
    n_acdc = length(network.acdc_converters)
    if n_acdc > 0
        acdc_rect = @variable(model, [1:n_acdc, 1:hours], lower_bound=0,
                              base_name="acdc_rectify$(sfx)")
        acdc_inv = @variable(model, [1:n_acdc, 1:hours], lower_bound=0,
                             base_name="acdc_invert$(sfx)")
        vars.acdc_rectify = acdc_rect
        vars.acdc_invert = acdc_inv

        for (c, conv) in enumerate(network.acdc_converters)
            for t in 1:hours
                # Mutual capacity: total through-power ≤ rated (× outage factor)
                @constraint(model,
                    acdc_rect[c, t] + acdc_inv[c, t] <=
                        rated("acdc", c, conv) * conv_om(acdc_masks, conv.name, t),
                    base_name = "acdc_cap_c$(c)_t$(t)$(sfx)")
            end
            uc && conv.min_power_mva > 0 && add_converter_commitment!(model,
                acdc_rect, acdc_inv, c, conv, hours,
                t -> rated("acdc", c, conv) * conv_om(acdc_masks, conv.name, t),
                "acdc_on_rectify", "acdc_on_invert"; suffix = sfx)
        end
    end

    # --- Frequency Converters ---
    n_freq = length(network.freq_converters)
    if n_freq > 0
        freq_ab = @variable(model, [1:n_freq, 1:hours], lower_bound=0,
                            base_name="freq_a_to_b$(sfx)")
        freq_ba = @variable(model, [1:n_freq, 1:hours], lower_bound=0,
                            base_name="freq_b_to_a$(sfx)")
        vars.freq_flow_a_to_b = freq_ab
        vars.freq_flow_b_to_a = freq_ba

        for (c, conv) in enumerate(network.freq_converters)
            for t in 1:hours
                @constraint(model,
                    freq_ab[c, t] + freq_ba[c, t] <=
                        rated("freq", c, conv) * conv_om(freq_masks, conv.name, t),
                    base_name = "freq_cap_c$(c)_t$(t)$(sfx)")
            end
            uc && conv.min_power_mva > 0 && add_converter_commitment!(model,
                freq_ab, freq_ba, c, conv, hours,
                t -> rated("freq", c, conv) * conv_om(freq_masks, conv.name, t),
                "freq_on_a_to_b", "freq_on_b_to_a"; suffix = sfx)
        end
    end
end

"""
    add_converter_commitment!(model, fwd, bwd, c, conv, hours, cap, fwd_name, bwd_name;
                              suffix="")

On/off commitment of converter `c` (`min_power_mva` > 0, unit commitment
dispatch): a binary per direction and step, at most one of them on, and each
direction's flow either 0 or between `min_power_mva` and `cap(t)` (rated
power × outage factor). The binaries are listed in
`model.ext[:converter_commitment]`, so the UC dual recovery fixes them with
the generators' commitment. The rows are `{kind}_one_way_c{c}_t{t}` (`kind`
the first word of `fwd_name`) and `{fwd_name|bwd_name}_{max|min}_c{c}_t{t}`, each
name ending in `suffix`.
"""
function add_converter_commitment!(model, fwd, bwd, c::Int, conv, hours::Int,
                                   cap::Function, fwd_name::String, bwd_name::String;
                                   suffix::String = "")
    on_f = @variable(model, [1:hours], Bin, base_name = "$(fwd_name)_c$(c)$(suffix)")
    on_b = @variable(model, [1:hours], Bin, base_name = "$(bwd_name)_c$(c)$(suffix)")
    kind = first(split(fwd_name, '_'))
    for t in 1:hours
        idx = "_c$(c)_t$(t)$(suffix)"
        @constraint(model, on_f[t] + on_b[t] <= 1, base_name = "$(kind)_one_way$(idx)")
        @constraint(model, fwd[c, t] <= cap(t) * on_f[t], base_name = "$(fwd_name)_max$(idx)")
        @constraint(model, bwd[c, t] <= cap(t) * on_b[t], base_name = "$(bwd_name)_max$(idx)")
        @constraint(model, fwd[c, t] >= conv.min_power_mva * on_f[t],
                    base_name = "$(fwd_name)_min$(idx)")
        @constraint(model, bwd[c, t] >= conv.min_power_mva * on_b[t],
                    base_name = "$(bwd_name)_min$(idx)")
    end
    append!(get!(model.ext, :converter_commitment, VariableRef[]), on_f, on_b)
    return nothing
end

"""
    add_converter_objective_terms(model, vars, input) -> AffExpr

Return objective cost expression for converter operations.
Cost = Σ variable_cost × (rectify + invert) for each converter and hour.
"""
function add_converter_objective_terms(vars::PowerSystemVariables, input)
    cost = AffExpr(0.0)
    hours = input.temporal.hours
    network = input.network

    # AC/DC converter variable costs
    if vars.acdc_rectify !== nothing && vars.acdc_invert !== nothing
        for (c, conv) in enumerate(network.acdc_converters)
            if conv.variable_cost > 0
                for t in 1:hours
                    add_to_expression!(cost, conv.variable_cost,
                                       vars.acdc_rectify[c, t])
                    add_to_expression!(cost, conv.variable_cost,
                                       vars.acdc_invert[c, t])
                end
            end
            # Standby losses as fixed cost per hour
            if conv.standby_losses_mw > 0
                # Simple linear proxy: add small cost term
                cost += conv.standby_losses_mw * hours * conv.variable_cost
            end
        end
    end

    # Frequency converter variable costs
    if vars.freq_flow_a_to_b !== nothing && vars.freq_flow_b_to_a !== nothing
        for (c, conv) in enumerate(network.freq_converters)
            if conv.variable_cost > 0
                for t in 1:hours
                    add_to_expression!(cost, conv.variable_cost,
                                       vars.freq_flow_a_to_b[c, t])
                    add_to_expression!(cost, conv.variable_cost,
                                       vars.freq_flow_b_to_a[c, t])
                end
            end
            if conv.standby_losses_mw > 0
                cost += conv.standby_losses_mw * hours * conv.variable_cost
            end
        end
    end

    return cost
end
