"""Declare one already prepared task in a new plan copy; never claim or dispatch."""

import hashlib
from copy import deepcopy
from dataclasses import asdict, dataclass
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
    PlanViewError,
    read_bound_plan,
    require_project_available,
)
from .quality_manifest import CHANGE_SET_MODE, ChangeSetFiles
from .strict_draft import strict_manual_draft
from .task_plan import (
    MAX_BYTES,
    decode_snapshot,
    inspect_plan,
    is_input_revision,
    is_task_id,
)
from .workspace_store import DirectoryBinding, bind_local_directory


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
            and task["inputs"].get("quality_mode") == CHANGE_SET_MODE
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


def _repository(request: AssignmentRequest) -> DirectoryBinding:
    repository = bind_local_directory(str(absolute_local_path(request.repository)))
    if request.ci is not None and bind_local_directory(str(absolute_local_path(request.ci.repository_path))) != repository:
        raise ValueError("CI and the selected local change repository must refer to the same directory.")
    return repository


def _prepare(request: AssignmentRequest, *, absent: bool) -> tuple[dict[str, object], str, _Pending | None]:
    report = _report(request)
    try:
        if _safe_id(request.task) is None or _safe_id(request.assignment_id) is None or not is_input_revision(request.revision):
            raise ValueError("Invalid assignment declaration.")
        paths = bind_plan_copy(request.path, request.output, absent=absent)
        source = read_bound_plan(paths.directory, paths.source)
        if source.digest != request.plan_pin:
            raise ValueError("Source plan pin mismatch.")
        document = decode_snapshot(source.data)
        plan = inspect_plan(document)
        if not _selected(document, plan, request):
            return report, "ready_task_unconfirmed", None
        repository = _repository(request)
        reader = PinnedEvidenceReader()
        checks = read_reviewed_checks(document, plan, request.manifest, request.manifest_pin, request.ci,
                                      change_repository=repository.path, reader=reader,
                                      root_check=partial(require_project_available, repository))
        if not _prework_manifest(checks, request.task):
            return report, "prework_manifest_unconfirmed", None
        strict = strict_manual_draft(document, plan, request.task, request.revision,
                                     lambda: checks.evaluate(request.task, before_dispatch=True), before_dispatch=True)
        report["preparation"] = _preparation_summary(strict, request.revision)
        if strict["status"] != "prepared" or checks.ci_document_issue is not None:
            return report, "strict_preparation_unconfirmed", None
        deferred = strict["draft"].get("quality_after_result")
        if not isinstance(deferred, dict) or deferred.get("kind") != CHANGE_SET_MODE:
            return report, "prework_manifest_unconfirmed", None
        prospective = _prospective(document, checks, request, deferred)
        reader.confirm()
        require_project_available(repository)
        if read_bound_plan(paths.directory, paths.source) != source:
            raise ValueError("Source plan changed.")
        token = _token(request, paths, source, reader, repository, prospective)
        return report, "fresh_assignment_observation", _Pending(paths, prospective, token)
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


def preview_assignment(request: AssignmentRequest) -> tuple[dict[str, object], int]:
    report, reason, pending = _prepare(request, absent=True)
    blocked = _blocked(report)
    _manual(report, request, "declarable" if pending else "blocked" if blocked else "incomplete", reason, pending)
    return report, 0 if pending else 3 if blocked else 4


def execute_assignment(request: AssignmentRequest, confirmation: str) -> AssignmentExecution:
    report, reason, pending = _prepare(request, absent=True)
    if pending is None:
        blocked = _blocked(report)
        _manual(report, request, "blocked" if blocked else "incomplete", reason)
        return AssignmentExecution(report, 3 if blocked else 4)
    if pending.token != confirmation:
        _manual(report, request, "incomplete", "confirmation_mismatch")
        return AssignmentExecution(report, 4)

    def current() -> None:
        _, _, observed = _prepare(request, absent=False)
        if observed != pending:
            raise PlanViewError("Fresh assignment evidence changed.")

    def reopen() -> BoundPlanBytes:
        current()
        return read_bound_plan(pending.paths.directory, pending.paths.output)

    try:
        published = publish_plan_bytes(pending.paths.directory, pending.paths.output, pending.prospective.data,
                                       current=current, reopen=reopen)
    except PublicationUnconfirmed:
        _manual(report, request, "publication_unconfirmed", "check_selected_destination")
        return AssignmentExecution(report, 4)
    except PlanViewError:
        _manual(report, request, "incomplete", "publication_not_permitted")
        return AssignmentExecution(report, 4)
    _manual(report, request, "published", "new_plan_snapshot", pending, published=published)
    report["handoff"] = {"kind": "manual_declared_assignment_v1", "status": "manual_review_only",
                         "authorization": "not_evaluated",
                         "dispatch": "not_observed", "source_input_revision": request.revision,
                         "draft": pending.prospective.draft}
    return AssignmentExecution(report, 0, published)
