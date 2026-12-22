"""Check one mandatory rule on explicitly pinned local source files."""

import argparse
import hashlib
import json
import keyword
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from typing import Literal, TypedDict

from .local_file import LocalFileError, read_local_bytes
from .python_imports import collect_imports
from .task_plan import (
    decode_snapshot,
    inspect_plan,
    is_input_revision,
    is_task_id,
    read_snapshot,
)

MAX_POLICY_BYTES = 16 * 1024
MAX_SOURCE_BYTES = 64 * 1024
MAX_LABEL_CHARS = 160
_COMPONENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_OPTIONS = ("plan", "task", "input-revision", "policy", "label", "original", "candidate",
            "candidate-sha256")


class QualityError(ValueError):
    """The requested evidence or a trusted pin could not be established."""


@dataclass(frozen=True)
class Rule:
    id: str
    module: str


def _component(value):
    return _COMPONENT.fullmatch(value) is not None and not keyword.iskeyword(value)


def is_source_label(value: object) -> bool:
    """A concrete supported Python file label; not permission to open a path."""
    return isinstance(value, str) and _label(value)


def _label(value):
    return (len(value) <= MAX_LABEL_CHARS and value.endswith(".py")
            and all(_component(part) for part in value[:-3].split("/")))


_EVIDENCE_READ_ERRORS = {
    "unsafe_path": "Expected a local regular evidence file.",
    "not_regular": "Expected a local regular evidence file within the byte limit.",
    "oversize_before_read": "Expected a local regular evidence file within the byte limit.",
    "overflow": "Evidence file exceeded its limit or changed during reading.",
    "changed": "Evidence file exceeded its limit or changed during reading.",
    "digest_mismatch": "Evidence file does not match its SHA-256 pin.",
}


def _read_pinned(path, expected, limit):
    try:
        return read_local_bytes(path, limit, expected_sha256=expected)
    except LocalFileError as error:
        raise QualityError(_EVIDENCE_READ_ERRORS[error.reason]) from error


def _read_rule(path, expected):
    return _decode_rule(_read_pinned(path, expected, MAX_POLICY_BYTES))


def _decode_rule(data: bytes) -> Rule:
    policy = decode_snapshot(data)
    if (not isinstance(policy, dict) or set(policy) != {"schema_version", "rule"}
            or type(policy["schema_version"]) is not int or policy["schema_version"] != 1):
        raise QualityError("Invalid v1 quality policy.")
    rule = policy["rule"]
    if (not isinstance(rule, dict) or set(rule) != {"id", "kind", "module"}
            or rule["kind"] != "python_forbidden_import" or not isinstance(rule["id"], str)
            or not is_task_id(rule["id"]) or not isinstance(rule["module"], str)
            or not all(_component(part) for part in rule["module"].split("."))):
        raise QualityError("Invalid v1 quality rule.")
    return Rule(rule["id"], rule["module"])


def _trusted_task(plan, task_id, expected_revision, label):
    report = inspect_plan(plan)
    row = next((row for row in report["tasks"] if row["id"] == task_id), None)
    if row is None or row["input_revision"] != expected_revision:
        raise QualityError("Task input revision is unavailable or does not match.")
    task = next(item for item in plan["tasks"] if item["id"] == task_id)
    if label not in task["scope"]:
        raise QualityError("File label is not an exact member of the task scope.")
    return task, row, report


def _quality_pins(task):
    policy = task["inputs"].get("quality_policy")
    original = task["inputs"].get("quality_original")
    if not all(isinstance(pin, str) and is_input_revision(pin) for pin in (policy, original)):
        raise QualityError("Task does not pin the policy and original file.")
    return policy, original


def _trusted_inputs(plan_path, task_id, expected_revision, label):
    task, _, _ = _trusted_task(read_snapshot(plan_path), task_id, expected_revision, label)
    return _quality_pins(task)


def _within_module(target, prefix):
    return target == prefix or target.startswith(prefix + ".")


def _evaluate(rule, source, label):
    imports, issues = collect_imports(source, label)
    hits = defaultdict(set)
    for item in imports:
        if _within_module(item.module, rule.module):
            hits[item.line].add(item.module)
            continue
        for member in item.members:
            if member == "*":
                if _within_module(rule.module, item.module):
                    issues.add("wildcard_import_unresolved")
            else:
                target = f"{item.module}.{member}"
                if _within_module(target, rule.module):
                    hits[item.line].add(target)
    return hits, issues


class QualityFinding(TypedDict):
    rule: str
    file: str
    line: int
    seen_in_original: bool | None


class QualityIssue(TypedDict):
    side: str
    code: str


class QualityReport(TypedDict):
    schema_version: int
    task: str
    input_revision: str
    policy_sha256: str
    original_sha256: str
    candidate_sha256: str
    file: str
    rule: str
    verdict: Literal["rejected", "unverified", "clear"]
    findings: list[QualityFinding]
    issues: list[QualityIssue]
    acceptance: Literal["not_evaluated"]


@dataclass(frozen=True)
class _ObservedFile:
    task: str
    input_revision: str
    label: str
    candidate_sha256: str


def _report(rule, args, policy_sha, original_sha, original, candidate) -> QualityReport:
    old_hits, old_issues = _evaluate(rule, original, args.label)
    new_hits, new_issues = _evaluate(rule, candidate, args.label)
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


def _parse_file_args(argv, command, description, extra_options=(), *, flags=(), optional_options=()):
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


def _validate_file_args(args):
    if (not is_task_id(args.task) or not is_input_revision(args.input_revision)
            or not is_input_revision(args.candidate_sha256) or not _label(args.label)):
        raise QualityError("Invalid task identity, file label or SHA-256 pin.")


class PreparationRule(TypedDict):
    file: str
    kind: str
    rule: str
    module: str
    policy_sha256: str
    original_sha256: str


def _read_baseline(policy_path: str, original_path: str, policy_sha: str,
                   original_sha: str) -> tuple[Rule, bytes]:
    return (_read_rule(policy_path, policy_sha),
            _read_pinned(original_path, original_sha, MAX_SOURCE_BYTES))


def preparation_rule(task: dict[str, object], label: str, policy_path: str,
                     original_path: str) -> PreparationRule:
    """Verify the pinned pre-work inputs; do not read or evaluate a future result."""
    if not _label(label) or task.get("scope") != [label]:
        raise QualityError("Preparation requires an exact single-file scope.")
    policy_sha, original_sha = _quality_pins(task)
    rule, _ = _read_baseline(policy_path, original_path, policy_sha, original_sha)
    return {"file": label, "kind": "python_forbidden_import", "rule": rule.id, "module": rule.module,
            "policy_sha256": policy_sha, "original_sha256": original_sha}


def _check_files(args, policy_sha, original_sha):
    rule, original = _read_baseline(args.policy, args.original, policy_sha, original_sha)
    candidate = _read_pinned(args.candidate, args.candidate_sha256, MAX_SOURCE_BYTES)
    return _report(rule, args, policy_sha, original_sha, original, candidate)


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
    _validate_file_args(evidence)
    task, _, _ = _trusted_task(plan, task_id, input_revision, label)
    policy_sha, original_sha = _quality_pins(task)
    _verify_bytes(policy, MAX_POLICY_BYTES, policy_sha)
    rule = _decode_rule(policy)
    _verify_bytes(original, MAX_SOURCE_BYTES, original_sha)
    return _report(rule, evidence, policy_sha, original_sha, original, candidate)


def quality_command(argv):
    args = _parse_file_args(argv, "quality", "Check one pinned Python import rule without executing source.")
    try:
        _validate_file_args(args)
        pins = _trusted_inputs(args.plan, args.task, args.input_revision, args.label)
        result = _check_files(args, *pins)
    except QualityError as error:
        print(f"project-controller: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print("project-controller: Invalid or unreadable local quality input.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    print(json.dumps(result, indent=2))
    return {"clear": 0, "rejected": 3, "unverified": 4}[result["verdict"]]
