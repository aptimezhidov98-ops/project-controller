"""Prepare and reconfirm one explicit workspace draft with the canonical strict rules."""

import hashlib
import json
from dataclasses import dataclass
from functools import partial
from typing import Any

from .admission import Assessment, read_reviewed_checks, recheck
from .ci_admission import requires_ci
from .handoff import looks_sensitive
from .manual_draft import DRAFT_MAX_BYTES
from .project_plan_view import (
    EvidenceStamps,
    PlanViewError,
    ProjectEvidenceReader,
    project_root_access,
    read_observed_plan,
    require_project_available,
)
from .project_review_view import ReviewBundle, describe_strict_draft
from .strict_draft import strict_manual_draft
from .task_plan import decode_snapshot, inspect_plan


@dataclass(frozen=True)
class StrictDraftObservation:
    bundle: ReviewBundle
    task_id: str
    input_revision: str | None
    report: dict[str, Any]
    explanation: str
    text: str | None
    text_sha256: str | None
    stamps: EvidenceStamps

    @property
    def copyable(self) -> bool:
        if self.text is None or self.text_sha256 is None:
            return False
        try:
            data = self.text.encode("utf-8")
        except UnicodeError:
            return False
        return (len(data) <= DRAFT_MAX_BYTES and hashlib.sha256(data).hexdigest() == self.text_sha256
                and self.report["status"] == "prepared" and self.report["admission"]["status"] == "no_local_veto"
                and self.report["authorization"] == "not_evaluated")


def _assess(bundle: ReviewBundle, document: dict, plan: dict, task_id: str,
            reader: ProjectEvidenceReader) -> Assessment:
    try:
        checks = read_reviewed_checks(document, plan, bundle.manifest, bundle.manifest_pin, bundle.ci,
                                      change_repository=bundle.project.path, reader=reader,
                                      root_check=partial(require_project_available, bundle.project))
    except (OSError, ValueError):
        return recheck(task_id, "quality_manifest_unconfirmed"), None
    return checks.evaluate(task_id, before_dispatch=True)


def _render_payload(report: dict[str, Any]) -> str | None:
    if (report["status"] != "prepared" or report["admission"]["status"] != "no_local_veto"
            or report["authorization"] != "not_evaluated" or report["draft"] is None):
        return None
    return render_manual_payload(report["draft"])


def render_manual_payload(payload: dict[str, Any]) -> str | None:
    # Preserve the complete canonical payload, including any deferred rule.
    # No truncation, no arbitrary selected input values, no source text.
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if len(text.encode("utf-8")) <= DRAFT_MAX_BYTES:
        return text
    # Keep every field if pretty whitespace alone would exceed the limit.
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return text if len(text.encode("utf-8")) <= DRAFT_MAX_BYTES else None


def prepare_strict_observed_draft(bundle: ReviewBundle, task_id: str, *,
                                  expected_stamps: EvidenceStamps | None = None) -> StrictDraftObservation:
    """Fresh selected-task closure only; nothing is sent, saved or executed."""
    selected = next((task for task in bundle.plan.tasks if task.id == task_id), None)
    if selected is None or looks_sensitive(task_id):
        raise PlanViewError("Выбранная задача не подтверждена.")
    reader = ProjectEvidenceReader(bundle.project, expected=expected_stamps)
    with project_root_access(bundle.project):
        document = decode_snapshot(read_observed_plan(bundle.project, bundle.plan))
        plan = inspect_plan(document)
        assess = partial(_assess, bundle, document, plan, task_id, reader)
        report = strict_manual_draft(document, plan, task_id, selected.input_revision, assess, before_dispatch=True)
        text = _render_payload(report)
        selected_task = next(task for task in document["tasks"] if task["id"] == task_id)
        explanation = describe_strict_draft(report, rendered=text is not None, future_ci=requires_ci(selected_task))
        reader.confirm()
        read_observed_plan(bundle.project, bundle.plan)
    require_project_available(bundle.project)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest() if text is not None else None
    return StrictDraftObservation(bundle, task_id, selected.input_revision, report, explanation,
                                  text, digest, reader.snapshot())
