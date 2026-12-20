"""Measure selected syntax branches in Python function bodies from pinned Git blobs."""

import ast
import json
import subprocess
from dataclasses import dataclass
from typing import TypedDict

from .git_change_inventory import ChangedPath, LocalGit
from .python_imports import parse_python_source
from .quality import MAX_SOURCE_BYTES

_REGULAR = {"100644", "100755"}
_MAX_FUNCTIONS = 64
_MAX_REPORT_BYTES = 32 * 1024
_METRIC = "python_branch_points_v1"
_BRANCHES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.IfExp, ast.ExceptHandler)
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
_UNAVAILABLE = (OSError, ValueError, subprocess.SubprocessError)


@dataclass(frozen=True)
class Function:
    line: int
    score: int
    syntax: str


class FunctionChange(TypedDict):
    name: str
    change: str
    before: int | None
    after: int | None
    delta: int | None
    before_line: int | None
    after_line: int | None


class ComplexityFile(TypedDict):
    path: str
    status: str
    reason: str | None
    functions: list[FunctionChange]


def _branches(node: ast.AST) -> int:
    if isinstance(node, _BRANCHES):
        return 1
    if isinstance(node, ast.BoolOp):
        return len(node.values) - 1
    if isinstance(node, ast.comprehension):
        return 1 + len(node.ifs)
    if isinstance(node, ast.match_case):
        return 1 + bool(node.guard)
    return 0


def _score(body: list[ast.stmt]) -> int:
    total = 1
    stack: list[ast.AST] = list(body)
    while stack:
        node = stack.pop()
        if not isinstance(node, _SCOPES):
            total += _branches(node)
            stack.extend(ast.iter_child_nodes(node))
    return total


class _Definitions(ast.NodeVisitor):
    def __init__(self) -> None:
        self.functions: dict[str, Function] = {}
        self._scope: tuple[str, ...] = ()
        self._seen: set[tuple[str, ...]] = set()
        self.issue: str | None = None

    def _walk_body(self, scope: tuple[str, ...], body: list[ast.stmt]) -> None:
        original = self._scope
        self._scope = scope
        for statement in body:
            if self.issue is not None:
                break
            self.visit(statement)
        self._scope = original

    def _register(self, name: str) -> tuple[str, ...]:
        identity = (*self._scope, name)
        if identity in self._seen:
            self.issue = "ambiguous_function_name"
        self._seen.add(identity)
        return identity

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._walk_body(self._register(node.name), node.body)

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        if len(self.functions) >= _MAX_FUNCTIONS:
            self.issue = "function_limit"
            return
        identity = self._register(node.name)
        if self.issue is None:
            self.functions[".".join(identity)] = Function(node.lineno, _score(node.body), ast.dump(node))
            self._walk_body((*identity, "<locals>"), node.body)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.visit_FunctionDef(node)


def _definitions(repository: LocalGit, oid: str | None) -> tuple[dict[str, Function], str | None]:
    if oid is None:
        return {}, None
    try:
        tree, issues = parse_python_source(repository.blob(oid, MAX_SOURCE_BYTES))
        if tree is None:
            return {}, min(issues, default="source_unavailable")
        result = _Definitions()
        result.visit(tree)
    except _UNAVAILABLE:
        return {}, "source_unavailable"
    except (RecursionError, MemoryError):
        return {}, "source_too_complex"
    return result.functions, result.issue


def _compare_functions(before: dict[str, Function], after: dict[str, Function]) -> list[FunctionChange]:
    rows: list[FunctionChange] = []
    for name in sorted(before.keys() | after.keys()):
        old, new = before.get(name), after.get(name)
        if old is not None and new is not None and old.syntax == new.syntax:
            continue
        rows.append({
            "name": name, "change": "added" if old is None else "removed" if new is None else "modified",
            "before": None if old is None else old.score,
            "after": None if new is None else new.score,
            "delta": None if old is None or new is None else new.score - old.score,
            "before_line": None if old is None else old.line,
            "after_line": None if new is None else new.line,
        })
    return rows


def _supported_modes(change: ChangedPath) -> bool:
    if change.status == "added":
        return change.result_mode in _REGULAR
    if change.status == "deleted":
        return change.base_mode in _REGULAR
    return change.status == "modified" and change.base_mode == change.result_mode and change.base_mode in _REGULAR


def _compare_file(repository: LocalGit, change: ChangedPath) -> ComplexityFile:
    if not _supported_modes(change):
        return {"path": change.path, "status": "unverified", "reason": "unsupported_file_change", "functions": []}
    old, old_issue = _definitions(repository, None if change.status == "added" else change.base_blob)
    new, new_issue = _definitions(repository, None if change.status == "deleted" else change.result_blob)
    issue = old_issue or new_issue
    if issue is not None:
        return {"path": change.path, "status": "unverified", "reason": issue, "functions": []}
    return {"path": change.path, "status": "compared", "reason": None, "functions": _compare_functions(old, new)}


def compare_complexity(repository: LocalGit, changes: list[ChangedPath]) -> dict[str, object]:
    """Advisory only: this result cannot promote or block a separate assessment."""
    rows = [_compare_file(repository, change) for change in changes if change.path.endswith(".py")]
    status = "not_applicable" if not rows else "partial" if any(row["status"] != "compared" for row in rows) else "measured"
    report: dict[str, object] = {"metric": _METRIC, "status": status, "files": rows}
    if len(json.dumps(report, ensure_ascii=True, separators=(",", ":"))) > _MAX_REPORT_BYTES:
        return {"metric": _METRIC, "status": "partial", "reason": "output_limit", "files": []}
    return report
