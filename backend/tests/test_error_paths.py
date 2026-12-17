"""Failure paths: what the API says when the model server, git or the host misbehaves,
and the plumbing around run limits and the sandbox launcher."""
from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

import anthropic
import httpx
import pytest
from starlette.testclient import TestClient

from app.core import ai, limits, runner, sandbox, storage, users
from app.core.ai import openai_compat
from app.main import app
from tests.conftest import sign_in


@pytest.fixture
def client(admin_cookie):
    with TestClient(app) as c:
        sign_in(c, admin_cookie)
        yield c


@pytest.fixture
def project_id(client):
    pid = client.post("/api/projects", json={"name": "errors"}).json()["id"]
    yield pid
    client.delete(f"/api/projects/{pid}")


def _down(*_a, **_k):
    raise httpx.ConnectError("refused", request=httpx.Request("POST", "http://model:8000/v1"))


async def _off():
    return False


async def _on():
    return True


# --- model endpoints: not configured, and the server failing ----------------

CALLS = [
    ("post", "/api/ai/generate-playbook", {"description": "x"}),
    ("post", "/api/ai/chat", {"messages": [{"role": "user", "content": "hi"}]}),
    ("post", "/api/ai/chat/stream", {"messages": [{"role": "user", "content": "hi"}]}),
    ("post", "/api/ai/agent", {"project_id": "p", "goal": "x"}),
    ("post", "/api/ai/narrate-plan", {"changes": []}),
    ("post", "/api/ai/suggest-fix", {"project_id": "p", "failure": {}}),
    ("post", "/api/ai/explain-failure", {"failure": {}}),
]


@pytest.mark.parametrize("method, path, body", CALLS)
def test_every_ai_endpoint_says_so_when_no_provider_is_configured(client, monkeypatch, method, path, body):
    monkeypatch.setattr(ai, "ai_enabled", _off)
    r = getattr(client, method)(path, json=body)
    assert r.status_code == 503
    assert "not configured" in r.json()["detail"]


@pytest.mark.parametrize("path, body, target", [
    ("/api/ai/generate-playbook", {"description": "x"}, "generate_playbook"),
    ("/api/ai/chat", {"messages": []}, "chat"),
    ("/api/ai/narrate-plan", {"changes": []}, "narrate_plan"),
    ("/api/ai/suggest-fix", {"project_id": "p", "failure": {}}, "suggest_fix"),
    ("/api/ai/explain-failure", {"failure": {}}, "explain_failure"),
])
def test_a_dead_model_server_is_a_502_with_an_explanation(client, monkeypatch, path, body, target):
    monkeypatch.setattr(ai, "ai_enabled", _on)

    async def failing(*_a, **_k):
        raise httpx.ConnectError("refused", request=httpx.Request("POST", "http://model:8000/v1"))

    monkeypatch.setattr(ai, target, failing)
    r = client.post(path, json=body)
    assert r.status_code == 502
    assert "Cannot reach the model server" in r.json()["detail"]


def test_the_agent_reports_a_dead_model_server(client, monkeypatch, project_id):
    monkeypatch.setattr(ai, "ai_enabled", _on)
    monkeypatch.setattr(ai, "run_project_agent", lambda *a, **k: _raise())
    r = client.post("/api/ai/agent", json={"project_id": project_id, "goal": "x"})
    assert r.status_code == 502


async def _raise():
    raise httpx.ConnectError("refused", request=httpx.Request("POST", "http://model:8000/v1"))


def test_a_stream_that_fails_ends_with_an_error_event(client, monkeypatch):
    monkeypatch.setattr(ai, "ai_enabled", _on)

    async def broken(*_a, **_k):
        raise httpx.ConnectError("refused", request=httpx.Request("POST", "http://model:8000/v1"))
        yield  # pragma: no cover

    monkeypatch.setattr(ai, "chat_stream", broken)
    r = client.post("/api/ai/chat/stream", json={"messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200
    assert '"type": "error"' in r.text and "Cannot reach" in r.text


def test_listing_models_from_a_dead_server_is_a_502(client, monkeypatch):
    monkeypatch.setattr(ai, "probe_ollama", _down)
    r = client.post("/api/ai/probe", json={"provider": "ollama", "url": "http://ollama:11434"})
    assert r.status_code == 502


def test_a_runbook_needs_a_provider_and_reports_its_failures(client, monkeypatch, project_id):
    monkeypatch.setattr(ai, "ai_enabled", _off)
    assert client.post(f"/api/projects/{project_id}/runbook").status_code == 503

    async def failing(*_a, **_k):
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(ai, "ai_enabled", _on)
    monkeypatch.setattr(ai, "generate_runbook", failing)
    r = client.post(f"/api/projects/{project_id}/runbook")
    assert r.status_code == 502 and "did not answer in time" in r.json()["detail"]


def test_the_error_texts_name_what_to_check():
    request = httpx.Request("POST", "http://127.0.0.1:8000/v1")
    assert "did not answer" in openai_compat.describe_error(httpx.ReadTimeout("t"))[1]
    assert "host.docker.internal" in openai_compat.describe_error(
        httpx.ConnectError("x", request=request))[1]
    assert openai_compat.describe_error(
        httpx.ConnectError("x"))[1].startswith("Cannot reach the model server at the configured URL")
    assert "Anthropic API error" in openai_compat.describe_error(
        anthropic.APIError("boom", request=request, body=None))[1]
    assert openai_compat.describe_error(ValueError("odd")) == (500, "odd")


def test_the_servers_own_words_are_reported_in_every_shape():
    def reply(text):
        return httpx.Response(400, content=text.encode(), request=httpx.Request("POST", "http://m/v1"))

    assert openai_compat.server_message(reply('{"error": "plain"}')) == "plain"
    assert openai_compat.server_message(reply('{"detail": "d"}')) == "d"
    assert openai_compat.server_message(reply('{"error": {"message": "m"}}')) == "m"
    assert openai_compat.server_message(reply("not json")) == "not json"
    unread = httpx.Response(400, request=httpx.Request("POST", "http://m/v1"),
                            stream=httpx.ByteStream(b"x"))
    assert openai_compat.server_message(unread) == ""


def test_a_system_prompt_alone_becomes_a_user_turn():
    merged = openai_compat._merge_into_user_turns([{"role": "system", "content": "be brief"}])
    assert merged == [{"role": "user", "content": "be brief"}]


# --- git import and local paths ----------------------------------------------

def test_clone_credentials_are_encoded_and_never_echoed(client, monkeypatch):
    from git import GitCommandError

    from app.api import projects as projects_api

    seen = {}

    def fail(url, *_a, **_k):
        seen["url"] = url
        raise GitCommandError("clone", 128, stderr=f"could not read from {url}")

    monkeypatch.setattr(projects_api.Repo, "clone_from", fail)
    r = client.post("/api/projects/import-git", json={
        "url": "https://git.example/r.git", "username": "me@corp", "token": "s/ecret#1"})
    assert r.status_code == 400
    assert seen["url"] == "https://me%40corp:s%2Fecret%231@git.example/r.git"
    assert "ecret" not in r.json()["detail"]


def test_an_inventory_file_that_is_a_link_out_is_not_written(client, project_id, tmp_path):
    root = storage.paths_for(project_id).root
    outside = tmp_path / "hosts"
    outside.write_text("[web]\n")
    (root / "inventories" / "link").symlink_to(outside)
    r = client.post(f"/api/projects/{project_id}/inventory/host",
                    json={"inventory_path": "inventories/link", "name": "h1", "group": "web"})
    assert r.status_code == 400
    assert outside.read_text() == "[web]\n"


def test_adhoc_with_an_inventory_outside_the_project_is_a_400(client, project_id):
    r = client.post("/api/runs/adhoc", json={"project_id": project_id, "inventory": "/etc/hostname"})
    assert r.status_code == 400


# --- sign-in edges -----------------------------------------------------------

def test_a_viewer_cannot_open_the_run_socket(clean_users):
    import asyncio as aio

    from app.core import auth
    from app.models.db import init_db

    async def make():
        await init_db()
        viewer = await users.create("watcher", "Watcher-pass-1", users.VIEWER)
        return auth.issue_token(viewer.id, viewer.session_version)

    token = aio.run(make())
    from starlette.websockets import WebSocketDisconnect

    with TestClient(app) as c:
        sign_in(c, token)
        with pytest.raises(WebSocketDisconnect) as e:
            with c.websocket_connect("/api/runs/ws") as ws:
                ws.receive_json()
    assert e.value.code == 4403


def test_login_locks_out_after_repeated_failures(admin_cookie):
    from app.core import auth

    auth.reset_throttle()
    try:
        with TestClient(app) as c:
            def attempt(password):
                c.cookies.delete("agui_csrf")     # a form post carries no token here
                return c.post("/login", data={"username": "admin", "password": password})

            statuses = [attempt("wrong").status_code for _ in range(5)]
            assert statuses[:4] == [401] * 4 and statuses[4] == 429
            r = attempt("Test-admin1-longer-pw")
            assert r.status_code == 429 and "Retry-After" in r.headers
    finally:
        auth.reset_throttle()


def test_login_with_no_accounts_leads_to_setup(clean_users):
    with TestClient(app) as c:
        r = c.post("/login", data={"username": "a", "password": "b"}, follow_redirects=False)
        assert r.headers["location"] == "/setup"


async def test_setup_creates_the_first_admin_and_signs_in(clean_users):
    from app.core import bootstrap

    try:
        with TestClient(app) as c:
            token = bootstrap.setup_token()        # issued by the app's own startup
            assert token
            weak = c.post("/setup", data={"token": token, "username": "admin", "password": "abc"})
            assert weak.status_code == 400
            c.cookies.delete("agui_csrf")
            ok = c.post("/setup", data={"token": token, "username": "admin",
                                        "password": "First-admin-pass1"}, follow_redirects=False)
            assert ok.status_code == 303
            assert c.get("/api/users").status_code == 200
        assert bootstrap.setup_token() is None
    finally:
        bootstrap.clear_setup_token()


async def test_ending_sessions_of_a_missing_account_is_harmless():
    await users.end_sessions(987654)


# --- run limits and the runner's wrappers ------------------------------------

def test_a_bad_limit_setting_falls_back_to_the_default(monkeypatch):
    monkeypatch.setenv("ANSIBLE_GUI_MAX_PARALLEL_RUNS", "many")
    assert limits.max_parallel_runs() == limits.DEFAULT_MAX_PARALLEL


def _free_the_slot_soon():
    threading.Timer(0.4, limits.release).start()


async def test_a_queued_run_starts_when_a_slot_frees(monkeypatch):
    monkeypatch.setenv("ANSIBLE_GUI_MAX_PARALLEL_RUNS", "1")
    assert limits.try_acquire()
    _free_the_slot_soon()
    assert await limits.acquire() is True
    limits.release()


def test_a_blocked_thread_waits_for_a_slot(monkeypatch):
    monkeypatch.setenv("ANSIBLE_GUI_MAX_PARALLEL_RUNS", "1")
    assert limits.try_acquire()
    _free_the_slot_soon()
    started = time.time()
    limits.acquire_blocking()
    assert time.time() - started >= 0.3
    limits.release()


@pytest.fixture
def local_project():
    paths = storage.create_project("wrappers")
    yield paths.project_id
    storage.delete_project(paths.project_id)


def _fake_runner(monkeypatch, status="successful", calls=None):
    def run(**kwargs):
        if calls is not None:
            calls.append(kwargs)
        return SimpleNamespace(status=status, rc=0, stats={})

    monkeypatch.setattr(runner.ansible_runner, "run", run, raising=False)


def test_a_timeout_adds_an_explanation_and_other_statuses_do_not():
    assert runner._with_timeout_note("successful", []) == []
    note = runner._with_timeout_note("timeout", [])
    assert "minute limit" in note[0]["result"]["msg"]


async def test_a_run_cancelled_while_queued_never_starts(monkeypatch, local_project):
    async def never(_cancelled=lambda: False):
        return False

    monkeypatch.setattr(limits, "acquire", never)
    started = []
    _fake_runner(monkeypatch, calls=started)
    result = await runner.run_playbook(
        runner.RunRequest(project_id=local_project, playbook="playbooks/site.yml"))
    assert result.status == "canceled" and not started


def test_the_agents_synchronous_run_takes_and_returns_a_slot(monkeypatch, local_project):
    monkeypatch.setenv("ANSIBLE_GUI_MAX_PARALLEL_RUNS", "1")
    _fake_runner(monkeypatch)
    result = runner.run_playbook_sync(
        runner.RunRequest(project_id=local_project, playbook="playbooks/site.yml"))
    assert result.status == "successful"
    assert limits.try_acquire()
    limits.release()


def test_a_failing_synchronous_run_still_returns_its_slot(monkeypatch, local_project):
    monkeypatch.setenv("ANSIBLE_GUI_MAX_PARALLEL_RUNS", "1")

    def boom(**_k):
        raise RuntimeError("runner exploded")

    monkeypatch.setattr(runner.ansible_runner, "run", boom, raising=False)
    result = runner.run_playbook_sync(
        runner.RunRequest(project_id=local_project, playbook="playbooks/site.yml"))
    assert result.status == "failed"
    assert limits.try_acquire()
    limits.release()


async def test_adhoc_passes_credentials_and_the_timeout_to_the_runner(monkeypatch, local_project):
    calls: list[dict] = []
    _fake_runner(monkeypatch, status="timeout", calls=calls)
    result = await runner.run_adhoc(
        local_project, "all", "ping", inventory="inventories/production",
        ssh_key_content="KEY", become_password_content="s3 cret")
    kwargs = calls[0]
    assert kwargs["ssh_key"] == "KEY" and kwargs["timeout"] == 3600
    assert kwargs["cmdline"].startswith("--become-password-file ")
    assert kwargs["inventory"].endswith("inventories/production")
    assert result.failures and "limit" in result.failures[0]["result"]["msg"]


async def test_adhoc_refuses_an_inventory_outside_the_project(local_project):
    with pytest.raises(storage.StorageError):
        await runner.run_adhoc(local_project, "all", "ping", inventory="/etc/hostname")


# --- a schedule whose template belongs elsewhere -----------------------------

async def test_a_schedule_cannot_run_another_projects_template(monkeypatch):
    from app.core import scheduler
    from app.models.db import Project, Run, RunTemplate, Schedule, SessionLocal, init_db

    await init_db()
    from app.core.config import settings
    for name in ("sched-a", "sched-b"):
        (settings.projects_dir / name).mkdir(parents=True, exist_ok=True)
    async with SessionLocal() as s:
        for name in ("sched-a", "sched-b"):
            if await s.get(Project, name) is None:
                s.add(Project(id=name, name=name))
        tpl = RunTemplate(project_id="sched-b", name="t", playbook="site.yml")
        s.add(tpl)
        await s.commit()
        await s.refresh(tpl)
        sched = Schedule(project_id="sched-a", name="mixed", template_id=tpl.id,
                         cron_expr="0 2 * * *", enabled=True)
        s.add(sched)
        await s.commit()
        await s.refresh(sched)

    ran = []

    async def fake(req):
        ran.append(req)

    monkeypatch.setattr(scheduler, "run_playbook", fake)
    await scheduler._fire(sched.id)

    assert not ran
    async with SessionLocal() as s:
        run = await s.get(Run, (await s.get(Schedule, sched.id)).last_run_id)
        assert run.status == "failed" and "another project" in run.failures_json


# --- the sandbox launcher, without applying it to this process ----------------

def test_rights_grow_with_the_kernel_abi():
    assert sandbox._fs_rights(1) == (1 << 13) - 1
    assert sandbox._fs_rights(3) > sandbox._fs_rights(1)
    assert sandbox._fs_rights(5) == (1 << 16) - 1


def test_no_landlock_means_no_sandbox(monkeypatch):
    monkeypatch.setattr(sandbox, "abi_version", lambda: 0)
    with pytest.raises(OSError):
        sandbox.restrict([], [])


def test_the_launcher_applies_the_rules_and_then_runs_the_command(monkeypatch):
    applied, executed = {}, {}
    monkeypatch.setattr(sandbox, "restrict", lambda ro, rw: applied.update(ro=ro, rw=rw))
    monkeypatch.setattr(sandbox.os, "execvp", lambda cmd, argv: executed.update(cmd=cmd, argv=argv))
    sandbox.main(["--ro", "/usr", "--rw", "/tmp/x", "--ro", "/etc", "--", "ansible-lint", "-x"])
    assert applied == {"ro": ["/usr", "/etc"], "rw": ["/tmp/x"]}
    assert executed == {"cmd": "ansible-lint", "argv": ["ansible-lint", "-x"]}


def test_the_launcher_refuses_to_run_without_a_sandbox(monkeypatch, capsys):
    def refuse(*_a):
        raise OSError("no landlock")

    monkeypatch.setattr(sandbox, "restrict", refuse)
    ran = []
    monkeypatch.setattr(sandbox.os, "execvp", lambda *a: ran.append(a))
    assert sandbox.main(["--", "ansible-lint"]) == sandbox.UNAVAILABLE_EXIT
    assert not ran and "sandbox unavailable" in capsys.readouterr().err
