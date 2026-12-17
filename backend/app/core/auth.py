"""Signed session cookies, login throttling and cookie flags.

Signing in always takes an account (core/users). The cookie is an HMAC-signed,
expiring token naming the user and their session version; bumping the version on
the account revokes every cookie issued before it, with no session store.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import time
from dataclasses import dataclass

SESSION_COOKIE = "agui_session"
_SESSION_TTL = 7 * 24 * 3600  # 7 days


class AuthKeyUnavailable(RuntimeError):
    """The credential master key can't be read, so no session key can be derived."""


def _signing_key() -> bytes:
    """Derive the cookie-signing key from the credential master key.

    There is deliberately no fallback: a key derived from a constant would let
    anyone forge a session, so an unreadable master key is a 500 instead.
    """
    from app.core.credentials import _load_or_create_key
    try:
        secret = _load_or_create_key()
    except Exception as e:
        raise AuthKeyUnavailable(f"cannot read the credential master key: {e}") from e
    return hashlib.sha256(b"session|" + secret).digest()


def cookie_secure(request) -> bool:
    """Whether to set `Secure`. Behind a TLS proxy the app itself sees http, so
    the proxy's X-Forwarded-Proto counts too. A client forging that header only
    affects its own cookie. ANSIBLE_GUI_COOKIE_SECURE=1/0 overrides."""
    forced = (os.getenv("ANSIBLE_GUI_COOKIE_SECURE") or "").strip().lower()
    if forced in ("1", "true", "yes", "on"):
        return True
    if forced in ("0", "false", "no", "off"):
        return False
    forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or forwarded == "https"


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


@dataclass(frozen=True)
class Session:
    """A verified session cookie."""
    expires_at: int
    user_id: int
    version: int


def issue_token(user_id: int, version: int = 0, now: float | None = None) -> str:
    """Create a signed `<expiry>.<user_id>.<version>.<sig>` token."""
    exp = int((now or time.time()) + _SESSION_TTL)
    payload = f"{exp}.{int(user_id)}.{int(version)}"
    sig = hmac.new(_signing_key(), payload.encode(), hashlib.sha256).digest()
    return f"{payload}.{_b64(sig)}"


def read_token(token: str | None, now: float | None = None) -> Session | None:
    """Verify a cookie's signature and expiry. Whether the account still accepts
    it is for `users.from_token` to say."""
    if not token:
        return None
    parts = token.split(".")
    if len(parts) != 4:
        return None
    exp_str, uid_str, ver_str, sig_b64 = parts
    try:
        exp, user_id, version = int(exp_str), int(uid_str), int(ver_str)
        sig = _unb64(sig_b64)
    except (ValueError, TypeError):
        return None
    if exp < (now or time.time()):
        return None
    expected = hmac.new(_signing_key(), f"{exp_str}.{uid_str}.{ver_str}".encode(),
                        hashlib.sha256).digest()
    if not hmac.compare_digest(sig, expected):
        return None
    return Session(expires_at=exp, user_id=user_id, version=version)


def set_session_cookie(response, request, user_id: int, version: int) -> None:
    response.set_cookie(SESSION_COOKIE, issue_token(user_id, version), max_age=_SESSION_TTL,
                        httponly=True, samesite="lax", secure=cookie_secure(request))


# --- failed-login throttling -------------------------------------------------
#
# An unthrottled /login is an open guessing oracle for anyone who can reach the
# port. Failures are counted per client IP; after _MAX_FAILS within _FAIL_WINDOW
# the address is locked out, and each further lockout doubles up to _MAX_LOCKOUT.
#
# State is in-process on purpose: the app is a single uvicorn process by design
# (see the scheduler's "no separate worker" note). If it ever runs multiple
# workers this becomes per-worker and the effective limit multiplies.
#
# `request.client.host` is the real peer — uvicorn runs without --proxy-headers,
# so X-Forwarded-For is not trusted and can't be spoofed to dodge a lockout.
# Behind a reverse proxy every request appears to come from the proxy, which
# makes the lockout global rather than per-client; that fails closed, not open.

_MAX_FAILS = 5
_FAIL_WINDOW = 300.0        # failures older than this stop counting
_BASE_LOCKOUT = 30.0
_MAX_LOCKOUT = 900.0
_MAX_TRACKED = 4096         # bound memory against spoofed/rotating sources


class _Attempts:
    __slots__ = ("fails", "first_fail", "locked_until", "lockouts")

    def __init__(self) -> None:
        self.fails = 0
        self.first_fail = 0.0
        self.locked_until = 0.0
        self.lockouts = 0


_attempts: dict[str, _Attempts] = {}


def _prune(now: float) -> None:
    """Drop entries that are neither locked nor inside the failure window."""
    for key in [k for k, a in _attempts.items()
                if a.locked_until < now and (now - a.first_fail) > _FAIL_WINDOW]:
        _attempts.pop(key, None)


def lockout_remaining(client: str, now: float | None = None) -> float:
    """Seconds left on this client's lockout, or 0 when it may attempt a login."""
    now = now or time.time()
    a = _attempts.get(client)
    if a is None:
        return 0.0
    return max(0.0, a.locked_until - now)


def record_failure(client: str, now: float | None = None) -> float:
    """Count a failed attempt. Returns the lockout in seconds (0 = not locked)."""
    now = now or time.time()
    if len(_attempts) >= _MAX_TRACKED:
        _prune(now)
    a = _attempts.get(client)
    if a is None:
        a = _attempts[client] = _Attempts()
    # A first failure, or one after the window lapsed, starts a fresh streak.
    if a.fails == 0 or (now - a.first_fail) > _FAIL_WINDOW:
        a.fails = 0
        a.first_fail = now
    a.fails += 1
    if a.fails >= _MAX_FAILS:
        a.lockouts += 1
        penalty = min(_BASE_LOCKOUT * (2 ** (a.lockouts - 1)), _MAX_LOCKOUT)
        a.locked_until = now + penalty
        a.fails = 0            # streak consumed; the lockout is the punishment
        return penalty
    return 0.0


def record_success(client: str) -> None:
    """Clear a client's failure history after a correct password."""
    _attempts.pop(client, None)


def reset_throttle() -> None:
    """Drop all throttling state. For tests."""
    _attempts.clear()
