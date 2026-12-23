"""Canonical strict manual preparation using the selected plan and its evidence."""

from collections.abc import Callable
from typing import Any

from .admission import Admission, Assessment, recheck
from .manual_draft import DRAFT_MAX_BYTES, compact_json, prepare_manual_draft
from .quality import PreparationRule


def strict_manual_draft(document: dict, report: dict, task_id: str, expected_revision: str | None,
                        assess: Callable[[], Assessment], *, before_dispatch: bool) -> dict[str, Any]:
    """Run the entire decision once; a stale selection must not trigger evidence reads."""
    draft: dict[str, Any] = dict(prepare_manual_draft(document, report, task_id, expected_revision))
    if draft["reason"] == "input_revision_mismatch":
        admission, deferred = recheck(task_id, "input_revision_mismatch"), None
    else:
        admission, deferred = assess()
    return _finish(draft, admission, deferred, before_dispatch=before_dispatch)


def unconfirmed_strict_draft(task_id: str, *, before_dispatch: bool) -> dict[str, Any]:
    draft = {"schema_version": 1, "task": task_id, "authorization": "not_evaluated"}
    return _finish(draft, recheck(task_id, "reviewed_plan_unconfirmed"), None, before_dispatch=before_dispatch)


def _finish(draft: dict[str, Any], admission: Admission, deferred: PreparationRule | None,
            *, before_dispatch: bool) -> dict[str, Any]:
    if admission["status"] != "no_local_veto":
        if draft.get("status") != "not_prepared":
            draft["reason"] = "mandatory_quality_" + admission["status"]
        draft.update(status="not_prepared", draft=None)
    draft["admission"] = admission
    if before_dispatch:
        payload = draft["draft"]
        if payload is not None and deferred is not None:
            payload["quality_after_result"] = deferred
            if len(compact_json(payload).encode("utf-8")) > DRAFT_MAX_BYTES:
                draft.update(status="not_prepared", reason="draft_too_large", draft=None)
        draft["mode"] = "before_dispatch"
        draft["next_action"] = _preparation_action(draft)
    return draft


def _preparation_action(draft: dict) -> str:
    if draft["status"] == "prepared":
        return "review_and_copy"
    admission = draft["admission"]
    if admission["status"] == "stop":
        return "resolve_quality_block"
    if draft["reason"] == "dependency_unaccepted" and all(
            item["reason"] == "current_result_unconfirmed" for item in admission["findings"]):
        return "wait_for_predecessor"
    if draft["reason"] == "accepted_in_plan" and admission["status"] == "no_local_veto":
        return "none"
    return "recheck"
