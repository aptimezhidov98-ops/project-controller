"""Public CLI log briefs are bounded observations, never test attestations."""

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_plan_local import run_cli

_PROFILE = "unittest-text-v1"
_OK = b"...\n----------------------------------------------------------------------\nRan 3 tests in 0.001s\n\nOK\n"


def digest(data):
    return hashlib.sha256(data).hexdigest()


class LogBriefTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "private-file.log"

    def args(self, data, *, exit_code="0", capture="complete", pin=None):
        self.path.write_bytes(data)
        return ["log-brief", "--profile", _PROFILE, "--file", str(self.path),
                "--sha256", pin or digest(data), "--source-exit", exit_code, "--capture", capture]

    def report(self, flags, code):
        rc, out, err = run_cli(*flags)
        self.assertEqual((rc, err), (code, ""), out)
        self.assertLessEqual(len(out.replace("\n", "\r\n").encode("utf-8")), 4096)
        self.assertNotIn(str(self.path), out)
        result = json.loads(out)
        self.assertEqual(result["kind"], "unittest_log_brief_v1")
        self.assertEqual((result["review"], result["acceptance"], result["authorization"]),
                         ("not_evaluated", "not_evaluated", "not_evaluated"))
        return result

    def test_complete_repeated_log_shows_footer_and_real_byte_savings_without_writes(self):
        data = b".\n" * 5000 + b"Ran 5000 tests in 1.250s\n\nOK\n"
        flags = self.args(data)
        before = self.path.stat().st_mtime_ns
        result = self.report(flags, 0)
        self.assertFalse(result["failure_signal"] or result["incomplete"] or result["conflict"])
        self.assertEqual(result["source"]["sha256"], digest(data))
        self.assertEqual(result["source"]["bytes"], len(data))
        self.assertEqual(result["source"]["reported_exit"], 0)
        self.assertEqual(result["scan"]["total_lines"], 5003)
        self.assertEqual(result["progress"]["dots"], 5000)
        self.assertEqual(result["footer"]["ran"], 5000)
        self.assertEqual(result["footer"]["status"], "ok")
        self.assertEqual(result["groups"][0], {"category": "progress", "first": 1, "last": 5000, "count": 5000})
        self.assertEqual(result["last_status"], {"line": 5003, "category": "ok"})
        self.assertEqual(result["omitted_lines"], 0)
        self.assertEqual(self.path.read_bytes(), data)
        self.assertEqual(self.path.stat().st_mtime_ns, before)
        process = subprocess.run([sys.executable, "-B", "-m", "project_controller", *flags],
                                 capture_output=True, timeout=15, check=False)
        self.assertEqual((process.returncode, process.stderr), (0, b""))
        self.assertEqual(json.loads(process.stdout), result)
        self.assertLess(len(process.stdout), len(data) // 3)

    def test_same_bytes_different_reported_exit_and_capture_have_separate_meaning(self):
        for exit_code, capture, code, failure, incomplete, conflict in (
                ("0", "complete", 0, False, False, False),
                ("7", "complete", 3, True, True, True),
                ("-9", "complete", 3, True, True, True),
                ("unknown", "complete", 4, False, True, False),
                ("0", "truncated", 4, False, True, False),
                ("0", "interrupted", 4, False, True, False),
                ("0", "unknown", 4, False, True, False),
                ("7", "truncated", 3, True, True, True)):
            with self.subTest(exit=exit_code, capture=capture):
                result = self.report(self.args(_OK, exit_code=exit_code, capture=capture), code)
                self.assertEqual((result["failure_signal"], result["incomplete"], result["conflict"]),
                                 (failure, incomplete, conflict))
                self.assertEqual(result["source"]["reported_exit"], None if exit_code == "unknown" else int(exit_code))
                self.assertEqual(result["source"]["capture"], capture)
                self.assertEqual(result["source"]["sha256"], digest(_OK))

    def test_failure_markers_and_exact_grouping_never_expose_opaque_strings(self):
        data = (b".F\r\nFAIL: test_SECRET_ID\r\nTraceback (most recent call last):\r\n"
                b"  File /secret/path.py\r\n  File /secret/path.py\r\n  File /other/path.py\r\n"
                b"  File /other/path.py\n\x1b[31mPRIVATE\x1b[0m\nAssertionError: private_reason\n"
                b"Ran 2 tests in 0.1s\nFAILED (failures=1)\n")
        result = self.report(self.args(data), 3)
        self.assertTrue(result["failure_signal"] and result["incomplete"] and result["conflict"])
        self.assertEqual(result["first_failure"], {"line": 1, "category": "progress"})
        self.assertEqual(result["last_status"], {"line": 11, "category": "failed"})
        self.assertEqual(result["footer"]["counts"]["failures"], 1)
        self.assertEqual(result["progress"]["failures"], 1)
        groups = [g for g in result["groups"] if g["category"] == "opaque"]
        self.assertEqual([(g["first"], g["last"], g["count"]) for g in groups],
                         [(4, 5, 2), (6, 6, 1), (7, 7, 1), (8, 8, 1), (9, 9, 1)])
        out = json.dumps(result)
        for value in ("SECRET_ID", "/secret/path.py", "/other/path.py", "PRIVATE", "private_reason", "Traceback ("):
            self.assertNotIn(value, out)

    def test_statuses_expected_and_unexpected_failures_not_hidden(self):
        for progress, summary, counter, code in ((b".s", b"OK (skipped=1)", "skipped", 4),
                                                  (b".x", b"OK (expected failures=1)", "expected_failures", 4),
                                                  (b".u", b"FAILED (unexpected successes=1)", "unexpected_successes", 3)):
            with self.subTest(summary=summary):
                data = progress + b"\nRan 2 tests in 0.1s\n" + summary + b"\n"
                result = self.report(self.args(data, exit_code="1" if code == 3 else "0"), code)
                self.assertEqual(result["footer"]["counts"][counter], 1)
                self.assertEqual(result["progress"][counter], 1)
                self.assertEqual(result["failure_signal"], code == 3)
        data = b"u\nUNEXPECTED SUCCESS: private-test\nRan 1 test in 0.1s\nFAILED (unexpected successes=1)\n"
        self.assertEqual(self.report(self.args(data, exit_code="1"), 3)["counts"]["unexpected_success"], 1)

    def test_missing_duplicate_malformed_or_contradictory_summary_is_incomplete(self):
        for data, code in ((b"", 4), (b"...\n", 4), (_OK + b"OK\n", 4), (_OK + b"FAILED\n", 3),
                           (_OK + b"Ran 3 tests in 0.1s\n", 4),
                           (b".\nRan 2 tests in 0.1s\nOK\n", 4),
                           (b".\nRan 1 test in 0.1s\nOK (skipped=1, skipped=1)\n", 4),
                           (b".\nRan 1 test in 0.1s\nOK (arbitrary=123)\n", 4),
                           (b".\nRan 1 test in 0.1s\nOK\x00\n", 4),
                           (b".\nRan 1 test in 0.1s\nOK", 4)):
            with self.subTest(data=data[:40]):
                self.assertTrue(self.report(self.args(data), code)["incomplete"])
        self.assertIsNone(self.report(self.args(_OK + b"OK\n"), 4)["footer"]["status"])

    def test_literal_failure_marker_contradicts_footer(self):
        for data in (b"F\nERROR: synthetic\nRan 1 test in 0.1s\nFAILED (failures=1)\n",
                     b".\nRan 1 test in 0.1s\nFAILED\n"):
            with self.subTest(data=data):
                result = self.report(self.args(data, exit_code="1"), 3)
                self.assertTrue(result["conflict"] and result["incomplete"])

    def test_malformed_standard_markers_preserve_negative_signal_without_parsing_details(self):
        cases = ((b".\nRan 1 test in 0.1s\nFAILED (arbitrary=123)\n", 3, "failed", "failed"),
                 (b"ERROR: demo\x00\nRan 1 test in 0.1s\nOK\n", 3, "error", "ok"),
                 (b"ERROR: \xff\n", 3, "error", None),
                 (b"ERROR: " + b"x" * 4097 + b"\n", 3, "error", None),
                 (_OK + b"FAILED (arbitrary=123)\n", 3, "failed", "failed"),
                 (b"FAILED to start unrelated program\n", 4, None, None),
                 (b"\x1b[31mERROR: demo\n", 4, None, None))
        for data, code, failure, status in cases:
            with self.subTest(failure=failure, status=status):
                result = self.report(self.args(data), code)
                self.assertEqual(result["counts"]["opaque"], 1)
                self.assertTrue(result["incomplete"])
                self.assertEqual(result["failure_signal"], failure is not None)
                self.assertEqual(result["first_failure"]["category"] if failure else result["first_failure"], failure)
                self.assertEqual(result["last_status"]["category"] if status else result["last_status"], status)
                self.assertEqual(result["footer"]["status"], "ok" if status == "ok" else None)
                self.assertNotIn("arbitrary", json.dumps(result))
                self.assertNotIn("demo", json.dumps(result))

    def test_confirmed_lower_bounds_and_intrinsic_status_conflict_survive_incomplete_input(self):
        cases = ((b"FF\nsynthetic opaque detail\nRan 2 tests in 0.001s\nFAILED (failures=1)\n", "1", 3),
                 (b".ss\nsynthetic opaque detail\nRan 3 tests in 0.001s\nOK (skipped=1)\n", "0", 4),
                 (b"s\nsynthetic opaque detail\nRan 1 test in 0.001s\nOK\n", "0", 4),
                 (b"FF\nFAILED (failures=1)\n", "unknown", 3),
                 (b"OK (failures=1)\n", "unknown", 3),
                 (b"F\nOK (bad-counter=1)\n", "unknown", 3),
                 (b"...\nsynthetic opaque detail\nRan 2 tests in 0.001s\nOK\n", "0", 4),
                 (b"...\nRan 2 tests in 0.001s\n", "unknown", 4))
        for data, source, code in cases:
            with self.subTest(data=data[:30]):
                result = self.report(self.args(data, exit_code=source), code)
                self.assertTrue(result["conflict"] and result["incomplete"])
        # Even with an explicitly incomplete capture the visible lower bound is contradictory.
        data = b"FF\nFAILED (failures=1)\n"
        self.assertTrue(self.report(self.args(data, exit_code="unknown", capture="truncated"), 3)["conflict"])

    def test_missing_progress_is_not_a_proven_conflict_for_partial_or_opaque_capture(self):
        data = b"Ran 3 tests in 0.001s\nOK\n"
        self.assertTrue(self.report(self.args(data), 4)["conflict"])
        for capture in ("unknown", "truncated", "interrupted"):
            with self.subTest(capture=capture):
                result = self.report(self.args(data, capture=capture), 4)
                self.assertTrue(result["incomplete"])
                self.assertFalse(result["conflict"])
        for incomplete in (data.rstrip(b"\n"), b"opaque\n" + data, _OK + b"opaque tail\n"):
            with self.subTest(data=incomplete):
                result = self.report(self.args(incomplete), 4)
                self.assertTrue(result["incomplete"])
                self.assertFalse(result["conflict"])
        self.assertTrue(self.report(self.args(_OK + b".\n"), 4)["conflict"])

    def test_progress_events_are_not_summed_as_tests_when_fixtures_or_subtests_add_events(self):
        for data, source, code in ((b"FFF\nRan 1 test in 0.001s\nFAILED (failures=3)\n", "1", 3),
                                   (b"s.\nRan 1 test in 0.001s\nOK (skipped=1)\n", "0", 4),
                                   (b"s\nRan 0 tests in 0.001s\nOK (skipped=1)\n", "0", 4)):
            with self.subTest(data=data):
                self.assertFalse(self.report(self.args(data, exit_code=source), code)["conflict"])

    def test_bare_status_followed_by_a_damaged_boundary_preserves_only_the_known_marker(self):
        for data in (b"FAILED\x00\n", b"FAILED\xff\n", b"FAILED\xc2\n",
                     "FAILED\u200b\n".encode("utf-8")):
            with self.subTest(data=data):
                result = self.report(self.args(data, exit_code="unknown"), 3)
                self.assertEqual(result["counts"], {"opaque": 1})
                self.assertTrue(result["failure_signal"] and result["incomplete"])
                self.assertEqual(result["last_status"], {"line": 1, "category": "failed"})
                self.assertIsNone(result["footer"]["status"])
        for data in (b"FAILED to start unrelated program\n", b"FAILEDish\x00\n",
                     "FAILED\ufffd\n".encode("utf-8"), "FAILEDЖ".encode() + b"\xff\n"):
            with self.subTest(data=data):
                result = self.report(self.args(data, exit_code="unknown"), 4)
                self.assertFalse(result["failure_signal"])
                self.assertIsNone(result["last_status"])
        result = self.report(self.args(b"F\nOK\x00\n", exit_code="unknown"), 3)
        self.assertEqual(result["last_status"], {"line": 2, "category": "ok"})
        self.assertTrue(result["conflict"])
        self.assertIsNone(result["footer"]["status"])

    def test_known_pre_summary_events_cannot_follow_the_summary_boundary(self):
        cases = ((b".\nRan 1 test in 0.1s\nOK\n" + b"-" * 70 + b"\n", "0", 4),
                 (b".\nRan 1 test in 0.1s\n" + b"=" * 70 + b"\nOK\n", "0", 4),
                 (b"F\nRan 1 test in 0.1s\nFAILED (failures=1)\nFAIL: synthetic\n", "1", 3),
                 (b"F\nRan 1 test in 0.1s\nFAIL: synthetic\nFAILED (failures=1)\n", "1", 3),
                 (b"E\nRan 1 test in 0.1s\nFAILED (errors=1)\nTraceback (most recent call last):\n", "1", 3),
                 (b"E\nRan 1 test in 0.1s\nFAILED (errors=1)\nERROR: synthetic\x00\n", "1", 3),
                 (b"F\nRan 1 test in 0.1s\nFAIL: synthetic\xff\nFAILED (failures=1)\n", "1", 3),
                 (b"FAILED (unexpected successes=1)\nUNEXPECTED SUCCESS: synthetic\n", "1", 3),
                 (b"FAILED (errors=1)\nERROR: " + b"x" * 4097 + b"\n", "1", 3))
        for data, source, code in cases:
            with self.subTest(data=data[:60]):
                result = self.report(self.args(data, exit_code=source), code)
                self.assertTrue(result["conflict"] and result["incomplete"])
        # Recognizable details preceding Ran are normal; unknown tails are not proven conflicts.
        valid = b"F\nFAIL: synthetic\nTraceback (most recent call last):\nRan 1 test in 0.1s\nFAILED (failures=1)\n"
        for tail in (b"", b"\n", b"unknown synthetic detail\n"):
            self.assertFalse(self.report(self.args(valid + tail, exit_code="1"), 3)["conflict"])
        self.assertFalse(self.report(self.args(_OK + b"opaque tail\n"), 4)["conflict"])

    def test_source_scan_and_presentation_limits_are_independent(self):
        result = self.report(self.args(b"\n" * 20001 + _OK), 4)
        self.assertTrue(result["scan"]["truncated"])
        self.assertEqual(result["scan"]["lines_seen"], 20000)
        self.assertIsNone(result["scan"]["total_lines"])
        self.assertEqual(result["omitted_lines"], 0)
        data = b"\n".join(f"строка {i}".encode() for i in range(250)) + b"\n" + _OK
        result = self.report(self.args(data), 4)
        self.assertFalse(result["scan"]["truncated"])
        self.assertEqual(result["source"]["capture"], "complete")
        self.assertGreater(result["omitted_groups"], 0)
        self.assertGreater(result["omitted_lines"], 0)
        self.assertEqual(result["counts"]["opaque"], 250)
        self.assertEqual(result["footer"]["ran"], 3)
        self.assertEqual(sum(g["count"] for g in result["groups"]) + result["omitted_lines"], result["scan"]["lines_seen"])
        long = b"." * 4097 + b"\nRan 4097 tests in 0.1s\nOK\n"
        self.assertEqual(self.report(self.args(long), 4)["counts"]["opaque"], 1)
        self.assertFalse(self.report(self.args(_OK.replace(b"\n", b"\r\n")), 0)["incomplete"])

    def test_unavailable_or_wrong_pin_does_not_invent_observations(self):
        for flags, remove, code in ((self.args(_OK, pin="0" * 64), False, 4),
                                    (self.args(_OK), True, 4)):
            if remove:
                self.path.unlink()
            result = self.report(flags, code)
            self.assertIsNone(result["source"]["sha256"])
            self.assertIsNone(result["scan"]["total_lines"])
            self.assertEqual(result["groups"], [])
        oversized = b"x" * (2 * 1024 * 1024 + 1)
        self.assertIsNone(self.report(self.args(oversized, exit_code="9"), 3)["source"]["sha256"])

    def test_duplicate_invalid_and_unknown_args_are_rejected_without_io_or_echo(self):
        flags = self.args(_OK)
        for extra in (("--profile", _PROFILE), ("--file", "PRIVATE-path"),
                      ("--sha256", "x"), ("--source-exit", "0"), ("--capture", "complete"),
                      ("--unknown-option", "PRIVATE-value")):
            with self.subTest(extra=extra), patch("project_controller.local_file.read_local_bytes", side_effect=AssertionError("IO")):
                rc, out, err = run_cli(*flags, *extra)
                self.assertEqual((rc, out), (2, ""))
                self.assertNotIn("PRIVATE", err)
        for flag, value in (("--sha256", "PRIVATE-value"), ("--source-exit", "PRIVATE-value"),
                            ("--capture", "PRIVATE-value"), ("--profile", "PRIVATE-profile")):
            bad = list(flags)
            bad[bad.index(flag) + 1] = value
            rc, out, err = run_cli(*bad)
            self.assertEqual((rc, out), (2, ""))
            self.assertNotIn("PRIVATE", err)
