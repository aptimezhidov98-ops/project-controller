"""Declare one strictly prepared or explicitly excepted task; never claim or dispatch."""

import hashlib
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from functools import partial

from .admission import ReviewedChecks, read_reviewed_checks
from .ci_admission import CIProof
from .handoff import looks_sensitive
from .manual_draft import DRAFT_MAX_BYTES, compact_json, project_manual_payload
from .plan_transition_evidence import PinnedEvidenceReader, absolute_local_path
from .project_plan_save import (
    PlanCopyPaths,
    PublicationUnconfirmed,
    bind_plan_copy,
    publish_plan_bytes,
)
from .project_plan_view import (
    BoundPlanBytes,
    FileStamp,
    PlanViewError,
    read_bound_plan,
    require_project_available,
    selected_project_path,
)
from .quality_manifest import ChangeSetFiles, is_change_set_mode
from .source_paths import permitted_manifest_path
from .strict_draft import strict_manual_draft
from .task_plan import (
    MAX_BYTES,
    decode_snapshot,
    inspect_plan,
    is_input_revision,
    is_task_id,
)
from .workspace_store import DirectoryBinding, Project, bind_local_directory

EXCEPTION_KIND = "operator_original_applicability_exception"
EXCEPTION_REASON_MAX_BYTES = 240


def valid_exception_reason(reason: str) -> bool:
    return bool(reason.strip()) and reason.isprintable() and len(reason.encode("utf-8")) <= EXCEPTION_REASON_MAX_BYTES


@dataclass(frozen=True)
class OriginalException:
    issue_sha256: str
    reason: str


@dataclass(frozen=True)
class AssignmentRequest:
    path: str
    task: str
    revision: str
    manifest: str
    manifest_pin: str
    plan_pin: str
    repository: str
    ci: CIProof | None
    assignment_id: str
    output: str
    exception: OriginalException | None = None


@dataclass(frozen=True)
class AssignmentIO:
    """Optional exact registered workspace and observed source stamp."""

    project: Project
    source_stamp: FileStamp


@dataclass(frozen=True)
class AssignmentExecution:
    report: dict[str, object]
    code: int
    published: BoundPlanBytes | None = None


@dataclass(frozen=True)
class _Prospective:
    data: bytes
    old_definition: str
    new_definition: str
    new_revision: str
    draft: dict[str, object]


@dataclass(frozen=True)
class _Pending:
    paths: PlanCopyPaths
    prospective: _Prospective
    token: str


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_id(value: str) -> str | None:
    return value if is_task_id(value) and not looks_sensitive(value) else None


def _report(request: AssignmentRequest) -> dict[str, object]:
    return {"schema_version": 1, "kind": "manual_assignment_declaration", "task": _safe_id(request.task),
            "authorization": "not_evaluated", "dispatch": "not_observed", "acceptance": "not_evaluated",
            "preparation": None, "handoff": None}


def _assignment_used(document: dict, assignment: str) -> bool:
    # Within this snapshot only: also refuse IDs referenced by stale result/review rows.
    return any(assignment == record.get("assignment_id") for task in document["tasks"]
               for record in (task, task.get("result", {}), task.get("review", {})))


def _selected(document: dict, plan: dict, request: AssignmentRequest) -> bool:
    task = next((item for item in document["tasks"] if item["id"] == request.task), None)
    row = next((item for item in plan["tasks"] if item["id"] == request.task), None)
    return (task is not None and row is not None and row["stage"] == "ready"
            and row["input_revision"] == request.revision and is_input_revision(row["definition_revision"])
            and not {"assignment_id", "result", "review"} & task.keys()
            and is_change_set_mode(task["inputs"].get("quality_mode"))
            and not _assignment_used(document, request.assignment_id))


def _prospective(document: dict, checks: ReviewedChecks, request: AssignmentRequest, deferred: dict) -> _Prospective:
    updated = deepcopy(document)
    selected = next(task for task in updated["tasks"] if task["id"] == request.task)
    selected["assignment_id"] = request.assignment_id
    before = checks.rows[request.task]
    after = next(row for row in inspect_plan(updated)["tasks"] if row["id"] == request.task)
    old_definition = before["definition_revision"]
    definition, revision = after["definition_revision"], after["input_revision"]
    if (after["stage"] != "assigned" or after["result_status"] != "none"
            or not isinstance(old_definition, str) or not isinstance(definition, str) or not isinstance(revision, str)
            or definition == old_definition or revision == request.revision):
        raise ValueError("Prospective assignment is unconfirmed.")
    # Rebuild from the actual new snapshot, not by relabelling a prepared old draft.
    # The canonical deferred rule was checked over the unchanged base, policy and scope.
    payload, _ = project_manual_payload(updated, selected, revision)
    if payload is None:
        raise ValueError("Prospective handoff is unconfirmed.")
    draft: dict[str, object] = {**payload, "assignment_id": request.assignment_id, "quality_after_result": deferred}
    if len(compact_json(draft).encode("utf-8")) > DRAFT_MAX_BYTES:
        raise ValueError("Prospective handoff exceeds the existing limit.")
    data = (compact_json(updated) + "\n").encode("ascii")
    if len(data) > MAX_BYTES:
        raise ValueError("Prospective plan exceeds the existing limit.")
    return _Prospective(data, old_definition, definition, revision, draft)


def _token(request: AssignmentRequest, paths: PlanCopyPaths, source: BoundPlanBytes,
           reader: PinnedEvidenceReader, repository: DirectoryBinding, prospective: _Prospective) -> str:
    ci = asdict(request.ci) if request.ci is not None else None
    values = ["manual-assignment-declaration-v1", asdict(paths), asdict(source.stamp), source.digest,
              request.plan_pin, request.manifest_pin, request.task, request.assignment_id, request.revision,
              prospective.old_definition, prospective.new_definition, prospective.new_revision,
              [asdict(item) for item in reader.snapshot()], asdict(repository), ci,
              _sha(prospective.data), _sha(compact_json(prospective.draft).encode("ascii"))]
    return _sha(compact_json(values).encode("ascii"))


def _prework_manifest(checks: ReviewedChecks, task: str) -> bool:
    files = checks.checks.get(task)
    return isinstance(files, ChangeSetFiles) and files.result_commit is None


def _preparation_summary(strict: dict, revision: str) -> dict[str, object]:
    admission = strict["admission"]
    return {"scope": "source_ready_plan", "input_revision": revision,
            "status": strict["status"], "reason": strict["reason"],
            "admission": {**admission, "findings": [{**finding, "task": _safe_id(finding["task"])}
                                                   for finding in admission["findings"]]}}


def _original_only(strict: dict, task: str) -> bool:
    admission = strict["admission"]
    return (strict["status"] == "not_prepared" and strict["reason"] == "mandatory_quality_recheck"
            and admission["status"] == "recheck" and bool(admission.get("original_issues"))
            and admission["findings"] == [{"task": task, "status": "recheck",
                                           "reason": "original_applicability_unconfirmed"}])


def _deferred_rule(strict: dict, checks: ReviewedChecks, request: AssignmentRequest) -> dict | None:
    if checks.ci_document_issue is not None:
        return None
    if strict["status"] == "prepared" and request.exception is None:
        return strict["draft"].get("quality_after_result")
    if _original_only(strict, request.task):
        # The cached member proved the exact scope/base/policy during this observation.
        # Do not change the ordinary assessment or run a second Git analysis.
        rule = checks.member(request.task, prework=True).original_rule
        return dict(rule) if rule is not None else None
    return None


def _finish_pending(report: dict[str, object], request: AssignmentRequest, strict: dict,
                    pending: _Pending) -> tuple[dict[str, object], str, _Pending | None]:
    if strict["status"] == "prepared":
        return report, "fresh_assignment_observation", pending
    issues = strict["admission"]["original_issues"]
    issue_pin = _sha(compact_json([EXCEPTION_KIND, pending.token, issues]).encode("ascii"))
    acknowledgement = request.exception
    metadata = {"kind": EXCEPTION_KIND, "source_input_revision": request.revision,
                "issue_sha256": issue_pin, "original_issues": issues,
                "reason_sha256": _sha(acknowledgement.reason.encode("utf-8")) if acknowledgement else "0"*64}
    draft = {**pending.prospective.draft, "preparation_exception": metadata}
    if len(compact_json(draft).encode("utf-8")) > DRAFT_MAX_BYTES:
        return report, "strict_preparation_unconfirmed", None
    if acknowledgement is None or acknowledgement.issue_sha256 != issue_pin:
        report["original_exception_offer"] = {"kind": EXCEPTION_KIND, "issue_sha256": issue_pin}
        return report, "strict_preparation_unconfirmed", None
    report["preparation_exception"] = metadata
    # The ordinary exact-context token also pins the base payload; bind the complete
    # exceptional draft separately without changing any ordinary confirmation.
    token = _sha(compact_json([EXCEPTION_KIND, pending.token, _sha(compact_json(draft).encode("ascii"))]).encode("ascii"))
    return report, EXCEPTION_KIND, replace(pending, prospective=replace(pending.prospective, draft=draft), token=token)


def _valid_request(request: AssignmentRequest) -> bool:
    exception = request.exception
    return (_safe_id(request.task) is not None and _safe_id(request.assignment_id) is not None
            and is_input_revision(request.revision) and (exception is None or (
                is_input_revision(exception.issue_sha256) and valid_exception_reason(exception.reason))))


def _repository(request: AssignmentRequest) -> DirectoryBinding:
    repository = bind_local_directory(str(absolute_local_path(request.repository)))
    if request.ci is not None and bind_local_directory(str(absolute_local_path(request.ci.repository_path))) != repository:
        raise ValueError("CI and the selected local change repository must refer to the same directory.")
    return repository


def _workspace_paths(request: AssignmentRequest, io: AssignmentIO | None) -> None:
    if io is not None:
        require_project_available(io.project)
        if request.repository != io.project.path:
            raise ValueError("Unconfirmed workspace repository.")
        for path in (request.path, request.output):
            relative = selected_project_path(io.project, path)
            if not permitted_manifest_path(relative.as_posix()):
                raise ValueError("Unconfirmed workspace plan path.")


def _source(request: AssignmentRequest, paths: PlanCopyPaths, io: AssignmentIO | None) -> BoundPlanBytes:
    source = read_bound_plan(io.project if io is not None else paths.directory, paths.source)
    if source.digest != request.plan_pin or (io is not None and source.stamp != io.source_stamp):
        raise ValueError("Source plan observation mismatch.")
    return source


def _prepare(request: AssignmentRequest, *, absent: bool,
             io: AssignmentIO | None = None) -> tuple[dict[str, object], str, _Pending | None]:
    report = _report(request)
    try:
        if not _valid_request(request):
            raise ValueError("Invalid assignment declaration.")
        _workspace_paths(request, io)
        paths = bind_plan_copy(request.path, request.output, absent=absent)
        source = _source(request, paths, io)
        document = decode_snapshot(source.data)
        plan = inspect_plan(document)
        if not _selected(document, plan, request):
            return report, "ready_task_unconfirmed", None
        repository = _repository(request)
        if io is not None and (repository.path, repository.device, repository.inode) != (
                io.project.path, io.project.device, io.project.inode):
            raise ValueError("Workspace repository changed.")
        reader = PinnedEvidenceReader(io.project if io is not None else None)
        checks = read_reviewed_checks(document, plan, request.manifest, request.manifest_pin, request.ci,
                                      change_repository=repository.path, reader=reader,
                                      root_check=partial(require_project_available, io.project if io is not None else repository))
        if not _prework_manifest(checks, request.task):
            return report, "prework_manifest_unconfirmed", None
        strict = strict_manual_draft(document, plan, request.task, request.revision,
                                     lambda: checks.evaluate(request.task, before_dispatch=True), before_dispatch=True)
        report["preparation"] = _preparation_summary(strict, request.revision)
        deferred = _deferred_rule(strict, checks, request)
        if deferred is None:
            return report, "strict_preparation_unconfirmed", None
        if not isinstance(deferred, dict) or deferred.get("kind") != checks.tasks[request.task]["inputs"].get("quality_mode"):
            return report, "prework_manifest_unconfirmed", None
        prospective = _prospective(document, checks, request, deferred)
        reader.confirm()
        require_project_available(repository)
        if _source(request, paths, io) != source:
            raise ValueError("Source plan changed.")
        token = _token(request, paths, source, reader, repository, prospective)
        return _finish_pending(report, request, strict, _Pending(paths, prospective, token))
    except (OSError, ValueError):
        return _report(request), "pinned_inputs_unconfirmed", None


def _blocked(report: dict[str, object]) -> bool:
    preparation = report.get("preparation")
    return isinstance(preparation, dict) and preparation["admission"]["status"] == "stop"


def _manual(report: dict[str, object], request: AssignmentRequest, status: str, reason: str,
            pending: _Pending | None = None, *, published: BoundPlanBytes | None = None) -> None:
    prospective = pending.prospective if pending is not None else None
    report["manual_assignment"] = {
        "status": status, "reason": reason, "source_pin": request.plan_pin,
        "assignment_id": _safe_id(request.assignment_id), "old_input_revision": request.revision,
        "old_definition_revision": prospective.old_definition if prospective else None,
        "new_input_revision": prospective.new_revision if prospective else None,
        "new_definition_revision": prospective.new_definition if prospective else None,
        "confirmation_sha256": pending.token if pending and status == "declarable" else None,
        "prospective_sha256": _sha(prospective.data) if prospective else None,
        "output_sha256": published.digest if published is not None else None,
    }


def preview_assignment(request: AssignmentRequest, *, io: AssignmentIO | None = None) -> tuple[dict[str, object], int]:
    report, reason, pending = _prepare(request, absent=True, io=io)
    blocked = _blocked(report)
    _manual(report, request, "declarable" if pending else "blocked" if blocked else "incomplete", reason, pending)
    return report, 0 if pending else 3 if blocked else 4


def execute_assignment(request: AssignmentRequest, confirmation: str, *,
                       io: AssignmentIO | None = None) -> AssignmentExecution:
    report, reason, pending = _prepare(request, absent=True, io=io)
    if pending is None:
        blocked = _blocked(report)
        _manual(report, request, "blocked" if blocked else "incomplete", reason)
        return AssignmentExecution(report, 3 if blocked else 4)
    if pending.token != confirmation:
        _manual(report, request, "incomplete", "confirmation_mismatch")
        return AssignmentExecution(report, 4)

    def current() -> None:
        _, _, observed = _prepare(request, absent=False, io=io)
        if observed != pending:
            raise PlanViewError("Fresh assignment evidence changed.")

    def reopen() -> BoundPlanBytes:
        current()
        return read_bound_plan(io.project if io is not None else pending.paths.directory, pending.paths.output)

    try:
        published = publish_plan_bytes(pending.paths.directory, pending.paths.output, pending.prospective.data,
                                       current=current, reopen=reopen)
    except PublicationUnconfirmed:
        _manual(report, request, "publication_unconfirmed", "check_selected_destination")
        return AssignmentExecution(report, 4)
    except PlanViewError:
        _manual(report, request, "incomplete", "publication_not_permitted")
        return AssignmentExecution(report, 4)
    _manual(report, request, "published", EXCEPTION_KIND if request.exception else "new_plan_snapshot", pending, published=published)
    report["handoff"] = _handoff(request, pending)
    return AssignmentExecution(report, 0, published)


def _handoff(request: AssignmentRequest, pending: _Pending) -> dict[str, object]:
    return {"kind": "manual_declared_assignment_v1", "status": "manual_review_only",
            "authorization": "not_evaluated", "dispatch": "not_observed",
            "source_input_revision": request.revision, "draft": pending.prospective.draft}


def reconfirm_assignment_handoff(request: AssignmentRequest, confirmation: str, published: BoundPlanBytes,
                                 *, io: AssignmentIO) -> dict[str, object]:
    """Re-observe the exact recorded transition for manual copy, without writing or assigning."""
    _workspace_paths(request, io)
    before = read_bound_plan(io.project, request.output)
    if before != published:
        raise PlanViewError("Записанная копия изменилась.")
    _, _, pending = _prepare(request, absent=False, io=io)
    if pending is None or pending.token != confirmation or pending.prospective.data != before.data:
        raise PlanViewError("Исходный переход или подтверждения изменились.")
    if read_bound_plan(io.project, request.output) != before:
        raise PlanViewError("Записанная копия изменилась.")
    return _handoff(request, pending)
