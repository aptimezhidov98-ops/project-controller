"""Project a single bounded change observation onto an explicitly selected changed file."""

import argparse
import json
from collections import Counter
from dataclasses import dataclass
from itertools import zip_longest

from .change_context import (
    CONTEXT_MAX_BYTES,
    ContextObservation,
    function_detail_line,
    import_detail_line,
    observe_change_context,
    visible_context_label,
)
from .context_imports import ContextImports
from .context_manifest import ContextPins
from .diff_complexity import ComplexityFile
from .diff_test_loss import is_test_path
from .git_change_inventory import ChangedPath, LocalGit
from .quality_report import is_source_label
from .source_paths import permitted_manifest_path

FOCUS_FLAGS = {"--focus-file", "--compare-context-focus"}
_ALLOWED = FOCUS_FLAGS | {"--repository", "--base", "--result", "--format", "--with-direct-imports", "--help"}
_CATEGORIES = ("definitions", "imports", "possible_tests")


def _permitted(path: str) -> bool:
    return permitted_manifest_path(path) and not any(part.startswith(".") for part in path.split("/"))


class FocusParser(argparse.ArgumentParser):
    def error(self, message: str):
        super().error("Use one permitted changed Python label with --format context --with-direct-imports --focus-file.")


@dataclass(frozen=True)
class FocusRequest:
    path: str
    compare: bool


def add_focus_options(parser: argparse.ArgumentParser, supplied: set[str]) -> None:
    if supplied & FOCUS_FLAGS:
        if {flag for flag in supplied if flag.startswith("--")} - _ALLOWED:
            parser.error("incompatible focus options")
        parser.add_argument("--focus-file", action="append", metavar="PYTHON_LABEL")
        parser.add_argument("--compare-context-focus", action="count", default=0)


def focus_request(args: argparse.Namespace, parser: argparse.ArgumentParser, *, imports: bool) -> FocusRequest | None:
    if not hasattr(args, "focus_file"):
        return None
    labels, compare = args.focus_file, args.compare_context_focus
    if not imports or not labels or len(labels) != 1 or compare > 1:
        parser.error("incompatible focus request")
    if not is_source_label(labels[0]) or not _permitted(labels[0]):
        parser.error("invalid focus label")
    return FocusRequest(labels[0], bool(compare))


@dataclass
class _Detail:
    lines: dict[str, list[str]]
    observed: Counter[str]
    general_lines: set[str]
    general_visible: dict[str, int]

    def add(self, category: str, canonical: str | None, *, permitted_in_focus: bool = True) -> None:
        self.observed[category] += 1
        if canonical is None:
            return  # A redacted identity cannot count as a visible named record in either arm.
        if canonical in self.general_lines:
            self.general_visible[category] += 1
        if permitted_in_focus:
            self.lines[category].append(canonical)

    def shown(self, lines: set[str]) -> dict[str, int]:
        return {key: sum(line in lines for line in self.lines[key]) for key in _CATEGORIES}


def _details(file: ComplexityFile, scan: ContextImports, general_lines: set[str]) -> _Detail:
    # Each arm measures its own actual presentation. A legacy row can count
    # without its path ever entering the focused brief or the comparison JSON.
    detail = _Detail({key: [] for key in _CATEGORIES}, Counter(), general_lines, dict.fromkeys(_CATEGORIES, 0))
    for func in file["functions"]:
        line = function_detail_line(file["path"], func) if visible_context_label(func["name"]) else None
        detail.add("definitions", line)
    symbols = scan.focus.symbols if scan.focus is not None else frozenset()
    for hint in scan.hints:
        if hint.symbol in symbols:
            named = visible_context_label(hint.path) and visible_context_label(hint.symbol)
            category = "possible_tests" if is_test_path(hint.path) else "imports"
            detail.add(category, import_detail_line(hint) if named else None, permitted_in_focus=_permitted(hint.path))
    return detail


def _wire_size(text: str) -> int:
    """Bytes for the complete printable brief, including its terminating Windows newline."""
    return len((text + "\n").replace("\n", "\r\n").encode("utf-8"))


def _account(detail: _Detail, shown: dict[str, int]) -> list[str]:
    return [f"{key}: observed {detail.observed[key]}, shown {shown[key]}, omitted {detail.observed[key]-shown[key]}."
            for key in _CATEGORIES]


def _bounded(header: list[str], detail: _Detail) -> tuple[str, dict[str, int]]:
    # Reserve room for all three counters even if no selected detail fits.
    # Both shown and omitted use at most the digit count of observed.
    footer = _account(detail, {key: detail.observed[key] for key in _CATEGORIES})
    spare_digits = sum(len(str(detail.observed[key])) - 1 for key in _CATEGORIES)
    remaining = CONTEXT_MAX_BYTES - _wire_size("\n".join(header + footer)) - spare_digits
    visible: list[str] = []
    for group in zip_longest(*(detail.lines[key] for key in _CATEGORIES)):
        for line in group:
            if line is not None and _wire_size(line) <= remaining:
                visible.append(line)
                remaining -= _wire_size(line)
    shown = detail.shown(set(visible))
    text = "\n".join(header + _account(detail, shown) + visible)
    if _wire_size(text) > CONTEXT_MAX_BYTES:
        raise ValueError("Focused context exceeds its output limit.")
    return text, shown


def _measurement(text: str, detail: _Detail, shown: dict[str, int]) -> dict[str, object]:
    return {"visible": shown, "omitted": {key: detail.observed[key] - shown[key] for key in _CATEGORIES},
            "crlf_bytes": _wire_size(text)}


def _scan_fields(scan: ContextImports) -> dict[str, object]:
    return {"listing": "unavailable" if scan.listing_unavailable else "observed",
            "inspected": scan.scanned, "total": None if scan.listing_unavailable else scan.total,
            "unverified": scan.unverified, "ambiguous": None if scan.listing_unavailable else scan.ambiguous,
            "unavailable_targets": None if scan.listing_unavailable else scan.unavailable_targets}


def _render(request: FocusRequest, pins: ContextPins, changes: int, observation: ContextObservation,
            file: ComplexityFile, scan: ContextImports) -> tuple[str, int]:
    detail = _details(file, scan, set(observation.brief.splitlines()) if request.compare else set())
    resolution = scan.focus.state if scan.focus is not None else "unavailable_target"
    state = "partial" if observation.incomplete else "within_static_scope"
    stats = _scan_fields(scan)
    header = ["Selected local change context (Git).", f"Base: {pins.base_commit}", f"Result: {pins.result_commit}",
              f"Selected file: {request.path}. Changed files: {changes}. General Python files unverified: "
              f"{observation.changed_unverified}. Non-Python not analyzed: {changes - len(observation.inventory)}.",
              f"Definitions: {file['reason'] or 'compared'}. Import target: {resolution}. Observation: {state}.",
              f"Result-tree scan: {scan.scanned}/{stats['total'] if stats['total'] is not None else 'unknown'}; "
              f"unverified {scan.unverified}; ambiguous targets {stats['ambiguous'] if not scan.listing_unavailable else 'unknown'}; "
              f"unavailable targets {stats['unavailable_targets'] if not scan.listing_unavailable else 'unknown'}; "
              f"listing {stats['listing']}.",
              "Only observed definitions and literal imports; not runtime calls, test coverage, CI or acceptance. "
              "Uninspected files may contain additional links."]
    focused, shown = _bounded(header, detail)
    code = 4 if state == "partial" else 0
    if not request.compare:
        return focused, code
    general = observation.brief
    comparison = {"kind": "selected_context_comparison", "schema_version": 1, "observation_count": 1,
                  "scope": "selected_changed_python_file", "file": request.path,
                  "base_commit": pins.base_commit, "result_commit": pins.result_commit,
                  "base_tree": pins.base_tree, "result_tree": pins.result_tree, "state": state,
                  "changed": changes, "changed_unverified": observation.changed_unverified,
                  "definitions": file["reason"] or "compared", "target": resolution, "scan": stats,
                  "observed": {key: detail.observed[key] for key in _CATEGORIES},
                  "general": _measurement(general, detail, detail.general_visible),
                  "focused": _measurement(focused, detail, shown),
                  "acceptance": "not_evaluated", "authorization": "not_evaluated"}
    return json.dumps(comparison, ensure_ascii=True, separators=(",", ":")), code


def render_focus(repository: LocalGit, pins: ContextPins, changes: list[ChangedPath],
                 request: FocusRequest) -> tuple[str, int]:
    if not any(change.path == request.path for change in changes):
        # The exact inventory resolves this without opening source blobs or searching a working tree.
        return json.dumps({"kind": "selected_context", "state": "not_in_change_inventory",
                           "file": request.path, "base_commit": pins.base_commit, "result_commit": pins.result_commit,
                           "acceptance": "not_evaluated", "authorization": "not_evaluated"}), 4
    observed = observe_change_context(repository, pins.base_commit, pins.result_commit, changes,
                                      import_tree=pins.result_tree, focus_file=request.path)
    if observed.focus_file is None or observed.scan is None:
        raise ValueError("Selected Python observation unavailable.")
    return _render(request, pins, len(changes), observed, observed.focus_file, observed.scan)
