"""Explicit receipt of one current multi-file result; never acceptance."""

import hashlib
import json
from copy import deepcopy
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path

from .admission import ReviewedChecks, read_reviewed_checks
from .change_set_report import empty_result_view, result_view
from .change_set_result import ChangeSetIdentity
from .github import GitHubError, validate_repository
from .handoff import looks_sensitive
from .local_file import validate_local_path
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
    read_bound_file,
    read_bound_plan,
    require_project_available,
    selected_project_path,
)
from .quality_manifest import CHANGE_SET_MODE, ChangeSetFiles
from .source_paths import permitted_manifest_path
from .task_plan import (
    MAX_BYTES,
    decode_snapshot,
    inspect_plan,
    is_input_revision,
    is_task_id,
)
from .workspace_store import DirectoryBinding, Project, bind_local_directory


@dataclass(frozen=True)
class ResultRequest:
    path: str
    task: str
    revision: str
    manifest: str
    manifest_pin: str
    plan_pin: str
    repository: str
    author: str
    output: str


@dataclass(frozen=True)
class ResultIO:
    """Optional exact registered workspace and observed source stamp."""

    project: Project
    source_stamp: FileStamp


@dataclass(frozen=True)
class ResultExecution:
    report: dict[str, object]
    code: int
    published: BoundPlanBytes | None = None


@dataclass(frozen=True)
class _Pending:
    paths: PlanCopyPaths
    data: bytes
    token: str


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _absolute(path: str) -> Path:
    validate_local_path(path)
    local = Path(path)
    if ".." in local.parts or (local.drive and not local.is_absolute()):
        raise ValueError("Invalid selected local path.")
    return local.absolute()


@dataclass(frozen=True)
class _PinnedFile:
    directory: DirectoryBinding
    path: str
    limit: int
    pin: str
    stamp: FileStamp


class _ReceiptReader:
    """Only the explicitly pinned manifest and selected rule are read."""

    def __init__(self, project: Project | None = None) -> None:
        self.project = project
        self.files: dict[str, _PinnedFile] = {}

    def __call__(self, path: str, limit: int, *, expected_sha256: str | None = None) -> bytes:
        if self.project is not None:
            relative = selected_project_path(self.project, path)
            if not permitted_manifest_path(relative.as_posix()):
                raise ValueError("Unconfirmed evidence path.")
        absolute = _absolute(path)
        if expected_sha256 is None or not is_input_revision(expected_sha256) or not permitted_manifest_path(absolute.name):
            raise ValueError("Unconfirmed evidence path or pin.")
        directory = bind_local_directory(str(absolute.parent))
        observed = read_bound_file(self.project or directory, str(absolute), limit)
        if self.project is not None:
            require_project_available(directory)
        pin = _PinnedFile(directory, str(absolute), limit, expected_sha256, observed.stamp)
        if observed.digest != expected_sha256 or self.files.setdefault(pin.path, pin) != pin:
            raise ValueError("Receipt evidence changed.")
        return observed.data

    def snapshot(self) -> tuple[_PinnedFile, ...]:
        return tuple(self.files[key] for key in sorted(self.files))

    def confirm(self) -> None:
        for record in self.snapshot():
            if self.project is not None:
                require_project_available(record.directory)
            current = read_bound_file(self.project or record.directory, record.path, record.limit)
            if self.project is not None:
                require_project_available(record.directory)
            if current.stamp != record.stamp or current.digest != record.pin:
                raise ValueError("Receipt evidence changed.")


def _selected(checks: ReviewedChecks, request: ResultRequest) -> bool:
    task = checks.tasks.get(request.task)
    row = checks.rows.get(request.task)
    return (task is not None and row is not None and row["stage"] == "assigned"
            and row["input_revision"] == request.revision and row["definition_revision"] is not None
            and "assignment_id" in task and "result" not in task and "review" not in task
            and task["inputs"].get("quality_mode") == CHANGE_SET_MODE
            and isinstance(checks.checks.get(request.task), ChangeSetFiles))


def _reference(task: dict, identity: ChangeSetIdentity) -> str | None:
    repository = task["inputs"].get("ci_repository")
    if not isinstance(repository, str) or looks_sensitive(repository):
        return None
    try:
        validate_repository(repository)
    except GitHubError:
        return None
    if repository.split("/")[1] in (".", ".."):
        return None
    return f"https://github.com/{repository}/commit/{identity.result}"


def _prospective(document: dict, checks: ReviewedChecks, request: ResultRequest,
                 identity: ChangeSetIdentity) -> bytes:
    updated = deepcopy(document)
    selected = next(task for task in updated["tasks"] if task["id"] == request.task)
    row = checks.rows[request.task]
    result = {"definition_revision": row["definition_revision"], "input_revision": request.revision,
              "assignment_id": selected["assignment_id"], "artifact_sha256": identity.digest,
              "tree": identity.tree, "author": request.author}
    reference = _reference(selected, identity)
    if reference is not None:
        result["reference"] = reference
    selected["result"] = result
    after = next(item for item in inspect_plan(updated)["tasks"] if item["id"] == request.task)
    if after["stage"] != "produced" or after["result_status"] != "applicable" or after["input_revision"] != request.revision:
        raise ValueError("Prospective receipt is unconfirmed.")
    data = (json.dumps(updated, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")
    if len(data) > MAX_BYTES:
        raise ValueError("Prospective plan exceeds the existing limit.")
    return data


def _token(request: ResultRequest, paths: PlanCopyPaths, source: BoundPlanBytes,
           reader: _ReceiptReader, repository: DirectoryBinding, identity: ChangeSetIdentity,
           data: bytes) -> str:
    # Not a signature or evidence of authorship: only bind the exact observation.
    values = ["manual-change-result-v1", asdict(paths), asdict(source.stamp), source.digest,
              request.manifest_pin, request.plan_pin, [asdict(item) for item in reader.snapshot()],
              asdict(repository), request.task, request.revision, request.author,
              identity.base, identity.result, identity.base_tree, identity.tree, identity.digest, _sha(data)]
    return _sha(json.dumps(values, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii"))


def _workspace_paths(request: ResultRequest, io: ResultIO | None) -> None:
    if io is not None:
        require_project_available(io.project)
        if request.repository != io.project.path:
            raise ValueError("Unconfirmed workspace repository.")
        for path in (request.path, request.output):
            relative = selected_project_path(io.project, path)
            if not permitted_manifest_path(relative.as_posix()):
                raise ValueError("Unconfirmed workspace plan path.")


def _source(request: ResultRequest, paths: PlanCopyPaths, io: ResultIO | None) -> BoundPlanBytes:
    source = read_bound_plan(io.project if io is not None else paths.directory, paths.source)
    if source.digest != request.plan_pin or (io is not None and source.stamp != io.source_stamp):
        raise ValueError("Source plan observation mismatch.")
    return source


def _prepare(request: ResultRequest, *, absent: bool,
             io: ResultIO | None = None) -> tuple[dict[str, object], str, _Pending | None]:
    report = empty_result_view()
    try:
        if (not is_task_id(request.task) or looks_sensitive(request.task) or not is_task_id(request.author)
                or looks_sensitive(request.author) or not is_input_revision(request.revision)):
            raise ValueError("Invalid receipt identity.")
        _workspace_paths(request, io)
        paths = bind_plan_copy(request.path, request.output, absent=absent)
        source = _source(request, paths, io)
        document = decode_snapshot(source.data)
        plan = inspect_plan(document)
        repository = bind_local_directory(str(_absolute(request.repository)))
        if io is not None and (repository.path, repository.device, repository.inode) != (
                io.project.path, io.project.device, io.project.inode):
            raise ValueError("Workspace repository changed.")
        reader = _ReceiptReader(io.project if io is not None else None)
        checks = read_reviewed_checks(document, plan, request.manifest, request.manifest_pin,
                                      change_repository=repository.path, reader=reader,
                                      root_check=partial(require_project_available, io.project if io is not None else repository))
        if not _selected(checks, request):
            return report, "assigned_task_unconfirmed", None
        report, _ = result_view(checks, request.task, request.revision, request.plan_pin)
        # Reuse the same observation, not a second assessment or a submitted verdict.
        observation = checks.member(request.task, prework=False).observation
        if observation is None or observation.identity is None:
            return report, "result_identity_unconfirmed", None
        identity = observation.identity
        data = _prospective(document, checks, request, identity)
        reader.confirm()
        require_project_available(repository)
        if _source(request, paths, io) != source:
            raise ValueError("Source plan changed.")
        return report, "fresh_result_observation", _Pending(paths, data, _token(
            request, paths, source, reader, repository, identity, data))
    except (OSError, ValueError):
        return empty_result_view(), "pinned_inputs_unconfirmed", None


def _manual(report: dict[str, object], request: ResultRequest, status: str, reason: str,
            pending: _Pending | None = None, *, published: BoundPlanBytes | None = None) -> None:
    report["manual_result"] = {
        "status": status, "reason": reason, "source_pin": request.plan_pin,
        "author": request.author if is_task_id(request.author) and not looks_sensitive(request.author) else None,
        "confirmation_sha256": pending.token if pending else None,
        "prospective_sha256": _sha(pending.data) if pending else None,
        "output_sha256": published.digest if published is not None else None,
    }


def preview_result(request: ResultRequest, *, io: ResultIO | None = None) -> tuple[dict[str, object], int]:
    report, reason, pending = _prepare(request, absent=True, io=io)
    _manual(report, request, "recordable" if pending else "incomplete", reason, pending)
    return report, 0 if pending else 4


def execute_result(request: ResultRequest, confirmation: str, *, io: ResultIO | None = None) -> ResultExecution:
    report, reason, pending = _prepare(request, absent=True, io=io)
    if pending is None or pending.token != confirmation:
        _manual(report, request, "incomplete", reason if pending is None else "confirmation_mismatch")
        return ResultExecution(report, 4)

    def current() -> None:
        _, _, observed = _prepare(request, absent=False, io=io)
        if observed != pending:
            raise PlanViewError("Fresh result receipt evidence changed.")

    def reopen() -> BoundPlanBytes:
        current()
        return read_bound_plan(io.project if io is not None else pending.paths.directory, pending.paths.output)

    try:
        published = publish_plan_bytes(pending.paths.directory, pending.paths.output, pending.data,
                                       current=current, reopen=reopen)
    except PublicationUnconfirmed:
        _manual(report, request, "publication_unconfirmed", "check_selected_destination")
        return ResultExecution(report, 4)
    except PlanViewError:
        _manual(report, request, "incomplete", "publication_not_permitted")
        return ResultExecution(report, 4)
    _manual(report, request, "published", "new_plan_snapshot", published=published)
    return ResultExecution(report, 0, published)
