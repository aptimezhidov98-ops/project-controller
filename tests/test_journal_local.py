"""Public acceptance of the local simulated dispatch journal."""

import json
import multiprocessing
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_plan_local import run_cli

REPOSITORY = Path(__file__).resolve().parents[1]
TARGET = {"task_id": "build", "input_revision": "a" * 64, "attempt_id": "try-3"}


def run_with_paused_publish(path, argv, connection, release):
    """Keep the first process inside its public CLI call at the commit boundary."""
    original_replace = os.replace

    def wait_for_competitor(source, destination, *args, **kwargs):
        if Path(destination).resolve() == path.resolve():
            connection.send(("publishing", None))
            if not release.wait(10):
                raise TimeoutError("test did not release journal publication")
        return original_replace(source, destination, *args, **kwargs)

    try:
        with patch("os.replace", side_effect=wait_for_competitor):
            connection.send(("result", run_cli(*argv)))
    finally:
        connection.close()


class JournalLocalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.path = self.directory / "fixture-journal.json"

    def run_process(self, *args):
        return subprocess.run([sys.executable, "-B", "-m", "project_controller", *map(str, args)],
                              cwd=REPOSITORY, capture_output=True, timeout=10, check=False)

    def journal_args(self, cursor=None, **changes):
        args = ["journal", "--file", self.path]
        if cursor is not None:
            args += ["--through", cursor]
            for key, value in {**TARGET, **changes}.items():
                args += ["--" + key.replace("_", "-"), value]
        return args

    def expected_report(self, process, status, next_action, *, target=TARGET):
        self.assertEqual((process.returncode, process.stderr), (0, b""))
        report = json.loads(process.stdout)
        self.assertEqual(report["target"], target)
        self.assertEqual((report["status"], report["next_action"]), (status, next_action))
        self.assertEqual((report["evidence_source"], report["authorization"]),
                         ("simulated", "not_evaluated"))
        return report

    def assert_rejected(self, process):
        self.assertNotEqual(process.returncode, 0)
        self.assertEqual(process.stdout, b"")
        self.assertTrue(process.stderr)
        self.assertNotIn(b"Traceback", process.stderr)

    def test_explicit_unknown_starts_a_simulation_without_claiming_no_dispatch(self):
        self.expected_report(self.run_process(*self.journal_args("unknown")), "unknown", "reconcile_status")
        self.assertTrue(self.path.is_file())

    def test_journal_is_explicitly_simulated_and_cannot_be_read_as_caller_evidence(self):
        self.expected_report(self.run_process(*self.journal_args("sent")), "sent", "check_receipt")
        input_bytes = self.path.read_bytes()
        document = json.loads(input_bytes)
        self.assertEqual(set(document), {"schema_version", "evidence_source", "snapshot"})
        self.assertEqual(document["evidence_source"], "simulated")
        self.assertEqual(document["snapshot"]["target"], TARGET)
        self.assert_rejected(self.run_process("dispatch", "--file", self.path))
        self.assertEqual(self.path.read_bytes(), input_bytes)

    def test_each_cursor_survives_exit_and_reopens_from_the_explicit_file(self):
        for status, action, kinds in (
            ("unknown", "reconcile_status", []),
            ("sent", "check_receipt", ["sent"]),
            ("accepted", "check_progress", ["sent", "accepted"]),
            ("result_received", "review_result", ["sent", "accepted", "result_received"]),
        ):
            with self.subTest(status=status):
                write = self.run_process(*self.journal_args(status))
                report = self.expected_report(write, status, action)
                original = self.path.read_bytes(), self.path.stat().st_mtime_ns
                rows = json.loads(original[0])["snapshot"]["observations"]
                self.assertEqual([row["kind"] for row in rows], kinds)
                self.assertEqual(len({row["event_id"] for row in rows}), len(rows))
                for row in rows:
                    self.assertEqual({field: row[field] for field in TARGET}, TARGET)
                if status == "result_received":
                    self.assertRegex(rows[-1]["result_sha256"], r"^[0-9a-f]{64}$")
                read = self.run_process(*self.journal_args())
                self.assertEqual(self.expected_report(read, status, action), report)
                self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), original)

    def test_exact_and_earlier_replay_preserve_bytes_mtime_and_latest_state(self):
        expected = self.expected_report(self.run_process(*self.journal_args("result_received")),
                                        "result_received", "review_result")
        os.utime(self.path, (1_500_000_000, 1_500_000_000))
        preserved = self.path.read_bytes(), self.path.stat().st_mtime_ns
        for cursor in ("result_received", "unknown", "sent", "accepted", "result_received"):
            with self.subTest(cursor=cursor):
                actual = self.run_process(*self.journal_args(cursor))
                self.assertEqual(self.expected_report(actual, "result_received", "review_result"), expected)
                self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), preserved)

    def test_other_task_revision_or_attempt_cannot_overwrite_current_journal(self):
        self.expected_report(self.run_process(*self.journal_args("sent")), "sent", "check_receipt")
        preserved = self.path.read_bytes(), self.path.stat().st_mtime_ns
        for change in ({"task_id": "other"}, {"input_revision": "b" * 64}, {"attempt_id": "try-4"}):
            with self.subTest(change=change):
                self.assert_rejected(self.run_process(*self.journal_args("result_received", **change)))
                self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), preserved)
        self.expected_report(self.run_process(*self.journal_args()), "sent", "check_receipt")

    def test_missing_read_or_partial_or_verifying_write_does_not_create_file(self):
        arguments = [
            self.journal_args(),
            self.journal_args("sent")[:-2],
            [*self.journal_args(), "--through", "sent"],
            self.journal_args("result_verified"),
        ]
        for argv in arguments:
            with self.subTest(argv=argv):
                self.assert_rejected(self.run_process(*argv))
                self.assertEqual(list(self.directory.iterdir()), [])

    def test_invalid_or_non_journal_file_is_not_replaced_or_reported(self):
        plain_dispatch = json.dumps({"schema_version": 1, "target": TARGET, "observations": []}).encode()
        prefix = b'{"schema_version":1,"evidence_source":"caller_supplied","evidence_source":"simulated",'
        duplicate = prefix + b'"snapshot":' + plain_dispatch + b"}"
        for invalid in (b'{"incomplete":', duplicate, b'{"byte":"\xff"}', plain_dispatch):
            with self.subTest(invalid=invalid):
                self.path.write_bytes(invalid)
                original = self.path.read_bytes(), self.path.stat().st_mtime_ns
                for action in (None, "result_received"):
                    self.assert_rejected(self.run_process(*self.journal_args(action)))
                    self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), original)

    def test_simulation_report_does_not_contact_services_or_launch_executors(self):
        forbidden = AssertionError("the simulation is local; it must not start an executor")
        with (patch("socket.socket.connect", side_effect=forbidden),
              patch("socket.getaddrinfo", side_effect=forbidden),
              patch("subprocess.Popen", side_effect=forbidden),
              patch("os.system", side_effect=forbidden)):
            code, out, err = run_cli(*self.journal_args("result_received"))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["evidence_source"], "simulated")

    def test_failed_publication_preserves_previously_readable_snapshot(self):
        self.expected_report(self.run_process(*self.journal_args("sent")), "sent", "check_receipt")
        before = self.path.read_bytes(), self.path.stat().st_mtime_ns
        files_before = set(self.directory.iterdir())
        # The writer resolves the parent directory. Windows may spell that
        # directory differently from the temporary directory used by the test.
        with patch("project_controller.journal.os.replace",
                   side_effect=OSError("test-injected publication failure")) as replace:
            code, out, err = run_cli(*self.journal_args("result_received"))
        replace.assert_called_once()
        self.assertTrue(Path(replace.call_args.args[1]).samefile(self.path))
        self.assertNotEqual(code, 0)
        self.assertEqual(out, "")
        self.assertTrue(err)
        self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), before)
        self.assertEqual(set(self.directory.iterdir()), files_before)
        self.expected_report(self.run_process(*self.journal_args()), "sent", "check_receipt")
        self.expected_report(self.run_process(*self.journal_args("result_received")),
                             "result_received", "review_result")

    def test_two_competing_writers_cannot_claim_the_same_path_for_distinct_targets(self):
        context = multiprocessing.get_context("spawn")
        for first, second, stage, action in (
            ("race-A", "race-B", "sent", "check_receipt"),
            ("race-B", "race-A", "accepted", "check_progress"),
        ):
            with self.subTest(first=first):
                self.path = self.directory / f"{first}.json"
                release = context.Event()
                receiving, sending = context.Pipe(duplex=False)
                args = self.journal_args(stage, attempt_id=first)
                worker = context.Process(target=run_with_paused_publish,
                                         args=(self.path, args, sending, release))
                worker.start()
                sending.close()
                try:
                    self.assertTrue(receiving.poll(10), "writer never reached publication")
                    self.assertEqual(receiving.recv(), ("publishing", None))
                    self.assert_rejected(self.run_process(*self.journal_args("result_received",
                                                                             attempt_id=second)))
                    self.assertFalse(self.path.exists())
                    release.set()
                    self.assertTrue(receiving.poll(10), "first writer never completed")
                    phase, result = receiving.recv()
                    self.assertEqual(phase, "result")
                    self.assertEqual((result[0], result[2]), (0, ""))
                finally:
                    release.set()
                    worker.join(10)
                    if worker.is_alive():
                        worker.terminate()
                        worker.join(10)
                    receiving.close()
                    worker.close()
                self.expected_report(self.run_process(*self.journal_args()), stage, action,
                                     target={**TARGET, "attempt_id": first})
