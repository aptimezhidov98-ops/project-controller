"""Render a bounded, local-only brief from exact Git and Python evidence."""

import json
from collections.abc import Iterator

from .context_imports import ContextImports, ImportHint, locate_context_imports
from .diff_complexity import ComplexityFile, FunctionChange, compare_function_file
from .diff_test_loss import is_test_path
from .git_change_inventory import ChangedPath, LocalGit
from .handoff import looks_sensitive
from .python_function_inventory import read_function_diffs

_MAX_BYTES = 4096
# The brief is advisory; stricter assessment and quality parsers keep their default budget.
_MAX_SOURCE_TOKENS = 4096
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


def _details(changes: list[ChangedPath], files: dict[str, ComplexityFile]) -> Iterator[str]:
    for change in changes:
        path = _label(change.path)
        observed = files.get(change.path)
        if observed is None:
            yield f"- {path} ({change.status}): non-Python; not analyzed."
            continue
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


def _hint_header(scan: ContextImports) -> str:
    if scan.listing_unavailable:
        return "Direct import hints: incomplete (tree listing unavailable); not calls or test coverage."
    incomplete = scan.unverified or scan.ambiguous or scan.unavailable_targets or scan.scanned < scan.total
    status = "incomplete" if incomplete else "within static scope"
    return (f"Direct import hints: {len(scan.hints)}; {status}; "
            f"{scan.scanned} of {scan.total} Python files inspected; "
            f"unverified files: {scan.unverified}; ambiguous targets: {scan.ambiguous}; "
            f"unavailable targets: {scan.unavailable_targets}; not calls or test coverage.")


def _import_details(hints: list[ImportHint]) -> Iterator[str]:
    for hint in hints:
        kind = "Possible test" if is_test_path(hint.path) else "Import"
        yield f"{kind}: {_label(hint.path)}:{hint.line} -> {_label(hint.symbol)}."


def render_change_context(repository: LocalGit, base: str, result: str, changes: list[ChangedPath], *,
                          import_tree: str | None = None) -> str:
    """List file changes and bounded Python definitions without printing or running source."""
    files = {file.path: compare_function_file(file)
             for file in read_function_diffs(repository, changes, with_body=False, max_tokens=_MAX_SOURCE_TOKENS)}
    unverified = sum(file["reason"] is not None for file in files.values())
    header = [
        "Local change context (Git). CI not checked.",
        f"Base: {base}",
        f"Result: {result}",
        f"Changed files: {len(changes)}. Python files unverified: {unverified}.",
        f"Non-Python files not analyzed: {len(changes) - len(files)}.",
        "Scope: changed Python function definitions only; source, callers and coverage are not included.",
    ]
    if import_tree is None:
        return _bounded(header, _details(changes, files))
    scan = locate_context_imports(repository, import_tree, list(files.values()), max_tokens=_MAX_SOURCE_TOKENS)
    header.append(_hint_header(scan))
    return _bounded(header, _combined_details(changes, files, scan.hints))


def _combined_details(changes: list[ChangedPath], files: dict[str, ComplexityFile],
                      hints: list[ImportHint]) -> Iterator[str]:
    yield from _details(changes, files)
    yield from _import_details(hints)
