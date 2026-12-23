"""Measure or reuse syntax inside one pinned advisory observation, never across commands."""

import ast
import hashlib
from dataclasses import asdict, dataclass
from time import monotonic
from typing import Protocol

from . import python_imports
from .bounded_syntax import BoundedSyntax, ParseMode, ParseResult
from .git_change_inventory import LocalGit
from .quality import MAX_SOURCE_BYTES


class FreshParser(Protocol):
    def __call__(self, data: bytes, *, max_tokens: int) -> ParseResult: ...


@dataclass
class WorkCounts:
    blob_reads: int = 0
    parser_runs: int = 0
    hits: int = 0
    identity_mismatches: int = 0


class AdvisorySyntax:
    """Owned by a single observation of a fixed pair. Only successful parses are retained."""

    def __init__(self, repository: LocalGit, mode: ParseMode) -> None:
        self.repository = repository
        self.mode = mode
        self._store = BoundedSyntax()
        self.counts = WorkCounts()
        self._sequence = hashlib.sha256()

    @property
    def read_sequence(self) -> bytes:
        return self._sequence.digest()

    @property
    def expired(self) -> bool:
        return monotonic() >= self.repository.deadline

    def summary(self) -> dict[str, int]:
        return {**asdict(self.counts), "retained_entries": len(self._store),
                "retained_source_bytes": self._store.source_bytes}

    def read(self, oid: str, max_tokens: int) -> tuple[bytes, ast.Module | None, set[str]]:
        self.counts.blob_reads += 1
        self._sequence.update(bytes.fromhex(oid))
        data = self.repository.blob(oid, MAX_SOURCE_BYTES)
        # Match the Git object framing used by the supported 40-character object IDs.
        actual = hashlib.sha1(f"blob {len(data)}\0".encode("ascii") + data, usedforsecurity=False).digest()
        self._sequence.update(actual)
        verified = actual.hex() == oid
        self.counts.identity_mismatches += not verified
        module = self._store.match(oid, oid, data, max_tokens) if verified and not self.expired else None
        if module is not None:
            self.counts.hits += 1
            return data, module, set()
        self._store.discard(oid)
        self.counts.parser_runs += 1
        module, issues = python_imports.parse_python_source(data, max_tokens=max_tokens)
        if self.mode == "on" and verified and module is not None and not issues and not self.expired:
            self._store.remember(oid, oid, data, module, max_tokens)
        return data, module, issues


def read_syntax(repository: LocalGit, oid: str, *, max_tokens: int,
                advisory: AdvisorySyntax | None = None, fresh: FreshParser = python_imports.parse_python_source
                ) -> tuple[bytes, ast.Module | None, set[str]]:
    if advisory is not None:
        if advisory.repository is not repository:
            raise ValueError("An advisory observation cannot be shared across inventories.")
        return advisory.read(oid, max_tokens)
    data = repository.blob(oid, MAX_SOURCE_BYTES)
    tree, issues = fresh(data, max_tokens=max_tokens)
    return data, tree, issues
