"""Exercise opt-in next actions at the CLI's HTTP boundary."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from test_branch import branch, push, runs
from test_diagnostics import job, step
from test_github import HEAD, pull_request, workflow
from test_shared_rate_limit import (
    BRANCH,
    CHECKS,
    JOBS,
    PROTECTION,
    REPO,
    RULES,
    STATUS,
    WORKFLOWS,
    Response,
)

from project_controller.__main__ import main
from project_controller.wait import wait_for_runs

PR = f"{REPO}/pulls/7"
BRANCH_FLAGS = ["--branch", "release/one", "--sha", HEAD]


def pr_reads(*items):
    return [(PR, pull_request()), (WORKFLOWS, runs(*items)[0]), (PR, pull_request())]


def branch_reads(*items):
    head = (BRANCH, branch()[0])
    return [head, (WORKFLOWS, runs(*items)[0]), head]


class NextActionTests(unittest.TestCase):
    def cli(self, flags, reads, *, code=0):
        seen = []

        def urlopen(request, *, timeout):
            url = urlsplit(request.full_url)
            path = url.path
            seen.append(path)
            self.assertLessEqual(len(seen), len(reads), f"Unexpected request: {path}")
            expected, value = reads[len(seen) - 1]
            self.assertEqual(path, expected)
            if path == WORKFLOWS:
                query = parse_qs(url.query)
                self.assertEqual(query["head_sha"], [HEAD])
                self.assertEqual(query["event"], ["push" if "--branch" in flags else "pull_request"])
            elif path.endswith("/jobs"):
                self.assertEqual(parse_qs(url.query)["page"], [str(seen.count(path))])
            if isinstance(value, HTTPError):
                raise value
            value, headers = value if isinstance(value, tuple) else (value, {})
            response = Response(value)
            response.headers = headers
            return response

        out, err = io.StringIO(), io.StringIO()
        with patch("sys.argv", ["pc", "example/project", *flags]), \
                patch("project_controller.github.urlopen", urlopen), \
                redirect_stdout(out), redirect_stderr(err):
            try:
                status = main()
            except SystemExit as error:  # argparse, including an unrecognised flag
                status = error.code
        self.assertEqual(status, code, err.getvalue())
        self.assertEqual(seen, [path for path, _ in reads])
        if code in (0, 3):
            self.assertEqual(err.getvalue(), "")
        return out.getvalue(), err.getvalue()

    def test_action_adds_only_the_evidenced_step_of_the_reported_attempt(self):
        # A higher-numbered failed run has no jobs. The most useful evidence
        # is on run 10, attempt 2. Prefer a reported step, then a stable job ID.
        failed = dict(workflow(conclusion="failure"), run_attempt=2)
        older_job = job(41, "Linux", steps=[step(8, "failure"), step(3, "failure")])
        jobs = [job(40, "no steps"), job(43, "Windows", steps=[step(1, "failure")]), older_job]
        reads = pr_reads(failed, workflow(23, conclusion="startup_failure")) + [
            (f"{WORKFLOWS}/23/attempts/1/jobs", {"total_count": 0, "jobs": []}),
            (JOBS, {"total_count": 3, "jobs": jobs}),
        ]
        flags = ["7", "--diagnose"]
        plain, _ = self.cli(flags, reads)
        opted, _ = self.cli([*flags, "--next-action"], reads)
        report = json.loads(opted)
        action = report.pop("next_action")
        self.assertEqual(report, json.loads(plain))
        self.assertEqual(report["summary"], "failed")
        self.assertEqual(action["kind"], "inspect_step")
        self.assertEqual((action["head_sha"], action["run_id"], action["run_attempt"]),
                         (HEAD, 10, 2))
        self.assertEqual((action["job_id"], action["url"]), (41, older_job["html_url"]))
        self.assertEqual(action["step"], {"number": 3, "name": "Step 3"})
        reordered = [*reads[:-1], (JOBS, {"total_count": 3, "jobs": jobs[::-1]})]
        out, _ = self.cli([*flags, "--next-action"], reordered)
        self.assertEqual(json.loads(out)["next_action"], action)

    def test_failed_job_and_run_fallbacks_never_invent_step_or_attempt(self):
        failed = dict(workflow(conclusion="timed_out"), run_attempt=2)
        place = job(41, "Linux")
        for flags, run, extra, kind, url in [
            (["--diagnose"], failed, [(JOBS, {"total_count": 1, "jobs": [place]})],
             "inspect_job", place["html_url"]),
            # A job from a different attempt is not evidence, even if it has a link.
            (["--diagnose"], failed, [(JOBS, {"total_count": 1, "jobs": [dict(place, run_attempt=3)]})],
             "inspect_run", failed["html_url"]),
            (["--diagnose"], dict(failed, run_attempt=None), [], "inspect_run", failed["html_url"]),
            ([], failed, [], "inspect_run", failed["html_url"]),
        ]:
            with self.subTest(kind=kind, flags=flags, attempt=run["run_attempt"]):
                out, _ = self.cli(["7", *flags, "--next-action"], pr_reads(run) + extra)
                action = json.loads(out)["next_action"]
                self.assertEqual((action["kind"], action["url"], action["run_attempt"]),
                                 (kind, url, run["run_attempt"]))
                self.assertNotIn("step", action)
                if run["run_attempt"] is None:
                    self.assertNotIn("on the reported attempt", action["message"])

    def test_incomplete_or_conflicting_steps_do_not_turn_into_claims(self):
        failed = dict(workflow(conclusion="failure"), run_attempt=2)
        reported = step(3, "failure")
        for label, steps in [
            ("empty name", [dict(reported, name="")]),
            ("blank name", [dict(reported, name=" \t\r\n")]),
            ("nonprinting name", [dict(reported, name="\x1b")]),
            ("different name", [reported, dict(reported, name="Other step")]),
            ("different outcome", [dict(reported, conclusion="success"), reported]),
            ("different status", [reported, dict(reported, status="in_progress")]),
        ]:
            with self.subTest(evidence=label):
                place = job(41, "Linux", steps=steps)
                reads = pr_reads(failed) + [(JOBS, {"total_count": 1, "jobs": [place]})]
                plain, _ = self.cli(["7", "--diagnose"], reads)
                ordinary = json.loads(plain)
                self.assertEqual(ordinary["diagnostics"][0]["jobs"][0]["step_status"], "unavailable")
                out, _ = self.cli(["7", "--diagnose", "--next-action"], reads)
                report = json.loads(out)
                self.assertEqual(report["diagnostics"], ordinary["diagnostics"])
                action = report["next_action"]
                self.assertEqual((action["kind"], action["job_id"], action["url"]),
                                 ("inspect_job", 41, place["html_url"]))
                self.assertNotIn("step", action)
                diagnosed = report["diagnostics"][0]["jobs"][0]
                self.assertEqual(diagnosed["step_status"], "unavailable")
                self.assertNotIn("step", diagnosed)

    def test_duplicate_rows_with_the_same_step_evidence_still_allow_a_step_action(self):
        failed = dict(workflow(conclusion="failure"), run_attempt=2)
        reported = step(3, "failure")
        place = job(41, "Linux", steps=[reported, dict(reported, completed_at="2026-01-01T10:00:00Z")])
        reads = pr_reads(failed) + [(JOBS, {"total_count": 1, "jobs": [place]})]
        out, _ = self.cli(["7", "--diagnose", "--next-action"], reads)
        action = json.loads(out)["next_action"]
        self.assertEqual((action["kind"], action["step"]),
                         ("inspect_step", {"number": 3, "name": "Step 3"}))

    def test_conflicting_job_link_loses_to_a_confirmed_destination(self):
        failed = dict(workflow(conclusion="failure"), run_attempt=2)
        wrong = job(41, "Wrong run link", steps=[step(2, "failure")])
        wrong["html_url"] = "https://github.com/example/project/actions/runs/99/job/41"
        for route in ("actions/runs/10/job/43", "runs/10/jobs/43"):
            with self.subTest(route=route):
                match = job(43, "Linux", steps=[step(3, "failure")])
                match["html_url"] = f"https://GitHub.com/Example/Project/{route}"
                reads = pr_reads(failed) + [(JOBS, {"total_count": 2, "jobs": [wrong, match]})]
                out, _ = self.cli(["7", "--diagnose", "--next-action"], reads)
                action = json.loads(out)["next_action"]
                self.assertEqual((action["kind"], action["job_id"], action["url"]),
                                 ("inspect_step", 43, match["html_url"]))

    def test_unsafe_or_mismatched_job_links_fall_back_to_the_reported_run(self):
        failed = dict(workflow(conclusion="failure"), run_attempt=2)
        for link in [
            "https://github.com/example/project/actions/runs/99/job/43",
            "https://github.com/example/project/actions/runs/10/job/42",
            "https://github.com/example/other/actions/runs/10/job/43",
            "http://github.com/example/project/actions/runs/10/job/43",
            "https://github.com@example.invalid/example/project/actions/runs/10/job/43",
            "https://github.com.example.invalid/example/project/actions/runs/10/job/43",
            "https://github.com/example/project/actions/runs/10/job/43#step:9:1",
            "https://github.com/example/project/actions/runs/10/job/43?query=other",
            "https://github.com/example/project/actions/runs/10/job/43\r\n",
        ]:
            with self.subTest(url=link):
                place = job(43, "Linux", steps=[step(3, "failure")])
                place["html_url"] = link
                reads = pr_reads(failed) + [(JOBS, {"total_count": 1, "jobs": [place]})]
                flags = ["7", "--diagnose"]
                plain, _ = self.cli(flags, reads)
                self.assertEqual(json.loads(plain)["diagnostics"][0]["jobs"][0]["url"], link)
                out, _ = self.cli([*flags, "--next-action"], reads)
                action = json.loads(out)["next_action"]
                self.assertEqual((action["kind"], action["url"]), ("inspect_run", failed["html_url"]))
                self.assertNotIn("step", action)

    def test_invalid_run_link_is_omitted_in_both_formats_without_inventing_a_replacement(self):
        link = "https://github.com/example/project/actions/runs/99"
        failed = dict(workflow(conclusion="failure"), html_url=link)
        reads = pr_reads(failed)
        out, _ = self.cli(["7", "--next-action"], reads)
        action = json.loads(out)["next_action"]
        self.assertEqual((action["kind"], action["run_id"], action["run_attempt"]),
                         ("inspect_run", 10, 1))
        self.assertNotIn("url", action)
        rendered, _ = self.cli(["7", "--next-action", "--format", "text"], reads)
        line, = [line for line in rendered.splitlines() if line.startswith("Next action:")]
        self.assertIn("run 10", line)
        self.assertNotIn("://", line)

    def test_another_observed_run_with_a_valid_destination_is_preferred(self):
        failed = workflow(conclusion="failure")
        unsafe = dict(workflow(23, conclusion="failure"), html_url="javascript:void(0)")
        out, _ = self.cli(["7", "--next-action"], pr_reads(failed, unsafe))
        action = json.loads(out)["next_action"]
        self.assertEqual((action["kind"], action["run_id"], action["url"]),
                         ("inspect_run", 10, failed["html_url"]))

    def test_invalid_typed_job_metadata_does_not_confirm_the_attempt(self):
        failed = workflow(conclusion="failure")  # attempt 1, which compares equal to True and 1.0
        jobs_path = f"{WORKFLOWS}/10/attempts/1/jobs"
        for fields, ordinary_status in [
            ({"run_attempt": True}, "unavailable"),
            ({"run_attempt": 1.0}, "unavailable"),
            ({"run_attempt": -1}, "unavailable"),
            ({"run_id": 10.0, "run_attempt": 1}, "unavailable"),
        ]:
            with self.subTest(fields=fields):
                place = dict(job(43, "Linux", steps=[step(3, "failure")]), **fields)
                reads = pr_reads(failed) + [(jobs_path, {"total_count": 1, "jobs": [place]})]
                plain, _ = self.cli(["7", "--diagnose"], reads)
                self.assertEqual(json.loads(plain)["diagnostics"][0]["status"], ordinary_status)
                out, _ = self.cli(["7", "--diagnose", "--next-action"], reads)
                observed = json.loads(out)
                self.assertEqual(observed["diagnostics"], json.loads(plain)["diagnostics"])
                action = observed["next_action"]
                self.assertEqual((action["kind"], action["url"]), ("inspect_run", failed["html_url"]))
                self.assertNotIn("job_id", action)

    def test_missing_job_attempt_field_uses_the_attempt_scoped_listing(self):
        failed = dict(workflow(conclusion="failure"), run_attempt=2)
        place = job(43, "Linux", steps=[step(3, "failure")])
        del place["run_attempt"]  # GitHub's job response can omit it.
        reads = pr_reads(failed) + [(JOBS, {"total_count": 1, "jobs": [place]})]
        out, _ = self.cli(["7", "--diagnose", "--next-action"], reads)
        plain, _ = self.cli(["7", "--diagnose"], reads)
        self.assertEqual(json.loads(plain)["diagnostics"], json.loads(out)["diagnostics"])
        action = json.loads(out)["next_action"]
        self.assertEqual((action["kind"], action["run_attempt"], action["url"]),
                         ("inspect_step", 2, place["html_url"]))

    def test_conflicting_typed_duplicate_never_certifies_an_attempt_across_job_pages(self):
        failed = workflow(conclusion="failure")
        known = dict(job(43, "Linux", steps=[step(3, "failure")]), run_attempt=1)
        other = dict(job(44, "Windows"), run_attempt=1)
        next_page = {"Link": '<https://api.github.com/example?page=2>; rel="next"'}
        jobs_path = f"{WORKFLOWS}/10/attempts/1/jobs"
        reads = pr_reads(failed) + [
            (jobs_path, ({"total_count": 2, "jobs": [known]}, next_page)),
            (jobs_path, {"total_count": 2, "jobs": [dict(known, run_attempt=True), other]}),
        ]
        plain, _ = self.cli(["7", "--diagnose"], reads)
        self.assertEqual(json.loads(plain)["diagnostics"][0]["status"], "unavailable")
        out, _ = self.cli(["7", "--diagnose", "--next-action"], reads)
        report = json.loads(out)
        self.assertEqual(report["diagnostics"][0]["status"], "unavailable")
        self.assertEqual(report["next_action"]["kind"], "inspect_run")

    def test_invalid_workflow_attempts_still_fail_without_a_report(self):
        for attempt in (True, 1.0, -1):
            with self.subTest(attempt=attempt):
                failed = dict(workflow(conclusion="failure"), run_attempt=attempt)
                reads = pr_reads(failed)[:2]
                before = self.cli(["7", "--diagnose"], reads, code=1)
                after = self.cli(["7", "--diagnose", "--next-action"], reads, code=1)
                self.assertEqual(after, before)
                self.assertEqual(after[0], "")

    def test_json_has_no_competing_advice_when_history_is_unavailable(self):
        failed = dict(workflow(conclusion="failure"), run_attempt=2)
        place = job(41, "Linux", steps=[step(3, "failure")])
        reads = pr_reads(failed) + [(JOBS, {"total_count": 1, "jobs": [place]})]
        with tempfile.TemporaryDirectory() as directory:
            not_a_directory = Path(directory, "history")
            not_a_directory.write_bytes(b"untouched")
            flags = ["7", "--diagnose", "--history", str(not_a_directory)]
            plain, _ = self.cli(flags, reads, code=3)
            opted, _ = self.cli([*flags, "--next-action"], reads, code=3)
            self.assertEqual(not_a_directory.read_bytes(), b"untouched")
        self.assertEqual(json.loads(plain)["comparison"], {
            "status": "unavailable", "reason": "attempt_evidence_unavailable", "next_step": "Check access to the history directory.",
        })
        report = json.loads(opted)
        self.assertEqual(report["comparison"], {"status": "unavailable", "reason": "attempt_evidence_unavailable"})
        self.assertEqual(report["summary"], "failed")
        self.assertEqual(report["diagnostics"][0]["jobs"][0]["step"]["number"], 3)
        self.assertEqual(report["next_action"]["kind"], "recheck")

    def test_json_keeps_history_comparison_facts_and_snapshot_without_its_old_advice(self):
        failed = dict(workflow(conclusion="failure"), run_attempt=2)
        with tempfile.TemporaryDirectory() as old, tempfile.TemporaryDirectory() as new:
            self.cli(["7", "--history", old], pr_reads(workflow()))
            self.cli(["7", "--history", new], pr_reads(workflow()))
            reads = pr_reads(failed)
            plain, _ = self.cli(["7", "--history", old], reads)
            opted, _ = self.cli(["7", "--history", new, "--next-action"], reads)
            snapshot, = Path(old).glob("*.json")
            self.assertEqual(snapshot.read_bytes(), (Path(new) / snapshot.name).read_bytes())
        before, after = json.loads(plain), json.loads(opted)
        self.assertEqual(before["comparison"]["status"], "changed")
        self.assertEqual(before["comparison"]["previous_summary"], "passed")
        self.assertEqual(before["comparison"]["changed_runs"][0]["previous_attempt"], 1)
        self.assertEqual(before["comparison"].pop("next_step"), "Inspect the failed run or request --diagnose.")
        self.assertEqual(after.pop("next_action")["kind"], "inspect_run")
        self.assertEqual(after, before)

    def test_text_shows_one_action_and_does_not_change_the_saved_history(self):
        failed = dict(workflow(conclusion="failure"), run_attempt=2)
        place = job(41, "Linux", steps=[dict(step(3, "failure"), name="Run\nTests")])
        reads = pr_reads(failed) + [(JOBS, {"total_count": 1, "jobs": [place]})]
        flags = ["7", "--diagnose", "--format", "text", "--history"]
        with tempfile.TemporaryDirectory() as old, tempfile.TemporaryDirectory() as new:
            before, _ = self.cli([*flags, old], reads)
            after, _ = self.cli([*flags, new, "--next-action"], reads)
            snapshot, = Path(old).glob("*.json")
            self.assertEqual(snapshot.read_bytes(), (Path(new) / snapshot.name).read_bytes())
        self.assertIn("Next: Inspect the failed run or request --diagnose.", before)
        self.assertNotIn("Next action:", before)
        self.assertNotIn("\nNext:", after)
        self.assertIn("History: first", after)
        action, = [line for line in after.splitlines() if line.startswith("Next action:")]
        for fact in ("step 3", "Run Tests", "Linux", "attempt 2", place["html_url"]):
            self.assertIn(fact, action)

    def test_limit_with_diagnosis_coverage_and_history_overrides_a_known_failed_step(self):
        failures = [dict(push(n), conclusion="failure", run_attempt=2) for n in (10, 21)]
        place = job(55, "unit", run_id=21, html_url="https://github.com/example/project/actions/runs/21/job/55",
                    steps=[step(2, "failure")])
        reads = branch_reads(*failures) + [
            (f"{WORKFLOWS}/21/attempts/2/jobs", {"total_count": 1, "jobs": [place]}),
            (JOBS, HTTPError("url", 429, "busy", {"Retry-After": "60"}, None)),
        ]
        with tempfile.TemporaryDirectory() as history:
            marker = Path(history, "prior")
            marker.write_bytes(b"untouched")
            flags = [*BRANCH_FLAGS, "--diagnose", "--coverage", "--history", history]
            old, _ = self.cli(flags, reads, code=3)
            out, _ = self.cli([*flags, "--next-action"], reads, code=3)
            self.assertEqual(list(Path(history).iterdir()), [marker])
            self.assertEqual(marker.read_bytes(), b"untouched")
        report = json.loads(out)
        action = report.pop("next_action")
        before = json.loads(old)
        self.assertIn("rate limit", before["comparison"].pop("next_step"))
        self.assertEqual(report, before)
        self.assertEqual(report["diagnostics"][0]["jobs"][0]["step"]["number"], 2)
        self.assertEqual(report["coverage"]["status"], "unknown")
        self.assertEqual(report["freshness"]["status"], "unverified")
        self.assertEqual((action["kind"], action["head_sha"]), ("recheck", HEAD))
        self.assertIn("after", action["message"])
        self.assertIn("rate limit", action["message"])
        self.assertNotIn("url", action)

    def test_timeout_and_request_budget_override_a_passing_observation(self):
        for reason, max_requests in (("timeout", 45), ("request_limit", 3)):
            with self.subTest(reason=reason):
                self.assert_unconfirmed_wait(reason, max_requests)

    def assert_unconfirmed_wait(self, reason, max_requests):
            now = 0

            def sleep(seconds):
                nonlocal now
                now += seconds

            wait = partial(wait_for_runs, clock=lambda: now, sleep=sleep, max_requests=max_requests)
            with patch("project_controller.__main__.wait_for_runs", wait):
                out, _ = self.cli(["7", "--next-action", "--wait", "--timeout", "1", "--diagnose"],
                                  pr_reads(workflow()), code=3)
            report = json.loads(out)
            self.assertEqual((report["summary"], report["wait_reason"]), ("passed", reason))
            self.assertNotIn("diagnostics", report)
            self.assertEqual(report["next_action"]["kind"], "recheck")
            self.assertIn("not confirmed", report["next_action"]["message"])

    def test_limit_during_or_after_wait_requires_recheck(self):
        limited = HTTPError("url", 429, "busy", {}, None)
        snapshot = pr_reads(dict(workflow(conclusion="failure"), run_attempt=2))
        wait = partial(wait_for_runs, clock=lambda: 0, sleep=lambda _: None)
        for reason, reads in (("completed", snapshot * 2 + [(JOBS, limited)]),
                              ("rate_limited", snapshot + [(PR, limited)])):
            with self.subTest(wait_reason=reason), patch("project_controller.__main__.wait_for_runs", wait):
                out, _ = self.cli(["7", "--wait", "--diagnose", "--next-action"], reads, code=3)
                report = json.loads(out)
                self.assertEqual((report["summary"], report["wait_reason"]), ("failed", reason))
                self.assertEqual(report["next_action"]["kind"], "recheck")
                self.assertNotIn("url", report["next_action"])

    def test_missing_and_unknown_coverage_prevent_continuing_on_a_passing_sample(self):
        rule = {"type": "required_status_checks", "parameters": {
            "required_status_checks": [{"context": "Lint", "integration_id": 37}]}}
        suites = (f"{REPO}/commits/{HEAD}/check-suites", {"total_count": 0, "check_suites": []})
        for status, rules, protection, extra in [
            ("missing", [rule], {"checks": []}, [suites]),
            ("unknown", [], HTTPError("url", 404, "Not Found", {}, None), []),
        ]:
            with self.subTest(status=status):
                reads = branch_reads(push()) + [
                    (RULES, rules), (PROTECTION, protection),
                    (CHECKS, {"total_count": 0, "check_runs": []}), (STATUS, []),
                    *extra, (BRANCH, branch()[0]),
                ]
                out, _ = self.cli([*BRANCH_FLAGS, "--coverage", "--next-action"], reads)
                report = json.loads(out)
                self.assertEqual((report["summary"], report["coverage"]["status"]), ("passed", status))
                action = report["next_action"]
                self.assertEqual(action["kind"], "verify_coverage")
                if status == "missing":
                    self.assertIn("Lint", action["message"])
                    self.assertIn("37", action["message"])
                else:
                    self.assertIn("branch protection", action["message"])

    def test_pending_no_runs_inconclusive_and_sampled_pass(self):
        for items, kind, run_id in [
            ([workflow(30), workflow(12, status="in_progress", conclusion=None)], "wait_for_run", 12),
            ([], "check_trigger", None),
            ([workflow(30), workflow(12, conclusion="cancelled")], "inspect_outcome", 12),
            ([workflow()], "continue_review", None),
        ]:
            with self.subTest(kind=kind):
                out, _ = self.cli(["7", "--next-action"], pr_reads(*items))
                action = json.loads(out)["next_action"]
                self.assertEqual((action["kind"], action["head_sha"]), (kind, HEAD))
                if run_id is not None:
                    self.assertEqual((action["run_id"], action["run_attempt"], action["url"]),
                                     (12, 1, "https://github.com/example/project/actions/runs/12"))
                if kind == "continue_review":
                    self.assertIn("merge readiness", action["message"])
                    self.assertIn("newer attempts", action["message"])

    def test_no_report_means_no_action(self):
        reads = [(PR, pull_request(state="closed"))]
        before = self.cli(["7"], reads, code=1)
        after = self.cli(["7", "--next-action"], reads, code=1)
        self.assertEqual(after, before)
        self.assertEqual(after[0], "")
