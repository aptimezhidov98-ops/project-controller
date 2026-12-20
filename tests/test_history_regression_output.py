"""A saved newer attempt changes the advice, not the sampled GitHub report."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_wait_attempt_freshness as wait_cases
from test_history_concurrency import cli
from test_wait_attempt_freshness import row

from project_controller.__main__ import main


class HistoryRegressionOutputTests(unittest.TestCase):
    def wait(self, history, *samples, target="pr", fmt="json"):
        return wait_cases.WaitAttemptFreshnessTests().invoke(
            samples, target=target, fmt=fmt, history=history
        )

    def assert_recheck(self, output):
        actions = [line for line in output.splitlines() if line.startswith("Next action:")]
        self.assertEqual(len(actions), 1)
        self.assertRegex(actions[0].lower(), r"\b(recheck|repeat)\b")
        self.assertNotIn("continue review", output.lower())

    def assert_rollback_explained(self, output):
        lines = [line.lower() for line in output.splitlines()
                 if not line.startswith("Next action:")]
        explanation = [line for line in lines if "attempt" in line and any(
            term in line for term in ("older", "regress", "rollback", "stale", "newer")
        )]
        # The handoff already mentions "newer attempts" generically. That caveat
        # must not satisfy this test when the observed history conflict is omitted.
        self.assertTrue(any("history" in line or "older" in line or "regress" in line
                            or "rollback" in line or "stale" in line for line in explanation),
                        output)
        self.assertIn("history", output.lower())

    def test_known_regression_in_completed_wait_is_explained_in_every_format(self):
        for target in ("pr", "branch"):
            for fmt in ("json", "text", "handoff"):
                with self.subTest(target=target, fmt=fmt), tempfile.TemporaryDirectory() as history:
                    failed = [row(3, "failure")]
                    code, seed = self.wait(history, failed, failed, target=target)
                    self.assertEqual((code, seed["summary"], seed["comparison"]["status"]),
                                     (0, "failed", "first"))
                    path, = Path(history).glob("*.json")
                    before = path.read_bytes()
                    stale = [row(2)]
                    code, output = self.wait(history, stale, stale, target=target, fmt=fmt)
                    self.assertEqual((code, path.read_bytes()), (3, before))
                    if fmt == "json":
                        self.assertEqual((output["summary"], output["wait_reason"]),
                                         ("inconclusive", "completed"))
                        self.assertEqual(output["workflow_runs"][0]["run_attempt"], 2)
                        self.assertEqual(output["comparison"]["status"], "not_saved")
                        self.assertEqual(output["comparison"].get("reason"), "attempt_regression")
                        self.assertEqual(output["next_action"]["kind"], "recheck")
                        self.assertEqual(output["next_action"]["head_sha"], output["head_sha"])
                        self.assertNotIn("next_step", output["comparison"])
                    else:
                        self.assertIn("inconclusive", output)
                        self.assertNotIn("Observed completion confirmed", output)
                        if fmt == "text":
                            self.assertIn("Wait result: completed", output)
                            self.assertIn("success | attempt 2", output)
                        self.assert_rollback_explained(output)
                        self.assert_recheck(output)

    def test_without_next_action_uses_only_the_existing_history_suggestion(self):
        def without_next_action():
            with patch("sys.argv", [arg for arg in sys.argv if arg != "--next-action"]):
                return main()

        with tempfile.TemporaryDirectory() as history:
            failed, stale = [row(3, "failure")], [row(2)]
            self.wait(history, failed, failed)
            path, = Path(history).glob("*.json")
            before = path.read_bytes()
            for fmt in ("json", "text"):
                with self.subTest(fmt=fmt), patch.object(wait_cases, "main", without_next_action):
                    code, output = self.wait(history, stale, stale, fmt=fmt)
                    self.assertEqual((code, path.read_bytes()), (3, before))
                    if fmt == "json":
                        self.assertNotIn("next_action", output)
                        self.assertEqual(output["comparison"].get("reason"), "attempt_regression")
                        self.assertRegex(output["comparison"]["next_step"].lower(), r"\b(recheck|repeat)\b")
                    else:
                        self.assert_rollback_explained(output)
                        self.assertNotIn("Next action:", output)
                        suggestions = [line for line in output.splitlines() if line.startswith("Next:")]
                        self.assertEqual(len(suggestions), 1)
                        self.assertRegex(suggestions[0].lower(), r"\b(recheck|repeat)\b")

    def test_later_attempt_and_unavailable_history_are_not_regressions(self):
        with tempfile.TemporaryDirectory() as history:
            failed, current = [row(3, "failure")], [row(4)]
            self.wait(history, failed, failed)
            path, = Path(history).glob("*.json")
            before = path.read_bytes()
            code, result = self.wait(history, current, current)
            self.assertEqual((code, result["comparison"]["status"], result["next_action"]["kind"]),
                             (0, "changed", "continue_review"))
            self.assertNotEqual(result["comparison"].get("reason"), "attempt_regression")
            self.assertNotEqual(path.read_bytes(), before)

            invalid_directory = Path(history) / "not-a-directory"
            invalid_directory.write_bytes(b"not a directory")
            code, result = self.wait(invalid_directory, current, current)
            self.assertEqual((code, result["comparison"]["status"], result["next_action"]["kind"]),
                             (0, "unavailable", "continue_review"))
            self.assertNotEqual(result["comparison"].get("reason"), "attempt_regression")
            self.assertEqual(invalid_directory.read_bytes(), b"not a directory")

    def test_concurrent_update_proves_regression_only_for_same_run(self):
        for run, reason, action in ((10, "attempt_regression", "recheck"),
                                    (20, None, "continue_review")):
            with self.subTest(saved_run=run), tempfile.TemporaryDirectory() as directory:
                history = Path(directory)
                self.assertEqual(cli(history, 1)[0], 0)
                path, = history.glob("*.json")
                middle = None

                def newer_writer(_evidence, *, history=history, run=run, path=path):
                    nonlocal middle
                    self.assertEqual(cli(history, 3, run_id=run)[0], 0)
                    middle = path.read_bytes()

                # The outer CLI captures its history baseline before reading its
                # workflow page. Real writer B commits during that read.
                code, result, stderr, _ = cli(history, 2, gate=("read", newer_writer))
                self.assertIsNotNone(middle)
                self.assertEqual((code, stderr, path.read_bytes()), (3 if reason else 0, "", middle))
                self.assertEqual(result["comparison"]["status"], "not_saved")
                if reason is None:
                    self.assertNotEqual(result["comparison"].get("reason"), "attempt_regression")
                else:
                    self.assertEqual(result["comparison"].get("reason"), reason)
                self.assertEqual(result["next_action"]["kind"], action)
