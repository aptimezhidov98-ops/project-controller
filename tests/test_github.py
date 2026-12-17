import unittest

from project_controller.github import GitHubError, pull_request_status


HEAD = "a" * 40
OTHER_HEAD = "b" * 40


def pull_request(head=HEAD, state="open"):
    return {"head": {"sha": head}, "state": state}


def workflow(run_id=10, *, head=HEAD, number=7, status="completed", conclusion="success"):
    return {
        "id": run_id,
        "head_sha": head,
        "event": "pull_request",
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
