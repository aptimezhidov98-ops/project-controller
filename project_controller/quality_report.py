"""Typed local quality observation and its optional lossless JSON presentation."""

import json
import keyword
import re
from itertools import groupby
from typing import Literal, TypedDict

from .task_plan import is_input_revision, is_task_id

MAX_LABEL_CHARS = 160
MAX_SOURCE_BYTES = 64 * 1024
_COMPONENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ISSUE_CODES = frozenset({
    "unsupported_source", "unparseable_source", "source_too_complex", "relative_import_unresolved",
    "dynamic_import_unresolved", "wildcard_import_unresolved",
})


def is_module_component(value: str) -> bool:
    return _COMPONENT.fullmatch(value) is not None and not keyword.iskeyword(value)


def is_source_label(value: object) -> bool:
    """A concrete supported Python file label; not permission to open a path."""
    return (isinstance(value, str) and len(value) <= MAX_LABEL_CHARS and value.endswith(".py")
            and all(is_module_component(part) for part in value[:-3].split("/")))


class QualityFinding(TypedDict):
    rule: str
    file: str
    line: int
    seen_in_original: bool | None


class QualityIssue(TypedDict):
    side: str
    code: str


class QualityReport(TypedDict):
    schema_version: int
    task: str
    input_revision: str
    policy_sha256: str
    original_sha256: str
    candidate_sha256: str
    file: str
    rule: str
    verdict: Literal["rejected", "unverified", "clear"]
    findings: list[QualityFinding]
    issues: list[QualityIssue]
    acceptance: Literal["not_evaluated"]


class FindingGroup(TypedDict):
    rule: str
    file: str
    seen_in_original: bool | None
    lines: list[int]


class UnsupportedQualityDisplay(ValueError):
    """The observation cannot be represented by this display contract."""


def _known_header(report: QualityReport) -> bool:
    return (type(report) is dict and report.keys() == QualityReport.__required_keys__
            and type(report["schema_version"]) is int and report["schema_version"] == 1
            and report["acceptance"] == "not_evaluated" and report["verdict"] in ("clear", "rejected", "unverified")
            and is_task_id(report["task"]) and is_task_id(report["rule"]) and is_source_label(report["file"])
            and all(is_input_revision(pin) for pin in (report["input_revision"], report["policy_sha256"],
                                                      report["original_sha256"], report["candidate_sha256"])))


def _known_issue(issue: QualityIssue) -> bool:
    return (type(issue) is dict and issue.keys() == QualityIssue.__required_keys__
            and issue["side"] in ("original", "candidate") and isinstance(issue["code"], str)
            and issue["code"] in _ISSUE_CODES)


def _known_finding(finding: QualityFinding) -> bool:
    # Pin this projection's fields explicitly: even an additive change to the
    # producer's TypedDict must not be silently lost when turning rows into groups.
    return (type(finding) is dict and finding.keys() == {"rule", "file", "line", "seen_in_original"}
            and is_task_id(finding["rule"]) and is_source_label(finding["file"])
            and type(finding["line"]) is int and finding["line"] > 0
            and (finding["seen_in_original"] is None or type(finding["seen_in_original"]) is bool))


def is_supported_quality_report(report: QualityReport) -> bool:
    """Whether a local observation matches the supported v1 presentation schema."""
    return (_known_header(report) and type(report["issues"]) is list and all(map(_known_issue, report["issues"]))
            and type(report["findings"]) is list and all(map(_known_finding, report["findings"])))


def _identity(finding: QualityFinding) -> tuple[str, str, bool | None]:
    return finding["rule"], finding["file"], finding["seen_in_original"]


def _grouped(report: QualityReport) -> dict[str, object]:
    groups: list[FindingGroup] = []
    for (rule, file, seen), rows in groupby(report["findings"], _identity):
        groups.append({"rule": rule, "file": file, "seen_in_original": seen, "lines": [row["line"] for row in rows]})
    # Replace the findings in place in the logical field order. Never mutate the
    # actual observation used by other consumers or consider two reports at once.
    output = {("finding_groups" if key == "findings" else key): (groups if key == "findings" else value)
              for key, value in report.items()}
    return {**output, "display": "grouped"}


def _utf8(value: object, newline: str) -> bytes:
    return (json.dumps(value, indent=2) + "\n").replace("\n", newline).encode("utf-8")


def quality_display_bytes(report: QualityReport, mode: Literal["full", "grouped", "compare"], newline: str) -> bytes:
    """Format one internal observation; byte counts exclude the comparison's own metadata."""
    if not is_supported_quality_report(report):
        raise UnsupportedQualityDisplay
    if mode == "full":
        return _utf8(report, newline)
    grouped = _grouped(report)
    grouped_bytes = _utf8(grouped, newline)
    if mode == "grouped":
        return grouped_bytes
    if mode != "compare":
        raise UnsupportedQualityDisplay
    full_size, grouped_size = len(_utf8(report, newline)), len(grouped_bytes)
    grouped["comparison"] = {"full_utf8_bytes": full_size, "grouped_utf8_bytes": grouped_size,
                            "saved_utf8_bytes": full_size - grouped_size}
    return _utf8(grouped, newline)
