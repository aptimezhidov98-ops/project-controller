"""Check one mandatory rule on explicitly pinned local source files."""

import argparse
import hashlib
import json
import os
import sys
from dataclasses import dataclass
from typing import Literal, TypedDict

from .import_rule import Rule, evaluate_import_rule, evaluate_import_tree
from .local_file import EvidenceReader, LocalFileError, read_local_bytes
from .python_compilation import CompilationEvidence, compile_candidate
from .python_imports import parse_python_source
from .quality_report import MAX_LABEL_CHARS as MAX_LABEL_CHARS
from .quality_report import MAX_SOURCE_BYTES as MAX_SOURCE_BYTES
from .quality_report import (
    QualityFinding,
    QualityIssue,
    QualityReport,
    UnsupportedQualityDisplay,
    is_module_component,
    is_source_label,
    quality_display_bytes,
)
from .task_plan import (
    decode_snapshot,
    inspect_plan,
    is_input_revision,
    is_task_id,
    read_snapshot,
)

MAX_POLICY_BYTES = 16 * 1024
_OPTIONS = ("plan", "task", "input-revision", "policy", "label", "original", "candidate",
            "candidate-sha256")


class QualityError(ValueError):
    """The requested evidence or a trusted pin could not be established."""


_EVIDENCE_READ_ERRORS = {
    "unsafe_path": "Expected a local regular evidence file.",
    "not_regular": "Expected a local regular evidence file within the byte limit.",
    "oversize_before_read": "Expected a local regular evidence file within the byte limit.",
    "overflow": "Evidence file exceeded its limit or changed during reading.",
    "changed": "Evidence file exceeded its limit or changed during reading.",
    "digest_mismatch": "Evidence file does not match its SHA-256 pin.",
}


def _read_pinned(path, expected, limit, *, reader: EvidenceReader | None = None):
    try:
        return (reader or read_local_bytes)(path, limit, expected_sha256=expected)
    except LocalFileError as error:
        raise QualityError(_EVIDENCE_READ_ERRORS[error.reason]) from error


def read_quality_rule(path: str, expected: str, *, reader: EvidenceReader | None = None) -> Rule:
    """Decode exactly the caller-pinned and bounded local policy, not a verdict."""
    return decode_quality_rule(_read_pinned(path, expected, MAX_POLICY_BYTES, reader=reader))


def decode_quality_rule(data: bytes) -> Rule:
    """Decode the supported v1 policy after a bounded read, not a verdict."""
    policy = decode_snapshot(data)
    if (not isinstance(policy, dict) or set(policy) != {"schema_version", "rule"}
            or type(policy["schema_version"]) is not int or policy["schema_version"] != 1):
        raise QualityError("Invalid v1 quality policy.")
    rule = policy["rule"]
    if (not isinstance(rule, dict) or set(rule) != {"id", "kind", "module"}
            or rule["kind"] != "python_forbidden_import" or not isinstance(rule["id"], str)
            or not is_task_id(rule["id"]) or not isinstance(rule["module"], str)
            or not all(is_module_component(part) for part in rule["module"].split("."))):
        raise QualityError("Invalid v1 quality rule.")
    return Rule(rule["id"], rule["module"])


def _quality_pins(task):
    inputs = task["inputs"]
    if "quality_mode" in inputs or "quality_base_commit" in inputs:
        raise QualityError("Change-set requirements are not single-file quality inputs.")
    policy = inputs.get("quality_policy")
    original = inputs.get("quality_original")
    if not all(isinstance(pin, str) and is_input_revision(pin) for pin in (policy, original)):
        raise QualityError("Task does not pin the policy and original file.")
    return policy, original


@dataclass(frozen=True)
class FileEvidence:
    """Identity and paths for a caller-pinned source result."""

    task: str
    input_revision: str
    label: str
    policy: str
    original: str
    candidate: str
    candidate_sha256: str


@dataclass(frozen=True)
class _ObservedFile:
    task: str
    input_revision: str
    label: str
    candidate_sha256: str


def select_file_task(plan, evidence: FileEvidence | _ObservedFile):
    """Select the task and row from one inspected snapshot; no pin is authenticated here."""
    report = inspect_plan(plan)
    row = next((row for row in report["tasks"] if row["id"] == evidence.task), None)
    if (row is None or not is_input_revision(evidence.input_revision)
            or row["input_revision"] != evidence.input_revision):
        raise QualityError("Task input revision is unavailable or does not match.")
    task = next(item for item in plan["tasks"] if item["id"] == evidence.task)
    if evidence.label not in task["scope"]:
        raise QualityError("File label is not an exact member of the task scope.")
    return task, row, report


def _report(rule, args, policy_sha, original_sha, original, candidate, *, candidate_analysis=None) -> QualityReport:
    old_hits, old_issues = evaluate_import_rule(rule, original, args.label)
    new_hits, new_issues = (evaluate_import_rule(rule, candidate, args.label)
                            if candidate_analysis is None else candidate_analysis)
    old_targets = {name for targets in old_hits.values() for name in targets}
    findings: list[QualityFinding] = [{"rule": rule.id, "file": args.label, "line": line,
                 "seen_in_original": True if new_hits[line] <= old_targets
                 else None if old_issues else False}
                for line in sorted(new_hits)]
    issues: list[QualityIssue] = [{"side": side, "code": code}
              for side, codes in (("original", old_issues), ("candidate", new_issues))
              for code in sorted(codes)]
    verdict: Literal["rejected", "unverified", "clear"] = "rejected" if findings else "unverified" if issues else "clear"
    return {"schema_version": 1, "task": args.task, "input_revision": args.input_revision,
            "policy_sha256": policy_sha, "original_sha256": original_sha,
            "candidate_sha256": args.candidate_sha256, "file": args.label, "rule": rule.id,
            "verdict": verdict, "findings": findings, "issues": issues, "acceptance": "not_evaluated"}


class _FileEvidenceParser(argparse.ArgumentParser):
    def __init__(self, command, description):
        super().__init__(prog=f"project_controller {command}", allow_abbrev=False,
                         description=description)
        self.command = command

    def error(self, message):
        super().error(f"Invalid {self.command} arguments; see {self.command} --help.")


def parse_file_args(argv, command, description, extra_options=(), *, flags=(), optional_options=()):
    parser = _FileEvidenceParser(command, description)
    for name in _OPTIONS + extra_options:
        parser.add_argument("--" + name, required=True, action="append")
    supplied = {arg.partition("=")[0] for arg in argv}
    for name in optional_options:
        if "--" + name in supplied:
            parser.add_argument("--" + name, action="append")
    for name, text in flags:
        parser.add_argument("--" + name, action="count", default=0, help=text)
    flag_names = {name.replace("-", "_") for name, _ in flags}
    args = parser.parse_args(argv)
    for name, value in vars(args).items():
        if name in flag_names:
            if value > 1:
                parser.error("ambiguous flag")
            setattr(args, name, bool(value))
        else:
            if len(value) != 1:
                parser.error("ambiguous argument")
            setattr(args, name, value[0])
    return args


def validate_file_identity(args: FileEvidence | _ObservedFile) -> None:
    if (not is_task_id(args.task) or not is_input_revision(args.input_revision)
            or not is_input_revision(args.candidate_sha256) or not is_source_label(args.label)):
        raise QualityError("Invalid task identity, file label or SHA-256 pin.")


class PreparationRule(TypedDict):
    file: str
    kind: str
    rule: str
    module: str
    policy_sha256: str
    original_sha256: str


def _read_baseline(policy_path: str, original_path: str, policy_sha: str,
                   original_sha: str, *, reader: EvidenceReader | None = None) -> tuple[Rule, bytes]:
    return (read_quality_rule(policy_path, policy_sha, reader=reader),
            _read_pinned(original_path, original_sha, MAX_SOURCE_BYTES, reader=reader))


def preparation_rule(task: dict[str, object], label: str, policy_path: str,
                     original_path: str, *, reader: EvidenceReader | None = None) -> PreparationRule:
    """Verify the pinned pre-work inputs; do not read or evaluate a future result."""
    if not is_source_label(label) or task.get("scope") != [label]:
        raise QualityError("Preparation requires an exact single-file scope.")
    policy_sha, original_sha = _quality_pins(task)
    rule, _ = _read_baseline(policy_path, original_path, policy_sha, original_sha, reader=reader)
    return {"file": label, "kind": "python_forbidden_import", "rule": rule.id, "module": rule.module,
            "policy_sha256": policy_sha, "original_sha256": original_sha}


def evaluate_pinned_file(task: dict[str, object], row: dict[str, object], evidence: FileEvidence, *,
                         reader: EvidenceReader | None = None) -> QualityReport:
    """Check a pinned file for a paired task and row from one trusted snapshot.

    The caller establishes the snapshot and its pin; neither is authenticated here.
    """
    validate_file_identity(evidence)
    if (task["id"] != evidence.task or row.get("id") != evidence.task
            or evidence.input_revision != row["input_revision"]
            or not isinstance(task["scope"], list) or evidence.label not in task["scope"]):
        raise QualityError("File evidence does not match the inspected task.")
    policy_sha, original_sha = _quality_pins(task)
    rule, original = _read_baseline(evidence.policy, evidence.original, policy_sha, original_sha, reader=reader)
    candidate = _read_pinned(evidence.candidate, evidence.candidate_sha256, MAX_SOURCE_BYTES, reader=reader)
    return _report(rule, evidence, policy_sha, original_sha, original, candidate)


def _verify_bytes(data: bytes, limit: int, expected: str | None = None) -> None:
    if type(data) is not bytes or len(data) > limit:
        raise QualityError("Evidence file exceeded its limit or changed during reading.")
    if expected is not None and hashlib.sha256(data).hexdigest() != expected:
        raise QualityError("Evidence file does not match its SHA-256 pin.")


def evaluate_quality_file(plan: dict[str, object], *, task_id: str, input_revision: str, label: str,
                          policy: bytes, original: bytes, candidate: bytes) -> QualityReport:
    """Evaluate the same static rule as CLI on explicitly observed bounded bytes.

    The plan is a validated local observation, not an independently reviewed
    pin. The candidate hash is computed from these bytes, not a prior artifact.
    No file reads, external calls, execution or acceptance occur here.
    """
    if not is_source_label(label):
        raise QualityError("Invalid task identity, file label or SHA-256 pin.")
    _verify_bytes(candidate, MAX_SOURCE_BYTES)
    evidence = _ObservedFile(task_id, input_revision, label, hashlib.sha256(candidate).hexdigest())
    validate_file_identity(evidence)
    task, _, _ = select_file_task(plan, evidence)
    policy_sha, original_sha = _quality_pins(task)
    _verify_bytes(policy, MAX_POLICY_BYTES, policy_sha)
    rule = decode_quality_rule(policy)
    _verify_bytes(original, MAX_SOURCE_BYTES, original_sha)
    return _report(rule, evidence, policy_sha, original_sha, original, candidate)


def _observed_evidence(task_id: str, input_revision: str, label: str, original: bytes, candidate: bytes) -> _ObservedFile:
    _verify_bytes(original, MAX_SOURCE_BYTES)
    _verify_bytes(candidate, MAX_SOURCE_BYTES)
    evidence = _ObservedFile(task_id, input_revision, label, hashlib.sha256(candidate).hexdigest())
    validate_file_identity(evidence)
    return evidence


def evaluate_observed_import_change(rule: Rule, *, task_id: str, input_revision: str, label: str,
                                    policy_sha: str, original: bytes, candidate: bytes) -> QualityReport:
    """Apply the existing rule to actual bounded bytes already bound by a change-set observer."""
    evidence = _observed_evidence(task_id, input_revision, label, original, candidate)
    return _report(rule, evidence, policy_sha, hashlib.sha256(original).hexdigest(), original, candidate)


def evaluate_observed_compiled_change(rule: Rule, *, task_id: str, input_revision: str, label: str,
                                      policy_sha: str, original: bytes, candidate: bytes,
                                      target: str) -> tuple[QualityReport, CompilationEvidence]:
    """Reuse the bounded candidate parse for independent import and compile observations."""
    evidence = _observed_evidence(task_id, input_revision, label, original, candidate)
    tree, issues = parse_python_source(candidate)
    analysis = evaluate_import_tree(rule, tree, label, issues)
    report = _report(rule, evidence, policy_sha, hashlib.sha256(original).hexdigest(), original, candidate,
                     candidate_analysis=analysis)
    return report, compile_candidate(tree, target)


def _property_test_command(argv: list[str]) -> int:
    from .property_tests import PropertySelection, observe_properties, render_report

    parser = _FileEvidenceParser("quality", "Observe property-test declarations without running the selected file.")
    parser.add_argument("--property-tests", required=True, action="count")
    for option in ("repository", "commit", "path"):
        parser.add_argument("--" + option, required=True, action="append")
    args = parser.parse_args(argv)
    if args.property_tests != 1 or any(len(values) != 1 for values in (args.repository, args.commit, args.path)):
        parser.error("ambiguous argument")
    try:
        selected = PropertySelection(args.repository[0], args.commit[0], args.path[0])
    except ValueError:
        parser.error("invalid selection")
    try:
        output, code = render_report(observe_properties(selected))
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    print(output)
    return code


def _local_checks_command(argv: list[str]) -> int:
    from .local_checks import (
        PROFILE,
        STRICT_PROFILE,
        LocalQualityBinding,
        inspect_local_checks,
        inspect_strict_quality,
    )

    parser = _FileEvidenceParser("quality", "Describe the fixed controller checks or inspect a pinned local report.")
    parser.add_argument("--local-checks", action="count", required=True)
    parser.add_argument("--profile", action="append", required=True, choices=[PROFILE, STRICT_PROFILE])
    parser.add_argument("--report", action="append", default=[])
    parser.add_argument("--report-sha256", action="append", default=[])
    for key in LocalQualityBinding.__annotations__:
        parser.add_argument("--" + key.replace("_", "-"), action="append", default=[])
    args = parser.parse_args(argv)
    if (args.local_checks != 1 or len(args.profile) != 1 or len(args.report) != len(args.report_sha256)
            or len(args.report) > 1 or (args.report and not is_input_revision(args.report_sha256[0]))):
        parser.error("ambiguous or incomplete report selection")
    path, pin = (args.report[0], args.report_sha256[0]) if args.report else (None, None)
    values = {key: getattr(args, key) for key in LocalQualityBinding.__annotations__}
    if args.profile[0] == PROFILE:
        if any(values.values()):
            parser.error("binding requires the explicit strict profile")
        report, code = inspect_local_checks(path, pin)
    else:
        binding = None
        if path is not None or any(values.values()):
            if any(len(value) != 1 for value in values.values()):
                parser.error("incomplete or ambiguous expected binding")
            try:
                binding = LocalQualityBinding(**{key: value[0] for key, value in values.items()})
            except ValueError:
                parser.error("invalid expected binding")
        report, code = inspect_strict_quality(path, pin, binding)
    print(json.dumps(report, separators=(",", ":"), sort_keys=True))
    return code


def quality_command(argv):
    if "--local-checks" in argv:
        return _local_checks_command(argv)
    if "--property-tests" in argv:
        return _property_test_command(argv)
    args = parse_file_args(argv, "quality", "Check one pinned Python import rule without executing source.",
                            optional_options=("display",))
    display = getattr(args, "display", None)
    if display is not None and display not in ("full", "grouped", "compare"):
        print("project-controller: Invalid quality display; choose full, grouped or compare.", file=sys.stderr)
        return 2
    try:
        evidence = FileEvidence(args.task, args.input_revision, args.label, args.policy,
                                args.original, args.candidate, args.candidate_sha256)
        validate_file_identity(evidence)
        task, row, _ = select_file_task(read_snapshot(args.plan), evidence)
        result = evaluate_pinned_file(task, row, evidence)
    except QualityError as error:
        print(f"project-controller: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print("project-controller: Invalid or unreadable local quality input.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    if display is None:
        print(json.dumps(result, indent=2))
    else:
        try:
            output = quality_display_bytes(result, display, os.linesep)
        except UnsupportedQualityDisplay:
            print("project-controller: Unsupported quality report; no display available.", file=sys.stderr)
            return 4
        # The explicit displays count the exact UTF-8 bytes they emit, including
        # native line endings, independently of stdout's encoding/translation.
        if hasattr(sys.stdout, "buffer"):
            sys.stdout.buffer.write(output)
        else:
            sys.stdout.write(output.decode("utf-8"))
    return {"clear": 0, "rejected": 3, "unverified": 4}[result["verdict"]]
