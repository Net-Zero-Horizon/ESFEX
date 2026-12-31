"""
The part of ESFEX's compiled code that needs Python.

`precompile_workload.jl` plans and dispatches an example while ESFEX
compiles, with calls made from Julia. That is not all a run from Python
needs:

- Julia discards part of that code when PythonCall is loaded before ESFEX, as
  Python does: the methods PythonCall brings replace some it was compiled with.
- PythonCall converts the arguments and the results of every call.

Both would be compiled again in every run. This extension, which Julia loads
when both packages are, runs that example again, and a small case from Python
(`esfex.bridge.precompile_case`), while it compiles: its cache keeps the code.

It adds no function. ESFEX's preference `precompile_workload = false` leaves
the examples out here too.
"""
module ESFEXPythonCallExt

# The names a run finds in Julia's Main, which this module stands in for
using ESFEX
using JuMP
using PrecompileTools: PrecompileTools, @compile_workload
using PythonCall: PythonCall, pyimport

# The Python package that holds this Julia package: .../esfex/julia
const PYTHON_PACKAGE = dirname(pkgdir(ESFEX))

include_dependency(joinpath(PYTHON_PACKAGE, "bridge", "precompile_case.py"))

PrecompileTools.workload_enabled(ESFEX) && @compile_workload begin
    try
        pyimport("sys").path.insert(0, dirname(PYTHON_PACKAGE))
        # The messages take the way of a run's too: Python drops them
        log = pyimport("esfex.bridge.julia_setup")._forward_julia_log
        pyimport("logging").disable(50)
        Base.CoreLogging.with_logger(ESFEX.CallbackLogger(log)) do
            ESFEX.run_precompile_workload()
            pyimport("esfex.bridge.precompile_case").run(@__MODULE__)
        end
    catch err
        # ESFEX must load whatever happens here: without the case, a run
        # compiles this code as it goes
        @warn "ESFEX: the precompile workload from Python failed" exception = (err, catch_backtrace())
    finally
        # State the solves left in ESFEX is not kept in the cache
        ESFEX._HIGHS_SCHEDULER_THREADS[] = -1
        empty!(ESFEX.HIGHS_OPTIONS_KNOWN)
    end
end

end
