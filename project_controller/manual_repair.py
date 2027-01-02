"""Manual declaration of a new repair revision, retaining the stale prior result."""

import hashlib
from dataclasses import asdict, dataclass
from functools import partial

from .admission import ReviewedChecks, read_reviewed_checks
from .change_set_report import result_view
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
from .repair_state import (
    RepairContext,
    declare_repair,
    reconstruct_repair,
    select_repair_source,
)
from .source_paths import permitted_manifest_path
from .task_plan import (
    MAX_BYTES,
    PlanRow,
    decode_snapshot,
    inspect_plan,
    is_input_revision,
    is_task_id,
    repair_budget,
)
from .workspace_store import DirectoryBinding, Project, bind_local_directory


@dataclass(frozen=True)
class RepairTarget:
    path: str
    task: str
    revision: str
    manifest: str
    manifest_pin: str
    plan_pin: str
    repository: str
    ci: CIProof | None


@dataclass(frozen=True)
class RepairRequest:
    target: RepairTarget
    output: str


@dataclass(frozen=True)
class RepairIO:
    project: Project
    source_stamp: FileStamp


@dataclass(frozen=True)
class RepairExecution:
    report: dict[str, object]
    code: int
    published: BoundPlanBytes | None = None


@dataclass(frozen=True)
class _Source:
    directory: DirectoryBinding
    path: str
    observation: BoundPlanBytes


@dataclass(frozen=True)
class _Prepared:
    source: _Source
    repository: DirectoryBinding
    reader: PinnedEvidenceReader
    data: bytes
    handoff: dict[str, object]


@dataclass(frozen=True)
class _Pending:
    paths: PlanCopyPaths
    data: bytes
    handoff: dict[str, object]
    token: str


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _report(target: RepairTarget) -> dict[str, object]:
    return {"schema_version": 1, "kind": "manual_repair_declaration",
            "task": target.task if is_task_id(target.task) and not looks_sensitive(target.task) else None,
            "authorization": "not_evaluated", "dispatch": "not_observed", "acceptance": "not_evaluated",
            "previous_result": None, "preparation": None, "handoff": None}


def _workspace_path(io: RepairIO, path: str) -> None:
    relative = selected_project_path(io.project, path)
    if not permitted_manifest_path(relative.as_posix()):
        raise ValueError("Unconfirmed workspace repair path.")


def _source(target: RepairTarget, io: RepairIO | None) -> _Source:
    if io is not None:
        require_project_available(io.project)
        _workspace_path(io, target.path)
        if target.repository != io.project.path:
            raise ValueError("Unconfirmed workspace repository.")
    path = absolute_local_path(target.path)
    if not permitted_manifest_path(path.name):
        raise ValueError("Unconfirmed source plan path.")
    directory = bind_local_directory(str(path.parent))
    observation = read_bound_plan(io.project if io is not None else directory, str(path))
    require_project_available(directory)
    if observation.digest != target.plan_pin or (io is not None and observation.stamp != io.source_stamp):
        raise ValueError("Source plan observation mismatch.")
    return _Source(directory, str(path), observation)


def _repository(target: RepairTarget, io: RepairIO | None) -> DirectoryBinding:
    repository = bind_local_directory(str(absolute_local_path(target.repository)))
    if io is not None and (repository.path, repository.device, repository.inode) != (
            io.project.path, io.project.device, io.project.inode):
        raise ValueError("Workspace repository changed.")
    if target.ci is not None and bind_local_directory(str(absolute_local_path(target.ci.repository_path))) != repository:
        raise ValueError("Unconfirmed CI repository.")
    return repository


def _negative(checks: ReviewedChecks, task_id: str, previous: dict) -> dict | None:
    task = checks.tasks[task_id]
    result = task["result"]
    member = checks.member(task_id, prework=False)
    observed = member.observation
    if observed is None or observed.identity is None:
        return None
    identity = observed.identity
    if result["artifact_sha256"] != identity.digest or result["tree"] != identity.tree:
        return None
    reasons = []
    if any(item["verdict"] == "rejected" for item in observed.files):
        reasons.append("mandatory_quality_rejected")
    if member.ci is not None and member.ci[0] == "stop" and member.ci[1] == "mandatory_ci_failed":
        reasons.append("mandatory_ci_failed")
    if observed.review == "changes_requested":
        reasons.append("review_changes_requested")
    if not reasons:
        return None
    repair = previous.get("repair_draft")
    lines = repair["files"] if isinstance(repair, dict) else []
    negative = {"assignment_id": result["assignment_id"], "input_revision": result["input_revision"],
                "artifact_sha256": identity.digest, "tree": identity.tree, "base_commit": identity.base,
                "result_commit": identity.result, "policy_sha256": observed.policy_sha, "reasons": reasons, "files": lines,
                "requires_new_tree": True, "review_comments": "not_available_in_plan_v1"}
    criteria = previous.get("criteria_review")
    if isinstance(criteria, dict) and criteria.get("status") == "declared":
        negative["criteria_remaining"] = {
            "evidence": "reviewer_declared_not_verified",
            "not_met": [mark["index"] for mark in criteria["checks"] if mark["status"] == "not_met"],
            "unknown": [mark["index"] for mark in criteria["checks"] if mark["status"] == "unknown"],
        }
    return negative


def _project_handoff(context: RepairContext, target: RepairTarget, deferred: dict, negative: dict) -> dict[str, object]:
    task = next(item for item in context.current["tasks"] if item["id"] == target.task)
    payload, _ = project_manual_payload(context.current, task, context.current_row["input_revision"])
    if payload is None:
        raise ValueError("Repair handoff is unconfirmed.")
    draft = {**payload, "assignment_id": context.assignment_id, "quality_after_result": deferred, "repair_context": negative}
    if len(compact_json(draft).encode("utf-8")) > DRAFT_MAX_BYTES:
        raise ValueError("Repair handoff exceeds the existing limit.")
    return {"kind": "manual_repair_assignment_v1", "status": "manual_review_only",
            "authorization": "not_evaluated", "dispatch": "not_observed",
            "source_input_revision": context.previous_row["input_revision"], "draft": draft}


@dataclass(frozen=True)
class _SelectedPlan:
    previous: dict
    previous_row: PlanRow
    budget: dict[str, object] | None
    context: RepairContext | None


def _select_plan(document: dict, target: RepairTarget, resume: bool) -> _SelectedPlan:
    if resume:
        context = reconstruct_repair(document, target.task, target.revision)
        current = next(task for task in document["tasks"] if task["id"] == target.task)
        return _SelectedPlan(context.previous, context.previous_row, repair_budget(current), context)
    old, row = select_repair_source(document, target.task, target.revision)
    budget = repair_budget(old)
    if budget is not None:
        # Do not construct a prospective new assignment until canonical negative
        # evidence and prerequisites are confirmed, including an exhausted cap.
        return _SelectedPlan(document, row, budget, None)
    context = declare_repair(document, target.task, target.revision)
    return _SelectedPlan(context.previous, context.previous_row, None, context)


def _previous_view(checks: ReviewedChecks, target: RepairTarget, revision: str, resume: bool) -> dict:
    previous, _ = result_view(checks, target.task, revision, target.plan_pin)
    if resume:
        # The old context is reconstructed, not a byte-identical old plan file.
        repair = previous.get("repair_draft")
        if isinstance(repair, dict):
            previous["repair_draft"] = {key: value for key, value in repair.items() if key != "reviewed_plan_sha256"}
    return previous


def _confirm_observation(target: RepairTarget, io: RepairIO | None, source: _Source,
                         repository: DirectoryBinding, reader: PinnedEvidenceReader) -> None:
    reader.confirm()
    require_project_available(repository)
    if _source(target, io) != source:
        raise ValueError("Selected repair source changed.")


def _checkpoint(source: _Source, target: RepairTarget, row: PlanRow, negative: dict) -> dict:
    return {"source_plan_sha256": source.observation.digest, "task": target.task, "definition_revision": row["definition_revision"],
            **{key: negative[key] for key in ("assignment_id", "input_revision", "artifact_sha256", "tree", "base_commit",
                                             "result_commit", "policy_sha256", "reasons")}}


def _observe(target: RepairTarget, *, resume: bool, io: RepairIO | None) -> tuple[dict[str, object], str, _Prepared | None]:
    report = _report(target)
    try:
        if not is_task_id(target.task) or looks_sensitive(target.task) or not is_input_revision(target.revision):
            raise ValueError("Invalid selected repair task.")
        source = _source(target, io)
        document = decode_snapshot(source.observation.data)
        selected = _select_plan(document, target, resume)
        if selected.budget is not None:
            report["repair_budget"] = selected.budget
        repository = _repository(target, io)
        reader = PinnedEvidenceReader(io.project if io is not None else None)
        checks = read_reviewed_checks(selected.previous, inspect_plan(selected.previous), target.manifest, target.manifest_pin,
                                      target.ci, change_repository=repository.path, reader=reader,
                                      root_check=partial(require_project_available, io.project if io is not None else repository))
        old_revision = selected.previous_row["input_revision"]
        if old_revision is None:
            raise ValueError("Prior repair revision is unconfirmed.")
        previous = _previous_view(checks, target, old_revision, resume)
        negative = _negative(checks, target.task, previous)
        report["previous_result"] = previous
        report["previous_context"] = "reconstructed" if resume else "selected_source"
        if negative is None:
            previous.pop("repair_progress", None)
            return report, "confirmed_old_failure_required", None
        # The selected old result is deliberately NOT the prework gate. The
        # canonical evaluator still checks selected base/policy/scope and every
        # accepted predecessor's current result/quality/CI.
        admission, deferred = checks.evaluate(target.task, before_dispatch=True)
        report["preparation"] = {**admission, "findings": [{**finding, "task":
            None if looks_sensitive(finding["task"]) else finding["task"]} for finding in admission["findings"]]}
        if (admission["status"] != "no_local_veto" or checks.ci_document_issue is not None
                or deferred is None or deferred.get("kind") != checks.tasks[target.task]["inputs"].get("quality_mode")):
            previous.pop("repair_progress", None)
            return report, "repair_prerequisites_unconfirmed", None
        if not resume and selected.budget is not None and selected.budget["remaining"] == 0:
            _confirm_observation(target, io, source, repository, reader)
            report["repair_checkpoint"] = _checkpoint(source, target, selected.previous_row, negative)
            return report, "repair_limit_exhausted", None
        context = selected.context or declare_repair(document, target.task, target.revision)
        handoff = _project_handoff(context, target, dict(deferred), negative)
        data = (compact_json(context.current) + "\n").encode("ascii")
        if len(data) > MAX_BYTES:
            raise ValueError("Prospective repair plan exceeds the existing limit.")
        _confirm_observation(target, io, source, repository, reader)
        return report, "fresh_repair_observation", _Prepared(source, repository, reader, data, handoff)
    except (OSError, ValueError):
        old_view = report.get("previous_result")
        if isinstance(old_view, dict):
            old_view.pop("repair_progress", None)
        return report, "repair_context_unconfirmed", None


def _prepare(request: RepairRequest, *, absent: bool, io: RepairIO | None) -> tuple[dict[str, object], str, _Pending | None]:
    try:
        if io is not None:
            _workspace_path(io, request.output)
        paths = bind_plan_copy(request.target.path, request.output, absent=absent)
        report, reason, prepared = _observe(request.target, resume=False, io=io)
        if prepared is None:
            return report, reason, None
        source = prepared.source
        if paths.source != source.path or paths.directory != source.directory:
            raise ValueError("Unconfirmed repair copy source.")
        token_parts = ["manual-repair-v1", asdict(request), asdict(paths), asdict(source.observation.stamp),
                       source.observation.digest, asdict(prepared.repository),
                       [asdict(item) for item in prepared.reader.snapshot()], report, _sha(prepared.data), prepared.handoff]
        token = _sha(compact_json(token_parts).encode("ascii"))
        return report, reason, _Pending(paths, prepared.data, prepared.handoff, token)
    except (OSError, ValueError):
        return _report(request.target), "repair_destination_unconfirmed", None


def _manual(report: dict[str, object], target: RepairTarget, status: str, reason: str,
            pending: _Pending | None = None, *, published: BoundPlanBytes | None = None) -> None:
    if reason == "repair_limit_exhausted":
        status = "blocked"
    handoff = pending.handoff if pending is not None else {}
    draft = handoff.get("draft")
    report["manual_repair"] = {"status": status, "reason": reason, "source_pin": target.plan_pin,
                               "assignment_id": draft["assignment_id"] if isinstance(draft, dict) else None,
                               "new_input_revision": draft["input_revision"] if isinstance(draft, dict) else None,
                               "confirmation_sha256": pending.token if pending and status == "declarable" else None,
                               "prospective_sha256": _sha(pending.data) if pending else None,
                               "output_sha256": published.digest if published is not None else None}


def preview_repair(request: RepairRequest, *, io: RepairIO | None = None) -> tuple[dict[str, object], int]:
    report, reason, pending = _prepare(request, absent=True, io=io)
    _manual(report, request.target, "declarable" if pending else "incomplete", reason, pending)
    return report, 0 if pending else 4


def execute_repair(request: RepairRequest, confirmation: str, *, io: RepairIO | None = None) -> RepairExecution:
    report, reason, pending = _prepare(request, absent=True, io=io)
    if pending is None or pending.token != confirmation:
        _manual(report, request.target, "incomplete", reason if pending is None else "confirmation_mismatch")
        return RepairExecution(report, 4)

    def current() -> None:
        _, _, observed = _prepare(request, absent=False, io=io)
        if observed != pending:
            raise PlanViewError("Fresh repair evidence changed.")

    def reopen() -> BoundPlanBytes:
        current()
        return read_bound_plan(io.project if io is not None else pending.paths.directory, pending.paths.output)

    try:
        published = publish_plan_bytes(pending.paths.directory, pending.paths.output, pending.data,
                                       current=current, reopen=reopen)
    except PublicationUnconfirmed:
        _manual(report, request.target, "publication_unconfirmed", "check_selected_destination")
        return RepairExecution(report, 4)
    except PlanViewError:
        _manual(report, request.target, "incomplete", "publication_not_permitted")
        return RepairExecution(report, 4)
    _manual(report, request.target, "published", "new_plan_snapshot", pending, published=published)
    report["handoff"] = pending.handoff
    return RepairExecution(report, 0, published)


def observe_repair_handoff(target: RepairTarget, *, io: RepairIO | None = None) -> tuple[dict[str, object], int]:
    """Restart-safe, read-only reconstruction of an already declared transition."""
    report, reason, prepared = _observe(target, resume=True, io=io)
    _manual(report, target, "observed" if prepared else "incomplete", reason)
    if prepared is not None:
        report["handoff"] = prepared.handoff
    return report, 0 if prepared is not None else 4
