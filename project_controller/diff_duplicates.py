"""Report growth of exact function-body repeats within the compared Python paths."""

import json
from collections import Counter, defaultdict
from typing import TypedDict

from .python_function_inventory import Function, FunctionFile

_SCOPE = "changed_python_files"
_METRIC = "python_exact_function_body_v1"
_MAX_REPORT_BYTES = 32 * 1024


class Location(TypedDict):
    file: str
    function: str
    line: int


class Repeat(TypedDict):
    change: str
    before_count: int
    after_count: int
    locations: list[Location]


def _before_counts(files: list[FunctionFile]) -> Counter[str]:
    return Counter(function.body_signature
                   for file in files for function in file.before.values()
                   if function.body_signature is not None)


def _members(path: str, functions: dict[str, Function]) -> list[tuple[str, Location]]:
    return [(function.body_signature, {"file": path, "function": name, "line": function.line})
            for name, function in sorted(functions.items()) if function.body_signature is not None]


def _growing_groups(files: list[FunctionFile]) -> list[Repeat]:
    before = _before_counts(files)
    after: dict[str, list[Location]] = defaultdict(list)
    for file in sorted(files, key=lambda value: value.path):
        for signature, location in _members(file.path, file.after):
            after[signature].append(location)
    return [{"change": "new" if before[key] < 2 else "expanded",
             "before_count": before[key], "after_count": len(members), "locations": members}
            for key, members in after.items() if len(members) >= 2 and len(members) > before[key]]


def compare_duplicates(files: list[FunctionFile]) -> dict[str, object]:
    """With a missing side, no group is confirmed to have grown."""
    issues = [{"file": item.path, "side": side, "reason": issue}
              for item in files for side, issue in (
                  ("both", item.file_issue), ("before", item.before_issue), ("after", item.after_issue))
              if issue is not None]
    result: dict[str, object] = {
        "metric": _METRIC, "scope": _SCOPE, "status": "partial" if issues else "measured" if files else "not_applicable",
        "unverified": issues, "findings": [] if issues else _growing_groups(files),
    }
    if len(json.dumps(result, ensure_ascii=True, separators=(",", ":"))) > _MAX_REPORT_BYTES:
        return {**result, "status": "partial", "reason": "output_limit", "unverified": [], "findings": []}
    return result
