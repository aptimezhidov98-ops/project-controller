"""A small store for parsed Python modules; callers own the read/observation policy."""

import ast
from dataclasses import dataclass
from typing import Literal

from . import python_imports

MAX_ENTRIES = 16
MAX_ENTRY_BYTES = 4096
MAX_TOTAL_BYTES = 32768
ParseMode = Literal["off", "on"]
ParseResult = tuple[ast.Module | None, set[str]]


def _profile(max_tokens: int) -> tuple[tuple[int, int], int, int, int]:
    return python_imports.PYTHON_GRAMMAR, max_tokens, python_imports.MAX_NESTING, python_imports.MAX_FSTRING_CHARS


@dataclass(frozen=True)
class _Entry:
    oid: str
    profile: tuple[tuple[int, int], int, int, int]
    data: bytes
    module: ast.Module


class BoundedSyntax:
    """Each owner is short-lived. Consumers may visit, but must never modify, shared modules."""

    def __init__(self) -> None:
        self._entries: dict[str, _Entry] = {}
        self.source_bytes = 0

    def __len__(self) -> int:
        return len(self._entries)

    def match(self, key: str, oid: str, data: bytes, max_tokens: int) -> ast.Module | None:
        entry = self._entries.get(key)
        if entry and entry.oid == oid and entry.data == data and entry.profile == _profile(max_tokens):
            return entry.module
        return None

    def discard(self, key: str) -> None:
        entry = self._entries.pop(key, None)
        if entry:
            self.source_bytes -= len(entry.data)

    def remember(self, key: str, oid: str, data: bytes, module: ast.Module, max_tokens: int) -> None:
        if (key not in self._entries and len(self) < MAX_ENTRIES and len(data) <= MAX_ENTRY_BYTES
                and self.source_bytes + len(data) <= MAX_TOTAL_BYTES):
            self._entries[key] = _Entry(oid, _profile(max_tokens), data, module)
            self.source_bytes += len(data)
