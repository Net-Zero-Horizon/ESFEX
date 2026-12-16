"""Jobs: an ``esfex <command> --json`` run in its own process.

A run or a Grid Builder step can take minutes to hours, longer than a client
waits for one tool call, so the server starts it and returns at once; the
agent asks for its state until it ends. Each job has a folder
(``<root>/.esfex-mcp/jobs/<id>/``) with ``job.json`` (the command, the
process, when it started and ended), ``result.json`` (what the command
prints on stdout: one JSON document, at the end) and ``log.txt`` (its
stderr: progress, log lines, the solver). A job runs in its own session, so
it outlives the server: a server started later lists it from its folder.
"""

from __future__ import annotations

import json
import os
import secrets
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

STATES = ("running", "finished", "failed", "cancelled")


class UnknownJobError(KeyError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _seconds(start: str, end: Optional[str]) -> float:
    t0 = datetime.fromisoformat(start)
    t1 = datetime.fromisoformat(end) if end else datetime.now(timezone.utc)
    return round((t1 - t0).total_seconds(), 1)


def pid_alive(pid: int) -> bool:
    """Whether a process with this id exists (any user's, any state but gone)."""
    if pid <= 0:
        return False
    if os.name == "nt":  # pragma: no cover - Windows
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def tail(path: Path, lines: int) -> list[str]:
    """The last *lines* lines of a text file (empty when there is none)."""
    if lines <= 0 or not path.exists():
        return []
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - 64 * 1024))
        text = f.read().decode("utf-8", errors="replace")
    return text.splitlines()[-lines:]


class JobStore:
    """The jobs of one folder."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self._procs: dict[str, subprocess.Popen] = {}

    def _dir(self, job_id: str) -> Path:
        d = self.folder / job_id
        if not job_id or "/" in job_id or "\\" in job_id or not (d / "job.json").exists():
            raise UnknownJobError(job_id)
        return d

    def _read(self, job_id: str) -> dict:
        return json.loads((self._dir(job_id) / "job.json").read_text(encoding="utf-8"))

    def _write(self, job: dict) -> None:
        path = self.folder / job["id"] / "job.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(job, indent=2), encoding="utf-8")
        tmp.replace(path)

    def start(self, kind: str, args: list[str], cwd: Path,
              files: Optional[dict[str, str]] = None,
              program: Optional[list[str]] = None) -> dict:
        """Start ``esfex <args>`` (with ``--json`` among them) and return its job.

        *files* are written into the job's folder first (name -> text); an
        argument ``{job}/name`` refers to one of them. *program* replaces
        ``python -m esfex`` (tests).
        """
        job_id = f"{kind}-{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
        d = self.folder / job_id
        d.mkdir(parents=True)
        for name, text in (files or {}).items():
            (d / name).write_text(text, encoding="utf-8")
        args = [a.replace("{job}", str(d)) for a in args]
        argv = [*(program or [sys.executable, "-m", "esfex"]), *args]
        out = open(d / "result.json", "wb")
        err = open(d / "log.txt", "wb")
        try:
            kw: dict = {}
            if os.name == "nt":  # pragma: no cover - Windows
                kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                kw["start_new_session"] = True
            proc = subprocess.Popen(argv, cwd=str(cwd), stdin=subprocess.DEVNULL,
                                    stdout=out, stderr=err, **kw)
        finally:
            out.close()
            err.close()
        self._procs[job_id] = proc
        job = {"id": job_id, "kind": kind, "command": "esfex " + " ".join(args),
               "argv": argv, "cwd": str(cwd), "pid": proc.pid, "started": _now(),
               "finished": None, "returncode": None, "cancelled": False}
        self._write(job)
        return self.status(job_id)

    def _refresh(self, job: dict) -> dict:
        """Record the end of a job whose process has ended."""
        if job["finished"] is not None:
            return job
        proc = self._procs.get(job["id"])
        if proc is not None:
            code = proc.poll()
            if code is None:
                return job
            job["returncode"] = code
        elif pid_alive(job["pid"]):
            return job
        job["finished"] = _now()
        self._write(job)
        self._procs.pop(job["id"], None)
        return job

    def status(self, job_id: str, log_lines: int = 30) -> dict:
        """The job's state, its log's last lines and, once it ended, its document."""
        job = self._refresh(self._read(job_id))
        d = self.folder / job_id
        result = None
        if job["finished"] is not None:
            try:
                result = json.loads((d / "result.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                result = None
        if job["finished"] is None:
            state = "running"
        elif job["cancelled"]:
            state = "cancelled"
        elif isinstance(result, dict):
            state = "finished"
        else:
            state = "failed"
        return {
            "id": job["id"], "kind": job["kind"], "command": job["command"], "state": state,
            "started": job["started"], "finished": job["finished"],
            "elapsed_s": _seconds(job["started"], job["finished"]),
            "returncode": job["returncode"], "result": result,
            "log_tail": tail(d / "log.txt", log_lines),
            "log_file": str(d / "log.txt"), "result_file": str(d / "result.json"),
        }

    def list(self) -> list[dict]:
        """Every job of the folder, newest first, without documents or logs."""
        if not self.folder.is_dir():
            return []
        jobs = []
        for d in self.folder.iterdir():
            if (d / "job.json").exists():
                s = self.status(d.name, log_lines=0)
                ok = s["result"].get("ok") if isinstance(s["result"], dict) else None
                jobs.append({k: s[k] for k in ("id", "kind", "command", "state", "started",
                                               "finished", "elapsed_s")} | {"ok": ok})
        return sorted(jobs, key=lambda j: j["started"], reverse=True)

    def cancel(self, job_id: str, grace_s: float = 10.0) -> dict:
        """Stop a running job: a termination request, then a kill after *grace_s*."""
        job = self._refresh(self._read(job_id))
        if job["finished"] is not None:
            return self.status(job_id)
        job["cancelled"] = True
        self._write(job)
        self._signal(job, kill=False)
        deadline = time.monotonic() + grace_s
        while time.monotonic() < deadline:
            if self._refresh(self._read(job_id))["finished"] is not None:
                return self.status(job_id)
            time.sleep(0.2)
        self._signal(job, kill=True)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if self._refresh(self._read(job_id))["finished"] is not None:
                break
            time.sleep(0.2)
        return self.status(job_id)

    def _signal(self, job: dict, kill: bool) -> None:
        proc = self._procs.get(job["id"])
        try:
            if os.name == "nt":  # pragma: no cover - Windows
                if proc is not None:
                    proc.kill() if kill else proc.terminate()
                else:
                    os.kill(job["pid"], signal.SIGTERM)
            else:
                # The job leads its own session: its group is its pid.
                os.killpg(job["pid"], signal.SIGKILL if kill else signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
