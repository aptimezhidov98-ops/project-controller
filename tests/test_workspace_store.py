"""Real, local SQLite workspace contracts; no model, Git, or project file reads."""

import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

from workspace_sqlite_fixture import fixture_connection, require_explicit_sqlite_close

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

    def test_concurrent_distinct_messages_are_saved_once(self):
        project = self.store.add_project(str(self.first))
        cid = uid()
        self.store.save_draft(project.id, cid, uid(), "first", new_conversation=True)
        barrier = threading.Barrier(2)
        errors = []

        def write(body):
            try:
                barrier.wait(timeout=5)
                self.store.save_draft(project.id, cid, uid(), body, new_conversation=False)
            except Exception as error:
                errors.append(error)

        threads = [threading.Thread(target=write, args=(str(i),)) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual({m.body for m in self.store.messages(project.id, cid).items}, {"first", "0", "1"})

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
