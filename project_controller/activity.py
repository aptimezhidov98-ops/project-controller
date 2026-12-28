"""Report what a local snapshot says about each task at a caller-selected time."""

import argparse
import json
import sys

from .task_plan import MAX_ENTRIES, MAX_TASKS, is_task_id, read_snapshot

_MAX_EPOCH = 253402300799
_FRESH_SECONDS = 300
_STATUS_KINDS = ("active", "waiting_ci", "waiting_approval", "inactive")
_ALL_KINDS = (*_STATUS_KINDS, "assigned", "scheduled")


def _epoch(value):
    return type(value) is int and 0 <= value <= _MAX_EPOCH


def parse_activity_time(text: str) -> int:
    if not text.isascii() or not text.isdecimal():
        raise ValueError("Expected unsigned decimal seconds.")
    digits = text.lstrip("0") or "0"
    if len(digits) > len(str(_MAX_EPOCH)) or int(digits) > _MAX_EPOCH:
        raise ValueError("Timestamp out of range.")
    return int(digits)


def _fields(value, expected):
    return isinstance(value, dict) and value.keys() == expected


def _validate_task(task):
    if (not _fields(task, {"id", "revision", "observations"})
            or not is_task_id(task["id"]) or not is_task_id(task["revision"])
            or not isinstance(task["observations"], list) or len(task["observations"]) > MAX_ENTRIES):
        raise ValueError("Invalid activity task.")
    for row in task["observations"]:
        if (not _fields(row, {"kind", "revision", "at"})
                or row["kind"] not in _ALL_KINDS or not is_task_id(row["revision"])
                or not _epoch(row["at"])):
            raise ValueError("Invalid activity observation.")


def _status(task, as_of):
    evidence = [row for row in task["observations"]
                if row["revision"] == task["revision"] and row["kind"] in _STATUS_KINDS]
    if not evidence:
        return "unknown", "no_status_evidence"
    latest = max(row["at"] for row in evidence)
    if latest > as_of:
        return "unknown", "future_observation"
    if as_of - latest > _FRESH_SECONDS:
        return "unknown", "stale_observation"
    kinds = {row["kind"] for row in evidence if row["at"] == latest}
    if len(kinds) != 1:
        return "unknown", "conflicting_observation"
    kind = kinds.pop()
    if kind == "inactive":
        return "unknown", "inactive_observed"
    return kind, None


def inspect_activity(document, as_of):
    if (not _fields(document, {"schema_version", "project", "tasks"})
            or type(document["schema_version"]) is not int or document["schema_version"] != 1
            or not is_task_id(document["project"]) or not isinstance(document["tasks"], list)
            or len(document["tasks"]) > MAX_TASKS or not _epoch(as_of)):
        raise ValueError("Invalid activity snapshot or reference time.")
    rows = {}
    for task in document["tasks"]:
        _validate_task(task)
        key = task["id"]
        if key in rows:
            raise ValueError("Duplicate activity task ID.")
        status, reason = _status(task, as_of)
        rows[key] = {"id": key, "status": status, "reason": reason}
    return {
        "schema_version": 1,
        "as_of": as_of,
        "evidence_source": "caller_supplied",
        "tasks": [rows[key] for key in sorted(rows)],
    }


class _ActivityParser(argparse.ArgumentParser):
    def error(self, message):
        super().error("Invalid activity arguments; see activity --help.")


def activity_command(argv):
    parser = _ActivityParser(prog="project_controller activity", allow_abbrev=False,
                             description="Report observed local task activity without running any task.")
    parser.add_argument("--file", metavar="SNAPSHOT", required=True, action="append")
    parser.add_argument("--as-of", metavar="UNIX_SECONDS", type=parse_activity_time,
                        required=True, action="append")
    try:
        args = parser.parse_args(argv)
        if len(args.file) != 1 or len(args.as_of) != 1:
            parser.error("ambiguous argument")
        report = inspect_activity(read_snapshot(args.file[0]), args.as_of[0])
        print(json.dumps(report, indent=2))
    except (OSError, ValueError):
        print("project-controller: Invalid or unreadable local activity input.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    return 0
