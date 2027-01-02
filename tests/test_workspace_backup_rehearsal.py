"""Synthetic offline backup/recovery acceptance; never use the real workspace."""

import errno
import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from workspace_sqlite_fixture import fixture_connection, require_explicit_sqlite_close

from examples import rehearse_workspace_backup as rehearsal
from project_controller.workspace_store import WorkspaceError, WorkspaceStore

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "rehearse_workspace_backup.py"


def contents(path):
    return hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_size, path.stat().st_mtime_ns


class WorkspaceBackupRehearsalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        require_explicit_sqlite_close(self)
        self.root = Path(temporary.name).resolve()
        self.fixture = rehearsal.create_fixture(self.root)
        self.source = self.fixture.store.path
        self.last = self.root / "last-good" / "workspace.sqlite3"
        self.before = rehearsal.read_snapshot(self.source.parent)
        self.assertEqual(self.before.counts, (3, 6, 24))
        original = contents(self.source)
        self.initial = rehearsal.copy_verified(self.root, [self.before])
        self.assertEqual(self.initial.snapshot, self.before)
        self.assertEqual(contents(self.source), original)
        self.assertEqual(rehearsal.read_snapshot(self.last.parent), self.before)

    def assert_preserved(self, prior, source):
        self.assertEqual(contents(self.last), prior)
        self.assertEqual(contents(self.source), source)
        self.assertEqual(rehearsal.read_snapshot(self.last.parent), self.before)

    def append(self):
        self.fixture.add_conversation("Новая беседа после резервной копии 📚\nДанные сохранены.")
        return rehearsal.read_snapshot(self.source.parent)

    def test_online_backup_between_real_commits_and_restore_in_separate_directory(self):
        result = rehearsal.copy_during_write(self.fixture, self.before)
        self.assertGreater(result.remaining_at_write, 0)
        self.assertGreater(result.total_at_write, result.remaining_at_write)
        self.assertEqual(result.after.counts, (3, 7, 25))
        self.assertEqual(rehearsal.read_snapshot(self.source.parent), result.after)
        self.assertIn(result.backup.snapshot, (self.before, result.after))
        self.assertEqual(rehearsal.read_snapshot(self.last.parent), result.backup.snapshot)
        self.assertEqual(result.backup.bytes_written, self.last.stat().st_size)
        self.assertEqual(result.backup.sha256, hashlib.sha256(self.last.read_bytes()).hexdigest())
        self.assertTrue(all(WorkspaceStore.project_available(p) for p in result.backup.snapshot.projects))
        self.assertTrue(any("🐈" in m.body and "\n" in m.body for m in result.backup.snapshot.messages))

        damaged = self.root / "damaged"
        damaged.mkdir(mode=0o700)
        damaged_file = damaged / "workspace.sqlite3"
        damaged_file.touch(mode=0o600)
        shutil.copyfile(self.last, damaged_file)
        with damaged_file.open("r+b") as stream:
            stream.truncate(100)
        lost = contents(damaged_file)
        original, backup = contents(self.source), contents(self.last)
        with self.assertRaises((WorkspaceError, sqlite3.Error)):
            rehearsal.read_snapshot(damaged)
        restored = rehearsal.restore_separate(self.root, result.backup.snapshot, expected_sha256=result.backup.sha256)
        self.assertEqual(restored, result.backup.snapshot)
        self.assertEqual(rehearsal.read_snapshot(self.root / "restored"), restored)
        self.assertEqual(hashlib.sha256((self.root / "restored" / "workspace.sqlite3").read_bytes()).hexdigest(), backup[0])
        self.assertEqual((contents(self.source), contents(self.last), contents(damaged_file)), (original, backup, lost))
        # The existing restored instance is not an implicit overwrite target.
        with self.assertRaises((OSError, WorkspaceError)):
            rehearsal.restore_separate(self.root, result.backup.snapshot, expected_sha256=result.backup.sha256)
        self.assertEqual(rehearsal.read_snapshot(self.root / "restored"), restored)

    def test_missing_concurrent_boundary_cannot_replace_the_last_good_copy(self):
        expected = self.append()
        prior, source = contents(self.last), contents(self.source)
        actual_connect = sqlite3.connect

        class OneStepBackup(sqlite3.Connection):
            def backup(self, target, **kwargs):
                # Use real SQLite, but finish in one step so there is no
                # unfinished-page boundary at which to coordinate a writer.
                return super().backup(target, **{**kwargs, "pages": -1})

        def connect(*args, **kwargs):
            return actual_connect(*args, **kwargs, factory=OneStepBackup)

        with (patch.object(sqlite3, "connect", side_effect=connect), self.assertRaises(WorkspaceError)):
            rehearsal.copy_during_write(self.fixture, expected)
        self.assert_preserved(prior, source)
        self.assertEqual(rehearsal.read_snapshot(self.source.parent), expected)

    def test_real_sqlite_full_cancel_and_os_publication_failure_preserve_last_good(self):
        expected = self.append()
        prior, source = contents(self.last), contents(self.source)
        observed = []

        def cancel(status, remaining, total):
            observed.append((status, remaining, total))
            if status == 0 and 0 < remaining < total:
                raise InterruptedError("explicit fixture cancellation")

        with self.assertRaises(InterruptedError):
            rehearsal.copy_verified(self.root, [expected], progress=cancel)
        self.assertTrue(any(status == 0 and 0 < remaining < total for status, remaining, total in observed))
        self.assert_preserved(prior, source)
        observed.clear()
        with self.assertRaises(sqlite3.OperationalError) as failure:
            rehearsal.copy_verified(self.root, [expected], page_limit=1,
                                    progress=lambda *args: observed.append(args))
        self.assertIn(13, [item[0] for item in observed])  # SQLITE_FULL, even on Python 3.10.
        self.assertEqual(getattr(failure.exception, "sqlite_errorcode", 13), 13)
        self.assert_preserved(prior, source)
        with (patch.object(rehearsal.os, "replace", side_effect=OSError(errno.ENOSPC, "fixture publish full")) as publish,
              self.assertRaises(OSError) as failure):
            rehearsal.copy_verified(self.root, [expected])
        self.assertEqual(failure.exception.errno, errno.ENOSPC)
        publish.assert_called_once()
        self.assert_preserved(prior, source)
        self.assertEqual(list(self.root.glob(".backup-trial-*")), [])

    def test_corruption_unknown_schema_bad_rows_and_valid_but_incomplete_candidate_are_not_published(self):
        expected = self.append()
        prior, source = contents(self.last), contents(self.source)

        def alter(path, case):
            if case == "truncated":
                path.write_bytes(b"not a SQLite database")
                return
            with fixture_connection(path) as db:
                if case == "schema":
                    db.execute("PRAGMA user_version=9")
                elif case == "foreign-key":
                    db.execute("UPDATE messages SET conversation_id=? WHERE seq=1", (str(uuid4()),))
                elif case == "semantic":
                    db.execute("UPDATE messages SET body=? WHERE seq=1", (sqlite3.Binary(b"not text"),))
                else:
                    db.execute("DELETE FROM messages WHERE seq=(SELECT max(seq) FROM messages)")
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                self.assertEqual(bool(db.execute("PRAGMA foreign_key_check").fetchall()), case == "foreign-key")

        for case in ("truncated", "schema", "foreign-key", "semantic", "incomplete"):
            with self.subTest(case=case), self.assertRaises((WorkspaceError, sqlite3.Error)):
                rehearsal.copy_verified(self.root, [expected], alter_candidate=lambda path, case=case: alter(path, case))
            self.assert_preserved(prior, source)
        self.assertEqual(list(self.root.glob(".backup-trial-*")), [])

    def test_page_values_must_match_independent_sql_rows_even_when_counts_match(self):
        actual = WorkspaceStore.messages

        def changed_row(store, *args, **kwargs):
            page = actual(store, *args, **kwargs)
            if page.items:
                return replace(page, items=(replace(page.items[0], body="A different valid draft"), *page.items[1:]))
            return page

        prior, source = contents(self.last), contents(self.source)
        with (patch.object(WorkspaceStore, "messages", changed_row), self.assertRaises(WorkspaceError)):
            rehearsal.read_snapshot(self.last.parent)
        self.assert_preserved(prior, source)

    def test_abrupt_exit_before_and_after_publication_leaves_a_verified_copy(self):
        expected = self.append()
        prior, source = contents(self.last), contents(self.source)
        marker = self.root / "child-boundary.json"
        script = """
import json, os, sys
from pathlib import Path
from examples.rehearse_workspace_backup import copy_verified, read_snapshot
root=Path(sys.argv[1]); expected=read_snapshot(root/'source')
marker=root/'child-boundary.json'
def stop_in_backup(status, remaining, total):
    if status==0 and 0<remaining<total:
        marker.write_text(json.dumps({'phase':'copying','remaining':remaining,'total':total}),encoding='utf-8')
        os._exit(73)
if sys.argv[2]=='copying':
    copy_verified(root,[expected],progress=stop_in_backup)
    raise AssertionError('Expected interrupted copy')
receipt=copy_verified(root,[expected])
marker.write_text(json.dumps({'phase':'published','sha256':receipt.sha256}),encoding='utf-8')
os._exit(73)
"""
        def stop(mode):
            result = subprocess.run([sys.executable, "-B", "-c", script, str(self.root), mode], cwd=ROOT,
                                    capture_output=True, timeout=20, check=False)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (73, b"", b""))
            return json.loads(marker.read_bytes())

        interrupted = stop("copying")
        self.assertEqual(interrupted["phase"], "copying")
        self.assertGreater(interrupted["remaining"], 0)
        self.assertLess(interrupted["remaining"], interrupted["total"])
        self.assert_preserved(prior, source)
        abandoned = list(self.root.glob(".backup-trial-*"))
        self.assertTrue(abandoned)
        published = stop("published")
        self.assertEqual(published["phase"], "published")
        self.assertEqual(hashlib.sha256(self.last.read_bytes()).hexdigest(), published["sha256"])
        self.assertEqual(rehearsal.read_snapshot(self.last.parent), expected)
        self.assertEqual(contents(self.source), source)
        self.assertTrue(all(path.exists() for path in abandoned))  # Not swept as if owned by the new run.
        # The child lost its response after publishing; the independently
        # persisted digest and our already known input state, not the file's
        # self-report, are the evidence for the new copy.
        with self.assertRaises(WorkspaceError):
            rehearsal.restore_separate(self.root, expected, expected_sha256=self.initial.sha256)
        self.assertFalse((self.root / "restored").exists())
        self.assertEqual(rehearsal.restore_separate(self.root, expected, expected_sha256=published["sha256"]), expected)
        self.assertEqual(contents(self.source), source)

    def test_restore_publication_failure_leaves_no_empty_restored_instance(self):
        original, backup = contents(self.source), contents(self.last)
        with (patch.object(rehearsal.os, "replace", side_effect=OSError(errno.ENOSPC, "fixture restore full")) as publish,
              self.assertRaises(OSError) as failure):
            rehearsal.restore_separate(self.root, self.initial.snapshot, expected_sha256=self.initial.sha256)
        self.assertEqual(failure.exception.errno, errno.ENOSPC)
        publish.assert_called_once()
        self.assertFalse((self.root / "restored").exists())
        self.assertEqual((contents(self.source), contents(self.last)), (original, backup))

    def _assert_postpublication_change_refused(self, statement, params=()):
        original = contents(self.source)
        with fixture_connection(self.last) as db:
            db.execute(statement, params)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        changed = contents(self.last)
        self.assertNotEqual(rehearsal.read_snapshot(self.last.parent), self.initial.snapshot)
        self.assertNotEqual(changed[0], self.initial.sha256)
        with self.assertRaises(WorkspaceError):
            rehearsal.restore_separate(self.root, self.initial.snapshot, expected_sha256=self.initial.sha256)
        self.assertFalse((self.root / "restored").exists())
        self.assertEqual((contents(self.source), contents(self.last)), (original, changed))

    def test_postpublication_valid_row_deletion_is_not_a_verified_restore(self):
        self._assert_postpublication_change_refused("DELETE FROM messages WHERE seq=(SELECT max(seq) FROM messages)")

    def test_postpublication_valid_body_change_is_not_a_verified_restore(self):
        self._assert_postpublication_change_refused("UPDATE messages SET body=? WHERE seq=1", ("Valid but changed draft",))

    def test_restore_requires_both_independent_pins(self):
        new_snapshot = self.append()
        original, backup = contents(self.source), contents(self.last)
        for snapshot, digest in ((new_snapshot, self.initial.sha256), (self.initial.snapshot, "0" * 64)):
            with self.assertRaises(WorkspaceError):
                rehearsal.restore_separate(self.root, snapshot, expected_sha256=digest)
            self.assertFalse((self.root / "restored").exists())
            self.assertEqual((contents(self.source), contents(self.last)), (original, backup))
        self.assertEqual(rehearsal.restore_separate(self.root, self.initial.snapshot, expected_sha256=self.initial.sha256),
                         self.initial.snapshot)

    def test_invalid_last_good_cannot_create_empty_or_overwrite_restore(self):
        original = contents(self.source)
        with fixture_connection(self.last) as db:
            db.execute("PRAGMA user_version=7")
        bad = contents(self.last)
        with self.assertRaises((WorkspaceError, sqlite3.Error)):
            rehearsal.restore_separate(self.root, self.initial.snapshot, expected_sha256=self.initial.sha256)
        self.assertFalse((self.root / "restored").exists())
        self.assertEqual((contents(self.source), contents(self.last)), (original, bad))
        self.last.unlink()  # A separate synthetic missing-file case.
        with self.assertRaises(FileNotFoundError):
            rehearsal.restore_separate(self.root, self.initial.snapshot, expected_sha256=self.initial.sha256)
        self.assertFalse(self.last.exists())
        self.assertFalse((self.root / "restored").exists())
        self.assertEqual(contents(self.source), original)

    def test_example_standalone_uses_only_its_own_synthetic_workspace(self):
        with tempfile.TemporaryDirectory() as cwd:
            run = subprocess.run([sys.executable, "-B", str(EXAMPLE)], cwd=cwd,
                                 capture_output=True, timeout=20, check=False)
            self.assertEqual((run.returncode, run.stderr), (0, b""))
            self.assertEqual(list(Path(cwd).iterdir()), [])
            original = contents(self.source)
            refused = subprocess.run([sys.executable, "-B", str(EXAMPLE), str(self.source)], cwd=cwd,
                                     capture_output=True, timeout=20, check=False)
            self.assertEqual((refused.returncode, refused.stdout), (2, b""))
            self.assertTrue(refused.stderr)
            self.assertEqual(contents(self.source), original)
        report = json.loads(run.stdout)
        self.assertEqual(report["status"], "verified_synthetic_copy")
        self.assertEqual(report["source_counts_after_write"], [3, 7, 25])
        self.assertIn(report["copied_committed_state"], ("before", "after"))
        self.assertGreater(report["bytes"], 0)
        self.assertTrue(report["restored_separately"])
        self.assertFalse(report["production_migration"])
