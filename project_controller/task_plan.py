"""Bounded task snapshots, revision binding, and dependency evaluation."""

import hashlib
import json
import re
from typing import TypedDict

from .json_input import LocalJSONDepthError, decode_local_json
from .local_file import LocalFileError, read_local_bytes

MAX_BYTES = 256 * 1024
MAX_DEPTH = 64
MAX_TASKS = 128
MAX_ENTRIES = 32
MANUAL_REPAIR_LIMIT = "manual_repair_limit_v1"
MANUAL_CRITERIA_REVIEW = "manual_criteria_review_v1"
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_TREE = re.compile(r"[0-9a-f]{40}")
_DEFINITION = {"id", "goal", "criteria", "role", "inputs", "depends_on", "scope", "constraints"}
_PINS = {"input_revision", "assignment_id", "artifact_sha256", "tree"}
_DECISIONS = ("reviewed", "accepted", "changes_requested")
_CRITERIA_FIELDS = {"index", "criterion_sha256", "status", "evidence_note"}
_CRITERIA_REVIEW_FIELDS = {"criteria_checks", "criteria_response_sha256"}
_REPAIR_FIELDS = {"from_assignment_id", "from_definition_revision", "from_input_revision",
                  "from_artifact_sha256", "from_tree", "next_assignment_id"}


class _OptionalIssueFields(TypedDict, total=False):
    dependency: str


class PlanIssue(_OptionalIssueFields):
    code: str


class PlanRow(TypedDict):
    id: str
    stage: str
    result_status: str
    definition_revision: str | None
    input_revision: str | None
    issues: list[PlanIssue]


class PlanError(ValueError):
    """The snapshot does not match the supported plan contract."""


def decode_snapshot(data: bytes):
    try:
        return decode_local_json(data, max_depth=MAX_DEPTH)
    except LocalJSONDepthError as error:
        # Plan and gate expose this legacy diagnostic; quality masks it.
        raise PlanError("Plan JSON nesting exceeds the limit.") from error


_PLAN_READ_ERRORS = {
    "unsafe_path": "Expected a local regular plan file.",
    "not_regular": "Expected a local regular plan file.",
    "oversize_before_read": "Plan file exceeds the byte limit.",
    "overflow": "Plan file exceeds the byte limit.",
    "changed": "Plan file changed while being read.",
    "digest_mismatch": "Plan file does not match its SHA-256 pin.",
}


def read_snapshot(path: str, *, expected_sha256: str | None = None):
    try:
        data = read_local_bytes(path, MAX_BYTES, expected_sha256=expected_sha256)
    except LocalFileError as error:
        raise PlanError(_PLAN_READ_ERRORS[error.reason]) from error
    return decode_snapshot(data)


def _require(condition):
    if not condition:
        raise PlanError("Invalid v1 plan schema.")


def _shape(value, required, optional=()):
    _require(isinstance(value, dict) and required <= value.keys() <= required.union(optional))


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def is_task_id(value: object) -> bool:
    return _matches(_ID, value)


def is_input_revision(value: object) -> bool:
    """Check the canonical SHA-256 form used to bind local evidence."""
    return _matches(_SHA256, value)


def is_tree_sha(value: object) -> bool:
    """Check the canonical tree identifier for a reviewed result."""
    return _matches(_TREE, value)


def _text(value, maximum=512):
    return isinstance(value, str) and 0 < len(value) <= maximum and bool(value.strip())


def _list(value, check, minimum=0, maximum=MAX_ENTRIES):
    return isinstance(value, list) and minimum <= len(value) <= maximum and all(map(check, value))


def _validate_pins(row):
    _require(_matches(_SHA256, row["input_revision"]) and is_task_id(row["assignment_id"])
             and _matches(_SHA256, row["artifact_sha256"]) and _matches(_TREE, row["tree"]))


def repair_assignment_id(project: str, task_id: str, assignment: str, revision: str, artifact: str, tree: str) -> str:
    fields = ["manual-repair-assignment-v1", project, task_id, assignment, revision, artifact, tree]
    encoded = json.dumps(fields, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return "repair-" + hashlib.sha256(encoded).hexdigest()[:56]


def _repair_limit(inputs: dict) -> int | None:
    if MANUAL_REPAIR_LIMIT not in inputs:
        return None
    value = inputs[MANUAL_REPAIR_LIMIT]
    _require(isinstance(value, str) and len(value) == 1 and value in "012345678")
    return int(value)


def repair_budget(task: dict) -> dict[str, object] | None:
    """Facts of an inspected selected lineage, not a global execution counter."""
    limit = _repair_limit(task["inputs"])
    if limit is None:
        return None
    used = len(task.get("repair_history", []))
    return {"limit": limit, "used": used, "remaining": limit - used,
            "scope": "selected_plan_lineage_only", "global_attempts": "not_evaluated"}


def _validate_repair_history(project, task):
    limit = _repair_limit(task["inputs"])
    if "repair_history" not in task:
        return
    history = task["repair_history"]
    _require(limit is not None and isinstance(history, list) and 1 <= len(history) <= limit
             and "assignment_id" in task and "result" in task)
    seen: set[str] = set()
    previous = None
    for entry in history:
        _shape(entry, _REPAIR_FIELDS)
        origin, successor = entry["from_assignment_id"], entry["next_assignment_id"]
        _require(is_task_id(origin) and is_task_id(successor) and is_input_revision(entry["from_definition_revision"])
                 and is_input_revision(entry["from_input_revision"]) and is_input_revision(entry["from_artifact_sha256"])
                 and is_tree_sha(entry["from_tree"]))
        if previous is None:
            seen.add(origin)
        else:
            _require(origin == previous)
        _require(successor not in seen and successor == repair_assignment_id(project, task["id"], origin,
                 entry["from_input_revision"], entry["from_artifact_sha256"], entry["from_tree"]))
        seen.add(successor)
        previous = successor
    _require(previous == task["assignment_id"])


def criteria_review_required(task: dict) -> bool:
    return task["inputs"].get(MANUAL_CRITERIA_REVIEW) == "all"


def _validate_criteria_mode(task: dict) -> None:
    if MANUAL_CRITERIA_REVIEW in task["inputs"]:
        # quality_manifest already uses the plan schema; resolve its mode only
        # at validation time, without introducing a top-level import cycle.
        from .quality_manifest import is_change_set_mode

        _require(criteria_review_required(task) and is_change_set_mode(task["inputs"].get("quality_mode")))


def criteria_check_template(task: dict) -> list[dict]:
    return [{"index": index, "criterion_sha256": _revision(criterion), "status": None, "evidence_note": None}
            for index, criterion in enumerate(task["criteria"], 1)]


def _evidence_note(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value.isprintable() and len(value.encode("utf-8")) <= 240


def validate_criteria_checks(template: list[dict], checks: object) -> list[dict]:
    if not isinstance(checks, list) or not 1 <= len(checks) == len(template) <= MAX_ENTRIES:
        raise PlanError("Invalid v1 plan schema.")
    for expected, mark in zip(template, checks):
        _shape(mark, _CRITERIA_FIELDS)
        status, note = mark["status"], mark["evidence_note"]
        _require(type(mark["index"]) is int and mark["index"] == expected["index"]
                 and mark["criterion_sha256"] == expected["criterion_sha256"]
                 and status in ("met", "not_met", "unknown"))
        _require((status == "unknown" and note is None) or _evidence_note(note))
    return checks


def criteria_decision_allowed(decision: str, checks: list[dict]) -> bool:
    return decision == "changes_requested" or (decision in ("reviewed", "accepted")
                                                and all(mark["status"] == "met" for mark in checks))


def _validate_review(task: dict) -> None:
    review = task["review"]
    opted = criteria_review_required(task)
    _require("result" in task)
    fields = _PINS | {"reviewer", "decision"} | (_CRITERIA_REVIEW_FIELDS if opted else set())
    _shape(review, fields)
    _validate_pins(review)
    _require(is_task_id(review["reviewer"]) and review["decision"] in _DECISIONS)
    if opted:
        checks = validate_criteria_checks(criteria_check_template(task), review["criteria_checks"])
        _require(is_input_revision(review["criteria_response_sha256"]) and criteria_decision_allowed(review["decision"], checks))


def _validate_task(project, task):
    _shape(task, _DEFINITION, {"assignment_id", "result", "review", "repair_history"})
    _require(is_task_id(task["id"]) and is_task_id(task["role"]) and _text(task["goal"]))
    _require(_list(task["criteria"], _text, minimum=1)
             and _list(task["scope"], _text) and _list(task["constraints"], _text))
    inputs = task["inputs"]
    _require(isinstance(inputs, dict) and len(inputs) <= MAX_ENTRIES and all(
        is_task_id(key) and (value is None or _text(value, 128)) for key, value in inputs.items()))
    _validate_criteria_mode(task)
    deps = task["depends_on"]
    _require(_list(deps, is_task_id) and len(set(deps)) == len(deps))
    if "assignment_id" in task:
        _require(is_task_id(task["assignment_id"]))
    if "result" in task:
        result = task["result"]
        _shape(result, _PINS | {"definition_revision", "author"}, {"reference"})
        _validate_pins(result)
        _require(_matches(_SHA256, result["definition_revision"]) and is_task_id(result["author"]))
        _require("reference" not in result or _text(result["reference"]))
    if "review" in task:
        _validate_review(task)
    _validate_repair_history(project, task)


def dependency_order(tasks: dict[str, dict]) -> list[str]:
    """Validate the entire graph and yield dependency-first order on success."""
    ordered, visiting, visited = [], set(), set()

    def visit(task_id):
        if task_id not in tasks:
            raise PlanError("Plan contains a missing dependency.")
        if task_id in visiting:
            raise PlanError("Plan contains a dependency cycle.")
        if task_id in visited:
            return
        visiting.add(task_id)
        for dependency in sorted(tasks[task_id]["depends_on"]):
            visit(dependency)
        visiting.remove(task_id)
        visited.add(task_id)
        ordered.append(task_id)

    for task_id in sorted(tasks):
        visit(task_id)
    return ordered


def _revision(value):
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def _inspect_task(project, task, tasks, inspected: dict[str, PlanRow]) -> PlanRow:
    dependencies = sorted(task["depends_on"])
    unresolved = [key for key in dependencies if inspected[key]["stage"] != "accepted"]
    unknown = any(value is None for value in task["inputs"].values())
    issues: list[PlanIssue] = [{"code": "unknown_input"}] if unknown else []
    issues.extend({"code": "dependency_unaccepted", "dependency": key} for key in unresolved)

    definition = None
    if not unknown and all(inspected[key]["definition_revision"] is not None for key in dependencies):
        fields = {key: task[key] for key in _DEFINITION}
        fields["depends_on"] = {key: inspected[key]["definition_revision"] for key in dependencies}
        fields["assignment_id"] = task.get("assignment_id")
        fields.update({"repair_history": task.get("repair_history", [])} if MANUAL_REPAIR_LIMIT in task["inputs"] else {})
        definition = _revision(["plan-definition-v1", project, fields])

    inputs = None
    if definition is not None and not unresolved:
        accepted = [[key, inspected[key]["input_revision"], tasks[key]["result"]["artifact_sha256"],
                     tasks[key]["result"]["tree"]] for key in dependencies]
        inputs = _revision(["plan-inputs-v1", definition, accepted])

    status = "none"
    stage = "blocked" if inputs is None else "assigned" if "assignment_id" in task else "ready"
    result = task.get("result")
    if result is not None:
        if (result["assignment_id"] != task.get("assignment_id")
                or (definition is not None and result["definition_revision"] != definition)
                or (inputs is not None and result["input_revision"] != inputs)):
            status = "stale"
            issues.append({"code": "stale_result"})
        elif inputs is None:
            status = "unverified"
        else:
            status, stage = "applicable", "produced"
            review = task.get("review")
            if review is not None:
                if review["reviewer"] != result["author"] and all(
                        result[key] == review[key] for key in _PINS):
                    stage = review["decision"]
                else:
                    issues.append({"code": "review_mismatch"})
    return {"id": task["id"], "stage": stage, "result_status": status,
            "definition_revision": definition, "input_revision": inputs, "issues": issues}


def inspect_plan(value):
    _shape(value, {"schema_version", "project", "tasks"})
    _require(type(value["schema_version"]) is int and value["schema_version"] == 1
             and is_task_id(value["project"]) and isinstance(value["tasks"], list)
             and len(value["tasks"]) <= MAX_TASKS)
    tasks = {}
    for task in value["tasks"]:
        _validate_task(value["project"], task)
        if task["id"] in tasks:
            raise PlanError("Plan contains duplicate task IDs.")
        tasks[task["id"]] = task
    order = dependency_order(tasks)
    rows: dict[str, PlanRow] = {}
    for key in order:
        rows[key] = _inspect_task(value["project"], tasks[key], tasks, rows)
    return {"schema_version": 1, "tasks": [rows[key] for key in sorted(rows)]}


def coordination_advice(row: PlanRow) -> dict[str, str]:
    """Derive preparation advice, not dispatch authority, from one plan row."""
    issues = {issue["code"] for issue in row["issues"]}
    for reason in ("stale_result", "unknown_input", "review_mismatch"):
        if reason in issues:
            return {"action": "recheck", "reason": reason}
    if row["result_status"] == "unverified":
        return {"action": "recheck", "reason": "result_unverified"}

    stage = row["stage"]
    if stage == "ready" and not issues:
        return {"action": "prepare", "reason": "planning_only"}
    if stage == "blocked" and "dependency_unaccepted" in issues:
        return {"action": "wait", "reason": "dependency_unaccepted"}
    if stage == "accepted":
        return {"action": "none", "reason": "accepted_in_plan"}
    if stage == "assigned":
        return {"action": "recheck", "reason": "dispatch_unconfirmed"}
    if stage in ("produced", "reviewed"):
        return {"action": "recheck", "reason": "acceptance_unconfirmed"}
    if stage == "changes_requested":
        return {"action": "recheck", "reason": "changes_requested"}
    return {"action": "recheck", "reason": "plan_state_unverified"}
