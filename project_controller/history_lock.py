"""Short-lived, process-owned locks for history on a local filesystem."""

import errno
import os
import stat
import sys
import time
from contextlib import contextmanager

if sys.platform == "win32":
    import msvcrt

    def _lock(fd):
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd):
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _lock(fd):
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd):
        fcntl.flock(fd, fcntl.LOCK_UN)


def _acquire(fd, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            _lock(fd)
            return
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK):
                raise
        time.sleep(max(0, min(0.01, deadline - time.monotonic())))
    raise TimeoutError("History update is busy.")


@contextmanager
def history_lock(snapshot_path, *, timeout=0.25, create_parents=True):
    locks = snapshot_path.parent / ".locks"
    locks.mkdir(mode=0o700, parents=create_parents, exist_ok=True)
    lock_path = locks / f"{snapshot_path.stem}.lock"
    if locks.is_symlink() or lock_path.is_symlink():
        raise OSError("Invalid history lock path.")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size:
            raise OSError("Invalid history lock file.")
        _acquire(fd, timeout)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        # Never unlink the sidecar: all concurrent users must lock the same file.
        os.close(fd)
