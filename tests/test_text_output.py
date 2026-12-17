import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from project_controller.__main__ import main


class TextOutputTests(unittest.TestCase):
    def test_cli_shows_failure_and_job_step(self):
        run_url = "https://github.com/example/project/actions/runs/10"
        job_url = f"{run_url}/job/20"
        report = {"repository": "example/project", "pull_request": 7, "head_sha": "a" * 40,
                  "workflow_runs": [{"name": "Tests\nExtra", "id": 10, "run_attempt": 2,
                                     "status": "completed", "conclusion": "failure", "url": run_url}]}
        diagnostics = [{"run_id": 10, "run_attempt": 2, "status": "available", "jobs": [
            {"name": "unit", "url": job_url, "conclusion": "failure", "step_status": "found",
             "step": {"number": 3, "name": "Run tests", "conclusion": "failure"}},
        ]}]
        output = io.StringIO()
        with patch("sys.argv", ["pc", "example/project", "7", "--diagnose", "--format", "text"]), \
             patch("project_controller.__main__.pull_request_status", return_value=report), \
             patch("project_controller.__main__.diagnose_failures", return_value=diagnostics), \
             redirect_stdout(output):
            self.assertEqual(main(), 0)
        lines = output.getvalue().splitlines()
        self.assertIn("example/project PR #7", lines[0])
        self.assertIn("failed", lines[0])
        self.assertIn("Tests Extra", output.getvalue())
        self.assertIn(job_url, output.getvalue())
        self.assertIn("Step 3 Run tests", output.getvalue())

    def test_cli_shows_timeout_on_branch(self):
        report = {"repository": "example/project", "branch": "main", "head_sha": "a" * 40,
                  "workflow_runs": [], "wait_reason": "timeout"}
        args = ["pc", "example/project", "--branch", "main", "--sha", "a" * 40,
                "--wait", "--format", "text"]
        output = io.StringIO()
        with patch("sys.argv", args), \
             patch("project_controller.__main__.wait_for_branch", return_value=report), \
             redirect_stdout(output):
            self.assertEqual(main(), 3)
        self.assertIn("example/project branch main", output.getvalue())
        self.assertIn("timeout", output.getvalue())
        self.assertIn("no_runs", output.getvalue())
