"""Inspect a caller-managed task snapshot without dispatching or saving anything."""

import argparse
import hashlib
import json
import re
import sys
from typing import NoReturn, TypedDict

from .json_input import LocalJSONDepthError, decode_local_json
from .local_file import _LocalFileError, _read_local_bytes

MAX_BYTES = 256 * 1024
MAX_DEPTH = 64
MAX_TASKS = 128
MAX_ENTRIES = 32
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_TREE = re.compile(r"[0-9a-f]{40}")
_DEFINITION = {"id", "goal", "criteria", "role", "inputs", "depends_on", "scope", "constraints"}
_PINS = {"input_revision", "assignment_id", "artifact_sha256", "tree"}
_DECISIONS = ("reviewed", "accepted", "changes_requested")
_DRAFT_MAX_BYTES = 8192
_DRAFT_FIELDS = ("id", "role", "goal", "criteria", "scope", "constraints")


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


def _decode_snapshot(data):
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
}


def _read_plan(path, *, expected_sha256=None):
    try:
        data = _read_local_bytes(path, MAX_BYTES)
    except _LocalFileError as error:
        raise PlanError(_PLAN_READ_ERRORS[error.reason]) from error
    if expected_sha256 is not None and hashlib.sha256(data).hexdigest() != expected_sha256:
        raise PlanError("Plan file does not match its SHA-256 pin.")
    return _decode_snapshot(data)


def _require(condition):
    if not condition:
        raise PlanError("Invalid v1 plan schema.")


def _shape(value, required, optional=()):
    _require(isinstance(value, dict) and required <= value.keys() <= required.union(optional))


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _identifier(value):
    return _matches(_ID, value)


def _text(value, maximum=512):
    return isinstance(value, str) and 0 < len(value) <= maximum and bool(value.strip())


def _list(value, check, minimum=0, maximum=MAX_ENTRIES):
    return isinstance(value, list) and minimum <= len(value) <= maximum and all(map(check, value))


def _validate_pins(row):
    _require(_matches(_SHA256, row["input_revision"]) and _identifier(row["assignment_id"])
             and _matches(_SHA256, row["artifact_sha256"]) and _matches(_TREE, row["tree"]))


def _validate_task(task):
    _shape(task, _DEFINITION, {"assignment_id", "result", "review"})
    _require(_identifier(task["id"]) and _identifier(task["role"]) and _text(task["goal"]))
    _require(_list(task["criteria"], _text, minimum=1)
             and _list(task["scope"], _text) and _list(task["constraints"], _text))
    inputs = task["inputs"]
    _require(isinstance(inputs, dict) and len(inputs) <= MAX_ENTRIES and all(
        _identifier(key) and (value is None or _text(value, 128)) for key, value in inputs.items()))
    deps = task["depends_on"]
    _require(_list(deps, _identifier) and len(set(deps)) == len(deps))
    if "assignment_id" in task:
        _require(_identifier(task["assignment_id"]))
    if "result" in task:
        result = task["result"]
        _shape(result, _PINS | {"definition_revision", "author"}, {"reference"})
        _validate_pins(result)
        _require(_matches(_SHA256, result["definition_revision"]) and _identifier(result["author"]))
        _require("reference" not in result or _text(result["reference"]))
    if "review" in task:
        review = task["review"]
        _require("result" in task)
        _shape(review, _PINS | {"reviewer", "decision"})
        _validate_pins(review)
        _require(_identifier(review["reviewer"]) and review["decision"] in _DECISIONS)


def _evaluation_order(tasks):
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
             and _identifier(value["project"]) and isinstance(value["tasks"], list)
             and len(value["tasks"]) <= MAX_TASKS)
    tasks = {}
    for task in value["tasks"]:
        _validate_task(task)
        if task["id"] in tasks:
            raise PlanError("Plan contains duplicate task IDs.")
        tasks[task["id"]] = task
    order = _evaluation_order(tasks)
    rows: dict[str, PlanRow] = {}
    for key in order:
        rows[key] = _inspect_task(value["project"], tasks[key], tasks, rows)
    return {"schema_version": 1, "tasks": [rows[key] for key in sorted(rows)]}


def _coordination(row):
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


def _compact_json(value):
    # Keeping ASCII escapes makes these exact UTF-8 bytes independent of the
    # terminal encoding; a reader of the JSON still gets the original Unicode.
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def _manual_draft(document, plan_report, task_id, expected_revision):
    report = {"schema_version": 1, "status": "not_prepared", "task": task_id,
              "authorization": "not_evaluated", "reason": "task_not_found", "draft": None}
    row = next((item for item in plan_report["tasks"] if item["id"] == task_id), None)
    if row is None:
        return report
    advice = _coordination(row)
    if advice["action"] != "prepare":
        return {**report, "reason": advice["reason"]}
    if row["input_revision"] != expected_revision:
        return {**report, "reason": "input_revision_mismatch"}

    task = next(item for item in document["tasks"] if item["id"] == task_id)
    if row["stage"] != "ready" or {"assignment_id", "result", "review"} & task.keys():
        return {**report, "reason": "plan_state_unverified"}
    copy_text = (task["goal"], *task["criteria"], *task["scope"], *task["constraints"])
    if not all(text.isprintable() for text in copy_text):
        return {**report, "reason": "unsafe_copy_content"}

    draft = {"project": document["project"], **{key: task[key] for key in _DRAFT_FIELDS},
             "input_revision": row["input_revision"]}
    if len(_compact_json(draft).encode("utf-8")) > _DRAFT_MAX_BYTES:
        return {**report, "reason": "draft_too_large"}
    return {**report, "status": "prepared", "reason": "local_plan_for_manual_copy", "draft": draft}


_QUALITY_DRAFT_FLAGS = ("--required-quality", "--required-quality-sha256", "--reviewed-plan-sha256")


class _PlanParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        super().error("Invalid plan arguments; see plan --help.")


def _plan_parser(argv: list[str]) -> _PlanParser:
    parser = _PlanParser(prog="project_controller plan", allow_abbrev=False,
                         description="Inspect a local plan snapshot without executing or saving anything.")
    parser.add_argument("--file", metavar="PATH", required=True, action="append")
    # Keep the existing help and error usage unchanged for ordinary plan calls.
    parser.add_argument("--coordination", action="count", default=0, help=argparse.SUPPRESS)
    draft_flags = ("--draft-task", "--input-revision")
    if any(arg.partition("=")[0] in draft_flags for arg in argv):
        parser.add_argument("--draft-task", metavar="ID", action="append",
                            help="prepare text for manually copying one ready task")
        parser.add_argument("--input-revision", metavar="SHA256", action="append",
                            help="expected input revision for the selected draft task")
    if any(arg.partition("=")[0] in _QUALITY_DRAFT_FLAGS for arg in argv):
        for flag in _QUALITY_DRAFT_FLAGS:
            parser.add_argument(flag, action="append")
    return parser


def plan_command(argv: list[str]) -> int:
    parser = _plan_parser(argv)
    args = parser.parse_args(argv)
    if len(args.file) != 1:
        parser.error("ambiguous plan path")
    if args.coordination > 1:
        parser.error("ambiguous coordination flag")
    draft_request = _draft_request(args, parser)
    strict_request = _strict_request(args, parser, draft_request)
    if strict_request is not None and draft_request is not None:
        return _strict_draft(args.file[0], *draft_request, *strict_request)
    try:
        document = _read_plan(args.file[0])
        report = inspect_plan(document)
    except PlanError as error:
        print(f"project-controller: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print("project-controller: Invalid or unreadable local plan file.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    if draft_request is not None:
        draft_report = _manual_draft(document, report, *draft_request)
        print(_compact_json(draft_report))
        return 0 if draft_report["status"] == "prepared" else 4
    if args.coordination:
        for row in report["tasks"]:
            row["coordination"] = _coordination(row)
    print(json.dumps(report, indent=2))
    return 0


def _draft_request(args: argparse.Namespace, parser: _PlanParser) -> tuple[str, str] | None:
    tasks: list[str] | None = getattr(args, "draft_task", None)
    pins: list[str] | None = getattr(args, "input_revision", None)
    if tasks is None and pins is None:
        return None
    if (args.coordination or tasks is None or pins is None or len(tasks) != 1
            or len(pins) != 1 or not _identifier(tasks[0]) or not _matches(_SHA256, pins[0])):
        parser.error("draft requires one task and revision, without coordination")
    return tasks[0], pins[0]


def _strict_request(args: argparse.Namespace, parser: _PlanParser,
                    draft: tuple[str, str] | None) -> tuple[str, str, str] | None:
    manifest: list[str] | None = getattr(args, "required_quality", None)
    manifest_pin: list[str] | None = getattr(args, "required_quality_sha256", None)
    plan_pin: list[str] | None = getattr(args, "reviewed_plan_sha256", None)
    if manifest is None and manifest_pin is None and plan_pin is None:
        return None
    if (draft is None or manifest is None or manifest_pin is None or plan_pin is None
            or len(manifest) != 1 or len(manifest_pin) != 1 or len(plan_pin) != 1
            or not _matches(_SHA256, manifest_pin[0]) or not _matches(_SHA256, plan_pin[0])):
        parser.error("strict draft requires one quality manifest and both pins")
    return manifest[0], manifest_pin[0], plan_pin[0]


def _strict_draft(path: str, task_id: str, expected_revision: str, manifest: str,
                  manifest_pin: str, plan_pin: str) -> int:
    from .admission import evaluate_admission, recheck

    try:
        document = _read_plan(path, expected_sha256=plan_pin)
        report = inspect_plan(document)
        draft = _manual_draft(document, report, task_id, expected_revision)
        if draft["reason"] == "input_revision_mismatch":
            admission = recheck(task_id, "input_revision_mismatch")
        else:
            admission = evaluate_admission(document, report, task_id, manifest, manifest_pin)
    except (OSError, ValueError):
        admission = recheck(task_id, "reviewed_plan_unconfirmed")
        draft = {"schema_version": 1, "task": task_id, "authorization": "not_evaluated"}
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130

    if admission["status"] != "no_local_veto":
        if draft.get("status") != "not_prepared":
            draft["reason"] = "mandatory_quality_" + admission["status"]
        draft.update(status="not_prepared", draft=None)
    draft["admission"] = admission
    print(_compact_json(draft))
    return 0 if draft["status"] == "prepared" else 4
