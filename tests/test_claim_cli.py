"""Public and interprocess checks for the local reservation registry."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_plan_local import run_cli

REV = "a" * 64
OTHER_REV = "b" * 64
STATE_FILE = "claims-v1.json"
ROOT = Path(__file__).resolve().parents[1]


def args(directory, task="A", revision=REV, attempt="first"):
    return ["claim", "--state-dir", str(directory), "--task-id", task,
            "--input-revision", revision, "--attempt-id", attempt]


def start_claim(directory, **override):
    return subprocess.Popen(
        [sys.executable, "-B", "-m", "project_controller", *args(directory, **override)],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )


class ClaimCLITests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.state = self.directory / STATE_FILE

    def snapshot(self):
        return self.state.read_bytes(), self.state.stat().st_mtime_ns

    def claim(self, status, **override):
        code, out, err = run_cli(*args(self.directory, **override))
        self.assertEqual((code, err), (3 if status == "conflict" else 0, ""))
        self.assertEqual(json.loads(out), {
            "schema_version": 1, "status": status, "authorization": "not_evaluated",
            "task_id": override.get("task", "A"), "input_revision": override.get("revision", REV),
            "attempt_id": override.get("attempt", "first"),
        })

    def test_exact_replay_and_conflicting_revisions_keep_original_bytes(self):
        self.claim("reserved")
        before = self.snapshot()
        self.claim("already_reserved")
        self.claim("conflict", attempt="different")
        self.claim("conflict", revision=OTHER_REV)
        self.assertEqual(self.snapshot(), before)
        self.claim("reserved", task="B")
        self.claim("already_reserved")
        self.assertEqual(set(json.loads(self.state.read_bytes())["claims"]), {"A", "B"})

    def test_corrupt_store_never_creates_a_replacement(self):
        for raw in (
            b'{"schema_version":1,"claims":{},"claims":{}}',
            b'{"schema_version":true,"claims":{}}',
            b'{"schema_version":1,"claims":{"A":{"attempt_id":"x","input_revision":"short"}}}',
            b'{"schema_version":1,"claims":[]}',
            b'[' * 500, b' ' * (256 * 1024 + 1),
        ):
            with self.subTest(raw=raw[:100]):
                self.state.write_bytes(raw)
                before = self.snapshot()
                code, out, err = run_cli(*args(self.directory))
                self.assertEqual((code, out), (1, ""))
                self.assertTrue(err)
                self.assertNotIn(str(self.directory), err)
                self.assertEqual(self.snapshot(), before)

    def test_missing_directory_and_invalid_arg_do_not_create_storage(self):
        code, out, err = run_cli(*args(self.directory / "missing"))
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err)
        with patch("os.lstat", side_effect=AssertionError("invalid input must not access filesystem")):
            for argv in (
                args(self.directory, task="bad id"), args(self.directory, revision="not-a-sha"),
                args(self.directory) + ["--attempt-id", "second"],
            ):
                code, out, err = run_cli(*argv)
                self.assertEqual((code, out), (2, ""))
                self.assertTrue(err)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_empty_directory_is_not_the_current_working_directory(self):
        with patch("project_controller.claim.Path", side_effect=AssertionError("empty directory must not reach I/O")):
            code, out, err = run_cli(*args(""))
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err)

    def test_existing_state_with_an_alias_and_malformed_lock_fail_closed(self):
        self.state.write_bytes(b'{"schema_version":1,"claims":{}}')
        alias = self.directory / "state-alias"
        os.link(self.state, alias)
        before = self.snapshot()
        code, out, err = run_cli(*args(self.directory))
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(alias.read_bytes(), before[0])
        alias.unlink()

        lock = self.directory / ".locks" / "claims-v1.lock"
        lock.parent.mkdir(exist_ok=True)
        lock.write_bytes(b"bad")
        code, out, err = run_cli(*args(self.directory))
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(lock.read_bytes(), b"bad")

    def test_unpublished_reservation_does_not_change_previous_state(self):
        self.claim("reserved")
        before = self.snapshot()
        paths = set(self.directory.iterdir())
        with patch("project_controller.claim.os.replace", side_effect=OSError("simulated failure")):
            code, out, err = run_cli(*args(self.directory, task="B"))
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(set(self.directory.iterdir()), paths)
        self.claim("reserved", task="B")

    def test_concurrent_competing_attempts_have_one_winner_and_replay_after_restart(self):
        observed = []
        with start_claim(self.directory, attempt="first") as first, \
             start_claim(self.directory, attempt="second") as second:
            for process in (first, second):
                out, err = process.communicate(timeout=10)
                self.assertEqual(err, b"")
                observed.append((process.returncode, json.loads(out)))
        self.assertEqual(sorted(code for code, _ in observed), [0, 3])
        self.assertEqual({row["status"] for _, row in observed}, {"reserved", "conflict"})
        winner = next(row["attempt_id"] for _, row in observed if row["status"] == "reserved")
        self.assertEqual(json.loads(self.state.read_bytes())["claims"]["A"]["attempt_id"], winner)
        before = self.snapshot()
        with start_claim(self.directory, attempt=winner) as process:
            out, err = process.communicate(timeout=10)
        self.assertEqual((process.returncode, err), (0, b""))
        self.assertEqual(json.loads(out)["status"], "already_reserved")
        self.assertEqual(self.snapshot(), before)

    def test_concurrent_distinct_tasks_both_persist(self):
        with start_claim(self.directory, task="A") as first, \
             start_claim(self.directory, task="B") as second:
            for process in (first, second):
                out, err = process.communicate(timeout=10)
                self.assertEqual((process.returncode, err), (0, b""))
                self.assertEqual(json.loads(out)["status"], "reserved")
        self.assertEqual(set(json.loads(self.state.read_bytes())["claims"]), {"A", "B"})
