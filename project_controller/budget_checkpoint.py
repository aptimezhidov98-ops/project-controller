"""Private, explicitly paired checkpoints for new simulated budget ledgers."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from .claim import _check_lock_path
from .history_lock import history_lock
from .json_input import decode_local_json
from .local_file import read_local_bytes
from .workspace_store import DirectoryBinding, bind_local_directory

MANIFEST_NAME = "budget-mode-v1.json"
_CHECKPOINT_NAME = "budget-checkpoint-v1.json"
_LIMIT = 32 * 1024
_MAX_GENERATION = 2 ** 63 - 1
_TIMEOUT = 2.0
_TOKEN = re.compile(r"[0-9a-f]{32}")
_SHA = re.compile(r"[0-9a-f]{64}")
STATE_SCHEMA = """CREATE TABLE budget_checkpoint_state (
    id INTEGER PRIMARY KEY CHECK(id=1), ledger_id TEXT NOT NULL, manifest_sha256 TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK(generation >= 0), token TEXT NOT NULL
)"""


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(document: dict[str, Any]) -> bytes:
    data = (json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    if len(data) > _LIMIT:
        raise ValueError("Budget checkpoint record is too large.")
    return data


def present(path: Path) -> bool:
    """An invalid or partial marker also prevents legacy initialization."""
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def require_absent(path: Path) -> None:
    if present(path):
        raise ValueError("Budget checkpoint initialization requires new files.")


def _private(info: os.stat_result) -> None:
    if (not info.st_ino or (os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077))
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("Expected private local budget checkpoint storage.")


def _directory(raw: str) -> DirectoryBinding:
    # Use the existing physical local directory binder, which rejects
    # redirects on the ancestor chain and requires explicit absolute paths.
    bound = bind_local_directory(raw)
    path = Path(bound.path).resolve(strict=True)
    canonical = bind_local_directory(str(path))
    if (bound.device, bound.inode) != (canonical.device, canonical.inode):
        raise ValueError("Budget checkpoint directory changed.")
    _private(path.lstat())
    return canonical


@dataclass(frozen=True)
class Pair:
    state: DirectoryBinding
    anchor: DirectoryBinding

    @property
    def manifest(self) -> Path:
        return Path(self.state.path) / MANIFEST_NAME

    @property
    def checkpoint(self) -> Path:
        return Path(self.anchor.path) / _CHECKPOINT_NAME

    def confirm(self) -> None:
        if _directory(self.state.path) != self.state or _directory(self.anchor.path) != self.anchor:
            raise ValueError("Budget checkpoint directory binding changed.")


@contextmanager
def locked_pair(directory: str, checkpoint_dir: str) -> Iterator[Pair]:
    pair = Pair(_directory(directory), _directory(checkpoint_dir))
    state, anchor = Path(pair.state.path), Path(pair.anchor.path)
    if (state == anchor or state in anchor.parents or anchor in state.parents
            or (pair.state.device, pair.state.inode) == (pair.anchor.device, pair.anchor.inode)):
        raise ValueError("Use separate nonnested private budget and checkpoint directories.")
    _check_lock_path(pair.checkpoint)
    with history_lock(pair.checkpoint, timeout=_TIMEOUT, create_parents=False):
        pair.confirm()
        yield pair


@dataclass(frozen=True)
class Epoch:
    generation: int
    token: str

    def __post_init__(self) -> None:
        if (type(self.generation) is not int or not 0 <= self.generation <= _MAX_GENERATION
                or type(self.token) is not str or _TOKEN.fullmatch(self.token) is None or self.token == "0" * 32):
            raise ValueError("Invalid budget checkpoint generation or token.")

    def advance(self) -> Epoch:
        return Epoch(self.generation + 1, uuid4().hex)


def _epoch(raw: Any) -> Epoch:
    if not isinstance(raw, dict) or set(raw) != {"generation", "token"}:
        raise ValueError("Invalid budget checkpoint endpoint.")
    return Epoch(raw["generation"], raw["token"])


def _stamp(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


@dataclass(frozen=True)
class Record:
    data: bytes
    stamp: tuple[int, int, int, int]

    @property
    def sha256(self) -> str:
        return _digest(self.data)


def _read(path: Path) -> Record:
    before = path.lstat()
    _private(before)
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise ValueError("Invalid budget checkpoint record.")
    data = read_local_bytes(str(path), _LIMIT, expected_identity=(before.st_dev, before.st_ino))
    after = path.lstat()
    _private(after)
    if _stamp(after) != _stamp(before) or after.st_nlink != 1:
        raise ValueError("Budget checkpoint record changed during reading.")
    return Record(data, _stamp(after))


def _decode(record: Record) -> dict[str, Any]:
    value = decode_local_json(record.data, max_depth=8)
    if not isinstance(value, dict) or record.data != _canonical(value):
        raise ValueError("Invalid budget checkpoint document.")
    return value


def _manifest(pair: Pair, ledger_id: str) -> dict[str, Any]:
    return {"schema_version": 1, "kind": "protected_budget_mode_v1", "ledger_id": ledger_id,
            "state": asdict(pair.state), "checkpoint": asdict(pair.anchor)}


def _document(ledger_id: str, manifest_sha256: str, previous: Epoch, next_epoch: Epoch | None) -> dict[str, Any]:
    header = {"schema_version": 1, "kind": "protected_budget_checkpoint_v1", "ledger_id": ledger_id,
              "manifest_sha256": manifest_sha256}
    if next_epoch is None:
        return {**header, "status": "committed", "current": asdict(previous)}
    return {**header, "status": "pending", "previous": asdict(previous), "next": asdict(next_epoch)}


@dataclass(frozen=True)
class Observation:
    pair: Pair
    manifest: Record
    checkpoint: Record
    ledger_id: str
    previous: Epoch
    next_epoch: Epoch | None

    def confirm(self) -> None:
        self.pair.confirm()
        if _read(self.pair.manifest) != self.manifest or _read(self.pair.checkpoint) != self.checkpoint:
            raise ValueError("Budget checkpoint records changed during operation.")

    def require_committed(self, current: Epoch) -> None:
        if self.next_epoch is not None or current != self.previous:
            raise ValueError("Budget checkpoint is pending or inconsistent.")

    def accepts_endpoint(self, current: Epoch) -> bool:
        return self.next_epoch is not None and current in (self.previous, self.next_epoch)


def load_pair(pair: Pair) -> Observation:
    pair.confirm()
    manifest = _read(pair.manifest)
    ledger_id = _decode(manifest).get("ledger_id")
    if type(ledger_id) is not str or _TOKEN.fullmatch(ledger_id) is None or ledger_id == "0" * 32:
        raise ValueError("Invalid protected budget identity.")
    if manifest.data != _canonical(_manifest(pair, ledger_id)):
        raise ValueError("Protected budget pair does not match.")
    checkpoint = _read(pair.checkpoint)
    document = _decode(checkpoint)
    status = document.get("status")
    if status == "committed":
        previous, next_epoch = _epoch(document.get("current")), None
    elif status == "pending":
        previous, next_epoch = _epoch(document.get("previous")), _epoch(document.get("next"))
        if next_epoch.generation != previous.generation + 1 or next_epoch.token == previous.token:
            raise ValueError("Invalid protected budget pending transition.")
    else:
        raise ValueError("Invalid protected budget checkpoint state.")
    if checkpoint.data != _canonical(_document(ledger_id, manifest.sha256, previous, next_epoch)):
        raise ValueError("Protected budget checkpoint does not match its pair.")
    observed = Observation(pair, manifest, checkpoint, ledger_id, previous, next_epoch)
    observed.confirm()
    return observed


def _write_new(pair: Pair, path: Path, data: bytes) -> Record:
    # Exclusive initial publication; partial initial state is never repaired
    # automatically, and the marker must exist before creating the SQLite file.
    pair.confirm()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
        info = os.fstat(stream.fileno())
    pair.confirm()
    observed = _read(path)
    if observed.data != data or observed.stamp[:2] != (info.st_dev, info.st_ino):
        raise ValueError("Initial budget checkpoint publication unconfirmed.")
    return observed


def confirm_manifest(pair: Pair, manifest: Record) -> None:
    pair.confirm()
    if _read(pair.manifest) != manifest:
        raise ValueError("Protected budget mode marker changed.")


def create_manifest(pair: Pair) -> tuple[str, Record]:
    ledger_id = uuid4().hex
    return ledger_id, _write_new(pair, pair.manifest, _canonical(_manifest(pair, ledger_id)))


def create_checkpoint(pair: Pair, ledger_id: str, manifest: Record, epoch: Epoch) -> Observation:
    confirm_manifest(pair, manifest)
    _write_new(pair, pair.checkpoint, _canonical(_document(ledger_id, manifest.sha256, epoch, None)))
    observed = load_pair(pair)
    if observed.manifest != manifest or observed.ledger_id != ledger_id:
        raise ValueError("Initial protected budget pair changed.")
    observed.require_committed(epoch)
    return observed


def publish_checkpoint(observed: Observation, previous: Epoch, next_epoch: Epoch | None = None) -> Observation:
    # Called only while holding the existing checkpoint lock. A failed
    # publication may leave pending state; never rewrite or retry blindly.
    if next_epoch is None:
        if not observed.accepts_endpoint(previous):
            raise ValueError("Only a proved pending endpoint can be committed.")
    elif (observed.next_epoch is not None or previous != observed.previous
          or next_epoch.generation != previous.generation + 1 or next_epoch.token == previous.token):
        raise ValueError("Invalid pending budget checkpoint transition.")
    data = _canonical(_document(observed.ledger_id, observed.manifest.sha256, previous, next_epoch))
    observed.confirm()
    temporary = None
    identity = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=observed.pair.checkpoint.parent,
                                         prefix=".budget-checkpoint-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            info = os.fstat(stream.fileno())
            identity = (info.st_dev, info.st_ino)
        observed.confirm()
        os.replace(temporary, observed.pair.checkpoint)
        fresh = load_pair(observed.pair)
        if fresh.manifest != observed.manifest or fresh.checkpoint.data != data or fresh.checkpoint.stamp[:2] != identity:
            raise ValueError("Budget checkpoint publication unconfirmed.")
        return fresh
    finally:
        if temporary is not None:
            try:
                info = temporary.lstat()
            except FileNotFoundError:
                pass
            else:
                if identity is not None and (info.st_dev, info.st_ino) == identity:
                    temporary.unlink()


def read_epoch(db: sqlite3.Connection, observed: Observation) -> Epoch:
    rows = db.execute("SELECT id, ledger_id, manifest_sha256, generation, token FROM budget_checkpoint_state").fetchall()
    if len(rows) != 1 or rows[0][:3] != (1, observed.ledger_id, observed.manifest.sha256):
        raise ValueError("Protected budget database does not match its pair.")
    return Epoch(rows[0][3], rows[0][4])


def update_epoch(db: sqlite3.Connection, observed: Observation, next_epoch: Epoch) -> None:
    current = db.execute("UPDATE budget_checkpoint_state SET generation=?, token=? WHERE id=1 "
                         "AND ledger_id=? AND manifest_sha256=? AND generation=? AND token=?",
                         (next_epoch.generation, next_epoch.token, observed.ledger_id, observed.manifest.sha256,
                          observed.previous.generation, observed.previous.token))
    if current.rowcount != 1:
        raise ValueError("Protected budget database transition unconfirmed.")


def report(observed: Observation, *, pending: bool = False) -> dict[str, Any]:
    return {"schema_version": 1, "kind": "local_budget_checkpoint_v1", "accounting": "simulation_only",
            "authorization": "not_evaluated", "status": "pending" if pending else "committed",
            "reason": "explicit_reconciliation_required" if pending else "matching_checkpoint",
            "generation": None if pending else observed.previous.generation,
            "checkpoint_sha256": observed.checkpoint.sha256}


def budget_checkpoint_command(argv: list[str]) -> int:
    from .budget_ledger import (
        initialize_protected,
        observe_protected,
        reconcile_protected,
    )

    parser = argparse.ArgumentParser(prog="project_controller budget-checkpoint", allow_abbrev=False)
    parser.add_argument("operation", choices=("init", "status", "reconcile-pending"))
    parser.add_argument("--state-dir", action="append", required=True)
    parser.add_argument("--checkpoint-dir", action="append", required=True)
    parser.add_argument("--checkpoint-sha256", action="append")
    args = parser.parse_args(argv)
    if len(args.state_dir) != 1 or len(args.checkpoint_dir) != 1:
        parser.error("Provide each directory exactly once.")
    pin: str | None = None
    if args.operation == "reconcile-pending":
        if not args.checkpoint_sha256 or len(args.checkpoint_sha256) != 1 or not _SHA.fullmatch(args.checkpoint_sha256[0]):
            parser.error("Reconcile requires the exact checkpoint SHA-256.")
        pin = args.checkpoint_sha256[0]
    elif args.checkpoint_sha256 is not None:
        parser.error("The checkpoint SHA-256 is only for explicit pending reconciliation.")
    try:
        state, anchor = args.state_dir[0], args.checkpoint_dir[0]
        if args.operation == "init":
            result = initialize_protected(state, anchor)
        elif args.operation == "status":
            result = observe_protected(state, anchor)
        else:
            assert pin is not None
            result = reconcile_protected(state, anchor, pin)
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        print(json.dumps({"schema_version": 1, "kind": "local_budget_checkpoint_v1",
                          "accounting": "simulation_only", "authorization": "not_evaluated",
                          "status": "unconfirmed", "reason": "checkpoint_unavailable_or_inconsistent",
                          "generation": None, "checkpoint_sha256": None}, separators=(",", ":")))
        return 4
    except KeyboardInterrupt:
        return 130
    print(json.dumps(result, separators=(",", ":")))
    return 0 if result["status"] == "committed" else 4
