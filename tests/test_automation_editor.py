"""Exercise the shared preview handler, pinned source and read-only CLI entry."""

import json
import os
import socket
import sqlite3
import subprocess
import tempfile
import unittest
from concurrent.futures import CancelledError
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path
from threading import Event
from unittest.mock import patch

from test_automation_draft import fixture
from test_quality_python import run_cli

from project_controller.automation_draft import AutomationError, encode_draft
from project_controller.automation_store import AutomationStore
from project_controller.workspace_store import WorkspaceError, WorkspaceStore


class AutomationEditorTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.first = self.root / "one" / "same-name"
        self.second = self.root / "two" / "same-name"
        self.first.mkdir(parents=True)
        self.second.mkdir(parents=True)
        self.registry = WorkspaceStore(self.root / "private")
        self.project = self.registry.add_project(str(self.first))
        self.other = self.registry.add_project(str(self.second))
        self.draft = fixture(project=self.project.id)
        self.source = AutomationStore(self.project, self.registry.directory, self.draft.scope).save(self.draft)

    def session(self):
        from project_controller.automation_editor import EditorDraft

        return EditorDraft.open(self.project, self.registry.directory, self.draft.scope, self.draft.name)

    def cli(self, *, project=None, labels=None, workspace=None, name=None, extra=()):
        flags = sum((["--allow-path", value] for value in (labels or self.draft.scope)), [])
        return run_cli(
            "automation-preview",
            "--workspace",
            workspace or self.registry.directory,
            "--project-id",
            project or self.project.id,
            "--draft",
            name or self.draft.name,
            *flags,
            *extra,
        )

    def test_graph_and_shared_public_cli_preview_no_side_effects(self):
        db = self.registry.path.read_bytes()
        files = set(self.registry.directory.iterdir())
        with (
            patch.object(subprocess, "Popen", side_effect=AssertionError("execution")),
            patch.object(socket, "socket", side_effect=AssertionError("network")),
            patch("project_controller.budget_ledger.reserve_locally", side_effect=AssertionError("reservation")),
        ):
            snapshot = self.session()
            result = snapshot.preview()
            code, out, err = self.cli()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), json.loads(json.dumps(asdict(result))))
        self.assertEqual(
            [(n.task_id, n.level, n.depends_on) for n in result.nodes],
            [("A", 0, ()), ("B", 1, ("A",)), ("C", 2, ("B",)), ("D", 0, ())],
        )
        self.assertEqual(
            [r.state for r in result.report.rows], ["hypothetical_only", "blocked", "blocked", "hypothetical_only"]
        )
        self.assertTrue(all(r.actual_output is None and r.price_estimate is None for r in result.report.rows))
        self.assertFalse(result.report.execution_enabled)
        self.assertEqual(self.registry.path.read_bytes(), db)
        self.assertEqual(set(self.registry.directory.iterdir()), files)
        self.assertEqual(tuple(self.first.iterdir()), ())

    def test_edit_whole_candidate_and_preserve_last_valid_on_error(self):
        snapshot = self.session()
        baseline = snapshot.preview()
        for task, parents in (
            ("A", ("C",)),
            ("B", ("missing",)),
            ("D", ("D",)),
            ("B", ("A", "A")),
            ("missing", ("A",)),
        ):
            with self.subTest(task=task, parents=parents), self.assertRaises(AutomationError):
                snapshot.edit_dependencies(task, parents)
            self.assertEqual(snapshot.preview(), baseline)
        altered = snapshot.edit_dependencies("D", ("C",))
        self.assertEqual(altered.preview().nodes[-1].depends_on, ("C",))
        self.assertEqual(altered.preview().report.rows[-1].state, "blocked")
        self.assertEqual(snapshot.preview(), baseline)
        # A concrete typed expected output cannot have its required ancestor removed.
        linked = fixture(project=self.project.id, all_code=True, name="linked")
        a, b = linked.nodes[0].operation, linked.nodes[1].operation
        consumer = replace(b, materials=(replace(b.materials[0], path=a.output.path), b.materials[1]))
        linked = replace(
            linked, nodes=(linked.nodes[0], replace(linked.nodes[1], operation=consumer), *linked.nodes[2:])
        )
        AutomationStore(self.project, self.registry.directory, linked.scope).save(linked)
        from project_controller.automation_editor import EditorDraft

        editor = EditorDraft.open(self.project, self.registry.directory, linked.scope, linked.name)
        with self.assertRaises(AutomationError):
            editor.edit_dependencies("B", ())
        self.assertEqual(editor.draft, linked)

    def test_save_new_only_and_resume_same_source_pin(self):
        snapshot = self.session()
        amended = snapshot.edit_dependencies("D", ("C",))
        source_path = self.registry.directory / self.source.relative_name
        previous = source_path.read_bytes()
        for name in (self.draft.name, self.draft.name.upper()):
            with self.assertRaises(ValueError):
                amended.save_as(name)
        event = Event()
        event.set()
        with self.assertRaises(CancelledError):
            amended.save_as("cancelled", cancel=event)
        cancel = snapshot.preview(cancel=event)
        self.assertEqual(cancel.report.status, "cancelled")
        self.assertEqual(cancel.nodes, ())
        event.clear()
        self.assertEqual(snapshot.preview(cancel=event), snapshot.preview())
        saved = amended.save_as("next")
        self.assertEqual(saved.draft.name, "next")
        self.assertEqual(saved.draft.nodes[-1].operation.task.depends_on, ("C",))
        self.assertEqual(source_path.read_bytes(), previous)
        with self.assertRaises((ValueError, OSError)):
            amended.save_as("next")
        self.assertEqual(self.session().draft, self.draft)
        source_path.write_bytes(previous[:20])
        with self.assertRaises(ValueError):
            snapshot.preview()
        with self.assertRaises(ValueError):
            snapshot.save_as("stale")
        self.assertEqual(source_path.read_bytes(), previous[:20])

    def test_explicit_import_constrained_and_pinned_until_publication(self):
        from project_controller.automation_editor import EditorDraft

        path = self.first / "source.json"
        data = encode_draft(self.draft, selected_project=self.project.id, allowed_paths=self.draft.scope)
        path.write_bytes(data)
        original = self.registry.path.read_bytes()
        editor = EditorDraft.import_file(self.project, self.registry.directory, self.draft.scope, str(path))
        self.assertEqual(editor.draft, self.draft)
        self.assertEqual(editor.preview().source_kind, "imported_description")
        saved = editor.edit_dependencies("D", ("C",)).save_as("from-import")
        self.assertEqual(saved.draft.nodes[-1].operation.task.depends_on, ("C",))
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(self.registry.path.read_bytes(), original)
        for project, scope, source in (
            (self.other, self.draft.scope, str(path)),
            (self.project, (self.draft.scope[0],), str(path)),
            (self.project, self.draft.scope, str(self.root / "other.json")),
        ):
            with self.assertRaises(ValueError):
                EditorDraft.import_file(project, self.registry.directory, scope, source)
        changed = replace(self.draft, name="different")
        path.write_bytes(encode_draft(changed, selected_project=self.project.id, allowed_paths=self.draft.scope))
        with self.assertRaises(ValueError):
            editor.preview()
        with self.assertRaises(ValueError):
            editor.save_as("stale-import")
        # Replacement with a link must not be used, where the OS supports links.
        replacement = self.first / "new.json"
        replacement.write_bytes(data)
        path.unlink()
        try:
            os.symlink(replacement, path)
        except OSError:
            return
        with self.assertRaises(ValueError):
            EditorDraft.import_file(self.project, self.registry.directory, self.draft.scope, str(path))

    def test_import_same_bytes_replacement_before_publish_refuses_new_copy(self):
        from project_controller.automation_editor import EditorDraft

        path = self.first / "source.json"
        data = encode_draft(self.draft, selected_project=self.project.id, allowed_paths=self.draft.scope)
        path.write_bytes(data)
        editor = EditorDraft.import_file(self.project, self.registry.directory, self.draft.scope, str(path))
        replacement = self.first / "replacement.json"
        replacement.write_bytes(data)
        before = set(self.registry.directory.iterdir())
        real_fsync, swapped = os.fsync, False

        def swap_source(fd):
            nonlocal swapped
            real_fsync(fd)
            if not swapped:
                os.replace(replacement, path)
                swapped = True

        with (
            patch("project_controller.project_plan_save.os.fsync", side_effect=swap_source),
            self.assertRaises(ValueError),
        ):
            editor.save_as("not-published")
        self.assertTrue(swapped)
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(set(self.registry.directory.iterdir()), before)

    def test_same_names_and_task_ids_remain_scoped_in_cli(self):
        other = fixture(project=self.other.id)
        AutomationStore(self.other, self.registry.directory, other.scope).save(other)
        one = json.loads(self.cli()[1])
        code, out, err = self.cli(project=self.other.id)
        self.assertEqual((code, err), (0, ""))
        two = json.loads(out)
        self.assertEqual((one["project_id"], two["project_id"]), (self.project.id, self.other.id))
        self.assertEqual(one["nodes"], two["nodes"])
        self.assertEqual(one["report"], two["report"])

    def test_cli_refuses_wal_header_before_sqlite_opens_without_creating_sidecars(self):
        # A previous SQLite writer may leave WAL format in the main-file header
        # even after every connection closes and both sidecars disappear.
        with closing(sqlite3.connect(self.registry.path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        self.assertEqual(self.registry.path.read_bytes()[18:20], b"\x02\x02")
        self.assertFalse(any(path.name.endswith(("-wal", "-shm")) for path in self.registry.directory.iterdir()))
        inventory = {path.name: path.read_bytes() for path in self.registry.directory.iterdir()}
        with patch("project_controller.workspace_store.sqlite3.connect", wraps=sqlite3.connect) as connections:
            code, out, _err = self.cli()
        self.assertNotEqual(code, 0)
        self.assertEqual(out, "")
        self.assertEqual({path.name for path in self.registry.directory.iterdir()}, set(inventory))
        for name, previous in inventory.items():
            self.assertEqual((self.registry.directory / name).read_bytes(), previous)
        connections.assert_not_called()

    def test_cli_detects_registry_inode_replacement_during_prefix_read(self):
        previous = self.registry.path.read_bytes()
        original = self.registry.path.stat()
        replacement = self.registry.directory / "replacement.sqlite3"
        replacement.write_bytes(previous)
        replacement.chmod(0o600)
        read = os.read
        attempted = swapped = False

        def swap_after_read(fd, amount):
            nonlocal attempted, swapped
            data = read(fd, amount)
            if not attempted:
                attempted = True
                try:
                    os.replace(replacement, self.registry.path)
                except PermissionError:
                    # Windows may prohibit replacing the open file outright.
                    pass
                else:
                    swapped = True
            return data

        with (
            patch("project_controller.workspace_store.os.read", side_effect=swap_after_read),
            patch("project_controller.workspace_store.sqlite3.connect", wraps=sqlite3.connect) as connections,
        ):
            code, out, _err = self.cli()
        self.assertTrue(attempted)
        if swapped:
            self.assertNotEqual(code, 0)
            self.assertEqual(out, "")
            self.assertFalse(os.path.samestat(original, self.registry.path.stat()))
            connections.assert_not_called()
        else:
            self.assertEqual(code, 0)
            self.assertTrue(os.path.samestat(original, self.registry.path.stat()))
            self.assertEqual(replacement.read_bytes(), previous)
        self.assertEqual(self.registry.path.read_bytes(), previous)
        self.assertFalse(any(path.name.endswith(("-wal", "-shm")) for path in self.registry.directory.iterdir()))

    def test_cli_read_only_registry_and_inputs_fail_closed(self):
        missing = self.root / "absent"
        empty = self.root / "empty"
        empty.mkdir(mode=0o700)
        for path in (missing, empty):
            code, output, _ = self.cli(workspace=path)
            self.assertNotEqual(code, 0)
            self.assertEqual(output, "")
        self.assertFalse(missing.exists())
        self.assertEqual(tuple(empty.iterdir()), ())
        corrupt = self.root / "corrupt"
        corrupt.mkdir(mode=0o700)
        bad = corrupt / "workspace.sqlite3"
        bad.write_bytes(b"not a SQLite workspace")
        bad.chmod(0o600)
        for kwargs in (
            {"workspace": corrupt},
            {"project": "12345678-1234-1234-1234-123456789abc"},
            {"labels": (self.draft.scope[0],)},
            {"name": "missing"},
            {"extra": ("--sha256", "f" * 64)},
        ):
            code, output, _ = self.cli(**kwargs)
            self.assertNotEqual(code, 0)
            self.assertEqual(output, "")
        self.assertEqual(bad.read_bytes(), b"not a SQLite workspace")
        self.assertEqual(tuple(corrupt.iterdir()), (bad,))
        before = self.registry.path.read_bytes()
        existing = WorkspaceStore(self.registry.directory, create=False)
        self.assertEqual(existing.get_project(self.project.id), self.project)
        with self.assertRaises(WorkspaceError):
            existing.add_project(str(self.first))
        self.assertEqual(self.registry.path.read_bytes(), before)
