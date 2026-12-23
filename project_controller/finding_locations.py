"""Display direct, candidate-side finding lines from one already evaluated file."""

from typing import Literal, TypedDict

from .handoff import looks_sensitive
from .quality import MAX_SOURCE_BYTES
from .quality_report import QualityReport, is_source_label, is_supported_quality_report
from .source_paths import permitted_source_path

_MAX_SHOWN = 64
LocationState = Literal["available", "partial", "unavailable", "not_applicable"]


class FindingBinding(TypedDict):
    rule: str
    input_revision: str
    candidate_sha256: str
    policy_sha256: str
    tree: str
    reviewed_plan_sha256: str


class FindingLocations(TypedDict):
    file: str
    scope: Literal["direct_candidate_lines"]
    state: LocationState
    reason: str
    binding: FindingBinding | None
    total: int | None
    shown: int
    omitted: int | None
    lines: list[int]


def selectable_file(label: str) -> bool:
    return is_source_label(label) and permitted_source_path(label)


def no_locations(file: str, state: Literal["not_applicable", "unavailable"], reason: str) -> FindingLocations:
    return {"file": file, "scope": "direct_candidate_lines", "state": state, "reason": reason, "binding": None,
            "total": None, "shown": 0, "omitted": None, "lines": []}


def _has_selected_coordinates(quality: QualityReport, file: str, revision: str, candidate: str) -> bool:
    return (is_supported_quality_report(quality) and quality["file"] == file and not looks_sensitive(quality["rule"])
            and quality["input_revision"] == revision and quality["candidate_sha256"] == candidate
            and all(row["file"] == file and row["rule"] == quality["rule"] and row["line"] <= MAX_SOURCE_BYTES + 1
                    for row in quality["findings"]))


def observed_locations(file: str, quality: QualityReport, *, reason: str, revision: str, candidate: str,
                       tree: str, plan_pin: str) -> FindingLocations:
    """Summarize only the selected check. Never infer coordinates from a review or an import chain."""
    if not _has_selected_coordinates(quality, file, revision, candidate):
        return no_locations(file, "unavailable", "unsupported_observation")
    rows = quality["findings"]
    if not rows and quality["issues"]:
        return no_locations(file, "unavailable", "incomplete_quality_observation")
    if not rows and reason in {"review_changes_requested", "forbidden_indirect_import", "indirect_import_unverified"}:
        return no_locations(file, "not_applicable", "not_a_direct_finding")
    lines = [row["line"] for row in rows[:_MAX_SHOWN]]
    omitted = len(rows) - len(lines)
    state: LocationState = "partial" if omitted or quality["issues"] else "available"
    binding: FindingBinding = {"rule": quality["rule"], "input_revision": revision, "candidate_sha256": candidate,
                               "policy_sha256": quality["policy_sha256"], "tree": tree, "reviewed_plan_sha256": plan_pin}
    return {"file": file, "scope": "direct_candidate_lines", "state": state,
            "reason": "incomplete_quality_observation" if quality["issues"] else "row_limit" if omitted else "observed",
            "binding": binding, "total": len(rows), "shown": len(lines), "omitted": omitted, "lines": lines}
