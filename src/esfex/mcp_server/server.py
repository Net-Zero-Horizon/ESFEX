"""ESFEX's MCP server: the ``--json`` commands as tools.

Every tool runs an ``esfex <command> --json`` and returns the document the
command prints (the same schemas and error codes, see the "Using ESFEX from
Scripts and Agents" guide). The quick ones (info, validate, summary, PyPSA
inspect, Grid Builder export) wait for it; the long ones (a run, the Grid
Builder's fetch, build, demand and availability steps, a PyPSA import) start
a job and return at once (:mod:`esfex.mcp_server.jobs`). Each command runs in
its own process, so the server never starts Julia or Qt itself.
"""

import json
import subprocess
import sys
from typing import Annotated, Any, Optional

import anyio
from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations
from pydantic import Field

from esfex.api import ApiError, envelope
from esfex.mcp_server.jobs import JobStore, UnknownJobError
from esfex.mcp_server.paths import PathOutsideRootError, Roots

QUICK_TIMEOUT_S = 600.0

INSTRUCTIONS = """\
ESFEX plans and operates power systems (capacity expansion and hourly dispatch,
Python + Julia). Every tool returns one JSON document with "schema", "ok" and
"errors" (code, key, message, fix); fix the case by the error's key and fix.
Units: MWh, MW, $, tonnes, shares as fractions (0-1).

A typical loop: info (solvers available?) -> validate (fix errors until ok)
-> run (a job) -> job_status until its state is not "running" -> summary of
the result's output_file, sections costs, re, shedding, warnings, binding.
Read "checks" and "warnings" before trusting numbers, and "binding" to see what
constrained the plan.

Runs, Grid Builder steps (fetch, build, demand, availability) and PyPSA imports
are jobs: the tool returns a job id at once; ask job_status (it gives the log's
last lines while it runs and the command's document when it ends). Jobs outlive
the server; list_jobs shows them.

Paths are relative to the server's first root folder; a path outside the roots
is refused (error path_outside_root).
"""

_READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
_JOB = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
_WEB_JOB = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)

Path_ = Annotated[str, Field(description="A path, relative to the server's first root")]

# The OSeMOSYS import options that name a file: under the roots, as every path
_OSEMOSYS_FILE_OPTIONS = ("config", "hour_map", "demand_profiles", "availability_profiles",
                          "coordinates")


def _job_doc(ok: bool, errors: Optional[list] = None, **data) -> dict:
    return envelope("job", ok, errors=errors, **data)


def build_server(roots: Roots) -> MCPServer:
    """The MCP server, its tools bound to *roots*."""
    store = JobStore(roots.first / ".esfex-mcp" / "jobs")
    server = MCPServer("esfex", instructions=INSTRUCTIONS)

    def path(value: str, key: str) -> str:
        return str(roots.resolve(value, key=key))

    async def quick(command: str, args: list[str]) -> dict:
        """Run ``esfex <args>`` and return its document (schema ``esfex.<command>/1``)."""
        argv = [sys.executable, "-m", "esfex", *args]
        try:
            with anyio.fail_after(QUICK_TIMEOUT_S):
                proc = await anyio.run_process(argv, cwd=str(roots.first), check=False,
                                               stdin=subprocess.DEVNULL)
        except TimeoutError:
            return envelope(command, False, errors=[ApiError(
                "timeout", f"esfex {command} did not end within {QUICK_TIMEOUT_S:.0f} s.")])
        try:
            doc = json.loads(proc.stdout.decode("utf-8", errors="replace"))
            if isinstance(doc, dict):
                return doc
        except ValueError:
            pass
        lines = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()[-15:]
        code = "usage" if proc.returncode == 2 else "failed"
        return envelope(command, False, errors=[ApiError(
            code, "\n".join(lines) or f"esfex exited with code {proc.returncode} and no document.")])

    def start(kind: str, args: list[str], files: Optional[dict] = None) -> dict:
        job = store.start(kind, args, cwd=roots.first, files=files)
        return _job_doc(True, job=job)

    def refused(command: str, exc: PathOutsideRootError) -> dict:
        return envelope(command, False, errors=[exc.error])

    # ---------------------------------------------------------------- quick

    @server.tool(annotations=_READ)
    async def info(
        probe: Annotated[bool, Field(description="Start Julia and load each installed solver "
                                                 "(as long as a Julia start)")] = False,
    ) -> dict[str, Any]:
        """ESFEX, Python and Julia versions, the solvers installed and licensed, the data
        assets, the paths (schema esfex.info/1)."""
        return await quick("info", ["info", "--json"] + (["--probe"] if probe else []))

    @server.tool(annotations=_READ)
    async def validate(config: Annotated[str, Field(description="The case's YAML file")]
                       ) -> dict[str, Any]:
        """Check a case: whether it loads, each error with its YAML key and fix, missing data
        files, warnings, and a description of a valid case (schema esfex.validate/1)."""
        try:
            return await quick("validate", ["validate", "-c", path(config, "config"), "--json"])
        except PathOutsideRootError as exc:
            return refused("validate", exc)

    @server.tool(annotations=_READ)
    async def summary(
        results: Annotated[str, Field(description="The run's results file (.h5)")],
        years: Annotated[Optional[list[int]], Field(description="Keep these years")] = None,
        sections: Annotated[Optional[list[str]], Field(
            description="Keep these sections: costs, re, shedding, curtailment, emissions, "
                        "builds, capacity, storage, losses, ac_power_flow, warnings, "
                        "binding")] = None,
    ) -> dict[str, Any]:
        """Per-year results of a run: costs, RE share, shedding, curtailment, emissions,
        builds, capacity, storage, losses, the AC power flow check of the dispatch when
        the run made one; the run's warnings; the master's binding
        constraints and paid slacks (schema esfex.summary/1). Reads only small datasets."""
        try:
            args = ["summary", path(results, "results"), "--json"]
        except PathOutsideRootError as exc:
            return refused("summary", exc)
        for y in years or []:
            args += ["--year", str(y)]
        if sections:
            args += ["--section", ",".join(sections)]
        return await quick("summary", args)

    @server.tool(annotations=_READ)
    async def pypsa_inspect(
        source: Annotated[str, Field(description="PyPSA network: a .nc or .h5 file, or a CSV "
                                                 "folder")],
    ) -> dict[str, Any]:
        """What a PyPSA network holds, the friction points that concern it and its starting
        import options, to edit and pass to pypsa_import (schema esfex.import-pypsa/1)."""
        try:
            return await quick("import-pypsa", ["import", "pypsa", path(source, "source"),
                                                "--inspect", "--json"])
        except PathOutsideRootError as exc:
            return refused("import-pypsa", exc)

    @server.tool(annotations=_READ)
    async def osemosys_inspect(
        source: Annotated[str, Field(description="OSeMOSYS model: a MathProg data file, a CSV "
                                                 "folder or an Excel workbook")],
        otoole_config: Annotated[Optional[str], Field(
            description="otoole's parameter list of the model (default: OSeMOSYS's "
                        "standard one)")] = None,
    ) -> dict[str, Any]:
        """What an OSeMOSYS model holds, the friction points that concern it and its
        starting import options, to edit and pass to osemosys_import (schema
        esfex.import-osemosys/1)."""
        try:
            args = ["import", "osemosys", path(source, "source"), "--inspect", "--json"]
            if otoole_config is not None:
                args += ["--otoole-config", path(otoole_config, "otoole_config")]
        except PathOutsideRootError as exc:
            return refused("import-osemosys", exc)
        return await quick("import-osemosys", args)

    @server.tool(annotations=_JOB)
    async def grid_export(
        project: Annotated[str, Field(description="Grid Builder project folder")],
        out: Annotated[str, Field(description="The .esfexp file to write")],
    ) -> dict[str, Any]:
        """Pack a Grid Builder project into an .esfexp bundle (schema esfex.grid-export/1)."""
        try:
            args = ["grid", "export", "-p", path(project, "project"), "-o", path(out, "out"),
                    "--json"]
        except PathOutsideRootError as exc:
            return refused("grid-export", exc)
        return await quick("grid-export", args)

    # ----------------------------------------------------------------- jobs

    @server.tool(annotations=_JOB)
    async def run(
        config: Annotated[str, Field(description="The case's YAML file")],
        years: Annotated[Optional[int], Field(description="Number of years to simulate")] = None,
        mode: Annotated[Optional[str], Field(description="Simulation mode (default: the "
                                                         "case's)")] = None,
        solver: Annotated[Optional[str], Field(description="Solver (default: the case's)")
                          ] = None,
        output: Annotated[Optional[str], Field(description="Results folder (default: results/ "
                                                           "in the first root)")] = None,
        start_year: Annotated[Optional[int], Field(description="Label of the first year")
                              ] = None,
        mid_term_resolution: Annotated[Optional[int], Field(
            description="Step (hours) of the year's mid-term run")] = None,
        dry_run: Annotated[bool, Field(description="Check the case and its files, run nothing")
                           ] = False,
        resume: Annotated[bool, Field(description="Continue an interrupted myopic run")] = False,
        results: Annotated[Optional[str], Field(
            description="With resume: the results file to continue")] = None,
        force_resume: Annotated[bool, Field(
            description="With resume: continue although the case changed")] = False,
    ) -> dict[str, Any]:
        """Start a run of a case as a job; job_status gives its esfex.run/1 document (status,
        output_file, wall time, warnings, the last year's summary) when it ends."""
        try:
            args = ["run", "-c", path(config, "config"), "--json"]
            if output is not None:
                args += ["-o", path(output, "output")]
            if results is not None:
                args.append(path(results, "results"))
        except PathOutsideRootError as exc:
            return _job_doc(False, errors=[exc.error], job=None)
        for flag, value in (("-y", years), ("-m", mode), ("-s", solver),
                            ("--start-year", start_year),
                            ("--mid-term-resolution", mid_term_resolution)):
            if value is not None:
                args += [flag, str(value)]
        for flag, on in (("--dry-run", dry_run), ("--resume", resume),
                         ("--force-resume", force_resume)):
            if on:
                args.append(flag)
        return start("run", args)

    @server.tool(annotations=_WEB_JOB)
    async def grid_fetch(
        project: Annotated[str, Field(description="Project folder (created when missing)")],
        system: Annotated[str, Field(description="System of the project (created when "
                                                 "missing)")],
        country: Annotated[Optional[str], Field(description="Region of a country: ISO code or "
                                                            "English name")] = None,
        region: Annotated[Optional[str], Field(description="Region of a GeoJSON file")] = None,
        bbox: Annotated[Optional[list[float]], Field(description="Region of a box: [S, W, N, E]")
                        ] = None,
        sources: Annotated[Optional[list[str]], Field(description="osm, wri, gem (default all)")
                           ] = None,
        min_kv: Annotated[Optional[float], Field(description="Minimum voltage (kV)")] = None,
        min_mw: Annotated[Optional[float], Field(description="Minimum generator capacity (MW)")
                          ] = None,
        fuel_infrastructure: Annotated[bool, Field(description="Also fetch fuel entry points "
                                                               "and storage")] = False,
    ) -> dict[str, Any]:
        """Grid Builder step 1, as a job: download a region's grid from open data
        (esfex.grid-fetch/1)."""
        try:
            args = ["grid", "fetch", "-p", path(project, "project"), "-s", system, "--json"]
            if region is not None:
                args += ["--region", path(region, "region")]
        except PathOutsideRootError as exc:
            return _job_doc(False, errors=[exc.error], job=None)
        if country is not None:
            args += ["--country", country]
        if bbox is not None:
            args += ["--bbox", ",".join(str(v) for v in bbox)]
        if sources:
            args += ["--sources", ",".join(sources)]
        if min_kv is not None:
            args += ["--min-kv", str(min_kv)]
        if min_mw is not None:
            args += ["--min-mw", str(min_mw)]
        if fuel_infrastructure:
            args.append("--fuel-infrastructure")
        return start("grid-fetch", args)

    @server.tool(annotations=_JOB)
    async def grid_build(
        project: Annotated[str, Field(description="Project folder")],
        system: Annotated[str, Field(description="System of the project")],
        min_nodes: Annotated[Optional[int], Field(description="Fewest nodes")] = None,
        max_nodes: Annotated[Optional[int], Field(description="Most nodes")] = None,
        criteria: Annotated[Optional[list[str]], Field(
            description="Node criteria: infrastructure, demand, regional")] = None,
        station_radius: Annotated[Optional[float], Field(description="Station merge radius "
                                                                     "(km)")] = None,
        simplify: Annotated[Optional[int], Field(description="Simplification level (0-2)")
                            ] = None,
        min_component: Annotated[Optional[int], Field(
            description="Drop isolated components with fewer buses")] = None,
        no_availability: Annotated[bool, Field(description="Write no availability profiles")
                                   ] = False,
        replace: Annotated[bool, Field(description="Build a system that has a network again")
                           ] = False,
    ) -> dict[str, Any]:
        """Grid Builder step 2, as a job: place the nodes and build the network
        (esfex.grid-build/1)."""
        try:
            args = ["grid", "build", "-p", path(project, "project"), "-s", system, "--json"]
        except PathOutsideRootError as exc:
            return _job_doc(False, errors=[exc.error], job=None)
        for flag, value in (("--min-nodes", min_nodes), ("--max-nodes", max_nodes),
                            ("--station-radius", station_radius), ("--simplify", simplify),
                            ("--min-component", min_component)):
            if value is not None:
                args += [flag, str(value)]
        if criteria:
            args += ["--criteria", ",".join(criteria)]
        if no_availability:
            args.append("--no-availability")
        if replace:
            args.append("--replace")
        return start("grid-build", args)

    @server.tool(annotations=_WEB_JOB)
    async def grid_demand(
        project: Annotated[str, Field(description="Project folder")],
        system: Annotated[str, Field(description="System of the project")],
        country: Annotated[Optional[str], Field(description="ISO code (default: the nodes' "
                                                            "country)")] = None,
        base_year: Annotated[Optional[int], Field(description="Base year")] = None,
        horizon: Annotated[Optional[int], Field(description="Years forecast")] = None,
        national_gwh: Annotated[Optional[float], Field(
            description="Base-year national energy (GWh); 0 = estimated")] = None,
        elasticity: Annotated[Optional[float], Field(description="Demand-GDP elasticity")
                              ] = None,
        efficiency: Annotated[Optional[float], Field(description="Efficiency gain per year")
                              ] = None,
        engine: Annotated[Optional[str], Field(description="auto, xgboost or archetype")
                          ] = None,
        ssp: Annotated[Optional[str], Field(description="GDP scenario: SSP1 to SSP5")] = None,
    ) -> dict[str, Any]:
        """Grid Builder step 3, as a job: forecast each node's demand and split it among its
        buses (esfex.grid-demand/1)."""
        try:
            args = ["grid", "demand", "-p", path(project, "project"), "-s", system, "--json"]
        except PathOutsideRootError as exc:
            return _job_doc(False, errors=[exc.error], job=None)
        for flag, value in (("--country", country), ("--base-year", base_year),
                            ("--horizon", horizon), ("--national-gwh", national_gwh),
                            ("--elasticity", elasticity), ("--efficiency", efficiency),
                            ("--engine", engine), ("--ssp", ssp)):
            if value is not None:
                args += [flag, str(value)]
        return start("grid-demand", args)

    @server.tool(annotations=_WEB_JOB)
    async def grid_availability(
        project: Annotated[str, Field(description="Project folder")],
        system: Annotated[str, Field(description="System of the project")],
        no_weather: Annotated[bool, Field(
            description="No weather download: a flat annual factor for wind, solar, hydro")
                              ] = False,
    ) -> dict[str, Any]:
        """Grid Builder, as a job: write each generator's availability profile
        (esfex.grid-availability/1)."""
        try:
            args = ["grid", "availability", "-p", path(project, "project"), "-s", system,
                    "--json"]
        except PathOutsideRootError as exc:
            return _job_doc(False, errors=[exc.error], job=None)
        if no_weather:
            args.append("--no-weather")
        return start("grid-availability", args)

    @server.tool(annotations=_JOB)
    async def pypsa_import(
        source: Annotated[str, Field(description="PyPSA network: a .nc or .h5 file, or a CSV "
                                                 "folder")],
        out: Annotated[str, Field(description="The .esfexp project to write")],
        options: Annotated[Optional[dict[str, Any]], Field(
            description="Import options, one per friction point (the \"options\" of "
                        "pypsa_inspect; a key left out keeps its starting value)")] = None,
        system: Annotated[Optional[str], Field(description="Name of the project's system")
                          ] = None,
    ) -> dict[str, Any]:
        """Import a PyPSA network as an ESFEX project, as a job: its document lists every
        element left out or approximated (esfex.import-pypsa/1)."""
        try:
            args = ["import", "pypsa", path(source, "source"), "-o", path(out, "out"), "--json"]
        except PathOutsideRootError as exc:
            return _job_doc(False, errors=[exc.error], job=None)
        files = None
        if options is not None:
            files = {"options.json": json.dumps(options)}
            args += ["--options", "{job}/options.json"]
        if system is not None:
            args += ["-s", system]
        return start("import-pypsa", args, files)

    @server.tool(annotations=_JOB)
    async def osemosys_import(
        source: Annotated[str, Field(description="OSeMOSYS model: a MathProg data file, a CSV "
                                                 "folder or an Excel workbook")],
        out: Annotated[str, Field(description="The .esfexp project to write")],
        options: Annotated[Optional[dict[str, Any]], Field(
            description="Import options, one per friction point (the \"options\" of "
                        "osemosys_inspect; a key left out keeps its starting value)")] = None,
        system: Annotated[Optional[str], Field(
            description="Name of the project's system when all regions are one")] = None,
    ) -> dict[str, Any]:
        """Import an OSeMOSYS model's electricity system as an ESFEX project, as a job:
        its document lists every element left out or approximated and the --years to run
        it with (esfex.import-osemosys/1)."""
        try:
            args = ["import", "osemosys", path(source, "source"), "-o", path(out, "out"),
                    "--json"]
            options = dict(options) if options is not None else None
            for key in _OSEMOSYS_FILE_OPTIONS:
                if options and options.get(key):
                    options[key] = path(options[key], key)
        except PathOutsideRootError as exc:
            return _job_doc(False, errors=[exc.error], job=None)
        files = None
        if options is not None:
            files = {"options.json": json.dumps(options)}
            args += ["--options", "{job}/options.json"]
        if system is not None:
            args += ["-s", system]
        return start("import-osemosys", args, files)

    @server.tool(annotations=_READ)
    async def job_status(
        job_id: Annotated[str, Field(description="The job's id")],
        log_lines: Annotated[int, Field(description="How many of the log's last lines")] = 30,
    ) -> dict[str, Any]:
        """A job's state (running, finished, failed, cancelled), elapsed time, the log's last
        lines and, once it ended, the command's document in "result" (schema esfex.job/1)."""
        try:
            return _job_doc(True, job=store.status(job_id, log_lines=max(0, log_lines)))
        except UnknownJobError:
            return _job_doc(False, errors=[ApiError("unknown_job", f"No job {job_id!r}.",
                                                    key="job_id", fix="See list_jobs.")], job=None)

    @server.tool(annotations=_READ)
    async def list_jobs() -> dict[str, Any]:
        """Every job of this server's first root, newest first (schema esfex.jobs/1)."""
        return envelope("jobs", True, jobs=store.list())

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True,
                                             openWorldHint=False))
    async def cancel_job(job_id: Annotated[str, Field(description="The job's id")]
                         ) -> dict[str, Any]:
        """Stop a running job (a termination request, then a kill after 10 s). A myopic run
        stopped this way can be continued with run(resume=True)."""
        try:
            job = await anyio.to_thread.run_sync(store.cancel, job_id)
        except UnknownJobError:
            return _job_doc(False, errors=[ApiError("unknown_job", f"No job {job_id!r}.",
                                                    key="job_id", fix="See list_jobs.")], job=None)
        return _job_doc(True, job=job)

    return server


def serve(roots: Roots) -> None:
    """Serve over stdio until the client closes the connection."""
    build_server(roots).run("stdio")


__all__ = ["INSTRUCTIONS", "build_server", "serve"]
