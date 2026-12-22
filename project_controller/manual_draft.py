"""Canonical information-only copy of one ready task from an inspected plan."""

import json
from typing import Any, Literal, TypedDict

from .task_plan import coordination_advice

DRAFT_MAX_BYTES = 8192


class ManualDraftPayload(TypedDict):
    project: str
    id: str
    role: str
    goal: str
    criteria: list[str]
    scope: list[str]
    constraints: list[str]
    input_revision: str | None


class ManualDraftReport(TypedDict):
    schema_version: int
    status: Literal["prepared", "not_prepared"]
    task: str
    authorization: Literal["not_evaluated"]
    reason: str
    draft: ManualDraftPayload | None


def compact_json(value: object) -> str:
    # ASCII escapes preserve exact UTF-8 bytes independent of terminal encoding.
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def prepare_manual_draft(document: dict[str, Any], plan_report: dict[str, Any], task_id: str,
                         expected_revision: str | None) -> ManualDraftReport:
    """Use a caller-inspected snapshot and its expected revision, not an execution permit."""
    report: ManualDraftReport = {"schema_version": 1, "status": "not_prepared", "task": task_id,
                                "authorization": "not_evaluated", "reason": "task_not_found", "draft": None}
    row = next((item for item in plan_report["tasks"] if item["id"] == task_id), None)
    if row is None:
        return report
    advice = coordination_advice(row)
    if advice["action"] != "prepare":
        report["reason"] = advice["reason"]
        return report
    if row["input_revision"] != expected_revision:
        report["reason"] = "input_revision_mismatch"
        return report

    task = next(item for item in document["tasks"] if item["id"] == task_id)
    if row["stage"] != "ready" or {"assignment_id", "result", "review"} & task.keys():
        report["reason"] = "plan_state_unverified"
        return report
    copy_text = (task["goal"], *task["criteria"], *task["scope"], *task["constraints"])
    if not all(text.isprintable() for text in copy_text):
        report["reason"] = "unsafe_copy_content"
        return report

    draft: ManualDraftPayload = {"project": document["project"], "id": task["id"], "role": task["role"],
                                 "goal": task["goal"], "criteria": task["criteria"], "scope": task["scope"],
                                 "constraints": task["constraints"], "input_revision": row["input_revision"]}
    if len(compact_json(draft).encode("utf-8")) > DRAFT_MAX_BYTES:
        report["reason"] = "draft_too_large"
        return report
    report["status"] = "prepared"
    report["reason"] = "local_plan_for_manual_copy"
    report["draft"] = draft
    return report
