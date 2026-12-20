"""Report new direct module-body call statements without executing source."""

import ast
import json
import subprocess
from collections import Counter
from typing import TypedDict

from .git_change_inventory import ChangedPath, LocalGit
from .python_imports import parse_python_source
from .quality import MAX_SOURCE_BYTES

_MAX_REPORT_BYTES = 32 * 1024
_REGULAR = {"100644", "100755"}


class CallLocation(TypedDict):
    file: str
    line: int


class UnverifiedFile(TypedDict):
    file: str
    side: str
    reason: str


def _read_calls(repository: LocalGit, oid: str) -> tuple[list[tuple[str, int]], str | None]:
    try:
        tree, issues = parse_python_source(repository.blob(oid, MAX_SOURCE_BYTES))
        if tree is None:
            return [], min(issues, default="source_unavailable")
        return [(ast.dump(statement.value), statement.lineno) for statement in tree.body
                if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)], None
    except (OSError, ValueError, subprocess.SubprocessError):
        return [], "source_unavailable"
    except (RecursionError, MemoryError):
        return [], "source_too_complex"


def _extra_calls(before: list[tuple[str, int]], after: list[tuple[str, int]], path: str) -> list[CallLocation]:
    remaining = Counter(signature for signature, _ in before)
    added: list[CallLocation] = []
    for signature, line in after:
        if remaining[signature]:
            remaining[signature] -= 1
        else:
            added.append({"file": path, "line": line})
    return added


def _compare_file(repository: LocalGit, change: ChangedPath) -> tuple[list[CallLocation], list[UnverifiedFile]]:
    added = change.status == "added"
    if change.result_mode not in _REGULAR or (not added and change.base_mode not in _REGULAR):
        return [], [{"file": change.path, "side": "both", "reason": "unsupported_file_change"}]
    before, before_issue = ([], None) if added else _read_calls(repository, change.base_blob)
    after, after_issue = _read_calls(repository, change.result_blob)
    issues: list[UnverifiedFile] = [
        {"file": change.path, "side": side, "reason": issue}
        for side, issue in (("before", before_issue), ("after", after_issue)) if issue is not None
    ]
    return ([] if issues else _extra_calls(before, after, change.path)), issues


def compare_module_calls(repository: LocalGit, changes: list[ChangedPath]) -> dict[str, object]:
    """Compare call occurrences per path; never infer runtime behavior or moves."""
    candidates = [change for change in changes if change.status != "deleted" and change.path.endswith(".py")]
    added: list[CallLocation] = []
    issues: list[UnverifiedFile] = []
    for change in sorted(candidates, key=lambda value: value.path):
        findings, unverified = _compare_file(repository, change)
        added.extend(findings)
        issues.extend(unverified)
    result: dict[str, object] = {
        "scope": "changed_python_module_body_calls",
        "status": "partial" if issues else "measured" if candidates else "not_applicable",
        "unverified": issues, "added": [] if issues else added,
    }
    if len(json.dumps(result, ensure_ascii=True, separators=(",", ":"))) > _MAX_REPORT_BYTES:
        return {**result, "status": "partial", "reason": "output_limit", "unverified": [], "added": []}
    return result
