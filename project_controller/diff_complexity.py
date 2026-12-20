"""Compare selected syntax branch counts for changed Python functions."""

import json
from typing import TypedDict

from .python_function_inventory import Function, FunctionFile

_MAX_REPORT_BYTES = 32 * 1024
_METRIC = "python_branch_points_v1"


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


def compare_function_file(file: FunctionFile) -> ComplexityFile:
    issue = file.file_issue or file.before_issue or file.after_issue
    if issue is not None:
        return {"path": file.path, "status": "unverified", "reason": issue, "functions": []}
    return {"path": file.path, "status": "compared", "reason": None,
            "functions": _compare_functions(file.before, file.after)}


def compare_complexity(files: list[FunctionFile]) -> dict[str, object]:
    """Advisory only: this result cannot promote or block a separate assessment."""
    rows = [compare_function_file(file) for file in files]
    status = "not_applicable" if not rows else "partial" if any(row["status"] != "compared" for row in rows) else "measured"
    report: dict[str, object] = {"metric": _METRIC, "status": status, "files": rows}
    if len(json.dumps(report, ensure_ascii=True, separators=(",", ":"))) > _MAX_REPORT_BYTES:
        return {"metric": _METRIC, "status": "partial", "reason": "output_limit", "files": []}
    return report
