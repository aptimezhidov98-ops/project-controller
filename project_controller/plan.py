"""Inspect a caller-managed task snapshot without dispatching or saving anything."""

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import PureWindowsPath

from .json_input import unambiguous_loads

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


class PlanError(ValueError):
    """The snapshot does not match the supported plan contract."""


def _check_depth(data):
    depth = 0
    in_string = escaped = False
    for byte in data:
        if in_string:
            if escaped:
                escaped = False
            elif byte == ord("\\"):
                escaped = True
            elif byte == ord('"'):
                in_string = False
        elif byte == ord('"'):
            in_string = True
        elif byte in b"[{":
            depth += 1
            if depth > MAX_DEPTH:
                raise PlanError("Plan JSON nesting exceeds the limit.")
        elif byte in b"]}":
            depth -= 1


def _read_plan(path):
    # Reject remote paths and non-regular objects before opening. Recheck the
    # descriptor because a caller could replace the path after the type check.
    local_path = path.replace("\\", "/")
    if (local_path.startswith("//") or "://" in local_path
            or (os.name == "nt" and PureWindowsPath(path).is_reserved())):
        raise PlanError("Expected a local regular plan file.")
    before = os.lstat(path)
    if not stat.S_ISREG(before.st_mode):
        raise PlanError("Expected a local regular plan file.")
    if before.st_size > MAX_BYTES:
        raise PlanError("Plan file exceeds the byte limit.")
    flags = getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    with open(path, "rb", opener=lambda name, mode: os.open(name, mode | flags)) as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
            raise PlanError("Expected a local regular plan file.")
        if opened.st_size > MAX_BYTES:
            raise PlanError("Plan file exceeds the byte limit.")
        data = stream.read(MAX_BYTES + 1)
        after = os.fstat(stream.fileno())
    if len(data) > MAX_BYTES:
        raise PlanError("Plan file exceeds the byte limit.")
    if (opened.st_size, opened.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise PlanError("Plan file changed while being read.")
    _check_depth(data)
    return unambiguous_loads(data.decode("utf-8-sig"), reject_constants=True)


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


def _inspect_task(project, task, tasks, inspected):
    dependencies = sorted(task["depends_on"])
    unresolved = [key for key in dependencies if inspected[key]["stage"] != "accepted"]
    unknown = any(value is None for value in task["inputs"].values())
    issues = [{"code": "unknown_input"}] if unknown else []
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
    rows = {}
    for key in order:
        rows[key] = _inspect_task(value["project"], tasks[key], tasks, rows)
    return {"schema_version": 1, "tasks": [rows[key] for key in sorted(rows)]}


class _PlanParser(argparse.ArgumentParser):
    def error(self, message):
        super().error("Invalid plan arguments; see plan --help.")


def plan_command(argv):
    parser = _PlanParser(prog="project_controller plan", allow_abbrev=False,
                         description="Inspect a local plan snapshot without executing or saving anything.")
    parser.add_argument("--file", metavar="PATH", required=True, action="append")
    args = parser.parse_args(argv)
    if len(args.file) != 1:
        parser.error("ambiguous plan path")
    try:
        report = inspect_plan(_read_plan(args.file[0]))
    except PlanError as error:
        print(f"project-controller: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print("project-controller: Invalid or unreadable local plan file.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    print(json.dumps(report, indent=2))
    return 0
