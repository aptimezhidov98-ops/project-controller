import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch
from urllib.error import HTTPError

from project_controller.__main__ import main
from project_controller.github import GitHubError
from project_controller.wait import wait_for_runs
from test_github import OTHER_HEAD, pull_request, workflow


class WaitTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.calls = 0

    def sleep(self, seconds):
        self.now += seconds

    def watch(self, pages, *, heads=None, timeout=300, max_requests=45):
        pages = iter(pages)
        heads = iter(heads) if heads else None

        def read(path, query=None, *, timeout):
            self.calls += 1
            if query is None:
                return (next(heads) if heads else pull_request()), False
            runs = next(pages)
            return {"total_count": len(runs), "workflow_runs": runs}, False

        return wait_for_runs("example/project", 7, timeout, read=read,
                             clock=lambda: self.now, sleep=self.sleep,
                             max_requests=max_requests)

    def test_delayed_start_and_confirmation(self):
        queued = workflow(status="queued", conclusion=None)
        active = workflow(status="in_progress", conclusion=None)
        report = self.watch([[], [queued], [active], [workflow()], [workflow()]])
        self.assertEqual(report["wait_reason"], "completed")
        self.assertEqual(self.calls, 15)

    def test_new_attempt_requires_fresh_confirmation(self):
        retry = dict(workflow(conclusion="failure"), run_attempt=2)
        report = self.watch([[workflow()], [retry], [retry]])
        self.assertEqual(report["workflow_runs"][0]["run_attempt"], 2)
        self.assertEqual(self.calls, 9)

    def test_failure_does_not_hide_running_job(self):
        failed = workflow(conclusion="failure")
        active = workflow(11, status="queued", conclusion=None)
        self.watch([[failed, active], [failed, workflow(11)], [failed, workflow(11)]])
        self.assertEqual(self.calls, 9)

    def test_timeout_and_request_limit_keep_last_snapshot(self):
        result = self.watch([[]], timeout=3)
        self.assertEqual((result["wait_reason"], self.now), ("timeout", 3))
        result = self.watch([[workflow()]], max_requests=4)
        self.assertEqual(result["wait_reason"], "request_limit")
        self.assertEqual(result["workflow_runs"][0]["id"], 10)

    def test_new_head_or_closed_pr_stops_wait(self):
        for changed in (pull_request(OTHER_HEAD), pull_request(state="closed")):
            with self.assertRaises(GitHubError):
                self.watch([[]], heads=[pull_request(), pull_request(), changed])

    def test_cli_prints_one_report(self):
        output = io.StringIO()
        with patch("sys.argv", ["pc", "example/project", "7", "--wait"]), \
             patch("project_controller.__main__.wait_for_runs",
                   return_value={"workflow_runs": [], "wait_reason": "timeout"}), \
             redirect_stdout(output):
            self.assertEqual(main(), 3)
        self.assertEqual(json.loads(output.getvalue())["summary"], "no_runs")

    def test_server_delay_cannot_exceed_budget(self):
        error = HTTPError("url", 429, "busy", {"Retry-After": "45"}, None)
        with patch("project_controller.github.urlopen", side_effect=error) as request:
            with self.assertRaisesRegex(GitHubError, "timeout"):
                wait_for_runs("example/project", 7, 30, clock=lambda: self.now,
                              sleep=self.sleep)
        self.assertEqual(self.now, 30)
        self.assertEqual(request.call_count, 1)
