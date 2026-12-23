"""Render a bounded manifest of pinned local source observations, never their contents."""

import json
from collections import Counter
from dataclasses import dataclass
from typing import Literal, TypedDict

from .context_imports import ReadMode, observe_scan_sources
from .diff_complexity import compare_function_file
from .git_change_inventory import ChangedPath, LocalGit
from .python_function_inventory import FunctionFile, read_function_diffs
from .python_imports import CONTEXT_MAX_TOKENS
from .source_paths import permitted_manifest_path

MANIFEST_MAX_BYTES = 4096
_CHANGED = ("filtered_path", "deleted", "unsupported_type_or_mode", "read_unavailable_or_size_limit",
            "analysis_limited", "unparseable_or_unsupported_source", "analyzed")
_SCAN = ("filtered_path", "no_applicable_target", "target_resolution_unavailable", "omitted_file_cap", "unsupported_tree_entry",
         "not_attempted_deadline", "read_unavailable_or_size_limit", "parse_limit",
         "unparseable_or_unsupported_source", "inspected_partial", "inspected")


@dataclass(frozen=True)
class ContextPins:
    base_commit: str
    base_tree: str
    result_commit: str
    result_tree: str


class ManifestRow(TypedDict):
    source: Literal["changed", "python_scan"]
    path: str
    reason: str


def _change_reason(change: ChangedPath, file: FunctionFile | None) -> str:
    if not permitted_manifest_path(change.path):
        return "filtered_path"
    if change.status == "deleted":
        return "deleted"
    if file is None or file.file_issue:
        return "unsupported_type_or_mode"
    issues = {file.before_issue, file.after_issue} - {None}
    if "source_unavailable" in issues:
        return "read_unavailable_or_size_limit"
    if issues & {"source_too_complex", "function_limit", "ambiguous_function_name"}:
        return "analysis_limited"
    return "unparseable_or_unsupported_source" if issues else "analyzed"


def _changed_sources(changes: list[ChangedPath], files: list[FunctionFile]
                     ) -> tuple[dict[str, object], list[ManifestRow]]:
    analyzed = {file.path: file for file in files}
    counts: Counter[str] = Counter()
    rows: list[ManifestRow] = []
    for change in sorted(changes, key=lambda item: item.path):
        reason = _change_reason(change, analyzed.get(change.path))
        counts[reason] += 1
        if reason != "filtered_path":
            rows.append({"source": "changed", "path": change.path, "reason": reason})
    return {"total": len(changes), "counts": {key: counts[key] for key in _CHANGED}}, rows


def _scan_sources(repository: LocalGit, pins: ContextPins, files: list[FunctionFile], *,
                  imports: bool, mode: ReadMode) -> tuple[dict[str, object], list[ManifestRow]]:
    if not imports:
        return {"state": "not_requested", "total": None, "counts": None, "target_resolution": None}, []
    observed = observe_scan_sources(repository, pins.result_tree, [compare_function_file(file) for file in files],
                                    max_tokens=CONTEXT_MAX_TOKENS, mode=mode)
    if observed is None:
        return {"state": "unavailable", "total": None, "counts": None, "target_resolution": None}, []
    rows: list[ManifestRow] = [{"source": "python_scan", "path": path, "reason": reason}
                        for path, reason in sorted(observed.details.items())]
    targets = observed.targets
    resolution = {"state": targets.state, "resolved_modules": targets.resolved_modules,
                  "ambiguous_files": targets.ambiguous_files, "unavailable_files": targets.unavailable_files}
    return {"state": "enumerated", "total": observed.total, "target_resolution": resolution,
            "counts": {key: observed.counts[key] for key in _SCAN}}, rows


def _bounded_report(summary: dict[str, object], rows: list[ManifestRow]) -> str:
    """Select the longest canonical prefix whose final JSON, including counters, fits."""
    def encode(shown: int) -> str:
        detail = {"eligible": len(rows), "shown": shown, "omitted_byte_cap": len(rows) - shown, "rows": rows[:shown]}
        return json.dumps({**summary, "detail_rows": detail}, ensure_ascii=True, separators=(",", ":"))

    low, high = 0, len(rows)
    while low < high:
        middle = (low + high + 1) // 2
        if len(encode(middle)) + 2 <= MANIFEST_MAX_BYTES:
            low = middle
        else:
            high = middle - 1
    return encode(low)


@dataclass(frozen=True)
class ManifestSnapshot:
    summary: dict[str, object]
    rows: list[ManifestRow]


def observe_source_manifest(repository: LocalGit, pins: ContextPins, changes: list[ChangedPath], *,
                           imports: bool, mode: ReadMode = "auto") -> ManifestSnapshot:
    """Use the ordinary bounded inventories once each; do not read deleted or filtered inputs."""
    allowed = [change for change in changes if permitted_manifest_path(change.path) and change.status != "deleted"]
    files = read_function_diffs(repository, allowed, with_body=False, max_tokens=CONTEXT_MAX_TOKENS)
    changed, changed_rows = _changed_sources(changes, files)
    scan, scan_rows = _scan_sources(repository, pins, files, imports=imports, mode=mode)
    summary = {"schema_version": 1, "kind": "context_source_manifest", "base_commit": pins.base_commit,
               "base_tree": pins.base_tree, "result_commit": pins.result_commit, "result_tree": pins.result_tree,
               "changed": changed, "python_scan": scan, "authorization": "not_evaluated", "acceptance": "not_evaluated"}
    return ManifestSnapshot(summary, changed_rows + scan_rows)


def render_source_manifest(repository: LocalGit, pins: ContextPins, changes: list[ChangedPath], *,
                           imports: bool, mode: ReadMode = "auto") -> str:
    snapshot = observe_source_manifest(repository, pins, changes, imports=imports, mode=mode)
    return _bounded_report(snapshot.summary, snapshot.rows)
