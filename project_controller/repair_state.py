"""Recognize one deterministic repair declaration without extending plan v1."""

import hashlib
from copy import deepcopy
from dataclasses import dataclass

from .handoff import looks_sensitive
from .manual_draft import compact_json
from .quality_manifest import CHANGE_SET_MODE
from .task_plan import PlanRow, inspect_plan, is_input_revision, is_task_id


@dataclass(frozen=True)
class RepairContext:
    previous: dict
    previous_row: PlanRow
    current: dict
    current_row: PlanRow
    assignment_id: str


def repair_assignment(project: str, task: dict) -> str:
    result = task["result"]
    fields = ["manual-repair-assignment-v1", project, task["id"], result["assignment_id"],
              result["input_revision"], result["artifact_sha256"], result["tree"]]
    return "repair-" + hashlib.sha256(compact_json(fields).encode("ascii")).hexdigest()[:56]


def repair_source_candidate(task: dict, row: PlanRow) -> bool:
    return (task["inputs"].get("quality_mode") == CHANGE_SET_MODE and row["result_status"] == "applicable"
            and row["stage"] in ("produced", "reviewed", "changes_requested") and not row["issues"]
            and task.get("review", {}).get("decision") != "accepted")


def repair_attempt_candidate(project: str, task: dict, row: PlanRow) -> bool:
    """Cheap UI candidate only; the full reconstructed revision check is mandatory."""
    return (task["inputs"].get("quality_mode") == CHANGE_SET_MODE and row["stage"] == "assigned"
            and row["result_status"] == "stale" and is_input_revision(row["input_revision"])
            and "result" in task and task.get("review", {}).get("decision") != "accepted"
            and task.get("assignment_id") != task["result"]["assignment_id"]
            and task.get("assignment_id") == repair_assignment(project, task))


def _selected(document: dict, task_id: str) -> tuple[dict, PlanRow]:
    plan = inspect_plan(document)
    task = next((item for item in document["tasks"] if item["id"] == task_id), None)
    row = next((item for item in plan["tasks"] if item["id"] == task_id), None)
    if task is None or row is None:
        raise ValueError("Unknown repair task.")
    return task, row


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
    previous = deepcopy(document)
    old = next(task for task in previous["tasks"] if task["id"] == task_id)
    old["assignment_id"] = current["result"]["assignment_id"]
    _, old_row = _selected(previous, task_id)
    if (not repair_source_candidate(old, old_row) or not is_input_revision(old_row["input_revision"])
            or row["input_revision"] == old_row["input_revision"]
            or row["definition_revision"] == old_row["definition_revision"]
            or not all(is_task_id(value) and not looks_sensitive(value) for value in
                       (document["project"], task_id, old["assignment_id"]))):
        raise ValueError("Reconstructed old result or prerequisites are unconfirmed.")
    return RepairContext(previous, old_row, document, row, current["assignment_id"])


def declare_repair(document: dict, task_id: str, revision: str) -> RepairContext:
    old, row = _selected(document, task_id)
    if row["input_revision"] != revision or not repair_source_candidate(old, row):
        raise ValueError("Repair requires an applicable non-accepted result.")
    current = deepcopy(document)
    task = next(item for item in current["tasks"] if item["id"] == task_id)
    task["assignment_id"] = repair_assignment(document["project"], old)
    _, after = _selected(current, task_id)
    if after["input_revision"] is None:
        raise ValueError("Repair input revision is unconfirmed.")
    context = reconstruct_repair(current, task_id, after["input_revision"])
    if context.previous != document:
        raise ValueError("Repair would change other definitions.")
    return context
