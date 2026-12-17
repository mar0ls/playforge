"""Tests for core/lint.py — ansible-lint output parsing and the subprocess guards.

The real ansible-lint binary is slow and image-only, so the subprocess is mocked:
what matters here is that we scan its stdout for the JSON array, normalise each
issue into the shape the Monaco editor consumes, and fail soft when the tool is
missing, times out, or the path is bogus.
"""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

pytest.importorskip("ansible")  # lint imports runner -> ansible; skip in a bare venv

from app.core import lint, sandbox


def test_normalize_maps_severity_and_positions():
    raw = {
        "check_name": "no-changed-when",
        "severity": "major",
        "description": "  Commands should not change things.  ",
        "location": {"positions": {"begin": {"line": 7, "column": 3},
                                   "end": {"line": 7, "column": 25}}},
        "url": "https://example/rule",
    }
    out = lint._normalize(raw)
    assert out["rule"] == "no-changed-when"
    assert out["monaco_severity"] == "error"       # major -> error
    assert out["line"] == 7 and out["column"] == 3
    assert out["end_line"] == 7 and out["end_column"] == 25
    assert out["description"] == "Commands should not change things."


def test_normalize_defaults_when_fields_absent():
    out = lint._normalize({})
    assert out["rule"] == "unknown"
    assert out["monaco_severity"] == "info"        # unknown severity -> info
    assert out["line"] == 1 and out["column"] == 1
    assert out["end_column"] == out["column"] + 20  # synthesised span


def _fake_proc(stdout="", stderr="", rc=0):
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


def test_lint_file_parses_the_json_array(tmp_path, monkeypatch):
    f = tmp_path / "play.yml"
    f.write_text("---\n- hosts: all\n  tasks: []\n")
    payload = '[{"check_name":"risky-shell-pipe","severity":"minor",' \
              '"location":{"positions":{"begin":{"line":2,"column":1}}}}]'
    monkeypatch.setattr(lint, "_sandboxed",
                        lambda *a, **k: _fake_proc(stdout="noise\n" + payload + "\ntrailing", rc=2))
    res = lint.lint_file(tmp_path, "play.yml")
    assert res["rc"] == 2
    assert len(res["issues"]) == 1
    assert res["issues"][0]["rule"] == "risky-shell-pipe"
    assert res["issues"][0]["monaco_severity"] == "warning"   # minor -> warning


def test_lint_file_rejects_path_escape(tmp_path):
    with pytest.raises(ValueError):
        lint.lint_file(tmp_path, "../../etc/hosts")


def test_lint_file_on_a_non_file_is_soft(tmp_path):
    res = lint.lint_file(tmp_path, "does-not-exist.yml")
    assert res["rc"] == 0 and res["issues"] == [] and "not a file" in res["error"]


def test_lint_file_handles_missing_binary(tmp_path, monkeypatch):
    f = tmp_path / "p.yml"
    f.write_text("---\n")
    def _boom(*a, **k):
        raise FileNotFoundError
    monkeypatch.setattr(lint, "_sandboxed", _boom)
    res = lint.lint_file(tmp_path, "p.yml")
    assert res["rc"] == -1 and "not installed" in res["error"]


def test_lint_file_handles_timeout(tmp_path, monkeypatch):
    f = tmp_path / "p.yml"
    f.write_text("---\n")
    def _slow(*a, **k):
        raise subprocess.TimeoutExpired(cmd="ansible-lint", timeout=60)
    monkeypatch.setattr(lint, "_sandboxed", _slow)
    res = lint.lint_file(tmp_path, "p.yml")
    assert res["rc"] == -1 and "timed out" in res["error"]


# --- the sandbox, for real ---------------------------------------------------

needs_landlock = pytest.mark.skipif(sandbox.abi_version() < 1, reason="needs Linux Landlock")


@needs_landlock
def test_code_run_by_lint_cannot_reach_data_secrets_or_the_network(tmp_path, monkeypatch):
    project, outside = tmp_path / "project", tmp_path / "data"
    project.mkdir()
    outside.mkdir()
    (outside / "master.key").write_text("TOPSECRET")
    monkeypatch.setenv("ANSIBLE_GUI_MASTER_KEY", "ENVSECRET")
    probe = f"""
import os, socket
def attempt(f):
    try:
        f()
        return "allowed"
    except OSError:
        return "denied"
print("read", attempt(lambda: open({str(outside / 'master.key')!r}).read()))
print("write", attempt(lambda: open({str(outside / 'new')!r}, "w")))
print("project-write", attempt(lambda: open({str(project / "planted")!r}, "w")))
print("parent-env", attempt(lambda: open(f"/proc/{os.getpid()}/environ", "rb").read()))
print("env", os.environ.get("ANSIBLE_GUI_MASTER_KEY"))
if {sandbox.abi_version()} >= 4:
    print("tcp", attempt(lambda: socket.create_connection(("127.0.0.1", 1), timeout=1)))
"""
    res = lint._sandboxed(project, lambda _: [sys.executable, "-c", probe], timeout=30)
    out = dict(line.split(" ", 1) for line in res.stdout.splitlines())

    assert res.returncode == 0, res.stderr
    assert out["read"] == out["write"] == out["project-write"] == "denied"
    assert not (project / "planted").exists()
    assert out["parent-env"] == "denied"
    assert out["env"] == "None"
    assert out.get("tcp", "denied") == "denied"


@needs_landlock
def test_real_ansible_lint_still_reports_inside_the_sandbox(tmp_path):
    (tmp_path / "play.yml").write_text(
        "---\n- hosts: all\n  tasks:\n    - shell: echo hi\n")
    res = lint.lint_file(tmp_path, "play.yml")
    assert res["issues"], res


def test_lint_is_refused_when_the_host_cannot_sandbox(tmp_path, monkeypatch):
    (tmp_path / "p.yml").write_text("---\n")
    monkeypatch.setattr(lint, "_sandboxed",
                        lambda *a, **k: _fake_proc(rc=sandbox.UNAVAILABLE_EXIT))
    res = lint.lint_file(tmp_path, "p.yml")
    assert res["rc"] == -1 and "sandbox" in res["error"]


def test_a_crashed_linter_is_not_reported_as_a_clean_file(tmp_path, monkeypatch):
    (tmp_path / "p.yml").write_text("---\n")
    monkeypatch.setattr(lint, "_sandboxed",
                        lambda *a, **k: _fake_proc(stderr="Traceback\nBoom: broke", rc=1))
    assert "Boom: broke" in lint.lint_file(tmp_path, "p.yml")["error"]


def test_a_project_that_cannot_be_copied_is_reported(tmp_path, monkeypatch):
    (tmp_path / "p.yml").write_text("---\n")
    def _boom(*a, **k):
        raise OSError("socket in the way")
    monkeypatch.setattr(lint, "_sandboxed", _boom)
    assert "socket in the way" in lint.lint_file(tmp_path, "p.yml")["error"]
