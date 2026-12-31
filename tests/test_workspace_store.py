"""Real, local SQLite workspace contracts; no model, Git, or project file reads."""

import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from time import monotonic, perf_counter, sleep
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from workspace_sqlite_fixture import fixture_connection, require_explicit_sqlite_close

from project_controller import workspace_store
from project_controller.workspace_store import (
    WorkspaceError,
    WorkspaceStore,
    workspace_directory,
)


def uid():
    return str(uuid4())


def _error_site(error):
    trace = error.__traceback__
    while trace is not None and trace.tb_next is not None:
        trace = trace.tb_next
    if trace is None:
        return None
    return {"function": trace.tb_frame.f_code.co_name, "line": trace.tb_lineno}


def _worker_error(error):
    # Do not log message bodies, paths, arbitrary exception text or source lines.
    cause = error.__cause__
    detail = cause if cause is not None else error
    return {
        "error": type(error).__name__, "cause": type(cause).__name__ if cause is not None else None,
        "error_site": _error_site(error), "cause_site": _error_site(cause) if cause is not None else None,
        "sqlite_errorcode": getattr(detail, "sqlite_errorcode", None),
        "sqlite_errorname": getattr(detail, "sqlite_errorname", None),
        "errno": getattr(detail, "errno", None), "winerror": getattr(detail, "winerror", None),
    }


def _is_message_conflict(error):
    # Only the existing ID/body mismatch branch is a successful conflict test.
    # A busy SQLite connection or unavailable workspace is not that conflict.
    return (type(error) is WorkspaceError and error.__cause__ is None
            and error.args == ("Идентификатор поручения уже связан с другой записью.",))


class WorkspaceStoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        require_explicit_sqlite_close(self)
        self.root = Path(temporary.name).resolve()
        self.data = self.root / "app data"
        self.first = self.root / "Проект один"
        self.second = self.root / "Other project"
        self.first.mkdir()
        self.second.mkdir()
        self.store = WorkspaceStore(self.data)

    def test_fixture_transaction_closes_on_success_and_exception(self):
        path = self.root / "fixture-only.sqlite3"
        with fixture_connection(path) as db:
            db.execute("CREATE TABLE fixture(body TEXT)")
            db.execute("INSERT INTO fixture VALUES(?)", ("committed",))
        with self.assertRaises(sqlite3.ProgrammingError):
            db.execute("SELECT * FROM fixture")
        with self.assertRaises(RuntimeError), fixture_connection(path) as db:
            db.execute("INSERT INTO fixture VALUES(?)", ("rolled back",))
            raise RuntimeError("fixture failure")
        with self.assertRaises(sqlite3.ProgrammingError):
            db.execute("SELECT * FROM fixture")
        with fixture_connection(path) as db:
            self.assertEqual(db.execute("SELECT body FROM fixture").fetchall(), [("committed",)])

    def test_project_conversations_and_literal_utf8_are_isolated_after_restart(self):
        first = self.store.add_project(str(self.first))
        second = self.store.add_project(str(self.second))
        self.assertNotEqual(first.id, second.id)
        self.assertEqual(self.store.add_project(str(self.first)).id, first.id)
        conversation, other = uid(), uid()
        body = "Сделай проверку.\n'; DROP TABLE messages; --\nHello 🐈"
        message = self.store.save_draft(first.id, conversation, uid(), body, new_conversation=True)
        self.store.save_draft(second.id, other, uid(), "Separate", new_conversation=True)
        reopened = WorkspaceStore(self.data)
        self.assertEqual({p.id for p in reopened.projects().items}, {first.id, second.id})
        self.assertEqual([c.id for c in reopened.conversations(first.id).items], [conversation])
        self.assertEqual([m.body for m in reopened.messages(first.id, conversation).items], [body])
        with self.assertRaises(WorkspaceError):
            reopened.messages(first.id, other)
        self.assertEqual(message.body, body)
        with self.assertRaises(WorkspaceError):
            reopened.save_draft(second.id, other, message.id, body, new_conversation=False)
        self.assertEqual(list(self.first.iterdir()), [])
        self.assertEqual(list(self.second.iterdir()), [])

    def test_no_empty_record_and_exact_body_byte_limit(self):
        project = self.store.add_project(str(self.first))
        cid = uid()
        for bad in ("", " \n\t", "я" * 8193, "\ud800", b"not text"):
            with self.subTest(length=len(bad)), self.assertRaises(WorkspaceError):
                self.store.save_draft(project.id, cid, uid(), bad, new_conversation=True)
        self.assertEqual(self.store.conversations(project.id).items, ())
        exact = "я" * 8192
        self.assertEqual(self.store.save_draft(project.id, cid, uid(), exact, new_conversation=True).body, exact)

    def test_exact_replay_after_uncertain_commit_is_not_a_second_message(self):
        first = self.store.add_project(str(self.first))
        cid, mid = uid(), uid()
        original = sqlite3.connect

        class LostCommit(sqlite3.Connection):
            def commit(self):
                super().commit()
                raise sqlite3.OperationalError("simulated lost commit acknowledgement")

        def connect(*args, **kwargs):
            return original(*args, **kwargs, factory=LostCommit)

        with (patch("project_controller.workspace_store.sqlite3.connect", side_effect=connect),
              self.assertRaises(WorkspaceError)):
            self.store.save_draft(first.id, cid, mid, "literal", new_conversation=True)
        saved = self.store.save_draft(first.id, cid, mid, "literal", new_conversation=True)
        self.assertEqual(self.store.messages(first.id, cid).items, (saved,))
        with self.assertRaises(WorkspaceError):
            self.store.save_draft(first.id, cid, mid, "different", new_conversation=True)

    def test_project_identity_is_not_silently_retargeted(self):
        project = self.store.add_project(str(self.first))
        cid = uid()
        self.store.save_draft(project.id, cid, uid(), "Old", new_conversation=True)
        self.first.rename(self.root / "Moved")
        self.assertFalse(self.store.project_available(project))
        self.first.mkdir()
        self.assertFalse(self.store.project_available(project))
        replacement = self.store.add_project(str(self.first))
        self.assertNotEqual(project.id, replacement.id)
        self.assertEqual(self.store.conversations(replacement.id).items, ())
        self.assertEqual(self.store.messages(project.id, cid).items[0].body, "Old")
        with self.assertRaises(WorkspaceError):
            self.store.save_draft(project.id, cid, uid(), "No", new_conversation=False)

    def test_project_and_conversation_binding_and_bounded_history(self):
        first, second = self.store.add_project(str(self.first)), self.store.add_project(str(self.second))
        cid = uid()
        for index in range(5):
            self.store.save_draft(first.id, cid, uid(), str(index), new_conversation=index == 0)
        with self.assertRaises(WorkspaceError):
            self.store.save_draft(second.id, cid, uid(), "No", new_conversation=True)
        with self.assertRaises(WorkspaceError):
            self.store.save_draft(first.id, uid(), uid(), "No", new_conversation=False)
        page = self.store.messages(first.id, cid, limit=2)
        self.assertEqual([m.body for m in page.items], ["4", "3"])
        page = self.store.messages(first.id, cid, before=page.next_before, limit=2)
        self.assertEqual([m.body for m in page.items], ["2", "1"])
        page = self.store.messages(first.id, cid, before=page.next_before, limit=2)
        self.assertEqual([m.body for m in page.items], ["0"])
        self.assertIsNone(page.next_before)
        with self.assertRaises(WorkspaceError):
            self.store.messages(first.id, cid, limit=10000)

    def test_busy_write_preserves_committed_records_and_can_retry(self):
        project = self.store.add_project(str(self.first))
        cid, mid = uid(), uid()
        with fixture_connection(self.store.path) as lock:
            lock.execute("BEGIN IMMEDIATE")
            with self.assertRaises(WorkspaceError):
                self.store.save_draft(project.id, cid, mid, "still here", new_conversation=True)
            lock.rollback()
        self.assertEqual(self.store.conversations(project.id).items, ())
        self.store.save_draft(project.id, cid, mid, "still here", new_conversation=True)
        self.assertEqual(len(self.store.messages(project.id, cid).items), 1)

    def _distinct_messages_race(self):
        project = self.store.add_project(str(self.first))
        cid = uid()
        self.store.save_draft(project.id, cid, uid(), "first", new_conversation=True)
        barrier = threading.Barrier(2)
        errors = []
        observations = [{"worker": index, "outcome": "pending"} for index in range(2)]

        def write(index, body):
            started = perf_counter()
            observed = {"worker": index, "phase": "barrier", "outcome": "unfinished"}
            try:
                barrier.wait(timeout=5)
                observed["phase"] = "save_draft"
                self.store.save_draft(project.id, cid, uid(), body, new_conversation=False)
                observed["outcome"] = "saved"
            except Exception as error:
                # The generic outer WorkspaceError alone cannot distinguish
                # contention, filesystem errors and failed commit confirmation.
                detail = _worker_error(error)
                errors.append(detail)
                observed.update(outcome="failed", **detail)
            finally:
                observed["elapsed_ms"] = round((perf_counter() - started) * 1000, 3)
                observations[index] = observed

        threads = [threading.Thread(target=write, args=(i, str(i))) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
            self.assertFalse(thread.is_alive(), json.dumps(observations))
        diagnostic = json.dumps(observations)
        self.assertEqual(errors, [], diagnostic)
        self.assertEqual({m.body for m in self.store.messages(project.id, cid).items}, {"first", "0", "1"},
                         diagnostic)

    def test_concurrent_distinct_messages_are_saved_once(self):
        self._distinct_messages_race()

    def test_distinct_messages_race_diagnostic_does_not_hide_unexpected_refusals(self):
        original = WorkspaceStore.save_draft
        for cause_type in ("sqlite", "filesystem"):
            with self.subTest(cause_type=cause_type):
                def injected(store, project_id, conversation_id, message_id, body, *, new_conversation,
                             cause_type=cause_type):
                    if new_conversation or body != "0":
                        return original(store, project_id, conversation_id, message_id, body,
                                        new_conversation=new_conversation)
                    if cause_type == "sqlite":
                        cause = sqlite3.OperationalError("PRIVATE synthetic cause")
                        cause.sqlite_errorcode = 5
                        cause.sqlite_errorname = "SQLITE_BUSY"
                    else:
                        cause = PermissionError(13, "PRIVATE synthetic path")
                        cause.winerror = 5
                    try:
                        raise cause
                    except (OSError, sqlite3.Error) as error:
                        raise WorkspaceError("PRIVATE synthetic refusal") from error

                with (patch.object(WorkspaceStore, "save_draft", injected),
                      self.assertRaises(AssertionError) as failed):
                    self._distinct_messages_race()
                detail = str(failed.exception)
                for field in ('"worker": 0', '"worker": 1', '"phase": "save_draft"',
                              '"elapsed_ms":', '"cause_site":', "WorkspaceError", "injected"):
                    self.assertIn(field, detail)
                self.assertNotIn("PRIVATE", detail)
                if cause_type == "sqlite":
                    self.assertIn('"sqlite_errorcode": 5', detail)
                    self.assertIn("SQLITE_BUSY", detail)
                else:
                    self.assertIn("PermissionError", detail)
                    self.assertIn('"errno": 13', detail)
                    self.assertIn('"winerror": 5', detail)

    def test_interrupted_first_schema_commit_leaves_final_absent_and_reopen_works(self):
        directory = self.root / "interrupted first open"
        final = directory / "workspace.sqlite3"
        self.assertFalse(directory.exists())
        # Run the real initializer in a separate interpreter. Terminating the
        # process before SQLite commits avoids every ordinary finally/rollback
        # path; the connection sees the newly initialized, still-private schema.
        worker = """
import json
import os
import sqlite3
import sys
from pathlib import Path

from project_controller.workspace_store import WorkspaceStore

connect = sqlite3.connect

class InterruptedCommit(sqlite3.Connection):
    def commit(self):
        objects = self.execute("SELECT COUNT(*) FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'").fetchone()[0]
        print(json.dumps({
            "schema_objects": objects,
            "user_version": self.execute("PRAGMA user_version").fetchone()[0],
            "application_id": self.execute("PRAGMA application_id").fetchone()[0],
            "in_transaction": self.in_transaction,
        }), flush=True)
        os._exit(73)

def interrupted_connect(*args, **kwargs):
    return connect(*args, **kwargs, factory=InterruptedCommit)

sqlite3.connect = interrupted_connect
WorkspaceStore(Path(sys.argv[1]))
raise SystemExit(90)
"""
        process = subprocess.run([sys.executable, "-B", "-c", worker, str(directory)],
                                 cwd=Path(__file__).resolve().parents[1], capture_output=True,
                                 timeout=20, check=False)
        self.assertEqual((process.returncode, process.stderr), (73, b""))
        transaction = json.loads(process.stdout)
        self.assertEqual(transaction, {"schema_objects": 5, "user_version": 1,
                                       "application_id": 0x50435731, "in_transaction": True})
        facts = {"interruption": transaction, "process_exit": process.returncode,
                 "final_existed": final.exists(), "final_bytes": final.stat().st_size if final.exists() else None,
                 "final_journal_existed": final.with_name(final.name + "-journal").exists()}
        remnants = {path: (path.stat(), path.read_bytes()) for path in directory.iterdir()}
        reopened = None
        try:
            reopened = WorkspaceStore(directory)
        except WorkspaceError as error:
            facts["reopen_error"] = _worker_error(error)
        facts["reopened"] = reopened is not None
        # Do not repair or delete an unknown database: the final name should
        # never have been published before the first successful schema commit.
        self.assertEqual((facts["final_existed"], facts["reopened"]), (False, True),
                         json.dumps(facts, sort_keys=True))
        self.assertIsNotNone(reopened)
        self.assertTrue(remnants)
        for path, (stamp, content) in remnants.items():
            current = path.stat()
            self.assertEqual((current.st_dev, current.st_ino), (stamp.st_dev, stamp.st_ino))
            self.assertEqual(path.read_bytes(), content)
        self.assertEqual(reopened.projects().items, ())
        project = reopened.add_project(str(self.first))
        cid = uid()
        message = reopened.save_draft(project.id, cid, uid(), "after interruption", new_conversation=True)
        self.assertEqual(WorkspaceStore(directory).messages(project.id, cid).items, (message,))

    def test_first_initialization_write_commit_and_lost_commit_failures_do_not_publish(self):
        original = sqlite3.connect

        class FailedDDL(sqlite3.Connection):
            def execute(self, statement, *args, **kwargs):
                if statement.startswith("CREATE TABLE projects"):
                    raise sqlite3.OperationalError("fixture schema write failed")
                return super().execute(statement, *args, **kwargs)

        class FailedCommit(sqlite3.Connection):
            def commit(self):
                raise sqlite3.OperationalError("fixture initial commit failed")

        class LostCommit(sqlite3.Connection):
            def commit(self):
                super().commit()
                raise sqlite3.OperationalError("fixture initial commit acknowledgement lost")

        for factory in (FailedDDL, FailedCommit, LostCommit):
            with self.subTest(failure=factory.__name__):
                directory = self.root / factory.__name__
                final = directory / "workspace.sqlite3"

                def connect(*args, _factory=factory, **kwargs):
                    return original(*args, **kwargs, factory=_factory)

                with (patch("project_controller.workspace_store.sqlite3.connect", side_effect=connect),
                      self.assertRaises(WorkspaceError)):
                    WorkspaceStore(directory)
                self.assertFalse(final.exists(), "Initial schema was not confirmed for publication")
                self.assertEqual(WorkspaceStore(directory).projects().items, ())

    def test_first_open_preserves_all_existing_orphan_sidecars(self):
        for suffix in ("-journal", "-wal", "-shm"):
            with self.subTest(suffix=suffix):
                directory = self.root / ("orphan" + suffix)
                directory.mkdir(mode=0o700)
                final = directory / "workspace.sqlite3"
                sidecar = final.with_name(final.name + suffix)
                sidecar.write_bytes(b"existing recovery bytes")
                os.chmod(sidecar, 0o600)
                before = sidecar.stat()
                with self.assertRaises(WorkspaceError):
                    WorkspaceStore(directory)
                self.assertFalse(final.exists())
                self.assertEqual(sidecar.read_bytes(), b"existing recovery bytes")
                after = sidecar.stat()
                self.assertEqual((after.st_dev, after.st_ino), (before.st_dev, before.st_ino))
                self.assertEqual(set(directory.iterdir()), {sidecar})

    def test_abrupt_process_before_and_after_atomic_publication(self):
        worker = """
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from project_controller import workspace_store

stage = sys.argv[2]
publish = workspace_store._publish_no_replace

def interrupted(temp, final, parent):
    with closing(sqlite3.connect(temp.as_uri() + "?mode=ro", uri=True)) as db:
        facts = {
            "committed_version": db.execute("PRAGMA user_version").fetchone()[0],
            "application_id": db.execute("PRAGMA application_id").fetchone()[0],
            "quick_check": db.execute("PRAGMA quick_check(1)").fetchone()[0],
            "schema_objects": db.execute("SELECT COUNT(*) FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'").fetchone()[0],
        }
    info = temp.stat()
    facts.update(final_absent_before=not final.exists(), temp_links=info.st_nlink)
    if stage == "after":
        publish(temp, final, parent)
        moved = final.stat()
        facts.update(temp_absent_after=not temp.exists(), final_links=moved.st_nlink,
                     same_file=(moved.st_dev, moved.st_ino) == (info.st_dev, info.st_ino))
    print(json.dumps(facts), flush=True)
    os._exit(74 if stage == "before" else 75)

workspace_store._publish_no_replace = interrupted
workspace_store.WorkspaceStore(Path(sys.argv[1]))
raise SystemExit(90)
"""
        for stage, exit_code in (("before", 74), ("after", 75)):
            with self.subTest(stage=stage):
                directory = self.root / ("publish-" + stage)
                final = directory / "workspace.sqlite3"
                process = subprocess.run([sys.executable, "-B", "-c", worker, str(directory), stage],
                                         cwd=Path(__file__).resolve().parents[1], capture_output=True,
                                         timeout=20, check=False)
                self.assertEqual((process.returncode, process.stderr), (exit_code, b""))
                expected = {"committed_version": 1, "application_id": 0x50435731, "quick_check": "ok",
                            "schema_objects": 5, "final_absent_before": True, "temp_links": 1}
                if stage == "after":
                    expected.update(temp_absent_after=True, final_links=1, same_file=True)
                self.assertEqual(json.loads(process.stdout), expected)
                self.assertEqual(final.exists(), stage == "after")
                remaining = list(directory.iterdir())
                self.assertEqual(len(remaining), 1)
                retained = remaining[0]
                stamp, content = retained.stat(), retained.read_bytes()
                reopened = WorkspaceStore(directory)
                self.assertEqual(reopened.projects().items, ())
                # A before-publication orphan is not silently promoted, removed,
                # or rewritten. After publication the exact final opens normally.
                actual = retained.stat()
                self.assertEqual((actual.st_dev, actual.st_ino), (stamp.st_dev, stamp.st_ino))
                self.assertEqual(retained.read_bytes(), content)
                self.assertEqual(final.stat().st_nlink, 1)
                self.assertEqual(retained == final, stage == "after")
                self.assertEqual(len(list(directory.iterdir())), 2 if stage == "before" else 1)

    def test_two_independent_first_openers_publish_one_unchanged_database(self):
        worker = """
import json
import sys
from pathlib import Path
from time import monotonic, sleep

from project_controller import workspace_store

ready, go = Path(sys.argv[2]), Path(sys.argv[3])
publish = workspace_store._publish_no_replace

def collide(temp, final, parent):
    if final.exists():
        raise AssertionError("fixture did not reach missing destination")
    ready.write_bytes(b"ready")
    deadline = monotonic() + 15
    while not go.exists():
        if monotonic() >= deadline:
            raise TimeoutError("fixture synchronization")
        sleep(0.01)
    try:
        publish(temp, final, parent)
    finally:
        # Keep either process from opening the winner until both actual
        # no-clobber calls returned (including the expected EEXIST).
        ready.with_suffix(".done").write_bytes(b"done")
        while not all((ready.parent / name).exists() for name in ("ready-a.done", "ready-b.done")):
            if monotonic() >= deadline:
                raise TimeoutError("fixture completion synchronization")
            sleep(0.01)

workspace_store._publish_no_replace = collide
store = workspace_store.WorkspaceStore(Path(sys.argv[1]))
info = store.path.stat()
print(json.dumps({"device": info.st_dev, "inode": info.st_ino, "links": info.st_nlink,
                  "projects": len(store.projects().items)}))
"""
        directory, sync = self.root / "competing first open", self.root / "publish synchronization"
        sync.mkdir()
        go = sync / "go"
        ready = [sync / "ready-a", sync / "ready-b"]
        processes = []
        reports = []
        try:
            for marker in ready:
                processes.append(subprocess.Popen(
                    [sys.executable, "-B", "-c", worker, str(directory), str(marker), str(go)],
                    cwd=Path(__file__).resolve().parents[1], stdout=subprocess.PIPE, stderr=subprocess.PIPE))
            deadline = monotonic() + 12
            while not all(marker.exists() for marker in ready) and monotonic() < deadline:
                if any(process.poll() is not None for process in processes):
                    break
                sleep(0.01)
            self.assertTrue(all(marker.exists() for marker in ready), "Both independent publishers must reach the boundary")
            self.assertFalse((directory / "workspace.sqlite3").exists())
            go.touch()
            for process in processes:
                out, err = process.communicate(timeout=20)
                self.assertEqual((process.returncode, err), (0, b""))
                reports.append(json.loads(out))
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                    process.communicate(timeout=10)
        store = WorkspaceStore(directory)
        info = store.path.stat()
        self.assertEqual(reports, [{"device": info.st_dev, "inode": info.st_ino, "links": 1, "projects": 0}]*2)
        self.assertEqual(set(directory.iterdir()), {store.path})
        created = store.add_project(str(self.first))
        self.assertEqual(WorkspaceStore(directory).projects().items, (created,))

    def test_competing_unknown_database_wins_name_but_is_never_reinitialized(self):
        directory = self.root / "unknown competing final"
        final = directory / "workspace.sqlite3"
        publish = workspace_store._publish_no_replace

        def unknown_winner(temp, destination, parent):
            with destination.open("xb") as file:
                file.write(b"existing different database")
            os.chmod(destination, 0o600)
            return publish(temp, destination, parent)

        with (patch.object(workspace_store, "_publish_no_replace", side_effect=unknown_winner) as attempt,
              self.assertRaises(WorkspaceError)):
            WorkspaceStore(directory)
        attempt.assert_called_once()
        stamp = final.stat()
        self.assertEqual(final.read_bytes(), b"existing different database")
        with self.assertRaises(WorkspaceError):
            WorkspaceStore(directory)
        current = final.stat()
        self.assertEqual((current.st_dev, current.st_ino), (stamp.st_dev, stamp.st_ino))
        self.assertEqual(final.read_bytes(), b"existing different database")
        self.assertEqual(set(directory.iterdir()), {final})

    def test_uncertain_publication_error_never_retries_or_removes_final(self):
        publish = workspace_store._publish_no_replace
        for after in (False, True):
            with self.subTest(after=after):
                directory = self.root / f"rename-error-{after}"
                final = directory / "workspace.sqlite3"

                def uncertain(temp, destination, parent, _after=after):
                    if _after:
                        publish(temp, destination, parent)
                    raise OSError("fixture uncertain publication")

                with (patch.object(workspace_store, "_publish_no_replace", side_effect=uncertain) as attempt,
                      self.assertRaises(WorkspaceError)):
                    WorkspaceStore(directory)
                attempt.assert_called_once()
                self.assertEqual(final.exists(), after)
                stamp = final.stat() if after else None
                reopened = WorkspaceStore(directory)
                self.assertEqual(reopened.projects().items, ())
                if stamp is not None:
                    self.assertEqual((reopened.path.stat().st_dev, reopened.path.stat().st_ino), (stamp.st_dev, stamp.st_ino))
                self.assertEqual(set(directory.iterdir()), {final})

    def test_unavailable_atomic_primitive_never_falls_back_or_blocks_existing_open(self):
        directory = self.root / "unsupported publication"
        final = directory / "workspace.sqlite3"
        unavailable = (patch.object(workspace_store.os, "rename", side_effect=OSError("fixture unsupported rename"))
                       if os.name == "nt" else patch.object(workspace_store.ctypes, "CDLL", return_value=object()))
        with unavailable:
            with self.assertRaises(WorkspaceError):
                WorkspaceStore(directory)
            self.assertFalse(final.exists())
            self.assertEqual(WorkspaceStore(self.data).projects().items, ())
        self.assertEqual(WorkspaceStore(directory).projects().items, ())

    def test_new_database_is_reopened_checked_and_not_published_if_unconfirmed(self):
        connect = sqlite3.connect

        class WrongSchema(sqlite3.Connection):
            def commit(self):
                super().commit()
                self.execute("PRAGMA user_version = 9")

        class WrongForeignKey(sqlite3.Connection):
            def commit(self):
                super().commit()
                self.execute("PRAGMA foreign_keys = OFF")
                self.execute("INSERT INTO conversations(id, project_id, title, created_at) VALUES(?, ?, ?, ?)",
                             (uid(), uid(), "fixture", "2026-01-01T00:00:00+00:00"))

        class FailedQuickCheck(sqlite3.Connection):
            def execute(self, statement, *args, **kwargs):
                if statement == "PRAGMA quick_check(1)":
                    return super().execute("SELECT 'fixture integrity failure'")
                return super().execute(statement, *args, **kwargs)

        for factory in (WrongSchema, WrongForeignKey, FailedQuickCheck):
            with self.subTest(validation=factory.__name__):
                directory = self.root / factory.__name__
                final = directory / "workspace.sqlite3"

                def open_db(*args, _factory=factory, **kwargs):
                    return connect(*args, **kwargs, factory=_factory)

                with (patch("project_controller.workspace_store.sqlite3.connect", side_effect=open_db),
                      self.assertRaises(WorkspaceError)):
                    WorkspaceStore(directory)
                self.assertFalse(final.exists())
                self.assertEqual(WorkspaceStore(directory).projects().items, ())

    def test_replaced_sibling_is_never_published_or_deleted(self):
        directory = self.root / "changed sibling"
        final = directory / "workspace.sqlite3"
        moved = self.root / "retained-owned.sqlite3"
        initialize = WorkspaceStore._initialize_sibling
        replacement = []

        def replaced(instance, location, parent):
            initialize(instance, location, parent)
            location.path.rename(moved)
            location.path.write_bytes(b"another file")
            os.chmod(location.path, 0o600)
            replacement.append(location.path)

        with (patch.object(WorkspaceStore, "_initialize_sibling", replaced),
              self.assertRaises(WorkspaceError)):
            WorkspaceStore(directory)
        self.assertFalse(final.exists())
        self.assertTrue(moved.is_file())
        self.assertEqual(len(replacement), 1)
        self.assertEqual(replacement[0].read_bytes(), b"another file")
        WorkspaceStore(directory)
        self.assertEqual(replacement[0].read_bytes(), b"another file")

    def test_changed_parent_cannot_publish_or_remove_other_file(self):
        directory = self.root / "changed parent"
        moved = self.root / "retained directory"
        initialize = WorkspaceStore._initialize_sibling
        replacement = []

        def replaced(instance, location, parent):
            initialize(instance, location, parent)
            # Windows directory pinning may refuse the rename itself.
            directory.rename(moved)
            directory.mkdir(mode=0o700)
            location.path.write_bytes(b"not the owned sibling")
            os.chmod(location.path, 0o600)
            replacement.append(location.path)

        with (patch.object(WorkspaceStore, "_initialize_sibling", replaced),
              self.assertRaises(WorkspaceError)):
            WorkspaceStore(directory)
        self.assertFalse((directory / "workspace.sqlite3").exists())
        self.assertFalse((moved / "workspace.sqlite3").exists())
        if replacement:
            self.assertEqual(replacement[0].read_bytes(), b"not the owned sibling")
            self.assertTrue(moved.joinpath(replacement[0].name).is_file())
        else:
            self.assertEqual(os.name, "nt")
            self.assertFalse(moved.exists())

    def test_orphan_final_journal_appearing_before_publication_is_preserved(self):
        directory = self.root / "late orphan"
        final = directory / "workspace.sqlite3"
        journal = final.with_name(final.name + "-journal")
        initialize = WorkspaceStore._initialize_sibling

        def late_journal(instance, location, parent):
            initialize(instance, location, parent)
            journal.write_bytes(b"unknown recovery data")
            os.chmod(journal, 0o600)

        with (patch.object(WorkspaceStore, "_initialize_sibling", late_journal),
              self.assertRaises(WorkspaceError)):
            WorkspaceStore(directory)
        self.assertFalse(final.exists())
        self.assertEqual(journal.read_bytes(), b"unknown recovery data")
        with self.assertRaises(WorkspaceError):
            WorkspaceStore(directory)
        self.assertEqual(journal.read_bytes(), b"unknown recovery data")

    def test_incompatible_schema_and_corrupt_file_are_never_reinitialized(self):
        with fixture_connection(self.store.path) as db:
            db.execute("PRAGMA user_version=9")
        original = self.store.path.read_bytes()
        with self.assertRaises(WorkspaceError):
            WorkspaceStore(self.data)
        self.assertEqual(self.store.path.read_bytes(), original)
        self.store.path.write_bytes(b"not SQLite")
        with self.assertRaises(WorkspaceError):
            WorkspaceStore(self.data)
        self.assertEqual(self.store.path.read_bytes(), b"not SQLite")

    def test_extra_schema_object_and_private_permissions(self):
        if os.name != "nt":
            self.assertEqual(self.store.path.stat().st_mode & 0o077, 0)
            self.assertEqual(self.data.stat().st_mode & 0o077, 0)
        with fixture_connection(self.store.path) as db:
            # sqliteX is not the reserved sqlite_ prefix.
            db.execute("CREATE TABLE sqliteX(a TEXT)")
        original = self.store.path.read_bytes()
        with self.assertRaises(WorkspaceError):
            WorkspaceStore(self.data)
        self.assertEqual(self.store.path.read_bytes(), original)

    def test_redirected_project_or_storage_is_not_followed(self):
        target = self.root / "redirect"
        try:
            target.symlink_to(self.first, target_is_directory=True)
        except (OSError, NotImplementedError):
            # Some Windows accounts cannot create links; still reject a file
            # used as a directory, without changing its contents.
            target.write_text("untouched")
        with self.assertRaises(WorkspaceError):
            self.store.add_project(str(target))
        with self.assertRaises(WorkspaceError):
            WorkspaceStore(target / "data")
        self.assertFalse((self.first / "data").exists())

    def test_missing_database_during_session_is_not_created_again(self):
        self.store.path.unlink()
        with self.assertRaises(WorkspaceError):
            self.store.projects()
        self.assertFalse(self.store.path.exists())

    def test_unsafe_database_file_or_sidecar_is_rejected(self):
        outside = self.root / "unrelated.txt"
        outside.write_text("untouched")
        try:
            os.link(outside, self.store.path.with_name(self.store.path.name + "-journal"))
        except (OSError, NotImplementedError):
            # Windows filesystems without hardlinks still exercise directory validation.
            self.store.path.with_name(self.store.path.name + "-journal").mkdir()
        with self.assertRaises(WorkspaceError):
            self.store.projects()
        self.assertEqual(outside.read_text(), "untouched")

    def _journal_metadata(self, path, **changes):
        path.write_bytes(b"synthetic rollback journal metadata witness")
        path.chmod(0o600)
        info = path.lstat()
        path.unlink()
        fields = {name: getattr(info, name) for name in dir(info) if name.startswith("st_")}
        return SimpleNamespace(**(fields | changes))

    def test_disappearing_private_delete_journal_does_not_refuse_real_draft(self):
        project = self.store.add_project(str(self.first))
        journal = self.store.path.with_name(self.store.path.name + "-journal")
        disappearing = self._journal_metadata(journal, st_nlink=0)
        original = Path.lstat
        observations = []
        def observed(path, *args, **kwargs):
            if path == journal:
                observations.append(path)
                if len(observations) == 1:
                    return disappearing
            return original(path, *args, **kwargs)
        conversation, message_id = uid(), uid()
        with (patch.object(Path, "lstat", observed),
              patch.object(workspace_store.sqlite3, "connect", wraps=sqlite3.connect) as connections):
            saved = self.store.save_draft(project.id, conversation, message_id, "Journal removed safely",
                                          new_conversation=True)
            connections.assert_called_once()
        self.assertEqual(saved.id, message_id)
        self.assertGreaterEqual(len(observations), 2)
        reopened = WorkspaceStore(self.data)
        self.assertEqual([m.body for m in reopened.messages(project.id, conversation).items],
                         ["Journal removed safely"])

    def test_journal_recheck_never_accepts_unsafe_observations(self):
        journal = self.store.path.with_name(self.store.path.name + "-journal")
        base = vars(self._journal_metadata(journal))
        regular = SimpleNamespace(**(base | {"st_nlink": 1}))
        zero = SimpleNamespace(**(base | {"st_nlink": 0}))
        unsafe = [
            {"st_nlink": 2}, {"st_mode": stat.S_IFDIR | 0o700, "st_nlink": 0},
            {"st_mode": stat.S_IFLNK | 0o777, "st_nlink": 0}, {"st_ino": 0, "st_nlink": 0},
            {"st_file_attributes": stat.FILE_ATTRIBUTE_REPARSE_POINT, "st_nlink": 0},
        ]
        if os.name != "nt":
            unsafe.extend(({"st_mode": stat.S_IFREG | 0o644, "st_nlink": 0},
                           {"st_uid": os.getuid() + 1, "st_nlink": 0}))
        cases = []
        for bad in unsafe:
            invalid = SimpleNamespace(**(base | bad))
            cases.extend(((journal, [invalid], False, 1),
                          (journal, [zero, invalid], False, 2)))
        cases.extend(((journal, [zero, zero], False, 2),
                      (journal, [zero, regular], True, 2),
                      (journal, [regular], True, 1),
                      (journal, [zero, PermissionError("fixture")], False, 2)))
        for suffix in ("-wal", "-shm"):
            cases.append((self.store.path.with_name(self.store.path.name + suffix), [zero], False, 1))
        original = Path.lstat
        for index, (sidecar, values, permitted, count) in enumerate(cases):
            seen = []
            def observed(path, *args, _sidecar=sidecar, _values=values, _seen=seen, **kwargs):
                if path == _sidecar:
                    _seen.append(path)
                    if len(_seen) <= len(_values):
                        info = _values[len(_seen)-1]
                        if isinstance(info, Exception):
                            raise info
                        return info
                return original(path, *args, **kwargs)
            with (self.subTest(case=index), patch.object(Path, "lstat", observed),
                  patch.object(workspace_store.sqlite3, "connect", wraps=sqlite3.connect) as connections):
                if permitted:
                    self.assertEqual(self.store.projects().items, ())
                    connections.assert_called_once()
                else:
                    with self.assertRaises(WorkspaceError):
                        self.store.projects()
                    connections.assert_not_called()
                    self.assertEqual(len(seen), count)
        self.assertEqual(self.store.projects().items, ())

    def test_first_open_cannot_reclassify_an_orphan_as_transient_journal(self):
        directory = self.root / "unlinked-orphan"
        directory.mkdir(mode=0o700)
        final = directory / "workspace.sqlite3"
        journal = final.with_name(final.name + "-journal")
        journal.write_bytes(b"existing orphan recovery bytes")
        journal.chmod(0o600)
        info = journal.lstat()
        fields = {name: getattr(info, name) for name in dir(info) if name.startswith("st_")}
        zero = SimpleNamespace(**(fields | {"st_nlink": 0}))
        original_stat, original_lstat = os.stat, Path.lstat
        seen = []
        def observed_stat(path, *args, **kwargs):
            if path == journal.name and kwargs.get("dir_fd") is not None:
                seen.append(path)
                return zero
            return original_stat(path, *args, **kwargs)
        def observed_lstat(path, *args, **kwargs):
            if path == journal:
                seen.append(path)
                return zero
            return original_lstat(path, *args, **kwargs)
        with (patch.object(os, "stat", observed_stat), patch.object(Path, "lstat", observed_lstat),
              self.assertRaises(WorkspaceError)):
            WorkspaceStore(directory)
        self.assertEqual(len(seen), 1)
        self.assertFalse(final.exists())
        self.assertEqual(journal.read_bytes(), b"existing orphan recovery bytes")
        self.assertEqual(set(directory.iterdir()), {journal})

    def test_path_validation_is_metadata_only(self):
        (self.first / "private.txt").write_text("never read")
        with (patch("pathlib.Path.iterdir", side_effect=AssertionError("source scan")),
              patch("pathlib.Path.open", side_effect=AssertionError("source read"))):
            project = self.store.add_project(str(self.first))
            self.assertTrue(self.store.project_available(project))
        for value in ("relative", "//server/share", "https://example.com/a", str(self.first / ".." / self.second.name)):
            with self.assertRaises(WorkspaceError):
                self.store.add_project(value)

    def test_empty_or_orphaned_database_is_not_recreated(self):
        self.store.path.unlink()
        self.store.path.touch(mode=0o600)
        with self.assertRaises(WorkspaceError):
            WorkspaceStore(self.data)
        self.assertEqual(self.store.path.read_bytes(), b"")
        self.store.path.unlink()
        journal = self.store.path.with_name(self.store.path.name + "-journal")
        journal.write_bytes(b"old recovery data")
        os.chmod(journal, 0o600)
        with self.assertRaises(WorkspaceError):
            WorkspaceStore(self.data)
        self.assertFalse(self.store.path.exists())
        self.assertEqual(journal.read_bytes(), b"old recovery data")

    def test_database_replaced_with_hardlink_is_not_opened(self):
        outside = self.root / "other.sqlite3"
        outside.write_bytes(self.store.path.read_bytes())
        self.store.path.unlink()
        try:
            os.link(outside, self.store.path)
        except (OSError, NotImplementedError):
            self.store.path.mkdir()
        original = outside.read_bytes()
        with self.assertRaises(WorkspaceError):
            WorkspaceStore(self.data)
        self.assertEqual(outside.read_bytes(), original)

    def _damaged_fixture(self, case):
        store = WorkspaceStore(self.root / f"damaged-{case}")
        project = store.add_project(str(self.first))
        cid, mid = uid(), uid()
        store.save_draft(project.id, cid, mid, "literal", new_conversation=True)
        return store, project, cid, mid

    def _assert_bad_page(self, store, query):
        # SQLite's physical and relational checks can pass semantically bad rows.
        with fixture_connection(store.path) as db:
            self.assertEqual(db.execute("PRAGMA quick_check(1)").fetchall(), [("ok",)])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        original = store.path.read_bytes()
        reopened = WorkspaceStore(store.directory)
        with self.assertRaises(WorkspaceError):
            query(reopened)
        self.assertEqual(store.path.read_bytes(), original)

    def test_semantically_corrupted_message_fields_are_not_returned(self):
        for field, value in (("body", sqlite3.Binary(b"valid length blob")), ("body", "  "),
                             ("id", "invalid-message-id"), ("seq", 0),
                             ("saved_at", "2026-99-99T12:00:00+00:00")):
            with self.subTest(field=field, value=value):
                store, project, cid, mid = self._damaged_fixture(uid())
                with fixture_connection(store.path) as db:
                    db.execute(f"UPDATE messages SET {field}=? WHERE id=?", (value, mid))
                self._assert_bad_page(store, lambda opened, pid=project.id, cid=cid: opened.messages(pid, cid))

    def test_semantically_corrupted_conversation_fields_are_not_returned(self):
        for field, value in (("title", sqlite3.Binary(b"title")), ("title", "x" * 61),
                             ("title", "bad\nlabel"), ("seq", -1),
                             ("created_at", sqlite3.Binary(b"time"))):
            with self.subTest(field=field, value=value):
                store, project, cid, _ = self._damaged_fixture(uid())
                with fixture_connection(store.path) as db:
                    db.execute(f"UPDATE conversations SET {field}=? WHERE id=?", (value, cid))
                self._assert_bad_page(store, lambda opened, pid=project.id: opened.conversations(pid))
                with self.assertRaises(WorkspaceError):
                    store.messages(project.id, cid)

    def test_semantically_corrupted_project_fields_and_key_are_not_returned(self):
        for field, value in (("path", sqlite3.Binary(b"path")), ("path", "relative"),
                             ("path_key", "different"), ("device", "-1"), ("inode", "0"),
                             ("created_at", "not a timestamp"), ("seq", 0)):
            with self.subTest(field=field, value=value):
                store, project, _, _ = self._damaged_fixture(uid())
                with fixture_connection(store.path) as db:
                    db.execute(f"UPDATE projects SET {field}=? WHERE id=?", (value, project.id))
                self._assert_bad_page(store, lambda opened: opened.projects())
                with self.assertRaises(WorkspaceError):
                    store.conversations(project.id)

    def test_invalid_parent_ids_with_consistent_foreign_keys_are_rejected(self):
        store, project, cid, _ = self._damaged_fixture(uid())
        with fixture_connection(store.path) as db:
            db.execute("UPDATE projects SET id='bad-project' WHERE id=?", (project.id,))
            db.execute("UPDATE conversations SET project_id='bad-project' WHERE project_id=?", (project.id,))
            db.execute("UPDATE messages SET project_id='bad-project' WHERE project_id=?", (project.id,))
        self._assert_bad_page(store, lambda opened: opened.projects())

        store, project, cid, _ = self._damaged_fixture(uid())
        with fixture_connection(store.path) as db:
            db.execute("UPDATE conversations SET id='bad-conversation' WHERE id=?", (cid,))
            db.execute("UPDATE messages SET conversation_id='bad-conversation' WHERE conversation_id=?", (cid,))
        self._assert_bad_page(store, lambda opened: opened.conversations(project.id))

    def test_page_lookahead_and_exact_replay_validate_existing_records(self):
        store, project, cid, mid = self._damaged_fixture(uid())
        store.save_draft(project.id, cid, uid(), "new", new_conversation=False)
        with fixture_connection(store.path) as db:
            db.execute("UPDATE messages SET saved_at='bad-time' WHERE id=?", (mid,))
        self._assert_bad_page(store, lambda opened: opened.messages(project.id, cid, limit=1))
        original = store.path.read_bytes()
        with self.assertRaises(WorkspaceError):
            store.save_draft(project.id, cid, mid, "literal", new_conversation=True)
        self.assertEqual(store.path.read_bytes(), original)

    def test_replay_validates_parent_and_duplicate_project_key_not_retargeted(self):
        store, project, cid, mid = self._damaged_fixture(uid())
        with fixture_connection(store.path) as db:
            db.execute("UPDATE conversations SET title=? WHERE id=?", (sqlite3.Binary(b"title"), cid))
        original = store.path.read_bytes()
        with self.assertRaises(WorkspaceError):
            store.save_draft(project.id, cid, mid, "literal", new_conversation=True)
        self.assertEqual(store.path.read_bytes(), original)
        store, project, _, _ = self._damaged_fixture(uid())
        with fixture_connection(store.path) as db:
            db.execute("UPDATE projects SET path_key='bad-key' WHERE id=?", (project.id,))
        original = store.path.read_bytes()
        with self.assertRaises(WorkspaceError):
            store.add_project(str(self.first))
        self.assertEqual(store.path.read_bytes(), original)

    def test_corrupted_identity_at_same_path_cannot_be_silently_bypassed(self):
        store, project, _, _ = self._damaged_fixture(uid())
        with fixture_connection(store.path) as db:
            db.execute("UPDATE projects SET inode='0' WHERE id=?", (project.id,))
        original = store.path.read_bytes()
        with self.assertRaises(WorkspaceError):
            store.add_project(str(self.first))
        self.assertEqual(store.path.read_bytes(), original)

    def _same_id_race(self, bodies):
        store = WorkspaceStore(self.root / uid())
        project = store.add_project(str(self.first))
        cid, mid = uid(), uid()
        results, refused = [], []
        barrier = threading.Barrier(2)
        observations = [{"worker": index, "outcome": "pending"} for index in range(len(bodies))]

        def write(index, body):
            started = perf_counter()
            observed = {"worker": index, "phase": "barrier", "outcome": "unfinished"}
            try:
                barrier.wait(timeout=5)
                observed["phase"] = "save_draft"
                results.append(store.save_draft(project.id, cid, mid, body, new_conversation=True))
                observed["outcome"] = "saved"
            except WorkspaceError as error:
                conflict = _is_message_conflict(error)
                refused.append(conflict)
                observed.update(outcome="refused", expected_conflict=conflict, **_worker_error(error))
            except Exception as error:
                observed.update(outcome="unexpected", **_worker_error(error))
            finally:
                observed["elapsed_ms"] = round((perf_counter() - started) * 1000, 3)
                observations[index] = observed

        threads = [threading.Thread(target=write, args=(index, body)) for index, body in enumerate(bodies)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
            self.assertFalse(thread.is_alive(), json.dumps(observations))
        diagnostic = json.dumps(observations)
        self.assertTrue(all(item["outcome"] in ("saved", "refused") for item in observations), diagnostic)
        if bodies[0] == bodies[1]:
            self.assertEqual(len(results), 2, diagnostic)
            self.assertEqual(results[0], results[1], diagnostic)
            self.assertEqual(refused, [], diagnostic)
        else:
            self.assertEqual(len(results), 1, diagnostic)
            self.assertEqual(len(refused), 1, diagnostic)
            self.assertEqual(refused, [True], diagnostic)
        self.assertEqual(store.messages(project.id, cid).items, (results[0],), diagnostic)

    def test_same_id_concurrent_exact_replays_and_conflicts(self):
        for bodies in (("same", "same"), ("first", "different")):
            with self.subTest(bodies=bodies):
                self._same_id_race(bodies)

    def test_same_id_race_diagnostic_does_not_hide_unexpected_refusals(self):
        # Synthetic errors exercise the test's oracle/diagnostic, not SQLite's
        # actual busy behaviour (covered by test_busy_write_preserves_committed_records_and_can_retry).
        original = WorkspaceStore.save_draft
        for bodies, cause_type in ((("same", "same"), "sqlite"), (("first", "different"), "sqlite"),
                                   (("first", "different"), "filesystem")):
            with self.subTest(bodies=bodies, cause_type=cause_type):
                first = threading.Event()
                lock = threading.Lock()

                def injected(store, *args, first=first, lock=lock, cause_type=cause_type, **kwargs):
                    # Only one call is refused. No simulated timeout or write retry.
                    with lock:
                        reject = not first.is_set()
                        first.set()
                    if reject:
                        if cause_type == "sqlite":
                            cause = sqlite3.OperationalError("PRIVATE synthetic cause")
                            cause.sqlite_errorcode = 5
                            cause.sqlite_errorname = "SQLITE_BUSY"
                        else:
                            cause = PermissionError(13, "PRIVATE synthetic path")
                            cause.winerror = 5
                        raise WorkspaceError("PRIVATE synthetic refusal") from cause
                    return original(store, *args, **kwargs)

                with patch.object(WorkspaceStore, "save_draft", new=injected), self.assertRaises(AssertionError) as failed:
                    self._same_id_race(bodies)
                detail = str(failed.exception)
                self.assertIn("WorkspaceError", detail)
                self.assertIn('"worker": 0', detail)
                self.assertIn('"worker": 1', detail)
                self.assertIn('"elapsed_ms":', detail)
                self.assertNotIn("PRIVATE", detail)
                if cause_type == "sqlite":
                    self.assertIn("OperationalError", detail)
                    self.assertIn('"sqlite_errorcode": 5', detail)
                    self.assertIn("SQLITE_BUSY", detail)
                else:
                    self.assertIn("PermissionError", detail)
                    self.assertIn('"errno": 13', detail)
                    self.assertIn('"winerror": 5', detail)

    def test_history_cursor_stays_stable_during_new_inserts(self):
        project = self.store.add_project(str(self.first))
        cid = uid()
        for index in range(5):
            self.store.save_draft(project.id, cid, uid(), str(index), new_conversation=index == 0)
        first = self.store.messages(project.id, cid, limit=2)
        self.store.save_draft(project.id, cid, uid(), "later", new_conversation=False)
        second = self.store.messages(project.id, cid, before=first.next_before, limit=2)
        third = self.store.messages(project.id, cid, before=second.next_before, limit=2)
        self.assertEqual([m.body for m in first.items + second.items + third.items], ["4", "3", "2", "1", "0"])
        self.assertIsNone(third.next_before)

    def test_existing_ancestors_are_never_passed_to_mkdir(self):
        target = self.root / "missing parent" / "workspace-v1"
        original = Path.mkdir
        calls = []

        def windows_like_mkdir(path, *args, **kwargs):
            calls.append(path)
            try:
                path.lstat()
            except FileNotFoundError:
                return original(path, *args, **kwargs)
            # Windows may report ACCESS_DENIED instead of FILE_EXISTS for C:\.
            denied = PermissionError("fixture WinError 5")
            denied.winerror = 5
            raise denied

        with patch.object(Path, "mkdir", windows_like_mkdir):
            opened = WorkspaceStore(target)
            self.assertTrue(opened.path.is_file())
            self.assertEqual(calls, [target.parent, target])
            calls.clear()
            WorkspaceStore(target)
            self.assertEqual(calls, [])

    def test_competing_directory_creation_rechecks_the_result(self):
        target = self.root / "competing" / "workspace-v1"
        original = Path.mkdir

        def competing(path, *args, **kwargs):
            if path == target:
                original(path, *args, **kwargs)
                raise FileExistsError("fixture competing directory creation")
            return original(path, *args, **kwargs)

        with patch.object(Path, "mkdir", competing):
            self.assertTrue(WorkspaceStore(target).path.is_file())

        unsafe = self.root / "competing-file"
        def competing_file(path, *args, **kwargs):
            if path == unsafe:
                path.write_bytes(b"untouched")
                raise FileExistsError("fixture competing non-directory")
            return original(path, *args, **kwargs)

        with patch.object(Path, "mkdir", competing_file), self.assertRaises(WorkspaceError):
            WorkspaceStore(unsafe)
        self.assertEqual(unsafe.read_bytes(), b"untouched")

    def test_failed_metadata_does_not_trigger_directory_creation(self):
        target = self.root / "denied"
        original = Path.lstat

        def inaccessible(path, *args, **kwargs):
            if path == target:
                raise PermissionError("fixture cannot inspect directory")
            return original(path, *args, **kwargs)

        with (patch.object(Path, "lstat", inaccessible),
              patch.object(Path, "mkdir", autospec=True) as mkdir,
              self.assertRaises(WorkspaceError)):
            WorkspaceStore(target)
        mkdir.assert_not_called()
        self.assertFalse(target.exists())

    def test_platform_data_path_never_uses_selected_project(self):
        with patch.dict(os.environ, {"XDG_DATA_HOME": str(self.root), "LOCALAPPDATA": str(self.root)}):
            self.assertEqual(workspace_directory().parent.parent, self.root)
