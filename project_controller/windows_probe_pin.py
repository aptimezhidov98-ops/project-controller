"""Hold executable identity across the small Windows connection check."""

import ctypes
import os
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from pathlib import Path

_READ_ATTRIBUTES = 0x80
_GENERIC_READ = 0x80000000
_SHARE_READ = 0x1
_SHARE_WRITE = 0x2
_OPEN_EXISTING = 3
_BACKUP_SEMANTICS = 0x02000000
_OPEN_REPARSE_POINT = 0x00200000


@contextmanager
def _open_component(path: Path, *, directory: bool) -> Iterator[None]:
    if os.name != "nt":
        raise OSError("Windows executable pinning is unavailable.")
    kernel = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    access = _READ_ATTRIBUTES if directory else _GENERIC_READ
    # Deny rename/delete for each path component and deny writes to the binary.
    sharing = (_SHARE_READ | _SHARE_WRITE) if directory else _SHARE_READ
    flags = _OPEN_REPARSE_POINT | (_BACKUP_SEMANTICS if directory else 0)
    handle = create(str(path), access, sharing, None, _OPEN_EXISTING, flags, None)
    if handle == ctypes.c_void_p(-1).value:
        raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
    try:
        info = path.lstat()
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError("Redirected executable path.")
        matches_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
        if not matches_type:
            raise OSError("Unexpected executable path component.")
        yield
    finally:
        close(handle)


@contextmanager
def _lock_path(path: Path, *, directory: bool) -> Iterator[None]:
    if not path.is_absolute() or str(path).startswith("\\\\") or ".." in path.parts:
        raise OSError("Only an absolute local path is supported.")
    with ExitStack() as handles:
        for parent in reversed(path.parents):
            if parent != Path(path.anchor):
                handles.enter_context(_open_component(parent, directory=True))
        handles.enter_context(_open_component(path, directory=directory))
        yield


def lock_executable_path(path: Path):
    """Exclude ordinary concurrent replacement while a verified binary is in use."""
    return _lock_path(path, directory=False)


def lock_directory_path(path: Path):
    """Exclude rename/delete of a local directory path while credentials are in use."""
    return _lock_path(path, directory=True)
