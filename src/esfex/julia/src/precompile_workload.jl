"""
The precompile workload: a small example case that is planned and dispatched
while Julia precompiles this package.

A function is compiled the first time it runs with its argument types, and
a run of ESFEX used to compile the plan, the dispatch and the reading of
their solutions again at every start. Julia keeps in the package's cache the
code compiled while the package precompiles (`PrecompileTools`), so the
functions this workload runs are loaded, not compiled, by the runs that
follow. The cache is written again when a source file of the package
changes.

The example case has three buses in a ring, a gas unit, a solar unit, a
reservoir unit and a battery, and candidates of generation, storage and
transfer. It goes through the calls the Python side makes, with their
argument types and keywords: the inputs, the days of the plan, the plan, its
solution, diagnostics and operation; the dispatch of all its steps (the
year's schedule) and the dispatch of a window that keeps its first steps.

`run_precompile_workload()` runs it. The preference `precompile_workload =
false` of this package (`PrecompileTools`' own, in `LocalPreferences.toml`)
leaves it out of the precompilation.
"""

using PrecompileTools: @compile_workload

# A call as the Python side makes it: the method is found when the call runs,
# so it is compiled for these argument types on its own, and not as a part
# of the function that calls it here
entry(f, args...; kwargs...) = Base.invokelatest(f, args...; kwargs...)

const WORKLOAD_BUSES = 3

function workload_network()
    n = WORKLOAD_BUSES
    buses = [entry(BusData, i, i, 220.0, 50.0, "AC", i == 1 ? "slack" : "PQ", "mixed", 1.0)
             for i in 1:n]
    ends = [(1, 2, 80.0), (2, 3, 80.0), (1, 3, 40.0)]
    capacity = zeros(n, n)
    for (i, j, mw) in ends
        capacity[i, j] = capacity[j, i] = mw
    end
    lines = TransmissionLineData[
        entry(TransmissionLineData, "L$k", i, j, mw, 0.1, 0.05, 0.0, 100.0, 220.0, 1, 50.0, "AC", 0.0)
        for (k, (i, j, mw)) in enumerate(ends)]
    return entry(NetworkConfig, n, n, buses, collect(1:n), capacity, capacity, 100.0, 0.4, 220.0,
                 0.6, 1, fill(10.0, n), fill(50.0, n), lines, TransformerData[],
                 ACDCConverterData[], FrequencyConverterData[], 0.1,
                 Dict{Tuple{Int,Int},Tuple{Float64,Float64}}(), Int[],
                 Dict{Tuple{Int,Int},Int}(), TransmissionInterface[])
end

# A unit with `rated` MW per bus. `reservoir` MWh behind it, fed by `inflow`
# MW, make it a reservoir unit.
function workload_generator(name, type, fuel, rated, fuel_cost, availability;
                            reservable = false, reservoir = 0.0, inflow = 0.0)
    n, steps = length(rated), size(availability, 1)
    z = zeros(n)
    at = [r > 0 ? 1.0 : 0.0 for r in rated]
    return entry(GeneratorConfig,
        name, type, fuel, rated, (reservable ? 0.2 : 0.0) .* rated, fill(0.5, n), fill(0.4, n),
        fill(0.5, n), fill(0.5, n), z, z, z,
        fill(fuel_cost, n), fill(2.0, n), fill(1.0, n), fill(3.0, n), z, availability, reservable,
        fill(30.0, n), z, z, z, 50.0, "AC",
        reservoir .* at, 0.5 .* reservoir .* at, z, reservoir .* at,
        entry(UnitProfile, fill(inflow, steps, 1), n),
        ones(n), z, z, ones(n), true, z, z, ones(n), z, "", 0, ones(n), ones(Int, n), 0)
end

function workload_battery()
    n = WORKLOAD_BUSES
    z = zeros(n)
    return entry(BatteryConfig, "Battery", [0.0, 40.0, 0.0], [0.0, 10.0, 0.0], [0.0, 10.0, 0.0],
                 fill(0.95, n), fill(0.95, n), fill(0.1, n), ones(n), fill(0.5, n), z,
                 z, z, fill(10.0, n), z, z, 0.0, 100.0, fill(0.5, n), z, true, "AC",
                 z, z, ones(n), z, z, fill(1.0, n), true, entry(UnitProfile, zeros(0, 1)), false)
end

# Demand of `steps` steps at the buses, with a daily shape
function workload_demand(steps, per_day)
    shape = [0.7 + 0.3 * sinpi((t % per_day) / per_day) for t in 0:steps - 1]
    return shape .* [20.0 50.0 30.0]
end

# The sun's daily shape, one column
workload_sun(steps, per_day) =
    reshape([max(0.0, sinpi((t % per_day) / per_day)) for t in 0:steps - 1], steps, 1)

# A unit at half its power for the first week
workload_outage(steps) = [t <= 168 ? 0.5 : 1.0 for t in 1:steps]

function workload_units(steps, per_day)
    n = WORKLOAD_BUSES
    sun = entry(UnitProfile, workload_sun(steps, per_day), n)
    pv = workload_generator("PV", "Renewable", "Sun", [0.0, 30.0, 0.0], 0.0, sun)
    units = GeneratorConfig[]
    entry(push!, units, workload_generator("Gas", "Non-renewable", "Gas", [120.0, 0.0, 0.0],
                                           30.0, entry(UnitProfile, ones(steps, n));
                                           reservable = true))
    # A unit that takes the profiles of a window, as each window's do
    entry(push!, units, entry(with_fields, pv; availability = sun,
                              reservoir_inflow = pv.reservoir_inflow))
    entry(push!, units, workload_generator("Hydro", "Renewable", "Water", [0.0, 0.0, 20.0], 0.0,
                                           ones(steps, n); reservable = true, reservoir = 200.0,
                                           inflow = 5.0))
    return units
end

function workload_batteries()
    battery = workload_battery()
    batteries = BatteryConfig[]
    entry(push!, batteries, entry(with_fields, battery; availability = battery.availability))
    return batteries
end

function workload_plan_input(; years = [2025, 2026], loss_model = "none", solver = "highs")
    n = WORKLOAD_BUSES
    steps = length(years) * 8760
    o = zeros(n)
    pv = entry(TechnologyConfig, "PV", "Renewable", "Sun", fill(8.0e5, n), fill(200.0, n),
               entry(UnitProfile, workload_sun(steps, 24), n), ones(n), ones(n), ones(n), ones(n),
               o, o, o, o, fill(1.0e4, n), o, o, o, fill(25.0, n), o, o, 50.0, "AC", false,
               ones(n), 0)
    gas = entry(TechnologyConfig, "Gas turbine", "Non-renewable", "Gas", fill(6.0e5, n),
                fill(100.0, n), entry(UnitProfile, ones(steps, 1), n), fill(0.4, n), fill(0.3, n),
                ones(n), ones(n), o, o, o, fill(40.0, n), fill(1.0e4, n), fill(2.0, n), o,
                fill(3.0, n), fill(30.0, n), o, o, 50.0, "AC", true, ones(n), 0)
    storage = entry(BatteryTechnologyConfig, "Storage", fill(2.0e5, n), fill(1.5e5, n),
                    fill(100.0, n), fill(400.0, n), 1.0, 8.0, fill(0.95, n), fill(0.95, n), o,
                    fill(15.0, n), fill(0.5, n), o, ones(n), o, o, o, false, "AC", o, ones(n),
                    o, o, o, true, entry(UnitProfile, zeros(0, 1)), false, 0)
    return entry(MasterProblemInput;
        years = years, network = workload_network(), generators = workload_units(steps, 24),
        batteries = workload_batteries(), technologies = TechnologyConfig[pv, gas],
        battery_technologies = BatteryTechnologyConfig[storage],
        base_demand = workload_demand(steps, 24), demand_growth = 0.03,
        target_re_penetration = 0.5, initial_re_penetration = 0.2,
        representative_days_per_year = 2, min_day_separation = 1,
        rep_day_offsets = [0, 4344], critical_days = 1, critical_day_offsets = [2400],
        rep_day_weights = [182.0, 182.0, 1.0],
        max_annual_investment = 6.0e7, budget_total = true,
        gen_outage_factors = Dict((1, 0) => workload_outage(steps)),
        loss_model = loss_model, solver_name = solver, threads = 1, verbose = false)
end

function workload_dispatch_input(; steps = 24, resolution = 1, loss_model = "none",
                                 mode = "economic_dispatch", solver = "highs")
    per_day = 24 ÷ resolution
    return entry(PowerSystemInput;
        name = "example", year = 2025, network = workload_network(),
        generators = workload_units(steps, per_day), batteries = workload_batteries(),
        demand = workload_demand(steps, per_day),
        temporal = entry(TemporalConfig, steps, resolution, steps, 0, steps, steps, 1, 1, 1),
        outage_masks = Dict{String, Any}(
            "line" => Dict("L3" => [t <= 4 ? 0.0 : 1.0 for t in 1:steps])),
        loss_model = loss_model, mode = mode, solver_name = solver, threads = 1, verbose = false)
end

# The plan, as `MasterProblemAdapter` and the runner ask for it
function workload_plan(; loss_model = "none", solver = "highs")
    input = workload_plan_input(; loss_model, solver)
    demand = input.base_demand
    years = length(input.years)
    profiles = Vector{Float64}[vec(workload_sun(size(demand, 1), 24))]
    offsets = entry(representative_day_offsets, demand, years, 2, 1, 24, 8760; profiles = profiles)
    critical, _ = entry(critical_day_plan, demand, years, 1, 1, 24, 8760; exclude = offsets,
                        profiles = profiles, capacities = [30.0])
    entry(representative_day_weights, demand, years, offsets, critical, 24, 8760;
          profiles = profiles, prior = Float64[])
    entry(representative_day_ratios, demand, years, offsets, 24, 8760; profiles = profiles,
          weights = Float64[])
    model, vars, _ = entry(create_master_problem, input; use_representative_days = true)
    entry(write_waiting_rows!, model)
    entry(optimize_master!, model)
    entry(line_loss_totals, model)
    entry(has_values, model)
    entry(termination_status, model)
    entry(primal_status, model)
    entry(objective_value, model)
    solution = entry(SolvedValues, model)
    result = entry(extract_master_solution, model, vars, input; solution = solution)
    entry(log_solution_summary, result, input)
    entry(extract_master_solution, model, vars, input; unit_operation = true, solution = solution)
    entry(master_diagnostics, model, vars, input; top_n = 20, solution = solution)
    # Every slack counts as paid, for what a plan with paid slacks asks
    entry(master_paid_slacks, model, vars, input; tol = -1.0, solution = solution)
    entry(extract_master_operation, model, input; solution = solution)
    # What a plan with more branches than this one asks before its first solve
    # (`write_expected_limits!`)
    entry(congested_branches, input)
    return result
end

# The dispatch, as `PowerSystemAdapter` asks for it: the year's schedule, which
# keeps all its steps, and a window of the rolling horizon, which keeps its
# first `keep`
function workload_dispatch(; loss_model = "none", mode = "economic_dispatch", keep = 12,
                           solver = "highs")
    input = workload_dispatch_input(; loss_model, mode, solver)
    steps = input.temporal.hours
    system = collect(1:WORKLOAD_BUSES)

    model, vars = entry(create_power_system, input)
    entry(add_operating_budget!, model, 1.0e9; committed = nothing,
          penalty = OPERATING_BUDGET_PENALTY)
    entry(add_window_re_cap!, model, vars, input, [(system, 1.0e6)]; keep = nothing)
    entry(optimize_dispatch!, model; label = "example")
    entry(line_loss_totals, model)
    entry(extract_solution, model, vars, input; committed = nothing,
          solution = entry(SolvedValues, model))
    entry(operating_spend_profile, model, vars)

    model, vars = entry(create_power_system, input)
    kept() = entry(committed_steps, vars, steps, keep; pe_temporal = nothing, pe_vars = nothing)
    entry(add_operating_budget!, model, 1.0e9; committed = kept(),
          penalty = OPERATING_BUDGET_PENALTY)
    entry(add_window_re_cap!, model, vars, input, [(system, 1.0e6, 1.0e6)]; keep = keep)
    entry(optimize_dispatch!, model; label = "example")
    entry(line_loss_totals, model)
    solution = entry(SolvedValues, model)
    entry(window_re_cap_values, model; val = solution)
    return entry(extract_solution, model, vars, input; committed = kept(), solution = solution)
end

"""
    run_precompile_workload(; solver = "highs") -> (plan, dispatch)

Plan and dispatch the example case: the plan's `MasterProblemResult` and the
`PowerSystemResult` of the window. Solved with `solver` on one thread,
without output.
"""
function run_precompile_workload(; solver = "highs")
    return workload_plan(; solver), workload_dispatch(; solver)
end

@compile_workload begin
    try
        Base.CoreLogging.with_logger(run_precompile_workload, Base.CoreLogging.NullLogger())
    catch err
        # The package must load whatever happens here: without the workload the
        # first run compiles as it goes
        @warn "ESFEX: the precompile workload failed" exception = (err, catch_backtrace())
    finally
        # State the solves left in the module is not kept in the cache
        _HIGHS_SCHEDULER_THREADS[] = -1
        empty!(HIGHS_OPTIONS_KNOWN)
    end
end
