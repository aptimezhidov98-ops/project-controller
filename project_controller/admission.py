"""Decide local draft admission using a pinned plan and mandatory quality inputs."""

import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cached_property
from typing import Literal, TypedDict

from .change_set_result import (
    ChangeSetObservation,
    ChangeSetRule,
    observe_change_set,
    prepare_change_set,
)
from .ci_admission import (
    CIDocumentIssue,
    CIProof,
    ReviewedCI,
    read_reviewed_ci,
    requires_ci,
)
from .gate import FileGateEvidence, evaluate_file_gate
from .git_change_inventory import LocalGit
from .import_rule import OriginalIssue
from .local_file import EvidenceReader
from .quality import PreparationRule, preparation_rule
from .quality_manifest import (
    ChangeSetFiles,
    CheckEntry,
    is_change_set_mode,
    read_change_manifest,
)
from .quality_manifest import CheckFiles as CheckFiles
from .quality_manifest import decode_quality_manifest as decode_quality_manifest
from .quality_manifest import read_quality_manifest as read_quality_manifest
from .quality_manifest import requires_quality as requires_quality

Status = Literal["stop", "recheck", "no_local_veto"]


class Finding(TypedDict):
    task: str
    status: Status
    reason: str


class _AdmissionDiagnostics(TypedDict, total=False):
    ci_document_issue: CIDocumentIssue
    original_issues: list[OriginalIssue]


class Admission(_AdmissionDiagnostics):
    status: Status
    findings: list[Finding]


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


def _not_required(task: dict) -> tuple[Status, str]:
    if requires_quality(task):
        return "recheck", "quality_requirement_conflict"
    return "no_local_veto", "not_required_in_pinned_manifest"


def _check_task(task: dict, row: dict, files: CheckFiles | None, *,
                reader: EvidenceReader | None = None) -> tuple[Status, str]:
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
        _, _, verdict = evaluate_file_gate(task, row, evidence, reader=reader)
    except (OSError, ValueError):
        return "recheck", "quality_evidence_unconfirmed"
    if verdict == "blocked":
        return "stop", "mandatory_check_blocked"
    if verdict == "verified_for_scope":
        return "no_local_veto", "verified_for_scope"
    return "recheck", "mandatory_check_unconfirmed"


def recheck(task: str, reason: str) -> Admission:
    return {"status": "recheck", "findings": [{"task": task, "status": "recheck", "reason": reason}]}


def _before_result(task: dict, files: CheckFiles | None, *,
                   reader: EvidenceReader | None = None) -> tuple[Status, str, PreparationRule | None]:
    if files is None:
        status, reason = _not_required(task)
        return status, reason, None
    try:
        rule = preparation_rule(task, files["label"], files["policy"], files["original"], reader=reader)
    except (OSError, ValueError):
        return "recheck", "preparation_inputs_unconfirmed", None
    return "no_local_veto", "preparation_inputs_verified", rule


DeferredRule = PreparationRule | ChangeSetRule
Assessment = tuple[Admission, DeferredRule | None]
CheckOutcome = tuple[Status, str]


@dataclass(frozen=True)
class MemberCheck:
    quality: CheckOutcome
    ci: CheckOutcome | None = None
    deferred: DeferredRule | None = None
    observation: ChangeSetObservation | None = None
    original_issues: tuple[OriginalIssue, ...] = ()
    original_rule: ChangeSetRule | None = None

    def findings(self, task: str) -> list[Finding]:
        # A summary never erases a different source's reason.
        outcomes = (self.quality,) if self.ci is None else (self.quality, self.ci)
        return [{"task": task, "status": status, "reason": reason}
                for status, reason in outcomes if status != "no_local_veto"]


AcceptanceStatus = Literal["eligible", "blocked", "incomplete", "already_accepted"]


@dataclass(frozen=True)
class AcceptanceAssessment:
    status: AcceptanceStatus
    findings: tuple[Finding, ...] = ()



def _summary(findings: list[Finding]) -> Status:
    if any(finding["status"] == "stop" for finding in findings):
        return "stop"
    return "recheck" if findings else "no_local_veto"


@dataclass
class ReviewedChecks:
    """One bounded, pinned input observation. Never reused by another invocation."""
    tasks: dict[str, dict]
    rows: dict[str, dict]
    checks: dict[str, CheckEntry]
    ci: ReviewedCI | None
    ci_document_issue: CIDocumentIssue | None = None
    change_repository: str | None = None
    reader: EvidenceReader | None = None
    root_check: Callable[[], None] | None = None
    _seen: dict[tuple[str, bool], MemberCheck] = field(default_factory=dict, init=False, repr=False)

    @cached_property
    def change_git(self) -> LocalGit:
        if self.change_repository is None:
            raise ValueError("Missing selected change repository.")
        return LocalGit(self.change_repository, root_check=self.root_check)

    def _inspect_change_set(self, task: dict, row: dict, files: CheckEntry, *, prework: bool) -> MemberCheck:
        unknown: CheckOutcome = ("recheck", "mandatory_check_unconfirmed")
        ci_unknown: CheckOutcome | None = ("recheck", "mandatory_ci_unconfirmed") if requires_ci(task) and not prework else None
        if not isinstance(files, ChangeSetFiles) or not is_change_set_mode(task["inputs"].get("quality_mode")):
            return MemberCheck(unknown, ci_unknown)
        try:
            repository = self.change_git
            if prework:
                prepared = prepare_change_set(task, row, files, repository, reader=self.reader)
                if not prepared.compiler_confirmed:
                    return MemberCheck(("recheck", "compiler_runtime_unconfirmed"),
                                       original_issues=prepared.original_issues)
                if prepared.original_issues:
                    return MemberCheck(("recheck", "original_applicability_unconfirmed"),
                                       original_issues=prepared.original_issues, original_rule=prepared.rule)
                return MemberCheck(("no_local_veto", "preparation_inputs_verified"), deferred=prepared.rule)
            observation = observe_change_set(task, row, files, repository, reader=self.reader)
        except (OSError, ValueError, subprocess.SubprocessError):
            return MemberCheck(unknown, ci_unknown)
        ci = ci_unknown
        if ci is not None and self.ci is not None and observation.identity is not None:
            ci = self.ci.evaluate_change_set(task, row, observation.identity)
        return MemberCheck(observation.outcome(), ci, observation=observation)

    def member(self, current: str, *, prework: bool) -> MemberCheck:
        key = (current, prework)
        if key not in self._seen:
            self._seen[key] = self._inspect(current, prework=prework)
        return self._seen[key]

    def _inspect(self, current: str, *, prework: bool) -> MemberCheck:
        task, row = self.tasks[current], self.rows[current]
        files = self.checks.get(current)
        if (isinstance(files, ChangeSetFiles) or "quality_mode" in task["inputs"] or "quality_base_commit" in task["inputs"]):
            return self._inspect_change_set(task, row, files, prework=prework)
        if current not in self.checks:
            quality: CheckOutcome = ("recheck", "mandatory_quality_unknown")
        elif prework:
            status, reason, rule = _before_result(task, files, reader=self.reader)
            return MemberCheck((status, reason), deferred=rule)
        else:
            quality = _check_task(task, row, files, reader=self.reader)
        ci = None
        if not prework and requires_ci(task):
            label = files["label"] if files is not None else None
            ci = self.ci.evaluate(task, row, label) if self.ci else ("recheck", "mandatory_ci_unconfirmed")
        return MemberCheck(quality, ci)

    def evaluate(self, task_id: str, *, before_dispatch: bool) -> Assessment:
        """Same rules for one draft and the report; shared ancestors keep one observation."""
        findings: list[Finding] = []
        deferred = None
        original_issues: tuple[OriginalIssue, ...] = ()
        for current in sorted(relevant_tasks(task_id, self.tasks)):
            prework = before_dispatch and current == task_id
            member = self.member(current, prework=prework)
            if prework:
                deferred = member.deferred
                original_issues = member.original_issues
            findings.extend(member.findings(current))
        # Fold severity only after collecting all independently observed facts.
        admission: Admission = {"status": _summary(findings), "findings": findings}
        if self.ci_document_issue is not None:
            admission["ci_document_issue"] = self.ci_document_issue
        if original_issues:
            admission["original_issues"] = list(original_issues)
        return admission, deferred


    def acceptance_candidate(self, task_id: str) -> AcceptanceAssessment:
        """Project the same facts, without treating a reviewed candidate as already accepted."""
        member = self.member(task_id, prework=False)
        ancestors = [finding for current in sorted(relevant_tasks(task_id, self.tasks) - {task_id})
                     for finding in self.member(current, prework=False).findings(current)]
        observation = member.observation
        all_clear = (observation is not None and observation.identity is not None and bool(observation.files)
                     and all(item["verdict"] == "clear" for item in observation.files))
        selected = member.findings(task_id)
        summary = _summary(ancestors + selected)
        if all_clear and observation is not None and observation.review == "reviewed":
            # The ordinary result correctly awaits acceptance. For this explicit
            # eligibility projection alone, that is not an outstanding quality check.
            selected = [finding for finding in selected if finding["reason"] != "mandatory_check_unconfirmed"]
        findings = tuple(sorted(ancestors + selected, key=lambda finding: finding["task"]))
        if summary == "stop":
            return AcceptanceAssessment("blocked", findings)
        if (self.ci_document_issue is not None or ancestors or not all_clear or observation is None
                or (member.ci is not None and member.ci[0] != "no_local_veto")):
            return AcceptanceAssessment("incomplete", findings)
        if observation.review == "accepted":
            return AcceptanceAssessment("already_accepted", findings)
        if observation.review == "reviewed":
            return AcceptanceAssessment("eligible", findings)
        return AcceptanceAssessment("incomplete", findings)


def read_reviewed_checks(document: dict, plan_report: dict, manifest: str, manifest_pin: str,
                         ci_proof: CIProof | None = None, *, change_repository: str | None = None,
                         reader: EvidenceReader | None = None,
                         root_check: Callable[[], None] | None = None) -> ReviewedChecks:
    tasks = {task["id"]: task for task in document["tasks"]}
    checks: dict[str, CheckEntry] = (read_change_manifest(manifest, manifest_pin, document["project"], reader=reader)
                                     if change_repository is not None else
                                     dict(read_quality_manifest(manifest, manifest_pin, document["project"], reader=reader)))
    if checks.keys() - tasks.keys():
        raise ValueError("Unbound quality manifest entries.")
    rows = {row["id"]: row for row in plan_report["tasks"]}
    ci, issue = read_reviewed_ci(ci_proof, document["project"], set(tasks), reader=reader, root_check=root_check)
    return ReviewedChecks(tasks, rows, checks, ci, issue, change_repository, reader, root_check)


def evaluate_strict_inputs(document: dict, plan_report: dict, task_id: str, manifest: str, manifest_pin: str,
                           *, before_dispatch: bool, ci_proof: CIProof | None = None,
                           change_repository: str | None = None) -> Assessment:
    if not any(t["id"] == task_id for t in document["tasks"]):
        return recheck(task_id, "task_not_found"), None
    try:
        evidence = read_reviewed_checks(document, plan_report, manifest, manifest_pin, ci_proof, change_repository=change_repository)
    except (OSError, ValueError):
        return recheck(task_id, "quality_manifest_unconfirmed"), None
    return evidence.evaluate(task_id, before_dispatch=before_dispatch)


def evaluate_admission(document: dict, plan_report: dict, task_id: str,
                       manifest: str, manifest_pin: str, *, ci_proof: CIProof | None = None) -> Admission:
    """Use only the already verified plan snapshot and fresh local gate evaluations."""
    verdict, _ = evaluate_strict_inputs(document, plan_report, task_id, manifest, manifest_pin, before_dispatch=False, ci_proof=ci_proof)
    return verdict


def evaluate_preparation(document: dict, plan_report: dict, task_id: str, manifest: str,
                         manifest_pin: str, *, ci_proof: CIProof | None = None) -> Assessment:
    """Check all ancestors, but only pinned pre-work inputs for the selected task."""
    return evaluate_strict_inputs(document, plan_report, task_id, manifest, manifest_pin, before_dispatch=True, ci_proof=ci_proof)
