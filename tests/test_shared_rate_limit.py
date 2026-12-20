"""Network-boundary tests for limits shared across CLI report sections."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit

from test_branch import branch, push, runs
from test_github import HEAD

from project_controller.__main__ import main

REPO = "/repos/example/project"
BRANCH = f"{REPO}/branches/release%2Fone"
WORKFLOWS = f"{REPO}/actions/runs"
JOBS = f"{WORKFLOWS}/10/attempts/2/jobs"
RULES = f"{REPO}/rules/branches/release%2Fone"
CHECKS = f"{REPO}/commits/{HEAD}/check-runs"
STATUS = f"{REPO}/commits/{HEAD}/statuses"
PROTECTION = f"{BRANCH}/protection/required_status_checks"


class Response(io.BytesIO):
    def __init__(self, value):
        super().__init__(json.dumps(value).encode())
        self.headers = {}


class SharedRateLimitTests(unittest.TestCase):
    def invoke(self, route, *flags, conclusion="failure", limit_branch_recheck=False):
        paths = []

        def urlopen(request, *, timeout):
            path = urlsplit(request.full_url).path
            paths.append(path)
            if path == BRANCH and limit_branch_recheck and paths.count(BRANCH) > 2:
                raise HTTPError(request.full_url, 429, "Too Many Requests", {}, None)
            if path in route:
                value = route[path]
                if value is None:
                    raise HTTPError(request.full_url, 429, "Too Many Requests", {}, None)
            elif path == BRANCH:
                value = branch()[0]
            elif path == WORKFLOWS:
                value = runs(dict(push(), conclusion=conclusion, run_attempt=2))[0]
            else:
                raise AssertionError(f"Unexpected request: {path}")
            if value == 404:
                raise HTTPError(request.full_url, 404, "Not Found", {}, None)
            return Response(value)

        argv = ["pc", "example/project", "--branch", "release/one", "--sha", HEAD, *flags]
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.argv", argv), patch("project_controller.github.urlopen", urlopen), \
                redirect_stdout(out), redirect_stderr(err):
            code = main()
        return code, out.getvalue(), err.getvalue(), paths

    def test_diagnose_rate_limit_stops_coverage_and_preserves_report(self):
        # Simulate persistent 429 after the three successful snapshot reads.
        code, out, err, paths = self.invoke(
            {JOBS: None, RULES: None, PROTECTION: None, CHECKS: None, STATUS: None},
            "--diagnose", "--coverage", limit_branch_recheck=True)
        self.assertEqual(paths, [BRANCH, WORKFLOWS, BRANCH, JOBS])
        self.assertEqual((code, err), (3, ""))
        result = json.loads(out)
        self.assertEqual(result["head_sha"], HEAD)
        self.assertEqual(result["summary"], "failed")
        self.assertEqual(result["workflow_runs"][0]["id"], 10)
        self.assertEqual(result["diagnostics"][0]["status"], "unavailable")
        self.assertEqual(result["coverage"]["status"], "unknown")
        self.assertEqual(result["freshness"]["status"], "unverified")

    def test_coverage_rate_limit_keeps_known_checks_and_does_not_save_history(self):
        rule = {"type": "required_status_checks", "parameters": {
            "required_status_checks": [{"context": "Tests"}, {"context": "Lint"}]}}
        observed = {"total_count": 1, "check_runs": [
            {"id": 13, "name": "Tests", "head_sha": HEAD, "app": {"id": 23}}]}
        with tempfile.TemporaryDirectory() as history:
            marker = Path(history, "unchanged")
            marker.write_bytes(b"untouched")
            code, out, err, paths = self.invoke(
                {RULES: [rule], PROTECTION: {"checks": []}, CHECKS: observed, STATUS: None},
                "--coverage", "--history", history, conclusion="success")
            self.assertEqual(list(Path(history).iterdir()), [marker])
            self.assertEqual(marker.read_bytes(), b"untouched")
        self.assertEqual(paths, [BRANCH, WORKFLOWS, BRANCH, RULES, PROTECTION, CHECKS, STATUS])
        self.assertEqual((code, err), (3, ""))
        result = json.loads(out)
        self.assertEqual(result["summary"], "inconclusive")
        self.assertEqual(result["workflow_runs"][0]["conclusion"], "success")
        self.assertEqual(result["coverage"]["status"], "unknown")
        self.assertEqual({row["context"]: row["status"] for row in result["coverage"]["requirements"]},
                         {"Tests": "observed", "Lint": "unknown"})
        self.assertEqual(result["comparison"]["status"], "unavailable")

    def test_final_head_rate_limit_marks_text_and_preserves_run(self):
        code, out, err, paths = self.invoke(
            {RULES: [], PROTECTION: {"checks": []}, CHECKS: {"total_count": 0, "check_runs": []},
             STATUS: []}, "--coverage", "--format", "text", conclusion="success",
            limit_branch_recheck=True)
        self.assertEqual(paths, [BRANCH, WORKFLOWS, BRANCH, RULES, PROTECTION, CHECKS, STATUS, BRANCH])
        self.assertEqual((code, err), (3, ""))
        self.assertIn("Freshness: unverified", out)
        self.assertIn("Required check coverage: unknown", out)
        self.assertIn("Tests | success", out)  # A run observation, not an overall green report.

    def test_ordinary_diagnostic_error_does_not_stop_coverage(self):
        code, out, err, paths = self.invoke(
            {JOBS: 404, RULES: [], PROTECTION: {"checks": []},
             CHECKS: {"total_count": 0, "check_runs": []}, STATUS: []},
            "--diagnose", "--coverage")
        self.assertEqual(paths, [BRANCH, WORKFLOWS, BRANCH, JOBS, RULES, PROTECTION, CHECKS, STATUS,
                                 BRANCH])
        self.assertEqual((code, err), (0, ""))
        result = json.loads(out)
        self.assertEqual(result["coverage"]["status"], "complete")
        self.assertNotIn("freshness", result)

    def test_initial_rate_limit_without_snapshot_cannot_produce_report(self):
        code, out, err, paths = self.invoke({BRANCH: None}, "--diagnose", "--coverage")
        self.assertEqual((code, out, paths), (1, "", [BRANCH]))
        self.assertIn("GitHub rate limit reached", err)

    def test_direct_coverage_shares_limit_across_sources(self):
        from unittest.mock import Mock

        from project_controller.coverage import branch_coverage
        from project_controller.github import RateLimited

        read = Mock(side_effect=RateLimited({}))
        result = branch_coverage("example/project", "release/one", HEAD, read)
        self.assertEqual(read.call_count, 1)
        self.assertEqual(result["status"], "unknown")
        self.assertIn("branch_head", result["issues"])

    def test_check_suite_rate_limit_never_turns_unseen_requirement_into_missing(self):
        suite_path = f"{REPO}/commits/{HEAD}/check-suites"
        rule = {"type": "required_status_checks", "parameters": {
            "required_status_checks": [{"context": "Lint"}]}}
        code, out, err, paths = self.invoke(
            {RULES: [rule], PROTECTION: {"checks": []},
             CHECKS: {"total_count": 0, "check_runs": []}, STATUS: [], suite_path: None},
            "--coverage", conclusion="success")
        self.assertEqual(paths[-1], suite_path)  # Final HEAD request was not sent.
        self.assertEqual((code, err), (3, ""))
        result = json.loads(out)
        self.assertEqual(result["coverage"]["status"], "unknown")
        self.assertEqual(result["coverage"]["requirements"][0]["status"], "unknown")
        self.assertEqual(result["summary"], "inconclusive")

    def test_confirmed_wait_followed_by_diagnostic_limit_does_not_save_history(self):
        from project_controller.wait import wait_for_branch

        now = 0

        def sleep(seconds):
            nonlocal now
            now += seconds

        def wait(repository, branch_name, sha, timeout):
            return wait_for_branch(repository, branch_name, sha, timeout,
                                   clock=lambda: now, sleep=sleep)

        with tempfile.TemporaryDirectory() as history, patch(
            "project_controller.__main__.wait_for_branch", wait,
        ):
            code, out, err, paths = self.invoke({JOBS: None}, "--wait", "--diagnose",
                                                "--history", history)
            self.assertEqual(list(Path(history).iterdir()), [])
        self.assertEqual(paths, [BRANCH, WORKFLOWS, BRANCH] * 2 + [JOBS])
        self.assertEqual((code, err), (3, ""))
        result = json.loads(out)
        self.assertEqual(result["wait_reason"], "completed")
        self.assertEqual(result["freshness"]["status"], "unverified")
        self.assertEqual(result["diagnostics"][0]["status"], "unavailable")
