"""The holes closed in 1.1.2."""
from __future__ import annotations

import shlex

import pytest
from fastapi import HTTPException
from starlette.testclient import TestClient

from app.api.projects import ImportPathIn, _validate_clone_url, galaxy_status, import_path
from app.core import galaxy, project_index, runner, storage
from app.core.authz import allowed
from app.core.config import settings


@pytest.fixture()
def project():
    paths = storage.create_project("patch")
    yield paths.project_id, paths.root
    storage.delete_project(paths.project_id)


@pytest.fixture()
def secret():
    path = settings.data_dir / "patch-secret.txt"
    path.write_text("needle-4711\\n")
    yield path
    path.unlink()


@pytest.mark.parametrize("requirements_path", ["{absolute}", "../../patch-secret.txt"])
async def test_galaxy_status_cannot_read_outside(project, secret, requirements_path):
    with pytest.raises(HTTPException) as e:
        await galaxy_status(project[0], requirements_path.format(absolute=secret))
    assert e.value.status_code == 400


def test_links_out_of_a_project_are_not_followed(project, secret, tmp_path):
    (project[1] / "notes.md").symlink_to(secret)
    assert not any("needle" in h["snippet"] for h in project_index.search(project[0], "notes needle", 9))

    (tmp_path / "keep").mkdir()
    (project[1] / "roles").rmdir()
    (project[1] / "roles").symlink_to(tmp_path)
    with pytest.raises(galaxy.GalaxyError):
        galaxy.remove_dependency(project[1], "role", "keep")
    assert (tmp_path / "keep").is_dir()


@pytest.mark.parametrize("limit", ["@/etc/hostname", "all,@/etc/hostname"])
def test_a_limit_cannot_read_outside(project, tmp_path, limit):
    req = runner.RunRequest(project_id=project[0], playbook="playbooks/site.yml", limit=limit)
    with pytest.raises(storage.StorageError):
        runner._runner_kwargs(req, tmp_path)


def test_a_limit_stays_one_argument(project, tmp_path):
    req = runner.RunRequest(project_id=project[0], playbook="playbooks/site.yml", limit="all -e x=1")
    assert shlex.split(runner._runner_kwargs(req, tmp_path)["cmdline"]) == ["--limit", "all -e x=1"]


def test_viewer_cannot_lint():
    assert allowed("viewer", "POST", "/api/projects/x/lint") is False


def test_option_like_remote_is_refused():
    with pytest.raises(HTTPException):
        _validate_clone_url("--receive-pack=touch@host:path")


async def test_the_data_directory_cannot_be_imported():
    with pytest.raises(HTTPException):
        await import_path(ImportPathIn(path=str(settings.data_dir)))


def test_hostile_project_id_is_not_rendered(clean_users, monkeypatch):
    monkeypatch.delenv("ANSIBLE_GUI_PASSWORD", raising=False)
    from app.main import app

    with TestClient(app) as c:
        r = c.get("/projects/x-'),alert(1),('")
        assert r.status_code == 404 and "alert(1)" not in r.text
