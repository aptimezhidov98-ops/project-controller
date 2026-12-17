import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from project_controller.__main__ import main
from project_controller.summary import summarize_runs


def run(conclusion=None, status="completed"):
    return {"status": status, "conclusion": conclusion}


class SummaryTests(unittest.TestCase):
    def test_summarize_runs(self):
        cases = [
            ("no_runs", []),
            ("passed", [run("success"), run("success")]),
            ("pending", [run("success"), run(status="queued")]),
            ("failed", [run(status="in_progress"), run("failure")]),
            ("failed", [run("timed_out")]),
            ("failed", [run("startup_failure")]),
            ("inconclusive", [run("success"), run("cancelled")]),
            ("inconclusive", [run("skipped")]),
            ("inconclusive", [run("success", status="future_status")]),
        ]
        for expected, runs in cases:
            with self.subTest(expected=expected, runs=runs):
                self.assertEqual(summarize_runs(runs), expected)

    def test_cli_prints_summary_and_keeps_run_details(self):
        report = {"repository": "example/project", "pull_request": 7,
                  "head_sha": "a" * 40, "workflow_runs": [run("failure")]}
        output = io.StringIO()
        with patch("sys.argv", ["project_controller", "example/project", "7"]), \
             patch("project_controller.__main__.pull_request_status",
                   return_value=dict(report)) as read_status, redirect_stdout(output):
            self.assertEqual(main(), 0)
        read_status.assert_called_once_with("example/project", 7)
        self.assertEqual(json.loads(output.getvalue()), {**report, "summary": "failed"})
