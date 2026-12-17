"""Password rules, session revocation, run paths and run limits."""
from __future__ import annotations

import shlex

import pytest
from starlette.testclient import TestClient

from app.core import limits, runner, storage, users
from app.main import app


# --- passwords ---------------------------------------------------------------

@pytest.mark.parametrize("password", ["Ab1!abcdefg", "abcdefghij1!", "ABCDEFGHIJ1!", "Abcdefghijk!",
                                      "Abcdefghijk1", "Ab1 defghijk"])
def test_weak_passwords_are_refused(password):
    with pytest.raises(users.UserError):
        users.check_password_policy(password)


@pytest.mark.parametrize("password", ["Ab1!abcdefgh", "Zażółć1!gęśl", "Correct-horse-7"])
def test_passwords_meeting_the_rules_are_accepted(password):
    users.check_password_policy(password)


# --- sessions ----------------------------------------------------------------

@pytest.fixture
async def account(clean_users):
    return await users.create("sam", "Sam-pass1-longer-pw", users.ADMIN)


def _signed_in() -> TestClient:
    client = TestClient(app)
    r = client.post("/login", data={"username": "sam", "password": "Sam-pass1-longer-pw"},
                    follow_redirects=False)
    assert r.status_code == 303
    client.cookies.delete("agui_csrf")
    return client


async def test_signing_out_revokes_every_copy_of_the_session(account):
    here, elsewhere = _signed_in(), _signed_in()
    stolen = here.cookies.get("agui_session")

    here.post("/logout", follow_redirects=False)

    assert elsewhere.get("/api/projects").status_code == 401
    here.cookies.set("agui_session", stolen)
    assert here.get("/api/projects").status_code == 401


async def test_a_password_reset_ends_the_accounts_sessions(account):
    client = _signed_in()
    await users.set_password(account.id, "Another-1-longer-pw")
    assert client.get("/api/projects").status_code == 401


async def test_enabling_an_account_again_does_not_revive_old_sessions(account):
    await users.create("boss", "Boss-pass1-longer-pw", users.ADMIN)
    client = _signed_in()
    await users.set_disabled(account.id, True)
    await users.set_disabled(account.id, False)
    assert client.get("/api/projects").status_code == 401


async def test_changing_your_own_password_keeps_this_browser_signed_in(account):
    client, elsewhere = _signed_in(), _signed_in()
    r = client.patch(f"/api/users/{account.id}", json={"password": "Another-1-longer-pw"})
    assert r.status_code == 200, r.text
    assert client.get("/api/projects").status_code == 200
    assert elsewhere.get("/api/projects").status_code == 401


# --- run paths and options ---------------------------------------------------

@pytest.fixture
def project():
    paths = storage.create_project("hardening")
    yield paths.project_id, paths.root
    storage.delete_project(paths.project_id)


@pytest.mark.parametrize("field", ["playbook", "inventory", "limit"])
@pytest.mark.parametrize("outside", ["/etc/hostname", "../../../etc/hostname"])
def test_a_run_cannot_point_outside_the_project(project, tmp_path, field, outside):
    values = {"playbook": "playbooks/site.yml", field: outside if field != "limit" else "@" + outside}
    req = runner.RunRequest(project_id=project[0], **values)
    with pytest.raises(storage.StorageError):
        runner._runner_kwargs(req, tmp_path)


def test_a_limit_cannot_add_arguments_of_its_own(project, tmp_path):
    req = runner.RunRequest(project_id=project[0], playbook="playbooks/site.yml",
                            limit="all -e x=1", tags=["a b"])
    args = shlex.split(runner._runner_kwargs(req, tmp_path)["cmdline"])
    assert args == ["--tags", "a b", "--limit", "all -e x=1"]


# --- run limits --------------------------------------------------------------

def test_runs_get_a_timeout_unless_it_is_switched_off(project, tmp_path, monkeypatch):
    req = runner.RunRequest(project_id=project[0], playbook="playbooks/site.yml")
    assert runner._runner_kwargs(req, tmp_path)["timeout"] == 3600
    monkeypatch.setenv("ANSIBLE_GUI_RUN_TIMEOUT_MINUTES", "0")
    assert "timeout" not in runner._runner_kwargs(req, tmp_path)


async def test_runs_over_the_parallel_limit_wait_their_turn(monkeypatch):
    monkeypatch.setenv("ANSIBLE_GUI_MAX_PARALLEL_RUNS", "1")
    assert await limits.acquire()
    try:
        assert not limits.try_acquire()
        assert await limits.acquire(cancelled=lambda: True) is False
    finally:
        limits.release()
    assert limits.try_acquire()
    limits.release()


@pytest.mark.skipif(not hasattr(runner.ansible_runner, "run"), reason="needs ansible-runner")
async def test_an_overrunning_playbook_is_stopped(project, monkeypatch):
    monkeypatch.setattr(limits, "run_timeout_seconds", lambda: 3)
    (project[1] / "playbooks" / "slow.yml").write_text(
        "---\n- hosts: localhost\n  connection: local\n  gather_facts: false\n"
        "  tasks:\n    - ansible.builtin.command: sleep 60\n")
    result = await runner.run_playbook(
        runner.RunRequest(project_id=project[0], playbook="playbooks/slow.yml"))
    assert result.status == "timeout"
    assert any("limit" in f["result"]["msg"] for f in result.failures)
