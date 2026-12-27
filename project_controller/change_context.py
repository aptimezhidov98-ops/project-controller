"""Render a bounded, local-only brief from exact Git and Python evidence."""

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from itertools import chain

from .context_imports import (
    ContextImports,
    ImportHint,
    ReadMode,
    locate_context_imports,
)
from .context_parse_reuse import ContextParseReuse, ParseMode, ParseStats
from .diff_complexity import ComplexityFile, FunctionChange, compare_function_file
from .diff_test_loss import is_test_path
from .git_change_inventory import ChangedPath, LocalGit
from .handoff import looks_sensitive
from .python_call_hints import UseHint
from .python_function_inventory import FunctionFile, read_function_diffs
from .python_imports import CONTEXT_MAX_TOKENS as _MAX_SOURCE_TOKENS

CONTEXT_MAX_BYTES = 4096
_MAX_LABEL_CHARS = 512
_OMITTED_LABEL = "[name omitted]"


def visible_context_label(value: str) -> bool:
    return len(value) <= _MAX_LABEL_CHARS and not looks_sensitive(value)


def _label(value: str) -> str:
    if not visible_context_label(value):
        return _OMITTED_LABEL
    # ASCII escaping keeps repository labels on one line and out of terminal control sequences.
    return json.dumps(value, ensure_ascii=True)


def function_detail_line(path: str, function: FunctionChange) -> str:
    before, after = function["before_line"], function["after_line"]
    return (f'  {_label(path)}: {_label(function["name"])} ({function["change"]}; '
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
            yield function_detail_line(change.path, function)


def _detail_capacity(header: list[str]) -> int:
    # Rendered lines are ASCII. Count CRLF so Windows fits and leave room for the omission footer.
    return CONTEXT_MAX_BYTES - sum(len(line) + 2 for line in header) - 48


def _bounded(header: list[str], details: Iterator[str]) -> tuple[str, set[str]]:
    lines = header.copy()
    visible: set[str] = set()
    remaining = _detail_capacity(header)
    omitted = 0
    for line in details:
        cost = len(line) + 2
        if not omitted and cost <= remaining:
            lines.append(line)
            visible.add(line)
            remaining -= cost
        else:
            omitted += 1
    if omitted:
        lines.append(f"Omitted detail lines: {omitted}.")
    return "\n".join(lines), visible


def _hint_header(scan: ContextImports) -> str:
    if scan.listing_unavailable:
        return "Direct import hints: incomplete (tree listing unavailable); not calls or test coverage."
    status = "incomplete" if scan.incomplete else "within static scope"
    return (f"Direct import hints: {len(scan.hints)}; {status}; "
            f"{scan.scanned} of {scan.total} Python files inspected; "
            f"unverified files: {scan.unverified}; ambiguous targets: {scan.ambiguous}; "
            f"unavailable targets: {scan.unavailable_targets}; not calls or test coverage.")


def import_detail_line(hint: ImportHint) -> str:
    kind = "Possible test" if is_test_path(hint.path) else "Import"
    return f"{kind}: {_label(hint.path)}:{hint.line} -> {_label(hint.symbol)}."


def _use_detail(hint: UseHint) -> str:
    kind = "Syntactic call" if hint.kind == "call" else "Static reference"
    tags = [label for present, label in ((is_test_path(hint.path), "possible test"),
                                        (hint.via_alias, "alias")) if present]
    suffix = f" ({', '.join(tags)})" if tags else ""
    return f"{kind}{suffix}: {_label(hint.path)}:{hint.line} -> {_label(hint.symbol)}."


def _use_header(scan: ContextImports) -> str:
    calls = sum(hint.kind == "call" for hint in scan.uses)
    status = "incomplete" if scan.incomplete or scan.unknown_uses else "within static scope"
    return (f"Static use hints: {calls} syntactic calls, {len(scan.uses) - calls} references; {status}; "
            f"unknown files: {scan.unknown_uses}; not execution or test coverage.")


def _reserved_hints(header: list[str], hints: list[ImportHint], visible: set[str]) -> dict[int, str]:
    """When needed, keep one short readable row per available category."""
    candidates: dict[bool, tuple[int, str]] = {}
    covered: set[bool] = set()
    for index, hint in enumerate(hints):
        if _OMITTED_LABEL in (_label(hint.path), _label(hint.symbol)):
            continue
        line = import_detail_line(hint)
        category = is_test_path(hint.path)
        if line in visible:
            covered.add(category)
        current = candidates.get(category)
        if current is None or len(line) < len(current[1]):
            candidates[category] = index, line
    if candidates.keys() <= covered:
        return {}
    # Stable first-seen category order; choose the smallest row per category to
    # preserve as many details as possible without widening the report.
    remaining = _detail_capacity(header)
    reserved: dict[int, str] = {}
    for index, line in sorted(candidates.values()):
        cost = len(line) + 2
        if cost <= remaining:
            reserved[index] = line
            remaining -= cost
    return reserved


def _bounded_with_hints(header: list[str], changes: list[ChangedPath], files: dict[str, ComplexityFile],
                        scan: ContextImports) -> str:
    hints = scan.hints
    baseline, visible = _bounded(header, chain(map(_use_detail, scan.uses), _details(changes, files),
                                               map(import_detail_line, hints)))
    reserved = _reserved_hints(header, hints, visible)
    if not reserved:
        return baseline
    remainder = (import_detail_line(hint) for index, hint in enumerate(hints) if index not in reserved)
    return _bounded(header, chain(reserved.values(), map(_use_detail, scan.uses), _details(changes, files), remainder))[0]


@dataclass(frozen=True)
class ContextObservation:
    inventory: list[FunctionFile]
    scan: ContextImports | None
    brief: str
    changed_unverified: int
    parse_stats: ParseStats | None = field(default=None, compare=False)
    focus_file: ComplexityFile | None = field(default=None, compare=False)

    @property
    def incomplete(self) -> bool:
        return bool(self.changed_unverified or (self.scan is not None and (self.scan.incomplete or self.scan.unknown_uses)))


def observe_change_context(repository: LocalGit, base: str, result: str, changes: list[ChangedPath], *,
                           import_tree: str | None = None, mode: ReadMode = "auto",
                           static_calls: bool = False, parse_mode: ParseMode | None = None,
                           focus_file: str | None = None, prefer_changed_importers: bool = False) -> ContextObservation:
    """List file changes and bounded Python definitions without printing or running source."""
    reuse = (ContextParseReuse(import_tree, parse_mode, repository.deadline)
             if parse_mode is not None and import_tree is not None else None)
    inventory = read_function_diffs(repository, changes, with_body=False, max_tokens=_MAX_SOURCE_TOKENS, reuse=reuse)
    files = {file.path: compare_function_file(file) for file in inventory}
    unverified = sum(file["reason"] is not None for file in files.values())
    header = [
        "Local change context (Git). CI not checked.",
        f"Base: {base}",
        f"Result: {result}",
        f"Changed files: {len(changes)}. Python files unverified: {unverified}.",
        f"Non-Python files not analyzed: {len(changes) - len(files)}.",
        ("Scope: changed Python definitions and bounded lexical hints; source and runtime callers not included."
         if static_calls else "Scope: changed Python function definitions only; source, callers and coverage are not included."),
    ]
    if import_tree is None:
        return ContextObservation(inventory, None, _bounded(header, _details(changes, files))[0], unverified)
    scan = locate_context_imports(repository, import_tree, list(files.values()), max_tokens=_MAX_SOURCE_TOKENS,
                                  mode=mode, static_calls=static_calls, reuse=reuse, focus_file=focus_file,
                                  prefer_changed_importers=prefer_changed_importers)
    header.append(_hint_header(scan))
    if prefer_changed_importers:
        header.append("Import selection: changed-first.")
    if static_calls:
        header.append(_use_header(scan))
    return ContextObservation(inventory, scan, _bounded_with_hints(header, changes, files, scan), unverified,
                              reuse.stats() if reuse is not None else None,
                              files.get(focus_file) if focus_file is not None else None)


def render_change_context(repository: LocalGit, base: str, result: str, changes: list[ChangedPath], *,
                          import_tree: str | None = None, mode: ReadMode = "auto", static_calls: bool = False,
                          parse_mode: ParseMode | None = None, prefer_changed_importers: bool = False) -> str:
    return observe_change_context(repository, base, result, changes, import_tree=import_tree, mode=mode,
                                  static_calls=static_calls, parse_mode=parse_mode,
                                  prefer_changed_importers=prefer_changed_importers).brief
