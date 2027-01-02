"""Recognize deterministic manual repair declarations and optional bounded lineage."""
from copy import deepcopy
from dataclasses import dataclass
from typing import Literal, TypedDict

from .change_set_result import ChangeSetObservation, FileResult
from .handoff import looks_sensitive
from .quality_manifest import COMPILED_CHANGE_SET_MODE, is_change_set_mode
from .task_plan import (
    MANUAL_REPAIR_LIMIT,
    PlanRow,
    inspect_plan,
    is_input_revision,
    is_task_id,
    repair_assignment_id,
    repair_budget,
)


@dataclass(frozen=True)
class RepairContext:
    previous: dict
    previous_row: PlanRow
    current: dict
    current_row: PlanRow
    assignment_id: str


def repair_assignment(project: str, task: dict) -> str:
    result = task["result"]
    return repair_assignment_id(project, task["id"], result["assignment_id"], result["input_revision"],
                                result["artifact_sha256"], result["tree"])


def repair_source_candidate(task: dict, row: PlanRow) -> bool:
    return (is_change_set_mode(task["inputs"].get("quality_mode")) and row["result_status"] == "applicable"
            and row["stage"] in ("produced", "reviewed", "changes_requested") and not row["issues"]
            and task.get("review", {}).get("decision") != "accepted")


def repair_attempt_candidate(project: str, task: dict, row: PlanRow) -> bool:
    """Cheap UI candidate only; the full reconstructed revision check is mandatory."""
    return (is_change_set_mode(task["inputs"].get("quality_mode")) and row["stage"] == "assigned"
            and row["result_status"] == "stale" and is_input_revision(row["input_revision"])
            and "result" in task and task.get("review", {}).get("decision") != "accepted"
            and (MANUAL_REPAIR_LIMIT not in task["inputs"] or bool(task.get("repair_history")))
            and task.get("assignment_id") != task["result"]["assignment_id"]
            and task.get("assignment_id") == repair_assignment(project, task))


def _selected(document: dict, task_id: str) -> tuple[dict, PlanRow]:
    plan = inspect_plan(document)
    task = next((item for item in document["tasks"] if item["id"] == task_id), None)
    row = next((item for item in plan["tasks"] if item["id"] == task_id), None)
    if task is None or row is None:
        raise ValueError("Unknown repair task.")
    return task, row


def select_repair_source(document: dict, task_id: str, revision: str) -> tuple[dict, PlanRow]:
    old, row = _selected(document, task_id)
    if (row["input_revision"] != revision or not repair_source_candidate(old, row)
            or not all(is_task_id(value) and not looks_sensitive(value) for value in
                       (document["project"], task_id, old["assignment_id"]))):
        raise ValueError("Repair requires an applicable non-accepted result.")
    return old, row


def _history_entry(task: dict, successor: str) -> dict:
    result = task["result"]
    return {"from_assignment_id": result["assignment_id"], "from_definition_revision": result["definition_revision"],
            "from_input_revision": result["input_revision"], "from_artifact_sha256": result["artifact_sha256"],
            "from_tree": result["tree"], "next_assignment_id": successor}


def _previous_document(document: dict, task_id: str, current: dict) -> dict:
    previous = deepcopy(document)
    old = next(task for task in previous["tasks"] if task["id"] == task_id)
    old["assignment_id"] = current["result"]["assignment_id"]
    if MANUAL_REPAIR_LIMIT in current["inputs"]:
        history = old.get("repair_history", [])
        if not history or history[-1] != _history_entry(current, current["assignment_id"]):
            raise ValueError("Repair history does not match preserved prior result.")
        history.pop()
        if not history:
            old.pop("repair_history")
    return previous


def _unused(document: dict, task_id: str, assignment: str) -> bool:
    for task in document["tasks"]:
        rows = (task.get("result", {}), task.get("review", {})) if task["id"] == task_id else (
            task, task.get("result", {}), task.get("review", {}))
        if any(record.get("assignment_id") == assignment for record in rows):
            return False
    return True


def reconstruct_repair(document: dict, task_id: str, revision: str) -> RepairContext:
    current, row = _selected(document, task_id)
    if (row["input_revision"] != revision or not repair_attempt_candidate(document["project"], current, row)
            or not _unused(document, task_id, current["assignment_id"])):
        raise ValueError("Repair declaration is unconfirmed.")
    previous = _previous_document(document, task_id, current)
    old, old_row = _selected(previous, task_id)
    if (not repair_source_candidate(old, old_row) or not is_input_revision(old_row["input_revision"])
            or row["input_revision"] == old_row["input_revision"]
            or row["definition_revision"] == old_row["definition_revision"]
            or not all(is_task_id(value) and not looks_sensitive(value) for value in
                       (document["project"], task_id, old["assignment_id"]))):
        raise ValueError("Reconstructed old result or prerequisites are unconfirmed.")
    return RepairContext(previous, old_row, document, row, current["assignment_id"])


def declare_repair(document: dict, task_id: str, revision: str) -> RepairContext:
    old, _ = select_repair_source(document, task_id, revision)
    budget = repair_budget(old)
    if budget is not None and budget["remaining"] == 0:
        raise ValueError("Repair lineage limit exhausted.")
    current = deepcopy(document)
    task = next(item for item in current["tasks"] if item["id"] == task_id)
    task["assignment_id"] = repair_assignment(document["project"], old)
    if budget is not None:
        task.setdefault("repair_history", []).append(_history_entry(old, task["assignment_id"]))
    _, after = _selected(current, task_id)
    if after["input_revision"] is None:
        raise ValueError("Repair input revision is unconfirmed.")
    context = reconstruct_repair(current, task_id, after["input_revision"])
    if context.previous != document:
        raise ValueError("Repair would change other definitions.")
    return context


class LineageProgress(TypedDict):
    status: Literal["no_declared_history", "not_comparable", "no_proven_current_violation",
                    "no_matching_declared_tree", "declared_tree_recurrence"]
    current_evidence: Literal["not_evaluated", "not_confirmed", "mandatory_quality_clear", "mandatory_quality_rejected"]
    matching_entries: list[int]
    prior_evidence: Literal["declared_lineage_only"]
    comparable_cause: Literal["not_established"]
    model_quality: Literal["not_evaluated"]
    progress: Literal["not_established"]
    advice: Literal["not_evaluated", "review_cause_before_repeating"]


def _complete_file(item: FileResult, *, compiled: bool) -> bool:
    if (item["verdict"] not in ("clear", "rejected") or item["issues"] or item["omitted"]
            or not is_input_revision(item["original_sha256"]) or not is_input_revision(item["candidate_sha256"])):
        return False
    if not compiled:
        return True
    compilation = item.get("compilation")
    return (compilation is not None and compilation["status"] in ("compiled", "failed")
            and item.get("import_verdict") in ("clear", "rejected"))


def _confirmed_current(task: dict, row: PlanRow, observation: ChangeSetObservation | None) -> bool:
    if observation is None or observation.identity is None or not repair_source_candidate(task, row):
        return False
    identity, result = observation.identity, task["result"]
    if (result["tree"] != identity.tree or result["artifact_sha256"] != identity.digest
            or observation.policy_sha != task["inputs"].get("quality_policy")):
        return False
    files = observation.files
    compiled = task["inputs"]["quality_mode"] == COMPILED_CHANGE_SET_MODE
    return (len(files) == len(task["scope"]) and {item["file"] for item in files} == set(task["scope"])
            and all(_complete_file(item, compiled=compiled) for item in files))


def observe_lineage_progress(task: dict, row: PlanRow, observation: ChangeSetObservation | None) -> LineageProgress:
    """Use one inspected bounded lineage and fresh local evidence, not past run claims.

    Opaque historical revisions do not establish comparable inputs, policy,
    base, criteria, or the execution of the old checks. Same tree is only a
    recurrence in the selected declaration; different tree is not progress.
    """
    history = task.get("repair_history", [])
    report: LineageProgress = {"status": "not_comparable", "current_evidence": "not_confirmed",
                               "matching_entries": [], "prior_evidence": "declared_lineage_only",
                               "comparable_cause": "not_established", "model_quality": "not_evaluated",
                               "progress": "not_established", "advice": "not_evaluated"}
    if not history:
        report["status"] = "no_declared_history"
        report["current_evidence"] = "not_evaluated"
        return report
    if observation is None or not _confirmed_current(task, row, observation):
        return report
    if not any(item["verdict"] == "rejected" for item in observation.files):
        report["status"] = "no_proven_current_violation"
        report["current_evidence"] = "mandatory_quality_clear"
        return report
    matches = [index for index, entry in enumerate(history, 1) if entry["from_tree"] == task["result"]["tree"]]
    report["current_evidence"] = "mandatory_quality_rejected"
    report["matching_entries"] = matches
    if matches:
        report["status"] = "declared_tree_recurrence"
        report["advice"] = "review_cause_before_repeating"
    else:
        report["status"] = "no_matching_declared_tree"
    return report
