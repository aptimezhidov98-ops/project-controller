"""CLI regressions for a socket timeout while verifying the final HEAD of a poll."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

from test_branch import branch, push, runs
from test_github import HEAD, pull_request, workflow
from test_shared_rate_limit import BRANCH, REPO, WORKFLOWS, Response

from project_controller.__main__ import main
from project_controller.wait import wait_for_branch, wait_for_runs

DEADLINE = 30
PULL = f"{REPO}/pulls/7"


class WaitTransportTests(unittest.TestCase):
    def invoke(self, target, *, previous, error, finishes):
        """Only fake urlopen and time; exercise argument parsing through to output and history."""
        if target == "branch":
            flags = ["--branch", "release/one", "--sha", HEAD]
            head_path, head, run = BRANCH, branch()[0], push
            wait_name, wait = "wait_for_branch", wait_for_branch
        else:
            flags = ["7"]
            head_path, head, run = PULL, pull_request(), workflow
            wait_name, wait = "wait_for_runs", wait_for_runs

        # The second poll sees a different run but cannot verify the closing HEAD.
        script = []
        if previous:
            script.extend([(head_path, head), (WORKFLOWS, runs(run(10))[0]), (head_path, head)])
        script += [(head_path, head), (WORKFLOWS, runs(run(99))[0]), (head_path, error)]
        calls = []
        now = 0

        def sleep(seconds):
            nonlocal now
            now += seconds

        def urlopen(request, *, timeout):
            nonlocal now
            path = urlsplit(request.full_url).path
            index = len(calls)
            calls.append(path)
            self.assertLess(index, len(script), f"unexpected extra HTTP call: {path}")
            expected_path, value = script[index]
            self.assertEqual(path, expected_path)
            if not previous and index == 0:
                now = 14  # keep successful simulated reads within the 15-second request cap
            if index == len(script) - 2:
                now = DEADLINE - 1
            if index == len(script) - 1:
                self.assertEqual(timeout, 1)  # remaining wait budget, not the normal HTTP timeout
                now = finishes
                raise value
            return Response(value)

        with tempfile.TemporaryDirectory() as history:
            argv = ["pc", "example/project", *flags, "--wait", "--timeout", str(DEADLINE),
                    "--diagnose", "--history", history, "--next-action"]
            out, err = io.StringIO(), io.StringIO()
            with patch("sys.argv", argv), patch("project_controller.github.urlopen", urlopen), \
                    patch(f"project_controller.__main__.{wait_name}",
                          partial(wait, clock=lambda: now, sleep=sleep)), \
                    redirect_stdout(out), redirect_stderr(err):
                code = main()
            self.assertEqual(list(Path(history).iterdir()), [], "incomplete poll wrote history")
        self.assertEqual(calls, [path for path, _ in script])
        return code, out.getvalue(), err.getvalue()

    def test_deadline_socket_timeout_keeps_only_last_verified_snapshot(self):
        for target in ("pr", "branch"):
            for wrapped in (False, True):
                for finish in (DEADLINE, DEADLINE + .001):
                    with self.subTest(target=target, wrapped=wrapped, finish=finish):
                        error = URLError(TimeoutError()) if wrapped else TimeoutError()
                        code, out, err = self.invoke(target, previous=True, error=error, finishes=finish)
                        self.assertEqual((code, err), (3, ""))
                        report = json.loads(out)
                        self.assertEqual((report["head_sha"], report["wait_reason"]), (HEAD, "timeout"))
                        self.assertEqual([r["id"] for r in report["workflow_runs"]], [10])
                        self.assertEqual(report["next_action"]["kind"], "recheck")
                        self.assertNotIn("rate limit", report["next_action"]["message"].lower())
                        self.assertNotIn("diagnostics", report)

    def test_deadline_without_first_snapshot_explains_wait_timeout(self):
        for target in ("pr", "branch"):
            for wrapped in (False, True):
                with self.subTest(target=target, wrapped=wrapped):
                    error = URLError(TimeoutError()) if wrapped else TimeoutError()
                    code, out, err = self.invoke(target, previous=False, error=error, finishes=DEADLINE)
                    self.assertEqual((code, out), (1, ""))
                    self.assertIn("before first report (timeout)", err)

    def test_timeout_before_deadline_is_not_an_exhausted_wait(self):
        for target in ("pr", "branch"):
            for wrapped in (False, True):
                with self.subTest(target=target, wrapped=wrapped):
                    error = URLError(TimeoutError()) if wrapped else TimeoutError()
                    code, out, err = self.invoke(target, previous=True, error=error,
                                                 finishes=DEADLINE - .001)
                    self.assertEqual((code, out), (1, ""))
                    self.assertTrue(err.strip())
                    self.assertNotIn("before first report", err)

    def test_other_network_and_http_failures_at_deadline_are_not_socket_timeouts(self):
        for error in (URLError("timed out"), HTTPError("url", 404, "not found", {}, None)):
            with self.subTest(error=error):
                code, out, err = self.invoke("pr", previous=True, error=error, finishes=DEADLINE)
                self.assertEqual((code, out), (1, ""))
                self.assertIn("HTTP 404" if isinstance(error, HTTPError) else "network", err)

    def test_http_429_at_deadline_is_still_rate_limited(self):
        error = HTTPError("url", 429, "rate limited", {}, None)
        code, out, err = self.invoke("branch", previous=True, error=error, finishes=DEADLINE)
        self.assertEqual((code, err), (3, ""))
        report = json.loads(out)
        self.assertEqual(report["wait_reason"], "rate_limited")
        self.assertEqual([r["id"] for r in report["workflow_runs"]], [10])
        self.assertEqual(report["next_action"]["kind"], "recheck")


    def test_completed_transport_response_at_deadline_cannot_use_last_request(self):
        now = 0
        calls = 0

        def sleep(seconds):
            nonlocal now
            now += seconds

        def read(path, query=None, *, timeout):
            nonlocal now, calls
            calls += 1
            if calls == 6:
                self.assertEqual(timeout, 5)
                now += timeout  # The response arrived at the exact wait deadline.
            if query is None:
                return pull_request(), False
            run_id = 10 if calls < 4 else 99
            return {"total_count": 1, "workflow_runs": [workflow(run_id)]}, False

        report = wait_for_runs("example/project", 7, 25, read=read,
                               clock=lambda: now, sleep=sleep, max_requests=6)
        self.assertEqual((now, calls, report["wait_reason"]), (25, 6, "timeout"))
        self.assertEqual([run["id"] for run in report["workflow_runs"]], [10])
