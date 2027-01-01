# Native Julia test suite for the ESFEX optimization core.
#
# Run with:  julia --project=src/esfex/julia -e 'using Pkg; Pkg.test(coverage=true)'
# (or `using ESFEX` after activating + instantiating the project).
#
# These are unit tests for the pure / self-contained pieces of the Julia core:
# linear-algebra builders (Y-bus, incidence matrix), AC power-flow flow
# equations, the solver factory, temporal/period mappings, NPV finance, RE-target
# interpolation, representative-day selection, and the plain data structs.
#
# Integration tests that build and solve full optimization models live in the
# Python `julia`-marked suite (tests/test_power_system_parity.py, etc.); those
# exercise create_power_system / build_*! / add_*! / extract_* end to end, so
# they are intentionally NOT duplicated here.

using Test
using ESFEX
using JuMP: optimize!, termination_status, value, constraint_by_name, variable_by_name, objective_value,
             coefficient, objective_function, all_variables, name, fix, constant, is_binary,
             list_of_constraint_types, all_constraints, constraint_object, AffExpr,
             normalized_coefficient, normalized_rhs, VariableRef
# Pre-import Ipopt and Clarabel into Main so create_optimizer's lazy path resolves
# the optimizer types without the world-age @eval import (see _load_solver_module).
import Ipopt
import Clarabel

@testset "ESFEX" begin

    @testset "version" begin
        @test ESFEX.version() isa String
        # The version Julia itself reads from the package's Project.toml
        @test VersionNumber(ESFEX.version()) == pkgversion(ESFEX)
        @test pkgversion(ESFEX) >= v"0.4.5"
    end

    @testset "the compiled package keeps no state of the example case" begin
        # The example case is solved while the package is compiled; what its
        # solves leave in the module must not be in the cache a run loads.
        # First of the tests that solve: nothing has set this state yet.
        @test ESFEX._HIGHS_SCHEDULER_THREADS[] == -1
        @test isempty(ESFEX.HIGHS_OPTIONS_KNOWN)
        @test isempty(ESFEX._SOLVER_MODULES)
        @test ESFEX.BENDERS_WORKER[] === nothing
    end

    @testset "the example case of the precompile workload" begin
        plan, window = ESFEX.run_precompile_workload()
        # The plan of two years, with its budget, and the window of a day
        @test string(plan.status) == "OPTIMAL"
        @test string(window.status) == "OPTIMAL"
        @test length(plan.total_investment_by_year) == 2
        @test sum(plan.total_investment_by_year) > 0
        @test all(<=(6.0e7 * (1 + 1e-6)), plan.total_investment_by_year)
        @test sum(window.load_shed) ≈ 0 atol = 1e-6
        # The case has what its text says: a ring, three kinds of unit, a
        # battery, and candidates of generation, storage and transfer
        input = ESFEX.workload_plan_input()
        @test input.network.num_buses == 3 && length(input.network.transmission_lines) == 3
        @test [g.name for g in input.generators] == ["Gas", "PV", "Hydro"]
        @test length(input.batteries) == 1
        @test [t.name for t in input.technologies] == ["PV", "Gas turbine"]
        @test [t.name for t in input.battery_technologies] == ["Storage"]
        @test all(>(0), input.network.transference_invest_max)
        # It writes nothing: its log records go to a logger that drops them
        mktemp() do path, io
            redirect_stdio(stdout = io, stderr = io) do
                Base.CoreLogging.with_logger(ESFEX.run_precompile_workload,
                                             Base.CoreLogging.NullLogger())
            end
            flush(io)
            @test filesize(path) == 0
        end
    end

    @testset "hours_in_year" begin
        @test ESFEX.HOURS_STD_YEAR == 8760
        @test ESFEX.hours_in_year(2025) == 8760  # common year
        # Leap years are modelled as 8760 h (data come in 8760-h blocks)
        @test ESFEX.hours_in_year(2024) == 8760
        @test ESFEX.hours_in_year(2000) == 8760
        @test ESFEX.hours_in_year(1900) == 8760
    end

    @testset "CallbackLogger hands records to the host" begin
        got = Tuple{Int, String, Bool}[]
        lg = CallbackLogger((l, m, ms) -> push!(got, (l, m, ms)))
        Base.CoreLogging.with_logger(lg) do
            @info "plain" k = 1
            @warn "careful"
            ESFEX.eval(:(@debug "esfex debug"))
            @debug "foreign debug"
            ESFEX.eval(:(@info "Benders iteration 1" _group = :benders))
            ESFEX.eval(:(@info "Line limits: solve 1" _group = :line_limits))
            for _ in 1:3
                @info "once" maxlog = 1
            end
        end
        @test got == [(20, "plain\n  k = 1", false), (30, "careful", false),
                      (10, "esfex debug", false), (20, "Benders iteration 1", true),
                      (20, "Line limits: solve 1", true), (20, "once", false)]
        # Records from another thread wait for the logger's own thread
        empty!(got)
        lg.thread = -1
        Base.CoreLogging.with_logger(() -> @info("queued"), lg)
        @test isempty(got)
        lg.thread = Threads.threadid()
        @test flush_log_queue(lg) == 1
        @test got == [(20, "queued", false)]
    end

    @testset "parse_acopf_formulation" begin
        @test parse_acopf_formulation("acopf_soc") isa ESFEX.SOCFormulation
        @test parse_acopf_formulation("acopf_qc") isa ESFEX.QCFormulation
        @test parse_acopf_formulation("acopf_sdp") isa ESFEX.SDPFormulation
        @test parse_acopf_formulation("acopf_polar") isa ESFEX.PolarNLPFormulation
        @test parse_acopf_formulation("acopf_rect") isa ESFEX.RectNLPFormulation
        @test_throws ErrorException parse_acopf_formulation("not_a_mode")
        # Every result is a concrete subtype of the formulation abstract type.
        for m in ("acopf_soc", "acopf_qc", "acopf_sdp", "acopf_polar", "acopf_rect")
            @test parse_acopf_formulation(m) isa ESFEX.ACOPFFormulation
        end
    end

    @testset "build_incidence_matrix" begin
        # Two lines on a 3-bus path: 1->2, 2->3.
        K = build_incidence_matrix(3, [(1, 2), (2, 3)])
        @test size(K) == (3, 2)
        # +1 leaving the "from" bus, -1 entering the "to" bus.
        @test K[1, 1] == 1.0 && K[2, 1] == -1.0
        @test K[2, 2] == 1.0 && K[3, 2] == -1.0
        # Bus not on a line has no entry; every column is balanced.
        @test K[3, 1] == 0.0
        @test all(==(0.0), sum(K, dims = 1))
        # No lines -> an (n, 0) matrix.
        @test size(build_incidence_matrix(4, Tuple{Int,Int}[])) == (4, 0)

        # A small mesh: every column has exactly one +1 and one -1, all
        # entries are in {-1, 0, +1}, and there are exactly 2 nnz per line.
        K2 = build_incidence_matrix(4, [(1, 2), (2, 3), (1, 4), (3, 4)])
        @test size(K2) == (4, 4)
        @test all(x -> x in (-1.0, 0.0, 1.0), K2)
        @test count(!=(0.0), K2) == 2 * 4
        for col in 1:4
            @test count(==(1.0), K2[:, col]) == 1
            @test count(==(-1.0), K2[:, col]) == 1
        end
    end

    # A helper to spell out the 12 positional fields of TransmissionLineData
    # once; keeps the flow/Ybus tests readable. Its name is its own: a testset
    # that sets the name of an outer helper changes it for all those after it.
    ybus_line(; from = 1, to = 2, x = 0.1, r = 0.01, b = 0.0, circuits = 1) =
        TransmissionLineData("L", from, to, 100.0, x, r, b, 10.0, 220.0,
                             circuits, 50.0, "AC")

    @testset "build_ybus" begin
        # Single lossy line, no shunt: Y is the textbook 2x2 series-admittance
        # stamp. Diagonals carry +y_series, off-diagonals -y_series.
        ys = 1.0 / complex(0.01, 0.1)
        Y = build_ybus([ybus_line()], TransformerData[], 2)
        @test size(Y) == (2, 2)
        @test Y[1, 1] ≈ ys
        @test Y[2, 2] ≈ ys
        @test Y[1, 2] ≈ -ys
        @test Y[2, 1] ≈ -ys
        @test Y ≈ permutedims(Y)              # symmetric for a passive line
        @test imag(Y[1, 1]) < 0               # inductive series branch

        # Line shunt susceptance adds +j*b/2 to each diagonal only.
        Yb = build_ybus([ybus_line(b = 0.06)], TransformerData[], 2)
        @test Yb[1, 1] ≈ ys + im * 0.03
        @test Yb[2, 2] ≈ ys + im * 0.03
        @test Yb[1, 2] ≈ -ys                  # off-diagonals unaffected by shunt

        # A line's r, x, b are those of all its circuits together: the
        # circuit count does not rescale them (it used to halve them again).
        Yp = build_ybus([ybus_line(x = 0.2, r = 0.02, b = 0.06, circuits = 2)],
                        TransformerData[], 2)
        @test Yp[1, 2] ≈ -1.0 / complex(0.02, 0.2)
        @test Yp[1, 1] ≈ 1.0 / complex(0.02, 0.2) + im * 0.03

        # Same for the DC network: capacity and reactance as given
        dc_lines = [ybus_line(x = 0.05, circuits = 2), ybus_line(from = 2, to = 3, x = 0.1)]
        dc_net = NetworkConfig(3, 3, BusData[], [1, 2, 3], zeros(3, 3), zeros(3, 3),
                               100.0, 0.4, 220.0, 0.6, 1, zeros(3), zeros(3), dc_lines,
                               TransformerData[], ACDCConverterData[],
                               FrequencyConverterData[], 0.1)
        _, dc_caps, dc_x = ESFEX.build_from_line_data(ESFEX.network_lines(dc_net))
        @test dc_caps == [100.0, 100.0]
        @test dc_x == [0.05, 0.1]

        # Zero-impedance lines are skipped (matrix stays all-zero).
        Yz = build_ybus([ybus_line(x = 0.0, r = 0.0)], TransformerData[], 2)
        @test all(==(0.0 + 0.0im), Yz)

        # No branches at all -> an explicit zero matrix of the right size.
        @test all(==(0.0 + 0.0im), build_ybus(TransmissionLineData[],
                                              TransformerData[], 3))
    end

    @testset "classify_buses" begin
        # With no generators, every bus is PQ (type 1) except the slack (3).
        types = classify_buses(zeros(Float64, 0, 4), 4, GeneratorConfig[], 2)
        @test types == [1, 3, 1, 1]
        @test types[2] == 3
        @test all(t -> t in (1, 2, 3), types)
        # Slack on the last bus.
        @test classify_buses(zeros(Float64, 0, 3), 3, GeneratorConfig[], 3) ==
              [1, 1, 3]
    end

    @testset "calculate_line_flows" begin
        # Flat voltage, zero angle difference: no active flow and no losses.
        pf, pt, qf, qt, pl, ql =
            calculate_line_flows([1.0, 1.0], [0.0, 0.0], [ybus_line()],
                                 TransformerData[], 100.0)
        @test length(pf) == length(pt) == length(pl) == 1
        @test pf[1] ≈ 0.0 atol = 1e-9
        @test pt[1] ≈ 0.0 atol = 1e-9
        @test pl[1] ≈ 0.0 atol = 1e-9

        # Lossless line (r = 0) at a positive angle difference: power leaves
        # the leading-angle bus and the two ends cancel (zero real loss).
        llf = calculate_line_flows([1.0, 1.0], [0.1, 0.0], [ybus_line(r = 0.0)],
                                   TransformerData[], 100.0)
        p_from, p_to, p_loss = llf[1][1], llf[2][1], llf[5][1]
        @test p_from > 0.0                    # flows from bus 1 (higher θ)
        @test p_loss ≈ 0.0 atol = 1e-6        # no resistance -> no loss

        # Resistive line dissipates positive real power.
        lossy = calculate_line_flows([1.0, 1.0], [0.1, 0.0], [ybus_line(r = 0.01)],
                                     TransformerData[], 100.0)
        @test lossy[5][1] > 0.0

        # Results scale linearly with the MVA base.
        a = calculate_line_flows([1.0, 1.0], [0.1, 0.0], [ybus_line(r = 0.01)],
                                 TransformerData[], 100.0)
        b = calculate_line_flows([1.0, 1.0], [0.1, 0.0], [ybus_line(r = 0.01)],
                                 TransformerData[], 200.0)
        @test b[1][1] ≈ 2 * a[1][1]
        @test b[5][1] ≈ 2 * a[5][1]
    end

    @testset "create_optimizer" begin
        # Default + named solvers return an MOI optimizer factory (no solve).
        @test create_optimizer() isa ESFEX.MOI.OptimizerWithAttributes
        @test create_optimizer(solver_name = "highs") isa
              ESFEX.MOI.OptimizerWithAttributes
        # Solver name is case-insensitive (lowercased internally).
        @test create_optimizer(solver_name = "HIGHS") isa
              ESFEX.MOI.OptimizerWithAttributes
        # User options merge in without error.
        @test create_optimizer(solver_name = "highs", threads = 1, gap = 1e-4,
                               solver_options = Dict{String,Any}("solver" => "simplex")) isa
              ESFEX.MOI.OptimizerWithAttributes
        # Unknown solver names are rejected.
        @test_throws ErrorException create_optimizer(solver_name = "no_such_solver")
        # HiPO's Newton system reaches a HiGHS that knows the option (1.12
        # on) and is left out for an older one
        @test ESFEX.highs_has_option("solver")
        @test !ESFEX.highs_has_option("no_such_option")
        hipo = create_optimizer(solver_name = "highs", solver_options = Dict{String,Any}(
            "solver" => "ipm", "hipo_system" => "augmented", "run_crossover" => "off"))
        names = [p.first.name for p in hipo.params
                 if p.first isa ESFEX.MOI.RawOptimizerAttribute]
        @test ("hipo_system" in names) == ESFEX.highs_has_option("hipo_system")
        mh = ESFEX.solver_model(hipo)
        xh = ESFEX.JuMP.@variable(mh, [1:50], lower_bound = 0, upper_bound = 10)
        ESFEX.JuMP.@constraint(mh, [i in 1:49], xh[i] + 2xh[i+1] >= 1 + mod(i, 7))
        ESFEX.JuMP.@objective(mh, Min, sum((1 + mod(i, 5)) * xh[i] for i in 1:50))
        optimize!(mh)
        @test termination_status(mh) == ESFEX.MOI.OPTIMAL

        # solver.time_limit 0 = no limit: a model solves instead of stopping
        # at once (HiGHS read 0 s as stop now: TIME_LIMIT on this LP)
        m = ESFEX.solver_model(create_optimizer(solver_name = "highs", time_limit = 0.0))
        x = ESFEX.JuMP.@variable(m, [1:200], lower_bound = 0, upper_bound = 10)
        ESFEX.JuMP.@constraint(m, [i in 1:199], x[i] + 2x[i+1] >= 1 + mod(i, 7))
        ESFEX.JuMP.@objective(m, Min, sum((1 + mod(i, 5)) * x[i] for i in 1:200))
        optimize!(m)
        @test termination_status(m) == ESFEX.MOI.OPTIMAL
        attrs(o) = Dict(p.first.name => p.second for p in o.params
                        if p.first isa ESFEX.MOI.RawOptimizerAttribute)
        @test !haskey(attrs(create_optimizer(solver_name = "highs", time_limit = 0.0)),
                      "time_limit")
        @test attrs(create_optimizer(solver_name = "highs", time_limit = 60.0))["time_limit"] == 60.0
        @test !ESFEX.has_time_limit(0.0) && !ESFEX.has_time_limit(Inf)
        @test ESFEX.has_time_limit(1.0)
        # Limits ESFEX sets below solver.time_limit (Benders) keep their cap
        @test ESFEX.capped_time_limit(0.0, 600.0) == 600.0
        @test ESFEX.capped_time_limit(100.0, 600.0) == 100.0
        @test ESFEX.capped_time_limit(7200.0, 600.0) == 600.0
    end

    @testset "HiGHS solves with another thread count in the same process" begin
        # HiGHS 1.16 sizes one thread scheduler per process at its first
        # solve and ended a solve asking for another count OTHER_ERROR (the
        # Benders subproblems run on 1 thread, the master on solver.threads)
        function lp(threads)
            m = ESFEX.solver_model(create_optimizer(solver_name = "highs", threads = threads))
            x = ESFEX.JuMP.@variable(m, x >= 0)
            ESFEX.JuMP.@constraint(m, x >= 1)
            ESFEX.JuMP.@objective(m, Min, x)
            return m
        end
        for threads in (4, 1, 4, 2)
            m = lp(threads)
            ESFEX.optimize_retrying!(m, nothing, "test")
            @test termination_status(m) == ESFEX.MOI.OPTIMAL
        end
        # Another solver: nothing to sync
        @test ESFEX.sync_highs_threads!(ESFEX.Model()) === nothing
    end

    @testset "the DC models are built without bridges" begin
        # The DC formulations (and the master) are written in the native form
        # of the LP/MIP solvers. Without the bridge layer, a construct a
        # solver does not take natively is refused when it is added instead
        # of being reformulated without notice, and the model reaches the
        # solver in one piece (the row-by-row copy of the bridge layer took
        # 32 s for a week of one case with JuMP 1.30 / MOI 1.51)
        @test !ESFEX.needs_bridges("highs")
        @test !ESFEX.needs_bridges("HiGHS", "dcopf_ac_verify")
        @test !ESFEX.needs_bridges("glpk", "dcopf")
        @test !ESFEX.needs_bridges("gurobi", "dcopf")
        @test ESFEX.needs_bridges("clarabel")           # takes only cones
        @test ESFEX.needs_bridges("scs", "dcopf")
        @test ESFEX.needs_bridges("ipopt", "acopf_polar")
        @test ESFEX.needs_bridges("gurobi", "acopf_soc")
        @test ESFEX.needs_bridges("highs", "acopf_soc")
        bridged(m) = ESFEX.JuMP.backend(m).optimizer isa ESFEX.MOI.Bridges.LazyBridgeOptimizer
        @test bridged(ESFEX.solver_model(create_optimizer(solver_name = "highs")))
        m = ESFEX.solver_model(create_optimizer(solver_name = "highs"); add_bridges = false)
        @test !bridged(m)
        x = ESFEX.JuMP.@variable(m, [1:3])
        @test_throws ErrorException ESFEX.JuMP.@constraint(m, x in ESFEX.MOI.SecondOrderCone(3))
    end

    @testset "declared_re_target" begin
        # Share asked of year y of n: target, initial share, min and max step
        f(y, n, target, init, lo, hi) = ESFEX.declared_re_target(
            y, n, ESFEX.SystemNodeRange("s", 1, 1, init, target, lo, hi))
        # The last year asks for the target, the others for nothing
        @test f(1, 1, 0.8, 0.2, 0.0, 1.0) ≈ 0.8
        @test f(2, 3, 0.8, 0.2, 0.0, 1.0) == 0.0
        @test f(3, 3, 0.0, 0.2, 0.0, 1.0) == 0.0
        # Never above what the maximum increment reaches from year 0, nor 100 %
        @test f(3, 3, 0.8, 0.2, 0.0, 0.1) ≈ 0.5
        @test f(3, 3, 1.0, 0.9, 0.0, 0.1) == 1.0
        # A minimum increment asks for its floor with or without a target
        @test f(1, 3, 0.8, 0.3, 0.01, 1.0) ≈ 0.31
        @test f(1, 3, 0.0, 0.3, 0.01, 1.0) ≈ 0.31
        # The floor stops at the target: 1 point a year from 28 % asked 54 %
        # in year 26 of a system whose target is 30 %
        @test [f(y, 26, 0.30, 0.28, 0.01, 0.1) for y in (1, 2, 3, 26)] ≈ [0.29, 0.30, 0.30, 0.30]
        # A target below the initial share is asked for as it is
        @test f(1, 1, 0.2, 0.3, 0.0, 1.0) ≈ 0.2
        @test f(1, 2, 0.2, 0.3, 0.01, 1.0) ≈ 0.2
    end

    @testset "select_representative_days" begin
        # Three days of flat demand with a single spike inside day 2 (the peak).
        demand = ones(Float64, 72, 1)
        demand[30, 1] = 100.0  # hour 30 lies in day 2 (hours 25:48)

        # num_days = 1 -> exactly the peak day's start index (1 + 1*24 = 25).
        @test select_representative_days(demand, 1, 1, 1, 24, 72) == [25]

        # num_days = 3 -> peak day plus one per remaining segment; all three
        # day-start indices, peak first.
        sel = select_representative_days(demand, 1, 3, 1, 24, 72)
        @test length(sel) == 3
        @test sel[1] == 25                       # peak day always first
        @test Set(sel) == Set([1, 25, 49])
        @test all(i -> (i - 1) % 24 == 0, sel)   # all are day boundaries

        # Fewer timesteps than a full day -> nothing selectable.
        @test select_representative_days(ones(10, 1), 1, 3, 1, 24, 10) == Int[]
        # year_idx past the end of the demand matrix -> empty.
        @test select_representative_days(demand, 5, 1, 1, 24, 72) == Int[]
    end

    @testset "compute_upscaling_indices" begin
        # points_per_day <= 0 disables upscaling: every hour is its own point.
        idx, tmap = ESFEX.compute_upscaling_indices(24, 0)
        @test idx == collect(0:24)
        @test tmap[0] == 1 && tmap[24] == 25
        # points_per_day >= 24 also means full resolution.
        @test ESFEX.compute_upscaling_indices(24, 24)[1] == collect(0:24)

        # 6 points/day over 48h: 4-hourly sampling, endpoints always present,
        # strictly increasing, and the map sends every hour to a valid slot.
        idx6, tmap6 = ESFEX.compute_upscaling_indices(48, 6)
        @test first(idx6) == 0
        @test last(idx6) == 48                   # final hour forced in
        @test issorted(idx6)
        @test allunique(idx6)
        @test length(tmap6) == 49                # one entry per hour 0:48
        @test all(p -> 1 <= p <= length(idx6), values(tmap6))
        @test tmap6[0] == 1                       # hour 0 maps to the first slot
    end

    @testset "no forced replacement in the dispatch" begin
        # The dispatch's forced-replacement variables had a cost but no
        # constraint (always 0) and nothing set their inputs: removed.
        for f in (:unit_npv, :replacement_needed, :bat_unit_npv,
                  :bat_replacement_needed, :force_replacement_threshold,
                  :decommissioning_cost_gen, :decommissioning_cost_bat,
                  :discount_rate, :max_decommission_cost_per_mw,
                  :max_npv_penalty_per_mw)
            @test !hasfield(PowerSystemInput, f)
        end
        @test !hasfield(PowerSystemVariables, :gen_forced_replacement)
        @test !hasfield(PowerSystemVariables, :bat_forced_replacement)
        @test !hasfield(ESFEX.CostBreakdown, :npv_penalty_cost)
        @test !isdefined(ESFEX, :update_npv_from_results!)
        for f in (:max_npv_penalty_per_mw, :max_decommission_cost_per_mw,
                  :force_replacement_threshold)
            @test !hasfield(MasterProblemInput, f)
        end
        # The master's NPV retirement helpers stay (Julia API)
        @test hasfield(MasterProblemInput, :base_lcoe)
        @test hasfield(MasterProblemInput, :npv_annual_return_rate)
        @test isempty(methods(calculate_unit_npv, (Float64, Float64, Float64, Float64,
            Float64, Float64, Float64, Float64, Float64, Float64)))
        @test !isempty(methods(calculate_unit_npv,
            (MasterProblemResult, MasterProblemInput, String, Int, Int)))
    end

    @testset "create_temporal_mapping" begin
        # 48 hours in 24-hour primary periods, one investment period spanning all.
        tm = create_temporal_mapping(48, 24, 48)
        @test tm.num_primary_periods == 2
        @test tm.num_investment_periods == 1
        @test tm.hours_in_primary_period[1] == collect(1:24)
        @test tm.hours_in_primary_period[2] == collect(25:48)
        @test tm.hour_to_primary_period[1] == 1
        @test tm.hour_to_primary_period[24] == 1
        @test tm.hour_to_primary_period[25] == 2
        @test tm.hour_to_primary_period[48] == 2
        @test tm.primary_to_investment_period[1] == 1
        @test tm.primary_to_investment_period[2] == 1
        @test Set(tm.primary_periods_in_investment_period[1]) == Set([1, 2])

        # The primary periods partition the hours exactly: every hour mapped,
        # no hour mapped twice.
        all_hours = vcat((tm.hours_in_primary_period[p] for p in 1:tm.num_primary_periods)...)
        @test sort(all_hours) == collect(1:48)
        @test length(tm.hour_to_primary_period) == 48

        # Non-divisible horizon uses ceiling division for the period count.
        tm2 = create_temporal_mapping(10, 3, 10)
        @test tm2.num_primary_periods == 4          # cld(10, 3)
        @test tm2.hours_in_primary_period[4] == [10] # short tail period
        @test tm2.hour_to_primary_period[10] == 4

        # Non-positive resolution collapses to a single full-horizon period.
        tm3 = create_temporal_mapping(12, 0, 0)
        @test tm3.num_primary_periods == 1
        @test tm3.hours_in_primary_period[1] == collect(1:12)

        # A window that starts 42 steps into the year: its first period is
        # the rest of the calendar's (steps 43-48 of the year), the last one
        # ends with the window.
        tm4 = create_temporal_mapping(48, 24, 48; offset = 42)
        @test tm4.num_primary_periods == 3
        @test tm4.hours_in_primary_period[1] == collect(1:6)
        @test tm4.hours_in_primary_period[2] == collect(7:30)
        @test tm4.hours_in_primary_period[3] == collect(31:48)
        @test tm4.hour_to_primary_period[6] == 1 && tm4.hour_to_primary_period[7] == 2
        # ... and one that starts with a period: as without an offset
        @test create_temporal_mapping(48, 24, 48; offset = 48).hours_in_primary_period ==
              tm.hours_in_primary_period
        # A window shorter than the rest of the period
        @test create_temporal_mapping(4, 24, 4; offset = 10).hours_in_primary_period ==
              Dict(1 => collect(1:4))
    end

    @testset "data structs" begin
        # Plain immutable data carriers: field round-trip on construction.
        @testset "TransmissionLineData" begin
            l = TransmissionLineData("L7", 3, 9, 250.0, 0.05, 0.005, 0.02,
                                     120.0, 380.0, 2, 50.0, "AC")
            @test l.line_id == "L7"
            @test l.from_node == 3 && l.to_node == 9
            @test l.capacity_mw == 250.0
            @test l.num_circuits == 2
            @test l.current_type == "AC"
        end

        @testset "BusData" begin
            b = BusData(5, 2, 220.0, 50.0, "AC", "PV", "load", 0.4)
            @test b.bus_id == 5 && b.parent_node == 2
            @test b.bus_type == "PV" && b.role == "load"
            @test b.demand_fraction == 0.4
        end

        @testset "TransformerData" begin
            t = TransformerData("T1", 1, 2, 380.0, 220.0, 500.0, 0.12, 0.01,
                                0.1196, 1.05, 0.004)
            @test t.name == "T1"
            @test t.from_voltage_kv == 380.0 && t.to_voltage_kv == 220.0
            @test t.tap_ratio == 1.05
        end

        @testset "CostSegment" begin
            cs = CostSegment(0.25, 42.0)
            @test cs.fraction == 0.25
            @test cs.marginal_cost == 42.0
        end

        @testset "TemporalConfig / PenaltyConfig / TargetConfig / SolverSettings" begin
            tc = TemporalConfig(8760, 1, 24, 0, 8760, 168, 6, 6, 4)
            @test tc.hours == 8760 && tc.reserve_resolution == 4
            pc = PenaltyConfig(1.0, 2e-5, 0.01, 0.01, 0.05)
            @test pc.loss_of_load == 1.0 && pc.co2_cost == 0.05
            tg = TargetConfig(0.8, 1.0e6, 5000.0)
            @test tg.re_penetration_target == 0.8 && tg.inertia_limit == 5000.0
            ss = SolverSettings(4, 3600.0, 0.01, false)
            @test ss.threads == 4 && ss.verbose == false
        end

        @testset "SystemNodeRange" begin
            s = SystemNodeRange("North", 1, 5, 0.3)
            @test s.name == "North" && s.first_bus == 1
            @test s.num_buses == 5 && s.initial_re == 0.3
        end

        @testset "ScenarioMultipliers / Scenario" begin
            m = ScenarioMultipliers()  # all-1.0 default
            @test all(getfield(m, f) == 1.0 for f in fieldnames(ScenarioMultipliers))
            @test m.invest_cost_renewables == 1.0 && m.carbon_price == 1.0
            # By name, or the original ten positional values (the rest stay 1.0)
            mk = ScenarioMultipliers(penalty_curtailment=2.0, bat_invest_cost_power=0.5)
            @test mk.penalty_curtailment == 2.0 && mk.bat_invest_cost_power == 0.5
            @test mk.fuel_cost == 1.0
            m10 = ScenarioMultipliers(0.5, 1.5, 2.0, 1.1, 0.8, 1.3, 0.95, 1.2, 1.4, 3.0)
            @test m10.invest_cost_renewables == 0.5 && m10.carbon_price == 3.0
            @test m10.gen_fixed_cost == 1.0 && m10.penalty_loss_of_load == 1.0
            sc = Scenario("base", 0.5, m)
            @test sc.name == "base" && sc.probability == 0.5
            @test sc.multipliers === m
        end

        @testset "Dead multi-system master removed" begin
            # Python merges the systems into one MasterProblemInput; the
            # separate multi-system master was never built and is gone.
            for name in (:MultiSystemMasterInput, :InterSystemLink, :SystemConfig,
                         :ExtendedMasterVariables, :ExtendedMasterResult,
                         :create_multi_system_master_problem,
                         :add_inter_system_constraints!, :build_multi_system_objective!)
                @test !isdefined(ESFEX, name)
            end
        end

        @testset "MGAResult back-compat constructor" begin
            # Labels auto-fill to "hsj_diversity", one per diversity objective.
            mga = MGAResult(MasterProblemResult[], 2, 0.1, 500.0,
                            [500.0, 510.0], [0.0, 5.0])
            @test mga.slack_fraction == 0.1
            @test mga.optimal_cost == 500.0
            @test mga.objective_labels == ["hsj_diversity", "hsj_diversity"]
            @test mga.failures == String[]
            # Empty objective list -> empty (typed) label vector.
            mga0 = MGAResult(MasterProblemResult[], 0, 0.05, 1.0,
                             Float64[], Float64[])
            @test mga0.objective_labels == String[]
        end
    end

    # =======================================================================
    # Integration: build and SOLVE small models end to end in pure Julia.
    # Unlike the pure-function tests above, these drive the model-construction
    # core (create_power_system -> build_variables!/build_objective!/
    # add_*_constraints! -> extract_solution) and the standalone DCOPF/ACOPF
    # benchmark solvers. HiGHS solves the LPs; Ipopt solves the ACOPF NLP.
    # =======================================================================
    @testset "integration" begin

        # Variables of `model` that are in no constraint with a coefficient
        # other than zero (bounds do not count): a variable like that does
        # nothing, whatever its cost
        function unconstrained_variables(model)
            used = Set{VariableRef}()
            for (F, S) in list_of_constraint_types(model)
                F == VariableRef && continue
                for c in all_constraints(model, F, S)
                    f = constraint_object(c).func
                    for (var, coef) in (f isa AffExpr ? f.terms : f.aff.terms)
                        coef != 0 && push!(used, var)
                    end
                end
            end
            return [v for v in all_variables(model) if !(v in used)]
        end

        # GeneratorConfig has 38 positional fields; this keeps the boilerplate
        # in one place. Per-bus vectors are sized to `nb`; `avail` is the
        # [hours x buses] availability matrix. All reservoir fields are zeroed
        # (no hydro), reservable=false, risk_coefficient 1 (the schema
        # default: the unit's capacity counts in the master's adequacy).
        function mkgen(name, type, fuel, rated, fcost, avail; nb, H)
            z = zeros(nb)
            GeneratorConfig(
                name, type, fuel, rated, zeros(nb),
                fill(0.5, nb), fill(0.4, nb), ones(nb), ones(nb), z, z, z,
                fcost, z, z, z, z, avail, false,
                fill(30.0, nb), z, z, z, 50.0, "AC",
                z, z, z, z, zeros(H, nb), z, z, z, z, false, z, z, ones(nb),
            )
        end

        @testset "a unit profile with one column is held once" begin
            # A profile file with one column holds at every bus. It reached
            # Julia as a matrix with that column copied to every bus; it is
            # now a UnitProfile holding the column once.
            col = [0.1, 0.2, 0.3]
            p = UnitProfile(reshape(col, 3, 1), 4)
            @test size(p) == (3, 4)
            @test p[2, 4] == 0.2 && p[3, 1] == 0.3
            @test p[:, 3] == col
            @test Matrix{Float64}(p) == repeat(col, 1, 4)
            @test size(p.data) == (3, 1) && ESFEX.is_uniform(p)
            @test_throws BoundsError p[1, 5]
            @test_throws BoundsError p[4, 1]
            # Rows and columns cut from it are still one column
            rows = p[[3, 1], :]
            @test rows isa UnitProfile && size(rows) == (2, 4) && size(rows.data) == (2, 1)
            @test rows[1, 2] == 0.3
            cols = p[:, [1, 4]]
            @test cols isa UnitProfile && size(cols) == (3, 2) && size(cols.data) == (3, 1)
            @test_throws BoundsError p[:, [1, 5]]

            # With a share in service per bus (risk_coefficient) every step
            # counts × it, over the same values, and it stays with the rows
            # and columns cut from the profile
            q = ESFEX.in_service(p, [1.0, 0.5, 1.0, 0.8])
            @test q.data === p.data && size(q) == (3, 4)
            @test q[2, :] ≈ [0.2, 0.1, 0.2, 0.16]
            @test q[[3, 1], :][1, 2] ≈ 0.15
            @test q[:, [4, 1]][3, :] ≈ [0.24, 0.3]
            @test Matrix{Float64}(q) ≈ repeat(col, 1, 4) .* [1.0 0.5 1.0 0.8]
            @test ESFEX.in_service(p, ones(4)) === p
            @test_throws DimensionMismatch ESFEX.in_service(p, [0.5, 1.0])
            # A unit without a profile is available at its share
            none = ESFEX.in_service(UnitProfile(zeros(0, 2)), [0.9, 1.0])
            @test ESFEX.storage_availability(none, 7, 1) == 0.9
            @test ESFEX.storage_availability(none, 7, 2) == 1.0
            @test ESFEX.storage_availability(zeros(0, 2), 7, 1) == 1.0
            @test ESFEX.firm_capacity_credit(none, 1, [3, 4]; variable = false) == 0.9
            @test ESFEX.firm_capacity_credit(none, 1, [3, 4]; variable = false,
                                             outage = t -> t == 3 ? 0.0 : 1.0) == 0.45
            # A scheduled outage is on top of it
            unit = ESFEX.with_fields(mkgen("U", "Non-renewable", "Gas", [1.0, 1.0], zeros(2),
                                           none; nb = 2, H = 0))
            (out,) = ESFEX.with_day_outages([unit], Dict((1, 0) => [1.0, 0.5]), [1, 2], 1, 2)
            @test out.availability ≈ [0.9 1.0; 0.45 0.5]

            # A matrix is a profile with a column per bus, as given
            m = [0.5 1.0; 0.25 0.75]
            d = convert(UnitProfile, m)
            @test d == m && !ESFEX.is_uniform(d) && d.data === m
            @test convert(UnitProfile, d) === d
            @test d[[2], :] == [0.25 0.75] && d[:, [2]] == reshape([1.0, 0.75], 2, 1)
            @test size(UnitProfile(zeros(0, 5))) == (0, 5)
            @test_throws DimensionMismatch UnitProfile(zeros(2, 3), 4)

            # The dispatch reads either the same way
            H = 3
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            line = TransmissionLineData("l1", 1, 2, 100.0, 0.1, 0.0, 0.0, 100.0, 220.0,
                                        1, 50.0, "AC")
            net2 = NetworkConfig(2, 2, buses, [1, 2], [0 100.0; 100.0 0], zeros(2, 2),
                100.0, 0.4, 220.0, 0.6, 1, [0.0, 0.0], [0.0, 0.0],
                [line], TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
            function dispatch(avail)
                pv = mkgen("PV", "Renewable", "Sun", [40.0, 40.0], [0.0, 0.0], avail;
                           nb = 2, H = H)
                gas = mkgen("Gas", "Non-renewable", "Gas", [100.0, 100.0],
                            [1.0e-5, 2.0e-5], ones(H, 2); nb = 2, H = H)
                input = PowerSystemInput(
                    name = "profile", year = 2025, network = net2, generators = [pv, gas],
                    batteries = BatteryConfig[], demand = fill(30.0, H, 2),
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    curtailment_cost = 1.0e-6,
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                return pv, extract_solution(model, vars, input)
            end
            pv_one, res_one = dispatch(UnitProfile(reshape(col, H, 1), 2))
            pv_all, res_all = dispatch(repeat(col, 1, 2))
            @test size(pv_one.availability.data) == (H, 1)
            @test size(pv_all.availability.data) == (H, 2)
            @test res_one.objective ≈ res_all.objective rtol = 1e-12
            @test res_one.gen_output ≈ res_all.gen_output atol = 1e-9
            @test res_one.gen_output[1, 2, :] ≈ 40.0 .* col atol = 1e-6

            # The master's day keeps the column: rows 2, 3, 1, 2 of the profile
            day = ESFEX.generators_for_day([pv_one], 2, 4)[1]
            @test day.availability isa UnitProfile
            @test size(day.availability) == (4, 2) && size(day.availability.data) == (4, 1)
            @test day.availability[:, 2] == col[[2, 3, 1, 2]]
            @test size(day.reservoir_inflow) == (4, 2)
        end

        @testset "economic dispatch (single bus)" begin
            H = 2
            gen = mkgen("GasCC", "Non-renewable", "Gas", [100.0],
                        [30.0], ones(H, 1); nb = 1, H = H)
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            input = PowerSystemInput(
                name = "ed", year = 2025, network = net, generators = [gen],
                batteries = BatteryConfig[], demand = reshape([50.0, 60.0], H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                mode = "economic_dispatch", solver_name = "highs", verbose = false)

            model, vars = create_power_system(input)
            # dcopf with HiGHS: built without the bridge layer
            @test !(ESFEX.JuMP.backend(model).optimizer isa ESFEX.MOI.Bridges.LazyBridgeOptimizer)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            res = extract_solution(model, vars, input)
            @test res.total_demand ≈ 110.0
            @test res.total_generation ≈ 110.0 atol = 1e-6   # gen serves all load
            @test res.load_shed_total ≈ 0.0 atol = 1e-6      # nothing shed
            @test isfinite(res.objective) && res.objective > 0
            @test size(res.gen_output) == (1, 1, H)

            # Operating budget (COST-1) over the committed step 1 only: half
            # of its fuel (50 MW × 30 $/MWh). A MWh over the budget would
            # cost 30 × 1001 $ against a VOLL of 10 000 $/MWh, so half the
            # load is shed; step 2 (the overlap tail) is not capped.
            bmodel, bvars = create_power_system(input)
            cs = ESFEX.committed_steps(bvars, H, 1)
            add_operating_budget!(bmodel, 0.5 * 50.0 * 30.0; committed = cs)
            optimize!(bmodel)
            bres = extract_solution(bmodel, bvars, input; committed = cs)
            @test bres.gen_output[1, 1, :] ≈ [25.0, 60.0] atol = 1e-6
            @test bres.cost_breakdown.operating_budget_excess ≈ 0.0 atol = 1e-12
            @test bres.cost_breakdown.fuel_cost ≈ 0.5 * 50.0 * 30.0 rtol = 1e-9
            # A budget below what cannot be avoided: the excess is reported
            # and priced, and the objective is the sum of the components
            fmodel, fvars = create_power_system(input)
            add_operating_budget!(fmodel, -1.0)   # clamped to 0
            fix(fvars.gen_output[1, 1, 1], 10.0; force = true)
            optimize!(fmodel)
            fres = extract_solution(fmodel, fvars, input)
            cb = fres.cost_breakdown
            @test cb.operating_budget_excess ≈ 10.0 * 30.0 rtol = 1e-9
            @test cb.operating_budget_penalty ≈ ESFEX.OPERATING_BUDGET_PENALTY * 10.0 * 30.0 rtol = 1e-9
            parts = sum(getfield(cb, f) for f in fieldnames(typeof(cb))
                        if f ∉ (:total, :pe_electrolyzer_cost, :v2g_compensation,
                                 :operating_budget_excess))
            @test parts ≈ cb.total rtol = 1e-9

            # The budget the master's plan leaves has the master's price of a
            # \$ over it. At 5 \$ per \$ a MWh over the budget costs 30 × 6 \$,
            # less than the load shed: the load is served and the excess paid
            pmodel, pvars = create_power_system(input)
            pcs = ESFEX.committed_steps(pvars, H, 1)
            add_operating_budget!(pmodel, 0.5 * 50.0 * 30.0; committed = pcs, penalty = 5.0)
            optimize!(pmodel)
            pres = extract_solution(pmodel, pvars, input; committed = pcs)
            @test pres.gen_output[1, 1, :] ≈ [50.0, 60.0] atol = 1e-6
            @test pres.cost_breakdown.operating_budget_excess ≈ 0.5 * 50.0 * 30.0 rtol = 1e-9
            @test pres.cost_breakdown.operating_budget_penalty ≈ 5.0 * 0.5 * 50.0 * 30.0 rtol = 1e-9

            # The year's mid-term run holds the budget over all its steps
            # and gives what each step spends. No row, no profile; with
            # fuel for 80 of the 110 MWh the steps' spending is their fuel
            @test isempty(ESFEX.operating_spend_profile(model, vars))
            ymodel, yvars = create_power_system(input)
            add_operating_budget!(ymodel, 80.0 * 30.0)
            optimize!(ymodel)
            yres = extract_solution(ymodel, yvars, input)
            spend = ESFEX.operating_spend_profile(ymodel, yvars)
            @test spend ≈ 30.0 .* yres.gen_output[1, 1, :] atol = 1e-6
            @test sum(spend) ≈ 80.0 * 30.0 rtol = 1e-9
            @test yres.load_shed_total ≈ 30.0 atol = 1e-6
            # A term counts at the step of its variable, a constant evenly
            ex = 2.0 * yvars.gen_output[1, 1, 2] + 10.0
            @test ESFEX.step_values(yvars, H, ex) ≈
                  [5.0, 2.0 * yres.gen_output[1, 1, 2] + 5.0] atol = 1e-6
        end

        @testset "growth cap of the renewable share in a window" begin
            # 100 MW of PV at no cost and gas at 30 \$/MWh for a load of 50,
            # 60, 40 and 30 MW in steps of 2 h: without a cap the PV serves
            # all of it
            H = 4
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            units = [mkgen("PV", "Renewable", "Sun", [100.0], [0.0], ones(H, 1); nb = 1, H = H),
                     mkgen("GasCC", "Non-renewable", "Gas", [100.0], [30.0], ones(H, 1);
                           nb = 1, H = H)]
            input = PowerSystemInput(
                name = "cap", year = 2025, network = net, generators = units,
                batteries = BatteryConfig[], demand = reshape([50.0, 60.0, 40.0, 30.0], H, 1),
                temporal = TemporalConfig(H, 2, H, 0, H, H, 1, 1, 1),
                reserve_static_default_ratio = 0.0,
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            free, fvars = create_power_system(input)
            optimize!(free)
            @test [value(fvars.gen_output[1, 1, t]) for t in 1:H] ≈ [50.0, 60.0, 40.0, 30.0] atol = 1e-6
            @test isempty(ESFEX.window_re_cap_values(free))
            @test isempty(ESFEX.window_re_cap_profile(free))

            # The two committed steps may use 140 MWh of the 220 MWh their
            # load takes: the gas makes up the other 80 MWh, and the overlap
            # tail is not capped
            model, vars = create_power_system(input)
            cs = ESFEX.committed_steps(vars, H, 2)
            ESFEX.add_window_re_cap!(model, vars, input, [([1], 140.0)]; keep = 2)
            optimize!(model)
            res = extract_solution(model, vars, input; committed = cs)
            @test 2.0 * sum(res.gen_output[1, 1, 1:2]) ≈ 140.0 atol = 1e-6
            @test 2.0 * sum(res.gen_output[2, 1, 1:2]) ≈ 80.0 atol = 1e-6
            @test res.gen_output[1, 1, 3:4] ≈ [40.0, 30.0] atol = 1e-6
            @test res.load_shed_total ≈ 0.0 atol = 1e-6
            energy, over = only(ESFEX.window_re_cap_values(model))
            @test energy ≈ 140.0 atol = 1e-6
            @test over ≈ 0.0 atol = 1e-9
            # The renewable energy of each step: what the year's mid-term
            # run gives the windows their part of the cap with
            @test only(ESFEX.window_re_cap_profile(model)) ≈ 2.0 .* res.gen_output[1, 1, :] atol = 1e-6
            @test res.cost_breakdown.re_growth_cap_cost ≈ 0.0 atol = 1e-9
            @test res.cost_breakdown.fuel_cost ≈ 80.0 * 30.0 rtol = 1e-9
            @test constraint_by_name(model, "re_growth_cap_s1") !== nothing

            # Renewable output that cannot be curtailed: what is above the
            # allowance is reported and priced as the load shed, and the
            # objective is the sum of the components
            hard, hvars = create_power_system(input)
            hcs = ESFEX.committed_steps(hvars, H, 1)
            ESFEX.add_window_re_cap!(hard, hvars, input, [([1], 40.0)]; keep = 1)
            fix(hvars.gen_output[1, 1, 1], 50.0; force = true)
            optimize!(hard)
            hres = extract_solution(hard, hvars, input; committed = hcs)
            energy, over = only(ESFEX.window_re_cap_values(hard))
            @test energy ≈ 100.0 atol = 1e-6
            @test over ≈ 60.0 atol = 1e-6
            price = ESFEX.window_re_cap_penalty(input, [1])
            @test price == max(input.loss_of_load_penalty,
                               ESFEX.re_shortfall_penalty(input.fre_penetration_penalty))
            cb = hres.cost_breakdown
            @test cb.re_growth_cap_cost ≈ 60.0 * price rtol = 1e-9
            parts = sum(getfield(cb, f) for f in fieldnames(typeof(cb))
                        if f ∉ (:total, :pe_electrolyzer_cost, :v2g_compensation,
                                 :operating_budget_excess))
            @test parts ≈ cb.total rtol = 1e-9

            # The window with its look-ahead may use 200 MWh, and its two
            # committed steps 140 MWh of them: the 360 MWh of load take all
            # the 200, and the committed steps no more than theirs
            look, lvars = create_power_system(input)
            ESFEX.add_window_re_cap!(look, lvars, input, [([1], 140.0, 200.0)]; keep = 2)
            optimize!(look)
            @test 2.0 * sum(value(lvars.gen_output[1, 1, t]) for t in 1:H) ≈ 200.0 atol = 1e-6
            @test 2.0 * sum(value(lvars.gen_output[1, 1, t]) for t in 1:2) <= 140.0 + 1e-6
            @test constraint_by_name(look, "re_growth_cap_ahead_s1") !== nothing
            @test only(ESFEX.window_re_cap_values(look))[1] ≈
                  2.0 * sum(value(lvars.gen_output[1, 1, t]) for t in 1:2) atol = 1e-6
            @test sum(only(ESFEX.window_re_cap_profile(look))) ≈ 200.0 atol = 1e-6
            # No such row without look-ahead steps or without a limit for them
            for (cap, keep) in ((([1], 140.0, 200.0), H), (([1], 140.0, Inf), 2))
                none, nvars = create_power_system(input)
                ESFEX.add_window_re_cap!(none, nvars, input, [cap]; keep = keep)
                @test constraint_by_name(none, "re_growth_cap_ahead_s1") === nothing
            end

            # What the committed steps are over is paid once: with the first
            # step's 100 MWh that cannot be curtailed and 40 MWh for the
            # window, the other steps use none and nothing more is paid
            once, ovars = create_power_system(input)
            ESFEX.add_window_re_cap!(once, ovars, input, [([1], 40.0, 40.0)]; keep = 1)
            fix(ovars.gen_output[1, 1, 1], 50.0; force = true)
            optimize!(once)
            @test only(ESFEX.window_re_cap_values(once))[2] ≈ 60.0 atol = 1e-6
            @test only(ESFEX.window_re_cap_profile(once)) ≈ [100.0, 0.0, 0.0, 0.0] atol = 1e-6
            @test value(once.ext[:cost_expressions][:re_growth_cap_cost]) ≈ 60.0 * price rtol = 1e-9

            # The look-ahead may use what the committed steps leave: 90 MW of
            # gas for a load of 100 MW in the look-ahead, and 20 MWh for the
            # window. The committed steps, which the gas can serve, use none
            # of it, and the look-ahead sheds no load
            gas90 = mkgen("GasCC", "Non-renewable", "Gas", [90.0], [30.0], ones(H, 1);
                          nb = 1, H = H)
            binput = PowerSystemInput(
                name = "cap", year = 2025, network = net, generators = [units[1], gas90],
                batteries = BatteryConfig[], demand = reshape([50.0, 50.0, 100.0, 100.0], H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                reserve_static_default_ratio = 0.0,
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            bm, bvars = create_power_system(binput)
            ESFEX.add_window_re_cap!(bm, bvars, binput, [([1], 20.0, 20.0)]; keep = 2)
            optimize!(bm)
            @test only(ESFEX.window_re_cap_profile(bm)) ≈ [0.0, 0.0, 10.0, 10.0] atol = 1e-6
            energy, over = only(ESFEX.window_re_cap_values(bm))
            @test energy ≈ 0.0 atol = 1e-6
            @test over ≈ 0.0 atol = 1e-9
            @test sum(value(bvars.load_shed[1, t]) for t in 1:H) ≈ 0.0 atol = 1e-6
            @test value(bm.ext[:cost_expressions][:re_growth_cap_cost]) ≈ 0.0 atol = 1e-9

            # Two systems, a node each, joined by a line: each one's cap
            # holds its own renewables
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            line = TransmissionLineData("l1", 1, 2, 100.0, 0.1, 0.0, 0.0, 100.0, 220.0,
                                        1, 50.0, "AC")
            net2 = NetworkConfig(2, 2, buses, [1, 2], [0 100.0; 100.0 0], zeros(2, 2),
                100.0, 0.4, 220.0, 0.6, 1, [0.0, 0.0], [0.0, 0.0],
                [line], TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
            units2 = [mkgen("PV", "Renewable", "Sun", [100.0, 100.0], [0.0, 0.0], ones(H, 2);
                            nb = 2, H = H),
                      mkgen("Gas", "Non-renewable", "Gas", [100.0, 100.0], [30.0, 30.0],
                            ones(H, 2); nb = 2, H = H)]
            input2 = PowerSystemInput(
                name = "cap2", year = 2025, network = net2, generators = units2,
                batteries = BatteryConfig[], demand = fill(50.0, H, 2),
                temporal = TemporalConfig(H, 2, H, 0, H, H, 1, 1, 1),
                reserve_static_default_ratio = 0.0,
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            two, tvars = create_power_system(input2)
            ESFEX.add_window_re_cap!(two, tvars, input2, [([1], 100.0), ([2], 300.0)])
            optimize!(two)
            @test string(termination_status(two)) == "OPTIMAL"
            (e1, o1), (e2, o2) = ESFEX.window_re_cap_values(two)
            @test e1 ≈ 100.0 atol = 1e-6
            @test e2 ≈ 300.0 atol = 1e-6
            @test o1 + o2 ≈ 0.0 atol = 1e-9
            @test 2.0 * sum(value.(tvars.gen_output[1, 1, :])) ≈ 100.0 atol = 1e-6
        end

        @testset "AC verification of a DC dispatch with several buses per node" begin
            # Two nodes, four buses on a path 1-2-3-4. Node 1: a mixed bus
            # with the generator (60 % of the demand) and a load bus (40 %).
            # Node 2: a connection bus and a load bus. The verification read
            # the node demand matrix with the bus index, so it failed on any
            # network with more buses than nodes.
            H = 2
            vbus(i, node, role, f) = BusData(i, node, 220.0, 50.0, "AC",
                                             i == 1 ? "slack" : "PQ", role, f)
            vline(i, j) = TransmissionLineData("L$(i)$(j)", i, j, 500.0, 0.1, 0.01, 0.0,
                                               10.0, 220.0, 1, 50.0, "AC")
            net = NetworkConfig(2, 4,
                [vbus(1, 1, "mixed", 0.6), vbus(2, 1, "load", 0.4),
                 vbus(3, 2, "connection", 0.0), vbus(4, 2, "load", 1.0)],
                [1, 1, 2, 2], zeros(4, 4), zeros(4, 4),
                100.0, 0.4, 220.0, 0.5, 1, zeros(4), zeros(4),
                [vline(1, 2), vline(2, 3), vline(3, 4)], TransformerData[],
                ACDCConverterData[], FrequencyConverterData[], 0.1)
            function dispatch(rated; losses = "none")
                gen = mkgen("Gas", "Non-renewable", "Gas", [rated, 0.0, 0.0, 0.0],
                            fill(30.0, 4), ones(H, 4); nb = 4, H = H)
                input = PowerSystemInput(
                    name = "acv", year = 2025, network = net, generators = [gen],
                    batteries = BatteryConfig[], demand = [50.0 30.0; 50.0 30.0],
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    reserve_static_default_ratio = 0.0, loss_model = losses,
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                return input, extract_solution(model, vars, input)
            end
            cfg = ACPowerFlowConfig()

            # Lossless DC, all load served
            input, res = dispatch(200.0)
            @test ESFEX.served_bus_load(input, res, 1) ≈ [30.0, 20.0, 0.0, 30.0] atol = 1e-6
            inj = ESFEX.dispatch_bus_injections(input, res, 1)
            @test inj ≈ [50.0, -20.0, 0.0, -30.0] atol = 1e-6
            ac = run_ac_power_flow(input, res, cfg, 1)
            @test ac.converged
            # The slack covers the AC losses; every other bus injects what
            # the dispatch scheduled
            @test ac.p_injection[2:4] ≈ inj[2:4] atol = 1e-3
            @test 0.0 < ac.total_p_losses < 1.0
            @test ac.p_injection[1] ≈ 50.0 + ac.total_p_losses atol = 1e-3
            # 0.9 lagging on the served load
            @test ac.q_injection[4] ≈ -30.0 * tan(acos(0.9)) atol = 1e-3
            @test ac.p_flow_from[3] ≈ 30.0 + ac.p_losses[3] atol = 1e-3
            @test isempty(ac.voltage_violations) && isempty(ac.line_overloads)

            # 60 MW of generation for 80 MW of demand: the load shed is not
            # injected, and it draws no reactive power
            input, res = dispatch(60.0)
            @test sum(res.load_shed[:, 1]) ≈ 20.0 atol = 1e-6
            served = ESFEX.served_bus_load(input, res, 1)
            @test sum(served) ≈ 60.0 atol = 1e-6
            inj = ESFEX.dispatch_bus_injections(input, res, 1)
            @test inj ≈ [60.0, 0.0, 0.0, 0.0] .- served atol = 1e-6
            ac = run_ac_power_flow(input, res, cfg, 2)
            @test ac.converged
            @test sum(ac.q_injection[2:4]) ≈ -sum(served[2:4]) * tan(acos(0.9)) atol = 1e-3

            # DC loss model: each bus's half of the line losses is part of
            # what it injects, so the injections add up to the losses
            input, res = dispatch(200.0; losses = "quadratic")
            @test res.line_losses !== nothing
            inj = ESFEX.dispatch_bus_injections(input, res, 1)
            @test sum(inj) ≈ sum(res.line_losses[:, 1]) atol = 1e-6
            @test sum(inj) > 0.0
            @test inj[1] ≈ res.gen_output[1, 1, 1] - 30.0 atol = 1e-6
            @test run_ac_power_flow(input, res, cfg, 1).converged

            # A solution without branch flows cannot be verified
            nf = ESFEX.with_fields(res; power_flow_by_line = nothing)
            @test_throws ArgumentError run_ac_power_flow(input, nf, cfg, 1)

            # Islands: buses 5-6 on their own line with a unit at bus 6, and
            # bus 7 with no branch. The slack bus holds the angles of its own
            # island only; with it as the one reference the Jacobian was
            # singular.
            net7 = NetworkConfig(3, 7,
                [vbus(1, 1, "mixed", 0.6), vbus(2, 1, "load", 0.4),
                 vbus(3, 2, "connection", 0.0), vbus(4, 2, "load", 1.0),
                 vbus(5, 3, "load", 0.5), vbus(6, 3, "mixed", 0.25),
                 vbus(7, 3, "load", 0.25)],
                [1, 1, 2, 2, 3, 3, 3], zeros(7, 7), zeros(7, 7),
                100.0, 0.4, 220.0, 0.5, 1, zeros(7), zeros(7),
                [vline(1, 2), vline(2, 3), vline(3, 4), vline(5, 6)], TransformerData[],
                ACDCConverterData[], FrequencyConverterData[], 0.1)
            rated(b, mw) = [i == b ? mw : 0.0 for i in 1:7]
            gens = [mkgen("Main", "Non-renewable", "Gas", rated(1, 200.0), fill(30.0, 7),
                          ones(H, 7); nb = 7, H = H),
                    mkgen("Isle", "Non-renewable", "Gas", rated(6, 100.0), fill(30.0, 7),
                          ones(H, 7); nb = 7, H = H),
                    mkgen("Sun", "Renewable", "Sun", rated(5, 300.0), zeros(7),
                          zeros(H, 7); nb = 7, H = H)]
            input = PowerSystemInput(
                name = "acv7", year = 2025, network = net7, generators = gens,
                batteries = BatteryConfig[], demand = repeat([50.0 30.0 20.0], H),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                reserve_static_default_ratio = 0.0, loss_model = "none",
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            optimize!(model)
            res = extract_solution(model, vars, input)
            Y = build_ybus(net7.transmission_lines, TransformerData[], 7)
            @test ESFEX.ybus_islands(Y) == [[1, 2, 3, 4], [5, 6], [7]]
            # The dispatchable unit's bus, not the larger solar plant's
            @test ESFEX.island_slack_bus([5, 6], gens) == 6
            @test ESFEX.island_slack_bus([7], gens) == 7
            ac = run_ac_power_flow(input, res, cfg, 1)
            @test ac.converged
            # Bus 6 is its island's reference and feeds bus 5
            @test ac.voltage_angle[1] == 0.0
            @test ac.voltage_angle[6] > ac.voltage_angle[5]
            @test ac.voltage_magnitude[[1, 6, 7]] == ones(3)
            @test ac.p_injection[5] ≈ -10.0 atol = 1e-3
            @test ac.p_injection[6] ≈ 10.0 + ac.p_losses[4] atol = 1e-3
            @test ac.p_injection[7] ≈ 0.0 atol = 1e-9
            # Bus 7 has no unit and no branch: its 5 MW are shed
            @test res.load_shed[7, 1] ≈ 5.0 atol = 1e-6
        end

        @testset "AC verification leaves open the branches the dispatch does" begin
            # A triangle: 60 MW from bus 1 to bus 2, over L12 or by bus 3.
            # L12 has no capacity, or is on outage in hour 2: the dispatch
            # sends the 60 MW by bus 3, and so must the power flow.
            H = 2
            vbus(i) = BusData(i, i, 220.0, 50.0, "AC", i == 1 ? "slack" : "PQ", "mixed", 1.0)
            vline(i, j, cap) = TransmissionLineData("L$(i)$(j)", i, j, cap, 0.02, 0.001, 0.0,
                                                   10.0, 220.0, 1, 50.0, "AC")
            for (cap, masks) in ((0.0, Dict{String, Any}()),
                                 (100.0, Dict{String, Any}("line" => Dict("L12" => [1.0, 0.0]))))
                net = NetworkConfig(3, 3, [vbus(i) for i in 1:3], [1, 2, 3], zeros(3, 3),
                    zeros(3, 3), 100.0, 0.4, 220.0, 0.5, 1, zeros(3), zeros(3),
                    [vline(1, 2, cap), vline(1, 3, 100.0), vline(2, 3, 100.0)], TransformerData[],
                    ACDCConverterData[], FrequencyConverterData[], 0.1)
                gen = mkgen("Gas", "Non-renewable", "Gas", [200.0, 0.0, 0.0], fill(30.0, 3),
                            ones(H, 3); nb = 3, H = H)
                input = PowerSystemInput(
                    name = "open", year = 2025, network = net, generators = [gen],
                    batteries = BatteryConfig[], demand = repeat([0.0 60.0 0.0], H),
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    reserve_static_default_ratio = 0.0, outage_masks = masks, loss_model = "none",
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                res = extract_solution(model, vars, input)
                for t in 1:H
                    ac = run_ac_power_flow(input, res, ACPowerFlowConfig(), t)
                    @test ac.converged
                    open12 = cap == 0.0 || t == 2
                    @test res.power_flow_by_line[1][t] ≈ (open12 ? 0.0 : 40.0) atol = 1e-6
                    @test ac.p_flow_from[1] ≈ (open12 ? 0.0 : 40.0) atol = 0.5
                    @test ac.p_flow_from[2] ≈ (open12 ? 60.0 : 20.0) atol = 0.5
                end
            end
        end

        @testset "AC verification loads the branches in MVA" begin
            # The slack bus feeds 30 MW and 14.53 MVAr (0.9 lagging) at bus 2,
            # through a transformer, and at bus 3: 33.3 MVA against ratings
            # of 32, which the 30 MW alone respect.
            vbus(i, role, f) = BusData(i, i, 220.0, 50.0, "AC", i == 1 ? "slack" : "PQ", role, f)
            vline(id, i, j, cap, type) = TransmissionLineData(id, i, j, cap, 0.02, 0.01, 0.0,
                                                             10.0, 220.0, 1, 50.0, type)
            # A ratio no tap reaches, 3.33, is taken as 1
            trafo = TransformerData("T", 1, 2, 220.0, 66.0, 32.0, 0.02, 0.001, 0.02,
                                    220.0 / 66.0, 0.0)
            function verify(lines, trafos, demand; losses = "none", tap = (0.5, 2.0))
                n = length(demand)
                net = NetworkConfig(n, n, [vbus(i, "mixed", 1.0) for i in 1:n], collect(1:n),
                                    zeros(n, n), zeros(n, n), 100.0, 0.4, 220.0, 0.5, 1,
                                    zeros(n), zeros(n), lines, trafos,
                                    ACDCConverterData[], FrequencyConverterData[], 0.1)
                gen = mkgen("Gas", "Non-renewable", "Gas", [i == 1 ? 200.0 : 0.0 for i in 1:n],
                            fill(30.0, n), ones(1, n); nb = n, H = 1)
                input = PowerSystemInput(
                    name = "mva", year = 2025, network = net, generators = [gen],
                    batteries = BatteryConfig[], demand = reshape(demand, 1, n),
                    temporal = TemporalConfig(1, 1, 1, 0, 1, 1, 1, 1, 1),
                    reserve_static_default_ratio = 0.0, loss_model = losses,
                    acopf_tap_ratio_min = tap[1], acopf_tap_ratio_max = tap[2],
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                res = extract_solution(model, vars, input)
                return res, run_ac_power_flow(input, res, ACPowerFlowConfig(), 1)
            end

            res, ac = verify([vline("L", 1, 3, 32.0, "AC")], [trafo], [0.0, 30.0, 30.0])
            @test ac.converged
            for k in 1:2   # the line, then the transformer
                @test abs(res.power_flow_by_line[k][1]) ≈ 30.0 atol = 1e-6
                @test 30.0 < ac.p_flow_from[k] < 32.0
                @test ac.p_flow_to[k] ≈ -30.0 atol = 1e-3
                @test ac.q_flow_to[k] ≈ -30.0 * tan(acos(0.9)) atol = 1e-3
                @test ac.s_flow[k] ≈ hypot(ac.p_flow_from[k], ac.q_flow_from[k])
                @test 30.0 / 0.9 < ac.s_flow[k] < 34.0
            end
            @test ac.line_overloads == [(1, ac.s_flow[1], 32.0), (2, ac.s_flow[2], 32.0)]

            # A tap within the limits moves the voltage of the to side; the
            # limits are the user's (`tap_ratio_min`, `tap_ratio_max`)
            tapped(t) = TransformerData("T", 1, 2, 220.0, 66.0, 100.0, 0.02, 0.001, 0.02, t, 0.0)
            volts(t; kw...) = verify([vline("L", 1, 3, 100.0, "AC")], [tapped(t)],
                                     [0.0, 30.0, 30.0]; kw...)[2].voltage_magnitude[2]
            @test volts(1.05) ≈ volts(1.0) / 1.05 atol = 2e-3
            @test volts(1.05; tap = (0.99, 1.01)) == volts(1.0)

            # A DC line carries what the dispatch sets, within its rating; its
            # losses, half at each end, are not an overload
            res, ac = verify([vline("DC", 1, 2, 30.0, "DC")], TransformerData[], [0.0, 29.95];
                             losses = "quadratic")
            @test res.power_flow_by_line[1][1] ≈ 30.0 atol = 0.05
            @test res.line_losses[1, 1] > 0.0
            # Neither is a branch without a rating (0)
            @test isempty(ESFEX.branch_overloads([5.0, 40.0, 40.0],
                [vline("no rating", 1, 2, 0.0, "AC"), vline("DC", 1, 2, 30.0, "DC")],
                [TransformerData("T0", 1, 2, 220.0, 66.0, 0.0, 0.02, 0.001, 0.02, 1.0, 0.0)]))
            @test isempty(ac.line_overloads)

            # The Studio's power flow uses the same check
            gui = ESFEX.GuiACPowerFlowInput(3, ["a", "b", "c"], [220.0, 66.0, 220.0], [3, 1, 1],
                zeros(3), zeros(3), [0.0, 30.0, 30.0], [0.0, 1.0, 1.0] .* 30.0 .* tan(acos(0.9)),
                [1], [3], [0.01], [0.02], [0.0], [32.0], ["L"],
                [1], [2], [0.001], [0.02], [220.0 / 66.0], [32.0], [0.02], ["T"])
            ac = ESFEX.solve_gui_ac_power_flow(gui)
            @test ac.converged
            @test [o[1] for o in ac.line_overloads] == [1, 2]
        end

        @testset "units retire at the end of life_time, degraded or not" begin
            # Only degraded units were retired: with degradation 0 a unit past
            # its life_time kept its full capacity in the dispatch (the master
            # retires it), and was charged fixed O&M on it.
            H = 2
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            function run_old(age; deg = 0.0, year = 2025)
                old = ESFEX.with_fields(
                    mkgen("Old", "Non-renewable", "Gas", [100.0], [3.0e-5],
                          ones(H, 1); nb = 1, H = H);
                    initial_age = [age], degradation_rate = [deg], fixed_cost = [1.0e-3])
                input = PowerSystemInput(
                    name = "eol", year = year, base_year = 2025, network = net,
                    generators = [old], batteries = BatteryConfig[],
                    demand = reshape([50.0, 50.0], H, 1),
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                optimize!(model)
                res = extract_solution(model, vars, input)
                return res.total_generation, res.load_shed_total,
                       res.cost_breakdown.fixed_om_cost
            end
            # life_time 30 (mkgen): within it the unit serves the load
            gen, shed, fom = run_old(29.0)
            @test gen ≈ 100.0 atol = 1e-6
            @test shed ≈ 0.0 atol = 1e-6
            @test fom > 0
            # past it, without degradation: retired, no fixed O&M
            gen, shed, fom = run_old(31.0)
            @test gen ≈ 0.0 atol = 1e-6
            @test shed ≈ 100.0 atol = 1e-6
            @test fom ≈ 0.0 atol = 1e-12
            # it ages with the simulation year: 29 + 2 years
            gen, _, _ = run_old(29.0; year = 2027)
            @test gen ≈ 0.0 atol = 1e-6
            # with degradation (as before)
            gen, _, _ = run_old(31.0; deg = 0.01)
            @test gen ≈ 0.0 atol = 1e-6
            # A unit that enters service in 2027 has age -2 in 2025: nothing
            # of it until then, and new (not "less than new") from that year
            for year in (2025, 2026)
                gen, shed, fom = run_old(-2.0; deg = 0.01, year = year)
                @test gen ≈ 0.0 atol = 1e-6
                @test shed ≈ 100.0 atol = 1e-6
                @test fom ≈ 0.0 atol = 1e-12
            end
            gen, shed, fom = run_old(-2.0; deg = 0.01, year = 2027)
            @test gen ≈ 100.0 atol = 1e-6
            @test fom ≈ run_old(0.0)[3] rtol = 1e-9
            # Batteries alike
            yr = (year = 2025, base_year = 2025)
            bat(age) = BatteryConfig("Li1", [40.0], [20.0], [20.0], [0.95], [0.95],
                                     [0.0], [1.0], [0.5], [0.0], [0.0], [0.0],
                                     [10.0], [age], [0.0], 0.0, 100.0, [0.0],
                                     [0.0], false, "AC", [0.0], [0.0], [0.0])
            @test ESFEX.battery_power_limits(bat(9.0), 1, yr) == (40.0, 20.0, 20.0)
            @test ESFEX.battery_power_limits(bat(10.0), 1, yr) == (0.0, 0.0, 0.0)
            @test ESFEX.battery_power_limits(bat(-1.0), 1, yr) == (0.0, 0.0, 0.0)
            @test ESFEX.battery_power_limits(bat(-1.0), 1, (year = 2026, base_year = 2025)) ==
                  (40.0, 20.0, 20.0)
        end

        @testset "charge and discharge share the converter" begin
            # Curtailment costs 20 $/MWh, so a bus with a surplus has a price
            # of -20 $/MWh, and a battery whose round trip loses 9.75 % for
            # 1.85 $ per MWh charged earns by charging and discharging in
            # the same step. The "mutual exclusivity" was a status in [0, 1]
            # with M = twice the power: it restricted nothing, and the
            # battery ran both flows at full power, which no converter does.
            # One converter: charge / P_ch + discharge / P_dis <= 1.
            H = 24
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            sun = [max(0.0, sin(pi * (h - 6) / 12)) for h in 1:H]
            pv = mkgen("PV", "Renewable", "Sun", [150.0], [0.0], reshape(sun, H, 1);
                       nb = 1, H = H)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [50.0], ones(H, 1);
                        nb = 1, H = H)
            bat(pc, pd) = BatteryConfig("Li", [40.0], [pc], [pd], [0.95], [0.95],
                                        [0.0], [1.0], [0.5], [0.0], [0.0], [0.0],
                                        [20.0], [0.0], [0.0], 0.0, 100.0, [0.5],
                                        [0.0], false, "AC", [0.0], [1.0], [1.0])
            function flows(b; ev = nothing)
                inp = PowerSystemInput(name = "conv", year = 2025, network = net,
                    generators = [pv, gas], batteries = b === nothing ? BatteryConfig[] : [b],
                    demand = fill(60.0, H, 1),
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    loss_of_load_penalty = 1000.0, curtailment_cost = 20.0,
                    ev_config = ev,
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                m, v = create_power_system(inp)
                optimize!(m)
                @test string(termination_status(m)) == "OPTIMAL"
                return m, v, extract_solution(m, v, inp)
            end
            m, v, r = flows(bat(20.0, 20.0))
            c = [value(v.bat_charge[1, 1, t]) for t in 1:H]
            d = [value(v.bat_discharge[1, 1, t]) for t in 1:H]
            @test maximum(c .+ d) <= 20.0 + 1e-6
            # The surplus is priced at the curtailment cost, and within the
            # converter both flows still run there: alternating in the step
            @test minimum(r.energy_prices) ≈ -20.0 atol = 1e-6
            @test sum(min.(c, d)) > 1.0
            @test !hasproperty(v, :bat_charge_status)
            @test !any(x -> occursin("bat_cs", name(x)), all_variables(m))
            @test isempty(unconstrained_variables(m))

            # Twice the charge power: each flow takes its own share
            m2, v2, _ = flows(bat(40.0, 20.0))
            c2 = [value(v2.bat_charge[1, 1, t]) for t in 1:H]
            d2 = [value(v2.bat_discharge[1, 1, t]) for t in 1:H]
            @test maximum(c2 ./ 40.0 .+ d2 ./ 20.0) <= 1.0 + 1e-6
            @test maximum(c2) > 20.0 + 1e-3
            # A unit with one flow only keeps that flow's limit
            _, v3, _ = flows(bat(20.0, 0.0))
            @test sum(value(v3.bat_discharge[1, 1, t]) for t in 1:H) ≈ 0.0 atol = 1e-6
            _, v4, _ = flows(bat(0.0, 20.0))
            @test sum(value(v4.bat_charge[1, 1, t]) for t in 1:H) ≈ 0.0 atol = 1e-6

            # The EV fleet alike: a vehicle that charges does not discharge.
            # 1000 vehicles × 7 kW each way, 19 % round-trip loss
            ev = EVConfig([1000.0], 50.0, 7.0, 7.0, 0.9, 0.9, 0.2, 1.0, 0.5,
                          ones(H, 1), fill(0.5, H, 1), 0.0, 1.0e6, Float64[])
            me, ve, re = flows(nothing; ev = ev)
            @test maximum(re.ev_charging[1, :] ./ 7.0 .+ re.ev_v2g[1, :] ./ 7.0) <= 1.0 + 1e-6
            @test sum(min.(re.ev_charging[1, :], re.ev_v2g[1, :])) > 0.1
            @test !hasproperty(ve, :ev_charge_status)
            @test !any(x -> occursin("ev_charge_status", name(x)), all_variables(me))
            @test isempty(unconstrained_variables(me))
        end

        @testset "RE target shortfall: one slack for the one row" begin
            # The dispatch's RE target is one row over the window. Its slack
            # was a variable per node and step: without a target they were in
            # no constraint, and with one the solver placed the whole
            # shortfall in any step, so a rolling window counted all of it or
            # none by where it fell. One variable, in MWh over the window,
            # and none without a target. 40 MW of PV against 100 MW of load
            # and an 80 % target: 40 MW short at every step.
            H = 24
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            pv = mkgen("PV", "Renewable", "Sun", [40.0], [0.0], ones(H, 1); nb = 1, H = H)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [1.0e-4], ones(H, 1);
                        nb = 1, H = H)
            mk(target; res = 1) = PowerSystemInput(name = "re", year = 2025, network = net,
                generators = [pv, gas], batteries = BatteryConfig[],
                demand = fill(100.0, H, 1),
                temporal = TemporalConfig(H, res, H, 0, H, H, 1, 1, 1),
                re_penetration_target = target, loss_of_load_penalty = 1000.0,
                fre_penetration_penalty = 100.0, reserve_static_default_ratio = 0.1,
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            slacks(m) = [v for v in all_variables(m) if occursin("shortfall", name(v)) ||
                                                        occursin("fre_", name(v))]

            # No target: no slack, and no variable outside every constraint
            inp0 = mk(0.0)
            m0, v0 = create_power_system(inp0)
            @test v0.re_target_shortfall === nothing
            @test isempty(slacks(m0))
            @test isempty(unconstrained_variables(m0))
            optimize!(m0)
            @test extract_solution(m0, v0, inp0).cost_breakdown.fre_penetration_cost == 0.0

            # A target: one slack, the window's shortfall in MWh
            inp = mk(0.8)
            m, v = create_power_system(inp)
            @test length(slacks(m)) == 1 && length(only(values(v.re_target_shortfall))) == 1
            @test isempty(unconstrained_variables(m))
            optimize!(m)
            @test value(only(v.re_target_shortfall[1])) ≈ 40.0 * H rtol = 1e-6
            full = extract_solution(m, v, inp)
            @test full.re_penetration ≈ 0.4 atol = 1e-6
            @test full.cost_breakdown.fre_penetration_cost ≈ 100.0 * 40.0 * H rtol = 1e-6
            # A rolling window keeps its share of the window's shortfall
            for keep in (6, 12, 18)
                part = extract_solution(m, v, inp; committed = ESFEX.committed_steps(v, H, keep))
                @test part.cost_breakdown.fre_penetration_cost ≈
                      100.0 * 40.0 * H * keep / H rtol = 1e-6
            end

            # Two-hour steps: 40 MW short over 48 h, at the price per MWh
            inp2 = mk(0.8; res = 2)
            m2, v2 = create_power_system(inp2)
            optimize!(m2)
            @test value(only(v2.re_target_shortfall[1])) ≈ 40.0 * 2H rtol = 1e-6
            @test extract_solution(m2, v2, inp2).cost_breakdown.fre_penetration_cost ≈
                  100.0 * 40.0 * 2H rtol = 1e-6

            # The year's mid-term run holds the target over the steps of each
            # rolling window (re_target_ranges), a row and a slack each. PV
            # of 100 MW in the first 12 h and none after: half the day's
            # generation is renewable, so a 50 % target is met over the day,
            # and windows without enough hours of PV are short of it, as
            # they will be when the dispatch solves them. Windows that
            # overlap (12 h with 4 h of look-ahead) each have their row
            sun = mkgen("PV", "Renewable", "Sun", [100.0], [0.0],
                        reshape([t <= 12 ? 1.0 : 0.0 for t in 1:H], H, 1); nb = 1, H = H)
            day(ranges) = PowerSystemInput(name = "re", year = 2025, network = net,
                generators = [sun, gas], batteries = BatteryConfig[],
                demand = fill(100.0, H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                re_penetration_target = 0.5, re_target_ranges = ranges,
                loss_of_load_penalty = 1000.0, fre_penetration_penalty = 100.0,
                reserve_static_default_ratio = 0.0,
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            for (ranges, short) in ((Tuple{Int, Int}[], [0.0]), ([(1, H)], [0.0]),
                                    ([(1, 12), (13, H)], [0.0, 600.0]),
                                    ([(1, 8), (9, 16), (17, H)], [0.0, 0.0, 400.0]),
                                    ([(1, 16), (9, H), (17, H)], [0.0, 400.0, 400.0]),
                                    ([(-3, 12), (13, 2H), (30, 40)], [0.0, 600.0]))
                dinp = day(ranges)
                rows = length(short)
                @test length(ESFEX.re_target_periods(dinp)) == rows
                dm, dv = create_power_system(dinp)
                @test length(slacks(dm)) == rows
                @test isempty(unconstrained_variables(dm))
                @test constraint_by_name(dm, "re_penetration_target") !== nothing
                @test (constraint_by_name(dm, "re_penetration_target_p2") !== nothing) == (rows > 1)
                optimize!(dm)
                @test value.(dv.re_target_shortfall[1]) ≈ short atol = 1e-6
                @test extract_solution(dm, dv, dinp).cost_breakdown.fre_penetration_cost ≈
                      100.0 * sum(short) atol = 1e-4
            end
            @test ESFEX.re_target_periods(day([(1, 16), (9, H)])) == [1:16, 9:H]
        end

        @testset "RE target: one row per system of a merged run" begin
            # The master has an RE target per system. The dispatch of a
            # merged run had one row for the whole network with the first
            # system's target: the others' targets were not asked of it, and
            # the first one's could be met with any system's renewables. Two
            # systems that exchange nothing, 100 MW of load each: A has 40 MW
            # of PV, B has 80 MW.
            H = 24
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            net = NetworkConfig(2, 2, buses, [1, 2], zeros(2, 2), zeros(2, 2),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0, 0.0], [0.0, 0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            pv = mkgen("PV", "Renewable", "Sun", [40.0, 80.0], [0.0, 0.0], ones(H, 2);
                       nb = 2, H = H)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0, 100.0], [1.0e-4, 1.0e-4],
                        ones(H, 2); nb = 2, H = H)
            systems = [CO2BudgetGroup("A", [1], Inf, 0.0), CO2BudgetGroup("B", [2], Inf, 0.0)]
            mk(targets; groups = systems, penalty = 100.0) = PowerSystemInput(name = "re", year = 2025,
                network = net, generators = [pv, gas], batteries = BatteryConfig[],
                demand = fill(100.0, H, 2),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                re_penetration_targets = targets, co2_budget_groups = groups,
                loss_of_load_penalty = 1000.0, fre_penetration_penalty = penalty,
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            function solve(targets)
                inp = mk(targets)
                m, v = create_power_system(inp)
                @test isempty(unconstrained_variables(m))
                optimize!(m)
                @test string(termination_status(m)) == "OPTIMAL"
                rows = sort!([name(c) for c in all_constraints(m; include_variable_in_set_constraints = false)
                              if startswith(name(c), "re_penetration_target")])
                short = Dict(k => value(only(x)) for (k, x) in v.re_target_shortfall)
                return (rows = rows, short = short,
                        cost = extract_solution(m, v, inp).cost_breakdown.fre_penetration_cost)
            end
            # 80 % and 90 %: A is 40 MW short, B 10 MW. One network row at
            # A's 80 % asked 160 of 200 MW: 40 MW short, B's target unseen
            both = solve([0.8, 0.9])
            @test both.rows == ["re_penetration_target[A]", "re_penetration_target[B]"]
            @test both.short[1] ≈ 40.0 * H rtol = 1e-6
            @test both.short[2] ≈ 10.0 * H rtol = 1e-6
            @test both.cost ≈ 100.0 * 50.0 * H rtol = 1e-6
            # 30 % and 90 %: A meets its own, B does not. One network row at
            # A's 30 % asked nothing more than the 120 MW of PV there are
            second = solve([0.3, 0.9])
            @test second.short[1] ≈ 0.0 atol = 1e-6
            @test second.short[2] ≈ 10.0 * H rtol = 1e-6
            # A system without a target has no row and no slack
            one = solve([0.0, 0.9])
            @test one.rows == ["re_penetration_target[B]"]
            @test collect(keys(one.short)) == [2]
            # One target per system
            @test_throws ErrorException create_power_system(mk([0.8]))
            @test [g.target for g in ESFEX.re_target_groups(mk([0.8, 0.9]))] == [0.8, 0.9]
            @test ESFEX.re_target_groups(mk(Float64[]))[1].nodes == [1, 2]
            # A penalty of 0 is the default price, as in the master, and the
            # model says nothing while it is built: the dispatch warned
            # "not configured" at every window (the run says it once)
            at_default = mk([0.8, 0.9]; penalty = 0.0)
            md, vd = @test_logs min_level = Base.CoreLogging.Warn create_power_system(at_default)
            optimize!(md)
            @test extract_solution(md, vd, at_default).cost_breakdown.fre_penetration_cost ≈
                  both.cost rtol = 1e-6
            @test ESFEX.re_shortfall_penalty(0.0) == ESFEX.DEFAULT_RE_SHORTFALL_PENALTY == 100.0
            @test ESFEX.re_shortfall_penalty(250.0) == 250.0
        end

        @testset "RE target: what a system imports counts in its share" begin
            # A has 40 MW of PV and gas for 100 MW of load, B gas for 100 MW,
            # and a 50 MW line joins them. On A's own generation alone, B's
            # gas took A closer to its target: 50 MW of it met 80 % (40 of
            # 50 MW). Whatever A imports, it uses 100 MW and is 40 MW short.
            H = 4
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            joined = [0.0 50.0; 50.0 0.0]
            line(r) = TransmissionLineData("tie", 1, 2, 50.0, 0.1, r, 0.0, 100.0, 220.0, 1,
                                           50.0, "AC")
            function solve(targets; pv = 40.0, gas_a = 100.0, flow = "dcopf", solver = "highs",
                           loss_model = "none", r = 0.0, ranges = Tuple{Int, Int}[])
                net = NetworkConfig(2, 2, buses, [1, 2], joined, zeros(2, 2), 100.0, 0.4, 220.0,
                                    0.6, 1, [0.0, 0.0], [0.0, 0.0], [line(r)], TransformerData[],
                                    ACDCConverterData[], FrequencyConverterData[], 0.1)
                units = [mkgen("PV", "Renewable", "Sun", [pv, 0.0], [0.0, 0.0], ones(H, 2);
                               nb = 2, H = H),
                         mkgen("Gas", "Non-renewable", "Gas", [gas_a, 200.0], [30.0, 50.0],
                               ones(H, 2); nb = 2, H = H)]
                inp = PowerSystemInput(name = "tie", year = 2025, network = net,
                    generators = units, batteries = BatteryConfig[], demand = fill(100.0, H, 2),
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    re_penetration_targets = targets, re_target_ranges = ranges,
                    co2_budget_groups = [CO2BudgetGroup("A", [1], Inf, 0.0),
                                         CO2BudgetGroup("B", [2], Inf, 0.0)],
                    loss_of_load_penalty = 1000.0, fre_penetration_penalty = 100.0,
                    reserve_static_default_ratio = 0.0, loss_model = loss_model,
                    power_flow_mode = flow, mode = "economic_dispatch", solver_name = solver,
                    verbose = false)
                m, v = create_power_system(inp)
                optimize!(m)
                @test string(ESFEX.termination_status(m)) in ("OPTIMAL", "LOCALLY_SOLVED")
                res = extract_solution(m, v, inp)
                return (m = m, v = v, res = res, short = value.(v.re_target_shortfall[1]),
                        flow = only(values(res.power_flow)))
            end
            base = solve([0.8, 0.0])
            @test base.short ≈ [40.0 * H] rtol = 1e-6
            # A's gas is the cheaper one: it goes to B although A misses its target
            @test base.flow ≈ fill(40.0, H) rtol = 1e-6
            # Fossil generation for export does not count against A at 100 %
            full = solve([1.0, 0.0]; pv = 100.0)
            @test full.short ≈ [0.0] atol = 1e-6
            @test full.flow ≈ fill(50.0, H) rtol = 1e-6
            @test sum(full.res.gen_output[2, 1, :]) ≈ 50.0 * H rtol = 1e-6
            # A row per stretch of steps takes the imports of its own steps
            parts = solve([0.8, 0.0]; ranges = [(1, 3), (3, 4)])
            @test parts.short ≈ [120.0, 80.0] rtol = 1e-6
            # Each system bears half of the line's loss, and the net imports add up to zero
            lossy = solve([0.8, 0.0]; loss_model = "pwl", r = 0.01, gas_a = 30.0)
            used = 100.0 * H + 0.5 * lossy.res.total_losses
            @test lossy.res.total_losses > 0.1
            @test only(lossy.short) ≈ 0.8 * used - 40.0 * H rtol = 1e-6
            nets = ESFEX.system_net_imports(lossy.v, [1, 2], 2, 1:H)
            @test value(nets[1]) ≈ 30.0 * H + 0.5 * lossy.res.total_losses rtol = 1e-6
            @test value(nets[1] + nets[2]) ≈ 0.0 atol = 1e-6
            # A system on its own: the row it had
            @test all(iszero, ESFEX.system_net_imports(lossy.v, [1, 1], 1, 1:H))
            # The AC formulations, relaxed and exact
            for (mode, solver) in (("acopf_soc", "clarabel"), ("acopf_polar", "ipopt"),
                                   ("acopf_rect", "ipopt"))
                ac = solve([0.8, 0.0]; flow = mode, solver = solver, r = 0.01, gas_a = 30.0)
                used = 100.0 * H + 0.5 * ac.res.total_losses
                @test only(ac.short) ≈ 0.8 * used - 40.0 * H rtol = 1e-4
            end
        end

        @testset "each system of a merged run keeps its prices" begin
            # Two systems apart. Both got the highest penalty of the two, and
            # the last one's data of each fuel.
            H = 4
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "slack", "mixed", 1.0)]
            net = NetworkConfig(2, 2, buses, [1, 2], zeros(2, 2), zeros(2, 2), 100.0,
                0.4, 220.0, 0.5, 1, [0.0, 0.0], [0.0, 0.0], TransmissionLineData[],
                TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
            own = NodeData(
                Dict(:loss_of_load => [1000.0, 4000.0], :co2_cost => [20.0, 7.0],
                     :curtailment_cost => [5.0, 9.0], :fre_penetration_loss => [250.0, 0.0],
                     :loss_of_reserve_static => [50.0, 70.0],
                     :loss_of_reserve_dynamic => [30.0, 40.0]),
                Dict(:emission_factor => Dict("Gas" => [0.2, 0.4])))
            pv = mkgen("PV", "Renewable", "Sun", [40.0, 40.0], [0.0, 0.0], ones(H, 2);
                       nb = 2, H = H)
            gas = mkgen("Gas", "Non-renewable", "Gas", [30.0, 30.0], [1.0, 1.0],
                        ones(H, 2); nb = 2, H = H)
            mk(; kw...) = PowerSystemInput(; name = "own", year = 2025, network = net,
                generators = [pv, gas], batteries = BatteryConfig[], demand = fill(100.0, H, 2),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                re_penetration_targets = [0.9, 0.9],
                co2_budget_groups = [CO2BudgetGroup("A", [1], Inf, 0.0),
                                     CO2BudgetGroup("B", [2], Inf, 0.0)],
                # The merged run's: the highest of each, the last system's fuel
                loss_of_load_penalty = 4000.0, co2_cost = 20.0, fuel_co2 = Dict("Gas" => 0.4),
                curtailment_cost = 9.0, fre_penetration_penalty = 250.0,
                loss_of_reserve_static = 70.0, loss_of_reserve_dynamic = 40.0,
                mode = "economic_dispatch", solver_name = "highs", verbose = false, kw...)
            inp = mk(; node_data = own)
            m, v = create_power_system(inp)
            c(x) = ESFEX.JuMP.coefficient(objective_function(m), x)
            @test [c(v.load_shed[b, 1]) for b in 1:2] == [1000.0, 4000.0]
            @test [c(only(v.re_target_shortfall[k])) for k in 1:2] == [250.0, 100.0]  # 0: the default
            for (name, want) in (("curtailment", [5.0, 9.0]), ("reserve_static_loss", [50.0, 70.0]),
                                 ("reserve_dynamic_loss", [30.0, 40.0]))
                of(n) = [c(x) for x in all_variables(m) if startswith(name_of(x), "$name[$n,")]
                name_of(x) = ESFEX.JuMP.name(x)
                for n in 1:2
                    @test isempty(of(n)) || all(==(want[n]), of(n))
                end
            end
            eff = gas.efficiency_rated[1]
            fuel_and_co2 = [c(v.gen_output[2, b, 1]) for b in 1:2]
            m0, v0 = create_power_system(mk(; co2_cost = 0.0, node_data = own))
            free = [ESFEX.JuMP.coefficient(objective_function(m0), v0.gen_output[2, b, 1]) for b in 1:2]
            @test fuel_and_co2 .- free ≈ [20.0 * 0.2, 7.0 * 0.4] ./ eff rtol = 1e-9
            optimize!(m)
            sol = extract_solution(m, v, inp)
            @test sum(sol.co2_emissions[1, :]) ≈ 30.0 * H * 0.2 / eff rtol = 1e-6
            @test sum(sol.co2_emissions[2, :]) ≈ 30.0 * H * 0.4 / eff rtol = 1e-6
            @test sol.cost_breakdown.load_shedding_cost ≈ 30.0 * H * 5000.0 rtol = 1e-6
            # A shortfall that both share is priced at the highest
            @test ESFEX.area_penalty(inp, :loss_of_load, 4000.0, 1:2) == 4000.0
            @test ESFEX.area_penalty(inp, :loss_of_load, 4000.0, [1]) == 1000.0
            # A price the systems share is not a node's
            @test ESFEX.node_penalty(inp, :ev_loss, 33.0, 2) == 33.0

            # The master: its prices, curtailment limits and fuel growth
            Hy = 2 * 8760
            gasy = mkgen("Gas", "Non-renewable", "Gas", [30.0, 30.0], [1.0, 1.0],
                         ones(Hy, 2); nb = 2, H = Hy)
            master(data; kw...) = MasterProblemInput(; years = [2025, 2026], network = net,
                generators = [gasy], batteries = BatteryConfig[], base_demand = fill(100.0, Hy, 2),
                system_node_ranges = [SystemNodeRange("A", 1, 1, 0.0), SystemNodeRange("B", 2, 1, 0.0)],
                representative_days_per_year = 1, min_day_separation = 1,
                loss_of_load_penalty = 4000.0, co2_cost = 20.0, fuel_co2 = Dict("Gas" => 0.4),
                curtailment_cost = 9.0, fre_penetration_loss_penalty = 250.0,
                max_curtailment_ratio = 1.0, fuel_price_growth = Dict("Gas" => 0.0),
                fuel_price_base_year = 2025, node_data = data, verbose = false, kw...)
            mown = NodeData(merge(own.penalties, Dict(:max_curtailment_ratio => [1.0, 0.05])),
                            merge(own.fuels, Dict(:price_growth_rate => Dict("Gas" => [0.1, 0.0]))))
            minp = master(mown)
            @test [ESFEX.co2_cost_per_mwh(minp, gasy, b) for b in 1:2] ≈
                  [20.0 * 0.2, 7.0 * 0.4] ./ eff rtol = 1e-9
            @test [ESFEX.re_shortfall_penalty(minp, n) for n in 1:2] == [250.0, 100.0]
            @test [ESFEX.re_cap_penalty(minp, n) for n in 1:2] == [1000.0, 4000.0]
            # One system without a limit does not take the other's away
            @test [ESFEX.curtailment_ratio(minp, s) for s in ESFEX.master_systems(minp)] == [1.0, 0.05]
            @test ESFEX.limits_curtailment(minp)
            @test !ESFEX.limits_curtailment(master(NodeData()))
            @test ESFEX.year_master_input(minp, 2).generators[1].fuel_cost ≈ [1.1, 1.0] rtol = 1e-12
            @test ESFEX.year_master_input(minp, 1).generators[1].fuel_cost ≈ [1.0, 1.0] rtol = 1e-12
            sc = ESFEX.scenario_master_input(minp, ScenarioMultipliers(
                carbon_price = 2.0, penalty_loss_of_load = 3.0), 1)
            @test sc.node_data.penalties[:co2_cost] == [40.0, 14.0]
            @test sc.node_data.penalties[:loss_of_load] == [3000.0, 12000.0]
            @test sc.node_data.penalties[:curtailment_cost] == [5.0, 9.0]
            # Its Benders master prices every system alike
            @test_throws "penalties that differ between systems" run_benders_decomposition(minp)
        end

        @testset "committed steps of a rolling window" begin
            # A window keeps its first `keep` steps: the totals, the cost
            # breakdown and the objective cover those, not keep/H of the window.
            H, keep = 4, 2
            gen = mkgen("GasCC", "Non-renewable", "Gas", [100.0],
                        [3.0e-5], ones(H, 1); nb = 1, H = H)
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            input = PowerSystemInput(
                name = "ed", year = 2025, network = net, generators = [gen],
                batteries = BatteryConfig[], demand = reshape([20.0, 40.0, 60.0, 80.0], H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            optimize!(model)
            full = extract_solution(model, vars, input)
            cs = ESFEX.committed_steps(vars, H, keep)
            part = extract_solution(model, vars, input; committed = cs)
            @test part.total_demand ≈ 60.0
            @test part.total_generation ≈ 60.0 atol = 1e-6
            @test part.cost_breakdown.fuel_cost ≈ 3.0e-5 * 60.0 rtol = 1e-6
            @test part.objective ≈ part.cost_breakdown.total
            @test part.objective < full.objective * keep / H   # growing load
            @test size(part.gen_output) == (1, 1, H)           # arrays: whole window
            all_kept = ESFEX.committed_steps(vars, H, H)
            @test extract_solution(model, vars, input; committed = all_kept).objective ≈
                  full.objective rtol = 1e-12
        end

        @testset "a window's solution is read from the solver once" begin
            # The extraction asks the solver for every value in one call and
            # looks each up by the variable's index: the numbers are those
            # JuMP gives one by one, and so are the costs made of them.
            H, keep = 4, 2
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            units = [mkgen("PV", "Renewable", "Sun", [100.0], [0.0], ones(H, 1); nb = 1, H = H),
                     mkgen("GasCC", "Non-renewable", "Gas", [100.0], [30.0], ones(H, 1);
                           nb = 1, H = H)]
            input = PowerSystemInput(
                name = "read", year = 2025, network = net, generators = units,
                batteries = BatteryConfig[], demand = reshape([50.0, 60.0, 40.0, 30.0], H, 1),
                temporal = TemporalConfig(H, 2, H, 0, H, H, 1, 1, 1),
                reserve_static_default_ratio = 0.0,
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            cs = ESFEX.committed_steps(vars, H, keep)
            # A slack outside the containers: its step comes from its name
            ESFEX.add_window_re_cap!(model, vars, input, [([1], 140.0)]; keep = keep)
            optimize!(model)

            vals = ESFEX.SolvedValues(model)
            @test all(vals(v) === value(v) for v in all_variables(model))
            ex = 2.0 * vars.gen_output[1, 1, 1] + 3.0 * vars.gen_output[2, 1, 2] + 1.5
            @test vals(ex) === value(ex)
            @test vals(4.0) === 4.0
            other, ovars = create_power_system(input)
            @test_throws ErrorException vals(ovars.gen_output[1, 1, 1])

            # The objective over the kept steps: from the solver's terms, and
            # from the expression JuMP builds of them
            obj = objective_function(model)
            @test ESFEX.committed_objective(cs, model; val = vals) === ESFEX.committed_value(cs, obj)
            @test ESFEX.committed_objective(cs, model) === ESFEX.committed_value(cs, obj)
            @test ESFEX.committed_value(cs, obj; val = vals) === ESFEX.committed_value(cs, obj)
            for (sym, cost) in model.ext[:cost_expressions]
                cost isa AffExpr || continue
                @test ESFEX.committed_value(cs, cost; val = vals) === ESFEX.committed_value(cs, cost)
            end
            term(i, c) = ESFEX.MOI.ScalarAffineTerm(c, ESFEX.MOI.VariableIndex(i))
            @test ESFEX._once_each([term(1, 1.0), term(3, 2.0), term(2, 0.0)])
            @test !ESFEX._once_each([term(1, 1.0), term(3, 2.0), term(1, 0.5)])
            @test ESFEX._once_each(typeof(term(1, 1.0))[])

            # The duals of rows, one call per kind of row
            rows = collect(values(vars.balance_constraints))
            @test ESFEX.row_duals(rows) == ESFEX.JuMP.dual.(rows)
            @test ESFEX.row_duals(Any[rows[2], rows[1]]) == [ESFEX.JuMP.dual(rows[2]), ESFEX.JuMP.dual(rows[1])]
            @test ESFEX.row_duals(eltype(rows)[]) == Float64[]
            res = extract_solution(model, vars, input; committed = cs)
            @test res.energy_prices ≈ [ESFEX.JuMP.dual(vars.balance_constraints[(1, t)]) / 2.0 for t in 1:H]' rtol = 1e-12
            @test res.gen_output[1, 1, :] == [value(vars.gen_output[1, 1, t]) for t in 1:H]
            @test res.objective === ESFEX.committed_value(cs, obj)
            # ... or from the values the caller has read
            same = extract_solution(model, vars, input; committed = cs, solution = vals)
            @test all(isequal(getfield(same, f), getfield(res, f))
                      for f in (:objective, :gen_output, :energy_prices, :load_shed, :total_generation))
            @test ESFEX.window_re_cap_values(model; val = vals) == ESFEX.window_re_cap_values(model)

            # A new variable's price joins the objective, linear or not
            for squared in (0.0, 1.0)
                m = ESFEX.JuMP.Model()
                a = ESFEX.JuMP.@variable(m, a)
                squared == 0 ? ESFEX.JuMP.@objective(m, Min, 2a + 1) :
                               ESFEX.JuMP.@objective(m, Min, squared * a^2 + 2a + 1)
                b = ESFEX.JuMP.@variable(m, b)
                ESFEX.add_to_objective!(m, 3.0, b)
                obj = objective_function(m)
                @test (coefficient(obj, a), coefficient(obj, b), constant(obj)) == (2.0, 3.0, 1.0)
                @test squared == 0 || coefficient(obj, a, a) == squared
            end

            # A value kept by variable, as a dictionary keeps it
            m = ESFEX.ByVariable{Float64}()
            x, y = vars.gen_output[2, 1, 3], vars.gen_output[1, 1, 1]
            @test !haskey(m, x) && get(m, x, -1.0) == -1.0 && length(m) == 0
            m[x] = 0.25
            @test haskey(m, x) && get(m, x, -1.0) == 0.25 && length(m) == 1
            @test !haskey(m, y) && get(m, y, nothing) === nothing
            m[y] = 0.5
            m[x] = 0.75
            @test get(m, x, -1.0) == 0.75 && get(m, y, -1.0) == 0.5 && length(m) == 2
            refs = ESFEX.ByVariable{VariableRef}()
            refs[x] = y
            @test get(refs, x, x) === y && get(refs, y, y) === y
        end

        @testset "sectoral shed bounded by each sector's demand" begin
            # 100 MW of load, 40 MW of gas: 60 MW must be shed. The cheap
            # sector holds only 30 MW, so the other 30 MW come out of the
            # critical sector. The per-sector cap was dropped, and all 60 MW
            # went to the cheap sector at its multiplier.
            H = 1
            gen = mkgen("Gas", "Non-renewable", "Gas", [40.0],
                        [3.0e-5], ones(H, 1); nb = 1, H = H)
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            function shed_split(sec_dem)
                input = PowerSystemInput(
                    name = "sec", year = 2025, network = net, generators = [gen],
                    batteries = BatteryConfig[], demand = reshape([100.0], H, 1),
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    sectoral_demand = Dict(k => reshape([v], H, 1) for (k, v) in sec_dem),
                    sectoral_criticality = Dict("cheap" => 1.0, "critical" => 1000.0),
                    loss_of_load_penalty = 0.01,
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                res = extract_solution(model, vars, input)
                lol = Dict(k => value(v[1, 1]) for (k, v) in vars.loss_of_load_sectoral)
                return lol, res
            end
            lol, res = shed_split(Dict("cheap" => 30.0, "critical" => 70.0))
            @test res.load_shed_total ≈ 60.0 atol = 1e-6
            @test lol["cheap"] ≈ 30.0 atol = 1e-6
            @test lol["critical"] ≈ 30.0 atol = 1e-6
            @test res.cost_breakdown.load_shedding_cost ≈
                  0.01 * (30.0 * 1.0 + 30.0 * 1000.0) rtol = 1e-6
            # Sectors covering only part of the node's demand: the rest is an
            # unclassified remainder, priced at the sectors' demand-weighted
            # mean multiplier (it was VOLL × 1, cheaper than every sector);
            # the model stays feasible.
            lol, res = shed_split(Dict("cheap" => 20.0, "critical" => 30.0))
            m = (20.0 * 1.0 + 30.0 * 1000.0) / 50.0
            @test res.load_shed_total ≈ 60.0 atol = 1e-6
            @test lol["cheap"] ≈ 20.0 atol = 1e-6       # cheapest first
            @test lol["critical"] ≈ 0.0 atol = 1e-6     # remainder (40 of 50) before it
            @test res.cost_breakdown.load_shedding_cost ≈
                  0.01 * (20.0 * 1.0 + 40.0 * m) rtol = 1e-6
            lol, res = shed_split(Dict("critical" => 50.0))
            @test res.load_shed_total ≈ 60.0 atol = 1e-6
            @test res.cost_breakdown.load_shedding_cost ≈ 0.01 * 60.0 * 1000.0 rtol = 1e-6
        end

        @testset "master: sectoral shed is part of load shed" begin
            # One bus, 100 MW of load, 40 MW of gas and nothing to build:
            # 60 MW must be shed on each representative day. The sectoral
            # shed used to be an extra injection next to load_shed, so a day
            # could shed up to ~2x its demand and the bus's own load_shed (at
            # plain VOLL) absorbed every MWh: the sector's criticality had no
            # effect on the plan's cost.
            H = 48
            gas = mkgen("Gas", "Non-renewable", "Gas", [40.0],
                        [1.0e6], ones(H, 1); nb = 1, H = H)
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            function master_shed(crit)
                inp = MasterProblemInput(
                    years = [2025], network = net, generators = [gas],
                    batteries = BatteryConfig[], base_demand = fill(100.0, H, 1),
                    target_re_penetration = 0.0, initial_re_penetration = 0.0,
                    representative_days_per_year = 1, min_day_separation = 1,
                    loss_of_load_penalty = 1.0e7,
                    sectoral_demand = Dict("cheap" => fill(30.0, H, 1),
                                           "critical" => fill(70.0, H, 1)),
                    sectoral_criticality = Dict("cheap" => 1.0, "critical" => crit),
                    verbose = false)
                model, mvars, _ = create_master_problem(inp; use_representative_days = true)
                # The master is DC: built without the bridge layer
                @test !(ESFEX.JuMP.backend(model).optimizer isa ESFEX.MOI.Bridges.LazyBridgeOptimizer)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                byname(pfx) = [v for v in all_variables(model) if startswith(name(v), pfx)]
                shed = sum(value.(byname("op_y1_d1_ll[")))
                lol_crit = sum(value.(byname("op_y1_d1_lol_critical[")))
                return objective_value(model), shed, lol_crit
            end
            obj1, shed1, _ = master_shed(1.0)
            obj2, shed2, crit2 = master_shed(1000.0)
            @test shed1 ≈ 24 * 60.0 rtol = 1e-6     # exactly the unmet load
            @test shed2 ≈ 24 * 60.0 rtol = 1e-6
            @test crit2 ≈ 24 * 30.0 rtol = 1e-6     # cheap sector holds only 30 MW
            @test obj2 > 100 * obj1                  # criticality is priced

            # Unclassified remainder (40 of 100 MW) at the sectors' weighted
            # mean (≈ 683), as in the dispatch: sectors A (κ 2) and C (κ 100)
            # are shed before it. At plain VOLL it went first.
            gas70 = mkgen("Gas", "Non-renewable", "Gas", [70.0],
                          [1.0e6], ones(H, 1); nb = 1, H = H)
            inp = MasterProblemInput(
                years = [2025], network = net, generators = [gas70],
                batteries = BatteryConfig[], base_demand = fill(100.0, H, 1),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                loss_of_load_penalty = 1.0e7,
                sectoral_demand = Dict("A" => fill(10.0, H, 1), "C" => fill(10.0, H, 1),
                                       "B" => fill(40.0, H, 1)),
                sectoral_criticality = Dict("A" => 2.0, "C" => 100.0, "B" => 1000.0),
                verbose = false)
            model, _, _ = create_master_problem(inp; use_representative_days = true)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            byname(pfx) = [v for v in all_variables(model) if startswith(name(v), pfx)]
            @test sum(value.(byname("op_y1_d1_ll["))) ≈ 24 * 30.0 rtol = 1e-6
            @test sum(value.(byname("op_y1_d1_lol_A["))) ≈ 24 * 10.0 rtol = 1e-6
            @test sum(value.(byname("op_y1_d1_lol_C["))) ≈ 24 * 10.0 rtol = 1e-6
            @test sum(value.(byname("op_y1_d1_lol_B["))) ≈ 0.0 atol = 1e-6

            # A myopic year's target comes from the horizon trajectory: the
            # override replaces RE-1 (which takes a one-year horizon to its
            # target).
            mk(ov) = MasterProblemInput(
                years = [2025], network = net, generators = [gas],
                batteries = BatteryConfig[], base_demand = fill(100.0, H, 1),
                target_re_penetration = 0.8, initial_re_penetration = 0.1,
                re_target_override = ov)
            @test calculate_target_ratios(mk(Dict{Tuple{Int,Int},Float64}()))[(1, 1)] ≈ 0.8
            @test calculate_target_ratios(mk(Dict((1, 1) => 0.42)))[(1, 1)] ≈ 0.42
        end

        @testset "master: RE increment bounds stop at 100 %" begin
            # The minimum increment chained the credited share (at most 1)
            # from the anchor: an anchor above 1 - min_inc (a myopic year
            # anchored at last year's achieved share of 107 %), or a
            # long chain, made the master infeasible in presolve. The floor
            # is now a priced target: E + slack ≥ floor × D.
            H = 48
            gas = mkgen("Gas", "Non-renewable", "Gas", [150.0],
                        [1.0e6], ones(H, 1); nb = 1, H = H)
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            function credited(years, init, lo, hi)
                inp = MasterProblemInput(
                    years = years, network = net, generators = [gas],
                    batteries = BatteryConfig[],
                    base_demand = fill(100.0, length(years) * 8760, 1),
                    target_re_penetration = 0.0, initial_re_penetration = init,
                    min_re_increment = lo, max_re_increment = hi,
                    representative_days_per_year = 1, min_day_separation = 1,
                    # No target: the floor alone
                    loss_of_load_penalty = 1.0e7, verbose = false)
                model, mvars, _ = create_master_problem(inp; use_representative_days = true)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                # The share is renewable over total generation (here all gas)
                rec = model.ext[:master_re]
                return [(value(rec[(0, 1, y)][1]) + value(mvars.slack_re_target[(0, 1, y)])) /
                        value(rec[(0, 1, y)][2]) for y in eachindex(years)]
            end
            # One-year master anchored above 100 %: the floor stays at 1
            @test credited([2028], 1.0748, 0.01, 0.10)[1] ≈ 1.0 atol = 1e-6
            # Anchor 0.995: the last step is 0.005, not 0.01
            @test credited([2028], 0.995, 0.01, 0.10)[1] ≈ 1.0 atol = 1e-6
            # Perfect foresight: 0.8 + 0.15 per year passes 1 in year 2; the
            # credited share (paid as shortfall, no renewables) is held at
            # the floor 0.95, 1, 1
            r = credited([2025, 2026, 2027], 0.8, 0.15, 0.5)
            @test r ≈ [0.95, 1.0, 1.0] atol = 1e-6
            # A minimum increment above the maximum is no longer infeasible:
            # the floor is priced, the cap holds the actual share
            @test credited([2025], 0.0, 0.2, 0.1)[1] ≈ 0.2 atol = 1e-6
            @test ESFEX.re_increment_floor(0.8, 0.15, 0) ≈ 0.8
            @test ESFEX.re_increment_floor(0.8, 0.0, 3) == 0.0
            @test ESFEX.re_increment_floor(0.8, 0.15, 1, 0.9) ≈ 0.9
            @test ESFEX.re_increment_floor(0.8, 0.15, 1) ≈ 0.95
            @test ESFEX.re_increment_floor(0.8, 0.15, 2) == 1.0
            @test ESFEX.re_increment_floor(1.2, 0.01, 0) == 1.0
            # The floor never asks for more than 100 % (year 0 is the
            # initial 0.6; the minimum step 0.3 takes year 1 to 0.9)
            mk2(init) = MasterProblemInput(
                years = [2025, 2026, 2027], network = net, generators = [gas],
                batteries = BatteryConfig[], base_demand = fill(100.0, H, 1),
                target_re_penetration = 1.0, initial_re_penetration = init,
                min_re_increment = 0.3, max_re_increment = 1.0)
            @test [calculate_target_ratios(mk2(0.6))[(1, y)] for y in 1:3] ≈ [0.9, 1.0, 1.0]

            # A Benders master that fails (a battery technology with room
            # for power and an energy limit below 0) writes its LP only into
            # debug_lp_dir; it used to go to the temp folder on every
            # verbose run.
            o = [0.0]
            broken = BatteryTechnologyConfig("Li", [1.0], [1.0], [10.0], [-1.0], 1.0, 8.0,
                                             [0.95], [0.95], o, [15.0], [0.5], [0.0], [1.0],
                                             o, o, o, false, "AC", o, [1.0])
            bad = MasterProblemInput(
                years = [2025], network = net, generators = [gas],
                batteries = BatteryConfig[], battery_technologies = [broken],
                base_demand = fill(100.0, 8760, 1),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                loss_of_load_penalty = 1.0e7, verbose = false)
            dir, tmp = mktempdir(), mktempdir()
            withenv("TMPDIR" => tmp) do
                @test_throws ErrorException run_benders_decomposition(
                    bad; max_iterations = 3, debug_lp_dir = dir)
                @test_throws ErrorException run_benders_decomposition(bad; max_iterations = 3)
            end
            @test isfile(joinpath(dir, "benders_master_failed_iter1.lp"))
            @test isempty(readdir(tmp))

            # The conflict of an infeasible master names the two bounds; a
            # model that was not found infeasible has none
            model, _, _ = create_master_problem(bad; use_representative_days = true)
            optimize!(model)
            @test sort(ESFEX.master_conflict(model)) == [
                "bat_tech_cap_inv_y1_bt1[1] ≤ -1", "bat_tech_cap_inv_y1_bt1[1] ≥ 0"]
            ok, _, _ = create_master_problem(MasterProblemInput(
                years = [2025], network = net, generators = [gas],
                batteries = BatteryConfig[], base_demand = fill(100.0, 8760, 1),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                verbose = false); use_representative_days = true)
            optimize!(ok)
            @test isempty(ESFEX.master_conflict(ok))
        end

        @testset "master: RE growth capped on the renewable share of demand (RE-3)" begin
            # Cheap PV against 100 $/MWh gas, initial share 5 %, at most
            # +10 points a year. The increments bounded only the credited
            # share (≤ renewable energy + shortfall), never the renewable
            # energy itself: the master went 5 % → 100 % in year 1 (in one
            # case 5 % → 89 %).
            years = [2025, 2026, 2027]
            Hy = length(years) * 8760
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [100.0],
                        ones(Hy, 1); nb = 1, H = Hy)
            o = [0.0]
            pv = TechnologyConfig("PV", "Renewable", "Sun", [1.0e6], [500.0], ones(Hy, 1),
                                  [1.0], [1.0], [1.0], [1.0], o, o, o, o, o, o, o, o,
                                  [25.0], o, o, 50.0, "AC", false, [1.0])
            g20(; existing_pv = 0.0, kw...) = MasterProblemInput(; years = years,
                network = net,
                generators = existing_pv > 0 ?
                    [gas, mkgen("PVold", "Renewable", "Sun", [existing_pv], [0.0],
                                ones(Hy, 1); nb = 1, H = Hy)] : [gas],
                batteries = BatteryConfig[], technologies = [pv],
                base_demand = fill(50.0, Hy, 1),
                target_re_penetration = 0.0, initial_re_penetration = 0.05,
                min_re_increment = 0.0, max_re_increment = 0.10,
                representative_days_per_year = 1, min_day_separation = 1,
                loss_of_load_penalty = 1.0e4, max_curtailment_ratio = 0.05,
                verbose = false, kw...)
            function solve_g20(inp)
                m, v, _ = create_master_problem(inp; use_representative_days = true)
                ESFEX.set_silent(m)
                optimize!(m)
                @test string(termination_status(m)) == "OPTIMAL"
                return m, v, extract_master_solution(m, v, inp)
            end
            cap = [0.15, 0.25, 0.35]

            inp = g20()
            m, v, res = solve_g20(inp)
            @test res.re_penetration_by_year ≈ cap atol = 1e-6
            @test [value(v.re_energy_ratio[(1, y)]) for y in 1:3] ≈ cap atol = 1e-6
            @test res.re_demand_share_by_system["global"] ≈ cap atol = 1e-6
            @test all(value(x) < 1e-6 for x in values(m.ext[:re_cap_slack]))
            # Measured on demand, which is data: only the renewables'
            # generation and the slack are in the row, E ≤ (5 % + 10 %) × D
            # in year 1, E₂ ≤ E₁ × D₂/D₁ + 10 % × D₂ after. On total
            # generation, energy lost in the lines raised the cap. The row is
            # in GWh, and the year's generation is its own variable
            # (re_cap_energy, defined by its row): a cap row holds one or two
            # of them and its slack, no day variable
            D = 50.0 * 8760
            u = ESFEX.RE_CAP_ROW_UNIT
            c1 = constraint_by_name(m, "re_max_increment_s1_y1")
            c2 = constraint_by_name(m, "re_max_increment_s1_y2")
            @test normalized_rhs(c1) ≈ 0.15 * D / u rtol = 1e-9
            @test normalized_rhs(c2) ≈ 0.10 * D / u rtol = 1e-9
            @test sort(name.(collect(keys(constraint_object(c2).func.terms)))) ==
                  ["re_cap_energy_s1_y1", "re_cap_energy_s1_y2", "slack_re_cap_s1_y2"]
            @test normalized_coefficient(c2, variable_by_name(m, "re_cap_energy_s1_y1")) ≈ -1.0
            d1 = constraint_by_name(m, "re_cap_energy_s1_y1")
            @test all(startswith(name(x), "tech_out_") || name(x) == "re_cap_energy_s1_y1"
                      for x in keys(constraint_object(d1).func.terms))
            @test value(variable_by_name(m, "re_cap_energy_s1_y1")) * u ≈ 0.15 * D rtol = 1e-6
            @test coefficient(objective_function(m), variable_by_name(m, "slack_re_cap_s1_y1")) ≈
                  ESFEX.re_cap_penalty(inp) * u rtol = 1e-9
            # The cap is measured from the previous year's actual share: no
            # sun in 2025 (share 0) lets 2026 reach 10 %, not 25 %
            dark = vcat(zeros(8760, 1), ones(2 * 8760, 1))
            dinp = g20(technologies = [ESFEX.with_fields(pv; availability = dark)])
            dm, _, dres = solve_g20(dinp)
            @test dres.re_penetration_by_year ≈ [0.0, 0.10, 0.20] atol = 1e-6
            dbr = run_benders_decomposition(dinp; max_iterations = 60, tolerance = 1e-7,
                                            verbose_benders = false)
            @test dbr.objective ≈ objective_value(dm) rtol = 1e-6
            @test dbr.solution.re_penetration_by_year ≈ [0.0, 0.10, 0.20] atol = 1e-4
            # TSAM periods
            tinp = g20(use_tsam = true,
                       tsam_period_start_hours = [[1], [8761], [17521]],
                       tsam_period_weights = [[365.0], [365.0], [365.0]])
            tm, tv, tres = solve_g20(tinp)
            @test tres.re_penetration_by_year ≈ cap atol = 1e-6
            # Benders: the same plan and cost
            br = run_benders_decomposition(inp; max_iterations = 60, tolerance = 1e-7,
                                           verbose_benders = false)
            @test br.objective ≈ objective_value(m) rtol = 1e-6
            @test br.solution.re_penetration_by_year ≈ cap atol = 1e-4
            # ... and the same renewable share of demand, the last year's
            # too: a myopic run measures its next year's cap from it, and
            # Benders reported 0 there
            @test br.solution.re_demand_share_by_system["global"] ≈
                  res.re_demand_share_by_system["global"] atol = 1e-4
            one = g20(years = [2025])
            @test run_benders_decomposition(one; max_iterations = 60, tolerance = 1e-7,
                      verbose_benders = false).solution.re_demand_share_by_system["global"] ≈
                  solve_g20(one)[3].re_demand_share_by_system["global"] atol = 1e-4
            # Stochastic: per scenario, each on its own renewable energy
            sc = [Scenario("lo", 0.5, ScenarioMultipliers(fuel_cost = 1.0)),
                  Scenario("hi", 0.5, ScenarioMultipliers(fuel_cost = 2.0))]
            sm, sv, _, _ = create_stochastic_master_problem(StochasticMasterInput(inp, sc, true))
            ESFEX.set_silent(sm)
            optimize!(sm)
            @test string(termination_status(sm)) == "OPTIMAL"
            for k in 1:2, y in 1:3
                e, g, _ = sm.ext[:master_re][(k, 1, y)]
                @test value(e) / value(g) <= cap[y] + 1e-6
            end
            @test [value(sv.re_energy_ratio[(1, y)]) for y in 1:3] ≈ cap atol = 1e-6
            # A myopic year measures the step from the share the year before
            # achieved (re_share_anchor), not from the initial share
            minp = g20(years = [2027], base_demand = fill(50.0, 8760, 1),
                       re_share_anchor = [0.30],
                       generators = [mkgen("Gas", "Non-renewable", "Gas", [100.0], [100.0],
                                           ones(8760, 1); nb = 1, H = 8760)],
                       technologies = [ESFEX.with_fields(pv; availability = ones(8760, 1))])
            _, _, mres = solve_g20(minp)
            @test mres.re_penetration_by_year[1] ≈ 0.40 atol = 1e-6
            # The anchor is clamped to [0, 1]
            @test ESFEX.re_share_anchor(ESFEX.with_fields(minp; re_share_anchor = [1.07]), 1) == 1.0
            @test ESFEX.re_share_anchor(inp, 1) ≈ 0.05

            # Existing renewables above the cap (30 MW = 60 % of demand,
            # curtailment limit 5 %): the excess is curtailed beyond the
            # limit (it does not count toward the share) and pays
            # curtailment_cost, not the cap slack at VOLL (round 24: 8.8 G$
            # a year in one myopic run). No PV is built; the share
            # follows the cap.
            xinp = g20(existing_pv = 30.0)
            xm, xv, xres = solve_g20(xinp)
            @test all(sum(xres.tech_investment[y][1]) < 1e-6 for y in 1:3)
            @test xres.re_penetration_by_year ≈ cap atol = 1e-6
            @test all(value(x) < 1e-6 for x in values(xm.ext[:re_cap_slack]))
            @test ESFEX.diagnose_infeasibility(xm, xv, xinp)["total_re_cap_slack"] < 1e-6
            θ, fl = re_cap_exemption(xinp, calculate_target_ratios(xinp), 1,
                                     [(1, 24, 365.0)], nothing)
            @test θ[1] ≈ 1 - 1.05 * 0.15 / 0.6
            @test fl[1] ≈ 0.15
            # The curtailed MWh (30 MW less the cap's share of 50 MW) pay
            # curtailment_cost, discounted: the objective moves by exactly that
            x0m, _, _ = solve_g20(g20(existing_pv = 30.0, curtailment_cost = 0.0))
            curtailed = [(30.0 - c * 50.0) * 8760 for c in cap]
            df = [1.05^-(y - 1) for y in 1:3]
            @test objective_value(xm) - objective_value(x0m) ≈
                  20.0 * sum(df .* curtailed) rtol = 1e-6
            xbr = run_benders_decomposition(xinp; max_iterations = 60, tolerance = 1e-7,
                                            verbose_benders = false)
            @test xbr.objective ≈ objective_value(xm) rtol = 1e-6
            @test xbr.solution.re_penetration_by_year ≈ cap atol = 1e-4
            # TSAM periods, stochastic scenarios and a myopic year too
            xtm, _, xtres = solve_g20(g20(existing_pv = 30.0, use_tsam = true,
                tsam_period_start_hours = [[1], [8761], [17521]],
                tsam_period_weights = [[365.0], [365.0], [365.0]]))
            @test xtres.re_penetration_by_year ≈ cap atol = 1e-6
            @test all(value(x) < 1e-6 for x in values(xtm.ext[:re_cap_slack]))
            xsm, xsv, _, _ = create_stochastic_master_problem(
                StochasticMasterInput(xinp, sc, true))
            ESFEX.set_silent(xsm)
            optimize!(xsm)
            @test string(termination_status(xsm)) == "OPTIMAL"
            @test [value(xsv.re_energy_ratio[(1, y)]) for y in 1:3] ≈ cap atol = 1e-6
            @test all(value(x) < 1e-6 for x in values(xsm.ext[:re_cap_slack]))
            xmy = g20(years = [2027], base_demand = fill(50.0, 8760, 1),
                      re_share_anchor = [0.30],
                      generators = [mkgen("Gas", "Non-renewable", "Gas", [100.0], [100.0],
                                          ones(8760, 1); nb = 1, H = 8760),
                                    mkgen("PVold", "Renewable", "Sun", [30.0], [0.0],
                                          ones(8760, 1); nb = 1, H = 8760)],
                      technologies = [ESFEX.with_fields(pv; availability = ones(8760, 1))])
            xmm, _, xmres = solve_g20(xmy)
            @test xmres.re_penetration_by_year[1] ≈ 0.40 atol = 1e-6
            @test value(xmm.ext[:re_cap_slack][(0, 1, 1)]) < 1e-6
            # Building above the cap still does not pay: with only 5 MW of
            # existing PV (10 %), the master builds just up to the cap
            # (curtailing new PV is held to the 5 % limit)
            _, _, lres = solve_g20(g20(existing_pv = 5.0))
            @test lres.re_penetration_by_year ≈ cap atol = 1e-6
            @test sum(lres.tech_investment[1][1]) <= (0.15 * 50 - 5.0) * 1.05 + 1e-6

            # The annual investment budget binds in every master: 4 M$ a
            # year buys 4 MW of PV (no RE cap)
            binp = g20(max_re_increment = 1.0, max_annual_investment = 4.0e6)
            bm, bv, bres = solve_g20(binp)
            @test bres.total_investment_by_year ≈ fill(4.0e6, 3) rtol = 1e-6
            # The row and its slack are in M$
            @test all(value(bv.slack_budget[y]) * ESFEX.BUDGET_ROW_UNIT < 1.0 for y in 1:3)
            @test normalized_rhs(constraint_by_name(bm, "budget_y1")) ≈ 4.0 rtol = 1e-12
            bbr = run_benders_decomposition(binp; max_iterations = 60, tolerance = 1e-7,
                                            verbose_benders = false)
            @test all(bbr.solution.total_investment_by_year .<= 4.0e6 + 100.0)
            @test bbr.objective ≈ objective_value(bm) rtol = 1e-6
            # The money counted against the budget is in the result, as in
            # the monolithic master's (Benders returned none)
            @test !isempty(bres.budget_spent) &&
                  keys(bbr.solution.budget_spent) == keys(bres.budget_spent)
            @test all(isapprox(bbr.solution.budget_spent[y], bres.budget_spent[y]; atol = 100.0)
                      for y in keys(bres.budget_spent))
            bsm, bsv, _, _ = create_stochastic_master_problem(StochasticMasterInput(binp, sc, true))
            ESFEX.set_silent(bsm)
            optimize!(bsm)
            @test extract_master_solution(bsm, bsv, binp).total_investment_by_year ≈
                  fill(4.0e6, 3) rtol = 1e-6

            # No budget (max_annual_investment = Inf, the configuration's
            # null): no budget row and no slack in any master, and the plan
            # of a budget that never binds
            ninp = g20(max_re_increment = 1.0, max_annual_investment = Inf)
            @test !ESFEX.has_budget(ninp) && ESFEX.has_budget(binp)
            nm, nv, nres = solve_g20(ninp)
            @test isempty(nv.slack_budget)
            @test constraint_by_name(nm, "budget_y1") === nothing
            hm, _, hres = solve_g20(g20(max_re_increment = 1.0, max_annual_investment = 1.0e15))
            @test objective_value(nm) ≈ objective_value(hm) rtol = 1e-9
            @test nres.total_investment_by_year ≈ hres.total_investment_by_year rtol = 1e-6
            nbr = run_benders_decomposition(ninp; max_iterations = 60, tolerance = 1e-7,
                                            verbose_benders = false)
            @test nbr.objective ≈ objective_value(nm) rtol = 1e-6
            nsm, nsv, _, _ = create_stochastic_master_problem(StochasticMasterInput(ninp, sc, true))
            @test isempty(nsv.slack_budget)
            @test constraint_by_name(nsm, "budget_y1") === nothing

            # budget_scope: total without a budget: no row, and the years'
            # operating cost is not recorded for it
            ntinp = g20(max_re_increment = 1.0, max_annual_investment = Inf, budget_total = true,
                        generators = [mkgen("Gas", "Non-renewable", "Gas", [100.0], [200.0],
                                            ones(Hy, 1); nb = 1, H = Hy)],
                        reserve_static_default_ratio = 0.0)
            @test !ESFEX.budget_counts_operation(ntinp)
            ntm, ntv, _ = solve_g20(ntinp)
            @test isempty(ntv.slack_budget)
            @test constraint_by_name(ntm, "budget_y1") === nothing
            @test !haskey(ntm.ext, :year_operating_cost)

            # budget_scope total (round 41): the year's operating cost counts
            # against the same budget. Gas at 200 $/MWh: a MW of PV (1 M$)
            # saves 1.75 M$ of fuel in its first year, so building lowers the
            # year's spending. Investment scope: 40 M$ buys 40 MW in 2025, the
            # other 10 MW in 2026. Total scope: 50 MW at once (50 M$ and no
            # fuel, the least the year can spend), 10 M$ over the budget. No
            # static reserve here (no unit is reservable); with it, below,
            # its shortfall stays out of the budget row.
            gas200 = mkgen("Gas", "Non-renewable", "Gas", [100.0], [200.0],
                           ones(Hy, 1); nb = 1, H = Hy)
            tb(total; kw...) = g20(max_re_increment = 1.0, max_annual_investment = 4.0e7,
                                   budget_total = total, generators = [gas200],
                                   reserve_static_default_ratio = 0.0; kw...)
            ibm, ibv, ibres = solve_g20(tb(false))
            @test ibres.total_investment_by_year ≈ [4.0e7, 1.0e7, 0.0] atol = 1.0
            @test all(value(ibv.slack_budget[y]) * ESFEX.BUDGET_ROW_UNIT < 1.0 for y in 1:3)
            tbm, tbv, tbres = solve_g20(tb(true))
            @test tbres.total_investment_by_year ≈ [5.0e7, 0.0, 0.0] atol = 1.0
            @test value(tbv.slack_budget[1]) * ESFEX.BUDGET_ROW_UNIT ≈ 1.0e7 atol = 1.0
            # The overrun is reported in $ at 10 $ per $, and so is the dual
            # of the row it binds (written in M$)
            tbd = master_diagnostics(tbm, tbv, tb(true))
            over = only(r for r in tbd.slacks if r.family == "budget")
            @test over.value ≈ 1.0e7 rtol = 1e-6
            @test over.value_units == "\$"
            @test over.unit_cost ≈ 10.0 rtol = 1e-6
            @test only(r for r in tbd.binding if r.family == "budget" && r.year == 1).max_abs_dual ≈
                  10.0 rtol = 1e-6
            # The price is the case's (penalties.investment_budget_violation).
            # At 100 the plan holds the budget: 40 MW in 2025, and the load
            # its money does not serve goes unserved, which a $ more would
            # save for 88 $ (between the two prices)
            dinp = tb(true; budget_slack_penalty = 100.0)
            dbm, dbv, dbres = solve_g20(dinp)
            @test coefficient(objective_function(dbm), dbv.slack_budget[1]) ≈
                  100.0 * ESFEX.BUDGET_ROW_UNIT
            @test dbres.total_investment_by_year ≈ [4.0e7, 1.0e7, 0.0] atol = 1.0
            dbd = master_diagnostics(dbm, dbv, dinp)
            @test !any(r -> r.family == "budget", dbd.slacks)
            @test 10.0 < only(r for r in dbd.binding
                              if r.family == "budget" && r.year == 1).max_abs_dual < 100.0
            @test ESFEX.diagnose_infeasibility(tbm, tbv, tb(true))["budget_y1"] ≈ 1.0e7 rtol = 1e-6
            op = ESFEX.budget_operating_cost(tbm, tbv, tb(true))
            @test value(op[1]) ≈ 0.0 atol = 1.0
            @test objective_value(tbm) > objective_value(ibm)
            # The budget row holds the year's operating money, budget_op_y1
            # (M$), whose own row holds the operating cost as the objective
            # values it (2025 is undiscounted), in M$
            gv = first(v for v in all_variables(tbm) if startswith(name(v), "op_y1_d1_gen"))
            u = ESFEX.BUDGET_ROW_UNIT
            spend = variable_by_name(tbm, "budget_op_y1")
            @test normalized_coefficient(constraint_by_name(tbm, "budget_y1"), spend) ≈ 1.0
            @test normalized_coefficient(constraint_by_name(tbm, "budget_y1"), gv) == 0.0
            @test normalized_coefficient(constraint_by_name(tbm, "budget_op_y1"), gv) ≈
                  coefficient(objective_function(tbm), gv) / u rtol = 1e-9
            @test coefficient(objective_function(tbm), gv) > 0
            # Only money in the budget row: with the static reserve on (no
            # unit here is reservable, so it is short all year) and a CO2
            # price, the reserve shortfall and the carbon price are in the
            # objective but not in the row; the fuel is
            pinp = tb(true; reserve_static_default_ratio = 0.15, co2_cost = 100.0,
                      fuel_co2 = Dict("Gas" => 0.2))
            pm, _, _ = solve_g20(pinp)
            row = constraint_by_name(pm, "budget_op_y1")
            rl = first(v for v in all_variables(pm) if startswith(name(v), "op_y1_d1_rs_loss"))
            @test value(rl) > 0
            @test coefficient(objective_function(pm), rl) > 0
            @test normalized_coefficient(row, rl) == 0.0
            pg = first(v for v in all_variables(pm) if startswith(name(v), "op_y1_d1_gen"))
            @test normalized_coefficient(row, pg) > 0
            @test normalized_coefficient(row, pg) < coefficient(objective_function(pm), pg)
            @test normalized_coefficient(row, pg) ≈
                  coefficient(objective_function(tbm), gv) / u rtol = 1e-9   # fuel only
            # TSAM periods and stochastic scenarios too
            _, _, tbtres = solve_g20(tb(true; use_tsam = true,
                tsam_period_start_hours = [[1], [8761], [17521]],
                tsam_period_weights = [[365.0], [365.0], [365.0]]))
            @test tbtres.total_investment_by_year ≈ [5.0e7, 0.0, 0.0] atol = 1.0
            tsm, tsv, _, _ = create_stochastic_master_problem(StochasticMasterInput(tb(true), sc, true))
            ESFEX.set_silent(tsm)
            optimize!(tsm)
            @test extract_master_solution(tsm, tsv, tb(true)).total_investment_by_year ≈
                  [5.0e7, 0.0, 0.0] atol = 1.0
            @test count(c -> startswith(name(c), "budget_y"),
                        all_constraints(tsm; include_variable_in_set_constraints = false)) == 3
        end

        @testset "master: each system keeps its own RE target and increments" begin
            # Two one-bus systems apart, gas nearly free, so PV is built only
            # for the targets. A asks 60 % with no growth cap, B 20 % at most
            # 4 points a year. A merged run gave both the lowest target (20 %),
            # the lowest minimum and the highest maximum increment.
            years = [2025, 2026, 2027]
            Hy = length(years) * 8760
            buses2 = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                      BusData(2, 2, 220.0, 50.0, "AC", "slack", "mixed", 1.0)]
            net2 = NetworkConfig(2, 2, buses2, [1, 2], zeros(2, 2), zeros(2, 2), 100.0,
                0.4, 220.0, 0.5, 1, [0.0, 0.0], [0.0, 0.0], TransmissionLineData[],
                TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0, 100.0], [1.0e-3, 1.0e-3],
                        ones(Hy, 2); nb = 2, H = Hy)
            o = [0.0, 0.0]
            pv = TechnologyConfig("PV", "Renewable", "Sun", [1.0e6, 1.0e6], [500.0, 500.0],
                                  ones(Hy, 2), [1.0, 1.0], [1.0, 1.0], [1.0, 1.0], [1.0, 1.0],
                                  o, o, o, o, o, o, o, o, [25.0, 25.0], o, o, 50.0, "AC", false,
                                  [1.0, 1.0])
            two(ranges) = MasterProblemInput(; years = years, network = net2,
                generators = [gas], batteries = BatteryConfig[], technologies = [pv],
                base_demand = fill(50.0, Hy, 2),
                # The input's own policy, which the ranges replace
                target_re_penetration = 0.3, initial_re_penetration = 0.0,
                min_re_increment = 0.0, max_re_increment = 1.0,
                system_node_ranges = ranges,
                representative_days_per_year = 1, min_day_separation = 1,
                reserve_static_default_ratio = 0.0, max_curtailment_ratio = 0.05,
                loss_of_load_penalty = 1.0e4, verbose = false)
            inp = two([SystemNodeRange("A", 1, 1, 0.0, 0.6, 0.0, 1.0),
                       SystemNodeRange("B", 2, 1, 0.0, 0.2, 0.0, 0.04)])
            t = ESFEX.calculate_target_ratios(inp)
            @test [t[(1, y)] for y in 1:3] ≈ [0.0, 0.0, 0.6] atol = 1e-12
            @test [t[(2, y)] for y in 1:3] ≈ [0.0, 0.0, 0.12] atol = 1e-12
            m, v, _ = create_master_problem(inp; use_representative_days = true)
            ESFEX.set_silent(m)
            optimize!(m)
            @test string(termination_status(m)) == "OPTIMAL"
            res = extract_master_solution(m, v, inp)
            # The years without a target have no row
            @test constraint_by_name(m, "re_target_s1_y2") === nothing
            @test constraint_by_name(m, "re_target_s1_y3") !== nothing
            @test res.re_penetration_by_system["A"][3] ≈ 0.6 atol = 1e-6
            # B reaches its 12 % at 4 points a year, so the plan starts in
            # year 1 although only year 3 is asked
            @test res.re_penetration_by_system["B"] ≈ [0.04, 0.08, 0.12] atol = 1e-6
            # Only B has a growth cap
            @test constraint_by_name(m, "re_max_increment_s1_y1") === nothing
            @test constraint_by_name(m, "re_max_increment_s2_y1") !== nothing
            # A minimum increment of B's own: its floor, not A's
            fl = two([SystemNodeRange("A", 1, 1, 0.0, 0.0, 0.0, 1.0),
                      SystemNodeRange("B", 2, 1, 0.0, 0.0, 0.05, 1.0)])
            ft = ESFEX.calculate_target_ratios(fl)
            @test ft[(1, 2)] == 0.0
            @test ft[(2, 2)] ≈ 0.10 atol = 1e-12
            # A range without its own policy takes the input's
            dflt = two([SystemNodeRange("A", 1, 1, 0.0), SystemNodeRange("B", 2, 1, 0.0)])
            @test ESFEX.calculate_target_ratios(dflt)[(2, 3)] ≈ 0.3 atol = 1e-12
            @test ESFEX.master_systems(dflt)[1].max_re_increment == 1.0
            # Benders: the same plan and cost
            br = run_benders_decomposition(inp; max_iterations = 60, tolerance = 1e-7,
                                           verbose_benders = false)
            @test br.objective ≈ objective_value(m) rtol = 1e-6
            @test br.solution.re_penetration_by_system["B"] ≈ [0.04, 0.08, 0.12] atol = 1e-4
        end

        @testset "RE target of the master: what a system imports counts in its share" begin
            # Two systems of 50 MW joined by a 30 MW line; B's gas is the
            # cheaper one. A must reach 60 % and can build PV at a cost below
            # the shortfall's. On its own generation alone, A imported 30 MW
            # of B's gas and 12 MW of PV made 60 % of the 20 MW left.
            Hy = 8760
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            tie = TransmissionLineData("tie", 1, 2, 30.0, 0.1, 0.0, 0.0, 100.0, 220.0, 1,
                                       50.0, "AC")
            net = NetworkConfig(2, 2, buses, [1, 2], [0.0 30.0; 30.0 0.0], zeros(2, 2), 100.0,
                0.4, 220.0, 0.6, 1, [0.0, 0.0], [0.0, 0.0], [tie],
                TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0, 100.0], [30.0, 10.0],
                        ones(Hy, 2); nb = 2, H = Hy)
            o = [0.0, 0.0]
            pv = TechnologyConfig("PV", "Renewable", "Sun", [5.0e6, 5.0e6], [500.0, 0.0],
                                  ones(Hy, 2), [1.0, 1.0], [1.0, 1.0], [1.0, 1.0], [1.0, 1.0],
                                  o, o, o, o, o, o, o, o, [25.0, 25.0], o, o, 50.0, "AC", false,
                                  [1.0, 1.0])
            inp = MasterProblemInput(; years = [2025], network = net,
                generators = [gas], batteries = BatteryConfig[], technologies = [pv],
                base_demand = fill(50.0, Hy, 2),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                min_re_increment = 0.0, max_re_increment = 1.0,
                system_node_ranges = [SystemNodeRange("A", 1, 1, 0.0, 0.6, 0.0, 1.0),
                                      SystemNodeRange("B", 2, 1, 0.0, 0.0, 0.0, 1.0)],
                representative_days_per_year = 2, min_day_separation = 1,
                reserve_static_default_ratio = 0.0, max_curtailment_ratio = 0.05,
                fre_penetration_loss_penalty = 1000.0, loss_of_load_penalty = 1.0e4,
                loss_model = "none", verbose = false)
            m, v, _ = create_master_problem(inp; use_representative_days = true)
            ESFEX.set_silent(m)
            optimize!(m)
            @test string(termination_status(m)) == "OPTIMAL"
            res = extract_master_solution(m, v, inp)
            # 60 % of the 50 MW A uses, its imports included
            @test res.re_penetration_by_system["A"] ≈ [0.6] atol = 1e-6
            energy, supply, demand = m.ext[:master_re][(0, 1, 1)]
            @test value(energy) ≈ 30.0 * Hy rtol = 1e-6
            @test value(supply) ≈ 50.0 * Hy rtol = 1e-6
            @test demand ≈ 50.0 * Hy rtol = 1e-6
            # Over both systems the imports cancel: renewable over generation
            @test res.re_penetration_by_year ≈ [0.3] atol = 1e-6
            # Benders: the same plan and cost
            br = run_benders_decomposition(inp; max_iterations = 60, tolerance = 1e-7,
                                           verbose_benders = false)
            @test br.objective ≈ objective_value(m) rtol = 1e-6
            @test br.solution.re_penetration_by_system["A"] ≈ [0.6] atol = 1e-4
        end

        @testset "RE policy of the master: a system's development zones are its own" begin
            # Systems A (bus 1) and B (bus 2), not linked, of 50 MW each, and
            # a development zone of A (bus 3), the only place where PV can be
            # built. The zone counted for the last system, B: A, asked for
            # 60 %, had none and imported what the zone gave it.
            years = [2025, 2026]
            Hy = 2 * 8760
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(3, 3, 220.0, 50.0, "AC", "PQ", "mixed", 0.0)]
            tie = TransmissionLineData("zone_link", 3, 1, 100.0, 0.1, 0.0, 0.0, 100.0, 220.0,
                                       1, 50.0, "AC")
            corridors = zeros(3, 3)
            corridors[1, 3] = corridors[3, 1] = 100.0
            o = zeros(3)
            net = NetworkConfig(3, 3, buses, [1, 2, 3], corridors, zeros(3, 3), 100.0,
                0.4, 220.0, 0.6, 1, o, o, [tie],
                TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0, 100.0, 0.0], fill(30.0, 3),
                        ones(Hy, 3); nb = 3, H = Hy)
            pv = TechnologyConfig("PV", "Renewable", "Sun", fill(5.0e6, 3), [0.0, 0.0, 500.0],
                                  ones(Hy, 3), ones(3), ones(3), ones(3), ones(3),
                                  o, o, o, o, o, o, o, o, fill(25.0, 3), o, o, 50.0, "AC", false,
                                  ones(3))
            a = SystemNodeRange("A", 1, 1, 0.0, 0.6, 0.0, 0.4, [3])
            b = SystemNodeRange("B", 2, 1, 0.0, 0.0, 0.0, 1.0)
            @test ESFEX.system_buses(a) == [1, 3]
            @test ESFEX.system_buses(b) == [2]
            inp = MasterProblemInput(; years = years, network = net,
                generators = [gas], batteries = BatteryConfig[], technologies = [pv],
                base_demand = [fill(50.0, Hy, 2) zeros(Hy)],
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                min_re_increment = 0.0, max_re_increment = 1.0,
                system_node_ranges = [a, b],
                representative_days_per_year = 1, min_day_separation = 1,
                reserve_static_default_ratio = 0.0, max_curtailment_ratio = 0.05,
                fre_penetration_loss_penalty = 1000.0, loss_of_load_penalty = 1.0e4,
                loss_model = "none", verbose = false)
            @test ESFEX.master_bus_systems(inp) == [1, 2, 1]
            m, v, _ = create_master_problem(inp; use_representative_days = true)
            ESFEX.set_silent(m)
            optimize!(m)
            @test string(termination_status(m)) == "OPTIMAL"
            res = extract_master_solution(m, v, inp)
            # A's own growth cap (40 % a year) holds the zone's energy too, so
            # the 60 % of year 2 take at least 20 % in year 1
            @test res.re_penetration_by_system["A"][2] ≈ 0.6 atol = 1e-6
            @test 0.2 - 1e-6 <= res.re_penetration_by_system["A"][1] <= 0.4 + 1e-6
            @test res.re_penetration_by_system["B"] ≈ [0.0, 0.0] atol = 1e-6
            # Benders: the same plan and cost
            br = run_benders_decomposition(inp; max_iterations = 60, tolerance = 1e-7,
                                           verbose_benders = false)
            @test br.objective ≈ objective_value(m) rtol = 1e-6
            @test br.solution.re_penetration_by_system["A"][2] ≈ 0.6 atol = 1e-4
            @test br.solution.re_penetration_by_system["B"] ≈ [0.0, 0.0] atol = 1e-6
        end

        @testset "master diagnostics: binding constraints, duals, paid slacks" begin
            # One bus, 50 MW of load, a gas unit and a PV candidate. Each case
            # makes one known family bind and checks its dual (the cost of
            # tightening it by one unit, in $) and the slack it pays.
            H = 8760
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            o = [0.0]
            pvt(cost, mx; Hy = H) = TechnologyConfig("PV", "Renewable", "Sun", [cost], [mx],
                ones(Hy, 1), [1.0], [1.0], [1.0], [1.0], o, o, o, o, o, o, o, o,
                [25.0], o, o, 50.0, "AC", false, [1.0])
            gasg(mw; Hy = H) = mkgen("Gas", "Non-renewable", "Gas", [mw], [100.0],
                                     ones(Hy, 1); nb = 1, H = Hy)
            mk(; years = [2025], kw...) = MasterProblemInput(; years = years, network = net,
                generators = [gasg(100.0; Hy = 8760 * length(years))],
                batteries = BatteryConfig[],
                technologies = [pvt(1.0e6, 500.0; Hy = 8760 * length(years))],
                base_demand = fill(50.0, 8760 * length(years), 1),
                target_re_penetration = 0.6, initial_re_penetration = 0.05,
                min_re_increment = 0.0, max_re_increment = 1.0,
                representative_days_per_year = 1, min_day_separation = 1,
                loss_of_load_penalty = 1.0e4, max_curtailment_ratio = 0.05,
                reserve_static_default_ratio = 0.0, planning_reserve = true,
                verbose = false, kw...)
            function diag(inp; kw...)
                m, v, _ = create_master_problem(inp; use_representative_days = true)
                ESFEX.set_silent(m)
                optimize!(m)
                @test string(termination_status(m)) == "OPTIMAL"
                return m, v, master_diagnostics(m, v, inp; kw...)
            end
            fam(d, id; year = 1) = only(r for r in d.binding if r.family == id && r.year == year)
            slack(d, id) = only(r for r in d.slacks if r.family == id)

            # RE target out of reach (room for 1 MW of PV): it binds at its
            # penalty (100 $/MWh) and the shortfall is paid at that price
            m, v, d = diag(mk(technologies = [pvt(1.0e6, 1.0)]))
            @test d.duals_available
            re = fam(d, "re_target")
            @test (re.code, re.kind, re.units) == ("RE-2", "policy", "\$/MWh")
            @test re.count_binding == 1 && re.count_priced == 1 && re.count_total == 1
            @test re.max_abs_dual ≈ 100.0 rtol = 1e-6
            s = slack(d, "re_target")
            @test s.name == "slack_re_s1_y1"
            @test s.value ≈ value(v.slack_re_target[(0, 1, 1)]) rtol = 1e-9
            @test s.value > 0
            @test s.unit_cost ≈ 100.0 rtol = 1e-6
            @test s.cost ≈ 100.0 * s.value rtol = 1e-6
            # The build limit of the PV binds (as the row of the capacity in
            # service or as the bound of the build, the same limit with one
            # period); the adequacy and the budget do not
            @test value(v.tech_investment[1][1][1]) ≈ 1.0 rtol = 1e-6
            @test sum(r.count_priced for r in d.binding if r.family == "tech_build_limit") >= 1
            @test fam(d, "adequacy").count_binding == 0
            @test fam(d, "budget").count_binding == 0
            @test fam(d, "budget").max_abs_dual == 0.0
            @test any(t.name == "re_target_s1_y1" && t.dual ≈ 100.0 for t in d.top)

            # Within reach but dear PV: the target binds below its penalty,
            # nothing is paid
            _, _, d = diag(mk(target_re_penetration = 0.3, initial_re_penetration = 0.3,
                              technologies = [pvt(2.0e7, 500.0)]))
            re = fam(d, "re_target")
            @test re.count_priced == 1
            @test 0.0 < re.max_abs_dual < 100.0
            @test isempty(d.slacks)

            # Annual budget (4 M$ for cheap PV): binds, $ per $, no overrun
            _, _, d = diag(mk(max_annual_investment = 4.0e6, target_re_penetration = 0.0,
                              initial_re_penetration = 0.0))
            b = fam(d, "budget")
            @test b.count_priced == 1 && b.units == "\$/\$"
            @test b.label == "Annual budget (investment)"
            @test b.max_abs_dual > 0
            @test !any(r.family == "budget" for r in d.slacks)
            # No RE target and no minimum increment: the family has no row
            @test !any(r.family == "re_target" for r in d.binding)

            # Curtailment cap: 200 MW of existing PV on 50 MW of load must
            # curtail above the 5 % cap; the row is priced per MWh of its
            # excess (its row is divided by the largest day weight)
            pvold = mkgen("PVold", "Renewable", "Sun", [200.0], [0.0], ones(H, 1); nb = 1, H = H)
            cinp = mk(target_re_penetration = 0.0, initial_re_penetration = 0.0,
                      generators = [gasg(100.0), pvold], technologies = TechnologyConfig[])
            _, _, d = diag(cinp)
            c = fam(d, "curtailment_cap")
            @test c.code == "CURT-1" && c.count_priced == 1
            @test c.max_abs_dual ≈ ESFEX.curtailment_excess_penalty(cinp) rtol = 1e-6
            cs = slack(d, "curtailment_cap")
            @test cs.name == "curtailment_excess_s1_y1"
            @test cs.unit_cost ≈ c.max_abs_dual rtol = 1e-6

            # Load shed on the representative days, scaled to the year: 10 MW
            # short every hour at VOLL (10 000 $/MWh); the adequacy slack too
            _, _, d = diag(mk(generators = [gasg(40.0)], technologies = TechnologyConfig[],
                              target_re_penetration = 0.0, initial_re_penetration = 0.0))
            ls = slack(d, "load_shed")
            @test ls.value ≈ 10.0 * 8760 rtol = 1e-6
            @test ls.value_units == "MWh/yr"
            @test ls.unit_cost ≈ 1e4 rtol = 1e-6
            @test ls.count == 24
            @test slack(d, "adequacy").value > 0
            @test fam(d, "adequacy").count_priced == 1

            # Two years: year-tagged rows per year, the others in year 0;
            # top rows at most per_family_top per family, no name twice
            _, _, d = diag(mk(years = [2025, 2026], max_annual_investment = 4.0e6);
                           top_n = 6, per_family_top = 2)
            @test fam(d, "budget"; year = 1).count_total == 1
            @test fam(d, "budget"; year = 2).count_total == 1
            @test fam(d, "tech_build_limit"; year = 0).count_total == 1   # cumul_tech_t1_n1
            for y in (1, 2)
                ty = [t for t in d.top if t.year == y]
                @test length(ty) <= 6
                @test all(count(t -> t.family == f, ty) <= 2 for f in unique(t.family for t in ty))
                @test allunique(t.name for t in ty)
            end

            # Interior point without crossover: every row has a dual and a
            # slack, and the rows and slacks counted are those of the basic
            # solution (`complementary`)
            function diag_interior(inp)
                m, v, _ = create_master_problem(inp; use_representative_days = true)
                ESFEX.set_silent(m)
                ESFEX.JuMP.set_attribute(m, "solver", "ipm")
                ESFEX.JuMP.set_attribute(m, "run_crossover", "off")
                optimize!(m)
                @test string(termination_status(m)) == "OPTIMAL"
                return master_diagnostics(m, v, inp)
            end
            priced(d) = [(r.year, r.family, r.count_priced) for r in d.binding
                         if r.kind != "structural"]
            paid(d) = sort!([(s.name, s.count) for s in d.slacks])
            for inp in (mk(technologies = [pvt(1.0e6, 1.0)]),
                        mk(max_annual_investment = 4.0e6, target_re_penetration = 0.0,
                           initial_re_penetration = 0.0),
                        mk(generators = [gasg(40.0)], technologies = TechnologyConfig[],
                           target_re_penetration = 0.0, initial_re_penetration = 0.0),
                        mk(years = [2025, 2026], max_annual_investment = 4.0e6))
                _, _, basic = diag(inp)
                interior = diag_interior(inp)
                @test priced(interior) == priced(basic)
                @test paid(interior) == paid(basic)
            end
            @test ESFEX.complementary(3.0, 0.0) && ESFEX.complementary(2.0, 1e-7)
            @test !ESFEX.complementary(0.0, 5.0) && !ESFEX.complementary(1e-7, 2.0)

            # No duals (a MIP): binding counts from the tight rows, no dual
            # statistics, no top rows; the slacks are still reported
            mm, mv, _ = create_master_problem(mk(technologies = [pvt(1.0e6, 1.0)]);
                                              use_representative_days = true)
            ESFEX.set_silent(mm)
            ESFEX.JuMP.set_integer(mv.tech_investment[1][1][1])
            optimize!(mm)
            md = master_diagnostics(mm, mv, mk(technologies = [pvt(1.0e6, 1.0)]))
            @test !md.duals_available
            @test isempty(md.top)
            mre = fam(md, "re_target")
            @test mre.count_binding == 1 && mre.count_priced == 0
            @test isnan(mre.max_abs_dual)
            @test slack(md, "re_target").value > 0

            # Family lookup: catalogue prefixes, the generic fallback, years
            idx = ESFEX.CONSTRAINT_FAMILY_INDEX
            @test ESFEX.constraint_family("re_target_sc2_s1_y3", idx).id == "re_target"
            @test ESFEX.constraint_family("cumul_bat_tech_cap_bt1_n2", idx).id ==
                  "storage_energy_build_limit"
            @test ESFEX.constraint_family("", idx).id == "unnamed"
            @test ESFEX.constraint_family("my_cap_y2_b3", idx).id == "my_cap"
            @test ESFEX.constraint_family("solar_min", idx;
                                          user_names = Set(["solar_min"])).id == "user:solar_min"
            @test ESFEX.constraint_family("tech_out_y1_d1[1]", ESFEX.BOUND_FAMILY_INDEX;
                                          generic = false) === nothing
            @test ESFEX.name_year("tech_cap_t1_n1_ts5_y12_d3") == 12
            @test ESFEX.name_year("tech_inv_y3_t1[2]") == 3
            @test ESFEX.name_year("reserve_static_1_1") == 0
            @test ESFEX.name_year("a_yield_y7") == 7
            @test ESFEX.name_year("a_y12b_d3") == 0

            # A plan with reserve, storage and a reservoir: every row of its
            # own is of a family of the catalogue, and what a caller reads
            # once gives what each function reads for itself
            winp = ESFEX.workload_plan_input()
            wm, wv, _ = create_master_problem(winp; use_representative_days = true)
            ESFEX.set_silent(wm)
            ESFEX.optimize_master!(wm)
            wd = master_diagnostics(wm, wv, winp)
            @test isempty(unique(r.family for r in wd.binding
                                 if r.kind == "other" || r.family == "unnamed"))
            @test issubset(["storage_reserve_power", "storage_reserve_energy", "storage_energy",
                            "reservoir_dynamics"], [r.family for r in wd.binding])
            once = ESFEX.SolvedValues(wm)
            same(a, b) = all(isequal(getfield(a, f), getfield(b, f)) for f in fieldnames(typeof(a)))
            @test same(wd, master_diagnostics(wm, wv, winp; solution = once))
            @test isequal(ESFEX.extract_master_operation(wm, winp),
                          ESFEX.extract_master_operation(wm, winp; solution = once))
            sol(; kw...) = ESFEX.extract_master_solution(wm, wv, winp; kw...)
            @test all(isequal(getfield(sol(), f), getfield(sol(; solution = once), f))
                      for f in fieldnames(ESFEX.MasterProblemResult))

            # The numbers of the rows of a kind, read together
            for (F, S) in ESFEX.JuMP.list_of_constraint_types(wm)
                rows = ESFEX.JuMP.all_constraints(wm, F, S)
                ds, at = ESFEX._row_solution(ESFEX.JuMP.backend(wm), [ESFEX.JuMP.index(c) for c in rows])
                @test ds == ESFEX.JuMP.dual.(rows) && at == ESFEX.JuMP.value.(rows)
            end
        end

        @testset "master: conditioning and capacity noise (round 36)" begin
            # The RE ratio was defined by a row `demand × ratio == energy`:
            # the year's demand (MWh) as a coefficient next to the day
            # weights. In one case 2.2e7, the widest range of every master.
            years = [2025, 2026]
            Hy = length(years) * 8760
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [1.0e-4],
                        ones(Hy, 1); nb = 1, H = Hy)
            o = [0.0]
            pv = TechnologyConfig("PV", "Renewable", "Sun", [1.0], [500.0], ones(Hy, 1),
                                  [1.0], [1.0], [1.0], [1.0], o, o, o, o, o, o, o, o,
                                  [25.0], o, o, 50.0, "AC", false, [1.0])
            inp = MasterProblemInput(; years = years, network = net, generators = [gas],
                batteries = BatteryConfig[], technologies = [pv],
                base_demand = fill(50.0, Hy, 1),
                target_re_penetration = 0.0, initial_re_penetration = 0.05,
                min_re_increment = 0.0, max_re_increment = 0.10,
                representative_days_per_year = 1, min_day_separation = 1,
                loss_of_load_penalty = 0.01, verbose = false)
            function coef_range(m)
                lo, hi = Inf, 0.0
                for (F, S) in list_of_constraint_types(m)
                    F <: AffExpr || continue
                    for c in all_constraints(m, F, S), (_, a) in constraint_object(c).func.terms
                        a == 0 && continue
                        lo, hi = min(lo, abs(a)), max(hi, abs(a))
                    end
                end
                return lo, hi
            end
            m, v, _ = create_master_problem(inp; use_representative_days = true)
            lo, hi = coef_range(m)
            # 50 MW all year is 438 000 MWh: that coefficient is gone
            @test hi < 1.0e3
            @test !any(startswith(name(x), "re_ratio") for x in all_variables(m))
            # A master built without representative days has no operation:
            # its ratio is 0 (the placeholder variable used to stay, in no row)
            m0, v0, _ = create_master_problem(inp; use_representative_days = false)
            @test !any(startswith(name(x), "re_ratio") for x in all_variables(m0))
            @test all(e -> e isa AffExpr && iszero(e), values(v0.re_energy_ratio))
            ESFEX.set_silent(m)
            optimize!(m)
            res = extract_master_solution(m, v, inp)
            @test [value(v.re_energy_ratio[(1, y)]) for y in 1:2] ≈
                  res.re_penetration_by_year atol = 1e-6
            sm, sv, _, _ = create_stochastic_master_problem(StochasticMasterInput(inp,
                [Scenario("a", 0.5, ScenarioMultipliers()),
                 Scenario("b", 0.5, ScenarioMultipliers())], true))
            @test coef_range(sm)[2] < 1.0e3

            # A barrier solve without crossover leaves capacity it did not
            # mean to build (1e-6 MW at a bus); carried into the next myopic
            # year or the dispatch it made rows like `gen ≤ 2e-9`. The
            # master reports at most CAPACITY_TOL as 0.
            @test ESFEX.CAPACITY_TOL == 1.0e-3
            nm, nv, _ = create_master_problem(inp; use_representative_days = true)
            fix(nv.tech_investment[1][1][1], 5.0e-4; force = true)
            ESFEX.set_silent(nm)
            optimize!(nm)
            nres = extract_master_solution(nm, nv, inp)
            @test value(nv.tech_investment[1][1][1]) ≈ 5.0e-4
            @test nres.tech_investment[1][1][1] == 0.0
            @test nres.cumulative_tech_capacity[1][1][1] == 0.0
            fix(nv.tech_investment[1][1][1], 5.0e-2; force = true)
            optimize!(nm)
            @test extract_master_solution(nm, nv, inp).tech_investment[1][1][1] ≈ 5.0e-2
        end

        @testset "master: one more solve after NUMERICAL_ERROR (round 36)" begin
            # A myopic TSAM year: Gurobi's barrier ended NUMERICAL_ERROR
            # and the run stopped. The master is solved once more with the
            # solver's retry parameters, which are set back afterwards.
            MOIU = ESFEX.MOI.Utilities
            mock = MOIU.MockOptimizer(MOIU.UniversalFallback(MOIU.Model{Float64}()))
            m = ESFEX.JuMP.direct_model(mock)
            x = ESFEX.JuMP.@variable(m, lower_bound = 0)
            ESFEX.JuMP.@objective(m, Min, x)
            P = ESFEX.MOI.RawOptimizerAttribute("P")
            ESFEX.JuMP.set_attribute(m, "P", 0)
            during = Ref{Any}(nothing)
            fail(mk) = MOIU.mock_optimize!(mk, ESFEX.MOI.NUMERICAL_ERROR)
            ok(mk) = (during[] = ESFEX.MOI.get(mk, P);
                      MOIU.mock_optimize!(mk, ESFEX.MOI.OPTIMAL,
                                          (ESFEX.MOI.FEASIBLE_POINT, [0.0])))
            MOIU.set_mock_optimize!(mock, fail, ok)
            ESFEX.optimize_master!(m; retry = ["P" => 1])
            @test termination_status(m) == ESFEX.MOI.OPTIMAL
            @test during[] == 1
            @test ESFEX.JuMP.get_attribute(m, "P") == 0
            @test value(x) == 0.0
            # Gurobi's SUBOPTIMAL (LOCALLY_SOLVED: the barrier stalled) is
            # retried too (round 37)
            stalled(mk) = MOIU.mock_optimize!(mk, ESFEX.MOI.LOCALLY_SOLVED,
                                              (ESFEX.MOI.FEASIBLE_POINT, [1.0]))
            during[] = nothing
            MOIU.set_mock_optimize!(mock, stalled, ok)
            ESFEX.optimize_master!(m; retry = ["P" => 1])
            @test termination_status(m) == ESFEX.MOI.OPTIMAL
            @test during[] == 1
            @test ESFEX.JuMP.get_attribute(m, "P") == 0
            # HiGHS's "no progress": OTHER_ERROR with its last iterate as a
            # feasible point (one master: 1.5 % above the optimum) is
            # retried too, and so is one whose last iterate is infeasible
            # (a dispatch window, which left its year without dispatch)
            noprog(mk) = MOIU.mock_optimize!(mk, ESFEX.MOI.OTHER_ERROR,
                                             (ESFEX.MOI.FEASIBLE_POINT, [1.0]))
            during[] = nothing
            MOIU.set_mock_optimize!(mock, noprog, ok)
            ESFEX.optimize_master!(m; retry = ["P" => 1])
            @test termination_status(m) == ESFEX.MOI.OPTIMAL
            @test during[] == 1
            @test ESFEX.JuMP.get_attribute(m, "P") == 0
            off(mk) = MOIU.mock_optimize!(mk, ESFEX.MOI.OTHER_ERROR,
                                          (ESFEX.MOI.INFEASIBLE_POINT, [-1.0]))
            during[] = nothing
            MOIU.set_mock_optimize!(mock, off, ok)
            ESFEX.optimize_master!(m; retry = ["P" => 1])
            @test termination_status(m) == ESFEX.MOI.OPTIMAL
            @test during[] == 1
            # A second solve that fails again leaves its status
            broken(mk) = MOIU.mock_optimize!(mk, ESFEX.MOI.OTHER_ERROR)
            MOIU.set_mock_optimize!(mock, broken, broken)
            ESFEX.optimize_master!(m; retry = ["P" => 1])
            @test termination_status(m) == ESFEX.MOI.OTHER_ERROR
            @test ESFEX.JuMP.get_attribute(m, "P") == 0
            # A solve that already ran with the retry parameters is not
            # repeated (HiGHS configured with IPX and crossover off)
            ESFEX.JuMP.set_attribute(m, "P", 1)
            MOIU.set_mock_optimize!(mock, noprog)
            ESFEX.optimize_master!(m; retry = ["P" => 1])
            @test termination_status(m) == ESFEX.MOI.OTHER_ERROR
            ESFEX.JuMP.set_attribute(m, "P", 0)
            # No retry parameters (none given): the status stands
            MOIU.set_mock_optimize!(mock, fail)
            ESFEX.optimize_master!(m; retry = nothing)
            @test termination_status(m) == ESFEX.MOI.NUMERICAL_ERROR
            @test ESFEX.NUMERICAL_RETRY_PARAMS["Gurobi"] == ["BarHomogeneous" => 1]
            @test ESFEX.NUMERICAL_RETRY_PARAMS["HiGHS"] ==
                  ["solver" => "ipx", "run_crossover" => "off"]
            # A dispatch window retries with its own parameters: HiGHS's
            # dual simplex
            @test ESFEX.DISPATCH_RETRY_PARAMS["Gurobi"] == ["BarHomogeneous" => 1]
            @test ESFEX.DISPATCH_RETRY_PARAMS["HiGHS"] ==
                  ["solver" => "simplex", "simplex_strategy" => 1]
            h = ESFEX.JuMP.Model(ESFEX.HiGHS.Optimizer)
            @test ESFEX.dispatch_retry_params(h) == ESFEX.DISPATCH_RETRY_PARAMS["HiGHS"]
            @test ESFEX.numerical_retry_params(h) == ESFEX.NUMERICAL_RETRY_PARAMS["HiGHS"]
            # The retry starts cold: the basis HiPO leaves when it stops
            # short made the dual simplex skip presolve (dispatch
            # windows: 90-565 s against 5-12 s)
            y = ESFEX.JuMP.@variable(h, 0 <= y <= 2)
            ESFEX.JuMP.@constraint(h, y >= 1)
            ESFEX.JuMP.@objective(h, Min, y)
            ESFEX.set_silent(h)
            ESFEX.JuMP.set_attribute(h, "solver", "simplex")
            optimize!(h)
            # With its solution and basis gone HiGHS's model status is
            # "Notset" (0) and its info (the basis validity) is not valid
            hp = ESFEX.JuMP.unsafe_backend(h)
            validity = Ref{Cint}(-1)
            @test ESFEX.HiGHS.Highs_getIntInfoValue(hp, "basis_validity", validity) == 0
            @test validity[] == 1
            ESFEX.clear_solver_state!(h)
            @test ESFEX.HiGHS.Highs_getModelStatus(hp) == 0
            @test ESFEX.HiGHS.Highs_getIntInfoValue(hp, "basis_validity", validity) != 0
            optimize!(h)
            @test value(y) ≈ 1.0
            # Another solver (here the mock): nothing to clear
            @test ESFEX.clear_solver_state!(m) === nothing
        end

        @testset "master: the simplex follows an interior point that decides nothing" begin
            # HiGHS's interior point without crossover is the method ESFEX
            # gives a monolithic master whose configuration sets none. It
            # stops short on small masters whose costs span many orders of
            # magnitude (OTHER_ERROR: HiGHS's "no progress"), and the run
            # stopped there with advice to set the simplex. The rule of
            # HiGHS's own solver selection applies: a method the user did not
            # ask for does not end the solve, the fallback solves again.
            MOIU = ESFEX.MOI.Utilities
            mock = MOIU.MockOptimizer(MOIU.UniversalFallback(MOIU.Model{Float64}()))
            m = ESFEX.JuMP.direct_model(mock)
            x = ESFEX.JuMP.@variable(m, lower_bound = 0)
            ESFEX.JuMP.@objective(m, Min, x)
            S = ESFEX.MOI.RawOptimizerAttribute("solver")
            P = ESFEX.MOI.RawOptimizerAttribute("P")
            ESFEX.JuMP.set_attribute(m, "solver", "ipm")
            ESFEX.JuMP.set_attribute(m, "P", 0)
            seen = Any[]
            see(mk) = push!(seen, (ESFEX.MOI.get(mk, S), ESFEX.MOI.get(mk, P)))
            ends(st) = mk -> (see(mk); MOIU.mock_optimize!(mk, st))
            ok(mk) = (see(mk); MOIU.mock_optimize!(mk, ESFEX.MOI.OPTIMAL,
                                                   (ESFEX.MOI.FEASIBLE_POINT, [0.0])))
            fallback = Dict{String, Any}("solver" => "simplex")
            function solve(first, then; retry = nothing)
                empty!(seen)
                MOIU.set_mock_optimize!(mock, first, then...)
                ESFEX.optimize_master!(m; retry = retry)
                return termination_status(m)
            end
            @test ESFEX.undecided(m) == false
            for st in (ESFEX.MOI.OTHER_ERROR, ESFEX.MOI.NUMERICAL_ERROR,
                       ESFEX.MOI.LOCALLY_SOLVED, ESFEX.MOI.INFEASIBLE_OR_UNBOUNDED)
                # The method is ESFEX's: the fallback solves, and is set back
                m.ext[:method_fallback] = fallback
                @test solve(ends(st), (ok,)) == ESFEX.MOI.OPTIMAL
                @test seen == [("ipm", 0), ("simplex", 0)]
                @test ESFEX.JuMP.get_attribute(m, "solver") == "ipm"
                @test value(x) == 0.0
                # The method is the user's: its status stands
                delete!(m.ext, :method_fallback)
                @test solve(ends(st), (ok,)) == st
                @test seen == [("ipm", 0)]
            end
            m.ext[:method_fallback] = fallback
            # The warning names the status and the method that follows
            MOIU.set_mock_optimize!(mock, ends(ESFEX.MOI.OTHER_ERROR), ok)
            @test_logs((:warn, r"Master problem: the solve ended OTHER_ERROR.* without deciding the problem.*solving again with solver = simplex"),
                       match_mode = :any, ESFEX.optimize_master!(m; retry = nothing))
            # A solve that decided the problem, or stopped at a limit, stands
            for st in (ESFEX.MOI.INFEASIBLE, ESFEX.MOI.DUAL_INFEASIBLE,
                       ESFEX.MOI.TIME_LIMIT, ESFEX.MOI.ITERATION_LIMIT)
                @test solve(ends(st), (ok,)) == st
                @test seen == [("ipm", 0)]
            end
            @test solve(ok, ()) == ESFEX.MOI.OPTIMAL
            @test seen == [("ipm", 0)]
            # A fallback that decides nothing either leaves its own status
            @test solve(ends(ESFEX.MOI.OTHER_ERROR), (ends(ESFEX.MOI.NUMERICAL_ERROR),)) ==
                  ESFEX.MOI.NUMERICAL_ERROR
            @test seen == [("ipm", 0), ("simplex", 0)]
            @test ESFEX.JuMP.get_attribute(m, "solver") == "ipm"
            # The solver's retry parameters come first and are set back
            # before the fallback, which runs without them
            @test solve(ends(ESFEX.MOI.NUMERICAL_ERROR), (ends(ESFEX.MOI.OTHER_ERROR), ok);
                        retry = ["P" => 1]) == ESFEX.MOI.OPTIMAL
            @test seen == [("ipm", 0), ("ipm", 1), ("simplex", 0)]
            @test ESFEX.JuMP.get_attribute(m, "solver") == "ipm"
            @test ESFEX.JuMP.get_attribute(m, "P") == 0
            # A retry that solves the master leaves nothing to fall back from
            @test solve(ends(ESFEX.MOI.NUMERICAL_ERROR), (ok,); retry = ["P" => 1]) ==
                  ESFEX.MOI.OPTIMAL
            @test seen == [("ipm", 0), ("ipm", 1)]
        end

        @testset "master: representative days chosen once for every year" begin
            # Year 1 peaks on day 10, year 2 on day 200. Each year picked its
            # own peak days, so the weather sample, and the share existing
            # renewables give, changed from year to year without any
            # capacity change (a myopic run: 49 → 59 → 54 → 67 %). The days
            # now come from the horizon-mean demand: day 200 in both years,
            # each with its own demand.
            H2 = 2 * 8760
            D = fill(50.0, H2, 1)
            D[9 * 24 .+ (1:24), 1] .= 80.0
            D[8760 + 199 * 24 .+ (1:24), 1] .= 90.0
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            gas = mkgen("Gas", "Non-renewable", "Gas", [150.0], [1.0e-4],
                        ones(H2, 1); nb = 1, H = H2)
            inp = MasterProblemInput(years = [2025, 2026], network = net,
                generators = [gas], batteries = BatteryConfig[], base_demand = D,
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                loss_of_load_penalty = 10.0, verbose = false)
            d200 = 199 * 24
            @test master_rep_day_offsets(inp) == [d200]
            @test [master_rep_days(inp, y) for y in 1:2] == [[d200 + 1], [8760 + d200 + 1]]
            @test ESFEX.benders_rep_days(inp) == Dict(1 => [d200 + 1], 2 => [8760 + d200 + 1])
            # The monolithic master models those days: year 1's is a 50 MW
            # day, not its own 80 MW peak
            m, _, _ = create_master_problem(inp; use_representative_days = true)
            @test m.ext[:master_re][(0, 1, 1)][3] ≈ 50.0 * 8760
            @test m.ext[:master_re][(0, 1, 2)][3] ≈ 90.0 * 8760
            # A myopic year's one-year master takes the days chosen for the
            # horizon (rep_day_offsets), not its own year's peak (day 10)
            my = ESFEX.with_fields(inp; years = [2025], hours_per_year = [8760],
                                   base_demand = D[1:8760, :], rep_day_offsets = [d200])
            @test master_rep_days(my, 1) == [d200 + 1]
            mm, _, _ = create_master_problem(my; use_representative_days = true)
            @test mm.ext[:master_re][(0, 1, 1)][3] ≈ 50.0 * 8760
            @test representative_day_offsets(D, 1, 1, 1, 24, 8760) == [9 * 24]
            # Demand that does not reach a year gives it no days, as before
            @test master_rep_days(ESFEX.with_fields(inp; base_demand = D[1:8760, :]), 2) == Int[]
        end

        @testset "master: representative days match the year's demand and RE energy" begin
            # The high days are both the high-demand and the sunny/windy
            # days. The peak-based choice (peak day + highest peak of each
            # segment) gave the master, which weighs each day as 365/n days,
            # a year with far more demand, sun and wind than the real one
            # (in one case PV ×1.14, wind ×1.45, demand ×1.06).
            a = [((d * 97) % 365) / 364 for d in 0:364]
            shape = [1.0 + 0.2 * sin(2π * (h - 8) / 24) for h in 0:23]
            sun = [max(sin(π * (h - 6) / 12), 0.0) for h in 0:23]
            total = reduce(vcat, [100.0 * (1.0 + x) .* shape for x in a])
            D = hcat(0.6 .* total, 0.4 .* total)
            pv = reduce(vcat, [(0.5 + x) * 0.4 .* sun for x in a])
            wind = repeat(0.2 .+ 0.6 .* a; inner = 24)
            ratio(s, offs) = sum(sum(s[o .+ (1:24)]) for o in offs) / (24 * length(offs)) /
                             (sum(s) / length(s))

            old = select_representative_days(D, 1, 5, 5, 24, 8760) .- 1
            @test ratio(pv, old) > 1.3 && ratio(wind, old) > 1.4 && ratio(total, old) > 1.2

            offs = representative_day_offsets(D, 1, 5, 5, 24, 8760; profiles = [pv, wind])
            @test length(offs) == 5
            @test offs[1] == old[1]                       # the peak day stays
            days = sort(offs .÷ 24)
            @test minimum(diff(days)) >= 5
            @test all(abs(ratio(s, offs) - 1) < 0.03 for s in (total, pv, wind))
            @test representative_day_ratios(D, 1, offs, 24, 8760; profiles = [pv, wind]) ≈
                  [ratio(s, offs) for s in (total, pv, wind)]
            # Equal features on every day: the peak-based choice
            @test representative_day_offsets(fill(1.0, 8760, 1), 1, 3, 1, 24, 8760) ==
                  [0, 121 * 24, 242 * 24]

            # Julia fallback (no rep_day_offsets): the master's renewable
            # generators and candidate technologies give the profiles
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            solar = mkgen("Solar", "Renewable", "Sun", [50.0], [0.0],
                          reshape(pv, :, 1); nb = 1, H = 8760)
            gas = mkgen("Gas", "Non-renewable", "Gas", [150.0], [1.0e-4],
                        reshape(wind, :, 1); nb = 1, H = 8760)
            inp = MasterProblemInput(years = [2025], network = net,
                generators = [solar, gas], batteries = BatteryConfig[],
                base_demand = D[:, 1:1] .+ D[:, 2:2],
                representative_days_per_year = 5, min_day_separation = 5,
                verbose = false)
            @test ESFEX.master_re_profiles(inp) == [pv]
            @test master_rep_day_offsets(inp) ==
                  representative_day_offsets(inp.base_demand, 1, 5, 5, 24, 8760;
                                             profiles = [pv])
            @test abs(ratio(pv, master_rep_day_offsets(inp)) - 1) < 0.03
        end

        @testset "master: critical days of lowest renewable supply (round 33)" begin
            # Days matched to the year's mean energy never include a dark,
            # windless day, on which the dispatch shed load at night while
            # every master saw no shortage. Each master also models the days
            # with the largest net load, each standing for the days of the
            # year most like it, the representative days reweighted so the
            # year keeps their demand and renewable energy.
            a = [((d * 97) % 365) / 364 for d in 0:364]
            shape = [1.0 + 0.2 * sin(2π * (h - 8) / 24) for h in 0:23]
            sun = [max(sin(π * (h - 6) / 12), 0.0) for h in 0:23]    # dark 18-6 h
            dark = 291                                                 # 1-based day
            level = 0.6 .+ 0.4 .* a; level[dark] = 0.1
            wlevel = 0.3 .+ 0.4 .* a; wlevel[dark] = 0.02
            total = reduce(vcat, [100.0 * (1.0 + 0.3x) .* shape for x in a])
            D = reshape(total, :, 1)
            pv = reduce(vcat, [0.8l .* sun for l in level])
            wind = repeat(wlevel; inner = 24)

            crit, hours = critical_day_plan(D, 1, 2, 5, 24, 8760;
                profiles = [pv, wind], capacities = [100.0, 50.0])
            @test crit[1] == (dark - 1) * 24 && length(crit) == 2
            @test abs(crit[2] - crit[1]) >= 5 * 24
            @test hours == 13.0                   # the night, 18 h to 6 h
            @test critical_day_plan(D, 1, 1, 5, 24, 8760; profiles = [pv, wind],
                capacities = [100.0, 50.0], exclude = [(dark - 1) * 24])[1] != [(dark - 1) * 24]
            @test critical_day_plan(D, 1, 1, 5, 24, 8760; profiles = [wind])[2] == 24.0
            @test critical_day_plan(D, 1, 1, 5, 24, 8760)[2] == ESFEX.DEFAULT_STORAGE_FIRM_HOURS

            rep = representative_day_offsets(D, 1, 5, 5, 24, 8760; profiles = [pv, wind])
            w = representative_day_weights(D, 1, rep, crit, 24, 8760; profiles = [pv, wind],
                                           capacities = [100.0, 50.0])
            # No other day is like the dark one; the second critical day is
            # the low end of the ordinary days and stands for 38 of them
            near = nearest_modelled_day(D, 1, vcat(rep, crit), 24, 8760;
                profiles = [pv, wind], capacities = [100.0, 50.0])
            @test length(near) == 365 && near[dark] == 6
            @test [near[o ÷ 24 + 1] for o in vcat(rep, crit)] == collect(1:7)
            @test sum(w) ≈ 365 && w[6:7] == [1.0, 38.0]
            @test w[6:7] == [count(==(k), near) for k in 6:7]
            alone = representative_day_ratios(D, 1, rep, 24, 8760; profiles = [pv, wind])
            both = representative_day_ratios(D, 1, vcat(rep, crit), 24, 8760;
                                             profiles = [pv, wind], weights = w)
            naive = representative_day_ratios(D, 1, vcat(rep, crit), 24, 8760;
                profiles = [pv, wind], weights = vcat(fill(363 / 5, 5), [1.0, 1.0]))
            @test maximum(abs.(both .- alone)) < 2e-3
            @test naive[2] < alone[2] - 1e-3      # equal shares: a darker year
            @test representative_day_weights(D, 1, rep, Int[], 24, 8760) == fill(73.0, 5)

            # Ten dim days around the darkest one: the critical day stands
            # for the ten, the representative days share the other 355
            lev = ones(365); lev[100:109] .= 0.2; lev[105] = 0.1
            dim = reduce(vcat, [l .* sun for l in lev])
            flat = fill(100.0, 8760, 1)
            near2 = nearest_modelled_day(flat, 1, [49 * 24, 104 * 24], 24, 8760;
                profiles = [dim], capacities = [10.0])
            @test findall(==(2), near2) == collect(100:109)
            @test representative_day_weights(flat, 1, [49 * 24], [104 * 24], 24, 8760;
                profiles = [dim], capacities = [10.0]) == [355.0, 10.0]
            @test representative_day_weights(flat, 1, [49 * 24, 199 * 24], [104 * 24], 24,
                8760; profiles = [dim], capacities = [10.0]) == [177.5, 177.5, 10.0]
            # Of two modelled days alike, the first; nothing without days or data
            @test nearest_modelled_day(flat, 1, [49 * 24, 49 * 24, 104 * 24], 24, 8760;
                profiles = [dim])[[1, 50, 105]] == [1, 1, 3]
            @test isempty(nearest_modelled_day(flat, 1, Int[], 24, 8760))
            @test isempty(nearest_modelled_day(zeros(0, 1), 1, [0], 24, 8760))

            # The master models them (Julia picks the days itself here)
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            solar = mkgen("Solar", "Renewable", "Sun", [100.0], [0.0],
                          reshape(pv, :, 1); nb = 1, H = 8760)
            gas = mkgen("Gas", "Non-renewable", "Gas", [200.0], [1.0e-4],
                        ones(8760, 1); nb = 1, H = 8760)
            mk(n) = MasterProblemInput(years = [2025], network = net,
                generators = [solar, gas], batteries = BatteryConfig[], base_demand = D,
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 5, min_day_separation = 5,
                critical_days = n, verbose = false)
            offs, wts, nrep = master_day_plan(mk(1))
            @test nrep == 5 && length(offs) == 6 && offs[6] == (dark - 1) * 24
            @test sum(wts) ≈ 365 && wts[6] == 1.0
            @test master_day_plan(mk(0)) == (master_rep_day_offsets(mk(0)), fill(73.0, 5), 5)
            m0, _, _ = create_master_problem(mk(0); use_representative_days = true)
            m1, _, _ = create_master_problem(mk(1); use_representative_days = true)
            @test length(m1.ext[:master_days]) == 6
            @test sort([d.scale for d in m1.ext[:master_days]])[1] == 1.0   # Δt × 1 day
            # The year's demand energy is kept
            @test m1.ext[:master_re][(0, 1, 1)][3] ≈ m0.ext[:master_re][(0, 1, 1)][3] rtol = 2e-3
            # Given by the runner: its days and weights are used
            given = ESFEX.with_fields(mk(0); rep_day_offsets = rep, critical_day_offsets = crit,
                                      rep_day_weights = w)
            @test master_day_plan(given) == (vcat(rep, crit), w, 5)
        end

        @testset "master: each representative day reads its own inflow" begin
            # An empty reservoir is the only source; day 2 is the peak (the
            # representative) day and the only day with inflow. The day model
            # read inflow row t of the whole profile, so the representative
            # day saw day 1's zero inflow and shed all its load.
            H = 48
            inflow = zeros(H, 1)
            inflow[25:48, 1] .= 30.0
            hydro = GeneratorConfig(
                "Hydro", "Renewable", "Water", [100.0], [0.0],
                [1.0], [1.0], [100.0], [100.0], [0.0], [0.0], [0.0],
                [0.0], [0.0], [0.0], [0.0], [0.0], ones(H, 1), true,
                [60.0], [0.0], [0.0], [0.0], 50.0, "AC",
                [500.0], [0.0], [0.0], [1.0], inflow,
                [1.0], [0.0], [0.0], [1.0], true, [0.0], [0.0], [1.0],
            )
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            demand = fill(10.0, H, 1)
            demand[25:48, 1] .= 20.0
            inp = MasterProblemInput(
                years = [2025], network = net, generators = [hydro],
                batteries = BatteryConfig[], base_demand = demand,
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                loss_of_load_penalty = 10.0, verbose = false)
            model, _, _ = create_master_problem(inp; use_representative_days = true)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            shed = sum(value(v) for v in all_variables(model)
                       if startswith(name(v), "op_y1_d1_ll["))
            @test shed ≈ 0.0 atol = 1e-6

            # The cut wraps around a shorter profile, and units without
            # profiles pass through.
            day = ESFEX.generators_for_day([hydro], 40, 12)[1]
            @test day.reservoir_inflow[:, 1] == [fill(30.0, 9); zeros(3)]
            @test size(day.availability) == (12, 1)
        end

        @testset "custom constraints (linear cap binds)" begin
            H = 2
            gen = mkgen("GasCC", "Non-renewable", "Gas", [100.0],
                        [3.0e-5], ones(H, 1); nb = 1, H = H)
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            mkinput() = PowerSystemInput(
                name = "cc", year = 2025, network = net, generators = [gen],
                batteries = BatteryConfig[], demand = reshape([50.0, 60.0], H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                mode = "economic_dispatch", solver_name = "highs", verbose = false)

            # A linear cap on total generator output forces 30 MWh of shedding.
            cc = [Dict("name" => "cap_gen", "type" => "linear", "sense" => "<=",
                       "rhs" => 80.0,
                       "terms" => [Dict("variable" => "gen_output",
                                        "index" => [1, -1], "coefficient" => 1.0)])]
            inp = mkinput()
            model, vars = create_power_system(inp; custom_constraints = cc)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            res = extract_solution(model, vars, inp)
            @test res.total_generation ≈ 80.0 atol = 1e-4
            @test res.load_shed_total ≈ 30.0 atol = 1e-4

            # Unknown constraint type errors clearly.
            @test_throws ErrorException create_power_system(
                mkinput();
                custom_constraints = [Dict("name" => "x", "type" => "bogus")])
        end

        @testset "reservoir minimum release binds" begin
            # A single reservoir-hydro unit on a flat, low demand. Without a
            # minimum release it simply turbines to meet load (no spill). A
            # min release above the natural turbined flow must FORCE extra
            # water out — turbined power is capped by demand, so the surplus
            # is spilled. The constraint is gen_output/η + spill >= min_release.
            H = 4
            # 40-field GeneratorConfig: a dispatchable reservoir unit. Plenty of
            # stored water, no inflow (pure draw-down), spillage allowed.
            mkhydro(minrel) = GeneratorConfig(
                "Hydro", "Renewable", "Water", [100.0], [0.0],
                [1.0], [1.0], [100.0], [100.0], [0.0], [0.0], [0.0],
                [0.0], [0.0], [0.0], [0.0], [0.0], ones(H, 1), true,
                [60.0], [0.0], [0.0], [0.0], 50.0, "AC",
                [500.0], [200.0], [0.0], [500.0], zeros(H, 1),
                [1.0], [0.0], [0.0], [1.0], true, [0.0], [0.0], [0.0],
                [minrel],
            )
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            demand = reshape(fill(10.0, H), H, 1)
            mkinput(g) = PowerSystemInput(
                name = "hyd", year = 2025, network = net, generators = [g],
                batteries = BatteryConfig[], demand = demand,
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                mode = "economic_dispatch", solver_name = "highs", verbose = false)

            # Baseline: no minimum release.
            m0, v0 = create_power_system(mkinput(mkhydro(0.0)))
            optimize!(m0)
            @test string(termination_status(m0)) == "OPTIMAL"
            r0 = extract_solution(m0, v0, mkinput(mkhydro(0.0)))
            @test r0.reservoir_spillage !== nothing
            spill0 = sum(r0.reservoir_spillage)
            @test spill0 ≈ 0.0 atol = 1e-6          # nothing forced out

            # Floor of 20 MW-eq > the 10 MW it would naturally turbine.
            minrel = 20.0
            m1, v1 = create_power_system(mkinput(mkhydro(minrel)))
            optimize!(m1)
            @test string(termination_status(m1)) == "OPTIMAL"
            r1 = extract_solution(m1, v1, mkinput(mkhydro(minrel)))
            # Generation is unchanged — the unit still serves only the load
            # (plus network losses) each hour; the floor forces extra water out
            # as spill, it does not raise output.
            for t in 1:H
                @test isapprox(r1.gen_output[1, 1, t], r0.gen_output[1, 1, t];
                               atol = 1e-6)
            end
            # The constraint binds every hour: gen/η_turbine + spill >= min_release.
            for t in 1:H
                @test r1.gen_output[1, 1, t] / 1.0 +
                      r1.reservoir_spillage[1, 1, t] >= minrel - 1e-6
            end
            # And it genuinely changed the solution: spillage appears only when
            # the floor is imposed.
            @test sum(r1.reservoir_spillage) > spill0 + 1.0
        end

        @testset "hydraulic cascade feeds downstream reservoir" begin
            # Two reservoirs in series on a single bus. "Up" has inflow and is
            # forced (min_release) to pass 40 MW-eq of water each hour; its low
            # turbine cap means most of that leaves as spill. "Down" has no
            # inflow of its own — only the cascade can give it water. With the
            # link Down generates and displaces the expensive gas; without it
            # Down stays dry.
            H = 4
            # 42-field reservoir generator with a cascade target.
            mkres(name, rated, init_frac, inflow_mw, minrel, downstream) =
                GeneratorConfig(
                    name, "Renewable", "Water", [rated], [0.0],
                    [1.0], [1.0], [100.0], [100.0], [0.0], [0.0], [0.0],
                    [0.0], [0.0], [0.0], [0.0], [0.0], ones(H, 1), true,
                    [60.0], [0.0], [0.0], [0.0], 50.0, "AC",
                    [1000.0], [init_frac], [0.0], [1.0], fill(inflow_mw, H, 1),
                    [1.0], [0.0], [0.0], [1.0], true, [0.0], [0.0], [0.0],
                    [minrel], downstream, 0,
                )
            gas = mkgen("Gas", "Non-renewable", "Gas", [200.0],
                        [1.0], ones(H, 1); nb = 1, H = H)  # expensive backup
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            demand = reshape(fill(50.0, H), H, 1)
            mkinput(up, down) = PowerSystemInput(
                name = "casc", year = 2025, network = net,
                generators = [up, down, gas],
                batteries = BatteryConfig[], demand = demand,
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                mode = "economic_dispatch", solver_name = "highs", verbose = false)

            down = mkres("Down", 100.0, 0.0, 0.0, 0.0, "")  # dry, terminal
            # Up passes 40 MW-eq/h (turbine cap 10 -> ~30 spilled), inflow 40 keeps
            # it water-balanced over the cyclic period.
            up_linked = mkres("Up", 10.0, 0.5, 40.0, 40.0, "Down")
            up_isolated = mkres("Up", 10.0, 0.5, 40.0, 40.0, "")

            mc, vc = create_power_system(mkinput(up_linked, down))
            optimize!(mc)
            @test string(termination_status(mc)) == "OPTIMAL"
            rc = extract_solution(mc, vc, mkinput(up_linked, down))
            down_gen_linked = sum(rc.gen_output[2, 1, :])

            mi, vi = create_power_system(mkinput(up_isolated, down))
            optimize!(mi)
            @test string(termination_status(mi)) == "OPTIMAL"
            ri = extract_solution(mi, vi, mkinput(up_isolated, down))
            down_gen_isolated = sum(ri.gen_output[2, 1, :])

            # The cascade is the only water source for Down: it generates with
            # the link and is essentially idle without it.
            @test down_gen_linked > 100.0
            @test down_gen_isolated < 1.0
            # Letting Down run on cascade water serves load that is otherwise
            # unmet/expensive -> the linked case is strictly cheaper.
            @test rc.objective < ri.objective - 0.5
        end

        @testset "reservoir water balance follows the step length" begin
            # The level is an energy (MWh-eq), the flows are rates (MW-eq): a
            # step of 6 h moves the level by 6 × the flows. The balance had no
            # step length, so on steps other than 1 h the reservoir gave or
            # kept the water of one hour per step.
            H, STEP = 4, 6
            # Reservoir unit: 1000 MWh-eq, starts half full, turbine
            # efficiency 0.8, inflow 30 MW-eq
            mkres(name, evap, inflow_mw, downstream, delay; init = 0.5, rated = 100.0) =
                GeneratorConfig(
                    name, "Renewable", "Water", [rated], [0.0],
                    [1.0], [1.0], [100.0], [100.0], [0.0], [0.0], [0.0],
                    [0.0], [0.0], [0.0], [0.0], [0.0], ones(H, 1), true,
                    [60.0], [0.0], [0.0], [0.0], 50.0, "AC",
                    [1000.0], [init], [0.0], [1.0], fill(inflow_mw, H, 1),
                    [0.8], [evap], [0.0], [1.0], true, [0.0], [0.0], [0.0],
                    [0.0], downstream, delay,
                )
            gas = mkgen("Gas", "Non-renewable", "Gas", [200.0],
                        [1.0], ones(H, 1); nb = 1, H = H)
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            mkinput(gens; step = STEP) = PowerSystemInput(
                name = "step", year = 2025, network = net, generators = gens,
                batteries = BatteryConfig[], demand = reshape(fill(150.0, H), H, 1),
                temporal = TemporalConfig(H, step, H, 0, H, H, 1, 1, 1),
                mode = "economic_dispatch", solver_name = "highs", verbose = false)

            # The water the day has: 24 h of inflow plus the 5 % the level
            # may end below its start. The hydro unit is free, the gas is not,
            # so all of it is turbined: energy = 0.8 × (30 × 24 + 0.05 × 500).
            inp = mkinput([mkres("Hydro", 0.0, 30.0, "", 0), gas])
            model, vars = create_power_system(inp)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            hydro_mwh = STEP * sum(value(vars.gen_output[1, 1, t]) for t in 1:H)
            @test hydro_mwh ≈ 0.8 * (30.0 * 24 + 0.05 * 500.0) atol = 1e-4
            # On hourly steps the same four steps are four hours of water
            inp1 = mkinput([mkres("Hydro", 0.0, 30.0, "", 0), gas]; step = 1)
            m1, v1 = create_power_system(inp1)
            optimize!(m1)
            @test sum(value(v1.gen_output[1, 1, t]) for t in 1:H) ≈
                  0.8 * (30.0 * 4 + 0.05 * 500.0) atol = 1e-4

            # Evaporation is a rate per hour: a step keeps (1 - rate)^6
            inp = mkinput([mkres("Hydro", 0.01, 30.0, "", 0), gas])
            model, vars = create_power_system(inp)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            for t in 1:H
                lvl, nxt = value(vars.reservoir_level[1, 1, t]), value(vars.reservoir_level[1, 1, t+1])
                out = value(vars.gen_output[1, 1, t]) / 0.8 + value(vars.reservoir_spillage[1, 1, t])
                @test nxt ≈ lvl * 0.99^STEP + STEP * (30.0 - out) atol = 1e-6
            end

            # A cascade delay of 12 h is two steps of 6 h: what Up releases in
            # step 1 reaches Down in step 3, 6 h of it per MW
            up = mkres("Up", 0.0, 30.0, "Down", 12)
            down = mkres("Down", 0.0, 0.0, "", 0; init = 0.0)
            model, vars = create_power_system(mkinput([up, down, gas]))
            row(t) = constraint_by_name(model, "res_dynamics_g2_b1_t$(t)")
            @test normalized_coefficient(row(3), vars.gen_output[1, 1, 1]) ≈ -STEP / 0.8
            @test normalized_coefficient(row(3), vars.reservoir_spillage[1, 1, 1]) ≈ -STEP
            @test normalized_coefficient(row(2), vars.gen_output[1, 1, 1]) == 0.0
            @test normalized_coefficient(row(4), vars.gen_output[1, 1, 2]) ≈ -STEP / 0.8
        end

        @testset "a rolling window ends at or above the mid-term schedule" begin
            # Without a schedule a reservoir is cyclic within the window: its
            # end level within soc_end_tolerance of its start level, so a
            # reservoir that starts a window empty ends it empty. With the
            # level the year's mid-term schedule has at the window's end
            # (reservoir_level_end_min) that level is a soft minimum and the
            # band goes.
            H = 4
            mkres(inflow_mw) = GeneratorConfig(
                "Hydro", "Renewable", "Water", [100.0], [0.0],
                [1.0], [1.0], [100.0], [100.0], [0.0], [0.0], [0.0],
                [0.0], [0.0], [0.0], [0.0], [0.0], ones(H, 1), true,
                [60.0], [0.0], [0.0], [0.0], 50.0, "AC",
                [1000.0], [0.5], [0.0], [1.0], fill(inflow_mw, H, 1),
                [1.0], [0.0], [0.0], [1.0], false, [0.0], [0.0], [0.0],
                [0.0],
            )
            gas = mkgen("Gas", "Non-renewable", "Gas", [200.0],
                        [1.0], ones(H, 1); nb = 1, H = H)
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            mkinput(inflow_mw; kw...) = PowerSystemInput(;
                name = "sched", year = 2025, network = net,
                generators = [mkres(inflow_mw), gas],
                batteries = BatteryConfig[], demand = reshape(fill(100.0, H), H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                mode = "economic_dispatch", solver_name = "highs", verbose = false, kw...)
            function solve(inp)
                model, vars = create_power_system(inp)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                return model, vars, extract_solution(model, vars, inp)
            end
            end_level(vars) = value(vars.reservoir_level[1, 1, H+1])

            # No schedule: the band around the start level (500 MWh-eq)
            model, vars, _ = solve(mkinput(0.0))
            @test constraint_by_name(model, "res_end_lower_g1_b1") !== nothing
            @test constraint_by_name(model, "res_end_target_g1_b1") === nothing
            @test end_level(vars) ≈ 475.0 atol = 1e-6

            # The schedule lets the level fall to 300: the free hydro gives
            # the 200 MWh between the start level and the schedule
            model, vars, _ = solve(mkinput(0.0;
                reservoir_level_end_min = Dict(1 => Dict(1 => 300.0))))
            @test constraint_by_name(model, "res_end_lower_g1_b1") === nothing
            @test constraint_by_name(model, "res_end_upper_g1_b1") === nothing
            @test end_level(vars) ≈ 300.0 atol = 1e-6

            # A window that starts empty refills when the schedule rises: of
            # the 320 MWh-eq of inflow, 250 stay in the reservoir. The band
            # kept an empty reservoir empty.
            empty = Dict(1 => Dict(1 => 0.0))
            model, vars, _ = solve(mkinput(80.0; reservoir_level_prev = empty,
                reservoir_level_end_min = Dict(1 => Dict(1 => 250.0))))
            @test end_level(vars) ≈ 250.0 atol = 1e-6
            @test sum(value(vars.gen_output[1, 1, t]) for t in 1:H) ≈ 70.0 atol = 1e-6
            # A schedule at zero asks for nothing: no row
            model, vars, _ = solve(mkinput(80.0; reservoir_level_prev = empty,
                reservoir_level_end_min = Dict(1 => Dict(1 => 0.0))))
            @test constraint_by_name(model, "res_end_target_g1_b1") === nothing
            @test end_level(vars) ≈ 0.0 atol = 1e-6

            # A level the window cannot reach is not infeasible: the shortfall
            # is priced at 10 % of the load-shedding price per MWh, as the
            # batteries' year-end floor, and booked with the end-level
            # penalties. Gas is cheaper than the shortfall, so the hydro
            # unit keeps its water: 800 - 500 = 300 MWh-eq short.
            model, vars, res = solve(mkinput(0.0;
                reservoir_level_end_min = Dict(1 => Dict(1 => 800.0))))
            short = variable_by_name(model, "res_end_short_g1_b1")
            @test value(short) ≈ 300.0 atol = 1e-6
            @test end_level(vars) ≈ 500.0 atol = 1e-6
            @test res.cost_breakdown.soc_violation_cost ≈ 300.0 * 0.1 * 1.0e4 rtol = 1e-9
            # Never above what the reservoir holds
            model, vars, _ = solve(mkinput(0.0;
                reservoir_level_end_min = Dict(1 => Dict(1 => 5000.0))))
            @test normalized_rhs(constraint_by_name(model, "res_end_target_g1_b1")) ≈ 1000.0
        end

        @testset "reservoir variables exist only where a reservoir uses them" begin
            # Gas and two reservoirs on one bus: "Spill" may spill and has no
            # pump, "Pump" has a pump and may not spill. Only the reservoirs
            # get a level, only Spill a spillage, only Pump a pumping variable,
            # and no row pins an unused one to zero. The results stay dense.
            H = 3
            mkres(name, pump_cap, spill) = GeneratorConfig(
                name, "Renewable", "Water", [50.0], [0.0],
                [1.0], [1.0], [100.0], [100.0], [0.0], [0.0], [0.0],
                [0.0], [0.0], [0.0], [0.0], [0.0], ones(H, 1), true,
                [60.0], [0.0], [0.0], [0.0], 50.0, "AC",
                [500.0], [0.5], [0.0], [1.0], fill(10.0, H, 1),
                [1.0], [0.0], [pump_cap], [0.8], spill, [0.0], [0.0], [0.0],
            )
            gas = mkgen("Gas", "Non-renewable", "Gas", [200.0],
                        [1.0], ones(H, 1); nb = 1, H = H)
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            input = PowerSystemInput(
                name = "resvars", year = 2025, network = net,
                generators = [gas, mkres("Spill", 0.0, true), mkres("Pump", 20.0, false)],
                batteries = BatteryConfig[], demand = reshape(fill(60.0, H), H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            pairs_of(v) = sort(unique((k[1], k[2]) for k in keys(v.data)))
            @test pairs_of(vars.reservoir_level) == [(2, 1), (3, 1)]
            @test length(vars.reservoir_level) == 2 * (H + 1)
            @test pairs_of(vars.reservoir_spillage) == [(2, 1)]
            @test pairs_of(vars.reservoir_pump) == [(3, 1)]
            rows = [name(c) for (F, S) in list_of_constraint_types(model)
                    for c in all_constraints(model, F, S)]
            @test !any(r -> startswith(r, "res_zero") || startswith(r, "res_no_"), rows)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            r = extract_solution(model, vars, input)
            @test size(r.reservoir_level) == (3, 1, H + 1)
            @test size(r.reservoir_spillage) == size(r.reservoir_pump) == (3, 1, H)
            @test all(iszero, r.reservoir_level[1, :, :])
            @test r.reservoir_level[2, 1, 1] ≈ 250.0 atol = 1e-6
            @test all(iszero, r.reservoir_spillage[3, :, :])
            @test all(iszero, r.reservoir_pump[2, :, :])

            # Without any reservoir there are no reservoir variables at all.
            thermal = PowerSystemInput(
                name = "noresv", year = 2025, network = net, generators = [gas],
                batteries = BatteryConfig[], demand = reshape(fill(60.0, H), H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            _, vt = create_power_system(thermal)
            @test vt.reservoir_level === vt.reservoir_spillage === vt.reservoir_pump === nothing
        end

        @testset "variables that can only be zero are not created" begin
            # Node 1 has PV and gas, node 2 gas only. Only node 1 can curtail;
            # only a node with a static or dynamic reserve requirement holds
            # that reserve; CO2 is an expression of the output. No row pins an
            # unused variable to zero, and the results stay dense.
            H = 3
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            line = TransmissionLineData("l1", 1, 2, 100.0, 0.1, 0.0, 0.0, 100.0, 220.0,
                                        1, 50.0, "AC")
            net2 = NetworkConfig(2, 2, buses, [1, 2], [0 100.0; 100.0 0], zeros(2, 2),
                100.0, 0.4, 220.0, 0.6, 1, [0.0, 0.0], [0.0, 0.0],
                [line], TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
            pv = mkgen("PV", "Renewable", "Sun", [80.0, 0.0], [0.0, 0.0],
                       [1.0 0.0; 0.5 0.0; 0.0 0.0]; nb = 2, H = H)
            gas = ESFEX.with_fields(mkgen("Gas", "Non-renewable", "Gas", [100.0, 100.0],
                                          [1.0e-5, 2.0e-5], ones(H, 2); nb = 2, H = H);
                                    reservable = true)
            function zero_build(rd; ratio = 0.1, rs = Dict{Int, Float64}(),
                                demand = fill(30.0, H, 2))
                input = PowerSystemInput(
                    name = "zeros", year = 2025, network = net2, generators = [pv, gas],
                    batteries = BatteryConfig[], demand = demand,
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    reserve_static_default_ratio = ratio, reserve_static_requirement = rs,
                    reserve_dynamic_requirement = rd,
                    dynamic_reserve_contribution = 0.5, curtailment_cost = 1.0e-6,
                    fuel_co2 = Dict("Gas" => 0.5),
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                return model, vars, extract_solution(model, vars, input)
            end
            model, vars, r = zero_build(Dict{Int, Float64}())
            @test sort(unique(first.(keys(vars.curtailment.data)))) == [1]
            @test isempty(vars.reserve_dynamic.data) && isempty(vars.reserve_dynamic_loss.data)
            @test vars.co2_emissions isa Matrix{ESFEX.JuMP.AffExpr}
            rows = [name(c) for (F, S) in list_of_constraint_types(model)
                    for c in all_constraints(model, F, S)]
            @test !any(r -> startswith(r, "reserve_dynamic_zero") ||
                            startswith(r, "co2_emissions_def"), rows)
            # One curtailment row per step of node 1, none for node 2
            curt_rows = [c for (F, S) in list_of_constraint_types(model)
                         if F <: AffExpr for c in all_constraints(model, F, S)
                         if any(v -> startswith(name(v), "curtailment"),
                                keys(constraint_object(c).func.terms))]
            @test length(curt_rows) == H
            @test size(r.curtailment) == (2, H)
            @test all(iszero, r.curtailment[2, :])
            @test sum(r.curtailment[1, :]) ≈
                  sum(80.0 * pv.availability[t, 1] - r.gen_output[1, 1, t] for t in 1:H) atol = 1e-6
            @test sum(r.co2_emissions) ≈ sum(0.5 / gas.efficiency_rated[b] *
                                             r.gen_output[2, b, t] for b in 1:2, t in 1:H) rtol = 1e-6
            @test sum(r.co2_emissions) > 0
            # With a requirement at node 2 only, node 2 holds it
            model, vars, r = zero_build(Dict(2 => 10.0))
            @test sort(unique(first.(keys(vars.reserve_dynamic.data)))) == [2]
            @test all(iszero, r.reserve_dynamic[1, :])
            @test r.reserve_dynamic[2, :] ≈ fill(10.0, H) atol = 1e-6
            @test isempty(unconstrained_variables(model))

            # Static reserve: the default ratio gives a requirement where
            # there is demand. Node 2 has none in the first step
            row_names(m) = [name(c) for (F, S) in list_of_constraint_types(m)
                            for c in all_constraints(m, F, S)]
            base, _, _ = zero_build(Dict{Int, Float64}())
            model, vars, r = zero_build(Dict{Int, Float64}();
                                        demand = [30.0 0.0; 30.0 30.0; 30.0 30.0])
            @test sort(collect(keys(vars.reserve_static.data))) ==
                  [(1, 1), (1, 2), (1, 3), (2, 2), (2, 3)]
            @test Set(keys(vars.reserve_static_loss.data)) == Set(keys(vars.reserve_static.data))
            @test r.reserve_static ≈ [3.0 3.0 3.0; 0.0 3.0 3.0] atol = 1e-6
            @test !("reserve_static_2_1" in row_names(model))
            @test !("reserve_static_held_2_1" in row_names(model))
            @test isempty(unconstrained_variables(model))
            # A node's own requirement, without the ratio: that node only
            model, vars, r = zero_build(Dict{Int, Float64}(); ratio = 0.0, rs = Dict(2 => 5.0))
            @test sort(unique(first.(keys(vars.reserve_static.data)))) == [2]
            @test r.reserve_static ≈ [0.0 0.0 0.0; 5.0 5.0 5.0] atol = 1e-6
            # No requirement: no reserve variable and no reserve row, results
            # of zeros, and the dispatch of the reserve that cost nothing
            model, vars, r = zero_build(Dict{Int, Float64}(); ratio = 0.0)
            @test isempty(vars.reserve_static.data) && isempty(vars.reserve_static_loss.data)
            @test !any(v -> startswith(name(v), "reserve_"), all_variables(model))
            @test !any(startswith("reserve_"), row_names(model))
            @test isempty(unconstrained_variables(model))
            @test size(r.reserve_static) == size(r.reserve_static_loss) == (2, H)
            @test all(iszero, r.reserve_static) && all(iszero, r.reserve_static_loss)
            @test r.cost_breakdown.reserve_static_cost == 0.0
            @test objective_value(model) ≈ objective_value(base) rtol = 1e-9
            # A dynamic requirement alone keeps the system's headroom row
            model, vars, r = zero_build(Dict(2 => 10.0); ratio = 0.0)
            @test isempty(vars.reserve_static.data)
            @test "reserve_headroom_s1_t1" in row_names(model)
            @test !any(startswith("reserve_static"), row_names(model))
            @test r.reserve_dynamic[2, :] ≈ fill(10.0, H) atol = 1e-6
            @test isempty(unconstrained_variables(model))

            # A network without line data (its links come from the adjacency
            # matrix) had a "transfer margin" slack per bus pair and step,
            # priced and in no constraint. Not created: every variable of
            # the model is in a constraint, and the link carries the flow.
            net_adj = NetworkConfig(2, 2, buses, [1, 2], [0 100.0; 100.0 0], zeros(2, 2),
                100.0, 0.4, 220.0, 0.6, 1, [0.0, 0.0], [0.0, 0.0],
                TransmissionLineData[], TransformerData[], ACDCConverterData[],
                FrequencyConverterData[], 0.1)
            inp_adj = PowerSystemInput(
                name = "adj", year = 2025, network = net_adj, generators = [pv, gas],
                batteries = BatteryConfig[], demand = hcat(fill(0.0, H), fill(60.0, H)),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                reserve_static_default_ratio = 0.1, curtailment_cost = 1.0e-6,
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            m_adj, v_adj = create_power_system(inp_adj)
            @test !any(v -> occursin("transfer_margin", name(v)), all_variables(m_adj))
            @test isempty(unconstrained_variables(m_adj))
            @test !hasproperty(v_adj, :transfer_margin)
            optimize!(m_adj)
            r_adj = extract_solution(m_adj, v_adj, inp_adj)
            @test string(termination_status(m_adj)) == "OPTIMAL"
            # Node 1's cheaper gas (and its PV) serves node 2 over the link
            @test sum(r_adj.gen_output[:, 1, :]) > 0
            @test sum(r_adj.load_shed) ≈ 0.0 atol = 1e-6
            @test !hasproperty(r_adj, :transfer_margin)
            @test !hasproperty(r_adj.cost_breakdown, :transfer_margin_cost)
        end

        @testset "head dependence limits power at low reservoir level" begin
            # A reservoir held at a low level (10% full) with ample inflow to
            # meet demand. With no head effect the turbine reaches nameplate
            # power; with head_min_factor = 0.3 the low head caps output near
            # 0.3 + 0.7*0.1 = 0.37 of rated, so the unit cannot serve the load
            # and must spill water / lean on gas.
            H = 2
            mkhead(factor) = GeneratorConfig(
                "Hydro", "Renewable", "Water", [100.0], [0.0],
                [1.0], [1.0], [100.0], [100.0], [0.0], [0.0], [0.0],
                [0.0], [0.0], [0.0], [0.0], [0.0], ones(H, 1), true,
                [60.0], [0.0], [0.0], [0.0], 50.0, "AC",
                [1000.0], [0.1], [0.0], [1.0], fill(80.0, H, 1),
                [1.0], [0.0], [0.0], [1.0], true, [0.0], [0.0], [0.0],
                [0.0], "", 0, [factor],  # min_release, cascade_*, head_min_factor
            )
            gas = mkgen("Gas", "Non-renewable", "Gas", [200.0],
                        [1.0], ones(H, 1); nb = 1, H = H)
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            demand = reshape(fill(80.0, H), H, 1)
            mkinput(h) = PowerSystemInput(
                name = "head", year = 2025, network = net,
                generators = [h, gas],
                batteries = BatteryConfig[], demand = demand,
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                mode = "economic_dispatch", solver_name = "highs", verbose = false)

            mf, vf = create_power_system(mkinput(mkhead(1.0)))   # no head effect
            optimize!(mf)
            @test string(termination_status(mf)) == "OPTIMAL"
            rf = extract_solution(mf, vf, mkinput(mkhead(1.0)))
            hydro_full = sum(rf.gen_output[1, 1, :])

            md, vd = create_power_system(mkinput(mkhead(0.3)))   # head-limited
            optimize!(md)
            @test string(termination_status(md)) == "OPTIMAL"
            rd = extract_solution(md, vd, mkinput(mkhead(0.3)))
            hydro_derated = sum(rd.gen_output[1, 1, :])

            # Without the head limit the unit serves the full 80 MW load each
            # hour; with it, output is throttled by the low head.
            @test hydro_full > 150.0
            # Hour 1 starts at the fixed initial level (10% full), so the cap is
            # deterministic: 0.3 + 0.7*0.1 = 0.37 of the 100 MW rating.
            @test rd.gen_output[1, 1, 1] <= 37.0 + 1e-3
            # Aggregate: head-limited hydro produces far less over the window.
            @test hydro_full > hydro_derated * 1.5
            # The throttled hydro is replaced by gas -> more expensive.
            @test rd.objective > rf.objective + 0.5
        end

        @testset "reservoir pumping draws power at its own bus (multi-bus)" begin
            # One node split into two buses; a pumped reservoir sits on bus 2.
            # The DC/AC KCL looked the reservoir up by NODE index (1) in the
            # per-bus arrays, found no reservoir on bus 1 and dropped the pump
            # from the balance: pumped water was free. With no other source
            # and an empty reservoir, nothing can be served.
            H = 4
            hydro = GeneratorConfig(
                "PumpedHydro", "Renewable", "Water", [0.0, 100.0], [0.0, 0.0],
                [1.0, 1.0], [1.0, 1.0], [100.0, 100.0], [100.0, 100.0], [0.0, 0.0],
                [0.0, 0.0], [0.0, 0.0], [0.0, 0.0], [0.0, 0.0], [0.0, 0.0],
                [0.0, 0.0], [0.0, 0.0], ones(H, 2), true,
                [60.0, 60.0], [0.0, 0.0], [0.0, 0.0], [0.0, 0.0], 50.0, "AC",
                [0.0, 500.0], [0.0, 0.0], [0.0, 0.0], [0.0, 1.0], zeros(H, 2),
                [1.0, 1.0], [0.0, 0.0], [0.0, 50.0], [0.8, 0.8], true,
                [0.0, 0.0], [0.0, 0.0], [0.0, 0.0], [0.0, 0.0],
            )
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 0.0),
                     BusData(2, 1, 220.0, 50.0, "AC", "PQ", "load", 1.0)]
            line = TransmissionLineData("L12", 1, 2, 10.0, 0.1, 0.0, 0.0,
                                        200.0, 220.0, 1, 50.0, "AC")
            net = NetworkConfig(1, 2, buses, [1, 1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.6, 1, [0.0], [0.0],
                                [line], TransformerData[], ACDCConverterData[],
                                FrequencyConverterData[], 0.1)
            input = PowerSystemInput(
                name = "pump", year = 2025, network = net, generators = [hydro],
                batteries = BatteryConfig[], demand = reshape([0.0, 10.0, 10.0, 10.0], H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                mode = "economic_dispatch", solver_name = "highs", verbose = false,
                loss_model = "none")
            model, vars = create_power_system(input)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            res = extract_solution(model, vars, input)
            @test res.load_shed_total ≈ 30.0 atol = 1e-4
        end

        @testset "two-bus transmission + renewable + battery" begin
            H = 2; N = 2
            gas  = mkgen("GasCC", "Non-renewable", "Gas", [100.0, 0.0],
                         [3.0e-5, 3.0e-5], ones(H, N); nb = N, H = H)
            wind = mkgen("Wind", "Renewable", "Wind", [0.0, 80.0],
                         [0.0, 0.0], [0.0 0.6; 0.0 0.9]; nb = N, H = H)
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "load", 1.0)]
            line = TransmissionLineData("L12", 1, 2, 150.0, 0.1, 0.01, 0.0,
                                        100.0, 220.0, 1, 50.0, "AC")
            net = NetworkConfig(N, N, buses, [1, 2],
                                [0.0 150.0; 150.0 0.0], [0.0 100.0; 100.0 0.0],
                                100.0, 0.4, 220.0, 0.6, 1, [0.0, 0.0], [0.0, 0.0],
                                [line], TransformerData[], ACDCConverterData[],
                                FrequencyConverterData[], 0.1)
            bat = BatteryConfig("Li1", [0.0, 40.0], [0.0, 20.0], [0.0, 20.0],
                                [0.95, 0.95], [0.95, 0.95], [0.0, 0.1], [1.0, 1.0],
                                [0.5, 0.5], [0.0, 0.0], [0.0, 0.0],
                                [0.0, 0.0], [10.0, 10.0], [0.0, 0.0],
                                [0.0, 0.0], 0.0, 100.0, [0.0, 0.0], [0.0, 0.0],
                                false, "AC", [0.0, 0.0], [0.0, 0.0], [0.0, 0.0])
            input = PowerSystemInput(
                name = "2bus", year = 2025, network = net,
                generators = [gas, wind], batteries = [bat],
                demand = [30.0 70.0; 40.0 90.0],
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                mode = "economic_dispatch", solver_name = "highs", verbose = false)

            model, vars = create_power_system(input)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            res = extract_solution(model, vars, input)
            @test res.total_demand ≈ 230.0
            @test res.load_shed_total ≈ 0.0 atol = 1e-6   # demand fully served
            # Generation need not equal demand: the battery's initial SOC can
            # supply net energy, and the resistive line adds losses.
            @test isfinite(res.total_generation) && res.total_generation > 0.0
            @test 0.0 < res.re_penetration ≤ 1.0          # wind contributes
            @test haskey(res.power_flow, (1, 2))          # line flow extracted
        end

        @testset "parallel lines: pair flow sums every line" begin
            # Two identical 60 MW lines carry 100 MW from bus 1 to bus 2. The
            # pair flow (results, custom constraints) kept only the first
            # line's 50 MW.
            H = 1; N = 2
            gas = mkgen("Gas", "Non-renewable", "Gas", [200.0, 0.0], [3.0e-5, 3.0e-5],
                        ones(H, N); nb = N, H = H)
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "load", 1.0)]
            mkline(id, i, j) = TransmissionLineData(id, i, j, 60.0, 0.1, 0.0, 0.0,
                                                    100.0, 220.0, 1, 50.0, "AC")
            # The second line is entered 2 → 1: still the same pair
            net = NetworkConfig(N, N, buses, [1, 2],
                                [0.0 120.0; 120.0 0.0], [0.0 100.0; 100.0 0.0],
                                100.0, 0.4, 220.0, 0.6, 1, [0.0, 0.0], [0.0, 0.0],
                                [mkline("La", 1, 2), mkline("Lb", 2, 1)], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            mkinput() = PowerSystemInput(
                name = "par", year = 2025, network = net, generators = [gas],
                batteries = BatteryConfig[], demand = [0.0 100.0],
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                mode = "economic_dispatch", solver_name = "highs", verbose = false,
                loss_model = "none")
            inp = mkinput()
            model, vars = create_power_system(inp)
            optimize!(model)
            res = extract_solution(model, vars, inp)
            @test res.load_shed_total ≈ 0.0 atol = 1e-6
            @test collect(keys(res.power_flow)) == [(1, 2)]
            @test res.power_flow[(1, 2)][1] ≈ 100.0 atol = 1e-6
            @test sum(f[1] for f in res.power_flow_by_line) ≈ 100.0 atol = 1e-6

            # A custom cap on the pair binds on both lines together; the pair
            # may be named in either direction (2 → 1 flow = -100 MW).
            for (idx, sense, rhs) in (([1, 2, 1], "<=", 70.0), ([2, 1, 1], ">=", -70.0))
                cc = [Dict("name" => "cap_pair", "type" => "linear", "sense" => sense,
                           "rhs" => rhs,
                           "terms" => [Dict("variable" => "power_flow",
                                            "index" => idx, "coefficient" => 1.0)])]
                inp = mkinput()
                model, vars = create_power_system(inp; custom_constraints = cc)
                optimize!(model)
                res = extract_solution(model, vars, inp)
                @test res.power_flow[(1, 2)][1] ≈ 70.0 atol = 1e-6
                @test res.load_shed_total ≈ 30.0 atol = 1e-6
            end
            @test_throws ErrorException create_power_system(mkinput(); custom_constraints = [
                Dict("name" => "x", "type" => "linear", "sense" => "<=", "rhs" => 1.0,
                     "terms" => [Dict("variable" => "power_flow", "index" => [1, 1, 1])])])
        end

        @testset "linear losses cost energy in either direction" begin
            # The linear model scaled the flow at the lower-index end by (1 - λ),
            # so a flow leaving bus 1 delivered more than was sent (95 MW
            # generated for 100 MW of load).
            function line_gen(gen_bus, losses)
                H = 1; N = 2
                rated = gen_bus == 1 ? [200.0, 0.0] : [0.0, 200.0]
                gas = mkgen("Gas", "Non-renewable", "Gas", rated, [3.0e-5, 3.0e-5],
                            ones(H, N); nb = N, H = H)
                buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                         BusData(2, 2, 220.0, 50.0, "AC", "PQ", "load", 1.0)]
                line = TransmissionLineData("L12", 1, 2, 150.0, 0.1, 0.05, 0.0,
                                            100.0, 220.0, 1, 50.0, "AC")
                net = NetworkConfig(N, N, buses, [1, 2],
                                    [0.0 150.0; 150.0 0.0], [0.0 100.0; 100.0 0.0],
                                    100.0, 0.4, 220.0, 0.6, 1, [0.0, 0.0], [0.0, 0.0],
                                    [line], TransformerData[], ACDCConverterData[],
                                    FrequencyConverterData[], 0.1)
                demand = gen_bus == 1 ? [0.0 100.0] : [100.0 0.0]
                input = PowerSystemInput(
                    name = "loss", year = 2025, network = net, generators = [gas],
                    batteries = BatteryConfig[], demand = demand,
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    mode = "economic_dispatch", solver_name = "highs", verbose = false,
                    loss_model = losses)
                model, vars = create_power_system(input)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                res = extract_solution(model, vars, input)
                @test res.load_shed_total ≈ 0.0 atol = 1e-6
                # Line losses in the results: none without a loss model
                @test (res.line_losses === nothing) == (losses == "none")
                return res.total_generation
            end
            # λ = R = 0.05, half lost at each end: sent f(1 + λ/2), delivered f(1 - λ/2) = 100
            expected = 100.0 * (1 + 0.025) / (1 - 0.025)
            @test line_gen(1, "linear") ≈ expected atol = 1e-6
            @test line_gen(2, "linear") ≈ expected atol = 1e-6
            @test line_gen(1, "none") ≈ 100.0 atol = 1e-6

            # The coefficient of each model, and a name no model has
            net = NetworkConfig(2, 2,
                [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                 BusData(2, 2, 220.0, 50.0, "AC", "PQ", "load", 1.0)], [1, 2],
                zeros(2, 2), zeros(2, 2), 100.0, 0.4, 220.0, 0.6, 1, [0.0, 0.0], [0.0, 0.0],
                [TransmissionLineData("L12", 1, 2, 150.0, 0.1, 0.05, 0.0, 100.0, 220.0, 1, 50.0, "AC")],
                TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
            coef(model) = ESFEX.loss_coefficient(TransmissionDC(net; loss_model = model), 1, 100.0)
            @test coef.(["none", "linear", "pwl", "quadratic"]) ≈ [0.0, 0.05, 5e-4, 5e-4]
            @test ESFEX.line_loss("linear", 0.05, -100.0) ≈ 5.0
            @test ESFEX.line_loss("quadratic", 5e-4, -100.0) ≈ 5.0
            @test_throws ArgumentError TransmissionDC(net; loss_model = "cubic")
        end

        @testset "loss secants placed by error tolerance" begin
            # r p² with r = 1e-3 /MW (R = 0.1 p.u. on 100 MVA), 200 MW line:
            # at 0.01 MW the first secant ends at 2√(0.01/1e-3) = 6.32 MW and
            # each secant lies within the tolerance of the curve (equal widths)
            # or within 10 % of it (widths growing with the flow)
            r, fmax, tol = 1.0e-3, 200.0, 0.01
            bp = ESFEX.loss_breakpoints(r, fmax, tol, 20)
            @test bp[1] == 0.0 && bp[end] == fmax && issorted(bp)
            @test bp[2] ≈ 2 * sqrt(tol / r)
            @test bp[3] ≈ 2 * bp[2]                     # still at the absolute tolerance
            curve(p) = r * p^2
            for k in 1:length(bp) - 1
                a, b = bp[k], bp[k + 1]
                worst = r * (b - a)^2 / 4               # secant error at the middle
                @test worst <= max(tol, 0.1 * curve((a + b) / 2)) * (1 + 1e-9) ||
                      k == length(bp) - 1               # the last one stops at fmax
            end
            @test length(bp) - 1 == 7
            # A line below the first breakpoint has one segment; the cap holds
            @test ESFEX.loss_breakpoints(r, 5.0, tol, 20) == [0.0, 5.0]
            capped = ESFEX.loss_breakpoints(r, fmax, tol, 3)
            @test length(capped) == 4 && capped[end] == fmax
            # Without a limit on the flow the last secant goes on
            open_end = ESFEX.loss_breakpoints(r, Inf, tol, 3)
            @test length(open_end) == 3 && all(isfinite, open_end)
        end

        # A window with `ends` = [(from, to, MW, R)] lines, free PV and gas at
        # 30 $/MWh by bus, and a demand by bus at every step
        function lossy_window(ends, pv, gas, demand; losses = "quadratic", type = "AC", H = 2,
                              mode = "economic_dispatch", invest = 0.0, kw...)
            N = length(pv)
            buses = [BusData(i, i, 220.0, 50.0, "AC", i == 1 ? "slack" : "PQ", "mixed", 1.0)
                     for i in 1:N]
            C = zeros(N, N)
            for (i, j, cap, _) in ends
                C[i, j] = C[j, i] = C[i, j] + cap
            end
            lines = [TransmissionLineData("L$k", i, j, cap, 2R, R, 0.0, 100.0, 220.0, 1, 50.0, type)
                     for (k, (i, j, cap, R)) in enumerate(ends)]
            net = NetworkConfig(N, N, buses, collect(1:N), C, C, 100.0, 0.4, 220.0, 0.6, 1,
                                fill(10.0, N), fill(invest, N), lines, TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            units = [mkgen("PV", "Renewable", "Solar", pv, zeros(N), ones(H, N); nb = N, H = H),
                     mkgen("Gas", "Non-renewable", "Gas", gas, fill(30.0, N), ones(H, N);
                           nb = N, H = H)]
            return PowerSystemInput(
                name = "lossy", year = 2025, network = net, generators = units,
                batteries = BatteryConfig[], demand = repeat(permutedims(demand), H),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                reserve_static_default_ratio = 0.0, loss_model = losses,
                mode = mode, solver_name = "highs", verbose = false; kw...)
        end
        line_steps(model) = model.ext[:line_losses].steps
        # Each line-step loses r F² of its flow, within the 0.5 % the losses
        # may miss in total
        function losses_of_the_flows(model)
            reg = model.ext[:line_losses]
            @test reg.converged
            total = sum(s.coef * value(s.pf)^2 for s in reg.steps)
            for s in reg.steps
                @test ESFEX.loss_value(s) ≈ s.coef * value(s.pf)^2 atol = 0.0051 * total + 1e-6
            end
            return total
        end

        @testset "a line loses r F² of its flow ($mode)" for mode in ("economic_dispatch",
                                                                      "unit_commitment")
            # 130 MW of PV at bus 1, 100 MW of load at bus 2, curtailment at
            # 20 $/MWh: losing the surplus on the line costs nothing. The line
            # loses what its ~103 MW flow does, 5 MW, and 25 MW are curtailed.
            sink(; pv = 130.0, losses = "quadratic") =
                lossy_window([(1, 2, 200.0, 0.05)], [pv, 0.0], [0.0, 200.0], [0.0, 100.0];
                             losses, mode, curtailment_cost = 20.0)
            input = sink()
            model, vars = create_power_system(input)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            total = losses_of_the_flows(model)
            res = extract_solution(model, vars, input)
            @test res.load_shed_total ≈ 0.0 atol = 1e-6
            f, lost = value(vars.power_flow_by_line[1][1]), ESFEX.loss_value(vars.line_losses[1][1])
            @test f ≈ 100.0 + lost / 2 atol = 1e-6
            @test value(vars.gen_output[1, 1, 1]) ≈ f + lost / 2 atol = 1e-6
            @test res.total_curtailment ≈ 2 * (130.0 - f) - total / 2 atol = 0.1
            # Results: half of the line's loss at each end bus
            @test res.line_losses[:, 1] ≈ fill(lost / 2, 2)
            @test res.total_losses ≈ sum(res.line_losses)
            # Solving again starts from the lossless model
            obj, n = objective_value(model), model.ext[:line_losses].solves
            optimize!(model)
            @test objective_value(model) ≈ obj rtol = 1e-9
            @test model.ext[:line_losses].solves == n
            totals = line_loss_totals(model)
            @test totals["of_flows"] ≈ total && isapprox(totals["lost"], total; rtol = 0.005)
            @test totals["solves"] == n >= 2

            # The secants of "pwl" bound the loss from below only, as in
            # PyPSA: here the line loses the surplus, up to its 20 MW at full
            # flow, and `line_loss_totals` says so
            model, vars = create_power_system(sink(losses = "pwl"))
            optimize!(model)
            totals = line_loss_totals(model)
            @test totals["lost"] ≈ 2 * 20.0 atol = 1e-4
            @test totals["of_flows"] ≈ 2 * 5e-4 * 110.0^2 atol = 1e-3   # 110 - 20/2 = 100
            @test totals["solves"] == 1
            # Without a surplus energy is worth something at both ends: the
            # loss is on a secant, within 10 % of the curve
            model, vars = create_power_system(sink(pv = 90.0, losses = "pwl"))
            optimize!(model)
            totals = line_loss_totals(model)
            @test 1.0 <= totals["lost"] / totals["of_flows"] <= 1.1
            # No loss model, or a line without resistance: nothing to lose
            model, vars = create_power_system(sink(losses = "none"))
            optimize!(model)
            @test line_loss_totals(model) === nothing && vars.line_losses === nothing
            model, vars = create_power_system(lossy_window(
                [(1, 2, 200.0, 0.0)], [130.0, 0.0], [0.0, 200.0], [0.0, 100.0]; mode))
            optimize!(model)
            @test vars.line_losses == [nothing] && line_loss_totals(model) === nothing
        end

        @testset "parallel lines share the flow with the least losses" begin
            # Two DC lines, which no Kirchhoff's law shares out: without losses
            # any share will do, one with the flow going round included. The
            # tangent at a flow that all goes over one line sends it over the
            # other, and further. The step limits settle it at the even share.
            input = lossy_window([(1, 2, 150.0, 0.1), (1, 2, 150.0, 0.1)], [0.0, 0.0],
                                 [200.0, 0.0], [0.0, 100.0]; type = "DC", H = 1)
            model, vars = create_power_system(input)
            reg = ESFEX.line_losses!(model, "quadratic")
            flows() = [value(v[1]) for v in vars.power_flow_by_line]
            ESFEX.linearise_losses!(reg, [105.0, 0.0])
            optimize!(model; ignore_optimize_hook = true)
            @test flows()[1] < 0.0 && flows()[2] > 105.0
            optimize!(model)
            total = losses_of_the_flows(model)
            even = 1e-3 * sum(flows())^2 / 2
            @test even <= total <= 1.02 * even
            @test all(f -> abs(f - sum(flows()) / 2) < 10.0, flows())
        end

        @testset "a line that no flow needs" begin
            # The same generators at both ends: without losses any flow will
            # do, with them none. The tangent at another flow gives the line a
            # negative loss at 0, which must not pass for converged because the
            # flows themselves lose nothing.
            input = lossy_window([(1, 2, 150.0, 0.1)], [0.0, 0.0], [200.0, 200.0],
                                 [60.0, 60.0]; type = "DC", H = 2)
            model, vars = create_power_system(input)
            optimize!(model)
            reg = model.ext[:line_losses]
            @test reg.converged
            @test abs(line_loss_totals(model)["lost"]) <= 2 * 1e-4 + 1e-6
            @test maximum(abs, value.(vars.power_flow_by_line[1])) <= 1.0
        end

        @testset "the cost has stopped moving" begin
            # The costs of the last five solves within 0.01 % of their mean
            @test !ESFEX.static_cost(fill(100.0, 4), zeros(4))
            @test ESFEX.static_cost([100.0, 100.005, 100.0, 100.01, 100.0], zeros(5))
            @test !ESFEX.static_cost([100.0, 100.0, 100.0, 100.02, 100.0], zeros(5))
            @test ESFEX.static_cost([250.0; fill(100.0, 5)], zeros(6))
            @test !ESFEX.static_cost([fill(100.0, 4); 250.0; fill(100.0, 4)], zeros(9))
            # A solve that stopped at a gap of 1 % tells costs no closer apart
            gaps = [0.0, 0.0, 0.01, 0.0, 0.0]
            @test ESFEX.static_cost([100.0, 100.0, 100.5, 100.0, 100.0], gaps)
            @test !ESFEX.static_cost([100.0, 100.0, 101.5, 100.0, 100.0], gaps)
            # What the warning of the last solve says the losses lack
            @test ESFEX.unconverged_losses(false, 3, [100.0], 0.0123) ==
                  "they still miss those of the flows by 1.23 %"
            @test ESFEX.unconverged_losses(true, 3, [90.0, 100.0, 100.0, 100.0, 100.04, 100.0], 0.001) ==
                  "3 flows are still at their step limit and the cost has moved by 0.04 % over the last 5"
        end

        @testset "losses that hold with flows at their step limits" begin
            # 400 MW over a long line, whose losses settle in three solves,
            # and 100 MW over two parallel DC lines, which the step limits
            # take from one line to the even share a few MW at a time. Moves
            # that short do not show in the losses of the three lines: at the
            # third solve they miss those of the flows by 0.3 %, with one line
            # of the pair carrying 120 MW and the other bringing 12 MW back.
            # That is the optimum within the step limits, 1.5 % dearer than
            # the even share. The solves go on until the cost stops moving.
            input = lossy_window([(1, 2, 600.0, 0.05), (1, 3, 150.0, 0.1), (1, 3, 150.0, 0.1)],
                                 zeros(3), [1000.0, 0.0, 0.0], [0.0, 400.0, 100.0];
                                 type = "DC", H = 1)
            model, vars = create_power_system(input)
            optimize!(model)
            losses_of_the_flows(model)
            pair = [value(v[1]) for v in vars.power_flow_by_line[2:3]]
            @test all(f -> abs(f - sum(pair) / 2) < 10.0, pair)
            # A flow f that delivers d loses r f², half at each end
            flow(r, d) = (1 - sqrt(1 - 2 * r * d)) / r
            lost = 5e-4 * flow(5e-4, 400.0)^2 + 2 * 1e-3 * flow(1e-3, 50.0)^2
            @test objective_value(model) ≈ 30.0 * (500.0 + lost) rtol = 2e-4
            @test ESFEX.solve_gap(model) == 0.0
        end

        @testset "step limits of the flows" begin
            # Half of the line's largest flow, or of 5 % of its capacity
            step(line, capacity) = ESFEX.LossStep(line, VariableRef(m, ESFEX.MOI.VariableIndex(1)),
                                                  1e-3, capacity, nothing, (c, c), 0.0)
            m = ESFEX.JuMP.Model()
            c = ESFEX.JuMP.@constraint(m, ESFEX.JuMP.@variable(m) == 0)
            reg = ESFEX.LineLosses("quadratic", [step(1, 100.0), step(1, 100.0), step(2, 400.0)],
                                   Tuple{Float64, Float64}[], 0, true)
            limits = ESFEX.StepLimits(reg, [40.0, -60.0, 8.0])
            @test limits.limit == [30.0, 30.0, 10.0]
            # The first turns back, the second reaches its limit, the third
            # moves within it
            ESFEX.update_steps!(limits, [-10.0, -30.0, 5.0])
            @test limits.limit == [15.0, 30.0, 10.0] && limits.hits == [0, 1, 0]
            ESFEX.update_steps!(limits, [-15.0, -30.0, 10.0])
            ESFEX.update_steps!(limits, [15.0, -30.0, 10.0])
            @test limits.limit == [7.5, 60.0, 10.0] && limits.hits == [1, 0, 2]
            # A line without a largest capacity is limited once it turns back
            reg = ESFEX.LineLosses("quadratic", [step(1, Inf)], Tuple{Float64, Float64}[], 0, true)
            limits = ESFEX.StepLimits(reg, [40.0])
            ESFEX.update_steps!(limits, [30.0])
            @test limits.limit == [Inf]
            ESFEX.update_steps!(limits, [-70.0])
            @test limits.limit == [35.0]
        end

        @testset "the step limits give way where they leave no solution" begin
            # Line 1 (r = 0.01) delivers 49.5 MW, of the 50 MW that can get
            # through it: Newton's steps go 49.5, 73.8, 85.0, 89.2 MW. Its bus
            # has 49.5 MW of its own: line 2 brings the losses, nothing in the
            # lossless solve and more than its step limit in every later one.
            function two_lines(; hi = 100.0, demand = 49.5)
                m = ESFEX.JuMP.Model(ESFEX.HiGHS.Optimizer)
                ESFEX.JuMP.set_silent(m)
                gen = ESFEX.JuMP.@variable(m, lower_bound = 0)
                f = ESFEX.JuMP.@variable(m, [1:2], upper_bound = hi)
                far = ESFEX.JuMP.@constraint(m, gen - f[2] == 0)
                near = ESFEX.JuMP.@constraint(m, f[2] - f[1] == -49.5)
                served = ESFEX.JuMP.@constraint(m, f[1] == demand)
                ESFEX.JuMP.@objective(m, Min, gen)
                reg = ESFEX.line_losses!(m, "quadratic")
                push!(reg.steps, ESFEX.LossStep(1, f[1], 0.01, 100.0, nothing, (near, served), 0.0),
                      ESFEX.LossStep(2, f[2], 1e-4, 100.0, nothing, (far, near), 0.0))
                m, gen, f, reg, served
            end
            m, gen, f, reg, served = two_lines()
            optimize!(m)
            @test reg.converged && reg.solves == 7      # 4, three of them twice
            @test value(f[1]) ≈ 89.16 atol = 0.01
            lost = ESFEX.loss_value.(reg.steps)
            @test lost ≈ [s.coef * value(s.pf)^2 for s in reg.steps] rtol = 0.005
            @test value(f[1]) - lost[1] / 2 ≈ 49.5
            @test value(gen) ≈ sum(lost) atol = 1e-6
            # A model changed and solved again starts lossless, without limits
            rhs = ESFEX.JuMP.normalized_rhs(served)
            for change in (0.3, 0.0)
                ESFEX.JuMP.set_normalized_rhs(served, rhs + change)
                optimize!(m)
                @test reg.converged
                @test value(f[1]) - ESFEX.loss_value(reg.steps[1]) / 2 ≈ 49.5 + change
                rhs = ESFEX.JuMP.normalized_rhs(served) - change
            end
            @test value(f[1]) ≈ 89.16 atol = 0.01
            # The flows keep their own limits through every solve
            m, _, _, reg, _ = two_lines(hi = 80.0)
            optimize!(m)
            @test string(termination_status(m)) == "INFEASIBLE" && reg.solves == 5
            m, _, _, reg, _ = two_lines(hi = 5.0)
            optimize!(m)
            @test string(termination_status(m)) == "INFEASIBLE" && reg.solves == 1
        end

        @testset "solves after the first keep the LP method" begin
            # Gurobi and CPLEX ignore the previous basis (which they would
            # restart from with simplex, even under barrier) unless the user
            # chose simplex
            params(m) = name -> Dict("Method" => m, "CPXPARAM_LPMethod" => m)[name]
            @test ESFEX.lp_warm_start_off("Gurobi", params(-1)) == ("LPWarmStart" => 0)
            @test ESFEX.lp_warm_start_off("Gurobi", params(2)) == ("LPWarmStart" => 0)
            @test ESFEX.lp_warm_start_off("Gurobi", params(1)) === nothing
            @test ESFEX.lp_warm_start_off("CPLEX", params(4)) == ("CPXPARAM_Advance" => 0)
            @test ESFEX.lp_warm_start_off("CPLEX", params(2)) === nothing
            @test ESFEX.lp_warm_start_off("HiGHS", params(2)) === nothing
            # The parameter holds for each solve only, and the solution stays
            # readable (HiGHS stands in for Gurobi)
            input = lossy_window([(1, 2, 200.0, 0.05)], [130.0, 0.0], [0.0, 200.0], [0.0, 100.0])
            model, _ = create_power_system(input)
            ESFEX.LP_WARM_START_PARAMS["HiGHS"] = ("presolve", "off", "solver", ("simplex",))
            try
                optimize!(model)
                losses_of_the_flows(model)
                @test ESFEX.JuMP.get_attribute(model, "presolve") == "choose"
            finally
                delete!(ESFEX.LP_WARM_START_PARAMS, "HiGHS")
            end
            # A first solve without a solution is returned as it ended
            model, _ = create_power_system(input)
            for (k, v) in (("presolve", "off"), ("solver", "simplex"),
                           ("simplex_iteration_limit", 0))
                ESFEX.JuMP.set_attribute(model, k, v)
            end
            optimize!(model)
            @test string(termination_status(model)) == "ITERATION_LIMIT"
            @test model.ext[:line_losses].solves == 1
        end

        @testset "line losses of the master" begin
            # The same model on each representative day
            H = 48
            window = lossy_window([(1, 2, 200.0, 0.05)], [130.0, 0.0], [0.0, 200.0], [0.0, 100.0]; H)
            net = window.network
            inp = MasterProblemInput(
                years = [2025], network = net, generators = window.generators,
                batteries = BatteryConfig[], base_demand = window.demand,
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                max_curtailment_ratio = 1.0, curtailment_cost = 20.0, verbose = false)
            @test inp.loss_model == "quadratic"
            model, mv, _ = create_master_problem(inp; use_representative_days = true)
            ESFEX.optimize_master!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            @test length(line_steps(model)) == 24
            losses_of_the_flows(model)
            # With "pwl", secants up to the line's capacity
            pm, _, _ = create_master_problem(ESFEX.with_fields(inp; loss_model = "pwl");
                                             use_representative_days = true)
            ESFEX.optimize_master!(pm)
            @test string(termination_status(pm)) == "OPTIMAL"
            r = 0.05 / 100.0
            @test all(s -> ESFEX.JuMP.upper_bound(s.ploss) ≈ r * 200.0^2, line_steps(pm))
            @test line_loss_totals(pm)["lost"] >= line_loss_totals(pm)["of_flows"]

            # A line the master can expand by 50 MW: its curve reaches 250 MW.
            # A candidate corridor has losses too.
            xinp = ESFEX.with_fields(inp; network = ESFEX.with_fields(net;
                transference_invest_max = [50.0, 50.0]))
            xm, xv, _ = create_master_problem(xinp; use_representative_days = true)
            @test ESFEX.transfer_expansion_max(xv, 1, 2, 1) == 50.0
            @test length(line_steps(xm)) == 24 && all(s -> s.capacity == 250.0, line_steps(xm))
            ESFEX.optimize_master!(xm)
            @test string(termination_status(xm)) == "OPTIMAL"
            losses_of_the_flows(xm)
            idle = ESFEX.with_fields(xinp.network; transmission_lines =
                [ESFEX.with_fields(net.transmission_lines[1]; capacity_mw = 0.0)])
            cm, cv, _ = create_master_problem(ESFEX.with_fields(xinp; network = idle);
                                              use_representative_days = true)
            @test length(line_steps(cm)) == 24 && all(s -> s.capacity == 50.0, line_steps(cm))
        end

        @testset "the master writes a line's limits when a flow passes them" begin
            # Free PV at bus 1 for the 100 MW of bus 3, gas at 30 $/MWh there,
            # and a triangle of lines of the same reactance: 2/3 of what bus 1
            # sends takes line 1-3, whose 50 MW let 75 MW of PV through
            H = 48
            function triangle(; invest = 0.0, losses = "none", direct = 50.0, type = "AC")
                window = lossy_window([(1, 2, 200.0, 0.05), (2, 3, 200.0, 0.05), (1, 3, direct, 0.05)],
                                      [200.0, 0.0, 0.0], [0.0, 0.0, 200.0], [0.0, 0.0, 100.0];
                                      H, losses, invest, type)
                return MasterProblemInput(
                    years = [2025], network = window.network, generators = window.generators,
                    batteries = BatteryConfig[], base_demand = window.demand,
                    target_re_penetration = 0.0, initial_re_penetration = 0.0,
                    representative_days_per_year = 1, min_day_separation = 1,
                    max_curtailment_ratio = 1.0, curtailment_cost = 20.0,
                    loss_model = losses, verbose = false)
            end
            rows(m, l) = count(c -> startswith(name(c), "line_cap_pos_l$(l)_") ||
                                    startswith(name(c), "line_cap_neg_l$(l)_"),
                               all_constraints(m; include_variable_in_set_constraints = false))
            waiting(m) = sort!(collect(keys(m.ext[:line_limits].steps)))
            function solved(inp; on_demand = true)
                m, _, _ = create_master_problem(inp; use_representative_days = true,
                                                line_limits_on_demand = on_demand)
                ESFEX.optimize_master!(m)
                @test string(termination_status(m)) == "OPTIMAL"
                return m
            end

            # Built without the limits of its three lines; the solve writes
            # those of the one that passes its limit, for its 24 steps
            inp = triangle()
            model, _, _ = create_master_problem(inp; use_representative_days = true)
            limits = model.ext[:line_limits]
            @test waiting(model) == [1, 2, 3] && all(v -> length(v) == 24, values(limits.steps))
            @test rows(model, 1) == rows(model, 2) == rows(model, 3) == 0
            ESFEX.optimize_master!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            @test limits.rounds == 1 && limits.written == [3] && waiting(model) == [1, 2]
            @test rows(model, 3) == 48 && rows(model, 1) == rows(model, 2) == 0
            @test value(variable_by_name(model, "pf_3_1_3_y1_d1[1]")) ≈ 50.0 atol = 1e-6
            @test value(variable_by_name(model, "pf_1_1_2_y1_d1[1]")) ≈ 25.0 atol = 1e-6
            # The optimum of the master with every limit written
            full = solved(inp; on_demand = false)
            @test !haskey(full.ext, :line_limits) && rows(full, 1) == rows(full, 3) == 48
            @test objective_value(model) ≈ objective_value(full) rtol = 1e-9
            @test objective_value(model) > 0
            # A limit written stays: the next solve is one solve
            ESFEX.optimize_master!(model)
            @test limits.rounds == 1 && rows(model, 3) == 48

            # A file of the model holds every limit: they are written first
            whole, _, _ = create_master_problem(inp; use_representative_days = true)
            ESFEX.write_waiting_rows!(whole)
            @test isempty(waiting(whole)) && rows(whole, 1) == rows(whole, 2) == rows(whole, 3) == 48
            ESFEX.optimize_master!(whole)
            @test whole.ext[:line_limits].rounds == 0
            @test objective_value(whole) ≈ objective_value(full) rtol = 1e-9

            # No line over its limit: one solve, no limit written
            wide = solved(triangle(direct = 200.0))
            @test wide.ext[:line_limits].rounds == 0 && waiting(wide) == [1, 2, 3]
            @test rows(wide, 3) == 0
            @test objective_value(wide) ≈ objective_value(solved(triangle(direct = 200.0); on_demand = false)) atol = 1e-6

            # A line the master can reinforce: its limit holds what is built
            grown = solved(triangle(invest = 50.0))
            @test grown.ext[:line_limits].rounds >= 1 && !(3 in waiting(grown))
            @test objective_value(grown) ≈ objective_value(solved(triangle(invest = 50.0); on_demand = false)) rtol = 1e-9

            # With the losses of the default model each of its solves holds the limits
            lossy = solved(triangle(losses = "quadratic"))
            @test lossy.ext[:line_limits].rounds >= 1 && rows(lossy, 3) == 48
            @test lossy.ext[:line_losses].converged
            @test objective_value(lossy) ≈ objective_value(solved(triangle(losses = "quadratic"); on_demand = false)) rtol = 1e-4

            # A candidate corridor, a DC line and a branch out of service keep
            # their limits in the model: nothing else holds their flow
            net = inp.network
            tr = ESFEX.TransmissionDC(net)
            @test ESFEX.line_limit_waits(tr, 3, 1.0) && ESFEX.line_limit_waits(tr, 3, 0.5)
            @test !ESFEX.line_limit_waits(tr, 3, 0.0)
            @test !ESFEX.line_limit_waits(ESFEX.TransmissionDC(triangle(type = "DC").network), 3, 1.0)
            @test !ESFEX.line_limit_waits(ESFEX.TransmissionDC(triangle(direct = 0.0).network), 3, 1.0)
            cand, _, _ = create_master_problem(triangle(direct = 0.0, invest = 50.0);
                                               use_representative_days = true)
            @test waiting(cand) == [1, 2] && rows(cand, 3) == 48
            dc, _, _ = create_master_problem(triangle(type = "DC"); use_representative_days = true)
            @test isempty(waiting(dc)) && rows(dc, 1) == rows(dc, 3) == 48

            # The rounds on a hand-made model: x1 + x2 = 10 at least cost, the
            # limit of x1 waits
            m = ESFEX.solver_model(ESFEX.create_optimizer(solver_name = "highs", verbose = false))
            ESFEX.JuMP.@variable(m, x[1:2] >= 0)
            ESFEX.JuMP.@constraint(m, x[1] + x[2] == 10)
            ESFEX.JuMP.@objective(m, Min, x[1] + 3 * x[2])
            lim = ESFEX.LineLimits()
            push!(lim.suffixes, "_z")
            lim.steps[7] = [ESFEX.WaitingLimit(x[1], 4.0, 1.0, 1, 1)]
            lim.steps[8] = [ESFEX.WaitingLimit(x[2], 20.0, 0.5, 1, 1)]
            m.ext[:line_limits] = lim
            optimize!(m)
            @test value(x[1]) ≈ 4.0 && value(x[2]) ≈ 6.0 && objective_value(m) ≈ 22.0
            @test lim.rounds == 1 && collect(keys(lim.steps)) == [8]
            @test constraint_by_name(m, "line_cap_pos_l7_t1_z") !== nothing
            @test constraint_by_name(m, "line_cap_neg_l7_t1_z") !== nothing
            @test constraint_by_name(m, "line_cap_pos_l8_t1_z") === nothing
            # A flow within the tolerance of its limit (0.1 kW and 1e-6 of it) is not over it
            t = ESFEX.solver_model(ESFEX.create_optimizer(solver_name = "highs", verbose = false))
            ESFEX.JuMP.@variable(t, y[1:2])
            fix(y[1], 4.0 + 5e-5)
            fix(y[2], 4.0 + 2e-4)
            optimize!(t)
            tol = ESFEX.LineLimits()
            tol.steps[1] = [ESFEX.WaitingLimit(y[1], 4.0, 1.0, 1, 1)]
            tol.steps[2] = [ESFEX.WaitingLimit(y[2], 8.0, 0.5, 1, 1)]
            over, worst = ESFEX.lines_over_limit(tol, ESFEX.SolvedValues(t))
            @test over == [2] && worst ≈ (4.0 + 2e-4) / 4.0
        end

        @testset "a plan of two days tells which lines get their limits first" begin
            # The most loaded first, a load by the highest of its steps; the
            # ones over their limit and the 15 after them
            m = ESFEX.JuMP.Model(ESFEX.HiGHS.Optimizer)
            ESFEX.JuMP.set_silent(m)
            ESFEX.JuMP.@variable(m, y[1:2])
            fix(y[1], -6.0); fix(y[2], 3.0)
            optimize!(m)
            lim = ESFEX.LineLimits()
            lim.steps[4] = [ESFEX.WaitingLimit(y[2], 4.0, 1.0, 1, 1), ESFEX.WaitingLimit(y[1], 10.0, 0.5, 2, 1)]
            lim.steps[2] = [ESFEX.WaitingLimit(y[2], AffExpr(12.0), 0.5, 1, 1)]
            loads = ESFEX.branch_loads(lim, ESFEX.SolvedValues(m))
            @test last.(loads) == [4, 2] && first.(loads) ≈ [1.2, 0.5]
            many = [(1.5 - 0.1 * k, 100 - k) for k in 1:40]     # 4 over, the fifth at its limit
            @test ESFEX.expected_branches(many) == [100 - k for k in 1:19]
            @test ESFEX.expected_branches(loads) == [4, 2]

            # A ring of 20 buses and a weak chord that carries more than its
            # limit, with six days a year and with two
            n, days = 20, 6
            H = 24 * days
            ring = [(b, mod1(b + 1, n), 300.0, 0.05) for b in 1:n]
            function plan_input(; chord = 40.0, days = days, losses = "none", years = [2025])
                gen, load = zeros(n), zeros(H * length(years), n)
                gen[1] = 400.0
                load[:, 11] .= [150.0 + 20.0 * sin(t / 5) + t / 20 for t in 1:H * length(years)]
                w = lossy_window(vcat(ring, [(1, 11, chord, 0.05)]), gen, zeros(n), zeros(n);
                                 H, losses, invest = 0.0, type = "AC")
                return MasterProblemInput(
                    years = years, network = w.network, generators = w.generators,
                    batteries = BatteryConfig[], base_demand = load,
                    hours_per_year = fill(H, length(years)),
                    target_re_penetration = 0.0, initial_re_penetration = 0.0,
                    representative_days_per_year = days, min_day_separation = 0,
                    max_curtailment_ratio = 1.0, curtailment_cost = 20.0,
                    loss_model = losses, verbose = false)
            end
            function run_plan(inp; kw...)
                plan, _, _ = create_master_problem(inp; use_representative_days = true, kw...)
                waits = get(plan.ext, :line_limits, nothing)
                guesses = waits !== nothing && waits.expected !== nothing
                ESFEX.optimize_master!(plan)
                @test string(termination_status(plan)) == "OPTIMAL"
                return plan, waits, guesses
            end
            inp = plan_input()
            full, _, _ = run_plan(inp; line_limits_on_demand = false)
            # Six days: the chord (branch 21) is written before the first
            # solve with the next 15, and one solve is enough
            @test first(ESFEX.congested_branches(inp)) == 21
            m, lim, expected = run_plan(inp)
            @test expected && lim.expected === nothing
            @test lim.rounds == 0 && 21 in lim.written && length(lim.written) == 16
            @test length(lim.steps) == 5
            @test objective_value(m) ≈ objective_value(full) rtol = 1e-7
            # Solved again, no other plan of two days
            ESFEX.optimize_master!(m)
            @test lim.rounds == 0 && length(lim.written) == 16
            # With quadratic losses the plan of two days has none
            l, lim, expected = run_plan(plan_input(losses = "quadratic"))
            @test expected && lim.rounds == 0 && 21 in lim.written
            # Four days: rounds alone, and the same optimum
            four = plan_input(days = 4)
            m, lim, expected = run_plan(four)
            f, _, _ = run_plan(four; line_limits_on_demand = false)
            @test !expected && lim.rounds >= 1 && 21 in lim.written
            @test objective_value(m) ≈ objective_value(f) rtol = 1e-7
            # A stochastic plan asks it of its base case
            sc = [Scenario("a", 0.5, ScenarioMultipliers()), Scenario("b", 0.5, ScenarioMultipliers())]
            s, _, _, _ = ESFEX.create_stochastic_master_problem(ESFEX.StochasticMasterInput(inp, sc, true))
            @test s.ext[:line_limits].expected !== nothing
            ESFEX.optimize_master!(s)
            @test s.ext[:line_limits].rounds == 0 && 21 in s.ext[:line_limits].written
            # Two days without solution guess nothing
            # (constraint hooks of a user, which the two days get too), and
            # a hook that fails there does not stop the plan
            hooks = copy(ESFEX.CONSTRAINT_HOOKS)
            days_seen = Int[]
            ESFEX.register_constraint_hook!("no_plan", (model, vars, input, spec) -> begin
                push!(days_seen, input.representative_days_per_year + input.critical_days)
                x = ESFEX.JuMP.@variable(model, lower_bound = 1.0)
                ESFEX.JuMP.@constraint(model, x <= 0.0)
            end)
            ESFEX.register_constraint_hook!("six_days", (model, vars, input, spec) ->
                input.representative_days_per_year == 6 || error("six days expected"))
            @test isempty(ESFEX.congested_branches(inp; custom_constraints = [Dict("type" => "no_plan")]))
            @test days_seen == [2]
            six, _, _ = create_master_problem(inp; use_representative_days = true,
                                              custom_constraints = [Dict("type" => "six_days")])
            @test_logs (:warn, r"six days expected") match_mode = :any ESFEX.optimize_master!(six)
            @test six.ext[:line_limits].rounds >= 1 && 21 in six.ext[:line_limits].written
            @test objective_value(six) ≈ objective_value(full) rtol = 1e-7
            merge!(empty!(ESFEX.CONSTRAINT_HOOKS), hooks)
            # A guess that misses a line costs a round, not the optimum
            c, _, _ = create_master_problem(inp; use_representative_days = true)
            c.ext[:line_limits].expected = () -> [3, 4, 999]
            ESFEX.optimize_master!(c)
            @test c.ext[:line_limits].rounds >= 1 && issubset([3, 4, 21], c.ext[:line_limits].written)
            @test objective_value(c) ≈ objective_value(full) rtol = 1e-7

            # The plan built again takes the limits of the plan before
            again, _, _ = create_master_problem(inp; use_representative_days = true)
            ESFEX.carry_line_limits!(again, c)
            @test again.ext[:line_limits].expected === nothing
            @test again.ext[:line_limits].written == c.ext[:line_limits].written
            ESFEX.optimize_master!(again)
            @test again.ext[:line_limits].rounds == 0
            @test objective_value(again) ≈ objective_value(full) rtol = 1e-7
        end

        @testset "line losses: a stalled solve is retried, or the one before kept" begin
            # In a myopic run a barrier stalled (Gurobi's SUBOPTIMAL =
            # LOCALLY_SOLVED) on a model that differed from the optimal one
            # before it by 50 loss coefficients (round 37); the dispatch took
            # such a point as it was (round 39). A mock that solves with HiGHS
            # stands in for Gurobi and reports the status `status_of(k, mock)`
            # of its k-th solve. The two DC lines need several solves.
            MOI = ESFEX.MOI
            MOIU = MOI.Utilities
            BH = MOI.RawOptimizerAttribute("BarHomogeneous")
            gurobi = ["BarHomogeneous" => 1]
            O, L = MOI.OPTIMAL, MOI.LOCALLY_SOLVED
            function stalling(status_of)
                model, _ = create_power_system(lossy_window(
                    [(1, 2, 150.0, 0.1), (1, 2, 150.0, 0.1)], [0.0, 0.0], [200.0, 0.0],
                    [0.0, 100.0]; type = "DC", H = 1))
                mock = MOIU.MockOptimizer(MOIU.UniversalFallback(MOIU.Model{Float64}()))
                solves = MOI.TerminationStatusCode[]
                mock.optimize! = function (mk)
                    h = ESFEX.HiGHS.Optimizer()
                    MOI.set(h, MOI.Silent(), true)
                    map = MOI.copy_to(h, mk)
                    MOI.optimize!(h)
                    xs = MOI.get(mk, MOI.ListOfVariableIndices())
                    push!(solves, status_of(length(solves) + 1, mk))
                    MOIU.mock_optimize!(mk, solves[end], (MOI.FEASIBLE_POINT,
                        [MOI.get(h, MOI.VariablePrimal(), map[x]) for x in xs]))
                end
                ESFEX.JuMP.set_optimizer(model, () -> mock)
                ESFEX.JuMP.set_attribute(model, "BarHomogeneous", 0)
                return model, solves
            end
            for (solve, label) in ((ESFEX.optimize_master!, "Master problem"),
                                   ((m; retry) -> ESFEX.optimize_dispatch!(m; retry,
                                        label = "Dispatch window 3"), "Dispatch window 3"))
                # Every solve stalls unless BarHomogeneous = 1: retried with
                # it, and the parameter is set back
                model, solves = stalling((k, mk) -> MOI.get(mk, BH) == 1 ? O : L)
                @test_logs (:warn, Regex("^$(label): the solve ended LOCALLY_SOLVED.*solving " *
                    "again with BarHomogeneous = 1")) match_mode = :any solve(model; retry = gurobi)
                @test termination_status(model) == O && solves[1:4] == [L, O, L, O]
                @test ESFEX.JuMP.get_attribute(model, "BarHomogeneous") == 0
                @test :solve_retry ∉ keys(model.ext) && :solve_label ∉ keys(model.ext)
                losses_of_the_flows(model)

                # The third stalls whatever the parameters: the second, whose
                # losses are not yet those of its flows, is solved again
                for (retry, expected) in ((gurobi, [O, O, L, L, O]), (nothing, [O, O, L, O]))
                    model, solves = stalling((k, mk) -> k in 3:2 + (retry === nothing ? 1 : 2) ? L : O)
                    @test_logs (:warn, r"^Line losses: solve 3 ended LOCALLY_SOLVED; keeping the solve before it \(OPTIMAL\)") match_mode = :any solve(model; retry)
                    @test termination_status(model) == O && solves == expected
                    @test !model.ext[:line_losses].converged
                end
            end
            # A plain optimize! goes on from the point of a stalled solve
            model, solves = stalling((k, mk) -> k == 3 ? L : O)
            optimize!(model)
            @test termination_status(model) == O && solves[1:4] == [O, O, L, O]
            losses_of_the_flows(model)

            # Every solve stalls: its feasible point is what the window has
            # (the adapter keeps it with a warning naming the window)
            model, solves = stalling((k, mk) -> L)
            ESFEX.optimize_dispatch!(model; retry = gurobi)
            @test solves[1:2] == [L, L]
            @test termination_status(model) == L
            @test ESFEX.JuMP.primal_status(model) == MOI.FEASIBLE_POINT

            # A window without line losses: one more solve, as the master
            mock = MOIU.MockOptimizer(MOIU.UniversalFallback(MOIU.Model{Float64}()))
            m = ESFEX.JuMP.direct_model(mock)
            x = ESFEX.JuMP.@variable(m, lower_bound = 0)
            ESFEX.JuMP.@objective(m, Min, x)
            ESFEX.JuMP.set_attribute(m, "BarHomogeneous", 0)
            stalled(mk) = MOIU.mock_optimize!(mk, L, (MOI.FEASIBLE_POINT, [1.0]))
            ok(mk) = MOIU.mock_optimize!(mk, O, (MOI.FEASIBLE_POINT, [0.0]))
            MOIU.set_mock_optimize!(mock, stalled, ok)
            @test_logs (:warn, r"^Dispatch: the solve ended LOCALLY_SOLVED") match_mode = :any ESFEX.optimize_dispatch!(m; retry = gurobi)
            @test termination_status(m) == O
            @test value(x) == 0.0
        end

        @testset "line flow cost is charged on |flow|" begin
            # Inter-system links carry distance × cost_per_mw_km per MWh; the
            # dispatch charged nothing. A cheap unit at the far end serves the
            # load over the line while the flow cost stays below the price gap.
            function flow_run(cost; cheap_bus = 1)
                H = 2; N = 2
                fc = cheap_bus == 1 ? [1.0e-5, 1.0e-4] : [1.0e-4, 1.0e-5]
                gas = mkgen("Gas", "Non-renewable", "Gas", [200.0, 200.0], fc,
                            ones(H, N); nb = N, H = H)
                buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                         BusData(2, 2, 220.0, 50.0, "AC", "PQ", "load", 1.0)]
                line = TransmissionLineData("link_A_B_0", 1, 2, 150.0, 0.1, 0.0, 0.0,
                                            100.0, 220.0, 1, 50.0, "AC", cost)
                net = NetworkConfig(N, N, buses, [1, 2],
                                    [0.0 150.0; 150.0 0.0], [0.0 100.0; 100.0 0.0],
                                    100.0, 0.4, 220.0, 0.6, 1, [0.0, 0.0], [0.0, 0.0],
                                    [line], TransformerData[], ACDCConverterData[],
                                    FrequencyConverterData[], 0.1)
                demand = cheap_bus == 1 ? [0.0 100.0; 0.0 100.0] : [100.0 0.0; 100.0 0.0]
                input = PowerSystemInput(
                    name = "flowcost", year = 2025, network = net, generators = [gas],
                    batteries = BatteryConfig[], demand = demand,
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    mode = "economic_dispatch", solver_name = "highs", verbose = false,
                    loss_model = "none")
                model, vars = create_power_system(input)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                res = extract_solution(model, vars, input)
                imported = sum(value(vars.gen_output[1, cheap_bus, t]) for t in 1:H)
                return imported, res.cost_breakdown.line_flow_cost
            end
            imported, cost = flow_run(5.0e-5)
            @test imported ≈ 200.0 atol = 1e-6
            @test cost ≈ 200.0 * 5.0e-5 rtol = 1e-6
            imported, cost = flow_run(5.0e-5; cheap_bus = 2)    # reverse direction
            @test imported ≈ 200.0 atol = 1e-6
            @test cost ≈ 200.0 * 5.0e-5 rtol = 1e-6
            imported, cost = flow_run(2.0e-4)                   # dearer than the gap
            @test imported ≈ 0.0 atol = 1e-6
            @test cost ≈ 0.0 atol = 1e-9
            # Default constructor: no flow cost
            @test TransmissionLineData("L", 1, 2, 1.0, 0.1, 0.0, 0.0, 1.0, 220.0,
                                       1, 50.0, "AC").flow_cost == 0.0
        end

        @testset "end-of-year SOC floor" begin
            # Rolling windows leave the end SOC free; the year's last window
            # gets a soft floor so the battery does not end the year emptier
            # than it started (the next year restarts from soc_initial).
            H = 4
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            bat = BatteryConfig("Li1", [40.0], [20.0], [20.0], [0.95], [0.95],
                                [0.0], [1.0], [0.5], [0.0], [0.0], [0.0],
                                [10.0], [0.0], [0.0], 0.0, 100.0, [0.0],
                                [0.0], false, "AC", [0.0], [0.0], [0.0])
            function solve_floor(gas_mw; kw...)
                gen = mkgen("GasCC", "Non-renewable", "Gas", [gas_mw],
                            [30.0], ones(H, 1); nb = 1, H = H)
                input = PowerSystemInput(;
                    name = "socfloor", year = 2025, network = net, generators = [gen],
                    batteries = [bat], demand = fill(50.0, H, 1),
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    cyclic_end_soc = false,
                    # No operating reserve: the battery would keep energy
                    # for the reserve it holds (battery_upward_reserve!)
                    reserve_static_default_ratio = 0.0,
                    mode = "economic_dispatch", solver_name = "highs", verbose = false, kw...)
                model, vars = create_power_system(input)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                return extract_solution(model, vars, input)
            end

            # No floor: the stored 20 MWh is spent for free.
            free = solve_floor(100.0)
            @test free.bat_soc[1, 1, end] ≈ 0.0 atol = 1e-6
            # Single-window year: floor at its own initial SOC (20 MWh, 5 % tolerance).
            cyc = solve_floor(100.0; bat_soc_end_min_cyclic = true)
            @test cyc.bat_soc[1, 1, end] ≥ 19.0 - 1e-6
            # Floor above what the window can reach (52 MW gas, 50 MW load: at most
            # 2 MW × 0.95 × 4 h of charging): stays feasible, charges all it can
            # and never sheds load to refill the battery.
            short = solve_floor(52.0; bat_soc_end_min = Dict(1 => Dict(1 => 40.0)))
            @test short.load_shed_total ≈ 0.0 atol = 1e-6
            @test short.bat_soc[1, 1, end] ≈ 20.0 + 4 * 2.0 * 0.95 atol = 1e-4
            # The shortfall's penalty is in the breakdown (soc_violation_cost):
            # the total is the sum of the components
            cb = short.cost_breakdown
            short_mwh = 40.0 * 0.95 - short.bat_soc[1, 1, end]
            @test cb.soc_violation_cost ≈ short_mwh * 0.1 * 1.0e4   # 0.1 × the default VOLL rtol = 1e-6
            @test sum(getfield(cb, f) for f in fieldnames(typeof(cb))
                      if f ∉ (:total, :pe_electrolyzer_cost, :v2g_compensation,
                               :operating_budget_excess)) ≈ cb.total rtol = 1e-9
        end

        @testset "battery SOC carried in MWh" begin
            # The previous window's SOC is energy: used as-is (not as a
            # fraction of a possibly degraded capacity), clamped to bounds.
            H = 2
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            # 2 %/yr degradation, 10 years old: capacity 40 × 0.98^10 ≈ 32.7 MWh.
            bat = BatteryConfig("Li1", [40.0], [20.0], [20.0], [0.95], [0.95],
                                [0.0], [1.0], [0.5], [0.0], [0.0], [0.0],
                                [30.0], [10.0], [0.0], 0.0, 100.0, [0.0],
                                [0.0], false, "AC", [0.02], [0.0], [0.0])
            gen = mkgen("GasCC", "Non-renewable", "Gas", [100.0],
                        [3.0e-5], ones(H, 1); nb = 1, H = H)
            function start_soc(prev)
                input = PowerSystemInput(
                    name = "socprev", year = 2025, base_year = 2025, network = net,
                    generators = [gen], batteries = [bat], demand = fill(50.0, H, 1),
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    cyclic_end_soc = false, battery_soc_prev = prev,
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                return extract_solution(model, vars, input).bat_soc[1, 1, 1]
            end
            @test start_soc(Dict(1 => Dict(1 => 12.0))) ≈ 12.0 atol = 1e-6
            @test start_soc(Dict(1 => Dict(1 => 50.0))) ≈ 40.0 * 0.98^10 atol = 1e-6
            @test start_soc(Dict{Int, Dict{Int, Float64}}()) ≈ 0.5 * 40.0 * 0.98^10 atol = 1e-6
        end

        @testset "maximum SOC is a firm limit" begin
            # SOC <= soc_max · capacity with no slack (BAT-4b), as in the
            # master: the start is clamped to soc_max, and the battery never
            # stores above it, even when load is shed for want of energy.
            H = 4
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            mkbat(soc_min, soc_max, soc_init) = BatteryConfig("Li1", [40.0], [20.0], [20.0],
                [0.95], [0.95], [soc_min], [soc_max], [soc_init], [0.0], [0.0], [0.0],
                [30.0], [0.0], [0.0], 0.0, 100.0, [0.0],
                [0.0], false, "AC", [0.0], [0.0], [0.0])
            # 60 MW of gas for 10 MW and then 80 MW of load: the last two
            # hours need 40 MWh more than the gas, more than the battery holds
            gen = mkgen("GasCC", "Non-renewable", "Gas", [60.0],
                        [3.0e-5], ones(H, 1); nb = 1, H = H)
            function solve_soc(bat; prev = Dict{Int, Dict{Int, Float64}}())
                input = PowerSystemInput(
                    name = "socmax", year = 2025, base_year = 2025, network = net,
                    generators = [gen], batteries = [bat],
                    demand = reshape([10.0, 10.0, 80.0, 80.0], H, 1),
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    # No reserve: its shortfall costs as much as load shed
                    # here, and held reserve would take battery power
                    reserve_static_default_ratio = 0.0,
                    cyclic_end_soc = false, battery_soc_prev = prev,
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                @test !any(startswith(name(v), "soc_viol") for v in all_variables(model))
                return extract_solution(model, vars, input)
            end
            # soc_initial 0.9 above soc_max 0.8: starts at 0.8 × 40 = 32 MWh
            # and stays at or below it; the energy short is shed
            res = solve_soc(mkbat(0.0, 0.8, 0.9))
            @test res.bat_soc[1, 1, 1] ≈ 32.0 atol = 1e-6
            @test maximum(res.bat_soc[1, 1, :]) ≤ 32.0 + 1e-6
            @test res.load_shed_total ≈ 40.0 - 32.0 * 0.95 atol = 1e-4
            # The previous window's energy is clamped to soc_max too
            res = solve_soc(mkbat(0.0, 0.8, 0.5); prev = Dict(1 => Dict(1 => 38.0)))
            @test res.bat_soc[1, 1, 1] ≈ 32.0 atol = 1e-6
            # soc_max below soc_min counts as soc_min (as in the master)
            res = solve_soc(mkbat(0.5, 0.3, 0.5))
            @test res.bat_soc[1, 1, 1] ≈ 20.0 atol = 1e-6
            @test maximum(res.bat_soc[1, 1, :]) ≤ 20.0 + 1e-6
        end

        @testset "ramp rate is per hour, scaled to the time step" begin
            # ramp_up = 0.2/h on 100 MW: 20 MW per 1 h step, 40 MW per 2 h step.
            H = 2
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            function step_change(tres)
                gen = mkgen("GasCC", "Non-renewable", "Gas", [100.0],
                            [3.0e-5], ones(H, 1); nb = 1, H = H)
                gen.ramp_up[1] = 0.2
                gen.ramp_down[1] = 0.2
                input = PowerSystemInput(
                    name = "ramp_tres", year = 2025, network = net, generators = [gen],
                    batteries = BatteryConfig[], demand = reshape([20.0, 90.0], H, 1),
                    temporal = TemporalConfig(H, tres, H, 0, H, H, 1, 1, 1),
                    generator_output_prev = Dict(1 => Dict(1 => 20.0)),
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                optimize!(model)
                res = extract_solution(model, vars, input)
                return res.gen_output[1, 1, 2] - res.gen_output[1, 1, 1]
            end
            @test step_change(1) ≈ 20.0 atol = 1e-6
            @test step_change(2) ≈ 40.0 atol = 1e-6
            @test step_change(6) > 40.0                # 0.2 × 6 ≥ 1: no limit
        end

        @testset "a limit that holds no variable is a bound, not a row" begin
            J = ESFEX.JuMP
            # A model keeps the rows unless it asks for bounds, as the
            # dispatch does: the master's models do not
            m = J.Model()
            x = ESFEX.JuMP.@variable(m, lower_bound = 0, base_name = "x")
            @test name(ESFEX.limit_above!(m, x, 5.0, () -> "kept_up")) == "kept_up"
            @test name(ESFEX.limit_below!(m, x, 1.0, () -> "kept_down")) == "kept_down"
            @test !J.has_upper_bound(x) && J.lower_bound(x) == 0.0

            m = J.Model()
            m.ext[:limits_as_bounds] = true
            x = ESFEX.JuMP.@variable(m, lower_bound = 0, base_name = "x")
            k = ESFEX.JuMP.@variable(m, lower_bound = 0, base_name = "k")
            # A number, or an expression whose coefficients are zero (a
            # capacity the master builds, at a step without availability)
            @test ESFEX.limit_above!(m, x, 5.0, () -> "a") === nothing
            @test J.upper_bound(x) == 5.0
            @test ESFEX.limit_above!(m, x, 0.0 * k + 3.0, () -> "b") === nothing
            @test J.upper_bound(x) == 3.0
            # Only tightened: of several limits the tightest stays
            ESFEX.limit_above!(m, x, 7.0, () -> "c")
            @test J.upper_bound(x) == 3.0
            ESFEX.limit_below!(m, x, 1.0, () -> "d")
            ESFEX.limit_below!(m, x, 0.5, () -> "e")
            @test J.lower_bound(x) == 1.0
            @test J.num_constraints(m; count_variable_in_set_constraints = false) == 0
            # A limit that holds a variable is the row, under its name
            @test name(ESFEX.limit_above!(m, x, 2.0 * k, () -> "row_up")) == "row_up"
            @test name(ESFEX.limit_below!(m, x, 0.5 * k, () -> "row_down")) == "row_down"
            # So is one beyond the variable's other bound (it made the model
            # infeasible, and still does), and one on a fixed variable or on
            # an expression
            @test name(ESFEX.limit_above!(m, x, 0.5, () -> "under")) == "under"
            @test name(ESFEX.limit_below!(m, x, 4.0, () -> "over")) == "over"
            @test (J.lower_bound(x), J.upper_bound(x)) == (1.0, 3.0)
            fix(k, 2.0; force = true)
            @test name(ESFEX.limit_above!(m, k, 9.0, () -> "fixed")) == "fixed"
            @test name(ESFEX.limit_above!(m, x + k, 9.0, () -> "sum")) == "sum"
        end

        @testset "dispatch limits are bounds; a ramp over the whole rating has no row" begin
            # 100 MW at 0.2/h, a 40 MWh battery (soc between 10 and 80 %) and
            # 20 then 90 MW of load, after a window that ended at `prev` MW
            H = 2
            J = ESFEX.JuMP
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            bat = BatteryConfig("Li1", [40.0], [20.0], [15.0],
                [0.95], [0.95], [0.1], [0.8], [0.5], [0.0], [0.0], [0.0],
                [30.0], [0.0], [0.0], 0.0, 100.0, [0.0],
                [0.0], false, "AC", [0.0], [0.0], [0.0])
            function build(tres; prev = 20.0)
                gen = mkgen("GasCC", "Non-renewable", "Gas", [100.0],
                            [3.0e-5], ones(H, 1); nb = 1, H = H)
                gen.ramp_up[1] = 0.2
                gen.ramp_down[1] = 0.2
                input = PowerSystemInput(
                    name = "limits", year = 2025, base_year = 2025, network = net,
                    generators = [gen], batteries = [bat], demand = reshape([20.0, 90.0], H, 1),
                    temporal = TemporalConfig(H, tres, H, 0, H, H, 1, 1, 1),
                    generator_output_prev = Dict(1 => Dict(1 => prev)),
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                return create_power_system(input)
            end
            names(m) = [name(c) for (F, S) in list_of_constraint_types(m)
                        for c in all_constraints(m, F, S)]
            has(m, prefix) = any(startswith(nm, prefix) for nm in names(m))

            m, v = build(1)
            # Rating, demand and the battery's power and levels: bounds
            @test !any(has(m, p) for p in ("gen_max", "max_load_shed", "bat_charge_max",
                                           "bat_discharge_max", "bat_soc_max", "bat_soc_min"))
            @test J.upper_bound(v.gen_output[1, 1, 2]) == 100.0
            @test J.upper_bound(v.load_shed[1, 2]) == 90.0
            @test J.upper_bound(v.bat_charge[1, 1, 1]) == 20.0
            @test J.upper_bound(v.bat_discharge[1, 1, 1]) == 15.0
            @test (J.lower_bound(v.bat_soc[1, 1, 2]), J.upper_bound(v.bat_soc[1, 1, 2])) ==
                  (4.0, 32.0)
            # 20 MW an hour: the ramp limits, its rows are there
            @test all(constraint_by_name(m, nm) !== nothing for nm in
                      ("ramp_up_g1_b1_t2", "ramp_down_g1_b1_t2", "ramp_up_seam_g1_b1",
                       "ramp_down_seam_g1_b1"))
            optimize!(m)
            @test value(v.gen_output[1, 1, 2]) - value(v.gen_output[1, 1, 1]) <= 20.0 + 1e-6

            # 0.2/h over 6 h covers the rating: the output moves between 0
            # and 100 MW whatever the ramp, no row
            m, v = build(6)
            @test !has(m, "ramp_")
            optimize!(m)
            @test string(termination_status(m)) == "OPTIMAL"
            # The ramp down from an output above the rating (the capacity
            # fell between two years) still holds the first step up:
            # 150 - p(1) <= 100
            m, v = build(6; prev = 150.0)
            @test [nm for nm in names(m) if startswith(nm, "ramp_")] == ["ramp_down_seam_g1_b1"]
            seam = constraint_by_name(m, "ramp_down_seam_g1_b1")
            @test normalized_coefficient(seam, v.gen_output[1, 1, 1]) == -1.0
            @test normalized_rhs(seam) == -50.0
        end

        @testset "clustered unit commitment (num_units)" begin
            # Each generator at a bus was ONE on/off unit: a derated fleet
            # (availability < min_power) could never be committed, a 2-unit
            # plant could not run one unit, and a small isolated plant could
            # not follow a load below its whole-plant minimum.
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            # A thermal plant of `n` units; min_up / min_down in hours
            function cgen(name, rated, n, fcost, avail; minp = 0.0, start = 0.0,
                          up = 0.0, down = 0.0, reservable = true)
                z = zeros(1)
                H = size(avail, 1)
                gen = GeneratorConfig(
                    name, "Non-renewable", "Gas", [rated], [minp],
                    [0.5], [0.4], ones(1), ones(1), [up], [down], [start],
                    [fcost], z, z, z, z, avail, reservable,
                    [30.0], z, z, z, 50.0, "AC",
                    z, z, z, z, zeros(H, 1), z, z, z, z, false, z, z, z,
                )
                return ESFEX.with_fields(gen; num_units = [n])
            end
            function run_uc(gens, load; rs = 0.0, init = nothing)
                H = length(load)
                input = PowerSystemInput(
                    name = "cuc", year = 2025, network = net, generators = gens,
                    batteries = BatteryConfig[], demand = reshape(Float64.(load), H, 1),
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    reserve_static_requirement = rs > 0 ? Dict(1 => rs) : Dict{Int,Float64}(),
                    reserve_static_default_ratio = 0.0, loss_of_reserve_static = 1.0,
                    loss_of_load_penalty = 100.0,
                    generator_status_before = init === nothing ?
                        zeros(0, 0, 0) : reshape(Float64.(init), length(gens), 1, :),
                    mode = "unit_commitment", solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                res = extract_solution(model, vars, input)
                return res, model, vars, input
            end
            out(res, g) = res.gen_output[g, 1, :]
            units(res, g) = round.(Int, res.gen_status[g, 1, :])

            # One unit (the default) keeps the binary model
            res, model, vars, _ = run_uc([cgen("A", 100.0, 1, 1.0e-5, ones(2, 1); minp = 0.5)],
                                         [60.0, 60.0])
            @test is_binary(vars.gen_status[1, 1, 1])

            # Derated fleet: 2 × 250 MW at 30 % availability (150 MW), min 40 %
            # of a unit (100 MW). As one 500 MW unit its 200 MW minimum is above
            # what is available, so it was never committed and the load shed.
            avail = fill(0.3, 2, 1)
            res, _, _, _ = run_uc([cgen("ST", 500.0, 1, 1.0e-5, avail; minp = 0.4)], [120.0, 120.0])
            @test res.load_shed_total ≈ 240.0 atol = 1e-6
            res, _, _, _ = run_uc([cgen("ST", 500.0, 2, 1.0e-5, avail; minp = 0.4)], [120.0, 120.0])
            @test res.load_shed_total ≈ 0.0 atol = 1e-6
            @test units(res, 1) == [1, 1]           # one unit: ceil(2 × 0.3) = 1
            @test out(res, 1) ≈ [120.0, 120.0] atol = 1e-6
            # Availability caps the committed units and the total output:
            # 1.2 units' worth lets two units run but never above 150 MW
            res, _, _, _ = run_uc([cgen("ST", 500.0, 4, 1.0e-5, avail; minp = 0.4)], [140.0, 160.0])
            @test all(units(res, 1) .<= 2)
            @test out(res, 1) ≈ [140.0, 150.0] atol = 1e-6
            @test res.load_shed_total ≈ 10.0 atol = 1e-6

            # A 2 × 250 MW plant (min 60 % of a unit) runs one unit for 250 MW
            res, _, _, _ = run_uc([cgen("CC", 500.0, 1, 1.0e-5, ones(2, 1); minp = 0.6)], [250.0, 250.0])
            @test res.load_shed_total ≈ 500.0 atol = 1e-6   # 300 MW minimum as one unit
            res, _, _, _ = run_uc([cgen("CC", 500.0, 2, 1.0e-5, ones(2, 1); minp = 0.6)], [250.0, 250.0])
            @test units(res, 1) == [1, 1]
            @test out(res, 1) ≈ [250.0, 250.0] atol = 1e-6
            @test res.load_shed_total ≈ 0.0 atol = 1e-6

            # An isolated 8 MW diesel plant of 4 units (min 50 %) follows a 2 MW
            # night load and a 7 MW day load
            load = [2.0, 2.0, 7.0, 7.0, 2.0]
            res, _, _, _ = run_uc([cgen("D", 8.0, 4, 1.0e-4, ones(5, 1); minp = 0.5)], load)
            @test res.load_shed_total ≈ 0.0 atol = 1e-6
            @test out(res, 1) ≈ load atol = 1e-6
            @test all(1 .<= units(res, 1) .<= 4)
            @test units(res, 1)[3] == 4             # 7 MW needs all four units

            # Start-up cost is per start of the whole plant: one of 2 units
            # costs half. The plant starts one unit, then a second.
            res, _, _, _ = run_uc([cgen("A", 100.0, 2, 1.0e-5, ones(2, 1); minp = 0.4, start = 1.0e-3)],
                                  [30.0, 80.0])
            @test units(res, 1) == [1, 2]
            @test res.gen_startup[1, 1, :] ≈ [1.0, 1.0] atol = 1e-6
            @test res.cost_breakdown.startup_cost ≈ 2 * 0.5e-3 atol = 1e-9

            # Minimum up time, per unit: without one, a second unit runs for
            # the 80 MW hour. With 3 h up both units (started at t1 and t2)
            # would still be online at t3, where their 50 MW minimum exceeds
            # the 30 MW load, so the dear peaker covers the peak instead.
            peaker(H) = cgen("P", 100.0, 1, 1.0e-4, ones(H, 1))
            load = [30.0, 80.0, 30.0, 30.0]
            res, _, _, _ = run_uc([cgen("A", 100.0, 2, 1.0e-5, ones(4, 1); minp = 0.5), peaker(4)], load)
            @test units(res, 1) == [1, 2, 1, 1]
            @test out(res, 2) ≈ zeros(4) atol = 1e-6
            res, _, _, _ = run_uc([cgen("A", 100.0, 2, 1.0e-5, ones(4, 1); minp = 0.5, up = 3.0),
                                   peaker(4)], load)
            @test units(res, 1) == [1, 1, 1, 1]
            @test out(res, 2) ≈ [0.0, 30.0, 0.0, 0.0] atol = 1e-6
            # Minimum down time, per unit: the unit shut down for the 30 MW hour
            # cannot restart the next hour
            load = [100.0, 30.0, 80.0, 80.0]
            res, _, _, _ = run_uc([cgen("A", 100.0, 2, 1.0e-5, ones(4, 1); minp = 0.5, down = 2.0),
                                   peaker(4)], load; init = [2.0, 0.0])
            @test units(res, 1) == [2, 1, 1, 2]
            @test out(res, 2) ≈ [0.0, 0.0, 30.0, 0.0] atol = 1e-6

            # Spinning reserve: the units online hold rated / N each, within
            # the plant's availability. 40 MW of reserve on a 30 MW load:
            # two of 2 × 50 MW units online give 70 MW of headroom.
            res, model, vars, input = run_uc(
                [cgen("A", 100.0, 2, 1.0e-5, ones(2, 1); minp = 0.2, start = 1.0e-6)],
                [30.0, 30.0]; rs = 40.0)
            @test units(res, 1) == [2, 2]
            @test sum(value.(vars.reserve_static_loss)) ≈ 0.0 atol = 1e-6
            # At 60 % availability two units still run but share 60 MW: 30 MW free
            res, model, vars, input = run_uc(
                [cgen("A", 100.0, 2, 1.0e-5, fill(0.6, 2, 1); minp = 0.2, start = 1.0e-6)],
                [30.0, 30.0]; rs = 40.0)
            @test units(res, 1) == [2, 2]
            @test ESFEX.node_hour_values(vars.reserve_static_loss, 1, 2)[1, :] ≈ [10.0, 10.0] atol = 1e-6
            # Prices are recovered on the LP copy with the integer units fixed
            prices = ESFEX.recover_uc_duals_via_copy(model, vars, input)
            @test prices !== nothing && all(isfinite, prices)
        end

        @testset "variable renewables are not committed; biomass is" begin
            # Rule: a variable renewable (type Renewable with sun / wind /
            # ocean / no fuel, or water without a reservoir) has no
            # commitment and holds no reserve; any other unit is dispatchable.
            vr(type, fuel; res = 0.0) = ESFEX.is_variable_renewable(
                ESFEX.with_fields(mkgen("U", type, fuel, [10.0], [0.0], ones(1, 1); nb = 1, H = 1);
                                  reservoir_capacity = [res]), 1)
            @test all(vr("Renewable", f) for f in ("Sun", "Solar", "PV", "Wind", "Wind offshore",
                                                     "OTEC", "None", "", "Water", "Hydro", "sun"))
            @test !any(vr("Renewable", f) for f in ("Biomass", "Biogas", "Geothermal", "Waste"))
            @test !vr("Renewable", "Water"; res = 100.0)
            @test !vr("Non-renewable", "Gas") && !vr("Non-renewable", "Sun")

            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            H = 4
            unit(name, type, fuel, rated, fcost, avail; minp = 0.0, start = 0.0,
                 reservable = true) = ESFEX.with_fields(
                mkgen(name, type, fuel, [rated], [fcost], avail; nb = 1, H = H);
                min_power = [minp], start_up_cost = [start], reservable = reservable)
            pv = unit("PV", "Renewable", "Sun", 50.0, 0.0, reshape([0.0, 1.0, 1.0, 0.0], H, 1))
            # Biomass, cheaper than gas: min 50 %, a start costs 1e-3
            bio = unit("Bio", "Renewable", "Biomass", 40.0, 1.0e-5, ones(H, 1);
                       minp = 0.5, start = 1.0e-3)
            gas = unit("Gas", "Non-renewable", "Gas", 100.0, 5.0e-5, ones(H, 1);
                       reservable = false)
            function run(mode)
                input = PowerSystemInput(
                    name = "vre", year = 2025, network = net, generators = [pv, bio, gas],
                    batteries = BatteryConfig[], demand = fill(30.0, H, 1),
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    reserve_static_requirement = Dict(1 => 10.0),
                    reserve_static_default_ratio = 0.0, loss_of_reserve_static = 1.0,
                    loss_of_load_penalty = 100.0, curtailment_cost = 1.0e-6,
                    mode = mode, solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                return model, vars, extract_solution(model, vars, input)
            end
            model, vars, res = run("unit_commitment")
            # PV has no status / start-up variables (its start-ups were free
            # and arbitrary: 25,200 for a PV fleet in 720 h)
            @test count(v -> startswith(name(v), "gen_startup"), all_variables(model)) == 2H
            @test count(v -> startswith(name(v), "gen_status"), all_variables(model)) == 2H
            @test all(iszero, res.gen_status[1, 1, :]) && all(iszero, res.gen_startup[1, 1, :])
            # Biomass is committed: online wherever it generates, at least its
            # minimum, and its start is paid
            out_bio, on_bio = res.gen_output[2, 1, :], res.gen_status[2, 1, :]
            @test any(out_bio .> 1.0)
            @test all(on_bio[t] ≈ 1.0 for t in 1:H if out_bio[t] > 1e-6)
            @test all(out_bio .>= 20.0 .* on_bio .- 1e-6)
            @test res.cost_breakdown.startup_cost ≈ 1.0e-3 * sum(res.gen_startup[2, 1, :]) rtol = 1e-6
            @test sum(res.gen_startup[2, 1, :]) ≈ 1.0 atol = 1e-6
            for mode in ("unit_commitment", "economic_dispatch")
                model, vars, res = run(mode)
                # Biomass holds reserve (gas is not reservable, PV never)
                @test sum(value.(vars.reserve_static_loss)) ≈ 0.0 atol = 1e-6
                # Curtailment is PV's only: a biomass unit below its
                # availability spills nothing
                pv_spill = [50.0 * pv.availability[t, 1] - res.gen_output[1, 1, t] for t in 1:H]
                @test ESFEX.node_hour_values(vars.curtailment, 1, H)[1, :] ≈ pv_spill atol = 1e-6
            end
        end

        @testset "reservoir hydro is dispatchable with no on/off decision" begin
            # 40 MW of hydro with 5 MW of inflow and a 10 MWh reservoir, half
            # full: it never has the water for its 50 % minimum (20 MW). As a
            # committed unit it could only stay off and spill its 20 MWh
            # (a status that costs nothing was also a tie the branch and
            # bound did not close: 590 s instead of 6 s in one
            # case). It has no status: it generates what its water
            # gives and holds reserve as a unit that is online.
            @test !ESFEX.is_committed(ESFEX.with_fields(
                mkgen("U", "Renewable", "Water", [10.0], [0.0], ones(1, 1); nb = 1, H = 1);
                reservoir_capacity = [100.0]), 1)
            @test ESFEX.is_committed(
                mkgen("U", "Renewable", "Biomass", [10.0], [0.0], ones(1, 1); nb = 1, H = 1), 1)
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            H = 4
            hydro = ESFEX.with_fields(
                mkgen("Hydro", "Renewable", "Water", [40.0], [0.0], ones(H, 1); nb = 1, H = H);
                min_power = [0.5], start_up_cost = [1.0], reservable = true,
                reservoir_capacity = [10.0], reservoir_initial_level = [0.5],
                reservoir_min_level = [0.0], reservoir_max_level = [1.0],
                reservoir_inflow = fill(5.0, H, 1), reservoir_turbine_efficiency = [1.0],
                reservoir_evaporation_rate = [0.0], reservoir_pump_capacity = [0.0],
                reservoir_pump_efficiency = [1.0], reservoir_spillage_allowed = true)
            gas = ESFEX.with_fields(
                mkgen("Gas", "Non-renewable", "Gas", [100.0], [5.0e-5], ones(H, 1);
                      nb = 1, H = H);
                min_power = [0.0], start_up_cost = [0.0], reservable = false)
            input = PowerSystemInput(
                name = "hydro", year = 2025, network = net, generators = [hydro, gas],
                batteries = BatteryConfig[], demand = fill(30.0, H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                reserve_static_requirement = Dict(1 => 10.0),
                reserve_static_default_ratio = 0.0, loss_of_reserve_static = 1.0,
                loss_of_load_penalty = 100.0, curtailment_cost = 1.0e-6,
                mode = "unit_commitment", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            res = extract_solution(model, vars, input)
            # Only gas has a status and start-ups
            @test count(v -> startswith(name(v), "gen_status"), all_variables(model)) == H
            @test count(v -> startswith(name(v), "gen_startup"), all_variables(model)) == H
            @test all(iszero, res.gen_status[1, 1, :]) && all(iszero, res.gen_startup[1, 1, :])
            # All its water is generated, below the minimum of a committed
            # unit: the 20 MWh of inflow and the 5 % the level may end below
            # its start (soc_end_tolerance, 0.25 MWh)
            out = res.gen_output[1, 1, :]
            @test sum(out) ≈ 20.0 + 5.0 * input.soc_end_tolerance atol = 1e-6
            @test input.soc_end_tolerance < 0.5
            @test maximum(out) < 20.0 - 1e-6
            @test sum(value.(vars.reservoir_spillage[1, 1, :])) ≈ 0.0 atol = 1e-6
            # Its headroom covers the reserve (gas is not reservable), and
            # its start-up cost is never paid
            @test sum(value.(vars.reserve_static_loss)) ≈ 0.0 atol = 1e-6
            @test res.cost_breakdown.startup_cost ≈ 0.0 atol = 1e-9
        end

        @testset "ramps limit the units that stay on" begin
            # A base unit of 100 MW, 80 % minimum, 5 %/h: 15 MW per 3-h step
            # beside a dear gas unit, 150 MW of demand
            H = 8
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            function run_ramp(mode, avail; prev = NaN, units = 1, on = units, pmin = 0.8, ramp = 0.05,
                              demand = 150.0)
                base = ESFEX.with_fields(
                    mkgen("Base", "Non-renewable", "U", [100.0], [1.0],
                          reshape(Float64.(avail), H, 1); nb = 1, H = H);
                    min_power = [pmin], ramp_up = [ramp], ramp_down = [ramp],
                    num_units = [units])
                gas = mkgen("Gas", "Non-renewable", "Gas", [200.0], [50.0], ones(H, 1); nb = 1, H = H)
                seam = isnan(prev) ? (;) : (;
                    generator_output_prev = Dict(1 => Dict(1 => prev)),
                    generator_status_before = reshape([Float64(on), 0.0], 2, 1, 1))
                input = PowerSystemInput(;
                    name = "ramps", year = 2025, network = net, generators = [base, gas],
                    batteries = BatteryConfig[], demand = fill(demand, H, 1),
                    temporal = TemporalConfig(H, 3, H, 0, H, H, 1, 1, 1),
                    mode = mode, solver_name = "highs", verbose = false, seam...)
                model, vars = create_power_system(input)
                optimize!(model)
                @test termination_status(model) == ESFEX.MOI.OPTIMAL
                return ESFEX.JuMP.has_values(model) ?
                    [value(vars.gen_output[1, 1, t]) for t in 1:H] : fill(NaN, H)
            end
            uc, ed = "unit_commitment", "economic_dispatch"
            # Back from an outage: it starts at its minimum and climbs
            @test run_ramp(uc, [0, 0, 1, 1, 1, 1, 1, 1]) ≈
                [0, 0, 80, 95, 100, 100, 100, 100] atol = 1e-5
            @test run_ramp(ed, [0, 0, 1, 1, 1, 1, 1, 1]) ≈
                [0, 0, 15, 30, 45, 60, 75, 90] atol = 1e-5
            # An outage takes it down from any level, inside a window, at its
            # start and one step after it; the units still there follow the ramp
            for mode in (uc, ed)
                @test run_ramp(mode, [1, 1, 1, 0, 0, 0, 0, 0]) ≈
                    [100, 100, 100, 0, 0, 0, 0, 0] atol = 1e-5
                @test run_ramp(mode, zeros(H); prev = 100.0) ≈ zeros(H) atol = 1e-5
                @test run_ramp(mode, [1, 0, 0, 0, 0, 0, 0, 0]; prev = 100.0) ≈
                    [100, 0, 0, 0, 0, 0, 0, 0] atol = 1e-5
                # Part of it: 100 -> 90 MW available
                @test run_ramp(mode, fill(0.9, H); prev = 100.0) ≈ fill(90.0, H) atol = 1e-5
            end
            # The seam limits the climb of a unit that was on
            @test run_ramp(uc, ones(H); prev = 80.0) ≈ [95; fill(100, H - 1)] atol = 1e-5
            # Without an outage it follows its ramp down with the load
            @test run_ramp(uc, ones(H); prev = 100.0, demand = 85.0) ≈ fill(85.0, H) atol = 1e-5
            # A ramp above the minimum starts the unit at the ramp's level
            @test run_ramp(uc, [0, 0, 1, 1, 1, 1, 1, 1]; pmin = 0.1, ramp = 0.1) ≈
                [0, 0, 30, 60, 90, 100, 100, 100] atol = 1e-5
            # Two units of 50 MW: both start at 40 and climb 7.5 a step
            @test run_ramp(uc, [0, 0, 1, 1, 1, 1, 1, 1]; units = 2) ≈
                [0, 0, 80, 95, 100, 100, 100, 100] atol = 1e-5
            # One of them out: the other keeps its 50 MW. The ramp of a plant
            # is that of its total: 40 MW started and 7.5 MW of climb
            @test run_ramp(uc, [1, 1, 0.5, 0.5, 0.5, 0.5, 1, 1]; units = 2, prev = 100.0) ≈
                [100, 100, 50, 50, 50, 50, 97.5, 100] atol = 1e-5
        end

        @testset "minimum times count from the windows before" begin
            H = 8
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            # Units online of plant A, beside a plant that can serve it all.
            # `cheap`: A is wanted on in every step; else in none
            function on_steps(before; units = 1, up = 0.0, down = 0.0, cheap = false,
                              avail = ones(H), tres = 1, load = 100.0)
                a = ESFEX.with_fields(
                    mkgen("A", "Non-renewable", "U", [100.0], [cheap ? 1.0 : 50.0],
                          reshape(Float64.(avail), H, 1); nb = 1, H = H);
                    min_power = [0.5], min_up_time = [up], min_down_time = [down],
                    num_units = [units])
                other = mkgen("B", "Non-renewable", "Gas", [200.0], [10.0], ones(H, 1); nb = 1, H = H)
                input = PowerSystemInput(
                    name = "seam", year = 2025, network = net, generators = [a, other],
                    batteries = BatteryConfig[], demand = fill(load, H, 1),
                    temporal = TemporalConfig(H, tres, H, 0, H, H, 1, 1, 1),
                    generator_status_before = reshape(repeat(Float64.(before); inner = 2), 2, 1, :),
                    mode = "unit_commitment", solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                optimize!(model)
                @test termination_status(model) == ESFEX.MOI.OPTIMAL
                return ESFEX.JuMP.has_values(model) ?
                    [round(Int, value(vars.gen_status[1, 1, t])) for t in 1:H] : Int[]
            end
            on(n, u = 1) = [fill(u, n); zeros(Int, H - n)]
            off(n, u = 1) = [zeros(Int, n); fill(u, H - n)]
            # On for 2 h of 5: 3 h left. On for 5 h or more: free
            @test on_steps([0, 1, 1]; up = 5.0) == on(3)
            @test on_steps([0, 1, 1, 1, 1, 1]; up = 5.0) == on(0)
            @test on_steps([0, 0, 0, 0, 0, 1]; up = 5.0) == on(4)
            # Since before the steps given: they are as many as the minimum
            @test on_steps([1, 1, 1, 1, 1]; up = 5.0) == on(0)
            # Off for 2 h of 5: it cannot start for 3 h
            @test on_steps([1, 0, 0]; down = 5.0, cheap = true) == off(3)
            @test on_steps([1, 0, 0, 0, 0, 0]; down = 5.0, cheap = true) == off(0)
            # Hours, not steps: 5 h are two steps of 3 h
            @test on_steps([0, 1]; up = 5.0, tres = 3) == on(1)
            @test on_steps([1, 0]; down = 5.0, tres = 3, cheap = true) == off(1)
            # Longer than the window
            @test on_steps([0, 1]; up = 72.0) == on(H)
            @test on_steps([1, 0]; down = 72.0, cheap = true) == off(H)
            # No window before: nothing left
            @test on_steps(Int[]; up = 5.0, down = 5.0) == on(0)

            # An outage takes the unit off, and what was left ends there: it
            # does not come back when the outage is over
            @test on_steps([0, 1]; up = 6.0, avail = [1, 1, 0, 0, 1, 1, 1, 1]) == on(2)
            @test on_steps([0, 1]; up = 6.0, down = 4.0, avail = [0, 1, 1, 1, 1, 1, 1, 1]) == on(0)
            # Below its minimum output it cannot run either
            @test on_steps([0, 1]; up = 6.0, avail = [1, 1, 1, 0.4, 1, 1, 1, 1]) == on(3)
            # Taken off by an outage in a window before: nothing left of it
            @test on_steps([0, 1, 1, 0, 0]; up = 8.0) == on(0)

            # Two units of 50 MW, each with its own time: one started 1 h
            # ago and one 4 h ago
            @test on_steps([0, 1, 1, 1, 2]; units = 2, up = 6.0) == [2, 2, 1, 1, 1, 0, 0, 0]
            @test on_steps([2, 1, 1, 1, 0]; units = 2, down = 6.0, cheap = true) ==
                [0, 0, 1, 1, 1, 2, 2, 2]
            # One of the two is out: the other one stays
            @test on_steps([0, 2]; units = 2, up = 4.0, avail = [1, 0.5, 1, 1, 1, 1, 1, 1]) ==
                [2, 1, 1, 0, 0, 0, 0, 0]
        end

        @testset "a battery or electrolyzer outage is not a ramp" begin
            H = 6
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            z = [0.0]
            bat = BatteryConfig("Li1", [400.0], [20.0], [20.0], [1.0], [1.0], z, [1.0], [0.9], z,
                                z, z, [10.0], z, z, 0.0, 100.0, [1.0e-6], z, false, "AC",
                                z, z, [1.0], [0.1], [0.1], z, true, zeros(0, 1))
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [50.0], ones(H, 1); nb = 1, H = H)
            # Discharging 20 MW when the window before ended: it stops at 2 MW/h,
            # and at once with the outage
            for (mask, want) in (([0.0 0 0 0 0 0], zeros(H)), ([1.0 1 0 0 0 0], [18, 16, 0, 0, 0, 0]))
                input = PowerSystemInput(;
                    name = "bat_out", year = 2025, network = net, generators = [gas],
                    batteries = [bat], demand = fill(60.0, H, 1),
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    battery_discharge_prev = Dict(1 => Dict(1 => 20.0)),
                    outage_masks = Dict{String, Any}("battery" => mask),
                    cyclic_end_soc = false,
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                optimize!(model)
                @test termination_status(model) == ESFEX.MOI.OPTIMAL
                ESFEX.JuMP.has_values(model) || continue
                @test [value(vars.bat_discharge[1, 1, t]) for t in 1:H] ≈ want atol = 1e-5
            end
            elz = ElectrolyzerConfig([5.0], [0.7], [0.6], 50.0, [0.2], [0.2],
                                     [0.0], [0.0], [0.0], [-5.0e-4], 0.0, [20.0])
            input = PowerSystemInput(;
                name = "elz_out", year = 2025, network = net,
                generators = [mkgen("Gas", "Non-renewable", "Gas", [100.0], [3.0e-5], ones(H, 1); nb = 1, H = H)],
                batteries = BatteryConfig[], demand = fill(60.0, H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                electrolyzers = [elz], outage_masks = Dict{String, Any}("electrolyzer" => [1.0 1 1 1 0 0]),
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            optimize!(model)
            @test [value(vars.electrolyzer_power[1, 1, t]) for t in 1:H] ≈ [5, 5, 5, 5, 0, 0] atol = 1e-5
        end

        @testset "min up/down times are hours, not steps" begin
            # 4 h minimum at 2-h steps spans 2 steps: at t=4 only τ = 3, 4.
            H = 4
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            gen = mkgen("GasCC", "Non-renewable", "Gas", [100.0],
                        [3.0e-5], ones(H, 1); nb = 1, H = H)
            gen.min_up_time[1] = 4.0   # shares its vector with min_down_time
            input = PowerSystemInput(
                name = "minup", year = 2025, network = net, generators = [gen],
                batteries = BatteryConfig[], demand = fill(50.0, H, 1),
                temporal = TemporalConfig(H, 2, H, 0, H, H, 1, 1, 1),
                mode = "unit_commitment", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            @test constraint_by_name(model, "min_up_g1_b1_t4_tau3") !== nothing
            @test constraint_by_name(model, "min_up_g1_b1_t4_tau2") === nothing
            @test constraint_by_name(model, "min_down_g1_b1_t4_tau3") !== nothing
            @test constraint_by_name(model, "min_down_g1_b1_t4_tau2") === nothing
        end

        @testset "electrolyzer limited by rated power and ramp" begin
            # A paying electrolyzer (negative variable cost) used to absorb all
            # spare generation: its rated power was never enforced.
            H = 3
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            gen = mkgen("GasCC", "Non-renewable", "Gas", [12.0],
                        [3.0e-5], ones(H, 1); nb = 1, H = H)
            # 5 MW, ramp 0.4/h → at most 2 MW change per 1-h step.
            elz = ElectrolyzerConfig([5.0], [0.7], [0.6], 50.0, [0.4], [0.4],
                                     [0.0], [0.0], [0.0], [-5.0e-4], 0.0, [20.0])
            input = PowerSystemInput(
                name = "elz", year = 2025, network = net, generators = [gen],
                batteries = BatteryConfig[], demand = reshape([10.0, 5.0, 5.0], H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                electrolyzer_config = elz,
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            p = value.(vars.electrolyzer_power[1, 1, :])
            @test all(p .<= 5.0 + 1e-6)
            @test p ≈ [2.0, 4.0, 5.0] atol = 1e-6   # 12 MW gas − 10 MW load, then ramp

            # Scheduled outage (was accepted but ignored): out in step 2, half in step 3
            input = PowerSystemInput(
                name = "elz", year = 2025, network = net, generators = [gen],
                batteries = BatteryConfig[], demand = reshape([10.0, 5.0, 5.0], H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                electrolyzer_config = elz,
                outage_masks = Dict{String, Any}("electrolyzer" => [1.0 0.0 0.5]),
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            optimize!(model)
            @test value.(vars.electrolyzer_power[1, 1, :]) ≈ [2.0, 0.0, 2.0] atol = 1e-6
        end

        @testset "every electrolyzer is dispatched and reported" begin
            # Only the first electrolyzer of a system reached the model. Two
            # paying electrolyzers of 5 and 3 MW on 20 MW of spare gas: both
            # run at rated power, and each reports its own power and H2.
            H = 2
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            gen = mkgen("GasCC", "Non-renewable", "Gas", [30.0],
                        [3.0e-5], ones(H, 1); nb = 1, H = H)
            elz(rated, eff) = ElectrolyzerConfig([rated], [eff], [eff], 50.0, [0.0], [0.0],
                                                 [0.0], [0.0], [0.0], [-5.0e-4], 0.0, [20.0])
            input = PowerSystemInput(
                name = "elz2", year = 2025, network = net, generators = [gen],
                batteries = BatteryConfig[], demand = reshape([10.0, 10.0], H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                electrolyzers = [elz(5.0, 0.7), elz(3.0, 0.5)],
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            res = extract_solution(model, vars, input)
            @test size(res.electrolyzer_power) == (2, 1, H)
            @test res.electrolyzer_power[1, 1, :] ≈ [5.0, 5.0] atol = 1e-6
            @test res.electrolyzer_power[2, 1, :] ≈ [3.0, 3.0] atol = 1e-6
            # kg/h = MW × 1000 × eff / (kWh/kg)
            @test res.electrolyzer_h2[1, 1, 1] ≈ 5.0 * 1000 * 0.7 / 50 atol = 1e-6
            @test res.electrolyzer_h2[2, 1, 1] ≈ 3.0 * 1000 * 0.5 / 50 atol = 1e-6
            @test res.total_generation ≈ 2 * (10.0 + 8.0) atol = 1e-6
        end

        @testset "transmission corridor charged once, at its dearer end" begin
            # A corridor has one variable; each of its two directions used
            # to be charged its own end's cost, so a MW of line cost c_i + c_j.
            inv = Dict((1, 2) => :a, (1, 3) => :zone, (2, 3) => :c)
            costs = [0.0, 80.0, 30.0]   # bus 1 left at 0 (not set)
            terms = Dict(ESFEX.corridor_cost_terms(inv, costs))
            @test terms == Dict(:a => 80.0, :zone => 30.0, :c => 80.0)
        end

        @testset "reserves are headroom, not consumption" begin
            # Reserves used to enter the power balance as consumption: the model
            # generated the dynamic reserve as real energy (70 MW for a 50 MW load).
            H = 2
            function rgen(name, rated, fcost; minp = 0.0, start = 0.0)
                z = zeros(1)
                GeneratorConfig(
                    name, "Non-renewable", "Gas", [rated], [minp],
                    [0.5], [0.4], ones(1), ones(1), z, z, [start],
                    [fcost], z, z, z, z, ones(H, 1), true,
                    [30.0], z, z, z, 50.0, "AC",
                    z, z, z, z, zeros(H, 1), z, z, z, z, false, z, z, z,
                )
            end
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            function solve(gens, load, rs, rd; mode = "economic_dispatch")
                input = PowerSystemInput(
                    name = "res", year = 2025, network = net, generators = gens,
                    batteries = BatteryConfig[], demand = fill(load, H, 1),
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    reserve_static_requirement = rs > 0 ? Dict(1 => rs) : Dict{Int,Float64}(),
                    reserve_dynamic_requirement = rd > 0 ? Dict(1 => rd) : Dict{Int,Float64}(),
                    reserve_static_default_ratio = 0.0, dynamic_reserve_contribution = 0.5,
                    loss_of_reserve_static = 1.0, loss_of_reserve_dynamic = 1.0,
                    loss_of_load_penalty = 100.0,
                    mode = mode, solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                gen = [sum(value(vars.gen_output[g, 1, t]) for t in 1:H) / H for g in 1:length(gens)]
                dyn(A) = ESFEX.node_hour_values(A, 1, H)
                short = sum(dyn(vars.reserve_static_loss) .+ dyn(vars.reserve_dynamic_loss)) / H
                return gen, short, dyn(vars.reserve_dynamic)[1, :]
            end
            cheap(cap) = rgen("A", cap, 1.0e-5)
            dear(cap; kw...) = rgen("B", cap, 1.0e-4; kw...)

            # Ample headroom: both reserves held, nothing generated beyond the load.
            gen, short, rdyn = solve([cheap(100.0), dear(100.0)], 50.0, 20.0, 20.0)
            @test sum(gen) ≈ 50.0 atol = 1e-6
            @test short ≈ 0.0 atol = 1e-6
            @test all(rdyn .<= 20.0 + 1e-6)
            # Only 5 MW of headroom: dynamic reserve cannot exceed it.
            gen, short, _ = solve([cheap(60.0), dear(50.0)], 105.0, 0.0, 20.0)
            @test sum(gen) ≈ 105.0 atol = 1e-6
            @test short ≈ 15.0 atol = 1e-6
            # Static and dynamic share the same 25 MW of headroom.
            gen, short, _ = solve([cheap(60.0), dear(50.0)], 85.0, 20.0, 20.0)
            @test sum(gen) ≈ 85.0 atol = 1e-6
            @test short ≈ 15.0 atol = 1e-6
            # Unit commitment: an offline unit holds no spinning reserve, so B
            # (minimum 20 MW) must run to keep 30 MW free.
            gen, short, _ = solve([cheap(70.0), dear(50.0; minp = 0.4, start = 1.0e-3)],
                                  60.0, 30.0, 0.0; mode = "unit_commitment")
            @test gen ≈ [40.0, 20.0] atol = 1e-6
            @test short ≈ 0.0 atol = 1e-6
        end

        @testset "preventive N-1 shortfall is priced" begin
            # The objective was built before the N-1 constraints existed, so
            # their shortfall slacks cost nothing and N-1 had no effect. The
            # constraint also required the other units' OUTPUT to cover demand,
            # which penalised every MW of the largest unit; it is headroom now.
            H = 2
            function ngen(name, rated, fcost; start = 0.0, ramp = 1.0)
                z = zeros(1)
                GeneratorConfig(
                    name, "Non-renewable", "Gas", [rated], [0.0],
                    [0.5], [0.4], [ramp], [ramp], z, z, [start],
                    [fcost], z, z, z, z, ones(H, 1), true,
                    [30.0], z, z, z, 50.0, "AC",
                    z, z, z, z, zeros(H, 1), z, z, z, z, false, z, z, z,
                )
            end
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            function solve_n1(gens, load; mode = "economic_dispatch", scopf = false,
                              corrective = false, rtype = "largest_unit", rpct = 0.15)
                input = PowerSystemInput(
                    name = "n1", year = 2025, network = net, generators = gens,
                    batteries = BatteryConfig[], demand = fill(load, H, 1),
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    reserve_static_default_ratio = 0.0, loss_of_reserve_static = 1.0,
                    loss_of_load_penalty = 100.0,
                    n1_security_enabled = true, n1_generation_enabled = true,
                    n1_scopf_enabled = scopf, n1_corrective_enabled = corrective,
                    n1_generation_reserve_type = rtype,
                    n1_generation_reserve_percentage = rpct,
                    mode = mode, solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                res = extract_solution(model, vars, input)
                gen = [value(vars.gen_output[g, 1, 1]) for g in 1:length(gens)]
                on = vars.gen_status === nothing ? nothing :
                    [value(vars.gen_status[g, 1, 1]) for g in 1:length(gens)]
                return gen, objective_value(model), res.cost_breakdown.n1_security_shortfall_cost, on
            end

            # The cheap 100 MW unit is the largest; the 60 MW unit can replace
            # its 50 MW, so the system is secure with the cheap unit running.
            gen, _, cost, _ = solve_n1([ngen("A", 100.0, 1.0e-5), ngen("B", 60.0, 1.0e-4)], 50.0)
            @test gen ≈ [50.0, 0.0] atol = 1e-6
            @test cost ≈ 0.0 atol = 1e-6
            # A 30 MW backup leaves 20 MW short each hour, charged at
            # loss_of_reserve_static and reported in the cost breakdown.
            gen, obj, cost, _ = solve_n1([ngen("A", 100.0, 1.0e-5), ngen("B", 30.0, 1.0e-4)], 50.0)
            @test cost ≈ 20.0 * H atol = 1e-6
            @test obj >= cost
            # Unit commitment: an offline unit cannot respond, so B is started
            # (despite its start-up cost) and kept idle.
            gen, _, cost, on = solve_n1([ngen("A", 100.0, 1.0e-5), ngen("B", 60.0, 1.0e-4; start = 1.0e-3)], 50.0;
                                        mode = "unit_commitment")
            @test gen ≈ [50.0, 0.0] atol = 1e-6
            @test on[2] ≈ 1.0 atol = 1e-6
            @test cost ≈ 0.0 atol = 1e-6

            # SCOPF uses the same headroom test; its old hard form (others'
            # output >= demand) forced the largest unit to 0.
            gen, _, cost, _ = solve_n1([ngen("A", 100.0, 1.0e-5), ngen("B", 60.0, 1.0e-4)], 50.0;
                                       scopf = true)
            @test gen ≈ [50.0, 0.0] atol = 1e-6
            @test cost ≈ 0.0 atol = 1e-6
            _, _, cost, _ = solve_n1([ngen("A", 100.0, 1.0e-5), ngen("B", 30.0, 1.0e-4)], 50.0;
                                     scopf = true)
            @test cost ≈ 20.0 * H atol = 1e-6
            # Corrective: B re-dispatches within one step of its ramp (0.25 pu/h
            # of 60 MW = 15 MW), so A may carry only what B can pick up.
            gen, _, cost, _ = solve_n1([ngen("A", 100.0, 1.0e-5), ngen("B", 60.0, 1.0e-4; ramp = 0.25)],
                                       50.0; scopf = true, corrective = true)
            @test gen ≈ [15.0, 35.0] atol = 1e-6
            @test cost ≈ 0.0 atol = 1e-6

            # Reserve type "percentage" (was ignored: always largest unit).
            # One 60 MW unit serving 50 MW: losing it leaves nothing (50 MW
            # short), but a 50 % reserve only needs 25 MW of headroom, of
            # which the unit itself provides 10.
            _, _, cost, _ = solve_n1([ngen("A", 60.0, 1.0e-5)], 50.0)
            @test cost ≈ 50.0 * H atol = 1e-6
            _, _, cost, _ = solve_n1([ngen("A", 60.0, 1.0e-5)], 50.0;
                                     rtype = "percentage", rpct = 0.5)
            @test cost ≈ 15.0 * H atol = 1e-6
            _, _, cost, _ = solve_n1([ngen("A", 60.0, 1.0e-5)], 50.0;
                                     rtype = "percentage", rpct = 0.2)
            @test cost ≈ 0.0 atol = 1e-6

            # n1_security_cost = objective with N-1 − objective without it
            # (was always 0). Corrective N-1 moves 35 MW from A to the dearer
            # B in both steps; a short backup only adds the shortfall penalty.
            function n1_security(gens; kw...)
                input = PowerSystemInput(;
                    name = "n1", year = 2025, network = net, generators = gens,
                    batteries = BatteryConfig[], demand = fill(50.0, H, 1),
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    reserve_static_default_ratio = 0.0, loss_of_reserve_static = 1.0,
                    loss_of_load_penalty = 100.0,
                    n1_security_enabled = true, n1_generation_enabled = true,
                    mode = "economic_dispatch", solver_name = "highs", verbose = false,
                    kw...)
                model, vars = create_power_system(input)
                optimize!(model)
                before = extract_solution(model, vars, input).n1_security_cost
                c = compute_n1_security_cost!(model, input)
                res = extract_solution(model, vars, input)
                return before, c, res.n1_security_cost, value(vars.gen_output[1, 1, 1])
            end
            before, c, stored, a_out = n1_security(
                [ngen("A", 100.0, 1.0e-5), ngen("B", 60.0, 1.0e-4; ramp = 0.25)];
                n1_scopf_enabled = true, n1_corrective_enabled = true)
            @test before == 0.0                       # not computed: stays 0
            @test c ≈ 35.0 * (1.0e-4 - 1.0e-5) * H rtol = 1e-6
            @test stored ≈ c
            @test a_out ≈ 15.0 atol = 1e-6            # original solution untouched
            _, c, _, _ = n1_security([ngen("A", 100.0, 1.0e-5), ngen("B", 30.0, 1.0e-4)])
            @test c ≈ 20.0 * H rtol = 1e-6
            # N-1 off: nothing to compute
            _, c, stored, _ = n1_security([ngen("A", 100.0, 1.0e-5)];
                                          n1_security_enabled = false)
            @test c == 0.0 && stored == 0.0
        end

        @testset "N-1 security cost over a window's committed steps" begin
            # A rolling window keeps its first `keep` steps. The cost of N-1
            # was the whole-window difference, which the runner scaled by
            # keep / H; it is now both objectives over the kept steps.
            H, keep = 4, 1
            function ngen4(name, rated, fcost)
                z = zeros(1)
                GeneratorConfig(
                    name, "Non-renewable", "Gas", [rated], [0.0],
                    [0.5], [0.4], [1.0], [1.0], z, z, [0.0],
                    [fcost], z, z, z, z, ones(H, 1), true,
                    [30.0], z, z, z, 50.0, "AC",
                    z, z, z, z, zeros(H, 1), z, z, z, z, false, z, z, z,
                )
            end
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            # Losing A leaves B's 30 MW: 20 MW short at 50 MW, none at 20 MW
            input = PowerSystemInput(;
                name = "n1", year = 2025, network = net,
                generators = [ngen4("A", 100.0, 1.0e-5), ngen4("B", 30.0, 1.0e-4)],
                batteries = BatteryConfig[], demand = reshape([50.0, 20.0, 20.0, 50.0], H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                reserve_static_default_ratio = 0.0, loss_of_reserve_static = 1.0,
                loss_of_load_penalty = 100.0,
                n1_security_enabled = true, n1_generation_enabled = true,
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            optimize!(model)
            @test compute_n1_security_cost!(model, input) ≈ 40.0 rtol = 1e-6
            @test extract_solution(model, vars, input).n1_security_cost ≈ 40.0 rtol = 1e-6
            cs = ESFEX.committed_steps(vars, H, keep)
            part = extract_solution(model, vars, input; committed = cs)
            @test part.n1_security_cost ≈ 20.0 rtol = 1e-6     # was 40 (× 1/4 = 10)
            @test part.n1_security_cost ≈ part.cost_breakdown.n1_security_shortfall_cost rtol = 1e-6
            cs3 = ESFEX.committed_steps(vars, H, 3)
            @test extract_solution(model, vars, input; committed = cs3).n1_security_cost ≈
                  20.0 rtol = 1e-6
        end

        @testset "ACOPF line limits follow scheduled outages" begin
            # The AC thermal limits ignored the outage masks (and investment)
            # that the DC limits apply. Line at 20 % in step 1: 20 MVA of 50 MW.
            H = 2
            gen = mkgen("Gas", "Non-renewable", "Gas", [200.0, 0.0], [1.0e-5, 1.0e-5],
                        ones(H, 2); nb = 2, H = H)
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "load", 1.0)]
            line = TransmissionLineData("L12", 1, 2, 100.0, 0.1, 0.01, 0.0, 100.0, 220.0, 1, 50.0, "AC")
            net2 = NetworkConfig(2, 2, buses, [1, 2], [0.0 100.0; 100.0 0.0],
                                 [0.0 100.0; 100.0 0.0], 100.0, 0.4, 220.0, 0.6, 1,
                                 [0.0, 0.0], [0.0, 0.0], [line], TransformerData[],
                                 ACDCConverterData[], FrequencyConverterData[], 0.1)
            input = PowerSystemInput(
                name = "ac", year = 2025, network = net2, generators = [gen],
                batteries = BatteryConfig[], demand = [0.0 50.0; 0.0 50.0],
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                outage_masks = Dict{String, Any}("line" => Dict("L12" => [0.2, 1.0])),
                power_flow_mode = "acopf_polar", mode = "economic_dispatch",
                solver_name = "ipopt", verbose = false)
            model, vars = create_power_system(input)
            optimize!(model)
            @test string(termination_status(model)) in ("LOCALLY_SOLVED", "OPTIMAL")
            res = extract_solution(model, vars, input)
            @test sum(res.load_shed[:, 1]) ≈ 30.0 atol = 0.5
            @test sum(res.load_shed[:, 2]) ≈ 0.0 atol = 0.01
        end

        @testset "AC-OPF: open branches, limits on demand, start from the DC dispatch" begin
            # Three buses in a triangle: the cheap unit at bus 1, a dear one
            # at bus 3, 90 MW at bus 2. L12 is short and rated `cap` MVA.
            H = 2
            function triangle(; mode, solver, cap = 500.0, b12 = 0.0, masks = nothing,
                              batteries = BatteryConfig[], qpen = 100.0)
                z(v...) = collect(Float64, v)
                cheap = mkgen("Cheap", "Non-renewable", "Gas", z(200, 0, 0), fill(10.0, 3),
                              ones(H, 3); nb = 3, H = H)
                dear = mkgen("Dear", "Non-renewable", "Gas", z(0, 0, 200), fill(100.0, 3),
                             ones(H, 3); nb = 3, H = H)
                buses = [BusData(i, i, 220.0, 50.0, "AC", i == 1 ? "slack" : "PQ",
                                 i == 2 ? "load" : "mixed", 1.0) for i in 1:3]
                ln(id, i, j, c, b) = TransmissionLineData(id, i, j, c, 0.1, 0.01, b, 100.0,
                                                          220.0, 1, 50.0, "AC")
                lines = [ln("L12", 1, 2, cap, b12), ln("L23", 2, 3, 500.0, 0.0),
                         ln("L13", 1, 3, 500.0, 0.0)]
                conn = 500.0 .* (ones(3, 3) .- [i == j for i in 1:3, j in 1:3])
                net = NetworkConfig(3, 3, buses, [1, 2, 3], conn, conn, 100.0, 0.4, 220.0, 0.6,
                                    1, zeros(3), zeros(3), lines, TransformerData[],
                                    ACDCConverterData[], FrequencyConverterData[], 0.5)
                PowerSystemInput(
                    name = "tri", year = 2025, network = net, generators = [cheap, dear],
                    batteries = batteries, demand = repeat([0.0 90.0 0.0], H),
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    outage_masks = masks === nothing ? Dict{String, Any}() :
                                   Dict{String, Any}("line" => masks),
                    reserve_static_default_ratio = 0.0, acopf_q_slack_penalty = qpen,
                    power_flow_mode = mode, mode = "economic_dispatch",
                    solver_name = solver, gap = 1e-6, verbose = false)
            end
            solved(m) = string(ESFEX.termination_status(m)) in ("LOCALLY_SOLVED", "OPTIMAL")

            # A branch out of service is open. Rated 0 MVA but still closed,
            # its charging (20 MVAr) had no way to be 0: no solution.
            for (mode, solver) in (("acopf_soc", "clarabel"), ("acopf_qc", "clarabel"),
                                   ("acopf_polar", "ipopt"), ("acopf_rect", "ipopt"))
                input = triangle(; mode, solver, b12 = 0.4, masks = Dict("L12" => [0.0, 1.0]))
                m, v = create_power_system(input)
                optimize!(m)
                @test solved(m)
                @test sum(value, v.load_shed) ≈ 0.0 atol = 1e-3
                net = ESFEX.ACOPFNetwork(input.network, input)
                @test net.limit_pu[1, :] == [0.0, 5.0]
            end

            # A relaxation holds the cones of the limits its solution passes,
            # and no others; the result keeps every limit
            flow(m, l, t) = begin
                L = m.ext[:thermal_limits]
                br = L.net.branches[l]
                f = ESFEX._w_space_flows(br, value(L.w[br.from_bus, t]), value(L.w[br.to_bus, t]),
                                         value(L.wr[l, t]), value(L.wi[l, t]))
                100.0 * max(hypot(f[1], f[2]), hypot(f[3], f[4]))
            end
            loose, _ = create_power_system(triangle(mode = "acopf_soc", solver = "clarabel"))
            optimize!(loose)
            @test solved(loose) && isempty(loose.ext[:thermal_limits].active)
            @test ESFEX.JuMP.constraint_by_name(loose, "sline_from_1_1") === nothing
            @test flow(loose, 1, 1) > 45.0
            tight_input = triangle(mode = "acopf_soc", solver = "clarabel", cap = 30.0)
            tight, tv = create_power_system(tight_input)
            optimize!(tight)
            active = tight.ext[:thermal_limits].active
            @test solved(tight) && (1, 1) in active && (1, 2) in active && length(active) == 2
            @test flow(tight, 1, 1) ≈ 30.0 atol = 0.01
            @test objective_value(tight) > objective_value(loose)
            # ... the optimum of the model with every cone from the start
            all_in, _ = create_power_system(tight_input)
            L = all_in.ext[:thermal_limits]
            for l in 1:3, t in 1:H
                br = L.net.branches[l]
                f = ESFEX._w_space_flows(br, L.w[br.from_bus, t], L.w[br.to_bus, t],
                                         L.wr[l, t], L.wi[l, t])
                cap = L.net.limit_pu[l, t]
                ESFEX.JuMP.@constraint(all_in, [cap, f[1], f[2]] in ESFEX.SecondOrderCone())
                ESFEX.JuMP.@constraint(all_in, [cap, f[3], f[4]] in ESFEX.SecondOrderCone())
                push!(L.active, (l, t))
            end
            optimize!(all_in)
            @test objective_value(all_in) ≈ objective_value(tight) rtol = 1e-5
            # A copy (N-1 cost, unit commitment prices) keeps its own limits
            fresh, _ = create_power_system(tight_input)
            twin, _ = ESFEX._copy_with_optimizer(fresh, tight_input, "test")
            optimize!(twin)
            @test objective_value(twin) ≈ objective_value(tight) rtol = 1e-5
            @test isempty(fresh.ext[:thermal_limits].active)

            # Flows and losses of the AC modes come from the voltages, in the
            # DC convention: one flow per line from its lower bus to the
            # higher, half of the loss at each end; and they close the balance
            for (mode, solver) in (("acopf_soc", "clarabel"), ("acopf_qc", "clarabel"),
                                   ("acopf_polar", "ipopt"), ("acopf_rect", "ipopt"))
                input = triangle(; mode, solver, masks = Dict("L13" => [0.0, 1.0]))
                m, v = create_power_system(input)
                optimize!(m)
                r = extract_solution(m, v, input)
                f12, f23, f13 = r.power_flow_by_line
                @test f13[1] == 0.0 && f12[1] > 90.0         # L13 open
                @test f23[1] ≈ 0.0 atol = 0.1                # its losses
                @test f12[2] ≈ 60.0 atol = 2.0
                @test f13[2] ≈ 30.0 atol = 2.0
                @test f23[2] ≈ -30.0 atol = 2.0              # from bus 3 to bus 2
                @test r.power_flow[(1, 2)] == f12 && r.power_flow[(2, 3)] == f23
                @test r.total_losses ≈ sum(r.line_losses) && r.total_losses > 0.1
                for t in 1:H, (bus, out) in ((1, f12[t] + f13[t]), (2, f23[t] - f12[t]),
                                             (3, -f13[t] - f23[t]))
                    inj = sum(r.gen_output[:, bus, t]) - input.demand[t, bus]
                    @test inj - r.line_losses[bus, t] ≈ out atol = 0.01
                end
                # A relaxation holds no angles
                relaxed = mode in ("acopf_soc", "acopf_qc")
                @test (r.voltage_angle === nothing) == relaxed
                relaxed || @test r.voltage_angle[2, 2] < -0.03
            end

            # A network given only by the matrix of connections: every
            # formulation runs on the lines the DC one derives from it. The
            # AC ones had none, and left the load of bus 2 unserved.
            for (mode, solver) in (("dcopf", "highs"), ("acopf_soc", "clarabel"),
                                   ("acopf_polar", "ipopt"))
                full = triangle(; mode, solver)
                net = full.network
                conn = [0.0 200.0 0.0; 150.0 0.0 0.0; 0.0 0.0 0.0]
                km = [0.0 100.0 0.0; 100.0 0.0 0.0; 0.0 0.0 0.0]
                bare = NetworkConfig(3, 3, net.buses, [1, 2, 3], conn, km, 100.0, 0.4, 220.0,
                                     0.6, 1, zeros(3), zeros(3), TransmissionLineData[],
                                     TransformerData[], ACDCConverterData[],
                                     FrequencyConverterData[], 0.1)
                fields = fieldnames(PowerSystemInput)
                input = PowerSystemInput((f === :network ? bare : getfield(full, f) for f in fields)...)
                lines = ESFEX.network_lines(bare)
                x = 0.4 * 100 / (220.0^2 / 100.0)
                @test length(lines) == 1 && lines[1].capacity_mw == 200.0
                @test (lines[1].from_node, lines[1].to_node) == (1, 2)
                @test lines[1].reactance_pu ≈ x && lines[1].resistance_pu ≈ 0.1x
                dc = TransmissionDC(bare)
                @test dc.lines == [(1, 2)] && dc.line_reactances ≈ [x]
                @test dc.line_losses ≈ [0.1x] && dc.line_ids == [""]
                m, v = create_power_system(input)
                optimize!(m)
                @test solved(m)
                r = extract_solution(m, v, input)
                @test sum(r.load_shed) ≈ 0.0 atol = 1e-3
                @test r.power_flow_by_line[1][1] ≈ 90.0 atol = 1.0
                # The verification of a dispatch runs on them too
                mode == "dcopf" || continue
                ac = ESFEX.run_ac_power_flow(input, r, ESFEX.ACPowerFlowConfig(), 1)
                @test ac.converged && length(ac.p_flow_from) == 1
                @test ac.p_flow_from[1] ≈ 90.0 atol = 1.0
            end

            # What leaves bus 1 (L12, and L13 drawn to it) held to 60 MW: the
            # dear unit of bus 3 serves the other 30 of bus 2. The limit is on
            # the flow in the middle of the lines. Against its direction the
            # same group is open, and one line's limit is a group of one.
            grouped(full, groups) = PowerSystemInput((f === :network ?
                ESFEX.with_fields(full.network; interfaces = groups) :
                getfield(full, f) for f in fieldnames(PowerSystemInput))...)
            for (mode, solver) in (("dcopf", "highs"), ("acopf_soc", "clarabel"),
                                   ("acopf_qc", "clarabel"), ("acopf_polar", "ipopt"),
                                   ("acopf_rect", "ipopt"))
                full = triangle(; mode, solver)
                ids = [l.line_id for l in full.network.transmission_lines]
                l13 = full.network.transmission_lines[3]
                sense = l13.from_node == 1 ? 1 : -1
                function cheap(lines, limit, reverse)
                    m, v = create_power_system(grouped(full, [TransmissionInterface(
                        "out", lines, Tuple{Int, Int}[], limit, reverse)]))
                    optimize!(m)
                    @test solved(m)
                    r = extract_solution(m, v, full)
                    @test sum(r.load_shed) ≈ 0.0 atol = 1e-3
                    return sum(r.gen_output[1, :, 1]), r.power_flow_by_line
                end
                mw, flow = cheap([(1, 1), (3, sense)], 60.0, 0.0)
                @test flow[1][1] + flow[3][1] ≈ 60.0 atol = 0.05
                @test mw ≈ 60.0 atol = 0.5
                @test cheap([(1, -1), (3, -sense)], 0.0, 60.0)[1] ≈ mw atol = 0.05
                @test cheap([(1, -1), (3, -sense)], 0.0, 200.0)[1] ≈ 90.0 atol = 3.0
                @test cheap([(1, 1)], 40.0, 200.0)[2][1][1] ≈ 40.0 atol = 0.05
            end

            # A DC line beside AC lines: its converters set its flow. The 90 MW
            # of bus 2 come from bus 1, 30 over L12 at its rating and the rest
            # over bus 3; as an AC line it would take two thirds of them, more
            # than its rating, and the dear unit of bus 3 served the load.
            relined(full, lines) = PowerSystemInput((f === :network ?
                NetworkConfig((g === :transmission_lines ? lines : getfield(full.network, g)
                               for g in fieldnames(NetworkConfig))...) :
                getfield(full, f) for f in fieldnames(PowerSystemInput))...)
            dcline(id, i, j, c) = TransmissionLineData(id, i, j, c, 0.1, 0.01, 0.4, 100.0,
                                                       220.0, 1, 50.0, "DC")
            for (mode, solver) in (("dcopf", "highs"), ("acopf_soc", "clarabel"),
                                   ("acopf_qc", "clarabel"), ("acopf_polar", "ipopt"),
                                   ("acopf_rect", "ipopt"))
                full = triangle(; mode, solver, cap = 30.0)
                l23, l13 = full.network.transmission_lines[2:3]
                input = relined(full, [dcline("L12", 1, 2, 30.0), l23, l13])
                m, v = create_power_system(input)
                optimize!(m)
                @test solved(m)
                r = extract_solution(m, v, input)
                @test sum(r.load_shed) ≈ 0.0 atol = 1e-3
                @test sum(r.gen_output[2, :, :]) ≈ 0.0 atol = 0.05
                @test r.power_flow_by_line[1][1] ≈ 30.0 atol = 0.05
                @test r.power_flow_by_line[3][1] ≈ 60.0 atol = 2.0
                if mode != "dcopf"
                    # 0.01 pu × (0.3 pu)² × 100 MVA, half at each end
                    _, _, loss = ESFEX.extract_acopf_flows(v.acopf_vars)
                    @test loss[1][1] ≈ 0.09 atol = 1e-3
                    @test sum(r.gen_output[:, :, 1]) ≈ 90.0 + sum(l[1] for l in loss) atol = 1e-2
                    continue
                end
                net = ESFEX.build_ybus(input.network.transmission_lines, TransformerData[], 3)
                @test net[1, 2] == 0 && net[1, 1] == -net[1, 3]
                ac = ESFEX.run_ac_power_flow(input, r, ESFEX.ACPowerFlowConfig(), 1)
                @test ac.converged
                @test ac.p_flow_from[1] ≈ 30.0 atol = 0.1
                @test ac.p_flow_to[1] ≈ -30.0 atol = 0.1
                @test ac.p_flow_from[3] ≈ 60.0 atol = 2.0
                # Out of the voltage law, and of the PTDF: its outage leaves
                # its flow to the AC lines between its ends
                @test !any(any(ℓ == 1 for (ℓ, _) in c) for c in ESFEX.kvl_cycle_basis(
                    3, [(1, 2), (2, 3), (1, 3)], v.angle_network.patterns[1]))
                lodf = ESFEX.outage_factors(v.angle_network, v.angle_network.patterns[1], 3)
                @test lodf[3, 1] ≈ 1.0 && lodf[2, 1] ≈ -1.0
                @test lodf[1, 2] ≈ 0.0 atol = 1e-9
            end
            # A line without capacity (none given, a candidate not built yet)
            # carries nothing and ties no voltages in any formulation. The AC
            # ones took a capacity of 0 as no limit: an unbuilt line served
            # the load that the DC flow left unserved.
            for (mode, solver) in (("dcopf", "highs"), ("acopf_soc", "clarabel"),
                                   ("acopf_qc", "clarabel"), ("acopf_polar", "ipopt"),
                                   ("acopf_rect", "ipopt")), cap in (0.0, 0.05)
                full = triangle(; mode, solver, cap, b12 = 0.4)
                l12, l23, l13 = full.network.transmission_lines
                for (lines, shed, flows) in (
                        ([l12], 90.0, [0.0]),                       # bus 2 alone
                        ([dcline("L12", 1, 2, cap)], 90.0, [0.0]),  # a DC one
                        ([l12, l23, l13], 0.0, [0.0, -90.0, 90.0]))
                    input = relined(full, lines)
                    m, v = create_power_system(input)
                    optimize!(m)
                    @test solved(m)
                    r = extract_solution(m, v, input)
                    @test sum(r.load_shed) ≈ shed * H atol = 1e-2
                    @test r.power_flow_by_line[1] == zeros(H)
                    @test all(iszero, r.power_flow[(1, 2)])
                    # 90 MW, and the losses of two lines (0.8 MW each)
                    @test [f[1] for f in r.power_flow_by_line] ≈ flows atol = 3.0
                end
            end
            # A transformer too (the schema asks for more than 0 MVA)
            let full = triangle(mode = "acopf_soc", solver = "clarabel")
                tr = TransformerData("T12", 1, 2, 220.0, 220.0, 0.0, 0.1, 0.01, 0.1, 1.0, 0.0)
                net = NetworkConfig((g === :transformers ? [tr] : g === :transmission_lines ?
                                     full.network.transmission_lines[2:3] : getfield(full.network, g)
                                     for g in fieldnames(NetworkConfig))...)
                ac = ESFEX.ACOPFNetwork(net, full)
                @test ac.ends == [(2, 3), (1, 3), (1, 2)] && ac.listed == [1, 2] && ac.ybus[1, 2] == 0
            end

            # Two AC networks joined by a DC line alone: each has its angle
            # reference, the line its scheduled outage, and no AC line takes
            # its flow when it trips
            for (mode, solver) in (("dcopf", "highs"), ("acopf_soc", "clarabel"),
                                   ("acopf_polar", "ipopt"), ("acopf_rect", "ipopt"))
                full = triangle(; mode, solver, masks = Dict("L12" => [1.0, 0.0]))
                input = relined(full, [dcline("L12", 1, 2, 500.0),
                                       full.network.transmission_lines[2]])
                m, v = create_power_system(input)
                optimize!(m)
                @test solved(m)
                r = extract_solution(m, v, input)
                @test sum(r.load_shed) ≈ 0.0 atol = 1e-3
                @test r.power_flow_by_line[1][1] ≈ 90.0 atol = 1.0
                @test r.power_flow_by_line[1][2] ≈ 0.0 atol = 1e-3
                @test r.power_flow_by_line[2][2] ≈ -90.0 atol = 1.0
                net = v.angle_network
                net === nothing || @test all(
                    ESFEX.outage_factors(net, p, 3)[2, 1] == 0.0 for p in net.patterns)
            end

            # Prices when the solver has no duals for cones (Gurobi): those of
            # the LP with each cone's tangent plane are the conic duals
            for (mode, cap) in (("acopf_soc", 500.0), ("acopf_soc", 30.0), ("acopf_qc", 30.0))
                input = triangle(; mode, solver = "clarabel", cap)
                m, v = create_power_system(input)
                optimize!(m)
                conic = ESFEX.balance_prices(ESFEX.dual, v, input)
                lp, refs = ESFEX.tangent_lp(m, input)
                @test objective_value(lp) ≈ objective_value(m) rtol = 1e-4
                @test all(!(S <: ESFEX.MOI.AbstractVectorSet)
                          for (_, S) in ESFEX.JuMP.list_of_constraint_types(lp))
                plane = ESFEX.balance_prices(c -> ESFEX.dual(refs[c]), v, input)
                @test plane ≈ conic rtol = 1e-3
                # The load pays the cheap unit's cost and the losses to reach it
                @test conic[1, 1] ≈ 10.0 atol = 0.01
                @test 10.1 < conic[2, 1] < 11.0
                @test extract_solution(m, v, input).energy_prices ≈ conic
            end
            # ... and nothing gives them in a model with integers: no price,
            # which is not a price of 0
            m, v = create_power_system(triangle(mode = "dcopf", solver = "highs"))
            ESFEX.set_binary(ESFEX.JuMP.@variable(m))
            optimize!(m)
            r = extract_solution(m, v, triangle(mode = "dcopf", solver = "highs"))
            @test all(isnan, r.energy_prices)
            @test r.total_generation ≈ 180.0 + r.total_losses atol = 0.01

            # The exact formulations start from the DC dispatch of the model:
            # the cheap unit carries the 90 MW, with the DC angles
            for (mode, dc_angle) in (("acopf_polar", v -> ESFEX.JuMP.start_value(v.acopf_vars.va[2, 1])),
                                     ("acopf_rect", v -> atan(ESFEX.JuMP.start_value(v.acopf_vars.vi_rect[2, 1]),
                                                              ESFEX.JuMP.start_value(v.acopf_vars.vr[2, 1]))))
                m, v = create_power_system(triangle(; mode, solver = "ipopt"))
                optimize!(m)
                @test solved(m)
                @test ESFEX.JuMP.start_value(v.gen_output[1, 1, 1]) ≈ 90.0 atol = 1e-4
                @test ESFEX.JuMP.start_value(v.gen_output[2, 3, 1]) ≈ 0.0 atol = 1e-4
                @test dc_angle(v) ≈ -0.06 atol = 1e-6          # 60 MW over x = 0.1 p.u.
                # The relaxation is a lower bound of the exact optimum
                @test objective_value(loose) <= objective_value(m) * (1 + 1e-5)
            end
            # A DC dispatch that does not solve leaves the flat start
            m, v = create_power_system(triangle(mode = "acopf_polar", solver = "ipopt"))
            ESFEX.JuMP.@constraint(m, v.gen_output[1, 1, 1] + v.gen_output[2, 3, 1] >= 1000.0)
            @test (@test_logs (:warn, r"DC dispatch to start from did not solve") match_mode = :any ESFEX.start_from_dc!(
                m, m.ext[:acopf_start])) == false

            # Rows with one variable become bounds
            bm = ESFEX.JuMP.Model()
            ESFEX.JuMP.@variable(bm, 0 <= x[1:5] <= 10)
            ESFEX.JuMP.@constraint(bm, 2x[1] <= 6)
            ESFEX.JuMP.@constraint(bm, -x[2] <= -4)
            ESFEX.JuMP.@constraint(bm, x[3] == 7)
            ESFEX.JuMP.@constraint(bm, x[4] <= 0)
            clash = ESFEX.JuMP.@constraint(bm, x[5] >= 11)
            kept = ESFEX.JuMP.@constraint(bm, x[1] >= 1, base_name = "kcl_p_1_1")
            both = ESFEX.JuMP.@constraint(bm, x[1] + x[2] <= 9)
            @test ESFEX.single_rows_to_bounds!(bm) == 4
            @test ESFEX.JuMP.upper_bound(x[1]) == 3.0 && ESFEX.JuMP.lower_bound(x[2]) == 4.0
            @test ESFEX.JuMP.fix_value(x[3]) == 7.0 && ESFEX.JuMP.fix_value(x[4]) == 0.0
            @test all(c -> ESFEX.JuMP.is_valid(bm, c), (clash, kept, both))
        end

        @testset "SDP relaxation, clique by clique" begin
            cliques(n, pairs) = sort(ESFEX.chordal_cliques(n, pairs))
            # A tree: its branches. A bus without any has no clique
            @test cliques(5, [(1, 2), (2, 3), (4, 2)]) == [[1, 2], [2, 3], [2, 4]]
            # A square takes one diagonal, a hexagon three
            @test length.(cliques(4, [(1, 2), (2, 3), (3, 4), (1, 4)])) == [3, 3]
            @test length.(cliques(6, [(i, mod1(i + 1, 6)) for i in 1:6])) == fill(3, 4)
            # A complete graph is one clique, its subsets none
            @test cliques(4, [(i, j) for i in 1:4 for j in i+1:4]) == [[1, 2, 3, 4]]
            # Every pair is in a clique
            pairs = [(1, 2), (2, 3), (3, 4), (4, 5), (5, 6), (1, 6), (2, 5), (3, 7), (7, 8), (4, 8)]
            found = cliques(8, pairs)
            @test all(p -> any(c -> p ⊆ c, found), pairs)
            @test maximum(length, found) == 3

            # Eight buses: two loops with a shared side and a branch out of
            # each; two lines in parallel between 1 and 2, a third drawn from
            # 2 to 1, a DC line 6-8, a transformer 3-7, and bus 9 with nothing
            # but its load and unit. Line 2-3 is out in step 2.
            H = 2
            function meshed(mode; solver = "clarabel", radial = false)
                nb = 9
                gen(name, at, cost) = mkgen(name, "Non-renewable", "Gas",
                    [i in at ? 300.0 : 0.0 for i in 1:nb], fill(cost, nb), ones(H, nb); nb, H)
                gens = [gen("Cheap", (1, 9), 10.0), gen("Mid", (4,), 40.0), gen("Dear", (6,), 90.0)]
                buses = [BusData(i, i, 220.0, 50.0, "AC", i == 1 ? "slack" : "PQ", "mixed", 1.0)
                         for i in 1:nb]
                ln(id, i, j, x, cap, cur = "AC") = TransmissionLineData(
                    id, i, j, cap, x, 0.3x, 0.03, 100.0, 220.0, 1, 50.0, cur)
                lines = [ln("L12", 1, 2, 0.10, 60.0), ln("L23", 2, 3, 0.15, 60.0),
                         ln("L34", 3, 4, 0.12, 60.0), ln("L45", 4, 5, 0.20, 50.0),
                         ln("L25", 2, 5, 0.08, 40.0), ln("L16", 1, 6, 0.30, 50.0),
                         ln("L56", 5, 6, 0.25, 50.0), ln("L78", 7, 8, 0.10, 60.0),
                         ln("L12b", 1, 2, 0.10, 60.0), ln("L21", 2, 1, 0.20, 60.0),
                         ln("DC", 6, 8, 0.10, 10.0, "DC")]
                radial && filter!(b -> !(b.line_id in ("L25", "L56", "L12b", "L21")), lines)
                trafo = TransformerData("T37", 3, 7, 220.0, 220.0, 80.0, 0.08, 0.01, 0.08, 1.02, 0.0)
                grid = NetworkConfig(nb, nb, buses, collect(1:nb), zeros(nb, nb), zeros(nb, nb),
                                    100.0, 0.4, 220.0, 0.6, 1, zeros(nb), zeros(nb), lines, [trafo],
                                    ACDCConverterData[], FrequencyConverterData[], 0.5)
                PowerSystemInput(
                    name = "mesh", year = 2025, network = grid, generators = gens,
                    batteries = BatteryConfig[],
                    demand = [0.0 20.0 30.0 10.0 45.0 5.0 15.0 20.0 12.0;
                              0.0 15.0 25.0 10.0 40.0 5.0 10.0 15.0 9.0],
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    outage_masks = Dict{String, Any}("line" => Dict("L23" => [1.0, 0.0])),
                    reserve_static_default_ratio = 0.0, power_flow_mode = mode,
                    mode = "economic_dispatch", solver_name = solver, gap = 1e-8, verbose = false)
            end
            function solve(input)
                local m, v
                m, v = create_power_system(input)
                optimize!(m)
                # Clarabel gives a semidefinite optimum to 5e-5 at worst
                @test string(termination_status(m)) in ("OPTIMAL", "ALMOST_OPTIMAL", "LOCALLY_SOLVED")
                m, v, objective_value(m)
            end
            input = meshed("acopf_sdp")
            m, v, sdp = solve(input)
            av = v.acopf_vars
            net = av.net

            # The optimum of the whole matrix: with W ⪰ 0 over all the buses
            # and steps added, nothing changes
            whole, wv = create_power_system(input)
            wav, wrc = wv.acopf_vars, ESFEX._pair_branches(net)
            for t in 1:H
                Re = Matrix{AffExpr}(undef, 9, 9)
                Im = Matrix{AffExpr}(undef, 9, 9)
                for i in 1:9, j in i:9
                    wr, wi = if i == j
                        1.0 * wav.w[i, t], AffExpr(0.0)
                    elseif haskey(wrc, (i, j))
                        l = wrc[(i, j)]
                        1.0 * wav.wr[l, t], (net.branches[l].from_bus == i ? 1.0 : -1.0) * wav.wi[l, t]
                    else
                        found = ESFEX.JuMP.variable_by_name(whole, "wr_fill[$i,$j,$t]")
                        found === nothing ?
                            (1.0 * ESFEX.JuMP.@variable(whole), 1.0 * ESFEX.JuMP.@variable(whole)) :
                            (1.0 * found, 1.0 * ESFEX.JuMP.variable_by_name(whole, "wi_fill[$i,$j,$t]"))
                    end
                    Re[i, j] = Re[j, i] = wr
                    Im[i, j], Im[j, i] = wi, -wi
                end
                ESFEX.JuMP.@constraint(whole, ESFEX.Symmetric([Re -Im; Im Re]) in ESFEX.PSDCone())
            end
            optimize!(whole)
            @test objective_value(whole) ≈ sdp rtol = 1e-5
            # Its largest matrix has 3 buses of the 9, and lines in parallel
            # have one voltage product
            sides = [constraint_object(c).set.side_dimension
                     for (F, S) in list_of_constraint_types(m)
                     if S <: ESFEX.MOI.PositiveSemidefiniteConeTriangle
                     for c in all_constraints(m, F, S)]
            @test !isempty(sides) && maximum(sides) == 6
            at(id) = findfirst(b -> b.id == id, net.branches)
            @test av.wr[at("L12"), 1] === av.wr[at("L12b"), 1] === av.wr[at("L21"), 1]
            @test value(av.wi[at("L21"), 1]) ≈ -value(av.wi[at("L12"), 1]) atol = 1e-7

            # Between the SOC relaxation and the exact optimum
            _, _, soc = solve(meshed("acopf_soc"))
            exact_input = meshed("acopf_polar"; solver = "ipopt")
            em, ev, exact = solve(exact_input)
            @test soc < 0.8 * sdp
            @test sdp <= exact * (1 + 1e-5)

            # On a radial network every clique is a branch: no semidefinite
            # cone, and the optimum of the SOC relaxation
            tree, _, tree_sdp = solve(meshed("acopf_sdp"; radial = true))
            _, _, tree_soc = solve(meshed("acopf_soc"; radial = true))
            @test tree_sdp ≈ tree_soc rtol = 1e-5
            @test !any(S <: ESFEX.MOI.PositiveSemidefiniteConeTriangle
                       for (F, S) in list_of_constraint_types(tree))

            # The results it gives: the balance closes, the limits hold, and
            # the prices are the exact ones, as the relaxation is tight here
            r = extract_solution(m, v, input)
            @test sum(r.load_shed) ≈ 0.0 atol = 1e-2
            @test r.voltage_angle === nothing
            @test r.total_generation ≈ r.total_demand + r.total_losses atol = 0.05
            @test r.energy_prices[9, 1] ≈ 10.0 atol = 0.01
            @test r.energy_prices ≈ extract_solution(em, ev, exact_input).energy_prices rtol = 1e-3
            for (l, br) in enumerate(net.branches), t in 1:H
                f = ESFEX._w_space_flows(br, value(av.w[br.from_bus, t]), value(av.w[br.to_bus, t]),
                                         value(av.wr[l, t]), value(av.wi[l, t]))
                net.limit_pu[l, t] > 0 || continue
                @test max(hypot(f[1], f[2]), hypot(f[3], f[4])) <= net.limit_pu[l, t] + 1e-5
            end
        end

        @testset "The units Clarabel solves in" begin
            # Columns in thousands, the objective over its largest
            # coefficient, rows with one variable as bounds, variables with
            # one value as constants: the same values and duals as without
            unit(n) = startswith(n, "f") ? 1e3 : 1.0
            plain = () -> Clarabel.Optimizer()
            layer = () -> ESFEX.ScaledConic(Clarabel.Optimizer(), unit)
            function solved(make, k, sense)
                m = ESFEX.Model(ESFEX.optimizer_with_attributes(make, "verbose" => false))
                ESFEX.JuMP.@variables(m, begin
                    0 <= x[1:4] <= 10
                    f[1:2] >= 0
                    p == 2.5
                    t
                end)
                c = [ESFEX.JuMP.@constraint(m, x[1] + x[2] + k * f[1] - p == 4),
                     ESFEX.JuMP.@constraint(m, f[1] + f[2] <= 5 + k),
                     ESFEX.JuMP.@constraint(m, 2x[3] >= 3), ESFEX.JuMP.@constraint(m, -x[2] >= -1.5),
                     ESFEX.JuMP.@constraint(m, 3x[4] == 6), ESFEX.JuMP.@constraint(m, x[4] <= 9),
                     ESFEX.JuMP.@constraint(m, x[4] + p >= 1), ESFEX.JuMP.@constraint(m, f[2] >= 0.2)]
                cone = ESFEX.JuMP.@constraint(m, [t, x[1], x[2], x[3]] in ESFEX.SecondOrderCone())
                cost = (10 + k) * x[1] + 3x[2] + 7x[3] - 5x[4] + 20f[1] + 2f[2] + 4p + t + 3
                sense > 0 ? ESFEX.JuMP.@objective(m, Min, cost) : ESFEX.JuMP.@objective(m, Max, -cost)
                optimize!(m)
                @test string(termination_status(m)) == "OPTIMAL"
                return [objective_value(m); value.(all_variables(m)); value.(c); value(cone);
                        ESFEX.dual.(c); ESFEX.dual(cone)]
            end
            for k in (0.1, 0.5, 0.9), sense in (1, -1)
                @test solved(layer, k, sense) ≈ solved(plain, k, sense) atol = 1e-3
            end
            m = ESFEX.Model(layer)
            ESFEX.set_silent(m)
            ESFEX.JuMP.@variable(m, x >= 1)
            ESFEX.JuMP.@constraint(m, x <= 0)
            ESFEX.JuMP.@objective(m, Min, x)
            optimize!(m)
            @test string(termination_status(m)) == "INFEASIBLE"
            # create_optimizer puts it around Clarabel, and only there
            @test ESFEX.MOI.instantiate(ESFEX.create_optimizer(solver_name = "clarabel")) isa
                  ESFEX.ScaledConic
        end

        @testset "Kirchhoff's voltage law on cycles" begin
            # The DC flow used to tie every branch's flow to the voltage
            # angles of its two buses (pf = B (θ_i - θ_j), B up to 1e5 MW/rad
            # beside a 1): rows that made HiGHS's interior point stall or not
            # according to the scale of the costs. It is written on cycles,
            # as PyPSA's, and the angles are computed from the flows.
            lines = [(1, 2), (2, 3), (1, 3), (3, 4), (1, 2)]
            cyc = ESFEX.kvl_cycle_basis(4, lines, trues(5))
            @test length(cyc) == 5 - 4 + 1             # branches - buses + islands
            # Any potential drops to zero around a cycle
            θ0 = [0.3, -0.2, 0.7, 1.1]
            drop(ℓ) = θ0[lines[ℓ][1]] - θ0[lines[ℓ][2]]
            @test all(abs(sum(s * drop(ℓ) for (ℓ, s) in c)) < 1e-12 for c in cyc)
            C = zeros(5, length(cyc))
            for (k, c) in enumerate(cyc), (ℓ, s) in c
                C[ℓ, k] = s
            end
            @test ESFEX.rank(C) == length(cyc)         # independent
            # Two branches between the same buses are a cycle of the two
            @test any(c -> sort(first.(c)) == [1, 5], cyc)
            # A branch out of service is in no cycle (the triangle is open)
            open3 = ESFEX.kvl_cycle_basis(4, lines, Bool[1, 1, 0, 1, 1])
            @test length(open3) == 1 && all(ℓ != 3 for c in open3 for (ℓ, _) in c)
            @test isempty(ESFEX.kvl_cycle_basis(4, [(1, 2), (3, 4)], trues(2)))

            # Angles from flows: 0 at the slack bus in its island and at the
            # lowest bus of any other
            net = ESFEX.DCAngleNetwork([(1, 2), (3, 4)], [1000.0, 500.0], 2, [trues(2)], [1])
            @test ESFEX.dc_voltage_angles(net, [[10.0], [5.0]], 4)[:, 1] ≈ [0.01, 0.0, 0.0, -0.01]

            # Four buses: a triangle 1-2-3 with two branches between 1 and 2,
            # and bus 4 behind bus 3. Cheap unit at bus 1, dear unit at bus 3,
            # 90 MW of load at bus 3 and 20 MW at bus 4. Reactances 0.1 p.u.
            # (0.2 for L34 and L12b), S_base 100 MVA.
            H = 3
            gen = mkgen("Gas", "Non-renewable", "Gas", [300.0, 0.0, 300.0, 0.0],
                        [10.0, 0.0, 100.0, 0.0], ones(H, 4); nb = 4, H = H)
            buses = [BusData(i, i, 220.0, 50.0, "AC", i == 1 ? "slack" : "PQ", "mixed", 1.0)
                     for i in 1:4]
            spec = [("L12", 1, 2, 100.0, 0.1), ("L23", 2, 3, 100.0, 0.1),
                    ("L13", 1, 3, 40.0, 0.1), ("L34", 3, 4, 100.0, 0.2),
                    ("L12b", 1, 2, 100.0, 0.2)]
            tl = [TransmissionLineData(id, i, j, cap, x, 0.0, 0.0, 100.0, 220.0, 1, 50.0, "AC")
                  for (id, i, j, cap, x) in spec]
            conn = zeros(4, 4)
            for (_, i, j, cap, _) in spec
                conn[i, j] = conn[j, i] = cap
            end
            net4 = NetworkConfig(4, 4, buses, collect(1:4), conn, conn, 100.0, 0.4, 220.0, 0.6,
                                 1, zeros(4), zeros(4), tl, TransformerData[],
                                 ACDCConverterData[], FrequencyConverterData[], 0.1)
            # L13 is out of service in step 2, L34 in step 3
            input = PowerSystemInput(
                name = "mesh", year = 2025, network = net4, generators = [gen],
                batteries = BatteryConfig[], demand = repeat([0.0 0.0 90.0 20.0], H),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                outage_masks = Dict{String, Any}("line" => Dict("L13" => [1.0, 0.0, 1.0],
                                                                "L34" => [1.0, 1.0, 0.0])),
                loss_model = "none", mode = "economic_dispatch", verbose = false)
            model, vars = create_power_system(input)
            @test !any(v -> occursin("angle", name(v)), all_variables(model))
            kvl = [c for c in all_constraints(model, AffExpr, ESFEX.MOI.EqualTo{Float64})
                   if startswith(name(c), "kvl_")]
            @test length(kvl) == 2 + 1 + 2      # cycles of each step's branches in service
            ESFEX.set_silent(model)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            res = extract_solution(model, vars, input)
            f = res.power_flow_by_line
            flows(t) = [f[ℓ][t] for ℓ in 1:5]
            # Step 1: L13 (40 MW) takes 62.5 % of what bus 1 sends, so bus 1
            # sends 64 MW; the 24 MW through bus 2 split 2:1 on its two branches
            @test flows(1) ≈ [16.0, 24.0, 40.0, 20.0, 8.0] atol = 1e-6
            # Step 2: L13 is open, and the path through bus 2 is free to carry
            # the 100 MW of L23 (its angle row at zero flow, θ1 = θ3, left
            # nothing on that path)
            @test flows(2) ≈ [200 / 3, 100.0, 0.0, 20.0, 100 / 3] atol = 1e-6
            # Step 3: L34 is open, bus 4 is an island and sheds its 20 MW
            @test flows(3) ≈ [16.0, 24.0, 40.0, 0.0, 8.0] atol = 1e-6
            @test res.load_shed[:, 3] ≈ [0.0, 0.0, 0.0, 20.0] atol = 1e-6
            @test sum(res.load_shed[:, 1:2]) ≈ 0.0 atol = 1e-6
            # The angles: 0 at the slack bus, and every branch in service
            # carries B (θ_i - θ_j)
            θ = res.voltage_angle
            @test θ[:, 1] ≈ [0.0, -0.016, -0.04, -0.08] atol = 1e-9
            @test θ[:, 2] ≈ [0.0, -1 / 15, -1 / 6, -1 / 6 - 0.04] atol = 1e-9
            @test θ[:, 3] ≈ [0.0, -0.016, -0.04, 0.0] atol = 1e-9
            out = Dict(2 => 3, 3 => 4)          # step => the branch out of service
            for t in 1:H, (ℓ, (id, i, j, _, x)) in enumerate(spec)
                get(out, t, 0) == ℓ && continue
                @test f[ℓ][t] ≈ 100.0 / x * (θ[i, t] - θ[j, t]) atol = 1e-6
            end

            # Two 60 MW circuits between the unit and 50 MW of load, one out
            # of service in step 1: the other carries the load (it carried
            # nothing, and the 50 MW were shed)
            gen2 = mkgen("Gas", "Non-renewable", "Gas", [200.0, 0.0], [10.0, 10.0],
                         ones(2, 2); nb = 2, H = 2)
            pair = [TransmissionLineData(id, 1, 2, 60.0, 0.1, 0.0, 0.0, 100.0, 220.0, 1, 50.0, "AC")
                    for id in ("La", "Lb")]
            net2 = NetworkConfig(2, 2, buses[1:2], [1, 2], [0.0 120.0; 120.0 0.0],
                                 [0.0 100.0; 100.0 0.0], 100.0, 0.4, 220.0, 0.6, 1,
                                 [0.0, 0.0], [0.0, 0.0], pair, TransformerData[],
                                 ACDCConverterData[], FrequencyConverterData[], 0.1)
            input = PowerSystemInput(
                name = "pair", year = 2025, network = net2, generators = [gen2],
                batteries = BatteryConfig[], demand = [0.0 50.0; 0.0 50.0],
                temporal = TemporalConfig(2, 1, 2, 0, 2, 2, 1, 1, 1),
                outage_masks = Dict{String, Any}("line" => Dict("La" => [0.0, 1.0])),
                loss_model = "none", mode = "economic_dispatch", verbose = false)
            model, vars = create_power_system(input)
            ESFEX.set_silent(model)
            optimize!(model)
            res = extract_solution(model, vars, input)
            @test sum(res.load_shed) ≈ 0.0 atol = 1e-6
            @test res.power_flow_by_line[2] ≈ [50.0, 25.0] atol = 1e-6
            @test res.power_flow_by_line[1] ≈ [0.0, 25.0] atol = 1e-6
        end

        @testset "transmission N-1 sees every parallel line" begin
            # Two identical 60 MW circuits carry 100 MW. N-1 limits used to read
            # only the first circuit of a bus pair (against the pair's total
            # capacity), and SCOPF was hard, forcing load shedding.
            H = 2
            gen = mkgen("Gas", "Non-renewable", "Gas", [200.0, 0.0], [1.0e-5, 1.0e-5],
                        ones(H, 2); nb = 2, H = H)
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "load", 1.0)]
            lines = [TransmissionLineData(id, 1, 2, 60.0, 0.1, 0.0, 0.0, 100.0, 220.0, 1, 50.0, "AC")
                     for id in ("L1", "L2")]
            net2 = NetworkConfig(2, 2, buses, [1, 2], [0.0 120.0; 120.0 0.0],
                                 [0.0 100.0; 100.0 0.0], 100.0, 0.4, 220.0, 0.6, 1,
                                 [0.0, 0.0], [0.0, 0.0], lines, TransformerData[],
                                 ACDCConverterData[], FrequencyConverterData[], 0.1)
            function line_n1(scopf)
                input = PowerSystemInput(
                    name = "n1l", year = 2025, network = net2, generators = [gen],
                    batteries = BatteryConfig[], demand = fill(0.0, H, 2) .+ [0.0 100.0],
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    reserve_static_default_ratio = 0.0, loss_of_reserve_static = 1.0,
                    loss_of_load_penalty = 100.0, loss_model = "none",
                    n1_security_enabled = true, n1_transmission_enabled = true,
                    n1_generation_enabled = false, n1_scopf_enabled = scopf,
                    n1_transmission_reserve_factor = 0.7,
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                res = extract_solution(model, vars, input)
                return res.load_shed_total, res.cost_breakdown.n1_security_shortfall_cost
            end
            # Preventive: each circuit at most 0.7 × 60 = 42 MW, 8 MW over each
            shed, cost = line_n1(false)
            @test shed ≈ 0.0 atol = 1e-6
            @test cost ≈ 16.0 * H atol = 1e-6
            # SCOPF: losing one circuit puts all 100 MW on the other, 40 MW over
            # its 60 MW, for either outage; priced, not shed.
            shed, cost = line_n1(true)
            @test shed ≈ 0.0 atol = 1e-6
            @test cost ≈ 80.0 * H atol = 1e-6
        end

        @testset "SCOPF adds only the contingency limits in use" begin
            # Every line-outage limit was a row of the model: 2 L (L - 1) per
            # step, 3.4 million in a window of one case. The solve now adds those
            # its solution passes; it must be the model with all of them.
            H = 3
            nb = 4
            function mkunit(name, rated, cost)
                z = zeros(nb)
                GeneratorConfig(
                    name, "Non-renewable", "Gas", rated, fill(0.3, nb),
                    fill(0.5, nb), fill(0.4, nb), ones(nb), ones(nb), z, z, fill(20.0, nb),
                    fill(cost, nb), z, z, z, z, ones(H, nb), true,
                    fill(30.0, nb), z, z, z, 50.0, "AC",
                    z, z, z, z, zeros(H, nb), z, z, z, z, false, z, z, ones(nb),
                )
            end
            gens = [mkunit("Cheap", [300.0, 0.0, 0.0, 0.0], 10.0),
                    mkunit("Mid", [0.0, 150.0, 0.0, 0.0], 30.0),
                    mkunit("Dear", [0.0, 0.0, 0.0, 90.0], 80.0)]
            buses = [BusData(b, b, 220.0, 50.0, "AC", b == 1 ? "slack" : "PQ", "mixed", 1.0)
                     for b in 1:nb]
            # (from, to, MW, x): one stored high → low, to test the sign
            ends = [(1, 2, 100.0, 0.1), (1, 3, 110.0, 0.08), (4, 2, 70.0, 0.12),
                    (3, 4, 75.0, 0.1), (2, 3, 60.0, 0.15)]
            lines = [TransmissionLineData("L$l", i, j, cap, x, 0.02, 0.0, 100.0, 220.0, 1, 50.0, "AC")
                     for (l, (i, j, cap, x)) in enumerate(ends)]
            C = zeros(nb, nb)
            for (i, j, cap, _) in ends
                C[i, j] = C[j, i] = cap
            end
            net = NetworkConfig(nb, nb, buses, collect(1:nb), C, fill(100.0, nb, nb),
                                100.0, 0.4, 220.0, 0.6, 1, zeros(nb), zeros(nb), lines,
                                TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
            demand = [0.0 0.0 60.0 40.0; 10.0 20.0 90.0 80.0; 0.0 30.0 130.0 95.0]
            function scopf(; mode, losses, every, corrective = false)
                input = PowerSystemInput(
                    name = "scopf", year = 2025, network = net, generators = gens,
                    batteries = BatteryConfig[], demand = demand,
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    reserve_static_default_ratio = 0.0, loss_of_reserve_static = 500.0,
                    loss_of_load_penalty = 5000.0, loss_model = losses,
                    n1_security_enabled = true, n1_transmission_enabled = true,
                    n1_generation_enabled = true, n1_scopf_enabled = true,
                    n1_corrective_enabled = corrective, gap = 1e-9,
                    mode = mode, solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                limits = model.ext[:contingency_limits]
                @test isempty(limits.rows) && isempty(limits.over)
                all_of_them = [(l, k, t, dir) for l in 1:5, k in 1:5, t in 1:H, dir in (1, -1)
                               if limits.lodf[1][l, k] != 0]
                every && ESFEX.add_contingency_limits!(model, limits, vec(all_of_them))
                optimize_dispatch!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                n = length(limits.rows)
                every && @test n == length(all_of_them) == 5 * 4 * H * 2
                @test isempty(ESFEX.violated_contingencies(limits))
                compute_n1_security_cost!(model, input)
                @test length(limits.rows) == n      # the re-solve leaves the model alone
                res = extract_solution(model, vars, input)
                prices = recover_uc_duals_via_copy(model, vars, input)
                return (; model, res, n, prices = prices === nothing ? res.energy_prices : prices)
            end
            for mode in ("economic_dispatch", "unit_commitment"), losses in ("none", "quadratic")
                all_rows = scopf(; mode, losses, every = true)
                some = scopf(; mode, losses, every = false)
                @test 0 < some.n < all_rows.n / 3
                @test some.res.objective ≈ all_rows.res.objective rtol = 1e-7
                cost(r) = r.res.cost_breakdown.n1_security_shortfall_cost
                @test cost(all_rows) > 1.0
                @test cost(some) ≈ cost(all_rows) rtol = 1e-6
                @test some.res.n1_security_cost ≈ all_rows.res.n1_security_cost rtol = 1e-6
                @test some.prices ≈ all_rows.prices rtol = 1e-6
                @test some.res.n1_binding_contingencies == all_rows.res.n1_binding_contingencies
                duals, expected = some.res.n1_trans_reserve_duals, all_rows.res.n1_trans_reserve_duals
                if mode == "economic_dispatch"
                    @test !isempty(expected) && keys(duals) == keys(expected)
                    @test all(duals[r] ≈ expected[r] for r in keys(expected))
                    # An overload costs its price, shared by the outages behind it
                    @test sum(abs, sum(values(duals))) > 100.0
                    @test all(all(<=(1e-9), d) for ((_, _, dir), d) in duals if dir == 1)
                    @test all(all(>=(-1e-9), d) for ((_, _, dir), d) in duals if dir == -1)
                else
                    @test duals === expected === nothing    # a MIP has none
                end
                # Limits stay for the next solve, which needs no round
                optimize_dispatch!(some.model)
                @test length(some.model.ext[:contingency_limits].rows) == some.n
                @test objective_value(some.model) ≈ some.res.objective rtol = 1e-9
            end

            # Every dispatch the adapter accepts has its outages checked, also
            # HiGHS's OPTIMAL with an unscaled residual (INFEASIBLE_POINT)
            MOI = ESFEX.MOI
            @test ESFEX.has_dispatch(MOI.OPTIMAL, MOI.INFEASIBLE_POINT)
            @test ESFEX.has_dispatch(MOI.TIME_LIMIT, MOI.FEASIBLE_POINT)
            @test !ESFEX.has_dispatch(MOI.TIME_LIMIT, MOI.INFEASIBLE_POINT)
            @test !ESFEX.has_dispatch(MOI.INFEASIBLE, MOI.INFEASIBLE_POINT)
            @test !ESFEX.has_dispatch(MOI.OTHER_ERROR, MOI.FEASIBLE_POINT)

            # No limit passed: one solve, no row and no overload variable
            demand .*= 0.3
            idle = scopf(mode = "economic_dispatch", losses = "none", every = false, corrective = true)
            @test idle.n == 0
            @test !any(startswith("scopf_over"), name.(all_variables(idle.model)))
        end

        @testset "SCOPF: transformers and scheduled outages in the factors" begin
            # The factors of any network against its flow solved again without
            # the branch: parallel branches, two islands, a radial branch (8)
            # and a DC line (9) between two buses of the first island
            ends = [(1, 2), (2, 3), (1, 3), (1, 3), (3, 4), (2, 4), (5, 6), (4, 7), (1, 4),
                    (5, 8), (6, 8)]
            b = [1000.0, 700.0, 90.0, 400.0, 1.0e6, 250.0, 300.0, 500.0, 800.0, 20.0, 60.0]
            law = trues(11)
            law[9] = false
            net = ESFEX.DCAngleNetwork(ends, b, 1, [law], [1])
            inj = [300.0, -40.0, 25.0, -205.0, 90.0, -60.0, -80.0, -30.0]
            function dcflow(on, inj)
                f = zeros(11)
                for isl in ([1, 2, 3, 4, 7], [5, 6, 8])
                    free = isl[2:end]
                    B = zeros(8, 8)
                    for (l, (i, j)) in enumerate(ends)
                        on[l] && (B[[i, j], [i, j]] += b[l] * [1.0 -1.0; -1.0 1.0])
                    end
                    θ = zeros(8)
                    θ[free] = B[free, free] \ inj[free]
                    for (l, (i, j)) in enumerate(ends)
                        on[l] && i in isl && (f[l] = b[l] * (θ[i] - θ[j]))
                    end
                end
                return f
            end
            lodf = ESFEX.outage_factors(net, law, 8)
            dc = 50.0                                   # the DC line carries 1 → 4
            with_dc = copy(inj)
            with_dc[1] -= dc
            with_dc[4] += dc
            before = dcflow(law, with_dc)
            before[9] = dc
            for k in setdiff(1:11, 8)
                on = copy(law)
                on[k] = false
                after = dcflow(on, k == 9 ? inj : with_dc)
                k == 9 || (after[9] = dc)
                @test before + lodf[:, k] * before[k] ≈ after atol = 1e-6
            end
            @test count(!iszero, lodf[:, 8]) == 1 && lodf[8, 8] == -1.0     # radial

            # A 220 kV line L1 beside a 110 kV one, L2, between two
            # transformers. The factors saw lines alone: both lines radial,
            # no outage checked and 90 MW on L1 for the 60 MVA of T1.
            # Step 2: L2 out for maintenance, L1 is the only way. Step 3: T1
            # at half its rating.
            H = 3
            nb = 4
            unit(name, bus, cost) = GeneratorConfig(
                name, "Non-renewable", "Gas", [b == bus ? 200.0 : 0.0 for b in 1:nb],
                fill(0.3, nb), fill(0.5, nb), fill(0.4, nb), ones(nb), ones(nb), zeros(nb),
                zeros(nb), fill(20.0, nb), fill(cost, nb), zeros(nb), zeros(nb), zeros(nb),
                zeros(nb), ones(H, nb), true, fill(30.0, nb), zeros(nb), zeros(nb), zeros(nb),
                50.0, "AC", zeros(nb), zeros(nb), zeros(nb), zeros(nb), zeros(H, nb), zeros(nb),
                zeros(nb), zeros(nb), zeros(nb), false, zeros(nb), zeros(nb), ones(nb))
            buses = [BusData(b, b, b <= 2 ? 220.0 : 110.0, 50.0, "AC", b == 1 ? "slack" : "PQ",
                             "mixed", 1.0) for b in 1:nb]
            line(id, i, j, kv) = TransmissionLineData(id, i, j, 100.0, 0.05, 0.0, 0.0, 50.0, kv, 1, 50.0, "AC")
            trafo(id, i, j) = TransformerData(id, i, j, 220.0, 110.0, 60.0, 0.1, 0.0, 0.1, 1.0, 0.0)
            # A line between two ends of one bus (a wire of the drawing) is no branch
            lines = [line("W", 2, 2, 220.0), line("L1", 1, 2, 220.0), line("L2", 4, 3, 110.0)]
            C = zeros(nb, nb)
            C[1, 2] = C[2, 1] = C[3, 4] = C[4, 3] = 100.0
            net4 = NetworkConfig(nb, nb, buses, collect(1:nb), C, fill(50.0, nb, nb), 100.0, 0.4,
                                 220.0, 0.6, 1, zeros(nb), zeros(nb), lines,
                                 [trafo("T1", 1, 3), trafo("T2", 2, 4)],
                                 ACDCConverterData[], FrequencyConverterData[], 0.1)
            input = PowerSystemInput(
                name = "scopf", year = 2025, network = net4,
                generators = [unit("Cheap", 1, 10.0), unit("Dear", 2, 50.0)],
                batteries = BatteryConfig[], demand = fill(90.0, H) .* [0.0 1.0 0.0 0.0],
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                reserve_static_default_ratio = 0.0, loss_of_reserve_static = 1.0e5,
                loss_of_load_penalty = 1.0e6, loss_model = "none",
                n1_security_enabled = true, n1_transmission_enabled = true,
                n1_generation_enabled = false, n1_scopf_enabled = true,
                outage_masks = Dict{String, Any}(
                    "line" => Dict("L2" => [1.0, 0.0, 1.0]),
                    "transformer" => Dict("T1" => [1.0, 1.0, 0.5])),
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            optimize_dispatch!(model)
            res = extract_solution(model, vars, input)
            @test sum(res.load_shed) ≈ 0.0 atol = 1e-6
            @test res.cost_breakdown.n1_security_shortfall_cost ≈ 0.0 atol = 1e-6
            @test vec(sum(res.gen_output[1, :, :]; dims = 1)) ≈ [60.0, 90.0, 30.0] atol = 1e-3
            # Numbered as the flows: L1, L2, T1, T2. L1 trips and T1 or T2
            # (as loaded) reaches its rating
            @test !isempty(res.n1_binding_contingencies)
            @test res.n1_binding_contingencies ⊆ ["scopf_line3_outage1", "scopf_line4_outage1"]
        end

        @testset "generation N-1 per system" begin
            # Two systems, one node each, no link. A: a 100 MW unit serving
            # 50 MW and a 30 MW backup; B: one 40 MW unit serving 20 MW. A
            # merged run had one requirement, the overall largest unit (A's)
            # covered by A's backup and B's headroom: secure. Per system, A
            # is 20 MW short and B, losing its only unit, 20 MW short.
            H = 2
            function sgen(name, rated, fcost)
                z = zeros(2)
                GeneratorConfig(
                    name, "Non-renewable", "Gas", rated, z,
                    fill(0.5, 2), fill(0.4, 2), ones(2), ones(2), z, z, z,
                    fill(fcost, 2), z, z, z, z, ones(H, 2), true,
                    fill(30.0, 2), z, z, z, 50.0, "AC",
                    z, z, z, z, zeros(H, 2), z, z, z, z, false, z, z, z,
                )
            end
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            net2 = NetworkConfig(2, 2, buses, [1, 2], zeros(2, 2), zeros(2, 2),
                                 100.0, 0.4, 220.0, 0.6, 1, [0.0, 0.0], [0.0, 0.0],
                                 TransmissionLineData[], TransformerData[],
                                 ACDCConverterData[], FrequencyConverterData[], 0.1)
            gens = [sgen("Big", [100.0, 40.0], 1.0e-5), sgen("Backup", [30.0, 0.0], 1.0e-4)]
            function sys_n1(groups; rtype = "largest_unit", rpct = 0.0)
                input = PowerSystemInput(
                    name = "A_B", year = 2025, network = net2, generators = gens,
                    batteries = BatteryConfig[], demand = repeat([50.0 20.0], H),
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    co2_budget_groups = groups,
                    reserve_static_default_ratio = 0.0, loss_of_reserve_static = 1.0,
                    loss_of_load_penalty = 100.0,
                    n1_security_enabled = true, n1_generation_enabled = true,
                    n1_generation_reserve_type = rtype,
                    n1_generation_reserve_percentage = rpct,
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                res = extract_solution(model, vars, input)
                return model, res.cost_breakdown.n1_security_shortfall_cost
            end
            two = [CO2BudgetGroup("A", [1], Inf, 0.0), CO2BudgetGroup("B", [2], Inf, 0.0)]
            model, cost = sys_n1(two)
            @test cost ≈ 40.0 * H atol = 1e-6
            @test constraint_by_name(model, "n1_gen_reserve_system_s1_t1") !== nothing
            @test constraint_by_name(model, "n1_gen_reserve_system_s2_t1") !== nothing
            # One system: one requirement, as before
            model, cost = sys_n1(CO2BudgetGroup[])
            @test cost ≈ 0.0 atol = 1e-6
            @test constraint_by_name(model, "n1_gen_reserve_system_t1") !== nothing
            # Percentage of each system's own demand: at 150 %, A needs 75 MW
            # (80 MW of headroom) and B 30 MW (20 MW: 10 short). Over the
            # merged demand it was 105 MW against 100 MW of headroom.
            _, cost = sys_n1(two; rtype = "percentage", rpct = 0.5)
            @test cost ≈ 0.0 atol = 1e-6
            _, cost = sys_n1(two; rtype = "percentage", rpct = 1.5)
            @test cost ≈ 10.0 * H atol = 1e-6
        end

        @testset "zero ramp rate means no ramp limit" begin
            # A 0 ramp used to freeze the unit (|Δp| <= 0); Studio generators
            # defaulted to it. The unit must follow load instead.
            H = 3
            gen = mkgen("GasCC", "Non-renewable", "Gas", [100.0],
                        [3.0e-5], ones(H, 1); nb = 1, H = H)
            gen.ramp_up[1] = 0.0
            gen.ramp_down[1] = 0.0
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            input = PowerSystemInput(
                name = "ramp0", year = 2025, network = net, generators = [gen],
                batteries = BatteryConfig[], demand = reshape([20.0, 80.0, 40.0], H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            optimize!(model)
            res = extract_solution(model, vars, input)
            @test res.load_shed_total ≈ 0.0 atol = 1e-6
            @test vec(res.gen_output[1, 1, :]) ≈ [20.0, 80.0, 40.0] atol = 1e-6
        end

        @testset "EV driving drains the fleet battery" begin
            # Driving energy must come out of the fleet SOC: over a cyclic
            # window the grid supplies driving/η_c, and V2G cannot resell it.
            H = 4
            gen = mkgen("GasCC", "Non-renewable", "Gas", [100.0],
                        [3.0e-5], ones(H, 1); nb = 1, H = H)
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            drive = fill(2.0, H, 1)
            ev = EVConfig([1000.0], 50.0, 7.0, 7.0, 0.9, 0.9, 0.2, 1.0, 0.5,
                          ones(H, 1), drive, 0.0, 1.0e6, Float64[])
            input = PowerSystemInput(
                name = "ev", year = 2025, network = net, generators = [gen],
                batteries = BatteryConfig[], demand = fill(50.0, H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                ev_config = ev,
                mode = "economic_dispatch", solver_name = "highs", verbose = false)

            model, vars = create_power_system(input)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            res = extract_solution(model, vars, input)
            @test sum(res.ev_loss) ≈ 0.0 atol = 1e-6
            @test sum(res.ev_v2g) ≈ 0.0 atol = 1e-6
            @test sum(res.ev_charging) ≈ sum(drive) / 0.9 atol = 1e-4
            @test res.total_generation ≈ 4 * 50.0 + sum(drive) / 0.9 atol = 1e-4

            # A V2G payment is a transfer, not a system saving: even a large
            # one must not make cycling the fleet (19 % round-trip loss) pay.
            ev_paid = EVConfig([1000.0], 50.0, 7.0, 7.0, 0.9, 0.9, 0.2, 1.0, 0.5,
                               ones(H, 1), drive, 1.0, 1.0e6, Float64[])
            inp_paid = PowerSystemInput(
                name = "ev_paid", year = 2025, network = net, generators = [gen],
                batteries = BatteryConfig[], demand = fill(50.0, H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                ev_config = ev_paid,
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model_p, vars_p = create_power_system(inp_paid)
            optimize!(model_p)
            res_p = extract_solution(model_p, vars_p, inp_paid)
            @test sum(res_p.ev_v2g) ≈ 0.0 atol = 1e-6
            @test res_p.objective ≈ res.objective rtol = 1e-6
        end

        @testset "flexible demand shifting moves energy" begin
            # Shift variables used to sit outside the power balance (shifting
            # did nothing), and a curtailment "benefit" lowered the objective
            # without changing the dispatch.
            function peak_mwh(delay; overlap = 0)
                H = 4
                cheap = mkgen("Base", "Non-renewable", "Gas", [80.0], [10.0],
                              ones(H, 1); nb = 1, H = H)
                peak = mkgen("Peak", "Non-renewable", "Diesel", [100.0], [1000.0],
                             ones(H, 1); nb = 1, H = H)
                bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
                net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                    100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                    TransmissionLineData[], TransformerData[],
                                    ACDCConverterData[], FrequencyConverterData[], 0.1)
                input = PowerSystemInput(
                    name = "shift", year = 2025, network = net, generators = [cheap, peak],
                    batteries = BatteryConfig[], demand = reshape([100.0, 100.0, 60.0, 60.0], H, 1),
                    sectoral_demand = Dict("flex" => reshape([40.0, 40.0, 0.0, 0.0], H, 1),
                                           "rest" => reshape([60.0, 60.0, 60.0, 60.0], H, 1)),
                    sectoral_criticality = Dict("flex" => 1.0, "rest" => 1.0),
                    sectoral_flexibility_ratio = Dict("flex" => 0.5),
                    sectoral_delay_tolerance = Dict("flex" => delay),
                    temporal = TemporalConfig(H, 1, H, overlap, H, H, 1, 1, 1),
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                res = extract_solution(model, vars, input)
                @test res.total_generation ≈ 320.0 atol = 1e-6   # energy is moved, not removed
                @test res.load_shed_total ≈ 0.0 atol = 1e-6
                @test !hasfield(ESFEX.CostBreakdown, :flexible_demand_benefit)
                return sum(res.gen_output[2, :, :])
            end
            # 20 MW leave each of the first two steps for the last two: flat 80 MW
            @test peak_mwh(2) ≈ 0.0 atol = 1e-6
            @test peak_mwh(0) ≈ 40.0 atol = 1e-6
            # Steps 3-4 are the overlap of a rolling window: no shifting into them
            @test peak_mwh(2; overlap = 2) ≈ 40.0 atol = 1e-6

            # Same through the DC network balance: generation at bus 1, load at bus 2
            H = 4; N = 2
            cheap = mkgen("Base", "Non-renewable", "Gas", [80.0, 0.0], [10.0, 10.0],
                          ones(H, N); nb = N, H = H)
            peak = mkgen("Peak", "Non-renewable", "Diesel", [0.0, 100.0], [1000.0, 1000.0],
                         ones(H, N); nb = N, H = H)
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "load", 1.0)]
            line = TransmissionLineData("L12", 1, 2, 200.0, 0.1, 0.0, 0.0,
                                        100.0, 220.0, 1, 50.0, "AC")
            net2 = NetworkConfig(N, N, buses, [1, 2], [0.0 200.0; 200.0 0.0],
                                 [0.0 100.0; 100.0 0.0], 100.0, 0.4, 220.0, 0.6, 1,
                                 [0.0, 0.0], [0.0, 0.0], [line], TransformerData[],
                                 ACDCConverterData[], FrequencyConverterData[], 0.1)
            input = PowerSystemInput(
                name = "shift_dc", year = 2025, network = net2, generators = [cheap, peak],
                batteries = BatteryConfig[], demand = [0.0 100.0; 0.0 100.0; 0.0 60.0; 0.0 60.0],
                sectoral_demand = Dict("flex" => [0.0 40.0; 0.0 40.0; 0.0 0.0; 0.0 0.0],
                                       "rest" => [0.0 60.0; 0.0 60.0; 0.0 60.0; 0.0 60.0]),
                sectoral_criticality = Dict("flex" => 1.0, "rest" => 1.0),
                sectoral_flexibility_ratio = Dict("flex" => 0.5),
                sectoral_delay_tolerance = Dict("flex" => 2),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1), loss_model = "none",
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            optimize!(model)
            res = extract_solution(model, vars, input)
            @test sum(res.gen_output[2, :, :]) ≈ 0.0 atol = 1e-6
            @test res.total_generation ≈ 320.0 atol = 1e-6
        end

        @testset "fuel bought by primary energy is not charged again" begin
            # With the primary-energy block coupled, a unit's fuel is paid
            # through the block's fuel supply; the dispatch also charged its
            # fuel_cost per MWh.
            H = 2
            gen = mkgen("GasCC", "Non-renewable", "Gas", [100.0], [5.0e-5],
                        ones(H, 1); nb = 1, H = H)
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            input = PowerSystemInput(
                name = "pe", year = 2025, network = net, generators = [gen],
                batteries = BatteryConfig[], demand = fill(50.0, H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            v = vars.gen_output[1, 1, 1]
            before = coefficient(objective_function(model), v)
            fuel = FuelConfig("Gas", 1.0e-5, 0.0, 10.0, 0.0, [1.0e6], [0.0], [0.0], 0.0,
                              [0.0], 0.0, 0.0, 0.0)
            pe_in = PrimaryEnergyInput(2025, 2025, 1, H, [fuel],
                Dict{String, FuelInfrastructureConfig}(), NonElectricDemandConfig[],
                TransportRoute[], Dict(1 => ("Gas", 5.0, 10.0, 0.5)), 24, 8760, 0.05,
                1.0, "economic_dispatch", Dict{String, Any}(), nothing,
                Dict(1 => [100.0]))
            pe_vars, _, _ = ESFEX.create_primary_energy_model(model, pe_in)
            ESFEX.couple_primary_energy_to_power_system!(model, pe_vars, vars, pe_in;
                generators = input.generators)
            @test before - coefficient(objective_function(model), v) ≈ 5.0e-5
            @test coefficient(model.ext[:cost_expressions][:fuel_cost], v) ≈ 0.0 atol = 1e-15
        end

        @testset "a fuel shortfall is never cheaper than the fuel" begin
            # The fuel a unit burns is covered by the tank plus the shortfall
            # (fuel_loss_of_supply_hourly). At the 100 $/unit default, below
            # a 775 $/unit fuel, units ran on the shortfall instead of buying.
            H = 2
            gen = mkgen("GasCC", "Non-renewable", "Gas", [100.0], [0.0],
                        ones(H, 1); nb = 1, H = H)
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            input = PowerSystemInput(
                name = "pe", year = 2025, network = net, generators = [gen],
                batteries = BatteryConfig[], demand = fill(50.0, H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                loss_of_load_penalty = 1.0e6,
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            fuel = FuelConfig("Gas", 775.0, 0.0, 10.0, 0.0, [1.0e6], [0.0], [0.0], 0.0,
                              [5.0], 0.0, 0.0, 0.0)
            pe_in = PrimaryEnergyInput(2025, 2025, 1, H, [fuel],
                Dict{String, FuelInfrastructureConfig}(), NonElectricDemandConfig[],
                TransportRoute[], Dict(1 => ("Gas", 5.0, 10.0, 0.5)), 24, 8760, 0.05,
                100.0, "economic_dispatch", Dict{String, Any}(), nothing,
                Dict(1 => [100.0]))
            @test ESFEX.fuel_shortage_penalty(pe_in, fuel, 775.0) ≈ 10 * (775.0 + 5.0)
            pe_vars, temporal, prices = ESFEX.create_primary_energy_model(model, pe_in)
            ESFEX.couple_primary_energy_to_power_system!(model, pe_vars, vars, pe_in;
                generators = input.generators)
            terms = ESFEX.get_primary_energy_objective_terms(pe_vars, pe_in, temporal, prices)
            ESFEX.@objective(model, Min, objective_function(model) + sum(values(terms)))
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            # 100 MWh at 5 MWh/unit: 20 units bought, none missing
            @test sum(value.(pe_vars.fuel_loss_of_supply_hourly["Gas"])) ≈ 0.0 atol = 1e-6
            @test sum(value.(pe_vars.fuel_supply_periodic["Gas"])) ≈ 20.0 atol = 1e-4
            # A configured penalty above the floor is kept
            high = ESFEX.with_fields(pe_in; loss_of_fuel_supply_penalty = 1.0e5)
            @test ESFEX.fuel_shortage_penalty(high, fuel, 775.0) ≈ 1.0e5
        end

        @testset "primary energy: one tank per node, shipments reach it" begin
            # Node 1 buys fuel and ships it 100 km to node 2 (no supply, no
            # tank) whose 10/day non-electric demand it serves. Shipped fuel
            # used to enter only a periodic balance, never node 2's tank.
            function solve_route(transit_days)
                fuel = FuelConfig("Gas", 1.0, 0.0, 10.0, 0.0, [87600.0, 0.0], [100.0, 0.0],
                                  [0.0, 0.0], 0.0, [0.0, 0.0], 0.0, 0.0, transit_days)
                route = TransportRoute("r", 1, 2, 100.0,
                    Dict("Gas" => FuelRouteParams(50.0, 0.0, 0.0)))
                ne = NonElectricDemandConfig("Industrial", "Gas", [0.0, 3650.0], 0.0, ones(12))
                inp = PrimaryEnergyInput(2025, 2025, 2, 72, [fuel],
                    Dict{String, FuelInfrastructureConfig}(), [ne], [route],
                    Dict{Int, Tuple{String, Float64, Float64, Float64}}(), 24, 72, 0.05,
                    1000.0, "economic_dispatch", Dict{String, Any}(), nothing,
                    Dict{Int, Vector{Float64}}(), 300.0, 1, 0)
                m = ESFEX.solver_model(create_optimizer(solver_name = "highs"))
                ESFEX.set_silent(m)
                vars, temporal, prices = ESFEX.create_primary_energy_model(m, inp)
                terms = ESFEX.get_primary_energy_objective_terms(vars, inp, temporal, prices)
                ESFEX.@objective(m, Min, sum(values(terms)))
                optimize!(m)
                short = ESFEX.node_hour_values(
                    vars.ne_demand_shortfall_periodic[("Gas", "Industrial")], 2, 3)
                return [sum(short[:, p]) for p in 1:3],
                       sum(value.(vars.fuel_loss_of_supply_hourly["Gas"]))
            end
            short, loss = solve_route(0.0)
            @test sum(short) ≈ 0.0 atol = 1e-6
            @test loss ≈ 0.0 atol = 1e-6
            # 1 day per 100 km: day 1's demand waits for the first shipment
            short, loss = solve_route(1.0)
            @test short ≈ [10.0, 0.0, 0.0] atol = 1e-6
            @test loss ≈ 0.0 atol = 1e-6
        end

        # Names of the variables of `m` that are in no constraint
        function rowless(m)
            used = Set{VariableRef}()
            for (F, S) in list_of_constraint_types(m)
                F == VariableRef && continue
                for c in all_constraints(m, F, S)
                    f = constraint_object(c).func
                    f isa AffExpr && union!(used, keys(f.terms))
                end
            end
            return [name(v) for v in all_variables(m) if !(v in used)]
        end

        @testset "primary energy: a variable only where it can be non-zero" begin
            # Gas: industry demands 10/day at node 2 and the one route carries
            # it. Hydrogen: no demand, no route. Every fuel used to get a flow
            # on every route, and every sector a consumption and a shortfall
            # of every fuel at every node: the shortfall priced and in no
            # row, the consumption without an upper limit.
            gasf = FuelConfig("Gas", 1.0, 0.0, 10.0, 0.0, [87600.0, 0.0], [100.0, 0.0],
                              [0.0, 0.0], 0.0, [0.0, 0.0], 0.0, 0.0, 0.0)
            h2 = FuelConfig("Hydrogen", 1.0, 0.0, 33.3, 0.0, [0.0, 0.0], [0.0, 0.0],
                            [0.0, 0.0], 0.0, [0.0, 0.0], 0.0, 0.0, 0.0)
            route = TransportRoute("r", 1, 2, 100.0,
                Dict("Gas" => FuelRouteParams(50.0, 0.0, 0.0)))
            ne = NonElectricDemandConfig("Industrial", "Gas", [0.0, 3650.0], 0.0, ones(12))
            inp = PrimaryEnergyInput(2025, 2025, 2, 72, [gasf, h2],
                Dict{String, FuelInfrastructureConfig}(), [ne], [route],
                Dict{Int, Tuple{String, Float64, Float64, Float64}}(), 24, 72, 0.05,
                1000.0, "economic_dispatch", Dict{String, Any}(), nothing,
                Dict{Int, Vector{Float64}}(), 300.0, 1, 0)
            m = ESFEX.solver_model(create_optimizer(solver_name = "highs"))
            ESFEX.set_silent(m)
            vars, temporal, prices = ESFEX.create_primary_energy_model(m, inp)
            names = name.(all_variables(m))
            n_of(prefix) = count(startswith(prefix), names)
            @test n_of("pp_ne_Gas_Industrial[2,") == 3          # node 2, three days
            @test n_of("pp_ne_Gas_Industrial") == 3
            @test n_of("pp_ne_short_Gas_Industrial[2,") == 3
            @test n_of("pp_ne_short_Gas_Industrial") == 3
            @test n_of("hr_ne_Gas_Industrial[2,") == 72
            @test n_of("hr_ne_Gas_Industrial") == 72
            @test n_of("pp_transport_Gas[1,") == 3
            @test !any(n -> occursin("Hydrogen_Industrial", n) ||
                            startswith(n, "pp_transport_Hydrogen"), names)
            @test !haskey(vars.fuel_transport_periodic, "Hydrogen")
            @test !haskey(vars.ne_demand_shortfall_periodic, ("Hydrogen", "Industrial"))
            @test isempty(rowless(m))
            # No variable or row for the CO2 of the non-electric use: nothing
            # read them (cost, CO2 budget or results)
            @test !any(occursin("emissions"), names)
            @test !any(c -> occursin("emissions", name(c)),
                       all_constraints(m; include_variable_in_set_constraints = false))
            @test !hasfield(ESFEX.PrimaryEnergyVariables, :primary_sector_emissions_hourly)

            terms = ESFEX.get_primary_energy_objective_terms(vars, inp, temporal, prices)
            ESFEX.@objective(m, Min, sum(values(terms)))
            optimize!(m)
            @test string(termination_status(m)) == "OPTIMAL"
            @test sum(value.(vars.non_electric_consumption_periodic[("Gas", "Industrial")])) ≈
                  30.0 rtol = 1e-6
            @test sum(value.(vars.ne_demand_shortfall_periodic[("Gas", "Industrial")])) ≈
                  0.0 atol = 1e-6
            # The results keep every route and node
            res = ESFEX.extract_primary_energy_solution(m, vars, inp, temporal;
                                                        adjusted_prices = prices)
            @test size(res.transport_flows["Gas"]) == (1, 3)
            @test sum(res.transport_flows["Gas"]) ≈ 30.0 rtol = 1e-6
            @test res.transport_flows["Hydrogen"] == zeros(1, 3)
            hourly = ESFEX.extract_hourly_results(vars, inp, temporal)
            ne_h = hourly["non_electric_consumption_hourly"]["Gas"]["Industrial"]
            @test size(ne_h) == (2, 72)
            @test sum(ne_h[1, :]) == 0.0
            @test sum(ne_h[2, :]) ≈ 30.0 rtol = 1e-6
            @test !haskey(hourly["non_electric_consumption_hourly"], "Hydrogen")
        end

        @testset "primary energy: development windows end with tanks 10 % full" begin
            # A 100-unit tank at the only node (configured, or built by the
            # master), no fuel supply and 30/day of non-electric demand over
            # 48 h: without an end condition the window drains the tank. A
            # development run's windows end it at least 10 % full; a tank the
            # master built used to be left out.
            function end_level(mode; built = false)
                fuel = FuelConfig("Gas", 1.0, 0.0, 10.0, 0.0, [0.0], [built ? 0.0 : 100.0],
                                  [0.5], 0.0, [0.0], 0.0, 0.0, 0.0)
                infra = Dict("Gas" => FuelInfrastructureConfig(0.0, 1.0, -1.0))
                ned = NonElectricDemandConfig("Industrial", "Gas", [10950.0], 0.0, ones(12))
                cumul = built ? Dict{String, Any}("storage" => Dict("Gas" => Dict(1 => 100.0))) :
                                Dict{String, Any}()
                init = built ? Dict("Gas" => [50.0]) : nothing
                inp = PrimaryEnergyInput(2025, 2025, 1, 48, [fuel], infra, [ned],
                    TransportRoute[], Dict{Int, Tuple{String, Float64, Float64, Float64}}(),
                    24, 48, 0.05, 1000.0, mode, cumul, init,
                    Dict{Int, Vector{Float64}}(), 300.0, 1, 0)
                m = ESFEX.solver_model(create_optimizer(solver_name = "highs"))
                ESFEX.set_silent(m)
                vars, temporal, prices = ESFEX.create_primary_energy_model(m, inp)
                terms = ESFEX.get_primary_energy_objective_terms(vars, inp, temporal, prices)
                ESFEX.@objective(m, Min, sum(values(terms)))
                optimize!(m)
                @test string(termination_status(m)) == "OPTIMAL"
                return value(vars.fuel_storage_level_hourly["Gas"][1, 49])
            end
            @test end_level("economic_dispatch") ≈ 0.0 atol = 1e-6
            @test end_level("unit_commitment") ≈ 0.0 atol = 1e-6
            @test end_level("development") ≈ 10.0 atol = 1e-6
            @test end_level("development"; built = true) ≈ 10.0 atol = 1e-6
            @test end_level("economic_dispatch"; built = true) ≈ 0.0 atol = 1e-6
        end

        @testset "primary energy: each window brings the tanks back to their initial level" begin
            # Fuel left at a window's end was worth its price, so buying it to
            # store it cost nothing and the solver chose what was bought: on the
            # same case Gurobi bought 65,589 t of a fuel no unit burnt and
            # HiGHS none. `Gas` has 20 a day of non-electric use, 30 a day of
            # supply and a tank of 100, half full; `Idle` and `Free` have a
            # source and a tank but no use.
            H, KEEP = 48, 42
            function window(offset, levels, carry; supply = 30.0, use = 20.0, keep = KEEP,
                            init = 0.5, import_cost = 0.0)
                fuel(name, price, q; ic = 0.0) = FuelConfig(name, price, 0.0, 10.0, 0.0,
                    [365.0 * q], [100.0], [init], 0.0, [ic], 0.0, 0.0, 0.0)
                ned = NonElectricDemandConfig("Industrial", "Gas", [365.0 * use], 0.0, ones(12))
                inp = PrimaryEnergyInput(2025, 2025, 1, H,
                    [fuel("Gas", 10.0, supply; ic = import_cost), fuel("Idle", 30.0, 25.0),
                     fuel("Free", 0.0, 25.0)],
                    Dict{String, FuelInfrastructureConfig}(), [ned], TransportRoute[],
                    Dict{Int, Tuple{String, Float64, Float64, Float64}}(), 24, H, 0.05,
                    1000.0, "economic_dispatch", Dict{String, Any}(), levels,
                    Dict{Int, Vector{Float64}}(), 300.0, 1, offset, nothing, carry, keep)
                m = ESFEX.solver_model(create_optimizer(solver_name = "highs"))
                ESFEX.set_silent(m)
                vars, temporal, prices = ESFEX.create_primary_energy_model(m, inp)
                terms = ESFEX.get_primary_energy_objective_terms(vars, inp, temporal, prices)
                total = sum(values(terms))
                ESFEX.@objective(m, Min, total)
                optimize!(m)
                @test string(termination_status(m)) == "OPTIMAL"
                into(f) = value.(vars.fuel_storage_in_hourly[f][1, :])
                return (; m, vars, inp, temporal, terms, total, into, cost = objective_value(m),
                        level = f -> value.(vars.fuel_storage_level_hourly[f][1, :]),
                        lost = sum(value.(vars.ne_demand_shortfall_periodic[("Gas", "Industrial")])),
                        levels = ESFEX.final_storage_levels(vars, keep),
                        carry = period_quota_carry(m, vars, inp, temporal, keep))
            end
            # Least and most of `expr` among the window's optimal solutions
            function range_at_optimum(r, expr)
                ESFEX.@constraint(r.m, r.total <= r.cost + 1e-7)
                ends = map((ESFEX.JuMP.MIN_SENSE, ESFEX.JuMP.MAX_SENSE)) do sense
                    ESFEX.JuMP.set_objective_sense(r.m, sense)
                    ESFEX.JuMP.set_objective_function(r.m, expr)
                    optimize!(r.m)
                    objective_value(r.m)
                end
                return ends
            end

            # Four windows of 48 h keeping 42 (a week): the tank is back at
            # its level at every hand-over, and what is bought is what is used
            levels, carry, bought = nothing, nothing, 0.0
            for w in 1:4
                r = window((w - 1) * KEEP, levels, carry)
                @test r.lost ≈ 0.0 atol = 1e-6
                @test r.levels["Gas"][1] >= 50.0 - 1e-6
                @test r.level("Gas")[end] ≈ 50.0 atol = 1e-6
                @test all(≈(50.0; atol = 1e-6), r.level("Idle"))
                @test all(≈(50.0; atol = 1e-6), r.level("Free"))
                bought += sum(r.into("Gas")[1:KEEP])
                levels, carry = r.levels, isempty(r.carry) ? nothing : r.carry
            end
            used = 20.0 * 4 * KEEP / 24
            @test bought ≈ used + levels["Gas"][1] - 50.0 atol = 1e-6

            # Every optimal solution of a window buys the same: what it uses
            # of `Gas`, none of the fuels nothing burns
            for (f, amount) in (("Gas", 40.0), ("Idle", 0.0), ("Free", 0.0))
                r = window(0, nothing, nothing)
                lo, hi = range_at_optimum(r, sum(r.vars.fuel_supply_periodic[f]))
                @test lo ≈ amount atol = 1e-3
                @test hi ≈ amount atol = 1e-3
            end
            # ... and hands on at least the initial level. With the end level at
            # the window's last step only, the refill could wait for the
            # look-ahead, which the next window decides again
            handed_on(keep) = (r = window(0, nothing, nothing; keep = keep);
                range_at_optimum(r, r.vars.fuel_storage_level_hourly["Gas"][1, KEEP+1])[1])
            @test handed_on(KEEP) ≈ 50.0 atol = 1e-3
            @test handed_on(H) < 40.0

            # Handed 20, the target stays the configured 50: 20 a day of the 30
            # are used and the other 10 go into the tank
            below = Dict("Gas" => [20.0], "Idle" => [50.0], "Free" => [50.0])
            r = window(0, below, nothing)
            @test r.level("Gas")[end] ≈ 40.0 atol = 1e-6
            @test r.lost ≈ 0.0 atol = 1e-6
            # An import cost above the price does not stop the refill
            r = window(0, below, nothing; import_cost = 40.0)
            @test r.level("Gas")[end] ≈ 40.0 atol = 1e-6

            # The tank serves the use its supply cannot, and no use is left
            # unserved to keep or refill it
            r = window(0, nothing, nothing; supply = 5.0)
            @test r.lost ≈ 0.0 atol = 1e-6
            @test r.level("Gas")[end] ≈ 20.0 atol = 1e-6
            r = window(0, Dict("Gas" => [0.0], "Idle" => [50.0], "Free" => [50.0]), nothing;
                       supply = 20.0)
            @test r.lost ≈ 0.0 atol = 1e-6
            @test r.level("Gas")[end] ≈ 0.0 atol = 1e-6
            @test value(r.vars.fuel_end_short["Gas"][1]) ≈ 50.0 atol = 1e-6

            # The committed cost is that of the fuel used: 5 a day bought and 15
            # drawn over 42 of the 48 h; the 30 + 0 below the level at the end
            # are priced in the objective only
            r = window(0, nothing, nothing; supply = 5.0)
            cs = ESFEX.committed_steps(nothing, H, KEEP; pe_vars = r.vars, pe_temporal = r.temporal)
            @test ESFEX.committed_value(cs, r.terms[:pe_supply_cost]) ≈ 10.0 * 20.0 * KEEP / 24 atol = 1e-6
            @test value(r.terms[:pe_end_level_cost]) ≈ 10.0 * 30.0 atol = 1e-6
            @test ESFEX.committed_value(cs, r.terms[:pe_end_level_cost]) == 0.0
            @test ESFEX.committed_value(cs, r.total) ≈ 10.0 * 20.0 * KEEP / 24 atol = 1e-6
        end

        @testset "a tank below its level serves before a much dearer unit" begin
            # 50 MW of demand for 48 h with fuel for 25 MW of it. `Gas` costs
            # 20 $/MWh of fuel. With a 90 $/MWh second unit the tank covers the
            # rest (a unit short costs 40 $/MWh in all); with a 30 $/MWh one it
            # stays at its level. The reported cost has the fuel used only.
            H = 48
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            for (other, from_tank) in ((90.0, 240.0), (30.0, 0.0))
                gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [20.0], ones(H, 1); nb = 1, H = H)
                peak = mkgen("Peak", "Non-renewable", "Diesel", [100.0], [other], ones(H, 1); nb = 1, H = H)
                input = PowerSystemInput(
                    name = "tank", year = 2025, network = net, generators = [gas, peak],
                    batteries = BatteryConfig[], demand = fill(50.0, H, 1),
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    loss_of_load_penalty = 1.0e4,
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                # 5 MWh per unit: 25 MW need 120 units a day
                fuel = FuelConfig("Gas", 100.0, 0.0, 10.0, 0.0, [365.0 * 120.0], [1000.0], [0.5],
                                  0.0, [0.0], 0.0, 0.0, 0.0)
                pe_in = PrimaryEnergyInput(2025, 2025, 1, H, [fuel],
                    Dict{String, FuelInfrastructureConfig}(), NonElectricDemandConfig[],
                    TransportRoute[], Dict(1 => ("Gas", 5.0, 10.0, 0.5)), 24, 8760, 0.05,
                    1000.0, "economic_dispatch", Dict{String, Any}(), nothing,
                    Dict(1 => [100.0]))
                pe_vars, temporal, prices = ESFEX.create_primary_energy_model(model, pe_in)
                ESFEX.couple_primary_energy_to_power_system!(model, pe_vars, vars, pe_in;
                    generators = input.generators)
                terms = ESFEX.get_primary_energy_objective_terms(pe_vars, pe_in, temporal, prices)
                merge!(model.ext[:cost_expressions], terms)
                ESFEX.@objective(model, Min, objective_function(model) + sum(values(terms)))
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                level = value.(pe_vars.fuel_storage_level_hourly["Gas"][1, :])
                @test level[1] - level[end] ≈ from_tank atol = 1e-4
                res = extract_solution(model, vars, input)
                @test res.load_shed_total ≈ 0.0 atol = 1e-6
                @test res.cost_breakdown.pe_supply_cost ≈ 100.0 * (240.0 + from_tank) rtol = 1e-6
                @test res.objective ≈ objective_value(model) - 100.0 * from_tank rtol = 1e-6
            end
        end

        @testset "primary energy: scheduled tank and route outages, no-tank nodes" begin
            # One day per period, 48 hourly steps, a 10/day (or 30/day)
            # non-electric demand. Returns the fuel shortfall of the window.
            function pe_short(; cap = 0.0, init = 0.0, avail = 87600.0, ne = 3650.0,
                              disrupt = (0, 0), masks = Dict{String, Any}(),
                              route_cap = 0.0)
                two = route_cap > 0
                n = two ? 2 : 1
                fuel = FuelConfig("Gas", 1.0, 0.0, 10.0, 0.0,
                                  two ? [avail, 0.0] : [avail], two ? [0.0, cap] : [cap],
                                  two ? [0.0, init] : [init], 0.0, zeros(n), 0.0, 0.0, 0.0,
                                  disrupt[1], disrupt[2], 0.0)
                routes = two ? [TransportRoute("r1", 1, 2, 100.0,
                                Dict("Gas" => FuelRouteParams(route_cap, 0.0, 0.0)))] :
                               TransportRoute[]
                ned = NonElectricDemandConfig("Industrial", "Gas",
                                              two ? [0.0, ne] : [ne], 0.0, ones(12))
                inp = PrimaryEnergyInput(2025, 2025, n, 48, [fuel],
                    Dict{String, FuelInfrastructureConfig}(), [ned], routes,
                    Dict{Int, Tuple{String, Float64, Float64, Float64}}(), 24, 48, 0.05,
                    1000.0, "economic_dispatch", Dict{String, Any}(), nothing,
                    Dict{Int, Vector{Float64}}(), 300.0, 1, 0)
                m = ESFEX.solver_model(create_optimizer(solver_name = "highs"))
                ESFEX.set_silent(m)
                vars, temporal, prices = ESFEX.create_primary_energy_model(m, inp;
                                                                           outage_masks = masks)
                terms = ESFEX.get_primary_energy_objective_terms(vars, inp, temporal, prices)
                ESFEX.@objective(m, Min, sum(values(terms)))
                optimize!(m)
                @test string(termination_status(m)) == "OPTIMAL"
                short = sum(value.(vars.ne_demand_shortfall_periodic[("Gas", "Industrial")])) +
                        sum(value.(vars.fuel_loss_of_supply_hourly["Gas"]))
                return short, value.(vars.fuel_storage_level_hourly["Gas"])
            end

            # #121: supply is cut on day 2. A node without a tank could keep
            # day 1's fuel for day 2 (its level had no upper bound); now only
            # a real tank carries fuel over.
            short, level = pe_short(disrupt = (24, 48))
            @test short ≈ 10.0 atol = 1e-6
            @test maximum(level) ≈ 0.0 atol = 1e-9
            short, _ = pe_short(cap = 100.0, disrupt = (24, 48))
            @test short ≈ 0.0 atol = 1e-6

            # Tank outage (fuel_storage): a full, 100-unit tank and no supply
            # serving 30/day for 2 days. Out of service, its level is frozen.
            tank(a) = Dict{String, Any}("fuel_storage" =>
                Dict("Gas" => fill(a, 1, 48)))
            short, _ = pe_short(cap = 100.0, init = 1.0, avail = 0.0, ne = 3.0 * 3650.0)
            @test short ≈ 0.0 atol = 1e-6
            short, level = pe_short(cap = 100.0, init = 1.0, avail = 0.0, ne = 3.0 * 3650.0,
                                    masks = tank(0.0))
            @test short ≈ 60.0 atol = 1e-6
            @test all(abs.(level .- 100.0) .< 1e-6)
            # Half out of service: 50 locked, 50 usable
            short, _ = pe_short(cap = 100.0, init = 1.0, avail = 0.0, ne = 3.0 * 3650.0,
                                masks = tank(0.5))
            @test short ≈ 10.0 atol = 1e-6

            # Route outage (fuel_route): node 1 ships up to 15/day to node 2's
            # 10/day demand. At half capacity on day 1 only 7.5 arrive.
            short, _ = pe_short(route_cap = 15.0)
            @test short ≈ 0.0 atol = 1e-6
            route = Dict{String, Any}("fuel_route" =>
                Dict("r1" => vcat(fill(0.5, 24), ones(24))))
            short, _ = pe_short(route_cap = 15.0, masks = route)
            @test short ≈ 2.5 atol = 1e-6
        end

        @testset "primary energy: fuel in transit reaches the next window" begin
            # Rolling horizon of 48 steps keeping 24, 1 day of transit over
            # 100 km. Node 1 has the supply, node 2 (no tank) a 10/day
            # non-electric demand. Fuel shipped in a window's committed day
            # arrives after the commit point; it was paid and never delivered,
            # so node 2 was short on the first day of every window.
            function pe_window(init2, arrivals, offset)
                fuel = FuelConfig("Gas", 1.0, 0.0, 10.0, 0.0, [87600.0, 0.0], [100.0, 0.0],
                                  [0.0, 0.0], 0.0, [0.0, 0.0], 0.0, 0.0, 1.0)
                route = TransportRoute("r", 1, 2, 100.0,
                    Dict("Gas" => FuelRouteParams(50.0, 0.0, 0.0)))
                ne = NonElectricDemandConfig("Industrial", "Gas", [0.0, 3650.0], 0.0, ones(12))
                inp = PrimaryEnergyInput(2025, 2025, 2, 48, [fuel],
                    Dict{String, FuelInfrastructureConfig}(), [ne], [route],
                    Dict{Int, Tuple{String, Float64, Float64, Float64}}(), 24, 48, 0.05,
                    1000.0, "economic_dispatch", Dict{String, Any}(),
                    Dict("Gas" => [0.0, init2]),
                    Dict{Int, Vector{Float64}}(), 300.0, 1, offset,
                    arrivals)
                m = ESFEX.solver_model(create_optimizer(solver_name = "highs"))
                ESFEX.set_silent(m)
                vars, temporal, prices = ESFEX.create_primary_energy_model(m, inp)
                terms = ESFEX.get_primary_energy_objective_terms(vars, inp, temporal, prices)
                ESFEX.@objective(m, Min, sum(values(terms)))
                optimize!(m)
                @test string(termination_status(m)) == "OPTIMAL"
                short = value.(vars.ne_demand_shortfall_periodic[("Gas", "Industrial")])
                level = value.(vars.fuel_storage_level_hourly["Gas"])
                return short[2, 1], level[2, 25], in_transit_arrivals(vars, inp, temporal, 24)
            end
            init2, arrivals = 0.0, nothing
            short_day1 = Float64[]
            for w in 1:4
                s, init2, arrivals = pe_window(init2, arrivals, (w - 1) * 24)
                push!(short_day1, s)
                # day 1's shipment is on the road at the commit point: 10 units
                @test sum(arrivals["Gas"]) ≈ 10.0 atol = 1e-6
                @test size(arrivals["Gas"]) == (2, 24)
            end
            @test short_day1[1] ≈ 10.0 atol = 1e-6       # nothing on the way yet
            @test short_day1[2:end] ≈ zeros(3) atol = 1e-6
        end

        @testset "primary energy: a window that starts inside a period shares its quota" begin
            # Windows of 48 steps keeping 42, periods of 24: a source of 24 a day
            # and a route of 24 a day, each pushed to deliver as much as it can in
            # the kept steps. A period's quantity may be taken in any of its
            # steps, and each window counted its periods from its own first step
            # with a whole quota: the second day's 24 were taken by step 42 and
            # the next window, which starts there, had another 24 for the 24
            # steps from 43 on (48 a day's worth every 42 steps).
            H, KEEP = 48, 42
            function window(offset, levels, carry; ship::Bool)
                fuel = FuelConfig("Gas", 1.0, 0.0, 10.0, 0.0, [ship ? 0.0 : 8760.0, 0.0],
                                  [2e4, 2e4], [0.0, 0.0], 0.0, [0.0, 0.0], 0.0, 0.0)
                routes = ship ? [TransportRoute("r", 1, 2, 100.0,
                                    Dict("Gas" => FuelRouteParams(24.0, 0.0, 0.0)))] : TransportRoute[]
                inp = PrimaryEnergyInput(2025, 2025, 2, H, [fuel],
                    Dict{String, FuelInfrastructureConfig}(), NonElectricDemandConfig[], routes,
                    Dict{Int, Tuple{String, Float64, Float64, Float64}}(), 24, H, 0.05,
                    1000.0, "economic_dispatch", Dict{String, Any}(), Dict("Gas" => levels),
                    Dict{Int, Vector{Float64}}(), 300.0, 1, offset, nothing, carry)
                m = ESFEX.solver_model(create_optimizer(solver_name = "highs"))
                ESFEX.set_silent(m)
                vars, temporal, prices = ESFEX.create_primary_energy_model(m, inp)
                terms = ESFEX.get_primary_energy_objective_terms(vars, inp, temporal, prices)
                moved = ship ? vars.fuel_transport_step["Gas"][1] : vars.fuel_storage_in_hourly["Gas"][1, :]
                ESFEX.@objective(m, Min, sum(values(terms)) - 10.0 * sum(moved[1:KEEP]))
                optimize!(m)
                @test string(termination_status(m)) == "OPTIMAL"
                return (; m, vars, inp, temporal, prices, terms, moved = value.(moved)[1:KEEP],
                        levels = ESFEX.final_storage_levels(vars, KEEP)["Gas"],
                        carry = period_quota_carry(m, vars, inp, temporal, KEEP))
            end
            for ship in (false, true)
                kind = ship ? "transport" : "supply"
                levels, carry, moved = ship ? [1e4, 0.0] : [0.0, 0.0], nothing, Float64[]
                carries = []
                for w in 1:4
                    r = window((w - 1) * KEEP, levels, carry; ship)
                    append!(moved, r.moved)
                    levels, carry = r.levels, isempty(r.carry) ? nothing : r.carry
                    push!(carries, carry)
                    if w == 1
                        # The second day's 24 are all taken in its 18 kept steps
                        @test sum(r.moved[25:42]) ≈ 24.0 atol = 1e-6
                        @test r.carry[kind]["Gas"][1] ≈ -6.0 atol = 1e-6
                        if !ship
                            # Bought and stored: no fuel was used, so none is charged
                            cs = ESFEX.committed_steps(nothing, H, KEEP; pe_vars = r.vars, pe_temporal = r.temporal)
                            @test ESFEX.committed_value(cs, r.terms[:pe_supply_cost]) ≈ 0.0 atol = 1e-6
                            sol = ESFEX.extract_primary_energy_solution(r.m, r.vars, r.inp, r.temporal;
                                adjusted_prices = r.prices, keep = KEEP)
                            @test sol.total_fuel_cost ≈ 48.0 atol = 1e-6
                            steps = ESFEX.extract_hourly_results(r.vars, r.inp, r.temporal)["step_series"]
                            @test sum(steps["total_fuel_supply"]["Gas"][1:KEEP]) ≈ 48.0 atol = 1e-6
                        end
                    end
                end
                # 4 windows keep 168 steps: 7 days of 24, none with more
                @test length(moved) == 168
                @test [sum(moved[d*24+1:(d+1)*24]) for d in 0:6] ≈ fill(24.0, 7) atol = 1e-6
                # The last window's kept steps end with a day: nothing to carry
                @test carries[4] === nothing
            end
        end

        @testset "primary energy: each fuel only at the nodes it reaches" begin
            # Node 1 has the unit and the supply, node 2 a non-electric demand
            # served by a route from node 1, node 3 only a supply: the fuel can
            # be neither stored, shipped nor used there. With the units' nodes
            # given, node 3's variables, and the levels of the nodes without a
            # tank, are the one stand-in fixed at 0, and the optimum is the same.
            H = 4
            function solve_pe(generator_nodes)
                gen = mkgen("GasCC", "Non-renewable", "Gas", [100.0], [0.0],
                            ones(H, 1); nb = 1, H = H)
                bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
                net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                    100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                    TransmissionLineData[], TransformerData[],
                                    ACDCConverterData[], FrequencyConverterData[], 0.1)
                input = PowerSystemInput(
                    name = "pe", year = 2025, network = net, generators = [gen],
                    batteries = BatteryConfig[], demand = fill(50.0, H, 1),
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    loss_of_load_penalty = 1.0e6,
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                # Each tank starts half full, as the runner sets it, but
                # there is none: a share of no tank is no level
                fuel = FuelConfig("Gas", 10.0, 0.0, 10.0, 0.0, [87600.0, 0.0, 87600.0],
                                  [0.0, 0.0, 0.0], [0.5, 0.5, 0.5], 0.0, [0.0, 0.0, 0.0],
                                  0.0, 0.0, 0.0)
                route = TransportRoute("r", 1, 2, 100.0,
                    Dict("Gas" => FuelRouteParams(50.0, 0.0, 0.0)))
                ne = NonElectricDemandConfig("Industrial", "Gas", [0.0, 3650.0, 0.0], 0.0, ones(12))
                pe_in = PrimaryEnergyInput(2025, 2025, 3, H, [fuel],
                    Dict{String, FuelInfrastructureConfig}(), [ne], [route],
                    Dict(1 => ("Gas", 5.0, 10.0, 0.5)), 24, H, 0.05, 1000.0,
                    "economic_dispatch", Dict{String, Any}(), nothing,
                    Dict(1 => [100.0, 0.0, 0.0]), 300.0, 1, 0)
                gn = generator_nodes === :from_model ?
                     ESFEX.pe_generator_nodes(vars, input.network.bus_to_node) : generator_nodes
                pe_vars, temporal, prices = ESFEX.create_primary_energy_model(model, pe_in;
                    generator_nodes = gn)
                ESFEX.couple_primary_energy_to_power_system!(model, pe_vars, vars, pe_in;
                    bus_to_node = input.network.bus_to_node, generators = input.generators)
                terms = ESFEX.get_primary_energy_objective_terms(pe_vars, pe_in, temporal, prices)
                ESFEX.@objective(model, Min, objective_function(model) + sum(values(terms)))
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                return objective_value(model), length(all_variables(model)), pe_vars, pe_in, temporal
            end
            obj_all, nvar_all, all_vars, _, _ = solve_pe(nothing)
            obj, nvar, pv, pe_in, temporal = solve_pe(:from_model)
            @test all_vars.unused === nothing
            @test pv.nodes.reach["Gas"] == [true, true, false]
            @test pv.nodes.uses["Gas"] == [true, true, false]   # the unit, the demand
            @test pv.nodes.holds["Gas"] == [false, false, false]  # no tank anywhere
            @test pv.fuel_storage_level_hourly["Gas"][1, 1] === pv.unused
            @test pv.fuel_loss_of_supply_hourly["Gas"][3, 1] === pv.unused
            @test pv.fuel_loss_of_supply_hourly["Gas"][2, 1] !== pv.unused
            @test pv.fuel_for_power_hourly[1][2, 1] === pv.unused    # the unit is at node 1
            @test nvar < nvar_all
            @test obj ≈ obj_all rtol = 1e-9
            # 200 MWh at 5 MWh per unit: node 1 buys 40 units for the unit
            # (plus what it ships to node 2), none missing
            @test sum(value.(pv.fuel_supply_periodic["Gas"][1, :])) ≥ 40.0 - 1e-6
            @test sum(value.(pv.fuel_loss_of_supply_hourly["Gas"][1, :])) ≈ 0.0 atol = 1e-6
            @test ESFEX.final_storage_levels(pv, H)["Gas"] ≈ [0.0, 0.0, 0.0] atol = 1e-9
            hourly = ESFEX.extract_hourly_results(pv, pe_in, temporal)
            @test all(iszero, hourly["fuel_for_power_hourly"][1][2:3, :])
            # Units placed at the wrong node: the coupling refuses
            @test_throws ErrorException solve_pe(Dict(1 => [2]))
        end

        @testset "primary energy: a route ships what each step needs" begin
            # The unit at node 1 (no tank, no supply) burns fuel shipped from
            # node 2 without transit delay; the load is 50 MW in the first of
            # 4 hours only, 10 units of fuel at 5 MWh per unit. A period's
            # flow used to leave evenly over its steps: 40 units were bought
            # and shipped to deliver the first hour's 10.
            H = 4
            gen = mkgen("GasCC", "Non-renewable", "Gas", [100.0], [0.0],
                        ones(H, 1); nb = 1, H = H)
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            input = PowerSystemInput(
                name = "pe", year = 2025, network = net, generators = [gen],
                batteries = BatteryConfig[], demand = reshape([50.0, 0.0, 0.0, 0.0], H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                loss_of_load_penalty = 1.0e6,
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            fuel = FuelConfig("Gas", 10.0, 0.0, 10.0, 0.0, [0.0, 87600.0], [0.0, 0.0],
                              [0.0, 0.0], 0.0, [0.0, 0.0], 0.0, 0.0, 0.0)
            route = TransportRoute("r", 2, 1, 10.0, Dict("Gas" => FuelRouteParams(1000.0, 0.0, 0.0)))
            pe_in = PrimaryEnergyInput(2025, 2025, 2, H, [fuel],
                Dict{String, FuelInfrastructureConfig}(), NonElectricDemandConfig[], [route],
                Dict(1 => ("Gas", 5.0, 10.0, 0.5)), 24, H, 0.05, 1000.0,
                "economic_dispatch", Dict{String, Any}(), nothing,
                Dict(1 => [100.0, 0.0]), 300.0, 1, 0)
            pe_vars, temporal, prices = ESFEX.create_primary_energy_model(model, pe_in;
                generator_nodes = ESFEX.pe_generator_nodes(vars, input.network.bus_to_node))
            ESFEX.couple_primary_energy_to_power_system!(model, pe_vars, vars, pe_in;
                bus_to_node = input.network.bus_to_node, generators = input.generators)
            terms = ESFEX.get_primary_energy_objective_terms(pe_vars, pe_in, temporal, prices)
            ESFEX.@objective(model, Min, objective_function(model) + sum(values(terms)))
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            @test sum(value.(pe_vars.fuel_supply_periodic["Gas"])) ≈ 10.0 atol = 1e-6
            ship = value.(pe_vars.fuel_transport_step["Gas"][1])
            @test ship ≈ [10.0, 0.0, 0.0, 0.0] atol = 1e-6
            @test value(pe_vars.fuel_transport_periodic["Gas"][1, 1]) ≈ sum(ship) atol = 1e-6
            @test sum(value.(pe_vars.fuel_loss_of_supply_hourly["Gas"][1, :])) ≈ 0.0 atol = 1e-6
        end

        @testset "primary energy: a unit's fuel covers all its buses at a node" begin
            # One unit at two buses of one node, 100 MWh of load at 5 MWh per
            # unit of fuel: 20 units. One constraint per bus against the same
            # node fuel bought only 10 (the largest bus).
            H = 2; nb = 2
            gen = mkgen("Gas", "Non-renewable", "Gas", [50.0, 50.0],
                        fill(5.0e-5, nb), ones(H, nb); nb = nb, H = H)
            b1 = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 0.5)
            b2 = BusData(2, 1, 220.0, 50.0, "AC", "pq", "mixed", 0.5)
            net = NetworkConfig(1, 2, [b1, b2], [1, 1], zeros(2, 2), zeros(2, 2),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            input = PowerSystemInput(
                name = "pe", year = 2025, network = net, generators = [gen],
                batteries = BatteryConfig[], demand = fill(100.0, H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            fuel = FuelConfig("Gas", 1.0e-5, 0.0, 10.0, 0.0, [1.0e6], [0.0], [0.0], 0.0,
                              [0.0], 0.0, 0.0, 0.0)
            pe_in = PrimaryEnergyInput(2025, 2025, 1, H, [fuel],
                Dict{String, FuelInfrastructureConfig}(), NonElectricDemandConfig[],
                TransportRoute[], Dict(1 => ("Gas", 5.0, 10.0, 0.5)), 24, 8760, 0.05,
                1.0, "economic_dispatch", Dict{String, Any}(), nothing,
                Dict(1 => [100.0]))
            pe_vars, temporal, prices = ESFEX.create_primary_energy_model(model, pe_in)
            ESFEX.couple_primary_energy_to_power_system!(model, pe_vars, vars, pe_in;
                bus_to_node = [1, 1], generators = input.generators)
            terms = ESFEX.get_primary_energy_objective_terms(pe_vars, pe_in, temporal, prices)
            ESFEX.@objective(model, Min, objective_function(model) + sum(values(terms)))
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            @test sum(value(vars.gen_output[1, b, 1]) for b in 1:2) ≈ 100.0 atol = 1e-6
            @test value(pe_vars.fuel_for_power_hourly[1][1, 1]) ≈ 20.0 atol = 1e-6
            # 40 units burnt and bought (no tank efficiency given: no loss)
            @test sum(value.(pe_vars.fuel_supply_periodic["Gas"])) ≈ 40.0 atol = 1e-6
        end

        @testset "electrolyzer hydrogen fills the Hydrogen tank" begin
            # Step 1: 60 MW of sun, 5 MW of load, a 50 MW electrolyzer. Step 2:
            # no sun; a hydrogen turbine serves the 5 MW. The hydrogen has no
            # source but the electrolyzer: it used to be a plain load, and
            # the turbine ran on fuel shortfall.
            H = 2
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            sun = mkgen("PV", "Renewable", "Sun", [60.0], [0.0],
                        reshape([1.0, 0.0], H, 1); nb = 1, H = H)
            h2gt = mkgen("H2GT", "Non-renewable", "Hydrogen", [10.0], [0.0],
                         ones(H, 1); nb = 1, H = H)
            # 13 kg per MWh (1000 × 0.65 / 50)
            elz = ElectrolyzerConfig([50.0], [0.65], [0.65], 50.0, [0.0], [0.0],
                                     [0.0], [0.0], [0.0], [1.0e-9], 0.0, [20.0])
            input = PowerSystemInput(
                name = "h2", year = 2025, network = net, generators = [sun, h2gt],
                batteries = BatteryConfig[], demand = fill(5.0, H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                electrolyzers = [elz],
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            # Hydrogen in tonnes: 33.3 MWh/t, turbine 50 % → 16.65 MWh_e per t
            h2 = FuelConfig("Hydrogen", 0.0, 0.0, 33.3, 0.0, [0.0], [10.0], [0.0], 0.0,
                            [0.0], 0.0, 0.0, 0.0)
            pe_in = PrimaryEnergyInput(2025, 2025, 1, H, [h2],
                Dict{String, FuelInfrastructureConfig}(), NonElectricDemandConfig[],
                TransportRoute[], Dict(2 => ("Hydrogen", 16.65, 33.3, 0.5)), 24, 8760, 0.05,
                1.0, "economic_dispatch", Dict{String, Any}(), nothing,
                Dict(2 => [10.0]))
            pe_vars, temporal, prices = ESFEX.create_primary_energy_model(model, pe_in)
            ESFEX.couple_primary_energy_to_power_system!(model, pe_vars, vars, pe_in;
                generators = input.generators, electrolyzers = input.electrolyzers)
            terms = ESFEX.get_primary_energy_objective_terms(pe_vars, pe_in, temporal, prices)
            ESFEX.@objective(model, Min, objective_function(model) + sum(values(terms)))
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            @test value(vars.gen_output[2, 1, 2]) ≈ 5.0 atol = 1e-6
            @test sum(value.(vars.load_shed)) ≈ 0.0 atol = 1e-6
            @test sum(value.(pe_vars.fuel_loss_of_supply_hourly["Hydrogen"])) ≈ 0.0 atol = 1e-6
            @test sum(value.(pe_vars.fuel_excess_supply_periodic["Hydrogen"])) ≈ 0.0 atol = 1e-6
            # 5 MWh / 16.65 = 0.3 t used, made in step 1
            p1 = value(vars.electrolyzer_power[1, 1, 1])
            @test p1 * 13.0 / 1000 ≥ 5.0 / 16.65 - 1e-6
            @test value(pe_vars.fuel_storage_level_hourly["Hydrogen"][1, 2]) ≥
                  5.0 / 16.65 - 1e-6
            # pe_electrolyzer_cost reports the electrolyzer cost charged (was 0)
            cb = extract_solution(model, vars, input).cost_breakdown
            @test cb.electrolyzer_cost > 0
            @test cb.pe_electrolyzer_cost ≈ cb.electrolyzer_cost rtol = 1e-9
            # The unused fixed-production and investment inputs are gone
            for f in (:h2_production_hourly, :electrolyzer_config, :investment_from_master)
                @test !hasfield(PrimaryEnergyInput, f)
            end
        end

        @testset "primary energy: tank dispatch rate per hour, only where a tank is" begin
            # 2 h steps, rate 0.1 of the tank per hour. Node 1 (100-unit tank,
            # full) uses 15 per step and ships 5 per step's demand to node 2
            # (no tank). The rate capped node 1 at 0.1 × 100 = 10 per step
            # (not per hour) and node 2 at 0.1 × 0 = 0.
            function rate_short(rate)
                fuel = FuelConfig("Gas", 1.0, 0.0, 10.0, 0.0, [0.0, 0.0], [100.0, 0.0],
                                  [1.0, 0.0], 0.0, [0.0, 0.0], 0.0, 0.0, 0.0)
                route = TransportRoute("r", 1, 2, 100.0,
                    Dict("Gas" => FuelRouteParams(1000.0, 0.0, 0.0)))
                infra = Dict("Gas" => FuelInfrastructureConfig(1000.0, 1.0, rate))
                # 15 and 5 per 2-h step: annual × 4 h / 8760 h per 2-step period
                ne = NonElectricDemandConfig("Industrial", "Gas",
                                             [15.0, 5.0] .* (2 * 8760 / 4), 0.0, ones(12))
                inp = PrimaryEnergyInput(2025, 2025, 2, 2, [fuel], infra, [ne], [route],
                    Dict{Int, Tuple{String, Float64, Float64, Float64}}(), 2, 2, 0.05,
                    1000.0, "economic_dispatch", Dict{String, Any}(), nothing,
                    Dict{Int, Vector{Float64}}(), 300.0, 2, 0)
                m = ESFEX.solver_model(create_optimizer(solver_name = "highs"))
                ESFEX.set_silent(m)
                vars, temporal, prices = ESFEX.create_primary_energy_model(m, inp)
                terms = ESFEX.get_primary_energy_objective_terms(vars, inp, temporal, prices)
                ESFEX.@objective(m, Min, sum(values(terms)))
                optimize!(m)
                @test string(termination_status(m)) == "OPTIMAL"
                return sum(value.(vars.fuel_loss_of_supply_hourly["Gas"])) +
                       sum(value.(vars.ne_demand_shortfall_periodic[("Gas", "Industrial")])) +
                       sum(value.(vars.fuel_excess_supply_periodic["Gas"]))
            end
            @test rate_short(-1.0) ≈ 0.0 atol = 1e-6   # no rate configured
            @test rate_short(0.1) ≈ 0.0 atol = 1e-6    # 20 per step at node 1
            @test rate_short(0.05) ≈ 2 * 5.0 atol = 1e-6  # 10 per step: 5 short per step
        end

        @testset "primary energy: supply limit per period counts step hours" begin
            # 8760 units a year of supply and of demand: 24 per 24 h period at
            # any step length. The supply limit counted steps, not hours, so
            # 2 h steps got 12 and 3 h steps 8.
            for tres in (1, 2, 3)
                H = 24 ÷ tres
                gasf = FuelConfig("Gas", 1.0, 0.0, 10.0, 0.0, [8760.0], [0.0], [0.0], 0.0,
                                  [0.0], 0.0, 0.0, 0.0)
                ne = NonElectricDemandConfig("Industrial", "Gas", [8760.0], 0.0, ones(12))
                pe = PrimaryEnergyInput(2025, 2025, 1, H, [gasf],
                    Dict{String, FuelInfrastructureConfig}(), [ne], TransportRoute[],
                    Dict{Int, Tuple{String, Float64, Float64, Float64}}(), H, H, 0.05, 1.0,
                    "economic_dispatch", Dict{String, Any}(), nothing,
                    Dict{Int, Vector{Float64}}(), 1.0, tres, 0)
                tm = ESFEX.create_temporal_mapping(H, H, H)
                _, ms, ned = ESFEX.prepare_fuel_data(pe, tm)
                @test ms["Gas"][1][1] ≈ 24.0 rtol = 1e-12
                @test ned[("Gas", "Industrial")][1][1] ≈ 24.0 rtol = 1e-12
            end
        end

        # ── M2 (#89): fuel block of the master ──────────────────────────────
        # Gas at 3e-5 per unit (+ 0.5e-5 import), 5 MWh_e per unit; an
        # existing 30 MW electrolyzer (variable 2e-5 per MWh, water 1e-7 per
        # kg, 13 kg/MWh) must make the 0.01 t/h of hydrogen demand, since a
        # fuel shortfall costs 1.0 per unit.
        function fuel_case(tres; elz_rated = 30.0, elz_max = 0.0)
            H = 24 ÷ tres
            gas = mkgen("Gas", "Non-renewable", "Gas", [200.0], [5.0e-5], ones(H, 1);
                        nb = 1, H = H)
            elz = ElectrolyzerConfig([elz_rated], [0.65], [0.65], 50.0, [0.0], [0.0],
                                     [1.0e-3], [elz_max], [1.0e-6], [2.0e-5], 1.0e-7, [20.0])
            gasf = FuelConfig("Gas", 3.0e-5, 0.0, 10.0, 0.0, [1.0e6], [0.0], [0.0],
                              0.0, [0.5e-5], 0.0, 0.0, 0.0)
            h2 = FuelConfig("Hydrogen", 0.0, 0.0, 33.3, 0.0, [0.0], [0.0], [0.0], 0.0,
                            [0.0], 0.0, 0.0, 0.0)
            ne_gas = NonElectricDemandConfig("Industrial", "Gas", [8760.0], 0.0, ones(12))
            ne_h2 = NonElectricDemandConfig("Industrial", "Hydrogen", [87.6], 0.0, ones(12))
            pe = PrimaryEnergyInput(2025, 2025, 1, H, [gasf, h2],
                Dict{String, FuelInfrastructureConfig}(), [ne_gas, ne_h2],
                TransportRoute[], Dict(1 => ("Gas", 5.0, 10.0, 0.5)), H, H, 0.05, 1.0, "economic_dispatch", Dict{String, Any}(), nothing,
                Dict{Int, Vector{Float64}}(), 1.0, tres, 0)
            return H, gas, elz, pe
        end
        single_bus() = NetworkConfig(1, 1, [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)],
            [1], zeros(1, 1), zeros(1, 1), 100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
            TransmissionLineData[], TransformerData[], ACDCConverterData[],
            FrequencyConverterData[], 0.1)

        @testset "master fuel block charges what the dispatch charges" begin
            # One representative day of the master and a 24 h dispatch window
            # of the same system: the same fuel bought, the same penalties,
            # the same electrolyzer cost (water included), at 1 h and 2 h steps.
            # The master used to charge the unit its flat fuel_cost and had no
            # electrolyzer; the dispatch had no water cost.
            for tres in (1, 2)
                H, gas, elz, pe = fuel_case(tres)
                net = single_bus()
                inp = MasterProblemInput(years = [2025], network = net, generators = [gas],
                    batteries = BatteryConfig[], base_demand = fill(50.0, H, 1),
                    target_re_penetration = 0.0, initial_re_penetration = 0.0,
                    representative_days_per_year = 1, min_day_separation = 1,
                    temporal_resolution_hours = tres, verbose = false,
                    primary_energy = MasterFuelInput(pe, [elz]))
                model, mv, _ = create_master_problem(inp; use_representative_days = false)
                ps = create_day_ps_vars!(model, inp, 1, 1, H, inp.base_demand[1:H, :])
                tech_out, _ = add_day_operational_constraints!(model, ps, mv, inp, 1, 1,
                    inp.base_demand[1:H, :], 1)
                fc = add_master_fuel_day!(model, ps, inp, 1, 1, H, tech_out; extra = k -> 0.0)
                _, mterms = model.ext[:master_fuel_last_day]
                ESFEX.@objective(model, Min,
                    tres * ESFEX.day_operational_cost(ps, inp, H; tech_output = tech_out) + fc)
                ESFEX.set_silent(model)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"

                input = PowerSystemInput(name = "d", year = 2025, network = net,
                    generators = [gas], batteries = BatteryConfig[],
                    demand = fill(50.0, H, 1),
                    temporal = TemporalConfig(H, tres, H, 0, H, H, 1, 1, 1),
                    electrolyzers = [elz], mode = "economic_dispatch",
                    solver_name = "highs", verbose = false)
                dmodel, dv = create_power_system(input)
                pvd, temporal, prices = ESFEX.create_primary_energy_model(dmodel, pe)
                ESFEX.couple_primary_energy_to_power_system!(dmodel, pvd, dv, pe;
                    generators = input.generators, electrolyzers = input.electrolyzers,
                    resolution_hours = Float64(tres))
                dterms = ESFEX.get_primary_energy_objective_terms(pvd, pe, temporal, prices)
                ESFEX.@objective(dmodel, Min, objective_function(dmodel) + sum(values(dterms)))
                ESFEX.set_silent(dmodel)
                optimize!(dmodel)
                @test string(termination_status(dmodel)) == "OPTIMAL"

                for k in (:pe_supply_cost, :pe_loss_cost, :pe_excess_cost, :pe_transport_cost)
                    @test value(mterms[k]) ≈ value(dterms[k]) atol = 1e-9
                end
                @test value(mterms[:pe_supply_cost]) > 0
                Pm = sum(value.(ps.electrolyzer_power))
                Pd = sum(value.(dv.electrolyzer_power))
                @test Pm ≈ Pd rtol = 1e-6
                @test Pm * tres * 13.0 / 1000 ≈ 0.01 * 24 rtol = 1e-6
                elz_m = tres * (2.0e-5 + 1.0e-7 * 13.0) * Pm
                # Fixed O&M is $/MW·yr: the dispatch's bucket also holds the
                # window's share (24 h of 8760) of the 30 MW's, the master
                # charges the full year (both charged it per hour, × 8760)
                fixed_year = 30.0 * 1.0e-6
                fixed_day = fixed_year * 24 / 8760
                @test elz_m + fixed_day ≈
                      tres * value(dmodel.ext[:cost_expressions][:electrolyzer_cost]) rtol = 1e-6
                @test value(ESFEX.master_fuel_annual_cost(mv, inp, 1)) ≈ fixed_year rtol = 1e-9
                # The day's fuel cost replaces the unit's flat fuel_cost
                gm = sum(value(ps.gen_output[1, 1, t]) for t in 1:H)
                @test value(fc) ≈ sum(value(v) for v in values(mterms)) + elz_m -
                                  tres * 5.0e-5 * gm rtol = 1e-9
                @test value(dmodel.ext[:cost_expressions][:fuel_cost]) ≈ 0.0 atol = 1e-12
            end
        end

        # Node 1: the power system, a gas tank of 10 (may grow by 20) drawn at
        # most 0.5 of its capacity per hour. Node 2: gas with no electricity,
        # a 100 km route to node 1 of 100 units/day that may grow 3-fold.
        # Hydrogen demand at node 1, and an electrolyzer that must be built.
        # Two years of one 24 h day each.
        function fuel_invest_input(; transit = 0.0, day_demand = [50.0])
            # A "year" of length(day_demand) days, each one a day of the master
            D = length(day_demand)
            H = 24 * D
            gas = mkgen("Gas", "Non-renewable", "Gas", [200.0], [50.0], ones(H, 1);
                        nb = 1, H = H)
            elz = ElectrolyzerConfig([0.0], [0.65], [0.65], 50.0, [0.0], [0.0],
                                     [1000.0], [50.0], [1.0], [20.0], 0.1, [20.0])
            gasf = FuelConfig("Gas", 30.0, 0.0, 10.0, 0.0, [0.0, 1.0e6], [10.0, 0.0],
                              [1.0, 0.0], 0.0, [500.0, 10.0], 0.0, 0.0, transit)
            h2 = FuelConfig("Hydrogen", 0.0, 0.0, 33.3, 0.0, [0.0, 0.0], [0.0, 0.0],
                            [0.0, 0.0], 0.0, [0.0, 0.0], 0.0, 0.0, 0.0)
            infra = Dict("Gas" => FuelInfrastructureConfig(100.0, 1.0, 0.5,
                [FuelInvestment(100.0, 20.0, 30.0, 0)], [FuelInvestment(1.0, 300.0, 20.0, 0)]))
            route = TransportRoute("r21", 2, 1, 100.0,
                Dict("Gas" => FuelRouteParams(100.0, 0.1, 0.0)))
            ne_h2 = NonElectricDemandConfig("Industrial", "Hydrogen", [87.6, 0.0], 0.0, ones(12))
            pe = PrimaryEnergyInput(2025, 2025, 2, H, [gasf, h2], infra, [ne_h2], [route],
                Dict(1 => ("Gas", 5.0, 10.0, 0.5)), H, H, 0.05, 1.0e6, "economic_dispatch", Dict{String, Any}(), nothing,
                Dict{Int, Vector{Float64}}(), 1.0e6, 1, 0)
            return MasterProblemInput(years = [2025, 2026], network = single_bus(),
                generators = [gas], batteries = BatteryConfig[],
                base_demand = reshape(repeat(repeat(Float64.(day_demand); inner = 24), 2),
                                      2H, 1),
                target_re_penetration = 0.0,
                initial_re_penetration = 0.0, representative_days_per_year = D,
                min_day_separation = 1, hours_per_year = [H, H],
                verbose = false, primary_energy = MasterFuelInput(pe, [elz]))
        end

        @testset "master builds fuel storage, transport and electrolyzers" begin
            inp = fuel_invest_input()
            model, mv, _ = create_master_problem(inp; use_representative_days = true)
            ESFEX.set_silent(model)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            fi = extract_master_solution(model, mv, inp).fuel_investment
            # A build variable only where there is room: the gas tank of
            # node 1, the gas route, the electrolyzer (per year). Hydrogen
            # has no infrastructure, node 2 no tank, and gas no sector.
            names = name.(all_variables(model))
            n_of(prefix) = count(startswith(prefix), names)
            for y in 1:2
                @test n_of("fuel_storage_inv_y$(y)_") == 1
                @test n_of("fuel_storage_inv_y$(y)_Gas[1]") == 1
                @test n_of("fuel_transport_inv_y$(y)_") == 1
                @test n_of("elz_inv_y$(y)_") == 1
            end
            @test isempty(mv.fuel.storage[1]["Hydrogen"])
            @test isempty(mv.fuel.transport[1]["Hydrogen"])
            @test n_of("pp_ne_short_Hydrogen_Industrial") == 2      # node 1, a day per year
            @test !any(n -> occursin("_Gas_Industrial", n) ||
                            startswith(n, "pp_transport_Hydrogen"), names)
            # Outside every row only the one stand-in fixed at 0, shared by
            # the days, for what node 2 cannot do with gas (no level: no tank)
            @test rowless(model) == ["pe_unused"]
            # The results keep every node and route
            @test length(fi["storage"][1]["Gas"]) == 2
            @test fi["storage"][1]["Gas"][2] == 0.0
            @test fi["storage"][1]["Hydrogen"] == zeros(2)
            @test fi["transport"][1]["Hydrogen"] == zeros(1)
            # 50 MW + the electrolyzer burn gas shipped from node 2: the
            # route grows from 100 units/day to what is burnt
            elz_mw = 0.01 / (13.0 / 1000)                # hydrogen demand / output
            gas_day = (50.0 + elz_mw) * 24 / 5.0
            @test fi["electrolyzer"][1][1][1] ≈ elz_mw rtol = 1e-6
            @test fi["transport"][1]["Gas"][1] ≈ gas_day - 100.0 rtol = 1e-6
            # Tank draw ≤ 0.5 × capacity per hour: the hourly burn needs 2×
            @test fi["storage"][1]["Gas"][1] ≈ 2 * gas_day / 24 - 10.0 rtol = 1e-6
            # Built once, in service both years
            @test fi["storage_capacity"][2]["Gas"][1] ≈ fi["storage"][1]["Gas"][1]
            @test fi["electrolyzer_capacity"][2][1][1] ≈ elz_mw rtol = 1e-6
            # Fixed O&M ($/MW·yr) on the power in service, once per year
            # (it was charged per hour, × hours_per_year)
            for y in 1:2
                @test value(ESFEX.master_fuel_annual_cost(mv, inp, y)) ≈
                      fi["electrolyzer_capacity"][y][1][1] rtol = 1e-6
            end

            # Benders reaches the same plan (the cuts carry the fuel capacities)
            br = run_benders_decomposition(inp; max_iterations = 60, tolerance = 1e-6,
                                           verbose_benders = false)
            @test br.objective ≈ objective_value(model) rtol = 1e-6
            bf = br.solution.fuel_investment
            @test bf["storage_capacity"][1]["Gas"][1] ≈ fi["storage_capacity"][1]["Gas"][1] rtol = 1e-4
            @test bf["transport_capacity"][1]["Gas"][1] ≈ fi["transport_capacity"][1]["Gas"][1] rtol = 1e-4
            @test bf["electrolyzer_capacity"][1][1][1] ≈ elz_mw rtol = 1e-4
            # The fuel builds count in the year's investment total (they
            # were left out); no other build in this case
            res = extract_master_solution(model, mv, inp)
            @test res.total_investment_by_year[1] > 0
            @test sum(res.total_investment_by_year) ≈
                  sum(value(v) * c for (_, v, c, _) in ESFEX.master_fuel_investment_terms(mv, inp)) rtol = 1e-9
            # Each year's operating cost is reported (it was always 0):
            # with the investment and the annual asset costs it makes up
            # the objective (no slack here)
            ops = res.total_operational_cost_by_year
            @test all(ops .> 0)
            npv = value(ESFEX.build_investment_cost_expression(mv, inp))
            for y in 1:2
                df = 1.0 / (1.0 + inp.discount_rate)^(y - 1)
                npv += df * (value(ESFEX.build_annual_asset_cost(mv, inp, y)) + ops[y])
            end
            @test npv ≈ objective_value(model) rtol = 1e-9
            # Benders reports its subproblems' cost for the same plan
            @test br.solution.total_operational_cost_by_year ≈ ops rtol = 1e-4

            # A route transit delay changes nothing in the cyclic day: the
            # shipments of the day's last steps used to arrive after its end
            # (paid for, never delivered), so the master bought a fuel
            # shortfall or over-sized the route.
            for transit in (0.25, 1.0)
                tinp = fuel_invest_input(; transit = transit)
                tm, tv, _ = create_master_problem(tinp; use_representative_days = true)
                ESFEX.set_silent(tm)
                optimize!(tm)
                @test string(termination_status(tm)) == "OPTIMAL"
                @test objective_value(tm) ≈ objective_value(model) rtol = 1e-6
                tfi = extract_master_solution(tm, tv, tinp).fuel_investment
                @test tfi["transport"][1]["Gas"][1] ≈ fi["transport"][1]["Gas"][1] rtol = 1e-6
                pv, _ = tm.ext[:master_fuel_last_day]
                @test sum(value.(pv.fuel_loss_of_supply_hourly["Gas"])) ≈ 0.0 atol = 1e-6
            end
        end

        @testset "Benders: each day's fuel block, several days a year" begin
            # The case above with three days a year of different demand. A
            # day's fuel block is the day's own (a cyclic day: no tank level
            # or quota passes to the next), so the days' subproblems plan the
            # tank, the route and the electrolyzer of the monolithic master,
            # which the day that burns most sizes.
            inp = fuel_invest_input(; day_demand = [50.0, 60.0, 30.0])
            @test sort(ESFEX.benders_rep_days(inp)[1]) == [1, 25, 49]
            model, mv, _ = create_master_problem(inp; use_representative_days = true)
            ESFEX.set_silent(model)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            res = extract_master_solution(model, mv, inp)
            fi = res.fuel_investment
            # The 60 MW day and the electrolyzer set the route and the tank
            elz_mw = 0.01 / (13.0 / 1000)
            gas_day = (60.0 + elz_mw) * 24 / 5.0
            @test fi["electrolyzer"][1][1][1] ≈ elz_mw rtol = 1e-6
            @test fi["transport"][1]["Gas"][1] ≈ gas_day - 100.0 rtol = 1e-6
            @test fi["storage"][1]["Gas"][1] ≈ 2 * gas_day / 24 - 10.0 rtol = 1e-6
            br = run_benders_decomposition(inp; max_iterations = 60, tolerance = 1e-7,
                                           verbose_benders = false)
            @test br.converged
            @test br.objective ≈ objective_value(model) rtol = 1e-6
            bf = br.solution.fuel_investment
            @test bf["storage_capacity"][1]["Gas"][1] ≈ fi["storage_capacity"][1]["Gas"][1] rtol = 1e-4
            @test bf["transport_capacity"][1]["Gas"][1] ≈ fi["transport_capacity"][1]["Gas"][1] rtol = 1e-4
            @test bf["electrolyzer_capacity"][1][1][1] ≈ fi["electrolyzer_capacity"][1][1][1] rtol = 1e-4
            @test br.solution.total_operational_cost_by_year ≈
                  res.total_operational_cost_by_year rtol = 1e-4
        end

        @testset "fuel storage, transport and electrolyzers take their lead time" begin
            # The case above with a year of construction for all three
            base = fuel_invest_input()
            function slow(; storage = 1, transport = 1, electrolyzer = 1)
                mf = base.primary_energy
                late(sites, years) = [ESFEX.with_fields(s; lead_time = years) for s in sites]
                infra = Dict(f => ESFEX.with_fields(c; storage = late(c.storage, storage),
                                                    transport = late(c.transport, transport))
                             for (f, c) in mf.pe.infrastructure)
                return ESFEX.with_fields(base; primary_energy = MasterFuelInput(
                    ESFEX.with_fields(mf.pe; infrastructure = infra),
                    [ESFEX.with_fields(e; lead_time = electrolyzer) for e in mf.electrolyzers]))
            end
            function solved(inp)
                m, v, _ = create_master_problem(inp; use_representative_days = true)
                ESFEX.set_silent(m)
                optimize!(m)
                @test string(termination_status(m)) == "OPTIMAL"
                return m, v, extract_master_solution(m, v, inp)
            end
            builds(res, kind, key, y) = res.fuel_investment[kind][y][key][1]
            _, _, r0 = solved(base)
            inp = slow()
            m1, v1, r1 = solved(inp)
            n_of(prefix) = count(startswith(prefix), name.(all_variables(m1)))
            for (kind, key, prefix) in (("storage", "Gas", "fuel_storage_inv_"),
                                        ("transport", "Gas", "fuel_transport_inv_"),
                                        ("electrolyzer", 1, "elz_inv_"))
                @test n_of(prefix * "y1_") == 0 && n_of(prefix * "y2_") == 1
                @test builds(r1, kind, key, 1) == 0.0
                @test builds(r1, kind, key, 2) ≈ builds(r0, kind, key, 1) rtol = 1e-6
                @test builds(r1, kind * "_capacity", key, 1) == 0.0
                @test builds(r1, kind * "_capacity", key, 2) ≈ builds(r1, kind, key, 2)
            end
            # Paid in the first year, with a year's interest in the annuity
            @test r1.total_investment_by_year[1] ≈ r0.total_investment_by_year[1] rtol = 1e-6
            @test r1.total_investment_by_year[2] ≈ 0.0 atol = 1e-6
            @test r1.annuity_cost_by_year ≈
                  [0.0, 1.05 * r0.annuity_cost_by_year[2]] rtol = 1e-6
            @test last.(ESFEX.construction_times(inp)) == [1, 1, 1]
            report = ESFEX.log_solution_summary(r1, inp)
            @test occursin("Storage of Gas", report) && occursin("Routes of Gas", report)
            @test_throws ErrorException run_benders_decomposition(inp)
            # Never within the horizon: no variable and no row of them
            m2, _, r2 = solved(slow(storage = 2, transport = 2, electrolyzer = 2))
            @test !any(n -> occursin("_inv_", n), name.(all_variables(m2)))
            @test all(iszero, r2.total_investment_by_year)
            # A myopic year: from the second year of the run on
            myopic(before) = ESFEX.with_fields(slow(); years = [2025 + before],
                base_demand = base.base_demand[1:24, :], hours_per_year = [24],
                years_before = before)
            m3, _, _ = solved(myopic(0))
            @test !any(n -> occursin("_inv_", n), name.(all_variables(m3)))
            _, _, r4 = solved(myopic(1))
            for (kind, key) in (("storage", "Gas"), ("transport", "Gas"), ("electrolyzer", 1))
                @test builds(r4, kind, key, 1) ≈ builds(r1, kind, key, 2) rtol = 1e-6
            end
            @test r4.total_investment_before ≈ r1.total_investment_by_year[1:1] rtol = 1e-6
        end

        @testset "each tank and route has its own cost, limit and lead time" begin
            # The case above, with a tank that may be built at node 2, where
            # there is none, and takes a year. One set of numbers per fuel
            # served every node and route.
            base = fuel_invest_input()
            pe = base.primary_energy.pe
            gas = ESFEX.with_fields(pe.infrastructure["Gas"]; storage = [
                FuelInvestment(100.0, 20.0, 30.0, 0), FuelInvestment(7.0, 5.0, 10.0, 1)])
            case(infra) = ESFEX.with_fields(base; primary_energy = MasterFuelInput(
                ESFEX.with_fields(pe; infrastructure = Dict("Gas" => infra)),
                base.primary_energy.electrolyzers))
            inp = case(gas)
            m, v, _ = create_master_problem(inp; use_representative_days = true)
            ESFEX.set_silent(m)
            @test sort!(collect(keys(v.fuel.storage[1]["Gas"]))) == [1]
            @test sort!(collect(keys(v.fuel.storage[2]["Gas"]))) == [1, 2]
            near, far = v.fuel.storage[2]["Gas"][1], v.fuel.storage[2]["Gas"][2]
            @test ESFEX.JuMP.upper_bound.((near, far)) == (20.0, 5.0)
            terms = Dict(name(x) => (c, life, lead) for (_, x, c, life, lead) in
                         ESFEX.master_fuel_investment_terms(v, inp))
            @test terms[name(near)] == (100.0, 30.0, 0) && terms[name(far)] == (7.0, 10.0, 1)
            @test ESFEX.construction_times(inp) == [("storage of Gas", 1)]
            # What is built at node 2 stores there
            pv, _ = m.ext[:master_fuel_last_day]
            fix(far, 5.0; force = true)
            ESFEX.@objective(m, Max, 1.0 * pv.fuel_storage_level_hourly["Gas"][2, 5])
            optimize!(m)
            @test objective_value(m) ≈ 5.0 rtol = 1e-6
            # Without data nothing is built
            m0, v0, _ = create_master_problem(case(FuelInfrastructureConfig(100.0, 1.0, 0.5));
                                              use_representative_days = true)
            @test isempty(v0.fuel.storage[1]["Gas"]) && isempty(v0.fuel.transport[1]["Gas"])
        end

        @testset "master's fuel block only where each fuel can be" begin
            # Two one-bus nodes, no line: a gas unit at node 1, a gas
            # candidate that may be built only at node 2, and diesel that
            # nothing holds, ships or burns. Each day's fuel block used to
            # have every fuel at every node and every unit's fuel at every
            # node, with candidate coupling rows at nodes without a site.
            # No node has a tank, but each starts its tank half full, as the
            # runner sets it: a share of no tank, which counted as a tank
            # (a level and its limits at every node, in the dispatch too).
            H = 24
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "slack", "mixed", 1.0)]
            net = NetworkConfig(2, 2, buses, [1, 2], zeros(2, 2), zeros(2, 2), 100.0,
                0.4, 220.0, 0.5, 1, [0.0, 0.0], [0.0, 0.0], TransmissionLineData[],
                TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0, 0.0], [0.0, 0.0],
                        ones(H, 2); nb = 2, H = H)
            o = [0.0, 0.0]
            gt = TechnologyConfig("GT", "Non-renewable", "Gas", [1.0, 1.0], [0.0, 100.0],
                                  ones(H, 2), [1.0, 1.0], [1.0, 1.0], [1.0, 1.0], [1.0, 1.0],
                                  o, o, o, o, o, o, o, o, [25.0, 25.0], o, o, 50.0, "AC",
                                  false, [1.0, 1.0])
            fuel(name, price) = FuelConfig(name, price, 0.0, 10.0, 0.0, [1.0e6, 1.0e6],
                                           o, [0.5, 0.5], 0.0, o, 0.0, 0.0, 0.0)
            function solve_master(fuels)
                pe = PrimaryEnergyInput(2025, 2025, 2, H, fuels,
                    Dict{String, FuelInfrastructureConfig}(), NonElectricDemandConfig[],
                    TransportRoute[],
                    Dict(1 => ("Gas", 5.0, 10.0, 0.5), 2 => ("Gas", 5.0, 10.0, 0.5)),
                    H, H, 0.05, 1.0e6, "economic_dispatch", Dict{String, Any}(), nothing,
                    Dict{Int, Vector{Float64}}(), 1.0e6, 1, 0)
                inp = MasterProblemInput(years = [2025], network = net, generators = [gas],
                    batteries = BatteryConfig[], technologies = [gt],
                    base_demand = repeat([50.0 30.0], H), target_re_penetration = 0.0,
                    initial_re_penetration = 0.0, representative_days_per_year = 1,
                    min_day_separation = 1, hours_per_year = [H],
                    reserve_static_default_ratio = 0.0, loss_of_load_penalty = 1.0e4,
                    verbose = false, primary_energy = MasterFuelInput(pe, ElectrolyzerConfig[]))
                model, mv, _ = create_master_problem(inp; use_representative_days = true)
                ESFEX.set_silent(model)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                return model, mv, inp
            end
            model, mv, inp = solve_master([fuel("Gas", 30.0), fuel("Diesel", 50.0)])
            names = name.(all_variables(model))
            rows = name.(all_constraints(model; include_variable_in_set_constraints = false))
            pv, _ = model.ext[:master_fuel_last_day]
            @test pv.nodes.reach["Diesel"] == [false, false]
            @test pv.nodes.uses["Gas"] == [true, true]      # the unit, the candidate's site
            @test pv.nodes.holds["Gas"] == [false, false]   # no tank
            @test !any(startswith("hr_storage_Gas["), names)
            @test !any(occursin("Diesel"), names)
            @test !any(occursin("Diesel"), rows)
            # The unit's fuel at node 1, the candidate's at node 2
            @test pv.fuel_for_power_hourly[1][2, 1] === pv.unused
            @test pv.fuel_for_power_hourly[2][1, 1] === pv.unused
            @test pv.fuel_for_power_hourly[1][1, 1] !== pv.unused
            @test pv.fuel_for_power_hourly[2][2, 1] !== pv.unused
            @test count(startswith("pe_coupling_tech1_n2_"), rows) == H
            @test !any(startswith("pe_coupling_tech1_n1_"), rows)
            @test count(==("pe_unused"), names) == 1
            # The candidate is built at node 2 and burns node 2's gas
            gas_n2 = sum(value.(pv.fuel_supply_periodic["Gas"][2, :]))
            @test gas_n2 ≈ 30.0 * H / 5.0 rtol = 1e-6
            @test sum(value.(pv.fuel_supply_periodic["Gas"][1, :])) ≈ 50.0 * H / 5.0 rtol = 1e-6
            @test sum(value.(pv.fuel_loss_of_supply_hourly["Gas"])) ≈ 0.0 atol = 1e-6
            # Diesel at no node changes nothing
            m0, _, _ = solve_master([fuel("Gas", 30.0)])
            @test objective_value(model) ≈ objective_value(m0) rtol = 1e-9
            @test length(all_variables(model)) == length(all_variables(m0))
        end

        @testset "no fuel leaves a tank unused" begin
            # Fuel drawn had to cover the fuel used (>=) and a unit's output
            # was at most what its fuel gives (<=): fuel could be drawn, or
            # burnt, for nothing. Both are equalities now.
            H = 24
            function fuel_window(gens, fuel, fuel_map, rated; electrolyzers = ElectrolyzerConfig[],
                                 load = 10.0, due = nothing, nodes = 1,
                                 routes = TransportRoute[])
                input = PowerSystemInput(name = "f", year = 2025, network = single_bus(),
                    generators = gens, batteries = BatteryConfig[],
                    demand = reshape(load isa Number ? fill(load, H) : load, H, 1),
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    electrolyzers = electrolyzers, curtailment_cost = 20.0,
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                pe_in = PrimaryEnergyInput(2025, 2025, nodes, H, [fuel],
                    Dict{String, FuelInfrastructureConfig}(), NonElectricDemandConfig[],
                    routes, fuel_map, 24, 8760, 0.05, 1.0e4, "economic_dispatch",
                    Dict{String, Any}(), nothing, rated)
                due === nothing || (pe_in = ESFEX.with_fields(pe_in; scheduled_arrivals = due))
                pe_vars, temporal, prices = ESFEX.create_primary_energy_model(model, pe_in)
                ESFEX.couple_primary_energy_to_power_system!(model, pe_vars, vars, pe_in;
                    generators = input.generators, electrolyzers = input.electrolyzers)
                terms = ESFEX.get_primary_energy_objective_terms(pe_vars, pe_in, temporal, prices)
                ESFEX.@objective(model, Min, objective_function(model) + sum(values(terms)))
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                return model, vars, pe_vars, pe_in, temporal
            end
            is_equality(model, row) = ESFEX.JuMP.constraint_object(
                constraint_by_name(model, row)).set isa ESFEX.JuMP.MOI.EqualTo

            # 200 MW of sun all day for 50 MW of load, a 100 MW electrolyzer
            # (13 kg per MWh), nobody uses hydrogen. The electrolyzer made
            # 31 t and drew them from the tank into nothing, to spare the
            # curtailment: it makes what the tank holds, and nothing
            # without a tank.
            sun = mkgen("PV", "Renewable", "Sun", [200.0], [0.0], ones(H, 1); nb = 1, H = H)
            elz = ElectrolyzerConfig([100.0], [0.65], [0.65], 50.0, [0.0], [0.0],
                                     [0.0], [0.0], [0.0], [1.0], 0.0, [20.0])
            hydrogen(tank) = FuelConfig("Hydrogen", 0.0, 0.0, 33.3, 0.0, [0.0], [tank], [0.0],
                                        0.0, [0.0], 0.0, 0.0, 0.0)
            no_units = Dict{Int, Tuple{String, Float64, Float64, Float64}}()
            for tank in (5.0, 0.0)
                m, v, pv, _, _ = fuel_window([sun], hydrogen(tank), no_units,
                    Dict{Int, Vector{Float64}}(); electrolyzers = [elz], load = 50.0)
                @test sum(value.(v.electrolyzer_power)) * 13.0 / 1000 ≈ tank atol = 1e-6
                @test value(pv.fuel_storage_level_hourly["Hydrogen"][1, H + 1]) ≈ tank atol = 1e-6
                @test sum(value.(pv.fuel_storage_out_hourly["Hydrogen"])) ≈ 0.0 atol = 1e-6
                @test is_equality(m, "hr_demand_coverage_Hydrogen_1_1")
            end

            # A diesel unit (4.75 MWh per t) serves 10 MW from a full tank
            # of 100 t; 30 t shipped in an earlier window arrive at step 3,
            # when the tank has room for 3 steps of use. The rest was
            # reported as burnt (74.2 t for 50.5 t of electricity): it
            # overflows, the only fuel that leaves the balance.
            dsl = mkgen("DSL", "Non-renewable", "Diesel", [50.0], [0.0], ones(H, 1); nb = 1, H = H)
            diesel = FuelConfig("Diesel", 500.0, 0.0, 11.9, 0.0, [1000.0], [100.0], [1.0], 0.0,
                                [0.0], 0.0, 0.0, 0.0)
            dmap = Dict(1 => ("Diesel", 4.75, 11.9, 0.4))
            due = zeros(1, H); due[1, 3] = 30.0
            m, v, pv, pe_in, temporal = fuel_window([dsl], diesel, dmap, Dict(1 => [50.0]);
                                                    due = Dict("Diesel" => due))
            burnt = sum(value.(pv.fuel_for_power_hourly[1]))
            @test burnt ≈ 240.0 / 4.75 rtol = 1e-9
            @test sum(value.(pv.fuel_storage_out_hourly["Diesel"])) ≈ burnt rtol = 1e-9
            overflow = pv.fuel_arrival_overflow_hourly["Diesel"]
            @test collect(keys(overflow.data)) == [(1, 3)]
            @test value(overflow[1, 3]) ≈ 30.0 - 3 * 10.0 / 4.75 rtol = 1e-9
            # At most what arrives: the bound of the overflow, not a row
            @test constraint_by_name(m, "hr_arrival_overflow_max_Diesel_1_3") === nothing
            @test ESFEX.JuMP.upper_bound(overflow[1, 3]) == 30.0
            @test is_equality(m, "hr_demand_coverage_Diesel_1_1")
            @test is_equality(m, "pe_coupling_gen1_n1_1")
            res = ESFEX.extract_primary_energy_solution(m, pv, pe_in, temporal)
            @test res.total_arrival_overflow["Diesel"] ≈ [30.0 - 3 * 10.0 / 4.75] rtol = 1e-9
            @test ESFEX.scheduled_arrival(pe_in, "Diesel", 1, 3) == 30.0
            @test ESFEX.scheduled_arrival(pe_in, "Diesel", 1, 4) == 0.0
            @test ESFEX.scheduled_arrival(pe_in, "Gas", 1, 3) == 0.0
            # Without a scheduled arrival: no overflow variable, the same fuel burnt
            m0, _, pv0, pe0, t0 = fuel_window([dsl], diesel, dmap, Dict(1 => [50.0]))
            @test isempty(pv0.fuel_arrival_overflow_hourly)
            @test !any(x -> occursin("arrival_overflow", name(x)), all_variables(m0))
            @test sum(value.(pv0.fuel_for_power_hourly[1])) ≈ burnt rtol = 1e-9
            @test isempty(ESFEX.extract_primary_energy_solution(m0, pv0, pe0, t0).total_arrival_overflow)

            # A node without a tank fed by a route, whose unit (5 MWh per
            # unit of gas) serves 10 MW for 12 steps and 30 MW for 12: the
            # route ships what each step burns (fuel_transport_step), so
            # the node buys the 96 units it burns and none is short. The
            # equalities rest on that: shipments at a flat rate would leave
            # the node short of what its dearest hours burn.
            gasu = mkgen("Gas", "Non-renewable", "Gas", [100.0], [0.0], ones(H, 1); nb = 1, H = H)
            gasf = FuelConfig("Gas", 30.0, 0.0, 10.0, 0.0, [0.0, 1.0e6], [0.0, 0.0],
                              [0.0, 0.0], 0.0, [0.0, 0.0], 0.0, 0.0, 0.0)
            r21 = TransportRoute("r21", 2, 1, 100.0, Dict("Gas" => FuelRouteParams(1.0e4, 0.1, 0.0)))
            _, _, pvr, _, _ = fuel_window([gasu], gasf, Dict(1 => ("Gas", 5.0, 10.0, 0.5)),
                Dict(1 => [100.0]); load = vcat(fill(10.0, 12), fill(30.0, 12)),
                nodes = 2, routes = [r21])
            @test sum(value.(pvr.fuel_supply_periodic["Gas"])) ≈ 96.0 rtol = 1e-9
            @test sum(value.(pvr.fuel_for_power_hourly[1])) ≈ 96.0 rtol = 1e-9
            @test sum(value.(pvr.fuel_loss_of_supply_hourly["Gas"])) ≈ 0.0 atol = 1e-6

            # The master's days: the same equalities, also for a candidate
            # technology that burns the fuel
            base = fuel_invest_input()
            o = [0.0]
            gt = TechnologyConfig("GT", "Non-renewable", "Gas", [1.0], [100.0], ones(24, 1),
                                  [1.0], [1.0], [1.0], [1.0], o, o, o, o, o, o, o, o,
                                  [25.0], o, o, 50.0, "AC", false, [1.0])
            pe = ESFEX.with_fields(base.primary_energy.pe; generator_fuel_map =
                Dict(1 => ("Gas", 5.0, 10.0, 0.5), 2 => ("Gas", 5.0, 10.0, 0.5)))
            minp = ESFEX.with_fields(base; technologies = [gt],
                primary_energy = MasterFuelInput(pe, base.primary_energy.electrolyzers))
            mm, _, _ = create_master_problem(minp; use_representative_days = true)
            rows = [c for c in all_constraints(mm; include_variable_in_set_constraints = false)
                    if occursin(r"pe_coupling_(gen|tech)|hr_demand_coverage_", name(c))]
            @test any(c -> occursin("pe_coupling_tech1", name(c)), rows)
            @test any(c -> occursin("pe_coupling_gen1", name(c)), rows)
            @test all(c -> ESFEX.JuMP.constraint_object(c).set isa ESFEX.JuMP.MOI.EqualTo, rows)
            @test !any(x -> occursin("arrival_overflow", name(x)), all_variables(mm))
        end

        @testset "stochastic fuel and electrolyzer multipliers" begin
            function solve_with(m::ScenarioMultipliers)
                inp = fuel_invest_input()
                sin = StochasticMasterInput(inp, [Scenario("s", 1.0, m)], true)
                model, mv, _, _ = ESFEX.create_stochastic_master_problem(sin)
                ESFEX.set_silent(model)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                res = extract_master_solution(model, mv, inp)
                # The expected operating cost per year (one scenario here)
                @test all(res.total_operational_cost_by_year .> 0)
                return objective_value(model), res.fuel_investment
            end
            obj0, fi0 = solve_with(ScenarioMultipliers())
            @test fi0["storage"][1]["Gas"][1] > 1.0
            # Dearer builds are not made (a shortfall costs less)
            _, fi = solve_with(ScenarioMultipliers(fuel_storage_invest_cost = 1.0e5,
                fuel_transport_cost = 1.0e5, electrolyzer_invest_cost = 1.0e5))
            @test fi["storage"][1]["Gas"][1] ≈ 0.0 atol = 1e-6
            @test fi["transport"][1]["Gas"][1] ≈ 0.0 atol = 1e-6
            @test fi["electrolyzer"][1][1][1] ≈ 0.0 atol = 1e-6
            # Operating multipliers raise the cost of the same plan
            for kw in ((fuel_cost = 2.0,), (fuel_import_cost = 2.0,), (fuel_price_growth = 2.0,),
                       (electrolyzer_variable_cost = 2.0,), (electrolyzer_water_cost = 2.0,),
                       (electrolyzer_fixed_cost = 2.0,))
                obj, _ = solve_with(ScenarioMultipliers(; kw...))
                @test obj > obj0 + 1e-9
            end
            # The penalty multiplier cannot make a shortfall cheaper than the
            # fuel (10 × its price and import cost): the route still grows
            # (it used to be replaced by the shortfall altogether)
            _, fi = solve_with(ScenarioMultipliers(penalty_loss_of_fuel_supply = 1.0e-6))
            @test fi["transport"][1]["Gas"][1] > 0.9 * fi0["transport"][1]["Gas"][1]
        end

        @testset "the dispatch builds no fuel infrastructure" begin
            # Fuel storage and routes used to be built in every window that
            # invested; now only the master builds them.
            _, _, _, pe = fuel_case(1)
            infra = Dict("Gas" => FuelInfrastructureConfig(100.0, 1.0, 0.5,
                [FuelInvestment(1.0e-9, 20.0, 30.0, 0)],
                [FuelInvestment(1.0e-9, 300.0, 20.0, 0)]))
            pe2 = ESFEX.with_fields(pe; infrastructure = infra)
            m = ESFEX.solver_model(create_optimizer(solver_name = "highs"))
            vars, _, _ = ESFEX.create_primary_energy_model(m, pe2)
            @test isempty(vars.storage_capacity_investment)
            @test isempty(vars.transport_capacity_investment)
        end
        # ── end M2 ────────────────────────────────────────────────────────────

        @testset "master charges battery maintenance and scales candidate costs" begin
            # One representative day stands for 365: every operating cost of
            # the day enters the objective × 365. The battery maintenance was
            # missing from the master (the dispatch charges it on charge and
            # discharge), and the candidate renewables' curtailment penalty
            # was added once instead of × 365.
            H = 24
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [1.0e-5],
                        ones(H, 1); nb = 1, H = H)
            bat = BatteryConfig("Li1", [40.0], [20.0], [20.0], [0.95], [0.95],
                                [0.0], [1.0], [0.5], [0.0], [0.0], [0.0],
                                [10.0], [0.0], [0.0], 0.0, 100.0, [2.0e-6],
                                [0.0], false, "AC", [0.0], [0.0], [0.0])
            o = [0.0]
            pv = TechnologyConfig("PV", "Renewable", "Sun", [1.0], [50.0], ones(H, 1),
                                  [1.0], [1.0], [1.0], [1.0], o, o, o, o, o, o, o, o,
                                  [25.0], o, o, 50.0, "AC", false, [1.0])
            li = BatteryTechnologyConfig("LiNew", [1.0], [1.0], [10.0], [40.0], 1.0, 8.0,
                                         [0.95], [0.95], o, [15.0], [0.5], [0.0], [1.0],
                                         [3.0e-6], o, [4.0e-6], false, "AC", o, [1.0])
            function master(; use_tsam = false, tres = 1)
                inp = MasterProblemInput(
                    temporal_resolution_hours = tres,
                    years = [2025], network = net, generators = [gas],
                    batteries = [bat], technologies = [pv], battery_technologies = [li],
                    base_demand = fill(50.0, H, 1),
                    target_re_penetration = 0.0, initial_re_penetration = 0.0,
                    representative_days_per_year = 1, min_day_separation = 1,
                    curtailment_cost = 7.0e-6, max_curtailment_ratio = 0.5,
                    use_tsam = use_tsam,
                    tsam_period_start_hours = use_tsam ? [[1]] : Vector{Int}[],
                    tsam_period_weights = use_tsam ? [[365.0]] : Vector{Float64}[],
                    verbose = false)
                model, _, _ = create_master_problem(inp; use_representative_days = true)
                obj = objective_function(model)
                coef(pfx) = coefficient(obj,
                    only(v for v in all_variables(model) if name(v) == pfx))
                return coef
            end
            # (TSAM missed the step length on the curtailment penalty)
            for tsam in (false, true), tres in (1, 2)
                coef = master(use_tsam = tsam, tres = tres)
                k = 365 * tres
                @test coef("op_y1_d1_bat_ch[1,1,1]") ≈ k * 2.0e-6 rtol = 1e-9
                @test coef("op_y1_d1_bat_dch[1,1,1]") ≈ k * 2.0e-6 rtol = 1e-9
                @test coef("bat_tech_ch_y1_d1[1,1,1]") ≈ k * 3.0e-6 rtol = 1e-9
                @test coef("bat_tech_dis_y1_d1[1,1,1]") ≈ k * 7.0e-6 rtol = 1e-9
                # PV output earns back the curtailment it avoids, × 365 × step
                @test coef("tech_out_y1_d1[1,1,1]") ≈ -k * 7.0e-6 rtol = 1e-9
            end
        end

        @testset "master's operation on its days" begin
            # extract_master_operation: per unit and node, the steps of the
            # days the master models, with the days' start, weight and kind.
            # PV is the only renewable and the RE target asks for half the
            # energy, so the master builds it; the battery shifts it.
            H = 24
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [1.0e-5],
                        ones(H, 1); nb = 1, H = H)
            bat = BatteryConfig("Li1", [40.0], [20.0], [20.0], [0.95], [0.95],
                                [0.0], [1.0], [0.5], [0.0], [0.0], [0.0],
                                [10.0], [0.0], [0.0], 0.0, 100.0, [2.0e-6],
                                [0.0], false, "AC", [0.0], [0.0], [0.0])
            o = [0.0]
            sun = reshape([7 <= t <= 18 ? 1.0 : 0.0 for t in 1:H], H, 1)
            pv = TechnologyConfig("PV", "Renewable", "Sun", [1.0], [200.0], sun,
                                  [1.0], [1.0], [1.0], [1.0], o, o, o, o, o, o, o, o,
                                  [25.0], o, o, 50.0, "AC", false, [1.0])
            li = BatteryTechnologyConfig("LiNew", [1.0], [1.0], [10.0], [40.0], 1.0, 8.0,
                                         [0.95], [0.95], o, [15.0], [0.5], [0.0], [1.0],
                                         [3.0e-6], o, [4.0e-6], false, "AC", o, [1.0])
            dem = reshape([40.0 + 20.0 * (12 <= t <= 20) for t in 1:H], H, 1)
            for tsam in (false, true)
                inp = MasterProblemInput(
                    years = [2025], network = net, generators = [gas],
                    batteries = [bat], technologies = [pv], battery_technologies = [li],
                    base_demand = dem,
                    target_re_penetration = 0.5, initial_re_penetration = 0.5,
                    representative_days_per_year = 1, min_day_separation = 1,
                    max_curtailment_ratio = 1.0, reserve_static_default_ratio = 0.0,
                    use_tsam = tsam,
                    tsam_period_start_hours = tsam ? [[1]] : Vector{Int}[],
                    tsam_period_weights = tsam ? [[365.0]] : Vector{Float64}[],
                    verbose = false)
                model, mvars, _ = create_master_problem(inp; use_representative_days = true)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                res = extract_master_solution(model, mvars, inp)
                op = only(ESFEX.extract_master_operation(model, inp))
                @test op.scenario_idx == 0
                @test op.year == 2025
                day = only(op.days)
                @test day.start_hour == 1
                @test day.hours == H
                @test day.weight ≈ 365.0
                @test day.kind == (tsam ? "period" : "representative")
                @test op.demand ≈ permutedims(dem)
                # Every step balances on the single node
                supply = op.generation[1] .+ op.technology_generation[1] .+
                         op.battery_discharge[1] .- op.battery_charge[1] .+
                         op.battery_technology_discharge[1] .-
                         op.battery_technology_charge[1] .+ op.loss_load
                @test supply ≈ op.demand atol = 1e-5
                # PV built and run, curtailment = capacity × availability − output
                cap = res.cumulative_tech_capacity[1][1][1]
                @test cap > 1.0
                @test op.curtailment ≈ cap .* permutedims(sun) .- op.technology_generation[1] atol = 1e-5
                @test all(op.curtailment .>= -1e-6)
                # SOC at the start of each step, each day closed on itself
                bat = only(inp.batteries)
                stored = bat.charge_efficiency[1] .* op.battery_charge[1][1, :] .-
                         op.battery_discharge[1][1, :] ./ bat.discharge_efficiency[1]
                soc = op.battery_soc[1][1, :]
                @test diff(vcat(soc, soc[1])) ≈ stored atol = 1e-5
                @test size(op.battery_technology_soc[1]) == (1, H)
                # No reservoir in this system
                @test isempty(op.reservoir_level)
            end
        end

        @testset "master prices candidate technologies with their offer curve" begin
            # 100 MW of load, 100 MW of diesel at 5e-5 and up to 100 MW of a
            # cheap-to-build gas technology. Its flat fuel_cost is 1e-5, but
            # its offer curve prices the upper half at 1e-4, above diesel, so
            # the dispatch runs only the lower half. The master built the
            # curve and then charged the flat 1e-5 on every MWh. No reserve
            # requirement: its shortfall (1.3e9) swamped the Benders cost
            # differences below.
            H = 24
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            diesel = mkgen("Diesel", "Non-renewable", "Diesel", [100.0], [5.0e-5],
                           ones(H, 1); nb = 1, H = H)
            o = [0.0]
            gas = TechnologyConfig("GasNew", "Non-renewable", "Gas", [1.0e-9], [100.0],
                                   ones(H, 1), [1.0], [1.0], [1.0], [1.0], o, o, o,
                                   [1.0e-5], o, o, o, o, [25.0], o, o, 50.0, "AC",
                                   false, [1.0])
            curve = Dict(1 => Dict(1 => [CostSegment(0.5, 1.0e-5),
                                         CostSegment(0.5, 1.0e-4)]))
            mkinput(curves) = MasterProblemInput(
                years = [2025], network = net, generators = [diesel],
                batteries = BatteryConfig[], technologies = [gas],
                base_demand = fill(100.0, H, 1),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                max_curtailment_ratio = 1.0, tech_cost_curves = curves,
                reserve_static_default_ratio = 0.0, verbose = false)
            function tech_energy(inp)
                model, _, _ = create_master_problem(inp; use_representative_days = true)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                return sum(value(v) for v in all_variables(model)
                           if startswith(name(v), "tech_out_y1_d1["))
            end
            @test tech_energy(mkinput(Dict{Int, Dict{Int, Vector{CostSegment}}}())) ≈
                  24 * 100.0 rtol = 1e-6
            @test tech_energy(mkinput(curve)) ≈ 24 * 50.0 rtol = 1e-6
            # A flat curve (one segment) prices the output at its own price:
            # at 1e-4, above diesel, the gas does not run. A single segment
            # used to be ignored (priced at the flat fuel_cost 1e-5).
            flat = Dict(1 => Dict(1 => [CostSegment(1.0, 1.0e-4)]))
            @test tech_energy(mkinput(flat)) ≈ 0.0 atol = 1e-6
            # Same rule for an existing generator, in the master and the dispatch
            gas_gen = mkgen("Gas", "Non-renewable", "Gas", [100.0], [1.0e-5],
                            ones(H, 1); nb = 1, H = H)
            for curves in (Dict{Int, Dict{Int, Vector{CostSegment}}}(),
                           Dict(2 => Dict(1 => [CostSegment(1.0, 1.0e-4)])))
                ginp = MasterProblemInput(
                    years = [2025], network = net, generators = [diesel, gas_gen],
                    batteries = BatteryConfig[], base_demand = fill(100.0, H, 1),
                    target_re_penetration = 0.0, initial_re_penetration = 0.0,
                    representative_days_per_year = 1, min_day_separation = 1,
                    gen_cost_curves = curves, verbose = false)
                gm, _, _ = create_master_problem(ginp; use_representative_days = true)
                optimize!(gm)
                @test string(termination_status(gm)) == "OPTIMAL"
                gas_mwh = sum(value(v) for v in all_variables(gm)
                              if startswith(name(v), "op_y1_d1_gen[2,"))
                dinput = PowerSystemInput(
                    name = "flat", year = 2025, network = net,
                    generators = [diesel, gas_gen], batteries = BatteryConfig[],
                    demand = fill(100.0, H, 1),
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    gen_cost_curves = curves,
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                dm, dv = create_power_system(dinput)
                optimize!(dm)
                @test string(termination_status(dm)) == "OPTIMAL"
                expected = isempty(curves) ? 24 * 100.0 : 0.0
                @test gas_mwh ≈ expected atol = 1e-6
                @test sum(value.(dv.gen_output[2, 1, :])) ≈ expected atol = 1e-6
            end

            # Benders: the year subproblem is the master's year, so it
            # prices the segments too, and the dual of the copy of the gas
            # capacity (the cut's gradient) is the cost change of one more MW
            # of gas. At 60 MW the two 30 MW segments (1e-5 and 3e-5) both
            # run and displace diesel.
            curve2 = Dict(1 => Dict(1 => [CostSegment(0.5, 1.0e-5),
                                          CostSegment(0.5, 3.0e-5)]))
            inp = mkinput(curve2)
            _, bvars, btargets, _, _ = ESFEX.create_benders_master(inp)
            ysp = ESFEX.create_benders_subproblem(inp, 1, ESFEX.benders_rep_days(inp)[1],
                                                       bvars, btargets)
            gas_copy = only(c for c in ysp.copies if c.key == (:tech, 1, 1, 1))
            @test name(gas_copy.master) == "cap_tech_y1_t1_n1"
            sf = only(ysp.model.ext[:master_days]).scale
            # The model is built once and solved at each capacity
            function sp_solve(cap)
                ESFEX.fix_benders_copies!(ysp, c -> c === gas_copy ? cap : 0.0)
                @test ESFEX.solve_benders_subproblem!(ysp)
                cut = ESFEX.benders_subproblem_cut(ysp)
                grad = sum(π for (v, π) in cut.gradient if v == gas_copy.master; init = 0.0)
                @test cut.intercept + grad * cap ≈ objective_value(ysp.model) rtol = 1e-9
                return objective_value(ysp.model), grad
            end
            q60, grad60 = sp_solve(60.0)
            q61, _ = sp_solve(61.0)
            @test grad60 ≈ q61 - q60 rtol = 1e-6
            # Each MW of gas runs half at 1e-5 and half at 3e-5 and displaces
            # diesel at 5e-5: 3e-5 saved per MWh (the flat 1e-5 would save 4e-5)
            @test grad60 ≈ -24 * sf * 3.0e-5 rtol = 1e-6
            q20, _ = sp_solve(20.0)
            @test q20 - q60 ≈ 40 * 24 * sf * 3.0e-5 rtol = 1e-6
            # Solved again at an earlier capacity: what it gave then
            @test first(sp_solve(60.0)) ≈ q60 rtol = 1e-9
        end

        @testset "CO2 factor is per MWh of fuel" begin
            # 0.2 t per MWh of fuel at 50 % rated efficiency is 0.4 t per MWh
            # of electricity; the factor used to be applied per MWh_e.
            H = 2
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [1.0e-5],
                        ones(H, 1); nb = 1, H = H)
            @test gas.efficiency_rated == [0.5]
            @test ESFEX.co2_per_mwh((node_data = NodeData(), fuel_co2 = Dict("Gas" => 0.2),
                                      network = (bus_to_node = [1],)), gas, 1) ≈ 0.4
            input = PowerSystemInput(
                name = "co2f", year = 2025, network = net, generators = [gas],
                batteries = BatteryConfig[], demand = fill(50.0, H, 1),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                fuel_co2 = Dict("Gas" => 0.2), co2_cost = 1.0e-5,
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            res = extract_solution(model, vars, input)
            # 100 MWh served → 40 t
            @test res.total_co2 ≈ 40.0 rtol = 1e-6
            @test res.cost_breakdown.co2_emission_cost ≈ 40.0 * 1.0e-5 rtol = 1e-6
            @test sum(value.(vars.co2_emissions)) ≈ 40.0 rtol = 1e-6
        end

        @testset "energy terms use the step length (2 h steps)" begin
            H = 2
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            temporal = TemporalConfig(H, 2, H, 0, H, H, 1, 1, 1)

            # CO2 budget: the window's share is 100 t (4 h of 8760 h at
            # 219 000 t/yr). Emissions are MW × 2 h × 1 t/MWh; they used to be
            # summed in MW, letting coal emit 200 t.
            function co2_run(penalty)
                coal = mkgen("Coal", "Non-renewable", "Coal", [100.0], [1.0e-5],
                             ones(H, 1); nb = 1, H = H)
                gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [1.0e-4],
                            ones(H, 1); nb = 1, H = H)
                input = PowerSystemInput(
                    name = "co2", year = 2025, network = net, generators = [coal, gas],
                    batteries = BatteryConfig[], demand = fill(50.0, H, 1),
                    temporal = temporal, fuel_co2 = Dict("Coal" => 0.5),   # / η 0.5 = 1 t/MWh_e
                    co2_budget = 100.0 * 8760 / 4, co2_budget_violation_penalty = penalty,
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                res = extract_solution(model, vars, input)
                return 2.0 * sum(res.gen_output[1, :, :]), res.cost_breakdown.co2_emission_cost
            end
            coal_mwh, _ = co2_run(5e-4)
            @test coal_mwh ≈ 100.0 atol = 1e-6
            # A negligible penalty: coal serves all 200 MWh and pays for the
            # 100 t over budget once, not once per hour of the step.
            coal_mwh, co2_cost = co2_run(1e-9)
            @test coal_mwh ≈ 200.0 atol = 1e-6
            @test co2_cost ≈ 100.0 * 1e-9 rtol = 1e-6

            # EV fleet: 15 MWh on board, 10 MW of driving for one 2 h step with
            # no generation to charge from, so 5 MWh (2.5 MW) goes unserved.
            # The SOC used to move by MW, as if the step were 1 h.
            gen = mkgen("GasCC", "Non-renewable", "Gas", [100.0], [3.0e-5],
                        reshape([0.0, 1.0], H, 1); nb = 1, H = H)
            ev = EVConfig([1000.0], 30.0, 20.0, 0.0, 1.0, 1.0, 0.0, 1.0, 0.5,
                          ones(H, 1), reshape([10.0, 0.0], H, 1), 0.0, 1.0e-3, [15.0])
            input = PowerSystemInput(
                name = "ev2h", year = 2025, network = net, generators = [gen],
                batteries = BatteryConfig[], demand = zeros(H, 1),
                temporal = temporal, ev_config = ev,
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            res = extract_solution(model, vars, input)
            @test sum(res.ev_loss) ≈ 2.5 atol = 1e-6
            @test res.ev_soc[1, 1] ≈ 15.0 atol = 1e-6   # start of each step
            @test res.ev_soc[1, 2] ≈ 0.0 atol = 1e-6

            # Result totals are energy (MWh) and mass (t) over the window:
            # step rates × 2 h. They used to be summed in MW (and t/h), so
            # with 24 h steps the yearly totals came out 24× too small.
            coal = mkgen("Coal", "Non-renewable", "Coal", [40.0], [1.0e-5],
                         ones(H, 1); nb = 1, H = H)
            input = PowerSystemInput(
                name = "tot2h", year = 2025, network = net, generators = [coal],
                batteries = BatteryConfig[], demand = fill(50.0, H, 1),
                temporal = temporal, fuel_co2 = Dict("Coal" => 0.5),   # 1 t/MWh_e
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            res = extract_solution(model, vars, input)
            @test res.total_demand ≈ 200.0 atol = 1e-6       # 50 MW × 2 steps × 2 h
            @test res.total_generation ≈ 160.0 atol = 1e-6
            @test res.load_shed_total ≈ 40.0 atol = 1e-6
            @test res.total_co2 ≈ 160.0 rtol = 1e-6
            # The node array stays a rate (t/h), like the MW arrays.
            @test sum(res.co2_emissions) * 2.0 ≈ res.total_co2 rtol = 1e-6

            solar = mkgen("Solar", "Renewable", "Solar", [100.0], [0.0],
                          ones(H, 1); nb = 1, H = H)
            input = PowerSystemInput(
                name = "curt2h", year = 2025, network = net, generators = [solar],
                batteries = BatteryConfig[], demand = fill(50.0, H, 1),
                temporal = temporal,
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            res = extract_solution(model, vars, input)
            @test res.total_curtailment ≈ 200.0 atol = 1e-6  # 50 MW spilled × 2 × 2 h
            @test res.re_penetration ≈ 1.0 atol = 1e-6
        end

        @testset "one CO2 budget per system" begin
            # Two systems, one node each, no link. Each has a 40 t share of
            # its budget for this 2 h window. System A's overrun is nearly
            # free, so its coal serves all 100 MWh and A pays for 60 t; B's
            # penalty is high, so B burns 40 MWh of coal and the rest is gas.
            # A merged run used to apply one budget and one penalty to both.
            H = 2
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            net2 = NetworkConfig(2, 2, buses, [1, 2], zeros(2, 2), zeros(2, 2),
                                 100.0, 0.4, 220.0, 0.6, 1, [0.0, 0.0], [0.0, 0.0],
                                 TransmissionLineData[], TransformerData[],
                                 ACDCConverterData[], FrequencyConverterData[], 0.1)
            coal = mkgen("Coal", "Non-renewable", "Coal", [100.0, 100.0], [1.0e-5, 1.0e-5],
                         ones(H, 2); nb = 2, H = H)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0, 100.0], [1.0e-4, 1.0e-4],
                        ones(H, 2); nb = 2, H = H)
            budget = 40.0 * 8760 / 2
            input = PowerSystemInput(
                name = "A_B", year = 2025, network = net2, generators = [coal, gas],
                batteries = BatteryConfig[], demand = fill(50.0, H, 2),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                fuel_co2 = Dict("Coal" => 0.5),   # / η 0.5 = 1 t/MWh_e
                co2_budget = 2 * budget, co2_budget_violation_penalty = 5e-4,
                co2_budget_groups = [CO2BudgetGroup("A", [1], budget, 1e-9),
                                     CO2BudgetGroup("B", [2], budget, 5e-4)],
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            res = extract_solution(model, vars, input)
            @test sum(res.gen_output[1, 1, :]) ≈ 100.0 atol = 1e-6
            @test sum(res.gen_output[1, 2, :]) ≈ 40.0 atol = 1e-6
            @test value(vars.co2_budget_violation[1]) ≈ 60.0 atol = 1e-6
            @test value(vars.co2_budget_violation[2]) ≈ 0.0 atol = 1e-6
            @test res.cost_breakdown.co2_emission_cost ≈ 60.0 * 1e-9 rtol = 1e-6
            @test constraint_by_name(model, "CO2_budget_constraint[A]") !== nothing
            @test constraint_by_name(model, "CO2_budget_constraint[B]") !== nothing

            # No budget for B: only A is constrained.
            input_a = PowerSystemInput(
                name = "A_B", year = 2025, network = net2, generators = [coal, gas],
                batteries = BatteryConfig[], demand = fill(50.0, H, 2),
                temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                fuel_co2 = Dict("Coal" => 0.5),
                co2_budget_groups = [CO2BudgetGroup("A", [1], budget, 5e-4),
                                     CO2BudgetGroup("B", [2], Inf, 5e-4)],
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input_a)
            optimize!(model)
            res = extract_solution(model, vars, input_a)
            @test sum(res.gen_output[1, 1, :]) ≈ 40.0 atol = 1e-6
            @test sum(res.gen_output[1, 2, :]) ≈ 100.0 atol = 1e-6
            @test collect(keys(vars.co2_budget_violation)) == [1]
            @test constraint_by_name(model, "CO2_budget_constraint[B]") === nothing
        end

        # ── Master terms behind the stochastic multipliers (#89) ──────────────
        # One representative day stands for 365. Each master term below is
        # checked against the dispatch over the same 24 h: same operation,
        # same cost per day (the master's year cost / 365).
        H24 = 24
        bus1 = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
        net1 = NetworkConfig(1, 1, [bus1], [1], zeros(1, 1), zeros(1, 1),
                             100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                             TransmissionLineData[], TransformerData[],
                             ACDCConverterData[], FrequencyConverterData[], 0.1)
        # One master over one representative day; `mult` runs it as a single
        # stochastic scenario with those multipliers.
        function master1(inp; mult = nothing)
            if mult === nothing
                model, mvars, _ = create_master_problem(inp; use_representative_days = true)
            else
                model, mvars, _, _ = create_stochastic_master_problem(
                    StochasticMasterInput(inp, [Scenario("s", 1.0, mult)], true))
            end
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            return model, mvars
        end
        mvals(model, pfx) = [value(v) for v in all_variables(model) if startswith(name(v), pfx)]

        @testset "master: charge and discharge share the converter" begin
            # The master's days ran both flows of a battery at full power in
            # a step with a surplus (they had the two separate limits only),
            # so the plan counted on disposing of energy the dispatch cannot
            # dispose of. Existing battery and battery technology: one row,
            # charge + discharge within the power in service.
            H = 24
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            sun = [max(0.0, sin(pi * (h - 6) / 12)) for h in 1:H]
            pv = mkgen("PV", "Renewable", "Sun", [150.0], [0.0], reshape(sun, H, 1);
                       nb = 1, H = H)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [50.0], ones(H, 1);
                        nb = 1, H = H)
            bat = BatteryConfig("Li1", [40.0], [20.0], [20.0], [0.95], [0.95],
                                [0.0], [1.0], [0.5], [0.0], [0.0], [0.0],
                                [10.0], [0.0], [0.0], 0.0, 100.0, [0.5],
                                [0.0], false, "AC", [0.0], [1.0], [1.0])
            o = [0.0]
            li = BatteryTechnologyConfig("LiNew", [1.0], [1.0], [10.0], [40.0], 1.0, 8.0,
                                         [0.95], [0.95], o, [15.0], [0.5], [0.0], [1.0],
                                         [0.5], o, [1.0], false, "AC", o, [1.0])
            inp = MasterProblemInput(
                years = [2025], network = net, generators = [pv, gas],
                batteries = [bat], battery_technologies = [li],
                base_demand = fill(60.0, H, 1),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                curtailment_cost = 20.0, verbose = false)
            m, _, _ = create_master_problem(inp; use_representative_days = true)
            optimize!(m)
            @test string(termination_status(m)) == "OPTIMAL"
            val(nm) = value(variable_by_name(m, nm))
            c = [val("op_y1_d1_bat_ch[1,1,$t]") for t in 1:H]
            d = [val("op_y1_d1_bat_dch[1,1,$t]") for t in 1:H]
            @test maximum(c .+ d) <= 20.0 + 1e-6
            @test sum(min.(c, d)) > 1.0          # the surplus still pays for both flows
            # The technology: one row per site and step holds both flows
            rows = [con for (F, S) in list_of_constraint_types(m) if F == AffExpr
                    for con in all_constraints(m, F, S)]
            shared = [con for con in rows if startswith(name(con), "bt_pow_cap_")]
            @test length(shared) == H
            @test !any(con -> startswith(name(con), "bt_dis_cap_") ||
                              startswith(name(con), "bt_ch_cap_"), rows)
            first_row = only(con for con in shared if occursin(r"_ts1(\D|$)", name(con)))
            @test normalized_coefficient(first_row,
                variable_by_name(m, "bat_tech_ch_y1_d1[1,1,1]")) ≈ 1.0
            @test normalized_coefficient(first_row,
                variable_by_name(m, "bat_tech_dis_y1_d1[1,1,1]")) ≈ 1.0
            @test isempty(unconstrained_variables(m))
        end

        @testset "master: a day has no unit status and no RE slack of its own" begin
            # A day of the master had a status variable per unit, bus and
            # step, fixed at 1, and an RE shortfall slack per node and step
            # with its price: neither was in a constraint. A day commits
            # units with its own variables (add_day_commitment!) and the RE
            # target is annual, with its own slack.
            pv = mkgen("PV", "Renewable", "Sun", [40.0], [0.0], ones(H24, 1); nb = 1, H = H24)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [1.0e-4], ones(H24, 1);
                        nb = 1, H = H24)
            inp = MasterProblemInput(years = [2025], network = net1,
                generators = [pv, gas], batteries = BatteryConfig[],
                base_demand = fill(100.0, H24, 1), target_re_penetration = 0.8,
                initial_re_penetration = 0.8, re_target_override = Dict((1, 1) => 0.8),
                representative_days_per_year = 1, min_day_separation = 1,
                reserve_static_default_ratio = 0.15, max_curtailment_ratio = 1.0,
                verbose = false)
            m, v = master1(inp)
            @test length(mvals(m, "op_y1_d1_gen")) == 2 * H24
            @test isempty(mvals(m, "op_y1_d1_gs")) && isempty(mvals(m, "op_y1_d1_fre_loss"))
            @test isempty(unconstrained_variables(m))
            day = only(m.ext[:master_days]).ps_vars
            @test day.gen_status === nothing && day.re_target_shortfall === nothing
            # The annual target keeps its slack: 40 MW short of 80 % all year
            @test value(v.slack_re_target[(0, 1, 1)]) ≈ 40.0 * 8760 rtol = 1e-6
        end

        @testset "master: CO2 budget per year, as the dispatch" begin
            # Coal (1 t/MWh_e) is cheaper than gas; the budget allows 600 t a
            # day. The master had no CO2 budget at all.
            coal = mkgen("Coal", "Non-renewable", "Coal", [100.0], [1.0e-5],
                         ones(H24, 1); nb = 1, H = H24)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [1.0e-4],
                        ones(H24, 1); nb = 1, H = H24)
            budget = 600.0 * 365
            function co2_master(pen; mult = nothing, use_tsam = false)
                inp = MasterProblemInput(
                    years = [2025], network = net1, generators = [coal, gas],
                    batteries = BatteryConfig[], base_demand = fill(50.0, H24, 1),
                    target_re_penetration = 0.0, initial_re_penetration = 0.0,
                    representative_days_per_year = 1, min_day_separation = 1,
                    use_tsam = use_tsam,
                    tsam_period_start_hours = use_tsam ? [[1]] : Vector{Int}[],
                    tsam_period_weights = use_tsam ? [[365.0]] : Vector{Float64}[],
                    fuel_co2 = Dict("Coal" => 0.5),   # / η 0.5 = 1 t/MWh_e
                    co2_budget_groups = [CO2BudgetGroup("A", [1], budget, pen)],
                    verbose = false)
                model, mvars = master1(inp; mult = mult)
                coal_mwh = sum(value(v) for v in all_variables(model)
                               if occursin(r"^op_y1_d\d+_gen\[1,1,", name(v)))
                viol = only(v for (k, v) in mvars.co2_budget_violation)
                return model, coal_mwh, value(viol)
            end
            function co2_dispatch(pen)
                input = PowerSystemInput(
                    name = "co2", year = 2025, network = net1, generators = [coal, gas],
                    batteries = BatteryConfig[], demand = fill(50.0, H24, 1),
                    temporal = TemporalConfig(H24, 1, H24, 0, H24, H24, 1, 1, 1),
                    fuel_co2 = Dict("Coal" => 0.5),
                    co2_budget = budget, co2_budget_violation_penalty = pen,
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                optimize!(model)
                res = extract_solution(model, vars, input)
                return sum(res.gen_output[1, 1, :]), value(vars.co2_budget_violation[1]),
                       res.cost_breakdown.co2_emission_cost
            end
            for tsam in (false, true)
                _, coal_mwh, viol = co2_master(5e-4; use_tsam = tsam)
                @test coal_mwh ≈ 600.0 atol = 1e-6
                @test viol ≈ 0.0 atol = 1e-6
            end
            @test co2_dispatch(5e-4)[1] ≈ 600.0 atol = 1e-6
            # Overrun nearly free: coal serves all 1200 MWh a day; the master
            # pays 365 × the dispatch day's violation, at the same penalty.
            model, coal_mwh, viol = co2_master(1e-9)
            d_coal, d_viol, d_cost = co2_dispatch(1e-9)
            @test coal_mwh ≈ d_coal ≈ 1200.0
            @test viol ≈ 365 * d_viol rtol = 1e-9
            @test d_cost ≈ 600.0 * 1e-9 rtol = 1e-6
            @test coefficient(objective_function(model),
                only(v for v in all_variables(model)
                     if startswith(name(v), "co2_budget_violation"))) ≈ 1e-9
            # penalty_co2_budget_violation scales the penalty
            _, coal_mwh, _ = co2_master(5e-4; mult = ScenarioMultipliers(
                penalty_co2_budget_violation = 1e-6))
            @test coal_mwh ≈ 1200.0 atol = 1e-6
        end

        @testset "master: LP start-ups when the dispatch commits units" begin
            # A 100 MW unit (min 50 %) runs 12 h a day at full power: one
            # start a day in the dispatch's unit commitment. The master had
            # no start-up cost.
            gen = ESFEX.with_fields(
                mkgen("Gas", "Non-renewable", "Gas", [100.0], [1.0e-5],
                      ones(H24, 1); nb = 1, H = H24);
                min_power = [0.5], start_up_cost = [2.0e-3])
            dem = reshape(vcat(zeros(12), fill(100.0, 12)), H24, 1)
            mk(uc) = MasterProblemInput(
                years = [2025], network = net1, generators = [gen],
                batteries = BatteryConfig[], base_demand = dem,
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                unit_commitment = uc, verbose = false)
            m0, _ = master1(mk(false))
            m1, _ = master1(mk(true))
            m3, _ = master1(mk(true); mult = ScenarioMultipliers(gen_start_up_cost = 3.0))
            @test objective_value(m1) - objective_value(m0) ≈ 365 * 2.0e-3 rtol = 1e-6
            @test objective_value(m3) - objective_value(m0) ≈ 3 * 365 * 2.0e-3 rtol = 1e-6
            # A biomass unit is committed like any dispatchable unit: it was
            # exempt as type "Renewable", so the master charged it no start-up
            bio = ESFEX.with_fields(gen; type = "Renewable", fuel = "Biomass")
            mkb(uc) = MasterProblemInput(
                years = [2025], network = net1, generators = [bio],
                batteries = BatteryConfig[], base_demand = dem,
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                unit_commitment = uc, verbose = false)
            b0, _ = master1(mkb(false))
            b1, _ = master1(mkb(true))
            @test objective_value(b1) - objective_value(b0) ≈ 365 * 2.0e-3 rtol = 1e-6
            input = PowerSystemInput(
                name = "uc", year = 2025, network = net1, generators = [gen],
                batteries = BatteryConfig[], demand = dem,
                temporal = TemporalConfig(H24, 1, H24, 0, H24, H24, 1, 1, 1),
                mode = "unit_commitment", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            optimize!(model)
            @test sum(value.(vars.gen_startup)) ≈ 1.0 atol = 1e-6
            res = extract_solution(model, vars, input)
            @test res.cost_breakdown.startup_cost ≈ 2.0e-3 rtol = 1e-6
        end

        @testset "master: converters operate and can be built" begin
            # Gas at bus 1, 50 MW of load at bus 2: a 10 MW line and an AC/DC
            # converter (30 MW, up to 50 MW more) join them. The master had
            # no converter: the 40 MW it carries in the dispatch were missing.
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            line = TransmissionLineData("l1", 1, 2, 10.0, 0.1, 0.0, 0.0, 100.0, 220.0,
                                        1, 50.0, "AC")
            conv(rated) = ACDCConverterData("c1", "VSC", 1, 2, 220.0, 320.0, rated, 0.0,
                1.0, 1.0, 0.0, -50.0, 50.0, 1.0, 0.05, 0.01, 1000.0, 0.0, 2.0, 50.0,
                30, 0, 0.0)
            net(c) = NetworkConfig(2, 2, buses, [1, 2], [0 10.0; 10.0 0], zeros(2, 2),
                100.0, 0.4, 220.0, 0.6, 1, [0.0, 0.0], [0.0, 0.0],
                [line], TransformerData[], c, FrequencyConverterData[], 0.1)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0, 0.0], [10.0, 0.0],
                        ones(H24, 2); nb = 2, H = H24)
            dem = hcat(zeros(H24), fill(50.0, H24))
            inp = MasterProblemInput(
                years = [2025], network = net([conv(30.0)]), generators = [gas],
                batteries = BatteryConfig[], base_demand = dem,
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                loss_model = "none", verbose = false)
            model, mvars = master1(inp)
            res = extract_master_solution(model, mvars, inp)
            @test res.converter_investment[1][("acdc", 1)] ≈ 10.0 atol = 1e-6
            @test sum(mvals(model, "op_y1_d1_ll")) ≈ 0.0 atol = 1e-6
            @test export_solution_to_dict(res, inp)["converter_investment"]["2025"]["c1"] ≈ 10.0
            rect = mvals(model, "acdc_rectify")
            # Same flow and variable cost as the dispatch with the built 40 MW
            input = PowerSystemInput(
                name = "conv", year = 2025, network = net([conv(40.0)]), generators = [gas],
                batteries = BatteryConfig[], demand = dem,
                temporal = TemporalConfig(H24, 1, H24, 0, H24, H24, 1, 1, 1),
                loss_model = "none",
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            dmodel, dvars = create_power_system(input)
            optimize!(dmodel)
            @test value.(dvars.acdc_rectify[1, :]) ≈ rect atol = 1e-6
            # (the dispatch's converter cost term, per step)
            @test value(ESFEX.add_converter_objective_terms(dvars, input)) ≈
                  sum(rect) * 2.0 rtol = 1e-6
            obj = objective_function(model)
            @test coefficient(obj, only(v for v in all_variables(model)
                                        if name(v) == "acdc_rectify_y1_d1[1,1]")) ≈ 365 * 2.0
            # Its annuity over its 30-year life_time, paid in the one year
            @test coefficient(obj, mvars.converter_investment[1][("acdc", 1)]) ≈
                  1000.0 * ESFEX.capital_recovery_factor(inp.discount_rate, 30)
            # converter_invest_cost: a dear converter is not built (load is shed)
            model, mvars = master1(inp; mult = ScenarioMultipliers(converter_invest_cost = 1.0e10))
            @test value(mvars.converter_investment[1][("acdc", 1)]) ≈ 0.0 atol = 1e-6
        end

        @testset "master reservoir builds raise the reservoir's level bounds" begin
            # 50 MW hydro with 25 MWh/h of inflow and a 100 MWh reservoir;
            # no load for 12 h, then 50 MW for 12 h, with diesel at 1e-3 as
            # the alternative. Storing the first half's 300 MWh needs a 300
            # MWh reservoir, empty at the start: the master builds 200. The
            # build used to be charged but never added to the reservoir;
            # then the day started half full, whatever suited it, and 500
            # were built.
            hydro = ESFEX.with_fields(
                mkgen("Hydro", "Renewable", "Water", [50.0], [0.0], ones(H24, 1);
                      nb = 1, H = H24);
                reservoir_capacity = [100.0], reservoir_initial_level = [0.5],
                reservoir_min_level = [0.0], reservoir_max_level = [1.0],
                reservoir_inflow = fill(25.0, H24, 1), reservoir_turbine_efficiency = [1.0],
                reservoir_evaporation_rate = [0.0], reservoir_pump_capacity = [0.0],
                reservoir_pump_efficiency = [1.0], reservoir_spillage_allowed = true,
                reservoir_invest_cost = [1.0e-6], reservoir_invest_max = [1000.0])
            diesel = mkgen("Diesel", "Non-renewable", "Diesel", [100.0], [1.0e-3],
                           ones(H24, 1); nb = 1, H = H24)
            dem = reshape(vcat(zeros(12), fill(50.0, 12)), H24, 1)
            inp = MasterProblemInput(
                years = [2025, 2026], network = net1, generators = [hydro, diesel],
                batteries = BatteryConfig[], base_demand = vcat(dem, dem),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                hours_per_year = [24, 24], verbose = false)
            model, mvars = master1(inp)
            res = extract_master_solution(model, mvars, inp)
            @test res.reservoir_investment[1][1][1] ≈ 200.0 rtol = 1e-6
            # Built once: year 2 already has it
            @test get(res.reservoir_investment[2], 1, [0.0])[1] ≈ 0.0 atol = 1e-6
            @test res.total_investment_by_year[1] ≈ 200.0 * 1.0e-6 rtol = 1e-6
            # Year 2 still has it: the hydro covers all 600 MWh of the load
            @test sum(mvals(model, "op_y2_d1_gen[1,")) ≈ 600.0 rtol = 1e-6
            # The day starts and ends empty
            @test mvals(model, "op_y1_d1_res_level[1,1,1]")[1] ≈ 0.0 atol = 1e-4
            @test mvals(model, "op_y1_d1_res_level[1,1,25]")[1] ≈ 0.0 atol = 1e-4
        end

        @testset "the master chooses the level each reservoir day starts and ends at" begin
            # 50 MW hydro, 300 MWh of storage, 25 MWh/h of inflow: the load
            # of the second half of the day needs the reservoir empty at the
            # start. Whatever reservoir_initial_level says (0.9 used to leave
            # 30 MWh of room, and a level below the minimum no solution), the
            # hydro covers it, and the subproblems of Benders agree.
            diesel = mkgen("Diesel", "Non-renewable", "Diesel", [100.0], [1.0e-3],
                           ones(H24, 1); nb = 1, H = H24)
            for l0 in (0.0, 0.5, 0.9), hmf in (1.0, 0.3)
                hydro = ESFEX.with_fields(
                    mkgen("Hydro", "Renewable", "Water", [50.0], [0.0], ones(H24, 1);
                          nb = 1, H = H24);
                    reservoir_capacity = [400.0], reservoir_initial_level = [l0],
                    reservoir_min_level = [0.25], reservoir_max_level = [1.0],
                    reservoir_inflow = fill(25.0, H24, 1), reservoir_turbine_efficiency = [1.0],
                    reservoir_evaporation_rate = [0.0], reservoir_pump_capacity = [0.0],
                    reservoir_pump_efficiency = [1.0], reservoir_spillage_allowed = true,
                    reservoir_head_min_factor = [hmf])
                inp = MasterProblemInput(
                    years = [2025], network = net1, generators = [hydro, diesel],
                    batteries = BatteryConfig[],
                    base_demand = reshape(vcat(zeros(12), fill(50.0, 12)), H24, 1),
                    target_re_penetration = 0.0, initial_re_penetration = 0.0,
                    representative_days_per_year = 1, min_day_separation = 1,
                    hours_per_year = [24], verbose = false)
                model, _ = master1(inp)
                level = mvals(model, "op_y1_d1_res_level[1,1,")
                @test level[end] ≈ level[1] atol = 1e-4
                @test all(100.0 - 1e-4 .<= level .<= 400.0 + 1e-4)
                hmf == 1.0 && @test sum(mvals(model, "op_y1_d1_gen[2,")) ≈ 0.0 atol = 1e-4
                br = run_benders_decomposition(inp; max_iterations = 60, tolerance = 1e-7,
                                               verbose_benders = false)
                @test br.objective ≈ objective_value(model) rtol = 1e-6 atol = 1e-6
            end
        end

        @testset "TSAM reservoir boundaries and head fraction use the in-service capacity" begin
            # Two chained TSAM periods: day 1 has no load and 600 MWh of
            # inflow, day 2 needs 1200 MWh from the 50 MW hydro. Carrying the
            # 600 MWh across the period boundary needs a 600 MWh reservoir,
            # 500 more than the 100 it has. The boundary levels were bounded
            # by the existing 100 MWh, so the build was useless (none made)
            # and diesel served 500 MWh of day 2.
            hydro(; kw...) = ESFEX.with_fields(
                mkgen("Hydro", "Renewable", "Water", [50.0], [0.0], ones(2 * H24, 1);
                      nb = 1, H = 2 * H24);
                reservoir_capacity = [100.0], reservoir_initial_level = [0.5],
                reservoir_min_level = [0.0], reservoir_max_level = [1.0],
                reservoir_inflow = fill(25.0, 2 * H24, 1), reservoir_turbine_efficiency = [1.0],
                reservoir_evaporation_rate = [0.0], reservoir_pump_capacity = [0.0],
                reservoir_pump_efficiency = [1.0], reservoir_spillage_allowed = true,
                reservoir_invest_cost = [1.0e-6], reservoir_invest_max = [1000.0], kw...)
            diesel = mkgen("Diesel", "Non-renewable", "Diesel", [100.0], [1.0e-3],
                           ones(2 * H24, 1); nb = 1, H = 2 * H24)
            tinp(h) = MasterProblemInput(
                years = [2025], network = net1, generators = [h, diesel],
                batteries = BatteryConfig[],
                base_demand = reshape(vcat(zeros(H24), fill(50.0, H24)), 2 * H24, 1),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                use_tsam = true, tsam_inter_period_linking = true,
                tsam_period_start_hours = [[1, H24 + 1]], tsam_period_weights = [[1.0, 1.0]],
                tsam_day_period = [[1, 2]], hours_per_year = [2 * H24], verbose = false)
            inp = tinp(hydro())
            model, mvars = master1(inp)
            res = extract_master_solution(model, mvars, inp)
            @test res.reservoir_investment[1][1][1] ≈ 500.0 rtol = 1e-6
            @test sum(mvals(model, "op_y1_d2_gen[2,")) ≈ 0.0 atol = 1e-6
            @test value(mvars.inter_period_reservoir[1][(1, 1, 1)]) ≈ 600.0 rtol = 1e-6

            # Head fraction (level - min·cap)/span: its minimum is the
            # in-service minimum level, so the build enters the numerator
            # (the span stays at the existing 80 MWh: linear). With min level
            # 0.2 and head_min_factor 0.3 the 50 MW unit's limit reads
            # gen ≤ 15 + 35·(level - 0.2·(100 + built))/80.
            hinp = tinp(hydro(reservoir_min_level = [0.2], reservoir_head_min_factor = [0.3]))
            hm, _, _ = create_master_problem(hinp; use_representative_days = true)
            built = variable_by_name(hm, "cap_res_y1_g1_b1")   # built up to year 1
            con = first(c for c in all_constraints(hm; include_variable_in_set_constraints = false)
                        if name(c) == "res_head_limit_g1_b1_t1_y1_d1")
            @test ESFEX.JuMP.normalized_coefficient(con, built) ≈ 35.0 * 0.2 / 80.0
            @test ESFEX.JuMP.normalized_rhs(con) ≈ 15.0 - 35.0 * 0.2 * 100.0 / 80.0
        end

        @testset "fuels' price_growth_rate grows the units' fuel_cost by year" begin
            # Gas grows 10 %/year from 2025; diesel's fuel is not in the
            # fuels block (flat). The candidate OCGT burns gas too. The
            # master charged every year the base price.
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [1.0e-4], ones(H24, 1);
                        nb = 1, H = H24)
            diesel = mkgen("Diesel", "Non-renewable", "Diesel", [100.0], [2.0e-4],
                           ones(H24, 1); nb = 1, H = H24)
            o = [0.0]
            ocgt = TechnologyConfig("OCGT", "Non-renewable", "Gas", [1.0], [50.0],
                                    ones(H24, 1), [1.0], [1.0], [1.0], [1.0], o, o, o,
                                    [3.0e-4], o, o, o, o, [25.0], o, o, 50.0, "AC", false, [1.0])
            mk(; years = [2025, 2026], kw...) = MasterProblemInput(;
                years = years, network = net1, generators = [gas, diesel],
                batteries = BatteryConfig[], technologies = [ocgt],
                base_demand = fill(50.0, H24 * length(years), 1),
                hours_per_year = fill(24, length(years)),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                verbose = false, kw...)
            # Objective coefficient of the first variable whose name matches
            function coefs(inp; mult = nothing)
                model = mult === nothing ?
                    create_master_problem(inp; use_representative_days = true)[1] :
                    create_stochastic_master_problem(StochasticMasterInput(
                        inp, [Scenario("s", 1.0, mult)], true))[1]
                obj = objective_function(model)
                return re -> coefficient(obj, first(v for v in all_variables(model)
                                                    if occursin(re, name(v))))
            end
            gas_y(y) = Regex("^op_y$(y)_d\\d+_gen\\[1,1,1\\]")
            diesel_y(y) = Regex("^op_y$(y)_d\\d+_gen\\[2,1,1\\]")
            tech_y(y) = Regex("^tech_out_y$(y)_d\\d+\\[1,1,1\\]")
            growth = Dict("Gas" => 0.1)
            flat = coefs(mk())
            grown = coefs(mk(fuel_price_growth = growth))
            @test grown(gas_y(1)) ≈ flat(gas_y(1)) rtol = 1e-12
            @test grown(gas_y(2)) ≈ 1.1 * flat(gas_y(2)) rtol = 1e-12
            @test grown(diesel_y(2)) ≈ flat(diesel_y(2)) rtol = 1e-12
            @test grown(tech_y(2)) ≈ 1.1 * flat(tech_y(2)) rtol = 1e-12
            # A myopic year's master (one year, 2027) grows from the run's
            # first year, not its own
            flat1 = coefs(mk(years = [2027]))
            grown1 = coefs(mk(years = [2027], fuel_price_growth = growth,
                              fuel_price_base_year = 2025))
            @test grown1(gas_y(1)) ≈ 1.21 * flat1(gas_y(1)) rtol = 1e-12
            @test grown1(tech_y(1)) ≈ 1.21 * flat1(tech_y(1)) rtol = 1e-12
            # A stochastic scenario's fuel_price_growth multiplies the grown
            # price (each counted once)
            sflat = coefs(mk(); mult = ScenarioMultipliers())
            sgrown = coefs(mk(fuel_price_growth = growth);
                           mult = ScenarioMultipliers(fuel_price_growth = 1.05))
            @test sgrown(gas_y(2)) ≈ 1.1 * 1.05 * sflat(gas_y(2)) rtol = 1e-12
            @test sgrown(diesel_y(2)) ≈ 1.05 * sflat(diesel_y(2)) rtol = 1e-12
            @test ESFEX.fuel_price_factor(0.1, 2027, 2025) ≈ 1.21
            # Benders pays the grown price too: its subproblems charged
            # every year the base price. Gas at 2.5
            # times its price in 2026 is dearer than diesel, which then
            # runs at twice the price of the gas of 2025 (no reserve asked:
            # its shortfall would hide the fuel in the cost)
            steep = Dict("Gas" => 1.5)
            fuel_only(; kw...) = mk(; reserve_static_default_ratio = 0.0, kw...)
            objective_of(inp) = objective_value(master1(inp)[1])
            for inp in (fuel_only(fuel_price_growth = steep),
                        fuel_only(years = [2027], fuel_price_growth = steep,
                                  fuel_price_base_year = 2025))
                br = run_benders_decomposition(inp; max_iterations = 40, tolerance = 1e-7,
                                               verbose_benders = false)
                @test br.converged
                @test br.objective ≈ objective_of(inp) rtol = 1e-6
            end
            @test objective_of(fuel_only(fuel_price_growth = steep)) >
                  1.4 * objective_of(fuel_only())
            @test objective_of(fuel_only(years = [2027], fuel_price_growth = steep,
                                         fuel_price_base_year = 2025)) ≈
                  2 * objective_of(fuel_only(years = [2027])) rtol = 1e-9
        end

        @testset "total_investment_by_year counts transmission builds" begin
            # 10 MW line to the load bus: the master adds 40 MW, charged at
            # the dearer end (2e-4 per MW); it was left out of the total.
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            line = TransmissionLineData("l1", 1, 2, 10.0, 0.1, 0.0, 0.0, 100.0, 220.0,
                                        1, 50.0, "AC")
            net = NetworkConfig(2, 2, buses, [1, 2], [0 10.0; 10.0 0], zeros(2, 2),
                100.0, 0.4, 220.0, 0.6, 1, [1.0e-4, 2.0e-4], [100.0, 100.0],
                [line], TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0, 100.0], [1.0e-5, 1.0e-3],
                        ones(H24, 2); nb = 2, H = H24)
            inp = MasterProblemInput(
                years = [2025], network = net, generators = [gas],
                batteries = BatteryConfig[], base_demand = hcat(zeros(H24), fill(50.0, H24)),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                loss_model = "none", verbose = false)
            model, mvars = master1(inp)
            res = extract_master_solution(model, mvars, inp)
            built = maximum(values(res.transfer_investment[1]))
            @test built ≈ 40.0 rtol = 1e-6
            @test res.total_investment_by_year[1] ≈ 40.0 * 2.0e-4 rtol = 1e-6
        end

        @testset "the lines between two nodes share the limit" begin
            # Two nodes joined at two voltages (buses 1-3 and 2-4), each load
            # bus with 40 MW more than its line and no other way in. Each
            # pair of buses could gain the 30 MW of the two nodes.
            bus(k, node) = BusData(k, node, 220.0, 50.0, "AC", k == 1 ? "slack" : "PQ", "mixed", 0.5)
            lines = [TransmissionLineData("l$i$j", i, j, 10.0, 0.1, 0.0, 0.0, 100.0, 220.0, 1,
                                          50.0, "AC") for (i, j) in ((1, 3), (2, 4))]
            joined = zeros(4, 4)
            for (i, j) in ((1, 3), (2, 4))
                joined[i, j] = joined[j, i] = 10.0
            end
            net = NetworkConfig(2, 4, [bus(1, 1), bus(2, 1), bus(3, 2), bus(4, 2)], [1, 1, 2, 2],
                joined, zeros(4, 4), 100.0, 0.4, 220.0, 0.6, 1, fill(1.0e-4, 4), fill(30.0, 4),
                lines, TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
            gas = mkgen("Gas", "Non-renewable", "Gas", fill(100.0, 4),
                        [1.0e-5, 1.0e-5, 1.0e-3, 1.0e-3], ones(H24, 4); nb = 4, H = H24)
            mk(; kw...) = MasterProblemInput(;
                years = [2025, 2026], network = net, generators = [gas], batteries = BatteryConfig[],
                base_demand = repeat(hcat(zeros(H24), fill(100.0, H24)), 2, 1),
                hours_per_year = [24, 24], target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                loss_model = "none", verbose = false, kw...)
            m, v = master1(mk())
            built(v) = sum(value(x) for inv in values(v.transfer_investment) for x in values(inv))
            @test built(v) ≈ 30.0 rtol = 1e-6
            @test constraint_by_name(m, "cumul_trans_nodes_1_2") !== nothing
            @test constraint_by_name(m, "cumul_trans_1_3") === nothing
            # What earlier years of a myopic run built at one voltage counts at the other
            grown = mk(years = [2026], hours_per_year = [24], transfer_built = Dict((4, 2) => 25.0))
            @test ESFEX.corridor_rooms(grown) == [(1, 3, 5.0), (2, 4, 5.0)]
            @test built(last(master1(grown))) ≈ 5.0 rtol = 1e-6
            # Node 1 has no demand: its buses have nothing to shed
            shed = first(m.ext[:master_days]).ps_vars.load_shed
            @test all(==(0.0), shed[1:2, :]) && all(x -> x isa VariableRef, shed[3:4, :])
        end

        @testset "a corridor gains at most transference_invest_max over the horizon" begin
            # The load bus wants 40 MW more than its 10 MW line. The limit
            # (30 MW) bounded each year's build, not their sum, so the
            # corridor could gain 30 MW every year.
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            line = TransmissionLineData("l1", 1, 2, 10.0, 0.1, 0.0, 0.0, 100.0, 220.0,
                                        1, 50.0, "AC")
            net = NetworkConfig(2, 2, buses, [1, 2], [0 10.0; 10.0 0], zeros(2, 2),
                100.0, 0.4, 220.0, 0.6, 1, [1.0e-4, 2.0e-4], [30.0, 30.0],
                [line], TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0, 100.0], [1.0e-5, 1.0e-3],
                        ones(H24, 2); nb = 2, H = H24)
            mk(; years = [2025, 2026, 2027], kw...) = MasterProblemInput(;
                years = years, network = net, generators = [gas],
                batteries = BatteryConfig[],
                base_demand = repeat(hcat(zeros(H24), fill(50.0, H24)), length(years), 1),
                hours_per_year = fill(24, length(years)),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                loss_model = "none", planning_reserve = true, verbose = false, kw...)
            m, v = master1(mk())
            @test sum(value(v.transfer_investment[y][(1, 2)]) for y in 1:3) ≈ 30.0 rtol = 1e-6
            @test constraint_by_name(m, "cumul_trans_1_2") !== nothing
            # A myopic year after earlier years built 25 MW: 5 MW of room left
            m1, v1 = master1(mk(years = [2027], transfer_built = Dict((1, 2) => 25.0)))
            @test value(v1.transfer_investment[1][(1, 2)]) ≈ 5.0 rtol = 1e-6
            @test isempty(ESFEX.corridor_rooms(mk(transfer_built = Dict((2, 1) => 40.0))))

            # A corridor has one investment variable, keyed low→high: it
            # had one per direction, held equal by a symmetry row, each with
            # a capacity state, its definition and a cumulative limit. It
            # exists only where it can be non-zero: not for a line with its
            # room used up, or with none at one of its ends (the smaller
            # room binds).
            corridor_names(model) = vcat(
                [name(x) for x in all_variables(model)
                 if occursin(r"^(trans_inv|cap_trans)_", name(x))],
                [name(c) for c in all_constraints(model; include_variable_in_set_constraints = false)
                 if occursin(r"^(def_cap_trans|trans_sym|cumul_trans)_", name(c))])
            @test sort(corridor_names(m)) == sort(vcat(
                ["trans_inv_y$(y)_1_2" for y in 1:3], ["cap_trans_y$(y)_1_2" for y in 1:3],
                ["def_cap_trans_y$(y)_1_2" for y in 1:3], ["cumul_trans_1_2"]))
            @test all(y -> collect(keys(v.transfer_investment[y])) == [(1, 2)], 1:3)
            # Named in either order, by the helpers and by a custom constraint
            @test ESFEX.corridor_investment(v.transfer_investment[1], 2, 1) ===
                  v.transfer_investment[1][(1, 2)]
            @test ESFEX.transfer_capacity_built(v, 2, 1, 3) == ESFEX.transfer_capacity_built(v, 1, 2, 3)
            term(idx) = ESFEX.resolve_term(v, mk(), "transfer_investment", idx, "c")
            @test term([1, 2, 1]) == term([1, 1, 2]) == 1.0 * v.transfer_investment[1][(1, 2)]
            @test term([1, -1, 2]) == term([1, 1, -1]) == term([1, 2, 1])
            @test term([-1, -1, -1]) == sum(v.transfer_investment[y][(1, 2)] for y in 1:3)
            @test term([1, 1, 1]) == AffExpr(0.0)
            one_end = NetworkConfig(2, 2, buses, [1, 2], [0 10.0; 10.0 0], zeros(2, 2),
                100.0, 0.4, 220.0, 0.6, 1, [1.0e-4, 2.0e-4], [30.0, 0.0],
                [line], TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
            no_room = NetworkConfig(2, 2, buses, [1, 2], [0 10.0; 10.0 0], zeros(2, 2),
                100.0, 0.4, 220.0, 0.6, 1, [1.0e-4, 2.0e-4], [0.0, 0.0],
                [line], TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
            m_end, v_end = master1(mk(network = one_end))
            m_none, v_none = master1(mk(network = no_room))
            m_used, v_used = master1(mk(transfer_built = Dict((1, 2) => 30.0)))
            for (model, mv) in ((m_end, v_end), (m_none, v_none), (m_used, v_used))
                @test isempty(corridor_names(model))
                @test all(isempty, values(mv.transfer_investment))
                @test objective_value(model) ≈ objective_value(m_none) rtol = 1e-9
            end
            both = Set([(1, 2), (2, 1)])
            @test ESFEX.corridor_invest_room(mk(network = one_end), both, 1, 2) == 0.0
            @test ESFEX.corridor_invest_room(mk(), both, 2, 1) == 30.0
            @test ESFEX.corridor_invest_room(mk(), Set{Tuple{Int,Int}}(), 1, 2) == 0.0
            # An inter-system link has a limit and a cost of its own,
            # whatever its two nodes allow
            own(; kw...) = mk(; network = NetworkConfig((f === :corridor_invest ?
                Dict((1, 2) => (7.0, 80.0)) : getfield(mk().network, f)
                for f in fieldnames(NetworkConfig))...), kw...)
            @test ESFEX.corridor_invest_room(own(), both, 1, 2) == 80.0
            @test ESFEX.corridor_invest_room(own(transfer_built = Dict((1, 2) => 50.0)),
                                             both, 2, 1) == 30.0
            @test Set(ESFEX.corridor_cost_terms(Dict((1, 2) => :link, (2, 3) => :line),
                [5.0, 1.0, 2.0], Dict((1, 2) => (3.0, 80.0)))) == Set([(:link, 3.0), (:line, 2.0)])
            # A candidate from a zone: only the zone's end allows investment,
            # and its room is the corridor's, whichever bus the zone is
            candidate(room) = NetworkConfig(2, 2, buses, [1, 2], zeros(2, 2), zeros(2, 2),
                100.0, 0.4, 220.0, 0.6, 1, [1.0e-4, 2.0e-4], room,
                [TransmissionLineData("c", 1, 2, 0.0, 0.1, 0.0, 0.0, 100.0, 220.0, 1, 50.0, "AC")],
                TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
            for room in ([30.0, 0.0], [0.0, 30.0])
                @test ESFEX.corridor_invest_room(mk(network = candidate(room)), both, 1, 2) == 30.0
                @test ESFEX.corridor_invest_room(mk(network = candidate(room)), both, 2, 1) == 30.0
                mc, vc = master1(mk(network = candidate(room)))
                @test sum(value(vc.transfer_investment[y][(1, 2)]) for y in 1:3) ≈ 30.0 rtol = 1e-6
                @test ESFEX.JuMP.upper_bound(vc.transfer_investment[1][(1, 2)]) == 30.0
                # What is built counts for adequacy both ways, as it carries
                # flow both ways (it counted from the investing end only)
                for pair in ("1_2", "2_1")
                    row = constraint_by_name(mc, "cap_import_max_y1_$(pair)")
                    @test row !== nothing &&
                          normalized_coefficient(row, vc.transfer_investment[1][(1, 2)]) == -1.0
                end
            end
        end

        @testset "a candidate corridor is a link until it is built" begin
            # Buses 1, 2, 3 in a row, two 100 MW lines. The cheap unit at
            # bus 1 serves the load at bus 3 through bus 2; bus 3 has a dear
            # unit. A candidate corridor 1-3 of 0 MW was in Kirchhoff's
            # voltage law with its reactance: unbuilt, it carried nothing and
            # held the flows of the path 1-2-3 to a zero sum, so the dear
            # unit served the load; cheap to build, the master built 33 MW
            # of it that nothing needed. As PyPSA-Eur's candidates, it is a
            # link: balance and built capacity, outside the law.
            buses = [BusData(i, i, 220.0, 50.0, "AC", i == 1 ? "slack" : "PQ", "mixed", 1.0)
                     for i in 1:3]
            gas = mkgen("Gas", "Non-renewable", "Gas", [200.0, 0.0, 200.0], [10.0, 0.0, 100.0],
                        ones(H24, 3); nb = 3, H = H24)
            function solve(; cap13 = nothing, inv_cost = 0.0, load = 50.0)
                spec = [("L12", 1, 2, 100.0), ("L23", 2, 3, 100.0)]
                cap13 === nothing || push!(spec, ("L13", 1, 3, cap13))
                lines = [TransmissionLineData(id, i, j, cap, 0.1, 0.0, 0.0, 100.0, 220.0, 1,
                                              50.0, "AC") for (id, i, j, cap) in spec]
                conn = zeros(3, 3)
                for (_, i, j, cap) in spec
                    conn[i, j] = conn[j, i] = cap
                end
                # Investment at buses 1 and 3 only: the corridor 1-3
                inv_max = cap13 === nothing ? zeros(3) : [200.0, 0.0, 200.0]
                net = NetworkConfig(3, 3, buses, [1, 2, 3], conn, zeros(3, 3),
                    100.0, 0.4, 220.0, 0.6, 1, fill(inv_cost, 3), inv_max,
                    lines, TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
                inp = MasterProblemInput(
                    years = [2025], network = net, generators = [gas],
                    batteries = BatteryConfig[],
                    base_demand = hcat(zeros(H24), zeros(H24), fill(load, H24)),
                    target_re_penetration = 0.0, initial_re_penetration = 0.0,
                    representative_days_per_year = 1, min_day_separation = 1,
                    loss_model = "none", verbose = false)
                model, mvars = master1(inp)
                res = extract_master_solution(model, mvars, inp)
                built = isempty(res.transfer_investment[1]) ? 0.0 :
                        maximum(values(res.transfer_investment[1]))
                kvl = count(c -> startswith(name(c), "kvl_"),
                            all_constraints(model, AffExpr, ESFEX.MOI.EqualTo{Float64}))
                return (obj = objective_value(model), built = built, kvl = kvl)
            end
            base = solve()
            # A candidate too dear to build changes nothing
            dear = solve(cap13 = 0.0, inv_cost = 1.0e9)
            @test dear.obj ≈ base.obj rtol = 1e-9
            @test dear.built ≈ 0.0 atol = 1e-6
            @test dear.kvl == 0                       # the existing network has no cycle
            # A cheap one is not built: the two lines carry the 50 MW
            cheap = solve(cap13 = 0.0, inv_cost = 1.0)
            @test cheap.built ≈ 0.0 atol = 1e-6
            @test cheap.obj ≈ base.obj rtol = 1e-9
            # With 150 MW of load the lines carry 100 MW and the corridor
            # gains the other 50 MW (in the law it took two thirds of the
            # flow, 100 MW)
            needed = solve(cap13 = 0.0, inv_cost = 1.0, load = 150.0)
            @test needed.built ≈ 50.0 rtol = 1e-6
            # An existing line that investment reinforces stays in the law:
            # one cycle, one row per hour of the representative day
            existing = solve(cap13 = 20.0, inv_cost = 1.0)
            @test existing.kvl == H24
        end

        @testset "a corridor's build is split among its parallel lines" begin
            # The MW built on a corridor went whole to each of its lines: two
            # parallel 5 MW lines to 50 MW of load gained 20 MW each for the
            # 20 MW built and paid, where one 10 MW line pays for 40 MW. The
            # lines share the build in proportion to their capacity, equally
            # when they have none, as the dispatch receives it.
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0, 100.0], [10.0, 1000.0],
                        ones(H24, 2); nb = 2, H = H24)
            # spec: (capacity MW, reactance p.u.) of each line between the buses
            function net(spec; trafos = TransformerData[])
                lines = [TransmissionLineData("l$k", 1, 2, c, x, 0.0, 0.0, 100.0, 220.0, 1,
                                              50.0, "AC") for (k, (c, x)) in enumerate(spec)]
                tot = sum(first.(spec); init = 0.0)
                NetworkConfig(2, 2, buses, [1, 2], [0 tot; tot 0], zeros(2, 2),
                    100.0, 0.4, 220.0, 0.6, 1, [100.0, 200.0], [100.0, 100.0],
                    lines, trafos, ACDCConverterData[], FrequencyConverterData[], 0.1)
            end
            shares(n) = ESFEX.corridor_build_shares(ESFEX.TransmissionDC(n), n)
            @test shares(net([(5.0, 0.2), (5.0, 0.2)])) ≈ [0.5, 0.5]
            @test shares(net([(2.0, 0.4), (8.0, 0.1)])) ≈ [0.2, 0.8]
            @test shares(net([(0.0, 0.1), (0.0, 0.1)])) ≈ [0.5, 0.5]     # two candidates
            # A transformer beside a line receives nothing; alone, all of it
            trafo = TransformerData("T1", 1, 2, 220.0, 220.0, 10.0, 0.1, 0.0, 0.1, 1.0, 0.0)
            @test shares(net([(10.0, 0.1)]; trafos = [trafo])) ≈ [1.0, 0.0]
            @test shares(net(Tuple{Float64, Float64}[]; trafos = [trafo])) ≈ [1.0]

            function build(spec)
                inp = MasterProblemInput(
                    years = [2025], network = net(spec), generators = [gas],
                    batteries = BatteryConfig[],
                    base_demand = hcat(zeros(H24), fill(50.0, H24)),
                    target_re_penetration = 0.0, initial_re_penetration = 0.0,
                    representative_days_per_year = 1, min_day_separation = 1,
                    loss_model = "none", verbose = false)
                model, mvars = master1(inp)
                res = extract_master_solution(model, mvars, inp)
                return (built = maximum(values(res.transfer_investment[1])),
                        cost = res.total_investment_by_year[1],
                        flows = [maximum(abs, mvals(model, "pf_$(k)_")) for k in eachindex(spec)],
                        obj = objective_value(model))
            end
            one = build([(10.0, 0.1)])
            @test one.built ≈ 40.0 rtol = 1e-6
            # Two lines of half the capacity and twice the reactance are the
            # same corridor: same build, same cost
            two = build([(5.0, 0.2), (5.0, 0.2)])
            @test two.built ≈ 40.0 rtol = 1e-6
            @test two.cost ≈ one.cost rtol = 1e-9
            @test two.obj ≈ one.obj rtol = 1e-9
            @test two.flows ≈ [25.0, 25.0] atol = 1e-6
            # Lines of 2 and 8 MW (reactances 4 to 1) end at 10 and 40 MW
            uneven = build([(2.0, 0.4), (8.0, 0.1)])
            @test uneven.built ≈ 40.0 rtol = 1e-6
            @test uneven.flows ≈ [10.0, 40.0] atol = 1e-6
        end

        @testset "transmission built on a transformer's pair of buses raises its limit" begin
            # Bus 1 (cheap unit) to bus 2 by a 100 MW line, bus 2 to bus 3
            # (50 MW of load, dear unit) by a 10 MVA transformer and no line.
            # Each bus has its node's transmission investment, so the pair
            # 2-3 is a corridor: the master builds on it the 40 MW the
            # transformer lacks, at the line cost of its buses, and the
            # runner raises the transformer's rating by them
            # (add_corridor_builds).
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0),
                     BusData(3, 3, 110.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0, 0.0, 100.0], [10.0, 0.0, 1000.0],
                        ones(H24, 3); nb = 3, H = H24)
            line = TransmissionLineData("L12", 1, 2, 100.0, 0.1, 0.0, 0.0, 100.0, 220.0, 1,
                                        50.0, "AC")
            trafo(name, mva, x = 0.1) = TransformerData(name, 2, 3, 220.0, 110.0, mva, x, 0.0,
                                                        x, 1.0, 0.0)
            net(trafos) = NetworkConfig(3, 3, buses, [1, 2, 3],
                [0.0 100.0 0.0; 100.0 0.0 0.0; 0.0 0.0 0.0], zeros(3, 3),
                100.0, 0.4, 220.0, 0.6, 1, [100.0, 100.0, 100.0], [0.0, 100.0, 100.0],
                [line], trafos, ACDCConverterData[], FrequencyConverterData[], 0.1)
            function build(trafos)
                inp = MasterProblemInput(
                    years = [2025], network = net(trafos), generators = [gas],
                    batteries = BatteryConfig[],
                    base_demand = hcat(zeros(H24), zeros(H24), fill(50.0, H24)),
                    target_re_penetration = 0.0, initial_re_penetration = 0.0,
                    representative_days_per_year = 1, min_day_separation = 1,
                    loss_model = "none", verbose = false)
                model, mvars = master1(inp)
                res = extract_master_solution(model, mvars, inp)
                return (built = res.transfer_investment[1],
                        cost = res.total_investment_by_year[1],
                        flows = [maximum(abs, mvals(model, "pf_$(k)_"))
                                 for k in 2:(1 + length(trafos))])
            end
            one = build([trafo("T1", 10.0)])
            @test one.built[(2, 3)] ≈ 40.0 rtol = 1e-6
            @test get(one.built, (1, 2), 0.0) ≈ 0.0 atol = 1e-6     # the line has room
            @test one.cost ≈ 40.0 * 100.0 rtol = 1e-6
            @test one.flows ≈ [50.0] atol = 1e-6
            # Two transformers of 4 and 6 MVA (reactances 3 to 2, so the flow
            # divides 2 to 3) share the same 40 MW by rating
            pair = [trafo("T1", 4.0, 0.15), trafo("T2", 6.0, 0.1)]
            two = build(pair)
            @test two.built[(2, 3)] ≈ 40.0 rtol = 1e-6
            @test two.flows ≈ [20.0, 30.0] atol = 1e-6
            @test ESFEX.corridor_build_shares(ESFEX.TransmissionDC(net(pair)), net(pair)) ≈
                  [1.0, 0.4, 0.6]
        end

        @testset "the master's network is the dispatch's, with or without line data" begin
            # The master built its DC network only when the network had line
            # data; the dispatch builds it for every network of more than one
            # bus. Two buses joined by a transformer alone, or by the
            # adjacency matrix alone, were two islands in the plan: the dear
            # unit at bus 2 served all its load (or it was shed), and the
            # dispatch then served it through the branch.
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 110.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0, 100.0], [10.0, 1000.0],
                        ones(H24, 2); nb = 2, H = H24)
            trafo = TransformerData("T1", 1, 2, 220.0, 110.0, 30.0, 0.1, 0.0, 0.1, 1.0, 0.0)
            net(; conn = zeros(2, 2), trafos = TransformerData[], tmax = [0.0, 0.0]) =
                NetworkConfig(2, 2, buses, [1, 2], conn, zeros(2, 2),
                    100.0, 0.4, 220.0, 0.6, 1, [100.0, 100.0], tmax,
                    TransmissionLineData[], trafos, ACDCConverterData[],
                    FrequencyConverterData[], 0.1)
            function plan(network)
                inp = MasterProblemInput(
                    years = [2025], network = network, generators = [gas],
                    batteries = BatteryConfig[],
                    base_demand = hcat(zeros(H24), fill(50.0, H24)),
                    target_re_penetration = 0.0, initial_re_penetration = 0.0,
                    representative_days_per_year = 1, min_day_separation = 1,
                    loss_model = "none", verbose = false)
                model, mvars = master1(inp)
                res = extract_master_solution(model, mvars, inp)
                # Benders' subproblems follow the same rule: same cost
                br = run_benders_decomposition(inp; max_iterations = 30, tolerance = 1e-7,
                                               verbose_benders = false)
                @test br.objective ≈ objective_value(model) rtol = 1e-6
                return (flow = maximum(abs, mvals(model, "pf_1_"); init = 0.0),
                        built = get(res.transfer_investment[1], (1, 2), 0.0),
                        obj = objective_value(model))
            end
            @test ESFEX.has_dc_network(net())
            # No branch: two islands, the dear unit serves the 50 MW
            island = plan(net())
            @test island.flow == 0.0
            # A 30 MVA transformer and no line: 30 MW from the cheap unit
            through = plan(net(trafos = [trafo]))
            @test through.flow ≈ 30.0 atol = 1e-6
            @test island.obj - through.obj ≈ 30.0 * (1000.0 - 10.0) * 8760 rtol = 1e-6
            # The same, with transmission investment at the buses: the pair
            # is a corridor and gains the 20 MW the transformer lacks
            built = plan(net(trafos = [trafo], tmax = [100.0, 100.0]))
            @test built.built ≈ 20.0 rtol = 1e-6
            @test built.flow ≈ 50.0 atol = 1e-6
            # 30 MW in the adjacency matrix and no line data: a link, as in
            # the dispatch (TransmissionDC)
            adjacency = plan(net(conn = [0.0 30.0; 30.0 0.0]))
            @test adjacency.flow ≈ 30.0 atol = 1e-6
            @test adjacency.obj ≈ through.obj rtol = 1e-9
        end

        @testset "adequacy counts every branch between two nodes" begin
            # The import limit of the adequacy rows was read from the
            # adjacency matrix, which holds the lines only. A 100 MVA
            # transformer between two nodes carried node 2's 50 MW in the
            # plan's days and counted for nothing at its peak: the node paid
            # the shortfall (peak × margin), or the plan built that much
            # transfer capacity on a transformer with room to spare.
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 110.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            gas = mkgen("Gas", "Non-renewable", "Gas", [200.0, 0.0], [10.0, 0.0],
                        ones(H24, 2); nb = 2, H = H24)
            trafo = TransformerData("T1", 1, 2, 220.0, 110.0, 100.0, 0.1, 0.0, 0.1, 1.0, 0.0)
            direct(mw) = TransmissionLineData("L12", 1, 2, mw, 0.1, 0.0, 0.0, 100.0, 220.0, 1,
                                            50.0, "AC")
            link(mw) = [0.0 mw; mw 0.0]
            net(; conn = zeros(2, 2), lines = TransmissionLineData[],
                trafos = TransformerData[], tmax = [0.0, 0.0]) =
                NetworkConfig(2, 2, buses, [1, 2], conn, zeros(2, 2),
                    100.0, 0.4, 220.0, 0.6, 1, [100.0, 100.0], tmax,
                    lines, trafos, ACDCConverterData[], FrequencyConverterData[], 0.1)
            function plan(network)
                inp = MasterProblemInput(
                    years = [2025], network = network, generators = [gas],
                    batteries = BatteryConfig[],
                    base_demand = hcat(zeros(H24), fill(50.0, H24)),
                    target_re_penetration = 0.0, initial_re_penetration = 0.0,
                    representative_days_per_year = 1, min_day_separation = 1,
                    loss_model = "none", planning_reserve = true, verbose = false)
                model, mvars = master1(inp)
                res = extract_master_solution(model, mvars, inp)
                return (short = sum(value, values(mvars.slack_capacity)),
                        built = get(res.transfer_investment[1], (1, 2), 0.0),
                        limit = ESFEX.normalized_rhs(
                            constraint_by_name(model, "cap_import_max_y1_1_2")),
                        shed = sum(mvals(model, "op_y1_d1_ll"); init = 0.0))
            end
            # A transformer and no line
            through = plan(net(trafos = [trafo]))
            @test through.limit ≈ 100.0
            @test through.short ≈ 0.0 atol = 1e-6
            @test through.shed ≈ 0.0 atol = 1e-6
            # The same pair as a corridor: nothing to build
            corridor = plan(net(trafos = [trafo], tmax = [100.0, 100.0]))
            @test corridor.limit ≈ 100.0
            @test corridor.built ≈ 0.0 atol = 1e-6
            @test corridor.short ≈ 0.0 atol = 1e-6
            # A 30 MW line beside the transformer: both count
            beside = net(conn = link(30.0), lines = [direct(30.0)], trafos = [trafo])
            @test ESFEX.corridor_capacities(beside) == Dict((1, 2) => 130.0)
            both = plan(beside)
            @test both.limit ≈ 130.0
            @test both.short ≈ 0.0 atol = 1e-6
            # Lines alone, with line data or as the adjacency matrix: as before
            @test plan(net(conn = link(100.0), lines = [direct(100.0)])).limit ≈ 100.0
            @test plan(net(conn = link(100.0))).limit ≈ 100.0
            # One bus: no pair
            @test isempty(ESFEX.corridor_capacities(net1))
        end

        @testset "build limits hold on the capacity in service" begin
            # Sets of builds in service together (a build retires at age
            # life_time); a set within the next one adds no row
            @test ESFEX.in_service_build_sets([1, 2, 3, 4], 2) == [[1, 2], [2, 3], [3, 4]]
            @test ESFEX.in_service_build_sets([1, 2, 3, 4], 10) == [[1, 2, 3, 4]]
            @test ESFEX.in_service_build_sets([1, 3], 0) == [[1, 3]]
            # A cheap technology of 2-year life, at most 30 MW, against dear
            # gas: the year-1 build retires in year 3 and frees its room, so
            # year 3 builds 30 MW again. The limit counted every build of the
            # horizon, retired or not (GenX and PyPSA-Eur free the room).
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [1.0e-3], ones(H24, 1);
                        nb = 1, H = H24)
            o = [0.0]
            cheap = TechnologyConfig("Cheap", "Non-renewable", "Gas", [1.0e-4], [30.0],
                ones(H24, 1), [1.0], [1.0], [1.0], [1.0], o, o, o, [1.0e-6], o, o, o, o,
                [2.0], o, o, 50.0, "AC", false, [1.0])
            inp = MasterProblemInput(years = collect(2025:2028), network = net1,
                generators = [gas], batteries = BatteryConfig[], technologies = [cheap],
                base_demand = fill(30.0, H24 * 4, 1), hours_per_year = fill(24, 4),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                reserve_margin = 0.0, reserve_static_default_ratio = 0.0, verbose = false)
            m, v = master1(inp)
            @test value(v.tech_investment[1][1][1]) ≈ 30.0 rtol = 1e-6
            @test value(v.tech_investment[3][1][1]) ≈ 30.0 rtol = 1e-6
            @test constraint_by_name(m, "cumul_tech_t1_n1_y2") !== nothing
            @test constraint_by_name(m, "cumul_tech_t1_n1") !== nothing
        end

        @testset "candidates are decided per node; its buses take fixed shares" begin
            # Node 1: two load buses (3/4 and 1/4 of its demand) and a
            # connection bus. Node 2: two connection buses, no demand. Node 3:
            # no room for the candidate.
            sbus(i, node, role, f) = BusData(i, node, 220.0, 50.0, "AC",
                                             i == 1 ? "slack" : "PQ", role, f)
            sline(i, j, cap) = TransmissionLineData("L$(i)$(j)", i, j, cap, 0.1, 0.0, 0.0,
                                                    10.0, 220.0, 1, 50.0, "AC")
            snet(buses, b2n, lines) = NetworkConfig(
                maximum(b2n), length(buses), buses, b2n,
                zeros(length(buses), length(buses)), zeros(length(buses), length(buses)),
                100.0, 0.4, 220.0, 0.5, 1, zeros(length(buses)), zeros(length(buses)),
                lines, TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
            net6 = snet([sbus(1, 1, "load", 0.75), sbus(2, 1, "mixed", 0.25),
                         sbus(3, 1, "connection", 0.4), sbus(4, 2, "connection", 0.0),
                         sbus(5, 2, "connection", 0.0), sbus(6, 3, "load", 1.0)],
                        [1, 1, 1, 2, 2, 3], TransmissionLineData[])
            limit = [40.0, 40.0, 40.0, 10.0, 10.0, 0.0]
            sites = ESFEX.candidate_sites(net6, limit)
            @test length(sites) == 2
            @test [s.node for s in sites] == [1, 2]
            # The node's demand shares; the connection bus takes none
            @test sites[1].buses == [1, 2]
            @test sites[1].shares ≈ [0.75, 0.25]
            # No bus with demand: equal shares
            @test sites[2].buses == [4, 5]
            @test sites[2].shares ≈ [0.5, 0.5]
            @test sites.site_of_bus == [1, 1, 0, 2, 2, 0]
            @test sites.share_of_bus ≈ [0.75, 0.25, 0.0, 0.5, 0.5, 0.0]
            @test ESFEX.site_limit(sites[1], limit) == 40.0
            @test ESFEX.site_value(sites[1], [7.0, 7.0, 0.0, 0.0, 0.0, 0.0]) == 7.0
            @test ESFEX.site_value(sites[1], [8.0, 4.0, 0.0, 0.0, 0.0, 0.0]) ≈ 7.0
            # Per-bus results: the shares; a share within the capacity
            # tolerance goes to the site's largest bus, the total is kept
            @test ESFEX.spread_on_buses(sites, [8.0, 0.0], 6) ≈ [6.0, 2.0, 0.0, 0.0, 0.0, 0.0]
            @test ESFEX.spread_on_buses(sites, [0.003, 0.0015], 6) ≈
                  [0.003, 0.0, 0.0, 0.0015, 0.0, 0.0]

            # A master on the buses of one node: 40 MW of demand on buses 1
            # and 2, dear gas at the connection bus, a cheap technology with
            # room for 30 MW at the node, and a battery technology.
            o3 = zeros(3)
            net3 = snet([sbus(1, 1, "load", 0.75), sbus(2, 1, "load", 0.25),
                         sbus(3, 1, "connection", 0.0)], [1, 1, 1],
                        [sline(1, 3, 500.0), sline(2, 3, 500.0)])
            gas = mkgen("Gas", "Non-renewable", "Gas", [0.0, 0.0, 100.0], fill(1.0e-3, 3),
                        ones(H24, 3); nb = 3, H = H24)
            cheap(nb) = TechnologyConfig("Cheap", "Non-renewable", "Gas", fill(1.0e-4, nb),
                fill(30.0, nb), ones(H24, nb), ones(nb), ones(nb), ones(nb), ones(nb),
                zeros(nb), zeros(nb), zeros(nb), fill(1.0e-6, nb), zeros(nb), zeros(nb),
                zeros(nb), zeros(nb), fill(20.0, nb), zeros(nb), zeros(nb), 50.0, "AC",
                false, ones(nb))
            sinp = MasterProblemInput(years = [2025, 2026], network = net3,
                generators = [gas], batteries = BatteryConfig[], technologies = [cheap(3)],
                base_demand = fill(40.0, H24 * 2, 1), hours_per_year = fill(24, 2),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                reserve_margin = 0.0, reserve_static_default_ratio = 0.0, verbose = false)
            m, v = master1(sinp)
            # One build variable per period and node, one output per step
            @test length(v.tech_sites[1]) == 1
            @test length(v.tech_investment[1][1]) == 1
            @test variable_by_name(m, "tech_inv_y1_t1[1]") === v.tech_investment[1][1][1]
            @test count(x -> startswith(name(x), "tech_out_y1_d1["), all_variables(m)) == H24
            @test variable_by_name(m, "tech_out_y1_d1[1,1,1]") !== nothing
            @test constraint_by_name(m, "cumul_tech_t1_n1") !== nothing
            @test constraint_by_name(m, "tech_cap_t1_n1_ts1_y1_d1") !== nothing
            # The node's limit, once (it was one limit per bus and a cap on
            # their sum)
            @test value(v.tech_investment[1][1][1]) ≈ 30.0 rtol = 1e-6
            res = extract_master_solution(m, v, sinp)
            @test res.tech_investment[1][1] ≈ [22.5, 7.5, 0.0] rtol = 1e-6
            @test res.cumulative_tech_capacity[2][1] ≈ [22.5, 7.5, 0.0] rtol = 1e-6
            # Ample lines without losses: the plan of the node as one bus
            one = MasterProblemInput(years = [2025, 2026], network = net1,
                generators = [mkgen("Gas", "Non-renewable", "Gas", [100.0], [1.0e-3],
                                    ones(H24, 1); nb = 1, H = H24)],
                batteries = BatteryConfig[], technologies = [cheap(1)],
                base_demand = fill(40.0, H24 * 2, 1), hours_per_year = fill(24, 2),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                reserve_margin = 0.0, reserve_static_default_ratio = 0.0, verbose = false)
            m1, _ = master1(one)
            @test objective_value(m) ≈ objective_value(m1) rtol = 1e-7

            # A user constraint on the build at a bus bounds the bus's share
            # of the node's build: 3 MW at bus 2 (1/4) leaves 12 MW at the
            # node; the connection bus gets nothing, so its term is empty
            ucap(b, rhs) = [Dict("name" => "bus_cap", "type" => "linear", "sense" => "<=",
                "rhs" => rhs, "terms" => [Dict("variable" => "tech_investment",
                    "index" => [1, 1, b], "coefficient" => 1.0)])]
            mc, vc, _ = create_master_problem(sinp; use_representative_days = true,
                                              custom_constraints = ucap(2, 3.0))
            optimize!(mc)
            @test value(vc.tech_investment[1][1][1]) ≈ 12.0 rtol = 1e-6
            mc, vc, _ = create_master_problem(sinp; use_representative_days = true,
                                              custom_constraints = ucap(-1, 9.0))
            optimize!(mc)
            @test value(vc.tech_investment[1][1][1]) ≈ 9.0 rtol = 1e-6
            mc, vc, _ = create_master_problem(sinp; use_representative_days = true,
                                              custom_constraints = ucap(3, 1.0))
            optimize!(mc)
            @test value(vc.tech_investment[1][1][1]) ≈ 30.0 rtol = 1e-6
            @test_throws ErrorException create_master_problem(
                sinp; use_representative_days = true, custom_constraints = ucap(4, 1.0))

            # Battery technology: the same sites and names
            li = BatteryTechnologyConfig("LiNew", fill(1.0e-3, 3), fill(1.0e-3, 3),
                fill(100.0, 3), fill(400.0, 3), 4.0, 4.0, fill(0.95, 3), fill(0.95, 3), o3,
                fill(15.0, 3), fill(0.5, 3), o3, ones(3), o3, o3, o3, false, "AC", o3,
                ones(3))
            binp = ESFEX.with_fields(sinp; battery_technologies = [li], planning_reserve = true)
            bm, bv = master1(binp)
            @test length(bv.bat_tech_sites[1]) == 1
            @test length(bv.bat_tech_power_investment[1][1]) == 1
            @test variable_by_name(bm, "bat_tech_pow_inv_y1_bt1[1]") ===
                  bv.bat_tech_power_investment[1][1][1]
            @test constraint_by_name(bm, "cumul_bat_tech_pow_bt1_n1") !== nothing
            @test variable_by_name(bm, "bat_tech_firm_y1_bt1_n1") !== nothing
            @test count(x -> startswith(name(x), "bat_tech_dis_y1_d1["),
                        all_variables(bm)) == H24
            bres = extract_master_solution(bm, bv, binp)
            pow = value(bv.bat_tech_power_investment[1][1][1])
            @test bres.bat_tech_power_investment[1][1] ≈ pow .* [0.75, 0.25, 0.0] atol = 1e-6
        end

        @testset "investment zones: the candidates of several nodes decided together" begin
            zbus(i, node, role, f) = BusData(i, node, 220.0, 50.0, "AC",
                                             i == 1 ? "slack" : "PQ", role, f)
            zline(i, j, cap) = TransmissionLineData("L$(i)$(j)", i, j, cap, 0.1, 0.0, 0.0,
                                                    10.0, 220.0, 1, 50.0, "AC")
            znet(buses, b2n, lines) = NetworkConfig(
                maximum(b2n), length(buses), buses, b2n,
                zeros(length(buses), length(buses)), zeros(length(buses), length(buses)),
                100.0, 0.4, 220.0, 0.5, 1, zeros(length(buses)), zeros(length(buses)),
                lines, TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
            # Node 1: two load buses (3/4, 1/4) and a connection bus; node 2:
            # two connection buses; node 3: no room
            net6 = znet([zbus(1, 1, "load", 0.75), zbus(2, 1, "mixed", 0.25),
                         zbus(3, 1, "connection", 0.4), zbus(4, 2, "connection", 0.0),
                         zbus(5, 2, "connection", 0.0), zbus(6, 3, "load", 1.0)],
                        [1, 1, 1, 2, 2, 3], TransmissionLineData[])
            limit = [40.0, 40.0, 40.0, 10.0, 10.0, 0.0]
            # Nodes 1 and 2 as one zone (node 3 has no room): one site, each
            # node its share of the zone's limit, split among its buses
            sites = ESFEX.candidate_sites(net6, limit; zones = [[1, 2, 3]])
            @test length(sites) == 1
            zone = sites[1]
            @test zone.node == 1 && zone.nodes == [1, 2]
            @test zone.buses == [1, 2, 4, 5]
            @test zone.shares ≈ [0.6, 0.2, 0.1, 0.1]
            @test zone.bus_nodes == [1, 1, 2, 2]
            @test sites.site_of_bus == [1, 1, 0, 1, 1, 0]
            # The zone's limit is the sum of its nodes'; of another limit
            # shared the same way, what the tightest node allows
            @test ESFEX.site_limit(zone, limit) ≈ 50.0
            @test ESFEX.site_limit(zone, [160.0, 160.0, 160.0, 40.0, 40.0, 0.0]) ≈ 200.0
            @test ESFEX.site_limit(zone, [160.0, 160.0, 160.0, 5.0, 5.0, 0.0]) ≈ 25.0
            # Its data: the share-weighted mean
            @test ESFEX.site_value(zone, [1.0, 1.0, 1.0, 0.5, 0.5, 0.0]) ≈ 0.9
            @test ESFEX.spread_on_buses(sites, [50.0], 6) ≈ [30.0, 10.0, 0.0, 5.0, 5.0, 0.0]
            # A node outside the zones stays a site of its own
            alone = ESFEX.candidate_sites(net6, [40.0, 40.0, 40.0, 10.0, 10.0, 7.0];
                                          zones = [[1, 2]])
            @test [s.nodes for s in alone] == [[1, 2], [3]]
            @test ESFEX.site_limit(alone[2], [0.0, 0.0, 0.0, 0.0, 0.0, 7.0]) == 7.0
            @test_throws ErrorException ESFEX.candidate_sites(net6, limit;
                                                              zones = [[1, 2], [2, 3]])

            # A master on two nodes joined by an ample line: 60 MW of demand
            # (40 and 20), dear gas, and a cheap candidate with room for 30
            # MW at node 1 (always available) and 10 MW at node 2 (half the
            # time's worth: 0.5), at 1.0e-4 and 2.0e-4 $/MW.
            net2 = znet([zbus(1, 1, "load", 1.0), zbus(2, 2, "load", 1.0)], [1, 2],
                        [zline(1, 2, 500.0)])
            gas2 = mkgen("Gas", "Non-renewable", "Gas", [100.0, 100.0], fill(1.0e-3, 2),
                         ones(H24, 2); nb = 2, H = H24)
            ztech(cost, mx, avail) = TechnologyConfig("Cheap", "Renewable", "Sun", cost, mx,
                avail, ones(length(mx)), ones(length(mx)), ones(length(mx)), ones(length(mx)),
                zeros(length(mx)), zeros(length(mx)), zeros(length(mx)), zeros(length(mx)),
                zeros(length(mx)), zeros(length(mx)), zeros(length(mx)), zeros(length(mx)),
                fill(20.0, length(mx)), zeros(length(mx)), zeros(length(mx)), 50.0, "AC",
                false, ones(length(mx)))
            zinp(; kw...) = MasterProblemInput(; years = [2025], network = net2,
                generators = [gas2], batteries = BatteryConfig[],
                technologies = [ztech([1.0e-4, 2.0e-4], [30.0, 10.0],
                                      hcat(ones(H24), fill(0.5, H24)))],
                base_demand = hcat(fill(40.0, H24), fill(20.0, H24)),
                hours_per_year = [24], target_re_penetration = 0.0,
                initial_re_penetration = 0.0, representative_days_per_year = 1,
                min_day_separation = 1, reserve_margin = 0.0,
                reserve_static_default_ratio = 0.0, max_curtailment_ratio = 1.0,
                verbose = false, kw...)
            # Per node: two builds; as a zone: one, named by its first node
            mn, vn = master1(zinp())
            @test length(vn.tech_investment[1][1]) == 2
            mz, vz = master1(zinp(investment_zones = [[1, 2]]))
            @test length(vz.tech_sites[1]) == 1
            @test length(vz.tech_investment[1][1]) == 1
            @test variable_by_name(mz, "tech_inv_y1_t1[1]") === vz.tech_investment[1][1][1]
            @test variable_by_name(mz, "tech_inv_y1_t1[2]") === nothing
            @test count(x -> startswith(name(x), "tech_out_y1_d1["), all_variables(mz)) == H24
            # The zone builds up to the sum of the limits; each node gets
            # its share and stays within its own limit
            @test value(vz.tech_investment[1][1][1]) ≈ 40.0 rtol = 1e-6
            rz = extract_master_solution(mz, vz, zinp(investment_zones = [[1, 2]]))
            @test rz.tech_investment[1][1] ≈ [30.0, 10.0] rtol = 1e-6
            # The zone's output is capped by its capacity-weighted profile:
            # (30 × 1 + 10 × 0.5) / 40
            cap_row = constraint_by_name(mz, "tech_cap_t1_n1_ts1_y1_d1")
            cap_var = variable_by_name(mz, "cap_tech_y1_t1_n1")
            @test normalized_coefficient(cap_row, cap_var) ≈ -0.875
            # With an ample line the zone is the two nodes as one bus with
            # the summed limit and the capacity-weighted cost and profile
            bus1z = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net1z = znet([bus1z], [1], TransmissionLineData[])
            one = MasterProblemInput(years = [2025], network = net1z,
                generators = [mkgen("Gas", "Non-renewable", "Gas", [200.0], [1.0e-3],
                                    ones(H24, 1); nb = 1, H = H24)],
                batteries = BatteryConfig[],
                technologies = [ztech([0.75 * 1.0e-4 + 0.25 * 2.0e-4], [40.0],
                                      fill(0.875, H24, 1))],
                base_demand = fill(60.0, H24, 1), hours_per_year = [24],
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                reserve_margin = 0.0, reserve_static_default_ratio = 0.0,
                max_curtailment_ratio = 1.0, verbose = false)
            m1z, _ = master1(one)
            @test objective_value(mz) ≈ objective_value(m1z) rtol = 1e-7
            # The zones cost at most a little against the nodes decided one
            # by one (the same plan here: both builds at their limits)
            @test objective_value(mz) >= objective_value(mn) * (1 - 1e-9)
        end

        @testset "invest_cost_conventional and converter_invest_cost scale their own builds" begin
            # converter_invest_cost overwrote invest_cost_conventional, so
            # conventional technologies were priced with the converter one.
            o = [0.0]
            gt = TechnologyConfig("GT", "Non-renewable", "Gas", [1.0], [50.0], ones(H24, 1),
                                  [1.0], [1.0], [1.0], [1.0], o, o, o, o, o, o, o, o,
                                  [25.0], o, o, 50.0, "AC", false, [1.0])
            c = ACDCConverterData("c1", "VSC", 1, 1, 220.0, 320.0, 10.0, 0.0, 1.0, 1.0,
                                  0.0, -50.0, 50.0, 1.0, 0.05, 0.01, 2.0, 0.0, 0.0, 20.0,
                                  30, 0, 0.0)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [1.0e-5], ones(H24, 1);
                        nb = 1, H = H24)
            inp = MasterProblemInput(years = [2025],
                network = ESFEX.with_fields(net1; acdc_converters = [c]),
                generators = [gas], batteries = BatteryConfig[], technologies = [gt],
                base_demand = fill(50.0, H24, 1), target_re_penetration = 0.0,
                initial_re_penetration = 0.0, representative_days_per_year = 1,
                min_day_separation = 1, verbose = false)
            model = ESFEX.Model()
            vars = ESFEX.build_master_variables!(model, inp)
            vt = vars.tech_investment[1][1][1]
            vc = vars.converter_investment[1][("acdc", 1)]
            function coefs(m)
                e = ESFEX.build_investment_cost_expression(vars, inp; mult = m)
                return coefficient(e, vt), coefficient(e, vc)
            end
            # Annuities over the technology's 25 and the converter's 30 years
            a = (ESFEX.capital_recovery_factor(inp.discount_rate, 25),
                 ESFEX.capital_recovery_factor(inp.discount_rate, 30))
            @test all(coefs(ScenarioMultipliers()) .≈ (1.0, 2.0) .* a)
            @test all(coefs(ScenarioMultipliers(invest_cost_conventional = 3.0)) .≈ (3.0, 2.0) .* a)
            @test all(coefs(ScenarioMultipliers(converter_invest_cost = 7.0)) .≈ (1.0, 14.0) .* a)
        end

        @testset "master: flow cost of inter-system links" begin
            # 10 MW flow every hour on a line charging 3e-6 per MWh: the plan
            # costs 10 × 24 × 365 × 3e-6 more; the multiplier doubles it.
            # A parallel line and a transformer on the same bus pair carry
            # 10 MW each and charge nothing, as in the dispatch: the master
            # used to charge the pair's cost on all three.
            # No reserve requirement: the default one (15 % of demand, no
            # reservable unit) put 1.3e9 of shortfall in the objective, and
            # its difference of 0.26 was compared at the objective's last bit.
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            link(cost) = TransmissionLineData("l1", 1, 2, 10.0, 0.1, 0.0, 0.0, 100.0, 220.0,
                                              1, 50.0, "AC", cost)
            other = TransmissionLineData("l2", 1, 2, 10.0, 0.1, 0.0, 0.0, 100.0, 220.0,
                                         1, 50.0, "AC")
            trafo = TransformerData("T1", 1, 2, 220.0, 220.0, 10.0, 0.1, 0.0, 0.1, 1.0, 0.0)
            net2(cost) = NetworkConfig(2, 2, buses, [1, 2], [0 20.0; 20.0 0], zeros(2, 2),
                100.0, 0.4, 220.0, 0.6, 1, [0.0, 0.0], [0.0, 0.0],
                [link(cost), other], [trafo], ACDCConverterData[], FrequencyConverterData[],
                0.1)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0, 100.0], [1.0e-5, 1.0e-3],
                        ones(H24, 2); nb = 2, H = H24)
            mk(cost) = MasterProblemInput(
                years = [2025], network = net2(cost), generators = [gas],
                batteries = BatteryConfig[], base_demand = fill(50.0, H24, 2),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                loss_model = "none", reserve_static_default_ratio = 0.0,
                verbose = false)
            m0, _ = master1(mk(0.0))
            m1, _ = master1(mk(3.0e-6))
            m2, _ = master1(mk(3.0e-6);
                            mult = ScenarioMultipliers(transmission_cost_per_mw_km = 2.0))
            @test objective_value(m1) - objective_value(m0) ≈ 10 * 24 * 365 * 3.0e-6 rtol = 1e-6
            @test objective_value(m2) - objective_value(m0) ≈ 2 * 10 * 24 * 365 * 3.0e-6 rtol = 1e-6
            # Same per-line charge in the dispatch over the day
            input = PowerSystemInput(
                name = "flow", year = 2025, network = net2(3.0e-6), generators = [gas],
                batteries = BatteryConfig[], demand = fill(50.0, H24, 2),
                temporal = TemporalConfig(H24, 1, H24, 0, H24, H24, 1, 1, 1),
                loss_model = "none",
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            dmodel, _ = create_power_system(input)
            optimize!(dmodel)
            @test value(dmodel.ext[:cost_expressions][:line_flow_cost]) ≈ 10 * 24 * 3.0e-6 rtol = 1e-6
        end

        @testset "scenario_master_input: start-up, battery maintenance, converter, link, CO2 multipliers" begin
            gen = ESFEX.with_fields(
                mkgen("Gas", "Non-renewable", "Gas", [100.0], [1.0e-5],
                      ones(H24, 1); nb = 1, H = H24);
                start_up_cost = [2.0], maintenance_cost = [1.0])
            bat = BatteryConfig("Li1", [40.0], [20.0], [20.0], [0.95], [0.95],
                                [0.0], [1.0], [0.5], [0.0], [0.0], [0.0],
                                [10.0], [0.0], [0.0], 0.0, 100.0, [2.0],
                                [0.0], false, "AC", [0.0], [0.0], [0.0])
            o = [0.0]
            li = BatteryTechnologyConfig("LiNew", [1.0], [1.0], [10.0], [40.0], 1.0, 8.0,
                                         [0.95], [0.95], o, [15.0], [0.5], [0.0], [1.0],
                                         [3.0], o, [4.0], false, "AC", o, [1.0])
            c = ACDCConverterData("c1", "VSC", 1, 1, 220.0, 320.0, 10.0, 0.0, 1.0, 1.0,
                                  0.0, -50.0, 50.0, 1.0, 0.05, 0.01, 1.0, 0.0, 5.0, 0.0, 30, 0, 0.0)
            ln = TransmissionLineData("l1", 1, 1, 10.0, 0.1, 0.0, 0.0, 100.0, 220.0,
                                      1, 50.0, "AC", 4.0)
            net = ESFEX.with_fields(net1; acdc_converters = [c], transmission_lines = [ln])
            inp = MasterProblemInput(
                years = [2025], network = net, generators = [gen], batteries = [bat],
                battery_technologies = [li], base_demand = fill(50.0, H24, 1),
                co2_budget_groups = [CO2BudgetGroup("A", [1], 10.0, 7.0)],
                verbose = false)
            si = ESFEX.scenario_master_input(inp, ScenarioMultipliers(
                maintenance_cost = 2.0, bat_maintenance_cost = 3.0, gen_start_up_cost = 5.0,
                converter_variable_cost = 6.0, transmission_cost_per_mw_km = 7.0,
                penalty_co2_budget_violation = 8.0), 1)
            @test si.generators[1].maintenance_cost == [2.0]
            @test si.generators[1].start_up_cost == [10.0]
            @test si.batteries[1].maintenance_cost == [12.0]
            @test si.battery_technologies[1].maintenance_cost == [18.0]
            @test si.network.acdc_converters[1].variable_cost == 30.0
            @test si.network.transmission_lines[1].flow_cost == 28.0
            @test si.co2_budget_groups[1].violation_penalty == 56.0
            @test si.co2_budget_groups[1].budget == 10.0
        end

        # ── Battery operating fields (round 8, A8) ───────────────────────────
        # BatteryConfig with the operating fields; 20 MW / `cap` MWh, 95 %.
        function mkbat(; cap = 100.0, ramp = 0.0, avail = zeros(0, 1), reservable = true,
                       fixed = 0.0, maint = 0.0)
            z = [0.0]
            BatteryConfig("Li1", [cap], [20.0], [20.0], [0.95], [0.95], z, [1.0], [0.5], z,
                          z, z, [10.0], z, z, 0.0, 100.0, [maint], z, false, "AC",
                          z, z, [1.0], [ramp], [ramp], [fixed], reservable, avail)
        end
        function bat_dispatch(bats, demand; H = size(demand, 1), tres = 1, gas_mw = 40.0,
                              curves = Dict{Int, Dict{Int, Vector{CostSegment}}}(),
                              on_demand = true, kw...)
            gas = mkgen("Gas", "Non-renewable", "Gas", [gas_mw], [3.0e-5],
                        ones(H, 1); nb = 1, H = H)
            input = PowerSystemInput(;
                name = "bat", year = 2025, network = net1, generators = [gas],
                batteries = bats, demand = reshape(demand, H, 1),
                temporal = TemporalConfig(H, tres, H, 0, H, H, 1, 1, 1),
                min_cycling_ratio = 0.0, soc_end_tolerance = 0.0,
                loss_of_load_penalty = 0.01, bat_cost_curves = curves,
                mode = "economic_dispatch", solver_name = "highs", verbose = false, kw...)
            model, vars = create_power_system(input; battery_reserve_on_demand = on_demand)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            return model, vars, input
        end
        # The same day as a master (one representative day = 365 days). Its
        # costs are in M$, or in $ with `money = 1.0e6`
        function bat_master(bats, demand; btechs = BatteryTechnologyConfig[], money = 1.0, kw...)
            gas = mkgen("Gas", "Non-renewable", "Gas", [40.0], [3.0e-5 * money],
                        ones(H24, 1); nb = 1, H = H24)
            return MasterProblemInput(;
                years = [2025], network = net1, generators = [gas], batteries = bats,
                battery_technologies = btechs, base_demand = reshape(demand, H24, 1),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                loss_of_load_penalty = 0.01 * money, reserve_margin = 0.0, verbose = false, kw...)
        end
        # 30 MW of load and a 60 MW hour: the battery covers the spike
        spike = vcat(fill(30.0, 12), [60.0], fill(30.0, 11))

        @testset "capacity adequacy: firm capacity at peak-period availability" begin
            # Peak period = top 10 % of the day's demand: steps 18-20 (100 MW).
            # Dispatchable units count at their mean availability there, variable
            # renewables at their minimum availability. Every non-"Renewable"
            # unit used to count fully and "Renewable" biomass at its minimum
            # (0 for a seasonal mill); storage ignored its availability.
            demand = fill(50.0, H24); demand[18:20] .= 100.0
            half_at_peak = ones(H24, 1); half_at_peak[18:20, 1] .= 0.5
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [1.0e-5], half_at_peak;
                        nb = 1, H = H24)
            mill_avail = ones(H24, 1); mill_avail[1:12, 1] .= 0.0   # off-season
            mill = mkgen("Mill", "Renewable", "Biomass", [30.0], [1.0e-5], mill_avail;
                         nb = 1, H = H24)
            sun = zeros(H24, 1); sun[8:17, 1] .= 1.0
            pv = mkgen("PV", "Renewable", "Sun", [40.0], [0.0], sun; nb = 1, H = H24)
            o = [0.0]
            gt = TechnologyConfig("GT", "Non-renewable", "Gas", [1.0], [50.0], half_at_peak,
                                  [1.0], [1.0], [1.0], [1.0], o, o, o, o, o, o, o, o,
                                  [25.0], o, o, 50.0, "AC", false, [1.0])
            inp = MasterProblemInput(years = [2025], network = net1,
                generators = [gas, mill, pv], batteries = [mkbat(avail = half_at_peak)],
                technologies = [gt], base_demand = reshape(demand, H24, 1),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                # 4 h: the 20 MW / 100 MWh battery is not energy-limited here
                # (see "storage counts up to its energy")
                reserve_margin = 1.2, storage_firm_hours = 4.0,
                planning_reserve = true, verbose = false)
            @test ESFEX.adequacy_peak_steps(inp, 1, 1) == [18, 19, 20]
            model = ESFEX.Model()
            vars = ESFEX.build_master_variables!(model, inp)
            ESFEX.add_capacity_adequacy_constraints!(model, vars, inp)
            con = constraint_by_name(model, "cap_adequacy_y1_node1")
            # firm: gas 100 × 0.5 + mill 30 × 1 + PV 40 × 0 + battery 20 × 0.5 = 90
            @test ESFEX.normalized_rhs(con) ≈ 1.2 * 100.0 - 90.0
            @test ESFEX.normalized_coefficient(con, vars.tech_investment[1][1][1]) ≈ 0.5

            # A unit's share in service despite the hazards is in its
            # availability: the rule counts it there, once
            at(u, share) = ESFEX.with_fields(u; risk_coefficient = [share],
                availability = ESFEX.in_service(u.availability, [share]))
            risky = ESFEX.with_fields(inp; generators = [at(gas, 0.8), mill, pv],
                                      batteries = [at(inp.batteries[1], 0.9)],
                                      technologies = [at(gt, 0.5)])
            model = ESFEX.Model()
            vars = ESFEX.build_master_variables!(model, risky)
            ESFEX.add_capacity_adequacy_constraints!(model, vars, risky)
            con = constraint_by_name(model, "cap_adequacy_y1_node1")
            # 100 × 0.5 × 0.8 + 30 + 20 × 0.5 × 0.9 = 79
            @test ESFEX.normalized_rhs(con) ≈ 1.2 * 100.0 - 79.0
            @test ESFEX.normalized_coefficient(con, vars.tech_investment[1][1][1]) ≈ 0.25
        end

        @testset "capacity adequacy: off without the planning reserve" begin
            # 20 MW of demand all day, 40 MW of solar (no firm capacity) and a
            # gas technology to build. With the rule the master builds the
            # firm 20 MW × 1.25. With `planning_reserve = false` it has no
            # adequacy row and no shortfall variable: its days alone decide,
            # and they need the 20 MW of the night, without the margin.
            sun = zeros(H24, 1); sun[7:18, 1] .= 1.0
            pv = mkgen("PV", "Renewable", "Sun", [40.0], [0.0], sun; nb = 1, H = H24)
            o = [0.0]
            gt = TechnologyConfig("GT", "Non-renewable", "Gas", [1.0e-3], [50.0], ones(H24, 1),
                                  [1.0], [1.0], [1.0], [1.0], o, o, o, o, o, o, o, o,
                                  [25.0], o, o, 50.0, "AC", false, [1.0])
            inp = MasterProblemInput(years = [2025], network = net1, generators = [pv],
                batteries = BatteryConfig[], technologies = [gt],
                base_demand = fill(20.0, H24, 1),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                loss_of_load_penalty = 10.0, reserve_margin = 1.25, verbose = false)
            @test !inp.planning_reserve             # the default
            off, inp = inp, ESFEX.with_fields(inp; planning_reserve = true)
            built(v) = value(v.tech_investment[1][1][1])

            # The rule alone (no days)
            m, v, _ = create_master_problem(inp; use_representative_days = false)
            optimize!(m)
            @test constraint_by_name(m, "cap_adequacy_y1_node1") !== nothing
            @test length(v.slack_capacity) == 1
            @test built(v) ≈ 25.0 rtol = 1e-6
            m0, v0, _ = create_master_problem(off; use_representative_days = false)
            optimize!(m0)
            @test constraint_by_name(m0, "cap_adequacy_y1_node1") === nothing
            @test isempty(v0.slack_capacity)
            @test !any(x -> startswith(name(x), "slack_cap") || startswith(name(x), "cap_import"),
                       all_variables(m0))
            @test built(v0) ≈ 0.0 atol = 1e-6

            # With its days: 25 MW with the rule, the night's 20 MW without
            md, vd, _ = create_master_problem(inp)
            optimize!(md)
            @test built(vd) ≈ 25.0 rtol = 1e-6
            md0, vd0, _ = create_master_problem(off)
            optimize!(md0)
            @test string(termination_status(md0)) == "OPTIMAL"
            @test built(vd0) ≈ 20.0 rtol = 1e-4
            res = extract_master_solution(md0, vd0, off)
            @test res.total_investment_by_year[1] > 0
            # The checks that read the shortfall work without it
            @test value(ESFEX.master_slack_cost(vd0, off)) == 0.0
            violations = ESFEX.diagnose_infeasibility(md0, vd0, off)
            @test get(violations, "total_capacity_slack", 0.0) == 0.0
        end

        @testset "capacity adequacy: storage counts up to its energy (round 33)" begin
            # 12 dark hours a day; a 20 MW / 80 MWh battery (4 h, 95 %) used to
            # count its full 20 MW, so it alone "met" a 20 MW peak that lasts
            # the night. It now counts min(power, usable energy / H), H = the
            # longest stretch without solar (12 h): 80 × 0.95 / 12 = 6.33 MW.
            sun = zeros(H24, 1); sun[7:18, 1] .= 1.0
            pv = mkgen("PV", "Renewable", "Sun", [40.0], [0.0], sun; nb = 1, H = H24)
            o = [0.0]
            gt = TechnologyConfig("GT", "Non-renewable", "Gas", [1.0e-3], [50.0], ones(H24, 1),
                                  [1.0], [1.0], [1.0], [1.0], o, o, o, o, o, o, o, o,
                                  [25.0], o, o, 50.0, "AC", false, [1.0])
            inp = MasterProblemInput(years = [2025], network = net1, generators = [pv],
                batteries = [mkbat(cap = 80.0)], technologies = [gt],
                base_demand = fill(20.0, H24, 1),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                loss_of_load_penalty = 10.0, reserve_margin = 1.0,
                planning_reserve = true, verbose = false)
            @test ESFEX.master_storage_firm_hours(inp) == 12.0
            usable = 80.0 * 0.95
            model = ESFEX.Model()
            vars = ESFEX.build_master_variables!(model, inp)
            ESFEX.add_capacity_adequacy_constraints!(model, vars, inp)
            con = constraint_by_name(model, "cap_adequacy_y1_node1")
            @test ESFEX.normalized_rhs(con) ≈ 20.0 - usable / 12
            # The battery alone no longer meets the peak: the master builds
            # the firm capacity the night needs (it built none before)
            m, v, _ = create_master_problem(inp; use_representative_days = false)
            optimize!(m)
            @test value(v.tech_investment[1][1][1]) ≈ 20.0 - usable / 12 rtol = 1e-6
            @test value(v.slack_capacity[(1, 1)]) ≈ 0.0 atol = 1e-6
            # Configured hours: a 2-hour stretch leaves the battery its 20 MW
            m2, v2, _ = create_master_problem(ESFEX.with_fields(inp; storage_firm_hours = 2.0);
                                              use_representative_days = false)
            optimize!(m2)
            @test value(v2.tech_investment[1][1][1]) ≈ 0.0 atol = 1e-6

            # Battery technology: firm ≤ power built, H × firm ≤ usable energy built
            li = BatteryTechnologyConfig("LiNew", [1.0e-3], [1.0e-3], [100.0], [400.0], 4.0, 4.0,
                                         [0.95], [0.95], o, [15.0], [0.5], [0.0], [1.0],
                                         o, o, o, false, "AC", o, [1.0])
            binp = ESFEX.with_fields(inp; batteries = BatteryConfig[],
                                     battery_technologies = [li], technologies = TechnologyConfig[])
            cm = ESFEX.Model()
            cv = ESFEX.build_master_variables!(cm, binp)
            ESFEX.add_capacity_adequacy_constraints!(cm, cv, binp)
            ce = constraint_by_name(cm, "bat_tech_firm_energy_y1_bt1_n1")
            cf = variable_by_name(cm, "bat_tech_firm_y1_bt1_n1")
            @test ESFEX.normalized_coefficient(ce, cf) ≈ 12.0
            @test ESFEX.normalized_coefficient(ce, cv.bat_tech_capacity_investment[1][1][1]) ≈ -0.95
            @test ESFEX.normalized_coefficient(
                constraint_by_name(cm, "cap_adequacy_y1_node1"), cf) ≈ 1.0
            bm, bv, _ = create_master_problem(binp; use_representative_days = false)
            firm = variable_by_name(bm, "bat_tech_firm_y1_bt1_n1")
            optimize!(bm)
            # 20 MW firm from 4-hour storage takes 12 / (4 × 0.95) × 20 MW of power
            @test value(firm) ≈ 20.0 rtol = 1e-6
            @test value(bv.bat_tech_power_investment[1][1][1]) ≈ 20.0 * 12 / (4 * 0.95) rtol = 1e-6
        end

        @testset "battery ramp limits, with the rolling-horizon seam" begin
            # 5 MW/h: from 0 MW at the previous window's last step the battery
            # gives 5 then 10 MW, so 10 of the second step's 20 MW are shed.
            for (ramp, tres, shed) in ((0.0, 1, 0.0), (0.25, 1, 10.0), (0.25, 2, 0.0))
                bat = mkbat(cap = 400.0, ramp = ramp)
                model, vars, input = bat_dispatch([bat], [40.0, 60.0]; tres = tres,
                    cyclic_end_soc = false, reserve_static_default_ratio = 0.0,
                    battery_discharge_prev = Dict(1 => Dict(1 => 0.0)))
                res = extract_solution(model, vars, input)
                @test res.load_shed_total ≈ shed * tres atol = 1e-6
            end
            # Charging 20 MW at the seam, it can only fall to 15 MW (it had
            # no limit: the charge stopped at once)
            bat = mkbat(cap = 400.0, ramp = 0.25, maint = 1.0e-6)
            model, vars, _ = bat_dispatch([bat], [30.0, 30.0]; cyclic_end_soc = false,
                reserve_static_default_ratio = 0.0, gas_mw = 100.0,
                battery_charge_prev = Dict(1 => Dict(1 => 20.0)))
            @test value(vars.bat_charge[1, 1, 1]) ≈ 15.0 atol = 1e-6
            @test value(vars.bat_charge[1, 1, 2]) ≈ 10.0 atol = 1e-6
        end

        @testset "battery availability scales its charge and discharge power" begin
            avail = reshape([0.5, 1.0], 2, 1)
            model, vars, input = bat_dispatch([mkbat(avail = avail)], [60.0, 30.0];
                cyclic_end_soc = false, reserve_static_default_ratio = 0.0)
            res = extract_solution(model, vars, input)
            @test res.load_shed_total ≈ 10.0 atol = 1e-6
            @test value(vars.bat_discharge[1, 1, 1]) ≈ 10.0 atol = 1e-6
        end

        @testset "a battery with energy and no power holds nothing" begin
            # 0.18 MWh and no charge power at a bus (a master build whose
            # 0.09 MW had been dropped): the minimum cycling asked for charge
            # that bat_charge <= 0 forbade, and every window was infeasible.
            bat = ESFEX.with_fields(mkbat(cap = 0.1833);
                max_charge_power = [0.0], max_discharge_power = [0.0])
            for mode in ("economic_dispatch", "unit_commitment")
                model, vars, input = bat_dispatch([bat], fill(30.0, 48); mode = mode,
                    min_cycling_ratio = 0.8, min_cycling_period_days = 7.0,
                    cyclic_end_soc = false)
                @test all(abs(value(vars.bat_soc[1, 1, t])) < 1e-9 for t in 1:49)
                @test all(iszero, extract_solution(model, vars, input).bat_soc)
                @test constraint_by_name(model, "bat_min_cycling_1_1") === nothing
            end
        end

        @testset "a battery that cannot charge keeps the window feasible" begin
            # Unavailable the whole window, 0.1 %/h self-discharge, starting
            # at its 20 % floor: the SOC decays below the floor, and neither
            # the floor, the minimum cycling nor the cyclic end SOC asks for
            # charge it cannot take. All three made the window infeasible.
            bat = ESFEX.with_fields(mkbat(avail = zeros(48, 1));
                soc_min = [0.2], soc_initial = [0.2], self_discharge = [0.001])
            for cyclic in (false, true)
                model, vars, _ = bat_dispatch([bat], fill(30.0, 48);
                    min_cycling_ratio = 0.8, min_cycling_period_days = 1.0,
                    cyclic_end_soc = cyclic, soc_end_tolerance = 0.01)
                @test value(vars.bat_soc[1, 1, 49]) ≈ 20.0 * 0.999^48 rtol = 1e-6
                @test constraint_by_name(model, "bat_min_cycling_1_1") === nothing
            end
            # Available, it holds its floor and cycles as before
            model, vars, _ = bat_dispatch([ESFEX.with_fields(bat; availability = zeros(0, 1))],
                fill(30.0, 48); min_cycling_ratio = 0.8, min_cycling_period_days = 1.0,
                cyclic_end_soc = false)
            @test minimum(value(vars.bat_soc[1, 1, t]) for t in 2:49) >= 20.0 - 1e-6
            @test sum(value(vars.bat_charge[1, 1, t]) for t in 1:48) >= 0.8 * 100 * 2 - 1e-6
        end

        @testset "minimum cycling out of reach is priced, not infeasible" begin
            # 0.8 × 400 MWh a day = 320 MW-steps. Ramping 0.2 MW/h from 0 at
            # the seam the battery charges at most 0.2 × (1 + … + 24) = 60.
            short(m) = only(v for v in all_variables(m) if name(v) == "bat_min_cycling_short_1_1")
            for (ramp, missing) in ((0.01, 260.0), (0.0, 0.0))
                model, vars, _ = bat_dispatch([mkbat(cap = 400.0, ramp = ramp)], fill(30.0, H24);
                    min_cycling_ratio = 0.8, min_cycling_period_days = 1.0,
                    cyclic_end_soc = false, reserve_static_default_ratio = 0.0,
                    battery_charge_prev = Dict(1 => Dict(1 => 0.0)))
                @test value(short(model)) ≈ missing atol = 1e-6
                @test coefficient(objective_function(model), short(model)) ≈ 0.1 * 0.01
            end
        end

        @testset "only reservable batteries hold reserve" begin
            # 5 MW of static reserve; the gas unit is not reservable. Every
            # battery used to count.
            for (reservable, loss) in ((true, 0.0), (false, 10.0))
                model, vars, _ = bat_dispatch([mkbat(reservable = reservable)], [30.0, 30.0];
                    cyclic_end_soc = false, reserve_static_requirement = Dict(1 => 5.0))
                @test sum(value.(vars.reserve_static_loss)) ≈ loss atol = 1e-6
            end
        end

        @testset "a battery holds reserve within its stored energy" begin
            # A battery held as reserve its free power, whatever it stored: an
            # empty one "held" its whole rating. The reserve it adds by
            # discharging now needs stored energy for `reserve_duration`
            # hours at its node (1 hour without a value; 0, power alone).
            # The 30 MW unit carries the 30 MW of load and is not reservable:
            # nothing can charge the 20 MW battery, at 5 MWh (η 0.95) or at
            # 50 MWh; 20 MW of static reserve are required.
            rloss(vars, H) = [value(vars.reserve_static_loss[1, t]) for t in 1:H]
            function held(cap, tau; H = 4, tres = 1)
                kw = tau === nothing ? (;) : (; reserve_duration = Dict(1 => tau))
                model, vars, _ = bat_dispatch([mkbat(cap = cap)], fill(30.0, H); gas_mw = 30.0,
                    tres = tres, cyclic_end_soc = false,
                    reserve_static_requirement = Dict(1 => 20.0),
                    loss_of_reserve_static = 1.0e-3, loss_of_load_penalty = 1.0e3, kw...)
                return model, vars
            end
            # 5 MWh sustain 5 × 0.95 = 4.75 MW for one hour, 2.375 MW for two
            for (tau, mw) in ((nothing, 4.75), (1.0, 4.75), (2.0, 2.375))
                model, vars = held(10.0, tau)
                @test rloss(vars, 4) ≈ fill(20.0 - mw, 4) atol = 1e-6
                # It neither spends its energy nor charges and discharges at
                # once to count a charge it could cut
                @test [value(vars.bat_soc[1, 1, t]) for t in 1:5] ≈ fill(5.0, 5) atol = 1e-6
                @test sum(value(vars.bat_charge[1, 1, t]) for t in 1:4) ≈ 0.0 atol = 1e-6
                @test length(vars.bat_reserve) == 4
                @test constraint_by_name(model, "bat_reserve_energy_bi1_b1_t1") !== nothing
            end
            # The hour of reserve is an hour, whatever the step
            model, vars = held(10.0, 1.0; tres = 2)
            @test rloss(vars, 4) ≈ fill(15.25, 4) atol = 1e-6
            # 0 hours: power alone, as before, and no variable or row for it
            model, vars = held(10.0, 0.0)
            @test rloss(vars, 4) ≈ zeros(4) atol = 1e-6
            @test isempty(vars.bat_reserve)
            @test constraint_by_name(model, "bat_reserve_energy_bi1_b1_t1") === nothing
            # With 50 MWh the 20 MW are held for one hour and for two
            for tau in (1.0, 2.0)
                _, vars = held(100.0, tau)
                @test rloss(vars, 4) ≈ zeros(4) atol = 1e-6
            end
            # The energy per MW of reserve
            @test collect(ESFEX.battery_reserve_energy(1.0, 1.0, 0.9, 0.8)) ≈ [1.25, 0.9]
            @test collect(ESFEX.battery_reserve_energy(1.0, 2.0, 0.9, 0.8)) ≈ [1.25, 0.9]
            @test collect(ESFEX.battery_reserve_energy(3.0, 1.0, 0.9, 0.8)) ≈ [3.75, 0.9 + 2.5]
            @test ESFEX.reserve_duration_at((; reserve_duration = Dict(2 => 4.0)), 2) == 4.0
            @test ESFEX.reserve_duration_at((; reserve_duration = Dict(2 => 4.0)), 1) == 1.0
            @test ESFEX.reserve_duration_at((; x = 1), 1) == 1.0

            # A battery that discharges holds what its level after the step's
            # discharge sustains: 20 MWh, 10 MW discharged (40 MW of load on
            # the 30 MW unit) leave 9.474 MWh = 9 MW for an hour, of the 10
            # MW its power leaves free
            for (tau, short) in ((1.0, 1.0), (0.0, 0.0))
                _, vars, _ = bat_dispatch([mkbat(cap = 40.0)], [40.0]; gas_mw = 30.0,
                    cyclic_end_soc = false, reserve_static_requirement = Dict(1 => 10.0),
                    reserve_duration = Dict(1 => tau),
                    loss_of_reserve_static = 1.0e-3, loss_of_load_penalty = 1.0e3)
                @test value(vars.bat_discharge[1, 1, 1]) ≈ 10.0 atol = 1e-6
                @test rloss(vars, 1) ≈ [short] atol = 1e-6
            end

            # An empty battery that charges holds the charge it can cut: it
            # needs no stored energy. 10 MW of the 40 MW unit are free to
            # charge it, and 10 MW of reserve are held from the first step
            empty = ESFEX.with_fields(mkbat(cap = 100.0); soc_initial = [0.0])
            _, vars, _ = bat_dispatch([empty], fill(30.0, 4); gas_mw = 40.0,
                cyclic_end_soc = false, reserve_static_requirement = Dict(1 => 10.0),
                loss_of_reserve_static = 1.0, loss_of_load_penalty = 1.0e3, on_demand = false)
            @test rloss(vars, 4) ≈ zeros(4) atol = 1e-6
            @test value(vars.bat_charge[1, 1, 1]) ≈ 10.0 atol = 1e-6
            @test collect(value.(vars.bat_reserve[(1, 1, 1)].held)) ≈ [0.0, 10.0] atol = 1e-6
            # For two hours in a one-hour step, the second hour has no charge
            # to cut: 9.5 MWh arrive, c × (0.95 + 1 / 0.95) ≤ 9.5
            _, vars, _ = bat_dispatch([empty], [30.0]; gas_mw = 40.0,
                cyclic_end_soc = false, reserve_static_requirement = Dict(1 => 10.0),
                reserve_duration = Dict(1 => 2.0),
                loss_of_reserve_static = 1.0, loss_of_load_penalty = 1.0e3, on_demand = false)
            cut = 9.5 / (0.95 + 1 / 0.95)
            @test collect(value.(vars.bat_reserve[(1, 1, 1)].held)) ≈ [0.0, cut] atol = 1e-6
            @test rloss(vars, 1) ≈ [10.0 - cut] atol = 1e-6

            # The master's day holds the same rule for the batteries in
            # service: the 20 MW / 10 MWh battery, full all day (a day starts
            # at the level that suits it), sustains 9.5 MW for an hour and
            # 4.75 MW for two. Benders agrees.
            for (tau, mw, nvar) in ((1.0, 9.5, 48), (2.0, 4.75, 48), (0.0, 20.0, 0))
                inp = bat_master([mkbat(cap = 10.0)], fill(40.0, 24);
                    reserve_static_requirement = Dict(1 => 20.0),
                    reserve_static_default_ratio = 0.0, reserve_duration = Dict(1 => tau),
                    loss_of_reserve_static = 1.0e-3, loss_of_load_penalty = 1.0e3,
                    loss_model = "none")
                model, _ = master1(inp)
                @test sum(mvals(model, "op_y1_d1_rs_loss")) ≈ 24 * (20.0 - mw) atol = 1e-6
                @test length(mvals(model, "bat_reserve")) == nvar
                br = run_benders_decomposition(inp; max_iterations = 60, tolerance = 1e-7,
                                               verbose_benders = false)
                @test br.gap < 1e-6
                @test br.objective ≈ objective_value(model) rtol = 1e-6
            end
        end

        @testset "the energy behind a battery's reserve is written on demand" begin
            # A model is built counting the power of its batteries, and the
            # energy is written for the rows a solution leaves short of it
            waiting(m) = length(m.ext[:battery_reserves].waiting)
            # Every row by name, with its terms by the names of their columns
            function rows_of(m)
                out = Dict{String, Any}()
                for c in all_constraints(m; include_variable_in_set_constraints = false)
                    o = constraint_object(c)
                    out[name(c)] = (Dict(name(v) => a for (v, a) in o.func.terms if a != 0),
                                    normalized_rhs(c))
                end
                return out
            end
            function same_rows(a, b)
                keys(a) == keys(b) && all(keys(a)) do k
                    (ta, ra), (tb, rb) = a[k], b[k]
                    keys(ta) == keys(tb) && isapprox(ra, rb; atol = 1e-9) &&
                        all(isapprox(ta[v], tb[v]; atol = 1e-9) for v in keys(ta))
                end
            end
            energy_rows(m) = count(k -> occursin("reserve_energy", k), keys(rows_of(m)))
            stored_rows(m) = count(k -> endswith(k, "_stored"), keys(rows_of(m)))
            # The rows with every reserve row that has a `_stored` one replaced
            # by it
            function without_counted(rows)
                out = copy(rows)
                for k in filter(endswith("_stored"), collect(keys(rows)))
                    out[chopsuffix(k, "_stored")] = pop!(out, k)
                end
                return out
            end

            # Two batteries (5 MWh, and empty) and 24 h; the reserve and, with
            # the last two, the generation N-1 (its cover reads the same
            # battery reserve)
            load = [25.0 + 10.0 * sin(t / 3) for t in 1:H24]
            pair = [mkbat(cap = 10.0), ESFEX.with_fields(mkbat(cap = 60.0); name = "Li2",
                                                         soc_initial = [0.0])]
            base = (; gas_mw = 40.0, cyclic_end_soc = false, loss_of_reserve_static = 1.0,
                    loss_of_load_penalty = 1.0e3)
            n1 = (; n1_security_enabled = true, n1_generation_enabled = true,
                  n1_scopf_enabled = false)
            some = 0
            for kw in ((; reserve_static_requirement = Dict(1 => 25.0)),
                       (; reserve_static_requirement = Dict(1 => 25.0), reserve_duration = Dict(1 => 3.0)),
                       (; reserve_static_requirement = Dict(1 => 25.0), n1...),
                       (; reserve_static_default_ratio = 0.0, n1_generation_reserve_type = "percentage",
                        n1_generation_reserve_percentage = 0.8, n1...))
                m, v, inp = bat_dispatch(pair, load; base..., kw...)
                f, w, _ = bat_dispatch(pair, load; base..., kw..., on_demand = false)
                @test !haskey(f.ext, :battery_reserves) && energy_rows(f) == 48
                @test objective_value(m) ≈ objective_value(f) rtol = 1e-7
                lost(x) = sum(value, x.reserve_static_loss; init = 0.0)
                @test lost(v) ≈ lost(w) atol = 1e-5
                some += 0 < stored_rows(m)
                # Built again: no energy in it, and all of it once asked for
                b, _ = create_power_system(inp)
                @test waiting(b) >= 24 && energy_rows(b) == 0
                counted = rows_of(b)
                # The solved model only gained rows, two per step for the two
                # batteries, and the other steps wait
                @test all(rows_of(m)[k] == counted[k] for k in keys(counted))
                @test waiting(m) == waiting(b) - stored_rows(m)
                @test 2 <= energy_rows(m) <= 2 * stored_rows(m)
                ESFEX.write_waiting_rows!(b)
                @test waiting(b) == 0 && same_rows(without_counted(rows_of(b)), rows_of(f))
                @test all(rows_of(b)[k] == counted[k] for k in keys(counted))
                # A copy of the model waits as it does, over its own columns
                b, _ = create_power_system(inp)
                c, _ = ESFEX._copy_with_optimizer(b, inp, "test")
                optimize!(c)
                @test waiting(b) >= 24 && energy_rows(b) == 0
                @test objective_value(c) ≈ objective_value(f) rtol = 1e-7
            end
            @test some == 4         # each of these solutions lacked energy

            # A row written twice has one price: the N-1 dual adds both up
            kw = (; reserve_static_default_ratio = 0.0, n1_generation_reserve_type = "percentage",
                  n1_generation_reserve_percentage = 0.8, n1...)
            duals = map((true, false)) do on_demand
                m, v, inp = bat_dispatch(pair, load; base..., kw..., on_demand)
                sol = extract_solution(m, v, inp)
                sol.n1_gen_reserve_duals, sol.n1_binding_contingencies
            end
            @test sum(duals[1][1]) ≈ sum(duals[2][1]) rtol = 1e-6
            @test Set(duals[1][2]) == Set(duals[2][2])

            # Enough energy: solved once, and the rows still wait
            m, _, _ = bat_dispatch([mkbat(cap = 200.0)], fill(30.0, 4); cyclic_end_soc = false,
                                   reserve_static_requirement = Dict(1 => 10.0))
            @test waiting(m) == 4 && energy_rows(m) == 0
            # Unit commitment has every row from the start
            m, _, _ = bat_dispatch([mkbat()], fill(30.0, 4); cyclic_end_soc = false,
                                   mode = "unit_commitment",
                                   reserve_static_requirement = Dict(1 => 10.0))
            @test !haskey(m.ext, :battery_reserves) && energy_rows(m) == 4
            # The file of a window holds them all
            path = joinpath(mktempdir(), "window.lp")
            b, _ = create_power_system(bat_dispatch(pair, load; base...,
                reserve_static_requirement = Dict(1 => 25.0))[3])
            ESFEX.write_debug_model(b, path)
            @test occursin("bat_reserve_energy_bi2_b1_t24", read(path, String))

            # By hand: a bus with half of a battery of 4 MWh (e_r = 1 / 0.8)
            # holds half of what they sustain; with 50 MWh, half its power
            for (level, held, left) in ((4.0, 0.5 * 4.0 / 1.25, 0), (50.0, 10.0, 1))
                m = ESFEX.JuMP.Model(ESFEX.HiGHS.Optimizer)
                ESFEX.JuMP.set_silent(m)
                m.ext[:battery_reserves] = ESFEX.BatteryReserves()
                res = ESFEX.JuMP.@variable(m, lower_bound = 0)
                dis = ESFEX.JuMP.@variable(m, lower_bound = 0)
                unit = ESFEX.BackedReserve(20.0, 1.0 * dis, AffExpr(0.0), AffExpr(level), 1.25,
                                           0.8, ntuple(k -> "h$(k)", 5), nothing)
                row, units = AffExpr(0.0), Tuple{ESFEX.BackedReserve, Float64}[]
                ESFEX.add_battery_reserve!(row, m, units, unit, 0.5)
                ESFEX.wait_for_energy!(m, ESFEX.JuMP.@constraint(m, res <= row), -1.0, units)
                ESFEX.JuMP.@objective(m, Max, res - 0.01 * dis)
                ESFEX.optimize_on_demand!(() -> optimize!(m), m)
                @test value(res) ≈ held atol = 1e-7
                @test waiting(m) == left
            end

            # The master has every row from the start, of a battery in service
            # and of one it may build
            o = [0.0]
            usd = 1.0e6
            li = BatteryTechnologyConfig("LiNew", [1.0e-4 * usd], [1.0e-5 * usd], [50.0], [200.0],
                1.0, 8.0, [0.95], [0.95], o, [15.0], [0.5], [0.0], [1.0], o, o, [1.0e-7 * usd],
                false, "AC", o, [1.0], o, o, o, true, zeros(0, 1))
            inp = bat_master([mkbat(cap = 10.0)], spike; btechs = [li], money = usd,
                             reserve_static_requirement = Dict(1 => 25.0))
            m, _, _ = create_master_problem(inp; use_representative_days = true)
            @test !haskey(m.ext, :battery_reserves) && energy_rows(m) == 48
            ESFEX.optimize_master!(m)
            @test string(termination_status(m)) == "OPTIMAL"
            @test m.ext[:line_limits].rounds == 0
        end

        @testset "battery fixed cost per MW-year, prorated to the window" begin
            m0, _, _ = bat_dispatch([mkbat()], fill(30.0, H24))
            m1, v1, i1 = bat_dispatch([mkbat(fixed = 1.0e-3)], fill(30.0, H24))
            @test objective_value(m1) - objective_value(m0) ≈ 1.0e-3 * 20 * 24 / 8760 rtol = 1e-6
            res = extract_solution(m1, v1, i1)
            @test res.cost_breakdown.fixed_om_cost ≈ 1.0e-3 * 20 * 24 / 8760 rtol = 1e-6
        end

        @testset "flat battery discharge curve prices the discharge" begin
            # A single segment at 1e-3 (above gas): the battery's stored energy
            # is not spent. Single-segment curves were skipped (discharge free).
            flat = Dict(1 => Dict(1 => [CostSegment(1.0, 1.0e-3)]))
            for (curves, used) in ((Dict{Int, Dict{Int, Vector{CostSegment}}}(), true),
                                   (flat, false))
                model, vars, _ = bat_dispatch([mkbat()], [30.0, 30.0]; curves = curves,
                    cyclic_end_soc = false, reserve_static_default_ratio = 0.0)
                d = value(vars.bat_discharge[1, 1, 1]) + value(vars.bat_discharge[1, 1, 2])
                @test (d > 1.0) == used
            end
            # The master prices it the same way
            inp = bat_master([mkbat()], spike; bat_cost_curves = flat)
            model, _, _ = create_master_problem(inp; use_representative_days = true)
            seg = only(v for v in all_variables(model) if name(v) == "op_y1_d1_bseg_1_1[1,1]")
            @test coefficient(objective_function(model), seg) ≈ 365 * 1.0e-3 rtol = 1e-9
        end

        @testset "master battery ramp, availability, reservable and fixed cost as the dispatch" begin
            # Each field changes the master's year cost by 365 × what it
            # changes the dispatch's cost over the same day.
            avail = reshape([t == 13 ? 0.5 : 1.0 for t in 1:H24], H24, 1)
            cases = [
                (mkbat(ramp = 0.25), (;)),
                (mkbat(avail = avail), (;)),
                (mkbat(reservable = false), (; reserve_static_requirement = Dict(1 => 5.0))),
                (mkbat(fixed = 1.0e-3), (;)),
            ]
            for (bat, kw) in cases
                req = get(kw, :reserve_static_requirement, Dict{Int, Float64}())
                base = mkbat()
                d0, _, _ = bat_dispatch([base], spike; reserve_static_default_ratio = 0.0,
                                        reserve_static_requirement = req)
                d1, _, _ = bat_dispatch([bat], spike; reserve_static_default_ratio = 0.0,
                                        reserve_static_requirement = req)
                m0, _ = master1(bat_master([base], spike; reserve_static_default_ratio = 0.0,
                                           reserve_static_requirement = req))
                m1, _ = master1(bat_master([bat], spike; reserve_static_default_ratio = 0.0,
                                           reserve_static_requirement = req))
                dd = objective_value(d1) - objective_value(d0)
                @test dd > 1e-9
                @test objective_value(m1) - objective_value(m0) ≈ 365 * dd rtol = 1e-6
            end

            # A retired battery (no life extension) holds no reserve in the
            # master: it used to be credited its nameplate discharge power.
            # (Life extension at 1 per MW costs more than the reserve shortfall.)
            old = ESFEX.with_fields(mkbat(); life_time = [5.0], initial_age = [10.0],
                                    invest_cost_power = [1.0])
            m, _ = master1(bat_master([old], fill(30.0, H24); reserve_static_default_ratio = 0.0,
                                      reserve_static_requirement = Dict(1 => 5.0),
                                      loss_of_reserve_static = 1.0e-6,
                                      extendable_batteries = [true]))
            @test length(mvals(m, "bat_life_ext")) == 1
            @test sum(mvals(m, "bat_life_ext")) ≈ 0.0 atol = 1e-9
            @test sum(mvals(m, "op_y1_d1_rs_loss")) ≈ 5.0 * H24 atol = 1e-6
        end

        @testset "TSAM boundary SOC of a battery uses its in-service energy" begin
            # Two chained TSAM periods: day 1 has no load and 4 h of 20 MW
            # PV, day 2 needs 60 MWh that only the battery (charged on day 1)
            # or 1e-3 diesel can serve. The battery is past its life_time;
            # the master may extend it. The boundary SOC was bounded by the
            # existing energy within lifetime only (0 here), so even the
            # life-extended battery could not carry energy across periods.
            H2 = 2 * H24
            pv_av = zeros(H2, 1); pv_av[1:4, 1] .= 1.0
            pv = mkgen("PV", "Renewable", "Solar", [20.0], [0.0], pv_av; nb = 1, H = H2)
            diesel = mkgen("Diesel", "Non-renewable", "Diesel", [100.0], [1.0e-3],
                           ones(H2, 1); nb = 1, H = H2)
            tinp(bat) = MasterProblemInput(
                years = [2025], network = net1, generators = [pv, diesel],
                batteries = [bat],
                base_demand = reshape(vcat(zeros(H24), fill(2.5, H24)), H2, 1),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                loss_of_load_penalty = 0.01, reserve_margin = 0.0,
                reserve_static_default_ratio = 0.0,
                use_tsam = true, tsam_inter_period_linking = true,
                tsam_period_start_hours = [[1, H24 + 1]], tsam_period_weights = [[1.0, 1.0]],
                tsam_day_period = [[1, 2]], hours_per_year = [2 * H24], verbose = false,
                extendable_batteries = [true])
            old = ESFEX.with_fields(mkbat(); life_time = [5.0], initial_age = [10.0],
                                    invest_cost_power = [1.0e-7])
            model, mvars = master1(tinp(old))
            ext = only(v for v in all_variables(model) if startswith(name(v), "bat_life_ext"))
            @test value(ext) > 1.0
            @test sum(mvals(model, "op_y1_d2_gen[2,")) ≈ 0.0 atol = 1e-6
            # 60 MWh discharged at 95 %: day 2 starts with at least 63.2 MWh
            # carried across the boundary (it was held at 0)
            @test value(mvars.inter_period_soc[1][(1, 1, 1)]) >= 60.0 / 0.95 - 1e-6
            # The inter-day bound is the period's SOC bound: life-extended MW
            # at the battery's 100 MWh / 20 MW ratio
            cap_con(m) = first(c for c in all_constraints(m; include_variable_in_set_constraints = false)
                               if name(c) == "soc_inter_y1_b1_n1_max_d1")
            @test ESFEX.JuMP.normalized_coefficient(cap_con(model), ext) ≈ -5.0

            # Within its lifetime, with degradation: the boundary bound is the
            # degraded energy the period's SOC bound uses, 100 × 0.95^4 MWh
            # (round 43: it was the rated 100 MWh, the master did not
            # degrade batteries)
            young = ESFEX.with_fields(mkbat(); degradation_rate = [0.05], initial_age = [4.0])
            ym, _, _ = create_master_problem(tinp(young); use_representative_days = true)
            @test ESFEX.JuMP.normalized_rhs(cap_con(ym)) ≈ 100.0 * 0.95^4
            soc = variable_by_name(ym, "op_y1_d1_bat_soc[1,1,2]")
            soc_cap = only(c for c in all_constraints(ym, AffExpr, ESFEX.JuMP.MOI.LessThan{Float64})
                           if collect(keys(constraint_object(c).func.terms)) == [soc])
            @test ESFEX.JuMP.normalized_rhs(soc_cap) ≈ 100.0 * 0.95^4
        end

        @testset "master degrades existing batteries as the dispatch (round 43)" begin
            # A 20 MW / 100 MWh battery aged 10, 5 %/yr: the dispatch holds
            # it at 0.95^10 of its ratings; the master held it at its rated
            # power and energy, so the plan counted on storage the dispatch
            # of the same year did not have.
            f = 0.95^10
            aged = ESFEX.with_fields(mkbat(); degradation_rate = [0.05], initial_age = [10.0],
                                     life_time = [30.0])
            @test ESFEX.battery_degradation_factor(aged, 1, 1) ≈ f
            @test ESFEX.battery_degradation_factor(aged, 1, 3) ≈ 0.95^12
            @test ESFEX.battery_degradation_factor(mkbat(), 1, 3) == 1.0
            # Master year y and the dispatch y − 1 years after its base year
            for (y, year) in ((1, 2025), (3, 2027))
                lim = ESFEX.battery_power_limits(aged, 1, (; year = year, base_year = 2025))
                inp = bat_master([aged], spike)
                inp = ESFEX.with_fields(inp; years = collect(2025:2024 + y))
                vars = ESFEX.build_master_variables!(ESFEX.Model(), inp)
                p = ESFEX.battery_power_in_service(vars, aged, 1, 1, y)
                e = ESFEX.battery_energy_in_service(vars, aged, 1, 1, y)
                @test ESFEX.JuMP.constant(p) ≈ lim[3] ≈ 20.0 * 0.95^(9 + y)
                @test ESFEX.JuMP.constant(e) ≈ lim[1] ≈ 100.0 * 0.95^(9 + y)
            end

            # The day model's charge, discharge and SOC bounds are the
            # dispatch's for the same year
            model, mvars, _ = create_master_problem(bat_master([aged], spike);
                                                    use_representative_days = true)
            bound(m, v) = ESFEX.JuMP.normalized_rhs(only(
                c for c in all_constraints(m, AffExpr, ESFEX.JuMP.MOI.LessThan{Float64})
                if collect(keys(constraint_object(c).func.terms)) == [v]))
            @test bound(model, variable_by_name(model, "op_y1_d1_bat_ch[1,1,13]")) ≈ 20.0 * f
            @test bound(model, variable_by_name(model, "op_y1_d1_bat_dch[1,1,13]")) ≈ 20.0 * f
            @test bound(model, variable_by_name(model, "op_y1_d1_bat_soc[1,1,2]")) ≈ 100.0 * f

            # Same day, same cost: what ageing the battery costs the master
            # is 365 × what it costs the dispatch (it covered the 60 MW spike
            # in full; at 12 MW the 40 MW gas leaves load unserved)
            d0, _, _ = bat_dispatch([mkbat()], spike)
            d1, _, _ = bat_dispatch([aged], spike)
            m0, _ = master1(bat_master([mkbat()], spike))
            m1, _ = master1(bat_master([aged], spike))
            dd = objective_value(d1) - objective_value(d0)
            @test dd > 1e-6
            @test objective_value(m1) - objective_value(m0) ≈ 365 * dd rtol = 1e-6

            # Firm capacity: the 40 MW gas and the battery's degraded power
            # (4 firm hours: not energy-limited)
            inp = bat_master([aged], spike; reserve_margin = 1.0, storage_firm_hours = 4.0,
                             planning_reserve = true)
            am = ESFEX.Model()
            avars = ESFEX.build_master_variables!(am, inp)
            ESFEX.add_capacity_adequacy_constraints!(am, avars, inp)
            @test ESFEX.normalized_rhs(constraint_by_name(am, "cap_adequacy_y1_node1")) ≈
                  60.0 - 40.0 - 20.0 * f

            # Past its lifetime the master keeps at most the degraded power;
            # cheap life extension keeps all of it, the energy at 5 h, and
            # pays no decommissioning
            old(dc) = ESFEX.with_fields(aged; life_time = [5.0], invest_cost_power = [1.0e-7],
                                        decommissioning_cost = [dc])
            ext_of(m) = only(v for v in all_variables(m) if startswith(name(v), "bat_life_ext"))
            ext_master(bat) = bat_master([bat], spike; extendable_batteries = [true])
            em, evars = master1(ext_master(old(0.0)))
            @test ESFEX.JuMP.upper_bound(ext_of(em)) ≈ 20.0 * f
            @test value(ext_of(em)) ≈ 20.0 * f rtol = 1e-6
            @test value(ESFEX.battery_energy_in_service(evars, old(0.0), 1, 1, 1)) ≈
                  100.0 * f rtol = 1e-6
            res = ESFEX.extract_master_solution(em, evars, ext_master(old(0.0)))
            @test res.cumulative_bat_power[1][1][1] ≈ 20.0 * f rtol = 1e-6
            @test res.bat_life_extension[1][1][1] ≈ 1.0 rtol = 1e-6
            dm, _ = master1(ext_master(old(1.0e-3)))
            @test objective_value(dm) ≈ objective_value(em) rtol = 1e-9
            # Within its lifetime the reported capacity is degraded too
            rm, rvars = master1(bat_master([aged], spike))
            r = ESFEX.extract_master_solution(rm, rvars, bat_master([aged], spike))
            @test r.cumulative_bat_power[1][1][1] ≈ 20.0 * f
            @test r.cumulative_bat_capacity[1][1][1] ≈ 100.0 * f
        end

        @testset "master keeps the SOC within max_DoD, as the dispatch" begin
            # soc_min = 1 − max_DoD. The master let a battery use its whole
            # energy, from 0 to 100 %, while the dispatch keeps it above
            # soc_min, so the master counted on energy the dispatch lacks.
            # 30 MWh starting half full with soc_min 0.5: only the top
            # 15 MWh can be used, 14.25 MW at the spike after losses.
            half = ESFEX.with_fields(mkbat(cap = 30.0); soc_min = [0.5])
            m, _ = master1(bat_master([half], spike; reserve_static_default_ratio = 0.0))
            @test minimum(mvals(m, "op_y1_d1_bat_soc")) >= 15.0 - 1e-6
            dch = only(v for v in all_variables(m) if name(v) == "op_y1_d1_bat_dch[1,1,13]")
            @test value(dch) ≈ 15.0 * 0.95 rtol = 1e-6
            _, dv, _ = bat_dispatch([half], spike; reserve_static_default_ratio = 0.0)
            @test value(dv.bat_discharge[1, 1, 13]) ≈ 15.0 * 0.95 rtol = 1e-6

            # A battery technology built for the 20 MW of the spike: with
            # soc_min 0.5 it needs twice the energy, 2 × 20 / 0.95 MWh
            o = [0.0]
            li(smin) = BatteryTechnologyConfig("LiNew", [1.0e-4], [1.0e-5], [50.0], [200.0],
                1.0, 8.0, [0.95], [0.95], o, [15.0], [0.5], [smin], [1.0], o, o, [1.0e-7],
                false, "AC", o, [1.0], o, o, o, true, zeros(0, 1))
            for (smin, energy) in ((0.0, 20.0 / 0.95), (0.5, 2 * 20.0 / 0.95))
                bm, bv = master1(bat_master(BatteryConfig[], spike; btechs = [li(smin)],
                                            reserve_static_default_ratio = 0.0))
                @test value(bv.bat_tech_capacity_investment[1][1][1]) ≈ energy rtol = 1e-5
            end
        end

        # A battery technology at d/yr, 1 h minimum (round 44)
        function li_deg(d; fixed = 0.0)
            o = [0.0]
            BatteryTechnologyConfig("LiNew", [1.0e-4], [1.0e-5], [50.0], [200.0], 1.0, 8.0,
                [0.95], [0.95], [d], [15.0], [0.5], [0.0], [1.0], o, o, [1.0e-7], false,
                "AC", o, [1.0], o, o, [fixed], true, zeros(0, 1))
        end
        # The right-hand side of the only `≤` row on variable `v` alone
        only_bound(m, v) = ESFEX.JuMP.normalized_rhs(only(
            c for c in all_constraints(m, AffExpr, ESFEX.JuMP.MOI.LessThan{Float64})
            if collect(keys(constraint_object(c).func.terms)) == [v]))

        @testset "master degrades the batteries it builds, as the dispatch (round 44)" begin
            # A build of year 1 is 5 years old in year 6: 0.95^5 of its
            # power and energy is left, as the dispatch ages the battery it
            # becomes. The master held it at what was built for its whole
            # life (and so did the dispatch), so the technology's
            # degradation_rate was never applied.
            bt = li_deg(0.05; fixed = 1.0e-3)
            inp = bat_master(BatteryConfig[], spike; btechs = [bt], years = collect(2025:2030))
            vars = ESFEX.build_master_variables!(ESFEX.Model(), inp)
            @test vars.years_per_inv_period == 1
            pinv(y) = vars.bat_tech_power_investment[y][1][1]
            einv(y) = vars.bat_tech_capacity_investment[y][1][1]
            p6 = ESFEX.bat_tech_power_built(vars, inp, 1, 1, 6; state = false)
            e6 = ESFEX.bat_tech_energy_built(vars, inp, 1, 1, 6; state = false)
            @test coefficient(p6, pinv(1)) ≈ 0.95^5
            @test coefficient(e6, einv(1)) ≈ 0.95^5
            @test coefficient(p6, pinv(4)) ≈ 0.95^2
            @test coefficient(p6, pinv(6)) == 1.0
            site1 = vars.bat_tech_sites[1][1]
            @test ESFEX.bat_tech_degradation_factor(bt, site1, 5) ≈ 0.95^5
            @test ESFEX.bat_tech_degradation_factor(li_deg(0.0), site1, 5) == 1.0
            # Fixed O&M stays on the rated power built (round 12)
            om = ESFEX.build_annual_asset_cost(vars, inp, 6)
            @test coefficient(om, pinv(1)) ≈ 1.0e-3
            @test coefficient(om, pinv(6)) ≈ 1.0e-3

            # The battery the build becomes: in a later myopic year an
            # existing battery aged 5 at the technology's rate, which the
            # master and the dispatch of that year hold at 0.95^5 too
            mine = ESFEX.with_fields(mkbat(); degradation_rate = [0.05], initial_age = [5.0],
                                     life_time = [15.0])
            mvars = ESFEX.build_master_variables!(ESFEX.Model(), bat_master([mine], spike))
            lim = ESFEX.battery_power_limits(mine, 1, (; year = 2025, base_year = 2025))
            @test ESFEX.JuMP.constant(ESFEX.battery_power_in_service(mvars, mine, 1, 1, 1)) ≈
                  lim[3] ≈ 20.0 * 0.95^5
            @test ESFEX.JuMP.constant(ESFEX.battery_energy_in_service(mvars, mine, 1, 1, 1)) ≈
                  lim[1] ≈ 100.0 * 0.95^5

            # Solved, at 50 %/yr, two years of one spiky day each: year 1
            # builds the 20 MW the spike takes; half of it is left in year
            # 2, which builds the rest. The day model's capacity, the
            # reported capacity (what the dispatch receives, with no further
            # degradation) and the Benders copy all hold the build degraded.
            inp2 = MasterProblemInput(;
                years = [2025, 2026], network = net1,
                generators = [mkgen("Gas", "Non-renewable", "Gas", [40.0], [3.0e-5],
                                    ones(H24, 1); nb = 1, H = H24)],
                batteries = BatteryConfig[], battery_technologies = [li_deg(0.5)],
                base_demand = reshape(vcat(spike, spike), 2 * H24, 1),
                hours_per_year = [H24, H24], target_re_penetration = 0.0,
                initial_re_penetration = 0.0, representative_days_per_year = 1,
                min_day_separation = 1, loss_of_load_penalty = 0.01, reserve_margin = 0.0,
                reserve_static_default_ratio = 0.0, verbose = false)
            model, mv = master1(inp2)
            @test ESFEX.JuMP.normalized_coefficient(
                constraint_by_name(model, "def_cap_bt_pow_y2_bt1_n1"),
                mv.bat_tech_power_investment[1][1][1]) ≈ -0.5
            @test ESFEX.JuMP.normalized_coefficient(
                constraint_by_name(model, "def_cap_bt_en_y2_bt1_n1"),
                mv.bat_tech_capacity_investment[1][1][1]) ≈ -0.5
            res = ESFEX.extract_master_solution(model, mv, inp2)
            b1 = res.bat_tech_power_investment[1][1][1]
            b2 = res.bat_tech_power_investment[2][1][1]
            @test b1 ≈ 20.0 rtol = 1e-6
            @test b2 ≈ 10.0 rtol = 1e-6
            @test res.cumulative_bat_tech_power[1][1][1] ≈ 20.0 rtol = 1e-6
            @test res.cumulative_bat_tech_power[2][1][1] ≈ 0.5 * b1 + b2 rtol = 1e-9
            @test res.cumulative_bat_tech_capacity[2][1][1] ≈
                  0.5 * res.bat_tech_capacity_investment[1][1][1] +
                  res.bat_tech_capacity_investment[2][1][1] rtol = 1e-9
            # The Benders master holds the same states and its year
            # subproblems copy them, so a cut prices the year-1 build at its
            # share left
            bm, bv, bt, _, _ = ESFEX.create_benders_master(inp2)
            @test ESFEX.JuMP.normalized_coefficient(
                constraint_by_name(bm, "def_cap_bt_pow_y2_bt1_n1"),
                bv.bat_tech_power_investment[1][1][1]) ≈ -0.5
            ysp2 = ESFEX.create_benders_subproblem(inp2, 2,
                ESFEX.benders_rep_days(inp2)[2], bv, bt)
            @test Dict(c.key => name(c.master) for c in ysp2.copies) == Dict(
                (:bat_tech_power, 2, 1, 1) => "cap_bt_pow_y2_bt1_n1",
                (:bat_tech_energy, 2, 1, 1) => "cap_bt_en_y2_bt1_n1")
        end

        @testset "master holds MaxChargePower apart from the discharge power (round 44)" begin
            # 20 MW discharge, 0.5 MW charge: the dispatch recharges ~11 MWh
            # a day and sheds part of the spike; the master let it charge at
            # its discharge power, so it saw no shedding.
            slow(; kw...) = ESFEX.with_fields(mkbat(); max_charge_power = [0.5], kw...)
            d0, _, _ = bat_dispatch([mkbat()], spike)
            d1, _, _ = bat_dispatch([slow()], spike)
            m0, _ = master1(bat_master([mkbat()], spike))
            m1, _ = master1(bat_master([slow()], spike))
            dd = objective_value(d1) - objective_value(d0)
            @test dd > 1e-6
            @test objective_value(m1) - objective_value(m0) ≈ 365 * dd rtol = 1e-6

            # Degraded like the discharge power, as the dispatch does
            f = 0.95^10
            aged = slow(; degradation_rate = [0.05], initial_age = [10.0], life_time = [30.0])
            lim = ESFEX.battery_power_limits(aged, 1, (; year = 2025, base_year = 2025))
            model, _, _ = create_master_problem(bat_master([aged], spike);
                                                use_representative_days = true)
            @test only_bound(model, variable_by_name(model, "op_y1_d1_bat_ch[1,1,13]")) ≈
                  lim[2] ≈ 0.5 * f
            @test only_bound(model, variable_by_name(model, "op_y1_d1_bat_dch[1,1,13]")) ≈
                  lim[3] ≈ 20.0 * f
            @test ESFEX.battery_charge_ratio(aged, 1) ≈ 0.025
            @test ESFEX.battery_charge_ratio(mkbat(), 1) == 1.0

            # Life-extended: the charge power keeps its share of the MW kept,
            # as the runner scales MaxChargePower for the dispatch
            old = slow(; life_time = [5.0], initial_age = [10.0], invest_cost_power = [1.0])
            om, _, _ = create_master_problem(
                bat_master([old], spike; extendable_batteries = [true]);
                use_representative_days = true)
            ext = only(v for v in all_variables(om) if startswith(name(v), "bat_life_ext"))
            ch = variable_by_name(om, "op_y1_d1_bat_ch[1,1,13]")
            con = only(c for c in all_constraints(om, AffExpr, ESFEX.JuMP.MOI.LessThan{Float64})
                       if haskey(constraint_object(c).func.terms, ch) &&
                          haskey(constraint_object(c).func.terms, ext) &&
                          length(constraint_object(c).func.terms) == 2)
            @test ESFEX.JuMP.normalized_coefficient(con, ext) ≈ -0.025
        end

        @testset "battery NPV: degraded revenue and retirement, fixed O&M on rated" begin
            f = 0.95^10
            bat = ESFEX.with_fields(mkbat(); degradation_rate = [0.05], initial_age = [10.0],
                                    life_time = [30.0], invest_cost_power = [1000.0],
                                    fixed_cost = [2.0], decommissioning_cost = [3.0])
            inp = bat_master([bat], spike; npv_annual_return_rate = 0.1)
            # Two later years of a myopic year's master (no discounting):
            # revenue on the power degraded on from the last year, fixed O&M
            # on the rated 20 MW as the master charges it
            op = ESFEX.UnitOperation(1.0, 0.0)
            v, years = ESFEX.extra_unit_npv(op, inp, :bat, 1, 1, 20.0 * f, 2)
            @test years == 2
            @test v ≈ sum(0.1 * 1000.0 * 20.0 * f * 0.95^k - 2.0 * 20.0 for k in 1:2)
            # Retired: decommissioned on its degraded power in the first year
            u = ESFEX.UnitNPV("battery", 1, 1, "", -1.0, 1.0, true)
            @test only(ESFEX.retire_units(inp, [u]).npv_retired_units).decommissioned_mw ≈
                  20.0 * f
        end

        @testset "TSAM seasonal storage counts each period as often as its weight (K44)" begin
            # Three TSAM periods standing for 300, 60 and 5 days: a dark day
            # with 30 MW of load on 1e-3 diesel, a neutral one, and a sunny
            # one (100 MW PV). The old chain linked each period once, in
            # chronological order, while its cost and energy balance counted
            # × weight: the battery charged on the 5-day period and
            # discharged the same energy on each of the 300 dark days (free
            # energy). Kotzur et al. (2018): the inter-day state runs through
            # all 365 days on the day → period map, so the weighted change of
            # the stored energy over the year is zero.
            H3 = 3 * H24
            w = [300.0, 60.0, 5.0]
            dmap = vcat(fill(1, 300), fill(2, 60), fill(3, 5))
            pv_av = zeros(H3, 1); pv_av[2 * H24 + 1:end, 1] .= 1.0
            pv = mkgen("PV", "Renewable", "Solar", [100.0], [0.0], pv_av; nb = 1, H = H3)
            diesel = mkgen("Diesel", "Non-renewable", "Diesel", [100.0], [1.0e-3],
                           ones(H3, 1); nb = 1, H = H3)
            sinp(gens, bats; kw...) = MasterProblemInput(;
                years = [2025], network = net1, generators = gens, batteries = bats,
                base_demand = fill(30.0, H3, 1),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                loss_of_load_penalty = 0.01, reserve_margin = 0.0,
                reserve_static_default_ratio = 0.0, max_curtailment_ratio = 1.0,
                use_tsam = true, tsam_inter_period_linking = true,
                tsam_period_start_hours = [[1, H24 + 1, 2 * H24 + 1]],
                tsam_period_weights = [w], tsam_day_period = [dmap], verbose = false, kw...)
            per(m, pfx) = [sum(mvals(m, "op_y1_d$(k)_$(pfx)")) for k in 1:3]

            # Battery: weighted discharge = η_c·η_d × weighted charge
            bm, bv = master1(sinp([pv, diesel], [mkbat()]))
            ch, dch = w' * per(bm, "bat_ch["), w' * per(bm, "bat_dch[")
            @test ch > 1.0   # it does shift energy from the sunny days
            @test dch <= 0.95 * 0.95 * ch + 1e-6
            Δ = [value(variable_by_name(bm, "soc_delta_y1_b1_n1_p$k")) for k in 1:3]
            @test w' * Δ ≈ 0.0 atol = 1e-6
            # The inter-day state: one per day, year-cyclic, within [0, 100]
            S = [value(bv.inter_period_soc[1][(1, 1, d)]) for d in 0:364]
            @test length(bv.inter_period_soc[1]) == 365
            @test S[1] ≈ S[365] + Δ[dmap[365]] atol = 1e-6
            @test all(-1e-6 .<= S .<= 100.0 + 1e-6)

            # Reservoir: 100 MW-eq of inflow on the sunny period only; the
            # weighted turbine output cannot exceed the weighted inflow
            hydro = ESFEX.with_fields(
                mkgen("Hydro", "Renewable", "Water", [50.0], [0.0], ones(H3, 1); nb = 1, H = H3);
                reservoir_capacity = [5000.0], reservoir_initial_level = [0.5],
                reservoir_min_level = [0.0], reservoir_max_level = [1.0],
                reservoir_inflow = reshape(vcat(zeros(2 * H24), fill(100.0, H24)), H3, 1),
                reservoir_turbine_efficiency = [1.0], reservoir_evaporation_rate = [0.0],
                reservoir_pump_capacity = [0.0], reservoir_pump_efficiency = [1.0],
                reservoir_spillage_allowed = true)
            rm, rv = master1(sinp([hydro, diesel], BatteryConfig[]))
            turb = w' * per(rm, "gen[1,")
            inflow = 5.0 * 100.0 * H24
            @test turb > 1.0
            @test turb <= inflow + 1e-6
            Δr = [value(variable_by_name(rm, "reslvl_delta_y1_g1_n1_p$k")) for k in 1:3]
            @test w' * Δr ≈ 0.0 atol = 1e-6
            Sr = [value(rv.inter_period_reservoir[1][(1, 1, d)]) for d in 0:364]
            @test all(-1e-6 .<= Sr .<= 5000.0 + 1e-6)

            # The same plant past its lifetime, not to be extended and without
            # spillage: no period has its reservoir and nothing is linked
            gone = ESFEX.with_fields(hydro; life_time = [30.0], initial_age = [40.0],
                                     reservoir_spillage_allowed = false)
            gm, _ = master1(sinp([gone, diesel], BatteryConfig[]))
            @test isempty(mvals(gm, "reslvl_")) && isempty(mvals(gm, "op_y1_d1_res_"))
            @test sum(per(gm, "gen[1,")) == 0.0

            # Evaporation: the stored water decays day by day; the chain
            # carries ρ = (1 - e)^24 of each day's start level
            evap = ESFEX.with_fields(hydro; reservoir_evaporation_rate = [1.0e-4])
            em, ev = master1(sinp([evap, diesel], BatteryConfig[]))
            Se = [value(ev.inter_period_reservoir[1][(1, 1, d)]) for d in 0:364]
            Δe = [value(variable_by_name(em, "reslvl_delta_y1_g1_n1_p$k")) for k in 1:3]
            ρ = (1.0 - 1.0e-4)^H24
            @test all(isapprox(Se[mod1(d + 1, 365)], ρ * Se[d] + Δe[dmap[d]]; atol = 1e-6)
                      for d in 1:365)
            @test w' * per(em, "gen[1,") <= turb + 1e-6

            # A 30-day year of three day types in seasonal blocks (10 sunny,
            # 15 dark, 5 mild) and a 400 MWh battery: three periods with the
            # exact day map give the full year's plan (every day its own
            # period). The old chain gave a cost 27 % lower and an RE share
            # of 47.1 % against the year's 39.5 %.
            Dy = 30
            types = vcat(fill(1, 10), fill(2, 15), fill(3, 5))
            sunday = [max(0.0, sin(pi * (h - 6) / 12)) for h in 0:23]
            dayav = Dict(1 => sunday, 2 => 0.1 .* sunday, 3 => 0.5 .* sunday)
            yav = reshape(reduce(vcat, [dayav[t] for t in types]), Dy * H24, 1)
            ypv = mkgen("PV", "Renewable", "Solar", [120.0], [0.0], yav; nb = 1, H = Dy * H24)
            ydiesel = mkgen("Diesel", "Non-renewable", "Diesel", [100.0], [1.0e-3],
                            ones(Dy * H24, 1); nb = 1, H = Dy * H24)
            yinp(starts, weights, dmap) = MasterProblemInput(;
                years = [2025], network = net1, generators = [ypv, ydiesel],
                batteries = [mkbat(cap = 400.0)], base_demand = fill(30.0, Dy * H24, 1),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                loss_of_load_penalty = 0.01, reserve_margin = 0.0,
                reserve_static_default_ratio = 0.0, max_curtailment_ratio = 1.0,
                hours_per_year = [Dy * H24], use_tsam = true, tsam_inter_period_linking = true,
                tsam_period_start_hours = [starts], tsam_period_weights = [weights],
                tsam_day_period = [dmap], verbose = false)
            function yplan(i)
                m, v = master1(i)
                return objective_value(m), extract_master_solution(m, v, i).re_penetration_by_year[1]
            end
            full = yplan(yinp([(d - 1) * H24 + 1 for d in 1:Dy], ones(Dy), collect(1:Dy)))
            agg = yplan(yinp([1, 10 * H24 + 1, 25 * H24 + 1], [10.0, 15.0, 5.0], types))
            @test agg[1] ≈ full[1] rtol = 1e-6
            @test agg[2] ≈ full[2] atol = 1e-6
            @test full[2] ≈ 0.3946 atol = 1e-3

            # The day map must describe the year the weights count
            bad(; kw...) = sinp([pv, diesel], [mkbat()]; kw...)
            msg(inp) = try
                create_master_problem(inp; use_representative_days = true); ""
            catch e
                sprint(showerror, e)
            end
            @test occursin("has 364 days; the year has 365",
                           msg(bad(tsam_day_period = [dmap[1:364]])))
            @test occursin("not one of the 3 periods",
                           msg(bad(tsam_day_period = [vcat(dmap[1:364], 4)])))
            @test occursin("stands for 300.0 days (its weight) but tsam_day_period gives it 299",
                           msg(bad(tsam_day_period = [vcat(dmap[1:299], 2, dmap[301:365])])))
            @test occursin("needs tsam_day_period",
                           msg(bad(tsam_day_period = Vector{Int}[])))
            # Without linking (or storage) no map is needed
            @test msg(bad(tsam_day_period = Vector{Int}[], tsam_inter_period_linking = false)) == ""
            @test msg(sinp([pv, diesel], BatteryConfig[]; tsam_day_period = Vector{Int}[])) == ""
        end

        @testset "TSAM links the battery the master builds as an identical existing one" begin
            # 30 days of three day types in seasonal blocks (10 sunny, 15
            # dark, 5 mild), two years. A 20 MW / 600 MWh battery that
            # exists, or that the master builds for free in the first year:
            # the same cost. The candidate closed each period on itself, so
            # it could not carry the sunny days' surplus to the dark ones.
            Dy = 30
            types = vcat(fill(1, 10), fill(2, 15), fill(3, 5))
            sunday = [max(0.0, sin(pi * (h - 6) / 12)) for h in 0:23]
            dayav = Dict(1 => sunday, 2 => 0.1 .* sunday, 3 => 0.5 .* sunday)
            H = Dy * H24
            yav = reshape(repeat(reduce(vcat, [dayav[t] for t in types]), 2), 2H, 1)
            two(v) = [v, v]
            w3 = [10.0, 15.0, 5.0]
            deg, dod, eff = 0.05, 0.1, 0.9
            old = BatteryConfig("B", [600.0], [20.0], [20.0], [eff], [eff], [dod], [1.0], [0.5],
                                [0.0], [0.0], [0.0], [15.0], [0.0], [0.0], 0.0, 100.0, [1.0e-7],
                                [0.0], false, "AC", [deg], [0.0], [1.0], [0.0], [0.0], [0.0],
                                true, zeros(0, 1))
            li(n) = BatteryTechnologyConfig("New", fill(0.0, n), fill(0.0, n),
                fill(20.0 / n, n), fill(600.0 / n, n), 30.0, 30.0, fill(eff, n), fill(eff, n),
                fill(deg, n), fill(15.0, n), fill(0.5, n), fill(dod, n), fill(1.0, n),
                fill(1.0e-7, n), fill(0.0, n), fill(0.0, n), false, "AC", fill(0.0, n),
                fill(1.0, n), fill(0.0, n), fill(0.0, n), fill(0.0, n), true, zeros(0, n))
            function linp(bats, btechs; starts = [1, 10H24 + 1, 25H24 + 1], w = w3,
                          dmap = types, link = true, net = net1, kw...)
                n = net.num_buses
                first_bus(x) = vcat(x, zeros(n - 1))
                pv = mkgen("PV", "Renewable", "Solar", first_bus(60.0), zeros(n),
                           repeat(yav, 1, n); nb = n, H = 2H)
                diesel = mkgen("Diesel", "Non-renewable", "Diesel", first_bus(100.0),
                               fill(1.0e-3, n), ones(2H, n); nb = n, H = 2H)
                MasterProblemInput(;
                    years = [2025, 2026], network = net, generators = [pv, diesel],
                    batteries = bats, battery_technologies = btechs,
                    base_demand = fill(5.0 / net.num_nodes, 2H, net.num_nodes),
                    target_re_penetration = 0.0, initial_re_penetration = 0.0,
                    loss_of_load_penalty = 0.01, reserve_margin = 0.0,
                    reserve_static_default_ratio = 0.0, max_curtailment_ratio = 1.0,
                    hours_per_year = two(H), use_tsam = true, tsam_inter_period_linking = link,
                    tsam_period_start_hours = [starts, starts .+ H],
                    tsam_period_weights = two(w), tsam_day_period = two(dmap),
                    verbose = false, kw...)
            end
            em, ev = master1(linp([old], BatteryTechnologyConfig[]))
            nm, nv = master1(linp(BatteryConfig[], [li(1)]))
            cost = objective_value(em)
            @test objective_value(nm) ≈ cost rtol = 1e-6
            # Closed on themselves the two are alike too, and dearer
            ucost = objective_value(first(master1(linp([old], BatteryTechnologyConfig[]; link = false))))
            um, uv = master1(linp(BatteryConfig[], [li(1)]; link = false))
            @test objective_value(um) ≈ ucost rtol = 1e-6
            @test ucost > 1.05 * cost
            @test isempty(uv.inter_period_bat_tech_soc) && isempty(mvals(um, "bt_soc_inter"))
            # Three periods with the day map give the plan of every day
            days = [(d - 1) * H24 + 1 for d in 1:Dy]
            fm, _ = master1(linp(BatteryConfig[], [li(1)]; starts = days, w = ones(Dy),
                                 dmap = collect(1:Dy)))
            @test objective_value(nm) ≈ objective_value(fm) rtol = 1e-6

            # No energy is created over the year, and the level stays within
            # the energy built, degraded in the second year
            for y in 1:2
                per(pfx) = [sum(mvals(nm, "$(pfx)_y$(y)_d$(k)[")) for k in 1:3]
                @test w3' * per("bat_tech_dis") > 1.0
                @test w3' * per("bat_tech_dis") ≈ eff^2 * (w3' * per("bat_tech_ch")) rtol = 1e-6
                Δ = [value(variable_by_name(nm, "bt_soc_delta_y$(y)_bt1_n1_p$k")) for k in 1:3]
                @test w3' * Δ ≈ 0.0 atol = 1e-5
                @test Δ[1] > 1.0 && Δ[2] < -1.0
                S = nv.inter_period_bat_tech_soc[y]
                @test length(S) == Dy
                E = 600.0 * (1 - deg)^(y - 1)
                @test all(dod * E - 1e-5 <= value(S[(1, 1, d)]) <= E + 1e-5 for d in 0:(Dy - 1))
            end
            row(m, nm_) = only(c for c in all_constraints(m; include_variable_in_set_constraints = false)
                               if name(c) == nm_)
            cap2 = variable_by_name(nm, "cap_bt_en_y2_bt1_n1")
            nc(m, c, v) = ESFEX.JuMP.normalized_coefficient(row(m, c), v)
            @test nc(nm, "bt_soc_inter_y2_bt1_n1_max_d7", cap2) ≈ -1.0
            @test nc(nm, "bt_soc_inter_y2_bt1_n1_min_d7", cap2) ≈ -dod
            @test ESFEX.constraint_family("bt_soc_inter_y1_bt1_n1_max_d0",
                ESFEX.CONSTRAINT_FAMILY_INDEX).id == "storage_inter_day"

            # `inter_period_linking = false`: that battery or technology closes
            # each period on itself, whatever the others do
            off(b) = ESFEX.with_fields(b; inter_period_linking = false)
            @test old.inter_period_linking && li(1).inter_period_linking
            om, ov = master1(linp([off(old)], BatteryTechnologyConfig[]))
            @test objective_value(om) ≈ ucost rtol = 1e-6
            @test isempty(ov.inter_period_soc) && isempty(mvals(om, "soc_inter"))
            om, ov = master1(linp(BatteryConfig[], [off(li(1))]))
            @test objective_value(om) ≈ ucost rtol = 1e-6
            @test isempty(ov.inter_period_bat_tech_soc) && isempty(mvals(om, "bt_soc_inter"))
            half(b) = ESFEX.with_fields(b; capacity = [300.0], max_charge_power = [10.0],
                                        max_discharge_power = [10.0])
            rows(m, pfx) = count(c -> startswith(name(c), pfx),
                all_constraints(m; include_variable_in_set_constraints = false))
            bm, bv = master1(linp([half(old), off(half(old))], [li(1), off(li(1))]))
            @test keys(bv.inter_period_soc[1]) == Set((1, 1, d) for d in 0:(Dy - 1))
            @test keys(bv.inter_period_bat_tech_soc[1]) == Set((1, 1, d) for d in 0:(Dy - 1))
            @test rows(bm, "bat_soc_cyclic_") == rows(bm, "bat_soc_link_") > 0
            @test rows(bm, "bt_soc_cyc_") == rows(bm, "bt_soc_link_") > 0

            # A scenario of the stochastic master links its own periods
            sm, sv = master1(linp(BatteryConfig[], [li(1)]); mult = ScenarioMultipliers())
            @test objective_value(sm) ≈ cost rtol = 1e-6
            @test length(sv.inter_period_bat_tech_soc[1]) == Dy

            # A zone of two nodes: one state for the site
            net2 = NetworkConfig(2, 2, [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                                       BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)],
                [1, 2], [0 500.0; 500.0 0], zeros(2, 2), 100.0, 0.4, 220.0, 0.6, 1,
                [0.0, 0.0], [0.0, 0.0],
                [TransmissionLineData("l1", 1, 2, 100.0, 0.1, 0.0, 0.0, 500.0, 220.0, 1, 50.0, "AC")],
                TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
            zm, zv = master1(linp(BatteryConfig[], [li(2)]; net = net2,
                                  investment_zones = [[1, 2]]))
            @test objective_value(zm) ≈ cost rtol = 1e-6
            @test length(zv.inter_period_bat_tech_soc[1]) == Dy

            # Nothing to link (no energy can be built): no day map needed
            none = ESFEX.with_fields(li(1); invest_max_power = [0.0], invest_max_capacity = [0.0])
            @test create_master_problem(linp(BatteryConfig[], [none]; tsam_day_period = Vector{Int}[],
                )) isa Tuple
        end

        @testset "battery technologies: fixed cost, ramp and availability (master, Benders)" begin
            o = [0.0]
            function li(; fixed = 0.0, ramp = 0.0, avail = zeros(0, 1), money = 1.0)
                BatteryTechnologyConfig("LiNew", [1.0e-4 * money], [1.0e-5 * money], [50.0],
                    [200.0], 1.0, 8.0,
                    [0.95], [0.95], o, [15.0], [0.5], [0.0], [1.0], o, o, [1.0e-7 * money], false,
                    "AC", o, [1.0], [ramp], [ramp], [fixed], true, avail)
            end
            built(m) = sum(mvals(m, "bat_tech_pow_inv"))
            # The fixed cost enters each year's cost of the power built
            inp0 = bat_master(BatteryConfig[], spike; btechs = [li()],
                              reserve_static_default_ratio = 0.0)
            inp1 = bat_master(BatteryConfig[], spike; btechs = [li(fixed = 1.0e-3)],
                              reserve_static_default_ratio = 0.0)
            m0, _, _ = create_master_problem(inp0; use_representative_days = true)
            m1, _, _ = create_master_problem(inp1; use_representative_days = true)
            pv(m) = only(v for v in all_variables(m) if name(v) == "bat_tech_pow_inv_y1_bt1[1]")
            @test coefficient(objective_function(m1), pv(m1)) -
                  coefficient(objective_function(m0), pv(m0)) ≈ 1.0e-3 rtol = 1e-9

            # Availability bounds the battery the master builds as the
            # dispatch bounds it: the 20 MW spike takes 40 MW at 50 %.
            avail = reshape([t == 13 ? 0.5 : 1.0 for t in 1:H24], H24, 1)
            for (tech, mw) in ((li(), 20.0), (li(avail = avail), 40.0))
                m, _ = master1(bat_master(BatteryConfig[], spike; btechs = [tech],
                                          reserve_static_default_ratio = 0.0))
                @test built(m) ≈ mw rtol = 1e-6
            end
            # Benders reaches the monolithic optimum with every field set. The
            # costs are in $, as in a run: in M$ they are the size of the
            # solver's tolerances (1e-7, absolute), and the best plan stayed
            # 3e-6 above the lower bound however many iterations it had
            usd = 1.0e6
            for tech in (li(fixed = 100.0, money = usd), li(avail = avail, money = usd),
                         li(ramp = 0.25, money = usd)),
                    bats in (BatteryConfig[], [mkbat(ramp = 0.25, avail = avail)])
                inp = bat_master(bats, spike; btechs = [tech], money = usd,
                                 reserve_static_requirement = Dict(1 => 5.0))
                model, _ = master1(inp)
                br = run_benders_decomposition(inp; max_iterations = 60, tolerance = 1e-7,
                                               verbose_benders = false)
                @test br.gap < 1e-6
                @test br.objective ≈ objective_value(model) rtol = 1e-6
            end
        end

        @testset "the master chooses the level each day starts and ends at" begin
            # The gas unit falls 19 MW short in the first four hours: 76 MWh
            # from a battery that starts the day with 80. Held at soc_initial
            # (0.5), 100 MWh gave 47.5 and the master shed the rest, or built
            # twice the energy.
            early = vcat(fill(59.0, 4), fill(20.0, 20))
            o = [0.0]
            li(soc0) = BatteryTechnologyConfig("LiNew", [1.0e-4], [1.0e-4], [50.0], [200.0],
                1.0, 8.0, [0.95], [0.95], o, [15.0], [soc0], [0.0], [1.0], o, o, [1.0e-7],
                false, "AC", o, [1.0], o, o, o, true, zeros(0, 1))
            costs = Float64[]
            for soc0 in (0.0, 0.5, 1.0)
                existing = ESFEX.with_fields(mkbat(); soc_initial = [soc0])
                for (bats, btechs, var) in (([existing], BatteryTechnologyConfig[], "op_y1_d1_bat_soc["),
                                            (BatteryConfig[], [li(soc0)], "bat_tech_soc_y1_d1["))
                    inp = bat_master(bats, early; btechs, reserve_static_default_ratio = 0.0)
                    m, _ = master1(inp)
                    shed = mvals(m, "op_y1_d1_ll[")
                    @test length(shed) == H24 && sum(shed) <= 1e-6
                    soc = mvals(m, var)
                    @test length(soc) == H24 + 1
                    @test first(soc) >= 80.0 - 1e-6
                    @test last(soc) ≈ first(soc) atol = 1e-6
                    isempty(btechs) || @test sum(mvals(m, "bat_tech_cap_inv")) ≈ 80.0 rtol = 1e-6
                    push!(costs, objective_value(m))
                    br = run_benders_decomposition(inp; max_iterations = 60, tolerance = 1e-7,
                                                   verbose_benders = false)
                    @test br.objective ≈ objective_value(m) rtol = 1e-6
                end
            end
            # soc_initial says nothing to the master
            @test costs[1] ≈ costs[3] ≈ costs[5]
            @test costs[2] ≈ costs[4] ≈ costs[6]
        end

        # ── Fixed O&M per MW-year (round 9, F9) ─────────────────────────────
        # Coal (100 MW, cheap) and gas (40 MW, dear) on one bus; gas pays
        # `fixed` per MW of power in service per year. It was charged per
        # MWh produced, so a unit that did not run paid nothing.
        fo_gas(fixed; kw...) = ESFEX.with_fields(
            mkgen("Gas", "Non-renewable", "Gas", [40.0], [3.0e-5], ones(H24, 1);
                  nb = 1, H = H24); fixed_cost = [fixed], kw...)
        fo_coal() = mkgen("Coal", "Non-renewable", "Coal", [100.0], [1.0e-5],
                          ones(H24, 1); nb = 1, H = H24)
        function fo_dispatch(gas, demand)
            input = PowerSystemInput(;
                name = "fo", year = 2025, network = net1, generators = [fo_coal(), gas],
                batteries = BatteryConfig[], demand = fill(demand, H24, 1),
                temporal = TemporalConfig(H24, 1, H24, 0, H24, H24, 1, 1, 1),
                loss_of_load_penalty = 0.01, reserve_static_default_ratio = 0.0,
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            optimize!(model)
            @test string(termination_status(model)) == "OPTIMAL"
            return model, vars, input
        end
        function fo_master(gas; techs = TechnologyConfig[], bats = BatteryConfig[],
                           demand = 30.0, kw...)
            return MasterProblemInput(;
                years = [2025], network = net1, generators = [fo_coal(), gas],
                batteries = bats, technologies = techs,
                base_demand = fill(demand, H24, 1), target_re_penetration = 0.0,
                initial_re_penetration = 0.0, representative_days_per_year = 1,
                min_day_separation = 1, loss_of_load_penalty = 0.01,
                reserve_static_default_ratio = 0.0, reserve_margin = 0.0,
                verbose = false, kw...)
        end
        fo_tech(fixed) = TechnologyConfig("GT", "Non-renewable", "Gas", [1.0e-3], [50.0],
            ones(H24, 1), [1.0], [1.0], [1.0], [1.0], [0.0], [0.0], [0.0], [2.0e-5],
            [fixed], [0.0], [0.0], [0.0], [25.0], [0.1], [0.0], 50.0, "AC", false, [1.0])

        @testset "generator fixed O&M per MW-year, whether or not it runs" begin
            fc = 1.0e-3
            window = fc * 40.0 * 24 / 8760
            for demand in (30.0, 120.0)        # gas idle, gas running
                m0, v0, i0 = fo_dispatch(fo_gas(0.0), demand)
                m1, v1, i1 = fo_dispatch(fo_gas(fc), demand)
                ran = sum(value.(v1.gen_output[2, 1, :]))
                @test (ran > 1.0) == (demand > 100.0)
                @test objective_value(m1) - objective_value(m0) ≈ window rtol = 1e-6
                res = extract_solution(m1, v1, i1)
                @test res.cost_breakdown.fixed_om_cost ≈ window rtol = 1e-6
                # Same dispatch: a constant does not change the operation
                out(v) = [value(v.gen_output[g, 1, t]) for g in 1:2, t in 1:H24]
                @test out(v1) ≈ out(v0) atol = 1e-6
            end
            # Degraded power in service (age 2 at 10 %/year), none past life
            for (age, life, mw) in ((2.0, 30.0, 40.0 * 0.9^2), (2.0, 1.0, 0.0))
                g = fo_gas(fc; degradation_rate = [0.1], initial_age = [age],
                           life_time = [life])
                m0, _, _ = fo_dispatch(ESFEX.with_fields(g; fixed_cost = [0.0]), 30.0)
                m1, _, _ = fo_dispatch(g, 30.0)
                @test objective_value(m1) - objective_value(m0) ≈ fc * mw * 24 / 8760 atol = 1e-10
            end
        end

        @testset "master fixed O&M per year = 8760/window × the dispatch's" begin
            fc = 1.0e-3
            # Existing unit, degraded unit: the year costs 365 × the day
            for kw in ((;), (; degradation_rate = [0.1], initial_age = [2.0]))
                d0, _, _ = fo_dispatch(fo_gas(0.0; kw...), 30.0)
                d1, _, _ = fo_dispatch(fo_gas(fc; kw...), 30.0)
                m0, _ = master1(fo_master(fo_gas(0.0; kw...)))
                m1, _ = master1(fo_master(fo_gas(fc; kw...)))
                dd = objective_value(d1) - objective_value(d0)
                @test dd > 0
                @test objective_value(m1) - objective_value(m0) ≈ 8760 / 24 * dd rtol = 1e-6
            end
            # Life-extended MW and technology MW built (degraded with age)
            # pay it per year; nothing in the day cost
            old = fo_gas(fc; life_time = [5.0], initial_age = [10.0], invest_cost = [1.0])
            inp = fo_master(old; techs = [fo_tech(fc)], years = [2025, 2026],
                            extendable_generators = [false, true])
            model = ESFEX.Model()
            vars = ESFEX.build_master_variables!(model, inp)
            for y in 1:2
                cost = ESFEX.build_annual_asset_cost(vars, inp, y)
                lev = vars.gen_life_extension[y][2][1]
                @test coefficient(cost, lev) ≈ 1.0 * inp.life_extension_cost_factor + fc rtol = 1e-9
                @test coefficient(cost, vars.tech_investment[1][1][1]) ≈ fc * 0.9^(y - 1) rtol = 1e-9
            end
        end

        @testset "a unit past its lifetime is extended only where it may be" begin
            # Gas (40 MW, age 10, lifetime 5) next to coal, which covers the
            # 30 MW load. Extending the gas unit costs next to nothing.
            old = fo_gas(0.0; life_time = [5.0], initial_age = [10.0], invest_cost = [1.0e-7])
            ext_vars(m) = [v for v in all_variables(m) if startswith(name(v), "gen_life_ext")]

            # No flag: the unit retires at its lifetime (as a PyPSA component
            # at build_year + lifetime). No variable, no capacity, no output
            off = fo_master(old; years = [2025, 2026])
            @test isempty(off.extendable_generators)
            @test !ESFEX.may_extend_generator(off, 1) && !ESFEX.may_extend_generator(off, 2)
            @test !ESFEX.may_extend_battery(off, 1)
            m_off, v_off = master1(off)
            @test isempty(ext_vars(m_off))
            @test all(v_off.gen_life_extension[y][2][1] === nothing for y in 1:2)
            @test iszero(ESFEX.build_cumulative_capacity_expressions(v_off, off, 1)["gen"][2][1])
            # ... and nothing of it in the year's day: only coal is there
            @test !ESFEX.generator_in_year(off, 2, 1, 1) && ESFEX.generator_in_year(off, 1, 1, 1)
            @test isempty(mvals(m_off, "op_y1_d1_gen[2,"))
            @test length(mvals(m_off, "op_y1_d1_gen[1,")) == H24
            r_off = ESFEX.extract_master_solution(m_off, v_off, off)
            @test r_off.cumulative_gen_capacity[1][2][1] ≈ 0.0 atol = 1e-9
            @test r_off.gen_life_extension[1][2][1] == 0.0
            @test r_off.cumulative_gen_capacity[1][1][1] ≈ 100.0 rtol = 1e-9

            # A 140 MW load that coal (100 MW) cannot cover is shed: the
            # retired unit is not there to serve it
            m_short, _ = master1(fo_master(old; demand = 140.0))
            @test maximum(mvals(m_short, "op_y1_d1_ll")) ≈ 40.0 rtol = 1e-6

            # Flagged: one variable per year past the lifetime, bounded by the
            # unit's power and non-increasing; kept in full for that load
            on = fo_master(old; years = [2025, 2026], demand = 140.0,
                           extendable_generators = [false, true])
            @test ESFEX.may_extend_generator(on, 2) && !ESFEX.may_extend_generator(on, 1)
            m_on, v_on = master1(on)
            @test length(ext_vars(m_on)) == 2
            @test all(ESFEX.JuMP.upper_bound(v) ≈ 40.0 for v in ext_vars(m_on))
            @test constraint_by_name(m_on, "cascade_gen_g2_n1_y2") !== nothing
            r_on = ESFEX.extract_master_solution(m_on, v_on, on)
            @test r_on.gen_life_extension[1][2][1] ≈ 1.0 rtol = 1e-6
            @test r_on.cumulative_gen_capacity[1][2][1] ≈ 40.0 rtol = 1e-6
            @test sum(mvals(m_on, "op_y1_d1_ll")) ≈ 0.0 atol = 1e-6
            @test ESFEX.generator_in_year(on, 2, 1, 1)
            @test length(mvals(m_on, "op_y1_d1_gen[2,")) == H24

            # A flag on a unit within its lifetime changes nothing
            young = fo_master(fo_gas(0.0); extendable_generators = [true, true])
            m_y, _ = master1(young)
            @test isempty(ext_vars(m_y))

            # Batteries: the same rule
            oldbat = ESFEX.with_fields(mkbat(); life_time = [5.0], initial_age = [10.0],
                                       invest_cost_power = [1.0e-7])
            bat_ext(m) = [v for v in all_variables(m) if startswith(name(v), "bat_life_ext")]
            b_off = fo_master(fo_gas(0.0); bats = [oldbat])
            mb_off, vb_off = master1(b_off)
            @test isempty(bat_ext(mb_off))
            @test iszero(ESFEX.battery_power_in_service(vb_off, oldbat, 1, 1, 1))
            @test !ESFEX.battery_in_year(b_off, 1, 1, 1)
            @test isempty(mvals(mb_off, "op_y1_d1_bat_"))
            b_on = fo_master(fo_gas(0.0); bats = [oldbat], extendable_batteries = [true])
            @test ESFEX.may_extend_battery(b_on, 1) && ESFEX.battery_in_year(b_on, 1, 1, 1)
            mb_on, _ = master1(b_on)
            @test length(bat_ext(mb_on)) == 1
            @test length(mvals(mb_on, "op_y1_d1_bat_dch")) == H24
        end

        @testset "a retired unit has no day variables and no reservoir" begin
            # A reservoir plant (50 MW, 20 MW-eq of inflow every hour, no
            # spillage) that reaches its lifetime in year 2, next to coal.
            # Its day rows stayed in the model with a zero capacity, so the
            # inflow had no way out and the master was infeasible unless it
            # extended the plant. The dispatch has no reservoir for a retired
            # plant; neither has the master's day now.
            res_plant(age) = ESFEX.with_fields(
                mkgen("Hydro", "Renewable", "Water", [50.0], [0.0], ones(H24, 1);
                      nb = 1, H = H24);
                reservoir_capacity = [5000.0], reservoir_initial_level = [0.5],
                reservoir_min_level = [0.0], reservoir_max_level = [1.0],
                reservoir_inflow = fill(20.0, H24, 1), reservoir_turbine_efficiency = [1.0],
                reservoir_evaporation_rate = [0.0], reservoir_pump_capacity = [0.0],
                reservoir_pump_efficiency = [1.0], reservoir_spillage_allowed = false,
                life_time = [30.0], initial_age = [age])
            two_years(hydro; kw...) = MasterProblemInput(;
                years = [2025, 2026], network = net1, generators = [fo_coal(), hydro],
                batteries = BatteryConfig[], base_demand = fill(60.0, 2 * H24, 1),
                hours_per_year = [H24, H24], target_re_penetration = 0.0,
                initial_re_penetration = 0.0, representative_days_per_year = 1,
                min_day_separation = 1, loss_of_load_penalty = 0.01,
                reserve_static_default_ratio = 0.0, reserve_margin = 0.0,
                verbose = false, kw...)

            inp = two_years(res_plant(29.0))
            @test ESFEX.generator_in_year(inp, 2, 1, 1) && !ESFEX.generator_in_year(inp, 2, 1, 2)
            m, v = master1(inp)                       # optimal: was infeasible
            # Year 1: the plant turbines its inflow; year 2: it is not there
            @test sum(mvals(m, "op_y1_d1_gen[2,")) ≈ 20.0 * H24 rtol = 1e-6
            @test length(mvals(m, "op_y1_d1_res_level")) == H24 + 1
            @test isempty(mvals(m, "op_y2_d1_gen[2,")) && isempty(mvals(m, "op_y2_d1_res_"))
            @test sum(mvals(m, "op_y2_d1_gen[1,")) ≈ 60.0 * H24 rtol = 1e-6
            r = ESFEX.extract_master_solution(m, v, inp)
            @test r.cumulative_gen_capacity[2][2][1] ≈ 0.0 atol = 1e-9

            # Extendable: it stays in both years' days, reservoir included
            ext = two_years(res_plant(29.0); extendable_generators = [false, true])
            @test ESFEX.generator_in_year(ext, 2, 1, 2)
            me, _ = master1(ext)
            @test length(mvals(me, "op_y2_d1_res_level")) == H24 + 1
            @test sum(mvals(me, "op_y2_d1_gen[2,")) ≈ 20.0 * H24 rtol = 1e-6

            # The same plant under construction, in service from year 2 (age
            # -1 in year 1): year 1 has nothing of it, extendable or not,
            # and nothing is retired
            for extendable in (false, true)
                late = two_years(res_plant(-1.0); extendable_generators = [false, extendable])
                @test !ESFEX.generator_in_year(late, 2, 1, 1) &&
                      ESFEX.generator_in_year(late, 2, 1, 2)
                ml, vl = master1(late)
                @test isempty(mvals(ml, "op_y1_d1_gen[2,")) && isempty(mvals(ml, "op_y1_d1_res_"))
                @test sum(mvals(ml, "op_y1_d1_gen[1,")) ≈ 60.0 * H24 rtol = 1e-6
                @test sum(mvals(ml, "op_y2_d1_gen[2,")) ≈ 20.0 * H24 rtol = 1e-6
                @test isempty(mvals(ml, "gen_life_ext"))
                rl = ESFEX.extract_master_solution(ml, vl, late)
                @test rl.cumulative_gen_capacity[1][2][1] == 0.0
                @test rl.cumulative_gen_capacity[2][2][1] ≈ 50.0 rtol = 1e-9
                @test rl.gen_life_extension[1][2][1] == 1.0
            end
        end

        @testset "a unit under construction counts from its year" begin
            # 60 MW of demand, 45 MW of coal and a 40 MW gas unit with a
            # 20 MW / 40 MWh battery that enter service in year 2. Year 1:
            # neither serves, counts as firm capacity nor pays fixed O&M.
            fc = 1.0e-3
            coal = ESFEX.with_fields(fo_coal(); rated_power = [45.0])
            late(age) = ESFEX.with_fields(fo_gas(fc; initial_age = [age], life_time = [30.0]);
                                          degradation_rate = [0.02])
            batt(age) = ESFEX.with_fields(mkbat(fixed = 2.0e-3); life_time = [15.0],
                                          initial_age = [age])
            inp(age) = MasterProblemInput(;
                years = [2025, 2026], network = net1, generators = [coal, late(age)],
                batteries = [batt(age)], base_demand = fill(60.0, 2 * H24, 1),
                hours_per_year = [H24, H24], target_re_penetration = 0.0,
                initial_re_penetration = 0.0, representative_days_per_year = 1,
                min_day_separation = 1, loss_of_load_penalty = 0.01,
                reserve_static_default_ratio = 0.0, reserve_margin = 1.0,
                verbose = false)
            i = inp(-1.0)
            m, v = master1(i)
            @test isempty(mvals(m, "op_y1_d1_gen[2,")) && isempty(mvals(m, "op_y1_d1_bat_"))
            # Year 1: the coal at its 45 MW, the rest unserved; year 2: the
            # gas gives the rest (and what the battery loses)
            @test sum(mvals(m, "op_y1_d1_gen[1,")) ≈ 45.0 * H24 rtol = 1e-6
            @test sum(mvals(m, "op_y2_d1_gen[1,")) + sum(mvals(m, "op_y2_d1_gen[2,")) >=
                  60.0 * H24 - 1e-6
            r = ESFEX.extract_master_solution(m, v, i)
            @test r.cumulative_gen_capacity[1][2] == [0.0]
            @test r.cumulative_gen_capacity[2][2] ≈ [fo_gas(fc).rated_power[1]] rtol = 1e-9
            caps = ESFEX.build_cumulative_capacity_expressions(v, i, 1)
            @test caps["bat_power"][1][1] == 0 && caps["bat_capacity"][1][1] == 0
            # Fixed O&M: none in year 1, the whole rating in year 2
            @test constant(ESFEX.build_annual_asset_cost(v, i, 1)) ≈ 0.0 atol = 1e-12
            @test constant(ESFEX.build_annual_asset_cost(v, i, 2)) ≈
                  fc * fo_gas(fc).rated_power[1] + 2.0e-3 * batt(0.0).max_discharge_power[1] rtol = 1e-9
            # Its construction is decided: it is never retired by its NPV
            m2, v2 = master1(i)
            sol = ESFEX.extract_master_solution(m2, v2, i; unit_operation = true)
            @test !any(u.recommend_retirement for u in unit_npvs(sol, i; npv_threshold = 1.0e12)
                       if (u.unit_type, u.unit_idx) != ("generator", 1))
        end

        @testset "gen_fixed_cost scales generator, technology and battery fixed O&M" begin
            fc = 1.0e-3
            bat = mkbat(fixed = 2.0e-3)
            inp = fo_master(fo_gas(fc); techs = [fo_tech(fc)], bats = [bat])
            model = ESFEX.Model()
            vars = ESFEX.build_master_variables!(model, inp)
            base = ESFEX.build_annual_asset_cost(vars, inp, 1)
            twice = ESFEX.build_annual_asset_cost(vars, inp, 1;
                                                  mult = ScenarioMultipliers(gen_fixed_cost = 2.0))
            @test constant(base) ≈ fc * 40.0 + 2.0e-3 * 20.0 rtol = 1e-9
            @test constant(twice) ≈ 2 * constant(base) rtol = 1e-9
            vt = vars.tech_investment[1][1][1]
            @test coefficient(twice, vt) ≈ 2 * coefficient(base, vt) rtol = 1e-9
            # The scenario's operating input no longer carries it
            si = ESFEX.scenario_master_input(inp, ScenarioMultipliers(gen_fixed_cost = 2.0), 1)
            @test si.generators[2].fixed_cost == [fc]
            # End to end: the stochastic master pays twice the fixed O&M
            m1, _ = master1(fo_master(fo_gas(fc)))
            m0, _ = master1(fo_master(fo_gas(0.0)))
            m2, _ = master1(fo_master(fo_gas(fc)); mult = ScenarioMultipliers(gen_fixed_cost = 2.0))
            m2b, _ = master1(fo_master(fo_gas(0.0)); mult = ScenarioMultipliers(gen_fixed_cost = 2.0))
            @test objective_value(m2) - objective_value(m2b) ≈
                  2 * (objective_value(m1) - objective_value(m0)) rtol = 1e-6
        end

        @testset "Benders = monolithic with generator and technology fixed O&M" begin
            fc = 1.0e-3
            for (gas, techs, demand) in ((fo_gas(fc), [fo_tech(fc)], 160.0),
                                         (fo_gas(fc; life_time = [5.0], initial_age = [10.0],
                                                 invest_cost = [1.0e-3]), [fo_tech(fc)], 120.0))
                inp = fo_master(gas; techs = techs, demand = demand)
                model, _ = master1(inp)
                br = run_benders_decomposition(inp; max_iterations = 60, tolerance = 1e-7,
                                               verbose_benders = false)
                @test br.gap < 1e-6
                @test br.objective ≈ objective_value(model) rtol = 1e-6
            end
        end

        @testset "non-renewable technology output follows its availability (master, Benders)" begin
            # 160 MW against 140 MW existing: a gas technology (dearer to run
            # than the existing units) available at 50 % must build 40 MW to
            # give 20. The master capped a non-renewable technology at its
            # built capacity × 1.0, while the dispatch caps the generator it
            # becomes by its profile.
            gt(avail) = TechnologyConfig("GT", "Non-renewable", "Gas", [1.0e-3], [100.0],
                avail, [1.0], [1.0], [1.0], [1.0], [0.0], [0.0], [0.0], [5.0e-5],
                [0.0], [0.0], [0.0], [0.0], [25.0], [0.0], [0.0], 50.0, "AC", false, [1.0])
            for (avail, mw) in ((ones(H24, 1), 20.0), (fill(0.5, H24, 1), 40.0))
                inp = fo_master(fo_gas(0.0); techs = [gt(avail)], demand = 160.0)
                model, _ = master1(inp)
                @test sum(mvals(model, "tech_inv")) ≈ mw rtol = 1e-6
                br = run_benders_decomposition(inp; max_iterations = 60, tolerance = 1e-7,
                                               verbose_benders = false)
                @test br.gap < 1e-6
                @test br.objective ≈ objective_value(model) rtol = 1e-6
            end
        end

        @testset "Benders master stopped at a limit" begin
            # A master that stops at a limit with a feasible plan is used;
            # its objective is no lower bound. It used to end the iterations.
            MOI = ESFEX.MOI
            m = ESFEX.solver_model(create_optimizer(solver_name = "highs"))
            ESFEX.set_silent(m)
            ESFEX.set_attribute(m, "mip_max_improving_sols", 1)
            ESFEX.set_attribute(m, "presolve", "off")
            # No heuristics, no gap, and large enough that the first
            # improving solution is not the optimum (HiGHS 1.16 solved 30
            # items at once, and took its first solution within 1 %)
            ESFEX.set_attribute(m, "mip_heuristic_effort", 0.0)
            ESFEX.set_attribute(m, "mip_rel_gap", 0.0)
            nk = 120
            w = [mod(7i, 13) + 3 for i in 1:nk]
            v = [mod(11i, 17) + 2 for i in 1:nk]
            x = ESFEX.@variable(m, [1:nk], Bin)
            ESFEX.@constraint(m, sum(w[i] * x[i] for i in 1:nk) <= 2nk)
            ESFEX.@objective(m, Min, -sum(v[i] * x[i] for i in 1:nk))
            n = 30
            optimize!(m)
            @test termination_status(m) == MOI.SOLUTION_LIMIT
            @test ESFEX.limit_with_feasible_point(m)
            bound = ESFEX.objective_bound(m)
            @test bound <= objective_value(m)
            # The MIP bound, or the previous lower bound when it is higher
            @test ESFEX.limited_master_lower_bound(m, Float64[]) ≈ bound
            @test ESFEX.limited_master_lower_bound(m, [bound + 1.0]) ≈ bound + 1.0

            # An LP stopped by the simplex iteration limit: no feasible
            # primal point, but a feasible dual one bounds the optimum
            lp = ESFEX.solver_model(create_optimizer(solver_name = "highs"))
            ESFEX.set_silent(lp)
            ESFEX.set_attribute(lp, "simplex_iteration_limit", 1)
            ESFEX.set_attribute(lp, "presolve", "off")
            y = ESFEX.@variable(lp, [1:n], lower_bound = 0)
            ESFEX.@constraint(lp, [i in 1:n], y[i] >= i)
            ESFEX.@constraint(lp, sum(y) >= 1000)
            ESFEX.@objective(lp, Min, sum(i * y[i] for i in 1:n))
            optimize!(lp)
            @test termination_status(lp) == MOI.ITERATION_LIMIT
            @test !ESFEX.limit_with_feasible_point(lp)
            if ESFEX.dual_status(lp) == MOI.FEASIBLE_POINT
                @test ESFEX.limited_master_lower_bound(lp, [-1.0e9]) ≈
                      ESFEX.dual_objective_value(lp)
            end
            @test ESFEX.limited_master_lower_bound(lp, [1.0e12]) == 1.0e12
        end

        @testset "Benders: day subproblems, shares of the annual rows, battery floor (B25)" begin
            # A case of 25 years, 5 days and 136 buses: θ stayed 0 and the gap at
            # 99.9 %. The master moved batteries it had paid for to buses
            # where a degenerate dual valued power alone at VOLL, and each
            # plan was the vertex of the cuts that promised the most. Two
            # buses, three years, five days, a growth-capped RE target, a
            # curtailment limit, a capacity deficit, PV, engines and
            # batteries.
            ny, nd = 3, 5
            Hy = ny * 8760
            buses2 = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                      BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            line = TransmissionLineData("l1", 1, 2, 10.0, 0.1, 0.0, 0.0, 30.0, 220.0, 1, 50.0,
                                        "AC", 0.0)
            netb = NetworkConfig(2, 2, buses2, [1, 2], [0 10.0; 10.0 0], zeros(2, 2), 100.0,
                0.4, 220.0, 0.6, 1, [0.0, 0.0], [0.0, 0.0], [line], TransformerData[],
                ACDCConverterData[], FrequencyConverterData[], 0.1)
            dayk(h) = mod((h - 1) ÷ 24, 7) / 2
            dem = hcat([30.0 + 5.0 * dayk(h) for h in 1:Hy], [25.0 + 6.0 * (3 - dayk(h)) for h in 1:Hy])
            sunf(h, b) = (6 <= mod(h - 1, 24) < 18 ? 1.0 : 0.0) *
                         (b == 1 ? 0.3 + 0.2 * dayk(h) : 0.9 - 0.2 * dayk(h))
            sun = [sunf(h, b) for h in 1:Hy, b in 1:2]
            o2 = [0.0, 0.0]
            pvb = TechnologyConfig("PV", "Renewable", "Sun", [1.0, 1.0], [500.0, 500.0], sun,
                [1.0, 1.0], [1.0, 1.0], [1.0, 1.0], [1.0, 1.0], o2, o2, o2, o2, o2, o2, o2, o2,
                [25.0, 25.0], o2, o2, 50.0, "AC", false, [1.0, 1.0])
            engb = TechnologyConfig("Eng", "Non-renewable", "Oil", [1.0, 1.0], [300.0, 300.0],
                ones(Hy, 2), [1.0, 1.0], [1.0, 1.0], [1.0, 1.0], [1.0, 1.0],
                o2, o2, o2, [8.0e-5, 8.0e-5], o2, o2, o2, o2, [25.0, 25.0], o2, o2, 50.0, "AC",
                false, [1.0, 1.0])
            lib = BatteryTechnologyConfig("LiNew", [0.15, 0.15], [0.2, 0.2], [50.0, 50.0],
                [200.0, 200.0], 2.0, 8.0, [0.95, 0.95], [0.95, 0.95], o2, [15.0, 15.0],
                [0.5, 0.5], [0.1, 0.1], [1.0, 1.0], o2, o2, [1.0e-6, 1.0e-6], false,
                "AC", o2, [1.0, 1.0], o2, o2, o2, true, zeros(0, 2))
            gensb = [mkgen("Gas", "Non-renewable", "Gas", [45.0, 20.0], [1.0e-4, 1.2e-4],
                           ones(Hy, 2); nb = 2, H = Hy),
                     mkgen("PVold", "Renewable", "Sun", [4.0, 4.0], [0.0, 0.0], sun; nb = 2, H = Hy)]
            inp = MasterProblemInput(years = collect(2025:(2024 + ny)), network = netb,
                generators = gensb, batteries = BatteryConfig[], technologies = [pvb, engb],
                battery_technologies = [lib], base_demand = dem,
                target_re_penetration = 1.0, initial_re_penetration = 0.05,
                min_re_increment = 0.01, max_re_increment = 0.10,
                fre_penetration_loss_penalty = 1e-4, representative_days_per_year = nd,
                min_day_separation = 1, loss_of_load_penalty = 0.0075,
                max_curtailment_ratio = 0.05, verbose = false)
            mono, _ = master1(inp)

            # One subproblem (and one θ) per day. The master shares the
            # year's annual rows out among its days: the RE target, the
            # growth cap, the share the next year's cap is measured from
            # (no year is measured from the last one) and the curtailment
            # limit, each adding up to zero over the year's days
            bm, _, _, btheta, _, bshares = ESFEX.create_benders_master(inp)
            @test sort!(collect(keys(btheta))) == [(y, d) for y in 1:ny for d in 1:nd]
            rows_of(y) = sort!(unique!([string(k[1]) for k in keys(bshares) if k[3] == y]))
            @test rows_of(1) == ["curtailment", "re_cap", "re_share", "re_target"]
            @test rows_of(ny) == ["curtailment", "re_cap", "re_target"]
            @test length(bshares) == nd * (4 * (ny - 1) + 3)
            for row in ("re_target", "re_cap", "re_share", "curtailment")
                sum_row = constraint_by_name(bm, "day_share_$(row)_s1_y1")
                @test ESFEX.JuMP.normalized_rhs(sum_row) == 0.0
                @test all(ESFEX.JuMP.normalized_coefficient(sum_row, bshares[(Symbol(row), 1, 1, d)]) == 1.0
                          for d in 1:nd)
            end
            # A year of one day has nothing to share out
            @test isempty(ESFEX.create_benders_master(
                ESFEX.with_fields(inp; representative_days_per_year = 1))[6])
            # The master without cuts is a valid bound
            ESFEX.set_silent(bm)
            optimize!(bm)
            @test string(termination_status(bm)) == "OPTIMAL"
            @test objective_value(bm) <= objective_value(mono) * (1 + 1e-9)

            # A day subproblem holds its day and its share of each annual
            # row; with every share at zero each day keeps to the limits on
            # its own, which costs the year no less than keeping to them
            # over its days
            setup = ESFEX.benders_setup(inp)
            @test setup.units == sort!(collect(keys(btheta)))
            dsub = ESFEX.create_benders_day_subproblem(inp, setup, 2, 3)
            @test dsub.label == "year 2, day 3"
            @test sort([string(c.key[2]) for c in dsub.copies if c.key[1] === :day_share]) ==
                  ["curtailment", "re_cap", "re_share", "re_target"]
            @test all(c.master === setup.shares[(c.key[2], 1, 2, 3)]
                      for c in dsub.copies if c.key[1] === :day_share)
            plan = zeros(maximum(v -> ESFEX.JuMP.index(v).value, all_variables(setup.master)))
            for (key, mw) in (((:tech, 1), 60.0), ((:tech, 2), 40.0))
                for c in dsub.copies
                    c.key[1] === key[1] && c.key[3] == key[2] &&
                        (plan[ESFEX.JuMP.index(c.master).value] = mw)
                end
            end
            ysub_all = ESFEX.create_benders_subproblem(
                ESFEX.year_master_input(inp, 2), 2, setup.days_by_year[2], setup.vars,
                setup.targets; re_cap_exempt = get(setup.cap_exempt, 2, Float64[]),
                share_years = setup.share_years, weights = setup.weights,
                num_rep = setup.num_rep)
            ESFEX.fix_benders_copies!(ysub_all, c -> plan[ESFEX.JuMP.index(c.master).value])
            @test ESFEX.solve_benders_subproblem!(ysub_all)
            year_cost = objective_value(ysub_all.model)
            outs = [ESFEX.evaluate_benders_day!(
                        ESFEX.create_benders_day_subproblem(inp, setup, 2, d), plan)
                    for d in 1:nd]
            @test all(o.solved for o in outs)
            @test sum(o.cost for o in outs) >= year_cost * (1 - 1e-9)
            # The days' renewable generation is the year's
            @test sum(o.re[1][1] for o in outs) > 0

            br = run_benders_decomposition(inp; max_iterations = 60, tolerance = 1e-7,
                                           verbose_benders = false)
            @test br.gap < 1e-6
            @test br.objective ≈ objective_value(mono) rtol = 1e-6
            # LB ≤ UB, up to the value of the battery floor's sliver
            @test all(br.lb_history .<= br.ub_history .* (1 + 1e-6))

            # With critical days Benders models them too, each day by the
            # days of the year it stands for, as the monolithic master: it
            # modelled the representative days only, each for a fifth of
            # the year, and planned another system
            crit = ESFEX.with_fields(inp; critical_days = 2)
            cdays, cweights, crep = ESFEX.benders_day_plan(crit)
            @test crep == nd && all(length(d) == nd + 2 for d in values(cdays))
            @test cweights == ESFEX.master_day_plan(crit)[2]
            @test sum(cweights) ≈ 365 && cweights[(nd + 1):end] == [1.0, 1.0]
            cmono, _ = master1(crit)
            @test abs(objective_value(cmono) - objective_value(mono)) >
                  3e-5 * objective_value(mono)
            cbr = run_benders_decomposition(crit; max_iterations = 60, tolerance = 1e-7,
                                            verbose_benders = false)
            @test cbr.converged
            @test cbr.objective ≈ objective_value(cmono) rtol = 1e-6
            @test all(cbr.lb_history .<= cbr.ub_history .* (1 + 1e-6))

            # The master's solver options reach the Benders master and the
            # day subproblems (they were built without them). HiGHS: the
            # subproblems on one thread and both with the presolve, unless
            # the options say otherwise
            raw(m, k) = ESFEX.JuMP.get_attribute(m, k)
            ysub(i, v, t) = ESFEX.create_benders_subproblem(i, 1,
                ESFEX.benders_rep_days(i)[1], v, t).model
            dm, dvars, dtargets, _, _ = ESFEX.create_benders_master(inp)
            @test raw(dm, "presolve") == "on"
            dsub = ysub(inp, dvars, dtargets)
            @test raw(dsub, "presolve") == "on" && raw(dsub, "threads") == 1
            opts = ESFEX.with_fields(inp; threads = 2, solver_options = Dict{String, Any}(
                "presolve" => "off", "threads" => 3, "primal_feasibility_tolerance" => 1e-8))
            om, ovars, otargets, _, _ = ESFEX.create_benders_master(opts)
            @test raw(om, "presolve") == "off" && raw(om, "threads") == 3
            @test raw(om, "primal_feasibility_tolerance") == 1e-8
            osub = ysub(opts, ovars, otargets)
            @test raw(osub, "presolve") == "off" && raw(osub, "threads") == 3
            @test raw(osub, "primal_feasibility_tolerance") == 1e-8

            # A lossy line with the quadratic losses (the default: each
            # solve a successive linearisation, in the monolithic master
            # and in every day subproblem): the same plan cost
            lossy = TransmissionLineData("l1", 1, 2, 40.0, 0.1, 0.05, 0.0, 30.0, 220.0, 1,
                                         50.0, "AC", 0.0)
            netl = NetworkConfig(2, 2, buses2, [1, 2], [0 40.0; 40.0 0], zeros(2, 2), 100.0,
                0.4, 220.0, 0.6, 1, [0.0, 0.0], [0.0, 0.0], [lossy], TransformerData[],
                ACDCConverterData[], FrequencyConverterData[], 0.1)
            linp = ESFEX.with_fields(inp; network = netl)
            @test linp.loss_model == "quadratic"
            lmono, _ = master1(linp)
            # The losses cost: not the plan of the lossless line
            @test objective_value(lmono) > objective_value(mono) * (1 + 5e-5)
            lbr = run_benders_decomposition(linp; max_iterations = 80, tolerance = 1e-7,
                                            verbose_benders = false)
            @test lbr.converged
            @test lbr.objective ≈ objective_value(lmono) rtol = 1e-6

            # The battery floor: every site where a battery can be built
            # sees a sliver of one, and nothing else changes
            fsub = ESFEX.create_benders_subproblem(inp, 1, ESFEX.benders_rep_days(inp)[1],
                                                        dvars, dtargets)
            plan = Dict((:tech, 1, 1, 1) => 3.0, (:bat_tech_power, 1, 1, 2) => 7.0,
                        (:bat_tech_energy, 1, 1, 2) => 14.0)
            ESFEX.fix_benders_copies!(fsub, c -> get(plan, c.key, 0.0))
            fixed = Dict(c.key => ESFEX.JuMP.fix_value(c.copy) for c in fsub.copies)
            @test fixed[(:bat_tech_power, 1, 1, 1)] == ESFEX.BENDERS_BATTERY_FLOOR
            @test fixed[(:bat_tech_energy, 1, 1, 1)] == 2 * ESFEX.BENDERS_BATTERY_FLOOR
            @test fixed[(:bat_tech_power, 1, 1, 2)] == 7.0
            @test fixed[(:bat_tech_energy, 1, 1, 2)] == 14.0
            @test fixed[(:tech, 1, 1, 1)] == 3.0 && fixed[(:tech, 1, 2, 2)] == 0.0
            # A year's copies: its states, and the master's renewable
            # generation over demand of the year (the growth cap of the next
            # one is measured from it); nothing of another year
            @test all(c.key[2] == 1 for c in fsub.copies)
            @test count(c -> c.key[1] === :re_ratio, fsub.copies) == 0
            shares = ESFEX.benders_re_share_years(inp, ESFEX.benders_rep_days(inp))
            gsub = ESFEX.create_benders_subproblem(inp, 2, ESFEX.benders_rep_days(inp)[2],
                                                        dvars, dtargets; share_years = shares)
            @test sort([c.key for c in gsub.copies if c.key[1] === :re_ratio]) ==
                  [(:re_ratio, 1, 1), (:re_ratio, 2, 1)]
            @test constraint_by_name(gsub.model, "re_share_s1_y2") !== nothing
            @test constraint_by_name(gsub.model, "re_max_increment_s1_y2") !== nothing
        end

        @testset "Benders: curtailment above the limit is priced in the subproblems (B26)" begin
            # Cheap PV, dear gas, one bus: within the 5 % limit PV stops at
            # 700/13 MW.
            o = [0.0]
            sun = reshape(vcat(zeros(6), [0.25, 0.5, 0.75], ones(6), [0.75, 0.5, 0.25],
                               zeros(6)), H24, 1)
            pv = TechnologyConfig("PV", "Renewable", "Sun", [0.001], [1000.0], sun,
                                  [1.0], [1.0], [1.0], [1.0], o, o, o, o, o, o, o, o,
                                  [25.0], o, o, 50.0, "AC", false, [1.0])
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [1.0e-3], ones(H24, 1);
                        nb = 1, H = H24)
            inp = MasterProblemInput(years = [2025], network = net1, generators = [gas],
                batteries = BatteryConfig[], technologies = [pv],
                base_demand = fill(50.0, H24, 1), target_re_penetration = 0.0,
                initial_re_penetration = 0.0, max_curtailment_ratio = 0.05,
                curtailment_cost = 1.0e-5, representative_days_per_year = 1,
                min_day_separation = 1, verbose = false)

            bm, bvars, targets, _, _ = ESFEX.create_benders_master(inp)

            # A plan above the limit: its year curtails above it no more than
            # it must and pays for that as the monolithic master does. The
            # year subproblem is the monolithic master's year at that plan:
            # the same excess and the same operating cost
            days = ESFEX.benders_rep_days(inp)[1]
            ysp = ESFEX.create_benders_subproblem(inp, 1, days, bvars, targets)
            pv_copy = only(ysp.copies)
            @test pv_copy.key == (:tech, 1, 1, 1)
            function year_at(mw)
                ESFEX.fix_benders_copies!(ysp, c -> mw)
                @test ESFEX.solve_benders_subproblem!(ysp)
                return objective_value(ysp.model)
            end
            q100 = year_at(100.0)
            excess = only(ESFEX.curtailment_excess(ysp.model))
            @test excess.excess_mwh > 1.0
            @test excess.price == ESFEX.curtailment_excess_penalty(inp, 1)
            @test ESFEX.benders_cost_terms(ysp.model)["curtailment above the limit"] ≈
                  excess.price * excess.excess_mwh rtol = 1e-6
            fm, fv, _ = create_master_problem(inp; use_representative_days = true)
            ESFEX.set_silent(fm)
            fix(fv.tech_investment[1][1][1], 100.0; force = true)
            optimize!(fm)
            @test only(ESFEX.curtailment_excess(fm)).excess_mwh ≈ excess.excess_mwh rtol = 1e-6
            @test q100 ≈ sum(value, fv.operational_costs[1]) rtol = 1e-6
            # A cut bounds the year's cost at every plan and is exact up to
            # the next plan at which the day changes (those at which the PV
            # of an hour passes the load: 50, 66.7, 100 and 200 MW)
            q120 = year_at(120.0)
            cut = ESFEX.benders_subproblem_cut(ysp)
            grad = only(cut.gradient)
            @test first(grad) == pv_copy.master
            at(mw) = cut.intercept + last(grad) * mw
            @test at(120.0) ≈ q120 rtol = 1e-9
            @test year_at(121.0) ≈ at(121.0) rtol = 1e-6
            @test q100 >= at(100.0) * (1 - 1e-9)
            # Within the limit there is no excess, and the cut still bounds
            @test year_at(40.0) >= at(40.0)
            @test isempty(ESFEX.curtailment_excess(ysp.model))
            @test value(only(ysp.model.ext[:curtailment_excess]).excess) ≈ 0.0 atol = 1e-6

            # Level-set regularisation: once there is an upper bound, the
            # subproblems are solved at a plan inside the master's level set;
            # the run still reaches the monolithic optimum and returns its
            # plan
            mono, mvars = master1(inp)
            local br
            @test_logs (:info, r"solved inside the level set") match_mode = :any begin
                br = run_benders_decomposition(inp; max_iterations = 40, tolerance = 1e-7,
                                               verbose_benders = true)
            end
            @test br.gap < 1e-6
            @test br.objective ≈ objective_value(mono) rtol = 1e-6
            @test br.solution.tech_investment[1][1][1] ≈ value(mvars.tech_investment[1][1][1]) rtol = 1e-6
            @test all(br.lb_history .<= br.ub_history .* (1 + 1e-6))
        end

        @testset "Benders: the days share the year's curtailment limit and CO2 budget" begin
            # One bus, two years of four days, cheap PV against dear gas,
            # sunny and dull days by the day of the week. The year keeps to
            # its 5 % curtailment limit as a whole: the sunny days curtail
            # more than 5 % of what they generate and the dull days less.
            ny, nd = 2, 4
            Hy = ny * 8760
            o = [0.0]
            dayk(h) = mod((h - 1) ÷ 24, 7) / 6
            shape = vcat(zeros(6), [0.25, 0.5, 0.75], ones(6), [0.75, 0.5, 0.25], zeros(6))
            sun = reshape([shape[mod1(h, 24)] * (0.3 + 0.7 * dayk(h)) for h in 1:Hy], Hy, 1)
            pv = TechnologyConfig("PV", "Renewable", "Sun", [0.001], [1000.0], sun,
                [1.0], [1.0], [1.0], [1.0], o, o, o, o, o, o, o, o, [25.0], o, o, 50.0, "AC",
                false, [1.0])
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [1.0e-3], ones(Hy, 1);
                        nb = 1, H = Hy)
            mk(; curt = 0.05, kw...) = MasterProblemInput(;
                years = collect(2025:(2024 + ny)), network = net1, generators = [gas],
                batteries = BatteryConfig[], technologies = [pv],
                base_demand = fill(50.0, Hy, 1), target_re_penetration = 0.0,
                initial_re_penetration = 0.0, max_curtailment_ratio = curt,
                curtailment_cost = 1.0e-5, representative_days_per_year = nd,
                min_day_separation = 1, reserve_static_default_ratio = 0.0,
                verbose = false, kw...)
            budget = (fuel_co2 = Dict("Gas" => 0.5),
                      co2_budget_groups = [CO2BudgetGroup("A", [1], 1.0e5, 2.0e-3)])
            inp = mk()
            mono, mv = master1(inp)
            # The limit binds, and so does the budget
            @test objective_value(master1(mk(curt = 1.0))[1]) < 0.9 * objective_value(mono)
            @test objective_value(mono) < 0.99 * objective_value(master1(mk(curt = 0.0))[1])
            @test objective_value(master1(mk(; budget...))[1]) > 2 * objective_value(mono)
            pv_mono = value(mv.tech_investment[1][1][1])
            @test pv_mono > 50.0

            # Each day alone at the monolithic plan (its share of the limit
            # at zero) curtails above the limit and pays for it: the year
            # as a whole does not
            setup = ESFEX.benders_setup(inp)
            @test count(k -> k[1] === :curtailment, keys(setup.shares)) == ny * nd
            plan = zeros(maximum(v -> ESFEX.JuMP.index(v).value, all_variables(setup.master)))
            days1 = [ESFEX.create_benders_day_subproblem(inp, setup, 1, d) for d in 1:nd]
            pv_copy = only(c for c in days1[1].copies if c.key == (:tech, 1, 1, 1))
            plan[ESFEX.JuMP.index(pv_copy.master).value] = pv_mono
            alone = [ESFEX.evaluate_benders_day!(sp, plan) for sp in days1]
            @test all(d.solved for d in alone)
            @test ESFEX.curtailment_excess_mwh(mono) == 0.0
            @test sum(d.excess[1][4] for d in alone) > 1.0
            @test sum(d.cost for d in alone) > 1.001 * sum(value, mv.operational_costs[1])
            @test isempty(ESFEX.benders_year_excess(
                [(d.excess[1][1:3]..., 0.0, d.excess[1][5:6]...) for d in alone]))
            @test only(ESFEX.benders_year_excess(reduce(vcat, [d.excess for d in alone]))).excess_mwh ≈
                  sum(d.excess[1][4] for d in alone)

            # The decomposition plans what the monolithic master plans: the
            # master moves each day's share of the limit and of the budget
            for case in (inp, mk(critical_days = 2), mk(; budget...),
                         mk(; curt = 1.0, budget...))
                ref, rv = master1(case)
                br = run_benders_decomposition(case; max_iterations = 40, tolerance = 1e-7,
                                               verbose_benders = false)
                @test br.converged
                @test br.objective ≈ objective_value(ref) rtol = 1e-6
                @test br.solution.tech_investment[1][1][1] ≈
                      value(rv.tech_investment[1][1][1]) rtol = 1e-4
                @test br.curtailment_excess_mwh == 0.0
            end
            # The budget's shares: fractions of it that add up to one
            cm, _, _, _, _, cshares = ESFEX.create_benders_master(mk(; budget...))
            parts = [cshares[(:co2, 1, 1, d)] for d in 1:nd]
            @test all(ESFEX.JuMP.lower_bound(v) == 0.0 for v in parts)
            @test name(parts[2]) == "day_share_co2_A_y1_d2"
            @test normalized_rhs(constraint_by_name(cm, "day_share_co2_A_y1")) == 1.0
        end

        @testset "Benders: the days in worker processes" begin
            # The one-bus case of the shared curtailment limit, its eight
            # days dealt out between two worker processes: the same plan,
            # cost and iterations as in this process alone
            ny, nd = 2, 4
            Hy = ny * 8760
            o = [0.0]
            dayk(h) = mod((h - 1) ÷ 24, 7) / 6
            shape = vcat(zeros(6), [0.25, 0.5, 0.75], ones(6), [0.75, 0.5, 0.25], zeros(6))
            sun = reshape([shape[mod1(h, 24)] * (0.3 + 0.7 * dayk(h)) for h in 1:Hy], Hy, 1)
            pv = TechnologyConfig("PV", "Renewable", "Sun", [0.001], [1000.0], sun,
                [1.0], [1.0], [1.0], [1.0], o, o, o, o, o, o, o, o, [25.0], o, o, 50.0, "AC",
                false, [1.0])
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [1.0e-3], ones(Hy, 1);
                        nb = 1, H = Hy)
            inp = MasterProblemInput(;
                years = collect(2025:(2024 + ny)), network = net1, generators = [gas],
                batteries = BatteryConfig[], technologies = [pv],
                base_demand = fill(50.0, Hy, 1), target_re_penetration = 0.0,
                initial_re_penetration = 0.0, max_curtailment_ratio = 0.05,
                curtailment_cost = 1.0e-5, representative_days_per_year = nd,
                min_day_separation = 1, reserve_static_default_ratio = 0.0,
                verbose = false)
            D = ESFEX.Distributed
            @test D.nprocs() == 1
            here = run_benders_decomposition(inp; max_iterations = 40, tolerance = 1e-7,
                                             verbose_benders = false)
            there = run_benders_decomposition(inp; max_iterations = 40, tolerance = 1e-7,
                                              verbose_benders = false, processes = 2,
                                              record_unit_operation = true)
            @test there.converged
            @test there.iterations == here.iterations
            @test there.objective ≈ here.objective rtol = 1e-9
            @test there.solution.tech_investment[1][1][1] ≈
                  here.solution.tech_investment[1][1][1] rtol = 1e-6
            # The units' operation comes back from the processes
            @test sum(sum(values(u.energy)) for u in there.solution.unit_operation) > 0
            @test D.nprocs() == 1                       # closed when the run ends
            @test_throws ErrorException run_benders_decomposition(inp; processes = -1)
            # 0 = as many as CPU threads, and never more than one per day
            @test ESFEX.benders_process_count(0, 3) == min(Sys.CPU_THREADS, 3)
            @test ESFEX.benders_process_count(0, 10^6) == Sys.CPU_THREADS
            @test ESFEX.benders_process_count(5, 3) == 3
            @test ESFEX.benders_process_count(2, 30) == 2
            @test ESFEX.benders_process_count(1, 30) == 1
            @test_throws ErrorException ESFEX.benders_process_count(-1, 30)

            # Each process answers for its own days, as this process does
            # for all of them
            setup = ESFEX.benders_setup(inp)
            evaluate, link, close = ESFEX.benders_days_in_processes(inp, setup, 3;
                record_operation = false, debug_lp_dir = "")
            pids = D.workers()
            @test length(pids) == 3
            ev0, link0, _ = ESFEX.benders_days_here(inp, setup; record_operation = false,
                                                    debug_lp_dir = "")
            @test sort(link) == sort(link0)
            plan = zeros(maximum(v -> ESFEX.JuMP.index(v).value, all_variables(setup.master)))
            far, near = evaluate(plan, 1), ev0(plan, 1)
            @test sort!(collect(keys(far))) == setup.units
            @test all(far[u].solved && far[u].cost ≈ near[u].cost for u in setup.units)
            @test all(far[u].gradient == near[u].gradient for u in setup.units)
            # A process that ends: an error that names it, and the others
            # close
            D.remote_do(exit, pids[3])
            err = try
                evaluate(plan, 2)
                nothing
            catch e
                e
            end
            @test err isa ErrorException
            @test occursin("worker process $(pids[3]) ended while solving its days", err.msg)
            close()
            @test D.nprocs() == 1

            # What a process logs is logged here, at its level
            wl = ESFEX.BendersWorkerLog(Int(Base.CoreLogging.Info.level))
            Base.CoreLogging.with_logger(wl) do
                @warn "a day did not solve" day = 3
                @info "a day solved"
                @debug "not from ESFEX: dropped"
            end
            @test [(r[1], r[2]) for r in wl.records] ==
                  [(1000, "a day did not solve\n  day = 3"), (0, "a day solved")]
            @test_logs (:warn, "a day did not solve\n  day = 3") (:info, "a day solved") ESFEX.log_benders_worker_records(wl.records)
        end

        @testset "Benders: plans above the curtailment limit (S29)" begin
            # A 25-year run held its upper bound from iteration 10 to
            # 50: a year above its curtailment limit gave a feasibility cut
            # and no bound. Four one-day years, load growing at bus 1, the
            # wind cheaper at bus 2 behind a 30 MW line: the copper-plate
            # bound builds more there than the line lets the years use
            # within 5 %. The first bound came at iteration 14 of 18. A year
            # above the limit pays for it now, as in the monolithic master:
            # every iteration gives a bound.
            NY = 4
            H = 24 * NY
            buses2 = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                      BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            line = TransmissionLineData("l1", 1, 2, 30.0, 0.1, 0.0, 0.0, 100.0, 220.0, 1,
                                        50.0, "AC", 0.0)
            net2 = NetworkConfig(2, 2, buses2, [1, 2], [0 30.0; 30.0 0], zeros(2, 2), 100.0,
                0.4, 220.0, 0.6, 1, [0.0, 0.0], [0.0, 0.0], [line], TransformerData[],
                ACDCConverterData[], FrequencyConverterData[], 0.1)
            o = [0.0, 0.0]
            l = [1.0, 1.0]
            sun = repeat(vcat(zeros(6), [0.25, 0.5, 0.75], ones(6), [0.75, 0.5, 0.25],
                              zeros(6)), NY)
            wind = repeat(0.5 .+ 0.4 .* sin.(range(0, 2pi, length = 24)), NY)
            pv = TechnologyConfig("PV", "Renewable", "Sun", [0.001, 0.001], [0.0, 1000.0],
                hcat(sun, sun), l, l, l, l, o, o, o, o, o, o, o, o, [25.0, 25.0], o, o, 50.0,
                "AC", false, l)
            wd = TechnologyConfig("Wind", "Renewable", "Wind", [0.0016, 0.0013],
                [1000.0, 1000.0], hcat(wind, wind), l, l, l, l, o, o, o, o, o, o, o, o,
                [25.0, 25.0], o, o, 50.0, "AC", false, l)
            gas = mkgen("Gas", "Non-renewable", "Gas", [200.0, 0.0], [1.0e-3, 0.0],
                        ones(H, 2); nb = 2, H = H)
            inp = MasterProblemInput(years = collect(2025:2024 + NY), network = net2,
                generators = [gas], batteries = BatteryConfig[], technologies = [pv, wd],
                base_demand = hcat(vcat([fill(60.0 * (1 + 0.15k), 24) for k in 0:NY-1]...),
                                   fill(15.0, H)),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                max_curtailment_ratio = 0.05, curtailment_cost = 1.0e-5,
                representative_days_per_year = 1, min_day_separation = 1,
                hours_per_year = fill(24, NY), rep_day_offsets = [0],
                loss_model = "none", verbose = false)
            mono, _ = master1(inp)
            br = run_benders_decomposition(inp; max_iterations = 40, tolerance = 1e-6,
                                           verbose_benders = false)
            @test br.gap < 1e-6
            @test br.objective ≈ objective_value(mono) rtol = 1e-6
            @test all(isfinite, br.ub_history)
            @test br.iterations <= 15
            @test br.curtailment_excess_mwh == 0.0

            # The best plan is recovered when a later cut cuts it off by more
            # than the solver's tolerance (a run aborted there)
            m = ESFEX.JuMP.Model(ESFEX.HiGHS.Optimizer)
            ESFEX.JuMP.set_silent(m)
            ESFEX.JuMP.@variable(m, 0 <= x <= 10)
            ESFEX.JuMP.@variable(m, t >= 0)
            ESFEX.JuMP.@constraint(m, t >= 5 - x)
            ESFEX.JuMP.@constraint(m, 1.0e7 * x <= 1.0e7 * 0.5 - 1.0,
                                   base_name = "benders_cut_y1_iter2")
            ESFEX.JuMP.@objective(m, Min, x + t)
            opt = ESFEX.JuMP.optimizer_with_attributes(ESFEX.HiGHS.Optimizer,
                                                       "output_flag" => false)
            @test_logs (:warn, r"within 1e-6 of the plan") match_mode = :any @test(
                ESFEX.recover_benders_plan!(m, Dict(x => 0.5), opt))
            @test value(x) ≈ 0.5 rtol = 1e-5
            @test value(t) ≈ 4.5 rtol = 1e-5
            # A plan the master holds is fixed as it is
            m2 = ESFEX.JuMP.Model(ESFEX.HiGHS.Optimizer)
            ESFEX.JuMP.@variable(m2, 0 <= y <= 10)
            ESFEX.JuMP.@objective(m2, Min, y)
            @test ESFEX.recover_benders_plan!(m2, Dict(y => 3.0), opt)
            @test value(y) == 3.0

            # A plan inside the level set: within the master's rows, priced at
            # the level at most, and the master is left as it was
            m3 = ESFEX.JuMP.Model()
            ESFEX.JuMP.@variable(m3, 0 <= a <= 10)
            ESFEX.JuMP.@variable(m3, 0 <= b <= 10)
            ESFEX.JuMP.@variable(m3, th >= 0)
            ESFEX.JuMP.@constraint(m3, th >= 8 - a - b)
            ESFEX.JuMP.@objective(m3, Min, a + 2b + th)   # optimum: 8
            rows(m) = ESFEX.JuMP.num_constraints(m; count_variable_in_set_constraints = false)
            inside = ESFEX.benders_level_point!(m3, opt, 9.0)
            @test inside[a] + 2 * inside[b] + inside[th] <= 9.0 + 1e-6
            @test inside[th] >= 8 - inside[a] - inside[b] - 1e-6
            @test ESFEX.JuMP.objective_function(m3) == a + 2b + th
            @test rows(m3) == 1
            # No plan is priced below the master's optimum
            @test ESFEX.benders_level_point!(m3, opt, 7.0) === nothing
            @test rows(m3) == 1
        end

        @testset "Curtailment limit: annual, per system, with a tolerance (C28)" begin
            # The limit held every representative day: a Benders run
            # flagged a year curtailing 226.7 GWh against a 580.8 GWh limit
            # because one of its five days curtailed more than 5 %. It is
            # annual now. Two days, 50 then 100 MW of load, 60 MW of
            # existing PV in full sun: day 1 must curtail 10 MW (20 % of its
            # renewable output), day 2 nothing; the year 240/2640 = 9.1 %,
            # within an annual 10 %.
            Hy = 8760
            dem = vcat(fill(50.0, 24, 1), fill(100.0, Hy - 24, 1))
            gas = mkgen("Gas", "Non-renewable", "Gas", [150.0], [1.0e-4], ones(Hy, 1);
                        nb = 1, H = Hy)
            pvold = mkgen("PVold", "Renewable", "Sun", [60.0], [0.0], ones(Hy, 1);
                          nb = 1, H = Hy)
            mk(; kw...) = MasterProblemInput(; years = [2025], network = net1,
                generators = [gas, pvold], batteries = BatteryConfig[],
                technologies = TechnologyConfig[], base_demand = dem,
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                max_curtailment_ratio = 0.10, curtailment_cost = 1.0e-5,
                representative_days_per_year = 2, rep_day_offsets = [0, 24],
                min_day_separation = 1, verbose = false, kw...)
            inp = mk()
            mono, _ = master1(inp)
            @test constraint_by_name(mono, "max_curtailment_s1_y1") !== nothing
            curt = sum(value(v) for v in all_variables(mono)
                       if occursin(r"^op_y1_d\d+_curt\[", name(v)))
            @test curt ≈ 240.0 atol = 1e-6
            # Stochastic: per scenario
            sc = [Scenario("lo", 0.5, ScenarioMultipliers(fuel_cost = 1.0)),
                  Scenario("hi", 0.5, ScenarioMultipliers(fuel_cost = 2.0))]
            sm, _, _, _ = create_stochastic_master_problem(StochasticMasterInput(inp, sc, true))
            ESFEX.set_silent(sm)
            optimize!(sm)
            @test string(termination_status(sm)) == "OPTIMAL"
            @test constraint_by_name(sm, "max_curtailment_sc2_s1_y1") !== nothing
            # TSAM periods count with their weights: day 1 standing for 65
            # days curtails 3.1 % of the year's renewable output, for 300
            # days 15.9 %
            tsam(w) = mk(use_tsam = true, tsam_period_start_hours = [[1, 25]],
                         tsam_period_weights = [w])
            master1(tsam([65.0, 300.0]))
            # Day 1 standing for 300 days curtails 72 000 MWh/yr against a
            # limit of 45 360 (10 % of 453 600 MWh/yr): the existing PV
            # cannot be held within it. The master was INFEASIBLE (a hard
            # limit; a loss-repaired master then kept its PWL solution). The
            # excess is priced now (round 39): the master solves, pays the
            # 26 640 MWh/yr above the limit and warns
            tm, _, _ = create_master_problem(tsam([300.0, 65.0]); use_representative_days = true)
            ESFEX.set_silent(tm)
            @test_logs (:warn, r"system global, year 2025 curtails 26\.64 GWh/yr above its annual curtailment limit \(max_curtailment_ratio = 0\.1 of 453\.6 GWh/yr") match_mode = :any ESFEX.optimize_master!(tm)
            @test string(termination_status(tm)) == "OPTIMAL"
            ex = only(ESFEX.curtailment_excess(tm))
            @test ex.excess_mwh ≈ 26640.0 rtol = 1e-6
            @test ex.re_mwh ≈ 453600.0 rtol = 1e-6
            @test (ex.system, ex.year, ex.scenario) == ("global", 2025, 0)
            exc = only(tm.ext[:curtailment_excess]).excess
            @test name(exc) == "curtailment_excess_s1_y1"
            # Priced in the objective at curtailment_excess_penalty (its floor
            # CURTAILMENT_EXCESS_PENALTY, 10⁴ $/MWh)
            obj = objective_value(tm)
            fix(exc, 26640.0 + 1000.0; force = true)
            optimize!(tm)
            @test objective_value(tm) - obj ≈ 1000.0 * ESFEX.CURTAILMENT_EXCESS_PENALTY rtol = 1e-6
            # MGA / SPORES alternatives curtail above it no more than the
            # cost-optimal plan (as under a hard limit)
            ESFEX.JuMP.unfix(exc)
            ESFEX.JuMP.set_lower_bound(exc, 0.0)
            optimize!(tm)
            ESFEX.hold_curtailment_excess!(tm)
            @test ESFEX.JuMP.upper_bound(exc) ≈ 26640.0 + ESFEX.curtailment_tolerance(453600.0) rtol = 1e-6
            mga = ESFEX.run_mga_spores(tsam([300.0, 65.0]); num_alternatives = 1,
                                       slack_fraction = 0.05)
            @test length(mga.alternatives) == 2
            # Stochastic: per scenario, named in the warning
            ssm, _, _, _ = create_stochastic_master_problem(StochasticMasterInput(
                tsam([300.0, 65.0]), sc, true))
            ESFEX.set_silent(ssm)
            @test_logs (:warn, r"year 2025, scenario 2 curtails 26\.64 GWh/yr") match_mode = :any ESFEX.optimize_master!(ssm)
            @test string(termination_status(ssm)) == "OPTIMAL"
            @test [e.scenario for e in ESFEX.curtailment_excess(ssm)] == [1, 2]
            @test constraint_by_name(ssm, "max_curtailment_sc2_s1_y1") !== nothing
            # Within the limit nothing changes: no excess, and the objective
            # of the hard limit (the excess fixed at 0)
            @test isempty(ESFEX.curtailment_excess(mono))
            mobj = objective_value(mono)
            foreach(e -> fix(e.excess, 0.0; force = true), mono.ext[:curtailment_excess])
            optimize!(mono)
            @test objective_value(mono) ≈ mobj rtol = 1e-9
            # Benders: the year is within its limit, same optimum
            br = run_benders_decomposition(inp; max_iterations = 20, tolerance = 1e-7,
                                           verbose_benders = false)
            @test br.objective ≈ objective_value(mono) rtol = 1e-6

            # Tolerance: a year over its limit by 0.05 MWh/yr (2.6e-4 per
            # day) counts as within it (the slack once had to stay under
            # 1e-6), up to 1e-3 MWh/yr + 1e-6 × its renewable output
            @test ESFEX.curtailment_tolerance(1.0e6) ≈ 1e-3 + 1.0
            bm, bvars, targets, _, _ = ESFEX.create_benders_master(inp)
            days = ESFEX.benders_rep_days(inp)[1]
            function solved_year(i)
                ysp = ESFEX.create_benders_subproblem(i, 1, days, bvars, targets)
                @test isempty(ysp.copies)
                @test ESFEX.solve_benders_subproblem!(ysp)
                return ysp
            end
            y1 = solved_year(mk(max_curtailment_ratio = 240 / 2640 - 1e-7))
            x = only(y1.model.ext[:curtailment_excess]).excess
            @test 0 < value(x) < 0.1
            @test isempty(ESFEX.curtailment_excess(y1.model))
            # Well above the limit it is not within: day 1 curtails 43.8
            # GWh/yr against 5 % of 481.8
            far = mk(max_curtailment_ratio = 0.05)
            y2 = solved_year(far)
            ex2 = only(ESFEX.curtailment_excess(y2.model))
            @test ex2.excess_mwh ≈ 43800.0 - 0.05 * 481800.0 rtol = 1e-6
            @test ex2.re_mwh ≈ 481800.0 rtol = 1e-6
            # A Benders run then pays the excess the monolithic master pays,
            # and warns alike
            fmono, _ = master1(far)
            local fbr
            @test_logs (:warn, r"system global, year 2025 curtails 19\.71 GWh/yr above its annual curtailment limit") match_mode = :any begin
                fbr = run_benders_decomposition(far; max_iterations = 20, tolerance = 1e-7,
                                                verbose_benders = false)
            end
            @test fbr.converged
            @test fbr.objective ≈ objective_value(fmono) rtol = 1e-6
            @test fbr.curtailment_excess_mwh ≈ ESFEX.curtailment_excess_mwh(fmono) rtol = 1e-6
            @test fbr.curtailment_excess_mwh ≈ 19710.0 rtol = 1e-6
            @test br.curtailment_excess_mwh == 0.0
        end

        @testset "Curtailment excess beats the RE shortfall price (M44)" begin
            # The excess above the annual limit was priced at a fixed 10⁴ $/MWh:
            # with a dearer RE shortfall price (penalties.fre_penetration_loss above it,
            # or a stochastic scenario's multiplier) the master curtailed above
            # the limit to meet its RE target. One day, 50 MW of load, cheap
            # candidate PV under a 12-hour sun and a 50 % RE target: meeting it
            # takes 200 MW of PV curtailing two thirds of its output. Within
            # the 5 % limit PV stops near 50 MW and the shortfall is paid.
            o = [0.0]
            sun = reshape(vcat(zeros(6), [0.25, 0.5, 0.75], ones(6), [0.75, 0.5, 0.25],
                               zeros(6)), H24, 1)
            pv = TechnologyConfig("PV", "Renewable", "Sun", [1000.0], [1000.0], sun,
                                  [1.0], [1.0], [1.0], [1.0], o, o, o, o, o, o, o, o,
                                  [25.0], o, o, 50.0, "AC", false, [1.0])
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [100.0], ones(H24, 1);
                        nb = 1, H = H24)
            mk(fre) = MasterProblemInput(years = [2025], network = net1, generators = [gas],
                batteries = BatteryConfig[], technologies = [pv],
                base_demand = fill(50.0, H24, 1), target_re_penetration = 0.5,
                initial_re_penetration = 0.5, re_target_override = Dict((1, 1) => 0.5),
                representative_days_per_year = 1, min_day_separation = 1,
                fre_penetration_loss_penalty = fre, curtailment_cost = 10.0,
                reserve_static_default_ratio = 0.0, max_curtailment_ratio = 0.05,
                verbose = false)
            # 1e6 $/MWh of shortfall: the excess costs 100 × that
            @test ESFEX.curtailment_excess_penalty(mk(1.0e6)) ≈ 1.0e8
            @test ESFEX.curtailment_excess_penalty(mk(100.0)) == ESFEX.CURTAILMENT_EXCESS_PENALTY
            for (fre, mult) in ((1.0e6, nothing),
                                (1000.0, ScenarioMultipliers(penalty_fre_penetration = 1000.0)))
                m, v = master1(mk(fre); mult)
                @test isempty(ESFEX.curtailment_excess(m))
                @test value(v.tech_investment[1][1][1]) < 60.0
            end
        end

        @testset "RE share = renewable / total generation everywhere (R27)" begin
            # The master, Benders and the dispatch target measured the RE
            # share on demand (renewable energy used / demand): load not
            # served counted against it, and storage losses let it pass
            # 100 % while fossil units ran (102–105 % in one case). It is renewable
            # over total generation now: 100 % only without fossil
            # generation. 40 MW of PV against 100 MW of load; when shedding
            # is cheaper than gas only the PV runs.
            pv = mkgen("PV", "Renewable", "Sun", [40.0], [0.0], ones(H24, 1); nb = 1, H = H24)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [1.0e-4], ones(H24, 1);
                        nb = 1, H = H24)
            mk(voll) = MasterProblemInput(years = [2025], network = net1,
                generators = [pv, gas], batteries = BatteryConfig[],
                base_demand = fill(100.0, H24, 1), target_re_penetration = 0.8,
                initial_re_penetration = 0.8, re_target_override = Dict((1, 1) => 0.8),
                representative_days_per_year = 1, min_day_separation = 1,
                loss_of_load_penalty = voll, fre_penetration_loss_penalty = 1.0e-3,
                reserve_static_default_ratio = 0.0, max_curtailment_ratio = 1.0,
                verbose = false)
            for (voll, share, short) in ((1.0e-5, 1.0, 0.0), (10.0, 0.4, 40.0))
                inp = mk(voll)
                m, v = master1(inp)
                res = extract_master_solution(m, v, inp)
                @test res.re_penetration_by_year[1] ≈ share atol = 1e-6
                @test res.re_penetration_by_system["global"][1] ≈ share atol = 1e-6
                # Shortfall (MWh/year) against 80 % of the generation
                @test value(v.slack_re_target[(0, 1, 1)]) ≈ short * 8760 rtol = 1e-6 atol = 1e-3
                br = run_benders_decomposition(inp; max_iterations = 30, tolerance = 1e-7,
                                               verbose_benders = false)
                @test br.objective ≈ objective_value(m) rtol = 1e-6
                @test br.solution.re_penetration_by_year[1] ≈ share atol = 1e-4
                # The dispatch target alike (development mode)
                dinp = PowerSystemInput(name = "re", year = 2025, network = net1,
                    generators = [pv, gas], batteries = BatteryConfig[],
                    demand = fill(100.0, H24, 1),
                    temporal = TemporalConfig(H24, 1, H24, 0, H24, H24, 1, 1, 1),
                    re_penetration_target = 0.8, loss_of_load_penalty = voll,
                    fre_penetration_penalty = 1.0e-3,
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                dm, dv = create_power_system(dinp)
                optimize!(dm)
                @test string(termination_status(dm)) == "OPTIMAL"
                @test extract_solution(dm, dv, dinp).re_penetration ≈ share atol = 1e-6
                @test value(only(dv.re_target_shortfall[1])) ≈ short * H24 atol = 1e-6
            end
            # The growth cap's allowance: a share times this year's demand,
            # or last year's renewable generation scaled by the demand growth
            @test ESFEX.re_cap_prev_allowance(0.3, 100.0) ≈ 30.0
            @test ESFEX.re_cap_prev_allowance((50.0, 80.0), 100.0) ≈ 62.5
        end

        @testset "master: scheduled outages on the representative days (R27)" begin
            # In one case a solar fleet of 729 MW is out until each park is
            # commissioned (full-year potential 1.18 TWh, 0.58 TWh with the
            # outages) and another unit from hour 5112. The dispatch folds the
            # outage_schedule into availability; the master ignored it, so
            # it counted 1.18 TWh (RE 15.0 % against the dispatch's 12.1 %).
            H = 8760
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [1.0e-5], ones(H, 1);
                        nb = 1, H = H)
            oil = mkgen("Oil", "Non-renewable", "Oil", [100.0], [1.0e-4], ones(H, 1);
                        nb = 1, H = H)
            pv = mkgen("PV", "Renewable", "Sun", [30.0], [0.0], ones(H, 1); nb = 1, H = H)
            half = ones(H); half[1:24] .= 0.5          # the whole unit at 50 %
            dark = ones(H); dark[1:12] .= 0.0          # at its node (1), first 12 h
            inp = MasterProblemInput(years = [2025], network = net1,
                generators = [gas, oil, pv], batteries = BatteryConfig[mkbat()],
                base_demand = fill(100.0, H, 1), target_re_penetration = 0.0,
                initial_re_penetration = 0.0, representative_days_per_year = 1,
                min_day_separation = 1, rep_day_offsets = [0],
                reserve_static_default_ratio = 0.0, verbose = false,
                gen_outage_factors = Dict((1, 0) => half, (3, 1) => dark),
                bat_outage_factors = Dict((1, 0) => fill(0.25, H)))
            m, _ = master1(inp)
            out(g) = [sum(value(v) for v in all_variables(m)
                          if startswith(name(v), "op_y1_d1_gen[$(g),1,$(t)]")) for t in 1:24]
            @test all(out(1) .<= 50.0 + 1e-6)
            @test sum(out(1)) ≈ 24 * 50.0 rtol = 1e-6
            @test out(3) ≈ vcat(zeros(12), fill(30.0, 12)) atol = 1e-6
            day = ESFEX.generators_for_day(inp, 1, 24)
            @test day[1].availability[:, 1] ≈ fill(0.5, 24)
            @test day[2].availability == ones(24, 1)
            @test ESFEX.batteries_for_day(inp, 1, 24)[1].availability ≈ fill(0.25, 24, 1)
            @test ESFEX.existing_vre_available(inp, 1, 1, 24) ≈ [12 * 30.0]
            # Past the factors (or without any) a unit is fully available
            @test ESFEX.master_outage_factor(inp.gen_outage_factors, 1, 1, H + 1) == 1.0
            @test ESFEX.master_outage_factor(inp.gen_outage_factors, 3, 1, 5) == 0.0
            @test ESFEX.master_outage_factor(inp.gen_outage_factors, 3, 2, 5) == 1.0
            # The adequacy credit of a dispatchable unit at its peak steps
            @test ESFEX.firm_capacity_credit(ones(10, 1), 1, 1:4; variable = false,
                                             outage = t -> t <= 2 ? 0.0 : 1.0) ≈ 0.5
            @test ESFEX.firm_capacity_credit(zeros(0, 1), 1, 1:4; variable = false,
                                             outage = t -> 0.5) ≈ 0.5
            # Benders: the same plan and cost
            br = run_benders_decomposition(inp; max_iterations = 30, tolerance = 1e-7,
                                           verbose_benders = false)
            @test br.objective ≈ objective_value(m) rtol = 1e-6
        end

        @testset "Benders: a system that imports from another (R27)" begin
            # Two one-bus systems on a 100 MW line: A has 50 MW of load and
            # no unit, B 10 MW of load and a 100 MW gas unit.
            buses2 = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                      BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            line = TransmissionLineData("l1", 1, 2, 100.0, 0.1, 0.0, 0.0, 30.0, 220.0, 1,
                                        50.0, "AC", 0.0)
            net2 = NetworkConfig(2, 2, buses2, [1, 2], [0 10.0; 10.0 0], zeros(2, 2), 100.0,
                0.4, 220.0, 0.6, 1, [0.0, 0.0], [0.0, 0.0], [line], TransformerData[],
                ACDCConverterData[], FrequencyConverterData[], 0.1)
            gas = mkgen("Gas", "Non-renewable", "Gas", [0.0, 100.0], [1.0e-4, 1.0e-4],
                        ones(H24, 2); nb = 2, H = H24)
            inp = MasterProblemInput(years = [2025], network = net2, generators = [gas],
                batteries = BatteryConfig[],
                base_demand = hcat(fill(50.0, H24), fill(10.0, H24)),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                system_node_ranges = [SystemNodeRange("A", 1, 1, 0.0),
                                      SystemNodeRange("B", 2, 1, 0.0)],
                representative_days_per_year = 1, min_day_separation = 1,
                loss_model = "none", reserve_static_default_ratio = 0.0,
                loss_of_load_penalty = 10.0, verbose = false)
            mono, _ = master1(inp)
            # B's gas serves both loads
            @test objective_value(mono) ≈ 60 * 1.0e-4 * 8760 rtol = 1e-6
            br = run_benders_decomposition(inp; max_iterations = 20, tolerance = 1e-7,
                                           verbose_benders = false)
            @test br.objective ≈ objective_value(mono) rtol = 1e-6
            @test all(br.lb_history .<= br.ub_history .* (1 + 1e-6))
        end

        @testset "representative days stand for the year over the days selected" begin
            # Three days asked, 200 days apart: only two fit in a year. Each
            # day stood for 365 / 3 days, so the year's cost and energy
            # were a third short (T25/B25). With a flat 50 MW load the year
            # costs the same as with two days asked (both fit).
            bus = BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0)
            net = NetworkConfig(1, 1, [bus], [1], zeros(1, 1), zeros(1, 1),
                                100.0, 0.4, 220.0, 0.5, 1, [0.0], [0.0],
                                TransmissionLineData[], TransformerData[],
                                ACDCConverterData[], FrequencyConverterData[], 0.1)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [1.0e-4],
                        ones(8760, 1); nb = 1, H = 8760)
            inp = MasterProblemInput(years = [2025], network = net, generators = [gas],
                batteries = BatteryConfig[], base_demand = fill(50.0, 8760, 1),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 3, min_day_separation = 200,
                loss_of_load_penalty = 10.0, verbose = false)
            nd = length(master_rep_day_offsets(inp))
            @test nd == 2
            @test ESFEX.master_day_plan(inp)[2] ≈ [365.0 / 2, 365.0 / 2]
            @test ESFEX.benders_day_weights(inp, nd) ≈ [365.0 / 2, 365.0 / 2]
            @test ESFEX.master_fuel_day_scale(inp, nd) ≈ 365.0 / 2
            ref, _ = master1(ESFEX.with_fields(inp; representative_days_per_year = 2))
            full = objective_value(ref)
            m, _ = master1(inp)
            @test objective_value(m) ≈ full rtol = 1e-9
            br = run_benders_decomposition(inp; max_iterations = 20, tolerance = 1e-7,
                                           verbose_benders = false)
            @test br.objective ≈ full rtol = 1e-6
            @test br.solution.total_operational_cost_by_year[1] ≈ full rtol = 1e-6
        end

        @testset "Benders reaches the monolithic optimum" begin
            # The Benders subproblems used to miss converters (no power, no
            # build), the CO2 budget, the line flow cost, LP start-ups and the
            # candidates' curtailment cost, and the cuts had no gradient for
            # line builds, life extension or the RE ratio.
            function both(inp)
                model, mvars = master1(inp)
                br = run_benders_decomposition(inp; max_iterations = 40, tolerance = 1e-7,
                                               verbose_benders = false)
                @test br.gap < 1e-6
                @test br.converged && br.solution.status == ESFEX.MOI.OPTIMAL
                @test br.objective ≈ objective_value(model) rtol = 1e-6
                return extract_master_solution(model, mvars, inp), br.solution
            end
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            link_line(fc) = TransmissionLineData("l1", 1, 2, 10.0, 0.1, 0.0, 0.0, 100.0, 220.0,
                                                 1, 50.0, "AC", fc)
            net2(; conv = ACDCConverterData[], tcost = [0.0, 0.0], tmax = [0.0, 0.0],
                 flow_cost = 0.0) =
                NetworkConfig(2, 2, buses, [1, 2], [0 10.0; 10.0 0], zeros(2, 2),
                    100.0, 0.4, 220.0, 0.6, 1, tcost, tmax, [link_line(flow_cost)],
                    TransformerData[], conv, FrequencyConverterData[], 0.1)

            # Converter: 30 MW + 10 MW built carry the 40 MW the line cannot
            c1 = ACDCConverterData("c1", "VSC", 1, 2, 220.0, 320.0, 30.0, 0.0,
                1.0, 1.0, 0.0, -50.0, 50.0, 1.0, 0.05, 0.01, 1000.0, 0.0, 2.0, 50.0,
                30, 0, 0.0)
            gas2 = mkgen("Gas", "Non-renewable", "Gas", [100.0, 0.0], [10.0, 0.0],
                         ones(H24, 2); nb = 2, H = H24)
            mono, bend = both(MasterProblemInput(
                years = [2025], network = net2(conv = [c1]), generators = [gas2],
                batteries = BatteryConfig[], base_demand = hcat(zeros(H24), fill(50.0, H24)),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                loss_model = "none", verbose = false))
            @test mono.converter_investment[1][("acdc", 1)] ≈ 10.0 atol = 1e-6
            @test bend.converter_investment[1][("acdc", 1)] ≈ 10.0 atol = 1e-6

            # Line build and flow cost: 40 MW more on the corridor beat the
            # dear unit at bus 2, net of the 3 $ per MWh the line charges
            gas_ab = mkgen("Gas", "Non-renewable", "Gas", [100.0, 100.0], [10.0, 1000.0],
                           ones(H24, 2); nb = 2, H = H24)
            mono, bend = both(MasterProblemInput(
                years = [2025],
                network = net2(tcost = [5.0e4, 5.0e4], tmax = [100.0, 100.0], flow_cost = 3.0),
                generators = [gas_ab], batteries = BatteryConfig[],
                base_demand = hcat(zeros(H24), fill(50.0, H24)),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                loss_model = "none", verbose = false))
            @test mono.transfer_investment[1][(1, 2)] ≈ 40.0 atol = 1e-6
            @test bend.transfer_investment[1][(1, 2)] ≈ 40.0 atol = 1e-4

            # Two parallel 5 MW lines are the same corridor and share its
            # build: 40 MW, as the single line (each gained the whole build,
            # and 20 MW were built and paid for)
            pair = [TransmissionLineData("l$k", 1, 2, 5.0, 0.2, 0.0, 0.0, 100.0, 220.0, 1, 50.0,
                                         "AC", 3.0) for k in 1:2]
            net_pair = NetworkConfig(2, 2, buses, [1, 2], [0 10.0; 10.0 0], zeros(2, 2),
                100.0, 0.4, 220.0, 0.6, 1, [5.0e4, 5.0e4], [100.0, 100.0], pair,
                TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
            mono, bend = both(MasterProblemInput(
                years = [2025], network = net_pair,
                generators = [gas_ab], batteries = BatteryConfig[],
                base_demand = hcat(zeros(H24), fill(50.0, H24)),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                loss_model = "none", verbose = false))
            @test mono.transfer_investment[1][(1, 2)] ≈ 40.0 atol = 1e-6
            @test bend.transfer_investment[1][(1, 2)] ≈ 40.0 atol = 1e-4

            # Converter fixed cost: at 10 M$ per MW-year the 10 MW build no longer
            # pays off (the Benders master did not charge it and built 10 MW)
            c1_fixed = ACDCConverterData("c1", "VSC", 1, 2, 220.0, 320.0, 30.0, 0.0,
                1.0, 1.0, 0.0, -50.0, 50.0, 1.0, 0.05, 0.01, 1000.0, 1.0e7, 2.0, 50.0,
                30, 0, 0.0)
            mono, bend = both(MasterProblemInput(
                years = [2025], network = net2(conv = [c1_fixed]), generators = [gas_ab],
                batteries = BatteryConfig[], base_demand = hcat(zeros(H24), fill(50.0, H24)),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                loss_model = "none", verbose = false))
            @test mono.converter_investment[1][("acdc", 1)] ≈ 0.0 atol = 1e-6
            @test bend.converter_investment[1][("acdc", 1)] ≈ 0.0 atol = 1e-6

            # CO2 budget over two representative days (50 and 80 MW of load;
            # coal emits 1 t/MWh_e and has 60 MW): 2000 t for 2640 t of coal.
            # Dear overrun → gas; cheap overrun → violation.
            coal = mkgen("Coal", "Non-renewable", "Coal", [60.0], [10.0],
                         ones(48, 1); nb = 1, H = 48)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [100.0],
                        ones(48, 1); nb = 1, H = 48)
            for pen in (500.0, 10.0)
                both(MasterProblemInput(
                    years = [2025], network = net1, generators = [coal, gas],
                    batteries = BatteryConfig[],
                    base_demand = reshape(vcat(fill(50.0, 24), fill(80.0, 24)), 48, 1),
                    hours_per_year = [48], target_re_penetration = 0.0,
                    initial_re_penetration = 0.0, representative_days_per_year = 2,
                    min_day_separation = 1, fuel_co2 = Dict("Coal" => 0.5),
                    co2_budget_groups = [CO2BudgetGroup("A", [1], 2000.0, pen)],
                    verbose = false))
            end

            # A binding CO2 budget over 6 and 12 days of different load: with
            # one cut per year (not per day) Benders stopped at the iteration
            # cap 0.16 % / 0.39 % above the optimum
            for nd in (6, 12)
                Hd = 24 * nd
                dem = reshape(vcat([fill(40.0 + 5.0 * d, 24) for d in 1:nd]...), Hd, 1)
                coal_d = mkgen("Coal", "Non-renewable", "Coal", [60.0], [10.0],
                               ones(Hd, 1); nb = 1, H = Hd)
                gas_d = mkgen("Gas", "Non-renewable", "Gas", [100.0], [100.0],
                              ones(Hd, 1); nb = 1, H = Hd)
                both(MasterProblemInput(
                    years = [2025, 2026], network = net1, generators = [coal_d, gas_d],
                    batteries = BatteryConfig[], base_demand = vcat(dem, dem),
                    hours_per_year = [Hd, Hd], target_re_penetration = 0.0,
                    initial_re_penetration = 0.0, discount_rate = 0.05,
                    representative_days_per_year = nd, min_day_separation = 1,
                    fuel_co2 = Dict("Coal" => 0.5),
                    co2_budget_groups = [CO2BudgetGroup("A", [1], 0.6 * sum(min.(dem, 60.0)),
                                                        500.0)],
                    verbose = false))
            end

            # Warm-start cuts at the degraded capacity of an existing unit:
            # at the rated 100 MW of a wind farm that has lost 18 % the cut
            # bounded the cost from above (LB 731.78 > UB 730.18, no convergence)
            wind_old = ESFEX.with_fields(
                mkgen("Wind", "Renewable", "Wind", [100.0], [0.0],
                      reshape(vcat(ones(12), zeros(12)), H24, 1); nb = 1, H = H24);
                degradation_rate = [0.02], initial_age = [10.0])
            coal24 = mkgen("Coal", "Non-renewable", "Coal", [100.0], [10.0],
                           ones(H24, 1); nb = 1, H = H24)
            gas24 = mkgen("Gas", "Non-renewable", "Gas", [100.0], [100.0],
                          ones(H24, 1); nb = 1, H = H24)
            both(MasterProblemInput(
                years = [2025], network = net1, generators = [wind_old, coal24, gas24],
                batteries = BatteryConfig[], base_demand = fill(50.0, H24, 1),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                max_curtailment_ratio = 1.0, fuel_co2 = Dict("Coal" => 0.5),
                co2_budget_groups = [CO2BudgetGroup("A", [1], 100000.0, 500.0)],
                verbose = false))

            # LP start-ups with unit commitment in the dispatch
            uc_gen = ESFEX.with_fields(
                mkgen("Gas", "Non-renewable", "Gas", [100.0], [10.0],
                      ones(H24, 1); nb = 1, H = H24);
                min_power = [0.5], start_up_cost = [2000.0])
            both(MasterProblemInput(
                years = [2025], network = net1, generators = [uc_gen],
                batteries = BatteryConfig[],
                base_demand = reshape(vcat(zeros(12), fill(100.0, 12)), H24, 1),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                unit_commitment = true, verbose = false))

            # Life extension: an expired cheap unit is kept for 50 MW of load
            old = ESFEX.with_fields(
                mkgen("Coal", "Non-renewable", "Coal", [100.0], [10.0],
                      ones(H24, 1); nb = 1, H = H24);
                life_time = [25.0], initial_age = [30.0], invest_cost = [1.0e6])
            diesel = mkgen("Diesel", "Non-renewable", "Diesel", [100.0], [1000.0],
                           ones(H24, 1); nb = 1, H = H24)
            mono, bend = both(MasterProblemInput(
                years = [2025], network = net1, generators = [old, diesel],
                batteries = BatteryConfig[], base_demand = fill(50.0, H24, 1),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                extendable_generators = [true, false], verbose = false))
            @test mono.cumulative_gen_capacity[1][1][1] ≈ 50.0 atol = 1e-6
            @test bend.cumulative_gen_capacity[1][1][1] ≈ 50.0 atol = 1e-4

            # Reservoir build: storing the 300 MWh that flow in during the
            # half-day without load needs 300 MWh of reservoir, 200 more
            # than the 100 it has (see "master reservoir builds raise
            # the reservoir's level bounds")
            hydro = ESFEX.with_fields(
                mkgen("Hydro", "Renewable", "Water", [50.0], [0.0], ones(H24, 1);
                      nb = 1, H = H24);
                reservoir_capacity = [100.0], reservoir_initial_level = [0.5],
                reservoir_min_level = [0.0], reservoir_max_level = [1.0],
                reservoir_inflow = fill(25.0, H24, 1), reservoir_turbine_efficiency = [1.0],
                reservoir_evaporation_rate = [0.0], reservoir_pump_capacity = [0.0],
                reservoir_pump_efficiency = [1.0], reservoir_spillage_allowed = true,
                reservoir_invest_cost = [1.0], reservoir_invest_max = [1000.0])
            dem = reshape(vcat(zeros(12), fill(50.0, 12)), H24, 1)
            mono, bend = both(MasterProblemInput(
                years = [2025, 2026], network = net1, generators = [hydro, diesel],
                batteries = BatteryConfig[], base_demand = vcat(dem, dem),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = 1, min_day_separation = 1,
                hours_per_year = [24, 24], verbose = false))
            @test mono.reservoir_investment[1][1][1] ≈ 200.0 rtol = 1e-6
            @test bend.reservoir_investment[1][1][1] ≈ 200.0 rtol = 1e-4

            # Curtailment cost on candidate PV: at 20 $ per MWh curtailed the
            # 16.7 MW that would saturate the peak hours no longer pay off,
            # with a curtailment limit that does not bind (0.99) and without
            # one (1.0): the cost does not depend on the limit.
            # Overnight costs below are set so that the one-year annuity is
            # 80,000 $ (PV, 25 years) or 1 M$ (dear PV and battery, 15 years).
            o = [0.0]
            crf(life) = ESFEX.capital_recovery_factor(0.05, life)
            sun = reshape(vcat(zeros(6), [0.25, 0.5, 0.75], ones(6), [0.75, 0.5, 0.25],
                               zeros(6)), H24, 1)
            pv = TechnologyConfig("PV", "Renewable", "Sun", [8.0e4 / crf(25)], [100.0], sun,
                                  [1.0], [1.0], [1.0], [1.0], o, o, o, o, o, o, o, o,
                                  [25.0], o, o, 50.0, "AC", false, [1.0])
            gas1 = mkgen("Gas", "Non-renewable", "Gas", [100.0], [100.0],
                         ones(H24, 1); nb = 1, H = H24)
            for ratio in (0.99, 1.0), (curt, built) in ((0.0, 200 / 3), (20.0, 50.0))
                mono, bend = both(MasterProblemInput(
                    years = [2025], network = net1, generators = [gas1],
                    batteries = BatteryConfig[], technologies = [pv],
                    base_demand = fill(50.0, H24, 1),
                    target_re_penetration = 0.0, initial_re_penetration = 0.0,
                    representative_days_per_year = 1, min_day_separation = 1,
                    curtailment_cost = curt, max_curtailment_ratio = ratio, verbose = false))
                @test mono.tech_investment[1][1][1] ≈ built rtol = 1e-6
                @test bend.tech_investment[1][1][1] ≈ built rtol = 1e-4
            end

            # No Benders-only investment rules: with a 20 % RE target already
            # met and dear PV and batteries, nothing is built (the Benders
            # master forced 0.07 MW of PV and 0.35 MWh of battery). The
            # battery is not reservable: a reservable one is worth building
            # to hold the reserve the non-reservable gas unit cannot.
            pv_dear = ESFEX.with_fields(pv; invest_cost = [1.0e6 / crf(25)])
            li_dear = ESFEX.with_fields(
                BatteryTechnologyConfig("LiNew", [1.0e6 / crf(15)], [1.0e6 / crf(15)], [100.0], [400.0], 1.0, 8.0,
                    [0.95], [0.95], o, [15.0], [0.5], [0.0], [1.0], o, o, o, false, "AC", o,
                    [1.0]); reservable = false)
            for bts in (BatteryTechnologyConfig[], [li_dear])
                mono, bend = both(MasterProblemInput(
                    years = [2025], network = net1, generators = [gas1],
                    batteries = BatteryConfig[], technologies = [pv_dear],
                    battery_technologies = bts, base_demand = fill(50.0, H24, 1),
                    target_re_penetration = 0.2, initial_re_penetration = 0.2,
                    representative_days_per_year = 1, min_day_separation = 1, verbose = false))
                @test bend.tech_investment[1][1][1] ≈ 0.0 atol = 1e-6
                isempty(bts) || @test bend.bat_tech_capacity_investment[1][1][1] ≈ 0.0 atol = 1e-6
            end

            # Hard curtailment limit, as in the monolithic master: cheap PV
            # stops at 700/13 MW, where 5 % of its output is curtailed (the
            # soft Benders limit let it build 66.7 MW). The subproblems of
            # larger builds cannot meet the limit and add feasibility cuts.
            li_cheap = BatteryTechnologyConfig("LiNew", [5.0e4], [2.0e4], [100.0], [800.0],
                1.0, 8.0, [0.95], [0.95], o, [15.0], [0.5], [0.0], [1.0], o, o, o, false,
                "AC", o, [1.0])
            pv_cheap = ESFEX.with_fields(pv; invest_cost = [1000.0], invest_max = [1000.0])
            gas_dear = mkgen("Gas", "Non-renewable", "Gas", [100.0], [1000.0],
                             ones(H24, 1); nb = 1, H = H24)
            for (ratio, bts, target) in ((0.05, BatteryTechnologyConfig[], 0.0),
                                         (0.2, [li_cheap], 0.3))
                mono, bend = both(MasterProblemInput(
                    years = [2025], network = net1, generators = [gas_dear],
                    batteries = BatteryConfig[], technologies = [pv_cheap],
                    battery_technologies = bts, base_demand = fill(50.0, H24, 1),
                    target_re_penetration = target, initial_re_penetration = target,
                    max_curtailment_ratio = ratio, curtailment_cost = 10.0,
                    representative_days_per_year = 1, min_day_separation = 1, verbose = false))
                @test bend.tech_investment[1][1][1] ≈ mono.tech_investment[1][1][1] rtol = 1e-6
                isempty(bts) && @test mono.tech_investment[1][1][1] ≈ 700 / 13 rtol = 1e-6
            end

            # Stopped at the iteration cap, Benders returns the plan of its
            # best iteration with that iteration's cost: the plan costs
            # exactly the reported objective (it returned the next master
            # solution with the best iteration's cost)
            li_ok = BatteryTechnologyConfig("LiNew", [1.0e4], [1.0e4], [100.0], [800.0], 1.0, 8.0,
                [0.95], [0.95], o, [15.0], [0.5], [0.0], [1.0], o, o, o, false, "AC", o, [1.0])
            pv_ok = ESFEX.with_fields(pv; invest_cost = [2.0e4], invest_max = [200.0])
            inp = MasterProblemInput(
                years = [2025], network = net1, generators = [gas1], batteries = BatteryConfig[],
                technologies = [pv_ok], battery_technologies = [li_ok],
                base_demand = fill(50.0, H24, 1), target_re_penetration = 0.0,
                initial_re_penetration = 0.0, max_curtailment_ratio = 0.99,
                representative_days_per_year = 1, min_day_separation = 1, verbose = false)
            for iters in (3, 4)   # the first iterations give no upper bound
                br = run_benders_decomposition(inp; max_iterations = iters, tolerance = 1e-9,
                                               verbose_benders = false)
                @test br.iterations == iters && br.gap > 1e-9
                # ... and says that it stopped there: it said OPTIMAL, the
                # status of the master's last solve
                @test !br.converged && br.solution.status == ESFEX.MOI.ITERATION_LIMIT
                model, mvars, _ = create_master_problem(inp; use_representative_days = true)
                fix(mvars.tech_investment[1][1][1], br.solution.tech_investment[1][1][1];
                    force = true)
                fix(mvars.bat_tech_power_investment[1][1][1],
                    br.solution.bat_tech_power_investment[1][1][1]; force = true)
                fix(mvars.bat_tech_capacity_investment[1][1][1],
                    br.solution.bat_tech_capacity_investment[1][1][1]; force = true)
                optimize!(model)
                @test objective_value(model) ≈ br.objective rtol = 1e-6
                @test br.solution.objective ≈ br.objective rtol = 1e-9
            end

            # MGA: an alternative's objective weighs each build by 1 / its
            # limit, so its coefficients are far below 1 and its value a few
            # units, beside costs in $ (on one master HiGHS's interior
            # points stopped with "no progress" 2 % short of the first
            # alternative's optimum). The solver gets it in the dollars of
            # the cost slack: times the slack over the largest value the
            # objective can reach. The value reported is in the objective's
            # own units.
            tiny = ESFEX.JuMP.Model(ESFEX.HiGHS.Optimizer)
            ESFEX.set_silent(tiny)
            ESFEX.JuMP.@variable(tiny, 0 <= xa <= 100)
            ESFEX.JuMP.@variable(tiny, 0 <= xb <= 10_000)
            small = 1.0e-2 * xa - 1.0e-4 * xb
            # no slack recorded: the objective as written
            @test ESFEX.set_alternative_objective!(tiny, small, ESFEX.JuMP.MAX_SENSE, 2.0) == 1.0
            # a plan of 1000 $ with 5 % of slack: 50 $ over a span of 2
            ESFEX.set_alternative_budget!(tiny, 1000.0, 1050.0)
            @test ESFEX.set_alternative_objective!(tiny, small, ESFEX.JuMP.MAX_SENSE, 2.0) ≈ 25.0
            @test ESFEX.JuMP.coefficient(ESFEX.JuMP.objective_function(tiny), xa) ≈ 0.25
            @test ESFEX.JuMP.coefficient(ESFEX.JuMP.objective_function(tiny), xb) ≈ -0.0025
            optimize!(tiny)
            @test objective_value(tiny) ≈ 25.0
            @test ESFEX.alternative_objective_value(tiny) ≈ 1.0
            # a single variable becomes an affine expression
            @test ESFEX.set_alternative_objective!(tiny, xa, ESFEX.JuMP.MAX_SENSE, 100.0) ≈ 0.5
            @test ESFEX.JuMP.objective_function(tiny) isa ESFEX.JuMP.AffExpr
            optimize!(tiny)
            @test ESFEX.alternative_objective_value(tiny) ≈ 100.0
            # an objective without span keeps its units; without slack the
            # unit is the plan's cost
            @test ESFEX.set_alternative_objective!(tiny, small, ESFEX.JuMP.MAX_SENSE, 0.0) == 1.0
            ESFEX.set_alternative_budget!(tiny, 1000.0, 1000.0)
            @test ESFEX.set_alternative_objective!(tiny, small, ESFEX.JuMP.MAX_SENSE, 2.0) ≈ 500.0

            # An alternative the solver did not solve is named with the
            # status of its solve
            ESFEX.JuMP.@constraint(tiny, xa >= 200)
            optimize!(tiny)
            @test ESFEX.unsolved_status(tiny) == "INFEASIBLE (kHighsModelStatusInfeasible)"

            # Hop-Skip-Jump (DeCarolis 2011): each build weighs the number of
            # earlier plans that used it (over 0.1 MW); the alternative's
            # value is Σ weight × MW of its own plan, whatever the factor the
            # solver worked with
            @test ESFEX.hsj_weights([[5.0, 0.0, 0.05], [3.0, 2.0, 0.0]], 0.1) ==
                [2.0, 1.0, 0.0]
            @test ESFEX.hsj_weights(Vector{Float64}[], 0.1) == Float64[]
            # A model the LP format cannot hold is written as MathOptFormat
            let dir = mktempdir()
                lin = ESFEX.JuMP.Model()
                ESFEX.JuMP.@variable(lin, x[1:3] >= 0)
                ESFEX.JuMP.@constraint(lin, x[1] + x[2] >= 1)
                ESFEX.JuMP.@objective(lin, Min, sum(x))
                p = ESFEX.write_debug_model(lin, joinpath(dir, "w.lp"))
                @test p == joinpath(dir, "w.lp") && isfile(p)
                ESFEX.JuMP.@constraint(lin, x[1]^2 + x[2]^2 <= x[3])
                @test ESFEX.write_debug_model(lin, joinpath(dir, "q.lp")) == joinpath(dir, "q.lp")
                ESFEX.JuMP.@constraint(lin, soc, [x[3], x[1], x[2]] in ESFEX.JuMP.SecondOrderCone())
                p = ESFEX.write_debug_model(lin, joinpath(dir, "c.lp"))
                @test p == joinpath(dir, "c.mof.json") && isfile(p)
                back = ESFEX.JuMP.read_from_file(p)
                @test any(t -> t[2] == ESFEX.MOI.SecondOrderCone,
                          ESFEX.JuMP.list_of_constraint_types(back))
                nl = ESFEX.JuMP.Model()
                ESFEX.JuMP.@variable(nl, y)
                ESFEX.JuMP.@constraint(nl, sin(y) <= 0.5)
                @test endswith(ESFEX.write_debug_model(nl, joinpath(dir, "n.lp")), "n.mof.json")
            end
            # The alternatives take the fallback method of a master whose LP
            # method is ESFEX's; a method of the configuration stays
            let m = ESFEX.JuMP.Model(ESFEX.HiGHS.Optimizer)
                ESFEX.JuMP.set_attribute(m, "solver", "ipm")
                m.ext[:method_fallback] = Dict{String, Any}("solver" => "simplex")
                ESFEX.use_alternative_method!(m)
                @test ESFEX.JuMP.get_attribute(m, "solver") == "simplex"
                @test !haskey(m.ext, :method_fallback)
                m2 = ESFEX.JuMP.Model(ESFEX.HiGHS.Optimizer)
                ESFEX.JuMP.set_attribute(m2, "solver", "hipo")
                ESFEX.use_alternative_method!(m2)
                @test ESFEX.JuMP.get_attribute(m2, "solver") == "hipo"
                # Another solver's alternatives keep the master's method, and
                # its fallback stays the fallback (Gurobi's barrier)
                MU = ESFEX.MOI.Utilities
                m3 = ESFEX.JuMP.Model(() -> MU.MockOptimizer(
                    MU.UniversalFallback(MU.Model{Float64}())))
                m3.ext[:method_fallback] = Dict{String, Any}("Method" => -1)
                ESFEX.use_alternative_method!(m3)
                @test m3.ext[:method_fallback] == Dict{String, Any}("Method" => -1)
            end
            mga = ESFEX.run_mga_spores(inp; num_alternatives = 2, slack_fraction = 0.10)
            @test length(mga.alternatives) == 3
            @test isempty(mga.failures)
            limits = (pv_ok.invest_max[1], li_ok.invest_max_power[1],
                      li_ok.invest_max_capacity[1])
            @test all(l -> l > 1, limits)
            mw(plan) = [plan.tech_investment[1][1][1], plan.bat_tech_power_investment[1][1][1]]
            plans = mga.alternatives
            @test any(>(0.1), mw(plans[1]))
            for k in 1:2
                w = [count(p -> mw(p)[i] > 0.1, plans[1:k]) for i in 1:2]
                @test mga.diversity_objectives[k] ≈ sum(w .* mw(plans[k + 1])) rtol = 1e-6 atol = 1e-6
                @test mga.alternative_costs[k + 1] <= 1.10 * mga.optimal_cost * (1 + 1e-6)
            end
            # the first alternative builds less of what the cost optimum used
            w1 = [count(p -> mw(p)[i] > 0.1, plans[1:1]) for i in 1:2]
            @test sum(w1 .* mw(plans[2])) <= sum(w1 .* mw(plans[1])) + 1e-6

            # SPORES scores, as Calliope computes them (Lombardi et al.
            # 2023): three places to build with limits 100, 10 and 50 MW
            sm = ESFEX.JuMP.Model()
            ESFEX.JuMP.@variable(sm, sx[1:3] >= 0)
            els = [ESFEX.SporesElement([sx[k]], l) for (k, l) in enumerate([100.0, 10.0, 50.0])]
            z = zeros(3)
            # integer: 1000 where the last plan built over 0.1 x its largest build
            @test ESFEX.spores_scores([[10.0, 0.5, 4.0]], els, :integer, z) == [1000.0, 0.0, 1000.0]
            # relative deployment: the share of the limit over 0.1, added up
            @test ESFEX.spores_scores([[20.0, 5.0, 2.0]], els, :relative_deployment, z) ≈
                [0.2, 0.5, 0.0]
            @test ESFEX.spores_scores([[20.0, 5.0, 2.0]], els, :relative_deployment, ones(3)) ≈
                [1.2, 1.5, 1.0]
            # evolving average: after the cost-optimal plan alone, the integer
            # scores; then 1 / the relative change from the mean (at most
            # 1000), 0 where nothing was ever built
            @test ESFEX.spores_scores([[10.0, 0.0, 4.0]], els, :evolving_average, z) ==
                [1000.0, 0.0, 1000.0]
            @test ESFEX.spores_scores([[10.0, 0.0, 4.0], [20.0, 0.0, 4.0]], els,
                                      :evolving_average, z) ≈ [3.0, 0.0, 1000.0]
            unbounded = [ESFEX.SporesElement([sx[1]], Inf)]
            @test_throws ErrorException ESFEX.spores_scores([[1.0]], unbounded,
                                                            :relative_deployment, [0.0])

            # A SPORES sweep: the scores' loop between two single objectives
            sweep = [:min_total_build, :capacity_scores, :hsj_diversity]
            sp = ESFEX.run_spores(inp; objectives = sweep, spores_number = 2,
                                  slack_fraction = 0.10)
            @test isempty(sp.failures)
            @test sp.objective_labels ==
                ["min_total_build", "capacity_scores", "capacity_scores", "hsj_diversity"]
            @test length(sp.alternatives) == 5
            @test all(c -> c <= 1.10 * sp.optimal_cost * (1 + 1e-6), sp.alternative_costs)
            # min_total_build: the MW of the plan's builds
            built = sp.alternatives[2]
            @test sp.diversity_objectives[1] ≈ built.tech_investment[1][1][1] +
                built.bat_tech_power_investment[1][1][1] rtol = 1e-6
            # the first SPORE: the builds weighted by the integer scores of
            # the cost-optimal plan, in MW
            x0 = mw(sp.alternatives[1])
            w1 = [x > 0.1 * maximum(x0) ? 1000.0 : 0.0 for x in x0]
            @test any(>(0), w1)
            @test sp.diversity_objectives[2] ≈ sum(w1 .* mw(sp.alternatives[3])) rtol = 1e-6
            # the second: the evolving average of the two plans before it
            w2 = ESFEX.spores_scores([x0, mw(sp.alternatives[3])],
                [ESFEX.SporesElement(ESFEX.JuMP.VariableRef[], l) for l in limits[1:2]],
                :evolving_average, zeros(2))
            @test sp.diversity_objectives[3] ≈ sum(w2 .* mw(sp.alternatives[4])) rtol = 1e-6 atol = 1e-6
            # hsj_diversity weighs every plan before it, of any objective
            w4 = [count(p -> mw(p)[i] > 0.1, sp.alternatives[1:4]) for i in 1:2]
            @test sp.diversity_objectives[4] ≈ sum(w4 .* mw(sp.alternatives[5])) rtol = 1e-6 atol = 1e-6
            @test_throws ErrorException ESFEX.run_spores(inp; objectives = [:max_tech_equity])
            @test_throws ErrorException ESFEX.run_spores(inp; scoring_algorithm = :random)
        end

        @testset "lead time of new technologies and batteries" begin
            r = 0.05
            crf(life) = ESFEX.capital_recovery_factor(r, life)
            o = [0.0]
            # The years a build can enter service, is paid in, and its interest
            @test collect(ESFEX.build_starts(0, 1, 4)) == [1, 2, 3, 4]
            @test collect(ESFEX.build_starts(2, 1, 4)) == [3, 4]
            @test isempty(ESFEX.build_starts(4, 1, 4))
            @test collect(ESFEX.build_starts(0, 5, 12)) == [1, 6, 11]
            @test collect(ESFEX.build_starts(2, 5, 12)) == [6, 11]
            @test collect(ESFEX.build_starts(5, 5, 12)) == [6, 11]
            @test collect(ESFEX.build_starts(6, 5, 12)) == [11]
            @test collect(ESFEX.outlay_years(6, 0)) == [6]
            @test collect(ESFEX.outlay_years(6, 3)) == [3, 4, 5]
            @test ESFEX.construction_interest_factor(r, 0) == 1.0
            @test ESFEX.construction_interest_factor(r, 1) ≈ 1.05
            kappa(L) = ESFEX.construction_interest_factor(r, L)
            @test kappa(3) ≈ (1.05 + 1.05^2 + 1.05^3) / 3
            # The parts paid in their own years are worth the same
            @test kappa(3) / (1 + r)^5 ≈ sum(1 / (1 + r)^(y - 1) for y in 3:5) / 3

            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [30.0],
                        ones(H24, 1); nb = 1, H = H24)
            pv(L; cost = [4000.0], imax = [50.0], life = [25.0], avail = ones(H24, 1)) =
                TechnologyConfig("PV", "Renewable", "Sun", cost, imax, avail,
                                 [1.0], [1.0], [1.0], [1.0], o, o, o, o, o, o, o, o,
                                 life, o, o, 50.0, "AC", false, [1.0], L)
            li(L; imax = 10.0) = BatteryTechnologyConfig(
                "LiNew", [1.0], [1.0], [imax], [4imax], 1.0, 8.0,
                [0.95], [0.95], o, [15.0], [0.5], [0.0], [1.0],
                [0.0], o, [1.0e-3], false, "AC", o, [1.0],
                o, o, o, true, zeros(0, 1), true, L)
            # Without the field: no construction time
            @test pv(0).lead_time == 0
            @test TechnologyConfig((getfield(pv(3), f) for f in fieldnames(TechnologyConfig)
                                    if f !== :lead_time)...).lead_time == 0
            mk(techs, bats = BatteryTechnologyConfig[]; ny = 3, kw...) =
                MasterProblemInput(; years = collect(2025:2024 + ny), network = net1,
                    generators = [gas], batteries = BatteryConfig[], technologies = techs,
                    battery_technologies = bats, base_demand = fill(50.0, ny * H24, 1),
                    target_re_penetration = 0.0, initial_re_penetration = 0.0,
                    representative_days_per_year = 1, min_day_separation = 1,
                    hours_per_year = fill(24, ny), max_curtailment_ratio = 1.0,
                    curtailment_cost = 0.0, reserve_static_default_ratio = 0.0,
                    planning_reserve = true, verbose = false, kw...)
            solve_master(inp; kw...) = begin
                m, v, _ = create_master_problem(inp; use_representative_days = true, kw...)
                ESFEX.set_silent(m)
                optimize!(m)
                @test string(termination_status(m)) == "OPTIMAL"
                m, v, extract_master_solution(m, v, inp)
            end
            names_of(m) = [name(x) for x in all_variables(m)]

            # --- PV saves 24 MWh × 30 $ a year per MW for an annuity of
            # 284 $: it enters as soon as it can ---
            m0, _, r0 = solve_master(mk([pv(0)]))
            m2, v2, r2 = solve_master(mk([pv(2)]))
            @test [r0.tech_investment[y][1][1] for y in 1:3] ≈ [50.0, 0.0, 0.0] atol = 1e-6
            @test [r2.tech_investment[y][1][1] for y in 1:3] ≈ [0.0, 0.0, 50.0] atol = 1e-6
            @test [r2.cumulative_tech_capacity[y][1][1] for y in 1:3] ≈ [0.0, 0.0, 50.0] atol = 1e-6
            # Nothing of it in the first two years: no build, no output
            @test !haskey(v2.tech_investment[1], 1) && !haskey(v2.tech_investment[2], 1)
            @test isempty(filter(n -> occursin("tech_out_y1_", n) || occursin("tech_out_y2_", n),
                                 names_of(m2)))
            @test count(n -> occursin("tech_out_y3_", n), names_of(m2)) == H24
            @test isempty(unconstrained_variables(m2))
            # Paid in halves in the years before, with interest in the annuity
            @test r2.total_investment_by_year ≈ [1.0e5, 1.0e5, 0.0] rtol = 1e-6
            @test r2.annuity_cost_by_year ≈ [0.0, 0.0, 2.0e5 * kappa(2) * crf(25)] rtol = 1e-6
            @test r2.annuity_streams[1][1:2] == (3, 25.0)
            # The plan report lists it in the years it is being built
            report = ESFEX.log_solution_summary(r2, mk([pv(2)]))
            @test count("Under construction: PV 50.0 MW (in service in 2027)", report) == 2
            @test !occursin("Under construction", ESFEX.log_solution_summary(r0, mk([pv(0)])))
            fuel = 24 * 50.0 * 30.0
            @test objective_value(m2) ≈ fuel * (1 + 1 / 1.05) +
                2.0e5 * kappa(2) * crf(25) / 1.05^2 rtol = 1e-6

            # --- A battery: no operation and no firm power before it enters ---
            mb, vb, rb = solve_master(mk([pv(0)], [li(1)]; ny = 2))
            nb1 = filter(n -> occursin("bat_tech", n) && occursin("_y1", n), names_of(mb))
            @test isempty(nb1)
            @test any(n -> occursin("bat_tech_soc_y2_", n), names_of(mb))
            @test any(n -> occursin("bat_tech_firm_y2", n), names_of(mb))
            @test isempty(unconstrained_variables(mb))
            @test length(rb.bat_tech_power_investment[1][1]) == 1

            # --- The budget is the money spent each year ---
            # 50 MW cost 200,000 $: two years at 100,000 $ pay for them, one
            # does not
            _, _, b2 = solve_master(mk([pv(2)]; max_annual_investment = 1.0e5))
            @test b2.tech_investment[3][1][1] ≈ 50.0 rtol = 1e-6
            _, _, b1 = solve_master(mk([pv(1)]; ny = 2, max_annual_investment = 1.0e5))
            @test b1.tech_investment[2][1][1] ≈ 25.0 rtol = 1e-6
            @test b1.total_investment_by_year ≈ [1.0e5, 0.0] rtol = 1e-6
            # Two-year investment periods: a one-year construction enters
            # in the next period and is paid in the year before it
            mp, vp, rp = solve_master(mk([pv(1), pv(0; cost = [1.0e6])]; ny = 4,
                investment_resolution_hours = 2 * 8760, max_annual_investment = 1.0e5))
            @test !haskey(vp.tech_investment[1], 1) && haskey(vp.tech_investment[1], 2)
            @test rp.tech_investment[3][1][1] ≈ 25.0 rtol = 1e-6
            @test rp.total_investment_by_year ≈ [0.0, 1.0e5, 0.0, 0.0] atol = 1e-2
            for y in 1:3
                @test ESFEX.JuMP.constraint_by_name(mp, "budget_y$(y)") !== nothing
            end
            @test ESFEX.JuMP.constraint_by_name(mp, "budget_y4") === nothing

            # --- The site's limit counts the MW in service: the replacement
            # of a 2-year unit is built while it still runs ---
            _, _, rl = solve_master(mk([pv(1; life = [2.0], cost = [100.0])]; ny = 4))
            @test [rl.tech_investment[y][1][1] for y in 1:4] ≈ [0.0, 50.0, 0.0, 50.0] atol = 1e-6
            @test rl.total_investment_by_year ≈ [5000.0, 0.0, 5000.0, 0.0] rtol = 1e-6 atol = 1e-6

            # --- A candidate that never enters leaves nothing behind ---
            mn, vn, rn = solve_master(mk([pv(3)], [li(3)]))
            @test isempty(filter(n -> occursin("tech_", n), names_of(mn)))
            @test all(iszero, rn.total_investment_by_year)

            # --- TSAM periods, stochastic master and near-optimal plans ---
            mt, _, _ = create_master_problem(mk([pv(1)], [li(1)]; ny = 2, use_tsam = true,
                tsam_period_start_hours = [[1], [25]], tsam_period_weights = [[1.0], [1.0]],
                tsam_inter_period_linking = true); use_representative_days = true)
            ESFEX.set_silent(mt); optimize!(mt)
            @test string(termination_status(mt)) == "OPTIMAL"
            @test isempty(filter(n -> occursin("bat_tech", n) && occursin("_y1", n), names_of(mt)))
            sc = [Scenario("lo", 0.5, ScenarioMultipliers(fuel_cost = 1.0)),
                  Scenario("hi", 0.5, ScenarioMultipliers(fuel_cost = 2.0))]
            sm, sv, _, _ = create_stochastic_master_problem(
                StochasticMasterInput(mk([pv(2)]), sc, true))
            ESFEX.set_silent(sm); optimize!(sm)
            @test objective_value(sm) ≈ 1.5 * fuel * (1 + 1 / 1.05) +
                2.0e5 * kappa(2) * crf(25) / 1.05^2 rtol = 1e-6
            sp = ESFEX.run_spores(mk([pv(2)], [li(3)]); objectives = [:min_total_build, :capacity_scores],
                                  spores_number = 1, slack_fraction = 0.10)
            @test isempty(sp.failures)
            @test all(p -> p.tech_investment[1][1][1] == 0 && p.tech_investment[2][1][1] == 0,
                      sp.alternatives)

            # --- A custom constraint for a year it cannot enter in ---
            force(y, rhs) = [Dict("name" => "pv_min", "type" => "linear", "sense" => ">=",
                "rhs" => rhs, "terms" => [Dict("variable" => "tech_investment",
                                               "index" => [y, 1, -1], "coefficient" => 1.0)])]
            msg = try
                create_master_problem(mk([pv(2)]); custom_constraints = force(2, 10.0)); ""
            catch err
                sprint(showerror, err)
            end
            @test occursin("pv_min", msg) && occursin("PV (lead_time 2) from 2027 on", msg)
            _, _, rc = solve_master(mk([pv(2; cost = [1.0e6])]); custom_constraints = force(3, 10.0))
            @test rc.tech_investment[3][1][1] ≈ 10.0 rtol = 1e-6
            solve_master(mk([pv(2)]); custom_constraints = force(1, 0.0))

            # --- A myopic run: a one-year master per year that knows how many
            # years were planned before it. Year `k` of the run, 2024 + k: ---
            year(k, techs, bats = BatteryTechnologyConfig[]; kw...) =
                mk(techs, bats; ny = 1, years = [2024 + k], years_before = k - 1, kw...)
            rows_of(m, p) = sort!([name(c) for c in all_constraints(m;
                include_variable_in_set_constraints = false) if startswith(name(c), p)])
            for k in 1:2
                mk_, _, rk = solve_master(year(k, [pv(2)]))
                @test isempty(filter(n -> occursin("tech_", n), names_of(mk_)))
                @test rows_of(mk_, "budget_y") == ["budget_y1"]
                @test rk.tech_investment[1][1][1] == 0.0
                @test rk.total_investment_before == zeros(k - 1)
                @test rk.budget_spent == Dict(1 => 0.0)
            end
            # The third year chooses it and pays for it in the first two
            m3, _, r3 = solve_master(year(3, [pv(2)]))
            @test r3.tech_investment[1][1][1] ≈ 50.0 rtol = 1e-6
            @test r3.cumulative_tech_capacity[1][1][1] ≈ 50.0 rtol = 1e-6
            @test r3.total_investment_by_year ≈ [0.0] atol = 1e-6
            @test r3.total_investment_before ≈ [1.0e5, 1.0e5] rtol = 1e-6
            @test r3.annuity_cost_by_year ≈ [2.0e5 * kappa(2) * crf(25)] rtol = 1e-6
            @test r3.annuity_streams[1][1:2] == (1, 25.0)
            @test isempty(unconstrained_variables(m3))
            @test occursin("Paid during construction, in the years before: \$0.2 M",
                           ESFEX.log_solution_summary(r3, year(3, [pv(2)])))
            # The three yearly plans cost what perfect foresight's does
            @test fuel * (1 + 1 / 1.05) + objective_value(m3) / 1.05^2 ≈ objective_value(m2) rtol = 1e-6
            # With what those years left of their budget: 40,000 $ in the
            # year before pay for half of 20 MW, whatever the other one left
            @test rows_of(m3, "budget_y") == ["budget_y1", "budget_y1_before1", "budget_y1_before2"]
            for (left, mw) in (([1.0e5, 1.0e5], 50.0), ([1.0e5, 4.0e4], 20.0),
                               ([4.0e4, 1.0e5], 20.0), ([1.0e5, 0.0], 0.0), (Float64[], 50.0))
                _, _, rb3 = solve_master(year(3, [pv(2)]; max_annual_investment = 1.0e5,
                                              budget_left_before = left))
                @test rb3.tech_investment[1][1][1] ≈ mw rtol = 1e-6 atol = 1e-6
                spent = rb3.budget_spent
                @test sort!(collect(keys(spent))) == [-1, 0, 1]
                @test [spent[-1], spent[0], spent[1]] ≈ [2000mw, 2000mw, 0.0] rtol = 1e-6 atol = 1e-3
                # All of it capital: this budget does not cover the operation
                @test rb3.budget_investment == spent
            end
            # Only in the years of its construction; none with what is built
            # at once, whose master is the one of a run that starts there
            m4, _, _ = solve_master(year(5, [pv(2), pv(0)], [li(1)]))
            @test rows_of(m4, "budget_y") == ["budget_y1", "budget_y1_before1", "budget_y1_before2"]
            m5, _, _ = solve_master(year(5, [pv(0)]))
            m6, _, _ = solve_master(ESFEX.with_fields(year(5, [pv(0)]); years_before = 0))
            @test string(m5) == string(m6) && rows_of(m5, "budget_y") == ["budget_y1"]
            # No budget: no row, and the spending is still reported
            mu, _, ru = solve_master(year(3, [pv(2)]; max_annual_investment = Inf))
            @test isempty(rows_of(mu, "budget_y")) && isempty(ru.budget_spent)
            @test isempty(ru.budget_investment)
            @test ru.total_investment_before ≈ [1.0e5, 1.0e5] rtol = 1e-6
            # A budget that also covers the operation: the year's own row has
            # its fuel, those of the years before only the works
            _, _, rt = solve_master(year(1, [pv(2)]; budget_total = true))
            @test rt.budget_spent[1] ≈ fuel rtol = 1e-6
            @test rt.budget_investment == Dict(1 => 0.0)
            _, _, rt3 = solve_master(year(3, [pv(2)]; budget_total = true,
                max_annual_investment = 1.0e5, budget_left_before = [1.0e5, 4.0e4]))
            @test rt3.tech_investment[1][1][1] ≈ 20.0 rtol = 1e-6
            @test rt3.budget_spent[1] ≈ 24 * 30.0 * 30.0 rtol = 1e-6
            @test rt3.budget_spent[0] ≈ 4.0e4 rtol = 1e-6
            # The capital in it, which the dispatch of each year takes off
            # the budget: the works of the two years before, none this year
            @test rt3.budget_investment[1] ≈ 0.0 atol = 1e-6
            @test rt3.budget_investment[0] ≈ 4.0e4 rtol = 1e-6
            @test rt3.budget_investment[-1] ≈ 4.0e4 rtol = 1e-6
            # What must be built whatever it costs goes over those budgets
            _, _, ro = solve_master(year(3, [pv(2)]; max_annual_investment = 1.0e5,
                budget_left_before = [1.0e5, 4.0e4]); custom_constraints = force(1, 30.0))
            @test ro.tech_investment[1][1][1] ≈ 30.0 rtol = 1e-6
            @test ro.budget_spent[0] ≈ 6.0e4 rtol = 1e-6
            mo, vo, _ = solve_master(year(3, [pv(2)]; max_annual_investment = 1.0e5,
                budget_left_before = [1.0e5, 4.0e4]); custom_constraints = force(1, 30.0))
            @test value(vo.slack_budget[0]) * ESFEX.BUDGET_ROW_UNIT ≈ 2.0e4 rtol = 1e-6
            @test coefficient(objective_function(mo), vo.slack_budget[0]) ≈
                  10.0 * ESFEX.BUDGET_ROW_UNIT * 1.05
            viol = ESFEX.diagnose_infeasibility(mo, vo, year(3, [pv(2)]))
            @test viol["budget_y1_before1"] ≈ 2.0e4 rtol = 1e-6
            @test viol["total_budget_slack"] ≈ 2.0e4 rtol = 1e-6
            # Years of several per investment period: every year of a myopic
            # run is a period start
            _, _, rq = solve_master(year(2, [pv(1)]; investment_resolution_hours = 5 * 8760))
            @test rq.tech_investment[1][1][1] ≈ 50.0 rtol = 1e-6
            # A battery, and a stochastic master
            mb1, _, _ = solve_master(year(1, [pv(0)], [li(1)]))
            @test isempty(filter(n -> occursin("bat_tech", n), names_of(mb1)))
            mb2, _, _ = solve_master(year(2, [pv(0)], [li(1)]))
            @test any(n -> occursin("bat_tech_soc_y1_", n), names_of(mb2))
            sm3, sv3, _, _ = create_stochastic_master_problem(StochasticMasterInput(
                year(3, [pv(2)]; max_annual_investment = 1.0e5,
                     budget_left_before = [1.0e5, 4.0e4]), sc, true))
            ESFEX.set_silent(sm3); optimize!(sm3)
            @test value(sv3.tech_investment[1][1][1]) ≈ 20.0 rtol = 1e-6
            # A custom constraint says from which year of the run
            msg = try
                create_master_problem(year(1, [pv(2)]); custom_constraints = force(1, 10.0)); ""
            catch err
                sprint(showerror, err)
            end
            @test occursin("PV (lead_time 2) from 2027 on", msg)

            # --- Not in the Benders master ---
            @test_throws ErrorException run_benders_decomposition(mk([pv(2)]))
            @test_throws ErrorException run_benders_decomposition(year(3, [pv(2)]))
        end

        @testset "lead time of lines, converters and reservoirs" begin
            r = 0.05
            kappa(L) = ESFEX.construction_interest_factor(r, L)
            names_of(m) = [name(x) for x in all_variables(m)]
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            # A line of `mw` MW that may gain 30 at 1e-4 and 2e-4 $/MW: it
            # costs the higher end and takes the longer one
            function net2(mw, lead; own = Dict{Tuple{Int,Int},Tuple{Float64,Float64}}(),
                          own_lead = Dict{Tuple{Int,Int},Int}(), conv = ACDCConverterData[])
                line = TransmissionLineData("l1", 1, 2, mw, 0.1, 0.0, 0.0, 100.0, 220.0,
                                            1, 50.0, "AC")
                return NetworkConfig(2, 2, buses, [1, 2], [0 mw; mw 0], zeros(2, 2),
                    100.0, 0.4, 220.0, 0.6, 1, [1.0e-4, 2.0e-4],
                    isempty(conv) ? [30.0, 30.0] : [0.0, 0.0],
                    [line], TransformerData[], conv, FrequencyConverterData[], 0.1,
                    own, lead, own_lead)
            end
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0, 100.0], [1.0e-5, 1.0e-3],
                        ones(H24, 2); nb = 2, H = H24)
            mk(net; ny = 4, kw...) = MasterProblemInput(;
                years = collect(2025:2024 + ny), network = net, generators = [gas],
                batteries = BatteryConfig[],
                base_demand = repeat(hcat(zeros(H24), fill(50.0, H24)), ny, 1),
                hours_per_year = fill(24, ny), target_re_penetration = 0.0,
                initial_re_penetration = 0.0, representative_days_per_year = 1,
                min_day_separation = 1, loss_model = "none", planning_reserve = true,
                verbose = false, kw...)
            built(res, ny) = [get(res.transfer_investment[y], (1, 2), 0.0) for y in 1:ny]
            solved(inp; kw...) = begin
                m, v = master1(inp; kw...)
                @test string(termination_status(m)) == "OPTIMAL"
                m, v, extract_master_solution(m, v, inp)
            end

            @test ESFEX.corridor_lead_time(net2(10.0, Int[]), 1, 2) == 0
            @test ESFEX.corridor_lead_time(net2(10.0, [1, 2]), 1, 2) == 2
            @test ESFEX.corridor_lead_time(net2(10.0, [2, 1]), 2, 1) == 2

            # --- A line of 10 MW, and a candidate of 0 MW, that take 2 years ---
            for mw in (10.0, 0.0)
                m, v, res = solved(mk(net2(mw, [0, 2])))
                @test built(res, 4) ≈ [0.0, 0.0, 30.0, 0.0] atol = 1e-6
                @test filter(startswith("trans_inv_"), names_of(m)) ==
                      ["trans_inv_y3_1_2", "trans_inv_y4_1_2"]
                @test filter(startswith("cap_trans_"), names_of(m)) ==
                      ["cap_trans_y3_1_2", "cap_trans_y4_1_2"]
                # The line carries its MW until then, and counts as much for
                # the adequacy: no import on a corridor with nothing on it
                @test maximum(abs, mvals(m, "pf_1_1_2_y2_d1")) ≈ mw atol = 1e-6
                @test maximum(abs, mvals(m, "pf_1_1_2_y3_d1")) ≈ mw + 30 atol = 1e-6
                @test (variable_by_name(m, "cap_import_y1_1_2") === nothing) == (mw == 0.0)
                @test variable_by_name(m, "cap_import_y3_1_2") !== nothing
                @test isempty(unconstrained_variables(m))
                # Paid in halves in the two years before, with their interest
                cost = 30 * 2.0e-4
                @test res.total_investment_by_year ≈ [cost / 2, cost / 2, 0, 0] atol = 1e-9
                pay = cost * kappa(2) *
                      ESFEX.capital_recovery_factor(r, ESFEX.DEFAULT_ASSET_LIFETIME)
                @test res.annuity_cost_by_year ≈ [0, 0, pay, pay] atol = 1e-9
                @test ESFEX.build_investment_cost_expression(v, mk(net2(mw, [0, 2]))) isa AffExpr
                report = ESFEX.log_solution_summary(res, mk(net2(mw, [0, 2])))
                @test count("Under construction: Lines 30.0 MW (in service in 2027)", report) == 2
            end
            # Two-year investment periods: the next period start
            _, _, r2 = solved(mk(net2(10.0, [1, 0]); investment_resolution_hours = 2 * 8760))
            @test built(r2, 4) ≈ [0.0, 0.0, 30.0, 0.0] atol = 1e-6
            @test r2.total_investment_by_year ≈ [0.0, 6.0e-3, 0.0, 0.0] atol = 1e-9
            # Longer than the horizon: no variable, the line stays as it is
            mn, vn, rn = solved(mk(net2(10.0, [4, 0])))
            @test isempty(filter(n -> occursin("trans", n), names_of(mn)))
            @test ESFEX.transfer_capacity_built(vn, 1, 2, 4) === nothing
            @test all(iszero, rn.total_investment_by_year)

            # --- An inter-system link has a time of its own ---
            link = net2(10.0, [3, 3]; own = Dict((1, 2) => (2.0e-4, 30.0)),
                        own_lead = Dict((1, 2) => 1))
            @test ESFEX.corridor_lead_time(link, 2, 1) == 1
            @test ESFEX.corridor_lead_time(
                net2(10.0, [3, 3]; own = Dict((1, 2) => (2.0e-4, 30.0))), 1, 2) == 0
            _, _, rlink = solved(mk(link))
            @test built(rlink, 4) ≈ [0.0, 30.0, 0.0, 0.0] atol = 1e-6

            # --- The budget is the money spent each year: 4.5e-3 $ in each
            # of the two years of works pay for 30 MW at 3e-4 $/MW, 3e-3 do
            # for 20 ---
            half = mk(net2(10.0, [2, 2]; own = Dict((1, 2) => (3.0e-4, 30.0)),
                           own_lead = Dict((1, 2) => 2)); max_annual_investment = 3.0e-3)
            mb, _, _ = solved(half)
            @test [constraint_by_name(mb, "budget_y$(y)") !== nothing for y in 1:4] == trues(4)
            @test normalized_coefficient(constraint_by_name(mb, "budget_y1"),
                                         variable_by_name(mb, "trans_inv_y3_1_2")) ≈
                  1.5e-4 / ESFEX.BUDGET_ROW_UNIT

            # --- Near-optimal plans, custom constraints, Benders ---
            slow = mk(net2(10.0, [0, 2]))
            sp = ESFEX.run_spores(slow; objectives = [:min_total_build, :capacity_scores],
                                  spores_number = 1, slack_fraction = 0.10)
            @test isempty(sp.failures)
            force(y, rhs) = [Dict("name" => "tie_min", "type" => "linear", "sense" => ">=",
                "rhs" => rhs, "terms" => [Dict("variable" => "transfer_investment",
                                               "index" => [y, 1, -1], "coefficient" => 1.0)])]
            msg = try
                create_master_problem(slow; custom_constraints = force(2, 10.0)); ""
            catch err
                sprint(showerror, err)
            end
            @test occursin("tie_min", msg) &&
                  occursin("line between buses 1 and 2 (lead_time 2) from 2027 on", msg)
            @test ESFEX.construction_times(slow) == [("corridor 1-2", 2)]
            @test_throws ErrorException run_benders_decomposition(slow)

            # --- A converter that takes a year ---
            conv(lead) = ACDCConverterData("c1", "VSC", 1, 2, 220.0, 320.0, 30.0, 0.0,
                1.0, 1.0, 0.0, -50.0, 50.0, 1.0, 0.05, 0.01, 1.0e-4, 0.0, 0.0, 50.0,
                30, 0, 0.0, lead)
            for lead in (0, 1, 3)
                cinp = mk(net2(10.0, Int[]; conv = [conv(lead)]); ny = 3)
                mc, _, rc = solved(cinp)
                want = [y == lead + 1 ? 10.0 : 0.0 for y in 1:3]
                @test [get(rc.converter_investment[y], ("acdc", 1), 0.0) for y in 1:3] ≈
                      want atol = 1e-6
                @test count(startswith("conv_inv_"), names_of(mc)) == 3 - lead
                @test rc.total_investment_by_year ≈
                      [y == max(lead, 1) && lead < 3 ? 1.0e-3 : 0.0 for y in 1:3] atol = 1e-9
                @test (lead == 0 ? isempty : !isempty)(ESFEX.construction_times(cinp))
                lead == 1 && @test occursin("Under construction: c1 10.0 MW (in service in 2026)",
                                            ESFEX.log_solution_summary(rc, cinp))
            end

            # --- A myopic year: nothing until as many years were planned
            # before as the works take, which are paid in them ---
            myopic(net, before; kw...) = mk(net; ny = 1, years = [2025 + before],
                                            years_before = before, kw...)
            for (net, base_mw) in ((net2(0.0, [0, 2]), 0.0), (net2(10.0, [0, 2]), 10.0),
                                   (net2(10.0, [0, 0]; own = Dict((1, 2) => (2.0e-4, 30.0)),
                                         own_lead = Dict((1, 2) => 2)), 10.0))
                me, _, re = solved(myopic(net, 1))
                @test isempty(filter(n -> occursin("trans", n), names_of(me)))
                @test maximum(abs, mvals(me, "pf_1_1_2_y1_d1")) ≈ base_mw atol = 1e-6
                ml, _, rl = solved(myopic(net, 2))
                @test built(rl, 1) ≈ [30.0] atol = 1e-6
                @test rl.total_investment_before ≈ [3.0e-3, 3.0e-3] atol = 1e-9
                @test rl.budget_spent[0] ≈ 3.0e-3 atol = 1e-9
                @test maximum(abs, mvals(ml, "pf_1_1_2_y1_d1")) ≈ base_mw + 30 atol = 1e-6
            end
            for (before, mw) in ((0, 0.0), (1, 10.0), (3, 10.0))
                mc, _, rc = solved(myopic(net2(10.0, Int[]; conv = [conv(1)]), before))
                @test get(rc.converter_investment[1], ("acdc", 1), 0.0) ≈ mw atol = 1e-6
                @test sum(rc.total_investment_before; init = 0.0) ≈ mw * 1.0e-4 atol = 1e-9
                # A converter is outside the budget: no row for its works
                @test collect(keys(rc.budget_spent)) == [1]
            end

            # --- A reservoir expansion that takes a year (the case of
            # "master reservoir builds raise the reservoir's level bounds") ---
            hydro(lead) = ESFEX.with_fields(
                mkgen("Hydro", "Renewable", "Water", [50.0], [0.0], ones(H24, 1);
                      nb = 1, H = H24);
                reservoir_capacity = [100.0], reservoir_initial_level = [0.5],
                reservoir_min_level = [0.0], reservoir_max_level = [1.0],
                reservoir_inflow = fill(25.0, H24, 1), reservoir_turbine_efficiency = [1.0],
                reservoir_evaporation_rate = [0.0], reservoir_pump_capacity = [0.0],
                reservoir_pump_efficiency = [1.0], reservoir_spillage_allowed = true,
                reservoir_invest_cost = [1.0e-6], reservoir_invest_max = [1000.0],
                reservoir_lead_time = lead)
            @test hydro(0).reservoir_lead_time == 0
            @test ESFEX.generators_for_day([hydro(2)], 1, H24)[1].reservoir_lead_time == 2
            diesel = mkgen("Diesel", "Non-renewable", "Diesel", [100.0], [1.0e-3],
                           ones(H24, 1); nb = 1, H = H24)
            dem = reshape(vcat(zeros(12), fill(50.0, 12)), H24, 1)
            for lead in (1, 3)
                rinp = MasterProblemInput(
                    years = [2025, 2026, 2027], network = net1, generators = [hydro(lead), diesel],
                    batteries = BatteryConfig[], base_demand = repeat(dem, 3),
                    target_re_penetration = 0.0, initial_re_penetration = 0.0,
                    representative_days_per_year = 1, min_day_separation = 1,
                    hours_per_year = [24, 24, 24], verbose = false)
                mr, _, rr = solved(rinp)
                want = lead == 1 ? [0.0, 200.0, 0.0] : zeros(3)
                @test [get(rr.reservoir_investment[y], 1, [0.0])[1] for y in 1:3] ≈ want atol = 1e-6
                # Water for 400 of the 600 MWh with 100 MWh of reservoir
                @test sum(mvals(mr, "op_y1_d1_gen[1,")) ≈ 400.0 rtol = 1e-6
                @test sum(mvals(mr, "op_y2_d1_gen[1,")) ≈ (lead == 1 ? 600.0 : 400.0) rtol = 1e-6
                @test rr.total_investment_by_year ≈ [lead == 1 ? 2.0e-4 : 0.0, 0.0, 0.0] atol = 1e-12
                @test isempty(unconstrained_variables(mr))
                lead == 1 && @test occursin(
                    "Under construction: Reservoir of Hydro 200.0 MWh (in service in 2026)",
                    ESFEX.log_solution_summary(rr, rinp))
                # A myopic year with one or two planned before it
                for before in 1:2
                    yinp = ESFEX.with_fields(rinp; years = [2025 + before], base_demand = dem,
                                             hours_per_year = [24], years_before = before)
                    _, _, ry = solved(yinp)
                    @test get(ry.reservoir_investment[1], 1, [0.0])[1] ≈
                          (lead == 1 ? 200.0 : 0.0) atol = 1e-6
                    @test ry.total_investment_before[end] ≈ (lead == 1 ? 2.0e-4 : 0.0) atol = 1e-12
                end
            end
        end

        @testset "master economics: annuities, RE shortfall per MWh, budget" begin
            # One node, 50 MW flat, gas at 30 $/MWh. PV (25-year life)
            # is the candidate; hours_per_year = 24 × days makes each
            # representative day stand for itself (scaling 1).
            r = 0.05
            crf(life) = ESFEX.capital_recovery_factor(r, life)
            o = [0.0]
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0], [30.0],
                        ones(H24, 1); nb = 1, H = H24)
            pvtech(avail; cost, imax = [100.0]) =
                TechnologyConfig("PV", "Renewable", "Sun", cost, imax, avail,
                                 [1.0], [1.0], [1.0], [1.0], o, o, o, o, o, o, o, o,
                                 [25.0], o, o, 50.0, "AC", false, [1.0])
            solve_master(inp) = begin
                m, v, _ = create_master_problem(inp; use_representative_days = true)
                ESFEX.set_silent(m)
                optimize!(m)
                @test string(termination_status(m)) == "OPTIMAL"
                m, v
            end

            # --- CRF and the annuity sum (OBJ-2, OBJ-3) ---
            @test crf(20) ≈ r * 1.05^20 / (1.05^20 - 1)
            @test ESFEX.capital_recovery_factor(0.0, 20) ≈ 1 / 20
            # A 2-year build in a 3-year horizon: two payments worth
            # (1 + r) × the overnight cost at the build year; a build in the
            # last year pays one annuity
            @test ESFEX.annuity_npv_factor(r, 2, 1, 3) ≈ 1 + r
            @test ESFEX.annuity_npv_factor(r, 2, 2, 3) ≈ (1 + r) / (1 + r)
            @test ESFEX.annuity_npv_factor(r, 25, 3, 3) ≈ crf(25) / (1 + r)^2
            @test ESFEX.annuity_npv_factor(0.0, 4, 1, 10) ≈ 1.0
            @test collect(ESFEX.annuity_years(2, 2.5, 10)) == [2, 3, 4]
            sun = reshape(vcat(zeros(6), ones(12), zeros(6)), H24, 1)
            inp3 = MasterProblemInput(years = [2025, 2026, 2027], network = net1,
                generators = [gas], batteries = BatteryConfig[],
                technologies = [pvtech(repeat(sun, 3); cost = [1.0], imax = [10.0])],
                base_demand = fill(50.0, 3H24, 1), target_re_penetration = 0.0,
                initial_re_penetration = 0.0, representative_days_per_year = 1,
                min_day_separation = 1, hours_per_year = [24, 24, 24],
                max_curtailment_ratio = 1.0, curtailment_cost = 0.0, verbose = false)
            model = ESFEX.Model()
            vars = ESFEX.build_master_variables!(model, inp3)
            e = ESFEX.build_investment_cost_expression(vars, inp3)
            for y in 1:3
                @test coefficient(e, vars.tech_investment[y][1][1]) ≈
                      crf(25) * sum(1 / (1 + r)^(k - 1) for k in y:3)
            end
            # Two-year investment periods: a period's build pays from its
            # first year
            inp4 = ESFEX.with_fields(inp3; years = [2025, 2026, 2027, 2028],
                investment_resolution_hours = 2 * 8760, hours_per_year = fill(24, 4),
                base_demand = fill(50.0, 4H24, 1))
            model4 = ESFEX.Model()
            vars4 = ESFEX.build_master_variables!(model4, inp4)
            e4 = ESFEX.build_investment_cost_expression(vars4, inp4)
            @test sort(collect(keys(vars4.tech_investment))) == [1, 3]
            @test coefficient(e4, vars4.tech_investment[3][1][1]) ≈
                  crf(25) * (1 / (1 + r)^2 + 1 / (1 + r)^3)

            # --- A PV build late in the horizon is now economic ---
            # Sun only in the third year. 1 MW of PV saves 12 MWh × 30 $ of
            # gas a year (360 $): more than its annuity (4000 $ × crf(25) =
            # 280 $) but far less than its overnight cost. Charged in full
            # in the build year with no residual value it was never built.
            avail = vcat(zeros(2H24, 1), sun)
            late = ESFEX.with_fields(inp3; technologies = [pvtech(avail; cost = [4000.0])])
            m, v = solve_master(late)
            res = extract_master_solution(m, v, late)
            @test res.tech_investment[3][1][1] ≈ 50.0 rtol = 1e-6
            @test res.tech_investment[1][1][1] ≈ 0.0 atol = 1e-6
            @test res.tech_investment[2][1][1] ≈ 0.0 atol = 1e-6
            # Reporting: overnight cost in the build year, the annuity paid
            @test res.total_investment_by_year ≈ [0.0, 0.0, 50.0 * 4000.0] atol = 1e-3
            @test res.annuity_cost_by_year ≈ [0.0, 0.0, 50.0 * 4000.0 * crf(25)] atol = 1e-3
            # The stream behind it: (build year, life, annuity per year)
            @test length(res.annuity_streams) == 1
            @test res.annuity_streams[1][1:2] == (3, 25.0)
            @test res.annuity_streams[1][3] ≈ 50.0 * 4000.0 * crf(25) rtol = 1e-9
            br = run_benders_decomposition(late; max_iterations = 40, tolerance = 1e-7,
                                           verbose_benders = false)
            @test br.objective ≈ objective_value(m) rtol = 1e-6
            @test br.solution.tech_investment[3][1][1] ≈ 50.0 rtol = 1e-4
            @test br.solution.annuity_cost_by_year ≈ res.annuity_cost_by_year rtol = 1e-4
            @test br.solution.annuity_streams[1][3] ≈ res.annuity_streams[1][3] rtol = 1e-4

            # --- Annual RE target, shortfall priced per MWh ---
            # Two representative days, the first with 12 h of sun, the
            # second dark; a 20 % target of the 2400 MWh. PV (annuity 700 $
            # per MW) is worth building up to the target at 1000 $ per MWh
            # missing: 40 MW make the 480 MWh on the sunny day. The target
            # used to hold on each day: 20 MW for the sunny one, the dark
            # one short at the penalty.
            sun2 = vcat(sun, zeros(H24, 1))
            re_inp(; kw...) = MasterProblemInput(; years = [2025], network = net1,
                generators = [gas], batteries = BatteryConfig[],
                technologies = [pvtech(sun2; cost = [700.0 / crf(25)])],
                base_demand = fill(50.0, 2H24, 1), target_re_penetration = 0.2,
                initial_re_penetration = 0.2, representative_days_per_year = 2,
                min_day_separation = 1, hours_per_year = [2H24],
                fre_penetration_loss_penalty = 1000.0,
                max_curtailment_ratio = 1.0, curtailment_cost = 0.0, verbose = false, kw...)
            inp = re_inp()
            m, v = solve_master(inp)
            res = extract_master_solution(m, v, inp)
            @test res.tech_investment[1][1][1] ≈ 40.0 rtol = 1e-6
            @test value(v.slack_re_target[(0, 1, 1)]) ≈ 0.0 atol = 1e-6
            @test res.re_penetration_by_year[1] ≈ 0.2 rtol = 1e-6
            @test res.re_penetration_by_system["global"][1] ≈ 0.2 rtol = 1e-6
            # The same with TSAM periods (weight 1 each) and with Benders
            tinp = re_inp(use_tsam = true, tsam_period_start_hours = [[1, 25]],
                          tsam_period_weights = [[1.0, 1.0]])
            tm, tv = solve_master(tinp)
            @test objective_value(tm) ≈ objective_value(m) rtol = 1e-9
            @test value(tv.tech_investment[1][1][1]) ≈ 40.0 rtol = 1e-6
            br = run_benders_decomposition(inp; max_iterations = 40, tolerance = 1e-7,
                                           verbose_benders = false)
            @test br.objective ≈ objective_value(m) rtol = 1e-6
            @test br.solution.tech_investment[1][1][1] ≈ 40.0 rtol = 1e-4
            @test br.solution.re_penetration_by_year[1] ≈ 0.2 rtol = 1e-4

            # 30 MW at most: 360 MWh, 120 MWh short, paid 1000 $ per MWh (it
            # used to be a fraction of the target at 1 M$ per 100 %)
            sinp = re_inp(technologies = [pvtech(sun2; cost = [700.0 / crf(25)], imax = [30.0])])
            sm, sv = solve_master(sinp)
            s = sv.slack_re_target[(0, 1, 1)]
            @test value(s) ≈ 120.0 rtol = 1e-6
            @test coefficient(objective_function(sm), s) ≈ 1000.0
            sres = extract_master_solution(sm, sv, sinp)
            @test sres.re_penetration_by_year[1] ≈ 0.15 rtol = 1e-6
            @test ESFEX.diagnose_infeasibility(sm, sv, sinp)["re_target_s1_y1"] ≈ 120.0 rtol = 1e-6
            sbr = run_benders_decomposition(sinp; max_iterations = 40, tolerance = 1e-7,
                                            verbose_benders = false)
            @test sbr.objective ≈ objective_value(sm) rtol = 1e-6
            @test sbr.solution.re_penetration_by_year[1] ≈ 0.15 rtol = 1e-4
            # A stochastic scenario prices its own shortfall with its multiplier
            sc = [Scenario("s", 1.0, ScenarioMultipliers(penalty_fre_penetration = 2.0))]
            stm, stv, _, _ = create_stochastic_master_problem(StochasticMasterInput(sinp, sc, true))
            ESFEX.set_silent(stm)
            optimize!(stm)
            @test coefficient(objective_function(stm), stv.slack_re_target[(1, 1, 1)]) ≈ 2000.0
            @test objective_value(stm) ≈ objective_value(sm) + 120.0 * 1000.0 rtol = 1e-6
            # Without a configured penalty: the dispatch's 100 $/MWh
            zm, zv = solve_master(re_inp(fre_penetration_loss_penalty = 0.0))
            @test coefficient(objective_function(zm), zv.slack_re_target[(0, 1, 1)]) ≈ 100.0
            # Without a target and without a minimum increment nothing is
            # asked of the share: no row, no slack and no PV (the clamped
            # steps held the year at the 20 % initial share: 40 MW). The row
            # held every generation variable of the year
            ninp = re_inp(target_re_penetration = 0.0)
            nm, nv = solve_master(ninp)
            @test isempty(nv.slack_re_target)
            @test constraint_by_name(nm, "re_target_s1_y1") === nothing
            @test extract_master_solution(nm, nv, ninp).tech_investment[1][1][1] ≈ 0.0 atol = 1e-6
            @test !haskey(ESFEX.diagnose_infeasibility(nm, nv, ninp), "re_target_s1_y1")
            nbr = run_benders_decomposition(ninp; max_iterations = 40, tolerance = 1e-7,
                                            verbose_benders = false)
            @test nbr.objective ≈ objective_value(nm) rtol = 1e-6
            @test nbr.solution.tech_investment[1][1][1] ≈ 0.0 atol = 1e-4
            # A minimum increment asks for its floor without a target
            fm, fv = solve_master(re_inp(target_re_penetration = 0.0, min_re_increment = 0.05))
            @test haskey(fv.slack_re_target, (0, 1, 1))
            @test constraint_by_name(fm, "re_target_s1_y1") !== nothing

            # --- The annual budget binds ---
            # A budget of 0.1 M$ buys 10 MW (overnight 10,000 $ each). At 5000 $ per
            # MWh missing, a MW of PV saves 60,000 $ a year: more than its
            # overnight cost plus the old 1:1 budget slack (20,000 $), less than
            # the slack at 10 per unit over the budget.
            binp = re_inp(technologies = [pvtech(sun2; cost = [1.0e4])],
                          fre_penetration_loss_penalty = 5000.0, max_annual_investment = 1.0e5)
            bm, bv = solve_master(binp)
            bres = extract_master_solution(bm, bv, binp)
            @test bres.tech_investment[1][1][1] ≈ 10.0 rtol = 1e-6
            @test value(bv.slack_budget[1]) ≈ 0.0 atol = 1.0
            @test bres.total_investment_by_year[1] ≈ 1.0e5 rtol = 1e-6
            # The slack is in M$
            @test coefficient(objective_function(bm), bv.slack_budget[1]) ≈
                  10.0 * ESFEX.BUDGET_ROW_UNIT
            bbr = run_benders_decomposition(binp; max_iterations = 40, tolerance = 1e-7,
                                            verbose_benders = false)
            @test bbr.objective ≈ objective_value(bm) rtol = 1e-6

            # The price of the case decides: at 3 $ per $ over the budget
            # (penalties.investment_budget_violation) those MW are worth it
            linp = re_inp(technologies = [pvtech(sun2; cost = [1.0e4])], budget_slack_penalty = 3.0,
                          fre_penetration_loss_penalty = 5000.0, max_annual_investment = 1.0e5)
            lm, lv = solve_master(linp)
            lres = extract_master_solution(lm, lv, linp)
            @test lres.tech_investment[1][1][1] > 11.0
            @test value(lv.slack_budget[1]) * ESFEX.BUDGET_ROW_UNIT ≈
                  1.0e4 * lres.tech_investment[1][1][1] - 1.0e5 rtol = 1e-6
            lbr = run_benders_decomposition(linp; max_iterations = 40, tolerance = 1e-7,
                                            verbose_benders = false)
            @test lbr.objective ≈ objective_value(lm) rtol = 1e-6

            # --- Adequacy shortfall at VOLL × the node's peak hours ---
            # 100 MW of gas for a 100 MW peak × 1.15: 15 MW short. The peak
            # period is every step of a flat day: 24 h × the default VOLL (10⁷ $/MWh) per MW.
            ainp = ESFEX.with_fields(inp3; base_demand = fill(100.0, 3H24, 1),
                                     technologies = TechnologyConfig[], planning_reserve = true)
            am, av = solve_master(ainp)
            @test value(av.slack_capacity[(1, 1)]) ≈ 15.0 rtol = 1e-6
            @test coefficient(objective_function(am), av.slack_capacity[(2, 1)]) ≈
                  1.0e7 * 24 / (1 + r)
        end

        @testset "master: investment variables stay out of the hourly rows" begin
            # Every technology, battery and corridor build used to be summed,
            # with its degradation, into each hourly row of every later year:
            # dense columns that stalled interior-point solvers on large
            # masters. Per-year capacity state variables now carry it: the same
            # optimum, and an investment column has the same few nonzeros
            # however many hours the master models.
            nb, ny = 2, 3
            Hy = 24 * 4                       # four days per modelled year
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            line = TransmissionLineData("l1", 1, 2, 20.0, 0.1, 0.0, 0.0, 100.0, 220.0, 1,
                                        50.0, "AC", 0.0)
            net = NetworkConfig(2, 2, buses, [1, 2], [0 20.0; 20.0 0], zeros(2, 2),
                100.0, 0.4, 220.0, 0.6, 1, [2.0e-4, 2.0e-4], [100.0, 100.0], [line],
                TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
            gas = mkgen("Gas", "Non-renewable", "Gas", [80.0, 0.0], [1.0e-4, 0.0],
                        ones(Hy, nb); nb = nb, H = Hy)
            sun = [max(0.0, sin(pi * (mod(h - 1, 24) - 6) / 12)) * (1.0 - 0.1 * ((h - 1) ÷ 24))
                   for h in 1:Hy]
            z, o = zeros(nb), ones(nb)
            pv = TechnologyConfig("PV", "Renewable", "Solar", [3.0e-4, 3.0e-4], [100.0, 100.0],
                hcat(sun, sun), o, o, o, o, z, z, z, z, [1.0e-6, 1.0e-6], z, z, z,
                [2.0, 2.0], [0.05, 0.05], z, 50.0, "AC", false, o)
            li = BatteryTechnologyConfig("Li", [2.0e-4, 2.0e-4], [5.0e-5, 5.0e-5],
                [50.0, 50.0], [200.0, 200.0], 1.0, 8.0, [0.95, 0.95], [0.95, 0.95], z,
                [15.0, 15.0], [0.5, 0.5], z, o, z, z, [1.0e-7, 1.0e-7], false, "AC", z, o,
                z, z, [1.0e-6, 1.0e-6], true, zeros(0, nb))
            dem = hcat(fill(10.0, Hy), [30.0 + 5.0 * sin(2pi * h / 24) for h in 1:Hy])
            inp(days) = MasterProblemInput(
                years = collect(2025:2025 + ny - 1), network = net, generators = [gas],
                batteries = BatteryConfig[], technologies = [pv], battery_technologies = [li],
                base_demand = repeat(dem, ny, 1), hours_per_year = fill(Hy, ny),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                representative_days_per_year = days, min_day_separation = 1,
                demand_growth = 0.05, loss_model = "none", planning_reserve = true, verbose = false)
            inv_pfx = ("tech_inv", "bat_tech_pow_inv", "bat_tech_cap_inv", "trans_inv")
            function inv_nonzeros(model)
                cnt = Dict{String, Int}(name(v) => 0 for v in all_variables(model)
                                        if any(startswith(name(v), p) for p in inv_pfx))
                for (F, S) in list_of_constraint_types(model)
                    F <: AffExpr || continue
                    for c in all_constraints(model, F, S), (v, a) in constraint_object(c).func.terms
                        a != 0 && haskey(cnt, name(v)) && (cnt[name(v)] += 1)
                    end
                end
                return cnt
            end
            counts = Dict{Int, Dict{String, Int}}()
            for days in (1, 3)
                input = inp(days)
                m1, v1, _ = create_master_problem(input)
                m0, v0, _ = create_master_problem(input; capacity_states = false)
                # The costs here are 1e-7 to 1e-4 per unit, the size of the
                # solver's default dual tolerance (1e-7, absolute), which
                # then leaves the two optima 5e-6 apart
                for m in (m1, m0)
                    ESFEX.JuMP.set_attribute(m, "dual_feasibility_tolerance", 1e-10)
                end
                optimize!(m1)
                optimize!(m0)
                @test string(termination_status(m1)) == "OPTIMAL"
                @test objective_value(m1) ≈ objective_value(m0) rtol = 1e-9
                r1 = extract_master_solution(m1, v1, input)
                r0 = extract_master_solution(m0, v0, input)
                @test r1.total_investment_by_year ≈ r0.total_investment_by_year rtol = 1e-6
                # Something of each kind is built, so the rows above matter
                @test sum(sum(v) for d in values(r1.tech_investment) for v in values(d)) > 1
                @test sum(sum(v) for d in values(r1.bat_tech_power_investment)
                          for v in values(d)) > 1
                @test sum(sum(values(d)) for d in values(r1.transfer_investment)) > 1
                counts[days] = inv_nonzeros(m1)
                # Without the states a build's column grows with the hours
                @test maximum(values(inv_nonzeros(m0))) > 24 * days
            end
            @test counts[1] == counts[3]
            @test maximum(values(counts[3])) <= 2 * ny + 6
        end

        @testset "reserves are pooled per system" begin
            # Node 1 has 50 MW of load and no unit; node 2 has the only
            # (reservable) unit, 200 MW for 100 MW of load. A 20 % static
            # reserve (10 MW per node) used to be held per node, so node 1
            # was always 10 MW short although the system had 100 MW free.
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            line = TransmissionLineData("l1", 1, 2, 100.0, 0.1, 0.0, 0.0, 100.0, 220.0,
                                        1, 50.0, "AC")
            net2 = NetworkConfig(2, 2, buses, [1, 2], [0 100.0; 100.0 0], zeros(2, 2),
                100.0, 0.4, 220.0, 0.6, 1, [0.0, 0.0], [0.0, 0.0],
                [line], TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
            gas(rated; H) = ESFEX.with_fields(
                mkgen("Gas", "Non-renewable", "Gas", [0.0, rated], [1.0e-5, 1.0e-5],
                      ones(H, 2); nb = 2, H = H); reservable = true)
            two_systems = [CO2BudgetGroup("A", [1], Inf, 1.0), CO2BudgetGroup("B", [2], Inf, 1.0)]
            H = 2
            function dispatch(rated; groups = CO2BudgetGroup[], rd = Dict{Int, Float64}())
                input = PowerSystemInput(
                    name = "res2", year = 2025, network = net2, generators = [gas(rated; H = H)],
                    batteries = BatteryConfig[], demand = fill(50.0, H, 2),
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    reserve_static_default_ratio = 0.2, reserve_dynamic_requirement = rd,
                    dynamic_reserve_contribution = 0.1,
                    loss_of_reserve_static = 1.0, loss_of_reserve_dynamic = 1.0,
                    loss_of_load_penalty = 100.0, loss_model = "none",
                    co2_budget_groups = groups,
                    mode = "economic_dispatch", solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                return ESFEX.node_hour_values(vars.reserve_static_loss, 2, H),
                       ESFEX.node_hour_values(vars.reserve_dynamic_loss, 2, H),
                       ESFEX.node_hour_values(vars.reserve_static, 2, H)
            end
            # One system: node 2's headroom holds node 1's reserve too.
            rs_loss, _, rs = dispatch(200.0)
            @test sum(rs_loss) ≈ 0.0 atol = 1e-6
            @test rs ≈ fill(10.0, 2, H) atol = 1e-6
            # 110 MW: 10 MW free for 20 MW of reserve. The shortfall is shared
            # in proportion to each node's requirement.
            rs_loss, _, _ = dispatch(110.0)
            @test rs_loss ≈ fill(5.0, 2, H) atol = 1e-6
            # Merged run, one system per node: system A has no unit of its own.
            rs_loss, _, _ = dispatch(200.0; groups = two_systems)
            @test rs_loss[1, :] ≈ fill(10.0, H) atol = 1e-6
            @test rs_loss[2, :] ≈ zeros(H) atol = 1e-6
            # Dynamic reserve at node 1, held by node 2's unit (0.1 × 200 MW).
            _, rd_loss, _ = dispatch(200.0; rd = Dict(1 => 15.0))
            @test sum(rd_loss) ≈ 0.0 atol = 1e-6
            _, rd_loss, _ = dispatch(200.0; rd = Dict(1 => 25.0))
            @test rd_loss[1, :] ≈ fill(5.0, H) atol = 1e-6

            # Master and Benders: same pooled reserve over one representative day
            function res_master(groups; ratio = 0.2)
                MasterProblemInput(
                    years = [2025], network = net2, generators = [gas(200.0; H = H24)],
                    batteries = BatteryConfig[], base_demand = fill(50.0, H24, 2),
                    target_re_penetration = 0.0, initial_re_penetration = 0.0,
                    reserve_margin = 0.0, reserve_static_default_ratio = ratio,
                    loss_of_reserve_static = 1.0e-3, co2_budget_groups = groups,
                    representative_days_per_year = 1, min_day_separation = 1,
                    loss_model = "none", verbose = false)
            end
            for (groups, short) in ((CO2BudgetGroup[], 0.0), (two_systems, 10.0 * H24))
                inp = res_master(groups)
                model, _ = master1(inp)
                @test sum(mvals(model, "op_y1_d1_rs_loss")) ≈ short atol = 1e-6
                br = run_benders_decomposition(inp; max_iterations = 40, tolerance = 1e-7,
                                               verbose_benders = false)
                @test br.gap < 1e-6
                @test br.objective ≈ objective_value(model) rtol = 1e-6
            end

            # Without a requirement the master's day has no reserve variable
            # or row, and costs what the reserve held for free costs
            held, _ = master1(res_master(CO2BudgetGroup[]))
            inp = res_master(CO2BudgetGroup[]; ratio = 0.0)
            model, _ = master1(inp)
            @test !any(v -> occursin("_rs", name(v)) || startswith(name(v), "reserve_"),
                       all_variables(model))
            @test !any(startswith("reserve_"),
                       [name(c) for (F, S) in list_of_constraint_types(model)
                        for c in all_constraints(model, F, S)])
            @test objective_value(model) ≈ objective_value(held) rtol = 1e-9
            br = run_benders_decomposition(inp; max_iterations = 40, tolerance = 1e-7,
                                           verbose_benders = false)
            @test br.gap < 1e-6
            @test br.objective ≈ objective_value(model) rtol = 1e-6
        end

        @testset "master: units it builds hold reserve, as in the dispatch" begin
            # 50 MW of load on a cheap unit that is not reservable; a 20 %
            # static reserve (10 MW) needs another unit. The master's built
            # capacity held no reserve, so it paid the shortfall forever
            # instead of building a reservable peaker or battery.
            o = [0.0]
            base = mkgen("Base", "Non-renewable", "Gas", [100.0], [1.0e-5],
                         ones(H24, 1); nb = 1, H = H24)
            gt(avail, reservable) = TechnologyConfig("GT", "Non-renewable", "Gas", [1.0e-3],
                [100.0], fill(avail, H24, 1), [1.0], [1.0], [1.0], [1.0], o, o, o, [1.0e-3],
                o, o, o, o, [25.0], o, o, 50.0, "AC", reservable, [1.0])
            li(reservable) = ESFEX.with_fields(
                BatteryTechnologyConfig("LiNew", [1.0e-3], [1.0e-4], [100.0], [400.0], 1.0, 8.0,
                    [0.95], [0.95], o, [15.0], [0.5], [0.0], [1.0], o, o, o, false, "AC", o,
                    [1.0]); reservable = reservable)
            res_inp(techs, bts) = MasterProblemInput(
                years = [2025], network = net1, generators = [base],
                batteries = BatteryConfig[], technologies = techs, battery_technologies = bts,
                base_demand = fill(50.0, H24, 1),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                reserve_margin = 0.0, reserve_static_default_ratio = 0.2,
                loss_of_reserve_static = 1.0e-3,
                representative_days_per_year = 1, min_day_separation = 1,
                loss_model = "none", verbose = false)
            # The battery the master builds holds the 10 MW with energy
            # behind them for `reserve_duration` hours: 10 × τ / 0.95 MWh,
            # the 10 MWh of its shortest duration with 0 hours
            for (tau, mwh, nvar) in ((1.0, 10.0 / 0.95, 48), (2.0, 20.0 / 0.95, 48), (0.0, 10.0, 0))
                inp = ESFEX.with_fields(res_inp(TechnologyConfig[], [li(true)]);
                                        reserve_duration = Dict(1 => tau))
                model, mvars = master1(inp)
                @test value(mvars.bat_tech_power_investment[1][1][1]) ≈ 10.0 atol = 1e-6
                @test value(mvars.bat_tech_capacity_investment[1][1][1]) ≈ mwh atol = 1e-6
                @test sum(mvals(model, "op_y1_d1_rs_loss")) ≈ 0.0 atol = 1e-6
                @test length(mvals(model, "bat_tech_res")) == nvar
                br = run_benders_decomposition(inp; max_iterations = 60, tolerance = 1e-7,
                                               verbose_benders = false)
                @test br.gap < 1e-6
                @test br.objective ≈ objective_value(model) rtol = 1e-6
            end
            # (technologies, battery technologies, MW built, reserve shortfall)
            cases = (
                ([gt(1.0, true)], BatteryTechnologyConfig[], 10.0, 0.0),
                # Headroom is built capacity × availability, as in the dispatch
                ([gt(0.5, true)], BatteryTechnologyConfig[], 20.0, 0.0),
                ([gt(1.0, false)], BatteryTechnologyConfig[], 0.0, 10.0 * H24),
                (TechnologyConfig[], [li(true)], 10.0, 0.0),
                (TechnologyConfig[], [li(false)], 0.0, 10.0 * H24),
            )
            for (techs, bts, built, short) in cases
                inp = res_inp(techs, bts)
                model, mvars = master1(inp)
                @test sum(mvals(model, "op_y1_d1_rs_loss")) ≈ short atol = 1e-6
                mw = isempty(techs) ? value(mvars.bat_tech_power_investment[1][1][1]) :
                                      value(mvars.tech_investment[1][1][1])
                @test mw ≈ built atol = 1e-6
                br = run_benders_decomposition(inp; max_iterations = 60, tolerance = 1e-7,
                                               verbose_benders = false)
                @test br.gap < 1e-6
                @test br.objective ≈ objective_value(model) rtol = 1e-6
            end

            # The dispatch, with the 20 MW the master built as an existing
            # unit at availability 0.5, holds the same 10 MW without shortfall
            peaker = ESFEX.with_fields(
                mkgen("GT", "Non-renewable", "Gas", [20.0], [1.0e-3], fill(0.5, H24, 1);
                      nb = 1, H = H24); reservable = true)
            input = PowerSystemInput(
                name = "res_built", year = 2025, network = net1, generators = [base, peaker],
                batteries = BatteryConfig[], demand = fill(50.0, H24, 1),
                temporal = TemporalConfig(H24, 1, H24, 0, H24, H24, 1, 1, 1),
                reserve_static_default_ratio = 0.2, loss_of_reserve_static = 1.0e-3,
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            optimize!(model)
            @test sum(value.(vars.reserve_static_loss)) ≈ 0.0 atol = 1e-6
        end

        @testset "master: the simplex solves what the default method leaves undecided" begin
            # Two buses and a line, one reservable unit and a 20 % static
            # reserve pooled over the system: 297 variables, costs from 1e-5
            # to 1e-3. HiGHS 1.16's interior point without crossover, the
            # method a monolithic master gets when its configuration sets
            # none, ends it "no progress" (OTHER_ERROR), as HiPO and as IPX
            # alone, and the run stopped there. With that method's fallback
            # the simplex solves it, and the plan is the simplex's.
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            line = TransmissionLineData("l1", 1, 2, 100.0, 0.1, 0.0, 0.0, 100.0, 220.0,
                                        1, 50.0, "AC")
            net2 = NetworkConfig(2, 2, buses, [1, 2], [0 100.0; 100.0 0], zeros(2, 2),
                100.0, 0.4, 220.0, 0.6, 1, [0.0, 0.0], [0.0, 0.0],
                [line], TransformerData[], ACDCConverterData[], FrequencyConverterData[], 0.1)
            gas = ESFEX.with_fields(
                mkgen("Gas", "Non-renewable", "Gas", [0.0, 200.0], [1.0e-5, 1.0e-5],
                      ones(H24, 2); nb = 2, H = H24); reservable = true)
            inp(; kw...) = MasterProblemInput(;
                years = [2025], network = net2, generators = [gas],
                batteries = BatteryConfig[], base_demand = fill(50.0, H24, 2),
                target_re_penetration = 0.0, initial_re_penetration = 0.0,
                reserve_margin = 0.0, reserve_static_default_ratio = 0.2,
                loss_of_reserve_static = 1.0e-3,
                representative_days_per_year = 1, min_day_separation = 1,
                loss_model = "none", verbose = false, kw...)
            ref, _, _ = create_master_problem(inp())
            optimize_master!(ref)
            @test termination_status(ref) == ESFEX.MOI.OPTIMAL
            @test !haskey(ref.ext, :method_fallback)
            ipm = Dict{String, Any}("solver" => "ipm", "hipo_system" => "augmented",
                                    "run_crossover" => "off")
            simplex = Dict{String, Any}("solver" => "simplex")
            model, _, _ = create_master_problem(
                inp(solver_options = ipm, method_fallback = simplex))
            @test model.ext[:method_fallback] == simplex
            optimize_master!(model)
            @test termination_status(model) == ESFEX.MOI.OPTIMAL
            @test objective_value(model) ≈ objective_value(ref) rtol = 1e-6
            @test sum(mvals(model, "op_y1_d1_rs_loss")) ≈ 0.0 atol = 1e-3
            # The method is set back: another solve of the model starts with it
            @test ESFEX.JuMP.get_attribute(model, "solver") == "ipm"
        end

        @testset "dispatch charges converter costs and full start-ups" begin
            # Converter variable cost: build_objective! ran before the
            # converter variables existed, so the term was always empty.
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            line = TransmissionLineData("l1", 1, 2, 10.0, 0.1, 0.0, 0.0, 100.0, 220.0,
                                        1, 50.0, "AC")
            conv = ACDCConverterData("c1", "VSC", 1, 2, 220.0, 320.0, 40.0, 0.0,
                1.0, 1.0, 0.0, -50.0, 50.0, 1.0, 0.05, 0.01, 1.0e-3, 0.0, 2.0e-6, 50.0,
                30, 0, 0.0)
            net2 = NetworkConfig(2, 2, buses, [1, 2], [0 10.0; 10.0 0], zeros(2, 2),
                100.0, 0.4, 220.0, 0.6, 1, [0.0, 0.0], [0.0, 0.0],
                [line], TransformerData[], [conv], FrequencyConverterData[], 0.1)
            gas = mkgen("Gas", "Non-renewable", "Gas", [100.0, 0.0], [1.0e-5, 0.0],
                        ones(H24, 2); nb = 2, H = H24)
            input = PowerSystemInput(
                name = "conv", year = 2025, network = net2, generators = [gas],
                batteries = BatteryConfig[], demand = hcat(zeros(H24), fill(50.0, H24)),
                temporal = TemporalConfig(H24, 1, H24, 0, H24, H24, 1, 1, 1),
                loss_model = "none",
                mode = "economic_dispatch", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            optimize!(model)
            rect = value.(vars.acdc_rectify[1, :])
            @test sum(rect) ≈ 40.0 * H24 atol = 1e-6
            res = extract_solution(model, vars, input)
            @test res.cost_breakdown.converter_cost ≈ sum(rect) * 2.0e-6 rtol = 1e-6
            @test coefficient(objective_function(model), vars.acdc_rectify[1, 1]) ≈ 2.0e-6

            # Start-ups are events: one start costs start_up_cost, not
            # start_up_cost × window/8760 (the objective prorated it).
            gen = ESFEX.with_fields(
                mkgen("Gas", "Non-renewable", "Gas", [100.0], [1.0e-5],
                      ones(H24, 1); nb = 1, H = H24);
                min_power = [0.5], start_up_cost = [2.0e-3])
            input = PowerSystemInput(
                name = "uc", year = 2025, network = net1, generators = [gen],
                batteries = BatteryConfig[],
                demand = reshape(vcat(zeros(12), fill(100.0, 12)), H24, 1),
                temporal = TemporalConfig(H24, 1, H24, 0, H24, H24, 1, 1, 1),
                mode = "unit_commitment", solver_name = "highs", verbose = false)
            model, vars = create_power_system(input)
            optimize!(model)
            @test coefficient(objective_function(model), vars.gen_startup[1, 1, 13]) ≈ 2.0e-3
            res = extract_solution(model, vars, input)
            @test objective_value(model) ≈ res.cost_breakdown.fuel_cost +
                res.cost_breakdown.fixed_om_cost + res.cost_breakdown.maintenance_cost +
                res.cost_breakdown.startup_cost + res.cost_breakdown.co2_emission_cost +
                res.cost_breakdown.load_shedding_cost + res.cost_breakdown.fre_penetration_cost +
                res.cost_breakdown.reserve_static_cost + res.cost_breakdown.reserve_dynamic_cost +
                res.cost_breakdown.inertia_cost rtol = 1e-6
        end

        @testset "converter min_power_mva: on/off in unit commitment, ignored in ED" begin
            # 15 MW of load at bus 2 behind a 10 MW line; the 40 MW converter
            # has a 30 MW minimum. Economic dispatch sends the missing 5 MW
            # through it; with unit commitment it either carries ≥ 30 MW
            # (more than bus 2 can take) or nothing, so dear diesel at bus 2
            # covers the 5 MW. min_power_mva was never read.
            buses = [BusData(1, 1, 220.0, 50.0, "AC", "slack", "mixed", 1.0),
                     BusData(2, 2, 220.0, 50.0, "AC", "PQ", "mixed", 1.0)]
            line = TransmissionLineData("l1", 1, 2, 10.0, 0.1, 0.0, 0.0, 100.0, 220.0,
                                        1, 50.0, "AC")
            H = 4
            dem2 = [15.0, 15.0, 50.0, 15.0]
            function conv_dispatch(mode; freq = false)
                acdc = ACDCConverterData("c1", "VSC", 1, 2, 220.0, 320.0, 40.0, 30.0,
                    1.0, 1.0, 0.0, -50.0, 50.0, 1.0, 0.05, 0.01, 1.0e-3, 0.0, 1.0e-6, 50.0,
                    30, 0, 0.0)
                fc = FrequencyConverterData("f1", 1, 2, 50.0, 60.0, 40.0, 30.0, 1.0, 1.0,
                    0.0, -50.0, 50.0, 0.05, 0.01, 1.0e-3, 0.0, 1.0e-6, 50.0, 30, 0, 0.0)
                net = NetworkConfig(2, 2, buses, [1, 2], [0 10.0; 10.0 0], zeros(2, 2),
                    100.0, 0.4, 220.0, 0.6, 1, [0.0, 0.0], [0.0, 0.0], [line],
                    TransformerData[], freq ? ACDCConverterData[] : [acdc],
                    freq ? [fc] : FrequencyConverterData[], 0.1)
                gas = mkgen("Gas", "Non-renewable", "Gas", [100.0, 0.0], [1.0e-5, 0.0],
                            ones(H, 2); nb = 2, H = H)
                diesel = mkgen("Diesel", "Non-renewable", "Diesel", [0.0, 100.0],
                               [0.0, 1.0e-3], ones(H, 2); nb = 2, H = H)
                input = PowerSystemInput(
                    name = "convmin", year = 2025, network = net, generators = [gas, diesel],
                    batteries = BatteryConfig[], demand = hcat(zeros(H), dem2),
                    temporal = TemporalConfig(H, 1, H, 0, H, H, 1, 1, 1),
                    loss_model = "none", reserve_static_default_ratio = 0.0,
                    mode = mode, solver_name = "highs", verbose = false)
                model, vars = create_power_system(input)
                optimize!(model)
                @test string(termination_status(model)) == "OPTIMAL"
                flow = freq ? value.(vars.freq_flow_a_to_b[1, :]) : value.(vars.acdc_rectify[1, :])
                return model, vars, input, flow
            end
            for freq in (false, true)
                _, _, _, ed = conv_dispatch("economic_dispatch"; freq = freq)
                @test ed ≈ [5.0, 5.0, 40.0, 5.0] atol = 1e-6
                model, vars, input, uc = conv_dispatch("unit_commitment"; freq = freq)
                @test uc ≈ [0.0, 0.0, 40.0, 0.0] atol = 1e-6
                @test length(model.ext[:converter_commitment]) == 2 * H
                # The UC dual recovery fixes the converter binaries too (the
                # LP re-solve had binaries left and returned no prices)
                @test recover_uc_duals_via_copy(model, vars, input) !== nothing
                # ... and leaves the solved model as it was. The in-place
                # variant (which read values after changing the model) is gone.
                @test ESFEX.JuMP.has_values(model)
                @test !isdefined(ESFEX, :recover_uc_duals!)
            end
        end

        @testset "NPV-based retirement of existing units" begin
            # One bus, 50 MW flat, two years of one 24 h representative day
            # (hours_per_year 24: the day is the year). Gas (200 MW, $30/MWh)
            # serves the load; a $200/MWh peaker (50 MW) never runs but pays
            # $1000/MW·yr of fixed O&M; a battery (20 MW / 40 MWh).
            # calculate_unit_npv used to ignore the result (fixed capacity
            # factor, and it read a field generators do not have), and
            # force_unit_retirements! did nothing.
            H = 24
            wf = ESFEX.with_fields
            gas = wf(mkgen("Gas", "Non-renewable", "Gas", [200.0], [30.0], ones(H, 1);
                           nb = 1, H = H); fixed_cost = [10.0], maintenance_cost = [2.0])
            peaker = wf(mkgen("Peaker", "Non-renewable", "Diesel", [50.0], [200.0],
                              ones(H, 1); nb = 1, H = H);
                        fixed_cost = [1000.0], decommissioning_cost = [100.0])
            bat = wf(BatteryConfig("Li1", [40.0], [20.0], [20.0], [0.95], [0.95],
                                   [0.0], [1.0], [0.5], [0.0], [0.0], [0.0],
                                   [10.0], [0.0], [0.0], 0.0, 100.0, [2.0],
                                   [0.0], false, "AC", [0.0], [1.0], [0.0]);
                     invest_cost_power = [1.0e5], fixed_cost = [1000.0])
            mkinput(; kw...) = MasterProblemInput(; years = [2025, 2026],
                network = single_bus(), generators = [gas, peaker], batteries = [bat],
                base_demand = fill(50.0, 2H, 1), target_re_penetration = 0.0,
                initial_re_penetration = 0.0, representative_days_per_year = 1,
                min_day_separation = 1, hours_per_year = [24, 24],
                verbose = false, kw...)
            df(op, y) = 1.0 / (1.0 + op.discount_rate)^(y - 1)
            unit_total(op) = sum(df(op, k[4]) * v for (k, v) in op.operating_cost) +
                             sum(df(op, k[4]) * v for (k, v) in op.asset_cost)
            function solve(i)
                local m, v
                m, v, _ = create_master_problem(i; use_representative_days = true)
                ESFEX.set_silent(m)
                optimize!(m)
                @test string(termination_status(m)) == "OPTIMAL"
                return m, v, extract_master_solution(m, v, i; unit_operation = true)
            end

            inp = mkinput()
            model, mv, res = solve(inp)
            op = only(res.unit_operation)
            @test op.probability == 1.0
            # Every cost of this system is an existing unit's: the units'
            # operating and asset costs make up the master's objective
            @test unit_total(op) ≈ objective_value(model) rtol = 1e-9
            # Gas produces the load; the peaker nothing
            for y in 1:2
                @test op.energy[(:gen, 1, 1, y)] ≈ 50.0 * H rtol = 1e-6
                @test op.energy[(:gen, 2, 1, y)] ≈ 0.0 atol = 1e-6
                @test op.operating_cost[(:gen, 1, 1, y)] ≈ 50.0 * H * (30.0 + 2.0) rtol = 1e-6
                @test op.asset_cost[(:gen, 2, 1, y)] ≈ 50.0 * 1000.0 rtol = 1e-9
                @test op.asset_cost[(:bat, 1, 1, y)] ≈ 20.0 * 1000.0 rtol = 1e-9
            end
            npvs = Dict((u.unit_type, u.unit_idx) => u for u in unit_npvs(res, inp))
            @test length(npvs) == 3
            r = inp.discount_rate
            # Revenue: the dispatched MWh × base_lcoe
            gas_npv = sum((op.energy[(:gen, 1, 1, y)] * inp.base_lcoe -
                           op.operating_cost[(:gen, 1, 1, y)] - op.asset_cost[(:gen, 1, 1, y)]) /
                          (1 + r)^(y - 1) for y in 1:2)
            @test npvs[("generator", 1)].npv ≈ gas_npv rtol = 1e-9
            @test npvs[("generator", 1)].npv > 0
            @test npvs[("generator", 2)].npv ≈ -50.0 * 1000.0 * (1 + 1 / (1 + r)) rtol = 1e-9
            @test npvs[("generator", 2)].recommend_retirement
            @test npvs[("generator", 2)].remaining_lifetime == 2.0
            # Battery revenue: npv_annual_return_rate × invest_cost_power × MW
            bat_npv = sum((inp.npv_annual_return_rate * 1.0e5 * 20.0 -
                           op.operating_cost[(:bat, 1, 1, y)] - op.asset_cost[(:bat, 1, 1, y)]) /
                          (1 + r)^(y - 1) for y in 1:2)
            @test npvs[("battery", 1)].npv ≈ bat_npv rtol = 1e-9
            @test !npvs[("battery", 1)].recommend_retirement
            @test [u.unit_idx for u in get_units_with_negative_npv(res, inp)] == [2]
            # A threshold above the gas NPV flags it too
            @test length(get_units_with_negative_npv(res, inp;
                npv_threshold = npvs[("generator", 1)].npv + 1.0e6)) == 3
            # Without the units' operation the NPV cannot be computed
            @test_throws ErrorException calculate_unit_npv(
                extract_master_solution(model, mv, inp), inp, "generator", 1, 1)

            # Retiring the peaker: no capacity, no fixed O&M, its
            # decommissioning ($100/MW) paid once, in the first year
            rinp = retire_units(inp, [npvs[("generator", 2)]])
            @test rinp.generators[2].rated_power == [0.0]
            @test only(rinp.npv_retired_units).decommissioned_mw ≈ 50.0
            rmodel, rmv, rres = solve(rinp)
            @test all(rres.cumulative_gen_capacity[y][2][1] == 0.0 for y in 1:2)
            @test objective_value(rmodel) ≈ objective_value(model) -
                  50.0 * 1000.0 * (1 + 1 / (1 + r)) + 50.0 * 100.0 rtol = 1e-9
            @test value(ESFEX.build_annual_asset_cost(rmv, rinp, 1)) -
                  value(ESFEX.build_annual_asset_cost(rmv, rinp, 2)) ≈ 50.0 * 100.0 rtol = 1e-6
            # A myopic later year keeps it retired without paying again
            ninp = retire_units(inp, [npvs[("generator", 2)]]; decommission = false)
            nmodel, _, _ = solve(ninp)
            @test objective_value(nmodel) ≈ objective_value(rmodel) - 50.0 * 100.0 rtol = 1e-9

            # The iteration retires the peaker, re-solves and stops
            it = solve_with_npv_iteration(inp; max_iterations = 5)
            @test it.converged
            @test it.iterations == 2
            @test [(u.unit_type, u.unit_idx) for u in it.forced_retirements] == [("generator", 2)]
            @test it.final_result.objective ≈ objective_value(rmodel) rtol = 1e-9
            @test it.npv_history[1]["generator_2_1"] < 0
            @test !haskey(it.npv_history[2], "generator_2_1")
            # max_iterations = 0: flags, but does not retire
            it0 = solve_with_npv_iteration(inp; max_iterations = 0)
            @test !it0.converged && isempty(it0.forced_retirements)

            # Benders: same units' operation, same retirement
            br = run_benders_decomposition(inp; max_iterations = 60, tolerance = 1e-7,
                                           verbose_benders = false, record_unit_operation = true)
            bop = only(br.solution.unit_operation)
            @test unit_total(bop) ≈ objective_value(model) rtol = 1e-6
            for u in unit_npvs(br.solution, inp)
                @test u.npv ≈ npvs[(u.unit_type, u.unit_idx)].npv rtol = 1e-5
            end
            bit = solve_with_npv_iteration(inp; solver = :benders, max_iterations = 60,
                                           tolerance = 1e-7, verbose_benders = false)
            @test bit.converged
            @test [(u.unit_type, u.unit_idx) for u in bit.forced_retirements] == [("generator", 2)]
            @test bit.final_result.objective ≈ objective_value(rmodel) rtol = 1e-6
            # Benders without recording keeps the result as it was
            @test isempty(run_benders_decomposition(inp; max_iterations = 60,
                tolerance = 1e-7, verbose_benders = false).solution.unit_operation)

            # Stochastic: one UnitOperation per scenario (its probability and
            # discount rate); they make up the expected objective
            sc = [Scenario("low", 0.3, ScenarioMultipliers(fuel_cost = 0.5, gen_fixed_cost = 2.0)),
                  Scenario("high", 0.7, ScenarioMultipliers(fuel_cost = 2.0, discount_rate = 2.0))]
            smodel, smv, _, _ = create_stochastic_master_problem(
                StochasticMasterInput(inp, sc, true))
            ESFEX.set_silent(smodel)
            optimize!(smodel)
            sres = extract_master_solution(smodel, smv, inp; unit_operation = true)
            sops = sres.unit_operation
            @test [o.probability for o in sops] == [0.3, 0.7]
            @test sops[2].discount_rate ≈ 2 * inp.discount_rate
            @test sum(o.probability * unit_total(o) for o in sops) ≈ objective_value(smodel) rtol = 1e-9
            @test sops[1].operating_cost[(:gen, 1, 1, 1)] ≈ 50.0 * H * (15.0 + 2.0) rtol = 1e-6
            @test sops[1].asset_cost[(:gen, 2, 1, 1)] ≈ 2 * 50.0 * 1000.0 rtol = 1e-9
            snpv = only(u for u in unit_npvs(sres, inp) if u.unit_idx == 1 && u.unit_type == "generator")
            per_sc = [sum((o.energy[(:gen, 1, 1, y)] * inp.base_lcoe -
                           o.operating_cost[(:gen, 1, 1, y)] - o.asset_cost[(:gen, 1, 1, y)]) /
                          (1 + o.discount_rate)^(y - 1) for y in 1:2) for o in sops]
            @test snpv.npv ≈ 0.3 * per_sc[1] + 0.7 * per_sc[2] rtol = 1e-9

            # LP start-ups (the dispatch commits units) are the unit's too: no
            # load in the first 6 h, and a 50 % minimum power, so gas starts
            # each morning (reservable: it holds the reserve the battery held)
            ucgas = wf(gas; min_power = [0.5], start_up_cost = [1000.0], reservable = true)
            dem = repeat(vcat(zeros(6), fill(50.0, H - 6)), 2)
            uinp = MasterProblemInput(; years = [2025, 2026], network = single_bus(),
                generators = [ucgas], batteries = BatteryConfig[],
                base_demand = reshape(dem, 2H, 1), target_re_penetration = 0.0,
                initial_re_penetration = 0.0, representative_days_per_year = 1,
                min_day_separation = 1, hours_per_year = [24, 24],
                verbose = false, unit_commitment = true)
            umodel, _, ures = solve(uinp)
            uop = only(ures.unit_operation)
            @test unit_total(uop) ≈ objective_value(umodel) rtol = 1e-9
            fuel_only = uop.energy[(:gen, 1, 1, 1)] * (30.0 + 2.0)
            @test uop.operating_cost[(:gen, 1, 1, 1)] - fuel_only > 1.0

            # A re-solve that breaks the curtailment limit undoes its round.
            # Solar (12 h a day) and a store that takes its surplus serve the
            # load; the store's fixed O&M ($1M/MW·yr) and the idle gas make
            # both NPVs negative, but without the store the surplus breaks
            # the master's 5 % curtailment limit. That limit was a hard
            # constraint (the re-solve was infeasible, and the iteration
            # used to stop there with nothing returned to keep); it is
            # priced now (round 39), and a re-solve that curtails more above
            # it than the plan before is undone like an infeasible one.
            day_sun = reshape(vcat(ones(12), zeros(12)), H, 1)
            solar = mkgen("Solar", "Renewable", "Sun", [100.0], [0.0], day_sun; nb = 1, H = H)
            store = wf(BatteryConfig("Store", [700.0], [60.0], [60.0], [1.0], [1.0],
                                     [0.0], [1.0], [0.0], [0.0], [0.0], [0.0],
                                     [10.0], [0.0], [0.0], 0.0, 100.0, [0.0],
                                     [0.0], false, "AC", [0.0], [0.0], [0.0]);
                       invest_cost_power = [1.0e5], fixed_cost = [1.0e6])
            cinp = MasterProblemInput(; years = [2025], network = single_bus(),
                generators = [solar, gas], batteries = [store],
                base_demand = fill(50.0, H, 1), target_re_penetration = 0.0,
                initial_re_penetration = 0.0, representative_days_per_year = 1,
                min_day_separation = 1, hours_per_year = [24],
                verbose = false)
            cmodel, _, cres = solve(cinp)
            flagged = get_units_with_negative_npv(cres, cinp)
            @test sort([(u.unit_type, u.unit_idx) for u in flagged]) ==
                  [("battery", 1), ("generator", 2)]
            fm, _, _ = create_master_problem(retire_units(cinp, flagged))
            ESFEX.set_silent(fm)
            optimize!(fm)
            @test string(termination_status(fm)) == "OPTIMAL"
            @test ESFEX.curtailment_excess_mwh(fm) > 100.0
            @test ESFEX.curtailment_excess_mwh(cmodel) == 0.0
            # The iteration solves with optimize_master! (its retry, and its
            # warning on the re-solve's curtailment above the limit; it used
            # plain optimize!)
            cit = @test_logs (:warn, r"Master problem: system .* curtails [0-9.]+ GWh/yr above its annual curtailment limit") (:warn, r"curtails [0-9.]+ GWh/yr above the annual curtailment limit \(the plan before: 0\.0\); keeping these units") match_mode = :any solve_with_npv_iteration(cinp)
            @test !cit.converged && cit.iterations == 2
            @test isempty(cit.forced_retirements)
            @test cit.final_result.objective ≈ objective_value(cmodel) rtol = 1e-9

            # A re-solve that costs more than the plan before undoes its
            # round (any optimal re-solve used to be kept). At a base_lcoe of
            # $10/MWh gas ($32/MWh) has a negative NPV, but without it the
            # $200/MWh peaker serves the load.
            idle = wf(peaker; rated_power = [200.0], fixed_cost = [0.0])
            linp = mkinput(; generators = [gas, idle], batteries = BatteryConfig[],
                           base_lcoe = 10.0)
            lmodel, _, lres = solve(linp)
            @test [(u.unit_type, u.unit_idx) for u in get_units_with_negative_npv(lres, linp)] ==
                  [("generator", 1)]
            @test npv_round_reference_cost(lres, linp, get_units_with_negative_npv(lres, linp)) ==
                  objective_value(lmodel)
            lm, _, _ = solve(retire_units(linp, get_units_with_negative_npv(lres, linp)))
            # The peaker's $200/MWh for gas's $32/MWh, less gas's fixed O&M
            @test objective_value(lm) - objective_value(lmodel) ≈
                  (24 * 50.0 * (200.0 - 32.0) - 200.0 * 10.0) * (1 + 1 / (1 + r)) rtol = 1e-6
            lit = @test_logs (:warn, r"retiring generator 1 at bus 1 .* raises the plan's total cost to \$[0-9.e-]+ \(the plan before: \$[0-9.e-]+\); keeping these units") match_mode = :any solve_with_npv_iteration(linp)
            @test !lit.converged && lit.iterations == 2
            @test isempty(lit.forced_retirements)
            @test lit.final_result.objective ≈ objective_value(lmodel) rtol = 1e-9
            # Within the solver's noise (relative 1e-6) it is not a rise
            @test !ESFEX.cost_grew(1.0, 1.0 + 1e-7) && ESFEX.cost_grew(1.0, 1.0 + 1e-5)
            @test !ESFEX.cost_grew(-1.0, -1.0 + 1e-7) && ESFEX.cost_grew(-1.0, -1.0 + 1e-5)
            # (retiring the $1000/MW·yr peaker above lowers it: kept, `it`)
            @test it.final_result.objective < objective_value(model)

            # The comparison counts what the objective leaves out. An idle
            # peaker with $1000/MW·yr of fixed O&M and a $1500/MW
            # decommissioning cost: in a one-year master retiring it costs
            # $500/MW more than keeping it (undone), but a myopic year's
            # master whose NPV covers two more years (extra_years) counts
            # the fixed O&M it saves in them: kept.
            dpk = wf(peaker; decommissioning_cost = [1500.0])
            yinp = mkinput(; years = [2025], base_demand = fill(50.0, H, 1),
                           hours_per_year = [24], generators = [gas, dpk],
                           batteries = BatteryConfig[])
            ymodel, _, yres = solve(yinp)
            ypk = only(get_units_with_negative_npv(yres, yinp))
            ym, _, _ = solve(retire_units(yinp, [ypk]))
            @test objective_value(ym) ≈ objective_value(ymodel) + 50.0 * (1500.0 - 1000.0) rtol = 1e-9
            yit = @test_logs (:warn, r"raises the plan's total cost") match_mode = :any solve_with_npv_iteration(yinp)
            @test isempty(yit.forced_retirements)
            later = 50.0 * 1000.0 * (1 / (1 + r) + 1 / (1 + r)^2)
            ypk2 = only(get_units_with_negative_npv(yres, yinp; extra_years = 2))
            @test npv_round_reference_cost(yres, yinp, [ypk2]; extra_years = 2) ≈
                  objective_value(ymodel) + later rtol = 1e-9
            yit2 = solve_with_npv_iteration(yinp; extra_years = 2)
            @test yit2.converged
            @test [(u.unit_type, u.unit_idx) for u in yit2.forced_retirements] == [("generator", 2)]
            @test yit2.final_result.objective ≈ objective_value(ym) rtol = 1e-9

            # Myopic: a one-year master's NPV can cover the unit's later
            # years in the horizon (extra_years), its operation held. With
            # nothing changing from year to year it is the two-year master's
            # NPV (it covered the master's own year only).
            one = mkinput(; years = [2025], base_demand = fill(50.0, H, 1), hours_per_year = [24])
            _, _, ores = solve(one)
            for u in unit_npvs(ores, one; extra_years = 1)
                @test u.npv ≈ npvs[(u.unit_type, u.unit_idx)].npv rtol = 1e-9
                @test u.remaining_lifetime == 2.0
            end
            @test only(u for u in unit_npvs(ores, one) if u.unit_idx == 2 &&
                       u.unit_type == "generator").npv ≈ -50.0 * 1000.0 rtol = 1e-9
            # The peaker reaches its life_time (31, age 29 now) in year 3 of
            # 4: two years in service, then decommissioned (on 50 MW)
            old = mkinput(; years = [2025], base_demand = fill(50.0, H, 1), hours_per_year = [24],
                          generators = [gas, wf(peaker; initial_age = [29.0], life_time = [31.0])])
            _, _, olres = solve(old)
            pk = only(u for u in unit_npvs(olres, old; extra_years = 3) if u.unit_idx == 2 &&
                      u.unit_type == "generator")
            @test pk.remaining_lifetime == 2.0
            @test pk.npv ≈ -50.0 * 1000.0 * (1 + 1 / (1 + r)) - 50.0 * 100.0 / (1 + r)^2 rtol = 1e-9
            # Degradation and fuel price growth (a scenario's fuel_price_growth)
            dgas = wf(gas; degradation_rate = [0.01])
            gsc = [Scenario("g", 1.0, ScenarioMultipliers(fuel_price_growth = 1.1))]
            ginp = mkinput(; years = [2025], base_demand = fill(50.0, H, 1), hours_per_year = [24],
                           generators = [dgas])
            gm, gv, _, _ = create_stochastic_master_problem(StochasticMasterInput(ginp, gsc, true))
            ESFEX.set_silent(gm)
            optimize!(gm)
            gres = extract_master_solution(gm, gv, ginp; unit_operation = true)
            gop = only(gres.unit_operation)
            k1 = (:gen, 1, 1, 1)
            @test gop.fuel_growth[k1] ≈ 1.1
            @test gop.fuel_cost[k1] ≈ gop.energy[k1] * 30.0 rtol = 1e-9
            E, C, F = gop.energy[k1], gop.operating_cost[k1], gop.fuel_cost[k1]
            expected = E * ginp.base_lcoe - C - gop.asset_cost[k1]
            for k in 1:2
                d = 0.99^k
                expected += (E * d * ginp.base_lcoe - ((C - F) * d + F * d * 1.1^k) -
                             10.0 * 200.0 * 0.99^k) / (1 + r)^k
            end
            @test only(u for u in unit_npvs(gres, ginp; extra_years = 2)
                       if u.unit_type == "generator").npv ≈ expected rtol = 1e-9

            # Primary energy on: a fuel-coupled unit pays the fuel it burns at
            # the fuel's price (30 $ per unit, 5 MWh per unit), not fuel_cost
            finp = fuel_invest_input()
            fm, fv, _ = create_master_problem(finp; use_representative_days = true)
            ESFEX.set_silent(fm)
            optimize!(fm)
            fop = only(extract_master_solution(fm, fv, finp; unit_operation = true).unit_operation)
            for y in 1:2
                @test fop.operating_cost[(:gen, 1, 1, y)] ≈
                      fop.energy[(:gen, 1, 1, y)] * 30.0 / 5.0 rtol = 1e-9
            end
        end

        @testset "solve_dcopf benchmark" begin
            # Cheap gen at bus 1 supplies a bus-2 load across one line.
            r = solve_dcopf(num_buses = 2, demand = [0.0, 100.0],
                            gen_bus = [1, 2], gen_cost = [10.0, 50.0],
                            gen_max = [200.0, 200.0], line_from = [1],
                            line_to = [2], line_x = [0.1], line_cap = [150.0],
                            slack_bus = 1, s_base = 100.0)
            @test r["status"] == "OPTIMAL"
            @test r["total_cost"] ≈ 1000.0           # 100 MW * $10
            @test r["line_flows_mw"][1] ≈ 100.0      # all load flows over the line
            @test r["gen_dispatch_list"][1] ≈ 100.0  # cheap unit covers it
            @test r["gen_dispatch_list"][2] ≈ 0.0 atol = 1e-6
        end

        @testset "solve_acopf benchmark" begin
            r = solve_acopf(num_buses = 2, demand_p = [0.0, 80.0],
                            demand_q = [0.0, 20.0], shunt_g = [0.0, 0.0],
                            shunt_b = [0.0, 0.0], gen_bus = [1],
                            gen_cost = [20.0], gen_pmax = [200.0],
                            gen_pmin = [0.0], gen_qmax = [100.0],
                            gen_qmin = [-100.0], line_from = [1], line_to = [2],
                            line_r = [0.01], line_x = [0.1], line_b = [0.0],
                            line_cap = [200.0], slack_bus = 1, base_mva = 100.0)
            @test r["status"] in ("LOCALLY_SOLVED", "OPTIMAL")
            @test r["total_cost"] > 0
            @test length(r["vm_pu"]) == 2
            @test all(0.85 .≤ r["vm_pu"] .≤ 1.15)    # within voltage bounds
            @test r["gen_dispatch_list"][1] > 0       # slack gen supplies load
        end
    end

end
