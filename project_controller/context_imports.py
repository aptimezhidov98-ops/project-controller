"""Find bounded literal imports and optional lexical uses in one exact local tree."""

import subprocess
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from time import monotonic
from typing import Literal

from .context_parse_reuse import ContextParseReuse, ParseResult
from .diff_complexity import ComplexityFile
from .diff_test_loss import is_test_path
from .git_change_inventory import LocalGit, TreePythonFile
from .python_call_hints import StaticUses, UseHint, inspect_static_uses
from .python_imports import ImportRef, collect_tree_imports, parse_python_source
from .quality import MAX_SOURCE_BYTES
from .source_paths import permitted_manifest_path

_MAX_SCAN_FILES = 48
_MIN_BATCH_FILES = 10
_UNAVAILABLE = (OSError, ValueError, subprocess.SubprocessError)

ReadMode = Literal["auto", "sequential"]
ReadRoute = Literal["batch", "sequential", "not_run"]


@dataclass(frozen=True)
class ImportHint:
    path: str
    line: int
    symbol: str


TargetState = Literal["resolved", "ambiguous_module", "unavailable_target", "no_result_side_top_level_changes"]


@dataclass(frozen=True)
class FocusTarget:
    state: TargetState
    symbols: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ContextImports:
    hints: list[ImportHint]
    scanned: int = 0
    total: int = 0
    unverified: int = 0
    ambiguous: int = 0
    unavailable_targets: int = 0
    listing_unavailable: bool = False
    selection: tuple[TreePythonFile, ...] = ()
    mode_used: ReadRoute = field(default="not_run", compare=False)
    uses: list[UseHint] = field(default_factory=list)
    unknown_uses: int = 0
    focus: FocusTarget | None = None

    @property
    def incomplete(self) -> bool:
        return bool(self.listing_unavailable or self.unverified or self.ambiguous
                    or self.unavailable_targets or self.scanned < self.total)


def _module(path: str) -> str | None:
    parts = path.removesuffix(".py").split("/")
    if parts[-1] == "__init__":
        parts.pop()
    if not parts or not all(part.isascii() and part.isidentifier() for part in parts):
        return None
    return ".".join(parts)


def _target(row: ComplexityFile, counts: Counter[str | None]) -> tuple[TargetState, str | None, set[str]]:
    if row["reason"] is not None:
        return "unavailable_target", None, set()
    names = {function["name"] for function in row["functions"]
             if "." not in function["name"] and function["change"] != "removed"}
    if not names:
        return "no_result_side_top_level_changes", None, names
    module = _module(row["path"])
    if module is None:
        return "unavailable_target", None, names
    return ("resolved" if counts[module] == 1 else "ambiguous_module"), module, names


def _targets(changed: list[ComplexityFile], files: list[TreePythonFile], *, focus_file: str | None = None
             ) -> tuple[dict[str, set[str]], int, int, FocusTarget | None]:
    counts = Counter(_module(file.path) for file in files)
    targets: dict[str, set[str]] = {}
    states: Counter[TargetState] = Counter()
    focus = None
    for row in changed:
        state, module, names = _target(row, counts)
        states[state] += 1
        if state == "resolved" and module is not None:
            targets[module] = names
        if focus_file == row["path"]:
            symbols = frozenset(f"{module}.{name}" for name in names) if state == "resolved" else frozenset()
            focus = FocusTarget(state, symbols)
    return targets, states["ambiguous_module"], states["unavailable_target"], focus


def _matching_imports(path: str, refs: list[ImportRef], targets: dict[str, set[str]]) -> list[ImportHint]:
    matched: dict[str, int] = {}
    for ref in refs:
        for name in set(ref.members) & targets.get(ref.module, set()):
            symbol = f"{ref.module}.{name}"
            matched[symbol] = min(ref.line, matched.get(symbol, ref.line))
    return [ImportHint(path, line, symbol) for symbol, line in sorted(matched.items())]


@dataclass(frozen=True)
class _FileObservation:
    imports: list[ImportHint]
    reason: str
    uses: StaticUses

    @property
    def unverified(self) -> bool:
        return self.reason != "inspected"


def _inspect_file(read_blob: Callable[[str], bytes | None], file: TreePythonFile, targets: dict[str, set[str]], *,
                  max_tokens: int, deadline: float | None,
                  parse: Callable[[TreePythonFile, bytes, int], ParseResult] | None = None) -> _FileObservation:
    unknown = StaticUses(unknown=deadline is not None)
    missing = _FileObservation([], "read_unavailable_or_size_limit", unknown)
    try:
        data = read_blob(file.blob) if file.blob else None
        if data is None or (deadline is not None and monotonic() >= deadline):
            return missing
        tree, parse_issues = (parse(file, data, max_tokens) if parse is not None
                              else parse_python_source(data, max_tokens=max_tokens))
        if tree is None:
            reason = "parse_limit" if "source_too_complex" in parse_issues else "unparseable_or_unsupported_source"
            return _FileObservation([], reason, unknown)
        refs, issues = collect_tree_imports(tree, file.path)
        partial = bool(issues) or any("*" in ref.members for ref in refs)
        uses = (inspect_static_uses(tree, file.path, targets, import_uncertain=partial)
                if deadline is not None else StaticUses())
        if deadline is not None and monotonic() >= deadline:
            return missing
        return _FileObservation(_matching_imports(file.path, refs, targets),
                                "inspected_partial" if partial else "inspected", uses)
    except _UNAVAILABLE:
        return missing


def _take_scan_group(group: list[TreePythonFile], slots: int, preferred_paths: frozenset[str]) -> list[TreePythonFile]:
    if not preferred_paths or len(group) <= slots:
        return group[:slots]
    # The group is already in path order: stable sort breaks priority ties by full path.
    ranked = sorted(group, key=lambda file: file.path not in preferred_paths)
    return sorted(ranked[:slots], key=lambda file: file.path)


def _select_scan_files(files: list[TreePythonFile], *, preferred_paths: frozenset[str] = frozenset()) -> list[TreePythonFile]:
    """Share limited slots without changing the order of reported hints."""
    tests: list[TreePythonFile] = []
    ordinary: list[TreePythonFile] = []
    for file in sorted(files, key=lambda item: item.path):
        group = tests if is_test_path(file.path) else ordinary
        group.append(file)
    # This is the subset from alternating tests and ordinary files, starting with a test.
    # Return it in the existing tests-first presentation order.
    test_count = min(len(tests), max((_MAX_SCAN_FILES + 1) // 2, _MAX_SCAN_FILES - len(ordinary)))
    return (_take_scan_group(tests, test_count, preferred_paths)
            + _take_scan_group(ordinary, _MAX_SCAN_FILES - test_count, preferred_paths))


def _selected_blob_reader(repository: LocalGit, selection: list[TreePythonFile], *, mode: ReadMode,
                          original_regular_count: int | None = None) -> tuple[Callable[[str], bytes | None], ReadRoute]:
    oids = tuple(file.blob for file in selection if file.blob is not None)
    if not oids:
        return partial(repository.blob, limit=MAX_SOURCE_BYTES), "not_run"
    route_count = len(oids) if original_regular_count is None else original_regular_count
    if mode == "sequential" or route_count < _MIN_BATCH_FILES:
        return partial(repository.blob, limit=MAX_SOURCE_BYTES), "sequential"
    try:
        blobs = repository.blobs(oids, MAX_SOURCE_BYTES)
    except _UNAVAILABLE:
        # A failed or ambiguous transport cannot supply trustworthy hints.
        blobs = {}
    return blobs.get, "batch"


def locate_context_imports(repository: LocalGit, tree: str, changed: list[ComplexityFile], *,
                           max_tokens: int, mode: ReadMode = "auto", static_calls: bool = False,
                           reuse: ContextParseReuse | None = None, focus_file: str | None = None,
                           prefer_changed_importers: bool = False) -> ContextImports:
    try:
        files = repository.python_files(tree)
    except _UNAVAILABLE:
        return ContextImports([], listing_unavailable=True)
    targets, ambiguous, unavailable, focus = _targets(changed, files, focus_file=focus_file)
    if not targets:
        return ContextImports([], total=len(files), ambiguous=ambiguous, unavailable_targets=unavailable, focus=focus)
    # These Python rows come from the pinned diff, including files with no resolved functions.
    preferred = (frozenset(row["path"] for row in changed if permitted_manifest_path(row["path"]))
                 if prefer_changed_importers else frozenset())
    selection = _select_scan_files(files, preferred_paths=preferred)
    # A filtered slot remains unverified, with no replacement or OID request in either read route.
    scan_files = ([file if permitted_manifest_path(file.path) else TreePythonFile(file.path, None)
                   for file in selection] if prefer_changed_importers else selection)
    read_blob, route = _selected_blob_reader(repository, scan_files, mode=mode)
    hints: list[ImportHint] = []
    uses: list[UseHint] = []
    unverified = unknown_uses = 0
    inspected = 0
    deadline = repository.deadline if static_calls else None
    parse = partial(reuse.scan, tree) if reuse is not None else None
    for file in scan_files:
        if deadline is not None and monotonic() >= deadline:
            break
        inspected += 1
        found = _inspect_file(read_blob, file, targets, max_tokens=max_tokens, deadline=deadline, parse=parse)
        hints.extend(found.imports)
        unverified += found.unverified
        uses.extend(found.uses.hints)
        unknown_uses += found.uses.unknown
    return ContextImports(hints, inspected, len(files), unverified, ambiguous, unavailable,
                          selection=tuple(selection), mode_used=route, uses=uses, unknown_uses=unknown_uses, focus=focus)


@dataclass(frozen=True)
class TargetResolution:
    """Changed modules/files considered for import matching, not result-tree file counts."""
    resolved_modules: int
    ambiguous_files: int
    unavailable_files: int

    @property
    def state(self) -> Literal["resolved", "no_applicable_target", "partial", "unresolved"]:
        if self.ambiguous_files or self.unavailable_files:
            return "partial" if self.resolved_modules else "unresolved"
        return "resolved" if self.resolved_modules else "no_applicable_target"


@dataclass(frozen=True)
class ScanSources:
    """The entire enumerated tree supplies counts; only allowed selected paths have details."""
    total: int
    counts: Counter[str]
    details: dict[str, str]
    targets: TargetResolution


def _manifest_selection(files: list[TreePythonFile], *, targets: TargetResolution
                        ) -> tuple[Counter[str], list[TreePythonFile], int]:
    canonical = set(_select_scan_files(files)) if targets.resolved_modules else set()
    eligible: list[TreePythonFile] = []
    counts: Counter[str] = Counter()
    for file in files:
        if not permitted_manifest_path(file.path):
            counts["filtered_path"] += 1
        elif not targets.resolved_modules:
            reason = "target_resolution_unavailable" if targets.state == "unresolved" else "no_applicable_target"
            counts[reason] += 1
        elif file not in canonical:
            counts["omitted_file_cap"] += 1
        else:
            eligible.append(file)
    return counts, sorted(eligible, key=lambda file: (not is_test_path(file.path), file.path)), sum(
        file.blob is not None for file in canonical)


def observe_scan_sources(repository: LocalGit, tree: str, changed: list[ComplexityFile], *,
                         max_tokens: int, mode: ReadMode) -> ScanSources | None:
    try:
        files = repository.python_files(tree)
    except _UNAVAILABLE:
        return None
    if len(files) != len({file.path for file in files}):
        return None
    targets, ambiguous, unavailable, _ = _targets(changed, files)
    resolution = TargetResolution(len(targets), ambiguous, unavailable)
    counts, eligible, regular_count = _manifest_selection(files, targets=resolution)
    # Do not submit a filtered OID to Git, even as a batch size query.
    read_blob = None
    if eligible and monotonic() < repository.deadline:
        read_blob, _ = _selected_blob_reader(repository, eligible, mode=mode, original_regular_count=regular_count)
    details: dict[str, str] = {}
    for file in eligible:
        if file.blob is None:
            reason = "unsupported_tree_entry"
        elif read_blob is None or monotonic() >= repository.deadline:
            reason = "not_attempted_deadline"
        else:
            reason = _inspect_file(read_blob, file, targets, max_tokens=max_tokens, deadline=None).reason
        counts[reason] += 1
        details[file.path] = reason
    return ScanSources(len(files), counts, details, resolution)
