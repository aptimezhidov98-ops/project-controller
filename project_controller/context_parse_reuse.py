"""Observation-local reuse of successful syntax, never of Git reads or analysis results."""

import ast
from dataclasses import dataclass
from time import monotonic

from . import python_imports
from .bounded_syntax import BoundedSyntax
from .bounded_syntax import ParseMode as ParseMode
from .bounded_syntax import ParseResult as ParseResult
from .git_change_inventory import TreePythonFile


@dataclass(frozen=True)
class ParseStats:
    parse_requests: int
    parser_runs: int
    hits: int
    retained_entries: int
    retained_source_bytes: int


class ContextParseReuse:
    """Owned by one observation of one pinned result tree. Visitors must not mutate the AST."""
    def __init__(self, tree: str, mode: ParseMode, deadline: float) -> None:
        self._tree = tree
        self._enabled = mode == "on"
        self._deadline = deadline
        self._store = BoundedSyntax()
        self._runs = self._hits = 0

    def fresh(self, data: bytes, *, max_tokens: int) -> ParseResult:
        self._runs += 1
        return python_imports.parse_python_source(data, max_tokens=max_tokens)

    def remember_result(self, path: str, oid: str, data: bytes, module: ast.Module, *, max_tokens: int) -> None:
        """Seed only after the result's definition inventory succeeded."""
        if self._enabled:
            self._store.remember(path, oid, data, module, max_tokens)

    def scan(self, tree: str, file: TreePythonFile, data: bytes, max_tokens: int) -> ParseResult:
        if tree == self._tree and file.blob is not None and monotonic() < self._deadline:
            module = self._store.match(file.path, file.blob, data, max_tokens)
            if module is not None:
                self._hits += 1
                return module, set()
        return self.fresh(data, max_tokens=max_tokens)

    def stats(self) -> ParseStats:
        return ParseStats(self._runs + self._hits, self._runs, self._hits, len(self._store), self._store.source_bytes)
