"""Observation-local reuse of successful syntax, never of Git reads or analysis results."""

import ast
from dataclasses import dataclass
from time import monotonic
from typing import Literal

from . import python_imports
from .git_change_inventory import TreePythonFile

ParseMode = Literal["off", "on"]
ParseResult = tuple[ast.Module | None, set[str]]
_MAX_ENTRIES = 16
_MAX_ENTRY_BYTES = 4096
_MAX_TOTAL_BYTES = 32768


@dataclass(frozen=True)
class ParseStats:
    parse_requests: int
    parser_runs: int
    hits: int
    retained_entries: int
    retained_source_bytes: int


@dataclass(frozen=True)
class _Entry:
    oid: str
    profile: tuple[tuple[int, int], int, int, int]
    data: bytes
    module: ast.Module


def _profile(max_tokens: int) -> tuple[tuple[int, int], int, int, int]:
    return (python_imports.PYTHON_GRAMMAR, max_tokens, python_imports.MAX_NESTING, python_imports.MAX_FSTRING_CHARS)


class ContextParseReuse:
    """Owned by one observation of one pinned result tree. Visitors must not mutate the AST."""
    def __init__(self, tree: str, mode: ParseMode, deadline: float) -> None:
        self._tree = tree
        self._enabled = mode == "on"
        self._deadline = deadline
        self._entries: dict[str, _Entry] = {}
        self._bytes = self._runs = self._hits = 0

    def fresh(self, data: bytes, *, max_tokens: int) -> ParseResult:
        self._runs += 1
        return python_imports.parse_python_source(data, max_tokens=max_tokens)

    def remember_result(self, path: str, oid: str, data: bytes, module: ast.Module, *, max_tokens: int) -> None:
        """Seed only after the result's definition inventory succeeded."""
        if (self._enabled and path not in self._entries and len(self._entries) < _MAX_ENTRIES
                and len(data) <= _MAX_ENTRY_BYTES and self._bytes + len(data) <= _MAX_TOTAL_BYTES):
            self._entries[path] = _Entry(oid, _profile(max_tokens), data, module)
            self._bytes += len(data)

    def scan(self, tree: str, file: TreePythonFile, data: bytes, max_tokens: int) -> ParseResult:
        entry = self._entries.get(file.path)
        if (entry is not None and tree == self._tree and file.blob == entry.oid
                and _profile(max_tokens) == entry.profile and data == entry.data and monotonic() < self._deadline):
            self._hits += 1
            return entry.module, set()
        return self.fresh(data, max_tokens=max_tokens)

    def stats(self) -> ParseStats:
        return ParseStats(self._runs + self._hits, self._runs, self._hits, len(self._entries), self._bytes)
