import io
import unittest
from http.client import IncompleteRead
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from project_controller.github import (
    GitHubError,
    pull_request_status,
    read_public_github,
)

HEAD = "a" * 40
OTHER_HEAD = "b" * 40


def pull_request(head=HEAD, state="open"):
    return {"head": {"sha": head}, "state": state}


def workflow(run_id=10, *, head=HEAD, number=7, status="completed", conclusion="success"):
    return {
        "id": run_id,
        "head_sha": head,
        "event": "pull_request",
        "run_attempt": 1,
        "name": "Tests",
        "status": status,
        "conclusion": conclusion,
        "html_url": f"https://github.com/example/project/actions/runs/{run_id}",
        "pull_requests": [{"number": number, "head": {"sha": head}}],
    }


class PullRequestStatusTests(unittest.TestCase):
    def reader(self, *responses):
        remaining = iter(responses)

        def read(path, query=None):
            return next(remaining)

        return read

    def test_only_linked_runs_for_current_head(self):
        runs = [workflow(), workflow(11, head=OTHER_HEAD), workflow(12, number=8)]
        read = self.reader((pull_request(), False),
                           ({"total_count": 3, "workflow_runs": runs}, False),
                           (pull_request(), False))
        result = pull_request_status("example/project", 7, read)
        self.assertEqual(result["head_sha"], HEAD)
        self.assertEqual(result["workflow_runs"], [{
            "name": "Tests", "status": "completed", "conclusion": "success",
            "id": 10, "run_attempt": 1,
            "url": "https://github.com/example/project/actions/runs/10",
        }])

    def test_head_change_rejects_report(self):
        read = self.reader((pull_request(), False),
                           ({"total_count": 0, "workflow_runs": []}, False),
                           (pull_request(OTHER_HEAD), False))
        with self.assertRaisesRegex(GitHubError, "changed"):
            pull_request_status("example/project", 7, read)

    def test_second_page_and_pending_status(self):
        read = self.reader((pull_request(), False),
                           ({"total_count": 2, "workflow_runs": [workflow()]}, True),
                           ({"total_count": 2, "workflow_runs": [
                               workflow(11, status="queued", conclusion=None)
                           ]}, False),
                           (pull_request(), False))
        runs = pull_request_status("example/project", 7, read)["workflow_runs"]
        self.assertEqual([run["status"] for run in runs], ["queued", "completed"])
        self.assertIsNone(runs[0]["conclusion"])

    def test_incomplete_listing_rejects_report(self):
        read = self.reader((pull_request(), False),
                           ({"total_count": 2, "workflow_runs": [workflow()]}, False))
        with self.assertRaisesRegex(GitHubError, "incomplete"):
            pull_request_status("example/project", 7, read)

    def test_no_runs_is_an_empty_list(self):
        read = self.reader((pull_request(), False),
                           ({"total_count": 0, "workflow_runs": []}, False),
                           (pull_request(), False))
        self.assertEqual(pull_request_status("example/project", 7, read)["workflow_runs"], [])

    def test_closed_pull_request_is_rejected(self):
        read = self.reader((pull_request(state="closed"), False))
        with self.assertRaisesRegex(GitHubError, "not open"):
            pull_request_status("example/project", 7, read)

    def test_bad_pull_response(self):
        for pull in ([], {"state": "open"}, pull_request("invalid")):
            with self.subTest(pull=pull):
                read = self.reader((pull, False))
                with self.assertRaisesRegex(GitHubError, "Invalid GitHub.*pull request"):
                    pull_request_status("example/project", 7, read)

    def test_bad_run_page(self):
        pages = [
            {"total_count": True, "workflow_runs": []},
            {"total_count": 1, "workflow_runs": {}},
            {"total_count": 1, "workflow_runs": [dict(workflow(), conclusion=[])]},
            {"total_count": 1, "workflow_runs": [dict(workflow(), pull_requests=[{}])]},
        ]
        for data in pages:
            with self.subTest(data=data):
                read = self.reader((pull_request(), False), (data, False))
                with self.assertRaisesRegex(GitHubError, "Invalid GitHub.*workflow"):
                    pull_request_status("example/project", 7, read)

    def test_conflicting_duplicate_is_rejected(self):
        first = {"total_count": 1, "workflow_runs": [workflow()]}
        second = {"total_count": 1, "workflow_runs": [dict(workflow(), run_attempt=2)]}
        read = self.reader((pull_request(), False), (first, True), (second, False))
        with self.assertRaisesRegex(GitHubError, "incomplete"):
            pull_request_status("example/project", 7, read)

    def test_identical_duplicates_count_once(self):
        first = {"total_count": 2, "workflow_runs": [workflow()]}
        second = {"total_count": 2, "workflow_runs": [workflow(), workflow(11)]}
        read = self.reader((pull_request(), False), (first, True), (second, False),
                           (pull_request(), False))
        report = pull_request_status("example/project", 7, read)
        self.assertEqual([run["id"] for run in report["workflow_runs"]], [11, 10])


class ReadPublicGitHubTests(unittest.TestCase):
    def test_transport_errors_omit_raw_details(self):
        cases = [
            (HTTPError("https://example.test", 404, "private detail", {}, None), "HTTP 404"),
            (HTTPError("https://example.test", 403, "private detail",
                       {"X-RateLimit-Remaining": "0"}, None), "rate limit"),
            (HTTPError("https://example.test", 503, "private detail", {}, None), "HTTP 503"),
            (URLError("private detail"), "network"),
            (IncompleteRead(b"private detail"), "network"),
        ]
        for error, expected in cases:
            with self.subTest(error=type(error)):
                with (patch("project_controller.github.urlopen", side_effect=error),
                      self.assertRaisesRegex(GitHubError, expected) as caught):
                    read_public_github("repos/example/project")
                self.assertNotIn("private detail", str(caught.exception))

    def test_bad_json_does_not_echo_response(self):
        response = io.BytesIO(b"private detail")
        response.headers = {}
        with (patch("project_controller.github.urlopen", return_value=response),
              self.assertRaisesRegex(GitHubError, "Invalid JSON")):
            read_public_github("repos/example/project")
