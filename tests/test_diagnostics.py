import io
import json
import unittest
from urllib.error import HTTPError
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

from project_controller.__main__ import main
from project_controller.diagnostics import diagnose_failures
from project_controller.github import GitHubError


HEAD = "a" * 40


def report(conclusion="failure", attempt=2):
    return {"repository": "example/project", "head_sha": HEAD, "workflow_runs": [
        {"id": 10, "run_attempt": attempt, "name": "Tests", "status": "completed",
         "conclusion": conclusion, "url": "https://github.com/example/project/actions/runs/10"},
    ]}


def step(number, conclusion):
    return {"number": number, "name": f"Step {number}", "status": "completed",
            "conclusion": conclusion}


def job(job_id, name, conclusion="failure", **fields):
    return {"id": job_id, "name": name, "status": "completed", "conclusion": conclusion,
            "run_id": 10, "head_sha": HEAD, "run_attempt": 2,
            "html_url": f"https://github.com/example/project/actions/runs/10/job/{job_id}",
            **fields}


class DiagnosticTests(unittest.TestCase):
    def test_paginates_matrix_jobs_and_uses_first_failed_step(self):
        matrix = job(1, "test (Linux)", steps=[step(8, "failure"), step(2, "failure")])
        other = job(2, "test (Windows)", steps=[step(1, "success")])
        cancelled = job(3, "test (macOS)", conclusion="cancelled")
        read = Mock(side_effect=[
            ({"total_count": 3, "jobs": [matrix]}, True),
            ({"total_count": 3, "jobs": [other, cancelled]}, False),
        ])
        result, = diagnose_failures(report(), read=read)
        first, second = result["jobs"]
        self.assertEqual((first["id"], first["step"]["number"]), (1, 2))
        self.assertEqual(second["step_status"], "not_found")
        for page, call in enumerate(read.call_args_list, 1):
            self.assertEqual(call.args, (
                "repos/example/project/actions/runs/10/attempts/2/jobs",
                {"per_page": 100, "page": page},
            ))

    def test_rejects_job_from_other_attempt_or_revision(self):
        for fields in ({"run_attempt": 1}, {"run_id": 11}, {"head_sha": "b" * 40}):
            with self.subTest(fields=fields):
                foreign = dict(job(1, "test"), **fields)
                read = Mock(return_value=({"total_count": 1, "jobs": [foreign]}, False))
                result, = diagnose_failures(report(), read=read)
                self.assertEqual(result["status"], "unavailable")
                self.assertNotIn("jobs", result)

    def test_preserves_job_when_steps_are_unavailable(self):
        item = job(1, "test")
        read = Mock(return_value=({"total_count": 1, "jobs": [item]}, False))
        result, = diagnose_failures(report(), read=read)
        self.assertEqual(result["jobs"][0]["step_status"], "unavailable")
        self.assertEqual(result["jobs"][0]["url"], item["html_url"])

    def test_unavailable_jobs_keep_run_details(self):
        data = report()
        read = Mock(side_effect=GitHubError("GitHub request failed (HTTP 404)."))
        result, = diagnose_failures(data, read=read)
        self.assertEqual((result["status"], result["run_id"]), ("unavailable", 10))
        self.assertEqual(data["workflow_runs"][0]["conclusion"], "failure")

    def test_rate_limit_stops_later_requests_and_keeps_run_details(self):
        data = report()
        original = data["workflow_runs"][0]
        data["workflow_runs"].extend(
            dict(original, id=run_id) for run_id in (11, 12, 13)
        )
        test_job = job(1, "test", steps=[step(2, "failure")])
        def response(jobs):
            stream = io.BytesIO(json.dumps({"total_count": len(jobs), "jobs": jobs}).encode())
            stream.headers = {}
            return stream

        limited = HTTPError("url", 429, "busy", {"Retry-After": "45"}, None)
        responses = [response([test_job]), limited, response([]), response([])]
        with patch("project_controller.github.urlopen", side_effect=responses) as request:
            results = diagnose_failures(data)
        self.assertEqual(request.call_count, 2)
        self.assertEqual([result["run_id"] for result in results], [10, 11, 12, 13])
        self.assertEqual([result["status"] for result in results],
                         ["available", "unavailable", "unavailable", "unavailable"])
        self.assertEqual(results[0]["jobs"][0]["step"]["number"], 2)
        self.assertIn("rate limit", results[1]["reason"])
        for result in results[2:]:
            self.assertIn("Skipped", result["reason"])
            self.assertNotIn("jobs", result)

    def test_http_failure_does_not_skip_diagnosis_of_next_run(self):
        data = report()
        data["workflow_runs"].append(dict(data["workflow_runs"][0], id=11))
        read = Mock(side_effect=[
            GitHubError("GitHub request failed (HTTP 404)."),
            ({"total_count": 0, "jobs": []}, False),
        ])
        results = diagnose_failures(data, read=read)
        self.assertEqual([result["status"] for result in results],
                         ["unavailable", "no_failed_jobs"])
        self.assertEqual(read.call_count, 2)

    def test_success_cancelled_and_unknown_attempt_do_not_fetch_jobs(self):
        read = Mock()
        self.assertEqual(diagnose_failures(report("success"), read=read), [])
        self.assertEqual(diagnose_failures(report("cancelled"), read=read), [])
        result, = diagnose_failures(report(attempt=None), read=read)
        self.assertEqual(result["status"], "unavailable")
        read.assert_not_called()

    def test_cli_diagnose_adds_details_and_keeps_summary_and_exit_code(self):
        output = io.StringIO()
        with patch("sys.argv", ["pc", "example/project", "7", "--diagnose"]), \
             patch("project_controller.__main__.pull_request_status", return_value=report()), \
             patch("project_controller.__main__.diagnose_failures",
                   return_value=[{"status": "unavailable"}]), redirect_stdout(output):
            self.assertEqual(main(), 0)
        data = json.loads(output.getvalue())
        self.assertEqual(data["summary"], "failed")
        self.assertEqual(data["diagnostics"], [{"status": "unavailable"}])
