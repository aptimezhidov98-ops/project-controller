"""Rehearse SQLite backup and separate restore on a private synthetic workspace only.

This executable creates its own temporary data; it accepts no user workspace
path. It is not a production backup manager or a migration/rollback operation.
"""

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from dataclasses import astuple, dataclass
from pathlib import Path
from time import monotonic
from typing import TypeVar
from uuid import uuid4

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from project_controller.workspace_store import (  # noqa: E402
    Conversation,
    Draft,
    Page,
    Project,
    WorkspaceError,
    WorkspaceStore,
)

_DB = "workspace.sqlite3"
# Bounds of the synthetic rehearsal, not new limits on the real workspace.
_MAX_BYTES = 4 * 1024 * 1024
_MAX_PAGES = 128
_BACKUP_SECONDS = 10
_T = TypeVar("_T")
Step = Callable[[int, int, int], None]


@dataclass(frozen=True)
class Snapshot:
    projects: tuple[Project, ...]
    conversations: tuple[Conversation, ...]
    messages: tuple[Draft, ...]
    schema: tuple
    application_id: int
    version: int

    @property
    def counts(self) -> tuple[int, int, int]:
        return len(self.projects), len(self.conversations), len(self.messages)


@dataclass(frozen=True)
class BackupResult:
    snapshot: Snapshot
    sha256: str
    bytes_written: int
    steps: int
    pages: int
    seconds: float


@dataclass(frozen=True)
class ConcurrentResult:
    before: Snapshot
    after: Snapshot
    backup: BackupResult
    remaining_at_write: int
    total_at_write: int


@dataclass(frozen=True)
class Fixture:
    root: Path
    store: WorkspaceStore
    projects: tuple[Project, ...]

    def add_conversation(self, body: str) -> Draft:
        return self.store.save_draft(self.projects[0].id, str(uuid4()), str(uuid4()), body, new_conversation=True)


def create_fixture(root: Path) -> Fixture:
    root = root.resolve(strict=True)
    if any(root.iterdir()):
        raise ValueError("The rehearsal requires an empty private synthetic directory.")
    store = WorkspaceStore(root / "source")
    projects = []
    for number in range(3):
        project_path = root / f"Проект {number}"
        project_path.mkdir(mode=0o700)
        project = store.add_project(str(project_path))
        projects.append(project)
        for conversation in range(2):
            cid = str(uuid4())
            for index in range(4):
                body = f"Черновик {number}/{conversation}/{index} 🐈\n" + "Текст Unicode. " * 128
                store.save_draft(project.id, cid, str(uuid4()), body, new_conversation=index == 0)
    (root / "last-good").mkdir(mode=0o700)
    return Fixture(root, store, tuple(projects))


def _pages(load: Callable[[int | None], Page[_T]]) -> tuple[_T, ...]:
    result: list[_T] = []
    cursor = None
    for _ in range(_MAX_PAGES):
        page = load(cursor)
        result.extend(page.items)
        after = page.next_before
        if after is None:
            return tuple(result)
        if not page.items or (cursor is not None and after >= cursor):
            raise WorkspaceError("The synthetic snapshot pagination did not advance.")
        cursor = after
    raise WorkspaceError("The synthetic snapshot exceeded its page budget.")


def _project_conversations(store: WorkspaceStore, project_id: str) -> tuple[Conversation, ...]:
    return _pages(lambda before: store.conversations(project_id, before=before, limit=1))


def _conversation_messages(store: WorkspaceStore, conversation: Conversation) -> tuple[Draft, ...]:
    return _pages(lambda before: store.messages(conversation.project_id, conversation.id, before=before, limit=2))


def _closed_trial_file(path: Path) -> None:
    info = path.lstat()  # Missing files must never be treated as a fresh workspace.
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 1 <= info.st_size <= _MAX_BYTES
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise WorkspaceError("Invalid synthetic workspace copy.")
    for suffix in ("-journal", "-wal", "-shm"):
        try:
            path.with_name(path.name + suffix).lstat()
        except FileNotFoundError:
            continue
        raise WorkspaceError("A closed synthetic copy must not depend on a SQLite sidecar.")


def read_snapshot(directory: Path) -> Snapshot:
    """Check independent SQL evidence and reopen through the normal paginated store."""
    path = directory / _DB
    _closed_trial_file(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")  # The independent raw rows and schema are one read snapshot.
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise WorkspaceError("Synthetic SQLite integrity check failed.")
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise WorkspaceError("Synthetic SQLite foreign-key check failed.")
        schema = tuple(db.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name"))
        application_id = db.execute("PRAGMA application_id").fetchone()[0]
        version = db.execute("PRAGMA user_version").fetchone()[0]
        raw_rows = tuple(tuple(db.execute(query)) for query in (
            "SELECT seq,id,path,device,inode,created_at,path_key FROM projects ORDER BY seq DESC",
            "SELECT seq,id,project_id,title,created_at FROM conversations ORDER BY seq DESC",
            "SELECT seq,id,project_id,conversation_id,body,saved_at FROM messages ORDER BY seq DESC",
        ))
    # The normal open checks the exact supported schema and identity; normal
    # readers check row semantics, project scope and the lookahead cursor.
    store = WorkspaceStore(directory)
    projects = _pages(lambda before: store.projects(before=before, limit=2))
    conversations = tuple(c for p in projects for c in _project_conversations(store, p.id))
    messages = tuple(m for c in conversations for m in _conversation_messages(store, c))
    result = Snapshot(projects, conversations, messages, schema, application_id, version)
    # Compare values and identity fields as well as cardinality; a repeated
    # reader mistake must not make two copied snapshots appear equivalent.
    public_rows = (tuple((*astuple(p), os.path.normcase(p.path)) for p in projects),
                   tuple(astuple(c) for c in sorted(conversations, key=lambda c: c.seq, reverse=True)),
                   tuple(astuple(m) for m in sorted(messages, key=lambda m: m.seq, reverse=True)))
    if public_rows != raw_rows:
        raise WorkspaceError("The reopened pages differ from the actual synthetic SQLite rows.")
    _closed_trial_file(path)
    return result


def _digest(path: Path) -> str:
    _closed_trial_file(path)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def copy_verified(root: Path, expected: Sequence[Snapshot], *, progress: Step | None = None,
                  page_limit: int | None = None, alter_candidate: Callable[[Path], None] | None = None) -> BackupResult:
    """One fixed synthetic copy, validated before the single atomic publication."""
    started = monotonic()
    steps = pages = 0

    def step(status: int, remaining: int, total: int) -> None:
        nonlocal steps, pages
        steps += 1
        pages = total
        if monotonic() - started > _BACKUP_SECONDS:
            raise TimeoutError("Synthetic backup exceeded its time budget.")
        if progress is not None:
            progress(status, remaining, total)

    source = root / "source" / _DB
    final = root / "last-good" / _DB
    # This directory and its candidate are owned solely by this invocation.
    # A previous interrupted trial is never considered a backup or swept.
    with tempfile.TemporaryDirectory(prefix=".backup-trial-", dir=root) as temporary:
        candidate = Path(temporary) / _DB
        candidate.touch(mode=0o600, exist_ok=False)
        with (closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as original,
              closing(sqlite3.connect(candidate.as_uri() + "?mode=rw", uri=True, timeout=0.25)) as copy):
            if page_limit is not None:
                # Real SQLite page-limit exhaustion, without filling a disk.
                if type(page_limit) is not int or page_limit != 1:
                    raise ValueError("The rehearsal only uses the one-page exhaustion fixture.")
                if copy.execute("PRAGMA max_page_count=1").fetchone() != (1,):
                    raise WorkspaceError("Could not establish the synthetic SQLite page limit.")
            original.backup(copy, pages=1, progress=step, sleep=0.01)
        if alter_candidate is not None:
            alter_candidate(candidate)
        result = read_snapshot(candidate.parent)
        if result not in expected:
            raise WorkspaceError("The synthetic copy is not one of the known committed states.")
        digest, size = _digest(candidate), candidate.stat().st_size
        with candidate.open("r+b") as stream:
            stream.flush()
            os.fsync(stream.fileno())
        # Same private fixture root, same filesystem, no open SQLite handles.
        # All failure/validation checks precede publication; a lost reply after
        # this transition is ambiguous and requires reading the actual final.
        os.replace(candidate, final)
        if _digest(final) != digest or read_snapshot(final.parent) != result:
            raise WorkspaceError("Synthetic publication could not be confirmed; do not retry.")
    return BackupResult(result, digest, size, steps, pages, monotonic() - started)


def copy_during_write(fixture: Fixture, before: Snapshot) -> ConcurrentResult:
    # Until a genuine independent commit is observed during the backup, no
    # candidate is eligible for publication, even if its SQLite data is valid.
    expected: list[Snapshot] = []
    boundary: tuple[int, int] | None = None
    with ThreadPoolExecutor(max_workers=1) as pool:
        def write() -> Snapshot:
            # One normal store operation creates the conversation and its first
            # draft atomically. It owns a separate actual SQLite connection.
            fixture.add_conversation("Новая беседа во время backup 📚\nАтомарная запись.")
            return read_snapshot(fixture.store.directory)

        def progress(status: int, remaining: int, total: int) -> None:
            nonlocal boundary
            if boundary is None and status == 0 and 0 < remaining < total:
                boundary = remaining, total
                # The actual commit must finish while backup has pages left.
                after = pool.submit(write).result(timeout=5)
                if after == before:
                    raise WorkspaceError("The controlled synthetic write was not observed.")
                expected.extend((before, after))

        result = copy_verified(fixture.root, expected, progress=progress)
    if boundary is None or len(expected) != 2 or expected[0] == expected[1]:
        raise WorkspaceError("The synthetic concurrent-write boundary was not observed.")
    return ConcurrentResult(before, expected[1], result, *boundary)


def restore_separate(root: Path, expected: Snapshot, *, expected_sha256: str) -> Snapshot:
    """Restore a separately pinned verified copy, never trust its current bytes alone."""
    source = root / "last-good" / _DB
    final = root / "restored"
    if final.exists() or final.is_symlink():
        raise FileExistsError("The synthetic restore destination already exists.")
    # A perfectly readable database may have lost or changed valid rows after
    # publication. Only the previously verified snapshot and digest establish
    # which copy is acceptable; never derive both expectations from the input.
    if read_snapshot(source.parent) != expected or _digest(source) != expected_sha256:
        raise WorkspaceError("The published synthetic copy no longer matches its pinned evidence.")
    with tempfile.TemporaryDirectory(prefix=".restore-trial-", dir=root) as temporary:
        candidate = Path(temporary) / _DB
        candidate.touch(mode=0o600, exist_ok=False)
        shutil.copyfile(source, candidate)
        if _digest(candidate) != expected_sha256 or read_snapshot(candidate.parent) != expected:
            raise WorkspaceError("Could not validate the separate synthetic restore copy.")
        with candidate.open("r+b") as stream:
            os.fsync(stream.fileno())
        final.mkdir(mode=0o700)  # No overwrite of an existing restore destination.
        try:
            os.replace(candidate, final / _DB)
        except OSError:
            # This invocation created the new destination; remove it only if
            # still empty. An uncertain completed publication is preserved.
            with suppress(OSError):
                final.rmdir()
            raise
    if _digest(final / _DB) != expected_sha256 or read_snapshot(final) != expected:
        raise WorkspaceError("The separate synthetic restore could not be confirmed.")
    return expected


def main() -> None:
    if len(sys.argv) != 1:
        print("The synthetic rehearsal takes no workspace path or arguments.", file=sys.stderr)
        raise SystemExit(2)
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        fixture = create_fixture(root)
        before = read_snapshot(fixture.store.directory)
        copy_verified(root, [before])
        current = copy_during_write(fixture, before)
        damaged = root / "damaged"
        damaged.mkdir(mode=0o700)
        bad = damaged / _DB
        bad.touch(mode=0o600, exist_ok=False)
        shutil.copyfile(root / "last-good" / _DB, bad)
        with bad.open("r+b") as stream:
            stream.truncate(100)
        damaged_bytes = bad.read_bytes()
        try:
            read_snapshot(damaged)
        except (WorkspaceError, sqlite3.Error):
            pass
        else:
            raise WorkspaceError("The damaged synthetic instance was not rejected.")
        source_digest = _digest(fixture.store.path)
        restored = restore_separate(root, current.backup.snapshot, expected_sha256=current.backup.sha256)
        if (restored != current.backup.snapshot or bad.read_bytes() != damaged_bytes
                or _digest(fixture.store.path) != source_digest):
            raise WorkspaceError("Synthetic recovery did not preserve the source or damaged instance.")
        print(json.dumps({
            "status": "verified_synthetic_copy", "source_counts_after_write": current.after.counts,
            "copied_committed_state": "after" if current.backup.snapshot == current.after else "before",
            "bytes": current.backup.bytes_written, "steps": current.backup.steps, "pages": current.backup.pages,
            "remaining_at_write": current.remaining_at_write, "total_at_write": current.total_at_write,
            "backup_seconds": round(current.backup.seconds, 6), "sha256": current.backup.sha256,
            "restored_separately": True, "production_migration": False,
        }, ensure_ascii=True))


if __name__ == "__main__":
    main()
