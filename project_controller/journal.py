"""Persist and reopen a simulated dispatch on a cooperating local filesystem."""

import argparse
import hashlib
import json
import os
import stat
import sys
import tempfile
from pathlib import Path, PureWindowsPath

from .dispatch import inspect_dispatch
from .history_lock import history_lock
from .json_input import decode_local_json
from .local_file import is_windows_reserved, read_local_bytes, validate_local_path
from .task_plan import inspect_plan, is_input_revision, is_task_id, read_snapshot

_PHASES = ("unknown", "sent", "accepted", "result_received")
_MAX_BYTES = 256 * 1024
_MAX_DEPTH = 64
_LOCK_KEY = "journal-v1"
_TEMP_PREFIX = ".journal-v1-"


def _simulated_snapshot(target, phase):
    events = []
    for kind in _PHASES[1:phase + 1]:
        event = {**target, "event_id": f"simulation-{kind}", "kind": kind}
        if kind == "result_received":
            fixture = json.dumps(["local-journal-v1", target], sort_keys=True).encode("ascii")
            event["result_sha256"] = hashlib.sha256(fixture).hexdigest()
        events.append(event)
    return {"schema_version": 1, "target": target, "observations": events}


def _inspect_journal(document):
    if (not isinstance(document, dict)
            or document.keys() != {"schema_version", "evidence_source", "snapshot"}
            or type(document["schema_version"]) is not int or document["schema_version"] != 1
            or document["evidence_source"] != "simulated"):
        raise ValueError("Invalid simulation journal.")
    snapshot = document["snapshot"]
    report = inspect_dispatch(snapshot)
    phase = len(snapshot["observations"])
    # The disk format has no status/authority fields. A writable journal must
    # reproduce an exact prefix of this simulator, not just classify as valid.
    if phase >= len(_PHASES) or snapshot != _simulated_snapshot(report["target"], phase):
        raise ValueError("Invalid simulation history.")
    return {**report, "evidence_source": "simulated"}, phase


def _journal_path(raw):
    validate_local_path(raw)
    is_windows = os.name == "nt"
    raw_leaf = (raw.replace("\\", "/") if is_windows else raw).rsplit("/", 1)[-1]
    if raw_leaf in ("", ".", "..") or raw_leaf.casefold().startswith(_TEMP_PREFIX):
        raise ValueError("Expected a journal file name.")
    if is_windows:
        windows_path = PureWindowsPath(raw)
        parts = windows_path.parts[int(bool(windows_path.anchor)):]
        if (windows_path.drive and not windows_path.root) or any(
                part not in (".", "..") and
                (part.rstrip(" .") != part or ":" in part or is_windows_reserved(part))
                for part in parts):
            raise ValueError("Unsafe journal path.")
    path = Path(raw)
    try:
        parent = path.parent.resolve(strict=True)
    except RuntimeError as error:
        raise ValueError("Invalid journal directory.") from error
    if not parent.is_dir():
        raise ValueError("Expected an existing journal directory.")
    path = parent / path.name
    if any(part.casefold() == ".locks" for part in path.parts):
        raise ValueError("The lock directory is not a journal destination.")
    validate_local_path(str(path))
    return path


def _is_reparse_point(info):
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _check_lock_path(directory):
    if os.name == "nt":
        lock_directory = directory / ".locks"
        for component in (lock_directory, lock_directory / f"{_LOCK_KEY}.lock"):
            try:
                info = component.lstat()
            except FileNotFoundError:
                continue
            if _is_reparse_point(info):
                raise ValueError("Invalid journal lock path.")


def _read_journal(path, *, allow_missing=False, expected_sha256=None):
    try:
        info = path.lstat()
    except FileNotFoundError:
        if allow_missing:
            return None
        raise
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or _is_reparse_point(info):
        raise ValueError("Expected a regular journal file with a single link.")
    if os.name == "nt" and os.path.normcase(str(path.resolve(strict=True))) != os.path.normcase(str(path)):
        raise ValueError("Expected the canonical Windows journal file name.")
    raw = read_local_bytes(str(path), _MAX_BYTES, expected_sha256=expected_sha256)
    return _inspect_journal(decode_local_json(raw, max_depth=_MAX_DEPTH))


def read_journal_observation(path: str, *, expected_sha256: str) -> dict:
    """One read-only pinned observation of an existing simulation, never a lock or advance."""
    if not is_input_revision(expected_sha256):
        raise ValueError("Invalid journal pin.")
    report, _ = _read_journal(_journal_path(path), expected_sha256=expected_sha256)
    return report


def _write_journal(path, data):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent,
                                         prefix=_TEMP_PREFIX, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _simulate(path, target, phase):
    document = {"schema_version": 1, "evidence_source": "simulated",
                "snapshot": _simulated_snapshot(target, phase)}
    report, _ = _inspect_journal(document)
    encoded = (json.dumps(document, indent=2) + "\n").encode("utf-8")
    if len(encoded) > _MAX_BYTES:
        raise ValueError("Simulation exceeds the journal limit.")

    def previous():
        existing = _read_journal(path, allow_missing=True)
        if existing is not None and existing[0]["target"] != report["target"]:
            raise ValueError("Simulation target does not match the journal.")
        return existing

    # Check before creating the sidecar, then validate again under the lock.
    # All journal filenames in one resolved directory intentionally share a
    # lock, so filename aliases cannot bypass serialization.
    previous()
    _check_lock_path(path.parent)
    with history_lock(path.parent / _LOCK_KEY, create_parents=False):
        existing = previous()
        if existing is not None and existing[1] >= phase:
            return existing[0]
        _write_journal(path, encoded)
        return report


def _alignment(target, planned, expected_attempt):
    if target["attempt_id"] != expected_attempt:
        return {"status": "stale", "reason": "attempt_mismatch"}
    if planned is None:
        return {"status": "unverified", "reason": "task_not_in_plan"}
    if planned["input_revision"] is None:
        return {"status": "unverified", "reason": "input_revision_unavailable"}
    if target["input_revision"] != planned["input_revision"]:
        return {"status": "stale", "reason": "input_revision_mismatch"}
    return {"status": "match", "reason": None}


def _inspect_journal_plan(report, document, expected_attempt):
    plan = inspect_plan(document)
    rows = plan["tasks"]
    target = report["target"]
    focus = next((row for row in rows if row["id"] == target["task_id"]), None)
    unassigned_roots = {task["id"] for task in document["tasks"]
                        if not task["depends_on"] and "assignment_id" not in task}
    return {
        "schema_version": 1,
        "journal": {field: value for field, value in report.items() if field != "next_action"},
        "alignment": _alignment(target, focus, expected_attempt),
        "plan": plan,
        "preparation_candidates": [row["id"] for row in rows
                                   if row["stage"] == "ready" and row["id"] != target["task_id"]
                                   and row["id"] in unassigned_roots],
    }


class _JournalParser(argparse.ArgumentParser):
    def error(self, message):
        super().error("Invalid journal arguments; see journal --help.")


def journal_command(argv):
    parser = _JournalParser(prog="project_controller journal", allow_abbrev=False,
                            description="Open or advance one local simulation; no real task is sent or run.")
    parser.add_argument("--file", metavar="PATH", required=True, action="append")
    parser.add_argument("--task-id", metavar="TASK", action="append")
    parser.add_argument("--input-revision", metavar="SHA256", action="append")
    parser.add_argument("--attempt-id", metavar="ATTEMPT", action="append")
    parser.add_argument("--through", choices=_PHASES, action="append")
    parser.add_argument("--plan", metavar="PLAN", action="append",
                        help="read a local plan alongside the simulation")
    parser.add_argument("--expect-attempt", metavar="ATTEMPT", action="append",
                        help="expected attempt ID from outside the journal (requires --plan)")
    try:
        args = parser.parse_args(argv)
        write_options = (args.task_id, args.input_revision, args.attempt_id, args.through)
        if len(args.file) != 1 or (any(write_options) and not all(
                value is not None and len(value) == 1 for value in write_options)):
            parser.error("ambiguous or incomplete journal arguments")
        check_options = (args.plan, args.expect_attempt)
        if any(check_options) and (any(write_options) or not all(
                value is not None and len(value) == 1 for value in check_options)):
            parser.error("ambiguous or incomplete journal check arguments")
        if args.expect_attempt is not None and not is_task_id(args.expect_attempt[0]):
            parser.error("invalid expected attempt")
        path = _journal_path(args.file[0])
        if args.through is None:
            report, _ = _read_journal(path)
            if args.plan is not None:
                report = _inspect_journal_plan(report, read_snapshot(args.plan[0]), args.expect_attempt[0])
        else:
            target = {"task_id": args.task_id[0], "input_revision": args.input_revision[0],
                      "attempt_id": args.attempt_id[0]}
            report = _simulate(path, target, _PHASES.index(args.through[0]))
        print(json.dumps(report, indent=2))
    except (OSError, ValueError):
        print("project-controller: Invalid, unavailable or unwritable local simulation journal.",
              file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    return 0
