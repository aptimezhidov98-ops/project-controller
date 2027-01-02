"""Private automation draft publication and independent pinned re-open."""

import hashlib
import json
import os
import shutil
import socket
import subprocess
import tempfile
import unittest
from concurrent.futures import CancelledError
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import patch

from test_automation_draft import fixture

from project_controller.automation_draft import AutomationError
from project_controller.automation_store import AutomationStore
from project_controller.plan_authoring import PlanDraft, TaskDefinition
from project_controller.project_plan_save import PublicationUnconfirmed, save_plan
from project_controller.workspace_store import WorkspaceStore


class AutomationStoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.first = self.root / "first" / "same-name"
        self.first.mkdir(parents=True)
        self.second = self.root / "second" / "same-name"
        self.second.mkdir(parents=True)
        self.workspace = WorkspaceStore(self.root / "data")
        self.a = self.workspace.add_project(str(self.first))
        self.b = self.workspace.add_project(str(self.second))
        self.draft = fixture(project=self.a.id)
        self.other = fixture(project=self.b.id)
        self.store = AutomationStore(self.a, self.workspace.directory, self.draft.scope)
        self.other_store = AutomationStore(self.b, self.workspace.directory, self.other.scope)

    def test_save_reopen_same_named_projects_and_legacy_plan_unchanged(self):
        legacy = self.first / "plan.json"
        save_plan(self.a, PlanDraft("legacy", (TaskDefinition("A", "old plan", "engineer", ("check",)),)), str(legacy))
        old_plan = legacy.read_bytes()
        old_db = self.workspace.path.read_bytes()
        with (
            patch.object(subprocess, "Popen", side_effect=AssertionError("execution")),
            patch.object(socket, "socket", side_effect=AssertionError("network")),
        ):
            good = self.store.save(self.draft)
            second = self.other_store.save(self.other)
            self.assertEqual(self.store.reopen(good).draft, self.draft)
            self.assertEqual(self.other_store.reopen(second).draft, self.other)
            fresh = self.store.load(self.draft.name)
        self.assertNotEqual(good.relative_name, second.relative_name)
        self.assertEqual(good.pin_status, "matched_expected")
        self.assertEqual(fresh.pin_status, "observed_only")
        self.assertEqual(self.store.load(self.draft.name, expected_sha256=good.digest).pin_status, "matched_expected")
        self.assertEqual(legacy.read_bytes(), old_plan)
        self.assertEqual(self.workspace.path.read_bytes(), old_db)
        self.assertEqual(tuple(self.second.iterdir()), ())
        with self.assertRaises((ValueError, AutomationError)):
            self.other_store.reopen(good)
        path = self.workspace.directory / second.relative_name
        shutil.copyfile(self.workspace.directory / good.relative_name, path)
        with self.assertRaises((ValueError, AutomationError)):
            self.other_store.load(self.other.name)

    def test_independent_pin_detects_same_name_valid_change_and_corruption(self):
        saved = self.store.save(self.draft)
        path = self.workspace.directory / saved.relative_name
        data = path.read_bytes()
        document = json.loads(data)
        document["draft"]["nodes"][0]["operation"]["task"]["goal"] = "different valid goal"
        changed = json.dumps(document).encode()
        path.write_bytes(changed)
        self.assertEqual(self.store.load(self.draft.name).pin_status, "observed_only")
        for read in (
            lambda: self.store.reopen(saved),
            lambda: self.store.load(self.draft.name, expected_sha256=saved.digest),
        ):
            with self.assertRaises(ValueError):
                read()
        self.assertEqual(path.read_bytes(), changed)
        path.write_bytes(data[:20])
        with self.assertRaises(ValueError):
            self.store.load(self.draft.name)

    def test_absent_invalid_pin_outer_version_and_narrower_scope_do_not_create_files(self):
        before = set(self.workspace.directory.iterdir())
        with self.assertRaises((OSError, ValueError)):
            self.store.load("missing")
        self.assertEqual(set(self.workspace.directory.iterdir()), before)
        saved = self.store.save(self.draft)
        path = self.workspace.directory / saved.relative_name
        original = path.read_bytes()
        for pin in ("invalid", "f" * 64):
            with self.assertRaises(ValueError):
                self.store.load(self.draft.name, expected_sha256=pin)
        narrower = AutomationStore(self.a, self.workspace.directory, (self.draft.scope[0],))
        with self.assertRaises(ValueError):
            narrower.load(self.draft.name)
        document = json.loads(original)
        document["schema_version"] = 2
        path.write_bytes(json.dumps(document).encode())
        with self.assertRaises(ValueError):
            self.store.load(self.draft.name)
        self.assertNotEqual(path.read_bytes(), original)

    def test_same_bytes_inode_substitution_during_save_as_is_not_reused(self):
        saved = self.store.save(self.draft)
        path = self.workspace.directory / saved.relative_name
        data = path.read_bytes()
        replacement = self.workspace.directory / "replacement.json"
        replacement.write_bytes(data)
        replacement.chmod(0o600)
        new = replace(self.draft, name="new")
        real_fsync = os.fsync

        def swap_after_write(fd):
            real_fsync(fd)
            os.replace(replacement, path)

        with (
            patch("project_controller.project_plan_save.os.fsync", side_effect=swap_after_write),
            self.assertRaises(ValueError),
        ):
            self.store.save(new, source=saved)
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(list(self.workspace.directory.glob("automation-draft-v1-*.json")), [path])
        self.assertEqual(list(self.workspace.directory.glob(".pc-plan-*.tmp")), [])
        with self.assertRaises(ValueError):
            self.store.reopen(saved)
        # An independently provided SHA checks bytes, not the earlier inode.
        self.assertEqual(self.store.load(self.draft.name, expected_sha256=saved.digest).pin_status, "matched_expected")

    def test_new_copy_refuses_collision_cancel_and_changed_source(self):
        saved = self.store.save(self.draft)
        path = self.workspace.directory / saved.relative_name
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            self.store.save(self.draft)
        stop = Event()
        stop.set()
        new = replace(self.draft, name="new")
        with self.assertRaises(CancelledError):
            self.store.save(new, source=saved, cancel=stop)
        self.assertEqual(list(self.workspace.directory.glob("automation-draft-v1-*.json")), [path])
        real_fsync = os.fsync

        def cancel_after_write(fd):
            real_fsync(fd)
            stop.set()

        stop.clear()
        with (
            patch("project_controller.project_plan_save.os.fsync", side_effect=cancel_after_write),
            self.assertRaises(CancelledError),
        ):
            self.store.save(new, source=saved, cancel=stop)
        self.assertEqual(list(self.workspace.directory.glob("automation-draft-v1-*.json")), [path])
        self.assertEqual(list(self.workspace.directory.glob(".pc-plan-*.tmp")), [])
        self.assertEqual(path.read_bytes(), before)
        path.write_bytes(before + b" ")
        with self.assertRaises(ValueError):
            self.store.save(new, source=saved)
        self.assertEqual(path.read_bytes(), before + b" ")

    def test_uncertain_publication_preserves_new_file_and_no_retry(self):
        with (
            patch.object(self.store, "load", side_effect=ValueError("lost reopen")),
            self.assertRaises(PublicationUnconfirmed),
        ):
            self.store.save(self.draft)
        current = self.store.load(self.draft.name)
        self.assertEqual(current.draft, self.draft)
        self.assertEqual(
            current.digest, hashlib.sha256((self.workspace.directory / current.relative_name).read_bytes()).hexdigest()
        )
        with self.assertRaises(ValueError):
            self.store.save(self.draft)

    def test_refuse_project_nested_store_and_relocated_file(self):
        with self.assertRaises(ValueError):
            AutomationStore(self.a, self.first, self.draft.scope)
        saved = self.store.save(self.draft)
        other = self.root / "another-private"
        other.mkdir(mode=0o700)
        shutil.copyfile(self.workspace.directory / saved.relative_name, other / saved.relative_name)
        (other / saved.relative_name).chmod(0o600)
        relocated = AutomationStore(self.a, other, self.draft.scope)
        with self.assertRaises(ValueError):
            relocated.load(self.draft.name)
        self.assertEqual(self.store.reopen(saved).draft, self.draft)
