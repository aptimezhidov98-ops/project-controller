"""Inspect bounded literal import paths in an exact, pinned Python package tree."""

import subprocess
from collections import deque
from dataclasses import dataclass
from typing import TypedDict

from .git_change_inventory import LocalGit
from .python_imports import ImportRef, collect_imports
from .quality import MAX_SOURCE_BYTES

_MAX_LOOKUPS = 40
_MAX_FILES = 24
_MAX_DEPTH = 12
_UNAVAILABLE = (OSError, ValueError, subprocess.SubprocessError)


class Edge(TypedDict):
    file: str
    line: int
    module: str


class ImportAssessment(TypedDict):
    status: str
    issues: list[str]
    chain: list[Edge]


@dataclass(frozen=True)
class Visit:
    path: str
    oid: str
    trace: tuple[Edge, ...]


def _prefixes(module: str) -> tuple[str, ...]:
    segments = module.split(".")
    return tuple(".".join(segments[:count]) for count in range(1, len(segments) + 1))


class _Traversal:
    def __init__(self, repository: LocalGit, tree: str, package: str, forbidden: str):
        self.repository = repository
        self.tree = tree
        self.package = package
        self.forbidden = forbidden
        self.modules: dict[str, tuple[str, str] | None] = {}
        self.issues: set[str] = set()

    def _lookup(self, module: str) -> tuple[str, str] | None:
        if module not in self.modules:
            if len(self.modules) >= _MAX_LOOKUPS:
                self.issues.add("local_import_limit")
                return None
            try:
                self.modules[module] = self.repository.python_module(self.tree, module)
            except _UNAVAILABLE:
                self.modules[module] = None
                self.issues.add("local_module_unsupported_or_unavailable")
        result = self.modules[module]
        if result is None:
            self.issues.add("local_module_unresolved")
        return result

    def _targets(self, reference: ImportRef) -> list[tuple[str, str, str]]:
        """Only follow definite modules and their actual package initializers."""
        module = reference.module
        if module.split(".", 1)[0] != self.package:
            return []
        if module.count(".") >= _MAX_DEPTH:
            self.issues.add("local_import_limit")
            return []
        resolved = []
        for prefix in _prefixes(module):
            item = self._lookup(prefix)
            if item is None:
                break
            path, oid = item
            package = path.endswith("/__init__.py")
            if prefix != module and not package:
                self.issues.add("local_module_unresolved")
                break
            resolved.append((prefix, path, oid))
            if prefix == module and reference.members and (package or "*" in reference.members):
                # from a package import x might be an attribute, re-export or another module.
                self.issues.add("local_from_member_unresolved")
        return resolved

    def _inspect(self, visit: Visit, pending: deque[Visit]) -> tuple[Edge, ...] | None:
        try:
            content = self.repository.blob(visit.oid, MAX_SOURCE_BYTES)
        except _UNAVAILABLE:
            self.issues.add("local_source_unavailable")
            return None
        imports, issues = collect_imports(content, visit.path)
        self.issues.update(issues)
        for reference in sorted(imports, key=lambda ref: (ref.line, ref.module, ref.members)):
            module = reference.module
            if (module == self.forbidden or module.startswith(self.forbidden + ".")) and visit.trace:
                return (*visit.trace, {"file": visit.path, "line": reference.line, "module": module})
            for name, path, oid in self._targets(reference):
                edge: Edge = {"file": visit.path, "line": reference.line, "module": name}
                pending.append(Visit(path, oid, (*visit.trace, edge)))
        return None

    def check(self, origin: Visit) -> ImportAssessment:
        pending = deque([origin])
        seen: set[str] = set()
        while pending:
            visit = pending.popleft()
            if visit.path in seen:
                continue
            if len(seen) >= _MAX_FILES or len(visit.trace) > _MAX_DEPTH:
                self.issues.add("local_import_limit")
                continue
            seen.add(visit.path)
            chain = self._inspect(visit, pending)
            if chain:
                return {"status": "blocked", "issues": sorted(self.issues), "chain": list(chain)}
        return {"status": "unverified" if self.issues else "clear_for_scope",
                "issues": sorted(self.issues), "chain": []}


def assess_indirect_imports(repository: LocalGit, tree: str, path: str, oid: str,
                            forbidden: str) -> ImportAssessment:
    """Check static outgoing imports in the first component of the scoped file path."""
    if "/" not in path:
        return {"status": "unverified", "issues": ["local_package_unconfirmed"], "chain": []}
    return _Traversal(repository, tree, path.split("/", 1)[0], forbidden).check(Visit(path, oid, ()))
