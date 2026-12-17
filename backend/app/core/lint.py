"""Run ansible-lint on a single file inside a project and parse its JSON output.

ansible-lint emits a JSON array followed by a human-readable rule summary, so we
scan stdout for the first line that parses as a JSON array. We also pass the
project envvars (ANSIBLE_CONFIG, ANSIBLE_ROLES_PATH) so lint sees the same role
resolution that the runner does.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from app.core import sandbox
from app.core.runner import _project_envvars

# What ansible-lint may read besides the project. The data directory and /proc of
# other processes are deliberately not reachable.
_SYSTEM_PATHS = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc", "/opt", "/proc",
                 "/dev/urandom", "/dev/random", "/dev/zero",
                 "/sys/fs/cgroup", "/sys/devices/system/cpu")
# The app's own environment holds the master key, password and API keys, so the
# child gets only these names.
_ENV_PASSTHROUGH = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "ANSIBLE_COLLECTIONS_PATH")


def _sandboxed(project_root: Path, command_for, timeout: int) -> subprocess.CompletedProcess:
    """Run a command over a throwaway copy of the project, with a throwaway HOME.

    A copy rather than a read-only rule on the project itself: Landlock does not
    work on every filesystem /data can be mounted from (Docker Desktop's macOS
    bind mounts refuse even the allowed reads). The container's /tmp always does.
    `command_for(copy_root)` builds the argv.
    """
    with tempfile.TemporaryDirectory(prefix="lint-") as scratch:
        copy = Path(scratch).resolve() / "project"
        shutil.copytree(project_root, copy, symlinks=True, ignore=shutil.ignore_patterns(".git"))
        project_root, command = copy, command_for(copy)
        env = {k: os.environ[k] for k in _ENV_PASSTHROUGH if k in os.environ}
        env.update(_project_envvars(project_root))
        env.update(HOME=scratch, TMPDIR=scratch, XDG_CACHE_HOME=scratch,
                   ANSIBLE_HOME=f"{scratch}/ansible", ANSIBLE_LOCAL_TEMP=f"{scratch}/tmp")
        argv = [sys.executable, "-I", sandbox.__file__]
        for path in (*_SYSTEM_PATHS, sys.prefix, sys.base_prefix):
            argv += ["--ro", path]
        for path in (scratch, "/dev/null", "/dev/shm"):
            argv += ["--rw", path]
        # Its own process group, so anything a plugin leaves running is killed too.
        proc = subprocess.Popen(
            [*argv, "--", *command], cwd=str(project_root), env=env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        )
        try:
            out, err = proc.communicate(timeout=timeout)
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        return subprocess.CompletedProcess(command, proc.returncode, out, err)


def lint_file(project_root: Path, file_rel: str) -> dict:
    target = (project_root / file_rel).resolve()
    try:
        target.relative_to(project_root.resolve())
    except ValueError as exc:
        raise ValueError(f"path escapes project: {file_rel}") from exc
    if not target.is_file():
        return {"file": file_rel, "rc": 0, "issues": [], "error": "not a file"}

    try:
        relative = target.relative_to(project_root.resolve())
        proc = _sandboxed(
            project_root,
            lambda root: ["ansible-lint", "--format=json", "--nocolor",
                          "--project-dir", str(root), str(root / relative)],
            timeout=60)
    except subprocess.TimeoutExpired:
        return {"file": file_rel, "rc": -1, "issues": [], "error": "lint timed out after 60s"}
    except FileNotFoundError:
        return {"file": file_rel, "rc": -1, "issues": [], "error": "ansible-lint is not installed"}
    except OSError as e:      # copying the project: a socket, a file we can't read
        return {"file": file_rel, "rc": -1, "issues": [], "error": f"could not prepare lint: {e}"}

    if proc.returncode == sandbox.UNAVAILABLE_EXIT:
        return {"file": file_rel, "rc": -1, "issues": [],
                "error": "lint is off: this host cannot sandbox it (Linux Landlock, "
                         "kernel 5.13 or newer, is required)"}

    raw_issues: list[dict] = []
    for line in (proc.stdout or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            try:
                raw_issues = json.loads(stripped)
                break
            except json.JSONDecodeError:
                continue

    # 0 is clean and 2 is "violations found". Anything else without findings means
    # the linter itself failed, which must not look like a clean file.
    if proc.returncode not in (0, 2) and not raw_issues:
        tail = (proc.stderr or "").strip().splitlines()
        return {"file": file_rel, "rc": proc.returncode, "issues": [],
                "error": f"ansible-lint failed: {tail[-1] if tail else proc.returncode}"}

    return {
        "file": file_rel,
        "rc": proc.returncode,
        "issues": [_normalize(i) for i in raw_issues if isinstance(i, dict)],
        "stderr": (proc.stderr or "")[-2000:],
    }


_SEVERITY_TO_MONACO = {
    "blocker": "error",
    "critical": "error",
    "major": "error",
    "minor": "warning",
    "info": "info",
    "warning": "warning",
}


def _normalize(raw: dict) -> dict:
    loc = raw.get("location", {}) or {}
    pos = loc.get("positions", {}) or {}
    begin = pos.get("begin") or {}
    end = pos.get("end") or {}
    begin_line = int(begin.get("line", 1) or 1)
    begin_col = int(begin.get("column", 1) or 1)
    severity = (raw.get("severity") or "info").lower()
    return {
        "rule": raw.get("check_name") or "unknown",
        "severity": severity,
        "monaco_severity": _SEVERITY_TO_MONACO.get(severity, "info"),
        "description": (raw.get("description") or "").strip(),
        "line": begin_line,
        "column": begin_col,
        "end_line": int(end.get("line", begin_line) or begin_line),
        "end_column": int(end.get("column", begin_col + 20) or begin_col + 20),
        "url": raw.get("url") or "",
    }
