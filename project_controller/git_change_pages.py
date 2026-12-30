"""Private, all-or-error raw diff observation. A page is never admission evidence."""

import hashlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from tempfile import TemporaryFile
from threading import Event
from time import monotonic
from typing import IO

from .git_change_inventory import (
    _MAX_PATH_BYTES,
    _OUTPUT_BYTES,
    MAX_CHANGES,
    ChangedPath,
    InventoryError,
    LocalGit,
    _parse_change,
)
from .workspace_store import DirectoryBinding, bind_local_directory

# :oldmode newmode oldoid newoid status NUL path NUL, without rename scores.
_HEADER_BYTES = 98
_Page = tuple[ChangedPath, ...]


@dataclass(frozen=True)
class ChangeObservation:
    root: DirectoryBinding
    base_commit: str
    result_commit: str
    base_tree: str
    tree: str
    count: int
    raw_bytes: int
    raw_sha256: str


@dataclass(frozen=True)
class _Limits:
    deadline: float
    spool_budget: int
    cancel: Event | None

    def check(self) -> None:
        if self.cancel is not None and self.cancel.is_set():
            raise InventoryError("Local comparison cancelled.")
        if monotonic() >= self.deadline:
            raise InventoryError("Local comparison deadline exceeded.")


def _checked_row(metadata: bytes, path: bytes) -> ChangedPath:
    row = _parse_change(metadata, path)
    if row.status in {"modified", "type_changed"}:
        # The two executable modes have the same object type.
        changed_type = row.base_mode[:3] != row.result_mode[:3]
        if (row.status == "type_changed") != changed_type:
            raise InventoryError("Inconsistent change type.")
        if row.base_mode == row.result_mode and row.base_blob == row.result_blob:
            raise InventoryError("Unchanged entry in raw diff.")
    return row


def _records(stream: IO[bytes], limits: _Limits) -> Iterator[tuple[bytes, ChangedPath]]:
    previous = b""
    tail = b""
    while True:
        limits.check()
        block = stream.read(_OUTPUT_BYTES)
        if not block:
            break
        data = tail + block
        pos = 0
        while len(data) - pos > _HEADER_BYTES:
            start = pos + _HEADER_BYTES + 1
            if data[start - 1] != 0:
                raise InventoryError("Malformed raw change header.")
            end = data.find(b"\0", start, start + _MAX_PATH_BYTES + 1)
            if end < 0:
                break
            path = data[start:end]
            if path <= previous or any(part in (b"", b".", b"..") for part in path.split(b"/")):
                raise InventoryError("Invalid or unordered changed path.")
            previous = path
            row = _checked_row(data[pos:start - 1], path)
            yield data[pos:end + 1], row
            pos = end + 1
        tail = data[pos:]
        if len(tail) > _HEADER_BYTES + 1 + _MAX_PATH_BYTES:
            raise InventoryError("Changed path exceeds its byte limit.")
    if tail:
        raise InventoryError("Incomplete raw change record.")


def _scan(stream: IO[bytes], limits: _Limits, *, spool: IO[bytes] | None = None,
          visit: Callable[[_Page], None] | None = None) -> tuple[int, int, str]:
    digest = hashlib.sha256()
    size = count = 0
    page: list[ChangedPath] = []
    for raw, row in _records(stream, limits):
        size += len(raw)
        if size > limits.spool_budget:
            raise InventoryError("Insufficient temporary space budget for comparison.")
        if spool is not None and spool.write(raw) != len(raw):
            raise InventoryError("Incomplete temporary comparison write.")
        digest.update(raw)
        count += 1
        if visit is not None:
            page.append(row)
            if len(page) == MAX_CHANGES:
                limits.check()
                visit(tuple(page))
                page.clear()
                limits.check()
    if page and visit is not None:
        limits.check()
        visit(tuple(page))
    limits.check()
    return count, size, digest.hexdigest()


def visit_change_pages(repository_path: str, base: str, result: str, visit: Callable[[_Page], None],
                       *, spool_budget: int, cancel: Event | None = None) -> ChangeObservation:
    """Stage provisional pages only. Discard all work unless this call returns.

    The caller allocates temporary disk bytes for this operation. No project count
    ceiling or durable cursor. No callback runs until Git and framing both succeed.
    """
    if type(spool_budget) is not int or spool_budget < 0:
        raise InventoryError("Invalid temporary space budget.")
    root = bind_local_directory(repository_path)

    def confirm() -> None:
        if cancel is not None and cancel.is_set():
            raise InventoryError("Local comparison cancelled.")
        if bind_local_directory(repository_path) != root:
            raise InventoryError("Local comparison root changed.")

    repository = LocalGit(root.path, root_check=confirm)
    limits = _Limits(repository.deadline, spool_budget, cancel)
    limits.check()
    before, after = repository.tree(base), repository.tree(result)
    with TemporaryFile() as spool:
        observed = repository.read_change_stream(before, after, lambda stream: _scan(stream, limits, spool=spool))
        spool.seek(0)
        if _scan(spool, limits, visit=visit) != observed:
            raise InventoryError("Temporary comparison differs from the observed diff.")
    if (repository.tree(base), repository.tree(result)) != (before, after):
        raise InventoryError("Comparison input trees changed.")
    limits.check()
    return ChangeObservation(root, base, result, before, after, *observed)
