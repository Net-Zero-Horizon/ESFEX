# Julia API

Module: `ESFEX.jl`

## Module Structure

```julia
module ESFEX
    using JuMP, HiGHS, Graphs, LinearAlgebra, SparseArrays, Statistics
    import MathOptInterface as MOI

    include("types.jl")              # Core type definitions
    include("user_constraints.jl")   # User constraint registry and hooks
    include("limit_bounds.jl")       # Limits on one variable as bounds
    include("solved_values.jl")      # A model's solution read from its solver once
    include("transmission_dc.jl")    # DC power flow (KVL on cycles)
    include("transmission_ac.jl")    # AC power flow (Newton-Raphson verification)
    include("transmission_acopf.jl") # ACOPF relaxations and NLP formulations
    include("power_system.jl")       # Operational dispatch / unit commitment
    include("primary_energy.jl")     # Fuel supply chain optimization
    include("master_problem.jl")     # Capacity expansion (deterministic, multi-system, stochastic)
    include("benders.jl")            # Benders decomposition of the master problem
    include("benders_processes.jl")  # Benders day subproblems in worker processes
    include("mga.jl")                # MGA/SPORES near-optimal alternatives
    include("electrolyzer.jl")       # Hydrogen electrolyzer model
    include("dcopf_benchmark.jl")    # Benchmark helpers
    include("acopf_benchmark.jl")
    include("log_forwarding.jl")     # Julia log records → the Python logger
end
```

Optional solvers (SCIP, Xpress, Gurobi, CPLEX, CBC, GLPK, Ipopt, Clarabel, SCS) are loaded on demand by `create_optimizer`; HiGHS is always available.

The type blocks below list the main fields. `types.jl` is the reference for the full field lists.

---

## Key Types

### PowerSystemInput

Main input structure for operational dispatch. All vectors are indexed per-bus (or per-node if `num_buses == num_nodes`). Matrices are indexed as `[time, bus]`. Built with a keyword constructor `PowerSystemInput(; ...)` that supplies defaults for most fields.

```julia
struct PowerSystemInput
    name::String
    year::Int
    base_year::Int
    network::NetworkConfig
    generators::Vector{GeneratorConfig}
    batteries::Vector{BatteryConfig}
    demand::Matrix{Float64}                    # (hours x buses) in MW
    sectoral_demand::Dict{String, Matrix{Float64}}
    temporal::TemporalConfig
    # Penalty coefficients ($, as every monetary value)
    loss_of_load_penalty::Float64              # per MW of unserved energy
    loss_of_reserve_static::Float64            # per MW of static reserve shortfall
    loss_of_reserve_dynamic::Float64           # per MW of dynamic reserve shortfall
    co2_cost::Float64                          # per tonne CO2
    curtailment_cost::Float64                  # per MWh of spilled RE
    # Targets
    re_penetration_target::Float64             # RE penetration ratio (0-1)
    co2_budget::Float64                        # Annual CO2 budget (tonnes, Inf = unconstrained)
    inertia_limit::Float64                     # Minimum system inertia (GW*s)
    # Solver settings
    mode::String                               # "development", "economic_dispatch", "unit_commitment"
    solver_name::String                        # "highs", "gurobi", etc.
    threads::Int
    time_limit::Float64
    gap::Float64
    verbose::Bool
    solver_options::Dict{String, Any}
    # Optional subsystem configurations
    fuel_co2::Dict{String, Float64}
    ev_config::Union{EVConfig, Nothing}
    electrolyzers::Vector{ElectrolyzerConfig}   # keyword `electrolyzer_config` (one) still accepted
    # N-1 security
    n1_security_enabled::Bool
    n1_transmission_enabled::Bool
    n1_generation_enabled::Bool
    # Rolling-window boundary state (empty = none)
    generator_status_before::Array{Float64, 3}   # units online in the steps before the window [gen × bus × step]
    generator_output_prev::Dict{Int, Dict{Int, Float64}}
    reservoir_level_prev::Dict{Int, Dict{Int, Float64}}
    reservoir_level_end_min::Union{Nothing, Dict{Int, Dict{Int, Float64}}}   # MWh-eq, the mid-term schedule's level at the window's end (soft minimum); nothing = cyclic
    battery_soc_prev::Dict{Int, Dict{Int, Float64}}   # MWh
    battery_discharge_prev::Dict{Int, Dict{Int, Float64}}   # MW, for the battery ramp limits
    battery_charge_prev::Dict{Int, Dict{Int, Float64}}      # MW
    hours_per_year::Int
    power_flow_mode::String                    # "dcopf" (default) or "acopf_soc|qc|sdp|polar|rect"
    # Per-system CO2 budgets of a merged multi-system run; empty = one budget
    # over all nodes from co2_budget / co2_budget_violation_penalty
    co2_budget_groups::Vector{CO2BudgetGroup}  # CO2BudgetGroup(name, nodes, budget, violation_penalty)
    # RE target of each system of a merged multi-system run, in the order of
    # co2_budget_groups; empty = re_penetration_target over all nodes
    re_penetration_targets::Vector{Float64}
    # First and last step of each stretch the RE target is held over (the
    # year's mid-term run: the steps of each window); empty = the whole model
    re_target_ranges::Vector{Tuple{Int, Int}}
    # Penalties and fuel data that differ between the systems of a merged run,
    # per node; empty = the input's one value everywhere (node_penalty, node_fuel)
    node_data::NodeData
    # ... additional fields (see types.jl for full list)
end
```

### GeneratorConfig

Per-generator configuration. All vectors are indexed per-bus.

```julia
struct GeneratorConfig
    name::String
    type::String                    # "Renewable" or "Non-renewable"
    fuel::String                    # "Sun", "Wind", "Diesel", "Natural Gas", etc.
    rated_power::Vector{Float64}    # MW per bus
    min_power::Vector{Float64}      # Fraction of rated (minimum stable output)
    efficiency_rated::Vector{Float64}
    efficiency_min::Vector{Float64}
    ramp_up::Vector{Float64}        # Fraction of rated per hour (<= 0 = no limit)
    ramp_down::Vector{Float64}
    min_up_time::Vector{Float64}    # Hours
    min_down_time::Vector{Float64}  # Hours
    start_up_cost::Vector{Float64}  # Per start
    fuel_cost::Vector{Float64}      # Per MWh
    fixed_cost::Vector{Float64}     # Per MW of power in service per year
    maintenance_cost::Vector{Float64}  # Per MWh
    inertia::Vector{Float64}        # Inertia constant H (s)
    invest_cost::Vector{Float64}    # Per MW
    availability::UnitProfile       # (hours x buses) capacity factor [0,1]
    reservable::Bool                # Can provide reserve services
    life_time::Vector{Float64}      # Years
    initial_age::Vector{Float64}    # Years
    degradation_rate::Vector{Float64}
    decommissioning_cost::Vector{Float64}
    frequency_hz::Float64           # Nominal frequency (Hz)
    current_type::String            # "AC", "DC" or "AC_DC"
    # Reservoir hydro (zeros = no reservoir)
    reservoir_capacity::Vector{Float64}       # MWh-eq
    reservoir_initial_level::Vector{Float64}  # Fraction 0-1
    reservoir_min_level::Vector{Float64}
    reservoir_max_level::Vector{Float64}
    reservoir_inflow::UnitProfile             # (hours x buses) MW-eq
    # ... turbine/pump efficiency, evaporation, pump capacity, spillage,
    #     reservoir investment, min release, cascade, head dependence
    risk_coefficient::Vector{Float64}         # Expected share in service (0-1), already in `availability`
    # ... reservoir_min_release, cascade, head dependence
    num_units::Vector{Int}                    # Identical units per bus (clustered UC); units_of(gen, b)
    reservoir_lead_time::Int                  # Years of construction of a reservoir expansion
end
```

Older call sites may omit the trailing fields: the constructors fill the defaults (`num_units` = one unit per bus).

`availability` and `reservoir_inflow` are `UnitProfile`s, a matrix type (`profile[t, b]`, `size(profile)`, `profile[:, b]`) for a unit's hourly profile. A profile that is the same at every bus, which is what a profile file with one column gives, holds that column once and answers it for any bus, so its memory does not grow with the buses:

```julia
UnitProfile(matrix)           # one column per bus, as given
UnitProfile(column, buses)    # column [hours x 1] at each of `buses` buses
```

A matrix passed to the constructors of `GeneratorConfig`, `BatteryConfig`, `TechnologyConfig` and `BatteryTechnologyConfig` converts to the first form. Rows or columns selected from a profile (`profile[rows, :]`, `profile[:, cols]`) are a `UnitProfile` that still holds a single column once. A profile is read-only: `Matrix{Float64}(profile)` gives a matrix to modify.

`in_service(profile, share)` gives the profile × a share per bus, without copying its values. The converters apply it with the unit's `risk_coefficient`, so `availability` already holds it; a unit built in Julia with a `risk_coefficient` below 1 needs `availability = in_service(profile, risk_coefficient)`. A profile of 0 rows answers that share through `storage_availability`.

### BatteryConfig

```julia
struct BatteryConfig
    name::String
    capacity::Vector{Float64}           # MWh per bus
    max_charge_power::Vector{Float64}   # MW per bus
    max_discharge_power::Vector{Float64} # MW per bus
    charge_efficiency::Vector{Float64}  # 0-1 per bus
    discharge_efficiency::Vector{Float64}
    soc_min::Vector{Float64}            # Minimum SOC (fraction)
    soc_max::Vector{Float64}            # Maximum SOC (fraction)
    soc_initial::Vector{Float64}        # Initial SOC (fraction)
    self_discharge::Vector{Float64}     # Hourly self-discharge rate
    invest_cost_power::Vector{Float64}  # $/MW per bus, prices life extension
    invest_max_power::Vector{Float64}   # MW > 0: battery placed at the bus in the master
    life_time::Vector{Float64}
    initial_age::Vector{Float64}
    decommissioning_cost::Vector{Float64}
    min_duration_hours::Float64         # Minimum E/P ratio
    max_duration_hours::Float64         # Maximum E/P ratio
    maintenance_cost::Vector{Float64}
    inertia::Vector{Float64}
    spillage::Bool                      # Allow energy spillage
    current_type::String                # "AC" or "DC"
    degradation_rate::Vector{Float64}
    throughput_degradation_cost::Vector{Float64}  # Per MWh discharged
    risk_coefficient::Vector{Float64}
    ramp_up::Vector{Float64}            # Fraction of rated power per hour (0 = no limit)
    ramp_down::Vector{Float64}
    fixed_cost::Vector{Float64}         # Per MW of discharge power per year
    reservable::Bool                    # Headroom counts towards reserves
    availability::UnitProfile           # (steps x buses) factor on charge/discharge; 0 rows = no profile
    inter_period_linking::Bool          # Its level links the master's TSAM periods
end
```

The constructor without the last field gives `inter_period_linking = true`; the one without the last six (24 arguments), also no ramp limit, no fixed cost, `reservable = true` and no availability profile. `BatteryTechnologyConfig` has the same six fields at its end, with the same two short constructors.

### NetworkConfig

```julia
struct NetworkConfig
    num_nodes::Int                              # Geographic nodes
    num_buses::Int                              # Electrical buses (>= num_nodes)
    buses::Vector{BusData}
    bus_to_node::Vector{Int}                    # Bus -> node mapping (1-indexed)
    connections::Matrix{Float64}                # Adjacency/capacity matrix
    distances::Matrix{Float64}                  # Distance matrix (km)
    s_base::Float64                             # System power base (MVA), ac_power_flow.base_mva
    reactance_per_km::Float64
    voltage_level_kv::Float64
    max_angle_diff_rad::Float64
    slack_bus::Int
    transference_invest_cost::Vector{Float64}   # Transmission investment cost per bus
    transference_invest_max::Vector{Float64}
    transmission_lines::Vector{TransmissionLineData}
    transformers::Vector{TransformerData}
    acdc_converters::Vector{ACDCConverterData}
    freq_converters::Vector{FrequencyConverterData}
    default_r_to_x_ratio::Float64
    corridor_invest::Dict{Tuple{Int,Int},Tuple{Float64,Float64}}  # Cost and limit of the inter-system links
    transference_lead_time::Vector{Int}         # Construction time per bus (years), empty = 0
    corridor_lead_time::Dict{Tuple{Int,Int},Int}  # Construction time of the inter-system links
    interfaces::Vector{TransmissionInterface}   # Limits on groups of lines and transformers
end
```

### MasterProblemInput

Input structure for the capacity expansion model. Built with a keyword constructor `MasterProblemInput(; ...)`.

```julia
struct MasterProblemInput
    years::Vector{Int}
    base_year::Int
    system_name::String
    network::NetworkConfig
    generators::Vector{GeneratorConfig}
    batteries::Vector{BatteryConfig}
    technologies::Vector{TechnologyConfig}
    battery_technologies::Vector{BatteryTechnologyConfig}
    base_demand::Matrix{Float64}                # (hours x buses), one block per planning year
    demand_growth::Float64                      # Extra growth on top (default 0.0)
    discount_rate::Float64
    max_annual_investment::Float64
    budget_total::Bool                          # budget_scope: total (BUD-2)
    budget_slack_penalty::Float64               # $ per $ over the budget (penalties.investment_budget_violation)
    # RE targets
    target_re_penetration::Float64
    initial_re_penetration::Float64
    min_re_increment::Float64                   # Floor initial + y × min, up to the target (RE-3a)
    max_re_increment::Float64                   # Cap on the yearly growth of renewable generation over demand (RE-3b)
    system_node_ranges::Vector{SystemNodeRange} # Per system: buses (its range and its zones'), initial RE share, own target and yearly increments
    # Representative days
    temporal_resolution_hours::Int
    representative_days_per_year::Int
    min_day_separation::Int
    investment_resolution_hours::Int
    # (further down) rep_day_offsets::Vector{Int}; critical_days::Int (Julia's
    # own choice when rep_day_offsets is empty); critical_day_offsets::Vector{Int};
    # rep_day_weights::Vector{Float64} (days each representative, then critical,
    # day stands for); storage_firm_hours::Float64 (≤ 0 = from the data)
    # TSAM (Time Series Aggregation Method)
    use_tsam::Bool
    tsam_period_start_hours::Vector{Vector{Int}}
    tsam_period_weights::Vector{Vector{Float64}}
    tsam_day_period::Vector{Vector{Int}}     # period of each day of the year (counts = weights)
    tsam_inter_period_linking::Bool
    # Penalty coefficients
    loss_of_load_penalty::Float64          # also prices the adequacy shortfall
    fre_penetration_loss_penalty::Float64  # per MWh missing from an RE target
    max_curtailment_ratio::Float64
    curtailment_cost::Float64
    # Reserves, inertia, CO2
    reserve_static_requirement::Dict{Int, Float64}
    reserve_dynamic_requirement::Dict{Int, Float64}
    reserve_duration::Dict{Int, Float64}            # Hours of stored energy behind a battery's reserve, per node (no entry: 1)
    inertia_limit::Float64
    fuel_co2::Dict{String, Float64}
    co2_cost::Float64
    co2_budget_groups::Vector{CO2BudgetGroup}       # Annual CO2 budget per system (empty = none)
    unit_commitment::Bool                          # Dispatch commits units: LP start-ups in the master
    # Transmission (per physical line)
    transmission_lines::Vector{Tuple{Int,Int}}
    transmission_reactances::Vector{Float64}
    transmission_capacities::Vector{Float64}
    # Solver
    solver_name::String
    solver_options::Dict{String, Any}
    method_fallback::Dict{String, Any}             # Options that solve the master when those above leave it undecided
    # NPV-based retirement (Capacity Expansion §9)
    base_lcoe::Float64                             # $/MWh a generator earns in its NPV
    npv_annual_return_rate::Float64                # Battery NPV revenue / power investment cost, per year
    npv_retired_units::Vector{RetiredUnit}         # Retired by retire_units: decommissioned in year 1
    re_share_anchor::Vector{Float64}               # Actual RE share per system before year 1 (myopic: last year's); empty = initial
    years_before::Int                              # Years of the run planned before years[1] (a myopic year; 0 otherwise)
    budget_left_before::Vector{Float64}            # What each of them left of max_annual_investment ($), for what is built with a lead_time
    fuel_price_growth::Dict{String, Float64}       # fuels.<f>.price_growth_rate per fuel (year_master_input)
    fuel_price_base_year::Int                      # Year the fuel prices hold for: the run's first year (default years[1])
    node_data::NodeData                            # Penalties and fuel data that differ between systems, per node
    # ... additional fields (sectoral demand, primary energy, cost curves)
end
```

### TechnologyConfig / BatteryTechnologyConfig

Investment candidate types (per-technology, not per-generator):

```julia
struct TechnologyConfig
    name::String
    type::String                        # "Renewable" or "Non-renewable"
    fuel::String
    invest_cost::Vector{Float64}        # Per MW; the node's value on each of its buses
    invest_max::Vector{Float64}         # Max MW in service at the node, on each of its buses
    availability::UnitProfile           # (hours x buses)
    fuel_cost::Vector{Float64}
    fixed_cost::Vector{Float64}         # Per MW built and in service per year
    maintenance_cost::Vector{Float64}
    life_time::Vector{Float64}
    # ... operational fields mirroring GeneratorConfig
    lead_time::Int                      # Years of construction before it enters service
end

struct BatteryTechnologyConfig
    name::String
    invest_cost_power::Vector{Float64}  # $/MW
    invest_cost_capacity::Vector{Float64} # $/MWh
    invest_max_power::Vector{Float64}
    invest_max_capacity::Vector{Float64}
    min_duration_hours::Float64
    max_duration_hours::Float64
    charge_efficiency::Vector{Float64}
    discharge_efficiency::Vector{Float64}
    life_time::Vector{Float64}
    # ... SOC limits, maintenance, degradation, inertia, spillage
    lead_time::Int                      # Years of construction before it enters service
end
```

`lead_time` is the last field of both, and the constructors without it give 0; `ACDCConverterData`, `FrequencyConverterData` and `ElectrolyzerConfig` have it too, and so do the `FuelInvestment` entries of `FuelInfrastructureConfig`, one per node (`storage`) and per route (`transport`): cost, the most that may be built, lifetime and construction time. The investments of the result (`result.tech_investment[y][t]`, `result.transfer_investment[y]`, …) are what enters service in year `y`; `result.total_investment_by_year[y]` is the overnight money spent in year `y`, which for a build with a construction time falls in the years before. In a myopic year (`years_before` > 0) those are years planned before the model's first one: `result.total_investment_before` has the money of each, in order, and `result.budget_spent` what counts against the annual budget per year index (0 the year before the first, -1 the one before it). `result.budget_investment` is the capital in it, with the same keys.

### MGAResult

The result container for both `run_mga_spores` (classical MGA) and `run_spores` (SPORES sweep). A back-compat constructor defaults `objective_labels` to `["hsj_diversity", …]` when callers do not supply it, so pre-Phase-2 code paths continue to compile unchanged.

```julia
struct MGAResult
    alternatives::Vector{MasterProblemResult}
    num_alternatives::Int
    slack_fraction::Float64
    optimal_cost::Float64
    alternative_costs::Vector{Float64}
    diversity_objectives::Vector{Float64}  # one entry per non-optimal alt
    objective_labels::Vector{String}       # Phase 2: tags each non-optimal alt
                                           # with the SPORES objective that
                                           # produced it
    failures::Vector{String}               # alternatives not solved
end
```

`objective_labels[k]` matches the [`SporesObjective`](../api/config-schema.md#sporesobjective) value (`"capacity_scores"`, `"min_total_build"`, `"hsj_diversity"`) for the \(k\)-th non-optimal alternative. `failures` names each alternative not solved, with the status of its solve, or `"capacity_scores: not attempted after SPORE n"` for the alternatives of the SPORES scores' loop after an unsolved one. The cost-optimal seed is implicit at index 1 of `alternatives`.

---

## Key Functions

### Power System (Operational Dispatch)

| Function | Signature | Description |
|----------|-----------|-------------|
| `create_power_system` | `(input::PowerSystemInput; custom_constraints=nothing, battery_reserve_on_demand=true) -> (Model, PowerSystemVariables)` | Build complete operational dispatch JuMP model with all variables, constraints, and objective. `custom_constraints` are user constraint specs applied at the end of the build. With `power_flow_mode` starting with `acopf_` it calls `setup_acopf!` instead of the DC flow. `battery_reserve_on_demand=false` writes the stored energy behind the batteries' reserve with an economic dispatch instead of leaving it for the solve (`optimize_on_demand!`): the same optimum; for comparisons only. |
| `build_variables!` | `(model, input) -> PowerSystemVariables` | Create all decision variables: `gen_output[g,b,t]` and `bat_charge/bat_discharge/bat_soc[bi,b,t]` (sparse, only for unit-bus pairs with capacity or investment potential), `curtailment[n,t]`, `load_shed[n,t]`, reserves, etc. |
| `build_objective!` | `(model, vars, input)` | Build cost minimization objective: fuel and maintenance costs per MWh + the window's share of the annual fixed O&M of the capacity in service (`fixed_om_annual_cost`) + start-up costs + penalty terms. |
| `add_generator_constraints!` | `(model, vars, input)` | Generator capacity limits, ramp rates, minimum up/down times. For units with `rated_power[b]=0` and no investment potential, constrains `gen_output[g,b,t] <= 0` to prevent free generation. |
| `add_battery_constraints!` | `(model, vars, input)` | SOC dynamics, charge/discharge limits, end-of-horizon SOC: two-sided cyclic band when `cyclic_end_soc` is true, otherwise the soft floor `bat_soc_end_min` / `bat_soc_end_min_cyclic` used on the year's last window. For zero-capacity batteries, constrains all variables to zero; a battery with energy but no charge or discharge power at a bus counts as zero capacity there (`battery_power_limits`). The minimum cycling (`bat_min_cycling`) is capped at the window's charge capability and has a priced shortfall, so it never makes a window infeasible. |
| `add_demand_constraints!` | `(model, vars, input; extra_injections_fn=nothing)` | Copper-plate power balance per bus and timestep: `gen + discharge + V2G + load_shed == demand + charge + EV charging + electrolyzer` (plus rooftop terms when given). `load_shed` is capped by the bus demand. With more than one bus, `create_power_system` uses the KCL of `add_dc_constraints!` (or ACOPF) instead. |
| `add_reserve_constraints!` | `(model, vars, input)` | Static (spinning) and dynamic (frequency response) reserve: per-node requirements met per system (`reserve_node_groups`: one group per original system of a merged run) from the pooled free capacity of the system's reservable generators and batteries; committed units only in UC. A battery holds the charge it can cut and the discharge it can add within its stored energy (`battery_upward_reserve!`). |
| `battery_upward_reserve!` | `(out, backed, model, vars, input, bi, b, t, p)` | Add to the reserve row `out` the upward reserve battery `bi` at bus `b` can hold at step `t`, with `p` its discharge power then: the charge it can cut `c ≤ charge` plus the discharge it can add `r`, `r + discharge ≤ p`, with the energy both take when called for `τ` hours (`battery_reserve_energy`) within the state of charge the step ends at above its lowest level, `τ = reserve_duration_at(input, node)`. `τ = 0`: `p − discharge + charge`, no variable. The two variables and their three rows (`BackedReserve`, one per step in `vars.bat_reserve`) are written with the first rule that asks for the step, or on demand, when `out` counts the free power and the battery joins its `backed` units; the lowest level comes from `add_battery_constraints!` (`vars.bat_soc_floor`). |
| `battery_reserve_energy` | `(τ, Δt, η_c, η_d) -> (per MW of discharge added, per MW of charge cut)` | Stored energy (MWh) behind each MW of reserve a battery holds for `τ` hours in a step of `Δt`: `τ / η_d`, and `η_c · min(τ, Δt) + max(τ − Δt, 0) / η_d`. |
| `reserve_duration_at` | `(input, node) -> Float64` | Hours for which the reserve a battery holds at `node` must have stored energy behind it: the input's `reserve_duration[node]`, 1 without an entry. |
| `add_inertia_constraints!` | `(model, vars, input)` | System inertia floor from synchronous generators. |
| `add_curtailment_constraints!` | `(model, vars, input)` | Defines `curtailment[n,t]` as available minus dispatched variable RE at each node (reservoir hydro excluded). |
| `add_renewable_constraint!` | `(model, vars, input)` | RE penetration target: `renewable_gen + shortfall >= target * total_gen` over the window, one row per system with a target (`re_target_groups`); with `input.re_target_ranges` (the year's mid-term run: the steps of each rolling window), one over each of those stretches of steps instead, each with its own shortfall (`re_target_periods(input)` gives the stretches). |
| `re_target_groups` | `(input)` | The systems the dispatch's RE target holds for, each `(name, nodes, target)`: the systems of a merged multi-system run with `re_penetration_targets`, otherwise one over all nodes with `re_penetration_target`. |
| `add_co2_constraint!` | `(model, vars, input)` | CO2 budget: `sum(fuel_gen * emission_factor / eff_at_rated) <= co2_budget` scaled to the window's share of the year, with a penalised violation slack. With `co2_budget_groups` (multi-system run), one such constraint per group (system), over its nodes, with its own budget and penalty. |
| `add_ev_constraints!` | `(model, vars, input)` | EV charging scheduling and V2G dispatch with SOC tracking. |
| `add_sectoral_demand_constraints!` | `(model, vars, input)` | Per-sector loss-of-load with criticality-weighted penalties and demand shifting. |
| `add_n1_security_constraints!` | `(model, vars, input)` | N-1 contingency constraints for transmission and generation. |
| `extract_solution` | `(model, vars, input; committed=nothing, solution=nothing) -> PowerSystemResult` | Extract all variable values into a structured result. With `committed` (from `committed_steps`), the objective, scalar totals and cost breakdown cover only a rolling window's kept steps. The values are those of `solution` (a `SolvedValues` the caller has) or read from the solver in one call, as the duals of the balance rows are (`row_duals`). |
| `SolvedValues` | `(model) -> SolvedValues` | The value of every variable of a solved model, read from the solver in one call: `values(v)` is `value(v)` for a variable of the model, `values(ex)` the value of an expression of them. `value(x)` asks the solver for one number at a time, with the checks of JuMP and MathOptInterface on each. Take another after another solve. |
| `row_duals` | `(rows) -> Vector{Float64}` | `dual(row)` of each row of a solved model, read from the solver in one call per kind of row (function and set). |
| `committed_steps` | `(ps_vars, hours, keep; pe_vars, pe_temporal) -> CommittedSteps` | Share of each variable in a window's first `keep` steps (1 / 0 per step, period share for primary-energy periods, `keep / hours` for variables without a step), kept by the variable's index (`ByVariable`). `committed_value(cs, expr; val)` values a solved expression over those steps, and `committed_objective(cs, model; val)` the model's objective, from the terms the solver interface holds; `val` gives a variable's value (`value`, or a `SolvedValues`). |
| `add_operating_budget!` | `(model, budget; committed=nothing, penalty=OPERATING_BUDGET_PENALTY) -> VariableRef` | COST-1: the window's operating spending (`OPERATING_BUDGET_COSTS`: fuel, maintenance, fixed O&M, primary-energy fuel bought and transported), over the committed steps with `committed` (`committed_expression`), at most `budget` (solver units) plus the excess `operating_budget_excess`, priced at `penalty` per unit (`OPERATING_BUDGET_PENALTY`, 1000, unless given: the runner gives `penalties.investment_budget_violation` for the budget the plan leaves). Call it after the objective is complete; the excess and its penalty go to the cost breakdown. After the solve of a model whose row covers all its steps (the year's mid-term run), `operating_spend_profile(model, vars)` gives the spending of each step, each cost at the step of its variable and the constants spread evenly (`step_values`). |
| `add_window_re_cap!` | `(model, vars, input, caps; keep=nothing)` | RE-2: per `(nodes, allowance)` of `caps` (a system's 1-based nodes and MWh), the renewable generation at those nodes over the first `keep` steps (all without it) at most the allowance plus the slack `re_growth_cap_over_s{k}_t1`, priced at `window_re_cap_penalty(input, nodes)` (the higher of VOLL and the RE shortfall price); the cost goes to the breakdown as `re_growth_cap_cost`. With a third value, `(nodes, allowance, window)`, all the window's steps, the look-ahead after `keep` included, stay within `window` MWh by a second row (`re_growth_cap_ahead_s{k}`; `Inf`: none), in which what the first row is over is not counted again. Call it after the objective is complete. After the solve, `window_re_cap_values(model)` gives per system the energy of the first `keep` steps and its slack, and `window_re_cap_profile(model)` the renewable energy of each step (MWh), which the year's mid-term run hands to the runner. |
| `recover_uc_duals_via_copy` | `(model, vars, input) -> Union{Matrix, Nothing}` | UC only: on a copy of the solved model, fix the commitment binaries to their rounded values and re-solve as an LP so balance duals (prices) exist; returns the `[bus x hour]` price matrix in $/MWh, or `nothing`. The model itself is not changed. Used by `PowerSystemAdapter`. |
| `compute_n1_security_cost!` | `(model, input) -> Float64` | Re-solve a copy of the solved model with the N-1 slacks free of charge and store objective(with) − objective(without) in `model.ext[:n1_security_cost]`, which `extract_solution` reports as `n1_security_cost` (solver cost units); the re-solve's solution is kept in `model.ext[:n1_security_resolve]` so that, with `committed`, both objectives are valued over the committed steps (`n1_security_cost(model, committed)`). Used by `PowerSystemAdapter` when `n1_security.compute_security_cost` is on. |

### Master Problem (Capacity Expansion)

| Function | Signature | Description |
|----------|-----------|-------------|
| `create_master_problem` | `(input::MasterProblemInput; use_representative_days=true, custom_constraints=nothing, capacity_states=true, line_limits_on_demand=true) -> (Model, MasterProblemVariables, targets)` | Build multi-year capacity expansion model. With `use_representative_days=false` only the investment structure is built (no operational validation). `capacity_states=false` writes the investment sums into the hourly rows instead of the per-year capacity state variables (`add_capacity_states!`): the same LP, much denser; for comparisons only. `line_limits_on_demand=false` writes every line limit with the model instead of leaving those of the existing AC branches for the solve (`optimize_on_demand!`): the same optimum; for comparisons only. |
| `congested_branches` | `(input::MasterProblemInput; custom_constraints=nothing) -> Vector{Int}` | The branches the plan of `input` is expected to load to their limits: those over their limit in the same plan with two days a year (one representative, one critical, no line losses) and the 15 most loaded after them. The first solve of a plan of five days a year or more writes their limits before it starts. Empty when that plan has no solution or fails. |
| `carry_line_limits!` | `(model, before)` | Start the master `model` with the line limits the solved master `before` of the same network ended with, in place of the plan of two days: the rounds of the retirement by net present value. |
| `write_waiting_rows!` | `(model)` | Write every line limit that waits in `model.ext[:line_limits]` and every battery's reserve that waits in `model.ext[:battery_reserves]`: the model then holds all its rows, as a file of it must (`write_lp` of the adapters). |
| `optimize_on_demand!` | `(solve!, model)` | Write the limits of the branches a plan of two days loads most (`congested_branches`, before the first solve of a master), run `solve!()`, write the limits of the branches whose flow passes one that waits in `model.ext[:line_limits]` (`LineLimits`), for all their steps, and the stored energy behind the batteries' reserve in the reserve rows that lack it (`model.ext[:battery_reserves]`, `BatteryReserves`; `write_battery_reserves!`), and solve again until neither happens. Part of every `optimize!` of a model ESFEX builds; a model where nothing waits is solved once. |
| `calculate_target_ratios` | `(input::MasterProblemInput) -> Dict{Tuple{Int,Int}, Float64}` | RE target per `(system_idx, year_idx)`: the target in the last year, at most what the maximum increment reaches from the initial share, and the floor of a minimum increment in every year, up to the target; 0 where nothing is asked. `re_target_override` replaces the entries it has, floor included. |
| `build_master_variables!` | `(model, input) -> MasterProblemVariables` | Investment variables, keyed by year index: `tech_investment[y][t]` and `bat_tech_power_investment[y][bt]` / `bat_tech_capacity_investment[y][bt]` (vectors per site of the candidate, `tech_sites[t]` / `bat_tech_sites[bt]`), `transfer_investment[y][(i,j)]`, plus life-extension, RE ratio and slack variables. |
| `candidate_sites` | `(network, limit; zones=[]) -> CandidateSites` | The sites of a candidate whose per-bus build limit is `limit`: one per node with a positive limit, with the node's buses and their fixed shares of the site's build and output (the bus's share of the node's demand; equal shares when no bus carries demand). With `zones` (sets of nodes, `MasterProblemInput.investment_zones`), the nodes of a zone with room form one site, each with the share its limit is of the zone's; `site_limit` is then the sum of their limits (for another limit of the candidate, what the tightest node allows), `site_value` the share-weighted mean of a property and `site_curve_segments` the site's offer curve. `master_tech_sites(input)` and `master_bat_tech_sites(input)` give them for every candidate. The master holds one build, capacity and dispatch variable per site; `bus_share` gives a bus's part of a per-site quantity, `BusShares` the per-bus view of the dispatch variables, `spread_on_buses` the per-bus values of a solution. |
| `add_investment_constraints!` | `(model, vars, input)` | Investment limits per technology and site (the node's limit), on the capacity in service. |
| `add_budget_constraints!` | `(model, vars, input; operating=nothing)` | Annual budget on the overnight cost of each investment period's builds (technologies, battery technologies, transmission, reservoirs), with a slack at `budget_slack_penalty` per unit over it. With `operating` (year index => expression) the year's operating cost counts against it too (`budget_scope: total`, BUD-2), through the variable `budget_op_y{y}` defined by its own row (BUD-2a). The row, its slack and `budget_op_y{y}` are in M\$ (`BUDGET_ROW_UNIT` = 10⁶). |
| `budget_operating_cost` | `(model, vars, input; scenarios=nothing) -> Dict{Int, AffExpr}` | Each year's operating money for BUD-2: what the representative days (or TSAM periods) pay, scaled to the year (`day_operating_spend` and the fuel block's `master_fuel_day_spend`, recorded by `record_year_operating_cost!`: fuel, maintenance, start-ups, converter and line-flow costs, primary-energy fuel and electrolyzers), plus `build_annual_asset_cost`; no modelling penalty, no battery degradation and no CO2 price. With stochastic `scenarios`, probability-weighted, each with its multipliers. `create_master_problem` adds BUD-2 itself (`defer_budget = true` leaves it to the stochastic master). |
| `add_retirement_cascade_constraints!` | `(model, vars, input)` | Life-extension capacity of a unit can only decrease from one year to the next, so a retirement is not reversed. |
| `add_capacity_adequacy_constraints!` | `(model, vars, input)` | Ensures installed capacity meets peak demand plus reserve margin; nothing with `planning_reserve = false` (the default). |
| `add_re_target_constraints!` | `(model, vars, input, y_idx, targets, re_energy, re_supply, re_demand; scenario_idx=0) -> AffExpr` | Annual RE bounds of each system in year `y_idx`: its renewable generation over the representative days (scaled to the year) plus a shortfall slack `slack_re_target[(scenario_idx, σ, y_idx)]` (MWh) covers the year's share in `targets` of its total generation and net imports (RE-2, RE-3a; no row and no slack where that share is 0), and the growth cap `add_re_growth_cap!` holds its actual share over the same scenario's previous year (`re_cap_prev_allowance`). Called by the representative-day and TSAM validations; returns the slacks' cost, part of the year's operating cost. |
| `add_re_growth_cap!` | `(model, input, s, y_idx, energy, demand, allowance; scenario_idx=0) -> AffExpr` | RE-3b: `energy ≤ allowance + max_re_increment × demand + slack`, on demand (data), with `allowance` the renewable generation the previous year's renewable share of demand allows (`re_cap_prev_allowance(prev, demand)`: a share × this year's demand, or last year's renewable generation × this year's demand / last year's), the slack (`model.ext[:re_cap_slack]`) priced at `re_cap_penalty` (VOLL, at least the RE shortfall price) per MWh, a last resort: existing renewables above the cap are curtailed (`re_cap_exemption`). The row and its slack are in GWh (`RE_CAP_ROW_UNIT` = 10³), and `energy` is the variable `re_cap_energy_s{s}_y{y}` (GWh, `model.ext[:re_cap_energy]`) defined by its own row (RE-3d); the next year's allowance reads it (`re_cap_held_energy`). Nothing when `max_re_increment` ≥ 1. |
| `re_cap_exemption` | `(input, targets, y_idx, periods, prev_floor) -> (θ, floor)` | RE-3c: per system, the share θ of its existing variable renewables' available energy it may curtail beyond `max_curtailment_ratio` to stay under the growth cap (0 when they stay under it), from the year's periods `(start_hour, hours, scale)`; `floor` (the least share they leave the year) feeds the next year's call. The year's curtailment limit allows θ × the available existing energy of its days on top (`re_cap_exempt_energy`). |
| `define_re_share!` | `(model, vars, input)` | Defines `re_energy_ratio[σ, y]`, renewable generation over demand (probability-weighted in a stochastic master), the share the growth cap is measured on and its link between years (reported as `re_demand_share_by_system`), as an expression of the day variables (no row: `demand × ratio == energy` put the year's demand in the matrix; the placeholder variables are deleted). 0 in a master built without representative days. The RE share itself is renewable over total generation (`is_renewable_unit`; `master_re_shares`). |
| `re_increment_floor` | `(initial_re, min_inc, y_idx, highest = 0.0) -> Float64` | Least RE share the minimum increment asks of year `y_idx`: `initial_re + y_idx × min_inc`, at most the `highest` target (1 without one); 0 without a minimum increment. |
| `re_share_anchor` | `(input, s) -> Float64` | Actual RE share of system `s` before year 1, from which year 1's cap is measured: `input.re_share_anchor[s]` (myopic: last year's achieved share) or its initial share, clamped to [0, 1]. |
| `master_conflict` | `(model; limit=20) -> Vector{String}` | Constraints of an infeasible master's conflict (IIS), empty when the solver cannot compute one. |
| `master_diagnostics` | `(model, vars, input; top_n=20, per_family_top=5, tol=1e-6, dual_tol=1e-9, solution=nothing) -> NamedTuple` | Binding constraints, duals and paid slacks of a solved master (`master_diagnostics.jl`), in one pass over its rows and the upper bounds of its investment variables: `duals_available`, `status`, `binding` (per year index and constraint family: `count_binding`, `count_priced`, `count_total`, `max_abs_dual`, `sum_abs_dual`, `units`; year 0 for rows without `_y{y}` in a master of several years), `top` (per year, the rows of the largest \|dual\| outside the structural families) and `slacks` (`master_paid_slacks`). A dual is the cost of tightening the row by one unit, in $ of the row's year, per unit of the row's own slack where it has one. A row is priced when its dual is above `dual_tol` and at least its slack (`complementary(dual, slack)`, the rule of HiGHS's interior point for a solution without crossover). Families: `CONSTRAINT_FAMILIES`, `BOUND_FAMILIES` ([Constraint Catalog](../reference/constraint-catalog.md#families-in-the-binding-report)). `solution` is a `SolvedValues` of the model the caller has. |
| `master_paid_slacks` | `(model, vars, input; tol=1e-6) -> Vector{NamedTuple}` | The slack and penalty variables a solved master pays for (value > `tol` and above its reduced cost, at a cost above 1e-8 of the objective): the annual slacks one row each, the representative days' load shed and reserve/inertia shortfalls per kind and year scaled to the year (MWh/yr), each with `unit_cost` and `cost` in the year's own $ as the objective charges them. |
| `select_representative_days` | `(demand, year_idx, num_days, min_separation, timesteps_per_day, timesteps_per_year) -> Vector{Int}` | Peak-based days of one year from the demand profile alone (the peak day, then the highest-peak day of each segment). Not the default any more: see `representative_day_offsets`. |
| `representative_day_offsets` | `(demand, num_years, num_days, min_separation, timesteps_per_day, timesteps_per_year; profiles=Vector{Float64}[]) -> Vector{Int}` | The representative days of a whole horizon, chosen once, as 0-based steps within a year: `select_matching_days` on the horizon-mean demand and the horizon mean of each renewable availability series in `profiles`. |
| `select_matching_days` | `(day_means, daily_peaks, num_days, min_separation) -> Vector{Int}` | The peak day, then one day per segment of the year, chosen so that the mean of every feature (column of `day_means`) over the days matches its annual mean: minimises Σ (days' mean / annual mean − 1)², greedily, then moving one or two days at a time. |
| `representative_day_ratios` | `(demand, num_years, offsets, timesteps_per_day, timesteps_per_year; profiles, weights) -> Vector{Float64}` | Mean on the representative days or periods (weighted) over the annual mean, demand first, then each profile. |
| `master_rep_day_offsets` | `(input) -> Vector{Int}` | `input.rep_day_offsets` when given (the runner's choice), else `representative_day_offsets` of `input.base_demand` with the distinct availability profiles of the renewable generators and candidate technologies (`master_re_profiles`). |
| `master_rep_days` | `(input, y_idx; offsets) -> Vector{Int}` | First master step of each representative day of year `y_idx`: the same days of the year in every year's block. Used by the monolithic, stochastic, MGA and Benders masters. |
| `critical_day_plan` | `(demand, num_years, num_critical, min_separation, timesteps_per_day, timesteps_per_year; profiles, capacities, exclude) -> (offsets, firm_hours)` | The critical days (0-based steps within a year, most critical first): the days with the largest net load, horizon-mean demand over its mean minus the renewable supply index (`re_supply_index`: profiles weighted by the MW behind each) over its mean, skipping `exclude` and `min_separation` days apart. `firm_hours`: the longest stretch without solar on those days (with no solar profile, with renewable supply below demand; 4 h without profiles). |
| `nearest_modelled_day` | `(demand, num_years, offsets, timesteps_per_day, timesteps_per_year; profiles, capacities) -> Vector{Int}` | For each day of the year, the position in `offsets` of the modelled day most like it: the Euclidean distance between the days' steps of the horizon-mean demand over its mean and of the renewable supply index (`re_supply_index`), the two series of `critical_day_plan`. A modelled day is its own nearest. |
| `representative_day_weights` | `(demand, num_years, offsets, critical_offsets, timesteps_per_day, timesteps_per_year; profiles, prior, capacities) -> Vector{Float64}` | Days of the year each representative day (or TSAM period) and then each critical day stands for: each critical day, the days nearest to it (`nearest_modelled_day`), itself included; the representative days share the rest from `prior` (equal when empty), corrected so the year keeps the demand and renewable energy of the representative days alone. |
| `master_day_plan` | `(input) -> (offsets, weights, num_rep)` | The days the monolithic, stochastic and MGA masters model every year: the representative days, then the critical days (`input.critical_day_offsets`, or `input.critical_days` chosen by `critical_day_plan` when Julia picks the days itself), with their weights (`input.rep_day_weights` or `representative_day_weights`). |
| `master_storage_firm_hours` | `(input) -> Float64` | `input.storage_firm_hours` when positive, otherwise `critical_day_plan`'s firm hours: the H of the battery firm credit min(power, usable energy / H) in `add_capacity_adequacy_constraints!`. |
| `year_master_input` | `(input, year_idx) -> MasterProblemInput` | The input of year `year_idx`: every generator and candidate technology whose `fuel` is in `input.fuel_price_growth` pays `fuel_cost × fuel_price_factor(rate, year, input.fuel_price_base_year)`; the others, and offer curves, as given. Each representative day and TSAM period runs on it (a scenario on `scenario_master_input` of it). |
| `fuel_price_factor` | `(growth_rate, year, base_year) -> Float64` | (1 + `growth_rate`)^(`year` − `base_year`): the growth of a fuel's price, for the fuel balance (primary energy) and the units' `fuel_cost`. |
| `add_representative_days_validation!` | `(model, vars, input, targets; scenario=nothing, scenario_idx=0)` | Adds operational feasibility constraints on representative days. Creates sub-problem variables and constraints per day per year. With `scenario`, the days run on `scenario_master_input(...)`. The TSAM equivalent is the internal `add_tsam_periods_validation!`. |
| `create_day_ps_vars!` | `(model, input, year_idx, day_idx, hours, demand) -> PowerSystemVariables` | Operational variables of one representative day; `demand` is the day's demand `[hours × nodes]`, which tells where the default static reserve ratio gives a node a requirement. |
| `add_day_operational_constraints!` | `(model, ps_vars, vars, input, year_idx, day_idx, demand, start_hour; ...)` | Detailed operational constraints for a single representative day: generator dispatch, battery SOC dynamics, power balance, reserves, DC flow. |
| `calculate_day_operational_cost_tsam` | `(ps_vars, input, year_idx, hours, weight; tech_output=nothing) -> AffExpr` | Cost of one TSAM period, or of one representative or critical day of the monolithic master or of a Benders subproblem, scaled by `resolution × weight` (the days it stands for). |
| `build_master_objective!` | `(model, vars, input)` | NPV of investment costs + operational costs from representative days. |
| `build_investment_cost_expression` | `(vars, input; mult=nothing, discount_rate=input.discount_rate) -> AffExpr` | Discounted investment annuities: each build pays `capital_recovery_factor(discount_rate, life)` × its overnight cost in every year it is in service inside the horizon (`master_investment_terms`, `annuity_years`). `mult` (a `ScenarioMultipliers`) scales unit investment costs for a stochastic scenario (technologies, battery power and energy, transmission, converters, fuel builds). |
| `capital_recovery_factor` | `(rate, life) -> Float64` | `r(1+r)^L / ((1+r)^L − 1)`, `1/L` at rate 0; a non-positive `life` takes `DEFAULT_ASSET_LIFETIME` (40 years). |
| `master_slack_cost` | `(vars, input; discount_rate=input.discount_rate) -> AffExpr` | Cost of the budget slack (`budget_slack_penalty` per unit) and of the capacity adequacy slack (`adequacy_slack_penalty`: VOLL × the node's peak hours per MW), each year discounted. |
| `calculate_unit_npv` | `(result, input, unit_type, unit_idx, node; npv_threshold=0.0, extra_years=0) -> UnitNPV` | NPV of keeping existing unit `unit_idx` ("generator" or "battery") at bus `node` in the solved plan: its dispatched MWh × `base_lcoe` (a battery: `npv_annual_return_rate` × `invest_cost_power` × MW in service) less the operating, fixed O&M, life-extension and decommissioning cost the master charges it, discounted per year; probability-weighted in a stochastic master. With `extra_years > 0` (a myopic year's master) it also covers that many later years while the unit is in service, the last modelled year's operation held (degradation, fuel price growth, end of life without extension; `extra_unit_npv`). `result` must hold `unit_operation`. See [Capacity Expansion §9](../formulation/capacity-expansion.md#9-npv-based-iterative-retirement). |
| `unit_npvs` / `get_units_with_negative_npv` | `(result, input; npv_threshold=0.0, extra_years=0) -> Vector{UnitNPV}` | `calculate_unit_npv` of every existing unit location in service in some year of the plan / of those below the threshold. |
| `extract_master_operation` | `(model, input; solution=nothing) -> Vector` | The solved master's operation on the days it records (`record_master_day!`): one entry per scenario (0 = deterministic) and year with its `days` (`start_hour`, `hours`, `weight`, `kind`) and, per unit, `[node × step]` matrices of the days' steps one after another (`generation`, `technology_generation`, `battery_*`, `battery_technology_*`, `reservoir_level`, `reservoir_spillage`, `reservoir_pump`), plus `curtailment`, `loss_load` and `demand`. Empty without recorded days or values (Benders). The bridge writes it to `master/` of the results file. |
| `extract_unit_operation` | `(model, vars, input) -> Vector{UnitOperation}` | Each existing unit's MWh and operating, fixed O&M, life-extension and decommissioning cost per year in a solved monolithic or stochastic master (one entry per scenario). |
| `retire_units` | `(input, units::Vector{UnitNPV}; decommission=true) -> MasterProblemInput` | The input with those units retired for the whole horizon at their bus: capacity 0, decommissioning paid once in the first year (`decommission=false`: not again, for a later myopic year). |
| `solve_with_npv_iteration` | `(input; max_iterations=5, npv_threshold=0.0, use_representative_days=true, solver=:monolithic, extra_years=0, benders_kwargs...) -> NPVIterationResult` | Solve (`optimize_master!`), retire the units whose NPV is below the threshold, re-solve, until none is below it or after `max_iterations` rounds. A re-solve that is not optimal, that curtails more above the annual curtailment limit than the plan before (`curtailment_excess_mwh`), or whose objective is above `npv_round_reference_cost` of the plan before (`cost_grew`, relative 1e-6), undoes its round (warning with the units and the reason): the result is the last optimal plan and its retirements. `solver=:benders` uses `run_benders_decomposition`. `esfex run` does the same through `MasterProblemAdapter` when the system setting `npv_retirement` is on, in every master mode. |
| `npv_round_reference_cost` | `(result, input, units::Vector{UnitNPV}; extra_years=0) -> Float64` | The total cost a re-solve that retires `units` must not exceed: `result.objective` less the units' NPV past the master's horizon (`extra_unit_npv`, probability-weighted; 0 with `extra_years = 0`). The objective already holds the units' operating, fixed O&M, life-extension and decommissioning costs. See [Capacity Expansion §9.1](../formulation/capacity-expansion.md#91-algorithm). |
| `extract_master_solution` | `(model, vars, input; unit_operation=false, solution=nothing) -> MasterProblemResult` | Extract investment/retirement decisions per year per technology per bus (each site's build laid on its buses by their shares, `spread_on_buses`); with `unit_operation=true`, also each existing unit's operation and costs (`result.unit_operation`) for its NPV. `result.annuity_cost_by_year` holds the annuities paid each year and `result.annuity_streams` the streams behind them, `(build year, life, annuity per year)`; `result.re_demand_share_by_system` each system's renewable generation over demand per year (`master_re_demand_shares`), the RE growth cap's base. Capacities (builds, life extension, cumulative capacities, transmission, converters, reservoirs, fuel infrastructure) of at most `CAPACITY_TOL` = 10⁻³ MW or MWh are reported as 0 (`capacity_value`): solver noise of a barrier solve without crossover. |
| `optimize_master!` | `(model; retry=NUMERICAL_RETRY_PARAMS[solver])` | Solve a master; when a solve ends `NUMERICAL_ERROR`, `LOCALLY_SOLVED` (Gurobi's `SUBOPTIMAL`) or `OTHER_ERROR` (HiGHS's "no progress", its last iterate feasible or not) and the solver has retry parameters (Gurobi: `BarHomogeneous = 1`; HiGHS: `solver = "ipx"`, `run_crossover = "off"`), unless the solve already ran with them, solve once more with them (WARNING in the log) and set them back (`solve_retrying!`). With quadratic line losses, each of their solves (`optimize_line_losses!`) is retried that way, and one after the first still not optimal gives way to the solve before it. Used by the adapter's master solve, MGA and `solve_with_npv_iteration`. A master whose input carries fallback options (`MasterProblemInput.method_fallback`: for a monolithic master whose configuration sets no LP method the bridge sets HiGHS's `solver = simplex`, or Gurobi's `Method = -1`, `Crossover = -1`) and whose solve still ends undecided (`OTHER_ERROR`, `NUMERICAL_ERROR`, `LOCALLY_SOLVED` or `INFEASIBLE_OR_UNBOUNDED`: `undecided`) is solved again from a cold start with them, with a WARNING, and they are set back (`optimize_falling_back!`). A solved master that curtails above its annual curtailment limit gets a WARNING per system and year (`warn_curtailment_excess`). |
| `optimize_dispatch!` | `(model; retry=DISPATCH_RETRY_PARAMS[solver], label="Dispatch")` | Solve a dispatch window the way `optimize_master!` solves a master (`optimize_retrying!`): one more solve with the dispatch retry parameters (Gurobi: `BarHomogeneous = 1`; HiGHS: `solver = "simplex"`, `simplex_strategy = 1`), each solve of the quadratic line losses retried, one after the first still not optimal undone; `label` names the window in the warnings. Used by the adapter's dispatch solve, which keeps a window still `LOCALLY_SOLVED` with a WARNING. |
| `write_debug_model` | `(model, path) -> String` | Write `model` to `path` (`.lp`) when the LP format holds it, otherwise to the same name with `.mof.json` (MathOptFormat: cones, PSD, nonlinear constraints); returns the path written. The runner writes a dispatch window that is not optimal with it. |
| `transfer_expansion_max` | `(vars, from, to, year_idx) -> Float64` | Most MW the corridor can have gained by `year_idx` (the upper bounds of its investment variables; `Inf` when one has none, 0 without any). A line is expandable in the master's days only when it is above 0, and it adds to the most the line can lose. |
| `build_cumulative_capacity_expressions` | `(vars, input, year_idx) -> Dict` | JuMP expressions for the capacity in service in year `year_idx` per unit and bus (existing generators and batteries, technologies, battery technologies), as sums of the investment and life-extension variables. |
| `add_capacity_states!` | `(model, vars, input)` | One state variable per year and built capacity (technology, battery-technology power and energy per site, corridor, reservoir, converter, fuel build), defined by one equality on the investment variables and kept in `vars.capacity_state`. The representative-day rows use it instead of the investment sum (CUM-5). Called by `create_master_problem`. Not exported. |

Internal helpers shared by the monolithic master and Benders (not exported):

| Function | Description |
|----------|-------------|
| `day_operational_cost(ps_vars, input, hours; tech_output=nothing) -> AffExpr` | Unscaled operating cost of one representative day or TSAM period: fuel, O&M and CO2, load shedding, curtailment, battery throughput, reserve and inertia shortfalls. `calculate_day_operational_cost` and `calculate_day_operational_cost_tsam` scale it. |
| `co2_cost_per_mwh(input, unit, b)` | `input.co2_cost × co2_per_mwh(fuel_co2, unit, b)`: carbon cost per MWh produced by a generator or technology at bus `b`, as the dispatch charges it. |
| `co2_per_mwh(fuel_co2, unit, b)` | t CO2 per MWh of electricity: the fuel's factor (per MWh of fuel) over the unit's rated efficiency at `b` (the factor itself if the efficiency is ≤ 0). |
| `corridor_investment(inv, from, to)` | Investment variable of the corridor between two buses, in either key order; `nothing` if the corridor cannot be expanded. |
| `corridor_invest_room(input, corridors, i, j)` | MW the corridor between buses `i` and `j` may gain over the horizon: the smallest `transference_invest_max` of its ends that take part, less what earlier years of a myopic run built between its two nodes, 0 when none does. All the corridors between the same two nodes share it (`corridor_group`). The corridor has an investment variable, keyed low→high, only when this is positive |
| `corridor_lead_time(network, i, j)` | Years it takes to build on the corridor between buses `i` and `j`: the longer of its two ends' `transference_lead_time`, or its own for an inter-system link |
| `construction_times(input)` | Name and construction time of everything the master can build that has one |
| `corridor_cost_terms(inv, costs)` | `(variable, cost per MW)` of each corridor; the cost is the higher of the two ends' `costs`. |

### Stochastic Extensions

| Function | Description |
|----------|-------------|
| `create_stochastic_master_problem(input::StochasticMasterInput; custom_constraints=nothing) -> (model, vars, targets, scenarios)` | Two-stage stochastic master. Investment is first-stage and shared; each scenario gets its own representative-day (or TSAM) operation built on `scenario_master_input`. If `use_stochastic` is false or there are no scenarios, it builds the deterministic master. |
| `scenario_master_input(input, mult::ScenarioMultipliers, year_idx) -> MasterProblemInput` | The input one scenario operates on in year `year_idx`: demand × `demand_growth^(year_idx-1)`, fuel cost (and generator and technology fuel-cost curves) × `fuel_cost × fuel_price_growth^(year_idx-1)`, maintenance cost × `maintenance_cost` (batteries also × `bat_maintenance_cost`), start-up cost × `gen_start_up_cost`, converter variable cost × `converter_variable_cost`, link flow cost × `transmission_cost_per_mw_km`, CO2 cost × `carbon_price`, and the loss-of-load, reserve-shortfall, curtailment, RE-shortfall and CO2-budget penalties × their `penalty_*` multipliers. |
| `build_stochastic_objective!(model, vars, input, scenarios, scenario_costs)` | Probability-weighted sum over scenarios of discounted investment cost (with the scenario's investment-cost multipliers and discount rate), existing-asset costs (`build_annual_asset_cost(vars, input, y_idx; mult)`, decommissioning scaled by the scenario) and the scenario's operating cost, plus the slack penalties. |

`StochasticMasterInput(base_input, scenarios::Vector{Scenario}, use_stochastic)` wraps the base input. `Scenario(name, probability, multipliers)` holds a `ScenarioMultipliers` with fields `invest_cost_renewables`, `invest_cost_conventional`, `fuel_cost`, `maintenance_cost`, `invest_cost_storage`, `invest_cost_transmission`, `discount_rate`, `demand_growth`, `fuel_price_growth`, `carbon_price`, `gen_fixed_cost`, `gen_decommissioning_cost`, `bat_decommissioning_cost`, `bat_invest_cost_power`, `bat_invest_cost_capacity`, `penalty_loss_of_load`, `penalty_loss_of_reserve`, `penalty_curtailment`, `penalty_fre_penetration`, `gen_start_up_cost`, `bat_maintenance_cost`, `transmission_cost_per_mw_km`, `converter_invest_cost`, `converter_variable_cost`, `penalty_co2_budget_violation`, `fuel_import_cost`, `penalty_loss_of_fuel_supply`, `fuel_storage_invest_cost`, `fuel_transport_cost`, `electrolyzer_invest_cost`, `electrolyzer_fixed_cost`, `electrolyzer_variable_cost`, `electrolyzer_water_cost` (all 1.0 by default). Build it by keyword (`ScenarioMultipliers(fuel_cost=1.2)`) or with the first ten positional values in that order.

### Benders Decomposition

| Function | Description |
|----------|-------------|
| `run_benders_decomposition(input; max_iterations=50, tolerance=1e-4, verbose_benders=true, record_unit_operation=false, debug_lp_dir="", processes=1) -> BendersResult` | Solve the master problem by Benders decomposition: an investment master with one recourse variable per modelled day of each year, plus one operational subproblem per day (the representative and the critical days of the monolithic master, with their weights: `benders_day_plan`) at the year's fuel prices, iterated until the relative gap is below `tolerance`. It reaches the monolithic optimum: the master has the monolithic master's investment constraints and costs (`build_annual_asset_cost`), and each subproblem is the monolithic master's block of its day (`add_year_days!`) on copies of the master's capacity states, with the day's part of the year's annual rows (curtailment limit, CO2 budget, RE target, growth cap) and the master's share of each (`add_benders_day_shares!`). Every subproblem is feasible at every plan (what a plan cannot meet is priced), so each day adds one optimality cut per iteration and there are no feasibility cuts; once there is an upper bound the days are solved at a point inside the level set of the master (`benders_level_point!`). `processes`: 1 solves the days one after another in this process; a larger number starts that many worker processes on this machine (`benders_days_in_processes`, at most one per day), which build their share of the days once and solve them at every plan at the same time; 0 means as many as `Sys.CPU_THREADS`. The master and the subproblems use the configured solver with `input.solver_options` (HiGHS subproblems single-threaded). The result is the plan of the iteration with the best upper bound, with that iteration's operating costs, also when `max_iterations` is reached: `converged` is then false and `solution.status` is `ITERATION_LIMIT` (or the master's status when the master stopped the iterations). Stochastic scenarios, TSAM periods and user constraints are not supported (the bridge solves the monolithic master instead); construction times, transmission interfaces and penalties that differ between systems raise an error. With `record_unit_operation`, `solution.unit_operation` holds each existing unit's operation in the returned plan's subproblems, for `calculate_unit_npv`. A master iteration stopped at a resource limit (time, iterations…) with a feasible plan is used with a warning: its subproblems are solved and its cuts added, and its lower bound is a proven one (a feasible dual point's objective, or the MIP bound of a master with integer variables) or the previous iteration's (`limited_master_lower_bound`); a master without a feasible plan ends the iterations. With a non-empty `debug_lp_dir`, the master and subproblem LPs that fail in the first five iterations are written there (the runner passes `<output>/logs` when `ESFEX_BENDERS_DEBUG_LP=1`); none are written otherwise. |
| `extract_master_solution_from_benders(model, vars, input, year_operational_costs; objective=nothing, status=nothing, unit_operation=UnitOperation[], re_energy=nothing, re_demand=nothing) -> MasterProblemResult` | Build a `MasterProblemResult` from the Benders master (every field of `extract_master_solution`, the money spent against the budget included), with operating costs taken from the subproblems and, when given, `objective` (the run passes its best upper bound) in place of the master's objective, `status` (the run's, in place of the master's), `re_energy` (each system's renewable energy and generation per year in the subproblems) for the achieved RE share and `re_demand` (each system's demand per year) for the renewable generation over demand a myopic run starts the next year's growth cap from. |

Internal helpers (not exported): `create_benders_master(input; day_plan=benders_day_plan(input))` returns the master, its variables, the RE targets, `theta` keyed by `(year, day)`, the investment cost and the day shares of the annual rows (`add_benders_day_shares!`, keyed `(row, i, year, day)` with `row` one of `:re_target`, `:re_cap`, `:re_share`, `:curtailment` for system `i` and `:co2` for budget group `i`). `benders_process_count(processes, days)` is the number of processes a run uses (`processes`, `Sys.CPU_THREADS` for 0, at most one per day). `benders_setup(input)` gathers what the day subproblems are built from, and `create_benders_day_subproblem(input, setup, y, d)` builds one (`create_benders_subproblem` with that day alone): a `BendersSubproblem` with its model, its copies (`BendersCopy`: the key, the copy variable, the master variable it stands for and its floor, `benders_copy_floor`, which gives the subproblems at least `BENDERS_BATTERY_FLOOR` MW of each battery technology wherever one can be built) and its renewable energy and generation. Copies are keyed by what they hold: a capacity state of the year (`(:tech, year, tc, site)`, …), `(:gen_life, year, g, bus)`, `(:bat_life, year, b, bus)`, `(:re_ratio, year, system)` and `(:day_share, row, year, i)`. `fix_benders_copies!(sp, at)` fixes them to a plan, `solve_benders_subproblem!(sp)` solves the subproblem from scratch (once more with `BENDERS_RETRY_PARAMS` when the solve ends `retry_worthy`) and returns whether it solved, `benders_subproblem_cut(sp)` reads the cut (`BendersCut`: intercept and reduced cost per master variable) and `add_optimality_cut!(master, theta, cut, name; size)` adds it in `benders_row_unit(size)`. `evaluate_benders_day!(sp, values; record_operation, debug_lp)` does all of it for one day at the master values `values` (by variable index) and returns plain values (cost, cost by term, cut, renewable energy, curtailment above the limit, unit operation), which is what a worker process sends back; `benders_days_here(input, setup; units, record_operation, debug_lp_dir)` and `benders_days_in_processes(input, setup, n; record_operation, debug_lp_dir)` give the loop the same three things, `evaluate(values, iter)`, the indices of the master variables the days read and `close()`, for the days held in this process or in `n` worker processes (`benders_worker_setup!`, `benders_worker_evaluate`, `BendersWorkerLog`). `benders_year_excess(raw)` adds the days' curtailment above the limit up per system and year, `benders_cost_terms(model)` gives the iteration log's cost by term, `benders_level_point!(master, optimizer, level)` the point inside the level set and `recover_benders_plan!(master, values, optimizer)` the plan of the best iteration.

### Transmission DC

| Function | Description |
|----------|-------------|
| `TransmissionDC(network::NetworkConfig)` | Build the per-line DC network: lines (from per-line data, or from the adjacency matrix if there is none, plus transformer branches), reactances, capacities, incidence matrix, slack bus and loss model. Self-loops are dropped. |
| `build_incidence_matrix(num_buses::Int, lines::Vector{Tuple{Int,Int}})` | Bus-line incidence matrix K where K[i,ℓ] = +1 if line ℓ leaves bus i and −1 if it enters. |
| `add_dc_constraints!(model, transmission, vars, input; extra_injections_fn=nothing, expandable_lines=Set{Int}(), expansion_max=Dict{Int,Float64}())` | Per-line flow variables, KCL at each bus, and Kirchhoff's voltage law around each cycle of the branches in service (`kvl_{c}_{t}`). The model has no voltage angles: the call sets `vars.angle_network`, from which `dc_voltage_angles` computes them after the solve. Lines below 0.1 MW have their flow fixed to 0 unless their index is in `expandable_lines` (candidate corridors that investment can expand), which are links: they carry what is built on them and are in no cycle. The last loss segment of an expandable line spans the base capacity's last segment plus `expansion_max[ℓ]` MW, or is open when the line has no entry there. |
| `add_interface_constraints!(model, network, flow, steps; built, suffix)` | Keep the flow of each `TransmissionInterface` of the network between its two limits (`interface_max_i{k}_t{t}`, `interface_min_i{k}_t{t}`). `flow(ℓ, t)` gives the flow of branch `ℓ`, `built[ℓ]` the MW the master builds on it. |
| `kvl_cycle_basis(n_bus, lines, in_service)` | Cycle basis of the branches in service: each cycle a list of `(branch, ±1)`. A spanning forest of the first branch of every bus pair gives one cycle per branch left out; every further branch of a pair is a cycle of two. |
| `branches_in_service(transmission, input, hours, expandable_lines)` | The branches under Kirchhoff's voltage law: `carries` (flow not fixed to 0), the distinct sets of existing branches in service over the steps (a scheduled-outage factor of 0 opens a branch; a candidate corridor is in none) and the set of each step. |
| `dc_voltage_angles(net::DCAngleNetwork, flows, n_bus)` | Bus voltage angles (rad, bus × step) from the flows of a solved model, from 0 at the reference bus of each island. |
| `has_dc_network(network)` | Whether the models join the buses of `network` by its DC network (`TransmissionDC`): every network of more than one bus, in the dispatch, the master and Benders' subproblems. Its branches are the lines of the line data (the links of the adjacency matrix when there is none) and the transformers. |
| `corridor_capacities(network)` | MW between each pair of buses a branch joins: the sum of the lines (or adjacency links) and transformers of the network the models use. The master's adequacy rows take their import limit from it. |
| `corridor_build_shares(transmission, network)` | Share of the MW built on its corridor (pair of buses) that each branch receives: the corridor's lines split it in proportion to their capacity, equally when they have none; a transformer beside a line receives nothing, and the transformers of a pair with no line split it by rating. The master and Benders' subproblems add `share × built` to each line. |
| `add_line_capacity_constraints!(model, transmission, vars, input; capacity_override=nothing)` | Thermal line limits (both directions), scaled by scheduled outages. |
| `add_converter_constraints!(model, vars, input; capacity_override=nothing)` | AC/DC and frequency converter power transfer with directional efficiencies. The master passes each converter's capacity with its investment (`("acdc" \| "freq", c) => expression`). |
| `add_converter_objective_terms(vars, ...)` | Converter operating cost terms for the objective. |

### ACOPF and AC Power Flow

| Function | Description |
|----------|-------------|
| `setup_acopf!(model, vars, input; extra_injections_fn=nothing) -> ACOPFVariables` | Install the ACOPF formulation selected by `input.power_flow_mode`: `acopf_soc`, `acopf_qc`, `acopf_sdp` (relaxations), `acopf_polar` or `acopf_rect` (NLP). Checks that the solver supports the formulation. |
| `parse_acopf_formulation(mode) -> ACOPFFormulation` | Map a mode string to `SOCFormulation`, `QCFormulation`, `SDPFormulation`, `PolarNLPFormulation` or `RectNLPFormulation`. |
| `extract_acopf_voltages(av, n_bus, hours)`, `extract_acopf_reactive_gen(av, ...)` | Voltage magnitudes and angles (`nothing` in the relaxations) and reactive generation after the solve. |
| `extract_acopf_flows(av)` | Active flow and loss (MW) of each branch after the solve, in the DC formulation's order and direction. Not exported. |
| `tangent_lp(model, input)` | The LP that prices a solved SOC or QC model whose solver has no duals: each cone replaced by its tangent plane at the solution. Returns the LP and its reference map, or `nothing`. Not exported. |
| `run_ac_power_flow(input, result, config::ACPowerFlowConfig, hour)` | Newton-Raphson AC power flow for one hour of a solved dispatch (verification). |
| `solve_ac_power_flow(Y_bus, P, Q, bus_types, V_init, theta_init, config)` | Newton-Raphson solver core; `build_ybus`, `classify_buses` and `calculate_line_flows` are the helpers. |
| `solve_gui_ac_power_flow(gui::GuiACPowerFlowInput; max_iterations=50, tolerance=1e-6, base_mva=100.0, voltage_min_pu=0.90, voltage_max_pu=1.10)` | AC power flow on a network drawn in the Studio. |

`ACPowerFlowConfig(; max_iterations=50, tolerance=1e-6, base_mva=100.0, voltage_min_pu=0.90, voltage_max_pu=1.10)`.

### Primary Energy

| Function | Description |
|----------|-------------|
| `create_primary_energy_model(model, input::PrimaryEnergyInput)` | Add the fuel supply chain (supply, storage, transport, non-electric demand) to a model. |
| `create_temporal_mapping(hours, primary_resolution, investment_resolution; offset = 0)` | Map power-system hours to primary-energy periods. `offset`: steps of the calendar period in progress before the window's first step (its first period is the rest of it). |
| `build_primary_energy_variables!`, `add_primary_energy_constraints!`, `get_primary_energy_objective_terms`, `extract_primary_energy_solution` | The steps `create_primary_energy_model` runs, exposed separately. |
| `couple_primary_energy_to_power_system!(model, pe_vars, ps_vars, input; bus_to_node, resolution_hours, generators, electrolyzers)` | Link generator fuel use to fuel supply (per unit and node) and feed the electrolyzers' hydrogen into the `Hydrogen` tank. |
| `add_tank_end_levels!(model, vars, input, total_capacity; nodes)`, `end_level_prices(fuel, price)` | End level of each tank of a dispatch window (PE-5f) and its prices. |
| `scheduled_arrival(input, fuel_name, n, t)` | Fuel shipped in an earlier window that reaches node `n` at step `t`, 0 without one. The only fuel that may overflow (`fuel_arrival_overflow_hourly`). |
| `in_transit_arrivals(vars, input, temporal, k)` | Fuel still in transit after the window's first `k` steps, as the next window's `scheduled_arrivals` (fuel => [node, step]). |
| `period_quota_carry(model, vars, input, temporal, k)` | Supply and route quota left of the period in progress after the window's first `k` steps, as the next window's `period_quota_carry` ("supply" => fuel => [node], "transport" => fuel => [route]); empty when step `k` ends a period. |

Types: `FuelConfig`, `FuelInfrastructureConfig`, `FuelInvestment`, `NonElectricDemandConfig`, `FuelRouteParams`, `TransportRoute`, `PrimaryEnergyInput`, `PrimaryEnergyVariables`, `PrimaryEnergyResult`. The dispatch builds no fuel infrastructure: `cumulative_capacities` holds what the master built. `create_primary_energy_model(model, input; storage_extra, transport_extra, cyclic)` also builds the master's day fuel model (`master_fuel.jl`: `MasterFuelInput`, `add_master_fuel_day!`, `extract_master_fuel_solution`), with the master's builds as `storage_extra(fuel, node)` / `transport_extra(fuel, route)` expressions and a cyclic tank.

### MGA (classical HSJ loop)

| Function | Description |
|----------|-------------|
| `run_mga_spores(input; num_alternatives=10, slack_fraction=0.05, use_representative_days=true, investment_threshold=0.1, custom_constraints=nothing)` | Run the Hop-Skip-Jump loop of DeCarolis (2011): each alternative minimises the builds weighted by `hsj_weights` of every plan before it ([MGA-4](../formulation/capacity-expansion.md#154-diversity-objective)), set by `set_capacity_scores_objective!`. Stops at the first alternative not solved. Returns an `MGAResult` whose `objective_labels` are all `"hsj_diversity"` and whose `diversity_objectives` are \(\sum_i w_i x_i\) of each alternative's own plan (MW times weight). |
| `hsj_elements(elements) -> Vector{SporesElement}` | One element per investment variable: each build of each investment period of `elements` (from `spores_elements`), with the element's limit. |
| `hsj_weights(history, threshold) -> Vector{Float64}` | Weight of each investment variable: the number of earlier plans (`history`, the cost-optimal plan first) in which it was above `threshold` MW ([MGA-2, MGA-3](../formulation/capacity-expansion.md#153-hsj-weights)). |
| `use_alternative_method!(model)` | Set the master's fallback options (`model.ext[:method_fallback]`, HiGHS's dual simplex) for the MGA and SPORES alternatives when the master's LP method is ESFEX's; a method set in the configuration stays, and so does the method of another solver ([§ 15.6](../formulation/capacity-expansion.md#156-computational-cost)). |

### SPORES (Phase 2)

| Function | Description |
|----------|-------------|
| `run_spores(input; objectives = [:capacity_scores], spores_number = 3, scoring_algorithm = :evolving_average, slack_fraction = 0.05, use_representative_days = true, investment_threshold = 0.1, custom_constraints = nothing)` | Run the SPORES sweep: the entries of `objectives` in turn. `:capacity_scores` gives `spores_number` alternatives (the Python adapter passes `num_alternatives`), each other entry one; `:hsj_diversity` is weighted by `hsj_weights` of every plan before it, of any objective. Refuses any other objective symbol with an error that lists `:capacity_scores`, `:min_total_build`, `:hsj_diversity`. The scores' loop stops at the first alternative not solved. Returns an `MGAResult` whose `objective_labels[k]` names the objective of the \(k\)-th non-optimal alternative. |
| `set_min_build_objective!(model, vars, input)` | \(\min \sum I^{tech} + \sum I^{bat,P} + \sum I^{tr}\) — see [SPORES-1](../formulation/capacity-expansion.md#1510-minimum-total-build-objective). |
| `SporesElement(builds::Vector{VariableRef}, limit::Float64)` | One place where the master can build, as SPORES scores it: a site of a candidate technology, a site of a battery technology (power) or a transmission corridor. `builds` holds its investment variable of each investment period, `limit` its build limit (MW; `Inf` for a corridor without an investment bound). |
| `spores_elements(vars, input) -> Vector{SporesElement}` | Every element of the master. Existing units are not scored. |
| `spores_capacities(elements) -> Vector{Float64}` | What the last solve built at each element, over the horizon (MW). |
| `spores_scores(history, elements, scoring, old_scores; threshold = 0.1) -> Vector{Float64}` | Scores of the next alternative from the capacities of the plans before it (`history`, the cost-optimal plan first): `:evolving_average` ([SPORES-3](../formulation/capacity-expansion.md#1511-spores-scores-objective)) or `:relative_deployment` (SPORES-4), as Calliope 0.7 computes them. `:relative_deployment` raises an error when an element has no finite limit. |
| `set_capacity_scores_objective!(model, elements, scores)` | \(\min \sum_k w_k \sum_y I_{k,y}\) — see [SPORES-2](../formulation/capacity-expansion.md#1511-spores-scores-objective); with `hsj_elements` and `hsj_weights`, the HSJ objective (MGA-4). Given to the solver times the factor of `set_alternative_objective!`, with span \(\sum_k w_k \bar{I}_k\). |

No MGA or SPORES objective adds variables or constraints to the master.

### Utility Functions

| Function | Description |
|----------|-------------|
| `create_optimizer(; solver_name="highs", threads=4, time_limit=3600.0, gap=0.01, verbose=false, solver_options=Dict())` | Configure a JuMP optimizer with solver-specific parameter mapping. Supports HiGHS, Gurobi, CPLEX, SCIP, Xpress, CBC, GLPK, Ipopt, Clarabel, SCS. Clarabel comes inside `ScaledConic`. |
| `ScaledConic(optimizer, column_unit)` | MathOptInterface layer that gives a conic solver the problem in units of its own and returns values and duals in the model's ([Units for Clarabel](../formulation/ac-power-flow.md#units-for-clarabel)). Not exported. |
| `needs_bridges(solver_name, power_flow_mode="dcopf") -> Bool` | Whether a model needs MathOptInterface's bridges. False for the DC formulations (`dcopf`, `dcopf_ac_verify`, the master) with an LP/MIP solver (HiGHS, GLPK, Gurobi, CPLEX, Xpress, SCIP, CBC): they are written in its native form and built without the bridge layer, so a construct the solver does not take natively is refused when added. True for the AC formulations and for Clarabel, SCS and Ipopt. Not exported. |
| `solver_model(optimizer; add_bridges=true) -> Model` | The JuMP model ESFEX builds: every `optimize!` first syncs HiGHS's thread scheduler; `add_bridges=false` leaves out the bridge layer. Not exported. |
| `diagnose_infeasibility(model, vars::MasterProblemVariables, input) -> Dict{String, Float64}` | For a solved master problem, report the RE-target, budget and capacity slack values by category. |
| `export_solution_to_dict(result::MasterProblemResult, input) -> Dict{String, Any}` | Convert a master solution to a Dict for JSON/HDF5 serialization. |
| `log_solution_summary(result::MasterProblemResult, input; ev_demand=nothing) -> String` | Formatted summary of a master solution (investments, costs, RE penetration). |
| `set_log_callback(callback) -> CallbackLogger` | Install a `CallbackLogger` as Julia's global logger: each record goes to `callback(level, message, milestone)`, `level` as a Python logging level (10/20/30/40), `message` with its key = value pairs, `milestone` true for the progress of a long solve (groups `:benders` and `:line_limits`: Benders iterations and the rounds of the master's line limits). Debug records only from ESFEX; `maxlog` honoured. Records logged on another thread than the installing one are queued and sent before the next record of that thread, or by `flush_log_queue()`. The Python bridge installs it after loading ESFEX. |
| `limit_above!(model, x, limit, name)`, `limit_below!(model, x, limit, name)` | `x <= limit` (`x >= limit`) for the model builders. In a model with `model.ext[:limits_as_bounds]` (the dispatch sets it; `limits_as_bounds(model)`) it is the bound of `x` where `limit` holds no variable; in any other model (the master's), and for a limit that holds a variable, the row named `name()`. The bound is only tightened; the row is also written for a fixed `x`, a limit that is not finite and one beyond the other bound of `x`. Not exported. |
| `register_constraint_hook!(type, fn)` | Register a user constraint type; `fn(model, vars, input, spec)` is called for each spec with `spec["type"] == type`. Not exported (call as `ESFEX.register_constraint_hook!`). |

---

## Constraint Details

### Battery Cyclic SOC

In the master problem, each representative day ends at the SOC it starts with, at a level the model chooses for each day. For candidate battery technologies:

```julia
@constraint(model, bat_tech_soc[bt, b, hours] == bat_tech_soc[bt, b, 0])
```

With TSAM inter-period linking, an existing battery's period starts at a free level and ends at that level plus the period's change, and an inter-day SOC (`inter_period_soc[y][(b, n, d)]`, the SOC at the start of day `d` = 0…364) runs through the year on the period of each day (`tsam_day_period`), cyclic over the year (Kotzur et al. 2018; `add_inter_day_state!`, `tsam_day_map`). Each period then counts in the storage as often as in the costs and energy balance (its weight), so a battery cannot act as a free generator across periods. The battery technologies the master may build use the same state, per site and within the energy built (`inter_period_bat_tech_soc[y][(bt, s, d)]`), and so do the reservoirs (`inter_period_reservoir`). A battery or technology whose `inter_period_linking` is false has no such state and closes each period on itself. In the operational model, rolling windows pass SOC on through boundary conditions; see `add_battery_constraints!` above.

### Curtailment Limit

In the master problem, each system's curtailment over the year is capped at a fraction of its renewable generation over the year. Each representative day or TSAM period adds its per-system curtailment (`system_day_curtailment`), renewable output (`system_day_renewable`) and exemption to a `CurtailmentYear` with its weight in the year; after the year's days, `add_curtailment_limit!` adds one constraint per system, with an excess priced at `curtailment_excess_penalty(input)`: at least `CURTAILMENT_EXCESS_PENALTY` (10⁴ $/MWh) and 100 × (`CURTAILMENT_EXCESS_FACTOR`) the dearer of the RE shortfall price (`re_shortfall_penalty`) and `curtailment_cost`, with a stochastic scenario's multipliers, so the excess stays the last resort whatever those prices are. It returns the excess's cost, an operating cost of the year:

```julia
curt, re, exempt, smax = curtailment_year_sums(year)   # weighted, / the largest weight
for s in eachindex(curt)
    excess = @variable(model, lower_bound = 0)          # MWh/year
    @constraint(model, curt[s] <= input.max_curtailment_ratio * re[s] + exempt[s] + excess / smax)
    add_to_expression!(cost, curtailment_excess_penalty(input), excess)
end
```

`exempt` is the curtailment of existing renewables that the RE growth cap forces (`re_cap_exemption`, `re_cap_exempt_energy`), exempt from the limit. `curtailment_excess(model)` lists the system-years of a solved master whose excess passes the limit's tolerance, and `optimize_master!` warns about each (`warn_curtailment_excess`).

A Benders day subproblem holds its day's part of the same annual cap, with the same priced excess and the master's share of the annual row (`add_curtailment_limit!` with `share`; see [Benders decomposition](../formulation/capacity-expansion.md#11b-benders-decomposition)). The operational model has no ratio cap; curtailment there is priced at `curtailment_cost`.

### Age-Based Retirement

Units are retired based on age exceeding lifetime:

| Unit Type | Age Formula | Active Condition |
|-----------|-------------|-----------------|
| Existing | `age = initial_age + (year_idx - 1)` | `0 <= age < lifetime` (`in_lifetime`) |
| Investment | `age = year_idx - investment_year` | `age < lifetime` |

Pure LP formulation: life extension of a unit past its lifetime is a continuous variable (no binaries), created only for the units named in `extendable_generators` / `extendable_batteries` (`may_extend_generator`, `may_extend_battery`); the others retire at their lifetime and are left out of the days of the years that follow (`generator_in_year`, `battery_in_year`). A unit that enters service later in the horizon has a negative `initial_age` and is left out the same way until its age is 0.

### Free Generation Prevention

`build_variables!` creates `gen_output` and the battery variables only for unit-bus pairs that have capacity or a pending retirement. A generator with `rated_power[bus] = 0` therefore has no output variable at that bus, so it cannot inject free energy into the power balance. The dispatch has no investment variables: in a `development` run the master's builds reach it as existing capacity.

### PWL Transmission Losses

Piecewise linear approximation of quadratic transmission losses:

```julia
# P_loss(f) = R_pu * f^2 / S_base  approximated by N linear segments
# Marginal slope for segment k: m_k = R_pu * (2k-1) * delta_f / S_base
# where delta_f = f_max / N
```

`add_dc_constraints!` registers every lossy line-step in `model.ext[:line_losses]`. With `loss_model = "quadratic"` it sets `optimize_line_losses!` as the model's optimize hook, so `optimize!(model)` solves the model until each line loses `r F²` of its flow (see [Quadratic Losses](../formulation/dc-power-flow.md#quadratic-losses)). `line_loss_totals(model)` returns, for the last solve, a `Dict{String, Any}` (`nothing` without lossy lines) with `lost` (the losses of the lines, summed over the steps, MW), `of_flows` (those of the flows) and `solves`.
