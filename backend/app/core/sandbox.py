"""Confine a subprocess with Landlock before it runs code we did not write.

ansible-lint imports the plugins a repository ships, so linting a file is running
the repository. Landlock is used rather than bubblewrap because an unprivileged
process can apply it inside Docker's default seccomp profile: nothing to switch on
in docker-compose.yml, so there is no unsandboxed default to fall back to.

Run as a script, it restricts itself and then execs the command:

    python -I sandbox.py --ro PATH ... --rw PATH ... -- command args...

The restriction is inherited by every child and cannot be lifted. It covers the
filesystem; from kernel ABI 4 also TCP, and from ABI 6 signals to processes
outside the sandbox. If the kernel offers no Landlock the command is not run.
"""
from __future__ import annotations

import ctypes
import os
import struct
import sys

UNAVAILABLE_EXIT = 97

# The same numbers on x86_64 and arm64.
_CREATE_RULESET, _ADD_RULE, _RESTRICT_SELF = 444, 445, 446
_PR_SET_NO_NEW_PRIVS = 38
_RULE_PATH_BENEATH = 1

_EXECUTE, _WRITE_FILE, _READ_FILE, _READ_DIR = 1, 2, 4, 8
_TRUNCATE, _IOCTL_DEV = 1 << 14, 1 << 15
_FILE_ONLY = _EXECUTE | _WRITE_FILE | _READ_FILE | _TRUNCATE | _IOCTL_DEV
_READ = _EXECUTE | _READ_FILE | _READ_DIR


def _libc():
    return ctypes.CDLL(None, use_errno=True)


def abi_version() -> int:
    """Landlock ABI offered by the kernel; 0 when there is none."""
    if not sys.platform.startswith("linux"):
        return 0
    return max(0, _libc().syscall(_CREATE_RULESET, None, 0, 1))


def _fs_rights(abi: int) -> int:
    bits = 13                      # ABI 1: execute .. make_sym
    bits += 1 if abi >= 2 else 0   # refer
    bits += 1 if abi >= 3 else 0   # truncate
    bits += 1 if abi >= 5 else 0   # ioctl_dev
    return (1 << bits) - 1


def restrict(read_only: list[str], read_write: list[str]) -> None:
    """Apply the sandbox to the calling process. Raises OSError if it can't."""
    abi = abi_version()
    if abi < 1:
        raise OSError("this kernel does not provide Landlock")
    libc = _libc()
    handled = _fs_rights(abi)

    attr = struct.pack("=Q", handled)
    if abi >= 4:
        attr += struct.pack("=Q", 0b11)        # TCP bind and connect: no rule, so denied
    if abi >= 6:
        attr += struct.pack("=Q", 0b11)        # abstract unix sockets and signals
    ruleset = libc.syscall(_CREATE_RULESET, attr, len(attr), 0)
    if ruleset < 0:
        raise OSError(ctypes.get_errno(), "landlock_create_ruleset failed")

    try:
        for paths, rights in ((read_only, _READ), (read_write, handled)):
            for path in paths:
                if not os.path.exists(path):
                    continue
                fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
                try:
                    allowed = rights & handled
                    if not os.path.isdir(path):
                        allowed &= _FILE_ONLY
                    rule = struct.pack("=Qi", allowed, fd)
                    if libc.syscall(_ADD_RULE, ruleset, _RULE_PATH_BENEATH, rule, 0) != 0:
                        raise OSError(ctypes.get_errno(), f"landlock_add_rule failed for {path}")
                finally:
                    os.close(fd)
        if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "prctl(NO_NEW_PRIVS) failed")
        if libc.syscall(_RESTRICT_SELF, ruleset, 0) != 0:
            raise OSError(ctypes.get_errno(), "landlock_restrict_self failed")
    finally:
        os.close(ruleset)


def main(argv: list[str]) -> int:
    read_only: list[str] = []
    read_write: list[str] = []
    while argv and argv[0] != "--":
        flag, path, argv = argv[0], argv[1], argv[2:]
        (read_only if flag == "--ro" else read_write).append(path)
    command = argv[1:]
    try:
        restrict(read_only, read_write)
    except OSError as e:
        print(f"sandbox unavailable: {e}", file=sys.stderr)
        return UNAVAILABLE_EXIT
    os.execvp(command[0], command)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
