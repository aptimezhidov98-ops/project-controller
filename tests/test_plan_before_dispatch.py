"""Public CLI checks for the first manual draft before a task has a result."""

import builtins
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

import test_gate_local as gates
import test_plan_quality_admission as existing
from test_plan_local import run_cli, task
from test_quality_python import sha


class PlanBeforeDispatchTests(unittest.TestCase):
    def setUp(self):
        suite = existing.PlanQualityAdmissionTests()
        suite.setUp()
        self.addCleanup(suite.doCleanups)
        self.suite = suite
        self.fixture = suite.fixture
        self.b = self.fixture.plan["tasks"][1]
        self.b["scope"] = ["pkg/worker.py"]
        self.b["inputs"] = {"quality_policy": sha(self.fixture.paths["policy"].read_bytes()),
                            "quality_original": sha(self.fixture.paths["original"].read_bytes())}
        self.candidate = self.fixture.directory / "PRIVATE-future-B"
        suite.manifest["tasks"]["B"] = {
            "label": "pkg/worker.py", "policy": str(self.fixture.paths["policy"]),
            "original": str(self.fixture.paths["original"]), "candidate": str(self.candidate)}
        self.suite.plan_pin = self.fixture.write_plan()

    def accept_a(self):
        self.fixture.paths["candidate"].write_bytes(gates.CLEAR)
        for key in ("result", "review"):
            self.fixture.task[key]["artifact_sha256"] = sha(gates.CLEAR)
        self.suite.plan_pin = self.fixture.write_plan()

    def preflight(self, name="B", *, args=None):
        options = self.suite.draft_arguments(name) if args is None else args
        code, stdout, stderr = run_cli(*options, "--before-dispatch")
        self.assertEqual(stderr, "")
        result = json.loads(stdout)
        self.assertEqual(result["authorization"], "not_evaluated")
        self.assertNotIn("PRIVATE-future-B", stdout)
        return code, result

    def test_b_after_a_current_review_needs_no_b_result_but_c_still_waits(self):
        self.accept_a()
        self.assertEqual(self.suite.draft("B")[0], 4)  # Existing strict mode still needs result evidence.
        args = self.suite.draft_arguments("B")
        inputs = {path: (path.read_bytes(), path.stat().st_mtime_ns)
                  for path in self.fixture.directory.iterdir()}
        checked = os.lstat

        def guarded_stat(path, *options, **kwargs):
            self.assertNotEqual(Path(path), self.candidate, "inspected a future candidate")
            return checked(path, *options, **kwargs)

        def guarded_open(path, mode, **kwargs):
            self.assertEqual(mode, "rb")
            self.assertNotEqual(Path(path), self.candidate, "opened a future candidate")
            return builtins.open(path, mode, **kwargs)

        with (
            patch("project_controller.local_file.os.lstat", side_effect=guarded_stat),
            patch("project_controller.local_file.open", side_effect=guarded_open, create=True),
            patch("socket.socket.connect", side_effect=AssertionError("network")),
            patch("subprocess.Popen", side_effect=AssertionError("execution")),
        ):
            code, result = self.preflight(args=args)
        self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns)
                          for path in self.fixture.directory.iterdir()}, inputs)
        self.assertEqual((code, result["status"], result["next_action"]), (0, "prepared", "review_and_copy"))
        self.assertEqual(result["draft"]["id"], "B")
        self.assertEqual(result["draft"]["quality_after_result"]["file"], "pkg/worker.py")
        self.assertEqual(result["draft"]["quality_after_result"]["rule"], "no-ui")
        self.assertFalse(self.candidate.exists())
        code, result = self.preflight("C")
        self.assertEqual((code, result["next_action"], result["draft"]), (4, "wait_for_predecessor", None))

    def test_c_only_prepares_after_independent_review_of_bs_actual_result(self):
        self.accept_a()
        self.assertEqual(self.preflight("B")[0], 0)
        self.b["assignment_id"] = "B-first"
        self.suite.plan_pin = self.fixture.write_plan()
        code, stdout, stderr = run_cli("plan", "--file", self.fixture.paths["plan"])
        self.assertEqual((code, stderr), (0, ""))
        row = next(item for item in json.loads(stdout)["tasks"] if item["id"] == "B")
        self.candidate.write_bytes(gates.CLEAR)
        binding = {"input_revision": row["input_revision"], "tree": "d" * 40,
                   "assignment_id": self.b["assignment_id"], "artifact_sha256": sha(gates.CLEAR)}
        self.b["result"] = {**binding, "definition_revision": row["definition_revision"], "author": "builder"}
        self.b["review"] = {**binding, "reviewer": "builder", "decision": "accepted"}
        self.suite.plan_pin = self.fixture.write_plan()
        self.assertEqual(self.preflight("C")[0], 4)
        self.b["review"]["reviewer"] = "independent-reviewer"
        self.suite.plan_pin = self.fixture.write_plan()
        self.assertEqual(self.preflight("C")[0], 0)
        self.candidate.write_bytes(gates.FORBIDDEN)
        self.assertEqual(self.preflight("C")[0], 4)

    def test_predecessor_failure_wins_and_independent_d_stays_ready(self):
        for name in ("B", "C"):
            with self.subTest(name=name):
                code, result = self.preflight(name)
                self.assertEqual((code, result["admission"]["status"], result["draft"]), (4, "stop", None))
        code, result = self.preflight("D")
        self.assertEqual((code, result["status"]), (0, "prepared"))
        self.assertNotIn("quality_after_result", result["draft"])

    def test_bad_prework_proof_is_not_treated_as_not_required(self):
        self.accept_a()
        checks = self.suite.manifest["tasks"]
        valid = checks["B"]
        for invalid in (None, {**valid, "label": "pkg/other.py"},
                        {**valid, "policy": str(self.candidate)},
                        {**valid, "original": str(self.fixture.paths["candidate"])}):
            with self.subTest(invalid=invalid):
                checks["B"] = invalid
                code, result = self.preflight()
                self.assertEqual((code, result["next_action"], result["draft"]), (4, "recheck", None))
        del checks["B"]
        self.assertEqual(self.preflight()[1]["admission"]["status"], "recheck")

    def test_shared_predecessor_is_checked_once_and_stop_wins_over_unknown(self):
        self.fixture.plan["tasks"].append(task("X", gates.TASK))
        self.b["depends_on"].append("X")
        self.suite.plan_pin = self.fixture.write_plan()
        code, result = self.preflight()
        self.assertEqual(code, 4)
        findings = result["admission"]["findings"]
        a = [item["status"] for item in findings if item["task"] == gates.TASK]
        self.assertEqual(a, ["stop"])
        self.assertIn({"task": "X", "status": "recheck", "reason": "mandatory_quality_unknown"}, findings)

    def test_edited_target_and_stale_review_cannot_prepare(self):
        self.accept_a()
        args = self.suite.draft_arguments("B")
        self.b["goal"] = "New inputs for B"
        self.suite.plan_pin = self.fixture.write_plan()
        flags = list(args)
        flags[flags.index("--reviewed-plan-sha256") + 1] = self.suite.plan_pin
        code, stdout, _ = run_cli(*flags, "--before-dispatch")
        self.assertEqual((code, json.loads(stdout)["reason"]), (4, "input_revision_mismatch"))
        self.fixture.task["review"]["tree"] = "f" * 40
        self.suite.plan_pin = self.fixture.write_plan()
        self.assertEqual(self.preflight()[1]["admission"]["status"], "recheck")

    def test_malformed_opt_in_does_not_fall_back_to_ordinary_draft(self):
        self.accept_a()
        for flags in (self.suite.draft_arguments("B", strict=False) + ("--before-dispatch",),
                      self.suite.draft_arguments("B") + ("--before-dispatch", "--before-dispatch")):
            with patch.object(Path, "open", side_effect=AssertionError("unexpected file access")):
                code, out, err = run_cli(*flags)
            self.assertEqual((code, out), (2, ""))
            self.assertTrue(err)
