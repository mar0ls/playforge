"""Server-rendered pages: hostile ids, and what every page's <head> must carry."""
from __future__ import annotations

from urllib.parse import quote

import pytest

pytest.importorskip("fastapi")

from starlette.testclient import TestClient

from app.main import app
from tests.conftest import sign_in

HOSTILE = ["'),alert(1),('", "'+alert(1)+'", "<img src=x>", "a b", "x" * 65]


@pytest.fixture
def client(admin_cookie):
    with TestClient(app) as c:
        sign_in(c, admin_cookie)
        yield c


@pytest.mark.parametrize("bad", HOSTILE)
@pytest.mark.parametrize("path", ["/projects/{}", "/projects/{}/runs/1"])
def test_hostile_project_id_is_never_rendered(client, path, bad):
    r = client.get(path.format(quote(bad, safe="")))
    assert r.status_code == 404
    assert "alert(1)" not in r.text


@pytest.mark.parametrize("path", ["/projects/abc123", "/projects/abc123/runs/7"])
def test_project_pages_render_the_id_as_a_json_literal(client, path):
    r = client.get(path)
    assert r.status_code == 200
    assert '"abc123"' in r.text


@pytest.mark.parametrize("path", [
    "/", "/projects", "/runs", "/schedules", "/credentials", "/settings",
    "/assistant", "/users", "/audit", "/projects/abc123",
])
def test_every_page_links_the_tab_icon(client, path):
    html = client.get(path).text
    assert "/static/img/mark.svg" in html and "/static/img/favicon.ico" in html


@pytest.mark.parametrize("name", ["mark.svg", "favicon.png", "favicon.ico", "apple-touch-icon.png"])
def test_icon_assets_are_served(client, name):
    assert client.get(f"/static/img/{name}").status_code == 200


async def test_nothing_is_open_before_the_first_account(clean_users):
    with TestClient(app) as c:
        assert c.post("/api/users", json={"username": "x1", "password": "Intruder-1-longer-pw",
                                          "role": "admin"}).status_code == 401
        assert c.get("/api/projects").status_code == 401
        assert c.get("/projects", follow_redirects=False).headers["location"] == "/setup"
        assert c.get("/login", follow_redirects=False).headers["location"] == "/setup"
