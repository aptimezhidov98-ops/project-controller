"""Project the same fresh change-set observation used by strict preparation."""

from typing import cast

from .admission import ReviewedChecks, read_reviewed_checks
from .change_set_result import FileResult
from .ci_admission import CIProof
from .handoff import looks_sensitive
from .python_compilation import current_compiler_target, valid_compiler_target
from .quality_manifest import COMPILED_CHANGE_SET_MODE, is_change_set_mode
from .repair_state import observe_lineage_progress
from .task_plan import (
    PlanRow,
    criteria_review_required,
    inspect_plan,
    read_snapshot,
    repair_budget,
)


def criteria_review_summary(task: dict, checks: list[dict] | None, *, status: str) -> dict:
    statuses = [mark["status"] for mark in checks] if checks is not None else ["unknown"] * len(task["criteria"])
    return {"status": status, "total": len(statuses), "met": statuses.count("met"), "not_met": statuses.count("not_met"),
            "unknown": statuses.count("unknown"), "checks": [{"index": i, "status": value} for i, value in enumerate(statuses, 1)],
            "evidence": "reviewer_declared_not_verified"}


def _criteria_view(task: dict, observed_review: str | None) -> dict:
    if not criteria_review_required(task):
        return {}
    if observed_review in ("reviewed", "accepted", "changes_requested"):
        return {"criteria_review": criteria_review_summary(task, task["review"]["criteria_checks"], status="declared")}
    return {"criteria_review": criteria_review_summary(task, None, status="not_received")}


def empty_result_view() -> dict[str, object]:
    return {
        "schema_version": 1, "kind": "local_change_set_result", "task": None, "input_revision": None,
        "artifact_sha256": None, "base_commit": None, "result_commit": None, "base_tree": None, "tree": None,
        "files": [], "policy_sha256": None, "rule": None, "findings": [], "verdict": "recheck", "reason": "reviewed_inputs_unconfirmed", "review_status": "unverified",
        "ci": {"status": "not_evaluated", "reason": "inputs_unconfirmed"},
        "repair_draft": None, "acceptance": "not_evaluated", "authorization": "not_evaluated",
    }

def _repair_file(item: FileResult) -> dict:
    repair: dict[str, object] = {"file": item["file"], "lines": item["lines"], "omitted": item["omitted"]}
    if "compilation" in item:
        repair.update(import_verdict=item["import_verdict"], compilation=item["compilation"])
    return repair


def result_view(checks: ReviewedChecks, task_id: str, revision: str, plan_pin: str) -> tuple[dict[str, object], int]:
    view = empty_result_view()
    if (looks_sensitive(task_id) or task_id not in checks.tasks or checks.rows[task_id]["input_revision"] != revision
            or not is_change_set_mode(checks.tasks[task_id]["inputs"].get("quality_mode"))):
        return view, 4
    task = checks.tasks[task_id]
    if task["inputs"].get("quality_mode") == COMPILED_CHANGE_SET_MODE:
        target = task["inputs"].get("quality_python")
        view.update(quality_mode=COMPILED_CHANGE_SET_MODE, quality_python=target if valid_compiler_target(target) else None,
                    compiler_python=current_compiler_target())
    budget = repair_budget(task)
    if budget is not None:
        view["repair_budget"] = budget
    member = checks.member(task_id, prework=False)
    view.update(task=task_id, input_revision=revision, reason=member.quality[1])
    if checks.ci_document_issue is not None:
        view["ci_document_issue"] = checks.ci_document_issue
    view["findings"] = member.findings(task_id)
    if member.ci is not None:
        view["ci"] = {"status": member.ci[0], "reason": member.ci[1]}
    else:
        view["ci"] = {"status": "not_required", "reason": "no_ci_requirement"}
    observation = member.observation
    if budget is not None:
        view["repair_progress"] = observe_lineage_progress(task, cast(PlanRow, checks.rows[task_id]), observation)
    view.update(_criteria_view(task, observation.review if observation is not None else None))
    if observation is None:
        return view, 4
    view.update(files=list(observation.files), review_status=observation.review, reason=observation.reason,
                policy_sha256=observation.policy_sha, rule=observation.rule_id)
    identity = observation.identity
    if identity is not None:
        view.update(artifact_sha256=identity.digest, base_commit=identity.base, result_commit=identity.result,
                    base_tree=identity.base_tree, tree=identity.tree)
        violations = [_repair_file(item) for item in observation.files if item["verdict"] == "rejected"]
        if violations:
            view["repair_draft"] = {
                "kind": "change_set_repair_v1", "task": task_id, "input_revision": revision,
                "reviewed_plan_sha256": plan_pin, "artifact_sha256": identity.digest,
                "result_commit": identity.result, "tree": identity.tree, "files": violations,
                "policy_sha256": observation.policy_sha, "rule": observation.rule_id,
                "recheck": "whole_change_set_requires_fresh_evidence_and_independent_review",
                "acceptance": "not_evaluated", "authorization": "not_evaluated",
            }
    findings = member.findings(task_id)
    verdict, code = (("blocked", 3) if any(f["status"] == "stop" for f in findings)
                     else ("recheck", 4) if findings else ("verified_for_scope", 0))
    view["verdict"] = verdict
    return view, code

def assess_result(path: str, task_id: str, revision: str, manifest: str, manifest_pin: str,
                  plan_pin: str, repository: str, ci_proof: CIProof | None) -> tuple[dict[str, object], int]:
    try:
        document = read_snapshot(path, expected_sha256=plan_pin)
        plan = inspect_plan(document)
        checks = read_reviewed_checks(document, plan, manifest, manifest_pin, ci_proof, change_repository=repository)
        return result_view(checks, task_id, revision, plan_pin)
    except (OSError, ValueError):
        return empty_result_view(), 4
