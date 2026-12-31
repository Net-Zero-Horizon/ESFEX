"""
ESFEX.jl - Power System Optimization Module

Main Julia module for the ESFEX power system optimization framework.
Provides JuMP-based optimization models for:
- PowerSystem: Operational dispatch and unit commitment
- MasterProblem: Capacity expansion planning
- PrimaryEnergy: Fuel supply chain optimization
- TransmissionDC: DC power flow using Kirchhoff formulation
"""
module ESFEX

using JuMP
using JuMP: VariableRef, AffExpr
using HiGHS
using Graphs
using LinearAlgebra
using SparseArrays
using Statistics: mean
import MathOptInterface as MOI
# Worker processes for the day subproblems of Benders (benders_processes.jl)
using Distributed: addprocs, rmprocs, remotecall, remotecall_eval,
    ProcessExitedException
import Distributed
using Serialization: serialize, deserialize

# Optional solver packages -- loaded on demand via `import`
# (using `import` avoids errors when packages are not installed)
const _SOLVER_MODULES = Dict{String, Any}()

# Mapping from solver name to (Julia package symbol, module symbol in Main)
const _SOLVER_PKG_MAP = Dict{String, Tuple{Symbol, String}}(
    "scip"     => (:SCIP,     "SCIP solver"),
    "xpress"   => (:Xpress,   "Xpress solver (requires license)"),
    "gurobi"   => (:Gurobi,   "Gurobi solver (requires license)"),
    "cplex"    => (:CPLEX,    "CPLEX solver (requires license)"),
    "cbc"      => (:Cbc,      "CBC solver"),
    "glpk"     => (:GLPK,     "GLPK solver"),
    "ipopt"    => (:Ipopt,    "Ipopt solver (required for ACOPF NLP)"),
    "clarabel" => (:Clarabel, "Clarabel solver (supports LP/SOCP/SDP for ACOPF)"),
    "scs"      => (:SCS,      "SCS solver (required for ACOPF SDP)"),
)

"""
    _load_solver_module(name) -> Module

Load and cache a solver module.  If the package was already imported at
top-level (e.g. from Python pre-import), use it directly — no @eval needed,
so no world-age issues on Julia 1.12+.  Falls back to @eval import when
the module has not been pre-imported.
"""
function _load_solver_module(name::String)
    if haskey(_SOLVER_MODULES, name)
        return _SOLVER_MODULES[name]
    end
    info = get(_SOLVER_PKG_MAP, name, nothing)
    info === nothing && error("Unknown solver: $name")
    pkg_sym, desc = info

    # Check if the package was pre-imported into Main (avoids world-age issues)
    if isdefined(Main, pkg_sym)
        mod = getfield(Main, pkg_sym)
        _SOLVER_MODULES[name] = mod
        return mod
    end

    # Fallback: @eval import (may trigger world-age issues from PythonCall)
    try
        @eval import $pkg_sym
        _SOLVER_MODULES[name] = @eval $pkg_sym
    catch e
        # Commercial/optional solvers go into ESFEX's solver environment;
        # the open ones ship with ESFEX, so a missing one means a broken
        # Julia environment.
        hint = name in ("gurobi", "cplex", "cbc") ?
            "Install with: esfex add-solver $name" :
            "It ships with ESFEX's Julia project: run Pkg.instantiate() on it (see the installation guide)"
        error("$desc requested but $(pkg_sym).jl is not installed. $hint")
    end
    return _SOLVER_MODULES[name]
end

function _get_solver_optimizer(name::String)
    name = lowercase(name)
    if name == "highs"
        return HiGHS.Optimizer
    elseif name in ("scip", "xpress", "gurobi", "cplex", "cbc", "glpk",
                     "ipopt", "scs")
        mod = _load_solver_module(name)
        return mod.Optimizer
    elseif name == "clarabel"
        mod = _load_solver_module(name)
        return mod.Optimizer{Float64}
    else
        error("Unknown solver: $name. Supported: highs, scip, xpress, gurobi, cplex, cbc, glpk, ipopt, clarabel, scs")
    end
end

# HiGHS from 1.16 on runs every solve of the process on one thread
# scheduler, sized by the first solve, and ends a solve that asks for another
# thread count OTHER_ERROR ("the scheduler has already been initialized").
# A process can mix counts (Benders' single-threaded subproblems, runs with
# other settings): the scheduler is reset when the count changes.
const _HIGHS_SCHEDULER_THREADS = Ref{Int}(-1)

"""
    sync_highs_threads!(model)

Before a solve with HiGHS: when the model asks for another thread count
than the solve before it, reset HiGHS's thread scheduler. Other solvers,
and a model without an optimizer, are left alone.
"""
function sync_highs_threads!(model::JuMP.Model)
    name = try
        JuMP.solver_name(model)
    catch
        return
    end
    name == "HiGHS" || return
    threads = Int(JuMP.get_attribute(model, "threads"))
    if threads != _HIGHS_SCHEDULER_THREADS[]
        # The first time too: a solve outside ESFEX may have sized it
        HiGHS.Highs_resetGlobalScheduler(1)
        _HIGHS_SCHEDULER_THREADS[] = threads
    end
    return
end

# The optimize hook of a model ESFEX builds (`solver_model`). The hook of
# quadratic line losses (`optimize_line_losses!`) replaces it, syncs too and
# adds the SCOPF's limits and the master's line limits in each of its solves
function optimize_synced!(model; kwargs...)
    sync_highs_threads!(model)
    return optimize_on_demand!(model) do
        optimize_contingencies!(model; kwargs...) do
            JuMP.optimize!(model; ignore_optimize_hook = true, kwargs...)
        end
    end
end

# Solvers whose native problem form is the one ESFEX writes for a DC model:
# scalar linear constraints (=, ≤, ≥, ranges), variable bounds, integrality.
const _LP_FORM_SOLVERS = ("highs", "glpk", "gurobi", "cplex", "xpress", "scip", "cbc")

"""
    needs_bridges(solver_name, power_flow_mode = "dcopf") -> Bool

Whether a model needs MathOptInterface's bridges: reformulations into a form
the solver accepts. The DC formulations (`dcopf`, `dcopf_ac_verify`, and the
master, which is always DC) are written in the native form of the LP/MIP
solvers, so they need none, and are built without them: a construct a solver
does not take natively then fails when it is added, instead of being
reformulated without notice. The bridge layer also passed the model to the
solver row by row instead of in one piece; with JuMP 1.30, MOI 1.51 and
HiGHS.jl 1.23 that copy grew with the square of the model (32 s for a week
of one case, 130 s for two). The AC formulations keep them, and so does any
solver outside the LP/MIP list: Clarabel and SCS take only cones, so the
linear constraints reach them through bridges, and the cones of the conic
relaxations are not native to every solver they run on.
"""
function needs_bridges(solver_name::AbstractString,
                       power_flow_mode::AbstractString = "dcopf")
    dc = power_flow_mode in ("dcopf", "dcopf_ac_verify")
    return !(dc && lowercase(solver_name) in _LP_FORM_SOLVERS)
end

"""
    solver_model(optimizer; add_bridges = true) -> Model

A JuMP model whose every `optimize!` first syncs HiGHS's thread scheduler
(`sync_highs_threads!`). `add_bridges = false` builds it without the bridge
layer (see [`needs_bridges`](@ref)).
"""
function solver_model(optimizer; add_bridges::Bool = true)
    model = Model(optimizer; add_bridges = add_bridges)
    JuMP.set_optimize_hook(model, optimize_synced!)
    return model
end

# Include type definitions first (depends on JuMP and MOI imports above)
include("types.jl")

# Units, bounds and constants of the problem Clarabel gets
include("conic_scaling.jl")

# User-defined constraint registry + built-in declarative hook (additive;
# applied at the end of a model build). Must precede the builders that call it.
include("user_constraints.jl")

# Limits on one variable, as bounds where they hold no variable
include("limit_bounds.jl")

# Stored energy behind a battery's reserve, written where a solution lacks it
include("battery_reserve.jl")

# A model's solution read from its solver once, values kept by variable
include("solved_values.jl")

# Include model components
include("line_losses.jl")
include("transmission_dc.jl")
include("transmission_ac.jl")
include("transmission_acopf.jl")
include("power_system.jl")
include("contingency_limits.jl")   # post-contingency limits of the SCOPF
include("line_limits.jl")   # line limits of the master, written when a flow passes them
include("primary_energy.jl")
include("committed_steps.jl")
include("master_problem.jl")
include("master_fuel.jl")   # fuel block of the master (#89)
include("master_diagnostics.jl")   # binding constraints, duals, paid slacks
include("benders.jl")
include("mga.jl")
include("electrolyzer.jl")
include("dcopf_benchmark.jl")
include("acopf_benchmark.jl")
include("log_forwarding.jl")   # Julia logs → the Python logger
include("benders_processes.jl")   # Benders day subproblems in worker processes

# =============================================================================
# Exports
# =============================================================================

# Configuration types
export NetworkConfig, TransmissionInterface, GeneratorConfig, BatteryConfig, BusData
export UnitProfile
export write_debug_model
export TechnologyConfig, BatteryTechnologyConfig
export CostSegment, CO2BudgetGroup
export TransmissionLineData, TransformerData
export ACDCConverterData, FrequencyConverterData
export TemporalConfig, PenaltyConfig, TargetConfig, SolverSettings

# Main types
export PowerSystemInput, PowerSystemVariables, PowerSystemResult

# TransmissionDC functions
export TransmissionDC, build_incidence_matrix
export add_dc_constraints!, add_line_capacity_constraints!, add_interface_constraints!
export add_converter_constraints!, add_converter_objective_terms

# TransmissionAC functions (Newton-Raphson verification)
export ACPowerFlowConfig, ACPowerFlowResult
export build_ybus, classify_buses, solve_ac_power_flow
export calculate_line_flows, run_ac_power_flow
export GuiACPowerFlowInput, solve_gui_ac_power_flow

# ACOPF formulations (SOC, QC, SDP, Polar NLP, Rectangular NLP)
export ACOPFFormulation, SOCFormulation, QCFormulation, SDPFormulation
export PolarNLPFormulation, RectNLPFormulation
export ACOPFNetwork, ACOPFBranch, ACOPFVariables
export parse_acopf_formulation, setup_acopf!
export build_acopf_variables!, add_acopf_voltage_constraints!
export add_acopf_power_balance!, add_acopf_line_limits!
export extract_acopf_voltages, extract_acopf_reactive_gen

# PowerSystem functions
export create_power_system, build_variables!, build_objective!
export add_demand_constraints!, add_generator_constraints!
export add_battery_constraints!, add_reserve_constraints!
export add_inertia_constraints!
export add_curtailment_constraints!, add_renewable_constraint!, add_co2_constraint!
export extract_solution
export recover_uc_duals_via_copy
export compute_n1_security_cost!
export add_operating_budget!

# EV types
export EVConfig, EVVariables, EVResult

# Electrolyzer types and functions
export ElectrolyzerConfig, ElectrolyzerVariables, ElectrolyzerResult
export build_electrolyzer_variables!, add_electrolyzer_constraints!
export get_electrolyzer_objective_terms, extract_electrolyzer_solution

# Primary Energy types and functions
export FuelConfig, FuelInvestment, FuelInfrastructureConfig, NonElectricDemandConfig
export FuelRouteParams, TransportRoute
export PrimaryEnergyInput, PrimaryEnergyVariables, PrimaryEnergyResult
export create_primary_energy_model, create_temporal_mapping
export build_primary_energy_variables!, add_primary_energy_constraints!
export get_primary_energy_objective_terms, extract_primary_energy_solution
export couple_primary_energy_to_power_system!, in_transit_arrivals, period_quota_carry
export final_storage_levels, pe_node_roles, pe_generator_nodes, PENodeRoles

# Master Problem types and functions
export SystemNodeRange, NodeData
export MasterProblemInput, MasterProblemVariables, MasterProblemResult
export create_master_problem, build_master_variables!
export add_investment_constraints!, add_budget_constraints!
export add_retirement_cascade_constraints!, add_re_target_constraints!
export add_re_growth_cap!, define_re_share!
export add_capacity_adequacy_constraints!
export build_master_objective!, extract_master_solution, optimize_master!, optimize_dispatch!,
       line_loss_totals

# Fuel block of the master (#89)
export MasterFuelInput, MasterFuelVariables, add_master_fuel_day!
export extract_master_fuel_solution, master_fuel_keys

# Binding constraints, duals and paid slacks of a solved master
export master_diagnostics, master_paid_slacks

# Benders decomposition (optional master-problem solver)
export BendersResult, run_benders_decomposition
export extract_master_solution_from_benders
export calculate_target_ratios, select_representative_days
export representative_day_offsets, representative_day_ratios, select_matching_days,
       master_rep_day_offsets, master_rep_days, re_cap_exemption,
       critical_day_plan, nearest_modelled_day, representative_day_weights, master_day_plan,
       master_storage_firm_hours
export build_cumulative_capacity_expressions

# Representative Days Validation (CRITICAL for correct RE investment)
export create_day_ps_vars!, add_day_operational_constraints!
export calculate_day_operational_cost_tsam, add_representative_days_validation!

# Stochastic Programming types and functions
export ScenarioMultipliers, Scenario, StochasticMasterInput
export create_stochastic_master_problem
export scenario_master_input, build_stochastic_objective!

# NPV Iteration and Retirement
export UnitNPV, NPVIterationResult, UnitOperation, RetiredUnit
export calculate_unit_npv, get_units_with_negative_npv, unit_npvs
export extract_unit_operation, retire_units, solve_with_npv_iteration, npv_round_reference_cost

# MGA / SPORES
export MGAResult
export run_mga_spores, hsj_elements, hsj_weights
export run_spores
export set_min_build_objective!, set_capacity_scores_objective!
export SporesElement, spores_elements, spores_capacities, spores_scores

export build_investment_cost_expression

# Diagnostics and Export
export diagnose_infeasibility, log_solution_summary
export export_solution_to_dict

# Utility functions
export create_optimizer

# =============================================================================
# Utility Functions
# =============================================================================

"""
    create_optimizer(; solver_name="highs", threads=4, time_limit=3600, gap=0.01, verbose=false)

Create a configured optimizer with specified parameters.

# Arguments
- `solver_name::String="highs"`: Solver name (highs, scip, xpress, gurobi, cplex, cbc, glpk)
- `threads::Int=4`: Number of solver threads
- `time_limit::Float64=3600.0`: Maximum solve time in seconds; 0 (or less,
  or `Inf`) sets no limit (`solver.time_limit: 0`)
- `gap::Float64=0.01`: MIP optimality gap tolerance
- `verbose::Bool=false`: Enable solver output

# Returns
- Configured optimizer for use with JuMP Model
"""
const HIGHS_OPTIONS_KNOWN = Dict{String, Bool}()

"""
    highs_has_option(name) -> Bool

Whether the HiGHS library in use has the option `name` (HiPO's `hipo_system`
came with HiGHS 1.12, `pdlp_scaling_mode` after it).
"""
highs_has_option(name::String) = get!(HIGHS_OPTIONS_KNOWN, name) do
    probe = HiGHS.Optimizer()
    MOI.set(probe, MOI.Silent(), true)    # HiGHS logs an error for an unknown name
    MOI.supports(probe, MOI.RawOptimizerAttribute(name))
end

function create_optimizer(; solver_name::String="highs", threads::Int=4,
                          time_limit::Float64=3600.0,
                          gap::Float64=0.01, verbose::Bool=false,
                          solver_options::Dict{String, Any}=Dict{String, Any}())
    name = lowercase(solver_name)
    OptimizerType = _get_solver_optimizer(name)
    # No time limit: the attribute is left at the solver's default (none)
    limited = has_time_limit(time_limit)

    if name == "highs"
        # Base attributes
        attrs = Pair{String,Any}[
            "threads" => threads,
            "mip_rel_gap" => gap,
            "output_flag" => verbose,
        ]
        limited && push!(attrs, "time_limit" => time_limit)
        # Apply user-provided solver_options (override defaults)
        for (k, v) in solver_options
            # HiGHS before 1.12 has no HiPO: its interior point is IPX, and
            # the Newton system of HiPO is not an option it knows. An older
            # PDLP has no scaling mode either
            string(k) in ("hipo_system", "pdlp_scaling_mode") &&
                !highs_has_option(string(k)) && continue
            push!(attrs, string(k) => v)
        end
        # LP algorithm: when the user does not pin "solver", let HiGHS choose
        # automatically (its default). The previous forced "solver"=>"simplex"
        # default was a stale workaround for an ill-conditioned DCOPF
        # formulation that has since been corrected — it also pinned HiGHS to
        # its single-threaded simplex regardless of the configured thread count.
        # Crossover off only when the user EXPLICITLY pins simplex: crossover
        # on an already-simplex-solved basis triggers spurious "Dual simplex
        # ratio test" failures.
        if get(solver_options, "solver", "") == "simplex"
            push!(attrs, "run_crossover" => "off")
        end
        return optimizer_with_attributes(OptimizerType, attrs...)
    elseif name == "scip"
        attrs = Pair{String,Any}[
            "limits/gap" => gap,
            "display/verblevel" => (verbose ? 4 : 0),
            # Thread count for SCIP's concurrent solver. Note: SCIP's default
            # LP relaxation solver (SoPlex) is single-threaded, so this only
            # takes effect when SCIP runs in concurrent mode.
            "parallel/maxnthreads" => threads,
        ]
        limited && push!(attrs, "limits/time" => time_limit)
        for (k, v) in solver_options
            push!(attrs, string(k) => v)
        end
        return optimizer_with_attributes(OptimizerType, attrs...)
    elseif name == "xpress"
        attrs = Pair{String,Any}[
            "THREADS" => threads,
            "MIPRELSTOP" => gap,
            "OUTPUTLOG" => (verbose ? 1 : 0),
        ]
        # At least 1 s: Xpress reads MAXTIME 0 as no limit
        limited && push!(attrs, "MAXTIME" => max(round(Int, time_limit), 1))
        for (k, v) in solver_options
            push!(attrs, string(k) => v)
        end
        return optimizer_with_attributes(OptimizerType, attrs...)
    elseif name == "gurobi"
        attrs = Pair{String,Any}[
            "Threads" => threads,
            "MIPGap" => gap,
            "OutputFlag" => (verbose ? 1 : 0),
        ]
        limited && push!(attrs, "TimeLimit" => time_limit)
        for (k, v) in solver_options
            push!(attrs, string(k) => v)
        end
        return optimizer_with_attributes(OptimizerType, attrs...)
    elseif name == "cplex"
        attrs = Pair{String,Any}[
            "CPXPARAM_Threads" => threads,
            "CPXPARAM_MIP_Tolerances_MIPGap" => gap,
        ]
        limited && push!(attrs, "CPXPARAM_TimeLimit" => time_limit)
        for (k, v) in solver_options
            push!(attrs, string(k) => v)
        end
        return optimizer_with_attributes(OptimizerType, attrs...)
    elseif name == "cbc"
        attrs = Pair{String,Any}[
            "threads" => threads,
            "ratioGap" => gap,
        ]
        limited && push!(attrs, "seconds" => time_limit)
        if !verbose
            push!(attrs, "logLevel" => 0)
        end
        for (k, v) in solver_options
            push!(attrs, string(k) => v)
        end
        return optimizer_with_attributes(OptimizerType, attrs...)
    elseif name == "glpk"
        attrs = Pair{String,Any}[
            "msg_lev" => (verbose ? 3 : 0),  # GLP_MSG_OFF=0, GLP_MSG_ALL=3
        ]
        # GLPK uses milliseconds
        limited && push!(attrs, "tm_lim" => max(round(Int, time_limit * 1000), 1))
        for (k, v) in solver_options
            push!(attrs, string(k) => v)
        end
        return optimizer_with_attributes(OptimizerType, attrs...)
    elseif name == "ipopt"
        attrs = Pair{String,Any}[
            "tol" => gap,
            "print_level" => (verbose ? 5 : 0),
        ]
        limited && push!(attrs, "max_cpu_time" => time_limit)
        for (k, v) in solver_options
            push!(attrs, string(k) => v)
        end
        return optimizer_with_attributes(OptimizerType, attrs...)
    elseif name == "clarabel"
        attrs = Pair{String,Any}[
            "verbose" => verbose,
        ]
        limited && push!(attrs, "time_limit" => time_limit)
        for (k, v) in solver_options
            push!(attrs, string(k) => v)
        end
        return optimizer_with_attributes(
            () -> ScaledConic(OptimizerType(), _dispatch_column_unit), attrs...)
    elseif name == "scs"
        attrs = Pair{String,Any}[
            "max_iters" => 100_000,
            "eps_abs" => 1e-6,
            "eps_rel" => 1e-6,
            "verbose" => (verbose ? 1 : 0),
        ]
        for (k, v) in solver_options
            push!(attrs, string(k) => v)
        end
        return optimizer_with_attributes(OptimizerType, attrs...)
    else
        error("Unsupported solver: $name")
    end
end

"""
    has_time_limit(time_limit) -> Bool

Whether `time_limit` (seconds) limits a solve: `solver.time_limit: 0` (or
less, or `Inf`) means no limit.
"""
has_time_limit(time_limit::Real) = time_limit > 0 && isfinite(time_limit)

"""
    capped_time_limit(time_limit, cap) -> Float64

The smaller of `time_limit` and `cap`; `cap` when `time_limit` sets no limit
(`has_time_limit`). For solves ESFEX limits below `solver.time_limit`.
"""
capped_time_limit(time_limit::Real, cap::Real) =
    Float64(has_time_limit(time_limit) ? min(time_limit, cap) : cap)

# The `version` line of this package's Project.toml. Read from the file: it
# holds too when the module is loaded from its source file (`include`), where
# `pkgversion` has no package to ask.
const ESFEX_VERSION = let project = joinpath(dirname(@__DIR__), "Project.toml")
    include_dependency(project)
    found = match(r"^version\s*=\s*\"([^\"]+)\""m, read(project, String))
    found === nothing && error("No version in $project")
    String(found.captures[1])
end

"""
    version()

The version of ESFEX.jl as a string: the `version` of its `Project.toml`,
which is the version of the Python package it ships with.
"""
version() = ESFEX_VERSION

export version

# DCOPF Benchmark
export solve_dcopf

# ACOPF Benchmark
export solve_acopf

# Julia logs → the Python logger
export CallbackLogger, set_log_callback, flush_log_queue

# The example case planned and dispatched while the package precompiles
include("precompile_workload.jl")

end # module ESFEX
