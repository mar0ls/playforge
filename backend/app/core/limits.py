"""How long a run may take and how many may execute at once.

Both come from the environment so an operator can change them without touching
the database: ANSIBLE_GUI_RUN_TIMEOUT_MINUTES (default 60, 0 = no limit) and
ANSIBLE_GUI_MAX_PARALLEL_RUNS (default 4, 0 = no limit). Runs over the parallel
limit wait their turn rather than fail, so a nightly schedule isn't lost because
someone else was deploying.

A thread lock rather than an asyncio semaphore, because the agent runs playbooks
from a worker thread with its own event loop.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time

log = logging.getLogger("ansible_gui.limits")

DEFAULT_TIMEOUT_MINUTES = 60
DEFAULT_MAX_PARALLEL = 4
_POLL_SECONDS = 0.2

_lock = threading.Lock()
_active = 0


def _setting(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        log.warning("%s=%r is not a number; using %d", name, raw, default)
        return default


def run_timeout_seconds() -> int:
    return _setting("ANSIBLE_GUI_RUN_TIMEOUT_MINUTES", DEFAULT_TIMEOUT_MINUTES) * 60


def max_parallel_runs() -> int:
    return _setting("ANSIBLE_GUI_MAX_PARALLEL_RUNS", DEFAULT_MAX_PARALLEL)


def try_acquire() -> bool:
    global _active
    with _lock:
        limit = max_parallel_runs()
        if limit and _active >= limit:
            return False
        _active += 1
        return True


def release() -> None:
    global _active
    with _lock:
        _active -= 1


async def acquire(cancelled=lambda: False) -> bool:
    """Wait for a slot. False if `cancelled` turned true while waiting."""
    while not try_acquire():
        if cancelled():
            return False
        await asyncio.sleep(_POLL_SECONDS)
    return True


def acquire_blocking() -> None:
    while not try_acquire():
        time.sleep(_POLL_SECONDS)
