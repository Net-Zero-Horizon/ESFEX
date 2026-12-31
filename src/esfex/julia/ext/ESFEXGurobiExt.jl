"""
The part of ESFEX's compiled code that belongs to Gurobi.

The methods that build a model in Gurobi and read its solution are compiled
for Gurobi's own types. Gurobi is not a dependency of ESFEX, so they are not
in ESFEX's cache: this extension, which Julia loads when both packages are,
solves the example of `precompile_workload.jl` with Gurobi while it compiles,
and its cache keeps the code. PythonCall must be loaded too: Julia discards
part of the code compiled without it when a run from Python loads it.

It adds no function. Without a Gurobi licence the example is not solved, and
a run compiles this code as it goes. ESFEX's preference
`precompile_workload = false` leaves the example out here too.
"""
module ESFEXGurobiExt

using ESFEX
using Gurobi: Gurobi
using PrecompileTools: PrecompileTools, @compile_workload
using PythonCall: PythonCall

PrecompileTools.workload_enabled(ESFEX) && @compile_workload begin
    try
        # Loaded here, not by the function that uses it
        ESFEX._SOLVER_MODULES["gurobi"] = Gurobi
        # Gurobi writes its licence and the parameters it is given to stdout
        redirect_stdout(devnull) do
            Base.CoreLogging.with_logger(Base.CoreLogging.NullLogger()) do
                ESFEX.run_precompile_workload(; solver = "gurobi")
            end
        end
    catch err
        @debug "ESFEX: the precompile workload with Gurobi failed" exception = (err, catch_backtrace())
    finally
        delete!(ESFEX._SOLVER_MODULES, "gurobi")
    end
end

end
