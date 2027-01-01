"""Receive a separately supplied review of an existing result, never accept it."""

import hashlib
import json
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass
from functools import partial
from typing import cast

from .admission import ReviewedChecks, read_reviewed_checks
from .change_set_report import criteria_review_summary, empty_result_view, result_view
from .change_set_result import FileResult
from .ci_admission import CIProof, unknown_ci_request
from .github import GitHubError
from .handoff import looks_sensitive
from .json_input import decode_local_json
from .manual_draft import compact_json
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
    read_bound_file,
    read_bound_plan,
    require_project_available,
    selected_project_path,
)
from .quality_manifest import (
    COMPILED_CHANGE_SET_MODE,
    ChangeSetFiles,
    is_change_set_mode,
)
from .source_paths import permitted_manifest_path
from .task_plan import (
    MAX_BYTES,
    criteria_check_template,
    criteria_decision_allowed,
    criteria_review_required,
    decode_snapshot,
    inspect_plan,
    is_input_revision,
    is_task_id,
    validate_criteria_checks,
)
from .workspace_store import DirectoryBinding, Project, bind_local_directory

MAX_RESPONSE_BYTES = 16 * 1024
MAX_CARD_BYTES = 16 * 1024
_REVIEW_PINS = ("input_revision", "assignment_id", "artifact_sha256", "tree")
_RESPONSE_KIND = "local_change_set_review_response_v1"


@dataclass(frozen=True)
class ReviewTarget:
    path: str
    task: str
    revision: str
    manifest: str
    manifest_pin: str
    plan_pin: str
    repository: str
    ci: CIProof | None


@dataclass(frozen=True)
class ReviewRequest:
    target: ReviewTarget
    response: str
    output: str


@dataclass(frozen=True)
class ReviewIO:
    project: Project
    source_stamp: FileStamp


@dataclass(frozen=True)
class ReviewExecution:
    report: dict[str, object]
    code: int
    published: BoundPlanBytes | None = None


@dataclass(frozen=True)
class _File:
    directory: DirectoryBinding
    path: str
    value: BoundPlanBytes
    limit: int

    @classmethod
    def read(cls, path: str, limit: int, io: ReviewIO | None) -> "_File":
        if io is not None:
            relative = selected_project_path(io.project, path)
            if not permitted_manifest_path(relative.as_posix()):
                raise ValueError("Invalid selected review file.")
        absolute = absolute_local_path(path)
        if not permitted_manifest_path(absolute.name):
            raise ValueError("Invalid selected review filename.")
        path = str(absolute)
        directory = bind_local_directory(str(absolute.parent))
        observed = read_bound_file(io.project if io is not None else directory, path, limit)
        require_project_available(directory)
        return cls(directory, path, observed, limit)

    def confirm(self, io: ReviewIO | None) -> None:
        if _File.read(self.path, self.limit, io) != self:
            raise ValueError("Selected review file changed.")

    def binding(self) -> dict:
        return {"directory": asdict(self.directory), "path": self.path, "stamp": asdict(self.value.stamp),
                "sha256": self.value.digest}


@dataclass(frozen=True)
class _Observed:
    document: dict
    source: _File
    repository: DirectoryBinding
    reader: PinnedEvidenceReader
    template: dict
    checks: ReviewedChecks

    def confirm(self, io: ReviewIO | None) -> None:
        self.reader.confirm()
        self.source.confirm(io)
        require_project_available(self.repository)


@dataclass(frozen=True)
class _Pending:
    paths: PlanCopyPaths
    data: bytes
    token: str
    reviewer: str
    decision: str
    response_sha256: str


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_id(value: object) -> bool:
    return is_task_id(value) and not looks_sensitive(value)


def _selected(checks: ReviewedChecks, target: ReviewTarget) -> bool:
    task, row = checks.tasks.get(target.task), checks.rows.get(target.task)
    return (task is not None and row is not None and row["stage"] == "produced"
            and row["result_status"] == "applicable" and row["input_revision"] == target.revision
            and "review" not in task and row["definition_revision"] is not None
            and is_change_set_mode(task["inputs"].get("quality_mode"))
            and isinstance(checks.checks.get(target.task), ChangeSetFiles))


def _response_template(document: dict, checks: ReviewedChecks, target: ReviewTarget) -> dict | None:
    task = checks.tasks[target.task]
    result = task["result"]
    observed = checks.member(target.task, prework=False).observation
    if observed is None or observed.identity is None or observed.policy_sha != task["inputs"]["quality_policy"]:
        return None
    identity = observed.identity
    if (result["artifact_sha256"] != identity.digest or result["tree"] != identity.tree
            or not all(_safe_id(value) for value in (document["project"], target.task, result["assignment_id"], result["author"]))):
        return None
    template = {"schema_version": 1, "kind": _RESPONSE_KIND, "project": document["project"], "task": target.task,
                "plan_sha256": target.plan_pin, **{key: result[key] for key in (*_REVIEW_PINS, "definition_revision", "author")},
                "base_commit": identity.base, "base_tree": identity.base_tree, "result_commit": identity.result,
                "policy_sha256": observed.policy_sha, "reviewer": None, "decision": None}
    if criteria_review_required(task):
        template["criteria_checks"] = criteria_check_template(task)
    return template


def _observe(target: ReviewTarget, io: ReviewIO | None) -> tuple[dict[str, object], str, _Observed | None]:
    report = empty_result_view()
    try:
        if not _safe_id(target.task) or not is_input_revision(target.revision):
            raise ValueError("Invalid selected review identity.")
        if io is not None and target.repository != io.project.path:
            raise ValueError("Unconfirmed workspace repository.")
        source = _File.read(target.path, MAX_BYTES, io)
        if source.value.digest != target.plan_pin or (io is not None and source.value.stamp != io.source_stamp):
            raise ValueError("Source plan observation mismatch.")
        document = decode_snapshot(source.value.data)
        plan = inspect_plan(document)
        repository = bind_local_directory(str(absolute_local_path(target.repository)))
        if io is not None and (repository.path, repository.device, repository.inode) != (
                io.project.path, io.project.device, io.project.inode):
            raise ValueError("Workspace repository changed.")
        if target.ci is not None and str(absolute_local_path(target.ci.repository_path)) != repository.path:
            raise ValueError("Unconfirmed CI repository.")
        reader = PinnedEvidenceReader(io.project if io is not None else None)
        checks = read_reviewed_checks(document, plan, target.manifest, target.manifest_pin, target.ci,
                                      change_repository=repository.path, reader=reader,
                                      root_check=partial(require_project_available, io.project if io is not None else repository))
        if not _selected(checks, target):
            return report, "produced_task_unconfirmed", None
        report, _ = result_view(checks, target.task, target.revision, target.plan_pin)
        template = _response_template(document, checks, target)
        if template is None:
            return report, "result_identity_unconfirmed", None
        observed = _Observed(document, source, repository, reader, template, checks)
        observed.confirm(io)
        return report, "fresh_review_target", observed
    except (OSError, ValueError):
        return empty_result_view(), "pinned_inputs_unconfirmed", None


def render_review_card(card: dict, *, cli: bool = False) -> str:
    # CI requests are printed as compact ASCII JSON; reserve the Windows CRLF as well.
    limit = MAX_CARD_BYTES - (2 if cli else 0)
    text = compact_json(card) if cli else json.dumps(card, ensure_ascii=False, indent=2)
    if not cli and len(text.encode("utf-8")) > limit:
        text = json.dumps(card, ensure_ascii=False, separators=(",", ":"))
    if len(text.encode("utf-8")) > limit:
        raise ValueError("Review card exceeds its limit.")
    return text


def _contract_review(report: dict[str, object]) -> dict[str, object]:
    """Project only observations already established for this exact review target."""
    fields = {"file", "verdict", "reason", "lines", "omitted", "issues", "import_verdict", "compilation"}
    files = cast(list[FileResult], report["files"])
    mandatory = {key: report[key] for key in ("verdict", "reason", "rule", "findings", "ci", "review_status")}
    mandatory["repair_draft_available"] = report["repair_draft"] is not None
    instructions = {
        "imports_consumers_compatibility": (
            "Inspect imports and dependency directions, callers, consumers and compatibility for every scoped file, "
            "including test helpers. Missing map links do not establish absence of dependencies."),
        "structure_documentation": (
            "Review module responsibilities, clarity, complexity, duplication and consistency of documentation "
            "with the changed contracts. Inspect relevant consumers and documents independently."),
        "error_paths": (
            "Inspect failure paths, recovery and relevant negative tests for the changed contracts. "
            "Record missing or unverified cases; this card runs no tests."),
        "test_behavior": (
            "Review actual test behavior, assertions and affected coverage. Lexical test definitions, compilation "
            "and CI status alone do not prove coverage or correctness; run only explicitly authorized trusted tests."),
    }
    return {
        "kind": "manual_contract_review_v1", "status": "advisory_only", "snapshot": "response_template",
        "authority": "not_evaluated", "scope": "requirements.scope", "mandatory": mandatory,
        "file_scope": "observed_local_rule_and_compilation_if_required",
        "files": [{key: value for key, value in item.items() if key in fields} for item in files],
        "checks": {key: {"status": "unverified", "scope": "requirements.scope", "instruction": instruction}
                   for key, instruction in instructions.items()},
    }


def _with_contract_review(card: dict, report: dict[str, object]) -> tuple[dict, str]:
    # The original card already fits the legacy GUI limit. Optional additions
    # must also fit compact ASCII (CLI); never drop the original card or report.
    full = _contract_review(report)
    omitted = {"status": "omitted", "reason": "card_output_limit", "mandatory_verdict": report["verdict"],
               "next_step": "inspect_full_result_and_manually_review_contracts"}
    for brief, status in ((full, "included"), (omitted, "omitted_output_limit")):
        expanded = {**card, "contract_review": brief}
        try:
            render_review_card(expanded, cli=True)
        except (ValueError, UnicodeError):
            continue
        return expanded, status
    return card, "omitted_output_limit"


def review_card(target: ReviewTarget, *, io: ReviewIO | None = None) -> tuple[dict[str, object], int]:
    """Describe the exact existing result and the response contract, not a review."""
    report, reason, observation = _observe(target, io)
    card = None
    if observation is not None:
        task = next(item for item in observation.document["tasks"] if item["id"] == target.task)
        instruction = ("Inspect the exact base/result and requirements independently. Return only the "
                       "response_template object, with your own reviewer ID and decision "
                       "reviewed or changes_requested. Do not copy or infer a decision from local checks.")
        if criteria_review_required(task):
            instruction += (" For every ordered criterion, preserve its index and hash; explicitly mark met, not_met or unknown. "
                            "Give a printable evidence note up to 240 UTF-8 bytes for met/not_met; unknown may use null. "
                            "Only mark reviewed when every criterion is met. You may explicitly request changes independently.")
        requirements = {key: task[key] for key in ("goal", "criteria", "scope", "constraints")}
        if task["inputs"].get("quality_mode") == COMPILED_CHANGE_SET_MODE:
            requirements.update(quality_mode=COMPILED_CHANGE_SET_MODE, quality_python=task["inputs"]["quality_python"])
        candidate = {"kind": "manual_review_card_v1", "authority": "not_evaluated", "review": "not_received",
                     "instruction": instruction, "requirements": requirements, "response_template": observation.template}
        try:
            render_review_card(candidate)
        except (ValueError, UnicodeError):
            reason = "review_card_limit"
        else:
            card, status = _with_contract_review(candidate, report)
            report["contract_review_status"] = status
    report.update(review_card=card, review_card_reason=reason)
    return report, 0 if card is not None else 4


def _ci_candidate(observed: _Observed, target: ReviewTarget, ids: Sequence[str]) -> dict:
    checks = observed.checks
    observation = checks.member(target.task, prework=False).observation
    if observation is None or observation.identity is None:
        raise ValueError("Result identity unavailable.")
    request = unknown_ci_request(checks.tasks[target.task], checks.rows[target.task], observation.identity, ids)
    labels = (request["repository"], request["branch"], *request["checks"])
    if any(not label.isprintable() or looks_sensitive(label) for label in labels):
        raise ValueError("Unconfirmed copyable CI labels.")
    return {"project": observed.template["project"], "task": target.task, "plan_sha256": target.plan_pin,
            "quality_manifest_sha256": target.manifest_pin, "request": request,
            "instruction": ("This is a request, not CI evidence. Independently confirm the required checks, exact "
                            "commit, tree, branch and current run attempts on GitHub. Return a separate schema 1 "
                            "reviewed CI document and its independently supplied SHA-256. Do not infer success "
                            "from this card or local quality observations.")}


def ci_card(target: ReviewTarget, ids: Sequence[str], *, io: ReviewIO | None = None) -> tuple[str, int]:
    """Print a bounded handoff request; neither a CI attestation nor a quality decision."""
    shell = {"kind": "manual_ci_card_v1", "status": "unknown", "authority": "not_evaluated",
             "acceptance": "not_evaluated", "authorization": "not_evaluated"}
    _, reason, observed = _observe(target, io)
    if observed is not None:
        try:
            candidate = _ci_candidate(observed, target, ids)
        except (ValueError, GitHubError):
            reason = "ci_request_unconfirmed"
        else:
            try:
                return render_review_card({**shell, **candidate, "reason": "fresh_ci_request"}, cli=True), 0
            except (ValueError, UnicodeError):
                reason = "ci_card_limit"
    return render_review_card({**shell, "reason": reason, "request": None}, cli=True), 4


def _review_fields(data: bytes, template: dict, response_sha256: str) -> dict:
    response = decode_local_json(data, max_depth=8)
    if not isinstance(response, dict) or type(response.get("schema_version")) is not int:
        raise ValueError("Invalid review response.")
    reviewer, decision = response.get("reviewer"), response.get("decision")
    if (not isinstance(reviewer, str) or not _safe_id(reviewer) or reviewer.casefold() == template["author"].casefold()
            or decision not in ("reviewed", "changes_requested")):
        raise ValueError("Review response does not match the observed result.")
    expected = {**template, "reviewer": reviewer, "decision": decision}
    fields = {key: response.get(key) for key in (*_REVIEW_PINS, "reviewer", "decision")}
    if "criteria_checks" in template:
        checks = validate_criteria_checks(template["criteria_checks"], response.get("criteria_checks"))
        expected["criteria_checks"] = checks
        fields.update(criteria_checks=checks, criteria_response_sha256=response_sha256)
    if response != expected:
        raise ValueError("Review response does not match the observed result.")
    return fields


def _prospective(observed: _Observed, target: ReviewTarget, fields: dict) -> bytes:
    updated = deepcopy(observed.document)
    task = next(item for item in updated["tasks"] if item["id"] == target.task)
    task["review"] = fields
    after = next(row for row in inspect_plan(updated)["tasks"] if row["id"] == target.task)
    if (after["stage"] != fields["decision"] or after["result_status"] != "applicable"
            or after["input_revision"] != target.revision):
        raise ValueError("Prospective review receipt is unconfirmed.")
    data = (json.dumps(updated, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")
    if len(data) > MAX_BYTES:
        raise ValueError("Prospective plan exceeds the existing limit.")
    return data


def _prepare(request: ReviewRequest, *, absent: bool, io: ReviewIO | None) -> tuple[dict[str, object], str, _Pending | None]:
    target = request.target
    report, reason, observed = _observe(target, io)
    if observed is None:
        return report, reason, None
    try:
        if io is not None and not permitted_manifest_path(selected_project_path(io.project, request.output).as_posix()):
            raise ValueError("Unconfirmed workspace output.")
        paths = bind_plan_copy(target.path, request.output, absent=absent)
        if paths.source != observed.source.path or paths.directory != observed.source.directory:
            raise ValueError("Unconfirmed source copy.")
        response = _File.read(request.response, MAX_RESPONSE_BYTES, io)
        try:
            fields = _review_fields(response.value.data, observed.template, response.value.digest)
        except ValueError:
            return report, "response_unconfirmed", None
        checks = fields.get("criteria_checks")
        if checks is not None and not criteria_decision_allowed(fields["decision"], checks):
            response.confirm(io)
            observed.confirm(io)
            report["criteria_review"] = criteria_review_summary(observed.checks.tasks[target.task], checks, status="response_observed")
            return report, "criteria_review_incomplete", None
        data = _prospective(observed, target, fields)
        response.confirm(io)
        observed.confirm(io)
        if checks is not None:
            report["criteria_review"] = criteria_review_summary(observed.checks.tasks[target.task], checks, status="response_observed")
        values = ["manual-review-receipt-v1", asdict(request), asdict(paths), observed.source.binding(),
                  response.binding(), [asdict(item) for item in observed.reader.snapshot()], asdict(observed.repository),
                  observed.template, report, _sha(data)]
        token = _sha(json.dumps(values, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii"))
        return report, "fresh_review_response", _Pending(paths, data, token, fields["reviewer"], fields["decision"],
                                                          response.value.digest)
    except (OSError, ValueError):
        return report, "pinned_inputs_unconfirmed", None


def _manual(report: dict[str, object], request: ReviewRequest, status: str, reason: str,
            pending: _Pending | None = None, *, published: BoundPlanBytes | None = None) -> None:
    report["manual_review"] = {
        "status": status, "reason": reason, "source_pin": request.target.plan_pin,
        "reviewer": pending.reviewer if pending is not None else None,
        "decision": pending.decision if pending is not None else None,
        "reviewer_identity": "not_verified", "independence": "not_verified",
        "confirmation_sha256": pending.token if pending is not None and status == "recordable" else None,
        "response_sha256": pending.response_sha256 if pending is not None else None,
        "prospective_sha256": _sha(pending.data) if pending is not None else None,
        "output_sha256": published.digest if published is not None else None,
    }


def preview_review(request: ReviewRequest, *, io: ReviewIO | None = None) -> tuple[dict[str, object], int]:
    report, reason, pending = _prepare(request, absent=True, io=io)
    _manual(report, request, "recordable" if pending else "incomplete", reason, pending)
    return report, 0 if pending else 4


def execute_review(request: ReviewRequest, confirmation: str, *, attested_source: bool,
                   io: ReviewIO | None = None) -> ReviewExecution:
    if attested_source is not True:
        report = empty_result_view()
        _manual(report, request, "incomplete", "source_not_attested")
        return ReviewExecution(report, 4)
    report, reason, pending = _prepare(request, absent=True, io=io)
    if pending is None or pending.token != confirmation:
        _manual(report, request, "incomplete", reason if pending is None else "confirmation_mismatch")
        return ReviewExecution(report, 4)

    def current() -> None:
        _, _, observed = _prepare(request, absent=False, io=io)
        if observed != pending:
            raise PlanViewError("Fresh review receipt evidence changed.")

    def reopen() -> BoundPlanBytes:
        current()
        return read_bound_plan(io.project if io is not None else pending.paths.directory, pending.paths.output)

    try:
        published = publish_plan_bytes(pending.paths.directory, pending.paths.output, pending.data,
                                       current=current, reopen=reopen)
    except PublicationUnconfirmed:
        _manual(report, request, "publication_unconfirmed", "check_selected_destination")
        return ReviewExecution(report, 4)
    except PlanViewError:
        _manual(report, request, "incomplete", "publication_not_permitted")
        return ReviewExecution(report, 4)
    _manual(report, request, "published", "new_plan_snapshot", pending, published=published)
    return ReviewExecution(report, 0, published)
