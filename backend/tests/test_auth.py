"""Signed session tokens and the cookie's Secure flag."""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from app.core import auth


def test_token_roundtrip():
    session = auth.read_token(auth.issue_token(7, 3))
    assert (session.user_id, session.version) == (7, 3)


@pytest.mark.parametrize("part", [0, 1, 2])
def test_token_rejects_tampering(part):
    fields = auth.issue_token(7, 3).split(".")
    fields[part] = str(int(fields[part]) + 1)     # later expiry, other user, other version
    assert auth.read_token(".".join(fields)) is None


def test_token_expires():
    past = time.time() - auth._SESSION_TTL - 10
    assert auth.read_token(auth.issue_token(1, now=past)) is None


def test_token_invalid_under_another_master_key(monkeypatch):
    from cryptography.fernet import Fernet

    token = auth.issue_token(1)
    monkeypatch.setenv("ANSIBLE_GUI_MASTER_KEY", Fernet.generate_key().decode())
    assert auth.read_token(token) is None


@pytest.mark.parametrize("bad", [None, "", "nodot", "abc.def", "1.2.3.notbase64!!", "123..sig"])
def test_garbage_is_not_a_session(bad):
    assert auth.read_token(bad) is None


@pytest.mark.parametrize("scheme, forwarded, forced, secure", [
    ("http", None, "", False),
    ("https", None, "", True),
    ("http", "https", "", True),          # TLS ends at the proxy
    ("http", "https, http", "", True),
    ("http", "http", "", False),
    ("http", None, "1", True),            # proxy that sends no header
    ("https", "https", "0", False),
])
def test_cookie_secure(monkeypatch, scheme, forwarded, forced, secure):
    monkeypatch.setenv("ANSIBLE_GUI_COOKIE_SECURE", forced)
    headers = {"x-forwarded-proto": forwarded} if forwarded else {}
    request = SimpleNamespace(url=SimpleNamespace(scheme=scheme), headers=headers)
    assert auth.cookie_secure(request) is secure
