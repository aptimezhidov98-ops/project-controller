import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from project_controller.__main__ import main
from project_controller.history import compare_and_save


def report(repository="example/project", attempt=1, **target):
    return {"repository": repository, "head_sha": "a" * 40, "summary": "passed",
            **(target or {"pull_request": 7}), "workflow_runs": [
                {"id": 10, "run_attempt": attempt, "name": "Tests", "status": "completed",
                 "conclusion": "success", "url": "https://github.com/example/project/actions/runs/10"},
            ]}


class HistoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def test_detects_new_attempt_on_same_sha_and_updates_baseline(self):
        self.assertEqual(compare_and_save(self.directory, report())["status"], "first")
        updated = report(attempt=2)
        result = compare_and_save(self.directory, updated)
        self.assertEqual(result["status"], "changed")
        self.assertEqual(result["previous_head_sha"], updated["head_sha"])
        self.assertEqual(result["changed_runs"][0]["previous_attempt"], 1)
        self.assertEqual(result["changed_runs"][0]["run"]["run_attempt"], 2)
        self.assertEqual(compare_and_save(self.directory, updated)["status"], "unchanged")

    def test_corrupt_storage_is_replaced_using_current_report(self):
        compare_and_save(self.directory, report())
        path, = self.directory.glob("*.json")
        for broken in ("{", '{"version": 1, "workflow_runs": [{}]}'):
            path.write_text(broken, encoding="utf-8")
            self.assertEqual(compare_and_save(self.directory, report())["status"], "first")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["head_sha"], "a" * 40)

    def test_history_isolated_by_repo_and_target(self):
        compare_and_save(self.directory, report())
        for data in (report("other/project"), report(pull_request=8), report(branch="7")):
            self.assertEqual(compare_and_save(self.directory, data)["status"], "first")
        self.assertEqual(len(list(self.directory.glob("*.json"))), 4)

    def test_detects_new_head_and_new_or_removed_runs(self):
        compare_and_save(self.directory, report())
        updated = dict(report(), head_sha="b" * 40)
        updated["workflow_runs"][0]["id"] = 20
        result = compare_and_save(self.directory, updated)
        self.assertEqual(result["previous_head_sha"], "a" * 40)
        self.assertEqual(result["removed_runs"][0]["id"], 10)
        self.assertEqual(result["added_runs"][0]["id"], 20)

    def test_cli_prints_history_and_keeps_timeout_out_of_baseline(self):
        args = ["pc", "example/project", "7", "--wait", "--history", str(self.directory)]
        output = io.StringIO()
        data = dict(report(), wait_reason="timeout")
        with patch("sys.argv", args), patch(
            "project_controller.__main__.wait_for_runs", return_value=data
        ), redirect_stdout(output):
            self.assertEqual(main(), 3)
        self.assertEqual(json.loads(output.getvalue())["comparison"]["status"], "not_saved")
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_cli_shows_changed_attempt_in_text(self):
        compare_and_save(self.directory, report())
        args = ["pc", "example/project", "7", "--history", str(self.directory), "--format", "text"]
        output = io.StringIO()
        with patch("sys.argv", args), patch(
            "project_controller.__main__.pull_request_status", return_value=report(attempt=2)
        ), redirect_stdout(output):
            self.assertEqual(main(), 0)
        self.assertIn("attempt 1 -> 2", output.getvalue())
        self.assertIn("https://github.com/example/project/actions/runs/10", output.getvalue())

    def test_unwritable_history_path_does_not_discard_report(self):
        path = self.directory / "file"
        path.write_text("existing file", encoding="utf-8")
        self.assertEqual(compare_and_save(path, report())["status"], "unavailable")
        self.assertEqual(path.read_text(encoding="utf-8"), "existing file")
