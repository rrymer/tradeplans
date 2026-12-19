"""Single-host process locks. Files are stable names; the OS owns lock lifetime."""

from __future__ import annotations

import errno
import os
import time
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path


class LockBusy(TimeoutError):
    """Another process retained the lock past the caller's wait budget."""


def lock_path(directory: Path, scope: str, identity: str) -> Path:
    # Never use account, credential or user-supplied instance IDs as filenames.
    key = sha256(identity.encode("utf-8")).hexdigest()
    return directory / f"{scope}-{key}.lock"


def _try_lock(fd: int, shared: bool) -> None:
    if os.name == "nt":
        import msvcrt

        # The descriptor opens at byte zero. Windows permits locking past EOF.
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(fd, mode | fcntl.LOCK_NB)


@contextmanager
def file_lock(path: Path, *, timeout: float = 0, shared: bool = False):
    """Never unlink a lock file: another waiter might already have it open."""
    if shared and os.name == "nt":
        raise ValueError("Shared compatibility locks require flock")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                _try_lock(fd, shared)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LockBusy("Process lock is busy") from exc
                time.sleep(min(remaining, 0.05))
        yield
    finally:
        # Closing the only descriptor releases the kernel lock, also on crashes.
        os.close(fd)
