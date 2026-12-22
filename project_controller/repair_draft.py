"""Format fresh manual repair evidence and compare an explicitly pinned prior record."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, TypedDict, cast

from .json_input import decode_local_json
from .local_file import read_local_bytes
from .quality import MAX_SOURCE_BYTES, is_source_label
from .task_plan import is_input_revision, is_task_id, is_tree_sha

_MAX_LINES = 64
_MAX_DRAFT_BYTES = 8192
_MAX_PREVIOUS_BYTES = 16 * 1024
PREVIOUS_REPAIR_OPTIONS = ("previous-repair", "previous-repair-sha256")
_CHANGE = "Remove the forbidden dependency at the listed lines without changing or disabling the rule."
_RECHECK = "Rerun the quality check on the new bytes and obtain a fresh independent review."


class RepairDraft(TypedDict):
    file: str
    lines: list[int]
    rule: str
    input_revision: str
    tree: str
    candidate_sha256: str
    reviewed_plan_sha256: str
    policy_sha256: str
    reason: str
    change: str
    recheck: str


class RepairReport(TypedDict):
    status: str
    reason: str
    authorization: str
    draft: RepairDraft | None


def _result_matches(task: Mapping[str, object], row: Mapping[str, object],
                    report: Mapping[str, object], candidate: str) -> bool:
    result = task.get("result")
    return (task.get("scope") == [report["file"]] and row.get("result_status") == "applicable"
            and isinstance(result, dict) and result.get("tree") == report["tree"]
            and result.get("artifact_sha256") == candidate)


def _withheld(reason: str) -> RepairReport:
    return {"status": "not_prepared", "reason": reason, "authorization": "not_evaluated", "draft": None}


def build_repair_draft(task: Mapping[str, object], row: Mapping[str, object],
                       report: Mapping[str, object]) -> RepairReport:
    """Never use a pasted gate report as authority; only called by the local gate."""
    quality = report["quality"]
    if not isinstance(quality, dict) or quality.get("verdict") != "rejected" or not quality.get("findings"):
        return _withheld("no_proven_file_violation")
    candidate: str = quality["candidate_sha256"]
    if not _result_matches(task, row, report, candidate):
        return _withheld("result_not_current_for_file")
    findings = quality["findings"]
    if len(findings) > _MAX_LINES:
        return _withheld("too_many_findings")
    draft: RepairDraft = {
        "file": quality["file"], "lines": [finding["line"] for finding in findings], "rule": quality["rule"],
        "input_revision": quality["input_revision"], "tree": str(report["tree"]),
        "candidate_sha256": candidate, "reviewed_plan_sha256": str(report["reviewed_plan_sha256"]),
        "policy_sha256": quality["policy_sha256"], "reason": "forbidden_import",
        "change": _CHANGE, "recheck": _RECHECK,
    }
    if len(json.dumps(draft, ensure_ascii=True).encode("ascii")) > _MAX_DRAFT_BYTES:
        return _withheld("draft_too_large")
    return {"status": "prepared", "reason": "proven_file_violation", "authorization": "not_evaluated", "draft": draft}


class RepairProgress(TypedDict):
    status: Literal["same_observed_violation", "not_comparable", "unknown", "not_evaluated"]
    advice: Literal["review_cause_before_repeating", "inspect_current_violation", "verify_previous_repair", "not_evaluated"]


@dataclass(frozen=True)
class PreviousRepair:
    path: str
    sha256: str


def previous_repair_request(path: str | None, pin: str | None, *, enabled: bool) -> PreviousRepair | None:
    """Recognize a complete explicit pair, only in a mode that prepares a repair."""
    if path is None and pin is None:
        return None
    if not enabled or not path or pin is None or not is_input_revision(pin):
        raise ValueError("Provide one previous repair and exact SHA-256 pin in the repair mode.")
    return PreviousRepair(path, pin)


def _valid_lines(value: object) -> bool:
    return (type(value) is list and 1 <= len(value) <= _MAX_LINES
            and all(type(line) is int and 1 <= line <= MAX_SOURCE_BYTES + 1 for line in value)
            and value == sorted(set(value)))


def _valid_binding(draft: dict) -> bool:
    return (is_source_label(draft["file"]) and is_task_id(draft["rule"]) and is_tree_sha(draft["tree"])
            and all(is_input_revision(draft[key]) for key in ("input_revision", "candidate_sha256",
                                                             "reviewed_plan_sha256", "policy_sha256"))
            and _valid_lines(draft["lines"]))


def _prepared_payload(report: object) -> RepairDraft | None:
    # Only the existing complete prepared repair object, never a pasted gate or
    # its outer verdict. Fixed instruction text is part of the closed schema.
    if (type(report) is not dict or set(report) != set(RepairReport.__annotations__)
            or report["status"] != "prepared" or report["reason"] != "proven_file_violation"
            or report["authorization"] != "not_evaluated"):
        return None
    draft = report["draft"]
    if (type(draft) is not dict or set(draft) != set(RepairDraft.__annotations__)
            or draft["reason"] != "forbidden_import" or draft["change"] != _CHANGE or draft["recheck"] != _RECHECK):
        return None
    if not _valid_binding(draft) or len(json.dumps(draft, ensure_ascii=True).encode("ascii")) > _MAX_DRAFT_BYTES:
        return None
    return cast(RepairDraft, draft)


def compare_manual_repair(current: RepairReport | None, prior: object) -> RepairProgress:
    """Compare claims in prior bytes to fresh current evidence, never execution or acceptance."""
    if current is None or current.get("status") != "prepared" or current.get("draft") is None:
        return {"status": "not_evaluated", "advice": "not_evaluated"}
    fresh = _prepared_payload(current)
    if fresh is None:
        return {"status": "not_comparable", "advice": "inspect_current_violation"}
    previous = _prepared_payload(prior)
    if previous is None:
        return {"status": "unknown", "advice": "verify_previous_repair"}
    # The fresh input revision binds the task, project, assignment and inputs
    # through the inspected definition. The reviewed-plan hash binds the entire
    # pinned snapshot. Compare both, along with all other existing draft fields.
    if fresh != previous:
        return {"status": "not_comparable", "advice": "inspect_current_violation"}
    return {"status": "same_observed_violation", "advice": "review_cause_before_repeating"}


def compare_pinned_repair(current: RepairReport | None, reference: PreviousRepair) -> RepairProgress:
    # No read is needed when there is no comparable freshly prepared repair.
    initial = compare_manual_repair(current, None)
    if initial["status"] != "unknown":
        return initial
    try:
        data = read_local_bytes(reference.path, _MAX_PREVIOUS_BYTES, expected_sha256=reference.sha256)
        prior = decode_local_json(data, max_depth=3)
    except (OSError, ValueError):
        return initial
    return compare_manual_repair(current, prior)
