"""
One power cycle of an outlet at a time, across processes (#38, D036).

The CLI, the web service, the MCP service and every stdio MCP server cycle
outlets from processes of their own. Each cycle holds an ``flock`` on a
file named after its outlet; the kernel releases it when the process ends,
however it ends, so no lock is ever stale. A second cycle is refused, not
queued. The files are never removed: a removed one could still be locked
by one process while another locks its successor.

The files are in the first of these directories that exists or can be made:

* ``$LABCTL_RUNTIME_DIR`` (tests, ``scripts/dev-scratch.sh``);
* ``/run/labctl``, which the install scripts create for the services and
  the ``labctl`` group (``config/tmpfiles.d/labctl.conf``);
* the user's own ``/run/user/<uid>/labctl``: without the services, the
  other processes are the same user's.

When none can be used a warning is logged and the cycle goes ahead without
a lock.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import logging
import os
import tempfile
from contextlib import contextmanager
from typing import Iterator

from labctl.mcp_processes import RUNTIME_DIR_ENV, USER_RUNTIME

logger = logging.getLogger(__name__)

SHARED_DIR = "/run/labctl"


class OutletLocked(Exception):
    """Another cycle of the outlet (or of its whole device) is running."""


def _lock_dir() -> str:
    """The directory for the lock files. OSError if there is none."""
    override = os.environ.get(RUNTIME_DIR_ENV)
    if override:
        os.makedirs(override, exist_ok=True)
        return override
    if os.path.isdir(SHARED_DIR):
        return SHARED_DIR
    own = os.path.join(USER_RUNTIME.format(uid=os.geteuid()), "labctl")
    os.makedirs(own, mode=0o700, exist_ok=True)
    return own


def _open(directory: str, name: str) -> int:
    """The lock file ``name``, opened, and created if need be. Reading it
    is enough to lock it, so one user's file serves every other user."""
    digest = hashlib.sha256(name.encode()).hexdigest()[:32]
    path = os.path.join(directory, f"outlet-{digest}.lock")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        return os.open(path, flags)
    except FileNotFoundError:
        pass
    # Under another name until other users can read it: one who couldn't
    # would go ahead without the lock.
    fd, new = tempfile.mkstemp(prefix="new-", dir=directory)
    try:
        os.fchmod(fd, 0o644)
        os.link(new, path)
    except FileExistsError:  # made by another process just now
        pass
    finally:
        os.close(fd)
        os.unlink(new)
    return os.open(path, flags)


def _lock(directory: str, name: str, how: int, held: list[int]) -> None:
    fd = _open(directory, name)
    held.append(fd)
    try:
        fcntl.flock(fd, how | fcntl.LOCK_NB)
    except OSError as e:
        if e.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
            raise OutletLocked() from None
        raise


@contextmanager
def outlet_lock(key: tuple) -> Iterator[None]:
    """Hold the lock of the outlet ``key`` (from ``plug_outlet_key``), or
    raise :class:`OutletLocked`. An index below 1 is the whole device: it
    excludes every outlet of the device, which share a lock on it."""
    plug_type, address, index = key
    device = f"{plug_type}|{address}"
    whole = index < 1
    held: list[int] = []
    try:
        try:
            directory = _lock_dir()
            _lock(directory, device, fcntl.LOCK_EX if whole else fcntl.LOCK_SH, held)
            if not whole:
                _lock(directory, f"{device}|{index}", fcntl.LOCK_EX, held)
        except OSError as e:
            logger.warning(
                "No lock for the power outlet %s [%s]: %s. Another labctl process "
                "could power-cycle it at the same time.",
                address,
                index,
                e,
            )
        yield
    finally:
        for fd in held:
            os.close(fd)
