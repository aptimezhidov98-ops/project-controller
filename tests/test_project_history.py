"""Bounded project-wide saved history plus one explicitly pinned plan, no execution."""

import json
import os
import socket
import sqlite3
import subprocess
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from test_plan_local import task
from test_quality_python import run_cli
from workspace_sqlite_fixture import fixture_connection

from project_controller.project_plan_view import load_plan
from project_controller.task_plan import inspect_plan
from project_controller.workspace_store import WorkspaceError, WorkspaceStore


class ProjectHistoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.a = self.root / "one" / "same-name"
        self.b = self.root / "two" / "same-name"
        self.a.mkdir(parents=True)
        self.b.mkdir(parents=True)
        self.store = WorkspaceStore(self.root / "private")
        self.project = self.store.add_project(str(self.a))
        self.other = self.store.add_project(str(self.b))
        self.c1, self.c2, self.other_c = (str(uuid4()) for _ in range(3))
        self.one = self.save(self.project, self.c1, "first", "2026-12-31T12:00:00+00:00", new=True)
        self.foreign = self.save(self.other, self.other_c, "foreign", "2026-12-31T12:00:00+00:00", new=True)
        self.two = self.save(self.project, self.c2, "second", "2026-12-31T12:00:00+00:00", new=True)
        self.three = self.save(self.project, self.c1, "third", "2026-12-31T11:00:00+00:00")
        self.plan_path = self.a / "selected.json"
        value = {"schema_version": 1, "project": "same-logical-project", "tasks": [task("A"), task("B", "A")]}
        a = value["tasks"][0]
        a["assignment_id"] = "A-assignment"
        pins = inspect_plan(value)["tasks"][0]
        result_pins = {
            "input_revision": pins["input_revision"],
            "assignment_id": a["assignment_id"],
            "artifact_sha256": "a" * 64,
            "tree": "b" * 40,
        }
        a["result"] = {
            **result_pins,
            "definition_revision": pins["definition_revision"],
            "author": "author",
            "reference": "nonexistent-result.json",
        }
        a["review"] = {**result_pins, "reviewer": "reviewer", "decision": "accepted"}
        self.plan_bytes = json.dumps(value).encode()
        self.plan_path.write_bytes(self.plan_bytes)
        self.plan = load_plan(self.project, str(self.plan_path))
        (self.b / "selected.json").write_bytes(self.plan_bytes)

    def save(self, project, group, text, timestamp, *, new=False):
        with patch("project_controller.workspace_store._now", return_value=timestamp):
            return self.store.save_draft(project.id, group, str(uuid4()), text, new_conversation=new)

    def report(self, **kwargs):
        from project_controller.project_history import observe_project_history

        return observe_project_history(self.store, self.project, **kwargs)

    def cli(self, *extra, project=None, workspace=None):
        return run_cli(
            "project-history",
            "--workspace",
            workspace or self.store.directory,
            "--project-id",
            project or self.project.id,
            *extra,
        )

    def test_project_page_order_across_conversations_and_new_insert(self):
        first = self.store.project_messages(self.project.id, limit=2)
        self.assertEqual([r.draft for r in first.items], [self.three, self.two])
        self.assertEqual([r.conversation.id for r in first.items], [self.c1, self.c2])
        self.assertEqual(first.next_before, self.two.seq)
        added = self.save(self.project, self.c2, "fourth", self.two.saved_at)
        second = self.store.project_messages(self.project.id, before=first.next_before, limit=2)
        self.assertEqual([r.draft for r in second.items], [self.one])
        self.assertIsNone(second.next_before)
        self.assertEqual(
            [r.draft for r in self.store.project_messages(self.project.id).items],
            [added, self.three, self.two, self.one],
        )
        self.assertEqual([r.draft for r in self.store.project_messages(self.other.id).items], [self.foreign])
        for before, limit in ((False, 1), (0, 1), (None, 0), (None, 51)):
            with self.assertRaises(WorkspaceError):
                self.store.project_messages(self.project.id, before=before, limit=limit)

    def test_corrupt_parent_lookahead_and_foreign_record_are_not_empty(self):
        reader = self.store.read_only_view()
        # The second row is lookahead; its corrupt parent must not certify a next page.
        with fixture_connection(self.store.path) as db:
            db.execute("UPDATE conversations SET title='' WHERE id=?", (self.c2,))
        with self.assertRaises(WorkspaceError):
            reader.project_messages(self.project.id, limit=1)
        with fixture_connection(self.store.path) as db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("UPDATE conversations SET title='second' WHERE id=?", (self.c2,))
            db.execute("UPDATE messages SET conversation_id=? WHERE id=?", (self.other_c, self.two.id))
        with self.assertRaises(WorkspaceError):
            reader.project_messages(self.project.id, limit=1)
        with fixture_connection(self.store.path) as db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("UPDATE messages SET conversation_id=? WHERE id=?", (str(uuid4()), self.two.id))
        with self.assertRaises(WorkspaceError):
            reader.project_messages(self.project.id, limit=1)
        code, stdout, _ = self.cli()
        self.assertEqual((code, stdout), (1, ""))

    def test_public_cli_and_shared_handler_plan_declared_not_execution(self):
        contents = {p.name: p.read_bytes() for p in self.store.directory.iterdir()}
        with (
            patch.object(subprocess, "Popen", side_effect=AssertionError("execution")),
            patch.object(socket, "socket", side_effect=AssertionError("network")),
            patch("project_controller.budget_ledger.reserve_locally", side_effect=AssertionError("reserve")),
            patch("project_controller.project_history._now", return_value="2027-01-02T06:00:00+00:00"),
        ):
            observed = self.report(plan=self.plan)
            code, out, err = self.cli("--plan", self.plan_path, "--plan-sha256", self.plan.digest)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), json.loads(json.dumps(asdict(observed))))
        self.assertEqual(observed.status, "observed")
        self.assertFalse(observed.archive_complete)
        self.assertEqual(
            [r.draft.saved_at for r in observed.saved.items],
            [self.three.saved_at, self.two.saved_at, self.one.saved_at],
        )
        self.assertEqual(observed.plan.observed_at, "2027-01-02T06:00:00+00:00")
        self.assertEqual(observed.plan.status, "observed")
        a = observed.plan.tasks[0]
        self.assertEqual((a.task_id, a.stage_in_plan, a.review_decision_in_plan), ("A", "accepted", "accepted"))
        self.assertTrue(a.result_declared)
        self.assertEqual(
            (a.event_at, a.actual_execution, a.actual_acceptance), (None, "not_observed", "not_verified_here")
        )
        self.assertEqual(self.plan_path.read_bytes(), self.plan_bytes)
        self.assertEqual({p.name: p.read_bytes() for p in self.store.directory.iterdir()}, contents)
        self.assertEqual(tuple(self.a.iterdir()), (self.plan_path,))

    def test_same_logical_plan_and_task_ids_in_other_project_remain_isolated(self):
        code, out, err = self.cli("--plan", self.b / "selected.json", project=self.other.id)
        self.assertEqual((code, err), (0, ""))
        other = json.loads(out)
        own = json.loads(self.cli("--plan", self.plan_path)[1])
        self.assertEqual((own["project_id"], other["project_id"]), (self.project.id, self.other.id))
        self.assertEqual(own["plan"]["logical_project"], other["plan"]["logical_project"])
        self.assertEqual(own["plan"]["tasks"], other["plan"]["tasks"])
        self.assertEqual([row["draft"]["body"] for row in other["saved"]["items"]], ["foreign"])
        self.assertEqual([row["draft"]["body"] for row in own["saved"]["items"]], ["third", "second", "first"])

    def test_unselected_foreign_or_stale_plan_preserves_saved_history(self):
        with patch(
            "project_controller.project_history.read_observed_plan", side_effect=AssertionError("unselected plan")
        ):
            self.assertEqual(self.report().plan.status, "not_selected")
        other_plan = load_plan(self.other, str(self.b / "selected.json"))
        result = self.report(plan=other_plan)
        self.assertEqual((result.status, result.plan.status, len(result.saved.items)), ("partial", "unverified", 3))
        self.assertEqual(result.plan.tasks, ())
        replacement = self.a / "replacement.json"
        replacement.write_bytes(self.plan_bytes)
        os.replace(replacement, self.plan_path)
        result = self.report(plan=self.plan)
        self.assertEqual((result.status, result.plan.status, len(result.saved.items)), ("partial", "unverified", 3))
        self.assertIsNone(result.plan.observed_at)
        code, out, _ = self.cli("--plan", self.plan_path, "--plan-sha256", "f" * 64)
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(out)["plan"]["status"], "unverified")
        self.assertEqual(len(json.loads(out)["saved"]["items"]), 3)

    def test_missing_and_replaced_root_never_reads_selected_plan(self):
        moved = self.root / "moved"
        self.a.rename(moved)
        for recreate in (False, True):
            if recreate:
                self.a.mkdir()
                (self.a / self.plan_path.name).write_bytes(self.plan_bytes)
            with (
                patch("project_controller.project_history.load_plan", side_effect=AssertionError("unavailable root")),
                patch(
                    "project_controller.project_history.read_observed_plan",
                    side_effect=AssertionError("unavailable root"),
                ),
            ):
                report = self.report(plan=self.plan)
                code, out, _ = self.cli("--plan", self.plan_path)
                saved_code, saved_out, _ = self.cli()
            self.assertEqual(saved_code, 0)
            saved_only = json.loads(saved_out)
            self.assertEqual(
                (saved_only["status"], saved_only["project_root_status"], saved_only["plan"]["status"]),
                ("observed", "missing_or_replaced", "not_selected"),
            )
            self.assertEqual(len(saved_only["saved"]["items"]), 3)
            self.assertEqual(
                (report.status, report.project_root_status, report.plan.status),
                ("partial", "missing_or_replaced", "unverified"),
            )
            self.assertEqual(len(report.saved.items), 3)
            self.assertEqual(code, 3)
            self.assertEqual(json.loads(out)["project_root_status"], "missing_or_replaced")

    def test_replacement_between_registry_selection_and_read_only_open_refuses_before_sqlite(self):
        data = self.store.path.read_bytes()
        substitute = self.store.directory / "replacement.sqlite3"
        substitute.write_bytes(data)
        substitute.chmod(0o600)
        original_class = WorkspaceStore

        def swapped(*args, **kwargs):
            os.replace(substitute, self.store.path)
            return original_class(*args, **kwargs)

        with (
            patch("project_controller.workspace_store.WorkspaceStore", side_effect=swapped),
            patch("project_controller.workspace_store.sqlite3.connect", wraps=sqlite3.connect) as connections,
            self.assertRaises(WorkspaceError),
        ):
            self.store.read_only_view()
        connections.assert_not_called()
        self.assertEqual(self.store.path.read_bytes(), data)

    def test_same_database_moved_into_replaced_workspace_directory_is_not_adopted(self):
        previous = self.store.path.stat()
        moved = self.root / "moved-private"
        self.store.directory.rename(moved)
        self.store.directory.mkdir(mode=0o700)
        os.replace(moved / self.store.path.name, self.store.path)
        self.assertTrue(os.path.samestat(previous, self.store.path.stat()))
        with (
            patch("project_controller.workspace_store.sqlite3.connect", wraps=sqlite3.connect) as connections,
            self.assertRaises(WorkspaceError),
        ):
            self.report()
        connections.assert_not_called()

    def test_registry_replaced_during_selected_plan_read_refuses_whole_observation(self):
        from project_controller.project_plan_view import read_observed_plan

        previous = self.store.path.read_bytes()
        replacement = self.store.directory / "replacement.sqlite3"
        replacement.write_bytes(previous)
        replacement.chmod(0o600)

        def swap_after_read(project, observation):
            value = read_observed_plan(project, observation)
            os.replace(replacement, self.store.path)
            return value

        with (
            patch("project_controller.project_history.read_observed_plan", side_effect=swap_after_read),
            self.assertRaises(WorkspaceError),
        ):
            self.report(plan=self.plan)
        self.assertEqual(self.store.path.read_bytes(), previous)

    def test_root_replaced_after_plan_read_has_partial_status_and_no_plan_claims(self):
        from project_controller.project_plan_view import read_observed_plan

        def move_after_read(project, observation):
            data = read_observed_plan(project, observation)
            self.a.rename(self.root / "moved-during-plan")
            self.a.mkdir()
            self.plan_path.write_bytes(data)
            return data

        with patch("project_controller.project_history.read_observed_plan", side_effect=move_after_read):
            report = self.report(plan=self.plan)
        self.assertEqual(
            (report.status, report.project_root_status, report.plan.status),
            ("partial", "missing_or_replaced", "unverified"),
        )
        self.assertEqual(len(report.saved.items), 3)
        self.assertEqual(report.plan.tasks, ())

    def test_cancel_after_final_registry_confirmation_discards_all_observations(self):
        from project_controller.project_history import observe_project_history

        reader = self.store.read_only_view()
        original = reader.read_only_view
        for selected in (None, self.plan):
            with self.subTest(plan_selected=selected is not None):
                cancel, calls = Event(), 0

                def confirmed(token=cancel):
                    nonlocal calls
                    value = original()
                    calls += 1
                    if calls == 3:
                        token.set()
                    return value

                with patch.object(reader, "read_only_view", side_effect=confirmed):
                    report = observe_project_history(reader, self.project, plan=selected, cancel=cancel)
                self.assertEqual(calls, 3)
                self.assertTrue(cancel.is_set())
                self.assertEqual(report.status, "cancelled")
                self.assertIsNone(report.saved)
                self.assertEqual(report.plan.status, "not_observed")
                self.assertEqual(report.plan.tasks, ())
                self.assertIsNone(report.plan.observed_at)

    def test_cancel_before_and_after_read_and_changed_registry_fail_closed(self):
        cancel = Event()
        cancel.set()
        with patch.object(self.store, "read_only_view", side_effect=AssertionError("cancelled")):
            report = self.report(cancel=cancel, plan=self.plan)
        self.assertEqual(report.status, "cancelled")
        self.assertIsNone(report.saved)
        cancel.clear()
        reader = self.store.read_only_view()
        original = reader.project_messages

        def stop(*args, **kwargs):
            result = original(*args, **kwargs)
            cancel.set()
            return result

        from project_controller.project_history import observe_project_history

        with (
            patch.object(reader, "project_messages", side_effect=stop),
            patch("project_controller.project_history.read_observed_plan", side_effect=AssertionError("cancelled")),
        ):
            report = observe_project_history(reader, self.project, plan=self.plan, cancel=cancel)
        self.assertEqual(report.status, "cancelled")
        self.assertIsNone(report.saved)
        original_data = self.store.path.read_bytes()
        substitute = self.store.directory / "replacement.sqlite3"
        substitute.write_bytes(original_data)
        substitute.chmod(0o600)
        os.replace(substitute, self.store.path)
        with self.assertRaises(WorkspaceError):
            self.report()
        self.assertEqual(self.store.path.read_bytes(), original_data)
        absent = self.root / "absent"
        self.assertEqual(self.cli(workspace=absent)[:2], (1, ""))
        self.assertFalse(absent.exists())
        self.assertEqual(self.cli(project=str(uuid4()))[:2], (1, ""))
