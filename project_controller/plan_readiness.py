"""Read-only, plan-wide view of strict manual preparation. Never select a task."""

from collections import Counter
from functools import partial
from typing import Literal, TypedDict

from .admission import Admission, ReviewedChecks, read_reviewed_checks, relevant_tasks
from .ci_admission import CIDocumentIssue, CIProof
from .handoff import looks_sensitive
from .import_rule import OriginalIssue
from .strict_draft import strict_manual_draft
from .task_plan import PlanRow, coordination_advice, inspect_plan, read_snapshot

# Bound the sum of task-plus-ancestor visits; each actual (task, phase) observation
# is made at most once in this invocation. Never start a partial row on credit.
MAX_MEMBER_VISITS = 256

Preparation = Literal["not_prepared_in_plan", "not_evaluated", "stopped",
                      "requires_recheck", "not_prepared", "ready_for_manual_draft"]


class _RowDiagnostics(TypedDict, total=False):
    original_issues: list[OriginalIssue]


class ReadinessRow(_RowDiagnostics):
    id: str | None
    plan_stage: str
    plan_reason: str
    preparation: Preparation
    admission: str
    reason: str


class _ReadinessDiagnostics(TypedDict, total=False):
    ci_document_issue: CIDocumentIssue


class ReadinessReport(_ReadinessDiagnostics):
    schema_version: int
    kind: str
    status: str
    reason: str
    authorization: str
    execution: str
    transmission: str
    member_visits: int
    member_visit_limit: int
    counts: dict[Preparation, int]
    tasks: list[ReadinessRow]


def _plan_row(row: PlanRow, plan_reason: str) -> ReadinessRow:
    return {"id": None if looks_sensitive(row["id"]) else row["id"], "plan_stage": row["stage"],
            "plan_reason": plan_reason, "preparation": "not_prepared_in_plan",
            "admission": "not_evaluated", "reason": plan_reason}


def _summarize_result(view: ReadinessRow, draft: dict) -> None:
    admission = draft["admission"]
    status = admission["status"]
    view["admission"] = status
    if "original_issues" in admission:
        view["original_issues"] = admission["original_issues"]
    if status in ("stop", "recheck"):
        view["preparation"] = "stopped" if status == "stop" else "requires_recheck"
        view["reason"] = next(f["reason"] for f in admission["findings"] if f["status"] == status)
    else:
        view["preparation"] = "ready_for_manual_draft" if draft["status"] == "prepared" else "not_prepared"
        view["reason"] = draft["reason"]


def _observe_rows(document: dict, plan: dict, checks: ReviewedChecks | None, *,
                  admissions: dict[str, Admission] | None = None) -> tuple[list[ReadinessRow], int]:
    rows: list[ReadinessRow] = []
    used = 0
    for row in plan["tasks"]:  # inspect_plan already guarantees stable ID order.
        advice = coordination_advice(row)
        view = _plan_row(row, advice["reason"])
        rows.append(view)
        if advice["action"] != "prepare":
            continue
        if checks is None:
            view["preparation"] = "not_evaluated"
            view["reason"] = "quality_manifest_unconfirmed"
            continue
        cost = len(relevant_tasks(row["id"], checks.tasks))
        if used + cost > MAX_MEMBER_VISITS:
            view["preparation"] = "not_evaluated"
            view["reason"] = "observation_budget_exhausted"
            continue
        used += cost
        assess = partial(checks.evaluate, row["id"], before_dispatch=True)
        draft = strict_manual_draft(document, plan, row["id"], row["input_revision"], assess, before_dispatch=True)
        _summarize_result(view, draft)
        if admissions is not None:
            admissions[row["id"]] = draft["admission"]
    return rows, used


def _report(rows: list[ReadinessRow], visits: int, issue: str | None) -> ReadinessReport:
    counts = dict(Counter(row["preparation"] for row in rows))
    if issue is None and not rows:
        issue = "empty_plan"
    if issue is None and ("not_evaluated" in counts or "requires_recheck" in counts):
        issue = "incomplete_observation"
    return {"schema_version": 1, "kind": "local_manual_preparation_readiness",
            "status": "incomplete" if issue else "observed", "reason": issue or "plan_observed",
            "authorization": "not_evaluated", "execution": "not_performed", "transmission": "not_performed",
            "member_visits": visits, "member_visit_limit": MAX_MEMBER_VISITS, "counts": counts, "tasks": rows}


def observe_plan_readiness(path: str, manifest: str, manifest_pin: str, plan_pin: str,
                           *, ci_proof: CIProof | None = None, change_repository: str | None = None) -> ReadinessReport:
    """Observe a pinned snapshot, not queue ownership, permission, or a runnable handoff."""
    try:
        document = read_snapshot(path, expected_sha256=plan_pin)
        plan = inspect_plan(document)
    except (OSError, ValueError):
        return _report([], 0, "reviewed_plan_unconfirmed")
    issue = None
    try:
        checks: ReviewedChecks | None = read_reviewed_checks(document, plan, manifest, manifest_pin, ci_proof, change_repository=change_repository)
    except (OSError, ValueError):
        checks, issue = None, "quality_manifest_unconfirmed"
    return readiness_view(document, plan, checks, issue=issue)


def readiness_view(document: dict, plan: dict, checks: ReviewedChecks | None, *, issue: str | None = None,
                   admissions: dict[str, Admission] | None = None) -> ReadinessReport:
    """Project the existing bounded observation, sharing its member cache if supplied."""
    ci_issue = checks.ci_document_issue if checks is not None else None
    if ci_issue is not None:
        issue = "reviewed_ci_unconfirmed"
    rows, visits = _observe_rows(document, plan, checks, admissions=admissions)
    report = _report(rows, visits, issue)
    if ci_issue is not None:
        report["ci_document_issue"] = ci_issue
    return report
