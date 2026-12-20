import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import Mock, patch

from test_github import HEAD, OTHER_HEAD, workflow

from project_controller.__main__ import main
from project_controller.github import GitHubError, branch_status
from project_controller.wait import wait_for_branch


def branch(sha=HEAD):
    return {"name": "release/one", "commit": {"sha": sha}}, False


def runs(*items):
    return {"total_count": len(items), "workflow_runs": list(items)}, False


def push(run_id=10, *, branch_name="release/one", sha=HEAD):
    return dict(workflow(run_id, head=sha), event="push", head_branch=branch_name)


class BranchTests(unittest.TestCase):
    def test_only_push_runs_for_requested_branch_and_commit(self):
        read = Mock(side_effect=[
            branch(),
            runs(push(), push(11, branch_name="main"), push(12, sha=OTHER_HEAD), workflow(13)),
            branch(),
        ])
        result = branch_status("example/project", "release/one", read, expected_head=HEAD)
        self.assertEqual(result["head_sha"], HEAD)
        self.assertEqual(result["branch"], "release/one")
        self.assertEqual([run["id"] for run in result["workflow_runs"]], [10])
        self.assertEqual(read.call_args_list[0].args, ("repos/example/project/branches/release%2Fone",))
        self.assertEqual(read.call_args_list[1].args[1]["event"], "push")

    def test_missing_runs(self):
        read = Mock(side_effect=[branch(), runs(), branch()])
        result = branch_status("example/project", "release/one", read, expected_head=HEAD)
        self.assertEqual(result["workflow_runs"], [])

    def test_branch_already_advanced(self):
        read = Mock(return_value=branch(OTHER_HEAD))
        with self.assertRaisesRegex(GitHubError, f"{HEAD}.*{OTHER_HEAD}"):
            branch_status("example/project", "release/one", read, expected_head=HEAD)
        self.assertEqual(read.call_count, 1)

    def test_branch_changes_during_snapshot(self):
        read = Mock(side_effect=[branch(), runs(push()), branch(OTHER_HEAD)])
        with self.assertRaisesRegex(GitHubError, "Branch HEAD differs"):
            branch_status("example/project", "release/one", read, expected_head=HEAD)

    def test_wait_stops_if_branch_advances_between_polls(self):
        read = Mock(side_effect=[branch(), runs(), branch(), branch(OTHER_HEAD)])
        with self.assertRaisesRegex(GitHubError, "Branch HEAD differs"):
            wait_for_branch("example/project", "release/one", HEAD, 60,
                            read=read, clock=lambda: 0, sleep=lambda _: None)

    def test_wait_confirms_push(self):
        read = Mock(side_effect=[branch(), runs(push()), branch()] * 2)
        result = wait_for_branch("example/project", "release/one", HEAD, 60,
                                 read=read, clock=lambda: 0, sleep=lambda _: None)
        self.assertEqual(result["wait_reason"], "completed")
        self.assertEqual(read.call_count, 6)

    def test_cli_prints_branch_status(self):
        args = ["pc", "example/project", "--branch", "release/one", "--sha", HEAD]
        output = io.StringIO()
        with patch("sys.argv", args), redirect_stdout(output), patch(
            "project_controller.__main__.branch_status",
            return_value={"branch": "release/one", "head_sha": HEAD, "workflow_runs": []},
        ) as status:
            self.assertEqual(main(), 0)
        status.assert_called_once_with("example/project", "release/one", expected_head=HEAD)
        self.assertEqual(json.loads(output.getvalue())["summary"], "no_runs")

    def test_cli_requires_exactly_one_target_and_branch_sha(self):
        for target in ([], ["--branch", "main"], ["7", "--branch", "main", "--sha", HEAD],
                       ["7", "--sha", HEAD]):
            with self.subTest(target=target), patch("sys.argv", ["pc", "example/project", *target]):
                with self.assertRaises(SystemExit) as caught, redirect_stderr(io.StringIO()):
                    main()
                self.assertEqual(caught.exception.code, 2)
