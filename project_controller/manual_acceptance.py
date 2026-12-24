"""Explicit two-phase publication of one manually accepted local plan snapshot."""

import hashlib
import json
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TypedDict

from .admission import (
    AcceptanceAssessment,
    Finding,
    ReviewedChecks,
    Status,
    read_reviewed_checks,
    relevant_tasks,
)
from .change_set_report import empty_result_view, result_view
from .ci_admission import CIProof
from .handoff import looks_sensitive
from .local_file import (
    EvidenceReader,
    is_windows_reserved,
    read_local_bytes,
    validate_local_path,
)
from .project_plan_save import (
    PublicationUnconfirmed,
    publish_plan_bytes,
    require_new_plan_path,
)
from .project_plan_view import BoundPlanBytes, FileStamp, PlanViewError, read_bound_plan
from .quality import MAX_POLICY_BYTES, MAX_SOURCE_BYTES
from .quality_manifest import CHANGE_SET_MODE, ChangeSetFiles
from .source_paths import permitted_manifest_path
from .task_plan import MAX_BYTES, decode_snapshot, inspect_plan
from .workspace_store import DirectoryBinding, bind_local_directory


@dataclass(frozen=True)
class AcceptanceRequest:
    path: str
    task: str
    revision: str
    manifest: str
    manifest_pin: str
    plan_pin: str
    repository: str
    ci: CIProof | None
    output: str


@dataclass(frozen=True)
class AcceptanceIO:
    """Optional registered-workspace boundary, shared throughout one invocation."""

    source_stamp: FileStamp
    reader: EvidenceReader
    root_check: Callable[[], None]
    confirm_evidence: Callable[[], None]


@dataclass(frozen=True)
class AcceptanceExecution:
    report: dict[str, object]
    code: int
    published: BoundPlanBytes | None = None


@dataclass(frozen=True)
class _Paths:
    directory: DirectoryBinding
    source: str
    output: str


@dataclass(frozen=True)
class _Pending:
    paths: _Paths
    data: bytes
    token: str


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _plan_path(value: str) -> Path:
    validate_local_path(value)
    path = Path(value)
    if ".." in path.parts or (path.drive and not path.is_absolute()):
        raise ValueError("Invalid selected plan name.")
    absolute = path.absolute()
    if (len(str(absolute).encode("utf-8")) > 4096 or absolute.suffix.lower() != ".json"
            or any(part.startswith(".") or not permitted_manifest_path(part) or is_windows_reserved(part)
                   for part in absolute.parts[1:])):
        raise ValueError("Invalid selected plan name.")
    return absolute


def _paths(request: AcceptanceRequest, *, absent: bool) -> _Paths:
    source, output = _plan_path(request.path), _plan_path(request.output)
    if source.parent != output.parent or source.name.casefold() == output.name.casefold():
        raise ValueError("Choose a distinct new plan in the source directory.")
    directory = bind_local_directory(str(source.parent))
    if absent:
        require_new_plan_path(directory, str(output))
    return _Paths(directory, str(source), str(output))


def _prospective(document: dict, request: AcceptanceRequest) -> bytes:
    updated = deepcopy(document)
    selected = next(task for task in updated["tasks"] if task["id"] == request.task)
    if selected["review"]["decision"] != "reviewed":
        raise ValueError("Only a reviewed result can be manually accepted.")
    selected["review"]["decision"] = "accepted"
    row = next(item for item in inspect_plan(updated)["tasks"] if item["id"] == request.task)
    if row["stage"] != "accepted" or row["input_revision"] != request.revision:
        raise ValueError("Prospective plan is not confirmed.")
    data = (json.dumps(updated, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")
    if len(data) > MAX_BYTES:
        raise ValueError("Prospective plan exceeds the existing limit.")
    return data


def _token(request: AcceptanceRequest, paths: _Paths, source: BoundPlanBytes,
           report: dict, data: bytes, policy_path: str) -> str:
    # A comparison key for a particular fresh observation, not an authority or signature.
    selected_paths = [str(Path(request.manifest).absolute()), str(Path(policy_path).absolute()),
                      str(Path(request.repository).absolute())]
    ci = None if request.ci is None else asdict(request.ci)
    if ci is not None:
        ci["path"] = str(Path(ci["path"]).absolute())
        ci["repository_path"] = str(Path(ci["repository_path"]).absolute())
    values = ["manual-change-acceptance-v1", asdict(paths), asdict(source.stamp), source.digest,
              selected_paths, request.manifest_pin, request.plan_pin, ci, request.task, request.revision,
              report["artifact_sha256"], report["base_commit"], report["result_commit"], report["base_tree"],
              report["tree"], report["policy_sha256"], _sha(data)]
    return _sha(json.dumps(values, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii"))


class ManualFinding(TypedDict):
    task: str | None
    status: Status
    reason: str


def _visible_finding(finding: Finding) -> ManualFinding:
    return {"task": None if looks_sensitive(finding["task"]) else finding["task"],
            "status": finding["status"], "reason": finding["reason"]}


def _manual(report: dict[str, object], request: AcceptanceRequest, status: str, reason: str,
            pending: _Pending | None = None, *, findings: tuple[Finding, ...] = ()) -> None:
    report["manual_acceptance"] = {
        "status": status, "reason": reason, "source_pin": request.plan_pin,
        "artifact_sha256": report.get("artifact_sha256"), "confirmation_sha256": pending.token if pending else None,
        "prospective_sha256": _sha(pending.data) if pending else None, "output_sha256": None,
        "findings": [_visible_finding(item) for item in findings],
    }


def _confirm_pins(request: AcceptanceRequest, checks: ReviewedChecks) -> None:
    """Recheck only the evidence paths used by the eligible task and its ancestors."""
    read = checks.reader if checks.reader is not None else read_local_bytes
    read(request.manifest, MAX_BYTES, expected_sha256=request.manifest_pin)
    if request.ci is not None:
        read(request.ci.path, MAX_BYTES, expected_sha256=request.ci.pin)
    for name in relevant_tasks(request.task, checks.tasks):
        files = checks.checks.get(name)
        task = checks.tasks[name]
        if isinstance(files, ChangeSetFiles):
            read(files.policy, MAX_POLICY_BYTES, expected_sha256=task["inputs"]["quality_policy"])
        elif files is not None:
            read(files["policy"], MAX_POLICY_BYTES, expected_sha256=task["inputs"]["quality_policy"])
            read(files["original"], MAX_SOURCE_BYTES, expected_sha256=task["inputs"]["quality_original"])
            read(files["candidate"], MAX_SOURCE_BYTES, expected_sha256=task["result"]["artifact_sha256"])


def _source(request: AcceptanceRequest, paths: _Paths, io: AcceptanceIO | None) -> BoundPlanBytes:
    if io is not None:
        io.root_check()
    source = read_bound_plan(paths.directory, paths.source)
    if source.digest != request.plan_pin or (io is not None and source.stamp != io.source_stamp):
        raise ValueError("Source plan observation mismatch.")
    if io is not None:
        io.root_check()
    return source


def _prepared_source_is_current(request: AcceptanceRequest, paths: _Paths, source: BoundPlanBytes,
                                checks: ReviewedChecks, io: AcceptanceIO | None) -> None:
    _confirm_pins(request, checks)
    if io is not None:
        io.confirm_evidence()
    if _source(request, paths, io) != source:
        raise ValueError("Source plan changed during observation.")


def _prepare(request: AcceptanceRequest, *, absent: bool,
             io: AcceptanceIO | None = None) -> tuple[dict[str, object], AcceptanceAssessment, _Pending | None]:
    report = empty_result_view()
    assessment = AcceptanceAssessment("incomplete")
    try:
        if io is not None:
            io.root_check()
        paths = _paths(request, absent=absent)
        source = _source(request, paths, io)
        document = decode_snapshot(source.data)
        plan = inspect_plan(document)
        checks = read_reviewed_checks(document, plan, request.manifest, request.manifest_pin, request.ci,
                                      change_repository=request.repository,
                                      reader=io.reader if io is not None else None,
                                      root_check=io.root_check if io is not None else None)
        if (looks_sensitive(request.task) or request.task not in checks.tasks
                or checks.rows[request.task]["input_revision"] != request.revision
                or checks.tasks[request.task]["inputs"].get("quality_mode") != CHANGE_SET_MODE):
            raise ValueError("Selected task is unconfirmed.")
        report, _ = result_view(checks, request.task, request.revision, request.plan_pin)
        assessment = checks.acceptance_candidate(request.task)
        if assessment.status != "eligible":
            return report, assessment, None
        files = checks.checks[request.task]
        if not isinstance(files, ChangeSetFiles):
            return report, AcceptanceAssessment("incomplete", assessment.findings), None
        data = _prospective(document, request)
        _prepared_source_is_current(request, paths, source, checks, io)
        token = _token(request, paths, source, report, data, files.policy)
        return report, assessment, _Pending(paths, data, token)
    except (OSError, ValueError):
        return report, AcceptanceAssessment("incomplete", assessment.findings), None


def preview_acceptance(request: AcceptanceRequest, *, io: AcceptanceIO | None = None) -> tuple[dict[str, object], int]:
    report, assessment, pending = _prepare(request, absent=True, io=io)
    _manual(report, request, assessment.status, "fresh_candidate_observation", pending, findings=assessment.findings)
    return report, 0 if assessment.status == "eligible" else 3 if assessment.status == "blocked" else 4


def execute_acceptance(request: AcceptanceRequest, confirmation: str, *,
                       io: AcceptanceIO | None = None) -> AcceptanceExecution:
    """Return the writer-confirmed physical observation to the workspace as well."""
    report, assessment, pending = _prepare(request, absent=True, io=io)
    if pending is None:
        _manual(report, request, assessment.status, "fresh_candidate_unconfirmed", findings=assessment.findings)
        return AcceptanceExecution(report, 3 if assessment.status == "blocked" else 4)
    if pending.token != confirmation:
        _manual(report, request, "incomplete", "confirmation_mismatch")
        return AcceptanceExecution(report, 4)

    def current() -> None:
        _, _, observed = _prepare(request, absent=False, io=io)
        if observed != pending:
            raise PlanViewError("Fresh acceptance evidence changed.")

    def reopen() -> BoundPlanBytes:
        current()
        published = read_bound_plan(pending.paths.directory, pending.paths.output)
        if io is not None:
            io.root_check()
            io.confirm_evidence()
        return published

    try:
        published = publish_plan_bytes(pending.paths.directory, pending.paths.output, pending.data,
                                       current=current, reopen=reopen)
    except PublicationUnconfirmed:
        _manual(report, request, "publication_unconfirmed", "check_selected_destination")
        return AcceptanceExecution(report, 4)
    except PlanViewError:
        _manual(report, request, "incomplete", "publication_not_permitted")
        return AcceptanceExecution(report, 4)
    _manual(report, request, "published", "new_plan_snapshot")
    manual = report["manual_acceptance"]
    assert isinstance(manual, dict)
    manual["output_sha256"] = published.digest
    return AcceptanceExecution(report, 0, published)


def accept_result(request: AcceptanceRequest, confirmation: str) -> tuple[dict[str, object], int]:
    outcome = execute_acceptance(request, confirmation)
    return outcome.report, outcome.code
