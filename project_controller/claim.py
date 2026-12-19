"""Atomically reserve one task in a shared, caller-owned local directory."""

import argparse
import json
import os
import stat
import sys
import tempfile
from pathlib import Path, PureWindowsPath

from .history_lock import history_lock
from .json_input import decode_local_json
from .local_file import _read_local_bytes, _validate_local_path
from .plan import _SHA256, _identifier, _matches

_STATE_NAME = "claims-v1.json"
_TEMP_PREFIX = ".claims-v1-"
_MAX_BYTES = 256 * 1024
_MAX_CLAIMS = 1024


def _is_reparse_point(info):
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _state_directory(raw):
    if not raw:
        raise ValueError("An explicit state directory is required.")
    _validate_local_path(raw)
    if os.name == "nt":
        windows_path = PureWindowsPath(raw)
        parts = windows_path.parts[int(bool(windows_path.anchor)):]
        if (windows_path.drive and not windows_path.root) or any(
                part not in (".", "..") and
                (part.rstrip(" .") != part or ":" in part or PureWindowsPath(part).is_reserved())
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
    _validate_local_path(str(directory))
    return directory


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


def _read_claims(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {}
    if not _regular_single_link(info):
        raise ValueError("Expected a regular claims file with a single link.")
    if os.name == "nt" and os.path.normcase(str(path.resolve(strict=True))) != os.path.normcase(str(path)):
        raise ValueError("Expected the canonical Windows claims file name.")
    data = decode_local_json(_read_local_bytes(str(path), _MAX_BYTES), max_depth=16)
    if (not isinstance(data, dict) or data.keys() != {"schema_version", "claims"}
            or type(data["schema_version"]) is not int or data["schema_version"] != 1):
        raise ValueError("Invalid claims schema.")
    claims = data["claims"]
    if not isinstance(claims, dict) or len(claims) > _MAX_CLAIMS or any(
        not _identifier(task) or not isinstance(reservation, dict)
        or reservation.keys() != {"input_revision", "attempt_id"}
        or not _matches(_SHA256, reservation["input_revision"])
        or not _identifier(reservation["attempt_id"])
        for task, reservation in claims.items()
    ):
        raise ValueError("Invalid claims registry.")
    return claims


def _write_claims(path, claims):
    data = (json.dumps({"schema_version": 1, "claims": claims}, sort_keys=True) + "\n").encode("utf-8")
    if len(claims) > _MAX_CLAIMS or len(data) > _MAX_BYTES:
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


def _reserve(path, task_id, reservation):
    _check_lock_path(path)
    # Derive the lock from the fixed filename in a resolved project directory.
    # It covers the whole read/decide/publish sequence, including first use.
    with history_lock(path, create_parents=False):
        claims = _read_claims(path)
        existing = claims.get(task_id)
        if existing is not None:
            return "already_reserved" if existing == reservation else "conflict"
        claims[task_id] = reservation
        _write_claims(path, claims)
        return "reserved"


class _ClaimParser(argparse.ArgumentParser):
    def error(self, message):
        super().error("Invalid claim arguments; see claim --help.")


def claim_command(argv):
    parser = _ClaimParser(prog="project_controller claim", allow_abbrev=False,
                          description="Reserve one local task slot without dispatching or executing work.")
    parser.add_argument("--state-dir", metavar="DIR", required=True, action="append")
    parser.add_argument("--task-id", metavar="TASK", required=True, action="append")
    parser.add_argument("--input-revision", metavar="SHA256", required=True, action="append")
    parser.add_argument("--attempt-id", metavar="ATTEMPT", required=True, action="append")
    args = parser.parse_args(argv)
    if any(len(value) != 1 for value in vars(args).values()):
        parser.error("ambiguous claim arguments")
    task_id, revision, attempt_id = args.task_id[0], args.input_revision[0], args.attempt_id[0]
    if not (_identifier(task_id) and _matches(_SHA256, revision) and _identifier(attempt_id)):
        parser.error("invalid claim identity")
    reservation = {"input_revision": revision, "attempt_id": attempt_id}
    try:
        directory = _state_directory(args.state_dir[0])
        status = _reserve(directory / _STATE_NAME, task_id, reservation)
    except (OSError, ValueError):
        print("project-controller: Invalid, unavailable or unwritable local claims registry.",
              file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("project-controller: interrupted", file=sys.stderr)
        return 130
    report = {"schema_version": 1, "status": status, "authorization": "not_evaluated",
              "task_id": task_id, **reservation}
    print(json.dumps(report, indent=2))
    return 3 if status == "conflict" else 0
