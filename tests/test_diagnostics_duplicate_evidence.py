"""Check duplicate diagnostic evidence across job pages at the public CLI."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from test_diagnostics import job, step
from test_github import HEAD, workflow
from test_next_action import pr_reads
from test_shared_rate_limit import JOBS, WORKFLOWS, Response

from project_controller.__main__ import main

FAILED = dict(workflow(conclusion="failure"), run_attempt=2)
VALID_STEP = step(1, "failure")
VALID_JOB = job(43, "Linux", steps=[VALID_STEP])
PASSING_JOB = job(44, "Windows", conclusion="success")


def job_pages(*pages, path=JOBS, total=2):
    return [
        (path, {"total_count": total, "jobs": jobs},
         {"Link": f'<https://api.github.com{path}?page={page + 1}>; rel="next"'}
         if page < len(pages) else {})
        for page, jobs in enumerate(pages, 1)
    ]


class DuplicateDiagnosticEvidenceTests(unittest.TestCase):
    def invoke(self, *pages, workflows=(FAILED,)):
        reads = [(path, value, {}) for path, value in pr_reads(*workflows)] + list(pages)
        calls = []

        def urlopen(request, *, timeout):
            url = urlsplit(request.full_url)
            calls.append(url.path)
            self.assertLessEqual(len(calls), len(reads), f"unexpected extra HTTP call: {url.path}")
            path, value, headers = reads[len(calls) - 1]
            self.assertEqual(url.path, path)
            query = parse_qs(url.query)
            if path.endswith("/jobs"):
                self.assertEqual(query, {"page": [str(calls.count(path))], "per_page": ["100"]})
            elif path == WORKFLOWS:
                self.assertEqual(query["head_sha"], [HEAD])
            response = Response(value)
            response.headers = headers
            return response

        out, err = io.StringIO(), io.StringIO()
        with patch("sys.argv", ["pc", "example/project", "7", "--diagnose", "--next-action"]), \
                patch("project_controller.github.urlopen", urlopen), \
                redirect_stdout(out), redirect_stderr(err):
            code = main()
        self.assertEqual((code, err.getvalue()), (0, ""))
        self.assertEqual(calls, [path for path, _, _ in reads])
        return json.loads(out.getvalue())

    def assert_safe_fallback(self, report, *, job_trustworthy):
        self.assertEqual((report["head_sha"], report["summary"]), (HEAD, "failed"))
        action = report["next_action"]
        self.assertEqual((action["head_sha"], action["run_id"], action["run_attempt"]),
                         (HEAD, FAILED["id"], FAILED["run_attempt"]))
        self.assertNotIn("step", action)
        allowed = {"inspect_run", "inspect_job"} if job_trustworthy else {"inspect_run"}
        self.assertIn(action["kind"], allowed)
        diagnostic, = report["diagnostics"]
        for item in diagnostic.get("jobs", []):
            if item["id"] == VALID_JOB["id"]:
                self.assertNotEqual(item["step_status"], "found")
                self.assertNotIn("step", item)
        if action["kind"] == "inspect_job":
            self.assertEqual((action["job_id"], action["url"]), (43, VALID_JOB["html_url"]))
        else:
            self.assertNotIn("job_id", action)
            self.assertEqual(action["url"], FAILED["html_url"])

    def assert_both_orders_safe(self, duplicate, *, job_trustworthy=True):
        forward = self.invoke(*job_pages([VALID_JOB], [duplicate, PASSING_JOB]))
        reverse = self.invoke(*job_pages([duplicate], [VALID_JOB, PASSING_JOB]))
        for order, report in (("valid first", forward), ("valid last", reverse)):
            with self.subTest(order=order):
                self.assert_safe_fallback(report, job_trustworthy=job_trustworthy)
        self.assertEqual(forward["next_action"], reverse["next_action"])

    def test_numeric_type_conflict_cannot_certify_any_step_in_either_page_order(self):
        for number in (True, 1.0):
            with self.subTest(number_type=type(number).__name__):
                # The raw dictionaries compare equal in Python; their JSON evidence is not equal.
                duplicate = dict(VALID_JOB, steps=[dict(VALID_STEP, number=number)])
                self.assert_both_orders_safe(duplicate)

    def test_identical_valid_duplicates_on_three_pages_do_not_hide_a_failed_step(self):
        # JSON object key order is not evidence; both jobs and steps may reorder their keys.
        duplicate = dict(reversed(list(VALID_JOB.items())))
        duplicate["steps"] = [dict(reversed(list(VALID_STEP.items())))]
        report = self.invoke(*job_pages([VALID_JOB], [PASSING_JOB], [duplicate]))
        action = report["next_action"]
        self.assertEqual((action["kind"], action["job_id"], action["url"]),
                         ("inspect_step", 43, VALID_JOB["html_url"]))
        self.assertEqual(action["step"], {"number": 1, "name": VALID_STEP["name"]})
        diagnostic, = report["diagnostics"]
        self.assertEqual([item["id"] for item in diagnostic["jobs"]], [43])

    def test_changed_name_outcome_or_invalid_nested_types_cannot_certify_steps(self):
        cases = {
            "step name changed": [dict(VALID_STEP, name="different")],
            "step outcome changed": [dict(VALID_STEP, conclusion="success")],
            "step number string": [dict(VALID_STEP, number="1")],
            "step number object": [dict(VALID_STEP, number={"value": 1})],
            "step name array": [dict(VALID_STEP, name=[VALID_STEP["name"]])],
            "step outcome object": [dict(VALID_STEP, conclusion={"value": "failure"})],
            "step is not an object": [True],
            "steps is not an array": {"1": VALID_STEP},
        }
        for label, steps in cases.items():
            with self.subTest(evidence=label):
                self.assert_both_orders_safe(dict(VALID_JOB, steps=steps))

    def test_job_identity_conflict_requires_run_fallback_in_either_order(self):
        for fields in ({"name": "macOS"}, {"conclusion": "success"}):
            with self.subTest(changed=fields):
                self.assert_both_orders_safe(dict(VALID_JOB, **fields), job_trustworthy=False)

    def test_one_suspect_run_does_not_hide_another_runs_valid_step(self):
        another_failure = dict(workflow(9, conclusion="failure"), run_attempt=2)
        another_job = job(34, "integration", run_id=9, steps=[step(2, "failure")],
                          html_url="https://github.com/example/project/actions/runs/9/job/34")
        suspect = dict(VALID_JOB, steps=[dict(VALID_STEP, number=True)])
        report = self.invoke(
            *job_pages([VALID_JOB], [suspect, PASSING_JOB]),
            *job_pages([another_job], path=f"{WORKFLOWS}/9/attempts/2/jobs", total=1),
            workflows=(another_failure, FAILED, workflow(11)),
        )
        self.assertEqual([entry["run_id"] for entry in report["diagnostics"]], [10, 9])
        action = report["next_action"]
        self.assertEqual((action["kind"], action["run_id"], action["job_id"], action["url"]),
                         ("inspect_step", 9, 34, another_job["html_url"]))
        self.assertEqual(action["step"]["number"], 2)

    def test_passed_run_requires_no_diagnostic_job_requests(self):
        report = self.invoke(workflows=(workflow(),))
        self.assertEqual((report["summary"], report["diagnostics"]), ("passed", []))
        self.assertEqual(report["next_action"]["kind"], "continue_review")
