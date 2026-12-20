"""Public CLI regression for quality-aware manual task handoffs."""

import json
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_gate_local as gates
from test_plan_local import run_cli, task
from test_quality_python import raw, sha


class PlanQualityAdmissionTests(unittest.TestCase):
    def setUp(self):
        fixture = gates.GateLocalTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.fixture(gates.FORBIDDEN)
        fixture.plan["tasks"].extend([task("B", gates.TASK), task("C", "B"), task("D")])
        self.fixture = fixture
        self.plan_pin = fixture.write_plan()
        self.manifest_path = fixture.directory / "required-quality.json"
        self.manifest = {"schema_version": 1, "project": "demo", "tasks": {
            gates.TASK: {"label": gates.FILE, **{
                name: str(fixture.paths[name]) for name in ("policy", "original", "candidate")
            }},
            "B": None, "C": None, "D": None,
        }}

    def draft_arguments(self, name, *, strict=True):
        plan = self.fixture.paths["plan"]
        code, out, err = run_cli("plan", "--file", plan)
        self.assertEqual((code, err), (0, ""))
        rows = {row["id"]: row for row in json.loads(out)["tasks"]}
        options = ()
        if strict:
            payload = raw(self.manifest)
            self.manifest_path.write_bytes(payload)
            options = ("--required-quality", self.manifest_path,
                       "--required-quality-sha256", sha(payload),
                       "--reviewed-plan-sha256", self.plan_pin)
        return ("plan", "--file", plan, "--draft-task", name, "--input-revision",
                rows[name]["input_revision"] or "0" * 64, *options)

    def draft(self, name, *, strict=True):
        return run_cli(*self.draft_arguments(name, strict=strict))

    def test_quality_veto_reaches_transitive_dependency_but_not_independent_task(self):
        self.assertEqual(self.draft("B", strict=False)[0], 0)
        for name in ("B", "C"):
            with self.subTest(name=name):
                code, out, err = self.draft(name)
                self.assertEqual((code, err), (4, ""))
                result = json.loads(out)
                self.assertEqual(result["admission"]["status"], "stop")
                self.assertIsNone(result["draft"])
                self.assertEqual(result["authorization"], "not_evaluated")

        code, out, err = self.draft("D")
        self.assertEqual((code, err), (0, ""))
        result = json.loads(out)
        self.assertEqual(result["admission"]["status"], "no_local_veto")
        self.assertEqual(result["draft"]["id"], "D")
        self.assertEqual(result["authorization"], "not_evaluated")

    def assert_recheck(self, name):
        code, out, err = self.draft(name)
        self.assertEqual((code, err), (4, ""))
        result = json.loads(out)
        self.assertEqual(result["admission"]["status"], "recheck")
        self.assertIsNone(result["draft"])

    def test_missing_check_cannot_be_substituted_by_old_plan_acceptance(self):
        del self.manifest["tasks"][gates.TASK]
        self.assert_recheck("B")
        self.assertEqual(self.draft("D")[0], 0)
        self.manifest["tasks"][gates.TASK] = None
        self.assert_recheck("B")  # The plan itself pins a mandatory check.

    def test_manifest_cannot_assert_pass_and_must_match_expected_pin(self):
        current = self.manifest["tasks"][gates.TASK]
        with patch(__name__ + ".sha", return_value="0" * 64):
            self.assert_recheck("B")
        current["verdict"] = "passed"
        self.assert_recheck("B")

    def test_corrected_result_requires_review_of_its_exact_bytes_and_tree(self):
        fixture = self.fixture
        fixture.paths["candidate"].write_bytes(gates.CLEAR)
        self.assert_recheck("B")
        fixture.task["result"]["artifact_sha256"] = sha(gates.CLEAR)
        fixture.task["result"]["tree"] = "f" * 40
        self.plan_pin = fixture.write_plan()
        self.assert_recheck("B")
        fixture.task["review"]["artifact_sha256"] = sha(gates.CLEAR)
        self.plan_pin = fixture.write_plan()
        self.assert_recheck("B")
        fixture.task["review"]["tree"] = "f" * 40
        self.plan_pin = fixture.write_plan()
        code, out, err = self.draft("B")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["draft"]["id"], "B")
        code, out, err = self.draft("C")
        self.assertEqual((code, err), (4, ""))
        self.assertIsNone(json.loads(out)["draft"])  # B still has no accepted result.

    def test_changed_reviewed_plan_requires_new_pin_even_for_unchanged_target(self):
        self.fixture.plan["tasks"][-1]["goal"] = "Changed independent goal"
        self.fixture.write_plan()
        self.assert_recheck("B")

    def test_current_input_revision_must_match_old_review(self):
        self.fixture.task["goal"] = "New goal for different inputs"
        self.plan_pin = self.fixture.write_plan()
        self.assert_recheck("B")

    def test_stop_wins_over_unknown_second_predecessor(self):
        self.fixture.plan["tasks"].append(task("X"))
        self.fixture.plan["tasks"][1]["depends_on"].append("X")
        self.plan_pin = self.fixture.write_plan()
        code, out, err = self.draft("B")
        self.assertEqual((code, err), (4, ""))
        admission = json.loads(out)["admission"]
        self.assertEqual(admission["status"], "stop")
        self.assertEqual({row["task"]: row["status"] for row in admission["findings"]},
                         {gates.TASK: "stop", "X": "recheck"})

    def test_unknown_quality_result_does_not_prepare_handoff(self):
        fixture = self.fixture
        candidate = b"from pkg import *\n"
        fixture.paths["candidate"].write_bytes(candidate)
        fixture.task["result"]["artifact_sha256"] = sha(candidate)
        fixture.task["review"]["artifact_sha256"] = sha(candidate)
        self.plan_pin = fixture.write_plan()
        self.assert_recheck("B")


    def test_strict_result_is_repeatable_across_fresh_processes(self):
        args = self.draft_arguments("B")
        inputs = {path: (path.read_bytes(), path.stat().st_mtime_ns)
                  for path in self.fixture.directory.iterdir()}
        observed = [
            subprocess.run([sys.executable, "-B", "-m", "project_controller", *args],
                           capture_output=True, timeout=10, check=False)
            for _ in range(2)
        ]
        self.assertEqual(observed[0].returncode, 4)
        self.assertEqual(observed[0].stderr, b"")
        self.assertEqual(json.loads(observed[0].stdout)["admission"]["status"], "stop")
        self.assertEqual(observed[1].stdout, observed[0].stdout)
        self.assertEqual(observed[1].returncode, observed[0].returncode)
        self.assertEqual(observed[1].stderr, observed[0].stderr)
        self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns)
                          for path in self.fixture.directory.iterdir()}, inputs)
