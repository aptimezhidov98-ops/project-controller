"""Format a manual correction draft from newly computed one-file gate evidence."""

import json
from collections.abc import Mapping
from typing import TypedDict

_MAX_LINES = 64
_MAX_DRAFT_BYTES = 8192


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
        "change": "Remove the forbidden dependency at the listed lines without changing or disabling the rule.",
        "recheck": "Rerun the quality check on the new bytes and obtain a fresh independent review.",
    }
    if len(json.dumps(draft, ensure_ascii=True).encode("ascii")) > _MAX_DRAFT_BYTES:
        return _withheld("draft_too_large")
    return {"status": "prepared", "reason": "proven_file_violation", "authorization": "not_evaluated", "draft": draft}
