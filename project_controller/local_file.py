"""Read a single bounded regular file through a verified local descriptor."""

import hashlib
import ntpath
import os
import stat
from pathlib import PureWindowsPath
from typing import Literal

_Failure = Literal["unsafe_path", "not_regular", "oversize_before_read", "overflow", "changed", "digest_mismatch"]


class LocalFileError(ValueError):
    def __init__(self, reason: _Failure):
        super().__init__(reason)
        self.reason = reason


def is_windows_reserved(path: str) -> bool:
    """Check device names across supported Python versions, including 3.15."""
    check = getattr(ntpath, "isreserved", None)
    if check is not None:
        return bool(check(path))
    legacy = getattr(PureWindowsPath(path), "is_reserved", None)
    return bool(legacy()) if legacy is not None else True


def validate_local_path(path: str) -> None:
    local_path = path.replace("\\", "/")
    if (local_path.startswith("//") or "://" in local_path
            or (os.name == "nt" and is_windows_reserved(path))):
        raise LocalFileError("unsafe_path")


def read_local_bytes(path: str, limit: int, *, expected_sha256: str | None = None) -> bytes:
    validate_local_path(path)
    before = os.lstat(path)
    if not stat.S_ISREG(before.st_mode):
        raise LocalFileError("not_regular")
    if before.st_size > limit:
        raise LocalFileError("oversize_before_read")

    # Recheck the descriptor: the path could have changed since preflight.
    flags = getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    with open(path, "rb", opener=lambda name, mode: os.open(name, mode | flags)) as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
            raise LocalFileError("not_regular")
        if opened.st_size > limit:
            raise LocalFileError("oversize_before_read")
        data = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
    if len(data) > limit:
        raise LocalFileError("overflow")
    if (opened.st_size, opened.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise LocalFileError("changed")
    if expected_sha256 is not None and hashlib.sha256(data).hexdigest() != expected_sha256:
        raise LocalFileError("digest_mismatch")
    return data
