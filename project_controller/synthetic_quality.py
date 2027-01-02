"""One fixed synthetic quality rehearsal, not a user-source runner or acceptance."""

import argparse
import base64
import binascii
import hashlib
import json
import os
import re
import stat
import sys
import zlib
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from uuid import uuid4

from .git_change_inventory import _environment, exact_oid, git_blob_digest
from .handoff import looks_sensitive
from .json_input import decode_local_json
from .lesson_git_scope import confirm_state_ancestry
from .lessons import _private_access, _read_private
from .local_checks import LocalQualityBinding
from .project_plan_save import PublicationUnconfirmed, publish_plan_bytes
from .project_plan_view import (
    BoundPlanBytes,
    FileStamp,
    confirm_bound_file,
    read_bound_file,
    require_project_available,
)
from .synthetic_process import ProcessObservation, _run_fixed, supported
from .task_plan import is_input_revision, is_task_id
from .workspace_store import DirectoryBinding, bind_local_directory

_PROFILE = "synthetic_fixture/v1"
_REQUEST = "synthetic_quality_request/v1"
_START = "synthetic_quality_started/v1"
_TERMINAL = "synthetic_quality_terminal/v1"
_RECORD_LIMIT = 16 * 1024
_FILE_LIMIT = 4096
_OUTPUT_LIMIT = 4096
_TIMEOUT_MS = 5000
_CODE = Path(__file__).resolve().parents[1]
_SYSTEM_GIT = Path("/usr/bin/git")
_INPUT = b'{"values":[2,3,5]}\n'
_WORKER = '''import json, os, stat, sys
steps = []
try:
    with os.fdopen(os.open("fixture.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        raw = stream.read(65) if stat.S_ISREG(os.fstat(stream.fileno()).st_mode) else b""
    value = json.loads(raw) if raw == b'{"values":[2,3,5]}\\n' else None
except (OSError, ValueError):
    value = None
steps.append({"id":"read_fixture", "status":"passed" if value is not None else "failed"})
valid = value is not None and sum(value["values"]) == 10
steps.append({"id":"sum_values", "status":"passed" if valid else "failed" if value is not None else "not_observed"})
print(json.dumps({"steps":steps}, separators=(",", ":")), flush=True)
sys.exit(0 if valid else 1)
'''


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _bytes(value: dict) -> bytes:
    return (json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True) + "\n").encode("ascii")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _shape(value: object, fields: set[str]) -> dict:
    if type(value) is not dict or set(value) != fields:
        raise ValueError("Invalid synthetic record.")
    return value


def _stamp_time(value: object) -> None:
    if not isinstance(value, str) or len(value) != 25 or not value.endswith("+00:00"):
        raise ValueError("Invalid record time.")
    if datetime.fromisoformat(value).isoformat(timespec="seconds") != value:
        raise ValueError("Invalid record time.")


def _limits() -> dict[str, int]:
    return {"output_bytes": _OUTPUT_LIMIT, "worker_timeout_ms": _TIMEOUT_MS}


def _revision() -> str:
    return _sha(_bytes({"profile": _PROFILE, "input_sha256": _sha(_INPUT), "worker_sha256": _sha(_WORKER.encode())}))


def _blob() -> str:
    return git_blob_digest(_INPUT).hex()


def _tree() -> str:
    data = b"100644 fixture.json\0" + bytes.fromhex(_blob())
    return hashlib.sha1(f"tree {len(data)}\0".encode("ascii") + data, usedforsecurity=False).hexdigest()


def _paths(binding: LocalQualityBinding) -> tuple[str, ...]:
    return ("fixture.json", ".git/HEAD", ".git/refs/heads/fixture", ".git/config", *(
        f".git/objects/{oid[:2]}/{oid[2:]}" for oid in (binding.commit, binding.tree, _blob())))


def _private(directory: DirectoryBinding) -> None:
    with _private_access(directory):
        confirm_state_ancestry(directory)


def _new_child(parent: DirectoryBinding, name: str) -> DirectoryBinding:
    with _private_access(parent) as fd:
        if fd is None:
            raise ValueError("Unsupported containment.")
        os.mkdir(name, 0o700, dir_fd=fd)
        child = bind_local_directory(str(Path(parent.path) / name))
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if (child.device != parent.device or not stat.S_ISDIR(info.st_mode)
                or (str(info.st_dev), str(info.st_ino)) != (child.device, child.inode)):
            raise ValueError("Unconfirmed child directory.")
        # A new directory entry must be synchronized in its own parent.
        os.fsync(fd)
        require_project_available(parent)
    with _private_access(child):
        pass
    return child


def _new_root(path: str) -> DirectoryBinding:
    target = Path(path)
    if (not target.is_absolute() or ".." in target.parts or not is_task_id(target.name)
            or target.is_relative_to(_CODE) or _CODE.is_relative_to(target)):
        raise ValueError("Choose a new private synthetic path outside the application.")
    parent = bind_local_directory(str(target.parent))
    _private(parent)
    root = _new_child(parent, target.name)
    _private(root)
    return root


def _env(home: DirectoryBinding) -> dict[str, str]:
    # No inherited provider credentials, Python startup paths, Git config or user HOME.
    return {"HOME": home.path, "XDG_CONFIG_HOME": home.path, "TMPDIR": home.path, "TMP": home.path,
            "TEMP": home.path, "PATH": os.defpath, "LANG": "C", "LC_ALL": "C"}


def _git(executable: str, source: DirectoryBinding, home: DirectoryBinding, *args: str) -> bytes:
    env = {**_env(home), **{key: value for key, value in _environment().items() if key.startswith("GIT_")}}
    with _private_access(source) as fd:
        if fd is None:
            raise ValueError("Unsupported containment.")
        observed = _run_fixed([executable, "--no-pager", "-c", "protocol.allow=never", "-c", "core.fsmonitor=false",
                               "-c", f"core.hooksPath={os.devnull}", "-c", "core.autocrlf=false", "-c", "commit.gpgSign=false",
                               "-c", "user.name=Synthetic fixture", "-c", "user.email=fixture@example.test", *args],
                              fd, env, limit=_FILE_LIMIT, timeout=10)
        require_project_available(source)
    if observed.reason != "exited" or observed.exit_code != 0 or observed.cleanup != "confirmed":
        raise ValueError("Synthetic Git preparation unconfirmed.")
    return observed.data


def _installed_git() -> str:
    # This Linux-only fixture trusts the fixed OS installation, not caller PATH
    # (nor a symlink redirecting that path to an unrelated executable).
    if (_SYSTEM_GIT.is_symlink() or _SYSTEM_GIT.resolve(strict=True) != _SYSTEM_GIT
            or _SYSTEM_GIT.is_relative_to(_CODE) or not _SYSTEM_GIT.is_file() or not os.access(_SYSTEM_GIT, os.X_OK)):
        raise ValueError("Fixed system Git installation unavailable.")
    return str(_SYSTEM_GIT)


def _seed(source: DirectoryBinding, home: DirectoryBinding, project: str) -> LocalQualityBinding:
    executable = _installed_git()
    with _private_access(source) as fd:
        if fd is None:
            raise ValueError("Unsupported containment.")
        with os.fdopen(os.open("fixture.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                               0o600, dir_fd=fd), "wb") as stream:
            stream.write(_INPUT)
            stream.flush()
            os.fsync(stream.fileno())
    _git(executable, source, home, "init", "-q", "--template=", "--object-format=sha1", "-b", "fixture")
    _git(executable, source, home, "add", "--", "fixture.json")
    _git(executable, source, home, "commit", "--no-gpg-sign", "-qm", "Synthetic quality input")
    commit = _git(executable, source, home, "rev-parse", "--verify", "HEAD").strip().decode("ascii")
    tree = _git(executable, source, home, "rev-parse", "--verify", "HEAD^{tree}").strip().decode("ascii")
    if (not exact_oid(commit) or tree != _tree()
            or _git(executable, source, home, "cat-file", "blob", _blob()) != _INPUT):
        raise ValueError("Synthetic Git identity unconfirmed.")
    return LocalQualityBinding(project, commit, tree, _revision())



def _confirm_object(observed: dict[str, BoundPlanBytes], oid: str, kind: bytes) -> bytes:
    # Only the three tiny loose objects created for this synthetic fixture.
    raw = observed[f".git/objects/{oid[:2]}/{oid[2:]}"].data
    decoder = zlib.decompressobj()
    try:
        data = decoder.decompress(raw, _FILE_LIMIT + 1)
    except zlib.error as error:
        raise ValueError("Corrupt synthetic Git object.") from error
    header, separator, body = data.partition(b"\0")
    if (not decoder.eof or decoder.unused_data or decoder.unconsumed_tail or len(data) > _FILE_LIMIT or not separator
            or header != kind + b" " + str(len(body)).encode("ascii")
            or hashlib.sha1(data, usedforsecurity=False).hexdigest() != oid):
        raise ValueError("Synthetic object identity mismatch.")
    return body


def _observe_source(source: DirectoryBinding, home: DirectoryBinding, binding: LocalQualityBinding) -> dict:
    # The fixture contains one known data file. After seeding, compare only its
    # fixed bytes and the already named Git identity objects; never run new Git
    # commands on a changed checkout or discover executable code.
    with _private_access(home):
        pass
    with _private_access(source) as fd:
        if fd is None:
            raise ValueError("Unsupported containment.")
        with os.scandir(fd) as entries:
            names = set()
            for entry in entries:
                if entry.name not in {"fixture.json", ".git"}:
                    raise ValueError("Unexpected fixture entry.")
                names.add(entry.name)
        if names != {"fixture.json", ".git"}:
            raise ValueError("Incomplete fixture.")
    observed = {name: read_bound_file(source, str(Path(source.path) / name), _FILE_LIMIT) for name in _paths(binding)}
    if (observed["fixture.json"].data != _INPUT or observed[".git/HEAD"].data != b"ref: refs/heads/fixture\n"
            or observed[".git/refs/heads/fixture"].data != (binding.commit + "\n").encode("ascii")):
        raise ValueError("Fixture input or revision changed.")
    if (_confirm_object(observed, _blob(), b"blob") != _INPUT
            or _confirm_object(observed, binding.tree, b"tree") != b"100644 fixture.json\0" + bytes.fromhex(_blob())
            or not _confirm_object(observed, binding.commit, b"commit").startswith(b"tree " + binding.tree.encode("ascii") + b"\n")):
        raise ValueError("Synthetic Git contents changed.")
    for name, value in observed.items():
        confirm_bound_file(source, str(Path(source.path) / name), value.stamp)
    return {name: {"sha256": value.digest, "stamp": asdict(value.stamp)} for name, value in observed.items()}


def _interpreter(root: DirectoryBinding) -> Path:
    path = Path(sys.executable).resolve(strict=True)
    if not path.is_file() or path.is_relative_to(Path(root.path)) or path.is_relative_to(_CODE):
        raise ValueError("Installed interpreter unconfirmed.")
    return path


def _publish(root: DirectoryBinding, name: str, data: bytes, current, *, before_publish=None) -> BoundPlanBytes:
    if len(data) > _RECORD_LIMIT:
        raise ValueError("Synthetic record too large.")

    def reopen() -> BoundPlanBytes:
        # The existing publication helper fsyncs file data before its consuming
        # no-replace move. Synchronize the pinned containing directory AFTER
        # that move, within its PublicationUnconfirmed error boundary.
        with _private_access(root) as fd:
            if fd is None:
                raise ValueError("Unsupported containment.")
            os.fsync(fd)
            return _read_private(root, name, _RECORD_LIMIT)

    return publish_plan_bytes(root, str(Path(root.path) / name), data, current=current,
                              reopen=reopen, max_bytes=_RECORD_LIMIT, consume=True, before_publish=before_publish)


def _view(reason: str, **fields) -> dict[str, object]:
    return {"kind": "synthetic_quality_observation/v1", "profile": _PROFILE,
            "status": "fixture_incomplete", "reason": reason, "execution": "not_observed", "record_directory_sync": "not_evaluated",
            "controller_quality": "not_evaluated", "github_parity": "not_evaluated", "attestation": "not_attested",
            "acceptance": "not_evaluated", "authorization": "not_evaluated", **fields}


def prepare(path: str, project: str) -> tuple[dict[str, object], int]:
    if not supported():
        return _view("unsupported_containment"), 4
    try:
        if not is_task_id(project) or looks_sensitive(project):
            raise ValueError("Invalid project label.")
        root = _new_root(path)
        source, home = _new_child(root, "fixture"), _new_child(root, "home")
        binding = _seed(source, home, project)
        pins = _observe_source(source, home, binding)
        run_id = uuid4().hex
        request = {"kind": _REQUEST, "profile": _PROFILE, "run_id": run_id, "binding": asdict(binding),
                   "root": asdict(root), "source": asdict(source), "home": asdict(home), "pins": pins,
                   "worker_sha256": _sha(_WORKER.encode()), "limits": _limits(), "created_at": _now()}
        data = _bytes(request)

        def current() -> None:
            _private(root)
            if _observe_source(source, home, binding) != pins:
                raise ValueError("Fixture source changed.")

        try:
            _publish(root, "request.json", data, current)
        except PublicationUnconfirmed:
            return _view("request_publication_unconfirmed", binding=asdict(binding), run_id=run_id,
                         request_sha256=_sha(data), record_directory_sync="unconfirmed"), 4
        return _view("request_published", status="fixture_prepared", binding=asdict(binding), run_id=run_id,
                     request_sha256=_sha(data), current_source="matched", record_directory_sync="confirmed"), 0
    except (OSError, ValueError, UnicodeError):
        return _view("request_unconfirmed"), 4
    except KeyboardInterrupt:
        return _view("request_interrupted"), 130


@dataclass(frozen=True)
class Selection:
    path: str
    binding: LocalQualityBinding
    run_id: str
    request_sha256: str

    def __post_init__(self) -> None:
        if (not isinstance(self.run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", self.run_id)
                or not is_input_revision(self.request_sha256)):
            raise ValueError("Expected run identity and request pin.")


@dataclass(frozen=True)
class _Request:
    selected: Selection
    root: DirectoryBinding
    source: DirectoryBinding
    home: DirectoryBinding
    pins: dict
    observed: BoundPlanBytes

    def confirm(self) -> None:
        _private(self.root)
        if _read_private(self.root, "request.json", _RECORD_LIMIT) != self.observed:
            raise ValueError("Request changed.")

    def current(self) -> None:
        self.confirm()
        if _observe_source(self.source, self.home, self.selected.binding) != self.pins:
            raise ValueError("Fixture source changed.")
        self.confirm()

    def is_current(self) -> bool:
        try:
            self.current()
            return True
        except (OSError, ValueError):
            return False


def _directory(value: object, expected: Path) -> DirectoryBinding:
    row = _shape(value, {"path", "device", "inode"})
    if (row["path"] != str(expected) or not all(isinstance(row[key], str) and re.fullmatch(r"0|[1-9][0-9]{0,31}", row[key])
            for key in ("device", "inode")) or row["inode"] == "0"):
        raise ValueError("Invalid physical directory binding.")
    return DirectoryBinding(**row)


def _validate_pins(value: object, source: DirectoryBinding, names: tuple[str, ...]) -> dict:
    pins = _shape(value, set(names))
    for entry in pins.values():
        pin = _shape(entry, {"sha256", "stamp"})
        stamp = _shape(pin["stamp"], set(FileStamp.__annotations__))
        if (not is_input_revision(pin["sha256"]) or not all(type(v) is int and v >= 0 for v in stamp.values())
                or str(stamp["device"]) != source.device or not stamp["inode"] or stamp["size"] > _FILE_LIMIT):
            raise ValueError("Invalid fixture source pins.")
    return pins


def _load(selected: Selection) -> _Request:
    root = bind_local_directory(selected.path)
    _private(root)
    observed = _read_private(root, "request.json", _RECORD_LIMIT)
    if observed.digest != selected.request_sha256:
        raise ValueError("Request pin mismatch.")
    row = _shape(decode_local_json(observed.data, max_depth=5), {"kind", "profile", "run_id", "binding", "root", "source",
                 "home", "pins", "worker_sha256", "limits", "created_at"})
    if (row["kind"] != _REQUEST or row["profile"] != _PROFILE or row["run_id"] != selected.run_id
            or row["binding"] != asdict(selected.binding) or row["root"] != asdict(root)
            or row["worker_sha256"] != _sha(_WORKER.encode()) or row["limits"] != _limits()
            or selected.binding.tree != _tree() or selected.binding.input_revision != _revision()):
        raise ValueError("Request belongs to a different run, profile or physical root.")
    _stamp_time(row["created_at"])
    source = _directory(row["source"], Path(root.path) / "fixture")
    home = _directory(row["home"], Path(root.path) / "home")
    pins = _validate_pins(row["pins"], source, _paths(selected.binding))
    return _Request(selected, root, source, home, pins, observed)


def _fields(ctx: _Request) -> dict[str, object]:
    return {"binding": asdict(ctx.selected.binding), "run_id": ctx.selected.run_id,
            "request_sha256": ctx.selected.request_sha256}


def _exists(root: DirectoryBinding, name: str) -> bool:
    with _private_access(root) as fd:
        if fd is None:
            raise ValueError("Unsupported containment.")
        try:
            os.lstat(name, dir_fd=fd)
        except FileNotFoundError:
            return False
        return True


def _start_document(ctx: _Request) -> bytes:
    return _bytes({"kind": _START, "profile": _PROFILE, "run_id": ctx.selected.run_id,
                   "request_sha256": ctx.selected.request_sha256, "request_stamp": asdict(ctx.observed.stamp),
                   "started_at": _now()})


def _steps(data: bytes) -> list[dict]:
    try:
        value = _shape(decode_local_json(data, max_depth=3), {"steps"})["steps"]
        if not isinstance(value, list) or len(value) != 2:
            return []
        first, second = (_shape(item, {"id", "status"}) for item in value)
        if (first["id"] != "read_fixture" or second["id"] != "sum_values"
                or (first["status"], second["status"]) not in (("passed", "passed"), ("passed", "failed"),
                                                              ("failed", "not_observed"))):
            return []
        return value
    except (OSError, ValueError):
        return []


def _outcome(process: ProcessObservation, source_matched: bool) -> tuple[str, str, list[dict]]:
    if process.cleanup == "unconfirmed":
        return "fixture_incomplete", "cleanup_unconfirmed", []
    if not source_matched:
        return "fixture_incomplete", "source_changed", []
    if process.reason != "exited":
        return "fixture_incomplete", process.reason, []
    steps = _steps(process.data)
    if process.cleanup == "confirmed" and steps:
        if process.exit_code == 0 and all(item["status"] == "passed" for item in steps):
            return "fixture_completed", "completed", steps
        if process.exit_code == 1 and any(item["status"] == "failed" for item in steps):
            return "fixture_failed", "fixture_assertion_failed", steps
    return "fixture_incomplete", "unexpected_result", []


def _terminal(ctx: _Request, start: BoundPlanBytes, process: ProcessObservation, source_matched: bool) -> dict:
    status, reason, steps = _outcome(process, source_matched)
    return {"kind": _TERMINAL, "profile": _PROFILE, "run_id": ctx.selected.run_id, "request_sha256": ctx.selected.request_sha256,
            "start_sha256": start.digest, "start_stamp": asdict(start.stamp), "finished_at": _now(), "source_at_check": "matched" if source_matched else "historical",
            "status": status, "reason": reason, "steps": steps, "process": {"output_b64": base64.b64encode(process.data).decode("ascii"),
            "output_sha256": _sha(process.data), "output_bytes": len(process.data), "exit_code": process.exit_code,
            "elapsed_ms": process.elapsed_ms, "reason": process.reason, "cleanup": process.cleanup}}


def _confirmed_records(ctx: _Request, start: BoundPlanBytes) -> None:
    ctx.confirm()
    if _read_private(ctx.root, "started.json", _RECORD_LIMIT) != start:
        raise ValueError("Start record changed.")


def _reported(ctx: _Request, row: dict, terminal_pin: str, *, actual: bool) -> tuple[dict[str, object], int]:
    matched = ctx.is_current() and row["source_at_check"] == "matched"
    facts = {key: row["process"][key] for key in ("cleanup", "exit_code", "elapsed_ms", "output_sha256", "output_bytes")}
    status = row["status"] if matched else "fixture_incomplete"
    reason = row["reason"] if matched else "source_changed"
    reason_from_process = row["process"]["reason"]
    execution = ("not_observed" if reason_from_process in ("cancelled_before_launch", "source_changed",
                 "unsupported_containment", "launch_unconfirmed") else "observed_synthetic_only" if actual else "recorded_synthetic_only")
    return _view(reason, **_fields(ctx), **facts, status=status, recorded_status=row["status"], steps=row["steps"],
                 process_reason=reason_from_process, start_sha256=row["start_sha256"], terminal_sha256=terminal_pin,
                 current_source="matched" if matched else "historical", execution=execution,
                 record_directory_sync="confirmed" if actual else "not_evaluated"), (
                     0 if status == "fixture_completed" else 3 if status == "fixture_failed" else 4)


def _worker(ctx: _Request, start: BoundPlanBytes, cancel: Event | None) -> ProcessObservation:
    try:
        ctx.current()
        _confirmed_records(ctx, start)
        executable = _interpreter(ctx.root)
    except (OSError, ValueError):
        return ProcessObservation(b"", None, "source_changed", "not_started", 0)
    except KeyboardInterrupt:
        return ProcessObservation(b"", None, "cancelled_before_launch", "not_started", 0)
    # Any subsequent interrupted launch/cleanup must not be reported as a
    # proven absence of a process, even if the Python handle was unavailable.
    try:
        with _private_access(ctx.source) as fd:
            if fd is None:
                raise ValueError("Unsupported containment.")
            return _run_fixed([str(executable), "-I", "-S", "-B", "-c", _WORKER], fd, _env(ctx.home),
                              limit=_OUTPUT_LIMIT, timeout=_TIMEOUT_MS / 1000, cancel=cancel)
    except (OSError, ValueError, KeyboardInterrupt):
        return ProcessObservation(b"", None, "launch_unconfirmed", "unconfirmed", 0)


def execute(selected: Selection, cancel: Event | None = None) -> tuple[dict[str, object], int]:
    if not supported():
        return _view("unsupported_containment"), 4
    try:
        ctx = _load(selected)
        if _exists(ctx.root, "started.json") or _exists(ctx.root, "terminal.json"):
            return _view("start_already_exists", **_fields(ctx)), 4
        if cancel is not None and cancel.is_set():
            return _view("cancelled_before_start", **_fields(ctx)), 130
        data = _start_document(ctx)
        try:
            start = _publish(ctx.root, "started.json", data, ctx.current)
        except PublicationUnconfirmed:
            return _view("start_publication_unconfirmed", **_fields(ctx), start_sha256=_sha(data), record_directory_sync="unconfirmed"), 4
    except (OSError, ValueError):
        return _view("start_unconfirmed"), 4
    except KeyboardInterrupt:
        return _view("start_interrupted"), 130
    return _finish(ctx, start, cancel)


def _finish(ctx: _Request, start: BoundPlanBytes, cancel: Event | None) -> tuple[dict[str, object], int]:
    process = _worker(ctx, start, cancel)
    if process.reason == "exited" and cancel is not None and cancel.is_set():
        process = ProcessObservation(process.data, process.exit_code, "cancelled", process.cleanup, process.elapsed_ms)
    row = _terminal(ctx, start, process, ctx.is_current())
    data = _bytes(row)

    def before_publish() -> None:
        # Do not publish a completed outcome if cancellation arrived before
        # the publication boundary. A late cancellation does not erase facts.
        if process.reason == "exited" and cancel is not None and cancel.is_set():
            raise ValueError("Cancelled before terminal publication.")

    try:
        published = _publish(ctx.root, "terminal.json", data, lambda: _confirmed_records(ctx, start),
                             before_publish=before_publish)
        result = _reported(ctx, row, _sha(data), actual=True)
        _confirmed_records(ctx, start)
        if _read_private(ctx.root, "terminal.json", _RECORD_LIMIT) != published:
            raise ValueError("Terminal record changed.")
        return result
    except (OSError, ValueError, KeyboardInterrupt):
        return _view("terminal_publication_unconfirmed", **_fields(ctx), start_sha256=start.digest,
                     terminal_sha256=_sha(data), cleanup=process.cleanup, record_directory_sync="unconfirmed"), 4


def _decode_process(value: object) -> ProcessObservation:
    row = _shape(value, {"output_b64", "output_sha256", "output_bytes", "exit_code", "elapsed_ms", "reason", "cleanup"})
    if (not isinstance(row["output_b64"], str) or len(row["output_b64"]) > 4 * ((_OUTPUT_LIMIT + 2) // 3)
            or type(row["output_bytes"]) is not int or type(row["elapsed_ms"]) is not int or not 0 <= row["elapsed_ms"] <= 2**31 - 1
            or (row["exit_code"] is not None and (type(row["exit_code"]) is not int or not -255 <= row["exit_code"] <= 255))):
        raise ValueError("Invalid process declaration.")
    data = base64.b64decode(row["output_b64"], validate=True)
    if (len(data) != row["output_bytes"] or len(data) > _OUTPUT_LIMIT or _sha(data) != row["output_sha256"]
            or base64.b64encode(data).decode("ascii") != row["output_b64"]):
        raise ValueError("Output evidence mismatch.")
    if row["reason"] in ("cancelled_before_launch", "source_changed", "unsupported_containment", "launch_unconfirmed"):
        expected = "unconfirmed" if row["reason"] == "launch_unconfirmed" else "not_started"
        if row["cleanup"] != expected or row["exit_code"] is not None or data:
            raise ValueError("Contradictory launch evidence.")
    elif row["reason"] in ("exited", "cancelled", "timeout", "output_limit", "pipe_unconfirmed"):
        if (row["cleanup"] not in ("confirmed", "unconfirmed") or (row["cleanup"] == "confirmed" and row["exit_code"] is None)
                or (row["reason"] == "exited" and row["exit_code"] is None)
                or (row["reason"] == "output_limit" and len(data) != _OUTPUT_LIMIT)):
            raise ValueError("Contradictory process evidence.")
    else:
        raise ValueError("Unknown outcome.")
    return ProcessObservation(data, row["exit_code"], row["reason"], row["cleanup"], row["elapsed_ms"])



def _matches_stamp(value: object, stamp: FileStamp) -> bool:
    return (type(value) is dict and all(type(part) is int for part in value.values()) and value == asdict(stamp))


def _decode_terminal(ctx: _Request, observed: BoundPlanBytes, pin: str) -> tuple[dict, BoundPlanBytes]:
    if observed.digest != pin:
        raise ValueError("Terminal pin mismatch.")
    row = _shape(decode_local_json(observed.data, max_depth=4), {"kind", "profile", "run_id", "request_sha256", "start_sha256",
                 "start_stamp", "finished_at", "source_at_check", "status", "reason", "steps", "process"})
    start = _read_private(ctx.root, "started.json", _RECORD_LIMIT)
    initial = _shape(decode_local_json(start.data, max_depth=2),
                     {"kind", "profile", "run_id", "request_sha256", "request_stamp", "started_at"})
    common = {"profile": _PROFILE, "run_id": ctx.selected.run_id, "request_sha256": ctx.selected.request_sha256}
    if (row["kind"] != _TERMINAL or initial["kind"] != _START or row["start_sha256"] != start.digest
            or not _matches_stamp(row["start_stamp"], start.stamp) or not _matches_stamp(initial["request_stamp"], ctx.observed.stamp)
            or any(row[key] != value or initial[key] != value for key, value in common.items())
            or row["source_at_check"] not in ("matched", "historical")):
        raise ValueError("Terminal evidence chain mismatch.")
    _stamp_time(row["finished_at"])
    _stamp_time(initial["started_at"])
    process = _decode_process(row["process"])
    if _outcome(process, row["source_at_check"] == "matched") != (row["status"], row["reason"], row["steps"]):
        raise ValueError("Terminal outcome contradiction.")
    _confirmed_records(ctx, start)
    return row, start


def inspect(selected: Selection, terminal_pin: str | None) -> tuple[dict[str, object], int]:
    if not supported():
        return _view("unsupported_containment"), 4
    try:
        ctx = _load(selected)
        if terminal_pin is None:
            reason = "terminal_not_pinned" if _exists(ctx.root, "started.json") or _exists(ctx.root, "terminal.json") else "not_started"
            return _view(reason, **_fields(ctx)), 4
        if not is_input_revision(terminal_pin):
            raise ValueError("Expected independent terminal pin.")
        observed = _read_private(ctx.root, "terminal.json", _RECORD_LIMIT)
        row, start = _decode_terminal(ctx, observed, terminal_pin)
        result = _reported(ctx, row, terminal_pin, actual=False)
        _confirmed_records(ctx, start)
        if _read_private(ctx.root, "terminal.json", _RECORD_LIMIT) != observed:
            raise ValueError("Terminal record changed.")
        return result
    except (OSError, ValueError, binascii.Error):
        return _view("evidence_unconfirmed"), 4
    except KeyboardInterrupt:
        return _view("inspection_interrupted"), 130


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        super().error("Invalid synthetic-quality arguments; see --help.")


def synthetic_quality_command(argv: list[str]) -> int:
    parser = _Parser(prog="project_controller synthetic-quality", allow_abbrev=False)
    modes = parser.add_subparsers(dest="mode", required=True, parser_class=_Parser)
    for mode in ("prepare", "run", "inspect"):
        child = modes.add_parser(mode, allow_abbrev=False)
        for name in ("directory", "project") if mode == "prepare" else (
                "directory", "project", "run-id", "request-sha256", "commit", "tree", "input-revision"):
            child.add_argument("--" + name, action="append", required=True)
        if mode == "inspect":
            child.add_argument("--terminal-sha256", action="append", default=[])
    args = parser.parse_args(argv)
    if any(len(value) != 1 for key, value in vars(args).items() if key not in ("mode", "terminal_sha256")):
        parser.error("Ambiguous selection.")
    if args.mode == "prepare":
        value, code = prepare(args.directory[0], args.project[0])
    else:
        try:
            binding = LocalQualityBinding(args.project[0], args.commit[0], args.tree[0], args.input_revision[0])
            selected = Selection(args.directory[0], binding, args.run_id[0], args.request_sha256[0])
        except ValueError:
            parser.error("Invalid expected binding.")
        if args.mode == "run":
            value, code = execute(selected)
        else:
            if len(args.terminal_sha256) > 1:
                parser.error("Ambiguous terminal pin.")
            value, code = inspect(selected, args.terminal_sha256[0] if args.terminal_sha256 else None)
    print(json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")))
    return code
