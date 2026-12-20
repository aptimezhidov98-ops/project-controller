"""Report gone lexical test locations, not runtime test discovery or coverage."""

import json
from typing import TypedDict

from .python_function_inventory import FunctionFile

_MAX_REPORT_BYTES = 32 * 1024


class TestLocation(TypedDict):
    file: str
    function: str
    line: int


def is_test_path(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return path.startswith("tests/") and name.startswith("test_") and name.endswith(".py")


def _removed_tests(files: list[FunctionFile]) -> list[TestLocation]:
    return [
        {"file": file.path, "function": name, "line": file.before[name].line}
        for file in sorted(files, key=lambda value: value.path)
        for name in sorted(file.before.keys() - file.after.keys())
        if name.count(".") <= 1 and name.rsplit(".", 1)[-1].startswith("test_")
    ]


def compare_tests(files: list[FunctionFile]) -> dict[str, object]:
    candidates = [file for file in files if is_test_path(file.path)]
    issues = [{"file": file.path, "side": side, "reason": issue}
              for file in candidates for side, issue in (
                  ("both", file.file_issue), ("before", file.before_issue), ("after", file.after_issue))
              if issue is not None]
    result: dict[str, object] = {
        "scope": "changed_conventional_python_test_files",
        "status": "partial" if issues else "measured" if candidates else "not_applicable",
        "unverified": issues, "removed": [] if issues else _removed_tests(candidates),
    }
    if len(json.dumps(result, ensure_ascii=True, separators=(",", ":"))) > _MAX_REPORT_BYTES:
        return {**result, "status": "partial", "reason": "output_limit", "unverified": [], "removed": []}
    return result
