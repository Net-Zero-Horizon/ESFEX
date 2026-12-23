"""ESFEX's MCP server (esfex mcp): the --json commands as tools, runs as jobs,
paths only under the server's roots.

The roots and the jobs need no MCP package; the server's tests need ``mcp``
(the ``mcp`` and ``dev`` extras) and are skipped without it.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest
import yaml

from esfex.mcp_server.jobs import JobStore, UnknownJobError
from esfex.mcp_server.paths import PathOutsideRootError, Roots

FIXTURE = Path(__file__).parent / "fixtures" / "studio_export_island.yaml"
REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _esfex_from_this_tree(monkeypatch):
    """The jobs' ``python -m esfex`` runs this tree's code."""
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(
        [str(REPO / "src")] + [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]))


def _runnable_case(folder: Path) -> Path:
    """The island fixture with a flat demand, one daily-step dispatch year."""
    data = yaml.safe_load(FIXTURE.read_text())
    sysname = next(iter(data["systems"]))
    np.savetxt(folder / "demand.csv", np.full((8760, 2), 5.0), delimiter=",")
    data["systems"][sysname]["demand_path"] = "demand.csv"
    data["simulation_mode"] = "economic_dispatch"
    data["temporal"].update(resolution_hours=24, rolling_horizon_hours=8760, overlap_hours=0)
    data["enable_primary_energy"] = False
    path = folder / "island.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    return path


def _wait(store: JobStore, job_id: str, timeout: float = 300.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = store.status(job_id)
        if job["state"] != "running":
            return job
        time.sleep(0.3)
    raise AssertionError(f"job {job_id} still running after {timeout} s")


# ── Roots ────────────────────────────────────────────────────────────────

def test_a_path_resolves_under_a_root_and_one_outside_is_refused(tmp_path):
    a, b, out = tmp_path / "a", tmp_path / "b", tmp_path / "out"
    for d in (a, b, out):
        d.mkdir()
    (a / "link").symlink_to(out)
    roots = Roots([a, b])
    assert roots.resolve("case.yaml") == a / "case.yaml"
    assert roots.resolve(b / "x" / "case.yaml") == b / "x" / "case.yaml"
    for bad in (out / "case.yaml", "../out/case.yaml", "link/case.yaml"):
        with pytest.raises(PathOutsideRootError) as exc:
            roots.resolve(bad, key="config")
        assert exc.value.error.code == "path_outside_root"
        assert exc.value.error.key == "config"


def test_a_root_must_be_a_folder(tmp_path):
    with pytest.raises(ValueError):
        Roots([tmp_path / "missing"])
    with pytest.raises(ValueError):
        Roots([])


# ── Jobs ─────────────────────────────────────────────────────────────────

def test_a_job_ends_with_its_document_and_a_later_server_sees_it(tmp_path):
    store = JobStore(tmp_path / "jobs")
    job = store.start("info", ["info", "--json"], cwd=tmp_path)
    assert job["state"] == "running" and job["command"] == "esfex info --json"
    job = _wait(store, job["id"])
    assert job["state"] == "finished" and job["returncode"] == 0
    assert job["result"]["schema"] == "esfex.info/1"
    assert [j["id"] for j in store.list()] == [job["id"]]
    assert store.list()[0]["ok"] is True
    # A server started later reads the job from its folder
    again = JobStore(tmp_path / "jobs").status(job["id"])
    assert again["state"] == "finished" and again["result"] == job["result"]


def test_a_job_that_ended_without_a_document_failed(tmp_path):
    store = JobStore(tmp_path / "jobs")
    job = _wait(store, store.start("run", ["run", "-c", "missing.yaml", "--json"],
                                   cwd=tmp_path)["id"])
    assert job["state"] == "failed" and job["result"] is None
    assert job["returncode"] == 2          # usage error: the case does not exist
    assert any("missing.yaml" in line for line in job["log_tail"])


def test_a_job_whose_process_is_gone_has_ended(tmp_path):
    """A job of an earlier server whose process ended without a document."""
    store = JobStore(tmp_path / "jobs")
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    d = tmp_path / "jobs" / "run-old"
    d.mkdir(parents=True)
    (d / "result.json").write_text("")
    (d / "log.txt").write_text("Killed\n")
    (d / "job.json").write_text(json.dumps({
        "id": "run-old", "kind": "run", "command": "esfex run", "argv": [], "cwd": str(tmp_path),
        "pid": proc.pid, "started": "2026-12-16T00:00:00+00:00", "finished": None,
        "returncode": None, "cancelled": False}))
    job = store.status("run-old")
    assert job["state"] == "failed" and job["finished"] is not None
    assert job["log_tail"] == ["Killed"]


def test_a_cancelled_job_stops(tmp_path):
    store = JobStore(tmp_path / "jobs")
    job = store.start("run", [], cwd=tmp_path,
                      program=[sys.executable, "-c", "import time; time.sleep(120)"])
    t0 = time.monotonic()
    job = store.cancel(job["id"])
    assert job["state"] == "cancelled"
    assert time.monotonic() - t0 < 10


def test_an_unknown_job_is_refused(tmp_path):
    store = JobStore(tmp_path / "jobs")
    for bad in ("nope", "../jobs", ""):
        with pytest.raises(UnknownJobError):
            store.status(bad)


def test_a_job_file_argument_names_the_job_folder(tmp_path):
    store = JobStore(tmp_path / "jobs")
    job = store.start("import-pypsa", ["--options", "{job}/options.json"], cwd=tmp_path,
                      files={"options.json": '{"a": 1}'},
                      program=[sys.executable, "-c", "import sys; print(open(sys.argv[2]).read())"])
    job = _wait(store, job["id"])
    assert job["result"] == {"a": 1}


# ── The server ───────────────────────────────────────────────────────────

def _call(server, name: str, args: dict | None = None) -> dict:
    import anyio
    from mcp import Client

    async def go():
        async with Client(server) as client:
            result = await client.call_tool(name, args or {})
            assert not result.is_error, result.content
            return result.structured_content

    return anyio.run(go)


@pytest.fixture
def server(tmp_path):
    pytest.importorskip("mcp")
    from esfex.mcp_server.server import build_server

    return build_server(Roots([tmp_path]))


def test_the_tools(server):
    import anyio
    from mcp import Client

    async def go():
        async with Client(server) as client:
            return (await client.list_tools()).tools

    tools = {t.name: t for t in anyio.run(go)}
    assert set(tools) == {
        "info", "validate", "summary", "pypsa_inspect", "osemosys_inspect", "grid_export",
        "run", "grid_fetch", "grid_build", "grid_demand", "grid_availability", "pypsa_import",
        "osemosys_import", "job_status", "list_jobs", "cancel_job"}
    for name in ("info", "validate", "summary", "pypsa_inspect", "osemosys_inspect",
                 "job_status", "list_jobs"):
        assert tools[name].annotations.read_only_hint is True
    assert tools["cancel_job"].annotations.destructive_hint is True


def test_validate_gives_the_command_s_document(server, tmp_path):
    case = _runnable_case(tmp_path)
    doc = _call(server, "validate", {"config": case.name})
    assert doc["schema"] == "esfex.validate/1" and doc["ok"] is True
    assert doc["case"]["simulation_mode"]


def test_a_path_outside_the_roots_is_refused(server):
    doc = _call(server, "validate", {"config": "/etc/hostname"})
    assert doc["schema"] == "esfex.validate/1" and doc["ok"] is False
    assert doc["errors"][0]["code"] == "path_outside_root"
    doc = _call(server, "run", {"config": "case.yaml", "output": "../elsewhere"})
    assert doc["schema"] == "esfex.job/1" and doc["job"] is None
    assert doc["errors"][0]["key"] == "output"


def test_an_osemosys_option_naming_a_file_outside_the_roots_is_refused(server):
    doc = _call(server, "osemosys_import", {"source": "model.txt", "out": "p.esfexp",
                                            "options": {"hour_map": "/etc/hostname"}})
    assert doc["schema"] == "esfex.job/1" and doc["job"] is None
    assert doc["errors"][0]["code"] == "path_outside_root"
    assert doc["errors"][0]["key"] == "hour_map"


def test_a_grid_export_is_a_job(server):
    """Packing a large project can take longer than a quick command may."""
    doc = _call(server, "grid_export", {"project": "missing", "out": "p.esfexp"})
    assert doc["schema"] == "esfex.job/1" and doc["ok"] is True
    assert doc["job"]["kind"] == "grid-export"
    job_id = doc["job"]["id"]
    deadline = time.monotonic() + 300
    while doc["job"]["state"] == "running" and time.monotonic() < deadline:
        time.sleep(0.5)
        doc = _call(server, "job_status", {"job_id": job_id})
    result = doc["job"]["result"]
    assert result["schema"] == "esfex.grid-export/1" and result["ok"] is False
    doc = _call(server, "grid_export", {"project": "p", "out": "/etc/p.esfexp"})
    assert doc["schema"] == "esfex.job/1" and doc["job"] is None
    assert doc["errors"][0]["key"] == "out"


def test_a_command_s_usage_error_is_a_document(server):
    doc = _call(server, "summary", {"results": "missing.h5"})
    assert doc["schema"] == "esfex.summary/1" and doc["ok"] is False
    assert doc["errors"][0]["code"] in ("usage", "file_not_found")


def test_a_run_is_a_job(server, tmp_path):
    case = _runnable_case(tmp_path)
    doc = _call(server, "run", {"config": case.name, "dry_run": True})
    assert doc["schema"] == "esfex.job/1" and doc["ok"] is True
    job_id = doc["job"]["id"]
    assert (tmp_path / ".esfex-mcp" / "jobs" / job_id / "job.json").exists()
    deadline = time.monotonic() + 300
    while doc["job"]["state"] == "running" and time.monotonic() < deadline:
        time.sleep(0.5)
        doc = _call(server, "job_status", {"job_id": job_id})
    assert doc["job"]["state"] == "finished"
    assert doc["job"]["result"]["schema"] == "esfex.run/1"
    assert doc["job"]["result"]["status"] == "dry_run"
    jobs = _call(server, "list_jobs")["jobs"]
    assert [j["id"] for j in jobs] == [job_id]
    assert _call(server, "job_status", {"job_id": "nope"})["errors"][0]["code"] == "unknown_job"


@pytest.mark.julia
def test_a_run_job_and_its_summary(server, tmp_path):
    """A real run (Julia, HiGHS) through the server, then its summary."""
    case = _runnable_case(tmp_path)
    doc = _call(server, "run", {"config": case.name, "years": 1})
    job_id = doc["job"]["id"]
    deadline = time.monotonic() + 1200
    while doc["job"]["state"] == "running" and time.monotonic() < deadline:
        time.sleep(2)
        doc = _call(server, "job_status", {"job_id": job_id, "log_lines": 5})
    run = doc["job"]["result"]
    assert run["status"] == "complete", doc["job"]["log_tail"]
    assert Path(run["output_file"]).parent == tmp_path / "results"
    s = _call(server, "summary", {"results": run["output_file"], "sections": ["costs", "re"]})
    assert s["schema"] == "esfex.summary/1" and s["ok"] is True
    assert s["years"][0]["costs"]["total"] > 0


# ── esfex mcp ────────────────────────────────────────────────────────────

def test_esfex_mcp_says_how_to_install_the_package(monkeypatch):
    from typer.testing import CliRunner

    from esfex.cli import app

    monkeypatch.setitem(sys.modules, "mcp", None)      # as if mcp were not installed
    result = CliRunner().invoke(app, ["mcp"])
    assert result.exit_code == 1
    assert 'pip install "esfex[mcp]"' in result.output
