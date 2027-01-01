"""Report local Git change coverage without accepting or executing a result."""

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass
from typing import TypedDict

from .added_python import AddedRuleObservation, AddedRuleSelection, observe_added_file
from .admission import read_quality_manifest
from .advisory_comparison import compare_advisory_parse_reuse
from .advisory_syntax import AdvisorySyntax
from .change_context import render_change_context
from .composed_file_checks import compose_command
from .context_focus import (
    FOCUS_FLAGS,
    FocusParser,
    FocusRequest,
    add_focus_options,
    focus_request,
    render_focus,
)
from .context_imports import ReadMode
from .context_manifest import ContextPins, render_source_manifest
from .context_parse_reuse import ParseMode
from .context_read_comparison import (
    compare_context_parse_reuse,
    compare_direct_import_reads,
)
from .diff_advisories import (
    AdvisoryOptions,
    add_advisory_options,
    advisory_blocks,
    advisory_options,
)
from .diff_risk_review import describe_risk, select_risk
from .file_evidence_inventory import CommitPair, FileEvidenceInventory, ReviewedFilePlan
from .finding_diff_lines import map_finding_lines
from .finding_locations import (
    FindingLocations,
    no_locations,
    observed_locations,
    selectable_file,
)
from .git_change_inventory import (
    ChangedPath,
    InventoryError,
    LocalChangeSet,
    LocalGit,
    exact_oid,
)
from .indirect_imports import ImportAssessment, assess_indirect_imports
from .manifest_pages import PageRequest, manifest_page_report, parse_page
from .quality import preparation_rule
from .repair_draft import (
    PREVIOUS_REPAIR_OPTIONS,
    PreviousRepair,
    RepairReport,
    compare_pinned_repair,
    previous_repair_request,
)
from .scoped_file_check import ScopedCheck, ScopedProof, check_scoped_file
from .task_plan import is_input_revision

_MAX_REPORT_BYTES = 192 * 1024
_MAX_ADDED_FILES = 8
_EVIDENCE_FLAGS = ("reviewed-plan", "reviewed-plan-sha256", "required-quality", "required-quality-sha256")


class FindingSummary(TypedDict):
    rule: str
    line: int
    count: int


class _FindingField(TypedDict, total=False):
    finding: FindingSummary
    indirect_imports: ImportAssessment
    added_rule_observation: AddedRuleObservation


class ChangeReport(_FindingField):
    path: str
    status: str
    coverage: str
    reason: str


def _proofs(path: str, pin: str, manifest: str, manifest_pin: str) -> dict[str, list[ScopedProof]]:
    plan = ReviewedFilePlan(path, pin)
    checks = plan.proofs(read_quality_manifest(manifest, manifest_pin, plan.project))
    by_path: dict[str, list[ScopedProof]] = {}
    for proof in checks.values():
        if proof is not None:
            by_path.setdefault(proof.files["label"], []).append(proof)
    return by_path


def _inventory_reason(repository: LocalGit, change: ChangedPath, tree: str, options: list[ScopedProof]) -> str:
    if not change.supports_file_review:
        return "change_outside_single_file_gate"
    if not options:
        return "missing_file_evidence"
    if len(options) != 1:
        return "ambiguous_file_evidence"
    return check_scoped_file(repository, change, tree, options[0], assessing=False)[0]


def _ordinary_inventory(repository: LocalGit, changes: list[ChangedPath], tree: str,
                        evidence: list[str]) -> list[ChangeReport]:
    proofs = _proofs(*evidence) if evidence else {}
    rows: list[ChangeReport] = []
    for change in changes:
        reason = _inventory_reason(repository, change, tree, proofs.get(change.path, []))
        coverage = "verified_for_scope" if reason == "verified_for_scope" else "unverified"
        rows.append({"path": change.path, "status": change.status, "coverage": coverage, "reason": reason})
    return rows


def _summarize_changes(
    rows: list[ChangeReport], repair: RepairReport | None, *, incomplete: bool,
) -> tuple[dict[str, object], int]:
    counts = {key: sum(row["coverage"] == key for row in rows)
              for key in ("blocked", "unverified", "verified_for_scope")}
    if counts["blocked"]:
        status, next_action, code = "blocked", "review_fix" if repair else "inspect_block", 3
    elif incomplete or not rows or counts["unverified"]:
        status, next_action, code = "recheck", "verify_remaining_changes", 4
    else:
        status, next_action, code = "verified_for_scope", "continue_independent_review", 0
    return {"status": status, "counts": counts, "next_action": next_action, "repair_draft": repair}, code


def _attach_direct_finding(row: ChangeReport, checked: ScopedCheck) -> None:
    findings = checked.quality.get("findings")
    if isinstance(findings, list) and findings:
        first = findings[0]
        row["reason"] = "forbidden_import"
        row["finding"] = {"rule": first["rule"], "line": first["line"], "count": len(findings)}
    elif checked.review_status == "changes_requested":
        row["reason"] = "review_changes_requested"


def _follow_checked_path(repository: LocalGit, change: ChangedPath, checked: ScopedCheck,
                         row: ChangeReport) -> None:
    # Read the policy using the same pinned inputs as the direct gate. Only Git
    # supplies traversed sources, even when working-tree bytes differ.
    inputs = checked.evidence
    try:
        rule = preparation_rule(checked.proof.task, inputs.label, inputs.policy, inputs.original)
        indirect = assess_indirect_imports(repository, inputs.tree, change.path, change.result_blob, rule["module"])
    except (OSError, ValueError, subprocess.SubprocessError):
        indirect = {"status": "unverified", "issues": ["local_import_evidence_unavailable"], "chain": []}
    row["indirect_imports"] = indirect
    if indirect["status"] == "blocked":
        row["coverage"] = "blocked"
        row["reason"] = "forbidden_indirect_import"
    elif indirect["status"] == "unverified" and row["coverage"] == "verified_for_scope":
        row["coverage"] = "unverified"
        row["reason"] = "indirect_import_unverified"


@dataclass(frozen=True)
class _AssessmentOptions:
    enabled: bool
    follow_imports: bool
    previous: PreviousRepair | None
    selected_file: str | None
    diff_lines: bool
    added_files: dict[str, AddedRuleSelection]


def _assess_checked_path(repository: LocalGit, change: ChangedPath, checked: ScopedCheck, row: ChangeReport,
                         current_repair: RepairReport | None, plan_pin: str, follow: bool) -> RepairReport | None:
    if checked.verdict == "blocked":
        _attach_direct_finding(row, checked)
        if current_repair is None:
            proposed = checked.repair(plan_pin)
            if proposed["status"] == "prepared":
                return proposed
    elif follow:
        _follow_checked_path(repository, change, checked, row)
    return current_repair


def _selected_locations(row: ChangeReport, checked: ScopedCheck | None, plan_pin: str) -> FindingLocations:
    if checked is None:
        if row["reason"] == "change_outside_single_file_gate":
            return no_locations(row["path"], "not_applicable", "unsupported_change")
        return no_locations(row["path"], "unavailable", "no_current_file_evidence")
    evidence = checked.evidence
    return observed_locations(row["path"], checked.quality, reason=row["reason"], revision=evidence.input_revision,
                              candidate=evidence.candidate_sha256, tree=evidence.tree, plan_pin=plan_pin)


def _include_added_rules(rows: list[ChangeReport], selections: dict[str, AddedRuleSelection],
                         plan: ReviewedFilePlan, pair: CommitPair, diff: LocalChangeSet) -> None:
    for row in rows:
        selected = selections.get(row["path"])
        if selected is not None:
            result = observe_added_file(selected, plan, pair, lambda: diff)
            row["added_rule_observation"] = result
            if result["status"] == "violation_observed":
                row["coverage"], row["reason"] = "blocked", "forbidden_import"


def _assess_paths(
    diff: LocalChangeSet, evidence: list[str], options: _AssessmentOptions,
) -> tuple[list[ChangeReport], dict[str, object], int, FindingLocations | None]:
    repository, changes, tree = diff.repository, diff.changes, diff.tree
    pair = CommitPair(diff.base_commit, diff.result_commit)
    if options.added_files and options.added_files.keys() - {change.path for change in changes if change.status == "added"}:
        raise InventoryError("Select only files added in the pinned change inventory.")
    plan_path, plan_pin, manifest, manifest_pin = evidence
    plan = ReviewedFilePlan(plan_path, plan_pin)
    inventory = FileEvidenceInventory(plan, {change.path for change in changes})
    inventory.add_manifest(read_quality_manifest(manifest, manifest_pin, plan.project), manifest_pin)
    inventory.include_missing(pair)
    rows: list[ChangeReport] = []
    repair: RepairReport | None = None
    locations = (no_locations(options.selected_file, "not_applicable", "not_in_change_inventory")
                 if options.selected_file is not None else None)
    for change in changes:
        observation = inventory.observe(repository, change, tree, pair, allow_tree_review=True)
        reason = "ambiguous_file_evidence" if observation.reason == "conflicting_file_declarations" else observation.reason
        row: ChangeReport = {"path": change.path, "status": change.status, "coverage": observation.coverage, "reason": reason}
        rows.append(row)
        checked = observation.detail
        if checked is not None:
            repair = _assess_checked_path(repository, change, checked, row, repair, plan_pin, options.follow_imports)
        if change.path == options.selected_file:
            locations = _selected_locations(row, checked, plan_pin)
    if options.added_files:
        _include_added_rules(rows, options.added_files, plan, pair, diff)
    summary, code = _summarize_changes(rows, repair, incomplete=bool(inventory.issues))
    if options.previous is not None:
        summary["repair_progress"] = compare_pinned_repair(repair, options.previous)
    if options.follow_imports:
        summary["indirect_import_scope"] = "same_top_level_package_static"
    return rows, summary, code, locations


class _AddedParser(argparse.ArgumentParser):
    def error(self, message):
        super().error("Use --observe-added with --assess-change, pinned evidence and up to eight distinct local selections.")


def _added_selections(args: argparse.Namespace, parser: argparse.ArgumentParser) -> dict[str, AddedRuleSelection]:
    entries = getattr(args, "observe_added", []) or []
    if len(entries) > _MAX_ADDED_FILES:
        parser.error("too many new files")
    try:
        selections = [AddedRuleSelection(*entry) for entry in entries]
    except ValueError:
        parser.error("invalid new file")
    by_path = {selection.label: selection for selection in selections}
    if len(by_path) != len(entries) or len({selection.task for selection in selections}) != len(entries):
        parser.error("duplicate selection")
    return by_path


class _FindingParser(argparse.ArgumentParser):
    def error(self, message):
        super().error("Use one safe Python file label with --finding-locations and --assess-change.")


class _ManifestParser(argparse.ArgumentParser):
    def error(self, message):
        super().error("Invalid local source manifest arguments; see diff-coverage --help.")


def _parser_type(supplied: set[str]) -> type[argparse.ArgumentParser]:
    if "--observe-added" in supplied:
        return _AddedParser
    if supplied & FOCUS_FLAGS:
        return FocusParser
    parser_type = _ManifestParser if {"--with-source-manifest", "--manifest-page"} & supplied else argparse.ArgumentParser
    if supplied & {"--finding-locations", "--diff-lines"}:
        parser_type = _FindingParser
    return parser_type


def _parser(argv: list[str]) -> argparse.ArgumentParser:
    supplied = {arg.partition("=")[0] for arg in argv}
    parser = _parser_type(supplied)(prog="project_controller diff-coverage", allow_abbrev=False,
                         description="List coverage of exact local Git changes without acceptance.")
    add_focus_options(parser, supplied)
    for name in ("repository", "base", "result"):
        parser.add_argument("--" + name, required=True, action="append")
    value_options = _EVIDENCE_FLAGS + tuple(name for name in PREVIOUS_REPAIR_OPTIONS if "--" + name in supplied)
    for flag in value_options:
        parser.add_argument("--" + flag, action="append")
    _add_assessment_options(parser, supplied)
    _add_risk_option(parser, supplied)
    if "--format" in supplied:
        parser.add_argument("--format", action="append", choices=("context",),
                            help="show a short local Git change context, without other reports")
    if "--with-direct-imports" in supplied:
        parser.add_argument("--with-direct-imports", action="count", default=0,
                            help="include bounded literal Python import hints in context")
    _add_changed_importer_option(parser, supplied)
    _add_direct_read_options(parser, supplied)
    add_advisory_options(parser, supplied)
    return parser


def _add_risk_option(parser: argparse.ArgumentParser, supplied: set[str]) -> None:
    if "--risk-review" in supplied:
        allowed = {"--risk-review", "--repository", "--base", "--result", "--assess-change", "--follow-local-imports",
                   "--help", *("--" + flag for flag in _EVIDENCE_FLAGS)}
        if any(flag.startswith("--") and flag not in allowed for flag in supplied):
            parser.error("Use --risk-review without other advisory, comparison or context modes.")
    parser.add_argument("--risk-review", action="count", default=0,
                        help="select optional review observations from the pinned change inventory")


def _add_changed_importer_option(parser: argparse.ArgumentParser, supplied: set[str]) -> None:
    flag = "--prefer-changed-importers"
    if flag not in supplied:
        return
    allowed = {flag, "--repository", "--base", "--result", "--format", "--with-direct-imports", "--help"}
    if any(arg.startswith("--") and arg not in allowed for arg in supplied):
        parser.error("Use --prefer-changed-importers only with ordinary direct-import context.")
    parser.add_argument(flag, action="count", help="selection: changed-first within each bounded importer group")


def _add_assessment_options(parser: argparse.ArgumentParser, supplied: set[str]) -> None:
    if "--observe-added" in supplied:
        allowed = {"--repository", "--base", "--result", "--assess-change", "--observe-added", "--help",
                   *("--"+flag for flag in _EVIDENCE_FLAGS)}
        if "--assess-change" not in supplied or any(flag.startswith("--") and flag not in allowed for flag in supplied):
            parser.error("select an ordinary pinned assessment")
        parser.add_argument("--observe-added", action="append", nargs=5,
                            metavar=("TASK", "INPUT_REV", "LABEL", "POLICY_FILE", "POLICY_SHA256"))
    if "--assess-change" in supplied:
        parser.add_argument("--assess-change", action="count", default=0,
                            help="report whole-change coverage and an optional manual correction")
    if "--follow-local-imports" in supplied:
        parser.add_argument("--follow-local-imports", action="count", default=0,
                            help="trace literal imports in the same pinned local Python package")
    if "--finding-locations" in supplied:
        parser.add_argument("--finding-locations", action="append", metavar="PYTHON_LABEL",
                            help="show direct candidate lines for one assessed Python file")
    if "--diff-lines" in supplied:
        parser.add_argument("--diff-lines", action="count",
                            help="compare selected direct locations with the two pinned blobs")


def _add_direct_read_options(parser: argparse.ArgumentParser, supplied: set[str]) -> None:
    if "--context-parse-reuse" in supplied:
        parser.add_argument("--context-parse-reuse", action="append", choices=("on", "off"),
                            help="reuse bounded successful syntax in this observation only")
    if "--compare-context-parse-reuse" in supplied:
        parser.add_argument("--compare-context-parse-reuse", action="count", default=0,
                            help="compare two independent observations, without and with syntax reuse")
    if "--manifest-page" in supplied:
        parser.add_argument("--manifest-page", action="append", type=parse_page, metavar="first|CURSOR",
                            help="show one bounded page of the local source manifest")
    if "--with-source-manifest" in supplied:
        parser.add_argument("--with-source-manifest", action="count", default=0,
                            help="report bounded source accounting, not source contents")
    if "--with-static-calls" in supplied:
        parser.add_argument("--with-static-calls", action="count", default=0,
                            help="report bounded syntactic calls and references, never runtime coverage")
    if "--direct-import-read-mode" in supplied:
        parser.add_argument("--direct-import-read-mode", action="append", choices=("sequential",),
                            help="use sequential reads, without changing analysis limits")
    if "--compare-direct-import-reads" in supplied:
        parser.add_argument("--compare-direct-import-reads", action="count", default=0,
                            help="compare sequential and automatic local reads")


@dataclass(frozen=True)
class _ContextOptions:
    enabled: bool
    imports: bool
    mode: ReadMode
    compare: bool
    static_calls: bool
    manifest: bool
    parse_mode: ParseMode | None
    compare_parse: bool
    page: PageRequest | None
    focus: FocusRequest | None
    prefer_changed_importers: bool


def _manifest_page_flag(args: argparse.Namespace, parser: argparse.ArgumentParser, *,
                        manifest: bool) -> PageRequest | None:
    pages = getattr(args, "manifest_page", None)
    if pages is None:
        return None
    if not manifest or len(pages) != 1:
        parser.error("Use --manifest-page once with --format context --with-source-manifest.")
    return pages[0]


def _parse_reuse_flags(args: argparse.Namespace, parser: argparse.ArgumentParser, *,
                       allowed: bool) -> tuple[ParseMode | None, bool]:
    modes = getattr(args, "context_parse_reuse", None)
    comparison = getattr(args, "compare_context_parse_reuse", 0)
    if not modes and not comparison:
        return None, False
    if not allowed or comparison > 1 or (modes and (len(modes) != 1 or comparison)):
        parser.error("Choose one parse-reuse option once with direct imports, without other analysis or comparison modes.")
    return (modes[0] if modes else None), bool(comparison)


def _context_options(args: argparse.Namespace, parser: argparse.ArgumentParser, *,
                     context: bool, imports: bool) -> _ContextOptions:
    mode, compare = _direct_read_flags(args, parser, imports=imports)
    uses = getattr(args, "with_static_calls", 0)
    if uses and (uses != 1 or not imports or compare):
        parser.error("Use --with-static-calls once with --format context --with-direct-imports, without comparison.")
    manifest = getattr(args, "with_source_manifest", 0)
    if manifest and (manifest != 1 or not context or uses or compare):
        parser.error("Use --with-source-manifest once with --format context, without static calls or comparison.")
    parse_mode, compare_parse = _parse_reuse_flags(args, parser, allowed=imports and not (uses or compare or manifest))
    prefer = getattr(args, "prefer_changed_importers", 0)
    if prefer and (prefer != 1 or not imports):
        parser.error("Use --prefer-changed-importers once with --format context --with-direct-imports.")
    return _ContextOptions(context, imports, mode, compare, bool(uses), bool(manifest), parse_mode, compare_parse,
                           _manifest_page_flag(args, parser, manifest=bool(manifest)), focus_request(args, parser, imports=imports),
                           bool(prefer))


def _arguments(
    parser: argparse.ArgumentParser, argv: list[str],
) -> tuple[str, str, str, list[str], _AssessmentOptions, AdvisoryOptions, _ContextOptions]:
    args = parser.parse_args(argv)
    required: list[list[str]] = [args.repository, args.base, args.result]
    optional = [getattr(args, key.replace("-", "_")) for key in _EVIDENCE_FLAGS]
    if any(len(value) != 1 for value in required):
        parser.error("Provide exactly one repository and pair of commit IDs.")
    base, result = args.base[0], args.result[0]
    if not exact_oid(base) or not exact_oid(result):
        parser.error("Provide full lowercase Git commit IDs.")
    evidence: list[str] = []
    if any(value is not None for value in optional):
        if any(value is None or len(value) != 1 for value in optional):
            parser.error("Provide both evidence files with their exact SHA-256 pins.")
        evidence = [value[0] for value in optional]
        if not is_input_revision(evidence[1]) or not is_input_revision(evidence[3]):
            parser.error("Provide exact evidence SHA-256 pins.")
    assess, follow = _assessment_flags(args, parser, has_evidence=bool(evidence))
    advisories = advisory_options(args, parser)
    enabled = _context_format(args, parser, has_other_modes=bool(evidence or assess or follow or advisories.flags or advisories.risk))
    imports = getattr(args, "with_direct_imports", 0)
    if imports and (not enabled or imports != 1):
        parser.error("Use --with-direct-imports once with --format context.")
    previous = _previous_flags(args, parser, assess)
    context = _context_options(args, parser, context=enabled, imports=bool(imports))
    selected, diff_lines = _location_options(args, parser, assess)
    assessment = _AssessmentOptions(assess, follow, previous, selected, diff_lines, _added_selections(args, parser))
    return args.repository[0], base, result, evidence, assessment, advisories, context


def _location_options(args: argparse.Namespace, parser: argparse.ArgumentParser, assess: bool) -> tuple[str | None, bool]:
    labels = getattr(args, "finding_locations", None)
    diff_lines = getattr(args, "diff_lines", 0)
    if diff_lines and (diff_lines != 1 or labels is None):
        parser.error("Use --diff-lines once with --finding-locations and --assess-change.")
    if labels is None:
        return None, False
    if not assess or len(labels) != 1 or not selectable_file(labels[0]):
        parser.error("Use --finding-locations once with a safe Python label and --assess-change.")
    return labels[0], bool(diff_lines)


def _direct_read_flags(args: argparse.Namespace, parser: argparse.ArgumentParser, *,
                       imports: bool) -> tuple[ReadMode, bool]:
    mode = getattr(args, "direct_import_read_mode", None)
    compare = getattr(args, "compare_direct_import_reads", 0)
    if ((mode is not None and mode != ["sequential"]) or compare > 1
            or (mode is not None and compare) or ((mode is not None or compare) and not imports)):
        parser.error("Choose one direct-import read option once with --format context --with-direct-imports.")
    return ("sequential" if mode else "auto"), bool(compare)


def _previous_flags(args: argparse.Namespace, parser: argparse.ArgumentParser, assess: bool) -> PreviousRepair | None:
    paths, pins = (getattr(args, name.replace("-", "_"), None) for name in PREVIOUS_REPAIR_OPTIONS)
    if paths is None and pins is None:
        return None
    if paths is None or pins is None or len(paths) != 1 or len(pins) != 1:
        parser.error("Provide one previous repair and exact SHA-256 pin with --assess-change.")
    try:
        return previous_repair_request(paths[0], pins[0], enabled=assess)
    except ValueError as error:
        parser.error(str(error))


def _context_format(args: argparse.Namespace, parser: argparse.ArgumentParser, *, has_other_modes: bool) -> bool:
    selected = getattr(args, "format", None)
    if selected is None:
        return False
    if selected != ["context"] or has_other_modes:
        parser.error("Use --format context once, without evidence, assessment or advisory options.")
    return True


def _assessment_flags(args: argparse.Namespace, parser: argparse.ArgumentParser, *,
                      has_evidence: bool) -> tuple[bool, bool]:
    assess: int = getattr(args, "assess_change", 0)
    follow: int = getattr(args, "follow_local_imports", 0)
    if assess and (assess != 1 or not has_evidence):
        parser.error("Provide --assess-change once with both pinned evidence files.")
    if follow and (follow != 1 or not assess):
        parser.error("Provide --follow-local-imports once with --assess-change.")
    return bool(assess), bool(follow)


def _context_report(repository: LocalGit, pins: ContextPins, changes: list[ChangedPath], options: _ContextOptions) -> tuple[str, int]:
    if options.focus is not None:
        return render_focus(repository, pins, changes, options.focus)
    if options.manifest:
        return render_source_manifest(repository, pins, changes, imports=options.imports, mode=options.mode), 0
    return render_change_context(repository, pins.base_commit, pins.result_commit, changes,
                                 import_tree=pins.result_tree if options.imports else None,
                                 mode=options.mode, static_calls=options.static_calls, parse_mode=options.parse_mode,
                                 prefer_changed_importers=options.prefer_changed_importers), 0


def _context_action(path: str, base: str, result: str, options: _ContextOptions) -> int | None:
    """Page and comparison reports own their observations; ordinary reports share one inventory."""
    if options.page is not None:
        report_page, page_code = manifest_page_report(path, base, result, options.page,
                                                      imports=options.imports, mode=options.mode)
        print(report_page)
        return page_code
    if options.compare_parse:
        return compare_context_parse_reuse(path, base, result, mode=options.mode)
    if options.compare:
        return compare_direct_import_reads(path, base, result)
    return None


def diff_coverage_command(argv: list[str]) -> int:
    if any(arg.partition("=")[0] in {"--compose-file-checks", "--part-quality"} for arg in argv):
        return compose_command(argv)
    return _inventory_command(argv)


def _inventory_command(argv: list[str]) -> int:
    path, base, result, evidence, options, advisories, context = _arguments(_parser(argv), argv)
    try:
        if advisories.compare:
            return compare_advisory_parse_reuse(path, base, result, advisories.flags)
        special = _context_action(path, base, result, context)
        if special is not None:
            return special
        repository = LocalGit(path)
        diff = LocalChangeSet.read(repository, base, result)
        base_tree, result_tree, changes = diff.base_tree, diff.tree, diff.changes
        if context.enabled:
            text, code = _context_report(repository, ContextPins(base, base_tree, result, result_tree), changes, context)
            print(text)
            return code
        locations = assessment = None
        code = 0
        if options.enabled:
            rows, assessment, code, locations = _assess_paths(diff, evidence, options)
        else:
            rows = _ordinary_inventory(repository, changes, result_tree, evidence)
        report = {"schema_version": 1, "base_commit": base, "result_commit": result,
                  "base_tree": base_tree, "result_tree": result_tree, "changes": rows,
                  "acceptance": "not_evaluated", "authorization": "not_evaluated"}
        if assessment is not None:
            report["assessment"] = assessment
        encoded = _render_inventory(report, diff, rows, advisories, locations, diff_lines=options.diff_lines,
                                    follow_imports=options.follow_imports)
    except InventoryError as error:
        diagnostic = "Source manifest inventory unavailable." if context.manifest else str(error)
        print(f"project-controller: {diagnostic}", file=sys.stderr)
        return 1
    except (OSError, ValueError, subprocess.SubprocessError, TimeoutError):
        print("project-controller: Incomplete local change inventory or invalid pinned evidence.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    print(encoded)
    return code


def _render_inventory(report: dict[str, object], diff: LocalChangeSet, rows: list[ChangeReport],
                      advisories: AdvisoryOptions, locations: FindingLocations | None, *, diff_lines: bool,
                      follow_imports: bool) -> str:
    # Preserve the original inventory limit and verdict. The opt-in location
    # block is bounded separately by its fixed fields and maximum of 64 lines.
    encoded = json.dumps(report, ensure_ascii=True, separators=(",", ":"))
    if len(encoded) + 1 > _MAX_REPORT_BYTES:
        raise InventoryError("Local coverage report exceeds its output limit.")
    if not advisories.flags and not advisories.risk and locations is None:
        return encoded
    if locations is not None:
        report["finding_locations"] = locations
    _attach_advisory_reports(report, diff, rows, advisories, follow_imports=follow_imports)
    if diff_lines and locations is not None:
        current = any(row["path"] == locations["file"] and row["coverage"] != "unverified" for row in rows)
        report["diff_lines"] = map_finding_lines(diff, locations, current=current)
    return json.dumps(report, ensure_ascii=True, separators=(",", ":"))


def _attach_advisory_reports(report: dict[str, object], diff: LocalChangeSet, rows: list[ChangeReport],
                             advisories: AdvisoryOptions, *, follow_imports: bool) -> None:
    risk = select_risk(diff.changes) if advisories.risk else None
    flags = risk.flags if risk is not None else advisories.flags
    syntax = AdvisorySyntax(diff.repository, "on") if flags and advisories.mode == "on" else None
    blocks = advisory_blocks(diff.repository, diff.changes, flags, syntax) if flags else {}
    work = syntax.summary() if risk is not None and syntax is not None else None
    if risk is not None and work and work["identity_mismatches"]:
        # Do not publish optional facts as observations of the pinned bytes when
        # the shared legacy adviser read has detected a different blob identity.
        blocks = {}
    report.update(blocks)
    if risk is not None:
        report["risk_review"] = describe_risk(risk, blocks, work, follow_imports=follow_imports,
                                              unverified=[row["path"] for row in rows if row["coverage"] == "unverified"],
                                              blocked=[row["path"] for row in rows if row["coverage"] == "blocked"])
