"""Decide local draft admission using a pinned plan and mandatory quality inputs."""

from typing import Literal, TypedDict

from .ci_admission import CIProof, ReviewedCI, read_reviewed_ci, requires_ci
from .gate import FileGateEvidence, evaluate_file_gate
from .json_input import decode_local_json
from .local_file import read_local_bytes
from .quality import PreparationRule, preparation_rule
from .task_plan import MAX_BYTES, MAX_DEPTH, MAX_TASKS, is_task_id

Status = Literal["stop", "recheck", "no_local_veto"]


class Finding(TypedDict):
    task: str
    status: Status
    reason: str


class Admission(TypedDict):
    status: Status
    findings: list[Finding]


class CheckFiles(TypedDict):
    label: str
    policy: str
    original: str
    candidate: str


_CHECK_FIELDS = {"label", "policy", "original", "candidate"}


def read_quality_manifest(path: str, expected: str, project: str) -> dict[str, CheckFiles | None]:
    """Read the exact reviewed manifest shared by local quality checks."""
    raw = read_local_bytes(path, MAX_BYTES, expected_sha256=expected)
    return decode_quality_manifest(raw, project)


def decode_quality_manifest(raw: bytes, project: str) -> dict[str, CheckFiles | None]:
    """Validate a previously bounded and pinned observation without re-reading it."""
    document = decode_local_json(raw, max_depth=MAX_DEPTH)
    if (not isinstance(document, dict) or set(document) != {"schema_version", "project", "tasks"}
            or type(document["schema_version"]) is not int or document["schema_version"] != 1
            or document["project"] != project or not isinstance(document["tasks"], dict)):
        raise ValueError("Invalid quality manifest.")
    tasks = document["tasks"]
    if len(tasks) > MAX_TASKS:
        raise ValueError("Quality manifest exceeds task limit.")
    for key, check in tasks.items():
        if not is_task_id(key) or not _valid_entry(check):
            raise ValueError("Invalid quality manifest entry.")
    return tasks


def _valid_entry(value: object) -> bool:
    if value is None:
        return True
    return (isinstance(value, dict) and set(value) == _CHECK_FIELDS
            and all(isinstance(item, str) and 0 < len(item) <= 1024
                    and item.strip() and item.isprintable() for item in value.values()))


def relevant_tasks(task_id: str, tasks: dict) -> set[str]:
    """Return one task and all ancestors, without revisiting shared dependencies."""
    seen: set[str] = set()
    pending = [task_id]
    while pending:
        current = pending.pop()
        if current not in seen:
            seen.add(current)
            pending.extend(tasks[current]["depends_on"])
    return seen


def requires_quality(task: dict) -> bool:
    """Even a partial declared requirement needs independent evidence."""
    return bool({"quality_policy", "quality_original"} & task["inputs"].keys())


def _not_required(task: dict) -> tuple[Status, str]:
    if requires_quality(task):
        return "recheck", "quality_requirement_conflict"
    return "no_local_veto", "not_required_in_pinned_manifest"


def _check_task(task: dict, row: dict, files: CheckFiles | None) -> tuple[Status, str]:
    if files is None:
        return _not_required(task)
    result = task.get("result")
    if result is None or row["input_revision"] is None or row["result_status"] != "applicable":
        return "recheck", "current_result_unconfirmed"
    evidence = FileGateEvidence(
        task["id"], row["input_revision"], files["label"], files["policy"], files["original"],
        files["candidate"], result["artifact_sha256"], result["tree"],
    )
    try:
        _, _, verdict = evaluate_file_gate(task, row, evidence)
    except (OSError, ValueError):
        return "recheck", "quality_evidence_unconfirmed"
    if verdict == "blocked":
        return "stop", "mandatory_check_blocked"
    if verdict == "verified_for_scope":
        return "no_local_veto", "verified_for_scope"
    return "recheck", "mandatory_check_unconfirmed"


def recheck(task: str, reason: str) -> Admission:
    return {"status": "recheck", "findings": [{"task": task, "status": "recheck", "reason": reason}]}


def _before_result(task: dict, files: CheckFiles | None) -> tuple[Status, str, PreparationRule | None]:
    if files is None:
        status, reason = _not_required(task)
        return status, reason, None
    try:
        rule = preparation_rule(task, files["label"], files["policy"], files["original"])
    except (OSError, ValueError):
        return "recheck", "preparation_inputs_unconfirmed", None
    return "no_local_veto", "preparation_inputs_verified", rule


def _check_relevant(task_id: str, tasks: dict, rows: dict, checks: dict[str, CheckFiles | None],
                    *, before_dispatch: bool, ci: ReviewedCI | None) -> tuple[Admission, PreparationRule | None]:
    findings: list[Finding] = []
    summary: Status = "no_local_veto"
    deferred = None
    status: Status
    for current in sorted(relevant_tasks(task_id, tasks)):
        if current not in checks:
            status, reason = "recheck", "mandatory_quality_unknown"
        elif before_dispatch and current == task_id:
            status, reason, deferred = _before_result(tasks[current], checks[current])
        else:
            status, reason = _check_task(tasks[current], rows[current], checks[current])
        if not (before_dispatch and current == task_id) and requires_ci(tasks[current]):
            files = checks.get(current)
            label = files["label"] if files is not None else None
            ci_status, ci_reason = (ci.evaluate(tasks[current], rows[current], label) if ci else
                                    ("recheck", "mandatory_ci_unconfirmed"))
            if ci_status == "stop" or status == "no_local_veto":
                status, reason = ci_status, ci_reason
        if status != "no_local_veto":
            findings.append({"task": current, "status": status, "reason": reason})
        if status == "stop" or (status == "recheck" and summary != "stop"):
            summary = status
    return {"status": summary, "findings": findings}, deferred


def _evaluate(document: dict, plan_report: dict, task_id: str, manifest: str, manifest_pin: str,
              *, before_dispatch: bool, ci_proof: CIProof | None = None) -> tuple[Admission, PreparationRule | None]:
    tasks = {task["id"]: task for task in document["tasks"]}
    if task_id not in tasks:
        return recheck(task_id, "task_not_found"), None
    try:
        checks = read_quality_manifest(manifest, manifest_pin, document["project"])
    except (OSError, ValueError):
        return recheck(task_id, "quality_manifest_unconfirmed"), None
    if checks.keys() - tasks.keys():
        return recheck(task_id, "quality_manifest_unconfirmed"), None
    rows = {row["id"]: row for row in plan_report["tasks"]}
    return _check_relevant(task_id, tasks, rows, checks, before_dispatch=before_dispatch,
                           ci=read_reviewed_ci(ci_proof, document["project"]))


def evaluate_admission(document: dict, plan_report: dict, task_id: str,
                       manifest: str, manifest_pin: str, *, ci_proof: CIProof | None = None) -> Admission:
    """Use only the already verified plan snapshot and fresh local gate evaluations."""
    verdict, _ = _evaluate(document, plan_report, task_id, manifest, manifest_pin, before_dispatch=False, ci_proof=ci_proof)
    return verdict


def evaluate_preparation(document: dict, plan_report: dict, task_id: str, manifest: str,
                         manifest_pin: str, *, ci_proof: CIProof | None = None) -> tuple[Admission, PreparationRule | None]:
    """Check all ancestors, but only pinned pre-work inputs for the selected task."""
    return _evaluate(document, plan_report, task_id, manifest, manifest_pin, before_dispatch=True, ci_proof=ci_proof)
