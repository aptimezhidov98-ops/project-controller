"""Compare bounded call syntax at two fixed Python definition-time sites."""

import ast
import json
import subprocess
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal, TypedDict

from .advisory_syntax import AdvisorySyntax, read_syntax
from .git_change_inventory import ChangedPath, LocalGit
from .python_imports import MAX_TOKENS

_MAX_REPORT_BYTES = 32 * 1024
_REGULAR = {"100644", "100755"}
_Site = Literal["module_body", "default"]


class CallLocation(TypedDict):
    file: str
    line: int


class DefaultLocation(CallLocation):
    role: str


class UnverifiedFile(TypedDict):
    file: str
    side: str
    reason: str


@dataclass(frozen=True)
class _Occurrence:
    # Private syntax/identifiers are used only for matching, never returned.
    identity: tuple[str, ...]
    line: int
    role: str | None = None


def _defaults(args: ast.arguments) -> Iterator[tuple[ast.arg, ast.Call, str]]:
    positional = [*args.posonlyargs, *args.args]
    # Positional defaults align with the suffix, keyword-only defaults use None placeholders.
    for arg, value in zip(positional[len(positional) - len(args.defaults):], args.defaults):
        if isinstance(value, ast.Call):
            yield arg, value, "positional_default"
    for arg, value_or_none in zip(args.kwonlyargs, args.kw_defaults):
        if isinstance(value_or_none, ast.Call):
            yield arg, value_or_none, "keyword_only_default"


def _default_calls(tree: ast.Module) -> tuple[list[_Occurrence], str | None]:
    found: list[_Occurrence] = []
    definitions: set[str] = set()
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name in definitions:
            return [], "ambiguous_definition"
        definitions.add(node.name)
        args = node.args
        parameters = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
        names = [arg.arg for arg in parameters if arg is not None]
        if len(set(names)) != len(names):
            return [], "ambiguous_parameter"
        for arg, call, role in _defaults(args):
            found.append(_Occurrence((node.name, arg.arg, role, ast.dump(call)), call.lineno, role))
    return found, None


def _read_calls(repository: LocalGit, oid: str, site: _Site, advisory: AdvisorySyntax | None) -> tuple[list[_Occurrence], str | None]:
    try:
        _, tree, issues = read_syntax(repository, oid, max_tokens=MAX_TOKENS, advisory=advisory)
        if tree is None:
            return [], min(issues, default="source_unavailable")
        if site == "default":
            return _default_calls(tree)
        return [_Occurrence((ast.dump(statement.value),), statement.lineno) for statement in tree.body
                if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)], None
    except (OSError, ValueError, subprocess.SubprocessError):
        return [], "source_unavailable"
    except (RecursionError, MemoryError):
        return [], "source_too_complex"


def _extra_calls(before: list[_Occurrence], after: list[_Occurrence], path: str) -> list[CallLocation]:
    remaining = Counter(call.identity for call in before)
    added: list[CallLocation] = []
    for call in after:
        if remaining[call.identity]:
            remaining[call.identity] -= 1
        elif call.role is None:
            added.append({"file": path, "line": call.line})
        else:
            added.append(DefaultLocation(file=path, line=call.line, role=call.role))
    return added


def _compare_file(repository: LocalGit, change: ChangedPath,
                  site: _Site, advisory: AdvisorySyntax | None) -> tuple[list[CallLocation], list[UnverifiedFile]]:
    added = change.status == "added"
    if change.result_mode not in _REGULAR or (not added and change.base_mode not in _REGULAR):
        return [], [{"file": change.path, "side": "both", "reason": "unsupported_file_change"}]
    before, before_issue = ([], None) if added else _read_calls(repository, change.base_blob, site, advisory)
    after, after_issue = _read_calls(repository, change.result_blob, site, advisory)
    issues: list[UnverifiedFile] = [
        {"file": change.path, "side": side, "reason": issue}
        for side, issue in (("before", before_issue), ("after", after_issue)) if issue is not None
    ]
    return ([] if issues else _extra_calls(before, after, change.path)), issues


def _compare(repository: LocalGit, changes: list[ChangedPath], site: _Site, advisory: AdvisorySyntax | None) -> dict[str, object]:
    candidates = [change for change in changes if change.status != "deleted" and change.path.endswith(".py")]
    added: list[CallLocation] = []
    issues: list[UnverifiedFile] = []
    for change in sorted(candidates, key=lambda value: value.path):
        findings, unverified = _compare_file(repository, change, site, advisory)
        added.extend(findings)
        issues.extend(unverified)
    result: dict[str, object] = {
        "scope": "changed_python_module_body_calls" if site == "module_body" else "changed_python_definition_defaults",
        "status": "partial" if issues else "measured" if candidates else "not_applicable",
        "unverified": issues, "added": [] if issues else added,
    }
    if site == "default":
        result["added_count"] = None if issues else len(added)
    if len(json.dumps(result, ensure_ascii=True, separators=(",", ":"))) > _MAX_REPORT_BYTES:
        if site == "default":
            result["added_count"] = None
        return {**result, "status": "partial", "reason": "output_limit", "unverified": [], "added": []}
    return result


def compare_module_calls(repository: LocalGit, changes: list[ChangedPath], *,
                         advisory: AdvisorySyntax | None = None) -> dict[str, object]:
    """Compare standalone module-body calls, without inferring runtime behavior or moves."""
    return _compare(repository, changes, "module_body", advisory)


def compare_default_calls(repository: LocalGit, changes: list[ChangedPath], *,
                         advisory: AdvisorySyntax | None = None) -> dict[str, object]:
    """Compare direct default calls by path, definition name, parameter name, role and syntax."""
    return _compare(repository, changes, "default", advisory)
