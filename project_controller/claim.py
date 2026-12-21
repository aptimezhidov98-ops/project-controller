"""Reserve or close one task slot in a shared, caller-owned local directory."""

import argparse
import json
import os
import stat
import sys
import tempfile
from pathlib import Path, PureWindowsPath

from . import claim_worktree
from .history_lock import history_lock
from .json_input import decode_local_json
from .local_file import is_windows_reserved, read_local_bytes, validate_local_path
from .task_plan import is_input_revision, is_task_id

_STATE_NAME = "claims-v1.json"
_TEMP_PREFIX = ".claims-v1-"
_MAX_BYTES = 256 * 1024
_MAX_RECORDS = 1024


def _is_reparse_point(info):
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _state_directory(raw):
    if not raw:
        raise ValueError("An explicit state directory is required.")
    validate_local_path(raw)
    if os.name == "nt":
        windows_path = PureWindowsPath(raw)
        parts = windows_path.parts[int(bool(windows_path.anchor)):]
        if (windows_path.drive and not windows_path.root) or any(
                part not in (".", "..") and
                (part.rstrip(" .") != part or ":" in part or is_windows_reserved(part))
                for part in parts):
            raise ValueError("Unsafe state directory.")
    path = Path(raw)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or _is_reparse_point(info):
        raise ValueError("Expected an existing state directory, not a link.")
    try:
        directory = path.resolve(strict=True)
    except RuntimeError as error:
        raise ValueError("Invalid state directory.") from error
    if any(part.casefold() == ".locks" for part in directory.parts):
        raise ValueError("The lock directory cannot store claims.")
    validate_local_path(str(directory))
    return directory


def _require_guarded_directory(directory: Path) -> None:
    info = directory.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_ino <= 0:
        raise ValueError("Guarded state directory identity is unavailable.")
    if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o022):
        raise ValueError("Expected a private owner-controlled state directory.")


def _regular_single_link(info):
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not _is_reparse_point(info)


def _check_lock_path(path):
    locks = path.parent / ".locks"
    for component in (locks, locks / f"{path.stem}.lock"):
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        if component == locks:
            safe = stat.S_ISDIR(info.st_mode) and not _is_reparse_point(info)
        else:
            safe = _regular_single_link(info) and info.st_size == 0
        if not safe:
            raise ValueError("Invalid claims lock path.")


def _record_count(claims, closed):
    return len(claims) + sum(len(attempts) for attempts in closed.values())


def _decode_claims(data):
    if not isinstance(data, dict) or type(data.get("schema_version")) is not int:
        raise ValueError("Invalid claims schema.")
    version = data["schema_version"]
    if version == 1 and data.keys() == {"schema_version", "claims"}:
        closed = {}
    elif version == 2 and data.keys() == {"schema_version", "claims", "closed"}:
        closed = data["closed"]
        if not isinstance(closed, dict) or not closed or any(
            not is_task_id(task) or not isinstance(attempts, dict) or not attempts
            or any(not is_task_id(attempt) or not is_input_revision(revision)
                   for attempt, revision in attempts.items())
            for task, attempts in closed.items()
        ):
            raise ValueError("Invalid closed claims registry.")
    else:
        raise ValueError("Invalid claims schema.")

    claims = data["claims"]
    if not isinstance(claims, dict) or any(
        not is_task_id(task) or not isinstance(reservation, dict)
        or reservation.keys() != {"input_revision", "attempt_id"}
        or not is_input_revision(reservation["input_revision"])
        or not is_task_id(reservation["attempt_id"])
        or reservation["attempt_id"] in closed.get(task, {})
        for task, reservation in claims.items()
    ):
        raise ValueError("Invalid active claims registry.")
    if _record_count(claims, closed) > _MAX_RECORDS:
        raise ValueError("Claims registry exceeds its record limit.")
    return claims, closed


def _read_claims(path, *, guarded=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {}, {}
    if not _regular_single_link(info):
        raise ValueError("Expected a regular claims file with a single link.")
    if os.name == "nt" and os.path.normcase(str(path.resolve(strict=True))) != os.path.normcase(str(path)):
        raise ValueError("Expected the canonical Windows claims file name.")
    data = decode_local_json(read_local_bytes(str(path), _MAX_BYTES), max_depth=16)
    if guarded:
        claims, closed = claim_worktree.decode_guarded(data)
        if _record_count(claims, closed) > _MAX_RECORDS:
            raise ValueError("Claims registry exceeds its record limit.")
        return claims, closed
    return _decode_claims(data)


def _write_claims(path, claims, closed, *, guarded=False):
    document = {"schema_version": 1, "claims": claims}
    if guarded or closed:
        document.update(schema_version=3 if guarded else 2, closed=closed)
    data = (json.dumps(document, sort_keys=True) + "\n").encode("utf-8")
    if _record_count(claims, closed) > _MAX_RECORDS or len(data) > _MAX_BYTES:
        raise ValueError("Claims registry exceeds its size limit.")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent,
                                         prefix=_TEMP_PREFIX, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _transition(claims, closed, task_id, reservation, *, closing):
    attempt_id = reservation["attempt_id"]
    revision = reservation["input_revision"]
    retired = closed.get(task_id, {}).get(attempt_id)
    expected = reservation if "worktree" in reservation else revision
    if retired is not None:
        # A late close replay never examines, much less removes, a newer claim.
        return "already_closed" if closing and expected == retired else "conflict"

    existing = claims.get(task_id)
    if closing:
        if existing != reservation:
            return "conflict"
        del claims[task_id]
        closed.setdefault(task_id, {})[attempt_id] = expected
        return "closed"
    if existing is not None:
        return "already_reserved" if existing == reservation else "conflict"
    if "worktree" in reservation and any(
            claim_worktree.overlaps(row["worktree"], reservation["worktree"]) for row in claims.values()):
        return "conflict"
    claims[task_id] = reservation
    return "reserved"


def _change_claim(path, task_id, reservation, *, closing, worktree=None):
    _check_lock_path(path)
    # Derive the lock from the fixed filename in a resolved project directory.
    # It covers the whole read/decide/publish sequence, including first use.
    with history_lock(path, create_parents=False):
        guarded = worktree is not None
        claims, closed = _read_claims(path, guarded=guarded)
        if guarded:
            reservation = {**reservation, "worktree": claim_worktree.capture_worktree(worktree)}
        status = _transition(claims, closed, task_id, reservation, closing=closing)
        if status in ("reserved", "closed"):
            if guarded:
                claim_worktree.ensure_current(worktree, reservation["worktree"])
            _write_claims(path, claims, closed, guarded=guarded)
        return status


def _inspect_claim(path, task_id, reservation, *, worktree=None):
    """Report one recorded identity from a read-only registry snapshot."""
    claims, closed = _read_claims(path, guarded=worktree is not None)
    if worktree is not None:
        reservation = {**reservation, "worktree": claim_worktree.capture_worktree(worktree)}
    retired = closed.get(task_id, {}).get(reservation["attempt_id"])
    if retired is not None:
        expected = reservation if worktree is not None else reservation["input_revision"]
        return "closed" if retired == expected else "conflict"
    active = claims.get(task_id)
    if active is not None:
        return "active" if active == reservation else "conflict"
    return "not_recorded"


def inspect_private_claim(directory: str, task: str, revision: str, attempt: str) -> tuple[str, str, str]:
    """Read an exact claim in a trusted, stable local registry without changing it."""
    if not (is_task_id(task) and is_input_revision(revision) and is_task_id(attempt)):
        raise ValueError("Invalid claim identity.")
    root = _state_directory(directory)
    before = root.stat()
    if os.name == "posix" and before.st_mode & 0o022:
        raise ValueError("Expected a private claim directory.")
    status = _inspect_claim(root / _STATE_NAME, task, {"input_revision": revision, "attempt_id": attempt})
    after = root.stat()
    if not os.path.samestat(before, after) or not before.st_ino:
        raise ValueError("Claim directory identity is unavailable or changed.")
    return os.path.normcase(str(root)), f"{before.st_dev}:{before.st_ino}", status


class _ClaimParser(argparse.ArgumentParser):
    def error(self, message):
        super().error("Invalid claim arguments; see claim --help.")


def _parse_claim_args(argv):
    parser = _ClaimParser(prog="project_controller claim", allow_abbrev=False,
                          description="Manage a local task slot without dispatching or executing work.")
    parser.add_argument("--state-dir", metavar="DIR", required=True, action="append")
    parser.add_argument("--task-id", metavar="TASK", required=True, action="append")
    parser.add_argument("--input-revision", metavar="SHA256", required=True, action="append")
    parser.add_argument("--attempt-id", metavar="ATTEMPT", required=True, action="append")
    parser.add_argument("--close", action="count", default=0,
                        help="close this exact reservation, without cancelling any execution")
    parser.add_argument("--confirm-stopped", action="count", default=0,
                        help="assert that the attempt has already stopped; requires --close")
    parser.add_argument("--inspect", action="count", default=0,
                        help="read a reservation snapshot without taking a lock or changing state")
    if any(arg.partition("=")[0] == "--worktree" for arg in argv):
        parser.add_argument("--worktree", metavar="PATH", action="append",
                            help="guard one physical Git working copy in a dedicated state directory")
    args = parser.parse_args(argv)
    if args.inspect > 1 or (args.inspect and (args.close or args.confirm_stopped)):
        parser.error("ambiguous inspection arguments")
    if args.close != args.confirm_stopped or args.close > 1:
        parser.error("close needs exactly one confirmation")
    if any(len(value) != 1 for value in (args.state_dir, args.task_id, args.input_revision, args.attempt_id)):
        parser.error("ambiguous claim arguments")
    task_id, revision, attempt_id = args.task_id[0], args.input_revision[0], args.attempt_id[0]
    if not (is_task_id(task_id) and is_input_revision(revision) and is_task_id(attempt_id)):
        parser.error("invalid claim identity")
    worktrees = getattr(args, "worktree", None)
    if worktrees is not None and len(worktrees) != 1:
        parser.error("ambiguous worktree")
    worktree = worktrees[0] if worktrees is not None else None
    return args, task_id, revision, attempt_id, worktree


def claim_command(argv):
    args, task_id, revision, attempt_id, worktree = _parse_claim_args(argv)
    reservation = {"input_revision": revision, "attempt_id": attempt_id}
    try:
        path = _state_directory(args.state_dir[0]) / _STATE_NAME
        if worktree is not None:
            _require_guarded_directory(path.parent)
        if args.inspect:
            status = _inspect_claim(path, task_id, reservation, worktree=worktree)
        else:
            status = _change_claim(path, task_id, reservation, closing=bool(args.close), worktree=worktree)
    except (OSError, ValueError):
        print("project-controller: Invalid, unavailable or unwritable local claims registry.",
              file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    report = {"schema_version": 1, "status": status, "authorization": "not_evaluated",
              "task_id": task_id, **reservation}
    if worktree is not None:
        report["mode"] = "worktree"
    print(json.dumps(report, indent=2))
    return 3 if status == "conflict" else 0
