"""Cross-process history acceptance checks with a real local filesystem."""

import hashlib
import io
import json
import multiprocessing
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlsplit

from test_branch import push
from test_github import HEAD, pull_request, workflow
from test_shared_rate_limit import REPO, WORKFLOWS, Response

from project_controller.__main__ import main
from project_controller.wait import wait_for_runs

TIMEOUT = 10


def cli(directory, attempt, *, sha=HEAD, target=7, run_id=10, gate=None, wait_mode=None):
    """Run public CLI with a single mocked GitHub transport; disk writes remain real."""
    is_branch = isinstance(target, str)
    if is_branch:
        flags = ["--branch", target, "--sha", sha]
        head_path = f"{REPO}/branches/{quote(target, safe='')}"
        head = {"name": target, "commit": {"sha": sha}}
        run = push(run_id, branch_name=target, sha=sha)
    else:
        flags = [str(target)]
        head_path = f"{REPO}/pulls/{target}"
        head = pull_request(sha)
        run = workflow(run_id, head=sha, number=target)
    run["run_attempt"] = attempt
    if wait_mode == "rate_limit":
        run["conclusion"] = "failure"
        flags += ["--diagnose"]
    elif wait_mode == "timeout":
        flags += ["--wait", "--timeout", "1"]
    calls = []
    clock = 0

    def sleep(seconds):
        nonlocal clock
        clock += seconds

    def urlopen(request, *, timeout):
        url = urlsplit(request.full_url)
        calls.append(url.path)
        if url.path == head_path:
            return Response(head)
        if url.path == WORKFLOWS:
            if gate is not None and gate[0] == "read":
                gate[1]((url.path, attempt))
            assert parse_qs(url.query)["head_sha"] == [sha]
            return Response({"total_count": 1, "workflow_runs": [run]})
        if wait_mode == "rate_limit" and url.path == f"{WORKFLOWS}/{run_id}/attempts/{attempt}/jobs":
            raise HTTPError(request.full_url, 429, "busy", {}, None)
        raise AssertionError(f"unexpected HTTP call: {url.path}")

    real_replace = Path.replace

    def replace(source, target):
        if gate is not None and gate[0] == "commit" and Path(target).suffix == ".json":
            staged = json.loads(source.read_text(encoding="utf-8"))
            gate[1]((str(target), staged["head_sha"]))
        return real_replace(source, target)

    argv = ["pc", "example/project", *flags, "--history", str(directory), "--next-action"]
    out, err = io.StringIO(), io.StringIO()
    with patch("sys.argv", argv), patch("project_controller.github.urlopen", urlopen), \
            patch("project_controller.__main__.wait_for_runs",
                  partial(wait_for_runs, clock=lambda: clock, sleep=sleep)), \
            patch.object(Path, "replace", new=replace), redirect_stdout(out), redirect_stderr(err):
        code = main()
    return code, json.loads(out.getvalue()), err.getvalue(), calls


def worker(directory, options, pause, release, pipe):
    def stop_here(evidence):
        pipe.send(("paused", evidence))
        if not release.wait(2 * TIMEOUT):
            raise TimeoutError("test gate did not open")
    try:
        pipe.send(("result", cli(directory, gate=(pause, stop_here) if pause else None, **options)))
    finally:
        pipe.close()


class ConcurrentHistoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name) / "history"
        self.context = multiprocessing.get_context("spawn")

    def start(self, attempt, *, pause=None, **options):
        release = self.context.Event()
        receiver, sender = self.context.Pipe(duplex=False)
        process = self.context.Process(target=worker, args=(
            self.directory, {"attempt": attempt, **options}, pause, release, sender,
        ))
        process.start()
        sender.close()
        self.addCleanup(receiver.close)

        def finish():
            if process.is_alive():
                release.set()
                process.join(TIMEOUT)
            if process.is_alive():
                process.kill()
                process.join(TIMEOUT)
            process.close()

        self.addCleanup(finish)
        return process, release, receiver

    def message(self, child, expected):
        process, _, receiver = child
        self.assertTrue(receiver.poll(TIMEOUT), f"child did not finish {expected}; exit {process.exitcode}")
        name, result = receiver.recv()
        self.assertEqual(name, expected)
        return result

    def completed(self, child, *, code=0):
        result = self.message(child, "result")
        child[0].join(TIMEOUT)
        self.assertEqual(child[0].exitcode, 0)
        return self.assert_report(result, code=code)

    def assert_report(self, result, *, code=0):
        status, report, err, calls = result
        self.assertEqual((status, err), (code, ""))
        self.assertEqual(len(calls), 3 + (1 if report.get("freshness", {}).get("status") == "unverified" else 0))
        return report

    def snapshots(self):
        return [json.loads(path.read_text(encoding="utf-8")) for path in self.directory.glob("*.json")]

    def snapshot(self):
        current, = self.snapshots()
        return current

    def attempt(self):
        return self.snapshot()["workflow_runs"][0]["run_attempt"]

    def seed(self):
        # Actual legacy v1 snapshot with no generation field. No race API is used.
        self.directory.mkdir()
        identity = ["example/project", "pull_request", 7]
        filename = hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest() + ".json"
        run = workflow(conclusion="success")
        legacy = {"version": 1, "identity": identity, "head_sha": HEAD, "summary": "passed",
                  "workflow_runs": [{**{k: run[k] for k in ("name", "status", "conclusion", "id",
                                                           "run_attempt")}, "url": run["html_url"]}]}
        (self.directory / filename).write_text(json.dumps(legacy), encoding="utf-8")

    def assert_not_reported_saved(self, report):
        self.assertNotIn(report["comparison"]["status"], {"first", "changed", "unchanged"})

    def test_later_finishing_older_attempt_cannot_replace_the_newer_attempt(self):
        self.seed()
        older = self.start(2, pause="read")
        self.message(older, "paused")

        # A GitHub read must not hold any lock needed by a same-target commit.
        newer = self.completed(self.start(3))
        self.assertEqual(newer["comparison"]["changed_runs"][0]["previous_attempt"], 1)
        self.assertEqual(self.attempt(), 3)

        older[1].set()
        report = self.completed(older, code=3)
        self.assertEqual(self.attempt(), 3)
        self.assertEqual((report["summary"], report["observed_summary"]), ("inconclusive", "passed"))
        self.assertEqual(report["workflow_runs"][0]["run_attempt"], 2)
        self.assert_not_reported_saved(report)

    def test_later_finishing_provably_newer_attempt_replaces_older_commit(self):
        self.seed()
        newer = self.start(3, pause="read")
        self.message(newer, "paused")

        earlier = self.completed(self.start(2))
        self.assertEqual(earlier["comparison"]["changed_runs"][0]["previous_attempt"], 1)
        self.assertEqual(self.attempt(), 2)

        newer[1].set()
        report = self.completed(newer)
        self.assertEqual(self.attempt(), 3)
        self.assertEqual(report["comparison"]["status"], "changed")
        self.assertEqual(report["comparison"]["changed_runs"][0]["previous_attempt"], 2)

    def test_incomparable_revision_or_run_cannot_be_promoted_by_a_larger_value(self):
        for label, earlier, later in (
            ("other SHA", {"sha": "f" * 40, "run_id": 999}, {"sha": "1" * 40}),
            ("other run on same SHA", {"run_id": 999}, {}),
        ):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp:
                # The read holds no lock; the other process must win its normal open transaction.
                self.directory = Path(temp) / "history"
                self.seed()
                stalled = self.start(99, pause="read", **earlier)
                self.message(stalled, "paused")
                winning_report = self.completed(self.start(2, **later))
                self.assertEqual(winning_report["comparison"]["status"], "changed")
                kept = self.snapshot()
                stalled[1].set()
                conflict = self.completed(stalled)
                self.assertEqual(self.snapshot(), kept)
                self.assert_not_reported_saved(conflict)

    def test_commit_isolation_and_hard_death_leave_a_readable_baseline(self):
        self.seed()
        older = self.start(2, pause="commit")
        self.message(older, "paused")
        self.assertEqual(self.attempt(), 1)
        blocked = self.completed(self.start(3), code=3)
        self.assertEqual(blocked["comparison"]["status"], "unavailable")
        self.assertEqual(self.attempt(), 1)
        # Both independent targets must complete even while PR 7's actual write is staged.
        self.completed(self.start(5, target=8))
        self.completed(self.start(6, target="7"))
        self.assertEqual({tuple(row["identity"]): row["workflow_runs"][0]["run_attempt"]
                          for row in self.snapshots()}, {
            ("example/project", "pull_request", 7): 1,
            ("example/project", "pull_request", 8): 5,
            ("example/project", "branch", "7"): 6,
        })

        older[0].kill()
        older[0].join(TIMEOUT)
        self.assertFalse(older[0].is_alive())
        self.assertNotEqual(older[0].exitcode, 0)
        self.assertEqual({tuple(row["identity"]): row["workflow_runs"][0]["run_attempt"]
                          for row in self.snapshots()}[("example/project", "pull_request", 7)], 1)
        report = self.completed(self.start(3))
        self.assertEqual(report["comparison"]["changed_runs"][0]["previous_attempt"], 1)
        self.assertEqual({tuple(row["identity"]): row["workflow_runs"][0]["run_attempt"]
                          for row in self.snapshots()}, {
            ("example/project", "pull_request", 7): 3,
            ("example/project", "pull_request", 8): 5,
            ("example/project", "branch", "7"): 6,
        })

    def test_incomplete_or_rate_limited_reports_do_not_open_history(self):
        for mode in ("timeout", "rate_limit"):
            with self.subTest(mode=mode):
                output = self.assert_report(cli(self.directory, 1, wait_mode=mode), code=3)
                self.assertIn(output["comparison"]["status"], {"unavailable", "not_saved"})
                self.assertFalse(self.directory.exists())
