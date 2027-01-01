"""
Julia setup and initialization for ESFEX.

Handles Julia environment initialization, the loading of the ESFEX
Julia package and its compilation ahead of a run, and the optional
solvers.
"""

import logging
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

from esfex.logging_config import log_milestone

logger = logging.getLogger(__name__)

# Global Julia instance
_julia_instance = None
_esfex_module = None


_julia_logger = logging.getLogger("esfex.julia")


def _forward_julia_log(level: int, message: str, milestone: bool) -> None:
    """One Julia log record (``ESFEX.CallbackLogger``) → the ``esfex.julia``
    logger, at its level. Benders progress lines and the rounds of the
    master's line limits are milestones, shown by the basic console too."""
    _julia_logger.log(int(level), str(message), extra={"milestone": bool(milestone)})


def get_julia_path() -> Path:
    """Get the path to the Julia source directory."""
    return Path(__file__).parent.parent / "julia"


def get_solvers_env_path() -> Path:
    """Path to ESFEX's dedicated Julia environment for optional/commercial
    solvers (Gurobi, CPLEX, …).

    Commercial solvers are not bundled (they need a per-user license and a
    large build), so they live in this separate environment instead of the
    shipped ``src/esfex/julia/Project.toml``. The environment is:

    * **Outside the package** — under the Julia depot — so it survives ESFEX
      upgrades (a ``pip install --upgrade`` never touches it).
    * **Stacked on ``LOAD_PATH``** at Julia init, so anything installed here
      is ``import``-able on demand from ESFEX's activated project.
    * **In the depot's ``environments/``** so it shares the global package
      cache (no duplicate downloads).

    Managed via ``esfex add-solver`` / ``remove-solver``.
    """
    depot = os.environ.get("JULIA_DEPOT_PATH", "")
    depot_root = depot.split(os.pathsep)[0] if depot else os.path.expanduser("~/.julia")
    return Path(depot_root) / "environments" / "esfex_solvers"


# ── The ESFEX Julia package ───────────────────────────────────────
#
# The Julia sources are a package (``julia/Project.toml`` names it), and
# Julia keeps the code it compiles for a package in the ``compiled``
# directory of its depot: a run loads that code instead of compiling the
# sources again. The package holds an example case that is planned and
# dispatched while it is compiled (``julia/src/precompile_workload.jl``), so
# the code a run needs is in the cache. Julia writes the cache the first
# time the package is loaded and again when a source file changes;
# ``esfex precompile`` does it ahead of a run.
#
# There are two copies. The Julia that juliacall runs inside Python loads
# one; a plain ``julia`` process, as the worker processes of Benders by day
# are, loads another.
#
# Two extensions hold what the package's own cache cannot (``julia/ext``):
# the code between Python and Julia, compiled while a small case runs from
# Python (:mod:`esfex.bridge.precompile_case`), and the code for Gurobi's
# types. Julia loads the first with PythonCall and the second with both.

_ESFEX_PKG = 'Base.identify_package("ESFEX")'

_IS_COMPILED = f"""
let package = {_ESFEX_PKG}, name = "ESFEXPythonCallExt"
    Base.isprecompiled(package) &&
        Base.isprecompiled(Base.PkgId(Base.uuid5(package.uuid, name), name))
end
"""


def _activate_julia_project(jl: Any, julia_path: Path) -> None:
    """Make ESFEX's Julia project the active one, with the environment of
    the optional solvers after it on ``LOAD_PATH``."""
    # Forward slashes so Julia doesn't interpret backslashes as escapes
    jl_project = str(julia_path).replace("\\", "/")
    # The project juliacall started with, which holds PythonCall, stays
    # reachable: Julia compiles ESFEX's PythonCall extension against it
    jl.seval("""let project = Base.active_project()
        project === nothing || project in LOAD_PATH || push!(LOAD_PATH, project)
    end""")
    jl.seval(f'using Pkg; Pkg.activate("{jl_project}")')

    # Stack ESFEX's optional-solvers environment on LOAD_PATH so any
    # commercial solver the user installed via `esfex add-solver` (Gurobi,
    # CPLEX, …) is import-able on demand — without bundling it into the
    # shipped project. Pushing a non-existent path is harmless (it simply
    # resolves nothing until a solver is added).
    solvers_env = str(get_solvers_env_path()).replace("\\", "/")
    jl.seval(f'("{solvers_env}" in LOAD_PATH) || push!(LOAD_PATH, "{solvers_env}")')


def _package_is_compiled(jl: Any) -> Optional[bool]:
    """Whether Julia holds the compiled ESFEX package and its extension for
    PythonCall for this session (ESFEX's project must be the active one);
    None when Julia cannot tell."""
    try:
        return bool(jl.seval(_IS_COMPILED))
    except Exception:
        return None


# ── Dependency repair ─────────────────────────────────────────────

# Environment variable that allows ESFEX to re-resolve its Julia project
# (``Pkg.resolve``) when ``Pkg.instantiate`` cannot install the recorded
# dependencies. Off by default: re-resolving picks new package versions.
RESOLVE_ENV_VAR = "ESFEX_JULIA_RESOLVE"

# Julia messages that mean "a package is missing or not installed", the only
# load errors a dependency repair can fix.
_MISSING_PACKAGE_PATTERNS = (
    re.compile(r"Package \S+ not found in current path"),
    re.compile(r"is required but does not seem to be installed"),
    # Julia's own hint for missing packages and missing artifacts
    re.compile(r"Pkg\.instantiate\(\)"),
)


def _is_missing_package_error(err_str: str) -> bool:
    """True when a module load error is a missing/uninstalled package."""
    return any(p.search(err_str) for p in _MISSING_PACKAGE_PATTERNS)


# The direct dependencies of the active Julia project that Julia does not
# find on disk, as one text
_UNINSTALLED_DEPENDENCIES = """
let out = String[]
    for (name, _) in get(Base.parsed_toml(Base.active_project()), "deps", Dict{String, Any}())
        id = Base.identify_package(name)
        (id === nothing || Base.locate_package(id) === nothing) && push!(out, name)
    end
    join(sort!(out), ", ")
end
"""


def _uninstalled_dependencies(jl: Any) -> str:
    """The dependencies of ESFEX's Julia project (the active one) that are
    not installed, comma-separated; empty when all are, or when Julia
    cannot tell.

    Julia compiles a package in a process of its own, and that process's
    error does not always reach the error of the load (with no
    Manifest.toml it is only printed): the load error alone does not say
    that a package is missing.
    """
    try:
        names = jl.seval(_UNINSTALLED_DEPENDENCIES)
    except Exception:
        return ""
    return names if isinstance(names, str) else ""


def _source_load_error_message(err_str: str) -> str:
    """Message for a load error in the Julia sources (not a dependency)."""
    # A ParseError names the exact line and column; otherwise the innermost
    # "in expression starting at" is the failing file and line.
    m = re.search(r"# Error @ (.+?:\d+:\d+)", err_str) or re.search(
        r"in expression starting at (.+?:\d+)\s*$", err_str, re.MULTILINE
    )
    where = f" at {m.group(1)}" if m else ""
    return (
        f"the ESFEX Julia sources failed to load{where}. This is an error in "
        "the Julia code, not a missing package, so the Julia environment was "
        f"left unchanged.\n{err_str}"
    )


def _manifest_julia_version(julia_path: Path) -> Optional[str]:
    """``julia_version`` recorded in the project's Manifest.toml, if any."""
    manifest = julia_path / "Manifest.toml"
    try:
        text = manifest.read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r'^julia_version\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return m.group(1) if m else None


def _major_minor(version: str) -> Optional[tuple[int, int]]:
    m = re.match(r"\s*v?(\d+)\.(\d+)", version)
    return (int(m.group(1)), int(m.group(2))) if m else None


def _warn_julia_version_mismatch(jl: Any, julia_path: Path) -> None:
    """Warn once when the Manifest was resolved by another Julia minor version.

    juliacall may run a different Julia than the ``julia`` on the PATH; a
    Manifest resolved by one minor version can fail to load or instantiate
    on another.
    """
    manifest_version = _manifest_julia_version(julia_path)
    if manifest_version is None:
        return
    try:
        running = str(jl.seval("string(VERSION)"))
    except Exception:
        return
    mv, rv = _major_minor(manifest_version), _major_minor(running)
    if mv is None or rv is None or mv == rv:
        return
    logger.warning(
        "ESFEX's Julia Manifest.toml (%s) was resolved with Julia %s, but "
        "juliacall runs Julia %s. Packages recorded for one Julia version may "
        "fail to load or install on another; use the same Julia for both "
        "(see the installation troubleshooting guide).",
        julia_path / "Manifest.toml", manifest_version, running,
    )


def _backup_manifest(manifest: Path) -> Optional[Path]:
    """Copy Manifest.toml to a timestamped backup next to it."""
    if not manifest.exists():
        return None
    backup = manifest.with_name(
        f"Manifest.toml.bak-{time.strftime('%Y%m%d-%H%M%S')}"
    )
    shutil.copy2(manifest, backup)
    logger.warning("Backed up %s to %s", manifest, backup)
    return backup


def _run_pkg_in_julia(jl: Any, project: Path, code: str) -> None:
    """Run the Julia statements ``code`` (``Pkg`` is loaded) on the Julia
    project at ``project`` in a separate ``julia`` process, the Julia
    juliacall runs, on the same depots.

    juliacall's Julia runs several threads (``JULIA_NUM_THREADS``) without
    Julia's own signal handling (``PYTHON_JULIACALL_HANDLE_SIGNALS``), and
    the garbage collector stops threads with a deliberate segmentation
    fault: a package install there, which spreads its work over the
    threads, ended the Python process with SIGSEGV on a first install and
    in ``esfex add-solver``. A plain ``julia`` handles those signals
    itself; juliapkg installs PythonCall the same way. The output goes to
    the console, as the install's progress did before.
    """
    exe = str(jl.seval("joinpath(Sys.BINDIR, Base.julia_exename())"))
    depots = str(jl.seval("join(DEPOT_PATH, Sys.iswindows() ? ';' : ':')"))
    result = subprocess.run(
        [exe, "--startup-file=no", f"--project={project}",
         "-e", f"using Pkg; {code}"],
        env={**os.environ, "JULIA_DEPOT_PATH": depots},
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"`{code}` in {exe} ended with exit code {result.returncode} "
            "(its output is above)"
        )


def _repair_julia_dependencies(jl: Any, julia_path: Path, err_str: str) -> None:
    """Install the ESFEX project's missing Julia dependencies.

    Runs ``Pkg.instantiate()``, which installs the versions the Manifest
    records, in a separate ``julia`` process (:func:`_run_pkg_in_julia`).
    Manifest.toml is never deleted: it is backed up first, and a
    re-resolve (``Pkg.resolve()``, which may pick other package versions)
    runs only when the ``ESFEX_JULIA_RESOLVE`` environment variable is set.
    """
    manifest = julia_path / "Manifest.toml"
    first_line = err_str.strip().splitlines()[0] if err_str.strip() else err_str
    logger.warning(
        "ESFEX Julia dependencies are missing (%s). Running Pkg.instantiate() "
        "on %s", first_line, julia_path,
    )
    before = manifest.read_bytes() if manifest.exists() else None
    backup = _backup_manifest(manifest)

    def _settle_backup() -> bool:
        """Drop a redundant backup; True when the Manifest changed."""
        after = manifest.read_bytes() if manifest.exists() else None
        if before is not None and after != before:
            logger.warning(
                "Manifest.toml changed during the dependency repair "
                "(previous version: %s)", backup,
            )
            return True
        if backup is not None:
            backup.unlink(missing_ok=True)
            logger.info("Manifest.toml unchanged; removed backup %s", backup)
        return False

    try:
        _run_pkg_in_julia(jl, julia_path, "Pkg.instantiate()")
    except Exception as pkg_err:
        if os.environ.get(RESOLVE_ENV_VAR, "").strip().lower() not in (
            "1", "true", "yes", "on",
        ):
            changed = _settle_backup()
            state = (
                f"Manifest.toml changed; the previous version is in {backup}"
                if changed else "Manifest.toml was left unchanged"
            )
            raise RuntimeError(
                f"Pkg.instantiate() could not install ESFEX's Julia "
                f"dependencies: {pkg_err}\n{state}. To re-resolve the Julia "
                f"project (this may pick other package versions), set "
                f"{RESOLVE_ENV_VAR}=1 and run ESFEX again, or see the "
                "installation troubleshooting guide."
            ) from pkg_err
        logger.warning(
            "Pkg.instantiate() failed: %s. %s is set: re-resolving the Julia "
            "project with Pkg.resolve()%s", pkg_err, RESOLVE_ENV_VAR,
            f" (previous Manifest kept at {backup})" if backup else "",
        )
        _run_pkg_in_julia(jl, julia_path, "Pkg.resolve(); Pkg.instantiate()")
    _settle_backup()
    logger.warning("Julia dependency repair finished; reloading ESFEX")


# ── Julia initialization ──────────────────────────────────────────


def _load_esfex_package(jl: Any, julia_path: Path) -> None:
    """Load the ESFEX package into the Julia session (its project is the
    active one), installing its dependencies first when they are missing.

    Only a missing/uninstalled package triggers a dependency repair; any
    other load error (syntax error, error thrown by ESFEX's own top-level
    code) is reported as-is and the Julia environment is left untouched.
    """
    if not (julia_path / "Manifest.toml").exists():
        # A first install: no package version is recorded or installed yet
        _repair_julia_dependencies(
            jl, julia_path, "no Manifest.toml: the packages are not installed yet")
    if _package_is_compiled(jl) is False:
        log_milestone(
            logger,
            "Compiling the ESFEX Julia package. This is done once, and "
            "again when ESFEX is updated; `esfex precompile` does it "
            "ahead of a run.",
        )
    logger.info("Loading ESFEX Julia module...")
    try:
        jl.seval("using ESFEX")
    except Exception as load_error:
        err_str = str(load_error)
        missing = _uninstalled_dependencies(jl)
        if not (missing or _is_missing_package_error(err_str)):
            raise RuntimeError(_source_load_error_message(err_str)) from None
        _repair_julia_dependencies(
            jl, julia_path, f"not installed: {missing}" if missing else err_str)
        try:
            jl.seval("using ESFEX")
        except Exception as retry_error:
            raise RuntimeError(
                "the ESFEX Julia module still fails to load after "
                "Pkg.instantiate(). A package used by the code but "
                "missing from Project.toml must be added to it; to "
                f"re-resolve the project set {RESOLVE_ENV_VAR}=1.\n"
                f"{retry_error}"
            ) from None


def initialize_julia(
    threads: int = 4,
    compile: bool = True,
    verbose: bool = False,
) -> Any:
    """
    Initialize the Julia runtime and load the ESFEX module.

    ESFEX is a Julia package: Julia loads its compiled cache, and compiles
    it first when there is none or the sources changed (announced on the
    console; ``esfex precompile`` does it ahead of a run).
    Subsequent calls return the cached Julia instance. A load error caused
    by a missing package runs ``Pkg.instantiate()`` (see
    :func:`_repair_julia_dependencies`; Manifest.toml is never deleted);
    any other load error is raised with the failing file and line.

    Args:
        threads: Number of threads for Julia
        compile: Accepted for compatibility; not used
        verbose: Enable verbose output

    Returns:
        The juliacall Main module with ESFEX loaded

    Raises:
        ImportError: If juliacall is not installed
        RuntimeError: If Julia initialization fails
    """
    global _julia_instance, _esfex_module

    if _julia_instance is not None:
        return _julia_instance

    # Set Julia thread count
    os.environ.setdefault("JULIA_NUM_THREADS", str(threads))

    try:
        from juliacall import Main as jl
    except ImportError:
        raise ImportError(
            "juliacall is required for Julia integration. "
            "Install with: pip install juliacall"
        )

    logger.info("Initializing Julia runtime...")

    # Get Julia source path
    julia_path = get_julia_path()
    project_toml = julia_path / "Project.toml"

    if not project_toml.exists():
        raise RuntimeError(f"Julia Project.toml not found at {project_toml}")

    try:
        _activate_julia_project(jl, julia_path)

        _warn_julia_version_mismatch(jl, julia_path)

        _load_esfex_package(jl, julia_path)

        # Julia's @info/@warn go to the Python logger (console and log
        # file) instead of the bare process stderr
        jl.ESFEX.set_log_callback(_forward_julia_log)

        _julia_instance = jl
        _esfex_module = jl.ESFEX

        logger.info("Julia initialization complete")

        return jl

    except Exception as e:
        raise RuntimeError(f"Julia initialization failed: {e}") from e


def get_julia() -> Any:
    """
    Get the Julia runtime instance.

    Initializes Julia if not already initialized.

    Returns:
        The juliacall Main module with ESFEX loaded
    """
    if _julia_instance is None:
        return initialize_julia()
    return _julia_instance


def load_solver_package(solver_name: str) -> None:
    """Load the Julia package of *solver_name* into the session.

    Called before a call to ESFEX's Julia code that builds a model with that
    solver. The package has to be loaded by then: loaded inside the call,
    its methods are newer than the code that is running, and Julia does not
    find them. Only the solvers a run uses are loaded: each takes up to
    1.4 s, and SCS makes Julia discard compiled code of ESFEX.

    HiGHS comes with ESFEX. A package that does not load is left to the
    Julia side, which says how to install it.
    """
    from esfex.config.solver import _SOLVER_JULIA_PKG

    name = solver_name.lower()
    pkg = _SOLVER_JULIA_PKG.get(name)
    if pkg is None or name == "highs":
        return
    try:
        jl_once(get_julia(), f"import {pkg}")
        logger.debug("Loaded the Julia solver package %s", pkg)
    except Exception:
        logger.debug("The Julia solver package %s did not load", pkg,
                     exc_info=True)


# ── Julia code the bridge needs again and again ───────────────────
#
# ``jl.seval("push!")`` parses and evaluates its string on every call, about
# 0.1 ms each, and one dispatch window made two thousand of them: more time
# than everything else the window's input needs.

_jl_once_owner: Any = None
_jl_once_values: dict[str, Any] = {}


def jl_once(jl: Any, code: str) -> Any:
    """What the Julia *code* evaluates to; evaluated the first time only.

    For code that gives the same object every time, or that needs to run
    once: a function (``"push!"``), a type (``"Vector{Float64}"``), an
    anonymous function, ``"using JuMP"``. A new container is a call of
    its type, ``jl_once(jl, "Dict{String, Any}")()``: code that builds
    one (``"Dict{String, Any}()"``) would hand the same container to
    every caller.

    *jl* is the Julia runtime of :func:`get_julia`; another one (a test
    double) starts from nothing.
    """
    global _jl_once_owner
    if jl is not _jl_once_owner:
        _jl_once_values.clear()
        _jl_once_owner = jl
    try:
        return _jl_once_values[code]
    except KeyError:
        value = _jl_once_values[code] = jl.seval(code)
        return value


# ── Optional / commercial solver management ───────────────────────
#
# Optional solvers are NOT bundled (commit "do not bundle commercial solvers"):
# they need a per-user license and a heavy build. They live in the dedicated
# environment at get_solvers_env_path(), which is stacked on LOAD_PATH at Julia
# init so an installed solver loads on demand. These helpers install/remove/list
# solvers in that environment with the julia binary juliacall runs, in a
# separate process on juliacall's depots (_run_pkg_in_julia), so the Julia
# version and depot are always the ones ESFEX loads.

# ESFEX solver key → Julia package name, for the solvers users may add.
OPTIONAL_SOLVER_PACKAGES: dict[str, str] = {
    "gurobi": "Gurobi",
    "cplex": "CPLEX",
    "cbc": "Cbc",
    "scip": "SCIP",
    "xpress": "Xpress",
}


def _juliacall_main() -> Any:
    """Return juliacall's ``Main`` without loading the full ESFEX module.

    Solver management only needs the julia binary and depots juliacall
    runs, so we avoid the cost of loading ESFEX.
    """
    try:
        from juliacall import Main as jl
    except ImportError as e:  # pragma: no cover - env-specific
        raise RuntimeError(
            "juliacall is required for Julia integration. "
            "Install with: pip install juliacall"
        ) from e
    return jl


def add_solver(name: str) -> str:
    """Install an optional solver into ESFEX's dedicated solvers environment.

    Adds the backing Julia package to :func:`get_solvers_env_path` and then
    ``import``s it to surface any build/license error immediately (e.g. Gurobi
    needs ``GUROBI_HOME`` + a licence). Both run in a separate ``julia``
    process (:func:`_run_pkg_in_julia`). Returns the Julia package name.

    Raises ``ValueError`` for an unknown solver and ``RuntimeError`` if the
    package cannot be added or loaded.
    """
    key = name.lower()
    pkg = OPTIONAL_SOLVER_PACKAGES.get(key)
    if pkg is None:
        raise ValueError(
            f"Unknown optional solver {name!r}. Installable solvers: "
            f"{', '.join(sorted(OPTIONAL_SOLVER_PACKAGES))}."
        )
    jl = _juliacall_main()
    try:
        # The import verifies that it loads in this Julia: build and licence
        # problems fail here rather than at the next solve
        _run_pkg_in_julia(
            jl, get_solvers_env_path(), f'Pkg.add("{pkg}"); import {pkg}')
    except Exception as e:
        raise RuntimeError(f"Failed to install solver {key!r} ({pkg}.jl): {e}") from e
    return pkg


def remove_solver(name: str) -> str:
    """Remove an optional solver from ESFEX's dedicated solvers environment,
    in a separate ``julia`` process (:func:`_run_pkg_in_julia`)."""
    key = name.lower()
    pkg = OPTIONAL_SOLVER_PACKAGES.get(key)
    if pkg is None:
        raise ValueError(
            f"Unknown optional solver {name!r}. Installable solvers: "
            f"{', '.join(sorted(OPTIONAL_SOLVER_PACKAGES))}."
        )
    jl = _juliacall_main()
    try:
        _run_pkg_in_julia(jl, get_solvers_env_path(), f'Pkg.rm("{pkg}")')
    except Exception as e:
        raise RuntimeError(f"Failed to remove solver {key!r} ({pkg}.jl): {e}") from e
    return pkg


def list_installed_optional_solvers() -> list[str]:
    """ESFEX solver keys currently installed in the dedicated solvers env.

    Reads the env's ``Project.toml`` directly (no Julia startup).
    """
    project_toml = get_solvers_env_path() / "Project.toml"
    installed: list[str] = []
    try:
        in_deps = False
        present: set[str] = set()
        for raw in project_toml.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("["):
                in_deps = line == "[deps]"
                continue
            if in_deps and "=" in line:
                present.add(line.split("=", 1)[0].strip())
        installed = [k for k, pkg in OPTIONAL_SOLVER_PACKAGES.items() if pkg in present]
    except Exception:
        pass
    return installed


_included_overlays: set[str] = set()


def include_plugin_overlays(paths) -> None:
    """``include()`` plugin Julia overlay files into the running session (once).

    Overlays run after ``ESFEX`` is loaded, so they can call
    ``ESFEX.register_constraint_hook!(...)`` to add custom constraint types.
    Errors in one overlay are logged and skipped (they never abort a run).
    """
    jl = get_julia()
    for path in paths:
        key = str(path).replace("\\", "/")
        if key in _included_overlays:
            continue
        try:
            jl.seval(f'include("{key}")')
            _included_overlays.add(key)
            logger.info("Included plugin Julia overlay: %s", key)
        except Exception:
            logger.exception("Failed to include plugin Julia overlay: %s", key)


def get_esfex_module() -> Any:
    """
    Get the ESFEX Julia module.

    Returns:
        The ESFEX Julia module

    Raises:
        RuntimeError: If Julia is not initialized
    """
    if _esfex_module is None:
        get_julia()  # Initialize if needed
    if _esfex_module is None:
        raise RuntimeError("ESFEX Julia module not loaded")
    return _esfex_module


def create_julia_optimizer(
    solver: str = "highs",
    threads: int = 4,
    time_limit: float = 3600.0,
    gap: float = 0.01,
    verbose: bool = False,
) -> Any:
    """
    Create a configured JuMP optimizer in Julia.

    Uses ESFEX.create_optimizer() which handles all solver-specific
    parameter mapping and on-demand loading of solver packages.

    Args:
        solver: Solver name ('highs', 'gurobi', 'cplex', 'scip', 'xpress', 'cbc', 'glpk')
        threads: Number of threads
        time_limit: Time limit in seconds
        gap: MIP optimality gap
        verbose: Enable verbose output

    Returns:
        Julia optimizer object
    """
    jl = get_julia()
    solver = solver.lower()
    load_solver_package(solver)

    return jl.seval(f"""
    ESFEX.create_optimizer(
        solver_name="{solver}",
        threads={threads},
        time_limit={time_limit},
        gap={gap},
        verbose={str(verbose).lower()}
    )
    """)


def check_julia_available() -> bool:
    """
    Check if Julia is available.

    Returns:
        True if Julia can be initialized, False otherwise
    """
    try:
        from juliacall import Main as jl
        return True
    except ImportError:
        return False
    except Exception:
        return False


def get_julia_version() -> Optional[str]:
    """
    Get the Julia version string.

    Returns:
        Julia version string or None if not available
    """
    try:
        jl = get_julia()
        return str(jl.seval("VERSION"))
    except Exception:
        return None


# ── Compiling ahead of a run ──────────────────────────────────────


def precompile_esfex(force: bool = False) -> None:
    """Compile the ESFEX Julia package ahead of the first run.

    Julia compiles the package when it is first loaded, and again when a
    source file changed; this does it now, for the two copies Julia keeps
    in its depot (``compiled/v<version>/ESFEX``): the one of the Julia
    that juliacall runs, which the runs load, and the one of a plain
    ``julia`` process, which the worker processes of Benders by day load.
    A copy that is compiled already is left as it is. The runs' copy
    includes the extension for PythonCall, and the one for Gurobi where
    Gurobi is installed.

    Args:
        force: Compile again even when Julia holds a valid copy.

    Raises:
        RuntimeError: when the package does not compile or load (the
            message names the failing file and line).
    """
    julia_path = get_julia_path()
    jl = _juliacall_main()
    _activate_julia_project(jl, julia_path)
    installed = (julia_path / "Manifest.toml").exists()
    compile_now = f"Base.compilecache({_ESFEX_PKG})"
    if force and installed:
        try:
            jl.seval(compile_now)
        except Exception as e:
            err_str = str(e)
            if not (_uninstalled_dependencies(jl)
                    or _is_missing_package_error(err_str)):
                raise RuntimeError(_source_load_error_message(err_str)) from None
            # A package is missing: the load below installs it and compiles
    if not installed or _package_is_compiled(jl) is not True:
        # Installs the dependencies when they are missing, and compiles
        initialize_julia()
    if "gurobi" in list_installed_optional_solvers():
        # Its code is in an extension, compiled when both are loaded
        initialize_julia()
        load_solver_package("gurobi")
    # The copy of a plain julia process: loaded there as a worker process
    # loads it, which compiles it when it is missing or stale
    _run_pkg_in_julia(jl, julia_path, compile_now if force else "import ESFEX")
