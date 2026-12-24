"""Decide local draft admission using a pinned plan and mandatory quality inputs."""

from dataclasses import dataclass, field
from typing import Literal, TypedDict

from .ci_admission import (
    CIDocumentIssue,
    CIProof,
    ReviewedCI,
    read_reviewed_ci,
    requires_ci,
)
from .gate import FileGateEvidence, evaluate_file_gate
from .json_input import decode_local_json
from .local_file import read_local_bytes
from .quality import PreparationRule, preparation_rule
from .task_plan import MAX_BYTES, MAX_DEPTH, MAX_TASKS, is_task_id

Status = Literal["stop", "recheck", "no_local_veto"]


class Finding(TypedDict):
    task: str
    status: Status
    reason: str


class _AdmissionDiagnostics(TypedDict, total=False):
    ci_document_issue: CIDocumentIssue


class Admission(_AdmissionDiagnostics):
    status: Status
    findings: list[Finding]


class CheckFiles(TypedDict):
    label: str
    policy: str
    original: str
    candidate: str


_CHECK_FIELDS = {"label", "policy", "original", "candidate"}


def read_quality_manifest(path: str, expected: str, project: str) -> dict[str, CheckFiles | None]:
    """Read the exact reviewed manifest shared by local quality checks."""
    raw = read_local_bytes(path, MAX_BYTES, expected_sha256=expected)
    return decode_quality_manifest(raw, project)


def decode_quality_manifest(raw: bytes, project: str) -> dict[str, CheckFiles | None]:
    """Validate a previously bounded and pinned observation without re-reading it."""
    document = decode_local_json(raw, max_depth=MAX_DEPTH)
    if (not isinstance(document, dict) or set(document) != {"schema_version", "project", "tasks"}
            or type(document["schema_version"]) is not int or document["schema_version"] != 1
            or document["project"] != project or not isinstance(document["tasks"], dict)):
        raise ValueError("Invalid quality manifest.")
    tasks = document["tasks"]
    if len(tasks) > MAX_TASKS:
        raise ValueError("Quality manifest exceeds task limit.")
    for key, check in tasks.items():
        if not is_task_id(key) or not _valid_entry(check):
            raise ValueError("Invalid quality manifest entry.")
    return tasks


def _valid_entry(value: object) -> bool:
    if value is None:
        return True
    return (isinstance(value, dict) and set(value) == _CHECK_FIELDS
            and all(isinstance(item, str) and 0 < len(item) <= 1024
                    and item.strip() and item.isprintable() for item in value.values()))


def relevant_tasks(task_id: str, tasks: dict) -> set[str]:
    """Return one task and all ancestors, without revisiting shared dependencies."""
    seen: set[str] = set()
    pending = [task_id]
    while pending:
        current = pending.pop()
        if current not in seen:
            seen.add(current)
            pending.extend(tasks[current]["depends_on"])
    return seen


def requires_quality(task: dict) -> bool:
    """Even a partial declared requirement needs independent evidence."""
    return bool({"quality_policy", "quality_original"} & task["inputs"].keys())


def _not_required(task: dict) -> tuple[Status, str]:
    if requires_quality(task):
        return "recheck", "quality_requirement_conflict"
    return "no_local_veto", "not_required_in_pinned_manifest"


def _check_task(task: dict, row: dict, files: CheckFiles | None) -> tuple[Status, str]:
    if files is None:
        return _not_required(task)
    result = task.get("result")
    if result is None or row["input_revision"] is None or row["result_status"] != "applicable":
        return "recheck", "current_result_unconfirmed"
    evidence = FileGateEvidence(
        task["id"], row["input_revision"], files["label"], files["policy"], files["original"],
        files["candidate"], result["artifact_sha256"], result["tree"],
    )
    try:
        _, _, verdict = evaluate_file_gate(task, row, evidence)
    except (OSError, ValueError):
        return "recheck", "quality_evidence_unconfirmed"
    if verdict == "blocked":
        return "stop", "mandatory_check_blocked"
    if verdict == "verified_for_scope":
        return "no_local_veto", "verified_for_scope"
    return "recheck", "mandatory_check_unconfirmed"


def recheck(task: str, reason: str) -> Admission:
    return {"status": "recheck", "findings": [{"task": task, "status": "recheck", "reason": reason}]}


def _before_result(task: dict, files: CheckFiles | None) -> tuple[Status, str, PreparationRule | None]:
    if files is None:
        status, reason = _not_required(task)
        return status, reason, None
    try:
        rule = preparation_rule(task, files["label"], files["policy"], files["original"])
    except (OSError, ValueError):
        return "recheck", "preparation_inputs_unconfirmed", None
    return "no_local_veto", "preparation_inputs_verified", rule


Assessment = tuple[Admission, PreparationRule | None]
CheckOutcome = tuple[Status, str]


@dataclass(frozen=True)
class MemberCheck:
    quality: CheckOutcome
    ci: CheckOutcome | None = None
    deferred: PreparationRule | None = None

    def findings(self, task: str) -> list[Finding]:
        # A summary never erases a different source's reason.
        outcomes = (self.quality,) if self.ci is None else (self.quality, self.ci)
        return [{"task": task, "status": status, "reason": reason}
                for status, reason in outcomes if status != "no_local_veto"]


@dataclass
class ReviewedChecks:
    """One bounded, pinned input observation. Never reused by another invocation."""
    tasks: dict[str, dict]
    rows: dict[str, dict]
    checks: dict[str, CheckFiles | None]
    ci: ReviewedCI | None
    ci_document_issue: CIDocumentIssue | None = None
    _seen: dict[tuple[str, bool], MemberCheck] = field(default_factory=dict, init=False, repr=False)

    def _inspect(self, current: str, *, prework: bool) -> MemberCheck:
        task, row = self.tasks[current], self.rows[current]
        files = self.checks.get(current)
        if current not in self.checks:
            quality: CheckOutcome = ("recheck", "mandatory_quality_unknown")
        elif prework:
            status, reason, rule = _before_result(task, files)
            return MemberCheck((status, reason), deferred=rule)
        else:
            quality = _check_task(task, row, files)
        ci = None
        if not prework and requires_ci(task):
            label = files["label"] if files is not None else None
            ci = self.ci.evaluate(task, row, label) if self.ci else ("recheck", "mandatory_ci_unconfirmed")
        return MemberCheck(quality, ci)

    def evaluate(self, task_id: str, *, before_dispatch: bool) -> Assessment:
        """Same rules for one draft and the report; shared ancestors keep one observation."""
        findings: list[Finding] = []
        summary: Status = "no_local_veto"
        deferred = None
        for current in sorted(relevant_tasks(task_id, self.tasks)):
            prework = before_dispatch and current == task_id
            key = (current, prework)
            if key not in self._seen:
                self._seen[key] = self._inspect(current, prework=prework)
            member = self._seen[key]
            if prework:
                deferred = member.deferred
            findings.extend(member.findings(current))
        # Fold severity only after collecting all independently observed facts.
        if any(finding["status"] == "stop" for finding in findings):
            summary = "stop"
        elif findings:
            summary = "recheck"
        admission: Admission = {"status": summary, "findings": findings}
        if self.ci_document_issue is not None:
            admission["ci_document_issue"] = self.ci_document_issue
        return admission, deferred


def read_reviewed_checks(document: dict, plan_report: dict, manifest: str, manifest_pin: str,
                         ci_proof: CIProof | None = None) -> ReviewedChecks:
    tasks = {task["id"]: task for task in document["tasks"]}
    checks = read_quality_manifest(manifest, manifest_pin, document["project"])
    if checks.keys() - tasks.keys():
        raise ValueError("Unbound quality manifest entries.")
    rows = {row["id"]: row for row in plan_report["tasks"]}
    ci, issue = read_reviewed_ci(ci_proof, document["project"], set(tasks))
    return ReviewedChecks(tasks, rows, checks, ci, issue)


def evaluate_strict_inputs(document: dict, plan_report: dict, task_id: str, manifest: str, manifest_pin: str,
                           *, before_dispatch: bool, ci_proof: CIProof | None = None) -> Assessment:
    if not any(t["id"] == task_id for t in document["tasks"]):
        return recheck(task_id, "task_not_found"), None
    try:
        evidence = read_reviewed_checks(document, plan_report, manifest, manifest_pin, ci_proof)
    except (OSError, ValueError):
        return recheck(task_id, "quality_manifest_unconfirmed"), None
    return evidence.evaluate(task_id, before_dispatch=before_dispatch)


def evaluate_admission(document: dict, plan_report: dict, task_id: str,
                       manifest: str, manifest_pin: str, *, ci_proof: CIProof | None = None) -> Admission:
    """Use only the already verified plan snapshot and fresh local gate evaluations."""
    verdict, _ = evaluate_strict_inputs(document, plan_report, task_id, manifest, manifest_pin, before_dispatch=False, ci_proof=ci_proof)
    return verdict


def evaluate_preparation(document: dict, plan_report: dict, task_id: str, manifest: str,
                         manifest_pin: str, *, ci_proof: CIProof | None = None) -> tuple[Admission, PreparationRule | None]:
    """Check all ancestors, but only pinned pre-work inputs for the selected task."""
    return evaluate_strict_inputs(document, plan_report, task_id, manifest, manifest_pin, before_dispatch=True, ci_proof=ci_proof)
