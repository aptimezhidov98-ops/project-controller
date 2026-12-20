"""Render a bounded, local-only brief from exact Git and Python evidence."""

import json
from collections.abc import Iterator

from .diff_complexity import FunctionChange, compare_function_file
from .git_change_inventory import ChangedPath, LocalGit
from .handoff import looks_sensitive
from .python_function_inventory import FunctionFile, read_function_diffs

_MAX_BYTES = 4096
_MAX_LABEL_CHARS = 512


def _label(value: str) -> str:
    if len(value) > _MAX_LABEL_CHARS or looks_sensitive(value):
        return "[name omitted]"
    # ASCII escaping keeps repository labels on one line and out of terminal control sequences.
    return json.dumps(value, ensure_ascii=True)


def _function_line(path: str, function: FunctionChange) -> str:
    before, after = function["before_line"], function["after_line"]
    return (f'  {path}: {_label(function["name"])} ({function["change"]}; '
            f'before line {before or "-"}; after line {after or "-"}).')


def _details(changes: list[ChangedPath], files: dict[str, FunctionFile]) -> Iterator[str]:
    for change in changes:
        path = _label(change.path)
        file = files.get(change.path)
        if file is None:
            yield f"- {path} ({change.status}): non-Python; not analyzed."
            continue
        observed = compare_function_file(file)
        if observed["reason"] is not None:
            yield f'- {path} ({change.status}): unverified ({observed["reason"]}).'
            continue
        yield f'- {path} ({change.status}): {len(observed["functions"])} changed function definitions.'
        for function in observed["functions"]:
            yield _function_line(path, function)


def _bounded(header: list[str], details: Iterator[str]) -> str:
    lines = header.copy()
    # Count CRLF so the same brief fits even with Windows newline translation.
    # The footer also has reserved space (at most 256 paths with bounded functions).
    remaining = _MAX_BYTES - sum(len(line) + 2 for line in header) - 48
    omitted = 0
    for line in details:
        cost = len(line) + 2
        if not omitted and cost <= remaining:
            lines.append(line)
            remaining -= cost
        else:
            omitted += 1
    if omitted:
        lines.append(f"Omitted detail lines: {omitted}.")
    return "\n".join(lines)


def render_change_context(repository: LocalGit, base: str, result: str, changes: list[ChangedPath]) -> str:
    """List file changes and bounded Python definitions without printing or running source."""
    files = {file.path: file for file in read_function_diffs(repository, changes, with_body=False)}
    unverified = sum(any((file.file_issue, file.before_issue, file.after_issue)) for file in files.values())
    header = [
        "Local change context (Git). CI not checked.",
        f"Base: {base}",
        f"Result: {result}",
        f"Changed files: {len(changes)}. Python files unverified: {unverified}.",
        f"Non-Python files not analyzed: {len(changes) - len(files)}.",
        "Scope: changed Python function definitions only; source, callers and coverage are not included.",
    ]
    return _bounded(header, _details(changes, files))
