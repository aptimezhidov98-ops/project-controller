"""One complete Git tree observation for a bounded dependency map (never reads blobs)."""

from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError
from dataclasses import dataclass, field
from threading import Event
from typing import IO

from .context_imports import _module
from .dependency_metadata import DependencyLimit, safe_module, safe_path
from .git_change_inventory import InventoryError, TreePythonFile, exact_oid

_RECORD_BYTES = 256 * 1024  # One record including its NUL, not the entire listing.
_CHUNK_BYTES = 64 * 1024
_PYTHON_ROWS = 65536  # The existing v1 snapshot count representation.
_KINDS = {b"100644": b"blob", b"100755": b"blob", b"120000": b"blob", b"160000": b"commit"}


def _records(stream: IO[bytes]) -> Iterator[bytes]:
    partial = bytearray()
    while chunk := stream.read(_CHUNK_BYTES):
        fields = chunk.split(b"\0")
        for fragment in fields[:-1]:
            if len(partial) + len(fragment) + 1 > _RECORD_BYTES:
                raise DependencyLimit("Local Git tree record exceeds its limit.")
            partial.extend(fragment)
            yield bytes(partial)
            partial.clear()
        partial.extend(fields[-1])
        if len(partial) >= _RECORD_BYTES:
            raise DependencyLimit("Local Git tree record exceeds its limit.")
    if partial:
        raise InventoryError("Incomplete local Git tree record.")


def _entry(raw: bytes, previous: bytes) -> tuple[bytes, str | None]:
    metadata, tab, path = raw.partition(b"\t")
    fields = metadata.split(b" ")
    if (not tab or len(fields) != 3 or _KINDS.get(fields[0]) != fields[1]
            or not exact_oid(oid := fields[2].decode("ascii"))):
        raise InventoryError("Invalid recursive Git tree metadata.")
    # Real recursive ls-tree order compares raw path bytes, including the slash
    # at directory boundaries. For valid UTF-8 this also orders the v1 labels.
    if (path <= previous or any(part in (b"", b".", b"..") for part in path.split(b"/"))):
        raise InventoryError("Invalid or unordered relative tree path.")
    return path, oid if fields[0] in (b"100644", b"100755") else None


@dataclass
class MapListing:
    selected: list[TreePythonFile] = field(default_factory=list)
    modules: Counter[str] = field(default_factory=Counter)
    total: int = 0
    filtered: int = 0

    def unique(self, path: str) -> bool:
        module = _module(path)
        return bool(module and self.modules[module] == 1)

    def observe(self, path: str, oid: str | None, file_limit: int,
                on_entry: Callable[[TreePythonFile], None] | None = None) -> None:
        self.total += 1
        if self.total > _PYTHON_ROWS:
            raise DependencyLimit("Python file count exceeds the dependency snapshot limit.")
        # Count module aliases across the tree, including omitted or unsupported rows.
        module = _module(path)
        if module and safe_module(module):
            self.modules[module] = min(2, self.modules[module] + 1)
        if not safe_path(path):
            self.filtered += 1
        elif on_entry is not None or len(self.selected) < file_limit:
            entry = TreePythonFile(path, oid)
            if on_entry is not None:
                on_entry(entry)
            if len(self.selected) < file_limit:
                self.selected.append(entry)


def observe_listing(stream: IO[bytes], file_limit: int, *,
                    on_entry: Callable[[TreePythonFile], None] | None = None,
                    cancel: Event | None = None) -> MapListing:
    result = MapListing()
    previous = b""
    for record in _records(stream):
        if cancel is not None and cancel.is_set():
            raise CancelledError
        previous, oid = _entry(record, previous)
        if previous.endswith(b".py"):
            result.observe(previous.decode("utf-8"), oid, file_limit, on_entry)
    if cancel is not None and cancel.is_set():
        raise CancelledError
    return result
