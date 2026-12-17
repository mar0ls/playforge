"""Regressions for the holes found in the whole-code audit."""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.api.projects import _validate_clone_url, delete_project, galaxy_status
from app.core import galaxy, inventory, project_index, storage
from app.core.config import settings
from app.models.db import Project, Schedule, SessionLocal, init_db


@pytest.fixture()
async def project():
    await init_db()
    paths = storage.create_project("audit")
    async with SessionLocal() as s:
        s.add(Project(id=paths.project_id, name="audit"))
        await s.commit()
    yield paths.project_id, paths.root
    storage.delete_project(paths.project_id)


@pytest.fixture()
def secret():
    path = settings.data_dir / "audit-secret.txt"
    path.write_text("needle-4711\n")
    yield path
    path.unlink()


@pytest.mark.parametrize("requirements_path", ["{absolute}", "../../audit-secret.txt"])
async def test_galaxy_status_cannot_read_outside_the_project(project, secret, requirements_path):
    with pytest.raises(HTTPException) as e:
        await galaxy_status(project[0], requirements_path.format(absolute=secret))
    assert e.value.status_code == 400


async def test_galaxy_does_not_write_through_a_linked_requirements_file(project, secret):
    (project[1] / "requirements.yml").symlink_to(secret)
    with pytest.raises(galaxy.GalaxyError):
        galaxy.remove_dependency(project[1], "role", "x")
    assert secret.read_text() == "needle-4711\n"


async def test_a_linked_file_outside_the_project_is_not_indexed_for_ai(project, secret):
    (project[1] / "notes.md").symlink_to(secret)
    hits = project_index.search(project[0], "notes needle", 10)
    assert not any("needle" in h["snippet"] for h in hits)


async def test_inventory_directory_with_an_outside_link_is_refused(project, secret):
    (project[1] / "inventories" / "production" / "extra").symlink_to(secret)
    with pytest.raises(ValueError, match="outside the project"):
        inventory.parse(project[1], "inventories/production")


def test_a_remote_that_looks_like_a_git_option_is_refused():
    with pytest.raises(HTTPException):
        _validate_clone_url("--receive-pack=touch@host:path")


def test_git_credentials_are_url_encoded():
    url = storage._auth_url("https://host/r.git", "me@corp", "a/b#c")
    assert url == "https://me%40corp:a%2Fb%23c@host/r.git"


async def test_deleting_a_project_removes_its_schedules(project):
    async with SessionLocal() as s:
        schedule = Schedule(project_id=project[0], name="n", template_id=1,
                            cron_expr="0 2 * * *", enabled=False)
        s.add(schedule)
        await s.commit()
    await delete_project(project[0])
    async with SessionLocal() as s:
        assert await s.get(Schedule, schedule.id) is None


async def test_a_disabled_accounts_cookie_does_not_loop_on_the_login_page():
    from starlette.testclient import TestClient

    from app.core import auth, users
    from app.main import app

    await init_db()
    user = await users.create("audit-disabled", "Long-enough-password-1", users.VIEWER)
    try:
        await users.set_disabled(user.id, True)
        client = TestClient(app)
        client.cookies.set(auth.SESSION_COOKIE, auth.issue_token(user.id))
        assert client.get("/login", follow_redirects=False).status_code == 200
    finally:
        await users.delete(user.id)


@pytest.mark.parametrize("limit", ["all,@/etc/hostname", "web:@/etc/hostname", " @/etc/hostname"])
def test_a_limit_cannot_name_a_file_behind_another_pattern(project, tmp_path, limit):
    from app.core import runner

    req = runner.RunRequest(project_id=project[0], playbook="playbooks/site.yml", limit=limit)
    with pytest.raises(storage.StorageError):
        runner._runner_kwargs(req, tmp_path)


def test_removing_a_role_cannot_delete_through_a_linked_roles_dir(project, tmp_path):
    victim = tmp_path / "keep"
    victim.mkdir()
    (project[1] / "roles").rmdir()
    (project[1] / "roles").symlink_to(tmp_path)

    with pytest.raises(galaxy.GalaxyError):
        galaxy.remove_dependency(project[1], "role", "keep")
    assert victim.is_dir()
