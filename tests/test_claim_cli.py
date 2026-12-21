"""Public and interprocess checks for the local reservation registry."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from test_plan_local import run_cli

from project_controller.history_lock import history_lock

REV = "a" * 64
OTHER_REV = "b" * 64
STATE_FILE = "claims-v1.json"
ROOT = Path(__file__).resolve().parents[1]


def args(directory, task="A", revision=REV, attempt="first", close=False, inspect=False):
    base = ["claim", "--state-dir", str(directory), "--task-id", task,
            "--input-revision", revision, "--attempt-id", attempt]
    if close:
        base.extend(["--close", "--confirm-stopped"])
    if inspect:
        base.append("--inspect")
    return base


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

    def test_reservation_survives_exit_after_publish_before_confirmation(self):
        stop_after_publish = """
import os
from unittest.mock import patch
from project_controller.__main__ import main

replace = os.replace

def publish_then_stop(source, destination):
    replace(source, destination)
    os._exit(73)

with patch("project_controller.claim.os.replace", side_effect=publish_then_stop):
    main()
"""
        child = subprocess.run(
            [sys.executable, "-B", "-c", stop_after_publish, *args(self.directory)],
            cwd=ROOT, capture_output=True, timeout=10,
        )
        self.assertEqual((child.returncode, child.stdout, child.stderr), (73, b"", b""))
        saved = self.snapshot()
        self.claim("active", inspect=True)
        self.claim("conflict", attempt="different")
        self.claim("already_reserved")
        self.assertEqual(self.snapshot(), saved)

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

    def test_concurrent_claim_waits_for_a_slow_cooperating_writer(self):
        self.claim("reserved")
        marker = self.directory / "contender-ready"
        worker = """
import sys
from pathlib import Path

from project_controller import claim, history_lock

marker = Path(sys.argv[1])
lock = history_lock._lock
signalled = False


def signal_after_refusal(fd):
    global signalled
    try:
        lock(fd)
    except OSError:
        if not signalled:
            marker.touch()
            signalled = True
        raise


history_lock._lock = signal_after_refusal
raise SystemExit(claim.claim_command(sys.argv[2:]))
"""
        command = [sys.executable, "-B", "-c", worker, str(marker), *args(self.directory, task="B")[1:]]
        with ExitStack() as processes:
            with history_lock(self.state, create_parents=False):
                contender = processes.enter_context(subprocess.Popen(
                    command, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                ))
                deadline = time.monotonic() + 8
                while not marker.exists() and contender.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(marker.exists(), "Contender did not observe the held lock.")
                # Longer than the history default, shorter than the claim budget.
                with self.assertRaises(subprocess.TimeoutExpired):
                    contender.communicate(timeout=0.5)
            out, err = contender.communicate(timeout=10)
        self.assertEqual((contender.returncode, err), (0, b""))
        self.assertEqual(json.loads(out)["status"], "reserved")
        self.assertEqual(set(json.loads(self.state.read_bytes())["claims"]), {"A", "B"})

    def test_close_moves_exact_identity_and_prevents_reuse_or_late_release(self):
        self.claim("reserved")
        self.claim("reserved", task="B")
        old = self.snapshot()
        self.assertEqual(json.loads(old[0])["schema_version"], 1)
        self.claim("conflict", close=True, revision=OTHER_REV)
        self.claim("conflict", close=True, attempt="different")
        self.assertEqual(self.snapshot(), old)

        self.claim("closed", close=True)
        self.assertEqual(json.loads(self.state.read_bytes()), {
            "schema_version": 2,
            "claims": {"B": {"attempt_id": "first", "input_revision": REV}},
            "closed": {"A": {"first": REV}},
        })
        closed = self.snapshot()
        self.claim("already_closed", close=True)
        self.claim("conflict", close=True, revision=OTHER_REV)
        self.claim("conflict")
        self.claim("conflict", revision=OTHER_REV)
        self.assertEqual(self.snapshot(), closed)

        self.claim("reserved", revision=OTHER_REV, attempt="second")
        newer = self.snapshot()
        self.claim("already_closed", close=True)
        self.claim("conflict", close=True, revision=OTHER_REV)
        self.claim("already_reserved", revision=OTHER_REV, attempt="second")
        self.assertEqual(self.snapshot(), newer)
        self.claim("already_reserved", task="B")

    def test_close_requires_two_distinct_flags_and_never_creates_missing_registry(self):
        with patch("project_controller.claim._state_directory",
                   side_effect=AssertionError("invalid confirmation must not access the filesystem")):
            for opts in (["--close"], ["--confirm-stopped"],
                         ["--close", "--close", "--confirm-stopped"],
                         ["--close", "--confirm-stopped", "--confirm-stopped"]):
                with self.subTest(opts=opts):
                    code, out, err = run_cli(*args(self.directory), *opts)
                    self.assertEqual((code, out), (2, ""))
                    self.assertTrue(err)
        self.claim("conflict", close=True)
        self.assertFalse(self.state.exists())

    def test_invalid_v2_closed_records_and_active_reuse_fail_closed(self):
        live = {"attempt_id": "first", "input_revision": REV}
        for data in (
            {"schema_version": 2, "claims": {}},
            {"schema_version": 2, "claims": {}, "closed": {}},
            {"schema_version": 2, "claims": {}, "closed": {"A": {}}},
            {"schema_version": 2, "claims": {}, "closed": {"A": {"first": "short"}}},
            {"schema_version": 2, "claims": {}, "closed": {"A": {"bad id": REV}}},
            {"schema_version": 2, "claims": {"A": live}, "closed": {"A": {"first": OTHER_REV}}},
        ):
            with self.subTest(data=data):
                self.state.write_text(json.dumps(data), encoding="utf-8")
                before = self.snapshot()
                for close in (False, True):
                    code, out, err = run_cli(*args(self.directory, close=close))
                    self.assertEqual((code, out), (1, ""))
                    self.assertTrue(err)
                self.assertEqual(self.snapshot(), before)

    def test_capacity_keeps_closed_records_but_still_allows_close_and_replay(self):
        claims = {"A": {"attempt_id": "first", "input_revision": REV}}
        archived = {f"attempt-{i}": REV for i in range(1023)}
        original = {"schema_version": 2, "claims": claims, "closed": {"B": archived}}
        self.state.write_text(json.dumps(original), encoding="utf-8")
        before = self.snapshot()
        code, out, err = run_cli(*args(self.directory, task="C"))
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err)
        self.assertEqual(self.snapshot(), before)
        self.claim("closed", close=True)
        closed = self.snapshot()
        self.claim("already_closed", close=True)
        self.claim("conflict")
        self.assertEqual(self.snapshot(), closed)
        data = json.loads(closed[0])
        self.assertEqual(data["claims"], {})
        self.assertEqual(data["closed"], {"A": {"first": REV}, "B": archived})

    def test_concurrent_close_is_recorded_once_across_cli_processes(self):
        self.claim("reserved")
        observed = []
        with start_claim(self.directory, close=True) as first, \
             start_claim(self.directory, close=True) as second:
            for process in (first, second):
                out, err = process.communicate(timeout=10)
                self.assertEqual((process.returncode, err), (0, b""))
                observed.append(json.loads(out)["status"])
        self.assertCountEqual(observed, ["closed", "already_closed"])
        self.claim("reserved", attempt="new")
        before = self.snapshot()
        with start_claim(self.directory, close=True) as late:
            out, err = late.communicate(timeout=10)
        self.assertEqual((late.returncode, err), (0, b""))
        self.assertEqual(json.loads(out)["status"], "already_closed")
        self.assertEqual(self.snapshot(), before)

    def test_inspection_is_read_only_in_pristine_and_populated_directories(self):
        forbidden = AssertionError("inspection must not lock, mutate, or start external work")
        with (
            patch("project_controller.claim._check_lock_path", side_effect=forbidden),
            patch("project_controller.claim.history_lock", side_effect=forbidden),
            patch("project_controller.claim._transition", side_effect=forbidden),
            patch("project_controller.claim._write_claims", side_effect=forbidden),
            patch("os.mkdir", side_effect=forbidden),
            patch("os.replace", side_effect=forbidden),
            patch("socket.socket.connect", side_effect=forbidden),
            patch("subprocess.Popen", side_effect=forbidden),
        ):
            self.claim("not_recorded", inspect=True)
            self.assertEqual(list(self.directory.iterdir()), [])

        self.claim("reserved")
        before = self.snapshot()
        paths = {path: path.stat().st_mtime_ns for path in self.directory.rglob("*")}
        with patch("project_controller.claim.history_lock", side_effect=forbidden):
            self.claim("active", inspect=True)
            self.claim("not_recorded", task="B", inspect=True)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual({path: path.stat().st_mtime_ns for path in self.directory.rglob("*")}, paths)

    def test_inspection_distinguishes_active_retired_and_competing_attempts(self):
        self.claim("reserved")
        self.claim("active", inspect=True)
        self.claim("conflict", revision=OTHER_REV, inspect=True)
        self.claim("conflict", attempt="new", inspect=True)

        self.claim("closed", close=True)
        self.claim("closed", inspect=True)
        self.claim("conflict", revision=OTHER_REV, inspect=True)
        self.claim("not_recorded", attempt="new", inspect=True)
        self.claim("reserved", revision=OTHER_REV, attempt="new")
        before = self.snapshot()
        self.claim("closed", inspect=True)
        self.claim("active", revision=OTHER_REV, attempt="new", inspect=True)
        self.claim("conflict", attempt="new", inspect=True)
        self.claim("conflict", attempt="unrecorded", inspect=True)
        self.assertEqual(self.snapshot(), before)

    def test_inspection_rejects_arg_conflicts_before_filesystem_access(self):
        with patch("project_controller.claim._state_directory",
                   side_effect=AssertionError("ambiguous inspection must not access filesystem")):
            for opts in (["--inspect", "--inspect"], ["--inspect", "--close"],
                         ["--inspect", "--confirm-stopped"],
                         ["--inspect", "--close", "--confirm-stopped"]):
                with self.subTest(opts=opts):
                    code, out, err = run_cli(*args(self.directory), *opts)
                    self.assertEqual((code, out), (2, ""))
                    self.assertTrue(err)

    def test_inspection_fails_closed_when_read_loses_an_observed_registry(self):
        self.claim("reserved")
        before = self.snapshot()
        with patch("project_controller.local_file.open", create=True, side_effect=FileNotFoundError) as opened:
            code, out, err = run_cli(*args(self.directory, inspect=True))
        opened.assert_called_once()
        self.assertEqual(opened.call_args.args, (str(self.state.resolve()), "rb"))
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err)
        self.assertNotIn(str(self.directory), err)
        self.assertEqual(self.snapshot(), before)

    def test_inspection_does_not_replace_malformed_state(self):
        self.state.write_bytes(b'{"schema_version":2,"claims":{},"closed":{}}')
        before = self.snapshot()
        code, out, err = run_cli(*args(self.directory, inspect=True))
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(list(self.directory.iterdir()), [self.state])
