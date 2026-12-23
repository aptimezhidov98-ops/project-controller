"""Report local Git change coverage without accepting or executing a result."""

import argparse
import hashlib
import json
import subprocess
import sys
from dataclasses import dataclass
from typing import TypedDict

from .admission import CheckFiles, read_quality_manifest
from .change_context import render_change_context
from .context_imports import ReadMode
from .context_manifest import ContextPins, render_source_manifest
from .context_parse_reuse import ParseMode
from .context_read_comparison import (
    compare_context_parse_reuse,
    compare_direct_import_reads,
)
from .diff_complexity import compare_complexity
from .diff_duplicates import compare_duplicates
from .diff_module_calls import compare_default_calls, compare_module_calls
from .diff_test_loss import compare_tests, is_test_path
from .finding_locations import (
    FindingLocations,
    no_locations,
    observed_locations,
    selectable_file,
)
from .gate import FileGateEvidence, evaluate_file_gate
from .git_change_inventory import ChangedPath, InventoryError, LocalGit, exact_oid
from .indirect_imports import ImportAssessment, assess_indirect_imports
from .manifest_pages import PageRequest, manifest_page_report, parse_page
from .python_function_inventory import read_function_diffs
from .quality import MAX_SOURCE_BYTES, preparation_rule
from .quality_report import QualityReport
from .repair_draft import (
    PREVIOUS_REPAIR_OPTIONS,
    PreviousRepair,
    RepairReport,
    build_repair_draft,
    compare_pinned_repair,
    previous_repair_request,
)
from .task_plan import inspect_plan, is_input_revision, read_snapshot

_MAX_REPORT_BYTES = 192 * 1024
_EVIDENCE_FLAGS = ("reviewed-plan", "reviewed-plan-sha256", "required-quality", "required-quality-sha256")
_ADVISORY_FLAGS = {
    "compare-complexity": "report advisory Python function branch counts across both commits",
    "compare-duplicates": "report new exact function-body repeats in the changed Python files",
    "compare-default-calls": "report newly present direct calls in defaults of module-level Python functions",
    "compare-module-calls": "report newly present standalone Python module-body calls",
    "compare-tests": "report removed conventional Python test definitions at their old locations",
}


class FindingSummary(TypedDict):
    rule: str
    line: int
    count: int


class _FindingField(TypedDict, total=False):
    finding: FindingSummary
    indirect_imports: ImportAssessment


class ChangeReport(_FindingField):
    path: str
    status: str
    coverage: str
    reason: str


@dataclass(frozen=True)
class ScopedProof:
    task: dict[str, object]
    row: dict[str, object]
    files: CheckFiles


def _proofs(path: str, pin: str, manifest: str, manifest_pin: str) -> dict[str, list[ScopedProof]]:
    plan = read_snapshot(path, expected_sha256=pin)
    tasks = {item["id"]: item for item in plan["tasks"]}
    checks = read_quality_manifest(manifest, manifest_pin, plan["project"])
    if checks.keys() - tasks.keys():
        raise ValueError("Quality manifest contains an unknown task.")
    rows = {item["id"]: item for item in inspect_plan(plan)["tasks"]}
    by_path: dict[str, list[ScopedProof]] = {}
    for task_id, files in checks.items():
        if files is not None:
            by_path.setdefault(files["label"], []).append(ScopedProof(tasks[task_id], rows[task_id], files))
    return by_path


def _blob_sha(repository: LocalGit, oid: str) -> str:
    return hashlib.sha256(repository.blob(oid, MAX_SOURCE_BYTES)).hexdigest()


@dataclass(frozen=True)
class ScopedCheck:
    proof: ScopedProof
    evidence: FileGateEvidence
    quality: QualityReport
    review_status: str
    verdict: str

    def repair(self, plan_pin: str) -> RepairReport:
        return build_repair_draft(self.proof.task, self.proof.row, {
            "file": self.evidence.label, "tree": self.evidence.tree,
            "reviewed_plan_sha256": plan_pin, "quality": self.quality,
        })


def _verify_candidate(repository: LocalGit, change: ChangedPath, tree: str, proof: ScopedProof,
                      *, assessing: bool) -> tuple[str, ScopedCheck | None]:
    task, row, files = proof.task, proof.row, proof.files
    result, inputs = task.get("result"), task.get("inputs")
    task_id, revision = task.get("id"), row.get("input_revision")
    if (not isinstance(task_id, str) or not isinstance(revision, str)
            or not isinstance(result, dict) or not isinstance(inputs, dict)
            or result.get("tree") != tree or row.get("result_status") != "applicable"):
        return "review_not_current", None
    if not assessing and row.get("stage") != "accepted":
        return "review_not_current", None
    if assessing and task.get("scope") != [change.path]:
        return "file_scope_not_exact", None
    original_pin = _blob_sha(repository, change.base_blob)
    candidate_pin = _blob_sha(repository, change.result_blob)
    if (inputs.get("quality_original") != original_pin
            or result.get("artifact_sha256") != candidate_pin):
        return "git_blob_mismatch", None
    evidence = FileGateEvidence(task_id, revision, change.path, files["policy"], files["original"],
                                files["candidate"], candidate_pin, tree)
    quality, review, verdict = evaluate_file_gate(task, row, evidence)
    reason = verdict if verdict in ("verified_for_scope", "blocked") else "quality_not_verified"
    return reason, ScopedCheck(proof, evidence, quality, review, verdict)


def _check_path(repository: LocalGit, change: ChangedPath, tree: str, options: list[ScopedProof],
                *, assessing: bool) -> tuple[str, ScopedCheck | None]:
    if not change.supports_file_review:
        return "change_outside_single_file_gate", None
    if not options:
        return "missing_file_evidence", None
    if len(options) != 1:
        return "ambiguous_file_evidence", None
    try:
        return _verify_candidate(repository, change, tree, options[0], assessing=assessing)
    except (OSError, ValueError, subprocess.SubprocessError, TimeoutError):
        return "file_evidence_unavailable", None


def _change_row(change: ChangedPath, reason: str, *, assessing: bool) -> ChangeReport:
    coverage = reason if reason == "verified_for_scope" or (assessing and reason == "blocked") else "unverified"
    return {"path": change.path, "status": change.status, "coverage": coverage, "reason": reason}


def _summarize_changes(rows: list[ChangeReport], repair: RepairReport | None) -> tuple[dict[str, object], int]:
    counts = {key: sum(row["coverage"] == key for row in rows)
              for key in ("blocked", "unverified", "verified_for_scope")}
    if counts["blocked"]:
        status, next_action, code = "blocked", "review_fix" if repair else "inspect_block", 3
    elif not rows or counts["unverified"]:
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
    plan_pin: str | None
    follow_imports: bool
    previous: PreviousRepair | None
    selected_file: str | None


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


def _report_paths(
    repository: LocalGit, changes: list[ChangedPath], tree: str,
    proofs: dict[str, list[ScopedProof]], options: _AssessmentOptions,
) -> tuple[list[ChangeReport], dict[str, object] | None, int, FindingLocations | None]:
    rows: list[ChangeReport] = []
    repair: RepairReport | None = None
    locations = (no_locations(options.selected_file, "not_applicable", "not_in_change_inventory")
                 if options.selected_file is not None else None)
    assessing = options.plan_pin is not None
    for change in changes:
        reason, checked = _check_path(repository, change, tree, proofs.get(change.path, []), assessing=assessing)
        row = _change_row(change, reason, assessing=assessing)
        rows.append(row)
        if options.plan_pin is not None:
            if checked is not None:
                repair = _assess_checked_path(repository, change, checked, row, repair,
                                              options.plan_pin, options.follow_imports)
            if change.path == options.selected_file:
                locations = _selected_locations(row, checked, options.plan_pin)
    if not assessing:
        return rows, None, 0, None
    summary, code = _summarize_changes(rows, repair)
    if options.previous is not None:
        summary["repair_progress"] = compare_pinned_repair(repair, options.previous)
    if options.follow_imports:
        summary["indirect_import_scope"] = "same_top_level_package_static"
    return rows, summary, code, locations


class _FindingParser(argparse.ArgumentParser):
    def error(self, message):
        super().error("Use one safe Python file label with --finding-locations and --assess-change.")


class _ManifestParser(argparse.ArgumentParser):
    def error(self, message):
        super().error("Invalid local source manifest arguments; see diff-coverage --help.")


def _parser(argv: list[str]) -> argparse.ArgumentParser:
    supplied = {arg.partition("=")[0] for arg in argv}
    parser_type = _ManifestParser if {"--with-source-manifest", "--manifest-page"} & supplied else argparse.ArgumentParser
    if "--finding-locations" in supplied:
        parser_type = _FindingParser
    parser = parser_type(prog="project_controller diff-coverage", allow_abbrev=False,
                         description="List coverage of exact local Git changes without acceptance.")
    for name in ("repository", "base", "result"):
        parser.add_argument("--" + name, required=True, action="append")
    value_options = _EVIDENCE_FLAGS + tuple(name for name in PREVIOUS_REPAIR_OPTIONS if "--" + name in supplied)
    for flag in value_options:
        parser.add_argument("--" + flag, action="append")
    _add_assessment_options(parser, supplied)
    if "--format" in supplied:
        parser.add_argument("--format", action="append", choices=("context",),
                            help="show a short local Git change context, without other reports")
    if "--with-direct-imports" in supplied:
        parser.add_argument("--with-direct-imports", action="count", default=0,
                            help="include bounded literal Python import hints in context")
    _add_direct_read_options(parser, supplied)
    for name, help_text in _ADVISORY_FLAGS.items():
        flag = "--" + name
        if flag in supplied:
            parser.add_argument(flag, action="count", default=0, help=help_text)
    return parser


def _add_assessment_options(parser: argparse.ArgumentParser, supplied: set[str]) -> None:
    if "--assess-change" in supplied:
        parser.add_argument("--assess-change", action="count", default=0,
                            help="report whole-change coverage and an optional manual correction")
    if "--follow-local-imports" in supplied:
        parser.add_argument("--follow-local-imports", action="count", default=0,
                            help="trace literal imports in the same pinned local Python package")
    if "--finding-locations" in supplied:
        parser.add_argument("--finding-locations", action="append", metavar="PYTHON_LABEL",
                            help="show direct candidate lines for one assessed Python file")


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
    return _ContextOptions(context, imports, mode, compare, bool(uses), bool(manifest), parse_mode, compare_parse,
                           _manifest_page_flag(args, parser, manifest=bool(manifest)))


def _arguments(
    parser: argparse.ArgumentParser, argv: list[str],
) -> tuple[str, str, str, list[str], _AssessmentOptions, set[str], _ContextOptions]:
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
    advisories = _advisory_flags(args, parser)
    enabled = _context_format(args, parser, has_other_modes=bool(evidence or assess or follow or advisories))
    imports = getattr(args, "with_direct_imports", 0)
    if imports and (not enabled or imports != 1):
        parser.error("Use --with-direct-imports once with --format context.")
    previous = _previous_flags(args, parser, assess)
    context = _context_options(args, parser, context=enabled, imports=bool(imports))
    selected = _location_option(args, parser, assess)
    assessment = _AssessmentOptions(evidence[1] if assess else None, follow, previous, selected)
    return args.repository[0], base, result, evidence, assessment, advisories, context


def _location_option(args: argparse.Namespace, parser: argparse.ArgumentParser, assess: bool) -> str | None:
    labels = getattr(args, "finding_locations", None)
    if labels is None:
        return None
    if not assess or len(labels) != 1 or not selectable_file(labels[0]):
        parser.error("Use --finding-locations once with a safe Python label and --assess-change.")
    return labels[0]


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


def _advisory_flags(args: argparse.Namespace, parser: argparse.ArgumentParser) -> set[str]:
    selected: set[str] = set()
    for name in _ADVISORY_FLAGS:
        count = getattr(args, name.replace("-", "_"), 0)
        if count > 1:
            parser.error(f"Provide --{name} at most once.")
        if count:
            selected.add(name)
    return selected


def _assessment_flags(args: argparse.Namespace, parser: argparse.ArgumentParser, *,
                      has_evidence: bool) -> tuple[bool, bool]:
    assess: int = getattr(args, "assess_change", 0)
    follow: int = getattr(args, "follow_local_imports", 0)
    if assess and (assess != 1 or not has_evidence):
        parser.error("Provide --assess-change once with both pinned evidence files.")
    if follow and (follow != 1 or not assess):
        parser.error("Provide --follow-local-imports once with --assess-change.")
    return bool(assess), bool(follow)


def _context_report(repository: LocalGit, pins: ContextPins, changes: list[ChangedPath], options: _ContextOptions) -> str:
    if options.manifest:
        return render_source_manifest(repository, pins, changes, imports=options.imports, mode=options.mode)
    return render_change_context(repository, pins.base_commit, pins.result_commit, changes,
                                 import_tree=pins.result_tree if options.imports else None,
                                 mode=options.mode, static_calls=options.static_calls, parse_mode=options.parse_mode)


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
    path, base, result, evidence, options, advisories, context = _arguments(_parser(argv), argv)
    try:
        special = _context_action(path, base, result, context)
        if special is not None:
            return special
        repository = LocalGit(path)
        base_tree, result_tree = repository.tree(base), repository.tree(result)
        changes = repository.changes(base_tree, result_tree)
        if context.enabled:
            print(_context_report(repository, ContextPins(base, base_tree, result, result_tree), changes, context))
            return 0
        proofs = _proofs(*evidence) if evidence else {}
        rows, assessment, code, locations = _report_paths(repository, changes, result_tree, proofs, options)
        report = {"schema_version": 1, "base_commit": base, "result_commit": result,
                  "base_tree": base_tree, "result_tree": result_tree, "changes": rows,
                  "acceptance": "not_evaluated", "authorization": "not_evaluated"}
        if assessment is not None:
            report["assessment"] = assessment
        encoded = _render_inventory(report, repository, changes, advisories, locations)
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


def _render_inventory(report: dict[str, object], repository: LocalGit, changes: list[ChangedPath],
                      advisories: set[str], locations: FindingLocations | None) -> str:
    # Preserve the original inventory limit and verdict. The opt-in location
    # block is bounded separately by its fixed fields and maximum of 64 lines.
    encoded = json.dumps(report, ensure_ascii=True, separators=(",", ":"))
    if len(encoded) + 1 > _MAX_REPORT_BYTES:
        raise InventoryError("Local coverage report exceeds its output limit.")
    if not advisories and locations is None:
        return encoded
    if locations is not None:
        report["finding_locations"] = locations
    if advisories:
        _attach_advisory(report, repository, changes, advisories)
    return json.dumps(report, ensure_ascii=True, separators=(",", ":"))


def _attach_advisory(report: dict[str, object], repository: LocalGit, changes: list[ChangedPath],
                     advisories: set[str]) -> None:
    complexity = "compare-complexity" in advisories
    duplicates = "compare-duplicates" in advisories
    test_changes = [change for change in changes if change.status != "added" and is_test_path(change.path)]
    selected = changes if complexity or duplicates else test_changes
    functions_requested = complexity or duplicates or "compare-tests" in advisories
    files = read_function_diffs(repository, selected, with_body=duplicates) if functions_requested else []
    if complexity:
        report["complexity"] = compare_complexity(files)
    if duplicates:
        report["duplication"] = compare_duplicates(files)
    if "compare-tests" in advisories:
        paths = {change.path for change in test_changes}
        report["test_comparison"] = compare_tests([file for file in files if file.path in paths])
    if "compare-module-calls" in advisories:
        report["module_calls"] = compare_module_calls(repository, changes)
    if "compare-default-calls" in advisories:
        report["default_calls"] = compare_default_calls(repository, changes)
