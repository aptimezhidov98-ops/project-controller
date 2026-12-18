import errno
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from project_controller.__main__ import main
from project_controller.history import capture_baseline, compare_and_save
from project_controller.history_lock import _acquire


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

    def test_inconsistent_snapshot_is_not_used_as_previous_baseline(self):
        compare_and_save(self.directory, report())
        path, = self.directory.glob("*.json")
        original = path.read_text(encoding="utf-8")
        for field, value in (("head_sha", "not-a-commit"), ("summary", "unknown"),
                             ("summary", "failed"), ("version", True)):
            with self.subTest(field=field, value=value):
                snapshot = json.loads(original)
                snapshot[field] = value
                path.write_text(json.dumps(snapshot), encoding="utf-8")
                result = compare_and_save(self.directory, report())
                self.assertEqual(result["status"], "first")
                expected = json.loads(original)
                expected["generation"] += 1
                self.assertEqual(json.loads(path.read_text(encoding="utf-8")), expected)

    def test_generation_is_private_and_identical_observations_do_not_rewrite(self):
        first = compare_and_save(self.directory, report())
        path, = self.directory.glob("*.json")
        original = path.read_bytes()
        self.assertEqual(json.loads(original)["generation"], 1)
        same = compare_and_save(self.directory, report())
        self.assertEqual((first["status"], same["status"]), ("first", "unchanged"))
        self.assertNotIn("generation", first)
        self.assertNotIn("generation", same)
        self.assertEqual(path.read_bytes(), original)
        compare_and_save(self.directory, report(attempt=2))
        self.assertEqual(json.loads(path.read_bytes())["generation"], 2)

    def test_malformed_generation_is_not_replaced(self):
        compare_and_save(self.directory, report())
        path, = self.directory.glob("*.json")
        original = json.loads(path.read_bytes())
        for value in (True, 1.0, "2", None, 0, -1, 10**80):
            with self.subTest(generation=value):
                damaged = json.dumps({**original, "generation": value}).encode()
                path.write_bytes(damaged)
                self.assertEqual(compare_and_save(self.directory, report(attempt=2))["status"],
                                 "unavailable")
                self.assertEqual(path.read_bytes(), damaged)

    def test_malformed_lock_file_is_not_replaced(self):
        compare_and_save(self.directory, report())
        lock, = (self.directory / ".locks").glob("*.lock")
        lock.write_bytes(b"not an empty lock sidecar")
        snapshot, = self.directory.glob("*.json")
        original = snapshot.read_bytes()
        self.assertEqual(compare_and_save(self.directory, report(attempt=2))["status"], "unavailable")
        self.assertEqual(snapshot.read_bytes(), original)
        self.assertEqual(lock.read_bytes(), b"not an empty lock sidecar")

    def test_short_lock_contention_is_retried(self):
        busy = OSError(errno.EAGAIN, "busy")
        with (
            patch("project_controller.history_lock._lock", side_effect=[busy, None]) as lock,
            patch("project_controller.history_lock.time.sleep") as sleep,
        ):
            _acquire(123, 1)
        self.assertEqual(lock.call_count, 2)
        self.assertEqual(sleep.call_count, 1)

    def test_sequential_provably_older_attempt_is_not_saved(self):
        compare_and_save(self.directory, report(attempt=3))
        self.assertEqual(compare_and_save(self.directory, report(attempt=2))["status"], "not_saved")
        snapshot, = self.directory.glob("*.json")
        self.assertEqual(json.loads(snapshot.read_bytes())["workflow_runs"][0]["run_attempt"], 3)

    def test_concurrent_higher_pending_attempt_can_dominate_a_passed_observation(self):
        baseline = capture_baseline(self.directory, "example/project", 7)
        compare_and_save(self.directory, report(attempt=2))
        candidate = {**report(attempt=3), "summary": "pending"}
        candidate["workflow_runs"][0].update(status="queued", conclusion=None)
        result = compare_and_save(self.directory, candidate, baseline=baseline)
        self.assertEqual(result["status"], "changed")
        self.assertEqual(result["changed_runs"][0]["previous_attempt"], 2)

    def test_stale_baseline_does_not_allow_incomparable_run_evidence(self):
        for reason in ("mixed attempts", "equal-attempt changed facts", "missing attempt",
                       "unknown outcome"):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                baseline = capture_baseline(directory, "example/project", 7)
                live = report(attempt=2)
                live["workflow_runs"].append({**report(attempt=2)["workflow_runs"][0], "id": 20})
                compare_and_save(directory, live)
                candidate = report(attempt=3)
                other = {**live["workflow_runs"][1]}
                if reason == "mixed attempts":
                    other["run_attempt"] = 1
                elif reason == "equal-attempt changed facts":
                    other["name"] = "Different job"
                elif reason == "missing attempt":
                    other["run_attempt"] = None
                else:
                    other.update(status="future-status", conclusion=None)
                    candidate["summary"] = "inconclusive"
                candidate["workflow_runs"].append(other)
                path, = directory.glob("*.json")
                original = path.read_bytes()
                self.assertEqual(compare_and_save(directory, candidate, baseline=baseline)["status"],
                                 "not_saved")
                self.assertEqual(path.read_bytes(), original)

    def test_pr_identity_requires_an_integer_in_the_saved_snapshot(self):
        data = report(pull_request=1)
        compare_and_save(self.directory, data)
        path, = self.directory.glob("*.json")
        original = path.read_text(encoding="utf-8")
        for value in (True, 1.0):
            with self.subTest(value=value):
                snapshot = json.loads(original)
                snapshot["identity"][-1] = value
                path.write_text(json.dumps(snapshot), encoding="utf-8")
                self.assertEqual(compare_and_save(self.directory, data)["status"], "first")
                repaired = json.loads(path.read_text(encoding="utf-8"))
                self.assertIs(type(repaired["identity"][-1]), int)

    def test_empty_status_in_saved_run_invalidates_snapshot(self):
        compare_and_save(self.directory, report())
        path, = self.directory.glob("*.json")
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        snapshot["workflow_runs"][0]["status"] = ""
        snapshot["summary"] = "inconclusive"
        path.write_text(json.dumps(snapshot), encoding="utf-8")
        self.assertEqual(compare_and_save(self.directory, report())["status"], "first")

    def test_new_nonempty_workflow_status_remains_a_valid_observation(self):
        data = dict(report(), summary="inconclusive")
        data["workflow_runs"][0]["status"] = "future-status"
        data["workflow_runs"][0]["conclusion"] = None
        self.assertEqual(compare_and_save(self.directory, data)["status"], "first")
        self.assertEqual(compare_and_save(self.directory, data)["status"], "unchanged")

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
