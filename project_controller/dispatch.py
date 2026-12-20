"""Describe a single dispatch attempt using only the supplied local evidence."""

import argparse
import json
import sys

from .task_plan import is_input_revision, is_task_id, read_snapshot

_MAX_OBSERVATIONS = 128
_TARGET_FIELDS = ("task_id", "input_revision", "attempt_id")
_TARGET = set(_TARGET_FIELDS)
_EVENT = _TARGET | {"event_id", "kind"}
_RESULT_KINDS = ("result_received", "result_verified")
_KINDS = ("not_sent", "sent", "accepted", *_RESULT_KINDS)
_NEXT_ACTION = {
    "unknown": "reconcile_status",
    "not_sent": "prepare_dispatch",
    "sent": "check_receipt",
    "accepted": "check_progress",
    "result_received": "review_result",
    "result_verified": "record_verification",
}


def _valid_identity(row):
    return (is_task_id(row["task_id"]) and is_task_id(row["attempt_id"])
            and is_input_revision(row["input_revision"]))


def _validate_event(row):
    if not isinstance(row, dict) or row.get("kind") not in _KINDS:
        raise ValueError("Invalid dispatch event.")
    has_result = row["kind"] in _RESULT_KINDS
    expected = _EVENT | {"result_sha256"} if has_result else _EVENT
    if (row.keys() != expected or not _valid_identity(row) or not is_task_id(row["event_id"])
            or (has_result and not is_input_revision(row["result_sha256"]))):
        raise ValueError("Invalid dispatch event.")


def _classify(target, observations):
    # Event IDs identify events across attempts. Filtering out stale rows first
    # would hide a reused ID when just one of its conflicting rows is current.
    by_id: dict[str, dict[str, object]] = {}
    conflicts = set()
    current_ids = set()
    for row in observations:
        _validate_event(row)
        key = row["event_id"]
        if by_id.setdefault(key, row) != row:
            conflicts.add(key)
        if all(row[field] == target[field] for field in _TARGET):
            current_ids.add(key)

    if conflicts & current_ids:
        return "unknown", "conflicting_event_id"
    if not current_ids:
        return "unknown", "no_current_evidence"
    current = [by_id[key] for key in current_ids]
    kinds = {row["kind"] for row in current}
    if "not_sent" in kinds and len(kinds) > 1:
        return "unknown", "conflicting_dispatch_evidence"
    if len({row["result_sha256"] for row in current if row["kind"] in _RESULT_KINDS}) > 1:
        return "unknown", "conflicting_result_digest"
    if "result_verified" in kinds and "result_received" not in kinds:
        return "unknown", "missing_matching_result"
    # Direct evidence of a later stage doesn't require reconstructing missing
    # earlier events. Verification alone is the exception checked above.
    return next(kind for kind in reversed(_KINDS) if kind in kinds), "reported_observation"


def inspect_dispatch(document):
    if (not isinstance(document, dict) or document.keys() != {"schema_version", "target", "observations"}
            or type(document["schema_version"]) is not int or document["schema_version"] != 1):
        raise ValueError("Invalid dispatch snapshot.")
    target, rows = document["target"], document["observations"]
    if (not isinstance(target, dict) or target.keys() != _TARGET or not _valid_identity(target)
            or not isinstance(rows, list) or len(rows) > _MAX_OBSERVATIONS):
        raise ValueError("Invalid dispatch target or observations.")
    status, reason = _classify(target, rows)
    return {
        "schema_version": 1, "target": {field: target[field] for field in _TARGET_FIELDS},
        "status": status, "reason": reason,
        "next_action": _NEXT_ACTION[status], "evidence_source": "caller_supplied",
        "authorization": "not_evaluated",
    }


class _DispatchParser(argparse.ArgumentParser):
    def error(self, message):
        super().error("Invalid dispatch arguments; see dispatch --help.")


def dispatch_command(argv):
    parser = _DispatchParser(prog="project_controller dispatch", allow_abbrev=False,
                             description="Report local dispatch evidence without sending or executing tasks.")
    parser.add_argument("--file", metavar="SNAPSHOT", required=True, action="append")
    try:
        args = parser.parse_args(argv)
        if len(args.file) != 1:
            parser.error("ambiguous argument")
        report = inspect_dispatch(read_snapshot(args.file[0]))
        print(json.dumps(report, indent=2))
    except (OSError, ValueError):
        print("project-controller: Invalid or unreadable local dispatch input.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    return 0
