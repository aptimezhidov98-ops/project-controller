"""Filesystem observations during ordinary concurrent rollback-journal deletion."""

import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from project_controller.budget_ledger import Budget, Reservation, reserve_locally


def regular(links=1):
    return SimpleNamespace(st_mode=stat.S_IFREG, st_nlink=links)


class JournalLifecycleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        budgets = (Budget("project", "demo", "", 70), Budget("period", "", "dec", 70),
                   Budget("task", "demo", "A", 70))
        self.request = Reservation("demo", "A", "dec", "one", 45, budgets)

    def simulate(self, suffix, observations):
        # The ledger resolves the existing directory before inspecting the sidecar;
        # the sidecar itself may already be gone and must not be resolved.
        path = self.directory.resolve(strict=True) / ("budget-reservations-v1.sqlite3" + suffix)
        original = Path.lstat
        calls = []

        def observe(file):
            if file != path:
                return original(file)
            next_info = observations[len(calls)]
            calls.append(file)
            if isinstance(next_info, Exception):
                raise next_info
            return next_info

        return patch.object(Path, "lstat", observe), calls

    def reserve(self):
        return reserve_locally(str(self.directory), self.request)

    def test_unlinked_rollback_journal_then_absent_allows_one_transaction(self):
        metadata, calls = self.simulate("-journal", [regular(0), FileNotFoundError()])
        with metadata, patch("project_controller.budget_ledger.sqlite3.connect", wraps=sqlite3.connect) as connections:
            result = self.reserve()
            self.assertEqual(len(calls), 2)
            connections.assert_called_once()
        self.assertEqual((result["status"], result["remaining"]), ("reserved", dict.fromkeys(("project", "period", "task"), 25)))
        replay = self.reserve()
        self.assertEqual((replay["status"], replay["remaining"]), ("already_reserved", result["remaining"]))

    def test_fixture_injects_at_the_same_ledger_through_a_directory_alias(self):
        # Exercise two spellings portably, without requiring symlink privileges on Windows.
        self.directory = self.directory / ".." / self.directory.name
        metadata, calls = self.simulate("-journal", [regular(0), FileNotFoundError()])
        with metadata:
            self.assertEqual(self.reserve()["status"], "reserved")
        self.assertEqual(len(calls), 2)

    def test_second_journal_observation_must_satisfy_original_checks(self):
        for info in (regular(0), regular(2), SimpleNamespace(st_mode=stat.S_IFDIR, st_nlink=1),
                     SimpleNamespace(st_mode=stat.S_IFREG, st_nlink=1, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT),
                     PermissionError()):
            metadata, calls = self.simulate("-journal", [regular(0), info])
            expected = PermissionError if isinstance(info, PermissionError) else ValueError
            with self.subTest(info=info), metadata, self.assertRaises(expected):
                self.reserve()
            self.assertEqual(len(calls), 2)
        metadata, calls = self.simulate("-journal", [regular(0), regular(1)])
        with metadata:
            self.assertEqual(self.reserve()["status"], "reserved")
        self.assertEqual(len(calls), 2)

    def test_no_retry_for_other_files_or_non_deletion_metadata(self):
        cases = [("", regular(0)), ("-wal", regular(0)), ("-shm", regular(0)), ("-journal", regular(2)),
                 ("-journal", SimpleNamespace(st_mode=stat.S_IFDIR, st_nlink=0)),
                 ("-journal", SimpleNamespace(st_mode=stat.S_IFREG, st_nlink=0, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT))]
        for suffix, info in cases:
            metadata, calls = self.simulate(suffix, [info])
            with self.subTest(suffix=suffix, info=info), metadata, self.assertRaises(ValueError):
                self.reserve()
            self.assertEqual(len(calls), 1)
