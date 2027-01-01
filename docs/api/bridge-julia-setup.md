# Julia Setup

Module: `esfex.bridge.julia_setup`

## Architecture

The module uses two global singletons to cache the Julia runtime and the loaded ESFEX module:

```python
_julia_instance = None   # juliacall Main module handle
_esfex_module = None     # ESFEX Julia module reference
```

On first access (via `get_julia()` or any adapter constructor), the module:

1. Imports `juliacall.Main` as the Julia runtime handle.
2. Activates the ESFEX Julia project environment located at `src/esfex/julia/` and stacks the optional-solvers environment on `LOAD_PATH` (see [Optional solvers](#optional-solvers)).
3. Loads the ESFEX package of that project: Julia loads its compiled cache, and compiles it first when there is none or a source file changed (see [Compiled package](#compiled-package)).
4. Caches both references for subsequent calls.

Subsequent calls return the cached instances immediately, with no reinitialization overhead.

---

## Functions

### initialize_julia

```python
def initialize_julia(
    threads: int = 4,
    compile: bool = True,
    verbose: bool = False,
) -> Any
```

Initialize the Julia runtime and load the ESFEX module.

**Parameters:**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `threads` | `int` | `4` | Number of Julia threads. Sets `JULIA_NUM_THREADS` environment variable. |
| `compile` | `bool` | `True` | Accepted for compatibility; currently not used. |
| `verbose` | `bool` | `False` | Enable verbose output during initialization. |

**Returns:** The `juliacall.Main` module with ESFEX loaded.

**Raises:**
- `ImportError` -- if `juliacall` is not installed.
- `RuntimeError` -- if Julia initialization or module loading fails.

**Initialization Steps:**

1. Sets `JULIA_NUM_THREADS` environment variable (uses `setdefault` to avoid overriding user-set values).
2. Imports `juliacall` and resolves the Julia project path: `src/esfex/julia/Project.toml`.
3. Activates the Julia project via `Pkg.activate()` and pushes the optional-solvers environment ([`get_solvers_env_path()`](#get_solvers_env_path)) onto `LOAD_PATH`. The project juliacall started with stays on `LOAD_PATH` too: it holds PythonCall, which ESFEX's extension is compiled against. If the project's `Manifest.toml` records a different Julia minor version (`julia_version`) than the Julia juliacall runs, logs one warning naming both versions: a Manifest resolved by one Julia version may fail to load or install on another.
4. If the project has no `Manifest.toml` (a first install), installs its dependencies before loading, as in step 6.
5. Loads the ESFEX package with `using ESFEX`. When Julia holds no valid compiled cache of it or of its extension for PythonCall (`Base.isprecompiled`), the load compiles it, and a message says so before it starts; the message is a milestone, shown by the `basic` console too. See [Compiled package](#compiled-package).
6. If loading fails because a package is missing or not installed, repairs the dependencies and retries loading. A package is missing when the error says so (Julia's `Package X not found in current path`, `Package X [...] is required but does not seem to be installed`, or any message telling to run `Pkg.instantiate()`) or when Julia does not find one of the project's dependencies on disk: Julia compiles a package in a process of its own, and that process's error is not always in the error of the load. Every step is logged at WARNING:
    - `Manifest.toml` is first copied to `Manifest.toml.bak-<timestamp>`; the copy is removed again if the repair leaves the Manifest unchanged.
    - `Pkg.instantiate()` installs the versions the Manifest records. It runs in a separate `julia` process (`_run_pkg_in_julia`: the Julia juliacall runs, on the same depots), as juliapkg installs PythonCall: juliacall's runtime runs several threads (`JULIA_NUM_THREADS`) without Julia's own signal handling, and an install there ended the Python process with a segmentation fault.
    - If `Pkg.instantiate()` fails, initialization stops with a `RuntimeError`. `Manifest.toml` is never deleted. Only when the environment variable `ESFEX_JULIA_RESOLVE=1` is set does ESFEX run `Pkg.resolve(); Pkg.instantiate()`, which may pick other package versions (the previous Manifest stays in the backup).
7. Any other load error (a syntax error or an error thrown while loading ESFEX's own `.jl` sources) raises a `RuntimeError` that names the file and line, and the Julia environment is left untouched.
8. Forwards Julia's log records to Python logging (`ESFEX.set_log_callback`): `@debug`/`@info`/`@warn`/`@error` reach the `esfex.julia` logger at the same level, so they appear on the console and in the run's log file like every other ESFEX message. Benders progress lines are milestones, shown by the `basic` console too. Debug records come only from ESFEX itself.

HiGHS comes with ESFEX. The package of any other solver is loaded when a model asks for it; see [`load_solver_package()`](#load_solver_package).

**Example:**

```python
from esfex.bridge.julia_setup import initialize_julia

jl = initialize_julia(threads=8, verbose=True)
# Julia runtime is now ready
```

### get_julia

```python
def get_julia() -> Any
```

Get the Julia runtime instance. Initializes Julia on first call, returns cached instance thereafter. Safe to call repeatedly.

**Returns:** The `juliacall.Main` module with ESFEX loaded.

### get_esfex_module

```python
def get_esfex_module() -> Any
```

Get the ESFEX Julia module reference.

**Returns:** The `ESFEX` Julia module (equivalent to `jl.ESFEX`).

**Raises:** `RuntimeError` if Julia is not initialized and initialization fails.

Used by adapter classes to call Julia functions:

```python
ESFEX = get_esfex_module()
model, vars = ESFEX.create_power_system(input)
```

### jl_once

```python
def jl_once(jl: Any, code: str) -> Any
```

What the Julia `code` evaluates to; evaluated the first time only. `jl.seval` parses and evaluates its string on every call (about 0.1 ms), so the bridge asks for the Julia functions and types it needs through `jl_once`, which keeps what each piece of code gave.

For code that gives the same object every time or that needs to run once: a function (`"push!"`), a type (`"Vector{Float64}"`), an anonymous function, `"using JuMP"`. A new container is a call of its type; code that builds one would hand the same container to every caller:

```python
jl = get_julia()
units = jl_once(jl, "Vector{GeneratorConfig}")()   # a new, empty vector
jl_once(jl, "push!")(units, unit)
```

`jl` is the runtime of `get_julia()`; with another one (a test double) nothing is kept from before.

### get_julia_path

```python
def get_julia_path() -> Path
```

Get the path to the Julia source directory.

**Returns:** `Path` pointing to `src/esfex/julia/`.

Contents:
- `Project.toml` -- Julia project dependencies.
- `Manifest.toml` -- Resolved dependency versions (auto-generated).
- `src/ESFEX.jl` -- Main module entry point.
- `src/precompile_workload.jl` -- Example case planned and dispatched while the package is compiled.
- `ext/ESFEXPythonCallExt.jl` -- Compiled code between Python and Julia; runs `esfex/bridge/precompile_case.py` while it is compiled.
- `ext/ESFEXGurobiExt.jl` -- Compiled code for Gurobi's types.
- `src/types.jl` -- Type definitions.
- `src/user_constraints.jl` -- User-defined constraint registry and hooks.
- `src/power_system.jl` -- Operational dispatch model.
- `src/contingency_limits.jl` -- SCOPF line-outage limits, added on demand.
- `src/line_limits.jl` -- Line limits of the master problem, written on demand.
- `src/battery_reserve.jl` -- Stored energy behind the batteries' reserve, written on demand.
- `src/master_problem.jl` -- Capacity expansion model (deterministic, multi-system and stochastic).
- `src/benders.jl` -- Benders decomposition of the master problem.
- `src/benders_processes.jl` -- The day subproblems of Benders in worker processes.
- `src/transmission_dc.jl` -- DC power flow constraints.
- `src/transmission_ac.jl` -- AC power flow verification (Newton-Raphson).
- `src/transmission_acopf.jl` -- ACOPF formulations (SOC, QC, SDP, polar and rectangular NLP).
- `src/mga.jl` -- MGA/SPORES near-optimal alternatives.
- `src/primary_energy.jl` -- Fuel supply chain model.
- `src/electrolyzer.jl` -- Electrolyzer model.
- `src/dcopf_benchmark.jl`, `src/acopf_benchmark.jl` -- Benchmark helpers.

### get_solvers_env_path

```python
def get_solvers_env_path() -> Path
```

Path of the Julia environment that holds optional solvers: `<depot>/environments/esfex_solvers`, where `<depot>` is the first entry of `JULIA_DEPOT_PATH` (default `~/.julia`). It lives outside the package, so it survives ESFEX upgrades.

### create_julia_optimizer

```python
def create_julia_optimizer(
    solver: str = "highs",
    threads: int = 4,
    time_limit: float = 3600.0,
    gap: float = 0.01,
    verbose: bool = False,
) -> Any
```

Create a configured JuMP optimizer in Julia. Delegates to `ESFEX.create_optimizer()` for solver-specific parameter mapping and on-demand loading of solver packages.

**Parameters:**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `solver` | `str` | `"highs"` | Solver name. Options: `"highs"`, `"gurobi"`, `"cplex"`, `"scip"`, `"xpress"`, `"cbc"`, `"glpk"` (LP/MIP); `"clarabel"`, `"scs"` (conic); `"ipopt"` (NLP ACOPF). |
| `threads` | `int` | `4` | Number of solver threads. |
| `time_limit` | `float` | `3600.0` | Maximum solve time in seconds. |
| `gap` | `float` | `0.01` | MIP optimality gap tolerance. |
| `verbose` | `bool` | `False` | Enable solver output. |

**Returns:** A Julia optimizer object suitable for use with `JuMP.Model(optimizer)`.

**Solver Notes:**

| Solver | License | Install |
|--------|---------|---------|
| HiGHS | Open source (MIT) | Bundled |
| GLPK | Open source (GPL) | Bundled |
| Clarabel, SCS | Open source | Bundled (conic ACOPF) |
| Ipopt | Open source (EPL) | Bundled (NLP ACOPF) |
| SCIP | Apache 2.0 | `esfex add-solver scip` |
| CBC | Open source (EPL) | `esfex add-solver cbc` |
| Gurobi | Commercial | `esfex add-solver gurobi` + license |
| CPLEX | Commercial | `esfex add-solver cplex` + license |
| Xpress | Commercial | `esfex add-solver xpress` + license |

### Optional solvers

Optional solvers are installed into the separate environment returned by [`get_solvers_env_path()`](#get_solvers_env_path), not into the shipped `Project.toml`. `initialize_julia` stacks that environment on `LOAD_PATH`, so an installed solver can be loaded on demand.

```python
OPTIONAL_SOLVER_PACKAGES: dict[str, str]  # {"gurobi": "Gurobi", "cplex": "CPLEX", "cbc": "Cbc", "scip": "SCIP", "xpress": "Xpress"}

def add_solver(name: str) -> str
def remove_solver(name: str) -> str
def list_installed_optional_solvers() -> list[str]
```

| Function | Description |
|----------|-------------|
| `add_solver(name)` | Runs `Pkg.add` for the solver's Julia package in the solvers environment, then `import`s it so build or license errors show up at once, both in a separate `julia` process (`_run_pkg_in_julia`). Returns the package name. Raises `ValueError` for a name not in `OPTIONAL_SOLVER_PACKAGES` and `RuntimeError` if the install or import fails. |
| `remove_solver(name)` | Runs `Pkg.rm` for the solver's package in the solvers environment, in a separate `julia` process. Same errors as `add_solver`. |
| `list_installed_optional_solvers()` | Solver keys whose package is listed in the solvers environment's `Project.toml` (read directly, without starting Julia). |

The CLI wraps these as `esfex add-solver <name>`, `esfex remove-solver <name>` and `esfex list-solvers`. `add_solver` and `remove_solver` start juliacall but do not load the ESFEX module: they take from it the `julia` binary and the depots that Pkg runs on, in a separate process, as a first install does.

### include_plugin_overlays

```python
def include_plugin_overlays(paths) -> None
```

`include()`s plugin Julia overlay files into the running session, once per path. Overlays run after `ESFEX` is loaded, so they can call `ESFEX.register_constraint_hook!(...)`. An overlay that fails is logged and skipped. Called by the plugin manager.

### check_julia_available

```python
def check_julia_available() -> bool
```

Check whether `from juliacall import Main` succeeds. This does not load the ESFEX module, but importing `juliacall.Main` does start the Julia runtime.

**Returns:** `True` if the import succeeds, `False` otherwise.

### get_julia_version

```python
def get_julia_version() -> Optional[str]
```

Get the Julia version string (e.g., `"1.10.2"`). Returns `None` if Julia is not available.

### load_solver_package

```python
def load_solver_package(solver_name: str) -> None
```

Load the Julia package of a solver into the session. The adapters and `create_julia_optimizer` call it before the Julia code that builds a model: a package loaded inside that code has methods newer than the code that is running, which Julia does not find. HiGHS needs none, and a package that does not load is left to the Julia side, whose error says how to install it. A run loads only the solvers it uses: each takes up to 1.4 s, and SCS makes Julia discard compiled code of ESFEX.

### precompile_esfex

```python
def precompile_esfex(force: bool = False) -> None
```

Compile the ESFEX Julia package ahead of the first run: the copy of the Julia that juliacall runs, which the runs load, and the copy of a plain `julia` process, which the worker processes of Benders by day load. The runs' copy includes the extension for PythonCall, and the one for Gurobi where Gurobi is installed. A copy that is compiled already is left as it is; `force` compiles both again. Raises a `RuntimeError` when the package does not compile or load, with the failing file and line. See [Compiled package](#compiled-package).

---

## Compiled package

ESFEX's Julia code is a package (`src/esfex/julia/Project.toml` names it), and Julia keeps the code it compiles for a package in its depot: `compiled/v<Julia version>/ESFEX` under the first entry of `JULIA_DEPOT_PATH` (`~/.julia` by default). A run loads that code instead of compiling the sources again.

The package holds an example case, `src/precompile_workload.jl`: three buses in a ring, a gas unit, a solar unit, a reservoir unit, a battery, and candidates of generation, storage and transfer. While the package is compiled the case is planned and dispatched through the calls the adapters make ([PrecompileTools](https://julialang.github.io/PrecompileTools.jl/stable/)): the inputs, the days of the plan, the plan with its solution, diagnostics and operation, the dispatch of a year's schedule and the dispatch of a rolling window. The code those calls run is in the cache. What a run does and the example case does not is compiled when the run reaches it.

Two extensions of the package hold what its own cache cannot. Julia loads each one when ESFEX and the packages it is for are loaded:

- `ESFEXPythonCallExt` (with PythonCall, so in every run from Python). Julia discards part of ESFEX's compiled code when PythonCall is loaded before it, and PythonCall converts the arguments and results of every call. While the extension is compiled it runs the example case again, and a small case from Python (`esfex/bridge/precompile_case.py`) that goes through the same `Orchestrator` as a run: a plan of two years and the first solves of the dispatch.
- `ESFEXGurobiExt` (with Gurobi and PythonCall). It solves the example case with Gurobi while it is compiled. Without a licence it holds nothing, and the runs compile that code.

Julia writes the cache the first time the package is loaded and again when a source file of the package changes, as after an update of ESFEX. To do it ahead of a run:

```bash
esfex precompile          # compile what is not compiled yet
esfex precompile --force  # compile again
```

This calls [`precompile_esfex()`](#precompile_esfex). There are two copies of about 100 MB each: the Julia that juliacall runs inside Python loads one, and a plain `julia` process, as the worker processes of Benders by day are, loads another. Compiling one takes 85 s on the workstation of the measurements below, the extension for PythonCall another 35 s, and the one for Gurobi 11 s.

In a 136-node case with 32 generators, 9 batteries and 2-hour steps, a run from its start to the end of its first dispatch window (a plan of one year, the schedule of a year and one window) takes, with Julia 1.13, 38 s with Gurobi in the dispatch and 59 s with HiGHS; Julia compiles for less than 3 s of them. With Julia 1.12 the extensions do not help: the example case alone compiles for 46 s once PythonCall is loaded. With Julia 1.11 and 1.13 it is not compiled again. Loading ESFEX in a worker process of Benders takes 3 s instead of 13 s.

A developer who edits the Julia sources compiles the package at the next start; see [Julia Development](../contributing/julia-development.md#compiled-package-and-example-case) for how to leave the example case out while editing.

---


## Environment Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `JULIA_NUM_THREADS` | Number of Julia threads | `4` (set by `initialize_julia`) |
| `PYTHON_JULIACALL_THREADS` | Alternative thread setting (juliacall-specific) | Not set |
| `JULIA_PROJECT` | Not read; `initialize_julia` activates `src/esfex/julia/` with `Pkg.activate()` | Not set |
| `JULIA_DEPOT_PATH` | Julia package depot location; its first entry also hosts the optional-solvers environment and the compiled ESFEX package | System default |

---

## Troubleshooting

### Common Errors

**`ImportError: juliacall is not installed`**

Install juliacall:
```bash
pip install juliacall
```

**`RuntimeError: Julia Project.toml not found`**

The Julia project directory is missing. Ensure the package is installed correctly and `src/esfex/julia/Project.toml` exists.

**`LoadError: ArgumentError: Package X not found in current path` / `... is required but does not seem to be installed`**

Julia dependencies are not installed. ESFEX runs `Pkg.instantiate()` automatically. If that fails, the error says so and `Manifest.toml` is left as it was; see [Julia Package Errors](../getting-started/installation.md#julia-package-errors) to repair the project with juliacall's Julia, or set `ESFEX_JULIA_RESOLVE=1` to let ESFEX re-resolve it.

**`the ESFEX Julia sources failed to load at <file>:<line>`**

A syntax error or an error thrown while loading ESFEX's Julia code (for example after editing a `.jl` file). Fix the file and line named in the message. No dependency repair is attempted for this error.

**`Manifest.toml ... was resolved with Julia A, but juliacall runs Julia B`**

The Manifest was written by another Julia version (for example by the `julia` on your `PATH`, while juliacall uses its own Julia). See [Julia Version Mismatch](../getting-started/installation.md#julia-version-mismatch).

**Slow first start**

The first start after an install installs and compiles the Julia packages, and the first start after an install or an update of ESFEX compiles the ESFEX package (see [Compiled package](#compiled-package)). The starts after it load what was compiled. `esfex precompile` compiles ahead of a run.


**`Manifest.toml` corruption**

ESFEX never deletes `Manifest.toml` itself. To start from a fresh resolve, move `src/esfex/julia/Manifest.toml` aside (keep it as a backup) and reinitialize, or set `ESFEX_JULIA_RESOLVE=1` so that a failed `Pkg.instantiate()` is followed by `Pkg.resolve()`.
