#=
The day subproblems of a Benders run in worker processes.

`run_benders_decomposition(input; processes = n)` deals the days out among
`n` worker processes of this machine (Julia's `Distributed`), which build
their day subproblems once and solve them at every plan at the same time;
the master stays in the calling process. A worker loads ESFEX and the
solver packages the way the calling process did, builds the master from the
same input (so that a master variable has the same index everywhere,
`benders_setup`) and answers each plan with plain values
(`evaluate_benders_day!`). GenX and MacroEnergy run their Benders
subproblems the same way.
=#

# What a worker process holds: `evaluate(values, iter)` of its days
# (`benders_days_here`)
const BENDERS_WORKER = Ref{Any}(nothing)

"""
    BendersWorkerLog(min_level)

Logger of a worker process: keeps the records as `(level, message, group)`
for the calling process to log (`log_benders_worker_records`). As the
`CallbackLogger`, it keeps a record below INFO only from ESFEX itself.
"""
struct BendersWorkerLog <: AbstractLogger
    min_level::LogLevel
    records::Vector{Tuple{Int32, String, Symbol}}
end

BendersWorkerLog(min_level::Integer) =
    BendersWorkerLog(LogLevel(min_level), Tuple{Int32, String, Symbol}[])

min_enabled_level(lg::BendersWorkerLog) = lg.min_level
shouldlog(::BendersWorkerLog, level, _module, group, id) =
    level >= Base.CoreLogging.Info || _from_esfex(_module)
catch_exceptions(::BendersWorkerLog) = true

function handle_message(lg::BendersWorkerLog, level, message, _module, group, id,
                        file, line; kwargs...)
    push!(lg.records, (level.level, format_log_message(message, kwargs),
                       group isa Symbol ? group : Symbol(string(group))))
    return nothing
end

"""
    log_benders_worker_records(records)

Log in this process what a worker process logged (`BendersWorkerLog`), with
each record's level and group.
"""
function log_benders_worker_records(records)
    for (level, text, group) in records
        Base.CoreLogging.@logmsg LogLevel(level) text _group = group
    end
    return nothing
end

"""
    benders_worker_setup!(path, units; record_operation, debug_lp_dir, min_level)
        -> (link, records)

In a worker process: read the input the calling process wrote to `path`,
build the Benders master (`benders_setup`) and the day subproblems `units`
(`benders_days_here`) and keep them. Returns the indices of the master
variables its days read and what building them logged (the master's own
records are the calling process's and are dropped here).
"""
function benders_worker_setup!(path::String, units::Vector{Tuple{Int, Int}};
                               record_operation::Bool, debug_lp_dir::String,
                               min_level::Integer)
    input = deserialize(path)::MasterProblemInput
    setup = Base.CoreLogging.with_logger(() -> benders_setup(input),
                                         Base.CoreLogging.NullLogger())
    log = BendersWorkerLog(min_level)
    evaluate, link, _ = Base.CoreLogging.with_logger(log) do
        benders_days_here(input, setup; units, record_operation, debug_lp_dir)
    end
    BENDERS_WORKER[] = (evaluate, min_level)
    return link, log.records
end

"""
    benders_worker_evaluate(values, iter) -> (outcomes, records)

In a worker process: solve its day subproblems at the master values `values`
(`benders_days_here`'s `evaluate`) and return their outcomes by `(year,
day)` with what the solves logged.
"""
function benders_worker_evaluate(values::Vector{Float64}, iter::Int)
    held = BENDERS_WORKER[]
    held === nothing && error("Benders: this process holds no day subproblems")
    evaluate, min_level = held
    log = BendersWorkerLog(min_level)
    out = Base.CoreLogging.with_logger(() -> evaluate(values, iter), log)
    return out, log.records
end

# How a worker process loads ESFEX: as the calling process did, the package
# or the source file included into Main (the Python bridge)
function benders_worker_load_expr()
    Base.PkgId(@__MODULE__).uuid === nothing ||
        return :(import $(nameof(@__MODULE__)))
    src = joinpath(@__DIR__, "ESFEX.jl")
    return :(include($src); using .ESFEX)
end

# What a worker process answered, or an error that says which process failed
function benders_worker_fetch(future, pid::Int, doing::String)
    try
        return fetch(future)
    catch err
        err isa ProcessExitedException && error(
            "Benders: worker process $(pid) ended while $(doing). Each worker " *
            "process holds its share of the day subproblems in memory.")
        rethrow()
    end
end

"""
    benders_days_in_processes(input, setup, n; record_operation, debug_lp_dir)
        -> (evaluate, link, close)

The day subproblems of `setup` in `n` worker processes of this machine,
dealt out in turn, as `benders_days_here` gives them for this process:
`evaluate(values, iter)` has every process solve its days at the master
values `values` at the same time and returns `Dict((year, day) =>
evaluate_benders_day!'s)`, `link` are the indices of the master variables
the days read, and `close()` ends the processes.

Each process is started with one Julia thread and the calling process's
package environment (`addprocs`), loads ESFEX the way this process did and
the optional solver packages loaded here, reads `input` from a temporary
file and builds the master and its days. What it logs is logged here; an
error in one of them, or its end, is raised here after the processes are
closed.
"""
function benders_days_in_processes(input::MasterProblemInput, setup, n::Int;
                                   record_operation::Bool, debug_lp_dir::String)
    units = setup.units
    n = min(n, length(units))
    t0 = time()
    path = tempname()
    pids = Int[]
    close() = isempty(pids) || try
        rmprocs(intersect(pids, Distributed.workers()))
    catch err
        @warn "Benders: the worker processes did not close" exception = err
    end
    link = Int[]
    try
        serialize(path, input)
        append!(pids, addprocs(n; exeflags = ["--threads=1"], topology = :master_worker))
        remotecall_eval(Main, pids, benders_worker_load_expr())
        # The solver packages loaded in Main here (`_load_solver_module`
        # looks for them there)
        for (pkg, _) in values(_SOLVER_PKG_MAP)
            isdefined(Main, pkg) && remotecall_eval(Main, pids, :(import $pkg))
        end
        min_level = Base.CoreLogging.min_enabled_level(
            Base.CoreLogging.current_logger()).level
        futures = [remotecall(benders_worker_setup!, pid, path, units[k:n:end];
                              record_operation, debug_lp_dir, min_level)
                   for (k, pid) in enumerate(pids)]
        for (pid, future) in zip(pids, futures)
            worker_link, records = benders_worker_fetch(future, pid,
                                                        "building its day subproblems")
            append!(link, worker_link)
            log_benders_worker_records(records)
        end
        unique!(link)
    catch
        close()
        rethrow()
    finally
        rm(path; force = true)
    end
    @info "Benders: $(length(units)) day subproblem(s) in $(n) processes, ready in " *
          "$(round(time() - t0, digits = 1)) s"

    function evaluate(values::Vector{Float64}, iter::Int)
        futures = [remotecall(benders_worker_evaluate, pid, values, iter) for pid in pids]
        out = Dict{Tuple{Int, Int}, Any}()
        for (pid, future) in zip(pids, futures)
            outcomes, records = benders_worker_fetch(future, pid, "solving its days")
            merge!(out, outcomes)
            log_benders_worker_records(records)
        end
        return out
    end
    return evaluate, link, close
end
